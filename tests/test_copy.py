"""Selecting with the mouse, copying, pasting and quoting."""

import os
import time
from pathlib import Path

import pytest
from rich.cells import cell_len
from test_review_ui import burst, seen, settle, ui  # noqa: F401
from test_supervisor import until
from test_ui import screen
from textual import events
from textual.widgets._toast import ToastRack

from lane.ui import agents
from lane.ui.app import LaneApp, Prompt
from lane.ui.lines import unwrap

WORDS = "The login code trusts the **user name** it gets and never checks the password again, which is why a stolen cookie is enough to get in for good."
REPLY = (
    f"## Finding\n\n{WORDS}\n\n- first point\n- second point\n\n```python\ndef f(x):\n    return x + 1\n```\n"
)


def at(app, word):
    """Screen position of a word."""
    for w in app.base.query(".text"):
        for y in range(w.content_size.height):
            line = w.render_line(y).text
            if word in line:
                r = w.content_region
                return r.x + line.index(word), r.y + y
    raise AssertionError(word)


async def drag(app, pilot, a, b, plus=0):
    """Press the button on one word, let go behind another."""
    x, y = at(app, a)
    x2, y2 = at(app, b)
    await pilot.mouse_down(offset=(x, y))
    await pilot.hover(offset=(x2 + 1, y2))
    await pilot.hover(offset=(x2 + len(b) + plus, y2))
    await pilot.mouse_up(offset=(x2 + len(b) + plus, y2))
    await pilot.pause()


async def test_select_copy_paste_and_quote(ui):  # noqa: F811
    fake, app, pilot = await ui((100, 40))
    fake.block(kind="text", md=REPLY, state="done", final=True)
    await until(lambda: "second point" in screen(app))
    await settle(pilot)
    box = app.query_one(Prompt)
    low = box.size.height
    await drag(app, pilot, "trusts", "good.")
    want = WORDS.replace("**", "")[len("The login code ") :]
    assert app.clipboard == want  # one line again, as it was written
    assert app.focused is box and not any(w.folded for w in app.base.query(".text"))
    await pilot.press("alt+q")
    assert box.text == f"> {want}\n\n"
    await pilot.press("o", "k")
    assert box.text.endswith("\n\nok")

    async def empty() -> None:  # the prompt shrinks, so the conversation moves
        box.text = ""
        await until(lambda: box.size.height == low)
        await settle(pilot)

    await empty()
    await drag(app, pilot, "def f", "x + 1")
    assert app.clipboard == "def f(x):\n    return x + 1"
    await pilot.press("ctrl+v")
    assert box.text == app.clipboard
    await empty()
    await drag(app, pilot, "first", "second")
    assert [x.strip(" •") for x in app.clipboard.splitlines()] == ["first point", "second"]
    await pilot.click(offset=at(app, "login"))
    await until(lambda: app.focused is not box)
    for text in "from outside", " twice":  # a paste reaches the message from anywhere
        app.post_message(events.Paste(text))
        await until(lambda text=text: box.text.endswith(text))
    assert box.text == "from outside twice"


def test_unwrap():
    for lines, source, room, want in (
        (["a long line that", "goes on"], "a **long** line that goes on", [-1, 9], "a long line that goes on"),
        (["x = 1", "y = 2"], "```\nx = 1\ny = 2\n```", [9, 9], "x = 1\ny = 2"),
        (["https://x.org/a", "bc/d"], "see https://x.org/abc/d", [-1, 9], "https://x.org/abc/d"),
        (["NAME", "AGE"], "NAME        AGE", [5, 9], "NAME        AGE"),
        (["a line that", "goes on"], "do[it](\na line that goes on (so)", [-1, 9], "a line that goes on"),
        (["git add", "git commit"], "Run git add git commit:\n\n```\ngit add\ngit commit\n```", [9, 9], "git add\ngit commit"),
        (["▌ a quote", "▌ goes on"], "> a quote goes on", [-1, 9], "a quote goes on"),
        (["日本語の", "テキスト"], "日本語のテキスト", [-1, 9], "日本語のテキスト"),
    ):  # fmt: skip
        assert unwrap(lines, source, room) == want
    lines = [f"{i} some words" for i in range(5000)]
    began = time.process_time()
    assert unwrap(lines, "\n".join(lines), [-1] * 5000) == "\n".join(lines)
    assert time.process_time() - began < 10  # each line once, not all of them for each


async def drag_all(app, pilot, w):
    """Select a whole block with the mouse; returns what was copied."""
    r = w.content_region
    app.screen.clear_selection()
    await pilot.mouse_down(offset=(r.x, r.y))
    await pilot.hover(offset=(r.right - 2, r.bottom - 1))
    await pilot.hover(offset=(r.right - 1, r.bottom - 1))
    await pilot.mouse_up(offset=(r.right - 1, r.bottom - 1))
    await pilot.pause()
    return app.clipboard


LONG = "so many words that it does not fit on one line of this window and goes on below it"


async def test_a_copy_has_the_lines_of_the_text(ui):  # noqa: F811
    fake, app, pilot = await ui((80, 40))
    url = f"https://example.org/{'very/long/' * 9}url"
    numbers = "\n".join(map(str, range(1, 13)))
    code = f"def f():\n    return 1  # {LONG}\n\n12 and 13"
    fake.block(id="n", kind="tool", tool="bash", args={"script": "seq 12"}, output=numbers, state="done")
    fake.block(id="t", kind="text", md=f"See [the docs](https://x.org/docs) and {url} now", state="done")
    fake.block(id="f", kind="file", path="a.py", line=9, code=code, state="done")
    await until(lambda: len(app.items()) == 3)
    for w in app.items():
        w.folded = False
        w.draw()
    await settle(pilot)
    for id, want in (
        ("n", "✓ $ seq 12\n" + "\n".join(f"  {i}" for i in range(1, 13))),
        ("t", f"See the docs and {url} now"),
        ("f", f"a.py:9\n{code}"),
    ):
        assert await drag_all(app, pilot, app.widget(id)) == want


async def test_a_thought_can_be_copied_and_quoted(ui):  # noqa: F811
    fake, app, pilot = await ui((50, 30))
    fake.block(id="a", kind="text", state="done", reasoning=LONG)
    fake.block(id="b", kind="text", state="done", reasoning=LONG, md="yes")
    await until(lambda: len(app.items()) == 2)
    await pilot.press("ctrl+t", "ctrl+t")
    await settle(pilot)
    assert await drag_all(app, pilot, app.widget("a")) == LONG
    assert await drag_all(app, pilot, app.widget("b")) == f"{LONG}\n\nyes"
    app.screen.clear_selection()
    app.picked, app._clipboard = "", ""
    app.goto(app.widget("a"))
    await pilot.press("y")
    assert app.clipboard == LONG
    await pilot.press("q")
    assert app.query_one(Prompt).text == f"> {LONG}\n\n"


async def test_a_text_that_is_too_long_for_a_clipboard(ui, monkeypatch, tmp_path):  # noqa: F811
    """You have the name of its file: for herdr beyond 100 kB or so, which it would drop, else of a long output."""
    monkeypatch.setenv("HERDR_ENV", "1"), monkeypatch.setenv("SSH_CONNECTION", "x")
    fake, app, pilot = await ui()
    app.home.mkdir(exist_ok=True)
    for text in "ä" * 90_000, "ä" * 100_000:
        app.copy_to_clipboard(text)
        assert text == (app.clipboard if len(text) < 95_000 else Path(app.clipboard).read_text())
    log = tmp_path / "train.log"
    log.write_text("loss 0.1\n" * 200_000)
    agents.copy_output({"path": str(log)})
    assert app.clipboard == str(log)
    await until(lambda: any("2 MB are too much" in n.message for n in app._notifications))


async def test_a_quote_is_not_run_as_python(ui):  # noqa: F811
    """Whatever the first line of it is."""
    fake, app, pilot = await ui()
    fake.block(kind="text", md="import os; os.remove('x')", state="done")
    await until(lambda: app.items())
    await pilot.press("tab", "q", *"why", "enter")
    await pilot.press("tab", "q", "enter")  # nothing written below it
    fake.block(kind="user", text="  \nfoo", state="done")
    await until(lambda: len(app.items()) == 2)
    await pilot.press("tab", "q", "enter")
    await until(lambda: len(fake.of("user")) == 3)
    await pilot.press(*">1+1", "enter")
    await until(lambda: fake.of("python"))
    quote = "> import os; os.remove('x')"
    assert [m["text"] for m in fake.of("user")] == [f"{quote}\n\nwhy", quote, "> foo"]
    assert [m["text"] for m in fake.of("python")] == ["1+1"]


async def test_returns_and_colours_in_output(ui):  # noqa: F811
    fake, app, pilot = await ui()
    output = "\x1b[31mone\x1b[0m\r\ntwo\r\n10%\r99%\r\n\x1b7\x1b[1mbold\x1b(B\x1b[m plain\x1b8\n"
    fake.block(kind="tool", tool="bash", args={"script": "cat dos.txt"}, output=output, state="done")
    await until(lambda: "cat dos.txt" in seen(app))
    await pilot.press("tab", "enter")
    await until(lambda: "99%" in seen(app))
    lines = [x.strip(" █") for x in seen(app).splitlines()]
    assert [x for x in lines if x][1:5] == ["one", "two", "99%", "bold plain"]
    await pilot.press("y")
    assert app.clipboard == "cat dos.txt\none\ntwo\n99%\nbold plain\n"


async def test_what_you_paste(ui):  # noqa: F811
    """Code keeps its indentation; orders to the terminal go."""
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    app.post_message(events.Paste("\n    if x:\r\n        y()\r    z()\n\n"))
    await until(lambda: box.text)
    await pilot.press("enter")
    await until(lambda: fake.of("user"))
    assert fake.of("user")[0]["text"] == "    if x:\n        y()\n    z()"
    await pilot.press(*"ab", "shift+left")
    app.post_message(events.Paste("\x1b[31mred\x1b[0m\x1b[2J\x07\r\n\tx"))
    await until(lambda: "x" in box.text)
    assert box.text == "ared\n\tx"  # it takes the place of what was selected
    app._clipboard = "\x1b]0;title\x07y"
    await pilot.press("ctrl+v")
    assert box.text == "ared\n\txy"


async def test_emoji_and_other_letters_in_the_message_box(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box, family = app.query_one(Prompt), "\U0001f469\u200d\U0001f469\u200d\U0001f467"
    word = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \U0001f469\u200d\U0001f467 a\xa0b"  # letters that are not joined, some that are, and a space that does not break
    burst(app, *word)
    await until(lambda: box.text == word)
    burst(app, "backspace", *"xy", "left", "z", "ctrl+w", *"new")  # nor does a letter overtake another key
    await until(lambda: box.text.endswith("newy"), 3)
    box.put(f"a👍🏽b❤️{family}e\u0301")
    for keys, text in (  # each is one letter
        (["backspace"], f"a👍🏽b❤️{family}e"),
        (["backspace"] * 2, "a👍🏽b❤️"),
        (["left", "left", "backspace"], "ab❤️"),
        (["delete"], "a❤️"),
        (["left", "delete"], "❤️"),
    ):
        await pilot.press(*keys)
        assert box.text == text
    for text in (f"{family} abcdef", "❤️ abcdef", "漢 abcdef"):  # a click lands where it was
        box.put(text)
        await pilot.pause()
        await pilot.click("#prompt", offset=(box.gutter.left + 6, box.gutter.top))
        assert box.text[box.cursor_location[1] :] == "def", text
    box.put(f"0123456789abcdef\n{family * 2} xyz")
    end = box.cursor_location
    box.move_cursor((1, len(family * 2)))
    at = box.cursor_location
    await pilot.press("up", "down")
    assert box.cursor_location == at != end


async def test_a_clipboard_that_cannot_be_read(ui):  # noqa: F811
    """As over ssh: what you copied in lane is there, else you are told that the terminal has to paste."""
    fake, app, pilot = await ui()
    await pilot.press("ctrl+v")
    assert not app.query_one(Prompt).text and "ctrl+shift+v" in list(app._notifications)[-1].message
    app._clipboard = "copied here"
    await pilot.press("ctrl+v")
    assert app.query_one(Prompt).text == "copied here" and len(app._notifications) == 1


async def test_nothing_moves_while_you_select(ui):  # noqa: F811
    fake, app, pilot = await ui()
    for i in range(30):
        fake.block(id=f"m{i}", kind="text", md=f"answer number {i}", state="done")
    await until(lambda: "number 29" in seen(app))
    await settle(pilot)
    r = next(w for w in app.items() if w.data["id"] == "m27").content_region
    await pilot.mouse_down(offset=(r.x, r.y))
    await pilot.hover(offset=(r.x + 3, r.y))
    for i in range(6):
        fake.block(id=f"n{i}", kind="text", md=f"new {i}", state="done")
    await settle(pilot, 4)
    await pilot.hover(offset=(r.x + 15, r.y))
    await pilot.mouse_up(offset=(r.x + 15, r.y))
    await until(lambda: "new 5" in seen(app))
    assert app.clipboard == "answer number 27"


def find(app, word):
    """Screen position of a word, wherever it is."""
    return next((x.index(word), y) for y, x in enumerate(seen(app).splitlines()) if word in x)


async def pull(app, pilot, a, b):
    """Select from one place of the screen to another."""
    await pilot.mouse_down(offset=a)
    await pilot.hover(offset=(b[0] - 1, b[1]))
    await pilot.hover(offset=b)
    await pilot.mouse_up(offset=b)
    await pilot.pause()


async def three(ui, **settings):  # noqa: F811
    ui.fake.settings.update(settings)
    fake, app, pilot = await ui()
    for w in ("alpha", "bravo", "charlie"):
        fake.block(id=w, kind="text", md=f"{w} one two three", state="done")
    await until(lambda: "charlie" in seen(app))
    await settle(pilot)
    return app, pilot, app.query_one(Prompt)


PODS = """\
NAME                          READY   STATUS             RESTARTS      AGE    IP           NODE                 NOMINATED NODE   READINESS GATES
train-qwen3-7b-dpo-worker-0   1/1     Running            0             3d4h   10.0.12.7    gke-a100-pool-7f3c   <none>           <none>
train-qwen3-7b-dpo-worker-1   0/1     CrashLoopBackOff   12 (3m ago)   3d4h   10.0.12.8    gke-a100-pool-7f3d   <none>           <none>"""
CODE = 'def report(rows):\n    return "\\n".join(name.ljust(20) + "   " + str(value) + "   " + str(error) + "   " + str(seconds) for name, value, error, seconds in rows)'


@pytest.mark.parametrize("width", [80, 120])
async def test_wide_gaps_stay_where_the_window_breaks_a_line(ui, width):  # noqa: F811
    fake, app, pilot = await ui((width, 40))
    pods = {"args": {"script": "kubectl get pods"}, "output": PODS, "by": "user"}
    fake.block(id="pods", kind="tool", tool="bash", state="done", **pods)
    fake.block(id="code", kind="text", md=f"```python\n{CODE}\n```", state="done")
    await until(lambda: "report" in seen(app))
    await settle(pilot)
    rows = (await drag_all(app, pilot, app.widget("pods"))).splitlines()[1:]
    assert [x.split() for x in rows] == [x.split() for x in PODS.splitlines()]
    x, y = find(app, "def report")
    await pull(app, pilot, (x, y), (width - 5, app.widget("code").content_region.bottom - 1))
    assert app.clipboard == CODE


async def test_the_pane_and_the_status_line_are_copied_by_themselves(ui):  # noqa: F811
    fake, app, pilot = await ui((140, 40))
    log = "first line\nCUDA out of memory\nlast line"
    fake.block(id="p", kind="file", pane="log", path="train.log", code=log, line=1, state="done")
    fake.block(kind="text", md="charlie one two three", state="done")
    await until(lambda: app.pane.tiles and "charlie" in seen(app))
    for text in "main idle", "CUDA out of memory":
        x, y = find(app, text)
        await pull(app, pilot, (x, y), (x + len(text) - 1, y))
        assert app.clipboard == text
        if not app.pane.large:
            app.pane.enter()
            await until(lambda: "CUDA" in seen(app))
            await settle(pilot)
    app.pane.put_away()
    await settle(pilot)
    await pull(app, pilot, at(app, "charlie"), (60, app.size.height - 1))
    assert app.clipboard == "charlie one two three"


async def test_a_quote_is_of_the_block_when_nothing_is_selected(ui):  # noqa: F811
    app, pilot, box = await three(ui)
    await drag(app, pilot, "alpha", "alpha", -1)
    assert app.clipboard == "alpha"
    await pilot.click(offset=(box.region.x + 5, box.region.y + 1))
    await pilot.press("tab", "q")
    assert box.text == "> charlie one two three\n\n"
    box.text = ""
    await settle(pilot)
    await pilot.click(offset=at(app, "bravo"), button=3)
    assert box.text == "> bravo one two three\n\n"


async def test_what_is_selected_without_copy_on_select(ui):  # noqa: F811
    """ctrl+c, ctrl+x and the right button take it."""
    app, pilot, box = await three(ui, copyOnSelect=False)
    await drag(app, pilot, "alpha", "alpha", -1)
    await pilot.press("ctrl+c")
    assert app.clipboard == "alpha" and not app.screen.get_selected_text() and app.is_running
    assert [n.message for n in app._notifications] == ["copied"]
    await pilot.press("ctrl+c")
    assert "ctrl+c again" in list(app._notifications)[-1].message
    await drag(app, pilot, "bravo", "bravo", -1)
    await pilot.click(offset=at(app, "bravo"), button=3)
    assert box.text == "> bravo\n\n" and app.clipboard == "alpha"
    box.text = ""
    await pilot.press(*"one two", "shift+left", "shift+left", "shift+left", "ctrl+c")
    assert (box.text, app.clipboard) == ("one two", "two")
    app._clipboard = ""
    await pilot.press("ctrl+x")
    assert (box.text, app.clipboard) == ("one ", "two")


async def test_tmux_gets_it_too(monkeypatch, tmp_path):
    """By itself it ignores what a program writes to the clipboard of the terminal."""
    app, tool, out = LaneApp.__new__(LaneApp), tmp_path / "tmux", tmp_path / "out"
    app._driver = None
    tool.write_text(f'#!/bin/sh\n(echo "$@"; cat; echo; echo end) >> {out}\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SSH_CONNECTION", "x"), monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(LaneApp, "is_headless", False)
    app.copy_to_clipboard("outside")
    monkeypatch.setenv("TMUX", "x")
    app.copy_to_clipboard("grün")
    await until(lambda: out.exists() and out.read_text().endswith("end\n"))
    assert out.read_text() == "load-buffer -w -\ngrün\nend\n"


PARTS = "The first paragraph is here.\n\nThe second one is there.\n\n| who | what |\n|---|---|\n| 👩‍👩‍👧 family | ❤️ heart |\n\n日本語の文 wide, 👍🏽 done ⚠️ warn"


async def asked_twice(ui, md):  # noqa: F811
    """Two questions; that of the answer on screen is above the window, so its first line stands at the top."""
    fake, app, pilot = await ui((80, 24))
    for n, q in enumerate(("earlier question", "the question")):
        fake.block(id=f"q{n}", kind="user", text=q)
        fake.block(id=f"a{n}", kind="text", md=md if n else "earlier answer", state="done")
    await until(lambda: len(app.items()) == 4)
    await settle(pilot)
    return app, pilot


async def test_what_you_select_between_empty_lines_emoji_and_wide_letters(ui):  # noqa: F811
    app, pilot = await asked_twice(ui, PARTS)
    x, y = find(app, "The first")
    for a, b, want in (
        ((x, y), (x + 30, y + 1), "The first paragraph is here."),  # it ends on an empty line
        ((x + 30, y + 1), (x + 4, y + 2), "The s"),  # and begins on one
        ((x + 30, y + 1), (x + 4, y), "first paragraph is here."),  # upwards
    ):
        await pull(app, pilot, a, b)
        assert app.clipboard == want
    for word in "family", "heart", "warn", "done", "wide":
        y = find(app, word)[1]
        line = seen(app).splitlines()[y]
        x = cell_len(line[: line.index(word)])
        await pull(app, pilot, (x, y), (x + len(word) - 1, y))
        assert app.clipboard == word
    x, y = find(app, "日本語")
    for a, b, want in (0, 3, "日本"), (0, 4, "日本語"), (1, 5, "日本語"), (17, 18, "👍🏽"):  # both halves
        await pull(app, pilot, (x + a, y), (x + b, y))
        assert app.clipboard == want


async def test_what_stands_over_the_conversation(ui):  # noqa: F811
    """Your message at the top is a part of what you select, a notice is none."""
    line = "many words in one line that ends under the notice, at the right"
    app, pilot = await asked_twice(ui, "\n\n".join(f"{i} {line}" for i in range(20)))
    assert find(app, "the question")[1] == 0
    x, y = find(app, "15 many")
    want = "\n".join(["the question", *"\n\n".join(f"{i} {line}" for i in range(16)).split("\n")])
    for a, b in ((3, 0), (x + len(line) + 3, y)), ((x + len(line) + 3, y), (3, 0)):
        app._clipboard = ""
        await pull(app, pilot, a, b)
        assert app.clipboard == want
    await app.screen.mount(ToastRack(id="textual-toastrack"))  # tests have none
    app.notify("\n".join(["it says something"] * 3))
    await until(lambda: "it says something" in seen(app))
    rows = enumerate(seen(app).splitlines())
    x, y = next((x.index("many"), y) for y, x in rows if "many" in x and "it says" in x)
    await pull(app, pilot, (x, y), (x + 58, y))
    assert app.clipboard == line[:59] and "it says something" in seen(app)
