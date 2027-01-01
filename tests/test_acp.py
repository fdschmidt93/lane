"""lane.acp: lane as an ACP agent.

This file is also the program the tests start: `test_acp.py lane <root>`, serve() on a fake supervisor.
"""

import asyncio
import base64
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import acp
import pytest
from acp import schema as sc
from test_pictures import png
from test_supervisor import start

from lane.acp import LaneAgent, Open, _content, _hunks, _kind_of_choice, _title, serve
from lane.cli import find
from lane.client import Client

__all__ = ["start"]
DIFF = "--- a.py\n+++ a.py\n@@ -3,2 +3,3 @@\n one\n-two\n+2\n+3\n"
MODELS = [
    {
        "provider": "zai",
        "id": "glm",
        "name": "GLM",
        "reasoning": True,
        "thinkingLevelMap": {"minimal": None, "max": "max"},
    },
    {"provider": "x", "id": "plain", "name": "Plain", "reasoning": False},
]
LEVELS = {"zai/glm": ["off", "low", "medium", "high", "max"], "x/plain": ["off"]}


class FakeLane:
    """The supervisor's side of the client protocol; the user's text says what happens."""

    def __init__(self, root):
        self.q, self.n, self.log = asyncio.Queue(), 0, open(Path(root) / "ops.jsonl", "a", buffering=1)
        self.session = {
            "name": "main",
            "status": "idle",
            "parent": None,
            "task": "",
            "model": "zai/glm",
            "thinking": "high",
            "levels": LEVELS["zai/glm"],
            "context": 0,
            "window": 1000,
            "usage": {},
            "earlier": {"cost": 0},
            "heard": 0,
        }
        self.told, self.blocks = 0, {}
        self.sub = {**self.session, "name": "sub", "parent": "main", "task": "look around"}
        self.put(
            "state",
            root=str(root),
            sessions=[self.session, self.sub],
            asks=[],
            ui={"main:commands:main": {"deploy": "ship it", "quiet": "says nothing"}},
            blocks={
                "sub": [
                    {"id": "o1", "kind": "user", "text": "earlier"},
                    {"id": "o2", "kind": "text", "md": "old answer", "reasoning": "", "state": "done"},
                ]
            },
        )

    def put(self, op, **kw):
        self.q.put_nowait({"op": op, **kw})

    def __aiter__(self):
        return self

    async def __anext__(self):
        m = await self.q.get()
        if m["op"] == "die":
            raise ConnectionResetError("supervisor killed")
        return m

    def block(self, kind, id=None, **kw):
        self.n += 1
        b = {"id": id or f"b{self.n}", "kind": kind, **kw}
        b = self.blocks[b["id"]] = b if "pane" in b else {**self.blocks.get(b["id"], {}), **b}
        self.put("block", session=self.session["name"], block=b)

    def status(self, status, **kw):
        self.session = {**self.session, "status": status, "heard": self.told, **kw}
        self.put("session", session=self.session)

    def send(self, op, **m):
        self.log.write(json.dumps({"op": op, **m}) + "\n")
        print("a stray print")  # must never reach the editor
        if op == "models":
            return self.put("answer", rid=m["rid"], models=MODELS, problems=["models.json: line 3 is broken"])
        if op == "new":
            m["name"] += "-2" * (self.session["name"] == m["name"])
            self.status("idle", name=m["name"])  # from now on it plays this one
            self.put("session", session={**self.sub, "parent": m["name"]})
            if m["name"] == "odd":  # a renderer in the session made nonsense of a block
                self.put("block", session="odd", block={"id": "o3", "kind": "say", "md": 5})
            return self.put("answer", rid=m["rid"], name=m["name"])
        if m.get("line") == "/deploy slowly":  # as when the text comes from an MCP server
            asyncio.get_running_loop().call_later(
                0.5, lambda: (self.status("working"), self.put("answer", rid=m["rid"], n=0))
            )
            asyncio.get_running_loop().call_later(0.8, self.user, "bird")
            return
        if m.get("rid"):
            wrong = m.get("text") == "no such agent"
            self.told += op in ("user", "command")
            self.put("answer", rid=m["rid"], **({"error": "no agent 'main'"} if wrong else {"n": self.told}))
            if wrong:
                return
        if op == "set":
            now = {**self.session, **{k: v for k, v in m.items() if k in ("model", "thinking")}}
            self.status(now.pop("status"), **{**now, "levels": LEVELS[now["model"]]})
        elif op == "command":
            if m["line"].startswith("/deploy"):
                self.block("notice", text=f"ran {m['line']}")
            self.status("idle")
        elif op == "stop" and self.session["status"] == "working":
            self.block("notice", text="stopped")
            self.status("stopped")
        elif op == "answer" and m["id"] == "form" and m["answer"] == "Broken":
            self.field("Body")
        elif op == "answer":
            self.put("asked", id=m["id"])
            self.block("text", md=f"you said {m['answer']}", reasoning="", state="done")
            self.status("idle")
        elif op == "user":
            self.user(m["text"])

    def field(self, name):
        self.put(
            "ask",
            id="form",
            session=None,
            maybe=["elsewhere", "sub"],
            question=name,
            options=[],
            field=name,
            wrong=False,
        )

    def user(self, text):
        if text == "blocked":
            self.block("notice", text="a hook refused this")
            return self.status("idle")
        if text == "early":  # sent while the session is still starting
            self.status("starting")
            self.block("notice", text="a plugin says hello")
            asyncio.get_running_loop().call_later(
                0.3, lambda: (self.status("idle", heard=self.told - 1), self.user("bird"))
            )
            return
        if not text:
            return  # as lane does
        self.block("user", text=text)
        if text == "late":  # the end of an earlier turn comes first
            self.status("idle", heard=self.told - 1)
        self.status("working")
        if text == "die":
            self.put("die")
        elif text == "fail":
            self.block("notice", text="turn failed: no key", level="error")
            self.status("failed")
        elif text == "choose":
            self.put("ask", id="q1", session="sub", question="Delete it?", options=["yes", "no"])
        elif text == "taken":
            self.put("ask", id="q2", session=self.session["name"], question="Sure?", options=["yes", "no"])
            asyncio.get_running_loop().call_later(
                0.3, lambda: (self.put("asked", id="q2"), self.status("idle"))
            )
        elif text == "choose, then die":
            self.put(
                "ask", id="q1", session=self.session["name"], question="Delete it?", options=["yes", "no"]
            )
            asyncio.get_running_loop().call_later(0.3, self.put, "die")
        elif text == "two questions":
            self.put("ask", id="q3", session=self.session["name"], question="Which name?", options=[])
            self.put("ask", id="q4", session="sub", question="Which colour?", options=[])
        elif text == "form":
            self.field("Title")
        elif text == "open question":
            self.put("ask", id="q3", session=self.session["name"], question="Which name?", options=[])
        elif text == "wait":
            pass
        elif text == "work":
            self.block("text", id="t1", md="", state="running")
            self.put("delta", session=self.session["name"], block="t1", reasoning="hmm")
            self.put("delta", session=self.session["name"], block="t1", text="I look ")
            self.put("delta", session=self.session["name"], block="t1", text="at it")
            self.block("text", id="t1", md="I look at it.", reasoning="hmm", state="done")
            args = {"code": "x = 1\nprint(x)"}
            self.block("tool", id="c1", tool="python", args=args, state="running", output="")
            self.block("tool", id="c1", state="done", output="1", seconds=0.1)
            self.block(
                "tool", id="c2", tool="bash", args={"script": "false"}, state="failed", output="[exit 1]"
            )
            self.block("diff", id="d1", title="edited a.py", diff=DIFF)
            self.block("file", id="f1", path="a.py", code="one\n", line=3, title="a.py:3")
            self.block("say", id="s1", md="**look**", title=None)
            self.put("delta", session=self.session["name"], block="t2", text="See")
            self.put(
                "delta", session=self.session["name"], block="t2", note="overloaded; trying again in 2 s"
            )
            self.put("delta", session=self.session["name"], block="t2", reset=True, text="See\nthe plan")
            self.block("text", id="t2", md="See\nthe plan ok", reasoning="", state="done", final=True)
            self.status("idle", context=100, usage={"cost": 0.5})
        else:
            self.block("text", md=f"echo {text}", reasoning="", state="done")
            self.status("idle")


# -- A: an editor drives lane ----------------------------------------------------------------------------------------


class Editor:
    """An ACP client that remembers what it is told."""

    def __init__(self, choice="yes"):
        self.updates, self.asked, self.choice = [], [], choice

    async def session_update(self, session_id, update, **_):
        self.updates.append(update)

    async def request_permission(self, session_id, tool_call, options, **_):
        self.asked.append((tool_call.title, [(o.name, o.kind) for o in options]))
        if self.choice is None:
            return acp.RequestPermissionResponse(outcome=sc.DeniedOutcome(outcome="cancelled"))
        if self.choice == "never answers":
            await asyncio.Event().wait()
        pick = next(o.option_id for o in options if o.name == self.choice)
        return acp.RequestPermissionResponse(outcome=sc.AllowedOutcome(outcome="selected", option_id=pick))

    def text(self, kind="agent_message_chunk"):
        return "".join(u.content.text for u in self.updates if u.session_update == kind)

    def of(self, *kinds):
        return [u for u in self.updates if u.session_update in kinds]

    async def ask(self, text):
        self.updates.clear()
        blocks = [sc.TextContentBlock(text=text)] if isinstance(text, str) else text
        r = await asyncio.wait_for(self.conn.prompt(session_id="main", prompt=blocks), 15)
        return r.stop_reason


@pytest.fixture
async def edit(tmp_path):
    """await edit(choice) → an editor connected to `lane acp`."""
    procs = []

    async def start(choice="yes", new=True):
        e = Editor(choice)
        with open(tmp_path / "stderr", "w") as err:
            p = await asyncio.create_subprocess_exec(
                sys.executable, __file__, "lane", str(tmp_path), stdin=-1, stdout=-1, stderr=err
            )
        e.proc, e.conn = p, acp.connect_to_agent(e, p.stdin, p.stdout)
        procs.append(e)
        e.hello = await e.conn.initialize(protocol_version=1)
        if new:
            e.session = await e.conn.load_session(cwd=str(tmp_path), session_id="main", mcp_servers=[])
            await until(lambda: "line 3 is broken" in e.text())
        return e

    yield start
    for e in procs:
        e.proc.stdin.close()
        await asyncio.wait_for(e.proc.wait(), 5)  # ends by itself when the editor leaves
        await e.conn.close()


def ops(tmp_path, op):
    return [m for m in map(json.loads, (tmp_path / "ops.jsonl").read_text().splitlines()) if m["op"] == op]


async def until(test, seconds=5):
    end = time.time() + seconds
    while not test():
        assert time.time() < end, "timeout"
        await asyncio.sleep(0.02)


async def test_new_session(edit, tmp_path):
    e = await edit()
    assert e.hello.agent_capabilities.load_session
    await until(lambda: e.of("available_commands_update") and "line 3 is broken" in e.text())
    assert [c.name for c in e.of("available_commands_update")[0].available_commands] == [
        "mcp",
        "deploy",
        "quiet",
    ]
    other = await e.conn.new_session(cwd=str(tmp_path), mcp_servers=[])
    assert other.session_id.startswith("chat-") and ops(tmp_path, "new")[0]["name"] == other.session_id
    part = str(
        tmp_path / "packages/one"
    )  # `lane acp` works in the whole repository, also when the editor has only a part of it open
    await e.conn.new_session(cwd=part, mcp_servers=[])
    assert (await e.conn.list_sessions(cwd=part)).sessions[0].cwd == part and not (
        await e.conn.list_sessions(cwd="/")
    ).sessions
    with pytest.raises(acp.RequestError, match="open that folder"):
        await e.conn.new_session(cwd="/", mcp_servers=[])


async def test_two_new_sessions_at_once(edit, tmp_path):
    e = await edit(new=False)
    a, b = await asyncio.gather(*(e.conn.new_session(cwd=str(tmp_path), mcp_servers=[]) for _ in range(2)))
    assert a.session_id != b.session_id


# -- with a real lane -------------------------------------------------------------------------------------------------


@pytest.fixture
async def real(model, tmp_path):
    """await real() → an editor connected to the command `lane acp` in tmp_path / "project"."""
    made, root = [], str(tmp_path / "project")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")}

    async def start(load=None, first=lambda: None, args=()):
        e = Editor()
        e.root, e.code = root, 0
        with open(tmp_path / "stderr", "a") as err:
            e.proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-P",
                "-m",
                "lane.cli",
                "acp",
                *args,
                cwd=root,
                env=env,
                stdin=-1,
                stdout=-1,
                stderr=err,
            )
        e.conn = acp.connect_to_agent(e, e.proc.stdin, e.proc.stdout)
        made.append(e)
        await e.conn.initialize(protocol_version=1)
        first()
        if load:
            await e.conn.load_session(cwd=root, session_id=load, mcp_servers=[])
        if not load:
            r = await e.conn.new_session(cwd=root, mcp_servers=[])
            e.config = {c.id: c.current_value for c in r.config_options}
        e.name = load or r.session_id
        e.say = lambda text, name=None: asyncio.wait_for(
            e.conn.prompt(session_id=name or e.name, prompt=[sc.TextContentBlock(text=text)]), 15
        )
        return e

    async def leave(e):
        e.proc.stdin.close()
        assert await asyncio.wait_for(e.proc.wait(), 10) == e.code
        await e.conn.close()
        made.remove(e)

    start.leave = leave
    start.end = lambda: subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", "stop"], cwd=root, env=env, capture_output=True, timeout=20
    )
    yield start
    for e in list(made):
        await leave(e)
    start.end()  # one goes on for a while when its first editor left before others


async def test_real_conversation(real, model):
    model.script["*"] = [{"python": "6*7"}, "it is 42", "gladly"]
    e, other = await real(), await real()
    assert e.name != other.name and (await e.say("Compute it")).stop_reason == "end_turn"
    assert e.text() == "it is 42" and "42" in e.of("tool_call_update")[-1].content[0].content.text
    await real.leave(e)
    assert (
        await other.say("hello")
    ).stop_reason == "end_turn" and other.text() == "gladly"  # the first editor had started this lane
    await real.leave(other)

    e = await real(load=e.name)  # after everything has ended
    assert e.text("user_message_chunk") == "Compute it" and e.text().startswith(
        "it is 42\n\nThe Python process of"
    )  # it was ended with its editor
    assert [(s.session_id, s.title) for s in (await e.conn.list_sessions()).sessions] == [
        (e.name, "Compute it"),
        (other.name, "hello"),
    ]
    model.script["*"] = ["as I said"]
    assert (await e.say("And now?")).stop_reason == "end_turn" and "it is 42" in model.text()


async def test_real_model_and_level_of_the_command_line(real, model, tmp_path):
    """They are for the chats of this editor, also if lane runs already."""
    models = json.loads((tmp_path / "home/models.json").read_text())
    its = models["providers"]["fake"]["models"]
    its[:] = [{**its[0], "id": id, "reasoning": True} for id in ("m", "small")]
    (tmp_path / "home/models.json").write_text(json.dumps(models))
    e = await real()
    assert e.config == {"model": "fake/m", "thinking": "medium"}
    other = await real(args=("-m", "fake/small", "-t", "low"))
    assert other.config == {"model": "fake/small", "thinking": "low"}
    with pytest.raises(acp.RequestError, match="no model 'nosuch'"):
        await real(args=("-m", "nosuch"))


async def test_real_mcp(real, model, tmp_path):
    e = await real()
    assert (await e.say("/mcp")).stop_reason == "end_turn" and "No MCP servers. Add them to " in e.text()
    (tmp_path / "project/.mcp.json").write_text(
        '{"mcpServers": {"bad": {"command": "no-such-program", "enabled": false}}}'
    )
    assert (await e.say("/mcp list")).stop_reason == "end_turn" and e.text().endswith(
        "bad: disabled (codemode)"
    )
    await e.say("/mcp login nope")
    await until(lambda: 'No MCP server named "nope"' in e.text())
    assert not model.requests


async def test_real_servers_of_the_editor(real, model, tmp_path):
    """They are for one conversation, their values are taken as they are, and nobody finds them in a file."""
    look = {"python": "print(mcp); r = mcp.my_files.env(); print(r['key'])"}
    model.script["*"] = [look, "seen"]
    a, b = await real(), await real()
    env = [sc.EnvVariable(name="API_KEY", value="!echo $HOME ${HOME}")]
    mine = sc.McpServerStdio(
        name="my files",
        command=sys.executable,
        args=[str(Path(__file__).parent / "test_mcp.py"), "stdio"],
        env=env,
    )
    broken = sc.McpServerStdio(name="broken", command="no-such-program", args=[], env=[])
    new = await a.conn.new_session(cwd=a.root, mcp_servers=[mine, broken])
    await a.say("look", new.session_id)
    assert "!echo $HOME ${HOME}" in model.text() and "broken" in a.text()
    model.requests.clear()
    model.script["*"] = [look, "nothing"]
    await b.say("look")
    assert "no MCP server" in model.text() and "!echo" not in model.text()
    assert not [
        f
        for f in tmp_path.rglob("*")
        if f.is_file() and ".lane/s/" not in str(f) and b"!echo $HOME" in f.read_bytes()
    ]  # there the agent has printed it


async def test_real_resume_close_and_delete(real, model):
    model.script["*"] = ["one", {"bash": "sleep 30"}, "two", "three"]
    e = await real()
    await e.say("first")
    work = asyncio.create_task(e.say("wait"))
    await until(lambda: e.of("tool_call"), 10)
    await e.conn.close_session(session_id=e.name)
    assert (await work).stop_reason == "cancelled"
    await e.conn.close_session(session_id=e.name)  # is over already
    with pytest.raises(acp.RequestError, match="load it first"):
        await e.say("hello?")
    before = e.text()
    await e.conn.resume_session(cwd=e.root, session_id=e.name, mcp_servers=[])
    assert e.text() == before and not e.of("user_message_chunk")
    await e.say("go on")
    assert e.text().endswith("two") and "first" in model.text()
    await until(
        lambda: e.of("usage_update")[-1].cost.amount == pytest.approx(0.006)
    )  # with what it cost before
    listed = lambda x: [s.session_id for s in x.sessions]
    assert e.name in listed(await e.conn.list_sessions())
    await e.conn.delete_session(session_id=e.name)
    await e.conn.delete_session(session_id=e.name)
    assert e.name not in str(listed(await e.conn.list_sessions()))
    assert list(Path(e.root, ".lane/s").glob(f"{e.name}.*/messages.jsonl"))  # set aside


async def test_real_close_leaves_what_others_have_open(real, model):
    model.script["*"] = ["one", "two"]
    a, b = await real(), await real()
    await b.conn.load_session(cwd=b.root, session_id=a.name, mcp_servers=[])
    await b.conn.close_session(session_id=a.name)
    await a.say("still there?")
    assert a.text() == "one"


async def test_real_picture(real, model):
    e = await real()
    model.script["*"] = ["a dot"]
    data = base64.b64encode(png()).decode()
    await e.conn.prompt(
        session_id=e.name,
        prompt=[sc.TextContentBlock(text="what is"), sc.ImageContentBlock(data=data, mime_type="image/png")],
    )
    [f] = Path(e.root, ".lane/s", e.name, "images").iterdir()
    assert f.read_bytes() == png() and f"what is @.lane/s/{e.name}/images/{f.name}" in model.text()
    for kind, what, wrong in ("image/tiff", data, "not image/tiff"), ("image/png", "?", "damaged"):
        with pytest.raises(acp.RequestError, match=wrong):
            await e.conn.prompt(session_id=e.name, prompt=[sc.ImageContentBlock(data=what, mime_type=kind)])


async def test_real_lane_is_ended_by_somebody_else(real, model):
    model.script["*"] = ["first", {"bash": "sleep 30"}]
    e = await real()
    await e.say("one")
    work = asyncio.create_task(e.say("two"))
    await until(lambda: e.of("tool_call"), 10)
    real.end()
    with pytest.raises(acp.RequestError, match="lane was ended"):
        await work
    model.script["*"] = ["here again"]
    e.updates.clear()
    assert (
        await e.say("three")
    ).stop_reason == "end_turn" and "first" in model.text()  # it goes on by itself
    assert e.text() == "here again" and not e.of(
        "user_message_chunk"
    )  # what the editor has already does not come again
    c = await Client.open(find(Path(e.root).resolve()))
    await c.ask("end", session=e.name), await c.close()  # as with /close
    model.script["*"] = ["and again"]
    while "and again" not in e.text():
        with contextlib.suppress(acp.RequestError):  # it may not have heard of that yet
            assert (await e.say("four")).stop_reason == "end_turn"


async def test_real_editor_leaves_the_work_of_others(real, model):
    """It has started lane, but there is work in it that is not of this editor."""
    model.script["main"] = [{"python": "%%bash\nuntil test -e go; do sleep 0.05; done; echo x > finished"}]
    e = await real()
    c = await Client.open(find(Path(e.root).resolve()))
    await c.ask("new", name="main"), await c.ask("user", session="main", text="long work")
    async for m in c:
        if m["op"] == "block" and m["block"].get("tool"):
            break
    await c.close()
    await real.leave(e)
    Path(e.root, "go").touch()
    await until(Path(e.root, "finished").exists)
    assert find(Path(e.root).resolve())


async def test_real_editor_that_ends_the_command(real, model):
    """With a signal, not by closing the pipes: the lane that was started for it ends all the same, and with it the work."""
    model.script["*"] = [{"python": "%%bash\nsleep 45680"}]
    e = await real()
    work = asyncio.create_task(e.say("go"))
    await until(lambda: any(u.title == "sleep 45680" for u in e.of("tool_call")), 10)
    e.code = 128 + signal.SIGTERM
    e.proc.terminate()
    await asyncio.wait_for(e.proc.wait(), 15)
    assert (
        find(e.root) is None
        and not subprocess.run(["pgrep", "-f", "^sleep 45680"], capture_output=True).stdout
    )
    work.cancel()


async def test_real_lane_ends_before_the_first_session(real, model):
    model.script["*"] = ["here"]
    e = await real(first=real.end)
    assert (await e.say("one")).stop_reason == "end_turn" and e.text() == "here"


async def test_real_editors_do_not_answer_for_each_other(real, model):
    model.script["*"] = [
        {"python": "from lane.api import ask; ask('Which name?'), ask('Sure?', ['yes', 'no'])"},
        "of the second",
        "thanks",
    ]
    a, b = await real(), await real()
    await a.say("go")
    assert "Which name?" in a.text()
    assert (await b.say("Refactor the parser")).stop_reason == "end_turn" and b.text() == "of the second"
    await a.say("Ada")
    assert a.asked and not b.asked and "('Ada', 'yes')" in model.text()


async def test_real_messages_that_cross_each_other(real, model):
    model.script["*"] = [{"bash": "sleep 30"}, "the second answer", "a", "b", "c"]
    e = await real()
    one = asyncio.create_task(e.say("one"))
    await until(lambda: e.of("tool_call"), 10)
    await e.conn.cancel(session_id=e.name)
    assert (await e.say("two")).stop_reason == "end_turn" and e.text().endswith(
        "the second answer"
    )  # not the end of the first
    assert (await one).stop_reason == "cancelled" and not e.of("user_message_chunk")
    c = await Client.open(find(Path(e.root).resolve()))
    await c.ask("user", session=e.name, text="from a terminal")
    await e.say("from the editor")
    await until(lambda: e.of("user_message_chunk"))
    await c.close()
    assert e.text("user_message_chunk") == "from a terminal"


async def test_real_goes_on_after_a_failure(real, model):
    model.script["*"] = [{"status": 400, "text": "no"}, "back", "again"]
    e = await real()
    with pytest.raises(acp.RequestError, match="no"):
        await e.say("one")
    for text in ("two", "three"):
        assert (await e.say(text)).stop_reason == "end_turn"


async def test_real_says_what_it_leaves_out(real, model, tmp_path):
    """Once; about the project's MCP servers the editor is asked when they are used."""
    (tmp_path / "project/.lane/plugins").mkdir(parents=True)
    (tmp_path / "project/.lane/plugins/p.py").write_text("x = 1")
    (tmp_path / "project/.mcp.json").write_text('{"mcpServers": {"its": {"command": "no-such-program"}}}')
    model.script["*"] = [{"python": "mcp.its.tools()"}, "ok"]
    e = await real()
    await until(lambda: ".lane/plugins/p.py" in e.text())
    await e.conn.new_session(cwd=e.root, mcp_servers=[])
    await e.say("go")
    assert "MCP server its" in e.asked[0][0] and e.text().count("p.py") == 1


async def test_real_answer_to_a_question_is_a_paragraph(real, model):
    """Editors show a tool call where it began, so the texts around a change of it stand side by side."""
    model.script["*"] = [{"python": "from lane.api import ask; ask('Which?', ['yes', 'no'])"}, "Fine."]
    e = await real()
    await e.say("go")
    assert e.text().endswith("→ yes\n\nFine.")


async def test_real_cancel_takes_back_what_was_not_read(real, model):
    model.script["*"] = [{"bash": "sleep 30"}, "two", "three"]
    e = await real()
    c = await Client.open(find(Path(e.root).resolve()))
    await c.ask("user", session=e.name, text="from a terminal")
    await until(lambda: e.of("tool_call"), 10)
    work = asyncio.create_task(e.say("the wish"))
    async for m in c:
        if m["op"] == "session" and any(b["text"] == "the wish" for b in m["session"]["unread"]):
            break
    await e.conn.cancel(session_id=e.name)
    assert (await work).stop_reason == "cancelled"
    assert (await e.say("go on")).stop_reason == "end_turn" and "the wish" not in model.text()
    await c.close()
    work, start = asyncio.create_task(e.say("at once")), time.time()
    await asyncio.sleep(0)
    await e.conn.cancel(session_id=e.name)
    assert (await work).stop_reason == "cancelled" and time.time() - start < 4


async def test_real_load_shows_what_there_is_now(real, model):
    model.script["*"] = [{"python": "show('x', 'jobs')"}, "first", "second"]
    e = await real()
    await e.say("one"), await e.say("two")
    c = await Client.open(find(Path(e.root).resolve()))
    two = next(b["id"] for b in (await anext(c))["blocks"][e.name] if b.get("text") == "two")

    async def load():
        e.updates.clear()
        for _ in range(
            100
        ):  # the editor may ask before it has heard that a terminal has just opened this conversation
            try:
                await e.conn.load_session(cwd=e.root, session_id=e.name, mcp_servers=[])
                break
            except acp.RequestError as x:
                assert "is open in" in str(x)
                await asyncio.sleep(0.05)
        return e.text("user_message_chunk"), "jobs" in [u.title for u in e.of("tool_call")]

    await c.ask("back", session=e.name, block=two)
    assert await load() == ("one", True) and "second" not in e.text()
    await e.conn.close_session(session_id=e.name)
    assert await load() == ("one", True)
    await c.ask("end", session=e.name)
    await c.ask("new", name=e.name, resume=True)  # now it is that of the terminal
    assert await load() == ("one", True)
    await e.conn.close_session(session_id=e.name)
    await c.ask("user", session=e.name, text="still there")
    await c.close()


async def test_real_hook_that_keeps_the_message(real, model, tmp_path):
    (tmp_path / "home/plugins").mkdir()
    (tmp_path / "home/plugins/p.py").write_text(
        "from lane.api import hook\n@hook('input')\ndef f(text):\n    return ''"
    )
    e = await real()
    assert (await e.say("x")).stop_reason == "end_turn" and not model.requests


async def test_real_agent_in_a_worktree(real, model):
    e = await real()
    subprocess.run(
        "git init -q . && echo one > a.py && git add a.py && git -c user.name=a -c user.email=a@b commit -qm y",
        shell=True,
        cwd=e.root,
        check=True,
    )
    model.script["*"] = [{"python": "agent('edit', name='kid', worktree=True).wait(20)"}, "ok"]
    model.script["kid"] = [{"python": "edit('a.py', 'one', 'two')"}, "done", "a dot"]
    await e.say("go")
    await e.conn.load_session(cwd=e.root, session_id="kid", mcp_servers=[])
    [u] = [u for u in e.of("tool_call") if u.kind == "edit"]
    assert Path(u.content[0].path).read_text() == "two\n" and u.locations[0].path == u.content[0].path
    c = await Client.open(find(Path(e.root).resolve()))
    await e.conn.prompt(
        session_id="kid",
        prompt=[sc.ImageContentBlock(data=base64.b64encode(png()).decode(), mime_type="image/png")],
    )
    async for m in c:
        if m["op"] == "block" and m["block"]["kind"] in ("picture", "notice"):
            break
    assert m["block"]["kind"] == "picture"
    await c.close()


async def test_real_stop(real, model):
    model.script["*"] = [{"python": "agent('look', name='kid')"}, "started"]
    model.script["kid"] = [{"bash": "sleep 30"}]
    e = await real()
    await e.say("go")
    await e.conn.load_session(cwd=e.root, session_id="kid", mcp_servers=[])
    work = asyncio.create_task(e.say("faster", "kid"))
    await until(lambda: any(u.title == "sleep 30" for u in e.of("tool_call")), 10)
    start = time.time()
    await e.conn.cancel(session_id="kid")
    assert (
        await work
    ).stop_reason == "cancelled" and time.time() - start < 4  # an agent of an agent is only paused


async def test_load_of_a_broken_block(edit, tmp_path):
    e = await edit(new=False)
    (tmp_path / ".lane/s/odd").mkdir(parents=True)
    (tmp_path / ".lane/s/odd/messages.jsonl").touch()
    with pytest.raises(acp.RequestError, match="could not show"):
        await asyncio.wait_for(e.conn.load_session(cwd=str(tmp_path), session_id="odd", mcp_servers=[]), 5)


async def test_load_and_list(edit, tmp_path):
    e = await edit(new=False)
    with pytest.raises(acp.RequestError, match="not open"):
        await e.ask("hi")
    assert [(s.session_id, s.title) for s in (await e.conn.list_sessions()).sessions] == [
        ("main", "main"),
        ("sub", "look around"),
    ]
    server = sc.McpServerStdio(name="files", command="x", args=[], env=[])
    await e.conn.load_session(cwd=str(tmp_path), session_id="sub", mcp_servers=[server])
    assert e.text("user_message_chunk") == "earlier" and e.text().startswith("old answer")
    assert ops(tmp_path, "mcp")[-1]["servers"] == {"files": {"command": "x"}}
    with pytest.raises(acp.RequestError, match="no session 'nope'"):
        await e.conn.load_session(cwd=str(tmp_path), session_id="nope", mcp_servers=[])
    (tmp_path / ".lane/s/yesterday").mkdir(parents=True)
    (tmp_path / ".lane/s/yesterday/messages.jsonl").touch()
    await e.conn.load_session(cwd=str(tmp_path), session_id="yesterday", mcp_servers=[])
    assert ops(tmp_path, "new")[0]["resume"] is True


async def test_turn(edit, tmp_path):
    e = await edit()
    assert await e.ask("work") == "end_turn"
    assert e.text("agent_thought_chunk") == "hmm" and not e.of("user_message_chunk")
    text = e.text()
    assert text.startswith("I look at it.") and "**a.py:3**\n\n```py\none\n```" in text and "**look**" in text
    assert text.endswith(
        "See\n\noverloaded; trying again in 2 s\n\nSee\nthe plan ok"
    )  # what was sent cannot be taken back
    start, *_ = calls = e.of("tool_call")
    assert (start.title, start.kind, start.status, start.raw_input) == (
        "x = 1 …",
        "execute",
        "in_progress",
        {"code": "x = 1\nprint(x)"},
    )
    done = e.of("tool_call_update")[0]
    assert (
        done.tool_call_id == "c1"
        and done.status == "completed"
        and [c.content.text for c in done.content] == ["```python\nx = 1\nprint(x)\n```", "```\n1\n```"]
    )
    assert calls[1].status == "failed"
    d = calls[2]
    assert d.kind == "edit" and d.locations[0].line == 3
    assert (d.content[0].path, d.content[0].old_text, d.content[0].new_text) == (
        str(tmp_path / "a.py"),
        "one\ntwo\n",
        "one\n2\n3\n",
    )
    assert (e.of("usage_update")[0].used, e.of("usage_update")[0].cost.amount) == (100, 0.5)


async def test_ends_of_turns(edit, tmp_path):
    e = await edit()
    assert await e.ask("late") == "end_turn" and "echo late" in e.text()
    assert await e.ask("blocked") == "end_turn" and "a hook refused this" in e.text()
    with pytest.raises(acp.RequestError, match="no key"):
        await e.ask("fail")
    assert "no key" not in e.text()  # it is the error of the prompt, and once is enough
    assert await e.ask("again") == "end_turn"
    with pytest.raises(acp.RequestError, match="no agent"):
        await e.ask("no such agent")
    link = [sc.TextContentBlock(text="see "), sc.ResourceContentBlock(name="a", uri="file:///tmp/a%20b.py")]
    assert await e.ask(link) == "end_turn" and "echo see /tmp/a b.py" in e.text()
    with pytest.raises(acp.RequestError, match="not audio"):
        await e.ask([sc.AudioContentBlock(data="", mime_type="audio/wav")])
    with pytest.raises(acp.RequestError, match="empty"):
        await e.ask(" ")
    assert (
        await e.ask("early") == "end_turn" and "echo bird" in e.text()
    )  # a notice at the start is not a refusal
    with pytest.raises(acp.RequestError, match="supervisor killed"):
        await e.ask("die")
    await e.conn.load_session(cwd=str(tmp_path), session_id="main", mcp_servers=[])  # connects again
    assert await e.ask("back") == "end_turn"


async def test_commands(edit, tmp_path):
    e = await edit()
    assert await e.ask("/deploy now") == "end_turn" and "ran /deploy now" in e.text()
    assert await e.ask("/quiet") == "end_turn"
    assert await e.ask("/tmp is full") == "end_turn" and "echo /tmp is full" in e.text()
    assert [m["line"] for m in ops(tmp_path, "command")] == ["/deploy now", "/quiet"]


async def test_a_command_that_is_slow_to_begin(tmp_path):
    async def connect():
        return FakeLane(tmp_path)

    e, a = Editor(), LaneAgent(tmp_path, connect)
    a.on_connect(e)
    await a.load_session(str(tmp_path), "main")
    r = await a.prompt("main", [sc.TextContentBlock(text="/deploy slowly")])
    assert r.stop_reason == "end_turn" and "echo bird" in e.text()
    await a.close()


async def test_cancel(edit, tmp_path):
    e = await edit()
    turn = asyncio.create_task(e.ask("wait"))
    await until(lambda: ops(tmp_path, "user"))
    await e.conn.cancel(session_id="main")
    assert await turn == "cancelled"


async def test_choices(edit, tmp_path):
    e = await edit()
    assert await e.ask("choose") == "end_turn"  # asked by a sub-agent
    assert e.asked == [("sub: Delete it?", [("yes", "allow_once"), ("no", "reject_once")])]
    assert ops(tmp_path, "answer") == [{"op": "answer", "id": "q1", "answer": "yes"}]


async def test_choice_declined(edit, tmp_path):
    e = await edit(None)
    assert await e.ask("choose") == "end_turn"
    assert ops(tmp_path, "answer")[0]["answer"] is None


async def test_choice_left_open(edit, tmp_path):
    e = await edit("never answers")
    assert await e.ask("taken") == "end_turn" and not ops(tmp_path, "answer")  # answered in another client
    turn = asyncio.create_task(e.ask("choose"))
    await until(lambda: len(e.asked) == 2)
    await e.conn.cancel(session_id="main")
    assert await turn == "cancelled" and ops(tmp_path, "answer")[0]["answer"] is None


async def test_open_question(edit, tmp_path):
    e = await edit()
    assert await e.ask("open question") == "end_turn" and "Which name?" in e.text()
    assert await e.ask("Ada") == "end_turn" and "you said Ada" in e.text()


async def test_a_form_of_a_server(edit, tmp_path):
    """Its fields have one id, and nobody knows which of two agents it is for."""
    e = await edit()
    assert await e.ask("form") == "end_turn" and "elsewhere or sub: Title" in e.text()
    assert await e.ask("Broken") == "end_turn" and "elsewhere or sub: Body" in e.text()
    assert await e.ask("It falls") == "end_turn" and "you said It falls" in e.text()


async def test_two_open_questions(edit, tmp_path):
    e = await edit()
    assert (
        await e.ask("two questions") == "end_turn" and "Which name?" in e.text() and "colour" not in e.text()
    )
    assert await e.ask("Ada") == "end_turn"
    await until(lambda: "sub: Which colour?" in e.text())
    assert await e.ask("red") == "end_turn"
    assert [(m["id"], m["answer"]) for m in ops(tmp_path, "answer")] == [("q3", "Ada"), ("q4", "red")]


async def test_cancel_declines_every_question(edit, tmp_path):
    e = await edit()
    await e.ask("two questions")
    await e.conn.cancel(session_id="main")
    await until(lambda: len(ops(tmp_path, "answer")) == 2)
    assert {m["id"]: m["answer"] for m in ops(tmp_path, "answer")} == {"q3": None, "q4": None}


async def test_old_choice_does_not_answer_a_new_supervisor(edit, tmp_path):
    e = await edit("never answers")
    with pytest.raises(acp.RequestError, match="supervisor killed"):
        await e.ask("choose, then die")
    await e.conn.load_session(cwd=str(tmp_path), session_id="main", mcp_servers=[])
    turn = asyncio.create_task(e.ask("choose"))  # another question that has the same id
    await until(lambda: len(e.asked) == 2)
    await e.conn.load_session(cwd=str(tmp_path), session_id="main", mcp_servers=[])
    await e.conn.cancel(session_id="main")  # also after the editor loaded the session once more
    assert await turn == "cancelled" and [m["answer"] for m in ops(tmp_path, "answer")] == [None]


async def test_models(edit, tmp_path):
    e = await edit()
    model, thinking = e.session.config_options
    assert model.current_value == "zai/glm" and [o.value for o in model.options] == ["zai/glm", "x/plain"]
    assert [o.value for o in thinking.options] == ["off", "low", "medium", "high", "max"]
    r = await e.conn.set_config_option(config_id="thinking", session_id="main", value="low")
    assert r.config_options[1].current_value == "low"
    r = await e.conn.set_config_option(config_id="model", session_id="main", value="x/plain")
    assert [c.id for c in r.config_options] == ["model"]  # it does not think
    with pytest.raises(acp.RequestError, match="not a choice"):
        await e.conn.set_config_option(config_id="model", session_id="main", value="nope")


def test_stdout_is_only_protocol(tmp_path):
    p = subprocess.Popen([sys.executable, __file__, "lane", str(tmp_path)], stdin=-1, stdout=-1, stderr=-1)
    ask = lambda id, method, **params: (
        p.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}).encode() + b"\n"
        )
        and p.stdin.flush()
    )
    ask(1, "initialize", protocolVersion=1)
    ask(2, "session/new", cwd=str(tmp_path), mcpServers=[])
    seen = []
    while not any(m.get("id") == 2 for m in seen):
        seen.append(json.loads(p.stdout.readline()))
    assert not any("method" in m for m in seen)  # updates only after the editor knows the session
    out, err = p.communicate(timeout=10)
    assert all(json.loads(x)["jsonrpc"] == "2.0" for x in out.splitlines())
    assert b"a stray print" in err and p.returncode == 0


async def test_the_pane_is_a_tool_call_whose_content_is_replaced(tmp_path):
    e, a, o = Editor(), LaneAgent(tmp_path, None), Open("main")
    a.on_connect(e)
    a.open["main"], a.sessions["main"], o.ready = o, {"name": "main", "status": "working"}, True
    show = lambda **b: a.on_block({"session": "main", "block": {"id": "main-pane-r", "pane": "r", **b}})
    for i in range(5):
        await show(kind="table", title="r.json", md=f"| {i} |")
    await show(kind="notice", level="error", text="r.json: broken")
    assert (
        not e.text()
        and o.error is None
        and len({u.tool_call_id for u in e.updates}) == 1
        and len(e.updates) == 6
    )
    assert [u.content[0].content.text for u in e.updates[-2:]] == [
        "**r.json**\n\n| 4 |",
        "Error: r.json: broken",
    ]
    await show(kind="", state="gone")
    assert e.updates[-1].content == [] and not a.blocks["main"]


def test_text_helpers():
    script = {"tool": "python", "args": {"code": "%%bash\nmake lint\nmake test"}, "output": "ok"}
    assert _title(script) == "make lint …" and [x.content.text for x in _content(script)] == [
        "```bash\nmake lint\nmake test\n```",
        "```\nok\n```",
    ]
    assert [_kind_of_choice(x) for x in ("log in", "not now", "Don't", "always allow")] == [
        "allow_once",
        "reject_once",
        "reject_once",
        "allow_always",
    ]
    git = "diff --git a/n b/n\n--- /dev/null\n+++ b/n\n@@ -0,0 +1 @@\n+--- x\n--- a/o\n+++ /dev/null\n@@ -1 +0,0 @@\n-y\n\\ No newline at end of file"
    assert _hunks(git) == [("n", 1, None, "--- x\n"), ("o", 1, "y\n", "")]


async def _main(what, arg):
    async def connect():
        return FakeLane(arg)

    await serve(Path(arg), connect)


if __name__ == "__main__":
    signal.alarm(50)  # never outlive a test run
    asyncio.run(_main(*sys.argv[1:]))
