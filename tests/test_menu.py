"""The list above the message box: commands after /, files after @, Tab for whatever fits."""

import os
import random
import subprocess
import time
from pathlib import Path

import pytest
from test_agents_ui import add
from test_review_ui import burst, busy, seen, settle, typed, ui  # noqa: F401
from test_supervisor import start, until  # noqa: F401
from test_ui import Run, screen

from lane.ui import api
from lane.ui import menu as completion
from lane.ui.app import Prompt
from lane.ui.find import Names, marks
from lane.ui.menu import quoted

FILES = [
    "src/lane/ui/app.py",
    "src/lane/ui/api.py",
    "src/app/main.py",
    "docs/application.md",
    "tests/test_ui.py",
    "README.md",
]


@pytest.mark.parametrize(
    ("query", "best"),
    [
        ("app", "src/lane/ui/app.py"),
        ("uiapp", "src/lane/ui/app.py"),
        ("ui/app", "src/lane/ui/app.py"),
        ("app ui", "src/lane/ui/app.py"),
        ("srcmain", "src/app/main.py"),
        ("tstui", "tests/test_ui.py"),
        ("READ", "README.md"),
        ("dataclass", None),
        ("property", None),
    ],
)
def test_what_fits(query, best):
    assert next((FILES[i] for i in Names(FILES).best(query)), None) == best


def test_searching_stays_quick():
    names = Names(f"{'src/lane/aaaaaaaaaaaaaaa/' * (i % 5)}module{i}.py" for i in range(50_000))
    for query in ("a", "module", "aaaaaaaaaaaaaaab", "srcmodule7", "module499"):
        began = time.process_time()
        names.best(query)
        assert time.process_time() - began < 0.5 * busy()  # it takes about 0.01
    assert marks("src/App.py", ["app", "sr"]) == [(4, 7), (0, 2)]


def test_letter_by_letter_it_finds_the_same():
    """It goes on with what was left, also after you deleted something."""
    r = random.Random(3)
    parts = ["src", "lane", "core", "ui", "my_test", "utilities", "Model", "x"]
    names = ["/".join(r.choices(parts, k=r.randint(1, 5))) + f"/{r.choice(parts)}{i}.py" for i in range(2000)]
    kept = Names(names)
    for query in (
        "srcmodel",
        "lautil",
        "uitest19",
        "core ui x",
        "cormod7",
        "xyz",
        "srcm",
        "srcmo",
        "src/lane/mtest",
        "utx",
        "ut",
    ):
        for n in range(1, len(query) + 1):
            assert set(kept.best(query[:n], 2000)) == set(Names(names).best(query[:n], 2000)), query[:n]
            few, every = kept.best(query[:n]), Names(names).best(query[:n], 2000)
            assert len(few) == min(30, len(every)) and set(few) <= set(every)


def files(*what, **more):
    return completion.files(*what, **more)[0]


def make(root, *names):
    for i, n in enumerate(names):
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text("")
        os.utime(root / n, (1000 + i, 1000 + i))


def test_files_with_and_without_git(tmp_path):
    make(
        tmp_path,
        "a.py",
        "src/old.py",
        "src/new.py",
        ".github/ci.yml",
        "node_modules/x/y.js",
        "out/big.log",
        "bad\nname",
    )
    assert files(tmp_path)[:2] == ["out/big.log", "src/new.py"]
    assert not {"node_modules/x/", ".github/ci.yml", "bad\nname"} & set(files(tmp_path))
    assert files(tmp_path, True)[:3] == ["a.py", "node_modules/", "out/"]
    (tmp_path / ".gitignore").write_text("out/\nnode_modules/\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True)
    (tmp_path / "a.py").unlink()
    got = files(tmp_path)
    assert {"src/new.py", "src/", ".github/ci.yml"} <= set(got) and not {"a.py", "out/", "out/big.log"} & set(
        got
    )
    assert files(tmp_path / "out", True) == ["big.log"]  # you went into it, so you want to see it
    make(tmp_path, "src/a.log")
    (tmp_path / ".gitignore").write_text("out/\nnode_modules/\n*.log\n")
    assert files(tmp_path / "src", True) == [
        "new.py",
        "old.py",
        "a.log",
    ]  # also where git has others, but as the last
    (tmp_path / "link").symlink_to(tmp_path / "out")
    assert "link/" in files(tmp_path)
    (tmp_path / "src/link").symlink_to(tmp_path / "out")
    assert files(tmp_path / "src", True) == ["link/", "new.py", "old.py", "a.log"]  # git does not ignore it
    assert files(tmp_path / "gone") == []


def test_a_link_that_nobody_can_follow_hides_no_other_file(tmp_path):
    make(tmp_path, *"abcdef")
    (tmp_path / "loop").symlink_to("loop")
    assert {*files(tmp_path)} == {*"abcdef", "loop"}


def test_names_that_are_listed(tmp_path):
    names = [
        "a b.txt",
        "[red].py",
        "日本語.txt",
        "Screenshot at 3.00.00\u202fPM.png",
        "a\u00a0b.txt",
        "👩\u200d💻.md",
    ]
    make(tmp_path, *names, "txt\u202eexe.py", "two\u2028lines", os.fsdecode(b"bad\xff"))
    assert set(files(tmp_path)) == set(names)


async def test_commands(start):  # noqa: F811
    sup = await start({"main": ["ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        box, menu = app.query_one(Prompt), app.menu
        await pilot.press("slash")
        await until(lambda: menu.open)  # all of them
        assert (
            len(menu.rows) > 15
            and ("/model", "/model", "choose a model: /model [name], add ! to keep it as the default")
            in menu.rows
        )
        await pilot.press(*"mod")
        await until(lambda: [r[0] for r in menu.rows] == ["/model"])
        await pilot.press("tab")
        assert box.text == "/model " and not menu.open
        await typed(app, pilot, "ctrl+u", *"/hel", "enter")  # enter runs it, as in pi
        await until(lambda: type(app.screen).__name__ == "Help")
        assert box.text == ""
        await pilot.press("escape")
        await pilot.press("up")  # what comes back from the history opens no list, so up goes on
        await pilot.pause(0.05)
        assert box.text == "/help" and not menu.open
        await typed(app, pilot, "ctrl+u", *"/etc/hosts")
        menu.look()
        assert not menu.open
        app.commands = lambda: {"theme": "", "skill": "", "my-theme": "", "tidy": ""}
        for text, want in (("theme", ["/theme", "/my-theme"]), ("sk", ["/skill"]), ("ti", ["/tidy"])):
            await typed(app, pilot, "ctrl+u", "/", *text)
            menu.look()
            assert [r[0] for r in menu.rows] == want


async def test_files(start):  # noqa: F811
    sup = await start({"main": ["ok"] * 3})
    s = sup.new()
    root = Path(sup.root)
    make(
        root,
        "src/app/main.py",
        "src/app/menu.py",
        "tests/test_menu.py",
        "docs/my notes.md",
        "docs/my dir/x.md",
    )
    async with Run(sup) as (app, pilot):
        box, menu = app.query_one(Prompt), app.menu

        async def type_(*keys, shows=None):
            await typed(app, pilot, *("@" if k == "at" else k for k in keys))
            if shows:
                await until(lambda: menu.open and shows in [r[1] for r in menu.rows])

        await type_(*"see ", "at", shows="src/app/menu.py")
        assert "@main" not in [r[1] for r in menu.rows]  # you are there
        await type_(*"menu")
        await until(lambda: [r[1] for r in menu.rows] == ["src/app/menu.py", "tests/test_menu.py"])
        await type_("down", "tab")
        assert (
            box.text == "see tests/test_menu.py " and not menu.open
        )  # the @ is gone: this is what the agent reads
        await type_("at", *"appmain", shows="src/app/main.py")
        await type_("shift+tab")
        assert box.text == f"see tests/test_menu.py {root}/src/app/main.py "
        await type_("ctrl+u", "at", *"notes", "enter")
        assert box.text == "'docs/my notes.md' "
        # through folders
        await type_("ctrl+u", "at", *"src/", shows="src/app/")
        await type_("tab", shows="src/app/main.py")
        assert box.text == "@src/app/"
        await type_("enter")
        assert box.text == "src/app/main.py "
        await type_("ctrl+u", "at", *"docs/my", shows="docs/my dir/")
        while menu.row[1] != "docs/my dir/":
            await type_("down")
        await type_("tab", shows="docs/my dir/x.md")  # also with a space in its name
        await type_("x", "tab")
        assert box.text == "'docs/my dir/x.md' "
        make(root / "../outside", "far.txt")
        await type_("ctrl+u", "at", *"../outside/", shows="../outside/far.txt")
        await type_("shift+tab")
        assert box.text == f"{root.parent}/outside/far.txt "
        # in the middle of a message, and with the mouse
        box.text = "look at  and go on"
        box.move_cursor((0, 8))
        await type_("at", *"menu", shows="src/app/menu.py")
        await pilot.click(menu, offset=(5, 2))
        assert (
            box.text == "look at tests/test_menu.py and go on"
            and box.cursor_location == (0, 27)
            and app.typing
        )
        assert not [b for b in s.blocks.values() if b["kind"] == "user"]


async def test_an_at_sign_that_means_nothing(start):  # noqa: F811
    sup = await start({"main": ["ok"] * 5})
    s = sup.new()
    make(Path(sup.root), "example.py", "bob.py")
    async with Run(sup) as (app, pilot):
        menu = app.menu
        said = lambda: [b["text"] for b in s.blocks.values() if b["kind"] == "user"]
        await pilot.press("at")
        await until(lambda: menu.open)
        await typed(app, pilot, "ctrl+u", *"mail bob@example")
        menu.look()
        assert not menu.open  # inside a word it is an address
        await pilot.press("enter")
        await until(lambda: said() == ["mail bob@example"] and app.session["status"] == "idle")
        await typed(app, pilot, *"hi @bo")
        await until(lambda: menu.open)
        await pilot.press("escape")
        assert not menu.open and app.typing
        await pilot.press("b")
        menu.look()
        assert not menu.open  # it stays closed for this word
        await pilot.press("enter")
        await until(lambda: said()[1:] == ["hi @bob"] and app.session["status"] == "idle")
        await typed(app, pilot, *"@bob")
        await until(lambda: menu.open)  # but not for the next one, in the same place
        await typed(app, pilot, "ctrl+u", *">@bob")
        menu.look()
        assert not menu.open  # Python
        await pilot.press("ctrl+u")
        app.insert("cc @bob")
        menu.look()
        assert not menu.open  # pasted
        await pilot.press("enter")
        await until(lambda: said()[2:] == ["cc @bob"])


async def test_typing_does_not_wait_for_the_search(start, monkeypatch):  # noqa: F811
    from lane.ui import menu as module

    monkeypatch.setattr(module, "SLICE", 1e-9)  # one name at a time
    sup = await start({"main": ["ok"]})
    sup.new()
    make(Path(sup.root), *(f"some/folder{i}/file.py" for i in range(40)), "some/my_test/utilities.py")
    async with Run(sup) as (app, pilot):
        box, menu = app.query_one(Prompt), app.menu
        await until(lambda: menu.lists)
        looks = []
        monkeypatch.setattr(
            menu, "look", lambda *a, real=menu.look, **k: (looks.append(box.text), real(*a, **k))
        )
        await pilot.press("at", *"mtstutil")
        await until(lambda: menu.open and [r[1] for r in menu.rows] == ["some/my_test/utilities.py"])
        assert len(looks) > 40  # it came back again and again
        await until(lambda: not menu.waiting)  # and stopped when it was through
        assert box.text == "@mtstutil"


def test_only_what_is_on_screen_is_drawn():
    from lane.ui.choices import Choices, cut

    asked = []
    box = Choices(lambda row, chosen, width: asked.append((row, chosen)), range(1000))
    box.move(5), box.move(-9), box.move(10_000)
    assert box.row == 999 and not asked
    box.show([])
    box.move(1)
    assert box.row is None
    assert (
        cut("src/lane/ui/app.py", 9, end=True) == "…i/app.py"
        and cut("a long text", 6) == "a lon…"
        and cut("abc", 3) == "abc"
    )


async def test_dialogs_search_the_same_way(start):  # noqa: F811
    from lane.ui.choices import Choices

    sup = await start({"main": ["ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        picked = []

        async def pick(*a):
            picked.append(await app.pick(*a))

        app.run_worker(
            pick("Model", [(n, n) for n in ("one/glm-5", "two/kimi", "two/deepseek-flash", *"abcdefgh")])
        )
        await until(lambda: app.screen.query("Input"))
        await pilot.press(*"twofla")
        await until(lambda: len(app.screen.query_one(Choices).rows) == 1)
        box = app.screen.query_one(Choices)
        assert [app.screen.rows[i][1] for i in box.rows] == ["two/deepseek-flash"]
        await pilot.press("ctrl+u", *"two")
        await until(lambda: len(box.rows) == 2 and box.size.height == 2)
        chosen = lambda: [
            "".join(s.text for s in box.render_line(y) if s.style.reverse).rstrip() for y in range(2)
        ]
        assert chosen() == ["two/kimi", ""] and box.render_line(0).cell_length == box.size.width
        await pilot.press("down")
        assert chosen() == ["", "two/deepseek-flash"]
        await pilot.press("enter")
        await until(lambda: picked == ["two/deepseek-flash"])


def test_tables_and_logs_come_first(tmp_path):
    make(tmp_path, "runs/a/metrics.jsonl", "runs/a/train.LOG", "src/b.py", "node_modules/x/package.json")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / ".gitignore").write_text("runs/\nnode_modules/\n")
    assert [n for n in files(tmp_path) if "runs" in n] == []
    assert files(tmp_path, data=True) == [
        "runs/a/train.LOG",
        "runs/a/metrics.jsonl",
        ".gitignore",
        "src/b.py",
        "src/",
    ]


async def test_show_lists_files(start):  # noqa: F811
    sup = await start({"main": ["ok"] * 3})
    sup.new()
    root = Path(sup.root)
    make(root, "src/app.py", "runs/old results.json", "runs/new.json", "runs/new.json.bak")
    (root / "runs/old results.json").write_text('[{"step": 1, "loss": 0.5}]')
    (root / "runs/new.json").write_text('[{"step": 2, "loss": 0.25}]')
    async with Run(sup) as (app, pilot):
        box, menu = app.query_one(Prompt), app.menu

        async def lists(*names):
            await until(lambda: menu.open and [r[1] for r in menu.rows][: len(names)] == list(names))

        await typed(app, pilot, *"/show", "enter")  # alone it asks for the file
        await until(lambda: box.text == "/show " and menu.open and "src/app.py" in [r[1] for r in menu.rows])
        assert {r[1] for r in menu.rows[:2]} == {
            "runs/old results.json",
            "runs/new.json",
        } and "run" in menu.title
        await typed(app, pilot, *"old res")  # the rest is one path, also with a space
        await lists("runs/old results.json")
        await pilot.press("tab")
        assert box.text == "/show runs/old results.json" and not menu.open
        await pilot.press("enter")
        await until(
            lambda: (
                any(
                    t.b["pane"] == "runs/old results.json" and "0.5" in str(t.b)
                    for t in app.pane.tiles.values()
                )
                and "0.5" not in screen(app)
            )
        )
        await typed(app, pilot, *"/show run")
        await until(lambda: menu.open and "runs/" in [r[1] for r in menu.rows])
        while menu.row[1] != "runs/":
            await pilot.press("down")
        await pilot.press("enter")  # into the folder
        assert box.text == "/show runs/"
        await typed(
            app, pilot, "ctrl+u", *"/show runs/new.json.bak"
        )  # a file with just this name comes before all that fit
        await lists("runs/new.json.bak")
        await typed(app, pilot, "ctrl+u", *"/show src/ap.py", "escape", "enter")
        await until(lambda: "there is no file src/ap.py" in screen(app))
        assert not any(t.b["pane"] == "src/ap.py" for t in app.pane.tiles.values())
        await typed(app, pilot, *"/show later.csv", "enter")  # a table may still come
        await until(lambda: any(t.b["pane"] == "later.csv" for t in app.pane.tiles.values()))


async def test_what_mcp_can_do(start):  # noqa: F811
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        await pilot.press(*"/mcp re", "tab")
        await until(lambda: app.query_one(Prompt).text.rstrip() == "/mcp reconnect")


async def types(app, pilot, text):
    await typed(app, pilot, "ctrl+u", *("ctrl+j" if c == "\n" else c for c in text))
    app.menu.look()


@pytest.mark.parametrize(
    ("text", "at", "key", "want"),
    [
        ("/thinkng high", 6, "i", "/thinking high"),
        ("/model", 4, "left", "/model"),
        ("fix it", 0, "/", "/help fix it"),
        ("/thinkng", 6, "i", "/thinking"),
    ],
)
async def test_a_command_corrected_inside_its_name(ui, text, at, key, want):  # noqa: F811
    fake, app, pilot = await ui()
    ran, app.run_command = [], lambda line, *_: ran.append(line)
    app.commands = lambda: {"help": "", "model": "", "thinking": ""}
    box = app.query_one(Prompt)
    box.text = text
    box.move_cursor((0, at))
    await pilot.press(key)
    app.menu.look(tab=key == "left")
    if box.text != "/model ":
        await pilot.press("enter")
    assert ran == [want] or box.text.strip() == want


async def test_enter_does_not_run_what_only_resembles_your_word(ui):  # noqa: F811
    fake, app, pilot = await ui()
    ran, app.run_command = [], lambda line, *_: ran.append(line)
    app.commands = lambda: {"restart": "", "team:distill": "", "model": ""}
    box = app.query_one(Prompt)
    for text, chosen, runs in (
        ("/start", "/restart", False),
        ("/mdel", "/model", False),
        ("/rest", "/restart", True),
        ("/dist", "/team:distill", True),
        ("/team:d", "/team:distill", True),
    ):
        ran.clear()
        box.clear()
        await pilot.press(*("slash" if c == "/" else "colon" if c == ":" else c for c in text))
        await until(lambda: app.menu.open)
        assert ("enter[/b] run" in app.menu.title) == runs
        await pilot.press("enter")
        await settle(pilot, 1)
        assert (ran == [chosen]) if runs else (not ran and box.text == chosen + " "), text


async def test_going_through_a_text_opens_no_list(ui):  # noqa: F811
    add(ui.fake, "tests", "working")
    fake, app, pilot = await ui()
    make(fake.root, "tests/dataclasses_test.py")
    box = app.query_one(Prompt)
    await types(app, pilot, "@tests be quick\nthen")
    for key in ("up", "left"):
        await pilot.press(key)
        await settle(pilot, 1)
        assert box.cursor_location[0] == 0 and not app.menu.open
    fake.send("ui.set", session="main", name="commands:main", value={"distill": ""})  # new commands neither
    await until(lambda: "distill" in app.commands())
    await settle(pilot, 1)
    assert not app.menu.open
    await pilot.press("enter")
    await until(lambda: [(m["session"], m["text"]) for m in fake.of("user")] == [("tests", "be quick\nthen")])


async def test_show_offers_the_tiles_that_there_are(ui):  # noqa: F811
    make(ui.fake.root, "c.csv", "abc.csv")
    fake, app, pilot = await ui()
    fake.block(kind="say", md="LOSS", id="p1", pane="c", closed=True)
    await until(lambda: app.pinned["main"])
    await typed(app, pilot, *"/show c")
    await until(lambda: app.menu.open and "c.csv" in [r[1] for r in app.menu.rows])
    assert "c " in seen(app) and app.menu.row == ("c", "c", "closed")
    await pilot.press("enter")
    await until(lambda: "LOSS" in seen(app))
    assert fake.of("show")[0]["path"] == "c"


async def test_the_names_of_agents_at_the_beginning(ui):  # noqa: F811
    make(ui.fake.root, "parse.py")
    add(ui.fake, "parser", "working", tags=["fix"])
    fake, app, pilot = await ui()
    names = lambda: [r[1] for r in app.menu.rows]
    await typed(app, pilot, *"@pa")
    await until(lambda: names() == ["parser", "parse.py"] and "working" in seen(app))
    await pilot.press("tab")
    await typed(app, pilot, *"@fi", "tab", *"look at @pa")
    await until(lambda: names() == ["parse.py"])
    assert app.query_one(Prompt).text == "@parser @#fix look at @pa"


async def test_what_tab_completes(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(
        fake.root,
        "gpt.md",
        "high.md",
        "@types/index.ts",
        "odd;name.log",
        *(f"runs/run-{i:03}/log.txt" for i in range(45)),
    )
    box, menu = app.query_one(Prompt), app.menu
    for text in ("/model gp", "/login hi"):  # a file is never meant here
        await types(app, pilot, text)
        await pilot.press("tab")
        await settle(pilot, 1)
        assert box.text == text and not menu.open
    await types(app, pilot, "/etc")
    await pilot.press("tab")
    await until(lambda: menu.open or box.text.startswith("/etc/"))
    await types(app, pilot, "@runs/")
    await until(lambda: menu.open)
    burst(app, *["down"] * 44)
    await pilot.pause()
    assert menu.row[1] == "runs/run-044/"
    await types(app, pilot, "@types")
    await until(lambda: menu.open and menu.row[1] == "@types/")  # a folder, no agent
    await pilot.press("tab")
    await until(lambda: box.text == "@@types/")
    for text, want in (
        ("!ls @odd", "!ls 'odd;name.log' "),
        ("see @odd", "see odd;name.log "),
    ):  # quotes only for the shell
        await types(app, pilot, text)
        await until(lambda: menu.open and menu.row[1] == "odd;name.log")
        await pilot.press("tab")
        assert box.text == want
    app.insert("a pasted text")
    await pilot.press("ctrl+u", "g", "tab")
    await settle(pilot, 1)
    await typed(app, pilot, "ctrl+u", *"gpt")
    await settle(pilot, 1)
    assert not menu.open  # tab was for what you have deleted


@pytest.mark.parametrize(
    ("typed", "then", "want"),
    [
        ('>print(open("@top', '").read())', '>print(open("top.txt").read())'),
        ('!cat "@top', '"', '!cat "top.txt"'),
        ("look at @top", "and", "look at top.txt and"),
        ("see docs/my notes/me", "", "see 'docs/my notes/meeting one.md' "),
        ("see 'docs/my notes/me", "'", "see 'docs/my notes/meeting one.md'"),
        ("!cat docs/my\\ notes/me", "", "!cat 'docs/my notes/meeting one.md' "),
        ("see re\u0301sume\u0301", "", "see re\u0301sume\u0301.md "),
        ("see @résumé", "", "see re\u0301sume\u0301.md "),
        ("!cat @-dash", "", "!cat ./-dash.txt "),
        ('>open("to', '")', '>open("top.txt")'),
        (">f(x, f'docs/my notes/me", "')", ">f(x, f'docs/my notes/meeting one.md')"),
    ],
)
async def test_a_completed_path_can_be_used_as_it_is(ui, typed, then, want):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "top.txt", "docs/my notes/meeting one.md", "re\u0301sume\u0301.md", "-dash.txt")
    box = app.query_one(Prompt)
    app.insert(typed)
    await pilot.press("tab")
    await until(lambda: box.text != typed)
    await settle(pilot, 1)
    app.insert(then)
    assert box.text == want


async def test_no_space_before_a_comma(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "top.txt")
    box = app.query_one(Prompt)
    box.text = "see @top, then"
    box.move_cursor((0, 8))
    await pilot.press("tab")
    await until(lambda: box.text == "see top.txt, then")


async def test_the_list_is_of_the_folder_as_it_is_now(ui, monkeypatch):  # noqa: F811
    """Also if reading it takes a while: what you press meanwhile waits for it."""
    fake, app, pilot = await ui()
    box, files = app.query_one(Prompt), completion.files
    make(fake.root, "notes_three.md")
    await types(app, pilot, "@notes")
    await until(lambda: app.menu.open)
    monkeypatch.setattr(completion, "files", lambda *a: time.sleep(0.2) or files(*a))
    (fake.root / "notes_three.md").rename(fake.root / "notes_four.md")
    await pilot.press("ctrl+u", *"see notes", "tab", "enter")
    await until(lambda: fake.of("user"))
    assert fake.of("user")[-1]["text"] == "see notes_four.md"
    make(fake.root, "other.csv")
    await pilot.press(*"see @othe", "enter", *"now", "enter")
    await until(lambda: len(fake.of("user")) == 2)
    assert fake.of("user")[-1]["text"] == "see other.csv now"
    make(fake.root, "notes_five.md")
    await pilot.press(*"see notes", "tab")
    await until(lambda: app.menu.open)
    assert box.text == "see notes" and {r[1] for r in app.menu.rows} == {"notes_four.md", "notes_five.md"}


async def test_paths_of_the_shell_begin_where_it_is(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "docs/plan.md", ".lane/s/main/cwd")
    (fake.root / ".lane/s/main/cwd").write_text(f"{fake.root}/docs\n")
    box = app.query_one(Prompt)
    for line, want in (("!cat @pla", "!cat plan.md "), ("cat @pla", "cat docs/plan.md ")):
        await types(app, pilot, line)
        await pilot.press("tab")
        assert box.text == want


async def test_it_says_that_not_all_was_searched(ui, monkeypatch):  # noqa: F811
    monkeypatch.setattr(completion, "MOST", 5)
    make(ui.fake.root, *(f"run/{i}" for i in range(9)), "zz/deep/down/needle.csv")
    fake, app, pilot = await ui()
    await types(app, pilot, "see @needle")
    await until(lambda: "only the nearest 5 files were searched" in seen(app))
    await pilot.press("enter")  # there is nothing to choose
    await until(lambda: fake.of("user"))


async def test_show_after_a_correction_and_in_quotes(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "results/run1.json", "results/run2.json", "my notes/a.md")
    await types(app, pilot, "/show run1")
    await pilot.press("tab")
    assert app.query_one(Prompt).text == "/show results/run1.json" and not app.menu.open
    await pilot.press(*["backspace"] * 9, "2")
    await until(lambda: app.menu.open and [r[1] for r in app.menu.rows] == ["results/run2.json"])
    for text in ("/show 'my notes/a.md'", '/show "results/run1.json"', "/show my notes/a.md"):
        app.submit(text)
    await until(lambda: len(fake.of("show")) == 3)
    assert [m["path"] for m in fake.of("show")] == ["my notes/a.md", "results/run1.json", "my notes/a.md"]


@pytest.mark.parametrize(
    ("path", "word", "shell"),
    [
        ("a.py", "a.py", True),
        ("d/it's;$x.txt", "'d/it'\"'\"'s;$x.txt'", True),
        ("app/(group)/[id].tsx", "app/(group)/[id].tsx", False),
        ("~/My Papers/a b.pdf", "~/'My Papers/a b.pdf'", False),
        ("ünï.md", "ünï.md", True),
    ],
)
def test_paths_in_quotes(path, word, shell):
    assert quoted(path, shell) == word


async def test_commands_that_come_while_you_type(ui):  # noqa: F811
    """As in the first second, before the agent's process has told which it has."""
    fake, app, pilot = await ui()
    await types(app, pilot, "/skill d")
    assert not app.menu.open
    fake.send(
        "ui.set",
        session="main",
        name="words:main",
        value={"skill": {"distill": {"takes": "your task", "help": "Read past sessions"}}},
    )
    await until(lambda: app.menu.open and app.menu.row[0] == "distill")


async def test_help_of_several_lines(ui):  # noqa: F811
    fake, app, pilot = await ui()

    @api.command("aaa")
    def aaa(args):
        """Watch the jobs.

        /aaa NAME shows one of them.
        """

    try:
        assert app.commands()["aaa"] == "Watch the jobs."
    finally:
        api.commands.drop(lambda c: c["name"] == "aaa")


async def test_keys_after_a_long_line_was_pasted(ui):  # noqa: F811
    fake, app, pilot = await ui()
    app.insert('{"id":1,"loss":0.14285714285714285},' * 1000)
    began = time.process_time()
    await pilot.press("space", *"why")
    assert time.process_time() - began < 1.5  # it was 15 s; with 8 the interface is started again


async def test_wide_names_keep_their_end(ui):  # noqa: F811
    fake, app, pilot = await ui((60, 24))
    make(fake.root, "データ/" + "日本語" * 12 + "/end.py")
    await types(app, pilot, "@end")
    await until(lambda: "end.py" in seen(app))


async def test_a_path_completed_inside_of_it(ui, tmp_path):  # noqa: F811
    """What stood behind the cursor is a part of it, not another word."""
    fake, app, pilot = await ui()
    (Path(app.root) / "src").mkdir(exist_ok=True)
    (Path(app.root) / "src/app.py").write_text("")
    box = app.query_one(Prompt)
    box.text = "@src/ap.py now"
    box.move_cursor((0, 7))
    await pilot.press("p")
    await until(lambda: app.menu.open)
    await pilot.press("tab")
    assert box.text.endswith("app.py now") and box.text.count(".py") == 1


async def test_what_follows_a_command(ui):  # noqa: F811
    """Each command says itself what can follow it; one that says nothing takes files."""
    fake, app, pilot = await ui()
    fake.add("second")
    make(fake.root, "second.txt", "offer.txt")
    fake.send("session", session=fake.sessions["second"])
    await until(lambda: "second" in app.sessions)

    @api.command(
        "deploy", "", words=lambda before: {"now": "", "later": ""} if not before else {"please": ""}
    )
    def deploy(args):
        pass

    for text, want in (
        ("/close se", "/close second "),
        ("/trust of", "/trust off "),
        ("/deploy la", "/deploy later "),
        ("/deploy now pl", "/deploy now please "),
        ("/btw offer", "/btw offer.txt "),
    ):
        await pilot.press("ctrl+u")
        await types(app, pilot, text)
        await pilot.press("tab")
        await until(lambda want=want: app.query_one(Prompt).text == want)


async def test_a_server_does_not_take_a_command_of_lane(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.send(
        "ui.set",
        session="main",
        name="words:main",
        value={"mcp": {"standup": {"takes": "", "help": "What changed"}}},
    )
    fake.send(
        "ui.set", session="main", name="commands:main", value={"mcp": "prompts of the MCP server: standup"}
    )
    await until(lambda: "mcp" in app.state.get("words:main", {}))
    await pilot.press(*"/mcp", "enter")
    await until(lambda: type(app.screen).__name__ == "Servers")
