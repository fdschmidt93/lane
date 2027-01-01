"""The documentation names only what exists, and its examples run."""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import lane as package

ROOT = Path(__file__).parent.parent


def blocks(file, lang):
    return re.findall(rf"```{lang}\n(.*?)```", (ROOT / "docs" / file).read_text(), re.S)


@pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
def test_the_python_of_embedding(model, tmp_path, monkeypatch, capsys):
    (
        (tmp_path / "path/to").mkdir(parents=True),
        (tmp_path / "project").rename(tmp_path / "path/to/project"),
        monkeypatch.chdir(tmp_path),
    )
    model.script["*"] = [
        '[{"file": "a.py", "line": 3, "problem": "a hole"}]',
        {"python": "order(1234)"},
        "It was empty.",
        "42",
    ]
    db = SimpleNamespace(orders=SimpleNamespace(get=lambda id: {"id": id, "items": []}))
    one, two = blocks("embedding.md", "python")[:2]
    exec(one, {}), exec(two, names := {"lane": package, "db": db})
    out = capsys.readouterr().out
    assert (
        "a.py 3 a hole\n" in out
        and out.endswith("It was empty.")
        and names["n"] == 42
        and "{'id': 1234, 'items': []}" in model.text()
    )


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("bwrap")), reason="no node")
def test_the_proxy_of_embedding_http(model, tmp_path):
    (tmp_path / "assistant").mkdir()
    model.script["*"] = ["hello from here"]
    port, own = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))
    port, own = [(s.getsockname()[1], s.close())[0] for s in (port, own)]
    code = blocks("embedding-http.md", "js")[0].replace("8010", str(port))
    (tmp_path / "app.mjs").write_text(
        f"{code}\nhttp.createServer((q, s) => lane(q, s, q.headers.user)).listen({own}, '127.0.0.1');"
    )
    env = {**os.environ, "LANE_TOKEN": "secret", "PYTHONPATH": str(ROOT / "src")}
    serve = [
        sys.executable,
        "-m",
        "lane.cli",
        "serve",
        "-C",
        "assistant",
        "--names",
        "app.example.com",
        "--cap",
        "0.5",
        "--port",
        str(port),
    ]
    running = [
        subprocess.Popen(x, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for x in (serve, ["node", "app.mjs"])
    ]

    def ask(path, *more, host="app.example.com", user="7"):
        r = subprocess.run(
            [
                "curl",
                "-s",
                "-w",
                " %{http_code}",
                "-H",
                f"Host: {host}",
                "-H",
                f"User: {user}",
                *more,
                f"http://127.0.0.1:{own}/lane{path}",
            ],
            capture_output=True,
            text=True,
        )
        text, _, code = r.stdout.rpartition(" ")
        return int(code), text

    try:
        end = time.time() + 30
        while ask("/chats")[0] in (0, 502):  # they are starting
            assert time.time() < end and all(p.poll() is None for p in running)
            time.sleep(0.1)
        assert (
            ask("/chats") == (200, "[]")
            and ask("/chats", user="")[0] == 403
            and ask("/chats", host="evil.example")[0] == 403
        )
        id = json.loads(ask("/chats", "-H", "Content-Type: application/json", "-d", '{"text": "hi"}')[1])[
            "id"
        ]
        end = time.time() + 20
        while (chat := json.loads(ask(f"/chats/{id}")[1]))["status"] != "idle":
            assert time.time() < end
            time.sleep(0.1)
        assert chat["blocks"][-1]["md"] == "hello from here" and ask(f"/chats/{id}", user="8")[0] == 404
        assert (
            "hello from here" in ask(f"/chats/{id}/events", "-m", "1")[1]
            and "export class LaneChat" in ask("/lane.js")[1]
        )
    finally:
        for p in running:
            p.terminate(), p.wait(20)


def test_the_examples_of_the_readme_run(lane, tmp_path):
    s = lane()
    readme, extending = (
        re.findall(r"^```python\n(.*?)^```", (ROOT / f).read_text(), re.M | re.S)
        for f in ("README.md", "docs/extending.md")
    )
    (chart, _, cell, plugin, _), (same, command) = readme, extending
    assert plugin == same and plugin in (ROOT / "src/lane/tour/guard.py").read_text()
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src/a.py").write_text("retries = 3\n")
    s.py("bash('git init -q')")
    cell = "\n".join(
        x.replace("print(me), ", "") for x in cell.splitlines() if "agent(" not in x and "npm" not in x
    )
    (tmp_path / "runs.jsonl").write_text(
        '{"run": "a", "step": 1, "loss": 2}\n{"run": "a", "step": 2, "loss": 1}\n'
    )
    (tmp_path / "sweep.csv").write_text("lr,batch,ndcg\n1e-4,32,0.6\n3e-4,32,0.7\n")
    for row in chart.splitlines():  # each line on its own, as a user types them
        assert "Error" not in s.py(row)
    assert "Error" not in s.py(cell) and (tmp_path / "src/a.py").read_text() == "retries = 5\n"
    s.py(f"write(me.folder / 'plugins/guard.py', {plugin.strip()!r})")
    s.handlers["ask"] = lambda m: {"answer": "no" if "origin" in m["question"] else "yes"}
    s.wait_for(lambda: "the user said no" in s.py("bash('git push origin')"))
    assert "the user said no" not in s.py("bash('git push')")  # you have allowed it
    s.py(f"write(me.folder / 'plugins/review.py', {command.strip()!r})")
    s.py("1")
    s.wire.send("command", line="/review mind the names")
    s.wait_for(lambda: "mind the names" in str(s.requests))


def test_keys_of_the_readme_exist():
    guides = [f"docs/{x}.md" for x in ("using", "agents", "pane", "models", "extending", "safety")]
    keys = "".join((ROOT / f"src/lane/ui/{f}.py").read_text() for f in ("defaults", "app", "history"))
    for k in re.findall(r"`Ctrl\+(\w)`", "".join((ROOT / f).read_text() for f in guides)):
        assert f"ctrl+{k.lower()}" in keys or k in "JV", k  # these two come from Textual
