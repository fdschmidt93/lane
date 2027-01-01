"""The script that gives conversations of an older lane their new folders."""

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import listed
from test_supervisor import Ui, start, texts, until  # noqa: F401

SCRIPT = Path(__file__).parents[1] / "tools/port_conversations.py"


def port(root, *more):
    return subprocess.run([sys.executable, SCRIPT, root, *more], capture_output=True, text=True)


async def test_older_conversations_get_their_new_folders(start):  # noqa: F811
    """Also if lane was started there before. What was listed is listed, by its name, with its agents."""
    sup = await start({"main": [{"python": "agent('look', name='kid')"}, "ok"], "kid": ["all is well"]})
    sup.new()
    ui = await Ui.open(sup)
    ui.send("user", session="main", text="hello")
    await until(lambda: "ok" in texts(sup.sessions["main"]) and sup.sessions["kid"].status == "done")
    await sup.close()
    there = sup.home / "s"  # as the lane before this one had it
    for name in ("main", "kid"):
        next(there.glob(f"*-{name}")).rename(there / name)
    agents = there / "main/agents.jsonl"
    agents.write_text(
        agents.read_text().replace(next(iter(json.loads(agents.read_text().splitlines()[0]).values())), "kid")
    )
    (there / "main.name").write_text("plans")
    (there / "open.json").write_text('{"open": ["main"], "last": "main"}')
    (there / "conversations.json").unlink()
    sup = await start({"main-2": ["new"]})  # without porting first
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", session=s.name, text="where is it?")
    await until(lambda: "new" in texts(s))
    assert port(sup.root).returncode  # not while lane runs
    await sup.close()
    assert "plans" not in listed(sup.root)[0] and not port(sup.root).returncode
    assert not (r := port(sup.root, "--do")).returncode, r.stderr
    assert "already" in port(sup.root, "--do").stderr
    sup = await start({})
    assert sup.reopen() == "plans"
    assert {s.name: s.parent for s in sup.sessions.values()} == {"plans": None, "kid": "plans", s.name: None}
    assert "hello" in texts(sup.sessions["plans"], "user") and "where is it?" in texts(
        sup.sessions[s.name], "user"
    )


def test_what_an_editor_or_a_program_has(tmp_path):
    """What was deleted in an editor is not in its list again, and nothing is moved while a program goes on with a conversation."""
    for name in ("chat-1227-101010.20261228-101010", "run"):
        (d := tmp_path / ".lane/s" / name).mkdir(parents=True)
        (d / "messages.jsonl").write_text('{"role": "user", "content": "x"}\n')
    held = os.open(d, os.O_RDONLY)
    fcntl.flock(held, fcntl.LOCK_EX)
    assert "run" in port(tmp_path, "--do").stderr and d.exists()
    os.close(held)
    assert not port(tmp_path, "--do").returncode
    its = json.loads((tmp_path / ".lane/s/conversations.json").read_text())["conversations"]
    assert {c["name"]: c["deleted"] for c in its.values()} == {"chat-1227-101010": True, "run": False}
