"""Looking into subagents and steering them, with real sessions, and with scripted ones where there are many."""

import asyncio
import json
import os
import re
import time
from pathlib import Path

import pytest
from test_review_ui import Fake, burst, put, seen, settle, ui  # noqa: F401
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run, say, screen
from textual.events import Key

from lane.ui.app import Dock, Prompt

SPAWN = {
    "python": "a = agent('review the login code', name='review')\nb = agent('check the database', name='db')"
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
        assert len(dock(app).splitlines()) == 1 and app.typing
        await pilot.press("left")
        await until(lambda: app.current == "main")
        assert app.query_one(Prompt).text == "half a thought"
        assert "the login is fine" not in log(main)  # db was started with it and still works
        await say(app, pilot, "how far are they?")
        await until(lambda: "the login is fine" in log(main))
        assert "the user wrote to your agent review: look at sessions too" in log(main)
        app.query_one(Prompt).text = ""
        await click(app, pilot, ".agent", "db")
        await until(lambda: app.current == "db")
        await pilot.press("down")
        await until(lambda: "✓ review" in dock(app))
        await click(app, pilot, "#dock", "review")
        await until(lambda: app.current == "review")
        await pilot.press("ctrl+pagedown", "ctrl+pageup")
        await until(lambda: app.current == "review")
        await pilot.press("left")
        await until(lambda: app.current == "main")


async def test_pause_steer_and_stop(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(25)"}, "main done"],
            "kid": [{"bash": "sleep 40"}, "changed my way"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "kid" in dock(app))
        await pilot.press("down")
        await until(lambda: "sleep 40" in dock(app))
        await app.show_session("kid")
        await pilot.press("escape")
        await until(lambda: app.session["status"] == "paused")
        assert sup.sessions["main"].status == "working" and "main done" not in log(main)  # still waits for it
        await say(app, pilot, "do it another way")
        await until(lambda: "changed my way" in screen(app))
        await until(lambda: "main done" in texts(main))
        assert "changed my way" in log(main)


async def test_stop_for_good_tells_the_parent(start):  # noqa: F811
    sup = await start(
        {
            "main": [SPAWN, "waiting", "ok1", "ok2"],
            "review": [{"bash": "sleep 40"}],
            "db": [{"bash": "sleep 41"}],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "review" in dock(app) and "db" in dock(app))
        await pilot.press("down")
        await until(lambda: "sleep 41" in dock(app) and "sleep 40" in dock(app))
        await pilot.press("escape")
        await until(lambda: "waiting" in texts(main))
        await say(app, pilot, "/stop review")
        await until(
            lambda: (
                app.sessions["review"]["status"] == "stopped" and app.sessions["db"]["status"] == "working"
            )
        )
        await asyncio.sleep(0.4)
        assert "ok1" not in texts(main)  # you have stopped it, so that starts nothing
        await say(app, pilot, "go on without it")
        await until(lambda: "ok1" in texts(main) and "stopped by the user" in log(main))
        await say(app, pilot, "/stop")
        await until(lambda: any("/stop all ends its agents" in n.message for n in app._notifications))
        await say(app, pilot, "/stop all")
        await until(lambda: app.sessions["db"]["status"] == "stopped" and app.sessions["main"]["rests"])
        assert "ok2" not in texts(main)
        await say(app, pilot, "@review are you there")  # brings it back
        await until(lambda: app.sessions["review"]["status"] == "done")
        assert "are you there" in log(sup.sessions["review"])


async def test_writing_to_a_finished_agent_does_not_start_the_parent(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(20)"}, "main done", "later"],
            "kid": ["first", "the other report"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "main done" in texts(main) and app.session["status"] == "idle")
        await say(app, pilot, "@kid one more thing")
        await until(
            lambda: sup.sessions["kid"].report == "the other report" and sup.sessions["kid"].status == "done"
        )
        await asyncio.sleep(0.6)
        assert "later" not in texts(main) and "the other report" not in log(main)
        await say(app, pilot, "what did it say")
        await until(lambda: "later" in texts(main))
        assert "the other report" in log(main)  # it knows, without having been woken


async def test_questions_of_agents_and_narrow_windows(start):  # noqa: F811
    sup = await start(
        {
            "main": [SPAWN, "ok", "ok", "ok"],
            "review": [{"python": "from lane.api import ask; ask('Really?', ['yes', 'no'])"}, "asked"],
            "db": ["fine"],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "? review" in dock(app))
        assert "Really?" in dock(app) and len(app.screen_stack) == 1  # it takes no keys and covers nothing
        await asyncio.sleep(0.6)
        await say(app, pilot, "@review 1")
        await until(lambda: app.sessions["review"]["status"] == "done")
        assert "'yes'" in log(sup.sessions["review"])
        await pilot.resize_terminal(70, 24)
        await until(lambda: "review" in dock(app))
        assert app.base.query_one("#log").size.height > 8


async def test_agents_ended_in_order_with_many(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "xs = [agent(f'part {i}', name=f'p{i}', tags='parts') for i in range(12)]"},
                *["ok"] * 13,
            ]
        },
        maxAgents=4,
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: (
                len(app.sessions) == 13
                and all(s["status"] == "done" for s in app.sessions.values() if s["parent"])
            ),
            40,
        )
        await until(lambda: "12 done" in dock(app))
        await pilot.press("down")
        await until(lambda: "✓ #parts" in dock(app) and "p3" not in dock(app))
        await pilot.press("down", "enter")
        await until(lambda: "p3" in dock(app))
        assert len(dock(app).splitlines()) <= app.size.height // 2 + 2


async def test_every_agent_is_a_full_agent(start):  # noqa: F811
    """What works on yours works on one that another agent started, also after it has ended."""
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
        await until(lambda: "after restart" in screen(app))
        await asyncio.sleep(0.4)
        assert (
            "later" not in texts(main) and log(kid).count("from main") + log(kid).count('"x"') == 1
        )  # its task ran once
        ids = [
            b["id"] for b in map(json.loads, open(kid.dir / "blocks.jsonl")) if b["kind"] in ("user", "tool")
        ]
        assert len(set(ids)) == len(
            {(b["id"], b["kind"]) for b in kid.blocks.values() if b["kind"] in ("user", "tool")}
        )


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
    """The output of one opens beside the conversation and follows. What has ended stays with how it ended, until the agent hears from you."""
    code = f"a = bg(bash, 'echo started; {WAIT}; echo further; sleep 50', name='train')\nb = bg(bash, 'echo 1 failed; exit 3', name='tests')\nc = bg(bash, 'echo quietly')\nc.wait()"
    sup = await start({"main": [{"python": code}, "ok", "ok", "ok", "ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "exit 3" in dock(app) and "started" in dock(app))
        assert dock(app).index("tests") < dock(app).index("train") and "quietly" not in dock(
            app
        )  # the agent has waited for that one itself
        await select(app, pilot, ("main", "train"))
        assert "[ -e go ]" in dock(app)
        await pilot.press("enter")
        await until(lambda: "started" in seen(app).partition("job train")[2])
        (sup.root / "go").touch()
        await until(
            lambda: "further" in seen(app).partition("job train")[2].partition("/command")[0]
        )  # above the message box
        assert app.query_one(Dock).open
        assert "job train  ended" not in seen(app)
        await pilot.press("delete")
        await until(lambda: "■ train" in dock(app))
        assert "delete" not in dock(app)
        await until(lambda: "job train  ended" in seen(app))
        await pilot.press("escape")
        await say(app, pilot, "thanks")
        await until(lambda: dock(app) == "")


async def test_the_newest_lines_of_each_output_are_in_sight(ui):  # noqa: F811
    fake, app, pilot = await ui((140, 40))
    for name, n in (("short", 3), ("long", 90), ("longer", 90)):
        md = "```\n" + "\n".join(f"{name} {i}" for i in range(n)) + "\n```"
        fake.block(kind="say", md=md, end=True, pane=name, follows=f"{name}.txt")
        add(fake, f"agent-{name}")
    for last in ("down", "escape"):  # with the list open there is less room
        await until(lambda: all(x in seen(app) for x in ("short 0", "short 2", "long 89", "longer 89")))
        await pilot.press(last)
        await settle(pilot, 5)
    await until(lambda: all(x in seen(app) for x in ("short 0", "short 2", "long 89", "longer 89")))


async def test_a_job_that_you_open_comes_into_sight(ui, tmp_path):  # noqa: F811
    jobs = [
        {
            "name": f"job{i}",
            "kind": "shell",
            "title": "make",
            "since": time.time(),
            "path": str(tmp_path / f"b{i}.txt"),
            "ended": None,
            "how": None,
        }
        for i in range(5)
    ]
    ui.fake.sessions["main"]["jobs"] = jobs
    fake, app, pilot = await ui((80, 24))
    for n, j in enumerate(jobs):
        await select(app, pilot, ("main", j["name"]))
        await pilot.press("enter")
        await until(lambda n=n: len(fake.of("show")) > n)
        fake.block(
            kind="say",
            md="```\n" + "\n".join(f"line {i} of {n}" for i in range(50)) + "\n```",
            end=True,
            pane=f"job {j['name']}",
            follows=j["path"],
        )
        await until(lambda n=n: f"line 49 of {n}" in seen(app))


async def test_the_output_of_a_job_stays_closed(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "a = bg(bash, 'for i in $(seq 99); do echo line $i; sleep 0.2; done', name='train')"
                },
                "ok",
                "ok",
            ]
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "line" in dock(app))
        for _ in range(2):  # it comes when you ask for it again
            await select(app, pilot, ("main", "train"))
            await pilot.press("enter")
            await until(lambda: "job train" in seen(app))
            await pilot.press("ctrl+down", "delete")
            await until(lambda: "job train" not in seen(app))
            now = dock(app)
            await until(lambda: dock(app) != now)
            await settle(pilot, 15)
            assert "job train" not in seen(app)


async def test_jobs_of_agents_below_and_without_a_name(ui, tmp_path):  # noqa: F811
    def job(name, title, text=None, file=None, **kw):
        path = tmp_path / f"{file or name}.txt"
        if text is not None:
            path.write_text(text)
        return {
            "name": name,
            "kind": "shell",
            "title": title,
            "since": time.time() - 90,
            "path": str(path),
            "ended": None,
            "how": None,
            **kw,
        }

    ui.fake.sessions["main"]["jobs"] = [
        job("two\nlines", "sleep 5", "", "b3", since=time.time()),
        job("b7", "make all", "1%\r40%\r80%\n\n"),
    ]
    ui.fake.sessions["main"]["ended"] = [
        job("odd", "exec x", "", ended=time.time(), how="an exit code that is not known")
    ]
    add(
        ui.fake,
        "kid",
        jobs=[job("server", "uvicorn app", "\x1b[2Jlistens\n", "b1")],
        ended=[job("old", "make", "x", "b2", ended=time.time(), how="exit 1")],
    )
    add(ui.fake, "own", parent=None, jobs=[job("other", "sleep 9", "", "b9")])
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
    fake.sessions["main"]["jobs"] = [
        {
            "path": str(tmp_path / "log"),
            "name": "j",
            "title": "make",
            "kind": "shell",
            "since": time.time(),
            "ended": None,
            "how": None,
        }
    ]
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "click red" in dock(app))
    raw = "".join(strip.render(app.console) for strip in app.screen._compositor.render_strips())
    assert (
        "52;c" not in raw
        and "a.example" not in raw
        and "[2J" not in raw
        and re.search(r"\x1b\[[\d;]*\b31\b", raw)
    )


async def test_code_that_is_no_text(ui):  # noqa: F811
    ui.fake.add(
        "kid",
        [{"kind": "tool", "tool": "python", "args": {"code": ["import os"]}, "state": "running"}],
        parent="main",
        status="working",
    )
    fake, app, pilot = await ui()
    await pilot.press("down")
    await until(lambda: "kid" in dock(app) and "import os" in dock(app))
    assert not app.told


async def test_a_plugin_adds_a_line(start):  # noqa: F811
    from rich.text import Text

    from lane.ui import api

    sup = await start()
    sup.new()
    done = []
    async with Run(sup) as (app, pilot):
        n = len(api.docks)
        api.dock("todo")(
            lambda: (
                Text("todo 2"),
                [{"text": Text(x), "do": lambda x=x: done.append(x)} for x in ("milk", "eggs")],
            )
        )
        try:
            await until(lambda: "todo 2" in dock(app))
            await pilot.press("down", "down", "down", "enter")  # past main
            assert done == ["eggs"] and app.typing
        finally:
            del api.docks[n:]


async def test_a_question_can_be_withdrawn(start):  # noqa: F811
    """Also when the cell that asks has gone to the background and the agent's turn is over."""
    ask = {"python": {"code": "from lane.api import ask; ask('Drop it?', ['yes', 'no'])", "wait": 0.3}}
    sup = await start(
        {
            "main": [
                {"python": "a = agent('x', name='kid', tags='careful')\nb = agent('y', name='kid2')"},
                *["ok"] * 5,
            ],
            "kid": [{"python": "from lane.api import ask; ask('Really?')"}, "went on"],
            "kid2": [ask, "I wait for you", "went on"],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: (
                len(sup.asks) == 2
                and sup.sessions["kid2"].status == "idle"
                and sup.sessions["kid2"].waiting_for
            )
        )
        for name in ("kid", "kid2"):
            await say(app, pilot, f"/pause {name}")
            await until(lambda name=name: app.sessions[name]["status"] == "paused")
        assert not sup.asks and not app.asking
        await asyncio.sleep(1)
        assert app.sessions["kid"]["status"] == app.sessions["kid2"]["status"] == "paused"
        await say(app, pilot, "@kid @kid2 go on")
        await until(lambda: all(app.sessions[n]["status"] == "done" for n in ("kid", "kid2")))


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
        t = time.time()
        await pilot.press("down")
        await until(lambda: "esc back" in dock(app))
        assert time.time() - t < 0.9  # not with the next tick, which comes each second
        assert "▌○ main" in dock(app) and "tab next: 1 failed" in dock(app)  # you always land where you are
        app.draw_panels()
        app.draw_panels()
        assert "tab next: 1 failed" in dock(app)  # also after a while
        await pilot.press("tab")
        await until(lambda: "529 overloaded" in dock(app) and "▌  ✗ review" in dock(app))
        await pilot.press("escape")
        await until(lambda: "✗" not in dock(app))  # you have seen it
        await pilot.press("down", "down")
        await until(lambda: "▌  ✗ review" in dock(app))
        await pilot.press("@", *"go on", "enter")
        await until(lambda: app.sessions["review"]["status"] == "done" and "better now" in dock(app))


async def test_tags_group_agents(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "xs = [agent('t', name=n, tags='#careful look') for n in 'ab']\nc = agent('t', name='c', tags=['port', 'careful look'], fork=True)\nd = agent('t', name='d')"
                },
                {
                    "python": "from lane.api import everyone\n[a.name for a in me.agents.tagged('careful look')], me.agents.tagged('port'), [x['tags'] for x in everyone()]"
                },
                *["ok"] * 9,
            ],
            **{n: [{"bash": "sleep 30"}, "fine"] for n in "abcd"},
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "ok" in texts(main))
        out = " ".join(log(main).replace("\\n", " ").split())
        assert "(['a', 'b', 'c'], [<agent c #port #careful-look: " in out and "[[], ['careful-look'], " in out
        await say(app, pilot, "/agents #port")
        await until(lambda: "esc back" in dock(app))
        assert "#port" in dock(app) and " d " not in dock(app) and len(app.query_one(Dock).rows) == 1
        await pilot.press("escape")
        await until(
            lambda: all(
                any(b.get("state") == "running" for b in sup.sessions[n].blocks.values()) for n in "abc"
            )
        )  # else they read it at once
        await say(app, pilot, "@#careful-look use python 3.12")
        await until(lambda: all([b["text"] for b in app.unread(n)] == ["use python 3.12"] for n in "abc"))
        assert not app.unread("main") and not app.unread("d")
        await twice(app, pilot, "/stop #careful-look")
        await until(lambda: all(app.sessions[n]["status"] == "stopped" for n in "abc"))
        assert app.sessions["d"]["status"] == "working"
        await say(app, pilot, "@#nobody hello")
        assert app.query_one(Prompt).text == "@#nobody hello"  # not sent to somebody else


async def test_pause_all_is_also_for_the_one_you_talk_to(start):  # noqa: F811
    sup = await start(
        {"main": [SPAWN, "waiting", "woke up"], "review": ["all is fine"], "db": [{"bash": "sleep 40"}]}
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "waiting" in texts(main) and app.sessions["review"]["status"] == "done")
        await say(app, pilot, "/pause all")
        await until(
            lambda: (
                [app.sessions[n]["status"] for n in ("main", "review", "db")] == ["paused", "done", "paused"]
            )
        )
        await asyncio.sleep(0.4)
        assert "woke up" not in texts(main)  # though nobody is left whose report it would wait for
        await say(app, pilot, "go on")
        await until(lambda: "woke up" in texts(main) and "all is fine" in log(main))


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


@pytest.mark.parametrize("how", ["restart", "dies"])
async def test_a_paused_agent_stays_paused_in_a_new_process(start, how):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')\na.wait(40)"}, "main done"],
            "kid": [{"bash": "sleep 30"}, "went on"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: (
                "kid" in sup.sessions
                and any(b.get("tool") == "bash" for b in sup.sessions["kid"].blocks.values())
            )
        )
        await say(app, pilot, "/pause kid")
        kid = sup.sessions["kid"]
        await until(lambda: kid.status == "paused")
        app.send("restart", session="kid") if how == "restart" else kid.proc.kill()
        await until(lambda: len(kid.starts) == 2 and kid.status != "starting")
        await asyncio.sleep(1)
        assert kid.status == "paused" and "main done" not in texts(main)  # not reported as finished
        await say(app, pilot, "@kid go on")
        await until(lambda: "main done" in texts(main))
        assert "went on" in log(main)


async def test_a_question_withdrawn_while_the_agent_does_something_else(start):  # noqa: F811
    ask = {"python": {"code": "from lane.api import ask; ask('Drop it?', ['yes', 'no'])", "wait": 0.3}}
    sup = await start(
        {"main": [{"python": "a = agent('x', name='kid')"}, *["ok"] * 5], "kid": [ask, "slow", "went on"]}
    )
    fast = sup.fake_model

    async def model(s, body, emit):
        out = await fast(s, body, emit)
        if out["message"]["content"] == "slow":
            await asyncio.sleep(20)
        return out

    sup.fake_model = model
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: sup.asks and any(t.get_name() == "model" for t in sup.sessions["kid"].calls.values())
        )
        await say(app, pilot, "/pause kid")
        await asyncio.sleep(2)
        assert app.sessions["kid"]["status"] == "paused" and "went on" not in texts(sup.sessions["kid"])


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


async def test_an_agent_ends_with_its_paused_agents(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('x', name='kid')"}, *["ok"] * 9],
            "kid": [{"python": "a = agent('y', name='sub')"}, "I wait"],
            "sub": [{"bash": "sleep 30"}],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "sub" in sup.sessions and sup.sessions["sub"].status == "working")
        await say(app, pilot, "/pause sub")
        await until(lambda: sup.sessions["sub"].status == "paused")
        await say(app, pilot, "/stop kid")
        await until(
            lambda: (
                "enter again to stop all 2 agents of main: kid, sub"
                in [n.message for n in app._notifications]
            )
        )
        assert app.sessions["kid"]["status"] != "stopped"
        await pilot.pause(0.15)
        await pilot.press("enter")
        await until(lambda: app.sessions["kid"]["status"] == "stopped")
        assert app.sessions["sub"]["status"] == "stopped"


async def test_pause_holds_one_and_again_those_below(ui):  # noqa: F811
    for name, parent in (("lead", "main"), ("a", "lead"), ("b", "a")):
        add(ui.fake, name, "working", parent=parent)
    add(ui.fake, "old", "done", parent="lead")
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    held = lambda: [m["session"] for m in fake.of("stop") if m.get("hold")]
    box.text = "/pause lead"
    await pilot.press("enter")
    await settle(pilot, 1)
    assert held() == ["lead"] and box.text == "/pause lead"
    await pilot.pause(0.15)
    await pilot.press("enter")
    await until(lambda: held() == ["lead", "lead", "a", "b"])
    box.text = "/pause a"
    await pilot.press("enter")
    await settle(pilot, 1)
    await pilot.press(*"ok")  # you meant only that one, and go on writing
    assert box.text == "ok" and held()[4:] == ["a"]


async def test_delete_says_what_goes_with_it(ui):  # noqa: F811
    for name, parent in (("lead", "main"), ("a", "lead")):
        add(ui.fake, name, "working", parent=parent)
    fake, app, pilot = await ui()
    await pilot.press("down", "down", "delete", "delete")  # held down
    await settle(pilot, 1)
    assert not fake.of("agent.stop") and "delete again to stop all 2 agents of main: lead, a" in [
        n.message for n in app._notifications
    ]
    await pilot.pause(0.15)
    await pilot.press("delete")
    await until(lambda: [m["session"] for m in fake.of("agent.stop")] == ["lead"])
    await pilot.press("down", "delete")  # nothing is below this one
    await until(lambda: [m["session"] for m in fake.of("agent.stop")] == ["lead", "a"])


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
    await until(lambda: "enter again to stop main and all its 3 agents: main, lead, other, a" in told(app))
    assert not fake.of("end")


async def test_a_key_that_is_held_down_is_one_press(ui):  # noqa: F811
    for name, parent in (("lead", "main"), ("a", "lead")):
        add(ui.fake, name, "working", parent=parent)
    fake, app, pilot = await ui()

    async def hold(key):  # as a keyboard does it
        await pilot.press(key)
        await pilot.pause(0.4)
        for _ in range(9):
            app.post_message(Key(key, None))
            await asyncio.sleep(0.03)
        await pilot.pause(0.2)

    await pilot.press("down", "down")
    await hold("delete")
    assert not fake.of("agent.stop") and len(told(app)) == 1
    await pilot.press("escape")
    app.query_one(Prompt).text = "/pause lead"
    await hold("enter")
    assert {m["session"] for m in fake.of("stop")} == {"lead"}


async def test_a_team_that_stands_still_looks_like_it(ui):  # noqa: F811
    for name, parent, tags in (("lead", "main", ()), ("a", "lead", ["port"]), ("b", "lead", ["port"])):
        add(ui.fake, name, "paused" if tags else "background", parent=parent, tags=tags)
    fake, app, pilot = await ui()
    await until(lambda: "○ lead" in dock(app) and "◌" not in dock(app))
    await pilot.press("down")
    await until(lambda: "waits for 2 agents, 2 paused" in dock(app) and "‖ #port" in dock(app))
    fake.status("a", "working")
    await until(lambda: "waits for 2 agents, 1 paused" in dock(app))
    await pilot.press("escape")
    await until(lambda: "◌ " in dock(app))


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


def test_tags_as_people_write_them():
    from lane.core.supervisor import words

    assert (
        words("review, second pass")
        == words(["review", "#second  pass", "review"])
        == ["review", "second-pass"]
    )
    assert words(None) == words("") == words([" , "]) == []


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
    """A conversation of yours and an agent of yours that wait for theirs: not that of work in the line of agents."""
    ui.fake.sessions["main"].update(status="background")
    add(ui.fake, "lead", "background", began=time.time())
    add(ui.fake, "kid", parent="lead")
    add(ui.fake, "second", "working", parent=None)
    fake, app, pilot = await ui((140, 30))
    await until(lambda: "second" in dock(app))
    assert "○ main" in dock(app) and "○ lead" in dock(app) and "◌ second" in dock(app), dock(app)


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
    fake.send(
        "ask",
        id="q",
        session="port-11",
        question="Drop the old API or keep both of them for a while?",
        options=["drop", "keep"],
        free=True,
    )
    await until(lambda: "? port-11: Drop" in dock(app))
    line = dock(app)
    assert "\n" not in line and "✗ port-05" in line and line.endswith("◌ #port"), line
    assert "waits for 44 agents" in seen(app)
    # one card for all of them
    assert (
        len(app.items()) == 1
        and "#port" in screen(app)
        and "✗ port-05" in screen(app)
        and "port-20" not in screen(app)
    )
    # the list
    await pilot.press("down", "tab")
    await settle(pilot)
    await pilot.press("tab")  # the one that has failed came first
    await settle(pilot)
    assert (
        "38 waiting" in dock(app)
        and any(x.startswith("▌") and "? port-11" in x for x in dock(app).splitlines())
        and "1 drop" in dock(app)
    ), dock(app)
    assert app.query_one("#log").size.height >= 5
    await pilot.pause(0.6)
    await pilot.press("2")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "keep"
    # reading all answers below each other
    await pilot.press("escape")
    await say(app, pilot, "/fold agent")
    await until(lambda: "port 49" in "\n".join(str(app.text_of(w.data)) for w in app.items()))


async def test_a_team_that_asks(ui):  # noqa: F811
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
    await pilot.pause(0.6)
    await pilot.press("8")
    await until(lambda: fake.of("answer"))
    await app.show_session("b")
    await until(lambda: "May b go?" in seen(app))
    assert "1 8" not in seen(app)  # "1" is the choice of this name, as in the list
    await pilot.pause(0.6)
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
    add(
        ui.fake,
        "kid",
        "background",
        jobs=[
            {
                "name": "b1",
                "kind": "shell",
                "title": "make",
                "since": time.time(),
                "path": "/none",
                "ended": None,
                "how": None,
            }
        ],
    )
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


async def test_long_names_in_few_columns(ui):  # noqa: F811
    """Each agent has one row in the card, and in the list the end of its name, which tells it from the others."""
    names = [f"review-distributed-sampler-{i:02}" for i in range(12)]
    for n in names:
        add(
            ui.fake,
            n,
            "working",
            [{"kind": "text", "md": "", "reasoning": "who calls this " * 30}],
            tags=["review"],
        )
    ui.fake.blocks["main"] = [{"id": n, "kind": "agent", "name": n, "task": "review it"} for n in names]
    _, app, pilot = await ui((40, 40))
    await settle(pilot)
    assert app.items()[0].size.height <= 8, screen(app)  # its head and six of them
    await pilot.press("down")
    await until(lambda: all(f"-{i:02}" in dock(app) for i in range(12)))
    assert "12 working" in dock(app)


async def test_a_large_team_shows_who_needs_you(ui):  # noqa: F811
    """Its members at work are a number until you unfold it; tab goes from one that needs you to the next."""
    for i in range(30):
        add(
            ui.fake,
            f"r-{i:02}",
            "failed" if i == 20 else "working",
            tags=["review"],
            **({"done_at": time.time()} if i == 20 else {}),
        )
    ui.fake.asks = [
        {"id": f"q{i}", "session": f"r-{i:02}", "question": "which port?", "options": [], "free": True}
        for i in (7, 25)
    ]
    _, app, pilot = await ui((100, 40))
    await settle(pilot)
    await pilot.press("down")
    await until(lambda: "27 working" in dock(app) or "28 working" in dock(app) or "29 working" in dock(app))
    assert all(f"r-{i:02}" in dock(app) for i in (7, 20, 25)) and "r-08" not in dock(app)
    at = []
    for _ in range(3):
        await pilot.press("tab")
        await pilot.pause(0.05)
        at.append(app.query_one("#dock").at)
    assert len(set(at)) == 3


async def test_the_model_and_how_much_it_thinks(ui):  # noqa: F811
    more = {"levels": ["low", "high", "xhigh"], "thinking": "high"}
    add(ui.fake, "docs", model="zai/glm-5.4", **more)
    add(
        ui.fake,
        "port",
        "done",
        model="hub/org/a-model-with-quite-a-long-name-1214",
        **{**more, "thinking": "xhigh"},
    )
    add(ui.fake, "plain", model="x/no-levels", levels=["off"], thinking="off")
    add(ui.fake, "broken", "failed", model="zai/glm-5.4", report="no disk", done_at=time.time(), **more)
    _, app, pilot = await ui((140, 30))
    await pilot.press("down")
    await until(lambda: "glm-5.4 • high" in dock(app))
    lines = {x.split()[1]: x.rstrip() for x in dock(app).splitlines() if len(x.split()) > 1}
    assert "a-model-with-quite-a-long-n… • xhigh" in lines["port"] and re.search(
        r"no-levels +\d+[sm]$", lines["plain"]
    )  # the time at the very end
    assert (
        lines["docs"].index("glm") == lines["port"].index("a-model") == lines["plain"].index("no-levels") > 60
    )  # one below the other
    colours = {}
    for y in range(app.query_one("#dock").size.height):
        for x in app.query_one("#dock").render_line(y):
            if x.text.strip() in "◌✓✗" and x.text.strip() or x.text.strip() in ("high", "xhigh"):
                colours.setdefault(x.text.strip(), []).append(x.style.color.name)
    assert (
        set(colours["high"]) == {"magenta"}
        and colours["xhigh"] == colours["✓"] == ["bright_magenta"]
        and "magenta" in colours["◌"]
        and colours["✗"] == ["red"]
    )
    await pilot.resize_terminal(70, 30)
    await until(
        lambda: (
            "docs" in dock(app)
            and "glm-5.4 • high" not in "\n".join(x for x in dock(app).splitlines() if "docs" in x)
        )
    )


async def test_the_closed_line_by_width(ui):  # noqa: F811
    add(ui.fake, "docs")
    for n in ("review-auth", "cookies", "tokens"):
        add(ui.fake, n)
    add(ui.fake, "tests", "failed", report="x", done_at=time.time())
    add(
        ui.fake,
        "old",
        "done",
        [{"kind": "text", "md": "looking"}, {"kind": "text", "md": "fine"}],
        report="fine",
        done_at=time.time() - 60,
    )  # you never wrote to it
    fake, app, pilot = await ui((120, 30))
    fake.send(
        "ask",
        id="q",
        session="docs",
        question="Rewrite **README.md** or only fix the dead links?",
        options=["rewrite"],
        free=True,
    )
    await until(lambda: "? docs" in dock(app))
    assert (
        dock(app).strip()
        == "agents  ? docs: Rewrite README.md or only fix the dead links?   ✗ tests   ◌ review-auth  cookies  tokens"
    )
    await pilot.resize_terminal(70, 30)
    await until(lambda: "◌ 3" in dock(app))
    assert dock(app).strip().startswith("agents  ? docs: Rewrite README.md or only ") and dock(
        app
    ).strip().endswith("…   ✗ tests   ◌ 3")
    fake.sessions["tokens"].update(status="done", report="## Result\nNothing **leaks**.", done_at=time.time())
    fake.send("session", session=fake.sessions["tokens"])
    fake.send("asked", id="q")
    await until(lambda: "● tokens: Nothing leaks." in dock(app))


async def test_many_conversations_of_your_own_in_the_closed_line(ui):  # noqa: F811
    names = ["main", "tests-frontend", "docs-review", "release", *(f"run-{i}" for i in range(12))]
    for n in names[1:]:
        add(ui.fake, n, "working" if n[:3] == "run" else "idle", parent=None)
    fake, app, pilot = await ui((150, 30))
    for width in (150, 100, 60):
        await pilot.resize_terminal(width, 30)
        await until(lambda w=width: app.size.width == w and "main" in dock(app))
        await settle(pilot)
        line = dock(app).strip()
        there = [n for n in names if re.search(rf"\b{n}\b", line)]
        n = len(names) - len(there)
        assert (
            there == names[: len(there)]
            and re.search(rf"\+{n} ◌ {min(n, 12)}$", line)
            and width - 20 < len(line) <= width
        ), line


async def test_a_text_that_is_cut_has_one_ellipsis_and_no_marks(ui):  # noqa: F811
    add(
        ui.fake,
        "kid",
        "done",
        report="x",
        done_at=time.time(),
        blocks=[
            {
                "kind": "text",
                "md": "| input | result |\n|---|---|\n| 1 | 2 |\n\n" + "All **rows** are right. " * 30,
            }
        ],
    )
    fake, app, pilot = await ui((130, 30))
    await until(lambda: "● kid: All rows are right." in dock(app))
    for width in range(60, 112, 3):
        await pilot.resize_terminal(width, 30)
        await until(lambda w=width: app.size.width == w)
        await settle(pilot, 1)
        assert "……" not in dock(app)


async def test_place_and_folds_survive_a_visit(ui):  # noqa: F811
    add(ui.fake, "kid", blocks=[{"kind": "text", "md": "hello"}])
    ui.fake.blocks["main"] = [
        {
            "id": f"m{i}",
            "kind": "tool",
            "tool": "bash",
            "args": {"script": f"echo {i}\nls\nls\nls\nls -last"},
            "state": "done",
        }
        for i in range(200)
    ]
    fake, app, pilot = await ui()
    log_ = app.query_one("#log")
    app.goto(app.items()[-60])
    await settle(pilot)
    await pilot.press("enter", "escape")
    await settle(pilot)
    log_.release_anchor()
    log_.scroll_to(y=log_.max_scroll_y - 150, animate=False)
    await settle(pilot)
    app.query_one(Prompt).text = "a draft"
    look = lambda: [
        x[:97] for x in seen(app).splitlines()[:20]
    ]  # without the scrollbar: not all of it is loaded again
    before = look()
    for how in (["down", "down", "enter"], ["ctrl+pagedown"]):
        await pilot.press(*how)
        await until(lambda: app.current == "kid")
        await until(lambda: "main › kid" in seen(app))
        assert app.typing
        await pilot.press("left")
        await until(lambda: app.current == "main")
        await settle(pilot)
        assert look() == before and app.query_one(Prompt).text == "a draft"
    assert not next(w for w in app.items() if w.data["id"] == "m140").folded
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


async def test_who_gets_a_message(ui):  # noqa: F811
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
    assert await to(" @tests one\ntwo") == [("tests", "one\ntwo")]
    assert await to("@tests\n    a = 1\n    b = 2") == [("tests", "    a = 1\n    b = 2")]
    for text in ("@Tests", "@tests,@docs"):  # nothing but names
        assert await to(text) == [] and box.text == text + " "
    assert await to("@all use it") == [
        ("tests", "use it"),
        ("docs", "use it"),
        ("held", "use it"),
    ]  # not those that have finished
    assert await to("@#port use it") == [("tests", "use it")]  # nor here
    assert await to("@old use it") == [("old", "use it")]
    assert "sent to old" in [n.message for n in app._notifications]
    fake.status("tests", "failed")
    assert ("tests", "go on") in await to("@all go on")  # one that failed has not finished
    fake.status("tests", "working")
    assert await to("@src/x.py look") == [("main", "@src/x.py look")]
    said = lambda: [n.message for n in app._notifications]
    assert "sent to main" not in str(said())
    assert await to("@tets look") == [("main", "@tets look")] and "no agent tets; sent to main" in said()
    assert (
        await to("@tests @nobody look") == [("tests", "@nobody look")]
        and "no agent nobody; sent to tests" in said()
    )
    assert await to("@tests later", "alt+enter") == [("tests", "later")] and fake.of("user")[0]["later"]
    fake.send("ask", id="q", session="tests", question="Which?", options=["one", "two"], free=True)
    await until(lambda: "Which?" in dock(app))
    await pilot.pause(0.6)
    assert await to("@tests @docs 2") == [("tests", "2"), ("docs", "2")] and not fake.of(
        "answer"
    )  # for several: no answer
    assert await to("@tests 2") == [] and fake.of("answer")[0]["answer"] == "two"
    box.text = "a draft"
    await pilot.press("down", "down", "@")
    assert box.text == "@#port a draft" and app.typing  # the line of the team
    box.text = "a draft"
    await pilot.press("down", "down", "down", "@")
    assert box.text == "@tests a draft" and app.typing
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


async def test_only_names_that_reach_somebody_are_offered(ui):  # noqa: F811
    ui.fake.add("other")
    fake, app, pilot = await ui()
    assert [*app.known()] == ["main", "other"]
    ui.fake.add("kid", parent="other", tags=["port"])
    fake.send("session", session=fake.sessions["kid"])
    await until(lambda: "kid" in app.sessions)
    assert [*app.known()] == ["main", "other", "kid"]  # its tag means nothing in this conversation
    await app.show_session("other")
    assert [*app.known()] == ["main", "other", "kid", "#port", "all"]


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


@pytest.mark.parametrize("where", ["here", "ssh", "tmux", "herdr"])
async def test_the_desktop_says_what_happened(ui, monkeypatch, tmp_path, where):  # noqa: F811
    """This one, or over ssh that of your terminal, and only while you look at something else; the text cannot end the signal."""
    tool, out = tmp_path / ("bin/herdr" if where == "herdr" else "bin/notify-send"), tmp_path / "told"
    tool.parent.mkdir()
    tool.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {out}\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    for k in ("LANE_NO_DESKTOP", "SSH_CONNECTION", "TMUX", "HERDR_ENV", "HERDR_BIN_PATH"):
        monkeypatch.delenv(k, raising=False)
    for k in {
        "here": [],
        "ssh": ["SSH_CONNECTION"],
        "tmux": ["SSH_CONNECTION", "TMUX"],
        "herdr": ["SSH_CONNECTION", "HERDR_ENV"],
    }[where]:
        monkeypatch.setenv(k, "x")
    fake, app, pilot = await ui()
    sent = []
    monkeypatch.setattr(app, "to_terminal", sent.append)

    async def turn():
        fake.status("main", "working")
        fake.block(kind="text", md="All tests pass.\x1b\\\x07 Bye")
        fake.status("main", "idle")
        fake.send("ring", title="main has finished", text="All tests pass.\x1b\\\x07 Bye", urgent=False)
        await settle(pilot)

    await turn()
    assert not sent and not out.exists()
    app.app_focus = False
    await turn()
    await until(lambda: sent or out.exists() and "Bye" in out.read_text())
    said = sent[0] if sent else out.read_text()
    assert (
        "main has finished" in said
        and "All tests pass." in said
        and out.exists() == (where in ("here", "herdr"))
    )
    if sent:
        assert "\x07" not in said and said.count("\x1b") == {"ssh": 2, "tmux": 6}[where]


async def test_what_can_be_clicked(ui):  # noqa: F811
    for name, tag in (("tests", "port"), ("docs", "text")):
        add(ui.fake, name, tags=[tag])
    fake, app, pilot = await ui()

    async def at(word):
        await settle(pilot, 1)
        y, line = next((y, x) for y, x in reversed(list(enumerate(seen(app).splitlines()))) if word in x)
        await pilot.click(offset=(line.index(word) + 1, y))
        await settle(pilot, 1)

    await pilot.press("down", "end")
    await at("#text")  # a tag below the rows
    assert [r["id"][1] for r in app.query_one(Dock).rows] == ["docs"] and app.query_one(Dock).open
    await at("thinks")  # the row itself
    assert app.current == "docs" and app.typing
    await at("main ›")  # the path in the rule
    assert app.current == "main"
    fake.send("ask", id="q", session="main", question="Which?", options=["one", "two"], free=True)
    await at("2 two")
    assert fake.of("answer")[0]["answer"] == "two"


async def test_you_see_when_an_agent_is_answered_again(ui):  # noqa: F811
    add(ui.fake, "docs")
    fake, app, pilot = await ui()
    fake.block("docs", id="t", kind="text", state="running")
    fake.send("delta", session="docs", block="t", note="It is busy. Trying again", again=time.time() + 40)
    await pilot.press("down")
    await until(lambda: re.search(r"docs .*busy. Trying again in \d+ s", seen(app)))
    fake.send("delta", session="docs", block="t")
    await until(lambda: "Trying again" not in seen(app))


async def test_how_a_team_that_has_failed_goes_on(ui):  # noqa: F811
    add(ui.fake, "docs")
    fake, app, _ = await ui()
    fake.status("main", "failed")
    await until(lambda: "main failed" in seen(app))
    assert "go on" not in seen(app)
    fake.status("docs", "failed")
    await until(lambda: "@all go on" in seen(app))


async def test_a_silent_agent_is_called_quiet(ui):  # noqa: F811
    from lane.ui import agents

    add(
        ui.fake,
        "slow",
        blocks=[{"kind": "tool", "tool": "bash", "args": {"script": "make all"}, "state": "running"}],
    )
    fake, app, pilot = await ui()
    await pilot.press("down")
    await until(lambda: "$ make all" in dock(app))
    assert "quiet" not in dock(app)
    agents.signs["slow"] = time.time() - 250
    await until(lambda: "quiet 4m  $ make all" in dock(app))
    fake.block("slow", kind="tool", tool="bash", args={"script": "make more"}, state="running")
    await until(lambda: "$ make more" in dock(app) and "quiet" not in dock(app))
    fake.status("main", "working")
    await until(lambda: "main working" in seen(app))
    assert "quiet" not in seen(app)
    agents.signs["main"] = time.time() - 250
    await until(lambda: re.search(r"main working \d+s  quiet 4m", seen(app)))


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


async def test_escape_declines_the_question_on_screen_and_nothing_else(start):  # noqa: F811
    """The cells that ask are in the background: the turn is over, and the agent hears of the one that you declined."""
    code = "import time\nfrom lane.api import ask, bg\nfor q in ['Release?', 'Tell them?']: bg(lambda q=q: print(q, ask(q, ['yes', 'no'])), name=q[:4]); time.sleep(0.3)"  # one after the other
    sup = await start(
        {"main": [{"python": code}, "I wait", "I heard", {"python": "ask('And now?')"}, "never"]}
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: s.status == "idle" and len(app.asking) == 2)
        await pilot.pause(0.6)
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
        await pilot.pause(0.6)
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


async def test_what_you_type_at_a_question(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    fake.send(
        "ask", id="a", session="main", question="Delete all?", options=["accept", "decline"], free=False
    )
    await until(lambda: "Delete all?" in seen(app))
    await pilot.pause(0.6)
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
    await pilot.pause(0.6)
    await pilot.press("!")
    await until(lambda: "! runs it; as an answer: /answer !…" in seen(app))
    box.put("")
    await say(app, pilot, "/answer !important: call me")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "!important: call me" and not fake.of("bash")


async def test_a_question_that_may_be_from_several(ui):  # noqa: F811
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
    await pilot.pause(0.6)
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
    await pilot.press("delete")
    await until(lambda: not app.asking)
    assert [(m["id"], m["answer"]) for m in fake.of("answer")[1:]] == [("q", "decline"), ("p", "decline")]


async def test_a_name_alone_is_not_a_message(ui):  # noqa: F811
    add(ui.fake, "tests")
    fake, app, pilot = await ui()
    await pilot.press("down", "down", "@", "enter")
    await settle(pilot)
    assert not fake.of("user") and app.query_one(Prompt).text == "@tests "
    await say(app, pilot, "@README.md")  # no agent
    await until(lambda: fake.of("user"))


async def test_the_closed_line_is_never_cut(ui):  # noqa: F811
    from lane.ui import agents

    fake, app, pilot = await ui((70, 24))
    now = time.time()
    many = {"waiting": 10, "paused": 5, "failed": 5, "working": 10, "idle": 7, "stopped": 5, "done": 4}
    for name, n in many.items():
        for i in range(n):
            app.sessions[f"{name}{i}"] = {
                **app.sessions["main"],
                "name": f"{name}{i}",
                "parent": "main",
                "status": name,
                "done_at": now,
                "report": "漢字" * 40,
            }
    line = agents.closed(agents.tree(), 68)
    assert line.cell_len <= 68 and line.plain.endswith("10 waiting"), line.plain
    for name in [n for n in app.sessions if n not in ("main", "done0")]:
        del app.sessions[name]
    assert (
        agents.closed(agents.tree(), 68).plain.endswith("1 done")
        and agents.closed(agents.tree(), 68).cell_len <= 68
    )
    app.asking["q"] = {"id": "q", "session": "done0", "question": "漢字" * 40}
    assert agents.closed(agents.tree(), 68).cell_len <= 68
    app.asking.clear()


async def test_agents_below_folded_ones_are_folded_with_them(ui):  # noqa: F811
    for i in range(8):
        add(ui.fake, f"p{i}", "done", tags=["port"])
        for k in range(2):
            add(ui.fake, f"p{i}-{k}", "done" if i else "paused", parent=f"p{i}")
    fake, app, pilot = await ui()
    await pilot.press("down")
    ids = lambda: [r["id"][1] for r in app.query_one(Dock).rows]
    await until(
        lambda: ids() == ["main", "team main #port", "p0", "p0-0", "p0-1"]
    )  # what is paused, and the one above it
    await pilot.press("down", "enter")
    await until(lambda: len(ids()) == 26)
    await pilot.press("enter")
    await until(lambda: len(ids()) == 5)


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
        await say(app, pilot, "/close")
        told = lambda: " ".join(n.message for n in app._notifications)
        await until(lambda: "your only conversation" in told())
        await say(app, pilot, "/new side")
        await until(lambda: app.current == "side" and "main  side" in dock(app))
        await say(app, pilot, "go")
        await until(lambda: "both at work" in screen(app) and "◌ review" in dock(app))
        assert [x for x in dock(app).split() if x not in ("◌", "○")][:3] == [
            "agents",
            "main",
            "side",
        ]  # yours first, then the agents
        await say(app, pilot, "/close review")
        await until(lambda: "not a conversation of your own" in told())
        await pilot.press("down")
        await until(lambda: "esc back" in dock(app) and "fix the parser" in dock(app))
        assert re.search(r"side +go +\S", dock(app))  # how it began, also while it has something else to say
        assert "delete" not in dock(app)  # a conversation of your own ends only with /close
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


async def test_closing_twice_leaves_the_last_one(start):  # noqa: F811
    sup = await start()
    sup.new(), sup.new("side")
    go, end = asyncio.Event(), sup.end

    async def slow(s, why="stopped"):  # as if it sat in a long call into C code
        s.closing = why
        await go.wait()
        await end(s, why)

    sup.end = slow
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/close")
        await until(lambda: app.current == "main")
        await say(app, pilot, "/close")
        await until(lambda: any("your only conversation" in n.message for n in app._notifications))
        go.set()
        await until(lambda: list(app.sessions) == ["main"])


async def test_two_windows_close_two_conversations(start):  # noqa: F811
    sup = await start()
    sup.new(), sup.new("side")
    other = await Ui.open(sup)
    async with Run(sup) as (app, pilot):
        await app.show_session("side")
        ended = asyncio.create_task(other.ask("end", session="main", others=True))
        await say(app, pilot, "/close")
        await until(lambda: ended.done() and len(sup.sessions) == 1 and [*app.sessions] == [*sup.sessions])
        assert "only conversation" in str(ended.result().get("error")) + "".join(
            n.message for n in app._notifications
        )


async def test_the_tag_is_the_team(ui):  # noqa: F811
    """Neither names, numbers nor times put agents together."""
    ago = time.time() - 60
    for i in range(6):
        add(ui.fake, f"port-{i}", "done", done_at=ago)
    for name, tags in (
        ("one", ["review"]),
        ("two", ["review", "fast"]),
        ("three", ["review"]),
        ("alone", ["docs"]),
    ):
        add(
            ui.fake,
            name,
            "working" if name == "three" else "done",
            tags=tags,
            done_at=None if name == "three" else ago,
            began=time.time() - 9000 if name == "one" else ago,
        )
    fake, app, pilot = await ui((120, 40))
    await until(lambda: "◌ #review" in dock(app))
    await pilot.press("down")
    ids = lambda: [r["id"][1] for r in app.query_one(Dock).rows]
    await until(
        lambda: ids() == ["main", *(f"port-{i}" for i in range(6)), "team main #review", "three", "alone"]
    )
    assert "1 working, 2 done" in dock(app)
    while app.query_one(Dock).at[1] != "team main #review":
        await pilot.press("down")
    await pilot.press("enter")
    await until(lambda: ids()[7:] == ["team main #review", "one", "two", "three", "alone"])
    await pilot.press("escape")
    fake.sessions["three"].update(status="done", done_at=time.time())
    fake.send("session", session=fake.sessions["three"])
    await pilot.press("down")
    await until(lambda: len(ids()) == 12 and "3 done" in dock(app))  # you have unfolded it, so it stays


async def test_letters_in_the_list_do_nothing(ui):  # noqa: F811
    add(ui.fake, "kid")
    fake, app, pilot = await ui()
    app.query_one(Prompt).text = "a draft: "
    app.query_one(Prompt).move_cursor(app.query_one(Prompt).document.end)
    await pilot.press("down", "down")
    await until(lambda: "delete stop" in dock(app))
    await pilot.press(*"xp next", "space", "x")
    assert app.query_one(Prompt).text == "a draft: " and not app.typing
    await pilot.press("?")
    await until(lambda: "In the message box" in seen(app))  # all keys, as everywhere
    await pilot.press("escape")
    assert app.query_one(Prompt).text == "a draft: "
    assert not [m for m in fake.got if m["op"] in ("end", "stop", "close", "pause", "user")]


async def test_the_parent_hears_of_an_agent_you_started_again(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "k = agent('x', name='kid')"}, "started", *["heard"] * 5],
            "kid": [{"bash": "sleep 30"}, "works now"],
        }
    )
    main = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(
            lambda: (
                "started" in texts(main)
                and any(b["kind"] == "tool" for b in sup.sessions["kid"].blocks.values())
            )
        )
        await say(app, pilot, "/stop kid")
        await until(lambda: sup.sessions["kid"].status == "stopped" and main.rests)
        await say(app, pilot, "@kid go on")
        await until(lambda: "works now" in log(main))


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
    assert await run("/stop all", "agent.stop") == [] and "side has no agents" in [
        n.message for n in app._notifications
    ]


async def test_a_message_waits_in_the_row(ui):  # noqa: F811
    add(
        ui.fake,
        "kid",
        "working",
        unread=[{"id": "u", "kind": "user", "text": "use the new API", "state": "queued"}],
    )
    fake, app, pilot = await ui()
    await pilot.press("down")
    await until(lambda: "› use the new API" in dock(app))


async def test_choices_that_are_numbers(ui):  # noqa: F811
    add(ui.fake, "kid", "working")
    fake, app, pilot = await ui()
    fake.send("ask", id="q", session="kid", question="How many?", options=["3", "2", "1"], free=True)
    await until(lambda: "How many?" in dock(app))
    await pilot.pause(0.6)
    app.submit("@kid 3")
    await until(lambda: fake.of("answer"))
    assert fake.of("answer")[0]["answer"] == "3" and "answered kid" in [n.message for n in app._notifications]


async def test_stop_leaves_a_failure_as_it_is(start):  # noqa: F811
    sup = await start({"main": ["hi"]})
    main = sup.new()
    kid = sup.new(parent=main.name)
    sup._status(kid, "failed", "no disk")
    await sup.stop_agent(kid, "the user")
    assert (kid.status, kid.report) == ("failed", "no disk")


async def test_the_list_stays_open_while_a_long_conversation_is_loaded(ui):  # noqa: F811
    ui.fake.blocks["main"] = [
        {"id": f"m{i}", "kind": "text", "md": f"# Step {i}\n\n- one `x`\n- two\n\n```python\nx = {i}\n```"}
        for i in range(200)
    ]
    add(ui.fake, "kid")
    fake, app, pilot = await ui()
    app.query_one(Prompt).put("half a thought")
    app.run_command("/agents kid")
    await until(lambda: app.current == "kid" and not app.building.locked())
    await settle(pilot)
    burst(app, "left")
    await until(lambda: app.current == "main")
    burst(app, "down")
    await until(lambda: not app.building.locked())
    await settle(pilot)
    assert app.query_one(Dock).open and app.query_one(Prompt).text == "half a thought"


async def test_keys_that_arrive_together(ui):  # noqa: F811
    """Each goes to where the one before it has led."""
    add(ui.fake, "kid", blocks=[{"kind": "text", "md": "hello"}] * 50)
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.put("half a thought")
    burst(app, "down", "down", "enter", *"go on, kid")
    await until(lambda: app.current == "kid" and box.text == "go on, kid")
    assert app.drafts["main"][0] == "half a thought" and not fake.of("user")
    fake.send("ask", id="q", session="kid", question="Delete the old runs?", options=["yes", "no"], free=True)
    await until(lambda: app.asking)
    await pilot.pause(0.6)
    box.put("")
    app.type()
    burst(app, *"v1 of them")
    await until(lambda: box.text == "v1 of them")
    assert not fake.of("answer")


async def test_whom_the_key_in_the_list_writes_to(ui):  # noqa: F811
    """Those of the line where you are, whatever the tag means in the conversation on screen and whatever else your draft names."""
    ui.fake.add("evals", status="background")
    for n in "ab":
        (
            add(ui.fake, f"code-{n}", tags=["review"]),
            add(ui.fake, f"eval-{n}", tags=["review"], parent="evals"),
            add(ui.fake, f"bench-{n}", tags=["bench"], parent="evals"),
        )
    fake, app, pilot = await ui((100, 40))
    for row, who in (
        ("team evals #review", ["eval-a", "eval-b"]),
        ("team evals #bench", ["bench-a", "bench-b"]),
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


async def test_names_that_the_list_can_be_asked_for(ui):  # noqa: F811
    ui.fake.add("evals", status="background")
    add(ui.fake, "eval", tags=["bench"], parent="evals"), add(ui.fake, "all")
    fake, app, pilot = await ui()
    app.run_command("/agents #bench")  # a click on the tag does this
    await until(lambda: [r["id"][1] for r in app.query_one(Dock).rows] == ["eval"])
    app.run_command("/agents all")
    await until(lambda: app.current == "all")
    assert not app._notifications


async def test_a_question_in_the_list(ui):  # noqa: F811
    """Its choices are there as they are, and a sign says when its beginning has no room."""
    add(ui.fake, "kid")
    fake, app, pilot = await ui()
    fake.send(
        "ask",
        id="q",
        session="kid",
        question="Which runs shall I keep?",
        options=["> 0.5", "<=", "\N{THUMBS UP SIGN}"],
        free=True,
    )
    await until(lambda: app.asking)
    await select(app, pilot, "kid")
    assert (
        "1 > 0.5   2 <=   3 \N{THUMBS UP SIGN}" in dock(app)
        and "\n  Which runs" in dock(app)
        and "… " not in dock(app)
    )
    fake.send("asked", id="q")
    fake.send(
        "ask",
        id="r",
        session="kid",
        question=" ".join(f"word{i}" for i in range(60)),
        options=["yes", "no"],
        free=True,
    )
    await until(lambda: "r" in app.asking and "word59" in dock(app))
    assert "\n… word" in dock(app)


async def test_a_click_on_a_team_selects_it(ui):  # noqa: F811
    add(ui.fake, "other")
    for i in range(3):
        add(ui.fake, f"p{i}", "working" if i else "done", tags=["port"])
    fake, app, pilot = await ui((100, 40))
    await select(app, pilot, "other")
    await click(app, pilot, "#dock", "#port")
    await until(lambda: "p0" in dock(app))
    await pilot.press("delete")
    await until(lambda: "delete again to stop 2 agents: p1, p2" in told(app))
    assert not fake.of("agent.stop")
    await pilot.pause(0.15)
    await pilot.press("delete")
    await until(lambda: len(fake.of("agent.stop")) == 2)
    assert {m["session"] for m in fake.of("agent.stop")} == {"p1", "p2"}


async def test_a_team_whose_members_all_work_has_nothing_to_open(ui):  # noqa: F811
    for i in range(3):
        add(ui.fake, f"p{i}", tags=["port"])
    fake, app, pilot = await ui()
    await pilot.press("down")
    await click(app, pilot, "#dock", "#port")
    await until(lambda: "▌  ◌ #port" in dock(app))
    assert "enter open" not in dock(app) and "@ write" in dock(app)
    fake.status("p1", "done")
    await until(lambda: "enter open" in dock(app))


async def test_a_long_list_stays_where_it_is_when_the_selected_row_goes(ui):  # noqa: F811
    for i in range(40):
        add(ui.fake, f"p{i:02}")
    jobs = ui.fake.sessions["main"]["jobs"] = [
        {
            "name": f"j{i}",
            "kind": "bash",
            "title": f"train {i}",
            "since": time.time() + i,
            "path": f"/none/j{i}.txt",
            "ended": None,
            "how": None,
        }
        for i in range(3)
    ]
    fake, app, pilot = await ui()
    await pilot.press("down", "end", "up")
    assert "train 1" in dock(app)
    del jobs[1]
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "train 1" not in dock(app))
    assert "train 2" in dock(app) and app.query_one(Dock).at is None


async def test_a_folded_block_of_many_does_not_make_what_it_hides(ui, monkeypatch):  # noqa: F811
    from lane.ui import agents

    for i in range(20):
        add(ui.fake, f"p{i}", "done", [{"kind": "text", "md": f"See `{i}.py`."}], done_at=time.time())
    ui.fake.blocks["main"] = [
        {"id": f"c{i}", "kind": "agent", "name": f"p{i}", "task": f"port {i}"} for i in range(20)
    ]
    fake, app, pilot = await ui()
    made, real = [], agents.inside
    monkeypatch.setattr(agents, "inside", lambda b: made.append(b) or real(b))
    app.items()[0].draw()
    await settle(pilot, 1)
    assert not made
    app.fold(app.items()[0])
    await until(lambda: "port 19" in screen(app) or len(made) >= 20)


async def test_the_way_to_the_jobs(ui):  # noqa: F811
    """The empty message box says how to get to what is below it, where you always begin with the agent on screen. ctrl+down goes there, too, if there is no pane."""
    ui.fake.blocks["main"] = [{"id": "m", "kind": "text", "md": "hello"}]
    fake, app, pilot = await ui((130, 40))
    box = app.query_one("#prompt")
    await until(lambda: "↓ agents " in str(box.placeholder))
    (fake.root / "train.log").write_text("step 1\n")
    fake.sessions["main"]["jobs"] = [
        {
            "name": "train",
            "kind": "shell",
            "title": "python train.py",
            "since": time.time(),
            "path": str(fake.root / "train.log"),
        }
    ]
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


async def test_the_line_above_the_message_shows_the_keys_of_where_you_are(ui):  # noqa: F811
    """In the conversation and in a pane; also a key of a plugin, and as many as there is room for."""
    fake, app, pilot = await ui((150, 40))
    line = lambda: next((x for x in seen(app).splitlines() if "esc back" in x), "")
    fake.block(kind="say", md="an answer")
    await until(lambda: "an answer" in seen(app))
    assert not line()
    await pilot.press("tab")
    await until(lambda: "enter fold" in line() and "shift+↑↓ message" in line() and "? keys" in line())
    await pilot.press("escape")
    await until(lambda: not line())
    put(fake, "@key('w', 'what my plugin does', short='mine')\ndef f(): pass\n")
    app.tick()
    fake.block(kind="table", columns=["job", "n"], rows=[["a", 1], ["b", 2]], total=2, pane="jobs")
    await until(lambda: "jobs" in seen(app))
    await pilot.press("ctrl+down")
    await until(lambda: "type search" in line() and "delete close" in line() and "tab next" not in line())
    await pilot.press("escape", "tab")
    await until(lambda: "w mine" in line() and "tab pane" in line())
    await pilot.resize_terminal(60, 30)
    await until(lambda: "shift+↑↓ message" in line() and "? keys" in line() and "mine" not in line())


def whole(app):
    """Nothing is below the edge of the window."""
    return not app.base.max_scroll_y and app.base.query_one(Dock).region.bottom <= app.size.height


@pytest.mark.parametrize("size", [(80, 24), (40, 12)])
async def test_the_list_beside_a_pane_in_a_low_window(ui, size, tmp_path):  # noqa: F811
    (out := tmp_path / "out.txt").write_text("one\ntwo\nthree\n")
    ui.fake.sessions["main"]["jobs"] = [
        {
            "name": "make",
            "kind": "shell",
            "title": "make all",
            "since": time.time(),
            "path": str(out),
            "ended": None,
            "how": None,
        }
    ]
    ui.fake.sessions["main"].update(
        context=500,
        usage={"input": 90, "cached": 10, "written": 0, "output": 9, "cost": 0.5},
        hit=0.9,
        thinking="high",
    )  # its line is broken in the smaller one
    for i in range(6):
        add(ui.fake, f"agent{i}", status="working", tags=["review"] * (i > 3))
    ui.fake.asks = [
        {
            "id": "q",
            "session": "agent3",
            "question": "Release 1.2 now?",
            "options": ["yes", "no", "tomorrow"],
            "free": True,
        }
    ]
    fake, app, pilot = await ui(size)
    lines = "\n".join(f"line {i}" for i in range(50))
    fake.block(kind="say", md=f"```\n{lines}\n```", end=True, pane="log")
    await until(lambda: "line 49" in seen(app))
    await pilot.press("down")
    for row in app.query_one(Dock).rows:
        await settle(pilot)
        name = row["id"][1].split("#")[-1] if isinstance(row["id"][1], str) else row["id"][1][1]
        assert whole(app) and "esc back" in seen(app) and re.search(rf"▌.*{name}", seen(app)), name
        assert (
            name != "agent3" or "Release 1.2 now?" in seen(app) and "1 yes   2 no   3 tomorrow" in seen(app)
        )
        await pilot.press("down")
    await pilot.press("escape")
    await until(lambda: "line 49" in seen(app))  # the pane has its place again
    assert whole(app)


async def test_long_choices_can_be_told_apart(ui):  # noqa: F811
    fake, app, pilot = await ui((60, 30))
    fake.ask(
        "q",
        "Where to?",
        [
            f"release the new version 1.2 to all customers and the staging server in {x}"
            for x in ("Europe", "America")
        ]
        + ["neither"],
    )
    await until(lambda: "Where to?" in seen(app))
    for size in ((60, 30), (150, 30)):
        await pilot.resize_terminal(*size)
        await until(
            lambda: (
                "Europe" in seen(app) and "America" in seen(app) and "3 neither" in seen(app) and whole(app)
            )
        )
    await pilot.resize_terminal(60, 11)
    await until(lambda: "America" not in seen(app) and "all of it: /answer" in seen(app) and whole(app))


OPTIONS = [
    "Do it online, table after table, which takes nine hours but nobody notices",
    "Stop everything for twenty minutes at night, when hardly anybody is there",
    "Copy to a new database",
    "Drop the old table",
    "Not at all",
]


@pytest.mark.parametrize(
    "words", ["How shall I migrate the table?", "The migration touches 14 tables. " * 12]
)
async def test_all_choices_of_a_question_in_a_low_window(ui, words):  # noqa: F811
    fake, app, pilot = await ui((80, 24))
    fake.block(kind="say", md="```\n" + "a line\n" * 50 + "```", end=True, pane="log")
    await until(lambda: "a line" in seen(app))
    fake.ask("q", words, OPTIONS)
    await until(lambda: words[:30] in seen(app))
    await settle(pilot)
    assert (
        all(re.search(rf"\b{i + 1} {o[:15]}", seen(app)) for i, o in enumerate(OPTIONS))
        and ("/answer" in seen(app)) == (len(words) > 99)
        and whole(app)
    )
    await pilot.resize_terminal(40, 9)  # too low for that, and it says so
    await settle(pilot)
    await until(lambda: "1 Do it online" in seen(app) and "/answer" in seen(app) and whole(app))


async def test_hints_are_whole_or_not_there(ui):  # noqa: F811
    add(ui.fake, "kid")
    ui.fake.blocks["main"] = [{"id": "m", "kind": "text", "md": "hello"}]
    fake, app, pilot = await ui((80, 24))
    await until(lambda: re.search(r"/ commands +↓ agents +\? keys", seen(app)))
    await pilot.resize_terminal(45, 20)
    await until(lambda: "commands" not in seen(app) and re.search(r"↓ agents +\? keys", seen(app)))
    await pilot.press("down", "down")
    await until(lambda: "enter open" in dock(app))  # that before the one that stops it
    fake.send(
        "ask",
        id="q",
        session="kid",
        question="Which one?",
        options=["日本語日本語日本語", "データベース", "全部のテーブルを一度に"],
    )
    await until(lambda: "1 asks" in dock(app) or "Which one?" in dock(app))
    await until(lambda: "esc back" in seen(app))


async def test_help_can_be_searched(ui):  # noqa: F811
    fake, app, pilot = await ui((130, 50))
    app.run_command("/help")
    await until(lambda: "In the message box" in seen(app))
    assert "if it is empty, twice to quit" in seen(app)  # a line is as long as there is room for
    await pilot.press(*"quote")
    await until(lambda: "alt+q" in seen(app) and "ctrl+t" not in seen(app))
    await pilot.press(*["backspace"] * 5, *"/model", "enter")
    await until(lambda: app.typing and app.query_one("#prompt").text == "/model ")


async def test_what_the_line_and_the_list_say_of_agents_below(ui):  # noqa: F811
    job = lambda name: {
        "name": name,
        "title": f"make {name}",
        "path": f"{name}.txt",
        "kind": "shell",
        "since": time.time(),
        "ended": None,
        "how": None,
    }
    ui.fake.sessions["main"]["jobs"] = [job("mine")]
    add(ui.fake, "lead", "background", tags=["load"], jobs=[job("leads")])
    for n in ("one", "two"):
        add(ui.fake, n, parent="lead")
    add(ui.fake, "ann", "failed", report="no disk", done_at=time.time(), jobs=[job("anns")])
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


async def test_all_go_on_after_all_were_held(ui):  # noqa: F811
    """What /pause all holds, @all lets go on: the conversation on screen, too."""
    add(ui.fake, "tests", "paused")
    fake, app, pilot = await ui()
    fake.status("main", "paused")
    await settle(pilot, 1)
    app.query_one(Prompt).text = "@all go on"
    await pilot.press("enter")
    await settle(pilot, 1)
    assert sorted(m["session"] for m in fake.of("user")) == ["main", "tests"]
