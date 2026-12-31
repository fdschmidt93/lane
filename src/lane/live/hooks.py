"""For plugins. Hooks change or stop things on their way; events (on) only report them afterwards.

@hook("tool.call")
def f(call): ...    return None to leave it, a changed value of the same kind to replace it, or raise Block("reason")

input(text)               what the user typed, before you see it
prompt(text)              the system prompt, when a conversation begins or was shortened
context(messages)         the messages of one model request; the stored conversation is not changed
request(body)             the final request: {"messages", "tools", "model", "thinking"}
tool.call(call)           {"name", "args"} before a tool runs
shell(script)             every shell script before it starts: %%bash cells, bash() and bg()
write(path)               a file of the project before Python writes it, with edit(), write() or open(): Block, or None
tool.result(text, call)   what you get back from a tool
answer(text)              your final answer, before the user sees it
compact.ask(text)         what you are asked just before the conversation is shortened: add what you want to note down
compact.notes(text)       your answer, which stays in front of you afterwards: add what must never be lost, such as a file
compact(messages)         instead of all that: return your own shorter list of messages
command(line)             a slash command the interface does not know
"""
import asyncio
import copy
import inspect
import re
import sys
import threading
from pathlib import Path

import lane
from lane.core.live import FAULTS, Registry
from lane.core.loop import Stop, aside, awaited, name_of, identity, replaces, signature
from lane.core.packages import command_name

from . import attention, state


class Block(Exception):
    """Raised by a hook to stop what it was asked about."""

    by = ""  # the guard that did it, and where that stands


HOOKS = {"input": str, "prompt": str, "context": list, "request": dict, "tool.call": dict, "shell": str, "write": str,
         "tool.result": str, "answer": str, "compact": list, "compact.ask": str, "compact.notes": str, "command": str}  # what each gets and may return
hooks = Registry(state.live)
commands = Registry(state.live)


def hook(name, do=None):
    """@hook("tool.call") def f(call): return a changed value, None, or raise Block("why"). See help(lane.live.hooks)."""
    if name not in HOOKS:
        raise ValueError(f"there is no hook {name!r}; there are {', '.join(HOOKS)}")

    def register(fn):
        new = hooks.add({"on": name, "do": fn, "key": (name, identity(fn)), "off": False})
        hooks.drop(lambda h: replaces(new, h))
        return fn

    return register if do is None else register(do)


GUARDS = ("tool.call", "shell", "write")
UNGUARDED = "What you run yourself goes on without it"


def _yours(h):
    """Did the agent make this hook itself, in a cell or a library?"""
    name = h["src"][0]
    file = getattr(sys.modules.get(name), "__file__", None)
    return name in (None, "__main__") or not file or str(file).startswith((f"{state.dir}/", f"{state.home}/lib/", f"{state.config.get('userDir')}/lib/"))


def run(name, value, *more):
    """Pass a value through all hooks of that name. A broken hook is reported and skipped, but a broken guard from a
    plugin blocks: it may be there for safety. Guards the agent made itself do not, or it could not repair them, and none
    holds up what the user runs himself, unless it says no."""
    from . import turn

    yours = turn.by_user() if name in GUARDS else None
    if name in GUARDS and state.broken.get(name):
        turn.notice()  # it may be repaired by now
        if why := state.broken.get(name):
            if not yours:
                raise Block(f"{why}. {_until(name)}")
            _told(yours, why)
    given = value
    busy = getattr(threading.current_thread(), "lane_hooks", ())  # at work here or in what has started this thread: what a hook does itself does not start it again
    for h in hooks.now():
        if h.get("on") != name or h.get("off") or any(h is x for x in busy):
            continue
        try:
            over = yours and threading.Event()
            late = lambda thread, h=h, over=over: over.set() if over else attention.late(h, f"the hook {name_of(h['do'])} for {name!r}", h["do"], thread, "what it was asked about waits for it")  # noqa: E731
            value = _apart(lambda h=h, value=value: _ask(h, name, value, more), (*busy, h), late, over=over, user=not _yours(h) and turn.by_user())
        except FAULTS as e:
            who, at = name_of(h.get("do")), attention.place(h.get("do"), e)
            if isinstance(e, Block) and name.partition(".")[0] not in ("prompt", "compact"):  # there is nothing to stop in these
                if name in GUARDS:
                    e.by = f"{who}{at}"
                raise
            if name in GUARDS and not _yours(h):
                if turn.notice():  # some file is another one by now, perhaps this one
                    return run(name, given, *more)
                why = f"the guard {who} failed{at} ({type(e).__name__}: {e})"
                if not yours:
                    raise Block(f"{why}. {_until(name)}") from e
                _told(yours, why)
                continue
            attention.once(h, f"[hook {who} for {name!r} failed and was skipped: {type(e).__name__}: {e}{at}]")
    return value


def _told(yours, why):
    """The user hears once for each of his commands that a guard was no use."""
    from .display import notice

    if why not in yours.told:
        yours.told.add(why)
        notice(f"{why}. {UNGUARDED}")


def _until(name):
    """How it goes on when a guard cannot say what it allows."""
    return "Nothing that it guards runs until it is repaired" + (", by the user" if name == "tool.call" else "")


def _apart(fn, busy, tell, seconds=None, over=None, user=False):
    """fn() on a thread that counts as this one: what somebody wrote may sit in one long call, and a stop must not wait for that. user: the command of
    the user that it belongs to. What a hook of the agent does is never his."""
    from . import cells, turn, versions

    out, here = cells.sink(), [(x, dict(vars(x))) for x in (state.loop.local, versions._here)]

    def work():
        me = threading.current_thread()
        me.lane_hooks, me.lane_sink = busy, out
        turn.yours.set(user or False)
        for x, fields in here:
            vars(x).update(fields)
        with state.loop.patient(tell, seconds):
            return fn()

    return aside(work, over)


def _ask(h, name, value, more):
    """What one hook makes of the value; an error if lane could not go on with that."""
    from . import turn

    mine = copy.deepcopy(value) if isinstance(value, (list, dict)) else value  # it may change it in place
    out = h["do"](*(mine, *more)[: max(1, len(signature(h["do"]).parameters))])
    if inspect.iscoroutine(out) or name != "write" and out is not None and not isinstance(out, HOOKS[name]):
        raise TypeError(f"it returned {type(out).__name__}, not {HOOKS[name].__name__}")
    out = mine if out is None or name == "write" else out
    if name == "tool.call" and not (isinstance(out.get("name"), str) and isinstance(out.get("args"), dict)):
        raise TypeError("it left a call without a name or args")
    messages = out.get("messages") if name == "request" else out if name in ("context", "compact") else []
    if not isinstance(messages, list) or not all(map(turn.good, messages)):
        raise TypeError("it left something in the list that is not a message")
    return out


def command(name, do=None, help=""):
    """@command("deploy") def f(args): ... adds /deploy for the user. A returned text is shown to them."""
    if isinstance(do, str):  # @command("deploy", "what it does"), as in lane.ui.api
        do, help = None, do
    name = name.lstrip("/")
    own = r'^@command\("([^"]+)"'  # in the files of the interface, whose commands run before those of an agent
    command_name(name, {"skill", *(x for f in Path(lane.__file__).parent.glob("ui/*.py") for x in re.findall(own, f.read_text(), re.M))})

    def register(fn):
        mine = (state.live.current[0], name)  # one of another file stays, and counts again when this one has gone
        commands.drop(lambda c: (c["src"][0], c["name"]) == mine)
        commands.add({"name": name, "do": fn, "help": help or (fn.__doc__ or "").split("\n")[0], "close": announce})
        announce()
        return fn

    return register if do is None else register(do)


def emit(event, **fields):
    """Put your own event on the loop: emit("build.ready", path=p)."""
    return state.loop.emit(event, **fields)


def on(event, do=None, *, where=None, **match):
    """Run code when something happens: @on("job.exit", job="tests") def f(e): ...

    Wildcards work: on("job.*"). e is a dict; e.code == e["code"]. f has a thread of its own, on which it runs once at a time.
    Events: user, message, job.exit, agent.done, turn.start, turn.end, tool.done, ui.*, and your own.
    """
    def register(fn):
        state.loop.on(event, fn, where, **match)
        return fn

    return register if do is None else register(do)


def announce():
    now = commands.now()
    state.send("ui.set", name=f"words:{state.id}", value={c["name"]: c["words"] for c in now if c.get("words")})  # what can follow the name
    state.send("ui.set", name=f"commands:{state.id}", value={c["name"]: c["help"] for c in now})


def run_command(line):
    """/name args → the command's function."""
    line = run("command", line)
    if not line:
        return None
    name, args = re.match(r"/*(\S*)\s?(.*)", line, re.S).groups()
    if name not in [c["name"] for c in commands if c["name"] != "skill"]:  # it may be a new skill
        from . import skills

        skills.refresh()
    c = next((c for c in reversed(commands) if c["name"] == name), None)
    if c is None:
        words = next((c["words"] for c in commands if c["name"] == "skill" and "words" in c), ())
        return f"no command /{name}" + (f"; the skill is /skill {name}" if name in words else "")
    do = lambda: c["do"](*[args.strip()][: len(signature(c["do"]).parameters)])
    return do() if str(c["src"][0]).startswith("lane.") else _shown(name, do)  # what lane's own do they show themselves


def _shown(name, do):
    """Run a command that somebody has written. If it takes a while the user sees that, and can stop it as he stops his own cells."""
    from . import cells
    from .display import notice
    from .turn import engine

    job, seen = cells.owner(), {}

    def show(thread=None, text=None):
        seen["id"] = notice(f"/{name} {text or '…'}", state="done" if text else "running", **seen)

    def work():
        out = do()
        return asyncio.run(awaited(out)) if inspect.iscoroutine(out) else out

    engine["own"].append(job)
    try:
        out = _apart(work, getattr(threading.current_thread(), "lane_hooks", ()), show, 1)
    except BaseException as e:
        seen and show(text="was stopped" if isinstance(e, Stop) else "failed")
        raise
    finally:
        engine["own"].remove(job)
    seen and show(text="is done")
    return out
