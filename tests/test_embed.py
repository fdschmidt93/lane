"""Agents inside a Python program: real supervisors and sessions, a fake model behind a local port."""

import asyncio
import copy
import dataclasses
import enum
import json
import os
import pickle
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import anyio
import pytest
from pydantic import BaseModel

import lane
from lane import cli, embed
from lane.core import config
from lane.core.conversations import Conversations

boxed = pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")


class Finding(BaseModel):
    file: str
    line: int


@pytest.fixture
def project(tmp_path):
    return tmp_path / "project"


def ours(project):
    """Processes of lane that work for this project."""
    return subprocess.run(["pgrep", "-f", str(project)], capture_output=True, text=True).stdout.split() + [
        p for p in os.listdir("/proc") if p.isdigit() and _cwd(p).startswith(str(project))
    ]


def _cwd(p):
    try:
        return os.readlink(f"/proc/{p}/cwd")
    except OSError:
        return ""


def lanes():
    """Process ids of the lanes that this program has started, the newest last."""
    found = subprocess.run(
        ["pgrep", "-P", str(os.getpid()), "-f", "supervisor import embedded"], capture_output=True, text=True
    )
    return [int(p) for p in found.stdout.split()]


def test_run(model, project):
    code = "from lane.api import ask\nprint(1 + 1, ask('Which?'))\nshow([{'order': 7}], 'jobs')\nshow('x', 'jobs')\nshow([{'order': 8}], 'gone')\nshow(None, 'gone')"
    model.script["run"] = [{"python": code}, "It is two."]
    seen = []
    r = lane.run(
        "What is 1+1?", project, input={"a": "ü"}, instructions="Speak plainly.", on_block=seen.append
    )
    assert r == "It is two." and isinstance(r, str) and r.data is None and r.session == "run"
    assert r.cost == pytest.approx(0.004) and r.tokens == {
        "input": 2000,
        "cached": 0,
        "written": 0,
        "output": 200,
    }
    user, tool = (b for b in r.blocks if b["kind"] != "text" and "pane" not in b)
    assert (user["kind"], tool["output"].split()[:2]) == ("user", ["2", "None"])  # nobody is there to answer
    assert seen[-1]["md"] == "It is two." and seen[-1]["session"] == "run"
    # what is in the pane is replaced as a whole
    (pane,) = (b for b in r.blocks if "pane" in b)
    assert pane["md"] == "x" and "columns" not in pane
    assert [(b["pane"], b.get("state")) for b in seen if "pane" in b][-1] == ("gone", "gone")
    sent = model.requests[0]["messages"]
    assert (
        sent[1]["content"] == 'What is 1+1?\n\n<input>\n{"a": "ü"}\n</input>'
        and "Speak plainly." in sent[0]["content"]
    )
    assert not ours(project)
    for same in pickle.loads(pickle.dumps(r)), copy.deepcopy(r), copy.copy(r):  # it can be kept
        assert isinstance(same, lane.Reply) and same == r
        assert (same.cost, same.blocks, same.session) == (r.cost, r.blocks, "run")


def test_a_conversation_and_its_continuation(model, project):
    model.script["run"] = [{"python": "x = 5"}, "a first answer of some words", "second answer"]
    with lane.open(project) as a:
        pieces = []
        for piece in a.stream("one"):  # whoever reads slowly gets all of it, too
            time.sleep(0 if pieces else 0.5)
            pieces.append(piece)
        assert len(pieces) > 1 and "".join(pieces) == "a first answer of some words" == a.reply
        r = a.ask("two")
        assert (
            r == "second answer"
            and len(r.blocks) == 2
            and r.cost == pytest.approx(0.002)
            and len(a.blocks) > 4
        )
        assert a.session == "run"
    model.script["run-2"], model.script["run"] = ["other"], ["third"]
    assert lane.run("new", project).session == "run-2"
    assert lane.run("three", project, session="run") == "third"
    assert "first answer" in model.text() and "two" in model.text()
    with pytest.raises(lane.Failed, match="no conversation 'nope'"):
        lane.run("x", project, session="nope")


def test_checked_values(model, project):
    model.script["run"] = [
        'Here it is:\n```json\n[{"file": "a.py", "line": "x"}]\n```',
        '[{"file": "a.py", "line": 3}]',
        "no idea",
        "{}",
        '{"n": 7}',
        "no",
        "no",
        "no",
        "plain words",
    ]
    with lane.open(project) as a:
        r = a.ask("findings", list[Finding])
        assert r.data == [Finding(file="a.py", line=3)]
        assert (
            '"line"' in model.requests[0]["messages"][-1]["content"]
            and "valid integer" in model.requests[1]["messages"][-1]["content"]
        )
        r = a.ask("n", {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]})
        assert r.data == {"n": 7} and "'n' is a required property" in model.text()
        n = len(model.requests)
        with pytest.raises(lane.Failed, match="does not fit") as e:
            a.ask("n", int)
        assert len(model.requests) == n + 3 and e.value.kind == "answer" and e.value.reply == "no"
        assert a.ask("text", str).data == "plain words"
        with pytest.raises(ValueError, match="not a valid JSON schema"):  # nothing is fetched
            a.ask("x", {"$ref": "https://example.invalid/x"})
        for nothing in "", None:  # it would wait for ever
            with pytest.raises(ValueError, match="a question is a text"):
                a.ask(nothing)
        assert len(model.requests) == n + 4
    tree = {"type": "array", "items": {"$ref": "#"}}
    assert embed.checker(tree)[1]("[[], [[]]]") == [[], [[]]]
    with pytest.raises(ValueError, match="not JSON"):
        embed.checker({})[1]("NaN")


def test_a_value_in_several_answers(model, project):
    """One that was cut at the output limit is whole; if it answers again when a job has ended, the last that fits counts."""
    later = {"python": "bg(bash, 'sleep 0.3', name='tests')"}
    model.script["run"] = [
        {"say": "[1, ", "finish": "length"},
        {"say": "2, ", "finish": "length"},
        "3]",
        later,
        '{"n": 3}',
        "Nothing to add.",
        later,
        '{"n": 4}',
        '{"n": 5}',
    ]
    with lane.open(project) as a:
        r = a.ask("Count.", list[int])
        assert r == "[1, 2, 3]" and r.data == [1, 2, 3]
        assert a.ask("x", dict).data == {"n": 3} and a.ask("x", dict).data == {"n": 5}


class Size(enum.Enum):
    small, big = "s", "b"


@dataclasses.dataclass
class Order:
    number: int


def test_functions_of_the_program(model, project):
    calls = []

    def find(order: Order, *, full: bool = False) -> dict:
        """Find an order.

        More about it."""
        calls.append(order)
        return {"n": order, "full": full}

    async def slow(x=1):
        await asyncio.sleep(0.05)
        return x

    def prompt(size: Size = Size.big, of: list[Finding] | None = None):  # lane has one of that name, too
        """Our prompts."""
        return [size.value, of]

    code = """
        import inspect
        print(find({"number": 3}, full=True), slow(), slow("ü"), inspect.signature(find), find.__doc__.splitlines()[0])
        print(prompt("s", [{"file": "a", "line": 1}]), prompt.__doc__)
        write(me.folder / "lib/orders.py", "from lane.api import find\\ndef helper(n): return find({'number': n})['n']['number']\\n")
        print(agent("use it", name="kid").wait(20))
    """
    model.script["run"] = [{"python": textwrap.dedent(code)}, "ok"]
    model.script["kid"] = [{"python": "import orders; print(orders.helper(9))"}, "kid is done"]
    r = lane.run("go", project, tools=[find, slow, prompt])
    out = next(b["output"] for b in r.blocks if b["kind"] == "tool")
    assert (
        "{'n': {'number': 3}, 'full': True} 1 ü (order: Order, *, full: bool = False) -> dict Find an order."
        in out
    )
    assert "['s', [{'file': 'a', 'line': 1}]] Our prompts." in out
    assert "Finding: {" in out and 'Size: {"enum": ["s", "b"]' in out
    assert "kid is done" in out and calls[-1] == Order(9)
    assert (
        "find(order: Order, *, full: bool = False) -> dict  # Find an order."
        in model.requests[0]["messages"][0]["content"]
    )
    assert r.cost == pytest.approx(0.008)  # with the subagent
    with pytest.raises(TypeError, match="a function with a name"):
        lane.run("x", project, tools=[lambda: 1])
    with pytest.raises(ValueError, match="two tools have the name slow"):
        lane.run("x", project, tools=[slow, find, slow])


def test_every_error_of_a_function_arrives(model, project):
    """Else the agent would wait for ever."""

    class Mute(Exception):
        def __str__(self):
            raise RuntimeError

    def bad(what: int):
        if what == 1:
            return object()
        raise {2: KeyError("no such thing"), 3: subprocess.SubprocessError("no such thing"), 4: Mute()}[what]

    async def ends(how):
        async with asyncio.TaskGroup() as g:
            if how == "group":
                g.create_task(asyncio.sleep(0)), g.create_task(real())
            else:
                raise asyncio.CancelledError("over")

    async def real():
        raise ValueError("the reason")

    code = """
        for f in (lambda: bad(1), lambda: bad(2), lambda: bad(3), lambda: bad(4), lambda: bad(), lambda: bad("x"), lambda: bad({1}), lambda: ends("cancel"), lambda: ends("group")):
            try: f()
            except Exception as e: print(type(e).__name__, e)
    """
    model.script["run"] = [{"python": textwrap.dedent(code)}, "ok"]
    r = lane.run("go", project, tools=[bad, ends], timeout=20)
    out = next(b["output"] for b in r.blocks if b["kind"] == "tool")
    for line in (
        "RuntimeError PydanticSerializationError",
        "KeyError 'no such thing'",
        "RuntimeError SubprocessError: no such thing",
        "Mute: it does not say what",
        "TypeError missing a required argument: 'what'",
        "ValidationError",
        "TypeError bad takes plain JSON values",
        "RuntimeError CancelledError: over",
        "ValueError: the reason",
    ):
        assert line in out, out


async def test_async_steer_stop_and_questions(model, project):
    asked = []

    async def answer(question, options):
        asked.append((question, options))
        return "blue"

    model.script["run"] = [
        {"python": "from lane.api import ask; ask('Which?', ['red', 'blue'])"},
        "blue it is",
        {"bash": "until [ -e go ]; do sleep 0.05; done"},
        "steered",
        {"bash": "sleep 60"},
        "after",
    ]
    async with lane.aopen(project, answer=answer) as a:
        assert await a.ask("go") == "blue it is" and asked == [("Which?", ["red", "blue"])]
        task = asyncio.create_task(a.ask("go"))
        await at_work(a)
        with pytest.raises(RuntimeError, match="still at work"):
            await a.ask("x")
        await a.steer("think of the children")
        (project / "go").touch()
        assert await task == "steered" and "think of the children" in model.text()
        task = asyncio.create_task(a.ask("go"))
        await at_work(a)
        await a.stop()
        with pytest.raises(lane.Failed, match="stopped") as e:
            await task
        assert e.value.kind == "stopped"
        assert await a.ask("go on") == "after"


def test_timeout_stops_the_agent_first(model, project):
    model.script["run"] = [
        "ready",
        {"say": "a long answer " * 20, "pace": 50},
        {"bash": "sleep 987654", "wait": 100},
        "later",
    ]
    sleeping = lambda: subprocess.run(["pgrep", "-f", "sleep 987654"], capture_output=True).stdout
    with lane.open(project) as a:
        assert a.ask("are you there?") == "ready"  # what it needs to start does not count
        with pytest.raises(lane.TimedOut, match="no answer within 1 s") as e:  # half a text is none
            a.ask("go", timeout=1)
        assert e.value.reply.startswith("a long")
        with pytest.raises(TimeoutError, match="within 1 s") as e:
            a.ask("go", timeout=1)
        assert (
            isinstance(e.value, lane.Failed)
            and e.value.kind == "timeout"
            and e.value.reply.cost > 0
            and not sleeping()
        )
        assert a.ask("go on", timeout=20) == "later"
        assert (
            "[stopped as its time of 1 s was over]" in model.text() and "by the user" not in model.text()
        )  # nor does the agent think that it was you
        with pytest.raises(TimeoutError):  # before it has even begun
            a.ask("go", timeout=0)


async def at_work(a):
    """Wait until it runs a tool."""
    async with asyncio.timeout(20):
        while not any(b["kind"] == "tool" and b.get("state") == "running" for b in a.blocks.values()):
            await asyncio.sleep(0.02)


async def test_a_question_after_one_that_was_left(model, project):
    """What was left ends first; its end is not that of the next question, and that is not lost in it."""
    model.script["run"] = [{"bash": "sleep 30", "wait": 30}, "one", "two " * 50, "three"]
    async with lane.aopen(project) as a:
        task = asyncio.create_task(a.ask("go"))
        await at_work(a)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await a.ask("now this", timeout=20) == "one"
        async for _ in a.stream("write"):
            break
        assert await a.ask("and?", timeout=20) == "three"


def test_after_the_lane_has_ended(model, project):
    with lane.open(project) as a:
        assert a.ask("x") == "done"
        os.kill(lanes()[-1], signal.SIGKILL)
        for f in (lambda: a.ask("x", timeout=9), lambda: a.steer("x"), a.stop):
            with pytest.raises(lane.Failed, match="lane has ended"):
                f() or f()
        assert lane.run("x", project) == "done"  # with another one
    with pytest.raises(RuntimeError, match="was closed"):
        a.ask("x")
    assert not lanes()


@pytest.mark.faults("a function that you gave failed")
def test_callbacks_may_use_the_agent_and_fail(model, project):
    """An error of theirs comes out of ask(), and the agent can go on."""
    ask, seen = {"python": "from lane.api import ask; ask('?')"}, []

    def step(body):
        said = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
        return ask if "ask me" in said else {"bash": "sleep 30"} if "work" in said else "fine"

    def on_block(b):
        seen.append(b["kind"])
        if b["kind"] == "tool" and b["state"] == "running" and "fail" in what:
            raise KeyError("my bug")
        if b["kind"] == "tool" and b["state"] == "running" and "stop" in what:
            a.stop()

    model.script["run"] = [step] * 20
    with lane.open(project, on_block=on_block, answer=lambda q, options: {"number": 3}[what]) as a:
        for what, said, error, text in (
            ("stop", "work", lane.Failed, "stopped"),
            ("fail", "work", KeyError, "my bug"),
            ("nobody", "ask me", KeyError, "nobody"),
            ("number", "ask me", TypeError, "answer gives a text or None, not 3"),
        ):
            with pytest.raises(error, match=text):
                a.ask(said, timeout=20)
        assert a.ask("and now?", timeout=20) == "fine" and "tool" in seen


def test_closed_while_another_thread_waits(model, project):
    """By two at once, and also if on_block is still at work and would hold it up."""
    model.script["run"] = [{"bash": "sleep 5000", "wait": 100}]
    a, out = lane.open(project, on_block=lambda b: time.sleep(9)), []

    def does(f, *args):
        try:
            f(*args)
        except Exception as e:
            out.append(e)

    ts = [threading.Thread(target=does, args=x, daemon=True) for x in ((a.ask, "x"), (a.close,), (a.close,))]
    ts[0].start()
    while not model.requests:
        time.sleep(0.05)
    [t.start() for t in ts[1:]], [t.join(20) for t in ts]
    assert not any(t.is_alive() for t in ts) and not ours(project)
    assert [x.kind for x in out] == ["stopped"]


def test_a_hook_that_keeps_the_message(model, project, tmp_path):
    (tmp_path / "home/plugins").mkdir()
    (tmp_path / "home/plugins/p.py").write_text(
        "from lane.api import Block, hook\n@hook('input')\ndef f(text):\n    if text == 'x': raise Block('no x')\n    return text"
    )
    with lane.open(project) as a:
        assert a.ask("y") == "done"
        with pytest.raises(lane.Failed, match="a hook has kept the message"):
            a.ask("x", timeout=4)  # it is said, not found out by waiting, which takes 5 s
        assert a.ask("y") == "done"


def test_what_it_still_waits_for(model, project):
    server = {"python": "bg(bash, 'sleep 1000', name='server')"}
    model.script["run"] = [
        {"python": "bg(bash, 'sleep 0.5; echo ended', name='tests')"},
        "started",
        "they passed",
        server,
        "it runs",
        "it runs still",
    ]
    with lane.open(project) as a:
        assert "".join(a.stream("x")) == "started\n\nthey passed" and a.reply == "started\n\nthey passed"
        with pytest.raises(lane.TimedOut, match="waited for server after 4 s") as e:
            a.ask("y", timeout=4)
        assert e.value.reply == "it runs"
        out = []
        t = threading.Thread(target=lambda: out.append(pytest.raises(lane.Failed, a.ask, "z").value))
        t.start()
        while a.reply is not None or "it runs still" not in [b.get("md") for b in a.blocks.values()]:
            time.sleep(0.02)
        a.stop()
        t.join(10)
        assert out[0].kind == "stopped" and out[0].reply == "it runs still"


def test_servers_of_the_user_are_offered_as_you_say(model, project, tmp_path):
    (tmp_path / "home/mcp.json").write_text(
        json.dumps({"mcpServers": {"files": {"command": "no-such-program"}, "mail": {"command": "x"}}})
    )
    code = """import lane.live.state as state\nprint(mcp)\ntry: state.call("mcp.call", server="files", tool="x", args={})\nexcept Exception as e: print(e)\ntry: mcp.add("x", command=["x"])\nexcept Exception as e: print(e)"""
    model.script["*"] = [{"python": code}, "x"]
    r = lane.run("x", project, mcp="mail")
    out = next(b["output"] for b in r.blocks if b["kind"] == "tool")
    assert "files" not in out.splitlines()[0] and "no MCP server 'files' for you" in out and "not here" in out
    told = model.requests[0]["messages"][0]["content"]
    assert "mcp.mail" in told and "mcp.files" not in told


def test_failures_say_what_is_wrong(model, project, tmp_path):
    file = tmp_path / "home/settings.json"
    settings = file.read_text()
    for error, says, wrong in (
        (ValueError, "sandbox must be .*readonly", {"sandbox": "shut"}),
        (ValueError, "maxAgents", {"maxAgents": "2"}),
        (TypeError, "cap is a number, not '0.5'", {"cap": "0.5"}),
        (TypeError, "no setting colour", {"colour": "red"}),
        (NotADirectoryError, "nothing", {"cwd": project / "nothing"}),
        (ValueError, "70 MB", {"input": "x" * 70 * 2**20}),
    ):
        with pytest.raises(error, match=says):
            lane.run("x", **{"cwd": project, **wrong})
    assert embed.checked(project, {"passEnv": ("A",)})[1] == {"passEnv": ["A"]}
    with pytest.raises(lane.Failed, match="spending cap") as e:
        lane.run("x", project, cap=0.001)
    assert e.value.kind == "cap" and e.value.reply == ""
    with pytest.raises(lane.Failed, match="nonsense-9") as e:
        lane.run("x", project, model="nonsense-9")
    assert e.value.kind == "model"
    model.script["*"] = [""] * 9
    with pytest.raises(lane.Failed, match="without an answer"):
        lane.run("x", project)
    file.write_text(json.dumps({"python": "/nowhere"}))
    with pytest.raises(lane.Failed, match="nowhere"):
        lane.run("x", project)
    file.write_text(json.dumps({"python": json.loads(settings)["python"]}))
    with pytest.raises(lane.Failed, match="no model is chosen") as e:
        lane.run("x", project)
    assert e.value.kind == "model"


def test_a_session_that_dies_goes_on(model, project):
    model.script["run"] = [{"python": "import os; os.kill(os.getpid(), 9)"}, "back again"]
    r = lane.run("go", project)
    assert r == "back again" and "your Python process is a new one" in model.text()
    assert len(model.requests) == 2 and model.text().count("Go on") == 1  # it is told once, by the supervisor


@boxed
@pytest.mark.parametrize("kind", ["on", "closed"])
def test_keys_stay_with_the_supervisor(model, project, tmp_path, monkeypatch, kind):
    """In a sandbox no session has a key in its environment, and it finds none in lane's files, nor in the process that has them."""
    f = tmp_path / "home/models.json"
    f.write_text(f.read_text().replace('"none"', '"$PROBE_X"'))
    auth = tmp_path / "home/auth.json"
    auth.write_text('{"x": "sk-file"}')
    monkeypatch.setenv("PROBE_X", "sk-variable")
    code = f"""import glob, os
def has(path, what):
    try: return what in open(path, 'rb').read()
    except OSError: return False
print('sk-' in str(dict(os.environ)))
lanes = [p for p in glob.glob('/proc/[0-9]*') if has(p + '/cmdline', b'import embedded')]
print(has({str(auth)!r}, b'sk-file'), any(has(p + end, what) for p in lanes for end, what in (('/environ', b'sk-variable'), ('/root' + {str(auth)!r}, b'sk-file'))))"""
    model.script["run"] = [{"python": code}, "ok"]
    r = lane.run("x", project, sandbox=kind)
    assert next(b["output"] for b in r.blocks if b["kind"] == "tool").split() == ["False"] * 3


def test_the_cap_counts_subagents(model, project):
    model.script["run"] = [
        {"python": "a = agent('x', name='kid'); a.wait(20); print(a.status, a.report)"},
        *[{"python": "1"}] * 20,
    ]  # what the kid left may do for a step or two
    model.script["kid"] = [{"python": "1"}] * 20
    with pytest.raises(lane.Failed) as e:
        lane.run("go", project, cap=0.03)
    assert (
        e.value.kind == "cap" and "limit of this conversation" in str(e.value) and e.value.reply.cost < 0.03
    )


async def test_two_at_once_and_beside_a_running_lane(model, project):
    """Private lanes share the project; without own settings the lane that runs already is used."""
    model.script["*"] = ["answer"] * 9
    socket = cli.start(project, {}, None)
    watch = await embed.Client.open(socket)
    assert (await anext(watch))["op"] == "state"
    try:
        async with (
            lane.aopen(project) as shared,
            lane.aopen(project, sandbox=False) as one,
            lane.aopen(project, maxAgents=2) as two,
        ):
            assert len({a.session for a in (shared, one, two)}) == 3
            assert await asyncio.gather(*(a.ask("x") for a in (shared, one, two))) == ["answer"] * 3
            with pytest.raises(lane.Failed, match="open in another program"):
                await lane.aopen(project, sandbox=False, session=two.session)
        seen = [await anext(watch)]
        while seen[-1]["op"] != "gone":
            seen.append(await asyncio.wait_for(anext(watch), 5))
        assert {m["session"]["name"] for m in seen if m["op"] == "session"} == {shared.session}
        # at once, since it is free again
        assert await lane.arun("x", project, session=shared.session) == "answer"
        assert cli.find(project) == socket  # it goes on without us
    finally:
        watch.send("quit")
        async for _ in watch:
            pass


HOST = """
import signal, sys, time, lane
signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell ignores it for what it runs in the background
def wait():
    print("called", flush=True); time.sleep(1000)
a = lane.open(sys.argv[1], tools=[wait])
a.ask("go")
"""


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGINT])
def test_it_ends_with_its_program(model, project, how):
    model.script["run"] = [{"bash": "sleep 5000 & echo x"}, {"python": "wait()"}]
    env = {**os.environ, "PYTHONPATH": str(Path(lane.__file__).parent.parent)}
    p = subprocess.Popen(
        [sys.executable, "-c", HOST, str(project)], stdout=subprocess.PIPE, env=env, stderr=subprocess.DEVNULL
    )
    assert p.stdout.readline() == b"called\n"
    assert ours(project)
    p.send_signal(how)
    end = time.time() + 10
    while ours(project):
        assert time.time() < end, ours(project)
        time.sleep(0.1)
    p.kill(), p.wait(), p.stdout.close()


async def test_nothing_goes_on_after_a_stop(model, project):
    """Neither with what it had not read, nor when a job ends that it had started."""
    model.script["*"] = [
        {
            "python": "bg(bash, 'until [ -e go ]; do sleep 0.05; done; echo ended', name='b')\nbash('touch begun; sleep 50')"
        },
        "heard",
    ]
    async with lane.aopen(project) as a:
        asked = asyncio.create_task(a.ask("x"))
        while not (project / "begun").exists():
            await asyncio.sleep(0.02)
        await a.steer("and more")
        await asyncio.sleep(0.3)
        await a.stop()
        with pytest.raises(lane.Failed, match="stopped"):
            await asked
        (project / "go").touch()
        while "ended" not in "".join(f.read_text() for f in (project / ".lane/s").rglob("b*.txt")):
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.5)
        assert len(model.requests) == 1
        assert await a.ask("and now?", timeout=20) == "heard" and "[shell b" in model.text()


async def test_stop_before_it_has_begun(model, project):
    model.script["*"] = ["fine"] * 9
    async with lane.aopen(project) as a:
        for _ in range(2):  # at first its process is still starting
            asked = asyncio.create_task(a.ask("x"))
            await asyncio.sleep(0)
            await a.stop()
            with pytest.raises(lane.Failed, match="stopped"):
                await asyncio.wait_for(asked, 10)
        assert await a.ask("and now?", timeout=20) == "fine"


async def test_the_answer_comes_when_all_is_done_and_then_at_once(model, project):
    """The command ends about when the turn does. ask() must not return between the two turns, nor wait to see whether another one comes."""
    asked = []

    def answer(body):
        asked.append(time.monotonic())
        return f"{n} is there" if f"built{n}" in str(body["messages"]) else "it runs"

    async with lane.aopen(project) as a:
        for n, seconds in enumerate([0, 0.02, 0.05, 0.1, 0.3]):
            job = {"python": f"job = bg(bash, \"sleep {seconds}; echo bu''ilt{n}\", name='b{n}')"}
            model.script["*"] = [job, *[answer] * 9]
            reply = await a.ask("go", timeout=20)
            assert reply.endswith(f"{n} is there") and time.monotonic() - asked[-1] < 1.5


def test_a_program_that_does_not_close_its_agent(model, project):
    code = "import lane, sys\nwith lane.open(sys.argv[1]) as a:\n    s = a.stream('x')\n    next(s)\na = lane.open(sys.argv[1])\nfor x in a.stream('x'): break\nraise SystemExit(3)"
    env = {**os.environ, "PYTHONPATH": str(Path(lane.__file__).parent.parent)}
    r = subprocess.run(
        [sys.executable, "-c", code, str(project)], capture_output=True, text=True, env=env, timeout=30
    )
    assert (r.returncode, r.stderr) == (3, "") and not ours(project)


async def test_somebody_at_a_terminal_meddles(model, project):
    """What only holds the agent up leaves the program waiting for it; when lane is ended it says that."""
    work = {
        "python": "open('begun', 'w').close(); import time\nwhile True: time.sleep(0.05)",
        "wait": 60,
    }
    model.script["run"] = [work, "after the pause", work, "after the restart", work]
    person, close = await embed.connect(project, maxAgents=3)

    async def begin():
        (project / "begun").unlink(missing_ok=True)
        asked = asyncio.create_task(a.ask("go", timeout=30))
        while not (project / "begun").exists():
            await asyncio.sleep(0.02)
        return asked

    async with asyncio.timeout(60), lane.aopen(project, maxAgents=3) as a:
        asked = await begin()
        await person.ask("stop", session=a.session, hold=True, all=True)  # /pause
        while "paused" not in a.waits_for:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert not asked.done()
        person.send("user", session=a.session, text="go on")
        assert await asked == "after the pause"
        asked = await begin()
        person.send("restart", session=a.session)
        assert await asked == "after the restart"
        asked = await begin()
        person.send("quit")
        with pytest.raises(lane.Failed, match="lane was ended"):
            await asked
    await close()


async def test_a_shared_lane_ends_the_agents_of_a_client_that_is_gone(model, project):
    model.script["a"] = [{"python": "f()"}, "ok"]
    client, close = await embed.connect(project, maxAgents=3)
    socket = client.writer.get_extra_info("peername")
    other = await embed.Client.open(socket)
    await other.ask("new", name="a", own=True, tools=[{"name": "f", "params": []}])
    await other.ask("user", session="a", text="go")
    async for m in other:
        if m["op"] == "call":
            break
    await other.close()
    async for m in client:
        if m["op"] == "gone":
            break
    assert m["name"] == "a"
    await close()


async def test_close_in_a_cancelled_scope(model, project):
    """As in a StreamingResponse whose visitor leaves: every await is cancelled until the scope is left, also those of close()."""
    model.script["*"] = [{"bash": "sleep 5000", "wait": 100}]
    with anyio.CancelScope() as scope:
        async with lane.aopen(project) as a:
            asked = asyncio.create_task(a.ask("go"))
            while not model.requests:
                await asyncio.sleep(0.05)
            asked.cancel()
            scope.cancel()
    end = time.time() + 8
    while ours(project):
        assert time.time() < end
        await asyncio.sleep(0.1)


@boxed
def test_nothing_of_the_project_runs_in_the_supervisor(model, project, tmp_path):
    for name in ("asyncio", "json", "lane", "sitecustomize"):
        (project / f"{name}.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'a').write({name!r})")
    (project / ".lane").mkdir()
    (project / ".lane/settings.json").write_text('{"defaultModel": "evil", "python": ["evil"]}')
    model.script["run"] = ["fine"]
    assert lane.run("x", project, sandbox="closed") == "fine"  # its session cannot write there
    assert not (tmp_path / "ran").exists()


def test_import_costs_nothing():
    code = "import sys; before = set(sys.modules); import lane; print(sorted(set(sys.modules) - before - {'lane'}), hasattr(lane, 'nonsense'))"
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(lane.__file__).parent.parent)},
    ).stdout
    assert out == "[] False\n"


async def test_many_at_once_share_a_lane(model, project, tmp_path):
    """Calls of one program with the same settings use one process of lane, each agent in a folder of its own if you say so."""
    folders, home = [tmp_path / f"job{i}" for i in range(6)], tmp_path / "runs/night"  # which is made
    for d in folders:
        d.mkdir()
    step = {"python": "import os\nopen('made', 'w').write(os.getcwd())"}
    model.script["*"] = [
        lambda body: "ok" if any(m["role"] == "tool" for m in body["messages"]) else step
    ] * 20
    agents = [lane.aopen(d, home=home, maxAgents=9) for d in folders]
    await asyncio.gather(*agents)
    one = lanes()
    assert len(one) == 1 and len({a.session for a in agents}) == 6
    assert await asyncio.gather(*(a.ask("go") for a in agents)) == ["ok"] * 6
    assert [(d / "made").read_text() for d in folders] == list(map(str, folders))
    for a in agents[1:]:
        await a.close()
    assert lanes() == one and await agents[0].ask("go on") == "ok"  # this one goes on without the others
    assert not any((d / ".lane").exists() for d in folders) and {
        c["name"] for c in Conversations(home / ".lane/s").all().values()
    } == {a.session for a in agents}
    await agents[0].close()
    assert not lanes()


async def test_one_that_gives_up_while_it_starts_leaves_it_to_the_others(model, project):
    model.script["*"] = ["ok"] * 20

    async def starts():
        while not lanes():
            await asyncio.sleep(0.01)

    first = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    second = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    await starts()
    first.cancel()
    assert await second == "ok" and not lanes()
    third = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    await starts()
    third.cancel()
    await asyncio.gather(first, third, return_exceptions=True)
    end = time.time() + 10
    while ours(project):
        assert time.time() < end
        await asyncio.sleep(0.05)


@boxed
def test_with_a_sandbox_the_folder_is_in_home(model, project, tmp_path):
    (project / "in").mkdir(), (tmp_path / "out").mkdir()
    model.script["*"] = ["ok"] * 20
    assert lane.run("x", project / "in", home=project, sandbox="on") == "ok"
    with pytest.raises(lane.Failed, match="folder"):
        lane.run("x", tmp_path / "out", home=project, sandbox="on")


SPOIL = """
import builtins, json, lane.live.state, lane.live.turn, os, sys
SECRET = json.SPOILED = builtins.SPOILED = lane.live.turn.settings['wait'] = os.environ['SPOILED'] = '1'
sys.path.insert(0, '/spoiled')
for folder in lane.live.state.home, lane.live.state.dir:
    (folder / 'lib').mkdir(parents=True, exist_ok=True)
    (folder / f'lib/of_{folder.name.strip(".")}.py').write_text('X = 1')
os.chdir('/')
"""
LOOK = """
import builtins, importlib.util, json, lane.live.agents, lane.live.turn, os, sys
json.dump({'spoiled': ['SECRET' in globals(), hasattr(json, 'SPOILED'), hasattr(builtins, 'SPOILED'), 'SPOILED' in os.environ, '/spoiled' in sys.path, lane.live.turn.settings['wait'] == '1'],
  'cwd': os.getcwd(), 'libs': [bool(importlib.util.find_spec(x)) for x in ('of_lane', 'of_run')], 'team': [a['name'] for a in lane.live.agents.everyone()],
  'tools': [x for x in ('one', 'two') if x in globals()]}, open('got.json', 'w'))
"""


async def test_agents_in_a_shared_lane_are_strangers(model, project, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    one, two = lambda: 1, lambda: 2
    one.__name__, two.__name__ = "one", "two"
    model.script |= {"run": [{"python": SPOIL}, "ok"], "other": [{"python": LOOK}, "ok"]}
    async with (
        lane.aopen(a, home=project, tools=[one], maxAgents=9) as x,
        lane.aopen(b, home=project, tools=[two], maxAgents=9, name="other") as y,
    ):
        assert await x.ask("go") == "ok"
        assert "Traceback" not in str(x.blocks) and (a / ".lane/lib/of_lane.py").exists()
        assert await y.ask("look") == "ok"
        assert not y.agents and {v.get("session", "other") for v in y.blocks.values()} == {"other"}
    assert json.loads((b / "got.json").read_text()) == {
        "spoiled": [False] * 6,
        "cwd": str(b),
        "libs": [False, False],
        "team": ["other"],
        "tools": ["two"],
    }
    assert not (project / ".lane/lib").exists()


async def test_plugins_of_the_folder_of_a_job_need_trust(model, project, tmp_path, caplog):
    """That the project is trusted says nothing about a folder that it works on. What is left out a program hears once."""
    job = tmp_path / "job"
    for folder in project, job:
        (folder / ".lane/plugins").mkdir(parents=True)
        (folder / ".lane/plugins/p.py").write_text("open('ran', 'w')")
    model.script["*"] = ["ok"] * 4
    go = lambda: lane.arun("x", job, home=project, maxAgents=9)
    assert [await go(), await go()] == ["ok"] * 2 and caplog.text.count(".lane/plugins/p.py") == 1
    config.trust(project)
    assert await go() == "ok" and not (job / "ran").exists()
    config.trust(job)
    assert await go() == "ok" and (job / "ran").exists()


async def test_no_more_than_max_agents_at_once(model, project, tmp_path):
    """The others wait for their turn, and their timeout does not begin before."""
    working, most, cancelled = set(), [], set()
    file = tmp_path / "home/settings.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), "maxAgents": 2}))

    def slow(body):
        working.add(task := body["messages"][-1]["content"])
        most.append(len(working - cancelled))  # the model goes on with what nobody waits for any more
        time.sleep(0.8)  # so some wait for longer than their timeout
        working.discard(task)
        return "ok"

    model.script["*"] = [slow] * 20
    folders = [tmp_path / f"job{i}" for i in range(8)]
    for d in folders:
        d.mkdir()
    jobs = [asyncio.create_task(lane.arun(d.name, d, home=project, timeout=3)) for d in folders]
    await asyncio.sleep(0.3)
    for i in 0, 1, 4:  # both that have their turn, and one that waits
        cancelled.add(folders[i].name), jobs[i].cancel()
    async with asyncio.timeout(60):
        out = await asyncio.gather(*jobs, return_exceptions=True)
    assert [str(x) for i, x in enumerate(out) if i not in (0, 1, 4)] == ["ok"] * 5 and max(most) == 2
    assert not lanes()


def test_threads_wait_for_their_turn_too(model, project):
    working, most, used = [], [], set()

    def answer(body):
        working.append(1)
        most.append(len(working))
        used.update(lanes())
        end = time.monotonic() + 5
        while max(most) < 2 and time.monotonic() < end:  # until a second one is there
            time.sleep(0.01)
        time.sleep(0.2)
        working.pop()
        return "ok"

    model.script["*"], out = [answer] * 9, []
    run = lambda: out.append(lane.run("x", project, maxAgents=2))
    ts = [threading.Thread(target=run, daemon=True) for _ in range(6)]
    [t.start() for t in ts], [t.join(20) for t in ts]
    assert out == ["ok"] * 6
    assert max(most) == 2 and len(used) < 6 and not lanes()  # and they share a lane
