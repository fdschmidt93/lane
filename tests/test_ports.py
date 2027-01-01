"""pi's example extensions, ported (examples/), and the whole chain with a local model server."""

import json
import shutil
from pathlib import Path

from test_cli import place  # noqa: F401
from test_review_ui import seen
from test_supervisor import start, until  # noqa: F401
from test_ui import Run, say, screen

EX = Path(__file__).parent.parent / "examples"


def install(root, *names):
    d = root / ".lane/plugins"
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        shutil.copy(EX / "plugins" / f"{n}.py", d)
    return d


def tools(s):
    return [m["content"] for m in s.messages if m["role"] == "tool"]


def test_the_examples_of_pi_work_together(lane, tmp_path):
    d = install(tmp_path, "permission_gate", "protected_paths", "input_shortcuts", "ready")
    (d / "ready.py").write_text((d / "ready.py").read_text().replace("MINIMUM = 20", "MINIMUM = 0"))
    (tmp_path / ".env").write_text("A=1")
    s = lane(
        [
            {"bash": "mkdir d; rm -r d; echo ran"},
            {"python": "bash('rm -rf d; echo ran')"},
            {"bash": "echo safe"},
        ]
        + ["ok", {"bash": "rm -rf d; echo ran"}, "ok", "short"]
    )
    s.handlers["ask"] = lambda m: {"answer": None, "declined": True}  # you press Esc
    s.turn("go")
    a, b, c = tools(s)
    assert "ran" not in a and b != "ran" and c == "safe"
    assert all("the user declined to answer" in x for x in (a, b))
    s.wait_for(lambda: [m for m in s.sent if m["op"] == "notify"])
    s.handlers["ask"] = lambda m: {"answer": "yes"}
    s.turn("go")
    assert tools(s)[3] == "ran"
    assert "protected" in s.py("write('.env', 'x')") and "protected" in s.py("edit('.env', '1', '2')")
    assert (tmp_path / ".env").read_text() == "A=1" and "ok.txt" in s.py("write('ok.txt', 'x')")
    n = len(s.requests)
    s.wire.send("user", text="ping")
    s.wait_for(lambda: any(b.get("text") == "pong" for b in s.blocks.values()))
    s.turn("?quick why")
    assert "1-2 sentences: why" in str(s.messages) and len(s.requests) == n + 1


def test_a_broken_guard_blocks_unless_it_is_the_agents_own(lane, tmp_path):
    d = install(tmp_path)
    (d / "gate.py").write_text("from lane.api import hook\n@hook('shell')\ndef gate(s): return s.nope\n")
    s = lane([{"bash": "echo ran"}, "ok", {"bash": "echo ran"}, "ok"])
    s.turn("go")
    assert "ran" not in tools(s)[0] and "gate failed" in tools(s)[0]
    (d / "gate.py").write_text("from lane.api import hook\n@hook('shell')\ndef gate(s): return s\n")
    s.py("@hook('shell')\ndef mine(s): return s.nope")
    s.turn("go")
    assert tools(s)[1].startswith("ran")


async def test_todo_with_its_panel(start, tmp_path):  # noqa: F811
    from lane.core import config

    root = tmp_path / "project"
    install(root, "todo")
    (root / ".lane/ui").mkdir()
    shutil.copy(EX / "ui/todo.py", root / ".lane/ui")
    config.trust(root)
    sup = await start(
        {
            "main": [
                {"python": "todo.add('write', 'test')"},
                {"python": "todo.done(1)"},
                "ok",
                {"python": "print(todo.done(2))"},
                "both",
            ]
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: app.pane.tiles)
        app.run_command("/show todo")
        await until(lambda: "✓ write" in seen(app))
        app.pane.put_away()
        assert "there is no file" not in str(s.blocks)
        await until(lambda: app.session["status"] == "idle")
        await say(app, pilot, "/todos")
        await until(lambda: "x 1 write" in screen(app))
        app.send("restart", session=s.name)
        await say(app, pilot, "the other, too")
        await until(lambda: any("x 1 write\nx 2 test" in str(b.get("output")) for b in s.blocks.values()))
    system = json.loads(open(s.dir / "messages.jsonl").readline())["content"]
    assert "todo.add(" in system and "# Add todos" in system and "todo._share" not in system
