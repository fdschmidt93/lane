"""`tg serve` (github.com/terminal-graphics/tgk) behind a wall: a browser that draws charts and pages as pictures. Nothing here knows of the interface.

All that lane expects of it is in this file, and tests/tg.py is a made-up one that takes nothing else:
- `tg --version` says VERSION, and `tg serve` reads and writes JSON lines. It takes the size of a character from its terminal, again with each `resize`.
- lane sends `frames` as png, `theme`, `open` with a spec that is one of chart (a script), url, html or svg, `resize`, `ack`, `pointer`, `wheel`, `key`, `update`, `reload`,
  `dialog`, `menu`, `close`. In the script of a chart `myChart` is that of ECharts, and `update` calls its setOption().
- it hears `frame`, `settled`, `error`, `console`, `page`, `hover`, `clipboard`, `dialog`, `menu`, and passes over all others."""

import asyncio
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import pty
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import termios
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from lane.core import box

Event = dict[str, Any]  # a JSON line from tg, or from a page that it draws
Show = Callable[[str, int, int, Callable[[], None]], object]  # gets a new picture: (png, cols, rows, ready)
VERSION = "0.2.0"  # the one that lane was tested with
SOURCE = "https://github.com/terminal-graphics/tgk/releases/download"
SUMS = {
    "linux-x86_64.tar.gz": "b2ec90f67a7fba18fb4f71813334d36d8ea070726868f2d1a15c0413aac9a02a",
    "macos-arm64.zip": "6f3d2fa253b29529174c060bc193767d280039ae42d11a9e31abdc7dedd35d44",
}


def program(user: str | Path | None) -> Path | None:
    """The tg that lane has downloaded, or one in PATH that is exactly the same version; None: there is none."""
    own = Path(user or "/nonexistent") / "tgk" / VERSION / "bin/tg"
    return (
        own  # ty: ignore[invalid-explicit-return]
        if own.is_file()
        else (tg := shutil.which("tg")) and version(tg, os.stat(tg).st_mtime) == VERSION and Path(tg) or None
    )


@lru_cache
def version(tg: str, changed: float) -> str | None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return (
            subprocess.run(
                [tg, "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL
            )
            .stdout.strip()
            .rpartition(" ")[2]
        )


def lacks(tg: str | Path) -> str | None:
    """Which libraries of the system its browser needs and does not find: itself it only says that it has ended."""
    host, out = Path(tg).resolve().parents[1] / "libexec/tgk/runtime/libexec/tgk-ladybird-host", ""
    if sys.platform == "linux" and host.is_file():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(["ldd", host], capture_output=True, text=True, timeout=5).stdout
    lost = sorted({*re.findall(r"(\S+) => not found", out)})
    return f"{', '.join(lost)} not installed" if lost else None


def offered() -> str | None:
    """The archive for this computer, None if there is none."""
    return next(
        (
            n
            for n in SUMS
            if n.startswith(
                {"linux": "linux", "darwin": "macos"}.get(sys.platform, "?")
                + "-"
                + {"aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
            )
        ),
        None,
    )


def fetch(user: str | Path, at: str = SOURCE) -> None:
    """Download the version that lane was tested with into the user's folder of lane: only if it is exactly that, and all of it or nothing."""
    name: str
    name, folder = offered(), Path(user) / "tgk"  # ty: ignore[invalid-assignment]
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        file, seen = Path(tmp) / name, hashlib.sha256()
        with (
            urllib.request.urlopen(f"{at}/v{VERSION}/tgk-{VERSION}-{name}", timeout=30) as r,
            open(file, "wb") as f,
        ):
            while part := r.read(1 << 20):
                seen.update(part), f.write(part)
        if seen.hexdigest() != SUMS[name]:
            raise ValueError(
                "what came is not the tgk that lane was tested with (another checksum); nothing was installed"
            )
        if name.endswith(".zip"):
            subprocess.run(
                ["/usr/bin/ditto", "-xk", str(file), tmp], check=True
            )  # keeps what macOS has to know of programs
        else:
            with tarfile.open(file) as t:
                t.extractall(tmp, filter="data")
        next(Path(tmp).glob("*/bin/tg")).parent.parent.rename(folder / VERSION)
    for old in there(user):
        if old != VERSION:
            shutil.rmtree(folder / old, ignore_errors=True)


def there(user: str | Path) -> list[str]:
    """The versions that lane has downloaded."""
    return [p.parent.parent.name for p in (Path(user) / "tgk").glob("*/bin/tg")]


def walled(program: str | Path, folder: str | Path | None = None, net: bool = False) -> list[str]:
    """The command for a program of lane's that may be taken over by what it shows. It sees the system, itself and, only to read, this folder: nothing
    of the user, no process, no terminal. What sees a folder has no network, and what has the network sees none."""
    if folder and net:
        raise ValueError("a folder or the network, not both")
    program = Path(program).resolve()
    home = program.parent.parent
    cmd = [
        shutil.which("bwrap") or "bwrap",
        "--unshare-all",
        *(["--share-net"] if net else []),
        "--die-with-parent",
        "--cap-drop",
        "ALL",
    ]
    for p in map(Path, box.SYSTEM):
        cmd += (
            ["--symlink", os.readlink(p), str(p)]
            if p.is_symlink()
            else ["--ro-bind", str(p), str(p)]
            if p.is_dir()
            else []
        )
    for n in (*box.ETC, "fonts", *(("resolv.conf", "hosts", "nsswitch.conf") if net else ())):
        cmd += ["--ro-bind-try", f"/etc/{n}", f"/etc/{n}"]
    cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run", "--dir", box.HOME]
    cmd += ["--ro-bind", str(folder), str(folder)] if folder else []
    cmd += [] if str(home).startswith("/usr") else ["--ro-bind", str(home), str(home)]
    cmd += [
        "--chdir",
        str(folder or box.HOME),
        "--clearenv",
        "--setenv",
        "HOME",
        box.HOME,
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--",
        str(program),
    ]
    keys = (
        [os.path.realpath(sys.executable), "-I", "-S", "-c", box.NO_KEYS, str(box.KEYCTL)]
        if box.KEYCTL
        else []
    )
    return [*keys, *cmd]


def blocked(command: Sequence[str]) -> str | None:
    """Why the wall of this command cannot be put up here, as in many containers. None: it can."""
    if not shutil.which("bwrap"):
        return "bwrap is not installed"
    try:
        r = subprocess.run(
            [*command[:-1], "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return ((r.stderr.strip().splitlines() or ["bwrap has failed"])[-1]) if r.returncode else None


def bare(program: str | Path, home: Path) -> list[str]:
    """The command without the wall: it gets no variables of the user, but can read what they can."""
    home.mkdir(parents=True, exist_ok=True)
    return ["/usr/bin/env", "-i", f"HOME={home}", "PATH=/usr/bin:/bin", "LANG=C.UTF-8", str(program)]


class Tg:
    """One `tg serve`, with what is drawn in it. wake(): called when somebody wants something and it does not run."""

    def __init__(
        self, command: Sequence[str], theme: Mapping[str, str], wake: Callable[[], None] = lambda: None
    ) -> None:
        self.command, self.theme, self.wake, self.touched = command, theme, wake, 0
        self.proc: asyncio.subprocess.Process | None = None
        self.killed = False  # it is on its way out
        self.hung = False  # as it answered no more: that says nothing about whether it runs here
        self.views: dict[str, View] = {}
        self.term: int | None = None

    @property
    def runs(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self.killed

    def send(self, op: str, **fields: Any) -> None:
        if self.runs:
            self.proc.stdin.write(json.dumps({"op": op, **fields}).encode() + b"\n")

    def dress(self, theme: Mapping[str, str]) -> None:
        """The terminal has other colours: what is asked for from now on has them."""
        if theme != self.theme:
            self.theme = theme
            for v in self.views.values():
                v.still()
            self.send("theme", motion=False, **theme)

    def next(self) -> None:
        """Give a browser to those that want one, a page after the other."""
        if not self.runs:
            return self.wake() if any(v.wants for v in self.views.values()) else None
        for v in [*self.views.values()]:
            if type(v) is not View:
                v.next()  # ty: ignore[missing-attribute]
        pages = [v for v in self.views.values() if type(v) is View]
        now, wants = next((v for v in pages if v.open), None), [v for v in pages if v.wants and v.cols]
        if wants and (now is None or now.drew):
            if now:
                now.still()
            max(wants, key=lambda v: v.used).begin()

    async def run(self, cell: tuple[float, float]) -> str | None:
        """From the first view until nothing has been touched or changed for a while; what comes goes to the views. Returns why it ended, None if all is well."""
        w, h = (
            cell if cell[1] >= 26 else (2 * cell[0], 2 * cell[1])
        )  # always as for a fine screen, so that a copied picture is sharp
        self.cell, self.touched, why, said = (int(w), int(h)), time.monotonic(), "it ended", False
        self.term, theirs = pty.openpty()  # a terminal of its own, which only says how large a character is
        fcntl.ioctl(
            self.term, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 100 * self.cell[0], 40 * self.cell[1])
        )

        def own() -> None:
            os.setsid()
            fcntl.ioctl(theirs, termios.TIOCSCTTY, 0)

        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.command,
                "serve",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                limit=2**26,
                preexec_fn=own,
            )
            self.killed = self.hung = False
            self.send("frames", **{"as": "png"}), self.send("theme", motion=False, **self.theme)
            self.next()
            while why:
                try:
                    line = await asyncio.wait_for(self.proc.stdout.readline(), 5)
                except TimeoutError:
                    if not self.views or time.monotonic() - self.touched > IDLE:
                        why = None
                    continue
                if not line:
                    break
                with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):  # nonsense
                    e = json.loads(line)
                    if v := self.views.get(e.get("view")):
                        said = True
                        v.heard(e)
        except ValueError:  # a line without an end
            why = "it sent nonsense"
        finally:
            os.close(theirs), self.end()
            for v in [*self.views.values()]:
                v.gone(why and not said and not self.hung)
        return why

    def end(self) -> None:
        if self.runs:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
            self.killed = True
        if self.term is not None:
            os.close(self.term)
            self.term = None


IDLE = 300  # seconds without a touch or a change after which it ends: the pictures stay, and it is there again with the next touch
PNG = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class Picture:
    """What is shown of something, always complete: until the next picture is, the old one stands. show(png, cols, rows, ready) is not called with the same again;
    ready() says that the next one may come."""

    def __init__(self, name: str, show: Show | None) -> None:
        self.name, self.show = name, show
        # used: when you did something with it; came: when its last picture did
        self.cols = self.rows = self.used = self.came = 0
        self.png: str | None = None
        self.size: tuple[int, int] | None = None

    def take(self, e: Event, ready: Callable[[], None] = lambda: None) -> None:
        if not PNG.fullmatch(e["png"]):
            return ready()
        # tgk #3: the same comes again 3 seconds after each change of size
        same, self.png, self.size, self.came = (
            (e["png"], (e["cols"], e["rows"])) == (self.png, self.size),
            e["png"],
            (int(e["cols"]), int(e["rows"])),
            time.monotonic(),
        )
        ready() if same else self.show(self.png, *self.size, ready)  # ty: ignore[not-callable]

    def settled(self) -> bool:
        return True

    async def picture(self, seconds: float = 4) -> bytes | None:
        """What is on the screen of it, as the bytes of a PNG, once it no longer changes; None if there is none."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not (
            self.png and self.settled() and time.monotonic() - self.came > 0.3
        ):
            await asyncio.sleep(0.05)
        return base64.b64decode(self.png) if self.png else None


class View(Picture):
    """A page in a browser of its own. Of these one lives at a time; of the others the last picture stands. spec(): what it shows, asked for each time it begins;
    told(what): what it says of itself; failed(why)."""

    def __init__(
        self,
        tg: Tg,
        name: str,
        spec: Callable[[], Mapping[str, str]],
        show: Show | None = None,
        told: Callable[[Event], object] | None = None,
        failed: Callable[[str], object] | None = None,
    ) -> None:
        super().__init__(name, show)
        self.tg, self.spec, self.told, self.failed = tg, spec, told, failed
        self.open = self.wants = False
        self.drew = True  # it is complete, and each picture counts
        self.held: Event | None = None
        self.timer: asyncio.TimerHandle | None = None
        tg.views[name] = self

    def settled(self) -> bool:
        return self.drew and not self.wants

    def want(self) -> None:
        self.tg.touched = self.used = time.monotonic()
        if not self.open:
            self.wants = True
            self.tg.next()

    def begin(self) -> None:
        self.open, self.wants = True, False
        self.unfinished()
        self.tg.send(
            "open", view=self.name, spec=self.spec(), cols=self.cols, rows=self.rows, activity="focused"
        )

    def unfinished(self, still: float = 3, longest: float = 5) -> None:
        """What comes now is held until it says that it has settled, or no other picture has come for `still` seconds."""
        self.drew, self.held, self.quiet, self.until, self.resized = (
            False,
            None,
            still,
            time.monotonic() + longest,
            still < 1,
        )
        self.hold()

    def hold(self) -> None:
        if self.timer:
            self.timer.cancel()
        wait = max(0, min(self.quiet, self.until - time.monotonic()))
        self.timer = asyncio.get_running_loop().call_later(wait, self.rests, time.monotonic() + wait)

    def rests(self, due: float) -> None:
        """If the interface itself was busy, the next picture may be there and not read yet."""
        self.hold() if time.monotonic() - due > 0.1 and due < self.until else self.finished()

    def finished(self) -> None:
        if not self.drew:
            self.drew = True
            if self.held:
                self.take(self.held)
            self.tg.next()

    def still(self) -> None:
        """Its browser ends, the picture stays."""
        if self.open:
            self.open = False
            self.tg.send("close", view=self.name)

    def gone(self, mute: bool | None) -> None:
        """tg has ended; mute: without a word, so what is still wanted fails as well, or it would be started again and again."""
        lost = self.open and not self.png or mute and self.wants
        self.open, self.drew, self.wants = False, True, self.wants and not mute
        if lost:
            self.failed("tg ended while it drew this")  # ty: ignore[not-callable]

    def close(self) -> None:
        self.still()
        self.tg.views.pop(self.name, None)

    def fit(self, cols: int, rows: int) -> None:
        if (cols, rows) != (self.cols, self.rows):
            self.cols, self.rows = cols, rows
            if self.open:
                if self.drew or self.quiet < 1:
                    self.unfinished(0.5)  # tgk #3: it does not say when it has settled after this
                self.resized = True
                self.tg.send("resize", view=self.name, cols=cols, rows=rows)
            self.want()

    def reload(self) -> None:
        self.want()
        if self.open and self.drew:
            self.unfinished()
            self.tg.send("reload", view=self.name)

    def changed(self) -> None:
        """What spec() says is another now."""
        self.still()
        self.want()

    def do(self, op: str, **fields: Any) -> None:
        """Hand on what the user does with it."""
        self.want()
        if self.open:
            self.tg.send(op, view=self.name, **fields)

    def next_after(self, e: Event) -> Callable[[], None]:
        """Calling this lets tg send what it has by then. What it drew in between is left out, so a slow line is never behind."""
        return lambda: self.tg.send("ack", view=self.name, frame=e["frame"], shown=True, credit=True)

    def heard(self, e: Event) -> None:
        kind = e["event"]
        if kind == "frame":
            if self.open and self.drew:
                return self.take(e, self.next_after(e))
            self.next_after(e)()
            if self.open:
                self.held = e
                self.hold()
        elif kind == "settled" and not self.resized:
            self.finished()
        elif kind == "settled" and self.quiet > 1:  # that may be of the size before
            self.unfinished(0.5)
        elif kind == "error" and e.get("fatal"):
            self.still()
            self.failed(str(e.get("message")))  # ty: ignore[not-callable]
            self.finished()
        else:
            self.told(e)  # ty: ignore[not-callable]
