"""tools/port_january.py: what lane kept before 0.3."""

import fcntl
import json
import subprocess
import sys
from pathlib import Path

from test_supervisor import Ui, start, texts, until  # noqa: F401

TOOL = Path(__file__).parents[1] / "tools/port_january.py"


def run(root, *a):
    r = subprocess.run([sys.executable, TOOL, root, *a], capture_output=True, text=True)
    return r.stdout + r.stderr


async def test_it_cleans_up_while_the_new_lane_runs(start):  # noqa: F811
    sup = await start({"main": [{"python": "agent('go', name='kid')"}, "ok"], "kid": ["ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s) and "ok" in texts(sup.sessions["kid"]) and s.status == "idle")
    log = s.dir / "agents.jsonl"
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert rows[0]["root"] == "."
    with open(log, "a") as f:  # as it was before
        f.write(json.dumps({"name": rows[0]["name"], "root": str(sup.root)}) + "\n")
        f.write(
            json.dumps({"name": "gone", "root": str(sup.root)})
            + "\n"
            + json.dumps({"name": "gone", "moved": True})
            + "\n"
        )
    (s.dir / "fork/1").mkdir(parents=True)
    gone = [s.dir / "env.sh", s.dir / "env.json", s.dir / "cwd", s.dir / "fork/1/env.json"]
    for f in gone:
        f.write_text("TOKEN=hunter2")
    before = log.read_text()
    assert (
        "5 files; nothing was done" in run(sup.root)
        and all(f.exists() for f in gone)
        and log.read_text() == before
    )
    assert "5 files" in run(sup.root, "--do") and not any(f.exists() for f in gone)
    assert log.read_text().startswith(before) and sup._started("main")[rows[0]["name"]]["root"] == "."
    assert "gone" not in sup._read("main", "agents.jsonl", "name") and "0 files" in run(sup.root)


def test_it_leaves_an_older_lane_alone(tmp_path):
    d = tmp_path / ".lane/s/2027-01-01-main"
    (
        d.mkdir(parents=True),
        (d / "env.json").write_text("{}"),
        (d.parent / "conversations.json").write_text('{"last": null, "conversations": {}}'),
    )
    with open(d.parent / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert "an older lane still runs" in run(tmp_path, "--do") and (d / "env.json").exists()
    assert "1 files" in run(tmp_path, "--do") and not (d / "env.json").exists()
