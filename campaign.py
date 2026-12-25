"""A paired campaign: every decider on the same seeds of one scenario, compared seed by seed, written to Excel.

    sumoLLM.bat campaign --cfg x.sumocfg --model gemma4:e4b --seeds 42-51
    python campaign.py ... --out <folder>      # an interrupted campaign goes on: finished runs are kept

Arms: never (one, the baseline of every option), and per option always, rule and, with --model, the model. Runs are
headless and --fast (every answer still lands after its latency). Runs without a model go side by side (--jobs); a
model's runs go one at a time, so none waits for another's answer and the latencies are the model's own.

Each run gets its own copy of the scenario's folder, because scenarios write their outputs next to themselves.
ponytail: a config that reads files from outside its folder can't be copied so; its runs are reported as failed.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import fmean, stdev

import controls
import decide
import stats
from run import HERE, OPTIONS
from xlsx import write_xlsx

METRICS = {  # what is compared; the first is the primary one
    "All people: time loss (s/person)": ("all", "mean_time_loss_s_per_person"),
    "All people: time loss and wait to enter (s/person)": ("all", "mean_time_loss_incl_depart_delay_s_per_person"),
    "Bus passengers: time loss (s/person)": ("bus", "mean_time_loss_s_per_person"),
    "Others: time loss (s/person)": ("other", "mean_time_loss_s_per_person")}


def seeds_of(text):
    """"42-45,50" -> [42, 43, 44, 45, 50]"""
    seeds = []
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        seeds += range(int(first), int(last or first) + 1)
    return list(dict.fromkeys(seeds))


def summary_of(folder):
    """A finished run's summary, or None (not run, failed, or ended early)."""
    try:
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return summary if "all" in summary and summary.get("ended_early_at_s", 0) is None else None


def run_one(cfg, folder, option, decider, model, seed):
    if summary_of(folder) is None:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            scenario = shutil.copytree(cfg.parent, Path(temp) / "scenario")
            command = [sys.executable, str(HERE / "run.py"), "--cfg", str(scenario / cfg.name), "--option", option,
                       "--decider", decider, "--headless", "--fast", "--seed", str(seed), "--out", str(folder)]
            with open(folder / "console.log", "w", encoding="utf-8") as log:
                subprocess.run(command + (["--model", model] if model else []), stdout=log, stderr=log,
                               stdin=subprocess.DEVNULL)
    done = summary_of(folder) is not None
    print(f"  {datetime.now():%H:%M:%S} {folder.name}: {'done' if done else 'FAILED, see its console.log'}", flush=True)
    return done


def compare(results, arms, seeds):
    """Paired comparisons (the same seeds in both arms), Holm-adjusted within each metric."""
    pairs = [(arm, "never") for arm in arms if arm != "never"]
    pairs += [(arm, arm.replace(" model", other)) for arm in arms if arm.endswith(" model")
              for other in (" rule", " always")]
    rows = [["Metric", "Arm", "Compared with", "Seeds", "Mean difference (s/person)", "95% CI low", "95% CI high",
             "p (paired t)", "p (Holm)", "p (Wilcoxon)", "Clear after Holm", "Seeds where the arm is lower"]]
    for metric, (group, name) in METRICS.items():
        value = {arm: {seed: results[arm, seed][group][name] for seed in seeds if results.get((arm, seed))}
                 for arm in arms}
        found = []
        for arm, base in pairs:
            test = stats.paired(value[base], value[arm])
            if test["diff"] is None:
                continue
            gaps = [value[arm][seed] - value[base][seed] for seed in value[arm] if seed in value[base]]
            found.append((arm, base, test, gaps))
        for (arm, base, test, gaps), adjusted in zip(found, stats.holm([test["p"] for _, _, test, _ in found])):
            rows.append([metric, arm, base, test["n"], test["diff"], test["diff"] - test["ci"], test["diff"] + test["ci"],
                         test["p"], adjusted, stats.signed_rank(gaps) if any(gaps) else 1.0, adjusted < 0.05,
                         sum(gap < 0 for gap in gaps)])
    return rows


def agreement(folders):
    """How often the model answered as the rule would have on the very same sentences, over all its runs."""
    rule = decide.Decider("rule")
    rows = [["Arm", "Requests answered", "Same as the rule", "Share", "Model TRUE, rule FALSE", "Model FALSE, rule TRUE",
             "Failed (held FALSE)"]]
    for arm, found in folders.items():
        same = only_model = only_rule = failed = 0
        for folder in found:
            option = arm.split()[0]
            for line in (folder / "decisions.jsonl").read_text(encoding="utf-8").splitlines():
                r = json.loads(line)
                if r["type"] != "request" or not r["status"]:
                    continue
                if r["status"] != "OK":
                    failed += 1
                    continue
                told = rule.decide(option, r["sentences"])["answer"]
                same += r["answer"] == told
                only_model += r["answer"] and not told
                only_rule += told and not r["answer"]
        total = same + only_model + only_rule
        rows.append([arm, total, same, same / total if total else None, only_model, only_rule, failed])
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cfg", required=True)
    parser.add_argument("--seeds", default="42-51", help="e.g. 42-51 or 1,2,7")
    parser.add_argument("--options", nargs="+", choices=OPTIONS, default=list(OPTIONS))
    parser.add_argument("--model", help="add this model's arm (none: baselines and rule only)")
    parser.add_argument("--system", choices=("system1", "system2"), default="system2")
    parser.add_argument("--jobs", type=int, default=6, help="runs without a model at a time")
    parser.add_argument("--out", help="the campaign's folder; give an existing one to go on with it")
    args = parser.parse_args(argv)
    cfg, seeds = Path(args.cfg).resolve(), seeds_of(args.seeds)
    if not cfg.is_file():
        parser.error(f"no such scenario: {cfg}")
    out = Path(args.out).resolve() if args.out else HERE / "runs" / (
        f"campaign_{cfg.parent.name}_{datetime.now():%Y%m%d_%H%M%S}")
    out.mkdir(parents=True, exist_ok=True)
    settings = {"cfg": str(cfg), "options": args.options, "model": args.model, "system": args.system}
    kept = out / "campaign.json"
    if kept.exists() and json.loads(kept.read_text(encoding="utf-8")) != settings:
        parser.error(f"{out} holds a campaign with other settings: {kept.read_text(encoding='utf-8')}")
    kept.write_text(json.dumps(settings), encoding="utf-8")

    arms = {"never": (args.options[0], "never", None)}
    for option in args.options:
        arms[f"{option} always"], arms[f"{option} rule"] = (option, "always", None), (option, "rule", None)
        if args.model:
            arms[f"{option} model"] = (option, args.system, args.model)
    jobs = [(arm, seed) for seed in seeds for arm in arms]
    folder = {(arm, seed): out / f"{arm.replace(' ', '_')}_{seed}" for arm, seed in jobs}
    print(f"{len(jobs)} runs: {len(arms)} arms, {len(seeds)} seeds\n{out}", flush=True)
    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(lambda job: run_one(cfg, folder[job], *arms[job[0]], job[1]),
                      [job for job in jobs if not arms[job[0]][2]]))
    for job in jobs:
        if arms[job[0]][2]:
            run_one(cfg, folder[job], *arms[job[0]], job[1])

    results = {job: summary_of(folder[job]) for job in jobs}
    runs = [["Arm", "Seed", "Complete", *METRICS, "Trips", "Teleports", "Requests", "TRUE", "Held FALSE",
             "Latency p50 (s)", "Latency p95 (s)", "Actions"]]
    for (arm, seed), s in results.items():
        runs.append([arm, seed, s is not None] + ([] if s is None else [
            *(s[group][name] for group, name in METRICS.values()), s["bus"]["trips"] + s["other"]["trips"], s["teleports"],
            *(s["decisions"][k] for k in ("requests", "true", "held_false", "latency_p50_s", "latency_p95_s")),
            ", ".join(f"{k} {v}" for k, v in s["decisions"]["actions"].items())]))
    table = [["Arm", "Seeds", *(f"{metric}{what}" for metric in METRICS for what in (": mean", ": SD")), "Teleports (all runs)",
              "TRUE share"]]
    for arm in arms:
        done = [results[arm, seed] for seed in seeds if results[arm, seed]]
        if not done:
            continue
        row = [arm, len(done)]
        for group, name in METRICS.values():
            values = [s[group][name] for s in done]
            row += [fmean(values), stdev(values) if len(values) > 1 else None]
        asked = sum(s["decisions"]["requests"] for s in done)
        table.append(row + [sum(s["teleports"] for s in done),
                            sum(s["decisions"]["true"] for s in done) / asked if asked else None])
    comparisons = compare(results, list(arms), seeds)
    same = agreement({arm: [folder[arm, seed] for seed in seeds if results[arm, seed]]
                      for arm in arms if arms[arm][2]})
    notes = [["Note", ""], ["Scenario", str(cfg)], ["Model", args.model], ["Seeds", ", ".join(map(str, seeds))],
             ["Primary metric", next(iter(METRICS))],
             ["Differences", "arm minus the one compared with, seed by seed: below zero, the arm loses less time"],
             ["p (Holm)", "adjusted over all the comparisons of the same metric"],
             ["What a seed changes", "SUMO's random numbers (driver behaviour); the demand is the scenario's own"],
             *([f"Rule, {option}", "TRUE when all hold: " + "; ".join(
                 q for q in controls.ALL[option].questions.values())] for option in args.options)]
    book = write_xlsx(out / f"{out.name}.xlsx", [("Arms", table), ("Comparisons", comparisons),
                                                 ("Model vs rule", same), ("Runs", runs), ("Notes", notes)])
    for row in table + comparisons[:1] + [r for r in comparisons[1:] if r[0] == next(iter(METRICS))] + same:
        print(" | ".join(f"{v:.3f}" if isinstance(v, float) else str(v) for v in row))
    print(f"\nwritten to {book}")
    failed = [folder[job].name for job, s in results.items() if s is None]
    if failed:
        sys.exit(f"INCOMPLETE: {len(failed)} runs failed: {', '.join(failed)}")
    return out


if __name__ == "__main__":
    main([a for i, a in enumerate(sys.argv[1:]) if i or a != "campaign"])
