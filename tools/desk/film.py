#!/usr/bin/env python3
"""The films of docs/films, played anew in a real kitty on a desk that nobody sees, with a made-up model: film.py [NAME…] writes docs/films/NAME.gif.
Without a name all of them. Needs what desk.py needs, and ffmpeg. FILM_TGK=FOLDER: the tgk that lane has downloaded, for charts as pictures."""

import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault("DESK", "9")
import desk

from lane.fake import Fake, plain, who

WIDTH = 1600
CAPTION = "fontsize=26:fontcolor=0xebdbb2:x=(w-text_w)/2:y=h-38"
TGK = Path(os.environ.get("FILM_TGK", "~/.config/lane/tgk/0.2.0")).expanduser()

PICTURE = "\U0010eeee"  # what kitty has in the cells of one

Script = dict[str, list[Any]]  # {agent, or folder/agent: its steps}


class Take:
    """What happens in front of the camera, and the captions below it."""

    def __init__(self) -> None:
        self.captions, self.start = list[tuple[float, str]](), time.time()
        self.height, self.font = 760, 17
        self.mouse = False  # whether it is in the picture
        self.at = WIDTH - 1, self.height - 1

    def chart(self) -> None:
        """One that stands in the conversation is seen as a whole, and with the mouse."""
        self.height, self.font, self.mouse = 900, 15, True

    def say(self, caption: str) -> None:
        self.captions.append((time.time() - self.start, caption))

    def type(self, text: str, caption: str = "") -> None:
        self.say(caption)
        for at in range(0, len(text), 3):
            desk.kitty("film", "send-text", "--", text[at : at + 3])
        time.sleep(0.5)

    def press(self, keys: str, caption: str = "", then: float = 1.5) -> None:
        if caption:
            self.say(caption)
            time.sleep(0.4)
        desk.key("film", *keys.split())
        time.sleep(then)

    def ask(self, text: str, until: str, then: float = 1.0, seconds: float = 30) -> None:
        self.type(text)
        self.press("enter", "", 0.5)
        self.wait(until, then, seconds)

    def way(self, x: int, y: int) -> list[str]:
        """Of the mouse to there, as a hand moves it."""
        (a, b), self.at = self.at, (x, y)
        return [f"to,{a + (x - a) * i // 12},{b + (y - b) * i // 12}" for i in range(1, 13)]

    def point(self, x: int, y: int, caption: str = "", then: float = 1.0) -> None:
        if caption:
            self.say(caption)
        desk.mouse(*self.way(x, y))
        time.sleep(then)

    def drag(self, x: int, y: int, caption: str = "", then: float = 1.0) -> None:
        if caption:
            self.say(caption)
        desk.mouse("down,1", *self.way(x, y), "up,1")
        time.sleep(then)

    def leave(self) -> None:
        """The mouse goes out of the picture."""
        self.say("")
        self.point(WIDTH - 1, self.height - 1, then=0.3)

    def click(self, caption: str = "", then: float = 1.0) -> None:
        if caption:
            self.say(caption)
        desk.mouse("down,1", "up,1")
        time.sleep(then)

    def wheel(self, caption: str = "", times: int = 4, then: float = 1.0) -> None:
        if caption:
            self.say(caption)
        for _ in range(times):
            desk.mouse("down,4", "up,4")
        time.sleep(then)

    def drawn(self, then: float = 1.0) -> None:
        """Until there is a picture."""
        self.wait(PICTURE, then)

    def wait(self, words: str, then: float = 1.0, seconds: float = 30) -> None:
        desk.wait("film", words, seconds)
        time.sleep(then)

    def run(self, command: str, until: str = "idle") -> None:
        """In the shell, before the film begins."""
        desk.kitty("film", "send-text", f"clear; {command}\\r")
        self.wait(until, 1, 40)


# gives the script of the model, then prepares what is not filmed, and plays when it is asked to go on
Film = Callable[[Take], Iterator[Script | None]]
FILMS: dict[str, Film] = {}


def film(play: Film) -> Film:
    FILMS[play.__name__] = play
    return play


def code(text: str) -> str:
    return textwrap.dedent(text).strip() + "\n"


def project(name: str, files: dict[str, str]) -> None:
    for file, text in files.items():
        (at := desk.WORK / name / file).parent.mkdir(parents=True, exist_ok=True)
        at.write_text(code(text))
    subprocess.run(["git", "init", "-q", desk.WORK / name], check=True)


def program(name: str, text: str) -> None:
    """One that is in the PATH of the window."""
    (at := desk.DESK / "bin" / name).parent.mkdir(parents=True, exist_ok=True)
    at.write_text(code(text)), at.chmod(0o755)


def package() -> None:
    """uv as it is, but without a network: it adds and publishes nothing."""
    program(
        "uv",
        """
        #!/bin/sh
        case $1 in
            add) echo "+ tenacity==9.1.2" ;;
            publish) echo "Published 2.1" ;;
            *) PATH=$(echo "$PATH" | sed "s,/opt/bin:,,g") exec uv "$@" ;;
        esac
        """,
    )


@film
def agents(take: Take) -> Iterator[Script | None]:
    """Four agents side by side: open one, answer another."""
    modules = {
        "parser": ("text.split(NL)[:-1]", "text.splitlines()", "drops the last line of a file"),
        "loader": ("random.Random(0)", "random.Random(epoch)", "shuffles every epoch the same way"),
        "cache": ("hash(key)", "digest(key)", "has other keys after each start"),
        "client": ("retries = 0", "retries = 3", "gives up at the first error"),
    }
    project("search", {f"src/{m}.py": f"value = {old!r}" for m, (old, *_) in modules.items()})

    def review(name: str, pause: float) -> list[Any]:
        old, new, wrong = modules[name]
        return [
            {
                "think": f"First the file, then who calls {name}.",
                "say": f"I read `{name}.py` and its callers.",
                "ipython": f"%%bash\ncat src/{name}.py; grep -rn {name} . | head -3; sleep {pause}",
            },
            {"say": f"It {wrong}.", "ipython": f"edit('src/{name}.py', {old!r}, {new!r})"},
            {"ipython": f"%%bash\nfor i in 1 2 3 4; do echo test_{name}_$i ok; sleep {pause / 4}; done"},
            f"`{name}.py` {wrong}. Fixed in one line, and the four tests pass.",
        ]

    package()
    first, *then = review("client", 1)
    yield {
        "main": [
            {
                "think": "Four modules that do not depend on each other.",
                "say": "One agent for each module, side by side.",
                "ipython": "for name in ['parser', 'loader', 'cache', 'client']:\n    agent(f'Review src/{name}.py and fix what you find', name=name)",
            },
            "They are at work. I go on when all have reported.",
            "All four are done, and the tests pass:\n\n| module | what was wrong |\n|---|---|\n"
            + "".join(f"| `{m}` | {wrong} |\n" for m, (*_, wrong) in modules.items())
            + "\nShall I commit them one by one?",
        ],
        "parser": review("parser", 7),
        "loader": review("loader", 4),
        "cache": review("cache", 5),
        "client": [
            first,
            {"say": "It needs a library that tries again.", "ipython": "%%bash\nuv add tenacity"},
            *then,
        ],
    }
    take.run("lane")
    yield None
    take.ask(
        "Review the four modules in src with one agent each, and have them fix what they find.",
        "uv add tenacity?",
        2,
    )
    take.press("down", "↓  the agents", 1.5)
    take.press("down enter", "Enter  open one", 4)
    take.press("left", "←  back", 1.5)
    take.press("down", "↓  the agents", 1)
    take.press("tab", "Tab  to the one that asks", 1.5)
    take.press("1", "1  answer it", 2.5)
    take.press("escape", "", 0.5)
    take.say("")
    take.wait("one by one?", 4, 60)


@film
def team(take: Take) -> Iterator[Script | None]:
    """The tree of agents that the README builds: this plays its very code."""
    take.height = 900
    its = next(
        x
        for x in re.findall(r"^```python\n(.*?)^```", (desk.ROOT / "README.md").read_text(), re.M | re.S)
        if "scout" in x
    )
    plan = {"storage": ["db", "cache"], "network": ["client", "server", "retry"], "search": ["index", "rank"]}
    found = {
        "db": "a failed write leaves half a file",
        "client": "a timeout is taken for an empty answer",
        "retry": "waits forever if the server says 0 seconds",
        "rank": "two equal scores change places on each run",
    }
    project("shop", {f"src/{f}.py": f"# {f}\n" + "x = 1\n" * 40 for files in plan.values() for f in files})
    script: dict[str, list[Any]] = {
        "main": [
            {
                "think": "Seven files in three areas. One reads first, and the others begin with what it knows.",
                "ipython": its,
            },
            "Ten agents are at work in three teams. I am free until they have reported.",
            "## Four bugs, each one reproduced\n\n| file | what happens |\n|---|---|\n"
            + "".join(f"| `{f}.py` | {what} |\n" for f, what in found.items())
            + "\nThree more were reported, but did not happen when the leads tried them. Shall I fix the four?",
        ],
        "scout": [
            {"think": "Who calls whom?", "ipython": "%%bash\nwc -l src/*.py; sleep 1"},
            "Requests go through `client`, `cache` and `db`; `rank` orders what `index` finds.",
        ],
    }
    for n, (area, files) in enumerate(plan.items()):
        real = [f for f in files if f in found]
        script[area] = [
            f"I wait for {' and '.join(files)}.",
            {
                "say": "I try what they found.",
                "ipython": f"%%bash\nfor f in {' '.join(files)}; do echo $f: tried; sleep 1.5; done",
            },
            f"{len(real)} of {len(files)} stand: " + "; ".join(f"`{f}.py`: {found[f]}" for f in real) + ".",
        ]
        for m, f in enumerate(files):
            script[f] = [
                {
                    "think": f"The scout has seen who calls {f}. Now its edge cases.",
                    "ipython": f"%%bash\nsed -n 1,40p src/{f}.py; sleep {5 + 2 * n + m}",
                },
                {"ipython": f"%%bash\npython3 -c 'print(\"{f}: edge cases\")'; sleep {2 + m}"},
                f"`{f}.py`: {found.get(f, 'an empty list may fail')}.",
            ]
    yield script
    take.run("lane")
    yield None
    take.ask(
        "Find the bugs in src with a team: a scout reads first, then one agent for each file, and a lead for each area tries what they find.",
        "free until they have reported",
        2.5,
    )
    take.press("down", "↓  the whole tree", 3)
    take.press("down down down", "", 0.7)
    take.press("enter", "Enter  open any of them", 3.5)
    take.press("left", "←  up to its lead", 4)
    take.press("left", "←  and back", 1.5)
    take.say("")
    take.wait("Shall I fix the four?", 5, 90)


@film
def live(take: Take) -> Iterator[Script | None]:
    """An agent changes the interface while you look at it."""
    project("train", {"train.py": "print('training')"})
    program(
        "nvidia-smi",
        """
        #!/usr/bin/env python3
        import math, time
        for n, (high, slow, memory) in enumerate([(92, 3, 71), (78, 5, 64), (4, 9, 1), (85, 2, 69)]):
            print(f"{n}, {min(100, max(0, high + 8 * math.sin(time.time() / slow * 2 + n))):.0f}, {memory}")
        """,
    )
    row = code("""
        def row(n, load, memory):
            return Text(f"GPU {n}  {load:3}%  {memory:2} GB")
    """)
    bars = code("""
        def row(n, load, memory):
            colour = "red" if load < 20 else "green"
            return Text(f"GPU {n} ").append("█" * (1 + load // 8), colour).append("░" * (12 - load // 8), "dim").append(f" {load:3}%")
    """)
    panel = code("""
        import asyncio
        from rich.text import Text
        from lane.ui.api import app, panel

        now = []

        async def poll():
            ask = "--query-gpu=index,utilization.gpu,memory.used", "--format=csv,noheader,nounits"
            p = await asyncio.create_subprocess_exec("nvidia-smi", *ask, stdout=-1)
            now[:] = [[int(x) for x in row.split(",")] for row in (await p.communicate())[0].decode().splitlines()]

        ROW
        @panel("gpus", "bottom")
        def gpus():
            return Text("\\n").join([Text("this node", "bold"), *(row(*x) for x in now)])

        app.call(poll), app.set_interval(0.5, poll)
    """).replace("ROW\n", row + "\n")
    yield {
        "main": [
            {
                "think": "A panel that asks nvidia-smi.",
                "ipython": f"write(me.folder / 'ui/gpus.py', r'''{panel}''')",
            },
            "It is there, and follows the cards.",
            {
                "think": "Only the function row changes.",
                "ipython": f"edit(me.folder / 'ui/gpus.py', '''{row}''', '''{bars}''')",
            },
            "Now they are bars. GPU 2 has nothing to do, so it is red.",
        ]
    }
    take.run("lane")
    yield None
    take.ask("/skill ui the GPUs of this node, above the message box", "follows the cards", 3)
    take.ask("As bars, please, and red if one is idle.", "so it is red", 5)


@film
def pane(take: Take) -> Iterator[Script | None]:
    """Curves and a table that follow a run, and a formula in the answer."""
    train = """
        import json, math, random, time
        runs = {"1e-4": (900, 1.2), "3e-4": (300, 0.7), "1e-3": (120, 1.0)}
        for step in range(0, 2001, 25):
            last = []
            with open("runs.jsonl", "a") as f:
                for run, (slow, end) in runs.items():
                    loss = round(end + 4.5 * math.exp(-step / slow) + random.gauss(0, 0.03), 3)
                    last.append({"run": run, "step": step, "loss": loss, "nDCG@10": round(0.52 - loss / 12, 3)})
                    print(json.dumps(last[-1]), file=f)
            with open("results.json", "w") as f:
                json.dump(last, f)
            time.sleep(0.17)
    """
    project("train", {"train.py": train})
    take.mouse = True
    yield {
        "main": [
            {
                "think": "They can train in the background, and the curves follow the file.",
                "say": "I start all three. You find the curves and the results in the pane.",
                "ipython": "import time\nbg(bash, 'python3 train.py', name='train'); time.sleep(0.5)\n"
                "show('runs.jsonl', 'loss', y='loss', by='run')\nshow('results.json', 'results')",
            },
            "They are training. I come back when they have ended.",
            "## `3e-4` is the best\n\n`1e-3` is faster at first, but stops at a higher loss. All three warm up and decay:\n\n"
            "$$\n\\eta_t = \\eta \\cdot \\min\\left(\\frac{t}{t_w},\\; \\sqrt{\\frac{t_w}{t}}\\right)\n$$\n\n"
            "Shall I start two more seeds of it?",
        ]
    }
    take.run("lane")
    yield None
    take.ask(
        "Compare three learning rates, and show me the curves while they train.", "when they have ended", 1
    )
    take.press("down", "↓, Shift+↓, Enter  open what is in the pane", 0.7)
    take.press("shift+down shift+down", "", 0.7)
    take.press("enter", "", 4)
    take.say("point at a curve for its values")
    for x, y in (1100, 200), (1180, 220), (1260, 230):
        take.point(x, y)
    take.leave()
    take.wait("new answer", 2, 60)
    take.press("escape", "Esc  back to the conversation", 1)
    take.wait("two more seeds", 5, 60)


@film
def lanes(take: Take) -> Iterator[Script | None]:
    """All projects in one window."""
    package()
    yield {
        "search/main": [
            {
                "say": "I run the slow tests in the background.",
                "ipython": "bg(bash, 'for i in $(seq 300); do echo test_$i ok; sleep 0.4; done', name='tests')",
            },
            "I look at them when they have ended.",
        ],
        "website/main": [
            {
                "say": "The build is green.",
                "ipython": "%%bash\nuv publish",
            },
            "Published. The site answers, and the old links still work.",
        ],
        "papers/main": ["I have read the twelve papers. `notes.md` has a paragraph on each."],
    }
    asks = {
        "search": ("Are the slow tests green?", "they have ended"),
        "website": ("Publish the new version.", "uv publish?"),
        "papers": ("Read the papers in pdf/.", "a paragraph on each"),
    }
    for name, (words, until) in asks.items():
        take.run(f"mkdir -p ~/repos/{name}; cd ~/repos/{name}; git init -q; lane '{words}'", until)
        desk.kitty("film", "send-text", "/detach")
        time.sleep(0.5)
        desk.key("film", "enter")
        time.sleep(2)
    take.run("cd; lanes", "website")
    yield None
    take.say("lanes  all that run on this computer")
    time.sleep(3)
    take.press("down", "", 0.7)
    take.press("down", "", 1.5)
    take.press("enter", "Enter  open the one that asks", 3)
    take.press("1", "1  answer it", 1)
    take.press("enter", "", 3)
    take.press("left", "←  back to all", 2)
    take.type("pap", "type  to find a project or any folder")
    time.sleep(1.5)
    take.press("enter", "Enter  open it", 4)


def jsonl(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in rows)


def finished() -> dict[str, str]:
    """A project with three runs that have ended; the gradients of one of them exploded, as nothing clips them."""
    dice, rows = random.Random(3), []
    for step in range(0, 6001, 20):
        for run, slow, end in ("7b", 900, 0.62), ("14b", 800, 0.41), ("32b", 700, 0.27):
            broke = run == "32b" and step >= 2600
            jump = 1 + 2.4 * math.exp((2600 - step) / 130) if broke else 1
            norm = dice.uniform(0.7, 1.4) + 40 * math.exp((2600 - step) / 40) * broke
            loss = (end + 5 * math.exp(-step / slow)) * jump * dice.lognormvariate(0, 0.09)
            rows.append({"run": run, "step": step, "loss": round(loss, 4), "grad_norm": round(norm, 2)})
    clip = {"7b": "clip_grad: 1.0\n", "14b": "clip_grad: 1.0\n", "32b": ""}
    return {"runs.jsonl": jsonl(rows)} | {
        f"configs/{run}.yaml": f"model: {run}\nlr: 3.0e-4\n{its}" for run, its in clip.items()
    }


@film
def charts(take: Take) -> Iterator[Script | None]:
    """Point at a chart, zoom, have it changed in place, and ask about what you see."""
    take.chart()
    project("train", finished())
    yield {
        "main": [
            {"ipython": "show('runs.jsonl', y='loss', by='run')"},
            "`32b` ends lowest, but something happened to it on the way.",
            {
                "think": "The library of charts has both.",
                "ipython": "help('visuals')",
            },
            {
                "ipython": code("""
                    from visuals import line
                    loss = line('runs.jsonl', y='loss', by='run', smooth=0.8)
                    loss['yAxis']['type'] = 'log'
                    show(loss)
                """)
            },
            "Smoothed, on a log axis. The logged values are pale.",
            {
                "think": "What does the user see? Then the gradients of just these steps.",
                "ipython": code("""
                    import json
                    from visuals import state
                    a, b = state()['x']    # the steps that you have zoomed to
                    for run in '7b', '14b', '32b':
                        rows = [r for r in map(json.loads, open('runs.jsonl')) if r['run'] == run and a <= r['step'] <= b]
                        print(run, max((r['grad_norm'], r['step']) for r in rows))
                    bash('grep clip configs/*')
                """),
            },
            "**Its gradients exploded at step 2600.** Their norm is 41 there. In the other two runs it stays below 1.5 in the steps that you see.\n\n"
            "`7b` and `14b` clip at 1.0, `configs/32b.yaml` does not. Shall I add it, and train `32b` again?",
        ]
    }
    take.run("lane")
    yield None
    take.ask("Plot the loss of the three runs.", "on the way", 0)
    take.drawn()
    take.point(738, 470, "point  for the values", 1.5)
    take.leave()
    take.ask("Smooth it, on a log axis.", "Smoothed, on a log axis.", 2)
    take.point(738, 340, "click, then the wheel  to zoom", 0.3)
    take.click("", 0.2)
    take.wheel("", 5, 1)
    take.press("escape", "", 0.3)
    take.leave()
    take.ask("What happened to 32b here?", "clip at 1.0", 1)


@film
def heatmap(take: Take) -> Iterator[Script | None]:
    """A sweep as a heatmap, and its scale as a filter."""
    take.chart()
    dice, rates = random.Random(1), ["1e-5", "3e-5", "1e-4", "3e-4", "1e-3"]
    rows = ["batch,lr,ndcg"] + [
        f"{32 * 2**n},{rate},{68 - 2.2 * (m - 1.2 - n * 0.55) ** 2 - 1.2 * (n - 3) ** 2 + dice.gauss(0, 0.5):.1f}"
        for n in range(6)
        for m, rate in enumerate(rates)
    ]
    project("train", {"sweep.csv": "\n".join(rows)})
    yield {
        "main": [
            {
                "ipython": code("""
                    from visuals import heatmap
                    show(heatmap('sweep.csv', x='lr', y='batch', value='ndcg', label={'show': True}))
                """)
            },
            "The best runs lie on a diagonal: a larger batch wants a higher learning rate.",
        ]
    }
    take.run("lane")
    yield None
    take.ask("Show the sweep in sweep.csv as a heatmap, with the numbers in it.", "higher learning rate", 0)
    take.drawn(1.5)
    take.point(1043, 276, "point  for the values", 1.5)
    take.point(1527, 417, "", 0.3)
    take.drag(1527, 262, "drag the scale  for the best", 1)


@film
def smooth(take: Take) -> Iterator[Script | None]:
    """Noisy runs, smoothed while they train."""
    train = """
        import json, math, random, time
        random.seed(1)
        for step in range(0, 1501, 5):
            with open("runs.jsonl", "a") as f:
                for run, slow, end in ("r8", 260, 0.55), ("r64", 420, 0.74), ("full", 700, 0.52):
                    reward = end * (1 - math.exp(-step / slow)) + random.gauss(0, 0.07)
                    print(json.dumps({"run": run, "step": step, "reward": round(reward, 3)}), file=f)
            time.sleep(0.03)
    """
    project("train", {"train.py": train})
    yield {
        "main": [
            {"think": "The library of charts can smooth.", "ipython": "help('visuals')"},
            {
                "ipython": code("""
                    import time
                    from visuals import line
                    bg(bash, 'python3 train.py', name='train'); time.sleep(0.5)
                    show(line('runs.jsonl', y='reward', by='run', smooth=0.95), 'reward')
                """)
            },
            "They are training. I come back when they have ended.",
            "`r64` is the best, at a reward of about 0.7. `r8` keeps up until step 400, and then stops at 0.55.",
        ]
    }
    take.run("lane")
    yield None
    take.ask("Run train.py, and show me the reward while it trains, smoothed.", "when they have ended", 0.5)
    take.press("ctrl+down", "Ctrl+↓  open what was shown last", 1)
    take.drawn(4)
    take.press("escape", "Esc  back to the conversation", 1)
    take.wait("is the best", 2, 60)


@film
def beside(take: Take) -> Iterator[Script | None]:
    """Two charts with one zoom."""
    take.chart()
    dice, rows = random.Random(5), []
    for step in range(0, 8001, 10):
        cycle, at = divmod(step, 2000)
        high = at / 100 if at < 100 else 0.5 + 0.5 * math.cos(math.pi * (at - 100) / 1900)
        rate = 1e-5 + 3e-4 * 0.8**cycle * high
        loss = (
            0.5
            + 3.5 * math.exp(-step / 900)
            + 1100 * rate * (1 - math.exp(-step / 1500)) * (1 - math.exp(-at / 60))
        )
        rows.append(
            {"step": step, "loss": round(loss * dice.lognormvariate(0, 0.03), 4), "lr": round(rate, 8)}
        )
    project("train", {"log.jsonl": jsonl(rows)})
    yield {
        "main": [
            {
                "ipython": code("""
                    from visuals import beside, line
                    show(beside(line('log.jsonl', y='loss'), line('log.jsonl', y='lr')))
                """)
            },
            "The loss jumps at steps 2000, 4000 and 6000. There the schedule starts again.",
        ]
    }
    take.run("lane")
    yield None
    take.ask(
        "Why does the loss in log.jsonl jump? Show it beside the learning rate.", "schedule starts again", 0
    )
    take.drawn(1.5)
    take.point(430, 300, "", 0.5)
    take.click("click, then the wheel  zooms both", 0.2)
    take.wheel("", 4, 1)
    take.leave()


@film
def formulas(take: Take) -> Iterator[Script | None]:
    """Formulas and a diagram in an answer, as pictures and as text."""
    project("train", {"train.py": "print('training')"})
    yield {
        "main": [
            "Each question has its own passage as the positive, and those of all others in the batch as negatives:\n\n"
            "```mermaid\nflowchart LR\n  q[N questions] --> E[encoder] --> s[N × N scores]\n"
            "  p[N passages] --> F[encoder] --> s --> L[loss]\n```\n\n"
            "$$\n\\mathcal{L} = -\\frac{1}{N} \\sum_{i=1}^{N} \\log \\frac{e^{q_i \\cdot p_i / \\tau}}{\\sum_{j=1}^{N} e^{q_i \\cdot p_j / \\tau}}\n$$\n\n"
            "A small $\\tau$, such as 0.02, makes the hardest negatives count most."
        ]
    }
    take.run("lane")
    yield None
    take.ask("Explain the InfoNCE loss, with a diagram.", "count most", 0)
    take.drawn(4)
    take.press("tab", "", 1)
    take.press("s", "s  as it was written", 3)
    take.press("s", "s  and back", 4)


@film
def page(take: Take) -> Iterator[Script | None]:
    """An HTML page that the agent writes, to point at."""
    take.chart()
    words = "The model did not fit on the card because it was too large .".split()
    likes = {(9, 1): 5, (9, 12): 2, (7, 4): 3, (4, 1): 2, (4, 7): 4, (12, 1): 4, (12, 9): 2, (11, 12): 4}
    weights = []
    for i in range(len(words)):
        row = [math.exp(-abs(i - j) / 2) + likes.get((i, j), 0) for j in range(len(words))]
        weights.append([round(x / sum(row), 3) for x in row])
    project("probe", {"attention.json": json.dumps({"words": words, "weights": weights})})
    yield {
        "main": [
            {
                "ipython": code("""
                    from IPython.display import HTML
                    page = '''<body style="background: #282828; color: #ebdbb2; font: 24px/1.75 sans-serif; margin: 12px">
                    <div id=most>Point at a word.</div><div id=text></div>
                    <script>
                    const {words, weights} = DATA
                    const all = words.map((word, i) => {
                        const s = Object.assign(document.createElement("span"), {textContent: word, style: "padding: 6px 9px; border-radius: 6px"})
                        s.onmouseenter = () => {
                            const row = weights[i], top = row.indexOf(Math.max(...row))
                            all.forEach((o, j) => o.style.background = `rgba(254, 128, 25, ${row[j] * 1.3})`)
                            most.textContent = `${word} → ${words[top]}, ${row[top]}`
                        }
                        text.append(s, " ")
                        return s
                    })
                    </script>'''
                    show(HTML(page.replace('DATA', open('attention.json').read())))
                """)
            },
            "Point at a word. `it` attends to `model` most.",
        ]
    }
    take.run("lane")
    yield None
    take.ask(
        "Make a page of attention.json: when I point at a word, colour what it attends to.",
        "attends to model most",
        0,
    )
    take.drawn(1)
    for x, y in (1368, 156), (1024, 156), (120, 240):
        take.point(x, y, then=1.5)


@film
def table(take: Take) -> Iterator[Script | None]:
    """A table that you sort and search yourself."""
    dice, rows = random.Random(2), []
    for model in "7b", "14b", "32b":
        for loss in "InfoNCE", "margin", "KD":
            for task, hard in ("nfcorpus", 0.3), ("scifact", 0.66), ("fiqa", 0.35):
                good = hard + 0.04 * ["7b", "14b", "32b"].index(model) + 0.02 * (loss == "KD")
                ndcg = good + dice.gauss(0, 0.01)
                rows.append(
                    {
                        "model": model,
                        "loss": loss,
                        "task": task,
                        "nDCG@10": round(ndcg, 3),
                        "R@100": round(min(ndcg + 0.25, 0.99), 3),
                    }
                )
    project("eval", {"results.json": json.dumps(rows)})
    yield {
        "main": [
            {"ipython": "show('results.json', 'results')"},
            "All 27 results are in the pane. `32b` with `KD` is the best on each task.",
        ]
    }
    take.run("lane")
    yield None
    take.ask("Show me the results of the evaluation.", "All 27 results", 1.5)
    take.press("ctrl+down", "Ctrl+↓  open what was shown last", 1)
    take.press("right right right", "→  choose a column", 1)
    take.press("shift+down", "Shift+↓  sort by it", 2)
    take.type("fiqa", "type  to search")
    time.sleep(1)


def record(name: str) -> None:
    for d in (desk.HOMES, desk.WORK):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    (desk.WORK / "home").mkdir()
    (desk.HOMES / "names.json").write_text('{"film": "f11f11"}')
    if TGK.exists():
        (its := desk.HOMES / "f11f11/home/.config/lane/tgk").mkdir(parents=True)
        subprocess.run(["cp", "-r", TGK, its / TGK.name], check=True)
    (plugins := desk.HOMES / "f11f11/home/.config/lane/plugins").mkdir(parents=True)
    shutil.copy(desk.ROOT / "src/lane/tour/guard.py", plugins)
    take = Take()
    play = FILMS[name](take)
    script = next(play) or {}

    def step(path: str, body: dict[str, Any]) -> Any:
        folder = re.search(r"^You are .* working in (.*) with Python", plain(body["messages"][0]), re.M)
        its = script.get(f"{Path(folder[1]).name if folder else ''}/{who(body)}") or script[who(body)]
        return its.pop(0) if len(its) > 1 else its[0]

    fake, raw = Fake(), desk.DESK / f"{name}.mkv"
    fake.step = step  # ty: ignore[invalid-assignment]
    with tempfile.TemporaryDirectory() as d, desk.display():
        home = fake.home(d, "/{run}", id="made-up")
        with desk.relay(desk.HOMES, ["fake/made-up"], 5, home=home) as (socket, models):
            (desk.RUN / "desk.json").write_text(
                json.dumps({"socket": socket, "model": models[0], "cap": 5, "pid": os.getpid()})
            )
            desk.open_(
                "film", next(x.name for x in sorted(desk.WORK.iterdir(), key=lambda x: x.name == "home"))
            )
            desk.kitty("film", "set-font-size", str(take.font))
            look = f"floating enable, border none, resize set {WIDTH} {take.height}, move position 0 0"
            desk.call("i3-msg", "-s", f"{desk.RUN}/i3.sock", look)
            next(play)
            size = [
                "-video_size",
                f"{WIDTH}x{take.height}",
                "-framerate",
                "12",
                "-draw_mouse",
                str(int(take.mouse)),
            ]
            x264 = ["-c:v", "libx264", "-qp", "0", "-preset", "ultrafast"]
            camera = subprocess.Popen(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "x11grab",
                    *size,
                    "-i",
                    desk.DISPLAY,
                    *x264,
                    raw,
                ],
                stdin=subprocess.PIPE,
            )
            time.sleep(1)
            take.start = time.time()
            try:
                next(play, None)
            finally:
                camera.communicate(b"q")
    cut(raw, take, desk.ROOT / f"docs/films/{name}.gif")


def cut(raw: Path, take: Take, to: Path) -> None:
    """The captions below it, and a GIF of it."""
    font = subprocess.run(
        ["fc-match", "-f", "%{file}", "monospace"], capture_output=True, text=True, check=True
    ).stdout
    with tempfile.TemporaryDirectory() as d:
        shown = []
        for n, (at, text) in enumerate(take.captions):
            end = take.captions[n + 1][0] if n + 1 < len(take.captions) else 999
            Path(d, f"{n}.txt").write_text(text)
            when = f"enable='between(t,{at:.2f},{end:.2f})'"
            shown += [f"drawtext=fontfile={font}:textfile={d}/{n}.txt:{CAPTION}:{when}"] if text else []
        palette = "split[a][b];[a]palettegen=max_colors=64:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle"
        steps = ["pad=iw:ih+50:0:0:0x1d2021", *shown, "scale=1120:-1:flags=lanczos", "mpdecimate", palette]
        how = [
            "-vf",
            ",".join(steps),
            "-fps_mode",
            "vfr",
            "-final_delay",
            "400",
        ]  # the last picture stands for 4 s
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "0.5", "-i", raw, *how, to], check=True)
    print(to, f"{to.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    for name in sys.argv[1:] or FILMS:
        record(name)
