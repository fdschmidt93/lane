"""What reaches you, and when. Change `policy` to change your own scheduling."""

from __future__ import annotations

import fnmatch
import inspect
import itertools
import json
import sys
import threading
import time
import traceback
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from lane.core import past
from lane.core.loop import Entry, Event, name_of

from . import agents, state

if TYPE_CHECKING:
    from .jobs import Job

# a text waiting to be seen: {"text", "wake", "about", "seen", "later", "team"}; those of the user have "seen" and "block",
# those about an agent "earlier" once it has new work. "id": what lane keeps it by until it is in your conversation; "own": it has that from here
Waiting = dict[str, Any]
inbox: list[Waiting] = []
lock = threading.RLock()
cv = threading.Condition(lock)
held: list[Event] = []  # ends of jobs whose cell may be about to wait for them, see _early()
_ids = itertools.count(1)
LONG = 2000  # characters of a report or of an output; the rest is where the text says


def put(
    text: str,
    wake: bool = False,
    about: Job | agents.Agent | str | None = None,
    seen: Callable[[str], object] | None = None,
    later: bool = False,
    team: str | None = None,
    said: str | None = None,
    block: str | None = None,
    id: str | None = None,
) -> None:
    """`about`: the job or agent itself, see drop(); `seen(state)` is called when the text reaches you; `later`: not before your
    next turn; `team`: see release(); `said`: what of the text are the user's own words, if not all; `block`: their id on the screen;
    `id`: that of a text which an earlier process had not read, or which is from lane."""
    from .turn import engine

    text = str(text)  # anything else would stop all that waits
    with lock:
        cause = getattr(state.loop.local, "event", None)
        # a rule that goes on after each turn is stopped with it
        ends = getattr(cause, "on", None) == "turn.end" and cause.get("stopped")
        wake = wake and not (about and (engine["halted"] or ends))
        # not for messages: two may be equal
        same = not id and next((x for x in inbox if about and (x["text"], x["about"]) == (text, about)), None)
        if same:  # a timer that came round again before you looked
            if wake and not same["wake"]:
                same["wake"] = True
                _keep(same)
        else:
            own = not (id or block or _again(about))
            inbox.append(
                {
                    "text": text,
                    "wake": wake,
                    "about": about,
                    "seen": seen,
                    "later": later,
                    "team": team,
                    "said": said or text,
                    "block": block,
                    "id": f"{state.id}-{state.run}-n{next(_ids)}" if own else id,
                    "own": own,
                }
            )
            _keep(inbox[-1])
        cv.notify_all()


def _again(about: Job | agents.Agent | str | None) -> bool:
    """Does a new process hear this anyway? What a process says of itself the next one says, too."""
    return about is None or isinstance(about, str) and about.startswith(("process(", "plugin(", "load("))


def _keep(x: Waiting) -> None:
    """lane keeps what waits here until it is in your conversation, see turn.add(), or forget() is called: a new process gets it again."""
    if x["own"]:
        state.send(
            "news",
            id=x["id"],
            text=x["text"],
            wake=x["wake"],
            later=x["later"],
            about=x["about"] if isinstance(x["about"], str) else "job",
        )


def forget(test: Callable[[Waiting], object], held: bool = False) -> list[Waiting]:
    """Take out what passes the test: nobody has to read it any more. held: somebody else says so to lane, later."""
    with lock:
        gone, inbox[:] = [x for x in inbox if test(x)], [x for x in inbox if not test(x)]
        if ids := [x["id"] for x in gone if x.get("id") and not held]:
            state.send("forget", ids=ids)
    return gone


def calm(test: Callable[[Waiting], object]) -> None:
    """What passes the test starts no turn, but waits for your next one."""
    with lock:
        for x in inbox:
            if x["wake"] and test(x):
                x["wake"] = False
                _keep(x)


def waking() -> bool:
    """Does something wait that gives you a turn?"""
    return any(x["wake"] for x in list(inbox))


def rouse() -> None:
    """The messages of the user that are here give you a turn now."""
    with lock:
        for x in inbox:
            x["wake"] = x["wake"] or bool(x["block"])
        cv.notify_all()


def asked() -> bool:
    """Has another agent written something that you have not seen?"""
    return any(x["wake"] and not x["about"] and not x["seen"] for x in list(inbox))


def speaker() -> Entry | str:
    """The rule or timer whose function calls this, or "you"."""
    return getattr(state.loop.local, "rule", None) or "you"


def wake(text: str) -> None:
    """Send yourself a message: with your next step, or as a new turn. After think() it starts the turn that has the new level."""
    from . import turn

    plan = turn.engine["chosen"] is speaker()  # not what a timer says in the meantime
    # else it would look like words of the user
    put(f"[wake()] {text}", wake=True, about="think()" if plan else "wake()", later=plan)


def hold(text: str) -> None:
    """Show yourself this text with the next step, without causing a turn."""
    put(text, about="hold()")


def once(entry: dict[str, Any], text: str | None) -> None:
    """The same for a hook, renderer or rule that has something to report, unless that is what it said the last time."""
    if text and text != entry.get("said"):
        hold(text)
    entry["said"] = text


state.hold = hold


def place(
    do: Callable[..., Any] | str | None,
    error: BaseException | None = None,
    thread: threading.Thread | None = None,
) -> str:
    """ " at file:line": where in a function, or in a file, the error came from or the thread is, else where the function begins.
    None: in whatever file of a plugin, a library or the project."""
    code = None if isinstance(do, str) else getattr(inspect.unwrap(do), "__code__", None)  # ty: ignore[invalid-argument-type]
    file, line = (
        (code.co_filename, code.co_firstlineno) if code else (do if isinstance(do, str) else None, None)
    )
    calls = [(f.f_code.co_filename, n) for f, n in traceback.walk_tb(error and error.__traceback__)][::-1]  # ty: ignore[invalid-argument-type]
    if frame := thread and sys._current_frames().get(thread.ident):
        calls = [(f.f_code.co_filename, n) for f, n in traceback.walk_stack(frame)]  # ty: ignore[invalid-argument-type]
    if do is None:  # in what lane follows, but not lane's own
        file = next(
            (
                f
                for f, _ in calls
                for name, unit in list(state.live.units.items())
                if f == unit.path and not name.startswith("lane.")
            ),
            None,
        )
    line = next((n for f, n in calls if f == file), line)
    return (
        ""
        if file is None
        else f" at {'cell' if file.startswith('<ipython') else min(state.rel(file), file, key=len)}"
        + (f":{line}" if line else "")
    )


def late(
    entry: dict[str, Any],
    what: str,
    do: Callable[..., Any] | str | None,
    thread: threading.Thread,
    waits: str,
) -> None:
    """Something does not end, and others wait for it: the user hears it now, and you with the next step."""
    from .display import notice

    text = f"{what} is still at work after {state.loop.patience:g}s{place(do, thread=thread)}; {waits}"
    notice(text)
    once(entry, f"[{text}]")


def slow(rule: Entry, thread: threading.Thread) -> bool:
    """The same for a handler or timer, once, if something came meanwhile that it is to run for."""
    if not (rule.get("todo") or rule.get("missed")):
        return False
    if not rule.get("slow"):
        rule["slow"] = True
        late(
            rule,
            f"the handler {name_of(rule['do'])} for {rule.get('on') or 'a timer'!r}",
            rule["do"],
            thread,
            "what has come since waits for it",
        )
    return True


def drop(about: Job | agents.Agent | str, held: bool = False) -> None:
    """Forget what is waiting about a job or agent, because you have just looked at it yourself."""
    # the types, as a job equals its name, which may be a word, too
    forget(lambda x: type(x["about"]) is type(about) and x["about"] == about and not x.get("earlier"), held)


def earlier(a: agents.Agent) -> None:
    """An agent gets new work: what waits about it is not what you will look at next."""
    with lock:
        for x in inbox:
            if x["about"] is a:
                x["earlier"] = True


def fetch(later: bool = False) -> list[Waiting]:
    """Everything waiting, for turn.told(); what was meant for later only if you say so."""
    from . import cells
    from .turn import engine

    cells.late()
    with lock:
        engine["now"].clear()
        items = [x for x in inbox if later or not x["later"]]
        inbox[:] = [x for x in inbox if x["later"] and not later]
    back, ids = (), [x["block"] for x in items if x.get("block")]
    try:
        # from now on the user cannot take them back; what they have is gone
        back = state.call("read", ids=ids)["back"] if ids else ()
    except RuntimeError:  # a stop has ended this request, too: what you have is read all the same
        pass
    except BaseException:  # you are being stopped
        with lock:
            inbox[:0] = items
        calm(lambda x: any(x is y for y in items))  # the turn that is stopped is the one for these
        raise
    return [x for x in items if not x.get("block") or x["block"] not in back]


def settle() -> None:
    """Jobs that have ended during a call are told with its result, not one step later: a moment for the loop, which tells of them."""
    from .jobs import jobs

    end = time.monotonic() + 0.5
    news = lambda j: j.backgrounded and not (j.running or j.quiet or j.told) and time.time() - j.ended < 1
    while (any(map(news, jobs)) or not all(map(_early, list(held)))) and time.monotonic() < end:
        time.sleep(0.005)


def release(quiet: bool = False) -> None:
    """Agents started in one turn are a team: the first reports only wait, and wake you when none of the team works any more. quiet: unless the
    user has stopped the last of them."""
    from .turn import engine

    with lock:
        # told: its report is here
        busy = {a.turn for a in agents.agents if a.running and a.status != "paused" or not a.told}
        for x in inbox:
            if x.get("team") is not None and x["team"] not in busy:
                x["wake"], x["team"] = not (quiet or engine["halted"]), None
                cv.notify_all()


def withdraw() -> None:
    """The user takes back what you have not seen yet."""
    from .turn import engine

    with lock:
        engine["now"].clear()
        items = forget(lambda x: x["seen"])
    for x in items:
        x["seen"]("withdrawn")


def _job(e: Event) -> Job | None:
    from .jobs import jobs

    return e._job or jobs.get(e.get("job"))


def policy(e: Event) -> str | None:
    """Decide what an event does: "wake" (gives you a turn), "hold" (shown with your next step), "team" (waits
    for the other agents that you started in the same turn) or None."""
    from . import turn

    kind = e["on"]
    if kind == "message":
        return "wake"
    if kind == "job.exit":
        job = _job(e)
        known = job is None or job.running or job.quiet or not job.backgrounded
        return None if known else "wake"
    if kind == "agent.done":
        a = agents.agents.mine(e["agent"])
        if a and a.quiet and not a.running:  # else it has new work, and this is what it said before
            return None
        if e.get("by_user"):
            return "hold"
        if a and e["status"] == "done":
            return "team"
        # another turn may fail, too: one for all of them, not for each
        return "team" if a and turn.engine.get("failed") else "wake"
    return None


def describe(e: Event | dict[str, Any]) -> str:
    """The one short text you see for an event."""
    if e["on"] == "message":
        return past.heard(e.get("sender", "?"), e.get("text", ""), e.get("question"))
    if e["on"] == "job.exit":
        return _ended(_job(e))  # ty: ignore[invalid-argument-type]
    if e["on"] == "agent.done":
        report, status = _report(e), e.get("status", "done")
        return (
            f"[agent {e['agent']} {status}]\n{report}"
            if report
            else f"[agent {e['agent']} {status}{', without an answer' if status == 'done' else ''}]"
        )
    return repr(e)


def _ended(job: Job) -> str:
    """How a job ended, and what you have not seen of its output."""
    from . import turn

    how = (
        "finished"
        if not job.how
        else f"was {job.how}"
        if job.how.startswith("stopped")
        else f"ended with {job.how}"
    )
    texts = [
        turn.view(job.fresh(), job, LONG).rstrip("\n"),
        turn.view(job.shown, None, LONG) if job.shown else "",
    ]
    return "\n".join([f"[{job.kind} {job.name} {how}]", *(x for x in texts if x.strip())])


def _report(e: Event | dict[str, Any]) -> str:
    """The report of an agent. Of a long one the beginning and the end, or what a value for returns= consists of: half of that is of no use."""
    from .turn import view

    report, a, where = (
        (e.get("report") or "").strip(),
        agents.agents.mine(e["agent"]),
        f"me.agents[{e['agent']!r}].report",
    )
    if len(report) > LONG and e.get("status", "done") == "done" and a and a._value is not None:
        return f"[{consists(json.loads(a._value))}: {where}]"
    return view(report, None, LONG, f"; all of it: {where}")


def consists(x: object) -> str:
    """What a value from JSON is made of, in a few words."""
    if isinstance(x, list):
        keys = list(dict.fromkeys(k for y in x if isinstance(y, dict) for k in y))
        return f"{len(x)} {'rows with ' + ', '.join(keys) if 0 < len(keys) <= 20 else 'values'}"
    if isinstance(x, dict) and len(x) > 20:
        return f"{len(x)} entries"
    if isinstance(x, dict):
        return "; ".join(f"{k}: {consists(v)}" for k, v in x.items())
    return repr(x) if len(repr(x)) <= 80 else f"{len(str(x))} characters"


def _early(e: Event) -> bool:
    """May the cell or function that started the job still wait for it? In the background only one that has used wait(), and you hear of a failure at once."""
    job = _job(e) if e["on"] == "job.exit" else None
    by = job.starter if job else None
    # one that was stopped may hang on
    return bool(
        by and by.running and (by.waits and not job.how or not by.backgrounded) and not by.guard.tries
    )


def _plain(v: object) -> object:
    """As another process can have it."""
    try:
        return json.loads(json.dumps(v, default=str, skipkeys=True))
    except (ValueError, RecursionError):
        return str(v)


def after(e: Event) -> None:
    """Runs after all handlers were given an event."""
    if any(fnmatch.fnmatchcase(e["on"], x) for x in state.followed):
        fields = {k: _plain(v) for k, v in e.items() if k not in ("id", "on", "at")}
        state.send("event", event=e["on"], fields=fields)
    failed: BaseException | None = None
    with lock:  # so that drop() of something you look at just now comes before or after all of this
        events, held[:] = [*held, e], []
        for x in events:
            if _early(x):
                held.append(x)
            else:
                failed = _deliver(x) or failed
    release(quiet=e["on"] == "agent.done" and e.get("status") == "stopped" and e.get("by_user", False))
    if failed:
        raise failed


def _deliver(e: Event) -> BaseException | None:
    """Do what policy(e) says. If it or describe(e) fails, you still hear of the event; returns the error."""
    failed, team, job, a = None, None, e._job, agents.agents.mine(e.get("agent"))
    if e["on"] == "agent.done" and not a:  # it has another parent by now, which gets the report
        return None
    if job:
        # what runs now, so that a new process does not say that this one has ended with the old one
        state.send("pong")
    try:
        todo = policy(e)
        text = describe(e) if todo else ""
        if not isinstance(text, str):
            raise TypeError(f"describe(e) returned a {type(text).__name__}, not a text")
        team = a.turn if todo == "team" else None
    except BaseException as error:
        failed, todo = error, "wake" if e["on"] in ("job.exit", "agent.done", "message") else None
        text = "\n".join(f"{k}: {v}" for k, v in e.items())
    if todo:
        about = job or a or (None if e["on"] == "message" else e["on"])
        # what ended while lane was gone is read with the next message, as all that came then
        put(text, wake=todo == "wake" and not (job and job.away or e._calm), about=about, team=team, id=e._id)
        if a and a.running:  # you gave it new work before this came
            earlier(a)
    elif e._id and not (a and a.quiet):  # else whoever waits for it says so, see Job.finish()
        state.send("forget", ids=[e._id])
    if who := job or a:
        who.told = True
    from .jobs import jobs

    # see jobs.adopt()
    if job and job.kind == "shell" and not any(j.running and job in j.had for j in jobs):
        job.path.with_suffix(".vars").unlink(missing_ok=True)
    return failed


state.loop.after = lambda e: after(e)
state.loop.slow = lambda rule, thread: slow(rule, thread)
state.loop.report = lambda text, wake=False: put(f"[{text}]", wake=wake, about="loop")
