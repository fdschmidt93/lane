"""/restart lane: all of lane starts again with the files that are there now, and what runs in it goes on."""

import json
import os
import re
import time

import pytest
from conftest import folder_of
from test_cli import Term, cli
from test_mother import alive
from test_supervisor import Ui, start, texts, until  # noqa: F401

from lane.core import past

SET_UP = """x = 41
def look(): pass
def check(e): pass
loop.timer(600, look, repeat=True)
from lane.api import hook
hook("shell", lambda script: None)
bg(bash, 'sleep 50', name='train')
agent('dig', name='kid').on('turn.end', check)
(me.folder / 'plugins').mkdir(exist_ok=True)
write(me.folder / 'plugins/its.py', "from lane.api import loop\\nloop.timer(900, lambda: None, repeat=True)")"""
WAIT = {"python": "import time; time.sleep(60)", "wait": 60}


def shell(root, agent):
    """The processes of its shell jobs."""
    return [json.loads(x)["pid"] for x in (folder_of(root, agent) / "jobs.jsonl").read_text().splitlines()]


def test_what_runs_goes_on(model, tmp_path):
    root = tmp_path / "project"
    model.script |= {
        "main": [
            {"python": SET_UP},
            "started",
            *["I see"] * 5,
        ],
        "kid": [WAIT, "kid has found it"],
    }
    t = Term(["go"], root, os.environ)
    t.until("started")
    u = Term([], root, os.environ)
    u.until("started")
    (pid,), before = shell(root, "main"), cli.running()
    t.type("half a mess"), t.type("\x15/restart lane\r"), t.until("look (every 600 s)")
    t.type("\r"), t.until("kid has found it")
    u.until("kid has found it")
    now = cli.running()
    (told,) = {
        re.search(r"\[ended with the old one: (.*?)\]", s)[1]
        for s in map(json.dumps, model.requests)
        if past.LOST in s
    }  # and nothing of its plugin, which is there again
    assert told == "timer look (every 600 s), rule check (on turn.end of kid), hook <lambda> (on shell)"
    assert alive(pid) and [d["socket"] for d in now] == [d["socket"] for d in before]
    t.type(">me.jobs['train'].status, 'x' in globals()\r"), t.until("('running', False)")
    t.type("\x03\x03"), t.end()
    u.type(">1000 + 1\r"), u.until("1001")  # lane is still there for the other window
    u.type("\x03\x03"), u.end()
    time.sleep(0.5)
    assert not alive(pid) and not cli.running()


@pytest.mark.faults("does not start again")
def test_a_new_version_that_does_not_start_ends_nothing(model, tmp_path):
    root = tmp_path / "project"
    model.script["main"] = ["started", "still here"]
    t = Term(["go"], root, os.environ)
    t.until("started"), t.type(">x = 41\r"), t.until("x = 41")
    settings = tmp_path / "home/settings.json"
    settings.write_text(
        json.dumps(json.loads(settings.read_text()) | {"spendingCap": "5"})
    )  # it refuses that
    (
        t.type("/restart lane\r"),
        t.until("Restart lane?"),
        t.type("\r"),
        t.until("as it was"),
        t.until("spendingCap"),
    )
    t.type(">x + 1\r"), t.until("42")
    t.type("\x03\x03"), t.end()


async def test_what_another_version_left_does_not_keep_lane_from_starting(start):  # noqa: F811
    sup = await start({"main": ["started"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "started" in texts(s))
    left = {"spent": 0.5, "sessions": {s.dir.name: sup._hand_over(s)}}
    await sup.close()
    del left["sessions"][s.dir.name]["made"]
    for what in left, {"other": 1}:
        (s.dir.parent / "handed.json").write_text(json.dumps(what))
        sup = await start({"main": ["still here"]})
        sup.reopen()
        assert any("made" in x for x in sup.notes) == (what is left)
        assert not (s.dir.parent / "handed.json").exists()
        ui = await Ui.open(sup)
        ui.send("user", session="main", text="go on")
        await until(lambda sup=sup: "still here" in texts(sup.sessions["main"]))
        await sup.close()


def test_conversations_of_a_newer_lane(model, tmp_path):
    """An older lane would take away what it does not know, so it does not start there and says what to do."""
    root = tmp_path / "project"
    model.script["main"] = ["started"]
    t = Term(["go"], root, os.environ)
    t.until("started"), t.type("\x03\x03"), t.end()
    kept = folder_of(root, "main").parent / "conversations.json"
    kept.write_text(newer := json.dumps({**json.loads(kept.read_text()), "format": 99}))
    t = Term([], root, os.environ)
    t.until("lane: lane does not start: a newer lane has written"), t.end()
    assert kept.read_text() == newer and not cli.running()
