# sumoLLM

An AI model, a simple rule or you decide, bus by bus, whether a bus gets priority at the traffic lights of any
[Eclipse SUMO](https://eclipse.dev/sumo/) scenario. A control panel runs beside the real sumo-gui.

## Start

1. Download this folder (**Code > Download ZIP**, then extract it) or clone it.
2. Double-click **`sumoLLM.bat`** (Windows 10 or 11).
3. In the panel, open a `.sumocfg`, such as `demo/demo.sumocfg`, choose who decides and press **Start**.

The first start needs the internet and takes a few minutes. It installs what is missing: Python 3.12, the Python packages
and SUMO 1.24.0 (about 160 MB). A SUMO that is already installed, with `SUMO_HOME` set, is used instead.

You, the rule, always and never need nothing more. The AI needs a model.

## AI models

| Kind | What to do |
|---|---|
| [Ollama](https://ollama.com) | Install it and pull a chat model, such as `ollama pull gemma4:e4b`. The panel lists what is installed. |
| `.gguf` files | `winget install ggml.llamacpp`. The panel looks for chat models on this computer's drives and lists them; **Choose .gguf file…** takes any other. |
| A llama.cpp server | Start it with `--jinja`, then choose `llamacpp`. Address: `LLAMACPP_URL`, by default `http://127.0.0.1:8080/v1`. |
| Cloud | Set `GEMINI_API_KEY`, `XAI_API_KEY`, `OPENAI_API_KEY` or `JEV_API_KEY` as an environment variable before starting. The facts about each bus are then sent to that service. |

A model should support tool calls and fit in the graphics card's memory; one that doesn't fit answers slowly.

## What it does

| Option | For the bus |
|---|---|
| TSP | A longer or an earlier green |
| DBL | The kerb lane reserved while the bus passes; signals untouched |
| DBL-CLEAR | The kerb lane gets its own green to clear the queue ahead of the bus |

Each bus that comes near a signal raises one request. The decider reads the facts in plain sentences and answers TRUE or
FALSE. TRUE only permits: fixed limits (minimum greens, a cap on extensions, no closing of an occupied lane) always
hold, and a failed or late answer changes nothing.

## Any region

A scenario of any city works, driving on the left or the right. When one is opened, the panel tells what it found: its
buses, the signals they pass, the approaches with a kerb lane for them, and what is missing. `sumoLLM.bat check x.sumocfg`
tells the same. A scenario needs:

- signals for road traffic. Level crossings and rail signals are left alone;
- vehicles whose type has `vClass="bus"` (or `coach`): only these ask for priority;
- for DBL and DBL-CLEAR, a second lane for road traffic and 50 m of road before the signal. Footpaths and cycle lanes
  beside the kerb are not counted as lanes.

A chat model is asked about one bus at a time. In a large city many buses ask at once, and a slow model's answers come late.

## What the decider reads

When a run starts, `network.py` indexes the network: every signal, the lanes it serves, their length, speed and green time,
and the road back to the signal before it. The index is saved in the run's folder as `network.json`.

For each bus, live traffic is set against that index and told in words, never numbers, so that no model has to judge what
a number means. `words.py` holds the bands, which you can tune:

> Its own road (from signal 210 to this one) has a queue over about half of it, and is at saturation: its queue needs a
> whole green.

Saturation compares the queue standing now with what one green lets through, at one vehicle every 2 s in each lane. The
numbers behind each sentence are kept in `decisions.jsonl`.

## Add a control

- **Your own instructions for the AI:** choose the control to start from, press **+ New AI control…**, and give it a name and
  instructions in plain words. It becomes a button beside the others, saved as `controls/my_<name>.py`. Delete that file and
  restart the panel to remove it.
- **A new way to act on the traffic:** add a file to `controls/` with a class based on `Control`, as `controls/tsp.py` does. It
  says when a bus asks, what the decider is told and what TRUE does. The panel, the command line and campaigns then offer it.
  A file that can't be read is left out, and the panel says why.

SUMO runs in real time, because the model thinks in real time. **Full speed** is for tests and batches; an answer's
latency is still counted.

Every run saves its decisions, trips and an Excel file in `runs/`.

## Command line

```
sumoLLM.bat --cfg demo\demo.sumocfg --option tsp --decider rule --seed 42 --headless --fast
sumoLLM.bat --cfg demo\demo.sumocfg --option tsp --decider system2 --model gemma4:e4b --seed 42 --gui
sumoLLM.bat check demo\demo.sumocfg
sumoLLM.bat campaign --cfg demo\demo.sumocfg --model gemma4:e4b --seeds 42-51
```

## Batch runs

**Batch run…** in the panel runs many seeds unattended: choose the controls, any number of models and the seeds
(`42-46, 50`). Every seed runs once without priority, and per control with always yes, the rule and each model. Runs go at
full speed without sumo-gui; answers still take effect after their latency. The Excel file compares them seed by seed.

**Stop** keeps the finished runs and compares them; **Continue** does the rest. A model that answers nothing is left out
rather than counted as FALSE. `campaign` is the same from the command line: `--model` takes several names, `--end` cuts
every run at a time, and `--out` with an existing folder goes on with a batch, also after the panel was closed. `--help`
after either form lists the rest.

SUMO writes a scenario's own outputs beside its `.sumocfg`; work on a copy if that matters.

## Tests

```
venv\Scripts\python -m pip install pytest
venv\Scripts\python -m pytest test_sumollm.py -q
```

## License

MIT, see [LICENSE](LICENSE). SUMO is a separate program under its own license (EPL-2.0).
