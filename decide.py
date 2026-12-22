"""Who answers a bus request TRUE or FALSE, the way ACMS's extensions ask (ACMS/src/traffic_simulator:
agent_transit_signal_priority.py, dynamic_lane.py, main_agents._ask_agent; ACMS/extensions/dynamic_bus_lane.py).

Both systems read the same context: the request's facts as sentences (road_words, built by run.py), never numbers.

    never     the baseline: every request FALSE, the signal plan and lanes untouched
    always    every request TRUE; run.py's deterministic layer still decides what, if anything, happens
    rule      no model: the facts System 1 is asked about, read off the same sentences; TRUE when all of them hold
    system1   an encoder answering typed yes/no questions ("nouls") in one pass, no text generated
              (POST /v1/systemone: Jev, hosted, model "jev" with JEV_API_KEY; or an Ollama decision model, as Laya).
              One noul per deciding fact; TRUE only when every P(yes) is at least 0.5. An encoder reads words, not
              numbers, and does not weigh factors in one yes/no: on Laya the full telemetry, or "should the bus get
              priority?", scored no better than chance, the facts in words with one noul each 60/60 (ACMS's note).
    system2   a chat model, zero-shot and role-based (an engineer supervising the junction), that answers by calling
              a boolean tool (decide_tsp / decide_dbl), so the decision is data, not words to parse. A model that
              cannot call tools may reply exactly TRUE or FALSE. Model strings:
                gemini-* / grok-* / gpt-*   the provider's OpenAI-compatible API (GEMINI_API_KEY, XAI_API_KEY or
                                            GROK_API_KEY, OPENAI_API_KEY)
                llamacpp[:alias]            a running llama.cpp server (LLAMACPP_URL, default http://127.0.0.1:8080/v1;
                                            tools need llama-server --jinja)
                <path>.gguf                 llama-server started on that file, on a free port
                anything else               an Ollama chat model

The guard (ACMS's): only a decision is one. System 1: a probability in [0, 1] for every question, else FALSE.
System 2: a call to the option's tool whose activate is a boolean (or the word true/false), or a reply that is
exactly TRUE or FALSE; anything else, a timeout or a provider error is FALSE (HELD_FALSE), never read into.
"""

import json
import os
import re
import socket
import string
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

TIMEOUT_LOCAL_S = 45.0  # Ollama / llama.cpp (traffic_simulator: OLLAMA_TIMEOUT_SECONDS)
TIMEOUT_CLOUD_S = 30.0  # Gemini / Grok / OpenAI / Jev
TEMPERATURE = 0.2
NUM_CTX = 8192  # a fixed local context: Ollama otherwise sizes it from the model maximum and spills onto the CPU
NUM_PREDICT = 1024  # caps a runaway generation; it then fails closed in seconds
MAX_REASON = 300
JEV_URL = "https://api.typesafe.ai/v1"  # TypeSafe's System One API, which serves Jev (ACMS assistant.JEV_URL)
JEV_MODEL = "jev-latest"
NO_MODELS_IN = {"windows", "$recycle.bin", "system volume information", "node_modules", "site-packages", ".git"}
SMALLEST_MODEL = 50 << 20  # bytes: smaller .gguf files hold a vocabulary only
REPARSE_POINT = 0x400  # Windows file attributes: a link to another folder, which could lead in circles
IN_THE_CLOUD = 0x400000 | 0x1000  # a OneDrive file that isn't on the disk: reading it would download it
LLAMACPP_URL = os.environ.get("LLAMACPP_URL", "http://127.0.0.1:8080/v1")
API_URLS = {"gemini": "https://generativelanguage.googleapis.com/v1beta/openai/", "grok": "https://api.x.ai/v1",
            "openai": None}
API_KEYS = {"gemini": ("GEMINI_API_KEY",), "grok": ("XAI_API_KEY", "GROK_API_KEY"), "openai": ("OPENAI_API_KEY",)}


def _tool(name, what, true, false):
    return {"name": name, "description": what, "parameters": {"type": "object", "properties": {
        "activate": {"type": "boolean", "description": f"true: {true}; false: {false}"},
        "reason": {"type": "string", "description": "A few words on why"}}, "required": ["activate"]}}


ROUTE_QUESTIONS = {"route_clear": "Is the road ahead on the bus's route clear?",
                   "route_free": "Is the bus's route ahead free of lane clearances?"}

# Per option: System 1's questions, System 2's tool and role. TSP and the clearance DBL are ACMS's own, word for word
# where the mechanism is the same (sumoLLM's TSP cap is a share of the green, ACMS's a fixed 15 s); the reservation
# DBL is the paper's mechanism, written the same way.
OPTIONS = {
    "tsp": {
        "questions": {"exit_clear": "Is the bus's exit lane clear?",
                      "more_on_bus": "Are more people on the bus than waiting on the cross streets?", **ROUTE_QUESTIONS},
        "tool": _tool("decide_tsp", "Your decision for this bus's priority request: allow transit signal priority "
                                    "for it, or keep the signal plan.", "allow TSP for this bus", "keep the plan"),
        "role": (
            "You are an experienced traffic signal engineer supervising transit signal priority (TSP) at a signalised "
            "junction in a city road network. Your goal is passenger throughput: to move as many people as possible "
            "through the network, people rather than vehicles. A bus has requested priority on one approach. You read "
            "the situation in sentences: the bus (the people on board, where it is, when it arrives and whether it "
            "arrives on red or green as the signals stand), the queues on its approach and on the cross streets and "
            "the people waiting there, whether its exit lane has room, the road ahead on its route (the next "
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
            "plan. If you can't call tools, reply with exactly one word: TRUE or FALSE."),
    },
    "dbl": {
        "questions": {"lane_clear": "Is the kerb lane ahead of the bus free of standing traffic?",
                      "queue_to_pass": "Is traffic queued in the other lanes ahead of the bus?",
                      "more_on_bus": "Are more people on the bus than would be held out of the kerb lane?",
                      **ROUTE_QUESTIONS},
        "tool": _tool("decide_dbl", "Your decision for this bus's approach: reserve the kerb lane for it as a bus "
                                    "lane, or leave the lanes as they are.", "reserve the lane", "leave the lanes"),
        "role": (
            "You are an experienced traffic engineer supervising a dynamic bus lane on one approach to a signalised "
            "junction in a city road network. Your goal is passenger throughput: to move as many people as possible "
            "through the network, people rather than vehicles. A bus is coming in on the approach. You read the "
            "situation in sentences: the bus (the people on board, where it is, when it arrives), the traffic ahead "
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
            "If you can't call tools, reply with exactly one word: TRUE or FALSE."),
    },
    "dbl-clear": {
        "questions": {"in_the_lane": "Is traffic in the bus's lane?",
                      "more_on_bus": "Are more people on the bus than would be held at red?", **ROUTE_QUESTIONS},
        "tool": _tool("decide_dbl", "Your decision for this bus's approach: clear the dynamic bus lane for it, or "
                                    "keep the signal plan.", "clear the lane", "keep the plan"),
        "role": (
            "You are an experienced traffic signal engineer supervising a dynamic bus lane (an intermittent bus lane) "
            "at a signalised junction in a city road network. Your goal is passenger throughput: to move as many "
            "people as possible through the network, people rather than vehicles. A bus is coming in on one "
            "approach. You read the situation in sentences: the bus (the people on board, where it is, when it "
            "arrives), the traffic ahead of it in the kerbside lane, the people a clearance would hold at red, and "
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
            "If you can't call tools, reply with exactly one word: TRUE or FALSE."),
    },
}


# The rule comparator: how each question above is answered yes in the sentences run.py writes (the sentence's key, and
# the words it then has). It knows only what the models are told, so model against rule isolates the model.
_ROUTE_RULE = {"route_clear": ("route_clear", " route is clear."), "route_free": ("route_free", " is free of lane")}
_MORE_RULE = {"more_on_bus": ("more_people_on", "More people are on the bus")}
RULES = {
    "tsp": {"exit_clear": ("exit_lane", "exit lane is clear"), **_MORE_RULE, **_ROUTE_RULE},
    "dbl": {"lane_clear": ("lane", " is free of standing traffic"),
            "queue_to_pass": ("others", "Traffic is queued in the other lanes"), **_MORE_RULE, **_ROUTE_RULE},
    "dbl-clear": {"in_the_lane": ("lane", "Traffic is "), **_MORE_RULE, **_ROUTE_RULE},
}


def text(sentences):
    """The sentences as System 2 reads them: one a line (road_words.text)."""
    return "\n".join(f"- {sentence}" for sentence in sentences.values())


def user_message(option, sentences):
    return f"The situation now:\n{text(sentences)}\n\nDecide: call {OPTIONS[option]['tool']['name']}."


# --- the guard ---------------------------------------------------------------------------------------------------------

def guard_system1(questions, answers):
    """(answer, p_yes per question, why): TRUE when every question's P(yes) is at least 0.5; a probability missing or
    out of [0, 1] for any question is no decision (None)."""
    each = {name: ((answers or {}).get(name) or {}).get("noul") for name in questions}
    for name, p_yes in each.items():
        if not isinstance(p_yes, (int, float)) or isinstance(p_yes, bool) or not 0 <= p_yes <= 1:
            return None, each, f"rejected: P(yes) for {name} was {p_yes!r}"
    return min(each.values()) >= 0.5, {k: round(float(v), 4) for k, v in each.items()}, "accepted"


def guard_system2(tool_name, calls, reply):
    """(answer, via, reason, why) from a chat reply: a call to tool_name with a boolean activate (or the word), else a
    reply that is exactly TRUE or FALSE; anything else is no decision (None)."""
    call = next((c for c in calls if c.get("name") == tool_name), None)
    if call is None:
        word = re.fullmatch(r"\W*(true|false)\W*", reply or "", re.IGNORECASE)
        if word is None:
            return None, "text", "", f"rejected: no {tool_name} call, and the reply isn't a bare TRUE or FALSE"
        return word.group(1).lower() == "true", "text", "", "accepted"
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    value = arguments.get("activate")
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        value = value.strip().lower() == "true"
    reason = str(arguments.get("reason") or "")[:MAX_REASON]
    if not isinstance(value, bool):
        return None, "tool", reason, f"rejected: activate was {arguments.get('activate')!r}"
    return value, "tool", reason, "accepted"


# --- providers ---------------------------------------------------------------------------------------------------------

def ollama_url(path):
    """URL on the local Ollama server (OLLAMA_HOST, default 127.0.0.1:11434), as ACMS's assistant.ollama_url."""
    host = os.environ.get("OLLAMA_HOST", "").strip() or "127.0.0.1:11434"
    parts = urlsplit(host if "://" in host else f"http://{host}")
    name = parts.hostname if parts.hostname not in (None, "", "0.0.0.0") else "127.0.0.1"
    return f"{parts.scheme}://{name}:{parts.port or 11434}{path}"


def _post(url, body, timeout, headers=None):
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                                       **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def ollama_models(capability=None):
    """Installed Ollama models; with capability ("decision": System 1's, as Laya), only those that list it. An
    Ollama that doesn't say counts as chat (ACMS's assistant.ollama_models)."""
    try:
        with urllib.request.urlopen(ollama_url("/api/tags"), timeout=5) as reply:
            models = json.loads(reply.read()).get("models", [])
    except Exception:
        return []
    caps = {m["name"]: m.get("capabilities") or ["completion"] for m in models}
    if capability:
        return [name for name, found in caps.items() if capability in found]
    return [name for name, found in caps.items() if "decision" not in found]


def provider_of(system, model):
    model = str(model or "")
    if system == "system1":
        return "jev" if model.split(":")[0] in ("jev", JEV_MODEL) else "ollama"
    for prefix, name in (("gemini-", "gemini"), ("grok-", "grok"), ("gpt-", "openai")):
        if model.startswith(prefix):
            return name
    if model.lower().endswith(".gguf"):
        return "gguf"
    return "llamacpp" if model.split(":")[0] == "llamacpp" else "ollama"


def available_models(system):
    """What the menu offers for a system, as ACMS's AI Mode scan finds them."""
    if system == "system1":
        return (["jev"] if os.environ.get("JEV_API_KEY") else []) + ollama_models("decision")
    names = ollama_models()
    if os.environ.get("GEMINI_API_KEY"):
        names.append("gemini-3.5-flash-lite")
    if os.environ.get("XAI_API_KEY") or os.environ.get("GROK_API_KEY"):
        names.append("grok-4")
    if os.environ.get("OPENAI_API_KEY"):
        names.append("gpt-5-mini")
    return names + ["llamacpp"]


def is_chat_gguf(path):
    """Whether llama.cpp can chat with a .gguf: only then does its header hold a chat template. An image model, a
    projector (mmproj) or a later part of a split model has none."""
    with open(path, "rb") as file:
        # ponytail: looks for the key's name in the first 64 MB; parse the header if a vocabulary ever outgrows that
        return file.read(4) == b"GGUF" and b"tokenizer.chat_template" in file.read(64 << 20)


def find_ggufs(roots=None):
    """Yield the chat models in .gguf files under roots: by default the home folder, then every fixed drive."""
    if roots is None:
        roots = [str(Path.home())]
        if os.name == "nt":
            import ctypes
            roots += [f"{c}:\\" for c in string.ascii_uppercase if ctypes.windll.kernel32.GetDriveTypeW(f"{c}:\\") == 3]
    folders, seen = [str(root) for root in reversed(roots)], set()
    while folders:
        folder = folders.pop()
        if os.path.normcase(folder) in seen:
            continue
        seen.add(os.path.normcase(folder))
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue  # not ours to read
        for entry in entries:
            try:
                attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() not in NO_MODELS_IN and not attributes & REPARSE_POINT:
                        folders.append(entry.path)
                elif entry.name.lower().endswith(".gguf") and not attributes & IN_THE_CLOUD \
                        and entry.stat().st_size > SMALLEST_MODEL and is_chat_gguf(entry.path):
                    yield entry.path
            except OSError:
                continue


class Decider:
    """decide(option, sentences) -> record. One call at a time (run.py asks from one worker thread)."""

    KINDS = ("never", "always", "rule", "system1", "system2")

    def __init__(self, kind, model=None):
        if kind not in self.KINDS:
            raise ValueError(f"unknown decider {kind!r}")
        if kind in ("system1", "system2") and not model:
            raise ValueError(f"the {kind} decider needs --model")
        self.kind = kind
        self.model = model if kind in ("system1", "system2") else None
        self.provider = provider_of(kind, model) if self.model else None
        self._client = None
        self._server = None  # a llama-server this decider started

    @property
    def asks_a_model(self):
        return self.model is not None

    def settings(self):
        """Everything needed to reproduce the decider (written to the run's header)."""
        if not self.asks_a_model:
            return {"decider": self.kind, **({"rules": RULES} if self.kind == "rule" else {})}
        local = self.provider in ("ollama", "llamacpp", "gguf")
        settings = {"decider": self.kind, "model": self.model, "provider": self.provider,
                    "timeout_s": TIMEOUT_LOCAL_S if local else TIMEOUT_CLOUD_S, "options": OPTIONS}
        if self.kind == "system2":
            settings["temperature"] = TEMPERATURE
            if local:
                settings.update(num_ctx=NUM_CTX, num_predict=NUM_PREDICT)
        if self.provider == "llamacpp":
            settings["url"] = LLAMACPP_URL
        if self.provider == "ollama":
            try:
                shown = _post(ollama_url("/api/show"), {"model": self.model}, 10)
                details = shown.get("details") or {}
                settings.update(quantization=details.get("quantization_level"),
                                parameter_size=details.get("parameter_size"),
                                capabilities=shown.get("capabilities"))
                with urllib.request.urlopen(ollama_url("/api/tags"), timeout=5) as reply:
                    settings["ollama_digest"] = next((m.get("digest") for m in json.loads(reply.read())["models"]
                                                      if m["name"] == self.model), None)
            except Exception:
                pass
        return settings

    def warm_up(self, option):
        """One discarded decision before the simulation starts, so loading the model (or starting llama-server) and
        reading the option's role are not charged to the first decision's latency. decide() holds errors as FALSE: the record
        returned tells whether the model answered (None: no model to load)."""
        return self.decide(option, {"note": "This is a warm-up."}) if self.asks_a_model else None

    def decide(self, option, sentences, junction=None):
        """junction: where the request is; no decider here looks at it (gui.py's manual one does)."""
        started = time.perf_counter()
        record = {"answer": False, "status": "HELD_FALSE", "reason": "", "raw": "", "latency_s": 0.0,
                  "input_tokens": None, "output_tokens": None, "error": None, "guard": None}
        if self.kind == "never":
            record["status"] = "NEVER"
            return record
        if self.kind == "always":
            record.update(answer=True, status="ALWAYS")
            return record
        if self.kind == "rule":
            missing = [name for name, (key, words) in RULES[option].items() if words not in sentences[key]]
            record.update(answer=not missing, status="RULE", reason="not: " + ", ".join(missing) if missing else "")
            return record
        spec = OPTIONS[option]
        try:
            if self.kind == "system1":
                questions = {name: {"type": "noul", "instructions": q} for name, q in spec["questions"].items()}
                reply = self._system_one(sentences, questions)
                usage = reply.get("usage") or {}
                answer, p_yes, why = guard_system1(spec["questions"], reply.get("answers"))
                record.update(p_yes=p_yes, raw=json.dumps(reply.get("answers"))[:2000],
                              input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
                if answer is not None:
                    record["reason"] = ", ".join(f"{k} {v:.2f}" for k, v in p_yes.items())
            else:
                messages = [{"role": "system", "content": spec["role"]},
                            {"role": "user", "content": user_message(option, sentences)}]
                calls, reply, tokens_in, tokens_out = self._chat(messages, spec["tool"])
                answer, via, reason, why = guard_system2(spec["tool"]["name"], calls, reply)
                record.update(via=via, raw=(reply or json.dumps(calls))[:2000],
                              input_tokens=tokens_in, output_tokens=tokens_out, reason=reason)
            record["guard"] = why
            if answer is not None:
                record.update(answer=answer, status="OK")
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        record["latency_s"] = round(time.perf_counter() - started, 3)
        return record

    # System 1 -------------------------------------------------------------------------------------------------------
    def _system_one(self, state, questions):
        if self.provider == "jev":
            key = os.environ.get("JEV_API_KEY", "")
            model = JEV_MODEL if self.model == "jev" else self.model
            reply = _post(f"{JEV_URL}/systemone", {"model": model, "state": state, "questions": questions},
                          TIMEOUT_CLOUD_S, {"Authorization": f"Bearer {key}"})
        else:
            reply = _post(ollama_url("/v1/systemone"), {"model": self.model, "state": state, "questions": questions},
                          TIMEOUT_LOCAL_S)
        if not isinstance(reply.get("answers"), dict):
            raise RuntimeError(f"no answers in the System 1 reply: {str(reply)[:200]}")
        return reply

    # System 2 -------------------------------------------------------------------------------------------------------
    def _chat(self, messages, tool):
        """(tool calls [{"name", "arguments": dict}], reply text, input tokens, output tokens). A model that can't call
        tools is asked again without them (it may then answer TRUE or FALSE in words)."""
        if self.provider == "ollama":
            return self._chat_ollama(messages, tool)
        return self._chat_openai(messages, tool)

    def _chat_ollama(self, messages, tool):
        import ollama
        if self._client is None:
            self._client = ollama.Client(timeout=TIMEOUT_LOCAL_S)
        request = {"model": self.model, "messages": messages, "think": False,
                   "options": {"temperature": TEMPERATURE, "num_ctx": NUM_CTX, "num_predict": NUM_PREDICT}}
        if tool:
            request["tools"] = [{"type": "function", "function": tool}]
        while True:
            try:
                response = self._client.chat(**request)
                break
            except Exception as exc:
                said = str(exc).lower()
                if "think" in said and "think" in request:
                    request.pop("think")  # a model without a thinking switch
                elif "tools" in said and "tools" in request:
                    request.pop("tools")  # a model that can't call tools: TRUE or FALSE in words
                else:
                    raise
        message = response["message"]
        calls = [{"name": c["function"]["name"], "arguments": c["function"].get("arguments") or {}}
                 for c in (message.get("tool_calls") or [])]
        return calls, (message.get("content") or "").strip(), response.get("prompt_eval_count"), \
            response.get("eval_count")

    def _chat_openai(self, messages, tool):
        import openai
        local = self.provider in ("llamacpp", "gguf")
        if self._client is None:
            if local:
                url = self._start_llama_server() if self.provider == "gguf" else LLAMACPP_URL
                self._client = openai.OpenAI(api_key="none", base_url=url, timeout=TIMEOUT_LOCAL_S, max_retries=0)
            else:
                key = next((os.environ[name] for name in API_KEYS[self.provider] if os.environ.get(name)), None)
                self._client = openai.OpenAI(api_key=key, base_url=API_URLS[self.provider], timeout=TIMEOUT_CLOUD_S,
                                             max_retries=0)
        model = self.model
        if self.provider == "llamacpp":
            model = self.model.split(":", 1)[1] if ":" in self.model else "local"
        request = {"model": model, "messages": messages, "temperature": TEMPERATURE}
        if local:
            request["max_tokens"] = NUM_PREDICT
            # straight to the answer, as Ollama's think=False: a thinking model would spend its tokens before it
            request["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        if tool:
            request["tools"] = [{"type": "function", "function": tool}]
        try:
            response = self._client.chat.completions.create(**request)
        except openai.BadRequestError as exc:
            if "tools" not in request or "tool" not in str(exc).lower():
                raise
            request.pop("tools")  # a model or server that can't call tools: TRUE or FALSE in words
            response = self._client.chat.completions.create(**request)
        message = response.choices[0].message if response.choices else None
        calls = []
        for call in (getattr(message, "tool_calls", None) or []):
            try:
                arguments = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
            calls.append({"name": call.function.name, "arguments": arguments})
        usage = getattr(response, "usage", None)
        return calls, ((message.content if message else "") or "").strip(), \
            getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None)

    def _start_llama_server(self):
        """Start llama-server on the .gguf (--jinja: tool calls), wait for /health, return its API URL."""
        with socket.socket() as probe:  # a free port: on a shared one, another .gguf's server could answer for this one
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            self._server = subprocess.Popen(
                ["llama-server", "-m", self.model, "--port", str(port), "-c", str(NUM_CTX), "-ngl", "99", "--jinja"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            raise RuntimeError("llama.cpp's llama-server isn't installed (winget install ggml.llamacpp)") from None
        deadline = time.time() + 180
        while time.time() < deadline:
            if self._server.poll() is not None:
                raise RuntimeError(f"llama-server exited with code {self._server.returncode}")
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as reply:
                    if reply.status == 200:
                        return base + "/v1"
            except Exception:
                time.sleep(1)
        raise TimeoutError("llama-server did not become healthy within 180 s")

    def close(self):
        if self._server is not None and self._server.poll() is None:
            self._server.terminate()


if __name__ == "__main__":  # the panel's search, in a process of its own
    for found in find_ggufs():
        print(found, flush=True)
