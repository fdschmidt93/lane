"""The session process: one agent, one IPython namespace, one event loop. Started by the supervisor."""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import os
import queue
import shutil
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

GO_ON = "You were in the middle of your work. Go on."

if TYPE_CHECKING:
    from IPython.core.interactiveshell import InteractiveShell

    from lane.core.live import Live
    from lane.core.loop import Event
    from lane.core.wire import Request, Wire
    from lane.live.jobs import Adopted


def main(fds: Sequence[int] | None = None, base: tuple[InteractiveShell, Live] | None = None) -> None:
    rfd, wfd = fds or json.loads(os.environ.pop("LANE_SESSION"))
    # a child that holds them would hide our end
    (
        os.set_inheritable(rfd, False),
        os.set_inheritable(wfd, False),
    )
    from lane.core.wire import Wire

    wire = Wire(os.fdopen(rfd, "rb"), os.fdopen(wfd, "wb"))
    r, w = os.pipe()  # everything written to file descriptor 1 or 2 reaches the current cell
    os.dup2(w, 1), os.dup2(w, 2)
    os.close(w)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    conf = next(wire.read(), None)
    if conf is None:  # lane has gone
        return
    wire.send("began")
    try:
        Session(conf, wire, r, base).run()
    except OSError as e:  # such as a full disk: where the code stood when it met that helps nobody
        wire.send(
            "crash",
            error=traceback.format_exc(),
            why=f"{e.strerror or e}: {e.filename2 or e.filename or conf['dir']}",
        )
        sys.exit(1)
    except BaseException:
        wire.send("crash", error=traceback.format_exc())
        raise


def prepare(folder: str, site: str | None = None) -> tuple[InteractiveShell, Live]:
    """(shell, live) with IPython and lane's own modules loaded: all that is the same for every session, see mother.py. IPython gets a folder."""
    if site:
        sys.path.append(site)
    os.environ["IPYTHONDIR"] = folder
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    from lane.core.live import Live
    from lane.core.loop import Loop

    c = Config()
    c.HistoryManager.enabled = False
    c.InteractiveShell.colors = "nocolor"
    c.InteractiveShell.xmode = "Plain"
    shell = InteractiveShell.instance(config=c)
    live = Live(shell.user_ns)
    live.add_root(
        os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "live"), own=False
    )
    live.roots[-1] = (live.roots[-1][0], True)  # tracked exactly, but not put on sys.path
    import lane.live.state as state

    state.shell, state.live, state.loop = shell, live, Loop(live)
    import lane.api  # noqa: F401
    from lane.live import agents, attention, cells, host, jobs, libs, versions  # noqa: F401

    return shell, live


class Session:
    def __init__(
        self, conf: Request, wire: Wire, out: int, base: tuple[InteractiveShell, Live] | None = None
    ) -> None:
        self.conf, self.wire, self.ids = conf, wire, itertools.count(1)
        self.waiting: dict[int, queue.SimpleQueue[Request]] = {}
        # plugin files that do not load, and why; held while they are looked at
        self.bad: dict[str, tuple[str | None, str | None]] = {}
        self.loading = threading.Lock()
        # {plugin file: the hooks with which it is a guard}, as it last loaded in any session here
        self.guards: dict[str, list[str]] = conf.get("guards") or {}
        self.said = 0  # when the last message came
        self.heard = self.through = 0  # numbers of requests, see picture()
        # commands that run, and events that not all rules have got yet
        self.doing: list[Request | bool | None] = []
        self.given: list[Event] = []
        self.telling = threading.Lock()
        self.typed: threading.Thread | None = None  # the thread that hands on the last message
        # .sent: the id of the message that this thread hands on, until it is shown
        self.hand = threading.local()
        from pathlib import Path

        from lane.core.loop import Guard

        root, home, dir = Path(conf["root"]), Path(conf["home"]), Path(conf["dir"])
        self.guard = Guard()
        os.chdir(root)  # first: if the project is gone, nothing is made in its place
        dir.mkdir(parents=True, exist_ok=True)
        (dir / "lib").mkdir(exist_ok=True)
        os.environ["LIB"] = str(dir / "lib")
        for name in (
            ("lib", "live", "kit.py", ".kit.py", *(["plugins"] if conf.get("fork") else ()))
            if conf.get("lib")
            else ()
        ):  # copies from the agent that started this one
            src = Path(conf["lib"]).with_name(name)
            if src.is_dir():
                shutil.copytree(src, dir / name, symlinks=True, dirs_exist_ok=True)
            elif src.is_file():
                shutil.copy(src, dir / name)
        self.shell, live = shell, _ = base or prepare(str(dir / "ipython"), conf.get("site"))
        if base:
            os.environ["IPYTHONDIR"] = shell.ipython_dir = str(dir / "ipython")
            shell.init_profile_dir(None)
            shell.starting_dir, shell.history_manager.dir_hist[:] = os.getcwd(), [Path.cwd()]
        ns = shell.user_ns
        import lane.live.state as state

        state.id = conf["id"]
        state.ids = conf.get("ids") or conf["id"]
        state.root = root
        state.home = home
        state.dir = dir
        state.ended = conf.get("ended") or []
        state.run, state.parent, state.config = conf["run"], conf.get("parent"), conf.get("config") or {}
        state.python_source = conf.get("python", "")
        state.wire, state.send, state.call, state.given = wire, self.send, self.call, set()
        state.request = self.request
        self.state = state

        live.add_root(root)
        if str(root) not in sys.path:
            sys.path.append(str(root))
        for d in (root / "src",):
            if d.is_dir() and str(d) not in sys.path:
                sys.path.append(str(d))
        import lane.api as api
        from lane.live import host, libs

        for d in libs.folders():  # last: a library must not hide a package or a module of the project
            live.add_root(d, own=True)
        state.given = set(ns)
        libs.load_kit()
        ns["mcp"] = api.mcp

        for name, f in host.load(conf.get("tools") or [], conf.get("instructions")).items():
            ns[name] = f
            # libraries of the agent get it with `from lane.api import …`; one named `jobs` must not break lane
            if name not in vars(api):
                setattr(api, name, f)
                api.__all__.append(name)
        state.given |= set(ns)
        self.api = api

        from lane.live import cells

        live.good = live.texts()
        # its own copies of lane's modules, which may be broken; what failed keeps lane's version
        done, failed = libs.sync()
        if failed:
            self.of_itself(libs.told({}, failed))
        self.cells = cells
        sys.stdout, sys.stderr = cells.OUT, cells.ERR
        shell.showtraceback = shell.showsyntaxerror = lambda *a, **k: cells.failed(sys.exc_info()[1])
        hook = shell.displayhook
        hook.write_output_prompt = lambda: None  # no "Out[3]: ", it costs tokens every time
        # and no blank line before long values
        hook.write_format_data = lambda data, md=None: api.display.shown(self.last, data["text/plain"])  # ty: ignore[invalid-assignment]
        hook.log_output = lambda data: self.forget_shown()  # ty: ignore[invalid-assignment]
        keep, self.last = hook.update_user_ns, None
        hook.update_user_ns = lambda value: (keep(value), setattr(self, "last", value))  # ty: ignore[invalid-assignment]
        hook.quiet = lambda: cells.quiet()
        shell.loop_runner = lambda coro: cells.run_async(coro)
        import IPython.display
        from IPython.core import display_functions

        display_functions.display = IPython.display.display = api.display.display  # ty: ignore[invalid-assignment]
        shell.builtin_trap.auto_builtins["display"] = api.display.display
        cells.bang(shell)
        self.follow_threads()
        self.own_output()
        threading.Thread(target=cells.pump, args=(out,), daemon=True, name="lane-pump").start()

    def follow_threads(self) -> None:
        """What a thread prints belongs to the cell or function that started it, and it is stopped with that."""
        cells = self.cells
        by_user = self.api.turn.by_user
        start = threading.Thread.start
        submit = ThreadPoolExecutor.submit

        def begin(thread: Any) -> None:  # it carries what lane puts on threads
            thread.lane_hooks = getattr(threading.current_thread(), "lane_hooks", ())
            thread.lane_yours = by_user()
            by = sys._getframe(1).f_globals.get("__name__", "")
            if (
                not by.startswith("lane.") and by != "concurrent.futures.thread"
            ):  # the worker of a pool belongs to its task, see below
                thread.lane_sink = cells.sink()
            start(thread)

        def hand_on(
            self: ThreadPoolExecutor, fn: Callable[..., object], /, *args: object, **kw: object
        ) -> Future:
            sink, busy, theirs = (
                cells.sink(),
                getattr(threading.current_thread(), "lane_hooks", ()),
                by_user(),
            )

            def run() -> object:
                me: Any = threading.current_thread()
                me.lane_sink, me.lane_hooks, me.lane_yours = sink, busy, theirs
                try:
                    return sink.job.part(lambda: fn(*args, **kw)) if sink else fn(*args, **kw)
                finally:
                    me.lane_sink = None

            return submit(self, run)

        threading.Thread.start, ThreadPoolExecutor.submit = begin, hand_on  # ty: ignore[invalid-assignment]

    def own_output(self) -> None:
        """redirect_stdout() and %%capture take what the cell that uses them prints and shows, with its threads, not that of the cells beside it."""
        import io

        from IPython.core.displayhook import CapturingDisplayHook
        from IPython.utils.capture import CapturedIO, capture_output

        cells, shell, redirect = self.cells, self.shell, contextlib._RedirectStream
        begin, end = redirect.__enter__, redirect.__exit__
        take, give = capture_output.__enter__, capture_output.__exit__

        def enter(self: Any) -> Any:
            its = cells.into(self._stream)
            if its is None or getattr(sys, self._stream) not in (cells.OUT, cells.ERR):
                return begin(self)
            its.append(self._new_target), self._old_targets.append(its)
            return self._new_target

        def leave(self: Any, *error: Any) -> None:
            if type(self._old_targets[-1]) is not list:
                return end(self, *error)
            self._old_targets.pop().pop()

        def capture(self: Any) -> CapturedIO:
            self.lane = None
            if cells.into("stdout") is None:
                return take(self)
            new = {
                "stdout": io.StringIO() if self.stdout else None,
                "stderr": io.StringIO() if self.stderr else None,
                "display": CapturingDisplayHook(shell, []) if self.display else None,
            }
            self.lane = [(cells.into(k), x) for k, x in new.items() if x]
            for its, x in self.lane:
                its.append(x)
            return CapturedIO(new["stdout"], new["stderr"], getattr(new["display"], "outputs", None))

        def release(self: Any, *error: Any) -> None:
            if self.lane is None:
                return give(self, *error)
            for its, _ in self.lane:
                its.pop()

        redirect.__enter__, redirect.__exit__ = enter, leave  # ty: ignore[invalid-assignment]
        capture_output.__enter__, capture_output.__exit__ = capture, release  # ty: ignore[invalid-assignment]
        shell.display_trap.hook = lambda x: [shell.displayhook, *(cells.into("display") or ())][-1](x)

    def forget_shown(self) -> None:
        """IPython would keep every value shown, and its text, for ever: _, __ and ___ are enough."""
        ns, hidden = self.shell.user_ns, self.shell.user_ns_hidden
        for n in sorted(ns["_oh"])[:-2]:
            del ns["_oh"][n]
            ns.pop(f"_{n}", None), hidden.pop(f"_{n}", None)

    # -- requests to the supervisor -------------------------------------------------------------------
    def call(
        self, op: str, _timeout: float | None = 30, _stop: Callable[[], object] | None = None, **kw: Any
    ) -> Request:
        """Send a request and wait for its answer. It is called off once `_stop()` is true."""
        return self.request(op, **kw)(_timeout, _stop)

    def request(self, op: str, **kw: Any) -> Callable[..., Request]:
        """Send a request at once. What this returns waits for the answer, also in another thread."""
        rid = next(self.ids)
        q = self.waiting[rid] = queue.SimpleQueue()

        def wait(end: float, stop: Callable[[], object] | None = None) -> Request | None:
            """The answer, or None if stop() is true. Of all this only the waiting can be interrupted, see loop.Forcer."""
            while not (stop and stop()):
                with contextlib.suppress(queue.Empty):
                    return q.get(timeout=0.1)
                if time.monotonic() > end:
                    raise TimeoutError(f"lane has not answered {op} in time")

        def answer(timeout: float | None = None, stop: Callable[[], object] | None = None) -> Request:
            r, off, me = None, None, cast(Any, threading.current_thread())
            me.lane_asks = op == "ask"
            try:
                r = wait(math.inf if timeout is None else time.monotonic() + timeout, stop)
                if r is None:
                    off = self.wire.send("cancel", target=rid)
                    r = wait(time.monotonic() + 15)
            finally:
                me.lane_asks = False
                self.waiting.pop(rid, None)
                # nobody waits for it any more: close the question, end the model call
                if r is None and off is None:
                    self.wire.send("cancel", target=rid)
            if r.get("error"):
                e = RuntimeError(r["error"])
                e.kind = r.get("kind")  # ty: ignore[missing-attribute]
                raise e
            return r  # ty: ignore[invalid-explicit-return]

        self.wire.send(op, rid=rid, **kw)
        return answer

    def read(self, todo: queue.SimpleQueue[Request | None]) -> None:
        """Deliver answers at once, so that requests work from the start and from anywhere; the rest is done in order."""
        for m in self.wire.read():
            if (
                m["op"] == "config"
            ):  # for the next request, also of a turn that goes on after the answer behind it
                self.state.config.update(m["config"])
                self.api.turn.choice.update({k: v for k, v in (m.get("turn") or {}).items() if v is not None})
            elif (
                m["op"] != "answer" or m.get("finish") == "stopped"
            ):  # that comes of a stop, which has to count first
                todo.put(m)
            else:
                self.answered(m)
        todo.put(None)

    def answered(self, m: Request) -> None:
        if q := self.waiting.get(m["rid"]):
            q.put(m)

    # -- life -----------------------------------------------------------------------------------------------
    def run(self) -> NoReturn:
        s, api, turn = self.state, self.api, self.api.turn
        todo = queue.SimpleQueue()
        turn.choice.update({k: v for k, v in (self.conf.get("turn") or {}).items() if v is not None})
        threading.Thread(target=self.read, args=(todo,), daemon=True, name="lane-reader").start()
        s.loop.start()
        dirs = self.plugin_folders()  # cells import from them, too
        self.restore()
        self.plugins(dirs)
        s.ui_changed = lambda: self.plugins(dirs)  # every sync() calls it
        if not turn.messages:
            turn.add({"role": "system", "content": api.prompt.build()})
        from lane.core import past
        from lane.live import agents, attention, jobs, versions

        if why := self.conf.get("restarted"):
            turn.engine["halted"], lost = bool(self.conf.get("halted")), self.conf.get("lost")
            text = self.cells.anew(why) + (f"\n{past.LOST}{', '.join(lost)}]" if lost else "")
            if past.name_in(turn.messages) not in (s.id, None):
                text += f"\n{past.NAMED.format(new=s.id)}"
            # it may be at rest and wait for one of them
            self.of_itself(text, wake=self.conf.get("wake", False))
        yours = {b["job"]: b for b in self.conf.get("yours") or ()}
        for j in jobs.adopt({k: b["id"] for k, b in yours.items()}, self.conf.get("lost") or ()):
            if j.block:
                self.apart(self.by_hand, yours.pop(j.name), j)
            else:
                gone = ", ".join(map(repr, j.rec.get("watches", ())))  # ty: ignore[invalid-argument-type]
                self.of_itself(
                    f"[{j.name} kept running through the restart: me.jobs[{j.name!r}]"
                    + (f". Its on_line watches are gone: {gone}]" if gone else "]")
                )
        for b in yours.values():  # there is no trace of these
            api.block(**{**b, "state": "failed", "output": "[its process ended before it had finished]"})
            attention.put(
                f"[the user ran {b['tool']}]\n{next(iter(b['args'].values()))}\n→ [its process ended before it had finished]",
                about=b["id"],
            )
        sys.addaudithook(lambda event, args: event in ("open", "os.rename") and versions.opened(event, args))
        threading.Thread(target=lambda: turn.run(), daemon=True, name="lane-turn").start()  # see turn.mine()
        self.wire.send("ready", pid=os.getpid(), python=sys.version.split()[0])
        if self.conf.get("goes_on"):
            self.given.append(s.loop.emit("message", sender="lane", text=GO_ON))
        self.heard = self.conf.get("n", 0)
        while (m := todo.get()) is not None:
            op = m["op"]
            try:
                if op == "ping":
                    if not turn.engine["busy"]:
                        threading.Thread(target=turn.notice, daemon=True).start()
                    self.send("pong")
                elif op == "user":
                    self.user(m["text"], m.get("sender"), m.get("full"), m.get("id"), m.get("more"))
                elif op == "unqueue":
                    attention.withdraw()
                elif op == "answer":
                    self.answered(m)
                elif op == "stop":
                    threading.Thread(target=s.loop._press, args=({"guard": self.guard},), daemon=True).start()
                    turn.engine.update({"why": m["why"]} if "why" in m else {})
                    turn.stop(m.get("hold", False), m.get("own", True))
                elif op == "back":
                    turn.back(m["block"], m["id"])
                elif op == "fork":
                    threading.Thread(target=self.fork, args=(m["id"],), daemon=True, name="lane-fork").start()
                elif op == "now":
                    turn.now()
                elif op == "background":
                    turn.background()
                elif op == "agent":
                    if e := agents.update(m):
                        self.given.append(e)
                elif op == "parent":
                    self.state.parent = m["name"]
                elif op == "left":  # an agent of this one has another parent now
                    agents.left(m["name"])
                elif op == "followed":  # names of events that other agents want to hear of this one
                    self.state.followed = m["events"]
                elif op == "renamed":
                    agents.renamed(m["old"], m["new"])
                elif op == "news":  # what the process before this one had not read
                    attention.put(m["text"], wake=m["wake"], about=m["about"], later=m["later"], id=m["id"])
                elif op == "forget":
                    attention.forget(lambda x: x.get("id") in m["ids"])
                elif op == "message":
                    self.given.append(
                        s.loop.emit(
                            "message",
                            _id=m["id"],
                            sender=m["sender"],
                            text=m["text"],
                            question=m.get("question", False),
                        )
                    )
                elif op == "event":
                    if m.get("of"):  # of another agent, see Agent.on()
                        pass
                    elif m["event"] == "ui.error":
                        attention.put(
                            f"[{m['fields'].get('text')}]",
                            wake=turn.engine["busy"],
                            about=f"ui({m['fields'].get('about')})",
                        )
                    elif m["event"] == "ui.mended":
                        attention.drop(f"ui({m['fields']['about']})")
                    elif m["event"] == "ui.wake":
                        api.wake(m["fields"]["text"])
                    elif m["event"] == "ui.look" and not any(
                        r["on"] == "ui.look" for r in s.loop.rules
                    ):  # the user has typed /look
                        api.hold(f"[What the user sees:]\n{m['fields']['text']}")
                    self.given.append(s.loop.emit(m["event"], _of=m.get("of"), **(m.get("fields") or {})))
                elif op == "command":
                    turn.engine["halted"] = False  # it may start a turn, or something that will
                    self.apart(self.command, m, counts=m)
                elif op == "show":  # the user opens a file in the pane
                    self.apart(self.api.display.beside, m["path"], m.get("name"))
                elif op in ("python", "bash"):  # the user drives the session by hand
                    call = {
                        "tool": op,
                        "args": {"code" if op == "python" else "script": m["text"]},
                        "quiet": bool(m.get("quiet")),
                        "sent": m.get("id"),
                    }
                    self.apart(self.by_hand_through, call, counts="n" in m and m)
                elif op == "exit":
                    break
            except Exception as e:
                self.failed(op, e)
                if op in ("python", "bash", "command"):  # nor does it run later
                    self.taken_back(m.get("id"))
            self.heard = m.get("n", self.heard)
        sys.setswitchinterval(1e-5)  # a cell that computes must not hold this up
        self.wire.lock.acquire()  # nothing is sent any more: the turn would go on when its command ends, and report "done"
        for j in api.jobs.running():
            if j.kind == "shell":
                j.stop(grace=0.5)
        over = threading.Thread(target=self.last_things, daemon=True)
        over.start()
        over.join(2)
        if m is None:  # lane was killed, and nobody else ends what cells have started
            os.killpg(0, signal.SIGKILL)
        os._exit(0)

    @staticmethod
    def last_things() -> None:
        """What Python does at its end: files that are open get what was written to them, and the functions of atexit run."""
        import atexit
        import gc
        import io

        def flush() -> None:
            for f in [x for x in gc.get_objects() if issubclass(type(x), io.IOBase)]:
                with contextlib.suppress(Exception):  # it is closed or only read
                    f.flush()

        flush()  # first, as those functions may hang
        atexit._run_exitfuncs()
        flush()

    def send(self, op: str, **kw: Any) -> bool | None:
        if (
            op == "block"
            and (
                kw["block"].get("kind") == "user" and "text" in kw["block"] or kw["block"].get("by") == "user"
            )
            and (sent := vars(self.hand).pop("sent", None))
        ):
            kw["block"]["sent"] = sent  # which of the messages or commands it is
        if op == "kept":
            kw.setdefault("id", vars(self.hand).get("sent"))
        if op not in ("status", "pong"):
            return self.wire.send(op, **kw)
        with self.telling:  # so that the last one is the newest
            self.wire.send(op, **{**kw, **self.picture()})

    def picture(self) -> dict[str, Any]:
        """How things stand here. `heard`: the last request that nothing here has still to begin with, so what it came to shows in the rest."""
        from lane.live import attention, me, turn

        api = self.api
        loop = self.state.loop
        # of a job nothing but that it is there, as an agent may have the same name
        heard = self.heard  # this first, as what comes meanwhile is not in the rest
        waiting, self.given = turn.waiting(), [e for e in self.given if not e._given]
        typed = self.typed and self.typed.is_alive()
        if not (typed or self.doing or self.given or attention.waking()):
            self.through = heard
        return {
            "busy": turn.engine["busy"],
            "waking": attention.waking(),
            "heard": self.through,
            "waiting": waiting,
            **self.beside(),
            "quiet": any(j.quiet for j in api.jobs.running()),
            "timers": len(loop.timers),
            "made": me.set_up(),
        }

    def failed(self, op: str, e: BaseException) -> None:
        s = self.state
        if s.live.own_mistake(e):
            self.wire.send("fault", text="".join(traceback.format_exception(type(e), e, e.__traceback__)))
        self.wire.send(
            "block",
            block={
                "id": f"{s.ids}-{s.run}-err{next(self.ids)}",
                "kind": "notice",
                "level": "error",
                "text": str(e)
                if type(e).__name__ == "NotRun"
                else f"{op}: {type(e).__name__}: {e}\n{s.live.take_back(e)}".rstrip(),
            },
        )

    def user(
        self,
        text: str,
        sender: str | None = None,
        full: str | None = None,
        sent: str | None = None,
        more: bool = False,
    ) -> None:
        """Hand on a message, in order but beside the rest: a hook may ask you or a model about it. more: another one follows, to be read with it."""
        from lane.core.loop import Guard, Stop
        from lane.live import attention

        self.said = time.time()
        before, earlier = self.typed, [*self.given]

        def work() -> None:
            if before:
                before.join()
            end = time.monotonic() + 0.5
            while (
                not all(e._given for e in earlier) and time.monotonic() < end
            ):  # what came before the message is told with it
                time.sleep(0.002)
            self.guard, self.hand.sent = Guard(), sent
            _, e = self.guard.run(
                lambda: self.api.turn.user(
                    text,
                    sender,
                    **({"full": full} if full else {}),  # ty: ignore[invalid-argument-type]
                    **({"wake": False} if more else {}),
                )
            )
            if not more:  # also if a hook has kept this one back
                attention.rouse()
            if isinstance(e, Stop):  # a hook had it, which has not said yes
                self.wire.send("kept", id=sent)
            elif e is not None:
                self.failed("this message was not delivered", e)
            if not sender:
                self.state.loop.emit("user", text=text)

        self.typed = threading.Thread(target=work, daemon=True, name="lane-user")
        self.typed.start()
        self.typed.join(1)

    def apart(self, do: Callable[..., object], *args: object, counts: Request | bool | None = None) -> None:
        """Do what the user asks for beside the rest. counts: the request, if the supervisor is to hear when that is over."""
        from lane.live import jobs

        def work() -> None:
            try:
                do(*args)
            finally:
                self.doing.remove(counts)
                self.send("pong")

        if counts:
            self.doing.append(counts)
        try:
            jobs.Thread(work if counts else do, () if counts else args, name=do.__name__).quiet = True  # ty: ignore[missing-attribute]
        except BaseException:  # its project is gone
            if counts:
                self.doing.remove(counts)
            raise

    def beside(self) -> dict[str, list[dict[str, Any]]]:
        """What runs in the background, and the last 20 that have ended there since the last message, also those of the process before."""
        every = list(self.api.jobs.values())
        before = [b for b in self.conf.get("ended") or [] if b["ended"] > self.said]
        return {
            "jobs": [j.brief() for j in every if j.running and j.backgrounded],
            "ended": [
                *before,
                *(
                    j.brief()
                    for j in every
                    if not j.running and j.backgrounded and not j.quiet and j.ended > self.said
                ),
            ][-20:],
        }

    def fork(self, id: str) -> None:
        """The user wants another agent like this one: what agent(fork=me) takes along, while the work here goes on."""
        from lane.live import agents

        try:
            self.wire.send("done", id=id, **agents._inherit(True))
        except Exception as e:
            self.wire.send("done", id=id, error=f"{type(e).__name__}: {e}")

    def taken_back(self, id: str | None) -> bool:
        """Has the user taken back what they want to run? If not they no longer can."""
        return bool(id and self.call("read", ids=[id])["back"])

    def command(self, m: Request) -> None:
        from lane.core.live import FAULTS
        from lane.live import hooks

        line = m["line"]
        try:
            if not self.taken_back(m.get("id")) and (out := hooks.run_command(line)) is not None:
                self.api.block("notice", text=str(out))
        except FAULTS as e:
            self.api.block("notice", level="error", text=f"{line.split()[0]}: {self.cells.explain(e)}")
        finally:
            self.wire.send("forget", ids=[m.get("id")])

    def by_hand_through(self, its: Mapping[str, Any]) -> None:
        try:
            self.by_hand(its)
        finally:
            self.wire.send("forget", ids=[its["sent"]])

    def by_hand(self, its: Mapping[str, Any], job: Adopted | None = None) -> None:
        """The user ran a cell: same path as the agent's, and unless `quiet` the agent sees it with its next step. With `job`, `its` is the
        block of a command that has gone on since the process before this one."""
        from lane.live import attention

        if self.taken_back(its.get("sent")):
            return
        name, self.hand.sent = its["tool"], its.get("sent")
        self.last = None
        call = {
            "id": "",
            "name": name,
            "args": its["args"],
            "quiet": its.get("quiet"),
            "block": its.get("id"),
        }
        try:
            text = self.api.turn.run_tool(call, job, True)
            if self.api.display.tables.table(
                self.last, self.api.display.tables.FEW
            ):  # you asked for it, so you get it as a table
                self.api.show(self.last)
        except Exception as e:
            return self.failed(name, e)
        block = call["block"] or "hold()"
        if call["quiet"] or block in self.api.turn.engine.get("cut", ()):
            return
        src = next(iter(its["args"].values()))
        attention.put(f"[the user ran {name}]\n{src}\n→ {self.api.turn.view(text, None, 1500)}", about=block)

    @staticmethod
    def of_itself(text: str, wake: bool = False) -> None:
        """The agent reads something about this very process. The next one says such things of itself."""
        from lane.live import attention

        attention.put(text, wake=wake, about="process()")

    def restore(self) -> None:
        """After a restart: the conversation; nothing of it is run again. In a fork also the definitions and picklable values of the one that works."""
        from pathlib import Path

        from lane.core import past
        from lane.live import versions

        s, turn = self.state, self.api.turn
        self.api.display.resume()
        # source: the user has made this copy, and the conversation is here already
        fork = self.conf.get("fork")
        source = self.conf.get("source")
        src = Path(fork or s.dir)
        # taken from an agent that works; else it is the folder of a conversation that is not open
        works = src.parent.name == "fork"
        log = (s.dir if source else src) / "messages.jsonl"
        if log.exists() and not self.conf.get("fresh"):
            rows, late = list(past.read(log)), list(past.rows(self.conf.get("unsaved") or ()))
            # so many are in the file by now
            n = next(n for n in range(len(late), -1, -1) if rows[len(rows) - n :] == late[:n])
            turn.messages[:] = turn.closed(
                [m for m in past.messages(rows + late[n:]) if turn.good(m)],
                *([past.RUNS.format(source)] if self.conf.get("runs") else []),
            )
            if fork:
                team = self.conf.get("agents")
                if not source:  # the log of the original goes along, with what was shortened away
                    for m in (m for m in rows if "role" in m or "reset" in m):
                        s.send("message", message=m)
                    if past.messages(rows) != turn.messages:  # without what is no message, calls closed
                        s.send("message", message={"reset": turn.messages})
                turn.messages.append(
                    {
                        "role": "user",
                        "content": f"[You are now {s.id}, a copy of {source or self.conf.get('like') or self.conf.get('parent')!r}{' that the user made' if source else ' made'} at this point, working in {s.root}. "
                        "me.folder is a folder of your own now, with a kit.py and libraries of your own. "
                        + (
                            f"Files and variables are as they are now, also those that {source!r} changed after this point; jobs and agents stay with it.]"
                            if source and works
                            else f"The user asks something on the side while {source!r} goes on with the work, its jobs and its agents: just answer. You have none of its variables; its cells are in me.cells.]"
                            if self.conf.get("aside")
                            else "Jobs and agents did not come along.]"
                            if source
                            else "What was asked above, and the agents, jobs and timers there, are not yours"
                            f"{', but these agents report to you now: ' + ', '.join(team) if team else ''}. "
                            f"Work on the next message; your last message is your report to {self.conf.get('parent')!r}.]"
                        ),
                    }
                )
                s.send("message", message=turn.messages[-1])
                for f in ("cells.jsonl", "known.jsonl", "cwd", "env.sh", "env.json"):
                    if (src / f).exists():
                        shutil.copy(src / f, s.dir)  # for its own forks, and when it is restarted
        if fork and not works and not self.conf.get("aside"):
            self.of_itself(self.cells.anew("this is a copy"))
        if not self.conf.get("fresh"):
            versions.restore(src / "known.jsonl", self.conf.get("since"))
            if fork and works and (failed := self.cells.rebuild(src / "cells.jsonl")):
                self.of_itself("[some earlier definitions could not be restored: " + "; ".join(failed) + "]")
        if fork and (src / "values.pickle").exists():
            import pickle

            data = pickle.loads((src / "values.pickle").read_bytes())
            left = list(data["left"])
            for k, v in data["values"].items():
                try:
                    s.shell.user_ns[k] = pickle.loads(v)
                except Exception:
                    left.append(k)
            if left := [
                k for k in left if k not in s.shell.user_ns
            ]:  # imports and functions may be back already
                self.of_itself(f"[values that could not come along: {', '.join(left)}]")

    def plugin_folders(self) -> list[Path]:
        """Session plugins: .lane/plugins/*.py of the user, the project and this session. They are live modules."""
        from lane.core import packages

        s = self.state
        dirs = [
            *packages.folders(s.config.get("userDir"), "plugins"),
            *([s.home / "plugins"] if s.config.get("trusted", True) else []),
            s.dir / "plugins",
        ]
        s.live.packages = packages.roots(s.config.get("userDir"))
        for d in dirs:
            if not os.path.isdir(d):
                continue
            s.live.add_root(d, own=True)
        return dirs

    def plugins(self, dirs: list[Path]) -> None:
        if self.loading.acquire(
            blocking=False
        ):  # else another thread is at it, or a plugin that is being imported edits files
            try:
                self._plugins(dirs)
            finally:
                self.loading.release()

    def unloaded(
        self, file: str, e: BaseException | None, how: str = "not loaded", what: str = "plugin"
    ) -> None:
        """The user hears at once that a plugin does not load, as it may be a guard. The agent does with its next step, unless it is repaired by then."""
        from lane.live import attention

        text = e and self.cells.explain(e).strip()
        about = f"plugin({file})"
        name = self.state.rel(file) if what == "plugin" else os.path.basename(file)
        if self.bad.get(file, (None,))[0] == text:
            return
        self.bad[file] = text, e and f"{type(e).__name__}: {e}"  # ty: ignore[invalid-assignment]
        attention.drop(about)
        if e:
            self.api.block("notice", level="error", text=f"{what} {name} {how}: {text}")
            if how == "not loaded":  # else libs.told() says it
                attention.put(f"[{what} {name} not loaded: {text}]", about=about)

    def _plugins(self, dirs: list[Path]) -> None:
        """Import plugin files that are new; changed ones follow by themselves. Those with an __all__ have something for the agent."""
        import importlib

        from lane.core import packages
        from lane.core.live import FAULTS
        from lane.live import attention

        s, ns, mine, there = self.state, self.shell.user_ns, {}, {}
        gone = {
            str(p): FileNotFoundError(f"{folder} is missing")
            for p, folder in packages.missing(s.config.get("userDir")).items()
        }
        for p in {*gone, *[p for p in self.bad if os.path.basename(os.path.dirname(p)) == "packages"]}:
            self.unloaded(p, gone.get(p), what="package")
        for name, file in [
            (f[:-3], os.path.join(d, f))
            for d in dirs
            if os.path.isdir(d)
            for f in sorted(os.listdir(d))
            if f.endswith(".py")
        ]:
            if name.startswith(("__", ".")) or not os.path.isfile(file):
                continue
            there[file] = name
            try:
                if name in s.live.units and not os.path.exists(
                    s.live.units[name].path
                ):  # it was moved here from another folder
                    s.live.add_root(os.path.dirname(file), own=True)
                    s.live.move(name, None)
                # a plugin must not hide a module of the project, nor a helper that of another folder
                s.live.alone(name, file)
                if not name.startswith("_"):
                    if name not in sys.modules:
                        if s.live.hopeless(name, file):
                            continue
                        s.live.add_root(os.path.dirname(file), own=True)
                        importlib.invalidate_caches()
                        with s.loop.patient(
                            lambda thread, file=file: attention.late(
                                {}, f"loading {s.rel(file)}", file, thread, f"{s.id} waits for it"
                            )
                        ):
                            s.live.import_file(name, file)
                    if getattr(sys.modules[name], "__all__", None):
                        mine[name] = sys.modules[name]
                self.unloaded(file, s.live.errors.get(name), "not loaded, the previous version stays active")
            except FAULTS as e:
                self.unloaded(file, e)
        self.guarded(dirs[-1], there, gone)
        for name, m in s.plugins.items() - mine.items():
            if ns.get(name) is m:
                del ns[name]
        for name, m in mine.items() - s.plugins.items():
            if name not in ns:  # else a cell has given it another meaning
                ns[name] = m
                s.given.add(name)
        s.plugins = mine

    def guarded(self, own: Path, there: Mapping[str, str], gone: Mapping[str, FileNotFoundError]) -> None:
        """Note which plugins are guards. What one of them guards does not run while it cannot be loaded: nobody knows what it would have said.
        What that is, its source says, and what it did when it last loaded.
        Those in the folder of the agent itself do not count, or it could not repair them. `there`: {file: module}, `gone`: packages that are missing."""
        from lane.live import hooks

        s, broken = self.state, {}
        for file, name in there.items():
            unit = s.live.units.get(name)
            if os.path.dirname(file) == str(own):
                continue
            if unit and os.path.realpath(unit.path) == os.path.realpath(file):
                names = [
                    x
                    for x in hooks.GUARDS
                    if any(h["src"][0] == name and h.get("on") == x for h in list(hooks.hooks))
                ]
                if names != self.guards.get(file, []):
                    self.guards[file] = names
                    self.send("guards", file=file, names=names)
            elif file in self.bad:
                broken |= {
                    x: f"the guard in {s.rel(file)} is not loaded ({self.bad[file][1]})"
                    for x in {*self.guards.get(file, ()), *hooks.written(file)}
                }
        for file, names in self.guards.items():
            broken |= {
                x: f"the guard {os.path.basename(file)} of the package {os.path.basename(p)} is not there ({e})"
                for p, e in gone.items()
                if file.startswith(p + os.sep)
                for x in names
            }
        s.broken = broken


if __name__ == "__main__":
    main()
