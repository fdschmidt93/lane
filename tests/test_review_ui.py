"""The interface on a scripted supervisor: odd blocks, switching, dialogs, small terminals, plugin files."""

import asyncio
import builtins
import contextlib
import io
import itertools
import json
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_supervisor import until
from textual._context import active_app
from textual.events import Key, MouseScrollDown, MouseScrollUp
from textual.keys import _character_to_key
from textual.widgets import Static
from textual.widgets._toast import ToastRack

from lane.ui import api
from lane.ui import app as app_
from lane.ui.app import Block, LaneApp, Prompt, Turn
from lane.ui.choices import Choices
from lane.ui.dialogs import Pick

DOC = Path(api.__file__).parents[1] / "skills/ui/SKILL.md"


class Fake:
    """Speaks the client protocol; the test says what the agents do."""

    def __init__(self, tmp):
        self.root, self.socket, self.got, self.w = tmp / "project", tmp / "s.sock", [], None
        (self.root / ".lane").mkdir(parents=True)
        self.whole = {}  # the blocks as they are now
        self.sessions, self.blocks, self.asks, self.settings, self.n = (
            {},
            {},
            [],
            {"projectPlugins": True, "userDir": str(tmp / "user")},
            0,
        )
        self.answers, self.spent = {"leave": {"here": True, "agents": 0, "jobs": 0}}, 0.0
        self.add("main")

    def add(self, name, blocks=(), **kw):
        self.sessions[name] = {
            "name": name,
            "status": "idle",
            "parent": None,
            "task": "",
            "model": "demo/m",
            "alone": True,
            "thinking": None,
            "usage": {"input": 0, "cached": 0, "written": 0, "output": 0, "cost": 0.0},
            "context": 0,
            "screens": 1,
            "window": 1000,
            "root": str(self.root),
            "python": "",
            "jobs": [],
            "ended": [],
            "timers": 0,
            "heard": 0,
            "rests": True,
            "unread": [],
            "levels": [],
            "change": None,
            "earlier": dict.fromkeys(("input", "cached", "written", "output", "cost"), 0),
            "hit": None,
            "input": ["text"],
            "since": time.time(),
            "alive": True,
            "variables": False,
            "ids": name,
            "was": [],
            "tags": [],
            "report": "",
            "cut": False,
            "began": None,
            "folder": name,
            "done_at": None,
            "seen": 0,
            **kw,
        }
        self.blocks[name] = [{"id": f"{name}{i}", **b} for i, b in enumerate(blocks)]
        self.whole |= {(name, b["id"]): b for b in self.blocks[name]}

    async def open(self):
        self.server = await asyncio.start_unix_server(self.client, str(self.socket), limit=2**26)
        return self

    async def client(self, r, w):
        self.w = w
        while line := await r.readline():
            m = json.loads(line)
            self.got.append(m)
            if m["op"] == "hello":
                self.send(
                    "state",
                    root=str(self.root),
                    spent=self.spent,
                    sessions=list(self.sessions.values()),
                    blocks=self.blocks,
                    ui={},
                    notes=[],
                    asks=self.asks,
                    settings=self.settings,
                )
            elif m["op"] == "seen" and m["session"] in self.sessions:
                self.sessions[m["session"]]["seen"] = m["done_at"]
                self.send("session", session=self.sessions[m["session"]])
            elif m.get("rid"):
                its = [j["name"] for n in m.get("names") or () for j in self.sessions[n]["jobs"]]
                known = {"beside": {"jobs": its}, **self.answers}
                self.send("answer", rid=m["rid"], **known.get(m["op"], {}))
                if m["op"] == "leave" and not m.get("dry"):
                    break
        w.close()

    def send(self, op, **kw):
        if op == "delta" and (b := self.whole.get((kw["session"], kw["block"]))):
            b |= {
                to: (b.get(to) or "") + kw[k]
                for k, to in (("text", "md"), ("reasoning", "reasoning"))
                if k in kw
            }
        self.w.write((json.dumps({"op": op, **kw}) + "\n").encode())

    def block(self, _session="main", **b):
        self.n += 1
        b.setdefault("id", f"n{self.n}")
        if "pane" not in b:  # all of it, as the supervisor does
            b = self.whole[_session, b["id"]] = {**self.whole.get((_session, b["id"]), {}), **b}
        self.send("block", session=_session, block=b)
        return b["id"]

    def status(self, name, status):
        self.sessions[name].pop("error", None)
        self.sessions[name].update(
            status=status,
            rests=status != "working",
            since=time.time(),
            **({"error": ""} if status == "failed" else {}),
        )
        self.send("session", session=self.sessions[name])

    def unread(self, *texts, name="main", state="queued"):
        """What this agent was sent and has not read; "@kid text" is from kid."""
        self.sessions[name]["unread"] = [
            {"id": f"u{t}", "kind": "user", "text": t, "state": state} for t in texts
        ]
        self.answers["unqueue"] = {"text": "\n".join(texts), "time": 0}
        self.send("session", session=self.sessions[name])

    def ask(self, id, question, options=()):
        self.send("ask", id=id, session="main", question=question, options=list(options))

    def of(self, op):
        return [m for m in self.got if m["op"] == op]


@pytest.fixture
async def ui(tmp_path, monkeypatch):
    (
        monkeypatch.setenv("LANE_NO_DESKTOP", "1"),
        monkeypatch.setenv("TERM", "xterm"),
        monkeypatch.delenv("KITTY_WINDOW_ID", raising=False),
    )
    fake, stop, tasks = await Fake(tmp_path).open(), asyncio.Event(), []

    async def run(app, size, ready):
        async with app.run_test(size=size) as pilot:
            ready.set_result(pilot)
            await stop.wait()

    async def start(size=(100, 30), **kw):
        app, ready = LaneApp(str(fake.socket), **kw), asyncio.get_running_loop().create_future()
        active_app.set(app)
        tasks.append(asyncio.create_task(run(app, size, ready)))
        pilot = await ready
        await until(lambda: app.home is not None and not app.building.locked())
        await pilot.pause()
        return fake, app, pilot

    start.fake = fake
    with open(tmp_path / "kept", "w+b") as start.kept:  # an interface writes to it until it has ended
        yield start
        stop.set()
        fake.server.close()
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        finally:
            for name in [n for n in sys.modules if n.startswith("lane_ui_")]:
                api.live.forget(name)


def seen(app):
    """The whole terminal as text."""
    return "\n".join("".join(s.text for s in line) for line in app.screen._compositor.render_strips())


def across(app):
    """Where a line goes across the screen, and its colour."""
    rows = [[*line] for line in app.screen._compositor.render_strips()]
    return [
        (y, row[0].style.color) for y, row in enumerate(rows) if "".join(s.text for s in row).startswith("─")
    ]


def framed(app):
    """The message box stands between two lines of one colour, and there is no other."""
    box = app.query_one(Prompt).content_region
    (above, colour), (below, same) = across(app)
    return (above, below) == (box.y - 1, box.bottom) and colour == same


def ids(app):
    return [w.data["id"] for w in app.items()]


def burst(app, *keys):
    """Keys that arrive together, as when the interface was busy for a moment."""
    for k in keys:
        app.post_message(Key(_character_to_key(k) if len(k) == 1 else k, k if len(k) == 1 else None))


async def typed(app, pilot, *keys):
    """Like pilot.press(), but letters in a row come together: it waits 40 ms and more after each key."""
    for letters, some in itertools.groupby(keys, lambda k: len(k) == 1):
        if letters:
            burst(app, *some)
            await pilot.pause()
        else:
            await pilot.press(*some)


async def settle(pilot, n=3):
    for _ in range(n):
        await pilot.pause(0.09)


# -- odd blocks ------------------------------------------------------------------------------------------------

ODD = [
    {"kind": "user"},
    {"kind": "user", "text": None},
    {"kind": "user", "text": 5},
    {"kind": "text"},
    {"kind": "text", "md": 5},
    {"kind": "text", "reasoning": ["x"]},
    {"kind": "tool"},
    {"kind": "tool", "args": "text"},
    {"kind": "tool", "args": {"code": 5}, "tool": "python"},
    {"kind": "tool", "args": {"script": ["a", "b"]}, "tool": "bash", "output": 7, "seconds": "x"},
    {
        "kind": "tool",
        "tool": "python",
        "args": {"code": "x = '[red]' # [/x]"},
        "output": "[/x] [red]no[/]",
        "state": "failed",
    },
    {"kind": "say"},
    {"kind": "say", "md": None, "title": 5},
    {"kind": "file"},
    {"kind": "file", "path": 5, "code": 5, "line": "x"},
    {"kind": "file", "path": "a.py", "code": None},
    {"kind": "diff"},
    {"kind": "diff", "diff": 5, "title": ["x"]},
    {"kind": "event"},
    {"kind": "event", "text": ""},
    {"kind": "event", "text": None},
    {"kind": "notice"},
    {"kind": "notice", "text": "[/x]"},
    {"kind": "my.own kind", "x": "[/x]"},
    {"kind": "2nd", "md": "[/x] hi"},
    {"kind": ""},
    {"kind": None},
    {"kind": "say", "md": "日本語テキスト" * 40},
    {"kind": "tool", "tool": "bash", "args": {"script": "echo 日本語" * 30}, "output": "語" * 500},
]


async def test_odd_blocks_do_not_end_the_interface(ui):
    fake, app, pilot = await ui()
    for b in [*ODD, {"text": "no kind"}]:
        fake.block(**b)
        fake.block(kind="user", text="still here [/x] [red]")
    await until(lambda: "still here [/x] [red]" in seen(app))
    await app.fold_all(False)
    for w in app.items():
        w.folded = False
        w.draw()
    await settle(pilot)
    app.run_command("/history")
    await settle(pilot)
    await pilot.press("up", "s", "escape")
    fake.block(kind="user", text="and now")
    await until(lambda: "and now" in seen(app))


async def test_nothing_gives_orders_to_the_terminal(ui):
    """Whatever stands in the text of an agent, a tool, a question or a plugin."""
    fake, app, pilot = await ui()
    evil = "a\x1b[2J\x1b]52;c;ZXZpbA==\x07b\x9b31mc\rd"

    def look() -> str:
        rows = [s for screen in app.screen_stack for s in screen._compositor.render_strips()]
        out = "".join(strip.render(app.console) for strip in rows)
        ours = re.sub(
            r"\x1b\[[\d;]*m|\x1b\]8;[^;\x1b]*;[^\x00-\x1f\x7f-\x9f]*\x1b\\", "", out
        )  # colours, links
        assert not (bad := re.search(r".{,9}[\x00-\x1f\x7f-\x9f].{,9}", ours)), repr(bad[0])
        return out

    for b in (
        {"kind": "user", "text": evil},
        {"kind": "say", "md": evil + f"\n\n```\n{evil}\n```"},
        {"kind": "tool", "tool": "python", "args": {"code": f"x = '{evil}'"}, "output": evil},
        {"kind": "notice", "text": evil},
        {"kind": "file", "path": "a.py", "code": evil},
        {"kind": "diff", "diff": "+" + evil},
        {"kind": "event", "text": evil + "\n" + evil},
    ):
        fake.block(**b)
    fake.send("ask", id="q", session="main", question=evil, options=[evil])
    fake.send("ui.set", session="main", name="status", value=evil)
    await until(lambda: len(app.items()) == 7)
    for w in app.items():
        w.folded = False
        w.draw()
    await settle(pilot, 5)
    look()
    fake.send("asked", id="q")
    fake.send("ui.set", session="main", name="commands:main", value={"zzz": "HELP" + evil})
    await until(lambda: "zzz" in app.commands())
    burst(app, *"/zz")
    await until(lambda: "HELP" in seen(app))
    look()
    put(
        fake,
        f"from rich.style import Style\n@panel('x', 'top')\ndef x(): return Text('click', Style(link={f'http://x/{evil}'!r}))",
    )
    app.tick()
    await until(lambda: "click" in seen(app))
    assert "http://x/a[2J]52" in look()
    app.copy_to_clipboard(evil)
    assert not re.search(r"[\x1b\x07]", app.clipboard)


# -- blocks when switching, folding, paging -----------------------------------------------------------------------


async def test_a_long_turn_folded_and_open_again(ui):
    ui.fake.add("kid", [{"kind": "user", "text": "for the kid"}], parent="main")
    ui.fake.add("main", [*talk(200), {"kind": "user", "text": "QUESTION"}, *calls(600)])
    fake, app, pilot = await ui()
    there = lambda *texts: all(x in seen(app) for x in texts)

    async def visit() -> None:
        await app.go_out()
        await app.show_session("kid")
        fake.block(kind="event", text="something came")
        await app.show_session("main")
        await settle(pilot)

    await pilot.press("tab")  # to a call that goes as you fold, while it works
    for key, folded in ("Z", True), ("Z", False), ("z", True), ("z", False), ("z", True):
        await pilot.press(key)
        await until(lambda f=folded: ("echo" in seen(app)) != f)
        await settle(pilot)
        assert app.here() and (not folded or app.here().data.get("text") == "QUESTION")
    assert not app.query_one(Prompt).text
    await app.go_out()
    await until(lambda: there("answer 199", "QUESTION"))
    answer = fake.block(kind="text", md="", state="running")
    fake.send("delta", session="main", block=answer, text="THE ANSWER")
    await until(lambda: there("QUESTION", "THE ANSWER"))
    assert "echo" not in seen(app)
    fake.block(id=answer, kind="text", state="done")
    for key, end in ("pageup", False), ("pagedown", True):  # past all that is folded
        for _ in range(4):
            await pilot.press(key)
            await settle(pilot, 1)
        await until(lambda end=end: there("THE ANSWER") == end)
    await visit()
    assert there("QUESTION", "THE ANSWER") and "echo" not in seen(app)
    await pilot.press("tab", "z")
    await until(lambda: "echo" in seen(app))
    assert len(app.items()) <= 400  # not all 600 at once
    await visit()
    assert there("echo 599", "THE ANSWER")


async def test_a_folded_turn_says_that_it_did_not_end_well(ui):
    fake, app, pilot = await ui()
    for b in (
        {"kind": "user", "text": "Is it done?"},
        *calls(1),
        {"kind": "text", "md": "I look at it now.", "state": "done"},
        *calls(1),
        {"kind": "notice", "text": "turn failed: bad request"},
        {"kind": "user", "text": "And this?"},
        *calls(2),
        {"kind": "notice", "text": "stopped"},
        {"kind": "user", "text": "And now?"},
    ):
        fake.block(**b)
    await until(lambda: "And now?" in seen(app))
    await pilot.press("tab", "Z")
    await until(lambda: "echo" not in seen(app))
    assert re.search(r"done\?.*turn failed: bad.*And this\?.*stopped.*And now\?", seen(app), re.S)


async def test_hiding_and_showing_a_long_turn_keeps_the_cursor_on_the_screen(ui):
    ui.fake.add("main", [{"kind": "user", "text": "go"}, *calls(400)])
    fake, app, pilot = await ui()
    await pilot.press("tab", *["up"] * 30)
    for _ in range(4):
        await pilot.press("Z")
        await settle(pilot)
        assert app.here().data["id"] == "main0" and app.sees(app.here())


async def test_going_through_a_long_conversation(ui):
    """Only a part of it is loaded, wherever you are."""
    kind = lambda i: "event" if i % 100 else "user"
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": kind(i), "text": f"event {i}."} for i in range(600)]
    began = time.process_time()
    fake, app, pilot = await ui()
    await until(lambda: "event 599." in seen(app))
    assert time.process_time() - began < 10 * busy()

    async def at(i: int) -> None:
        await until(lambda: (w := app.here()) and w.data["id"] == f"m{i}" and f"event {i}." in seen(app))
        assert len(app.items()) <= 400

    first = int(app.items()[0].data["id"][1:])
    assert first > 300
    app.goto(app.items()[0])
    await pilot.press("k")
    await at(first - 1)
    await app.visit(app.blocks["main"]["m50"])
    await at(50)
    for key, i in ("shift+down", 100), ("shift+down", 200), ("shift+up", 100), ("G", 599):
        await pilot.press(key)
        await at(i)
    await pilot.press("escape", "ctrl+home", *"only")  # you go on writing
    await until(lambda: "event 0." in seen(app))
    assert app.query_one(Prompt).text == "only"
    fake.block(id="m600", kind="user", text="event 600.")
    for wheel, want in (MouseScrollDown, "event 150."), (MouseScrollUp, "event 0."):
        for _ in range(300):
            for _ in range(4):
                app.log_view.post_message(wheel(app.log_view, 5, 5, 0, 1, 0, False, False, False))
            await pilot.pause()
            if want in seen(app):
                break
        assert want in seen(app) and len(app.items()) <= 400
    await pilot.press("ctrl+end")
    await until(lambda: "event 600." in seen(app))


async def test_blocks_you_are_reading_are_not_taken_away(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "user", "text": f"m{i}"} for i in range(120)]
    fake, app, pilot = await ui()
    app.goto(app.items()[3])
    await settle(pilot)
    for i in range(300):
        fake.block(id=f"n{i}", kind="user", text="new")
    await until(lambda: "n299" in app.blocks["main"])
    await settle(pilot)
    assert app.here().data["id"] == "m3" and len(app.items()) == 120 and 0 <= app.here().region.y < 9
    app.goto(app.items()[-2])
    await pilot.press("j", "j", "j")
    await settle(pilot)
    assert app.here().data["id"] == list(app.blocks["main"])[121]  # they load when you come to them
    app.goto(app.items()[20])
    await settle(pilot)
    app.goto(to := app.items()[100])
    while app.here() is not to:
        await asyncio.sleep(0)
    assert app.chosen() is to  # the next key comes before it has scrolled there
    await settle(pilot)
    app.log_view.scroll_to(y=0, animate=False, immediate=True)  # and now you go away from it yourself
    assert app.chosen().data["id"] == "m0"
    await app.go_out()
    fake.block(id="end", kind="user", text="end")
    await until(
        lambda: len(app.items()) <= 400 and app.items()[-1].data["id"] == "end" and "█ end" in seen(app)
    )


async def test_unfolded_block_stays_in_view_while_it_grows(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "event", "text": f"m{i}"} for i in range(60)]
    fake, app, pilot = await ui()
    fake.block(id="t", kind="tool", tool="bash", args={"script": "make"}, state="running", output="")
    await until(lambda: ids(app)[-1:] == ["t"])
    await pilot.press("tab", "enter")
    fake.block(id="t", kind="tool", output="line one", state="running")
    await until(lambda: "line one" in seen(app))
    fake.block(id="t", kind="tool", output="line one\nline two", state="done")
    await until(lambda: "line two" in seen(app))
    assert app.here().data["id"] == "t"


async def test_keys_type_in_the_prompt_and_move_outside(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "user", "text": f"m{i}"} for i in range(5)]
    fake, app, pilot = await ui()
    text = "jk []?gGzZiyo"
    await typed(app, pilot, *text)
    app.post_message(Key("alt+d", "d"))  # as terminals without kitty's protocol send it: no letter
    await pilot.pause()
    assert app.query_one(Prompt).text == text and not app.query(".shown")
    await pilot.press("shift+up", "up", "up")
    assert app.here().data["id"] == "m2"
    await pilot.press("down")
    assert app.here().data["id"] == "m3"
    await pilot.press("enter", "enter", "question_mark")
    assert type(app.screen).__name__ == "Help"
    await pilot.press("escape")
    assert app.here().data["id"] == "m3"
    await pilot.press("G", "j")
    assert app.typing and app.query_one(Prompt).text == text


async def test_a_draft_survives_the_history(ui):
    """Also if you clear the earlier message, or have a command begin another one."""
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    await pilot.press(*"one", "enter", *"draft", "up")
    assert box.text == "one"
    await pilot.press("down")
    assert box.text == "draft"
    await pilot.press("up", "ctrl+c")
    assert box.text == "draft"
    await pilot.press("up", "ctrl+u", "slash", *"show", "enter")
    await until(lambda: box.text.startswith("/show "))
    await pilot.press("escape", "ctrl+u", "up")
    assert box.text == "draft"


@pytest.mark.parametrize(
    ("keys", "told"),
    [
        (["up", "ctrl+u", "ctrl+d", "ctrl+d"], "my draft"),  # an earlier message, of which you deleted all
        (["up", "!", "show kid", "/detach"], "one!\nmy draft"),  # you made something else of it
        (["up", "!", "keep", "/detach"], "my draft\none!"),  # an interface that failed, and the one after it
        (["tab", "shift+up", *["ctrl+c"] * 3], "my draft"),  # the first one clears it, wherever you are
        (["ctrl+c", *"new", "enter", "/detach"], ""),  # you cleared it and went on
    ],
)
async def test_leaving_tells_all_that_you_wrote(ui, tmp_path, keys, told):
    ui.fake.add("main", [{"kind": "text", "md": "hello"}])
    ui.fake.add("kid", parent="main")
    f = ui.kept
    fake, app, pilot = await ui(kept=f)
    said = []
    await pilot.press(*"one", "enter", *"my draft")
    for k in keys:
        if k == "keep":
            app.keep()
            fake, app, pilot = await ui(kept=f)
        app.exit = lambda *a, message=None, **kw: said.append(message)
        app.again.when = app.again.when and time.monotonic()  # however slow this computer is
        if k[0] == "/":
            app.run_command(k)
        elif k == "show kid":
            await app.show_session("kid")
        elif k != "keep":
            await pilot.press("exclamation_mark" if k == "!" else k)
        if k == "shift+up":
            await until(lambda: not app.typing)
    await until(lambda: said)
    assert (said[0] or "").partition("you were writing:\n")[2] == told and len(said) == 1


async def test_what_you_copied_from_a_python_session_runs(ui):
    fake, app, pilot = await ui()
    for text in (">>> print(1)", ">print(2)", ">", "!", "> a quote"):
        app.query_one(Prompt).text = text
        await pilot.press("enter")
    await until(lambda: fake.of("user"))
    assert [m["text"] for m in fake.of("python")] == ["print(1)", "print(2)"] and not fake.of("bash")


async def test_an_earlier_message_that_you_change_is_yours(ui, tmp_path):
    """Also in the next interface, after /reload or a plugin that failed or hung."""
    ui.fake.add("kid", parent="main")
    f = ui.kept
    fake, app, pilot = await ui(kept=f)
    box = app.query_one(Prompt)
    await pilot.press(*"one", "enter", *"two", "enter", *"draft", "up", *" changed", "up")
    assert box.text == "one"
    await pilot.press("down", "x")
    assert box.text == "two changedx"
    await app.show_session("kid")
    assert box.text == ""
    await pilot.press("up")
    assert box.text == "draft"  # what you were writing before that
    await app.show_session("main")
    assert box.text == "two changedx"
    await pilot.press("up", "up", "!")
    await app.show_session("kid")
    box.text = "for the kid"
    app.keep()
    _, app, pilot = await ui(kept=f)
    assert (app.current, app.query_one(Prompt).text) == ("kid", "for the kid")
    await app.show_session("main")
    assert app.query_one(Prompt).text == "two changed!"


async def test_what_you_wrote_to_an_agent_that_is_gone(ui):
    """Also while the connection was away: it is in the history, and not in the box of another agent."""
    for name in ("two", "three"):
        ui.fake.add(name)
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    for name in ("two", "three"):
        await app.show_session(name)
        await pilot.press(*f"for {name}")
        del fake.sessions[name], fake.blocks[name]
        fake.send("gone", name=name) if name == "two" else fake.w.transport.abort()
        await until(lambda: name not in app.sessions and not app.building.locked())
        await settle(pilot, 1)
        assert (
            box.text == f"for {name}" and app.current == name and re.search(r"agents +main", seen(app))
        )  # where you can go
        await pilot.press("ctrl+pagedown")
        await until(lambda: app.current == "main" and not app.building.locked())
        assert box.text == ""
        await pilot.press("up")
        assert box.text == f"for {name}"
        await pilot.press("down")


# -- questions -------------------------------------------------------------------------------------------------------


async def test_enter_meant_for_the_prompt_does_not_approve(ui, monkeypatch):
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    fake, app, pilot = await ui()
    _, line = across(app)[0]
    assert framed(app)
    await pilot.press(*"run the")
    fake.ask("q1", "Delete everything?", ["yes", "no"])
    await until(lambda: "Delete everything?" in seen(app))
    assert framed(app) and across(app)[0][1] != line  # you see that you are asked
    await pilot.press(*"tests", "enter", "enter")
    assert [m["text"] for m in fake.of("user")] == ["run thetests"] and not fake.of("answer")
    await pilot.press("1", "enter")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "yes" and len(fake.of("user")) == 1
    assert "Delete everything?" not in seen(app)


async def test_own_words_answer_an_agent_but_not_lane(ui, monkeypatch):
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    fake, app, pilot = await ui()
    fake.send("ask", id="q1", session=None, question="Allow it?", options=["yes", "no"], free=False)
    fake.send("ask", id="q2", session="main", question="Name?", options=[], free=True)
    await until(lambda: "Allow it?" in seen(app))
    await pilot.press(*"yes please", "enter")  # neither a number nor a choice: you still have it
    await until(lambda: any("Answer with a number from 1 to 2" in n.message for n in app._notifications))
    assert app.query_one(Prompt).text == "yes please"
    await pilot.press("ctrl+u", *"YES", "enter")
    await until(lambda: "Name?" in seen(app))
    assert "Allow it?" not in seen(app)
    monkeypatch.setattr("lane.ui.app.SEEN", 60)  # the question has only just come up
    await pilot.press(*"Eve", "enter")
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    await pilot.press(*"Ada", "enter")
    await until(lambda: len(fake.of("answer")) == 2)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q1", "yes"), ("q2", "Ada")]
    assert [m["text"] for m in fake.of("user")] == ["Eve"]


async def test_a_question_of_a_server_is_answered_only_where_it_stands(ui, monkeypatch):
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    ui.fake.add("two")
    fake, app, pilot = await ui()
    fake.send("ask", id="q1", session="main", question="MCP server x asks: Why?", options=[], free=False)
    fake.send(
        "ask", id="q2", session=None, question="MCP server y asks: Who?", options=[], free=False
    )  # nobody knows for whom: it stays where you were
    await until(lambda: "Why?" in seen(app))
    app.run_command("/agents two")
    await until(
        lambda: (
            app.current == "two" and not app.building.locked() and "Why?" not in seen(app).split("? main")[0]
        )
    )
    await pilot.press(*"fix it", "enter")
    await pilot.press("escape")
    app.submit("/answer yes")
    app.submit("@main and this")
    await until(lambda: len(fake.of("user")) == 2)
    assert [(m["session"], m["text"]) for m in fake.of("user")] == [
        ("two", "fix it"),
        ("main", "and this"),
    ] and not fake.of("answer")
    app.run_command("/agents main")
    await until(lambda: app.current == "main" and not app.building.locked())
    for text in "because", "Ada":
        await pilot.press(*text, "enter")
    await until(lambda: len(fake.of("answer")) == 2)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q1", "because"), ("q2", "Ada")]


async def test_an_answer_is_only_for_its_own_question(ui):
    """Not what you press in a dialog, nor a link to one that was answered in another window."""
    fake, app, pilot = await ui()
    app.submit("/thinking")
    await until(lambda: isinstance(app.screen, Pick))
    fake.ask("q1", "Delete everything?", ["yes", "no"])
    fake.ask("q2", "And this?", ["yes", "no"])
    await until(lambda: len(app.asking) == 2)
    await pilot.press("enter")  # for the dialog
    await until(lambda: fake.of("set") and "Delete everything?" in seen(app))
    assert not fake.of("answer") and app.typing
    fake.send("asked", id="q1")
    await until(lambda: "And this?" in seen(app))
    app.submit("/answer #q1 1")
    app.submit("/answer #q2 2")
    await until(lambda: fake.of("answer") and "And this?" not in seen(app))
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q2", "no")]


async def test_the_choices_of_a_long_question_are_visible(ui):
    fake, app, pilot = await ui((60, 15))
    fake.ask("q", "Run this?\n" + "\n".join(f"line {i}" for i in range(60)), ["yes", "no"])
    await until(lambda: all(x in seen(app) for x in ("Run this?", "1 yes", "2 no", "/answer")))
    app.submit("/answer")
    await until(lambda: any("line 59" in str(w.render()) for w in app.query(".shown Static")))


async def test_ui_do_cannot_decide_for_the_user(ui):
    ui.fake.add("kid", [{"kind": "tool", "args": {"code": "1\n2"}}])
    fake, app, pilot = await ui()
    fake.ask("q", "Now?", ["yes"])
    for line in (
        "answer 1",
        "/answer yes",
        "trust",
        "/trust",
        "cap off",
        " quit",
        "//cap off",
        "login",
        "mcp add x y",
        "model a/b!",
        "cap\toff",
        "/\tquit",
        "trust\non",
    ):
        fake.send("ui.do", session="main", command=line)
    fake.send("ui.do", session="kid", command="restart")  # not the agent on screen
    fake.send("ui.do", session="main", command="help")
    await until(lambda: type(app.screen).__name__ == "Help")
    await settle(pilot)
    assert {m["op"] for m in fake.got} == {"hello", "shows"} and len(app.screen_stack) == 2


def busy():
    """How many times slower this computer is just now, with other tests beside this one: also the time of a process on its own gets longer then."""
    t = time.process_time()
    sum(i * i for i in range(2_000_000))  # 0.15 s if it does nothing else
    return max(1, (time.process_time() - t) / 0.15)


async def test_nothing_holds_the_interface_up_for_long(ui):
    """It is started again if it does not answer for 8 s."""
    fake, app, pilot = await ui()
    slow, code = 0.0, "x = foo(1, 'a')  # c\n" * 9500

    async def lag() -> None:
        nonlocal slow
        while True:
            t = time.process_time()  # not the clock: other tests run beside this one
            await asyncio.sleep(0.01)
            slow = max(slow, time.process_time() - t)

    task = asyncio.create_task(lag())
    fake.block(kind="say", md=f"```python\n{code}```")
    fake.block(kind="file", path="a.py", code=code)
    fake.block(kind="tool", tool="bash", args={"script": "ls"}, output=code, state="done")
    fake.block(kind="user", text="after")
    await until(lambda: "after" in seen(app), 60)
    for i in range(200):
        fake.block(**call(i, output="a line of the output of a program\n" * 300))
    fake.block(**call(200, output="x" * 50_000))
    await until(lambda: "echo 200" in seen(app), 60)
    await pilot.press("ctrl+o")
    await until(lambda: not app.items()[-1].folded, 60)
    await settle(pilot)
    task.cancel()
    assert slow < 4 * busy()


# -- small terminals ----------------------------------------------------------------------------------------------------


async def test_small_terminal(ui):
    ui.fake.sessions["main"].update(model="provider/a-very-long-model-name-indeed", timers=3, context=120000)
    fake, app, pilot = await ui((60, 15))
    f = fake.root / ".lane/ui/side.py"
    f.parent.mkdir()
    f.write_text(
        "from lane.ui.api import panel\n@panel('p')\ndef p(): return 'side\\n' * 40\n@panel('t', 'top')\ndef t(): return 'top\\n' * 40\n@panel('b', 'bottom')\ndef b(): return 'bottom\\n' * 40\n"
    )
    fake.block(kind="say", md="| a | b |\n|---|---|\n| " + "x" * 80 + " | y |\n\nthe last line")
    await until(lambda: "bottom" in seen(app), 4)
    await settle(pilot)
    app.query_one(Prompt).text = "\n".join("abc")
    await settle(pilot)
    text = seen(app)
    assert "last line" in text and "main idle" in text and "\n c" in text


# -- plugin files ------------------------------------------------------------------------------------------------------------


def put(fake, text, name="look"):
    f = fake.root / ".lane/ui" / f"{name}.py"
    f.parent.mkdir(exist_ok=True)
    f.write_text(
        "from lane.ui.api import *\nfrom lane.ui.api import render, key, panel, command, css, on, app\nfrom rich.text import Text\nfrom textual.widgets import Static, Input\n"
        + text
    )
    return f


BAD = {
    "string": "return '[/x] fine'",
    "pair": "return '[/x] title', '[/x] body'",
    "three": "return 1, 2, 3",
    "late": "from rich.syntax import Syntax; return Syntax(5, 'python')",
    "exit": "raise SystemExit(3)",
    "coroutine": "\n    async def x(): pass\n    return x()",
    "nothing": "return None, None",
    "table": "from rich.table import Table; t = Table(); t.add_column('c'); t.add_row('[/x]'); return t",
}


@pytest.mark.filterwarnings("ignore:coroutine")
async def test_a_bad_plugin_never_ends_the_interface(ui):
    fake, app, pilot = await ui()
    fake.block(kind="text", md="hello")
    places = "render('text')", "panel('status', 'status')", "panel('p')", "panel('q', 'bottom')"
    builtins.ran = ran = set()
    for how, body in BAD.items():
        ran.clear()
        f = put(
            fake,
            "import builtins\n"
            + "".join(
                f"@{what}\ndef f{i}(*a):\n    builtins.ran.add({i})\n    {body}\n"
                for i, what in enumerate(places)
            ),
        )
        app.tick()
        await until(lambda: ran == {0, 1, 2, 3}, 9)
        await settle(pilot)
        if how in ("three", "exit", "late"):  # what cannot be drawn is drawn as ever
            assert "hello" in seen(app), how
        if how == "exit":
            assert "main idle" in seen(app)
    f.unlink()
    app.tick()
    await until(lambda: "hello" in seen(app) and "main idle" in seen(app), 9)


async def test_a_plugin_while_you_write_it(ui):
    """It counts within a second, keeps what it knows, and where it fails or is gone all is as before."""
    ui.fake.add("kid", [{"kind": "user", "text": "hello"}], parent="main")
    fake, app, pilot = await ui()
    fake.block(kind="user", text="hello")
    f = put(
        fake,
        """hits = []
@render('user')
def mine(b): return Text('MINE ' + b['text'])
@panel('status', 'top')
def line(): return Text('MY LINE')
@panel('todo')
def todo(): return app.state.get('todo')
@key('f5', 'test')
def hit(): hits.append(1); app.send('user', text=f'f5 {len(hits)}')
@command('help')
def helps(args): app.send('user', text='my help')
@command('shout', 'say it')
async def shout(args): app.send('user', text=args.upper())
@on('notify')
async def told(m): app.send('user', text='saw ' + m['text'])
css('#status { display: none; }')
""",
    )
    said = lambda: [m["text"] for m in fake.of("user")]
    await until(lambda: "MY LINE" in seen(app) and "MINE hello" in seen(app))  # by itself
    await until(lambda: "main idle" not in seen(app))
    fake.send("ui.set", session="main", name="todo", value="write tests")
    app.run_command("/show todo")
    await until(lambda: "write tests" in seen(app))
    app.pane.put_away()
    await pilot.press("f5")
    app.submit("/help"), app.submit("/shout yes")
    fake.send("notify", session="main", text="[/x]", title="[/x]")
    await until(lambda: {*said()} == {"f5 1", "my help", "YES", "saw [/x]"})
    f.write_text(f.read_text().replace("MINE", "YOURS"))
    app.tick()
    await until(lambda: "YOURS hello" in seen(app))
    await pilot.press("f5")
    await until(lambda: "f5 2" in said())
    good = f.read_text()
    f.write_text(good.replace("Text('YOURS ' + b['text'])", "1 / 0"))
    app.tick()
    await until(lambda: "█ hello" in seen(app) and "ZeroDivisionError" in str(fake.of("event")))
    f.write_text("def broken(:")
    app.tick()
    await until(lambda: "SyntaxError" in str(fake.of("event")))
    f.write_text(good)
    app.tick()
    await until(lambda: "YOURS hello" in seen(app))
    (its := app.folder("main") / "ui").mkdir(parents=True)
    f.rename(its / "look.py")  # that of one agent is gone while you are at another
    app.tick()
    await settle(pilot)
    assert "MY LINE" in seen(app) and "YOURS hello" in seen(app)
    await app.show_session("kid")
    app.tick()
    await until(lambda: "kid idle" in seen(app) and "MY LINE" not in seen(app) and "█ hello" in seen(app))
    app.submit("/help")
    await until(lambda: type(app.screen).__name__ == "Help")
    assert said().count("my help") == 1


@pytest.mark.parametrize(
    "without", ["@panel('status', 'status')\ndef none(): return None", "css('#status { display: none; }')"]
)
async def test_no_line_below_the_message_box_where_nothing_follows(ui, without):
    fake, app, pilot = await ui()
    assert framed(app)
    put(fake, without)
    await until(lambda: app.tick() or "main idle" not in seen(app) and len(across(app)) == 1)
    box = app.query_one(Prompt).content_region
    assert across(app)[0][0] == box.y - 1 and box.bottom == app.size.height


async def test_one_bad_file_does_not_take_the_others(ui):
    """And each is told once, also if its error says something else each time."""
    fake, app, pilot = await ui()
    f = put(fake, "css('#prompt { height: 7; }')", "a")
    put(fake, "css('#prompt { heigt: }}} 7; ')", "b")
    put(fake, "x = 1\ncss('.tool { color: notacolour; }')", "c")
    put(fake, "import itertools\nn = itertools.count()\n@panel('p')\ndef p(): raise KeyError(next(n))", "d")
    put(fake, "@panel('x', 'bottom')\ndef x(): return Text('FROM Z')", "z")
    (f.parent / ".#a.py").symlink_to("nobody@nowhere:1")
    (f.parent / "l.py").symlink_to("gone.py")
    (f.parent / "m.py").mkdir()
    for _ in range(3):
        app.tick()
        await settle(pilot, 1)
    await until(lambda: app.query_one("#prompt").size.height == 5 and "FROM Z" in seen(app))
    await until(lambda: len(fake.of("event")) >= 3)
    told = sorted(m["fields"]["text"] for m in fake.of("event"))
    assert len(told) == 3 and "KeyError" in str(told)
    assert any("css failed at b.py:5: " in x for x in told)
    assert any("css failed at c.py:6: " in x and "for the color property" in x for x in told)


async def test_widgets_in_panels(ui):
    fake, app, pilot = await ui()
    f = put(
        fake,
        """box = Input(value='KEPT', id='two')
@panel('new', 'bottom')
def new(): return Static('NEW EACH TIME', id='one')
@panel('kept', 'bottom')
def kept(): return None if app.state.get('x') == 'gone' else box
@panel('x', 'bottom')
def x(): return Text(str(app.state.get('x')))
@render('say')
def say(b): return Static('A WIDGET', id='w')
""",
    )
    fake.block(id="s", kind="say", md="hello")
    app.tick()
    await until(lambda: all(x in seen(app) for x in ("NEW EACH TIME", "KEPT", "A WIDGET")))
    app.query_one("#two").focus()
    fake.send("ui.set", session="main", name="x", value="changed")
    await until(lambda: "changed" in seen(app))
    app.tick()
    await settle(pilot)
    await until(lambda: app.focused is app.query_one("#two") and "NEW EACH TIME" in seen(app))
    for i, x in enumerate(("gone", "one", "gone", "two")):
        fake.block(id="s", kind="say", md=f"hello {i}")
        fake.send("ui.set", session="main", name="x", value=x)
        await until(lambda x=x: x in seen(app) and ("KEPT" in seen(app)) == (x != "gone"))
    assert len(app.query("#w")) == 1
    app.fold(app.items()[0])
    await until(lambda: "hello 3" in seen(app))
    f.unlink()
    app.tick()
    await until(lambda: "KEPT" not in seen(app) and "NEW" not in seen(app))


def example():
    text = DOC.read_text()
    return "\n".join(
        x[4:]
        for x in re.search(r"((?:^(?:    .*)?\n)+)", text[text.index("    from rich") :], re.M)[
            1
        ].splitlines()
    )


async def test_the_example_in_the_documentation(ui):
    """And what it says that `app` has is there."""
    fake, app, pilot = await ui()
    opened, text = [], DOC.read_text()
    for name in re.findall(
        r"`(?:await )?(\w+)(?:\([^`]*\))?`", text[text.index("`app` has") :].split("\n\n")[0]
    ):
        assert hasattr(app, name), name
    app.editor = lambda *a: opened.append(a)
    fake.block(**call(0, tool="python", args={"code": "count()"}, output="THE OUTPUT"))
    f = fake.root / ".lane/ui/doc.py"
    f.parent.mkdir()
    f.write_text(example())
    await until(lambda: app.items())
    app.tick()
    await until(lambda: any(k["key"] == "ctrl+t" for k in api.keys) or app.told)
    assert not app.told
    await until(lambda: "count()" in seen(app) and "✓" not in seen(app))  # as it draws it, folded
    assert "THE OUTPUT" not in seen(app)
    fake.send("ui.set", session="main", name="todo", value=["write tests", "sleep"])
    app.run_command("/show todo")
    await until(lambda: "write tests" in seen(app))
    await pilot.press("escape", "ctrl+t")
    app.submit("/open a.py")
    await until(lambda: fake.of("user") and opened)
    fake.status("main", "working")
    await settle(pilot)
    assert opened == [("a.py",)] and not app.told


# -- notes and embeds ----------------------------------------------------------------------------------------------------------


@pytest.fixture
def here(tmp_path, monkeypatch):
    from lane.live import state

    state.live = state.live or api.live
    monkeypatch.setattr(state, "root", tmp_path)
    monkeypatch.setattr(state, "home", tmp_path / ".lane")
    monkeypatch.setattr(state, "loop", state.loop or SimpleNamespace())
    (tmp_path / ".lane/notes").mkdir(parents=True)
    return tmp_path


def drawn(md):
    from rich.console import Console

    from lane.ui.code import Marked

    c = Console(width=100, no_color=True, file=io.StringIO(), record=True)
    c.print(Marked(md))
    return c.export_text()


def test_formulas_are_in_letters_where_these_can_say_them(here):
    same = r"`$x$` $5 or $10, US$5, $HOME:$PATH, \[WIP\] and \(a remark\)"
    assert drawn(same).split("\n")[0].rstrip() == r"$x$ $5 or $10, US$5, $HOME:$PATH, [WIP] and (a remark)"
    for written, said in {
        r"$\tau = 0.01$": "τ = 0.01",
        r"\( a_{i}^{*} = b_i \)": "aᵢ* = bᵢ",
        r"$QK^\top/\sqrt{d_k}$ in $\mathbb{R}^{n}$": "QKᵀ/√dₖ in ℝⁿ",
        r"**so $x_{\text{max}}$**": "so xₘₐₓ",
        r"$\begin{cases} 1 \end{cases}$": r"$\begin{cases} 1 \end{cases}$",  # letters cannot
    }.items():
        assert drawn(written).strip() == said
    assert drawn("- so:\n\n  \\[\n  \\alpha\n  \\]\n- next").split() == ["•", "so:", "α", "•", "next"]
    assert drawn("$$\n\\frac{a}{").strip() == "\\frac{a}{"  # it is being written


def test_cells_of_a_table_are_no_markdown(here):
    from lane.live import tables

    cells = [
        "<eos>",
        "__init__.py",
        "_a_",
        "2*3*4",
        "[x](y)",
        "&amp;",
        "~~z~~",
        "`a|b`",
        "C:\\[x]",
        "eval_loss",
    ]
    out = tables.markdown(tables.table([{"token": x} for x in cells]))
    assert not [x for x in cells if x not in drawn(out)] and "| eval_loss |" in out


def test_files_with_odd_names_and_huge_ones(here, monkeypatch):
    from lane.live import display, state

    monkeypatch.setattr(state, "dir", here / ".lane/s/main")
    shown = lambda name: display._made(name, here / "x")[1]
    for name in ("C#/a.cs", "C#/a.cs:1", "data[1].py", "a#b.py", "a:b.py", "Makefile"):
        f = here / re.sub(r"(?<=\.cs):.*", "", name)
        f.parent.mkdir(exist_ok=True), f.write_text("class A { int alpha; }\n")
        assert "alpha" in shown(name)["code"], name
    (here / "a.py").write_text("".join(f"x{i} = {i}\n" for i in range(1, 1001)))
    assert shown("a.py:10-12")["code"] == "x10 = 10\nx11 = 11\nx12 = 12"
    assert shown("a.py")["code"].endswith("x200 = 200")
    (here / "big.txt").write_text("x" * 5_000_000)
    assert 100_000 < len(shown("big.txt")["md"]) < 300_000
    sent = []
    monkeypatch.setattr(state, "send", lambda op, **kw: sent.append(kw["block"]))
    display.block("say", id="x", md="x" * 10_000_000)
    assert len(sent[0]["md"]) < 300_000


# -- blocks, hooks, MCP in the session ---------------------------------------------------------------------------------------------


def test_a_broken_block_renderer_changes_nothing(here, monkeypatch):
    from lane.live import attention, display, state

    sent, held = [], []
    monkeypatch.setattr(state, "send", lambda op, **kw: sent.append(kw["block"]))
    monkeypatch.setattr(attention, "hold", held.append)
    before = list(display.renderers)
    try:
        for bad in (
            lambda b: "text",
            lambda b: {"kind": "say"},
            lambda b: b.clear() or 1 / 0,
            lambda b: {(1, 2): 3},
        ):
            display.renderers[:] = [{"kind": "say", "do": bad}]
            assert display.block("say", id="x", md="kept")
            assert sent[-1]["id"] == "x" and sent[-1]["kind"] == "say", sent[-1]
        assert sent[0]["md"] == sent[2]["md"] == "kept" and len(held) == 3
        display.renderers[:] = [{"kind": "say", "do": lambda b: b.update(md="new")}]
        display.block("say", id="x", md="kept")
        assert sent[-1]["md"] == "new"
    finally:
        display.renderers[:] = before


# -- long conversations, many agents, and the way back ----------------------------------------------------------------------


async def test_a_turn_of_a_thousand_calls_stays_quick(ui):
    fake, app, pilot = await ui()
    fake.block(kind="user", text="go")
    began = time.process_time()
    for i in range(2000):
        fake.block(id=f"c{i}", **call(i, output="x"))
    await until(lambda: "echo 1999" in seen(app), 90)
    assert time.process_time() - began < 10 * busy()  # it was over a minute
    assert len(app.items()) <= 400
    await pilot.press("tab", "g")
    await until(lambda: app.here() and app.here().data.get("text") == "go")
    assert len(app.items()) <= 400
    await pilot.press("shift+down")  # no later message: back to the box and to the end
    await until(lambda: app.typing and "echo 1999" in seen(app))


async def test_three_hundred_agents(ui):
    """Those of one call are one block on the screen."""
    for i in range(300):
        ui.fake.add(f"p{i}", parent="main", task="t", began=time.time())
    cards = [{"kind": "agent", "name": f"p{i}", "task": "t"} for i in range(300)]
    ui.fake.add("main", [*talk(200), *cards, *talk(40, 200)])
    fake, app, pilot = await ui()
    began = time.process_time()
    for i in range(300):
        fake.status(f"p{i}", "working")
    await until(lambda: all(app.sessions[f"p{i}"]["status"] == "working" for i in range(300)), 60)
    await settle(pilot)
    assert time.process_time() - began < 10 * busy()  # it was 36 s
    texts = ""
    for key, want in (("pageup", "answer 190"), ("pagedown", "answer 239")):
        for _ in range(30):
            await pilot.press(key)
            await settle(pilot, 1)
            texts += seen(app)
            if want in seen(app):
                break
        assert want in seen(app)
    assert "300 agents" in texts and "300 working" in texts
    await pilot.press("down")
    await until(lambda: "esc back" in seen(app))


async def test_up_and_down_move_in_a_long_line_first(ui):
    ui.fake.add("kid")
    fake, app, pilot = await ui((60, 30))
    box = app.query_one(Prompt)
    await pilot.press(*"old", "enter")
    text = "word " * 40
    box.text = text
    box.move_cursor(box.document.end)
    await pilot.press("up", "up")
    assert box.text == text and box.cursor_location[1] < 100
    await pilot.press("down", "down")
    assert box.text == text and app.focused is box
    await pilot.press("up", "up", "up", "up")
    assert box.text == "old"
    await pilot.press("enter")  # sent again; what you were writing is still there
    assert box.text == text and [m["text"] for m in fake.of("user")] == ["old", "old"]
    box.move_cursor((0, 0))
    await pilot.press("up")
    await app.show_session("kid")
    await pilot.press("down")
    assert box.text == ""  # not the draft for the other agent
    await app.show_session("main")
    assert box.text == text


async def test_the_editor(ui, monkeypatch):
    fake, app, pilot = await ui()
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    box = app.query_one(Prompt)
    for command, want in (
        ("sh -c 'echo bad > \"$1\"; exit 1' -", "text"),
        ("sh -c 'echo more >> \"$1\"' -", "textmore"),
        ('sh -c \'printf "a\\033[31mred\\007 b" > "$1"\' -', "ared b"),  # no orders to the terminal
    ):
        app.settings["externalEditor"], box.text = command, "text"
        await pilot.press("ctrl+g")
        assert box.text == want
    app.settings["externalEditor"] = "sh -c ': > \"$1\"' -"
    await pilot.press("s", "ctrl+g")
    assert box.text == ""
    await pilot.press("ctrl+minus")
    assert box.text == "ared bs" and not fake.of("event")


async def test_enter_again_has_a_waiting_message_read_now(ui):
    fake, app, pilot = await ui()
    fake.sessions["main"]["status"] = "working"
    fake.unread("when you are done", state="later")
    await until(lambda: "waits until it has finished" in seen(app))
    await pilot.press("enter")
    fake.unread("not that file")
    await until(lambda: "enter again" in seen(app))
    await pilot.press("alt+enter", *"more")
    assert not fake.of("now")
    await pilot.press("enter")  # it sends what is in the box
    await until(lambda: fake.of("user"))
    assert not fake.of("now")
    await pilot.press("enter")
    await until(lambda: fake.of("now"))
    fake.unread()
    await until(lambda: "enter again" not in seen(app))
    await pilot.press("enter")
    assert len(fake.of("now")) == len(fake.of("user")) == 1


async def test_a_message_taken_back_replaces_nothing(ui):
    ui.fake.add("kid", parent="main"), ui.fake.add("two", parent="main")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    fake.unread("message a")
    await until(lambda: "message a" in seen(app))
    await pilot.press(*"my draft", "f7", "up")  # all of it is selected
    await until(lambda: box.text == "message a\nmy draft")
    fake.unread("message b")
    await until(lambda: "message b" in seen(app))
    back = asyncio.create_task(app.unqueue(["main"]))  # the answer comes when you are elsewhere
    await asyncio.sleep(0)
    await app.show_session("kid")
    await back
    assert box.text == ""
    await app.show_session("main")
    assert box.text == "message b\nmessage a\nmy draft"
    fake.unread(), fake.got.clear()
    box.text = "@two,@kid go on"
    await pilot.press("enter")
    await until(lambda: len(fake.of("user")) == 2)
    fake.unread("go on", name="kid")  # the other one has read it
    await until(lambda: app.unread("kid") and not app.unread("main"))
    await pilot.press("up")
    await until(lambda: box.text)
    assert box.text == "@kid go on" and {m["session"] for m in fake.of("unqueue")} == {"kid"}


async def test_what_waits_heads_nothing(ui):
    """It stands last, until the agent has read it; folded, both answers are there."""
    fake, app, pilot = await ui()
    fake.sessions["main"]["status"] = "working"
    fake.block(kind="user", text="question A")
    fake.unread("And B?")
    await until(lambda: "And B?" in seen(app))
    fake.block(kind="tool", tool="python", args={"code": "make port"}, state="done", output="")
    fake.block(kind="text", md="The answer to A.", state="done")
    await until(lambda: "The answer to A." in seen(app))
    lines = seen(app)
    assert lines.index("question A") < lines.index("The answer to A.") < lines.index("And B?")
    fake.block(kind="user", text="And B?")
    fake.unread()
    fake.block(kind="text", md="The answer to B.", state="done")
    await until(lambda: "The answer to B." in seen(app) and seen(app).count("And B?") == 1)
    await app.fold_all()
    await settle(pilot)
    assert (
        "The answer to A." in seen(app) and "The answer to B." in seen(app) and "make port" not in seen(app)
    )


async def test_what_you_type_before_the_interface_is_there(ui, monkeypatch):
    """It goes to the conversation that is shown, also if that is not main."""
    ui.fake.sessions.clear(), ui.fake.blocks.clear()
    ui.fake.add("nine")
    mount = LaneApp.on_mount

    async def and_type(app):
        await mount(app)
        app.submit("typed ahead"), app.submit("!ls")

    monkeypatch.setattr(LaneApp, "on_mount", and_type)
    fake, app, pilot = await ui()
    await until(lambda: fake.of("bash"))
    assert [(m["session"], m["text"]) for m in (*fake.of("user"), *fake.of("bash"))] == [
        ("nine", "typed ahead"),
        ("nine", "ls"),
    ]


async def test_every_notice_is_seen(ui):
    """Also below others, and the beginning of a long one."""
    fake, app, pilot = await ui((100, 40))
    await app.screen.mount(ToastRack(id="textual-toastrack"))  # tests have none
    for text in "\n".join(f"line {i}." for i in range(300)), "BEGIN " + "some words " * 1000, "the last":
        fake.send("notify", session="main", title="T", text=text)
    await until(lambda: all(x in seen(app) for x in ("line 0.", "BEGIN", "the last")))


@pytest.mark.parametrize(("seed", "blocks", "steps"), [(1, 20, 30), (12, 1200, 60)])
async def test_whatever_you_do_the_list_is_right(ui, seed, blocks, steps):
    """Keys, switching, folding, visiting and resizing in any order, while blocks come."""
    r, n = random.Random(seed), 0

    def some():
        nonlocal n
        n += 1
        kind = r.choice(["user", "text", "tool", "tool", "event"])
        return {
            "kind": kind,
            "state": "done",
            "text": f"text {n}",
            "md": f"answer {n}\n\n- x",
            "tool": "bash",
            "args": {"script": f"echo {n}"},
            "output": "x\n" * r.randint(0, 9),
        }

    ui.fake.add("kid", [some() for _ in range(150)], parent="main")
    ui.fake.blocks["main"] = [{"id": f"m{i}", **some()} for i in range(blocks)]
    fake, app, pilot = await ui()
    keys = "k j k g G z Z space pageup pageup pagedown escape i shift+up shift+down ctrl+o ctrl+pagedown down up ctrl+end a".split()
    done = []
    for step in range(steps):
        what = r.choice(["key"] * 5 + ["block", "block", "many", "delta", "switch", "size", "visit"])
        done.append(what)
        if what == "key":
            done.append(r.choice(keys))
            await pilot.press(done[-1])
        elif what in ("block", "many"):
            for _ in range(1 if what == "block" else 250):
                fake.block(r.choice(["main", "kid"]), **some())
        elif what == "delta":
            fake.send("delta", session="main", block=f"d{r.randint(0, 3)}", text="word **x** \n")
        elif what == "switch":
            app.call(app.show_session, r.choice(["main", "kid"]))
        elif what == "size":
            await pilot.resize_terminal(r.choice([40, 100, 160]), r.choice([8, 30, 60]))
        else:
            app.call(app.visit, r.choice(list(app.blocks[app.current].values())))
        if step % 30 == 29:
            turns = lambda: list(app.log_view.query(Turn))
            right = lambda: (
                (app.reading or not app.below)
                and not app.building.locked()
                and not any(t.stale() for t in turns())
                and [b["id"] for t in turns() for b in t.items]
                == list(app.blocks[app.current])[app.start : app.stop]
            )
            try:
                await until(right)
            except AssertionError:
                raise AssertionError(f"seed {seed}: {done}") from None
            assert not app.told and sum(len(t.items) for t in turns()) <= 520


async def test_a_lost_connection_comes_back_and_the_end_keeps_your_text(ui):
    ui.fake.add("kid", parent="main")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.text = "for main"
    await app.show_session("kid")
    box.text = "IMPORTANT"
    fake.blocks["kid"] = [{"id": "x", "kind": "event", "text": "WHILE AWAY"}]
    fake.w.transport.abort()
    await until(lambda: app.client.task.done())
    await pilot.press("enter")
    app.run_command("/trust")
    await until(lambda: fake.of("user") and fake.of("trust") and "WHILE AWAY" in seen(app))
    assert [m["text"] for m in fake.of("user")] == ["IMPORTANT"]
    assert not any("ended" in n.message for n in app._notifications)
    box.text = "for the kid"
    fake.block("kid", kind="notice", text="it cannot be saved", unsaved="No space left on device")
    fake.block("kid", kind="event", text="AND LATER")
    await until(lambda: "AND LATER" in seen(app))
    told = []
    app.exit = lambda **kw: told.append(kw["message"])
    fake.send("ending")
    fake.server.close()
    fake.socket.unlink(missing_ok=True)
    fake.w.close()
    await until(lambda: told)
    assert told == [
        "lane has ended\nThe end of the conversation kid could not be saved: No space left on device; you were writing:\nfor main\nfor the kid"
    ]


async def test_lane_has_ended_before_the_interface_is_there(tmp_path):
    kept = open(tmp_path / "kept", "w+b")
    kept.write(
        json.dumps(
            {"current": "main", "drafts": {"main": ["half a thought", None]}, "unsent": [], "shown": {}}
        ).encode()
    )
    app, told = LaneApp(str(tmp_path / "gone.sock"), kept=kept), []
    app.exit = lambda **kw: told.append(kw["message"])
    async with app.run_test():
        await until(lambda: told, 5)
    assert told == [
        "lane has ended unexpectedly; `lane` goes on with its conversations; you were writing:\nhalf a thought"
    ]


# -- the window of loaded blocks, and moments between two things ---------------------------------------------------------------


def talk(n, first=0):
    return [{"kind": "text", "md": f"answer {i}", "state": "done"} for i in range(first, first + n)]


def calls(n):
    return [call(i, output="x") for i in range(n)]


@pytest.mark.parametrize("n, keys", [(2, ["pageup"]), (60, ["pageup"] * 3 + ["pagedown"] * 4)])
async def test_back_at_the_end_you_see_what_comes(ui, n, keys):
    """Also while a block has the focus, and in a conversation that is shorter than the window."""
    ui.fake.add("main", talk(n))
    fake, app, pilot = await ui()
    await pilot.press("tab", *keys)
    await settle(pilot)
    fake.block(kind="text", md="NEWS", state="done")
    await until(lambda: app.here() and "NEWS" in seen(app))
    await pilot.press("escape")
    fake.block(kind="text", md="AND MORE\n\n" * 30 + "THE END", state="done")
    await until(lambda: "THE END" in seen(app))


async def test_keys_are_for_what_you_see(ui, monkeypatch):
    """Also if the block that you were in is no longer loaded."""
    ui.fake.add("main", talk(1000))
    fake, app, pilot = await ui()
    copied = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text, say="": copied.append(text))
    await pilot.press("tab", "ctrl+home")
    await until(lambda: "answer 0 " in seen(app))
    await pilot.press("ctrl+end")
    await until(lambda: "answer 999 " in seen(app) and not app.below)
    await settle(pilot)
    assert app.here() and not app.query_one("#dock").open
    await pilot.press("y")
    await until(lambda: copied)
    assert copied[0].splitlines()[0] in seen(app) and app.sees(app.here())
    await pilot.press("enter")
    await settle(pilot)
    assert "answer 999 " in seen(app)


async def test_back_in_the_conversation_you_are_where_you_were(ui):
    ui.fake.add("main", talk(60))
    fake, app, pilot = await ui()
    for keys in (["tab", "k", "k"], ["pageup", "pageup", "k", "j", "j", "j"]):
        await pilot.press(*keys)
        await settle(pilot)
        at, before = app.here(), log(app)
        await pilot.press("tab")
        assert app.typing
        app.submit("/theme textual-dark")  # a command is no reason to go elsewhere
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        assert app.here() is at and log(app) == before
    await pilot.press("escape")
    app.submit("go on")
    await until(lambda: "answer 59 " in seen(app))
    await pilot.press("tab")
    await until(lambda: app.here() is app.items()[-1])  # what comes then is new


async def test_a_reply_without_an_answer(ui):
    """With calls it leaves nothing between them, at the end of a turn it says so."""
    fake, app, pilot = await ui()
    for i in range(2):
        text = fake.block(kind="text", md="", state="running")
        await until(lambda text=text: app.widget(text))
        fake.block(id=text, kind="text", md="", state="done")
        fake.block(id=f"t{i}", **call(i))
    await until(lambda: re.search(r"echo 0.*\n.*echo 1", seen(app)))
    await pilot.press("tab", "up")
    assert app.here().data["id"] == "t0"
    fake.block(kind="text", state="done", reasoning="Now I write it.")
    fake.block(kind="text", state="done", reasoning="Now I write it.", final=True)
    await until(lambda: seen(app).count("thought: Now") == 2 and "no answer" in seen(app))
    assert seen(app).count("no answer") == 1


async def test_what_comes_while_you_stand_in_a_short_conversation_is_seen(ui):
    """It is laid out before the view holds on to its end again."""
    fake, app, pilot = await ui()
    fake.block(kind="tool", tool="bash", args={"script": "ls"}, state="done", output="a")
    await until(lambda: app.items())
    await settle(pilot)
    view = app.log_view
    view.release_anchor()
    app.rest = time.monotonic() + 9  # flush() waits
    await view.query(Turn).last().mount(Static("one\ntwo\nthree"))
    await settle(pilot)
    app.rest = 0
    await until(lambda: "three" in seen(app), 2)


async def test_many_keys_at_once_are_no_silence(ui):
    """From a tool that types, or a paste in a terminal that does not say that it is one: the process that watches must not take it for a hung plugin."""
    r, w = os.pipe()
    os.set_blocking(r, False)
    fake, app, pilot = await ui(beat=w)
    for _ in range(200):
        app.post_message(Key("a", "a"))
    await until(lambda: len(app.query_one(Prompt).text) == 200)
    assert os.read(r, 65536).count(b"\n") > 100


async def test_a_key_that_was_looked_at_does_not_come_again(ui, tmp_path):
    """The interface that hung with it would hang again."""
    from textual.events import Key

    f = ui.kept
    fake, app, pilot = await ui(kept=f)
    app.keep()
    keys = [Key("f7", None), Key("f8", None)]
    [app.kept.came(k) for k in keys]
    await app.on_event(keys[0])
    _, app, pilot = await ui(kept=f)
    assert [k.key for k in app.kept.keys] == ["f8"]


async def test_an_answer_stays_one_in_the_next_interface(ui, tmp_path, monkeypatch):
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    asks = [
        {"id": x, "session": s, "question": "Which name?", "options": [], "free": True}
        for x, s in (("q1", "main"), ("q2", "kid"))
    ]
    ui.fake.add("kid", parent="main")
    f = ui.kept
    fake, app, pilot = await ui(kept=f)
    await pilot.press(*"a message")
    fake.send("ask", **asks[0])
    await until(lambda: "stays a message" in seen(app))
    await app.show_session("kid")
    fake.send("ask", **asks[1])
    await until(lambda: "Which name?" in seen(app))
    await pilot.press(*"my own")
    app.keep()
    fake.asks = asks
    _, app, pilot = await ui(kept=f)
    await until(lambda: "Which name?" in seen(app))
    assert "stays a message" not in seen(app)
    await pilot.press("enter")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["id"] == "q2" and fake.of("answer")[0]["answer"] == "my own"
    await app.show_session("main")
    assert app.query_one(Prompt).text == "a message"
    await until(lambda: "stays a message" in seen(app))


# -- what is open, and the place where you read --------------------------------------------------------------------


def several(fake, *numbers):
    for i in numbers:
        fake.block(
            id=f"t{i}",
            kind="tool",
            tool="bash",
            args={"script": f"echo {i}"},
            output=f"out {i}\n" * 8,
            state="done",
        )


def opened(app):
    return [w.data["id"] for w in app.items() if not w.folded]


async def test_opening_and_hiding_all_keeps_your_place(ui):
    fake, app, pilot = await ui()
    for i in range(20):
        fake.block(id=f"p{i}", kind="text", state="done", md=f"P{i} " + "word " * 60)
        several(fake, i)
    await until(lambda: "echo 19" in seen(app))

    async def go(to: str) -> int:
        app.goto(app.widget(to))
        app.reveal(app.widget(to), top=True)
        await settle(pilot)
        return app.widget(to).region.y

    app.widget("p0").done.clear()
    fake.block(id="p0", md="P0 " + "word " * 900)  # what is above it grows just as you go there
    await until(lambda: len(app.blocks["main"]["p0"]["md"]) > 4000)
    app.flush(), app.goto(app.widget("t10"))
    await settle(pilot)
    assert app.sees(app.widget("t10"))

    y = await go("t10")
    assert y == app.log_view.region.y
    for outputs in 1, 20, 0:  # the last one, all, none
        await pilot.press("ctrl+o")
        await until(lambda n=outputs: len(opened(app)) == 20 + n)
        await until(lambda: app.here() is app.widget("t10") and app.here().region.y == y)
    app.set_focus(None)  # then it is the block at the top that stays
    await pilot.press("ctrl+o", "ctrl+o")
    await until(lambda: len(opened(app)) == 40)
    await until(lambda: app.top() == ("t10", 0))
    await pilot.press("ctrl+o")
    for at, then in ("p10", "p10"), ("t10", "p11"):
        y = await go(at)
        app.hide_kind("tool")
        await until(lambda: "echo" not in seen(app))
        await until(lambda then=then, y=y: app.here() is app.widget(then) and app.here().region.y == y)
        app.hide_kind("tool")
        await until(lambda: "echo" in seen(app))


async def test_another_width_keeps_your_place(ui):
    """In the middle of a long answer, also while a tile covers it."""
    fake, app, pilot = await ui((140, 40))
    fake.block(kind="text", state="done", md="\n\n".join(f"P{i} " + "word " * 70 for i in range(60)))
    await until(lambda: "P59" in seen(app))
    await pilot.press("pageup", "pageup", "pageup")
    await settle(pilot)
    parts = lambda: [x.split()[0] for x in log(app) if x.strip().startswith("P")]
    before = parts()
    fake.block(kind="table", pane="results", columns=["a"], rows=[[1]], total=1, title="results")
    await until(lambda: app.pane.tiles)
    app.pane.enter()
    await settle(pilot)
    app.pane.put_away()
    await settle(pilot)
    await until(lambda: set(before[:2]) & set(parts()))
    for width in 80, 50, 140:
        await pilot.resize_terminal(width, 40)
        await until(lambda w=width: app.size.width == w)
        await settle(pilot)
        await until(lambda: set(before[:2]) & set(parts()))
    await app.go_out()
    await until(lambda: "P59" in seen(app))
    await pilot.resize_terminal(70, 30)
    await settle(pilot)
    assert not app.reading and app.log_view.scroll_y == app.log_view.max_scroll_y


async def test_what_you_read_stays_when_a_text_grows(ui):
    """And a block above it at the same moment."""
    fake, app, pilot = await ui()
    text = "First.\n\n{}\n\n" + "\n\n".join(f"paragraph {i}" for i in range(60))
    fake.block(id="c", kind="tool", tool="python", args={"code": "1"}, output="", state="running")
    fake.block(id="t", kind="text", md=text.format("…"), state="running")
    await until(lambda: "paragraph 59" in seen(app))
    for _ in range(3):
        await pilot.press("pageup")
        await settle(pilot, 2)
    window = lambda: re.findall(r"paragraph \d+", "\n".join(log(app)))
    before = window()
    assert app.reading and before
    fake.block(id="c", output="\n".join("abcdef"), state="failed")
    code = "```py\n" + "\n".join(f"x{i} = {i}" for i in range(40)) + "\n```"
    fake.block(id="t", kind="text", md=text.format(code), state="done", final=True)
    await settle(pilot, 6)
    assert window() == before


async def test_an_answer_that_is_asked_for_once_more(ui):
    fake, app, pilot = await ui()
    fake.block(id="t", kind="text", state="running", reasoning="hmm")
    await until(lambda: "thinking  hmm" in seen(app))
    fake.send("delta", session="main", block="t", note="It is busy. Trying again", again=time.time() + 40)
    left = lambda: [int(n) for n in re.findall(r"busy. Trying again in (\d+) s", seen(app))]
    await until(left)
    first = left()
    await until(lambda: left() < first)  # it counts down
    fake.send("delta", session="main", block="t", reset=True)  # and now it does not think
    fake.send("delta", session="main", block="t", text="one\n\ntwo")
    await until(lambda: "one" in seen(app) and "two" in seen(app))
    assert "hmm" not in seen(app)
    fake.block(id="t", kind="text", state="done")
    await until(lambda: "Trying again" not in seen(app))


async def test_while_its_conversation_is_shortened_an_agent_works(ui):
    fake, app, pilot = await ui()
    fake.block(
        id="n", kind="notice", text="shortening the conversation …", state="running", time=time.time() - 60
    )
    fake.send(
        "delta", session="main", block="n", note="(HTTP 500) down. Trying again", again=time.time() + 40
    )
    await until(
        lambda: (
            "main working 6" in seen(app)
            and "esc stops" in seen(app)
            and re.search(r"down. Trying again in \d+ s", seen(app))
        )
    )
    fake.block(id="n", kind="notice", text="not shortened: down", state="done")
    await until(
        lambda: "main idle" in seen(app) and "esc stops" not in seen(app) and "Trying again" not in seen(app)
    )


async def test_o_opens_the_file_of_the_agent(ui):
    fake, app, pilot = await ui()
    tree, opened = fake.root / ".lane/trees/x", []
    for d in (fake.root, tree):
        d.mkdir(parents=True, exist_ok=True), (d / "a.py").write_text("x = 1\n")
    app.session["root"] = str(tree)
    app.editor = lambda *a: opened.append(a)
    fake.block(id="f", kind="file", path="a.py", code="x = 1", line=1, title="a.py:1-1")
    await settle(pilot)
    app.widget("f").focus()
    await pilot.press("o")
    assert opened == [("+1", str(tree / "a.py"))]


async def test_a_thought_opens_by_itself(ui):
    fake, app, pilot = await ui(size=(50, 30))
    thought = "I look at the file. " * 30 + "THEEND"
    fake.block(id="a", kind="text", state="running")
    fake.send("delta", session="main", block="a", reasoning=thought)
    await until(lambda: "thinking  " in seen(app))
    fake.block(id="a", kind="text", state="done")
    await until(lambda: "thought: I look" in seen(app))
    w = app.widget("a")
    await pilot.press("tab")
    for _ in range(2):
        await until(lambda: w.size.height == 1)
        await pilot.press("enter")
        await until(lambda: w.size.height > 10 and "THEEND" in seen(app))
        await pilot.press("enter")
    fake.block(id="b", kind="text", state="done", reasoning=thought, md="ANSWER")  # one with an answer, too
    fake.block(id="c", kind="text", state="done", md="FIRST\n\nSECOND")
    await until(lambda: "SECOND" in seen(app) and "THEEND" not in seen(app))
    for id, line in ("b", app.widget("b").region.height - 1), ("c", 0):
        await pilot.click(app.widget(id), offset=(3, line))  # a click on the answer only goes there
        await settle(pilot)
        assert app.here() is app.widget(id)
        assert "ANSWER" in seen(app) and "SECOND" in seen(app) and "THEEND" not in seen(app)
    await pilot.press("up", "enter")
    await until(lambda: "ANSWER" in seen(app) and "THEEND" in seen(app))


async def test_what_is_not_open_can_be_hidden(ui):
    fake, app, pilot = await ui((100, 50))
    fake.block(id="u", kind="user", text="question")
    fake.block(id="a", kind="text", state="done", reasoning="first thought")
    several(fake, 0, 1)
    fake.block(id="b", kind="text", state="done", reasoning="second thought", md="ANSWER")

    async def shown(*want: str) -> None:
        await until(lambda: [w.data["id"] for w in app.items()] == [*want])
        await settle(pilot, 1)

    await shown("u", "a", "t0", "t1", "b")
    app.hide_kind("thinking")
    await shown("u", "t0", "t1", "b")
    assert "thought" not in seen(app) and "ANSWER" in seen(app)
    await pilot.press("ctrl+t")  # the last one is open
    await until(lambda: "second thought" in seen(app))
    app.hide_kind("tool")
    await shown("u", "b")
    await pilot.press("ctrl+o")
    await shown("u", "t1", "b")
    several(fake, 2)  # a new one takes its place
    await shown("u", "b", "t2")
    await pilot.press("ctrl+o", "ctrl+t")
    await shown("u", "a", "t0", "t1", "b", "t2")
    await pilot.press("ctrl+o", "ctrl+t")
    await until(lambda: "t2" not in ids(app) and "a" not in ids(app))
    fake.block(id="c", kind="text", state="running")  # what is on its way, too
    fake.send("delta", session="main", block="c", reasoning="third thought")
    await settle(pilot)
    assert "third" not in seen(app)
    fake.send("delta", session="main", block="c", text="MORE")
    await until(lambda: "MORE" in seen(app))
    assert "third" not in seen(app)
    app.hide_kind("tool"), app.hide_kind("thinking")
    await shown("u", "a", "t0", "t1", "b", "t2", "c")
    app.hide_kind("tool")
    fake.block(id="mine", **call("mine", by="user"))  # what you run yourself stays
    await shown("u", "a", "b", "c", "mine")
    assert "out mine" in seen(app)


async def test_the_setting_of_pi_hides_the_thinking(ui):
    fake, app, pilot = await ui()
    fake.block(kind="text", state="done", reasoning="THOUGHT", md="FIRST\n\nSECOND")
    await until(lambda: "THOUGHT" in seen(app))
    app.take_settings({**app.settings, "hideThinkingBlock": True})
    await until(lambda: "THOUGHT" not in seen(app))
    await pilot.press("tab")
    for thought in (True, False):  # in an answer you can still look at it
        await pilot.press("enter")
        await until(lambda t=thought: "SECOND" in seen(app) and ("THOUGHT" in seen(app)) == t)
    app.hide_kind("thinking")
    app.take_settings({**app.settings, "copyOnSelect": False})  # another setting leaves it as you have chosen
    await until(lambda: "THOUGHT" in seen(app))


async def test_when_each_turn_began(ui, monkeypatch):
    """At the right, in your time zone, and only if there is room. The text stays where it is, and is copied without it."""
    utc, now = lambda *when: datetime.fromisoformat("%d-%02d-%02d %02d:%02d+00:00" % when).timestamp(), [0.0]
    monkeypatch.setattr(app_, "time", SimpleNamespace(**{**vars(time), "time": lambda: now[0]}))
    now[0] = utc(2026, 7, 2, 21, 30)  # 23:30 in Berlin
    fits = "x" * 87
    ui.fake.add(
        "main",
        [
            {"kind": "user", "text": "in winter", "time": utc(2026, 1, 15, 12, 0)},
            {"kind": "text", "md": "an answer", "state": "done", "time": utc(2026, 1, 15, 12, 1)},
            {"kind": "user", "text": "around midnight", "time": utc(2026, 7, 1, 21, 59)},
            {"kind": "user", "text": "today\nand more", "time": utc(2026, 7, 1, 22, 0)},
            {"kind": "event", "text": "job 1 has ended", "time": utc(2026, 7, 2, 10, 5)},
            {"kind": "user", "text": fits, "time": utc(2026, 7, 2, 10, 6)},
            {"kind": "user", "text": fits + "x", "time": utc(2026, 7, 2, 10, 7)},
            {"kind": "user", "text": fits + "x\nand so on", "time": utc(2026, 7, 2, 10, 8)},
            {"kind": "user", "text": "of an old lane"},
            {"kind": "user", "text": "odd", "time": "x"},
            {"kind": "user", "text": "odder", "time": 1e300},
        ],
    )
    fake, app, pilot = await ui((100, 50))
    rows = lambda: [x.rstrip(" ▁▂▃▄▅▆▇█") for x in seen(app).splitlines()]
    await until(lambda: "odder" in seen(app))
    off = rows()
    assert ":" not in "".join(x for x in off if "winter" in x or "ended" in x or "today" in x)

    def shown(zone, times=True):
        app.take_settings({**app.settings, "timestamps": zone})
        return until(lambda: (rows() != off) == times)

    await shown("Europe/Berlin")
    times = [b[len(a) :].strip() for a, b in zip(off, rows(), strict=True) if a != b]
    assert times == ["2026-01-15 13:00", "2026-07-01 23:59", "00:00", "12:05", "12:06", "12:08"]
    assert all(b.startswith(a) for a, b in zip(off, rows(), strict=True))  # nothing has moved
    for b in app.query(Block):  # one colour behind the whole line, also between a text and its time
        assert not b.began or len({x.style and x.style.bgcolor for x in b.render_line(0)}) == 1
    app.take_settings({**app.settings, "timestamps": "Asia/Tokyo"})
    await until(lambda: any("today" in x and "2026-07-02 07:00" in x for x in rows()))  # it is the 3rd there
    await shown("Europe/Berlin")
    now[0] += 1800  # midnight, and nobody does anything
    await until(lambda: any("today" in x and x.endswith("2026-07-02 00:00") for x in rows()))
    await shown("Nowhere/Here", False)  # the zones of this computer have gone since lane started
    await shown(False, False)

    await shown("Europe/Berlin")
    w = next(w for w in app.widgets() if w.data.get("text") == "today\nand more")
    at = w.content_region
    await pilot.mouse_down(offset=(at.x, at.y))
    for x in (at.right - 2, at.right - 1):
        await pilot.hover(offset=(x, at.y))
    await pilot.mouse_up(offset=(at.right - 1, at.y))
    await until(lambda: app.clipboard == "today")
    w.focus()
    await pilot.press("y")
    await until(lambda: app.clipboard == "today\nand more")
    await pilot.resize_terminal(18, 50)
    await settle(pilot)
    assert "odder" in seen(app) and "2026-07-02" not in seen(app)


async def test_a_message_older_than_the_question_is_no_answer(ui, monkeypatch):
    """Also if you have had it in your editor, or looked at an earlier one, since the question came."""
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
    fake, app, pilot = await ui()
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    app.settings["externalEditor"] = "true"
    await pilot.press(*"one", "enter")
    for i, keys in enumerate((["ctrl+g"], ["up", "down"], ["up", "enter"])):
        await typed(app, pilot, *f"also {i}")
        fake.send("ask", id=f"q{i}", session="main", question="Delete it?", options=["yes", "no"], free=True)
        await until(lambda: app.asking)
        await pilot.press(*keys, "enter")
        await until(lambda i=i: fake.of("answer") or fake.of("user")[-1]["text"] == f"also {i}")
        assert not fake.of("answer"), keys
        fake.send("asked", id=f"q{i}")
        await until(lambda: not app.asking)


# -- folding, and staying where you are ---------------------------------------------------------------------------


def call(i, **kw):
    return {
        "kind": "tool",
        "tool": "bash",
        "args": {"script": f"echo {i}"},
        "output": f"out {i}\n" * 8,
        "state": "done",
        **kw,
    }


def turns(n, words=1):
    return [
        b
        for i in range(n)
        for b in (
            {"kind": "user", "text": f"QUESTION {i}"},
            call(i),
            call(i),
            {"kind": "text", "md": f"ANSWER {i} " + "word " * words, "state": "done"},
        )
    ]


def log(app):
    """The lines of the conversation that you see."""
    r = app.log_view.region
    return [x[r.x : r.right - 3].rstrip() for x in seen(app).split("\n")[r.y : r.bottom]]


async def test_a_table_without_a_title_folds(ui):
    fake, app, pilot = await ui()
    fake.block(kind="table", columns=["name", "loss"], rows=[["run1", 2], ["run2", 4]], total=2)
    await until(lambda: "run2" in seen(app))
    await settle(pilot)
    before = log(app)
    await pilot.press("tab", "space")
    await until(lambda: "run2" not in seen(app))
    assert len([x for x in log(app) if x.strip(" █")]) == 1  # a line to open it again
    await pilot.press("space", "escape")
    await until(lambda: log(app) == before)


async def test_folding_all_keeps_your_place_and_counts_for_what_is_not_loaded(ui):
    ui.fake.add("main", turns(100, words=60))
    fake, app, pilot = await ui()
    app.goto(app.widget("main365"))  # a call of turn 91
    await settle(pilot)
    await pilot.press("Z")
    await until(lambda: "QUESTION 91" in "\n".join(log(app)) and "echo" not in seen(app))
    assert app.here().data["text"] == "QUESTION 91"
    await pilot.press("ctrl+home")
    await until(lambda: "QUESTION 0" in seen(app) and "ANSWER 0" in seen(app))
    assert "echo" not in seen(app)
    app.submit("/fold none")
    await until(lambda: "echo 0" in seen(app))
    app.submit("/fold all")
    await until(lambda: "ANSWER 0" in seen(app) and "echo" not in seen(app))


async def test_folding_a_kind_folds_also_what_starts_open(ui):
    fake, app, pilot = await ui()
    mine = {"kind": "tool", "tool": "bash", "by": "user", "state": "done"}
    fake.block(**mine, args={"script": "ls"}, output="one.py\ntwo.py\n3\n4\n5")
    fake.block(kind="diff", path="a.py", diff="-old line\n+new line")
    await until(lambda: "two.py" in seen(app) and "new line" in seen(app))
    await pilot.press("ctrl+o")  # all are open already
    await until(lambda: "two.py" not in seen(app))
    assert "new line" in seen(app)  # another kind
    fake.block(
        **mine, args={"script": "ls sub"}, output="three.py\nfour.py\n3\n4\n5"
    )  # what comes later starts as always
    await until(lambda: "four.py" in seen(app) and "two.py" not in seen(app))
    fake.block(kind="diff", path="b.py", diff="+second change")
    await until(lambda: "second change" in seen(app))
    for one, two in ((False, False), (False, True), (True, True)):  # none, the last, all
        app.run_command("/fold diff")
        await until(
            lambda one=one, two=two: ("new line" in seen(app), "second change" in seen(app)) == (one, two)
        )


async def test_a_long_call_opens_at_its_beginning(ui):
    fake, app, pilot = await ui()
    fake.block(
        kind="tool",
        tool="bash",
        args={"script": "seq 100"},
        output="\n".join(f"L{i}." for i in range(100)),
        state="done",
    )
    await until(lambda: "seq 100" in seen(app))
    await pilot.press("tab", "enter")
    await until(lambda: "L9." in seen(app))
    await settle(pilot)
    assert "seq 100" in seen(app)


async def test_you_get_to_the_end_while_earlier_blocks_are_loaded(ui):
    ui.fake.add("main", talk(1000))
    fake, app, pilot = await ui()
    await pilot.press(*"hello")
    app.call(app.go_first)
    await until(app.building.locked)
    await pilot.press("enter")
    await until(lambda: "answer 999" in seen(app) and not app.below)
    await settle(pilot)
    assert "answer 999" in seen(app) and not app.reading


async def test_choosing_from_a_list(ui):
    fake, app, pilot = await ui()
    for keys, picked in ("row 2", "row 2"), (["tab", "down", "down"], "row 2"), (["ctrl+c"], None):
        got = asyncio.ensure_future(app.pick("Which?", [(f"row {i}", f"row {i}") for i in range(12)]))
        await until(lambda: isinstance(app.screen, Pick))
        await settle(pilot, 1)
        await typed(app, pilot, *keys)
        if picked:
            await until(lambda keys=keys: len(keys) == 3 or app.screen.query_one(Choices).rows == [2])
            await pilot.press("enter")
        assert await asyncio.wait_for(got, 15) == picked and not app.query_one(Prompt).text, keys
        await until(lambda: len(app.screen_stack) == 1)


async def test_ctrl_c_closes_what_is_open(ui):
    fake, app, pilot = await ui()
    for command, there in ("/help", "In the message box"), ("/settings", ""), ("/history", ""):
        app.run_command(command)
        await until(lambda there=there: len(app.screen_stack) == 2 and there in seen(app))
        if command == "/help":  # it is read from its beginning
            await pilot.press("end")
            await until(lambda: "/model [name]" in seen(app) and "/new [name]" in seen(app))
        await pilot.press("ctrl+c")
        await until(lambda: len(app.screen_stack) == 1)
    assert not app.again.what


async def test_a_pasted_picture_is_named_as_its_agent_finds_it(ui, monkeypatch):
    ui.fake.add("kid", parent="main", root=str(ui.fake.root / "sub"))
    fake, app, pilot = await ui()
    monkeypatch.setattr(LaneApp, "is_headless", False), monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(app, "clipboard_tool", lambda: (["wl-copy"], ["wl-paste"]))
    monkeypatch.setattr("lane.ui.app.subprocess.run", lambda *a, **k: SimpleNamespace(stdout=b"image/png"))
    for name in ("main", "kid"):
        (fake.root / ".lane/s" / name).mkdir(parents=True)  # as the supervisor does, before anybody sees them
    names = [app.picture_from_clipboard().strip(" @")]
    await app.show_session("kid")
    names.append(app.picture_from_clipboard().strip(" @"))
    assert (
        (fake.root / names[0]).is_file()
        and (fake.root / "sub").mkdir() is None
        and (fake.root / "sub" / names[1]).is_file()
    )
    fake.root.rename(fake.root.parent / "moved")
    assert not app.picture_from_clipboard() and not fake.root.exists()  # no second project where it was


async def test_data_in_one_line_does_not_fill_the_conversation(ui):
    fake, app, pilot = await ui()
    fake.block(kind="diff", path="a.json", diff="@@ -0,0 +1 @@\n+" + "[1, 2], " * 5000)
    fake.block(kind="user", text="after")
    await until(lambda: "after" in seen(app) and "more characters" in seen(app))
    assert app.log_view.max_scroll_y < 40


async def test_keys_ahead_of_a_dialog_are_for_the_dialog(ui):
    """Nothing of it goes to the agent."""
    fake, app, pilot = await ui()
    fake.answers["models"] = {
        "models": [{"provider": "a", "id": x, "available": True} for x in ("m1", "opus")]
    }
    for i, text in enumerate(("first apple", "then opus", "last pear")):
        fake.block(id=f"u{i}", kind="user", text=text)
    await until(lambda: "last pear" in seen(app))
    burst(app, *"/model", "enter", *"opus", "enter")
    await until(lambda: fake.of("set"))
    assert fake.of("set")[0]["model"] == "a/opus" and not app.base.query_one(Prompt).text
    for command in ["ctrl+r"], [*"/history", "enter"]:
        await until(lambda: app.typing and len(app.screen_stack) == 1)
        burst(app, *command, *"opus", "enter")
        await until(lambda: app.base.query_one(Prompt).text == "then opus")
        app.base.query_one(Prompt).text = ""
    await until(lambda: app.typing and len(app.screen_stack) == 1)
    await pilot.press("shift+up")
    for before in [], ["shift+up"]:  # also from the conversation, where letters are keys
        burst(app, *before, *"/opus")
        await until(lambda: len(app.screen_stack) == 2 and app.screen.query_one("Input").value == "opus")
        await pilot.press("escape")
    assert not fake.of("user")


async def test_what_you_type_while_another_agent_opens_is_for_that_one(ui):
    ui.fake.add("kid", [], parent="main", status="working")
    fake, app, pilot = await ui()
    async with app.building:  # as while many blocks are loaded
        burst(app, *"/agents kid", "enter", *"go", "enter", "escape")
        await asyncio.sleep(0.3)  # the message box waits, so no pilot.pause()
        assert not fake.of("user") and not fake.of("stop")
    await until(lambda: fake.of("stop"))
    assert [(m["session"], m["text"]) for m in fake.of("user")] == [("kid", "go")]
    assert fake.of("stop")[0]["session"] == "kid"


async def test_the_next_model_is_for_the_agent_on_screen_as_you_press(ui):
    ui.fake.add("kid", [], parent="main")
    fake, app, pilot = await ui()
    answers, real = asyncio.Event(), app.ask

    async def ask(op, **fields):
        if op == "models":
            await answers.wait()
            return {"models": [{"provider": "a", "id": x, "available": True} for x in ("m1", "m2")]}
        return {**await real(op, **fields), "model": "a/m1"}

    app.ask = ask
    burst(app, "ctrl+p", "ctrl+pagedown")
    await until(lambda: app.current == "kid")
    answers.set()
    await until(lambda: any("model" in m for m in fake.of("set")))
    assert {m["session"] for m in fake.of("set")} == {"main"}


async def test_what_you_had_not_sent_when_lane_went_is_there_the_next_time(ui):
    fake, app, pilot = await ui()
    burst(app, *"half a thought")
    await until(lambda: app.base.query_one(Prompt).text == "half a thought")
    app.ended()  # the connection is gone for good
    fake, again, pilot = await ui()
    await until(lambda: again.base.query_one(Prompt).text == "half a thought")
