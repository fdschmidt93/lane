"""Things that go wrong in everyday use, seen by an agent that worked with lane for half an hour."""

import contextlib

from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say, screen


async def test_help_is_a_screen_of_its_own(start):  # noqa: F811
    sup = await start({"main": ["one"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/help")
        await until(lambda: type(app.screen).__name__ == "Help")
        await pilot.press("escape")
        await until(lambda: type(app.screen).__name__ != "Help")
        assert "In the message box" not in screen(app)


async def test_the_chosen_command_is_seen_in_a_short_window(ui):  # noqa: F811
    _, app, pilot = await ui((100, 9))
    await pilot.press("slash")
    await until(lambda: app.menu.open)
    await settle(pilot)
    assert app.menu.row[0] in seen(app)


async def test_an_editor_that_is_not_there(ui, monkeypatch):  # noqa: F811
    _, app, pilot = await ui((100, 30))
    ended = []

    @contextlib.contextmanager
    def suspend(self):  # as Textual's: what is raised in it skips the rest
        yield
        ended.append(True)

    monkeypatch.setenv("VISUAL", "/no/such/editor")
    monkeypatch.setattr(type(app), "suspend", suspend)
    app.editor("x")
    await until(lambda: any("cannot start your editor" in n.message for n in app._notifications))
    assert ended


def test_results_with_fields():
    from lane.ui.agents import gist

    assert (
        gist('{"coverage": "Read all files.", "findings": [{"file": "a"}, {"file": "b"}]}')
        == "findings: 2 · coverage: Read all files."
    )
    assert gist("```json\n[1, 2, 3]\n```") == "3 entries" and gist("{not json") == "{not json"


def test_tell_does_not_reach_yourself(lane):
    """Who writes me.tell() means the one that has started it."""
    assert "me.parent.tell(text)" in lane().py("me.tell('done')")


def test_the_folder_of_this_conversation(lane):
    s = lane(id="plots")
    assert s.py("from lane.api import lib\nlib.parent.name, lib == me.folder / 'lib'") == "('plots', True)"


def test_a_redefined_function_is_a_new_one(lane):
    """As in any Python, so two versions can be compared. What lane calls itself goes on with the new one."""
    s = lane()
    s.py("said = []\ndef score(x=0): return 1\ndef tick(e): said.append(score())")
    s.py(
        "from functools import cache\nold, both, rule = score, [score], loop.on('tick', tick)\n@cache\ndef kept(): return 1"
    )
    s.py("before = kept\nloop.timer(0.2, kept and (lambda: said.append('timer')), repeat=False)")
    s.py("def score(x=0): return 2\ndef tick(e): said.append(('new', score()))\n@cache\ndef kept(): return 2")
    assert "(1, 1, 2, 1, 2)" in s.py("old(), both[0](), score(), before(), kept()")
    s.py("loop.emit('tick'); import time; time.sleep(0.5)")
    s.py("def line(x): said.append(('old line', x))")
    s.py("j = bg(bash, 'until [ -e go ]; do sleep 0.05; done; echo hi').on_line('hi', line)")
    s.py("def line(x): said.append(('new line', x))")
    assert "[('new line', 'hi')]" in s.py("open('go', 'w').close(); j.wait(); time.sleep(0.5); said[-1:]")
    assert "('new', 2)" in s.py("said")
