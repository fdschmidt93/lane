"""The list above the message box: commands after /, files after @, Tab for whatever fits."""

import json
import os
import random
import subprocess
import time
from pathlib import Path

from test_agents_ui import add
from test_review_ui import burst, busy, seen, settle, typed, ui  # noqa: F401
from test_supervisor import until

from lane.ui import api
from lane.ui import menu as completion
from lane.ui.app import Prompt
from lane.ui.find import Names
from lane.ui.menu import quoted

FILES = [
    "src/lane/ui/app.py",
    "src/lane/ui/api.py",
    "src/app/main.py",
    "docs/application.md",
    "tests/test_ui.py",
    "README.md",
]


def test_what_fits():
    for query, best in (
        ("app", "src/lane/ui/app.py"),
        ("uiapp", "src/lane/ui/app.py"),
        ("app ui", "src/lane/ui/app.py"),
        ("srcmain", "src/app/main.py"),
        ("tstui", "tests/test_ui.py"),
        ("READ", "README.md"),
        ("dataclass", None),
    ):
        assert next((FILES[i] for i in Names(FILES).best(query)), None) == best, query


def test_searching_stays_quick():
    names = Names(f"{'src/lane/aaaaaaaaaaaaaaa/' * (i % 5)}module{i}.py" for i in range(50_000))
    for query in ("a", "module", "aaaaaaaaaaaaaaab", "srcmodule7", "module499"):
        began = time.process_time()
        names.best(query)
        assert time.process_time() - began < 0.5 * busy()  # it takes about 0.01


def test_letter_by_letter_it_finds_the_same():
    """It goes on with what was left, also after you deleted something."""
    r = random.Random(3)
    parts = ["src", "lane", "core", "ui", "my_test", "utilities", "Model", "x"]
    names = ["/".join(r.choices(parts, k=r.randint(1, 5))) + f"/{r.choice(parts)}{i}.py" for i in range(2000)]
    kept = Names(names)
    for query in (
        "srcmodel",
        "core ui x",
        "cormod7",
        "xyz",
        "src/lane/mtest",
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
    (tmp_path / "loop").symlink_to("loop")  # nobody can follow it, and it hides no other file
    assert {"loop", "src/new.py"} <= set(files(tmp_path))
    (tmp_path / "src/link").symlink_to(tmp_path / "out")
    assert files(tmp_path / "src", True) == ["link/", "new.py", "old.py", "a.log"]  # git does not ignore it
    assert files(tmp_path / "gone") == []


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


async def test_commands(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box, menu = app.query_one(Prompt), app.menu
    await pilot.press("slash")
    await until(lambda: menu.open and len(menu.rows) > 15)  # all of them
    await pilot.press(*"mod")
    await until(lambda: [r[0] for r in menu.rows] == ["/model"])
    await pilot.press("tab")
    assert box.text == "/model " and not menu.open
    await typed(app, pilot, "ctrl+u", *"/hel", "enter")  # enter runs it, as in pi
    await until(lambda: type(app.screen).__name__ == "Help")
    assert box.text == ""
    await pilot.press("escape")
    await pilot.press("up")  # what comes back from the history opens no list, so up goes on
    await settle(pilot, 1)
    assert box.text == "/help" and not menu.open
    await types(app, pilot, "/etc/hosts")
    assert not menu.open


async def test_files(ui):  # noqa: F811
    fake, app, pilot = await ui()
    root = Path(app.root)
    make(
        root,
        "src/app/main.py",
        "src/app/menu.py",
        "tests/test_menu.py",
        "docs/my notes.md",
        "docs/my dir/x.md",
        "../outside/far.txt",
    )
    box, menu = app.query_one(Prompt), app.menu

    async def type_(*keys, shows=None):
        await typed(app, pilot, *("@" if k == "at" else k for k in keys))
        if shows:
            await until(lambda: menu.open and shows in [r[1] for r in menu.rows])

    await type_(*"see ", "at", *"menu")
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
    await type_("ctrl+u", "at", *"../outside/", shows="../outside/far.txt")
    await type_("shift+tab")
    assert box.text == f"{root.parent}/outside/far.txt "
    # in the middle of a message, and with the mouse
    box.text = "look at  and go on"
    box.move_cursor((0, 8))
    await type_("at", *"menu", shows="src/app/menu.py")
    await pilot.click(menu, offset=(5, 2))
    assert box.text == "look at tests/test_menu.py and go on" and box.cursor_location == (0, 27)
    assert app.typing and not fake.of("user")


async def test_an_at_sign_that_means_nothing(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "example.py", "bob.py")
    menu, said = app.menu, lambda: [m["text"] for m in fake.of("user")]
    await pilot.press("at")
    await until(lambda: menu.open)
    await types(app, pilot, "mail bob@example")
    assert not menu.open  # inside a word it is an address
    await pilot.press("enter")
    await until(lambda: said() == ["mail bob@example"])
    await typed(app, pilot, *"hi @bo")
    await until(lambda: menu.open)
    await pilot.press("escape")
    assert not menu.open and app.typing
    await pilot.press("b")
    menu.look()
    assert not menu.open  # it stays closed for this word
    await pilot.press("enter")
    await until(lambda: said()[1:] == ["hi @bob"])
    await typed(app, pilot, *"@bob")
    await until(lambda: menu.open)  # but not for the next one, in the same place
    await types(app, pilot, ">@bob")
    assert not menu.open  # Python
    await pilot.press("ctrl+u")
    app.insert("cc @bob")
    menu.look()
    assert not menu.open  # pasted
    await pilot.press("enter")
    await until(lambda: said()[2:] == ["cc @bob"])


async def test_typing_does_not_wait_for_the_search(ui, monkeypatch):  # noqa: F811
    monkeypatch.setattr(completion, "SLICE", 1e-9)  # one name at a time
    make(ui.fake.root, *(f"some/folder{i}/file.py" for i in range(40)), "some/my_test/utilities.py")
    fake, app, pilot = await ui()
    menu = app.menu
    await until(lambda: menu.lists)
    looks = []
    monkeypatch.setattr(menu, "look", lambda *a, look=menu.look: (looks.append(1), look(*a)))
    await typed(app, pilot, *"@mtstutil")
    await until(lambda: menu.open and [r[1] for r in menu.rows] == ["some/my_test/utilities.py"])
    assert len(looks) > 40  # in between it lets others have their turn
    await until(lambda: not menu.waiting)  # and stopped when it was through
    assert app.query_one(Prompt).text == "@mtstutil"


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


async def test_what_show_offers(ui):  # noqa: F811
    """Tables and logs first, and the tiles that there are. What follows it is one path, also with a space."""
    make(
        ui.fake.root,
        "src/app.py",
        "runs/old results.json",
        "runs/new.json",
        "runs/new.json.bak",
        "my notes/a.md",
    )
    fake, app, pilot = await ui()
    box, menu = app.query_one(Prompt), app.menu
    offered = lambda: [r[1] for r in menu.rows] if menu.open else []
    await typed(app, pilot, *"/show", "enter")  # alone it asks for the file
    await until(lambda: box.text == "/show " and "src/app.py" in offered())
    assert {*offered()[:2]} == {"runs/old results.json", "runs/new.json"}
    await typed(app, pilot, *"old res")
    await until(lambda: offered()[:1] == ["runs/old results.json"])
    await pilot.press("tab")
    assert box.text == "/show runs/old results.json" and not menu.open
    await typed(app, pilot, *["backspace"] * 16, *"new")  # another one after all
    await until(lambda: "runs/new.json" in offered())
    await types(app, pilot, "/show runs/new.json.bak")  # a file with just this name comes before all that fit
    await until(lambda: offered()[:1] == ["runs/new.json.bak"])
    await pilot.press("ctrl+u")
    for text in "/show 'my notes/a.md'", '/show "runs/new.json"', "/show my notes/a.md":
        app.submit(text)
    await until(lambda: len(fake.of("show")) == 3)
    assert [m["path"] for m in fake.of("show")] == ["my notes/a.md", "runs/new.json", "my notes/a.md"]
    make(fake.root, "c.csv", "abc.csv")
    fake.block(kind="say", md="LOSS", id="p1", pane="c", closed=True)
    await until(lambda: app.pinned["main"])
    await typed(app, pilot, *"/show c")
    await until(lambda: "c.csv" in offered())
    assert menu.row == ("c", "c", "closed")
    await pilot.press("enter")
    await until(lambda: "LOSS" in seen(app))
    assert fake.of("show")[-1]["path"] == "c"


async def types(app, pilot, text):
    await typed(app, pilot, "ctrl+u", *("ctrl+j" if c == "\n" else c for c in text))
    app.menu.look()


async def test_a_command_corrected_inside_its_name(ui):  # noqa: F811
    fake, app, pilot = await ui()
    ran, app.run_command = [], lambda line, *_: ran.append(line)
    app.commands = lambda: {"help": "", "model": "", "thinking": ""}
    box = app.query_one(Prompt)
    for text, at, key in ("/thinkng high", 6, "i"), ("fix it", 0, "/"):
        box.text = text
        box.move_cursor((0, at))
        await pilot.press(key)
        app.menu.look()
        await pilot.press("enter")
    assert ran == ["/thinking high", "/help fix it"]


async def test_enter_does_not_run_what_only_resembles_your_word(ui):  # noqa: F811
    fake, app, pilot = await ui()
    ran, app.run_command = [], lambda line, *_: ran.append(line)
    app.commands = lambda: {"restart": "", "team:distill": "", "model": ""}
    box = app.query_one(Prompt)
    for text, chosen, runs in (
        ("/start", "/restart", False),
        ("/rest", "/restart", True),
        ("/team:d", "/team:distill", True),
    ):
        ran.clear()
        box.clear()
        await pilot.press(*("slash" if c == "/" else "colon" if c == ":" else c for c in text))
        await until(lambda: app.menu.open)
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
    await until(lambda: [r[1] for r in menu.rows][:45] == [f"runs/run-{i:03}/" for i in range(45)])  # all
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


COMPLETED = [  # what you typed, what you type after it, and what stands there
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
]


async def test_a_completed_path_can_be_used_as_it_is(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(
        fake.root,
        "top.txt",
        "docs/my notes/meeting one.md",
        "re\u0301sume\u0301.md",
        "-dash.txt",
        "src/app.py",
    )
    box = app.query_one(Prompt)
    for text, then, want in COMPLETED:
        box.clear()
        app.insert(text)
        await pilot.press("tab")
        await until(lambda text=text: box.text != text)
        await settle(pilot, 1)
        app.insert(then)
        assert box.text == want
    box.text = "see @top, then"
    box.move_cursor((0, 8))
    await pilot.press("tab")
    await until(lambda: box.text == "see top.txt, then")
    box.text = "@src/ap.py now"  # what stands behind the cursor is a part of it, not another word
    box.move_cursor((0, 7))
    await pilot.press("p")
    await until(lambda: app.menu.open)
    await pilot.press("tab")
    assert box.text == "src/app.py now"


async def test_paths_of_the_shell_begin_where_it_is(ui):  # noqa: F811
    fake, app, pilot = await ui()
    make(fake.root, "docs/plan.md", ".lane/s/main/shell.json")
    (fake.root / ".lane/s/main/shell.json").write_text(json.dumps({"bash": f"{fake.root}/docs"}))
    box = app.query_one(Prompt)
    for line, want in (("!cat @pla", "!cat plan.md "), ("cat @pla", "cat docs/plan.md ")):
        await types(app, pilot, line)
        await pilot.press("tab")
        assert box.text == want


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


async def test_it_says_that_not_all_was_searched(ui, monkeypatch):  # noqa: F811
    monkeypatch.setattr(completion, "MOST", 5)
    make(ui.fake.root, *(f"run/{i}" for i in range(9)), "zz/deep/down/needle.csv")
    fake, app, pilot = await ui()
    await types(app, pilot, "see @needle")
    await until(lambda: "only the nearest 5 files were searched" in seen(app))
    await pilot.press("enter")  # there is nothing to choose
    await until(lambda: fake.of("user"))


def test_paths_in_quotes():
    assert quoted("d/it's;$x.txt", shell=True) == "'d/it'\"'\"'s;$x.txt'"
    assert quoted("app/(group)/[id].tsx", shell=False) == "app/(group)/[id].tsx"
    assert quoted("~/My Papers/a b.pdf", shell=False) == "~/'My Papers/a b.pdf'"


async def test_keys_after_a_long_line_was_pasted(ui):  # noqa: F811
    fake, app, pilot = await ui()
    app.insert('{"id":1,"loss":0.14285714285714285},' * 1000)
    began = time.process_time()
    await pilot.press("space", *"why")
    assert time.process_time() - began < 5  # it was 15 s; with 8 the interface is started again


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
