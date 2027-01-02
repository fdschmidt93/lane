"""When the conversation gets long: a digest by fixed rules takes the place of its old part, and a status that you write yourself."""

from __future__ import annotations

import itertools
import json
import math
import re
import threading
import time
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from lane.core import past
from lane.core.wire import ChatMessage, arguments, without

from . import hooks, state
from .me import at_work
from .me import made as made_here

ASK = """[This conversation is about to be shortened. After that you see only your system prompt, a digest of what was said and done, \
the last steps, and your answer to this; your interpreter keeps all variables and functions. So write down now what you need to go on as if nothing had happened. Be thorough, with exact \
names, paths, commands, numbers and error texts:
- the goal, and what the user wants and does not want
- what was decided and why, what was tried and did not work
- what is done, what is open, and what you were about to do next
- what you have built to use again, such as functions, modules, hooks and monitors, each with what it is for and when to use it
- a map: the files, folders and functions worth reading first to go on, each with what is there and why it matters; leave out the others
Answer with text only, no tool call.]"""
CUT_OFF = "[cut off at the output limit]"
ALREADY = "the conversation is being shortened already"
asking = threading.Lock()  # held while the model writes a status: one at a time
minds: list[str] = []  # what the user wants you to mind in it


def tokens(msgs: Iterable[ChatMessage]) -> int:
    """A rough count; good enough to decide when. In bytes, as other scripts take more tokens per character."""
    msgs = list(msgs)
    sent = (without(m, "said", "noted") for m in msgs)
    return (
        1500 * sum(len(m.get("images") or []) for m in msgs)
        + sum(len(json.dumps(m, ensure_ascii=False).encode(errors="replace")) for m in sent) // 4
    )


def window() -> int:
    """What fits, as the supervisor knows it: from models.json, or from a provider that has refused so much."""
    return (state.config.get("limits") or {}).get("context") or 128_000


def refused() -> bool:
    """The model does not take a conversation of this length. Shorten it; without a status, unless another model has read it before, as this
    one would have to be asked in the same conversation. Returns whether that helped."""
    from . import turn

    was = turn.engine["resets"]
    while asking.locked() and not turn.engine["stop"].is_set():  # the user has it shortened just now
        time.sleep(0.05)
    if limits()["on"] and turn.engine["resets"] == was:
        compact(about="" if _reader(turn.messages) else None)
    return turn.engine["resets"] != was


def _reader(msgs: list[ChatMessage]) -> str | None:
    """The model that has read this conversation before the one chosen now, if that is another one."""
    name = next((m["model"] for m in reversed(msgs) if m.get("model")), None)
    return name if name != (state.config.get("limits") or {}).get("model") else None


def limits() -> dict[str, int]:
    """As in pi: for each number the entry of this model in modelOverrides counts first, then the ordinary one, then the default,
    which leaves most of a small window for the conversation."""
    c, model = state.config.get("compaction") or {}, (state.config.get("limits") or {}).get("model")
    try:
        c = {
            "reserveTokens": min(16384, window() // 4),
            "keepRecentTokens": 20000,
            **c,
            **(c.get("modelOverrides") or {}).get(model, {}),
        }
        reserve, keep = int(c["reserveTokens"]), int(c["keepRecentTokens"])
        if min(reserve, keep) < 0:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError(
            f"compaction in settings.json is {c!r}; reserveTokens and keepRecentTokens must be whole numbers from 0 up"
        ) from None
    return {"on": c.get("enabled") is not False, "at": window() - reserve, "keep": keep}


def size() -> int:
    """How many characters of one message of the user are kept."""
    return min(20000, window() // 6)


def used(msgs: list[ChatMessage] | None = None) -> int:
    """The tokens of the next request: what the provider has counted, and since then a guess."""
    from . import turn

    msgs = turn.messages if msgs is None else msgs
    n, count = _counted(msgs)
    return count + tokens(msgs[n:])


def _counted(msgs: list[ChatMessage]) -> tuple[int, int]:
    """(so many of these messages, were so many tokens for the provider)"""
    return next(
        ((n, msgs[n - 1]["tokens"]) for n in range(len(msgs), 0, -1) if msgs[n - 1].get("tokens")), (0, 0)
    )


def maybe() -> None:
    """Before each step. A copy first asks with the conversation as it is, which the provider has in its cache, and where the notes have failed
    they are not asked for again at each step: then it goes on until no more fits."""
    from . import turn

    lim, now = limits(), used()
    if lim["on"] and now > lim["at"]:
        new = itertools.takewhile(lambda m: m["role"] == "user", reversed(turn.messages))
        if (
            now > window()
            or turn.engine.get("unnoted") != turn.turns
            and not any(m["content"].startswith("[You are now ") for m in new)
        ):
            compact(about="")


def compact(keep: int | None = None, about: str | None = None) -> str:
    """Shorten the conversation now; me.history keeps all of it. With `about`, also "", the model first writes a status, with an eye on that;
    if it cannot, nothing is changed. Returns how it went."""
    from .display import block

    if about is not None and not asking.acquire(blocking=False):
        return ALREADY
    text = "not shortened"
    shown: dict[str, str] = {}
    fields: dict[str, Any] | None = None
    try:
        if about is not None:
            minds[:] = [about] if about else []
        text, fields = _compact(keep, about, shown)
    finally:
        if about is not None:
            asking.release()
        if fields is not None or shown:  # now, so that who reads it can ask again
            block("notice", text=text, state="done", **shown, **(fields or {}))
    return text


def _compact(keep: int | None, about: str | None, shown: dict[str, str]) -> tuple[str, dict[str, Any] | None]:
    """(how it went, more for the line that says so, or None if there is none). `shown` gets the id of the line that says how it goes."""
    from . import turn
    from .display import block

    msgs, status, more = list(turn.messages), "", ""  # a turn may go on meanwhile
    custom = hooks.run("compact", msgs)
    keep = limits()["keep"] if keep is None else keep
    new = _valid(custom, msgs) if custom != msgs else _shorter(msgs, keep)
    before = tokens(msgs)
    if tokens(new) > before * 0.9:
        return "nothing to shorten" + (": the newest part stays as it is" if custom == msgs else ""), None
    if custom == msgs:
        if about is not None:
            shown["id"] = block("notice", text="shortening the conversation …", state="running")
            status, why = _status(msgs, shown["id"])
            if why:
                return f"not shortened: {why}", {}
        more = (
            ", without new notes"
            if not status
            else ", but its notes were cut off"
            if status.endswith(CUT_OFF)
            else ""
        )
        i = next(i for i, m in enumerate(new) if m["role"] == "user")
        noted = _cut(status, window())
        if status := hooks.run("compact.notes", noted):
            more += ", and what a hook added was cut" * (len(status) > window())
            status = _cut(status, window())
            # new notes take the place of the older ones; what only a hook adds stands beside them
            head, older = _apart(new[i]["content"])
            head = head if noted or not older else new[i]["content"]
            new[i] = {**new[i], "content": f"{head}\n{NOTED}\n{status}", "noted": noted or older}
    with turn.changing:
        if same := turn.messages[: len(msgs)] == msgs:
            turn.reset([*new, *turn.messages[len(msgs) :]])
    if not same:
        return "not shortened: the conversation was replaced meanwhile", {}
    state.loop.emit("compact.done", before=before, after=tokens(new))
    return f"conversation shortened: {before:,} → {tokens(new):,} tokens{more}", {
        "md": status,
        "context": used(),
    }


def _status(msgs: list[ChatMessage], shown: str) -> tuple[str, str]:
    """(what you write down for yourself, in the conversation as it is, which the provider has cached; why all has to stay as it is).
    Neither if the conversation is too long for that already. `shown`: the block that says how it goes."""
    from . import turn

    engine, reader, full = turn.engine, _reader(msgs), used(msgs) > window()
    models = [None, *([reader] if reader else [])]
    was, engine["asking"] = engine["asking"], True
    try:
        for model in reversed(models) if full else models:
            try:
                reply = _ask(msgs, shown, model)
            except RuntimeError as e:
                why, long = str(e) or type(e).__name__, getattr(e, "kind", None) == "context"
            else:
                if reply.get("finish") == "stopped":
                    if engine["busy"] and not _urgent():
                        engine["stop"].set()
                    return "", "your message comes first" if _urgent() else "stopped"
                if text := (reply["message"].get("content") or "").strip():
                    return f"{text}\n{CUT_OFF}" if reply.get("finish") == "length" else text, ""
                why, long = "the model wrote no notes", False
            if not (model or long or full):
                engine["unnoted"] = turn.turns
                return "", why
        return "", ""
    finally:
        engine["asking"] = was


def _urgent() -> bool:
    """The turn waits for the notes, and the user has something for you to read at once."""
    from .turn import engine, mine

    return mine() and engine["now"].is_set()


def _ask(msgs: list[ChatMessage], shown: str, model: str | None) -> dict[str, Any]:
    """The reply with the notes, of the chosen model or of `model`, which the user has left: that one is asked only once."""
    from .turn import closed, engine, request

    while True:
        mind = "; ".join(minds)
        ask = hooks.run("compact.ask", ASK) + (
            f"\nThe user wants you to mind above all: {mind}" if mind else ""
        )
        body = request([*closed(msgs, "[this still runs]"), {"role": "user", "content": ask}])
        body, once = ({**body, "model": model}, {"once": True}) if model else (body, {})
        new = lambda: mind != "; ".join(minds)
        reply = state.call(
            "model",
            block=None,
            note=shown,
            body=body,
            **once,
            _timeout=None,
            _stop=lambda: engine["stop"].is_set() or _urgent() or new(),
        )
        if engine["busy"]:
            engine["cost"] += (reply.get("usage") or {}).get("cost") or 0
        if not new() or engine["stop"].is_set() or _urgent():
            return reply


@hooks.command("compact", "shorten the conversation now; with words: what to mind above all")
def by_hand(args: str) -> str | None:
    if args and asking.locked():
        minds.append(args)  # see _status()
        return f"the notes will mind that: {args}"
    out = compact(about=args)
    return None if "shortened: " in out else out  # that is on the screen


def history(path: Path | str) -> list[ChatMessage]:
    """All messages of a log, also those shortened away or gone back from. The log of a copy begins with those of the original."""
    from .turn import good

    return [m for m in past.read(path) if good(m)]


def _shorter(msgs: list[ChatMessage], keep: int) -> list[ChatMessage]:
    """A digest of the old messages, and the last ones, about `keep` tokens, as they are. Never more than half of what fits beside the system
    prompt, or it would soon be full again: that counts all that is sent, `keep` only words, as in pi."""
    from . import prompt

    head = 1 if msgs and msgs[0]["role"] == "system" else 0
    system: list[ChatMessage] = [
        {"role": "system", "content": prompt.build()}
    ] * head  # kit.py and the libraries as they are now
    fits = max(limits()["at"], window() // 2)
    n, count = _counted(msgs)
    # such as many numbers: the provider counts more than tokens()
    dense = min(4, max(1, count / max(1, tokens(msgs[:n]))))
    most = int(max(fits / dense - tokens(system), fits / dense / 2) / 2)
    cut, words, sent = len(msgs), 0, 0
    # a very long one is cut
    while cut > head and (
        cut == len(msgs)
        or words < 4 * keep
        and (sent < most / 2 or sent + tokens(msgs[cut - 1 : cut]) <= most)
    ):
        cut -= 1
        words += _length(msgs[cut])
        sent += tokens([msgs[cut]])
    if [m["role"] == "tool" for m in msgs[cut - 1 : cut + 2]] in ([False, True], [False, True, False]):
        cut += 1  # the only result of its call: both go
    while cut > head and (cut == len(msgs) or msgs[cut - 1].get("tool_calls") or msgs[cut]["role"] == "tool"):
        cut -= 1  # never separate a call from its results, also not from one that is still to come
    # `most` in characters of these messages
    size = most * sum(n for m in msgs[cut:] for n in _parts(m)) // max(1, tokens(msgs[cut:]))
    return [*system, {"role": "user", "content": digest(msgs[head:cut])}, *_fitting(msgs[cut:], size)]


def _length(m: ChatMessage) -> int:
    calls = [x for c in m.get("tool_calls") or [] for x in (c["name"], c.get("arguments"))]
    return sum(len(x or "") for x in (m.get("content"), m.get("reasoning_content"), *calls))


def _parts(m: ChatMessage) -> list[int]:
    """How long the parts of a message are: what it says, thinks, and gives to each call, and what only the provider can read."""
    return [
        len(m.get("content") or ""),
        len(m.get("reasoning_content") or ""),
        len(json.dumps(m["native"])) if m.get("native") else 0,
        *(len(c.get("arguments") or "") for c in m.get("tool_calls") or []),
    ]


def _fitting(msgs: list[ChatMessage], limit: int) -> list[ChatMessage]:
    """The last messages stay as they are, but not if they alone are much too long: 20 large results, a pasted log, a file that a call writes.
    First long thoughts are cut, then the longest of all parts."""
    if sum(n for m in msgs for n in _parts(m)) > limit:
        msgs = [_less(m, thought=2000) for m in msgs]
    most = _most([n for m in msgs for n in _parts(m)], limit)
    return [_less(m, most, most) for m in msgs]


def _less(m: ChatMessage, most: float = math.inf, thought: float = math.inf) -> ChatMessage:
    """This message with no part longer than `most`. What the provider keeps of a reply goes with it if anything of that was cut."""
    from . import turn

    cut = lambda text, n: turn.view(text, limit=n) if len(text or "") > n else text
    new: ChatMessage = {**m, "content": cut(m.get("content"), most)}
    if m.get("reasoning_content"):
        new["reasoning_content"] = cut(m["reasoning_content"], thought)
    if m.get("tool_calls"):
        new["tool_calls"] = [
            {**c, "arguments": _shorter_call(c["arguments"], most)}  # ty: ignore[invalid-argument-type]
            if len(c.get("arguments") or "") > most
            else c
            for c in m["tool_calls"]
        ]
    if new == {"content": None, **m} and _parts(m)[2] <= most:
        return m
    return without(new, "native")


def _shorter_call(text: str, most: int) -> str:
    """The arguments of a call, of which the longest are cut."""
    from . import turn

    try:
        args = {k: (v, v if isinstance(v, str) else json.dumps(v)) for k, v in arguments(text).items()}
    except ValueError:
        return turn.view(text, limit=most)
    each = _most([len(t) for _, t in args.values()], most)
    return json.dumps(
        {k: turn.view(t, limit=each) if len(t) > each else v for k, (v, t) in args.items()},
        ensure_ascii=False,
    )


def _most(sizes: Iterable[int], limit: int) -> int:
    """How long each text may be, so that all together stay within the limit and only the longest are cut."""
    sizes = sorted(sizes)
    for i, n in enumerate(sizes):
        if n * (len(sizes) - i) > limit:
            return limit // (len(sizes) - i)
        limit -= n
    return max(sizes, default=0)


def _valid(custom: list[ChatMessage], msgs: list[ChatMessage]) -> list[ChatMessage]:
    """What a hook returned, as a conversation that providers accept."""
    from . import turn

    out = list(custom)
    if msgs and msgs[0]["role"] == "system" and (not out or out[0]["role"] != "system"):
        out.insert(0, msgs[0])
    if msgs and msgs[-1].get("tool_calls"):  # we are inside this call, its result is still to come
        return [*turn.closed([m for m in out if m.get("tool_calls") != msgs[-1]["tool_calls"]]), msgs[-1]]
    return turn.closed(out)


START = "[The conversation so far was shortened."
MADE = "[What you have made, to use instead of writing the same again:]"
NOTED = "[What you wrote down for yourself:]"
OLDER = "[What you wrote down for yourself the time before; what is above goes on from there:]"
ROW = re.compile(r"\n(?=USER: |NEWS: |YOU: |» )")  # each row of the digest but the first begins so


def _apart(text: str) -> tuple[str, str]:
    """(the digest, the status after it)"""
    for mark in (NOTED, OLDER):
        head, noted, status = text.rpartition(f"\n{mark}\n")
        if noted:
            return head, status
    return text, ""


def digest(old: list[ChatMessage]) -> str:
    """What happened, without a model: all user messages, one line per tool call, the beginning and end of each reply."""
    rows, most, status, now = [], size(), "", at_work()
    for m in old:
        text = (m.get("content") or "").strip()
        if m["role"] == "user" and text.startswith(START):  # an earlier digest: take over what it says
            text, status = _apart(text)
            if "noted" in m:  # without what hooks had added
                text, status = _apart(text)[0], m["noted"]
            text = text.partition(f"\n{MADE}\n")[0]
            rows += ROW.split(text.partition("]\n")[2])
            continue
        text = ROW.sub("\n ", text)  # a line of the text that only looks like a row
        if m["role"] == "user":
            # the task counts as said, too
            said = m.get("said", text[:1] != "[" or not rows) or "[message from " in text
            if isinstance(said, str):  # what the user said beside news: apart, or it could be what is cut out
                said = ROW.sub("\n ", said)
                news = _without(text, said)
                rows += [f"NEWS: {_cut(news, 1000)}"] * bool(news) + [f"USER: {_cut(said, most)}"]
            else:
                rows.append(f"USER: {_cut(text, most)}" if said else f"NEWS: {_cut(text, 1000)}")
        elif m["role"] == "assistant":
            rows += [f"YOU: {_cut(text, 600 if m.get('tool_calls') else 3000)}"] if text else []
            rows += [
                f"» {c['name']}: {_one_line(c.get('arguments') or '')}" for c in m.get("tool_calls") or []
            ]
        elif "[exit " in text[-30:] or "Error" in text[-300:]:
            rows.append(f"»   → {text.splitlines()[-1][:160]}")
    return "\n".join(
        [
            f"{START} me.history has all of it: [m for m in me.history if 'some words' in str(m)] finds a detail.",
            f"Your Python session is as it was before that{'; running now: ' if now else ''}{', '.join(now)}.]",
            *_fit(rows, most * 2),
            *([MADE, *made] if (made := made_here()) else []),
            *([OLDER, status] if status else []),  # compact() puts newer ones in its place
        ]
    )


def _without(text: str, said: str) -> str:
    """The lines of a message but those that the user has said, which stand in it in the same order."""
    its, rest = said.split("\n"), []
    for line in text.split("\n"):
        if its and line.strip() == its[0].strip():
            its.pop(0)
        else:
            rest.append(line)
    return "\n".join(rest).strip()


def _fit(rows: list[str], limit: int) -> list[str]:
    """At most about `limit` characters: old steps go first, then news and replies; what the user said is shortened last."""
    size = sum(map(len, rows))
    for kind in ("» ", "NEWS: ", "YOU: "):
        for i, r in enumerate(rows):
            if size > limit and r.startswith(kind):
                size -= len(r)
                rows[i] = ""
    rows = [r for r in rows if r]
    if size > limit:
        rows = [*rows[:1], *rows[1:][-max(1, limit // 200) :]]
        most = max(200, _most([len(r) for r in rows], limit))
        rows = [_cut(r, most) for r in rows]
    return rows


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else f"{text[: n * 2 // 3]} … {text[-(n // 3) :]}"


def _one_line(raw: str) -> str:
    with suppress(ValueError):
        raw = next((v for k, v in arguments(raw).items() if k in ("script", "code")), raw)
    s = " ⏎ ".join(x.strip() for x in str(raw).strip().splitlines() if x.strip())
    return s if len(s) <= 160 else s[:157] + "…"
