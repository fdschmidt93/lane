"""One agent's conversation: ask the model, run its tools, repeat. Every function here can be patched live."""

from __future__ import annotations

import contextlib
import contextvars
import json
import re
import threading
import time
import traceback
import types
import typing
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from lane.core import past
from lane.core.live import Registry
from lane.core.loop import Guard, Stop
from lane.core.wire import ChatMessage, LogRow, arguments, without

from . import attention, hints, hooks, pictures, skills, state
from .display import block

if TYPE_CHECKING:
    from .jobs import Job

messages: list[ChatMessage] = []  # the conversation, as plain dicts; append only, so prompt caches stay valid
settings = {"wait": 10, "view": 50_000}
# of the user, or with me.model; apart, so that it stays when you edit the line above
choice: dict[str, str | None] = {"model": None, "thinking": None}
engine: dict[str, Any] = {  # how it stands
    "stop": threading.Event(),
    "busy": False,
    "steps": 0,
    "report": "",
    "answers": [],  # what you said last, and the whole answers of this turn before it
    "failed": False,  # so did the last turn
    "began": 0.0,
    "cost": 0.0,  # when this turn began, and what it has cost
    "halted": False,  # the user holds you back: until you get a message nothing starts a turn by itself
    "why": "by the user",  # what stands behind "stopped"
    "job": None,
    "guards": [],
    "asking": False,  # what a stop has to end: a job, code of this thread, a model call
    "now": threading.Event(),  # you are to read what waits at once, see now()
    "chosen": None,  # who has chosen the level of the next turn, see attention.wake()
    "resets": 0,  # how often the conversation was replaced
    "unnoted": 0,  # the turn in which you could not be asked for notes, see compact.maybe()
    "ended": None,  # the last turn.end
    "yours": [],  # the commands of the user that run now
    "own": [],  # jobs that the user waits for, not you; .block is their command on the screen
    "back": None,  # the user goes on from an earlier place: (block, id of the request)
    "cut": (),  # the blocks that are no longer in the conversation since
    "cuts": 0,  # so many replies one after the other were cut off before anything came of them
    "said": "",  # what run() has reported last, see attention.once()
    "held": [],  # the repeating timers of which notice_timers() has told
}
turns = 0  # so many have begun in this process
hand = threading.local()  # .block: the command of the user that this thread runs, as on the screen
changing = threading.RLock()  # held while the conversation changes: it may be shortened beside a turn

TOOLS = [
    {
        "name": "ipython",
        "description": "Run a cell in your stateful IPython interpreter. Returns what it prints and the last expression.",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python with top-level await and magics, or a script under %%bash, which keeps its folder and exported variables",
                },
                "wait": {
                    "type": "number",
                    "description": "seconds until it goes on in the background (default 10)",
                },
            },
            "required": ["code"],
        },
    },
]


class Told(str):
    """What a call has shown, and whether it went well, as with what bash() returns."""

    ok = True


def tell(*texts: str) -> Told:
    out = Told("\n".join(x for x in texts if x))
    out.ok = all(getattr(x, "ok", True) for x in texts)
    return out


SHELL = re.compile(r"(?:\s*#.*\n)*\s*%%(?:bash|sh)\b(.*)\n?")


def tool_python(code: str, wait: float | str | None = None) -> str:
    from . import cells

    if shell := SHELL.match(code):
        if shell[1].strip():
            return '[%%bash takes no options; bash(script, timeout=60) and bg(bash, script, name="x") do]'
        cells.remember(code)
        return tool_bash(code[shell.end() :], wait)
    wait = settings["wait"] if wait is None else float(wait)  # an error now, not when the cell runs already
    before = sync()
    text = follow(cells.Cell(code), wait)
    return tell(before, text, sync())


def tool_bash(
    script: str, wait: float | str | None = None, name: str | None = None, timeout: float | str | None = None
) -> Told:
    from .jobs import Shell

    wait, prefix = settings["wait"] if wait is None else float(wait), state.config.get("shellCommandPrefix")
    job = Shell(f"{prefix}\n{script}" if prefix else script, name=name, keep=True, timeout=timeout)
    text = follow(job, wait)
    return tell(text, sync())


tools = {"ipython": tool_python, "bash": tool_bash}  # bash also runs what the user types after "!"
OLD = {"python": "ipython"}  # what a tool was called before, and what a model that has seen that goes on with
added = Registry(state.live)  # by add_tool(); they end with the file that adds them


def _schema(t: Any) -> dict[str, Any]:
    """What a parameter with this annotation takes, as JSON schema; {} is anything. None is left out, as the model leaves out the parameter instead."""
    from .agents import schema_of

    if typing.get_origin(t) in (typing.Union, types.UnionType):
        t = typing.Union[tuple(a for a in typing.get_args(t) if a is not type(None))]  # noqa: UP007
    try:
        return schema_of(t)
    except Exception:  # any class may stand there, also one that is not known yet
        return {}


def add_tool(
    fn: Callable[..., Any],
    name: str | None = None,
    description: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> Callable[..., Any]:
    """Give yourself another declared tool. Rarely needed: any function in your session is already callable.

    Changes the start of every request, so the provider's prompt cache is lost once.
    """
    import inspect

    name = name or fn.__name__  # ty: ignore[missing-attribute]
    if not parameters:
        ps = inspect.signature(fn, eval_str=True).parameters
        parameters = {
            "type": "object",
            "properties": {
                k: {"type": "string"} if p.annotation is p.empty else _schema(p.annotation)
                for k, p in ps.items()
            },
            "required": [k for k, p in ps.items() if p.default is p.empty],
        }
    mine = (state.live.current[0], name)  # as with command()
    added.drop(lambda t: (t["src"][0], t["tool"]["name"]) == mine)
    added.add(
        {
            "tool": {
                "name": name,
                "description": description or inspect.getdoc(fn) or name,
                "parameters": parameters,
            },
            "do": fn,
        }
    )
    return fn


# -- one tool call -------------------------------------------------------------------------------------------


def mine() -> bool:
    """Is this the thread of the conversation, and not what the user runs beside it?"""
    return threading.current_thread().name == "lane-turn"


class Yours:
    """A command of the user. What it starts is theirs, too, as long as the command or a job of it runs."""

    def __init__(self) -> None:
        self.over = self.stopped = False
        self.jobs: list[Job] = []
        self.told: set[str] = set()  # which guards they have been told of


# the command of the user that this code belongs to, False: none; a task keeps that of its maker
yours: contextvars.ContextVar[Yours | Literal[False] | None] = contextvars.ContextVar(
    "lane_yours", default=None
)


def by_user() -> Yours | None:
    """The command of the user that this code belongs to, or None: jobs, threads and tasks that it starts have it, too."""
    y = yours.get()
    y = getattr(threading.current_thread(), "lane_yours", None) if y is None else y
    return y if y and (not y.over or any(j.running for j in y.jobs)) else None


def follow(job: Job, wait: float) -> Told:
    """Wait for a job for a while; after that it goes on in the background. Returns what to show."""
    end = time.monotonic() + wait
    # the user may run something by hand meanwhile
    before, engine["job"], job.quiet = engine["job"], job, True
    if own := not mine():
        engine["own"].append(job)
        if (y := by_user()) and y.stopped:  # before there was a job
            job.stop(quiet=False)
    try:
        # backgrounded: by go_back()
        while not job.done.wait(min(0.2, max(0.001, end - time.monotonic()))) and not job.backgrounded:
            if engine["stop"].is_set() and not own:  # what the user waits for is for stop()
                job.stop(quiet=False)
                break
            if (
                time.monotonic() >= end
                or engine.get("background") is job
                or engine["now"].is_set()
                and mine()
            ):
                job.backgrounded, job.quiet = True, False
                if job.done.is_set():  # it ended just now
                    job.backgrounded, job.quiet = False, True
                break
    finally:
        engine.pop("background", None)
        if own:
            engine["own"].remove(job)
        engine["job"] = before if before and before.running else None
    if own and job.block in engine["cut"]:
        return tell("")  # nobody reads it here; its end brings all of it
    text = view(job.fresh().rstrip("\n"), job)
    if job.backgrounded:
        what = "the script" if job.kind == "shell" else "the cell"
        note = f"[{what} runs in the background as me.jobs[{job.name!r}]{job._at()}; you will be told when it ends]"
    elif job.running:
        note = f"[stopped {engine['why']}]"
    elif not job.how:
        note = "" if text.strip() else "[ok, no output]"
    else:
        note = f"[{job.how}]" if job.kind == "shell" else ""
    text = tell(text.rstrip("\n"), note)
    text.ok = job.backgrounded or not job.running and not job.how
    return text


def view(text: str, job: Job | None = None, limit: int | None = None, where: str = "") -> str:
    """Shorten long output: the beginning, the end, and where the rest is."""
    limit = limit or settings["view"]
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[ -/]*[0-Z\\^-~]", "", text)
    text = "\n".join(x.rstrip("\r").rsplit("\r", 1)[-1] for x in text.split("\n"))
    text = hints.workers(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]+", "", text))
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 2 // 5], text[-limit * 3 // 5 :]
    a, b = head.rfind("\n") + 1, tail.find("\n") + 1  # whole lines, unless one of them is very long
    head, tail = head[: a if a > len(head) // 2 else None], tail[b if b < len(tail) // 2 else 0 :]
    cut = text[len(head) : len(text) - len(tail)]
    more = job.skipped if job else 0
    if job:
        where = f"; all of it: me.jobs[{job.name!r}].out or {state.rel(job.path)}"
    return f"{head.rstrip()}\n[… {'over ' if more else ''}{cut.count(chr(10)) or 1} lines, {len(cut) + more} characters left out{where} …]\n{tail}"


def sync(file: str | None = None) -> str:
    """Bring changed files live; report what the agent should know. `file`: only if this one matters."""
    from . import libs

    if file and not libs.follows(file):
        return ""
    done, failed = _load()
    text = libs.told(done, failed)
    # the user stopped a file that hangs; do not go on to the call itself
    if any(isinstance(e, Stop) for e in failed.values()):
        state.hold(text)
        raise Stop
    return text


def _load() -> tuple[dict[str, list[str]], dict[str, BaseException]]:
    from . import libs

    with state.loop.patient(
        lambda thread: attention.late({}, "loading what has changed", None, thread, "calls wait for it")
    ):
        done, failed = libs.sync()
    if hasattr(state, "ui_changed"):
        state.ui_changed()
    return done, failed


_noticing = threading.Lock()


def notice() -> bool:
    """Follow files that were edited while nothing ran here; the agent hears about it with its next step, but not of a mistake that is repaired by then.
    Returns whether there was something new."""
    from . import libs

    done: dict[str, list[str]] = {}
    if _noticing.acquire(blocking=False):
        try:
            done, failed = _load()
            for about in [
                x["about"]
                for x in list(attention.inbox)
                if isinstance(x["about"], str) and x["about"].startswith("load(")
            ]:
                if about[5:-1] in failed or about[5:-1] not in state.live.errors:
                    attention.drop(about)
            for name, e in failed.items():
                attention.put(libs.told({}, {name: e}), about=f"load({name})")
            if done:
                attention.put(libs.told(done, {}), about="process()")  # a new one has all of it anyway
            skills.follow()
        finally:
            _noticing.release()
    return bool(done)


def stoppable(fn: Callable[[], Any]) -> tuple[Any, BaseException | None]:
    """(value, error) of fn(). For what runs in the conversation thread itself, such as hooks: stop() ends it if it hangs."""
    guard, guards = Guard(), engine["guards"]  # an edit of this file may put another list there
    guards.append(guard)
    try:
        return guard.run(fn)
    finally:
        guards.remove(guard)


def run_tool(call: dict[str, Any], job: Job | None = None, user: bool = False) -> str:
    """Run one call {"id", "name", "args"} and return its text. job: it runs already, since a process before this one. user: they run it by hand."""
    name = OLD.get(call["name"], call["name"])
    shown = "python" if name == "ipython" else name  # interfaces draw it by its language
    by = {"by": "user", **({"quiet": True} if call.get("quiet") else {})} if user else {}
    all_yours: list[Yours] = engine["yours"]  # an edit of this file may put another list there
    if theirs := user and Yours():
        all_yours.append(theirs)
    begun: dict[str, Any] = {"tool": shown, "args": call["args"], "state": "running", "output": "", **by}
    bid = call["block"] = call["block"] if job else block("tool", **begun)
    start, hand.block = job.started if job else time.time(), by and {"id": bid, **begun}

    def work() -> str:
        nonlocal ok
        c = {"name": name, "args": call["args"]}
        c = c if job else hooks.run("tool.call", c)
        mine = {t["tool"]["name"]: t["do"] for t in added}
        fn = mine.get(c["name"]) or tools.get(c["name"])
        if job:
            text = follow(job, max(0, settings["wait"] - (time.time() - start)))
            ok = text.ok
        elif fn is None:
            text = f"no tool {c['name']!r}; there are: {', '.join({**tools, **mine})}"
        else:
            text = fn(**c["args"])
            ok = getattr(text, "ok", True)
        text = text if isinstance(text, str) else repr(text)
        return hooks.run("tool.result", text, c)

    from .jobs import NotRun

    ok, before = False, yours.set(theirs)
    try:
        text, e = stoppable(work)
    finally:
        yours.reset(before)
        if theirs:
            theirs.over = True
            all_yours.remove(theirs)
        else:
            attention.settle()
    ok = ok and e is None
    if isinstance(e, Stop):
        text = f"[stopped {engine['why']}]"
    elif isinstance(e, NotRun):
        text = f"[{e}]"
    elif isinstance(e, hooks.Block):
        text = f"[blocked: {e}{f' ({e.by})' if e.by else ''}]"
    elif isinstance(e, TypeError) and traceback.extract_tb(e.__traceback__)[-1].name == "work":
        # not from inside the tool
        text = f"[wrong arguments for {name}: {e}]"
    elif e is not None:
        from .cells import explain

        text = "\n".join(x for x in ("[tool failed]", explain(e), state.live.take_back(e)) if x)
    if len(text) > 1.1 * settings["view"]:  # of a tool that was added; python and bash have shortened theirs
        text = view(text)
    block(
        "tool",
        id=bid,
        tool=shown,
        args=call["args"],
        state="done" if ok else "failed",
        output=text,
        seconds=round(time.time() - start, 2),
    )
    state.loop.emit("tool.done", name=name, ok=ok, seconds=round(time.time() - start, 2))
    return text


# -- the model --------------------------------------------------------------------------------------------------


def request(msgs: list[ChatMessage] | None = None) -> dict[str, Any]:
    """The body of the next model request."""
    from . import compact

    mine = {t["tool"]["name"]: t["tool"] for t in added}
    all_ = [*(t for t in TOOLS if t["name"] not in mine), *mine.values()]
    body = {
        "messages": hooks.run("context", list(messages if msgs is None else msgs)),
        "tools": all_,
        "model": choice["model"],
        "thinking": level() or choice["thinking"],
        "used": compact.used(msgs),
    }
    return hooks.run("request", body)


def ask_model() -> dict[str, Any]:
    """One model reply, streamed to the user by the supervisor. Returns the message."""
    body = request()
    bid = block("text", md="", state="running")
    try:
        engine["asking"] = True  # it ends by itself when you stop, and brings what there is
        reply = state.call(
            "model",
            block=bid,
            body=body,
            _timeout=None,
            _stop=lambda: engine["stop"].is_set() or engine["now"].is_set(),
        )
    except BaseException:
        block("text", id=bid, state="done")  # what came of it stays, but nothing is on its way any more
        raise
    finally:
        engine["asking"] = False
    # this answer may overtake the request to stop
    if reply.get("finish") == "stopped" and not engine["now"].is_set():
        engine["stop"].set()
    msg = reply["message"]
    msg["blocks"] = [bid]
    shown, e = stoppable(lambda: _shown(msg))
    if e is not None:  # the reply counts all the same
        shown = f"[not shown: {e}]" if isinstance(e, hooks.Block) else msg.get("content") or ""
    engine["cost"] += (reply.get("usage") or {}).get("cost") or 0
    final, cut = not msg.get("tool_calls"), reply.get("finish") == "length"  # after a cut the turn goes on
    took = (
        {
            "took": {
                "steps": engine["steps"],
                "seconds": round(time.time() - engine["began"]),
                "cost": engine["cost"],
            }
        }
        if final and engine["steps"] and not cut
        else {}
    )
    block(
        "text",
        id=bid,
        md=shown,
        reasoning=msg.get("reasoning_content") or "",
        state="done",
        usage=reply.get("usage"),
        final=final and reply.get("finish") not in ("stopped", "error"),
        **took,
        **({"cut": True} if cut else {}),
    )
    return reply


def _shown(msg: ChatMessage) -> str:
    """What the user sees of a reply."""
    text = msg.get("content") or ""
    return text if msg.get("tool_calls") else hooks.run("answer", text)


def level(msgs: Sequence[ChatMessage] | None = None) -> str | None:
    """The thinking level in force: each user message carries the one it is answered with, and it changes only there."""
    return next(
        (m["thinking"] for m in reversed(messages if msgs is None else msgs) if m.get("thinking")), None
    )


def _at(msg: ChatMessage, lvl: str | None) -> ChatMessage:
    """A user message that changes the level, and tells the model. The first one is not told: me.thinking has it."""
    return {**msg, "thinking": lvl, "content": f"{msg['content']}\n\n[your thinking level: {lvl}]"}


def think(level: str | None = None) -> str:
    """The thinking level, or choose the one of the next turn, which a following wake(text) starts when this one has ended.
    Returns what a change costs. A new choice takes back the earlier one and its text."""
    text = state.call("think", thinking=level)["text"]
    if level:
        attention.drop("think()")
        engine["chosen"] = engine["busy"] and attention.speaker()
    return text


def oneshot(prompt: str, model: str | None = None, system: str = "", thinking: str | None = None) -> str:
    """A single question to a model, outside this conversation, at your thinking level or another. Returns its text."""
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    # aside: stopping the turn does not end it, as bg() may ask
    r = state.call(
        "model",
        block=None,
        aside=True,
        body={
            "messages": msgs,
            "tools": [],
            "model": model or choice["model"],
            "thinking": thinking or choice["thinking"],
        },
        _timeout=None,
    )
    return r["message"].get("content") or ""


def add(msg: ChatMessage, lvl: str | None = None, news: Sequence[str] = ()) -> ChatMessage:
    """Append to the conversation, so that every call has one result, directly after it, also when the conversation was
    replaced during the call. `lvl`: the level of a user message that comes within a turn, where it must not change. `news`: ids of
    what it brings, see attention._keep()."""
    with changing:
        missing = _missing(messages)
        if msg["role"] != "tool":
            for m in missing:
                add(m)
        elif msg["tool_call_id"] not in [m["tool_call_id"] for m in missing]:
            msg = {"role": "user", "content": f"[result of an earlier {msg['name']} call]\n{msg['content']}"}
            lvl = level()
        if msg["role"] == "user" and len((state.config.get("limits") or {}).get("levels") or []) > 1:
            was, now = level(), lvl or choice["thinking"]
            msg = {**msg, "thinking": now} if was in (None, now) else _at(msg, now)
        if msg["role"] == "user":  # what the user said lasts longest when the conversation is shortened
            msg = {"said": False, **msg}
        messages.append(msg)
        state.send("message", message=msg, news=news)
    return msg


def _cut(items: list[attention.Waiting]) -> list[str | None]:
    """The text of each, or None: it is in the first of them. What wake() has sent is cut together, as all long output is. Where only the first
    lines differ, as when many agents fail for the same reason, these stand together and the rest comes once."""
    from .jobs import NotRun, place

    texts: list[str | None] = [x["text"] for x in items]
    alike: dict[str, list[int]] = {}
    for i, x in enumerate(items):
        if x["about"] and not x["seen"] and (rest := x["text"].partition("\n")[2]).strip():
            alike.setdefault(rest, []).append(i)
    for rest, (first, *more) in alike.items():
        if more:
            texts[first] = "\n".join([*(items[i]["text"].partition("\n")[0] for i in (first, *more)), rest])
            for i in more:
                texts[i] = None
    calls = [i for i, x in enumerate(items) if x["about"] == "wake()"]
    whole = "\n".join(items[i]["text"] for i in calls)
    if len(whole) > settings["view"]:
        where = ""
        with contextlib.suppress(OSError, NotRun):  # a full disk
            d, n = place("w")
            path = d / f"w{n}.txt"
            path.write_text(whole)
            where = f"; all of it: {state.rel(path)}"
        texts[calls[0]] = view(whole, where=where)
        for i in calls[1:]:
            texts[i] = None
    return texts


def told(items: list[attention.Waiting], lvl: str | None = None) -> None:
    """What was waiting becomes a message. The user sees what woke you or came meanwhile, but not their own words again."""
    said = "\n".join(x["said"] for x in items if x["seen"])
    texts = _cut(items)
    news = [t for t, x in zip(texts, items, strict=True) if t is not None and not x["seen"] and t.strip()]
    text, ids = "\n".join(t for t in texts if t is not None), [x["block"] for x in items if x["block"]]
    seen, _ = stoppable(lambda: pictures.named(said))  # a stop must not lose the message
    add(
        {
            "role": "user",
            "content": text,
            "said": said if said and said != text else bool(said),
            **({"blocks": ids} if ids else {}),
            **(seen or {}),
        },
        lvl,
        [x["id"] for x in items if x.get("id")],
    )
    if news:  # only now, as a renderer may hang
        block("event", text="\n".join(news), count=len(news))


def failure(why: str, kind: str | None = None) -> RuntimeError:
    """An error in words for the user, as those of the supervisor are."""
    e = RuntimeError(why)
    e.kind = kind  # ty: ignore[missing-attribute]
    return e


CUT = "[your reply was cut off at the output limit; go on in smaller parts]"
CUT_CALL = "[your call was cut off at the output limit, so it did not run; make it in smaller parts]"
AS_TEXT = "[your call came as text, so it did not run; make it as a call of the tool ipython]"
TEXT_CALL = re.compile(
    r"(</(\w+:)?(tool_calls?|function_calls?|function|invoke)>|</?[|｜][^<>]*(tool.?calls?|function_calls|invoke)[^<>]*>)\s*$"
)


def step() -> bool:
    """Model reply plus its tool calls. True if the model should be asked again."""
    before, resets = messages[-1]["content"] if messages else "", engine["resets"]
    reply = ask_model()
    msg, finish = reply["message"], reply.get("finish")
    text, calls = msg.get("content") or "", msg.get("tool_calls") or []
    whole = finish not in ("length", "error", "stopped")
    if not whole:  # half a call must not run
        msg.pop("tool_calls", None)
    tokens = sum((reply.get("usage") or {}).get(k) or 0 for k in ("input", "cached", "written", "output"))
    if tokens and engine["resets"] == resets:  # else it was asked with another conversation
        msg["tokens"] = (
            tokens  # the conversation up to here, as the provider has counted it, or a guess of the supervisor
        )
    if text or msg.get("reasoning_content") or msg.get("tool_calls"):
        add(msg)
    if why := reply.get("failed"):  # it broke off, and what came of it stays
        raise failure(why, reply.get("kind"))
    # what looked like a call was perhaps an example in the answer
    if before == AS_TEXT and text and not calls:
        engine["report"] += f"\n\n{text}"
    elif before in (CUT, CUT_CALL):
        engine["report"] += text
    else:
        # what comes after CUT is added to it
        engine["report"] = text or ("" if finish == "length" else engine["report"])
    hint: str | None = None
    engine["cuts"] = engine["cuts"] + 1 if finish == "length" and (calls or not text) else 0
    if engine["cuts"] == 3:
        raise failure(
            f"three replies were cut off at the output limit before {'the call' if calls else 'the thinking'} was complete{'' if calls else '; a lower thinking level may help'}"
        )
    if finish == "length":
        hint = CUT_CALL if calls else CUT
    elif whole and not calls and before != AS_TEXT and TEXT_CALL.search(text):
        hint = AS_TEXT
    # an answer: what you say when something has come since does not replace it
    if whole and not calls and not hint:
        engine["answers"].append(engine["report"])
        engine["report"] = ""
    if hint:
        add({"role": "user", "content": hint}, level())
    elif whole:
        run_calls(calls)
    return bool(hint or whole and calls) and not engine["stop"].is_set()


def run_calls(calls: list[dict[str, Any]]) -> None:
    """Run the calls of one reply in order. Each gets a result, also after a stop."""
    for c in calls:
        if engine["stop"].is_set():
            text = f"[stopped {engine['why']} before this ran]"
        elif engine["now"].is_set():
            text = "[not run, as the user has a message for you first]"
        else:
            try:
                text = run_tool({"id": c["id"], "name": c["name"], "args": arguments(c.get("arguments"))})
            except ValueError as e:
                text = f"[the arguments are not valid JSON: {e}]"
        seen, pictures.fresh[:] = list(pictures.fresh), []
        add(
            {
                "role": "tool",
                "tool_call_id": c["id"],
                "name": c["name"],
                "content": text,
                **({"images": seen} if seen else {}),
            }
        )
    if calls and not engine["stop"].is_set():  # what waits after a stop starts the next turn
        # not at the end of an output, where it looks like something the command printed
        if news := attention.fetch():
            told(news, level())


def _timers(repeated: bool) -> list[Any]:
    """Your own that will still ring."""
    its = [t for t in list(state.loop.timers) if not t.get("off") and t["src"][0] in (None, "__main__")]
    return [t for t in its if bool(t.get("every")) == repeated]


def notice_timers() -> None:
    """A job ends at some time, a repeating timer does not: an agent whose report waits for nothing else hears of it, once for each."""
    its = _timers(True) if state.parent else []
    if its and waiting() == len(its) and any(all(t is not x for x in engine["held"]) for t in its):
        engine["held"] = its
        attention.wake(
            f"[{state.parent} gets your report once your repeating timers have ended: {', '.join(map(repr, its))}. Stop what you no longer need.]"
        )


def waiting() -> int:
    """How many jobs, agents, timers (repeated ones only of an agent that has a parent, none of files) and messages will still wake this agent, and does a
    handler still work on the end of its turn? Until then its work is not finished."""
    from . import agents, jobs

    todo: list[object] = [j for j in jobs.jobs if j.backgrounded and not j.quiet and not j.told]
    todo += [a for a in agents.agents if not a.quiet and (a.running or not a.told)]
    todo += _timers(False) + (_timers(True) if state.parent else [])
    todo = [] if engine["halted"] else todo
    ending = engine["ended"] and state.loop.at_work(engine["ended"])
    return len(todo) + sum(x["wake"] for x in list(attention.inbox)) + bool(ending)


def turn() -> None:
    """Work until the model has nothing more to do, and tell how it went."""
    global turns

    engine.update(
        busy=True,
        halted=engine["halted"] and engine["stop"].is_set(),
        steps=0,
        chosen=None,
        report="",
        answers=[],
        cuts=0,
        failed=False,
        began=time.time(),
        cost=0.0,
    )
    turns += 1
    state.send("status", status="working")
    state.loop.emit("turn.start")
    first = list(attention.inbox)
    _, e = stoppable(work)  # hooks, renderers and what shortens the conversation may hang
    stopped = rest()
    status = "stopped" if stopped else "failed" if e else "idle"
    report = "" if e else "\n\n".join(x for x in (*engine["answers"], engine["report"]) if x.strip())
    engine["failed"] = status == "failed"
    if stopped:
        block("notice", text="stopped")
    elif e:
        from .cells import explain

        report = str(e) or type(e).__name__
        # if it is still there, it would start the next turn at once, for ever
        attention.calm(lambda x: any(x is y for y in first))
        kind = getattr(e, "kind", None)
        block(
            "notice",
            text=f"turn failed: {e if hasattr(e, 'kind') else explain(e)}{fault(e)}",
            level="error",
            **({"trouble": kind} if kind else {}),
        )
        if back := state.live.take_back(e):
            attention.wake(back)
    engine["ended"] = state.loop.emit(
        "turn.end",
        report=f"failed: {report}" if status == "failed" else report,
        stopped=stopped,
        status=status,
    )
    end = time.monotonic() + 0.3
    # most handlers are quick; what takes longer shows with the next ping
    while state.loop.at_work(engine["ended"]) and time.monotonic() < end:
        time.sleep(0.002)
    if status == "idle":
        notice_timers()
    state.send("status", status=status, report=report)


def work() -> None:
    """The steps of one turn."""
    from . import compact

    stoppable(notice)
    if not (news := attention.fetch(later=not engine["stop"].is_set())):  # the user has just taken it back
        return
    told(news)
    while not engine["stop"].is_set():  # it may be another one after an edit of this file
        compact.maybe()
        if engine["stop"].is_set():
            break
        # the user did not want to wait until it was shortened
        if engine["now"].is_set() and (news := attention.fetch()):
            told(news, level())
        try:
            good, now = state.live.good, state.live.texts()
            again = step()
            if state.live.good is good:  # nothing of lane had to be taken back
                state.live.good = now
        except RuntimeError as e:
            if getattr(e, "kind", None) != "context" or not compact.refused():
                raise
            continue
        engine.update(busy=True, steps=engine["steps"] + 1)
        if again:
            continue
        if engine["stop"].is_set() or not attention.waking():
            break
        if not (news := attention.fetch() or attention.fetch(later=True)):
            break
        engine["chosen"] = None
        told(news)


def rest() -> bool:
    """The turn is over. Returns whether the user stopped it."""
    with attention.lock:
        stopped = engine["stop"].is_set()
        engine["stop"].clear()
        engine["busy"], engine["why"] = False, "by the user"
        attention.cv.notify_all()
    return stopped


def fault(e: BaseException) -> str:
    """If it was a mistake of lane itself, its log gets the traceback, and the user this line."""
    if not state.live.own_mistake(e):
        return ""
    state.send("fault", text="".join(traceback.format_exception(type(e), e, e.__traceback__)))
    return "\nThis is a fault of lane. /skill report has the agent write a report; if it comes again, /restart first."


def run() -> None:
    """The conversation thread: sleeps until something wakes it."""
    while True:
        try:
            _, e = stoppable(skills.refresh)  # raised here it would come again at once, for ever
            attention.once(
                engine,
                e  # ty: ignore[invalid-argument-type]
                and (
                    state.live.take_back(e)
                    or f"[the commands for skills are not up to date: {type(e).__name__}: {e}]"
                ),
            )
            with attention.cv:
                while not attention.waking() and not engine["back"]:
                    attention.cv.wait()
                to, engine["back"] = engine["back"], None
                engine["busy"] = not to  # from here on stop() has a turn to stop
            if to:
                go_back(*to)
                continue
            state.live.began = state.live.texts()
            turn()
        except BaseException as e:
            # an edit broke turn() itself; without this thread nobody could ask for a repair
            if back := state.live.take_back(e):
                attention.wake(back)
                continue
            # what stayed would wake this again at once, for ever
            lost = "\n".join(str(x["text"]) for x in attention.forget(lambda x: True))
            engine["busy"] = False
            block(
                "notice",
                text=f"turn failed: {type(e).__name__}: {e}{fault(e)}"
                + (f"\nnot delivered: {lost}" if lost else ""),
                level="error",
            )
            state.send("status", status="failed", report=str(e) or type(e).__name__)


def user(text: str, sender: str | None = None, full: str | None = None, wake: bool = True) -> None:
    """A message arrived from the user, or from the agent `sender`. While you work it comes with your next step.
    `full` is what you read in its place, such as the prompt of an MCP server that the user has named; `wake`: does it give you a turn?"""
    try:
        text = hooks.run("input", text)
    except hooks.Block as e:
        block("notice", text=str(e))
        text = ""
    if not text:
        state.send("kept")
    else:
        more = {"sender": sender} if sender else {}
        bid = block("user", text=text, **more)  # the supervisor shows it where you read it
        seen = lambda how: block("user", id=bid, state=how)
        # what is said after a stop starts the next turn; the one that ends now would swallow it
        later = engine["stop"].is_set()
        lead = f"[message from {sender}]\n" if sender and sender != state.parent else ""
        attention.put(
            lead + (full or skills.expand(text)),
            wake=wake,
            seen=seen,
            later=later,
            said=lead + text,
            block=bid,
        )


def stop(hold: bool = False, own: bool = True) -> None:
    """The user stops your turn, and `own`: what they wait for. What ends or comes due later wakes you again, unless you are to hold until you get a message."""
    for y in list(engine["yours"]) if own else ():
        y.stopped = y is not by_user()
    # a command of theirs may call this
    for job in [j for j in list(engine["own"]) if j.thread is not threading.current_thread()] if own else ():
        threading.Thread(target=job.stop, kwargs={"quiet": False}, daemon=True).start()
    with attention.lock:
        engine["halted"] = engine["halted"] or hold
        attention.drop("think()")
        # what is there already waits for your next turn, but not messages
        attention.calm(lambda x: x["about"])
        for e in attention.held:
            e._calm = True
        if engine["busy"] or attention.waking():  # or a turn is about to begin
            engine["stop"].set()
            threading.Thread(target=_insist, daemon=True).start()


def _insist() -> None:
    """Jobs are stopped by follow(). What hangs without one, in a hook or a module that loads, is stopped here."""
    n = 0
    while True:
        time.sleep(0.25)
        guards = list(engine["guards"])
        if not engine["stop"].is_set():  # looked at after them: they may be of your next turn
            return
        n = n + 1 if guards and not engine["job"] and not engine["asking"] else 0
        for g in guards if n > 3 else ():
            g.press()


def back(block: str, id: int | None = None) -> None:
    """The user goes on from this block. The turn ends as with stop(), and go_back() does the rest, where no turn can run beside it."""
    with attention.cv:
        if engine["back"]:
            state.send("done", id=engine["back"][1], error="you have chosen another place since")
        engine["back"] = block, id
        stop(hold=True, own=False)
        attention.cv.notify_all()


GOES_ON = "[the user goes on from this place of the conversation. "


def beside(since: float) -> str:
    """What has ended since then, and what runs now, of your jobs, agents and timers. What still waits for you to read it says so itself."""
    from . import agents, jobs

    mine, waits = (None, "__main__"), [x["about"] for x in list(attention.inbox)]
    its = [
        *((f"job {j.name}", j) for j in jobs.jobs if j.backgrounded),
        *((f"agent {a.name}", a) for a in agents.agents),
    ]
    ended = [
        f"{name} ({x.status})"
        for name, x in its
        if not x.running and (x.ended or 0) >= since and not any(x is w for w in waits)
    ]
    # by the process before this one
    ended += [
        f"job {j['name']} ({j['how'] or 'ok'})"
        for j in state.ended
        if j["ended"] >= since and j["name"] not in jobs.jobs
    ]
    ended += [f"{timer} (rang)" for at, src, timer in list(state.loop.rang) if at >= since and src in mine]
    runs = [name for name, x in its if x.running] + [
        f"{t!r}"
        for t in list(state.loop.timers)
        if not (t.get("off") or t.get("fired")) and t["src"][0] in mine
    ]
    return "".join(
        f"; {what}: {', '.join(x)}" for what, x in (("ended since", ended), ("running now", runs)) if x
    )


def go_back(block: str, id: int | None) -> None:
    """Take the conversation as it was at this block. All else stays as it is, and a line at its end says so, in place of one that is there from before."""
    from . import jobs, prompt, versions

    done: dict[str, str] = {}
    try:
        was = state.call("back", block=block, _timeout=None)
        done, msgs = {"text": was["text"]}, closed([m for m in was["messages"] if good(m)])
        engine["cut"] = {*was.get("cut", ())}
        for b in engine["cut"]:  # what the user had run by hand there
            attention.drop(b)
        says = lambda: msgs and str(msgs[-1].get("content")).startswith(GOES_ON)
        if msgs == messages and not says():
            return
        while says():
            msgs.pop()
        if msgs and msgs[0]["role"] == "system" and past.name_in(msgs) != state.id:
            # it is a copy, and goes back to before it was made; perhaps to when it was another copy. Or the user has given it another name since
            begin: ChatMessage = {"role": "system", "content": prompt.build()}
            msgs = [
                begin,
                *(m for m in msgs[1:] if not re.match(r"\[You are now \S+ a copy of", str(m.get("content")))),
            ]
        reset(msgs)
        for j in list(engine["own"]):
            if j.block in engine["cut"]:  # what the user runs goes on like any other job
                j.backgrounded, j.quiet, j.seen = True, False, 0
        for j in jobs.jobs:
            if not j.backgrounded:  # what a call had to say that is gone
                attention.drop(j)
        versions.restore(state.dir / "known.jsonl", was["since"])
        add(
            {
                "role": "user",
                "content": f"{GOES_ON}Files, variables, jobs and agents are not as they were then, but as they are now{beside(was['last'])}]",
            }
        )
    except Exception as e:
        done = {"error": str(e) or type(e).__name__}
    finally:
        state.send("done", id=id, **done)
        state.send("pong")  # what runs now
        with attention.lock:
            engine["stop"].clear()
            # nothing starts a turn by itself, but what the user has said since does
            attention.calm(lambda x: not x["seen"])


def now() -> None:
    """The user wants you to read at once what waits for your next step: your reply breaks off, or what runs moves to the background."""
    with attention.lock:
        if engine["busy"] and any(x["seen"] and not x["later"] for x in attention.inbox):
            engine["now"].set()


def background() -> None:
    """Move the running tool call to the background now."""
    engine["background"] = engine["job"]


# -- keeping it ------------------------------------------------------------------------------------------------------


def save(path: Path, msgs: Sequence[LogRow] | None = None) -> None:
    with open(path, "w") as f:
        f.writelines(json.dumps(m) + "\n" for m in (messages if msgs is None else msgs))


def good(m: Any) -> bool:
    """Is it a message?"""
    if not isinstance(m, dict):
        return False
    return (
        isinstance(m.get("content") or "", str)
        if m.get("role") == "assistant"
        else m.get("role") in ("system", "user", "tool") and isinstance(m.get("content"), str)
    )


NONE = "[no result: the session ended here]"


def load(path: Path | str, why: str = NONE) -> list[ChatMessage]:
    """The conversation as it stands at the end of a log. A line {"reset": [...]} replaces what came before it."""
    return closed([m for m in past.messages(past.read(path)) if good(m)], why)


def closed(msgs: Iterable[ChatMessage], why: str = NONE) -> list[ChatMessage]:
    """Make a conversation valid: every tool call gets a result, those of the last message `why`, and a result without its call goes."""
    out: list[ChatMessage] = []
    for m in msgs:
        missing = _missing(out)
        if m["role"] != "tool":
            out += missing
        elif m.get("tool_call_id") not in [x["tool_call_id"] for x in missing]:
            continue
        out.append(m)
    return out + _missing(out, why)


def _missing(out: list[ChatMessage], why: str = NONE) -> list[ChatMessage]:
    done: set[str] = set()
    for m in reversed(out):
        if m["role"] == "tool":
            done.add(m["tool_call_id"])
            continue
        return [
            {"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": why}
            for c in m.get("tool_calls") or []
            if c["id"] not in done
        ]
    return []


def reset(msgs: list[ChatMessage]) -> None:
    """Replace the conversation (compaction, going back). The level in force stays, also without the message that set it."""
    now, last = level(), next((i for i, m in reversed(list(enumerate(msgs))) if m["role"] == "user"), None)
    if now and last is not None and not level(msgs):
        msgs = [*msgs[:last], {**msgs[last], "thinking": now}, *msgs[last + 1 :]]
    with changing:
        same = next(
            (i for i, (a, b) in enumerate(zip(messages, msgs, strict=False)) if a != b),
            min(len(messages), len(msgs)),
        )
        # these counts were with what stood before them
        msgs = [*msgs[:same], *(without(m, "tokens") for m in msgs[same:])]
        messages[:] = msgs
        engine["resets"] += 1
        state.send("message", message={"reset": msgs})
