import contextlib
import functools
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from lane.core.conversations import Conversations
from lane.fake import Fake, reply

SRC = Path(__file__).parent.parent / "src" / "lane"


class Driver:
    """Stands in for the supervisor: starts a session process and answers it from a script."""

    def __init__(self, tmp, script=(), python=None, id="main", **conf):
        self.tmp, self.script, self.blocks, self.sent, self.messages = tmp, list(script), {}, [], []
        self.requests, self.cond, self.broken = (
            [],
            threading.Condition(),
            None,
        )  # broken: what a step of the script raised
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        root = conf.pop("root", tmp)
        home = tmp / ".lane"
        full = {
            "id": id,
            "run": "r",
            "root": str(root),
            "home": str(home),
            "dir": str(home / "s" / id),
            **conf,
        }
        self.dir = home / "s" / id
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
        cmd = python or [sys.executable]
        self.proc = subprocess.Popen(
            [*cmd, str(SRC / "core" / "boot.py")],
            env={**env, "LANE_SESSION": json.dumps([r1, w2])},
            pass_fds=[r1, w2],
            cwd=root,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        os.close(r1), os.close(w2)
        sys.path.insert(0, str(SRC.parent))
        from lane.core.wire import Wire

        self.wire = Wire(os.fdopen(r2, "rb"), os.fdopen(w1, "wb"))
        self.limits = (conf.get("config") or {}).get("limits") or {}
        self.wire.send("start", **full)
        self.handlers = {}
        threading.Thread(target=self.read, daemon=True).start()
        self.wait_for(lambda: any(m["op"] in ("ready", "crash") for m in self.sent), 20)
        crash = [m for m in self.sent if m["op"] == "crash"]
        assert not crash, crash[0]["error"]

    def read(self):
        for m in self.wire.read():
            with self.cond:
                self.sent.append(m)
                if m["op"] == "block":
                    self.blocks[m["block"]["id"]] = (
                        m["block"]
                        if "pane" in m["block"]
                        else {**self.blocks.get(m["block"]["id"], {}), **m["block"]}
                    )
                if m["op"] == "message":
                    msg = m["message"]
                    with open(self.dir / "messages.jsonl", "a") as f:
                        f.write(json.dumps(msg) + "\n")
                    self.messages = list(msg["reset"]) if "reset" in msg else [*self.messages, msg]
                self.cond.notify_all()
            if "rid" in m:
                threading.Thread(target=self.answer, args=(m,), daemon=True).start()

    def answer(self, m):
        try:
            out = self.scripted(m)
        except BaseException as e:
            with self.cond:
                self.broken = e
                self.cond.notify_all()
            return
        with contextlib.suppress(OSError, ValueError):  # it has ended
            if m["op"] == "model" and (out or {}).get("kind") == "context":
                from lane.core.supervisor import refused_at

                self.limits = {
                    **self.limits,
                    "context": min(self.limits.get("context") or 128_000, refused_at(m["body"])),
                }
                self.wire.send("config", config={"limits": self.limits}, turn={})
            self.wire.send("answer", rid=m["rid"], **(out or {}))

    def scripted(self, m):
        op = m["op"]
        if op in self.handlers:
            out = self.handlers[op](m)
        elif op == "model":
            self.requests.append(m["body"])
            step = self.script.pop(0) if self.script else "done"
            if callable(step):
                step = step(m["body"])
            out = reply(step)
        elif op == "mcp.list":
            out = {"servers": [{"name": "tracker", "status": "ready"}]}
        else:
            out = {"error": f"no {op} here"}
        return out

    def wait_for(self, test, timeout=10):
        end = time.time() + timeout
        with self.cond:
            while not test():
                if self.broken:
                    raise self.broken
                left = end - time.time()
                if left <= 0 or (self.proc.poll() is not None and self.cond.wait(0.2) is None):
                    raise AssertionError(
                        f"timeout; exit={self.proc.poll()}; blocks={list(self.blocks.values())[-4:]}; sent={[str(m)[:300] for m in self.sent[-5:]]}"
                    )
                self.cond.wait(min(left, 0.2))

    def run(self, op, text, timeout=10):
        """Run a cell or script by hand; returns its output."""
        before = {k for k, b in self.blocks.items() if b["kind"] == "tool"}
        self.wire.send(op, text=text, quiet=True)
        new = lambda: [
            b
            for k, b in self.blocks.items()
            if b["kind"] == "tool" and k not in before and b.get("state") in ("done", "failed")
        ]
        self.wait_for(new, timeout)
        return new()[0]["output"]

    def py(self, text, timeout=10):
        return self.run("python", text, timeout)

    def turn(self, text, timeout=15):
        n = sum(m["op"] == "status" and m["status"] in ("idle", "stopped", "failed") for m in self.sent)
        self.wire.send("user", text=text)
        self.wait_for(
            lambda: (
                sum(m["op"] == "status" and m["status"] in ("idle", "stopped", "failed") for m in self.sent)
                > n
            ),
            timeout,
        )

    def close(self):
        self.wire.send("exit")
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        with contextlib.suppress(OSError):
            self.wire.writer.close()


linux = pytest.mark.skipif(sys.platform != "linux", reason="only Linux has it")


@pytest.fixture(autouse=True)
def loader():
    """Python asks the Live that was made last for all files; after a test that made one that is the interface's again."""
    yield
    if api := sys.modules.get("lane.ui.api"):
        api.live._hook()


@pytest.fixture
def lane(tmp_path):
    made = []

    def start(script=(), **kw):
        d = Driver(kw.pop("tmp", tmp_path), script, **kw)
        made.append(d)
        return d

    yield start
    for d in made:
        d.close()
    for d in made:
        if d.broken:
            raise d.broken


@pytest.fixture
def model(tmp_path, monkeypatch):
    """The made-up model, with a LANE_HOME that uses it; one call costs 0.002 dollars. The project is tmp_path / "project"."""
    m, home = (
        Fake({"*": []}, pace=500, usage={"prompt_tokens": 1000, "completion_tokens": 100}),
        tmp_path / "home",
    )
    m.end = "done"
    home.mkdir(), (tmp_path / "project").mkdir()
    run = tempfile.mkdtemp(prefix="lane-", dir="/tmp")  # socket paths must be short
    m.home(
        home,
        settings={"python": [sys.executable], "retry": {"enabled": False}},
        reasoning=False,
        contextWindow=100_000,
        maxTokens=1000,
    )
    for k in list(os.environ):  # nothing real is in reach
        if k.upper().endswith(("_KEY", "_TOKEN", "_PROXY")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("LANE_HOME", str(home))
    monkeypatch.setenv("LANE_NO_DESKTOP", "1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", run)
    yield m
    m.close()
    shutil.rmtree(run, ignore_errors=True)


@functools.cache
def pythons():
    """Commands for the oldest and newest Python at hand that can run a session."""
    out = [pytest.param([sys.executable], id="own")]
    if shutil.which("uv"):
        for v in ("3.10", "3.13"):
            command = ["uv", "run", "--no-project", "-q", "--python", v, "--with", "ipython", "python"]
            if (
                subprocess.run(
                    [*command, "-V"], capture_output=True, env={**os.environ, "UV_OFFLINE": "1"}
                ).returncode
                == 0
            ):
                out.append(pytest.param(command, id=v))
    return out


@pytest.fixture(autouse=True)
def faults(request, caplog):
    """What goes wrong inside lane stands only in lane.log, or where asyncio says it, so a test fails if it does not name it: @pytest.mark.faults("main crashed")."""
    folder = request.getfixturevalue("tmp_path") if "tmp_path" in request.fixturenames else None
    yield
    named = [text for m in request.node.iter_markers("faults") for text in m.args]
    for r in caplog.get_records("call"):
        if r.name == "asyncio" and r.exc_info:
            assert any(text in r.getMessage() for text in named), f"{r.getMessage()} {r.exc_info[1]!r}"
    for log in (
        [p for deep in ("", "*/", "*/*/") for p in folder.glob(f"{deep}.lane/s/lane.log")] if folder else []
    ):
        for entry in re.split(r"(?m)^(?=\S)", log.read_text(errors="replace")):
            assert "\n    " not in entry or any(text in entry for text in named), (
                f"unexpected in lane.log: {entry}"
            )


__all__ = ["linux", "queue"]


def folder_of(root, name="main"):
    """The folder of a conversation of this project."""
    return Conversations(Path(root, ".lane/s")).path(name)


def listed(root):
    """What the project lists of conversations, in the order in which they were used, and the one on the screen last."""
    its = Conversations(Path(root, ".lane/s"))
    rows = sorted((c for c in its.all().values() if c["listed"]), key=lambda c: c["used"])
    return [c["name"] for c in rows], its.last() and its.all()[its.last()]["name"]
