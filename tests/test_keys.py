"""Keys with the meaning they have in pi, commands for later, and what a folded call shows."""

import json
import time

from rich.console import Console
from test_review_ui import burst, ui  # noqa: F401
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say, screen

from lane.ui.app import Prompt


def status(app):
    w = app.base.query_one("#status")
    return "\n".join(x.render_line(y).text for x in w.children for y in range(x.size.height))


async def test_commands_wait_in_the_same_line(start):  # noqa: F811
    """alt+enter keeps the order, whatever it is: what comes after a command knows what came of it."""
    sup = await start(
        {
            "main": [
                {"bash": "until test -e go; do sleep 0.05; done"},
                "first answer",
                "second answer",
                "third answer",
            ]
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: any(b.get("tool") == "bash" for b in s.blocks.values()))
        for text in ("an errand", "!sleep 0.3; echo made > it; echo so''on", "look at it", "!cat it"):
            box.text = text
            await pilot.press("alt+enter")
        await until(lambda: len(s.unread) == 4 and {b["state"] for b in s.unread} == {"later"})
        assert not (sup.root / "it").exists()
        (sup.root / "go").touch()
        await until(
            lambda: (
                "third answer" in texts(s)
                and [b for b in s.blocks.values() if b.get("output") == "made"]
                and not s.unread
            )
        )
        log = "\n".join(
            json.loads(x)["content"] for x in (s.dir / "messages.jsonl").read_text().splitlines()[1:]
        )  # without the system prompt
        places = [
            log.index(x)
            for x in ("first answer", "an errand", "second answer", "soon", "look at it", "third answer")
        ]
        assert places == sorted(places)


async def test_leaving_clearing_copying_and_words(start):  # noqa: F811
    sup = await start({"main": ["the **answer**"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: "the answer" in screen(app) and app.session["status"] == "idle")
        await pilot.press("ctrl+x")
        assert not app.clipboard  # in the message box it only cuts
        await pilot.press("tab", "ctrl+x", "escape")
        assert app.clipboard == "the **answer**"
        box.text = "two words"
        box.move_cursor(box.document.end)
        await pilot.press("alt+left")
        assert box.cursor_location == (0, 4)
        await pilot.press("ctrl+c")
        assert box.text == ""
        await pilot.press("up")
        assert box.text == "two words"
        await pilot.press("ctrl+c", "ctrl+c")
        await pilot.pause()
        assert app.is_running  # a hint first
        app.again.when = time.monotonic()  # you press it at once, however slow this computer is
        await pilot.press("ctrl+c")
        await until(lambda: not app.is_running)
    await until(sup.over.is_set)  # it was the only window


def folded(tool, code, output="", state="done", **kw):
    from lane.ui.defaults import tool as draw

    c = Console(width=80, record=True, file=open("/dev/null", "w"))
    c.print(
        draw(
            {
                "kind": "tool",
                "tool": tool,
                "args": {"code" if tool == "python" else "script": code},
                "state": state,
                "output": output,
                **kw,
            }
        )[3]
    )
    return " ".join(c.export_text().split())


def test_a_folded_call_says_what_it_does():
    files = "import os\nfrom a import b\n\nfiles = os.listdir()\nlen(files)"
    for tool, code, output, want in (
        ("python", files, "7", "✓ > files = os.listdir() … 7"),
        ("bash", "cd /some/long/place && rg -n TODO src", "a:1\nb:2\nc:3", "✓ $ rg -n TODO src 3 lines"),
        ("python", "import os", "[ok, no output]", "✓ > import os"),
        ("python", "\n".join(f"x{i} = {i}" for i in range(9)), "", "✓ > x0 = 0 …"),
    ):
        assert folded(tool, code, output) == want
    assert folded("bash", "seq 9", "\n".join("123456789"), seconds=3.2) == "✓ $ seq 9 9 lines 3s"
    assert folded("bash", "false", "[exit 1]", "failed") == "✗ $ false [exit 1]"


async def test_fast_typing_out_of_the_conversation(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(kind="text", md="done", state="done")
    await until(lambda: app.items())
    await pilot.press("tab")
    assert not app.typing
    burst(app, "escape", *"what next?")  # faster than Esc moves the focus
    await until(lambda: app.query_one(Prompt).text == "what next?")
