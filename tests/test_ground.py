"""What lane makes of the colours of the terminal: dark ones stay as they are, on light ones grey text can be read."""
import os
import pty
import termios
import threading
import time

import pytest
from test_review_ui import seen, ui  # noqa: F401
from test_supervisor import until
from textual.color import Color

from lane.ui import api, ground

DARK, LIGHT = (Color(235, 219, 178), Color(40, 40, 40)), (Color(60, 56, 54), Color(251, 241, 199))


def terminal(answer, typed=b"", wait=1):
    """What ask() makes of a terminal that says this when it is asked, while somebody types."""
    ours, its = pty.openpty()
    was = termios.tcgetattr(its)
    termios.tcsetattr(its, termios.TCSANOW, [was[0] & ~termios.ICRNL, *was[1:]])  # as lane has it from its start on

    def talk():
        asked = b""
        while b"\x1b[c" not in asked:
            asked += os.read(ours, 100)
        os.write(ours, answer)

    os.write(ours, typed)
    threading.Thread(target=talk, daemon=True).start()
    try:
        return ground.ask(its, its, wait)
    finally:
        os.close(its), os.close(ours)


def test_the_terminal_is_asked():
    both = b"\x1b]10;rgb:3c3c/3838/3636\x1b\\\x1b]11;rgb:fbfb/f1f1/c7c7\x07"
    assert terminal(both + b"\x1b[?62;c") == (*LIGHT, b"")
    assert terminal(b"\x1b]11;rgb:28/28/28\x1b\\\x1b[?1;2c") == (None, DARK[1], b"")
    assert terminal(b"\x1b[?6c") == (None, None, b"")  # it knows no colours
    began = time.time()
    assert terminal(b"", wait=0.2) == (None, None, b"") and time.time() - began < 1


def test_what_was_typed_ahead_is_kept():
    text = "grüße\r\x1b[A".encode()
    assert terminal(b"x\x1b]11;rgb:fb/f1/c7\x1b\\y\x1b[?62;cz", text) == (None, LIGHT[1], text + b"xyz")


async def drawn(ui, text, back):  # noqa: F811
    """The styles of the screen by their words."""
    ui.fake.sessions["main"].update(thinking="high", levels=["low", "high"])
    fake, app, pilot = await ui(terminal=ground.Ground(text, back))
    fake.block(kind="user", text="my question")
    fake.block(kind="text", md="the answer", reasoning="a thought", state="done", final=True, took={"steps": 3, "seconds": 4, "cost": 0})
    await until(lambda: "3 steps" in seen(app))
    return [s for line in app.screen._compositor.render_strips() for s in line if s.text.strip() and s.style]


async def test_grey_text_on_a_light_terminal(ui):  # noqa: F811
    parts = await drawn(ui, *LIGHT)
    assert not [p.text for p in parts if p.style.dim]
    for word in ("thought: a thought", "3 steps", "high"):
        colour = next(p.style.color for p in parts if word in p.text)
        assert ground.contrast(Color.from_rich_color(colour), LIGHT[1]) >= 4.5, word
    mine = next(p.style for p in parts if "my question" in p.text)
    assert ground.contrast(Color.from_rich_color(mine.bgcolor), LIGHT[0]) >= 4.5


@pytest.mark.parametrize("colours", [DARK, (None, None)])
async def test_a_dark_terminal_draws_it_itself(ui, colours):  # noqa: F811
    parts = await drawn(ui, *colours)
    assert all(next(p.style.dim for p in parts if word in p.text) for word in ("thought: a thought", "3 steps"))


async def test_the_terminal_gets_other_colours(ui):  # noqa: F811
    """All that is on the screen goes along, both ways, and a theme that you chose stays."""
    await drawn(ui, *DARK)
    app = api._App.now
    styles = lambda: [s.style for line in app.screen._compositor.render_strips() for s in line if s.text.strip() and s.style]
    app.post_message(ground.Colours(*LIGHT))
    await until(lambda: not any(s.dim for s in styles()))
    app.post_message(ground.Colours(*DARK))
    await until(lambda: any(s.dim for s in styles()))
    app.theme = "nord"
    app.post_message(ground.Colours(*LIGHT))
    await until(lambda: not any(s.dim for s in styles()))
    assert app.theme == "nord"
