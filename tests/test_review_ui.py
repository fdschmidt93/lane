"""The interface on a scripted supervisor: odd blocks, switching, dialogs, small terminals, plugin files."""

import asyncio
import builtins
import io
import itertools
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_supervisor import until
from textual._context import active_app
from textual.events import Key
from textual.keys import _character_to_key

from lane.ui import agents, api
from lane.ui.app import Block, LaneApp, Prompt, Turn
from lane.ui.choices import Choices
from lane.ui.defaults import scroll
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
            "ids": name,
            "was": [],
            "tags": [],
            "report": "",
            "began": None,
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
            elif m.get("rid"):
                self.send("answer", rid=m["rid"], **self.answers.get(m["op"], {}))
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


async def test_control_characters_do_not_reach_the_terminal(ui):
    fake, app, pilot = await ui()
    evil = "a\x1b[2J\x1b]0;title\x07b\x9b31mc\rd"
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
    for screen in app.screen_stack:
        text = "\n".join("".join(s.text for s in line) for line in screen._compositor.render_strips())
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", text), repr(
            re.search(r".{5}[\x00-\x08\x0b-\x1f\x7f-\x9f].*", text)[0]
        )


# -- blocks when switching, folding, paging -----------------------------------------------------------------------


async def test_no_block_is_lost_or_doubled_while_switching(ui):
    ui.fake.add("kid", [{"kind": "text", "md": f"k{i}"} for i in range(30)])
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "text", "md": f"m{i}"} for i in range(30)]
    fake, app, pilot = await ui()
    for i in range(12):
        fake.block("kid", kind="user" if i % 3 else "text", text=f"kn{i}", md="x")
        fake.block("main", kind="user" if i % 4 else "text", text=f"mn{i}", md="x")
        app.call(lambda i=i: app.show_session("kid" if i % 2 else "main"))
        fake.block("kid", kind="text", md=f"ka{i}")
        await asyncio.sleep(0.01 * (i % 3))
    await settle(pilot, 6)
    for name in ("kid", "main"):
        await app.show_session(name)
        await settle(pilot)
        assert ids(app) == list(app.blocks[name])
    assert len(app.blocks["kid"]) == 54


@pytest.mark.parametrize("what", ["switch", "fold"])
async def test_a_block_that_arrives_while_a_turn_is_drawn(ui, monkeypatch, what):
    ui.fake.add("kid", [{"kind": "user", "text": "k"}, {"kind": "text", "md": "k"}])
    fake, app, pilot = await ui()
    remove = Turn.remove_children

    async def slowly(self, *a):
        await remove(self, *a)
        await asyncio.sleep(0.2)

    if what == "fold":
        await app.show_session("kid")
        await app.fold_all(True)
    monkeypatch.setattr(Turn, "remove_children", slowly)
    app.call(lambda: app.show_session("kid") if what == "switch" else app.fold_all(False))
    await asyncio.sleep(0.1)
    fake.block("kid", id="new", kind="tool", args={}, state="done")
    await settle(pilot, 8)
    assert ids(app) == ["kid0", "kid1", "new"]


async def test_a_delta_for_an_unknown_block_shows_it(ui):
    fake, app, pilot = await ui()
    fake.send("delta", session="main", block="t1", text="streamed")
    await until(lambda: "streamed" in seen(app))
    fake.block(id="t1", kind="text", md="streamed whole", state="done")
    await until(lambda: "streamed whole" in seen(app))
    assert ids(app) == ["t1"]


async def test_a_folded_turn_shows_the_answer_that_arrives(ui):
    fake, app, pilot = await ui()
    fake.block(kind="user", text="question")
    fake.block(kind="tool", tool="bash", args={"script": "ls"}, state="done")
    await until(lambda: len(app.items()) == 2)
    await app.fold_all(True)
    fake.block(id="t", kind="text", md="", state="running")
    fake.send("delta", session="main", block="t", text="the answer")
    await until(lambda: "the answer" in seen(app), 3)
    assert "ls" not in seen(app)


@pytest.mark.parametrize("how", ["turn failed: bad request", "stopped"])
async def test_a_folded_turn_says_that_it_did_not_end_well(ui, how):
    fake, app, pilot = await ui()
    remark = [{"kind": "text", "md": "I look at it now.", "state": "done"}] if how != "stopped" else []
    for b in (
        {"kind": "user", "text": "Is it done?"},
        *calls(1),
        *remark,
        *calls(1),
        {"kind": "notice", "text": how},
        {"kind": "user", "text": "And now?"},
    ):
        fake.block(**b)
    await until(lambda: "And now?" in seen(app))
    await pilot.press("tab", "Z")
    await until(lambda: "echo" not in seen(app))
    assert re.search(rf"Is it done\?.*{how}.*And now\?", seen(app), re.S)


async def test_going_up_past_the_loaded_blocks_keeps_the_place(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "event", "text": f"event {i}"} for i in range(300)]
    fake, app, pilot = await ui()
    app.goto(app.items()[0])
    await pilot.pause()
    assert app.here().data["id"] == "m180"
    await pilot.press("k")
    await settle(pilot)
    assert app.here().data["id"] == "m179"
    assert ids(app) == list(app.blocks["main"])[60:]
    await app.go_message(-1)  # there is no message before it, so to the beginning
    await settle(pilot)
    assert app.here().data["id"] == "m0"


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
    await app.go_out()
    fake.block(id="end", kind="user", text="end")
    await until(
        lambda: len(app.items()) <= 400 and app.items()[-1].data["id"] == "end" and "█ end" in seen(app)
    )


@pytest.mark.parametrize("before", [0, 60])
async def test_unfolded_block_stays_in_view_while_it_grows(ui, before):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "event", "text": f"m{i}"} for i in range(before)]
    fake, app, pilot = await ui()
    fake.block(id="t", kind="tool", tool="bash", args={"script": "make"}, state="running", output="")
    await until(lambda: ids(app)[-1:] == ["t"])
    await pilot.press("tab", "enter")
    fake.block(id="t", kind="tool", output="line one", state="running")
    await until(lambda: "line one" in seen(app))
    fake.block(id="t", kind="tool", output="line one\nline two", state="done")
    await until(lambda: "line two" in seen(app))
    assert app.here().data["id"] == "t"


async def test_typing_goes_to_the_prompt_after_switching(ui):
    ui.fake.add("kid", [{"kind": "text", "md": "k"}])
    ui.fake.blocks["main"] = [{"id": "m", "kind": "text", "md": "m"}]
    fake, app, pilot = await ui()
    await pilot.press("tab")
    assert isinstance(app.focused, Block)
    await app.show_session("kid")
    await settle(pilot)
    assert app.typing


async def test_keys_type_in_the_prompt_and_move_outside(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "user", "text": f"m{i}"} for i in range(5)]
    fake, app, pilot = await ui()
    text = "jk []?gGzZiyo"
    await pilot.press(
        *[
            "space"
            if c == " "
            else "left_square_bracket"
            if c == "["
            else "right_square_bracket"
            if c == "]"
            else "question_mark"
            if c == "?"
            else c
            for c in text
        ]
    )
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
    fake, app, pilot = await ui()
    await pilot.press(*"one", "enter", *"draft", "up")
    assert app.query_one(Prompt).text == "one"
    await pilot.press("down")
    assert app.query_one(Prompt).text == "draft"
    await pilot.press("up", "ctrl+c")
    assert app.query_one(Prompt).text == "draft"


@pytest.mark.parametrize(
    ("keys", "told"),
    [
        (["up", "ctrl+u", "ctrl+d", "ctrl+d"], "my draft"),  # an earlier message, of which you deleted all
        (["up", "!", "/detach"], "my draft\none!"),  # you made something else of it
        (["up", "!", "up", "/detach"], "one!\nmy draft"),
        (["up", "!", "show kid", "/detach"], "one!\nmy draft"),
        (["up", "!", "keep", "/detach"], "my draft\none!"),  # an interface that failed, and the one after it
        (
            ["tab", "shift+up", "ctrl+c", "ctrl+c", "ctrl+c"],
            "my draft",
        ),  # the first one clears the message, wherever you are
        (["ctrl+c", *"new", "enter", "/detach"], None),
    ],
)  # you cleared it and went on
async def test_leaving_tells_all_that_you_wrote(ui, tmp_path, keys, told):
    ui.fake.add("main", [{"kind": "text", "md": "hello"}])
    ui.fake.add("kid", parent="main")
    with open(tmp_path / "kept", "w+b") as f:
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
        assert ("" if said[0] is None else said[0]).partition("you were writing:\n")[2] == (
            told or ""
        ) and len(said) == 1


async def test_a_command_that_begins_a_message_keeps_yours(ui):
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    await pilot.press(*"one", "enter", *"draft", "up", "ctrl+u", "slash", *"show", "enter")
    await until(lambda: box.text.startswith("/show "))
    await pilot.press("escape", "ctrl+u", "up")
    assert box.text == "draft"


async def test_what_you_copied_from_a_python_session_runs(ui):
    fake, app, pilot = await ui()
    for text in (">>> print(1)", ">print(2)", ">", "!", "> a quote"):
        app.query_one(Prompt).text = text
        await pilot.press("enter")
    await until(lambda: fake.of("user"))
    assert [m["text"] for m in fake.of("python")] == ["print(1)", "print(2)"] and not fake.of("bash")


async def test_a_letter_with_alt_is_no_letter(ui):
    fake, app, pilot = await ui()
    await pilot.press(*"one")
    app.post_message(Key("alt+d", "d"))  # as terminals without kitty's protocol send it
    await pilot.pause()
    await pilot.press("s")
    assert app.query_one(Prompt).text == "ones"


async def test_an_earlier_message_that_you_change_is_yours(ui, tmp_path):
    ui.fake.add("kid", parent="main")
    with open(tmp_path / "kept", "w+b") as f:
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
        app.keep()
        _, app, pilot = await ui(kept=f)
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


async def test_the_end_of_lane_tells_all_drafts(ui):
    ui.fake.add("kid", parent="main")
    fake, app, pilot = await ui()
    await pilot.press(*"for main")
    await app.show_session("kid")
    await pilot.press(*"for kid")
    told, app.exit = [], lambda message, **_: told.append(message)
    fake.server.close()
    fake.socket.unlink(missing_ok=True)
    fake.w.transport.abort()
    await until(lambda: told)
    assert "for main\nfor kid" in told[0]


async def test_completion_at_the_cursor(ui):
    (ui.fake.root / "readme.md").write_text("")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.text = "see rea and more"
    box.move_cursor((0, 7))
    await pilot.press("tab")  # there is only one, so it does not ask
    await until(lambda: box.text == "see readme.md and more" and box.cursor_location == (0, 14))


async def test_tab_without_a_word_only_shows_what_there_is(ui):
    fake, app, pilot = await ui()
    await pilot.press(*"see ", "tab")
    await until(lambda: app.menu.open)
    assert [r[1] for r in app.menu.rows] == [".lane/"] and app.query_one(Prompt).text == "see "


# -- questions -------------------------------------------------------------------------------------------------------


async def test_enter_meant_for_the_prompt_does_not_approve(ui):
    fake, app, pilot = await ui()
    await pilot.press(*"run the")
    fake.ask("q1", "Delete everything?", ["yes", "no"])
    await until(lambda: "Delete everything?" in seen(app))
    await pilot.pause(0.6)
    await pilot.press(*"tests", "enter", "enter")
    assert [m["text"] for m in fake.of("user")] == ["run thetests"] and not fake.of("answer")
    await pilot.press("1", "enter")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "yes" and len(fake.of("user")) == 1
    assert "Delete everything?" not in seen(app)


async def test_own_words_answer_an_agent_but_not_lane(ui):
    fake, app, pilot = await ui()
    fake.send("ask", id="q1", session=None, question="Allow it?", options=["yes", "no"], free=False)
    fake.send("ask", id="q2", session="main", question="Name?", options=[], free=True)
    await until(lambda: "Allow it?" in seen(app))
    await pilot.pause(0.6)
    await pilot.press(*"yes please", "enter")  # neither a number nor a choice: you still have it
    await until(lambda: any("Answer with a number from 1 to 2" in n.message for n in app._notifications))
    assert app.query_one(Prompt).text == "yes please"
    await pilot.press("ctrl+u", *"YES", "enter")
    await until(lambda: "Name?" in seen(app))
    assert "Allow it?" not in seen(app)
    await pilot.press(*"Eve", "enter")  # at once: the question has only just come up
    await pilot.pause(0.6)
    await pilot.press(*"Ada", "enter")
    await until(lambda: len(fake.of("answer")) == 2)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q1", "yes"), ("q2", "Ada")]
    assert [m["text"] for m in fake.of("user")] == ["Eve"]


async def test_a_question_of_a_server_is_answered_only_where_it_stands(ui):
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
    await pilot.pause(0.6)
    await pilot.press(*"fix it", "enter")
    await pilot.press("escape")
    app.submit("@main and this")
    await until(lambda: len(fake.of("user")) == 2)
    assert [(m["session"], m["text"]) for m in fake.of("user")] == [
        ("two", "fix it"),
        ("main", "and this"),
    ] and not fake.of("answer")
    app.run_command("/agents main")
    await until(lambda: app.current == "main" and not app.building.locked())
    for text in "because", "Ada":
        await pilot.pause(0.6)
        await pilot.press(*text, "enter")
    await until(lambda: len(fake.of("answer")) == 2)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q1", "because"), ("q2", "Ada")]


async def test_escape_declines_a_question_of_lane_and_of_an_agent(ui):
    fake, app, pilot = await ui()
    fake.send("ask", id="q1", session=None, question="Allow it?", options=["yes", "no"], free=False)
    await until(lambda: "Allow it?" in seen(app))
    await pilot.pause(0.6)  # an older question; see test_keys_do_not_hit_a_question_that_just_came
    await pilot.press("escape")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] is None and not fake.of("stop")
    fake.send("ask", id="q2", session="main", question="Name?", options=[], free=True)
    await until(lambda: "Name?" in seen(app))
    await pilot.pause(0.6)
    await pilot.press("escape")
    await until(lambda: len(fake.of("answer")) == 2)
    assert fake.of("answer")[1]["answer"] is None and not fake.of("stop")


async def test_a_question_does_not_cover_an_open_dialog(ui):
    fake, app, pilot = await ui()
    app.submit("/thinking")
    await until(lambda: isinstance(app.screen, Pick))
    fake.ask("q1", "Delete everything?", ["yes", "no"])
    fake.ask("q2", "And this?", ["yes", "no"])
    await settle(pilot, 4)
    await pilot.press("enter")  # for the open one
    await until(lambda: fake.of("set"))
    await until(lambda: "Delete everything?" in seen(app))
    fake.send("asked", id="q1")  # answered elsewhere
    await until(lambda: "And this?" in seen(app))
    fake.send("asked", id="q2")
    await until(lambda: "And this?" not in seen(app))
    assert not fake.of("answer") and app.typing and len(app.screen_stack) == 1


async def test_a_link_answers_only_its_own_question(ui):
    fake, app, pilot = await ui()
    fake.ask("q1", "Delete everything?", ["yes", "no"])
    fake.ask("q2", "And this?", ["yes", "no"])
    await until(lambda: "Delete everything?" in seen(app))
    fake.send("asked", id="q1")
    await until(lambda: "And this?" in seen(app))
    app.submit("/answer #q1 1")
    app.submit("/answer #q2 2")
    await until(lambda: fake.of("answer"))
    assert [(m["id"], m["answer"]) for m in fake.of("answer")] == [("q2", "no")]


async def test_answer_says_who_asks(ui):
    ui.fake.add("deploy")
    fake, app, pilot = await ui()
    fake.send("ask", id="q", session="deploy", question="Release 1.2 now?", options=["yes", "no"], free=True)
    await until(lambda: app.question("deploy"))
    app.submit("/answer yes")
    await until(lambda: "main asks nothing; deploy does" in [n.message for n in app._notifications])
    assert not fake.of("answer")


@pytest.mark.parametrize("size", [(60, 15), (100, 30)])
async def test_the_choices_of_a_long_question_are_visible(ui, size):
    fake, app, pilot = await ui(size)
    fake.ask("q", "Run this?\n" + "\n".join(f"line {i}" for i in range(60)), ["yes", "no"])
    await until(lambda: "Run this?" in seen(app))
    await settle(pilot)
    text = seen(app)
    assert "1 yes" in text and "2 no" in text and "all of it" in text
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


async def test_huge_blocks_do_not_hold_up_the_interface(ui):
    fake, app, pilot = await ui()
    slow, code = [0], "x = foo(1, 'a')  # c\n" * 9500
    fake.block(kind="say", md=f"```python\n{code}```")
    fake.block(kind="file", path="a.py", code=code)
    fake.block(kind="tool", tool="bash", args={"script": "ls"}, output=code, state="done")
    fake.block(kind="user", text="after")

    async def lag():
        while True:
            t = time.process_time()  # not the clock: other tests run beside this one
            await asyncio.sleep(0.01)
            slow[0] = max(slow[0], time.process_time() - t)

    task = asyncio.create_task(lag())
    await until(lambda: "after" in seen(app), 30)
    task.cancel()
    assert slow[0] < 4 * busy()  # it was almost 6; the watcher gives up at 8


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
    await until(lambda: "bottom" in seen(app), 4)  # that at the side has no room here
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
    "one": "return (1,)",
    "number": "return 5",
    "dict": "return {'a': 1}",
    "list": "return ['a']",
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
        await until(lambda: ran == {0, 1, 2, 3}, 4)
        await settle(pilot)
        if how in ("three", "one", "exit", "late"):  # what cannot be drawn is drawn as ever
            assert "hello" in seen(app), how
        if how == "exit":
            assert "main idle" in seen(app)
    f.unlink()
    app.tick()
    await until(lambda: "hello" in seen(app) and "main idle" in seen(app), 4)
    assert not any(
        n.startswith("lane_ui_") and not n.endswith("_visuals") for n in sys.modules
    )  # that one is lane's own


async def test_defaults_come_back(ui):
    fake, app, pilot = await ui()
    fake.block(kind="user", text="hello")
    f = put(
        fake,
        "hits = []\n@panel('status', 'top')\ndef s(): return Text('MY LINE')\n@render('user')\ndef u(b): return Text('MY ' + b['text'])\n@command('help')\ndef h(a): hits.append(a)\n@key('question_mark')\ndef q(): hits.append('?')\ncss('#status { display: none; }')",
    )
    await until(lambda: "MY LINE" in seen(app) and "MY hello" in seen(app), 4)
    await settle(pilot)
    assert "main idle" not in seen(app) and not app.query_one("#status").display
    f2 = f.with_name("renamed.py")
    f.rename(f2)
    await asyncio.sleep(1.3)
    assert "MY LINE" in seen(app) and sum(p["name"] == "status" for p in api.panels) == 2
    f2.unlink()
    await until(lambda: "█ hello" in seen(app) and "main idle" in seen(app) and "MY" not in seen(app), 4)
    await pilot.press("tab", "question_mark")
    await until(lambda: type(app.screen).__name__ == "Help")


async def test_two_files_with_the_same_names(ui):
    fake, app, pilot = await ui()
    a = put(fake, "@panel('x', 'bottom')\ndef x(): return Text('FROM A')", "a")
    await until(lambda: "FROM A" in seen(app), 4)
    b = put(fake, "@panel('x', 'bottom')\ndef x(): return Text('FROM B')", "b")
    await until(lambda: "FROM B" in seen(app) and "FROM A" not in seen(app), 4)
    b.unlink()
    await until(lambda: "FROM A" in seen(app), 4)
    a.unlink()
    await until(lambda: "FROM" not in seen(app), 4)


async def test_a_dangling_link_among_the_plugins(ui):
    fake, app, pilot = await ui()
    f = put(fake, "@panel('x', 'bottom')\ndef x(): return Text('FROM Z')", "z")
    (f.parent / ".#a.py").symlink_to("nobody@nowhere:1")
    (f.parent / "b.py").symlink_to("gone.py")
    (f.parent / "c.py").mkdir()
    await until(lambda: "FROM Z" in seen(app), 4)


async def test_one_bad_stylesheet_does_not_take_the_others(ui):
    fake, app, pilot = await ui()
    put(fake, "css('#prompt { height: 7; }')", "a")
    put(fake, "css('#prompt { heigt: }}} 7; ')", "b")
    put(fake, "x = 1\ncss('.tool { color: notacolour; }')", "c")
    await until(lambda: app.query_one("#prompt").size.height == 6 and len(fake.of("event")) == 2, 4)
    one, two = sorted(m["fields"]["text"] for m in fake.of("event"))
    assert (
        "css failed at b.py:5: " in one
        and "css failed at c.py:6: " in two
        and "for the color property" in two
    )


async def test_the_look_changes_with_the_agent(ui):
    ui.fake.add("kid", [{"kind": "user", "text": "k"}])
    ui.fake.blocks["main"] = [{"id": "m", "kind": "user", "text": "m"}]
    d = ui.fake.root / ".lane/s/kid/ui"
    d.mkdir(parents=True)
    (d / "k.py").write_text(
        "from lane.ui.api import render\n@render('user')\ndef u(b): return 'KID ' + b['text']"
    )
    fake, app, pilot = await ui()
    for _ in range(2):
        await app.show_session("kid")
        await settle(pilot)
        assert "KID k" in seen(app)
        await app.show_session("main")
        await settle(pilot)
        assert "█ m" in seen(app)


async def test_widgets_in_panels(ui):
    fake, app, pilot = await ui()
    f = put(
        fake,
        "@panel('new', 'bottom')\ndef n(): return Static('NEW EACH TIME', id='one')\nbox = Input(value='KEPT', id='two')\n@panel('kept', 'bottom')\ndef k(): return box\n@panel('x', 'bottom')\ndef x(): return Text(str(app.state.get('x')))",
    )
    app.tick()
    await until(lambda: "NEW EACH TIME" in seen(app) and "KEPT" in seen(app), 4)
    app.query_one("#two").focus()
    fake.send("ui.set", session="main", name="x", value="changed")
    await until(lambda: "changed" in seen(app), 4)
    app.tick()
    await settle(pilot)
    assert app.focused is app.query_one("#two") and "NEW EACH TIME" in seen(app)
    f.unlink()
    app.tick()
    await until(lambda: "KEPT" not in seen(app) and "NEW" not in seen(app), 4)


async def test_a_failure_with_changing_text_is_told_once(ui):
    fake, app, pilot = await ui()
    put(fake, "import itertools\nn = itertools.count()\n@panel('p')\ndef p(): raise KeyError(next(n))")
    for _ in range(3):
        app.tick()
        await settle(pilot, 1)
    await until(lambda: fake.of("event"), 4)
    assert len(fake.of("event")) == 1


async def test_async_watchers_run(ui):
    fake, app, pilot = await ui()
    put(fake, "@on('notify')\nasync def f(m): app.send('user', text='saw ' + m['text'])")
    await until(lambda: any(w["op"] == "notify" for w in api.watchers), 4)
    fake.send("notify", session="main", text="[/x]", title="[/x]")
    await until(lambda: fake.of("user"), 4)


def example():
    text = DOC.read_text()
    return "\n".join(
        x[4:]
        for x in re.search(r"((?:^(?:    .*)?\n)+)", text[text.index("    from rich") :], re.M)[
            1
        ].splitlines()
    )


async def test_the_example_in_the_documentation(ui):
    fake, app, pilot = await ui()
    opened = []
    app.editor = lambda *a: opened.append(a)
    fake.block(
        kind="tool", tool="bash", args={"script": "ls -la"}, output="THE OUTPUT" + "\nx" * 9, state="done"
    )
    f = fake.root / ".lane/ui/doc.py"
    f.parent.mkdir()
    f.write_text(example())
    await until(lambda: any(k["key"] == "ctrl+t" for k in api.keys) or app.told, 4)
    assert not app.told
    await settle(pilot)
    assert "ls -la" in seen(app) and "THE OUTPUT" not in seen(app)
    fake.send("ui.set", session="main", name="todo", value=["write tests", "sleep"])
    await until(lambda: "write tests" in seen(app))
    await pilot.press("ctrl+t")
    app.submit("/open a.py")
    await until(lambda: fake.of("user") and opened)
    fake.status("main", "working")
    await settle(pilot)
    assert opened == [("a.py",)] and not app.told


async def test_what_the_documentation_names_exists(ui):
    fake, app, pilot = await ui()
    text = DOC.read_text()
    for name in re.findall(
        r"`(?:await )?(\w+)(?:\([^`]*\))?`", text[text.index("`app` has") :].split("\n\n")[0]
    ):
        assert hasattr(app, name), name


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
    for name in ("C#/a.cs", "C#/a.cs:1", "data[1].py", "a#b.py", "a:b.py", "Makefile"):
        f = here / re.sub(r"(?<=\.cs):.*", "", name)
        f.parent.mkdir(exist_ok=True), f.write_text("class A { int alpha; }\n")
        assert "alpha" in display._made(name, here / "x")[1]["code"], name
    (here / "a.py").write_text("".join(f"x{i} = {i}\n" for i in range(1, 1001)))
    assert display._made("a.py:10-12", here / "x")[1][
        "code"
    ] == "x10 = 10\nx11 = 11\nx12 = 12" and display._made("a.py", here / "x")[1]["code"].endswith(
        "x200 = 200"
    )
    (here / "big.txt").write_text("x" * 5_000_000)
    assert 100_000 < len(display._made("big.txt", here / "x")[1]["md"]) < 300_000
    (here / "secret.py").touch(0)
    with pytest.raises(PermissionError):
        display._made("secret.py", here / "x")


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


def test_a_huge_block_is_cut(here, monkeypatch):
    from lane.live import display, state

    sent = []
    monkeypatch.setattr(state, "send", lambda op, **kw: sent.append(kw["block"]))
    display.block("say", id="x", md="x" * 10_000_000)
    assert len(sent[0]["md"]) < 300_000 and "9800000 more" in sent[0]["md"]


def test_mcp_names(monkeypatch):
    from lane.live import mcp, state

    calls = []
    tools = [
        {
            "name": "2fa-check",
            "inputSchema": {
                "properties": {"2nd": {"type": "string"}, "a-b": {}, "a_b": {}, "self": {}, "class": {}},
                "required": ["2nd"],
            },
        },
        {"name": "_hidden"},
        {"name": "a.b"},
        {"name": "a_b"},
    ]

    def call(op, **kw):
        if op == "mcp.tools":
            return {"tools": tools}
        calls.append((kw["tool"], kw["args"]))
        return {"result": {"content": None}}

    monkeypatch.setattr(state, "call", call, raising=False)
    s = mcp.Server("s")
    assert len(dir(s)) == 4, dir(s)
    t = getattr(s, next(n for n in dir(s) if "2fa" in n))
    t(**{"2nd": 1, "a-b": 2, "a_b": 3, "self": 4, "class": 5})
    assert calls == [("2fa-check", {"2nd": 1, "a-b": 2, "a_b": 3, "self": 4, "class": 5})]
    for n in dir(s):
        assert n.isidentifier() and getattr(s, n)
    monkeypatch.setattr(
        state,
        "call",
        lambda op, **kw: (
            {"servers": [{"name": "my-server", "status": "off"}, {"name": "my_server", "status": "ready"}]}
            if op == "mcp.list"
            else {}
            if op == "mcp.add"
            else call(op, **kw)
        ),
    )
    assert mcp.mcp.add("my-server", url="x")._name == "my-server" and mcp.mcp.my_server._name == "my_server"
    assert sorted(repr(mcp.mcp).splitlines()) == ["my_server: ready", "my_server_: off"]


async def test_help_is_read_from_its_beginning_and_names_arguments(ui):
    fake, app, pilot = await ui()
    app.submit("/help")
    await until(lambda: "In the message box" in seen(app) and "/new" not in seen(app))
    await pilot.press("end")
    await until(lambda: "/model [name]" in seen(app) and "/new [name]" in seen(app))


async def test_help_has_the_keys_of_the_message_box(ui):
    fake, app, pilot = await ui((120, 120))
    app.submit("/help")
    await until(lambda: "/model [name]" in seen(app))
    assert all(
        x in seen(app)
        for x in ("in the message box", "send it", "ctrl+j", "complete commands", "the agent you write to")
    )
    keys = [k for r in app.screen.rows for k in r["name"].split(" or ")]
    assert keys.index("z") == keys.index("Z") + 1  # they belong together
    assert {"shift+↓", "shift+↑", "ctrl+d"} <= {*keys}


async def test_wrong_arguments_are_told_to_the_user_only(ui):
    fake, app, pilot = await ui()
    for line in ("/cap five", "/theme none-such", "/thinking a-lot"):
        app.submit(line)
    await settle(pilot, 5)
    assert not fake.of("event") and not fake.of("set") and len(app._notifications) == 3


async def test_a_lone_widget_comes_and_goes(ui):
    fake, app, pilot = await ui()
    put(
        fake,
        "box = Input(value='KEPT')\n@panel('kept', 'bottom')\ndef k(): return box if app.state.get('x') else None\n@render('say')\ndef s(b): return Static('A WIDGET', id='w')",
    )
    fake.block(id="s", kind="say", md="hello")
    await until(lambda: "A WIDGET" in seen(app), 4)
    for i in range(6):
        fake.block(id="s", kind="say", md=f"hello {i}")
        fake.send("ui.set", session="main", name="x", value=i % 2)
        await asyncio.sleep(0.1)
    await until(lambda: "A WIDGET" in seen(app) and "KEPT" in seen(app), 4)
    assert len(app.query("#w")) == 1
    app.fold(app.items()[0])
    await settle(pilot)
    assert "hello 5" in seen(app)


# -- long conversations, many agents, and the way back ----------------------------------------------------------------------


async def test_a_turn_of_a_thousand_calls_stays_quick(ui):
    fake, app, pilot = await ui()
    fake.block(kind="user", text="go")
    t = time.time()
    for i in range(2000):
        fake.block(
            id=f"c{i}", kind="tool", tool="bash", args={"script": f"echo {i}"}, state="done", output="x"
        )
    await until(lambda: "echo 1999" in seen(app), 20)
    assert (
        time.time() - t < 5 and len(app.items()) <= 400
    )  # it was over a minute, and each piece of an answer took longer
    await pilot.press("tab", "g")
    await settle(pilot, 4)
    assert app.here().data["text"] == "go" and len(app.items()) <= 400
    await pilot.press("shift+down")  # no later message: back to the box and to the end
    await until(lambda: app.typing and "echo 1999" in seen(app))


async def test_the_wheel_and_page_up_reach_all_blocks(ui):
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "event", "text": f"event {i}"} for i in range(700)]
    fake, app, pilot = await ui()
    for _ in range(60):
        await pilot.press("pageup")
        assert len(app.items()) <= 400
    await until(lambda: "event 0 " in seen(app))
    for _ in range(60):
        await pilot.press("pagedown")
    await until(lambda: "event 699" in seen(app))
    fake.block(kind="event", text="and the next")
    await until(lambda: "and the next" in seen(app))


async def test_visit_reaches_what_is_not_loaded(ui):
    ui.fake.blocks["main"] = [
        {"id": f"m{i}", "kind": "user" if i % 100 == 0 else "event", "text": f"event {i}."}
        for i in range(1000)
    ]
    fake, app, pilot = await ui()
    for want in ("m950", "m50"):
        await app.visit(app.blocks["main"][want])
        await settle(pilot)
        assert app.here().data["id"] == want and f"event {want[1:]}." in seen(app)
    for key, want in (("shift+down", "m100"), ("shift+down", "m200"), ("shift+up", "m100"), ("G", "m999")):
        await pilot.press(key)
        await settle(pilot)
        assert app.here().data["id"] == want and f"event {want[1:]}." in seen(app)


async def test_a_very_long_answer_leaves_time_for_keys(ui):
    fake, app, pilot = await ui()
    fake.block(
        id="s",
        kind="text",
        md="Some *text* with `code`.\n\n```python\nx = foo(1)\n```\n\n- a\n- b\n\n" * 700,
        state="running",
    )
    await settle(pilot)
    t, cpu = time.time(), time.process_time()
    for i in range(60):
        fake.send("delta", session="main", block="s", text=f"word{i} ")
        await asyncio.sleep(0.02)
    await until(lambda: "word59" in seen(app))
    assert time.time() - t < 15 and time.process_time() - cpu < 0.75 * (time.time() - t)


async def test_three_hundred_agents(ui):
    for i in range(300):
        ui.fake.add(f"p{i}", parent="main", task="t", tags=[], report="", began=time.time(), done_at=None)
    ui.fake.blocks["main"] = [
        {"id": "u", "kind": "user", "text": "go"},
        *({"id": f"a{i}", "kind": "agent", "name": f"p{i}", "task": "t"} for i in range(300)),
    ]
    fake, app, pilot = await ui()
    await until(lambda: "300 agents" in seen(app), 3)  # one card, drawn by the first of them
    t = time.time()
    for i in range(300):
        fake.status(f"p{i}", "working")
    await until(lambda: "300 working" in seen(app))
    assert time.time() - t < 3  # it was 36 s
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
    monkeypatch.setattr(app, "suspend", __import__("contextlib").nullcontext)
    box = app.query_one(Prompt)
    for command, want in (
        ("no-such-editor -x", "text"),
        ("sh -c 'echo bad > \"$1\"; exit 1' -", "text"),
        ("sh -c 'echo more >> \"$1\"' -", "textmore"),
    ):
        app.settings["externalEditor"], box.text = command, "text"
        await pilot.press("ctrl+g")
        assert box.text == want
    app.settings["externalEditor"] = 'sh -c \'printf "a\\033[31mred\\007 b" > "$1"\' -'
    await pilot.press("ctrl+g")
    assert box.text == "ared b"  # no orders to the terminal
    app.settings["externalEditor"] = "sh -c ': > \"$1\"' -"
    await pilot.press("s", "ctrl+g")
    assert box.text == ""
    await pilot.press("ctrl+minus")
    assert box.text == "ared bs"
    assert (
        not fake.of("event") and "cannot start your editor no-such-editor" in [*app._notifications][0].message
    )


async def test_messages_taken_back_do_not_run_into_the_draft(ui):
    fake, app, pilot = await ui()
    fake.unread("message a", "message b")
    await until(lambda: "message b" in seen(app))
    await pilot.press(*"draft", "up")
    await until(lambda: app.query_one(Prompt).text == "message a\nmessage b\ndraft")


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
    ui.fake.add("kid", parent="main")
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


async def test_what_you_took_back_from_another_agent(ui):
    """You wrote to them from here, so here you change it. Who has read it already is not asked again."""
    ui.fake.add("kid", parent="main", status="working"), ui.fake.add("two", parent="main", status="working")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    for text, want in (("@kid remove a.txt", "@kid remove a.txt"), ("@two,@kid b.txt", "@kid b.txt")):
        await pilot.press(*text, "enter")
        await until(lambda: fake.of("user") and fake.of("user")[-1]["text"] == text.split(" ", 1)[1])
        fake.unread(text.split(" ", 1)[1], name="kid")
        await until(lambda: app.unread("kid"))
        await pilot.press("up")
        await until(lambda: fake.of("unqueue") and box.text)
        assert box.text == want and {m["session"] for m in fake.of("unqueue")} == {"kid"}
        fake.unread(name="kid")
        await until(lambda: not app.unread("kid"))
        box.text = ""
    await pilot.press("up")  # nothing waits any more: only an earlier message
    assert box.text == "@two,@kid b.txt" and len(fake.of("unqueue")) == 2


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


async def test_unfolding_all_of_a_lot_of_output(ui):
    fake, app, pilot = await ui()
    for i in range(200):
        fake.block(
            id=f"c{i}",
            kind="tool",
            tool="bash",
            args={"script": f"echo {i}"},
            state="done",
            output="a line of the output of a program\n" * 300,
        )
    fake.block(
        id="wide", kind="tool", tool="bash", args={"script": "cat x.json"}, state="done", output="x" * 50_000
    )
    await until(lambda: "cat x.json" in seen(app))
    t = time.time()
    await pilot.press("ctrl+o")
    await settle(pilot, 1)
    assert time.time() - t < 6  # it was 13 s; the interface is started again if it does not answer for 8 s
    assert not app.items()[-1].folded


async def test_a_long_notice_is_shortened(ui):
    fake, app, pilot = await ui()
    fake.send("notify", session="main", title="T", text="\n".join(f"line {i}" for i in range(300)))
    fake.send("notify", session="main", title="T", text="BEGIN " + "some words " * 1000)
    await until(lambda: len(app._notifications) == 2)
    lines, words = (n.message for n in app._notifications)
    assert "line 0" in lines and len(lines) < 100 and "BEGIN" in words and len(words) < 700


async def test_folding_all_by_command(ui):
    ui.fake.blocks["main"] = [
        {"id": f"m{i}", "kind": "user" if i % 4 == 0 else "event", "text": f"m{i}"} for i in range(40)
    ]
    fake, app, pilot = await ui()
    for how, n in (("all", 10), ("none", 40)):
        app.submit(f"/fold {how}")
        await until(lambda n=n: len(app.items()) == n)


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
    for step in range(steps):
        what = r.choice(["key"] * 5 + ["block", "block", "many", "delta", "switch", "size", "visit"])
        if what == "key":
            await pilot.press(r.choice(keys))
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
            await until(
                lambda: (
                    (app.reading or not app.below)
                    and not app.building.locked()
                    and not any(t.stale() for t in turns())
                    and [b["id"] for t in turns() for b in t.items]
                    == list(app.blocks[app.current])[app.start : app.stop]
                )
            )
            assert not app.told and sum(len(t.items) for t in turns()) <= 520


async def test_a_lost_connection_comes_back_and_the_end_keeps_your_text(ui):
    fake, app, pilot = await ui()
    app.query_one(Prompt).text = "half a thought"
    fake.blocks["main"] = [{"id": "x", "kind": "event", "text": "WHILE AWAY"}]
    fake.w.close()
    await until(lambda: "WHILE AWAY" in seen(app), 5)
    assert app.query_one(Prompt).text == "half a thought"
    fake.block(kind="notice", text="it cannot be saved", unsaved="No space left on device")
    fake.block(kind="event", text="AND LATER")
    await until(lambda: "AND LATER" in seen(app))
    told = []
    app.exit = lambda **kw: told.append(kw["message"])
    fake.send("ending")
    fake.server.close()
    fake.socket.unlink(missing_ok=True)
    fake.w.close()
    await until(lambda: told, 5)
    assert told == [
        "lane has ended\nThe end of the conversation main could not be saved: No space left on device; you were writing:\nhalf a thought"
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
        "lane has ended unexpectedly; `lane -c` goes on with its conversations; you were writing:\nhalf a thought"
    ]


# -- the window of loaded blocks, and moments between two things ---------------------------------------------------------------


def talk(n, first=0):
    return [{"kind": "text", "md": f"answer {i}", "state": "done"} for i in range(first, first + n)]


def calls(n):
    return [
        {"kind": "tool", "tool": "bash", "args": {"script": f"echo {i}"}, "output": "x", "state": "done"}
        for i in range(n)
    ]


async def test_what_comes_is_seen_in_a_short_conversation(ui):
    """Also if a block has the focus and you press a key that scrolls."""
    ui.fake.add("main", talk(2))
    fake, app, pilot = await ui()
    for key in ("pageup", "pagedown", "ctrl+home"):
        app.type()
        await pilot.press("tab", key)
        await settle(pilot)
        fake.block(kind="text", md=f"after {key}", state="done")
        await settle(pilot)
        await until(lambda k=key: f"after {k}" in seen(app))


async def test_page_up_and_down_past_a_long_turn_that_is_folded(ui):
    ui.fake.add(
        "main",
        [
            *talk(200),
            {"kind": "user", "text": "QUESTION"},
            *calls(600),
            {"kind": "text", "md": "THE ANSWER", "state": "done"},
        ],
    )
    fake, app, pilot = await ui()
    await pilot.press("tab", "z")
    await until(lambda: "answer 199" in seen(app) and "QUESTION" in seen(app) and "THE ANSWER" in seen(app))
    await pilot.press("pageup", "pageup")
    await settle(pilot)
    assert "THE ANSWER" not in seen(app)
    for _ in range(4):
        await pilot.press("pagedown")
        await settle(pilot)
    assert "THE ANSWER" in seen(app)
    fake.block(kind="text", md="NEWS", state="done")
    await until(lambda: "NEWS" in seen(app))
    app.goto(app.items()[-3])
    await pilot.press("z")  # not all 600 at once
    await until(
        lambda: app.items()[0].data["kind"] == "text" and len(app.items()) <= 400 and "QUESTION" in seen(app)
    )


async def test_back_at_the_end_you_see_what_comes(ui):
    """Also while a block has the focus."""
    ui.fake.add("main", talk(60))
    fake, app, pilot = await ui()
    await pilot.press("tab", *["pageup"] * 3, *["pagedown"] * 4)
    await settle(pilot)
    fake.block(kind="text", md="NEWS", state="done")
    await until(lambda: app.here() and "NEWS" in seen(app))


async def test_page_down_reaches_the_end_after_many_agents(ui):
    """700 agents of one call are one block on the screen."""
    for i in range(700):
        ui.fake.add(f"a{i}", parent="main", status="done", began=1, done_at=2, report="ok")
    ui.fake.add(
        "main",
        [
            *talk(200),
            *({"kind": "agent", "name": f"a{i}", "task": "t"} for i in range(700)),
            *talk(60),
            *talk(1, 999),
        ],
    )
    fake, app, pilot = await ui()
    for key, want in (("pageup", "answer 190"), ("pagedown", "answer 999")):
        for _ in range(30):
            await pilot.press(key)
            await settle(pilot, 2)
            if want in seen(app):
                break
        assert want in seen(app) and (key == "pageup" or "700 agents" not in seen(app))


@pytest.mark.parametrize("n", [60, 1000])
async def test_keys_are_for_what_you_see(ui, monkeypatch, n):
    """Also if the block that you were in is far away or no longer loaded."""
    ui.fake.add("main", talk(n))
    ui.fake.add("other")
    fake, app, pilot = await ui()
    copied = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text, say="": copied.append(text))
    await pilot.press("tab", "ctrl+home")
    await until(lambda: "answer 0 " in seen(app))
    await pilot.press("ctrl+end")
    await until(lambda: f"answer {n - 1} " in seen(app) and not app.below)
    await settle(pilot)
    assert app.here() and not app.query_one("#dock").open
    await pilot.press("y")
    await until(lambda: copied)
    assert copied[0].splitlines()[0] in seen(app) and app.sees(app.here())
    await pilot.press("enter")
    await settle(pilot)
    assert f"answer {n - 1} " in seen(app)


async def test_back_in_the_conversation_you_are_where_you_were(ui):
    ui.fake.add("main", [{"kind": "text", "md": f"part {i}", "state": "done"} for i in range(60)])
    fake, app, pilot = await ui()
    for keys in (["tab", "k", "k"], ["pageup", "pageup", "k", "j", "j", "j"]):
        await pilot.press(*keys)
        await settle(pilot)
        at, before = app.here(), log(app)
        await pilot.press("tab")
        assert app.typing
        await pilot.press("tab")
        await settle(pilot)
        assert app.here() is at and log(app) == before
    await pilot.press("escape")
    app.submit("go on")
    await settle(pilot)
    await pilot.press("tab")
    await settle(pilot)
    assert app.here() is app.items()[-1]  # what comes then is new


async def test_a_reply_that_is_only_calls_leaves_nothing_between_them(ui):
    fake, app, pilot = await ui()
    for i in range(2):
        text = fake.block(kind="text", md="", state="running")
        await until(lambda text=text: app.widget(text))
        fake.block(id=text, kind="text", md="", state="done")
        fake.block(id=f"t{i}", **call(i))
    await until(lambda: "echo 1" in seen(app))
    await settle(pilot)
    await pilot.press("tab", "up")
    await settle(pilot)
    assert app.here().data["id"] == "t0" and re.search(r"echo 0.*\n.*echo 1", seen(app))


async def test_a_command_leaves_you_where_you_read(ui):
    ui.fake.add("main", talk(60))
    fake, app, pilot = await ui()
    await pilot.press("pageup", "pageup")
    await settle(pilot)
    before = log(app)
    app.submit("/theme textual-dark")
    await settle(pilot)
    assert log(app) == before and app.reading
    app.submit("go on")
    await until(lambda: "answer 59 " in seen(app))


async def test_ctrl_home_goes_to_the_beginning(ui):
    ui.fake.add("main", talk(1000))
    fake, app, pilot = await ui()
    await pilot.press("ctrl+home")
    await until(lambda: "answer 0 " in seen(app))
    await settle(pilot)
    await pilot.press(*"only")
    assert app.query_one(Prompt).text == "only" and "answer 0 " in seen(
        app
    )  # you go on writing, as after page up
    await pilot.press("ctrl+u", "ctrl+end")
    await until(lambda: "answer 999" in seen(app))
    for key in ("ctrl+home", "g"):
        app.type()
        await settle(pilot)
        await pilot.press("tab", key)
        await until(lambda: "answer 0 " in seen(app))
        await settle(pilot)
        assert "answer 0 " in seen(app)


async def test_what_you_send_while_the_connection_is_away_is_sent_later(ui):
    fake, app, pilot = await ui()
    app.query_one(Prompt).text = "IMPORTANT"
    fake.w.transport.abort()
    await pilot.press("enter")
    await until(lambda: [m["text"] for m in fake.of("user")] == ["IMPORTANT"])


async def test_the_list_of_agents_opens_right_after_they_started(ui):
    fake, app, pilot = await ui()
    app.rest = time.monotonic() + 0.5  # much was drawn just now
    fake.add("kid", parent="main", began=1)
    fake.send("session", session=fake.sessions["kid"])
    await until(lambda: "kid" in app.sessions)
    app.submit("/agents")
    await until(lambda: "esc back" in seen(app))


async def test_time_in_the_editor_is_not_time_spent_drawing(ui, monkeypatch):
    fake, app, pilot = await ui()
    monkeypatch.setattr(app, "suspend", __import__("contextlib").nullcontext)
    app.settings["externalEditor"] = "sh -c 'sleep 1'"
    app.stale = True
    app.flush()
    app.edit_prompt()
    await settle(pilot)
    assert app.rest < time.monotonic() + 0.5


async def test_what_you_copy_has_no_orders_to_the_terminal(ui):
    fake, app, pilot = await ui()
    fake.block(
        kind="tool",
        tool="bash",
        args={"script": "tput"},
        output="\x1b7\x1b[1mbold\x1b(B\x1b[m plain\x1b8\n",
        state="done",
        by="user",
    )
    await until(lambda: app.items())
    await pilot.press("tab", "y")
    assert app.clipboard == "tput\nbold plain\n"


async def test_a_quote_that_begins_with_an_empty_line_is_no_code(ui):
    fake, app, pilot = await ui()
    fake.block(kind="user", text="  \nfoo", state="done")
    await until(lambda: app.items())
    await pilot.press("tab", "q", *"why", "enter")
    await until(lambda: [m["text"] for m in fake.of("user")] == ["> foo\n\nwhy"])


async def test_many_keys_at_once_are_no_silence(ui):
    """From a tool that types, or a paste in a terminal that does not say that it is one: the process that watches must not take it for a hung plugin."""
    r, w = os.pipe()
    os.set_blocking(r, False)
    fake, app, pilot = await ui(beat=w)
    for _ in range(200):
        app.post_message(Key("a", "a"))
    await until(lambda: len(app.query_one(Prompt).text) == 200)
    assert os.read(r, 65536).count(b"\n") > 100


async def test_the_next_interface_goes_on_with_what_you_were_writing(ui, tmp_path):
    """After /reload, or a plugin that failed or hung."""
    ui.fake.add("kid", parent="main")
    with open(tmp_path / "kept", "w+b") as f:
        fake, app, pilot = await ui(kept=f)
        app.query_one(Prompt).text = "for main"
        await app.show_session("kid")
        app.query_one(Prompt).text = "for the kid"
        app.keep()
        _, app, pilot = await ui(kept=f)
        assert (app.current, app.query_one(Prompt).text) == ("kid", "for the kid")
        await app.show_session("main")
        assert app.query_one(Prompt).text == "for main"


async def test_a_key_that_was_looked_at_does_not_come_again(ui, tmp_path):
    """The interface that hung with it would hang again."""
    from textual.events import Key

    with open(tmp_path / "kept", "w+b") as f:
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
    with open(tmp_path / "kept", "w+b") as f:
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


async def test_opening_all_keeps_your_place(ui):
    fake, app, pilot = await ui()
    several(fake, *range(60))  # they fill the window also when closed
    await settle(pilot)
    w = app.widget("t15")
    app.goto(w)
    w.scroll_visible(animate=False, top=True)
    await settle(pilot)
    y = w.region.y
    for how in ("last", "all", ""):
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert app.open_kinds["tool"] == how and app.here() is w and w.region.y == y
    app.set_focus(None)  # then it is the block at the top that stays
    for _ in range(3):
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert app.top() == ("t15", 0)


async def test_another_width_keeps_your_place(ui):
    fake, app, pilot = await ui()
    for i in range(30):
        fake.block(id=f"p{i}", kind="text", state="done", md=f"P{i} " + "word " * 150)
    await settle(pilot)
    app.goto(app.widget("p15"))
    app.widget("p15").scroll_visible(animate=False, top=True)
    app.set_focus(None)
    await settle(pilot)
    place = app.top()
    assert place[0] == "p15"
    for width in (60, 50, 100, 140, 40):
        await pilot.resize_terminal(width, 30)
        await until(lambda w=width: app.size.width == w)
        await settle(pilot)
        await until(lambda: app.reading and app.top() == place)
    await app.go_out()
    await settle(pilot)
    await pilot.resize_terminal(100, 30)
    await settle(pilot)
    assert not app.reading and app.log_view.scroll_y == app.log_view.max_scroll_y


@pytest.mark.parametrize("above", [True, False])
async def test_what_you_read_stays_when_a_text_grows(ui, above):
    fake, app, pilot = await ui(size=(100, 30))
    lines = "\n\n".join(f"paragraph {i}" for i in range(60))
    text = "First.\n\n{}\n\n" + lines if above else lines + "\n\n{}\n"
    fake.block(id="c", kind="tool", tool="python", args={"code": "1"}, output="", state="running")
    fake.block(id="t", kind="text", md=text.format("…"), state="running")
    await settle(pilot, 5)
    for _ in range(3):
        await pilot.press("pageup")
        await settle(pilot, 2)
    v = app.log_view.region
    window = lambda: re.findall(r"paragraph \d+", "\n".join(seen(app).split("\n")[v.y : v.bottom]))
    before = window()
    assert app.reading and before
    fake.block(
        id="c", output="\n".join("abcdef"), state="failed"
    )  # a block above it grows at the same moment
    fake.block(
        id="t",
        kind="text",
        md=text.format("```py\n" + "\n".join(f"x{i} = {i}" for i in range(40)) + "\n```"),
        state="done",
        final=True,
    )
    await settle(pilot, 6)
    assert window() == before


async def test_nobody_tries_again_after_the_end(ui):
    fake, app, pilot = await ui()
    fake.block(id="t", kind="text", state="running")
    fake.send("delta", session="main", block="t", note="It is busy. Trying again", again=time.time() + 40)
    left = lambda: [int(n) for n in re.findall(r"busy. Trying again in (\d+) s", seen(app))]
    await until(left)
    first = left()
    await until(lambda: left() < first)  # it counts down
    fake.block(id="t", kind="text", state="done")
    await settle(pilot)
    assert "Trying again" not in seen(app)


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
        assert w.size.height == 1
        await pilot.press("enter")
        await settle(pilot)
        await until(lambda: w.size.height > 10 and "THEEND" in seen(app))
        await pilot.press("enter")
        await settle(pilot)
    fake.block(id="b", kind="text", state="done", reasoning=thought, md="ANSWER")  # one with an answer, too
    await until(lambda: "ANSWER" in seen(app) and "THEEND" not in seen(app))
    w = app.widget("b")
    await pilot.click(w, offset=(3, w.region.height - 1))  # a click on the answer only goes there
    await settle(pilot)
    assert app.here() is w and "THEEND" not in seen(app)
    await pilot.press("enter")
    await settle(pilot)
    assert "ANSWER" in seen(app) and "THEEND" in seen(app)


async def test_a_turn_that_ends_without_an_answer_says_so(ui):
    fake, app, pilot = await ui()
    fake.block(id="a", kind="text", state="done", reasoning="Now I write it.")  # with calls
    fake.block(id="b", kind="text", state="done", reasoning="Now I write it.", final=True)
    await until(lambda: seen(app).count("thought: Now") == 2 and "no answer" in seen(app))
    assert seen(app).count("no answer") == 1


async def test_an_answer_after_its_thought_is_not_folded(ui):
    fake, app, pilot = await ui()
    fake.block(id="a", kind="text", state="running", reasoning="hmm")
    await until(lambda: "thinking  hmm" in seen(app))
    fake.send("delta", session="main", block="a", reset=True)  # it is asked once more, and now does not think
    fake.send("delta", session="main", block="a", text="one\n\ntwo")
    await until(lambda: "one" in seen(app) and "two" in seen(app))


async def test_the_mode_of_one_kind_leaves_the_others_as_you_folded_them(ui):
    ui.fake.add("kid")
    fake, app, pilot = await ui()
    several(fake, 0, 1)
    await settle(pilot)
    app.fold(app.widget("t0"))
    app.fold_kind("thinking")
    await app.show_session("kid")
    await app.show_session("main")
    await settle(pilot)
    assert opened(app) == ["t0"]
    for _ in range(3):  # last, all, none
        app.fold_kind("tool")
    assert opened(app) == []


async def test_a_plugin_changes_the_colours_of_code(ui):
    """Also of what was drawn before."""
    from lane.ui import code

    fake, app, pilot = await ui()
    kept = dict(code.STYLES), dict(code.EXTRA)
    fake.block(id="c", kind="text", state="running", md="```python\nx = 'a'\n```\n\nmore")
    await until(lambda: "x = 'a'" in seen(app))
    colours = lambda word: {
        str(s.style.color.name)
        for line in app.widget("c")._render().lines(80)
        for s in line
        if word in s.text and s.style and s.style.color
    }
    assert colours("'a'") == {"green"} and not colours("x")
    plugin = app.home / "ui/colours.py"
    plugin.parent.mkdir(exist_ok=True)
    try:
        plugin.write_text(
            "from lane.ui.code import EXTRA, STYLES\nSTYLES['string'] = 'red'\nEXTRA['python'] += '(assignment left: (identifier) @number)'\n"
        )
        await until(lambda: colours("'a'") == {"red"} and colours("x") == {"yellow"})
    finally:
        for old, now in zip(kept, (code.STYLES, code.EXTRA), strict=True):
            now.clear()
            now.update(old)
        code._highlight.cache_clear()
        code._parser.cache_clear()


async def test_what_is_not_open_can_be_hidden(ui):
    fake, app, pilot = await ui()
    fake.block(id="u", kind="user", text="question")
    fake.block(id="a", kind="text", state="done", reasoning="first thought")
    several(fake, 0, 1)
    fake.block(id="b", kind="text", state="done", reasoning="second thought", md="ANSWER")
    await settle(pilot)
    shown = lambda: [w.data["id"] for w in app.items()]
    assert shown() == ["u", "a", "t0", "t1", "b"]
    app.hide_kind("thinking")
    await settle(pilot)
    assert shown() == ["u", "t0", "t1", "b"] and "thought" not in seen(app) and "ANSWER" in seen(app)
    await pilot.press("ctrl+t")  # the last one is open
    await settle(pilot)
    assert shown() == ["u", "t0", "t1", "b"] and "second thought" in seen(app)
    app.hide_kind("tool")
    await pilot.press("ctrl+o")
    await settle(pilot)
    assert shown() == ["u", "t1", "b"] and "out 1" in seen(app)
    several(fake, 2)  # a new one takes its place
    await settle(pilot)
    assert shown() == ["u", "b", "t2"]
    await pilot.press("ctrl+o", "ctrl+t")
    await settle(pilot)
    assert shown() == ["u", "a", "t0", "t1", "b", "t2"] and opened(app)
    await pilot.press("ctrl+o", "ctrl+t")
    await settle(pilot)
    assert shown() == ["u", "b"]
    fake.block(id="c", kind="text", state="running")  # what is on its way, too
    fake.send("delta", session="main", block="c", reasoning="third thought")
    await settle(pilot)
    assert "third" not in seen(app)
    fake.send("delta", session="main", block="c", text="MORE")
    await until(lambda: "MORE" in seen(app))
    assert "third" not in seen(app)
    app.hide_kind("tool"), app.hide_kind("thinking")
    await settle(pilot)
    assert shown() == ["u", "a", "t0", "t1", "b", "t2", "c"]


async def test_hiding_keeps_your_place(ui):
    ui.fake.add("other")
    fake, app, pilot = await ui()
    for i in range(20):
        fake.block(id=f"p{i}", kind="text", state="done", md=f"P{i} " + "word " * 60)
        several(fake, i)
    await settle(pilot)
    for at in ("p10", "t10"):
        w = app.widget(at)
        app.goto(w)
        w.scroll_visible(animate=False, top=True)
        await settle(pilot)
        app.hide_kind("tool")
        await settle(pilot)
        assert app.reading and app.top()[0] == {"p10": "p10", "t10": "p11"}[at]
        assert app.here() is app.widget(app.top()[0])
        app.hide_kind("tool")
        await settle(pilot)
    app.goto(w)
    w.scroll_visible(animate=False, top=True)
    await settle(pilot)
    await app.show_session("other")
    app.hide_kind("tool")  # also the one where you were
    await app.show_session("main")
    await settle(pilot)
    assert "P" in "".join(log(app)) and "echo" not in seen(app) and not app.told


async def test_the_setting_of_pi_hides_the_thinking(ui):
    fake, app, pilot = await ui()
    fake.block(id="a", kind="text", state="done", reasoning="a thought", md="ANSWER")
    await until(lambda: "a thought" in seen(app))
    app.take_settings({**app.settings, "hideThinkingBlock": True})
    await until(lambda: "a thought" not in seen(app) and "ANSWER" in seen(app))
    app.hide_kind("thinking")
    app.take_settings({**app.settings, "copyOnSelect": False})  # another setting leaves it as you have chosen
    await until(lambda: "a thought" in seen(app))


@pytest.mark.parametrize("keys", [["ctrl+g"], ["up", "down"], ["up", "enter"]])
async def test_a_message_older_than_the_question_is_no_answer(ui, monkeypatch, keys):
    fake, app, pilot = await ui()
    monkeypatch.setattr(app, "suspend", __import__("contextlib").nullcontext)
    app.settings["externalEditor"] = "true"
    await pilot.press(*"one", "enter", *"also the docs")
    fake.ask("q", "Delete the checkpoints?", ["yes", "no"])
    fake.send(
        "ask", id="q", session="main", question="Delete the checkpoints?", options=["yes", "no"], free=True
    )
    await until(lambda: app.asking)
    await pilot.pause(0.6)
    await pilot.press(*keys, "enter")
    await until(lambda: fake.of("answer") or fake.of("user")[-1]["text"] == "also the docs")
    assert not fake.of("answer")


async def test_what_you_type_right_after_sending_is_an_answer(ui):
    fake, app, pilot = await ui()
    await pilot.press(*"one")
    fake.send(
        "ask", id="q", session="main", question="Delete the checkpoints?", options=["yes", "no"], free=True
    )
    await until(lambda: app.asking)
    await pilot.pause(0.6)
    box = app.query_one(Prompt)
    box.submit(later=False)
    box.insert("y")  # before the box has heard that it was empty
    await pilot.press(*"es", "enter")
    await until(lambda: fake.of("answer"))
    assert [m["text"] for m in fake.of("user")] == ["one"]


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


async def test_your_own_command_is_seen_while_calls_are_hidden(ui):
    fake, app, pilot = await ui()
    fake.block(id="mine", **call(1, by="user"))
    fake.block(id="its", **call(2))
    await until(lambda: "echo 2" in seen(app))
    app.hide_kind("tool")
    await settle(pilot)
    assert "out 1" in seen(app) and "echo 2" not in seen(app)


@pytest.mark.parametrize(
    "block, line",
    [
        (
            {"kind": "table", "columns": ["name", "loss"], "rows": [["run1", 2], ["run2", 4]], "total": 2},
            "table, 2 rows",
        ),
        ({"kind": "curves", "lines": [{"name": "loss", "points": [[0, 3], [1, 2], [2, 1]]}]}, "curves"),
    ],
)
async def test_a_table_without_a_title_folds(ui, block, line):
    fake, app, pilot = await ui()
    fake.block(id="t", **block)
    await until(lambda: "loss" in seen(app))
    await settle(pilot)
    before = log(app)
    await pilot.press("tab", "space")
    await settle(pilot)
    assert [x.strip(" █") for x in log(app) if x.strip()] == [line]
    await pilot.press("space", "escape")
    await settle(pilot)
    assert log(app) == before


async def test_only_the_thought_of_an_answer_folds_while_thinking_is_hidden(ui):
    fake, app, pilot = await ui()
    fake.block(kind="text", state="done", reasoning="THOUGHT", md="FIRST\n\nSECOND")
    await until(lambda: "SECOND" in seen(app))
    app.hide_kind("thinking")
    await pilot.press("tab")
    await settle(pilot)
    for thought in (False, True, False, True):
        assert "SECOND" in seen(app) and ("THOUGHT" in seen(app)) == thought
        await pilot.press("enter")
        await settle(pilot)


@pytest.mark.parametrize("how", ["z", "Z", "/fold all", "hide"])
async def test_a_long_turn_that_works_can_be_folded(ui, how):
    ui.fake.add("main", [{"kind": "user", "text": "QUESTION"}, *calls(300)])
    fake, app, pilot = await ui()
    if how[0] == "/":
        app.submit(how)
    elif how == "hide":
        app.hide_kind("tool")
    else:
        await pilot.press("tab", how)
    await until(lambda: "QUESTION" in seen(app) and "echo 299" not in seen(app))
    if how in "zZ":
        await settle(pilot)
        await pilot.press(how)  # the cursor is on the question
        await until(lambda: len(app.items()) > 5)
        assert not app.query_one(Prompt).text


async def test_folding_all_keeps_your_place_and_counts_for_what_is_not_loaded(ui):
    ui.fake.add("main", turns(100, words=60))
    fake, app, pilot = await ui()
    app.goto(app.widget("main365"))  # a call of turn 91
    await settle(pilot)
    await pilot.press("Z")
    await settle(pilot)
    assert "QUESTION 91" in "\n".join(log(app)) and app.here().data["text"] == "QUESTION 91"
    await pilot.press("ctrl+home")
    await until(lambda: "QUESTION 0" in seen(app))
    assert all(t.folded for t in app.log_view.query(Turn))


@pytest.mark.parametrize("folded", [True, False])
async def test_a_long_turn_stays_folded_or_not_after_a_visit(ui, folded):
    ui.fake.add("kid", [{"kind": "user", "text": "for the kid"}], parent="main")
    ui.fake.add(
        "main",
        [
            {"kind": "user", "text": "QUESTION"},
            *calls(300),
            {"kind": "text", "md": "THE ANSWER", "state": "done"},
        ],
    )
    fake, app, pilot = await ui()
    for _ in range(1 if folded else 2):
        await pilot.press("tab" if app.typing else "k", "z")
        await settle(pilot, 5)
    await app.go_out()
    await settle(pilot)
    await app.show_session("kid")
    fake.block(kind="event", text="something came")
    await settle(pilot)
    await app.show_session("main")
    await settle(pilot, 5)
    assert "THE ANSWER" in seen(app) and ("echo 299" in seen(app)) != folded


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


async def test_a_key_for_the_calls_says_that_all_steps_are_hidden(ui):
    fake, app, pilot = await ui()
    for b in turns(2):
        fake.block(**b)
    await until(lambda: "ANSWER 1" in seen(app))
    await pilot.press("tab", "Z", "ctrl+o")
    await until(lambda: app._notifications)
    assert "hidden" in list(app._notifications)[0].message
    await pilot.press("Z")
    await until(lambda: "echo 1" in seen(app))
    assert opened(app) == ["n1", "n4", "n5", "n8"]  # and no call was opened meanwhile


async def test_keys_say_that_there_is_nothing(ui):
    fake, app, pilot = await ui()
    await pilot.press("alt+q")
    await until(lambda: "nothing is selected" in str([n.message for n in app._notifications]))
    await pilot.press("down")
    await until(lambda: "@ write" in seen(app))
    assert "copy answer" not in seen(app)
    fake.block(kind="text", md="the answer", state="done")
    await until(lambda: "copy answer" in seen(app))
    await pilot.press("ctrl+x")
    assert app.clipboard == "the answer"


async def test_only_kinds_that_are_there_can_be_folded(ui):
    fake, app, pilot = await ui()
    app.submit("/fold calls")
    await until(lambda: app._notifications)
    assert "tool" in list(app._notifications)[0].message and not app.open_kinds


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


async def test_the_cursor_goes_to_the_neighbour_of_what_is_hidden(ui):
    fake, app, pilot = await ui()
    for b in turns(1) + turns(1):
        fake.block(**b)
    await until(lambda: len(app.items()) == 8)
    await settle(pilot)
    await pilot.press("tab", "k")
    app.hide_kind("tool")
    await settle(pilot)
    assert app.here() is app.items()[-1]


async def test_a_click_on_the_first_line_of_an_answer_does_not_fold_it(ui):
    fake, app, pilot = await ui()
    fake.block(id="a", kind="text", md="FIRST\n\nSECOND", state="done")
    await until(lambda: "SECOND" in seen(app))
    await pilot.click(app.widget("a"), offset=(4, 0))
    await settle(pilot)
    assert "SECOND" in seen(app)


@pytest.mark.parametrize("what", ["window", "pane"])
async def test_you_stay_in_the_middle_of_a_long_answer_at_another_width(ui, what):
    fake, app, pilot = await ui((140, 40))
    fake.block(kind="text", state="done", md="\n\n".join(f"P{i} " + "word " * 70 for i in range(60)))
    await settle(pilot)
    await pilot.press("pageup", "pageup", "pageup")
    await settle(pilot)
    parts = lambda: [x.split()[0] for x in log(app) if x.strip().startswith("P")]
    before, width = parts(), app.log_view.size.width
    if what == "pane":
        fake.block(kind="table", pane="results", columns=["a"], rows=[[1]], total=1, title="results")
    else:
        await pilot.resize_terminal(80, 40)
    await until(lambda: app.log_view.size.width < width)
    await settle(pilot, 5)
    await until(lambda: set(before[:2]) & set(parts()))  # a busy machine may need longer


@pytest.mark.parametrize("how", ["ctrl+end", "enter"])
async def test_you_get_to_the_end_while_earlier_blocks_are_loaded(ui, how):
    ui.fake.add(
        "main", [{"kind": "text", "md": f"M{i} words\n\n- a\n- b", "state": "done"} for i in range(1000)]
    )
    fake, app, pilot = await ui()
    if how == "enter":
        await pilot.press(*"hello")
    else:
        await pilot.press("escape")
    app.call(app.go_first)
    await until(app.building.locked)
    await pilot.press(how)
    await until(lambda: "M999" in seen(app) and not app.below)
    await settle(pilot)
    assert "M999" in seen(app) and not app.reading


async def test_a_call_that_ends_above_does_not_move_what_you_read(ui):
    fake, app, pilot = await ui()
    fake.block(id="make", **call(1, state="running", output=""))
    for i in range(60):
        fake.block(kind="text", md=f"M{i} words", state="done")
    await settle(pilot)
    await pilot.press("pageup", "pageup")
    await settle(pilot)
    before = log(app)
    fake.block(id="make", kind="tool", state="failed", output="\n".join(f"error {i}" for i in range(9)))
    await settle(pilot, 5)
    assert app.reading and log(app) == before


@pytest.mark.parametrize("order", [1, -1])
async def test_a_block_that_changes_above_does_not_undo_a_key(ui, order):
    fake, app, pilot = await ui()
    fake.block(id="make", **call(1, state="running", output=""))
    for i in range(60):
        fake.block(kind="text", md=f"M{i} words", state="done")
    await settle(pilot)
    await pilot.press("pageup", "pageup")
    await settle(pilot)
    y = app.log_view.scroll_y

    def change():
        app.dirty["make"] = app.widget("make").data
        app.flush()

    for do in (lambda: scroll(-1), change)[::order]:  # both before the next picture
        do()
    await settle(pilot)
    assert app.log_view.scroll_y < y - 20


async def test_a_dialog_has_the_background_of_the_terminal_and_no_empty_half(ui):
    fake, app, pilot = await ui((80, 24))
    for i in range(20):
        fake.block(kind="text", md=f"line {i} of it", state="done")
    await until(lambda: "line 19 of it" in seen(app))
    await settle(pilot)
    first = lambda: [
        (s.text, *(None if c is None or c.is_default else c for c in (s.style.color, s.style.bgcolor)))
        for s in next(
            x for x in app.screen._compositor.render_strips() if re.match(r" +line \d+ of it", x.text)
        )
    ]
    before = first()
    app.run_command("/theme")
    await until(lambda: isinstance(app.screen, Pick))
    await settle(pilot)
    assert len(before) > 1 and first() == before  # what is behind it stays as it was
    box, rows = app.screen.query_one(".dialog"), app.screen.query_one(Choices)
    colours = [s.style.bgcolor for s in rows.render_line(1) if s.text.strip()]
    assert colours and all(
        c is None or c.is_default for c in colours
    )  # the letters have the terminal's own colour, too
    assert box.content_region.bottom == rows.region.bottom  # nor does it stand out below
    assert "terminal   now" in seen(app)
    await pilot.press("enter")  # at once: it stays as it is
    await until(lambda: len(app.screen_stack) == 1)
    assert app.theme == "terminal"


async def test_choosing_from_a_list(ui):
    fake, app, pilot = await ui()
    for rows in 4, 12:
        for keys, picked in ("row 2", "row 2"), (["tab", "down", "down"], "row 2"), (["ctrl+c"], None):
            got = asyncio.ensure_future(app.pick("Which?", [(f"row {i}", f"row {i}") for i in range(rows)]))
            await until(lambda: isinstance(app.screen, Pick))
            await settle(pilot, 1)
            await typed(app, pilot, *keys)
            if picked:
                await until(lambda keys=keys: len(keys) == 3 or app.screen.query_one(Choices).rows == [2])
                await pilot.press("enter")
            assert await asyncio.wait_for(got, 9) == picked and not app.query_one(Prompt).text, (rows, keys)
            await until(lambda: len(app.screen_stack) == 1)


async def test_ctrl_c_closes_what_is_open(ui):
    fake, app, pilot = await ui()
    for command in ("/help", "/settings", "/history"):
        app.run_command(command)
        await until(lambda: len(app.screen_stack) == 2)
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


@pytest.mark.parametrize("how", ["ctrl+d", "/detach"])
async def test_what_you_have_not_sent_stays_in_the_terminal(ui, how):
    ui.fake.add("tests", parent="main")
    fake, app, pilot = await ui()
    box, told = app.query_one(Prompt), []
    app.exit = lambda *a, message=None, **k: told.append(message)
    app.call(app.leave)
    await until(lambda: told == [None])
    box.text = "half a thought"
    await app.show_session("tests")
    await settle(pilot)
    await pilot.press(how) if how[0] == "c" else app.run_command(how)
    if how[0] == "c":
        await until(lambda: any("ctrl+d again" in n.message for n in app._notifications))
        await pilot.press(how)
    await until(lambda: told[1:] and told[1].endswith("you were writing:\nhalf a thought"))


async def test_data_in_one_line_does_not_fill_the_conversation(ui):
    fake, app, pilot = await ui()
    fake.block(kind="diff", path="a.json", diff="@@ -0,0 +1 @@\n+" + "[1, 2], " * 5000)
    fake.block(kind="user", text="after")
    await until(lambda: "after" in seen(app))
    assert "more characters" in seen(app) and app.log_view.max_scroll_y < 40


async def test_neither_a_help_text_nor_a_link_gives_orders(ui):
    fake, app, pilot = await ui()
    evil = "a\x1b]52;c;ZXZpbA==\x07b\x1b[2Jc\x9b31md"
    fake.send("ui.set", session="main", name="commands:main", value={"zzz": evil})
    await settle(pilot)

    def sent() -> str:
        out = "".join(strip.render(app.console) for strip in app.screen._compositor.render_strips())
        assert "\x1b]52" not in out and "\x1b[2J" not in out and "\x07" not in out and "\x9b" not in out
        return out

    burst(app, *"/zz")
    await until(lambda: "31md" in seen(app))
    sent()
    put(
        fake,
        f"from rich.style import Style\n@panel('x', 'top')\ndef x(): return Text('click', Style(link={f'http://x/{evil}'!r}))",
    )
    app.tick()
    await until(lambda: "click" in seen(app))
    assert "http://x/a]52" in sent()
    app.copy_to_clipboard(evil)
    assert "\x1b" not in app.clipboard and "\x07" not in app.clipboard


@pytest.mark.parametrize("command", ["ctrl+r", "/model"])
async def test_keys_ahead_of_a_dialog_are_for_the_dialog(ui, command):
    fake, app, pilot = await ui()
    fake.answers["models"] = {
        "models": [{"provider": "a", "id": x, "available": True} for x in ("m1", "opus")]
    }
    burst(app, *([command] if "+" in command else [*command, "enter"]), *"opus", "enter")
    await settle(pilot, 6)
    assert not fake.of("user") and not app.base.query_one(Prompt).text
    assert command != "/model" or fake.of("set")[0]["model"] == "a/opus"


@pytest.mark.parametrize("command", ["ctrl+r", "/history"])
async def test_enter_takes_what_you_searched_for_also_if_all_came_at_once(ui, command):
    fake, app, pilot = await ui()
    for i, text in enumerate(("first apple", "then opus", "last pear")):
        fake.block(id=f"u{i}", kind="user", text=text)
    await settle(pilot)
    burst(app, *([command] if "+" in command else [*command, "enter"]), *"opus", "enter")
    await until(lambda: app.base.query_one(Prompt).text == "then opus")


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


async def test_a_command_while_the_connection_is_made_anew(ui):
    fake, app, pilot = await ui()
    fake.w.close()
    await until(lambda: app.client.task.done())
    app.run_command("/trust")
    await until(lambda: fake.of("trust"))
    assert not any("ended" in n.message for n in app._notifications)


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


async def test_a_long_output_is_copied_as_the_name_of_its_file(ui, tmp_path):
    fake, app, pilot = await ui()
    log = tmp_path / "train.log"
    log.write_text("loss 0.1\n" * 200_000)
    agents.copy_output({"path": str(log)})
    await until(lambda: any("too much" in n.message for n in app._notifications))
    assert app.clipboard == str(log)


async def test_a_closed_conversation_is_not_held_on_to(ui):
    ui.fake.add("kid", [{"kind": "text", "md": "k"}], parent="main")
    ui.fake.add("two", [{"kind": "text", "md": "t"}], parent="main")
    fake, app, pilot = await ui()
    await app.show_session("two")
    for name in ("kid", "two"):  # one behind your back, one that you look at
        fake.sessions.pop(name)
        fake.send("gone", name=name)
    await until(lambda: "two" not in app.sessions)
    assert "kid" not in app.blocks and "two" in app.blocks  # you still see it
    await app.show_session("main")
    assert "two" not in app.blocks and "two" not in app.places


async def test_what_you_had_not_sent_when_lane_went_is_there_the_next_time(ui):
    fake, app, pilot = await ui()
    burst(app, *"half a thought")
    await until(lambda: app.base.query_one(Prompt).text == "half a thought")
    app.ended()  # the connection is gone for good
    fake, again, pilot = await ui()
    await until(lambda: again.base.query_one(Prompt).text == "half a thought")
