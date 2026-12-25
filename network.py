"""The scenario's network, read once when a run starts and looked up afterwards: every signal, the lanes it serves with
their length, speed and green, and the road back from each to the signal before it. Written to a run's folder as
network.json. What moves (vehicles, the running phase) is not here: run.py's Controller reads that every step."""

import sumo_home  # noqa: F401  (before traci: it finds it)
import traci

MIN_APPROACH_M = 50.0  # shorter than this between signals is part of a junction, not a road: no DBL request is raised
# on it, and a queue is never judged against less (one car would "reach back" along a 12 m stub). A knob to tune.
ROAD_BACK_M = 250.0  # how far back from a signal a road is followed, when no other signal comes first
HEADWAY_S = 2.0  # a queue discharges one vehicle a lane this often (HCM's 1,800 vehicles an hour of green): a knob
VEHICLE_M = 7.5  # a car and its gap: a lane's storage


def is_green(state):
    return ("G" in state or "g" in state) and "y" not in state


class Network:
    def __init__(self):
        self._logics, self._links, self._roads, self._lanes, self._lengths = {}, {}, {}, {}, {}
        self.signals = traci.trafficlight.getIDList()
        self.signal_edges = {traci.lane.getEdgeID(lane) for tls in self.signals
                             for lane in traci.trafficlight.getControlledLanes(tls)}
        self.approaches = {}  # edge -> (its signal, the lanes that signal serves)
        for tls in self.signals:
            for _, lane, _ in self.links(tls):
                self.approaches.setdefault(traci.lane.getEdgeID(lane), (tls, []))[1].append(lane)
        self.approaches = {edge: (tls, sorted(set(lanes))) for edge, (tls, lanes) in self.approaches.items()}
        self.signal_at = {traci.edge.getToJunction(edge): tls for edge, (tls, _) in self.approaches.items()}

    def logic(self, tls):
        """The program running at a signal."""
        key = (tls, traci.trafficlight.getProgram(tls))
        if key not in self._logics:
            self._logics[key] = next(
                (lg for lg in traci.trafficlight.getAllProgramLogics(tls) if lg.programID == key[1]), None)
        return self._logics[key]

    def links(self, tls):
        """[(link index, incoming lane, outgoing lane)] of a signal, road lanes only."""
        if tls not in self._links:
            self._links[tls] = [(index, links[0][0], links[0][1])
                                for index, links in enumerate(traci.trafficlight.getControlledLinks(tls))
                                if links and not links[0][0].startswith(":")]
        return self._links[tls]

    def lanes(self, edge):
        if edge not in self._lanes:
            self._lanes[edge] = [f"{edge}_{i}" for i in range(traci.edge.getLaneNumber(edge))]
        return self._lanes[edge]

    def length(self, lane):
        if lane not in self._lengths:
            self._lengths[lane] = traci.lane.getLength(lane)
        return self._lengths[lane]

    def green_s(self, lane):
        """Green a lane gets in one cycle of the program running at its signal."""
        tls = self.approaches[traci.lane.getEdgeID(lane)][0]
        mine, logic = [index for index, incoming, _ in self.links(tls) if incoming == lane], self.logic(tls)
        return sum(p.duration for p in logic.phases if any(p.state[i] in "Gg" for i in mine)) if logic else 0.0

    def reaches(self, lane, edge):
        return any(traci.lane.getEdgeID(link[0]) == edge for link in traci.lane.getLinks(lane))

    def road_back(self, edge):
        """The connected road that ends at a signal, as edges from the signal's back: across unsignalised junctions
        (the only edge that feeds it, else the only one straight on), never past another signal, until it is
        ROAD_BACK_M long."""
        if edge not in self._roads:
            road, length = [edge], self.length(f"{edge}_0")
            while length < ROAD_BACK_M and not road[-1].startswith(":"):
                feeders = {}  # edge -> whether it runs straight on into this one
                for feeder in traci.junction.getIncomingEdges(traci.edge.getFromJunction(road[-1])):
                    if feeder.startswith(":"):
                        continue
                    turns = [link[6] for lane in self.lanes(feeder) for link in traci.lane.getLinks(lane)
                             if traci.lane.getEdgeID(link[0]) == road[-1]]
                    if turns:
                        feeders[feeder] = "s" in turns
                before = list(feeders) if len(feeders) == 1 else [f for f, straight in feeders.items() if straight]
                if len(before) != 1 or before[0] in self.signal_edges or before[0] in road:
                    break
                road.append(before[0])
                length += self.length(f"{before[0]}_0")
            self._roads[edge] = road
        return self._roads[edge]

    def signal_behind(self, edge):
        """The signal at the start of the road that ends with this edge, or None: an open end, or further back than
        the road is followed."""
        start = self.road_back(edge)[-1]
        behind = None if start.startswith(":") else self.signal_at.get(traci.edge.getFromJunction(start))
        own = self.approaches.get(edge, (None,))[0]
        return behind if behind != own else None  # one SUMO signal can run several junctions: no road between two

    def index(self):
        """All of it, as network.json has it: signal -> its cycle and approaches."""
        found = {}
        for tls in self.signals:
            logic = self.logic(tls)
            found[tls] = {"program": logic and logic.programID,
                          "cycle_s": sum(p.duration for p in logic.phases) if logic else None, "approaches": {}}
        for edge, (tls, lanes) in self.approaches.items():
            road = self.road_back(edge)
            found[tls]["approaches"][edge] = {
                "from_signal": self.signal_behind(edge), "road": road,
                "road_length_m": round(sum(self.length(f"{part}_0") for part in road), 1),
                "lanes": {lane: {"length_m": round(self.length(lane), 1),
                                 "speed_kmh": round(traci.lane.getMaxSpeed(lane) * 3.6),
                                 "green_s": self.green_s(lane),
                                 "holds_vehicles": int(self.length(lane) // VEHICLE_M),
                                 "clears_vehicles_per_cycle": int(self.green_s(lane) // HEADWAY_S)} for lane in lanes}}
        return found
