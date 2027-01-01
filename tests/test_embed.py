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


def test_run(model, project):
    model.script["run"] = [{"python": "1+1"}, "It is two."]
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
    assert (
        [b["kind"] for b in r.blocks if b["kind"] != "text"] == ["user", "tool"]
        and seen[-1]["md"] == "It is two."
        and seen[-1]["session"] == "run"
    )
    sent = model.requests[0]["messages"]
    assert (
        sent[1]["content"] == 'What is 1+1?\n\n<input>\n{"a": "ü"}\n</input>'
        and "Speak plainly." in sent[0]["content"]
    )
    assert not ours(project)


def test_an_answer_cut_at_the_output_limit_is_whole(model, project):
    model.script["run"] = [
        {"python": "1+1"},
        {"say": "[1, ", "finish": "length"},
        {"say": "2, ", "finish": "length"},
        "3]",
    ]
    assert lane.run("Count.", project) == "[1, 2, 3]"
    model.script["run-2"] = [{"say": "[4, ", "finish": "length"}, "5]"]
    r = lane.run("Count.", project, returns=list[int])
    assert r.data == [4, 5] and r.session == "run-2"


def test_a_conversation_and_its_continuation(model, project):
    model.script["run"] = [{"python": "x = 5"}, "first answer", "second answer"]
    with lane.open(project) as a:
        assert "".join(a.stream("one")) == "first answer" == a.reply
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
        n = len(model.requests)
        for bad in (
            {"type": "nonsense"},
            {"items": {"$ref": "#/$defs/x"}},
            {"$ref": "https://example.invalid/x"},
        ):
            with pytest.raises(ValueError, match="not a valid JSON schema"):
                a.ask("x", bad)
        assert len(model.requests) == n
    tree = {"type": "array", "items": {"$ref": "#"}}
    assert embed.checker(tree)[1]("[[], [[]]]") == [[], [[]]]
    for text in ("NaN", "[1e999]"):
        with pytest.raises(ValueError, match="not JSON"):
            embed.checker({})[1](text)
    with pytest.raises(ValueError, match="is not of type 'integer'") as e:
        embed.checker({"type": "integer"})[1](json.dumps(["x" * 90] * 300))
    assert len(str(e.value)) < 500  # the agent has its answer already
    with pytest.raises(ValueError, match="recursion"):
        embed.checker(tree)[1]("[" * 900 + "]" * 900)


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

    def bad(what):
        if what == "set":
            return object()
        raise {"key": KeyError, "own": subprocess.SubprocessError}[what]("no such thing")

    async def ends(how):
        raise {"cancel": asyncio.CancelledError, "exit": SystemExit}[how]("over")

    code = """
        import inspect
        print(find({"number": 3}, full=True), slow(), slow("ü"), inspect.signature(find), find.__doc__.splitlines()[0])
        for f in (lambda: bad("key"), lambda: bad("own"), lambda: bad("set"), lambda: find(), lambda: find({"number": "x"}), lambda: slow({1}), lambda: ends("cancel"), lambda: ends("exit")):
            try: f()
            except Exception as e: print(type(e).__name__, str(e).splitlines()[0])
        def helper(n): return find({"number": n})["n"]["number"]
        print(helper(8))
        write(me.folder / "lib/orders.py", "from lane.api import find\\ndef helper(n): return find({'number': n})['n']['number']\\n")
        print(agent("use it", name="kid").wait(20))
    """
    model.script["run"] = [{"python": textwrap.dedent(code)}, "ok"]
    model.script["kid"] = [{"python": "import orders; print(orders.helper(9))"}, "kid is done"]
    r = lane.run("go", project, tools=[find, slow, bad, ends])
    out = next(b["output"] for b in r.blocks if b["kind"] == "tool")
    assert (
        "{'n': {'number': 3}, 'full': True} 1 ü (order: Order, *, full: bool = False) -> dict Find an order."
        in out
    )
    for line in (
        "KeyError 'no such thing'",
        "RuntimeError SubprocessError: no such thing",
        "RuntimeError PydanticSerializationError",
        "TypeError missing a required argument: 'order'",
        "ValidationError",
        "TypeError slow takes plain JSON values",
        "RuntimeError CancelledError: over",
        "RuntimeError SystemExit: over",
    ):
        assert line in out, out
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


class Size(enum.Enum):
    small, big = "s", "b"


def test_functions_with_names_and_types_of_all_kinds(model, project):
    def jobs(size: Size = Size.big, of: list[Finding] | None = None):
        """Our open jobs."""
        return [size.value, of]

    def prompt():
        return "mine"

    def edit(id: int):
        return id

    model.script["run"] = [
        {"python": "print(jobs('s', [{'file': 'a', 'line': 1}]), prompt(), edit(7), jobs.__doc__)"},
        "ok",
    ]
    r = lane.run("go", project, tools=[jobs, prompt, edit], timeout=20)
    out = next(b["output"] for b in r.blocks if b["kind"] == "tool")
    assert (
        out.startswith("['s', [{'file': 'a', 'line': 1}]] mine 7 Our open jobs.")
        and "Finding: {" in out
        and 'Size: {"enum": ["s", "b"]' in out
    )


def test_every_error_of_a_function_arrives(model, project):
    class Mute(Exception):
        def __str__(self):
            raise RuntimeError

    async def group():
        async with asyncio.TaskGroup() as g:
            g.create_task(asyncio.sleep(0)), g.create_task(real())

    async def real():
        raise ValueError("the reason")

    def mute():
        raise Mute

    code = "for f in (group, mute):\n    try: f()\n    except Exception as e: print(e)"
    model.script["run"] = [{"python": code}, "ok"]
    lane.run("go", project, tools=[group, mute], timeout=20)
    assert "ValueError: the reason" in model.text() and "Mute: it does not say what" in model.text()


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
    go = project / "go"
    async with lane.aopen(project, answer=answer) as a:
        assert await a.ask("go") == "blue it is" and asked == [("Which?", ["red", "blue"])]
        task = asyncio.create_task(a.ask("go"))
        while not any(b.get("state") == "running" and b["kind"] == "tool" for b in a.blocks.values()):
            await asyncio.sleep(0.02)
        with pytest.raises(RuntimeError, match="still at work"):
            await a.ask("x")
        await a.steer("think of the children")
        go.touch()
        assert await task == "steered" and "think of the children" in model.text()
        task = asyncio.create_task(a.ask("go"))
        while not any(b.get("state") == "running" and b["kind"] == "tool" for b in a.blocks.values()):
            await asyncio.sleep(0.02)
        await a.stop()
        with pytest.raises(lane.Failed, match="stopped") as e:
            await task
        assert e.value.kind == "stopped"
        assert await a.ask("go on") == "after"
    model.script["run-2"] = [{"python": "from lane.api import ask; print(ask('Which?'))"}, "ok"]
    a = await lane.aopen(project)
    r = await a.ask("go")
    assert next(b for b in r.blocks if b["kind"] == "tool")["output"].strip() == "None"
    await a.close(), await a.close()
    with pytest.raises(RuntimeError, match="was closed"):
        await a.ask("x")


async def test_another_client_goes_back(model, project):
    from lane.client import Client

    model.script["run"] = ["first", "second"]
    async with lane.aopen(project) as a:
        await a.ask("one"), await a.ask("two")
        two = next(i for i, b in a.blocks.items() if b.get("text") == "two")
        other = await Client.open(a._client.writer.get_extra_info("peername"), kind="test")
        await other.ask("back", session="run", block=two)
        while two in a.blocks:
            await asyncio.sleep(0.02)
        assert [b.get("text") or b.get("md") for b in a.blocks.values()] == ["one", "first"]


def test_the_pane_is_replaced_as_a_whole(model, project):
    model.script["run"] = [
        {
            "python": "show([{'order': 7}], 'jobs')\nshow('x', 'jobs')\nshow([{'order': 8}], 'gone')\nshow(None, 'gone')"
        },
        "ok",
    ]
    seen = []
    with lane.open(project, on_block=seen.append) as a:
        a.ask("go")
        (b,) = (b for b in a.blocks.values() if "pane" in b)
    assert b["md"] == "x" and "columns" not in b
    assert [(x["kind"], "columns" in x, x.get("state")) for x in seen if "pane" in x] == [
        ("table", True, None),
        ("say", False, None),
        ("table", True, None),
        ("", False, "gone"),
    ]


def test_waits_for_background_work(model, project):
    model.script["run"] = [{"bash": "sleep 1.5; echo built", "wait": 0.1}, "waiting", "it is built"]
    assert lane.run("build", project) == "waiting\n\nit is built"


def test_the_value_is_in_one_of_its_answers(model, project):
    later = {"python": "bg(bash, 'sleep 0.3', name='tests')"}
    model.script["run"] = [
        later,
        '{"n": 3}',
        "Nothing to add.",
        later,
        '{"n": 4}',
        '{"n": 5}',
        later,
        "one",
        "two",
    ]
    with lane.open(project) as a:
        assert (
            a.ask("x", dict).data == {"n": 3}
            and a.ask("x", dict).data == {"n": 5}
            and a.ask("x", str).data == "one\n\ntwo"
        )


def test_half_a_text_is_no_answer(model, project):
    model.script["run"] = ["here", {"say": "a long answer " * 20, "pace": 50}]
    with lane.open(project) as a:
        a.ask("are you there?")  # to start takes time, too
        with pytest.raises(lane.TimedOut, match="no answer within 1 s") as e:
            a.ask("go", timeout=1)
        assert e.value.reply.startswith("a long") and not a._a.answers


def test_timeout_stops_the_agent_first(model, project):
    model.script["run"] = ["ready", {"bash": "sleep 987654", "wait": 100}, "later"]
    sleeping = lambda: subprocess.run(["pgrep", "-f", "sleep 987654"], capture_output=True).stdout
    with lane.open(project) as a:
        assert a.ask("are you there?") == "ready"  # what it needs to start does not count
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


def works(a):
    """Wait until it runs a tool."""
    end = time.time() + 20
    while not any(b["kind"] == "tool" and b.get("state") == "running" for b in a.blocks.values()):
        assert time.time() < end
        time.sleep(0.02)


def test_a_question_after_one_that_was_left(model, project):
    """What was left ends first; its end is not that of the next question, and that is not lost in it."""
    model.script["run"] = [{"bash": "sleep 30", "wait": 30}, "one", "a long text " * 20, "two"]
    with lane.open(project, on_block=lambda b: None) as a:
        t = threading.Thread(
            target=lambda: (
                works(a)
                or a.stop()
                or done.append(a._loop.do(a._a._client.ask("user", session="run", text="instead")))
            )
        )
        done = []
        t.start()
        with pytest.raises(lane.Failed, match="stopped"):
            a.ask("go")
        t.join()
        end = time.time() + 15
        while "one" not in [b.get("md") for b in a.blocks.values()]:  # said right after the stop
            assert time.time() < end
            time.sleep(0.05)
        for _ in a.stream("write"):
            break
        assert a.ask("and?", timeout=20) == "two"
    model.script["run-2"] = [{"bash": "sleep 30", "wait": 30}, "three", "four " * 50, "five"]

    async def leave():
        async with lane.aopen(project) as a:
            task = asyncio.create_task(a.ask("go"))
            while not any(b["kind"] == "tool" for b in a.blocks.values()):
                await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await a.ask("now this", timeout=20) == "three"
            async for _ in a.stream("write"):
                break
            assert await a.ask("and?", timeout=20) == "five"

    asyncio.run(leave())


def test_after_the_lane_has_ended(model, project):
    with lane.open(project) as a:
        assert a.ask("x") == "done"
        os.kill(
            int(
                subprocess.run(
                    ["pgrep", "-P", str(os.getpid()), "-f", "supervisor import embedded"],
                    capture_output=True,
                    text=True,
                ).stdout.split()[-1]
            ),
            signal.SIGKILL,
        )
        for f in (lambda: a.ask("x", timeout=9), lambda: a.steer("x"), a.stop):
            start = time.time()
            with pytest.raises(lane.Failed, match="lane has ended"):
                f() or f()
            assert time.time() - start < 3
    with pytest.raises(RuntimeError, match="was closed"):
        a.ask("x")


@pytest.mark.faults("a function that you gave failed")
def test_callbacks_may_use_the_agent_and_fail(model, project):
    model.script["*"] = [{"bash": "echo 1"}]
    with lane.open(project, on_block=lambda b: b["kind"] == "tool" and a.stop()) as a:
        with pytest.raises(lane.Failed, match="stopped"):
            a.ask("x", timeout=20)
    seen, model.script["*"] = [], [{"bash": "echo 1"}, "x"]

    def fails(b):
        seen.append(b["kind"])
        if b["kind"] == "tool":
            raise KeyError("my bug")

    with pytest.raises(KeyError, match="my bug"):
        lane.run("x", project, on_block=fails)
    assert "tool" in seen

    async def later():
        async def on_block(b):
            await asyncio.sleep(0.01)
            fails(b)

        await lane.arun("x", project, on_block=on_block)

    model.script["*"] = [{"bash": "echo 1"}, "x"]
    with pytest.raises(KeyError, match="my bug"):
        asyncio.run(later())
    model.script["*"] = [{"python": "from lane.api import ask; ask('?')"}, "x"]
    with pytest.raises(KeyError, match="'nobody'"):
        lane.run("x", project, answer=lambda q, options: {}["nobody"])


@pytest.mark.parametrize(
    "question, answer, says",
    [
        ("", None, "a question is a text"),
        (None, None, "a question is a text"),
        ("x", 3, "answer gives a text or None, not 3"),
    ],
)
def test_what_is_no_text_is_refused_at_once(model, project, question, answer, says):
    """It would wait for ever."""
    model.script["*"] = [{"python": "from lane.api import ask; ask('?')"}, "x"]
    with pytest.raises((TypeError, ValueError), match=says):
        lane.run(question, project, answer=lambda q, options: answer, timeout=20)


def test_a_slow_reader_gets_all_of_the_text(model, project):
    model.script["run"] = ["word " * 60]
    with lane.open(project) as a:
        assert "".join(time.sleep(0.02) or x for x in a.stream("x")) == a.reply == "word " * 60


def test_closed_while_another_thread_waits(model, project):
    """Also if on_block is still at work and would hold it up."""
    model.script["run"] = [{"bash": "sleep 5000", "wait": 100}]
    a, out = lane.open(project, on_block=lambda b: time.sleep(9)), []

    def ask():
        try:
            a.ask("x")
        except lane.Failed as e:
            out.append(e)

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    while not model.requests:
        time.sleep(0.05)
    a.close()
    t.join(5)
    assert out and out[0].kind == "stopped"


def test_a_hook_that_keeps_the_message(model, project, tmp_path):
    (tmp_path / "home/plugins").mkdir()
    (tmp_path / "home/plugins/p.py").write_text(
        "from lane.api import Block, hook\n@hook('input')\ndef f(text):\n    if text == 'x': raise Block('no x')\n    return text"
    )
    with lane.open(project) as a:
        began = time.time()
        with pytest.raises(lane.Failed, match="a hook has kept the message"):
            a.ask("x", timeout=20)
        assert time.time() - began < 4  # it is said, not found out by waiting
        assert a.ask("y") == "done"


def test_what_it_still_waits_for(model, project):
    model.script["run"] = [
        {"python": "bg(bash, 'sleep 0.5; echo ended', name='tests')"},
        "started",
        "they passed",
        {"python": "bg(bash, 'sleep 1000', name='server')"},
        "it runs",
    ]
    with lane.open(project) as a:
        assert "".join(a.stream("x")) == "started\n\nthey passed" and a.reply == "started\n\nthey passed"
        with pytest.raises(lane.TimedOut, match="waited for server after 1 s") as e:
            a.ask("y", timeout=1)
        assert e.value.reply == "it runs"


def test_replies_can_be_kept(model, project):
    r = lane.run("x", project)
    for same in (pickle.loads(pickle.dumps(r)), copy.deepcopy(r), copy.copy(r)):
        assert (
            same == r == "done"
            and (same.cost, same.blocks, same.session) == (r.cost, r.blocks, "run")
            and isinstance(same, lane.Reply)
        )


def test_too_much_for_one_message(model, project):
    with pytest.raises(ValueError, match="70 MB"):
        lane.run("x", project, input="x" * 70 * 2**20)


def test_servers_of_the_user_are_offered_as_you_say(model, project, tmp_path):
    (tmp_path / "home/mcp.json").write_text(
        json.dumps({"mcpServers": {"files": {"command": "no-such-program"}, "mail": {"command": "x"}}})
    )
    code = """print(mcp)\nfor s in ("files", "mail"):\n    try: state.call("mcp.call", server=s, tool="x", args={})\n    except Exception as e: print(e)\ntry: mcp.add("x", command=["x"])\nexcept Exception as e: print(e)"""
    model.script["*"] = [{"python": "import lane.live.state as state\n" + code}, "x"] * 2
    out = lambda r: next(b["output"] for b in r.blocks if b["kind"] == "tool")
    some, every = out(lane.run("x", project, mcp="mail")), out(lane.run("x", project))
    assert (
        "files" not in some.splitlines()[0] and "no MCP server 'files' for you" in some and "not here" in some
    )
    told = model.requests[0]["messages"][0]["content"]
    assert "MCP servers: mcp.mail. " in told and "mcp.files" not in told
    assert "files: not connected yet" in every and "'no-such-program'" in every


def test_failures_say_what_is_wrong(model, project, tmp_path, monkeypatch):
    settings = (tmp_path / "home/settings.json").read_text()
    with pytest.raises(lane.Failed, match="spending cap") as e:
        lane.run("x", project, cap=0.001)
    assert e.value.kind == "cap" and e.value.reply == ""
    with pytest.raises(lane.Failed) as e:
        lane.run("x", project, model="nonsense-9")
    assert e.value.kind == "model" and "nonsense-9" in str(e.value)
    with pytest.raises(ValueError, match="sandbox must be .*readonly"):
        lane.run("x", project, sandbox="shut")
    for name, value in (
        ("spendingCap", "5"),
        ("maxAgents", "2"),
        ("retry", False),
        ("contextFiles", "no"),
        ("passEnv", "A"),
    ):
        with pytest.raises(ValueError, match=name):
            lane.run("x", project, **{name: value})
    assert embed.checked(project, {"passEnv": ("A",)})[1] == {"passEnv": ["A"]}
    with pytest.raises(TypeError, match="cap is a number, not '0.5'"):
        lane.run("x", project, cap="0.5")
    (tmp_path / "home/settings.json").write_text(json.dumps({"python": "/nowhere"}))
    with pytest.raises(lane.Failed, match="nowhere"):
        lane.run("x", project)
    (tmp_path / "home/settings.json").write_text(settings)
    model.script["*"] = [""] * 9
    with pytest.raises(lane.Failed, match="without an answer"):
        lane.run("x", project)
    with pytest.raises(TypeError, match="no setting colour"):
        lane.run("x", project, colour="red")
    with pytest.raises(NotADirectoryError):
        lane.run("x", project / "nothing")
    (tmp_path / "home/settings.json").write_text(json.dumps({"python": [sys.executable]}))
    with pytest.raises(lane.Failed, match="no model is chosen") as e:
        lane.run("x", project)
    assert e.value.kind == "model"


def test_a_session_that_dies_goes_on(model, project):
    model.script["run"] = [{"python": "import os; os.kill(os.getpid(), 9)"}, "back again"]
    r = lane.run("go", project)
    assert r == "back again" and "your Python process is a new one" in model.text()
    assert len(model.requests) == 2 and model.text().count("Go on") == 1  # it is told once, by the supervisor


@pytest.mark.parametrize(
    "kind",
    [
        "off",
        pytest.param("on", marks=boxed),
        pytest.param("closed", marks=boxed),
        pytest.param("readonly", marks=boxed),
    ],
)
def test_keys_stay_with_the_supervisor(model, project, tmp_path, monkeypatch, kind):
    """No session has a key in its environment. In a sandbox it also finds none in lane's files, nor in the process that has them."""
    f = tmp_path / "home/models.json"
    f.write_text(f.read_text().replace('"none"', '"$PROBE_X"'))
    (tmp_path / "home/auth.json").write_text('{"x": "sk-file"}')
    monkeypatch.setenv("PROBE_X", "sk-variable")
    code = f"""import glob
def has(path, what):
    try: return what in open(path, 'rb').read()
    except OSError: return False
print('sk-' in str(dict(os.environ)))
lanes = [p for p in glob.glob('/proc/[0-9]*') if has(p + '/cmdline', b'import embedded')]
print(has({str(tmp_path / "home/auth.json")!r}, b'sk-file'), any(has(p + end, what) for p in lanes for end, what in (('/environ', b'sk-variable'), ('/root' + {str(tmp_path / "home/auth.json")!r}, b'sk-file'))))"""
    model.script["run"] = [{"python": "import os\n" + code}, "ok"]
    out = next(
        b["output"] for b in lane.run("x", project, sandbox=kind).blocks if b["kind"] == "tool"
    ).split()
    assert out == (
        ["False", "True", "True"] if kind == "off" else ["False"] * 3
    )  # off: known, see Safety in docs/embedding.md


def test_tags_and_thinking(model, project, tmp_path):
    """An embedded agent has a level of its own, and starts one with tags and another level."""
    f = tmp_path / "home/models.json"
    known = json.loads(f.read_text())
    known["providers"]["fake"]["models"][0]["reasoning"] = True
    f.write_text(json.dumps(known))
    code = "a = agent('look', name='kid', tags='review, second pass', thinking='high'); a.wait(20)\nprint(a.report, a.tags, me.agents.tagged('review') == [a])"
    model.script.update(run=[{"python": code, "wait": 40}, "end"], kid=["fine"])
    with lane.open(project, thinking="low") as a:
        r = a.ask("go")
        kid = a.agents["kid"]
        assert r == "end" and (kid["tags"], kid["thinking"], kid["levels"]) == (
            ["review", "second-pass"],
            "high",
            ["off", "minimal", "low", "medium", "high"],
        )
        assert (
            next(b["output"] for b in r.blocks if b["kind"] == "tool").strip()
            == "fine ['review', 'second-pass'] True"
        )
        assert next(b["tags"] for b in r.blocks if b["kind"] == "agent") == ["review", "second-pass"]
    assert [q["reasoning_effort"] for q in model.requests] == ["low", "high", "low"]
    assert "your thinking level" not in model.text(1) + model.text(2)  # nobody was told; me.thinking has it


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


async def test_two_at_once_and_beside_a_running_lane(model, project, monkeypatch):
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
        for name in [shared.session] * 3:  # at once, since it is free again
            assert await lane.arun("x", project, session=name) == "answer"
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


@pytest.mark.parametrize("limit", [2, None])
async def test_nothing_goes_on_after_a_stop(model, project, limit):
    """Neither with what it had not read, nor when a job ends that it had started."""
    model.script["*"] = [
        {
            "python": "bg(bash, 'until [ -e go ]; do sleep 0.05; done; echo ended', name='b')\nbash('touch begun; sleep 50')"
        },
        "heard",
    ]
    async with lane.aopen(project) as a:
        asked = asyncio.create_task(a.ask("x", timeout=limit))
        while not (project / "begun").exists():
            await asyncio.sleep(0.02)
        await a.steer("and more")
        if not limit:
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
        for _ in range(3):  # at first its process is still starting
            asked = asyncio.create_task(a.ask("x"))
            await asyncio.sleep(0)
            await a.stop()
            with pytest.raises(lane.Failed, match="stopped"):
                await asyncio.wait_for(asked, 10)
        assert await a.ask("and now?", timeout=20) == "fine"


@pytest.mark.parametrize("seconds", [0, 0.02, 0.05, 0.1, 0.3])
async def test_the_answer_comes_when_all_is_done_and_then_at_once(model, project, seconds):
    """The command ends about when the turn does. ask() must not return between the two turns, nor wait to see whether another one comes."""
    asked = []

    def answer(body):
        asked.append(time.monotonic())
        return "it is there" if "built" in str(body["messages"]) else "it runs"

    model.script["*"] = [{"python": f"job = bg(bash, \"sleep {seconds}; echo bu''ilt\")"}, *[answer] * 9]
    async with lane.aopen(project) as a:
        reply = await a.ask("go", timeout=20)
        assert reply.endswith("it is there") and time.monotonic() - asked[-1] < 0.8


async def test_stop_while_it_waits(model, project):
    model.script["*"] = [{"python": "bg(bash, 'sleep 1000', name='server')"}, "it runs", "fine"]
    async with lane.aopen(project) as a:
        asked = asyncio.create_task(a.ask("x"))
        while not a.waits_for:
            await asyncio.sleep(0.02)
        await a.stop()
        with pytest.raises(lane.Failed, match="stopped") as e:
            await asyncio.wait_for(asked, 5)
        assert e.value.reply == "it runs"
        await asyncio.sleep(1.5)  # now it says again what it waits for
        assert not a.waits_for


def test_a_program_that_does_not_close_its_agent(model, project):
    code = "import lane, sys\nwith lane.open(sys.argv[1]) as a:\n    s = a.stream('x')\n    next(s)\na = lane.open(sys.argv[1])\nfor x in a.stream('x'): break\nraise SystemExit(3)"
    env = {**os.environ, "PYTHONPATH": str(Path(lane.__file__).parent.parent)}
    r = subprocess.run(
        [sys.executable, "-c", code, str(project)], capture_output=True, text=True, env=env, timeout=30
    )
    assert (r.returncode, r.stderr) == (3, "") and not ours(project)


@pytest.mark.parametrize("how", ["/pause", "/restart", "/quit"])
async def test_somebody_at_a_terminal_meddles(model, project, how):
    """What only holds the agent up leaves the program waiting for it; when lane is ended it says that."""
    model.script["run"] = [
        {"python": "open('begun', 'w').close(); import time; time.sleep(30)", "wait": 60},
        "the answer",
    ]
    person, close = await embed.connect(project, maxAgents=3)
    socket = person.writer.get_extra_info("peername")
    async with asyncio.timeout(40), lane.aopen(project, maxAgents=3) as a:
        work = asyncio.create_task(a.ask("go", timeout=20))
        while not (project / "begun").exists():
            await asyncio.sleep(0.02)
        assert socket == a._client.writer.get_extra_info("peername")
        if how == "/pause":
            await person.ask("stop", session=a.session, hold=True, all=True)
            while a._me["status"] != "paused":
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            assert not work.done() and "paused" in a.waits_for
            person.send("user", session=a.session, text="go on")
        elif how == "/restart":
            person.send("restart", session=a.session)
        else:
            person.send("quit")
            with pytest.raises(lane.Failed, match="lane was ended"):
                await work
        assert how == "/quit" or await work == "the answer"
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


async def test_a_program_that_stops_waiting(model, project):
    """Cancelled in the middle: the lane is closed properly."""
    model.script["run"] = [{"bash": "sleep 5000", "wait": 100}]
    task = asyncio.create_task(lane.arun("go", project))
    while not model.requests:
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ours(project)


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


def test_close_from_two_threads(model, project):
    a, errors = lane.open(project), []

    def close():
        try:
            a.close()
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=close, daemon=True) for _ in range(2)]
    [t.start() for t in ts], [t.join(20) for t in ts]
    assert not errors and not any(t.is_alive() for t in ts) and not ours(project)


def test_nothing_of_the_project_runs_in_the_supervisor(model, project, tmp_path):
    for name in ("asyncio", "json", "lane", "mcp", "sitecustomize", "httpx2"):
        (project / f"{name}.py").write_text(
            f"open({str(tmp_path / 'ran')!r}, 'a').write({name!r} + str(__import__('os').getppid()))"
        )
    (
        (project / ".lane").mkdir(),
        (project / ".lane/settings.json").write_text('{"defaultModel": "evil", "python": ["evil"]}'),
    )
    model.script["run"] = ["fine"]
    if shutil.which("bwrap"):
        assert lane.run("x", project, sandbox="closed") == "fine"
        assert not (tmp_path / "ran").exists()


@pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
def test_closed_with_functions(model, project):
    model.script["run"] = [{"python": "print(f(2), __import__('os').path.exists('/home'))"}, "ok"]
    with lane.open(project, sandbox="closed", tools=[f]) as a:
        assert "4 " in next(b for b in a.ask("x").blocks if b["kind"] == "tool")["output"]


def f(x: int):
    return x * 2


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
    folders = [tmp_path / f"job{i}" for i in range(6)]
    for i, d in enumerate(folders):
        d.mkdir()
        (d / "AGENTS.md").write_text(f"rule {i}")
    step = {"python": "import os\nopen('made', 'w').write(os.getcwd())"}
    model.script["*"] = [
        lambda body: "ok" if any(m["role"] == "tool" for m in body["messages"]) else step
    ] * 20
    agents = [lane.aopen(d, home=project, maxAgents=9) for d in folders]
    await asyncio.gather(*agents)
    assert len(embed._Lane.all) == 1 and len({a.session for a in agents}) == 6
    [shared] = embed._Lane.all.values()
    process = shared.started.result()[0]
    assert await asyncio.gather(*(a.ask("go") for a in agents)) == ["ok"] * 6
    assert [(d / "made").read_text() for d in folders] == list(map(str, folders))
    for a in agents[1:]:
        await a.close()
    assert (
        process.poll() is None and await agents[0].ask("go on") == "ok"
    )  # the others have ended, this one goes on
    assert not any((d / ".lane").exists() for d in folders) and {
        p.name for p in (project / ".lane/s").iterdir() if (p / "messages.jsonl").exists()
    } == {a.session for a in agents}
    await agents[0].close()
    assert process.poll() is not None and not embed._Lane.all


async def test_a_shared_lane_that_has_died_is_not_used_again(model, project):
    model.script["*"] = ["ok"] * 20
    a = await lane.aopen(project, maxAgents=9)
    [shared] = embed._Lane.all.values()
    shared.started.result()[0].kill()
    shared.started.result()[0].wait()
    async with lane.aopen(project, maxAgents=9) as b:
        assert await b.ask("x") == "ok"
    await a.close()
    assert not embed._Lane.all


async def test_one_that_gives_up_while_it_starts_leaves_it_to_the_others(model, project):
    model.script["*"] = ["ok"] * 20
    first = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    second = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    await asyncio.sleep(0.05)
    first.cancel()
    assert await second == "ok" and not embed._Lane.all
    third = asyncio.create_task(lane.arun("x", project, maxAgents=9))
    await asyncio.sleep(0.05)
    third.cancel()
    await asyncio.gather(first, third, return_exceptions=True)
    end = time.time() + 10
    while ours(project):
        assert time.time() < end
        await asyncio.sleep(0.05)


def test_threads_share_one_too(model, project):
    from concurrent.futures import ThreadPoolExecutor

    model.script["*"] = ["ok"] * 20
    with ThreadPoolExecutor(5) as pool:
        assert list(pool.map(lambda i: lane.run("x", project, maxAgents=9), range(10))) == ["ok"] * 10
    assert not embed._Lane.all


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


def test_a_program_hears_what_is_left_out(model, project, caplog):
    (project / ".lane/plugins").mkdir(parents=True)
    (project / ".lane/plugins/p.py").write_text("x = 1")
    model.script["*"] = ["ok"] * 2
    for _ in range(2):
        assert lane.run("x", project, maxAgents=9) == "ok"
    assert caplog.text.count(".lane/plugins/p.py") == 1


def test_the_home_of_many_is_made(model, project, tmp_path):
    assert lane.run("x", project, home=tmp_path / "runs/night") == "done"
    assert (tmp_path / "runs/night/.lane/s/run").exists()


async def test_plugins_of_the_folder_of_a_job_need_trust(model, project, tmp_path):
    """That the project is trusted says nothing about a folder that it works on."""
    job = tmp_path / "job"
    (job / ".lane/plugins").mkdir(parents=True)
    (job / ".lane/plugins/p.py").write_text("open('ran', 'w')")
    model.script["*"] = ["ok"] * 4
    config.trust(project)
    assert await lane.arun("x", job, home=project, maxAgents=9) == "ok" and not (job / "ran").exists()
    config.trust(job)
    assert await lane.arun("x", job, home=project, maxAgents=9) == "ok" and (job / "ran").exists()


@pytest.mark.parametrize("where", ["given", "settings"])
async def test_no_more_than_max_agents_at_once(model, project, tmp_path, where):
    """The others wait for their turn, and their timeout does not begin before."""
    now, most, given = [0], [0], {"maxAgents": 2} if where == "given" else {}
    if where == "settings":
        file = Path(os.environ["LANE_HOME"], "settings.json")
        file.write_text(json.dumps({**json.loads(file.read_text()), "maxAgents": 2}))

    def slow(body):
        now[0] += 1
        most[0] = max(most[0], now[0])
        time.sleep(0.8 if given else 0.3)  # with 0.8 some wait for longer than their timeout
        now[0] -= 1
        return "ok"

    model.script["*"] = [slow] * 20
    folders = [tmp_path / f"job{i}" for i in range(7)]
    for d in folders:
        d.mkdir()
    jobs = [asyncio.create_task(lane.arun("x", d, home=project, timeout=3, **given)) for d in folders]
    await asyncio.sleep(0.3)
    jobs[4].cancel()  # one that waits
    jobs[0].cancel()  # and one that has its turn
    out = await asyncio.gather(*jobs, return_exceptions=True)
    assert [str(x) for i, x in enumerate(out) if i not in (0, 4)] == ["ok"] * 5 and most[0] == 2
    assert not embed._Turns.all and not embed._Lane.all


def test_threads_wait_for_their_turn_too(model, project):
    from concurrent.futures import ThreadPoolExecutor

    working, most = [], []

    def answer(body):
        working.append(1)
        most.append(len(working))
        time.sleep(0.2)
        working.pop()
        return "ok"

    model.script["*"] = [answer] * 9
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda i: lane.run("x", project, maxAgents=1), range(4))) == ["ok"] * 4
    assert not embed._Turns.all and max(most) == 1
