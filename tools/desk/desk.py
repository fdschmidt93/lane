#!/usr/bin/env python3
"""A desk that nobody sees, to try the interface as a person does: i3 and real kitty windows on a virtual display. Each window is a shell behind
the wall of `lane bench`, in which `lane` is this copy of lane. Needs Xvfb, i3, kitty, bwrap, and import (ImageMagick) for pictures.

desk.py up [-m MODEL] [--cap 5]    start it, in the background; it ends all with it. Without a model of yours a made-up one answers (lane/fake.py), which costs
                                   nothing and does what your message says: "Let me look. ;; > print(1) ;; ! ls ;; That is all.", or
                                   "scene team": one of scenes/, or of your own in .lane/desk/scenes/. "scene" alone names them
desk.py open NAME [FOLDER]         a window NAME: a shell in FOLDER (below .lane/desk/work), with a home of its own; /opt/tools and /opt/tests are there
desk.py type NAME TEXT             type, without Enter        desk.py key NAME KEY…     such as enter escape ctrl+r alt+up shift+tab
desk.py text NAME                  the screen as text         desk.py shot [FILE]       the whole screen as a PNG, 1600x900
desk.py click X Y [BUTTON]         in pixels of the picture; 4 and 5 are the wheel       desk.py drag X Y X2 Y2
desk.py i3 COMMAND                 such as '[title="^a$"] focus', 'resize shrink width 300 px', 'layout tabbed'
desk.py clipboard                  what lies in it            desk.py cost              dollars and tokens of each window
desk.py wait NAME TEXT [SECONDS]   until TEXT is on the screen (20)                     desk.py down              ends it

DESK=2 before a command means another desk, with its own display, homes and folders. Programs in its folder bin/ are there for the windows.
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
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from lane.bench.harness import Lane
from lane.bench.run import SCRIPTED, relay
from lane.fake import Fake

N = int(os.environ.get("DESK", 0))
DESK, RUN, DISPLAY = ROOT / f".lane/desk{N or ''}", Path(f"/tmp/lane-desk-{os.getuid()}-{N}"), f":{79 + N}"
HOMES, WORK, SHOTS = DESK / "homes", DESK / "work", DESK / "shots"
SCENES = ROOT / "tools/desk/scenes", DESK / "scenes"
ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": os.path.expanduser("~"),
    "LANG": "C.UTF-8",
    "DISPLAY": DISPLAY,
    "XDG_RUNTIME_DIR": str(RUN),
    "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUN}/bus",
    "LIBGL_ALWAYS_SOFTWARE": "1",
    "KITTY_CACHE_DIRECTORY": str(RUN),
}
BUS = f"""<busconfig><type>session</type><listen>unix:path={RUN}/bus</listen><policy context="default"><allow send_destination="*" eavesdrop="true"/>
<allow eavesdrop="true"/><allow own="*"/></policy></busconfig>"""  # it starts no services, such as portals and gvfs, which the usual one does as soon as kitty asks
QUIET = {"env": ENV, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}


def call(*cmd: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*map(str, cmd)], env=ENV, text=True, capture_output=True, timeout=20)


def kitty(name: str, *cmd: str) -> str:
    r = call("kitty", "@", "--to", f"unix:{RUN}/{name}.sock", *cmd)
    if r.returncode:
        sys.exit(r.stderr.strip() or "it did not work")
    return r.stdout


def made() -> Fake:
    fake = Fake(scenes=SCENES)
    fake.requests, fake.paths = deque(maxlen=9), deque(maxlen=9)  # it runs for hours
    return fake


@contextlib.contextmanager
def display() -> Iterator[subprocess.Popen[bytes]]:
    """The display with i3, and a desktop that shows notifications."""
    RUN.mkdir(mode=0o700, exist_ok=True)
    (RUN / "i3.conf").write_text(
        f"font pango:monospace 9\nipc-socket {RUN}/i3.sock\nfocus_follows_mouse no\nfake-outputs 1600x900+0+0\n"
    )
    screen = ["-screen", "0", "1600x900x24", "-nolisten", "tcp"]
    if "-crtcs" in call("Xvfb", "-help").stderr:  # an Xvfb that else keeps the mouse within 1280x1024
        screen += ["-crtcs", "1@1600x900"]
    running = [subprocess.Popen(["Xvfb", DISPLAY, *screen], **QUIET)]
    try:
        time.sleep(1)
        running.append(subprocess.Popen(["i3", "-c", str(RUN / "i3.conf")], **QUIET))
        if shutil.which("dunst"):  # notifications, on a bus of its own: none reaches the user
            (RUN / "bus").unlink(missing_ok=True)
            (RUN / "bus.conf").write_text(BUS)
            running.append(
                subprocess.Popen(["dbus-daemon", f"--config-file={RUN}/bus.conf", "--nofork"], **QUIET)
            )
            running.append(
                subprocess.Popen(
                    ["sh", "-c", f"until [ -S {RUN}/bus ]; do sleep 0.1; done; exec dunst -config /dev/null"],
                    **QUIET,
                )
            )
        yield running[0]
    finally:
        for p in reversed(running):
            p.terminate()


def up(*args: str) -> None:
    p = argparse.ArgumentParser(prog="desk.py up")
    p.add_argument("-m", "--model"), p.add_argument("--cap", type=float, default=5)
    a = p.parse_args(args)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    for d in (HOMES, WORK, SHOTS):
        d.mkdir(parents=True, exist_ok=True)
    with (
        display() as screen,
        tempfile.TemporaryDirectory() as made_up,
        relay(
            HOMES, [a.model or SCRIPTED], a.cap, home=None if a.model else made().home(made_up, "/{run}")
        ) as (socket, models),
    ):
        (RUN / "desk.json").write_text(
            json.dumps({"socket": socket, "model": models[0], "cap": a.cap, "pid": os.getpid()})
        )
        print("ready", flush=True)
        screen.wait()


def open_(name: str, folder: str = "project") -> None:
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
        mine.write_text(
            json.dumps(
                {
                    **json.loads(mine.read_text()),
                    **{k: v for k, v in old.items() if not k.startswith("default")},
                }
            )
        )  # what was changed in /settings stays
    for command, module in ("lane", "lane.cli"), ("lanes", "lane.lanes"):
        (
            (h.home / "bin" / command).write_text(f'#!/bin/sh\nexec {sys.executable} -P -m {module} "$@"\n'),
            (h.home / "bin" / command).chmod(0o755),
        )
    cmd = h.behind(
        [
            sys.executable,
            "-P",
            "/run/inside.py",
            "bash",
            "-c",
            "export PATH=$HOME/bin:/opt/bin:$PATH KITTY_WINDOW_ID=1; exec bash --norc -i",
        ],
        {ROOT / x: f"/opt/{x}" for x in ("tools", "tests")}
        | ({DESK / "bin": "/opt/bin"} if (DESK / "bin").is_dir() else {}),
    )
    cmd.remove("--new-session")  # it needs a terminal of its own
    window(name, *cmd)
    print("open")


def window(name: str, *cmd: str) -> subprocess.Popen[bytes]:
    """A kitty window with a command in it, that kitty() reaches by its name. Returns its process."""
    (RUN / f"{name}.sock").unlink(missing_ok=True)
    with open(RUN / f"{name}.log", "w") as log:
        p = subprocess.Popen(
            [
                "kitty",
                "--title",
                name,
                "-o",
                "allow_remote_control=socket-only",
                "-o",
                "confirm_os_window_close=0",
                "-o",
                "update_check_interval=0",
                "-o",
                "startup_session=none",
                "--listen-on",
                f"unix:{RUN}/{name}.sock",
                *cmd,
            ],
            **{**QUIET, "stderr": log},
            start_new_session=True,
        )
    for _ in range(150):  # the first time on a Mac takes long
        time.sleep(0.2)
        if (RUN / f"{name}.sock").exists():
            return p
        if p.poll() is not None:
            break
    sys.exit((RUN / f"{name}.log").read_text()[-500:])


def mouse(*steps: str) -> None:
    code = (
        "import sys, time; from Xlib import X, display; from Xlib.ext import xtest as t\nd = display.Display()\nfor s in sys.argv[1:]:\n    k, *v = s.split(',')\n    v = [int(x) for x in v]\n"
        "    t.fake_input(d, X.MotionNotify, x=v[0], y=v[1]) if k == 'to' else t.fake_input(d, X.ButtonPress if k == 'down' else X.ButtonRelease, v[0]); d.sync(); time.sleep(0.05)"
    )
    r = subprocess.run(
        ["uv", "run", "-q", "--no-project", "--with", "python-xlib", "python", "-c", code, *steps],
        env={**ENV, "PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
    )
    if r.returncode:
        sys.exit(r.stderr[-400:])


def key(name: str, *keys: str) -> None:
    for k in keys:
        kitty(name, "send-key", k)
        time.sleep(0.05)


def text(name: str) -> None:
    """Without the empty lines and rows of blanks, which only cost tokens."""
    print("\n".join(re.sub("  +", "  ", x) for x in kitty(name, "get-text").splitlines() if x.strip()))


def wait(name: str, words: str, seconds: float | str = 20) -> None:
    end = time.time() + float(seconds)
    while words not in " ".join(kitty(name, "get-text").split()):
        if time.time() > end:
            text(name)
            sys.exit(f"after {seconds} s there is no {words!r}")
        time.sleep(0.2)


def shot(file: str | None = None) -> None:
    file = Path(file or SHOTS / f"{time.strftime('%H%M%S')}.png")
    print(call("import", "-window", "root", file).stderr or file)


def drag(x: str, y: str, x2: str, y2: str) -> None:
    mouse(
        f"to,{x},{y}",
        "down,1",
        f"to,{(int(x) + int(x2)) // 2},{(int(y) + int(y2)) // 2}",
        f"to,{x2},{y2}",
        "up,1",
    )


def cost() -> None:
    for name, id in json.loads((HOMES / "names.json").read_text()).items():
        rows: list[dict[str, Any]] = []
        with contextlib.suppress(FileNotFoundError):
            rows = [json.loads(x) for x in (HOMES / id / "requests.jsonl").read_text().splitlines()]
        total = {
            k: sum((r.get("usage") or {}).get(k) or 0 for r in rows) for k in ("input", "cached", "output")
        }
        print(f"{name}: ${sum(r['cost'] for r in rows):.2f}, {len(rows)} requests, {total}")


COMMANDS = {
    "up": up,
    "open": open_,
    "key": key,
    "text": text,
    "shot": shot,
    "wait": wait,
    "down": lambda: os.kill(json.loads((RUN / "desk.json").read_text())["pid"], signal.SIGTERM),
    "drag": drag,
    "cost": cost,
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
