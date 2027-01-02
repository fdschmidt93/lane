"""The `lanes` command: one window for all projects. It lists the lanes that run and the folders where one could, and starts `lane` in this terminal
for the one you choose, as a job of its own, as a shell does. It is a client like any other: without it each lane goes on, and with it none does anything else."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len
from rich.text import Text
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Input, Static

from lane import cli
from lane.client import STANDS, Client, asleep, fresh, origin, run_dir, running
from lane.core import config, desktop, procs
from lane.core.conversations import Conversation, Conversations, NewerError
from lane.core.wire import BlockInfo, Request, SessionInfo
from lane.ui import ground
from lane.ui.choices import HOME, Again, Choices, cut, keys_line, safe, short, span
from lane.ui.dialogs import Search
from lane.ui.find import MOST, Names, marks

if TYPE_CHECKING:
    from typing import ClassVar

    from textual.app import ComposeResult
    from textual.binding import BindingType
    from textual.worker import Worker

    from lane.ui.ground import Ground

HELP = """lanes    all lanes on this computer, and your folders, in one window

Type to search the lanes and all folders by parts of the path, such as `do pap` for ~/docs/papers, the name of the folder last; enter opens `lane` there. ! is your shell, in which `lane` does the same. ← in the empty message box of a conversation of yours comes back here,
and it goes on. delete stops a lane, as `lane stop` does. ctrl+c closes the list, and all lanes go on."""
SLOW = 5  # seconds that a lane has for an answer
LONG = 20  # seconds to look for folders, the near ones first; what lies deeper in a very large home is found by its path
KEPT = 6  # messages of a conversation that the preview has
HOLD, SHOW = (
    "\x1b[?2026h",
    "\x1b[?2026l",
)  # the terminal draws nothing between them, so that you do not see the shell behind when one screen follows the other


# -- the terminal ----------------------------------------------------------------------------------------------
def front(group: int) -> None:
    """Give the terminal to this process group. A process that asks for that and does not have it is stopped, unless it holds the signal back."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        os.tcsetpgrp(0, group)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


class Visit:
    """A `lane` that was started here. It stops when you go back to the list, and goes on when you come again."""

    bye = signal.SIGTERM
    socket: str | None

    def __init__(self, root: str, at: str | None = None, words: Sequence[str] = ()) -> None:
        self.root, self.socket = root, None
        self.start(at or root, sys.executable, "-P", "-m", "lane.cli", "--lanes", *words)

    def start(self, root: str, *command: str) -> None:
        self.process = subprocess.Popen(command, cwd=root, process_group=0)
        self.pid = self.process.pid

    def show(self, *signals: int) -> int | None:
        """Until it stops or ends: then the code with which it did, else None. What `signals` do to it happens before it goes on."""
        was = termios.tcgetattr(0)
        front(self.pid)
        for sig in (*signals, signal.SIGCONT):
            os.killpg(self.pid, sig)
        code = self.ended(0)
        front(os.getpgrp())
        termios.tcsetattr(0, termios.TCSANOW, was)
        return code

    def ended(self, how: int = os.WNOHANG) -> int | None:
        if self.process.returncode is not None:
            return self.process.returncode
        pid, status = os.waitpid(self.pid, how | os.WUNTRACED)
        if pid and not os.WIFSTOPPED(status):
            self.process.returncode = os.waitstatus_to_exitcode(status)
        return self.process.returncode


class Shell(Visit):
    """Your shell. A `lane` that you type there stops it and leaves a note, see in_lanes() in cli.py: we open that lane instead."""

    root, bye = None, signal.SIGHUP  # as if its terminal had been closed

    def __init__(self) -> None:
        run_dir().mkdir(mode=0o700, exist_ok=True)
        self.note = tempfile.NamedTemporaryFile("r", prefix="lanes-", dir=run_dir())
        try:
            here = os.getcwd()
        except FileNotFoundError:
            here = HOME
        self.start(
            here,
            "/bin/sh",
            "-c",
            'LANES="$$ $0" exec "$1"',
            self.note.name,
            shutil.which(os.environ.get("SHELL", "")) or "/bin/sh",
        )

    def wants(self) -> list[Any] | None:
        """[project, folder, what stood behind `lane`], if you have typed it."""
        text = Path(self.note.name).read_text()
        os.truncate(self.note.name, 0)
        return json.loads(text) if text else None


# -- the lanes that run ----------------------------------------------------------------------------------------
class Lane:
    """What a lane does, from its own messages."""

    def __init__(self, root: str, socket: str, ring: Callable[..., object] = lambda *_: None) -> None:
        self.root, self.socket, self.since, self.ring = root, socket, time.time(), ring
        self.sessions: dict[str, SessionInfo] | None = None
        self.asks: dict[str, Request] = {}
        # {session: {block: (whether you said it, the text)}}
        self.said: dict[str, dict[str, tuple[bool, str]]] = {}
        self.last: str | None = None
        self.gone = False  # its folder was removed or moved, so nobody can open it

    async def follow(self, changed: Callable[[], object]) -> None:
        with contextlib.suppress(
            Exception
        ):  # it has gone, or is another version of lane: look() tries again, and the others stay
            c = await Client.open(self.socket, "lanes")
            try:
                async for m in c:
                    self.take(m)
                    changed()
            finally:
                await c.close()

    def take(self, m: Request) -> None:
        op = m["op"]
        if op == "state":
            self.sessions, self.asks, self.last = (
                {s["name"]: s for s in m["sessions"]},
                {a["id"]: a for a in m["asks"]},
                None,
            )
            for name, blocks in m["blocks"].items():
                for b in blocks:
                    self.hear(name, b)
            self.last = m.get("last") or self.last
        elif op == "session":
            its, s = self.sessions or {}, m["session"]
            for was in {*s.get("was", ())} & {*its}:  # the name it had
                self.said[s["name"]] = self.said.pop(was, {})
                del its[was]
                self.last = s["name"] if self.last == was else self.last
            self.sessions[s["name"]] = s  # ty: ignore[invalid-assignment]
        elif op == "gone":
            self.sessions.pop(m["name"], None), self.said.pop(m["name"], None)
        elif op == "ask":
            self.asks[m["id"]] = {**self.asks.get(m["id"], {}), **m}
        elif op == "asked":
            self.asks.pop(m["id"], None)
        elif op == "ring":
            self.ring(self, m["title"], m["text"], m["urgent"])
        elif op == "block":
            self.hear(m["session"], m["block"])
        elif op == "blocks":
            self.said.pop(m["session"], None)
            for b in m["blocks"]:
                self.hear(m["session"], b)
        elif op == "delta" and ("text" in m or m.get("reset")):
            old = "" if m.get("reset") else self.said.get(m["session"], {}).get(m["block"], (False, ""))[1]
            self.hear(m["session"], {"id": m["block"], "kind": "text", "md": old + (m.get("text") or "")})

    def hear(self, name: str, b: BlockInfo) -> None:
        """Keep what was said last."""
        text = b.get("text") if b.get("kind") == "user" else b.get("md")
        if b.get("kind") in ("user", "text") and isinstance(text, str) and "pane" not in b:
            said = self.said.setdefault(name, {})
            said[b["id"]] = b["kind"] == "user", text
            for id in [*said][:-KEPT]:
                del said[id]
            if not self.sessions.get(name, {}).get("parent"):
                self.last = name

    @property
    def yours(self) -> list[SessionInfo]:
        return [s for s in self.sessions.values() if not s.get("parent")]

    def state(self) -> tuple[str, str, str]:
        """(sign, its colour, what it does)"""
        if self.gone:
            return "✗", "red", "this folder is gone"
        if self.sessions is None:
            return "·", "dim", "" if time.time() - self.since < 2 else "does not answer"
        for a in self.asks.values():
            return "?", "bold yellow", f"asks: {a['question']}"
        works = [s for s in self.sessions.values() if s["status"] in ("working", "starting", "frozen")]
        jobs, timers = (
            sum(len(s.get("jobs") or ()) for s in self.sessions.values()),
            sum(s.get("timers") or 0 for s in self.sessions.values()),
        )
        runs = " · ".join(
            f"{n} {x}{'s' * (n != 1)}"
            for x, n in (
                ("agent", sum(bool(s.get("parent")) for s in works)),
                ("job", jobs),
                ("timer", timers),
            )
            if n
        )
        also = f" · {runs}" * bool(runs)
        if works:
            since = min(s.get("since") or time.time() for s in works)
            return *STANDS["working"], f"working {span(time.time() - since)}{also}"
        # as in lane itself: it stands so until it goes on, whether you have seen it or not
        now = {"failed" if "error" in s else s["status"]: s for s in self.yours}
        for k in ("failed", "paused", "stopped"):
            if k in now:
                return *STANDS[k], f"failed: {now[k]['error']}" if k == "failed" else k + also
        if any(map(fresh, self.yours)):
            return "✓", "cyan", "has finished" + also
        return "○", "dim", runs or "idle"


# -- the folders -----------------------------------------------------------------------------------------------
def taken_out() -> dict[str, float]:
    """{folder: when the user closed it here}"""
    with contextlib.suppress(OSError, ValueError):
        return config.read_json(config.user_dir() / "lanes.json").get("out", {})
    return {}


def take_out(root: str) -> None:
    """Not list this folder until lane is used there again."""
    now = {d: when for d, when in taken_out().items() if os.path.isdir(d)} | {root: time.time()}
    config.rewrite(config.user_dir() / "lanes.json", lambda _: json.dumps({"out": now}, indent=2) + "\n")


def trusted() -> list[str]:
    """The projects in which you have used lane and said that you trust them."""
    with contextlib.suppress(OSError, ValueError):  # what is wrong with the file, `lane` says
        return config.names(config.user_dir() / "trust.json", "projects")
    return []


def last_use(root: str) -> float:
    """When lane has last noted something there."""
    with contextlib.suppress(OSError):
        return os.stat(f"{root}/.lane/s/conversations.json").st_mtime
    return 0


def chats(root: str) -> list[Conversation]:
    """The conversations that `lane` there would list, the one used last first."""
    try:
        its = Conversations(Path(root, ".lane/s")).all().values()
    except NewerError:  # `lane` there says so
        return []
    return sorted((c for c in its if c["listed"]), key=lambda c: -c["used"])


def mounts() -> set[str]:
    """Where other disks and networks are. A folder there is found by its path only: the first look into one that is away can take for ever."""
    with contextlib.suppress(OSError):
        r = subprocess.run(["mount"], capture_output=True, text=True, errors="replace", timeout=SLOW)
        return set(re.findall(r"(?m) on (/.*?)(?: type \S+)? \(", r.stdout))
    return set()


def walk(home: str) -> Iterator[tuple[str, bool, bool]]:
    """(folder, whether it has .git, whether it has .lane) of all below home, the near ones first. Not what is in a project, as `lane` there means the project,
    nor hidden ones and what a package manager has filled."""
    away, level = mounts() - {home}, [home]
    while level:
        below: list[str] = []
        for d in level:
            try:
                with os.scandir(d) as entries:
                    names = {
                        e.name for e in entries if e.is_dir(follow_symlinks=False) or e.name == ".git"
                    }  # in a worktree that is a file
            except OSError:
                continue
            git, lane = ".git" in names and d != home, ".lane" in names and d != home
            if d != home:
                yield d, git, lane
            if not (git or lane):
                below += [
                    x
                    for n in sorted(names)
                    if n[0] != "."
                    and n not in ("node_modules", "__pycache__")
                    and (x := os.path.join(d, n)) not in away
                ]
        level = below


async def aside[T](do: Callable[..., T], *args: object) -> T:
    """What do(*args) gives, from a thread that nobody waits for in the end: a disk that is away can hold it for ever."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def work() -> None:
        got = do(*args)
        with contextlib.suppress(RuntimeError):  # the window was closed meanwhile
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result(got))

    threading.Thread(target=work, daemon=True).start()
    return await done


def marked(text: str) -> Text:
    """Markdown in a few lines of text: only what is bold, and code."""
    out = Text()
    for part in re.split(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)", text):
        out.append(part.strip("*"), "bold") if part[:2] == "**" else out.append(
            part.strip("`"), "cyan"
        ) if part[:1] == "`" else out.append(part)
    return out


class Group(Names):
    """Folders of one kind, to search in."""

    def __init__(self, folders: Iterable[str]) -> None:
        self.folders: list[str] = list(folders)
        super().__init__(map(short, self.folders))

    def find(self, query: str) -> tuple[list[str], list[str]]:
        """Two lists: those that have all words, and those that have at least their letters."""
        if not query:
            return self.folders, []
        words, got = (
            query.lower().replace("/", " ").split(),
            [self.folders[i] for i in self.best(query, MOST, 0.02)],
        )
        fits = [all(w in short(x).lower() for w in words) for x in got]
        return [x for x, f in zip(got, fits, strict=True) if f], [
            x for x, f in zip(got, fits, strict=True) if not f
        ]


# -- the window ------------------------------------------------------------------------------------------------
class Board(Search):
    if TYPE_CHECKING:
        app: Lanes

    DEFAULT_CSS = """
    Board Input, Board Input:focus { height: 2; border: none; border-bottom: solid $surface-lighten-2; padding: 0 1; background: ansi_default; }
    Board #rows { width: 11fr; height: 100%; }
    Board #preview { width: 9fr; }
    Board.narrow #preview { display: none; }
    """
    BINDINGS: ClassVar[list[BindingType]] = Search.keys_for(
        {
            "enter": "enter",
            "escape": "clear",
            "delete": "end_lane",
            "ctrl+c": "quit",
            "ctrl+d": "quit",
            "ctrl+z": "stop",
        }
    )

    def __init__(self) -> None:
        super().__init__()
        self.list = Choices(self.line, id="rows")
        self.lanes: dict[str, Lane] = {}  # by root
        self.visits: dict[str, Visit] = {}  # by root
        # what look() saw when it last drew the list
        self.drawn: tuple[list[tuple[str, tuple[str, str, str]]], float] | None = None
        self.known: dict[str, float] = {}  # {root: when you used lane there}
        self.git, self.other = Group(()), Group(())
        self.chats: dict[str, list[Conversation]] = {}  # by root, of those in which no lane runs
        self.shown: Visit | None = None  # the visit in this terminal
        self.finding: threading.Thread | None = None  # the search for folders
        self.shell: Shell | None = None  # your shell
        self.coming = self.ending = False  # whether find() comes soon, and whether this window ends
        self.chosen: str | None = None  # it stays the chosen one also when others come

    def compose(self) -> ComposeResult:
        yield Input(
            placeholder="search lanes and folders by parts of the path: do pap finds ~/docs/papers",
            id="words",
            select_on_focus=False,
        )
        with Horizontal(id="found"):
            yield self.list
            with VerticalScroll(id="preview", can_focus=False):
                yield Static(id="said", markup=False)
        keys = {
            "enter": "open",
            "!": "shell",
            "delete": "stop, then close",
            "←": "in lane: back",
            "ctrl+c": "close, all go on",
        }
        yield Static(keys_line(keys.items()), id="keys")

    async def on_mount(self) -> None:
        self.loop = asyncio.get_running_loop()
        await self.look()
        self.look_for_folders()  # after the lanes, so that the first of these is the chosen one
        self.set_interval(1, self.look)
        self.loop.add_signal_handler(signal.SIGTERM, self.over)

    # -- what there is
    async def look(self) -> None:
        """Lanes come and go, wherever they are started."""
        there = {d["root"]: d["socket"] for d in await asyncio.to_thread(running)}
        if self.ending or self.shown:  # nobody sees the list
            return
        for root, lane in [*self.lanes.items()]:
            if there.get(root) != lane.socket:
                del self.lanes[root]
        for root in sorted({*there} - {*self.lanes}):
            self.lanes[root] = lane = Lane(root, there[root], self.ring)
            self.run_worker(self.follow(lane))
        with contextlib.suppress(TimeoutError):  # a disk that is away says nothing about its folders
            gone = await asyncio.wait_for(aside(lambda: {x for x in there if not os.path.isdir(x)}), SLOW)
            for root, lane in self.lanes.items():
                lane.gone = root in gone
        for root, v in [*self.visits.items()]:
            if v.ended() is not None:  # somebody has ended it while it slept
                del self.visits[root]
        if self.drawn != (
            new := ([(x, lane.state()) for x, lane in self.lanes.items()], time.time() // 60)
        ):  # with the times that it shows
            self.drawn = new
            self.find()

    async def follow(self, lane: Lane) -> None:
        await lane.follow(self.find_soon)
        if self.lanes.get(lane.root) is lane:  # look() comes again if it is only the connection that ended
            del self.lanes[lane.root]
        self.find_soon()

    def ring(self, lane: Lane, title: str, text: str, urgent: bool = False) -> None:
        """Something for you from a lane that you do not see. If a window shows it, that one tells you itself."""
        if (self.shown or not self.app.app_focus) and not any(
            s.get("screens") for s in lane.sessions.values()
        ):
            desktop.send(
                f"{title} · {os.path.basename(lane.root)}",
                text,
                urgent,
                lambda codes: os.write(1, codes.encode("utf-8", "replace")),
            )

    def find_soon(self) -> None:
        """After all that comes at once."""
        if not (self.coming or self.shown):
            self.coming = True
            self.set_timer(0.05, self.find)

    def look_for_folders(self) -> None:
        """On a thread that nobody waits for, as a disk may be slow or away."""
        if not (self.finding and self.finding.is_alive()):
            self.finding = threading.Thread(target=self.folders, daemon=True)
            self.finding.start()

    def folders(self) -> None:
        out = {d for d, when in taken_out().items() if last_use(d) <= when}
        known, git = {d: self.known.get(d, 0) for d in trusted() if d not in out}, []
        other = [d for d in out if os.path.isdir(d)]  # typing finds them
        tell = lambda: self.loop.call_soon_threadsafe(self.have, dict(known), Group(git), Group(other))
        with contextlib.suppress(RuntimeError):  # the window was closed meanwhile
            if not self.known:
                tell()
            began, wait = time.monotonic(), 1
            for d, is_git, is_lane in walk(HOME):
                if d not in known and d not in out:
                    if is_lane:
                        known[d] = self.known.get(d, 0)
                    else:
                        (git if is_git else other).append(d)
                if (took := time.monotonic() - began) > wait:  # a large home: what there is so far
                    tell()
                    wait *= 2
                if took > LONG:
                    break
            if not self.known:
                tell()
            known = {
                d: last_use(d) for d in known if os.path.isdir(d)
            }  # last, as one of them may be on a disk that is away
            known = dict(sorted(known.items(), key=lambda x: -x[1]))
            self.chats = {d: chats(d) for d in known}
            tell()

    def have(self, known: dict[str, float], git: Group, other: Group) -> None:
        self.known, self.git, self.other = known, git, other
        self.find()

    # -- choosing
    def find(self) -> None:
        """The list for what is in the field by now."""
        self.coming = False
        lanes = sorted(self.lanes, key=lambda x: (os.path.basename(x).lower(), x))
        groups = (
            Group(lanes),
            Group(x for x in self.known if x not in self.lanes),
            *((self.git, self.other) if self.words.strip() else ()),
        )
        exact, near = zip(*(g.find(self.words.strip()) for g in groups), strict=True)
        self.show([*dict.fromkeys(x for some in (*exact, *near) for x in some)])
        if self.words.strip() and (self.git.more or self.other.more):  # there was no time for all
            self.find_soon()

    def show(self, rows: list[str]) -> None:
        """The chosen one stays chosen; if it has gone, the one that takes its place."""
        there = self.chosen in rows
        self.list.show(
            rows, rows.index(self.chosen) if there else self.list.at if self.chosen else 0, keep=there
        )
        if self.chosen or not self.words:
            self.chosen = self.list.row
        self.draw()

    def typed(self, words: str) -> Worker[None] | None:
        self.words, self.chosen = words, None
        if words == "!":
            return self.run_worker(self.to_shell(), exclusive=True, group="shell")
        self.find()

    def action_step(self, n: int) -> None:
        super().action_step(n)
        self.chosen = self.list.row
        self.draw()

    def action_clear(self) -> None:
        self.query_one(Input).value = ""

    async def action_enter(self) -> None:
        if (said := self.words.strip()) in ("/quit", "/detach"):
            return await self.end()
        if self.list.row:
            return await self.enter(self.list.row)
        self.app.notify(f"there is no folder {said}" if said else "nothing to open yet", markup=False)

    def on_choices_chosen(self) -> None:
        self.action_then("open")  # after what you have typed

    async def action_open(self) -> None:
        await self.enter(self.list.row)

    # -- going there and back
    async def to_shell(self) -> None:
        with self.app.away():
            hint = ""
            if not self.shell or self.shell.ended() is not None:
                self.shell, hint = (
                    Shell(),
                    "\x1b[2m`lane` opens one where you are, ctrl+d goes back to the list\x1b[m\r\n",
                )
            self.shown = self.shell
            os.write(1, f"{SHOW}{hint}".encode())
            await asyncio.to_thread(self.shell.show)
            if wants := not self.ending and self.shell.wants():
                await self.go(*wants)
        await self.here()

    async def enter(self, root: str) -> None:
        try:
            root = await asyncio.wait_for(aside(project, asked := root, root in self.lanes), SLOW)  # ty: ignore[invalid-assignment]
        except TimeoutError:
            return self.app.notify(f"{short(asked)} does not answer", severity="warning", markup=False)
        if not root:
            self.look_for_folders()
            return self.app.notify("this folder is gone", severity="warning")
        with self.app.away():
            await self.go(root)
        await self.here()

    async def go(self, root: str, at: str | None = None, words: Sequence[str] = ()) -> None:
        there = {d["root"]: d["socket"] for d in await asyncio.to_thread(running)}
        v = self.visits.get(root)
        if not (v and v.socket == there.get(root)) or words:
            if v:  # its lane has ended meanwhile, or you want something else of it; what you had not sent there stays in the terminal
                await asyncio.to_thread(v.show, v.bye)
                v = None
            os.write(
                1,
                f"\x1b[?1049h\x1b[H\x1b[2Jlane in {safe(short(root))} …\r\n{SHOW}".encode("utf-8", "replace"),
            )  # until it has drawn something
        v = self.shown = self.visits[root] = v or Visit(root, at, words)
        code = await asyncio.to_thread(v.show)
        if code is not None:
            del self.visits[root]
        if code:
            code != 130 and not self.ending and await asyncio.to_thread(pause)
            os.write(1, cli.RESET.encode())  # last, as it takes away what stands there
        self.chosen = root

    async def here(self) -> None:
        """The list again."""
        chosen, v, self.shown, self.app.app_focus = self.chosen, self.shown, None, True
        self.query_one(Input).value = self.words = ""
        self.chosen = chosen
        self.find()
        if self.ending:
            return await self.end()
        await self.look()
        v.socket = self.lanes[v.root].socket if v.root in self.lanes else None  # ty: ignore[invalid-assignment]
        self.set_timer(1, self.look_for_folders)

    def action_stop(self) -> None:
        """ctrl+z: back to the shell, if there is one."""
        if os.getsid(0) == os.getpgrp():
            return self.app.notify("there is no shell behind this window", timeout=3)
        with self.app.suspend():
            os.killpg(0, signal.SIGSTOP)

    # -- the end
    async def action_end_lane(self) -> None:
        """A second press does what `lane stop` does there; the first says what runs. One of a folder in which none runs closes that folder.
        Within what is typed the key is for that."""
        field = self.query_one(Input)
        if field.cursor_position < len(field.value):
            return field.action_delete_right()
        lane = self.lanes.get(root := self.list.row)
        if not lane:
            if root in self.known:
                await asyncio.to_thread(take_out, root)
                del self.known[root]
                self.find()
                self.app.notify(
                    f"{short(root)} is closed until you use lane there again; typing its path finds it",
                    markup=False,
                )
            return
        if not await self.app.again.pressed(root):
            return self.app.notify(
                f"delete again to stop {short(root)}: {lane.state()[2]}", timeout=Again.SECONDS, markup=False
            )
        self.run_worker(self.stop(lane))

    async def stop(self, lane: Lane) -> None:
        try:
            await asyncio.wait_for(cli.tell(lane.socket, "quit"), 3 * SLOW)
        except TimeoutError:
            self.app.notify(f"{short(lane.root)} does not answer", severity="warning", markup=False)
        except OSError:  # it has ended already
            pass
        else:
            self.app.clear_notifications()  # that you can stop it
        await self.look()

    async def action_quit(self) -> None:
        """What is typed goes first, then the list. All lanes go on, but not what your shell has in the background."""
        if self.words:
            return self.action_clear()
        jobs = (
            len([*filter(procs.born, procs.children(self.shell.pid))])
            if self.shell and self.shell.ended() is None
            else 0
        )
        if not await self.app.again.pressed("quit") and jobs:
            return self.app.notify(
                f"again to close, which ends {jobs} job{'s' * (jobs > 1)} of your shell (!); all lanes go on",
                timeout=Again.SECONDS,
                markup=False,
            )
        await self.end()

    async def end(self) -> None:
        """The lanes go on, as if the terminal had been closed. See also main()."""
        self.ending = True
        self.workers.cancel_all()  # we follow them no longer, so that a lane which nobody needs can end
        self.app.exit(([*self.visits.values()], sorted(self.lanes), self.shell))

    def over(self) -> None:
        """SIGTERM."""
        self.ending = True
        os.killpg(self.shown.pid, self.shown.bye) if self.shown else self.run_worker(self.end())

    # -- drawing
    def draw(self) -> None:
        if not self.query("#said"):
            return
        self.list.refresh()
        root, view = self.list.row, self.query_one("#preview")
        self.query_one("#said", Static).update(
            self.about(root, max(10, view.size.width - 2), max(5, view.size.height))
            if root
            else Text(
                "Nothing found"
                if self.words.strip()
                else "No lane runs. Type to find a folder and start one there, or ! for your shell",
                "dim",
            )
        )

    def line(self, root: str, chosen: bool, width: int) -> Text:
        lane, (above, name) = self.lanes.get(root), os.path.split(short(root))
        sign, colour, what = (
            lane.state()
            if lane
            else (
                " ",
                "",
                f"used {span(time.time() - when)} ago"
                if (when := self.known.get(root))
                else "used"
                if root in self.known
                else "",
            )
        )
        out = (
            Text(no_wrap=True, end="").append("▌" if chosen else " ", "bold cyan").append(f"{sign} ", colour)
        )
        at = len(out)
        above = f"{above}/" if above not in ("", "/") else above
        # what it does matters more than a long name
        kept = min(cell_len(what) + 2, 24) * bool(what)
        name = cut(name, max(8, width - at - kept - 2)) if what else name
        room = width - at - cell_len(name) - kept
        out.append(cut(above, max(2, room), end=True), "dim").append(name, "bold" if lane else "")
        for a, b in marks(
            out.plain[at:], [w for w in self.words.lower().replace("/", " ").split() if w != "~"]
        ):
            out.stylize("yellow", at + a, at + b)
        if what:
            out.append("  ").append(
                cut(" ".join(what.split()), max(1, width - out.cell_len)),
                "dim" if sign in " ○·" else colour,
            )
        out.truncate(width, overflow="ellipsis")
        return out

    def about(self, root: str, width: int, height: int) -> Text:
        """The preview: what a lane does, and the last lines of what was said there."""
        out, lane = Text(short(root) + "\n", "bold", end=""), self.lanes.get(root)
        if not lane:
            for c in self.chats.get(root, ())[: max(1, height - 1)]:
                about = f"{c['name']}  {' '.join(c['first'].split())}"
                ago = f"  {span(time.time() - c['used'])}"
                out.append("  ○ ", "dim").append(cut(about, max(1, width - 4 - len(ago)))).append(
                    f"{ago}\n", "dim"
                )
            return out
        sign, colour, what = lane.state()
        who = next(iter(lane.asks.values()), {}).get("session") if sign == "?" else None
        out.append(f"{sign} {who + ' ' if who and len(lane.sessions or {}) > 1 else ''}{what}\n", colour)
        if not lane.sessions or lane.gone:
            return out
        asking = {origin(a.get("session") or "", lane.sessions) for a in lane.asks.values()}
        each = [
            (
                "asks"
                if s["name"] in asking
                else "failed"
                if "error" in s
                else "done"
                if fresh(s) and s["status"] == "idle"
                else s["status"],
                s["name"],
            )
            for s in (lane.yours if len(lane.yours) > 1 else ())
        ]
        room = max(3, height // 2)  # what was said is to be seen below them
        if len(each) > room:  # then those that matter most
            each.sort(key=lambda x: (x[0] == "idle", [*STANDS].index(x[0])))
        for how, name in each[:room]:
            sign, colour = STANDS[how]
            out.append(f"  {sign} ", colour).append(
                f"{name} {'has finished' if how == 'done' else 'asleep' if how == 'idle' and asleep(lane.sessions[name]) else how}\n",
                "dim",
            )
        if len(each) > room:
            out.append(f"  and {len(each) - room} more\n", "dim")
        lines = []
        for mine, text in (x for x in lane.said.get(lane.last, {}).values() if x[1].strip()):
            text = text[-5000:].strip()
            said = Text(f"› {text}", "bold") if mine else marked(text)
            lines += [Text(""), *said.wrap(self.app.console, width)]
        return Text("\n").join([out, *lines[-max(1, height - out.plain.count("\n") - 1) :]])

    def on_resize(self) -> None:
        self.set_class(self.size.width < 90, "narrow")
        self.call_after_refresh(self.draw)


def project(root: str, runs: bool) -> str | None:
    """The project that `lane` in this folder means, or None if it is gone. runs: it is that of a lane."""
    return (root if runs else str(cli.project_root(root))) if os.path.isdir(root) else None


def pause() -> None:
    """What a lane has said when it failed, or ended under you, stays until you have read it."""
    was = termios.tcgetattr(0)
    os.write(1, f"{SHOW}\r\n(any key: back to the list)".encode())
    try:
        tty.setraw(0)
        os.read(0, 99)
    finally:
        termios.tcsetattr(0, termios.TCSANOW, was)


class Lanes(ground.Grounded):
    CSS = """
    Screen { background: ansi_default; }
    Input > .input--cursor { color: ansi_default; background: ansi_default; text-style: reverse; }
    Screen, Screen * { scrollbar-color: ansi_bright_black; scrollbar-background: ansi_default; }
    """
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, terminal: Ground, typed: bytes) -> None:
        super().__init__(driver_class=type("Terminal", (ground.Terminal,), {"typed": typed}))
        self.stand_on(terminal)
        self.theme = "terminal"

    def on_mount(self) -> None:
        self.app_resume_signal.subscribe(self, lambda _: self.refresh())
        self.push_screen(Board())

    @contextlib.contextmanager
    def away(self) -> Generator[None]:
        """Another one has the terminal."""
        self._driver.write(HOLD)
        with self.suspend(), self.batch_update():
            yield
            os.write(1, HOLD.encode())

    def action_quit(self) -> None:  # ty: ignore[incompatible-method-override]
        """Textual's ctrl+q would leave without a word."""


def main() -> int:
    if sys.argv[1:]:
        print(HELP)
        return 0 if sys.argv[1] in ("-h", "--help") else 2
    if not (sys.stdin and sys.stdin.isatty()):
        cli.fail("`lanes` needs a terminal; `lane ls` lists the lanes that run", 2)
    for name in ("COLUMNS", "LINES"):  # see main() in ui/app.py
        os.environ.pop(name, None)
    signal.signal(
        signal.SIGINT, lambda *_: None
    )  # pressed while neither we nor a lane read the keys; a program that we start has its own again
    text, back, typed, _ = ground.ask()
    app = Lanes(ground.Ground(text, back), typed)
    visits, stays, shell = app.run() or ((), (), None)
    for v in visits:  # now, as each of them may still have something to say in the terminal
        v.show(v.bye)
    if shell and shell.ended() is None:
        for sig in (shell.bye, signal.SIGCONT):
            os.killpg(shell.pid, sig)
    if stays:
        print(f"lane goes on in {', '.join(safe(short(x)) for x in stays)}; `lanes` returns to it")
    return app.return_code or 0


if __name__ == "__main__":
    sys.exit(main())
