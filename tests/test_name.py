"""/name: a conversation or an agent gets another name while it runs, and that holds everywhere."""

import asyncio
import io
import json
import os
import shutil

import pytest
from conftest import reply
from test_agents_ui import dock
from test_history import rows, sent, talk
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_team import after
from test_ui import Prompt, Run, panel, say, screen

from lane.core import past
from lane.core import supervisor as sv
from lane.ui.pane import Tile

SAID = "[You are now {}, as the user has given you another name"
WAIT = "import os, time\nwhile not os.path.exists('go'): time.sleep(0.02)\n"


def the_folder(sup):
    """{folder: what is called so} of the conversations on disk."""
    return {d.name: past.called(d) for d in (sup.home / "s").iterdir() if d.is_dir()}


async def run(ui, s, code):
    """What a cell of the user prints in the session."""
    n = len([b for b in s.blocks.values() if b["kind"] == "tool"])
    ui.send("python", session=s.name, text=code, quiet=True)
    cells = lambda: [b for b in s.blocks.values() if b["kind"] == "tool"]
    await until(lambda: len(cells()) > n and cells()[-1]["state"] != "running")
    return cells()[-1]["output"].strip()


async def test_it_costs_nothing(start):  # noqa: F811
    """While it works: the same process and variables, the turn goes on, and what the model was sent before is sent again as it was."""
    log = []

    def step(out):
        return lambda body: log.append([m["content"] for m in body["messages"]]) or out

    sup = await start(
        {
            "main": [step({"python": f"x = 7\n{WAIT}print(x)"})],
            "docs": [step("done"), step("yes"), step("no")],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: s.busy and any(b.get("state") == "running" and b["kind"] == "tool" for b in s.blocks.values())
    )
    pid = s.proc.pid
    assert (await ui.ask("name", session="main", name="docs"))["name"] == "docs"
    assert [*sup.sessions] == ["docs"] and s.busy
    (sup.root / "go").touch()
    await until(lambda: "done" in texts(s) and s.status == "idle")
    await talk_plain(ui, s, "you?", "yes")
    assert s.proc.pid == pid and await run(ui, s, "print(me.name, x, me.model is not None)") == "docs 7 True"
    await talk_plain(ui, s, "again", "no")
    assert log[-1][: len(log[0])] == log[0] and log[-1][: len(log[1])] == log[1]
    assert str(log[-1]).count(SAID.format("docs")) == 1
    assert not [b for b in texts(s, "notice") if "restart" in b]


async def talk_plain(ui, s, text, answer):
    ui.send("user", session=s.name, text=text)
    await until(lambda: texts(s)[-1:] == [answer] and s.status == "idle")


async def test_its_agents_and_the_one_that_started_it(start):  # noqa: F811
    log = []
    sup = await start(
        {
            "main": [{"python": "a = agent('look', name='kid')"}, "started", "I see", "and that"],
            "top": [sent(log)] * 9,
            "kid": [{"python": f"b = agent('deep', name='low'); {WAIT}"}],
            "tests": ["fine", "fine again", "and again"],
            "low": ["low is through"] * 3,
        }
    )
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: "low" in sup.sessions and sup.sessions["low"].status == "done" and main.status == "idle"
    )
    kid, low = sup.sessions["kid"], sup.sessions["low"]
    await ui.ask("name", session="kid", name="tests")
    await ui.ask("name", session="main", name="top")
    assert (kid.parent, low.parent) == ("top", "tests") and [*sup.sessions] == ["top", "tests", "low"]
    assert (
        await run(
            ui,
            main,
            "print(a.name, me.agents['tests'] is a, 'kid' in me.agents, [x.name for x in me.agents])",
        )
        == "tests True False ['tests']"
    )
    assert (
        await run(ui, low, "print(me.parent.name)") == "tests"
        and await run(ui, kid, "print(me.name, me.parent.name)") == "tests top"
    )
    assert [b["name"] for b in main.blocks.values() if b["kind"] == "agent"] == ["tests"]
    (sup.root / "go").touch()
    await until(
        lambda: any("[agent tests done]\nfine" in x for m in log for x in m) and main.status == "idle"
    )
    assert str(log[-1]).count("[your agent kid is called tests now]") == 1 and "[agent kid" not in str(
        log[-1]
    )
    n = len(log)
    await run(ui, main, "a.tell('once more')")
    await until(lambda: len(log) > n and main.status == "idle")
    assert str(log[-1]).count("[agent tests done]") == 2 and kid.report == "fine again"
    n = len(log)
    await run(ui, main, "from lane.live.agents import tell; tell('tests', 'now you')")
    await until(lambda: len(log) > n and main.status == "idle")


async def test_one_that_somebody_waits_for(start):  # noqa: F811
    """Also an agent that has not begun, or sleeps, and an object that belongs to one that did not start it."""
    sup = await start(
        {
            "main": [{"python": "a = agent('look', name='kid'); print('got', a.wait())"}, "ok"],
            "tests": [{"python": WAIT}, "found it"],
            "kid": [{"python": WAIT}],
        }
    )
    main, ui = sup.new(), await Ui.open(sup)
    other = sup.new("other")
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].busy and other.status == "idle")
    kid = sup.sessions["kid"]
    await run(ui, other, "k = me.agents['kid']")
    await ui.ask("name", session="kid", name="tests")
    (sup.root / "go").touch()
    await until(lambda: "ok" in texts(main) and main.status == "idle")
    assert (
        "got found it" in str(rows(main, "messages.jsonl"))
        and str(rows(main, "messages.jsonl")).count("found it") == 1
    )  # not told once more
    assert await run(ui, other, "print(k.name, k.tell('and?'))") == "tests sent"
    await until(lambda: kid.status == "done")
    await sup.end(kid, "asleep")
    await ui.ask("name", session="tests", name="third")
    sup.fake_model = answers(log := [])
    await run(ui, main, "a.tell('wake up')")
    await until(lambda: any(SAID.format("third") in str(x) for x in log))
    assert await run(ui, kid, "print(me.name)") == "third" and "wake up" in str(log)


def answers(log):
    async def model(s, body, emit):
        log.append([m["content"] for m in body["messages"]])
        emit("text", "ok")
        return reply("ok")

    return model


async def test_a_report_that_waits(start):  # noqa: F811
    """Those of a team wait for each other. It is read once, under the new name."""
    log, begun = [], asyncio.Event()
    sup = await start(
        {
            "main": [
                {"python": "agent('look', name='kid'); agent('look', name='slow')"},
                "started",
                sent(log),
                sent(log),
            ],
            "kid": [after(begun, "the first")],
            "slow": [{"python": WAIT}, "the second"],
        }
    )
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(main) and main.status == "idle")
    begun.set()
    await until(
        lambda: (
            "slow" in sup.sessions
            and sup.sessions["slow"].busy
            and sup.sessions["kid"].status == "done"
            and main.status == "idle"
        )
    )
    assert not log
    await ui.ask("name", session="kid", name="tests")
    (sup.root / "go").touch()
    await until(lambda: "the second" in str(log) and main.status == "idle")
    assert (
        len(log) == 1
        and str(log).count("the first") == 1
        and "[agent tests done]\nthe first" in log[0][-1]
        and "[agent kid" not in str(log)
    )
    await until(lambda: not main.pending)
    assert json.loads((main.dir / "unread.json").read_text()) == []


async def test_names_that_cannot_be_had(start):  # noqa: F811
    sup = await start({"old": ["hm"]})
    s, ui = sup.new(), await Ui.open(sup)
    sup.new("other"), sup.new("old"), sup.new("Größe")
    await talk_plain(ui, sup.sessions["old"], "hello", "hm")
    await ui.ask("end", session="old")
    before = the_folder(sup)
    for name, why in {
        "old": "history",
        "other": "taken",
        "all": "all of them",
        "User": "means you",
        "???": "no name",
        "  ": "no name",
        "main": "already",
    }.items():
        assert why in (await ui.ask("name", session="main", name=name))["error"], name
        assert s.name == "main" and the_folder(sup) == before, name
    # a lane that was only opened leaves a folder, but nobody needs its name
    await ui.ask("end", session="main")
    assert (await ui.ask("name", session="Grosse", name="main"))["name"] == "main"
    assert (await ui.ask("name", session="main", name="Maß 1"))["name"] == "Mass-1"  # letters as with /new


async def test_not_what_a_program_or_an_editor_has_open(start):  # noqa: F811
    sup = await start()
    ui, editor, program = await Ui.open(sup), await Ui.open(sup), await Ui.open(sup)
    editor.send("hello", kind="acp")
    (
        await editor.ask("new", name="chat"),
        await program.ask("new", name="run", own=True),
        await ui.ask("new", name="both"),
    )
    await editor.ask("open", session="both")
    for name, what in ("chat", "an editor"), ("both", "an editor"), ("run", "a program"):
        assert what in (await ui.ask("name", session=name, name="docs"))["error"] and name in sup.sessions
    await editor.ask("open", session="both", open=False)
    assert (await ui.ask("name", session="both", name="docs"))["name"] == "docs"


async def test_what_runs_and_what_is_asked(start):  # noqa: F811
    """A job, a question and a rule go on; the job is told under its own name, and the answer arrives."""
    log = []
    sup = await start(
        {
            "main": [{"python": "from lane.api import ask; print('chose', ask('which one?', ['a', 'b']))"}],
            "docs": [sent(log)] * 5,
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    await run(ui, s, "j = bg(bash, 'until [ -e go ]; do sleep 0.05; done; echo $LIB', name='build')")
    ui.send("user", text="go")
    await until(lambda: sup.asks and s.jobs)
    ask = next(iter(sup.asks.values()))
    await ui.ask("name", session="main", name="docs")
    assert ask["session"] == "docs" and (await Ui.open(sup)).of("state")[0]["asks"][0]["session"] == "docs"
    await ui.ask("answer", id=ask["id"], answer="b")
    await until(lambda: log and "chose b" in str(log[-1]))
    (sup.root / "go").touch()
    await until(lambda: "build finished" in str(log[-1]) and s.status == "idle")
    assert str(s.dir / "lib") in str(log[-1]) and "stopped" not in str(log[-1])
    sup.restart(s)
    await until(lambda: s.python and s.status == "idle" and "restarted" in str(texts(s, "notice")))
    assert await run(ui, s, "print(me.name)") == "docs"
    await talk(ui, s, "well")
    assert str([m for m in rows(s, "messages.jsonl") if m["role"] == "user"]).count(SAID.format("docs")) == 1


async def test_twice_and_back(start):  # noqa: F811
    """It hears of the last name only, and of none if it has the one again that it knows. That counts also where you go back to before it."""
    log = []
    sup = await start({n: [sent(log)] * 5 for n in ("main", "docs", "notes")})
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    for name in "docs", "notes", "main":
        await ui.ask("name", session=s.name, name=name)
    assert the_folder(sup) == {"main": "main"}
    await talk(ui, s, "two")
    assert "You are now" not in str(log[-1])
    for name in "docs", "notes":
        await ui.ask("name", session=s.name, name=name)
    assert the_folder(sup) == {"main": "notes"}
    await talk(ui, s, "three")
    assert "now docs" not in str(log[-1]) and str(log[-1]).count(SAID.format("notes")) == 1
    answer = next(b["id"] for b in s.blocks.values() if b.get("md") == "re: two")
    await ui.ask("back", session="notes", block=answer)
    await talk(ui, s, "four")
    assert "re: two" in log[-1] and "three" not in str(log[-1])
    assert await run(ui, s, "print('You are notes, an agent' in me.messages[0]['content'])") == "True"
    await ui.ask("name", session="notes", name="main")
    await talk(ui, s, "five")
    assert str(log[-1]).count(SAID.format("main")) == 1
    assert (await ui.ask("new", name="docs"))["name"] == "docs"  # that is free again
    ui.send("user", session="docs", text="you")
    await until(lambda: "re: you" in texts(sup.sessions["docs"]))


async def test_lane_c(start, tmp_path):  # noqa: F811
    """It has the new name, and what it cost, showed and drew is there; the folder is the one in which it began."""
    log = []
    scripts = lambda: {n: [sent(log)] * 9 for n in ("main", "docs", "notes")} | {"kid": ["yes"]}
    sup = await start(scripts())
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "one")
    sup._book(s, {"input": 5, "output": 5, "cost": 0.25}, None)
    await run(ui, s, "show('# first', 'plan')\na = agent('look', name='kid')")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done" and s.status == "idle")
    await ui.ask("name", session="main", name="docs")
    await ui.ask("name", session="kid", name="tests")
    await run(ui, s, "show('# second', 'plan')")
    assert [b["md"] for b in s.blocks.values() if b.get("pane")] == ["# second"]
    s.blocks["pic"] = {
        "id": "main-1.1-99",
        "kind": "picture",
        "path": str(s.dir / "images/abc.png"),
        "title": "",
        "width": 1,
        "height": 1,
        "md": "",
    }
    sup.write(s, "blocks.jsonl", s.blocks["pic"])
    (s.dir / "images").mkdir(exist_ok=True), (s.dir / "images/abc.png").write_bytes(b"x")
    assert the_folder(sup) == {"main": "docs", "kid": "tests"}
    assert [(c["name"], c["agent"], c["open"]) for c in sup.history()] == [
        ("docs", False, True),
        ("tests", True, True),
    ]
    await sup.close()

    sup = await start(scripts())
    assert sup.reopen() == "docs" and [*sup.sessions] == ["docs", "tests"]
    s, ui = sup.sessions["docs"], await Ui.open(sup)
    assert (s.earlier["cost"], s.dir.name, sup.sessions["tests"].parent) == (
        0.25,
        "main",
        "docs",
    ) and "re: one" in texts(s)
    assert next(b for b in s.blocks.values() if b["kind"] == "picture")["path"] == str(
        sup.home / "s/main/images/abc.png"
    )
    assert sup._with_pictures(
        {"input": ["image"]},
        {"messages": [{"role": "user", "content": "x", "images": ["s/main/images/abc.png"]}]},
    )["messages"][0]["images"]
    await run(ui, s, "show('# third', 'plan')")
    assert [b["md"] for b in s.blocks.values() if b.get("pane")] == ["# third"]
    ui.send("show", session="docs", path="plan")
    await talk(ui, s, "two")
    assert SAID.format("docs") in str(log[-1])
    assert await run(ui, s, "print(me.folder.name, me.agents['tests'].report)") == "main yes"
    await talk(ui, s, "three")
    await sup.close()
    sup = await start(scripts())  # it is said once
    sup.reopen()
    s, ui = sup.sessions["docs"], await Ui.open(sup)
    await talk(ui, s, "four")
    told = str([x for x in log[-1] if not x.startswith("re: ")])  # not what the model repeats
    assert told.count("You are now docs") == 1
    assert (await ui.ask("new"))["name"] == "main"  # that is free
    assert the_folder(sup) == {"main": "docs", "kid": "tests", "main-2": "main"}


async def test_closed_and_opened_again_in_the_same_lane(start):  # noqa: F811
    log = []
    sup = await start({n: [sent(log)] * 5 for n in ("main", "docs", "other")})
    s, ui = sup.new(), await Ui.open(sup)
    sup.new("other")
    await talk(ui, s, "one")
    await ui.ask("name", session="main", name="docs")
    assert (await ui.ask("name", session="other", name="main"))["name"] == "main"
    got = await ui.ask("fork", session="docs")
    assert got["name"] == "docs-2"
    await until(
        lambda: (
            sup.sessions["docs-2"].status == "idle"
            and "a copy of 'docs'" in str(rows(sup.sessions["docs-2"], "messages.jsonl"))
        )
    )
    await ui.ask("end", session="docs")
    assert the_folder(sup) == {"main": "docs", "docs-2": "docs-2", "other": "main"}
    assert (await ui.ask("new", name="docs", resume=True))["name"] == "docs"
    s = sup.sessions["docs"]
    await talk(ui, s, "two")
    assert "re: one" in str(log[-1])


# -- kill -9 --------------------------------------------------------------------------------------------------------


def each_step(monkeypatch, folder, to, do):
    """Copies of a folder as it was before and after each change of it that do() makes: what kill -9 would have left."""
    copies, busy = [], []

    def keep():
        if not busy:  # to copy it changes files, too
            busy.append(1)
            shutil.copytree(folder, new := to / str(len(copies)), symlinks=True)
            copies.append(new), busy.clear()

    def watched(f):
        def g(*a, **kw):
            keep()
            try:
                return f(*a, **kw)
            finally:
                keep()

        return g

    with monkeypatch.context() as m:
        for name in "rename", "replace", "unlink", "write":
            m.setattr(os, name, watched(getattr(os, name)))
        m.setattr(io, "open", watched(io.open))  # of Path.write_text(), which empties a file first
        do()
    keep()
    return copies


def next_lane(root, monkeypatch):
    """The conversations after `lane -c`: {name: (the agent that started it, its texts)}. No process runs."""
    monkeypatch.setattr(sv.Supervisor, "launch", lambda self, s, **kw: None)
    sup = sv.Supervisor(root, {}, ask_model=print)
    sup.reopen()
    for s in sup.sessions.values():
        os.close(s.lock)
    return sup, {
        s.name: (s.parent, [*filter(None, texts(s))], s.earlier["cost"]) for s in sup.sessions.values()
    }


async def test_lane_is_killed_at_any_step(start, monkeypatch, tmp_path):  # noqa: F811
    """It has the old name or the new one, but one, with all that belongs to it."""
    sup = await start({"main": [{"python": "agent('look', name='kid')"}, "one", "two"], "kid": ["looked"]})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(
        lambda: (
            "kid" in sup.sessions
            and sup.sessions["kid"].status == "done"
            and main.status == "idle"
            and "two" in texts(main)
        )
    )
    kid, steps = sup.sessions["kid"], []
    sup._book(main, {"output": 1, "cost": 0.5}, None), sup._book(kid, {"output": 1, "cost": 0.25}, None)
    for n, (s, new) in enumerate([(main, "docs"), (main, "notes"), (main, "main"), (kid, "tests")]):
        old = (main.name, kid.name)
        killed = each_step(
            monkeypatch, sup.root, tmp_path / f"killed{n}", lambda s=s, new=new: sup.rename(s, new)
        )
        steps.append((old, (main.name, kid.name), killed))
    await sup.close()
    for old, new, killed in steps:
        seen = set()
        assert len(killed) > 5
        for root in killed:
            lane, got = next_lane(root, monkeypatch)
            up, below = names = tuple(sorted(got, key=lambda n: got[n][0] is not None))
            seen.add(names)
            assert names in (old, new)
            assert got == {up: (None, ["one", "two"], 0.5), below: (up, ["looked"], 0.25)}, names
            assert the_folder(lane) == {"main": up, "kid": below}
            assert [(c["name"], c["agent"]) for c in lane.history()] == sorted([(up, False), (below, True)])
        assert new in seen


async def test_one_that_another_lane_has_open_keeps_its_folder(start):  # noqa: F811
    sup = await start({"main": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk_plain(ui, s, "hi", "ok")
    await ui.ask("name", session="main", name="docs")
    beside = sv.Supervisor(sup.root, {}, ask_model=print, private=True)
    with pytest.raises(RuntimeError, match="open in another program"):
        beside.new("docs", resume=True)
    assert [c["name"] for c in beside.history()] == ["docs"]


async def test_a_new_one_of_the_first_name(start):  # noqa: F811
    """Each keeps what is its own, also when lane ends, one is deleted, and the other gets the name back."""
    sup = await start({"main": ["first", "second"]})
    ui = await Ui.open(sup)
    await talk_plain(ui, sup.new(), "one", "first")
    await ui.ask("name", session="main", name="docs")
    await ui.ask("new", name="main")
    await talk_plain(ui, sup.sessions["main"], "two", "second")
    await sup.close()
    sup = await start({"main": ["hm"], "docs": ["hm"]})
    sup.reopen()
    said = lambda n: [b["text"] for b in sup.sessions[n].blocks.values() if b["kind"] == "user"]
    assert (said("main"), said("docs")) == (["two"], ["one"])
    await sup.delete("main")
    assert "main" not in [c["name"] for c in sup.history()]
    sup.rename(sup.sessions["docs"], "main")
    assert said("main") == ["one"] and the_folder(sup)["main"] == "main"


async def test_what_an_older_lane_left(start):  # noqa: F811
    """It gave the folder another name, and a link led there as long as it was open: lane was killed then."""
    sup = await start({"main": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk_plain(ui, s, "hi", "ok")
    await sup.close()
    there = sup.home / "s"
    (there / "docs").symlink_to("main")
    (there / "open.json").write_text('{"open": ["docs"], "last": "docs"}')
    sup = await start({"docs": ["yes"]})
    assert sup.reopen() == "docs" and the_folder(sup) == {"main": "docs"}
    assert "ok" in texts(sup.sessions["docs"])
    await talk_plain(ui := await Ui.open(sup), sup.sessions["docs"], "you?", "yes")


# -- the interface --------------------------------------------------------------------------------------------------


async def test_in_the_interface(start):  # noqa: F811
    log = []
    sup = await start({n: [sent(log)] * 9 for n in ("main", "docs", "side")})
    s = sup.new()
    sup.new("side")
    async with Run(sup) as (app, pilot):
        said = lambda: str([n.message for n in app._notifications])
        await app.show_session("main")
        await say(app, pilot, "hello")
        await until(lambda: "re: hello" in screen(app))
        (sup.root / "todo.md").write_text("write tests")
        app.send("python", text="show('# the plan', 'plan'); show('todo.md', 'todo')", quiet=True)
        await until(lambda: len(app.base.query(Tile)) == 2)
        tile = next(t for t in app.base.query(Tile) if t.b["pane"] == "plan")
        app.query_one(Prompt).text = "half a thought"
        await app.show_session("side")
        await say(app, pilot, "/name main docs")
        await until(
            lambda: "main is called docs now" in said() and "docs" in dock(app) and "main" not in dock(app)
        )
        assert (
            [*app.sessions] == ["docs", "side"]
            and app.current == "side"
            and "main" not in app.blocks
            and app.drafts["docs"][0] == "half a thought"
        )
        await say(app, pilot, "@docs and you?")
        await until(lambda: "re: and you?" in texts(s))
        await say(app, pilot, "/agents docs")
        await until(lambda: app.current == "docs" and "re: and you?" in screen(app))
        assert app.query_one(Prompt).text == "half a thought" and app.before("docs") == "side"
        app.send("python", text="show('# another plan', 'plan')", quiet=True)
        await until(lambda: "another" in str([b.get("md") for b in app.pinned["docs"].values()]))
        await pilot.pause(0.3)
        assert sorted(t.b["pane"] for t in app.pane.tiles.values()) == ["plan", "todo"] and tile.is_attached
        assert not any(t.over for t in app.pane.tiles.values())  # it is still followed
        for line, why in (
            ("/name", "Usage: /name"),
            ("/name main x", "no agent main"),
            ("/name side", "side is taken"),
            ("/name a b c", "or /name agent"),
        ):
            await say(app, pilot, line)
            await until(lambda: why in said())
        app.query_one(Prompt).text = "/name si"
        app.query_one(Prompt).move_cursor((0, 8))
        await pilot.press("tab")
        await until(lambda: app.query_one(Prompt).text == "/name side ")
        await say(app, pilot, "/close docs")
        await until(lambda: [*app.sessions] == ["side"] and app.current == "side")
        await say(app, pilot, "/history --all")
        await until(lambda: "docs" in str([r["name"] for r in getattr(app.screen, "hits", ())]))
        assert "main" not in str([r["name"] for r in app.screen.hits])
    await until(lambda: the_folder(sup) == {"main": "docs", "side": "side"})


async def test_another_window_gives_the_name(start):  # noqa: F811
    """What this one shows and has of it stays: what is written to it, the question, where the agents stand."""
    sup = await start(
        {
            "main": [
                {"python": "from lane.api import ask; agent('look', name='kid', tags='x'); ask('which?')"}
            ],
            "docs": ["fine"],
            "kid": [{"bash": "sleep 30"}],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "which?" in panel(app) and "kid" in app.sessions)
        await app.show_session("kid")
        app.query_one(Prompt).text = "to the kid"
        await ui.ask("name", session="main", name="docs")
        await ui.ask("name", session="kid", name="tests")
        await until(lambda: app.current == "tests" and "docs" in dock(app) and "main" not in dock(app))
        assert (
            app.query_one(Prompt).text == "to the kid"
            and "docs" in app.query_one(Prompt).path
            and app.session["parent"] == "docs"
        )
        app.query_one(Prompt).text = ""
        await pilot.press("left")
        await until(lambda: app.current == "docs" and "which?" in panel(app) and "tests" in screen(app))
        assert "kid" not in screen(app).replace("name='kid'", "") and not {"main", "kid"} & {*app.drafts}
        await pilot.pause(0.6)
        await say(app, pilot, "that one")
        await until(lambda: "fine" in texts(s))
        assert "that one" in str(rows(s, "messages.jsonl"))


async def test_a_window_that_was_away(start):  # noqa: F811
    """Its connection was lost when the name changed: what it shows and what is written there is of the same conversation."""
    sup = await start({"main": ["hello"], "docs": ["ok"]})
    s, other = sup.new(), await Ui.open(sup)
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "hi")
        await until(lambda: "hello" in screen(app) and app.session["status"] == "idle")
        app.query_one(Prompt).text = "half"
        next(c for c in sup.clients if c.shows == "main").close()
        sup.rename(s, "docs")
        other.send("user", session="main", text="for you")  # and one that has not heard of it yet
        await until(lambda: app.current == "docs" and app.session)
        await until(lambda: "hello" in screen(app) and "for you" in screen(app))
        assert app.query_one(Prompt).text == "half" and not app.drafts
        await until(lambda: "ok" in texts(s))


async def test_what_is_kept(start):  # noqa: F811
    """What it shares with the interface, the commands of its own, and what is open."""
    sup = await start({"main": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    await talk_plain(ui, s, "hi", "ok")
    ui.send("shows", session="main")
    await run(
        ui,
        s,
        "from lane.api import command, ui; ui.set('todo', 'write')\n@command('greet')\ndef greet(args): return f'hello from {me.name}'",
    )
    await until(lambda: "greet" in sup.ui.get("main:commands:main", ()))
    await ui.ask("name", session="main", name="docs")
    assert json.loads((sup.home / "s/open.json").read_text()) == {"open": ["main"], "last": "main"}
    assert (
        sup.ui["docs:todo"] == "write"
        and not [k for k in sup.ui if "main" in k]
        and sup.on_screen() == "docs"
        and "greet" in sup.ui["docs:commands:docs"]
    )
    await run(ui, s, "from lane.api import command\n@command('bye')\ndef bye(args): pass")
    await until(lambda: {"greet", "bye"} <= {*sup.ui["docs:commands:docs"]})
    ui.send("command", session="docs", line="/greet")
    await until(lambda: "hello from docs" in texts(s, "notice"))


@pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
async def test_in_a_sandbox(start):  # noqa: F811
    """What is mounted there stays: its folder, and what agents and copies made afterwards read of it."""
    sup = await start(
        {
            "docs": ["one", {"python": "a = agent('look', name='kid')\nprint(a.wait())"}, "two"],
            "kid": ["the kid has looked"],
        },
        sandbox="closed",
    )
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle", 60)
    await ui.ask("name", session="main", name="docs")
    code = "(me.folder / 'lib/mine.py').write_text('x = 5'); import mine; print(me.name, mine.x)"
    assert await run(ui, s, code) == "docs 5"
    await talk_plain(ui, s, "hello", "one")
    await talk_plain(ui, s, "go", "two")
    assert "the kid has looked" in str(rows(s, "messages.jsonl"))
    assert await run(ui, sup.sessions["kid"], "import mine; print(mine.x)") == "5"
    copy = sup.sessions[(await ui.ask("fork", session="docs"))["name"]]
    await until(lambda: copy.status == "idle" and copy.begun, 30)
    assert await run(ui, copy, "import mine; print(me.name, mine.x)") == "docs-2 5"
    sup.restart(s)
    await until(lambda: "restarted" in str(texts(s, "notice")) and s.status == "idle", 30)
    assert await run(ui, s, "import mine; print(me.name, mine.x)") == "docs 5"


async def answered(ui, s, text, answer):
    ui.send("user", text=text)
    await until(lambda: answer in texts(s) and s.status == "idle")


async def test_what_was_shortened_away_goes_with_a_conversation_into_its_new_name_and_its_copies(start):  # noqa: F811
    big = {"python": "print('y' * 9000)"}
    scripts = lambda: {
        "main": [big, "one", big, "two", "NOTES", "three", "four"],
        "twin": [{"python": "h = str(me.history); print('first words' in h, 'second' in h)"}, "done"],
    }
    sup = await start(scripts(), compaction={"keepRecentTokens": 300})
    s, ui = sup.new(), await Ui.open(sup)
    await answered(ui, s, "the first words", "one")
    await answered(ui, s, "second", "two")
    ui.send("command", line="/compact")
    await until(lambda: any("shortened:" in str(b.get("text")) for b in s.blocks.values()))
    await ui.ask("name", session="main", name="docs")
    await sup.close()

    sup = await start({"docs": [{"python": "a = agent('look', name='twin', fork=me)"}, "four"], **scripts()})
    sup.reopen()
    s, ui = sup.sessions["docs"], await Ui.open(sup)
    ui.send("user", session="docs", text="go")
    await until(lambda: "four" in texts(s))
    await until(lambda: "done" in texts(sup.sessions["twin"]))
    assert "True True" in str(sup.sessions["twin"].blocks)
