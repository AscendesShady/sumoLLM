"""sumoLLM: an AI model, a rule or a person decides, bus by bus, whether a control (controls/: transit signal priority,
a dynamic bus lane, or one added there) acts for the buses of any SUMO scenario, over TraCI, the way ACMS's extensions ask.

The network is indexed first (network.py: signals, lanes, lengths, greens, roads). Each bus that comes near a signal then
raises one request. The control reads its telemetry from SUMO and tells it as sentences without numbers (words.py); the
decider (decide.py) answers TRUE or FALSE. TRUE only permits: the control acts within its own limits or not at all.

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

import controls
import decide
import words
import workbook
from network import HEADWAY_S, MIN_APPROACH_M, Network

HERE = Path(__file__).resolve().parent
OPTIONS = tuple(controls.ALL)
QUEUED_MPS = 5.0 / 3.6  # slower than this counts as standing or crawling (ACMS QUEUED_KMH)
BUS_CLASSES = ("bus", "coach")
OCCUPANCY = {"bus": 45, "coach": 45, "truck": 1, "trailer": 1, "delivery": 1}  # the paper's; vType param wins
DEFAULT_OCCUPANCY = 4
SIGNAL_WORDS = {"G": "green", "g": "green", "y": "amber", "Y": "amber", "r": "red", "s": "red", "u": "red-amber"}
SIGNAL_LETTERS = {"G": "G", "g": "G", "y": "Y", "Y": "Y"}  # road_words' letters; anything else is red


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
        self.kept_to = None  # DBL: the number of the kerb lane the bus was last sent to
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
        self.net = Network()  # before the clock starts
        self.control = controls.ALL[option](self)
        self.sim0, self.wall0 = traci.simulation.getTime(), time.perf_counter()
        self.dt = traci.simulation.getDeltaT()
        self.now = traci.simulation.getTime()
        self.types, self.pax, self.is_bus = {}, {}, {}
        self.seen = set()
        self.skipped = set()  # (bus, signal edge) of DBL approaches too short to act on: never asked about
        self.pending, self.answered, self.active = [], [], []
        self.asking = None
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

    def standing(self, vid):
        return traci.vehicle.getSpeed(vid) < QUEUED_MPS

    def queued(self, vid):
        """Standing in traffic: a bus dwelling at its stop is not a queue."""
        return self.standing(vid) and not traci.vehicle.isStopped(vid)

    def queue_share(self, parts):
        """The longest queue on a road as a share of its length: its queued vehicles and their gaps (HCM's queue
        storage ratio, as ACMS's Simulation._queue_share), the fullest lane of each edge added up along the road.
        parts: the lanes to look at on each edge, from the signal back."""
        def queue_m(lane):
            return sum(traci.vehicle.getLength(vid) + traci.vehicle.getMinGap(vid)
                       for vid in traci.lane.getLastStepVehicleIDs(lane) if self.queued(vid))
        length = sum(self.net.length(lanes[0]) for lanes in parts)
        return round(min(sum(max(map(queue_m, lanes)) for lanes in parts) / max(length, MIN_APPROACH_M), 1.0), 2)

    def saturation(self, edge, lanes):
        """The queue at a signal against what one green lets through (1: just all of it): the worst of its lanes, or the
        whole road's queue shared over them, whichever is more.
        ponytail: from the queue standing now, not a measured arrival flow; HCM's v/c needs a cycle or more of counting."""
        served = {lane: max(self.net.green_s(lane) / HEADWAY_S, 0.1) for lane in lanes}
        standing = lambda lane: sum(map(self.queued, traci.lane.getLastStepVehicleIDs(lane)))  # noqa: E731
        queues = {lane: standing(lane) for lane in lanes}
        behind = sum(standing(lane) for part in self.net.road_back(edge)[1:] for lane in self.net.lanes(part))
        return round(min(max(*(queues[lane] / served[lane] for lane in lanes),
                             (sum(queues.values()) + behind) / sum(served.values())), 9.99), 2)

    def road_state(self, edge):
        """The road into a signal, as words.road tells it."""
        lanes = self.net.approaches[edge][1] if edge in self.net.approaches else self.net.lanes(edge)
        return {"queue_share": self.queue_share([self.net.lanes(part) for part in self.net.road_back(edge)]),
                "saturation": self.saturation(edge, lanes) if edge in self.net.approaches else 0.0}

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
            if entry[0] in self.net.rail:
                break  # a level crossing comes first: no priority there, nor beyond it until the bus is over
            if tls is None or entry[0] == tls:
                return entry
            break  # only the next signal counts: a request for a later one waits for its own check-in
        return None

    def route_ahead(self, bus):
        """The next signalised junctions on the bus's route after the one it approaches (up to two), as ACMS's
        Simulation.route_ahead gives them: the queue on its road, its signal for the bus, and whether a lane is being
        cleared there."""
        found = []
        ahead = [entry for entry in traci.vehicle.getNextTLS(bus) if entry[0] not in self.net.rail]
        for tls, link, distance, state_now in ahead[1:3]:
            links = traci.trafficlight.getControlledLinks(tls)[link]
            edge = traci.lane.getEdgeID(links[0][0]) if links else None
            state = self.road_state(edge) if edge else {"queue_share": 0.0, "saturation": 0.0}
            clearing = self.control.busy(tls, self.net.road_back(edge) if edge else [])
            found.append({"junction": tls, "from_signal": self.net.signal_behind(edge) if edge else None,
                          "distance_m": round(distance), **state,
                          "signal": SIGNAL_LETTERS.get(state_now, "R"), "priority": "dbl" if clearing else None})
        return found

    def bus_sentence(self, telemetry, signal=False):
        bus = telemetry["bus"]
        said = (f"The bus is {words.load(bus['load'])}, {words.where(bus['distance_m'] / self.zone)}, and reaches the "
                f"stop line {words.when(bus['eta_s'])}")
        return said + (f"; the signal ahead of it is {telemetry['signal']}." if signal else ".")

    def bus_telemetry(self, req, entry):
        _, _, distance, state = entry
        eta = self.eta(req.bus, distance)
        return {"bus": {"id": req.bus, "line": traci.vehicle.getLine(req.bus), "people": round(self.riders(req.bus)),
                        "load": round(self.riders(req.bus) / max(traci.vehicle.getPersonCapacity(req.bus), 1), 2),
                        "distance_m": round(distance), "speed_kmh": round(traci.vehicle.getSpeed(req.bus) * 3.6),
                        "eta_s": round(eta), "lane": traci.vehicle.getLaneIndex(req.bus)},
                "junction": entry[0], "time_s": round(self.now, 1), "signal": SIGNAL_WORDS.get(state, "red")}

    # --- requests -----------------------------------------------------------------------------------------------
    def act(self, req, kind, **details):
        req.actions.append({"time_s": round(self.now, 2), "action": kind, **details})
        print(f"  t={self.now:7.1f}  {req.key}: {kind} {details}")

    def finish(self, req, end):
        req.end = {"time_s": round(self.now, 2), "how": end}
        self.control.finished(req)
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
            found = self.control.place(bus)
            if found is None:
                continue
            place, tls, edges = found
            if (bus, place) not in self.seen:
                self.seen.add((bus, place))
                self.pending.append(Request(self.option, bus, place, tls, self.now, edges))

    def still_valid(self, req):
        try:
            return req.bus in self.live and self.control.valid(req)
        except traci.TraCIException:
            return False

    def ask_next(self):
        """Ask pending requests: never/always all at once, a model one at a time, soonest arrival first."""
        for req in list(self.pending):
            if not self.still_valid(req):
                self.finish(req, "GONE_BEFORE_ASKED")
        if not self.decider.asks_a_model:
            for req in list(self.pending):
                self.pending.remove(req)
                req.t0 = self.now
                req.telemetry, req.sentences = self.control.context(req)
                req.decider = self.decider
                req.result = self.decider.decide(self.option, req.sentences, req.tls)
                self.answer(req)
            return
        if self.asking is not None or not self.pending:
            return
        req = min(self.pending, key=self.soonest)
        self.pending.remove(req)
        req.t0 = self.now
        req.telemetry, req.sentences = self.control.context(req)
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
                self.control.grant(req)
        self.check_in(buses)
        self.ask_next()
        self.control.step()

    live = set()

    def close(self):
        for req in list(self.pending + self.answered + self.active):
            self.finish(req, "SIMULATION_ENDED")
        if self.asking is not None:
            self.finish(self.asking, "SIMULATION_ENDED")
        self.control.close()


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
        args.option = OPTIONS[choose("Control", [f"{c.name}: {c.help}" for c in controls.ALL.values()])]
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
    parser.add_argument("--option", choices=list(controls.ALL))
    parser.add_argument("--decider", choices=decide.Decider.KINDS)
    parser.add_argument("--model", help="System 1: jev or an Ollama decision model; System 2: an Ollama model, "
                                        "gemini-*, grok-*, gpt-*, llamacpp[:alias] or a .gguf")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--gui", dest="gui", action="store_true", default=None)
    view.add_argument("--headless", dest="gui", action="store_false")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--zone", type=float, help="check-in distance to the stop line, m (default: the control's own)")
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
    zone = args.zone if args.zone else controls.ALL[args.option].zone_m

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
    cmd += controls.ALL[args.option].sumo_args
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
            **ctl.control.knobs, "occupancy_defaults": OCCUPANCY, **decider.settings()})
        (out / "network.json").write_text(json.dumps(ctl.net.index(), indent=1), encoding="utf-8")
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
