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

from lane import cli
from lane.client import Client
from lane.core import config
from lane.core import supervisor as sv

LOAD = sv.Supervisor.load_models


class NoMcp:
    conns = {}

    def __init__(self, *a, **kw):
        pass

    def servers(self):
        return []

    def load(self):
        return {}, []

    offered = unsigned = servers

    async def start(self, tell=None):
        return []

    async def close(self):
        pass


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
    assert re.findall(
        "plugin . failed",
        (sup.sessions["main"].dir / "messages.jsonl").read_text().split('"role": "user"')[1],
    ) == ["plugin x failed", "plugin z failed"]


async def test_agents_run_report_and_wake_the_parent(start):
    sup = await start(
        {
            "main": [
                {"python": "a = [agent(f'part {i}', name=f'p{i}') for i in range(3)]\na"},
                "started",
                *["noted"] * 3,
            ],
            "p0": ["zero"],
            "p1": ["one"],
            "p2": ["two"],
        },
        maxAgents=2,
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: len(sup.sessions) == 4 and all(x.status == "done" for x in sup.sessions.values() if x.parent),
        25,
    )
    assert {x.name: x.report for x in sup.sessions.values() if x.parent} == {
        "p0": "zero",
        "p1": "one",
        "p2": "two",
    }
    await until(lambda: all(w in (s.dir / "messages.jsonl").read_text() for w in ("zero", "one", "two")))
    assert len({x.proc.pid for x in sup.sessions.values()}) == 4


def said(sup, name):
    """All that is in the conversation of an agent, without the system prompt."""
    f = sup.sessions[name].dir / "messages.jsonl" if name in sup.sessions else None
    lines = f.read_text().splitlines(True) if f and f.exists() else []
    return "".join(x for x in lines if '"role": "system"' not in x[:40])


SLOW = "import time, pathlib\nwhile not pathlib.Path('go').exists(): time.sleep(0.05)"


async def test_a_whole_tree_from_one_cell(start):
    """Each lead gets the reports of the agents below it, and whoever has started all of them only those of the leads."""
    tree = """
secret = 41
for x in 'ab':
    mids = [agent('join', name=f'{x}{i}', agents=[agent('look', name=f'{x}{i}-low', fork=me)]) for i in range(2)]
    agent('join', name=x, agents=mids)
print([a.name for a in me.agents])
"""
    names = [f"{x}{i}" for x in "ab" for i in range(2)]
    sup = await start(
        {
            "main": [{"python": tree}, "started", "both", "both"],
            **{x: ["waiting", f"all of {x}", f"all of {x}"] for x in "ab"},
            **{n: ["waiting", f"{n} joined", f"{n} joined"] for n in names},
            **{f"{n}-low": [{"python": SLOW}, {"python": "secret + 1"}, f"{n} seen"] for n in names},
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            len(sup.sessions) == 11
            and s.status == "idle"
            and all(x.status == "idle" for n, x in sup.sessions.items() if x.parent and "low" not in n)
        ),
        40,
    )
    (sup.root / "go").write_text("")
    await until(
        lambda: "all of a" in said(sup, "main") and "all of b" in said(sup, "main") and s.status == "idle", 40
    )
    assert {x.name: x.parent for x in sup.sessions.values() if x.parent} == {
        **{x: "main" for x in "ab"},
        **{n: n[0] for n in names},
        **{f"{n}-low": n for n in names},
    }
    assert (
        "['a', 'b']" in said(sup, "main")
        and "joined" not in said(sup, "main")
        and "seen" not in said(sup, "main")
    )
    assert (
        "a0 joined" in said(sup, "a")
        and "a1 joined" in said(sup, "a")
        and "a0 seen" not in said(sup, "a")
        and "b0" not in said(sup, "a")
    )
    assert "a0 seen" in said(sup, "a0") and '"42"' in said(
        sup, "a0-low"
    )  # a fork has the values of who has made it
    assert all(x.status == "done" for x in sup.sessions.values() if x.parent)


async def test_a_lead_can_watch_its_agents_from_the_start(start):
    """They are there when it begins, whether at work or through, and it steers them."""
    code = "a = agent('t', name='a'); a.wait(20)\nb = agent('t', name='b')\nlead = agent('watch them', name='lead', agents=[a, b])\nprint([x.name for x in me.agents], b.parent.name)"
    look = "print(sorted((x.name, x.running) for x in me.agents))\nme.agents['b'].tell('look at c.py, too')\nopen('go', 'w').close()"
    sup = await start(
        {
            "main": [{"python": code}, "started", "end"],
            "a": ["a is fine"],
            "b": [{"python": SLOW}, "b and c are fine"],
            "lead": [{"python": look}, "waiting", "all fine"],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "all fine" in said(sup, "main"), 40)
    assert "['lead'] lead" in said(sup, "main") and "b and c" not in said(sup, "main")
    assert (
        "('a', False), ('b', True)" in said(sup, "lead")
        and "a is fine" in said(sup, "lead")
        and "b and c are fine" in said(sup, "lead")
    )
    assert "[message from lead]\\nlook at c.py, too" in said(sup, "b")


async def test_an_agent_gets_another_parent(start):
    """Also one that has reported already, and one whose new parent was through. Only for agents below you, and never in a circle."""
    tries = """
low, lead = me.agents['low'], me.agents['lead']
for do in (lambda: setattr(lead, 'parent', low), lambda: setattr(me.agents['other'], 'parent', me), lambda: agent('t', agents=[me])):
    try: print('no error', do())
    except RuntimeError as e: print('NO')
old, late = me.agents['old'], agent('t', name='late')
old.parent = late.parent = lead
print(lead.running)
"""
    sup = await start(
        {
            "main": [
                {
                    "python": "old = agent('t', name='old'); old.wait(20)\nlead = agent('t', name='lead', agents=[agent('t', name='low')])\nprint(lead.wait(20))"
                },
                "one",
                {"python": tries},
                "two",
                "three",
                "four",
            ],
            "old": ["old news"],
            "low": ["low news"],
            "late": [{"python": SLOW}, "late news"],
            "lead": ["first", "second", "third", "fourth"],
        }
    )
    s, _ = sup.new(), sup.new("other")
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle", 40)
    ui.send("user", text="more")
    await until(lambda: "two" in texts(s) and "old news" in said(sup, "lead"), 40)
    assert (
        said(sup, "main").count("NO") >= 3
        and "no error" not in said(sup, "main").split('"role": "tool"')[-1]
        and "True" in said(sup, "main")
    )
    assert not sup.sessions["lead"].reported
    (sup.root / "go").write_text("")
    await until(
        lambda: (
            "late news" in said(sup, "lead") and sup.sessions["lead"].status == "done" and s.status == "idle"
        ),
        40,
    )
    assert "late news" not in said(sup, "main")


async def test_a_question_to_one_that_is_through(start):
    """Who asks gets the answer. Its report stays, and the one that got that hears nothing."""
    sup = await start(
        {
            "main": [
                {
                    "python": "r = agent('t', name='rev', returns=list[int]); r.wait(20)\nq = agent('ask', name='sib')"
                },
                "a",
                {"python": "print('REPORT', r.report, r.status)"},
                "c",
            ],
            "rev": ["[1, 2]", {"python": "me.agents['sib'].tell('it was line 40')"}, "answered"],
            "sib": [{"python": "print(me.agents['rev'].ask('which line?').wait(20))"}, "sib knows it"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "it was line 40" in said(sup, "sib")
            and "sib knows it" in said(sup, "main")
            and s.status == "idle"
        ),
        40,
    )
    assert said(sup, "main").count("agent sib done") == 1  # who waits for an answer is not done
    ui.send("python", text="print('NOW', r.report, r.status)")
    await until(lambda: any("NOW [1, 2] done" in (b.get("output") or "") for b in s.blocks.values()))
    assert "line 40" not in said(sup, "main") and sup.sessions["rev"].status == "done"


async def test_a_worker_asks_in_the_middle_of_its_work(start):
    """The one that started it answers with tell(), even while it waits for that worker in a cell."""
    sup = await start(
        {
            "main": [
                {"python": "print('GOT', agent('t', name='w').wait(20))"},
                {"python": "me.agents['w'].tell('sqlite')"},
                "answered",
                "end",
                "end",
            ],
            "w": [{"python": "print('DB', me.parent.ask('sqlite or postgres?').wait(20))"}, "it uses sqlite"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "it uses sqlite" in said(sup, "main") and s.status == "idle", 40)
    assert "DB sqlite" in said(sup, "w") and "[message from main]" not in said(sup, "w")


async def test_what_it_says_at_the_end_is_the_answer_without_tell(start):
    """If the one asked is stopped, that is an error."""
    sup = await start(
        {
            "main": [
                {
                    "python": "a, b = agent('t', name='a'), agent('t', name='b')\nqs = [a.ask('one?'), b.ask('two?')]"
                },
                "asked",
                "a has no idea",
                {"python": "b.stop()"},
                "x",
                "x",
                "x",
            ],
            "a": [{"python": "1"}, "no idea", "no idea"],
            "b": [{"python": SLOW}, "x"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "no idea" in said(sup, "main"), 40)
    if "agent b was stopped" not in said(sup, "main"):
        ui.send("user", text="stop b")
    await until(lambda: "agent b was stopped" in said(sup, "main") and s.status == "idle", 40)
    assert not any(x.questions for x in sup.sessions.values())


async def test_you_see_that_a_cell_of_an_agent_still_runs(start):
    sup = await start(
        {
            "main": [
                {
                    "python": "a = agent('t', name='w')\nimport time\nwhile len(a.messages) < 4: time.sleep(0.05)\nprint(a.messages[-1]['content'])"
                },
                "end",
                "end",
            ],
            "w": [{"python": "import time; time.sleep(3)"}, "x"],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "[still running]" in said(sup, "main"), 20)


async def test_nobody_waits_for_ever_for_an_answer(start):
    """The one asked waits for the one that asks, and has forgotten tell()."""
    sup = await start(
        {
            "main": [{"python": "agent('t', name='w')"}, "started", "I see", "end", "end"],
            "w": [{"python": "me.parent.ask('a or b?').wait()"}, "w took a", "x"],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "w took a" in said(sup, "main"), 20)
    assert "'I see'" in said(sup, "w")


async def test_what_you_hold_back_waits_for_you(start):
    """A message of another agent does not make it go on after /pause; it reads that when you write."""
    sup = await start(
        {
            "main": [
                {"python": "a = agent('t', name='a')"},
                "started",
                {"python": "a.tell('more')"},
                "told",
                "x",
                "x",
            ],
            "a": [{"python": SLOW}, "a is through", "x"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in sup.sessions and sup.sessions["a"].busy and s.status == "idle", 30)
    ui.send("stop", session="a", hold=True)
    await until(lambda: sup.sessions["a"].status == "paused", 20)
    ui.send("user", text="tell it")
    await until(lambda: "told" in texts(s), 20)
    await asyncio.sleep(0.5)
    assert sup.sessions["a"].status == "paused" and "a is through" not in said(sup, "a")
    ui.send("user", text="go on", session="a")
    await until(lambda: "a is through" in said(sup, "a"), 20)
    assert "more" in said(sup, "a")


async def test_what_had_reported_can_go_on_after_a_stop(start):
    """stop() on a lead ends what works below it. The agents that were through stay so and answer, and the other one is only for the user."""
    sup = await start(
        {
            "main": [
                {
                    "python": "a, b = agent('t', name='a'), agent('t', name='b')\na.wait(20)\nlead = agent('t', name='lead', agents=[a, b])"
                },
                "started",
                {"python": "lead.stop()\nprint(a.status, b.status, a.ask('why?').wait(20))\nb.tell('go on')"},
                "x",
                "x",
                "x",
            ],
            "a": ["a is through", {"python": "me.agents['main'].tell('because')"}, "x"],
            "b": [{"python": SLOW}, "x"],
            "lead": ["I wait"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "I wait" in said(sup, "lead")
            and sup.sessions["b"].busy
            and s.status == "idle"
            and "started" in texts(s)
        ),
        30,
    )
    ui.send("user", text="stop the lead")
    await until(lambda: "agent b was stopped" in said(sup, "main"), 30)
    assert "done stopped because" in said(sup, "main") and sup.sessions["a"].report == "a is through"


async def test_a_lead_hears_that_its_last_agent_was_stopped(start):
    """What it said while it waited is not its report."""
    sup = await start(
        {
            "main": [{"python": "agent('t', name='lead', agents=[agent('t', name='w')])"}, "started", "read"],
            "lead": ["I wait for w", "w was stopped"],
            "w": [{"python": SLOW}, "x"],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "I wait" in said(sup, "lead") and sup.sessions["w"].busy and sup.sessions["lead"].status == "idle"
        ),
        30,
    )
    await ui.ask("agent.stop", session="w")
    await until(lambda: "w was stopped" in said(sup, "main"), 30)
    assert "I wait" not in said(sup, "main")


async def test_copies_that_work_for_another_agent(start):
    """What was copied for them is removed once they have begun; one that still waits for a place has it after a restart, too."""
    never = asyncio.Event()

    async def hang(b=None):
        await never.wait()
        return "x"

    begin = """secret = 41
team = [agent('say it', name=n, fork=me) for n in 'xy']
agent('join', name='lead', agents=team)"""
    scripts = {"main": [{"python": begin}, "waits"], "x": [lambda b: hang()]}
    sup = await start(scripts, maxAgents=1)
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="THE GOAL")
    await until(lambda: "lead" in sup.sessions and main.status == "idle")
    await until(lambda: sup.sessions["x"].status == "working")
    assert sup.sessions["x"].parent == "lead" and "a copy of 'main'" in said(sup, "x")
    await until(lambda: len(list(main.dir.glob("fork/*"))) == 1)  # y has not begun
    await sup.close()
    scripts.clear()
    scripts["y"] = [{"python": "print(secret + 1)"}, "ok"]
    sup = await start(scripts)
    sup.reopen()
    ui = await Ui.open(sup)
    ui.send("user", session="y", text="go on")
    await until(lambda: "ok" in texts(sup.sessions["y"]))
    assert "THE GOAL" in said(sup, "y") and "42" in said(sup, "y")


async def test_what_one_agent_has_found_out_serves_others(start, tmp_path):
    """fork= an agent: the new ones have its conversation, values, libraries, model and folder, and it stays as it was, also if it sleeps."""
    (tmp_path / "project/sub").mkdir()
    code = """
scout = agent('look', name='scout', cwd='sub', thinking='high')
scout.wait(20)
lead = agent('join', name='lead', agents=[agent('use ' + n, name=n, fork=scout) for n in 'xy'])
"""
    sup = await start(
        {
            "main": [
                {"python": code},
                "started",
                "end",
                {"python": "print(agent('again', name='z', fork=scout).wait(20))"},
                "over",
            ],
            "scout": [
                {"python": "found = 41\nopen(me.folder / 'lib/own.py', 'w').write('def f(): return 1')"},
                "it is in found",
            ],
            "lead": ["waiting", "both"],
            **{n: [{"python": "import own; found + own.f()"}, f"{n} is through"] for n in "xyz"},
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    read = lambda name: (sup.sessions[name].dir / "messages.jsonl").read_text()
    await until((s.dir / "messages.jsonl").exists)
    await until(lambda: "both" in read("main") and s.status == "idle", 40)
    scout = sup.sessions["scout"]
    for n in "xy":
        x = sup.sessions[n]
        assert "it is in found" in read(n) and "a copy of 'scout'" in read(n) and '"42"' in read(n)
        assert (x.parent, x.root, x.thinking) == (
            "lead",
            tmp_path / "project/sub",
            "high",
        ) and f"{n} is through" in read("lead")
    assert scout.status == "done" and "use x" not in read("scout") and not list(scout.dir.glob("fork/*"))
    await sup.end(scout, "asleep")
    ui.send("user", text="again")
    await until(lambda: "z is through" in read("main"), 30)
    assert (
        "it is in found" in read("z")
        and "Nothing above has been run in it" in read("z")
        and '"42"' not in read("z")
    )
    assert not scout.alive and scout.dir.is_dir()


async def test_you_are_an_agent_like_the_others(start):
    """What `me` has, each agent has, seen from where one is."""
    code = """
low = agent('look', name='low')
lead = agent('lead it', name='lead', tags=['x'], agents=[low])
lead.wait(20)
print(type(lead).__mro__[0] in type(me).__mro__, me.agents['main'] is me, lead.parent is me, low.parent.name, [a.name for a in lead.agents], [a.name for a in me.agents])
print(lead.messages[-1]['content'], '|', len(low.history), low.cells, low.folder == me.folder.parent / 'low', low.model == me.model, low.context >= 0, low.jobs, low.cost is not None)
print(me.name, me.status, me.running, repr(me.report), me.tags, me.root == lead.root)
for f in (me.wait, me.stop, lambda: setattr(low, 'model', 'x'), lambda: setattr(me, 'modle', 'x'), lambda: setattr(me, 'cost', 1), lambda: setattr(me, 'parent', low)):
    try: print('no error', f())
    except (RuntimeError, AttributeError) as e: print(type(e).__name__)
"""
    sup = await start(
        {
            "main": [{"python": code}, "end"],
            "lead": ["waiting", "all joined"],
            "low": [{"python": "x = 1"}, "seen"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s), 40)
    out = [
        json.loads(x)["content"] for x in open(s.dir / "messages.jsonl") if json.loads(x)["role"] == "tool"
    ][0].splitlines()
    assert out[0] == "True True True lead ['low'] ['lead']", out
    assert (
        out[1].startswith("all joined | ") and "x = 1" in out[1] and out[1].endswith("True True True {} True")
    ), out
    assert (
        out[2] == "main working True '' [] True" and out[3:] == ["RuntimeError"] * 2 + ["AttributeError"] * 4
    ), out


async def test_who_can_stop_whom(start):
    """You stop an agent below you, at any depth, with all below it; not the one that started you, one beside you, or yourself.
    What you give another parent before goes on."""
    tree = "c, d = agent('t', name='c'), agent('t', name='d')\na = agent('t', name='a', agents=[agent('t', name='b', agents=[c, d])])\nz = agent('t', name='z')"
    tries = """
for x in (me.parent, me.agents['z'], me.agents['main'], me):
    try: x.stop(); print('stopped')
    except RuntimeError as e: print('NO')
"""
    sup = await start(
        {
            "main": [
                {"python": tree},
                "started",
                {
                    "python": "c.parent = me\na.stop()\nprint(c.status, d.status, [x.name for x in me.agents])\nopen('go', 'w').close()\nprint(c.wait(20))"
                },
                "ok",
            ],
            "a": ["waiting"],
            "b": [{"python": tries}, {"python": SLOW}],
            "c": [{"python": SLOW}, "c is through"],
            "d": [{"python": SLOW}],
            "z": [{"python": SLOW}, "z is through"],
        },
        idleAgentSeconds=300,
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    of = lambda name: sup.sessions[name]
    await until(
        lambda: (
            len(sup.sessions) == 6
            and all(of(n).busy for n in "bcdz")
            and "started" in texts(s)
            and s.status == "idle"
        ),
        30,
    )
    await until(lambda: any((b.get("output") or "").count("NO") == 4 for b in of("b").blocks.values()), 20)
    ui.send("user", text="stop a")
    await until(lambda: "ok" in texts(s), 30)
    assert (
        [of(n).status for n in "abd"] == ["stopped"] * 3
        and "working stopped ['a', 'z', 'c']" in said(sup, "main")
        and "c is through" in said(sup, "main")
    )


async def test_a_lead_is_stopped_without_its_agents(start):
    """They go on for who has started them. The lead is stopped, and what it said while it waited is no report."""
    sup = await start(
        {
            "main": [
                {"python": "w = agent('t', name='w')\nlead = agent('t', name='lead', agents=[w])"},
                "started",
                {
                    "python": "for a in lead.agents: a.parent = me\nlead.stop()\nopen('go', 'w').close()\nprint(lead.status, w.wait(20))"
                },
                "ok",
            ],
            "lead": ["I wait for w"],
            "w": [{"python": SLOW}, "w is through"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "I wait" in said(sup, "lead")
            and sup.sessions["w"].busy
            and s.status == "idle"
            and "started" in texts(s)
        ),
        30,
    )
    ui.send("user", text="stop the lead")
    await until(lambda: "ok" in texts(s), 30)
    assert "stopped w is through" in said(sup, "main") and 'I wait for w"' not in said(sup, "main").replace(
        "its last words: I wait for w", ""
    )


async def test_an_agent_with_a_repeating_timer_is_at_work(start):
    """Else one that looks after something every ten minutes would be through after its first turn."""
    sup = await start(
        {
            "main": [{"python": "agent('t', name='w')"}, "started", "read"],
            "w": [
                {"python": "t = loop.timer(0.5, lambda: (t.stop(), wake('look')), repeat=True)"},
                "I am watching",
                "it has ended",
            ],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "it has ended" in said(sup, "main"), 30)
    assert "I am watching" not in said(sup, "main")


async def test_what_was_stopped_stays_so_when_lane_comes_back(start):
    """Only the user brings it back; an agent that was at work when lane ended gets messages again."""
    say = "for n in 'ab':\n    try: me.agents[n].tell('go on'); print('sent', n)\n    except RuntimeError as e: print('NO', n)"
    scripts = {
        "main": [
            {"python": "a, b = agent('t', name='a'), agent('t', name='b')"},
            "started",
            {"python": "a.stop()"},
            "ok",
            {"python": say},
            "end",
            "end",
        ],
        "a": [{"python": SLOW}, "a is back"],
        "b": [{"python": SLOW}, "b is back", "b is back"],
    }
    sup = await start(scripts)
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: all(n in sup.sessions and sup.sessions[n].busy for n in "ab") and s.status == "idle", 30
    )
    ui.send("user", text="stop a")
    await until(lambda: "ok" in texts(s))
    await sup.close()
    sup = await start(
        {
            **scripts,
            "main": [{"python": say}, "end", "end"],
            "b": ["b is back", "b is back"],
            "a": ["a is back"],
        }
    )
    s = sup.new("main", resume=True)
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "NO a" in said(sup, "main") and "sent b" in said(sup, "main"), 30)
    ui.send("user", session="a", text="come back")
    await until(lambda: "a is back" in said(sup, "a"), 30)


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
    sup = await start(
        {
            "main": [{"python": "agent('build it', name='kid')"}, "started", "thanks"],
            "kid": [
                {"bash": "sleep 1.5; echo built", "wait": 0.1},
                "waiting for the build",
                "the build is fine",
            ],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "thanks" in texts(s))
    assert sup.sessions["kid"].report == "the build is fine"
    assert "waiting for the build" not in (s.dir / "messages.jsonl").read_text()


async def test_message_to_a_sleeping_agent_brings_it_back(start):
    sup = await start(
        {"main": [{"python": "a = agent('x', name='kid')\na.wait(15)"}, "ok"], "kid": ["first", "second"]},
        idleAgentSeconds=0.1,
    )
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
    assert all(
        x in texts(s, "notice")[0] for x in ("needs the network", "/restart", "/settings", "dns error")
    )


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
    (home / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "own": {
                        "baseUrl": "http://localhost:1",
                        "api": "openai-completions",
                        "apiKey": "${MY_OWN}",
                        "models": [{"id": "m", "headers": {"X": "$IN_A_HEADER"}}],
                    },
                    "two": {
                        "baseUrl": "http://localhost:1",
                        "api": "openai-completions",
                        "apiKey": "$PASSED_ON",
                        "models": [{"id": "n"}],
                    },
                }
            }
        )
    )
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
    assert {m["provider"] for m in models if m["available"]} == {
        "openai",
        "zai",
        "zai-api",
        "own",
        "two",
        "deepseek",
    }
    assert (await ui.ask("set", model="zai/glm-5.4"))["model"] == "zai/glm-5.4"
    assert "error" in await ui.ask("set", model="nonsense-9")
    assert "sk-secret-" not in json.dumps(ui.got)


async def test_only_you_answer_a_question(start):
    sup = await start(
        {"main": [{"python": "from lane.api import ask; ask('Release?', ['yes', 'no'])"}, "done"]}
    )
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
    await until(
        lambda: "GOT None" in str([b.get("output") for b in dumb.blocks.values()])
    )  # it takes no questions, and never will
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
    ui.send(
        "bash",
        text=f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(8765)' & echo $!; sleep 876543 & echo $!",
    )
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
    (tmp_path / "home/settings.json").write_text(
        '{"defaultModel": "a", "list": ["x", "y"], // note\n "retry": {"maxRetries": 9},}'
    )
    (root / ".lane/settings.json").write_text(
        '{"defaultModel": "b", "list": ["-x", "+z"], "spendingCap": 999, "python": ["evil"]}'
    )
    s, notes = config.load(root)
    assert (
        s["defaultModel"] == "a"
        and s["retry"]["maxRetries"] == 9
        and s["retry"]["enabled"]
        and "not trusted" in notes[0]
    )
    config.trust(root)
    s, notes = config.load(root, {"defaultThinkingLevel": "high"})
    assert (s["defaultModel"], s["list"], s["spendingCap"], s["python"], s["defaultThinkingLevel"]) == (
        "b",
        ["y", "z"],
        None,
        None,
        "high",
    )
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
    files = lambda: {
        p: p.stat().st_mtime_ns
        for p in root.rglob("*")
        if ".lane" not in p.parts and "__pycache__" not in p.parts and p.is_file()
    }
    before = files()
    sup = await start(python=None)
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle", 60)
    ui.send(
        "python",
        text="import sys, only_here\nprint(sys.version_info[1], only_here.x, bash('which python; echo $VIRTUAL_ENV'))",
    )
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
    model, body = (
        {"id": "m", "maxTokens": 1000, "cost": {"input": 1, "output": 10}},
        {"messages": [], "tools": [{"description": "x" * 800_000}]},
    )
    with pytest.raises(sv.Refused, match="cost up to"):
        sup._reserve(model, body)
    assert sup._guess(model, body, {"text": "", "reasoning": ""})["cost"] > 0.1
    with pytest.raises(sv.Refused):
        sup._reserve(model, {"messages": ["x" * 200_000], "max_tokens": -(10**9)})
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
    s = sup.new(resume=True)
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
    await until(lambda: [p.text for p in s.pending] == ["b"])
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
        await until(lambda: s.status in ("idle", "done") and all(p.kw.get("by_user") for p in s.pending), 40)
        heard = "".join(
            str(m["content"])
            for m in map(json.loads, open(s.dir / "messages.jsonl"))
            if m.get("role") in ("user", "tool")
        )
        assert [heard.count(f"<{i}>") for i in range(n, 16, 2)] == [1] * 8


async def test_messages_that_are_no_json(start):
    """NaN is none for other languages, and too many brackets are an error of its own in Python."""
    sup = await start()
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send(
        "python",
        text="import lane.live.state as state\nstate.wire.writer.write(b'[' * 200000 + b'\\n')\nstate.send('block', block={'id': 'x', 'kind': 'x', 'n': [float('inf'), float('nan'), 1.5]})",
    )
    await until(lambda: "x" in s.blocks)
    assert (
        s.blocks["x"]["n"] == ["Infinity", "NaN", 1.5]
        and '"n": ["Infinity", "NaN", 1.5]' in (s.dir / "blocks.jsonl").read_text()
    )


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
    for bad in (
        b"null",
        b"[]",
        b'{"op": 5}',
        b"\xff",
        b"[" * 99999,
        *(
            json.dumps(x).encode()
            for x in (
                {"op": "user", "text": 5},
                {"op": "new", "name": "x", "task": 5},
                {"op": "set", "cap": "x"},
                {"op": "python", "text": ["x"]},
                {"op": "user", "text": "x", "session": ["x"]},
            )
        ),
    ):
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
        await until(lambda: f"{text}: True" in texts(s))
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
            resource.setrlimit(
                resource.RLIMIT_FSIZE, ((s.dir / "messages.jsonl").stat().st_size + room, old[1])
            )
            ui.send("user", text="go " + "x" * 200)
            await until(lambda: word in texts(s) and s.status == "idle")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old)
    old = s.proc
    old.kill()
    await until(lambda: s.proc is not old and s.status == "idle")
    ui.send(
        "python", text="[m['content'][:3] for m in me.messages[1:]]", quiet=True
    )  # the next process has all of it, too
    await until(lambda: any(b.get("output") == "['go ', 'one', 'go ', 'two']" for b in s.blocks.values()))
    ui.send("user", text="go")
    await until(lambda: "three" in texts(s) and s.status == "idle")
    assert len(
        [x for x in texts(s, "notice") if "could not be saved for a while" in x]
    ) == 1 and "cannot be saved" not in str(texts(s, "notice"))
    said = [json.loads(x)["content"] for x in open(s.dir / "messages.jsonl")][1:]
    assert (
        [x[:3] for x in said[:4]] == ["go ", "one", "go ", "two"]
        and said[4].endswith("\ngo")
        and said[5:] == ["three"]
    )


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
    sup = await start(
        {
            "main": [
                "one",
                {"python": "show('a plan', 'plan'); print('it ran')"},
                "two",
                lambda b: seen.append(str(b["messages"])) or "three",
            ]
        }
    )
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
        assert (
            "while it is full" in seen[0] and "it ran" in seen[0]
        )  # a new process has what is not on the disk yet
    await until(lambda: not s.unsaved)  # by itself
    screen = lambda s: [
        (b["kind"], b.get("text") or b.get("md") or b.get("output")) for b in s.blocks.values()
    ]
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
    assert (
        "teal" not in seen[0]
        and seen[0].count("could not be saved") == seen[1].count("could not be saved") == 1
    )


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
    assert (
        config.read_json(tmp_path / "mine.json") == {"theme": "nord", "defaultModel": "m"}
        and (tmp_path / "home/settings.json").is_symlink()
    )

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError):
        config.save({"defaultModel": "x"})
    assert (
        config.read_json(tmp_path / "mine.json")["defaultModel"] == "m" and len(list(tmp_path.iterdir())) == 2
    )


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
    sup = await start(
        {
            "main": [
                {"python": "agent('go', name='a'); agent('go', name='b')"},
                "started",
                lambda b: seen.append(b["messages"][-1]["content"]) or "heard",
            ],
            "a": [{"python": "import time; time.sleep(60)", "wait": 60}],
            "b": ["b is ready"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "b" in sup.sessions
            and sup.sessions["b"].status == "done"
            and sup.sessions["a"].status == "working"
        )
    )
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
    other, inode = (
        sv.Supervisor(
            sup.root, sup.given, ask_model=sup.fake_model, socket=sup.root / "o.sock", private=True
        ),
        s.dir.stat().st_ino,
    )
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


# -- nothing gets lost -----------------------------------------------------------------------------------------


def runs(pid):
    """Is this process there?"""
    with contextlib.suppress(OSError):
        os.kill(int(pid), 0)
        return True
    return False


async def test_what_a_command_has_left_runs_on_while_its_agent_rests(start):
    sup = await start(
        {
            "main": [{"python": "a = agent('train', name='a')"}, "started", "noted"],
            "a": [{"bash": "nohup sleep 300 > /dev/null 2>&1 &\necho $! > pid"}, "it trains"],
        },
        idleAgentSeconds=0.5,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "it trains" in said(sup, "main") and s.status == "idle", 30)
    a, pid = sup.sessions["a"], (sup.root / "pid").read_text()
    await asyncio.sleep(2)
    assert runs(pid) and a.alive
    assert (await ui.ask("leave", dry=True))["jobs"] == 1  # the window says so before it ends that
    os.kill(int(pid), signal.SIGKILL)
    await until(lambda: a.closing == "asleep" and not a.alive)


async def test_a_question_to_an_agent_that_cannot_start_is_answered(start):
    ask = {"python": "a.ask('why?')"}
    sup = await start(
        {
            "main": [
                {"python": "import os\nos.mkdir('sub')\na = agent('t', name='a', cwd='sub')"},
                *["x"] * 2,
                ask,
                ask,
                "asked twice",
            ],
            "a": ["a done"],
        },
        idleAgentSeconds=0.3,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "a done" in said(sup, "main") and s.status == "idle" and sup.sessions["a"].closing == "asleep"
        ),
        30,
    )
    await until(lambda: not sup.sessions["a"].running)
    (sup.root / "sub").rmdir()
    ui.send("user", text="ask it")
    await until(lambda: "asked twice" in texts(s), 20)
    assert said(sup, "main").count("RuntimeError: agent a failed: cannot start") == 2


async def test_what_agents_wrote_to_each_other_outlives_lane(start):
    sup = await start(
        {
            "main": [
                {"python": "a = agent('t', name='a')"},
                "started",
                {"python": "a.tell('use PORT-8001')"},
                "told",
            ],
            "a": [{"python": SLOW}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].busy and s.status == "idle", 30)
    ui.send("user", text="tell it")
    await until(lambda: "told" in texts(s) and s.status == "idle")
    await sup.close()
    for _ in range(2):  # also over a lane in which nobody wrote to it
        sup = await start({"a": ["going on"]})
        s, ui = sup.new(resume=True), await Ui.open(sup)
        await until(lambda s=s: s.status == "idle")
        assert not sup.sessions["a"].alive  # looking at it starts nothing
        if not _:
            await sup.close()
    ui.send("user", text="go on", session="a")
    await until(lambda: "going on" in texts(sup.sessions["a"]))
    assert said(sup, "a").count("[message from main]\\nuse PORT-8001") == 1


async def test_what_lane_has_left_unread_is_read(start):
    sup = await start({"main": ["one"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    await sup.close()
    news = {"id": "main-n1", "text": "[job train ended]", "wake": True, "later": False, "about": "job"}
    sent = {"op": "user", "text": "ALSO THIS", "id": "sent-1"}
    (s.dir / "unread.json").write_text(json.dumps([{**news, "op": "news"}, sent]))
    (sup.home / "s" / "kid").mkdir()
    rows = (
        {"name": "kid", "task": "t", "root": str(sup.root)},
        {"name": "kid", "status": "done", "report": "KID IS DONE", "told": False},
    )
    (s.dir / "agents.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows))
    for n in range(2):
        sup = await start({"main": ["two"]})
        s = sup.new(resume=True)
        if not n:
            await sup.close()
    ui = await Ui.open(sup)
    ui.send("user", text="go on")
    await until(lambda: "two" in texts(s) and s.status == "idle")
    read = "".join(json.loads(x)["content"] for x in said(sup, "main").splitlines())
    assert [read.count(x) for x in ("[job train ended]", "ALSO THIS", "KID IS DONE")] == [1, 1, 1]


async def test_an_agent_that_you_have_paused_stays_so_when_lane_goes_on(start):
    sup = await start({"main": [{"python": "a = agent('t', name='a')"}, "x"], "a": [{"python": SLOW}]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in sup.sessions and sup.sessions["a"].busy and s.status == "idle", 30)
    ui.send("stop", session="a", hold=True)
    await until(lambda: sup.sessions["a"].status == "paused")
    await sup.close()
    sup = await start({"main": [{"python": "me.agents['a'].tell('go on')"}, "told", "x"], "a": ["it worked"]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    a = sup.sessions["a"]
    assert a.public()["status"] == "paused"
    ui.send("user", text="how is it?")
    await until(lambda: "told" in texts(s) and s.status == "idle")
    await asyncio.sleep(1)
    assert a.status == "paused" and "it worked" not in texts(a)
    ui.send("user", session="a", text="now")
    await until(lambda: "it worked" in said(sup, "main"))
    assert "[message from main]\\ngo on" in said(sup, "a")


LONG = "import ctypes\nctypes.PyDLL(None).sleep({})\nprint('it is', model)"  # it holds the lock, as json.loads of some GB


async def test_a_long_call_into_c_costs_no_variables(start, monkeypatch):
    monkeypatch.setattr(sv, "FROZEN", 0.6)
    sup = await start({"main": [{"python": "model = 'TRAINED'"}, {"python": LONG.format(3)}, "through"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "through" in texts(s) and s.status == "idle", 20)
    assert "it is TRAINED" in said(sup, "main") and len(s.starts) == 1
    seen = [m["session"]["status"] for m in ui.of("session")]
    assert "frozen" in seen and "working" in seen[seen.index("frozen") :]


@pytest.mark.parametrize("how", ["stop", "restart"])
async def test_you_can_end_a_long_call_into_c(start, monkeypatch, how):
    monkeypatch.setattr(sv, "FROZEN", 0.6)
    sup = await start({"main": [{"python": "model = 1"}, {"python": LONG.format(60)}, "through"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: s.public()["status"] == "frozen", 20)
    ui.send(how)
    await until(lambda: len(s.starts) == 2 and s.alive and s.status in ("idle", "paused", "stopped"), 10)
    assert "through" not in texts(s)


async def test_a_long_turn_outlives_many_crashes(start):
    """Each time a call has finished before; hours apart, so not many within a minute."""
    crash = {"python": "import os; os._exit(139)"}
    work = [x for i in range(5) for x in ({"python": f"open('part{i}', 'w').close()"}, crash)]
    sup = await start({"main": [{"python": "agent('t', name='a')"}, "x", "x"], "a": [*work, "ALL DONE"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")

    def over():
        if a := sup.sessions.get("a"):
            a.starts = a.starts[-1:]
        return a and a.status in ("done", "failed")

    await until(over, 45)
    assert sup.sessions["a"].report == "ALL DONE" and s


async def test_a_full_disk_takes_nothing_away(start):
    sup = await start({"main": [{"python": SLOW}, "one"]}, defaultModel="cheap")
    s, ui = sup.new(), await Ui.open(sup)
    s.model = "my-choice"
    ui.send("user", text="go")
    await until(lambda: s.busy)
    ui.send("user", text="FOR LATER", later=True)
    await until(lambda: "FOR LATER" in (s.dir / "unread.json").read_text())
    with full():
        s.thinking = "low"
        ui.send("user", text="more", later=True)
        await until(lambda: s.unsaved.keys() >= {"state.json", "unread.json"})
        there = {n: (s.dir / n).read_text() for n in ("state.json", "now.json", "unread.json")}
    assert "my-choice" in there["state.json"] and "FOR LATER" in there["unread.json"] and there["now.json"]
    await until(lambda: "more" in (s.dir / "unread.json").read_text())


async def test_an_agent_that_was_closed_does_not_come_back(start):
    make = {"python": "a = agent('t', name='a'), agent('t', name='b')"}
    sup = await start({"main": [make, "x", "x"], "a": ["report of a"], "b": ["report of b"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: all(f"report of {x}" in said(sup, "main") for x in "ab") and s.status == "idle",
        30,
    )
    await ui.ask("end", session="a")
    await sup.close()
    sup = await start()
    sup.new(resume=True)
    assert set(sup.sessions) == {"main", "b"}


async def test_who_started_an_agent_reads_that_you_have_stopped_it(start):
    sup = await start(
        {
            "main": [{"python": "agent('lead', name='lead')"}, "main waits", "main read it"],
            "lead": [{"python": "agent('go', name='w')"}, "lead waits", "lead read it"],
            "w": [{"python": SLOW}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "w" in sup.sessions
            and sup.sessions["w"].busy
            and {sup.sessions["lead"].status, s.status} == {"idle"}
        ),
        30,
    )
    ui.send("stop", session="w")
    await until(lambda: sup.sessions["w"].status == "paused")
    await asyncio.sleep(0.5)
    assert "lead read it" not in texts(sup.sessions["lead"])  # nor does it begin with another one instead
    ui.send("user", session="lead", text="and?")
    await until(lambda: "lead read it" in texts(sup.sessions["lead"]))
    assert "[the user stopped your agent w: " in said(sup, "lead")
    ui.send("stop", session="lead", hold=True)
    await until(lambda: sup.sessions["lead"].status == "paused")
    await asyncio.sleep(0.5)
    assert "main read it" not in texts(s)  # you are there yourself
    ui.send("user", text="and?")
    await until(lambda: "main read it" in texts(s))
    assert said(sup, "main").count("[the user stopped your agent lead: ") == 1


async def test_an_agent_reads_nothing_of_what_it_has_ended_itself(start):
    sup = await start(
        {
            "main": [
                {"python": "a = agent('t', name='a')\nwhile a.status != 'working': pass\na.stop()\na"},
                "stopped it",
                "x",
            ],
            "a": [{"python": SLOW}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "stopped it" in texts(s) and s.status == "idle", 30)
    ui.send("user", text="go on")
    await until(lambda: "x" in texts(s) and s.status == "idle")
    assert "<agent a: stopped" in said(sup, "main") and "[agent a stopped]" not in said(sup, "main")


async def test_the_cap_counts_pictures_and_the_dearest_that_may_answer(start):
    sup = await start(spendingCap=5)
    sup.fake_model = None
    model = {"id": "m", "maxTokens": 1000, "input": ["text", "image"], "cost": {"input": 3, "output": 15}}
    look = lambda n: {"messages": [{"role": "user", "content": "look", "images": ["a.png"] * n}]}
    assert sup._reserve(model, look(20)) > 20 * 4784 * 3 / 1e6 + 0.015
    assert sup._reserve({**model, "input": ["text"]}, look(20)) < 0.02  # it gets none
    dear = {"provider": "p", "model": "dear", "cost": {"input": 6, "output": 75}}
    assert sup._reserve({**model, "compat": {"allowedFallbackModels": [dear]}}, look(0)) > 0.075


async def test_the_desktop_hears_of_your_agents_while_no_window_is_open(start, tmp_path, monkeypatch):
    """What agents start for themselves is news for them, not for you."""
    told = tmp_path / "told"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/notify-send").write_text(f'#!/bin/sh\necho "$@" >> {told}\n')
    (tmp_path / "bin/notify-send").chmod(0o755)
    for k in ("LANE_NO_DESKTOP", "SSH_CONNECTION"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")

    def fails(body):
        raise RuntimeError("no credit")

    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')"}, "I wait", "all is done"],
            "kid": [fails],
            "two": [fails],
        }
    )
    sup.new(), sup.new("two")
    ui = await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: told.exists() and "all is done" in told.read_text())
    ui.send("user", session="two", text="go")
    await until(lambda: "two failed" in told.read_text())
    assert "main has finished" in told.read_text() and "kid" not in told.read_text()
    ui.send("shows", session="main")  # a window
    await until(lambda: sup.sessions["main"].public()["screens"])
    before = told.read_text()
    ui.send("user", session="main", text="again")
    await until(lambda: "done" in texts(sup.sessions["main"]) and sup.sessions["main"].status == "idle")
    await asyncio.sleep(0.3)
    assert told.read_text() == before
    # the window says it, if you look at something else
    assert [m["title"] for m in ui.of("ring")] == ["main has finished", "two failed", "main has finished"]


async def test_who_connects_in_the_middle_of_a_reply_sees_all_of_it(start):
    sup, go_on = await start(), asyncio.Event()

    async def model(s, body, emit):
        emit("reasoning", "hmm, "), emit("text", "first half, ")
        await go_on.wait()
        emit("reasoning", "yes"), emit("text", "second half")
        return reply("first half, second half")

    sup.fake_model = model
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: ui.of("delta"))
    await until(lambda: any(m.get("text") for m in ui.of("delta")))
    late = await Ui.open(sup)
    b = next(b for b in late.of("state")[0]["blocks"]["main"] if b["kind"] == "text")
    assert (b["md"], b["reasoning"]) == ("first half, ", "hmm, ")
    go_on.set()
    await until(lambda: s.status == "idle")
    assert [m.get("text") for m in late.of("delta") if "text" in m] == ["second half"]
    assert late.of("block")[-1]["block"]["md"] == "first half, second half"


@pytest.mark.parametrize(
    "options, whose, said, answer",
    [
        ([], ("main", []), "Ada Lovelace", "Ada Lovelace"),
        (["2", "4"], ("main", []), "2", "2"),
        (["2", "4"], ("main", []), "1", None),  # the second number, or none of them?
        (["red", "blue"], (None, ["kid", "main"]), "2", "blue"),
    ],
)
async def test_an_answer_from_a_shell(start, options, whose, said, answer):
    """`lane @main …` answers what the message box would, also a question that may be from several agents."""
    sup = await start()
    s = sup.new()
    asked = asyncio.create_task(sup.ask("main", "Which one?", options))
    await until(lambda: sup.asks)
    next(iter(sup.asks.values())).update(session=whose[0], maybe=whose[1])
    if answer is None:
        with pytest.raises(SystemExit):
            await cli.write(str(sup.socket), f"@main {said}")
        assert not asked.done()
        asked.cancel()
    else:
        assert f"answered main with {answer!r}" in await cli.write(str(sup.socket), f"@main {said}")
        assert await asked == answer
    assert not texts(s, "user")


async def test_what_is_piped_into_lane_at_name_goes_along(start):
    sup = await start()
    s = sup.new()
    await cli.write(str(sup.socket), "@main review this", "a diff")
    await until(lambda: texts(s, "user"))
    assert texts(s, "user")[0] == "review this\n\n<input>\na diff\n</input>"


async def test_lane_at_all_says_that_they_have_finished(start, capsys):
    sup = await start()
    s = sup.new()
    child = sup.new(name="checker", parent=s.name, task="look", tags=["review"])
    await until(lambda: child.status == "done")
    for word in ("all", "#review"):
        with pytest.raises(SystemExit):
            await cli.write(str(sup.socket), f"@{word} go on")
        assert "have finished; a name brings one back" in capsys.readouterr().err
