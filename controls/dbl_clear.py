"""Dynamic bus lane by clearance (ACMS's): the junction ends its greens (after their minimum green, then amber, then
all-red), then only the links out of the bus approach's kerb lane are green while everything else is red, until the bus
has left the approach (at most DBL_MAX_S); then that lane's amber, all-red, and the program resumes where its own cycle
stands. ACMS goes straight on to the next granted clearance; here the program then runs one whole cycle first (a priority
lockout), so no approach starves."""

import traci

import words
from controls import MORE_RULE, ROUTE_QUESTIONS, ROUTE_RULES, tool
from controls.dbl import DBL_MAX_S, KerbLane
from controls.tsp import MIN_GREEN_S, min_green
from network import is_green

AMBER_DEFAULT_S = 3.0  # a clearance's amber and all-red, when the program has none to copy
ALL_RED_DEFAULT_S = 2.0


class DblClear(KerbLane):
    id, name, order = "dbl-clear", "DBL-CLEAR", 3
    help = "Kerb lane gets its own green; the rest waits"
    knobs = {**KerbLane.knobs, "min_green_s": MIN_GREEN_S}
    told = {"CLEAR_START": "other greens ended", "LANE_GREEN": "bus lane given green",
            "CLEARED": "the clearance finished", "PASSED_BEFORE_GREEN": "the bus passed before its lane's green"}
    rules = {"in_the_lane": ("lane", "Traffic is "), **MORE_RULE, **ROUTE_RULES}
    questions = {"in_the_lane": "Is traffic in the bus's lane?",
                 "more_on_bus": "Are more people on the bus than would be held at red?", **ROUTE_QUESTIONS}
    tool = tool("decide_dbl", "Your decision for this bus's approach: clear the dynamic bus lane for it, or "
                "keep the signal plan.", "clear the lane", "keep the plan")
    role = (
        "You are an experienced traffic signal engineer supervising a dynamic bus lane (an intermittent bus lane) "
        "at a signalised junction in a city road network. Your goal is passenger throughput: to move as many "
        "people as possible through the network, people rather than vehicles. A bus is coming in on one "
        "approach. You read the situation in sentences: the bus (the people on board, where it is, when it "
        "arrives), how much of its road is queued and whether one green can clear that queue (its saturation), the "
        "traffic ahead of it in the kerbside lane, the people a clearance would hold at red, and "
        "the road ahead on its route (the next junctions' queues and signals, and any lane being cleared there). "
        "Decide whether to clear the lane. You decide once, for this bus's approach.\n"
        "If you do, the junction ends its greens safely (after their minimum green, amber and all-red), then "
        "gives only the approach's kerbside lane a green, its lane signal flashing, while everything else waits "
        "at red, so the queue ahead of the bus clears and it goes through; then the junction returns to its "
        "plan. If you don't, the signals keep their plan and the bus waits its turn.\n"
        "Clearing moves more people when traffic is in the bus's way and the bus carries more than the clearance "
        "holds at red. It moves nobody when the road ahead is blocked or held: the bus would only wait there "
        "while everyone else waited here.\n"
        "Give your decision by calling decide_dbl: activate true to clear the lane, false to keep the plan. "
        "If you can't call tools, reply with exactly one word: TRUE or FALSE.")

    def __init__(self, ctl):
        super().__init__(ctl)
        self.clearing = {}  # junction -> its clearance in progress
        self.lockout = {}  # junction -> no new clearance before this time: one per cycle, so no approach starves

    def lanes(self):
        return {self.ctl.net.kerb(clearing["req"].place): "cleared" for clearing in self.clearing.values()}

    def busy(self, tls, road):
        return tls in self.clearing

    def context(self, req):
        message, said = self.facts(req)
        net, edge, lane = self.ctl.net, req.place, message["lane_ahead"]
        lanes_in = {in_lane for _, in_lane, _ in net.links(req.tls)} - {message["lane"]}
        for other in {traci.lane.getEdgeID(in_lane) for in_lane in lanes_in} - {edge}:
            lanes_in.update(back for part in net.road_back(other)[1:] for back in net.lanes(part))
        lanes_in.update(beside for part in req.edges[:-1] for beside in net.lanes(part)[1:])
        waiting = [v for in_lane in lanes_in for v in traci.lane.getLastStepVehicleIDs(in_lane) if v != req.bus]
        message["people_held"] = round(sum(self.ctl.riders(v) for v in waiting))
        said["lane"] = (f"Traffic is queued in the bus's lane ahead of it: {words.vehicles(lane['vehicles'])}."
                        if lane["queued"] else
                        f"Traffic is moving in the bus's lane ahead of it: {words.vehicles(lane['vehicles'])}."
                        if lane["vehicles"] else "The bus's lane ahead of it is empty.")
        said["held"] = (f"Clearing the lane would hold {words.vehicles(len(waiting))} at red on the other lanes and "
                        f"approaches.")
        said["more_people_on"] = words.more_on_bus(message["bus"]["people"], message["people_held"], "would be held at red")
        said.update(words.route(message["route_ahead"]))
        return message, said

    def grant(self, req):
        """A granted clearance: the bus keeps to the kerb lane; the junction serves it when free."""
        self.keep_to_kerb(req)
        req.eta_at = self.ctl.now + self.ctl.eta(req.bus, self.ctl.next_tls(req.bus)[2])

    def clear_waiting(self, tls):
        """Granted requests at a junction whose bus is still on its approach, soonest first."""
        found = [r for r in self.ctl.active if r.tls == tls and r is not
                 (self.clearing.get(tls) or {}).get("req")]
        return sorted(found, key=lambda r: r.eta_at)

    def clear_intervals(self, tls):
        """(amber, all-red) seconds for a clearance: the program's own, else the defaults."""
        phases = self.ctl.net.logic(tls).phases
        amber = next((p.duration for p in phases if "y" in p.state), AMBER_DEFAULT_S)
        all_red = next((p.duration for p in phases if not set(p.state) - set("rs")), ALL_RED_DEFAULT_S)
        return amber, all_red

    def clear_start(self, tls, req):
        """Take the junction off its program: end its greens (after their minimum), amber, all-red."""
        lg = self.ctl.net.logic(tls)
        cur = traci.trafficlight.getPhase(tls)
        spent = traci.trafficlight.getSpentDuration(tls)
        state = traci.trafficlight.getRedYellowGreenState(tls)
        amber, all_red = self.clear_intervals(tls)
        position = sum(p.duration for p in lg.phases[:cur]) + spent  # where the program's own cycle stands
        self.clearing[tls] = {"req": req, "mode": "to_red", "since": self.ctl.now, "program": lg.programID,
                              "cycle": sum(p.duration for p in lg.phases), "position": position,
                              "position_at": self.ctl.now, "amber": amber, "all_red": all_red, "state": state,
                              "phase_floor": min_green(lg.phases[cur], lg.type == 0) - spent
                              if is_green(lg.phases[cur].state) else None,
                              "remaining": traci.trafficlight.getNextSwitch(tls) - self.ctl.now}
        self.ctl.act(req, "CLEAR_START", junction=tls)

    def clear_set(self, tls, mode, state):
        clearing = self.clearing[tls]
        clearing.update(mode=mode, since=self.ctl.now, state=state)
        traci.trafficlight.setRedYellowGreenState(tls, state)

    def clear_step(self, tls):
        """One step of a junction's clearance: to_red (the running green to its minimum, or the running amber or
        all-red to its end) -> amber -> all_red -> clear (only the kerb lane's links green) -> lane_amber ->
        lane_all_red -> the next granted clearance here, or the program where its cycle stands."""
        clearing = self.clearing[tls]
        req, mode, since = clearing["req"], clearing["mode"], self.ctl.now - clearing["since"]
        state = clearing["state"]
        reds = "r" * len(state)
        bus_gone = req.end is not None or req.bus not in self.ctl.live or self.bus_at(req) is None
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
            kerb = self.ctl.net.kerb(req.place)
            green = ["r"] * len(state)
            for index, in_lane, _ in self.ctl.net.links(tls):
                if in_lane == kerb:
                    green[index] = "G"
            self.clear_set(tls, "clear", "".join(green))
            self.ctl.act(req, "LANE_GREEN", junction=tls, links=[i for i, c in enumerate(green) if c == "G"])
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
            self.ctl.finish(req, "CLEARED" if clearing["mode"] == "lane_all_red" else "PASSED_BEFORE_GREEN")
        self.lockout[tls] = self.ctl.now + clearing["cycle"]
        # back to the program, where its own cycle would be now; an amber or all-red there is skipped to the
        # next green (it follows our all-red), and that green keeps at least its minimum
        lg = next(lg for lg in traci.trafficlight.getAllProgramLogics(tls) if lg.programID == clearing["program"])
        position = (clearing["position"] + self.ctl.now - clearing["position_at"]) % clearing["cycle"]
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
        self.ctl.log_line({"type": "resume", "time_s": self.ctl.now, "tls": tls, "phase": index, "seconds": round(left, 2)})

    def step(self):
        for tls in {r.tls for r in self.ctl.active} | set(self.clearing):
            if tls not in self.clearing and self.ctl.now >= self.lockout.get(tls, 0.0):
                waiting = [r for r in self.clear_waiting(tls)
                           if r.bus in self.ctl.live and self.bus_at(r) is not None]
                if waiting:
                    self.clear_start(tls, waiting[0])
            if tls in self.clearing:
                self.clear_step(tls)
        for req in list(self.ctl.active):
            serving = (self.clearing.get(req.tls) or {}).get("req") is req
            if not serving and (req.bus not in self.ctl.live or self.bus_at(req) is None):
                self.ctl.finish(req, "PASSED")  # it left before its turn came
            elif req.bus in self.ctl.live and self.bus_at(req) is not None:
                self.keep_to_kerb(req)
