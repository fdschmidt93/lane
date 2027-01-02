"""Looking into subagents and steering them, with real sessions, and with scripted ones where there are many."""

import asyncio
import os
import re
import time
from pathlib import Path

import pytest
from test_review_ui import Fake, burst, framed, put, seen, settle, ui  # noqa: F401
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run, say, screen
from textual.events import Key

from lane.ui.app import Dock, Prompt

SPAWN = {
    "python": "a = agent('review the login code', name='review')\nb = agent('check the database', name='db')"
}


@pytest.fixture
def at_once(monkeypatch):
    """A question takes your keys as soon as it is there."""
    monkeypatch.setattr("lane.ui.app.SEEN", 0)


def job(name, title, path, **kw):
    return {
        "name": name,
        "kind": "shell",
        "title": title,
        "since": time.time(),
        "path": path,
        "ended": None,
        "how": None,
        **kw,
    }


def log(s):
    return (s.dir / "messages.jsonl").read_text()


async def click(app, pilot, where, word):
    """Click on a word, as a person would."""
    await pilot.pause(0.2)  # rows that have just come move the others
    for w in app.base.query(where):
        for y in range(w.size.height):
            line = "".join(s.text for s in w.render_line(y))
            if word in line:
                edge = w.content_offset
                assert await pilot.click(w, offset=(edge.x + line.index(word) + 1, edge.y + y))
                await pilot.pause()
                return
    raise AssertionError(f"no {word!r} in {where}")


def dock(app):
    w = app.base.query_one("#dock")
    return "\n".join(w.render_line(y).text for y in range(w.size.height)) if w.display else ""


WAIT = "until [ -e go ]; do sleep 0.05; done"  # for a file that the test makes


async def select(app, pilot, id):
    """Go to a row of the list."""
    box = app.query_one(Dock)
    await pilot.press(*[] if box.open else ["down"], "home")
    for _ in box.rows:
        if box.at[1] == id:
            return
        await pilot.press("down")
    raise AssertionError([r["id"] for r in box.rows])


def told(app):
    return [n.message for n in app._notifications]


async def twice(app, pilot, line):
    """What is about several agents asks first."""
    await say(app, pilot, line)
    await until(lambda: any("enter again" in x for x in told(app)))
    await pilot.pause(0.15)
    await pilot.press("enter")


def written(fake):
    return sorted((m["session"], m["text"]) for m in fake.of("user"))


async def test_click_into_an_agent_steer_it_and_go_back(start):  # noqa: F811
    slow = {"bash": f"{WAIT}; echo found it"}
    sup = await start(
        {
            "main": [SPAWN, "both started", "thanks", "thanks"],
            "review": [slow, "the login is fine"],
            "db": [{"bash": "sleep 30"}, "db ok"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        assert dock(app) == ""
        await say(app, pilot, "go")
        await until(lambda: "review" in dock(app) and "db" in dock(app))
        assert len(dock(app).splitlines()) == 1 and "sleep" not in dock(app)  # one quiet line
        app.query_one(Prompt).text = "half a thought"
        await pilot.press("down")
        await until(
            lambda: "[ -e go ]" in dock(app) and "sleep 30" in dock(app) and "enter open" in dock(app)
        )
        await pilot.press("down", "enter")
        await until(lambda: app.current == "review")
        assert "main: review the login code" in screen(app)
        assert app.query_one(Prompt).text == "" and "review" in str(app.query_one(Prompt).placeholder)
        await say(app, pilot, "look at sessions too")
        await until(lambda: "arrives with its next step" in screen(app))
        (sup.root / "go").touch()
        await until(lambda: "the login is fine" in screen(app))
        assert "arrives with" not in screen(app)
        assert '"content": "look at sessions too"' in log(sup.sessions["review"])
        await until(lambda: app.query_one(Dock).outer_size.height == 1)  # it is closed
        assert app.typing
        await pilot.press("left")
        await until(lambda: app.current == "main")
        assert app.query_one(Prompt).text == "half a thought"
        await until(lambda: any(p.op == "agent" for p in main.pending) and main.heard == main.told)
        assert "the login is fine" not in log(main)  # db was started with it and still works
        await say(app, pilot, "how far are they?")
        await until(lambda: "the login is fine" in log(main))
        assert "the user wrote to your agent review: look at sessions too" in log(main)
        await click(app, pilot, ".agent", "db")
        await until(lambda: app.current == "db")


async def test_pause_steer_and_stop(start):  # noqa: F811
    """The one that has started it waits on, also if the paused one gets a new process."""
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(25)"}, "main done"],
            "kid": [{"bash": "sleep 40"}, "changed my way"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await pilot.press("down")
        await until(lambda: "sleep 40" in dock(app))
        await app.show_session("kid")
        await pilot.press("escape")
        kid = sup.sessions["kid"]
        await until(lambda: app.session["status"] == "paused")
        kid.proc.kill()
        await until(lambda: len(kid.starts) == 2 and kid.status != "starting")
        await asyncio.sleep(0.5)
        assert kid.status == "paused" and main.status == "working" and "main done" not in texts(main)
        await say(app, pilot, "do it another way")
        await until(lambda: "changed my way" in screen(app))
        await until(lambda: "main done" in texts(main))
        assert "changed my way" in log(main)


async def test_stop_for_good_tells_the_parent(start):  # noqa: F811
    sup = await start(
        {
            "main": [SPAWN, "waiting", "ok1", "ok2"],
            "review": [{"bash": "sleep 40"}, "I am back"],
            "db": [{"bash": "sleep 41"}],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        works = {"review": "sleep 40", "db": "sleep 41"}
        begun = lambda n: sup.sessions[n].begun and works[n] in log(sup.sessions[n])
        await until(lambda: "waiting" in texts(main) and all(map(begun, works)))
        await say(app, pilot, "/stop review")
        await until(lambda: app.sessions["review"]["status"] == "stopped")
        await asyncio.sleep(0.4)
        assert app.sessions["db"]["status"] == "working"
        assert "ok1" not in texts(main)  # you have stopped it, so that starts nothing
        await say(app, pilot, "go on without it")
        await until(lambda: "ok1" in texts(main) and "stopped by the user" in log(main))
        await say(app, pilot, "/stop all")
        await until(lambda: app.sessions["db"]["status"] == "stopped" and app.sessions["main"]["rests"])
        assert "ok2" not in texts(main)
        await say(app, pilot, "@review are you there")  # brings it back, and its report counts again
        await until(lambda: "I am back" in log(main))
        assert "are you there" in log(sup.sessions["review"])


async def test_every_agent_is_a_full_agent(start):  # noqa: F811
    """What works on yours works on one that another agent started, also after it has ended. What you do there does not wake who has started it."""
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(20)"}, "main done", "later"],
            "kid": [{"python": "secret = 41"}, "first", "after restart"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "main done" in texts(main))
        kid = sup.sessions["kid"]
        await app.show_session("kid")
        await say(app, pilot, ">secret + 1")
        await until(lambda: "42" in screen(app))
        await sup.end(kid, "asleep")
        await say(app, pilot, "!echo back$((1+1))")
        await until(lambda: "back2" in screen(app))
        await say(app, pilot, "/restart")
        await until(lambda: "session restarted" in screen(app) and kid.status == "done")  # it has reported
        await say(app, pilot, "hello again")
        await until(lambda: "after restart" in screen(app) and kid.status == "done")
        await asyncio.sleep(0.5)
        assert log(kid).count("from main") + log(kid).count('"x"') == 1  # its task ran once
        assert "later" not in texts(main) and "after restart" not in log(main)
        await say(app, pilot, "@main what did it say?")
        await until(lambda: "later" in texts(main))
        assert "after restart" in log(main)  # it knows, without having been woken


async def test_a_paused_conversation_says_so_until_you_write(start):  # noqa: F811
    """Also in a new process. A command of yours that starts something wakes it, as that is what you want."""
    plugin = "from lane.api import bash, bg, command\n@command('again')\ndef again(args): bg(bash, 'echo the second', name='second')"
    code = f"(me.folder / 'plugins').mkdir(exist_ok=True)\n(me.folder / 'plugins/again.py').write_text({plugin!r})\na = bg(bash, 'until [ -e go ]; do sleep 0.05; done', name='first')"
    sup = await start({"main": [{"python": code}, "I wait", "it woke me", "and by you"]})
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "main waits for first" in seen(app))
        await say(app, pilot, "/pause main")
        await until(lambda: "main paused" in seen(app))
        (sup.root / "go").touch()
        await until(lambda: "✓ first" in dock(app))
        await say(app, pilot, "/restart")
        await until(lambda: len(main.starts) == 2 and main.status == "paused")
        assert "it woke me" not in texts(main)
        await say(app, pilot, "/again")
        await until(lambda: "it woke me" in texts(main) and main.status == "idle")
        await say(app, pilot, "go on")
        await until(lambda: "and by you" in texts(main))


async def test_jobs_open_and_stop(start):  # noqa: F811
    """The output of one opens in the place of the conversation and follows, until you close it. What has ended stays with how it ended, until the agent
    hears from you."""
    code = f"a = bg(bash, 'echo started; {WAIT}; echo further; sleep 50', name='train')\nb = bg(bash, 'echo 1 failed; exit 3', name='tests')\nc = bg(bash, 'echo quietly')\nc.wait()"
    sup = await start({"main": [{"python": code}, "ok", "ok", "ok", "ok"]})
    sup.new()
    beside = lambda: seen(app).partition("job train")[2].partition("/command")[0]  # above the message box
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "exit 3" in dock(app) and "started" in dock(app))
        # the agent has waited for that one itself
        assert dock(app).index("tests") < dock(app).index("train") and "quietly" not in dock(app)
        await select(app, pilot, ("main", "train"))
        assert "[ -e go ]" in dock(app)
        await pilot.press("enter")
        await until(lambda: "started" in beside() and app.focused is app.pane.large)
        await pilot.press("delete")
        await until(lambda: "job train" not in seen(app))
        await select(app, pilot, ("main", "train"))
        await pilot.press("enter")
        await until(lambda: "started" in beside() and app.focused is app.pane.large)
        assert "pane" not in dock(app)  # it is in the list of jobs already
        await pilot.press("escape")
        await until(lambda: "job train" not in seen(app) and not app.pane.tiles)
        (sup.root / "go").touch()
        await until(lambda: "further" in dock(app))
        await settle(pilot, 5)
        assert "job train" not in seen(app)  # it says something new, and stays closed
        await select(app, pilot, ("main", "train"))
        await pilot.press("enter")
        await until(lambda: "further" in beside())
        assert "job train  ended" not in seen(app)
        app.type()
        await select(app, pilot, ("main", "train"))
        await pilot.press("delete")
        await until(lambda: "■ train" in dock(app))
        await until(lambda: "job train  ended" in seen(app))
        assert "delete close" in dock(app)
        app.again.last = None  # a press of its own
        await pilot.press("delete")
        await until(lambda: "train" not in dock(app) and "tests" in dock(app))
        assert app.query_one(Dock).at == ("jobs", ("main", "tests"))  # the next one is chosen
        app.send("python", text="open('ran', 'w').close()", quiet=True)
        await until(lambda: (sup.root / "ran").exists())
        await until(lambda: sup.sessions["main"].status == "idle")
        await settle(pilot, 5)
        assert "train" not in dock(app)  # whatever its process says again
        app.pane.put_away()
        await say(app, pilot, "thanks")
        await until(lambda: dock(app) == "")


async def opened(app, name):
    """The user opens what is called so in the pane, and goes on writing."""
    tile = lambda: next((t for t in app.pane.tiles.values() if t.b.get("pane") == name), None)
    await until(tile)
    app.pane.open_tile(tile())
    await until(lambda: app.focused is tile())
    app.type()


async def test_the_newest_lines_of_each_output_are_in_sight(ui):  # noqa: F811
    fake, app, pilot = await ui((140, 40))
    for name, n in (("short", 3), ("long", 90), ("longer", 90)):
        md = "```\n" + "\n".join(f"{name} {i}" for i in range(n)) + "\n```"
        fake.block(kind="say", md=md, end=True, pane=name, follows=f"{name}.txt")
        add(fake, f"agent-{name}")
    for name, lines in ("short", ("short 0", "short 2")), ("long", ("long 89",)), ("longer", ("longer 89",)):
        await opened(app, name)
        for last in ("down", "escape"):  # with the list open there is less room
            await until(lambda: all(x in seen(app) for x in lines))
            await pilot.press(last)
            await settle(pilot, 5)
        await until(lambda: all(x in seen(app) for x in lines))


async def test_a_job_that_you_open_comes_into_sight(ui, tmp_path):  # noqa: F811
    jobs = [job(f"job{i}", "make", str(tmp_path / f"b{i}.txt")) for i in range(4)]
    ui.fake.sessions["main"]["jobs"] = jobs
    fake, app, pilot = await ui((80, 24))
    for n, j in enumerate(jobs):
        await select(app, pilot, ("main", j["name"]))
        await pilot.press("enter")
        await until(lambda n=n: len(fake.of("show")) > n)
        md = "```\n" + "\n".join(f"line {i} of {n}" for i in range(50)) + "\n```"
        fake.block(kind="say", md=md, end=True, pane=f"job {j['name']}", follows=j["path"])
        await until(lambda n=n: f"line 49 of {n}" in seen(app))
        app.type()


async def test_jobs_of_agents_below_and_without_a_name(ui, tmp_path):  # noqa: F811
    def has(name, title, text, file=None, **kw):
        path = tmp_path / f"{file or name}.txt"  # one without a name is called like its file
        path.write_text(text)
        return job(name, title, str(path), **{"since": time.time() - 90, **kw})

    ui.fake.sessions["main"]["jobs"] = [
        has("two\nlines", "sleep 5", "", "b3", since=time.time()),
        has("b7", "make all", "1%\r40%\r80%\n\n"),
    ]
    ui.fake.sessions["main"]["ended"] = [
        has("odd", "exec x", "", ended=time.time(), how="an exit code that is not known")
    ]
    add(
        ui.fake,
        "kid",
        jobs=[has("server", "uvicorn app", "\x1b[2Jlistens\n", "b1")],
        ended=[has("old", "make", "x", "b2", ended=time.time(), how="exit 1")],
    )
    add(ui.fake, "own", parent=None, jobs=[has("other", "sleep 9", "", "b9")])
    fake, app, pilot = await ui((70, 24))
    await until(lambda: "make all" in dock(app))
    assert "80%" in dock(app) and "40%" not in dock(app) and "3 more" in dock(app)  # one has room
    await select(app, pilot, ("main", "odd"))
    assert "■ exec x" in dock(app)  # nobody knows that it failed
    await select(app, pilot, ("kid", "server"))
    await pilot.press("enter")
    await until(lambda: fake.of("show"))
    assert fake.of("show")[0]["name"] == "job kid: server"  # one of yours may have the same name
    assert (
        "kid  listens" in dock(app)
        and "sleep 9" not in dock(app)
        and "old" not in dock(app)
        and "◌ two  " in dock(app)
    )
    await pilot.press("delete")
    await until(lambda: any(m["session"] == "kid" and "server" in m["text"] for m in fake.of("python")))


async def test_the_made_up_sessions_are_like_real_ones(start, tmp_path):  # noqa: F811
    real, made = (await start()).new().public(), Fake(tmp_path / "made").sessions["main"]
    assert real.keys() == made.keys() and real["usage"].keys() == made["usage"].keys()


async def test_a_log_gives_the_terminal_colours_and_no_orders(ui, tmp_path):  # noqa: F811
    fake, app, pilot = await ui()
    (tmp_path / "log").write_text(
        "\x1b]8;;http://a.example\x1b]52;c;aGk=\x07click\x1b]8;;\x07 \x1b[2J\x1b[31mred\x1b[0m\n"
    )
    fake.sessions["main"]["jobs"] = [job("j", "make", str(tmp_path / "log"))]
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "click red" in dock(app))
    raw = "".join(strip.render(app.console) for strip in app.screen._compositor.render_strips())
    assert (
        "52;c" not in raw
        and "a.example" not in raw
        and "[2J" not in raw
        and re.search(r"\x1b\[[\d;]*\b31\b", raw)
    )


async def test_a_question_can_be_withdrawn(start):  # noqa: F811
    """Whether the cell that asks still holds the agent, or has gone to the background and it does something else, or its turn is over."""
    ask = {"python": {"code": "from lane.api import ask; ask('Drop it?', ['yes', 'no'])", "wait": 0.3}}
    spawn = "for n in ('asks', 'rests', 'works', 'answered'): agent('x', name=n)"
    sup = await start(
        {
            "main": [{"python": spawn}, *["ok"] * 5],
            "asks": [{"python": "from lane.api import ask; ask('Really?')"}, "went on"],
            "rests": [ask, "I wait for you", "went on"],
            "works": [ask, lambda body: asyncio.sleep(60, "never"), "went on"],
            "answered": [
                {"python": "from lane.api import ask; print('GOT', ask('Which?', ['a', 'b']))"},
                "fine",
            ],
        }
    )
    sup.new()
    of = lambda n: sup.sessions[n]
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: len(sup.asks) == 4 and of("rests").status == "idle" and of("rests").waiting_for)
        await until(lambda: any(t.get_name() == "model" for t in of("works").calls.values()))
        # the first of them, and they cover nothing
        await until(lambda: re.search(r"\? (asks|rests|works|answered): \w", dock(app)))
        assert len(app.screen_stack) == 1
        await asyncio.sleep(0.6)
        await say(app, pilot, "@answered 2")
        await until(lambda: app.sessions["answered"]["status"] == "done" and "GOT b" in log(of("answered")))
        held = "asks", "rests", "works"
        await say(app, pilot, f"/pause {' '.join(held)}")
        await until(lambda: [app.sessions[n]["status"] for n in held] == ["paused"] * 3)
        assert not sup.asks and not app.asking
        await asyncio.sleep(1)
        assert [app.sessions[n]["status"] for n in held] == ["paused"] * 3
        assert not any("went on" in texts(of(n)) for n in held)
        await say(app, pilot, "@asks @rests go on")
        await until(lambda: all(app.sessions[n]["status"] == "done" for n in held[:2]))


async def test_a_failure_says_why_and_stays_until_you_look(start):  # noqa: F811
    def fail(body):
        raise RuntimeError("provider said 529 overloaded")

    sup = await start(
        {"main": [SPAWN, *["ok"] * 5], "review": [fail, "better now"], "db": [{"bash": "sleep 30"}]}
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "✗ review" in dock(app))
        await pilot.press("down")
        await until(lambda: "esc back" in dock(app) and "▌○ main" in dock(app))  # it has read of the failure
        assert "tab next: 1 failed" in dock(app)  # you always land where you are
        app.draw_panels()
        app.draw_panels()
        assert "tab next: 1 failed" in dock(app)  # also after a while
        await pilot.press("tab")
        await until(lambda: "529 overloaded" in dock(app) and "▌  ✗ review" in dock(app))
        await pilot.press("escape")
        await until(lambda: "✗" not in dock(app))  # you have seen it
        await select(app, pilot, "team main ✓")
        await pilot.press("enter", "down")
        await until(lambda: "▌    ✗ review" in dock(app))
        await pilot.press("@", *"go on", "enter")
        await until(lambda: app.sessions["review"]["status"] == "done" and "better now" in dock(app))


async def test_pause_all_is_also_for_the_one_you_talk_to(start):  # noqa: F811
    """And @all lets them all go on."""
    sup = await start(
        {
            "main": [SPAWN, "waiting", "woke up", "and again"],
            "review": ["all is fine"],
            "db": [{"bash": "sleep 40"}, "db is fine"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "waiting" in texts(main) and app.sessions["review"]["status"] == "done")
        await until(lambda: sup.sessions["db"].busy)
        await say(app, pilot, "/pause all")
        status = lambda: [app.sessions[n]["status"] for n in ("main", "review", "db")]
        await until(lambda: status() == ["paused", "done", "paused"])
        await asyncio.sleep(0.4)
        assert "woke up" not in texts(main)  # though nobody is left whose report it would wait for
        await say(app, pilot, "@all go on")
        await until(lambda: "woke up" in texts(main) and "all is fine" in log(main))
        await until(lambda: "db is fine" in texts(sup.sessions["db"]))


async def test_paused_means_until_you_write(start):  # noqa: F811
    """Also for agents that have not begun yet, and whatever ends in the meantime."""
    sup = await start(
        {
            "main": [{"python": "xs = [agent(f'part {i}', name=f'p{i}') for i in range(3)]"}, *["ok"] * 9],
            "p0": [{"python": "a = agent('x', name='sub')"}, "I wait", "it said so"],
            "sub": [{"bash": WAIT}, "sub is done"],
            "p1": [{"bash": WAIT}, "ok"],
            "p2": [{"bash": WAIT}, "ok"],
        },
        maxAgents=2,
    )
    sup.new()
    kids = lambda: {n: s.status for n, s in sup.sessions.items() if n[0] == "p"}
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "p2" in kids())  # just started, or waiting for a place
        await say(app, pilot, "/pause p1 p2")
        await until(
            lambda: "sub" in sup.sessions and sup.sessions["p0"].status == "idle"
        )  # waits for its agent
        await say(app, pilot, "/pause p0")
        await until(lambda: sup.sessions["p0"].status == "paused")
        (sup.root / "go").touch()
        await until(lambda: sup.sessions["sub"].status == "done")
        await asyncio.sleep(0.5)
        assert kids() == dict.fromkeys(["p0", "p1", "p2"], "paused") and "it said so" not in texts(
            sup.sessions["p0"]
        )
        await say(app, pilot, "@p0 @p2 go on")
        await until(lambda: kids() == {"p0": "done", "p1": "paused", "p2": "done"})
        assert (
            "sub is done" in log(sup.sessions["p0"])
            and "part 2" in log(sup.sessions["p2"])
            and "go on" in log(sup.sessions["p2"])
        )


async def test_stop_all_wakes_nobody_and_loses_nothing(start):  # noqa: F811
    two = {"python": "a = agent('y', name='sub')\nb = agent('y', name='sub2')"}
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')"}, *["ok"] * 9],
            "kid": [two, "I wait", *["woke up"] * 5],
            "sub": [{"bash": "sleep 30"}],
            "sub2": [{"bash": "sleep 30"}],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: (
                "sub2" in sup.sessions
                and sup.sessions["sub2"].status == "working"
                and sup.sessions["kid"].status == "idle"
            )
        )
        await say(app, pilot, "@sub2 too late")
        await until(lambda: any(b["text"] == "too late" for b in app.unread("sub2")))
        await say(app, pilot, "/pause sub")
        await until(lambda: sup.sessions["sub"].status == "paused")
        await twice(app, pilot, "/stop all")
        await until(lambda: all(s.status == "stopped" for s in sup.sessions.values() if s.parent))
        await asyncio.sleep(0.5)
        assert "woke up" not in texts(sup.sessions["kid"])
        assert not app.unread("sub2")  # and no longer "arrives with its next step"
        app.client.send("agent.stop", session="kid")
        app.client.send("user", session="kid", text="one more thing")  # in the same moment
        await until(lambda: "one more thing" in log(sup.sessions["kid"]))
        await until(lambda: sup.sessions["kid"].status == "done")


async def test_what_reaches_those_below_asks_first(ui):  # noqa: F811
    """A key that is held down is one press, and letters do nothing in the list."""
    for name, parent in (("lead", "main"), ("a", "lead"), ("b", "a")):
        add(ui.fake, name, "working", parent=parent)
    add(ui.fake, "old", "done", parent="lead")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    stopped = lambda: [m["session"] for m in fake.of("agent.stop")]
    paused = lambda: [m["session"] for m in fake.of("stop") if m.get("hold")]

    async def hold(key):  # as a keyboard does it
        await pilot.press(key)
        await pilot.pause(0.4)
        for _ in range(9):
            app.post_message(Key(key, None))
            await asyncio.sleep(0.03)
        await pilot.pause(0.2)

    box.text = "a draft"
    await select(app, pilot, "lead")
    burst(app, *"xp next", "space", "x")
    await hold("delete")
    assert not stopped() and told(app) == ["delete again to stop all 3 agents of main: lead, a, b"]
    assert box.text == "a draft" and not paused() and not fake.of("user")
    await pilot.press("delete")
    await until(lambda: stopped() == ["lead"])
    await select(app, pilot, "b")
    await pilot.press("delete")  # nothing is below this one
    await until(lambda: stopped() == ["lead", "b"])
    await pilot.press("escape")
    box.text = "/pause lead"
    await hold("enter")
    assert {*paused()} == {"lead"} and box.text == "/pause lead"
    await pilot.press("enter")
    await until(lambda: {*paused()} == {"lead", "a", "b"})
    fake.got.clear()
    box.text = "/pause a"
    await pilot.press("enter")
    await settle(pilot, 1)
    await pilot.press(*"ok")  # you meant only that one, and go on writing
    assert box.text == "ok" and paused() == ["a"]


async def test_who_ends_with_it_is_said_first(ui):  # noqa: F811
    for name, parent in (("lead", "main"), ("a", "lead"), ("b", "lead"), ("other", "main")):
        add(ui.fake, name, "working", parent=parent)
    fake, app, pilot = await ui()
    add(fake, "side", "idle", parent=None)
    stopped = lambda: [m["session"] for m in fake.of("agent.stop")]
    await until(lambda: "side" in app.sessions)
    await app.show_session("lead")
    app.query_one(Prompt).text = "/stop all"  # also from inside of a team it is all of the conversation
    await pilot.press("enter")
    await until(lambda: "enter again to stop all 4 agents of main: lead, a, b, other" in told(app))
    fake.status("b", "done")  # what ends meanwhile changes nothing
    await until(lambda: app.sessions["b"]["status"] == "done")
    assert not stopped()
    await pilot.pause(0.15)
    await pilot.press("enter")
    await until(lambda: stopped() == ["lead", "other"])  # which end what is below them
    app.query_one(Prompt).text = "/close main"
    await pilot.press("enter")
    await until(lambda: "enter again to close main and all its 3 agents: lead, other, a" in told(app))
    assert not fake.of("end")


async def test_a_name_that_an_agent_had_still_reaches_it(ui):  # noqa: F811
    add(ui.fake, "corpus", "working", was=["data"])
    fake, app, pilot = await ui()
    app.submit("@data hurry")
    await until(lambda: [(m["session"], m["text"]) for m in fake.of("user")] == [("corpus", "hurry")])
    app.submit("@dataclass what is that?")
    await until(lambda: len(fake.of("user")) == 2)
    assert fake.of("user")[1]["text"] == "@dataclass what is that?"
    add(fake, "data", "working")
    await until(lambda: "data" in app.sessions)
    app.submit("@data and you?")
    await until(lambda: len(fake.of("user")) == 3)
    assert fake.of("user")[2]["session"] == "data"


async def test_an_answer_that_comes_too_late_is_not_silent(start):  # noqa: F811
    sup = await start({"main": [{"python": "from lane.api import ask; ask('Which?')"}, "ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: app.asking)
        for text in ("one", "two"):
            app.client.send("answer", id=next(iter(app.asking)), answer=text)
        await until(lambda: any("your answer has not arrived" in n.message for n in app._notifications))


# -- with a scripted supervisor -------------------------------------------------------------------------------------


def add(fake, name, status="working", blocks=(), **kw):
    fake.add(
        name,
        blocks,
        status=status,
        **{
            "parent": "main",
            "task": f"the task of {name}",
            "tags": [],
            "report": "",
            "began": time.time() - 90,
            "done_at": None,
            **kw,
        },
    )
    if fake.w:
        fake.send("session", session=fake.sessions[name])


async def test_one_that_waits_has_one_sign_everywhere(ui):  # noqa: F811
    """A conversation of yours and a lead that wait for their agents: not that of work."""
    ui.fake.sessions["main"].update(status="background")
    add(ui.fake, "lead", "background")
    for n in "ab":
        add(ui.fake, n, "paused", parent="lead", tags=["port"])
    fake, app, pilot = await ui((140, 30))
    await until(lambda: "○ lead" in dock(app) and "◌" not in dock(app))
    await pilot.press("down")
    await until(lambda: "waits for 2 agents, 2 paused" in dock(app) and "‖ #port" in dock(app))
    fake.status("a", "working")
    await until(lambda: "waits for 2 agents, 1 paused" in dock(app))
    await pilot.press("escape")
    await until(lambda: "◌ " in dock(app))
    add(fake, "second", "working", parent=None)
    await until(lambda: "◌ second" in dock(app) and "○ main" in dock(app) and "○ lead" in dock(app))


async def test_fifty_agents_in_seventy_columns(ui):  # noqa: F811
    call = {"kind": "tool", "tool": "bash", "args": {"script": "make port"}, "state": "running"}
    ui.fake.sessions["main"].update(status="background")
    for i in range(50):
        status = "done" if i < 5 else "failed" if i == 5 else "working" if i < 12 else "waiting"
        add(
            ui.fake,
            f"port-{i:02}",
            status,
            [call] if status == "working" else [],
            report="no disk" if i == 5 else "",
            done_at=time.time() - 60 if i < 6 else None,
            tags=["port"],
        )
    ui.fake.blocks["main"] = [
        {"id": f"m{i}", "kind": "agent", "name": f"port-{i:02}", "task": f"port {i}"} for i in range(50)
    ]
    fake, app, pilot = await ui((70, 24))
    fake.send("ask", id="q", session="port-11", question="Drop the old API or keep both of them for a while?")
    await until(lambda: "? port-11: Drop" in dock(app))
    assert "\n" not in dock(app) and "✗ port-05" in dock(app) and "#port" in dock(app)
    # one card for all of them
    assert len(app.items()) == 1 and "✗ port-05" in screen(app) and "port-20" not in screen(app)
    # the list: tab goes to the one that has failed, then to the one that asks
    await pilot.press("down")
    for who in "✗ port-05", "? port-11":
        await pilot.press("tab")
        await until(lambda who=who: any(x[:1] == "▌" and who in x for x in dock(app).splitlines()))
    assert "38 waiting" in dock(app) and app.query_one("#log").size.height >= 5
    # reading all answers below each other
    await pilot.press("escape")
    await say(app, pilot, "/fold agent")
    await until(lambda: "port 49" in "\n".join(str(app.text_of(w.data)) for w in app.items()))


async def test_a_team_that_asks(ui, at_once):  # noqa: F811
    """You see the questions as soon as you come; nobody of the team works, so nothing says that it does."""
    for name in "ab":
        add(ui.fake, name, tags=["port"])
    ui.fake.blocks["main"] = [{"id": f"m{x}", "kind": "agent", "name": x, "task": "x"} for x in "ab"]
    ui.fake.asks = [
        {"id": f"q{x}", "session": x, "question": f"May {x} go?", "options": ["8", "4", "1"], "free": True}
        for x in "ab"
    ]
    fake, app, pilot = await ui((60, 24))
    assert "May a go?" in screen(app) and "May b go?" in screen(app)
    assert "? a: May a go?" in dock(app) and "#port" not in dock(app)
    await select(app, pilot, "a")
    assert (
        "8 8" in dock(app) and "enter open" in dock(app) and "esc back" in dock(app)
    )  # in a narrow window, too
    await pilot.press("8")
    await until(lambda: fake.of("answer"))
    await app.show_session("b")
    await until(lambda: "May b go?" in seen(app))
    assert "1 8" not in seen(app)  # "1" is the choice of this name, as in the list
    await say(app, pilot, "1")
    await until(lambda: len(fake.of("answer")) == 2)
    assert [m["answer"] for m in fake.of("answer")] == ["8", "1"]
    fake.send("ask", id="q", session="b", question="And now?", options=["8", "1"], free=True)
    await until(lambda: "And now?" in seen(app))
    app.run_command("/answer #q 1")  # a click on the first
    await until(lambda: len(fake.of("answer")) == 3)
    assert fake.of("answer")[2]["answer"] == "8"


async def test_an_agent_that_waits_for_its_job(ui):  # noqa: F811
    """Its time goes on in the conversation, too. Esc has no turn to stop there; your own conversation goes on waiting."""
    ui.fake.sessions["main"].update(status="background")
    add(ui.fake, "kid", "background", jobs=[job("b1", "make", "/none")])
    ui.fake.blocks["main"] = [{"id": "c", "kind": "agent", "name": "kid", "task": "x"}]
    fake, app, pilot = await ui()
    assert "○ kid  1m  waits for b1" in screen(app)
    app.sessions["kid"]["began"] -= 7200
    await until(lambda: "○ kid  2h  waits for b1" in screen(app))
    await pilot.press("escape")
    await app.show_session("kid")
    await pilot.press("escape")
    fake.status("kid", "working")
    await settle(pilot)
    await pilot.press("escape")
    await until(lambda: any(not m.get("maybe") for m in fake.of("stop")))
    assert [m["session"] for m in fake.of("stop") if not m.get("maybe")] == ["kid"]


async def test_a_large_team_shows_who_needs_you(ui):  # noqa: F811
    """Its members at work are a number until you unfold it. Long names are cut in the middle, as the end tells them apart."""
    names = [f"review-distributed-sampler-{i:02}" for i in range(30)]
    for i, n in enumerate(names):
        over = {"done_at": time.time()} if i == 20 else {}
        add(ui.fake, n, "failed" if i == 20 else "working", tags=["review"], **over)
    ui.fake.asks = [
        {"id": f"q{i}", "session": names[i], "question": "which port?", "options": [], "free": True}
        for i in (7, 25)
    ]
    _, app, pilot = await ui((100, 45))
    await pilot.press("down")
    await until(lambda: all(f"-{i:02}" in dock(app) for i in (7, 20, 25)))
    assert "-08" not in dock(app) and re.search(r"\d\d working", dock(app)), dock(app)
    await pilot.resize_terminal(40, 45)
    await select(app, pilot, "team main #review")
    await until(lambda: "…" in dock(app) and all(f"-{i:02}" in dock(app) for i in (7, 20, 25)))


async def test_what_a_row_says(ui):  # noqa: F811
    """What the agent does, a message that waits for it, that nothing has come of it for long or that it is answered again, and its model if there is room."""
    from lane.ui import agents

    waits = [{"id": "u", "kind": "user", "text": "use the new API", "state": "queued"}]
    make = {"kind": "tool", "tool": "bash", "args": {"script": "make all"}, "state": "running"}
    add(ui.fake, "slow", blocks=[make], model="zai/glm-5.4", levels=["low", "high"], thinking="high")
    add(ui.fake, "told", unread=waits)
    fake, app, pilot = await ui((140, 30))
    row = lambda name: next((x for x in dock(app).splitlines() if f" {name} " in x), "")
    await pilot.press("down")
    await until(lambda: "$ make all" in row("slow") and "› use the new API" in row("told"))
    assert "glm-5.4 • high" in row("slow") and "quiet" not in dock(app)
    agents.signs["slow"] = agents.signs["main"] = time.time() - 250
    fake.status("main", "working")
    app.draw_panels()
    await until(lambda: "quiet 4m  $ make all" in row("slow"))
    await until(lambda: re.search(r"main working \d+s  quiet 4m", seen(app)))
    await pilot.resize_terminal(56, 30)
    await until(lambda: row("slow") and "glm" not in row("slow") and "$ make all" in row("slow"))
    fake.block("slow", kind="tool", tool="bash", args={"script": "make more"}, state="running")
    await until(lambda: "$ make more" in row("slow") and "quiet" not in row("slow"))
    fake.block("slow", id="t", kind="text", state="running")
    fake.send("delta", session="slow", block="t", note="It is busy. Trying again", again=time.time() + 40)
    await until(lambda: re.search(r"Trying again in \d+ s", row("slow")))
    fake.send("delta", session="slow", block="t")
    await until(lambda: "Trying again" not in dock(app))


async def test_the_closed_line_at_any_width(ui):  # noqa: F811
    """First who needs you, then who works, then what was found; nothing is cut that is not said to be."""
    from lane.ui import agents

    wide = "漢字" * 40
    for n in ("docs", "cookies", "tokens"):
        add(ui.fake, n)
    add(ui.fake, "tests", "failed", report="x", done_at=time.time())
    result = [{"kind": "text", "md": "| a | b |\n|---|---|\n| 1 | 2 |\n\n" + "All **rows** are right. " * 30}]
    add(ui.fake, "found", "done", result, report="x", done_at=time.time())
    fake, app, pilot = await ui((130, 30))
    await until(lambda: "● found: All rows are right." in dock(app))
    line = lambda width: agents.closed(agents.tree(), width)

    def fits(width):
        assert line(width).cell_len <= width and "……" not in line(width).plain, line(width).plain

    for width in range(40, 130, 3):
        fits(width)
    fake.send("ask", id="q", session="docs", question=f"Rewrite **README.md**? {wide}", options=[], free=True)
    await until(lambda: "? docs: Rewrite README.md?" in dock(app))
    for width in range(50, 130, 3):
        fits(width)
        order = [line(width).plain.find(x) for x in ("? docs", "✗ tests", "◌")]
        assert -1 < order[0] < order[1] < order[2], line(width).plain
    many = {"waiting": 10, "paused": 5, "failed": 5, "working": 10, "idle": 7, "stopped": 5, "done": 4}
    for status, n in many.items():
        for i in range(n):
            add(fake, f"{status}{i}", status, report=wide, done_at=time.time())
    await until(lambda: "done3" in app.sessions)
    for width in range(66, 130, 3):
        fits(width)
        assert line(width).plain.endswith("10 waiting")


async def test_many_conversations_of_your_own_in_the_closed_line(ui):  # noqa: F811
    names = ["main", "tests-frontend", "docs-review", "release", *(f"run-{i}" for i in range(12))]
    for n in names[1:]:
        add(ui.fake, n, "working" if n[:3] == "run" else "idle", parent=None)
    _, app, pilot = await ui((150, 30))
    for width in (150, 60):
        await pilot.resize_terminal(width, 30)
        await until(lambda w=width: app.size.width == w and "main" in dock(app))
        await settle(pilot)
        line = dock(app).strip()
        there = [n for n in names if re.search(rf"\b{n}\b", line)]
        # as many as there is room for, and how many more there are and work
        assert there == names[: len(there)] and width - 20 < len(line) <= width, line
        n = len(names) - len(there)
        assert re.search(rf"\+{n} ◌ {min(n, 12)}$", line), line


async def test_place_and_folds_survive_a_visit(ui):  # noqa: F811
    add(ui.fake, "kid", blocks=[{"kind": "text", "md": "hello"}])
    script = {"script": "echo\nls\nls\nls\nls -last"}
    ui.fake.blocks["main"] = [
        {"id": f"m{i}", "kind": "tool", "tool": "bash", "args": script, "state": "done"} for i in range(80)
    ]
    fake, app, pilot = await ui()
    log_ = app.query_one("#log")
    app.goto(app.items()[-30])
    await settle(pilot)
    await pilot.press("enter", "escape")
    await settle(pilot)
    log_.release_anchor()
    log_.scroll_to(y=log_.max_scroll_y - 60, animate=False)
    await settle(pilot)
    # without the scrollbar: not all of it is loaded again
    look = lambda: [x[:97] for x in seen(app).splitlines()[:20]]
    before = look()
    await pilot.press("ctrl+pagedown")
    await until(lambda: app.current == "kid" and "main › kid" in seen(app))
    await pilot.press("left")
    await until(lambda: app.current == "main")
    await settle(pilot)
    assert look() == before and not next(w for w in app.items() if w.data["id"] == "m50").folded
    log_.scroll_end(animate=False)
    await settle(pilot)
    await pilot.press("ctrl+pagedown", "ctrl+pagedown")
    await settle(pilot)
    assert log_.scroll_y == log_.max_scroll_y  # who was at the end stays there


async def test_a_row_that_disappears_takes_nothing_with_it(ui):  # noqa: F811
    from rich.text import Text

    from lane.ui import api

    fake, app, pilot = await ui()
    rows, hit, n = ["a", "b", "c"], [], len(api.docks)
    api.dock("test")(
        lambda: (
            Text("test"),
            [
                {
                    "id": x,
                    "text": Text(x),
                    "do": lambda x=x: hit.append(("open", x)),
                    "keys": {"delete": ("stop", lambda x=x: hit.append(x))},
                }
                for x in rows
            ],
        )
    )
    try:
        app.draw_panels()
        await pilot.press("down", "down", "down", "delete")
        assert hit == ["b"]
        rows.remove("b")
        app.draw_panels()
        await pilot.press("delete", "enter")
        assert hit == ["b"] and app.query_one(Dock).open
        await pilot.press("down", "delete")  # what took its place
        assert hit == ["b", "c"]
    finally:
        del api.docks[n:]


async def test_who_gets_a_message(ui, at_once):  # noqa: F811
    for name, status in (("tests", "working"), ("docs", "waiting"), ("old", "done"), ("held", "paused")):
        add(ui.fake, name, status, tags=["port"] if name in ("tests", "old") else [])
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)

    async def to(text, key="enter"):
        fake.got.clear()
        box.text = text
        await pilot.press(key)
        await settle(pilot, 1)
        return [(m["session"], m["text"]) for m in fake.of("user")]

    assert await to("@tests, @docs: use it") == [("tests", "use it"), ("docs", "use it")]
    assert await to("@tests,@Docs use it") == [("tests", "use it"), ("docs", "use it")]
    assert await to("@tests\n    a = 1\n    b = 2") == [("tests", "    a = 1\n    b = 2")]
    for text in ("@Tests", "@tests,@docs"):  # nothing but names
        assert await to(text) == [] and box.text == text + " "
    # not those that have finished
    assert await to("@all use it") == [("tests", "use it"), ("docs", "use it"), ("held", "use it")]
    assert await to("@#port use it") == [("tests", "use it")]  # nor here
    assert await to("@#nobody hello") == [] and box.text == "@#nobody hello"
    assert await to("@old use it") == [("old", "use it")] and "sent to old" in told(app)
    fake.status("tests", "failed")
    assert ("tests", "go on") in await to("@all go on")  # one that failed has not finished
    fake.status("tests", "working")
    assert await to("@src/x.py look") == [("main", "@src/x.py look")]
    assert "sent to main" not in str(told(app))
    assert await to("@tets look") == [("main", "@tets look")]
    assert "no agent tets; sent to main" in told(app)
    assert await to("@tests @nobody look") == [("tests", "@nobody look")]
    assert await to("@tests later", "alt+enter") == [("tests", "later")] and fake.of("user")[0]["later"]
    fake.send("ask", id="q", session="tests", question="Which?", options=["2", "1"], free=True)
    await until(lambda: "Which?" in dock(app))
    # for several: no answer
    assert await to("@tests @docs 2") == [("tests", "2"), ("docs", "2")] and not fake.of("answer")
    # the choice of this name, not the second one
    assert await to("@tests 2") == [] and fake.of("answer")[0]["answer"] == "2"
    for text, want in (
        ("/stop te", "/stop tests "),
        ("/agents #", "/agents #port "),
        ("/pause tests al", "/pause tests all "),
    ):
        box.text = text
        box.move_cursor(box.document.end)
        await pilot.press("tab")
        if app.menu.open:
            await pilot.press("tab")
        assert box.text == want


async def test_cards(ui):  # noqa: F811
    answer = "## Result\n\nThe login is fine.\n\n" + "Every part of it was read. " * 9 + "\n\nAll of it."
    add(ui.fake, "review", "done", [{"kind": "text", "md": answer}], report=answer, done_at=time.time())
    ui.fake.blocks["main"] = [{"id": "c", "kind": "agent", "name": "review", "task": "look at the login"}]
    fake, app, pilot = await ui()
    await pilot.press("tab")
    assert "✓ review  1m  The login is fine." in screen(app) and "All of it" not in screen(app)
    await pilot.press("y")
    assert app.clipboard == answer
    await pilot.press("space")
    await until(lambda: "All of it" in screen(app) and "look at the login" in screen(app))
    # selecting its text does not open it
    w = app.items()[0]
    x, y = w.content_region.x + 12, w.content_region.y
    await pilot.mouse_down(offset=(x, y))
    await pilot.hover(offset=(x + 4, y))
    await pilot.hover(offset=(x + 9, y))
    await pilot.mouse_up(offset=(x + 9, y))
    await settle(pilot)
    assert (
        app.current == "main"
        and app.clipboard
        and app.clipboard in "✓ review  1m  The login is fine. · Every part"
    )
    w.focus()
    await pilot.press("enter")
    await until(lambda: app.current == "review")


async def test_the_terminal_says_that_you_are_needed(ui, monkeypatch):  # noqa: F811
    add(ui.fake, "kid")
    fake, app, pilot = await ui()
    rung = []
    monkeypatch.setattr(app, "to_terminal", rung.append)

    async def happen():
        fake.send("ask", id=f"q{time.time()}", session="kid", question="Which?", options=[], free=True)
        fake.send("ring", title="kid asks", text="Which?", urgent=False)
        await settle(pilot)

    await happen()
    assert not rung
    await pilot.press("down")
    await settle(pilot)
    app.app_focus = False
    await happen()
    assert len(rung) == 1 and app.query_one(Dock).open  # a list you look at from another window stays
    app.app_focus = True
    await settle(pilot)
    await pilot.press("escape")
    await until(lambda: not app.query_one(Dock).open)


async def test_the_desktop_says_what_happened(ui, monkeypatch, tmp_path):  # noqa: F811
    """This one, or over ssh that of your terminal, and only while you look at something else; the text cannot end the signal."""
    out = tmp_path / "told"
    (tmp_path / "bin").mkdir()
    fake, app, pilot = await ui()
    sent = []
    monkeypatch.setattr(app, "to_terminal", sent.append)

    async def turn():
        sent.clear(), out.unlink(missing_ok=True)
        fake.status("main", "working")
        fake.block(kind="text", md="All tests pass.\x1b\\\x07 Bye")
        fake.status("main", "idle")
        fake.send("ring", title="main has finished", text="All tests pass.\x1b\\\x07 Bye", urgent=False)
        await settle(pilot)

    for where, tool, env in (
        ("here", "notify-send", ()),
        ("ssh", "notify-send", ("SSH_CONNECTION",)),
        ("tmux", "notify-send", ("SSH_CONNECTION", "TMUX")),
        ("herdr", "herdr", ("SSH_CONNECTION", "HERDR_ENV")),
    ):
        with monkeypatch.context() as m:
            (script := tmp_path / "bin" / tool).write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {out}\n')
            script.chmod(0o755)
            m.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
            for k in ("LANE_NO_DESKTOP", "SSH_CONNECTION", "TMUX", "HERDR_ENV", "HERDR_BIN_PATH"):
                m.setenv(k, "x") if k in env else m.delenv(k, raising=False)
            app.app_focus = True
            await turn()
            assert not sent and not out.exists(), where
            app.app_focus = False
            await turn()
            await until(lambda: sent or out.exists() and "Bye" in out.read_text())
            said = sent[0] if sent else out.read_text()
            assert "main has finished" in said and "All tests pass." in said, where
            assert out.exists() == (where in ("here", "herdr")), where
            if sent:
                assert "\x07" not in said and said.count("\x1b") == {"ssh": 2, "tmux": 6}[where]


async def test_what_can_be_clicked(ui):  # noqa: F811
    add(ui.fake, "docs", tags=["text"])
    for i in range(3):
        add(ui.fake, f"p{i}", "working" if i else "done", tags=["port"])
    fake, app, pilot = await ui((100, 40))

    async def at(word):
        await settle(pilot, 1)
        y, line = next((y, x) for y, x in reversed(list(enumerate(seen(app).splitlines()))) if word in x)
        await pilot.click(offset=(line.index(word) + 1, y))
        await settle(pilot, 1)

    await select(app, pilot, "docs")
    await at("#text")  # its tag, below the rows
    assert [r["id"][1] for r in app.query_one(Dock).rows] == ["docs"] and app.query_one(Dock).open
    await at("thinks")  # the row itself
    assert app.current == "docs" and app.typing
    await at("main ›")  # the path in the rule
    assert app.current == "main"
    fake.send("ask", id="q", session="main", question="Which?", options=["one", "two"], free=True)
    await at("2 two")
    assert fake.of("answer")[0]["answer"] == "two"
    fake.send("asked", id="q")
    await select(app, pilot, "docs")
    await click(app, pilot, "#dock", "#port")  # the line of a team selects it
    await until(lambda: app.query_one(Dock).at[1] == "team main #port")
    await pilot.press("delete")
    await until(lambda: "delete again to stop 2 agents: p1, p2" in told(app))
    await pilot.pause(0.15)
    await pilot.press("delete")
    await until(lambda: sorted(m["session"] for m in fake.of("agent.stop")) == ["p1", "p2"])


async def test_keys_do_not_hit_a_question_that_just_came(ui):  # noqa: F811
    add(ui.fake, "docs")
    ui.fake.sessions["main"]["status"] = "working"
    fake, app, pilot = await ui()
    fake.send("ask", id="mcp", session=None, question="Allow the server?", options=["yes", "no"], free=False)
    await until(lambda: app.asking)
    await pilot.press("escape")  # meant to stop the agent
    await until(lambda: fake.of("stop"))
    assert not fake.of("answer")
    await pilot.pause(0.6)
    await pilot.press("escape")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] is None and len(fake.of("stop")) == 1
    fake.send("ask", id="a", session="docs", question="Which?", options=["one", "two"], free=True)
    await until(lambda: "a" in app.asking)
    await pilot.press("down", "tab")
    await pilot.pause(0.6)
    fake.send("asked", id="a")
    fake.send("ask", id="b", session="docs", question="Delete everything?", options=["yes", "no"], free=True)
    await until(lambda: "b" in app.asking)
    await pilot.press("1")
    assert len(fake.of("answer")) == 1
    await pilot.pause(0.6)
    await pilot.press("1")
    await until(lambda: len(fake.of("answer")) == 2)


async def test_escape_declines_the_question_on_screen_and_nothing_else(start, at_once):  # noqa: F811
    """The cells that ask are in the background: the turn is over, and the agent hears of the one that you declined."""
    code = "import time\nfrom lane.api import ask, bg\nfor q in ['Release?', 'Tell them?']: bg(lambda q=q: print(q, ask(q, ['yes', 'no'])), name=q[:4]); time.sleep(0.3)"  # one after the other
    sup = await start(
        {"main": [{"python": code}, "I wait", "I heard", {"python": "ask('And now?')"}, "never"]}
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: s.status == "idle" and len(app.asking) == 2)
        app.run_command("/answer")
        await until(lambda: "question" in screen(app))
        await pilot.press("escape")  # closes what this has opened
        await until(lambda: "question" not in screen(app))
        assert len(sup.asks) == 2
        await pilot.press("escape")
        await until(lambda: "I heard" in texts(s))
        assert [a["question"] for a in sup.asks.values()] == ["Tell them?"] and "Tell them?" in seen(app)
        assert "the user declined to answer" in log(s) and [j["name"] for j in s.jobs] == ["Tell"]
        app.run_command("/answer yes")
        await until(
            lambda: "Tell them?" not in [a["question"] for a in sup.asks.values()]
        )  # the next question comes at once
        # while its turn waits for you, escape stops that, and the agent knows that it was you
        await until(lambda: "And now?" in seen(app))
        await pilot.press("escape")
        await until(lambda: s.status == "stopped" and not sup.asks)
        assert "[stopped by the user]" in log(s).splitlines()[-1] + log(s).splitlines()[
            -2
        ] and "never" not in texts(s)


async def test_a_form_takes_what_you_type_ahead(ui):  # noqa: F811
    """Its fields are one question: nothing you type in between goes to the agent. What is refused stays with you."""
    text = "MCP server tix asks: " + "I am about to create an issue on your behalf. " * 5
    field = lambda name, wrong="": fake.send(
        "ask",
        id="f",
        session="main",
        maybe=[],
        question=f"{text}\n{wrong}\n{name}" if wrong else f"{text}\n{name}",
        options=[],
        free=False,
        field=name,
        wrong=bool(wrong),
    )
    fake, app, pilot = await ui((80, 24))
    field("Title")
    await until(lambda: "Title" in seen(app))  # also in a small window
    await pilot.pause(0.6)
    burst(app, *"Broken", "enter", *"It falls", "enter")
    await until(lambda: len(fake.of("answer")) == 2)
    field("Body"), field("Count")
    await until(lambda: "Count" in seen(app) and "Body" not in seen(app))
    burst(app, *"many", "enter")
    await until(lambda: len(fake.of("answer")) == 3)
    field("Count", "'many' is not a valid integer")
    await until(lambda: "'many' is not a valid integer" in seen(app) and "Count" in seen(app))
    burst(app, *"red", "enter")  # meant for the next one
    await until(lambda: any("not sent" in n.message for n in app._notifications))
    assert (
        app.query_one(Prompt).text == "red"
        and [m["answer"] for m in fake.of("answer")] == ["Broken", "It falls", "many"]
        and not fake.of("user")
    )
    app.run_command("/answer")
    await until(lambda: "question" in screen(app))
    field("Labels")
    await until(lambda: "question" not in screen(app))  # what it shows is always the question that is open
    await pilot.press("escape")
    await until(lambda: len(fake.of("answer")) == 4)
    assert fake.of("answer")[3]["answer"] is None and not fake.of("stop")


async def test_what_you_type_at_a_question(ui, at_once):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    fake.send(
        "ask", id="a", session="main", question="Delete all?", options=["accept", "decline"], free=False
    )
    await until(lambda: "Delete all?" in seen(app))
    await say(app, pilot, "no")  # none of the choices
    await until(lambda: any("Answer with a number from 1 to 2" in n.message for n in app._notifications))
    assert any("Alt+Enter sends it to the agent instead" in n.message for n in app._notifications)
    assert box.text == "no" and not fake.of("user") and not fake.of("answer")
    fake.send("asked", id="a")
    await until(lambda: "the question is gone; what you are writing will be a message" in seen(app))
    box.put("")
    await until(lambda: "the question is gone" not in seen(app))
    fake.send("ask", id="b", session="main", question="Path?", options=[], free=True)
    await until(lambda: "Path?" in seen(app))
    await pilot.press("!")
    await until(lambda: "! runs it; as an answer: /answer !…" in seen(app))
    box.put("")
    await say(app, pilot, "/answer !important: call me")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "!important: call me" and not fake.of("bash")


async def test_a_question_that_may_be_from_several(ui, at_once):  # noqa: F811
    """An MCP server does not say for whom it asks: it stands with each of them, and all of them wait for you."""
    page = {
        "server": "shop",
        "url": "https://github.com/x",
        "back": None,
        "opened": False,
        "page": "github.com",
        "why": "Link",
    }
    for name in "kim", "leo", "max":
        add(ui.fake, name)
    fake, app, pilot = await ui()
    ask = lambda id, maybe, **kw: fake.send(
        "ask",
        **{
            "id": id,
            "session": None,
            "maybe": maybe,
            "question": "Really?",
            "options": ["yes", "no"],
            "free": False,
            **kw,
        },
    )
    ask("a", ["kim", "leo"])
    await until(lambda: "? kim" in dock(app) and "leo" in dock(app).split("Really?")[1])
    assert "Really?" not in seen(app).replace(dock(app), "")
    for name in "kim", "leo":
        await app.show_session(name)
        await until(lambda: "asked by kim or leo" in seen(app))
    ask("a", [], session="leo")  # the call of the other one has ended
    await until(lambda: "asked by" not in seen(app) and "Really?" in seen(app))
    await say(app, pilot, "1")
    await until(lambda: fake.of("answer") and not app.asking)
    # pages to open: each says for whom, and after Delete on one the next is chosen
    for id, name in ("p", "kim"), ("q", "max"):
        ask(id, [], session=name, options=["open", "decline"], sign=page)
    await until(lambda: "(for kim)" in dock(app) or "for kim" in seen(app))
    await pilot.press("down", "end")
    await until(lambda: "? kim" in dock(app) and "? max" in dock(app) and "(for max)" in dock(app))
    await pilot.press("delete")
    await until(lambda: len(app.asking) == 1 and "▌" in dock(app))
    await until(lambda: time.monotonic() - app.again.last.time > app.again.HELD)  # else it is a key held down
    await pilot.press("delete")
    await until(lambda: not app.asking and len(fake.of("answer")) == 3)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")[1:]] == [("q", "decline"), ("p", "decline")]


async def test_a_conversation_that_is_closed_elsewhere_stays_until_you_go(start):  # noqa: F811
    sup = await start()
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/new side")
        await until(lambda: app.current == "side")
        await say(app, pilot, "hello")
        await until(lambda: "done" in screen(app))
        await pilot.press(*"delete the")
        await sup.drop(sup.sessions["side"])
        await until(lambda: "side is closed" in seen(app) and "agents" in dock(app))
        await pilot.press(*" results", "enter")
        await until(lambda: any("nobody reads this" in n.message for n in app._notifications))
        assert (
            app.query_one(Prompt).text == "delete the results"
            and "hello" in screen(app)
            and not texts(sup.sessions["main"], "user")
        )
        await pilot.press("ctrl+pageup")
        await until(
            lambda: app.current == "main" and "side is closed" not in "\n".join(seen(app).splitlines()[-3:])
        )
        await until(lambda: any("delete the results" in n.message for n in app._notifications))
        assert app.query_one(Prompt).text == ""
        await say(app, pilot, "/new other")
        await until(lambda: app.current == "other")
        app.query_one(Prompt).text = "keep the logs"
        await app.show_session("main")
        await sup.drop(sup.sessions["other"])
        await until(lambda: any("keep the logs" in n.message for n in app._notifications))


async def test_several_conversations_of_your_own(start):  # noqa: F811
    sup = await start(
        {
            "main": ["the first"] * 3,
            "side": [SPAWN, "both at work", *["still the same"] * 9],
            "review": [{"bash": "sleep 30"}],
            "db": ["db ok"],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "fix the parser")
        await until(lambda: "the first" in screen(app))
        await say(app, pilot, "/new side")
        await until(lambda: app.current == "side" and "main  side" in dock(app))
        await say(app, pilot, "go")
        await until(lambda: "both at work" in screen(app) and "◌ review" in dock(app))
        assert [x for x in dock(app).split() if x not in ("◌", "○")][:3] == [
            "agents",
            "main",
            "side",
        ]  # yours first, then the agents
        await pilot.press("down")
        await until(lambda: "esc back" in dock(app) and "fix the parser" in dock(app))
        assert re.search(r"side +go +\S", dock(app))  # how it began, also while it has something else to say
        pid = sup.sessions["review"].proc.pid
        await pilot.press("escape")
        await twice(app, pilot, "/close")
        await until(lambda: set(app.sessions) == {"main"} and app.current == "main", 15)
        await until(lambda: dock(app) == "")
        assert (
            set(sup.sessions) == {"main"} and not Path(f"/proc/{pid}").exists() and "the first" in screen(app)
        )
        await pilot.press("ctrl+r", "tab", *"go")
        await until(lambda: any(r["name"] == "side" for r in app.screen.hits))
        while app.screen.row["name"] != "side":
            await pilot.press("ctrl+r")
        await pilot.press("ctrl+g")
        await until(lambda: app.current == "side" and "both at work" in screen(app))  # the same one, no copy
        assert app.blocks["review"]
        await pilot.press("escape")  # from the message that was found to the message box
        await say(app, pilot, "and now")
        await until(
            lambda: (
                texts(sup.sessions["side"], "user")[-1:] == ["and now"]
                and texts(sup.sessions["side"])[-1] == "still the same"
                and sup.sessions["side"].status == "idle"
            )
        )
        await say(app, pilot, "/new")
        await until(lambda: len(sup.sessions) > 2 and app.current not in ("main", "side"))


async def test_two_windows_close_two_conversations(start):  # noqa: F811
    sup = await start()
    sup.new(), sup.new("side")
    other = await Ui.open(sup)
    async with Run(sup) as (app, pilot):
        await app.show_session("side")
        ended = asyncio.create_task(other.ask("end", session="main", another=True))
        await say(app, pilot, "/close")
        await until(lambda: ended.done() and len(sup.sessions) == 1 and [*app.sessions] == [*sup.sessions])
        await until(lambda: app.current in app.sessions)  # an empty one has begun


async def test_the_tag_is_the_team(ui):  # noqa: F811
    """Neither names, numbers nor times put agents together. What is paused is in sight, all below the others is folded with them."""
    ago = time.time() - 60
    for i in range(6):
        add(ui.fake, f"port-{i}", "done", done_at=ago)
    for name, tags in (("one", ["review"]), ("two", ["review", "fast"]), ("three", ["review"])):
        add(ui.fake, name, "done", tags=tags, done_at=ago, began=time.time() - 9000 * (name == "one"))
    fake, app, pilot = await ui((120, 40))
    add(fake, "three", tags=["review"])
    for n in "one", "two":
        for k in range(2):
            add(fake, f"{n}-{k}", "done" if n == "one" else "paused", parent=n)
    add(fake, "alone", "done", tags=["docs"], done_at=ago)
    await until(lambda: "◌ #review" in dock(app) and "alone" in app.sessions)
    await pilot.press("down")
    rows = lambda: [r["id"][1] for r in app.query_one(Dock).rows if r["id"][1][:4] != "port"]
    folded = ["main", "team main #review", "two", "two-0", "two-1", "three", "alone"]
    await until(lambda: rows() == folded)
    assert "1 working, 2 done" in dock(app) and "port-5" in dock(app)
    await select(app, pilot, "team main #review")
    await pilot.press("enter")
    await until(lambda: {"one", "one-0", "one-1"} < {*rows()})
    await pilot.press("enter")
    await until(lambda: rows() == folded)
    await pilot.press("enter", "escape")
    fake.status("three", "done")
    await pilot.press("down")
    await until(lambda: "one-1" in rows() and "3 done" in dock(app))  # you have unfolded it, so it stays


async def test_what_has_finished_makes_room(ui):  # noqa: F811
    """Once you have seen it, in one line with all others; what works, needs you or is new has its own."""
    now = time.time()
    for i in range(3):
        add(ui.fake, f"doc{i}", "done", tags=["docs"], done_at=now)
    add(ui.fake, "doc2-kid", "done", parent="doc2", done_at=now)  # folded with its team: seen with it, too
    add(ui.fake, "solo", "done", done_at=now)
    add(ui.fake, "broke", "failed", done_at=now)
    add(ui.fake, "lead", "done", done_at=now)
    add(ui.fake, "under", parent="lead")
    add(ui.fake, "test0", "done", tags=["tests"], done_at=now)
    add(ui.fake, "test1", tags=["tests"])
    fake, app, pilot = await ui((120, 50))
    rows = lambda: [r["id"][1] for r in app.query_one(Dock).rows]

    async def again(*seen: str, new: str = "") -> None:
        """Close the list, and open it once it is known that you have seen these."""
        await pilot.press("escape")
        await until(lambda: all(app.sessions[n]["seen"] >= app.sessions[n]["done_at"] for n in seen))
        if new:
            add(fake, new, "done", done_at=now + 5)
            await until(lambda: new in app.sessions)
        await pilot.press("down")

    await pilot.press("down")
    at_work = ["lead", "under", "team main #tests", "test1"]
    await until(lambda: rows() == ["main", "team main #docs", "solo", "broke", *at_work])
    await again("doc2", "doc2-kid", "solo", "broke")
    folded = ["main", *at_work, "team main ✓"]
    await until(lambda: rows() == folded)
    assert "6 finished, 1 of them failed" in dock(app)
    await select(app, pilot, "team main ✓")
    await pilot.press("enter")
    await until(lambda: rows() == [*folded, "team main #docs", "solo", "broke"])
    add(fake, "test1", "done", tags=["tests"], done_at=now + 5)
    add(fake, "solo", done_at=None)  # you wrote to it
    await until(lambda: "2 done" in dock(app) and app.sessions["solo"]["status"] == "working")
    assert "team main #tests" in rows()  # nothing goes away while you look
    await again("test1", new="new")
    await until(lambda: rows() == ["main", "solo", "lead", "under", "new", "team main ✓"])
    await again("new")
    await until(lambda: rows() == ["main", "solo", "lead", "under", "team main ✓"])
    assert "8 finished" in dock(app)


async def test_commands_say_whom_they_reach(ui):  # noqa: F811
    add(ui.fake, "lead", "background", tags=["port"])
    add(ui.fake, "sub", "working", parent="lead")
    add(ui.fake, "old", "done", tags=["old"])
    fake, app, pilot = await ui()

    async def run(line, op="stop"):
        fake.got.clear()
        app.submit(line)
        await settle(pilot, 1)
        return [m["session"] for m in fake.of(op)]

    assert await run("/pause @lead") == ["lead"]
    assert (
        await run("/pause all") == ["main", "lead", "sub"] == await run("/restart all", "restart")
    )  # you talk to main
    assert await run("/restart sub", "restart") == ["sub"] and await run("/restart", "restart") == ["main"]
    assert await run("/restart nobody", "restart") == [] and any(
        "no agent nobody" in n.message for n in app._notifications
    )
    assert await run("/pause #old") == [] and "all of them have finished" in [
        n.message for n in app._notifications
    ]
    fake.status("lead", "failed")  # its agent goes on
    await until(lambda: app.sessions["lead"]["status"] == "failed")
    assert await run("/stop #port", "agent.stop") == []  # first it says that sub goes with it
    await pilot.pause(0.15)
    await run("/stop #port")
    await until(lambda: [m["session"] for m in fake.of("agent.stop")] == ["lead"])
    fake.got.clear()
    await select(app, pilot, "lead")
    assert "delete stop with its 1 agent" in dock(app)
    await pilot.press("delete")
    await pilot.pause(0.15)
    await pilot.press("delete", "escape")
    await until(lambda: [m["session"] for m in fake.of("agent.stop")] == ["lead"])
    fake.status("lead", "done"), fake.status("sub", "done")
    await until(lambda: app.sessions["sub"]["status"] == "done")
    assert await run("/stop all", "agent.stop") == [] and [*app.known()][0] == "main"
    fake.status("lead", "working")
    await settle(pilot, 1)
    assert [*app.known()][:2] == ["main", "lead"]
    add(fake, "side", "idle", parent=None)
    await until(lambda: "side" in app.sessions)
    await app.show_session("side")
    assert await run("/stop all", "agent.stop") == [] and "side has no agents" in told(app)
    add(fake, "far", "working", parent="side", tags=["deep"])
    await until(lambda: "#deep" in app.known())  # the tag means something only in this conversation
    await app.show_session("main")
    assert "far" in app.known() and "#deep" not in app.known()


async def test_keys_that_arrive_together(ui, at_once):  # noqa: F811
    """Each goes to where the one before it has led, also while a long conversation is loaded."""
    step = lambda i: f"# Step {i}\n\n- one `x`\n- two\n\n```python\nx = {i}\n```"
    ui.fake.blocks["main"] = [{"id": f"m{i}", "kind": "text", "md": step(i)} for i in range(150)]
    add(ui.fake, "kid", blocks=[{"kind": "text", "md": "hello"}] * 50)
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.put("half a thought")
    burst(app, "down", "down", "enter", *"go on, kid")
    await until(lambda: app.current == "kid" and box.text == "go on, kid")
    assert app.drafts["main"][0] == "half a thought" and not fake.of("user")
    fake.send("ask", id="q", session="kid", question="Delete the old runs?", options=["yes", "no"], free=True)
    await until(lambda: app.asking)
    box.put("")
    app.type()
    burst(app, *"v1 of them")
    await until(lambda: box.text == "v1 of them")
    assert not fake.of("answer")
    box.put("")
    await settle(pilot)
    burst(app, "left")
    await until(lambda: app.current == "main")
    burst(app, "down")
    await until(lambda: not app.building.locked())
    await settle(pilot)
    assert app.query_one(Dock).open and box.text == "half a thought"


async def test_whom_the_key_in_the_list_writes_to(ui):  # noqa: F811
    """Those of the line where you are, whatever the tag means in the conversation on screen and whatever else your draft names."""
    ui.fake.add("evals", status="background")
    for n in "ab":
        add(ui.fake, f"code-{n}", tags=["review"])
        add(ui.fake, f"eval-{n}", tags=["review"], parent="evals")
    fake, app, pilot = await ui((100, 40))
    for row, who in (
        ("team evals #review", ["eval-a", "eval-b"]),
        ("team main #review", ["code-a", "code-b"]),
        ("code-b", ["code-b"]),
    ):
        fake.got.clear()
        app.query_one(Prompt).put("do it like @code-b please")
        await select(app, pilot, row)
        await pilot.press("@", "enter")
        await until(lambda: len(fake.of("user")) >= len(who))
        assert written(fake) == [(n, "do it like @code-b please") for n in who]
    app.query_one(Prompt).put("@code-a, @code-b: stop")
    await select(app, pilot, "code-b")
    await pilot.press("@")
    assert app.query_one(Prompt).text == "@code-a, @code-b: stop"


async def test_the_way_to_the_jobs(ui):  # noqa: F811
    """The empty message box says how to get to what is below it, where you always begin with the agent on screen. ctrl+down goes there, too, if there is no pane."""
    ui.fake.blocks["main"] = [{"id": "m", "kind": "text", "md": "hello"}]
    fake, app, pilot = await ui((130, 40))
    box = app.query_one("#prompt")
    await until(lambda: "↓ agents " in str(box.placeholder))
    (fake.root / "train.log").write_text("step 1\n")
    fake.sessions["main"]["jobs"] = [job("train", "python train.py", str(fake.root / "train.log"))]
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "↓ agents and jobs" in str(box.placeholder))
    for typed in ("", "half a message"):  # also with something in the box
        await pilot.press(*typed, "ctrl+down")
        await until(
            lambda: app.focused is app.query_one(Dock) and app.query_one(Dock).at == ("agents", "main")
        )
        await pilot.press("down")
        assert app.query_one(Dock).at == ("jobs", ("main", "train"))
        await pilot.press("ctrl+down")
        assert app.typing and box.text == typed
    fake.block(kind="say", md="**3** of 9", pane="progress")
    await until(lambda: "progress" in seen(app))
    for before in [], ["down"]:  # from the message, and from the list
        await pilot.press(*before, "ctrl+down")
        assert app.focused in app.pane.places()
        await pilot.press("ctrl+down")
        assert app.typing and box.text == "half a message"


async def test_from_group_to_group(ui):  # noqa: F811
    """In the list, with shift, as from message to message in the conversation."""
    ui.fake.sessions["main"]["jobs"] = [
        job("train", "make", "/x/train.txt"),
        job("eval", "make", "/x/eval.txt"),
    ]
    for i in range(5):
        add(ui.fake, f"agent{i}", status="working")
    fake, app, pilot = await ui((130, 40))
    for name in "loss", "results":
        fake.block(kind="say", md=name, pane=name)
    await until(lambda: len(app.pane.tiles) == 2)
    box = app.query_one(Dock)
    await pilot.press("down", "home")
    group = lambda: (box.at[0], [r["id"] for r in box.rows if r["id"][0] == box.at[0]].index(box.at))
    seen_ = []
    for key in "shift+down", "shift+down", "shift+down", "end", "shift+up", "shift+up", "shift+up":
        await pilot.press(key)
        seen_.append(group())
    jobs, pane = ("jobs", 0), ("pane", 0)
    assert seen_ == [jobs, pane, pane, ("pane", 1), pane, jobs, ("agents", 0)]
    await pilot.press("shift+up")
    assert app.typing


def whole(app):
    """Nothing is below the edge of the window."""
    return not app.base.max_scroll_y and app.base.query_one(Dock).region.bottom <= app.size.height


async def test_the_list_beside_a_pane_in_a_low_window(ui, tmp_path):  # noqa: F811
    (out := tmp_path / "out.txt").write_text("one\ntwo\nthree\n")
    ui.fake.sessions["main"]["jobs"] = [job("make", "make all", str(out))]
    used = {"input": 90, "cached": 10, "written": 0, "output": 9, "cost": 0.5}
    # its line is broken in the smaller one
    ui.fake.sessions["main"].update(context=500, usage=used, hit=0.9, thinking="high")
    for i in range(6):
        add(ui.fake, f"agent{i}", status="working", tags=["review"] * (i > 3))
    options = ["yes", "no", "tomorrow"]
    ui.fake.asks = [
        {"id": "q", "session": "agent3", "question": "Release 1.2 now?", "options": options, "free": True}
    ]
    fake, app, pilot = await ui((80, 24))
    lines = "\n".join(f"line {i}" for i in range(50))
    fake.block(kind="say", md=f"```\n{lines}\n```", end=True, pane="log")
    await opened(app, "log")
    for size in (80, 24), (40, 12):
        await pilot.resize_terminal(*size)
        await until(lambda size=size: app.size == size and "line 49" in seen(app))
        await pilot.press("down")
        await until(lambda: app.query_one(Dock).at == ("pane", "n1"))  # where you are
        await pilot.press("home")
        for row in app.query_one(Dock).rows:
            part, its = row["id"]
            name = "log" if part == "pane" else its.split("#")[-1] if isinstance(its, str) else its[1]
            await until(lambda name=name: re.search(rf"▌.*{name}", seen(app)))
            await settle(pilot, 1)
            assert whole(app) and framed(app) and "esc back" in seen(app), name
            if name == "agent3":
                assert "Release 1.2 now?" in seen(app) and "1 yes   2 no   3 tomorrow" in seen(app)
            await pilot.press("down")
        await pilot.press("escape")
        await until(lambda: "line 49" in seen(app) and whole(app))  # the pane has its place again
        assert framed(app)


OPTIONS = [
    "Do it online, table after table, which takes nine hours but nobody notices",
    "Stop everything for twenty minutes at night, when hardly anybody is there",
    "Copy to a new database",
    "Drop the old table",
    "Not at all",
]


async def test_all_choices_of_a_question(ui):  # noqa: F811
    """They are there and can be told apart, or it says where they are."""
    fake, app, pilot = await ui((60, 30))
    long = "release the new version 1.2 to all customers and the staging server in"
    fake.ask("q", "Where to?", [f"{long} Europe", f"{long} America", "neither"])
    for size in ((60, 30), (150, 30)):
        await pilot.resize_terminal(*size)
        await until(lambda: all(x in seen(app) for x in ("Europe", "America", "3 neither")) and whole(app))
    await pilot.resize_terminal(60, 11)
    await until(lambda: "America" not in seen(app) and "all of it: /answer" in seen(app) and whole(app))
    fake.send("asked", id="q")
    fake.block(kind="say", md="```\n" + "a line\n" * 50 + "```", end=True, pane="log")
    await opened(app, "log")
    for words in "How shall I migrate the table?", "The migration touches 14 tables. " * 12:
        await pilot.resize_terminal(80, 24)
        fake.ask("q", words, OPTIONS)
        await until(lambda words=words: words[:30] in seen(app) and "a line" in seen(app))
        await settle(pilot)
        assert all(re.search(rf"\b{i + 1} {o[:15]}", seen(app)) for i, o in enumerate(OPTIONS))
        assert ("/answer" in seen(app)) == (len(words) > 99) and whole(app)
        await pilot.resize_terminal(40, 9)  # too low for that, and it says so
        await until(lambda: "1 Do it online" in seen(app) and "/answer" in seen(app) and whole(app))
        fake.send("asked", id="q")
        await until(lambda: "1 Do it online" not in seen(app))


async def test_help_can_be_searched(ui):  # noqa: F811
    fake, app, pilot = await ui((130, 50))
    app.run_command("/help")
    await until(lambda: "In the message box" in seen(app))
    assert "if it is empty, twice to quit" in seen(app)  # a line is as long as there is room for
    burst(app, *"quote")
    await until(lambda: "alt+q" in seen(app) and "ctrl+t" not in seen(app))
    await pilot.press(*["backspace"] * 5, *"/model", "enter")
    await until(lambda: app.typing and app.query_one("#prompt").text == "/model ")


async def test_what_the_line_and_the_list_say_of_agents_below(ui):  # noqa: F811
    runs = lambda name: [job(name, f"make {name}", f"{name}.txt")]
    ui.fake.sessions["main"]["jobs"] = runs("mine")
    add(ui.fake, "lead", "background", tags=["load"], jobs=runs("leads"))
    for n in ("one", "two"):
        add(ui.fake, n, parent="lead")
    add(ui.fake, "ann", "failed", report="no disk", done_at=time.time(), jobs=runs("anns"))
    ui.fake.add("other")
    add(ui.fake, "fine", "done", parent="other", done_at=time.time() - 60)
    ui.fake.blocks["main"] = [{"id": "c", "kind": "agent", "name": "lead", "task": "look"}]
    fake, app, pilot = await ui((140, 40))
    for n in ("one", "two"):
        fake.send("ask", id=n, session=n, question="Which?", options=[], free=True)
    await until(lambda: "lead  1m  waits for 2 agents, 2 ask" in screen(app))
    await pilot.press("down")
    await until(
        lambda: "✗ ann" in dock(app) and all(f"make {x}" in dock(app) for x in ("mine", "leads", "anns"))
    )
    await pilot.press("escape")  # you have seen that ann failed
    app.submit("/agents #load")
    await until(lambda: "esc back" in dock(app) and "make leads" in dock(app))
    assert "make mine" not in dock(app) and "make anns" not in dock(app)
    await pilot.press("escape")
    await app.show_session("other")
    fake.send("asked", id="one"), fake.send("asked", id="two")
    await until(lambda: "1 done" in dock(app))
    assert "failed" not in dock(app)  # ann belongs to main


async def test_the_sum_does_not_fall_when_a_script_has_ended(ui):  # noqa: F811
    ui.fake.spent = 0.75
    ui.fake.sessions["main"]["usage"]["cost"] = 0.25
    fake, app, pilot = await ui()
    await until(lambda: "$0.75" in seen(app))  # with what a script had cost before this window came
    add(fake, "run", parent=None, usage={**fake.sessions["main"]["usage"], "cost": 0.5})
    fake.send("session", session=fake.sessions["run"], spent=1.25)
    await until(lambda: "$1.25" in seen(app))
    fake.send("gone", name="run")
    await until(lambda: "run" not in app.sessions)
    await settle(pilot, 1)
    assert "$1.25" in seen(app)


async def test_a_low_window_keeps_what_you_can_do(ui):  # noqa: F811
    """With more rows than fit, the last line you see is no title without a row, and the keys of the row stay."""
    ui.fake.sessions["main"]["jobs"] = [job(f"b{n}", f"make {n}", "/none") for n in range(3)]
    for n in range(6):
        add(ui.fake, f"a{n}", "working")
    fake, app, pilot = await ui(size=(80, 24))
    rows = [["a", 1], ["b", 2]]
    fake.block(id="p1", kind="table", columns=["x", "y"], rows=rows, total=2, md="| x | y |", pane="loss")
    await until(lambda: app.pane.tiles)
    await settle(pilot)
    app.query_one("#dock").enter()
    await settle(pilot)
    for _ in range(10):
        *shown, keys = [x.strip() for x in dock(app).splitlines()]
        assert all(k in keys for k in ("delete", "enter", "esc")), keys
        assert shown[-4] not in ("agents", "jobs", "pane"), shown
        await pilot.press("down")
        await settle(pilot)


async def test_searching_in_the_list(ui):  # noqa: F811
    """`/` begins it, in agents, jobs and the pane alike, also in what stands in one line with others. Then letters are keys again."""
    for n in range(12):
        ui.fake.add(f"old-{n}", parent="main", status="done", task=f"evaluate model {n}")
        ui.fake.sessions[f"old-{n}"] |= {"done_at": 1.0, "seen": 2.0}
    ui.fake.add(
        "kid", [{"kind": "text", "md": "OF THE KID", "state": "done"}], parent="main", task="train it"
    )
    path = ui.fake.root / "out.txt"
    path.write_text("loss 0.2\n")
    job = {"name": "train", "title": "train.py", "kind": "bash", "since": time.time(), "path": str(path)}
    ui.fake.sessions["main"]["jobs"] = [job]
    fake, app, pilot = await ui((120, 40))
    fake.block(id="p1", kind="table", columns=["a"], rows=[[1]], total=1, pane="training")
    await until(lambda: "p1" in app.pane.tiles)
    box = app.query_one(Dock)
    rows = lambda: [r["id"][1] for r in box.rows]
    await pilot.press("down")
    await until(lambda: box.open and "12 finished" in dock(app))
    before = rows()
    await pilot.press(*"/train")
    await until(lambda: rows() == ["kid", ("main", "train"), "p1"])
    assert "/train▏ 3 found" in dock(app) and not app.query_one("#prompt").text
    await pilot.press("down", "down", "y")
    await until(lambda: app.clipboard.strip() == "a\n1")
    assert "/train 3 found" in dock(app)
    await pilot.press(*"/kid")  # another one
    await until(lambda: rows() == ["kid"])
    await pilot.press("escape")
    await until(lambda: rows() == before)
    assert box.open and box.at == ("agents", "kid")  # where you are
    box.at, box.near = None, rows().index(("main", "train"))  # the row before the job has gone by itself
    await pilot.press("shift+down")
    assert box.at == ("jobs", ("main", "train"))
    await pilot.press(*"/model 7")
    await until(lambda: rows() == ["old-7"])
    await pilot.press("x", "enter")  # nothing has this
    assert box.open and rows() == [] and "0 found" in dock(app)
    app.again.last = None
    await pilot.press("backspace", "enter")
    await until(lambda: app.current == "old-7" and app.typing and not box.find.words)
