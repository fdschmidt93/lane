"""Keys with the meaning they have in pi, thinking levels, messages for later, and what a folded call shows."""

import asyncio
import json
import time

from rich.console import Console
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say, screen

from lane.ui.app import Prompt


def status(app):
    w = app.base.query_one("#status")
    return "\n".join(x.render_line(y).text for x in w.children for y in range(x.size.height))


MODEL = {
    "provider": "demo",
    "id": "thinker",
    "contextWindow": 128000,
    "maxTokens": 8000,
    "cost": {},
    "reasoning": True,
    "thinkingLevelMap": {"off": None, "minimal": None, "xhigh": None, "max": "max"},
}


async def test_thinking_level_and_reasoning(start, monkeypatch):  # noqa: F811
    seen = []

    def answer(b):
        seen.append(b["thinking"])
        return "done"

    sup = await start({"main": [answer, answer]})
    monkeypatch.setattr(sup, "find_model", lambda name: MODEL)
    s = sup.new()
    s.model = "demo/thinker"
    async with Run(sup) as (app, pilot):
        await until(lambda: "thinker • medium" in status(app))  # visible also when nobody chose it
        await pilot.press("alt+t")
        await until(lambda: "thinker • high" in status(app))
        await pilot.press("alt+t")
        await until(lambda: "thinker • max" in status(app))
        await say(app, pilot, "go")
        await until(lambda: "done" in texts(s))
        await pilot.press("alt+t")
        await until(lambda: "thinker • max → low" in status(app))  # the last turn had max
        await say(app, pilot, "/thinking xhigh")  # not offered: the next one that is
        await until(lambda: s.thinking == "xhigh" and s.public()["thinking"] == "max")
        await say(app, pilot, "/thinking hgh")
        await until(lambda: any("no thinking level" in n.message for n in app._notifications))
        assert s.thinking == "xhigh" and seen == ["max"]
        sup.block(
            s, {"kind": "text", "reasoning": "first line\nsecond line of thought", "md": "x", "state": "done"}
        )
        await until(lambda: "thought: first line" in screen(app))
        assert "second line of thought" not in screen(app)
        await pilot.press("ctrl+t")
        assert "second line of thought" in screen(app)
        sup.block(
            s, {"kind": "text", "reasoning": "another\nand its second line", "md": "y", "state": "done"}
        )
        await until(
            lambda: "and its second line" in screen(app) and "second line of thought" not in screen(app)
        )
        await pilot.press("ctrl+t")
        await until(lambda: "and its second line" in screen(app) and "second line of thought" in screen(app))
        await pilot.press("ctrl+t")
        await until(lambda: "second line of thought" not in screen(app))


async def test_messages_for_later_and_taking_them_back(start):  # noqa: F811
    sup = await start(
        {"main": [{"bash": "until test -e go; do sleep 0.05; done"}, "first answer", "second answer"]}
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: any(b.get("tool") == "bash" for b in s.blocks.values()))
        await pilot.press(*"wrong")
        await pilot.press("enter")
        await until(lambda: "↑: take it back" in screen(app))
        await pilot.press("up")
        await until(lambda: box.text.strip() == "wrong")
        box.text = "and then this"
        await pilot.press("alt+enter")
        await until(lambda: "waits until it has finished" in screen(app))
        (sup.root / "go").touch()
        await until(lambda: "second answer" in texts(s))
        log = (s.dir / "messages.jsonl").read_text()
        assert "wrong" not in log and log.index("first answer") < log.index("and then this")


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
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one(Prompt)
        await say(app, pilot, "go")
        await until(lambda: "the **answer**" in texts(s))
        await pilot.pause(0.2)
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
        app.asked = time.monotonic()  # you press it at once, however slow this computer is
        await pilot.press("ctrl+c")
        await until(lambda: not app.is_running)
    await until(sup.over.is_set)  # it was the only window


async def test_calls_to_come_follow_the_choice(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"bash": "echo one\necho two\necho three\necho four\necho five"},
                {"bash": "seq 1 9"},
                "ok",
            ]
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+o")
        await say(app, pilot, "go")
        await until(lambda: "ok" in screen(app))
        await asyncio.sleep(0.2)
        assert (
            "echo five" not in screen(app) and "seq 1 9" in screen(app) and "\n  5  " in screen(app)
        )  # only the last
        await pilot.press("ctrl+o")
        await until(lambda: "echo five" in screen(app))
        await pilot.press("ctrl+o")
        await until(lambda: "echo five" not in screen(app))
        assert "$ echo one …" in " ".join(screen(app).split()) and "9 lines" in screen(app)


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
    import lane.ui.defaults  # noqa: F401

    assert (
        folded("python", "import os\nfrom a import b\n\nfiles = os.listdir()\nlen(files)", "7")
        == "✓ > files = os.listdir() … 7"
    )
    assert (
        folded("bash", "cd /some/long/place && rg -n TODO src", "a:1\nb:2\nc:3")
        == "✓ $ rg -n TODO src 3 lines"
    )
    assert folded("bash", "seq 9", "\n".join("123456789"), seconds=3.2) == "✓ $ seq 9 9 lines 3s"
    assert folded("python", "import os", "[ok, no output]") == "✓ > import os"
    assert folded("python", "\n".join(f"x{i} = {i}" for i in range(9))) == "✓ > x0 = 0 …"
    assert folded("bash", "false", "[exit 1]", "failed") == "✗ $ false [exit 1]"


async def test_fast_typing_out_of_the_conversation(start):  # noqa: F811
    from textual.events import Key

    sup = await start({"main": ["done"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "done" in texts(s) and s.status == "idle")
        await pilot.press("tab")
        assert not app.typing
        app.post_message(Key("escape", None))
        for c in "what next?":  # faster than Esc moves the focus
            app.post_message(Key("space" if c == " " else c, c))
        await until(lambda: app.query_one(Prompt).text == "what next?", 3)
