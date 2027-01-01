"""Agents started in one turn report together, and none of their reports gets lost."""

import asyncio
import dataclasses
import json
import os
import re
import signal
import subprocess
import time
import types
import typing

import pytest
from test_review_supervisor import cell, log, texts
from test_supervisor import Ui, start, until  # noqa: F401


def slow(seconds, text):
    async def step():
        await asyncio.sleep(seconds)
        return text

    return lambda body: step()


def after(event, text):
    """An answer that comes when the test says so: seconds are longer on a machine at work."""

    async def step():
        await event.wait()
        return text

    return lambda body: step()


def news(body):
    return body["messages"][-1]["content"]


async def test_one_message_with_all_reports(start):  # noqa: F811
    long = "x" * 9000 + " the end"
    seen = []
    sup = await start(
        {
            "main": [
                {"python": "team = [agent('go', name=n) for n in 'abc']"},
                "started",
                lambda b: seen.append(news(b)) or "summary",
                "again",
            ],
            "a": ["report of a"],
            "b": [slow(0.5, long)],
            "c": [slow(1, "report of c")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "summary" in texts(s))
    await asyncio.sleep(0.8)
    assert len(seen) == 1 and "again" not in texts(s)
    assert "[agent a done]\nreport of a" in seen[0] and long in seen[0] and "report of c" in seen[0]
    assert [b["count"] for b in s.blocks.values() if b["kind"] == "event"] == [
        3
    ]  # the user sees that the line stands for three


async def test_two_that_end_together_give_one_message(start):  # noqa: F811
    seen, first = [], asyncio.Event()
    code = "import time\nloop.on('agent.done', print, where=lambda e: time.sleep(1.5))\nteam = [agent('go', name=n) for n in 'ab']"
    sup = await start(
        {
            "main": [{"python": code}, "started", lambda b: seen.append(news(b)) or "summary"],
            "a": [slow(0.3, "report of a")],
            "b": [after(first, "report of b")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in sup.sessions and sup.sessions["a"].status == "done")
    first.set()
    await until(lambda: "summary" in texts(s))
    assert "report of a" in seen[0] and "report of b" in seen[0]


async def test_teams_of_different_turns_do_not_wait_for_each_other(start):  # noqa: F811
    seen, end = [], asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "agent('go', name='late')"},
                "one",
                {"python": "agent('go', name='quick')"},
                "two",
                lambda b: seen.append(news(b)) or "three",
                "four",
            ],
            "late": [after(end, "late report")],
            "quick": ["quick report"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="first")
    await until(lambda: "one" in texts(s))
    ui.send("user", text="second")
    await until(lambda: "three" in texts(s))
    assert "quick report" in seen[0] and "late report" not in seen[0]
    end.set()
    await until(lambda: "four" in texts(s))


async def test_teams_stay_teams_when_their_lead_is_restarted(start):  # noqa: F811
    never, first = asyncio.Event(), asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "[agent('go', name=n) for n in 'ab']"},
                "one",
                {"python": "[agent('go', name=n) for n in 'cd']"},
                "two",
                "heard of the first",
            ],
            "a": [after(first, "A")],
            "b": [after(first, "B")],
            "c": ["C"],
            "d": [after(never, "D")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    ui.send("user", text="more")
    await until(lambda: "two" in texts(s) and s.status == "idle" and sup.sessions["c"].status == "done")
    old = s.proc
    ui.send("restart", session="main")
    await until(lambda: s.proc is not old and s.alive and s.status == "idle", 15)
    first.set()
    await until(lambda: "heard of the first" in texts(s), 15)  # though d works on


async def test_what_you_write_meanwhile_brings_the_reports_so_far(start):  # noqa: F811
    seen, end = [], asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "[agent('go', name=n) for n in 'ab']"},
                "started",
                lambda b: seen.append(news(b)) or "so far",
                lambda b: seen.append(news(b)) or "all",
            ],
            "a": ["report of a"],
            "b": [after(end, "report of b")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "done")
    await asyncio.sleep(0.2)
    ui.send("user", text="how is it going?")
    await until(lambda: "so far" in texts(s))
    end.set()
    await until(lambda: "all" in texts(s))
    assert "report of a" in seen[0] and "how is it going?" in seen[0]
    assert "report of b" in seen[1] and "report of a" not in seen[1]


async def test_a_stopped_or_paused_agent_does_not_hold_the_others_up(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "team = [agent('go', name=n) for n in 'ab']"},
                "started",
                lambda b: "got a" if "report of a" in str(b["messages"]) else "nothing",
            ],
            "a": ["report of a"],
            "b": [slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "done")
    await asyncio.sleep(0.5)
    assert "got a" not in texts(s)
    ui.send("stop", session="b")
    await until(lambda: "got a" in texts(s))


async def test_waiting_for_the_last_one_yourself_still_brings_the_rest(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "team = [agent('go', name=n) for n in 'ab']\nbg(lambda: team[1].wait(), name='w')"
                },
                "started",
                *[lambda b: "got a" if "report of a" in str(b["messages"]) else "not yet"] * 3,
            ],
            "a": ["report of a"],
            "b": [slow(1, "report of b")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "got a" in texts(s))


async def test_a_crash_of_the_parent_loses_no_report(start):  # noqa: F811
    end = asyncio.Event()
    sup = await start(
        {
            "main": [{"python": "[agent('go', name=n) for n in 'ab']"}, "started", *["read"] * 6],
            "a": ["report of a"],
            "b": [after(end, "report of b")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "done")
    await asyncio.sleep(1.5)  # longer than the time after which other news counts as dropped
    assert "report of a" not in log(s)
    s.proc.kill(), end.set()
    await until(lambda: "report of a" in log(s) and "report of b" in log(s), 20)
    assert log(s).count("[agent a done]") == 1


async def test_the_parent_sees_who_waits(start):  # noqa: F811
    end = asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "team = [agent('go', name=n) for n in 'ab']\nprint([a.status for a in team])"},
                "started",
                {"python": "print([a.status for a in team])"},
                "ok",
            ],
            "a": [after(end, "a")],
            "b": ["b"],
        },
        maxAgents=1,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s))
    assert "'waiting']" in log(s)
    end.set()
    await until(lambda: "['done', 'done']" in log(s))


# -- wait() and tell() ---------------------------------------------------------------------------------------------------


async def test_a_finished_agent_that_gets_a_message_is_at_work(start):  # noqa: F811
    """It was still "done" for a moment after tell(), so agents asked again, waited or looked into lane's code."""
    sup = await start(
        {
            "main": [
                {
                    "python": "a = agent('x', name='kid')\na.wait(9)\na.tell('more')\nprint(a.status, a.running, a.wait(9), a.status)"
                },
                "end",
            ],
            "kid": ["zero", "one"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    assert "working True one done" in log(s)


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


async def test_an_agent_is_not_done_while_the_end_of_its_command_is_on_its_way(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "print('GOT', agent('x', name='kid').wait(14))", "wait": 30}, "end"],
            "kid": [
                {
                    "python": "import time\nloop.on('job.exit', print, where=lambda e: time.sleep(.5))\nbg(bash, 'sleep 0.5')"
                },
                slow(0.6, "the build runs"),
                "it is built",
            ],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    assert "GOT it is built" in log(s)


async def test_a_failed_agent_can_be_told(start):  # noqa: F811
    sup = await start({"kid": ["one", "two"]})
    s, ui = sup.new(), await Ui.open(sup)
    kid = sup.new("kid", "x", "main")
    await until(lambda: kid.status == "done")
    kid.starts = [time.time()] * 4  # it has died again and again
    kid.proc.kill()
    await until(lambda: kid.status == "failed" and kid.launching.done())
    assert await cell(ui, s, "me.agents['kid'].tell('again'); me.agents['kid'].wait(9)") == "'two'"


async def test_tasks_of_any_size_and_name(start):  # noqa: F811
    sup = await start({"kid": [lambda b: news(b)[-7:]], "user-2": ["one", "two"]})
    s, ui = sup.new(), await Ui.open(sup)
    assert await cell(ui, s, "agent('x' * 300_000 + 'the end', name='kid').wait(9)") == "'the end'"
    assert (
        await cell(ui, s, "a = agent('x', name='user'); a.wait(9); a.tell('more'); a.wait(9)") == "'two'"
    )  # tell("user") shows it to you
    assert "the task is empty" in await cell(ui, s, "agent(' ')")


async def test_an_agent_whose_name_was_used_in_an_earlier_run(start):  # noqa: F811
    sup = await start()
    old = sup.root / ".lane/s/kid"
    old.mkdir(parents=True), (old / "messages.jsonl").write_text("{}\n")
    s, ui = sup.new(), await Ui.open(sup)
    out = await cell(
        ui,
        s,
        "from concurrent.futures import ThreadPoolExecutor as P\n[(a.name, a.task, a is me.agents[a.name], a.wait(9) and a.status) for a in P().map(lambda t: agent(t, name='kid'), 'xyz')]",
    )
    assert re.findall(r"'(\w)', True, 'done'", out) == ["x", "y", "z"] and sorted(
        re.findall(r"kid-(\d)", out)
    ) == ["2", "3", "4"], out  # whichever comes first


async def test_stop_right_after_tell(start):  # noqa: F811
    sup = await start({"kid": ["one"] + [slow(30, "never")] * 9})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "a = agent('x', name='kid'); a.wait(9)")
    os.kill(sup.sessions["kid"].proc.pid, signal.SIGSTOP)  # it has no time to begin
    out = await cell(
        ui,
        s,
        "a.tell('more'); a.stop()\ntry: a.wait(2)\nexcept TimeoutError as e: r = str(e)\nexcept RuntimeError: r = 'ended'\nr",
        20,
    )
    assert out == "'ended'", (out, sup.sessions["kid"].status)


async def test_an_agent_that_fails_at_once_and_gets_another_name(start):  # noqa: F811
    sup = await start()
    for i in range(20):
        old = sup.root / f".lane/s/k{i}"
        old.mkdir(parents=True), (old / "messages.jsonl").write_text("{}\n")
    s, ui = sup.new(), await Ui.open(sup)
    busy = "import threading, time\ngo = True\ndef burn():\n    while go: sum(range(1000))\nfor _ in range(3): threading.Thread(target=burn, daemon=True).start()\n"
    await cell(
        ui,
        s,
        busy
        + "ks = [agent('x', name=f'k{i}', cwd='/nonexistent') for i in range(20)]\ntime.sleep(1); go = False",
    )  # the news comes before agent() has returned
    assert await cell(ui, s, "{k.done.wait(5) and k.status for k in ks}") == "{'failed'}"


async def test_the_team_hears_although_a_hook_kept_a_message_from_one(start):  # noqa: F811
    end = asyncio.Event()
    hook = "from lane.api import hook, Block\n@hook('input')\ndef no(t):\n    if 'bad' in t: raise Block('no')\n    return t"
    sup = await start(
        {
            "main": [{"python": "[agent('go', name=n) for n in 'ab']"}, "started", "got all"],
            "a": [{"python": hook}, "ra"],
            "b": [after(end, "report of b")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "done")
    ui.send("user", session="a", text="bad words")
    await until(lambda: ui.of("dropped"))
    end.set()
    await until(lambda: "got all" in texts(s))


# -- copies, and the end of those below -----------------------------------------------------------------------------------


async def test_a_copy_of_a_copy(start):  # noqa: F811
    code = (
        "import threading\nclass P:\n    def __repr__(self): return 'my P'\np, lock = P(), threading.Lock()"
    )
    sup = await start(
        {
            "main": [{"python": code}, {"python": "agent('one', name='kid', fork=True).wait(9)"}, "end"],
            "kid": [{"python": "q = p\nagent('two', name='low', fork=True).wait(9)"}, "report"],
            "low": [{"python": "print(p, q)"}, "report"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    kid, low = sup.sessions["kid"], sup.sessions["low"]
    assert (
        "values that could not come along: lock]" in log(kid)
        and "[while this ran, the copy was made]" in log(kid)
        and "'main' made at this point" in log(kid)
    )
    assert '"my P my P"' in log(low)
    old = kid.proc
    old.kill()
    await until(lambda: old.returncode is not None)
    assert await cell(ui, kid, "[c.run() for c in me.cells if 'class P' in c]\nP()") == "my P"
    assert not list(s.dir.glob("fork/*"))  # the values may be large


async def test_who_was_stopped_with_its_agents_hears_of_that_when_it_comes_back(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='mid')"}, "ok"],
            "mid": [{"python": "agent('go', name='low')"}, "waits", "ok"],
            "low": [slow(60, "never")],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "low" in sup.sessions
            and sup.sessions["low"].status == "working"
            and "waits" in texts(sup.sessions["mid"])
        )
    )
    await ui.ask("agent.stop", session="mid")
    assert {n: x.status for n, x in sup.sessions.items() if x.parent} == {"mid": "stopped", "low": "stopped"}
    await sup.close()
    sup = await start({"mid": ["ok"]})
    sup.new(resume=True)
    ui = await Ui.open(sup)
    assert (sup.sessions["mid"].report.partition(";")[0], sup.sessions["low"].report) == (
        "stopped by the user with its 1 agent",
        "stopped with mid",
    )
    ui.send("user", session="mid", text="go on")
    await until(lambda: "ok" in texts(sup.sessions["mid"]))
    assert "(it was stopped)" in log(sup.sessions["mid"]) and "[agent low stopped]" in log(
        sup.sessions["mid"]
    )


async def test_a_stopped_leader_hears_later_what_its_agents_found(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='mid')"}, "ok"],
            "mid": [{"python": "[agent('go', name=n) for n in 'ab']"}, "waits", "ok"],
            "a": ["first", "second"],
            "b": [slow(60, "never")],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "a" in sup.sessions
            and sup.sessions["a"].status == "done"
            and "waits" in texts(sup.sessions["mid"])
        )
    )
    await ui.ask("agent.stop", session="mid")
    ui.send("user", session="a", text="more")
    await until(lambda: sup.sessions["a"].report == "second")
    ui.send("user", session="mid", text="go on")
    mid = sup.sessions["mid"]
    await until(lambda: "ok" in texts(mid))
    assert [
        log(mid).count(x) for x in ("[agent a done]\\nfirst", "[agent a done]\\nsecond", "[agent b stopped]")
    ] == [1, 1, 1]


@pytest.mark.parametrize("how", ["its process", "lane"])
async def test_two_reports_of_one_agent_survive_the_end_of(start, how):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "[agent('go', name=n) for n in 'ab']"}, "started", "ok"],
            "a": ["first", "second"],
            "b": [slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "done")
    ui.send("user", session="a", text="more")
    await until(lambda: sup.sessions["a"].report == "second" and sum(p.op == "agent" for p in s.pending) == 2)
    if how == "lane":
        await sup.close()
        sup = await start({"main": ["ok"]})
        s, ui = sup.new(resume=True), await Ui.open(sup)
    else:
        s.proc.kill()
    ui.send("user", text="how far are you?")
    await until(
        lambda: "ok" in texts(s) and all(f"[agent a done]\\n{x}" in log(s) for x in ("first", "second"))
    )  # they may come one step later
    assert [log(s).count(f"[agent a done]\\n{x}") for x in ("first", "second")] == [1, 1]


async def test_a_cell_that_waits_for_the_team_is_lost_with_its_reports(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "[a.wait() for a in [agent('go', name=n) for n in 'ab']]", "wait": 0.5},
                "waits",
                "ok",
            ],
            "a": ["report of a"],
            "b": [slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "waits" in texts(s) and sup.sessions["a"].status == "done")
    await asyncio.sleep(1.2)  # longer than the time after which other news counts as dropped
    s.proc.kill()
    ui.send("user", text="how far are you?")
    await until(lambda: "ok" in texts(s))
    assert log(s).count("[agent a done]\\nreport of a") == 1


async def test_a_report_that_was_read_does_not_count_for_the_next_one(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    kid = sup.new("kid", "x", "main")
    for text in ("first\nand more", "second"):
        sup._tell_later(s, kid, status="done", report=text)
    sup.on_message(
        s,
        {
            "message": {
                "role": "user",
                "content": "hello\n[agent kid done]\nfirst\nand more\nhow far are you?",
            },
            "news": [s.pending[0].id],
        },
    )
    assert [p.kw["report"] for p in s.pending if p.op == "agent"] == ["second"]
    sup._tell_later(s, kid, status="done", report="third")
    sup.on_forget(s, {"ids": [s.pending[-1].id]})
    assert [p.kw["report"] for p in s.pending if p.op == "agent"] == ["second"]


@pytest.mark.parametrize("who", ["main", "you"])  # gives it new work
async def test_wait_brings_one_report_and_leaves_the_one_before_it(start, who):  # noqa: F811
    end = asyncio.Event()
    code = "a.tell('also check the docs'); " * (who == "main") + "print('GOT', a.wait(20))"
    sup = await start(
        {
            "main": [
                {"python": "a = agent('find the bug', name='kid')"},
                after(end, {"python": code, "wait": 40}),
                "end",
            ],
            "kid": ["the bug is in line 7", "the docs are fine"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done")
    if who == "you":
        ui.send("user", session="kid", text="also check the docs")
        await until(
            lambda: "the docs are fine" in texts(sup.sessions["kid"]) and sup.sessions["kid"].status == "done"
        )
    await asyncio.sleep(0.3)
    end.set()
    await until(lambda: "end" in texts(s))
    assert "GOT the docs are fine" in log(s) and log(s).count("[agent kid done]\\nthe bug is in line 7") == 1
    assert log(s).count("the docs are fine") == 1


@pytest.mark.parametrize("how", ["stop", "stop later", "timeout", "caught", "printed", "failed"])
async def test_reports_that_a_cell_had_when_its_wait_was_broken_off(start, how):  # noqa: F811
    """The agent sees each once, unless the cell went on and did what it wanted with them."""
    code = (
        "team = [agent('x', name=n) for n in 'ab']\nlimit = {'a': None, 'b': 0.5}\n"
        + {
            "failed": "[a.wait() for a in team]",
            "stop": "[a.wait() for a in team]",
            "stop later": "import time\nr = team[0].wait()\nwhile True: time.sleep(0.1)",
            "timeout": "[a.wait(limit[a.name]) for a in team]",
            "printed": "for a in team: print(a.wait(limit[a.name]))",
            "caught": "try: [a.wait(limit[a.name]) for a in team]\nexcept TimeoutError: print('only', team[0].report)",
        }[how]
    )
    had = asyncio.Event()

    async def breaks():
        await had.wait()
        raise RuntimeError("no credit")

    sup = await start(
        {
            "main": [{"python": code, "wait": 60}, "so?", "x", "x"],
            "a": ["report of a"],
            "b": [lambda body: breaks() if how == "failed" else slow(60, "never")(body)],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in sup.sessions and sup.sessions["a"].status == "done")
    await asyncio.sleep(0.3)  # now the cell has it
    had.set()
    if "stop" in how:
        ui.send("stop", session="main")
        await until(lambda: s.status == "idle")  # the other one still works
        ui.send("user", text="how far are they?")
    await until(lambda: "so?" in texts(s))
    ui.send("user", text="and now?")  # with what there is to tell
    await until(lambda: "x" in texts(s) and "and now?" in log(s))
    assert log(s).count("report of a") == 1, log(s)
    assert how != "failed" or "agent b failed: " in log(s) and "no credit" in log(s)


async def test_a_short_report_is_not_taken_for_printed(start):  # noqa: F811
    """2 is also in the error of the cell."""
    code = "team = [agent('x', name=n) for n in 'ab']\n[a.wait(2) for a in team]"
    sup = await start(
        {"main": [{"python": code, "wait": 60}, "so?", "x"], "a": ["2"], "b": [slow(60, "never")]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "[agent a done]\\n2" in log(s))


async def test_the_end_of_a_cell_is_told_also_if_describe_fails_on_its_reports(start):  # noqa: F811
    wrong = "edit(me.copy_of('attention'), 'def describe(e):', 'def describe(e):\\n    if e.on == \"agent.done\": 1/0')"
    code = "team = [agent('x', name=n) for n in 'ab']\n[a.wait(2) for a in team]"
    sup = await start(
        {
            "main": [{"python": wrong}, {"python": code, "wait": 1}, *["x"] * 5],
            "a": ["report of a"],
            "b": [slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ended with exit 1]" in log(s))


async def test_a_message_to_an_agent_that_you_wait_for_beside(start):  # noqa: F811
    """wait() brings the report, so it does not come as a message, too."""
    sup = await start({"main": ["x"] * 20, "kid": ["zero", *[slow(0.4, f"REP-{i}-E") for i in range(9)]]})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "import time\na = agent('x', name='kid'); a.wait(9)")
    code = "a.tell('one'); j = bg(lambda: a.wait(9)); time.sleep(.15); a.tell('two'); out.append(j.wait()); time.sleep(.3)"
    got = await cell(ui, s, f"out = []\nfor i in range(3):\n    {code}\nout", 30)
    await asyncio.sleep(1)
    assert (found := re.findall(r"REP-\d-E", got)) == [f"REP-{i}-E" for i in range(6)] and not [
        x for x in found if x in log(s)
    ]


async def test_an_answer_to_the_parent_wakes_it_also_after_you_wrote_to_the_agent(start):  # noqa: F811
    end = asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "agent('x', name='kid')"},
                "started",
                "got one",
                {"python": "me.agents['kid'].tell('count the files')"},
                "asked it",
                "got it",
            ],
            "kid": ["first", after(end, "you are welcome"), "7 files", "7 files"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "got one" in texts(s) and s.status == "idle")
    ui.send("user", session="kid", text="thank you")
    await until(lambda: sup.sessions["kid"].status == "working")
    ui.send("user", text="how many files are there?")
    await until(lambda: "asked it" in texts(s) and s.status == "idle")
    end.set()
    await until(lambda: "got it" in texts(s))


async def test_a_folder_that_is_not_there(start):  # noqa: F811
    sup = await start({"main": [{"python": "agent('look at it', name='kid', cwd='srcs')"}, *["x"] * 3]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "failed]" in log(s))
    assert "/srcs" in log(s).partition("failed]")[2]


async def test_an_agent_you_look_into_does_not_seem_to_work_to_a_new_process(start):  # noqa: F811
    sup = await start({"kid": ["one"]})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "agent('x', name='kid').wait(9)")
    await sup.end(sup.sessions["kid"], "asleep")
    s.proc.kill()
    ui.send("python", session="kid", text="1 + 1", quiet=True)  # it wakes up at the same time
    await until(lambda: len(ui.of("ready")) == 4)
    assert await cell(ui, s, "me.agents['kid'].status, me.agents['kid'].running") == "('done', False)"


async def test_a_look_into_an_agent_that_was_stopped_at_work(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "agent('go', name='kid')"}, "ok"], "kid": [slow(60, "never"), "ok"]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: "ok" in texts(s) and not sup.sessions["kid"].pending
    )  # else its task still waits for it
    await ui.ask("agent.stop", session="kid")
    assert await cell(ui, sup.sessions["kid"], "1 + 1") == "2"
    await until(lambda: sup.sessions["kid"].status == "stopped")  # it does not seem to work
    assert await cell(ui, s, "me.agents['kid'].status, me.agents['kid'].running") == "('stopped', False)"


async def test_many_are_stopped_at_once(start):  # noqa: F811
    hold = {"bash": "trap '' TERM; sleep 60 & wait; wait", "wait": 60}  # takes half a second to stop
    sup = await start(
        {
            "main": [{"python": "agent('go', name='mid')"}, "ok"],
            "mid": [{"python": "[agent('go', name=n) for n in 'abcdefgh']"}, "waits"],
            **{n: [hold] for n in "abcdefgh"},
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            len(
                [
                    x
                    for x in sup.sessions.values()
                    if x.name in "abcdefgh" and any(b["kind"] == "tool" for b in x.blocks.values())
                ]
            )
            == 8
        )
    )
    await asyncio.sleep(0.3)
    began = time.time()
    await ui.ask("stop", session="main", all=True)
    assert time.time() - began < 4 and {x.status for x in sup.sessions.values() if x.parent} == {"stopped"}
    await asyncio.sleep(0.5)
    assert texts(s) == [None, "ok"]  # you did it, so there is nothing to say


async def test_a_stop_that_was_begun_is_finished(start):  # noqa: F811
    sup = await start({"kid": [{"bash": "trap '' TERM; sleep 60 & wait; wait", "wait": 60}]})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "k = agent('go', name='kid')")
    kid = sup.sessions["kid"]
    await until(lambda: any(b["kind"] == "tool" for b in kid.blocks.values()))
    await asyncio.sleep(0.3)
    ui.send("python", text="k.stop()", quiet=True)
    await until(lambda: kid.closing == "stopped")
    s.proc.kill()  # the one that asked for it is gone
    await until(lambda: kid.status == "stopped", 5)


async def test_a_look_into_an_agent_with_news_does_not_repeat_its_report(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='kid')"}, "ok"],
            "kid": [{"python": "agent('go', name='low').wait()"}, "report"],
            "low": ["x", "y"],
        },
        idleAgentSeconds=0.3,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "[agent kid done]" in log(s)
            and sup.sessions["kid"].closing == sup.sessions["low"].closing == "asleep"
        )
    )
    ui.send("user", session="low", text="more")
    kid = sup.sessions["kid"]
    await until(
        lambda: len(kid.starts) == 2 and kid.status in ("done", "idle") and kid.proc.returncode is None
    )  # it is there to hear of that
    await asyncio.sleep(1)
    assert kid.status == "done" and log(s).count("[agent kid done]") == 1


async def test_stop_all_while_it_starts_agents(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "for i in range(12): agent('x', name=f'k{i}')", "wait": 30}, "ok"],
            **{f"k{i}": [slow(60, "never")] for i in range(12)},
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: len(sup.sessions) > 2)
    await ui.ask("stop", session="main", all=True)
    await asyncio.sleep(0.5)
    assert not [(x.name, x.status) for x in sup.sessions.values() if x.parent and x.at_work]


async def test_a_new_agent_whose_process_died_at_the_start_is_still_a_copy(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "f = me.folder / 'kit.py'; f.write_text(f.read_text() + '\\ndef mine(): return 77\\n')\nsecret = 5"
                },
                "ready",
            ],
            "kid": ["ok"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="remember the word walnut")
    await until(lambda: "ready" in texts(s) and s.status == "idle")
    assert await cell(ui, s, "mine()") == "77"
    begin = sup._process

    async def dies(kid, *args):  # before it can say that it is ready
        sup._process = begin
        reader = await begin(kid, *args)
        kid.proc.kill()
        return reader

    sup._process = dies
    ui.send("python", session="main", text="k = agent('go', name='kid', fork=True)", quiet=True)
    await until(
        lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done"
    )  # in another process, by itself
    kid = sup.sessions["kid"]
    assert await cell(ui, kid, "mine()") == "77"
    assert "walnut" in log(kid)


async def test_an_agent_that_was_stopped_before_it_began_knows_its_task(start):  # noqa: F811
    seen = []
    sup = await start(
        {"a": [slow(60, "never")], "b": [lambda b: seen.append(str(b["messages"])) or "ok"] * 2}, maxAgents=1
    )
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "a, b = agent('x', name='a'), agent('the-task', name='b')")
    await cell(ui, s, "b.stop(); a.stop()")
    ui.send("user", session="b", text="go-on")
    await until(
        lambda: "go-on" in str(seen) and sup.sessions["b"].status == "done"
    )  # with the first step or, on a busy machine, the next
    assert seen[-1].count("the-task") == seen[-1].count("go-on") == 1


async def test_a_copy_has_the_functions_of_all_cells_and_the_plugins(start):  # noqa: F811
    more = "from lane.api import hook\n@hook('shell')\ndef more(script): return script + '; echo more'\n"
    code = "def check(x): return x + 1\nn, late = 3, make()\nprint(agent('use check', name='kid', fork=True).wait(9))"
    sup = await start(
        {
            "main": [
                {
                    "python": f"double = lambda x: 2 * x\ndef make(): return lambda: 1\nwrite(me.folder / 'plugins/more.py', {more!r})"
                },
                {"python": code, "wait": 20},
                "end",
            ],
            "kid": [{"python": "print('GOT', n, check(1), double(4), bash('echo 1').lines)"}, "report"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    assert "GOT 3 2 8 ['1', 'more']" in log(sup.sessions["kid"]) and "could not come along: late]" in log(
        sup.sessions["kid"]
    )


async def test_an_agent_that_failed_does_not_turn_to_done(start):  # noqa: F811
    def bad(body):
        raise RuntimeError("no key")

    sup = await start({"kid": [bad]})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "agent('x', name='kid')")
    kid = sup.sessions["kid"]
    await until(lambda: kid.status == "failed")
    kid.proc.kill()
    await until(lambda: len([m for m in ui.of("ready") if m["session"] == "kid"]) == 2)
    assert kid.status == "failed" and "[agent kid failed]\nno key" in "\n".join(
        m["content"] for m in map(json.loads, open(s.dir / "messages.jsonl"))
    )


async def test_what_you_wrote_reaches_a_sleeping_parent(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='kid')"}, "ok"],
            "kid": [{"python": "agent('go', name='low').wait()"}, "report", "fine"],
            "low": ["x", "y"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "[agent kid done]" in log(s))
    kid = sup.sessions["kid"]
    await sup.end(kid, "asleep")
    ui.send("user", session="low", text="use the blue one")
    await until(
        lambda: sup.sessions["low"].report == "y" and kid.closing is None and kid.status in ("idle", "done")
    )
    ui.send("user", session="kid", text="what did I say to low?")
    await until(lambda: "fine" in texts(kid))
    assert "use the blue one" in log(kid)


# -- going on after lane was ended ---------------------------------------------------------------------------------------


async def test_agents_and_their_reports_come_back(start):  # noqa: F811
    team = "team = [agent('go', name=n, tags=['t'], model='cheap', cwd='sub') for n in ('early', 'late')]\nprint(agent('go', name='read').wait(9))"
    sup = await start(
        {
            "main": [{"python": team}, "started"],
            "read": ["known"],
            "early": [{"python": "agent('go', name='below').wait(9)"}, "report of early"],
            "late": [slow(60, "never")],
        }
    )
    (sup.root / "sub").mkdir()
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "started" in texts(s)
            and sup.sessions["early"].status == "done"
            and sup.sessions["late"].status == "working"
        )
    )
    await until(
        lambda: "report of early" in (f := s.dir / "unread.json").read_text() and "known" not in f.read_text()
    )
    ui.send("user", session="late", text="also this")
    await until(lambda: any(b["text"] == "also this" for b in sup.sessions["late"].unread))
    worked = time.time() - sup.sessions["late"].began
    await sup.close()
    sup = await start(
        {"main": ["ok"], "early": [lambda b: "again " + news(b)[-5:]], "late": ["finished now"]}
    )
    s, ui = sup.new(resume=True), await Ui.open(sup)
    assert {
        x.name: (x.status, x.parent, x.root.name, x.model) for x in sup.sessions.values() if x.parent
    } == {
        "read": ("done", "main", "project", s.model),
        "early": ("done", "main", "sub", "cheap"),
        "late": ("failed", "main", "sub", "cheap"),
        "below": ("done", "early", "sub", "cheap"),
    }
    assert not [x for x in sup.sessions.values() if x.parent and x.proc]  # they sleep
    assert worked <= sup.sessions["late"].ended - sup.sessions["late"].began < worked + 5
    late = sup.sessions["late"]  # its call ended with lane, so it may just have read that
    assert [b["text"] for b in late.unread] == ["also this"] * ("also this" not in log(late))
    await until(lambda: any(m["session"] == "main" for m in ui.of("ready")))
    await asyncio.sleep(1)  # longer than the time after which other news counts as dropped
    s.proc.kill()
    ui.send("user", text="how far are you?")
    await until(
        lambda: "ok" in texts(s) and not s.pending
    )  # on a busy machine the news may come just after the answer
    said = log(s).rpartition("started")[2]
    assert (
        "variables" in said
        and "[agent early done]\\nreport of early" in said
        and "[agent late failed]\\nlane was ended" in said
        and "agent read" not in said
    )
    said = await cell(
        ui,
        s,
        "[a.tell('go on') for a in me.agents.tagged('t')]; [me.agents[n].wait(9) for n in ('early', 'late')]",
    )
    assert said.startswith(
        "['again go on', 'finished now"
    )  # late may read what the user wrote in a turn of its own


async def test_waiting_agents_come_back(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "team = [agent(f'part {n}', name=n) for n in 'abc']"}, "started"],
            "a": [slow(60, "never")],
        },
        maxAgents=1,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and sup.sessions["a"].status == "working")
    assert [sup.sessions[n].status for n in "bc"] == ["waiting"] * 2
    await sup.close()
    sup = await start({"main": ["ok"]}, maxAgents=1)
    s, ui = sup.new(resume=True), await Ui.open(sup)
    ui.send("user", text="how far are you?")
    await until(lambda: "ok" in texts(s))
    said = log(s).rpartition("started")[2]
    assert {n for n in "abc" if f"agent {n} failed" in said} == set("abc"), [*sup.sessions]


async def test_work_you_gave_an_agent_counts_as_stopped(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='kid').wait(9)"}, "started"],
            "kid": ["old report", slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and s.status == "idle")
    kid = sup.sessions["kid"]
    await sup.end(kid, "asleep")
    ui.send("user", session="kid", text="also fix the docs")
    await until(lambda: kid.status == "working" and "also fix the docs" in log(kid))
    await sup.close()
    sup = await start()
    sup.new(resume=True)
    assert (sup.sessions["kid"].status, sup.sessions["kid"].report) != ("done", "old report")


async def test_a_report_you_waited_for_does_not_come_again_after_c(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "print(agent('x', name='kid').wait(9))", "wait": 20}, "answer"],
            "kid": ["report-of-kid"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "answer" in texts(s) and s.status == "idle")
    await sup.close()  # as `lane run` does after its answer
    sup = await start({"main": ["second"]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    ui.send("user", text="more")
    await until(lambda: "second" in texts(s))
    assert log(s).count("report-of-kid") == 1, log(s)[-900:]


# -- worktrees -------------------------------------------------------------------------------------------------------------


def git(root, *a):
    return subprocess.run(
        ["git", "-c", "user.name=x", "-c", "user.email=x@x", *a],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize("sub", ["", "app"])  # the project may be a folder in the repository
def test_worktrees(lane, tmp_path, sub):
    root = tmp_path / sub
    (
        root.mkdir(exist_ok=True),
        (root / "a.py").write_text("x = 1\n"),
        (tmp_path / ".gitignore").write_text(".lane\n"),
    )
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
    assert (
        s.py("me.agents.clear(); b = agent('x', name='fix', worktree=True); b.root != a.root") == "True"
    )  # another run
    git(tmp_path, "worktree", "remove", "--force", git(tree, "rev-parse", "--show-toplevel"))
    s.py("me.agents.clear(); agent('x', name='fix', worktree=True)")
    assert git(tmp_path, "branch", "--contains", work)
    assert "no diff: " in s.py("a.root = '/'; a.diff()")
    s.handlers["spawn"] = lambda m: {"error": "no model 'typo'"}
    assert "typo" in s.py("agent('x', fork=True, model='typo')") and not list(s.dir.glob("fork/*"))
    assert (
        s.py(
            "from lane.live import agents; [agents._name('', n) for n in ('Überprüfung der Größen', 'Jürgen Müller', '--')]"
        )
        == "['Uberprufung-der-Grossen', 'Jurgen-Muller', 'agent']"
    )  # as the supervisor calls them
    (
        git(tmp_path, "config", "filter.full.smudge", "false"),
        git(tmp_path, "config", "filter.full.required", "true"),
        (tmp_path / ".git/info/attributes").write_text("*.py filter=full\n"),
    )
    assert "no worktree" in s.py("agent('x', name='wrong', worktree=True)") and "wrong" not in git(
        tmp_path, "branch"
    ) + git(tmp_path, "worktree", "list")  # as on a full disk
    (tmp_path / ".git/info/attributes").unlink()
    assert "typo" in s.py("agent('x', name='wrong', worktree=True, model='typo')") and "wrong" not in git(
        tmp_path, "branch"
    ) + git(tmp_path, "worktree", "list")


async def test_an_agent_that_starts_slowly_does_not_give_its_old_report_again(start):  # noqa: F811
    sup = await start({"main": [{"python": "print(agent('go', name='kid').wait(9))"}, "s1"], "kid": ["old"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "s1" in texts(s) and sup.sessions["kid"].reported)
    kid = sup.sessions["kid"]
    before = kid.told
    sup.post(kid, "message", "again", sender="main", text="again")
    kid.reported, kid.status = None, "idle"
    for _ in range(
        5
    ):  # the pings from while it was starting, all answered in the moment in which it gets the message
        sup.on_pong(
            kid,
            {
                "busy": False,
                "jobs": [],
                "ended": [],
                "timers": 0,
                "waiting": 0,
                "heard": before,
                "waking": False,
                "unread": [],
            },
        )
    assert kid.pending and not kid.reported


# -- agents that write to each other ---------------------------------------------------------------------------------


async def test_a_question_reaches_an_agent_that_waits(start):  # noqa: F811
    """It arrived with the report, when it was too late to answer."""
    over = asyncio.Event()
    sup = await start(
        {
            "main": [
                {
                    "python": "[a.wait() for a in [agent('y', name='other'), agent('x', name='kid')]]",
                    "wait": 60,
                },
                {"python": "me.agents['kid'].tell('blue')"},
                "answered",
                "all reports are here",
            ],
            "other": [after(over, "other")],
            "kid": [{"python": "me.parent.tell('which colour?')"}, "asked", "it is blue"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "answered" in texts(s))
    assert sup.sessions["other"].status == "working"
    over.set()
    await until(lambda: "all reports are here" in texts(s), 20)
    said = log(s)
    assert said.index("which colour?") < said.index("'it is blue'") and "'other'" in said


async def test_what_was_unread_before_wait_reaches_it_too(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "a = agent('x', name='kid'); time.sleep(3); a.wait()", "wait": 60},
                "fine",
                "fine",
            ],
            "kid": [
                {"python": "me.parent.tell('early')"},
                {"python": "import time; time.sleep(6)", "wait": 30},
                "kid done",
            ],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "import time")
    ui.send("user", text="go")
    await until(lambda: "[message from kid]" in log(s), 9)
    assert "in the background as" in log(s) and "kid done" not in log(s)
    await until(lambda: "kid done" in log(s) and s.status == "idle", 20)


async def test_every_agent_finds_every_other_by_name(start):  # noqa: F811
    long = "r" * 5000
    sup = await start({"main": ["ok"] * 9, "a": ["a done"] * 5, "b": [long, "b again"], "c": ["c done"] * 5})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "[x.wait(9) for x in [agent('x', name='a'), agent('y', name='b', tags=['t'])]]", 20)
    a, b = sup.sessions["a"], sup.sessions["b"]
    await cell(ui, a, "agent('z', name='c').wait(9)", 20)
    assert (
        await cell(
            ui,
            a,
            "b = me.agents['b']; b.status, b.running, len(b.report), b.tags, [x.name for x in me.agents]",
        )
        == "('done', False, 5000, ['t'], ['c'])"
    )
    assert await cell(ui, sup.sessions["c"], "me.agents['b'].tell('hello from c')") == "'sent'"
    await until(lambda: "[message from c]\\nhello from c" in log(b) and "b again" in texts(b))
    assert "no agent 'zed'; there are main, a, b, c" in await cell(ui, a, "me.agents['zed']")
    for x in "me.parent", "me.agents['b']":
        assert "does not report to you" in await cell(ui, a, f"{x}.wait()", 5)
    assert await cell(ui, a, "me.parent.status, me.parent.running") == "('idle', False)"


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


async def test_any_json_and_more_work_after_a_question(start):  # noqa: F811
    gate, heard = asyncio.Event(), []
    sup = await start(
        {
            "main": [{"python": "a = agent('R', name='a', returns={})"}, "started"] + ["noted"] * 5,
            "a": [lambda b: heard.append(news(b)) or "1", after(gate, "Because."), "Two, I think.", "2"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "noted" in texts(s) and s.status == "idle")
    ui.send("user", session="a", text="why?")
    await until(lambda: sup.sessions["a"].status == "working")
    await cell(ui, s, "a.tell('count again')")
    gate.set()  # it has told you, but its parent waits for a value
    await until(lambda: sup.sessions["a"].status == "done")
    assert "JSON" in heard[0] and await cell(ui, s, "a.report") == "2"


async def test_a_parent_whose_turn_failed_is_woken_once_when_the_others_have_failed(start):  # noqa: F811
    def refused(event):
        async def step():
            await event.wait()
            raise RuntimeError("no credit")

        return lambda body: step()

    first, second, third, seen = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
    now = asyncio.Event()
    now.set()
    sup = await start(
        {
            "main": [
                {"python": "team = [agent('go', name=n) for n in 'abc']"},
                "started",
                refused(now),
                lambda b: seen.append(news(b)) or "ok",
            ],
            "a": [refused(first)],
            "b": [refused(second)],
            "c": [refused(third)],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and s.status == "idle")
    first.set()
    await until(lambda: s.failed)
    second.set()
    await until(lambda: sup.sessions["b"].status == "failed")
    await asyncio.sleep(0.5)
    assert s.failed and s.status == "idle" and not seen
    third.set()
    await until(lambda: seen)
    await asyncio.sleep(0.5)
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
except RuntimeError as e: print(e)
print(schema_error(Bug))"""
    code = (
        "def schema_error(t):\n    try: agent('x', returns=print)\n    except Exception as e: return type(e).__name__\n"
        + code
    )
    good = 'Here it is:\n```json\n[{"file": "x.py", "line": 41}]\n```'
    heard = []
    sup = await start(
        {
            "main": [{"python": code}, "main done"],
            "a": [
                lambda b: heard.append(news(b)) or "It has one bug.",
                lambda b: heard.append(news(b)) or good,
            ],
            "b": ["many"] * 3,
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "main done" in texts(s))
    assert (
        "Review it" in heard[0]
        and '"line": {"type": "integer"}' in heard[0]
        and "does not fit the schema" in heard[1]
    )
    out = log(s)
    assert "42\\n" in out and "agent b failed: its answer does not fit" in out and "many" in out
    assert json.loads(sup.sessions["a"].report) == [{"file": "x.py", "line": 41}]
    ui.send("user", session="a", text="why?")  # your own question needs no form
    await until(lambda: sup.sessions["a"].status == "done" and "why?" in log(sup.sessions["a"]))
    assert sup.sessions["a"].unfit == 0
    assert "41" in await cell(
        ui, s, "a.report[0]['line'], me.agents['a'].report"
    )  # and leaves the value as it was
    await sup.close()
    sup = await start()
    s, ui = sup.new(resume=True), await Ui.open(sup)
    assert await cell(ui, s, "me.agents['a'].report[0]['line']") == "41"


async def test_new_work_before_the_report_has_come(start):  # noqa: F811
    """What it said before is not lost, also if you wait for what it says next."""
    sup = await start(
        {
            "main": [
                {
                    "python": "from lane.live import state\nimport threading\ngo = threading.Event()\nloop.on('agent.done', lambda e: go.wait(5))\n"
                    "a = agent('x', name='kid')\nwhile a.running: pass\na.tell('more')\ngo.set()\nprint('GOT', a.wait(9))",
                    "wait": 30,
                },
                "end",
            ],
            "kid": ["first", "second"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    assert "GOT second" in log(s) and "[agent kid done]\\nfirst" in log(s)


# -- an agent and those below it -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["its agent reports", "you stop its agent"])
async def test_a_leader_whose_turn_failed_is_not_through_while_its_agents_work(start, how):  # noqa: F811
    def bad(body):
        raise RuntimeError("no credit")

    end = asyncio.Event()
    sup = await start(
        {
            "lead": [{"python": "agent('go', name='low')"}, bad, "all is well"],
            "low": [after(end, "report of low")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "agent('go', name='lead')")
    await until(lambda: "lead" in sup.sessions and "error" in sup.sessions["lead"].public())
    lead = sup.sessions["lead"]
    now = lead.public()
    assert (now["status"], now["error"], now["rests"]) == ("background", "no credit", False)
    await until(lambda: s.public()["status"] == "background")
    await asyncio.sleep(0.4)
    assert "[agent lead" not in log(s)
    if how == "its agent reports":
        end.set()
    else:
        await ui.ask("agent.stop", session="low")
    await until(lambda: "[agent lead done]\\nall is well" in log(s))
    assert ("report of low" if how == "its agent reports" else "[agent low stopped]") in log(
        lead
    ) and "error" not in lead.public()


async def test_names_that_others_have_get_one_number(start):  # noqa: F811
    sup = await start()
    s, other, ui = sup.new(), sup.new("other"), await Ui.open(sup)
    names = [await cell(ui, x, "agent('go', name='kid').name") for x in (s, other, s, s)]
    assert names == ["'kid'", "'kid-2'", "'kid-3'", "'kid-4'"]
    assert await cell(ui, s, "agent('go', name='user').name") == "'user-2'"  # tell('user') is you


async def test_one_message_to_many_is_told_once(start):  # noqa: F811
    sup, text = await start(), "Use the new parser, " * 20
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "for n in 'abc': agent('go', name=n).wait(9)")
    for n in "abc":
        ui.send("user", session=n, text=text)
    await until(
        lambda: all(text in texts(sup.sessions[n], "user") and sup.sessions[n].reported for n in "abc")
    )
    ui.send("user", session="main", text="what did I say?")
    await until(lambda: "what did I say?" in log(s))
    said = next(
        m["content"]
        for m in map(json.loads, log(s).splitlines())
        if "what did I say?" in m.get("content", "")
    )
    assert said.count(text) == 1
    names = re.search(r"your agents (.*?): Use", said)[1]
    assert sorted(names.split(", ")) == ["a", "b", "c"]


async def test_another_agent_is_found_in_every_way(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='ann'); b = agent('y', name='bob')"}, "ok"],
            "ann": ["hi"],
            "bob": ["hi"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: len(sup.sessions) == 3 and all(x.rests for x in sup.sessions.values()))
    ann = sup.sessions["ann"]
    assert (
        await cell(
            ui,
            ann,
            "[me.agents['bob'].name, me.agents.get('bob').name, 'bob' in me.agents, me.agents['bob'] in me.agents]",
        )
        == "['bob', 'bob', True, True]"
    )
    assert (
        await cell(ui, ann, "[me.agents.get('zoe'), 'zoe' in me.agents, [a.name for a in me.agents]]")
        == "[None, False, []]"
    )
    assert await cell(ui, s, "[x in me.agents for x in (a, b, 'ann', 'zoe')]") == "[True, True, True, False]"


async def test_an_agent_with_new_work_was_not_done_when_lane_ended(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('go', name='kid').wait(9)"}, "started"],
            "kid": ["first", slow(60, "never")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s) and s.status == "idle")
    ui.send("user", session="kid", text="and now this")
    await until(lambda: sup.sessions["kid"].status == "working")
    await sup.close()
    sup = await start({})
    sup.new(resume=True)
    assert sup.sessions["kid"].status == "failed"


async def test_a_report_too_long_for_a_message_says_where_the_rest_is(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "agent('go', name='a')"}, "started", "read"], "a": ["x" * 130_000 + "THE END"]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "read" in texts(s), 15)
    assert "THE END" not in log(s) and "me.agents['a'].report" in log(s)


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


@pytest.mark.parametrize("who", ["parent", "kid"])
@pytest.mark.parametrize("when", ["in the same turn", "later"])
async def test_a_question_to_a_lead_keeps_back_no_report(start, who, when):  # noqa: F811
    """It had reported, and was asked something while one of its agents had new work: what it said to that reached nobody."""
    gate, answered = asyncio.Event(), asyncio.Event()

    def busy(body):
        step = lead(body)
        if when == "later" or step == "I have answered.":
            answered.set()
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
    await until(lambda: "heard" in texts(s), 20)
    assert log(s).count("all wrong") == 1 and await cell(ui, s, "x.report") == "'all wrong'"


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
    sup = await start(
        {
            "main": ["hello"],
            "lead": [{"python": "agent('look', name='kid')"}, "I wait.", "Blue.", "the end"],
            "kid": [{"python": "print('it said', me.parent.ask('which colour?').wait())"}, "done"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "x = agent('lead', name='lead')")
    await until(lambda: sup.sessions["lead"].status == "done", 20)
    assert "it said Blue." in log(sup.sessions["kid"])


async def test_a_report_that_answers_is_read_once(start):  # noqa: F811
    report, seen = "r" * 3000 + " the end", []
    sup = await start(
        {
            "main": [
                {"python": "a = agent('x', name='a'); q = a.ask('how far?')"},
                "asked",
                lambda b: seen.append(news(b)) or "heard",
                {
                    "python": "b = agent('x', name='b', returns=list[int]); sum(b.ask('how far?').wait())",
                    "wait": 60,
                },
                lambda b: seen.append(news(b)) or "got it",
                "twice",
            ],
            "a": [slow(0.5, report)],
            "b": [slow(0.5, "[1, 2]")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "heard" in texts(s) and s.status == "idle", 20)
    assert seen[0].count("the end") == 1 and report in seen[0] and "ask-a finished" in seen[0]
    ui.send("user", text="and b")
    await until(lambda: "got it" in texts(s), 20)
    await asyncio.sleep(0.5)
    assert seen[1] == "3" and "twice" not in texts(s)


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


async def test_an_agent_that_waits_for_others_is_working_for_everybody(start):  # noqa: F811
    never = asyncio.Event()
    sup = await start({"kid": [after(never, "")], "low": ["I wait"], "top": ["I wait"]})
    s, ui = sup.new(), await Ui.open(sup)
    await cell(ui, s, "low = agent('x', name='low', agents=[agent('x', name='kid')])")
    await until(lambda: sup.sessions["low"].status == "idle")
    await cell(ui, s, "top = agent('x', name='top', agents=[low])")
    await until(lambda: sup.sessions["top"].status == "idle")
    look = "[me.agents[n].status for n in ('main', 'top', 'low', 'kid')]"
    for x in s, sup.sessions["top"], sup.sessions["kid"]:
        assert await cell(ui, x, look) == "['working', 'working', 'working', 'working']"


async def test_a_copy_that_leads_knows_its_agents(start):  # noqa: F811
    never = asyncio.Event()
    code = "team = {n: agent('x', name=n) for n in 'ab'}; agent('lead them', name='lead', fork=me, agents=team.values())"
    sup = await start(
        {"main": [{"python": code}, "ok"], **{n: [after(never, "")] for n in "ab"}, "lead": ["I wait"]}
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "lead" in sup.sessions and "I wait" in texts(sup.sessions["lead"]), 20)
    its = sup.sessions["lead"]
    assert "these agents report to you now: a, b" in log(its) and "could not come along" not in log(its)
    assert (
        await cell(ui, its, "team['a'] is me.agents['a'] and team['a'].mine, len(me.agents)") == "(True, 2)"
    )


async def test_what_you_stop_lets_nothing_begin_that_has_waited(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "agent('x', name='quick'); agent('y', name='slow')"},
                "both run",
                "I read it",
            ],
            "quick": ["found nothing"],
            "slow": [{"bash": "sleep 40"}],
        }
    )
    main = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "slow" in sup.sessions
            and sup.sessions["quick"].reported
            and sup.sessions["slow"].busy
            and "both run" in texts(main)
        )
    )
    await ui.ask("agent.stop", session="slow")
    await asyncio.sleep(0.7)
    assert texts(main)[-1] == "both run"
    ui.send("user", text="and now")
    await until(lambda: texts(main)[-1] == "I read it")
    assert "found nothing" in log(main) and "[agent slow stopped]" in log(main)


async def test_an_agent_reads_who_has_started_it_anew(start):  # noqa: F811
    sup = await start({"main": ["ok", "again"]})
    main = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: main.rests and texts(main)[-1:] == ["ok"])
    ui.send("restart")
    await until(lambda: main.status == "starting")
    ui.send("user", text="go on")
    await until(lambda: texts(main)[-1] == "again")
    assert "is a new one (/restart by the user)" in log(main)


async def test_who_works_below_one_that_has_failed_ends_with_the_lead(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('x', name='lead')"}, "ok"],
            "lead": [{"python": "agent('y', name='mid')"}, "I wait"],
            "mid": [{"python": "agent('z', name='low')"}, {"bash": "sleep 30"}],
            "low": [{"bash": "sleep 40"}],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "low" in sup.sessions and sup.sessions["low"].busy)
    await sup.end(sup.sessions["mid"], "asleep")
    await ui.ask("agent.stop", session="lead")
    assert sup.sessions["low"].status == "stopped" and not sup.sessions["low"].running
    assert sup.sessions["lead"].report.startswith("stopped by the user with its 2 agents")


async def test_a_lead_hears_the_next_report_after_lane_goes_on(start):  # noqa: F811
    """Its agent had answered what the lead told it, which the lead has not read when lane ends. What the agent answers to the next message is
    the answer to that, and the lead does not wait for another one."""
    sup = await start(
        {
            "main": [
                {"python": "agent('t', name='kid')"},
                "started",
                {"python": "me.agents['kid'].tell('more'); import time; time.sleep(60)"},
            ],
            "kid": ["first", "second"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].report == "second")
    await sup.close()
    sup = await start(
        {"main": [{"python": "me.agents['kid'].tell('again')"}, "told", "read it"], "kid": ["third"]}
    )
    s, ui = sup.new(resume=True), await Ui.open(sup)
    ui.send("user", text="go on")
    await until(lambda: "read it" in texts(s) and s.status == "idle" and s.rests)
    assert [log(s).count(f"[agent kid done]\\n{x}") for x in ("second", "third")] == [1, 1]
