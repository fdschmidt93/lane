"""What the tour shows: a small project, and what its made-up model says and does in it."""

from __future__ import annotations

import json
import math
import random
from typing import Any

from lane.fake import Fake, Step, plain, who

RUNS = {"base": (600, 0.9), "warm": (300, 0.6), "hot": (900, 1.6)}


def rows() -> list[dict[str, Any]]:
    dice = random.Random(1)
    return [
        {"run": run, "step": n, "loss": round(end + 4 * math.exp(-n / slow) + dice.gauss(0, 0.03), 3)}
        for n in range(0, 3001, 50)
        for run, (slow, end) in RUNS.items()
    ]


FILES = {
    "runs.jsonl": "".join(json.dumps(r) + "\n" for r in rows()),
    "results.json": json.dumps([{"run": r["run"], "loss": r["loss"], "recall": round(0.9 - r["loss"] / 5, 3)} for r in rows()[-3:]]),
    "src/config.py": "lr = 3e-3\nwarmup = 0\n",
    "src/loader.py": "def batches(rows, size):\n    return [rows[i:i + size] for i in range(0, len(rows) - size, size)]\n",
    "README.md": "# ranker\n\nA made-up project.\n",
}  # fmt: skip

LOAD = """
import os
from rich.text import Text
from lane.ui.api import app, panel

@panel("load", "bottom")
def load():
    busy = os.getloadavg()[0] / os.cpu_count()
    return Text("this computer ").append("█" * round(busy * 30), "green" if busy < 0.7 else "red").append(f" {busy:.0%}")

app.set_interval(1, app.draw_panels)
"""


class Model(Fake):
    """Plays the conversation that is there when you come, and answers whatever you write then."""

    first = "The run `hot` is worse than the others. Find out why, and have two agents work meanwhile: one reviews src, one brings the README up to date and pushes it."

    def __init__(self) -> None:
        super().__init__(pace=2000)
        self.script: dict[str, list[Step]] = {
            "main": [
                {"think": "src is for the agents, so they go first. I look at the runs.", "say": "Two agents for `src`, and I look at the curves.",
                 "ipython": "agent('Review src/loader.py', name='loader')\nagent('Bring README.md up to date, and push it', name='docs')"},
                {"ipython": "show('runs.jsonl', 'loss', y='loss', by='run')\nshow('results.json', 'results')"},
                {"say": "`hot` has no warmup. I set one, and start it again.", "ipython": "edit('src/config.py', 'warmup = 0', 'warmup = 500')"},
                {"ipython": "bg(bash, 'for i in $(seq 900); do echo step $i loss 0.$((900 - i / 2)); sleep 1; done', name='train')"},
                "## `hot` starts too fast\n\nIts learning rate is there from the first step, so the loss jumps and stays high.\n\n| run | warmup | loss |\n|---|---:|---:|\n"
                "| base | 200 | 0.93 |\n| **warm** | 500 | **0.59** |\n| hot | **0** | 1.78 |\n\n- I have set `warmup = 500` and started it again.\n- Two agents look at `src` and the README.\n\nI tell you when the run has ended.",
            ],
            "loader": [{"say": "I read the loader.", "ipython": "%%bash\ncat src/loader.py"},
                       {"say": "The last batch is missing. I try it.", "ipython": "%%bash\nfor i in $(seq 600); do echo case $i ok; sleep 1; done"}],
            "docs": [{"say": "It does not name the best run.", "ipython": "edit('README.md', 'A made-up project.', 'A made-up project. The best run is `warm`.')"},
                     {"ipython": "%%bash\ngit commit -qam 'README: the best run'"}, {"ipython": "%%bash\ngit push -q origin main"}, "README.md names `warm` as the best run now, and is pushed."],
        }  # fmt: skip

    def step(self, path: str, body: dict[str, Any]) -> Step:
        left, last = self.script.get(who(body), []), body["messages"][-1]
        words = plain(last)
        if last["role"] == "tool" and "runs in the background" in words and who(body) != "main":
            return "I go on when that has ended."
        if left:
            return left.pop(0)
        if last["role"] == "tool":
            return "Done." if "load.py" not in words else "It stands above the message box now, and follows."
        if "load of this computer" in words:
            return {
                "think": "A panel, drawn each second.",
                "ipython": f"write(me.folder / 'ui/load.py', '''{LOAD.lstrip()}''')",
            }
        if words.startswith("[") and "Count to" not in words:  # news of agents and jobs
            return "Good to know. I go on when the run has ended."
        return {
            "think": "Something that takes a while, so that you can stop me.",
            "say": "I count to a hundred.",
            "ipython": "import time\nfor i in range(100): print(i); time.sleep(1)",
        }
