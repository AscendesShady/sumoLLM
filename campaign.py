"""A paired campaign: every decider on the same seeds of one scenario, compared seed by seed, written to Excel.

    sumoLLM.bat campaign --cfg x.sumocfg --model gemma4:e4b --seeds 42-51
    python campaign.py ... --out <folder>      # an interrupted campaign goes on: finished runs are kept

Arms: never (one, the baseline of every option), and per option always, rule and, with --model, each model. Runs are
headless and --fast (every answer still lands after its latency). Runs without a model go side by side (--jobs); a
model's runs go one at a time, so none waits for another's answer and the latencies are the model's own.

Each run gets its own copy of the scenario's folder, because scenarios write their outputs next to themselves.
ponytail: a config that reads files from outside its folder can't be copied so; its runs are reported as failed.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import fmean, stdev

import controls
import decide
import run
import stats
from xlsx import write_xlsx

METRICS = {  # what is compared; the first is the primary one
    "All people: time loss (s/person)": ("all", "mean_time_loss_s_per_person"),
    "All people: time loss and wait to enter (s/person)": ("all", "mean_time_loss_incl_depart_delay_s_per_person"),
    "Bus passengers: time loss (s/person)": ("bus", "mean_time_loss_s_per_person"),
    "Others: time loss (s/person)": ("other", "mean_time_loss_s_per_person")}

MAX_SEEDS = 1000
SILENT = "FAILED, the model answered nothing"


def seeds_of(text):
    """"42-45,50" -> [42, 43, 44, 45, 50]"""
    seeds = {}
    for part in filter(None, map(str.strip, text.split(","))):
        found = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        first, last = (int(found[1]), int(found[2] or found[1])) if found else (0, -1)
        if last < first:
            raise ValueError(f"Can't read the seeds {part!r}: write numbers and ranges, like 42-46, 50.")
        if last >= 2 ** 31 or last - first >= MAX_SEEDS:
            raise ValueError(f"{part}: at most {MAX_SEEDS} seeds, each below {2 ** 31}.")
        seeds.update(dict.fromkeys(range(first, last + 1)))
    if not seeds:
        raise ValueError("Enter at least one seed, like 42-46, 50.")
    return list(seeds)


def summary_of(folder):
    """A finished run's summary, or None (not run, failed, ended early, or a model that answered nothing: that is the
    baseline, not the model)."""
    try:
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if "all" not in summary or summary.get("ended_early_at_s", 0) is not None or silent(summary):
        return None
    return summary


def silent(summary):
    asked = summary.get("decisions", {})
    return 0 < asked.get("requests", 0) == asked.get("held_false")


class Tree:
    """A process and all it starts (SUMO, a .gguf's llama-server), ended together: also when this process dies, on Windows.
    There it is a job object: taskkill /T misses what is started while it looks."""

    def __init__(self, command, log):
        self.process = subprocess.Popen(command, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                        start_new_session=os.name != "nt")
        if os.name == "nt":
            import ctypes
            self.api, handle = ctypes.windll.kernel32, ctypes.c_void_p
            self.api.CreateJobObjectW.restype = handle
            self.job = handle(self.api.CreateJobObjectW(None, None))
            limits = (ctypes.c_uint32 * 36)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION of a 64-bit Windows
            limits[4] = 0x2000  # LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not (self.api.SetInformationJobObject(self.job, 9, limits, ctypes.sizeof(limits))
                    and self.api.AssignProcessToJobObject(self.job, handle(int(self.process._handle)))):
                self.process.kill()
                raise OSError("Windows refused a job object for the run")

    def end(self):
        if os.name == "nt":
            self.api.TerminateJobObject(self.job, 1)
        elif self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait()

    def close(self):
        if os.name == "nt":
            self.api.CloseHandle(self.job)


def run_one(cfg, folder, option, decider, model, seed, end, stop):
    """Do one run, unless it is there already. Returns how it went."""
    if summary_of(folder) is None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "summary.json").unlink(missing_ok=True)  # a failed try's
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            scenario = shutil.copytree(cfg.parent, Path(temp) / "scenario")
            command = [sys.executable, str(Path(__file__).with_name("run.py")), "--cfg", str(scenario / cfg.name),
                       "--option", option, "--decider", decider, "--headless", "--fast", "--seed", str(seed),
                       "--out", str(folder), *(["--model", model] if model else []),
                       *(["--end", str(end)] if end is not None else [])]
            with open(folder / "console.log", "w", encoding="utf-8") as log:
                tree = Tree(command, log)
                try:
                    while tree.process.poll() is None:
                        if stop.wait(0.2):
                            tree.end()
                            return "stopped"
                finally:
                    tree.close()
    if summary_of(folder) is not None:
        return "done"
    try:
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        summary = {}
    return SILENT if silent(summary) else f"FAILED, see {folder.name}/console.log"


def compare(results, arms, seeds):
    """Paired comparisons (the same seeds in both arms), Holm-adjusted within each metric."""
    pairs = [(arm, "never") for arm in arms if arm != "never"]
    pairs += [(arm, f"{option} {other}") for arm, (option, _, model) in arms.items() if model
              for other in ("rule", "always")]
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


def label_models(models):
    """{label: (system, model)}: "model" for one, else each one's name (of a .gguf, the file's)."""
    if len(models) == 1:
        return {"model": models[0]}
    labels = {}
    for system, model in models:
        name = Path(model).name if model.lower().endswith(".gguf") else model
        while name in labels:
            name += "+"
        labels[name] = (system, model)
    return labels


def batch(cfg, seeds, options, models=(), jobs=6, out=None, end=None, told=None, stop=None):
    """Run the campaign and write its workbook: (folder, workbook, names of the runs missing from it).

    models: [(system, model)]. told(done, total, line) hears of each run as it ends. stop: a threading.Event that ends it:
    the runs going are cut off, the finished ones kept and compared. The same settings with the same out go on with it."""
    cfg, stop = Path(cfg).resolve(), stop or threading.Event()
    models = list(dict.fromkeys(map(tuple, models)))
    out = Path(out).resolve() if out else run.HERE / "runs" / f"campaign_{cfg.parent.name}_{datetime.now():%Y%m%d_%H%M%S}"
    one = models[0] if len(models) == 1 else (None, None)
    settings = {"cfg": str(cfg), "options": list(options), "model": one[1], "system": one[0]}
    if len(models) != 1:
        settings.update({"model": [list(m) for m in models]} if models else {"system": "system2"})
    if end is not None:
        settings["end"] = end
    kept = out / "campaign.json"
    if kept.exists():
        before = json.loads(kept.read_text(encoding="utf-8"))
        if before != settings and (models or {**before, "system": None} != {**settings, "system": None}):
            raise ValueError(f"{out} holds a campaign with other settings: {before}")
    out.mkdir(parents=True, exist_ok=True)
    kept.write_text(json.dumps(settings), encoding="utf-8")

    arms = {"never": (options[0], "never", None)}
    for option in options:
        arms[f"{option} always"], arms[f"{option} rule"] = (option, "always", None), (option, "rule", None)
        for label, (system, model) in label_models(models).items():
            arms[f"{option} {label}"] = (option, system, model)
    todo = [(arm, seed) for seed in seeds for arm in arms]
    folder = {(arm, seed): out / f"{re.sub(r'[^A-Za-z0-9.-]+', '_', arm)}_{seed}" for arm, seed in todo}
    print(f"{len(todo)} runs: {len(arms)} arms, {len(seeds)} seeds\n{out}", flush=True)
    ended, unheard, lock = [], set(), threading.Lock()  # unheard: models that answered nothing in a whole run

    def work(job):
        option, decider, model = arms[job[0]]
        if stop.is_set():
            return
        if (decider, model) in unheard:
            how = "skipped, the model doesn't answer"
        else:
            how = run_one(cfg, folder[job], option, decider, model, job[1], end, stop)
            if how == SILENT:
                unheard.add((decider, model))
        if stop.is_set() and how != "done":
            return
        line = f"{job[0]}, seed {job[1]}: {how}"
        with lock:  # runs end side by side, but are told of in order
            ended.append(job)
            print(f"  {datetime.now():%H:%M:%S} {line}", flush=True)
            if told:
                told(len(ended), len(todo), line)
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(work, [job for job in todo if not arms[job[0]][2]]))
    for job in todo:
        if arms[job[0]][2]:
            work(job)

    results = {job: summary_of(folder[job]) for job in todo}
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
    comparisons = compare(results, arms, seeds)
    same = agreement({arm: [folder[arm, seed] for seed in seeds if results[arm, seed]]
                      for arm in arms if arms[arm][2]})
    notes = [["Note", ""], ["Scenario", str(cfg)], ["Models", ", ".join(m for _, m in models) or None], ["End time (s)", end or "the scenario's own"], ["Seeds", ", ".join(map(str, seeds))],
             ["Primary metric", next(iter(METRICS))],
             ["Differences", "arm minus the one compared with, seed by seed: below zero, the arm loses less time"],
             ["p (Holm)", "adjusted over all the comparisons of the same metric"],
             ["What a seed changes", "SUMO's random numbers (driver behaviour); the demand is the scenario's own"],
             *([f"Rule, {option}", "TRUE when all hold: " + "; ".join(
                 q for q in controls.ALL[option].questions.values())] for option in options)]
    book = write_xlsx(out / f"{out.name}.xlsx", [("Arms", table), ("Comparisons", comparisons),
                                                 ("Model vs rule", same), ("Runs", runs), ("Notes", notes)])
    for row in table + comparisons[:1] + [r for r in comparisons[1:] if r[0] == next(iter(METRICS))] + same:
        print(" | ".join(f"{v:.3f}" if isinstance(v, float) else str(v) for v in row))
    print(f"\nwritten to {book}")
    return out, book, [folder[job].name for job, s in results.items() if s is None]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cfg", required=True)
    parser.add_argument("--seeds", default="42-51", help="e.g. 42-51 or 1,2,7")
    parser.add_argument("--options", nargs="+", choices=list(controls.ALL), default=list(controls.ALL))
    parser.add_argument("--model", nargs="+", default=[], help="add these models' arms (none: baselines and rule only); "
                        "system1: or system2: before a name overrides --system")
    parser.add_argument("--system", choices=("system1", "system2"), default="system2")
    parser.add_argument("--end", type=int, help="end every run at this simulated second (default: the scenario's own)")
    parser.add_argument("--jobs", type=int, default=6, help="runs without a model at a time")
    parser.add_argument("--out", help="the campaign's folder; give an existing one to go on with it")
    args = parser.parse_args(argv)
    if not Path(args.cfg).is_file():
        parser.error(f"no such scenario: {args.cfg}")
    models = [tuple(m.split(":", 1)) if m.startswith(("system1:", "system2:")) else (args.system, m) for m in args.model]
    try:
        out, _, missing = batch(args.cfg, seeds_of(args.seeds), args.options, models, args.jobs, args.out, args.end)
    except ValueError as exc:
        parser.error(str(exc))
    if missing:
        sys.exit(f"INCOMPLETE: {len(missing)} runs failed: {', '.join(missing)}")
    return out


if __name__ == "__main__":
    main([a for i, a in enumerate(sys.argv[1:]) if i or a != "campaign"])
