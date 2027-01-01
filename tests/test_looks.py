"""What helps you to find your way in a long conversation."""

import re

from rich.console import Console
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import until

from lane.ui.app import Asked, Prompt
from lane.ui.code import Marked
from lane.ui.defaults import came, diff, tool


async def test_the_message_at_the_top_when_the_list_of_agents_opens(ui):  # noqa: F811
    fake, app, pilot = await ui((100, 30))
    for i in range(12):
        fake.add(f"kid{i}", parent="main")
        fake.block(kind="user", text=f"question {i}", state="done")
        fake.block(kind="text", md=f"answer {i}\n\nmore", state="done")
    await settle(pilot)
    line, was = app.query_one(Asked), app.log_view.size.height
    await pilot.press("down")
    await until(lambda: app.log_view.size.height < was)
    await settle(pilot)
    await pilot.pause(0.5)  # it looks again after the next drawing
    said = str(line.render())
    app.asked_above()  # what it says after another look
    assert line.visible and str(line.render()) == said


async def test_your_message_stays_at_the_top(ui):  # noqa: F811
    fake, app, pilot = await ui((100, 30))
    line, rows = app.query_one(Asked), "\n\n".join(f"R{i}" for i in range(60))
    fake.block(kind="user", text="first question\nwith more", state="done")
    await settle(pilot)
    assert not line.visible  # you see it
    fake.block(kind="text", md=rows, state="done")
    await until(lambda: line.visible)
    assert str(line.render()) == "first question"
    second = fake.block(kind="user", text="> what it said\n\nsecond question", state="done")
    await settle(pilot)
    assert str(line.render()) == "first question"  # its answer is what you see above the second one
    fake.block(kind="text", md=rows.replace("R", "S"), state="done")
    await until(lambda: "second" in str(line.render()))
    await pilot.click(Asked)
    await until(lambda: not line.visible or "first" in str(line.render()))
    assert app.here().data["id"] == second and "second question" in seen(app)
    app.call(app.go_first)
    await until(lambda: not line.visible)
    app.call(app.to_end)
    await until(lambda: line.visible and "second" in str(line.render()))


async def test_a_finished_call_is_one_line(ui):  # noqa: F811
    fake, app, pilot = await ui((130, 40))
    fake.block(
        kind="tool",
        tool="python",
        args={"code": "x = 1\nprint(edit('a.py', 'b', 'c'))"},
        output="a.py: changed\n+1: c",
        state="done",
        seconds=2.2,
    )
    fake.block(
        kind="diff",
        title="edited a.py",
        diff="--- a.py\n+++ a.py\n@@ -1,1 +1,1 @@\n-one two three four\n+one two THREE four",
    )
    fake.block(kind="tool", tool="python", args={"code": "print(1)"}, output="a\nb\nc", state="done")
    fake.block(kind="tool", tool="python", args={"code": "boom()"}, output="NameError: boom", state="failed")
    fake.block(
        kind="text", md="Done.", state="done", final=True, took={"steps": 3, "seconds": 75, "cost": 0.034}
    )
    await until(lambda: "3 steps · 1m · $0.03" in seen(app))
    text = re.sub(" +", " ", re.sub(" +\n", "\n", seen(app)))
    assert (
        "✓ > x = 1 … a.py 2s" in text
        and "✓ > print(1) 3 lines" in text
        and "✗ > boom()\n NameError: boom" in text
    )
    assert "edited a.py +1 −1" in text and "-one two three four" in text and "--- a.py" not in text


def test_changed_lines_that_look_like_names():
    names, change = "--- a.sql\n+++ a.sql\n", "@@ -1,3 +1,2 @@\n--- old\n-- x\n+++i;\n select 1"
    title, body = diff({"title": "edited", "diff": names + change})
    assert title.plain == "edited  +1 −2" and body.plain == change
    assert (
        diff({"diff": f"{names}{change}\ndiff --git b b\n{names}{change}"})[1].plain
        == f"{change}\ndiff --git b b\n{change}"
    )
    assert diff({"diff": names.rstrip()})[1].plain == ""  # a new file with nothing in it


async def test_the_line_above_the_message_says_that_it_asks_you(ui):  # noqa: F811
    fake, app, pilot = await ui()
    line = lambda: app.query_one(Prompt).styles.border_top[1]
    before = line()
    fake.send("ask", id="q", session="main", question="Which?", options=["one", "two"])
    await until(lambda: line() != before)


def test_the_lines_of_a_long_output_are_counted_also_if_it_was_shortened(lane):
    out = lane().py("for i in range(10000): print(f'row {i} ' + 'x' * 60)")
    assert len(out) < 60_000 and came(out) == "10000 lines"
    assert (
        "9997 lines of output"
        in tool({"state": "failed", "tool": "python", "args": {"code": "f()"}, "output": out})[3]
        .renderables[1]
        .plain
    )


async def test_an_answer_that_is_data_has_the_values_that_were_written(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(
        kind="text",
        state="done",
        md='{"version": 1.10, "id": 1e3, "k": 1, "k": 2, "s": "a, [\\u00e9\\"]", "none": [], "some": [true, {}]}',
    )
    await until(lambda: "version" in seen(app))
    rows = [x.strip(" █") for x in seen(app).splitlines()]
    assert rows[rows.index("{") : rows.index("}") + 1] == [
        "{",
        '"version": 1.10,',
        '"id": 1e3,',
        '"k": 1,',
        '"k": 2,',
        '"s": "a, [\\u00e9\\"]",',
        '"none": [],',
        '"some": [',
        "true,",
        "{}",
        "]",
        "}",
    ]


def test_a_picture_stands_where_it_was_written():
    console = Console(width=80, record=True, file=open("/dev/null", "w"))
    console.print(
        Marked(
            "Before.\n\nLook at ![the loss](a/loss.png) and [![](b/rate.png)](http://x) please.\n\n- one ![x](x.png)\n- two"
        )
    )
    assert [x.strip() for x in console.export_text().splitlines()] == [
        "Before.",
        "",
        "Look at 🌆 the loss and 🌆 rate.png please.",
        "",
        "• one 🌆 x",
        "• two",
    ]


def test_prose_takes_the_whole_width():
    console = Console(width=180, record=True, file=open("/dev/null", "w"))
    console.print(
        Marked(
            "word " * 80
            + "\n\n- "
            + "item " * 80
            + "\n\n| a | b |\n|---|---|\n| "
            + "x" * 90
            + " | "
            + "y" * 60
            + " |"
        )
    )
    lines = [x.rstrip() for x in console.export_text().splitlines()]
    assert all(170 < max(len(x) for x in lines if word in x) <= 180 for word in ("word", "item"))
