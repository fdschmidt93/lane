"""pi's example extensions, ported (examples/), and the whole chain with a local model server."""
import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_cli import place  # noqa: F401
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


@pytest.mark.parametrize("answer,ran", [("yes", True), ("no", False), (None, False)])
def test_permission_gate(lane, tmp_path, answer, ran):
    install(tmp_path, "permission_gate")
    s = lane([{"bash": "mkdir d; rm -r d; echo ran"}, {"python": "bash('rm -rf d; echo ran')"}, {"bash": "echo safe"}, "ok"])
    s.handlers["ask"] = lambda m: {"answer": answer}
    s.turn("go")
    a, b, c = tools(s)
    assert ("ran" in a, b == "ran") == (ran, ran) and c == "safe"
    assert ran or "did not allow" in a and "did not allow" in b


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


def test_protected_paths(lane, tmp_path):
    install(tmp_path, "protected_paths")
    (tmp_path / ".env").write_text("A=1")
    s = lane()
    assert "protected" in s.py("write('.env', 'x')") and "protected" in s.py("edit('.env', '1', '2')")
    assert (tmp_path / ".env").read_text() == "A=1"
    assert "ok.txt" in s.py("write('ok.txt', 'x')")


def test_input_shortcuts(lane, tmp_path):
    install(tmp_path, "input_shortcuts")
    s = lane(["short"])
    s.wire.send("user", text="ping")
    s.wait_for(lambda: any(b.get("text") == "pong" for b in s.blocks.values()))
    s.turn("?quick why")
    assert s.messages[1]["content"].endswith("1-2 sentences: why") and len(s.requests) == 1


def test_ready(lane, tmp_path):
    d = install(tmp_path, "ready")
    s = lane(["a", "b"])
    s.turn("go")
    assert not [m for m in s.sent if m["op"] == "notify"]
    f = d / "ready.py"
    f.write_text(f.read_text().replace("MINIMUM = 20", "MINIMUM = 0"))
    s.turn("go")
    s.wait_for(lambda: [m for m in s.sent if m["op"] == "notify"])
    kid = lane(["a", "b"], id="kid", parent="main")  # nobody has to write to it
    kid.turn("go"), kid.turn("go")
    assert not [m for m in kid.sent if m["op"] == "notify"]


def test_todos_after_a_restart(lane, tmp_path):
    install(tmp_path, "todo")
    s = lane()
    s.py("todo.add('write', 'test')"), s.close()
    assert lane().py("print(todo.done(1))") == "x 1 write\n  2 test"


async def test_todo_with_its_panel(start, tmp_path):  # noqa: F811
    from lane.core import config

    root = tmp_path / "project"
    install(root, "todo")
    (root / ".lane/ui").mkdir()
    shutil.copy(EX / "ui/todo.py", root / ".lane/ui")
    config.trust(root)
    sup = await start({"main": [{"python": "todo.add('write', 'test')"}, {"python": "todo.done(1)"}, "ok"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "✓ write" in app.query_one("#right Static").render_line(1).text if app.query("#right Static") else False)
        await until(lambda: app.session["status"] == "idle")
        await say(app, pilot, "/todos")
        await until(lambda: "x 1 write" in screen(app))
    system = json.loads(open(s.dir / "messages.jsonl").readline())["content"]
    assert "todo.add(*texts)  # Add todos" in system and "todo._share" not in system


class Model(BaseHTTPRequestHandler):
    """An OpenAI-style server: first a tool call, then the answer built from its result."""

    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.seen.append((self.path, self.headers.get("authorization"), body))
        last = body["messages"][-1]
        if last["role"] == "user":
            args = json.dumps({"code": "import os; print(sum(range(10)), os.environ.get('FAKE_KEY'))"})
            deltas = [{"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "python", "arguments": args[:9]}}]}, {"tool_calls": [{"index": 0, "function": {"arguments": args[9:]}}]}]
            end = "tool_calls"
        else:
            deltas, end = [{"content": "The answer is "}, {"content": last["content"]}], "stop"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for d in deltas:
            self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": d}]}).encode() + b"\n\n")
        self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": end}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}).encode() + b"\n\ndata: [DONE]\n\n")

    def log_message(self, *a): pass


def test_lane_run_over_http(place):  # noqa: F811
    root, env = place
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(env["LANE_HOME"])
    (home / "models.json").write_text(json.dumps({"providers": {"fake": {
        "baseUrl": f"http://127.0.0.1:{server.server_port}/v1", "api": "openai-completions", "apiKey": "$FAKE_KEY",
        "models": [{"id": "m", "contextWindow": 32000, "maxTokens": 1000, "cost": {"input": 1, "output": 2, "cacheRead": 0, "cacheWrite": 0}}]}}}))
    env["FAKE_KEY"] = "sk-fake"
    t = time.time()
    r = subprocess.run([sys.executable, "-m", "lane.cli", "run", "-m", "fake/m", "--cap", "1", "add them up"], cwd=root, env=env, capture_output=True, text=True, timeout=40)
    server.shutdown()
    assert r.stdout.strip() == "The answer is 45 None", r.stderr
    path, auth, body = Model.seen[0]
    assert path == "/v1/chat/completions" and auth == "Bearer sk-fake"
    assert [t["function"]["name"] for t in body["tools"]] == ["ipython"] and time.time() - t < 15
    assert "sk-fake" not in "".join(p.read_text(errors="replace") for p in root.rglob(".lane/**/*") if p.is_file())
