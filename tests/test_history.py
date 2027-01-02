"""The history: its screen, and going back or making a copy from any message, on a real supervisor with real sessions."""

import asyncio
import re
import threading
import time

from test_agents_ui import dock
from test_review_ui import typed
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run, say, screen
from textual.events import Key

from lane.core import past
from lane.ui import history as hs
from lane.ui.app import Prompt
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


async def test_resume_in_the_middle_and_into_what_was_cut(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 9})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two", "three")
    old = block(s, "three")

    got = await ui.ask("back", session="main", block=block(s, "two"))
    assert got["text"] == "two" and texts(s) == ["re: one"] and texts(s, "user") == ["one"]
    assert [b.get("md") or b.get("text") for b in ui.of("blocks")[-1]["blocks"]] == ["one", "re: one"]
    await talk(ui, s, "other")
    assert len(log) == 4  # nothing has started by itself
    assert log[-1][:2] == ["one", "re: one"] and log[-1][2].startswith(GOES_ON) and log[-1][3:] == ["other"]
    ui.send("user", text="one")  # the same words again: another message
    await until(lambda: texts(s).count("re: one") == 2 and s.status == "idle")
    assert len(log[-1]) == 6 and str(log[-1]).count(GOES_ON) == 1  # said once
    await ui.ask("back", session="main", block=block(s, "one"))
    assert texts(s, "user") == ["one", "other"]

    got = await ui.ask("back", session="main", block=old)  # what was cut is still there
    assert got["text"] == "three" and texts(s) == ["re: one", "re: two"]
    await talk(ui, s, "four")
    assert log[-1][:4] == ["one", "re: one", "two", "re: two"]
    assert "other" not in str(log[-1]) and str(log[-1]).count(GOES_ON) == 1
    answer = next(i for i, b in s.blocks.items() if b.get("md") == "re: one")
    got = await ui.ask("back", session="main", block=answer)  # after an answer
    assert got["text"] == "" and texts(s, "user") == ["one"] and texts(s) == ["re: one"]
    said = (await ui.ask("history", session="main"))["conversations"][0]["blocks"]
    assert [(b["text"], b["cut"]) for b in said if b["kind"] == "user" and not b["cut"]] == [("one", False)]
    assert {b["text"] for b in said if b["kind"] == "user" and b["cut"]} == {
        "one",
        "two",
        "three",
        "other",
        "four",
    }
    first = next(b["id"] for b in rows(s, "blocks.jsonl") if b.get("text") == "one")
    await ui.ask("back", session="main", block=first)
    assert not s.blocks


async def test_after_a_restart_nothing_cut_comes_back(start):  # noqa: F811
    """But what it cost stays."""
    log = []
    paid = lambda text: {
        "message": {"role": "assistant", "content": text},
        "finish": "stop",
        "usage": {"input": 9, "output": 1, "cost": 1.0},
    }
    sup = await start({"main": [paid("re: one"), paid("re: two"), paid("re: three")]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two", "three")
    await ui.ask("back", session="main", block=block(s, "two"))
    await sup.close()
    sup = await start({"main": [sent(log)]})
    s = sup.new(resume=True)
    assert texts(s, "user") == ["one"] and texts(s) == ["re: one"]
    assert (s.earlier["cost"], s.earlier["input"], s.context) == (3, 27, 10)
    ui = await Ui.open(sup)
    await talk(ui, s, "next")
    assert log[-1][:2] == ["one", "re: one"] and "two" not in str(log[-1]) and log[-1][2].startswith(GOES_ON)
    assert (await ui.ask("back", session="main", block=block(s, "three")))["text"] == "three"
    assert texts(s) == ["re: one", "re: two"]


async def test_resume_before_a_shortening(start):  # noqa: F811
    """To before it, to the very call that did it, and the same in a copy."""
    log, shorten = [], {"python": "from lane.live import compact\nprint('it ran', compact.compact(5))"}
    sup = await start({"main": [sent(log), sent(log), shorten, *[sent(log)] * 9]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one", "two " + "word " * 9000)
    ui.send("user", text="three")
    await until(lambda: len(log) == 3 and s.status == "idle")
    await talk(ui, s, "four")
    assert "was shortened" in log[-1][0]
    a = sup.sessions[(await ui.ask("fork", session="main", block=block(s, "four")))["name"]]  # after it
    call = next(m["blocks"][0] for m in rows(s, "messages.jsonl") if m.get("tool_calls"))
    await ui.ask("back", session="main", block=call)
    assert any("it ran" in m["content"] for m in past.messages(rows(s, "messages.jsonl")))
    before = block(s, "three")
    await ui.ask("back", session="main", block=before)
    await talk(ui, s, "again")
    assert log[-1][0] == "one" and log[-1][2].startswith("two word") and len(log[-1]) == 6
    await until(lambda: a.status == "idle")
    assert (await ui.ask("back", session=a.name, block=before))[
        "text"
    ] == "three"  # the copy has the past, too
    assert past.messages(rows(a, "messages.jsonl"))[1]["content"] == "one"


def earlier(s):
    """What is in the conversation was there some seconds ago: the times of blocks are whole seconds."""
    for b in s.blocks.values():
        b["time"] -= 2


async def test_resume_while_a_call_runs(start):  # noqa: F811
    log = []
    slow = {"python": f"x = 5\nbg(bash, 'sleep 60', name='dev')\nprint('begun')\n{TILL}", "wait": 100}
    sup = await start({"main": [sent(log), slow, sent(log)]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    earlier(s)
    ui.send("user", session="main", text="two")
    await until(lambda: any(j["name"] == "dev" for j in s.jobs))
    ui.send("user", session="main", text="queued")
    await until(lambda: s.unread)
    got = await ui.ask("back", session="main", block=block(s, "two"))
    assert got["text"] == "two\nqueued"  # you have both again
    await until(lambda: s.status == "paused")
    assert texts(s, "user") == ["one"] and not s.pending and not s.unread
    await talk(ui, s, "three")
    assert len(log) == 2 and len(log[-1]) == 4  # no half turn, and the queued one has not begun one
    assert "running now: job dev]" in log[-1][2] and "queued" not in str(log[-1])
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
    ui.send("bash", session="main", text="until [ -e go ]; do sleep 0.02; done; echo later; touch ended")
    await until(lambda: len(s.blocks) == 4)
    await ui.ask("back", session="main", block=block(s, "re: one"))
    assert not [b for b in s.blocks.values() if b["kind"] == "tool"]
    (sup.root / "go").touch()
    await until((sup.root / "ended").exists)
    ui.send("bash", session="main", text="echo now")
    await until(lambda: done() == ["now"])
    await talk(ui, s, "two")
    assert "echo now" in str(log[-1]) and not any(x in str(log[-1]) for x in ("first", "later"))


async def test_messages_that_came_as_one_go_together(start):  # noqa: F811
    go = asyncio.Event()

    async def wait(body=None):
        await go.wait()
        both = (
            "import time\nfrom lane.live import attention\nwhile len(attention.inbox) < 2: time.sleep(0.01)"
        )
        return {"python": both}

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
    work = {"say": "I look", "python": "def f(): return 7\ny = [1, 2]\n" + TILL, "wait": 100}
    sup = await start(
        {"main": [sent(log), work, sent(log), sent(log)], "main-2": [sent(copy)] * 3, "main-3": [sent(copy)]}
    )
    s, ui = sup.new(), await Ui.open(sup)
    tools = lambda x: [b for b in x.blocks.values() if b["kind"] == "tool"]
    await talk(ui, s, "one")
    ui.send("python", session="main", text="z = {'a': 1}\ndef g(): return 8", quiet=True)
    ui.send("bash", session="main", text="mkdir sub; cd sub; export RUN=7")
    await until(lambda: [b["state"] for b in tools(s)] == ["done"] * 2)
    (s.dir / "lib/mine.py").write_text("n = 3\n")
    ui.send("user", session="main", text="two")
    await until(lambda: len(tools(s)) == 3 and "I look" in texts(s))
    before = (s.dir / "messages.jsonl").read_text()
    got = await ui.ask("fork", session="main", block=block(s, "two"))
    a = sup.sessions[got["name"]]
    assert got == {**got, "name": "main-2", "text": "two"} and a.parent is None
    assert texts(a) == ["re: one"] and texts(a, "user") == ["one"]
    assert s.status == "working" and (s.dir / "messages.jsonl").read_text() == before
    await until(lambda: a.status == "idle")
    ui.send("python", session="main-2", text="import mine\nprint(z, g(), mine.n)")
    await until(lambda: tools(a)[-1].get("output") == "{'a': 1} 8 3")
    ui.send("bash", session="main-2", text="pwd; echo $RUN; basename $LANE_JOB")
    await until(lambda: tools(a)[-1].get("output") == f"{s.root}/sub\n7\n{a.dir.name}")  # its shell, too
    await talk(ui, a, "else")
    told = next(x for x in copy[-1] if x.startswith("[You are now main-2, a copy of 'main'"))
    assert copy[-1][:2] == ["one", "re: one"] and "variables are as they are now" in told
    b = sup.sessions[(await ui.ask("fork", session="main", block=None))["name"]]  # with the call that runs
    call = tools(b)[-1]
    assert call["state"] != "running" and "still running" in call["output"] and "I look" in texts(b)
    await talk(ui, b, "and this")
    assert call["output"] in copy[-1]  # the agent reads the same
    (sup.root / "go").touch()
    await until(lambda: s.status == "idle")  # it went on
    await talk(ui, s, "three")
    assert log[-1][2].endswith("two") and "else" not in str(log[-1]) and "main-2" not in str(log[-1])
    assert not (s.dir / "fork").exists() or not list((s.dir / "fork").iterdir())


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
    await sup.drop(s)
    await sup.close()
    sup = await start({"main-2": [sent(log)] * 3, "main-3": [sent(log)]})
    sup.new()
    ui = await Ui.open(sup)
    old = s.dir
    files = {f.name: f.read_bytes() for f in old.iterdir() if f.is_file()}
    said = {c["folder"]: c for c in (await ui.ask("history"))["conversations"]}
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


SLEEPS = {"python": "import time; time.sleep(60)", "wait": 100}  # needs a second or two to be stopped


async def busy(ui, s, text):
    """Send this, and wait until the call that answers it runs."""
    ui.send("user", session=s.name, text=text)
    await until(lambda: any(b["kind"] == "tool" and b["state"] == "running" for b in s.blocks.values()))
    await asyncio.sleep(0.2)  # in its C call


async def test_what_you_send_while_it_still_goes_back(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log), SLEEPS, *[sent(log)] * 2]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await busy(ui, s, "two")
    first = asyncio.create_task(ui.ask("back", session="main", block=block(s, "one")))
    await until(lambda: s.asked)
    back = asyncio.create_task(
        ui.ask("back", session="main", block=block(s, "two"))
    )  # another choice: the last one counts
    await until(lambda: len(s.asked) == 2 or first.done())
    ui.send("user", session="main", text="new")
    await back
    assert "another place" in (await first)["error"]
    await until(lambda: "re: new" in texts(s) and s.status == "idle")
    assert log[-1][:2] == ["one", "re: one"] and "new" in log[-1][-1] and "two" not in str(log[-1])
    assert texts(s, "user") == ["one", "new"]
    kept = past.blocks(rows(s, "blocks.jsonl"))[0].values()
    assert [b.get("text") for b in kept if b["kind"] == "user"] == ["one", "new"]


async def test_its_process_ends_while_it_goes_back(start):  # noqa: F811
    sup = await start({"main": ["re: one", SLEEPS]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    await busy(ui, s, "two")
    back = asyncio.create_task(ui.ask("back", session="main", block=block(s, "two")))
    await until(lambda: s.asked)
    ui.send("restart", session="main")
    assert "has ended before" in (await back)["error"] and not s.asked


async def test_back_in_a_copy_to_before_it_was_made(start):  # noqa: F811
    """Here in a copy of a copy: it does not take itself for one of the others."""
    log = []
    sup = await start({n: [sent(log)] * 3 for n in ("main", "main-2", "main-3")})
    s, ui = sup.new(), await Ui.open(sup)
    for name, text in ("main-2", "one"), ("main-3", "two"):
        await talk(ui, s, text)
        assert (await ui.ask("fork", session=s.name, block=None))["name"] == name
        s = sup.sessions[name]
    await until(lambda: s.status == "idle")
    await ui.ask("back", session="main-3", block=block(s, "re: two"))
    assert "You are main-3, an agent" in past.messages(rows(s, "messages.jsonl"))[0]["content"]
    await talk(ui, s, "three")
    assert log[-1][-1] == "three" and "two" in log[-1] and "You are now main-2" not in str(log[-1])
    await ui.ask("back", session="main-3", block=block(s, "one"))  # to before the first copy, too
    assert not texts(s, "user")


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
    """And a cell of yours that still runs stands where you began it."""
    shows = {"python": "show([{'a': 1}])\nagent('x', name='kid').wait(20)"}
    sup = await start({"main": [shows, "re: one", "re: two", "re: three"], "kid": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    ui.send("python", session="main", text=f"{TILL}\nprint('RESULT')")
    await until(lambda: any(b.get("state") == "running" for b in s.blocks.values()))
    await talk(ui, s, "two")
    before = list(s.blocks)
    await talk(ui, s, "three")
    await ui.ask("back", session="main", block=block(s, "three"))
    assert list(s.blocks) == before
    assert [b["kind"] for b in s.blocks.values()] == [
        *("user", "text", "tool", "table", "agent", "text"),
        *("tool", "user", "text"),
    ]
    (sup.root / "go").touch()
    await until(lambda: any(b.get("output") == "RESULT" for b in s.blocks.values()))


async def test_what_it_had_read_after_the_place_is_not_known(start):  # noqa: F811
    """You change a file, the agent reads that, and you go back to before it did, or make a copy there: it must not write its old text over your change."""
    old = {"python": "open('a.txt', 'w').write('from memory')"}
    sup = await start(
        {
            "main": [
                {"python": "print(open('a.txt').read(), open('b.txt').read())"},
                "re: one",
                {"python": "print(open('a.txt').read())"},
                "re: two",
                *[old, "re: three"],
            ],
            "main-2": [old, "re: three"],
        }
    )
    a, b = sup.root / "a.txt", sup.root / "b.txt"
    a.write_text("mine\n"), b.write_text("b\n")
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    a.write_text("mine\nand yours\n")
    await asyncio.sleep(1.1)  # the times of blocks are whole seconds
    await talk(ui, s, "two")
    copy = sup.sessions[(await ui.ask("fork", session="main", block=block(s, "two")))["name"]]
    await ui.ask("back", session="main", block=block(s, "two"))
    for x in copy, s:
        await talk(ui, x, "three")
        said = str([b.get("output") for b in x.blocks.values()])
        assert a.read_text() == "mine\nand yours\n", x.name
        assert "a.txt was changed by you or somebody else, in the part of the conversation" in said, x.name
    assert "+and yours" in said  # the difference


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
    await asyncio.sleep(0.3)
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
    ends = "until [ -e both ]; do sleep 0.05; done"
    log, begin = [], {"python": f"a = agent('look', name='kid')\nj = bg(bash, {ends!r}, name='train')"}
    sup = await start(
        {
            # it is told of both at once, or of one after the other
            "main": [begin, "I wait for both", *[sent(log)] * 4],
            "kid": [{"bash": ends}, "THE REPORT"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "I wait for both" in texts(s))
    (sup.root / "both").touch()
    await until(lambda: sup.sessions["kid"].reported and not s.jobs)
    await until(lambda: s.status == "idle" and not s.waiting_for and not s.pending)
    for text in "and?", "and now?":  # the second time only the line of the first one can say it
        await ui.ask("back", session="main", block=block(s, "I wait for both"))
        ui.send("user", session="main", text=text)
        await until(lambda: log and text in log[-1][-1] and s.status == "idle")
        assert "kid (done)" in log[-1][-2] and "train (ok)" in log[-1][-2]


async def test_going_back_in_an_agent_that_waits(start):  # noqa: F811
    """It is held back then: neither its job nor its timer wakes it, and it has not finished."""
    waits = "bg(bash, 'sleep 30')\nt = loop.timer(0.1, lambda: wake('look'), repeat=True)\nt['at'] += 60"
    sup = await start(
        {
            "main": [{"python": "agent('look', name='kid')"}, "I wait"],
            "kid": [{"python": waits}, "I wait, too", "re: go on"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].waiting_for)
    kid = sup.sessions["kid"]
    await until(
        lambda: (kid.dir / "blocks.jsonl").exists() and "I wait, too" in str(rows(kid, "blocks.jsonl"))
    )
    await ui.ask("back", session="kid", block=block(kid, "I wait, too"))
    await until(lambda: not kid.waiting_for)
    assert kid.jobs and kid.timers == 1 and kid.status == "paused"
    assert not kid.reported and texts(s) == [None, "I wait"]
    ui.send("user", session="kid", text="go on")
    await until(lambda: "re: go on" in texts(kid))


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


async def test_a_name_that_an_agent_had(start):  # noqa: F811
    sup = await start(
        {
            "exp": [{"python": "agent('look', name='tests').wait(20)"}, "re: go", "re: and now"],
            "tests-2": ["it has looked"],
            "tests": ["it has looked"],
        }
    )
    sup.new()
    s, ui = sup.new("exp"), await Ui.open(sup)
    await talk(ui, s, "go")
    await ui.ask("end", session="exp")
    for name, got in (
        ("tests", "tests"),
        ("all", "all-2"),
        ("データ", "agent"),
    ):  # `/stop all` means all of them
        assert (await ui.ask("new", name=name))["name"] == got
    await ui.ask("bring", name="exp")
    assert sup.sessions["tests-2"].parent == "exp" and texts(sup.sessions["tests-2"]) == ["it has looked"]
    await talk(ui, sup.sessions["exp"], "and now")
    assert "[your agent tests is called tests-2 now]" in str(rows(sup.sessions["exp"], "messages.jsonl"))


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
    assert found("turnpy", "see turn.py") == ["see turn.py"] and found("/new(", "run /new( now")
    assert not found("zzz", *said) and found("ab", "a b", "a\nb") == []
    assert hs.line("first\n\n- the **second** place\nlast", ["secnd", "place"]) == "the second place"
    assert hs.line("İ" * 50 + "\nfoo target\nbar", ["target"]) == "foo target"
    text = "the SandBox"
    assert "".join(text[a:b] for a, b in hs.marks(text, ["sndbx"])) == "SndBx"


def test_no_search_takes_long():
    """A bad pattern takes minutes."""
    lines = (
        "=" * 78 + " 3 passed",
        "|" + "-" * 80 + "|",
        "0" * 60,
        "A" * 200,
        "/usr/lib/aaaa/aaaaaaa/aaaaaaaaaaaaaaaa",
    )
    odd = (
        "-------------->",
        "=" * 40,
        "=" * 14 + "x",
        "0" * 13 + "1",
        "a" * 19 + "b",
        "(",
        "[",
        "\\",
        "x" * 3000,
    )
    long = '{"score":1,"split":"test"},' * 7000, "sX/1" * 50_000
    t = time.perf_counter()
    for texts_, queries in (lines, odd), (long, ("san", "sandbox", "spltst", "ssss")):
        for query in queries:
            found(query, *texts_)
            [(hs.line(x, [query]), hs.marks(x, [query])) for x in texts_]
    assert time.perf_counter() - t < 10


def test_a_search_in_parts_comes_to_an_end():
    texts_ = Texts(f"{i} {'sand ' * 300}snd_box" for i in range(40))
    rounds = []
    while not rounds or texts_.more:
        rounds.append(texts_.near(["sndbox"], 30, 1e-9))
        assert set(rounds[-1]) >= set(rounds[-2:][0]) and len(rounds) < 50
    assert len(rounds) > 1 and rounds[-1] == [*range(30)] == texts_.near(["sndbox"], 30)
    assert texts_.near(["sndboxes"], 30) == [] and texts_.near(["sndbo"], 40) == [*range(40)]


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
        await pilot.press("ctrl+r")  # as in a shell
        assert chosen(app) == "two pears"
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
        await pilot.press("slash")
        shown = app.screen
        await shown.query_one("#said").remove()  # as while it closes
        shown.preview(shown.at, shown.words)
        await pilot.press("escape")
        await pilot.press(*"/plums", "enter")  # you are in the conversation, and so this goes there, too
        await until(lambda: app.here() and app.here().data.get("md") == "re: three plums")
        await pilot.press(*"/two pears", "up", "enter")
        await until(lambda: app.here() and app.here().data.get("text") == "two pears")
        assert app.query_one(Prompt).text == "a draft"
        await pilot.press("ctrl+r")
        assert chosen(app) == "one apple"  # the one before it
        await pilot.press("escape", "ctrl+r", *"aple")
        assert chosen(app) == "re: one apple" and len(app.screen.hits) == 2
        await until(lambda: "this conversation, 2 of 6" in drawn(app) and "rewind to there" in drawn(app))
        await pilot.press("ctrl+r")
        assert chosen(app) == "one apple"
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
        await until(lambda: "re: one apple" in screen(app))
        assert app.query_one(Prompt).past[-1] == "a draft" and app.typing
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


async def test_enter_takes_it_into_your_message(start):  # noqa: F811
    """Arrow up has what was said before the interface was opened, and the history also answers and other conversations."""
    sup = await start({"main": ["re: 1", "re: 2"], "other": ["one\n\n- two"]})
    sup.seen = "main"
    s, ui = sup.new(), await Ui.open(sup)
    o = sup.new("other")
    for x, text in ((s, "first"), (s, "build the parser\nand test it"), (o, "look at the logs")):
        ui.send("user", session=x.name, text=text)
        await until(lambda x=x, text=text: text in texts(x, "user") and x.status == "idle")
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await until(lambda: "re: 2" in screen(app))
        await pilot.press("up")
        assert box.text == "build the parser\nand test it"
        await pilot.press("up", "up")  # over its first line
        assert box.text == "first"
        await pilot.press("ctrl+c", *"so: ", "ctrl+r", "enter")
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
    """Far down in a message so long that only a part of it is drawn in the list."""
    sup = await start()
    s = sup.new()
    sup.block(s, {"kind": "user", "text": "tell me all"})
    long = "\n\n".join(f"paragraph {i} of many" + " with the needle" * (i == 900) for i in range(1000))
    sup.block(s, {"kind": "text", "state": "done", "md": long})
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+r", *"needle")
        await until(lambda: "with the needle" in drawn(app))
        assert len(app.screen.query_one("#said").content.plain) < len(long) / 2
        await pilot.press("ctrl+g")
        await until(lambda: app.here() and "with the needle" in drawn(app))


async def test_all_conversations(start):  # noqa: F811
    log = []
    sup = await start({"main": [sent(log)] * 2})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "how do kites fly")
    await sup.drop(s)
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
        assert {r["name"] for r in app.screen.hits} == {"main"} and app.screen.hits[-1]["name"] == "main"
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


async def test_any_small_terminal(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    sup.block(s, {"kind": "user", "text": "what \x1b[31m[bold]is[/] it 日本語 " * 9})
    md = "# It\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nx = 1\n```"
    sup.block(s, {"kind": "text", "md": md, "state": "done"})
    async with Run(sup) as (app, pilot):
        for size in (30, 10), (8, 4):
            await pilot.resize_terminal(*size)
            await pilot.press("ctrl+r", *"is", "up", "down", "pagedown", "tab", "tab")
            await pilot.pause()
            assert "\x1b" not in drawn(app) and (size[0] < 30 or "ctrl+f fork" in drawn(app)), size
            await pilot.press("escape")


async def test_while_all_conversations_are_read(start):  # noqa: F811
    sup = await start()
    sup.seen = "main"
    s, other = sup.new(), sup.new("other")
    for x, word in (s, "apple"), (other, "pear"):
        for i in range(6):
            sup.block(x, {"kind": "user", "text": f"question {i} about the {word}", "time": 1766000000 + i})
    read, go, ended = sup.history, threading.Event(), []

    def slow(name=None):  # it runs in a thread
        if not name:
            go.wait(9)
            ended.append(1)
        return read(name)

    sup.history = slow
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+r", "tab", "escape")  # closed before they are there
        go.set()
        await until(lambda: ended)
        await pilot.pause(0.2)
        assert app.typing and not app._notifications
        go.clear()
        await pilot.press("ctrl+r", "ctrl+up", "ctrl+up", "tab")
        assert chosen(app) == "question 5 about the apple"  # one row for each conversation
        await until(lambda: "all conversations, loading …" in drawn(app))
        go.set()
        await until(lambda: len(app.screen.hits) == 2)
        assert chosen(app) == "question 5 about the apple"
        await pilot.press("tab")
        assert chosen(app) == "question 3 about the apple" and len(app.screen.hits) == 6


async def test_what_is_gone_when_you_choose_it(start):  # noqa: F811
    sup = await start({"main": ["re: one", "re: two"], "other": ["re: a pear"]})
    sup.seen = "main"
    s, other, ui = sup.new(), sup.new("other"), await Ui.open(sup)
    await talk(ui, s, "one", "two")
    await talk(ui, other, "a pear")
    async with Run(sup) as (app, pilot):
        told = lambda: [n.message for n in app._notifications]
        await until(lambda: "re: two" in screen(app))
        await pilot.press("ctrl+r")
        await ui.ask("back", session="main", block=block(s, "two"))  # another interface goes back
        await until(lambda: "two" not in screen(app) and "re: one" in screen(app))
        await pilot.press("ctrl+g")
        await until(lambda: told() == ["this message is no longer in the conversation"])
        await pilot.press("ctrl+r")
        await until(lambda: any(r["cut"] for r in app.screen.hits))
        await pilot.press("tab", *"pear")
        await until(lambda: app.screen.hits and app.screen.row["name"] == "other")
        await ui.ask("end", session="other")
        await until(lambda: "other" not in app.sessions)
        await pilot.press("ctrl+g")
        await until(lambda: told()[1:] == ["other was closed meanwhile"])
        assert app.current == "main"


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
    """It has nothing of that one: not its messages, nor your draft, nor the values of its plugins, which are there if you open that one again."""
    sup = await start(
        {"exp": [{"python": "from lane.api import ui; ui.set('todo', 'OLD')"}, "re: old words"]}
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/new exp")
        await until(lambda: app.current == "exp" and app.session["status"] == "idle")
        await say(app, pilot, "old words")
        await until(lambda: "re: old words" in screen(app) and app.session["status"] == "idle")
        for resume in True, False:
            await pilot.press(*"plan", "ctrl+pagedown")
            await until(lambda: app.current == "main")
            app.run_command("/close exp")
            await until(lambda: "exp" not in app.sessions)
            await app.ask("new", name="exp", resume=resume)
            await until(lambda: "exp" in app.sessions)
            await app.show_session("exp")
            await until(lambda r=resume: ("re: old words" in screen(app)) == r)
            assert app.state.get("todo") == ("OLD" if resume else None)
        assert app.query_one(Prompt).text == ""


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
        assert s.status == "working" and app.current == "main" and sup.sessions["btw"].parent is None
        assert "one" in aside[0] and "two" in aside[0] and "still running this" in aside[0][-3]
        assert "on the side" in aside[0][-2] and aside[0][-1].endswith("which file was it?")
        await until(lambda: "btw: re: which file was it?" in drawn(app))  # in the line of agents
        (sup.root / "go").touch()
        await until(lambda: s.status == "idle")
        await say(app, pilot, "three")
        await until(lambda: "re: three" in texts(s))
        assert "which file" not in str(log[-1])
        app.run_command("/agents btw")
        await until(lambda: app.current == "btw" and "re: which file was it?" in screen(app))
        await say(app, pilot, "/close")
        await until(lambda: [*app.sessions] == ["main"] and app.current == "main")
        await say(app, pilot, "/btw and who?")  # the name is free again
        await until(lambda: "btw" in sup.sessions and "re: and who?" in texts(sup.sessions["btw"]))
        assert (
            sum("which file" in str(c["blocks"]) for c in sup.history()) == 1
        )  # the first one is still there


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
        await on("main-2")
        await talk(ui, sup.sessions["main-2"], "banana")
        await pilot.press("ctrl+r", "ctrl+f")
        await on("main-3")
        app.run_command("/close main-2")
        await until(lambda: "main-2" not in app.sessions)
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
            await until(lambda n=name, t=title: re.search(rf"{n} +{t}", dock(app)))
        await pilot.press("escape", "ctrl+r", "tab")
        await until(lambda: not app.screen.coming and any(r["name"] == "main-2" for r in app.screen.hits))
        while app.screen.row["name"] != "main-2":
            await pilot.press("up")
        await pilot.press("ctrl+b")
        await until(
            lambda: "main-2" in str(getattr(app.screen, "label", "")) and "cherry" in app.screen.label
        )  # not the one you are in


async def test_a_hit_is_where_the_message_still_is(start):  # noqa: F811
    """Copies have the same messages: each is found once, and a list of all conversations has them all."""
    names = "main", "main-2", "btw"
    sup = await start({n: [sent([])] * 9 for n in names})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "start", "idea walrus")
    async with Run(sup) as (app, pilot):

        async def hits(word):
            await until(lambda: not isinstance(app.screen, hs.History))
            app.run_command(f"/history --all {word}")
            await until(
                lambda: isinstance(app.screen, hs.History) and app.screen.everywhere and not app.screen.coming
            )
            got, keys = [r["name"] for r in app.screen.hits], [what for _, _, what in app.screen.keys()]
            await pilot.press("escape")
            return got, keys

        await say(app, pilot, "/btw aside")
        await until(lambda: "btw" in sup.sessions and "re: aside" in texts(sup.sessions["btw"]))
        assert {*(await hits(""))[0]} == {"main", "btw"} and {*(await hits("walrus"))[0]} == {"main"}
        await ui.ask("back", session="main", block=block(s, "idea walrus"))
        got, keys = await hits("walrus")
        assert got[0] == "btw" and "go there" in keys  # main has it no more
        await talk(ui, s, "cherry")
        await ui.ask("back", session="main", block=block(s, "cherry"))
        assert (await hits("cherry"))[0][0] == "main"
    await sup.drop(s)
    await sup.close()

    sup = await start({n: [sent([])] * 9 for n in names})
    sup.new()
    async with Run(sup) as (app, pilot):
        assert (await hits("start"))[0][0] == "main"  # where it was said, not a copy
        got, keys = await hits("cherry")
        assert got[0] == "main" and "open it" not in keys and "fork from there" in keys  # without it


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
