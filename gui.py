"""sumoLLM's control panel, beside the real sumo-gui: the TSP and DBL buttons, who is behind them (you, the AI, the rule,
always or never), the nodes, every decision with what the decider read, and the Excel export. In the look of
traffic_simulator's control panel.

    sumoLLM.bat                     # or drop a .sumocfg on it
    python gui.py [x.sumocfg]

The panel shows only what matters at the time: the model for the AI, the switches for you, the results after a run.

The run itself is run.py's (execute), on a thread of its own, the only one that talks to SUMO: after each step it leaves
a snapshot, which the panel shows, and picks up what the panel asked for (pause, stop, another decider, a node to look
at). It also colours sumo-gui: a bus amber while its request is open, green when granted, red when refused; a reserved
lane green, a cleared one cyan; a disc on each node. Colours and shapes only: the traffic is the same without them.

By hand, a bus's request is answered TRUE where priority is on: everywhere, by the button, or at one node, in the list
of nodes. Whoever decides, TRUE only permits; run.py's limits hold."""

import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from pathlib import Path
from tkinter import filedialog, ttk
from types import SimpleNamespace
from typing import NamedTuple

import sumo_home  # noqa: F401  (before sumolib and traci: it finds them)
import sumolib
import traci

import decide
import run
import workbook

# after traffic_simulator's palette (src/ui/control_panel.py), its accents darkened until white text reads on them
BG, CARD, ROW, BORDER, OFF = "#1A1E29", "#222834", "#272E3D", "#333D50", "#475569"
ACCENT, GREEN, STOP, TEXT, DIM = "#1F6FD6", "#1B7F43", "#C62828", "#FFFFFF", "#A9B6C9"
YES, NO, WAIT, CYAN = "#2ECC71", "#FF8A8A", "#F59E0B", "#00C8DC"  # an answer's colour, as text and in sumo-gui
BODY, BOLD, SECTION, TITLE = ("Segoe UI", 9), ("Segoe UI", 9, "bold"), ("Segoe UI", 10, "bold"), ("Segoe UI", 13, "bold")
OPTION_NAMES = {"tsp": "TSP", "dbl": "DBL", "dbl-clear": "DBL-CLEAR"}
OPTION_HELP = {"tsp": "Longer or earlier green for the bus", "dbl": "Kerb lane reserved for the bus; signals untouched",
               "dbl-clear": "Kerb lane gets its own green; the rest waits"}
WHO = {"manual": "You", "ai": "AI", "rule": "Rule", "always": "Always yes", "never": "Never (baseline)"}
TRIED_MODEL = "System 2: gemma4:e4b"  # picked at the start when installed: the best of the local ones tried on Bologna
CHOOSE_GGUF = "Choose .gguf file…"  # the last entry of the list of models
BUS_COLOUR = {"asked": WAIT, "TRUE": YES, "FALSE": "#EF4444"}
NODE_COLOUR = {"asked": WAIT, "granted": YES, "active": CYAN}
NODE_TOLD = {"asked": "asking", "granted": "granted", "active": "acting"}
DID = {"EXTEND": "green extended", "EARLY": "green brought forward", "RESERVE": "lane reserved",
       "RELEASE": "lane reopened", "CLEAR_START": "other greens ended", "LANE_GREEN": "bus lane given green"}
ENDED = {"CROSSED": "the bus passed the signal", "TIMEOUT": "the time limit was reached", "FALSE": "refused",
         "LATE": "the answer came after the bus had left", "GONE_BEFORE_ASKED": "the bus left before it was asked about",
         "PASSED": "the bus left the approach", "REFUSED:obstructed": "not reserved, traffic was standing in the lane",
         "REVOKED:obstructed": "reservation ended, traffic stood in the lane", "CLEARED": "the clearance finished",
         "PASSED_BEFORE_GREEN": "the bus passed before its lane's green", "SIMULATION_ENDED": "the run ended",
         "VANISHED": "the bus left the network"}
FRAME_MS = 100
LAYER = 100  # of the shapes in sumo-gui: over the roads, under the vehicles (SUMO's GUIGlObjectTypes.h)
STALL_S = 5  # no step for this long: sumo-gui is probably paused by its own button


class Manual:
    """The person at the panel as a decider: TRUE where priority is on."""
    asks_a_model, kind, model = False, "manual", None

    def __init__(self):
        self.everywhere, self.nodes = False, {}  # node -> on or off, where it differs from everywhere

    def on(self, junction):
        return self.nodes.get(junction, self.everywhere)

    def switches(self):
        return {"everywhere": self.everywhere, "nodes": dict(self.nodes)}

    def decide(self, option, sentences, junction=None):
        return {"answer": self.on(junction), "status": "MANUAL", "reason": "", "raw": "", "latency_s": 0.0,
                "input_tokens": None, "output_tokens": None, "error": None, "guard": None}

    def settings(self):
        return {"decider": "manual", "switches_at_start": self.switches()}

    def warm_up(self, option):
        return None

    def close(self):
        pass


class Row(NamedTuple):
    """One request, as the table and the text under it tell it."""
    time: str
    bus: str
    node: str
    answer: str  # asked, TRUE or FALSE
    failed: bool
    latency: str  # "" when no model was asked
    by: str
    did: str
    ended: str
    reason: str
    sentences: tuple


def short(model):
    """A model's name on the panel: of a .gguf, the file's."""
    return Path(model).name if model and model.lower().endswith(".gguf") else model


def row_of(r):
    result = r.result or {}
    asks = getattr(r.decider, "asks_a_model", False)
    did = ", ".join(dict.fromkeys(DID.get(a["action"], a["action"]) for a in r.actions))
    return Row(f"{r.t0:.0f}", r.bus, r.tls, "asked" if not result else "TRUE" if result["answer"] else "FALSE",
               result.get("status") == "HELD_FALSE", "" if not asks else f"{result['latency_s']:.2f} s" if result else "…",
               short(r.decider.model) if asks else WHO.get(getattr(r.decider, "kind", ""), ""), did,
               ENDED.get(r.end["how"], r.end["how"]) if r.end else "", result.get("error") or result.get("reason") or "",
               tuple(r.sentences.values()))


def net_file(cfg):
    """The network a .sumocfg names."""
    for element in ET.parse(cfg).iter():
        if element.tag in ("net-file", "net", "n") and element.get("value"):
            return Path(cfg).parent / os.path.expandvars(element.get("value").split(",")[0].strip())
    raise ValueError("the .sumocfg names no net-file")


def read_nodes(cfg):
    """The signalised nodes of a scenario's network."""
    return list(dict.fromkeys(logic.id for logic in sumolib.xml.parse(str(net_file(cfg)), "tlLogic")))


def rgb(colour, alpha=255):
    return *(int(colour[i:i + 2], 16) for i in (1, 3, 5)), alpha


class Run(threading.Thread):
    """One run on its own thread. commands: what the panel asks, done here with ctl; snap: the newest state; done: how
    it ended."""

    def __init__(self, args, extra, decider):
        super().__init__(daemon=True)
        self.args, self.extra, self.decider = args, extra, decider
        self.commands, self.deciders, self.retired = queue.Queue(), [decider], []
        self.paused = self.stopped = False
        self.snap = self.done = self.error = None
        self.places, self.painted = {}, None  # node -> where; (kind, name) -> its colour in sumo-gui now

    def run(self):
        try:
            self.done = run.execute(self.args, self.extra, self.decider, self.watch)
        except BaseException as exc:  # SystemExit too: whatever it is, the panel must hear of it
            self.error = str(exc) or type(exc).__name__
        finally:
            for decider in self.deciders:
                decider.close()

    def watch(self, ctl):
        if ctl is None:  # the model is loaded, SUMO not yet started
            return not self.stopped
        while True:
            while not self.commands.empty():
                self.commands.get()(ctl)
            for decider in [d for d in self.retired if ctl.asking is None or ctl.asking.decider is not d]:
                self.retired.remove(decider)
                decider.close()  # its last question is answered: free the graphics card for the new model
            self.snap = self.look(ctl)
            if self.args.gui:
                try:
                    self.paint(self.snap)
                except traci.TraCIException as exc:  # a colour is never worth a run
                    print(f"sumo-gui's colours: {exc}")
            if self.stopped or not self.paused:
                return not self.stopped
            time.sleep(0.05)

    def hand_over(self, decider):
        self.deciders.append(decider)

        def change(ctl):
            self.retired.append(ctl.decider)
            ctl.change_decider(decider)
        self.commands.put(change)

    def log_switches(self, switches):
        self.commands.put(lambda ctl: ctl.log_line({"type": "switch", "time_s": ctl.now, **switches}))

    def show_node(self, node):
        """Centre sumo-gui on a node, close enough to see its lanes."""
        def show(_):
            if node in self.places:
                view = traci.gui.getIDList()[0]
                traci.gui.setZoom(view, max(traci.gui.getZoom(view), 700))
                traci.gui.setOffset(view, *self.places[node])
        self.commands.put(show)

    def paint(self, snap):
        """What sumo-gui shows of the decisions; only what changed is sent."""
        if self.painted is None:
            self.painted = {}
            for tls in traci.trafficlight.getIDList():
                ends = [traci.lane.getShape(lane)[-1] for lane in set(traci.trafficlight.getControlledLanes(tls))]
                if ends:
                    self.places[tls] = tuple(sum(p[i] for p in ends) / len(ends) for i in (0, 1))
                    traci.poi.add(f"sumollm:{tls}", *self.places[tls], rgb(OFF, 150), "sumollm", LAYER, width=8, height=8)
        wanted = {("node", tls): NODE_COLOUR.get(snap.nodes.get(tls), OFF) for tls in self.places}
        wanted.update({("bus", bus): BUS_COLOUR.get(snap.buses.get(bus), ACCENT) for bus in snap.bus_ids})
        wanted.update({("lane", lane): YES for lane in snap.held})
        wanted.update({("lane", lane): CYAN for lane in snap.clearing})
        before, self.painted = self.painted, wanted
        for (kind, name), colour in wanted.items():
            if before.get((kind, name)) == colour:
                continue
            if kind == "node":
                traci.poi.setColor(f"sumollm:{name}", rgb(colour, 150))
            elif kind == "bus":
                traci.vehicle.setColor(name, rgb(colour))
            elif (kind, name) in before:
                traci.polygon.setColor(f"sumollm:{name}", rgb(colour, 170))
            else:
                traci.polygon.add(f"sumollm:{name}", traci.lane.getShape(name), rgb(colour, 170), fill=False, layer=LAYER,
                                  lineWidth=traci.lane.getWidth(name) / 2)
        for kind, name in set(before) - set(wanted):
            if kind == "lane":
                traci.polygon.remove(f"sumollm:{name}", LAYER)

    def look(self, ctl):
        asked = [r for r in ctl.records + ctl.active + ctl.answered if r.result]
        shown = [r for r in ctl.records[-200:] if r.t0 is not None] + ctl.active + ctl.answered
        shown += [ctl.asking] if ctl.asking else []
        rows, buses, nodes = {r.key: row_of(r) for r in shown}, {}, {}
        for r in shown:
            answer = rows[r.key].answer
            if r.end is None:
                buses[r.bus] = answer
                nodes[r.tls] = "active" if r.actions else "granted" if answer == "TRUE" else "asked"
            elif answer == "FALSE" and ctl.now - r.end["time_s"] < 4:  # a refused bus stays red this long
                buses[r.bus] = answer
        return SimpleNamespace(
            t=ctl.now, bus_ids=[v for v in ctl.live if ctl.is_bus.get(v)], held=set(ctl.held), nodes=nodes, buses=buses,
            rows=rows, clearing={f"{c['req'].place}_0" for c in ctl.clearing.values()}, teleports=ctl.teleports,
            asked=len(asked), true=sum(r.result["answer"] for r in asked))


class Window:
    def __init__(self, root, cfg=None):
        self.root, self.nodes, self.job, self.saved = root, None, None, None
        self.cfg = self.last = self.told_row = None
        self.active = self.pending = None  # (who, model) deciding in this run, and the one being loaded to take over
        self.quitting = self.stalled = False
        self.gui = True  # open sumo-gui (the tests don't)
        self.manual, self.found, self.rows, self.loading = Manual(), queue.Queue(), {}, 0
        self.px = lambda size, k=root.winfo_fpixels("1i") / 96: round(size * k)  # sizes follow the display's scaling
        root.title("sumoLLM")
        root.configure(bg=BG)
        self.width = min(self.px(720), root.winfo_screenwidth())
        self.height = min(self.px(860), root.winfo_screenheight() - self.px(90))
        root.geometry(f"{self.width}x{self.height}+0+0")
        root.minsize(self.width, min(self.px(620), self.height))
        self.option, self.who = tk.StringVar(value="tsp"), tk.StringVar(value="manual")
        self.model, self.seed, self.end = tk.StringVar(), tk.StringVar(value="42"), tk.StringVar()
        self.fast = tk.BooleanVar()
        self.names, self.ggufs, self.chosen = [], {}, ""  # the models listed; a .gguf's entry -> its path; the last choice
        self.style()
        self.message = tk.Label(root, bg=ROW, fg=TEXT, font=BODY, anchor="w", justify="left", padx=self.px(12),
                                pady=self.px(6), wraplength=self.width - self.px(24))
        self.message.pack(fill="x", pady=(0, self.px(8)))
        self.build_controls(root)
        self.build_decisions(root)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.scan_models()
        self.search_ggufs()
        self.say("Open a SUMO scenario to start.")
        self.refresh()
        self.tick()
        if cfg:
            self.load(cfg)

    # --- the panel ----------------------------------------------------------------------------------------------------
    def style(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", background=ROW, fieldbackground=ROW, foreground=TEXT, borderwidth=0, font=BODY,
                        rowheight=self.px(22))
        style.configure("Treeview.Heading", background=BORDER, foreground=TEXT, font=BOLD, borderwidth=0)
        style.configure("TCombobox", fieldbackground=ROW, background=BORDER, foreground=TEXT, arrowcolor=TEXT)
        for name in ("Treeview", "TCombobox"):
            style.configure(name, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
        style.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", TEXT)])
        style.map("TCombobox", fieldbackground=[("readonly", ROW)], foreground=[("readonly", TEXT)])
        style.configure("Vertical.TScrollbar", background=OFF, troughcolor=CARD, bordercolor=CARD, arrowcolor=TEXT)
        style.map("Vertical.TScrollbar", background=[("disabled", CARD)], arrowcolor=[("disabled", CARD)])

    def card(self, parent, title, **pack):
        card = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.pack(**{"fill": "x", "padx": self.px(10), "pady": (0, self.px(8)), **pack})
        heading = tk.Label(card, text=title, bg=CARD, fg=TEXT, font=SECTION)
        heading.pack(anchor="w", padx=self.px(8), pady=(self.px(6), self.px(2)))
        body = tk.Frame(card, bg=CARD)
        body.pack(fill="both", expand=True, padx=self.px(8), pady=(0, self.px(8)))
        body.heading, body.card = heading, card
        return body

    def row(self, parent):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x")
        return row

    def button(self, parent, text, command, colour=OFF, **pack):
        button = tk.Button(parent, text=text, command=command, bg=colour, fg=TEXT, activebackground=colour,
                           activeforeground=TEXT, disabledforeground=DIM, relief="flat", bd=0, font=BOLD,
                           pady=self.px(5), cursor="hand2", highlightthickness=1, highlightbackground=CARD,
                           highlightcolor=TEXT)
        button.pack(**{"side": "left", "fill": "x", "expand": True, "padx": 1, "pady": 1, **pack})
        return button

    def label(self, parent, text=""):
        label = tk.Label(parent, text=text, bg=CARD, fg=DIM, font=BODY, justify="left", anchor="w",
                         wraplength=self.px(270))
        label.pack(fill="x")
        return label

    def entry(self, parent, text, variable):
        row = self.row(parent)
        tk.Label(row, text=text, bg=CARD, fg=DIM, font=BODY, width=24, anchor="w").pack(side="left")
        entry = tk.Entry(row, textvariable=variable, bg=ROW, fg=TEXT, insertbackground=TEXT, relief="flat", font=BODY,
                         disabledbackground=CARD, disabledforeground=DIM, width=8)
        entry.pack(side="left", fill="x", expand=True, ipady=2, pady=1)
        return entry

    def build_controls(self, root):
        panel = tk.Frame(root, bg=BG, width=self.px(310))
        panel.pack(side="left", fill="y")
        panel.pack_propagate(False)
        body = self.card(panel, "Scenario")
        self.cfg_label = self.label(body, "None open")
        self.open_button = self.button(self.row(body), "Open .sumocfg…", self.browse, ACCENT)
        body = self.card(panel, "Priority")
        row = self.row(body)
        self.option_buttons = {o: self.button(row, name, lambda o=o: self.pick_option(o)) for o, name in OPTION_NAMES.items()}
        self.option_help = self.label(body)
        body = self.card(panel, "Who decides")
        self.who_buttons = {}
        for line in (("manual", "ai", "rule"), ("always", "never")):
            row = self.row(body)
            for who in line:
                self.who_buttons[who] = self.button(row, WHO[who], lambda w=who: self.pick_who(w))
        self.for_ai = tk.Frame(body, bg=CARD)  # shown for the AI only
        self.models = ttk.Combobox(self.for_ai, textvariable=self.model, state="readonly", font=BODY,
                                   postcommand=self.scan_models)
        self.models.pack(fill="x", pady=self.px(3))
        self.models.bind("<<ComboboxSelected>>", lambda _: self.pick_model())
        self.models.bind("<MouseWheel>", lambda _: "break")  # a stray turn of the wheel must not change the model
        self.for_you = tk.Frame(body, bg=CARD)  # shown for you only
        self.switch_told = self.label(self.for_you)
        self.switch = self.button(self.for_you, "", self.toggle_all)
        self.rule_told = self.label(body, "")
        body = self.card(panel, "Run")
        self.inputs = [self.entry(body, "Seed", self.seed), self.entry(body, "End at time (s), optional", self.end)]
        box = tk.Checkbutton(body, text="Full speed (not real time)", variable=self.fast, bg=CARD, fg=TEXT, selectcolor=ROW,
                             font=BODY, activebackground=CARD, activeforeground=TEXT, disabledforeground=DIM, anchor="w")
        box.pack(fill="x")
        self.inputs.append(box)
        row = self.row(body)
        self.go_button = self.button(row, "", self.go)
        self.stop_button = self.button(row, "■ Stop", self.stop, STOP)
        self.results = self.card(panel, "Results")  # shown after a run
        self.result = self.label(self.results)
        row = self.row(self.results)
        self.export_button = self.button(row, "Export Excel…", self.export, ACCENT)
        self.show_button = self.button(row, "Open Excel", lambda: os.startfile(self.saved))

    def table(self, parent, height, columns):
        frame = tk.Frame(parent, bg=CARD)
        frame.pack(fill="x")
        table = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=height, selectmode="browse")
        for key, title, width in columns:
            table.heading(key, text=title, anchor="w")
            table.column(key, width=self.px(width), minwidth=self.px(30), anchor="w")
        bar = ttk.Scrollbar(frame, command=table.yview)
        table.config(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        table.pack(side="left", fill="x", expand=True)
        return table

    def columns(self, table, shown, stretchy, width, alone):
        """Show these columns; one takes the room of a hidden one."""
        if tuple(table["displaycolumns"]) != shown:
            table.config(displaycolumns=shown)
            table.column(stretchy, width=self.px(width if len(shown) == len(table["columns"]) else alone))

    def build_decisions(self, root):
        side = tk.Frame(root, bg=BG)
        side.pack(side="left", fill="both", expand=True)
        self.clock = tk.Label(side, text="0 s", bg=BG, fg=TEXT, font=TITLE)
        self.clock.pack(anchor="w", padx=self.px(12), pady=(0, self.px(6)))
        body = self.card(side, "Nodes")
        self.node_table = self.table(body, 7, (("node", "Node", 150), ("switch", "Priority", 90), ("state", "State", 90)))
        for state, colour in NODE_COLOUR.items():
            self.node_table.tag_configure(state, foreground=colour)
        self.node_table.bind("<ButtonRelease-1>", self.click_node)
        self.node_table.bind("<space>", lambda _: self.switch_node(self.node_table.focus()))
        self.node_table.bind("<Return>", lambda _: self.show_node(self.node_table.focus()))
        self.node_told = self.label(body)
        self.node_told.config(wraplength=self.px(370))
        self.decisions = self.card(side, "Decisions", fill="both", expand=True)
        self.answers = self.table(self.decisions, 7, (("t", "Time (s)", 58), ("bus", "Bus", 92), ("node", "Node", 56),
                                                      ("answer", "Answer", 92), ("latency", "Latency", 56)))
        for tag, colour in (("TRUE", YES), ("FALSE", NO), ("asked", WAIT)):
            self.answers.tag_configure(tag, foreground=colour)
        self.answers.bind("<<TreeviewSelect>>", lambda _: self.tell())
        frame = tk.Frame(self.decisions, bg=CARD)
        frame.pack(fill="both", expand=True, pady=(self.px(8), 0))
        self.told = tk.Text(frame, bg=ROW, fg=TEXT, font=BODY, height=8, wrap="word", relief="flat",
                            padx=self.px(8), pady=self.px(6), state="disabled")
        self.told.tag_configure("head", font=BOLD)
        self.told.tag_configure("dim", foreground=DIM)
        bar = ttk.Scrollbar(frame, command=self.told.yview)
        self.told.config(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.told.pack(side="left", fill="both", expand=True)
        self.tell()

    # --- the state, shown ---------------------------------------------------------------------------------------------
    @property
    def running(self):
        return self.job is not None and self.job.is_alive()

    def say(self, text="", colour=TEXT):
        self.message.config(text=text, fg=colour)

    @staticmethod
    def show(widget, wanted, **pack):
        if wanted and not widget.winfo_manager():
            widget.pack(**pack)
        elif not wanted and widget.winfo_manager():
            widget.pack_forget()

    def refresh(self):
        """Every control's look, whether it can be pressed and whether it is there at all, from the state."""
        going, who, name = self.running, self.who.get(), OPTION_NAMES[self.option.get()]
        for option, button in self.option_buttons.items():
            chosen = option == self.option.get()
            button.config(bg=ACCENT if chosen else OFF, disabledforeground=TEXT if chosen else DIM,
                          state="disabled" if going else "normal")
        for key, button in self.who_buttons.items():
            loading = self.pending and self.pending[0] == key
            button.config(bg=ACCENT if key == who else OFF, text=WHO[key] + (" (loading…)" if loading else ""))
        self.option_help.config(text=OPTION_HELP[self.option.get()])
        self.show(self.for_ai, who == "ai" or bool(self.pending and self.pending[0] == "ai"), fill="x")
        self.show(self.for_you, who == "manual", fill="x")
        self.rule_told.config(text="TRUE when every deciding fact holds; no model." if who == "rule" else "")
        self.show(self.rule_told, who == "rule", fill="x")
        nodes = self.nodes or ()
        on = sum(map(self.manual.on, nodes))
        self.switch_told.config(text=f"{name} is on at {on} of {len(nodes)} nodes." if nodes else "")
        everywhere = bool(nodes) and on == len(nodes)
        self.switch.config(text=f"Turn {name} {'off' if everywhere else 'on'} everywhere", bg=OFF if everywhere else GREEN,
                           state="normal" if nodes else "disabled")
        for box in (*self.inputs, self.open_button):
            box.config(state="disabled" if going else "normal")
        self.open_button.config(bg=OFF if going or self.nodes else ACCENT)
        started = going and self.last is not None
        self.go_button.config(
            text="▶ Start" if not going else "Loading…" if not started else "▶ Resume" if self.job.paused else "⏸ Pause",
            state="normal" if self.nodes and (started or not going) else "disabled",
            bg=GREEN if self.nodes and (not going or self.job.paused) else OFF)
        self.show(self.stop_button, going, side="left", fill="x", expand=True, padx=1, pady=1)
        self.stop_button.config(state="disabled" if going and self.job.stopped else "normal",
                                text="Stopping…" if going and self.job.stopped else "■ Stop")
        self.show(self.results.card, bool(self.result["text"]) and not going, fill="x", padx=self.px(10))
        for button in (self.export_button, self.show_button):
            button.config(state="normal" if self.saved else "disabled")
        self.columns(self.node_table, ("node", "switch", "state") if who == "manual" else ("node", "state"), "node", 150, 240)
        self.node_told.config(text=" ".join(filter(None, (
            f"Click on/off to switch {name} there." if who == "manual" else "",
            "Click a node to see it in sumo-gui." if going else ""))))
        self.list_nodes()

    def list_nodes(self):
        """The switch and the state of each node."""
        states = self.last.nodes if self.last and self.running else {}
        for node in self.nodes or ():
            values = node, "on" if self.manual.on(node) else "off", NODE_TOLD.get(states.get(node), "")
            if self.node_table.item(node, "values") != values:
                self.node_table.item(node, values=values, tags=(states.get(node, ""),))

    def clear(self):
        """No run on show."""
        self.last = self.saved = None
        self.rows.clear()
        self.answers.delete(*self.answers.get_children())
        self.result.config(text="")
        self.clock.config(text="0 s", fg=TEXT)
        self.decisions.heading.config(text="Decisions")
        self.tell()

    # --- before a run ---------------------------------------------------------------------------------------------------
    def scan_models(self):
        """On its own thread: Ollama may take seconds to answer. Again whenever the list is opened."""
        def scan():
            names = [f"System {n[-1]}: {m}" for n in ("system2", "system1") for m in decide.available_models(n)]
            self.found.put(lambda: listed(names))

        def listed(names):
            self.names = names
            self.models.config(values=[*names, *self.ggufs, CHOOSE_GGUF])
            if names and not self.model.get():
                self.model.set(TRIED_MODEL if TRIED_MODEL in names else names[0])
                self.chosen = self.model.get()
        threading.Thread(target=scan, daemon=True).start()

    def search_ggufs(self):
        """List the chat models in .gguf files on this computer as they are found. Another process looks, at a low
        priority: a run on the real clock must not wait for it."""
        search = subprocess.Popen([sys.executable, "-X", "utf8", decide.__file__], stdout=subprocess.PIPE, encoding="utf-8",
                                  creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        atexit.register(search.kill)

        def read():
            for line in search.stdout:
                self.found.put(lambda path=line.rstrip("\n"): self.add_gguf(path))
        threading.Thread(target=read, daemon=True).start()

    def add_gguf(self, path):
        """List a .gguf by its file name, with its folder if another has the same name. Returns its entry."""
        path = str(Path(path))
        entry = f"System 2: {Path(path).name}"
        if self.ggufs.get(entry, path) != path:
            entry += f" ({Path(path).parent.name})"
        self.ggufs[entry] = path
        self.models.config(values=[*self.names, *self.ggufs, CHOOSE_GGUF])
        return entry

    def pick_model(self):
        """An entry of the list was chosen; the last one asks for a .gguf, which llama.cpp then runs."""
        if self.model.get() == CHOOSE_GGUF:
            self.model.set(self.chosen)  # what stays if the question is cancelled
            path = filedialog.askopenfilename(parent=self.root, title="Choose a chat model for llama.cpp",
                                              filetypes=[("GGUF model", "*.gguf")])
            if not path:
                return
            self.model.set(self.add_gguf(path))
        self.chosen = self.model.get()
        self.pick_who("ai")

    def browse(self):
        path = filedialog.askopenfilename(parent=self.root, title="Open a SUMO scenario",
                                          initialdir=None if self.cfg else run.HERE / "demo",  # something to try
                                          filetypes=[("SUMO scenario", "*.sumocfg"), ("All files", "*.*")])
        if path:
            self.load(path)

    def load(self, path):
        self.loading += 1
        number = self.loading  # a later load, or a start, makes this one void
        self.say(f"Reading {Path(path).name}…")

        def read():
            try:
                nodes = read_nodes(path)
                self.found.put(lambda: number == self.loading and self.loaded(Path(path), nodes))
            except Exception as exc:
                text = f"Can't open {Path(path).name}: {exc}"
                self.found.put(lambda: number == self.loading and self.say(text, NO))
        threading.Thread(target=read, daemon=True).start()

    def loaded(self, path, nodes):
        self.cfg, self.nodes, self.manual = path, nodes, Manual()
        self.clear()
        self.cfg_label.config(text=f"{path.parent.name}/{path.name}: {len(nodes)} signalised nodes")
        self.node_table.delete(*self.node_table.get_children())
        for node in nodes:
            self.node_table.insert("", "end", iid=node)
        self.say("Choose the priority and who decides, then Start." if nodes else
                 "This network has no signals, so there is nowhere to give priority.", TEXT if nodes else WAIT)
        self.refresh()

    def pick_option(self, option):
        self.option.set(option)
        self.refresh()

    def decider(self, who):
        if who == "manual":
            return self.manual
        if who != "ai":
            return decide.Decider(who)
        system, _, model = self.model.get().partition(": ")
        return decide.Decider("system1" if system == "System 1" else "system2", self.ggufs.get(self.model.get(), model))

    def go(self):
        """The one button of a run: start, pause, resume."""
        if self.running:
            self.job.paused = not self.job.paused
            return self.refresh()
        seed, end = self.seed.get().strip(), self.end.get().strip()
        if not seed.isdigit() or end and not end.isdigit():
            return self.say("The seed and the end time are whole numbers.", NO)
        who = self.who.get()
        try:
            decider = self.decider(who)
        except ValueError:
            return self.say("Choose a model first. None is listed if Ollama isn't running.", NO)
        self.loading += 1
        self.clear()
        self.active, self.pending = (who, decider.model), None
        args = SimpleNamespace(cfg=str(self.cfg), option=self.option.get(), decider=decider.kind, model=decider.model,
                               gui=self.gui, seed=int(seed), zone=None, fast=self.fast.get(), out=None)
        extra = ["--end", end] if end else []
        if self.gui:  # beside the panel, on the rest of the screen
            room = max(self.root.winfo_screenwidth() - self.width - self.px(20), 600)
            extra += ["--window-pos", f"{self.root.winfo_screenwidth() - room},{self.root.winfo_rooty() - self.root.winfo_y()}",
                      "--window-size", f"{room},{self.height}"]
        self.job, self.stepped, self.stalled = Run(args, extra, decider), time.perf_counter(), False
        self.job.start()
        self.say(f"Loading {short(decider.model)}…" if decider.asks_a_model else "Starting SUMO…")
        self.refresh()

    # --- during it --------------------------------------------------------------------------------------------------------
    def pick_who(self, who):
        """Before a run: who will decide. During it: a hand-over, which the buttons show once it has happened."""
        if not self.running:
            self.who.set(who)
            return self.refresh()
        try:
            decider = self.decider(who)
        except ValueError:
            return self.say("Choose a model first. None is listed if Ollama isn't running.", NO)
        wanted = who, decider.model
        if wanted == self.pending:
            return
        if wanted == self.active:  # already so: only a hand-over under way is called off
            self.pending = None
            self.say()
            return self.refresh()
        self.pending = wanted
        if not decider.asks_a_model:
            return self.hand_over(decider, wanted, None)
        job, option = self.job, self.option.get()
        self.say(f"Loading {short(decider.model)}. Until it is ready: {short(self.active[1]) or WHO[self.active[0]]}.")

        def warm():
            record = decider.warm_up(option)
            self.found.put(lambda: self.hand_over(decider, wanted, record, job))
        threading.Thread(target=warm, daemon=True).start()
        self.refresh()

    def hand_over(self, decider, wanted, record, job=None):
        if self.pending != wanted or not self.running or job not in (None, self.job):
            return decider.close()  # called off, or its run is over
        self.pending = None
        if record and record["error"]:
            decider.close()
            self.say(f"{short(decider.model)} doesn't answer, so {short(self.active[1]) or WHO[self.active[0]]} goes on: {record['error']}", NO)
        else:
            self.active = wanted
            self.who.set(wanted[0])
            self.job.hand_over(decider)
            if wanted[0] == "manual":
                self.job.log_switches(self.manual.switches())
            self.say(f"Now deciding: {short(decider.model) or WHO[wanted[0]]}. The results will say that the decider changed.")
        self.refresh()

    def switched(self):
        if self.running:
            self.job.log_switches(self.manual.switches())
        self.refresh()

    def toggle_all(self):
        self.manual.everywhere = not all(map(self.manual.on, self.nodes))
        self.manual.nodes.clear()
        self.switched()

    def switch_node(self, node):
        if node and self.who.get() == "manual":
            self.manual.nodes[node] = not self.manual.on(node)
            self.switched()

    def show_node(self, node):
        if node and self.running and self.gui:
            self.job.show_node(node)

    def click_node(self, event):
        """The Priority cell switches the node; the rest of its row shows it in sumo-gui."""
        table, node = self.node_table, self.node_table.identify_row(event.y)
        by_hand = self.who.get() == "manual" and table.identify_column(event.x) == "#2"
        (self.switch_node if by_hand else self.show_node)(node)

    def stop(self):
        self.job.stopped = True
        self.say("Stopping, and saving the results so far…")
        self.stalled = False  # tell again if sumo-gui holds it up
        self.refresh()

    # --- after it -------------------------------------------------------------------------------------------------------
    def finished(self):
        job, self.job, self.pending = self.job, None, None
        if job.error:
            self.say("Stopped before SUMO started." if job.stopped else f"The run failed: {job.error}", TEXT if job.stopped else NO)
            self.result.config(text="" if job.done is None and job.snap is None else "No workbook: the run failed.")
            return self.refresh()
        out, self.saved, early = job.done
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        warnings = [f"Cut short at {early:g} s: don't compare it with full runs."] if early is not None else []
        if summary.get("decider_changed_during_run"):
            warnings.append("The decider changed during the run: these are not one decider's results.")
        if summary.get("decisions", {}).get("held_false"):
            warnings.append(f"{summary['decisions']['held_false']} AI answers failed and counted as FALSE.")
        if self.last and self.last.teleports:
            warnings.append(f"SUMO teleported {self.last.teleports} stuck vehicles.")
        self.result.config(text=f"Saved: {self.saved.name}" if self.saved else f"No workbook; the files are in {out}")
        self.say("\n".join(["Finished.", *warnings]), WAIT if warnings else YES)
        for key, row in self.rows.items():
            if not row.ended:
                self.rows[key] = row._replace(ended="the run ended")
        self.tell()
        self.refresh()

    def export(self):
        copy = workbook.offer_export(self.saved, self.root)
        if copy:
            self.say(f"Exported to {copy}", YES)

    def quit(self):
        if self.running and not self.quitting:  # let it save what it has, then go; closed again: go at once
            self.quitting = True
            self.stop()
            self.leave()
        else:
            self.root.destroy()

    def leave(self):
        if self.running:
            self.root.after(200, self.leave)
        else:
            self.root.destroy()

    # --- the decisions ------------------------------------------------------------------------------------------------
    def list_decisions(self, snap):
        table, newest = self.answers, next(iter(self.answers.get_children()), None)
        follow = not table.selection() or table.selection()[0] == newest  # until an older one is chosen
        for key, row in snap.rows.items():
            if self.rows.get(key) == row:
                continue
            values = row.time, row.bus, row.node, "FALSE (failed)" if row.failed else row.answer, row.latency
            if key in self.rows:
                table.item(key, values=values, tags=(row.answer,))
            else:
                table.insert("", 0, iid=key, values=values, tags=(row.answer,))
            self.rows[key] = row
        with_ai = any(row.latency for row in self.rows.values())
        self.columns(table, ("t", "bus", "node", "answer") + (("latency",) if with_ai else ()), "answer", 92, 148)
        self.decisions.heading.config(text=f"Decisions: {snap.true} TRUE of {snap.asked}")
        newest = next(iter(table.get_children()), None)
        if newest and follow and table.selection() != (newest,):
            table.selection_set(newest)
            table.see(newest)
        self.tell()

    def tell(self):
        """The selected request: the answer, what came of it, and the sentences the decider read."""
        chosen = self.answers.selection()
        row = self.rows.get(chosen[0]) if chosen else None
        if row is not None and row == self.told_row:
            return
        self.told_row = row
        self.told.config(state="normal")
        self.told.delete("1.0", "end")
        if row is None:
            self.told.insert("end", "Each bus that comes near a signal raises one request. It is listed here with the "
                                    "answer, what came of it and what the decider was told. DBL leaves out approaches "
                                    f"shorter than {run.MIN_APPROACH_M:g} m.", "dim")
        else:
            came = row.did or ("" if row.answer != "TRUE" else "nothing yet" if not row.ended else
                               "permitted, but nothing was needed or possible")
            self.told.insert("end", f"{row.bus} at {row.node}: {row.answer}\n", "head")
            self.told.insert("end", "; ".join(filter(None, (
                f"By {row.by}" + (f" in {row.latency}" if row.latency else ""), came, row.ended if row.ended != "refused" else "")))
                + ".\n", "dim")
            self.told.insert("end", (f"{'Error' if row.failed else 'Reason'}: {row.reason}\n" if row.reason else "") + "\n")
            self.told.insert("end", "\n".join(f"• {s}" for s in row.sentences))
        self.told.config(state="disabled")

    # --- the clock ------------------------------------------------------------------------------------------------------
    def tick(self):
        self.root.after(FRAME_MS, self.tick)  # first, so that an error below costs one frame, not the panel
        while not self.found.empty():
            self.found.get()()
        if self.job is None:
            return
        snap, ended = self.job.snap, not self.job.is_alive()  # ended first read: the last snapshot is then in
        if snap is not None and (self.last is None or snap.t != self.last.t or snap.rows != self.last.rows):
            first = self.last is None
            self.last, self.stepped = snap, time.perf_counter()
            if first or self.stalled:
                self.stalled = False
                if not self.job.stopped and not self.pending:
                    self.say()
                self.refresh()
            self.list_decisions(snap)
            self.list_nodes()
            t = int(snap.t)
            stuck = f"   ⚠ {snap.teleports} teleported" if snap.teleports else ""
            self.clock.config(text=f"{t} s  ({t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}){stuck}",
                              fg=WAIT if stuck else TEXT)
        elif self.job.paused and not self.job.stopped:
            self.stepped = time.perf_counter()
        elif self.last and not self.stalled and time.perf_counter() - self.stepped > STALL_S:
            self.stalled = True
            self.say("Press Play in sumo-gui to finish stopping." + (" Closing this again loses the results." if self.quitting else "")
                     if self.job.stopped else "SUMO isn't moving. If sumo-gui was paused with its own button, press Play there.", WAIT)
        if ended:
            self.finished()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on a scaled Windows display
    except Exception:
        pass
    root = tk.Tk()
    Window(root, sys.argv[1] if len(sys.argv) > 1 else None)
    root.mainloop()


if __name__ == "__main__":
    main()
