# lane

**A small agent harness that its agents can change while it runs.**

![Four agents review four modules; one is opened, another wants to add a package, and a guard asks first](docs/films/agents.gif)

<sub>All films here show lane itself with a made-up model that follows a script: they are to show how it is used, not how well a model does.</sub>

> **Very experimental.** This is 0.2: it will change, and you will find faults. Agents run with your permissions unless you turn on the [sandbox](docs/safety.md).
> It is used on Linux; the Mac is less tested.

An agent in lane has one tool: a cell in its own Python session. Files, the shell, other agents, timers and your screen are functions there. It can
combine them, keep what it has loaded, and rewrite them when they do not fit.

- **Live.** Tools, hooks, prompts, compaction and the interface are ordinary Python. A change counts at once, keeps the data, and stays in that session.
- **Your project's Python.** Sessions run on its `.venv`, so your packages are there. Nothing in the project changes.
- **Agents start agents.** They work side by side and report back. You can open, steer and stop each of them.
- **It stays.** Close the terminal or lose the connection, and `lane` brings you back to the work that went on.
- **More than text.** Tables and curves that follow a file; charts, formulas and diagrams as pictures in kitty and Ghostty.
- **Any model with an API.** About 1300 of 35 providers, and your own vLLM, Ollama or LM Studio server.
- **A fixed core.** A small supervisor keeps what an agent must not break: the stop button, your keys, the spending cap, the log.

## Install

lane runs on Linux and macOS, and needs [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/fdschmidt93/lane
cd your/project
lane                # then /login and /model
```

New here? `lane tour` explains the interface in a made-up project, in three minutes and without a key. `/skill guide` then shows how to work with an agent in your own.

## See it

**An agent changes the interface while you look at it.** `/skill ui` and what you want to see: it writes the panel, and it is there. Nothing is restarted.

![A panel with the GPUs of the node appears, and turns into bars](docs/films/live.gif)

**Watch your runs.** Curves and tables follow their files. `↓` and `Enter` open one in the place of the conversation. Point at a curve for its values. There is [more to charts](#charts).

![The list below the message box opens; the curves of three runs stand in the place of the conversation and grow while they train](docs/films/pane.gif)

**All projects in one window.** `lanes` shows what runs on this computer and who waits for you.

![A list of three projects; one is opened, its question answered](docs/films/lanes.gif)

## Charts

lane draws curves, points and tables itself, in every terminal. If you want more, it works with [tgk](https://github.com/terminal-graphics/tgk), a browser for the terminal by others:
then charts are pictures that you can point at, zoom, and have changed, and the agent sees what you see.

**tgk is optional.** In lane it needs kitty or Ghostty, also with herdr in them ([why](docs/pane.md#pictures)). At the first chart lane asks whether to download it, 87 MB, once. If you say no, curves stay as they are, drawn with
characters, and of other charts you read the numbers. `/tgk` asks again.

![Three loss curves; one has a spike. It is zoomed to, smoothed on a log axis, and the agent says what happened there](docs/films/charts.gif)

With tgk:

- **It stays where it is.** A change comes into the same chart, and keeps your zoom. A file that grows goes on in it.
- **"What happened here?"** The agent can read which steps you have zoomed to, what you point at, and look at the picture.
- **Any kind.** What [ECharts](https://echarts.apache.org) can draw, as a dict that the agent can change; also web pages, HTML and SVG.
- **Formulas and diagrams** in an answer are pictures, too. `s` shows them as they were written.

The agent writes lines like these. You can type them yourself, after a `>`:

```python
from visuals import line, heatmap
loss = line("runs.jsonl", y="loss", by="run", smooth=0.8)               # a curve for each run, and pale behind it what was logged
loss["yAxis"]["type"] = "log"
show(loss, "loss")                                                      # listed below the message box; the same name again changes it
show(heatmap("sweep.csv", x="lr", y="batch", value="ndcg"), "sweep")
```

More in [docs/pane.md](docs/pane.md), and [more films](docs/films/README.md): a sweep, two charts with one zoom, runs that train, a page to point at.

## Agents are values

An agent is an object in Python, so loops, functions and dicts are all it takes to build a team. Ask for one: "a scout reads first, then one agent for each file, and a lead
for each area tries what they find". The agent writes a cell like this, which starts eleven:

```python
plan = {"storage": ["db", "cache"], "network": ["client", "server", "retry"], "search": ["index", "rank"]}
scout = agent("Read src/ and learn how it fits together", name="scout")
scout.wait()
for area, files in plan.items():
    team = [agent(f"Look for bugs in src/{f}.py", name=f, fork=scout) for f in files]    # each begins with all that the scout knows
    agent("Try what they find, and keep what you can reproduce", name=area, agents=team)   # they report to it, and it reports here
```

![Eleven agents in a tree: a scout, three leads and their teams; what stands at the end is a table of four bugs](docs/films/team.gif)

- **Nobody waits in line.** The agent that started them stays free, and is woken when its leads have reported.
- **Results are data.** `agent("…", returns=list[Bug]).wait()` gives a list, not a text to read.
- **You see all of it.** Open any of them, write to it, answer its question or stop it, while the others go on.
- **Reading is paid once.** The copies begin with the scout's own conversation, which most providers then charge as cached.
- **The finished sleep.** They free their memory, and still know everything when you write to them.

More in [docs/agents.md](docs/agents.md); `/skill delegate` has the recipes: who builds, who checks, and who decides.

## What an agent does in a cell

```python
edit("src/a.py", "retries = 3", "retries = 5")            # an edit
[f for f in bash("git ls-files").lines if "test" in f]    # the output of a command is a str
bg(bash, "npm run dev", name="dev").on_line("ERROR", wake)      # a job that wakes it when something goes wrong
loop.timer(600, lambda: wake("Is the deploy through?"))   # and a look at the clock
```

## Make it yours

This is the guard that asks in the first film. Save it as `.lane/plugins/guard.py`, or ask the agent for one. It counts as soon as it is saved:

```python
from lane.api import Block, ask, hook

ASK = "git push", "uv add", "uv publish"


@hook("shell")
def guard(script: str) -> None:
    """Some commands need your yes, whoever runs them."""
    if any(x in script for x in ASK) and ask(f"Run {script.strip()}?", ["yes", "no"]) != "yes":
        raise Block("the user said no")
```

Commands, skills, keys, panels and colours are made the same way: [docs/extending.md](docs/extending.md).

## Without the interface

```sh
lane run "which tests are slow, and why?"          # prints the answer and ends
git diff | lane run "review this" > review.md
```

```python
import lane
print(lane.run("How many tests are skipped?", returns=int).data)
```

## Documentation

| | |
|---|---|
| [Using lane](docs/using.md) | keys, history, several projects, your terminal |
| [Agents](docs/agents.md) | many at once, and how to steer them |
| [Tables, charts and the pane](docs/pane.md) | what you and your agents show |
| [Models](docs/models.md) | keys, own servers, a spending cap |
| [Extending](docs/extending.md) | plugins, skills, instructions, packages |
| [Safety](docs/safety.md) | sandbox, and what a project may bring |
| [Building lane into something](docs/embedding.md) | scripts, Python, web pages, GitHub |
| [MCP](docs/mcp.md) · [Settings](docs/settings.md) · [Coming from pi](docs/from-pi.md) · [Benchmarks](docs/bench.md) | |
| [How it is put together](docs/internals.md) · [Working on lane](AGENTS.md) | |

Agents run with your permissions, unless you start lane with `--sandbox on`. See [Safety](docs/safety.md).

## Licence

MIT, see [LICENSE](LICENSE). Parts follow [pi](https://github.com/earendil-works/pi), see [NOTICE](NOTICE).
