#!/usr/bin/env python3
"""lane on every way to a terminal, as a person sees it: a real kitty window, directly or through ssh, in it nothing, tmux or herdr, and in that lane with a
made-up model. The same checks on each way; one table comes out.

ways.py                       all six ways, as many at once as there is memory for
ways.py ssh-herdr tmux        some of them: plain, tmux, herdr, ssh-plain, ssh-tmux, ssh-herdr
ways.py -k copy               only checks with this in their name
ways.py ssh-herdr --stay      set it up and leave it, to try things by hand: `DESK=720 tools/desk/desk.py text way`, also type, key, shot. Ctrl+C ends it
ways.py get                   fetch the programs in PINS into .lane/ways/bin, or the folder $WAYS_BIN
ways.py probe                 only whether kitty gets a window here, and whether it can be looked at

A cell is ok, FAILS, or known: that is in KNOWN with its reason. It exits with 1 if something fails that is not known, and says what is known and works by now.
A new check is a function in CHECKS that gets the way w: it does something, and `w.see(…)`, `w.heard(…)` or `w.in_clipboard(…)` says
what must come of it; otherwise it raises Wrong. What is on the screen when one fails is in .lane/ways/seen. Needs Xvfb, i3, dunst, xclip, import, bwrap and sshd."""

from __future__ import annotations

import argparse
import ast
import base64
import concurrent.futures
import contextlib
import hashlib
import itertools
import json
import os
import platform
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, NoReturn

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DESK", "720")  # not that of somebody who has one up
sys.path[:0] = [str(ROOT / "tools/desk"), str(ROOT / "src")]
import desk
from rich.cells import cell_len

MAC = sys.platform == "darwin"
BIN = Path(os.environ.get("WAYS_BIN") or ROOT / ".lane/ways/bin")
SEEN = ROOT / ".lane/ways/seen"  # the screen at each failure
GITHUB = "https://github.com"
PINS = {  # the versions that all is tested with: {program: (version, {system: (address, its SHA-256)})}
    "kitty": (
        "0.51.1",
        {
            "Linux": (
                f"{GITHUB}/kovidgoyal/kitty/releases/download/v0.51.1/kitty-0.51.1-x86_64.txz",
                "d309be978f017dbdcccae175d281092fefe7c8bc64478fa620581604ab0b53c0",
            ),
            "Darwin": (
                f"{GITHUB}/kovidgoyal/kitty/releases/download/v0.51.1/kitty-0.51.1.dmg",
                "7a1c492103d7e5ff825351bdda1833bdf6f95d33da9e1ae22e52f61cc5ec013e",
            ),
        },
    ),
    "tmux": (
        "3.8a",
        {
            "Linux": (
                f"{GITHUB}/tmux/tmux-builds/releases/download/v3.8a/tmux-3.8a-linux-x86_64.tar.gz",
                "246a351ab97115f5ed73b76e34cf483e7fdfbee36ba0b1d2ccac6b3210b59c20",
            ),
            "Darwin": (
                f"{GITHUB}/tmux/tmux-builds/releases/download/v3.8a/tmux-3.8a-macos-arm64.tar.gz",
                "548ea629c0439c44d8fdae413af509aa26e1ede9fc579fd9bdd731ef7d918aa9",
            ),
        },
    ),
    "herdr": (
        "0.9.5",
        {
            "Linux": (
                f"{GITHUB}/herdrdev/herdr/releases/download/v0.9.5/herdr-linux-x86_64",
                "14d9e8bc8b4a9e0118d77c32266f76d461f09b40342eb23752960bd89f59929d",
            ),
            "Darwin": (
                f"{GITHUB}/herdrdev/herdr/releases/download/v0.9.5/herdr-macos-aarch64",
                "fb77c2232a05a8035421382c894392f4174e4e38a18e48af3dd0290157c3a7e2",
            ),
        },
    ),
    "nvim": (
        "0.13.0",
        {
            "Linux": (
                f"{GITHUB}/neovim/neovim/releases/download/v0.13.0/nvim-linux-x86_64.tar.gz",
                "c5729f72f4e1928b5a986237f6b9e0751471724734389c3d6110dab857a805a0",
            ),
            "Darwin": (
                f"{GITHUB}/neovim/neovim/releases/download/v0.13.0/nvim-macos-arm64.tar.gz",
                "e7370c530d093f0e3091fb49a0251f541bfa2dcadc09f39acc78521e0f011c47",
            ),
        },
    ),
}

# -- what a way is made of --------------------------------------------------------------------------------------------
WAYS = "plain", "tmux", "herdr", "ssh-plain", "ssh-tmux", "ssh-herdr"
LAYERS = {  # what begins it, and comes back to it if it runs; the keys that leave it; the prompt of the shell in it
    "ssh": ("bash $TOOLS/desk/hop.sh", None, "remote$"),
    "tmux": ("tmux new -A -s way", ("ctrl+b", "d"), "in tmux$"),
    "herdr": ("herdr", ("ctrl+b", "q"), "in herdr$"),
}
FILES = {  # in the home folder of lane's computer
    ".bashrc": 'PS1="${HERDR_ENV:+in herdr}${TMUX:+in tmux}"; PS1="${PS1:-here}$ "; HISTFILE=\n',
    ".bash_profile": ". ~/.bashrc\n",
    ".tmux.conf": "\n".join(re.findall(r"`(set -g [^`]+)`", (ROOT / "docs/using.md").read_text()))
    if (ROOT / "docs/using.md").exists()
    else "",  # what we tell people to set
    ".config/herdr/config.toml": 'onboarding = false\n[update]\nversion_check = false\nmanifest_check = false\n[ui.toast]\ndelivery = "terminal"\n',
    ".config/lane/ui/listen.py": '''"""While ~/keys is there, keys are written into it and do nothing."""
from pathlib import Path
from textual.events import Key
from lane.ui import api
App, F = type(api._App.now), Path.home() / "keys"
was = App.was = getattr(App, "was", App.on_event)
async def on_event(self, event):
    if not isinstance(event, Key) or not F.exists():
        return await was(self, event)
    self.kept.taken(event)
    with F.open("a") as f:
        f.write(event.key + "\\n")
App.on_event = on_event
''',
}


# a step of the mouse: ("to", column, line), ("down", button) or ("up", button)
Mouse = tuple[str, int] | tuple[str, int, int]


class Wrong(Exception):
    """What was seen instead."""


class Skip(Exception):
    """Why it cannot be tried here. A check finds that out before it does anything."""


class Linux:
    """kitty on a display that nobody sees, with a clipboard and a desktop of its own."""

    display, clipboard = staticmethod(desk.display), ("xclip", "-selection", "clipboard")

    def i3(self, *words: str) -> str:
        return desk.call("i3-msg", "-s", desk.RUN / "i3.sock", *words).stdout

    def window(self, *cmd: str) -> subprocess.Popen[bytes]:
        p = desk.window("way", *cmd)
        self.i3("floating enable, move position 0 0")
        return p

    def copied(self) -> str:
        return desk.call(*self.clipboard, "-o").stdout

    def copy(self, text: str) -> None:
        subprocess.run(self.clipboard, input=text, text=True, **desk.QUIET)
        while self.copied() != text:  # xclip goes on in the background, and may not have it yet
            time.sleep(0.02)

    def area(self) -> tuple[int, int, int, int]:
        """Where the window is, in pixels: left, top, width, height."""

        def find(n: dict[str, Any]) -> dict[str, Any] | None:
            return (
                n
                if n.get("window")
                else next(filter(None, map(find, n["nodes"] + n["floating_nodes"])), None)
            )

        n = find(json.loads(self.i3("-t", "get_tree")))
        at = n["window_rect"]
        return n["rect"]["x"] + at["x"], n["rect"]["y"] + at["y"], at["width"], at["height"]

    def pixels(self) -> tuple[int, bytes]:
        """(width of the screen, all of it as bytes: red, green, blue …)."""
        return 1600, subprocess.run(
            ["import", "-window", "root", "-depth", "8", "rgb:-"], env=desk.ENV, stdout=subprocess.PIPE
        ).stdout

    def mouse(self, w: Way, *steps: Mouse) -> None:
        if not steps:
            return
        (x, y, *_), (wide, high) = self.area(), w.cell()
        desk.mouse(
            *(
                f"to,{int(x + (s[1] + 0.5) * wide)},{int(y + (s[2] + 0.5) * high)}"
                if s[0] == "to"
                else f"{s[0]},{s[1]}"
                for s in steps
            )
        )

    def look_away(self, away: bool = True) -> None:
        self.i3(f"workspace {1 + away}")

    def notes(self) -> str:
        """The notifications that have come."""
        if not shutil.which("dunstctl"):
            raise Skip("there is no dunst")
        desk.call("dunstctl", "close-all")
        return desk.call("dunstctl", "history").stdout


class Mac:
    """kitty in a window of its own, over the whole screen. One way at a time, as there is only one clipboard. Written from documentation, not tried yet."""

    @contextlib.contextmanager
    def display(self) -> Iterator[None]:
        desk.RUN.mkdir(mode=0o700, exist_ok=True)
        yield

    def window(self, *cmd: str) -> subprocess.Popen[bytes]:
        return desk.window("way", *cmd)

    def copied(self) -> str:
        return subprocess.run(
            ["pbpaste"], env={"LC_ALL": "en_US.UTF-8"}, stdout=subprocess.PIPE
        ).stdout.decode()

    def copy(self, text: str) -> None:
        subprocess.run(["pbcopy"], env={"LC_ALL": "en_US.UTF-8"}, input=text.encode())

    def pixels(self) -> tuple[int, bytes]:
        """A BMP is the pixels from below, in blue, green, red and perhaps alpha."""
        file = desk.RUN / "screen"
        subprocess.run(["screencapture", "-x", "-t", "bmp", str(file)])
        data = file.read_bytes()
        at, wide, high, each = (
            int.from_bytes(data[10:14], "little"),
            *struct.unpack("<ii", data[18:26]),
            data[28] // 8,
        )
        rows = [
            data[n : n + wide * each]
            for n in range(at, at + (wide * each + 3) // 4 * 4 * abs(high), (wide * each + 3) // 4 * 4)
        ][:: -1 if high > 0 else 1]
        out = bytearray(3 * wide * abs(high))
        for n in range(3):
            out[n::3] = b"".join(row[2 - n :: each] for row in rows)
        return wide, bytes(out)

    def area(self) -> NoReturn:
        raise Skip("nobody says where the window is")

    def mouse(self, w: Way, *steps: Mouse) -> NoReturn:
        raise Skip("the mouse is only tried on Linux")

    def notes(self) -> NoReturn:
        raise Skip("macOS does not say which notifications it has shown")


class Way:
    """An outer terminal, a computer with lane, and what is between them."""

    def __init__(self, name: str, outer: Linux | Mac) -> None:
        self.layers, self.outer = [x for x in name.split("-") if x != "plain"], outer
        self.all = contextlib.ExitStack()
        self.light = False

    # -- setting up
    def begin(self, light: bool = False) -> None:
        """All of it anew, up to lane."""
        self.end()
        conf = desk.RUN / "kitty/kitty.conf"
        conf.parent.mkdir(exist_ok=True)
        conf.write_text(
            "remember_window_size no\ninitial_window_width 130c\ninitial_window_height 36c\nmacos_quit_when_last_window_closed yes\nclipboard_control write-clipboard write-primary read-clipboard read-primary\n"
            + "background #ffffff\nforeground #222222\n" * light
        )
        self.inside, self.home = self.all.enter_context(computer(desk.RUN / "c"))
        self.all.callback(self.close)
        self.window: subprocess.Popen[bytes] | None = None
        self.open()
        self.lane()

    def end(self) -> None:
        self.all.close()

    def open(self) -> None:
        """A new window, and in it the way to the shell where lane is started, or runs already."""
        self.window = self.outer.window(*self.inside, "bash", "-i")
        self.see("here$")
        for x in self.layers:
            self.go(x)

    def go(self, layer: str) -> None:
        start, _, prompt = LAYERS[layer]
        self.type(start + "\r")
        self.see(lambda t: self.prompt(t, prompt) or LANE.search(t))

    def close(self) -> None:
        """As when the terminal crashes."""
        if self.window:
            self.window.kill(), self.window.wait()

    def lane(self) -> None:
        # not one look: tmux may just draw all of it anew
        if self.prompt(self.see(lambda t: self.prompt(t) or LANE.search(t))):
            self.type("lane\r")
        self.see(LANE, 20)

    def prompt(self, text: str, words: str | None = None) -> bool:
        """Is the last thing on the screen the prompt of a shell?"""
        return any(
            re.search(re.escape(x) + r"\s*$", text, re.M)
            for x in ([words] if words else ["here$", *(p for *_, p in LAYERS.values())])
        )

    def kitty(self, cmd: str, **payload: object) -> Any:
        """Ask kitty, by its protocol for that: https://sw.kovidgoyal.net/kitty/rc_protocol/. `kitty @` would be a process each time, and this is asked all the time."""
        got, end = b"", b"\x1b\\"
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            s.connect(f"{desk.RUN}/way.sock")
            s.sendall(
                b"\x1bP@kitty-cmd"
                + json.dumps({"cmd": cmd, "version": [0, 40, 0], "payload": payload}).encode()
                + end
            )
            while not got.endswith(end):
                if not (more := s.recv(1 << 20)):
                    raise Wrong("kitty has ended")
                got += more
        r = json.loads(got.partition(b"@kitty-cmd")[2].removesuffix(end))
        if not r["ok"]:
            raise Wrong(r["error"])
        return r.get("data")

    # -- what a person does
    def type(self, text: str) -> None:
        self.kitty("send-text", data="base64:" + base64.b64encode(text.encode()).decode())

    def key(self, *keys: str) -> None:
        for k in keys:
            self.kitty(
                "send-key",
                keys=[k.replace("pageup", "page_up").replace("pagedown", "page_down").replace("minus", "-")],
            )
            time.sleep(0.02)
            if (
                k == "escape"
            ):  # where it is only the beginning of other keys, as in tmux, the next one must not come within 0.1 s
                time.sleep(0.15)

    def say(self, text: str) -> None:
        self.type(text + "\r")

    def says(self, text: str, **how: object) -> None:
        """Let the agent say this, at once or as in `how`, see lane/fake.py."""
        (self.home / "scenes").mkdir(exist_ok=True)
        (self.home / "scenes/say.py").write_text(f"steps = {[{'say': text, 'pace': 0, **how}]!r}")
        self.say("scene say")
        if not how:
            self.see(text.splitlines()[-1][-20:].strip(), 15), self.see(LANE)

    def paste(self, text: str | None = None) -> None:
        """With the key of the terminal; a text comes into the clipboard before that."""
        if text is not None:
            self.outer.copy(text)
        self.kitty("action", action="paste_from_clipboard")

    def mouse(self, *steps: Mouse) -> None:
        """Steps are ("to", column, line), ("down", button) and ("up", button). Without any: Skip if there is no mouse here."""
        self.outer.mouse(self, *steps)

    # -- what a person sees
    def screen(self) -> str:
        return self.kitty("get-text")

    def text(self) -> str:
        """The screen without the list that herdr has at its left."""
        t = self.screen()
        return "\n".join(x.partition("│")[2] for x in t.splitlines()) if HERDR.search(t) else t

    def see(self, what: str | re.Pattern[str] | Callable[[str], object], seconds: float = 8) -> str:
        """Wait until these words are on the screen, or this pattern, or what a function of the text says. Returns the text."""
        test = (
            what
            if callable(what)
            else what.search
            if isinstance(what, re.Pattern)
            else lambda t: what in " ".join(t.split())
        )
        end = time.time() + seconds
        while not test(text := self.text()):
            if time.time() > end:
                last = " / ".join(re.sub(r"\s+", " ", x).strip() for x in text.splitlines() if x.strip(" │"))[
                    -160:
                ]
                raise Wrong(
                    f"{'this' if callable(what) else getattr(what, 'pattern', what)!r} did not come; the screen ends with: {last}"
                )
            time.sleep(0.05)
        return text

    def place(self, words: str) -> tuple[int, int]:
        """(column, line) where they are on the screen, the last time."""
        self.see(words)
        return next(
            (x.index(words), n) for n, x in reversed([*enumerate(self.screen().splitlines())]) if words in x
        )

    def size(self) -> tuple[int, int]:
        """(columns, lines)"""
        w = json.loads(self.kitty("ls"))[0]["tabs"][0]["windows"][0]
        return w["columns"], w["lines"]

    def cell(self) -> tuple[int, ...]:
        """(width, height) of a letter in pixels."""
        return tuple(a // b for a, b in zip(self.outer.area()[2:], self.size(), strict=True))

    def in_clipboard(self, want: str, seconds: float = 4) -> None:
        """This text, or the name of the file in which lane has put it where the clipboard would not take it."""
        file = self.home / "project/.lane/copied.txt"
        self.wait(
            lambda: (
                file.read_text()
                if (got := self.outer.copied()).endswith("/.lane/copied.txt") and file.exists()
                else got
            ),
            want,
            seconds,
        )

    def heard(self, want: str, seconds: float = 8) -> None:
        """Wait until the last message that the model has got is this one."""
        self.wait(self.last, want, seconds)

    def last(self) -> str:
        rows = [
            json.loads(x)
            for f in sorted(
                (self.home / "project/.lane/s").glob("*/messages.jsonl"), key=lambda f: f.stat().st_mtime
            )
            for x in f.read_text().splitlines()
            if x.endswith("}")
        ]
        return next((r["content"] for r in reversed(rows) if r.get("said")), "")

    def wait(self, get: Callable[[], str], want: str, seconds: float) -> None:
        end = time.time() + seconds
        while (got := get()) != want:
            if time.time() > end:
                n = next(
                    (i for i, (a, b) in enumerate(zip(got, want, strict=False)) if a != b),
                    min(len(got), len(want)),
                )
                raise Wrong(
                    f"{len(got)} letters instead of {len(want)}; from letter {n} on {got[n : n + 40]!r} instead of {want[n : n + 40]!r}"
                )
            time.sleep(0.05)

    def run(self, script: str) -> str:
        """What a script prints on lane's computer, beside all of it."""
        return subprocess.run(
            [*self.inside, "bash", "-c", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            timeout=20,
        ).stdout


LANE = re.compile(r"○ \S+ idle|■ \S+ stopped")
HERDR = re.compile(r"^ ?spaces +│")


# -- the checks -------------------------------------------------------------------------------------------------------
def answers(w: Way) -> None:
    w.say("> print(6 * 7) ;; It is forty-two.")
    w.see("42 It is forty-two. 1 step")


def typing(w: Way) -> None:
    text = "".join(map(chr, range(33, 127))) + " äöüß é ñ → 日本 🎉 end"
    w.type("a" + text)
    w.key("enter")
    w.heard("a" + text)


def typing_ahead(w: Way) -> None:
    """What is typed before lane is there."""
    w.type("/quit\r")
    w.see(w.prompt)
    w.type("lane\r")
    time.sleep(0.8)  # until Python runs, Enter becomes a new line, as in every program
    w.type("typed ahead\r")
    w.heard("typed ahead", 15)


def pasting_lines(w: Way) -> None:
    text = "first line\n\n    indented äöü 🎉\n\ttab\nlast line"
    w.paste(text)
    w.see("last line")
    w.key("enter")
    w.heard(text)


def pasting_10000(w: Way) -> None:
    text = " ".join(f"word{n}" for n in range(1200))[:10_000]
    w.paste(text)
    w.see(text[-8:])
    w.key("enter")
    w.heard(text)
    w.see("esc stops")  # it says all of it again
    w.key("escape")


def lane_keys() -> list[str]:
    """All keys that are named in the code of lane's interface, or that a text field of Textual has; cmd is for the terminal."""
    from textual.keys import Keys
    from textual.widgets import Input, TextArea

    words = {
        n.value
        for f in (ROOT / "src/lane/ui").glob("*.py")
        for n in ast.walk(ast.parse(f.read_text()))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    names = {k.value for k in Keys if len(k.value) > 1} - {"return"}
    found = {x for x in words if x in names or re.fullmatch(r"((ctrl|alt|shift)\+)+\w+", x)} | {
        k for c in (TextArea, Input) for b in c.BINDINGS for k in b.key.split(",")
    }
    return sorted(k for k in found if not k.startswith("super"))


SAME = {
    "alt+b": "ctrl+left",
    "alt+f": "ctrl+right",
    "alt+backspace": "ctrl+w",
}  # what Textual calls them in a terminal without kitty's protocol; they do the same


def keys(w: Way) -> dict[str, str | None]:
    """Each key alone: what lane has understood. Returns {key: what is wrong or None}."""
    note = w.home / "keys"
    out: dict[str, str | None] = {}
    note.write_text("")
    for k in lane_keys():
        n = len(note.read_text())
        w.key(k)
        end = time.time() + 0.6
        while not (got := note.read_text()[n:].split()) and time.time() < end:
            time.sleep(0.01)
        out[k] = None if got in ([k], [SAME.get(k)]) else f"lane gets {' '.join(got) or 'nothing'}"
        if not got:  # something on the way waits for the next key now
            w.key("escape")
            time.sleep(0.2)
    note.unlink()
    return out


def click(w: Way) -> None:
    w.mouse()
    w.type("abcdef")
    x, y = w.place("abcdef")
    w.mouse(("to", x + 2, y), ("down", 1), ("up", 1))
    time.sleep(0.2)
    w.say("X")
    w.heard("abXcdef")


def wheel(w: Way) -> None:
    w.mouse()
    w.says("\n\n".join(f"row {n}" for n in range(1, 60)) + "\n\nThat was all.")
    x, y = w.place("That was all.")
    w.mouse(("to", x, y - 3), *[("down", 4), ("up", 4)] * 8)
    w.see(lambda t: "That was all." not in t)
    w.mouse(*[("down", 5), ("up", 5)] * 12)
    w.see("That was all.")


def selecting(w: Way) -> None:
    w.mouse()
    w.says("Take the Zitronenfalter here.")
    x, y = w.place("Zitronenfalter")
    w.mouse(("to", x, y), ("down", 1), ("to", x + 5, y), ("to", x + 13, y), ("up", 1))
    w.in_clipboard("Zitronenfalter")


def copy(w: Way, text: str) -> None:
    """The agent says it, and you copy that with tab and y."""
    w.outer.copy("before")
    w.says(text)
    w.key("tab"), w.type("y")
    w.in_clipboard(text)
    w.key("escape")


def copying(w: Way) -> None:
    copy(w, "These words go into the clipboard.")


def copying_non_ascii(w: Way) -> None:
    copy(w, "Grüße aus Köln → 日本語 🎉 e\u0301 ñ")


def copying_long(w: Way) -> None:
    """150 kB, such as the output of a test run."""
    copy(w, " ".join(f"word{n}" for n in range(17_000))[:150_000])


def copying_very_long(w: Way) -> None:
    """As much as lane shows of one text is 200,000 letters."""
    copy(w, " ".join(f"word{n}" for n in range(32_000))[:199_000])


def copying_and_pasting(w: Way) -> None:
    """Out of lane, and into its message box with the key of the terminal and with ctrl+v."""
    copy(w, "Grüße 🎉 there and back")
    w.paste()
    w.see(re.compile("^.{0,40}Grüße 🎉 there and back *$", re.M))
    w.key("ctrl+v", "enter")
    w.heard("Grüße 🎉 there and back" * 2)


def pink(outer: Linux | Mac, wide: int) -> int:
    """How many rows of so many pixels are pink on the screen; about, as a Mac fits colours to its display."""
    return (
        outer.pixels()[1]
        .translate(bytes(0 if x < 90 else 255 if x > 200 else 128 for x in range(256)))
        .count(b"\xff\0\xff" * wide)
    )


def picture(w: Way) -> None:
    """All pixels of it are in a colour that nothing else has."""
    (w.home / "project/dot.svg").touch()
    w.say(
        "> import struct, zlib; row = b'\\0' + bytes([255, 0, 255]) * 200; part = lambda k, d: struct.pack('>I', len(d)) + k + d + struct.pack('>I', zlib.crc32(k + d)); "
        "open('dot.png', 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + part(b'IHDR', struct.pack('>IIBBBBB', 200, 100, 8, 2, 0, 0, 0)) + part(b'IDAT', zlib.compress(row * 100)) + part(b'IEND', b'')); show('dot.png') ;; There it is."
    )
    w.see("There it is. 1 step")
    end = time.time() + 3
    while (n := pink(w.outer, 150)) < 80:
        if time.time() > end:
            raise Wrong(
                f"of 100 rows of the picture {n} are on the screen, which ends with: {w.text().strip()[-160:]!r}"
            )
        time.sleep(0.2)


def colours(w: Way, light: bool) -> None:
    """(text, background) as they are on the screen."""
    from textual.color import Color

    from lane.ui.ground import contrast

    w.outer.area()
    w.say("My message. ;; ! true ;; My answer.")
    w.see("My answer. 1 step")
    (left, top, *_), (wide, high), (across, screen) = w.outer.area(), w.cell(), w.outer.pixels()
    for words in ("My message.", "My answer.", "1 step", "medium"):
        x, y = w.place(words)
        x, y = left + x * wide, top + y * high
        rows = [
            screen[3 * (across * n + x) : 3 * (across * n + x + wide * len(words))]
            for n in range(y, y + high)
        ]
        found = [row[i : i + 3] for row in rows for i in range(0, len(row), 3)]
        back = Color(*max(set(found), key=found.count))
        most = max(contrast(Color(*c), back) for c in set(found))
        if (contrast(back, Color(0, 0, 0)) > contrast(back, Color(255, 255, 255))) != light:
            raise Wrong(f"{words!r} stands on {back.hex}")
        if most < 4:
            raise Wrong(f"{words!r} has a contrast of only {most:.1f} on {back.hex}")


def dark(w: Way) -> None:
    colours(w, False)


def light(w: Way) -> None:
    w.outer.area()
    w.begin(light=True)
    colours(w, True)


def resizing(w: Way) -> None:
    """While the agent writes. Then nothing is left over from before: all is as after another change of the size."""

    def size(columns: int, lines: int) -> None:
        w.kitty("resize-os-window", action="resize", unit="cells", width=columns, height=lines)
        w.wait(lambda: str(w.size()), str((columns, lines)), 3)
        time.sleep(0.2)

    def seen() -> list[str]:  # when it no longer changes
        now, before = w.text(), None
        while now != before:
            time.sleep(0.5)
            now, before = w.text(), now
        return [re.sub(r"\d+s|\$[\d.]+|\d\d:\d\d", "", x).rstrip() for x in now.splitlines()]

    text = " ".join(f"word{n}" for n in range(1, 120)) + " end."
    w.says(text, pace=500)
    for columns, lines in ((90, 30), (140, 40), (100, 25), (120, 34)):
        size(columns, lines)
    w.see("word119 end."), w.see(LANE)
    first = seen()
    size(110, 30), size(120, 34)
    if (now := seen()) != first:
        size(130, 36)
        a, b = next((a, b) for a, b in zip([*first, ""], [*now, ""], strict=False) if a != b)
        n = max(0, len(os.path.commonprefix([a, b])) - 20)
        raise Wrong(f"left over: {a[n:]!r}, where after another change of the size {b[n:]!r} stands")
    w.see("word1 word2 word3"), w.see("word118 word119 end.")
    size(130, 36)


def notification(w: Way) -> None:
    """While you look at another window."""
    w.outer.notes()
    w.says(words := f"Done at {time.time()}", after=1)
    w.outer.look_away()
    try:
        end = time.time() + 4
        while words not in w.outer.notes():
            if time.time() > end:
                raise Wrong("no notification came")
            time.sleep(0.2)
    finally:
        w.outer.look_away(False)


def suspending(w: Way) -> None:
    w.type("half a ")
    w.see("half a")
    w.key("ctrl+z")
    w.see(w.prompt)
    w.say("fg")
    w.see(LANE)
    w.say("sentence")
    w.heard("half a sentence")


def editor(w: Way) -> None:
    """ctrl+g into Neovim and back."""
    w.type("first line")
    w.key("ctrl+g")
    w.see("~")
    w.type("A and more")
    w.key("escape")
    w.say(":wq")
    w.see(LANE)
    w.key("enter")
    w.heard("first line and more")


def into_neovim(w: Way) -> None:
    """It asks the terminal whether that has a clipboard, and who uses it before the answer is told for good that there is none. In tmux it asks tmux."""
    w.key("ctrl+g")
    w.see("~")
    w.say(":lua vim.wait(3000, function() return vim.env.TMUX or (vim.g.termfeatures or {}).osc52 end)")


def copying_in_the_editor(w: Way) -> None:
    """With "+yy in Neovim, as it is without settings."""
    w.outer.copy("before")
    w.type("Grüße aus Neovim")
    into_neovim(w)
    w.type('"+yy')
    w.in_clipboard("Grüße aus Neovim\n")
    w.say(":q!")
    w.see(LANE)
    w.key("ctrl+c")


def pasting_in_the_editor(w: Way) -> None:
    """With "+p in Neovim, which has to ask the terminal for the clipboard."""
    w.outer.copy("from outside")
    w.type("here: ")
    into_neovim(w)
    w.type('"+p')
    w.see("from outside", 3)
    w.say(":q!")
    w.see(LANE)
    w.key("ctrl+c")


SUPERVISOR = "pgrep -f 'lane.cli _serve'"


def coming_back(w: Way, leave: Callable[[], object], back: Callable[[], object]) -> None:
    """The agent works on while you are away, and it is the same lane."""
    was = w.run(SUPERVISOR)
    w.lane()  # what it did before is over, so "working" below is about this
    w.says(words := f"I went on without you, {time.time()}.", after=2)
    w.see("working")
    leave(), back()
    w.lane()
    w.see(words)
    if not was or w.run(SUPERVISOR) != was:
        raise Wrong("another lane runs now")
    w.say(words := f"Still there? {time.time()}")
    w.heard(words)
    w.see(LANE)


def closed_terminal(w: Way) -> None:
    coming_back(w, w.close, w.open)


def broken_ssh(w: Way) -> None:
    if "ssh" not in w.layers:
        raise Skip("no ssh here")

    def back() -> None:
        w.see("Killed")
        w.say("reset")  # as after every program that could not tidy up
        w.see("here$")
        for x in w.layers:
            w.go(x)

    coming_back(w, lambda: w.run("pkill -9 -f '^ssh -tt'"), back)


def detaching(w: Way) -> None:
    """/detach, and in tmux and herdr also with their own keys."""
    coming_back(w, lambda: w.say("/detach"), lambda: w.see(w.prompt))
    for x in w.layers:
        if keys := LAYERS[x][1]:
            coming_back(w, lambda: (w.key(*keys), w.see(w.prompt)), lambda: w.go(x))


def from_the_list(w: Way) -> None:
    """`lanes`: into lane and back again, which hands the terminal over each time, and the lane goes on when the list is closed."""
    w.lane()
    was = w.run(SUPERVISOR)
    w.say("/detach")
    w.see(w.prompt)
    w.say("clear; lanes")
    listed = lambda t: "search lanes and folders" in t
    w.see(listed)
    for _ in range(2):
        w.key("enter")
        w.see(lambda t: LANE.search(t) and not listed(t))
        w.say(words := f"From the list, {time.time()}")
        w.heard(words)
        w.see(lambda t: LANE.search(t) and not listed(t))
        w.key("left")
        w.see(listed)
    w.key("ctrl+c")
    w.see(w.prompt)
    if w.run(SUPERVISOR) != was:
        raise Wrong("the lane did not go on")
    w.lane()


def quitting(w: Way) -> None:
    """The shell has its terminal back as it was, and nothing of lane runs any more."""
    w.say("/quit")
    w.see(w.prompt)
    w.say("cat -v")
    w.see("cat -v")
    w.key("escape", "ctrl+a", "shift+tab", "alt+x")
    x, y = w.place("cat -v")
    with contextlib.suppress(Skip):
        w.mouse(("to", x, y), ("down", 1), ("up", 1))
    w.type("end\r")
    w.see("^[^A^[[Z^[xend")
    w.key("ctrl+d")
    left = lambda: w.run("ps axww -o args= | grep 'lane[.][a-z]' | grep -v grep").strip()
    end = time.time() + 5
    while found := left():
        if time.time() > end:
            raise Wrong(f"still running: {found[:200]}")
        time.sleep(0.2)


CHECKS = {
    "it starts and answers": answers,
    "typing": typing,
    "typing before it is there": typing_ahead,
    "pasting several lines": pasting_lines,
    "pasting 10,000 letters": pasting_10000,
    "key": keys,
    "mouse: click": click,
    "mouse: wheel": wheel,
    "mouse: select and copy": selecting,
    "copy": copying,
    "copy ä → 日本 🎉": copying_non_ascii,
    "copy 150 kB": copying_long,
    "copy 199 kB": copying_very_long,
    "copy and paste back": copying_and_pasting,
    "copy in Neovim": copying_in_the_editor,
    "paste in Neovim": pasting_in_the_editor,
    "a picture": picture,
    "colours, dark": dark,
    "resize while it writes": resizing,
    "notification": notification,
    "ctrl+z and fg": suspending,
    "ctrl+g into Neovim": editor,
    "close the terminal": closed_terminal,
    "lose ssh": broken_ssh,
    "detach and come back": detaching,
    "from lanes and back": from_the_list,
    "quit": quitting,
    "colours, light": light,
}
HERDR_ISSUES = f"{GITHUB}/herdrdev/herdr/issues"
KNOWN = [  # (the layers with which it is so, check, whose fault it is and where that is written)
    ("tmux", "key ctrl+b", "tmux takes it for itself; twice sends it to lane"),
    ("herdr", "key ctrl+b", "herdr takes it for itself; twice sends it to lane"),
    *[
        (
            "tmux",
            f"key {k}",
            "kitty and tmux have no common code for it: tmux asks for modifyOtherKeys, which kitty does not know; `map shift+enter send_text all \\x1b[13;2u` in kitty.conf helps",
        )
        for k in ("shift+enter", "ctrl+backspace", "ctrl+minus", "ctrl+shift+a", "ctrl+shift+k")
    ],
    (
        "ssh herdr",
        "paste in Neovim",
        f"herdr does not answer programs that ask for the clipboard: {HERDR_ISSUES}/3136",
    ),
    ("tmux", "a picture", "lane only names the file there; inside of \\ePtmux; it would come through"),
]


# -- running them -----------------------------------------------------------------------------------------------------
def inside() -> None:
    """In the home folder of lane's computer: the made-up model, until all of it ends."""
    from lane.core import config
    from lane.fake import Fake

    Fake(scenes=[Path.home() / "scenes"]).home(
        Path.home() / ".config/lane", settings={"python": [sys.executable]}
    )
    config.trust(Path.home() / "project")
    print("ready", flush=True)
    sys.stdin.read()


# into the wall of a process, as nsenter does: PID FOLDER COMMAND … bwrap makes two user namespaces, one in the other, which not every nsenter knows
ENTER = """import contextlib, fcntl, os, sys
pid, folder, *cmd = sys.argv[1:]
ns = {x: os.open(f"/proc/{pid}/ns/{x}", os.O_RDONLY) for x in ("user", "mnt", "pid", "net", "ipc", "uts")}
with contextlib.suppress(OSError):  # there may be only one
    os.setns(fcntl.ioctl(ns["user"], 0xB702))  # NS_GET_PARENT
user = ns.pop("user")
for f in ns.values():
    os.setns(f)
with contextlib.suppress(OSError):  # that is where we are if there is only one
    os.setns(user)
if child := os.fork():
    sys.exit(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) % 256)
os.chdir(folder)
os.execv(cmd[0], cmd)
"""


@contextlib.contextmanager
def computer(folder: Path) -> Iterator[tuple[list[str], Path]]:
    """A computer with lane, that goes on when the terminal is gone: behind the wall of lane bench, on a Mac only with a home of its own.
    Gives the command that runs others in it, and its home folder."""
    from lane.bench.wall import wall

    shutil.rmtree(folder, ignore_errors=True)
    home = folder / "home"
    (home / "project").mkdir(parents=True), (home / "bin").mkdir()
    for name, text in FILES.items():
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(text)
    if terminfo := next(
        BIN.rglob("terminfo/x/xterm-kitty"), None
    ):  # with a kitty of our own nobody else has it; `kitten ssh` brings it along, too
        shutil.copytree(terminfo.parents[1], home / ".terminfo")
    at, tools, code, bin = (
        (home, ROOT / "tools", ROOT / "src", BIN)
        if MAC
        else (Path("/home/dev"), "/opt/tools", "/opt/lane", "/opt/bin")
    )
    for name, module in ("lane", "lane.cli"), ("lanes", "lane.lanes"):
        (home / "bin" / name).write_text(
            f'#!/bin/sh\nPYTHONPATH={code} exec {sys.executable} -P -m {module} "$@"\n'
        )
        (home / "bin" / name).chmod(0o755)
    env = {
        "HOME": at,
        "PATH": f"{at}/bin:{bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "SHELL": "/bin/bash",
        "USER": os.environ.get("USER", "me"),
        "EDITOR": "nvim",
        "TOOLS": tools,
        "XDG_RUNTIME_DIR": desk.RUN if MAC else "/run",
        "BASH_SILENCE_DEPRECATION_WARNING": "1",
    }
    set_ = ["env", *(f"{k}={v}" for k, v in env.items())]
    model = [sys.executable, "-P", f"{tools}/ways.py", "inside"]
    if MAC:
        p = subprocess.Popen(
            [*set_, f"PYTHONPATH={code}", *model],
            cwd=home / "project",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        cmd = [*set_, "sh", "-c", f'cd {home}/project; exec "$@"', "sh"]
    else:
        r, w = os.pipe()
        cmd = wall(
            model,
            home / "project",
            f"{at}/project",
            home,
            {ROOT / "src": code, ROOT / "tools": tools, BIN: bin},
            PYTHONPATH=code,
        )
        cmd[1:1] = ["--info-fd", str(w)]
        n = cmd.index("--chdir")
        cmd[n:n] = [
            x
            for f in (f"/tmp/.X11-unix/X{desk.DISPLAY[1:]}", str(desk.RUN / "bus"))
            for x in ("--ro-bind-try", f, f)
        ]  # the desktop, as programs find it by $DISPLAY
        p = subprocess.Popen(
            cmd, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=[w], text=True
        )
        os.close(w)
        with os.fdopen(r) as f:
            pid = json.load(f)["child-pid"]
        cmd = [sys.executable, "-IS", "-c", ENTER, str(pid), f"{at}/project", "/usr/bin/env", *set_[1:]]
    try:
        if p.stdout.readline() != "ready\n":
            raise SystemExit("the computer with lane did not start")
        yield cmd, home
    finally:
        if MAC:
            subprocess.run(
                [
                    *cmd,
                    "sh",
                    "-c",
                    "lane stop; tmux kill-server; herdr server stop; pkill -f 'sshd.* -p 2222'",
                ],
                capture_output=True,
                timeout=30,
            )
        p.kill(), p.wait()


def one(name: str, word: str, stay: str | None = None) -> None:
    """The checks on one way; each result is a line of JSON. stay: none of them, only set it up and wait."""
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: sys.exit(1))
    outer = (Mac if MAC else Linux)()
    desk.ENV.update(PATH=f"{BIN}:{desk.ENV['PATH']}", KITTY_CONFIG_DIRECTORY=str(desk.RUN / "kitty"))
    say = lambda check, state, why="", began=0: print(
        json.dumps([check, state, why, round(time.time() - began, 1)]), flush=True
    )
    try:
        with outer.display():
            w = Way(name, outer)
            try:
                while stay:
                    stay == "stay" and w.begin()
                    stay = "still"
                    time.sleep(1)
                good = begun = False
                for check, do in CHECKS.items():
                    if word not in check and not (check == "key" and word.startswith("key ")):
                        continue
                    for again in (False, True):
                        began = time.time()
                        try:
                            if not good:
                                w.begin()
                                begun = True
                            w.lane()
                            good = False
                            rows = do(w)
                            good = True
                        except Skip as e:
                            say(check, "-", str(e), began)
                            good = True
                        except (Exception, SystemExit) as e:
                            seen = SEEN / f"{name}, {check.replace('/', ' ')}{' again' * again}"
                            with contextlib.suppress(Exception, SystemExit):
                                SEEN.mkdir(parents=True, exist_ok=True)
                                (
                                    Path(f"{seen}.txt").write_text(f"{e}\n\n{w.screen()}"),
                                    MAC or desk.call("import", "-window", "root", f"{seen}.png"),
                                )
                            if not again and not known(name, check):
                                print(
                                    f"{name}: {check}, the first time: {type(e).__name__}: {e}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                continue
                            say(
                                check,
                                "FAILS",
                                str(e) if isinstance(e, Wrong) else f"{type(e).__name__}: {e}",
                                began,
                            )
                            if not begun:  # nothing works here
                                return
                        else:
                            for k, why in (rows or {}).items():
                                say(f"{check} {k}", "FAILS" if why else "ok", why or "", time.time())
                            rows or say(check, "ok", "only the second time" * again, began)
                        break
            finally:
                w.end()
    finally:
        shutil.rmtree(desk.RUN, ignore_errors=True)


def known(name: str, check: str) -> str | None:
    """Why this is no surprise, or None."""
    return next(
        (
            why
            for layers, what, why in KNOWN
            if {*layers.split()} <= {*name.split("-"), sys.platform} and what == check
        ),
        None,
    )


def missing() -> list[str]:
    """The programs of PINS that are neither in BIN nor, in that version, on this computer."""

    def here(name: str, version: str) -> bool | str | None:
        there = shutil.which(name, path=desk.ENV["PATH"])
        return (
            (BIN / f"{name}-{version}").is_dir()
            or there
            and version
            in subprocess.run(
                [there, "-V" if name == "tmux" else "--version"], stdout=subprocess.PIPE, text=True
            ).stdout
        )

    return [name for name, (version, _) in PINS.items() if not here(name, version)]


def get() -> None:
    """Fetch what is missing."""
    BIN.mkdir(parents=True, exist_ok=True)
    for name in missing():
        version, files = PINS[name]
        url, sha = files[platform.system()]
        print(f"{name} {version}: {url}", flush=True)
        with urllib.request.urlopen(url) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != sha:
            raise SystemExit(f"{url} has another checksum than PINS says")
        folder, new = BIN / f"{name}-{version}", BIN / "new"
        for old in (new, *BIN.glob(f"{name}-*")):
            shutil.rmtree(old, ignore_errors=True)
        new.mkdir()
        file = new / ("archive" if url.endswith(("z", ".dmg")) else name)
        file.write_bytes(data), file.chmod(0o755)
        if url.endswith(".dmg"):
            subprocess.run(
                ["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", new / "disk", file], check=True
            )
            subprocess.run(["cp", "-R", new / "disk/kitty.app", new], check=True)
            subprocess.run(["hdiutil", "detach", "-quiet", new / "disk"], check=True)
        elif file.name == "archive":
            with tarfile.open(file) as t:
                t.extractall(new, filter="tar")
        (new / "archive").unlink(missing_ok=True)
        program = next(
            p for p in sorted(new.rglob(name)) if p.is_file() and os.access(p, os.X_OK)
        ).relative_to(new)
        new.rename(folder)
        (
            (BIN / name).write_text(f'#!/bin/sh\nexec "$(dirname "$0")/{folder.name}/{program}" "$@"\n'),
            (BIN / name).chmod(0o755),
        )


def probe() -> int:
    """Does this computer give kitty a window, and can it be looked at? For a new one, such as a Mac of GitHub."""
    outer = (Mac if MAC else Linux)()
    w, good = Way("plain", outer), True
    desk.ENV.update(PATH=f"{BIN}:{desk.ENV['PATH']}", KITTY_CONFIG_DIRECTORY=str(desk.RUN))
    with outer.display():
        p = outer.window("sh", "-c", "printf '\\033[48;2;255;0;255m%1500shello'; exec sleep 60")
        try:
            time.sleep(1)
            for what, do in {
                "kitty has a window, columns and lines": w.size,
                "its text": lambda: w.text().strip(),
                "pink rows in a picture of the screen": lambda: pink(outer, 300),
                "the clipboard": lambda: (outer.copy("äöü 🎉"), outer.copied())[1],
            }.items():
                try:
                    said = do()
                except (Exception, SystemExit) as e:
                    said = f"{type(e).__name__}: {e}"
                    good = False
                good = good and bool(said)
                print(f"{what}: {said}", flush=True)
        finally:
            p.kill(), p.wait()
    shutil.rmtree(desk.RUN, ignore_errors=True)
    return int(not good)


def room() -> int:
    """So many ways fit beside each other; one takes about MEMORY."""
    if MAC:
        return 1
    from lane.bench.wall import free

    return max(1, min(3, int(free() / MEMORY)))


MEMORY = 550  # MiB, measured: 410 to 480


def main() -> int | None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    (
        p.add_argument("ways", nargs="*"),
        p.add_argument("-k", default=""),
        p.add_argument("-n", type=int, help="so many at once"),
        p.add_argument("--stay", action="store_true"),
    )
    a = p.parse_args()
    if a.ways in (["get"], ["probe"]):
        return globals()[a.ways[0]]()
    if wrong := {*a.ways} - {*WAYS}:
        p.error(f"no such way: {', '.join(wrong)}")
    if names := missing():
        p.error(f"not here in the version of PINS: {', '.join(names)}; `ways.py get` fetches them")
    ways = a.ways or WAYS
    desks = (
        n
        for n in itertools.count(int(os.environ.get("DESK", 720)))
        if not any(map(os.path.exists, (f"/tmp/lane-desk-{os.getuid()}-{n}", f"/tmp/.X11-unix/X{79 + n}")))
    )
    desks = [next(desks) for _ in ways]  # each way has one of its own, and none that somebody works on

    def begin(n: int) -> dict[str, list[Any]]:
        env = os.environ | {"DESK": str(desks[n])}
        some: dict[str, list[Any]] = {}
        with subprocess.Popen(
            [sys.executable, __file__, "one", ways[n], a.k, *["stay"] * a.stay],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        ) as p:
            running.append(p)
            for check, *rest in map(json.loads, p.stdout):
                some[check] = rest
                if not check.startswith("key ") or rest[1]:
                    print(
                        f"{ways[n]:10} {rest[2]:5} s  {check}: {rest[0]} {rest[1]}",
                        file=sys.stderr,
                        flush=True,
                    )
        return some

    began = time.time()
    running: list[subprocess.Popen[str]] = []
    signal.signal(signal.SIGTERM, lambda *_: [p.terminate() for p in running] and sys.exit(1))
    with concurrent.futures.ThreadPoolExecutor(a.n or room()) as pool:
        found = [*pool.map(begin, range(len(ways)))]
    return report(ways, found, time.time() - began)


def report(ways: Sequence[str], found: Sequence[dict[str, list[Any]]], seconds: float) -> int:
    """The table, below it what was seen, and the exit code."""
    rows, wide, usual = list(dict.fromkeys(c for some in found for c in some)), 26, 0
    notes: dict[tuple[str, str], list[tuple[str, str]]] = {}
    print(" " * wide, *(f"{w:9}" for w in ways))
    for c in rows:
        cells: list[str] = []
        for way, some in zip(ways, found, strict=True):
            state, seen, _ = some.get(c, ("missing", "it did not come to that", 0))
            why = known(way, c)
            word, about = {
                ("FAILS", True): ("known", why),
                ("ok", True): ("fixed", f"take it out of KNOWN, where it says: {why}"),
            }.get((state, bool(why)), (state, seen))
            cells.append(word)
            if about:
                notes.setdefault((word, about), []).append((c, way))
        if c.startswith("key ") and {*cells} == {"ok"}:
            usual += 1
        else:
            print(f"{c}{' ' * (wide - cell_len(c))}", *(f"{x:9}" for x in cells))
    if usual:
        print(f"{f'{usual} other keys':{wide}}", *["ok       "] * len(ways))
    for word, about in sorted(
        notes, key=lambda n: ["FAILS", "missing", "fixed", "ok", "known", "-"].index(n[0])
    ):
        where = notes[word, about]
        print(
            f"\n{word}: {', '.join(dict.fromkeys(c for c, _ in where))} ({', '.join(dict.fromkeys(w for _, w in where))})\n    {about}"
        )
    print(f"\n{seconds:.0f} s")
    return int(not all(found) or any(word in ("FAILS", "missing") for word, _ in notes))


if __name__ == "__main__":
    if sys.argv[1:] == ["inside"]:
        inside()
    elif sys.argv[1:2] == ["one"]:
        one(*sys.argv[2:])
    else:
        with contextlib.suppress(KeyboardInterrupt):
            sys.exit(main())
        sys.exit(130)
