"""The made-up model: lane takes it for a real one, and every scene of the desk plays."""

import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2
import pytest
from test_embed import project
from test_supervisor import Ui, texts, until

import lane
from lane.core.supervisor import Supervisor
from lane.fake import Fake, own, replay, reply, told

__all__ = ["project"]
SCENES = Path(__file__).parents[1] / "tools/desk/scenes"


@pytest.fixture
def plays(model):
    """The model does what the messages say, as fast as it can."""
    model.script, model.pace, model.usage, model.scenes = {}, None, None, [SCENES]
    settings = Path(os.environ["LANE_HOME"], "settings.json")
    settings.write_text(
        json.dumps(json.loads(settings.read_text()) | {"retry": {"enabled": True, "baseDelayMs": 10}})
    )
    return model


def test_steps_in_a_message():
    assert told("Hello.") == [["Hello."]]
    assert told("I look. ;; > print(1) ;; ! ls | head ;; ? hm ;; Done.") == [
        ["I look.", {"ipython": "print(1)"}],
        [{"ipython": "%%bash\nls | head"}],
        [{"think": "hm"}, "Done."],
    ]
    assert told("""{"status": 429, "text": "slow; down"} ;; > agent("> 1 ;;; Two.")""") == [
        {"status": 429, "text": "slow; down"},
        [{"ipython": 'agent("> 1 ;; Two.")'}],
    ]
    assert told('Hi. ;; {"status": 500} ;; One. ;; Two. ;; > "a ;;; b"') == [
        {"status": 500},
        ["Hi."],
        ["One."],
        ["Two.", {"ipython": '"a ;; b"'}],
    ]
    assert told('{"after": 2} ;; Hi. ;; ? hm ;; Bye.') == [[{"after": 2}, "Hi."], [{"think": "hm"}, "Bye."]]
    both = reply(["Now both.", {"think": "a", "bash": "ls", "wait": 3}, {"python": "1"}])["message"]
    assert both["content"] == "Now both." and both["reasoning_content"] == "a"
    assert [json.loads(c["arguments"]) for c in both["tool_calls"]] == [
        {"script": "ls", "wait": 3},
        {"code": "1"},
    ]


def test_the_message_says_what_happens(plays, project):
    began = time.time()
    r = lane.run(
        """I look. ;; ? hm ;; > print(6 * 7) ;; {"status": 429, "text": "slow down", "headers": {"retry-after": "1"}} ;;
        {"say": "It wor", "finish": "drop"} ;; ! echo hi ;; It works.""",
        project,
    )
    assert r == "It works." and [b["output"].strip() for b in r.blocks if b["kind"] == "tool"] == ["42", "hi"]
    assert len(plays.requests) == 5 and r.tokens["cached"] > r.tokens["input"] and r.cost > 0
    assert [b["reasoning"] for b in r.blocks if b.get("reasoning")] == ["hm"] and time.time() - began > 1


def test_agents_do_what_their_task_says(plays, project):
    r = lane.run("""> print(agent("> print(5) ;;; It is five.", name="kid").wait()) ;; Done.""", project)
    assert "It is five." in next(b["output"] for b in r.blocks if b["kind"] == "tool")


@pytest.mark.parametrize("scene", sorted(f.stem for f in SCENES.glob("*.py")))
async def test_scenes_play(plays, project, tmp_path, monkeypatch, scene):
    """Without the pauses that are there to be looked at."""
    step = Fake.step
    monkeypatch.setattr(
        Fake,
        "step",
        lambda *a: (
            {k: v for k, v in x.items() if k not in ("after", "pace", "headers")}
            if isinstance(x := step(*a), dict)
            else x
        ),
    )
    if scene == "slow":  # what a cell has printed is there when it goes on in the background
        (tmp_path / "home/plugins").mkdir()
        (tmp_path / "home/plugins/p.py").write_text("from lane.live import turn\nturn.settings['wait'] = 1")
    sup = Supervisor(project, {}, socket=tmp_path / "s.sock")
    await sup.start()
    try:
        s, ui = sup.new(), await Ui.open(sup)
        ui.send("user", text=f"scene {scene}")
        if scene == "slow":
            await until(lambda: any("1" in str(b.get("output")).splitlines() for b in s.blocks.values()), 15)
        else:
            await until(
                lambda: (
                    s.status == "idle"
                    and len(texts(s))
                    and any(b["kind"] == "tool" for b in s.blocks.values())
                ),
                40,
            )
        if scene == "team":
            await until(
                lambda: sup.sessions["types"].status == "failed" and sup.asks and "shuffle" in sup.sessions,
                15,
            )
        failed = [b for b in s.blocks.values() if b.get("state") == "failed"]
        assert len(failed) == 2 * (scene == "work"), failed  # there two calls fail on purpose
        assert not any("no scene" in str(t) or "Scenes:" in str(t) for t in texts(s))
    finally:
        await sup.close()


@pytest.fixture
async def one(plays, project, tmp_path):
    """A lane with one agent: say(text) gives what it answers."""
    sup = Supervisor(project, {}, socket=tmp_path / "s.sock")
    await sup.start()
    s, ui = sup.new(), await Ui.open(sup)

    async def say(text, op="user", session=s):
        n = len(texts(session))
        ui.send(op, text=text, session=session.name)
        await until(lambda: len(texts(session)) > n and session.status != "working")
        return texts(session)[-1]

    yield sup, s, ui, say
    await sup.close()


def ran(s):
    return [b["output"].strip() for b in s.blocks.values() if b["kind"] == "tool"]


async def test_it_does_what_you_write_whatever_lane_says_beside_it(one, plays):
    sup, s, ui, say = one
    assert await say("[1, 2] is a list") == plays.end
    ui.send("bash", text="echo mine", session=s.name)
    await until(lambda: "mine" in ran(s))
    ui.send("set", thinking="low", session=s.name)
    assert await say("> print(42) ;; Then this.") == "Then this." and ran(s)[-1] == "42"
    assert await say("Hello.") == "Hello."


async def test_errors_come_each_time_the_message_is_sent(one, plays):
    sup, s, ui, say = one
    for _ in range(2):
        before = len(plays.requests)
        assert (
            await say('{"status": 503, "text": "busy"} ;; Good.') == "Good."
            and len(plays.requests) == before + 2
        )


async def fail(one, plays, text):
    """Send what is refused; gives what the interface says to it."""
    sup, s, ui, say = one
    n = len(plays.requests)
    ui.send("user", text=text, session=s.name)
    await until(lambda: len(plays.requests) > n and s.status == "failed")
    return [b["text"] for b in s.blocks.values() if b["kind"] == "notice"][-1]


async def test_a_refusal_comes_again_with_the_message(one, plays):
    """lane does not try again after it, so the script stops there until you write."""
    for _ in range(2):
        assert "bad key" in await fail(one, plays, '{"status": 401, "text": "bad key"} ;; Good. ;; More.')
    assert await one[3]("go on") == "Good."


async def test_the_conversation_goes_on_after_a_mistake(one, plays, tmp_path):
    say, plays.scenes = one[3], [tmp_path]
    for text in ("steps = [", "steps = 'text'", "raise SystemExit"):
        (tmp_path / "mine.py").write_text(text)
        assert "script of the made-up model" in await fail(one, plays, "scene mine")
    assert "script of the made-up model" in await fail(one, plays, '{"say": x} ;; Good.')
    assert await say("One. ;; Two.") == "One."
    (tmp_path / "mine.py").write_text("steps = ['Now it works.']")
    assert await say("scene mine") == "Now it works."


async def test_a_scene_is_for_those_who_began_it(one, plays, tmp_path):
    """Not changed by a new version of its file, by the next scene, or for a new conversation."""
    sup, s, ui, say = one
    plays.scenes = [tmp_path]
    (tmp_path / "a.py").write_text(
        """steps = {"main": [{"ipython": "agent('look', name='kid')"}, "Started."], "kid": [{"bash": "until [ -e go ]; do sleep 0.05; done"}, "Seen."]}"""
    )
    (tmp_path / "b.py").write_text("steps = ['Other.']")
    await say("scene a")
    await until(
        lambda: (
            "kid" in sup.sessions and any(b["kind"] == "tool" for b in sup.sessions["kid"].blocks.values())
        )
    )
    (tmp_path / "a.py").write_text("steps = [str(i) for i in range(9)]")
    assert await say("scene b") == "Other."
    (sup.root / "go").touch()
    await until(
        lambda: texts(sup.sessions["kid"])[-1] == "Seen." and texts(s)[-1] == plays.end and s.status == "idle"
    )
    assert await say("Hello.") == "Hello." and await say("Hello.", session=sup.new()) == "Hello."


async def test_a_script_goes_on(one):
    """After a text when something wakes the agent, with what you write meanwhile, and in a shortened conversation."""
    sup, s, ui, say = one
    for _ in range(4):  # else there is nothing to shorten
        await say("word " * 9000)
    await say(
        "> loop.timer(0.3, lambda: wake('ERROR no space')) ;; I wait. ;; ;; > print('woken') ;; It ended. ;; ;; > print('more') ;; The end."
    )
    await until(lambda: texts(s)[-1] == "It ended.")
    ui.send("command", line="/compact", session=s.name)
    await until(
        lambda: any("conversation shortened" in str(b) for b in s.blocks.values()) and s.status != "working"
    )
    assert await say("and now?") == "The end." and ran(s)[-2:] == ["woken", "more"]


async def shortened(say, more):
    """Eight large outputs, of which only the last ones stay, with something between the sixth and the seventh."""
    steps = [f"> print('{n} ' * 9000)" for n in range(8)]
    return await say(" ;; ".join([*steps[:6], more, *steps[6:], "Done."]))


@pytest.mark.parametrize(
    "more",
    [
        '{"status": 400, "text": "prompt is too long"}',
        "> from lane.api import compact; print('x', compact.compact())",
    ],
)
async def test_no_step_is_lost_when_a_long_turn_is_shortened(plays, one, more):
    sup, s, ui, say = one
    assert await shortened(say, more) == "Done." and [x[0] for x in ran(s) if x[0] != "x"] == [*"01234567"]
    assert any("conversation shortened" in str(b) for b in s.blocks.values())


@pytest.mark.parametrize("script", [None, True])
async def test_nor_when_the_window_is_full(plays, project, tmp_path, script):
    plays.home(
        os.environ["LANE_HOME"],
        settings={"compaction": {"reserveTokens": 8000, "keepRecentTokens": 3000}},
        contextWindow=40_000,
    )
    plays.script = (
        {"*": [*({"ipython": f"print('{n} ' * 9000)"} for n in range(8)), "Done."]} if script else {}
    )
    r = lane.run(
        "go" if script else " ;; ".join([*(f"> print('{n} ' * 9000)" for n in range(8)), "Done."]), project
    )
    assert r == "Done." and [b["output"][0] for b in r.blocks if b["kind"] == "tool"] == [*"01234567"]
    assert any("conversation shortened" in str(b) for b in r.blocks)


async def test_the_step_after_more_breaks_than_lane_tries(one):
    sup, s, ui, say = one
    sup.settings["retry"] = {**sup.settings["retry"], "maxRetries": 3, "baseDelayMs": 10}
    ui.send(
        "user",
        text='{"say": "It breaks off here.", "finish": "drop"} ;; ' * 4 + "> print('good') ;; Done.",
        session=s.name,
    )
    await until(lambda: s.status == "failed")
    assert await say("go on") == "Done." and ran(s) == ["good"]


def test_your_words_among_the_news():
    assert (
        own("scene team\n[agent docs done]\nIt is up to date.\n\n[your thinking level: low]") == "scene team"
    )
    assert (
        own("[agent docs done]\nIt is up to date.\n> [1, 2] ;; ok\n[shell build finished]")
        == "> [1, 2] ;; ok"
    )
    assert (
        own("[the user ran bash]\ncat x\n→ > not mine\n{'a': 1}\nTry. ;; > 1/0 ;; End.")
        == "Try. ;; > 1/0 ;; End."
    )
    assert own("[the user ran bash]\ncat x\n→ {x}\nscene work") == "scene work"
    assert own("> f() ;; ok\n[function f finished]\n[cell c-1 was stopped]") == "> f() ;; ok"
    assert (
        own("And now?\n> 1/0 ;; End.")
        == own("> f() ;; A.\n> 1/0 ;; End.")
        == own("ERROR no space\n> 1/0 ;; End.")
        == "> 1/0 ;; End."
    )  # came together
    assert own("One. ;;\n> f() ;;\n! ls") == "One. ;;\n> f() ;;\n! ls"
    assert own('[shell train finished]\n{"loss": 0.1}\nscene 3 rendered') == ""
    assert own("[WIP] look") == "" and own("> x = 1\n[x for y in z]") == "> x = 1\n[x for y in z]"


async def test_what_leaves_nothing_in_the_conversation_comes_once_each_time(one, plays):
    """An error that ends the turn, a lone thought, an empty step; also if the user stops before the first word of the next one."""
    sup, s, ui, say = one
    for _ in range(2):
        ui.send(
            "user",
            text='{"status": 400, "text": "no"} ;; {"think": "hm", "finish": "stop"} ;; {"say": ""} ;; {"say": "Good.", "after": 1}',
            session=s.name,
        )
        await until(lambda: s.status == "failed")
        for _ in range(2):
            n = len(plays.requests)
            ui.send("user", text="go on", session=s.name)
            await until(lambda: len(plays.requests) > n and s.status == "idle")
        n = len(plays.requests)
        ui.send("user", text="go on", session=s.name)
        await until(lambda: len(plays.requests) > n)
        ui.send("stop", session=s.name)
        await until(lambda: s.status == "stopped")
        assert await say("go on") == "Good."
    assert await say("Hello.") == "Hello."


async def test_after_a_mistake_in_a_message_the_next_one_counts(one):
    sup, s, ui, say = one
    ui.send("user", text='{"say": ;; Good.', session=s.name)
    await until(lambda: s.status == "failed")
    assert (
        any("script of the made-up model" in str(b) for b in s.blocks.values())
        and await say("Hello.") == "Hello."
    )


async def test_a_copy_and_its_original_are_shortened_each_by_itself(one):
    sup, s, ui, say = one
    await say(" ;; ".join([*(f"> print('{n} ' * 9000)" for n in range(8)), "One.", "", "Two.", "", "Three."]))
    copy = sup.sessions[(await ui.ask("fork", session=s.name))["name"]]
    for x in (copy, s):
        ui.send("command", line="/compact", session=x.name)
        await until(
            lambda x=x: (
                any("conversation shortened" in str(b) for b in x.blocks.values()) and x.status != "working"
            )
        )
    for x in (copy, s):
        assert [await say("go on", session=x) for _ in range(2)] == ["Two.", "Three."]


async def test_another_conversation_has_no_part_in_a_scene(one):
    sup, s, ui, say = one
    await say("scene jobs")
    assert await say("Hello.", session=sup.new()) == "Hello."


async def test_a_scene_plays_twice(one):
    sup, s, ui, say = one
    for n in ("types", "types-2"):
        await say("scene team")
        await until(lambda: n in sup.sessions and sup.sessions[n].status == "failed")


def test_many_at_once():
    fake = Fake(pace=None)
    try:
        ask = lambda i: httpx2.post(
            f"{fake.url}/{i % 9}",
            json={"messages": [{"role": "system", "content": "x"}, {"role": "user", "content": f"n{i}"}]},
            timeout=20,
        )
        with ThreadPoolExecutor(100) as pool:
            assert all(f"n{i}" in r.text for i, r in enumerate(pool.map(ask, range(200))))
    finally:
        fake.close()


def test_a_conversation_plays_again(plays, project):
    first = lane.run("> x = 2 ;; > print(x + 3) ;; Five.", project)
    kept = project.parent / "kept"
    shutil.copytree(project / ".lane/s", kept)
    plays.script = {"*": replay(kept)[first.session]}
    again = lane.run("something else", project)
    assert again == first == "Five." and "5" in [
        b["output"].strip() for b in again.blocks if b["kind"] == "tool"
    ]


async def test_replies_that_were_cut_off_and_copies_play_again(one, project):
    sup, s, ui, say = one
    await say('{"say": "It is long", "finish": "length"} ;; and goes on.')
    await ui.ask("fork", session=s.name, aside="what?")
    await until(
        lambda: texts(sup.sessions["btw"])[-1:] == ["what?"] and sup.sessions["btw"].status != "working"
    )
    script = replay(project / ".lane/s")
    assert [x["message"]["content"] for x in script["btw"]] == ["what?"] and [
        x.get("finish") for x in script["main"]
    ] == ["length", None]


def test_mistakes_in_a_script_are_told():
    wrong = [
        lambda body: 1 / 0,
        lambda body: exit(),
        5,
        None,
        {"status": "many"},
        {"status": 500, "text": {}},
        {"say": "a", "after": "2"},
        {"say": "a", "pace": "9"},
        {"say": "a", "usage": 5},
    ]
    fake = Fake({"*": [*wrong]})
    try:
        for _ in wrong:
            r = httpx2.post(
                f"{fake.url}/chat/completions", json={"messages": [{"role": "system", "content": "x"}]}
            )
            assert r.status_code == 400 and "script of the made-up model" in r.text
    finally:
        fake.close()
