"""What sumoLLM finds in a scenario of any region, before a run: the roads, signals and vehicles, where each control can
act, and what is missing for it. It only reads: SUMO loads the network alone, so the scenario writes no outputs.

    sumoLLM.bat check x.sumocfg
    python check.py x.sumocfg [--json]          # --json: for the panel"""

import gzip
import json
import os
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import sumo_home  # noqa: F401  (before sumolib and traci: it finds them)
import sumolib
import traci

import controls
from controls.dbl import KerbLane
from network import MIN_APPROACH_M, Network

BUSES = ("bus", "coach")


def files_of(cfg, *names):
    """The files a .sumocfg names under these options."""
    found = []
    for element in ET.parse(cfg).iter():
        if element.tag in names and element.get("value"):
            found += [Path(cfg).parent / os.path.expandvars(part.strip())
                      for part in element.get("value").split(",") if part.strip()]
    return found


def seconds(text, default=0.0):
    try:
        return sumolib.miscutils.parseTime(text) if text else default
    except ValueError:  # "triggered", or a named time
        return default


def flow_size(flow, end):
    """About how many vehicles a flow sends."""
    if flow.get("number"):
        return float(flow.get("number"))
    length = max(seconds(flow.get("end"), end) - seconds(flow.get("begin")), 0.0)
    if flow.get("probability"):
        return length * float(flow.get("probability"))
    if flow.get("period") and not flow.get("period").startswith("exp"):
        return length / max(seconds(flow.get("period")), 0.001)
    if flow.get("period"):
        return length * float(flow.get("period")[4:-1])
    return length * float(flow.get("vehsPerHour") or flow.get("perHour") or 0) / 3600


class Demand:
    """The vehicles in a scenario's files: how many of each class, and the routes of its buses."""

    def __init__(self, files, end):
        self.types, self.routes, self.missing = {}, {}, []  # type -> class; route id -> edges
        self.sent = Counter()  # (type, route id or None, its own edges or None) -> vehicles
        for file in files:
            if not file.is_file():
                self.missing.append(file.name)
                continue
            with (gzip.open if file.suffix == ".gz" else open)(file, "rb") as source:
                self.read(source, end)
        self.classes, self.bus_routes, self.unrouted = Counter(), {}, 0
        self.journeys = Counter()  # (from, via..., to) of the buses that get their route only during the run -> buses
        for (kind, route, edges), number in self.sent.items():
            vclass = self.types.get(kind, "passenger")
            self.classes[vclass] += number
            if vclass in BUSES:
                edges = edges or self.routes.get(route)
                if edges and edges[0] is None:
                    self.journeys[edges[1:]] += number
                elif edges:
                    self.bus_routes[edges] = self.bus_routes.get(edges, 0) + number
                else:
                    self.unrouted += number
        self.disguised = sorted({kind for kind, _, _ in self.sent if kind and "bus" in kind.lower()
                                 and self.types.get(kind, "passenger") not in BUSES})

    def read(self, source, end):
        depth, root = [], None
        for event, e in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                root = e if root is None else root
                depth.append(e.tag)
                continue
            depth.pop()
            if e.tag == "vType":
                self.types[e.get("id")] = e.get("vClass", "passenger")
            elif e.tag == "vTypeDistribution":  # ponytail: a mixed distribution counts as its first type's class
                first = next((t.get("id") for t in e.iter("vType")), (e.get("vTypes") or "").split(" ")[0])
                self.types[e.get("id")] = self.types.get(first, "passenger")
            elif e.tag == "route" and e.get("id") and e.get("edges"):
                self.routes[e.get("id")] = tuple(e.get("edges").split())
            elif e.tag in ("vehicle", "trip", "flow"):
                own = [r.get("edges") for r in e.iter("route") if r.get("edges")]  # of several, the last is the one driven
                kind = e.get("type")
                bus = kind is not None and (self.types.get(kind, "bus") in BUSES or "bus" in kind.lower())
                edges = tuple(own[-1].split()) if own else None
                if not own and e.get("from") and e.get("to"):  # None first marks a journey, not a route
                    edges = None, e.get("from"), *(e.get("via") or "").split(), e.get("to")
                key = kind, e.get("route") if bus else None, edges if bus else None
                self.sent[key] += flow_size(e, end) if e.tag == "flow" else 1
            if len(depth) == 1 and root is not None:
                root.clear()  # a city's demand doesn't fit in memory


def shortest(journey):
    """The edges of the fastest way for a bus on an empty road, or None: about what SUMO will choose."""
    edges = ()
    for start, end in zip(journey, journey[1:]):
        try:
            part = traci.simulation.findRoute(start, end, "sumollm:bus").edges
        except traci.TraCIException:
            return None
        if not part:
            return None
        edges += tuple(part[1:] if edges else part)
    return edges


def sites(net, routes):
    """(the signals buses pass, the approaches with a kerb lane they can be given): what TSP and the bus lanes act at."""
    signals, lanes = set(), set()
    for edges in routes:
        run_up = 0.0  # length of the road so far whose kerb lane runs on into this edge's, as KerbLane.entry follows it
        for at, edge in enumerate(edges[:-1]):
            if edge.startswith(":") or edge not in net.edges:
                run_up = 0.0
                continue
            kerb = net.kerb(edge)
            if len(net.lanes(edge)) < 2 or not net.open_to(kerb, "bus"):
                run_up = 0.0
            else:
                before = edges[at - 1] if at and edges[at - 1] in net.edges else None
                joined = run_up and before and kerb in (link[0] for link in traci.lane.getLinks(net.kerb(before)))
                run_up = (run_up if joined else 0.0) + net.length(kerb)
            if edge in net.approaches:
                signals.add(net.approaches[edge][0])
                if run_up >= MIN_APPROACH_M and net.reaches(kerb, edges[at + 1]):
                    lanes.add(edge)
                run_up = 0.0  # no further than from one signal to the next
    return signals, lanes


def check(cfg):
    """{"facts": [lines], "problems": [lines]} of a scenario."""
    cfg = Path(cfg).resolve()
    nets = files_of(cfg, "net-file", "net", "n")
    if not nets:
        raise ValueError("the .sumocfg names no net-file")
    end = next((seconds(e.get("value")) for e in ET.parse(cfg).iter("end")), 3600.0)
    demand = Demand(files_of(cfg, "additional-files", "additional", "a") + files_of(cfg, "route-files", "routes", "r"),
                    end if end > 0 else 3600.0)
    traci.start([sumolib.checkBinary("sumo"), "-n", str(nets[0]), "--no-step-log", "true", "--no-warnings", "true"],
                stdout=sys.stderr)
    try:
        net = Network()
        net.edges = {edge for edge in traci.edge.getIDList() if not edge.startswith(":")}
        roads = [edge for edge in net.edges if any(net.open_to(lane, "passenger") or net.open_to(lane, "bus")
                                                   for lane in net.lanes(edge))]
        signals = {tls for tls, _ in net.approaches.values()}
        fixed = sum(len((net.logic(tls) or type("", (), {"phases": ()})).phases) < 2 for tls in signals)
        traci.vehicletype.copy("DEFAULT_VEHTYPE", "sumollm:bus")
        traci.vehicletype.setVehicleClass("sumollm:bus", "bus")
        for journey, number in demand.journeys.items():
            edges = shortest(journey)
            if edges:
                demand.bus_routes[edges] = demand.bus_routes.get(edges, 0) + number
            else:
                demand.unrouted += number
        at_signals, at_lanes = sites(net, demand.bus_routes)
    finally:
        traci.close()
    buses = sum(demand.classes[c] for c in BUSES)
    total = sum(demand.classes.values())
    others = ", ".join(f"{n:,.0f} {c}" for c, n in demand.classes.most_common() if n and c not in BUSES)
    facts = [f"{len(roads):,} roads, {len(signals):,} signals on {len(net.approaches):,} approaches",
             f"About {total:,.0f} vehicles: {buses:,.0f} buses" + (f", {others}" if others else "")]
    if demand.bus_routes:
        lane = ", ".join(c.name for c in controls.ALL.values() if issubclass(c, KerbLane))
        rest = ", ".join(c.name for c in controls.ALL.values() if not issubclass(c, KerbLane))
        facts += [f"{rest}: buses pass {len(at_signals):,} of the {len(signals):,} signals"] if rest else []
        facts += [f"{lane}: buses pass {len(at_lanes):,} approaches with a kerb lane for it"] if lane else []
        if demand.journeys:
            facts.append("Some buses choose their route during the run; the shortest one is assumed here")
    if net.rail:
        facts.append(f"{len(net.rail):,} level crossings and rail signals, left alone")
    problems = []
    if demand.missing:
        problems.append(f"Files the scenario names are missing: {', '.join(demand.missing[:3])}.")
    if not signals:
        problems.append("No signals for road traffic, so there is nowhere to give priority.")
    if not total:
        problems.append("No vehicles: the scenario has a network but no traffic. Add routes or flows.")
    elif not buses:
        problems.append("No buses, so nothing will ask for priority. Add vehicles whose type has vClass=\"bus\".")
    if demand.disguised:
        problems.append(f"Named like buses but not vClass=\"bus\", so not treated as buses: {', '.join(demand.disguised[:3])}.")
    if demand.unrouted:
        problems.append(f"{demand.unrouted:,.0f} buses have no route that can be known before the run, so where those pass isn't counted here.")
    if signals and demand.bus_routes and not at_signals and not demand.unrouted:
        problems.append("No bus route passes a signal.")
    elif at_signals and not at_lanes and not demand.unrouted:
        problems.append("No approach on the bus routes has a second lane and room for a bus lane: only TSP can act.")
    if fixed:
        problems.append(f"{fixed} signals have a single phase, so they never change and can't be adjusted.")
    return {"facts": facts, "problems": problems}


def main(argv):
    argv = argv[1:] if argv[:1] == ["check"] else argv
    if not argv or not Path(argv[0]).is_file():
        sys.exit("usage: check.py x.sumocfg [--json]")
    try:
        found = check(argv[0])
    except Exception as exc:  # whatever is wrong with someone's scenario: say so in one line
        sys.exit(f"Can't check {Path(argv[0]).name}: {exc}")
    if "--json" in argv:
        print(json.dumps(found))
    else:
        print("\n".join(found["facts"] + [f"! {p}" for p in found["problems"]]))


if __name__ == "__main__":
    main(sys.argv[1:])
