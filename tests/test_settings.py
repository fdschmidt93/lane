"""Settings: what they are, the files with their comments, and the screen /settings."""

import asyncio
import contextlib
import importlib.util
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_review_ui import seen, typed
from test_supervisor import LOAD, Ui, start, texts, until  # noqa: F401
from test_ui import Run, say
from textual.events import MouseScrollDown, MouseScrollUp

from lane.core import box, config
from lane.core import supervisor as sv
from lane.providers import Registry

ROOT = Path(__file__).parent.parent
FILE = """// mine
{
  "theme": "nord", // blue
  /* { not a brace } */
  "retry": {
    "maxRetries": 5 // "often"
  },
  "unknown": [1, {"a": "//"}],
  "maxAgents": 2 // enough
}
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True), (tmp_path / "project/.lane").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home/settings.json"


def test_only_the_one_value_changes_in_a_file(home):
    home.write_text(FILE)
    config.save({"theme": "dracula"})
    assert home.read_text() == FILE.replace("nord", "dracula")
    config.save({"theme": "nord", "retry.enabled": False})
    assert home.read_text() == FILE.replace('5 // "often"\n', '5, // "often"\n    "enabled": false\n')
    config.save({"retry.enabled": None, "maxAgents": None, "contextFiles": False})
    text = home.read_text()
    assert all(x in text for x in ("// mine", "// blue", "{ not a brace }", '// "often"', "// enough"))
    assert config.read_json(home) == {
        "theme": "nord",
        "retry": {"maxRetries": 5},
        "unknown": [1, {"a": "//"}],
        "contextFiles": False,
    }


@pytest.mark.parametrize(
    "before",
    [
        "",
        "// nothing yet\n",
        "{}",
        "{ }",
        "{\n}\n",
        '{"skills": [],}',
        '{"skills": ["a,}"], /* , */ }',
        '{"compaction": {}}',
        '{"compaction": {"enabled": true,},}',
        '{"compaction": 5}',
        '{"theme": "a", "theme": "b"}',
        "[]",
    ],
)
def test_a_value_goes_into_any_file_and_out_again(home, before):
    home.write_text(before)
    if before == "[]":
        with pytest.raises(ValueError, match="settings.json: must be an object"):
            config.save({"theme": "x"})
        return
    old = config.read_json(home)
    for key, value in (
        ("compaction.enabled", False),
        ("theme", 'ä"\n//'),
        ("skills", ["a", "b"]),
        ("spendingCap", 1.5),
    ):
        config.save({key: value})
        now = config.read_json(home)
        assert config.at(now, key) == value and set(old) <= set(now)
        json.loads(
            config.re.sub(r"//.*\n|/\*.*?\*/", "", home.read_text()).replace(",}", "}")
        ) if key != "theme" and "theme" not in now else None
        config.save({key: None})
        assert config.at(config.read_json(home), key) is None or before.count("theme") == 2
        config.save({key: value})


def test_a_wrong_value_is_told_and_not_used(home, tmp_path):
    home.write_text(
        '{"maxAgents": "two", "retry": 5, "compaction": {"enabled": "yes", "reserveTokens": 9}, "defaultThinkingLevel": "hgh", "skills": "x", "freezeSeconds": 0, "idleAgentSeconds": true}'
    )
    s, notes = config.load(tmp_path / "project")
    assert (
        s["maxAgents"] is None
        and s["retry"] == config.DEFAULTS["retry"]
        and s["compaction"] == {"enabled": True, "reserveTokens": 9}
    )
    assert (
        s["defaultThinkingLevel"] is None
        and s["skills"] == []
        and s["freezeSeconds"] == 600
        and s["idleAgentSeconds"] == 300
    )
    text = "\n".join(notes)
    assert (
        len(notes) == 7
        and text.count(str(home)) == 7
        and "maxAgents must be a whole number from 1 on" in text
        and '"high" or "xhigh"' in text
    )
    home.write_text('{"compaction": {"reserveTokens": null}, "maxAgents": null}')
    assert "reserveTokens" not in config.load(tmp_path / "project")[0]["compaction"]
    for wrong in ('{"sandbox": "colsed"}', '{"spendingCap": "5"}'):  # the default would protect less
        home.write_text(wrong)
        with pytest.raises(ValueError, match="must be"):
            config.load(tmp_path / "project")
    for said, is_ in ("true", "on"), ("false", "off"), ('"off"', "off"):  # one name for each
        home.write_text(f'{{"sandbox": {said}}}')
        assert config.load(tmp_path / "project")[0]["sandbox"] == is_
    home.write_text('{"sandbox": "closed"}')
    (tmp_path / "project/.lane/settings.json").write_text('{"sandbox": "nonsense", "contextFiles": 1}')
    config.trust(tmp_path / "project")
    s, notes = config.load(tmp_path / "project")
    assert s["sandbox"] == "closed" and s["contextFiles"] is True and len(notes) == 2


def test_a_name_that_stands_twice_is_told(home, tmp_path):
    home.write_text('{"theme": "dracula", "theme": "nord"}')
    settings, notes = config.load(tmp_path)
    assert settings["theme"] == "nord" and any('"theme" stands 2 times' in n for n in notes)
    config.save({"theme": None})
    assert "theme" not in home.read_text()
    home.with_name("models.json").write_text('{"providers": {"x": {"models": []}, "x": {"models": []}}}')
    assert any('models.json: "x" stands 2 times' in p for p in Registry(home.parent).problems)


def test_a_wrong_value_for_one_model_is_told_and_not_used(home, tmp_path):
    home.write_text(
        '{"compaction": {"modelOverrides": {"a/b": {"reserveTokens": "100k", "keepRecentTokens": 5}, "c": 3, "d": {"reserveTokens": 7}}}}'
    )
    s, notes = config.load(tmp_path / "project")
    assert s["compaction"]["modelOverrides"] == {
        "a/b": {"keepRecentTokens": 5},
        "c": {},
        "d": {"reserveTokens": 7},
    }
    assert (
        len(notes) == 2
        and "a/b" in notes[0]
        and "reserveTokens must be a whole number from 0 on; it is not used" in notes[0]
        and ": c: " in notes[1]
    )


def test_what_a_setting_is_fits_together():
    for s in config.SETTINGS.values():
        assert (s.fits(s.default) or s.default is None) and s.help.endswith((".", ".`")), s
        assert not s.name or s.show(s.default), s.key  # something is to be seen
        assert not s.user_only or "." not in s.key
    cap, py, skills = (config.SETTINGS[k] for k in ("spendingCap", "python", "skills"))
    assert (
        cap.read("$5"),
        cap.read("2.5"),
        cap.read(""),
        cap.fits(cap.read("much")),
        cap.fits(cap.read("nan")),
    ) == (5, 2.5, None, False, False)
    assert (
        py.read("uv run 'my python'") == ["uv", "run", "my python"]
        and not py.fits(py.read("a 'b"))
        and skills.read("a, b c,") == ["a", "b c"]
    )
    assert (cap.show(0.0013), cap.show(5)) == ("$0.0013", "$5.00")
    for s, v in (
        (skills, ["~/my skills", "/b"]),
        (py, ["uv", "run", "--with", "keyring", "my python"]),
        (config.SETTINGS["externalEditor"], "monkey file"),
    ):
        assert s.read(s.show(v)) == v
    prefix = config.SETTINGS["shellCommandPrefix"]
    for harmless in (
        "source ~/keys.sh",
        "eval $(keychain --eval)",
        "ssh-add ~/.ssh/key; true",
        'export PATH="$HOME/bin:$PATH"',
    ):
        assert prefix.show(harmless) == harmless
    assert "hello" not in prefix.show("export GH_PAT=hello") + prefix.show(
        "curl -H 'Authorization: Bearer hello' x"
    ) + prefix.show("x --token hello")
    assert "hello" not in prefix.show("export API_TOKEN=hello; x") + prefix.show(
        "PASSWORD='a hello'"
    ) and "API_TOKEN" in prefix.show("export API_TOKEN=hello")


def test_the_documentation_is_made_from_the_settings():
    spec = importlib.util.spec_from_file_location("make_settings", ROOT / "tools/make_settings.py")
    spec.loader.exec_module(m := importlib.util.module_from_spec(spec))
    assert (ROOT / "docs/settings.md").read_text() == m.text(), "run python tools/make_settings.py"


async def test_a_change_counts_at_once_and_says_where_it_comes_from(start, home, tmp_path):  # noqa: F811
    home.write_text('{\n  "maxAgents": 3 // enough\n}\n')
    sup = await start(sandbox="off", spendingCap=2)
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle")

    async def put(**kw):
        return await ui.ask("set", **{"settings": {}, **kw})

    got = (await put())["settings"]
    assert (
        got["maxAgents"] == {"value": 3, "from": "you", "yours": 3, "late": ""}
        and got["spendingCap"]["from"] == "this run"
        and got["theme"]["from"] == ""
    )
    got = (
        await put(
            settings={"spendingCap": 4, "compaction.enabled": False, "contextFiles": False, "maxAgents": 5}
        )
    )["settings"]
    assert sup.settings["spendingCap"] == 4 and got["spendingCap"] == {
        "value": 4,
        "from": "you",
        "yours": 4,
        "late": "",
    }  # more than the command line
    assert got["contextFiles"]["late"] and "// enough" in home.read_text() and sup.settings["maxAgents"] == 5
    assert ui.of("settings")[-1]["settings"]["compaction"] == {"enabled": False}
    ui.send(
        "python",
        text="from lane.live import state; print(state.config['compaction'])",
    )
    await until(lambda: "{'enabled': False}" in str(s.blocks))
    got = (await put(settings={"sandbox": "on"}))["settings"]
    assert (
        got["sandbox"] == {"value": "on", "from": "you", "yours": "on", "late": "when lane starts again"}
        and sup.settings["sandbox"] == "off"
    )  # as at the start
    await ui.ask("set", cap=1)
    assert (await put())["settings"]["spendingCap"] == {
        "value": 1,
        "from": "this run",
        "yours": 4,
        "late": "",
    }
    await ui.ask("set", cap=None)
    assert (await put())["settings"]["spendingCap"]["value"] is None and sup.settings["spendingCap"] is None
    await ui.ask("set", cap=1)
    await put(
        settings={"spendingCap": None}
    )  # nothing is saved any more, but what you said for this run stays
    assert sup.settings["spendingCap"] == 1 and "from 0 on" in (await ui.ask("set", cap=-5))["error"]
    await put(settings={"spendingCap": 4})
    assert (
        "must be a whole number" in (await put(settings={"maxAgents": 0}))["error"]
        and "no setting" in (await put(settings={"x": 0}))["error"]
    )

    # for the project
    file = tmp_path / "project/.lane/settings.json"
    assert (
        "only be set for you" in (await put(settings={"spendingCap": 9}, project=True))["error"]
        and not file.exists()
    )
    got = (await put(settings={"compaction.enabled": True}, project=True))["settings"]
    assert got["compaction.enabled"] == {
        "value": True,
        "from": "this project",
        "yours": False,
        "late": "",
    } and config.trusted(tmp_path / "project")
    assert config.read_json(file) == {"compaction": {"enabled": True}} and config.read_json(home)[
        "compaction"
    ] == {"enabled": False}
    assert [m["text"] for m in ui.of("notify")] == [
        "this project is trusted from now on; /trust off takes it back"
    ]
    sup.registry = SimpleNamespace(
        alone=lambda m: True,
        find=lambda name: {"provider": "demo", "id": name},
        providers={},
        seen=None,
        variables=set,
        has_key=lambda name: True,
    )
    got = (await put(model="big", save=True, project=True))["settings"]
    assert (
        got["defaultModel"] == {"value": "demo/big", "from": "this project", "yours": None, "late": ""}
        and s.model == sup.default_model() == "demo/big"
    )
    await ui.ask("trust", yes=False)
    assert "not trusted" in (await put(settings={"theme": "nord"}, project=True))["error"]


async def test_the_screen(start, home, tmp_path):  # noqa: F811
    sup = await start()
    s = sup.new()
    async with Run(sup) as (app, pilot):

        async def see(*words, line=None):
            await until(
                lambda: all(
                    w
                    in (
                        line
                        and next((x for x in seen(app).splitlines() if line in x), "")
                        or not line
                        and seen(app)
                    )
                    for w in words
                )
            )

        def file():
            return config.read_json(home)

        app.run_command("/settings")
        await see("model and thinking", "MCP servers", "Spending cap", "type to narrow", "for you")
        await typed(app, pilot, *"agents.md")
        await see("Read AGENTS.md", "of the project")
        assert "Spending cap" not in seen(app)
        await pilot.press("enter")  # yes and no change at once
        await see("no", "in new conversations", line="Read AGENTS.md")
        assert file() == {"contextFiles": False}
        await pilot.press("ctrl+r")
        await see("yes", line="Read AGENTS.md")
        await until(lambda: file() == {})

        await typed(app, pilot, *["backspace"] * 20, *"cap", "enter")  # a number, in its place
        await see("enter save")
        await typed(app, pilot, *"much", "enter")
        await until(
            lambda: any("must be a number of dollars from 0 on" in n.message for n in app._notifications)
        )
        assert "enter save" in seen(app) and file() == {}
        await typed(app, pilot, *["backspace"] * 4, *"2.5", "enter")
        await see("$2.50", "you", line="Spending cap")
        await until(lambda: sup.settings["spendingCap"] == 2.5 and "enter change" in seen(app))
        assert app.screen.query_one("#words").value == "cap"  # as before

        await pilot.press("tab")  # for this project, where a cap cannot be set
        await see("for this project", "Only for you")
        await pilot.press("enter")
        await until(lambda: any("tab goes there" in n.message for n in app._notifications))
        await typed(app, pilot, *["backspace"] * 3, *"theme", "enter")
        await see("terminal", "enter choose")
        await typed(app, pilot, *"nord", "enter")
        await see("nord", "this project", line="Theme")
        await until(
            lambda: (
                app.theme == "nord"
                and config.read_json(tmp_path / "project/.lane/settings.json") == {"theme": "nord"}
            )
        )
        await pilot.press("tab")
        await see("in all projects")
        await typed(app, pilot, "enter", *"dracula", "enter")
        await see("dracula", "this project: nord", line="Theme")
        assert file().get("theme") == "dracula"
        await see("enter change")
        assert app.theme == "nord"

        await typed(app, pilot, *["backspace"] * 5, *"thinking level", "enter")
        await see("enter choose", "minimal")
        await pilot.press("escape")  # back to the list, with what you had typed
        await see("enter change")
        await typed(app, pilot, "enter", *"xhigh", "enter")
        await see("xhigh", "you", line="Thinking level")
        await until(lambda: s.thinking == "xhigh" and file()["defaultThinkingLevel"] == "xhigh")
        assert s.public()["thinking"] == "off"  # this model has only that; the next one may have more
        await pilot.press("ctrl+r")
        await until(
            lambda: (
                "defaultThinkingLevel" not in file()
                and s.thinking == sup.settings["defaultThinkingLevel"] is None
            )
        )

        await pilot.press("escape")
        await until(lambda: app.typing and len(app.screen_stack) == 1)


async def test_the_screen_with_the_mouse_in_a_small_window(start, home):  # noqa: F811
    home.write_text('{"shellCommandPrefix": "export API_TOKEN=hello"}')
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        await pilot.resize_terminal(70, 16)
        app.run_command("/settings")
        await until(lambda: "Thinking level" in seen(app))
        await pilot.press(*["down"] * 40)
        await until(lambda: "API_TOKEN=…" in seen(app))
        assert (
            "hello" not in seen(app)
            and "Thinking level" not in seen(app)
            and all(len(x) == 70 for x in seen(app).splitlines())
        )
        await pilot.press("enter")
        await until(lambda: any("something secret" in n.message for n in app._notifications))
        await pilot.press("pageup", "pageup", "pageup")
        y = next(i for i, x in enumerate(seen(app).splitlines()) if "Shorten long" in x)
        await pilot.click(offset=(5, y))
        await until(lambda: "compaction.enabled" in seen(app))
        await pilot.click(offset=(5, y))
        await until(lambda: sup.settings["compaction"]["enabled"] is False)


async def test_the_wheel_chooses_and_a_field_stays_where_it_is(start, home):  # noqa: F811
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        await pilot.resize_terminal(80, 24)
        app.run_command("/settings")
        await until(lambda: "enter change" in seen(app))
        at = lambda: app.screen.hits()[1]["id"]
        first = at()

        async def wheel(event, n=1):
            for _ in range(n):
                app.screen.list.post_message(event(app.screen.list, 5, 5, 0, 1, 0, False, False, False))
            await pilot.pause()

        await wheel(MouseScrollDown, 2)
        second = at()
        await wheel(MouseScrollUp, 2)
        assert at() == first != second
        await pilot.press("down", "down")
        assert at() == second
        await pilot.press(*"at once", "enter")
        await until(lambda: "enter save" in seen(app))
        before = seen(app)
        await wheel(MouseScrollDown, 20)
        assert seen(app) == before
        await pilot.click("#words")
        await pilot.press("7")
        assert app.screen.query_one("#field").value == "7" and app.screen.words == "at once"
        await pilot.press("escape", "backspace")
        assert app.screen.words == "at onc"


async def test_looking_changes_nothing(start, home, tmp_path):  # noqa: F811
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.run_command("/settings")
        await until(lambda: "enter change" in seen(app))
        await pilot.press("tab")
        await until(lambda: "tab for you" in seen(app))
        assert (
            not home.exists()
            and not (tmp_path / "project/.lane/settings.json").exists()
            and not (tmp_path / "home/trust.json").exists()
        )
        home.write_text("{ damaged")
        await pilot.press("escape")
        app.run_command("/settings")
        await until(lambda: "settings.json: " in seen(app) and "Theme" not in seen(app))


async def test_what_you_type_chooses_the_row_and_enter_without_a_change_stores_nothing(start, home):  # noqa: F811
    home.write_text(old := '{"skills": ["~/my skills", "~/b"], "shellCommandPrefix": "true"}')
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.run_command("/settings")
        await until(lambda: "enter change" in seen(app))
        for words, name in (
            ("prefix", "Before each command"),
            ("thinking", "Thinking level"),
            ("agents md", "Read AGENTS.md"),
            ("more folders", "More folders with skills"),
        ):
            app.screen.query_one("#words").value = ""
            await typed(app, pilot, *words)
            await until(lambda: f"▌{name}" in seen(app))
        await pilot.press("enter")
        await until(lambda: "enter save" in seen(app))
        await pilot.press("enter")
        await until(lambda: "enter change" in seen(app))
        assert home.read_text() == old


async def test_your_own_value_below_that_of_a_project(start, home, tmp_path):  # noqa: F811
    home.write_text('{"theme": "dracula"}')
    (tmp_path / "project/.lane/settings.json").write_text('{"contextFiles": false}')
    config.trust(tmp_path / "project")
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.run_command("/theme nord")
        await until(lambda: app.theme == "nord")
        app.run_command("/settings")
        await until(lambda: "enter change" in seen(app))
        await pilot.press(*"contextfiles")
        for yours in (False, True):
            await pilot.press("enter")
            await until(lambda: config.read_json(home).get("contextFiles") is yours)
        await until(lambda: "this project: no" in seen(app))
        app.screen.query_one("#words").value = ""
        await pilot.press(*"theme", "enter")
        await until(lambda: "enter choose" in seen(app))
        await pilot.press(*"dracula", "enter")  # which is stored already, but /theme has changed it
        await until(lambda: app.theme == "dracula")


async def test_what_cannot_be_saved_changes_nothing(start, home, tmp_path):  # noqa: F811
    sup = await start()
    s, ui = sup.new(), await Ui.open(sup)
    before, own = s.thinking, tmp_path / "project/.lane/settings.json"
    home.write_text("{ damaged")
    assert (
        "settings.json" in (await ui.ask("set", thinking="low", save=True))["error"] and s.thinking == before
    )
    home.write_text("{}")
    config.trust(tmp_path / "project")
    own.write_text("{ damaged")  # yours still count
    assert (await ui.ask("set", settings={"maxAgents": 2}))["settings"]["maxAgents"]["value"] == 2 and any(
        str(own) in m["text"] for m in ui.of("notify")
    )
    own.unlink()
    os.mkfifo(own)
    assert "settings" in await asyncio.wait_for(ui.ask("set", settings={}), 5)


def test_files(home, tmp_path):
    """A comment without a line end, two lanes at once, a link and its mode, a full disk."""
    home.write_text("// my settings")
    config.save({"theme": "nord"})
    assert home.read_text().startswith("// my settings\n") and config.read_json(home) == {"theme": "nord"}
    code = "import sys; from lane.core import config\nfor i in range(40): config.save({sys.argv[1]: i + 1}); config.trust(f'/tmp/{sys.argv[1]}{i}')"
    ps = [subprocess.Popen([sys.executable, "-c", code, k]) for k in ("maxAgents", "idleAgentSeconds")]
    assert [p.wait() for p in ps] == [0, 0]
    assert (
        config.read_json(home) == {"theme": "nord", "maxAgents": 40, "idleAgentSeconds": 40}
        and len(config.read_json(tmp_path / "home/trust.json")["projects"]) == 80
    )
    real = tmp_path / "dot.json"
    home.rename(real), real.chmod(0o600), home.symlink_to(real)
    config.save({"theme": "dracula"})
    assert home.is_symlink() and "dracula" in real.read_text() and real.stat().st_mode & 0o777 == 0o600
    full = "import resource, signal; signal.signal(signal.SIGXFSZ, signal.SIG_IGN); resource.setrlimit(resource.RLIMIT_FSIZE, (10, 10))\nfrom lane.core import config; config.save({'theme': 'x'})"
    assert (
        f"File too large: '{real}'"
        in subprocess.run([sys.executable, "-c", full], capture_output=True, text=True).stderr
    )  # and which one
    assert "dracula" in real.read_text() and len(list(tmp_path.glob("dot.json*"))) == 1


def test_line_ends_stay(home):
    home.write_bytes(FILE.replace("\n", "\r\n").encode())
    config.save({"theme": "dracula"})
    assert home.read_bytes() == FILE.replace("nord", "dracula").replace("\n", "\r\n").encode()


def test_a_project_file_that_you_may_not_read(home, tmp_path):
    home.write_text('{"maxAgents": 2}')
    its = tmp_path / "project/.lane/settings.json"
    its.write_text("{}")
    config.trust(tmp_path / "project")
    its.chmod(0)
    settings, notes = config.load(tmp_path / "project")
    assert settings["maxAgents"] == 2 and any(str(its) in n for n in notes)  # yours still count


def test_a_change_in_any_file():
    """Random files with comments: after put() they say the same as the same change to the data."""
    r = random.Random(1)

    def text(v):
        c = lambda: r.choice(["", " ", "\n", " // c, } {\n", '/* x: " */'])
        if isinstance(v, dict):
            return (
                "{"
                + c()
                + ",".join(f"{c()}{json.dumps(k)}{c()}:{c()}{text(x)}{c()}" for k, x in v.items())
                + ("," if v and r.random() < 0.3 else "")
                + c()
                + "}"
            )
        return "[" + ",".join(c() + text(x) + c() for x in v) + "]" if isinstance(v, list) else json.dumps(v)

    def value(deep=0):
        return r.choice(
            [
                1,
                "a,}//",
                None,
                True,
                [1, {"a": []}],
                *([{x: value(deep + 1) for x in r.sample("abcd", r.randrange(4))}] * 2 if deep < 3 else []),
            ]
        )

    for _ in range(500):
        old = {x: value() for x in r.sample("abcd", r.randrange(4))}
        before, path, new = (
            text(old),
            r.choices("abcd", k=r.randrange(1, 4)),
            r.choice([None, 5, {"z": 1}, []]),
        )
        want = at = json.loads(json.dumps(old))
        for k in path[:-1]:
            if not isinstance(at.get(k), dict):
                if new is None:
                    break
                at[k] = {}
            at = at[k]
        else:
            at.pop(path[-1], None) if new is None else at.update({path[-1]: new})
        assert config.parse(config.put(before, path, new)) == want, before


async def test_the_closed_box_hears_of_the_settings(start, home):  # noqa: F811
    assert (await start(sandbox="closed", contextFiles=False)).told()["contextFiles"] is False


@pytest.fixture
async def real(start, home, monkeypatch):  # noqa: F811
    """(lane, interface, pilot) with the real list of models, for which there is a key of OpenRouter."""
    monkeypatch.setattr(sv.Supervisor, "load_models", LOAD)
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        yield sup, app, pilot


async def test_what_you_type_while_the_models_come_is_for_them(real, home, monkeypatch):
    _, app, pilot = real
    ask, there = app.ask, asyncio.Event()

    async def slow(op, **kw):
        if op == "models":
            await there.wait()
        return await ask(op, **kw)

    monkeypatch.setattr(app, "ask", slow)
    app.run_command("/settings")
    await until(lambda: "enter change" in seen(app))
    await pilot.press(*"model", "enter", *"glm")
    await pilot.press("escape")  # before they are there
    await until(lambda: "enter change" in seen(app) and app.screen.query_one("#words").value == "model")
    await pilot.press("enter", *"glm", "enter", "down")
    assert not home.exists() and "enter choose" in seen(app)  # nothing to choose yet
    there.set()
    await until(lambda: "/glm" in seen(app))
    lines = seen(app).splitlines()
    i = next(i for i, x in enumerate(lines) if "Model " in x) + 1
    assert "▌openrouter/" in lines[i]
    await pilot.press("enter")
    await until(home.exists)
    assert config.read_json(home)["defaultModel"] in lines[i]


async def test_a_default_model_with_two_slashes(real, home):
    sup, app, pilot = real
    await say(
        app, pilot, "/model openrouter/anthropic/claude-fable-5!"
    )  # there is also anthropic/claude-fable-5
    await until(home.exists)
    app.run_command("/settings")
    await until(lambda: "enter change" in seen(app))
    await pilot.press(*"model", "enter")
    await until(lambda: "▌openrouter/anthropic/claude-fable-5 " in seen(app))


async def test_what_was_saved_elsewhere_counts_when_you_come_back(start, home):  # noqa: F811
    sup = await start()
    sup.new()
    home.write_text('{"spendingCap": 0.01}')  # in the lane of another project
    assert sup.settings["spendingCap"] is None
    ui = await Ui.open(sup)
    assert sup.settings["spendingCap"] == ui.of("state")[0]["settings"]["spendingCap"] == 0.01


async def test_a_python_that_is_not_there(start, home):  # noqa: F811
    sup = await start(python=["/no/such"])
    s = sup.new()
    await until(lambda: s.status == "failed")
    assert "/no/such" in s.report and '"Python of the agents" in /settings' in s.report


async def test_python_as_a_text(start, home, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "py").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n'), (tmp_path / "py").chmod(0o755)
    home.write_text('{"python": "~/py -X utf8"}')
    sup = await start(python=None)
    s = sup.new()
    await until(lambda: s.status == "idle")
    (tmp_path / "my env").mkdir()
    (tmp_path / "py").rename(tmp_path / "my env/py")
    assert box.argv("~/my env/py") == [str(tmp_path / "my env/py")]  # a path as it is
    (tmp_path / "py").symlink_to(sys.executable)
    assert box.python(
        SimpleNamespace(settings={"python": "~/py -X utf8"}, root=tmp_path / "p", user=tmp_path),
        SimpleNamespace(root=tmp_path / "p"),
    )[0] == [str(tmp_path / "py"), "-X", "utf8"]  # in the closed sandbox
    sup.save({"python": "py 'x"})
    s = sup.new("other")
    await until(
        lambda: s.status == "failed" and "cannot start: No closing quotation" in texts(s, "notice")[0]
    )


async def test_a_change_while_an_agent_starts(start, home):  # noqa: F811
    sup = await start()
    ui, s = await Ui.open(sup), sup.new()
    assert s.status == "starting"
    await asyncio.sleep(0)  # it has got its settings
    await ui.ask("set", settings={"shellCommandPrefix": "hello() { echo hi; }"})
    await until(lambda: s.status == "idle")
    ui.send("bash", text="hello")
    await until(
        lambda: any(b.get("state") == "done" and b["output"].strip() == "hi" for b in s.blocks.values())
    )


async def test_trust(start, home, tmp_path):  # noqa: F811
    (tmp_path / "project/.lane/settings.json").write_text(
        '{"contextFiles": false, "defaultProvider": "its", "defaultModel": "model"}'
    )
    sup = await start()
    s, other = sup.new(), sup.new("other", model="my/own")
    assert s.model is None
    sup.seen = "main"
    async with Run(sup) as (app, pilot):
        for word in "no", "Off":
            app.run_command(f"/trust {word}")
            await until(lambda: any("Usage: /trust" in n.message for n in app._notifications))
            app._notifications.clear()
        assert not config.trusted(tmp_path / "project")
        app.run_command("/trust")
        await until(lambda: config.trusted(tmp_path / "project") and not sup.settings["contextFiles"])
        await until(lambda: s.model and app.session["model"] == s.public()["model"])  # it had none
        assert "model" in s.model and "own" in other.model


async def test_a_list_that_changes_yours_stays_one(start, home, tmp_path):  # noqa: F811
    home.write_text('{"enabledModels": ["a/*"]}')
    its = tmp_path / "project/.lane/settings.json"
    its.write_text('{"enabledModels": ["+c/*"]}')
    config.trust(tmp_path / "project")
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.run_command("/settings")
        await until(lambda: "enter change" in seen(app))
        await pilot.press("tab")
        await until(lambda: "for this project" in seen(app) and "a/*, c/*" in seen(app))
        await pilot.press(*"ctrl+p", "enter", *", +d/*", "enter")
        await until(
            lambda: (
                config.read_json(its)["enabledModels"] == ["+c/*", "+d/*"] and "a/*, c/*, d/*" in seen(app)
            )
        )


@pytest.mark.parametrize("editor", ["~/bin/ed", " ", "vim 'x"])
async def test_the_editor(start, home, tmp_path, monkeypatch, editor):  # noqa: F811
    monkeypatch.setenv("HOME", str(tmp_path))
    ed = tmp_path / "bin/ed"
    ed.parent.mkdir()
    ed.write_text('#!/bin/sh\necho edited > "$1"\n'), ed.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(ed))
    home.write_text(json.dumps({"externalEditor": editor}))
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
        await pilot.press("ctrl+g")
        await until(
            lambda: (
                any("externalEditor in the settings" in n.message for n in app._notifications)
                if "'" in editor
                else "edited" in seen(app)
            )
        )


def test_an_empty_text_in_a_list():
    assert config.merge({"skills": ["a"]}, {"skills": [""]}) == {"skills": [""]} and config.merge(
        {"skills": ["a"]}, {"skills": ["+b"]}
    ) == {"skills": ["a", "b"]}


@pytest.mark.parametrize(
    "env, folder",
    [
        ({"LANE_HOME": "/a", "XDG_CONFIG_HOME": "/b"}, "/a"),
        ({"XDG_CONFIG_HOME": "/b"}, "/b/lane"),
        ({"HOME": "/c"}, "/c/.config/lane"),
    ],
)
def test_where_your_files_are(monkeypatch, env, folder):
    for k in ("LANE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert str(config.user_dir()) == folder


async def test_a_theme_that_is_gone(start, home):  # noqa: F811
    home.write_text('{"theme": "of-a-plugin"}')
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.run_command("/settings")
        await until(lambda: "of-a-plugin  there is no" in seen(app))


async def test_a_new_theme_counts_at_once_and_only_as_long_as_the_setting_stays(start, home):  # noqa: F811
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        ui = await Ui.open(sup)
        await ui.ask("set", settings={"theme": "nord"})
        await until(lambda: app.theme == "nord")
        app.theme = "dracula"  # for this window
        await ui.ask("set", settings={"maxAgents": 3})
        await until(lambda: app.settings.get("maxAgents") == 3)
        assert app.theme == "dracula"


def test_a_cloned_project_brings_nothing_into_the_interface_before_your_yes(tmp_path, monkeypatch):
    """Whatever it has for it, and whoever has started lane there, such as an editor, which asks nothing."""
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    root = tmp_path / "clone"
    plugin = root / ".lane/skills/x/ui/a.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("1 / 0")
    assert not config.load(root)[0]["projectPlugins"]
    config.trust(root)
    assert config.load(root)[0]["projectPlugins"]
    assert not config.load(root, {"trusted": False})[0]["projectPlugins"]


def test_conversations_are_only_for_you(tmp_path):
    config.sessions(tmp_path)
    assert (tmp_path / ".lane/s").stat().st_mode & 0o777 == 0o700


def test_a_worktree_is_trusted_as_its_repository_and_nothing_else_is(tmp_path, monkeypatch):
    """What came with an archive can say so of itself, but not in the .git of a repository that you trust."""
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    repo, its = tmp_path / "repo", tmp_path / "its"
    git = ["git", "-c", "user.name=a", "-c", "user.email=a@b", "-C", str(repo)]
    repo.mkdir()
    for args in (
        ["init", "-q"],
        ["commit", "-q", "--allow-empty", "-m", "x"],
        ["worktree", "add", "-q", str(its)],
    ):
        subprocess.run([*git, *args], check=True)
    config.trust(its, False)
    assert config.refused(its) and not config.known(its)
    config.trust(repo)
    assert config.known(its) and not config.refused(its)
    for where, back in (("worktrees/w", "../../.git"), ("sub/.git/worktrees/w", "../../../../.git")):
        evil = repo / where.replace("/", "-")
        (evil / where).mkdir(parents=True)
        (evil / ".git").write_text(f"gitdir: {where}\n")
        (evil / where / "gitdir").write_text(f"{back}\n")
        assert (evil / where / back).samefile(evil / ".git") and not config.known(evil)
