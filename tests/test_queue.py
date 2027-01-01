"""What you send while an agent works: it waits in one queue, whatever it is, until it is due, is held back, or you take it back."""

import asyncio
import json

from test_agents_ui import Run, log, screen
from test_keys import status
from test_supervisor import Ui, start, until  # noqa: F401

from lane.ui.app import LaneApp, Prompt

WORK = {"bash": "until test -e go; do sleep 0.05; done"}


async def send(app, pilot, text, key="alt+enter"):
    app.query_one(Prompt).text = text
    await pilot.press(key)


async def working(s):
    await until(
        lambda: (
            s.status == "working"
            and any(b.get("state") == "running" and b.get("tool") for b in s.blocks.values())
        )
    )


def texts(s):
    return [b["md"] for b in s.blocks.values() if b["kind"] == "text" and b.get("md")]


def waits(s):
    return [b["text"] for b in s.unread]


async def test_commands_of_the_interface_wait_too(start):  # noqa: F811
    """Also /quit: you leave when the work is done."""
    levels, left = [], []
    sup = await start(
        {
            "main": [
                WORK,
                "first",
                lambda b: levels.append(sup.sessions["main"].thinking) or "second",
                WORK,
                "third",
            ]
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        app.exit = lambda *a, **kw: left.append(texts(s))
        await send(app, pilot, "go", "enter")
        await working(s)
        lines = ["/thinking low", "and now?", "/new other"]
        for line in lines:
            await send(app, pilot, line)
        await until(lambda: waits(s) == lines)
        await asyncio.sleep(0.2)
        assert s.thinking != "low" and app.current == "main"
        (sup.root / "go").touch()
        await until(lambda: app.current == "other" and not s.unread)
        assert levels == ["low"] and texts(s) == ["first", "second"]
        (sup.root / "go").unlink()
        await app.show_session("main")
        await send(app, pilot, "go on", "enter")
        await working(s)
        await send(app, pilot, "/quit")
        await until(lambda: waits(s) == ["/quit"])
        (sup.root / "go").touch()
        await until(lambda: left)
        assert left[0] == ["first", "second", "third"]


async def test_a_command_waits_until_you_see_its_conversation(start):  # noqa: F811
    sup = await start({"main": [WORK, "first"]})
    s = sup.new()
    sup.new("other")
    sup.seen = "main"
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "go", "enter")
        await working(s)
        await send(app, pilot, "/thinking low")
        await until(lambda: waits(s))
        await app.show_session("other")
        (sup.root / "go").touch()
        await until(lambda: texts(s) == ["first"])
        await asyncio.sleep(0.3)
        assert waits(s) == ["/thinking low"] and sup.sessions["other"].thinking != "low"
        await app.show_session("main")
        await until(lambda: s.thinking == "low" and not s.unread)
        assert sup.sessions["other"].thinking != "low"


async def test_messages_that_wait_are_answered_together(start):  # noqa: F811
    """Up to the next command, which runs in between. A stop ends the turn, so the next one is due."""
    sup = await start({"main": [WORK, "answer A", "answer B", "answer C", WORK, "answer D"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await working(s)
    for op, text in ("user", "apples"), ("user", "pears"), ("bash", "echo ran"), ("user", "plums"):
        ui.send(op, text=text, later=True)
    await until(lambda: len(s.unread) == 4)
    (sup.root / "go").touch()
    await until(lambda: texts(s) == ["answer A", "answer B", "answer C"] and s.rests)
    said = [json.loads(x) for x in (s.dir / "messages.jsonl").read_text().splitlines()]
    out = "\n".join(str(m["content"]) for m in said if m.get("role") in ("user", "assistant"))
    places = [
        out.index(x)
        for x in ("answer A", "apples", "pears", "answer B", "the user ran bash", "plums", "answer C")
    ]
    assert places == sorted(places)
    (sup.root / "go").unlink()
    ui.send("user", text="once more")
    await working(s)
    ui.send("user", text="then this", later=True)
    await until(lambda: s.unread)
    ui.send("stop")
    await until(lambda: texts(s)[-1] == "answer D" and not s.unread and s.rests)


async def test_the_rest_is_answered_when_a_hook_stops_the_last(start, tmp_path):  # noqa: F811
    d = tmp_path / "home/plugins"
    d.mkdir(parents=True)
    (d / "no.py").write_text(
        "from lane.api import Block, hook\n@hook('input')\ndef no(text):\n    if text == 'two': raise Block('not this')\n"
    )
    sup = await start({"main": [WORK, "first", "second"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await working(s)
    ui.send("user", text="one", later=True), ui.send("user", text="two", later=True)
    await until(lambda: len(s.unread) == 2)
    (sup.root / "go").touch()
    await until(lambda: texts(s) == ["first", "second"] and not s.unread and s.rests)
    assert [b["text"] for b in s.blocks.values() if b.get("state") == "withdrawn"] == [
        "two"
    ]  # it does not vanish


async def test_what_waits_when_you_pause_waits_on(start):  # noqa: F811
    """What you sent for now is read at once when you go on, in its order; what you queued when that turn has ended."""
    sup = await start({"main": [WORK, WORK, "went on", "then the rest"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await working(s)
    (
        ui.send("user", text="also this"),
        ui.send("bash", text="echo ran > ran", later=True),
        ui.send("user", text="at the end", later=True),
    )
    await until(lambda: len(s.unread) == 3)
    ui.send("stop", hold=True)
    await until(lambda: s.status == "paused")
    await asyncio.sleep(0.3)
    assert (
        waits(s) == ["also this", "!echo ran > ran", "at the end"]
        and s.status == "paused"
        and not (sup.root / "ran").exists()
        and not texts(s)
    )
    ui.send("user", text="go on")
    await working(s)
    ui.send("user", text="and quickly")
    (sup.root / "go").touch()
    await until(lambda: not s.unread and s.rests)
    out = "\n".join(
        str(json.loads(x)["content"]) for x in (s.dir / "messages.jsonl").read_text().splitlines()[1:]
    )
    places = [
        out.index(x)
        for x in ("also this", "go on", "and quickly", "went on", "the user ran bash", "at the end")
    ]
    assert places == sorted(places) and out.count("also this") == 1


async def test_later_stays_later_when_its_process_dies(start):  # noqa: F811
    sup = await start(
        {"main": [WORK, "went on", "second", "second"]}
    )  # that the command has ended may be a turn of its own
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await working(s)
    ui.send("user", text="now commit", later=True)
    await until(lambda: s.unread)
    (sup.root / "go").touch()
    s.proc.kill()
    await until(lambda: texts(s)[-1:] == ["second"] and s.rests and not s.unread)
    out = (s.dir / "messages.jsonl").read_text()
    assert out.index("went on") < out.index("now commit") and out.count("now commit") == 1


async def test_opening_it_again_starts_nothing(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await working(s)
    ui.send("user", text="and this", later=True), ui.send("bash", text="echo ran > ran", later=True)
    await until(lambda: len(s.unread) == 2)
    await sup.close()
    sup = await start({"main": ["one", "two"]})
    sup.reopen()
    s, ui = sup.sessions["main"], await Ui.open(sup)
    await until(lambda: s.status == "paused")
    await asyncio.sleep(0.3)
    assert waits(s) == ["and this"] and not texts(s) and not (sup.root / "ran").exists()
    assert [b["text"] for b in s.blocks.values() if b.get("state") == "withdrawn"] == ["!echo ran > ran"]
    app = LaneApp(str(sup.socket))
    async with app.run_test(size=(100, 40)):  # what did not run is there as you wrote it
        await until(lambda: app.ready and "did not run" in screen(app))
        assert "!echo ran > ran" in app.query_one(Prompt).past and not [
            n for n in app._notifications if "failed" in n.message
        ]
    ui.send("user", text="go on")
    await until(lambda: texts(s) == ["one", "two"] and not s.unread)
    said = (s.dir / "messages.jsonl").read_text()
    assert said.index("go on") < said.index('"one"') < said.index("and this")


async def test_arrow_up_takes_back_what_you_sent_last(start):  # noqa: F811
    """A command alone, messages together, and above what you are writing."""
    sup = await start({"main": [WORK, "done"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await send(app, pilot, "go", "enter")
        await working(s)
        for x in "one", "!ls", "two", "three":
            await send(app, pilot, x)
        await until(lambda: len(s.unread) == 4)
        box.text = "and four"
        await pilot.press("ctrl+home", "up")
        await until(lambda: box.text == "two\nthree\nand four" and waits(s) == ["one", "!ls"])
        await pilot.press("ctrl+home", "up", "up")
        await pilot.pause(0.2)
        assert box.text == "two\nthree\nand four" and len(waits(s)) == 2  # with other text it is no command
        box.text = ""
        for back, left in ("!ls", ["one"]), ("one", []):
            await pilot.press("up")
            await until(lambda back=back: box.text == back)
            assert waits(s) == left
            box.text = ""
        (sup.root / "go").touch()
        await until(lambda: texts(s) == ["done"])


async def test_a_command_that_waits_for_a_window_holds_up_nobody_else(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\nprint(a.wait(60))"}, "main done"],
            "kid": [WORK, "kid done"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions)
    kid = sup.sessions["kid"]
    await working(kid)
    ui.send("command", session="kid", line="/thinking low", later=True, window=True)
    await until(lambda: kid.unread)
    (sup.root / "go").touch()
    await until(lambda: texts(s) == ["main done"])
    assert waits(kid) == ["/thinking low"]


async def test_esc_ends_a_hook_that_hangs_with_your_message(start, tmp_path):  # noqa: F811
    d = tmp_path / "home/plugins"
    d.mkdir(parents=True)
    (d / "hangs.py").write_text(
        "import time\nfrom lane.api import hook\n@hook('input')\ndef f(text):\n    while 'HANG' in text:\n        open('hangs', 'w').close(); time.sleep(0.05)\n"
    )
    sup = await start({"main": ["hi", "answer", "another"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "hello", "enter")
        await until(lambda: texts(s) == ["hi"])
        for key, heard in ("enter", ["hi", "answer"]), ("alt+enter", ["hi", "answer", "another"]):
            await send(app, pilot, f"{key} HANG", key), await send(app, pilot, "two", "enter")
            await until(lambda: len(s.unread) == 2 and (sup.root / "hangs").exists())
            await pilot.press("escape")
            await until(lambda heard=heard: texts(s) == heard and not s.unread and s.rests)
            (sup.root / "hangs").unlink()
        gone = [b["text"] for b in s.blocks.values() if b.get("state") == "withdrawn"]
        assert gone == ["enter HANG", "alt+enter HANG"]


async def test_arrow_up_goes_to_the_agent_you_wrote_to_last(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(60)"}, "main done"],
            "kid": [WORK, "kid done"],
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await send(app, pilot, "go", "enter")
        await until(lambda: "kid" in sup.sessions)
        kid = sup.sessions["kid"]
        await working(kid)
        (
            await send(app, pilot, "for main one", "enter"),
            await send(app, pilot, "@kid delete the cache", "enter"),
        )
        await until(lambda: waits(kid) == ["delete the cache"] and waits(s) == ["for main one"])
        for back in "@kid delete the cache", "for main one":
            await pilot.press("up")
            await until(lambda back=back: box.text == back)
            box.text = ""
        assert not waits(kid) and not waits(s)
        (sup.root / "go").touch()
        await until(lambda: texts(s) == ["main done"])
        assert "delete the cache" not in log(s) + log(kid)  # nobody hears of what was taken back


async def test_the_one_that_started_an_agent_hears_what_that_has_read(start):  # noqa: F811
    """What an ended agent has never read stands there, and nobody hears of it."""
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(60)"}, "main done"],
            "kid": [WORK, {"bash": "until test -e go2; do sleep 0.05; done"}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions)
    kid = sup.sessions["kid"]
    await working(kid)
    ui.send("user", session="kid", text="use the new one")
    await until(lambda: kid.unread)
    (sup.root / "go").touch()
    await until(lambda: not kid.unread and sum(b.get("tool") == "bash" for b in kid.blocks.values()) == 2)
    ui.send("user", session="kid", text="precious words", later=True)
    await until(lambda: kid.unread)
    await ui.ask("agent.stop", session="kid")
    assert [b["text"] for b in kid.blocks.values() if b.get("state") == "withdrawn"] == ["precious words"]
    await until(lambda: texts(s) == ["main done"])
    assert "[the user wrote to your agent kid: use the new one]" in log(s) and "precious" not in log(s)


async def test_enter_again_is_offered_when_it_works(start):  # noqa: F811
    sup = await start({"main": [WORK, "done"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "go", "enter")
        await working(s)
        await send(app, pilot, "a word", "enter")
        await until(lambda: "enter again: now" in screen(app))
        await pilot.press("x")
        await until(
            lambda: "enter again: now" not in screen(app) and "arrives with its next step" in screen(app)
        )
        (sup.root / "go").touch()
        await until(lambda: s.rests)


async def test_esc_stops_what_you_run_yourself(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await until(lambda: s.status == "idle")
        its = lambda: [b for b in s.blocks.values() if b.get("by") == "user"]
        for n in 1, 2:  # while the agent has nothing to do, and while it works
            await send(app, pilot, "!sleep 60; echo through", "enter")
            await until(lambda n=n: len(its()) == n and its()[-1]["state"] == "running")
            await until(lambda: "esc stops" in status(app))
            await pilot.press("escape")
            await until(lambda: its()[-1]["state"] != "running")
            assert "through" not in its()[-1]["output"] and "stopped" in its()[-1]["output"]
            if n == 1:
                await send(app, pilot, "go", "enter")
                await working(s)
        await until(lambda: s.status == "stopped" and s.rests)


async def test_what_is_taken_back_just_when_it_is_about_to_be_read(start):  # noqa: F811
    """The session has it already, but asks before the agent reads it."""
    sup = await start({"main": [WORK, "done", "after that"]})
    s, ui, back = sup.new(), await Ui.open(sup), []
    read = sup.on_read

    def on_read(s, m):
        if not back and any(p.text == "a mistake" for p in s.pending):
            back.append(sup.take_back(s, [p for p in s.pending if p.text == "a mistake"]))
        return read(s, m)

    sup.on_read = on_read
    ui.send("user", text="go")
    await working(s)
    ui.send("user", text="a mistake")
    await until(lambda: s.unread)
    (sup.root / "go").touch()
    await until(lambda: back and s.status == "idle")
    assert "a mistake" not in log(s)


async def test_ctrl_b_lets_the_agent_go_on_beside_what_runs(start):  # noqa: F811
    sup = await start({"main": [{"bash": "sleep 8; echo over"}, "I go on meanwhile"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        app.query_one(Prompt).text = "go"
        await pilot.press("enter")
        await until(lambda: any(b.get("tool") == "bash" for b in s.blocks.values()))
        await pilot.press("ctrl+b")
        await until(lambda: "I go on meanwhile" in screen(app), 5)
        assert s.jobs
