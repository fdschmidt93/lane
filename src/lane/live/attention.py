"""What reaches you, and when. Change `policy` to change your own scheduling."""
import inspect
import itertools
import sys
import threading
import time
import traceback

from lane.core.loop import name_of

from . import agents, state

inbox = []  # texts waiting to be seen: {"text", "wake", "about", "seen", "later", "team"}; those of the user have "seen" and "block",
# those about an agent "earlier" once it has new work, those that nobody else keeps an "id", see _keep()
lock = threading.RLock()
cv = threading.Condition(lock)
held = []  # ends of jobs whose cell may be about to wait for them, see _early()
_ids = itertools.count(1)


def put(text, wake=False, about=None, seen=None, later=False, team=None, said=None, block=None):
    """`about` names the job or agent, see drop(); `seen(state)` is called when the text reaches you; `later`: not before your
    next turn; `team`: see release(); `said`: what of the text are the user's own words, if not all; `block`: their id on the screen."""
    from .turn import engine

    text = str(text)  # anything else would stop all that waits
    with lock:
        cause = getattr(state.loop.local, "event", None)
        ends = getattr(cause, "on", None) == "turn.end" and cause.get("stopped")  # a rule that goes on after each turn is stopped with it
        wake = wake and not (about and (engine["halted"] or ends))
        same = next((x for x in inbox if about and (x["text"], x["about"]) == (text, about)), None)  # not for messages: two may be equal
        if same:  # a timer that came round again before you looked
            if wake and not same["wake"]:
                same["wake"] = True
                _keep(same)
        else:
            id = not block and not _again(about) and f"{state.id}-{state.run}-n{next(_ids)}"
            inbox.append({"text": text, "wake": wake, "about": about, "seen": seen, "later": later, "team": team, "said": said or text, "block": block, "id": id})
            _keep(inbox[-1])
        cv.notify_all()


def _again(about):
    """Does a new process hear this anyway? Messages and news of agents come from lane, and what a process says of itself the next one says, too."""
    return about is None or isinstance(about, str) and (agents.agents.mine(about) is not None or about.startswith(("process(", "plugin(", "load(")))


def _keep(x):
    """lane keeps what waits here until it is in your conversation, see turn.add(), or forget() is called: a new process gets it again."""
    if x.get("id"):
        state.send("news", id=x["id"], text=x["text"], wake=x["wake"], later=x["later"], about=x["about"] if isinstance(x["about"], str) else "job")


def forget(test):
    """Take out what passes the test: nobody has to read it any more."""
    with lock:
        gone, inbox[:] = [x for x in inbox if test(x)], [x for x in inbox if not test(x)]
        if ids := [x["id"] for x in gone if x.get("id")]:
            state.send("forget", ids=ids)
    return gone


def calm(test):
    """What passes the test starts no turn, but waits for your next one."""
    with lock:
        for x in inbox:
            if x["wake"] and test(x):
                x["wake"] = False
                _keep(x)


def waking():
    """Does something wait that gives you a turn?"""
    return any(x["wake"] for x in list(inbox))


def rouse():
    """The messages of the user that are here give you a turn now."""
    with lock:
        for x in inbox:
            x["wake"] = x["wake"] or bool(x["block"])
        cv.notify_all()


def asked():
    """Has another agent written something that you have not seen?"""
    return any(x["wake"] and not x["about"] and not x["seen"] for x in list(inbox))


def speaker():
    """The rule or timer whose function calls this, or "you"."""
    return getattr(state.loop.local, "rule", None) or "you"


def wake(text):
    """Send yourself a message: with your next step, or as a new turn. After think() it starts the turn that has the new level."""
    from . import turn

    plan = turn.engine["chosen"] is speaker()  # not what a timer says in the meantime
    put(f"[wake()] {text}", wake=True, about="think()" if plan else "wake()", later=plan)  # else it would look like words of the user


def hold(text):
    """Show yourself this text with the next step, without causing a turn."""
    put(text, about="hold()")


def once(entry, text):
    """The same for a hook, renderer or rule that has something to report, unless that is what it said the last time."""
    if text and text != entry.get("said"):
        hold(text)
    entry["said"] = text


state.hold = hold


def place(do, error=None, thread=None):
    """" at file:line": where in a function, or in a file, the error came from or the thread is, else where the function begins.
    None: in whatever file of a plugin, a library or the project."""
    code = None if isinstance(do, str) else getattr(inspect.unwrap(do), "__code__", None)
    file, line = (code.co_filename, code.co_firstlineno) if code else (do if isinstance(do, str) else None, None)
    calls = [(f.f_code.co_filename, n) for f, n in traceback.walk_tb(error and error.__traceback__)][::-1]
    if frame := thread and sys._current_frames().get(thread.ident):
        calls = [(f.f_code.co_filename, n) for f, n in traceback.walk_stack(frame)]
    if do is None:  # in what lane follows, but not lane's own
        file = next((f for f, _ in calls for name, unit in list(state.live.units.items()) if f == unit.path and not name.startswith("lane.")), None)
    line = next((n for f, n in calls if f == file), line)
    return "" if file is None else f" at {'cell' if file.startswith('<ipython') else min(state.rel(file), file, key=len)}" + (f":{line}" if line else "")


def late(entry, what, do, thread, waits):
    """Something does not end, and others wait for it: the user hears it now, and you with the next step."""
    from .display import notice

    text = f"{what} is still at work after {state.loop.patience:g}s{place(do, thread=thread)}; {waits}"
    notice(text)
    once(entry, f"[{text}]")


def slow(rule, thread):
    """The same for a handler or timer, once, if something came meanwhile that it is to run for."""
    if not (rule.get("todo") or rule.get("missed")):
        return False
    if not rule.get("slow"):
        rule["slow"] = True
        late(rule, f"the handler {name_of(rule['do'])} for {rule.get('on') or 'a timer'!r}", rule["do"], thread, "what has come since waits for it")
    return True


def drop(about):
    """Forget what is waiting about a job or agent, because you have just looked at it yourself."""
    # the types, as a job equals its name, which an agent may have, too
    forget(lambda x: type(x["about"]) is type(about) and x["about"] == about and not x.get("earlier"))


def earlier(name):
    """An agent gets new work: what waits about it is not what you will look at next."""
    with lock:
        for x in inbox:
            if type(x["about"]) is str and x["about"] == name:
                x["earlier"] = True


def fetch(later=False):
    """Everything waiting, for turn.told(); what was meant for later only if you say so."""
    from .turn import engine

    with lock:
        engine["now"].clear()
        items = [x for x in inbox if later or not x["later"]]
        inbox[:] = [x for x in inbox if x["later"] and not later]
    back, ids = (), [x["block"] for x in items if x.get("block")]
    try:
        back = state.call("read", ids=ids)["back"] if ids else ()  # from now on the user cannot take them back; what he has is gone
    except RuntimeError:  # a supervisor that is older than this file
        pass
    except BaseException:  # you are being stopped
        with lock:
            inbox[:0] = items
        raise
    return [x for x in items if not x.get("block") or x["block"] not in back]


def settle():
    """Jobs that have ended during a call are told with its result, not one step later: a moment for the loop, which tells of them."""
    from .jobs import jobs

    end = time.monotonic() + 0.5
    news = lambda j: j.backgrounded and not (j.running or j.quiet or j.told) and time.time() - j.ended < 1  # noqa: E731
    while (any(map(news, list(jobs.values()))) or not all(map(_early, list(held)))) and time.monotonic() < end:
        time.sleep(0.005)


def release():
    """Agents started in one turn are a team: the first reports only wait, and wake you when none of the team works any more."""
    from .turn import engine

    with lock:
        busy = {a.turn for a in list(agents.agents.values()) if a.running and a.status != "paused" or not a.told}  # told: its report is here
        for x in inbox:
            if x.get("team") is not None and x["team"] not in busy:
                x["wake"], x["team"] = not engine["halted"], None
                cv.notify_all()


def withdraw():
    """The user takes back what you have not seen yet."""
    from .turn import engine

    with lock:
        engine["now"].clear()
        items = forget(lambda x: x["seen"])
    for x in items:
        x["seen"]("withdrawn")


def _job(e):
    from .jobs import jobs

    return e._job or jobs.get(e.get("job"))


def policy(e):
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
        return "team" if a and turn.engine.get("failed") else "wake"  # another turn may fail, too: one for all of them, not for each
    return None


def describe(e):
    """The one short text you see for an event."""
    if e["on"] == "message":
        return f"[message from {e.get('sender', '?')}]\n{e.get('text', '')}"
    if e["on"] == "job.exit":
        return _ended(_job(e))
    if e["on"] == "agent.done":
        report, status = _report(e), e.get("status", "done")
        return f"[agent {e['agent']} {status}]\n{report}" if report else f"[agent {e['agent']} {status}{', without an answer' if status == 'done' else ''}]"
    return repr(e)


def _ended(job):
    """How a job ended, and what you have not seen of its output."""
    from . import turn

    how = "finished" if not job.how else f"was {job.how}" if job.how.startswith("stopped") else f"ended with {job.how}"
    texts = [turn.view(job.fresh(), job, 2000).rstrip("\n"), turn.view(job.shown, None, 2000) if job.shown else ""]
    return "\n".join([f"[{job.kind} {job.name} {how}]", *(x for x in texts if x.strip())])


def _report(e):
    """The report of an agent. Those of a team arrive together, so they share the room."""
    report, a = (e.get("report") or "").strip(), agents.agents.mine(e["agent"])
    most = 100_000 // sum(x.turn == a.turn for x in agents.agents.values()) if a else 100_000
    if len(report) <= most:
        return report
    return f"{report[:most]}\n… {len(report) - most} more characters in me.agents[{e['agent']!r}].report"


def _early(e):
    """May the cell or function that started the job still wait for it? In the background only one that has used wait()."""
    by = _job(e).starter if e["on"] == "job.exit" and _job(e) else None
    return bool(by and by.running and (by.waits or not by.backgrounded) and not by.guard.tries)  # one that was stopped may hang on


def after(e):
    """Runs after all handlers were given an event."""
    failed = None
    with lock:  # so that drop() of something you look at just now comes before or after all of this
        events, held[:] = [*held, e], []
        for x in events:
            if _early(x):
                held.append(x)
            else:
                failed = _deliver(x) or failed
    release()
    if failed:
        raise failed


def _deliver(e):
    """Do what policy(e) says. If it or describe(e) fails, you still hear of the event; returns the error."""
    failed, team, job, a = None, None, e._job, agents.agents.mine(e.get("agent"))
    if job:
        state.send("pong")  # what runs now, so that a new process does not say that this one has ended with the old one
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
        about = job or e.get("job") or e.get("agent") or (None if e["on"] == "message" else e["on"])
        put(text, wake=todo == "wake", about=about, team=team)
        if a and a.running:  # you gave it new work before this came
            earlier(a.name)
    if who := job or a:
        who.told = True
    from .jobs import jobs

    if job and job.kind == "shell" and not any(j.running and job in j.had for j in list(jobs.values())):  # see jobs.adopt()
        job.path.with_suffix(".vars").unlink(missing_ok=True)
    return failed


state.loop.after = lambda e: after(e)
state.loop.slow = lambda rule, thread: slow(rule, thread)
state.loop.report = lambda text, wake=False: put(f"[{text}]", wake=wake, about="loop")
