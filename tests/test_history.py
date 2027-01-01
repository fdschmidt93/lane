"""The history: its screen, and going back or making a copy from any message, on a real supervisor with real sessions."""

import asyncio
import json
import re
import subprocess
import time

import pytest
from test_agents_ui import dock
from test_review_ui import typed
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run, say, screen
from textual.events import Key

from lane.core import past
from lane.ui import history as hs
from lane.ui.app import LaneApp, Prompt
from lane.ui.find import Texts

TILL = "import os, time\nwhile not os.path.exists('go'): time.sleep(0.02)"  # a call that runs until the test makes this file


def sent(log):
    """A model that keeps what it was sent, and answers "re: " and the last message."""

    def step(body):
        log.append([m["content"] for m in body["messages"][1:]])
        return "re: " + body["messages"][-1]["content"].splitlines()[-1]

    return step


async def talk(ui, s, *said):
    for text in said:
        ui.send("user", session=s.name, text=text)
        await until(lambda text=text: f"re: {text}" in texts(s) and s.status == "idle")


def block(s, text):
    """The last block with this text."""
    return [
        b["id"]
        for b in past.blocks(rows(s, "blocks.jsonl"))[1].values()
        if text in (b.get("text"), b.get("md"))
    ][-1]


def rows(s, file):
    return list(past.rows(open(s.dir / file)))


GOES_ON = "[the user goes on from this place of the conversation."


def user_texts(messages):
    return [x for x in messages if not x.startswith("re: ")]


async def test_resume_in_the_middle_and_into_what_was_cut(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 9})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two", "three")
    old = block(s, "three")

    got = await ui.ask("back", session="main", block=block(s, "two"))
    assert got["text"] == "two" and texts(s) == ["re: one"] and texts(s, "user") == ["one"]
    assert [b.get("md") or b.get("text") for b in ui.of("blocks")[-1]["blocks"]] == ["one", "re: one"]
    await asyncio.sleep(0.3)
    assert len(log) == 3  # nothing starts by itself
    await talk(ui, s, "other")
    assert log[-1][:2] == ["one", "re: one"] and log[-1][2].startswith(GOES_ON) and log[-1][3:] == ["other"]
    await talk(ui, s, "more")
    assert len(log[-1]) == 6 and str(log[-1]).count(GOES_ON) == 1  # said once
    n = len(rows(s, "messages.jsonl"))
    await ui.ask("back", session="main", block=block(s, "re: more"))
    assert len(rows(s, "messages.jsonl")) == n  # nothing came after it, so there is nothing to say

    got = await ui.ask("back", session="main", block=old)  # what was cut is still there
    assert got["text"] == "three" and texts(s) == ["re: one", "re: two"]
    await talk(ui, s, "four")
    assert (
        log[-1][:4] == ["one", "re: one", "two", "re: two"]
        and "other" not in str(log[-1])
        and str(log[-1]).count(GOES_ON) == 1
    )
    got = await ui.ask("back", session="main", block=block(s, "re: one"))  # after an answer
    assert got["text"] == "" and texts(s, "user") == ["one"] and texts(s) == ["re: one"]
    n = len(rows(s, "messages.jsonl"))
    await ui.ask("back", session="main", block=block(s, "re: one"))
    assert len(rows(s, "messages.jsonl")) == n + 2  # the same place, and the line that says so
    said = (await ui.ask("history", session="main"))["conversations"][0]["blocks"]
    assert {b.get("text"): b["cut"] for b in said if b["kind"] == "user"} == {
        "one": False,
        "two": True,
        "three": True,
        "other": True,
        "more": True,
        "four": True,
    }


async def test_after_a_restart_nothing_cut_comes_back(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 9})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two", "three")
    await ui.ask("back", session="main", block=block(s, "two"))
    await sup.close()
    sup = await start({"main": [sent(log)] * 9})
    s = sup.new(resume=True)
    assert texts(s, "user") == ["one"] and texts(s) == ["re: one"]
    ui = await Ui.open(sup)
    await talk(ui, s, "next")
    assert log[-1][:2] == ["one", "re: one"] and "two" not in str(log[-1]) and log[-1][2].startswith(GOES_ON)
    assert (await ui.ask("back", session="main", block=block(s, "three")))["text"] == "three" and texts(
        s
    ) == ["re: one", "re: two"]


async def test_resume_before_a_shortening(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 9})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two " + "word " * 9000, "three")
    ui.send("python", session="main", text="from lane.live import compact; compact.compact(5)", quiet=True)
    await until(lambda: any("reset" in m for m in rows(s, "messages.jsonl")))
    await talk(ui, s, "four")
    assert "was shortened" in log[-1][0]
    a = (await ui.ask("fork", session="main", block=block(s, "four")))["name"]  # after it, in a copy
    await ui.ask("back", session="main", block=block(s, "three"))
    await talk(ui, s, "again")
    assert log[-1][0] == "one" and log[-1][2].startswith("two word") and len(log[-1]) == 6
    main, s = s, sup.sessions[a]
    await until(lambda: s.status == "idle")
    assert (await ui.ask("back", session=a, block=block(main, "three")))[
        "text"
    ] == "three"  # the copy has the past, too
    assert user_texts([m["content"] for m in past.messages(rows(s, "messages.jsonl"))[1:]])[0] == "one"


def earlier(s):
    """What is in the conversation was there some seconds ago: the times of blocks are whole seconds."""
    for b in s.blocks.values():
        b["time"] -= 2


async def test_resume_while_a_call_runs(start):  # noqa: F811
    log = []
    slow = {
        "python": "import time\nfrom lane.live import jobs\nx = 5\nbg(bash, 'sleep 60', name='dev')\nprint('begun')\nwhile True: time.sleep(0.05)",
        "wait": 100,
    }
    sup = await start({"main": [sent(log), slow, *[sent(log)] * 5]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    earlier(s)
    ui.send("user", session="main", text="two")
    await until(lambda: any(j["name"] == "dev" for j in s.jobs))
    ui.send("user", session="main", text="queued")
    await until(lambda: s.unread)
    assert (await ui.ask("back", session="main", block=block(s, "two")))[
        "text"
    ] == "two\nqueued"  # you have both again
    await until(lambda: s.status == "paused")
    await asyncio.sleep(0.6)
    assert (
        len(log) == 1 and texts(s, "user") == ["one"] and not s.pending and not s.unread
    )  # no half turn, and the queued one does not begin one
    await talk(ui, s, "three")
    assert "running now: job dev]" in log[-1][2] and len(log[-1]) == 4 and "queued" not in str(log[-1])
    ui.send("python", session="main", text="print(x)")
    await until(lambda: any(b.get("output") == "5" for b in s.blocks.values()))  # values are as they are


async def test_what_you_ran_by_hand_goes_with_the_place(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 3})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    done = lambda: [b["output"] for b in s.blocks.values() if b["kind"] == "tool" and b["state"] == "done"]
    ui.send("bash", session="main", text="echo first")
    await until(lambda: done() == ["first"])
    ui.send("bash", session="main", text="echo after")
    await until(lambda: done() == ["first", "after"])
    ui.send("bash", session="main", text="sleep 0.7; echo later")
    await until(lambda: len(s.blocks) == 5)
    await ui.ask("back", session="main", block=block(s, "re: one"))
    assert not [b for b in s.blocks.values() if b["kind"] == "tool"]
    await asyncio.sleep(0.9)  # until the last one has ended, too
    ui.send("bash", session="main", text="echo now")
    await until(lambda: done() == ["now"])
    await talk(ui, s, "two")
    assert "echo now" in str(log[-1]) and not any(x in str(log[-1]) for x in ("first", "after", "later"))


async def test_messages_that_came_as_one_go_together(start):  # noqa: F811
    go = asyncio.Event()

    async def wait(body=None):
        await go.wait()
        return {"python": "1"}

    sup = await start({"main": [lambda b: wait(), "re: b"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="start")
    await until(lambda: s.status == "working")
    ui.send("user", session="main", text="a"), ui.send("user", session="main", text="b")
    await until(lambda: len(s.unread) == 2)
    go.set()
    await until(lambda: "re: b" in texts(s) and s.status == "idle")
    assert (await ui.ask("back", session="main", block=block(s, "b")))["text"] == "a\nb"
    assert texts(s, "user") == ["start"] and [b["kind"] for b in s.blocks.values()] == [
        "user",
        "text",
        "tool",
    ]


async def test_fork_while_it_works_and_both_go_on(start):  # noqa: F811
    log, copy = [], []
    sup = await start(
        {
            "main": [
                sent(log),
                {"python": "def f(): return 7\ny = [1, 2]\n" + TILL, "wait": 100},
                sent(log),
                sent(log),
            ],
            "main-2": [sent(copy)] * 3,
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    ui.send("python", session="main", text="z = {'a': 1}\ndef g(): return 8", quiet=True)
    await until(lambda: any(b["kind"] == "tool" and b.get("state") == "done" for b in s.blocks.values()))
    (s.dir / "lib/mine.py").write_text("n = 3\n")
    ui.send("user", session="main", text="two")
    await until(lambda: sum(b["kind"] == "tool" for b in s.blocks.values()) == 2)
    before = (s.dir / "messages.jsonl").read_text()
    got = await ui.ask("fork", session="main", block=block(s, "two"))
    a = sup.sessions[got["name"]]
    assert (
        got == {**got, "name": "main-2", "text": "two"}
        and a.parent is None
        and texts(a) == ["re: one"]
        and texts(a, "user") == ["one"]
    )
    assert s.status == "working" and (s.dir / "messages.jsonl").read_text() == before
    await until(lambda: a.status == "idle")
    ui.send("python", session="main-2", text="from lane.live import libs\nimport mine\nprint(z, g(), mine.n)")
    await until(lambda: any(b.get("output") == "{'a': 1} 8 3" for b in a.blocks.values()))
    await talk(ui, a, "else")
    assert (
        copy[-1][:2] == ["one", "re: one"]
        and copy[-1][2].startswith("[You are now main-2, a copy of 'main' that the user made at this point")
        and copy[-1][3].endswith("else")
    )
    (sup.root / "go").touch()
    assert "variables are as they are now" in copy[-1][2]  # not as they were there
    await until(lambda: s.status == "idle")  # it went on
    await talk(ui, s, "three")
    assert log[-1][2] == "two" and "else" not in str(log[-1]) and "main-2" not in str(log[-1])
    assert not (s.dir / "fork").exists() or not list((s.dir / "fork").iterdir())


async def test_a_copy_shows_the_call_that_still_runs(start):  # noqa: F811
    log = []
    sup = await start(
        {
            "main": ["re: one", {"say": "I look", "python": "import time; time.sleep(60)", "wait": 100}],
            "btw": [sent(log)],
            **{n: [sent(log)] for n in ("main-2", "main-3")},
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await busy(ui, s, "two")
    kinds = lambda name: [b["kind"] for b in sup.sessions[name].blocks.values()]
    for at in block(s, "I look"), None:
        a = sup.sessions[(await ui.ask("fork", session="main", block=at))["name"]]
        call = list(a.blocks.values())[-1]
        assert (
            kinds(a.name) == ["user", "text", "user", "text", "tool"]
            and call["state"] != "running"
            and "still running" in call["output"]
        )
    await talk(ui, a, "else")
    assert call["output"] in log[-1]  # the agent reads the same
    a = sup.sessions[(await ui.ask("fork", session="main", aside="and?"))["name"]]
    await until(lambda: "re: and?" in texts(a))
    assert call["output"] in log[-1] and kinds("btw")[4] == "tool"
    assert kinds((await ui.ask("fork", session="main", block=block(s, "re: one")))["name"]) == [
        "user",
        "text",
    ]
    assert list(s.blocks.values())[-1]["state"] == "running"


async def test_an_older_conversation_stays_as_it_is(start):  # noqa: F811
    log = []
    sup = await start(
        {
            "main": [sent(log), {"python": "def f(): return 7"}, "re: two", *[sent(log)] * 3],
            "main-2": [sent(log)] * 3,
            "main-3": [sent(log)],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    await sup.close()
    sup = await start({"main-2": [sent(log)] * 3, "main-3": [sent(log)]})
    sup.new()
    ui = await Ui.open(sup)
    old = next(d for d in (sup.home / "s").iterdir() if d.name.startswith("main."))
    files = {f.name: f.read_bytes() for f in old.iterdir() if f.is_file()}
    said = {c["name"]: c for c in (await ui.ask("history"))["conversations"]}
    assert said[old.name]["open"] is False and [
        b.get("text") or b.get("md") for b in said[old.name]["blocks"]
    ] == ["one", "re: one", "two", "", "re: two"]
    got = await ui.ask("fork", session=old.name, block=None)
    assert got["name"] == "main-2" and got["text"] == ""
    a = sup.sessions["main-2"]
    assert texts(a, "user") == ["one", "two"]
    await until(lambda: a.status == "idle")
    ui.send("python", session="main-2", text="for c in me.cells: c.run()\nf()")
    await until(lambda: any(b.get("output") == "7" for b in a.blocks.values()))
    await talk(ui, a, "three")
    assert (
        log[-1][0] == "one"
        and log[-1][-1].endswith("three")
        and "Nothing above has been run in it" in str(log[-1])
    )
    got = await ui.ask("fork", session=old.name, block=said[old.name]["blocks"][2]["id"])
    assert got == {**got, "name": "main-3", "text": "two"} and texts(sup.sessions["main-3"], "user") == [
        "one"
    ]
    await until(lambda: sup.sessions["main-3"].status == "idle")
    assert {f.name: f.read_bytes() for f in old.iterdir() if f.is_file()} == files and old.is_dir()


async def test_conversations_of_agents_are_marked(start):  # noqa: F811
    sup = await start({"main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"], "kid": ["found it"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "ok" in texts(s))
    assert {c["name"]: c["agent"] for c in (await ui.ask("history"))["conversations"]} == {
        "main": False,
        "kid": True,
    }


async def test_resume_an_agent_that_has_finished(start):  # noqa: F811
    log = []
    sup = await start(
        {"main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"], "kid": ["found it", sent(log)]},
        idleAgentSeconds=0,
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "ok" in texts(s))
    kid = sup.sessions["kid"]
    await until(lambda: kid.closing == "asleep" and not kid.running)
    assert (await ui.ask("back", session="kid", block=block(kid, "look")))["text"] == "look" and texts(
        kid, "user"
    ) == []
    ui.send("user", session="kid", text="look again")
    await until(lambda: "re: look again" in texts(kid))
    assert "found it" not in str(log[-1])


async def test_two_equal_messages_with_ids(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 4})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "go")
    ui.send("user", session="main", text="go")
    await until(lambda: texts(s).count("re: go") == 2 and s.status == "idle")
    await ui.ask("back", session="main", block=block(s, "go"))
    assert len(past.messages(rows(s, "messages.jsonl"))) == 4  # with the line that says so
    first = next(b["id"] for b in rows(s, "blocks.jsonl") if b.get("text") == "go")
    await ui.ask("back", session="main", block=first)
    assert len(past.messages(rows(s, "messages.jsonl"))) == 2 and not s.blocks


SLEEPS = {"python": "import time; time.sleep(60)", "wait": 100}  # needs a second or two to be stopped


async def busy(ui, s, text):
    """Send this, and wait until the call that answers it runs."""
    ui.send("user", session=s.name, text=text)
    await until(lambda: any(b["kind"] == "tool" and b["state"] == "running" for b in s.blocks.values()))
    await asyncio.sleep(0.3)


async def test_what_you_send_while_it_still_goes_back(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log), SLEEPS, *[sent(log)] * 2]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await busy(ui, s, "two")
    first = asyncio.create_task(ui.ask("back", session="main", block=block(s, "one")))
    await asyncio.sleep(0.1)
    back = asyncio.create_task(
        ui.ask("back", session="main", block=block(s, "two"))
    )  # another choice: the last one counts
    await asyncio.sleep(0.1)
    ui.send("user", session="main", text="new")
    await back
    assert "another place" in (await first)["error"]
    await until(lambda: "re: new" in texts(s) and s.status == "idle")
    assert (
        log[-1][:2] == ["one", "re: one"]
        and "new" in log[-1][-1]
        and "two" not in str(log[-1])
        and "long C call" not in str(log[-1])
    )
    assert texts(s, "user") == ["one", "new"]
    assert [
        b.get("text") for b in past.blocks(rows(s, "blocks.jsonl"))[0].values() if b["kind"] == "user"
    ] == ["one", "new"]


async def test_its_process_ends_while_it_goes_back(start):  # noqa: F811
    sup = await start({"main": ["re: one", SLEEPS]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await busy(ui, s, "two")
    back = asyncio.create_task(ui.ask("back", session="main", block=block(s, "two")))
    await asyncio.sleep(0.1)
    ui.send("restart", session="main")
    assert "has ended before" in (await back)["error"] and not s.asked


async def test_back_in_a_copy_to_before_it_was_made(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 3, "main-2": [sent(log)] * 3})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    a = sup.sessions[(await ui.ask("fork", session="main", block=None))["name"]]
    await until(lambda: a.status == "idle")
    system = lambda: past.messages(rows(a, "messages.jsonl"))[0]["content"]
    before = system()
    await ui.ask("back", session="main-2", block=block(a, "two"))
    assert (
        "You are main, an agent" in before and "You are main-2, an agent" in system()
    )  # it does not take itself for the original
    await talk(ui, a, "three")
    assert log[-1][:2] == ["one", "re: one"]


async def test_blocks_of_a_call_that_is_cut(start):  # noqa: F811
    """They may have fields as they like, and the call may go on in the background."""
    code = "import time\nfrom lane.live import display\nh = display.block('train', time='10:30')\nfor i in range(9):\n    time.sleep(0.1)\n    display.block('train', id=h, to=str(i))"
    sup = await start({"main": ["re: one", {"python": code, "wait": 0.2}, "re: two"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    assert (await ui.ask("back", session="main", block=block(s, "two")))["text"] == "two"
    await asyncio.sleep(1)
    assert (
        [b["kind"] for b in s.blocks.values()]
        == ["user", "text"]
        == [b["kind"] for b in past.blocks(rows(s, "blocks.jsonl"))[0].values()]
    )


async def test_the_order_is_the_same_when_it_is_open_again(start):  # noqa: F811
    """Also of what lane says: a new process, and then what the user runs in it."""
    sup = await start({"main": [{"python": "show({'a': 1}, name='x')\nprint(1)"}, "one"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    for n in range(2):
        ui.send("restart")
        await until(lambda n=n: len(texts(s, "notice")) > n and s.status == "idle")
        ui.send("bash", text=f"echo {n}")
        await until(lambda n=n: [b.get("output") for b in s.blocks.values()][-1:] == [f"{n}"])
    stood = [i for i, b in s.blocks.items() if "pane" not in b]
    await sup.close()
    sup = await start()
    s = sup.new(resume=True)
    assert [i for i, b in s.blocks.items() if "pane" not in b][: len(stood)] == stood


async def test_what_a_call_shows_stays_below_it(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "show([{'a': 1}])\nagent('x', name='kid').wait(20)"}, "re: one"], "kid": ["ok"]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    before = list(s.blocks)
    assert [b["kind"] for b in s.blocks.values()] == ["user", "text", "tool", "table", "agent", "text"]
    await ui.ask("back", session="main", block=block(s, "re: one"))
    assert list(s.blocks) == before


async def test_an_answer_whose_call_shortened_the_conversation(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                "ok",
                {"python": "from lane.live import compact\nprint('it ran', compact.compact(5))"},
                "re: two",
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="word " * 9000)
    await until(lambda: "ok" in texts(s) and s.status == "idle")
    await talk(ui, s, "two")
    call = next(m["blocks"][0] for m in rows(s, "messages.jsonl") if m.get("tool_calls"))
    await ui.ask("back", session="main", block=call)
    assert "it ran" in past.messages(rows(s, "messages.jsonl"))[-2]["content"]


@pytest.mark.parametrize("copy", [False, True])
async def test_what_it_had_read_after_the_place_is_not_known(start, copy):  # noqa: F811
    """You change a file, the agent reads that, and you go back to before it did, or make a copy there: it must not write its old text over your change."""
    old = {"python": "open('a.txt', 'w').write('from memory')"}
    sup = await start(
        {
            n: [
                {"python": "print(open('a.txt').read(), open('b.txt').read())"},
                "re: one",
                {"python": "print(open('a.txt').read())"},
                "re: two",
                *[old, "re: three"] * 2,
            ]
            if n == "main"
            else [old, "re: three"]
            for n in ("main", "main-2")
        }
    )
    a, b = sup.root / "a.txt", sup.root / "b.txt"
    a.write_text("mine\n"), b.write_text("b\n")
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    a.write_text("mine\nand yours\n")
    await asyncio.sleep(1.1)  # the times of blocks are whole seconds
    await talk(ui, s, "two")
    got = await ui.ask("fork" if copy else "back", session="main", block=block(s, "two"))
    s = sup.sessions[got["name"]] if copy else s
    await talk(ui, s, "three")
    said = str([x.get("output") for x in s.blocks.values()])
    assert (
        a.read_text() == "mine\nand yours\n"
        and "a.txt was changed by you or somebody else, in the part of the conversation that was cut," in said
    )
    assert copy or "+and yours" in said  # the difference


async def test_the_agent_hears_what_runs_and_what_has_ended(start):  # noqa: F811
    """After going back: also a job whose end it had waited for, an older agent, and a timer."""
    log = []
    first = "k = agent('x', name='kid'); done = bg(bash, 'until [ -e go ]; do sleep 0.05; done', name='build')\nwhile k.status != 'working': time.sleep(0.05)"
    later = """import pathlib; pathlib.Path('go').touch(); done.wait()
def look(): pass
rang = []
def ring(): rang.append(1)
loop.timer(500, look); loop.timer(60, look, repeat=True); loop.timer(0, ring)
while not rang: time.sleep(0.01)"""
    sup = await start(
        {
            "main": [{"python": "import time\n" + first}, "re: one", {"python": later}, "re: two", sent(log)],
            "kid": [{"python": "import time; time.sleep(60)", "wait": 100}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="one")
    await until(lambda: "re: one" in texts(s))
    await asyncio.sleep(1.1)  # the times of blocks are whole seconds
    ui.send("user", session="main", text="two")
    await until(lambda: "re: two" in texts(s))
    await ui.ask("back", session="main", block=block(s, "two"))
    ui.send("user", session="main", text="three")
    await until(lambda: log)
    line = next(x for x in log[-1] if x.startswith(GOES_ON))
    assert (
        "ended since: job build (ok), timer → ring (rang); running now: agent kid, timer in " in line
        and line.endswith("s → look, timer every 60s → look]")
    )


async def test_the_line_about_going_back_is_as_things_are(start):  # noqa: F811
    """Also before the first message, where nothing is left, and there is one line however often you go back. News that waits is not told twice."""
    log = []
    sup = await start(
        {
            "main": [
                {"python": "j = bg(bash, 'until [ -e go ]; do sleep 0.05; done', name='build')"},
                "re: go",
                *[sent(log)] * 3,
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "re: go" in texts(s) and s.status == "idle")
    await ui.ask("back", session="main", block=block(s, "go"))
    for text in "way 1", "way 2":
        await talk(ui, s, text)
        assert [m for m in log[-1] if m.startswith(GOES_ON)] == [log[-1][0]] and len(log[-1]) == 2
        assert log[-1][0].endswith("as they are now; running now: job build]")
        await ui.ask("back", session="main", block=block(s, text))
    (sup.root / "go").touch()
    await until(lambda: not s.jobs)
    await ui.ask("back", session="main", block=block(s, "way 2"))
    await talk(ui, s, "way 3")
    assert (
        log[-1][0].endswith("as they are now]")
        and log[-1][1] == "[shell build finished]\nway 3"
        and len(log[-1]) == 2
    )


async def test_what_runs_beside_the_turn_goes_on(start):  # noqa: F811
    """A job that asks you, and a command of yours; the question of the turn that you cut goes with it."""
    ask = "from lane.api import ask\nprint('it is', ask('{}'))"
    sup = await start(
        {
            "main": [
                {"python": ask.format("red?"), "wait": 0.1},
                "re: one",
                {"python": ask.format("blue?"), "wait": 100},
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    asked = lambda: [a["question"] for a in sup.asks.values()]
    await talk(ui, s, "one")
    ui.send("bash", session="main", text="until [ -e go ]; do sleep 0.05; done; echo mine")
    await until(lambda: any(b.get("by") == "user" for b in s.blocks.values()))
    ui.send("user", session="main", text="two")
    await until(lambda: asked() == ["red?", "blue?"])
    await ui.ask("back", session="main", block=block(s, "two"))
    await until(lambda: asked() == ["red?"])
    ui.send("answer", id=next(iter(sup.asks)), answer="red")
    (sup.root / "go").touch()
    await until(
        lambda: (
            {"mine"} <= {b.get("output") for b in s.blocks.values()}
            and [j["how"] for j in s.jobs_ended] == [""]
        )
    )


async def test_held_back_with_a_timer_it_is_paused(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                "re: one",
                {"python": "t = loop.timer(0.1, lambda: wake('look'), repeat=True)\nt['at'] += 9"},
                "re: two",
            ]
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    await ui.ask("back", session="main", block=block(s, "two"))
    assert s.timers == 1 and s.status == "paused"


async def test_an_agent_reports_into_a_cut_conversation(start):  # noqa: F811
    log = []
    sup = await start(
        {
            "main": [sent(log), {"python": "a = agent('look', name='kid')"}, "re: two", sent(log)],
            "kid": [{"python": TILL}, "found it"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    earlier(s)
    await talk(ui, s, "two")
    await ui.ask("back", session="main", block=block(s, "two"))
    (sup.root / "go").touch()
    await until(lambda: sup.sessions["kid"].status == "done")
    await asyncio.sleep(0.5)
    assert len(log) == 1  # it starts nothing by itself
    await talk(ui, s, "three")
    assert "running now: agent kid]" in log[-1][2] and "found it" in log[-1][3]


async def test_damaged_logs(start):  # noqa: F811
    sup = await start({"main": ["re: one", "re: two", "re: again"], "main-2": []})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    two = block(s, "two")
    for f in ("messages.jsonl", "blocks.jsonl"):
        with open(s.dir / f, "ab") as x:
            x.write(
                b'\xff\xfe rubbish\n[1]\n5\nnull\n{"role": "user", "content": "x", "blocks": []}\n{"id": ["a"], "kind": 5}\n{"id": "q", "kind": "user", "text": 5, "time": "x"}\n{"cut'
            )
    for op, kw in (
        ("history", {}),
        ("fork", {"session": "main", "block": two}),
        ("back", {"session": "main", "block": two}),
    ):
        assert not (await asyncio.wait_for(ui.ask(op, **kw), 8)).get("error"), op
    await talk(ui, s, "again")


async def test_what_the_agent_had_read_in_the_part_that_is_cut(start):  # noqa: F811
    log, begin = [], {"python": "a = agent('look', name='kid')\nj = bg(bash, 'sleep 0.2', name='train')"}
    sup = await start(
        {
            "main": [begin, "I wait for both", "one is through", "both are through", *[sent(log)] * 3],
            "kid": ["THE REPORT"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: (
            "both are through" in texts(s)
            and s.status == "idle"
            or "one is through" in texts(s)
            and not s.jobs
            and s.status == "idle"
            and not s.waiting_for
        )
    )
    for text in "and?", "and now?":  # the second time only the line of the first one can say it
        await ui.ask("back", session="main", block=block(s, "I wait for both"))
        ui.send("user", session="main", text=text)
        await until(lambda: log and text in log[-1][-1] and s.status == "idle")
        assert "kid (done)" in log[-1][-2] and "train (ok)" in log[-1][-2]


async def test_after_going_back_it_waits_for_nothing(start):  # noqa: F811
    sup = await start({"main": [{"python": "bg(bash, 'sleep 30', name='train')"}, "I wait for train"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "I wait for train" in texts(s) and s.status == "idle" and s.waiting_for)
    await ui.ask("back", session="main", block=block(s, "I wait for train"))
    await until(lambda: not s.waiting_for)  # its end will not wake it
    assert s.jobs


async def test_going_back_in_an_agent_that_waits(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "agent('look', name='kid')"}, "I wait"],
            "kid": [{"python": "bg(bash, 'sleep 30')"}, "I wait, too", "re: go on"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: (
            "kid" in sup.sessions
            and "I wait, too" in texts(sup.sessions["kid"])
            and sup.sessions["kid"].waiting_for
        )
    )
    kid = sup.sessions["kid"]
    await until(lambda: "I wait, too" in str(rows(kid, "blocks.jsonl")))
    await ui.ask("back", session="kid", block=block(kid, "I wait, too"))
    await asyncio.sleep(0.6)  # some pongs
    assert kid.status == "paused" and not kid.reported and texts(s) == [None, "I wait"]  # it has not finished
    ui.send("user", session="kid", text="go on")
    await until(lambda: "re: go on" in texts(kid))


async def test_the_shell_of_a_copy(start):  # noqa: F811
    look = {"python": "%%bash\npwd; echo $RUN; basename $LANE_JOB"}
    sup = await start(
        {
            "main": [{"python": "%%bash\nmkdir sub; cd sub; export RUN=7"}, "re: go"],
            "main-2": [look, "re: where"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "go")
    a = sup.sessions[(await ui.ask("fork", session="main", block=None))["name"]]
    await talk(ui, a, "where")
    assert [b["output"] for b in a.blocks.values() if b["kind"] == "tool"][-1] == f"{s.root}/sub\n7\nmain-2"


async def test_the_shell_of_a_copy_of_an_agent_with_a_worktree(start):  # noqa: F811
    look = {"python": "%%bash\npwd"}
    sup = await start(
        {
            "exp": [{"python": "agent('look', name='kid', worktree=True).wait(20)"}, "re: go"],
            "kid": [look, "seen"],
            "kid-2": [look, "re: where"],
        }
    )
    subprocess.run(
        "git init -q . && git -c user.name=a -c user.email=a@b commit -q --allow-empty -m x",
        shell=True,
        cwd=sup.root,
        check=True,
    )
    sup.new()
    s, ui = sup.new("exp"), await Ui.open(sup)
    await talk(ui, s, "go")
    await ui.ask("end", session="exp")
    a = sup.sessions[(await ui.ask("fork", session="kid", block=None))["name"]]
    await talk(ui, a, "where")
    assert (
        [b["output"] for b in a.blocks.values() if b["kind"] == "tool"][-1] == str(sup.root) == str(a.root)
    )  # as it is told


async def test_a_copy_of_a_copy_goes_back_to_the_first_one(start):  # noqa: F811
    log = []
    sup = await start({n: [sent(log)] * 3 for n in ("main", "main-2", "main-3")})
    s, ui = sup.new(), await Ui.open(sup)
    for name, text in ("main-2", "one"), ("main-3", "two"):
        await talk(ui, s, text)
        assert (await ui.ask("fork", session=s.name, block=None))["name"] == name
        s = sup.sessions[name]
    await ui.ask("back", session="main-3", block=block(s, "re: two"))
    await talk(ui, s, "three")
    assert log[-1][-1] == "three" and "two" in log[-1] and "You are now main-2" not in str(log[-1])


async def test_names_of_copies(start):  # noqa: F811
    sup = await start()
    ui = await Ui.open(sup)
    for name, copy in ("lr-3", "lr-3-2"), ("main", "main-2"), ("main-2", "main-3"):
        s = sup.sessions.get(name) or sup.new(name)
        ui.send("user", session=name, text="x")
        await until(lambda: "done" in texts(s) and s.status == "idle")
        assert (await ui.ask("fork", session=name, block=None))["name"] == copy


async def test_a_conversation_whose_python_is_gone(start):  # noqa: F811
    sup = await start({"main": ["re: one"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await sup.close()
    sup = await start(python=["/nonexistent/python"])
    s, ui = sup.new(resume=True), await Ui.open(sup)
    await until(lambda: s.status == "failed")
    for op in "fork", "back":
        assert "cannot start" in (await ui.ask(op, session="main", block=block(s, "one")))["error"]
    assert not s.asked and not s.once


async def test_a_cell_that_still_runs_stands_before_the_place(start):  # noqa: F811
    sup = await start({"main": ["re: one", "re: two", "re: three"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    ui.send("python", session="main", text="import time; time.sleep(1.5); print('RESULT')")
    await until(lambda: any(b.get("state") == "running" for b in s.blocks.values()))
    await talk(ui, s, "two", "three")
    await ui.ask("back", session="main", block=block(s, "three"))
    assert [b["kind"] for b in s.blocks.values()] == ["user", "text", "tool", "user", "text"]
    await until(lambda: any(b.get("output") == "RESULT" for b in s.blocks.values()))


async def test_the_cost_of_what_was_cut_stays(start):  # noqa: F811
    paid = lambda text: {
        "message": {"role": "assistant", "content": text},
        "finish": "stop",
        "usage": {"input": 9, "output": 1, "cost": 1.0},
    }
    sup = await start({"main": [paid("re: one"), paid("re: two")]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    await ui.ask("back", session="main", block=block(s, "two"))
    await sup.close()
    sup = await start()
    s = sup.new(resume=True)
    assert (s.earlier["cost"], s.earlier["input"], s.context, texts(s)) == (2, 18, 10, ["re: one"])


async def test_names_in_other_scripts(start):  # noqa: F811
    sup = await start()
    ui = await Ui.open(sup)
    assert [(await ui.ask("new", name=n))["name"] for n in ("оценка", "データ", "Überblick", "a b")] == [
        "agent",
        "agent-2",
        "Uberblick",
        "a-b",
    ]
    assert (await ui.ask("new", name="all"))["name"] == "all-2"  # `/stop all` means all of them


async def test_a_name_that_an_agent_had_is_not_taken(start):  # noqa: F811
    sup = await start(
        {"exp": [{"python": "agent('look', name='tests').wait(20)"}, "re: go"], "tests": ["it has looked"]}
    )
    sup.new()
    s, ui = sup.new("exp"), await Ui.open(sup)
    await talk(ui, s, "go")
    await ui.ask("end", session="exp")
    assert (await ui.ask("new", name="tests"))["name"] == "tests-2"
    await ui.ask("new", name="exp", resume=True)
    assert sup.sessions["tests"].parent == "exp" and texts(sup.sessions["tests"]) == ["it has looked"]


# -- the search ------------------------------------------------------------------------------------------------
def found(query, *said):
    return [said[~i] for i in reversed(hs.search(Texts(said[::-1]), query))]


def test_what_the_search_finds():
    said = "the sandbox hides keys", "a sand castle in a box", "SandBox tests", "so and so do both exist"
    assert found("sandbox", *said) == [said[0], said[2]]
    assert found("sndbx", *said) == [said[0], said[2]]  # letters are missing; far apart they do not count
    assert found("tests sand", *said) == [said[2]]  # words in any order
    assert found("conf", "a config", "cxoxnxf", "deconfuse") == [
        "cxoxnxf",
        "deconfuse",
        "a config",
    ]  # the best is the last
    assert (
        found("turnpy", "see turn.py") == ["see turn.py"]
        and found("/new(", "run /new( now")
        and not found("zzz", *said)
    )
    assert found("ab", "a b", "a\nb") == []
    assert hs.line("first\n\n- the **second** place\nlast", ["secnd", "place"]) == "the second place"
    assert hs.line("İ" * 50 + "\nfoo target\nbar", ["target"]) == "foo target"
    assert hs.marks("the SandBox", ["sndbx"]) == [(4, 5), (6, 7), (7, 8), (8, 9), (10, 11)]


def test_no_search_takes_long():
    texts_ = (
        "=" * 78 + " 3 passed",
        "|" + "-" * 80 + "|",
        "0" * 60,
        "A" * 200,
        "/usr/lib/aaaa/aaaaaaa/aaaaaaaaaaaaaaaa",
    )
    t = time.perf_counter()
    for query in (
        "-------------->",
        "=" * 40,
        "=" * 14 + "x",
        "0" * 13 + "1",
        "a" * 19 + "b",
        "(",
        "[",
        "\\",
        "x" * 3000,
        "日本",
    ):
        found(query, *texts_)
        [(hs.line(x, [query]), hs.marks(x, [query])) for x in texts_]
    assert time.perf_counter() - t < 1


def test_long_texts_without_spaces():
    texts_ = '{"score":1,"split":"test"},' * 7000, "sX/1" * 50_000
    for query in ("san", "sandbox", "spltst", "ssss"):
        t = time.perf_counter()
        found(query, *texts_)
        [hs.marks(x, [query]) for x in texts_]
        assert time.perf_counter() - t < 0.5, query


def test_a_search_in_parts_comes_to_an_end():
    texts_ = Texts(f"{i} {'sand ' * 300}snd_box" for i in range(40))
    rounds = []
    while not rounds or texts_.more:
        rounds.append(texts_.near(["sndbox"], 30, 1e-9))
        assert set(rounds[-1]) >= set(rounds[-2:][0]) and len(rounds) < 50
    assert len(rounds) > 1 and rounds[-1] == [*range(30)] == texts_.near(["sndbox"], 30)
    assert texts_.near(["sndboxes"], 30) == [] and texts_.near(["sndbo"], 40) == [*range(40)]


def test_only_a_part_of_a_long_message_is_drawn():
    text = "\n".join(f"line {i}" for i in range(9000))
    assert (
        hs.part("short", ["x"], 100) == "short"
        and hs.part(text, [], 100).startswith("line 0\n")
        and len(hs.part(text, [], 100)) < 110
    )
    assert "line 7000\n" in hs.part(text, ["7000"], 100) and hs.part(text, ["7000"], 100).startswith("…")


# -- the screen ------------------------------------------------------------------------------------------------
def drawn(app):
    return "\n".join(x.text.rstrip() for x in app.screen._compositor.render_strips())


def chosen(app):
    return app.screen.row["text"]


async def test_the_screen(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 9, "main-2": [sent(log)]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        for text in ("one apple", "two pears", "three plums"):
            await say(app, pilot, text)
            await until(lambda text=text: f"re: {text}" in screen(app) and app.session["status"] == "idle")
        app.query_one(Prompt).text = "a draft"
        await pilot.press("ctrl+r")
        assert isinstance(app.screen, hs.History) and chosen(app) == "three plums"
        await pilot.press("pageup")
        assert chosen(app) == "one apple"
        await pilot.press("pagedown", "ctrl+up", "up")
        assert chosen(app) == "re: two pears"
        await pilot.press("ctrl+up", "ctrl+up", "ctrl+down")
        assert chosen(app) == "two pears"
        await until(lambda: "› two pears\n" in app.screen.query_one("#said").content.plain)
        h = app.screen.query_one("#rows").size.height
        await pilot.click("#rows", offset=(9, h - 1))
        assert chosen(app) == "re: three plums"
        await pilot.press("escape")
        assert app.typing and app.query_one(Prompt).text == "a draft"

        await pilot.press("ctrl+r", "ctrl+up", "ctrl+g")  # goes there
        await until(lambda: app.here() and app.here().data.get("text") == "two pears")
        await pilot.press("ctrl+r")
        assert chosen(app) == "one apple"  # the one before it
        await pilot.press("escape", "ctrl+r", *"aple")
        assert chosen(app) == "re: one apple" and len(app.screen.hits) == 2
        await until(lambda: "this conversation, 2 of 6" in drawn(app) and "rewind to there" in drawn(app))
        await typed(app, pilot, *["backspace"] * 4, *"pears two")
        assert chosen(app) == "re: two pears"
        await pilot.press("up", "ctrl+b")
        await until(lambda: type(app.screen).__name__ == "Pick")
        await pilot.press("x", "down", "enter")  # no; there is nothing to search in two answers
        await until(lambda: isinstance(app.screen, hs.History))
        assert chosen(app) == "two pears" and "three plums" in " ".join(texts(s))
        await pilot.press("ctrl+b")
        await until(lambda: type(app.screen).__name__ == "Pick")
        await pilot.press("enter")
        await until(lambda: app.query_one(Prompt).text == "two pears" and "three plums" not in screen(app))
        assert "re: one apple" in screen(app) and app.query_one(Prompt).past[-1] == "a draft" and app.typing
        await pilot.press("enter")
        await until(lambda: "re: two pears" in screen(app) and app.session["status"] == "idle")
        assert len(past.messages(rows(s, "messages.jsonl"))) == 6

        app.run_command("/history plums")
        await until(lambda: isinstance(app.screen, hs.History) and app.screen.hits)
        assert app.screen.row["cut"] and "ctrl+g" not in [k for k, *_ in app.screen.keys()]
        await pilot.press("ctrl+g")  # there is no place to go to
        assert isinstance(app.screen, hs.History)
        await pilot.press("ctrl+f")
        await until(lambda: app.current == "main-2" and "re: two pears" in screen(app))
        assert "three plums" not in screen(app) or "re: three plums" in screen(app)


async def test_a_change_of_mind(start):  # noqa: F811
    """What came back into the message box goes when it is in the conversation again, but not what you have made of it."""
    sup = await start({"main": ["re: one", "re: two"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        for q in ("one", "two"):
            await say(app, pilot, q)
            await until(lambda q=q: f"re: {q}" in screen(app) and app.session["status"] == "idle")
        for more, left in (("", ""), (" x", "two x")):
            await pilot.press("ctrl+r", "ctrl+b", "enter")
            await until(
                lambda: box.text == "two" and texts(s, "user") == ["one"] and "re: two" not in screen(app)
            )
            await pilot.press(*more)
            app.run_command("/history re two")
            await until(
                lambda: isinstance(app.screen, hs.History) and app.screen.row and app.screen.row["cut"]
            )
            await pilot.press("ctrl+b", "enter")
            await until(lambda: "re: two" in screen(app))
            assert box.text == left
        assert box.past == ["one", "two"]  # it is not kept again and again
        await pilot.press(
            "ctrl+c", *"draft", "up", *" y", "ctrl+r", "ctrl+b", "enter"
        )  # what you made of an earlier one, and what you were writing before
        await until(lambda: box.text == "two" and "re: two" not in screen(app))
        await pilot.press("up", "up")
        assert box.text == "draft"


async def test_another_interface_goes_back(start):  # noqa: F811
    sup = await start({"main": ["re: one", "re: two", "re: more"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    async with Run(sup) as (app, pilot):
        await until(lambda: "re: two" in screen(app))
        await pilot.press("ctrl+r")
        await ui.ask("back", session="main", block=block(s, "two"))
        await until(lambda: "two" not in screen(app) and "re: one" in screen(app))
        await pilot.press("ctrl+g")
        await pilot.press("ctrl+r")
        await until(lambda: any(r["cut"] for r in app.screen.hits))


async def test_enter_takes_it_into_your_message(start):  # noqa: F811
    sup = await start({"main": ["re: 1"], "other": ["one\n\n- two"]})
    sup.seen = "main"
    s, ui = sup.new(), await Ui.open(sup)
    o = sup.new("other")
    for x, text in ((s, "build the parser\nand test it"), (o, "look at the logs")):
        ui.send("user", session=x.name, text=text)
        await until(lambda x=x, text=text: text in texts(x, "user") and x.status == "idle")
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await until(lambda: "re: 1" in screen(app))
        await pilot.press(*"so: ", "ctrl+r", "enter")
        await until(lambda: box.text == "so: build the parser\nand test it")
        assert app.typing and app.current == "main"
        await pilot.press(
            "ctrl+c", *"now,please", *["left"] * 6, "ctrl+r", "enter"
        )  # it does not run into yours
        await until(lambda: box.text == "now, build the parser\nand test it please")
        await pilot.press("ctrl+c", "ctrl+r", "tab", *"two")  # an answer of another conversation
        await until(lambda: app.screen.hits and app.screen.row["name"] == "other")
        await pilot.press("enter")
        await until(lambda: box.text == "> one\n>\n> - two\n\n")
        assert app.typing and app.current == "main"


async def test_going_there_shows_the_line_that_was_found(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    sup.block(s, {"kind": "user", "text": "tell me all"})
    sup.block(
        s,
        {
            "kind": "text",
            "state": "done",
            "md": "\n\n".join(f"paragraph {i}" + " with the needle" * (i == 40) for i in range(80)),
        },
    )
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+r", *"needle")
        await until(lambda: "with the needle" in drawn(app))
        await pilot.press("ctrl+g")
        await until(lambda: app.here() and "with the needle" in drawn(app))


async def test_all_conversations(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 2})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "how do kites fly")
    await sup.close()
    sup = await start(
        {"main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"], "kid": ["a kite was found"]}
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "ok" in screen(app) and app.session["status"] == "idle")
        await pilot.press("ctrl+r", "tab")
        await until(lambda: any(not r["open"] for r in app.screen.hits))
        assert {r["name"].split(".")[0] for r in app.screen.hits} == {"main"} and app.screen.hits[-1][
            "name"
        ] == "main"
        await until(lambda: "main       › go" in drawn(app) and "main       › how" in drawn(app))
        assert (
            len(
                {
                    str(app.screen.one(r, False, 80).get_style_at_offset(app.console, 7))
                    for r in app.screen.hits
                }
            )
            == 2
        )  # the name shows which one is open
        await pilot.press(*"kite")
        assert {r["name"].split(".")[0] for r in app.screen.hits} == {"main", "kid"}
        await pilot.press("ctrl+up", "ctrl+up", "ctrl+up")
        assert chosen(app) == "how do kites fly" and [k[::2] for k in app.screen.keys()[:2]] == [
            ("enter", "take it"),
            ("ctrl+g", "open it"),
        ]
        await pilot.press("ctrl+g")
        await until(lambda: app.current == "main-2" and "re: how do kites fly" in screen(app))
        assert (
            app.query_one(Prompt).text == "" and app.here().data["text"] == "how do kites fly"
        )  # it goes there
        await pilot.press("ctrl+r", "tab", *"kites")
        await until(lambda: len(app.screen.hits) == 2)  # a copy has the same messages: they are listed once
        assert all(r["open"] for r in app.screen.hits)
        await pilot.press("ctrl+u", *"kid")  # by the name that the row begins with
        await until(lambda: {r["name"] for r in app.screen.hits} == {"kid"})
        went = []
        app.action_suspend_process = lambda: went.append(1)
        await pilot.press("ctrl+z")
        assert went


@pytest.mark.parametrize("size", [(120, 35), (70, 24), (30, 10), (8, 4)])
async def test_any_terminal(start, size):  # noqa: F811
    sup = await start()
    s = sup.new()
    sup.block(s, {"kind": "user", "text": "what \x1b[31m[bold]is[/] it 日本語 " * 9})
    sup.block(
        s,
        {
            "kind": "text",
            "md": "# It\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nx = 1\n```",
            "state": "done",
        },
    )
    async with Run(sup) as (app, pilot):
        await pilot.resize_terminal(*size)
        await pilot.press("ctrl+r", *"is", "up", "down", "pagedown", "tab", "tab")
        await pilot.pause()
        assert app.screen.has_class("narrow") == (size[0] < 100) and "\x1b" not in drawn(app)
        assert size[0] < 30 or "ctrl+f fork" in drawn(app)


async def test_while_all_conversations_are_read(start):  # noqa: F811
    sup = await start()
    sup.seen = "main"
    s, other = sup.new(), sup.new("other")
    for x, word in (s, "apple"), (other, "pear"):
        for i in range(6):
            sup.block(x, {"kind": "user", "text": f"question {i} about the {word}", "time": 1766000000 + i})
    read = sup.history
    sup.history = lambda name=None: time.sleep(0 if name else 0.6) or read(name)  # it runs in a thread
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+r", "tab", "escape")  # closed before they are there
        await asyncio.sleep(1)
        assert app.typing and not app._notifications
        await pilot.press("ctrl+r", "ctrl+up", "ctrl+up", "tab")
        assert chosen(app) == "question 5 about the apple"  # one row for each conversation
        await until(lambda: "all conversations, loading …" in drawn(app))
        await until(lambda: len(app.screen.hits) == 2)
        assert chosen(app) == "question 5 about the apple"
        await pilot.press("tab")
        assert chosen(app) == "question 3 about the apple" and len(app.screen.hits) == 6


async def test_what_is_gone_when_you_choose_it(start):  # noqa: F811
    sup = await start()
    sup.seen = "main"
    s, other = sup.new(), sup.new("other")
    (
        sup.block(s, {"id": "a", "kind": "user", "text": "an apple"}),
        sup.block(other, {"kind": "user", "text": "a pear"}),
    )
    ui = await Ui.open(sup)
    async with Run(sup) as (app, pilot):
        told = lambda: [n.message for n in app._notifications]
        await pilot.press("ctrl+r")
        sup.tell_clients("blocks", session="main", blocks=[])  # another interface went back
        await until(lambda: not app.blocks["main"])
        await pilot.press("ctrl+g")
        await until(lambda: told() == ["this message is no longer in the conversation"])
        await pilot.press("ctrl+r", "tab", *"pear")
        await until(lambda: app.screen.hits)
        await ui.ask("end", session="other")
        await until(lambda: "other" not in app.sessions)
        await pilot.press("ctrl+g")
        await until(lambda: told()[1:] == ["other was closed meanwhile"])
        assert app.current == "main"


async def test_the_preview_goes_to_a_path_that_is_longer_than_a_line(start):  # noqa: F811
    path = "/data/experiments/2026-12/loader-refactor/seed-3/checkpoints/step-00012000/metrics.json"
    sup = await start()
    sup.block(
        sup.new(),
        {
            "kind": "text",
            "state": "done",
            "md": "\n\n".join(["some words"] * 60 + [f"It is in {path} now."] + ["more"] * 40),
        },
    )
    async with Run(sup) as (app, pilot):
        app.run_command(f"/history {path}")
        await until(
            lambda: (
                isinstance(app.screen, hs.History)
                and "metrics.json" in "".join(x[45:] for x in drawn(app).split("\n")[:-4])
            )
        )


async def test_a_copy_in_the_open_interface(start):  # noqa: F811
    sup = await start({"main": ["re: one"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    ui.send("python", session="main", text="show([{'loss': 0.123}], 'jobs')", quiet=True)
    await until(lambda: any("pane" in b for b in s.blocks.values()))
    fork, go = sup.fork, asyncio.Event()

    async def slow(*args):
        await go.wait()
        return await fork(*args)

    sup.fork = slow
    async with Run(sup) as (app, pilot):
        await pilot.resize_terminal(180, 40)
        await pilot.press("ctrl+r", "down", "ctrl+f")
        await until(lambda: "forking …" in drawn(app))
        go.set()
        await until(lambda: app.current == "main-2" and "forking" not in drawn(app))
        await until(lambda: "0.123" in drawn(app))  # with its pane
        go.clear()
        await pilot.press("ctrl+r", "ctrl+f")
        await until(lambda: "forking …" in drawn(app))
        await pilot.press(*"I ty")  # you go on here, so you stay here
        go.set()
        await until(lambda: "main-3" in app.sessions and "forking" not in drawn(app))
        await pilot.press(*"pe")
        assert app.current == "main-2" and app.query_one(Prompt).text == "I type"
        await app.show_session("main-3")
        assert app.query_one(Prompt).text == "one"


async def test_you_go_on_while_it_goes_back(start):  # noqa: F811
    """All that comes back is in the box of that conversation at once; what you write meanwhile, there or elsewhere, stays."""
    sup = await start({"main": ["re: one", *[lambda body: asyncio.sleep(60)] * 2]})
    sup.seen = "main"
    s, ui = sup.new(), await Ui.open(sup)
    sup.new("other")
    await talk(ui, s, "one")
    back, go = sup.on_back, asyncio.Event()

    async def slow(*args):
        await go.wait()
        return await back(*args)

    sup.on_back = slow
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await app.show_session("other")
        await pilot.press(*"mine")
        await app.show_session("main")
        for elsewhere in True, False:
            go.clear()
            await say(app, pilot, "two")
            await until(lambda: s.busy and "two" in texts(s, "user"))
            await say(app, pilot, "queued")
            await until(lambda: app.unread())
            await pilot.press("ctrl+r", "ctrl+b", "enter")
            await until(lambda: "going back …" in drawn(app) and box.text == "two\nqueued")
            if elsewhere:
                await app.show_session("other")
            else:
                await pilot.press("ctrl+c", *"new")
            go.set()
            await until(lambda: "going back" not in drawn(app))
            assert box.text == ("mine" if elsewhere else "new") and texts(s, "user") == ["one"]
            if elsewhere:
                await app.show_session("main")
                assert box.text == "two\nqueued"
                await pilot.press("ctrl+c")


async def test_a_new_conversation_with_the_name_of_a_closed_one(start):  # noqa: F811
    sup = await start({"exp": ["re: old words"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/new exp")
        await until(lambda: app.current == "exp" and app.session["status"] == "idle")
        await say(app, pilot, "old words")
        await until(lambda: "re: old words" in screen(app) and app.session["status"] == "idle")
        await pilot.press(*"plan", "ctrl+pagedown")
        await until(lambda: app.current == "main")
        app.run_command("/close exp")
        await until(lambda: "exp" not in app.sessions)
        app.run_command("/new exp")
        await until(lambda: app.current == "exp" and "exp" in app.sessions)
        assert "old words" not in screen(app) and app.query_one(Prompt).text == ""


async def test_five_thousand_blocks(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    s.blocks = {
        str(i): {
            "id": str(i),
            "kind": "text" if i % 2 else "user",
            "md" if i % 2 else "text": f"number {i} " + "some words about the sandbox and more\n" * 30,
            "time": i,
        }
        for i in range(5000)
    }
    async with Run(sup) as (app, pilot):
        app.push_screen(hs.History())
        await pilot.pause()
        for query in ("s", "sn", "sndbx", "zzz", "sandbox wrds", "number 4999"):
            t = time.perf_counter()
            app.screen.find(query)
            took = time.perf_counter() - t
            print(f"{query}: {took * 1000:.0f} ms, {len(app.screen.hits)} hits")
            assert took < 0.15  # about 20 ms on a quiet machine
        assert app.screen.row["id"] == "4999"


async def test_arrow_up_has_what_was_said_before(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 3})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    async with Run(sup) as (app, pilot):
        await pilot.press("up")
        assert app.query_one(Prompt).text == "two"
        await pilot.press("up")
        assert app.query_one(Prompt).text == "one"
        await pilot.press("down", "down")
        assert app.query_one(Prompt).text == ""
    assert json.loads(open(s.dir / "messages.jsonl").readlines()[1])["blocks"] == [block(s, "one")]


async def test_ctrl_r_as_in_a_shell(start):  # noqa: F811
    sup = await start({"main": ["re: a", "re: b", "re: c"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        for text in ("pear one", "plum", "pear two"):
            await say(app, pilot, text)
            await until(lambda text=text: text in screen(app) and app.session["status"] == "idle")
        await pilot.press("ctrl+r")
        assert chosen(app) == "pear two"
        await pilot.press("ctrl+r")
        assert chosen(app) == "plum"
        await pilot.press(*"pear")
        assert chosen(app) == "pear two"
        await pilot.press("ctrl+r")
        assert chosen(app) == "pear one"


async def test_btw(start):  # noqa: F811
    """It knows what was said, also of a call that still runs, and that one is not disturbed."""
    aside, log = [], []
    sup = await start(
        {
            "main": [sent(log), {"python": "x = 1\n" + TILL, "wait": 100}, sent(log), sent(log)],
            "btw": [sent(aside)] * 2,
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "one")
        await until(lambda: "re: one" in screen(app) and s.status == "idle")
        await say(app, pilot, "two")
        await until(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
        await say(app, pilot, "/btw which file was it?")
        await until(lambda: "btw" in sup.sessions and "re: which file was it?" in texts(sup.sessions["btw"]))
        assert s.status == "working" and app.current == "main"
        a = sup.sessions["btw"]
        assert (
            a.parent is None
            and "one" in aside[0]
            and "two" in aside[0]
            and "still running this" in aside[0][-3]
        )
        assert "on the side" in aside[0][-2] and aside[0][-1].endswith("which file was it?")
        await until(lambda: "btw: re: which file was it?" in drawn(app))  # in the line of agents
        (sup.root / "go").touch()
        await until(lambda: s.status == "idle")
        await say(app, pilot, "three")
        await until(lambda: "re: three" in texts(s))
        assert "which file" not in str(log[-1])
        app.run_command("/agents btw")
        await until(lambda: app.current == "btw" and "re: which file was it?" in screen(app))


async def test_a_second_question_on_the_side(start):  # noqa: F811
    sup = await start({"main": ["re: 1"], "btw": ["aside"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "one")
        await until(lambda: "re: 1" in screen(app) and s.status == "idle")
        for text in "first", "second":
            await say(app, pilot, f"/btw {text}")
            await until(
                lambda text=text: "btw" in app.sessions and text in texts(sup.sessions["btw"], "user")
            )  # the name is free again
            app.run_command("/agents btw")
            await until(lambda: app.current == "btw")
            await say(app, pilot, "/close")
            await until(lambda: [*app.sessions] == ["main"] and app.current == "main")
        assert (
            sum("first" in str(c["blocks"]) for c in sup.history()) == 1
        )  # and the first one is still there


async def test_closing_goes_back_to_where_it_came_from(start):  # noqa: F811
    sup = await start(
        {n: [sent([])] * 9 for n in ("main", "main-2", "main-3", "main-4", "btw", "third", "other")}
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "apple", "pear")
    async with Run(sup) as (app, pilot):

        async def on(name):
            await until(lambda: app.current == name and app.session and app.session["status"] == "idle")

        async def close(to):
            gone = app.current
            app.run_command("/close")
            await until(lambda: gone not in app.sessions and app.current == to)

        await say(app, pilot, "/btw aside")
        await until(lambda: "btw" in app.sessions)
        await pilot.press("ctrl+r", "ctrl+f")
        await on("main-2")
        await close("main")
        await say(app, pilot, "/new third")
        await on("third")
        await close("main")
        await say(app, pilot, "/new other")
        await on("other")
        app.run_command("/agents btw")  # it is of main, wherever you open it
        await on("btw")
        await close("main")
        await pilot.press("ctrl+r", "ctrl+f")
        await on("main-3")
        await talk(ui, sup.sessions["main-3"], "banana")
        await pilot.press("ctrl+r", "ctrl+f")
        await on("main-4")
        app.run_command("/close main-3")
        await until(lambda: "main-3" not in app.sessions)
        await close("main")


async def test_copies_are_told_apart(start):  # noqa: F811
    sup = await start({n: [sent([])] * 9 for n in ("main", "main-2", "btw")})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "apple", "pear")
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/btw which one")
        await until(lambda: "btw" in app.sessions)
        await pilot.press("ctrl+r", "ctrl+f")
        await until(lambda: app.current == "main-2" and app.session["status"] == "idle")
        await talk(ui, sup.sessions["main-2"], "cherry")
        app.run_command("/agents main")
        await until(lambda: app.current == "main")
        await pilot.press("down")
        await until(lambda: "esc back" in dock(app))
        for name, title in ("main", "apple"), ("btw", "which one"), ("main-2", "cherry"):
            assert re.search(rf"{name} +{title}", dock(app))
        await pilot.press("escape", "ctrl+r", "tab")
        await until(lambda: not app.screen.coming and any(r["name"] == "main-2" for r in app.screen.hits))
        while app.screen.row["name"] != "main-2":
            await pilot.press("up")
        await pilot.press("ctrl+b")
        await until(
            lambda: "main-2" in str(getattr(app.screen, "label", "")) and "cherry" in app.screen.label
        )  # not the one you are in


async def test_a_hit_is_where_the_message_still_is(start):  # noqa: F811
    names = "main", "main-2", "btw"
    sup = await start({n: [sent([])] * 9 for n in names})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "start", "idea walrus")
    async with Run(sup) as (app, pilot):

        async def hit(word):
            await until(lambda: not isinstance(app.screen, hs.History))
            app.run_command(f"/history --all {word}")
            await until(
                lambda: isinstance(app.screen, hs.History) and app.screen.everywhere and not app.screen.coming
            )
            r, keys = app.screen.hits[0], [what for _, _, what in app.screen.keys()]
            await pilot.press("escape")
            return r["name"], keys

        await say(app, pilot, "/btw aside")
        await until(lambda: "btw" in sup.sessions and "re: aside" in texts(sup.sessions["btw"]))
        assert (await hit("walrus"))[0] == "main"
        await ui.ask("back", session="main", block=block(s, "idea walrus"))
        name, keys = await hit("walrus")
        assert name == "btw" and "go there" in keys  # main has it no more
        await talk(ui, s, "cherry")
        cut = block(s, "cherry")
        await ui.ask("back", session="main", block=cut)
        assert (await hit("cherry"))[0] == "main"
    await sup.close()

    sup = await start({n: [sent([])] * 9 for n in names})
    sup.new()
    async with Run(sup) as (app, pilot):
        assert (await hit("start"))[0].startswith("main.")  # where it was said, not a copy
        name, keys = await hit("cherry")
        assert (
            name.startswith("main.") and "open it" not in keys and "fork from there" in keys
        )  # it would open without it


async def test_the_list_that_lane_begins_with(start):  # noqa: F811
    sup = await start({"main": ["re: one"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await sup.close()
    sup = await start()
    app = LaneApp(str(sup.socket), choose="")
    async with app.run_test(size=(120, 40)) as pilot:
        await until(lambda: isinstance(app.screen, hs.History) and app.screen.hits)
        await pilot.press("tab")
        assert (
            app.screen.everywhere and chosen(app) == "one" and "this conversation" not in drawn(app)
        )  # there is none


async def test_a_copy_does_not_hide_what_it_was_made_from(start):  # noqa: F811
    sup = await start({"trunk": ["re: 1"], "btw": ["aside"], "other": ["re: 2"]})
    trunk, other, ui = sup.new("trunk"), sup.new("other"), await Ui.open(sup)
    for x, text in ((trunk, "grow the tree"), (other, "look at the logs")):
        ui.send("user", session=x.name, text=text)
        await until(lambda x=x, text=text: text in texts(x, "user") and x.status == "idle")
    async with Run(sup) as (app, pilot):
        app.run_command("/agents trunk")
        await until(lambda: app.current == "trunk")
        await say(app, pilot, "/btw which leaf?")
        await until(lambda: "btw" in sup.sessions and "aside" in texts(sup.sessions["btw"]))
        for close in (False, True):
            if close:
                await say(app, pilot, "/close trunk")
                await until(lambda: "trunk" not in sup.sessions)
            await pilot.press("ctrl+r", "tab")
            await until(lambda: isinstance(app.screen, hs.History) and not app.screen.coming)
            assert len(app.screen.hits) == 3 and any(r["text"] == "grow the tree" for r in app.screen.hits)
            await pilot.press(*"tree")
            await until(lambda: len(app.screen.hits) == 1)  # a search finds the same message once
            await pilot.press("escape")


async def test_a_key_acts_on_what_was_typed_before_it(start):  # noqa: F811
    """Over ssh, or if you type fast, letters and Enter come at once."""
    sup = await start()
    s = sup.new()
    for i, text in enumerate(("apple pie", "banana bread")):
        sup.block(s, {"kind": "user", "text": text, "time": 1766000000 + i})
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+r")
        for k in (*"apple", "enter"):
            app.post_message(Key(k, k if len(k) == 1 else None))
        await until(lambda: app.typing and app.query_one(Prompt).text)
        assert app.query_one(Prompt).text == "apple pie"
        app.run_command("/settings")
        await until(lambda: getattr(app.screen, "rows", None))
        for k in (*"theme", "enter"):
            app.post_message(Key(k, k if len(k) == 1 else None))
        await until(lambda: app.screen.do)
        assert app.screen.row["id"] == "theme"


async def test_all_conversations_have_one_row_each(start):  # noqa: F811
    sup = await start({"main": ["re: 1", "re: 2"], "other": ["re: 3"]})
    sup.seen = "main"
    s, ui = sup.new(), await Ui.open(sup)
    o = sup.new("other")
    for x, text in ((s, "build the parser"), (o, "look at the logs"), (s, "now the tests")):
        ui.send("user", session=x.name, text=text)
        await until(lambda x=x, text=text: text in texts(x, "user") and x.status == "idle")
    async with Run(sup) as (app, pilot):
        app.run_command("/history --all")
        await until(
            lambda: isinstance(app.screen, hs.History) and not app.screen.coming and len(app.screen.hits) == 2
        )
        await until(lambda: "build the parser  … now" in drawn(app) and "look at the logs" in drawn(app))
        await pilot.press(*"parser")
        assert chosen(app) == "build the parser"
        await pilot.press(*["backspace"] * 6, "ctrl+r", "enter")
        await until(lambda: app.current == "other")
        assert app.typing  # you can write at once
        await ui.ask(
            "back", session="main", block=block(s, "build the parser")
        )  # to before all that was said there
        app.run_command("/history --all")
        await until(
            lambda: (
                isinstance(app.screen, hs.History)
                and not app.screen.coming
                and [r["name"] for r in app.screen.hits] == ["main", "other"]
            )
        )
        await pilot.press("ctrl+r", "enter")
        await until(lambda: app.current == "main")
