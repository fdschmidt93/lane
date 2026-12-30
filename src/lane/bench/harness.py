"""The harnesses that can be tested, behind one interface: Lane and Pi. A new one needs start(), say(), got() and logs()."""
import asyncio
import contextlib
import functools
import json
import re
import shlex
import shutil
import sys
import time
from pathlib import Path

from lane.core import past

from .case import Call, Note, Run
from .relay import KEY
from .report import lines as rows
from .wall import HOME, PORT, used, wall


extra = functools.cache(lambda name: Path(name).read_text().strip())  # read once, so that all runs have the same


class Harness:
    """One agent program in its wall. `words`: what --with says after its name; `code`: the tree of lane under test."""
    ended = "it has ended"

    def __init__(self, words=(), code=None):
        self.code, self.text = code, "\n\n".join(extra(w[1:]) for w in words if w[0] == "@")
        self.words, self.options = words, [w for w in words if w[0] != "@"]

    def prepare(self, id, case, folder, model, number, think, relay):
        """For one run: its folder has work/ and gets home/."""
        self.case, self.folder, self.model, self.number, self.think, self.relay = case, Path(folder), model, number, think, relay
        self.home, self.memory = self.folder / "home", 0
        self.home.mkdir(exist_ok=True)
        self.providers = {"providers": {model["provider"]: {"baseUrl": f"http://127.0.0.1:{PORT}/{id}/{number}", "apiKey": KEY, "models": [model["model"]]}}}
        self.conf()
        self.process, self.over, self.running, self.begun = None, "", {}, []
        return self

    def behind(self, command, binds=(), **env):
        c, relay = self.case, {self.relay: "/run/relay"} if self.relay else {}
        binds = {**({self.code: "/opt/lane"} if self.code else {}), **relay, **(c.binds if c else {}), **dict(binds)}
        return wall(command, self.folder / "work", c.at if c else f"{HOME}/project", self.home, binds, c.path if c else (), PYTHONPATH="/opt/lane" if self.code else "", **env)

    def put(self, name, value):
        p = self.home / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value))

    async def open(self, *command, **env):
        """Start it as a program that takes and gives lines of JSON."""
        with open(self.folder / "stderr.txt", "ab") as err:
            self.process = await asyncio.create_subprocess_exec(*self.behind(command, **env), env={}, stdin=-1, stdout=-1, stderr=err, start_new_session=True, limit=2**28)
        self.over, self.running, self.begun = "", {}, []  # calls that run now, and all since the user has said something
        self.reader = asyncio.create_task(self.read(self.process))

    async def read(self, process):
        async for line in process.stdout:
            with contextlib.suppress(ValueError):
                self.got(json.loads(line))
        if not self.over:
            last = (self.folder / "stderr.txt").read_text(errors="replace").strip().splitlines()[-1:]
            self.over = f"not done: {self.ended}{': ' + last[0][:300] if last else ''}"

    def send(self, **m):
        with contextlib.suppress(OSError, RuntimeError):
            self.process.stdin.write(json.dumps(m).encode() + b"\n")

    async def close(self):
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

    def weigh(self):
        """MiB that it uses now."""
        now = used(self.process.pid) if self.process else 0
        self.memory = max(self.memory, now)
        return now


class Lane(Harness):
    """lane, driven by the client protocol as the interface and lane.embed do it."""
    ended = "lane has ended"

    def conf(self):
        self.put(".config/lane/models.json", self.providers)
        self.put(".config/lane/settings.json", {
            "python": [sys.executable], "defaultProvider": self.model["provider"], "defaultModel": self.model["model"]["id"],
            "defaultThinkingLevel": self.think, **(self.case.settings if self.case else {}), **dict(map(setting, self.options))})

    async def start(self):
        self.name, self.sessions, self.worked, self.waited, self.still, self.stopped = None, {}, False, False, None, False
        await self.open(sys.executable, "-P", "/run/inside.py", "lane")
        self.send(op="new", name="main", own=True, **({"instructions": self.text} if self.text else {}))
        while not self.name and not self.over:
            await asyncio.sleep(0.02)

    def say(self, text):
        self.worked, self.waited, self.still, self.stopped = False, False, None, self.stopped and None  # None: it was, before
        self.begun = []
        command = text.startswith("/") and not text.startswith("/skill")
        self.send(op="command", session=self.name, line=text) if command else self.send(op="user", session=self.name, text=text)

    def stop(self):
        """End its turn, its agents and what runs beside it."""
        self.stopped = True
        self.send(op="stop", session=self.name, all=True)
        self.send(op="python", session=self.name, text="for j in [*me.jobs.values()]: j.stop()", quiet=True)

    def happened(self):
        """Something has changed that may wake it."""
        self.waited = True

    def got(self, m):
        op, me = m["op"], m.get("session") == self.name if m["op"] == "block" else False
        if op == "session":
            s = self.sessions[m["session"]["name"]] = m["session"]
            if s["name"] == self.name:
                self.worked = self.worked or s["status"] == "working"
                self.waited = self.waited or bool(s["waiting"])
                self.still = (self.still or time.monotonic()) if s["status"] == "idle" else None
                if s["status"] == "failed" or s["status"] == "stopped" and self.stopped is False:
                    self.over = self.over or f"not done: {s.get('error') or s['status']}"
        elif op == "new":
            self.name = m["name"]
        elif op in ("refused", "over"):
            self.over = self.over or f"not done: {m.get('error') or self.ended}"
        elif me and m["block"]["kind"] == "notice" and m["block"].get("state") != "running":
            self.worked = True  # a command is done
        elif me and m["block"]["kind"] == "tool":
            self.running.pop(m["block"]["id"], None)
            if m["block"].get("state") == "running":
                self.running[m["block"]["id"]] = args = str(m["block"].get("args"))
                self.begun.append(args)

    def rests(self, running=False):
        """Has it nothing more to do? running: it may rest while something it started goes on."""
        me = self.sessions.get(self.name)
        if self.stopped:
            return not me or me["status"] != "working"
        if not me or not self.worked or me["status"] != "idle" or me["waiting"] and not running:
            return False
        return not self.waited or time.monotonic() - (self.still or time.monotonic()) >= 1  # news of a job that ended may start another turn in a moment

    def logs(self):
        """The Runs of its sessions, one after the other."""
        return lane_runs(self.folder / "work/.lane/s")

    def script(self, step):
        return {"name": "ipython", "arguments": {"code": step["python"] if "python" in step else f"%%bash\n{step['shell']}"}}

    interface = property(lambda self: [sys.executable, "-P", "-m", "lane.cli"])

    def once(self, task):
        return [sys.executable, "-P", "-m", "lane.cli", "run", task]


def lane_runs(folder):
    """The conversations in a .lane/s folder as Runs, subagents below those that started them."""
    folder, runs, below = Path(folder), {}, set()
    for d in sorted((p.parent for p in folder.glob("*/messages.jsonl")), key=lambda d: (len(d.name), d.name)):
        runs[d.name] = lane_run(d)
    for name in runs:
        for a in {a["name"]: a for b in rows(folder / name / "blocks.jsonl") if b.get("kind") == "agent" for a in [b]}.values():
            if a["name"] in runs and a["name"] not in below:
                below.add(a["name"])
                runs[name].agents.append(runs[a["name"]])
                runs[a["name"]].task = a.get("task") or ""
        for a in rows(folder / name / "agents.jsonl"):
            if a.get("name") in below:
                runs[a["name"]].status = a.get("status") or runs[a["name"]].status
    return [r for n, r in runs.items() if n not in below and r.log]


def lane_run(d):
    """One conversation from its logs."""
    blocks = list(past.blocks(rows(d / "blocks.jsonl"))[1].values())
    tools = [b for b in blocks if b.get("kind") == "tool" and b.get("by") != "user"]
    run, calls, first, times = Run(d.name), {}, True, [b["time"] for b in blocks if b.get("time")]
    for m in rows(d / "messages.jsonl"):
        role, text = m.get("role"), m.get("content") or ""
        if role == "system":
            run.prompt = len(text)
        elif role == "assistant":
            run.steps += 1
            run.log += [Note(run.steps, k, t) for k, t in (("thought", m.get("reasoning_content")), ("said", text)) if t]
            for c in m.get("tool_calls") or []:
                try:
                    args = json.loads(c["arguments"] or "{}")
                    args = args if isinstance(args, dict) else {}
                except ValueError:
                    args = {}
                b = next((b for b in tools if b["args"] == args), {})
                tools = [x for x in tools if x is not b]
                calls[c["id"]] = call = Call(run.steps, "python" if c["name"] == "ipython" else c["name"], str(args.pop("code", args.pop("script", "")) or c["arguments"]), b.get("output") or "", b.get("seconds") or 0.0, args=args)
                run.log.append(call)
        elif role == "tool" and (call := calls.get(m["tool_call_id"])):
            call.output = call.output or text
            call.background = "[still running in the background as" in call.output[-300:]
            call.error = error(call)
        elif role == "user":
            run.thinking = m.get("thinking") or run.thinking
            said = m.get("said")
            run.log += [Note(run.steps, "user", said if isinstance(said, str) else text)] if said or first else []
            run.log += [Note(run.steps, "heard", text)] if isinstance(said, str) or not said and not first else []
            first = False
    seconds = [b["time"] + int(b.get("seconds") or 0) for b in blocks if b.get("time")]
    run.began, run.ended = (min(times), max(seconds)) if times else (0.0, 0.0)
    return run


def error(call):
    """The line that says what went wrong in a call, "" if nothing did."""
    if m := re.search(r"\[((?:exit -?\d+( before the pipe)?)|stopped after [^]\n]*)\]\s*$", call.output[-80:]):
        return m[1]
    m = re.search(r"^(?:  .*:\d+ in .*|  File \".*|\[tool failed\])\n(?:.*\n)*?((?:\w+\.)*\w*(?:Error|Exception|Interrupt|Exit)\b.*)", call.output, re.M)
    return m[1] if m else ""


class Pi(Harness):
    """pi (github.com/earendil-works/pi) in its RPC mode. What follows its name in --with are options of its own."""
    ended = "pi has ended"

    def conf(self):
        if not shutil.which("pi"):
            raise SystemExit("--with pi: there is no pi in your PATH")
        self.put(".pi/agent/models.json", self.providers)
        self.args = ["pi", "--provider", self.model["provider"], "--model", self.model["model"]["id"], "--thinking", self.think or "off", *self.options, *(["--append-system-prompt", self.text] if self.text else [])]

    env = {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}

    async def start(self):
        self.busy, self.failed = False, ""
        await self.open(sys.executable, "-P", "/run/inside.py", *self.args, "--mode", "rpc", "--approve", **self.env)

    def say(self, text):
        self.send(type="steer" if self.busy else "prompt", message=text)
        self.busy, self.begun = True, []

    def stop(self):
        self.send(type="abort")

    def happened(self):
        pass  # nothing wakes it

    def got(self, m):
        kind = m.get("type")
        if kind == "response" and m.get("command") in ("prompt", "steer") and not m.get("success"):
            self.over = f"not done: {m.get('error')}"
        elif kind == "message_end" and m["message"].get("role") == "assistant":
            self.failed = m["message"].get("stopReason") == "error" and f"not done: {m['message'].get('errorMessage')}"
        elif kind == "agent_settled" or kind == "response" and (m.get("data") or {}).get("disposition") == "handled":
            self.busy, self.over = False, self.over or self.failed  # it has given up
        elif kind == "tool_execution_start":
            self.running[m["toolCallId"]] = args = str(m.get("args"))
            self.begun.append(args)
        elif kind == "tool_execution_end":
            self.running.pop(m["toolCallId"], None)
        elif kind == "extension_ui_request" and m["method"] in ("select", "confirm", "input", "editor"):
            self.send(type="extension_ui_response", id=m["id"], cancelled=True)

    def rests(self, running=False):
        return not self.busy

    def logs(self):
        return pi_runs(self.home / ".pi/agent/sessions")

    def script(self, step):
        return {"name": "bash", "arguments": {"command": step["shell"] if "shell" in step else f"python3 - <<'STEP'\n{step['python']}\nSTEP"}}

    interface = property(lambda self: self.args)

    def once(self, task):
        return [*self.args, "-p", "--no-session", task]


def pi_runs(folder):
    return [pi_run(f) for f in sorted(Path(folder).rglob("*.jsonl"))]


def pi_run(file):
    """One conversation from pi's session file."""
    run, calls, times = Run(file.stem), {}, []
    text = lambda c: c if isinstance(c, str) else "".join(b.get("text", "") for b in c or [])
    for row in rows(file):
        m = row.get("message") or {}
        role = m.get("role")
        times += [m["timestamp"] / 1000] if isinstance(m.get("timestamp"), int | float) else []
        if role == "assistant":
            run.steps += 1
            for b in m["content"]:
                if b["type"] == "toolCall":
                    args = dict(b.get("arguments") or {})
                    code = args.pop("command", None) if b["name"] == "bash" else json.dumps(args, ensure_ascii=False)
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


def join(runs):
    """Several sessions of a case as one Run."""
    out = Run("main")
    for r in runs:
        for x in r.log:
            x.step += out.steps
        out.log += r.log
        out.agents += r.agents
        out.steps += r.steps
        out.prompt, out.thinking = out.prompt or r.prompt, out.thinking or r.thinking
    out.began, out.ended = min((r.began for r in runs), default=0.0), max((r.ended for r in runs), default=0.0)
    return out


def setting(word):
    """maxAgents=4 as (name, value). What is not JSON is a text."""
    name, _, value = word.partition("=")
    try:
        return name, json.loads(value)
    except ValueError:
        return name, value


def harness(spec, code):
    """What --with names: lane, a folder with lane's source, or pi; then words for it. code: the copy of that lane."""
    name, *words = shlex.split(spec) or [""]
    if not name:
        raise SystemExit("--with: a name is missing between the commas")
    if name != "pi" and (bad := [w for w in words if w[0] != "@" and "=" not in w]):
        raise SystemExit(f"--with {spec}: {bad[0]} is neither @FILE nor a setting such as maxAgents=4")
    return (Pi if name == "pi" else Lane)(words, None if name == "pi" else code)
