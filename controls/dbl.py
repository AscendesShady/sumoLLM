"""Dynamic bus lane by reservation (the ACMS-TC paper's): the kerb lane (index 0) of the bus's approach is closed to
general traffic until the bus leaves it or DBL_MAX_S passes. Through vehicles ahead move out, turners that need it stay.
Refused, or ended, whenever a standing non-bus vehicle is ahead of the bus in it. Signals are never touched.

An approach is the connected edges back from the signal on the bus's route, as far as the kerb lane runs on into the next
edge's kerb lane: real networks split one approach into several edges, some only a few metres long. One shorter than
MIN_APPROACH_M raises no request (summary: skipped_short_approach)."""

import traci

import words
from controls import MORE_RULE, ROUTE_QUESTIONS, ROUTE_RULES, Control, tool
from network import MIN_APPROACH_M, index_of

DBL_MAX_S = 60.0  # the longest one reservation or clearance lasts (ACMS CLEAR_MAX_S)
DBL_CLASSES = ["bus", "emergency", "authority"]
BUS_CLASSES = ("bus", "coach")


class KerbLane(Control):
    """What the two bus lanes share: the approach, and what is in its kerb lane. Not a control itself: it has no id."""
    zone_m = 250.0
    knobs = {"min_approach_m": MIN_APPROACH_M, "dbl_max_s": DBL_MAX_S}
    needs_cars = False  # whether a lane that is a bus lane already is left out

    def place(self, bus):
        found = self.entry(bus)
        return found and (found[0][-1], found[1], found[0])

    def valid(self, req):
        return self.bus_at(req) is not None

    def is_held(self, kerb):
        """Whether this control itself has the lane closed now."""
        return False

    def facts(self, req):
        """What both bus lanes read: (telemetry, the first sentences)."""
        edge = req.place
        message = self.ctl.bus_telemetry(req, self.ctl.next_tls(req.bus))
        message["approach"], message["lane"], message["approach_edges"] = edge, self.ctl.net.kerb(edge), req.edges
        message["bus"]["in_the_lane"] = traci.vehicle.getLaneID(req.bus) in map(self.ctl.net.kerb, req.edges)
        ahead = self.kerb_ahead(req)
        message["lane_ahead"] = {"vehicles": len(ahead), "queued": sum(s for _, s, _, _ in ahead)}
        message["road"] = self.ctl.road_state(edge)
        message["route_ahead"] = self.ctl.route_ahead(req.bus)
        return message, {"bus": self.ctl.bus_sentence(message, signal=True),
                         "own_queue": words.road("Its own road", message["road"], self.ctl.net.signal_behind(edge))}

    def entry(self, bus):
        """(the approach's edges, the signal at its end) this bus could have a DBL request for now, or None."""
        road, entry = traci.vehicle.getRoadID(bus), self.ctl.next_tls(bus)
        if not road or road.startswith(":") or entry is None or entry[2] > self.ctl.zone:
            return None
        links = traci.trafficlight.getControlledLinks(entry[0])[entry[1]]
        last = traci.lane.getEdgeID(links[0][0]) if links else None
        route, index, kerb = traci.vehicle.getRoute(bus), traci.vehicle.getRouteIndex(bus), self.ctl.net.kerb
        if last not in route[index:]:
            return None
        end = route.index(last, index)
        if end + 1 >= len(route) or not self.ctl.net.reaches(kerb(last), route[end + 1]):
            return None  # the bus can't go on from the kerb lane
        edges = []  # back from the signal to the bus, while the kerb lane runs on into the next edge's kerb lane
        for edge in reversed(route[index:end + 1]):
            runs_on = not edges or kerb(edges[0]) in (link[0] for link in traci.lane.getLinks(kerb(edge)))
            if len(self.ctl.net.lanes(edge)) < 2 or not self.ctl.net.open_to(kerb(edge), "bus") or not runs_on:
                return None  # not from here: the bus asks once it is on the part where the lane runs through
            edges.insert(0, edge)
        if self.needs_cars and not any(self.open_to_cars(kerb(edge)) for edge in edges):
            return None  # already a bus lane: no general traffic to keep out
        if sum(self.ctl.net.length(f"{edge}_0") for edge in edges) < MIN_APPROACH_M:
            if (bus, last) not in self.ctl.seen:
                self.ctl.skipped.add((bus, last))
            return None
        return edges, entry[0]

    def open_to_cars(self, kerb):
        """Whether general traffic may use the lane in the scenario itself (a reservation held now aside)."""
        allowed = traci.lane.getAllowed(kerb)
        return self.is_held(kerb) or not allowed or "passenger" in allowed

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

    def keep_to_kerb(self, req):
        """Send the bus to the kerb lane, and again where that has another number on the next edge (a footpath begins)."""
        road = traci.vehicle.getRoadID(req.bus)
        if road.startswith(":"):
            road = req.edges[min(self.bus_at(req)[0] + 1, len(req.edges) - 1)]
        wanted = index_of(self.ctl.net.kerb(road))
        if wanted != req.kept_to:
            if req.kept_to is not None or traci.vehicle.getLaneIndex(req.bus) != wanted:
                traci.vehicle.changeLane(req.bus, wanted, DBL_MAX_S)
            req.kept_to = wanted

    def needs_kerb(self, vid, edges, index):
        """Whether a vehicle on edges[index] must be in the kerb lane there or further on, to make its turn."""
        route, at = traci.vehicle.getRoute(vid), traci.vehicle.getRouteIndex(vid)
        for step, edge in enumerate(edges[index:]):
            if route[at + step:at + step + 1] != (edge,) or at + step + 1 >= len(route):
                return False  # it leaves the approach before this edge, or ends on it
            if not self.ctl.net.reaches(self.ctl.net.lanes(edge)[1], route[at + step + 1]):
                return True
        return False

    def kerb_ahead(self, req):
        """Non-bus vehicles ahead of the bus in the approach's kerb lane: [(id, standing, must_stay, edge index)].
        ponytail: vehicles crossing between two of its edges are not seen; read the via lanes if that matters."""
        start, position = self.bus_at(req) or (0, -1)
        found = []
        for index in range(start, len(req.edges)):
            for vid in traci.lane.getLastStepVehicleIDs(self.ctl.net.kerb(req.edges[index])):
                if vid == req.bus or self.ctl.vtype(vid)[0] in BUS_CLASSES:
                    continue  # a bus ahead is the lane's intended user, never an obstruction
                if index == start and traci.vehicle.getLanePosition(vid) <= position:
                    continue
                found.append((vid, self.ctl.standing(vid), self.needs_kerb(vid, req.edges, index), index))
        return found


class Dbl(KerbLane):
    id, name, order = "dbl", "DBL", 2
    help = "Kerb lane reserved for the bus; signals untouched"
    needs_cars = True
    # SUMO checks a vehicle's route against the lanes as they are when it loads it, and quits if the only lane for its turn
    # is a kerb lane closed just then. The lane opens again (DBL_MAX_S), so that is no error.
    sumo_args = ("--ignore-route-errors", "true")
    told = {"RESERVE": "lane reserved", "RELEASE": "lane reopened",
            "REFUSED:obstructed": "not reserved, traffic was standing in the lane",
            "REVOKED:obstructed": "reservation ended, traffic stood in the lane"}
    rules = {"lane_clear": ("lane", " is free of standing traffic"),
             "queue_to_pass": ("others", "Traffic is queued in the other lanes"), **MORE_RULE, **ROUTE_RULES}
    questions = {"lane_clear": "Is the kerb lane ahead of the bus free of standing traffic?",
                 "queue_to_pass": "Is traffic queued in the other lanes ahead of the bus?",
                 "more_on_bus": "Are more people on the bus than would be held out of the kerb lane?",
                 **ROUTE_QUESTIONS}
    tool = tool("decide_dbl", "Your decision for this bus's approach: reserve the kerb lane for it as a bus "
                "lane, or leave the lanes as they are.", "reserve the lane", "leave the lanes")
    role = (
        "You are an experienced traffic engineer supervising a dynamic bus lane on one approach to a signalised "
        "junction in a city road network. Your goal is passenger throughput: to move as many people as possible "
        "through the network, people rather than vehicles. A bus is coming in on the approach. You read the "
        "situation in sentences: the bus (the people on board, where it is, when it arrives), how much of its road "
        "is queued and whether one green can clear that queue (its saturation), the traffic ahead "
        "of it in the kerb lane and in the other lanes, the people a reservation would hold out of the kerb lane, "
        "and the road ahead on its route (the next junctions' queues and signals, and any lane being cleared "
        "there). Decide whether to reserve the kerb lane for the bus. You decide once, for this bus's approach.\n"
        "If you do, the kerb lane is closed to general traffic until the bus leaves the approach (at most 60 s): "
        "through vehicles in it move out, vehicles that must turn from it stay, the bus moves into it and passes "
        "the queue in the other lanes. It never changes a signal. The controller refuses or ends the reservation "
        "by itself whenever a standing vehicle is ahead of the bus in the kerb lane. If you don't, the lanes stay "
        "as they are and the bus queues with everyone else.\n"
        "A reservation moves more people when the other lanes are queued ahead of the bus, its own lane is free, "
        "and the bus carries more than the reservation holds out of the lane. It moves nobody when the road ahead "
        "is blocked or held: the bus would only wait there.\n"
        "Give your decision by calling decide_dbl: activate true to reserve the lane, false to leave the lanes. "
        "If you can't call tools, reply with exactly one word: TRUE or FALSE.")

    def context(self, req):
        message, said = self.facts(req)
        start, position = self.bus_at(req)
        others = [(v, index) for index, part in enumerate(req.edges) for lane in self.ctl.net.lanes(part)[1:]
                  for v in traci.lane.getLastStepVehicleIDs(lane)]
        ahead_in_others = [v for v, index in others if self.ctl.standing(v) and (
            index > start or index == start and traci.vehicle.getLanePosition(v) > position)]
        # held out: vehicles not yet in the kerb lane that must turn from it
        held = [v for v, index in others
                if self.ctl.vtype(v)[0] not in BUS_CLASSES and self.needs_kerb(v, req.edges, index)]
        message.update(others_standing_ahead=len(ahead_in_others),
                       others_people_standing_ahead=round(sum(self.ctl.riders(v) for v in ahead_in_others)),
                       others_queue_share=self.ctl.queue_share([self.ctl.net.lanes(e)[1:] for e in reversed(req.edges)]),
                       people_held=round(sum(self.ctl.riders(v) for v in held)))
        lane = message["lane_ahead"]
        said["lane"] = (f"The kerb lane ahead of the bus is not free of standing traffic: {words.vehicles(lane['queued'])} "
                        f"standing in it, so the bus would only sit behind." if lane["queued"] else
                        f"The kerb lane ahead of the bus is free of standing traffic: {words.vehicles(lane['vehicles'])} "
                        f"moving in it." if lane["vehicles"] else
                        "The kerb lane ahead of the bus is free of standing traffic: it is empty.")
        said["others"] = ("No traffic is queued in the other lanes ahead of the bus." if not ahead_in_others else
                          f"Traffic is queued in the other lanes ahead of the bus: {words.vehicles(len(ahead_in_others))} "
                          f"standing. Along the approach those lanes have {words.queue(message['others_queue_share'])}.")
        said["held"] = (f"Reserving the kerb lane would hold {words.vehicles(len(held))} out of it that must turn from it."
                        if held else "Reserving the kerb lane would hold nobody out of it who must turn from it.")
        said["more_people_on"] = words.more_on_bus(message["bus"]["people"], message["people_held"],
                                                   "would be held out of the kerb lane")
        said.update(words.route(message["route_ahead"]))
        return message, said

    def __init__(self, ctl):
        super().__init__(ctl)
        # kerb lane -> [its own disallowed classes, request keys holding it]. Saved and restored as *disallowed*:
        # getAllowed answers () for a lane open to everyone, and setAllowed([]) closes a lane to everything.
        self.held = {}

    def is_held(self, kerb):
        return kerb in self.held

    def lanes(self):
        return dict.fromkeys(self.held, "reserved")

    def busy(self, tls, road):
        return any(self.ctl.net.kerb(part) in self.held for part in road)

    def finished(self, req):
        if req.adjusted:
            self.release_lanes(req, req.edges)

    def close(self):
        for kerb, (disallowed, _) in self.held.items():
            traci.lane.setDisallowed(kerb, disallowed)
        self.held.clear()

    def grant(self, req):
        if any(standing for _, standing, _, _ in self.kerb_ahead(req)):
            return self.ctl.finish(req, "REFUSED:obstructed")
        self.keep_to_kerb(req)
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
            kerb = self.ctl.net.kerb(req.edges[index])
            if not self.open_to_cars(kerb) or req.key in self.held.get(kerb, (None, ()))[1]:
                continue
            if kerb not in self.held:
                self.held[kerb] = [traci.lane.getDisallowed(kerb), set()]
            self.held[kerb][1].add(req.key)
            traci.lane.setAllowed(kerb, DBL_CLASSES)
            moved = [vid for vid, _, must_stay, at in ahead if at == index and not must_stay]
            for vid in moved:
                traci.vehicle.changeLane(vid, index_of(self.ctl.net.lanes(req.edges[index])[1]), 3.0)
            self.ctl.act(req, "RESERVE", lane=kerb, moved_out=moved)

    def follow(self, req):
        at = self.bus_at(req)
        if at is None:
            return self.ctl.finish(req, "PASSED")
        if self.ctl.now - req.applied_at > DBL_MAX_S:
            return self.ctl.finish(req, "TIMEOUT")
        if any(standing for _, standing, _, _ in self.kerb_ahead(req)):
            return self.ctl.finish(req, "REVOKED:obstructed")
        self.keep_to_kerb(req)
        self.release_lanes(req, req.edges[:at[0]])
        self.reserve(req)

    def release_lanes(self, req, edges):
        for kerb in map(self.ctl.net.kerb, edges):
            if req.key in self.held.get(kerb, (None, ()))[1]:
                self.held[kerb][1].discard(req.key)
                if not self.held[kerb][1]:
                    traci.lane.setDisallowed(kerb, self.held.pop(kerb)[0])
                    self.ctl.act(req, "RELEASE", lane=kerb)
