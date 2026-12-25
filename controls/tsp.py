"""Transit signal priority: one adjustment per request, by setPhaseDuration on the running green only: extend the bus's
green by at most CAP_FRACTION of it, or end the conflicting green early, never below its minimum green. Amber, all-red and
the phase order are SUMO's program's. Refused while the bus's exit lane has no room. What a grant adds or removes is paid
back on the following greens (at most RECOVER_FRACTION of each)."""

import traci

import words
from controls import MORE_RULE, ROUTE_QUESTIONS, ROUTE_RULES, Control, tool
from network import is_green

CAP_FRACTION = 0.2  # an adjustment is at most this share of the green it changes
RECOVER_FRACTION = 0.2  # a recovery changes a later green by at most this share
MIN_GREEN_S = 5.0
ROOM_NEEDED_M = 14.5  # on the bus's exit lane: a 12 m bus and its gap (ACMS ROOM_NEEDED_M)
REQUEST_TIMEOUT_S = 120.0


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


class Tsp(Control):
    id, name, order = "tsp", "TSP", 1
    help = "Longer or earlier green for the bus"
    zone_m = 100.0  # the paper's
    knobs = {"cap_fraction": CAP_FRACTION, "min_green_s": MIN_GREEN_S, "room_needed_m": ROOM_NEEDED_M}
    told = {"EXTEND": "green extended", "EARLY": "green brought forward"}
    rules = {"exit_clear": ("exit_lane", "exit lane is clear"), **MORE_RULE, **ROUTE_RULES}
    questions = {"exit_clear": "Is the bus's exit lane clear?",
                 "more_on_bus": "Are more people on the bus than waiting on the cross streets?", **ROUTE_QUESTIONS}
    tool = tool("decide_tsp", "Your decision for this bus's priority request: allow transit signal priority "
                "for it, or keep the signal plan.", "allow TSP for this bus", "keep the plan")
    role = (
        "You are an experienced traffic signal engineer supervising transit signal priority (TSP) at a signalised "
        "junction in a city road network. Your goal is passenger throughput: to move as many people as possible "
        "through the network, people rather than vehicles. A bus has requested priority on one approach. You read "
        "the situation in sentences: the bus (the people on board, where it is, when it arrives and whether it "
        "arrives on red or green as the signals stand), how much of its own road and of the busiest cross street is "
        "queued and whether one green can clear that queue (their saturation), whether more people are on the bus "
        "than waiting across, whether its exit lane has room, the road ahead on its route (the next "
        "junctions' queues and signals, and any lane being cleared there) and an estimate of the trade in "
        "person-time. Decide whether to allow TSP for this bus. You decide once, for its whole approach.\n"
        "If you allow it, the controller acts only if and when the bus needs it, checking each second as the bus "
        "comes: it holds the bus's green for up to a fifth of that green if the bus would reach the stop line "
        "just after it ends, or ends the conflicting green early (never below its minimum green, always through "
        "its amber and all-red) if the bus would wait at a red; the cross streets get that green back over the "
        "next cycles. If you don't, the signals keep their plan for it.\n"
        "Priority moves more people when the bus carries more than it holds up on the cross streets. It moves "
        "nobody when the bus can't get through: its exit lane full, or the road ahead blocked or held, so it "
        "would only wait there while the cross streets lost their green.\n"
        "Give your decision by calling decide_tsp: activate true to allow the bus priority, false to keep the "
        "plan. If you can't call tools, reply with exactly one word: TRUE or FALSE.")

    def __init__(self, ctl):
        super().__init__(ctl)
        self.debt, self.last_phase = {}, {}  # signal -> green seconds owed; the phase last seen

    def place(self, bus):
        entry = self.ctl.next_tls(bus)
        return None if entry is None or entry[2] > self.ctl.zone else (entry[0], entry[0], ())

    def valid(self, req):
        return self.view(req) is not None

    def step(self):
        super().step()
        self.recover()

    def view(self, req):
        """The bus against its signal now, or None once it has passed the signal."""
        entry = self.ctl.next_tls(req.bus, req.place)
        if entry is None:
            return None
        tls, link, distance, state = entry
        lg = self.ctl.net.logic(tls)
        if lg is None:
            return None
        phases, cur = lg.phases, traci.trafficlight.getPhase(tls)
        phase = phases[cur]
        view = {
            "entry": entry, "tls": tls, "link": link, "distance": distance, "state": state, "phases": phases,
            "cur": cur, "static": lg.type == 0, "remaining": traci.trafficlight.getNextSwitch(tls) - self.ctl.now,
            "spent": traci.trafficlight.getSpentDuration(tls), "eta": self.ctl.eta(req.bus, distance),
            "cap": CAP_FRACTION * phase.duration if is_green(phase.state) else 0.0,
            "green_now": is_green(phase.state) and phase.state[link] in "Gg",
            "length": traci.vehicle.getLength(req.bus),
        }
        view["next_green"] = self.next_green(phases, cur, link)
        view["green_starts"] = serving_start(phases, cur, link, view["remaining"])
        links = traci.trafficlight.getControlledLinks(tls)[link]
        view["exit_lane"] = links[0][1] if links else None
        view["exit_room"] = self.ctl.exit_room(view["exit_lane"]) if view["exit_lane"] else float("inf")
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

    def plan(self, view):
        """What TRUE would make the controller do now: (kind, seconds, why)."""
        if view["exit_room"] < ROOM_NEEDED_M:
            return "none", 0.0, "its exit lane is full: priority can't get it through"
        phase = view["phases"][view["cur"]]
        if view["green_now"]:
            shortfall = self.clear_time(view) - view["remaining"]
            if shortfall <= 0:
                return "none", 0.0, "it makes its green anyway"
            if shortfall > view["cap"]:
                return "none", 0.0, "its green would have to be held longer than the limit allows"
            return "extend", shortfall, "a hold of its green"
        if not is_green(phase.state):
            return "none", 0.0, "an amber or all-red is running"
        if view["next_green"] is None:
            return "none", 0.0, "the next green does not serve the bus"
        new_remaining = max(min_green(phase, view["static"]) - view["spent"], view["remaining"] - view["cap"], 0.0)
        cut = view["remaining"] - new_remaining
        if view["eta"] >= view["remaining"] + view["next_green"][1]:
            return "none", 0.0, "it makes its green anyway"
        if cut < self.ctl.dt:
            return "none", 0.0, "the conflicting green is at its minimum"
        return "early", cut, "ending the conflicting green early"

    def context(self, req):
        """ACMS's TSP telemetry (agent_transit_signal_priority.telemetry) read from SUMO, and its sentences."""
        view = self.view(req)
        tls, link, phases = view["tls"], view["link"], view["phases"]
        served = phases[view["cur"]] if view["green_now"] else (
            phases[view["next_green"][0]] if view["next_green"] else None)
        links = traci.trafficlight.getControlledLinks(tls)[link]  # its approach, wherever on that road it is now
        bus_edge = traci.lane.getEdgeID(links[0][0]) if links else traci.vehicle.getRoadID(req.bus)
        approaches = {}
        for index, in_lane, _ in self.ctl.net.links(tls):
            edge = traci.lane.getEdgeID(in_lane)
            road = approaches.setdefault(edge, {"lanes": set(), "along": False})
            road["lanes"].add(in_lane)
            road["along"] |= served is not None and served.state[index] in "Gg"
        for edge, road in approaches.items():
            parts = [sorted(road.pop("lanes"))] + [self.ctl.net.lanes(part) for part in self.ctl.net.road_back(edge)[1:]]
            queued = [v for lanes in parts for lane in lanes for v in traci.lane.getLastStepVehicleIDs(lane)
                      if v != req.bus and self.ctl.queued(v)]
            road.update(queued_vehicles=len(queued), people_queued=round(sum(self.ctl.riders(v) for v in queued)),
                        queue_share=self.ctl.queue_share(parts),
                        saturation=self.ctl.saturation(edge, parts[0]), bus_approach=edge == bus_edge)
            road["cross"] = not road["along"] and not road["bus_approach"]
        message = self.ctl.bus_telemetry(req, view["entry"])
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
        message.update(arrives_on=arrives_on, approaches=approaches, route_ahead=self.ctl.route_ahead(req.bus),
                       exit_room_m=None if view["exit_room"] == float("inf") else round(view["exit_room"], 1),
                       exit_has_room=exit_has_room, extension_cap_s=round(view["cap"], 1))
        across = sum(road["people_queued"] for road in approaches.values() if road["cross"])
        passengers = message["bus"]["people"]
        kind, seconds, how = self.plan(view)
        saved = cost = 0.0
        if kind == "extend":
            again = serving_start(phases, view["cur"], link, remaining)  # its next green, had this one ended
            saved, cost = max((again or 0.0) - view["eta"], 0.0), seconds
        elif kind == "early":
            saved = cost = min(seconds, max((view["green_starts"] or 0.0) - view["eta"], 0.0))
        message["person_delay"] = {"bus_seconds_saved": round(saved), "cross_seconds_lost": round(cost),
                                   "person_s_saved": round(passengers * saved), "person_s_lost": round(across * cost),
                                   "how": how}
        # the sentences
        behind = self.ctl.net.signal_behind
        if view["green_now"]:
            gap = abs(remaining - view["eta"])
            change = "before that green ends" if arrives_on == "green" else "after its green has ended"
        else:
            gap = abs((view["green_starts"] or 0.0) - view["eta"])
            change = "before its green starts" if arrives_on == "red" else "after its green has started"
        never = not view["green_now"] and view["green_starts"] is None
        said = {"bus": self.ctl.bus_sentence(message),
                "arrives_on": f"As the signals stand, it arrives on {arrives_on}" + (
                    "." if never else f", {words.margin(gap)} {change}.")}
        own = approaches.get(bus_edge)
        if own is not None:
            said["own_queue"] = words.road("Its own road", own, behind(bus_edge))
        cross = {edge: road for edge, road in approaches.items() if road["cross"]}
        if cross:
            worst = max(cross, key=lambda edge: (cross[edge]["queue_share"], cross[edge]["saturation"]))
            said["cross_queues"] = words.road("The busiest cross street", cross[worst], behind(worst))
        said["more_people_on"] = words.more_on_bus(passengers, across, "waiting on the cross streets")
        said["exit_lane"] = ("The bus's exit lane is clear: the road it leaves by has room for it." if exit_has_room
                             else "The bus's exit lane is full: the road it leaves by has no room for it, so priority "
                                  "can't get it through.")
        said.update(words.route(message["route_ahead"]))
        said["estimate"] = words.trade(how, message["person_delay"]["person_s_saved"], message["person_delay"]["person_s_lost"])
        return message, said

    def follow(self, req):
        view = self.view(req)
        if view is None:
            return self.ctl.finish(req, "CROSSED")
        if self.ctl.now - req.release_at > REQUEST_TIMEOUT_S:
            return self.ctl.finish(req, "TIMEOUT")
        armed = next(r for r in self.ctl.active if r.place == req.place)
        if req.adjusted or armed is not req:
            return  # one adjustment per request, one request adjusting a signal at a time
        kind, seconds, why = self.plan(view)
        if kind == "extend" and view["remaining"] > 1.5 * self.ctl.dt:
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
        self.ctl.act(req, kind.upper(), seconds=round(seconds, 2), cap=round(view["cap"], 2), phase=view["cur"],
                 spent=round(view["spent"], 2), remaining_before=round(view["remaining"], 2), min_green=floor)

    def recover(self):
        """Pay back each signal's priority debt on its next greens, so a fixed-time program regains its cycle."""
        for tls, debt in list(self.debt.items()):
            cur = traci.trafficlight.getPhase(tls)
            if cur == self.last_phase.get(tls):
                continue
            self.last_phase[tls] = cur
            lg = self.ctl.net.logic(tls)
            phase = lg.phases[cur]
            if abs(debt) < self.ctl.dt or not is_green(phase.state):
                if abs(debt) < self.ctl.dt:
                    del self.debt[tls]
                continue
            if any(r.place == tls and r.adjusted for r in self.ctl.active):
                continue  # never claw back from a green a granted bus may still be using
            remaining = traci.trafficlight.getNextSwitch(tls) - self.ctl.now
            floor = min_green(phase, lg.type == 0)
            change = (-min(debt, RECOVER_FRACTION * phase.duration, max(0.0, remaining - floor)) if debt > 0
                      else min(-debt, RECOVER_FRACTION * phase.duration))
            if abs(change) >= self.ctl.dt:
                traci.trafficlight.setPhaseDuration(tls, remaining + change)
                self.debt[tls] = debt + change
                self.ctl.log_line({"type": "recover", "time_s": self.ctl.now, "tls": tls, "phase": cur,
                               "seconds": round(change, 2), "debt_left": round(self.debt[tls], 2)})
