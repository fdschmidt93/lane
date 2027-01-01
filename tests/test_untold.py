"""What has ended is told once, also if the process that knew of it is gone before the agent has read it."""

import json
import os
import signal
import time

import pytest
from test_queue import WORK, working
from test_supervisor import Ui, start, texts, until  # noqa: F401

from lane.core import mother, procs


def read(s):
    return [
        str(json.loads(x).get("content")) for x in (s.dir / "messages.jsonl").read_text().splitlines()[1:]
    ]


async def anew(begin, sup, s, how, script):
    """The conversation in another process, after its last one was killed or lane had ended."""
    if how == "kill":
        os.kill(s.proc.pid, signal.SIGKILL)
        return sup, s, await Ui.open(sup)
    await sup.close()
    sup = await begin(script)
    sup.reopen()
    s, ui = sup.sessions["main"], await Ui.open(sup)
    ui.send("user", text="hello")
    return sup, s, ui


@pytest.mark.parametrize("how", ["kill", "quit"])
async def test_a_job_whose_result_only_a_cell_had(start, how):  # noqa: F811
    more = ["it has ended", "yes", "yes"]
    sup = await start(
        {
            "main": [
                {"python": "a, b = bg(bash, 'echo SHORT', name='a'), bg(bash, 'sleep 60', name='b')"},
                {"python": "open('has', 'w').write(a.wait()); b.wait()"},
                *more,
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: (sup.root / "has").exists() and (sup.root / "has").read_text())
    time.sleep(0.5)
    sup, s, ui = await anew(start, sup, s, how, {"main": more})
    await until(lambda: any("SHORT" in x for x in read(s)))
    assert str(read(s)).count("[shell a finished]") == 1


async def test_a_job_that_ends_while_its_agent_has_failed(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "bg(bash, 'until test -e go; do sleep 0.05; done; echo THEJOB', name='it')"},
                "I wait",
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "I wait" in texts(s))
    s.starts = [time.time()] * 9
    os.kill(s.proc.pid, signal.SIGKILL)
    await until(lambda: s.status == "failed")
    (sup.root / "go").touch()
    await until(lambda: not s.jobs)
    sup, s, ui = await anew(start, sup, s, "quit", {"main": ["yes", "yes"]})
    await until(lambda: any("THEJOB" in x for x in read(s)))
    assert "ended with the old one" not in str(read(s))


async def test_an_agent_without_an_answer_is_told_once(start):  # noqa: F811
    sup = await start({"main": [{"python": "agent('hm', name='mute')"}, "I wait", "ok"], "mute": [""]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s) and s.rests)
    for _ in range(2):
        old = s.proc
        ui.send("restart", session="main")
        await until(lambda: s.proc is not old and s.status == "idle" and s.rests)
        time.sleep(0.3)
    assert str(read(s)).count("[agent mute done, without an answer]") == 1


async def test_going_back_after_a_restart_says_what_has_ended_since(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "agent('look', name='kid'); bg(bash, 'sleep 0.3', name='it')"},
                "I wait for both",
                "one",
                "both",
            ],
            "kid": ["found it"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: s.rests and "agent kid done" in str(read(s)) and "shell it finished" in str(read(s)))
    old = s.proc
    ui.send("restart", session="main")
    await until(lambda: s.proc is not old and s.status == "idle")
    await ui.ask(
        "back",
        session="main",
        block=next(b["id"] for b in s.blocks.values() if b.get("md") == "I wait for both"),
    )
    says = read(s)[-1]
    assert "ended since: " in says and "job it (ok)" in says and "agent kid (done)" in says


async def test_going_back_does_not_forget_what_lane_has_ended(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "import time; bg(lambda: time.sleep(300), name='longcell')"}, "it runs", "fine"]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    for text, seen in ("go", "it runs"), ("more", "fine"):
        ui.send("user", text=text)
        await until(lambda: seen in texts(s))
    await sup.close()
    sup = await start({})
    sup.reopen()
    s, ui = sup.sessions["main"], await Ui.open(sup)
    await ui.ask(
        "back", session="main", block=next(b["id"] for b in s.blocks.values() if b.get("md") == "it runs")
    )
    sup, s, ui = await anew(start, sup, s, "quit", {})
    await until(lambda: "ended with the old one: longcell" in str(read(s)))


async def test_a_mother_that_hangs_holds_up_nobody(start, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mother, "PATIENCE", 1)
    sup = await start({"kid": [WORK]})
    sup.new()
    for name in ("a", "kid"):
        sup.new(name)
    await until(lambda: sup.mothers and all(x.status == "idle" for x in sup.sessions.values()))
    [task] = sup.mothers.values()
    pid = task.result().proc.pid
    ui = await Ui.open(sup)
    ui.send("user", session="kid", text="go")
    await working(sup.sessions["kid"])
    for p in [pid, *procs.below(pid)] if hasattr(procs, "below_pid") else [pid]:
        os.kill(p, signal.SIGSTOP)
    b = sup.new("b")
    await until(lambda: b.status == "idle")
    assert sup.sessions["kid"].status == "working"
    began = time.time()
    await sup.close()
    assert time.time() - began < 12 and not procs.born(pid)
