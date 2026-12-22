"""sumoLLM: System 1 or System 2 activates transit signal priority (TSP) or a dynamic bus lane (DBL) for the buses of
any SUMO scenario, over TraCI, the way ACMS's extensions ask them (decide.py).

Each bus that checks in near a signal raises one request. Its telemetry is read from SUMO and told as sentences
(road_words, ACMS's: the bus, the queues and people waiting, its exit lane, the road ahead on its route, the
person-time estimate); the decider (never, always, System 1, System 2) answers TRUE or FALSE. TRUE only permits.
The deterministic layer here acts within these bounds or not at all:

    tsp        one adjustment per request, by setPhaseDuration on the running green only: extend the bus's green by
               at most CAP_FRACTION of it, or end the conflicting green early, never below its minimum green. Amber,
               all-red and the phase order are SUMO's program's. Refused while the bus's exit lane has no room. What
               a grant adds or removes is paid back on the following greens (<= 20 % each).
    dbl        lane reservation (the ACMS-TC paper's): the kerb lane (index 0) of the bus's approach is closed to
               general traffic until the bus leaves it or DBL_MAX_S passes. Through vehicles ahead move out, turners
               that need it stay. Refused, or ended, whenever a standing non-bus vehicle is ahead of the bus in it.
    dbl-clear  clearance (ACMS's DBL): the junction ends its greens (after their minimum green, then amber, then
               all-red), then only the links out of the bus approach's kerb lane are green while everything else is
               red, until the bus has left the approach (at most DBL_MAX_S); then that lane's amber, all-red, and the
               program resumes where its own cycle stands. ACMS goes straight on to the next granted clearance;
               here the program then runs one whole cycle first (a priority lockout), so no approach starves.

A DBL approach is the connected edges back from the signal on the bus's route, as far as the kerb lane runs on into
the next edge's kerb lane: real networks split one approach into several edges, some only a few metres long. One
shorter than MIN_APPROACH_M raises no request (summary: skipped_short_approach). Queues are measured the same way,
back along the connected road (road_back).

Latency is charged on the simulation clock (traffic_simulator's release rule): while a model call runs the
simulation never gets ahead of the question's time plus the wall time elapsed, and the answer takes effect at the
question's time plus its measured latency. The simulation keeps to the real clock by default (the model thinks in
real time); --fast runs it at full speed, still charging every decision its latency on the simulation clock.

    python run.py                      # the menu
    python run.py --cfg x.sumocfg --option tsp --decider system2 --model llama3.1:8b --headless --seed 42
    python run.py --cfg x.sumocfg --option dbl-clear --decider system1 --model laya:421m-typed-decisions-bf16
Unrecognised arguments go to SUMO itself (e.g. --end 3600).
"""

import argparse
import hashlib
import json
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from statistics import median

import sumo_home  # noqa: F401  (before sumolib and traci: it finds them)
import sumolib
import traci

import decide
import road_words
import workbook

HERE = Path(__file__).resolve().parent
OPTIONS = ("tsp", "dbl", "dbl-clear")
ZONE_M = {"tsp": 100.0, "dbl": 250.0, "dbl-clear": 250.0}  # check-in distance to the stop line (paper's TSP: 100 m)
MIN_APPROACH_M = 50.0  # shorter than this between signals is part of a junction, not a road: no DBL request is raised
# on it, and a queue is never judged against less (one car would "reach back" along a 12 m stub). A knob to tune.
CAP_FRACTION = 0.2  # a TSP adjustment is at most this share of the green it changes
RECOVER_FRACTION = 0.2  # a recovery changes a later green by at most this share
MIN_GREEN_S = 5.0
ROOM_NEEDED_M = 14.5  # on the bus's exit lane: a 12 m bus and its gap (ACMS ROOM_NEEDED_M)
QUEUED_MPS = 5.0 / 3.6  # slower than this counts as standing or crawling (ACMS QUEUED_KMH)
REQUEST_TIMEOUT_S = 120.0
DBL_MAX_S = 60.0  # the longest one reservation or clearance lasts (ACMS CLEAR_MAX_S)
AMBER_DEFAULT_S = 3.0  # a clearance's amber and all-red, when the program has none to copy
ALL_RED_DEFAULT_S = 2.0
DBL_CLASSES = ["bus", "emergency", "authority"]
BUS_CLASSES = ("bus", "coach")
OCCUPANCY = {"bus": 45, "coach": 45, "truck": 1, "trailer": 1, "delivery": 1}  # the paper's; vType param wins
DEFAULT_OCCUPANCY = 4
SIGNAL_WORDS = {"G": "green", "g": "green", "y": "amber", "Y": "amber", "r": "red", "s": "red", "u": "red-amber"}
SIGNAL_LETTERS = {"G": "G", "g": "G", "y": "Y", "Y": "Y"}  # road_words' letters; anything else is red


def is_green(state):
    return ("G" in state or "g" in state) and "y" not in state


def min_green(phase, static):
    """The shortest a green may run. A static program's minDur reads as the whole phase when none was given, so
    only an actuated program's minDur counts; MIN_GREEN_S always applies."""
    return MIN_GREEN_S if static else max(phase.minDur, MIN_GREEN_S)


def serving_start(phases, cur, link, remaining):
    """Seconds until the next phase after cur that is green for the link starts (None: none is)."""
    t = remaining
    for step in range(1, len(phases) + 1):
        phase = phases[(cur + step) % len(phases)]
        if is_green(phase.state) and phase.state[link] in "Gg":
            return t
        t += phase.duration
    return None


class Request:
    def __init__(self, option, bus, place, tls, now, edges=()):
        self.option, self.bus, self.place, self.tls = option, bus, place, tls  # place: the signal, or its edge (DBL)
        self.edges = edges  # DBL: the approach, from where the bus checked in to the signal; place is the last one
        self.key = f"{option}:{bus}@{place}"
        self.checked_in = now
        self.t0 = self.release_at = None
        self.telemetry, self.sentences, self.result, self.wall0 = {}, {}, None, None
        self.actions, self.end, self.applied_at = [], None, None
        self.decider = None  # who was asked: it can change during a run (the panel)
        self.adjusted = False
        self.eta_at = None  # sim time the bus was expected at the stop line when asked: who is served first

    def record(self):
        result = self.result or {}
        return {"type": "request", "key": self.key, "option": self.option, "bus": self.bus, "place": self.place,
                "junction": self.tls, "checked_in_s": self.checked_in, "asked_s": self.t0,
                "released_s": self.release_at, "telemetry": self.telemetry, "sentences": self.sentences,
                **{k: result.get(k) for k in ("answer", "status", "guard", "via", "p_yes", "reason", "latency_s",
                                              "input_tokens", "output_tokens", "error", "raw")},
                "decider": getattr(self.decider, "kind", None), "model": getattr(self.decider, "model", None),
                "actions": self.actions, "end": self.end}


class Controller:
    def __init__(self, option, decider, zone, log, realtime=True):
        self.option, self.decider, self.zone, self.log = option, decider, zone, log
        self.realtime = realtime
        self.sim0, self.wall0 = traci.simulation.getTime(), time.perf_counter()
        self.dt = traci.simulation.getDeltaT()
        self.now = traci.simulation.getTime()
        self.types, self.logics, self.links, self.pax, self.is_bus = {}, {}, {}, {}, {}
        self.seen = set()
        self.skipped = set()  # (bus, signal edge) of DBL approaches too short to act on: never asked about
        self.roads, self.signal_edges = {}, None
        self.pending, self.answered, self.active = [], [], []
        self.asking = None
        self.debt, self.last_phase = {}, {}
        # kerb lane -> [its own disallowed classes, request keys holding it]. Saved and restored as *disallowed*:
        # getAllowed answers () for a lane open to everyone, and setAllowed([]) closes a lane to everything.
        self.held = {}
        self.clearing = {}  # junction -> its clearance in progress (dbl-clear)
        self.lockout = {}  # junction -> no new clearance before this time: one per cycle, so no approach starves
        self.records = []
        self.changes = []  # who decided from when on, if that changed during the run (the GUI)
        self.teleports = 0

    # --- reading the scenario ---------------------------------------------------------------------------------
    def vtype(self, vid):
        type_id = traci.vehicle.getTypeID(vid)
        if type_id not in self.types:
            cls = traci.vehicletype.getVehicleClass(type_id)
            param = traci.vehicletype.getParameter(type_id, "occupancy")
            self.types[type_id] = (cls, float(param) if param else OCCUPANCY.get(cls, DEFAULT_OCCUPANCY))
        return self.types[type_id]

    def riders(self, vid):
        cls, occupancy = self.vtype(vid)
        if cls in BUS_CLASSES:
            persons = traci.vehicle.getPersonNumber(vid)  # a scenario that models riders as persons
            if persons:
                occupancy = persons
        self.pax[vid] = max(self.pax.get(vid, 0), occupancy)
        return occupancy

    def logic(self, tls):
        key = (tls, traci.trafficlight.getProgram(tls))
        if key not in self.logics:
            self.logics[key] = next(
                (lg for lg in traci.trafficlight.getAllProgramLogics(tls) if lg.programID == key[1]), None)
        return self.logics[key]

    def tls_links(self, tls):
        """[(link index, incoming lane, outgoing lane)] of a signal, road lanes only."""
        if tls not in self.links:
            self.links[tls] = [(index, links[0][0], links[0][1])
                               for index, links in enumerate(traci.trafficlight.getControlledLinks(tls))
                               if links and not links[0][0].startswith(":")]
        return self.links[tls]

    def standing(self, vid):
        return traci.vehicle.getSpeed(vid) < QUEUED_MPS

    def people_standing(self, lane, ahead_of=None, exclude=None):
        total = 0
        for vid in traci.lane.getLastStepVehicleIDs(lane):
            if vid == exclude or not self.standing(vid):
                continue
            if ahead_of is not None and traci.vehicle.getLanePosition(vid) <= ahead_of:
                continue
            total += self.riders(vid)
        return total

    def queued(self, vid):
        """Standing in traffic: a bus dwelling at its stop is not a queue."""
        return self.standing(vid) and not traci.vehicle.isStopped(vid)

    def road_back(self, edge):
        """The connected road that ends at a signal, as edges from the signal's back: across unsignalised junctions
        (the only edge that feeds it, else the only one straight on), never past another signal, until it is as long
        as the DBL zone."""
        if edge not in self.roads:
            if self.signal_edges is None:
                self.signal_edges = {traci.lane.getEdgeID(lane) for tls in traci.trafficlight.getIDList()
                                     for lane in traci.trafficlight.getControlledLanes(tls)}
            road, length = [edge], traci.lane.getLength(f"{edge}_0")
            while length < ZONE_M["dbl"] and not road[-1].startswith(":"):
                feeders = {}  # edge -> whether it runs straight on into this one
                for feeder in traci.junction.getIncomingEdges(traci.edge.getFromJunction(road[-1])):
                    if feeder.startswith(":"):
                        continue
                    turns = [link[6] for lane in self.edge_lanes(feeder) for link in traci.lane.getLinks(lane)
                             if traci.lane.getEdgeID(link[0]) == road[-1]]
                    if turns:
                        feeders[feeder] = "s" in turns
                before = list(feeders) if len(feeders) == 1 else [f for f, straight in feeders.items() if straight]
                if len(before) != 1 or before[0] in self.signal_edges or before[0] in road:
                    break
                road.append(before[0])
                length += traci.lane.getLength(f"{before[0]}_0")
            self.roads[edge] = road
        return self.roads[edge]

    def queue_share(self, parts):
        """The longest queue on a road as a share of its length: its queued vehicles and their gaps (HCM's queue
        storage ratio, as ACMS's Simulation._queue_share), the fullest lane of each edge added up along the road.
        parts: the lanes to look at on each edge, from the signal back."""
        def queue_m(lane):
            return sum(traci.vehicle.getLength(vid) + traci.vehicle.getMinGap(vid)
                       for vid in traci.lane.getLastStepVehicleIDs(lane) if self.queued(vid))
        length = sum(traci.lane.getLength(lanes[0]) for lanes in parts)
        return round(min(sum(max(map(queue_m, lanes)) for lanes in parts) / max(length, MIN_APPROACH_M), 1.0), 2)

    def edge_lanes(self, edge):
        return [f"{edge}_{i}" for i in range(traci.edge.getLaneNumber(edge))]

    def exit_room(self, lane):
        """Free road at the start of a lane, up to its first standing vehicle (inf when nothing stands in it)."""
        room = float("inf")
        for vid in traci.lane.getLastStepVehicleIDs(lane):
            if self.standing(vid):
                room = min(room, traci.vehicle.getLanePosition(vid) - traci.vehicle.getLength(vid))
        return max(0.0, room)

    def eta(self, bus, distance):
        lane_speed = traci.lane.getMaxSpeed(traci.vehicle.getLaneID(bus))
        return distance / max(traci.vehicle.getSpeed(bus), 0.5 * lane_speed, 0.1)

    def next_tls(self, bus, tls=None):
        for entry in traci.vehicle.getNextTLS(bus):
            if tls is None or entry[0] == tls:
                return entry
            break  # only the next signal counts: a request for a later one waits for its own check-in
        return None

    def lane_reaches(self, lane, edge):
        return any(traci.lane.getEdgeID(link[0]) == edge for link in traci.lane.getLinks(lane))

    def route_ahead(self, bus):
        """The next signalised junctions on the bus's route after the one it approaches (up to two), as ACMS's
        Simulation.route_ahead gives them to road_words.route: queue on its road, its signal for the bus, and
        whether a lane is being cleared there."""
        found = []
        for tls, link, distance, state in traci.vehicle.getNextTLS(bus)[1:3]:
            links = traci.trafficlight.getControlledLinks(tls)[link]
            edge = traci.lane.getEdgeID(links[0][0]) if links else None
            road = self.road_back(edge) if edge else []
            clearing = tls in self.clearing or any(f"{part}_0" in self.held for part in road)
            found.append({"junction": tls, "distance_m": round(distance),
                          "queue_share": self.queue_share([self.edge_lanes(part) for part in road]) if edge else 0.0,
                          "signal": SIGNAL_LETTERS.get(state, "R"), "priority": "dbl" if clearing else None})
        return found

    def bus_sentence(self, telemetry, signal=True):
        bus = telemetry["bus"]
        said = (f"The bus carries {road_words.people(bus['people'])}, {bus['distance_m']} m from the stop line, "
                f"arriving in about {bus['eta_s']:g} s")
        return said + (f"; the signal ahead of it is {telemetry['signal']}." if signal else ".")

    def bus_telemetry(self, req, entry):
        _, _, distance, state = entry
        eta = self.eta(req.bus, distance)
        return {"bus": {"id": req.bus, "line": traci.vehicle.getLine(req.bus), "people": round(self.riders(req.bus)),
                        "distance_m": round(distance), "speed_kmh": round(traci.vehicle.getSpeed(req.bus) * 3.6),
                        "eta_s": round(eta), "lane": traci.vehicle.getLaneIndex(req.bus)},
                "junction": entry[0], "time_s": round(self.now, 1), "signal": SIGNAL_WORDS.get(state, "red")}

    # --- TSP --------------------------------------------------------------------------------------------------
    def tsp_view(self, req):
        """The bus against its signal now, or None once it has passed the signal."""
        entry = self.next_tls(req.bus, req.place)
        if entry is None:
            return None
        tls, link, distance, state = entry
        lg = self.logic(tls)
        if lg is None:
            return None
        phases, cur = lg.phases, traci.trafficlight.getPhase(tls)
        phase = phases[cur]
        view = {
            "entry": entry, "tls": tls, "link": link, "distance": distance, "state": state, "phases": phases,
            "cur": cur, "static": lg.type == 0, "remaining": traci.trafficlight.getNextSwitch(tls) - self.now,
            "spent": traci.trafficlight.getSpentDuration(tls), "eta": self.eta(req.bus, distance),
            "cap": CAP_FRACTION * phase.duration if is_green(phase.state) else 0.0,
            "green_now": is_green(phase.state) and phase.state[link] in "Gg",
            "length": traci.vehicle.getLength(req.bus),
        }
        view["next_green"] = self.next_green(phases, cur, link)
        view["green_starts"] = serving_start(phases, cur, link, view["remaining"])
        links = traci.trafficlight.getControlledLinks(tls)[link]
        view["exit_lane"] = links[0][1] if links else None
        view["exit_room"] = self.exit_room(view["exit_lane"]) if view["exit_lane"] else float("inf")
        return view

    @staticmethod
    def next_green(phases, cur, link):
        """Index of the next green phase after cur, if it serves the link (else None), and the seconds between."""
        between = 0.0
        for step in range(1, len(phases)):
            index = (cur + step) % len(phases)
            if is_green(phases[index].state):
                return (index, between) if phases[index].state[link] in "Gg" else None
            between += phases[index].duration
        return None

    def clear_time(self, view):
        """Seconds until the bus's rear clears the stop line, at the speed its ETA assumes."""
        speed = view["distance"] / view["eta"] if view["eta"] > 0 else 0.1
        return (view["distance"] + view["length"]) / max(speed, 0.1)

    def tsp_plan(self, view):
        """What TRUE would make the controller do now: (kind, seconds, why)."""
        if view["exit_room"] < ROOM_NEEDED_M:
            return "none", 0.0, "its exit lane is full: priority can't get it through"
        phase = view["phases"][view["cur"]]
        if view["green_now"]:
            shortfall = self.clear_time(view) - view["remaining"]
            if shortfall <= 0:
                return "none", 0.0, "it makes its green: nothing to gain"
            if shortfall > view["cap"]:
                return "none", 0.0, f"its green would need {shortfall:.0f} s more: over the {view['cap']:.0f} s cap"
            return "extend", shortfall, "a hold of its green"
        if not is_green(phase.state):
            return "none", 0.0, "an amber or all-red is running"
        if view["next_green"] is None:
            return "none", 0.0, "the next green does not serve the bus"
        new_remaining = max(min_green(phase, view["static"]) - view["spent"], view["remaining"] - view["cap"], 0.0)
        cut = view["remaining"] - new_remaining
        if view["eta"] >= view["remaining"] + view["next_green"][1]:
            return "none", 0.0, "it makes its green: nothing to gain"
        if cut < self.dt:
            return "none", 0.0, "the conflicting green is at its minimum"
        return "early", cut, "ending the conflicting green early"

    def tsp_context(self, req, view):
        """ACMS's TSP telemetry (agent_transit_signal_priority.telemetry) read from SUMO, and its sentences (facts)."""
        tls, link, phases = view["tls"], view["link"], view["phases"]
        served = phases[view["cur"]] if view["green_now"] else (
            phases[view["next_green"][0]] if view["next_green"] else None)
        links = traci.trafficlight.getControlledLinks(tls)[link]  # its approach, wherever on that road it is now
        bus_edge = traci.lane.getEdgeID(links[0][0]) if links else traci.vehicle.getRoadID(req.bus)
        approaches = {}
        for index, in_lane, _ in self.tls_links(tls):
            edge = traci.lane.getEdgeID(in_lane)
            road = approaches.setdefault(edge, {"lanes": set(), "along": False})
            road["lanes"].add(in_lane)
            road["along"] |= served is not None and served.state[index] in "Gg"
        for edge, road in approaches.items():
            parts = [sorted(road.pop("lanes"))] + [self.edge_lanes(part) for part in self.road_back(edge)[1:]]
            queued = [v for lanes in parts for lane in lanes for v in traci.lane.getLastStepVehicleIDs(lane)
                      if v != req.bus and self.queued(v)]
            road.update(queued_vehicles=len(queued), people_queued=round(sum(self.riders(v) for v in queued)),
                        queue_share=self.queue_share(parts), bus_approach=edge == bus_edge)
            road["cross"] = not road["along"] and not road["bus_approach"]
        message = self.bus_telemetry(req, view["entry"])
        eta, remaining = message["bus"]["eta_s"], view["remaining"]
        if view["green_now"]:
            arrives_on = "red" if view["eta"] > remaining else "green"
            message["spat"] = {"bus_phase_state": "green", "bus_green_ends_in_s": round(remaining)}
        else:
            starts = view["green_starts"]
            arrives_on = "red" if starts is None or view["eta"] < starts else "green"
            message["spat"] = {"bus_phase_state": message["signal"],
                               "bus_green_starts_in_s": round(starts) if starts is not None else None}
        exit_has_room = view["exit_room"] >= ROOM_NEEDED_M
        message.update(arrives_on=arrives_on, approaches=approaches, route_ahead=self.route_ahead(req.bus),
                       exit_room_m=None if view["exit_room"] == float("inf") else round(view["exit_room"], 1),
                       exit_has_room=exit_has_room, extension_cap_s=round(view["cap"], 1))
        across = sum(road["people_queued"] for road in approaches.values() if road["cross"])
        passengers = message["bus"]["people"]
        kind, seconds, how = self.tsp_plan(view)
        saved = cost = 0.0
        if kind == "extend":
            again = serving_start(phases, view["cur"], link, remaining)  # its next green, had this one ended
            saved, cost = max((again or 0.0) - view["eta"], 0.0), seconds
        elif kind == "early":
            saved = cost = min(seconds, max((view["green_starts"] or 0.0) - view["eta"], 0.0))
        message["person_delay"] = {"bus_seconds_saved": round(saved), "cross_seconds_lost": round(cost),
                                   "person_s_saved": round(passengers * saved), "person_s_lost": round(across * cost),
                                   "how": how}
        # the sentences, as ACMS's agent_transit_signal_priority.facts tells them
        said = {"bus": self.bus_sentence(message, signal=False),
                "arrives_on": f"As the signals stand, it arrives on {arrives_on}."}
        own = approaches.get(bus_edge)
        if own is not None:
            said["own_queue"] = f"Its own approach has {road_words.queue(own['queue_share'])}."
        cross = [road for road in approaches.values() if road["cross"]]
        if cross:
            longest = road_words.queue(max(road["queue_share"] for road in cross))
            said["cross_queues"] = (f"The cross streets have at most {longest}, with {road_words.people(across)} "
                                    f"queued on them in all.")
        said["more_people_on"] = ("More people are on the bus than waiting on the cross streets." if passengers > across
                                  else "No more people are on the bus than waiting on the cross streets.")
        said["exit_lane"] = ("The bus's exit lane is clear: the road it leaves by has room for it." if exit_has_room
                             else "The bus's exit lane is full: the road it leaves by has no room for it, so priority "
                                  "can't get it through.")
        said.update(road_words.route(message["route_ahead"], "bus"))
        estimate = message["person_delay"]
        gained, lost = estimate["person_s_saved"], estimate["person_s_lost"]
        said["estimate"] = (f"By the plan's timings priority gains nothing: {how}." if not saved and not cost else
                            f"By the plan's timings, {how} would save the bus's passengers about {gained} "
                            f"person-seconds and cost those queued across about {lost}, so it moves "
                            f"{'more' if gained > lost else 'fewer' if gained < lost else 'no more'} people.")
        return message, said

    def tsp_step(self, req):
        view = self.tsp_view(req)
        if view is None:
            return self.finish(req, "CROSSED")
        if self.now - req.release_at > REQUEST_TIMEOUT_S:
            return self.finish(req, "TIMEOUT")
        armed = next(r for r in self.active if r.option == "tsp" and r.place == req.place)
        if req.adjusted or armed is not req:
            return  # one adjustment per request, one request adjusting a signal at a time
        kind, seconds, why = self.tsp_plan(view)
        if kind == "extend" and view["remaining"] > 1.5 * self.dt:
            return  # extend at the end of the green, when the arrival is best known
        if kind == "none":
            return
        new_remaining = view["remaining"] + (seconds if kind == "extend" else -seconds)
        # the invariants, checked where the action is taken
        phase = view["phases"][view["cur"]]
        floor = min_green(phase, view["static"])
        assert is_green(phase.state) and seconds <= view["cap"] + 1e-6
        assert kind == "extend" or view["spent"] + new_remaining >= floor - 1e-6
        traci.trafficlight.setPhaseDuration(view["tls"], new_remaining)
        req.adjusted = True
        if view["static"]:
            self.debt[view["tls"]] = self.debt.get(view["tls"], 0.0) + (seconds if kind == "extend" else -seconds)
            self.last_phase[view["tls"]] = view["cur"]
        self.act(req, kind.upper(), seconds=round(seconds, 2), cap=round(view["cap"], 2), phase=view["cur"],
                 spent=round(view["spent"], 2), remaining_before=round(view["remaining"], 2), min_green=floor)

    def recover(self):
        """Pay back each signal's priority debt on its next greens, so a fixed-time program regains its cycle."""
        for tls, debt in list(self.debt.items()):
            cur = traci.trafficlight.getPhase(tls)
            if cur == self.last_phase.get(tls):
                continue
            self.last_phase[tls] = cur
            lg = self.logic(tls)
            phase = lg.phases[cur]
            if abs(debt) < self.dt or not is_green(phase.state):
                if abs(debt) < self.dt:
                    del self.debt[tls]
                continue
            if any(r.option == "tsp" and r.place == tls and r.adjusted for r in self.active):
                continue  # never claw back from a green a granted bus may still be using
            remaining = traci.trafficlight.getNextSwitch(tls) - self.now
            floor = min_green(phase, lg.type == 0)
            change = (-min(debt, RECOVER_FRACTION * phase.duration, max(0.0, remaining - floor)) if debt > 0
                      else min(-debt, RECOVER_FRACTION * phase.duration))
            if abs(change) >= self.dt:
                traci.trafficlight.setPhaseDuration(tls, remaining + change)
                self.debt[tls] = debt + change
                self.log_line({"type": "recover", "time_s": self.now, "tls": tls, "phase": cur,
                               "seconds": round(change, 2), "debt_left": round(self.debt[tls], 2)})

    # --- DBL: both mechanisms --------------------------------------------------------------------------------
    def dbl_entry(self, bus):
        """(the approach's edges, the signal at its end) this bus could have a DBL request for now, or None."""
        road, entry = traci.vehicle.getRoadID(bus), self.next_tls(bus)
        if not road or road.startswith(":") or entry is None or entry[2] > self.zone:
            return None
        links = traci.trafficlight.getControlledLinks(entry[0])[entry[1]]
        last = traci.lane.getEdgeID(links[0][0]) if links else None
        route, index = traci.vehicle.getRoute(bus), traci.vehicle.getRouteIndex(bus)
        if last not in route[index:]:
            return None
        end = route.index(last, index)
        if end + 1 >= len(route) or not self.lane_reaches(f"{last}_0", route[end + 1]):
            return None  # the bus can't go on from the kerb lane
        edges = []  # back from the signal to the bus, while the kerb lane runs on into the next edge's kerb lane
        for edge in reversed(route[index:end + 1]):
            runs_on = not edges or f"{edges[0]}_0" in (link[0] for link in traci.lane.getLinks(f"{edge}_0"))
            if traci.edge.getLaneNumber(edge) < 2 or not runs_on:
                return None  # not from here: the bus asks once it is on the part where the lane runs through
            edges.insert(0, edge)
        if self.option == "dbl" and not any(self.open_to_cars(f"{edge}_0") for edge in edges):
            return None  # already a bus lane: no general traffic to keep out
        if sum(traci.lane.getLength(f"{edge}_0") for edge in edges) < MIN_APPROACH_M:
            if (bus, last) not in self.seen:
                self.skipped.add((bus, last))
            return None
        return edges, entry[0]

    def open_to_cars(self, kerb):
        """Whether general traffic may use the lane in the scenario itself (a reservation held now aside)."""
        allowed = traci.lane.getAllowed(kerb)
        return kerb in self.held or not allowed or "passenger" in allowed

    def bus_at(self, req):
        """(index of its edge, position on it) of the bus on its approach, or None once it has left. Between two
        edges of the approach it is past the end of the first."""
        road = traci.vehicle.getRoadID(req.bus)
        if road in req.edges:
            return req.edges.index(road), traci.vehicle.getLanePosition(req.bus)
        if road.startswith(":"):
            behind = traci.vehicle.getRoute(req.bus)[traci.vehicle.getRouteIndex(req.bus)]
            if behind in req.edges[:-1]:
                return req.edges.index(behind), float("inf")
        return None

    def needs_kerb(self, vid, edges, index):
        """Whether a vehicle on edges[index] must be in the kerb lane there or further on, to make its turn."""
        route, at = traci.vehicle.getRoute(vid), traci.vehicle.getRouteIndex(vid)
        for step, edge in enumerate(edges[index:]):
            if route[at + step:at + step + 1] != (edge,) or at + step + 1 >= len(route):
                return False  # it leaves the approach before this edge, or ends on it
            if not self.lane_reaches(f"{edge}_1", route[at + step + 1]):
                return True
        return False

    def kerb_ahead(self, req):
        """Non-bus vehicles ahead of the bus in the approach's kerb lane: [(id, standing, must_stay, edge index)].
        ponytail: vehicles crossing between two of its edges are not seen; read the via lanes if that matters."""
        start, position = self.bus_at(req) or (0, -1)
        found = []
        for index in range(start, len(req.edges)):
            for vid in traci.lane.getLastStepVehicleIDs(f"{req.edges[index]}_0"):
                if vid == req.bus or self.vtype(vid)[0] in BUS_CLASSES:
                    continue  # a bus ahead is the lane's intended user, never an obstruction
                if index == start and traci.vehicle.getLanePosition(vid) <= position:
                    continue
                found.append((vid, self.standing(vid), self.needs_kerb(vid, req.edges, index), index))
        return found

    def dbl_context(self, req):
        """The approach's telemetry and its sentences: the reservation's (written as ACMS writes the clearance's),
        or ACMS's own for the clearance (ACMS/extensions/dynamic_bus_lane.words)."""
        edge, bus = req.place, req.bus
        entry = self.next_tls(bus)
        message = self.bus_telemetry(req, entry)
        message["approach"], message["lane"], message["approach_edges"] = edge, f"{edge}_0", req.edges
        message["bus"]["in_the_lane"] = message["bus"]["lane"] == 0
        ahead = self.kerb_ahead(req)
        message["lane_ahead"] = {"vehicles": len(ahead), "queued": sum(s for _, s, _, _ in ahead)}
        message["route_ahead"] = self.route_ahead(bus)
        on_bus = message["bus"]["people"]
        said = {"bus": self.bus_sentence(message)}
        if self.option == "dbl":
            start, position = self.bus_at(req)
            others = [(v, index) for index, part in enumerate(req.edges) for lane in self.edge_lanes(part)[1:]
                      for v in traci.lane.getLastStepVehicleIDs(lane)]
            ahead_in_others = [v for v, index in others if self.standing(v) and (
                index > start or index == start and traci.vehicle.getLanePosition(v) > position)]
            # held out: vehicles not yet in the kerb lane that must turn from it
            held = [v for v, index in others
                    if self.vtype(v)[0] not in BUS_CLASSES and self.needs_kerb(v, req.edges, index)]
            message.update(others_standing_ahead=len(ahead_in_others),
                           others_people_standing_ahead=round(sum(self.riders(v) for v in ahead_in_others)),
                           others_queue_share=self.queue_share([self.edge_lanes(e)[1:] for e in reversed(req.edges)]),
                           people_held=round(sum(self.riders(v) for v in held)))
            standing = message["lane_ahead"]["queued"]
            said["lane"] = (f"The kerb lane ahead of the bus is not free of standing traffic: {standing} vehicles "
                            f"stand in it, so the bus would only sit behind them." if standing else
                            f"The kerb lane ahead of the bus is free of standing traffic "
                            f"({message['lane_ahead']['vehicles']} vehicles moving in it)." if ahead else
                            "The kerb lane ahead of the bus is free of standing traffic: it is empty.")
            said["others"] = ("No traffic is queued in the other lanes ahead of the bus." if not ahead_in_others else
                              f"Traffic is queued in the other lanes ahead of the bus: "
                              f"{road_words.queue(message['others_queue_share'])}, with "
                              f"{road_words.people(message['others_people_standing_ahead'])} standing in them.")
            said["held"] = (f"Reserving the kerb lane would hold {road_words.people(message['people_held'])} out of "
                            f"it: vehicles that must turn from it.")
            said["more_people_on"] = ("More people are on the bus than would be held out of the kerb lane."
                                      if on_bus > message["people_held"] else
                                      "No more people are on the bus than would be held out of the kerb lane.")
        else:
            lanes_in = {in_lane for _, in_lane, _ in self.tls_links(req.tls)} - {message["lane"]}
            for other in {traci.lane.getEdgeID(lane) for lane in lanes_in} - {edge}:
                lanes_in.update(lane for part in self.road_back(other)[1:] for lane in self.edge_lanes(part))
            lanes_in.update(lane for part in req.edges[:-1] for lane in self.edge_lanes(part)[1:])
            held = round(sum(self.riders(v) for lane in lanes_in for v in traci.lane.getLastStepVehicleIDs(lane)
                             if v != bus))
            message["people_held"] = held
            lane = message["lane_ahead"]
            said["lane"] = (f"Traffic is queued in the bus's lane ahead of it ({lane['vehicles']} vehicles)."
                            if lane["queued"] else
                            f"Traffic is moving in the bus's lane ahead of it ({lane['vehicles']} vehicles)."
                            if lane["vehicles"] else "The bus's lane ahead of it is empty.")
            said["held"] = f"Clearing the lane would hold {road_words.people(held)} at red on the other lanes and approaches."
            said["more_people_on"] = ("More people are on the bus than would be held at red." if on_bus > held
                                      else "No more people are on the bus than would be held at red.")
        said.update(road_words.route(message["route_ahead"], "bus"))
        return message, said

    # reservation ------------------------------------------------------------------------------------------------
    def dbl_apply(self, req):
        if any(standing for _, standing, _, _ in self.kerb_ahead(req)):
            return self.finish(req, "REFUSED:obstructed")
        if traci.vehicle.getLaneIndex(req.bus) != 0:
            traci.vehicle.changeLane(req.bus, 0, DBL_MAX_S)
        req.adjusted = True
        self.reserve(req)

    def reserve(self, req):
        """Close the approach's kerb lane from the bus on, edge by edge: an edge closes once no general vehicle ahead
        of the bus is still in the kerb lane before it, which would otherwise be stopped at the closed edge, in the
        bus's way."""
        ahead = self.kerb_ahead(req)
        for index in range((self.bus_at(req) or (0, 0))[0], len(req.edges)):
            if any(at < index for _, _, _, at in ahead):
                break
            kerb = f"{req.edges[index]}_0"
            if not self.open_to_cars(kerb) or req.key in self.held.get(kerb, (None, ()))[1]:
                continue
            if kerb not in self.held:
                self.held[kerb] = [traci.lane.getDisallowed(kerb), set()]
            self.held[kerb][1].add(req.key)
            traci.lane.setAllowed(kerb, DBL_CLASSES)
            moved = [vid for vid, _, must_stay, at in ahead if at == index and not must_stay]
            for vid in moved:
                traci.vehicle.changeLane(vid, 1, 3.0)
            self.act(req, "RESERVE", lane=kerb, moved_out=moved)

    def dbl_step(self, req):
        at = self.bus_at(req)
        if at is None:
            return self.finish(req, "PASSED")
        if self.now - req.applied_at > DBL_MAX_S:
            return self.finish(req, "TIMEOUT")
        if any(standing for _, standing, _, _ in self.kerb_ahead(req)):
            return self.finish(req, "REVOKED:obstructed")
        self.release_lanes(req, req.edges[:at[0]])
        self.reserve(req)

    def release_lanes(self, req, edges):
        for kerb in (f"{edge}_0" for edge in edges):
            if req.key in self.held.get(kerb, (None, ()))[1]:
                self.held[kerb][1].discard(req.key)
                if not self.held[kerb][1]:
                    traci.lane.setDisallowed(kerb, self.held.pop(kerb)[0])
                    self.act(req, "RELEASE", lane=kerb)

    # clearance --------------------------------------------------------------------------------------------------
    def clear_grant(self, req):
        """A granted clearance: the bus keeps to the kerb lane; the junction serves it when free."""
        if traci.vehicle.getLaneIndex(req.bus) != 0:
            traci.vehicle.changeLane(req.bus, 0, DBL_MAX_S)
        req.eta_at = self.now + self.eta(req.bus, self.next_tls(req.bus)[2])

    def clear_waiting(self, tls):
        """Granted requests at a junction whose bus is still on its approach, soonest first."""
        found = [r for r in self.active if r.option == "dbl-clear" and r.tls == tls and r is not
                 (self.clearing.get(tls) or {}).get("req")]
        return sorted(found, key=lambda r: r.eta_at)

    def clear_intervals(self, tls):
        """(amber, all-red) seconds for a clearance: the program's own, else the defaults."""
        phases = self.logic(tls).phases
        amber = next((p.duration for p in phases if "y" in p.state), AMBER_DEFAULT_S)
        all_red = next((p.duration for p in phases if not set(p.state) - set("rs")), ALL_RED_DEFAULT_S)
        return amber, all_red

    def clear_start(self, tls, req):
        """Take the junction off its program: end its greens (after their minimum), amber, all-red."""
        lg = self.logic(tls)
        cur = traci.trafficlight.getPhase(tls)
        spent = traci.trafficlight.getSpentDuration(tls)
        state = traci.trafficlight.getRedYellowGreenState(tls)
        amber, all_red = self.clear_intervals(tls)
        position = sum(p.duration for p in lg.phases[:cur]) + spent  # where the program's own cycle stands
        self.clearing[tls] = {"req": req, "mode": "to_red", "since": self.now, "program": lg.programID,
                              "cycle": sum(p.duration for p in lg.phases), "position": position,
                              "position_at": self.now, "amber": amber, "all_red": all_red, "state": state,
                              "phase_floor": min_green(lg.phases[cur], lg.type == 0) - spent
                              if is_green(lg.phases[cur].state) else None,
                              "remaining": traci.trafficlight.getNextSwitch(tls) - self.now}
        self.act(req, "CLEAR_START", junction=tls)

    def clear_set(self, tls, mode, state):
        clearing = self.clearing[tls]
        clearing.update(mode=mode, since=self.now, state=state)
        traci.trafficlight.setRedYellowGreenState(tls, state)

    def clear_step(self, tls):
        """One step of a junction's clearance: to_red (the running green to its minimum, or the running amber or
        all-red to its end) -> amber -> all_red -> clear (only the kerb lane's links green) -> lane_amber ->
        lane_all_red -> the next granted clearance here, or the program where its cycle stands."""
        clearing = self.clearing[tls]
        req, mode, since = clearing["req"], clearing["mode"], self.now - clearing["since"]
        state = clearing["state"]
        reds = "r" * len(state)
        bus_gone = req.end is not None or req.bus not in self.live or self.bus_at(req) is None
        if mode == "to_red":
            if clearing["phase_floor"] is not None:  # a green: it keeps its minimum, then amber
                if since >= clearing["phase_floor"] - 1e-9:
                    self.clear_set(tls, "amber", "".join("y" if c in "Gg" else "r" for c in state))
            elif since >= clearing["remaining"] - 1e-9:  # an amber or all-red: it runs to its end
                self.clear_set(tls, "all_red", reds)
            else:  # hold what is shown (the program would move on), greens turned amber should there be any
                traci.trafficlight.setRedYellowGreenState(tls, "".join("y" if c in "Gg" else c for c in state))
        elif mode == "amber" and since >= clearing["amber"] - 1e-9:
            self.clear_set(tls, "all_red", reds)
        elif mode == "all_red" and since >= clearing["all_red"] - 1e-9:
            if bus_gone:  # it went through before its lane was cleared
                return self.clear_done(tls)
            kerb = f"{req.place}_0"
            green = ["r"] * len(state)
            for index, in_lane, _ in self.tls_links(tls):
                if in_lane == kerb:
                    green[index] = "G"
            self.clear_set(tls, "clear", "".join(green))
            self.act(req, "LANE_GREEN", junction=tls, links=[i for i, c in enumerate(green) if c == "G"])
        elif mode == "clear" and (bus_gone or since >= DBL_MAX_S - 1e-9):
            self.clear_set(tls, "lane_amber", "".join("y" if c == "G" else "r" for c in state))
        elif mode == "lane_amber" and since >= clearing["amber"] - 1e-9:
            self.clear_set(tls, "lane_all_red", reds)
        elif mode == "lane_all_red" and since >= clearing["all_red"] - 1e-9:
            self.clear_done(tls)

    def clear_done(self, tls):
        """After all-red: back to the program, which then runs a whole cycle before the next clearance here."""
        clearing = self.clearing[tls]
        req = clearing["req"]
        if req.end is None:
            self.finish(req, "CLEARED" if clearing["mode"] == "lane_all_red" else "PASSED_BEFORE_GREEN")
        self.lockout[tls] = self.now + clearing["cycle"]
        # back to the program, where its own cycle would be now; an amber or all-red there is skipped to the
        # next green (it follows our all-red), and that green keeps at least its minimum
        lg = next(lg for lg in traci.trafficlight.getAllProgramLogics(tls) if lg.programID == clearing["program"])
        position = (clearing["position"] + self.now - clearing["position_at"]) % clearing["cycle"]
        index, start = 0, 0.0
        while start + lg.phases[index].duration <= position:
            start += lg.phases[index].duration
            index += 1
        left = lg.phases[index].duration - (position - start)
        while not is_green(lg.phases[index].state):
            index = (index + 1) % len(lg.phases)
            left = lg.phases[index].duration
        left = max(left, min_green(lg.phases[index], lg.type == 0))
        traci.trafficlight.setProgram(tls, clearing["program"])
        traci.trafficlight.setPhase(tls, index)
        traci.trafficlight.setPhaseDuration(tls, left)
        del self.clearing[tls]
        self.log_line({"type": "resume", "time_s": self.now, "tls": tls, "phase": index, "seconds": round(left, 2)})

    def clear_steps(self):
        for tls in {r.tls for r in self.active if r.option == "dbl-clear"} | set(self.clearing):
            if tls not in self.clearing and self.now >= self.lockout.get(tls, 0.0):
                waiting = [r for r in self.clear_waiting(tls)
                           if r.bus in self.live and self.bus_at(r) is not None]
                if waiting:
                    self.clear_start(tls, waiting[0])
            if tls in self.clearing:
                self.clear_step(tls)
        for req in [r for r in self.active if r.option == "dbl-clear"]:
            serving = (self.clearing.get(req.tls) or {}).get("req") is req
            if not serving and (req.bus not in self.live or self.bus_at(req) is None):
                self.finish(req, "PASSED")  # it left before its turn came

    # --- requests -----------------------------------------------------------------------------------------------
    def act(self, req, kind, **details):
        req.actions.append({"time_s": round(self.now, 2), "action": kind, **details})
        print(f"  t={self.now:7.1f}  {req.key}: {kind} {details}")

    def finish(self, req, end):
        req.end = {"time_s": round(self.now, 2), "how": end}
        if req.option == "dbl" and req.adjusted:
            self.release_lanes(req, req.edges)
        for queue in (self.pending, self.answered, self.active):
            if req in queue:
                queue.remove(req)
        self.records.append(req)
        self.log_line(req.record())

    def log_line(self, record):
        self.log.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self.log.flush()

    def check_in(self, buses):
        for bus in buses:
            if self.option == "tsp":
                entry = self.next_tls(bus)
                if entry is None or entry[2] > self.zone:
                    continue
                place, tls, edges = entry[0], entry[0], ()
            else:
                found = self.dbl_entry(bus)
                if found is None:
                    continue
                edges, tls = found
                place = edges[-1]
            if (bus, place) not in self.seen:
                self.seen.add((bus, place))
                self.pending.append(Request(self.option, bus, place, tls, self.now, edges))

    def still_valid(self, req):
        try:
            if req.bus not in self.live:
                return False
            if self.option == "tsp":
                return self.tsp_view(req) is not None
            return self.bus_at(req) is not None
        except traci.TraCIException:
            return False

    def context(self, req):
        return self.tsp_context(req, self.tsp_view(req)) if self.option == "tsp" else self.dbl_context(req)

    def ask_next(self):
        """Ask pending requests: never/always all at once, a model one at a time, soonest arrival first."""
        for req in list(self.pending):
            if not self.still_valid(req):
                self.finish(req, "GONE_BEFORE_ASKED")
        if not self.decider.asks_a_model:
            for req in list(self.pending):
                self.pending.remove(req)
                req.t0 = self.now
                req.telemetry, req.sentences = self.context(req)
                req.decider = self.decider
                req.result = self.decider.decide(self.option, req.sentences, req.tls)
                self.answer(req)
            return
        if self.asking is not None or not self.pending:
            return
        req = min(self.pending, key=self.soonest)
        self.pending.remove(req)
        req.t0 = self.now
        req.telemetry, req.sentences = self.context(req)
        req.wall0, req.decider = time.perf_counter(), self.decider
        self.asking = req
        threading.Thread(target=self._ask, args=(req,), daemon=True).start()

    def soonest(self, req):
        entry = self.next_tls(req.bus)
        return self.eta(req.bus, entry[2]) if entry else float("inf")

    def _ask(self, req):
        req.result = req.decider.decide(self.option, req.sentences, req.tls)

    def answer(self, req):
        req.release_at = req.t0 + req.result["latency_s"]
        r = req.result
        print(f"  t={self.now:7.1f}  {req.key}: {'TRUE' if r['answer'] else 'FALSE'} ({r['status']}, "
              f"{r['latency_s']:.2f} s){' ' + r['reason'] if r['reason'] else ''}"
              f"{' [' + r['guard'] + ']' if r.get('guard') and r['guard'] != 'accepted' else ''}"
              f"{' ' + r['error'] if r['error'] else ''}")
        self.answered.append(req)

    def pace(self):
        """Real time (the default): the simulation keeps to the wall clock, one simulated second per second, because
        the model thinks in real time. A run that falls behind (a heavy step) is not hurried to catch up.
        --fast: full speed, except that while a model call runs the simulation never gets ahead of the question's
        time plus the wall time elapsed, so the answer still lands at question time + its latency."""
        if self.realtime:
            lead = (self.now + self.dt - self.sim0) - (time.perf_counter() - self.wall0)
            if lead > 0:
                time.sleep(lead)
            elif lead < -1.0:
                self.sim0, self.wall0 = self.now + self.dt, time.perf_counter()  # behind: re-anchor, never sprint
            return
        req = self.asking
        while req is not None and req.result is None and \
                self.now + self.dt > req.t0 + (time.perf_counter() - req.wall0):
            time.sleep(0.002)

    def change_decider(self, decider):
        """Hand the decisions to another decider from now on; a question already asked keeps its own answer."""
        self.decider = decider
        self.changes.append({"time_s": round(self.now, 2), **{
            k: v for k, v in decider.settings().items() if k in ("decider", "model")}})
        self.log_line({"type": "decider", **self.changes[-1]})

    def step(self):
        """Everything after one simulation step."""
        self.now = traci.simulation.getTime()
        self.teleports += traci.simulation.getStartingTeleportNumber()
        for vid in traci.simulation.getDepartedIDList():
            self.riders(vid)
            self.is_bus[vid] = self.vtype(vid)[0] in BUS_CLASSES
        self.live = set(traci.vehicle.getIDList())
        buses = [vid for vid in self.live if self.is_bus.get(vid)]
        if self.asking is not None and self.asking.result is not None:
            req, self.asking = self.asking, None
            self.answer(req)
        for req in [r for r in self.answered if r.release_at <= self.now + 1e-9]:
            self.answered.remove(req)
            if not req.result["answer"]:
                self.finish(req, "FALSE")
            elif not self.still_valid(req):
                self.finish(req, "LATE")
            else:
                req.applied_at = self.now
                self.active.append(req)
                if self.option == "dbl":
                    self.dbl_apply(req)
                elif self.option == "dbl-clear":
                    self.clear_grant(req)
        self.check_in(buses)
        self.ask_next()
        if self.option == "dbl-clear":
            self.clear_steps()
            return
        for req in list(self.active):
            try:
                (self.tsp_step if self.option == "tsp" else self.dbl_step)(req)
            except traci.TraCIException:
                self.finish(req, "VANISHED")
        if self.option == "tsp":
            self.recover()

    live = set()

    def close(self):
        for req in list(self.pending + self.answered + self.active):
            self.finish(req, "SIMULATION_ENDED")
        if self.asking is not None:
            self.finish(self.asking, "SIMULATION_ENDED")
        for kerb, (disallowed, _) in list(self.held.items()):
            traci.lane.setDisallowed(kerb, disallowed)
        self.held.clear()


# --- the run ----------------------------------------------------------------------------------------------------------

def summarise(tripinfo, ctl, wall_s):
    groups = {"bus": [0.0, 0.0, 0.0, 0], "other": [0.0, 0.0, 0.0, 0]}  # pax, pax*timeLoss, pax*(+departDelay), n
    for trip in sumolib.xml.parse(str(tripinfo), "tripinfo"):
        pax = ctl.pax.get(trip.id, DEFAULT_OCCUPANCY)
        group = groups["bus" if ctl.is_bus.get(trip.id) else "other"]
        loss, wait = float(trip.timeLoss), float(trip.departDelay)
        group[0] += pax
        group[1] += pax * loss
        group[2] += pax * (loss + wait)
        group[3] += 1
    summary = {}
    for name, (pax, loss, total, count) in groups.items():
        summary[name] = {"trips": count, "people": pax,
                         "mean_time_loss_s_per_person": round(loss / pax, 2) if pax else None,
                         "mean_time_loss_incl_depart_delay_s_per_person": round(total / pax, 2) if pax else None,
                         "person_hours_time_loss": round(loss / 3600, 2),
                         "person_hours_incl_depart_delay": round(total / 3600, 2)}
    pax_all = groups["bus"][0] + groups["other"][0]
    summary["all"] = {
        "people": pax_all,
        "mean_time_loss_s_per_person": round((groups["bus"][1] + groups["other"][1]) / pax_all, 2) if pax_all else None,
        "mean_time_loss_incl_depart_delay_s_per_person":
            round((groups["bus"][2] + groups["other"][2]) / pax_all, 2) if pax_all else None}
    answered = [r for r in ctl.records if r.result]
    latencies = sorted(r.result["latency_s"] for r in answered if r.result["status"] in ("OK", "HELD_FALSE"))
    ends, actions = {}, {}
    for r in ctl.records:
        how = r.end["how"] if r.end else "?"
        ends[how] = ends.get(how, 0) + 1
        for a in r.actions:
            actions[a["action"]] = actions.get(a["action"], 0) + 1
    summary["decisions"] = {
        "requests": len(ctl.records), "answered": len(answered), "skipped_short_approach": len(ctl.skipped),
        "true": sum(1 for r in answered if r.result["answer"]),
        "held_false": sum(1 for r in answered if r.result["status"] == "HELD_FALSE"),
        "latency_p50_s": round(median(latencies), 3) if latencies else None,
        "latency_p95_s": round(latencies[int(0.95 * (len(latencies) - 1))], 3) if latencies else None,
        "actions": actions, "ends": ends}
    summary["teleports"] = ctl.teleports
    summary["wall_time_s"] = round(wall_s, 1)
    return summary


def choose(title, options, default=0):
    print(f"\n{title}")
    for index, label in enumerate(options, start=1):
        print(f"  [{index}] {label}{'  (default)' if index - 1 == default else ''}")
    while True:
        text = input("> ").strip()
        if not text:
            return default
        if text.isdigit() and 1 <= int(text) <= len(options):
            return int(text) - 1
        print("  pick a number from the list")


def menu(args):
    """Ask for whatever the command line did not give."""
    print("sumoLLM: System 1 or System 2 activates TSP or DBL for the buses of a SUMO scenario")
    while not args.cfg:
        text = input("\nSUMO scenario (.sumocfg path, or drag the file here): ").strip().strip('"')
        if text and Path(text).is_file():
            args.cfg = text
        else:
            print("  not a file")
    if not args.option:
        args.option = OPTIONS[choose("Option", [
            "TSP: transit signal priority",
            "DBL, lane reservation: the kerb lane closed to general traffic while the bus passes (ACMS-TC paper)",
            "DBL, clearance: the kerb lane given its own green to flush the queue ahead of the bus (ACMS)"])]
    if not args.decider:
        args.decider = decide.Decider.KINDS[choose("Decider", [
            "Baseline (never: no priority)", "Always-yes (every request TRUE)",
            "Rule (no model: TRUE when every fact System 1 is asked about holds)",
            "System 1: typed yes/no questions (Jev, or an Ollama decision model such as Laya)",
            "System 2: a chat model calling a decide tool (Ollama, Gemini, Grok, OpenAI, llama.cpp)"], default=4)]
    if args.decider in ("system1", "system2") and not args.model:
        models = decide.available_models(args.decider)
        print("\nModel: a number, or type a name"
              + (" (jev, or an Ollama decision model)" if args.decider == "system1" else
                 " (an Ollama model, gemini-*/grok-*/gpt-*, llamacpp[:alias] or a .gguf path)"))
        for index, name in enumerate(models, start=1):
            print(f"  [{index}] {name}")
        while not args.model:
            text = input("> ").strip().strip('"')
            args.model = models[int(text) - 1] if text.isdigit() and 1 <= int(text) <= len(models) else text
    if args.gui is None:
        args.gui = choose("Run", ["sumo-gui (watch it)", "headless (fastest)"]) == 0
    if args.seed is None:
        text = input("\nSeed [42]: ").strip()
        args.seed = int(text) if text.isdigit() else 42


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     epilog="Unrecognised arguments are passed to SUMO.")
    parser.add_argument("--cfg", help="the SUMO scenario (.sumocfg)")
    parser.add_argument("--option", choices=OPTIONS)
    parser.add_argument("--decider", choices=decide.Decider.KINDS)
    parser.add_argument("--model", help="System 1: jev or an Ollama decision model; System 2: an Ollama model, "
                                        "gemini-*, grok-*, gpt-*, llamacpp[:alias] or a .gguf")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--gui", dest="gui", action="store_true", default=None)
    view.add_argument("--headless", dest="gui", action="store_false")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--zone", type=float, help="check-in distance to the stop line, m (TSP 100, DBL 250)")
    parser.add_argument("--fast", action="store_true",
                        help="run as fast as possible instead of the real clock (decisions still land after their "
                             "measured latency); for tests and batches")
    parser.add_argument("--out", help="output folder (default runs/<scenario>_<option>_<decider>_<seed>_<time>)")
    args, sumo_extra = parser.parse_known_args(argv)
    needs_model = args.decider in ("system1", "system2")
    asked = False  # whether someone sat at the menu
    if not (args.cfg and args.option and args.decider and args.gui is not None and args.seed is not None
            and (args.model or not needs_model)):
        if not sys.stdin.isatty():
            parser.error("--cfg, --option, --decider, --gui/--headless, --seed (and --model for system1/system2) "
                         "are needed")
        menu(args)
        asked = True
    out, saved, ended_early = execute(args, sumo_extra)
    if saved and (asked or args.gui and sys.stdin.isatty()):  # someone is there; scripts and tests are not held up
        copy = workbook.offer_export(saved)
        print(f"exported to {copy}" if copy else "no copy exported")
    if ended_early is not None:
        sys.exit(f"INCOMPLETE: SUMO closed at t={ended_early:g}")
    return out


def execute(args, sumo_extra=(), decider=None, watch=None):
    """One run, from the scenario to its workbook: (its folder, the workbook or None, when it was cut short or None).
    watch(ctl), if given, is called after every step on this thread, and once with None before SUMO starts; it returns
    False to stop the run (gui.py)."""
    cfg = Path(args.cfg).resolve()
    decider = decider or decide.Decider(args.decider, args.model)
    who = args.decider if not decider.asks_a_model else f"{args.decider}-" + "".join(
        c if c.isalnum() or c in "-." else "-" for c in Path(args.model).name)
    out = Path(args.out) if args.out else HERE / "runs" / (
        f"{cfg.stem.replace('.sumocfg', '')}_{args.option}_{who}_{args.seed}_{datetime.now():%Y%m%d_%H%M%S}")
    out.mkdir(parents=True, exist_ok=True)
    tripinfo = out / "tripinfo.xml"
    zone = args.zone if args.zone else ZONE_M[args.option]

    if decider.asks_a_model:
        print(f"warming up {args.model} ...")
        error = (decider.warm_up(args.option) or {}).get("error")
        if error and watch:  # someone is at the panel: tell them, rather than run a baseline under the model's name
            shutil.rmtree(out) if not any(out.iterdir()) else None
            raise RuntimeError(f"{args.model} doesn't answer: {error}")
        if error:
            print(f"WARNING: {args.model} doesn't answer ({error}); its failed answers are held FALSE")
    if watch and watch(None) is False:
        shutil.rmtree(out) if not any(out.iterdir()) else None
        raise RuntimeError("stopped before SUMO started")
    binary = sumolib.checkBinary("sumo-gui" if args.gui else "sumo")
    cmd = [binary, "-c", str(cfg), "--seed", str(args.seed), "--tripinfo-output", str(tripinfo),
           "--tripinfo-output.write-unfinished", "true", *sumo_extra]
    if args.option == "dbl":
        # SUMO checks a vehicle's route against the lanes as they are when it loads it, and quits if the only lane for
        # its turn is a kerb lane closed just then. The lane opens again (DBL_MAX_S), so that is no error.
        cmd += ["--ignore-route-errors", "true"]
    if args.gui:
        cmd += ["--start", "--quit-on-end"]
    print(f"\n{args.option.upper()} | decider {who} | seed {args.seed} | "
          f"{'fast' if args.fast else 'real-time clock'} | {cfg}\noutput: {out}\n")

    traci.start(cmd)
    wall0 = time.perf_counter()
    with open(out / "decisions.jsonl", "w", encoding="utf-8") as log:
        ctl = Controller(args.option, decider, zone, log, realtime=not args.fast)
        ctl.log_line({
            "type": "header", "date": datetime.now().isoformat(timespec="seconds"),
            "sumo_version": traci.getVersion()[1], "cfg": str(cfg),
            "cfg_sha256": hashlib.sha256(cfg.read_bytes()).hexdigest(), "sumo_command": cmd,
            "option": args.option, "seed": args.seed, "clock": "fast" if args.fast else "real time", "zone_m": zone,
            "cap_fraction": CAP_FRACTION, "min_green_s": MIN_GREEN_S,
            "min_approach_m": MIN_APPROACH_M, "room_needed_m": ROOM_NEEDED_M,
            "dbl_max_s": DBL_MAX_S, "occupancy_defaults": OCCUPANCY, **decider.settings()})
        end = traci.simulation.getEndTime()
        ended_early = None
        try:
            while traci.simulation.getMinExpectedNumber() > 0 and (end < 0 or ctl.now < end - 1e-9):
                ctl.pace()
                traci.simulationStep()
                ctl.step()
                if watch and watch(ctl) is False:
                    ended_early = ctl.now
                    break
            ctl.close()
        except traci.FatalTraCIError:
            ended_early = ctl.now
            print(f"SUMO closed at t={ctl.now:g} (window shut, or an error above): the run ends here.")
            for req in ctl.pending + ctl.answered + ctl.active:
                ctl.records.append(req)
        finally:
            try:
                traci.close()
            except Exception:
                pass
            decider.close()
        try:
            summary = summarise(tripinfo, ctl, time.perf_counter() - wall0)
        except Exception as exc:  # a run cut short (window closed) can leave tripinfo unfinished
            summary = {"error": f"no summary: {type(exc).__name__}: {exc}", "requests": len(ctl.records)}
        summary["ended_early_at_s"] = ended_early  # not None: the run is incomplete, don't compare it
        if ctl.changes:
            summary["decider_changed_during_run"] = ctl.changes
        ctl.log_line({"type": "summary", **summary})
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n" + json.dumps(summary, indent=2))
    print(f"\nwritten to {out}")
    saved = None
    try:
        saved = workbook.save(out, ctl.pax, ctl.is_bus)
        print(f"Excel: {saved}")
    except Exception as exc:  # the run's own files are already written
        print(f"no Excel workbook: {type(exc).__name__}: {exc}")
    return out, saved, ended_early


if __name__ == "__main__":
    main()
