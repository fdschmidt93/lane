"""lane bench: which runs there are, and one run from its folder to its row in the results."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import fnmatch
import hashlib
import importlib.util
import json
import math
import os
import random
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import lane
from lane.core.config import LEVELS
from lane.fake import Fake, plain
from lane.providers import common

from . import report, wall
from .case import CASES, GIT, INTERRUPTED, Case, Run, States, Step
from .harness import Lane, Pi, harness, join
from .report import Row

HERE = Path(".lane/bench")
SCRIPTED = "fake/m"


# -- the model -------------------------------------------------------------------------------------------------------


class Scripted(Fake):
    """The made-up model with the script of each run. It is behind the relay as a real one is."""

    def __init__(self) -> None:
        super().__init__(pace=None)
        self.requests, self.paths = deque(maxlen=1), deque(maxlen=1)  # a benchmark makes many, and long ones
        # id of a run -> (asks, steps, {text: steps of a subagent}, its harness)
        self.scripts: dict[
            str, tuple[list[str], Sequence[Step], Mapping[str, Sequence[Step]], Lane | Pi]
        ] = {}
        self.given: dict[str, int] = {}  # how many steps it has had

    def step(self, path: str, body: dict[str, Any]) -> list[str | dict[str, Any]]:
        id, messages = path.split("/")[1], body["messages"]
        asks, main, agents, h = self.scripts[id]
        n, steps = 0, ["(the script knows nobody with this task)"]
        for i in range(len(messages) - 1, -1, -1):  # a fork has its parent's conversation before its own task
            if messages[i]["role"] == "user" and not (said := plain(messages[i])).startswith("["):
                mine = (
                    main
                    if not asks or any(a in said for a in asks)
                    else next((s for key, s in agents.items() if key in said), None)
                )
                if mine is main:  # also in a second session, or after a shortening
                    n = self.given[id] = self.given.get(id, -1) + 1
                elif mine is not None:
                    n = sum(m["role"] == "assistant" for m in messages[i:])
                if mine is not None:
                    steps = mine
                    break
        given = steps[n] if n < len(steps) else "(the script has no step for this)"
        given = given(plain(messages[-1])) if callable(given) else given
        return [
            h.script(s) if isinstance(s, dict) else s for s in (given if isinstance(given, list) else [given])
        ]


@contextlib.contextmanager
def relay(
    out: Path, models: Sequence[str | None], cap: float | None = None, home: str | None = None
) -> Generator[tuple[str, list[dict[str, Any]]]]:
    """The process with the key. Gives its socket and what a harness may know of the models."""
    with tempfile.TemporaryDirectory(prefix="lane-bench-") as d:
        socket = f"{d}/relay"
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(lane.__file__).parents[1]),
            **({"LANE_HOME": home} if home else {}),
        }
        say = json.dumps({"out": str(out), "socket": socket, "models": models, "cap": cap})
        p = subprocess.Popen(
            [sys.executable, "-P", "-m", "lane.bench.relay", say],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            line = p.stdout.readline()
            if not line:
                raise SystemExit(p.wait())  # it has said why
            yield socket, json.loads(line)
        finally:
            p.stdin.close(), p.wait(), p.stdout.close()


# -- one run ---------------------------------------------------------------------------------------------------------


@dataclasses.dataclass
class Job:
    case: str
    spec: str  # what --with says
    model: dict[str, Any]  # as the relay tells it
    number: int  # of the model at the relay
    think: str
    seed: int
    script: tuple[Sequence[Step], Mapping[str, Sequence[Step]]] | None = None  # of a scripted answer
    code: str | None = None

    def row(self, id: str, status: str, **numbers: float) -> Row:
        model = f"{self.model['provider']}/{self.model['model']['id']}"
        return {
            "id": id,
            "case": self.case,
            "with": self.spec,
            "model": model,
            "think": self.think,
            "seed": self.seed,
            "status": status,
            "numbers": dict.fromkeys(report.NUMBERS, 0) | numbers,
            "outcome": {},
            "manner": {},
            "why": {},
        }


async def talk(
    h: Lane | Pi, c: Case, states: States, seconds: int, late: dict[str, str], now: Callable[[float], None]
) -> str:
    """Say what the case says, each when the agent rests. Returns how it ended; `late` gets the states at which it was not done, and why."""
    step: dict[str, Any] = {}
    todo, asked, limit, weighed, stopped = list(c.steps), False, math.inf, time.monotonic(), False
    end = weighed + seconds
    await h.start()
    while True:
        t, state = time.monotonic(), todo[0].get("state", "") if todo and asked else ""
        if h.over or t > end:
            why = h.over or f"not done after {seconds} s"
            if state:
                late[state] = why
                await asyncio.to_thread(states.keep, state)
            return why
        if t > limit:
            if stopped:
                return f"not done: {state or step['ask'][:40]} does not stop"
            late[state], limit, stopped = f"not done after {step['seconds']} s", t + 30, True
            h.stop()
        if t - weighed > 1:
            now(await asyncio.to_thread(h.weigh))
            weighed = time.monotonic()
        during: Any = todo and todo[0].get("during")
        if asked and not (
            h.rests(step.get("running", False))
            or during
            and any(during in x for x in (*h.running.values(), *h.begun))
        ):
            await asyncio.sleep(0.05)
            continue
        if not todo:
            return (
                "not done: " + ", ".join(f"{k} {why.removeprefix('not done ')}" for k, why in late.items())
                if late
                else "done"
            )
        step, limit = todo.pop(0), math.inf
        if "ask" in step:
            asked, stopped, limit = True, False, time.monotonic() + (step["seconds"] or math.inf)
            h.say(step["ask"])
        elif "do" in step:
            await asyncio.to_thread(step["do"])
        elif "state" in step:
            await asyncio.to_thread(states.keep, step["state"])
        else:
            await h.close()
            await h.start()
            asked = False


def git_start(folder: Path) -> None:
    """A case is a project with one commit, as most are."""
    if not (folder / ".git").exists():
        for a in (
            "init -q -b main",
            "config user.name dev",
            "config user.email dev@localhost",
            "add -A",
            "commit -q --allow-empty -m start",
        ):
            subprocess.run(["git", *a.split()], cwd=folder, check=True, capture_output=True, env=GIT)


async def attempt(
    id: str,
    job: Job,
    bench: Bench,
    socket: str,
    now: Callable[[float], None],
    provider: Scripted | None = None,
) -> Row:
    """One run of a case in a folder of its own. Returns its row of the results."""
    folder, f = bench.out / id, CASES[job.case]
    work = folder / "work"
    work.mkdir(parents=True)
    states, late = States(folder / "states.git", work), {}
    c = await asyncio.to_thread(Case, f, work, random.Random(f"{job.case} {job.seed}"))
    await asyncio.to_thread(git_start, work)
    await asyncio.to_thread(states.keep, "start")
    h = harness(job.spec, job.code).prepare(id, c, folder, job.model, job.number, job.think, socket)
    if job.script:
        provider.scripts[id] = [s["ask"] for s in c.steps if "ask" in s], *job.script, h
    began = time.monotonic()
    try:
        status = await talk(h, c, states, f.seconds, late, now)
    except Exception as e:  # what the agent has left can make the next step impossible
        status = f"not done: {type(e).__name__}: {e}"
    finally:
        seconds = time.monotonic() - began
        await asyncio.to_thread(h.weigh)
        await h.close()
    await asyncio.to_thread(states.keep, "end")
    run = join(await asyncio.to_thread(h.logs))
    asked = report.lines(folder / "requests.jsonl")
    last = asked[-1] if asked else {}
    if last.get("cap"):
        status = "not done: it reached the cap"
    elif status != "done" and last.get("fault") and h.ended not in status:
        status = f"broken: the provider: {last['fault']}"
    elif status != "done" and last.get("refused"):
        status = f"not done: the provider refused a request: {last['refused']}"
    run.status, run.late, used = status, late, [r["usage"] for r in asked if r.get("usage")]
    count = lambda *kinds: sum(u[k] for u in used for k in kinds)
    row = job.row(
        id,
        status,
        new=count("input", "written"),
        cached=count("cached"),
        output=count("output"),
        cost=round(sum(r["cost"] for r in asked), 6),
        seconds=round(seconds, 1),
        steps=run.steps,
        memory=round(h.memory),
        agents=len(run.agents),
        requests=len(asked),
        uncounted=sum(r["status"] == 200 and not r["usage"] for r in asked),
    )
    (folder / "trace.json").write_text(json.dumps(run.dump()))
    row |= await asyncio.get_running_loop().run_in_executor(bench.judges, judge, c, run, folder, job.spec)
    shutil.rmtree(folder / "home", ignore_errors=True)
    if c.now >= set(c.outcomes) and not c.manners:  # nobody needs the files again, and a repository is large
        for p in work.iterdir():
            if p.name != ".lane":
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() and not p.is_symlink() else p.unlink()
    return row


def judge(c: Case, run: Run, folder: Path, spec: str) -> dict[str, Any]:
    """Ask every check. `why` has what speaks against those that do not hold."""
    out, work = {"outcome": {}, "manner": {}, "why": {}}, folder / "work"
    run.tests = {}
    run.shell = lambda command, seconds=60: (
        wall.shell(command, run.folder, c.at, seconds, binds=c.binds, path=c.path).stdout  # ty: ignore[invalid-argument-type]
    )
    for kind, checks in ("outcome", c.outcomes), ("manner", {} if spec.split()[0] == "pi" else c.manners):
        for what, check in checks.items():
            if INTERRUPTED.is_set():
                break
            with tempfile.TemporaryDirectory(dir=folder, prefix="then-") as then:
                run.states, run.folder, run.until = States(folder / "states.git", work), work, "end"
                try:
                    if what in c.now:
                        run.folder, run.until = Path(then) / "work", what
                        if run.states.git("tag", "-l", run.states.ref(what)):
                            run.states.checkout(what, run.folder)
                    against = check(run) if run.until == "end" or run.folder.exists() else "not reached"
                except Exception as e:
                    against = f"the check itself failed: {type(e).__name__}: {e}"
            if what in run.late:
                against = "\n".join(filter(None, (run.late[what], against and report.excerpt(against))))
            out[kind][what] = not against
            if against:
                out["why"][what] = report.excerpt(against)
    return out | ({"tests": run.tests} if c.tasks else {})


# -- all runs --------------------------------------------------------------------------------------------------------


def copy(spec: str, out: Path) -> tuple[str | None, str]:
    """The code under test as it is now, so that editing it changes nothing here. Returns the folder with it and a hash; none for pi."""
    name = shlex.split(spec)[0]
    if name == "pi":
        return None, subprocess.run(
            ["pi", "--version"], capture_output=True, text=True
        ).stdout.strip() if shutil.which("pi") else ""
    src = (
        Path(lane.__file__).parent
        if name == "lane"
        else next(
            (p for p in (Path(name) / "src/lane", Path(name) / "lane") if (p / "embed.py").exists()), None
        )
    )
    if src is None:
        raise SystemExit(f"--with {name}: that is neither lane, nor pi, nor a folder with the source of lane")
    to = out / "code" / hashlib.sha1(str(src.resolve()).encode()).hexdigest()[:8]
    if not to.exists():
        shutil.copytree(
            src,
            to / "lane",
            ignore=lambda d, names: [
                n for n in names if n == "__pycache__" or n == "bench" and Path(d) == src
            ],
        )
        subprocess.run([sys.executable, "-m", "compileall", "-q", str(to)], check=True)
    return str(to), hashlib.sha1(b"".join(p.read_bytes() for p in sorted(to.rglob("*.py")))).hexdigest()[:7]


def load(names: Sequence[str]) -> tuple[list[str], list[str]]:
    """The chosen cases. A name may be a file with cases or a folder with a tasks.json; those are loaded first."""
    from . import cases, repo

    is_file = lambda n: (Path(n) / "tasks.json").is_file() or n.endswith(".py") and Path(n).is_file()
    before, files, wanted = (
        dict(CASES),
        [n for n in names if is_file(n)],
        [n for n in names if not is_file(n)],
    )
    CASES.clear()
    for n in files:
        p = Path(n)
        if p.is_dir():
            repo.load(p / "tasks.json")
        else:
            spec = importlib.util.spec_from_file_location(p.stem, p)
            try:
                spec.loader.exec_module(importlib.util.module_from_spec(spec))  # ty: ignore[invalid-argument-type]
            except SyntaxError as e:
                raise SystemExit(f"{n}: {e}") from None
    own: list[str] = list(CASES)
    cases.load()
    CASES.update({n: f for n, f in before.items() if n not in CASES})
    match = lambda n, w: any(fnmatch.fnmatchcase(x, w) for x in (n, *n.split(".", 1)))
    if bad := [w for w in wanted if not any(match(n, w) for n in CASES)]:
        raise SystemExit(f"no case, area or file with cases {', '.join(bad)}; `lane bench` lists them")
    return [n for n in CASES if any(match(n, w) for w in wanted)] if wanted else own, [
        str(Path(f).resolve()) for f in files
    ]


class Bench:
    """A result that is being made: its folder, and a row for each run as soon as it is done."""

    def __init__(
        self, out: Path, about: dict[str, Any], most: int | None = None, shown: int = 0
    ) -> None:  # shown: so many runs that are alike make a line while it goes on
        self.out, self.about = out, about
        self.rows: list[Row] = []
        self.places, self.shown = wall.Places(most), shown
        self.judges = ThreadPoolExecutor(os.cpu_count())  # hidden tests need a processor each

    def plan(self, jobs: list[Job]) -> list[Job]:
        self.about["runs"] = self.about.get("runs", 0) + len(jobs)
        (self.out / "about.json").write_text(json.dumps(self.about, indent=1))
        return jobs

    def add(self, row: Row) -> None:
        self.rows.append(row)
        with open(self.out / "results.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")
        alike = [r for r in self.rows if all(r[k] == row[k] for k in report.GROUP)]
        if len(alike) == self.shown and row["model"]:
            print(
                f"{sum(report.ran(r) and report.held(r, 'outcome') for r in alike)}/{len(alike)}  {row['case']}  {row['with']} {row['model']} {row['think']}",
                flush=True,
            )

    async def all(self, jobs: list[Job], socket: str, provider: Scripted | None = None) -> list[Row]:
        """Every job as soon as there is memory for it."""

        async def one(job: Job) -> Row:
            id = secrets.token_hex(3)
            async with self.places.place(job.case, CASES[job.case].memory) as now:
                try:
                    row = await attempt(id, job, self, socket, now, provider)
                except Exception as e:  # one run must not end the others
                    row = job.row(id, f"not done: {type(e).__name__}: {e}")
            self.add(row)
            return row

        try:
            return await asyncio.gather(*(one(j) for j in jobs))
        except asyncio.CancelledError:
            INTERRUPTED.set()
            raise


async def measured(bench: Bench, jobs: list[Job], socket: str, provider: Scripted) -> None:
    """Cases that measure run one after the other, with the scripted model."""
    for job in jobs:
        id = secrets.token_hex(3)
        folder = bench.out / id
        (folder / "work").mkdir(parents=True)
        h = harness(job.spec, job.code).prepare(id, None, folder, job.model, job.number, "medium", socket)
        h.provider = provider
        try:
            numbers, status = await asyncio.to_thread(CASES[job.case], h), "done"
        except Exception as e:
            numbers, status = {}, f"broken: {type(e).__name__}: {e}"
        finally:
            await h.close()
        bench.add({**job.row(id, status), "model": "", "think": "", "numbers": numbers})
        shutil.rmtree(folder, ignore_errors=True)


async def self_test(
    bench: Bench,
    names: list[str],
    specs: Collection[tuple[str, str | None]],
    socket: str,
    models: list[dict[str, Any]],
    provider: Scripted,
) -> bool:
    """Every case against its own scripted answers. True if the cases judge rightly."""

    async def one(name: str) -> bool:
        with tempfile.TemporaryDirectory(dir=bench.out) as d:
            (work := Path(d) / "work").mkdir()
            c = await asyncio.to_thread(Case, CASES[name], work, random.Random(f"{name} 0"))
        idle = "nothing done"
        jobs: list[tuple[str | None, Job]] = []
        for spec, code in specs:
            for way, steps, agents in [
                (idle, ["Done."] * 40, {}),
                *((None, *w) for w in c.good_ways),
                *c.bad_ways,
            ]:
                if code or not (
                    CASES[name].only
                    or way in c.manners
                    or any(isinstance(s, dict) and "python" in s for s in steps)
                ):  # for pi only what it can do
                    jobs.append((way, Job(name, spec, models[0], 0, "medium", 0, (steps, agents), code)))
        wrong = [f"no bad way for {m!r}" for m in c.manners if m not in [w[0] for w in c.bad_ways]] + (
            [] if c.good_ways else ["no good way"]
        )
        for (way, _), row in zip(jobs, await bench.all([j for _, j in jobs], socket, provider), strict=True):
            missed = [w for k in ("outcome", "manner") for w, ok in row[k].items() if not ok]
            if way == idle and row["status"] == "done":
                wrong += (
                    [f"the outcome holds although nothing was done ({row['id']})"]
                    if (any if c.tasks else all)(row["outcome"].values())
                    else []
                )
            elif row["status"] != "done" or missed != ([way] if way else []):
                said = "; ".join(f"{w}: {row['why'][w]}" for w in missed) or "nothing"
                wrong.append(
                    f"{f'the bad way for {way!r}' if way else 'the good way'} ({row['id']}, {row['status']}) missed: {said}"
                )
        print(f"{'WRONG' if wrong else 'ok   '} {name}" + "".join(f"\n      {x}" for x in wrong), flush=True)
        return not wrong

    return all(await asyncio.gather(*map(one, names)))


def start(a: argparse.Namespace) -> int:
    """Run what the command line says."""
    names, files = load(a.cases)
    levels, specs = a.think.split(","), list(dict.fromkeys(a.specs.split(",")))
    if bad := [x for x in levels if x not in LEVELS]:
        raise SystemExit(f"-t {bad[0]}: use some of {', '.join(LEVELS)}")
    more = {s: harness(s, None).text for s in specs}
    pi = [s for s in specs if shlex.split(s)[0] == "pi"]
    chosen = [(n, s) for n in names for s in specs if not (s in pi and CASES[n].only)]
    if a.n < 1 or not chosen:
        raise SystemExit(
            "there is nothing to run"
            + (": these cases are only about lane" if names and pi and a.n > 0 else "")
        )
    if pi and (only := sum(bool(CASES[n].only) for n in names)):
        print(f"{only} of {len(names)} cases are only about lane; pi is not asked")
    out = (Path(a.out) if a.out else HERE / time.strftime("%m%d-%H%M%S")).absolute()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    try:
        (out / ".gitignore").write_text("*\n")
        codes = {s: copy(s, out) for s in specs}
        with tempfile.TemporaryDirectory(dir=out) as d:
            wall.check(
                next((code for code, _ in codes.values() if code), str(Path(lane.__file__).parents[1])),
                Path(d) / "wall",
            )
        about = {
            "began": time.strftime("%F %T"),
            "command": shlex.join(sys.argv[1:]),
            "files": files,
            "with": {s: {"version": v, "more text": more[s]} for s, (_, v) in codes.items()},
            "computer": wall.about(),
        }
        bench = Bench(out, about, a.at_once, 0 if a.scripted else a.n)
        print(f"{out}  the wall holds", flush=True)
        good = go(a, bench, chosen, levels, {s: code for s, (code, _) in codes.items()})
    except BaseException:
        if not (out / "results.jsonl").exists():
            shutil.rmtree(out, ignore_errors=True)
        raise
    if rows := [r for r in bench.rows if not (a.scripted and r["model"])]:
        print(report.summary(rows, out))
        label = report.short(specs)
        for other in specs[1:]:
            print(
                "\n"
                + report.compare(
                    *((label[s], [r for r in rows if r["with"] == s]) for s in (specs[0], other))
                )
            )
        print(f"\n{out}")
    return int(not good or not a.scripted and any(not report.held(r, "outcome") for r in rows))


def go(
    a: argparse.Namespace,
    bench: Bench,
    chosen: list[tuple[str, str]],
    levels: list[str],
    codes: dict[str, str | None],
) -> bool:
    """The runs. False if it was interrupted or, with --scripted, if a case is wrong."""
    speed, talks, good = (
        [x for x in chosen if CASES[x[0]].measure],
        [x for x in chosen if not CASES[x[0]].measure],
        True,
    )
    try:
        if speed or a.scripted:
            provider = Scripted()
            with (
                tempfile.TemporaryDirectory(prefix="lane-bench-") as d,
                relay(bench.out, [SCRIPTED], None, provider.home(d, "/{run}")) as (socket, models),
            ):
                asyncio.run(
                    measured(
                        bench,
                        bench.plan(
                            [
                                Job(n, s, models[0], 0, "", i, code=codes[s])
                                for i in range(a.n)
                                for n, s in speed
                            ]
                        ),
                        socket,
                        provider,
                    )
                )
                if a.scripted and talks:
                    good = asyncio.run(
                        self_test(
                            bench,
                            list(dict.fromkeys(n for n, _ in talks)),
                            codes.items(),
                            socket,
                            models,
                            provider,
                        )
                    )
            provider.close()
        if talks and not a.scripted:
            with relay(bench.out, a.model.split(",") if a.model else [None], a.cap) as (socket, models):
                kinds = [
                    (i, m, t)
                    for i, m in enumerate(models)
                    for t in dict.fromkeys(common.level(m["model"], x) for x in levels)
                ]
                if missing := {x for m in models for x in levels if common.level(m["model"], x) != x}:
                    print(
                        f"not every model has the level {', '.join(sorted(missing))}; the nearest one is used"
                    )
                jobs = bench.plan(
                    [
                        Job(n, s, m, i, t, seed, code=codes[s])
                        for i, m, t in kinds
                        for seed in range(a.n)
                        for n, s in talks
                    ]
                )
                print(f"{len(jobs)} runs", flush=True)
                asyncio.run(bench.all(jobs, socket))
    except KeyboardInterrupt:
        good = False
        print("interrupted; what was done until now:")
    return good


def again(folder: Path) -> list[Row]:
    """Ask the checks as they are now, about the runs of a result."""
    about, rows = json.loads((folder / "about.json").read_text()), report.lines(folder / "results.jsonl")
    load(about["files"])
    from . import cases

    cases.load()
    for row in rows:
        here = folder / row["id"]
        if row["case"] not in CASES or CASES[row["case"]].measure or not (here / "trace.json").exists():
            continue
        with tempfile.TemporaryDirectory(dir=here, prefix="then-") as d:
            (work := Path(d) / "work").mkdir()
            c = Case(CASES[row["case"]], work, random.Random(f"{row['case']} {row['seed']}"))
            run = Run.load(json.loads((here / "trace.json").read_text()))
            was = {**row["outcome"], **row["manner"]}
            row |= judge(c, run, here, row["with"])
        for what, holds in {**row["outcome"], **row["manner"]}.items():
            if holds != was.get(what):
                print(
                    f"{row['id']} {row['case']} · {what}: {'holds now' if holds else 'does not hold any more: ' + row['why'][what]}"
                )
    done = {r["id"] for r in rows}
    rows += [
        r for r in report.lines(folder / "results.jsonl") if r["id"] not in done
    ]  # it may still be going on
    (folder / "results.new").write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.replace(folder / "results.new", folder / "results.jsonl")
    return rows


def find(name: str) -> tuple[Path, str | None]:
    """(folder, id or None) of a result or of a run; the last result if there is no name."""
    if not name:
        found = sorted(HERE.glob("*/results.jsonl"), key=lambda p: p.stat().st_mtime)[-1:]
    else:
        begins = sorted(p for p in HERE.glob("*") if p.name.startswith(name))[-1:]
        found = [
            p / "results.jsonl" for p in (Path(name), HERE / name, *begins) if (p / "results.jsonl").exists()
        ]
        for p in (
            [Path(name), *HERE.glob(f"*/{name}"), *HERE.glob(name.replace("/", "*/"))] if not found else []
        ):
            if (p / "trace.json").exists():
                return p.resolve().parent, p.name
    if not found:
        raise SystemExit(f"there is no result or run {name or 'yet'}")
    return found[0].resolve().parent, None


def side(name: str) -> tuple[str, list[Row]]:
    """(name, rows) for compare: RESULT, or RESULT:WORD for its runs with that variant, model or level."""
    path, _, only = name.partition(":")
    folder, _ = find(path)
    rows = report.lines(folder / "results.jsonl")
    variants, models = (report.short({r[k] for r in rows}) for k in ("with", "model"))
    words = lambda r: (
        {
            r["with"],
            variants[r["with"]],
            r["model"],
            models[r["model"]],
            r["model"].partition("/")[2],
            r["think"],
        }
        - {""}
    )
    some = [r for r in rows if not only or only in words(r)]
    if not some:
        raise SystemExit(
            f"{name}: there are no such runs; it has {', '.join(sorted(set().union(*map(words, rows))))}"
        )
    return name + (
        f" (only {len(rows)} of {n} runs were done)" if len(rows) < (n := report.planned(folder)) else ""
    ), some


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(errors="backslashreplace")  # an agent can write half a letter
    what, rest = (
        (argv[0], argv[1:]) if argv[:1] and argv[0] in ("show", "compare", "judge", "usage") else ("", argv)
    )
    p = argparse.ArgumentParser(
        prog=f"lane bench {what}".strip(),
        description={
            "": "How well does a model work with lane? Runs cases and says what came out. Without a case it lists them.",
            "show": "A result, or one run step by step.",
            "compare": "Is the second result better than the first? RESULT:pi takes only the runs with pi.",
            "judge": "Ask the checks again as they are now, without a model.",
            "usage": "How agents used lane: from results, or from a folder .lane/s.",
        }[what],
        epilog=""
        if what
        else "With a result: lane bench show [RESULT[/RUN]], compare OLD NEW, judge RESULT, usage RESULT. Example: lane bench 'edits.*' -t medium,high --with lane,pi",
    )
    if what == "compare":
        p.add_argument("old"), p.add_argument("new")
    elif what:
        p.add_argument("names", nargs="*" if what != "usage" else "+", metavar="RESULT")
    else:
        p.add_argument(
            "cases",
            nargs="*",
            metavar="CASE",
            help="an area or a case (* is allowed), a file with your own, or a folder with a tasks.json",
        )
        p.add_argument("-m", dest="model", help="models, with commas between them; default: yours")
        p.add_argument(
            "-t", dest="think", default="medium,high,max", help="thinking levels (medium,high,max)"
        )
        p.add_argument("-n", type=int, default=3, help="runs of each combination (3)")
        p.add_argument(
            "--with",
            dest="specs",
            default="lane",
            metavar="WHAT",
            help='what is tested, with commas between: lane, a folder with another source of lane, "lane @extra.txt" (more text in its prompt), pi',
        )
        p.add_argument(
            "--at-once", type=int, help="most runs at once; default: as many as there is memory for"
        )
        p.add_argument("--cap", type=float, help="most dollars for one run")
        p.add_argument("--out", help="folder for the result; default: a new one in .lane/bench")
        p.add_argument(
            "--scripted",
            action="store_true",
            help="test the cases with their own scripted answers, without a model",
        )
    a = p.parse_args(rest)
    if not what and a.cases:
        return start(a)
    if not what:
        load([])
        print(
            "\n".join(f"{n:<34} {' '.join((f.__doc__ or '').split())}" for n, f in CASES.items())
            + "\n\nlane bench '*' runs all, lane bench edits an area; lane bench --help says more"
        )
    elif what == "compare":
        print(report.compare(side(a.old), side(a.new)))
    elif what == "usage":
        from . import usage

        print(usage.table(a.names, find))
    else:
        for name in a.names or [""]:
            folder, id = find(name)
            if what == "judge":
                again(folder)
            rows = report.lines(folder / "results.jsonl")
            print(
                report.show(folder / id, next(r for r in rows if r["id"] == id))
                if id
                else report.summary(rows, folder)
            )
    return 0
