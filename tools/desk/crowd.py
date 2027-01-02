#!/usr/bin/env python3
"""lane's interface with hundreds of agents that are made up: teams, agents below agents, questions, failures, long names, jobs and what they show, all at work at once.
No model, no sessions, no tokens; everything that you do in it reaches only this program.

    uv run tools/desk/crowd.py [N] [--rate 10] [--seconds 60]

N agents (300) of which about a third writes, each `rate` pieces of text a second. With --seconds it ends by itself and says how the interface kept up."""

import argparse
import asyncio
import json
import multiprocessing
import random
import resource
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from lane.core.wire import BlockInfo, SessionInfo

AREAS = "tokenizer data-loader checkpointing eval-harness mixed-precision-training distributed-sampler metrics cli configuration attention rotary-embeddings scheduler".split()
SAID = [
    "Found 3 places where the mask is off by one.",
    "All tests pass.",
    "## Summary\n\nThe loader drops the last batch when `drop_last` is false.",
    '{"severity": "high", "where": "src/loader.py:88", "what": "the last batch is lost"}',
]
CODE = [
    "bash('rg -n \"def \" src/loader.py')",
    "print(open('src/model.py').read()[:4000])",
    "%%bash\npytest -q tests/test_loader.py",
    "edit('src/loader.py', 'n - 1', 'n')",
]


class Crowd:
    """Speaks the protocol of a supervisor to one interface."""

    def __init__(self, folder: Path, n: int, rate: float) -> None:
        self.root, self.rate, self.n = folder / "project", rate, 0
        self.sessions: dict[str, SessionInfo] = {}
        self.blocks: dict[str, list[BlockInfo]] = {}
        self.asks: dict[str, asyncio.Event] = {}
        self.works: dict[str, asyncio.Task[None]] = {}
        self.closed: set[str] = set()  # the ids of what the user has closed in the pane
        self.root.mkdir(), (self.root / ".lane").mkdir()
        self.add("main", None, "Review the training code, then fix what stands.", status="working")
        self.add("main-2", None, "Why is the loss nan after step 4,000?", status="idle")
        i = 0
        while len(self.sessions) < n + 2:
            i += 1
            area = random.choice(AREAS)
            if i % 9 == 0:
                lead = self.add(
                    f"fix-{area}-{i}", "main", f"Repair what the review found in {area}.", tags=["fix"]
                )
                for k in range(random.randint(1, 4)):
                    self.add(
                        f"test-{area}-{i}-{k}",
                        lead,
                        f"Write a test for finding {k} of {area}.",
                        tags=["tests"],
                    )
            elif i % 23 == 0:
                self.add(f"scout-{i}", "main", "Look up how others do this.")
            else:
                self.add(
                    f"review-{area}-{i}",
                    "main",
                    f"Find bugs that a user of this project would meet: wrong results, lost data, hangs.\n\nYour area: {area}, part {i}.",
                    tags=["review", area],
                )

    def add(
        self, name: str, parent: str | None, task: str, status: str = "waiting", tags: Sequence[str] = ()
    ) -> str:
        s = {
            "name": name,
            "status": status,
            "parent": parent,
            "since": time.time(),
            "task": task,
            "model": "lab/some-model-4.1",
            "thinking": "high",
            "levels": ["off", "high", "max"],
            "tags": [*tags],
            "usage": {"input": 0, "cached": 0, "written": 0, "output": 0, "cost": 0.0},
            "context": 9000,
            "window": 128000,
            "root": str(self.root),
            "python": "",
            "jobs": [],
            "timers": 0,
            "unread": [],
            "earlier": dict.fromkeys(("input", "cached", "written", "output", "cost"), 0),
            "alone": True,
            "screens": 1,
            "ended": [],
            "heard": 0,
            "rests": True,
            "change": None,
            "hit": None,
            "input": ["text"],
            "alive": True,
            "variables": False,
            "ids": name,
            "was": [],
            "report": "",
            "began": None,
            "folder": name,
            "done_at": None,
            "seen": 0,
        }
        self.sessions[name], self.blocks[name] = s, [{"id": f"{name}-task", "kind": "user", "text": task}]
        if parent:
            self.blocks[parent].append({"id": f"{name}-card", "kind": "agent", "name": name, "task": task})
        return name

    def family(self, name: str) -> list[str]:
        out = [name]
        for n in out:
            out += [x for x, s in self.sessions.items() if s["parent"] == n]
        return out

    async def client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.w = w
        while line := await r.readline():
            m = json.loads(line)
            if m["op"] == "hello":
                self.send(
                    "state",
                    root=str(self.root),
                    sessions=[*self.sessions.values()],
                    blocks=self.blocks,
                    ui={},
                    notes=[],
                    asks=[],
                    settings={"projectPlugins": True, "userDir": str(self.root)},
                )
                self.live = asyncio.create_task(self.go())
            elif m["op"] == "answer":
                self.send("asked", id=m["id"])
                self.asks.pop(m["id"]).set()
            elif m["op"] in ("agent.stop", "end"):
                its = self.family(m["session"])
                for n in reversed(its):
                    for x in (n, f"{n} shows"):
                        self.works.pop(x).cancel() if x in self.works else None
                    self.sessions[n]["jobs"] = []
                    if m["op"] == "agent.stop":
                        self.sessions[n]["alive"] = False
                        self.status(n, "stopped" if self.sessions[n]["parent"] else "idle")
                    else:
                        del self.sessions[n], self.blocks[n]
                        self.send("gone", name=n, spent=0.0)
                new = (
                    {}
                    if any(not s["parent"] for s in self.sessions.values())
                    else {"new": self.add("main", None, "", "idle")}
                )
                if new:
                    self.send("blocks", session="main", blocks=[])
                    self.send("session", session=self.sessions["main"])
                self.send("answer", rid=m["rid"], agents=len(its) - 1, jobs=0, **new)
            elif m["op"] == "beside":
                its = [j["name"] for n in m["names"] if n in self.sessions for j in self.sessions[n]["jobs"]]
                self.send("answer", rid=m["rid"], jobs=its)
            elif m["op"] == "unshow":
                self.closed.add(m.get("id") or f"{m['session']}-pane-{m['name']}")
            elif m["op"] == "show" and m.get("passing"):  # the output of a job
                id = f"{m['session']}-pane-{m['name']}"
                self.closed.discard(id)
                end = "```\n" + Path(m["path"]).read_text()[-5000:] + "\n```"
                it = {"kind": "say", "md": end, "end": True, "closed": False, "passing": True}
                self.block(m["session"], id=id, pane=m["name"], **it)
            elif m["op"] == "user":
                self.block(m.get("session", "main"), kind="user", text=m["text"])
            elif m.get("rid"):
                self.send("answer", rid=m["rid"])
        self.live.cancel()

    def send(self, op: str, **kw: object) -> None:
        self.w.write((json.dumps({"op": op, **kw}) + "\n").encode())

    def block(self, name: str, **b: object) -> str:
        self.n += 1
        b.setdefault("id", f"n{self.n}")
        self.send("block", session=name, block=b)
        return b["id"]

    def status(self, name: str, status: str, **kw: object) -> None:
        s = self.sessions[name]
        s.update(kw, status=status)
        s["began"] = s["began"] or time.time()
        if status in ("done", "failed"):
            s["done_at"] = time.time()
        self.send("session", session=s)

    def job(self, name: str, job: str) -> Path:
        """A job of this agent, and the file it writes."""
        log = self.root / f"{name}-{job}.log"
        log.write_text("")
        self.sessions[name]["jobs"].append(
            {
                "name": job,
                "kind": "shell",
                "title": f"python {job}.py",
                "since": time.time(),
                "path": str(log),
                "ended": None,
                "how": None,
            }
        )
        return log

    async def show(self, name: str) -> None:
        """Curves, a table and a log that grow, and the jobs that write them."""
        logs = [self.job(name, job) for job in ("train", "eval")]
        runs: dict[str, list[list[float]]] = {"1e-4": [], "3e-4": [], "1e-3": []}
        for step in range(10**6):
            for n, points in enumerate(runs.values()):
                points.append([step, 6 / (1 + step / (9 + 20 * n)) + random.random() / 5])
            lines = [{"name": run, "points": points[-500:]} for run, points in runs.items()]
            rows = [[run, step, round(points[-1][1], 3)] for run, points in runs.items()]
            for log in logs:
                with log.open("a") as f:
                    f.write(f"step {step}  loss {rows[0][2]}\n")
            end = "```\n" + "\n".join(logs[0].read_text().splitlines()[-200:]) + "\n```"
            its: dict[str, dict[str, object]] = {
                "loss": {"kind": "curves", "lines": lines, "x": "step", "ends": None, "md": "the loss"},
                "results": {
                    "kind": "table",
                    "columns": ["run", "step", "loss"],
                    "rows": rows,
                    "total": 3,
                    "md": "",
                },
                "log": {"kind": "say", "md": end, "end": True},
            }
            for pane, b in its.items():
                id = f"{name}-pane-{pane}"
                self.block(name, id=id, pane=pane, **b, **({"closed": True} if id in self.closed else {}))
            self.send("session", session=self.sessions[name])
            await asyncio.sleep(1)

    async def go(self) -> None:
        names = [n for n, s in self.sessions.items() if s["parent"]]
        async with asyncio.TaskGroup() as g:
            for n in ["main", *names[::10]]:
                self.works[f"{n} shows"] = g.create_task(self.show(n))
            places = asyncio.Semaphore(max(4, len(names) * 2 // 3))
            for n in ["main", *names]:
                self.works[n] = g.create_task(self.work(n, places))
            while True:
                await self.w.drain()
                await asyncio.sleep(0.1)

    async def write(self, name: str, text: str, field: str) -> str:
        id = self.block(name, kind="text", md="", state="running")
        for word in text.split(" "):
            self.send("delta", session=name, block=id, **{field: word + " "})
            await asyncio.sleep(random.uniform(0.5, 1.5) / self.rate)
        return id

    async def work(self, name: str, places: asyncio.Semaphore) -> None:
        async with places:
            self.status(name, "working")
            for _ in range(random.randint(4, 40) if name != "main" else 10**6):
                await self.write(
                    name,
                    "The mask has one entry too few when the batch is padded on the left so I look at who calls it "
                    * random.randint(1, 3),
                    "reasoning",
                )
                args = {"code": random.choice(CODE)}
                call = self.block(name, kind="tool", tool="python", args=args, state="running")
                await asyncio.sleep(random.expovariate(0.3))
                self.block(
                    name,
                    id=call,
                    kind="tool",
                    tool="python",
                    args=args,
                    state="done",
                    output="src/loader.py:88: x = x[: n - 1]\n" * random.randint(1, 30),
                )
                s = self.sessions[name]
                s["usage"]["cost"] += 0.002
                self.status(name, "working", context=s["context"] + 1500)
                if random.random() < 0.006:
                    id = f"q{self.n}"
                    self.asks[id] = asyncio.Event()
                    self.send(
                        "ask",
                        id=id,
                        session=name,
                        question="The test and the docs say different things. Which counts?",
                        options=["the test", "the docs", "ask again later"],
                    )
                    await self.asks[id].wait()
            failed = random.random() < 0.08
            self.block(name, kind="text", md=random.choice(SAID))
            self.status(
                name,
                "failed" if failed else "done",
                report="429 Too many requests" if failed else random.choice(SAID),
            )


def serve(folder: str, n: int, rate: float) -> None:
    async def main() -> None:
        crowd = Crowd(Path(folder), n, rate)
        server = await asyncio.start_unix_server(crowd.client, f"{folder}/s.sock", limit=2**26)
        async with server:
            await server.serve_forever()

    asyncio.run(main())


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    (
        p.add_argument("n", nargs="?", type=int, default=300),
        p.add_argument("--rate", type=float, default=10),
        p.add_argument("--seconds", type=float),
    )
    a = p.parse_args()
    from lane.ui.app import LaneApp

    with tempfile.TemporaryDirectory() as folder:
        other = multiprocessing.get_context("spawn").Process(
            target=serve, args=(folder, a.n, a.rate), daemon=True
        )
        other.start()
        while not Path(folder, "s.sock").exists():
            time.sleep(0.05)
        app = LaneApp(f"{folder}/s.sock")
        late: list[float] = []

        async def watch() -> None:
            """How late the interface comes to what is due: that is how long a key waits."""
            end = time.monotonic() + a.seconds
            while (now := time.monotonic()) < end:
                await asyncio.sleep(0.02)
                late.append(time.monotonic() - now - 0.02)
            app.exit()

        try:
            app.run(**({"auto_pilot": lambda _: watch()} if a.seconds else {}))
        finally:
            other.terminate()
    if late:
        late.sort()
        use = resource.getrusage(resource.RUSAGE_SELF)
        print(
            f"{a.n} agents, {a.seconds:.0f} s: a key waits {1000 * late[len(late) // 2]:.0f} ms, 1 in 100 more than {1000 * late[-len(late) // 100]:.0f} ms, at most {1000 * late[-1]:.0f} ms; "
            f"{100 * (use.ru_utime + use.ru_stime) / a.seconds:.0f}% of a core, {use.ru_maxrss // 1024} MB"
        )


if __name__ == "__main__":
    main()
