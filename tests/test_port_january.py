"""tools/port_january.py: what lane kept before 0.3."""

import json
import subprocess
import sys
from pathlib import Path

TOOL = Path(__file__).parents[1] / "tools/port_january.py"


def test_old_copies_of_the_environment_go_and_folders_become_relative(tmp_path):
    d = tmp_path / ".lane/s/2027-01-01-main"
    (d / "fork/1").mkdir(parents=True), (tmp_path / ".lane/s/.lock").touch()
    gone = [d / "env.sh", d / "env.json", d / "cwd", d / "fork/1/env.json"]
    for f in gone:
        f.write_text("TOKEN=hunter2")
    rows = [
        {"name": "a", "root": str(tmp_path)},
        {"name": "b", "root": f"{tmp_path}/.lane/trees/b"},
        {"name": "c", "root": "/else"},
        {"name": "a", "closed": True},
    ]
    (d / "agents.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "half a li")
    run = lambda *a: (
        subprocess.run(
            [sys.executable, TOOL, tmp_path, *a], capture_output=True, text=True, check=True
        ).stdout
    )
    before = (d / "agents.jsonl").read_text()
    assert (
        "5 files; nothing was done" in run()
        and all(f.exists() for f in gone)
        and (d / "agents.jsonl").read_text() == before
    )
    assert "5 files" in run("--do") and not any(f.exists() for f in gone)
    lines = (d / "agents.jsonl").read_text().splitlines()
    assert [json.loads(x).get("root") for x in lines[:4]] == [".", ".lane/trees/b", "/else", None] and lines[
        4
    ] == "half a li"
    assert "0 files" in run()
