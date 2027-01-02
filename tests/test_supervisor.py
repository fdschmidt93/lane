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
import threading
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
    async def open(cls, sup, answers=True, **hello):
        self = cls()
        self.r, self.w = await asyncio.open_unix_connection(str(sup.socket), limit=2**26)
        self.got, self.auto, self.n = [], None, 0
        self.send("hello", answers=answers, **hello)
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
    made, root, save, others = [], tmp_path / "project", sv.Supervisor._save, []
    root.mkdir()

    def saved(sup, s):  # two at once would write the same rows
        threading.current_thread() is threading.main_thread() or others.append(s.name)
        save(sup, s)

    monkeypatch.setattr(sv.Supervisor, "_save", saved)

    async def go(scripts=None, at=root, **settings):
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
        sup = sv.Supervisor(at, given, ask_model=model, socket=tmp_path / f"{len(made)}.sock")
        await sup.start()
        made.append(sup)
        return sup

    yield go
    for sup in made:
        if not sup.over.is_set():
            await sup.close()
    assert not others, "a thread beside the loop has written to these conversations"


def texts(s, kind="text"):
    return [b.get("md") or b.get("text") for b in s.blocks.values() if b["kind"] == kind]


async def test_a_turn_reaches_the_client_and_the_log(start):
    sup = await start({"main": [{"python": "6*7"}, "it is 42"]})
    ui, s = await Ui.open(sup), sup.new()
    for x in "xyz":  # its process does not run yet
        ui.send("event", session="main", event="ui.error", fields={"text": f"plugin {x} failed", "about": x})
    ui.send("event", session="main", event="ui.mended", fields={"about": "y"})
    ui.send("user", text="go")
    await until(lambda: "it is 42" in texts(s))
    await until(lambda: s.status == "idle")
    assert [m["text"] for m in ui.of("delta")] == ["it is 42"]
    log = [json.loads(x) for x in open(s.dir / "messages.jsonl")]
    # what the plugins say may come with the first step or the next one
    assert [m["role"] for m in log if m["role"] != "user"] == ["system", "assistant", "tool", "assistant"]
    heard = "".join(m["content"] for m in log if m["role"] == "user")
    assert re.findall("plugin . failed", heard) == ["plugin x failed", "plugin z failed"]
    late = await Ui.open(sup)
    assert "it is 42" in [b.get("md") for b in late.of("state")[0]["blocks"]["main"]]
    assert os.stat(sup.socket).st_mode & 0o077 == 0
    assert sup.mcp is None  # who has no servers does not wait for that


async def test_agents_run_report_and_wake_the_parent(start):
    """Each report is there once: also one that a cell has waited for, and after all have been stopped."""
    scripts = {
        "main": [
            {"python": "a = [agent(f'part {i}', name=f'p{i}') for i in range(3)]\na"},
            "started",
            *["noted"] * 3,
        ],
        "p0": ["zero"],
        "p1": ["one"],
        "p2": ["two"],
        "p3": ["three"],
    }
    sup = await start(scripts, maxAgents=2)
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: all(w in said(sup, "main") for w in ("zero", "one", "two")) and s.status == "idle", 25
    )
    assert {x.name: (x.status, x.report) for x in sup.sessions.values() if x.parent} == {
        "p0": ("done", "zero"),
        "p1": ("done", "one"),
        "p2": ("done", "two"),
    }
    assert len({x.proc.pid for x in sup.sessions.values()}) == 4
    scripts["main"] = [
        {"python": "a.append(agent('part 3', name='p3')); print(a[3].wait(15))\n[x.stop() for x in a]"},
        "all stopped",
        "woken for nothing",
    ]
    ui.send("user", text="one more")
    await until(lambda: "all stopped" in texts(s))
    await asyncio.sleep(0.5)
    assert "woken for nothing" not in texts(s)
    assert [said(sup, "main").count(w) for w in ("[agent p0 done]", "three")] == [1, 1]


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
    mid = agent('join', name=f'{x}-mid', agents=[agent('look', name=f'{x}-low', fork=me)])
    agent('join', name=x, agents=[mid])
print([a.name for a in me.agents])
"""
    sup = await start(
        {
            "main": [{"python": tree}, "started", "both", "both"],
            **{x: ["waiting", f"all of {x}"] for x in "ab"},
            **{f"{x}-mid": ["waiting", f"{x} joined"] for x in "ab"},
            **{f"{x}-low": [{"python": SLOW}, {"python": "secret + 1"}, f"{x} seen"] for x in "ab"},
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            len(sup.sessions) == 7
            and s.status == "idle"
            and all(x.status == "idle" for n, x in sup.sessions.items() if x.parent and "low" not in n)
        ),
        40,
    )
    (sup.root / "go").write_text("")
    await until(
        lambda: "all of a" in said(sup, "main") and "all of b" in said(sup, "main") and s.status == "idle", 40
    )
    parents = {x.name: x.parent for x in sup.sessions.values() if x.parent}
    assert parents == {
        "a": "main",
        "a-mid": "a",
        "a-low": "a-mid",
        "b": "main",
        "b-mid": "b",
        "b-low": "b-mid",
    }
    main, lead, mid = (said(sup, n) for n in ("main", "a", "a-mid"))
    assert "['a', 'b']" in main and "joined" not in main and "seen" not in main
    assert "a joined" in lead and "a seen" not in lead and "b joined" not in lead
    assert "a seen" in mid and '"42"' in said(sup, "a-low")  # a fork has the values of who has made it
    assert all(x.status == "done" for x in sup.sessions.values() if x.parent)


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
    moved = asyncio.Event()

    async def lead(body):
        if "old news" in str(body["messages"][-1]["content"]):
            await moved.wait()
        return "heard"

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
            "lead": [lead] * 4,
        }
    )
    s, _ = sup.new(), sup.new("other")
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle", 40)
    ui.send("user", text="more")
    await until(lambda: "two" in texts(s), 40)
    moved.set()
    await until(lambda: "old news" in said(sup, "lead"), 40)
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


async def test_who_asks_gets_an_answer_or_an_error(start):
    """The one that started it answers with tell(), even while it waits for that worker in a cell. One that is stopped answers with an error."""
    ask = "q = me.agents['b'].ask('two?')\nme.agents['b'].stop()\ntry: q.wait(20)\nexcept RuntimeError as e: print('NO', e)"
    sup = await start(
        {
            "main": [
                {"python": "b = agent('t', name='b')\nprint('GOT', agent('t', name='w').wait(20))"},
                {"python": "me.agents['w'].tell('sqlite')"},
                "answered",
                {"python": ask},
                "end",
            ],
            "w": [{"python": "print('DB', me.parent.ask('sqlite or postgres?').wait(20))"}, "it uses sqlite"],
            "b": [{"python": SLOW}],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s), 40)
    assert "DB sqlite" in said(sup, "w") and "[message from main]" not in said(sup, "w")
    assert "it uses sqlite" in said(sup, "main") and "NO agent b was stopped" in said(sup, "main")
    assert not any(x.questions for x in sup.sessions.values())


async def test_what_you_hold_back_waits_for_you(start):
    """Neither a message of another agent nor the end of its process or of lane makes it go on after /pause. It has read all when you write."""
    begin = {"python": f"import time\nj = bg(time.sleep, 60)\n{SLOW}"}
    sup = await start(
        {
            "main": [{"python": "a = agent('t', name='a')"}, "started", {"python": "a.tell('ONE')"}, "told"],
            "a": [begin],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in sup.sessions and sup.sessions["a"].jobs and "started" in texts(s), 30)
    a = sup.sessions["a"]
    ui.send("stop", session="a", hold=True)
    await until(lambda: a.status == "paused", 20)
    ui.send("user", text="tell it")
    await until(lambda: "told" in texts(s), 20)
    old = a.proc
    old.kill()  # the job dies with it, which would wake the agent
    await until(lambda: a.proc is not old and a.alive and not a.jobs)
    await asyncio.sleep(0.7)
    assert a.status == "paused" and not any(texts(a))
    await sup.close()

    sup = await start({"main": [{"python": "me.agents['a'].tell('TWO')"}, "told"], "a": ["it worked"]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    a = sup.sessions["a"]
    assert a.public()["status"] == "paused"
    ui.send("user", text="how is it?")
    await until(lambda: texts(s).count("told") == 2 and s.status == "idle")
    await asyncio.sleep(0.7)
    assert a.status == "paused" and not any(texts(a))
    ui.send("user", session="a", text="now")
    await until(lambda: "it worked" in said(sup, "main"))
    assert [said(sup, "a").count(f"[message from main]\\n{x}") for x in ("ONE", "TWO")] == [1, 1]


async def test_a_lead_hears_that_its_last_agent_was_stopped(start):
    """What it said while it waited stands before its report."""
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
    await until(lambda: "I wait for w\\n\\nw was stopped" in said(sup, "main"), 30)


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
    scripts["y"] = [{"python": "print('sum', secret + 1)"}, "ok"]
    sup = await start(scripts)
    sup.reopen()
    ui = await Ui.open(sup)
    ui.send("user", session="y", text="go on")
    await until(lambda: "ok" in texts(sup.sessions["y"]))
    assert "THE GOAL" in said(sup, "y") and "sum 42" in said(sup, "y")


async def test_what_one_agent_has_found_out_serves_others(start, tmp_path):
    """fork= an agent: the new one has its conversation, values, libraries, model and folder, and it stays as it was, also if it sleeps."""
    (tmp_path / "project/sub").mkdir()
    code = """
scout = agent('look', name='scout', cwd='sub', thinking='high')
scout.wait(20)
lead = agent('join', name='lead', agents=[agent('use it', name='x', fork=scout)])
"""
    use = {
        "python": "import own; print('sum', found + own.f()); open(me.folder / 'lib/own.py', 'a').write('# mine')"
    }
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
                {"python": "found = 41\nopen(me.folder / 'lib/own.py', 'w').write('def f(): return 1\\n')"},
                "it is in found",
            ],
            "lead": ["waiting", "joined"],
            "x": [use, "x is through"],
            "z": [use, "z is through"],
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "joined" in said(sup, "main") and s.status == "idle", 40)
    scout, x, read = sup.sessions["scout"], sup.sessions["x"], said(sup, "x")
    assert "it is in found" in read and "a copy of 'scout'" in read and "sum 42" in read
    assert (x.parent, x.root, x.thinking) == ("lead", tmp_path / "project/sub", "high")
    assert "x is through" in said(sup, "lead")
    assert "mine" in (x.dir / "lib/own.py").read_text()
    assert scout.status == "done" and "use it" not in said(sup, "scout")
    assert not list(scout.dir.glob("fork/*")) and "mine" not in (scout.dir / "lib/own.py").read_text()
    await sup.end(scout, "asleep")
    ui.send("user", text="again")
    await until(lambda: "z is through" in said(sup, "main"), 30)
    read = said(sup, "z")
    assert "it is in found" in read and "Nothing above has been run in it" in read and "sum 42" not in read
    assert not scout.alive and scout.dir.is_dir()


async def test_you_are_an_agent_like_the_others(start):
    """What `me` has, each agent has, seen from where one is."""
    code = """
low = agent('look', name='low')
lead = agent('lead it', name='lead', tags=['x'], agents=[low])
lead.wait(20)
print(type(lead).__mro__[0] in type(me).__mro__, me.agents['main'] is me, lead.parent is me, low.parent.name, [a.name for a in lead.agents], [a.name for a in me.agents])
print(lead.messages[-1]['content'], '|', len(low.history), low.cells, low.folder.name.endswith('-low'), low.model == me.model, low.context >= 0, low.jobs, low.cost is not None)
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
    What you give another parent before goes on, and what was through stays so and still answers."""
    tree = "c, d, e = [agent('t', name=n) for n in 'cde']\ne.wait(20)\na = agent('t', name='a', agents=[agent('t', name='b', agents=[c, d, e])])\nz = agent('t', name='z')"
    tries = """
for x in (me.parent, me.agents['z'], me.agents['main'], me):
    try: x.stop(); print('stopped')
    except RuntimeError as e: print('NO')
"""
    stop = "c.parent = me\na.stop()\nprint(c.status, d.status, [x.name for x in me.agents])\nopen('go', 'w').close()\nprint(c.wait(20), e.status, e.ask('why?').wait(20))"
    sup = await start(
        {
            "main": [{"python": tree}, "started", {"python": stop}, "ok"],
            "a": ["waiting"],
            "b": [{"python": tries}, {"python": SLOW}],
            "c": [{"python": SLOW}, "c is through"],
            "d": [{"python": SLOW}],
            "e": ["e is through", "because"],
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
            len(sup.sessions) == 7
            and all(of(n).busy for n in "bcdz")
            and "started" in texts(s)
            and s.status == "idle"
        ),
        30,
    )
    await until(lambda: any((b.get("output") or "").count("NO") == 4 for b in of("b").blocks.values()), 20)
    ui.send("user", text="stop a")
    await until(lambda: "ok" in texts(s), 30)
    assert [of(n).status for n in "abd"] == ["stopped"] * 3 and of("e").report == "e is through"
    told = said(sup, "main")
    assert "working stopped ['a', 'z', 'c']" in told and "c is through done because" in told
    assert "[agent a" not in told  # what it said while it waited is no report


async def test_an_agent_with_a_repeating_timer_is_at_work(start):
    """Else one that looks after something every ten minutes would be through after its first turn. As such a timer does not end by itself, the
    agent hears once that its report waits for it."""
    timer = "t = loop.timer(0.1, lambda: me.folder.joinpath('end').exists() and (t.stop(), wake('look')), repeat=True)"
    sup = await start(
        {
            "main": [{"python": "agent('t', name='w')"}, "started", "read"],
            "w": [{"python": timer}, "I am watching", "I need it", "it has ended"],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "I need it" in said(sup, "w"), 30)
    await asyncio.sleep(0.5)
    w = sup.sessions["w"]
    assert said(sup, "w").count("main gets your report once") == 1 and not w.reported and not w.busy
    (w.dir / "end").touch()
    await until(lambda: "I am watching\\n\\nI need it\\n\\nit has ended" in said(sup, "main"), 30)


async def test_what_was_stopped_stays_so_when_lane_comes_back(start):
    """Only the user brings it back; an agent that was at work when lane ended gets messages again, and one that was closed is gone."""
    say = "for n in 'ab':\n    try: me.agents[n].tell('go on'); print('sent', n)\n    except RuntimeError as e: print('NO', n)"
    sup = await start(
        {
            "main": [
                {"python": "a, b, c = [agent('t', name=n) for n in 'abc']"},
                "started",
                {"python": "a.stop()"},
                "ok",
            ],
            **{n: [{"python": SLOW}] for n in "abc"},
        }
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: all(n in sup.sessions and sup.sessions[n].busy for n in "abc") and s.status == "idle", 30
    )
    ui.send("user", text="stop a")
    await until(lambda: "ok" in texts(s))
    await ui.ask("end", session="c")
    await sup.close()
    sup = await start({"main": [{"python": say}, "end", "end"], "b": ["b is back"] * 2, "a": ["a is back"]})
    s = sup.new("main", resume=True)
    assert set(sup.sessions) == {"main", "a", "b"}
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "NO a" in said(sup, "main") and "sent b" in said(sup, "main"), 30)
    assert "[agent a stopped]" not in said(sup, "main")  # it has done that itself
    ui.send("user", session="a", text="come back")
    await until(lambda: "a is back" in said(sup, "a"), 30)


async def test_message_to_a_sleeping_agent_brings_it_back(start):
    """Also one that comes while it falls asleep."""
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(15)"}, "ok"],
            "kid": ["first", "second", "third"],
        },
        idleAgentSeconds=0.1,
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    kid = sup.sessions["kid"]
    await until(lambda: kid.closing == "asleep" and kid.proc.returncode is not None)
    sup.settings["idleAgentSeconds"] = 1000
    ui.send("python", text="a.tell('again')")
    await until(lambda: kid.report == "second" and kid.status == "done")
    asleep = asyncio.create_task(sup.end(kid, "asleep"))
    await asyncio.sleep(0)
    sup.deliver(kid, "main", "one more")  # its process has not ended yet
    await until(lambda: kid.report == "third")
    await asleep
    assert said(sup, "kid").count("one more") == 1


@pytest.mark.faults("look_at_mcp")
async def test_killed_and_frozen_sessions_come_back(start):
    sup = await start(freezeSeconds=1)
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    ui.send("python", text="def f(): return 'kept'")
    await until(lambda: [b for b in s.blocks.values() if b["kind"] == "tool" and b["state"] == "done"])
    first = s.proc
    # a child of it goes on and has its pipes
    fork = "if os.fork() == 0: os.setsid(); time.sleep(12); os._exit(0)"
    ui.send("python", text=f"import os, time\n{fork}\nos.kill(os.getpid(), 9)")
    await until(lambda: s.proc is not first and s.status == "idle", 10)
    ui.send("python", text="for c in me.cells[:1]: c.run()\nf()")
    await until(lambda: [b for b in s.blocks.values() if b.get("output") == "'kept'"])
    assert any("variables, functions and timers from before are gone" in t for t in texts(s, "notice"))

    def broken():
        raise ValueError("trust.json: Expecting value")

    sup.look_at_mcp = broken  # a damaged file does not stop who looks after them
    second = s.proc
    os.kill(second.pid, signal.SIGSTOP)  # as frozen as a long C call
    await until(lambda: s.proc is not second and s.status == "idle", 20)
    assert any("did not answer" in t for t in texts(s, "notice"))


async def test_without_the_network_uv_cannot_begin(start, tmp_path, monkeypatch):
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho 'cause: dns error'\nexit 2\n"), uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    s = (await start(python=None)).new()
    await until(lambda: s.status == "failed")
    assert len(s.starts) == 1  # it does not try for ever
    assert all(
        x in texts(s, "notice")[0] for x in ("needs the network", "/restart", "/settings", "dns error")
    )


async def test_a_stop_is_never_lost(start, monkeypatch):
    """However early it comes: before the interface has heard that the agent works, or before the call has begun. An agent at rest is not touched."""
    scripts = {"main": ["hello", *[lambda b: asyncio.sleep(60)] * 2]}
    sup = await start(scripts)
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="hi")
    await until(lambda: "hello" in texts(s) and s.rests)
    ui.send("stop", maybe=True)
    await asyncio.sleep(0.3)
    assert s.status == "idle" and not s.stopped
    ui.send("user", text="go"), ui.send("stop", maybe=True)
    await until(lambda: s.status == "stopped" and s.rests)
    spawn = sup.spawn_task

    def cancelled_at_once(coro):
        task = spawn(coro)
        if coro.__name__ == "answer" and not s.calls:
            task.cancel()
        return task

    monkeypatch.setattr(sup, "spawn_task", cancelled_at_once)
    ui.send("user", text="two")
    await until(lambda: "two" in said(sup, "main") and s.status == "stopped" and s.rests, 5)
    monkeypatch.setattr(sup, "spawn_task", spawn)
    scripts["main"] = ["third"]
    ui.send("user", text="three")
    await until(lambda: "third" in texts(s) and s.status == "idle", 5)


async def test_keys_do_not_reach_a_session(start, monkeypatch, tmp_path):
    """Neither those of the environment nor those of the settings, and no interface gets them either."""
    from lane.providers import store_key

    for name in ("OPENAI_API_KEY", "ZAI_API_KEY", "MY_OWN", "IN_A_HEADER", "PASSED_ON"):
        monkeypatch.setenv(name, "sk-secret-" + name)
    home = tmp_path / "home"
    home.mkdir()
    provider = {"baseUrl": "http://localhost:1", "api": "openai-completions"}
    own = {**provider, "apiKey": "${MY_OWN}", "models": [{"id": "m", "headers": {"X": "$IN_A_HEADER"}}]}
    two = {**provider, "apiKey": "$PASSED_ON", "models": [{"id": "n"}]}
    (home / "models.json").write_text(json.dumps({"providers": {"own": own, "two": two}}))
    store_key(home, "deepseek", "sk-secret-stored")
    monkeypatch.setattr(sv.Supervisor, "load_models", LOAD)
    sup = await start(passEnv=["PASSED_ON"], apiKey="sk-secret-main")
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    look = "import os\nfrom lane.live import state\nsorted(k for k, v in os.environ.items() if 'sk-secret' in v), 'sk-secret' in str(state.config)"
    ui.send("python", text=look)
    await until(lambda: [b for b in s.blocks.values() if b.get("state") == "done"])
    assert [b for b in s.blocks.values() if b.get("state") == "done"][0]["output"] == "(['PASSED_ON'], False)"
    models = (await ui.ask("models"))["models"]
    there = {"openai", "zai", "zai-api", "own", "two", "deepseek"}
    assert {m["provider"] for m in models if m["available"]} == there
    ui.send("trust", yes=True)
    await until(lambda: ui.of("settings"))
    assert "sk-secret-" not in json.dumps(ui.got)


async def test_only_you_answer_a_question(start):
    script = {"python": "from lane.api import ask; print('GOT', ask('Release?', ['yes', 'no']))"}
    sup = await start({"main": [script, "done"], "dumb": [script, "done"]})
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
    await until(
        lambda: s.status == "idle" and any("GOT yes" in str(b.get("output")) for b in s.blocks.values())
    )
    await ui.ask("new", name="dumb", own=True, answers=False)  # a program that takes none, and never will
    ui.send("user", session="dumb", text="go")
    dumb = sup.sessions["dumb"]
    await until(lambda: "GOT None" in str([b.get("output") for b in dumb.blocks.values()]))


async def test_close_leaves_nothing_running(start, monkeypatch):
    """Whatever stands in the list of jobs, a process that is not of lane lives on. Nobody is gone before the MCP servers are."""
    ended = []

    class Mcp(NoMcp):
        async def close(self):
            await asyncio.sleep(0.2)
            ended.append(1)

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", types.SimpleNamespace(McpHost=Mcp))
    sup = await start()
    await sup.mcp_host()
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    alone = f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(8765)'"
    ui.send("bash", text=f"{alone} & echo $!; sleep 8764 & echo $!")
    await until(lambda: [b for b in s.blocks.values() if b.get("state") == "done"])
    own, job = [b for b in s.blocks.values() if b.get("state") == "done"][0]["output"].split()
    foreign = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        await until(lambda: os.getsid(int(own)) == int(own))
        with open(s.dir / "jobs.jsonl", "a") as f:
            f.write(f'x\n[]\n{{"pid": 1}}\n{{"pid": {foreign.pid}}}\n')
        ui.send("quit")
        await asyncio.wait_for(sup.over.wait(), 10)
        assert ended and not sup.socket.exists() and not runs(s.proc.pid)
        await until(lambda: not runs(job))
        assert foreign.poll() is None and runs(own)  # detached on purpose, so lane leaves it alone
    finally:
        foreign.kill(), foreign.wait(), os.kill(int(own), signal.SIGKILL)


@pytest.mark.parametrize("when", ["at once", "its process is there"])
async def test_closing_while_a_session_starts(start, when):
    sup = await start()
    s = sup.new()
    await until(lambda: s.proc or when == "at once")
    t = time.time()
    await sup.close()
    assert time.time() - t < 3.5 and (s.proc is None or not runs(s.proc.pid))  # after 4 s it is killed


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


async def test_a_worktree_without_a_lock_file_has_the_packages_of_the_project_and_its_own_code(
    start, tmp_path
):
    """uv chose all versions anew there, and failed at a package that only the project's .venv had."""
    sup = await start(python=None)
    root, tree = sup.root, tmp_path / "tree"
    site = root / ".venv/lib/python3.12/site-packages"
    for name, code in ("one", "packages/one/src"), ("two", "packages/two"):
        (root / code).mkdir(parents=True)
        (root / code / f"{name}.py").write_text("x = 'project'\n")
        (site / f"{name}-1.dist-info").mkdir(parents=True)
        url = (root / "packages" / name).as_uri()
        (site / f"{name}-1.dist-info/direct_url.json").write_text(
            json.dumps({"url": url, "dir_info": {"editable": True}})
        )
    (root / "pyproject.toml").write_text("[project]\nname = 'p'\nversion = '1'\n")
    (root / ".gitignore").write_text(".venv\n.lane\n")
    git = "git -c user.name=x -c user.email=x@localhost"
    subprocess.run(
        f"git init -q . && git add -A && {git} commit -qm a && git worktree add -q {tree}",
        shell=True,
        check=True,
        cwd=root,
    )
    for f in tree.glob("packages/**/*.py"):
        f.write_text("x = 'worktree'\n")
    s = sup.new(root=tree)
    cmd, _, env, *_ = sup._command(s)
    assert "--no-sync" in cmd and str(root) in cmd
    show = [sys.executable, "-c", "import one, two; print(one.x, two.x)"]
    assert subprocess.run(show, env=env, capture_output=True, text=True).stdout == "worktree worktree\n"
    (tree / "uv.lock").touch()
    cmd, _, env, *_ = sup._command(s)
    assert "--frozen" in cmd and str(tree) in cmd and "PYTHONPATH" not in env


async def test_a_venv_without_uv_is_told(start, tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    root = tmp_path / "project"
    assert "uv" not in sv.python_for(root, {})[1]
    (root / ".venv").mkdir()
    assert "uv" in sv.python_for(root, {})[1] and any(".venv" in n for n in (await start(python=None)).notes)


async def test_what_you_say_is_not_lost_when_the_session_dies(start):
    """What waited in it, and what it did not read any more: each stands there once, in its order."""
    sup = await start({"main": [{"python": "import time; time.sleep(60)", "wait": 60}, "ok", "ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
    for text in "a", "b":
        ui.send("user", text=text)
    await until(lambda: [b["text"] for b in s.unread] == ["a", "b"])
    os.kill(s.proc.pid, signal.SIGSTOP)
    ui.send("user", text="c")
    await until(lambda: [p.text for p in s.pending] == ["a", "b", "c"])
    s.proc.kill()
    await until(lambda: "ok" in texts(s) and s.status == "idle" and not s.pending)
    assert texts(s, "user") == ["go", "a", "b", "c"] and not s.unread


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


async def test_a_lane_that_stood_still_does_not_restart_its_agents(start, monkeypatch):
    """Neither when the computer was suspended, whose clock went on, nor when lane itself got no time."""
    sup = await start(freezeSeconds=1)
    s = sup.new()
    await until(lambda: s.status == "idle" and s.pong)
    pongs = []
    monkeypatch.setattr(sup, "on_pong", lambda s, m: pongs.append(1) or sv.Supervisor.on_pong(sup, s, m))
    old, real = s.proc, time.time
    monkeypatch.setattr(sv, "time", types.SimpleNamespace(**{**vars(time), "time": lambda: real() + 3600}))
    await until(lambda: len(pongs) > 1)
    time.sleep(1.5)
    pongs.clear()
    await until(lambda: len(pongs) > 2)
    assert s.proc is old and s.status == "idle"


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
    sup = await start({"main": ["ok", "ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle")
    for bad in (
        b"null",
        b"[]",
        b"not json",
        b'{"op": 5}',
        b"\xff",
        b"[" * 99999,
        *(
            json.dumps(x).encode()
            for x in (
                {"op": "nonsense"},
                {"op": "user", "text": "x", "session": "ghost"},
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
    await until(lambda: "ok" in texts(s) and s.status == "idle")
    assert list(sup.sessions) == ["main"]
    await sup.end(s)
    for op in ("user", "python", "bash"):  # nobody is there any more who could do it
        assert "main" in (await ui.ask(op, text="x"))["error"]


async def test_logs_whose_last_line_was_cut_off(start):
    """The computer went down while they were written. All goes on, and what is said next is not lost behind the rest."""
    sup = await start({"main": [{"python": "agent('look', name='kid').wait(20)"}, "hi"], "kid": ["found it"]})
    s, ui = sup.new(), await Ui.open(sup)
    for f in "blocks.jsonl", "agents.jsonl", "jobs.jsonl":
        (s.dir / f).write_text('{"id": "main-1')
    ui.send("user", text="go")
    await until(lambda: s.status == "idle" and "hi" in texts(s))
    ui.send("python", text="bg(bash, 'sleep 60')")
    await until(lambda: (s.dir / "jobs.jsonl").read_text().count("\n") == 2)
    assert json.loads((s.dir / "jobs.jsonl").read_text().splitlines()[1])["pid"]
    await sup.close()
    with open(s.dir / "messages.jsonl", "ab") as f:
        f.write('{"role": "user", "content": "gr\u00fc'.encode()[:-1])
    with open(s.dir / "blocks.jsonl", "ab") as f:
        f.write(b'[1]\n{"kind": "text"}\n{"id": "x", "kind": "notice", "text": "\xff"}\n')
    for text in ("first wish", "second wish"):
        sup = await start({"main": [lambda b, text=text: f"{text}: {'first wish' in str(b['messages'])}"]})
        s = sup.new(resume=True)
        ui = await Ui.open(sup)
        ui.send("user", text=text)
        await until(lambda: f"{text}: True" in texts(s) and s.status == "idle")
        assert sup.sessions["kid"].report == "found it"
        await sup.close()
    assert texts(s, "user") == ["go", "first wish", "second wish"]
    assert [x for x in texts(s) if x] == ["hi", "first wish: True", "second wish: True"]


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


async def test_a_conversation_that_is_open_is_not_opened_again(start):
    """Neither in this lane nor in another program, and its folder is not moved away."""
    sup = await start({"main": ["hello"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "hello" in texts(s) and s.status == "idle")
    await sup.close()
    sup = await start()
    s, ui = sup.sessions[sup.reopen()], await Ui.open(sup)
    await until(lambda: s.status == "idle")
    there = s.dir.stat().st_ino
    given = {"ask_model": sup.fake_model, "socket": sup.root / "o.sock", "private": True}
    other = sv.Supervisor(sup.root, sup.given, **given)
    await other.start()
    try:
        with pytest.raises(RuntimeError, match="open in another program"):
            other.new("main", resume=True)
    finally:
        await other.close()
    assert "in `lane`" in (await ui.ask("new", name="main", resume=True, own=True))["error"]
    run = (await ui.ask("new", name="run", own=True))["name"]
    assert "in another program" in (await ui.ask("new", name=run, resume=True, own=True))["error"]
    assert list(sup.sessions) == [s.name, run] and s.dir.stat().st_ino == there


# -- nothing gets lost -----------------------------------------------------------------------------------------


def runs(pid):
    """Is this process there?"""
    with contextlib.suppress(OSError):
        os.kill(int(pid), 0)
        return True
    return False


async def test_a_question_to_an_agent_that_cannot_start_is_answered(start):
    asks = [{"python": "a.ask('why?')"}] * 2

    def main(body):
        return asks.pop() if asks and "ask it" in str(body["messages"]) else "x"

    sup = await start(
        {
            "main": [
                {"python": "import os\nos.mkdir('sub')\na = agent('t', name='a', cwd='sub')"},
                *[main] * 9,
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
    # equal ends are told in one message
    await until(lambda: said(sup, "main").count("ended with exit 1") == 2, 20)
    assert "RuntimeError: agent a failed: cannot start" in said(sup, "main")


async def test_what_nobody_has_read_outlives_lane(start):
    """What one agent wrote to another, and the task of one that had no place yet, with what you added. Each is read once."""
    tell = {"python": "b = agent('the task', name='b')\na.tell('use PORT-8001')"}
    sup = await start(
        {"main": [{"python": "a = agent('t', name='a')"}, "started", tell, "told"], "a": [{"python": SLOW}]},
        maxAgents=1,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].busy and s.status == "idle", 30)
    ui.send("user", text="tell it")
    await until(lambda: "told" in texts(s) and s.status == "idle")
    ui.send("user", text="also mind the tests", session="b")
    await until(lambda: len(sup.sessions["b"].unread) == 2)
    await sup.close()
    for n in range(2):  # also over a lane in which nobody wrote to them
        sup = await start({"a": ["going on"], "b": ["going on"]})
        s, ui = sup.new(resume=True), await Ui.open(sup)
        await until(lambda s=s: s.status == "idle")
        assert not sup.sessions["a"].alive  # looking at it starts nothing
        assert [x["text"] for x in sup.sessions["b"].unread] == ["the task", "also mind the tests"]
        if not n:
            await sup.close()
    for name in "ab":
        ui.send("user", text="go on", session=name)
        await until(lambda name=name: "going on" in texts(sup.sessions[name]))
    assert said(sup, "a").count("[message from main]\\nuse PORT-8001") == 1
    assert texts(sup.sessions["b"], "user") == ["the task", "also mind the tests", "go on"]


LONG = "import ctypes\nctypes.PyDLL(None).sleep({})\nprint('it is', model)"  # it holds the lock, as json.loads of some GB


async def test_a_long_call_into_c_costs_no_variables(start, monkeypatch):
    """You see that it does not answer, and can end it."""
    monkeypatch.setattr(sv, "FROZEN", 0.6)
    steps = [{"python": "model = 'TRAINED'"}, {"python": LONG.format(2)}, "through"]
    sup = await start({"main": [*steps, {"python": LONG.format(60)}, "never"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "through" in texts(s) and s.status == "idle", 20)
    assert "it is TRAINED" in said(sup, "main") and len(s.starts) == 1
    seen = [m["session"]["status"] for m in ui.of("session")]
    assert "frozen" in seen and "working" in seen[seen.index("frozen") :]
    ui.send("user", text="again")
    await ui.ask("new", name="other")
    await until(lambda: s.public()["status"] == "frozen", 20)
    ui.send("python", session="other", text="print('it is', me.agents['main'].status)")
    other = sup.sessions["other"]
    await until(lambda: "it is frozen" in str([b.get("output") for b in other.blocks.values()]), 10)
    ui.send("stop", session="main")
    await until(lambda: len(s.starts) == 2 and s.alive and s.status in ("idle", "paused", "stopped"), 10)
    assert "never" not in texts(s)


async def test_a_long_turn_outlives_many_crashes(start):
    """Each time a call has finished before; hours apart, so not many within a minute."""
    crash = {"python": "import os; os._exit(139)"}
    work = [x for i in range(4) for x in ({"python": f"open('part{i}', 'w').close()"}, crash)]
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


async def test_who_started_an_agent_reads_that_you_have_stopped_it(start):
    """When you or something else makes it go on: it does not begin at once, as you are there yourself."""
    sup = await start(
        {
            "main": [{"python": "agent('go', name='w')"}, "main waits", "main read it"],
            "w": [{"python": SLOW}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "w" in sup.sessions and sup.sessions["w"].busy and s.status == "idle", 30)
    ui.send("stop", session="w")
    await until(lambda: sup.sessions["w"].status == "paused")
    await asyncio.sleep(0.5)
    assert "main read it" not in texts(s)
    ui.send("user", text="and?")
    await until(lambda: "main read it" in texts(s))
    assert said(sup, "main").count("[the user stopped your agent w: ") == 1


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


async def test_what_you_write_from_a_shell(start, capsys):
    """`lane @main …` answers what the message box would, also a question that may be from several agents; else it is a message, with what is piped in."""
    sup = await start()
    s, at = sup.new(), str(sup.socket)
    for options, whose, said, answer in (
        ([], ("main", []), "Ada Lovelace", "Ada Lovelace"),
        (["2", "4"], ("main", []), "2", "2"),
        (["2", "4"], ("main", []), "1", None),  # the second number, or none of them?
        (["red", "blue"], (None, ["kid", "main"]), "2", "blue"),
    ):
        asked = asyncio.create_task(sup.ask("main", "Which one?", options))
        await until(lambda: sup.asks)
        next(iter(sup.asks.values())).update(session=whose[0], maybe=whose[1])
        if answer is None:
            with pytest.raises(SystemExit):
                await cli.write(at, f"@main {said}")
            assert not asked.done()
            asked.cancel()
            await until(lambda: not sup.asks)
        else:
            assert f"answered main with {answer!r}" in await cli.write(at, f"@main {said}")
            assert await asked == answer
    assert not texts(s, "user")
    await cli.write(at, "@main review this", "a diff")
    await until(lambda: texts(s, "user"))
    assert texts(s, "user")[0] == "review this\n\n<input>\na diff\n</input>"
    child = sup.new(name="checker", parent=s.name, task="look", tags=["review"])
    await until(lambda: child.status == "done")
    for word in ("all", "#review"):
        with pytest.raises(SystemExit):
            await cli.write(at, f"@{word} go on")
        assert "have finished; a name brings one back" in capsys.readouterr().err
