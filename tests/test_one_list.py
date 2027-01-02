"""The conversations of a folder are one list: they sleep and wake, and delete takes each one step further."""

import asyncio
import json
import time

from conftest import listed
from test_agents_ui import SPAWN, Run, dock, say, screen, told
from test_review_ui import seen
from test_supervisor import Ui, start, texts, until  # noqa: F401
from textual.events import Key

from lane.core import procs

LOOP = {"bash": "sleep 50"}


def names(sup):
    return {*listed(sup.root)[0]}


async def talk(ui, sup, name, text):
    ui.send("user", session=name, text=text)
    await until(lambda: text in texts(sup.sessions[name], "user") and sup.sessions[name].status == "idle")


async def test_a_folder_is_as_you_left_it(start):  # noqa: F811
    """All are listed, only the last one has a process, and a message wakes another one, which knows what was said."""
    sup = await start({"main": ["one"] * 3, "side": ["two"] * 3, "third": ["three"] * 3})
    ui = await Ui.open(sup)
    for name in ("main", "side", "third"):
        sup.new(name)
        await talk(ui, sup, name, f"hello {name}")
    ui.send("shows", session="side")
    await until(lambda: sup.seen == "side")
    await sup.close()
    sup = await start({"main": ["still here"] * 3, "side": ["two"] * 3, "third": ["three"] * 3})
    assert sup.reopen() == "side"
    assert {*sup.sessions} == {"main", "side", "third"}
    assert [n for n, s in sup.sessions.items() if s.closing != "asleep"] == ["side"]
    ui = await Ui.open(sup)
    await talk(ui, sup, "main", "and now")
    assert texts(sup.sessions["main"], "user") == ["hello main", "and now"]
    assert sup.sessions["main"].running and not sup.sessions["third"].running
    assert names(sup) == {"main", "side", "third"}


async def test_delete_goes_one_step_further_each_time(start):  # noqa: F811
    """At work: it stops, with its agents. Then it is closed, with them. The history brings all of them back as they were."""
    sup = await start(
        {
            "main": ["hi"] * 3,
            "side": [SPAWN, "both at work", "ok"] + ["ok"] * 5,
            "review": [LOOP],
            "db": [LOOP],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "first")
        await until(lambda: "hi" in screen(app))
        await say(app, pilot, "/new side")
        await until(lambda: app.current == "side")
        await say(app, pilot, "go")
        await until(lambda: {"review", "db"} <= {*sup.sessions} and sup.sessions["db"].status == "working")
        app.send("python", session="side", text="bg(bash, 'sleep 62')")
        await until(lambda: app.sessions["side"]["jobs"])
        await say(app, pilot, "/agents")
        does = lambda: next(
            (
                r["keys"].get("delete", ("",))[0]
                for r in app.base.query_one("#dock").rows
                if r["id"] == ("agents", "side")
            ),
            "",
        )
        await until(lambda: "stop" in does())
        box = app.base.query_one("#dock")
        for _ in range(8):
            if box.at and box.at[1] == "side":
                break
            await pilot.press("down")
        await pilot.press("delete")
        await until(lambda: any("its 2 agents" in x and "sleep 62" in x for x in told(app)))
        await pilot.pause(0.15)  # else the key is held down
        await pilot.press("delete")
        await until(lambda: not any(sup.sessions[n].running for n in ("side", "review", "db")), 15)
        assert {*sup.sessions} == {"main", "side", "review", "db"}
        await until(lambda: does() == "close" and "asleep" in dock(app))
        await pilot.press("delete")
        await until(lambda: [*sup.sessions] == ["main"] and [*app.sessions] == ["main"])
        assert names(sup) == {"main"}
        assert (await app.ask("bring", name="review"))["name"] == "review"
        await until(
            lambda: {*app.sessions} == {"main", "side", "review", "db"}
        )  # as it was, with all below it
        assert sup.sessions["review"].parent == "side" and "go" in texts(sup.sessions["side"], "user")


async def test_the_last_one_leaves_an_empty_one(start):  # noqa: F811
    """What was there keeps its place in the history, and comes back beside the new one under a name that is free."""
    sup = await start({"main": ["hi"] * 5, "main-2": ["again"] * 5})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "remember this")
        await until(lambda: "hi" in screen(app))
        await say(app, pilot, "/close")
        await until(lambda: [*app.sessions] == ["main"] and not texts(sup.sessions["main"], "user"))
        old = next(
            c["folder"] for c in sup.history() if any("remember" in b.get("text", "") for b in c["blocks"])
        )
        name = (await app.ask("bring", name=old))["name"]
        assert name != "main" and texts(sup.sessions[name], "user") == ["remember this"]
        ui = await Ui.open(sup)
        await talk(ui, sup, name, "go on")
        assert texts(sup.sessions[name], "user") == ["remember this", "go on"]


async def test_stopping_one_ends_all_that_runs_in_it(start):  # noqa: F811
    """Also the process of an agent that has finished, which could still be asked; and the news of it wakes nobody."""
    sup = await start({"main": [SPAWN, "both at work"] + ["woken"] * 5, "review": ["a report"], "db": [LOOP]})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: (
            "db" in sup.sessions
            and sup.sessions["db"].status == "working"
            and sup.sessions["review"].status == "done"
            and main.stands == "background"
        )
    )
    before, ran = [*filter(None, texts(main))], [*sup.sessions.values()]
    await ui.ask("agent.stop", session="main")
    assert not any(s.running or s.jobs for s in (*ran, *sup.sessions.values())) and len(sup.sessions) == 3
    await asyncio.sleep(0.5)
    assert not main.running and [*filter(None, texts(main))] == before
    await talk(ui, sup, "main", "go on")
    assert sup.sessions["main"].running


async def test_who_kills_lane_while_it_opens_the_list_loses_none(start, monkeypatch):  # noqa: F811
    """A message that waits is noted at once, when those after it are not open yet."""
    sup = await start({n: ["hi"] * 3 for n in ("main", "side", "third")})
    ui = await Ui.open(sup)
    for name in ("main", "side", "third"):
        sup.new(name)
        await talk(ui, sup, name, f"hello {name}")
    await sup.close()
    sup = await start({})
    seen, new = [], sup.new

    def slowly(*a, **kw):
        s = new(*a, **kw)
        sup._note_open()
        seen.append(names(sup))
        return s

    monkeypatch.setattr(sup, "new", slowly)
    sup.reopen()
    assert seen == [{"main", "side", "third"}] * 3 and names(sup) == seen[0]


async def test_a_message_that_waits_when_it_is_stopped(start):  # noqa: F811
    """It starts nothing by itself, and is not lost: it goes with the next one."""
    sup = await start({"main": [LOOP] + ["woken"] * 5})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: any(b.get("state") == "running" for b in main.blocks.values()))
    ui.send("user", session="main", text="and then this", later=True)
    await until(lambda: main.unread)
    await ui.ask("agent.stop", session="main")
    await asyncio.sleep(0.5)
    s = sup.sessions["main"]
    assert not s.running and "woken" not in texts(s) and "and then this" in str(s.unread)
    await ui.ask("user", session="main", text="now")
    await until(lambda: {"now", "and then this"} <= {*texts(s, "user")} and "woken" in texts(s))


async def test_what_an_agent_that_has_failed_left_running_ends_too(start):  # noqa: F811
    async def fail(body=None):
        raise RuntimeError("no credit")

    sup = await start(
        {
            "main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"],
            "kid": [{"python": "bg(bash, 'sleep 777')"}, fail],
        }
    )
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].report == "no credit")
    kid = sup.sessions["kid"]
    assert [j["title"] for j in kid.jobs] == ["sleep 777"]
    jobs = [json.loads(x)["pid"] for x in (kid.dir / "jobs.jsonl").read_text().splitlines()]
    await ui.ask("agent.stop", session="main")
    await until(lambda: not any(map(procs.born, jobs)))


async def test_two_windows_close_the_same_one(start):  # noqa: F811
    sup = await start({"main": ["hi"], "two": ["yo"] * 3})
    sup.new()
    s, a, b = sup.new("two"), await Ui.open(sup), await Ui.open(sup)
    await talk(a, sup, "two", "go")
    await asyncio.gather(*(x.ask("end", session="two") for x in (a, b)))
    assert "two" not in sup.sessions and not s.running
    await a.ask("bring", name=s.dir.name)
    assert "two" in names(sup)
    await a.ask("end", session="two")
    assert "two" not in sup.sessions


async def test_agents_that_have_started_each_other(start):  # noqa: F811
    """Only a damaged file says so; each of them can still be opened."""
    sup = await start({"main": [{"python": "agent('look', name='kid').wait(20)"}, "ok"], "kid": ["looked"]})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "ok" in texts(main))
    kid = sup.sessions["kid"]
    (kid.dir / "agents.jsonl").write_text(
        json.dumps({"name": main.dir.name, "task": "look", "root": str(sup.root)}) + "\n"
    )
    await sup.close()
    sup.talks.note(main.dir.name, agent_of=kid.dir.name)
    sup = await start({})
    sup.reopen()
    ui = await Ui.open(sup)
    assert "main" in sup.sessions
    await ui.ask("end", session="main")
    for s in (main, kid):
        got = await ui.ask("bring", name=s.dir.name)
        assert got.get("name") == s.name, got


async def test_what_would_be_lost_is_said_before(start):  # noqa: F811
    """Variables at the key, which needs one press; a job asks for a second one. Once it sleeps nothing can be lost."""
    sup = await start({n: ["ok"] * 3 for n in ("main", "calc", "train", "left", "look")})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "hello")
        for name, code in (
            ("calc", "x = 6 * 7"),
            ("train", "bg(bash, 'sleep 60')"),
            ("left", "bash('nohup sleep 61 >/dev/null 2>&1 &')"),
            ("look", "loop.timer(60, print)"),
        ):
            await say(app, pilot, f"/new {name}")
            await until(lambda n=name: app.current == n and app.session and app.session["status"] == "idle")
            await say(app, pilot, "hello")
            await until(lambda: "ok" in screen(app) and app.session["status"] == "idle")
            app.send("python", session=name, text=code)
        await until(lambda: app.sessions["calc"]["variables"] and app.sessions["train"]["jobs"])
        await say(app, pilot, "/agents")
        does = lambda name: next(
            r["keys"]["delete"][0] for r in app.base.query_one("#dock").rows if r["id"] == ("agents", name)
        )
        await until(lambda: "variables go" in does("calc") and "variables" not in does("main"))
        await pilot.press("escape")
        await say(app, pilot, "/stop calc")
        await until(lambda: not sup.sessions["calc"].running)
        assert not any("again" in x for x in told(app))
        await say(app, pilot, "/stop train")
        await until(lambda: any("again to stop train" in x and "sleep 60" in x for x in told(app)))
        assert sup.sessions["train"].running
        await until(lambda: time.monotonic() - app.again.when > app.again.HELD)  # else it is a key held down
        await pilot.press("enter")
        await until(lambda: not sup.sessions["train"].running)
        await until(lambda: sup.beside(sup.sessions["left"]) and app.sessions["look"]["timers"])
        for name, what in (("left", "nohup sleep 61"), ("look", "a timer")):
            await say(app, pilot, f"/close {name}")
            await until(lambda w=what: any("ends 1 job" in x and w in x for x in told(app)))
            assert name in sup.sessions and sup.sessions[name].running
        before = len(told(app))
        await say(app, pilot, "/close train")
        await until(lambda: "train" not in sup.sessions)
        assert not any("again" in x for x in told(app)[before:])


async def test_those_that_sleep_have_one_line(start):  # noqa: F811
    """The one used last comes first; enter shows them, and what was cut off says so."""
    sup = await start({n: ["ok"] * 3 for n in ("main", "a", "b", "c")} | {"c": [LOOP]})
    ui = await Ui.open(sup)
    for name in ("a", "b", "main"):
        sup.new(name)
        await talk(ui, sup, name, f"hello {name}")
        ui.send("shows", session=name)  # what you have not seen keeps a line of its own
        await until(lambda n=name: sup.seen == n and sup.sessions[n].public()["seen"])
    sup.new("c")
    ui.send("user", session="c", text="work")
    await until(lambda: any(b.get("state") == "running" for b in sup.sessions["c"].blocks.values()))
    ui.send("shows", session="main")
    await until(lambda: sup.seen == "main")
    await sup.close()
    sup = await start({})
    sup.reopen()
    for n, used in (("a", 10), ("b", 30), ("c", 20)):
        for b in sup.sessions[n].blocks.values():
            b["time"] = used
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/agents")
        await until(lambda: "3 asleep, 1 cut off  b, c, a" in dock(app))
        box = app.base.query_one("#dock")
        assert [r["id"][1] for r in box.rows if r["id"][0] == "agents"][0] == "main"
        while not (box.at and "team" in str(box.at[1])):
            await pilot.press("down")
        await pilot.press("enter")
        await until(lambda: "cut off · " in dock(app))
        assert {"a", "b", "c"} <= {r["id"][1] for r in box.rows}
        while box.at != ("agents", "b"):
            await pilot.press("down")
        await pilot.press("down", "up")
        assert [r["id"][1] for r in box.rows if r["id"][0] == "agents"][2:] == [
            "b",
            "c",
            "a",
        ]  # they stay where they are
        await pilot.press("delete")  # closes it, and the one below is chosen
        await until(lambda: "b" not in app.sessions and box.at == ("agents", "c"))


async def test_one_in_which_nothing_was_said_stays_listed_when_it_is_stopped(start):  # noqa: F811
    """The list is never empty; lane's folder is, as nobody has done anything."""
    sup = await start({"main": ["hi"]})
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.running)
    await ui.ask("agent.stop", session="main")
    assert [*sup.sessions] == ["main"] and not s.running
    await talk(ui, sup, "main", "hello")
    await ui.ask("new", name="other")
    await sup.close()
    assert [f.name for f in (sup.home / "s").iterdir() if f.is_dir()] == [s.dir.name]


async def test_what_you_write_while_it_falls_asleep_wakes_it(start):  # noqa: F811
    """Also an agent below it: nothing is lost, and nothing runs that nobody sees."""
    slow = "import atexit, time; _ = atexit.register(time.sleep, 1)"
    sup = await start(
        {"main": [{"python": f"agent('go', name='kid'); {slow}"}, "ok", "back"], "kid": ["done", "again"]}
    )
    sup.new()
    ui = await Ui.open(sup)
    await talk(ui, sup, "main", "go")
    await until(lambda: sup.sessions["kid"].status == "done" and sup.sessions["main"].status == "idle")
    stop = asyncio.create_task(ui.ask("agent.stop", session="main"))
    await until(lambda: sup.sessions["main"].closing == "asleep")
    for name in ("main", "kid"):
        ui.send("user", session=name, text="still there?")
    await stop
    for name, said in (("main", "back"), ("kid", "again")):
        await until(lambda n=name, t=said: t in texts(sup.sessions[n]) and sup.sessions[n].running)
    pids = [sup.sessions[n].proc.pid for n in ("main", "kid")]
    await ui.ask("end", session="main", another=True)
    assert not any(map(procs.born, pids))


async def test_what_you_stop_was_not_cut_off(start):  # noqa: F811
    """Neither the conversation nor the agents that end with it."""
    sup = await start({"main": [{"python": "agent('go', name='kid')"}, LOOP], "kid": [LOOP]})
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: all(sup.sessions.get(n) and sup.sessions[n].status == "working" for n in ("main", "kid"))
    )
    await ui.ask("agent.stop", session="main")
    assert sup.sessions["kid"].status == "stopped" and texts(sup.sessions["main"], "notice")[-1] == "stopped"


async def test_a_key_held_down_closes_one(start):  # noqa: F811
    sup = await start({n: ["ok"] for n in ("main", "a", "b", "c")})
    for name in ("main", "a", "b", "c"):
        sup.new(name)
    ui = await Ui.open(sup)
    for name in ("main", "a", "b", "c"):
        await talk(ui, sup, name, "hello")
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/agents")
        await pilot.press("home")
        for pause in (0.3, *[0.03] * 30):  # as a keyboard repeats it
            app.post_message(Key("delete", None))
            await asyncio.sleep(pause)
        await until(lambda: sum(s.closing == "asleep" for s in sup.sessions.values()) == 1)
        assert len(sup.sessions) == 4


async def test_a_damaged_list_is_kept(start):  # noqa: F811
    """It says so, and the history has all."""
    sup = await start({"main": ["ok"]})
    sup.new()
    ui = await Ui.open(sup)
    await talk(ui, sup, "main", "hello")
    await sup.close()
    (sup.home / "s/conversations.json").write_text('{"last": "2027')
    sup = await start({})
    sup.reopen()
    assert any("damaged" in n for n in sup.notes)
    assert (sup.home / "s/conversations.json.damaged").read_text() == '{"last": "2027'
    assert any("hello" in str(c["blocks"]) for c in sup.history())


SLOW = {"python": "import atexit, time; _ = atexit.register(time.sleep, 2)"}


async def test_while_one_ends_slowly(start):  # noqa: F811
    """What you do meanwhile counts: a message to another one that you have stopped, a command, bringing back what you have just closed."""
    sup = await start(
        {"main": [SLOW, "ok"], "side": ["ok", "back"], "third": [SLOW, "ok"], "fourth": [SLOW, "ok"]}
    )
    ui = await Ui.open(sup)
    main, side, third, fourth = (sup.new(n) for n in ("main", "side", "third", "fourth"))
    await asyncio.gather(*(talk(ui, sup, n, "go") for n in ("main", "side", "third", "fourth")))
    ends = [asyncio.create_task(ui.ask("agent.stop", session=n)) for n in ("main", "side", "third")]
    ends.append(asyncio.create_task(ui.ask("end", session="fourth")))
    await until(lambda: not side.running and third.closing == "asleep" and fourth.closing == "stopped")
    assert main.proc.returncode is None
    ui.send("user", session="side", text="one more thing")
    ui.send("bash", session="third", text="echo here")
    assert (await ui.ask("bring", name=fourth.dir.name))["name"] == "fourth"
    await asyncio.gather(*ends)
    await until(lambda: "back" in texts(side))
    await until(
        lambda: any("here" in str(b.get("output")) for b in third.blocks.values() if b["kind"] == "tool")
    )
    assert names(sup) == {"main", "side", "third", "fourth"} == {*sup.sessions}
    assert not main.running and sup.sessions["fourth"].closing == "asleep"


async def test_who_waits_for_what_falls_asleep(start):  # noqa: F811
    """An agent that had asked it hears so, and one that was written to meanwhile does not wait for the agents that ended."""
    ask = {"python": "me.agents['side'].ask('well?').wait(60)"}
    sup = await start(
        {
            "main": [{"python": "agent('go', name='kid')"}, "ok", "back", "more"],
            "kid": [SLOW, LOOP],
            "side": [LOOP],
            "asks": [ask, "answered"],
        }
    )
    ui = await Ui.open(sup)
    main, side, asks = (sup.new(n) for n in ("main", "side", "asks"))
    ui.send("user", session="side", text="go"), ui.send("user", session="main", text="go")
    await until(
        lambda: (
            "ok" in texts(main)
            and side.status == "working"
            and any(b.get("tool") == "bash" for b in sup.sessions["kid"].blocks.values())
        )
    )
    ui.send("user", session="asks", text="ask it")
    await until(lambda: side.questions)
    stop = asyncio.create_task(ui.ask("agent.stop", session="main"))
    await until(lambda: main.closing == "asleep" and not main.alive)
    ui.send("user", session="main", text="still there?")
    await asyncio.gather(stop, ui.ask("agent.stop", session="side"))
    await until(lambda: "answered" in texts(asks))
    await until(lambda: "back" in texts(main) and main.stands != "background")
    await ui.ask("agent.stop", session="main")
    assert not (await ui.ask("leave", dry=True))["agents"]


async def test_lane_ends_while_you_stop_one(start):  # noqa: F811
    """The next lane knows that you had stopped it."""
    sup = await start({"main": [SLOW, {"python": "agent('go', name='kid')"}, "ok"], "kid": [LOOP]})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: "ok" in texts(main) and "kid" in sup.sessions and sup.sessions["kid"].status == "working"
    )
    ui.send("agent.stop", session="main")
    await until(lambda: main.closing == "asleep" and not sup.sessions["kid"].running)
    await sup.close()
    sup = await start({})
    sup.reopen()
    assert sup.sessions["kid"].status == "stopped"


async def test_a_program_goes_on_with_one_of_yours(start):  # noqa: F811
    """It is still in your list when the program has ended."""
    sup = await start({"main": ["hi"] * 3})
    sup.new()
    await talk(await Ui.open(sup), sup, "main", "hello")
    await sup.close()
    sup = await start({"main": ["hi"] * 3})
    program = await Ui.open(sup, answers=False)
    await program.ask("new", name="main", resume=True, own=True)
    await talk(program, sup, "main", "again")
    program.w.close()
    await until(lambda: not sup.sessions)
    assert names(sup) == {"main"}


async def test_stopping_a_paused_agent_wakes_nobody(start):  # noqa: F811
    sup = await start({"main": [{"python": "agent('go', name='kid')"}, "ok"], "kid": [LOOP, "later"]})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(
        lambda: "ok" in texts(main) and "kid" in sup.sessions and sup.sessions["kid"].status == "working"
    )
    kid = sup.sessions["kid"]
    await ui.ask("stop", session="kid", hold=True)
    await until(lambda: kid.status == "paused")
    await ui.ask("agent.stop", session="main")
    assert kid.status == "paused"
    await ui.ask("agent.stop", session="kid")
    assert kid.status == "stopped" and not main.running


async def test_the_last_one_is_the_one_you_were_in(start):  # noqa: F811
    """Not one in which a message still waits, nor the one that another window has changed to since."""
    sup = await start({"main": ["ok"] * 3, "two": ["ok", LOOP]})
    sup.new("main"), sup.new("two")
    a, b = await Ui.open(sup, kind="ui", window="a"), await Ui.open(sup, kind="ui", window="b")
    a.send("shows", session="main"), b.send("shows", session="two")
    for name in ("main", "two"):
        await talk(a, sup, name, "go")
    b.send("user", session="two", text="work")
    await until(lambda: sup.sessions["two"].status == "working")
    b.send("user", session="two", text="and then this", later=True)
    await until(lambda: sup.sessions["two"].unread)
    assert sup.seen == "two"
    await talk(a, sup, "main", "in here")
    assert sup.seen == "main"
    await sup.close()
    for _ in range(2):  # also if it is only opened and left
        sup = await start({})
        assert sup.reopen() == "main" and sup._called(sup.talks.last()) == "main"
        await sup.close()


async def test_quit_ends_only_what_was_open_in_this_window(start):  # noqa: F811
    """Not what another one has woken since, and left with /detach."""
    sup = await start({"main": ["ok"], "two": ["ok"]})
    ui = await Ui.open(sup)
    for name in ("main", "two"):
        sup.new(name)
        await talk(ui, sup, name, "go")
    await sup.close()
    sup = await start({"main": [LOOP], "two": ["ok"]})
    sup.reopen()
    a = await Ui.open(sup, kind="ui", window="a")
    a.send("shows", session="two")
    b = await Ui.open(sup, kind="ui", window="b")
    b.send("shows", session="main"), b.send("user", session="main", text="work")
    await until(lambda: sup.sessions["main"].status == "working")
    b.w.close()
    await until(lambda: len(sup.clients) == 1)
    assert (await a.ask("leave"))["stays"] == ["main"]
    assert sup.sessions["main"].status == "working"


async def test_delete_closes_one_whose_agent_was_paused(start):  # noqa: F811
    sup = await start({"main": ["hi"], "side": [{"python": "agent('go', name='kid')"}, "ok"], "kid": [LOOP]})
    sup.new(), sup.new("side")
    ui = await Ui.open(sup)
    await talk(ui, sup, "main", "go")
    ui.send("user", session="side", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "working")
    await ui.ask("stop", session="kid", hold=True)
    await until(lambda: sup.sessions["kid"].status == "paused")
    await ui.ask("agent.stop", session="side")
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/agents")
        box = app.base.query_one("#dock")
        keys = lambda: [r["keys"].get("delete", [""])[0] for r in box.rows if "side" in str(r["id"])]
        await until(keys)
        assert keys() == ["close"]


async def test_one_without_a_word_leaves_no_folder(start):  # noqa: F811
    sup = await start({"main": ["hi"]})
    s = sup.new()
    await until(lambda: s.status == "idle" and s.begun)
    await sup.close()
    assert not s.dir.exists()


async def test_an_agent_that_the_end_of_lane_cut_off_has_not_failed(start):  # noqa: F811
    """It stands there as one that goes on with a message, and @all reaches it."""
    script = {"main": [SPAWN, LOOP], "review": [LOOP], "db": [LOOP]}
    sup = await start(script)
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", session="main", text="go")
    ran = lambda n: any(b.get("tool") == "bash" for b in sup.sessions[n].blocks.values())
    await until(lambda: {*script} <= {*sup.sessions} and all(map(ran, script)))
    await sup.close()
    sup = await start({n: ["I go on"] * 9 for n in script})
    sup.reopen()
    async with Run(sup) as (app, pilot):
        await until(lambda: {"review", "db"} <= {*app.sessions} and "main cut off" in seen(app))
        await say(app, pilot, "/agents")
        await until(lambda: "cut off" in dock(app))
        assert "failed" not in dock(app) and "✗" not in dock(app)
        await pilot.press("escape")
        await say(app, pilot, "@all go on")
        await until(lambda: all("go on" in texts(sup.sessions[n], "user") for n in ("review", "db")))


async def test_a_plugin_that_fails_wakes_nobody(start):  # noqa: F811
    """What the interface tells a conversation that sleeps waits for its next message."""
    sup = await start({n: ["ok"] * 5 for n in ("main", "two")})
    ui = await Ui.open(sup, kind="ui", window="z")
    for n in ("main", "two"):
        sup.new(n)
        await talk(ui, sup, n, "go")
    await sup.close()
    sup = await start({n: ["ok"] * 5 for n in ("main", "two")})
    sup.reopen()
    (a, b), last = [await Ui.open(sup, kind="ui", window=w) for w in "ab"], sup.on_screen()
    other = sup.sessions["main" if last == "two" else "two"]
    b.send("shows", session=last)
    a.send("shows", session=other.name)
    a.send("event", session=other.name, event="ui.error", fields={"text": "broken", "about": "x"})
    await until(lambda: other.once)
    await a.ask("leave")
    assert not other.running and not other.alive


async def test_quit_after_a_window_was_lost(start):  # noqa: F811
    """What was asleep then is the one's who writes to it."""
    sup = await start({"main": ["ok"] * 5, "two": ["ok", LOOP]})
    a = await Ui.open(sup, kind="ui", window="a")
    for n in ("main", "two"):
        sup.new(n)
        a.send("shows", session=n)
        await talk(a, sup, n, "go")
    await a.ask("agent.stop", session="two")
    a.send("shows", session="main")
    await until(lambda: sup.seen == "main")
    a.w.close()
    await until(lambda: not sup.clients)
    b = await Ui.open(sup, kind="ui", window="b")
    b.send("shows", session="main")
    b.send("user", session="two", text="work")
    await until(lambda: sup.sessions["two"].status == "working")
    assert not (await b.ask("leave")).get("stays")
    await until(lambda: not sup.sessions["two"].running, 15)


async def test_a_timer_is_counted_once(start):  # noqa: F811
    sup = await start({"main": [{"python": "loop.timer(60, print)"}, "ok"]})
    main, ui = sup.new(), await Ui.open(sup, kind="ui", window="a")
    ui.send("shows", session="main")
    await talk(ui, sup, "main", "go")
    await until(lambda: main.timers)
    would = await ui.ask("leave", dry=True)
    assert would["agents"] + would["jobs"] == 1


async def test_quit_says_what_it_has_ended(start):  # noqa: F811
    """And nothing of that if nothing was at work."""
    sup, said = await start({"main": [SPAWN, "both at work"], "review": [LOOP], "db": [LOOP]}), []
    sup.new()
    async with Run(sup) as (app, pilot):
        app.exit = lambda *a, **kw: said.append(kw["message"])
        await say(app, pilot, "go")
        await until(lambda: all(n in sup.sessions and sup.sessions[n].busy for n in ("review", "db")))
        await until(lambda: "both at work" in screen(app))
        app.send("python", session="main", text="bg(bash, 'sleep 63')")
        await until(lambda: app.sessions["main"]["jobs"])
        await say(app, pilot, "/quit")
        await until(lambda: said)
    sup = await start({})
    sup.reopen()
    async with Run(sup) as (app, pilot):
        app.exit = lambda *a, **kw: said.append(kw["message"])
        await until(lambda: "both at work" in screen(app))
        await say(app, pilot, "/quit")
        await until(lambda: len(said) == 2)
    assert "2 agents and 1 job" in said[0] and "its conversation" in said[0]
    assert "with" not in said[1].split(";")[0] and "its conversation" in said[1]
