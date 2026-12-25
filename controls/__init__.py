"""The AI controls: what the panel's Priority card offers, one file each in this folder. A file with a Control in it is
found by itself; run.py, the panel, the campaign and the deciders all read ALL.

A control says when a bus raises a request (place), what the decider is told about it (context: sentences, no numbers,
see words.py), what the AI is asked (role and tool for a chat model, questions for a yes/no model, rules for the rule
comparator) and what TRUE does (grant, follow). TRUE only permits: a control keeps its own limits.

To add one:
    the same mechanism, asked another way   press "New AI control" in the panel, or subclass a control and change its
                                            role or give it instructions (that is what the button writes: my_<name>.py)
    a new mechanism                         subclass Control, as tsp.py does. self.ctl is run.py's Controller: the live
                                            traffic; self.ctl.net is network.py's index: signals, lanes, lengths, greens"""

import importlib
import pkgutil
import re
from pathlib import Path

import sumo_home  # noqa: F401  (before traci: it finds it)
import traci

ALL = {}  # id -> its class, in the panel's order
MINE = Path(__file__).parent  # where the panel writes new ones
ERRORS = {}  # file -> why it couldn't be read: a broken one must not take the others down


def tool(name, what, true, false):
    """The one tool a chat model decides with."""
    return {"name": name, "description": what, "parameters": {"type": "object", "properties": {
        "activate": {"type": "boolean", "description": f"true: {true}; false: {false}"},
        "reason": {"type": "string", "description": "A few words on why"}}, "required": ["activate"]}}


ROUTE_QUESTIONS = {"route_clear": "Is the road ahead on the bus's route clear?",
                   "route_free": "Is the bus's route ahead free of lane clearances?"}
# how the rule reads a question's yes: the sentence's key, and the words it then has
ROUTE_RULES = {"route_clear": ("route_clear", " route is clear."), "route_free": ("route_free", " is free of lane")}
MORE_RULE = {"more_on_bus": ("more_people_on", "More people are on the bus")}


class Control:
    id = name = help = None  # id: --option's; name: its button; help: one line under the buttons
    order = 100  # its place among the buttons
    zone_m = 100.0  # a bus this close to the stop line raises its request
    questions, rules, tool, role = {}, {}, None, ""
    instructions = ""  # the operator's own, told to a chat model beside each decision: at the end of a long role a small
    # model passed them over
    sumo_args = ()  # what SUMO itself needs for it
    knobs = {}  # its limits, written to the run's header
    told = {}  # its actions and endings in words, for the panel

    def __init__(self, ctl):
        self.ctl = ctl

    @classmethod
    def spec(cls):
        return {"questions": cls.questions, "tool": cls.tool, "role": cls.role, "instructions": cls.instructions}

    def place(self, bus):
        """(where, signal, edges) of the request this bus can raise now, or None. One request a bus and place."""
        raise NotImplementedError

    def valid(self, req):
        """Whether the request can still be acted on."""
        raise NotImplementedError

    def context(self, req):
        """(telemetry: the numbers, for the log; sentences: {key: words}, for the decider)."""
        raise NotImplementedError

    def grant(self, req):
        """TRUE has arrived."""

    def step(self):
        """Every step: act on the granted requests."""
        for req in list(self.ctl.active):
            try:
                self.follow(req)
            except traci.TraCIException:
                self.ctl.finish(req, "VANISHED")

    def follow(self, req):
        """One step of one granted request; it ends with self.ctl.finish(req, how)."""
        raise NotImplementedError

    def finished(self, req):
        """The request has ended, however: undo what it still holds."""

    def close(self):
        """The run is over: undo everything."""

    def lanes(self):
        """{lane: "reserved" or "cleared"} for a bus now, which sumo-gui shows."""
        return {}

    def busy(self, tls, road):
        """Whether a lane is being cleared at this signal or on the road into it."""
        return False


def load():
    """Read the folder; again after a file was added. Returns ALL."""
    importlib.invalidate_caches()
    found = dict(ALL)
    for info in pkgutil.iter_modules(__path__):
        try:
            module = importlib.import_module(f"{__name__}.{info.name}")
            ERRORS.pop(info.name, None)
        except Exception as exc:
            ERRORS[info.name] = f"{type(exc).__name__}: {exc}"
            continue
        for cls in vars(module).values():
            if isinstance(cls, type) and issubclass(cls, Control) and cls.__module__ == module.__name__ and "id" in vars(cls):
                if found.get(cls.id, cls) is not cls:
                    ERRORS[info.name] = f"another control is already called {cls.id!r}"
                    continue
                found[cls.id] = cls
    ALL.clear()
    ALL.update(sorted(found.items(), key=lambda pair: (pair[1].order, pair[1].name)))
    return ALL


def create(name, like, instructions):
    """Write a control that works like another but whose AI follows these instructions too. Returns its id."""
    name, instructions = " ".join(name.split()), instructions.strip()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or not instructions:
        raise ValueError("Give it a name, with a letter or digit in it, and instructions.")
    path = MINE / f"my_{slug.replace('-', '_')}.py"
    if slug in ALL or path.exists() or any(name.lower() == other.name.lower() for other in ALL.values()):
        raise ValueError(f"There is already a control called {name}.")
    parent = ALL[like]
    path.write_text(f'''"""{slug}: made with the panel's "New AI control". Delete this file to remove it."""

from {parent.__module__} import {parent.__name__} as Like


class Mine(Like):
    id = {slug!r}
    name = {name!r}
    help = {f"Works like {parent.name}, with your own instructions"!r}
    order = 100
    instructions = {(parent.instructions + chr(10) + instructions).strip()!r}
''', encoding="utf-8")
    load()
    if slug not in ALL:
        path.unlink()
        raise ValueError(f"It can't be read: {ERRORS.pop(path.stem, 'unknown')}")
    return slug


load()
