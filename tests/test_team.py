"""Agents started in one turn report together, and none of their reports gets lost."""

import asyncio
import dataclasses
import json
import re
import subprocess
import time
import types
import typing

import pytest
from test_review_supervisor import cell, log, texts
from test_supervisor import Ui, start, until  # noqa: F401


async def begin(start, scripts, text="go", **settings):  # noqa: F811
    """A conversation that has its first message."""
    sup = await start(scripts, **settings)
    s, ui = sup.new(), await Ui.open(sup)
    if text:
        ui.send("user", text=text)
    return sup, s, ui


def slow(seconds, text):
    return lambda body: asyncio.sleep(seconds, text)


never = slow(60, "never")


def after(event, text):
    """An answer that comes when the test says so: seconds are longer on a machine at work."""

    async def step():
        await event.wait()
        if isinstance(text, Exception):
            raise text
        return text

    return lambda body: step()


def fails(why):
    def step(body):
        raise RuntimeError(why)

    return step


def news(body):
    return body["messages"][-1]["content"]


async def test_a_team_reports_together(start):  # noqa: F811
    """What you write meanwhile brings what there is. The rest comes in one message, also if two end in the same moment."""
    long, seen = "x" * 1900 + " the end", []
    a, b, c = asyncio.Event(), asyncio.Event(), asyncio.Event()
    code = """import time
team = [agent('go', name=n) for n in 'abc']
def slow(e):  # c ends while this looks at b
    if e['agent'] == 'b': team[2].done.wait(9)
    if e['agent'] == 'c': time.sleep(0.3)
loop.on('agent.done', print, where=slow)"""
    hear = lambda text: lambda body: seen.append(news(body)) or text
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": code}, "started", hear("so far"), hear("all"), "again"],
            "a": [after(a, "report of a")],
            "b": [after(b, long)],
            "c": [after(c, "report of c")],
        },
    )
    await until(lambda: "started" in texts(s) and s.status == "idle")
    a.set()
    await until(lambda: sup.sessions["a"].status == "done" and s.heard == s.told)
    await asyncio.sleep(0.2)
    ui.send("user", text="how is it going?")
    await until(lambda: "so far" in texts(s))
    b.set()
    await until(lambda: sup.sessions["b"].status == "done")
    c.set()
    await until(lambda: "all" in texts(s) and s.rests)
    await asyncio.sleep(0.4)
    assert "report of a" in seen[0] and "how is it going?" in seen[0]
    assert long in seen[1] and "report of c" in seen[1] and "report of a" not in seen[1]
    assert "again" not in texts(s)
    # you see that the line stands for two
    assert [x["count"] for x in s.blocks.values() if x["kind"] == "event"][-1] == 2


async def test_teams_of_different_turns_do_not_wait_for_each_other(start):  # noqa: F811
    """Also if the one that has started them has a new process."""
    late, a, b = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "agent('go', name='late')"},
                "one",
                {"python": "[agent('go', name=n) for n in 'ab']"},
                "two",
                "heard of both",
                "heard of late",
            ],
            "late": [after(late, "late report")],
            "a": [after(a, "report of a")],
            "b": [after(b, "report of b")],
        },
    )
    await until(lambda: "one" in texts(s) and s.status == "idle")
    ui.send("user", text="more")
    await until(lambda: "two" in texts(s) and s.status == "idle")
    a.set()
    await until(lambda: sup.sessions["a"].status == "done")
    old = s.proc
    ui.send("restart", session="main")
    await until(lambda: s.proc is not old and s.alive and s.status == "idle")
    await asyncio.sleep(0.2)
    assert "report of a" not in log(s)  # b still works
    b.set()
    await until(lambda: "heard of both" in texts(s))
    assert all(f"report of {x}" in log(s) for x in "ab")
    late.set()
    await until(lambda: "heard of late" in texts(s) and "late report" in log(s))


async def test_who_does_not_hold_a_team_up(start):  # noqa: F811
    """One that did not get a message because of a hook, and one that is paused. One that you stop starts nothing."""
    hook = "from lane.api import hook, Block\n@hook('input')\ndef no(t):\n    if 'bad' in t: raise Block('no')\n    return t"
    a = asyncio.Event()
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "[agent('go', name=n) for n in 'ab']"},
                "started",
                "read a",
                {"python": "[agent('go', name=n) for n in 'cd']"},
                "started more",
                "read c",
            ],
            "a": [{"python": hook}, after(a, "report of a")],
            "b": [never],
            "c": ["report of c"],
            "d": [never],
        },
    )
    await until(lambda: "started" in texts(s) and s.status == "idle")
    a.set()
    await until(lambda: sup.sessions["a"].status == "done")
    ui.send("user", session="a", text="bad words")
    await until(lambda: ui.of("dropped"))
    await asyncio.sleep(0.2)
    assert "read a" not in texts(s)
    ui.send("stop", session="b")
    await until(lambda: "read a" in texts(s))
    assert "report of a" in log(s)
    ui.send("user", text="go on")
    await until(lambda: "started more" in texts(s) and sup.sessions["c"].reported and sup.sessions["d"].busy)
    await ui.ask("agent.stop", session="d")
    await asyncio.sleep(0.5)
    assert "read c" not in texts(s)
    ui.send("user", text="and now?")
    await until(lambda: "read c" in texts(s))
    assert "report of c" in log(s) and "[agent d stopped]" in log(s)


async def test_a_crash_of_the_parent_loses_no_report(start):  # noqa: F811
    """Two of one agent, one that a cell had which still waited for another, one that comes meanwhile, and what you ran yourself."""
    waits, end = asyncio.Event(), asyncio.Event()
    code = "team = [agent('go', name=n) for n in 'abcd']\n[x.wait() for x in team[2:]]"
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": code, "wait": 0.3}, "waits", *["read"] * 6],
            "a": [after(waits, "first of a"), "second of a"],
            "b": [after(end, "report of b")],
            "c": [after(waits, "report of c")],
            "d": [never],
        },
    )
    await until(lambda: "waits" in texts(s))
    waits.set()
    await until(lambda: all(sup.sessions[n].status == "done" for n in "ac"))
    ui.send("user", session="a", text="more")
    await until(lambda: sup.sessions["a"].report == "second of a")
    ui.send("bash", text="echo MINE")
    await until(
        lambda: sum(p.op == "agent" for p in s.pending) == 3 and "→ MINE" in str([p.text for p in s.pending])
    )
    assert "first of a" not in log(s)
    s.proc.kill(), end.set()
    await until(lambda: sup.sessions["b"].status == "done" and s.status == "idle")
    ui.send("user", text="how far are you?")
    said = "first of a", "second of a", "report of b", "report of c", "→ MINE"
    await until(lambda: all(x in log(s) for x in said))
    assert [log(s).count(x) for x in said] == [1] * 5


# -- wait() and tell() ---------------------------------------------------------------------------------------------------


async def test_what_it_says_when_its_job_ends_replaces_no_report(start):  # noqa: F811
    """It had answered while a job of its own still ran, and its parent got only "the job has finished"."""
    job = {
        "python": "import pathlib, time\ndef slow():\n    while not pathlib.Path('go').exists(): time.sleep(0.02)\nj = bg(slow, name='find')"
    }
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "a, b = agent('t', name='a'), agent('t', name='b', returns=list[int])"},
                "started",
                "heard",
            ],
            "a": [job, "the whole report", "the job has finished", "what came later"],
            "b": [job, "[1, 2]", "the job has finished"],
        },
    )
    a, b = sup.sessions.get, lambda: sup.sessions["b"]
    await until(
        lambda: "started" in texts(s) and "the whole report" in texts(a("a")) and "[1, 2]" in texts(b())
    )
    await until(lambda: all(a(n).status == "idle" for n in "ab"))
    said = await cell(ui, s, "try: a.wait(0.3)\nexcept TimeoutError as e: r = str(e)\nr")
    assert "answered" in said and "find" in said  # why there is no report yet
    (sup.root / "go").write_text("")
    await until(lambda: all(a(n).status == "done" for n in "ab"))
    assert a("a").report == "the whole report\n\nthe job has finished" and json.loads(b().data) == [1, 2]
    assert await cell(ui, s, "a.tell('more'); a.wait(9)") == "'what came later'"  # a report of its own


async def test_tell_to_one_that_has_finished(start):  # noqa: F811
    """It was still "done" for a moment after tell(), so agents asked again, waited or looked into lane's code."""
    one, two = asyncio.Event(), asyncio.Event()
    script = [lambda b: news(b)[-7:], after(one, "one"), after(two, "two"), never]
    sup, s, ui = await begin(start, {"kid": script}, text=None)
    # a task of any size
    assert await cell(ui, s, "a = agent('x' * 300_000 + 'the end', name='kid'); a.wait(9)") == "'the end'"
    assert await cell(ui, s, "a.tell('more'); a.status, a.running") == "('working', True)"
    one.set()
    assert await cell(ui, s, "a.wait(9), a.status") == "('one', 'done')"
    await sup.end(sup.sessions["kid"], "asleep")
    assert await cell(ui, s, "a.tell('more'); a.running") == "True"
    two.set()
    assert await cell(ui, s, "a.wait(9)") == "'two'"
    stop = "a.tell('more'); a.stop()\ntry: a.wait(9)\nexcept TimeoutError: r = 'hangs'\nexcept RuntimeError: r = 'ended'\nr"
    assert await cell(ui, s, stop) == "'ended'"


async def test_a_message_that_comes_as_the_agent_ends_gets_its_own_answer(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "a = agent('x', name='kid')\na.wait(14)\na.tell('one')\nprint('GOT', a.wait(9))",
                    "wait": 30,
                },
                "end",
            ],
            "kid": ["zero", "first", "second"],
        }
    )
    s, ui, held = sup.new(), await Ui.open(sup), []
    status, tell = sup.on_status, sup.on_tell

    def on_status(x, m):  # the end of its work reaches the supervisor just after the next message
        held.append((x, m)) if x.name == "kid" and m["status"] == "idle" and x.sent == 1 else status(x, m)

    def on_tell(x, m):
        out = tell(x, m)
        if held:
            status(*held.pop())
        return out

    sup.on_status, sup.on_tell = on_status, on_tell
    ui.send("user", text="go")
    await until(lambda: held)
    await cell(ui, s, "a.tell('two')")
    await until(lambda: "end" in texts(s))
    assert "GOT second" in log(s) and "[agent kid done]\\nfirst" in log(s)  # and no report is lost


async def test_names(start):  # noqa: F811
    """One that was there, also in an earlier run or in another conversation, or that means you, gets a number."""
    sup = await start({"user-2": ["one", "two"]})
    old = sup.home / "s/2027-01-01-kid"
    old.mkdir(parents=True), (old / "messages.jsonl").write_text("{}\n")
    s, other, ui = sup.new(), sup.new("other"), await Ui.open(sup)
    out = await cell(
        ui,
        s,
        "from concurrent.futures import ThreadPoolExecutor as P\n[(a.name, a.task, a is me.agents[a.name], a.wait(9) and a.status) for a in P().map(lambda t: agent(t, name='kid'), 'xyz')]",
    )
    assert re.findall(r"'(\w)', True, 'done'", out) == ["x", "y", "z"], out
    assert sorted(re.findall(r"kid-(\d)", out)) == ["2", "3", "4"], out  # whichever comes first
    assert await cell(ui, other, "agent('go', name='kid').name") == "'kid-5'"
    # tell("user") shows it to you
    told = "a = agent('x', name='user'); a.wait(9); a.tell('more'); a.name, a.wait(9)"
    assert await cell(ui, s, told) == "('user-2', 'two')"
    assert "the task is empty" in await cell(ui, s, "agent(' ')")


def test_an_agent_that_fails_before_agent_has_returned(lane):
    s = lane()

    def spawn(m):
        s.wire.send("agent", name="kid-2", status="failed", report="no folder", id="r1")
        time.sleep(0.3)
        return {"name": "kid-2", "status": "starting"}

    s.handlers["spawn"] = spawn
    assert "agent kid-2 failed: no folder" in s.py("agent('x', name='kid').wait(3)")


async def test_an_agent_that_has_failed(start):  # noqa: F811
    """It stays so, with the reason, whatever ends its process, until somebody tells it something."""
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": "agent('x', name='kid'); agent('y', name='lost', cwd='srcs')"}, *["ok"] * 5],
            "kid": [fails("no key"), "works"],
        },
    )
    await until(lambda: "[agent kid failed]\\nno key" in log(s) and "[agent lost failed]" in log(s))
    assert "/srcs" in log(s).partition("[agent lost failed]")[2]
    kid, lost = sup.sessions["kid"], sup.sessions["lost"]
    kid.proc.kill()
    await until(lambda: len([m for m in ui.of("ready") if m["session"] == "kid"]) == 2)
    await ui.ask("agent.stop", session="lost")
    assert (kid.status, kid.report, lost.status) == ("failed", "no key", "failed") and "/srcs" in lost.report
    kid.starts = [time.time()] * 4  # it has died again and again
    kid.proc.kill()
    await until(lambda: not kid.alive and kid.launching.done())
    assert await cell(ui, s, "me.agents['kid'].tell('again'); me.agents['kid'].wait(9)") == "'works'"


async def test_wait_brings_one_report_and_leaves_the_one_before_it(start):  # noqa: F811
    """Whether you or the one that has started it gave it new work."""
    end = asyncio.Event()
    code = "a.tell('also check the docs'); print('GOT', a.wait(20), b.wait(20))"
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "a, b = agent('x', name='a'), agent('x', name='b')"},
                after(end, {"python": code, "wait": 40}),
                "end",
            ],
            **{n: [f"first of {n}", f"second of {n}"] for n in "ab"},
        },
    )
    await until(lambda: all(n in sup.sessions and sup.sessions[n].status == "done" for n in "ab"))
    ui.send("user", session="b", text="also check the docs")
    await until(lambda: sup.sessions["b"].report == "second of b" and sup.sessions["b"].status == "done")
    await asyncio.sleep(0.3)
    end.set()
    await until(lambda: "end" in texts(s))
    assert "GOT second of a second of b" in log(s)
    assert [log(s).count(f"{x} of {n}") for n in "ab" for x in ("first", "second")] == [1] * 4


async def test_reports_that_a_cell_had_when_its_wait_was_broken_off(start):  # noqa: F811
    """You read each once: with the next step, unless the cell has printed it."""
    had, team = asyncio.Event(), "team = [agent('x', name=n) for n in ('a{0}', 'b{0}')]\n"
    cells = {
        "one": "[a.wait() for a in team]",
        "two": "for a in team: print(a.wait(0.5 if a.name == 'b2' else None))",
        "three": "import time\nr = team[0].wait()\nwhile True: time.sleep(0.1)",
    }

    def main(body):
        n = next((i for i, x in enumerate(cells, 1) if f"cell {x}" in news(body)), 0)
        return {"python": team.format(n) + [*cells.values()][n - 1], "wait": 60} if n else "ok"

    sup, s, ui = await begin(
        start,
        {
            "main": [main] * 20,
            "a1": ["2"],  # which is also in the error of the cell
            "b1": [after(had, RuntimeError("no credit"))],
            "a2": ["report of a2"],
            "b2": [never],
            "a3": ["report of a3"],
            "b3": [never],
        },
        "cell one",
    )
    await until(lambda: "a1" in sup.sessions and sup.sessions["a1"].status == "done")
    await asyncio.sleep(0.3)  # now the cell has it
    had.set()
    await until(lambda: "agent b1 failed: " in log(s) and "[agent a1 done]\\n2" in log(s) and not s.busy)
    ui.send("user", text="cell two")
    await until(lambda: "still at work: <agent b2" in log(s) and not s.busy)
    ui.send("user", text="cell three")
    await until(lambda: "a3" in sup.sessions and sup.sessions["a3"].status == "done")
    await asyncio.sleep(0.3)
    ui.send("stop", session="main")
    await until(lambda: not s.busy)
    for text in "how far are they?", "and now?":
        ui.send("user", text=text)
        await until(lambda text=text: text in log(s) and not s.busy)
    said = "[agent a1 done]", "report of a2", "report of a3"
    assert [log(s).count(x) for x in said] == [1] * 3, log(s)


async def test_an_answer_to_the_parent_wakes_it_also_after_you_wrote_to_the_agent(start):  # noqa: F811
    started, end = asyncio.Event(), asyncio.Event()
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "agent('x', name='kid')"},
                "started",
                "got one",
                {"python": "me.agents['kid'].tell('count the files')"},
                "asked it",
                "got it",
            ],
            "kid": [after(started, "first"), after(end, "you are welcome"), "7 files", "7 files"],
        },
    )
    await until(lambda: "started" in texts(s))
    started.set()
    await until(lambda: "got one" in texts(s) and s.status == "idle")
    ui.send("user", session="kid", text="thank you")
    await until(lambda: sup.sessions["kid"].status == "working")
    ui.send("user", text="how many files are there?")
    await until(lambda: "asked it" in texts(s) and s.status == "idle")
    end.set()
    await until(lambda: "got it" in texts(s))


async def test_one_message_to_many_is_told_once(start):  # noqa: F811
    sup, s, ui = await begin(start, {}, text=None)
    text = "Use the new parser, " * 20
    await cell(ui, s, "for n in 'abc': agent('go', name=n).wait(9)")
    for n in "abc":
        ui.send("user", session=n, text=text)
    await until(
        lambda: all(text in texts(sup.sessions[n], "user") and sup.sessions[n].reported for n in "abc")
    )
    ui.send("user", session="main", text="what did I say?")
    await until(lambda: "what did I say?" in log(s))
    said = next(m for m in map(json.loads, log(s).splitlines()) if "what did I say?" in str(m))["content"]
    assert said.count(text) == 1
    assert sorted(re.search(r"your agents (.*?): Use", said)[1].split(", ")) == ["a", "b", "c"]


@pytest.mark.parametrize("all", [True, False])
async def test_a_stop_wakes_nobody(start, all):  # noqa: F811
    """One that has finished and sleeps, and has an agent to which you wrote later, hears of its end when it goes on itself."""
    wait = asyncio.Event()
    sup = await start(
        {
            "main": [{"python": "agent('go', name='lead')"}, "ok"],
            "lead": [{"python": "agent('go', name='mid')"}, "waits", "ok", slow(60, "never")],
            "mid": [{"python": "agent('go', name='low')"}, "waits", "found it", "and on"],
            "low": [after(wait, "fine"), slow(60, "never")],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    mid = lambda: sup.sessions["mid"]
    await until(lambda: {n for n, x in sup.sessions.items() if "waits" in texts(x)} == {"lead", "mid"})
    wait.set()
    await until(
        lambda: (
            len(sup.sessions) == 4
            and "ok" in texts(sup.sessions["lead"])  # it has the report of mid
            and {sup.sessions[x].status for x in ("lead", "mid", "low")} == {"done"}
        )
    )
    ui.send("user", session="lead", text="more")
    await sup.end(mid(), "asleep")
    ui.send("user", session="low", text="more")
    await until(lambda: sup.sessions["low"].status == sup.sessions["lead"].status == "working")
    await asyncio.sleep(0.2)
    assert mid().closing == "asleep"
    await (ui.ask("stop", session="main", all=True) if all else ui.ask("agent.stop", session="lead"))
    await asyncio.sleep(1)
    assert mid().closing == "asleep" and not mid().running and "and on" not in texts(mid())
    ui.send("user", session="mid", text="go on")
    await until(lambda: "and on" in texts(mid()))
    assert "[agent low stopped]" in log(mid())


async def test_a_long_report_says_where_the_rest_is(start):  # noqa: F811
    rows = [{"file": f"f{i}.py", "line": i, "what": "bug " * 9} for i in range(200)]
    code = "a = agent('t', name='a')\nb = agent('t', name='b', returns={'type': 'array', 'items': {'type': 'object'}})"
    look = {"python": "print(len(me.agents['a'].report), me.agents['b'].report[150]['line'])"}
    begun = asyncio.Event()

    def hear(body):
        both = all(x in str(body["messages"]) for x in ("BEGINNING", "200 rows"))
        return "read" if body["messages"][-1]["role"] == "tool" else look if both else "one of them"

    _, s, _ = await begin(
        start,
        {
            "main": [{"python": code}, "started", *[hear] * 3],
            "a": [after(begun, "BEGINNING " + "x " * 9000 + " END")],
            "b": [after(begun, json.dumps(rows))],
        },
    )
    await until(lambda: "started" in texts(s))
    begun.set()
    await until(lambda: "read" in texts(s))
    read = log(s)
    told = next(m["content"] for x in read.splitlines() if "BEGINNING" in (m := json.loads(x))["content"])
    assert len(told) < 2500 and " END" in told and "f7.py" not in read
    assert "200 rows with file, line, what" in told and "18014 150" in read


# -- copies, and the end of those below -----------------------------------------------------------------------------------


async def test_a_copy_of_a_copy(start):  # noqa: F811
    """It has values, the functions of all cells and the plugins, and says what could not come along."""
    first = """import threading
class P:
    def __repr__(self): return 'my P'
p, lock = P(), threading.Lock()
double = lambda x: 2 * x
write(me.folder / 'plugins/more.py', '''from lane.api import hook
@hook('shell')
def more(script): return script + '; echo more'
''')"""
    fork = "def check(x): return x + 1\nn = 3\nprint(agent('one', name='kid', fork=True).wait(9))"
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": first}, {"python": fork, "wait": 20}, "end"],
            "kid": [{"python": "q = p\nagent('two', name='low', fork=True).wait(9)"}, "report"],
            "low": [{"python": "print(p, q, n, check(1), double(4), bash('echo 1').lines)"}, "report"],
        },
    )
    await until(lambda: "end" in texts(s))
    kid, low = sup.sessions["kid"], sup.sessions["low"]
    assert re.search("could not come along: .*lock", log(kid)) and "made at this point" in log(kid)
    assert "my P my P 3 2 8 ['1', 'more']" in log(low)
    old = kid.proc
    old.kill()
    await until(lambda: old.returncode is not None)
    assert (await cell(ui, kid, "[c.run() for c in me.cells if 'class P' in c]\nP()")).endswith("my P")
    assert not list(s.dir.glob("fork/*"))  # the values may be large


async def test_a_copy_that_leads_knows_its_agents(start):  # noqa: F811
    code = "team = {n: agent('x', name=n) for n in 'ab'}; agent('lead them', name='lead', fork=me, agents=team.values())"
    sup, _, ui = await begin(
        start, {"main": [{"python": code}, "ok"], "a": [never], "b": [never], "lead": ["I wait"]}
    )
    await until(lambda: "lead" in sup.sessions and "I wait" in texts(sup.sessions["lead"]))
    its = sup.sessions["lead"]
    assert "these agents report to you now: a, b" in log(its) and "could not come along" not in log(its)
    look = "team['a'] is me.agents['a'] and team['a'].mine, len(me.agents)"
    assert await cell(ui, its, look) == "(True, 2)"


async def test_a_lead_that_you_stop(start):  # noqa: F811
    """All below it end, also what is paused, and what works again below one that sleeps. The lead hears of that and of what its agents found
    when you bring it back, also in another lane."""
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": "agent('go', name='lead')"}, "ok"],
            "lead": [{"python": "[agent('go', name=n) for n in ('a', 'held', 'mid')]"}, "waits"],
            "a": ["first", "second"],
            "held": [never],
            "mid": [{"python": "agent('go', name='low')"}, "waits", "mid is through"],
            "low": ["low is through", never],
        },
    )
    of = lambda n: sup.sessions[n]
    await until(
        lambda: len(sup.sessions) == 6 and of("held").busy and of("a").reported and of("mid").reported
    )
    await until(lambda: "waits" in texts(of("lead")))
    ui.send("stop", session="held")
    await until(lambda: of("held").status == "paused")
    await sup.end(of("mid"), "asleep")
    ui.send("user", session="low", text="more")
    await until(lambda: of("low").busy)
    await ui.ask("agent.stop", session="lead")
    for n, status in {
        "lead": "stopped",
        "held": "stopped",
        "low": "stopped",
        "a": "done",
    }.items():
        assert (n, of(n).status) == (n, status)
    assert await cell(ui, of("low"), "1 + 1") == "2"  # to look at it is no work
    await until(lambda: of("low").status == "stopped")
    look = "me.agents['low'].status, me.agents['low'].running"
    assert await cell(ui, s, look) == "('stopped', False)"
    ui.send("user", session="a", text="more")
    await until(lambda: of("a").report == "second")
    await sup.close()
    sup = await start({"lead": ["ok"]})
    sup.new(resume=True)
    ui = await Ui.open(sup)
    assert of("lead").report.startswith("stopped by the user with its 2 agents"), of("lead").report
    ui.send("user", session="lead", text="go on")
    await until(lambda: "ok" in texts(of("lead")))
    said = (
        "new one: it was stopped.",
        "[agent a done]\\nfirst",
        "[agent a done]\\nsecond",
        "[agent held stopped]",
    )
    assert [log(of("lead")).count(x) for x in said] == [1] * 4


async def test_stop_all_while_it_starts_agents(start):  # noqa: F811
    code = {"python": "for i in range(12): agent('x', name=f'k{i}')", "wait": 30}
    sup, _, ui = await begin(start, {"main": [code, "ok"], **{f"k{i}": [never] for i in range(12)}})
    await until(lambda: len(sup.sessions) > 2)
    await ui.ask("stop", session="main", all=True)
    await asyncio.sleep(0.5)
    assert not [(x.name, x.status) for x in sup.sessions.values() if x.parent and x.at_work]


async def test_an_agent_that_was_stopped_before_it_began_knows_its_task(start):  # noqa: F811
    seen = []
    note = lambda b: seen.append(str(b["messages"])) or "ok"
    sup, s, ui = await begin(start, {"a": [never], "b": [note] * 2}, text=None, maxAgents=1)
    await cell(ui, s, "a, b = agent('x', name='a'), agent('the-task', name='b')")
    await cell(ui, s, "b.stop(); a.stop()")
    ui.send("user", session="b", text="go-on")
    # with the first step or, on a busy machine, the next
    await until(lambda: "go-on" in str(seen) and sup.sessions["b"].status == "done")
    assert seen[-1].count("the-task") == seen[-1].count("go-on") == 1


# -- going on after lane was ended ---------------------------------------------------------------------------------------


async def test_agents_and_their_reports_come_back(start):  # noqa: F811
    team = "team = [agent('go', name=n, tags=['t'], model='cheap', cwd='sub') for n in ('early', 'late')]\nprint(agent('go', name='read').wait(9))"
    begun = asyncio.Event()
    sup = await start(
        {
            "main": [{"python": team}, "started"],
            "read": ["known"],
            "early": [
                {"python": "agent('go', name='below').wait(9)"},
                after(begun, "first of early"),
                "second of early",
            ],
            "late": [never],
        }
    )
    (sup.root / "sub").mkdir()
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and s.status == "idle")
    begun.set()
    await until(lambda: sup.sessions["early"].status == "done")
    await until(lambda: sup.sessions["late"].status == "working")
    ui.send("user", session="early", text="more")
    kept = lambda: (s.dir / "unread.json").read_text()
    await until(lambda: all(f"{x} of early" in kept() for x in ("first", "second")) and "known" not in kept())
    ui.send("user", session="late", text="also this")
    await until(lambda: any(b["text"] == "also this" for b in sup.sessions["late"].unread))
    worked = time.time() - sup.sessions["late"].began
    await sup.close()
    sup = await start(
        {"main": ["ok"], "early": [lambda b: "again " + news(b)[-5:]], "late": ["finished now"]}
    )
    s, ui = sup.new(resume=True), await Ui.open(sup)
    below = [x for x in sup.sessions.values() if x.parent]
    assert {x.name: (x.status, x.parent, x.root.name, x.model) for x in below} == {
        "read": ("done", "main", "project", s.model),
        "early": ("done", "main", "sub", "cheap"),
        "late": ("failed", "main", "sub", "cheap"),
        "below": ("done", "early", "sub", "cheap"),
    }
    assert not [x for x in below if x.proc]  # they sleep
    late = sup.sessions["late"]  # its call ended with lane, so it may just have read that
    assert worked <= late.ended - late.began < worked + 5
    assert [b["text"] for b in late.unread] == ["also this"] * ("also this" not in log(late))
    await until(lambda: any(m["session"] == "main" for m in ui.of("ready")))
    s.proc.kill()
    ui.send("user", text="how far are you?")
    # on a busy machine the news may come just after the answer
    await until(lambda: "ok" in texts(s) and not s.pending)
    said = log(s).rpartition("started")[2]
    assert "variables" in said and "agent read" not in said and log(s).count("known") == 1
    told = "early done]\\nfirst", "early done]\\nsecond", "late failed]\\nit was ended"
    assert [said.count(f"[agent {x}") for x in told] == [1] * 3, said
    go = "[a.tell('go on') for a in me.agents.tagged('t')]; [me.agents[n].wait(9) for n in ('early', 'late')]"
    # late may read what the user wrote in a turn of its own
    assert (await cell(ui, s, go)).startswith("['again go on', 'finished now")


async def test_who_had_work_when_lane_ended_has_failed(start):  # noqa: F811
    """Also if it still waited for a place, or had reported before you gave it more."""
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "agent('go', name='kid').wait(9)"},
                "one",
                {"python": "[agent('go', name=n) for n in 'ab']"},
                "two",
            ],
            "kid": ["old report", never],
            "a": [never],
        },
        maxAgents=2,
    )
    await until(lambda: "one" in texts(s) and s.status == "idle")
    kid = sup.sessions["kid"]
    await sup.end(kid, "asleep")
    ui.send("user", session="kid", text="also fix the docs")
    await until(lambda: kid.status == "working" and "also fix the docs" in log(kid))
    ui.send("user", text="more")
    await until(lambda: "two" in texts(s) and sup.sessions["a"].status == "working")
    assert sup.sessions["b"].status == "waiting"
    await sup.close()
    sup = await start({"main": ["ok"]}, maxAgents=2)
    s, ui = sup.new(resume=True), await Ui.open(sup)
    assert sup.sessions["kid"].status == "failed" and sup.sessions["kid"].report != "old report"
    ui.send("user", text="how far are you?")
    await until(lambda: "ok" in texts(s))
    said = log(s).rpartition("two")[2]
    assert "agent a failed" in said and "agent b failed" in said


async def test_a_lead_hears_the_next_report_after_lane_goes_on(start):  # noqa: F811
    """Its agent had answered what the lead told it, which the lead has not read when lane ends. What the agent answers to the next message is
    the answer to that, and the lead does not wait for another one."""
    sup, s, ui = await begin(
        start,
        {
            "main": [
                {"python": "agent('t', name='kid')"},
                "started",
                {"python": "me.agents['kid'].tell('more'); import time; time.sleep(60)"},
            ],
            "kid": ["first", "second"],
        },
    )
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].report == "second")
    await sup.close()
    sup = await start(
        {"main": [{"python": "me.agents['kid'].tell('again')"}, "told", "read it"], "kid": ["third"]}
    )
    s, ui = sup.new(resume=True), await Ui.open(sup)
    ui.send("user", text="go on")
    await until(lambda: "read it" in texts(s) and s.status == "idle" and s.rests)
    assert [log(s).count(f"[agent kid done]\\n{x}") for x in ("second", "third")] == [1, 1]


# -- worktrees -------------------------------------------------------------------------------------------------------------


def git(root, *a):
    return subprocess.run(
        ["git", "-c", "user.name=x", "-c", "user.email=x@x", *a],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_worktrees(lane, tmp_path):
    root = tmp_path / "app"  # the project may be a folder in the repository
    root.mkdir(), (root / "a.py").write_text("x = 1\n"), (tmp_path / ".gitignore").write_text(".lane\n")
    git(tmp_path, "init", "-q"), git(tmp_path, "add", "-A"), git(tmp_path, "commit", "-qm", "one")
    s = lane(root=root)
    s.handlers["spawn"] = lambda m: {"name": m["name"], "status": "starting"}
    tree = root.__class__(s.py("a = agent('x', name='fix', worktree=True); print(a.root)"))
    assert (tree / "a.py").read_text() == "x = 1\n" and tree != root and s.py("a.diff()") == "''"
    (tree / "a.py").write_text("x = 2\n"), git(tree, "commit", "-qam", "two")
    (tree / "a.py").write_text("x = 3\n"), (tree / "new.py").write_text("y = 1\n")
    kept = git(tree, "count-objects")
    out = s.py("print(a.diff())")
    assert git(tree, "count-objects") == kept  # to look adds nothing to the repository
    assert "-x = 1" in out and "+x = 3" in out and "+y = 1" in out and "?? " in git(tree, "status", "--short")
    work = git(tree, "rev-parse", "HEAD")
    another = (
        "me.agents.clear(); b = agent('x', name='fix', worktree=True); b.root != a.root"  # in another run
    )
    assert s.py(another) == "True"
    git(tmp_path, "worktree", "remove", "--force", git(tree, "rev-parse", "--show-toplevel"))
    s.py("me.agents.clear(); agent('x', name='fix', worktree=True)")
    assert git(tmp_path, "branch", "--contains", work)  # what the first one did is not lost
    assert "no diff: " in s.py("a.root = '/'; a.diff()")
    # one that could not begin leaves neither a branch nor a worktree
    there = lambda: git(tmp_path, "branch") + git(tmp_path, "worktree", "list")
    s.handlers["spawn"] = lambda m: {"error": "no model 'typo'"}
    assert "typo" in s.py("agent('x', name='wrong', worktree=True, fork=True, model='typo')")
    assert "wrong" not in there() and not list(s.dir.glob("fork/*"))
    git(tmp_path, "config", "filter.full.smudge", "false")  # as on a full disk
    git(tmp_path, "config", "filter.full.required", "true")
    (tmp_path / ".git/info/attributes").write_text("*.py filter=full\n")
    assert "no worktree" in s.py("agent('x', name='wrong', worktree=True)") and "wrong" not in there()


# -- agents that write to each other ---------------------------------------------------------------------------------


async def test_a_question_reaches_an_agent_that_waits(start):  # noqa: F811
    """It arrived with the report, when it was too late to answer."""
    over = asyncio.Event()
    wait = "[a.wait() for a in [agent('y', name='other'), agent('x', name='kid')]]"
    colour = lambda b: "it is blue" if "blue" in str(b["messages"][-1]["content"]) else "asked"
    sup, s, _ = await begin(
        start,
        {
            "main": [
                {"python": wait, "wait": 60},
                {"python": "me.agents['kid'].tell('blue')"},
                "answered",
                "all reports are here",
            ],
            "other": [after(over, "other")],
            "kid": [{"python": "me.parent.tell('which colour?')"}, *[colour] * 2],
        },
    )
    await until(lambda: "answered" in texts(s))
    assert not sup.sessions["other"].reported
    over.set()
    await until(lambda: "all reports are here" in texts(s))
    assert log(s).index("which colour?") < log(s).index("it is blue']") and "'other'" in log(s)


async def test_every_agent_finds_every_other(start):  # noqa: F811
    """And sees of each how it stands: one that waits for others is at work. Only those below it can be waited for."""
    over = asyncio.Event()
    sup, s, ui = await begin(start, {"b": ["r" * 5000, "b again"], "c": [after(over, "c done")]}, text=None)
    code = "a = agent('x', name='a', agents=[agent('z', name='c')]); b = agent('y', name='b', tags=['t']); b.wait(9); [x in me.agents for x in (a, b, 'c', 'zoe')]"
    assert await cell(ui, s, code) == "[True, True, True, False]"
    a, b, c = (sup.sessions[n] for n in "abc")
    await until(lambda: a.status == "idle")
    for x in s, a, c:
        look = "[me.agents[n].status for n in ('main', 'a', 'c')]"
        assert await cell(ui, x, look) == "['working', 'working', 'working']"
    look = "b = me.agents['b']; b.status, b.running, len(b.report), b.tags, [x.name for x in me.agents], me.agents.get('zoe')"
    assert await cell(ui, a, look) == "('done', False, 5000, ['t'], ['c'], None)"
    assert "no agent 'zed'; there are " in await cell(ui, a, "me.agents['zed']")
    for x in "me.parent", "me.agents['b']":
        assert "does not report to you" in await cell(ui, a, f"{x}.wait()", 5)
    assert await cell(ui, c, "me.agents['b'].tell('hello from c')") == "'sent'"
    await until(lambda: "[message from c]\\nhello from c" in log(b) and "b again" in texts(b))
    over.set()
    await until(lambda: a.status == "done" and s.rests)
    assert await cell(ui, a, "me.parent.status, me.parent.running") == "('idle', False)"


async def test_one_hears_what_happens_in_another(start):  # noqa: F811
    """It gets no message and no turn for that, and the one that watches wakes only if its function says so."""
    big = {"python": "print('y ' * 9000)"}
    sup, main, ui = await begin(
        start, {"main": [big, "first", RuntimeError("no money"), *["more"] * 9]}, text=""
    )
    await ui.ask("new", name="watch")
    watch = sup.sessions["watch"]
    await until(lambda: main.status == "idle" == watch.status)
    await cell(
        ui,
        watch,
        "got, own, m = [], [], me.agents['main']\n"
        "rule = m.on('*', lambda e: got.append((e.of, e.on, e.get('loss'))))\n"
        "m.on('turn.end', lambda e: wake(f'IT HAS {e.report}'), status='failed')\n"
        "loop.on('*', lambda e: own.append(e.get('of')))",
    )
    heard = lambda: cell(ui, watch, "got")
    ui.send("user", session="main", text="go")
    await until(lambda: "first" in texts(main) and main.status == "idle")
    await cell(
        ui, main, "from lane.api import emit\nemit('data/epoch', loss=0.3, at_=object(), path=me.folder)"
    )
    await cell(ui, main, "from lane.api import compact\ncompact.compact(keep=100)")
    out = await heard()
    assert all(f"('main', '{x}', " in out for x in ("turn.start", "tool.done", "turn.end", "compact.done"))
    assert "('main', 'data/epoch', 0.3)" in out and not texts(watch)
    assert await cell(ui, watch, "set(own) - {None}") == "set()"
    assert "from watch" not in await cell(ui, main, "str(me.messages)")

    ui.send("user", session="main", text="again")
    await until(lambda: "IT HAS failed: " in str([b.get("text") for b in watch.blocks.values()]))
    await until(lambda: texts(watch) and watch.status == "idle")

    await ui.ask("name", session="main", name="port")  # another name, and a new process
    sup.restart(main)
    await until(lambda: len(main.starts) == 2 and main.status not in ("starting", "working"))
    await cell(ui, watch, "got.clear()")
    await cell(ui, main, "from lane.api import emit\nemit('data/epoch', loss=0.2)")
    assert "('port', 'data/epoch', 0.2)" in await heard()

    await cell(ui, watch, "rule.stop()\ngot.clear()")
    await cell(ui, main, "emit('data/epoch', loss=0.1)")
    assert await heard() == "[]" and watch.follows == {main.dir.name: ["turn.end"]}
    sup.restart(watch)  # its rules are gone, and nobody sends anything for them
    await until(lambda: len(watch.starts) == 2 and watch.status == "idle")
    assert not watch.follows and await cell(ui, main, "from lane.live import state\nstate.followed") == "[]"


def test_schemas_of_types(tmp_path, monkeypatch):
    from lane.live import state
    from lane.ui import api

    state.live = state.live or api.live
    monkeypatch.setattr(state, "loop", state.loop or types.SimpleNamespace())
    from lane.live.agents import schema

    (tmp_path / "shapes_later.py").write_text(
        "from __future__ import annotations\nfrom typing import NotRequired, Required, TypedDict\n"
        "class Bug(TypedDict):\n    file: str\n    line: NotRequired[int]\nclass Row(Bug, total=False):\n    name: Required[str]\n    n: int\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    import shapes_later

    assert schema(shapes_later.Bug)["required"] == ["file"] and schema(shapes_later.Row)["required"] == [
        "file",
        "name",
    ]
    assert schema(typing.Any) == schema(object) == {}
    assert schema(typing.List)["type"] == "array" and "$defs" in schema(Task)  # noqa: UP006


@dataclasses.dataclass
class Task:
    name: str
    sub: list["Task"] = dataclasses.field(default_factory=list)


async def test_a_parent_whose_turn_failed_is_woken_once_when_the_others_have_failed(start):  # noqa: F811
    ends, seen = {n: asyncio.Event() for n in "abc"}, []
    sup, s, _ = await begin(
        start,
        {
            "main": [
                {"python": "team = [agent('go', name=n) for n in 'abc']"},
                "started",
                fails("no credit"),
                *[lambda b: seen.append(news(b)) or "ok"] * 2,
            ],
            **{n: [after(e, RuntimeError("no credit"))] for n, e in ends.items()},
        },
    )
    await until(lambda: "started" in texts(s) and s.status == "idle")
    ends["a"].set()
    await until(lambda: s.failed)
    ends["b"].set()
    await until(lambda: sup.sessions["b"].status == "failed")
    await asyncio.sleep(0.3)
    assert s.failed and s.status == "idle" and not seen
    ends["c"].set()
    await until(lambda: seen and s.rests)
    await asyncio.sleep(0.3)
    assert len(seen) == 1 and sorted(seen[0].split("\n")[:2]) == ["[agent b failed]", "[agent c failed]"]
    assert seen[0].count("no credit") == 1  # both for the same reason


async def test_an_agent_returns_data(start):  # noqa: F811
    code = """import dataclasses, typing
@dataclasses.dataclass
class Bug:
    file: str
    line: int
    how: typing.Literal['bad', 'worse'] = 'bad'
a = agent('Review it', name='a', returns=list[Bug])
b = agent('Count', name='b', returns=int)
print(a.wait()[0]['line'] + 1)
try: b.wait()
except RuntimeError as e: print(e)"""
    good = 'Here it is:\n```json\n[{"file": "x.py", "line": 41}]\n```'
    heard = []
    sup, s, ui = await begin(
        start,
        {
            "main": [{"python": code}, "main done"],
            "a": [
                lambda b: heard.append(news(b)) or "It has one bug.",
                lambda b: heard.append(news(b)) or good,
            ],
            "b": ["many"] * 3,
        },
    )
    await until(lambda: "main done" in texts(s))
    assert "Review it" in heard[0] and '"line": {"type": "integer"}' in heard[0]
    assert "does not fit the schema" in heard[1]
    assert "42\\n" in log(s) and "agent b failed: its answer does not fit" in log(s) and "many" in log(s)
    a = sup.sessions["a"]
    assert json.loads(a.report) == [{"file": "x.py", "line": 41}]
    ui.send("user", session="a", text="why?")  # your own question needs no form
    await until(lambda: a.status == "done" and "why?" in log(a))
    value = "me.agents['a'].report[0]['line']"
    assert await cell(ui, s, value) == "41"  # and leaves the value as it was
    await sup.close()
    sup = await start()
    s, ui = sup.new(resume=True), await Ui.open(sup)
    assert await cell(ui, s, value) == "41"


# -- an agent and those below it -----------------------------------------------------------------------------------------


async def test_a_lead_whose_turn_failed_is_not_through_while_its_agents_work(start):  # noqa: F811
    """It goes on when one of them reports, and when you stop it."""
    end = asyncio.Event()
    lead = lambda low: [{"python": f"agent('go', name='{low}')"}, fails("no credit"), "all is well"]
    sup, s, ui = await begin(
        start,
        {
            "lead1": lead("low1"),
            "lead2": lead("low2"),
            "low1": [after(end, "report of low")],
            "low2": [never],
        },
        text=None,
    )
    await cell(ui, s, "for n in 1, 2: agent('go', name=f'lead{n}')")
    leads = [sup.sessions["lead1"], sup.sessions["lead2"]]
    for x in leads:
        await until(lambda x=x: "error" in x.public())
        now = x.public()
        assert (now["status"], now["error"], now["rests"]) == ("background", "no credit", False)
    await asyncio.sleep(0.3)
    assert "[agent lead" not in log(s)
    end.set()
    await ui.ask("agent.stop", session="low2")
    await until(lambda: all(f"[agent lead{n} done]" in log(s) for n in (1, 2)))
    assert "all is well" in log(s) and "no credit" not in log(s)
    assert "report of low" in log(leads[0]) and "[agent low2 stopped]" in log(leads[1])
    assert not any("error" in x.public() for x in leads)


async def test_a_lead_watches_its_agents(start):  # noqa: F811
    """One that leaves a server running is not done, but the lead sees that it has answered, and hears of the others, too. It is done with them."""
    team = "a, b = agent('ta', name='a'), agent('tb', name='b')\nagent('Watch', name='lead', agents=[a, b])"
    # the next look does not hold back what it reports
    last = {"python": "print('IT SAID', me.agents['b'].report)\nme.agents['b'].stop()\nwatch(60)"}
    after_it = []

    def lead(body):
        if "ALL IS FINE" in str(body["messages"]):
            after_it.append(news(body))
        elif "every 60s" in str(body["messages"][-3:]):  # the report of a may come with it
            return "ALL IS FINE"
        return last if "answered, still running: job server" in news(body) else "waiting"

    sup, s, _ = await begin(
        start,
        {
            "main": [{"python": team}, "started", "main heard it"],
            "a": ["A IS FINE"],
            "b": [{"python": "j = bg(bash, 'sleep 500', name='server')"}, "B IS FINE"],
            "lead": [{"python": "watch(0.5)"}, *[lead] * 20],
        },
    )
    await until(lambda: "main heard it" in texts(s))
    assert all(
        x in log(sup.sessions["lead"]) for x in ("A IS FINE", "IT SAID B IS FINE")
    ) and "ALL IS FINE" in log(s)
    await asyncio.sleep(1.2)
    assert not any("watch()" in x for x in after_it)


# -- what is an answer, and what a report -----------------------------------------------------------------------------


def lead(body):
    """A lead that does what it has just read."""
    m = body["messages"][-1]
    if m["role"] == "tool":
        return "I have answered."
    for word, step in (
        ("on windows?", {"python": "agent('try it', name='helper')"}),
        ("from main", {"python": "me.parent.tell('the second')"}),
        ("from kid", {"python": "me.agents['kid'].tell('new')"}),
        ("kid two", "all wrong"),
        ("kid one", "first report"),
    ):
        if word in str(m["content"]):
            return step
    return "I wait."


LEAD = {
    "python": "kid = agent('look', name='kid'); x = agent('lead', name='lead', agents=[kid]); x.wait()",
    "wait": 60,
}


@pytest.mark.parametrize(("who", "when"), [("parent", "in the same turn"), ("kid", "later")])
async def test_a_question_to_a_lead_keeps_back_no_report(start, who, when):  # noqa: F811
    """It had reported, and was asked something while one of its agents had new work: what it said to that reached nobody."""
    gate = asyncio.Event()

    def busy(body):
        step = lead(body)
        return slow(1, step)(body) if when != "later" and isinstance(step, dict) else step

    asks = "; x.ask('which one? from main').wait()" if who == "parent" else ""
    kid = [{"python": "me.parent.ask('which? from kid').wait()"}] if who == "kid" else []
    sup = await start(
        {
            "main": [LEAD, {"python": f"kid.tell('again'){asks}"}, "I wait for it", "heard"],
            "lead": [busy] * 9,
            "kid": ["kid one", *kid, after(gate, "kid two") if when == "later" else "kid two"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "I wait for it" in texts(s) and sup.sessions["lead"].status != "working", 20)
    gate.set()
    # it may still come in the same turn, and then begins none
    await until(lambda: "all wrong" in log(s) and s.status == "idle", 20)
    assert log(s).count("all wrong") == 1 and "all wrong" in await cell(ui, s, "x.report")


async def test_who_finds_out_first_says_so_and_what_it_finds_is_its_report(start):  # noqa: F811
    gate = asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "x = agent('lead', name='lead'); x.wait()", "wait": 60},
                {"python": "print('it said', x.ask('also on windows?').wait())", "wait": 60},
                "I wait for it",
                "heard",
                "twice",
            ],
            "lead": ["first", lead, "I have somebody try it.", "It does."],
            "helper": [after(gate, "no error")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "I wait for it" in texts(s), 20)
    assert "it said I have somebody try it." in log(s)
    gate.set()
    await until(lambda: "heard" in texts(s), 20)
    await asyncio.sleep(0.5)
    assert log(s).count("It does.") == 1 and "twice" not in texts(s)
    assert await cell(ui, s, "x.report") == "'It does.'"


async def test_a_lead_that_is_asked_by_who_it_waits_for_answers_at_once(start):  # noqa: F811
    begun = asyncio.Event()
    ask = {"python": "print('it said', me.parent.ask('which colour?').wait())"}
    sup = await start(
        {
            "main": ["hello"],
            "lead": [{"python": "agent('look', name='kid')"}, "I wait.", "Blue.", "the end"],
            "kid": [after(begun, ask), "done"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "x = agent('lead', name='lead')")
    await until(lambda: "lead" in sup.sessions and "I wait." in texts(sup.sessions["lead"]))
    begun.set()
    await until(lambda: sup.sessions["lead"].status == "done", 20)
    assert "it said Blue." in log(sup.sessions["kid"])


async def test_a_report_that_answers_is_read_once(start):  # noqa: F811
    report, seen = "r" * 1900 + " the end", []
    code = "b = agent('x', name='b', returns=list[int]); sum(b.ask('how far?').wait())"

    def hear(body):
        seen.append(news(body))
        return {"python": code, "wait": 60} if "and b" in seen[-1] else f"heard {len(seen)}"

    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='a'); q = a.ask('how far?')"}, "asked", *[hear] * 6],
            "a": [slow(0.5, report)],
            "b": [slow(0.5, "[1, 2]")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    # the end of the question may come a moment after the report
    await until(lambda: "ask-a finished" in "".join(seen) and s.status == "idle", 20)
    assert "".join(seen).count("the end") == 1 and report in "".join(seen)
    ui.send("user", text="and b")
    await until(lambda: "3" in seen and s.status == "idle", 20)
    await asyncio.sleep(0.5)
    assert seen[-1] == "3"


async def test_two_questions_of_one_agent(start):  # noqa: F811
    """Each tell() answers one; what it says at the end answers the rest."""
    sup = await start(
        {
            "main": ["hello"],
            "a": [
                "done",
                {"python": "import time; time.sleep(1)"},  # by then it has read both
                {"python": "me.parent.tell('one: yes')"},
                "two: no",
            ],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    code = "a = agent('x', name='a'); a.wait(); [q.wait() for q in [a.ask('one?'), a.ask('two?')]]"
    assert await cell(ui, s, code, 20) == "['one: yes', 'two: no']"
