"""Selecting with the mouse, copying, pasting and quoting."""

import os
import time
from pathlib import Path

import pytest
from rich.cells import cell_len
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import start, until  # noqa: F401
from test_ui import Run, say, screen
from textual import events
from textual.keys import _character_to_key
from textual.widgets._toast import ToastRack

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


async def test_select_copy_paste_and_quote(start):  # noqa: F811
    sup = await start({"main": [REPLY]})
    sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: "second point" in screen(app) and app.session["status"] == "idle")
        await pilot.pause()
        await drag(app, pilot, "trusts", "good.")
        want = WORDS.replace("**", "")[len("The login code ") :]
        assert app.clipboard == want  # one line again, as it was written
        assert app.focused is box and not any(w.folded for w in app.base.query(".text"))
        await pilot.press("alt+q")
        assert box.text == f"> {want}\n\n"
        await pilot.press("o", "k")
        assert box.text.endswith("\n\nok")
        box.text = ""
        await pilot.pause(0.2)  # the prompt shrinks, so the conversation moves
        await drag(app, pilot, "def f", "x + 1")
        assert app.clipboard == "def f(x):\n    return x + 1"
        await pilot.press("ctrl+v")
        assert box.text == app.clipboard
        box.text = ""
        await pilot.pause(0.2)  # the prompt shrinks, so the conversation moves
        await drag(app, pilot, "first", "second")
        assert [x.strip(" •") for x in app.clipboard.splitlines()] == ["first point", "second"]


async def test_paste_reaches_the_message_from_anywhere(start):  # noqa: F811
    sup = await start({"main": [REPLY]})
    sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: "second point" in screen(app) and app.session["status"] == "idle")
        x, y = at(app, "login")
        await pilot.click(offset=(x, y))
        await until(lambda: app.focused is not box)
        app.post_message(events.Paste("from outside"))
        await until(lambda: box.text == "from outside")
        await pilot.pause()
        app.post_message(events.Paste(" twice"))
        await until(lambda: box.text == "from outside twice")
        box.text = ""
        await pilot.click(offset=(x, y), button=3)
        await until(lambda: box.text.startswith("> ## Finding\n>\n> The login"))


def test_unwrap():
    assert (
        unwrap(["a long line that", "goes on"], "a **long** line that goes on", [-1, 9])
        == "a long line that goes on"
    )
    assert unwrap(["x = 1", "y = 2"], "```\nx = 1\ny = 2\n```", [9, 9]) == "x = 1\ny = 2"
    assert (
        unwrap(["https://example.org/a", "bc/d"], "see https://example.org/abc/d", [-1, 9])
        == "https://example.org/abc/d"
    )
    assert unwrap(["NAME", "AGE"], "NAME        AGE", [5, 9]) == "NAME        AGE"
    assert (
        unwrap(["a line that", "goes on"], "do[it](\na line that goes on (so)", [-1, 9])
        == "a line that goes on"
    )  # no link
    lines = [f"{i} some words" for i in range(5000)]
    began = time.process_time()
    assert (
        unwrap(lines, "\n".join(lines), [-1] * 5000) == "\n".join(lines) and time.process_time() - began < 3
    )  # each line once, not all of them for each


def test_code_inside_code_has_its_own_colours():
    from lane.ui.code import STYLES, highlight

    def style(code, lang, word):
        t = highlight(code, lang)
        at = code.index(word)
        return [str(x.style) for x in t.spans if x.start <= at < x.end][-1]

    assert style("cat > a.py <<'E'\nimport os\nE\n", "bash", "import") == STYLES["keyword"]
    assert style("rg x | py 'len(lines)'", "bash", "len") == STYLES["function.builtin"]
    assert style('x = bash("rg -l äö | sort -u")', "python", "sort") == STYLES["function"]
    assert style("!ls -la\nx = 1", "python", "ls") == STYLES["function"]
    assert highlight("def f(:\n  'ä", "python").plain == "def f(:\n  'ä"
    assert style("%run café\nx = 'é'\nprint(1)", "python", "print") == STYLES["function.builtin"]
    assert highlight("a\tb", "nosuchlanguage").plain.startswith("a")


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


@pytest.mark.parametrize(
    "block, want",
    [
        (
            {
                "kind": "tool",
                "tool": "bash",
                "args": {"script": "seq 12"},
                "output": "\n".join(map(str, range(1, 13))),
            },
            "✓ $ seq 12\n" + "\n".join(f"  {i}" for i in range(1, 13)),
        ),
        (
            {"kind": "text", "md": "Run git add git commit:\n\n```\ngit add\ngit commit\n```"},
            "Run git add git commit:\n\n git add\n git commit",
        ),
        ({"kind": "text", "md": f"> a quote with {LONG}"}, f"a quote with {LONG}"),
        (
            {
                "kind": "text",
                "md": f"See [the docs](https://example.org/docs) and https://example.org/{'very/long/' * 9}url now",
            },
            f"See the docs and https://example.org/{'very/long/' * 9}url now",
        ),
        ({"kind": "text", "md": "日本語のテキストはとても長い。" * 8}, "日本語のテキストはとても長い。" * 8),
        (
            {
                "kind": "file",
                "path": "a.py",
                "line": 9,
                "code": f"def f():\n    return 1  # {LONG}\n\n12 and 13",
            },
            f"a.py:9\ndef f():\n    return 1  # {LONG}\n\n12 and 13",
        ),
    ],
    ids=["numbers", "commands", "quote", "link", "wide", "file"],
)
async def test_a_copy_has_the_lines_of_the_text(ui, block, want):  # noqa: F811
    fake, app, pilot = await ui((80, 40))
    fake.block(**block, state="done")
    await until(lambda: app.items())
    w = app.items()[0]
    w.folded = False
    w.draw()
    await settle(pilot)
    assert await drag_all(app, pilot, w) == want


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


async def test_a_text_that_herdr_would_drop_goes_to_a_file(ui, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HERDR_ENV", "1"), monkeypatch.setenv("SSH_CONNECTION", "x")
    fake, app, pilot = await ui()
    app.home.mkdir(exist_ok=True)
    for text in "ä" * 90_000, "ä" * 100_000:
        app.copy_to_clipboard(text)
        assert text == (app.clipboard if len(text) < 95_000 else Path(app.clipboard).read_text())


async def test_copying_nothing_leaves_the_clipboard(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(kind="text", state="running")
    await until(lambda: app.items())
    app._clipboard = "before"
    await pilot.press("tab", "k", "y")
    assert app.clipboard == "before" and not list(app._notifications)


async def test_a_quote_is_not_run_as_python(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(kind="text", md="import os; os.remove('x')", state="done")
    await until(lambda: app.items())
    await pilot.press("tab", "q", *"why", "enter")
    await until(lambda: fake.of("user"))
    await pilot.press("tab", "q", "enter")  # nothing written below it
    await until(lambda: len(fake.of("user")) == 2)
    await pilot.press(*">1+1", "enter")
    await until(lambda: fake.of("python"))
    assert fake.of("user")[0]["text"] == "> import os; os.remove('x')\n\nwhy" and [
        m["text"] for m in fake.of("python")
    ] == ["1+1"]


async def test_returns_and_colours_in_output(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(
        kind="tool",
        tool="bash",
        args={"script": "cat dos.txt"},
        output="\x1b[31mone\x1b[0m\r\ntwo\r\n10%\r99%\r\n",
        state="done",
    )
    await until(lambda: app.items())
    await pilot.press("tab", "enter")
    await settle(pilot)
    assert [x.strip(" █") for x in seen(app).splitlines() if x.strip()[2:]][1:4] == ["one", "two", "99%"]
    await pilot.press("y")
    assert app.clipboard == "cat dos.txt\none\ntwo\n99%\n"


async def test_pasted_code_keeps_its_indentation(ui):  # noqa: F811
    fake, app, pilot = await ui()
    app.post_message(events.Paste("\n    if x:\r\n        y()\r    z()\n\n"))
    await until(lambda: app.query_one(Prompt).text)
    await pilot.press("enter")
    await until(lambda: fake.of("user"))
    assert fake.of("user")[0]["text"] == "    if x:\n        y()\n    z()"


async def test_orders_to_the_terminal_are_not_pasted(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    await pilot.press(*"ab", "shift+left")
    app.post_message(events.Paste("\x1b[31mred\x1b[0m\x1b[2J\x07\r\n\tx"))
    await until(lambda: "x" in box.text)
    assert box.text == "ared\n\tx"  # it takes the place of what was selected
    app._clipboard = "\x1b]0;title\x07y"
    await pilot.press("ctrl+v")
    assert box.text == "ared\n\txy"


async def test_no_letter_that_you_type_is_lost(ui):  # noqa: F811
    fake, app, pilot = await ui()
    word = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \U0001f469\u200d\U0001f467 a\xa0b"  # letters that are not joined, some that are, and a space that does not break
    for x in word:
        app.post_message(events.Key(_character_to_key(x), x))
    await until(lambda: app.query_one(Prompt).text == word)


async def test_an_emoji_is_one_letter_for_the_keys(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.put("a👍🏽b❤️👩‍👩‍👧e\u0301")
    for keys, text in (
        (["backspace"], "a👍🏽b❤️👩‍👩‍👧e"),
        (["backspace"] * 2, "a👍🏽b❤️"),
        (["left", "left", "backspace"], "ab❤️"),
        (["delete"], "a❤️"),
        (["delete"], "a"),
        (["left", "delete"], ""),
    ):
        await pilot.press(*keys)
        assert box.text == text


async def test_a_click_beside_an_emoji_lands_where_it_was(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box, family = app.query_one(Prompt), "\U0001f469\u200d\U0001f469\u200d\U0001f467"
    for text in (f"{family} abcdef", "❤️ abcdef", "漢 abcdef"):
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


@pytest.mark.parametrize("width", [68, 80, 88, 100, 120])
async def test_wide_gaps_stay_where_the_window_breaks_a_line(ui, width):  # noqa: F811
    fake, app, pilot = await ui((width, 40))
    fake.block(
        id="pods",
        kind="tool",
        tool="bash",
        args={"script": "kubectl get pods"},
        output=PODS,
        state="done",
        by="user",
    )
    fake.block(id="code", kind="text", md=f"```python\n{CODE}\n```", state="done")
    await until(lambda: "report" in seen(app))
    await settle(pilot)
    assert [x.split() for x in (await drag_all(app, pilot, app.widget("pods"))).splitlines()[1:]] == [
        x.split() for x in PODS.splitlines()
    ]
    x, y = find(app, "def report")
    await pull(app, pilot, (x, y), (width - 5, app.widget("code").content_region.bottom - 1))
    assert app.clipboard == CODE


async def test_the_pane_can_be_copied(ui):  # noqa: F811
    fake, app, pilot = await ui((140, 40))
    fake.block(
        id="p",
        kind="file",
        pane="log",
        path="train.log",
        code="first line\nCUDA out of memory\nlast line",
        line=1,
        state="done",
    )
    await until(lambda: "CUDA" in seen(app))
    await settle(pilot)
    x, y = find(app, "CUDA")
    await pull(app, pilot, (x, y), (x + 17, y))
    assert app.clipboard == "CUDA out of memory"


@pytest.mark.parametrize("how", ["q", "right click"])
async def test_a_quote_is_of_the_block_when_nothing_is_selected(ui, how):  # noqa: F811
    app, pilot, box = await three(ui)
    await drag(app, pilot, "alpha", "alpha", -1)
    assert app.clipboard == "alpha"
    await pilot.click(offset=(box.region.x + 5, box.region.y + 1))
    if how == "q":
        await pilot.press("tab", "q")
    else:
        await pilot.click(offset=at(app, "charlie"), button=3)
    assert box.text == "> charlie one two three\n\n"


async def test_a_right_click_quotes_the_selection_also_without_copy_on_select(ui):  # noqa: F811
    app, pilot, box = await three(ui, copyOnSelect=False)
    await drag(app, pilot, "alpha", "alpha", -1)
    await pilot.click(offset=at(app, "alpha"), button=3)
    assert box.text == "> alpha\n\n" and not app.clipboard


async def test_a_selection_is_quoted_as_it_was_copied(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(kind="text", reasoning="I think about it a lot. " * 6, md=WORDS, state="done")
    await until(lambda: "stolen" in seen(app))
    await settle(pilot)
    await drag(app, pilot, "stolen", "cookie", -1)
    await pilot.resize_terminal(70, 30)
    await settle(pilot)
    await pilot.press("alt+q")
    assert app.query_one(Prompt).text == "> stolen cookie\n\n"


async def test_the_status_line_is_copied_only_by_itself(ui):  # noqa: F811
    app, pilot, box = await three(ui)
    await pull(app, pilot, at(app, "charlie"), (60, app.size.height - 1))
    assert app.clipboard == "charlie one two three"
    x, y = find(app, "main idle")
    await pull(app, pilot, (x, y), (x + 8, y))
    assert app.clipboard == "main idle"


async def test_ctrl_c_and_ctrl_x_take_what_is_selected(ui):  # noqa: F811
    app, pilot, box = await three(ui, copyOnSelect=False)
    await drag(app, pilot, "alpha", "alpha", -1)
    await pilot.press("ctrl+c")
    assert (
        app.clipboard == "alpha"
        and not app.screen.get_selected_text()
        and [n.message for n in app._notifications] == ["copied"]
    )
    await pilot.press("ctrl+c")
    assert "ctrl+c again" in list(app._notifications)[-1].message
    await pilot.press(*"one two", "shift+left", "shift+left", "shift+left", "ctrl+c")
    assert (box.text, app.clipboard) == ("one two", "two")
    app._clipboard = ""
    await pilot.press("ctrl+x")
    assert (box.text, app.clipboard) == ("one ", "two")


async def test_tmux_gets_it_too(monkeypatch, tmp_path):
    """By itself it ignores what a program writes to the clipboard of the terminal."""
    app, tool, out = LaneApp.__new__(LaneApp), tmp_path / "tmux", tmp_path / "out"
    app._driver = None
    tool.write_text(f'#!/bin/sh\necho "$@" > {out}.part; cat >> {out}.part; mv {out}.part {out}\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SSH_CONNECTION", "x")
    monkeypatch.setattr(LaneApp, "is_headless", False)
    for inside in False, True:
        monkeypatch.setenv("TMUX", "x") if inside else monkeypatch.delenv("TMUX", raising=False)
        app.copy_to_clipboard("grün")
        end = time.time() + (3 if inside else 0.3)
        while not out.exists() and time.time() < end:
            time.sleep(0.02)
        assert out.exists() == inside
    assert out.read_text() == "load-buffer -w -\ngrün"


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


async def test_a_selection_ends_on_an_empty_line(ui):  # noqa: F811
    app, pilot = await asked_twice(ui, PARTS)
    x, y = find(app, "The first")
    await pull(app, pilot, (x, y), (x + 30, y + 1))
    assert app.clipboard == "The first paragraph is here."
    await pull(app, pilot, (x + 30, y + 1), (x + 4, y + 2))  # and begins on one
    assert app.clipboard == "The s"
    await pull(app, pilot, (x + 30, y + 1), (x + 4, y))  # upwards
    assert app.clipboard == "first paragraph is here."


@pytest.mark.parametrize("word", ["family", "heart", "warn", "done", "wide"])
async def test_a_word_after_emoji_and_wide_letters(ui, word):  # noqa: F811
    app, pilot = await asked_twice(ui, PARTS)
    line = next(x for x in seen(app).splitlines() if word in x)
    x, y = cell_len(line[: line.index(word)]), find(app, word)[1]
    await pull(app, pilot, (x, y), (x + len(word) - 1, y))
    assert app.clipboard == word


@pytest.mark.parametrize(
    "a, b, want", [(0, 3, "日本"), (0, 4, "日本語"), (1, 5, "日本語"), (17, 17, ""), (17, 18, "👍🏽")]
)
async def test_both_halves_of_a_wide_letter(ui, a, b, want):  # noqa: F811
    app, pilot = await asked_twice(ui, PARTS)
    x, y = find(app, "日本語")
    await pull(app, pilot, (x + a, y), (x + b, y))
    assert app.clipboard == want


async def test_a_selection_from_your_message_at_the_top(ui):  # noqa: F811
    app, pilot = await asked_twice(ui, "\n\n".join(f"paragraph {i}" for i in range(20)))
    x, y = find(app, "paragraph 15")
    assert find(app, "the question")[1] == 0
    want = "\n".join(["the question", *"\n\n".join(f"paragraph {i}" for i in range(16)).split("\n")])
    await pull(app, pilot, (3, 0), (x + 12, y))
    assert app.clipboard == want
    app._clipboard = ""
    await pull(app, pilot, (x + 12, y), (3, 0))
    assert app.clipboard == want
    await pull(app, pilot, (3, 0), (5, 0))
    assert app.clipboard in ("the", "he ")


async def test_a_notice_is_no_part_of_what_you_select_below_it(ui):  # noqa: F811
    line = "many words in one line that ends under the notice, which is at the right"
    app, pilot = await asked_twice(ui, "\n\n".join([line] * 12))
    await app.screen.mount(ToastRack(id="textual-toastrack"))  # tests have none
    app.notify("\n".join(["it says something"] * 3))
    await until(lambda: "it says something" in seen(app))
    x, y = next(
        (x.index("many"), y) for y, x in enumerate(seen(app).splitlines()) if "many" in x and "it says" in x
    )
    await pull(app, pilot, (x, y), (x + 58, y))
    assert app.clipboard == line[:59] and "it says something" in seen(app)
