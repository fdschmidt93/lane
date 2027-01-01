"""What helps you to find your way in a long conversation."""

from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import until

from lane.ui.app import Asked
from lane.ui.defaults import came, diff, indented, tool


async def test_your_message_stays_at_the_top(ui):  # noqa: F811
    for i in range(12):
        ui.fake.add(f"kid{i}", parent="main")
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
    for i in range(9):
        fake.block(kind="user", text=f"short {i}", state="done")
        fake.block(kind="text", md=f"answer {i}\n\nmore", state="done")
    await until(lambda: "answer 8" in seen(app))
    await settle(pilot)
    before, high = str(line.render()), app.log_view.size.height
    await pilot.press("escape", "down")  # the list of agents opens, and you see less
    await until(lambda: app.log_view.size.height < high and str(line.render()) != before)
    await settle(pilot)
    said = str(line.render())
    app.asked_above()  # what it says after another look
    assert line.visible and str(line.render()) == said


def test_changed_lines_that_look_like_names():
    names, change = "--- a.sql\n+++ a.sql\n", "@@ -1,3 +1,2 @@\n--- old\n-- x\n+++i;\n select 1"
    title, body = diff({"title": "edited", "diff": names + change})
    assert title.plain == "edited  +1 −2" and body.plain == change
    assert (
        diff({"diff": f"{names}{change}\ndiff --git b b\n{names}{change}"})[1].plain
        == f"{change}\ndiff --git b b\n{change}"
    )
    assert diff({"diff": names.rstrip()})[1].plain == ""  # a new file with nothing in it


def test_the_lines_of_a_long_output_are_counted_also_if_it_was_shortened(lane):
    out = lane().py("for i in range(10000): print(f'row {i} ' + 'x' * 60)")
    assert len(out) < 60_000 and came(out) == "10000 lines"
    assert (
        "9997 lines of output"
        in tool({"state": "failed", "tool": "python", "args": {"code": "f()"}, "output": out})[3]
        .renderables[1]
        .plain
    )


def test_an_answer_that_is_data_has_the_values_that_were_written():
    data = (
        '{"version": 1.10, "id": 1e3, "k": 1, "k": 2, "s": "a, [\\u00e9\\"]", "none": [], "some": [true, {}]}'
    )
    assert [x.strip() for x in indented(data).splitlines()] == [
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
