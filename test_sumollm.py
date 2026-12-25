"""Checks for sumoLLM on a generated one-junction scenario (the one in demo/, made afresh in a temporary folder).

    python -m pytest test_sumollm.py -q          (from this folder, with the venv; pip install pytest)
"""

import gc
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import sumo_home  # noqa: F401  (before sumolib)
import sumolib

import campaign
import check
import controls
import decide
import network
import run
import words
import workbook
from xlsx import read_xlsx

TEMPORARY = tempfile.TemporaryDirectory(prefix="sumollm_")
DEMO = Path(TEMPORARY.name) / "demo"
SEED = 7

NODES = """<nodes>
  <node id="C" x="0" y="0" type="traffic_light"/>
  <node id="W" x="-350" y="0"/><node id="E" x="350" y="0"/><node id="N" x="0" y="300"/><node id="S" x="0" y="-300"/>
</nodes>"""
EDGES = """<edges>
  <edge id="W2C" from="W" to="C" numLanes="3" speed="13.89"/><edge id="C2E" from="C" to="E" numLanes="3" speed="13.89"/>
  <edge id="E2C" from="E" to="C" numLanes="3" speed="13.89"/><edge id="C2W" from="C" to="W" numLanes="3" speed="13.89"/>
  <edge id="N2C" from="N" to="C" numLanes="2" speed="13.89"/><edge id="C2N" from="C" to="N" numLanes="2" speed="13.89"/>
  <edge id="S2C" from="S" to="C" numLanes="2" speed="13.89"/><edge id="C2S" from="C" to="S" numLanes="2" speed="13.89"/>
</edges>"""
FLOWS = [("W2C", "C2E", 900), ("W2C", "C2S", 150), ("W2C", "C2N", 100), ("E2C", "C2W", 900), ("E2C", "C2N", 150),
         ("E2C", "C2S", 100), ("N2C", "C2S", 450), ("S2C", "C2N", 450), ("N2C", "C2E", 60), ("S2C", "C2W", 60)]
ROUTES = "\n".join(
    ['<routes>',
     '  <vType id="car" vClass="passenger"/>',
     '  <vType id="bus" vClass="bus" length="12"><param key="occupancy" value="45"/></vType>']
    + [f'  <flow id="f{i}" type="car" begin="0" end="900" from="{a}" to="{b}" vehsPerHour="{v}" '
       f'departLane="best" departSpeed="max"/>' for i, (a, b, v) in enumerate(FLOWS)]
    + ['  <flow id="busEW" type="bus" line="L1" begin="5" end="900" period="75" from="W2C" to="C2E" '
       'departLane="best" departSpeed="max"/>',
       '  <flow id="busWE" type="bus" line="L2" begin="40" end="900" period="75" from="E2C" to="C2W" '
       'departLane="best" departSpeed="max"/>',
       '</routes>'])
CFG = """<configuration>
  <input><net-file value="demo.net.xml"/><route-files value="demo.rou.xml"/>
    <additional-files value="tls_states.add.xml"/></input>
  <time><begin value="0"/><end value="1200"/></time>
  <report><no-step-log value="true"/></report>
</configuration>"""
TLS_STATES = '<additional><timedEvent type="SaveTLSStates" source="C" dest="tls_states.xml"/></additional>'


def write_scenario(folder, nodes, edges, *options):
    folder.mkdir(exist_ok=True)
    for name, text in (("demo.nod.xml", nodes), ("demo.edg.xml", edges), ("demo.rou.xml", ROUTES),
                       ("demo.sumocfg", CFG), ("tls_states.add.xml", TLS_STATES)):
        (folder / name).write_text(text, encoding="utf-8")
    subprocess.run([sumolib.checkBinary("netconvert"), "-n", "demo.nod.xml", "-e", "demo.edg.xml",
                    "-o", "demo.net.xml", "--no-turnarounds", "-W", *options], cwd=folder, check=True)
    return folder / "demo.sumocfg"


@pytest.fixture(scope="session")
def cfg():
    return write_scenario(DEMO, NODES, EDGES)


def split_scenario(folder, stub_node=""):
    """The demo with its western approach split as real networks split theirs: 200 m, 138 m and a 12 m stub."""
    nodes = NODES.replace("</nodes>", f'<node id="W1" x="-150" y="0"/><node id="W2" x="-12" y="0" {stub_node}/></nodes>')
    west = '<edge id="W2C" from="W" to="C" numLanes="3" speed="13.89"/>'
    assert west in EDGES
    split = "".join(west.replace("W2C", name).replace('from="W" to="C"', f'from="{a}" to="{b}"')
                    for name, a, b in (("W2C", "W", "W1"), ("mid", "W1", "W2"), ("stub", "W2", "C")))
    return write_scenario(folder, nodes, EDGES.replace(west, split))


@pytest.fixture
def split_cfg(tmp_path):
    return split_scenario(tmp_path / "split")


def trips(path):
    """The tripinfo elements, without the header comment (it carries the date and options)."""
    return re.findall(r"<tripinfo .*?/>|<tripinfo .*?</tripinfo>", path.read_text(), flags=re.S)


def run_arm(cfg, tmp_path, name, option, decider, model=None):
    argv = ["--cfg", str(cfg), "--option", option, "--decider", decider, "--headless", "--fast", "--seed", str(SEED),
            "--out", str(tmp_path / name)]
    out = run.main(argv + (["--model", model] if model else []))
    lines = [json.loads(line) for line in (out / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    return out, lines


@pytest.fixture(scope="session")
def plain(cfg, tmp_path_factory):
    """Plain SUMO, no TraCI: the reference every never-arm must reproduce exactly."""
    out = tmp_path_factory.mktemp("plain") / "tripinfo.xml"
    subprocess.run([sumolib.checkBinary("sumo"), "-c", str(cfg), "--seed", str(SEED), "--tripinfo-output", str(out),
                    "--tripinfo-output.write-unfinished", "true"], check=True)
    return trips(out)


@pytest.mark.parametrize("option", run.OPTIONS)
def test_never_reproduces_plain_sumo_exactly(cfg, tmp_path, plain, option):
    out, lines = run_arm(cfg, tmp_path, "never", option, "never")
    assert trips(out / "tripinfo.xml") == plain
    requests = [l for l in lines if l["type"] == "request"]
    assert requests and not any(r["actions"] for r in requests)
    assert all(r["sentences"].get("bus") and r["sentences"].get("more_people_on") for r in requests)
    told = [sentence for r in requests for sentence in r["sentences"].values()]
    assert not [sentence for sentence in told if re.search(r"\d", sentence)], "a number reached the decider"
    assert any("saturation" in sentence for sentence in told)
    book = read_xlsx(out / f"{out.name}.xlsx")  # every run saves its workbook
    assert list(book) == ["Summary", "Decisions", "Actions", "Trips", "Settings"]
    assert len(book["Decisions"]) == len(requests) + 1 and len(book["Trips"]) == len(plain) + 1


@pytest.mark.parametrize("system, option", [("system1", "tsp"), ("system2", "dbl-clear")])
def test_a_model_that_always_fails_is_the_baseline(cfg, tmp_path, plain, system, option):
    out, lines = run_arm(cfg, tmp_path, "broken", option, system, model="no-such-model-sumollm")
    assert trips(out / "tripinfo.xml") == plain
    requests = [l for l in lines if l["type"] == "request" and l["status"]]
    assert requests and all(r["status"] == "HELD_FALSE" and r["answer"] is False for r in requests)


def test_words_say_what_the_numbers_mean():
    assert [words.queue(s) for s in (0, 0.05, 0.25, 0.5, 0.7, 0.9)] == [
        "no queue", "a short queue at the stop line only", "a queue over about a quarter of it",
        "a queue over about half of it", "a queue over more than half of it", "a queue reaching back to its far end"]
    said = words.road("Its own road", {"queue_share": 0.5, "saturation": 1.0}, "A")
    assert "from signal A to this one" in said and "about half" in said and "at saturation" in said
    for people, others in ((45, 0), (45, 44), (45, 45), (45, 46), (45, 200), (0, 0), (0, 9)):
        said = words.more_on_bus(people, others, "waiting")
        assert said.startswith("More" if people > others else "No more")
        assert ("more" in said.split(": ")[1]) <= (people > others), said
    for gained, lost, moves in ((100, 0, "more"), (100, 10, "more"), (50, 50, "no more"), (10, 100, "fewer")):
        assert f"moves {moves} people" in words.trade("a hold of its green", gained, lost)


def test_the_network_is_indexed(tmp_path):
    """Two signals 12 m apart: each road knows its length, its lanes' greens and the signal behind it."""
    cfg = split_scenario(tmp_path / "split", 'type="traffic_light"')
    out, _ = run_arm(cfg, tmp_path, "index", "tsp", "never")
    index = json.loads((out / "network.json").read_text(encoding="utf-8"))
    assert set(index) == {"C", "W2"}
    stub, west = index["C"]["approaches"]["stub"], index["W2"]["approaches"]["mid"]
    assert stub["from_signal"] == "W2" and west["from_signal"] is None and west["road"] == ["mid", "W2C"]
    assert stub["road_length_m"] < 13 and west["road_length_m"] > 300
    assert len(west["lanes"]) == 3
    for lane in stub["lanes"].values():
        assert 0 < lane["green_s"] < index["C"]["cycle_s"]


@pytest.fixture
def own_controls(tmp_path, monkeypatch):
    """New controls go to a folder of the test's, and are forgotten afterwards."""
    folder = tmp_path / "own"
    folder.mkdir()
    before = dict(controls.ALL)
    monkeypatch.setattr(controls, "MINE", folder)
    controls.__path__.append(str(folder))
    yield folder
    controls.__path__.remove(str(folder))
    controls.ALL.clear()
    controls.ALL.update(before)
    controls.ERRORS.clear()
    for name in [name for name in sys.modules if name.startswith("controls.my_") or name == "controls.broken"]:
        del sys.modules[name]


def test_a_control_file_is_a_feature(cfg, tmp_path, own_controls):
    said = 'Favour "late" buses.\nNever one that is \\ empty.'
    assert controls.create("Late buses", "dbl", said) == "late-buses"
    assert list(controls.ALL) == ["tsp", "dbl", "dbl-clear", "late-buses"]
    mine = controls.ALL["late-buses"]
    assert mine.role == controls.ALL["dbl"].role and mine.instructions == said
    assert said in decide.user_message("late-buses", {"bus": "."}) and "operator" not in decide.user_message("dbl", {"bus": "."})
    for name, text in (("Late buses", "x"), ("TSP", "x"), ("...", "x"), ("Other", " ")):
        with pytest.raises(ValueError):
            controls.create(name, "tsp", text)
    (own_controls / "broken.py").write_text("import nothing_like_it", encoding="utf-8")
    assert "late-buses" in controls.load() and "broken" in controls.ERRORS, "a broken file took the others down"
    results = [run_arm(cfg, tmp_path, name, name, "always")[0] for name in ("dbl", "late-buses")]
    first, second = (trips(out / "tripinfo.xml") for out in results)
    assert first == second, "the same mechanism acted differently under another name"


def program_phases(cfg):
    net = sumolib.net.readNet(str(DEMO / "demo.net.xml"), withPrograms=True)
    program = next(iter(net.getTLSSecure("C").getPrograms().values()))
    return program.getPhases()


def test_always_tsp_stays_inside_the_program(cfg, tmp_path):
    out, lines = run_arm(cfg, tmp_path, "always_tsp", "tsp", "always")
    actions = [a for l in lines if l["type"] == "request" for a in l["actions"]]
    assert any(a["action"] in ("EXTEND", "EARLY") for a in actions), "always-yes never adjusted a green"
    for a in actions:
        assert a["seconds"] <= a["cap"] + 1e-6
        if a["action"] == "EARLY":
            assert a["spent"] + a["remaining_before"] - a["seconds"] >= a["min_green"] - 1e-6
    # the phases follow the program's order, and amber / all-red keep their programmed lengths
    phases = program_phases(cfg)
    starts = []  # (phase, the time it began); SaveTLSStates writes every step
    for e in sumolib.xml.parse(str(DEMO / "tls_states.xml"), "tlsState"):
        if not starts or starts[-1][0] != int(e.phase):
            starts.append((int(e.phase), float(e.time)))
    assert len(starts) > 10
    for (p0, t0), (p1, t1) in zip(starts[1:], starts[2:]):  # the first phase may have begun before t=0
        assert p1 == (p0 + 1) % len(phases), f"phase {p0} -> {p1} at {t1}"
        if not network.is_green(phases[p0].state):
            assert abs((t1 - t0) - phases[p0].duration) < 1e-6, f"clearance phase {p0} lasted {t1 - t0}"
    summary = json.loads((out / "summary.json").read_text())
    assert summary["teleports"] == 0


def test_always_dbl_reserves_and_restores(cfg, tmp_path):
    out, lines = run_arm(cfg, tmp_path, "always_dbl", "dbl", "always")
    actions = [a for l in lines if l["type"] == "request" for a in l["actions"]]
    reserved = [a for a in actions if a["action"] == "RESERVE"]
    assert reserved, "always-yes never reserved a lane"
    assert len([a for a in actions if a["action"] == "RELEASE"]) >= 1
    summary = json.loads((out / "summary.json").read_text())
    assert summary["teleports"] == 0


def test_always_dbl_clear_clears_safely(cfg, tmp_path):
    out, lines = run_arm(cfg, tmp_path, "always_clear", "dbl-clear", "always")
    actions = [a["action"] for l in lines if l["type"] == "request" for a in l["actions"]]
    assert "LANE_GREEN" in actions, "always-yes never cleared a lane"
    assert any(l["type"] == "resume" for l in lines), "the program never resumed"
    states = [e.state for e in sumolib.xml.parse(str(DEMO / "tls_states.xml"), "tlsState")]
    for before, after in zip(states, states[1:]):
        for a, b in zip(before, after):
            assert not (a in "Gg" and b in "rs"), f"a link went green to red with no amber: {before} -> {after}"
    assert json.loads((out / "summary.json").read_text())["teleports"] == 0


@pytest.mark.parametrize("option", ["dbl", "dbl-clear"])
def test_dbl_spans_a_split_approach(split_cfg, tmp_path, option):
    out, lines = run_arm(split_cfg, tmp_path, "split_" + option, option, "always")
    west = [l for l in lines if l["type"] == "request" and l["place"] == "stub"]
    assert west and all(r["telemetry"]["approach_edges"] == ["W2C", "mid", "stub"] for r in west)
    assert not any(r["end"]["how"] == "LATE" for r in west)
    assert json.loads((out / "summary.json").read_text())["teleports"] == 0
    if option == "dbl-clear":
        assert any(a["action"] == "LANE_GREEN" for r in west for a in r["actions"])
        return
    reserved = [[a["lane"] for a in r["actions"] if a["action"] == "RESERVE"] for r in west]
    assert ["W2C_0", "mid_0", "stub_0"] in reserved, "no reservation ever ran the whole approach"
    for request in west:  # every lane it closed, it opened again
        lanes = {kind: sorted(a["lane"] for a in request["actions"] if a["action"] == kind)
                 for kind in ("RESERVE", "RELEASE")}
        assert lanes["RESERVE"] == lanes["RELEASE"]


def west_queues(lines):
    """The queue TSP's telemetry gives the approach that ends in the stub, one entry a request."""
    return [l["telemetry"]["approaches"]["stub"] for l in lines
            if l["type"] == "request" and "stub" in l["telemetry"].get("approaches", {})]


def test_queues_are_measured_along_a_split_road(split_cfg, tmp_path):
    _, lines = run_arm(split_cfg, tmp_path, "split_tsp", "tsp", "never")
    queues = west_queues(lines)
    assert max(q["queued_vehicles"] for q in queues) > 6, "only the 12 m stub's own cars were counted"
    for q in queues:  # a queue is the room its vehicles take (cars 7.5 m, buses 14.5 m with their gaps) of 350 m
        assert q["queue_share"] <= q["queued_vehicles"] * 14.5 / 300, "a few cars read as a long queue"
    assert any(q["bus_approach"] for q in queues) and not any(q["cross"] for q in queues if q["bus_approach"])


def test_a_stub_between_two_signals_is_not_an_approach(tmp_path):
    cfg = split_scenario(tmp_path / "split", 'type="traffic_light"')
    out, lines = run_arm(cfg, tmp_path, "stub_dbl", "dbl", "always")
    places = {l["place"] for l in lines if l["type"] == "request"}
    assert "mid" in places and "stub" not in places
    assert json.loads((out / "summary.json").read_text())["decisions"]["skipped_short_approach"] > 0
    _, lines = run_arm(cfg, tmp_path, "stub_tsp", "tsp", "never")
    queues = west_queues(lines)
    assert any(q["queued_vehicles"] for q in queues), "nothing ever stood on the stub"
    assert all(q["queue_share"] < 0.75 for q in queues), "a car on the stub read as a queue reaching back"


@pytest.fixture(scope="session")
def footpath_cfg(tmp_path_factory):
    """The demo as many cities have it: driving on the left, and a footpath as each road's lane 0."""
    edges = EDGES.replace('speed="13.89"/>', 'speed="13.89" sidewalkWidth="2"/>')
    return write_scenario(tmp_path_factory.mktemp("region") / "left", NODES, edges, "--lefthand")


@pytest.mark.parametrize("option, action", [("dbl", "RESERVE"), ("dbl-clear", "LANE_GREEN")])
def test_the_kerb_lane_is_not_the_footpath(footpath_cfg, tmp_path, option, action):
    out, lines = run_arm(footpath_cfg, tmp_path, option, option, "always")
    requests = [l for l in lines if l["type"] == "request" and l["asked_s"] is not None]
    done = [a for l in requests for a in l["actions"] if a["action"] == action]
    assert done and {l["telemetry"]["lane"] for l in requests} == {"W2C_1", "E2C_1"}
    assert option == "dbl-clear" or {a["lane"] for a in done} == {"W2C_1", "E2C_1"}
    assert any(l["telemetry"]["bus"]["in_the_lane"] for l in requests)
    index = json.loads((out / "network.json").read_text(encoding="utf-8"))
    assert list(index["C"]["approaches"]["W2C"]["lanes"]) == ["W2C_1", "W2C_2", "W2C_3"]
    # always-yes DBL now and then strands a car in the wrong lane as the lane closes, footpath or not: not judged here
    assert option == "dbl" or json.loads((out / "summary.json").read_text())["teleports"] == 0


@pytest.fixture(scope="session")
def crossing_cfg(tmp_path_factory):
    """The demo with a railway over its western road."""
    nodes = NODES.replace("</nodes>", '<node id="X" x="-150" y="0" type="rail_crossing"/><node id="RN" x="-150" y="200"/>'
                                      '<node id="RS" x="-150" y="-200"/></nodes>')
    west = '<edge id="W2C" from="W" to="C" numLanes="3" speed="13.89"/>'
    rail = "".join(f'<edge id="{a}{b}" from="{a}" to="{b}" numLanes="1" speed="30" allow="rail"/>' for a, b in (("RN", "X"), ("X", "RS")))
    edges = EDGES.replace(west, west.replace('to="C"', 'to="X"') + west.replace("W2C", "X2C").replace('from="W"', 'from="X"') + rail)
    return write_scenario(tmp_path_factory.mktemp("region") / "rail", nodes, edges)


@pytest.mark.parametrize("option", run.OPTIONS)
def test_level_crossings_are_left_alone(crossing_cfg, tmp_path, option):
    out, lines = run_arm(crossing_cfg, tmp_path, option, option, "always")
    requests = [l for l in lines if l["type"] == "request"]
    assert {l["junction"] for l in requests} == {"C"} and any(l["actions"] for l in requests)
    assert set(json.loads((out / "network.json").read_text(encoding="utf-8"))) == {"C"}


def test_check_tells_what_a_scenario_has_and_lacks(cfg, footpath_cfg, crossing_cfg, tmp_path):
    for scenario, crossings in ((cfg, False), (footpath_cfg, False), (crossing_cfg, True)):
        before = sorted(p.name for p in scenario.parent.iterdir())
        found = check.check(scenario)
        assert not found["problems"], found
        text = "\n".join(found["facts"])
        assert "1 signals" in text and "23 buses" in text and "pass 1 of the 1 signals" in text and "2 approaches with" in text
        assert ("level crossing" in text) is crossings
        assert sorted(p.name for p in scenario.parent.iterdir()) == before, "it only reads"
    routes = (cfg.parent / "demo.rou.xml").read_text(encoding="utf-8")
    for name, text, told in (("empty", "<routes/>", "No vehicles"),
                             ("carless", routes.replace(' vClass="bus"', ""), "Named like buses")):
        folder = tmp_path / name
        shutil.copytree(cfg.parent, folder)
        (folder / "demo.rou.xml").write_text(text, encoding="utf-8")
        assert told in "\n".join(check.check(folder / "demo.sumocfg")["problems"])


def test_a_turner_loaded_while_its_lane_is_reserved_does_not_end_the_run(tmp_path):
    """Right turners have only the kerb lane; SUMO quit when it loaded one while a reservation had it closed."""
    cfg = write_scenario(tmp_path / "turners", NODES, EDGES)
    turners = "".join(f'<vehicle id="turner{i}" type="car" depart="{i * 5}"><route edges="W2C C2S"/></vehicle>'
                      for i in range(180))
    (cfg.parent / "turners.rou.xml").write_text(f"<routes>{turners}</routes>", encoding="utf-8")
    cfg.write_text(CFG.replace('"demo.rou.xml"', '"demo.rou.xml,turners.rou.xml"').replace(
        "<report>", '<processing><route-steps value="5"/></processing><report>'), encoding="utf-8")
    out, lines = run_arm(cfg, tmp_path, "turners_dbl", "dbl", "always")
    assert any(a["action"] == "RESERVE" for l in lines if l["type"] == "request" for a in l["actions"])
    assert json.loads((out / "summary.json").read_text())["ended_early_at_s"] is None
    assert sum('id="turner' in trip for trip in trips(out / "tripinfo.xml")) == 180


YES = {"exit_lane": "The bus's exit lane is clear: the road it leaves by has room for it.",
       "more_people_on": "More people are on the bus than waiting on the cross streets.",
       "others": "Traffic is queued in the other lanes ahead of the bus: a long queue, with nobody standing in them.",
       "route_clear": "The road ahead on the bus's route is clear.",
       "route_free": "The bus's route ahead is free of lane clearances."}
LANE = {"tsp": "", "dbl": "The kerb lane ahead of the bus is free of standing traffic: it is empty.",
        "dbl-clear": "Traffic is moving in the bus's lane ahead of it (2 vehicles)."}
NO = {"exit_lane": "The bus's exit lane is full: the road it leaves by has no room for it.",
      "more_people_on": "No more people are on the bus than waiting on the cross streets.",
      "others": "No traffic is queued in the other lanes ahead of the bus.",
      "route_clear": "The road ahead on the bus's route is not clear: at C a queue reaches back.",
      "route_free": "The bus's route ahead is not free of lane clearances: C is clearing a lane for a bus."}


@pytest.mark.parametrize("option", run.OPTIONS)
def test_rule_needs_every_fact(option):
    rule = decide.Decider("rule")
    facts = {**YES, "lane": LANE[option]}
    assert set(controls.ALL[option].rules) == set(controls.ALL[option].questions)
    assert rule.decide(option, facts)["answer"] is True
    no_lane = {"dbl": "The kerb lane ahead of the bus is not free of standing traffic: 1 vehicles stand in it.",
               "dbl-clear": "The bus's lane ahead of it is empty."}
    for key, _ in controls.ALL[option].rules.values():
        assert rule.decide(option, {**facts, key: no_lane[option] if key == "lane" else NO[key]})["answer"] is False


def test_export_copies_the_workbook_or_does_nothing(tmp_path, monkeypatch):
    filedialog = pytest.importorskip("tkinter.filedialog")
    saved = tmp_path / "run.xlsx"
    saved.write_bytes(b"book")
    for chosen, copied in ((str(tmp_path / "mine.xlsx"), True), ("", False), (str(saved), True)):
        monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **_: chosen)
        assert bool(workbook.offer_export(saved)) is copied
    assert (tmp_path / "mine.xlsx").read_bytes() == b"book" == saved.read_bytes()


def test_campaign_pairs_its_seeds_and_goes_on(cfg, tmp_path):
    assert campaign.seeds_of("42-44,50, 7") == [42, 43, 44, 50, 7]
    argv = ["--cfg", str(cfg), "--options", "dbl-clear", "--jobs", "4", "--out", str(tmp_path / "camp"), "--seeds"]
    out = campaign.main(argv + ["1-2"])
    first = (out / "never_1" / "summary.json").stat().st_mtime_ns
    campaign.main(argv + ["1-3"])
    assert (out / "never_1" / "summary.json").stat().st_mtime_ns == first, "a finished run was run again"
    book = read_xlsx(out / "camp.xlsx")
    assert len(book["Runs"]) == 1 + 3 * 3
    title, *rows = book["Comparisons"]
    by_run = {(r[0], r[1]): r[3] for r in book["Runs"][1:]}
    row = next(r for r in rows if r[1] == "dbl-clear always")
    assert row[title.index("Seeds")] == 3
    gaps = [by_run["dbl-clear always", s] - by_run["never", s] for s in (1, 2, 3)]
    assert abs(row[title.index("Mean difference (s/person)")] - sum(gaps) / 3) < 1e-9


def test_batch_settings(tmp_path, cfg):
    for text in ("", "5-3", "a", "1-2-3", "1-99999", str(2 ** 31)):
        with pytest.raises(ValueError):
            campaign.seeds_of(text)
    assert list(campaign.label_models([("system2", "a:1")])) == ["model"]
    assert list(campaign.label_models([("system2", "a:1"), ("system1", "a:1"), ("system2", "x/b.gguf")])) == ["a:1", "a:1+", "b.gguf"]
    kept = tmp_path / "campaign.json"
    kept.write_text(json.dumps({"cfg": "other", "options": ["tsp"], "model": None, "system": "system2"}), encoding="utf-8")
    with pytest.raises(ValueError, match="other settings"):
        campaign.batch(cfg, [1], ["tsp"], out=tmp_path)


def test_a_stopped_run_leaves_nothing_behind(tmp_path):
    """Stopped at any moment, also just as it starts something of its own."""
    child = f"import time, pathlib; time.sleep(2.5); pathlib.Path(r'{tmp_path}', 'alive').write_text('')"
    parent = f"import subprocess, sys\nwhile True: subprocess.Popen([sys.executable, '-c', {child!r}]).poll(); __import__('time').sleep(.2)"
    tree = campaign.Tree([sys.executable, "-c", parent], subprocess.DEVNULL)
    time.sleep(1.5)
    tree.end()
    tree.close()
    time.sleep(3)
    assert tree.process.poll() is not None and not (tmp_path / "alive").exists()


def test_batch_skips_models_that_answer_nothing(cfg, tmp_path):
    """Two models in one batch, neither there: no arm of theirs may appear, for it would be the baseline."""
    heard = []
    models = [("system2", "sumollm-no-such-model:a"), ("system2", "sumollm-no-such-model:b")]
    out, book, missing = campaign.batch(cfg, [1, 2], ["tsp"], models, out=tmp_path / "b", end=300,
                                        told=lambda *news: heard.append(news))
    assert [(done, total) for done, total, _ in heard] == [(n, 10) for n in range(1, 11)]
    assert len(missing) == 4 and sum("skipped" in line for *_, line in heard) == 2
    assert [row[0] for row in read_xlsx(book)["Arms"][1:]] == ["never", "tsp always", "tsp rule"]


QUESTIONS = {"a": "?", "b": "?"}


@pytest.mark.parametrize("answers, answer", [
    ({"a": {"noul": 0.9}, "b": {"noul": 0.5}}, True),
    ({"a": {"noul": 0.9}, "b": {"noul": 0.49}}, False),
    ({"a": {"noul": 0.9}}, None),
    ({"a": {"noul": 0.9}, "b": {"noul": 1.2}}, None),
    ({"a": {"noul": True}, "b": {"noul": 0.9}}, None),
    (None, None),
])
def test_guard_system1(answers, answer):
    assert decide.guard_system1(QUESTIONS, answers)[0] is answer


@pytest.mark.parametrize("calls, reply, answer", [
    ([{"name": "decide_tsp", "arguments": {"activate": True, "reason": "full bus"}}], "", True),
    ([{"name": "decide_tsp", "arguments": {"activate": "false"}}], "", False),
    ([{"name": "decide_tsp", "arguments": {"activate": 1}}], "", None),
    ([{"name": "other", "arguments": {"activate": True}}], "", None),
    ([], " TRUE. ", True),
    ([], "I think true", None),
    ([], "", None),
])
def test_guard_system2(calls, reply, answer):
    assert decide.guard_system2("decide_tsp", calls, reply)[0] is answer


@pytest.fixture
def panel(cfg, tmp_path, monkeypatch):
    """The panel with the demo open, without sumo-gui; panel.until(condition) keeps it alive meanwhile."""
    tk = pytest.importorskip("tkinter")
    import gui
    gc.collect()  # the last panel, on this thread: Tk breaks when another thread clears it away
    for tries_left in (2, 1, 0):
        try:
            root = tk.Tk()
            break
        except tk.TclError as exc:
            if "display" in str(exc):
                pytest.skip("no display")
            if not tries_left:  # Windows now and then doesn't find Tk's own files for a moment
                raise
            gui.time.sleep(0.5)
    monkeypatch.setattr(run, "HERE", tmp_path)  # its runs/ folder
    monkeypatch.setattr(decide, "available_models", lambda system: [])
    monkeypatch.setattr(gui.Window, "search_ggufs", lambda self: None)
    window = gui.Window(root, str(cfg))
    window.gui = False

    def until(ready, seconds=40):
        deadline = gui.time.time() + seconds
        while not ready():
            assert gui.time.time() < deadline, window.message["text"]
            root.update()
            gui.time.sleep(0.005)
    window.until = until
    until(lambda: window.nodes)
    window.fast.set(True)
    window.end.set("500")
    yield window
    root.destroy()


def test_panel_by_hand_then_handed_over(panel):
    panel.until(lambda: "23 buses" in panel.found_label["text"])
    assert not panel.problem_label["text"]
    assert panel.nodes == ["C"] and not panel.for_ai.winfo_manager() and not panel.stop_button.winfo_manager()
    panel.pick_option("dbl-clear")
    assert panel.manual.on("C"), "Start on the defaults would be the baseline"
    panel.toggle_all()
    panel.switch_node("C")
    panel.go()
    panel.job.show_node("C")  # a click while SUMO is still loading
    panel.until(lambda: panel.last and panel.last.t > 100)
    panel.pick_who("rule")
    panel.until(lambda: panel.last.t > 250)
    panel.pick_who("never")
    panel.until(lambda: panel.saved)
    assert "of 500 s" in panel.clock["text"]
    assert "DBL-CLEAR, You then Rule then Never (baseline), seed 42\nTime lost per person:\nbus passengers " in panel.result["text"]
    folder = panel.saved.parent
    lines = [json.loads(line) for line in (folder / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines[0]["switches_at_start"] == {"everywhere": False, "nodes": {"C": True}}
    by = [r["decider"] for r in lines if r["type"] == "request" and r["status"]]
    assert list(dict.fromkeys(by)) == ["manual", "rule", "never"], "a hand-over did not happen"
    assert all(r["answer"] is (r["decider"] == "manual") for r in lines if r["type"] == "request"
               and r["decider"] in ("manual", "never"))
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    assert [c["decider"] for c in summary["decider_changed_during_run"]] == ["rule", "never"]
    assert "not one decider's results" in panel.message["text"]
    assert any("decider changed" in str(row[1]) for row in read_xlsx(panel.saved)["Summary"])


def test_panel_never_passes_a_dead_model_off_as_a_baseline(panel, tmp_path, monkeypatch):
    monkeypatch.setattr(decide, "LLAMACPP_URL", "http://127.0.0.1:9/v1")  # nothing listens there
    panel.model.set("Chat model: llamacpp")
    panel.pick_who("ai")
    panel.go()
    panel.until(lambda: panel.job is None)
    assert "doesn't answer" in panel.message["text"] and not list((tmp_path / "runs").iterdir())
    panel.pick_who("always")
    panel.go()
    panel.until(lambda: panel.last)
    panel.go()  # pause, so that the run outlasts the failing hand-over
    assert panel.message["text"].startswith("Paused")
    panel.who_buttons["ai"].invoke()  # shows the models, and loads none before one is chosen
    assert panel.for_ai.winfo_manager() and panel.pending is None
    panel.pick_model()
    assert panel.who.get() == "always", "the panel showed the AI before it decided"
    panel.until(lambda: panel.pending is None)
    assert "doesn't answer" in panel.message["text"] and panel.who.get() == "always"
    panel.stop()
    panel.until(lambda: panel.saved)
    assert "Cut short" in panel.message["text"]


def test_panel_takes_a_gguf_file(panel, tmp_path, monkeypatch):
    import gui
    monkeypatch.setattr(decide, "free_ollama", lambda: None)  # leave the real Ollama alone
    entry, path = "Chat model: some.gguf", str(tmp_path / "some.gguf")
    panel.until(lambda: panel.models["values"])
    assert panel.models["values"][-1] == gui.CHOOSE_GGUF
    for answer, chosen in (("", ""), (path, entry), ("", entry)):  # cancelled, chosen, cancelled later
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **_: answer)
        panel.model.set(gui.CHOOSE_GGUF)
        panel.pick_model()
        assert panel.model.get() == chosen
    decider = panel.decider("ai")
    assert (decider.provider, decider.model, panel.who.get()) == ("gguf", path, "ai")
    panel.go()  # the file doesn't exist: llama.cpp is missing or refuses it, and either is told
    panel.until(lambda: panel.job is None)
    assert "some.gguf doesn't answer" in panel.message["text"]


def test_panel_chooses_only_a_local_model_unasked(panel, monkeypatch):
    for names, chosen in ((["gemini-3.5-flash-lite", "x:120b-cloud", "llamacpp"], ""),
                          (["b:1b", "gemini-3.5-flash-lite", "llamacpp"], "Chat model: b:1b")):
        monkeypatch.setattr(decide, "available_models", lambda system: names if system == "system2" else [])
        panel.scan_models()
        panel.until(lambda: len(panel.models["values"]) == len(names) + 1 and names[0] in panel.models["values"][0])
        assert panel.model.get() == chosen


def test_panel_tells_of_an_empty_run_and_fits_a_low_window(panel):
    panel.end.set("0")
    panel.root.geometry("%dx%d" % panel.root.minsize())
    panel.go()
    panel.until(lambda: panel.job is None)
    assert "No bus raised a request" in panel.message["text"]
    panel.root.update()
    button, window = panel.show_button, panel.root
    assert button.winfo_rooty() + button.winfo_height() <= window.winfo_rooty() + window.winfo_height()


def test_panel_runs_a_batch_stops_it_and_goes_on(panel):
    panel.open_batch()
    batch = panel.batch
    batch.seeds.set("5-3")
    assert "Can't read" in batch.plan["text"] and batch.go_button["state"] == "disabled"
    batch.seeds.set("1-4")
    assert batch.plan["text"].startswith("12 runs: 4 seeds × 3") and batch.settings()["end"] == 500
    batch.go()
    assert panel.go_button["state"] == "disabled" and "batch" in panel.why["text"]
    panel.until(lambda: batch.done)
    batch.go()
    panel.until(lambda: not batch.running)
    assert batch.missing and batch.go_button["text"] == "▶ Continue" and panel.go_button["state"] == "normal"
    kept = {p: p.stat().st_mtime_ns for p in batch.out.glob("*/summary.json")}
    batch.go()
    panel.until(lambda: not batch.running, 120)
    assert batch.out.is_dir() and not batch.missing and batch.go_button["text"] == "▶ Start batch"
    assert kept and all(p.stat().st_mtime_ns == t for p, t in kept.items()), "a finished run was run again"
    assert len(read_xlsx(batch.book)["Runs"]) == 1 + 12


def test_panel_adds_a_control(panel, own_controls):
    panel.pick_option("dbl")
    form = panel.new_control()
    form.add()
    assert "name" in form.wrong["text"] and form.box.winfo_exists()
    form.name.set("Late buses")
    form.words.insert("end", "Favour late buses.")
    form.add()
    assert panel.option.get() == "late-buses" and not form.box.winfo_exists()
    assert "Works like DBL" in panel.option_help["text"]
    panel.go()
    panel.until(lambda: panel.saved)
    assert panel.result["text"].startswith("Late buses, You, seed 42") and "lane reserved" in {
        part for row in panel.rows.values() for part in row.did.split(", ")}


def test_a_refused_node_is_not_asking():
    import gui
    def request(key, tls, result):
        return SimpleNamespace(key=key, option="tsp", tls=tls, bus=key, t0=1, result=result, end=None, actions=[], sentences={},
                               decider=gui.Manual())
    ctl = SimpleNamespace(net=SimpleNamespace(signals=[]), records=[], active=[], asking=request("c", "C", None), now=1, live=(), is_bus={},
                          control=SimpleNamespace(lanes=dict), teleports=0,
                          answered=[request("a", "A", {"answer": False}), request("b", "B", {"answer": True})])
    assert gui.Run(None, None, None).look(ctl).nodes == {"B": "granted", "C": "asked"}


@pytest.mark.parametrize("module", ["decide", "controls", "network", "run", "campaign", "check"])
def test_each_module_starts_on_its_own(module):
    """The panel's search for .gguf files runs decide.py by itself."""
    subprocess.run([sys.executable, "-c", f"import {module}"], cwd=Path(run.__file__).parent, check=True)


def test_search_finds_only_chat_models(tmp_path, monkeypatch):
    monkeypatch.setattr(decide, "SMALLEST_MODEL", 30)
    chat, other = b"GGUF" + b"-" * 40 + b"tokenizer.chat_template", b"GGUF" + b"-" * 80
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "node_modules").mkdir()
    for name, content in (("a/b/chat.GGUF", chat), ("a/image.gguf", other), ("tiny.gguf", b"GGUF"), ("a/chat.txt", chat),
                          ("a/not.gguf", chat[4:]), ("node_modules/chat.gguf", chat)):
        (tmp_path / name).write_bytes(content)
    assert list(decide.find_ggufs([tmp_path])) == [str(tmp_path / "a" / "b" / "chat.GGUF")]


@pytest.mark.parametrize("lets_go", [True, False])
def test_a_gguf_waits_for_ollama_to_leave_the_card(lets_go, monkeypatch, capsys):
    import http.server
    held, asked = [{"name": "a:4b", "size_vram": 9}, {"name": "b:cloud", "size_vram": 0}], []

    class Ollama(http.server.BaseHTTPRequestHandler):
        def reply(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self.reply({"models": held})

        def do_POST(self):
            asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if lets_go:
                held.pop(0)
            self.reply({})

        def log_message(self, *_):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_HOST", f"127.0.0.1:{server.server_port}")
    try:
        decide.free_ollama(wait_s=1)
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [{"model": "a:4b", "keep_alive": 0}]  # once, and not the one that isn't on the card
    assert ("still holds a:4b" in capsys.readouterr().out) is not lets_go
    decide.free_ollama(wait_s=1)  # no Ollama running: nothing to do, nothing said
    assert not capsys.readouterr().out
