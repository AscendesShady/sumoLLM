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

import campaign
import controls
import decide
import run
import workbook
from network import MIN_APPROACH_M

# after traffic_simulator's palette (src/ui/control_panel.py), its accents darkened until white text reads on them
BG, CARD, ROW, BORDER, OFF = "#1A1E29", "#222834", "#272E3D", "#333D50", "#475569"
ACCENT, GREEN, STOP, TEXT, DIM = "#1F6FD6", "#1B7F43", "#C62828", "#FFFFFF", "#A9B6C9"
YES, NO, WAIT, CYAN = "#2ECC71", "#FF8A8A", "#F59E0B", "#00C8DC"  # an answer's colour, as text and in sumo-gui
BODY, BOLD, SECTION, TITLE = ("Segoe UI", 9), ("Segoe UI", 9, "bold"), ("Segoe UI", 10, "bold"), ("Segoe UI", 13, "bold")
BY = {"manual": "Decided by you", "rule": "Decided by the rule"}
WHO = {"manual": "You", "ai": "AI", "rule": "Rule", "always": "Always yes", "never": "Never (baseline)"}
KIND_NAMES = {"system2": "Chat model", "system1": "Yes/no model"}  # how the list of models names the two systems
TRIED_MODEL = "Chat model: gemma4:e4b"  # picked at the start when installed: the best of the local ones tried on Bologna
PAUSED = "Paused. Press Resume to go on."
NO_MODEL = "Choose a model in the list first. Ollama's are listed only while Ollama is running."
CHOOSE_GGUF = "Choose .gguf file…"  # the last entry of the list of models
BUS_COLOUR = {"asked": WAIT, "TRUE": YES, "FALSE": "#EF4444"}
NODE_COLOUR = {"asked": WAIT, "granted": YES, "active": CYAN}
NODE_TOLD = {"asked": "asking", "granted": "granted", "active": "acting"}
ENDED = {  # and a control's own, in its told
         "CROSSED": "the bus passed the signal", "TIMEOUT": "the time limit was reached", "FALSE": "refused",
         "LATE": "the answer came after the bus had left", "GONE_BEFORE_ASKED": "the bus left before it was asked about",
         "PASSED": "the bus left the approach", "SIMULATION_ENDED": "the run ended",
         "VANISHED": "the bus left the network"}
FRAME_MS = 100
LAYER = 100  # of the shapes in sumo-gui: over the roads, under the vehicles (SUMO's GUIGlObjectTypes.h)
STALL_S = 5  # no step for this long: sumo-gui is probably paused by its own button


class Manual:
    """The person at the panel as a decider: TRUE where priority is on."""
    asks_a_model, kind, model = False, "manual", None

    def __init__(self):
        self.everywhere, self.nodes = True, {}  # node -> on or off, where it differs from everywhere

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


def name_of(decider):
    return short(decider.model) or WHO.get(decider.kind, decider.kind)


def count(nodes):
    return f"{nodes} node{'' if nodes == 1 else 's'}"


def row_of(r):
    result = r.result or {}
    asks = getattr(r.decider, "asks_a_model", False)
    told = {**ENDED, **controls.ALL[r.option].told}
    did = ", ".join(dict.fromkeys(told.get(a["action"], a["action"]) for a in r.actions))
    return Row(f"{r.t0:.0f}", r.bus, r.tls, "asked" if not result else "TRUE" if result["answer"] else "FALSE",
               result.get("status") == "HELD_FALSE", "" if not asks else f"{result['latency_s']:.2f} s" if result else "…",
               f"Decided by {short(r.decider.model)}" if asks else BY.get(r.decider.kind, name_of(r.decider)), did,
               told.get(r.end["how"], r.end["how"]) if r.end else "", result.get("error") or result.get("reason") or "",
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
        self.snap = self.done = self.error = self.ends = None  # ends: the simulated time it will end at, negative if open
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
        if self.ends is None:
            self.ends = traci.simulation.getEndTime()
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
            for tls in snap.signals:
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
                if answer != "FALSE":  # refused: nothing goes on at the node any more
                    nodes[r.tls] = "active" if r.actions else "granted" if answer == "TRUE" else "asked"
            elif answer == "FALSE" and ctl.now - r.end["time_s"] < 4:  # a refused bus stays red this long
                buses[r.bus] = answer
        return SimpleNamespace(
            signals=ctl.net.signals, t=ctl.now, bus_ids=[v for v in ctl.live if ctl.is_bus.get(v)], held={lane for lane, how in ctl.control.lanes().items() if how == "reserved"}, nodes=nodes, buses=buses,
            rows=rows, clearing={lane for lane, how in ctl.control.lanes().items() if how == "cleared"}, teleports=ctl.teleports,
            asked=len(asked), true=sum(r.result["answer"] for r in asked))


class Batch:
    """The window of a batch: which controls and models, over which seeds; then its progress. The batch itself is
    campaign.py's, on a thread; its runs are processes of their own. Closed during a batch, the window only hides."""

    def __init__(self, window):
        self.window, self.thread, self.stop, self.done, self.total = window, None, None, 0, 0
        self.out = self.last = self.book = None  # the last batch's folder and settings: the same ones go on with it
        px, box = window.px, tk.Toplevel(window.root, bg=BG)
        self.box = box
        box.title("Batch run")
        box.transient(window.root)
        box.geometry(f"+{window.root.winfo_rootx() + px(40)}+{window.root.winfo_rooty() + px(40)}")
        box.protocol("WM_DELETE_WINDOW", box.withdraw)
        box.bind("<Escape>", lambda _: box.withdraw())
        body = window.card(box, "Batch run", pady=px(8))
        self.scenario = window.label(body)
        window.label(body, "Every seed runs without priority, then each control with always yes, the rule and the models "
                           "you choose. Runs go at full speed, without sumo-gui.")
        self.ticks, self.seeds, self.end = {}, tk.StringVar(value="42-46"), tk.StringVar(value=window.end.get())
        self.tick_row = window.row(body)
        window.label(body, "AI models (click to choose; none is fine)")
        frame = window.row(body)
        self.models = tk.Listbox(frame, selectmode="multiple", exportselection=False, height=6, bg=ROW, fg=TEXT, font=BODY,
                                 selectbackground=ACCENT, selectforeground=TEXT, disabledforeground=DIM, relief="flat",
                                 highlightthickness=1, highlightbackground=CARD, highlightcolor=TEXT, activestyle="dotbox")
        bar = ttk.Scrollbar(frame, command=self.models.yview)
        self.models.config(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.models.pack(side="left", fill="x", expand=True)
        self.models.bind("<<ListboxSelect>>", lambda _: self.refresh())
        self.entries = [window.entry(body, "Seeds, e.g. 42-46, 50", self.seeds),
                        window.entry(body, "End at time (s), optional", self.end)]
        self.plan = window.label(body)
        self.bar = ttk.Progressbar(body, style="Horizontal.TProgressbar")
        self.bar.pack(fill="x", pady=px(4))
        self.status = window.label(body)
        row = window.row(body)
        self.go_button = window.button(row, "", self.go)
        self.open_button = window.button(row, "Open Excel", lambda: os.startfile(self.book))
        for variable in (self.seeds, self.end):
            variable.trace_add("write", lambda *_: self.refresh())
        self.show()
        if window.who.get() == "ai" and window.model.get() in self.models.get(0, "end"):
            self.models.selection_set(self.models.get(0, "end").index(window.model.get()))
            self.refresh()

    @property
    def running(self):
        return self.thread is not None

    def show(self):
        """In front, with the controls and models there are now."""
        for option, control in controls.ALL.items():
            if option not in self.ticks:
                self.ticks[option] = tk.BooleanVar(value=option == self.window.option.get())
                tk.Checkbutton(self.tick_row, text=control.name, variable=self.ticks[option], command=self.refresh, bg=CARD,
                               fg=TEXT, selectcolor=ROW, font=BODY, activebackground=CARD, activeforeground=TEXT,
                               disabledforeground=DIM, anchor="w").grid(row=(len(self.ticks) - 1) // 3,
                                                                        column=(len(self.ticks) - 1) % 3, sticky="w")
        self.list_models()
        self.refresh()
        self.box.deiconify()
        self.box.lift()

    def list_models(self):
        """Add the models found since; those listed keep their place, and so stay chosen."""
        state = self.models["state"]
        self.models.config(state="normal")
        for entry in [*self.window.names, *self.window.ggufs]:
            if entry not in self.models.get(0, "end"):
                self.models.insert("end", entry)
        self.models.config(state=state)

    def settings(self):
        """What campaign.batch is to do. ValueError: what is wrong with the form."""
        window, end = self.window, self.end.get().strip()
        if not window.nodes:
            raise ValueError("Open a scenario with signals first.")
        options = [option for option, tick in self.ticks.items() if tick.get()]
        if not options:
            raise ValueError("Tick at least one control.")
        if end and not (end.isdigit() and int(end)):
            raise ValueError("The end time is a whole number of seconds.")
        models = [window.model_of(self.models.get(i)) for i in self.models.curselection()]
        return {"cfg": window.cfg, "seeds": campaign.seeds_of(self.seeds.get()), "options": options, "models": models,
                "end": int(end) if end else None}

    def refresh(self):
        going, window = self.running, self.window
        plan, ready = "", False
        try:
            wanted = self.settings()
            arms, seeds = 1 + len(wanted["options"]) * (2 + len(wanted["models"])), len(wanted["seeds"])
            plan = f"{arms * seeds} runs: {seeds} seed{'' if seeds == 1 else 's'} × {arms} ways to decide."
            plan += f" AI: {', '.join(short(model) for _, model in wanted['models'])}." if wanted["models"] else ""
            plan += " One seed can't be tested for significance; take several." if seeds == 1 else ""
            ready = not window.running
            plan += "" if ready or going else " Waiting for the run in the panel to end."
        except ValueError as exc:
            wanted, plan = None, str(exc)
        self.scenario.config(text=window.cfg_label["text"])
        if not going:
            self.plan.config(text=plan, fg=DIM if wanted else NO)
        for widget in (*self.entries, self.models, *self.tick_row.winfo_children()):
            widget.config(state="disabled" if going else "normal")
        stopping = going and self.stop.is_set()
        again = self.missing and wanted is not None and self.last == self.but_seeds(wanted)
        self.go_button.config(text="Stopping…" if stopping else "■ Stop" if going else "▶ Continue" if again else "▶ Start batch",
                              bg=STOP if going else GREEN if ready else OFF,
                              state="disabled" if stopping or not (going or ready) else "normal")
        self.open_button.config(state="normal" if self.book and not going else "disabled")
        self.bar.config(maximum=max(self.total, 1), value=self.done)

    missing = ()  # the runs a stopped or failed batch still lacks

    @staticmethod
    def but_seeds(settings):
        return {key: value for key, value in settings.items() if key != "seeds"}

    def go(self):
        if self.running:
            self.stop.set()
            self.status.config(text="Stopping. The finished runs are kept and compared.", fg=TEXT)
            return self.window.refresh()
        wanted = self.settings()
        if not (self.missing and self.last == self.but_seeds(wanted)):
            self.out = run.HERE / "runs" / f"campaign_{self.window.cfg.parent.name}_{time.strftime('%Y%m%d_%H%M%S')}"
        self.last, self.stop, self.book, self.missing = self.but_seeds(wanted), threading.Event(), None, ()
        self.done, self.total = 0, 0
        self.status.config(text="Starting…", fg=TEXT)
        found, stop, out = self.window.found, self.stop, self.out

        def work():
            try:
                _, book, missing = campaign.batch(
                    **wanted, out=out, stop=stop, jobs=max(1, min(6, (os.cpu_count() or 2) // 2)),
                    told=lambda *news: found.put(lambda: self.heard(*news)))
                found.put(lambda: self.finished(book, missing))
            except Exception as exc:
                text = str(exc) or type(exc).__name__
                found.put(lambda: self.finished(None, (), text))
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()
        self.window.refresh()

    def heard(self, done, total, line):
        self.done, self.total = done, total
        if not self.stop.is_set():
            self.status.config(text=f"{done} of {total} runs. Last: {line}", fg=TEXT if line.endswith("done") else WAIT)
        self.window.refresh()

    def finished(self, book, missing, error=None):
        stopped, self.thread = self.stop.is_set(), None
        self.book, self.missing = book, missing
        if error:
            text, colour = f"The batch failed: {error}", NO
        elif missing:
            text = (f"{'Stopped' if stopped else 'Finished'}, with {len(missing)} runs missing"
                    + ("" if stopped else f" ({', '.join(missing[:3])}{'…' if len(missing) > 3 else ''})")
                    + f". The others are compared in {book.name}. Continue does the missing ones.")
            colour = WAIT
        else:
            text, colour = f"Finished. Saved: {book.name}", YES
        self.status.config(text=text, fg=colour)
        self.window.say(f"Batch: {text}", colour)
        self.window.refresh()


class Window:
    batch = None  # its window, once opened

    def __init__(self, root, cfg=None):
        self.root, self.nodes, self.job, self.saved = root, None, None, None
        self.cfg = self.last = self.told_row = None
        self.active = self.pending = None  # (who, model) deciding in this run, and the one being loaded to take over
        self.quitting = self.stalled = False
        self.choosing = False  # during a run, the AI was clicked: its model is still to be chosen
        self.gui = True  # open sumo-gui (the tests don't)
        self.manual, self.found, self.rows, self.loading = Manual(), queue.Queue(), {}, 0
        self.px = lambda size, k=root.winfo_fpixels("1i") / 96: round(size * k)  # sizes follow the display's scaling
        root.title("sumoLLM")
        root.configure(bg=BG)
        self.width = min(self.px(720), root.winfo_screenwidth())
        self.height = min(self.px(860), root.winfo_screenheight() - self.px(90))
        root.geometry(f"{self.width}x{self.height}+0+0")
        root.minsize(self.width, min(self.px(620), self.height))
        self.option, self.who = tk.StringVar(value=next(iter(controls.ALL))), tk.StringVar(value="manual")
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
        broken = "; ".join(f"{name}.py: {why}" for name, why in controls.ERRORS.items())
        self.say(f"Left out, because it can't be read: {broken}" if broken else "Open a SUMO scenario to start.",
                 NO if broken else TEXT)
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
        style.configure("Horizontal.TProgressbar", background=YES, troughcolor=ROW, bordercolor=BORDER, lightcolor=YES,
                        darkcolor=YES)
        style.map("TCombobox", fieldbackground=[("readonly", ROW)], foreground=[("readonly", TEXT)])
        # a plain thumb, which disappears when there is nothing to scroll
        style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        style.configure("Vertical.TScrollbar", background=OFF, troughcolor=CARD, bordercolor=CARD, lightcolor=OFF,
                        darkcolor=OFF, gripcount=0, arrowsize=self.px(10))
        style.map("Vertical.TScrollbar", **{part: [("disabled", CARD)] for part in ("background", "lightcolor", "darkcolor")})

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

    def scrolled(self, root, width):
        """A column that scrolls when the window is too low for it; the bar lies in the cards' margin."""
        canvas = tk.Canvas(root, bg=BG, width=width, highlightthickness=0)
        canvas.pack(side="left", fill="y")
        column = tk.Frame(canvas, bg=BG)
        canvas.create_window(0, 0, window=column, anchor="nw", width=width)
        bar = ttk.Scrollbar(canvas, command=canvas.yview)
        canvas.config(yscrollcommand=bar.set)

        def fit(_):
            canvas.config(scrollregion=(0, 0, width, max(column.winfo_reqheight(), canvas.winfo_height())))
            if column.winfo_reqheight() > canvas.winfo_height():
                bar.place(relx=1, anchor="ne", relheight=1, width=self.px(8))
            else:
                bar.place_forget()
        canvas.bind("<Configure>", fit)
        column.bind("<Configure>", fit)
        self.column = canvas
        return column

    def turn(self, event):
        self.column.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"  # over the list of models too: a stray turn of the wheel must not change the model

    def reveal(self, event):
        """Scroll to the control the Tab key went to."""
        canvas, top = self.column, event.widget.winfo_rooty() - self.column.winfo_rooty()
        if top < 0 or top + event.widget.winfo_height() > canvas.winfo_height():
            canvas.yview_moveto((canvas.canvasy(top) - self.px(40)) / float(canvas["scrollregion"].split()[3]))

    def bind_column(self, widget):
        widget.bind("<MouseWheel>", self.turn)
        widget.bind("<FocusIn>", self.reveal)
        for child in widget.winfo_children():
            self.bind_column(child)

    def build_controls(self, root):
        panel = self.scrolled(root, self.px(310))
        body = self.card(panel, "Scenario")
        self.cfg_label = self.label(body, "None open")
        self.found_label, self.problem_label = self.label(body), self.label(body)  # what check.py finds in it
        self.problem_label.config(fg=WAIT)
        self.open_button = self.button(self.row(body), "Open .sumocfg…", self.browse, ACCENT)
        body = self.card(panel, "Priority")
        self.option_rows = self.row(body)
        self.option_help = self.label(body)
        self.new_button = self.button(self.row(body), "+ New AI control…", self.new_control)
        self.list_controls()
        body = self.card(panel, "Who decides")
        self.who_buttons = {}
        for line in (("manual", "ai", "rule"), ("always", "never")):
            row = self.row(body)
            for who in line:
                self.who_buttons[who] = self.button(row, WHO[who], lambda w=who: self.click_who(w))
        self.for_ai = tk.Frame(body, bg=CARD)  # shown for the AI only
        self.models = ttk.Combobox(self.for_ai, textvariable=self.model, state="readonly", font=BODY,
                                   postcommand=self.scan_models)
        self.models.pack(fill="x", pady=self.px(3))
        self.models.bind("<<ComboboxSelected>>", lambda _: self.pick_model())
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
        self.why = self.label(body)  # why Start can't be pressed
        self.batch_button = self.button(self.row(body), "", self.open_batch)
        self.results = self.card(panel, "Results")  # shown after a run
        self.result = self.label(self.results)
        row = self.row(self.results)
        self.export_button = self.button(row, "Export Excel…", self.export, ACCENT)
        self.show_button = self.button(row, "Open Excel", lambda: os.startfile(self.saved))
        self.bind_column(panel)

    def open_batch(self):
        if self.batch is None:
            self.batch = Batch(self)
        else:
            self.batch.show()

    @property
    def batching(self):
        return self.batch is not None and self.batch.running

    def list_controls(self):
        """A button for every control there is, three in a row."""
        for row in self.option_rows.winfo_children():
            row.destroy()
        self.option_buttons = {}
        for number, (option, control) in enumerate(controls.ALL.items()):
            if number % 3 == 0:
                row = self.row(self.option_rows)
            self.option_buttons[option] = self.button(row, control.name, lambda o=option: self.pick_option(o))

    def new_control(self):
        """Ask for a control's name and what its AI should heed; it then stands among the others."""
        like = controls.ALL[self.option.get()]
        box = tk.Toplevel(self.root, bg=BG)
        box.title("New AI control")
        box.transient(self.root)
        box.geometry(f"+{self.root.winfo_rootx() + self.px(40)}+{self.root.winfo_rooty() + self.px(120)}")
        body = self.card(box, f"Works like {like.name}", pady=self.px(8))
        name = tk.StringVar()
        self.label(body, f"{like.help}. To start from another control, cancel and choose that one first.")
        self.label(body, "Name")
        entry = tk.Entry(body, textvariable=name, bg=ROW, fg=TEXT, insertbackground=TEXT, relief="flat", font=BODY)
        entry.pack(fill="x", ipady=2)
        self.label(body, "What should the AI heed first? It knows only what the decisions list shows for a bus: how full it is, when it arrives, "
                         "queues, saturation, people waiting, the road ahead.")
        words = tk.Text(body, bg=ROW, fg=TEXT, insertbackground=TEXT, relief="flat", font=BODY, width=48, height=6, wrap="word")
        words.pack(fill="both", expand=True)
        words.bind("<Tab>", lambda e: (e.widget.tk_focusNext().focus(), "break")[1])
        self.label(body, f"For chat models. The rule and yes/no models go on deciding as for {like.name}.")
        wrong = self.label(body)
        wrong.config(fg=NO)

        def add():
            try:
                option = controls.create(name.get(), like.id, words.get("1.0", "end"))
            except (ValueError, OSError) as exc:
                return wrong.config(text=str(exc))
            box.destroy()
            self.list_controls()
            self.bind_column(self.option_rows)
            self.pick_option(option)
            self.say(f"{controls.ALL[option].name} is added, and chosen.", YES)
        row = self.row(body)
        self.button(row, "Add", add, ACCENT)
        self.button(row, "Cancel", box.destroy)
        box.bind("<Escape>", lambda _: box.destroy())
        entry.focus_set()
        box.grab_set()
        return SimpleNamespace(box=box, name=name, words=words, wrong=wrong, add=add)  # for the tests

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
        self.node_table = self.table(body, 3, (("node", "Node", 150), ("switch", "Priority", 90), ("state", "State", 90)))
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
        going, who, name = self.running, self.who.get(), controls.ALL[self.option.get()].name
        for option, button in self.option_buttons.items():
            chosen = option == self.option.get()
            button.config(bg=ACCENT if chosen else OFF, disabledforeground=TEXT if chosen else DIM,
                          state="disabled" if going else "normal")
        for key, button in self.who_buttons.items():
            loading = self.pending and self.pending[0] == key
            button.config(bg=ACCENT if key == who else OFF, text=WHO[key] + (" (loading…)" if loading else ""))
        self.option_help.config(text=controls.ALL[self.option.get()].help)
        for label in (self.found_label, self.problem_label):
            self.show(label, bool(label["text"]), fill="x", before=self.open_button.master)
        self.show(self.for_ai, who == "ai" or self.choosing or bool(self.pending and self.pending[0] == "ai"), fill="x")
        self.show(self.for_you, who == "manual", fill="x")
        self.rule_told.config(text="TRUE when every deciding fact holds; no model." if who == "rule" else "")
        self.show(self.rule_told, who == "rule", fill="x")
        nodes = self.nodes or ()
        on = sum(map(self.manual.on, nodes))
        self.switch_told.config(text=f"{name} is on at {on} of {count(len(nodes))}." if nodes else "")
        everywhere = bool(nodes) and on == len(nodes)
        self.switch.config(text=f"Turn {name} {'off' if everywhere else 'on'} everywhere", bg=OFF if everywhere else GREEN,
                           state="normal" if nodes else "disabled")
        for box in (*self.inputs, self.open_button, self.new_button):
            box.config(state="disabled" if going else "normal")
        self.open_button.config(bg=OFF if going or self.nodes else ACCENT,
                                state="disabled" if going or self.batching else "normal")
        started = going and self.last is not None
        self.go_button.config(
            text="▶ Start" if not going else "Loading…" if not started else "▶ Resume" if self.job.paused else "⏸ Pause",
            state="normal" if self.nodes and not self.batching and (started or not going) else "disabled",
            bg=GREEN if self.nodes and not self.batching and (not going or self.job.paused) else OFF)
        self.why.config(text="Open a scenario first." if self.nodes is None else "This network has no signals."
                        if not self.nodes else "A batch is running. Start waits for it.")
        self.show(self.why, (not self.nodes or self.batching) and not going, fill="x", before=self.batch_button.master)
        self.batch_button.config(text="Batch run…" if not self.batching else
                                 f"Batch: {self.batch.done} of {self.batch.total or '…'} runs",
                                 state="normal" if self.nodes else "disabled")
        if self.batch:
            self.batch.refresh()
        self.show(self.stop_button, going, side="left", fill="x", expand=True, padx=1, pady=1)
        self.stop_button.config(state="disabled" if going and self.job.stopped else "normal",
                                text="Stopping…" if going and self.job.stopped else "■ Stop")
        self.show(self.results.card, bool(self.result["text"]) and not going, fill="x", padx=self.px(10))
        for button in (self.export_button, self.show_button):
            button.config(state="normal" if self.saved else "disabled")
        self.columns(self.node_table, ("node", "switch", "state") if who == "manual" else ("node", "state"), "node", 150, 240)
        self.node_told.config(text=" ".join(filter(None, (
            f"Click ☑ or ☐ to switch {name} there." if who == "manual" else "",
            "Click a node to see it in sumo-gui." if going else ""))))
        self.list_nodes()

    def list_nodes(self):
        """The switch and the state of each node."""
        states = self.last.nodes if self.last and self.running else {}
        for node in self.nodes or ():
            values = node, "☑ on" if self.manual.on(node) else "☐ off", NODE_TOLD.get(states.get(node), "")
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
            found = [(n, m, f"{kind}: {m}") for n, kind in KIND_NAMES.items() for m in decide.available_models(n)]
            # only a model on this computer is chosen unasked: never a cloud one, nor a server that may not be there
            local = [name for n, m, name in found if decide.provider_of(n, m) == "ollama" and not m.endswith("cloud")]
            self.found.put(lambda: listed([name for *_, name in found], local))

        def listed(names, local):
            self.names = names
            self.models.config(values=[*names, *self.ggufs, CHOOSE_GGUF])
            if self.batch:
                self.batch.list_models()
            if local and not self.model.get():
                self.model.set(TRIED_MODEL if TRIED_MODEL in local else local[0])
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
        entry = f"{KIND_NAMES['system2']}: {Path(path).name}"
        if self.ggufs.get(entry, path) != path:
            entry += f" ({Path(path).parent.name})"
        self.ggufs[entry] = path
        self.models.config(values=[*self.names, *self.ggufs, CHOOSE_GGUF])
        if self.batch:
            self.batch.list_models()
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
        self.cfg_label.config(text=f"{path.parent.name}/{path.name}: {count(len(nodes))} with signals")
        self.node_table.delete(*self.node_table.get_children())
        self.node_table.config(height=max(3, min(7, len(nodes))))
        for node in nodes:
            self.node_table.insert("", "end", iid=node)
        self.say("Choose the priority and who decides, then Start." if nodes else
                 "This network has no signals, so there is nowhere to give priority.", TEXT if nodes else WAIT)
        self.found_label.config(text="Looking at its buses and signals…" if nodes else "")
        self.problem_label.config(text="")
        self.refresh()
        if nodes:
            self.check(path)

    def check(self, path):
        """What check.py finds in the scenario, by a process of its own: a city's takes a while."""
        def look():
            process = subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).with_name("check.py")), str(path),
                                      "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                     errors="replace", creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
            try:
                found = json.loads(process.stdout.splitlines()[-1])
            except (IndexError, ValueError):
                found = {"facts": [], "problems": ["Its buses and signals couldn't be checked."]}
            self.found.put(lambda: self.checked(path, found))
        threading.Thread(target=look, daemon=True).start()

    def checked(self, path, found):
        if path == self.cfg:
            self.found_label.config(text="\n".join(found["facts"][1:]))
            self.problem_label.config(text="\n".join(found["problems"]))
            self.refresh()

    def pick_option(self, option):
        self.option.set(option)
        self.refresh()

    def decider(self, who):
        if who == "manual":
            return self.manual
        if who != "ai":
            return decide.Decider(who)
        return decide.Decider(*self.model_of(self.model.get()))

    def model_of(self, entry):
        """(system, model) of an entry of the list of models."""
        kind, _, model = entry.partition(": ")
        return "system1" if kind == KIND_NAMES["system1"] else "system2", self.ggufs.get(entry, model)

    def go(self):
        """The one button of a run: start, pause, resume."""
        if self.running:
            self.job.paused = not self.job.paused
            if self.job.paused or self.message["text"] == PAUSED:
                self.say(PAUSED if self.job.paused else "")
            return self.refresh()
        seed, end = self.seed.get().strip(), self.end.get().strip()
        if not seed.isdigit() or end and not end.isdigit():
            return self.say("The seed and the end time are whole numbers.", NO)
        who = self.who.get()
        try:
            decider = self.decider(who)
        except ValueError:
            return self.say(NO_MODEL, NO)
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
    def click_who(self, who):
        """During a run the AI's button shows the models first: the one chosen there is loaded and takes over."""
        if self.running and who == "ai" and "ai" not in (self.active[0], self.pending and self.pending[0]):
            self.choosing = True
            self.say(f"Choose the AI's model in the list; it takes over once it is loaded. Until then: {self.deciding()}.")
            self.refresh()
            self.models.focus_set()
        else:
            self.pick_who(who)

    def deciding(self):
        return short(self.active[1]) or WHO[self.active[0]]

    def pick_who(self, who):
        """Before a run: who will decide. During it: a hand-over, which the buttons show once it has happened."""
        if not self.running:
            self.who.set(who)
            return self.refresh()
        try:
            decider = self.decider(who)
        except ValueError:
            return self.say(NO_MODEL, NO)
        self.choosing = False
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
        self.say(f"Loading {short(decider.model)}. Until it is ready: {self.deciding()}.")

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
            self.say(f"{short(decider.model)} doesn't answer, so {self.deciding()} goes on: {record['error']}", NO)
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
        job, self.job, self.pending, self.choosing = self.job, None, None, False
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
        if summary.get("decisions", summary).get("requests") == 0:
            warnings.append("No bus raised a request, so nothing was decided."
                            + (" Try a later end time." if "--end" in job.extra else ""))
        names = [name_of(d) for d in job.deciders]
        loss = [(summary.get(group, {}).get("mean_time_loss_s_per_person"), whom)
                for group, whom in (("bus", "bus passengers"), ("all", "everyone"))]
        self.result.config(text="\n".join((
            f"{controls.ALL[job.args.option].name}, {' then '.join(names)}, seed {job.args.seed}",
            "Time lost per person:\n" + (", ".join(f"{whom} {s:.1f} s" for s, whom in loss if s is not None) or "no trips"),
            f"Saved: {self.saved.name}" if self.saved else f"No workbook; the files are in {out}")))
        self.say("\n".join(["Finished.", *warnings]), WAIT if warnings else YES)
        for key, row in self.rows.items():
            if not row.ended:
                self.rows[key] = row._replace(ended="the run ended")
        self.tell()
        self.refresh()
        self.root.update_idletasks()
        self.column.yview_moveto(1)  # to the results, where the window is too low for all

    def export(self):
        copy = workbook.offer_export(self.saved, self.root)
        if copy:
            self.say(f"Exported to {copy}", YES)

    def quit(self):
        if (self.running or self.batching) and not self.quitting:  # let it save what it has, then go; closed again: go at once
            self.quitting = True
            if self.batching:
                self.batch.stop.set()
                self.say("Stopping the batch. The finished runs are kept.")
            else:
                self.stop()
            self.leave()
        else:
            self.root.destroy()

    def leave(self):
        if self.running or self.batching:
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
        self.decisions.heading.config(text=f"{controls.ALL[self.job.args.option].name} decisions: {snap.true} TRUE of {snap.asked}")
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
                                    f"shorter than {MIN_APPROACH_M:g} m.", "dim")
        else:
            came = row.did or ("" if row.answer != "TRUE" else "nothing yet" if not row.ended else
                               "permitted, but nothing was needed or possible")
            self.told.insert("end", f"{row.bus} at {row.node}: {row.answer}\n", "head")
            self.told.insert("end", "; ".join(filter(None, (
                row.by + (f" in {row.latency}" if row.latency else ""), came, row.ended if row.ended != "refused" else "")))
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
                if not (self.job.stopped or self.pending or self.choosing or self.job.paused):
                    self.say()
                self.refresh()
            self.list_decisions(snap)
            self.list_nodes()
            t = int(snap.t)
            stuck = f"   ⚠ {snap.teleports} teleported" if snap.teleports else ""
            of = f" of {self.job.ends:.0f}" if self.job.ends and self.job.ends > 0 else ""
            self.clock.config(text=f"{t}{of} s  ({t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}){stuck}",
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
