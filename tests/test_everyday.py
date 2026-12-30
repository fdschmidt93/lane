"""Things that go wrong in everyday use, seen by an agent that worked with lane for half an hour."""
import contextlib

from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say, screen

from lane.ui.app import Prompt
from lane.ui.dialogs import Reader


async def test_help_is_a_screen_of_its_own(start):  # noqa: F811
    sup = await start({"main": ["one"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/help")
        await until(lambda: isinstance(app.screen, Reader))
        await pilot.press("escape")
        await until(lambda: not isinstance(app.screen, Reader))
        assert not screen(app).strip()


async def test_the_chosen_command_is_seen_in_a_short_window(ui):  # noqa: F811
    _, app, pilot = await ui((100, 9))
    await pilot.press("slash")
    await until(lambda: app.menu.open)
    await settle(pilot)
    assert app.menu.row[0] in seen(app)


async def test_what_you_write_in_the_conversation_goes_to_the_message_box(start):  # noqa: F811
    sup = await start({"main": ["one"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "one" in texts(s) and s.status == "idle")
        await pilot.press("escape")
        await until(lambda: app.here() and not app.typing)
        await pilot.press("slash", "h", "e")
        assert app.query_one(Prompt).text == "/he"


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


async def test_files_stay_when_the_conversation_goes_back(start):  # noqa: F811
    sup = await start({"main": [{"python": "write('a.txt', 'x')"}, "done"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "done" in texts(s) and s.status == "idle")
        await pilot.press("ctrl+r", "ctrl+b")
        await until(lambda: any("1 file changed since then stays as now: a.txt" in n.message for n in app._notifications))


def test_results_with_fields():
    from lane.ui.agents import gist

    assert gist('{"coverage": "Read all files.", "findings": [{"file": "a"}, {"file": "b"}]}') == "findings: 2 · coverage: Read all files."
    assert gist("```json\n[1, 2, 3]\n```") == "3 entries" and gist("{not json") == "{not json"


def test_the_folder_of_this_conversation(lane):
    s = lane(id="plots")
    assert s.py("from lane.api import lib\nlib.parent.name, lib == me.folder / 'lib'") == "('plots', True)"
