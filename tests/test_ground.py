"""What lane makes of the colours of the terminal: dark ones stay as they are, on light ones grey text can be read."""

import asyncio
import os
import pty
import random
import re
import termios
import threading
import time

from rich.console import Console
from rich.segment import Segment
from test_review_ui import seen, ui  # noqa: F401
from test_supervisor import until
from textual._compositor import ChopsUpdate
from textual.color import Color
from textual.strip import Strip

from lane.ui import api, ground

DARK, LIGHT = (Color(235, 219, 178), Color(40, 40, 40)), (Color(60, 56, 54), Color(251, 241, 199))


def terminal(answer, typed=b"", wait=1, palette=False):
    """What ask() makes of a terminal that says this when it is asked, while somebody types."""
    ours, its = pty.openpty()
    was = termios.tcgetattr(its)
    termios.tcsetattr(
        its, termios.TCSANOW, [was[0] & ~termios.ICRNL, *was[1:]]
    )  # as lane has it from its start on

    def talk():
        asked = b""
        while b"\x1b[c" not in asked:
            asked += os.read(ours, 100)
        os.write(ours, answer)

    os.write(ours, typed)
    threading.Thread(target=talk, daemon=True).start()
    try:
        return ground.ask(its, its, wait)[: 4 if palette else 3]
    finally:
        os.close(its), os.close(ours)


def test_the_terminal_is_asked():
    """And what is typed meanwhile is kept."""
    both = b"\x1b]10;rgb:3c3c/3838/3636\x1b\\\x1b]11;rgb:fbfb/f1f1/c7c7\x07"
    assert terminal(both + b"\x1b[?62;c") == (*LIGHT, b"")
    assert terminal(b"\x1b]11;rgb:28/28/28\x1b\\\x1b[?1;2c") == (None, DARK[1], b"")
    assert terminal(b"\x1b[?6c") == (None, None, b"")  # it knows no colours
    assert terminal(b"", wait=0.2) == (None, None, b"")  # it does not answer
    text = "grüße\r\x1b[A".encode()
    assert terminal(b"x\x1b]11;rgb:fb/f1/c7\x1b\\y\x1b[?62;cz", text) == (None, LIGHT[1], text + b"xyz")


def test_the_colours_of_curves_are_those_of_the_terminal():
    """If it says them and they can be seen on its background."""
    said = (
        b"".join(b"\x1b]4;%d;rgb:%02x/80/80\x1b\\" % (n, 100 + n) for n in range(1, 7))
        + b"\x1b]11;rgb:00/00/00\x1b\\\x1b[?6c"
    )
    _, back, typed, palette = terminal(said, palette=True)
    assert typed == b"" and ground.Ground(None, back, palette).curves[:2] == ["#6A8080", "#678080"]
    assert (
        ground.Ground(None, Color(100, 128, 128), palette).curves is None
        and ground.Ground(None, back).curves is None
    )


def test_what_the_terminal_answers_is_no_key():
    """However it is cut into pieces; what is typed before and after it is."""
    for answer in (
        "\x1b]5522;type=write:status=DONE\x1b\\",
        "\x1b_Gi=251658256;OK\x1b\\",
        "\x1b]11;rgb:fbfb/f1f1/c7c7\x07",
        "\x1b[?997;2n",
    ):
        said = f"ab{answer}cd"
        for at in {*range(1, len(said))} - {3}:  # cut there it is an Escape so far, which nobody holds up
            told = []
            parser = ground.Parser(told.append)
            keys = [e.key for part in (said[:at], said[at:]) for e in parser.feed(part)]
            assert keys == ["a", "b", "c", "d"], (answer, at)
            assert [m[0] for m in told] == [answer]


def test_the_beginning_of_an_answer_that_never_ends_was_typed():
    parser = ground.Parser()
    assert not [*parser.feed("\x1b]5"), *parser.tick()]  # it may be an answer
    parser.since -= 1
    keys = [e.key for e in parser.tick()]
    time.sleep(0.2)  # Textual itself waits, too
    assert "5" in [*keys, *(e.key for e in parser.tick())]  # it was typed


async def drawn(ui, text, back):  # noqa: F811
    """The styles of the screen by their words."""
    ui.fake.sessions["main"].update(thinking="high", levels=["low", "high"])
    fake, app, pilot = await ui(terminal=ground.Ground(text, back))
    fake.block(kind="user", text="my question")
    fake.block(
        kind="text",
        md="the answer",
        reasoning="a thought",
        state="done",
        final=True,
        took={"steps": 3, "seconds": 4, "cost": 0},
    )
    await until(lambda: "3 steps" in seen(app))
    return [s for line in app.screen._compositor.render_strips() for s in line if s.text.strip() and s.style]


async def test_grey_text_can_be_read(ui):  # noqa: F811
    """Also when the terminal gets other colours while lane runs."""
    await drawn(ui, *LIGHT)
    app = api._App.now
    styles = lambda: [
        s for line in app.screen._compositor.render_strips() for s in line if s.text.strip() and s.style
    ]

    def clear(word: str, back: Color) -> bool:
        colour = next((s.style.color for s in styles() if word in s.text), None)
        return bool(colour) and ground.contrast(Color.from_rich_color(colour), back) >= 4.5

    for colours in LIGHT, DARK, LIGHT:
        app.post_message(ground.Colours(*colours))
        for word in "thought: a thought", "3 steps", "high":
            await until(lambda c=colours, w=word: clear(w, c[1]))
        assert not [s.text for s in styles() if s.style.dim]
        mine = next(s.style for s in styles() if "my question" in s.text)
        assert ground.contrast(Color.from_rich_color(mine.bgcolor), colours[0]) >= 4.5


async def test_a_terminal_that_does_not_say_its_colours_draws_it_itself(ui):  # noqa: F811
    parts = await drawn(ui, None, None)
    assert all(
        next(p.style.dim for p in parts if word in p.text) for word in ("thought: a thought", "3 steps")
    )


async def test_a_theme_other_than_terminal_has_its_own_colours(ui):  # noqa: F811
    """Text and background of all that is drawn: none of its colours stands on one of the terminal's."""
    await drawn(ui, *DARK)
    app = api._App.now
    parts = lambda: [s for line in app.screen._compositor.render_strips() for s in line if s.text.strip()]
    own = lambda s: s and s.color and s.color.triplet and s.bgcolor and s.bgcolor.triplet
    foreign = lambda: [s.text for s in parts() if not own(s.style)]
    for theme, colours in ("textual-light", DARK), ("gruvbox", LIGHT), ("ansi-light", DARK):
        app.theme = "terminal"
        await until(foreign)  # it leaves them to the terminal
        app.theme = theme
        await until(lambda: not foreign())
        app.post_message(ground.Colours(*colours))  # the terminal has others now
        await asyncio.sleep(0.2)
        assert app.theme == theme and not foreign(), theme
        mine = next(s.style for s in parts() if "my question" in s.text)
        text, back = (Color.from_rich_color(c) for c in (mine.color, mine.bgcolor))
        assert ground.contrast(text, back) >= 4.5, theme


def test_only_what_changed_is_drawn_and_the_screen_is_the_same():
    """Pieces that overlap, as with a dialog above two columns, in any order."""
    dice, console, there = random.Random(1), Console(color_system=None), {}
    screens, sent = [[["."] * 40 for _ in range(4)] for _ in range(2)], [0, 0]
    for _ in range(400):
        chops, ends = [], []
        for y in range(4):
            cuts = [0, *sorted(dice.sample(range(1, 40), dice.randint(0, 3))), 40]
            pieces = [dice.choice("ab ") * (b - a) for a, b in zip(cuts, cuts[1:])]
            chops.append(
                {a: Strip([Segment(x)]) if dice.random() < 0.9 else None for a, x in zip(cuts, pieces)}
            )
            ends.append(cuts[1:])
        spans = [
            (y, a := dice.randint(0, 39), dice.randint(a + 1, 40)) for y in range(4) if dice.random() < 0.8
        ]
        if not spans:
            continue
        update = ChopsUpdate(chops, spans, ends)
        for i, u in enumerate((update, ground.Changes(update, there))):
            codes = u.render_segments(console)
            sent[i] += len(codes)
            for y, x, text in re.findall(r"\x1b\[(\d+);(\d+)H([^\x1b\n]*)", codes):
                screens[i][int(y) - 1][int(x) - 1 : int(x) - 1 + len(text)] = text
        assert screens[0] == screens[1]
    assert sent[1] < sent[0]
