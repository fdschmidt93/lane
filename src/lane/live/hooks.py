"""For plugins. Hooks change or stop things on their way; events (on) only report them afterwards.

@hook("tool.call")
def f(call): ...    return None to leave it, a changed value of the same kind to replace it, or raise Block("reason")

input(text)               what the user typed, before you see it
prompt(text)              the system prompt, when a conversation begins or was shortened
context(messages)         the messages of one model request; the stored conversation is not changed
request(body)             the final request: {"messages", "tools", "model", "thinking"}
tool.call(call)           {"name", "args"} before a tool runs
shell(script, args)       every shell script before it starts: %%bash cells, bash() and bg(). args: the values it gets, as text, for $1 …
write(path)               a file of the project before Python writes it, with edit(), write() or open(): Block, or None
tool.result(text, call)   what you get back from a tool
answer(text)              your final answer, before the user sees it
compact.ask(text)         what you are asked just before the conversation is shortened: add what you want to note down
compact.notes(text)       your answer, which stays in front of you afterwards: add what must never be lost, such as a file
compact(messages)         instead of all that: return your own shorter list of messages
command(line)             a slash command the interface does not know
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import lane
from lane.core.live import FAULTS, Registry
from lane.core.loop import Event, Stop, aside, awaited, identity, name_of, replaces, signature
from lane.core.packages import command_name

from . import attention, state

if TYPE_CHECKING:
    from .turn import Yours


class Block(Exception):
    """Raised by a hook to stop what it was asked about."""

    by = ""  # the guard that did it, and where that stands


# what each gets and may return
HOOKS = {
    "input": str,
    "prompt": str,
    "context": list,
    "request": dict,
    "tool.call": dict,
    "shell": str,
    "write": str,
    "tool.result": str,
    "answer": str,
    "compact": list,
    "compact.ask": str,
    "compact.notes": str,
    "command": str,
}
hooks = Registry(state.live)
commands = Registry(state.live)


def hook(name: str, do: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """@hook("tool.call") def f(call): return a changed value, None, or raise Block("why"). See help(lane.live.hooks)."""
    if name not in HOOKS:
        raise ValueError(f"there is no hook {name!r}; there are {', '.join(HOOKS)}")

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        new = hooks.add({"on": name, "do": fn, "key": (name, identity(fn)), "off": False})
        hooks.drop(lambda h: replaces(new, h))
        return fn

    return register if do is None else register(do)


GUARDS = ("tool.call", "shell", "write")
UNGUARDED = "What you run yourself goes on without it"


def written(file: str) -> list[str]:
    """The guards that a file registers, by its text, as one that does not load may not even parse."""
    try:
        text = Path(file).read_text(errors="replace")
    except OSError:
        return []
    found = re.findall(r"""^[^#\n]*\bhook\(\s*(?:name\s*=\s*)?["']([\w.]+)["']""", text, re.M)
    return [x for x in GUARDS if x in found]


def _yours(h: dict[str, Any]) -> bool:
    """Did the agent make this hook itself, in a cell or a library?"""
    name = h["src"][0]
    file = getattr(sys.modules.get(name), "__file__", None)
    return (
        name in (None, "__main__")
        or not file
        or str(file).startswith(
            (f"{state.dir}/", f"{state.home}/lib/", f"{state.config.get('userDir')}/lib/")
        )
    )


def run(name: str, value: Any, *more: Any) -> Any:
    """Pass a value through all hooks of that name. A broken hook is reported and skipped, but a broken guard from a
    plugin blocks: it may be there for safety. Guards the agent made itself do not, or it could not repair them, and none
    holds up what the user runs by hand, unless it says no."""
    from . import turn

    yours = turn.by_user() if name in GUARDS else None
    if name in GUARDS and state.broken.get(name):
        turn.notice()  # it may be repaired by now
        if why := state.broken.get(name):
            if not yours:
                raise Block(f"{why}. {_until(name)}")
            _told(yours, why)
    given = value
    # at work here or in what has started this thread: what a hook does itself does not start it again
    busy = getattr(threading.current_thread(), "lane_hooks", ())
    for h in hooks.now():
        if h.get("on") != name or h.get("off") or any(h is x for x in busy):
            continue
        try:
            over = yours and threading.Event()
            late = lambda thread, h=h, over=over: (
                over.set()
                if over
                else attention.late(
                    h,
                    f"the hook {name_of(h['do'])} for {name!r}",
                    h["do"],
                    thread,
                    "what it was asked about waits for it",
                )
            )
            value = _apart(
                lambda h=h, value=value: _ask(h, name, value, more),
                (*busy, h),
                late,
                over=over,  # ty: ignore[invalid-argument-type]
                user=not _yours(h) and turn.by_user(),
            )
        except FAULTS as e:
            who, at = name_of(h.get("do")), attention.place(h.get("do"), e)
            # there is nothing to stop in these
            if isinstance(e, Block) and name.partition(".")[0] not in ("prompt", "compact"):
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
            attention.once(
                h, f"[hook {who} for {name!r} failed and was skipped: {type(e).__name__}: {e}{at}]"
            )
    return value


def _told(yours: Yours, why: str) -> None:
    """The user hears once for each of their commands that a guard was no use."""
    from .display import notice

    if why not in yours.told:
        yours.told.add(why)
        notice(f"{why}. {UNGUARDED}")


def _until(name: str) -> str:
    """How it goes on when a guard cannot say what it allows."""
    return "Nothing that it guards runs until it is repaired" + (
        ", by the user" if name == "tool.call" else ""
    )


def _apart(
    fn: Callable[[], Any],
    busy: tuple[dict[str, Any], ...],
    tell: Callable[[threading.Thread], object],
    seconds: float | None = None,
    over: threading.Event | None = None,
    user: Yours | Literal[False] | None = False,
) -> Any:
    """fn() on a thread that counts as this one: what somebody wrote may sit in one long call, and a stop must not wait for that. user: the command of
    the user that it belongs to. What a hook of the agent does is never theirs."""
    from . import cells, turn, versions

    out, here = cells.sink(), [(x, dict(vars(x))) for x in (state.loop.local, versions._here)]

    def work() -> Any:
        me = threading.current_thread()
        me.lane_hooks, me.lane_sink = busy, out  # ty: ignore[missing-attribute]
        turn.yours.set(user or False)
        for x, fields in here:
            vars(x).update(fields)
        with state.loop.patient(tell, seconds):
            return fn()

    return aside(work, over)


def _ask(h: dict[str, Any], name: str, value: Any, more: tuple[Any, ...]) -> Any:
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


def command(
    name: str | Callable[..., Any], do: Callable[..., Any] | str | None = None, help: str = ""
) -> Callable[..., Any]:
    """@command("deploy") def f(args): ... adds /deploy for the user. A returned text is shown to them."""
    if not isinstance(name, str):  # a bare @command
        return command(name.__name__)(name)  # ty: ignore[missing-attribute]
    if isinstance(do, str):  # @command("deploy", "what it does"), as in lane.ui.api
        do, help = None, do
    name = name.lstrip("/")
    own = r'^@command\(\s*"([^"]+)"'  # in the files of the interface, whose commands run before those of an agent
    command_name(
        name,
        {
            "skill",
            *(
                x
                for f in Path(lane.__file__).parent.glob("ui/*.py")
                for x in re.findall(own, f.read_text(), re.M)
            ),
        },
    )

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        # one of another file stays, and counts again when this one has gone
        mine = (state.live.current[0], name)
        commands.drop(lambda c: (c["src"][0], c["name"]) == mine)
        commands.add(
            {"name": name, "do": fn, "help": help or (fn.__doc__ or "").split("\n")[0], "close": announce}
        )
        announce()
        return fn

    return register if do is None else register(do)


def emit(event: str, **fields: Any) -> Event:
    """Put your own event on the loop: emit("build.ready", path=p)."""
    return state.loop.emit(event, **fields)


def on(
    event: str,
    do: Callable[..., Any] | None = None,
    *,
    where: Callable[[Event], object] | None = None,
    **match: Any,
) -> Callable[..., Any]:
    """Run code when something happens: @on("job.exit", job="tests") def f(e): ...

    Wildcards work: on("job.*"). e is a dict; e.code == e["code"]. f has a thread of its own, on which it runs once at a time.
    Events: user, message, job.exit, agent.done, turn.start, turn.end, tool.done, compact.done, ui.*, and your own.
    """

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        state.loop.on(event, fn, where, **match)
        return fn

    return register if do is None else register(do)


def announce() -> None:
    now = commands.now()
    # what can follow the name
    state.send(
        "ui.set", name=f"words:{state.id}", value={c["name"]: c["words"] for c in now if c.get("words")}
    )
    state.send("ui.set", name=f"commands:{state.id}", value={c["name"]: c["help"] for c in now})


def run_command(line: str) -> str | None:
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
    # what lane's own do they show themselves
    return do() if str(c["src"][0]).startswith("lane.") else _shown(name, do)


def _shown(name: str, do: Callable[[], Any]) -> str | None:
    """Run a command that somebody has written. If it takes a while the user sees that, and can stop it as with their own cells."""
    from . import cells
    from .display import notice
    from .turn import engine

    job, seen = cells.owner(), {}

    def show(thread: threading.Thread | None = None, text: str | None = None) -> None:
        seen["id"] = notice(f"/{name} {text or '…'}", state="done" if text else "running", **seen)

    def work() -> str | None:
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
