"""The harnesses that can be tested, behind one interface: Lane and Pi. A new one needs start(), say(), got() and logs()."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import re
import shlex
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from lane.core import past
from lane.core.wire import BlockInfo, Request, SessionInfo, arguments

from .case import Call, Case, Note, Run
from .relay import KEY
from .report import lines as rows
from .wall import HOME, PORT, used, wall

if TYPE_CHECKING:
    from .run import Scripted

extra = functools.cache(
    lambda name: Path(name).read_text().strip()
)  # read once, so that all runs have the same


class Harness:
    """One agent program in its wall. `words`: what --with says after its name; `code`: the tree of lane under test."""

    ended = "it has ended"
    conf: Callable[[], None]  # of each harness, as got() is
    provider: Scripted  # for the cases that measure
    if TYPE_CHECKING:

        def got(self, m: dict[str, Any]) -> None: ...

    def __init__(self, words: Sequence[str] = (), code: str | None = None) -> None:
        self.code, self.text = code, "\n\n".join(extra(w[1:]) for w in words if w[0] == "@")
        self.words, self.options = words, [w for w in words if w[0] != "@"]

    def prepare(
        self,
        id: str,
        case: Case | None,
        folder: Path | str,
        model: dict[str, Any],
        number: int,
        think: str,
        relay: str,
    ) -> Self:
        """For one run: its folder has work/ and gets home/."""
        self.case, self.folder, self.model = case, Path(folder), model
        self.number, self.think, self.relay = number, think, relay
        self.home, self.memory = self.folder / "home", 0
        self.home.mkdir(exist_ok=True)
        self.providers = {
            "providers": {
                model["provider"]: {
                    "baseUrl": f"http://127.0.0.1:{PORT}/{id}/{number}",
                    "apiKey": KEY,
                    "models": [model["model"]],
                }
            }
        }
        self.conf()
        self.process: asyncio.subprocess.Process | None = None
        self.over = ""
        self.running: dict[str, str] = {}
        self.begun: list[str] = []
        return self

    def behind(
        self, command: Sequence[str], binds: Mapping[Any, str] | tuple[()] = (), **env: str
    ) -> list[str]:
        c, relay = self.case, {self.relay: "/run/relay"} if self.relay else {}
        binds = {
            **({self.code: "/opt/lane"} if self.code else {}),
            **relay,
            **(c.binds if c else {}),
            **dict(binds),
        }
        return wall(
            command,
            self.folder / "work",
            c.at if c else f"{HOME}/project",
            self.home,
            binds,
            c.path if c else (),
            PYTHONPATH="/opt/lane" if self.code else "",
            **env,
        )

    def put(self, name: str, value: dict[str, Any]) -> None:
        p = self.home / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value))

    async def open(self, *command: str, **env: str) -> None:
        """Start it as a program that takes and gives lines of JSON."""
        with open(self.folder / "stderr.txt", "ab") as err:
            self.process = await asyncio.create_subprocess_exec(
                *self.behind(command, **env),  # ty: ignore[invalid-argument-type]
                env={},
                stdin=-1,
                stdout=-1,
                stderr=err,
                start_new_session=True,
                limit=2**28,
            )
        self.over = ""
        # calls that run now, and all since the user has said something
        self.running = {}
        self.begun = []
        self.reader = asyncio.create_task(self.read(self.process))

    async def read(self, process: asyncio.subprocess.Process) -> None:
        async for line in process.stdout:  # ty: ignore[not-iterable]
            with contextlib.suppress(ValueError):
                self.got(json.loads(line))
        if not self.over:
            last = (self.folder / "stderr.txt").read_text(errors="replace").strip().splitlines()[-1:]
            self.over = f"not done: {self.ended}{': ' + last[0][:300] if last else ''}"

    def send(self, **m: object) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self.process.stdin.write(json.dumps(m).encode() + b"\n")

    async def close(self) -> None:
        """End it. What it has said is in its logs."""
        if self.process:
            self.over = self.over or "closed"
            with contextlib.suppress(OSError, RuntimeError):
                self.process.stdin.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), 15)
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()
            await self.reader
            self.process = None

    def weigh(self) -> float:
        """MiB that it uses now."""
        now = used(self.process.pid) if self.process else 0
        self.memory = max(self.memory, now)
        return now


class Lane(Harness):
    """lane, driven by the client protocol as the interface and lane.embed do it."""

    ended = "lane has ended"

    def conf(self) -> None:
        self.put(".config/lane/models.json", self.providers)
        self.put(
            ".config/lane/settings.json",
            {
                "python": [sys.executable],
                "defaultProvider": self.model["provider"],
                "defaultModel": self.model["model"]["id"],
                "defaultThinkingLevel": self.think,
                **(self.case.settings if self.case else {}),
                **dict(map(setting, self.options)),
            },
        )

    async def start(self) -> None:
        self.name: str | None = None
        self.sessions: dict[str, SessionInfo] = {}
        self.asked: int | None = None
        self.stopped: bool | None = False
        await self.open(sys.executable, "-P", "/run/inside.py", "lane")
        self.send(op="new", name="main", own=True, **({"instructions": self.text} if self.text else {}))
        while not self.name and not self.over:  # ty: ignore[redundant-condition]
            await asyncio.sleep(0.02)

    def say(self, text: str) -> None:
        self.asked, self.stopped = None, self.stopped and None  # None: it was, before
        self.begun = []
        command = text.startswith("/") and not text.startswith("/skill")
        self.send(op="command", session=self.name, line=text) if command else self.send(
            op="user", session=self.name, text=text
        )

    def stop(self) -> None:
        """End its turn, its agents and what runs beside it."""
        self.stopped = True
        self.send(op="stop", session=self.name, all=True)
        self.send(op="python", session=self.name, text="for j in [*me.jobs.values()]: j.stop()", quiet=True)

    def got(self, m: Request) -> None:
        op, me = m["op"], m.get("session") == self.name if m["op"] == "block" else False
        if op == "session":
            s = self.sessions[m["session"]["name"]] = m["session"]
            if s["name"] == self.name:
                if s["status"] == "failed" or s["status"] == "stopped" and self.stopped is False:
                    self.over = self.over or f"not done: {s.get('error') or s['status']}"
        elif op == "new":
            self.name = m["name"]
        elif op == "asked":
            self.asked = m["n"]
        elif op in ("refused", "over"):
            self.over = self.over or f"not done: {m.get('error') or self.ended}"
        elif me and m["block"]["kind"] == "tool":
            self.running.pop(m["block"]["id"], None)
            if m["block"].get("state") == "running":
                self.running[m["block"]["id"]] = args = str(m["block"].get("args"))
                self.begun.append(args)

    def rests(self, running: bool = False) -> bool:
        """Has it nothing more to do? running: it may rest while something it started goes on."""
        me = self.sessions.get(self.name)
        if self.stopped:
            return not me or me["status"] != "working"
        return bool(
            me
            and self.asked
            and me["heard"] >= self.asked
            and me["status"] in ("idle", "background")
            and (me["rests"] or running)
        )

    def logs(self) -> list[Run]:
        """The Runs of its sessions, one after the other."""
        return lane_runs(self.folder / "work/.lane/s")

    def script(self, step: dict[str, str]) -> dict[str, str]:
        return {"ipython": step["python"] if "python" in step else f"%%bash\n{step['shell']}"}

    interface = property(lambda self: [sys.executable, "-P", "-m", "lane.cli"])

    def once(self, task: str) -> list[str]:
        return [sys.executable, "-P", "-m", "lane.cli", "run", task]


def lane_runs(folder: Path | str) -> list[Run]:
    """The conversations in a .lane/s folder as Runs, subagents below those that started them."""
    folder = Path(folder)
    runs: dict[str, Run] = {}
    below: set[str] = set()
    old = {
        d.readlink().name for d in folder.glob("*") if d.is_symlink()
    }  # one that is open under another name than that of its folder
    for d in sorted(
        (p.parent for p in folder.glob("*/messages.jsonl") if p.parent.name not in old),
        key=lambda d: (len(d.name), d.name),
    ):
        runs[d.name] = lane_run(d)
    for name in runs:
        its = {b["name"]: b for b in rows(folder / name / "blocks.jsonl") if b.get("kind") == "agent"}
        for a in rows(folder / name / "agents.jsonl"):
            if a.get("moved"):  # it has another parent now, whose file goes on
                its.pop(a["name"], None)
            elif a.get("name"):
                its[a["name"]] = {**its.get(a["name"], {}), **a}
        for n in its.keys() & runs.keys() - below:
            below.add(n)
            runs[name].agents.append(runs[n])
            runs[n].task = its[n].get("task") or ""
            runs[n].status = its[n].get("status") or runs[n].status
    return [r for n, r in runs.items() if n not in below and r.log]


def lane_run(d: Path) -> Run:
    """One conversation from its logs."""
    blocks: list[BlockInfo] = list(past.blocks(rows(d / "blocks.jsonl"))[1].values())
    tools = [b for b in blocks if b.get("kind") == "tool" and b.get("by") != "user"]
    run, first, times = Run(d.name), True, [b["time"] for b in blocks if b.get("time")]
    calls: dict[str, Call] = {}
    for m in rows(d / "messages.jsonl"):
        role, text = m.get("role"), m.get("content") or ""
        if role == "system":
            run.prompt = len(text)
        elif role == "assistant":
            run.steps += 1
            run.log += [
                Note(run.steps, k, t)
                for k, t in (("thought", m.get("reasoning_content")), ("said", text))
                if t
            ]
            for c in m.get("tool_calls") or []:
                try:
                    args = arguments(c["arguments"])
                except ValueError:
                    args = {}
                b = next((b for b in tools if b["args"] == args), {})
                tools = [x for x in tools if x is not b]
                calls[c["id"]] = call = Call(
                    run.steps,
                    "python" if c["name"] == "ipython" else c["name"],
                    str(args.pop("code", args.pop("script", "")) or c["arguments"]),
                    b.get("output") or "",
                    b.get("seconds") or 0.0,
                    args=args,
                )
                run.log.append(call)
        elif role == "tool" and (call := calls.get(m["tool_call_id"])):
            call.output = call.output or text
            call.background = " in the background as me.jobs[" in call.output[-300:]
            call.error = error(call)
        elif role == "user":
            run.thinking = m.get("thinking") or run.thinking
            said = m.get("said")
            run.log += (
                [Note(run.steps, "user", said if isinstance(said, str) else text)] if said or first else []
            )
            run.log += (
                [Note(run.steps, "heard", text)] if isinstance(said, str) or not said and not first else []
            )
            first = False
    seconds = [b["time"] + int(b.get("seconds") or 0) for b in blocks if b.get("time")]
    run.began, run.ended = (min(times), max(seconds)) if times else (0.0, 0.0)
    return run


def error(call: Call) -> str:
    """The line that says what went wrong in a call, "" if nothing did."""
    if m := re.search(
        r"\[((?:exit -?\d+( before the pipe)?)|stopped after [^]\n]*)\]\s*$", call.output[-80:]
    ):
        return m[1]
    m = re.search(
        r"^(?:  .*:\d+ in .*|  File \".*|\[tool failed\])\n(?:.*\n)*?((?:\w+\.)*\w*(?:Error|Exception|Interrupt|Exit)\b.*)",
        call.output,
        re.M,
    )
    return m[1] if m else ""


class Pi(Harness):
    """pi (github.com/earendil-works/pi) in its RPC mode. What follows its name in --with are options of its own."""

    ended = "pi has ended"

    def conf(self) -> None:
        if not shutil.which("pi"):
            raise SystemExit("--with pi: there is no pi in your PATH")
        self.put(".pi/agent/models.json", self.providers)
        self.args = [
            "pi",
            "--provider",
            self.model["provider"],
            "--model",
            self.model["model"]["id"],
            "--thinking",
            self.think or "off",
            *self.options,
            *(["--append-system-prompt", self.text] if self.text else []),
        ]

    env = {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}

    async def start(self) -> None:
        self.busy, self.failed = False, ""
        await self.open(
            sys.executable, "-P", "/run/inside.py", *self.args, "--mode", "rpc", "--approve", **self.env
        )

    def say(self, text: str) -> None:
        self.send(type="steer" if self.busy else "prompt", message=text)
        self.busy, self.begun = True, []

    def stop(self) -> None:
        self.send(type="abort")

    def got(self, m: dict[str, Any]) -> None:
        kind = m.get("type")
        if kind == "response" and m.get("command") in ("prompt", "steer") and not m.get("success"):
            self.over = f"not done: {m.get('error')}"
        elif kind == "message_end" and m["message"].get("role") == "assistant":
            self.failed = (
                m["message"].get("stopReason") == "error" and f"not done: {m['message'].get('errorMessage')}"
            )
        elif (
            kind == "agent_settled"
            or kind == "response"
            and (m.get("data") or {}).get("disposition") == "handled"
        ):
            self.busy, self.over = False, self.over or self.failed  # it has given up
        elif kind == "tool_execution_start":
            self.running[m["toolCallId"]] = args = str(m.get("args"))
            self.begun.append(args)
        elif kind == "tool_execution_end":
            self.running.pop(m["toolCallId"], None)
        elif kind == "extension_ui_request" and m["method"] in ("select", "confirm", "input", "editor"):
            self.send(type="extension_ui_response", id=m["id"], cancelled=True)

    def rests(self, running: bool = False) -> bool:
        return not self.busy

    def logs(self) -> list[Run]:
        return pi_runs(self.home / ".pi/agent/sessions")

    def script(self, step: dict[str, str]) -> dict[str, dict[str, str]]:
        return {
            "bash": {
                "command": step["shell"] if "shell" in step else f"python3 - <<'STEP'\n{step['python']}\nSTEP"
            }
        }

    interface = property(lambda self: self.args)

    def once(self, task: str) -> list[str]:
        return [*self.args, "-p", "--no-session", task]


def pi_runs(folder: Path | str) -> list[Run]:
    return [pi_run(f) for f in sorted(Path(folder).rglob("*.jsonl"))]


def pi_run(file: Path) -> Run:
    """One conversation from pi's session file."""
    run = Run(file.stem)
    calls: dict[str, Call] = {}
    times: list[float] = []
    text = lambda c: c if isinstance(c, str) else "".join(b.get("text", "") for b in c or [])
    for row in rows(file):
        m = row.get("message") or {}
        role = m.get("role")
        times += [m["timestamp"] / 1000] if isinstance(m.get("timestamp"), int | float) else []
        if role == "assistant":
            run.steps += 1
            for b in m["content"]:
                if b["type"] == "toolCall":
                    args: dict[str, Any] = dict(b.get("arguments") or {})
                    code = (
                        args.pop("command", None)
                        if b["name"] == "bash"
                        else json.dumps(args, ensure_ascii=False)
                    )
                    calls[b["id"]] = call = Call(run.steps, b["name"], code or "", args=args)
                    call.seconds = -(m.get("timestamp") or 0) / 1000
                    run.log.append(call)
                elif t := b.get("thinking") or b.get("text"):
                    run.log.append(Note(run.steps, "thought" if b["type"] == "thinking" else "said", t))
        elif role == "toolResult" and (call := calls.get(m["toolCallId"])):
            call.output, call.error = text(m["content"]), "failed" if m.get("isError") else ""
            call.seconds = max(0.0, call.seconds + (m.get("timestamp") or 0) / 1000)
        elif role == "system":
            run.prompt = len(json.dumps(m))
        elif role == "user":
            run.log.append(Note(run.steps, "user", text(m["content"])))
        elif row.get("type") == "compaction":
            run.log.append(Note(run.steps, "heard", f"[shortened]\n{row.get('summary')}"))
    run.began, run.ended = (min(times), max(times)) if times else (0.0, 0.0)
    return run


def join(runs: list[Run]) -> Run:
    """Several sessions of a case as one Run."""
    out = Run("main")
    for r in runs:
        for x in r.log:
            x.step += out.steps
        out.log += r.log
        out.agents += r.agents
        out.steps += r.steps
        out.prompt, out.thinking = out.prompt or r.prompt, out.thinking or r.thinking
    out.began, out.ended = (
        min((r.began for r in runs), default=0.0),
        max((r.ended for r in runs), default=0.0),
    )
    return out


def setting(word: str) -> tuple[str, Any]:
    """maxAgents=4 as (name, value). What is not JSON is a text."""
    name, _, value = word.partition("=")
    try:
        return name, json.loads(value)
    except ValueError:
        return name, value


def harness(spec: str, code: str | None) -> Lane | Pi:
    """What --with names: lane, a folder with lane's source, or pi; then words for it. code: the copy of that lane."""
    name, *words = shlex.split(spec) or [""]
    if not name:
        raise SystemExit("--with: a name is missing between the commas")
    if name != "pi" and (bad := [w for w in words if w[0] != "@" and "=" not in w]):
        raise SystemExit(f"--with {spec}: {bad[0]} is neither @FILE nor a setting such as maxAgents=4")
    return (Pi if name == "pi" else Lane)(words, None if name == "pi" else code)
