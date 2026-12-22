"""A run's Excel workbook, saved into its folder at the end of every run, and the dialog that exports a copy of it.

Sheets: Summary (the figures), Decisions (one row a request, with the sentences the decider read), Actions (what the
controller did), Trips (one row a vehicle, from SUMO's tripinfo), Settings (what reproduces the run)."""

import json
import shutil

import sumo_home  # noqa: F401  (before sumolib)
import sumolib

from xlsx import write_xlsx

TRIPS = (("Departed (s)", "depart"), ("Depart delay (s)", "departDelay"), ("Arrived (s)", "arrival"),
         ("Duration (s)", "duration"), ("Length (m)", "routeLength"), ("Waiting (s)", "waitingTime"),
         ("Time loss (s)", "timeLoss"))


def flat(value, name=""):
    """[(dotted name, value)] of a nested dict; a list is written as text."""
    if isinstance(value, dict):
        return [pair for key, inner in value.items() for pair in flat(inner, f"{name}.{key}" if name else str(key))]
    return [(name, json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value)]


def save(out, people, is_bus):
    """Write <run folder>/<its name>.xlsx from the run's own files."""
    lines = [json.loads(line) for line in (out / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    requests = [line for line in lines if line["type"] == "request"]
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    decisions = [["Request", "Bus", "Place", "Junction", "Asked (s)", "Released (s)", "Decider", "Model", "Answer", "Status", "Reason",
                  "Latency (s)", "Input tokens", "Output tokens", "Error", "People on bus", "Distance (m)", "ETA (s)",
                  "Signal", "Actions", "Ended (s)", "How it ended", "What the decider read"]]
    actions = [["Request", "Time (s)", "Action", "Details"]]
    for r in requests:
        bus = r["telemetry"].get("bus", {})
        end = r["end"] or {}
        decisions.append([r["key"], r["bus"], r["place"], r["junction"], r["asked_s"], r["released_s"], r["decider"], r["model"],
                          None if r["answer"] is None else "TRUE" if r["answer"] else "FALSE", r["status"], r["reason"],
                          r["latency_s"], r["input_tokens"], r["output_tokens"], r["error"], bus.get("people"),
                          bus.get("distance_m"), bus.get("eta_s"), r["telemetry"].get("signal"),
                          ", ".join(a["action"] for a in r["actions"]), end.get("time_s"), end.get("how"),
                          "\n".join(r["sentences"].values())])
        actions += [[r["key"], a["time_s"], a["action"], json.dumps(
            {k: v for k, v in a.items() if k not in ("time_s", "action")}, ensure_ascii=False)] for a in r["actions"]]
    for line in lines:  # who decided, and the switches set by hand (gui.py)
        if line["type"] in ("decider", "switch"):
            actions.append([f"({line['type']})", line["time_s"], line["type"].upper(), json.dumps(
                {k: v for k, v in line.items() if k not in ("type", "time_s")}, ensure_ascii=False)])
    warnings = []
    if summary.get("ended_early_at_s") is not None:
        warnings.append(["WARNING", f"Cut short at {summary['ended_early_at_s']:g} s: don't compare it with full runs."])
    if summary.get("decider_changed_during_run"):
        times = ", ".join(f"{change['time_s']:g} s" for change in summary["decider_changed_during_run"])
        warnings.append(["WARNING", f"The decider changed at {times}: these are not one decider's results."])
    if summary.get("decisions", {}).get("held_false"):
        warnings.append(["WARNING", f"{summary['decisions']['held_false']} answers failed and were held FALSE."])
    trips = [["Vehicle", "Type", "Bus", "People", *(title for title, _ in TRIPS)]]
    try:
        for trip in sumolib.xml.parse(str(out / "tripinfo.xml"), "tripinfo"):
            trips.append([trip.id, trip.vType, bool(is_bus.get(trip.id)), people.get(trip.id),
                          *(float(getattr(trip, name)) for _, name in TRIPS)])
    except Exception as exc:  # a run cut short can leave tripinfo unfinished: keep the trips it has
        trips.append([f"tripinfo.xml ends here: {exc}"])
    return write_xlsx(out / f"{out.name}.xlsx", [
        ("Summary", [["Figure", "Value"], *warnings, *map(list, flat(summary))]), ("Decisions", decisions), ("Actions", actions),
        ("Trips", trips), ("Settings", [["Setting", "Value"], *map(list, flat(lines[0]))])])


def offer_export(saved, parent=None):
    """Ask where to put a copy of the saved workbook (Cancel: nowhere). Returns the copy's path or None. parent: the
    window asking (gui.py), else one made for the dialog."""
    try:
        import tkinter
        from tkinter import filedialog, messagebox
        root = parent or tkinter.Tk()
    except Exception as exc:  # no display, or a Python without Tk
        print(f"no export dialog ({exc}); the workbook is at {saved}")
        return None
    if parent is None:
        root.withdraw()
        root.attributes("-topmost", True)  # above sumo-gui and the console
    try:
        while True:
            path = filedialog.asksaveasfilename(parent=root, title="Export this run to Excel", initialfile=saved.name,
                                                defaultextension=".xlsx", filetypes=[("Excel workbook", "*.xlsx")])
            if not path:
                return None
            try:
                shutil.copyfile(saved, path)
                return path
            except shutil.SameFileError:
                return path  # the auto-saved workbook itself
            except OSError as exc:  # open in Excel, or a folder that can't be written: choose again
                messagebox.showerror("Export failed", str(exc), parent=root)
    finally:
        if parent is None:
            root.destroy()
