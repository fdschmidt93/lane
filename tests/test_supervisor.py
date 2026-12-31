"""The supervisor with real session processes, a scripted model and real clients on the socket."""
import asyncio
import contextlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import time
import types

import pytest
from conftest import reply

from lane.client import Client
from lane.core import config
from lane.core import supervisor as sv


LOAD = sv.Supervisor.load_models


class NoMcp:
    conns = {}

    def __init__(self, *a, **kw): pass
    def servers(self): return []
    def load(self): return {}, []
    offered = unsigned = servers
    async def start(self, tell=None): return []
    async def close(self): pass


class Ui:
    """A client on the socket."""

    @classmethod
    async def open(cls, sup, answers=True):
        self = cls()
        self.r, self.w = await asyncio.open_unix_connection(str(sup.socket), limit=2**26)
        self.got, self.auto, self.n = [], None, 0
        self.send("hello", answers=answers)
        self.task = asyncio.create_task(self.read())
        await until(lambda: self.of("state"))
        return self

    async def read(self):
        while line := await self.r.readline():
            m = json.loads(line)
            self.got.append(m)
            if m["op"] == "ask" and self.auto:
                self.send("answer", id=m["id"], answer=self.auto)

    def send(self, op, **kw):
        self.w.write((json.dumps({"op": op, **kw}) + "\n").encode())

    def of(self, op):
        return [m for m in self.got if m["op"] == op]

    async def ask(self, op, **kw):
        self.n += 1
        rid = self.n
        self.send(op, rid=rid, **kw)
        await until(lambda: [m for m in self.of("answer") if m.get("rid") == rid])
        return [m for m in self.of("answer") if m.get("rid") == rid][0]


async def until(test, timeout=15):
    end = time.time() + timeout
    while not test():
        assert time.time() < end, "timeout"
        await asyncio.sleep(0.02)


@pytest.fixture
async def start(tmp_path, monkeypatch):
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LANE_NO_DESKTOP", "1")
    monkeypatch.setattr(sv, "PING", 0.2)
    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", types.SimpleNamespace(McpHost=NoMcp))
    monkeypatch.setattr(sv.Supervisor, "load_models", lambda self: None)
    made, root = [], tmp_path / "project"
    root.mkdir()

    async def go(scripts=None, **settings):
        scripts = scripts or {}

        async def model(s, body, emit):
            steps = scripts.setdefault(s.name, [])
            step = steps.pop(0) if steps else "done"
            if callable(step):
                step = step(body)
            if asyncio.iscoroutine(step):
                step = await step
            if isinstance(step, str):
                emit("text", step)
            return reply(step)

        given = {"python": [sys.executable], **settings}
        sup = sv.Supervisor(root, given, ask_model=model, socket=tmp_path / f"{len(made)}.sock")
        await sup.start()
        made.append(sup)
        return sup

    yield go
    for sup in made:
        if not sup.over.is_set():
            await sup.close()


def texts(s, kind="text"):
    return [b.get("md") or b.get("text") for b in s.blocks.values() if b["kind"] == kind]


async def test_a_turn_reaches_the_client_and_the_log(start):
    sup = await start({"main": [{"python": "6*7"}, "it is 42"]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "it is 42" in texts(s))
    await until(lambda: s.status == "idle")
    assert [m["text"] for m in ui.of("delta")] == ["it is 42"]
    roles = [json.loads(x)["role"] for x in open(s.dir / "messages.jsonl")]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    late = await Ui.open(sup)
    assert "it is 42" in [b.get("md") for b in late.of("state")[0]["blocks"]["main"]]
    assert os.stat(sup.socket).st_mode & 0o077 == 0


async def test_an_event_from_before_the_process_runs_arrives(start):
    sup = await start({"main": ["ok"]})
    ui = await Ui.open(sup)
    sup.new()
    for x in "xyz":
        ui.send("event", session="main", event="ui.error", fields={"text": f"plugin {x} failed", "about": x})
    ui.send("event", session="main", event="ui.mended", fields={"about": "y"})
    ui.send("user", session="main", text="go")
    await until(lambda: "ok" in texts(sup.sessions["main"]))
    assert re.findall("plugin . failed", (sup.sessions["main"].dir / "messages.jsonl").read_text().split('"role": "user"')[1]) == ["plugin x failed", "plugin z failed"]


async def test_agents_run_report_and_wake_the_parent(start):
    sup = await start({
        "main": [{"python": "a = [agent(f'part {i}', name=f'p{i}') for i in range(3)]\na"}, "started", *["noted"] * 3],
        "p0": ["zero"], "p1": ["one"], "p2": ["two"],
    }, maxAgents=2)
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: len(sup.sessions) == 4 and all(x.status == "done" for x in sup.sessions.values() if x.parent), 25)
    assert {x.name: x.report for x in sup.sessions.values() if x.parent} == {"p0": "zero", "p1": "one", "p2": "two"}
    await until(lambda: all(w in (s.dir / "messages.jsonl").read_text() for w in ("zero", "one", "two")))
    assert len({x.proc.pid for x in sup.sessions.values()}) == 4


async def test_reports_you_waited_for_are_not_repeated(start):
    code = "ks = [agent(f'w{i}', name=f'w{i}') for i in range(3)]\nimport time; time.sleep(1.5)\n[k.wait(15) for k in ks]"
    sup = await start({"main": [{"python": code}, "ok"], **{f"w{i}": [f"report-{i}"] for i in range(3)}})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    await asyncio.sleep(0.5)
    log = (s.dir / "messages.jsonl").read_text()
    assert log.count("report-1") == 1 and s.status == "idle"


async def test_an_agent_waiting_for_its_job_is_not_done_yet(start):
    sup = await start({
        "main": [{"python": "agent('build it', name='kid')"}, "started", "thanks"],
        "kid": [{"bash": "sleep 1.5; echo built", "wait": 0.1}, "waiting for the build", "the build is fine"],
    })
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "thanks" in texts(s))
    assert sup.sessions["kid"].report == "the build is fine"
    assert "waiting for the build" not in (s.dir / "messages.jsonl").read_text()


async def test_message_to_a_sleeping_agent_brings_it_back(start):
    sup = await start({"main": [{"python": "a = agent('x', name='kid')\na.wait(15)"}, "ok"], "kid": ["first", "second"]}, idleAgentSeconds=0.1)
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    kid = sup.sessions["kid"]
    await until(lambda: kid.closing == "asleep" and kid.proc.returncode is not None)
    ui.send("python", text="a.tell('again')")
    await until(lambda: kid.report == "second")


async def test_killed_and_frozen_sessions_come_back(start):
    sup = await start(freezeSeconds=1)
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send("python", text="def f(): return 'kept'")
    await until(lambda: [b for b in s.blocks.values() if b["kind"] == "tool" and b["state"] == "done"])
    first = s.proc
    first.kill()
    await until(lambda: s.proc is not first and s.status == "idle")
    ui.send("python", text="for c in me.cells: c.run()\nf()")
    await until(lambda: [b for b in s.blocks.values() if b.get("output") == "'kept'"])
    assert any("variables, functions and timers from before are gone" in t for t in texts(s, "notice"))
    second = s.proc
    os.kill(second.pid, signal.SIGSTOP)  # as frozen as a long C call
    await until(lambda: s.proc is not second and s.status == "idle", 20)
    assert any("did not answer" in t for t in texts(s, "notice"))


async def test_a_session_that_cannot_start_does_not_loop(start):
    sup = await start(python=[shutil.which("false")])
    s = sup.new()
    await until(lambda: s.status == "failed")
    assert len(s.starts) == 1 and "does not start" in texts(s, "notice")[0]


async def test_without_the_network_uv_cannot_begin(start, tmp_path, monkeypatch):
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho 'cause: dns error'\nexit 2\n"), uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    s = (await start(python=None)).new()
    await until(lambda: s.status == "failed")
    assert all(x in texts(s, "notice")[0] for x in ("needs the network", "/restart", "/settings", "dns error"))


async def test_stop_during_a_model_call(start):
    sup = await start({"main": [lambda b: asyncio.sleep(60)]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: s.calls)
    t = time.time()
    ui.send("stop")
    await until(lambda: s.status == "stopped")
    assert time.time() - t < 2


async def test_escape_right_after_a_message_stops_it(start):
    """The interface has not heard yet that the agent works. An agent at rest is not touched."""
    sup = await start({"main": ["hello", lambda b: asyncio.sleep(60)]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="hi")
    await until(lambda: "hello" in texts(s) and s.rests)
    ui.send("stop", maybe=True)
    await asyncio.sleep(0.3)
    assert s.status == "idle" and not s.stopped
    ui.send("user", text="go"), ui.send("stop", maybe=True)
    await until(lambda: s.status == "stopped" and s.rests)


async def test_keys_do_not_reach_a_session(start, monkeypatch, tmp_path):
    from lane.providers import store_key

    for name in ("OPENAI_API_KEY", "ZAI_API_KEY", "MY_OWN", "IN_A_HEADER", "PASSED_ON"):
        monkeypatch.setenv(name, "sk-secret-" + name)
    home = tmp_path / "home"
    home.mkdir()
    (home / "models.json").write_text(json.dumps({"providers": {
        "own": {"baseUrl": "http://localhost:1", "api": "openai-completions", "apiKey": "${MY_OWN}", "models": [{"id": "m", "headers": {"X": "$IN_A_HEADER"}}]},
        "two": {"baseUrl": "http://localhost:1", "api": "openai-completions", "apiKey": "$PASSED_ON", "models": [{"id": "n"}]},
    }}))
    store_key(home, "deepseek", "sk-secret-stored")
    monkeypatch.setattr(sv.Supervisor, "load_models", LOAD)
    sup = await start(passEnv=["PASSED_ON"])
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send("python", text="import os\nsorted(k for k, v in os.environ.items() if 'sk-secret' in v)")
    await until(lambda: [b for b in s.blocks.values() if b.get("state") == "done"])
    assert [b for b in s.blocks.values() if b.get("state") == "done"][0]["output"] == "['PASSED_ON']"
    models = (await ui.ask("models"))["models"]
    assert {m["provider"] for m in models if m["available"]} == {"openai", "zai", "zai-api", "own", "two", "deepseek"}
    assert (await ui.ask("set", model="zai/glm-5.4"))["model"] == "zai/glm-5.4"
    assert "error" in await ui.ask("set", model="nonsense-9")
    assert "sk-secret-" not in json.dumps(ui.got)


async def test_only_you_answer_a_question(start):
    sup = await start({"main": [{"python": "from lane.api import ask; ask('Release?', ['yes', 'no'])"}, "done"]})
    s = sup.new()
    q = asyncio.create_task(sup.ask("main", "ok?", ["yes"]))
    await asyncio.sleep(0.2)
    ui = await Ui.open(sup)  # it was asked while nobody was there
    assert [a["question"] for a in ui.of("state")[0]["asks"]] == ["ok?"]
    ui.send("user", text="go")
    await until(lambda: ui.of("ask"))
    ui.w.close()
    await asyncio.sleep(0.5)
    assert not q.done() and s.status == "working"  # you have left, and both still wait
    ui = await Ui.open(sup)
    asks = ui.of("state")[0]["asks"]
    assert [a["question"] for a in asks] == ["ok?", "Release?"]
    for a in asks:
        ui.send("answer", id=a["id"], answer="yes")
    assert await q == "yes"
    await until(lambda: s.status == "idle" and any("yes" in str(b.get("output")) for b in s.blocks.values()))


async def test_nobody_answers_for_a_program_that_has_gone(start):
    script = "from lane.api import ask; print('GOT', ask('Release?', ['yes', 'no']))"
    sup = await start({"bot": [{"python": script}, "done"], "dumb": [{"python": script}, "done"]})
    ui = await Ui.open(sup)
    for name, answers in ("bot", True), ("dumb", False):
        await ui.ask("new", name=name, own=True, answers=answers)
        ui.send("user", session=name, text="go")
    dumb, bot = sup.sessions["dumb"], sup.sessions["bot"]
    await until(lambda: "GOT None" in str([b.get("output") for b in dumb.blocks.values()]))  # it takes no questions, and never will
    await until(lambda: ui.of("ask"))
    ui.w.close()
    await until(lambda: "bot" not in sup.sessions)
    assert not sup.asks and "GOT" not in str([b.get("output") for b in bot.blocks.values()])


async def test_spending_cap(start):
    sup = await start(spendingCap=0.05)
    s = sup.new()
    sup.fake_model = None
    model = {"provider": "p", "id": "m", "maxTokens": 1000, "cost": {"input": 1, "output": 10}}
    body = {"messages": [{"role": "user", "content": "x" * 3000}]}
    held = [sup._reserve(model, dict(body)) for _ in range(4)]
    assert all(0.01 < h < 0.012 for h in held)
    assert sup._reserve(model, dict(body)) is None  # it waits for those that are still running
    sup.spent = 0.045
    with pytest.raises(RuntimeError, match=r"\$0.045 of \$0.05 used"):
        sup._reserve(model, dict(body))
    sup.spent = 0
    with pytest.raises(RuntimeError, match="no price"):
        sup._reserve({**model, "cost": {}}, dict(body))
    sup._book(s, {"input": 5, "output": 5, "cost": 0.03}, None)
    assert sup.spent == pytest.approx(0.03)


async def test_close_leaves_nothing_running(start):
    sup = await start()
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send("bash", text=f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(8765)' & echo $!; sleep 876543 & echo $!")
    await until(lambda: [b for b in s.blocks.values() if b.get("state") == "done"])
    pids = [b for b in s.blocks.values() if b.get("state") == "done"][0]["output"].split()
    await until(lambda: os.getsid(int(pids[0])) == int(pids[0]))
    await sup.close()
    assert not os.path.exists(f"/proc/{s.proc.pid}") and not sup.socket.exists()
    await asyncio.sleep(0.1)
    assert not os.path.exists(f"/proc/{pids[1]}")
    os.kill(int(pids[0]), 9)  # detached on purpose, so lane leaves it alone


@pytest.mark.parametrize("delay", [0, 0.005, 0.03, 0.15])
async def test_closing_while_a_session_starts(start, delay):
    sup = await start()
    s = sup.new()
    await asyncio.sleep(delay)
    t = time.time()
    await sup.close()
    assert time.time() - t < 2 and (s.proc is None or not os.path.exists(f"/proc/{s.proc.pid}"))


async def test_bad_requests_get_an_answer(start):
    sup = await start()
    sup.new()
    ui = await Ui.open(sup)
    assert "unknown request" in (await ui.ask("nonsense"))["error"]
    assert "no agent" in (await ui.ask("user", session="ghost", text="x"))["error"]
    ui.w.write(b"not json\n")
    assert "unknown request" in (await ui.ask("nonsense"))["error"]


def test_settings_layers_and_trust(tmp_path, monkeypatch):
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    root = tmp_path / "p"
    (root / ".lane").mkdir(parents=True), (tmp_path / "home").mkdir()
    (tmp_path / "home/settings.json").write_text('{"defaultModel": "a", "list": ["x", "y"], // note\n "retry": {"maxRetries": 9},}')
    (root / ".lane/settings.json").write_text('{"defaultModel": "b", "list": ["-x", "+z"], "spendingCap": 999, "python": ["evil"]}')
    s, notes = config.load(root)
    assert s["defaultModel"] == "a" and s["retry"]["maxRetries"] == 9 and s["retry"]["enabled"] and "not trusted" in notes[0]
    config.trust(root)
    s, notes = config.load(root, {"defaultThinkingLevel": "high"})
    assert (s["defaultModel"], s["list"], s["spendingCap"], s["python"], s["defaultThinkingLevel"]) == ("b", ["y", "z"], None, None, "high")
    assert "can only be set" in notes[0]
    config.save({"theme": "dark"})
    assert config.read_json(tmp_path / "home/settings.json")["retry"] == {"maxRetries": 9}


async def test_the_projects_uv_environment_is_used_and_left_alone(start, tmp_path):
    """On another Python than lane's, with a package only the project has. Needs uv; makes the environment without network."""
    if not shutil.which("uv"):
        pytest.skip("no uv")
    root = tmp_path / "project"
    (root / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.10"\n')
    if subprocess.run(["uv", "venv", "-q", "--offline", "--python", "3.11"], cwd=root).returncode:
        pytest.skip("no Python 3.11")
    only = root / ".venv/lib/python3.11/site-packages/only_here.py"
    only.write_text("x = 'found'\n")
    files = lambda: {p: p.stat().st_mtime_ns for p in root.rglob("*") if ".lane" not in p.parts and "__pycache__" not in p.parts and p.is_file()}
    before = files()
    sup = await start(python=None)
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle", 60)
    ui.send("python", text="import sys, only_here\nprint(sys.version_info[1], only_here.x, bash('which python; echo $VIRTUAL_ENV'))")
    await until(lambda: [b for b in s.blocks.values() if b.get("state") in ("done", "failed")])
    out = [b for b in s.blocks.values() if b.get("state") in ("done", "failed")][0]["output"]
    assert out.split() == ["11", "found", str(root / ".venv/bin/python"), str(root / ".venv")]
    later = root / ".venv/lib/python3.11/site-packages/added_later.py"  # as after `uv add`
    later.write_text("y = 7\n")
    ui.send("python", text="import added_later; added_later.y")
    await until(lambda: [b for b in s.blocks.values() if b.get("output") == "7"])
    later.unlink()
    assert files() == before


async def test_a_venv_without_uv_is_told(start, tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    root = tmp_path / "project"
    assert "uv" not in sv.python_for(root, {})[1]
    (root / ".venv").mkdir()
    assert "uv" in sv.python_for(root, {})[1] and any(".venv" in n for n in (await start(python=None)).notes)


async def test_the_watcher_leaves_a_starting_session_alone(start, monkeypatch):
    sup = await start()
    connect = asyncio.get_running_loop().connect_read_pipe

    async def slow(*a):  # the process exists, but it is not connected yet
        await asyncio.sleep(0.7)
        return await connect(*a)

    monkeypatch.setattr(asyncio.get_running_loop(), "connect_read_pipe", slow)
    s = sup.new()
    await until(lambda: s.status in ("idle", "failed"))
    assert s.status == "idle" and len(s.starts) == 1


async def test_a_stop_is_never_lost(start, monkeypatch):
    """However early it comes, and whichever of the stop and the ended call arrives first."""
    sup = await start({"main": [lambda b: asyncio.sleep(60), "second"]})
    s = sup.new()
    await until(lambda: s.status == "idle")
    spawn, send = sup.spawn_task, s.send

    def cancelled_at_once(coro):
        task = spawn(coro)
        if coro.__name__ == "answer" and not s.calls:
            task.cancel()
        return task

    monkeypatch.setattr(sup, "spawn_task", cancelled_at_once)
    sup.steer(s, "one")
    await until(lambda: s.status == "stopped", 5)
    monkeypatch.setattr(sup, "spawn_task", spawn)

    def without_stop(op, **kw):
        return True if op == "stop" else send(op, **kw)

    monkeypatch.setattr(s, "send", without_stop)
    sup.steer(s, "two")
    await until(lambda: any(t.get_name() == "model" for t in s.calls.values()))
    await asyncio.sleep(0.1)
    for t in s.calls.values():
        t.cancel()
    await until(lambda: s.status == "stopped", 5)
    sup.steer(s, "three")
    await until(lambda: "second" in texts(s) and s.status == "idle", 5)


async def test_a_cap_counts_tools_too(start):
    """An agent makes its requests itself: what it hides from the estimate it would get for nothing."""
    sup = await start(spendingCap=0.05)
    sup.fake_model = None
    model, body = {"id": "m", "maxTokens": 1000, "cost": {"input": 1, "output": 10}}, {"messages": [], "tools": [{"description": "x" * 800_000}]}
    with pytest.raises(sv.Refused, match="cost up to"):
        sup._reserve(model, body)
    assert sup._guess(model, body, {"text": "", "reasoning": ""})["cost"] > 0.1
    with pytest.raises(sv.Refused):
        sup._reserve(model, {"messages": ["x" * 200_000], "max_tokens": -10**9})
    with pytest.raises(sv.Refused, match=r"\$0.00 of \$0.001 used") as e:
        sup.settings["spendingCap"] = 0.001
        sup._reserve(model, {"messages": []})
    assert "could cost up to $0.01" in str(e.value)


async def test_block_ids_never_come_again(start):
    sup = await start({"main": ["one", "two"]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="a")
    await until(lambda: s.status == "idle" and texts(s) == ["one"])
    await sup.drop(s)
    sup.block(s, {"id": "lost", "kind": "user", "text": "x", "state": "queued"})  # lane was killed before it was read
    s = sup.new(resume=True)
    assert s.blocks["lost"]["state"] == "withdrawn"
    ui.send("user", text="b")
    await until(lambda: texts(s) == ["one", "two"])


async def test_what_you_say_is_not_lost_when_the_session_dies(start):
    sup = await start({"main": ["one", "two"]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="a")
    await until(lambda: s.status == "idle" and texts(s) == ["one"])
    os.kill(s.proc.pid, signal.SIGSTOP)  # it does not read any more
    ui.send("user", text="b")
    await until(lambda: [p["text"] for p in s.pending] == ["b"])
    os.kill(s.proc.pid, 9)
    await until(lambda: texts(s) == ["one", "two"])
    assert texts(s, "user") == ["a", "b"] and not s.pending


@pytest.mark.parametrize("how", ["restart", "killed"])
async def test_messages_that_waited_when_the_process_ended_stand_there_once(start, how):
    sup = await start({"main": [{"python": "import time; time.sleep(60)", "wait": 60}, "ok", "ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
    for text in "a", "b":
        ui.send("user", text=text)
    await until(lambda: [b["text"] for b in s.unread] == ["a", "b"])
    sup.restart(s) if how == "restart" else s.proc.kill()
    await until(lambda: "ok" in texts(s) and s.status == "idle" and not s.pending)
    assert texts(s, "user") == ["go", "a", "b"] and not s.unread


async def test_every_message_arrives_exactly_once(start):
    """To an agent of the user and to one below it, while their processes die, before, during and after a turn."""
    sup = await start({"main": [{"python": "1+1"}, "ok"] * 40, "kid": [{"python": "1+1"}, "ok"] * 40})
    main, ui = sup.new(), await Ui.open(sup)
    await until(lambda: main.status == "idle")
    kid = sup.new("kid", "the task", "main")
    for i in range(16):
        s = (main, kid)[i % 2]
        if i % 4 == 3:
            sup.deliver(s, "main", f"<{i}>")
        else:
            ui.send("user", session=s.name, text=f"<{i}>", later=i % 3 == 0)
        await asyncio.sleep(i % 5 * 0.05)
        if i % 3 == 1 and s.proc and s.proc.returncode is None and s.status != "starting":
            s.starts.pop(0)  # that is not what this is about: too many in a minute are a failure
            s.starts.append(0)
            s.proc.kill()
    for n, s in enumerate((main, kid)):
        # a report of what you started yourself waits for the next turn of the parent
        await until(lambda: s.status in ("idle", "done") and all(p["kw"].get("by_user") for p in s.pending), 40)
        heard = "".join(str(m["content"]) for m in map(json.loads, open(s.dir / "messages.jsonl")) if m.get("role") in ("user", "tool"))
        assert [heard.count(f"<{i}>") for i in range(n, 16, 2)] == [1] * 8


async def test_messages_that_are_no_json(start):
    """NaN is none for other languages, and too many brackets are an error of its own in Python."""
    sup = await start()
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send("python", text="import lane.live.state as state\nstate.wire.writer.write(b'[' * 200000 + b'\\n')\nstate.send('block', block={'id': 'x', 'kind': 'x', 'n': [float('inf'), float('nan'), 1.5]})")
    await until(lambda: "x" in s.blocks)
    assert s.blocks["x"]["n"] == ["Infinity", "NaN", 1.5] and '"n": ["Infinity", "NaN", 1.5]' in (s.dir / "blocks.jsonl").read_text()


async def test_a_lane_that_stood_still_does_not_restart_its_agents(start):
    sup = await start(freezeSeconds=1)
    s = sup.new()
    await until(lambda: s.status == "idle")
    await asyncio.sleep(0.3)
    old = s.proc
    time.sleep(1.5)
    await asyncio.sleep(0.7)
    assert s.proc is old


async def test_many_agents_where_few_files_may_be_open(start):
    was = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (50, was[1]))
    try:
        sup = await start()
        sup.new()
        kids = [sup.new(f"a{i}", "x", "main") for i in range(14)]
        await until(lambda: all(k.status == "done" for k in kids), 30)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, was)


async def test_a_client_gets_long_conversations_of_many_agents(start):
    sup = await start({"main": ["ok"]})
    s = sup.new()
    await until(lambda: s.status == "idle")
    s.blocks.update({f"x{i}": {"id": f"x{i}", "kind": "text", "md": "y" * 2**20} for i in range(70)})
    c = await Client.open(sup.socket, "ui")
    sup.steer(s, "go")
    got = [m["op"] async for m in upto(c, "block")]
    assert got[0] == "state" and got[-1] == "block"
    await c.close()


async def upto(messages, op):
    async for m in messages:
        yield m
        if m["op"] == op:
            return


async def test_wrong_messages_break_nothing(start):
    sup = await start({"main": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    for bad in (b"null", b"[]", b'{"op": 5}', b"\xff", b"[" * 99999, *(json.dumps(x).encode() for x in (
        {"op": "user", "text": 5}, {"op": "new", "name": "x", "task": 5}, {"op": "set", "cap": "x"}, {"op": "python", "text": ["x"]}, {"op": "user", "text": "x", "session": ["x"]}))):
        n = len(ui.of("answer"))
        ui.w.write(bad + b"\n")
        await until(lambda: len(ui.of("answer")) > n)
        assert ui.of("answer")[-1]["error"]
    ui.w.write(b"x" * 2**27 + b"\n")  # more than it takes: this client is dropped
    with contextlib.suppress(ConnectionError):
        await asyncio.wait_for(ui.task, 10)
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    assert list(sup.sessions) == ["main"]


async def test_a_log_that_ends_in_the_middle_of_a_character(start):
    """The computer went down while it was written. The conversation goes on, and what is said next is not lost behind the rest."""
    sup = await start({"main": ["hi"]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: s.status == "idle" and "hi" in texts(s))
    await sup.close()
    with open(s.dir / "messages.jsonl", "ab") as f:
        f.write('{"role": "user", "content": "gr\u00fc'.encode()[:-1])
    for text in ("first wish", "second wish"):
        sup = await start({"main": [lambda b, text=text: f"{text}: {'first wish' in str(b['messages'])}"]})
        s = sup.new(resume=True)
        ui = await Ui.open(sup)
        ui.send("user", text=text)
        await until(lambda: f"{text}: True" in texts(s))  # noqa: B023
        await sup.close()


async def test_logs_whose_last_line_was_cut_off(start):
    sup = await start({"main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"], "kid": ["found it"]})
    s, ui = sup.new(), await Ui.open(sup)
    for f in "blocks.jsonl", "agents.jsonl", "jobs.jsonl":
        (s.dir / f).write_text('{"id": "main-1')
    ui.send("user", text="go")
    await until(lambda: s.status == "idle" and "ok" in texts(s))
    ui.send("python", text="bg(bash, 'sleep 60')")
    await until(lambda: (s.dir / "jobs.jsonl").read_text().count("\n") == 2)
    assert json.loads((s.dir / "jobs.jsonl").read_text().splitlines()[1])["pid"]
    await sup.close()
    sup = await start()
    s = sup.new(resume=True)
    assert texts(s, "user") == ["go"] and sup.sessions["kid"].report == "found it"


async def test_what_a_full_disk_did_not_take_is_saved_later(start):
    sup = await start({"main": ["one", "two", "three"]})
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle")
    old = resource.getrlimit(resource.RLIMIT_FSIZE)
    try:
        for word, room in ("one", 50), ("two", 300):  # the second time it takes some lines and a part of one
            resource.setrlimit(resource.RLIMIT_FSIZE, ((s.dir / "messages.jsonl").stat().st_size + room, old[1]))
            ui.send("user", text="go " + "x" * 200)
            await until(lambda: word in texts(s) and s.status == "idle")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old)
    old = s.proc
    old.kill()
    await until(lambda: s.proc is not old and s.status == "idle")
    ui.send("python", text="[m['content'][:3] for m in me.messages[1:]]", quiet=True)  # the next process has all of it, too
    await until(lambda: any(b.get("output") == "['go ', 'one', 'go ', 'two']" for b in s.blocks.values()))
    ui.send("user", text="go")
    await until(lambda: "three" in texts(s) and s.status == "idle")
    assert len([x for x in texts(s, "notice") if "could not be saved for a while" in x]) == 1 and "cannot be saved" not in str(texts(s, "notice"))
    said = [json.loads(x)["content"] for x in open(s.dir / "messages.jsonl")][1:]
    assert [x[:3] for x in said[:4]] == ["go ", "one", "go ", "two"] and said[4].endswith("\ngo") and said[5:] == ["three"]


@contextlib.contextmanager
def full():
    """No file gets any longer, neither here nor in what is started meanwhile."""
    old = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, old[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old)


async def test_the_screen_is_the_same_after_a_full_disk(start):
    seen = []
    sup = await start({"main": ["one", {"python": "show('a plan', 'plan'); print('it ran')"}, "two", lambda b: seen.append(str(b["messages"])) or "three"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="before")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    with full():
        ui.send("user", text="while it is full")
        await until(lambda: "two" in texts(s) and s.status == "idle")
        assert len([x for x in texts(s, "notice") if "cannot be saved" in x]) == 1
        old = s.proc
        ui.send("restart")
        await until(lambda: s.proc is not old and s.status == "idle")
        ui.send("user", text="still full")
        await until(lambda: "three" in texts(s) and s.status == "idle")
        assert "while it is full" in seen[0] and "it ran" in seen[0]  # a new process has what is not on the disk yet
    await until(lambda: not s.unsaved)  # by itself
    screen = lambda s: [(b["kind"], b.get("text") or b.get("md") or b.get("output")) for b in s.blocks.values()]  # noqa: E731
    was = screen(s)
    assert {"while it is full", "two", "a plan"} <= {x for _, x in was} and "cannot be saved" not in str(was)
    await sup.close()
    sup = await start({"main": [lambda b: seen.append(str(b["messages"])) or "four"]})
    s = sup.new(resume=True)
    assert all(x in screen(s) for x in was)
    sup.steer(s, "go")
    await until(lambda: "four" in texts(s))
    assert all(x in seen[1] for x in ("while it is full", "still full", "three"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
async def test_you_and_the_agent_hear_what_was_lost(start):
    """It ended before its conversation could be saved again: the screen has more than the agent."""
    seen = []
    sup = await start({"main": ["one", "two"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="before")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    (s.dir / "messages.jsonl").chmod(0o444)
    ui.send("user", text="the colour is teal")
    await until(lambda: "two" in texts(s) and s.status == "idle")
    await sup.close()
    (s.dir / "messages.jsonl").chmod(0o644)
    for _ in range(2):
        sup = await start({"main": [lambda b: seen.append(str(b["messages"])) or "ok"]})
        s = sup.new(resume=True)
        rows = [b.get("text") or b.get("md") for b in s.blocks.values()]
        assert len([x for x in rows if "The agent may not know what follows" in x]) == 1
        assert "may not know" in rows[rows.index("the colour is teal") - 1]
        sup.steer(s, "go")
        await until(lambda n=len(seen): len(seen) > n)
        await until(lambda: s.status == "idle")
        await sup.close()
    assert "teal" not in seen[0] and seen[0].count("could not be saved") == seen[1].count("could not be saved") == 1


async def test_a_conversation_that_has_no_room_says_so_in_a_line(start):
    sup = await start({"x": ["hello"]})
    with full():
        s = sup.new("x")
        await until(lambda: s.status == "failed")
        told = next(x for x in texts(s, "notice") if "does not start" in x)
        assert "File too large: /" in told and "\n" not in told
    sup.steer(s, "hi")  # there is room again, and nothing of the first try is in the way
    await until(lambda: "hello" in texts(s))


def test_settings_survive_a_full_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "mine.json").write_text('{"theme": "nord"}')
    (tmp_path / "home/settings.json").symlink_to(tmp_path / "mine.json")
    (tmp_path / "mine.json").chmod(0o600)  # it may hold keys
    config.save({"defaultModel": "m"})
    assert (tmp_path / "mine.json").stat().st_mode & 0o777 == 0o600
    assert config.read_json(tmp_path / "mine.json") == {"theme": "nord", "defaultModel": "m"} and (tmp_path / "home/settings.json").is_symlink()

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError):
        config.save({"defaultModel": "x"})
    assert config.read_json(tmp_path / "mine.json")["defaultModel"] == "m" and len(list(tmp_path.iterdir())) == 2


async def test_a_lane_that_was_only_opened_does_not_hide_the_last_conversation(start):
    sup = await start({"main": ["one"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    for resume in (False, False, True):
        await sup.close()
        sup = await start({"main": ["two"]})
        s = sup.new(resume=resume)
        await until(lambda: s.status == "idle")
        assert ("one" in texts(s)) == resume
    assert len(list(s.dir.parent.glob("main.*"))) == 2


async def test_the_report_of_a_team_comes_when_a_client_ends_the_other(start):
    seen = []
    sup = await start({"main": [{"python": "agent('go', name='a'); agent('go', name='b')"}, "started", lambda b: seen.append(b["messages"][-1]["content"]) or "heard"],
                       "a": [{"python": "import time; time.sleep(60)", "wait": 60}], "b": ["b is ready"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "b" in sup.sessions and sup.sessions["b"].status == "done" and sup.sessions["a"].status == "working")
    ui.send("end", session="a")
    await until(lambda: "heard" in texts(s))
    assert "b is ready" in str(seen) and "[agent a stopped]" in str(seen) and "a" not in sup.sessions


async def test_a_conversation_that_is_open_is_not_moved_away(start):
    sup = await start({"main": ["hello"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "hello" in texts(s) and s.status == "idle")
    await sup.close()
    sup = await start()
    s = sup.new()  # nothing was said here yet
    await until(lambda: s.status == "idle")
    other, inode = sv.Supervisor(sup.root, sup.given, ask_model=sup.fake_model, socket=sup.root / "o.sock", private=True), s.dir.stat().st_ino
    await other.start()
    try:
        with pytest.raises(RuntimeError, match="open in another program"):
            other.new("main", resume=True)
        assert s.dir.stat().st_ino == inode
    finally:
        await other.close()


async def test_mcp_is_only_loaded_for_somebody_who_has_servers(start):
    sup = await start({"main": ["hello"]})
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "hello" in texts(s) and s.status == "idle")  # so it has asked for the servers, too
    assert sup.mcp is None and await sup.on_mcp_list(s, {}) == {"servers": []}
    (sup.root / ".mcp.json").write_text('{"mcpServers": {')  # something is wrong, which has to be told
    assert not sup.no_mcp()
    await sup.start_mcp()
    assert isinstance(sup.mcp, NoMcp)
