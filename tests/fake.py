"""A model on a local port, for tests that start real lanes: it answers from a script for each agent."""
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import reply


class Model:
    """script[agent] = [step, …]; a step is as in conftest.reply(), or a function of the request that gives one."""

    def __init__(self):
        self.script, self.requests, self.paths = {}, [], []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append(body), model.paths.append(self.path)
                name = (re.search(r"^You are ([\w-]+), an agent", str(body["messages"][0]["content"]), re.M) or "**")[1]  # another harness: "*"
                steps = model.script.get(name) or model.script.get("*") or []
                step = steps.pop(0) if steps else "done"
                step = step(body) if callable(step) else step
                if isinstance(step, dict) and "status" in step:  # an error; with 200 a reply that breaks off
                    self.send_response(step["status"]), self.end_headers()
                    return self.wfile.write(step["text"].encode())
                cut = isinstance(step, dict) and step.get("cut")  # a text that ends at the output limit
                message = reply(cut or step)["message"]
                text = message["content"]
                calls = [{"index": i, "id": c["id"], "function": {"name": c["name"], "arguments": c["arguments"]}} for i, c in enumerate(message.get("tool_calls", []))]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                with contextlib.suppress(OSError):
                    for piece in [{"content": text[i:i + 5]} for i in range(0, len(text), 5)] + ([{"tool_calls": calls}] if calls else []):
                        self.event({"choices": [{"delta": piece}]})
                        time.sleep(0.01)
                    self.event({"choices": [{"delta": {}, "finish_reason": "length" if cut else "tool_calls" if calls else "stop"}], "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})
                    self.wfile.write(b"data: [DONE]\n\n")

            def event(self, data):
                self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def text(self, n=-1):
        """All that the model was sent in one request."""
        return json.dumps(self.requests[n]["messages"], ensure_ascii=False)


@pytest.fixture
def model(tmp_path, monkeypatch):
    """The fake model, with a LANE_HOME that uses it; one call costs 0.002 dollars. The project is tmp_path / "project"."""
    m, home = Model(), tmp_path / "home"
    home.mkdir(), (tmp_path / "project").mkdir()
    run = tempfile.mkdtemp(prefix="lane-", dir="/tmp")  # socket paths must be short
    (home / "settings.json").write_text(json.dumps({"python": [sys.executable], "defaultProvider": "fake", "defaultModel": "m", "retry": {"enabled": False}}))
    (home / "models.json").write_text(json.dumps({"providers": {"fake": {"baseUrl": m.url, "api": "openai-completions", "apiKey": "none", "models": [
        {"id": "m", "contextWindow": 100000, "maxTokens": 1000, "cost": {"input": 1, "output": 10, "cacheRead": 0, "cacheWrite": 0}}]}}}))
    for k in list(os.environ):  # nothing real is in reach
        if k.upper().endswith(("_KEY", "_TOKEN", "_PROXY")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("LANE_HOME", str(home))
    monkeypatch.setenv("LANE_NO_DESKTOP", "1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", run)
    yield m
    m.server.shutdown()
    m.server.server_close()
    shutil.rmtree(run, ignore_errors=True)
