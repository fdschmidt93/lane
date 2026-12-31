"""The `lanes` command: one window for all projects. It lists the lanes that run and the folders where one could, and starts `lane` in this terminal
for the one you choose, as a job of its own, as a shell does. It is a client like any other: without it each lane goes on, and with it none does anything else."""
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
from pathlib import Path

from rich.cells import cell_len
from rich.text import Text
from textual.app import App
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Input, Static

from lane import cli
from lane.client import Client, run_dir, running
from lane.core import config, desktop, procs
from lane.ui import ground
from lane.ui.choices import HOME, Choices, cut, safe, short
from lane.ui.dialogs import Search
from lane.ui.find import MOST, Names, marks

HELP = """lanes    all lanes on this computer, and your folders, in one window

Type to search the lanes and all folders by parts of the path, such as `do pap` for ~/docs/papers, the name of the folder last; enter opens `lane` there. ! is your shell, in which `lane` does the same. ← in the empty message box of a conversation of yours comes back here,
and it goes on. delete stops a lane, as `lane stop` does. ctrl+c closes the list, and all lanes go on."""
AGAIN = 3  # seconds in which a second press counts, as in lane
HELD = 0.1  # a key that is held down comes sooner than that, and is one press
SLOW = 5  # seconds that a lane has for an answer
LONG = 20  # seconds to look for folders, the near ones first; what lies deeper in a very large home is found by its path
KEPT = 6  # messages of a conversation that the preview has
HOLD, SHOW = "\x1b[?2026h", "\x1b[?2026l"  # the terminal draws nothing between them, so that you do not see the shell behind when one screen follows the other
WORKS = ("working", "starting", "frozen")


# -- the terminal ----------------------------------------------------------------------------------------------
def front(group):
    """Give the terminal to this process group. Who asks for that and does not have it himself is stopped, unless he holds the signal back."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        os.tcsetpgrp(0, group)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


class Visit:
    """A `lane` that was started here. It stops when you go back to the list, and goes on when you come again."""

    bye = signal.SIGTERM

    def __init__(self, root, at=None, words=()):
        self.root, self.socket = root, None
        self.start(at or root, sys.executable, "-P", "-m", "lane.cli", "--lanes", *words)

    def start(self, root, *command):
        self.process = subprocess.Popen(command, cwd=root, process_group=0)
        self.pid = self.process.pid

    def show(self, *signals):
        """Until it stops or ends: then the code with which it did, else None. What `signals` do to it happens before it goes on."""
        was = termios.tcgetattr(0)
        front(self.pid)
        for sig in (*signals, signal.SIGCONT):
            os.killpg(self.pid, sig)
        code = self.ended(0)
        front(os.getpgrp())
        termios.tcsetattr(0, termios.TCSANOW, was)
        return code

    def ended(self, how=os.WNOHANG):
        if self.process.returncode is not None:
            return self.process.returncode
        pid, status = os.waitpid(self.pid, how | os.WUNTRACED)
        if pid and not os.WIFSTOPPED(status):
            self.process.returncode = os.waitstatus_to_exitcode(status)
        return self.process.returncode


class Shell(Visit):
    """Your shell. A `lane` that you type there stops it and leaves a note, see in_lanes() in cli.py: we open that lane instead."""

    root, bye = None, signal.SIGHUP  # as if its terminal had been closed

    def __init__(self):
        run_dir().mkdir(mode=0o700, exist_ok=True)
        self.note = tempfile.NamedTemporaryFile("r", prefix="lanes-", dir=run_dir())
        try:
            here = os.getcwd()
        except FileNotFoundError:
            here = HOME
        self.start(here, "/bin/sh", "-c", 'LANES="$$ $0" exec "$1"', self.note.name, shutil.which(os.environ.get("SHELL", "")) or "/bin/sh")

    def wants(self):
        """[project, folder, what stood behind `lane`], if you have typed it."""
        text = Path(self.note.name).read_text()
        os.truncate(self.note.name, 0)
        return json.loads(text) if text else None


# -- the lanes that run ----------------------------------------------------------------------------------------
class Lane:
    """What a lane does, from its own messages."""

    def __init__(self, root, socket, ring=lambda *_: None):
        self.root, self.socket, self.since, self.ring = root, socket, time.time(), ring
        self.sessions, self.asks, self.said, self.last = None, {}, {}, None

    async def follow(self, changed):
        with contextlib.suppress(Exception):  # it has gone, or is another version of lane: look() tries again, and the others stay
            c = await Client.open(self.socket, "lanes")
            try:
                async for m in c:
                    self.take(m)
                    changed()
                    if m["op"] == "gone" and not self.sessions:  # its last window has gone, and only we keep it
                        c.send("leave")
            finally:
                await c.close()

    def take(self, m):
        op = m["op"]
        if op == "state":
            self.sessions, self.asks, self.last = {s["name"]: s for s in m["sessions"]}, {a["id"]: a for a in m["asks"]}, None
            for name, blocks in m["blocks"].items():
                for b in blocks:
                    self.hear(name, b)
            self.last = m.get("last") or self.last
        elif op == "session":
            old, self.sessions[s["name"]] = self.sessions.get((s := m["session"])["name"], {}), s
            if told := desktop.news(old, s, lambda: next((x for mine, x in reversed(self.said.get(s["name"], {}).values()) if not mine), "")):
                self.ring(self, *told)
        elif op == "gone":
            self.sessions.pop(m["name"], None), self.said.pop(m["name"], None)
        elif op == "ask":
            m["id"] in self.asks or self.ring(self, f"{m['session'] or 'lane'} asks", m["question"])
            self.asks[m["id"]] = {**self.asks.get(m["id"], {}), **m}
        elif op == "asked":
            self.asks.pop(m["id"], None)
        elif op == "notify" and m["session"]:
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

    def hear(self, name, b):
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
    def yours(self):
        return [s for s in self.sessions.values() if not s.get("parent")]

    def state(self):
        """(sign, its colour, what it does)"""
        if self.sessions is None:
            return "·", "dim", "" if time.time() - self.since < 2 else "does not answer"
        for a in self.asks.values():
            return "?", "bold yellow", f"asks: {a['question']}"
        works = [s for s in self.sessions.values() if s["status"] in WORKS]
        jobs, timers = sum(len(s.get("jobs") or ()) for s in self.sessions.values()), sum(s.get("timers") or 0 for s in self.sessions.values())
        runs = " · ".join(f"{n} {x}{'s' * (n != 1)}" for x, n in (("agent", sum(bool(s.get("parent")) for s in works)), ("job", jobs), ("timer", timers)) if n)
        if works:
            return "●", "green", f"working {span(min(s.get('since') or time.time() for s in works))}" + f" · {runs}" * bool(runs)
        for s in self.yours:
            if s["status"] == "failed":
                return "✗", "red", f"failed: {s.get('error') or ''}"
        if any((s.get("done_at") or 0) > (s.get("seen") or 0) for s in self.yours):
            return "✓", "cyan", "has finished" + f" · {runs}" * bool(runs)
        return "○", "dim", runs or "idle"


def span(since):
    n = max(0, int(time.time() - since))
    return f"{n} s" if n < 60 else f"{n // 60} min" if n < 3600 else f"{n // 3600} h" if n < 86400 else f"{n // 86400} d"


# -- the folders -----------------------------------------------------------------------------------------------
def trusted():
    """The projects in which you have used lane and said that you trust them."""
    with contextlib.suppress(OSError, ValueError):  # what is wrong with the file, `lane` says
        return config.names(config.user_dir() / "trust.json", "projects")
    return []


def last_use(root):
    """When lane has last noted something there."""
    with contextlib.suppress(OSError):
        return os.stat(f"{root}/.lane/s/open.json").st_mtime
    return 0


def mounts():
    """Where other disks and networks are. A folder there is found by its path only: the first look into one that is away can take for ever."""
    with contextlib.suppress(OSError):
        r = subprocess.run(["mount"], capture_output=True, text=True, errors="replace", timeout=SLOW)
        return set(re.findall(r"(?m) on (/.*?)(?: type \S+)? \(", r.stdout))
    return set()


def walk(home):
    """(folder, whether it has .git, whether it has .lane) of all below home, the near ones first. Not what is in a project, as `lane` there means the project,
    nor hidden ones and what a package manager has filled."""
    away, level = mounts() - {home}, [home]
    while level:
        below = []
        for d in level:
            try:
                with os.scandir(d) as entries:
                    names = {e.name for e in entries if e.is_dir(follow_symlinks=False) or e.name == ".git"}  # in a worktree that is a file
            except OSError:
                continue
            git, lane = ".git" in names and d != home, ".lane" in names and d != home
            if d != home:
                yield d, git, lane
            if not (git or lane):
                below += [x for n in sorted(names) if n[0] != "." and n not in ("node_modules", "__pycache__") and (x := os.path.join(d, n)) not in away]
        level = below


async def aside(do, *args):
    """What do(*args) gives, from a thread that nobody waits for in the end: a disk that is away can hold it for ever."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def work():
        got = do(*args)
        with contextlib.suppress(RuntimeError):  # the window was closed meanwhile
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result(got))

    threading.Thread(target=work, daemon=True).start()
    return await done


def marked(text):
    """Markdown in a few lines of text: only what is bold, and code."""
    out = Text()
    for part in re.split(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)", text):
        out.append(part.strip("*"), "bold") if part[:2] == "**" else out.append(part.strip("`"), "cyan") if part[:1] == "`" else out.append(part)
    return out


class Group(Names):
    """Folders of one kind, to search in."""

    def __init__(self, folders):
        self.folders = list(folders)
        super().__init__(map(short, self.folders))

    def find(self, query):
        """Two lists: those that have all words, and those that have at least their letters."""
        if not query:
            return self.folders, []
        words, got = query.lower().replace("/", " ").split(), [self.folders[i] for i in self.best(query, MOST, 0.02)]
        fits = [all(w in short(x).lower() for w in words) for x in got]
        return [x for x, f in zip(got, fits, strict=True) if f], [x for x, f in zip(got, fits, strict=True) if not f]


# -- the window ------------------------------------------------------------------------------------------------
class Board(Search):
    DEFAULT_CSS = """
    Board { background: ansi_default; }
    Board Input, Board Input:focus { height: 2; border: none; border-bottom: solid $surface-lighten-2; padding: 0 1; background: ansi_default; }
    Board #found { height: 1fr; }
    Board #rows { width: 11fr; height: 100%; }
    Board #preview { width: 9fr; height: 100%; border-left: solid $surface-lighten-2; padding: 0 1; scrollbar-size-vertical: 1; }
    Board #said, Board #keys { height: auto; }
    Board #keys { padding: 0 1; border-top: solid $surface-lighten-2; }
    Board.narrow #preview { display: none; }
    """
    AUTO_FOCUS = "Input"
    BINDINGS = Search.keys_for({"up": "move(-1)", "down": "move(1)", "pageup": "move(-10)", "pagedown": "move(10)", "enter": "enter", "escape": "clear", "delete": "end_lane", "ctrl+c": "quit", "ctrl+d": "quit", "ctrl+z": "stop"})

    def __init__(self):
        super().__init__()
        self.words, self.list, self.asked = "", Choices(self.line, id="rows"), (None, 0)
        self.lanes, self.visits = {}, {}  # {root: Lane}, {root: Visit}
        self.drawn = None  # what look() saw when it last drew the list
        self.known, self.git, self.other = {}, Group(()), Group(())  # {root: when you used lane there}
        self.shown = self.finding = self.shell = None  # the visit in this terminal; the search for folders; your shell
        self.coming = self.ending = False  # whether find() comes soon, and whether this window ends
        self.chosen = None  # it stays the chosen one also when others come

    def compose(self):
        yield Input(placeholder="search lanes and folders by parts of the path: do pap finds ~/docs/papers", id="words", select_on_focus=False)
        with Horizontal(id="found"):
            yield self.list
            with VerticalScroll(id="preview", can_focus=False):
                yield Static(id="said", markup=False)
        yield Static(Text.assemble(("enter", "bold"), (" open   ", "dim"), ("!", "bold"), (" shell   ", "dim"), ("delete", "bold"), (" stop   ", "dim"), ("←", "bold"), (" in lane: back   ", "dim"), ("ctrl+c", "bold"), (" close, all go on", "dim")), id="keys")

    async def on_mount(self):
        self.loop = asyncio.get_running_loop()
        self.look_for_folders()
        await self.look()
        self.set_interval(1, self.look)
        self.loop.add_signal_handler(signal.SIGTERM, self.over)

    # -- what there is
    async def look(self):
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
        for root, v in [*self.visits.items()]:
            if v.ended() is not None:  # somebody has ended it while it slept
                del self.visits[root]
        if self.drawn != (new := ([(x, lane.state()) for x, lane in self.lanes.items()], time.time() // 60)):  # with the times that it shows
            self.drawn = new
            self.find()

    async def follow(self, lane):
        await lane.follow(self.find_soon)
        if self.lanes.get(lane.root) is lane:  # look() comes again if it is only the connection that ended
            del self.lanes[lane.root]
        self.find_soon()

    def ring(self, lane, title, text, urgent=False):
        """Something for you from a lane that you do not see. If a window shows it, that one tells you itself."""
        if (self.shown or not self.app.app_focus) and not any(s.get("screens") for s in lane.sessions.values()):
            desktop.send(f"{title} · {os.path.basename(lane.root)}", text, urgent, lambda codes: os.write(1, codes.encode("utf-8", "replace")))

    def find_soon(self):
        """After all that comes at once."""
        if not (self.coming or self.shown):
            self.coming = True
            self.set_timer(0.05, self.find)

    def look_for_folders(self):
        """On a thread that nobody waits for, as a disk may be slow or away."""
        if not (self.finding and self.finding.is_alive()):
            self.finding = threading.Thread(target=self.folders, daemon=True)
            self.finding.start()

    def folders(self):
        known, git, other = {d: self.known.get(d, 0) for d in trusted()}, [], []
        tell = lambda: self.loop.call_soon_threadsafe(self.have, dict(known), Group(git), Group(other))
        with contextlib.suppress(RuntimeError):  # the window was closed meanwhile
            if not self.known:
                tell()
            began, wait = time.monotonic(), 1
            for d, is_git, is_lane in walk(HOME):
                if d not in known:
                    known.update({d: self.known.get(d, 0)}) if is_lane else (git if is_git else other).append(d)
                if (took := time.monotonic() - began) > wait:  # a large home: what there is so far
                    tell()
                    wait *= 2
                if took > LONG:
                    break
            if not self.known:
                tell()
            known = {d: last_use(d) for d in known if os.path.isdir(d)}  # last, as one of them may be on a disk that is away
            known = dict(sorted(known.items(), key=lambda x: -x[1]))
            tell()

    def have(self, known, git, other):
        self.known, self.git, self.other = known, git, other
        self.find()

    # -- choosing
    def find(self):
        """The list for what is in the field by now."""
        self.coming = False
        lanes = sorted(self.lanes, key=lambda x: (os.path.basename(x).lower(), x))
        groups = Group(lanes), *((Group(x for x in self.known if x not in self.lanes), self.git, self.other) if self.words.strip() else ())
        exact, near = zip(*(g.find(self.words.strip()) for g in groups), strict=True)
        self.show([*dict.fromkeys(x for some in (*exact, *near) for x in some)])
        if self.words.strip() and (self.git.more or self.other.more):  # there was no time for all
            self.find_soon()

    def show(self, rows):
        """The chosen one stays chosen; if it has gone, the one that takes its place."""
        there = self.chosen in rows
        self.list.show(rows, rows.index(self.chosen) if there else self.list.at if self.chosen else 0, keep=there)
        if self.chosen or not self.words:
            self.chosen = self.list.row
        self.draw()

    def typed(self, words):
        self.words, self.chosen = words, None
        if words == "!":
            return self.run_worker(self.to_shell(), exclusive=True, group="shell")
        self.find()

    def action_move(self, n):
        self.list.move(n)
        self.chosen = self.list.row
        self.draw()

    def action_clear(self):
        self.query_one(Input).value = ""

    async def action_enter(self):
        if (said := self.words.strip()) in ("/quit", "/detach"):
            return await self.end()
        if self.list.row:
            return await self.enter(self.list.row)
        self.app.notify(f"there is no folder {said}" if said else "nothing to open yet", markup=False)

    def on_choices_chosen(self):
        self.action_then("open")  # after what you have typed

    async def action_open(self):
        await self.enter(self.list.row)

    # -- going there and back
    async def to_shell(self):
        with self.app.away():
            hint = ""
            if not self.shell or self.shell.ended() is not None:
                self.shell, hint = Shell(), "\x1b[2m`lane` opens one where you are, ctrl+d goes back to the list\x1b[m\r\n"
            self.shown = self.shell
            os.write(1, f"{SHOW}{hint}".encode())
            await asyncio.to_thread(self.shell.show)
            if wants := not self.ending and self.shell.wants():
                await self.go(*wants)
        await self.here()

    async def enter(self, root):
        try:
            root = await asyncio.wait_for(aside(project, asked := root, root in self.lanes), SLOW)
        except TimeoutError:
            return self.app.notify(f"{short(asked)} does not answer", severity="warning", markup=False)
        if not root:
            self.look_for_folders()
            return self.app.notify("this folder is gone", severity="warning")
        with self.app.away():
            await self.go(root)
        await self.here()

    async def go(self, root, at=None, words=()):
        there = {d["root"]: d["socket"] for d in await asyncio.to_thread(running)}
        v = self.visits.get(root)
        if not (v and v.socket == there.get(root)) or words:
            if v:  # its lane has ended meanwhile, or you want something else of it; what you had not sent there stays in the terminal
                await asyncio.to_thread(v.show, v.bye)
                v = None
            os.write(1, f"\x1b[?1049h\x1b[H\x1b[2Jlane in {safe(short(root))} …\r\n{SHOW}".encode("utf-8", "replace"))  # until it has drawn something
        v = self.shown = self.visits[root] = v or Visit(root, at, words)
        code = await asyncio.to_thread(v.show)
        if code is not None:
            del self.visits[root]
        if code:
            code != 130 and not self.ending and await asyncio.to_thread(pause)
            os.write(1, cli.RESET.encode())  # last, as it takes away what stands there
        self.chosen = root

    async def here(self):
        """The list again."""
        chosen, v, self.shown, self.app.app_focus = self.chosen, self.shown, None, True
        self.query_one(Input).value = self.words = ""
        self.chosen = chosen
        self.find()
        if self.ending:
            return await self.end()
        await self.look()
        v.socket = self.lanes[v.root].socket if v.root in self.lanes else None
        self.set_timer(1, self.look_for_folders)

    def action_stop(self):
        """ctrl+z: back to the shell, if there is one."""
        if os.getsid(0) == os.getpgrp():
            return self.app.notify("there is no shell behind this window", timeout=3)
        with self.app.suspend():
            os.killpg(0, signal.SIGSTOP)

    # -- the end
    async def action_end_lane(self):
        """A second press does what `lane stop` does there; the first says what runs. Within what is typed the key is for that."""
        field = self.query_one(Input)
        if field.cursor_position < len(field.value):
            return field.action_delete_right()
        lane = self.lanes.get(root := self.list.row)
        if not lane:
            return
        (asked, when), self.asked = self.asked, (root, time.monotonic())
        if asked != root or not HELD < self.asked[1] - when < AGAIN:
            return self.app.notify(f"delete again to stop {short(root)}: {lane.state()[2]}", timeout=AGAIN, markup=False)
        self.run_worker(self.stop(lane))

    async def stop(self, lane):
        try:
            await asyncio.wait_for(cli.tell(lane.socket, "quit"), 3 * SLOW)
        except TimeoutError:
            self.app.notify(f"{short(lane.root)} does not answer", severity="warning", markup=False)
        except OSError:  # it has ended already
            pass
        else:
            self.app.clear_notifications()  # that you can stop it
        await self.look()

    async def action_quit(self):
        """What is typed goes first, then the list. All lanes go on, but not what your shell has in the background."""
        if self.words:
            return self.action_clear()
        jobs = len([*filter(procs.born, procs.children(self.shell.pid))]) if self.shell and self.shell.ended() is None else 0
        (asked, when), self.asked = self.asked, ("quit", time.monotonic())
        if jobs and (asked != "quit" or not HELD < self.asked[1] - when < AGAIN):
            return self.app.notify(f"again to close, which ends {jobs} job{'s' * (jobs > 1)} of your shell (!); all lanes go on", timeout=AGAIN, markup=False)
        await self.end()

    async def end(self):
        """The lanes go on, as if the terminal had been closed. See also main()."""
        self.ending = True
        self.workers.cancel_all()  # we follow them no longer, so that a lane which nobody needs can end
        self.app.exit(([*self.visits.values()], sorted(self.lanes), self.shell))

    def over(self):
        """SIGTERM."""
        self.ending = True
        os.killpg(self.shown.pid, self.shown.bye) if self.shown else self.run_worker(self.end())

    # -- drawing
    def draw(self):
        if not self.query("#said"):
            return
        self.list.refresh()
        root, view = self.list.row, self.query_one("#preview")
        self.query_one("#said").update(self.about(root, max(10, view.size.width - 2), max(5, view.size.height)) if root else Text("Nothing found" if self.words.strip() else "No lane runs. Type to find a folder and start one there, or ! for your shell", "dim"))

    def line(self, root, chosen, width):
        lane, (above, name) = self.lanes.get(root), os.path.split(short(root))
        sign, colour, what = lane.state() if lane else (" ", "", f"used {span(when)} ago" if (when := self.known.get(root)) else "used" if root in self.known else "")
        out = Text(no_wrap=True, end="").append("▌" if chosen else " ", "bold cyan").append(f"{sign} ", colour)
        at = len(out)
        above, name = safe(f"{above}/" if above not in ("", "/") else above), safe(name)
        room = width - at - cell_len(name) - min(cell_len(what) + 2, 24) * bool(what)
        out.append(cut(above, max(2, room), end=True), "dim").append(name, "bold" if lane else "")
        for a, b in marks(out.plain[at:], [w for w in self.words.lower().replace("/", " ").split() if w != "~"]):
            out.stylize("yellow", at + a, at + b)
        if what:
            out.append("  ").append(cut(safe(" ".join(what.split())), max(1, width - out.cell_len)), "dim" if sign in " ○·" else colour)
        out.truncate(width, overflow="ellipsis")
        return out

    def about(self, root, width, height):
        """The preview: what a lane does, and the last lines of what was said there."""
        out, lane = Text(safe(short(root)) + "\n", "bold", end=""), self.lanes.get(root)
        if not lane:
            return out
        sign, colour, what = lane.state()
        out.append(f"{sign} {safe(what)}\n", colour)
        if not lane.sessions:
            return out
        for s in lane.yours if len(lane.yours) > 1 else ():
            out.append(f"  {safe(s['name'])} {s['status']}\n", "dim")
        lines = []
        for mine, text in (x for x in lane.said.get(lane.last, {}).values() if x[1].strip()):
            text = safe(text[-5000:]).strip()
            said = Text(f"› {text}", "bold") if mine else marked(text)
            lines += [Text(""), *said.wrap(self.app.console, width)]
        return Text("\n").join([out, *lines[-max(1, height - out.plain.count("\n") - 1):]])

    def on_resize(self):
        self.set_class(self.size.width < 90, "narrow")
        self.call_after_refresh(self.draw)


def project(root, runs):
    """The project that `lane` in this folder means, or None if it is gone. runs: it is that of a lane."""
    return (root if runs else str(cli.project_root(root))) if os.path.isdir(root) else None


def pause():
    """What a lane has said when it failed stays until you have read it."""
    was = termios.tcgetattr(0)
    os.write(1, b"\r\n(any key: back to the list)")
    try:
        tty.setraw(0)
        os.read(0, 99)
    finally:
        termios.tcsetattr(0, termios.TCSANOW, was)


class Lanes(App):
    CSS = """
    Screen { background: ansi_default; }
    Input > .input--cursor { color: ansi_default; background: ansi_default; text-style: reverse; }
    Screen, Screen * { scrollbar-color: ansi_bright_black; scrollbar-background: ansi_default; }
    """
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, terminal, typed):
        super().__init__(ansi_color=True, driver_class=type("Terminal", (ground.Terminal,), {"typed": typed}))
        self.register_theme(terminal.theme)
        self._filters += terminal.filters()
        self.theme = "terminal"

    def on_mount(self):
        self.app_resume_signal.subscribe(self, lambda _: self.refresh())
        self.push_screen(Board())

    @contextlib.contextmanager
    def away(self):
        """Another one has the terminal."""
        self._driver.write(HOLD)
        with self.suspend(), self.batch_update():
            yield
            os.write(1, HOLD.encode())

    def action_quit(self):
        """Textual's ctrl+q would leave without a word."""


def main():
    if sys.argv[1:]:
        print(HELP)
        return 0 if sys.argv[1] in ("-h", "--help") else 2
    if not (sys.stdin and sys.stdin.isatty()):
        cli.fail("`lanes` needs a terminal; `lane ls` lists the lanes that run", 2)
    for name in ("COLUMNS", "LINES"):  # see main() in ui/app.py
        os.environ.pop(name, None)
    signal.signal(signal.SIGINT, lambda *_: None)  # pressed while neither we nor a lane read the keys; a program that we start has its own again
    text, back, typed = ground.ask()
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
