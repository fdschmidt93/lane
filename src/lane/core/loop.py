"""The event loop. Events, rules, timers and failures are ordinary lists of ordinary dicts."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import ctypes
import dis
import fnmatch
import functools
import inspect
import itertools
import math
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Coroutine, Mapping
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Any

from . import procs
from .live import Registry

if TYPE_CHECKING:
    from lane.core.live import Live

HERE = os.path.dirname(os.path.dirname(os.path.realpath(__file__))) + os.sep


class Stop(BaseException):
    """Raised inside code that must end now. Not an Exception, so `except Exception` lets it through."""


class Event(dict):
    """An event is a dict; fields also read as attributes: e.text, e["text"]. e.job is the job itself, e["job"] its name."""

    # the rule whose handler caused it; that one does not hear of it, or it would start itself for ever
    _rule: Entry | None = None
    # those that it is for, if a file that is being loaded sends it: also the new ones of that file
    _rules: list[dict[str, Any]] | None = None
    _given = False  # have all rules got it, and the agent what it says?
    _job: Any = None  # the job that ended; a new one may have its name by now
    _id: str | None = None  # of what lane keeps until the agent has read of this
    _calm = False  # the user has stopped the turn in which it came: it is read with the next
    _of: str | None = (
        None  # the folder of the agent in which it happened, if that is another one, see Agent.on()
    )

    def __getattr__(self, k: str) -> Any:
        if k == "job" and self._job is not None:
            return self._job
        try:
            return self[k]
        except KeyError:
            raise AttributeError(f"event {self.get('on')!r} has no {k!r}; it has {', '.join(self)}") from None

    def __repr__(self) -> str:
        rest = " ".join(f"{k}={_short(v)}" for k, v in self.items() if k not in ("id", "on", "at"))
        return f"<event {self.get('id')} {self.get('on')} {rest}>"


def _short(v: object, n: int = 60) -> str:
    s = repr(v)
    return s if len(s) <= n else s[: n - 1] + "…"


class Entry(dict):
    """A rule or a timer: an ordinary dict that prints as one line."""

    def stop(self) -> None:
        """It does not run again."""
        self["table"].drop(lambda x: x is self)

    def __repr__(self) -> str:
        off = " OFF" if self.get("off") else ""
        if "at" in self:
            when = (
                f"every {self['every']:g}s"
                if self.get("every")
                else f"in {max(0, self['at'] - time.time()):.0f}s"
            )
            return f"timer {when} → {name_of(self.get('do'))}{off}"
        return f"on {self.get('on')!r} → {name_of(self.get('do'))}{off} ({self.get('hits', 0)} hits)"


def interrupt(ident: int, exc: type[BaseException] | None = Stop) -> None:
    """Raise `exc` in another thread as soon as it runs Python code again."""
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), ctypes.py_object(exc) if exc else None)


@functools.lru_cache(1000)
def _withs(code: CodeType) -> set[int | None]:
    """The lines where a `with` stands. Python comes there again at its end, where nothing would give the lock back after an exception."""
    at = {
        i.offset
        for i in dis.get_instructions(code)
        if i.opname in ("SETUP_WITH", "SETUP_ASYNC_WITH", "BEFORE_WITH", "BEFORE_ASYNC_WITH")
        or i.opname == "LOAD_SPECIAL"
        and "exit" in i.argrepr
    }
    return {line for begin, end, line in code.co_lines() if any(begin <= x < end for x in at)}


class Forcer:
    """Raises Stop in other threads: at the start of a line of their code, never in core/ and what else keeps lane going, nor where a `with`
    begins or ends. An exception between taking a lock and the code that gives it back would leave it taken for ever.
    Before Python 3.12 there is only interrupt(); there `with lock` is safe from it, but not `with condition`."""

    TOOL = 4
    SPARED = (HERE + "live/attention.py", HERE + "live/cells.py", threading.__file__, traceback.__file__)
    ENDS = ("/live/attention.py", "/live/cells.py", "/_weakrefset.py", "/weakref.py")

    def __init__(self) -> None:
        self.targets: dict[int, tuple[Callable[[], bool], bool]] = {}  # thread -> (active, raise again)
        self.on, self.lock = False, threading.Lock()

    def once(self, ident: int, active: Callable[[], bool]) -> None:
        """Raise in thread `ident` one time, unless active() has become false."""
        self._aim(ident, (active, False))

    def add(self, ident: int, active: Callable[[], bool]) -> None:
        """Keep raising in thread `ident` while active() is true: for code that swallows Stop."""
        self._aim(ident, (active, True))
        if hasattr(sys, "monitoring"):
            self.interrupt(ident, active)

    def interrupt(self, ident: int, active: Callable[[], bool], exc: type[BaseException] = Stop) -> None:
        """The other way, for a thread that stays on one line: wait for a moment when it is not in spared code."""
        for _ in range(200):
            with self.lock:
                if not active():
                    return
                if self._free(ident):
                    if not self.targets.get(ident, (0, True))[1]:
                        del self.targets[ident]
                    interrupt(ident, exc)
                    f = sys._current_frames().get(ident)
                    if (
                        f and f.f_code is threading.Condition.wait.__code__
                    ):  # it would sleep on, for ever if what it waits for was stopped, too
                        with contextlib.suppress(KeyError, RuntimeError):
                            f.f_locals["waiter"].release()
                    return
            time.sleep(0.001)

    def remove(self, ident: int) -> None:
        with self.lock:
            self.targets.pop(ident, None)
            if self.on and not self.targets:
                sys.monitoring.set_events(self.TOOL, 0)
                self.on = False

    def _aim(self, ident: int, target: tuple[Callable[[], bool], bool]) -> None:
        mon = getattr(sys, "monitoring", None)
        with self.lock:
            if not target[0]():
                return
            self.targets[ident] = target
            if mon and not self.on:
                if mon.get_tool(self.TOOL) is None:
                    mon.use_tool_id(self.TOOL, "lane")
                mon.register_callback(self.TOOL, mon.events.LINE, self._line)
                mon.set_events(self.TOOL, mon.events.LINE)
                self.on = True
        if not mon:
            threading.Thread(target=self._press, args=(ident, target), daemon=True).start()

    def _spared(self, code: CodeType) -> bool:
        f = code.co_filename
        if code.co_name in ("policy", "describe"):  # of attention.py; the loop waits for them
            return False
        return (
            f in self.SPARED or f.startswith(HERE + "core/") or "/IPython/core/" in f or f.endswith(self.ENDS)
        )

    def _free(self, ident: int) -> bool:
        """Is the thread outside the code that must not be hit? Waiting may be interrupted anywhere."""
        f = sys._current_frames().get(ident)
        if f is None or f.f_code.co_name == "wait":
            return f is not None
        return (
            not self._spared(f.f_code)
            if hasattr(sys, "monitoring")
            else f.f_code.co_filename != threading.__file__
        )

    def _line(self, code: CodeType, line: int) -> None:
        me = threading.get_ident()
        active, again = self.targets.get(me) or (None, False)
        if active and not self._spared(code) and line not in _withs(code) and active():
            if not again:
                self.targets.pop(me, None)
            raise Stop

    def _press(self, ident: int, target: tuple[Callable[[], bool], bool]) -> None:
        """For Python 3.10 and 3.11."""
        while True:
            with self.lock:
                if self.targets.get(ident) is not target or not target[0]():
                    return
                if self._free(ident):
                    interrupt(ident, _Pressing if target[1] else Stop)
                    if not target[1]:
                        return
            time.sleep(0.02 if target[1] else 0.001)


class _Pressing(Stop):
    """Made in the thread that it hits, where it traces the code that catches it, to hit that as well."""

    def __init__(self) -> None:
        def trace(frame: FrameType, event: str, arg: object) -> Callable[..., Any]:
            if (
                event == "line"
                and not force._spared(frame.f_code)
                and frame.f_lineno not in _withs(frame.f_code)
            ):
                raise Stop  # this ends the tracing
            return trace

        sys._getframe(1).f_trace = trace
        sys.settrace(trace)


force = Forcer()


class Guard:
    """Runs code that another thread may stop."""

    def __init__(self) -> None:
        self.ident, self.active, self.tries = threading.get_ident(), False, 0

    def run(self, fn: Callable[[], Any]) -> tuple[Any, BaseException | None]:
        """(value, error) of fn(). When this returns, no Stop can hit the thread any more."""
        self.ident, value, error, begun = threading.get_ident(), None, None, False
        while True:
            try:
                if not begun:
                    begun = self.active = True
                    value = fn()
                self.active = False
                interrupt(self.ident, None)
                force.remove(self.ident)
                interrupt(self.ident, None)
                if self.tries > 3 and not hasattr(sys, "monitoring"):
                    sys.settrace(None)
                return value, error
            except BaseException as e:
                error = error or e

    def press(self) -> None:
        """Stop the code; call it again, with pauses, for code that does not end."""
        self.tries += self.active
        how = {1: force.once, 2: force.interrupt, 3: force.interrupt, 4: force.add}.get(self.tries)
        if how and self.active:
            how(self.ident, lambda: self.active)


def aside(fn: Callable[[], Any], late: threading.Event | None = None) -> Any:
    """fn() on a thread of its own, so that a Stop ends the waiting for it also while it sits in one long call. Then it and its processes are ended, too.
    So they are when the event `late` comes, with a TimeoutError."""
    guard, done, out = Guard(), threading.Event(), []

    def work() -> None:
        out.extend(guard.run(fn))
        done.set()

    def end() -> None:
        for _ in range(4):
            pids = procs.below(thread.native_id, False)  # before, as a thread that has ended names none
            force.interrupt(thread.ident, lambda: guard.active)  # ty: ignore[invalid-argument-type]
            for pid in {*pids, *procs.below(thread.native_id, False)}:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGTERM)
            if done.wait(0.3):
                return

    thread = threading.Thread(target=work, daemon=True, name=threading.current_thread().name)
    try:
        thread.start()
        while not done.wait(0.05):
            if late and late.is_set():
                raise TimeoutError("it does not end")
    except BaseException:
        threading.Thread(target=end, daemon=True).start()
        raise
    value, error = out
    if error is not None:
        raise error
    return value


class Patient:
    """`with loop.patient(tell):` calls tell(thread) once if what this thread does in there takes longer than somebody should wait without a word.
    The time in which it waits for an answer of the user does not count. If tell() returns False it is asked again. It never runs after the end."""

    def __init__(self, loop: Loop, tell: Callable[[threading.Thread], object], seconds: float) -> None:
        self.loop, self.tell, self.seconds, self.thread = loop, tell, seconds, threading.current_thread()

    def __enter__(self) -> None:
        self.since = time.monotonic()
        with self.loop.telling:
            self.loop.waits.append(self)

    def __exit__(self, *error: object) -> None:
        with self.loop.telling:
            self.loop.waits.remove(self)

    def look(self) -> None:
        now = time.monotonic()
        if getattr(self.thread, "lane_asks", False):
            self.since = now
        elif now - self.since > self.seconds:
            with self.loop.telling:
                if self in self.loop.waits and self.thread.is_alive():  # a Stop can hit __exit__()
                    self.seconds = 1 if self.tell(self.thread) is False else math.inf
                    self.since = now


class Log(list):
    """The last events."""

    def append(self, event: Event) -> None:
        super().append(event)
        del self[:-2000]


class Loop:
    """Events and timers, and what runs when they come. Each function runs on a thread of its own.

    Attributes, besides those in kit.py:
        .emit(event: str, **fields: object)  # an event of your own
        .retry()  # runs again what failed
        .rules, .timers, .pending, .failed, .log: list  # can be changed: loop.timers.drop(lambda t: t["do"] is look)

    Events: job.exit agent.done user message tool.done turn.start turn.end compact.done, "*" for all; .log has their fields

    Examples:
        loop.on("turn.end", lambda e: bash("ruff check --fix src"))
        loop.on("agent.done", lambda e: wake(f"{e.agent}: {e.report}"), status="failed")
    """

    # change the lists; new ones in their place would be deaf
    rules = property(lambda self: self._rules)
    timers = property(lambda self: self._timers)

    def __init__(self, live: Live) -> None:
        self.live = live
        self.pending: collections.deque[Event] = collections.deque()
        self._rules, self._timers = Registry(live), Registry(live)
        self.log = Log()
        self.failed: list[dict[str, Any]] = []  # {"event", "rule", "error"}
        # (when, whose, what) of timers that are through
        self.rang: collections.deque[tuple[float, str | None, str]] = collections.deque(maxlen=100)
        self.limit = 2.0  # seconds that what runs on the loop itself may take: `where` and `after`. Handlers have threads
        self.patience = 10.0  # seconds after which you and the user hear of code that others wait for
        self.waits: list[Patient] = []
        self.telling = threading.RLock()  # see Patient
        self.report = lambda text, wake=False: None  # how failures reach the agent
        # tells that a handler does not end
        self.slow: Callable[[Entry, threading.Thread], object] = lambda rule, thread: None
        # runs once all rules were given an event (attention)
        self.after: Callable[[Event], object] = lambda event: None
        self.ran = lambda rule: None  # runs on the thread of a handler when it has ended (failed commands)
        # .rule: the rule whose handler runs on this thread, .event: what it got
        self.local = threading.local()
        self.last: dict[str, Any] = {"on": "attention", "do": None, "off": False}
        self.ids, self.lock = itertools.count(1), threading.RLock()
        self.now: tuple[float, Guard] | None = None  # since when what runs on the loop itself does
        self.thread: threading.Thread | None = None
        self.cv = threading.Condition(self.lock)

    def patient(self, tell: Callable[[threading.Thread], object], seconds: float | None = None) -> Patient:
        return Patient(self, tell, seconds or self.patience)

    # -- events ------------------------------------------------------------------------------------
    def emit(
        self,
        _event: str,
        _rule: Entry | None = None,
        _job: Any = None,
        _id: str | None = None,
        _of: str | None = None,
        **kw: Any,
    ) -> Event:
        """Put an event on the loop; handlers registered with on(...) get it."""
        e, by = Event(id=next(self.ids), on=_event, at=time.time(), **kw), getattr(self.local, "rule", None)
        # a handler for "*" does not hear of its own events either; one for "step" that emits "step" means it
        e._rule, e._job = _rule or (by if by and by.get("on") != _event else None), _job
        e._id, e._of = _id, _of
        e._rules = self.rules.now() if self.live.change else None
        with self.lock:
            self.pending.append(e)
            self.cv.notify()
        return e

    def on(
        self,
        pattern: str,
        do: Callable[..., object],
        where: Callable[..., object] | None = None,
        _of: str | None = None,
        **match: object,
    ) -> Entry:
        """Register `do` for events whose name matches `pattern` (wildcards allowed) and whose fields are those in `match`."""
        if not isinstance(pattern, str) or not callable(do):
            raise TypeError(
                f"it takes the name of an event and a function, not {_short(pattern)} and {_short(do)}"
            )
        rule = Entry(
            on=pattern,
            do=do,
            where=where,
            match=match,
            key=((pattern, match, _of), identity(do)),
            of=_of,
            off=False,
            hits=0,
            table=self.rules,
        )
        rule["close"] = lambda: self.halt(rule)
        with self.rules.lock:  # no event sees both or none
            self.rules.add(rule)
            self.rules.drop(lambda r: replaces(rule, r))
        return rule

    def timer(self, seconds: float, do: Callable[..., object], repeat: bool = False) -> Entry:
        if not callable(do):
            raise TypeError(f"it takes seconds and a function, not {_short(do)}")
        seconds = max(0, float(seconds))
        t = Entry(
            at=time.time() + seconds,
            every=max(0.01, seconds) if repeat else None,
            do=do,
            off=False,
            table=self.timers,
            close=lambda: self.halt(t),
        )
        t["key"] = ("timer", identity(do)) if repeat else None
        self.timers.drop(lambda x: replaces(t, x))
        self.timers.add(t)
        by = getattr(self.local, "rule", None) or {}
        if "src" in by and t["src"][0] is None:  # a timer that sets itself again goes on being of its file
            t["src"] = by["src"] if "at" in by else (by["src"][0], "a handler")
        with self.lock:
            self.cv.notify()
        return t

    # -- running -------------------------------------------------------------------------------------
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="lane-loop", daemon=True)
        self.thread.start()
        threading.Thread(target=self._watch, name="lane-watch", daemon=True).start()

    def _next(self) -> tuple[Event | None, Entry | None]:
        """Wait for the next event or due timer."""
        with self.cv:
            while True:
                if self.pending:
                    return self.pending.popleft(), None
                now = time.time()
                t = min(
                    (t for t in list(self.timers) if "at" in t and not t.get("off") and not t.get("fired")),
                    key=lambda t: t["at"],
                    default=None,
                )
                if t and t["at"] <= now:
                    if t.get("every"):
                        t["at"] = max(t["at"] + t["every"], now + 0.01)
                    else:
                        t["fired"] = True  # it is taken out of the list when its function has ended
                    return None, t
                self.cv.wait(min(1, t["at"] - now) if t else 1)  # not longer: the list may be changed by hand

    def _run(self) -> None:
        while True:
            try:
                event, timer = self._next()
                if timer:
                    if timer.get("busy"):  # the last run still works
                        timer["missed"] = True
                    else:
                        self.queue(
                            timer,
                            Event(id=next(self.ids), on="timer", at=time.time()),
                        )
                else:
                    self.handle(event)  # ty: ignore[invalid-argument-type]
            except Stop:
                pass  # a stop that arrived just after its handler had ended
            except Exception as e:  # the loop itself must go on
                with contextlib.suppress(Exception):
                    self.report(f"event loop: {type(e).__name__}: {e}")

    def handle(self, event: Event) -> None:
        self.log.append(event)
        for rule in event._rules or list(self.rules):
            try:
                if (
                    not rule.get("off")
                    and rule is not event._rule
                    and rule.get("of") == event._of
                    and fnmatch.fnmatchcase(event["on"], rule["on"])
                    and self._fits(rule, event)
                ):
                    rule["hits"] = rule.get("hits", 0) + 1
                    self.queue(rule, event)
            except Exception as e:  # it was put there by hand
                self.report(f"event loop: {type(e).__name__}: {e}, with the rule {_short(rule)}")
        self.last["do"] = self.after
        try:
            if event._of is None:  # what happens in another agent is only for who asked for it
                self._call(self.last, event)
        finally:
            event._given = True

    def _fits(self, rule: dict[str, Any], event: Event) -> object:
        return all(event.get(k) == v for k, v in rule.get("match", {}).items()) and (
            not rule.get("where") or self._call(rule, event, rule["where"])
        )

    def at_work(self, event: Event) -> bool:
        """Has a rule still to get this event, or does its handler still work on it?"""
        return not event._given or any(
            event is x for r in list(self.rules) for x in (r.get("now"), *r.get("todo", ()))
        )

    def queue(self, rule: dict[str, Any], event: Event | str) -> None:
        """Run the handler of a rule beside the loop: one run at a time and in order, on a thread that lives while there
        is work. So a handler may take its time, and different rules do not wait for each other."""
        with self.lock:
            if new := rule.get("gone"):  # dropped or defined again meanwhile, see halt()
                return None if new is True else self.queue(new, event)
            rule.setdefault("todo", collections.deque()).append(event)
            if not rule.get("busy"):
                threading.Thread(target=self._work, args=(rule,), name="lane-handler", daemon=True).start()
                rule["busy"] = True

    def _work(self, rule: Entry) -> None:
        self.local.rule = rule
        while True:
            with self.lock:
                if not rule["todo"]:
                    rule["busy"] = rule["now"] = None
                    break
                event = self.local.event = rule["now"] = rule["todo"].popleft()
                rule["missed"] = False
            try:
                with self.patient(lambda thread: self.slow(rule, thread)):
                    self._call(rule, event)
                self.ran(rule)
            except BaseException as e:  # a thread that ended here would leave the rule busy for ever
                with contextlib.suppress(Exception):
                    self.report(f"event loop: {type(e).__name__}: {e}")
        if rule.get("fired"):
            self.timers.take(lambda t: t is rule)
            self.rang.append((time.time(), rule["src"][0], f"timer → {name_of(rule['do'])}"))

    def halt(self, rule: dict[str, Any]) -> None:
        """The rule is gone: stop its handler, unless that is what removes it. What waits for it goes to its new version, if there is one."""
        new = next((r for r in list(self.rules) if replaces(r, rule)), None)
        with self.lock:
            rule["gone"] = new or True
            todo, rule["todo"] = rule.get("todo", ()), collections.deque()
            for event in todo if new else ():
                self.queue(new, event)  # ty: ignore[invalid-argument-type]
        if rule.get("busy") and getattr(self.local, "rule", None) is not rule:
            threading.Thread(target=self._press, args=(rule,), name="lane-halt", daemon=True).start()

    def _press(self, rule: dict[str, Any]) -> None:
        for _ in range(4):
            if "guard" in rule:
                rule["guard"].press()
            time.sleep(0.3)

    def _call(self, rule: dict[str, Any], event: Event | str, fn: Callable[..., object] | None = None) -> Any:
        """Run the function of a rule, or `fn`, its `where`, so that it can be stopped."""
        do, guard, here = fn or rule["do"], Guard(), threading.current_thread() is self.thread
        if here:
            self.now = (time.monotonic(), guard)  # _watch() stops it if it takes too long
        else:
            rule["guard"] = guard

        def run() -> Any:
            value = do(event) if _wants_event(do) else do()
            return asyncio.run(awaited(value)) if inspect.iscoroutine(value) else value

        value, e = guard.run(run)
        if here:
            self.now = None
        if e is not None:
            self._failure(rule, event, e, here)
        elif not fn:  # it works again
            rule.get("told", set()).discard(_kind(event))
        return value

    def _failure(self, rule: dict[str, Any], event: Event | str, e: BaseException, here: bool) -> None:
        """Keep it for retry(). The agent is told once per kind of event, until the function works again."""
        stopped, gone, kind = isinstance(e, Stop), rule.get("gone"), _kind(event)
        if stopped and gone is True:  # that was the wish
            return
        let_go(e)
        self.failed.append({"event": event, "rule": rule, "error": e})
        del self.failed[:-50]
        why, then = _where(e), "Fix it, then loop.retry()"
        if stopped and here:
            why = f"stopped after {self.limit:g}s"
            if rule is not self.last:
                rule["off"], why = True, f"{why} and switched off"
        elif stopped:
            why = "stopped, as it was defined again" if gone else "stopped"
        if gone:
            then = "loop.retry() runs it again"
        if kind in rule.setdefault("told", set()):
            return
        rule["told"].add(kind)
        name = rule.get("on") or "timer"
        what = (
            f"handler {name_of(rule['do'])} for {name!r}"
            if rule is not self.last
            else "policy(e) or describe(e) of attention.py"
        )
        # an agent at rest would wait for ever for what a handler was to tell it; but a failure at its own steps must not cause new ones
        own = (kind.startswith(("turn.", "tool.", "ui.")) or kind == "user") and not rule.get("of")
        self.report(f"{what} failed: {why}. {then}", wake=not own)

    def _watch(self) -> None:
        while True:
            time.sleep(0.05)
            now = self.now
            if now and time.monotonic() - now[0] > self.limit:
                now[1].press()
            for x in list(self.waits):
                with contextlib.suppress(Exception):
                    x.look()

    # -- repair ----------------------------------------------------------------------------------------
    def retry(self) -> str:
        """Run failed events again, each only through the handler that failed."""
        # a timer once
        todo = {id(f["rule"] if f["rule"].get("at") else f): f for f in self.failed}
        self.failed[:] = []
        for f in todo.values():
            f["rule"]["off"], f["rule"]["told"] = False, set()
            rule = next((r for r in [*self.rules, *self.timers] if replaces(r, f["rule"])), f["rule"])
            if self._fits(rule, f["event"]):
                self._call(rule, f["event"])
        return f"{len(todo)} retried, {len(self.failed)} failed again"

    def __repr__(self) -> str:
        n = lambda x, w: f"{len(x)} {w}"
        head = ", ".join(
            [
                n(self.pending, "pending"),
                n(self.rules, "rules"),
                n(self.timers, "timers"),
                n(self.failed, "failed"),
            ]
        )
        rows = [f"  {Entry(x)!r}" for x in [*self.rules, *self.timers]]
        rows += [f"  FAILED {f['event']} {_where(f['error'])}" for f in self.failed]
        return "\n".join([f"loop: {head}", *rows])


def _kind(event: Event | str) -> str:
    return event["on"] if isinstance(event, Event) else "line"  # of a job's output, see on_line()


def let_go(e: BaseException | None) -> None:
    """An error that is kept no longer keeps the values of the functions that it came through, such as a model on the GPU."""
    todo, seen = [e], set()
    while todo:
        if isinstance(e := todo.pop(), BaseException) and id(e) not in seen:
            seen.add(id(e))
            traceback.clear_frames(e.__traceback__)
            inside: Any = getattr(e, "exceptions", ()) if hasattr(e, "derive") else ()  # of a group
            todo += [e.__cause__, e.__context__, *inside]


def name_of(f: object) -> str:
    return getattr(f, "lane_label", None) or getattr(f, "__qualname__", None) or repr(f)


def _where(e: BaseException) -> str:
    tb, last = e.__traceback__, None
    while tb:
        if not tb.tb_frame.f_code.co_filename.startswith(HERE + "core"):
            last = tb
        tb = tb.tb_next
    file = last.tb_frame.f_code.co_filename if last else ""
    at = f" at {'cell' if file.startswith('<ipython') else file}:{last.tb_lineno}" if last else ""
    return f"{type(e).__name__}: {e}{at}"


async def awaited(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run it in a loop that wakes up now and then: a Stop can only hit code that does something."""
    task = asyncio.ensure_future(coro)
    while not task.done():
        await asyncio.wait([task], timeout=0.2)
    return task.result()


def signature(fn: Callable[..., object]) -> inspect.Signature:
    """inspect.signature(), also where a type is named that is not there, such as one imported under `if TYPE_CHECKING:`."""
    if sys.version_info < (3, 14):
        return inspect.signature(fn)
    from annotationlib import Format

    return inspect.signature(fn, annotation_format=Format.FORWARDREF)


def _wants_event(fn: Callable[..., object]) -> bool:
    """Has it a place for the event? The n of `lambda n=n: …` is none."""
    try:
        p = next(iter(signature(fn).parameters.values()), None)
    except (TypeError, ValueError):
        return True
    return (
        p is not None
        and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        and (p.default is p.empty or p.default is None)
    )


def identity(f: object) -> tuple[str, str, int] | None:
    """What a function is known by when its cell or file runs again: module, name, and the object of a method. A lambda has
    none, nor what was made inside another function: each of them is a new one."""
    name, owner = getattr(f, "__qualname__", None) or repr(f), getattr(f, "__self__", None)
    return None if "<" in name and owner is None else (getattr(f, "__module__", ""), name, id(owner))


def replaces(new: Mapping[str, Any], old: Mapping[str, Any]) -> bool:
    """Is `old`, a rule, timer or hook, an earlier version of `new`: from the same cell or file, or moved from a cell to a file as it was?"""
    (when, who), (when_old, who_old) = new.get("key") or (None, None), old.get("key") or (None, None)
    if new is old or not who or not who_old or when != when_old or who[1:] != who_old[1:]:
        return False
    return who[0] == who_old[0] or who_old[0] == "__main__" and _does(new["do"]) == _does(old["do"])


def _does(f: Any) -> object:
    """What a function does, wherever it stands."""
    c = f if inspect.iscode(f) else getattr(inspect.unwrap(f), "__code__", None)
    return (c.co_code, c.co_names, [_does(x) if inspect.iscode(x) else x for x in c.co_consts]) if c else f
