"""The `lane` command. One background process per project; interfaces attach to it and leave it as they like.
`lane run` and `lane serve` are embedded lanes instead (lane/embed.py), which end with their command."""
import argparse
import asyncio
import contextlib
import fcntl
import json
import math
import os
import re
import select
import shutil
import signal
import socket as sockets
import stat
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
from pathlib import Path

from lane.client import find, run_dir, running, source  # noqa: F401
from lane.core import box, config, procs
from lane.core.box import KINDS, open_own

RESET = "\x1b[?1049l\x1b[?7h\x1b[?25h\x1b[?1004l\x1b[?1015l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?2031l\x1b[<u\x1b[0m"
LARGEST = 2 * 10**6  # bytes of stdin that `lane run` takes
HUNG = 8  # seconds without a sign of life from the interface
BESIDE = 5  # seconds in which another lane that started here at the same moment has to listen
HELP = """lane [message]         work with an agent; a lane that runs here is joined
lane @name message     write to an agent that runs here; nothing opens
lane -c, lane -r       go on with what was open last, or choose from the history
lane run "task"        do the task, print the answer, end; stdin is material
lane ls, attach, stop  which lanes are running; join or end the one here
lane models [text]     models you have a key for, or all with this in the name
lane add, remove, mcp  plugins and skills: github.com/x/y, ./x; MCP servers
lane serve             agents for web pages and other programs, over HTTP
lane acp               for editors: Agent Client Protocol on stdin and stdout
lane bench             how well a model works with lane; see lane bench --help

-C DIR                 start in DIR, not here
-m, --model NAME       provider/id, or a part of the id or name
-t, --thinking LEVEL   off, minimal, low, medium, high, xhigh or max
--cap DOLLARS          make no model call that could take the cost above this
--sandbox KIND         off; on: write only in the project; closed: nor see any-
                       thing else, no network; readonly (serve): nor write
run:    --timeout 10m  -v (show steps)  --json (steps and result as JSON lines)
        -c (go on with the last)  --schema FILE (or JSON; the answer fits it)
many:   lane.arun(task, cwd=folder) in one Python program, see help(lane)
serve:  --port 8010  --host 127.0.0.1  --hosts NAMES (by which it is reached)
        --token SECRET (or LANE_TOKEN)  --timeout (a message)  --cap (a chat)
others: --plain (no interface plugins)  --version  -- (the rest is the message)
Exit codes of run: 1 failed, 2 wrong use, 3 no model or key, 4 cap or timeout"""
OPTIONS = {  # what goes with which command, besides -C
    None: "resume choose model thinking cap sandbox plain lanes", "attach": "plain", "ls": "", "stop": "", "models": "", "add": "", "remove": "",
    "run": "resume model thinking cap sandbox timeout schema json verbose", "acp": "model thinking cap sandbox",
    "serve": "model thinking cap sandbox timeout port host hosts token",
}
CODES = {"model": 3, "auth": 3, "cap": 4, "timeout": 4}  # exit codes for the kinds of lane.Failed


def aside(text, end="\n"):
    """To stderr. What cannot be written there is dropped: it must not cost the answer, nor change the exit code."""
    try:
        print(text, end=end, file=sys.stderr, flush=True)
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())


def fail(text, code=1):
    aside(f"lane: {text}")
    raise SystemExit(code)


def visible(path):
    """The name of a folder as one line. It can have any characters, also such that clear the screen."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(path))


def start(root, given, resume=False, late=0):
    """Start the background process and return its socket once it listens."""
    notes, began = config.sessions(root), time.monotonic()
    r, w = os.pipe()
    with open_own(root / ".lane" / "s" / "supervisor.err", "wb") as err:
        subprocess.Popen(
            # -P: a json.py in the project must not get in here, where the keys are
            [sys.executable, "-P", "-m", "lane.cli", "_serve", str(root), json.dumps({"given": given, "resume": resume, "fd": w, "notes": notes})],
            pass_fds=[w], stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True, cwd=root,
        )
    os.close(w)
    with os.fdopen(r) as f:
        socket = f.readline().strip()
    if not socket:
        last = (root / ".lane/s/supervisor.err").read_text(errors="replace").strip().splitlines()[-1:] or ["it ended at once"]
        if "a lane already runs" in last[0] and late < BESIDE:  # started at the same moment in another window, or just ending
            for _ in range(5):
                if socket := find(root):
                    return socket
                time.sleep(0.1)
            return start(root, given, resume, late + time.monotonic() - began)
        fail("lane does not start: " + re.sub(r"^[\w.]*(Error|Exception): ", "", last[0]))
    return socket


async def serve(root, opts):
    from lane.core.supervisor import Supervisor

    if opts["resume"] and (kind := config.sandbox(root)):
        opts["given"] = {"sandbox": kind, **opts["given"]}
    sup = await Supervisor(root, opts["given"]).start()
    if "sandbox" in opts["given"]:  # also if nothing is done in this lane
        config.sandbox(root, sup.asked_for())
    sup.notes += opts.get("notes") or []
    if opts["given"].get("defaultModel"):  # of the command line: it says what is wrong now, not at the first message
        try:
            sup.registry.find(sup.default_model())
        except Exception:
            await sup.close()
            raise
    if opts["resume"] is not None:
        sup.reopen() if opts["resume"] else sup.new()
    entry = sup.socket.with_suffix(".json")
    about = json.dumps({"root": str(root), "pid": os.getpid(), "born": procs.born(os.getpid()), "socket": str(sup.socket)})
    entry.write_text(about)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: loop.create_task(sup.close()))
    os.write(opts["fd"], f"{sup.socket}\n".encode())
    os.close(opts["fd"])
    alone = time.time()
    try:
        while not sup.over.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sup.over.wait(), 5)
            if sup.server.is_serving() and not (entry.exists() and sup.socket.exists()):  # /run/user/… goes away when you log out
                with contextlib.suppress(OSError, RuntimeError):
                    await sup.listen()
                    entry.write_text(about)
            busy = sup.clients or sup.holders or any(s.status in ("working", "starting") or s.jobs or s.timers for s in sup.sessions.values())
            alone = time.time() if busy else alone
            if time.time() - alone > 600:  # nobody here and nothing to do
                await sup.close()
    finally:
        with contextlib.suppress(OSError):
            entry.unlink()


class Signs:
    """What the interface tells the process that watches it, in lines: an empty one is a sign of life, "p" says that it will be silent, "+FILE" which
    plugin it loads, and "!ERROR" why it ends. After that, or when it is asked with SIGUSR1, come the calls it is in, the last one first."""

    def __init__(self, r):
        self.r, self.rest, self.paused, self.plugins, self.wrong = r, b"", False, {}, []
        self.seen = time.monotonic() + 20  # it has to start first; monotonic: a suspended computer is not a hung interface

    def hear(self, seconds):
        """Take in what it says, for which it has so long. False if it has ended."""
        while select.select([self.r], [], [], seconds)[0]:
            if not (data := os.read(self.r, 65536)):
                return False
            *lines, self.rest = (self.rest + data).split(b"\n")
            for line in lines:
                self.seen, self.paused = time.monotonic(), line == b"p"
                if line[:1] == b"+":
                    file = os.fsdecode(line[1:])
                    self.plugins[file.encode("ascii", "backslashreplace").decode()] = file  # as it stands in the calls
                elif len(line) > 1:
                    self.wrong.append(line.decode(errors="replace"))
            seconds = 0
        return True

    def hear_all(self):
        """Take in the calls it is in. On a busy computer they come in pieces."""
        had, seconds = None, 2
        while had != (had := (len(self.wrong), self.rest)):
            self.hear(seconds)
            seconds = 0.5

    def fault(self, hung):
        """What went wrong: {"text", "file": the plugin that did it, None if nobody knows, "files": what it depends on, "at": when}."""
        folders = {os.path.dirname(x): os.path.dirname(f) for x, f in self.plugins.items()}
        calls = [(*os.path.split(f), n) for f, n in re.findall(r'^ *File "(.+)", line (\d+)', "\n".join(self.wrong), re.M)]
        calls = [(os.path.join(d, x), x, n) for d, x, n in calls if d in folders]  # those in plugins
        file = next((self.plugins[f] for f, *_ in calls if f in self.plugins), None)
        text = "stopped answering" if hung else "failed"
        text += "".join(f" at {x}:{n}" for _, x, n in calls[:1]) + "".join(f": {x[1:]}" for x in self.wrong[:1] if x[0] == "!")
        files = {file, *(os.path.join(folders[os.path.dirname(f)], x) for f, x, _ in calls if x[0] == "_")} if file else ()
        return {"text": text, "file": file, "files": sorted(files), "at": time.time() - (time.monotonic() - self.seen if hung else 0)}


def interface(socket, plain=False, choose=None, lanes=None):
    """Run the interface in its own process. If it hangs or fails, start it again without the plugin that did it,
    or without all plugins if nobody knows which one it was."""
    tty = termios.tcgetattr(0)
    signal.signal(signal.SIGINT, lambda *_: None)  # it ends the interface if that does not read the keys yet; then we tidy up here
    code = "import signal; signal.signal(signal.SIGINT, signal.SIG_DFL)\nfrom lane.ui.app import main; main()"
    kept = tempfile.TemporaryFile()  # what you were writing, for the next one
    asked, again, faults = plain, plain, []
    while True:
        r, w = os.pipe()
        ui = subprocess.Popen([sys.executable, "-P", "-c", code, socket, "--beat", str(w), "--kept", str(kept.fileno()), *([f"--choose={choose}"] if choose is not None else []), *(["--plain"] if plain else []), *(["--lanes"] if lanes else []), *([f"--faults={json.dumps(faults)}"] if faults else [])], pass_fds=[w, kept.fileno()])
        os.close(w)
        choose = None  # only the first time
        for sig in (signal.SIGTERM, signal.SIGHUP):  # as with ctrl+c: it ends, and we tidy up
            signal.signal(sig, lambda sig, _: ui.terminate() if ui.poll() is None else sys.exit(-sig))
        signs, hung = Signs(r), False
        while ui.poll() is None:
            if not signs.hear(0.5):
                break
            if not select.select([], [0], [], 0)[1]:  # the terminal takes nothing, so the interface waits for it
                signs.seen = time.monotonic()
            if lanes and os.getppid() != lanes:  # it was killed, and the terminal is no longer ours
                ui.terminate()
            if procs.look(ui.pid)[0] == "T":  # stopped by you, with ctrl+z: so do we, else the shell waits for us, or for `uv run`, and nobody has the keyboard
                os.killpg(0, signal.SIGSTOP)
                signs.seen = time.monotonic()
            if not signs.paused and time.monotonic() - signs.seen > HUNG:
                hung, seen = True, signs.seen
                ui.send_signal(signal.SIGUSR1)
                signs.hear_all()
                signs.seen = seen
                ui.kill()
        ui.wait()
        signs.hear(0)
        os.close(r)
        if ui.returncode not in (0, 75):
            sys.stdout.write(RESET + "\x1b[999B" * (ui.returncode == 1))  # below what it has said, not in the middle of it
            sys.stdout.flush()
            termios.tcsetattr(0, termios.TCSADRAIN, tty)
        failed = hung or ui.returncode == 1 and bool(signs.plugins or not again)
        fault = signs.fault(hung) if failed else {"file": None}
        faults = [x for x in faults if x["file"] not in (None, fault["file"])] + [fault] * failed
        if failed:
            how = " without this plugin, until its file changes" if fault["file"] else " without plugins; /reload brings them back" if signs.plugins else ""
            print(config.plain(f"The interface {fault['text']}. Starting it again{how}."))
            time.sleep(1.5)
        elif ui.returncode != 75:
            if ui.returncode not in (0, -signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP):
                goes_on = any(d["socket"] == socket for d in running())
                print("The interface was ended. " + ("The agents go on; `lane attach` returns to them." if goes_on else "`lane -c` goes on with the conversations."))
            return 130 if ui.returncode == -signal.SIGINT else ui.returncode
        again, plain = failed or asked, asked or failed and bool(signs.plugins) and not fault["file"]


# -- lane run -----------------------------------------------------------------------------------------------------

class Progress:
    """What `lane run` shows while it works: on stdout the answer as it is written if that is a terminal, or JSON lines;
    on stderr what lane itself has to say, in a terminal or with -v also a line for each step, and in a terminal what goes on now."""

    def __init__(self, a):
        self.json, self.task, self.blocks, self.steps = a.json, asyncio.current_task(), {}, 0
        self.tty, self.alone = sys.stdout.isatty(), alone_here()
        self.text = self.tty and self.alone and not a.json and not a.schema
        self.live = sys.stderr.isatty() and not (a.json and self.tty)
        self.log = self.live or a.verbose
        self.shown, self.pending, self.gone = "", False, False
        self.writing, self.held = False, []  # is the agent in the middle of a text? then these lines wait for the end of its line

    def write(self, text):
        """To stdout. If nobody reads it any more, the work ends."""
        try:
            print(config.plain(text) if self.tty else text, end="", flush=True)
        except OSError as e:
            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
            if not isinstance(e, BrokenPipeError):
                aside(f"lane: cannot write the answer: {e.strerror}")
            self.gone = True
            self.task.cancel()

    def clear(self):
        if self.pending:
            aside("\r\x1b[K", end="")
            self.pending = False

    def line(self, text, now=False):
        """A line on stderr; now=True: only until the next one, and not beside JSON lines, which the next program may print to the same terminal."""
        if now and (self.json or not self.live or not self.alone):
            return
        if self.shown and not self.shown.endswith("\n"):  # it comes below the text
            if self.writing:
                return None if now else self.held.append(text)
            self.answer("\n")
        self.clear()
        text = config.plain(" ".join(text.split()))
        if self.live:
            from rich.cells import cell_len, chop_cells

            width = max(20, os.get_terminal_size(2).columns)
            text = f"\x1b[2m{text if cell_len(text) < width else chop_cells(text, width - 2)[0] + '…'}\x1b[0m"
        aside(text, end="" if now else "\n")
        self.pending = now

    def answer(self, piece):
        if not self.text or not piece:
            return
        line, end, rest = piece.rpartition("\n") if self.held else ("", "", piece)
        self.clear()
        self.shown += line + end
        self.write(line + end)
        if end:
            self.rest()
        self.shown += rest
        self.write(rest)

    def rest(self):
        """The lines that have waited."""
        held, self.held = self.held, []
        for text in held:
            self.line(text)

    async def block(self, b):  # async: so it comes after the text that was written before it
        b = self.blocks[b["id"]] = b if "pane" in b else {**self.blocks.get(b["id"], {}), **b}  # in the pane it is replaced as a whole
        running = b.get("state") == "running"
        if self.json and not running:
            self.write(json.dumps(b, ensure_ascii=False) + "\n")
        mine, text = own(b), step(b)
        self.writing = b["kind"] == "text" and running if mine else self.writing
        if not self.writing:
            self.rest()
        if mine and b["kind"] == "user":
            self.line("… thinking", now=True)
        elif text and running:
            self.line(f"… {text}", now=True)
        elif text and (self.log or mine and b["kind"] == "notice" and "pane" not in b):
            self.steps += b["kind"] == "tool"
            took = f"  {b['seconds']:.0f} s" if isinstance(b.get("seconds"), int | float) and b["seconds"] >= 1 else ""
            self.line(f"{'✗' if b.get('state') == 'failed' or b.get('level') == 'error' else '✓' if b['kind'] == 'tool' else '·'} {text}{took}")
            self.line("… thinking", now=True)

    def end(self, answers):
        """The rest of the answers: what was streamed can lack what the agent put in from files."""
        self.writing = False
        same = lambda text: "".join(text.split())
        rest = "\n\n".join(x for x in answers if not self.text or same(x) not in same(self.shown))
        if self.text:
            self.answer("\n" if self.shown and not self.shown.endswith("\n") else "")
            self.answer(rest and rest + "\n")
        elif answers:
            self.clear()
            self.write("\n" * (self.tty and not self.alone) + rest + "\n")
        self.rest()


def alone_here():
    """Two in one terminal would wipe out each other's lines. So only the first one shows what goes on now, and its answer as it is written;
    the others write whole lines. It holds the terminal locked until it ends."""
    for fd in (1, 2):
        with contextlib.suppress(OSError):  # no terminal, or one that cannot be locked
            at = os.open(os.ttyname(fd), os.O_RDONLY | os.O_NOCTTY)
            try:
                fcntl.flock(at, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(at)
                return False
            break
    return True


def own(b):
    """Is it of the agent that has the task, not of one below it?"""
    return bool(re.fullmatch(r"run(-\d+)?", b.get("session") or "run"))


def step(b):
    """One line about a block, or "" if it is no step. Agents make blocks as they like, so any field can be of any kind."""
    if b["kind"] == "tool":
        tool, code = source(b)
        code = code or (b["args"] if isinstance(b.get("args"), str) else json.dumps(b.get("args") or {}, ensure_ascii=False))
        text = f"{ {'python': '>', 'bash': '$'}.get(str(tool), tool) } {next((x for x in code.splitlines() if x.strip()), '')}"
        if b.get("state") == "failed" and (out := str(b.get("output") or "").strip()):  # below what a script says stands how it ended
            text += f": {' '.join(out.splitlines()[-2 if tool == 'bash' else -1:])}"
    elif b["kind"] == "agent":
        text = f"agent {b.get('name')}: {b.get('task') or ''}"
    elif b["kind"] in ("notice", "diff"):
        text = str(b.get("title") or b.get("text") or "")
    else:
        return ""
    if own(b):
        return "" if b.get("cut") or text == "stopped" or text.startswith("turn failed: ") else text  # that is said at the end
    return f"{b['session']}: {text}"


def last_run(root):
    runs = [f for f in (root / ".lane" / "s").glob("run*/messages.jsonl") if re.fullmatch(r"run(-\d+)?", f.parent.name)]
    return max(runs, key=lambda f: f.stat().st_mtime).parent.name if runs else None


def material(end):
    """What is piped in, as text; None if that has not ended at the time `end`."""
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    data, note = b"", time.monotonic() + 3
    while len(data) <= LARGEST:
        if (now := time.monotonic()) >= end:
            return None
        if now >= note:
            aside("lane: waiting for the end of stdin; add </dev/null if nothing comes from there")
            note = math.inf
        wait = min(end, note) - now
        if select.select([0], [], [], None if wait == math.inf else wait)[0]:
            if not (more := os.read(0, 2**20)):
                return data.decode(errors="replace")
            data, note = data + more, math.inf
    fail(f"more than {LARGEST // 10**6} MB on stdin is too much for a model; put it in a file in the project and name that in the task", 2)


async def run_task(root, a, task, input, schema):
    """lane run: one task for an agent that ends with this command."""
    from lane.embed import AsyncAgent, Failed, task_text

    show, started, interrupted = Progress(a), time.time(), 130

    def ended():
        nonlocal interrupted
        interrupted = 143
        show.task.cancel()

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, ended)
    show.line("… starting", now=True)
    session, reply, error, code = last_run(root) if a.resume else None, None, None, 0

    async def waits(agent):
        while True:  # else it looks as if it hung after its answer, as when the agent has left a server running
            await asyncio.sleep(1)
            if agent.waits_for:
                show.line(f"… waiting for {agent.waits_for}", now=True)

    options = {"model": a.model, "thinking": a.thinking, "cap": a.cap, "timeout": a.timeout, "session": session, "sandbox": a.sandbox}
    agent = AsyncAgent(root, on_block=show.block, **options)
    try:
        if input is None:
            raise Failed(f"stdin had not ended after {a.timeout:g} s", kind="timeout")
        async with agent:
            beside = asyncio.create_task(waits(agent))
            async with contextlib.aclosing(agent.stream(task_text(task, input or None), schema)) as pieces:
                async for piece in pieces:
                    show.answer(piece)
            beside.cancel()
            reply = agent.reply
    except Failed as e:
        reply, error, code = e.reply, str(e), CODES.get(e.kind, 1)
        if error.startswith("no model is chosen"):  # it speaks of commands of the interface
            error = "no model is chosen; add -m NAME (`lane models` lists them), or start `lane` and choose a default with /model"
        error = error.replace("limit of this conversation", "limit of this run (--cap)")
    except asyncio.CancelledError:
        if show.gone:
            raise
        reply, error, code = agent.reply, "interrupted", interrupted
    show.clear()
    data = getattr(reply, "data", None)
    if a.json:
        used = {"cost": reply.cost, "tokens": reply.tokens, "session": reply.session} if reply is not None else {"cost": 0, "tokens": {}, "session": None}
        show.write(json.dumps({"kind": "result", "ok": not code, "answer": str(reply or ""), "data": data, **used, **({"error": error} if code else {})}, ensure_ascii=False) + "\n")
    elif not schema:
        show.end(agent.answers)
    elif not code or data is not None:
        show.end([json.dumps(data, ensure_ascii=False, indent=2 if sys.stdout.isatty() else None)])
    if reply is not None and show.log:
        steps = f"{show.steps} step{'s' * (show.steps != 1)}, " if show.steps else ""
        show.line(f"· {steps}{time.time() - started:.0f} s, ${reply.cost:.4f}")
    if code:
        aside(f"lane: {error}")
    return code


# -- the other commands ----------------------------------------------------------------------------------------

def models(root, text):
    """lane models: what can be used now, or all that match."""
    from lane.providers import Registry

    try:
        settings, _ = config.load(root)
    except ValueError as e:
        fail(e)
    reg = Registry(config.user_dir(), root / ".lane", settings["projectPlugins"])
    reg.look()
    for p in reg.problems:
        print(f"lane: {p}", file=sys.stderr)
    ready = {name for name in reg.providers if reg.has_key(name)}
    if text:
        rows = [m for m in reg.models if text.lower() in f"{m['provider']}/{m['id']} {m['name']}".lower()]
    else:
        rows = [m for m in reg.models if m["provider"] in ready]
    if not rows and text:
        fail(f"no model has {text!r} in its name")
    if not rows:
        fail("no key yet: start `lane` and use /login, or set a variable such as ANTHROPIC_API_KEY; `lane models TEXT` finds models", 3)
    default = f"{settings.get('defaultProvider')}/{settings.get('defaultModel')}"
    rows = [(f"{m['provider']}/{m['id']}", m) for m in sorted(rows, key=lambda m: (m["provider"] not in ready, m["provider"], m["id"]))]
    wide = max(len(name) for name, _ in rows)
    if sys.stdout.isatty():
        print(f"\x1b[2m  {'':{wide}}  context  $ per million tokens in, out\x1b[0m")
    for name, m in rows:
        cost = m.get("cost") or {}
        price = f"{cost['input']:g}, {cost['output']:g}" if cost else "?"
        note = "" if m["provider"] in ready else "  no key" + (f" ({' or '.join(m['env'])})" if m.get("env") else "")
        print(f"{'*' if name == default else ' '} {name:{wide}}  {(m.get('contextWindow') or 0) / 1000:6.0f}k  {price}{note}")
    return 0


def serve_http(a):
    """lane serve: the web layer (lane/web.py) as a process of its own. For just this folder, also inside of a project: strangers
    can have all of it read out."""
    from lane.embed import Failed
    from lane.web import serve as web

    host, port = a.host or "127.0.0.1", 8010 if a.port is None else a.port
    token = a.token or os.environ.get("LANE_TOKEN")
    os.environ.pop("LANE_TOKEN", None)  # agents need not know it
    options = {"token": token, "hosts": (a.hosts or "").replace(",", " ").split(), "cap": a.cap, "timeout": a.timeout, "model": a.model, "thinking": a.thinking, "sandbox": a.sandbox}
    try:
        asyncio.run(web(a.dir or ".", host, port, **options))
    except Failed as e:
        fail(e, CODES.get(e.kind, 1))
    except NotADirectoryError as e:
        fail(e, 2)
    except ValueError as e:  # a mistake in settings.json
        fail(e)
    except (OSError, OverflowError) as e:
        fail(f"cannot listen on {host}, port {port}: {(getattr(e, 'strerror', None) or str(e)).split(' (')[0]}; --port and --host choose another")
    except KeyboardInterrupt:  # the usual way to end it
        pass
    return 0


async def sandbox_of(socket):
    """The sandbox of a running lane, by the name that --sandbox has for it."""
    from lane.client import Client

    c = await Client.open(socket)
    kind = (await anext(c))["settings"]["sandbox"]
    await c.close()
    return box.name(kind)


async def tell(socket, op, **fields):
    from lane.client import Client

    c = await Client.open(socket)
    c.send(op, **fields)
    async for _ in c:
        pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        fail(f"{message}; `lane --help` shows what there is", 2)


def _dollars(text):
    with contextlib.suppress(ValueError):
        if 0 < float(text) < math.inf:
            return float(text)
    raise argparse.ArgumentTypeError(f"{text!r} is no amount of dollars such as 2.50")


def _seconds(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", text)
    if not m or not float(m[1]):
        raise argparse.ArgumentTypeError(f"{text!r} is no time such as 90s, 10m or 1h")
    return float(m[1]) * {"m": 60, "h": 3600}.get(m[2], 1)


def parse(argv):
    """(options, command or None, words). A command with words that do not fit it is a message: `lane models are slow today`.
    Not so stop, attach and acp, whose words are most likely meant for lane: `lane stop PATH`."""
    end = argv.index("--") if "--" in argv else len(argv)
    argv, more = argv[:end], argv[end + 1:]
    p = Parser(prog="lane", add_help=False, allow_abbrev=False)
    p.add_argument("words", nargs="*")
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--version", action="store_true")
    p.add_argument("-C", dest="dir")
    p.add_argument("-c", "--continue", dest="resume", action="store_true")
    p.add_argument("-r", "--resume", dest="choose", action="store_true")
    p.add_argument("-m", "--model")
    p.add_argument("-t", "--thinking", choices=config.LEVELS)
    p.add_argument("--cap", type=_dollars)
    p.add_argument("--sandbox", choices=KINDS)
    p.add_argument("--timeout", type=_seconds)
    p.add_argument("--schema")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--plain", action="store_true")
    p.add_argument("--lanes", action="store_true")  # `lanes` starts it so: ← in your own conversation stops it, as ctrl+z does, and there you are again
    p.add_argument("--port", type=int)
    p.add_argument("--host")
    p.add_argument("--hosts")
    p.add_argument("--token")
    a = p.parse_intermixed_args(argv)
    first, n = a.words[0] if a.words else None, len(a.words) + len(more)
    a.help = a.help or first == "help" and n == 1
    what = first if first == "run" or first in ("models", "add") and n <= 2 or first == "remove" and n == 2 or first in ("ls", "attach", "stop", "acp", "serve") and n == 1 else None
    if first in ("attach", "stop", "acp") and n > 1:
        fail(f"`lane {first}` is for this folder and takes no words. For another one: lane -C DIR {first}. As a message: lane -- {first} …", 2)
    for k, v in vars(a).items():
        if v not in (None, False) and k not in ("words", "help", "version", "dir") and k not in OPTIONS[what].split():
            only = [c for c in OPTIONS if c and k in OPTIONS[c].split()]
            fail(f"--{ {'resume': 'continue', 'choose': 'resume'}.get(k, k)} is for `lane {'`, `lane '.join(only)}`, not for {f'`lane {what}`' if what else 'the interface'}", 2)
    return a, what, a.words[1 if what else 0:] + more


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_serve"]:
        return asyncio.run(serve(Path(argv[1]), json.loads(argv[2])))
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:  # closed by the shell (>&-)
            setattr(sys, name, open(os.devnull, "w"))
        getattr(sys, name).reconfigure(errors="replace")
    try:
        there, rest = (argv[1], argv[2:]) if argv[:1] == ["-C"] and argv[2:] else (None, argv)
        other = {"mcp": mcp, "bench": bench}.get(rest[0] if rest else None)
        code = other(rest[1:], there) if other else in_lanes(argv) or command(*parse(argv))
        sys.stdout.flush()
        return code
    except (KeyboardInterrupt, EOFError):  # Ctrl-C, or Ctrl-D at a question
        aside("\nlane: interrupted")
        return 130
    except OSError as e:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)  # else Python tries to write the rest when it ends
        if isinstance(e, BrokenPipeError):  # as in `lane models | head`
            return 1
        fail(re.sub(r"^\[Errno \d+\] ", "", str(e)))


def in_lanes(argv):
    """Typed in the shell that `lanes` has opened: `lanes` opens this lane, and the shell sleeps until you come back to it. One that something else
    has started there, such as a script, another shell or tmux, is a window as everywhere."""
    shell, _, note = os.environ.get("LANES", "").partition(" ")
    a, what, words = parse(argv)
    if not shell or what or a.help or a.version or addressed(words)[0] or not sys.stdin.isatty() or os.getppid() != int(shell):
        return None
    Path(note).write_text(json.dumps([str(project_root(a.dir)), os.getcwd(), argv]))
    os.kill(int(shell), signal.SIGSTOP)
    sys.exit()


def mcp(args, there):
    from lane.core import mcp_cli

    return mcp_cli.run(args, project_root(there))


def bench(args, there):
    from lane.bench import run

    os.chdir(there or ".")
    return run.main(args)


@contextlib.contextmanager
def ahead():
    """You may type before the interface is there: Enter stays Enter, which the terminal would make a new line."""
    try:
        was = termios.tcgetattr(0)
    except termios.error:  # no terminal
        yield
        return
    termios.tcsetattr(0, termios.TCSANOW, [was[0] & ~termios.ICRNL, *was[1:]])
    try:
        yield
    finally:
        with contextlib.suppress(termios.error):  # it has gone, or, after the end of `lanes`, is another one's
            termios.tcsetattr(0, termios.TCSADRAIN, was)


def command(a, what, words):
    if a.help or a.version:
        from .core.version import version

        print(HELP if a.help else f"lane {version()}")
        return 0
    if what == "run":
        if words == ["/mcp"]:
            return mcp(["list"], a.dir)
        return run(a, " ".join(words))
    if what == "serve":
        return serve_http(a)
    root = project_root(a.dir)
    if what == "models":
        return models(root, " ".join(words))
    if what in ("add", "remove"):
        from lane.core import packages

        return getattr(packages, what if words else "show")(config.user_dir(), *words)
    if what == "ls":
        for d in (found := running()):
            print(f"{visible(d['root'])}  (pid {d['pid']})")
        if not found:
            print("lane: none is running that you could join; `lane run` and `lane serve` have one of their own", file=sys.stderr)
        return 0
    socket, here = find(root), visible(root)
    if what in ("stop", "attach") and not socket:
        fail(f"no lane runs in {here}; {'`lane -c` goes on with what was open last, ' * (what == 'attach')}`lane ls` shows where some do")
    if what == "stop":
        return asyncio.run(tell(socket, "quit"))
    to, text = addressed(words) if not (what or a.resume or a.choose) else (None, None)
    if to:
        if not socket:
            fail(f"no lane runs in {here}, so there is no {to}; `lane -c` goes on with what was open last")
        try:
            print(asyncio.run(write(socket, to, text)))
        except (RuntimeError, OSError, StopAsyncIteration) as e:
            fail(str(e) or "lane is just ending here")
        return 0
    if what != "acp" and not (sys.stdin and sys.stdin.isatty()):
        fail('the interface needs a terminal; without one use `lane run "task"`', 2)
    asked = a.sandbox or a.resume and config.sandbox(root)
    if socket and asked and asyncio.run(sandbox_of(socket)) != asked:
        fail(f"the lane that runs in {here} does not have the sandbox `{asked}`{'' if a.sandbox else ', which it had when you left'}; end it with `lane stop`, then start again", 2)
    if socket and a.cap:
        fail(f"a lane already runs in {here}, and --cap only counts when it starts; use /cap there, or end it with `lane stop`", 2)
    given = {"defaultModel": a.model, "defaultThinkingLevel": a.thinking, "spendingCap": a.cap, "sandbox": a.sandbox}
    if a.model:
        given["defaultProvider"], given["defaultModel"] = a.model.split("/", 1) if "/" in a.model else ("", a.model)
    given = {k: v for k, v in given.items() if v is not None}
    chosen = {k: v for k, v in (("model", a.model), ("thinking", a.thinking)) if v}
    if what == "acp":
        from lane.acp import serve as acp
        from lane.client import Client

        for name, fd in (("input", 0), ("output", 1)):
            if not os.isatty(fd) and not stat.S_ISFIFO(mode := os.fstat(fd).st_mode) and not stat.S_ISSOCK(mode):
                fail(f"`lane acp` talks with an editor through pipes, and its standard {name} is none", 2)
        mine, made, ended = None, [], []
        for sig in (signal.SIGTERM, signal.SIGHUP):  # while it starts; later work() is told
            signal.signal(sig, lambda sig, _: ended.append(sig))

        def there():
            """The lane here. It may have ended meanwhile: with /quit in a terminal, or because nobody used it."""
            nonlocal mine
            if not (socket := find(root)):
                socket = mine = start(root, given, None)
            return socket

        async def work():
            me = asyncio.current_task()
            for sig in (signal.SIGTERM, signal.SIGHUP):  # as when the editor closes the pipes
                asyncio.get_running_loop().add_signal_handler(sig, lambda sig=sig: (ended.append(sig), me.cancel()))
            try:
                if not ended:
                    await acp(root, connect, chosen)
            finally:
                for c in made[-1:]:  # its conversations end with it, and lane if nobody else needs it
                    with contextlib.suppress(RuntimeError, OSError, TimeoutError):
                        await asyncio.wait_for(c.ask("leave"), 15)
                for c in made:
                    await c.close()

        async def connect():
            made.append(await Client.open(there(), None))
            return made[-1]

        there()  # at once, so that you hear at once if it cannot start
        try:
            with contextlib.suppress(asyncio.CancelledError):
                asyncio.run(work())
            return 128 + ended[0] if ended else 0
        finally:
            with contextlib.suppress(OSError):  # it has ended already
                if mine and find(root) == mine:
                    asyncio.run(tell(mine, "leave"))
    if socket and a.choose and chosen:
        fail(f"a lane already runs in {here}; there choose the conversation first, then use /model and /thinking", 2)
    if not socket and not config.known(root):
        print(f"{here}\n")
        say("lane is new in this folder. If you trust it, lane uses what it brings: its Python (.venv), and its settings, plugins, "
                 "models and MCP servers for lane. All of these can run commands on this computer. If not, agents work here without them.")
        print()
        if yes("Do you trust this folder?"):
            config.trust(root)
        else:
            given["trusted"] = False
    if not socket and config.foreign(root):
        say(f"The conversations in {here}/.lane/s came with the project, or from an older lane. Continuing one runs code from it.")
        if yes("Are they yours?"):
            config.sessions(root, own=True)
    with ahead():
        for _ in range(3):
            joined, socket = socket, socket or start(root, given, None if a.choose else a.resume)
            if held := hold(socket):  # noqa: F841 - as long as we are here
                break
            socket = None  # it was just ending
        else:
            fail("lane is just ending here; start it again")
        if a.choose:
            return interface(socket, a.plain, choose=" ".join(words), lanes=a.lanes and os.getppid())
        try:
            if joined or words or a.resume or chosen:
                asyncio.run(first(socket, " ".join(words), a.resume, chosen, bool(joined)))
        except (RuntimeError, StopAsyncIteration) as e:  # it is just ending
            fail(str(e) or "lane has just ended here; start it again")
        return interface(socket, a.plain, lanes=a.lanes and os.getppid())


def say(text):
    """In lines as wide as the terminal, but not very wide."""
    print(textwrap.fill(text, min(118, shutil.get_terminal_size().columns - 1), break_long_words=False, break_on_hyphens=False))


def yes(question):
    while (said := input(f"{question} [y/n] ").strip().lower()) not in ("y", "yes", "n", "no"):
        said and print("That is no answer to this question; it was not sent to the agent.")  # you typed ahead, or pressed Enter twice
    return said in ("y", "yes")


def run(a, task):
    """lane run, after everything that can be wrong with the command itself was looked at."""
    schema = None
    if a.schema is not None:
        from lane.embed import checker

        try:
            schema = json.loads(a.schema if a.schema.lstrip().startswith(("{", "[")) else Path(a.schema).read_text())
            if not isinstance(schema, dict):
                raise ValueError("a schema is a JSON object")
            checker(schema)
        except (OSError, ValueError) as e:
            fail(f"--schema {' '.join(a.schema.split())[:80]}: {'not JSON: ' if isinstance(e, json.JSONDecodeError) else ''}{getattr(e, 'strerror', None) or e}", 2)
    root = project_root(a.dir)
    if a.resume and not last_run(root):
        fail(f"there is no run to continue in {visible(root)}", 2)
    if a.resume and config.foreign(root):
        fail(f"the conversations in {visible(root)}/.lane/s came with the project, or from an older lane; start `lane` once and say whether they are yours", 2)
    with contextlib.suppress(ValueError):  # then lane does not start, and says why
        for note in config.load(root)[1]:
            aside(f"lane: {note}")
    began = time.monotonic()
    input = material(began + (a.timeout or math.inf))
    if a.timeout and input:  # the time counts from here on
        a.timeout = max(0.1, round(a.timeout - (time.monotonic() - began), 1))
    if not task.strip() and input is not None and not input.strip():
        fail('nothing to do; say what: lane run "task"', 2)
    try:
        return asyncio.run(run_task(root, a, task, input, schema))
    except asyncio.CancelledError:  # nobody reads the answer
        return 1


def hold(socket):
    """Tell lane that a window is here, until this process ends; else lane could end while the interface starts or begins anew. None: it is just ending."""
    s = sockets.socket(sockets.AF_UNIX)
    try:
        s.settimeout(10)
        s.connect(str(socket))
        s.sendall(json.dumps({"op": "hold", "rid": 1, "window": f"window-{os.getpid()}"}).encode() + b"\n")
        return s if s.recv(4096) else s.close()
    except OSError:
        return s.close()


def addressed(words):
    """(name, message) of `lane @name message`, as in the message box; (None, None) if it is for nobody."""
    m = re.fullmatch(r"@([^\s@#/]+?)[:,]?\s+(\S.*)", " ".join(words), re.S)
    return m.groups() if m and not Path(m[1]).exists() else (None, None)  # @notes.md is a file


async def write(socket, name, text):
    """`lane @name message`, from a shell: it is sent, or answers what that agent asks, and nothing opens. Returns what becomes of it."""
    from lane.client import Client

    c = await Client.open(socket)
    try:
        state = await anext(c)
        there = {s["name"].lower(): s for s in state["sessions"]}
        if not (s := there.get(name.lower())):
            fail(f"no agent {name} here; there {'is' if len(there) == 1 else 'are'} {', '.join(s['name'] for s in state['sessions']) or 'none'}")
        name = s["name"]
        if a := next((a for a in state["asks"] if a["session"] == name), None):
            options = {**{str(n): o for n, o in enumerate(a["options"], 1)}, **{o.lower(): o for o in a["options"]}}
            if not a["free"] and text.lower() not in options:
                fail(f"{name} asks: {a['question']}\nThe answer is one of: {', '.join(a['options'])}")
            await c.ask("answer", id=a["id"], answer=options.get(text.lower(), text))
            return f"answered {name}: {a['question']}"
        await c.ask("user", session=name, text=text)
        return f"{name} {'reads it with its next step' if s['status'] == 'working' else 'has it'}"
    finally:
        await c.close()


async def first(socket, text, resume, chosen=None, joined=False):
    """Give `text` to a conversation: in a lane that ran already (joined) to a new one, and with `resume` to the last one, after those of the last time
    are open again. chosen: with this model and level."""
    from lane.client import Client

    c = await Client.open(socket)
    name = (await anext(c))["last"]
    if resume:
        try:
            r = await c.ask("reopen")
        except RuntimeError as e:
            fail(str(e))
        if text and r["missing"]:
            fail(f"the conversation used last, {r['missing']}, could not be opened, so your message was not sent; `lane` shows the others")
        name = r["name"]
    if not name or joined and text and not resume:  # an editor has started this lane, or somebody else may be at work in that one
        name = (await c.ask("new"))["name"]
        c.send("shows", session=name)  # the window that comes now begins there
    if chosen:  # also in a lane that ran already
        await c.ask("set", session=name, **chosen)
    if text:
        await c.ask("user", session=name, text=text)
    await c.close()


def project_root(start=None):
    """The folder with .git or .lane above `start` or here, else that itself."""
    here = Path(start or ".").resolve()
    if not here.is_dir():
        fail(f"no folder {start}", 2)
    home = Path.home().resolve()
    return next((d for d in [here, *here.parents] if d != home and ((d / ".git").exists() or (d / ".lane").is_dir())), here)


if __name__ == "__main__":
    sys.exit(main())
