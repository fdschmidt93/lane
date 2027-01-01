"""What has happened reaches the agent exactly once, whatever its process does meanwhile."""

import asyncio
import json
import os
import signal
import time

import pytest
from test_review_supervisor import log
from test_supervisor import Ui, start, texts, until  # noqa: F401

KILL = {"python": "import os; os.kill(os.getpid(), 9)"}


async def begin(start, *steps, **more):  # noqa: F811
    sup = await start({"main": [*steps], **more})
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status == "idle")
    return sup, s, ui


async def talk(ui, s, text):
    n = log(s).count('"role": "assistant"')
    ui.send("user", session=s.name, text=text)
    await until(lambda: log(s).count('"role": "assistant"') > n and s.rests)


async def anew(sup, s, how="kill"):
    """Its process ends, and another one takes its place, also in a lane that begins again."""
    old = s.proc
    if how == "quit":
        await sup.close()
        sup = await sup.again()
        s = sup.new(resume=True)
        await until(lambda: s.status in ("idle", "paused"))
        return sup, s, await Ui.open(sup)
    sup.restart(s) if how == "restart" else os.kill(old.pid, 9)
    await until(lambda: s.proc is not old and s.alive and s.status in ("idle", "paused"))


def tools(s):
    return [b for b in s.blocks.values() if b["kind"] == "tool"]


def runs(s):
    """What you ran last has begun, and both processes know of it: the file is there a moment before its first line."""
    f = s.dir / "jobs.jsonl"
    job = tools(s) and tools(s)[-1].get("job")
    return job and f.exists() and any(json.loads(x)["name"] == job for x in f.read_text().split("\n")[:-1])


@pytest.mark.parametrize("how", ["kill", "quit"])
async def test_what_it_has_not_read_goes_to_the_next_process(start, how):  # noqa: F811
    """The end of a job and of a function, a wake() and what you ran yourself, while it is held back."""
    first = "bg(bash, 'until [ -e go ]; do sleep 0.02; done; echo BUILT', name='build'); bg(lambda: go.wait(), name='fn'); loop.timer(0.1, lambda: (go.wait(), wake('THE OVEN')))"
    sup, s, ui = await begin(
        start, {"python": f"import threading; go = threading.Event(); {first}"}, "I wait", "ok"
    )
    sup.again = lambda: start({"main": ["ok"]})
    ui.send("user", text="go")
    await until(lambda: "I wait" in texts(s) and s.status == "idle")
    ui.send("stop", hold=True)
    await until(lambda: s.halt)
    ui.send("bash", text="touch go; echo MINE")
    ui.send("python", text="go.set(); 'HID' + 'DEN'", quiet=True)
    news = lambda: str([p.text for p in s.pending if p.op == "news"])
    await until(lambda: all(x in news() for x in ("BUILT", "function fn", "MINE", "THE OVEN")))
    if again := await anew(sup, s, how):
        sup, s, ui = again
    await asyncio.sleep(0.1)
    assert '"ok"' not in log(s)  # it still waits for you
    if how != "quit":
        await anew(sup, s, how)  # and once more
    await talk(ui, s, "and?")
    await talk(ui, s, "nothing else?")
    said = log(s)
    assert [
        said.count(x)
        for x in (
            "shell build finished",
            "function fn finished",
            "[the user ran bash]",
            "[wake()] THE OVEN",
            "HIDDEN",
        )
    ] == [1, 1, 1, 1, 0], said
    assert not s.pending


async def test_a_message_that_says_the_same_as_an_output_is_not_lost(start):  # noqa: F811
    sup, s, _ = await begin(start, "noted")
    os.kill(s.proc.pid, signal.SIGSTOP)  # it has not read the message yet
    sup.post(s, "message", "use port 8001", sender="kid", question=False)
    sup.on_message(s, {"message": {"role": "user", "content": "the log:\nuse port 8001\n"}, "news": []})
    os.kill(s.proc.pid, signal.SIGKILL)
    await until(lambda: "noted" in texts(s) and "[message from kid]" in log(s))


async def test_the_end_of_a_job_that_nobody_was_told_yet(start):  # noqa: F811
    """The cell that started it could still have waited for it, but dies."""
    cell = "import time, os\nj = bg(bash, 'echo BUILT', name='build')\nwhile j.running: time.sleep(0.02)\ntime.sleep(0.2); os.kill(os.getpid(), 9)"
    sup, s, ui = await begin(start, {"python": cell}, "ok")
    await talk(ui, s, "go")
    await until(lambda: "BUILT" in log(s).split('"tool"')[-1])
    assert log(s).count("[shell build finished]") == 1


async def test_your_command_stays_yours(start):  # noqa: F811
    """In the next process it goes on, is told once as what it was, and esc stops it."""
    sup, s, ui = await begin(start, "hi", "ok")
    await talk(ui, s, "hello")
    ui.send("bash", text="echo MINE; until [ -e go ]; do sleep 0.02; done; echo END")
    await until(lambda: runs(s))
    await anew(sup, s, "restart")
    assert tools(s)[0]["state"] == "running"
    (sup.root / "go").touch()
    await until(lambda: tools(s)[0]["state"] == "done")
    await until(lambda: s.pending)
    assert "MINE\nEND" in tools(s)[0]["output"] and len(tools(s)) == 1 and texts(s) == ["hi"]
    await talk(ui, s, "and?")
    assert log(s).count("[the user ran bash]") == log(s).count("MINE\\nEND") == 1
    assert "[shell" not in log(s) and "kept running" not in log(s)
    ui.send("bash", text="sleep 60")
    await until(lambda: len(tools(s)) == 2 and runs(s))
    await anew(sup, s)
    ui.send("stop")
    await until(lambda: tools(s)[1]["state"] == "failed")
    assert "stopped by the user" in tools(s)[1]["output"]


async def test_your_command_that_ends_with_lane(start):  # noqa: F811
    sup, s, ui = await begin(start, "hi")
    sup.again = lambda: start({"main": ["ok"]})
    await talk(ui, s, "hello")
    ui.send("bash", text="sleep 60")
    ui.send("python", text="import time; time.sleep(60)")
    await until(lambda: len(tools(s)) == 2)
    sup, s, ui = await anew(sup, s, "quit")
    assert [(b["state"], b["output"]) for b in tools(s)] == [
        ("failed", "[lane was ended before it had finished]")
    ] * 2
    await talk(ui, s, "and?")
    assert log(s).count("before it had finished") == 2 and "[the user ran bash]\\nsleep 60" in log(s)


async def test_your_command_after_going_back(start):  # noqa: F811
    """It is a job from then on, and its end brings all that it has said."""
    sup, s, ui = await begin(start, "one", "two", "ok", "ended")
    await talk(ui, s, "first")
    await talk(ui, s, "second")
    ui.send("bash", text="echo line 1; until [ -e go ]; do sleep 0.02; done; echo line 2")
    await until(lambda: runs(s))
    name = tools(s)[0]["job"]
    await ui.ask(
        "back", session="main", block=next(b["id"] for b in s.blocks.values() if b.get("text") == "second")
    )
    await until(lambda: [j["name"] for j in s.jobs] == [name])
    ui.send("user", text="go on")
    await until(lambda: "ok" in texts(s))
    assert f"running now: job {name}]" in log(s)
    (sup.root / "go").touch()
    await until(lambda: "ended" in texts(s))
    assert f"[shell {name} finished]\\nline 1\\nline 2" in log(s)


async def test_an_agent_at_rest_goes_to_sleep_with_what_it_has_not_read(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "agent('look', name='kid')"}, "I wait", "ok"], "kid": ["found it", "I see"]},
        idleAgentSeconds=0.5,
    )
    _, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done")
    kid = sup.sessions["kid"]
    ui.send("bash", session="kid", text="echo SECRET")
    await until(lambda: kid.pending and not kid.alive and kid.closing == "asleep")
    await asyncio.sleep(0.3)
    assert not kid.alive  # it sleeps on
    ui.send("user", session="kid", text="what did it print?")
    await until(lambda: "I see" in texts(kid))
    assert log(kid).count("→ SECRET") == 1


async def test_an_agent_that_has_failed(start):  # noqa: F811
    """Its job goes on and is seen to end; looking at it starts no work, a message does, and the next crash counts from the beginning."""
    job = {"python": "bg(bash, 'until [ -e go ]; do sleep 0.02; done; echo BUILT', name='build')"}
    sup, s, ui = await begin(start, job, "it runs", KILL, KILL, "I went on")
    ui.send("user", text="go")
    await until(lambda: "it runs" in texts(s) and not s.busy)
    s.starts = [time.time()] * 4  # it has crashed often
    ui.send("user", text="more")
    await until(lambda: s.status == "failed")
    assert "times within a minute" in texts(s, "notice")[-1] and "/restart" in texts(s, "notice")[-1]
    assert [j["name"] for j in s.jobs] == ["build"]
    (sup.root / "go").touch()
    await until(lambda: not s.jobs)
    assert s.jobs_ended[-1]["how"] == "" and not s.alive
    ui.send("python", text="6 * 7", quiet=True)
    await until(lambda: "42" in str(tools(s)[-1].get("output")))
    await asyncio.sleep(0.5)
    assert "I went on" not in texts(s)
    ui.send("user", text="go on")  # one more crash
    await until(lambda: "I went on" in texts(s) and not s.busy)
    assert log(s).count("[shell build finished]") == 1
    s.starts = [time.time()] * 4
    s.proc.kill()
    await until(lambda: s.status == "failed")
    ui.send("restart")
    await until(lambda: s.status == "idle" and "session restarted" in texts(s, "notice")[-1])


async def test_what_was_asked_stands_there(start):  # noqa: F811
    """With your answer, or that it ended with the process."""
    ask = lambda q: {"python": f"from lane.api import ask; ask('{q}', ['yes', 'no'])"}
    sup, s, ui = await begin(start, ask("Test it?"), "tested", ask("Release now?"), "ok")
    ui.auto = "no"
    await talk(ui, s, "go")
    assert "Test it?\n→ no" in texts(s, "notice")
    ui.auto = None
    ui.send("user", text="more")
    await until(lambda: "Release now?" in str(ui.of("ask")))
    await anew(sup, s)
    await until(lambda: "ok" in texts(s))
    assert "'Release now?'" in texts(s, "notice")[-1]
    assert "[ended with the old one: the question 'Release now?']" in log(s)


async def test_a_word_in_between_does_not_replace_the_result(start):  # noqa: F811
    go, asked = asyncio.Event(), asyncio.Event()

    async def result(body):
        asked.set()
        await go.wait()
        return "The sum is 42."

    cell = "a = agent('add', name='calc'); print('sum:', a.wait())"
    sup, s, ui = await begin(
        start, {"python": cell, "wait": 60}, "ok", calc=[lambda b: result(b), "You are welcome."]
    )
    ui.send("user", text="go")
    await asyncio.wait_for(asked.wait(), 15)
    ui.send("user", session="calc", text="thanks")
    await until(lambda: any("thanks" in x["text"] for x in sup.sessions["calc"].unread))
    await asyncio.sleep(0.2)
    go.set()
    await until(lambda: "ok" in texts(s))
    out = tools(s)[0]["output"]
    assert "The sum is 42." in out and "You are welcome." in out
