#!/usr/bin/env python3
"""A desk that nobody sees, to try the interface as a person does: i3 and real kitty windows on a virtual display. Each window is a shell behind
the wall of `lane bench`, in which `lane` is this copy of lane. Needs Xvfb, i3, kitty, bwrap, and import (ImageMagick) for pictures.

desk.py up [-m MODEL] [--cap 5]    start it, in the background; it ends all with it. Without a model of yours a made-up one answers, which costs
                                   nothing and does what you write, step by step: "Let me look. ;; > bash('ls') ;; That is all."
desk.py open NAME [FOLDER]         a window NAME: a shell in FOLDER (below .lane/desk/work), with a home of its own; /opt/tools and /opt/tests are there
desk.py type NAME TEXT             type, without Enter        desk.py key NAME KEY…     such as enter escape ctrl+r alt+up shift+tab
desk.py text NAME                  the screen as text         desk.py shot [FILE]       the whole screen as a PNG, 1600x900
desk.py click X Y [BUTTON]         in pixels of the picture; 4 and 5 are the wheel       desk.py drag X Y X2 Y2
desk.py i3 COMMAND                 such as '[title="^a$"] focus', 'resize shrink width 300 px', 'layout tabbed'
desk.py clipboard                  what lies in it            desk.py cost              dollars and tokens of each window
"""
import argparse
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from lane.bench.harness import Lane  # noqa: E402
from lane.bench.run import SCRIPTED, Scripted, relay  # noqa: E402

DESK, RUN, DISPLAY = ROOT / ".lane/desk", Path(f"/tmp/lane-desk-{os.getuid()}"), ":79"
HOMES, WORK, SHOTS = DESK / "homes", DESK / "work", DESK / "shots"
ENV = {"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"), "LANG": "C.UTF-8", "DISPLAY": DISPLAY, "XDG_RUNTIME_DIR": str(RUN), "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUN}/bus", "LIBGL_ALWAYS_SOFTWARE": "1", "KITTY_CACHE_DIRECTORY": str(RUN)}
QUIET = {"env": ENV, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}


class Told(Scripted):
    """The made-up model: your message has its steps, `> code` for a call, else what it says."""

    def answer(self, id, messages):
        text = lambda m: m["content"] if isinstance(m["content"], str) else "".join(b.get("text", "") for b in m["content"] or [])  # noqa: E731
        at = max((i for i, m in enumerate(messages) if m["role"] == "user" and not text(m).startswith("[")), default=0)
        replies = [[]]  # each ends with a call, as an answer without one ends the turn
        for step in map(str.strip, text(messages[at]).split(";;")):
            replies[-1].append({"name": "ipython", "arguments": {"code": step[1:].strip()}} if step.startswith(">") else step)
            if step.startswith(">"):
                replies.append([])
        n = sum(m["role"] == "assistant" for m in messages[at:])
        return n < len(replies) and replies[n] or ["Done."]


def call(*cmd):
    return subprocess.run([*map(str, cmd)], env=ENV, text=True, capture_output=True, timeout=20)


def kitty(name, *cmd):
    r = call("kitty", "@", "--to", f"unix:{RUN}/{name}.sock", *cmd)
    if r.returncode:
        sys.exit(r.stderr.strip() or "it did not work")
    return r.stdout


def up(*args):
    p = argparse.ArgumentParser(prog="desk.py up")
    p.add_argument("-m", "--model"), p.add_argument("--cap", type=float, default=5)
    a = p.parse_args(args)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    RUN.mkdir(mode=0o700, exist_ok=True)
    for d in (HOMES, WORK, SHOTS):
        d.mkdir(parents=True, exist_ok=True)
    (RUN / "i3.conf").write_text(f"font pango:monospace 9\nipc-socket {RUN}/i3.sock\nfocus_follows_mouse no\nfake-outputs 1600x900+0+0\n")
    running = [subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", "1600x900x24", "-nolisten", "tcp"], **QUIET)]
    time.sleep(1)
    running.append(subprocess.Popen(["i3", "-c", str(RUN / "i3.conf")], **QUIET))
    if shutil.which("dunst"):  # notifications, on a bus of its own: none reaches the user
        (RUN / "bus").unlink(missing_ok=True)
        running.append(subprocess.Popen(["dbus-daemon", "--session", "--nofork", f"--address=unix:path={RUN}/bus"], **QUIET))
        running.append(subprocess.Popen(["sh", "-c", f"until [ -S {RUN}/bus ]; do sleep 0.1; done; exec dunst -config /dev/null"], **QUIET))
    try:
        with tempfile.TemporaryDirectory() as made_up, relay(HOMES, [a.model or SCRIPTED], a.cap, home=None if a.model else Told().home(made_up)) as (socket, models):
            (RUN / "desk.json").write_text(json.dumps({"socket": socket, "model": models[0], "cap": a.cap}))
            print("ready", flush=True)
            running[0].wait()
    finally:
        for p in reversed(running):
            p.terminate()


def open_(name, folder="project"):
    d, ids = json.loads((RUN / "desk.json").read_text()), HOMES / "names.json"
    known = json.loads(ids.read_text()) if ids.exists() else {}
    id = known.setdefault(name, secrets.token_hex(3))
    ids.write_text(json.dumps(known))
    at, work = HOMES / id, WORK / folder
    (at / "home/bin").mkdir(parents=True, exist_ok=True), work.mkdir(parents=True, exist_ok=True)
    (at / "work").unlink(missing_ok=True), (at / "work").symlink_to(work)
    mine = at / "home/.config/lane/settings.json"
    kept = mine.read_text() if mine.exists() else None
    h = Lane(code=str(ROOT / "src")).prepare(id, None, at, d["model"], 0, "high", d["socket"])
    if kept:
        old = json.loads(kept)
        mine.write_text(json.dumps({**json.loads(mine.read_text()), **{k: v for k, v in old.items() if not k.startswith("default")}}))  # what was changed in /settings stays
    (h.home / "bin/lane").write_text(f'#!/bin/sh\nexec {sys.executable} -P -m lane.cli "$@"\n'), (h.home / "bin/lane").chmod(0o755)
    cmd = h.behind([sys.executable, "-P", "/run/inside.py", "bash", "-c", "export PATH=$HOME/bin:$PATH; exec bash --norc -i"], {ROOT / x: f"/opt/{x}" for x in ("tools", "tests")})
    cmd.remove("--new-session")  # it needs a terminal of its own
    (RUN / f"{name}.sock").unlink(missing_ok=True)
    with open(RUN / f"{name}.log", "w") as log:
        subprocess.Popen(["kitty", "--title", name, "-o", "allow_remote_control=socket-only", "-o", "confirm_os_window_close=0", "-o", "update_check_interval=0", "-o", "startup_session=none",
                          "--listen-on", f"unix:{RUN}/{name}.sock", *cmd], **{**QUIET, "stderr": log}, start_new_session=True)
    for _ in range(50):
        time.sleep(0.2)
        if (RUN / f"{name}.sock").exists():
            return print("open")
    sys.exit((RUN / f"{name}.log").read_text()[-500:])


def mouse(*steps):
    code = "import sys, time; from Xlib import X, display; from Xlib.ext import xtest as t\nd = display.Display()\nfor s in sys.argv[1:]:\n    k, *v = s.split(',')\n    v = [int(x) for x in v]\n" \
           "    t.fake_input(d, X.MotionNotify, x=v[0], y=v[1]) if k == 'to' else t.fake_input(d, X.ButtonPress if k == 'down' else X.ButtonRelease, v[0]); d.sync(); time.sleep(0.05)"
    r = subprocess.run(["uv", "run", "-q", "--no-project", "--with", "python-xlib", "python", "-c", code, *steps], env={**ENV, "PATH": os.environ["PATH"]}, text=True, capture_output=True)
    if r.returncode:
        sys.exit(r.stderr[-400:])


def key(name, *keys):
    for k in keys:
        kitty(name, "send-key", k)
        time.sleep(0.05)


def text(name):
    """Without the empty lines and rows of blanks, which only cost tokens."""
    print("\n".join(re.sub("  +", "  ", x) for x in kitty(name, "get-text").splitlines() if x.strip()))


def shot(file=None):
    file = Path(file or SHOTS / f"{time.strftime('%H%M%S')}.png")
    print(call("import", "-window", "root", file).stderr or file)


def drag(x, y, x2, y2):
    mouse(f"to,{x},{y}", "down,1", f"to,{(int(x) + int(x2)) // 2},{(int(y) + int(y2)) // 2}", f"to,{x2},{y2}", "up,1")


def cost():
    for name, id in json.loads((HOMES / "names.json").read_text()).items():
        rows = []
        with contextlib.suppress(FileNotFoundError):
            rows = [json.loads(x) for x in (HOMES / id / "requests.jsonl").read_text().splitlines()]
        total = {k: sum((r.get("usage") or {}).get(k) or 0 for r in rows) for k in ("input", "cached", "output")}
        print(f"{name}: ${sum(r['cost'] for r in rows):.2f}, {len(rows)} requests, {total}")


COMMANDS = {
    "up": up, "open": open_, "key": key, "text": text, "shot": shot, "drag": drag, "cost": cost,
    "type": lambda name, words: kitty(name, "send-text", "--", words.replace("\\", "\\\\")),
    "click": lambda x, y, button="1": mouse(f"to,{x},{y}", f"down,{button}", f"up,{button}"),
    "i3": lambda *a: print(call("i3-msg", "-s", RUN / "i3.sock", *a).stdout.strip()),
    "clipboard": lambda: print(call("xclip", "-selection", "clipboard", "-o").stdout),
}

if __name__ == "__main__":
    what, *a = sys.argv[1:] or ["help"]
    if what not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[what](*a)
