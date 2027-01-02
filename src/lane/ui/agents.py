"""Subagents: what each one is doing, a click to look inside, and ways to steer them. A plugin like defaults.py."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.padding import Padding
from rich.text import Text

from lane import client
from lane.client import STANDS, asleep, fresh, numbered, stands
from lane.core.wire import BlockInfo, Request, SessionInfo
from lane.ui.api import app, command, dock, key, link, on, panel, render
from lane.ui.app import ESCAPE, LEVELS
from lane.ui.choices import span
from lane.ui.code import Marked, coloured, highlight, settled
from lane.ui.defaults import (
    ENDED,
    MARKS,
    QUIET,
    count,
    cut_off,
    delayed,
    first,
    headline,
    parsed,
    quiet,
    signs,
    spent,
    still,
    tokens,
    used,
    waits,
)

if TYPE_CHECKING:
    from lane.ui.app import Dock

Rows = Sequence[tuple[SessionInfo, int]]  # the agents as tree() gives them, each with its depth
# what has a line in the list: a team with its members, "main ✓" with those below main that have finished, or (None, an agent), and the depth
Line = tuple[None, SessionInfo, int] | tuple[str, list[SessionInfo], int]

CARDS = 8  # more agents than this from one call are one block in the conversation
MANY = 12  # of a team with more at work than this only those have a line that need you, until you unfold it
OVER = " ✓"  # ends the key of the line of those that have finished
NEWS = 20  # seconds: how long the closed line tells what an agent has found
cards: dict[
    str, BlockInfo
] = {}  # agent → the block that shows it in the conversation of the agent that started it
listed: dict[str, float] = {}  # agent → when the work ended of which the open list has shown the end
COPIED = 2**20  # bytes: the most of an output that goes into the clipboard
unfolded: dict[str, bool] = {}  # team → whether you want its rows; without an entry only while you are inside


# -- about one agent -------------------------------------------------------------------------------------------
def tree() -> list[tuple[SessionInfo, int]]:
    """[(session, depth)], each agent below the one that started it, in the order in which they were started."""
    below: dict[str | None, list[SessionInfo]] = {}
    for s in app.sessions.values():
        below.setdefault(s["parent"] if s.get("parent") in app.sessions else None, []).append(s)

    def walk(parent: str | None, depth: int) -> Iterator[tuple[SessionInfo, int]]:
        for s in below.pop(parent, ()):
            yield s, depth
            yield from walk(s["name"], depth + 1)

    return list(walk(None, 0))


def own() -> list[SessionInfo]:
    """Your own conversations, those that no agent has started."""
    return [s for s, depth in tree() if not depth]


def under(rows: Rows) -> Counter[str | None]:
    """{agent: how many it started, and those started in turn, that have not ended}; rows as from tree()."""
    out: Counter[str | None] = Counter()
    for s, _ in reversed(rows):  # children come before their parents
        out[s.get("parent")] += out[s["name"]] + goes_on(s)
    return out


def goes_on(s: SessionInfo) -> bool:
    """Has it not ended? One that was paused and whose process has ended with its conversation does nothing until somebody writes to it."""
    return s["status"] not in ENDED and not (s["status"] == "paused" and s.get("alive") is False)


def asks(s: SessionInfo) -> Request | None:
    return app.question(s["name"], sign=True)


def choices(a: Request | None) -> list[tuple[str, str]]:
    """[(what you type for it, choice)] of a question that can be answered from the list. A page to open shows where it leads only below the list."""
    return (
        [(str(i + 1) if numbered(a) else o.strip(), o) for i, o in enumerate(a.get("options") or [])]
        if a and not a.get("sign")
        else []
    )


def kind(s: SessionInfo) -> str:
    """What matters about an agent: asks, failed, paused, cut off, working, idle, waiting, done or stopped."""
    if asks(s):
        return "asks"
    if s["status"] == "background" and still(s):
        return "idle"
    return "working" if s["status"] in ("starting", "frozen", "background") else stands(s)


def took(s: SessionInfo) -> str:
    """How long it has worked. The time stands still when it has finished."""
    return span((s.get("done_at") or time.time()) - began) if (began := s.get("began")) else ""


def plain(text: str | None, n: int = 200) -> str:
    """The first line that says something, without the signs of Markdown."""
    line = next(
        (x for x in str(text or "").splitlines() if re.search(r"\w", x) and not x.strip().startswith("```")),
        "",
    )
    line = re.sub(r"^\s*(#+|>|[-*+]|\d+\.)\s+", "", line)
    return first(re.sub(r"\*\*|`", "", re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", line)), n)


def level(s: SessionInfo) -> tuple[str | None, str]:
    """(how much an agent thinks, its colour, that of the line above the message); nothing if its model has no levels."""
    now = s.get("thinking") if len(s.get("levels") or []) > 1 else None
    return now, LEVELS.get(now, "").removeprefix("ansi_")


def mark(s: SessionInfo) -> Text:
    """The shape says how an agent is, the colour how much it thinks, unless it needs you."""
    sign, colour = STANDS["asks" if asks(s) else stands(s)]
    return Text(
        f"{sign} ", "bold yellow" if sign == "?" else colour if colour == "red" else level(s)[1] or colour
    )


def model(s: SessionInfo) -> Text:
    """`glm-5.4 • high`"""
    now, colour = level(s)
    return (
        Text()
        .append(first((s.get("model") or "no model").rsplit("/", 1)[-1], 28), "dim")
        .append(" • " if now else "", "dim")
        .append(now or "", colour)
    )


def tags(s: SessionInfo) -> Text:
    return Text(" ").join(link(Text(f"#{t}", "dim"), f"/agents #{t}") for t in s.get("tags") or [])


def doing(s: SessionInfo) -> Text:
    """What an agent is doing right now, or how it ended, in one line; before it what you wrote and it has not read yet."""
    unread = next((b["text"] for b in app.unread(s["name"]) if not b.get("sender")), "")
    return Text().append(f"› {plain(unread, 40)}  " if unread else "", "cyan").append_text(does(s))


def used_at(s: SessionInfo) -> float:
    """When something was said or done in it last."""
    its = app.blocks.get(s["name"], {}).values()
    return max((b.get("time") or 0 for b in its if b["kind"] != "notice"), default=0)


def does(s: SessionInfo) -> Text:
    what, status = asks(s), s["status"]
    if what:
        return Text(plain(what["question"]), "yellow")
    if asleep(s) or not s.get("parent") and status == "idle" and cut_off(s):
        ago, state = used_at(s), Text("cut off", "yellow") if cut_off(s) else Text("asleep", "dim")
        return state.append(f" · {span(time.time() - ago)}" * bool(ago), "dim")
    if s.get("cut"):
        return Text("cut off", "yellow").append("; write to it to go on", "dim")
    if status == "failed":
        return Text(plain(s.get("report")) or "failed", "red")
    if status in ("done", "stopped"):
        return Text(
            gist(app.said(s["name"]) if status == "done" and app.said(s["name"]) else s.get("report"))
            or status,
            "dim",
        )
    if status == "background":
        asking = sum(1 for x in below(s["name"]) if asks(x))
        return Text(waits(s) + (f", {asking} ask{'s' * (asking == 1)}" if asking else ""), "dim")
    if status == "idle":
        return Text("" if about(s) else "idle", "dim")
    if status != "working":
        return Text(
            {"waiting": "waits for a free place", "paused": "paused; write to it to go on"}.get(
                status, status
            ),
            "dim",
        )
    b: BlockInfo = next(
        (
            b
            for b in reversed(app.blocks.get(s["name"], {}).values())
            if b["kind"] in ("tool", "text", "notice")
        ),
        {"kind": ""},
    )
    out = Text().append(f"{silent}  " if (silent := quiet(s["name"])) else "", "yellow")
    if b["kind"] == "tool":
        return out.append({"bash": "$ ", "python": "> "}.get(b.get("tool"), ""), "dim").append_text(
            headline(b)
        )
    thought = plain("\n".join(reversed((b.get("reasoning") or "").splitlines())))  # its last line
    return out.append(
        plain(delayed(b) or b.get("text"))
        or ("writes a call" if b.get("tool") else plain(b.get("md")) or thought or "thinks"),
        "dim" if not thought or b.get("md") else "dim italic",
    )


def whose(id: str) -> str:
    """What the ids of the conversation begin with in which a block was made: a copy has those of another one."""
    return id.rsplit("-", 2)[0]


def about(s: SessionInfo) -> str:
    """How a conversation of yours began, or how a copy went on: that tells it from the others."""
    said_ = (
        []
        if s.get("parent")
        else [b for b in app.blocks.get(s["name"], {}).values() if b["kind"] == "user" and b.get("text")]
    )
    return plain(
        next(
            (b["text"] for b in said_ if whose(b["id"]) == s.get("ids", s["name"])),
            said_[0]["text"] if said_ else "",
        )
    )


def outline(value: dict[str, Any] | list[Any]) -> str:
    """A result with fields in one line: how many entries a list has, then the texts."""
    if isinstance(value, list):
        return f"{len(value)} entr{'y' if len(value) == 1 else 'ies'}"
    rows = [
        f"{k}: {len(v) if isinstance(v, (list, dict)) else plain(v) if isinstance(v, str) else json.dumps(v)}"
        for k, v in sorted(value.items(), key=lambda x: isinstance(x[1], str))
    ]
    return " · ".join(rows)


def gist(text: str | None, n: int = 200) -> str:
    """The beginning of a text as one line: a heading alone says little."""
    if value := parsed(text):
        return first(outline(value), n)
    lines = [x for x in str(text or "").splitlines()[:30] if x.strip()]
    return first(" · ".join(x for x in map(plain, [x for x in lines if x[0] not in "#|"] or lines) if x), n)


def whole(s: SessionInfo) -> str:
    """The task of an agent. A session has only the beginning."""
    return (
        next(
            (
                b.get("text")
                for b in app.blocks.get(s["name"], {}).values()
                if b["kind"] == "user" and b.get("text")
            ),
            None,
        )
        or s.get("task")
        or ""
    )


@functools.lru_cache(1000)
def telling(task: str, others: tuple[str, ...]) -> str:
    """The line of a task that has the most words the tasks of the others do not have: many begin alike."""
    known = {w for x in others for w in re.findall(r"\w+", x)}
    best = max(task.splitlines() or [""], key=lambda x: len(set(re.findall(r"\w+", x)) - known))
    return plain(best if set(re.findall(r"\w+", best)) - known else task, 300)


def details(s: SessionInfo, mates: Iterable[SessionInfo] = ()) -> list[Text]:
    """Three lines about the selected agent."""
    asked, failed, blocks = (
        asks(s),
        stands(s) == "failed" or "error" in s,
        app.blocks.get(s["name"], {}).values(),
    )
    calls = sum(b["kind"] == "tool" for b in blocks)
    facts = [tokens(used(s)), f"{calls} call{'s' * (calls != 1)}"] + (
        [f"ended {span(time.time() - at)} ago"] if s["status"] in ENDED and (at := s.get("done_at")) else []
    )
    if there := [b["pane"] for b in app.pinned.get(s["name"], {}).values() if not b.get("closed")]:
        facts.append("in its pane: " + ", ".join(there))
    if s.get("parent"):
        task = telling(whole(s), tuple(whole(x) for x in mates if x is not s))
    else:
        task = plain(next((b.get("text") for b in reversed(blocks) if b["kind"] == "user"), ""), 300)
    last = "" if asked else str(s.get("report")) if failed else app.said(s["name"])
    rows = [
        Text()
        .append("  task   ", "dim")
        .append_text(tags(s))
        .append(" " if s.get("tags") else "")
        .append(task),
        Text()
        .append("  error  " if failed else "  said   ", "dim")
        .append(gist(last, 300) or "nothing yet", "red" if failed else ""),
        Text("  " + "   ".join(facts), "dim"),
    ]
    if asked:  # you can answer from here
        question = Text(" ".join(asked["question"].split()), "yellow")
        lines = [*question.wrap(app.console, app.size.width - 4)]
        picks = Text("   ").join(
            Text(f"{k} " * numbered(asked), "bold").append(first(o), "not bold") for k, o in choices(asked)
        )
        end = lines[-2:] if picks else lines[-3:]
        rows = [
            Text(space).append_text(x)
            for space, x in zip(["  " if end == lines else "… ", "  ", "  "], [*end, picks], strict=False)
        ]
    for x in rows:
        x.no_wrap, x.overflow = True, "ellipsis"
    return rows


# -- teams: those with the same tag ---------------------------------------------------------------
def below(*names: str) -> list[SessionInfo]:
    """All agents that these have started, and those started in turn."""
    out: list[SessionInfo] = []
    above: set[str | None] = {*names}
    while above:
        new = [s for s in app.sessions.values() if s.get("parent") in above]
        out, above = out + new, {s["name"] for s in new}
    return out


def lasted(team: Iterable[SessionInfo]) -> str:
    """How long somebody of a team was at work."""
    total = end = 0
    for a, b in sorted((x, s.get("done_at") or time.time()) for s in team if (x := s.get("began"))):
        total, end = total + max(0, b - max(a, end)), max(end, b)
    return span(total) if total else ""


def summary(team: Sequence[SessionInfo]) -> tuple[Text, Text, str]:
    """(its sign, how many work, ask and so on, what it cost with all below it)"""
    counts = Counter(map(kind, team))
    sign, colour = next(STANDS[k] for k in STANDS if counts[k])
    text = Text(", ").join(
        Text(
            f"{counts[k]} {'ask' if k == 'asks' else k}",
            colour if k in ("asks", "failed", "paused", "cut off") else "",
        )
        for k, (_, colour) in STANDS.items()
        if counts[k]
    )
    cost = sum(map(spent, [*team, *below(*(s["name"] for s in team))]))
    return Text(f"{sign} ", colour), text, f"${cost:.2f}" if cost else ""


# -- the line below the message box, and the list it opens -----------------------------------------------------------
def cut(name: str, n: int) -> str:
    """A name that is too long loses its middle: many begin alike."""
    return name if len(name) <= n else f"{name[: n // 2]}…{name[len(name) - (n - 1) // 2 :]}"


def group(sign: str, colour: str, names: list[str], bright: bool = False) -> list[Text]:
    """`◌ a  b  +3`, then the same with ever fewer names, at last only how many there are."""
    out: list[Text] = []
    for k in range(min(len(names), 12), 0, -1):
        text = Text().append(sign + " ", colour)
        for i, n in enumerate(names[:k]):
            text.append("  " * (i > 0)).append_text(
                link(
                    Text(cut(n, 24), colour if bright else "bold" if n == app.current else "dim"),
                    f"/agents {n}",
                )
            )
        out.append(text.append(f"  +{len(names) - k}" if k < len(names) else "", "dim"))
    return [*out, link(Text(f"{sign} {len(names)}", colour), "/agents")]


def shorten(text: Text, width: int, pad: bool = False) -> Text:
    """Cut a line at this width. One that was cut just there before has one ellipsis, not two."""
    text.truncate(width, overflow="ellipsis")
    if text.plain.endswith("……"):
        text.right_crop(1)
    if pad:
        text.pad_right(width - text.cell_len)
    return text


def shorter(text: Text, *widths: int) -> list[Text]:
    """The same line in several lengths."""
    return [text, *(shorten(text.copy(), n) for n in widths)]


def news(rows: Rows) -> SessionInfo | None:
    """The one that has something to tell: a conversation of yours that you are not in, an agent you asked something, or the last that has finished."""

    def yours(s: SessionInfo) -> bool:
        said_ = [b for b in app.blocks.get(s["name"], {}).values() if b["kind"] == "user"]
        return not s.get("parent") or len(said_) > 1 and not said_[-1].get("sender")

    new = [
        s
        for s, _ in rows
        if s["name"] != app.current
        and fresh(s)
        and (app.said(s["name"]) or s.get("report"))
        and (s["status"] == "done" or not s.get("parent") and kind(s) == "idle")
    ]
    new = [s for s in new if yours(s) or time.time() - (s["done_at"] or 0) < NEWS]
    return max(new, key=lambda s: (not s.get("parent"), yours(s), s["done_at"]), default=None)


def yours(mine: list[SessionInfo], k: int, root: str) -> Text:
    """k of your conversations, with the one you are in, then how many more there are and how many of them work."""
    others, busy = [s for s in mine if s["name"] != root], lambda s: kind(s) == "working"
    out = others[k - (len(mine) - len(others)) :]
    some = [s for s in mine if s not in out]
    names = [
        link(
            Text("", "yellow")
            .append_text(mark(s) if busy(s) else Text())
            .append(cut(s["name"], 24), "bold underline" if s["name"] == root else "not bold dim"),
            f"/agents {s['name']}",
        )
        for s in some
    ]
    if out:
        names.append(
            link(
                Text(f"+{len(out)}", "dim").append(
                    f" ◌ {n}" if (n := sum(map(busy, out))) else "", "not dim yellow"
                ),
                "/agents",
            )
        )
    return Text("  ").join(names)


def closed(rows: Rows, room: int) -> Text:
    """One line: your conversations if there are several, who needs you, who has something to tell, and who works. Those of other
    conversations are in it only when they need you."""
    root, all_ = app.origin(), own()
    mine = [s for s in all_ if s["name"] == root or not asleep(s)]
    kinds: dict[str, list[SessionInfo]] = {}
    family = {root, *(s["name"] for s in below(root))}
    teams = [
        t
        for t in started(rows).values()
        if t[0]["name"] in family and any(kind(s) in ("working", "waiting") for s in t)
    ]  # who needs you has a place of its own
    inside = {s["name"] for t in teams for s in t}
    inside |= {s["name"] for s in below(*inside)}
    teams = [t for t in teams if t[0]["parent"] not in inside]  # those below others are counted with them
    for s, depth in rows:
        k = kind(s)
        k = f"seen {k}" if k in ("failed", "cut off") and not fresh(s) else k
        k = (
            "background" if k == "working" and s["status"] == "background" else k
        )  # it waits, and has that sign
        if k in ("asks", "failed") or depth and s["name"] in family:
            kinds.setdefault(k, []).append(s)
    names = {
        k: [
            s["name"]
            for s in sorted(v, key=lambda s: -(s.get("done_at") or 0))
            if k in ("asks", "failed", "paused", "cut off") or s["name"] not in inside
        ]
        for k, v in kinds.items()
    }
    who: list[str] = list(
        dict.fromkeys(n for a in app.asking.values() for n in app.whose(a) if n in names.get("asks", ()))
    )
    parts: list[list[Text]] = []  # each as [the whole, shorter, …]
    question: list[Text] | None = None
    if len(mine) > 1 or root != app.current or app.session is None:
        parts.append([yours(mine, k, root) for k in range(min(len(mine), max(1, room // 3)), 0, -1)])
    if n := len(all_) - len(mine):
        parts.append([link(Text(f"{n} asleep", "dim"), "/agents")])
    if who:
        one = link(Text(f"? {cut(who[0], 24)}", "yellow"), f"/agents {who[0]}")
        text = (
            one + link(Text(": " + plain(asks(app.sessions[who[0]])["question"])), f"/agents {who[0]}")
            if who[0] != app.current
            else one
        )
        question = [
            *shorter(text, *range(86, one.cell_len + 6, -1)),
            one,
            link(Text(f"? {cut(who[0], 8)}", "yellow"), f"/agents {who[0]}"),
        ]
        parts.append(question)
        if who[1:]:
            parts.append(group("?", "yellow", who[1:], True))
    parts += [
        group(sign, colour, names[k], bright)
        for k, bright in (("failed", True), ("paused", False), ("cut off", False))
        for sign, colour in [STANDS[k]]
        if names.get(k)
    ]
    needs = len(parts)
    if new := news(rows):
        text = link(
            Text()
            .append("● ", "green")
            .append(cut(new["name"], 24), "bold" if not new.get("parent") else "dim")
            .append(f": {gist(app.said(new['name']) or new.get('report'))}", "dim"),
            f"/agents {new['name']}",
        )
        parts.append(shorter(text, 62, 40, 24))
    for t in teams:
        counts = Counter(map(kind, t))
        text = (
            Text("◌ ", "yellow")
            .append(cut(f"#{t[0]['tags'][0]}", 24))
            .append(" " + ", ".join(f"{counts[k]} {k}" for k in ("working", "waiting") if counts[k]), "dim")
        )
        parts.append(
            [
                link(x, "/agents")
                for x in (
                    text + Text(f" {lasted(t)}", "dim"),
                    text,
                    Text("◌ ", "yellow").append(cut(f"#{t[0]['tags'][0]}", 10)),
                )
            ]
        )
    parts += [
        group(sign, colour, names[k])
        for k, (sign, colour) in ((k, STANDS[k]) for k in ("working", "background", "idle"))
        if names.get(k)
    ]
    if names.get("waiting"):
        parts.append([link(Text(f"{len(names['waiting'])} waiting", "dim"), "/agents")])
    if not (teams or names.get("working") or names.get("background") or names.get("waiting")) and (
        rest := [
            f"{len(kinds[k])} {what}"
            for k, what in (
                ("seen failed", "failed"),
                ("seen cut off", "cut off"),
                ("stopped", "stopped"),
                ("done", "done"),
            )
            if k in kinds
        ]
    ):
        parts.append([link(Text(", ".join(rest), "dim"), "/agents")])
    parts = parts or [[link(Text(f"{len(rows)} conversations and agents", "dim"), "/agents")]]
    for last in [
        *reversed(parts[needs:]),
        *([question] if question else []),
        *reversed(parts[:needs]),
    ]:  # what stands first keeps its room longest, but names count more than the question
        while len(last) > 1 and sum(x[0].cell_len + 3 for x in parts) - 3 > room:
            last.pop(0)
    line = Text("   " if sum(x[0].cell_len + 3 for x in parts) - 3 <= room else "  ").join(
        x[0] for x in parts
    )
    line.no_wrap, line.overflow = True, "ellipsis"
    return line


def columns(left: Text, wide: int, models: int, model_: Text, context: str, cost: str, time_: str) -> Text:
    """A line with what stands at its right end, below each other in all lines: the model, then tokens and cost if there is room, and the time."""
    room, right = app.size.width - 3, Text()
    if models and room >= wide + models + 45:
        right.append("  ").append_text(model_)
        right.pad_right(models + 2 - right.cell_len)
    if room >= right.cell_len + 97:
        right.append(f"  {context:>5}  {cost:>6}", "dim")
    right.append(f"  {time_:>4}", "dim")
    shorten(left, max(20, room - right.cell_len), pad=True)
    return left.append_text(right)


def fits(depth: int) -> int:
    """How long a name can be, with its sign before it and the time after it."""
    return max(8, min(30, app.size.width - 2 * depth - 14))


def row(
    s: SessionInfo, depth: int, wide: int, models: int, at_work: int, mates: Sequence[SessionInfo] = ()
) -> dict[str, Any]:
    here, name = s["name"] == app.current, cut(s["name"], fits(depth))
    text = (
        Text("  " * depth)
        .append_text(mark(s))
        .append(name, "underline" if here else "")
        .append(" " * (wide - 2 * depth - len(name)))
    )
    now = doing(s)
    if begin := about(s):
        text.append("  ").append(first(begin, 48) if now else begin, "bold")
    text.append("  ").append_text(now)
    cost = spent(s)
    text = columns(
        text,
        wide,
        models,
        Text() if alike(mates) else model(s),
        count(s["context"]) if s.get("context") else "",
        f"${cost:.2f}" if cost else "",
        took(s),
    )
    # {key: (what it does, a /command or a function)}
    keys: dict[str, tuple[str, str | Callable[[], object]]] = {}
    asked = asks(s)
    picks = [(k, o) for k, o in choices(asked) if re.fullmatch("[0-9]", k)]
    for k, o in picks:
        keys[k] = (
            first(o, max(4, min(16, (app.size.width - 48) // len(picks) - 4))),
            lambda a=asked, o=o: app.answers(a, time.time()) and app.reply(a, o),
        )
    keys["@"] = "write", lambda: mention(s["name"])
    if app.said(s["name"]):
        keys["y"] = "copy answer", lambda: app.copy_answer(s["name"])
        keys["q"] = "quote", lambda: app.cite(app.said(s["name"]))
    if busy(s) or at_work or not s.get("parent") and s.get("alive"):
        keys["delete"] = (
            "stop"
            + (f" with its {at_work} agent{'s' * (at_work > 1)}" if at_work else "")
            + ", its variables go" * (not s.get("parent") and s.get("variables", False)),
            lambda: end([s["name"]], s["name"]),
        )
    else:
        keys["delete"] = "close", lambda: shut_sure([s["name"]])
    return {
        "id": s["name"],
        "text": text,
        "words": " ".join([s["name"], *(f"#{t}" for t in s.get("tags") or []), whole(s)]),
        "do": f"/agents {s['name']}",
        "keys": keys,
        "here": here,
        "more": lambda: details(s, mates),
        "needs": needs(s),
    }


def busy(s: SessionInfo) -> bool:
    """Would something end if it was stopped?"""
    return goes_on(s) and s["status"] != "idle" or bool(s.get("jobs"))


def alike(team: Sequence[SessionInfo]) -> bool:
    """Have all of a team the same model and level? Then the line of the team says it."""
    return len(team) > 1 and len({(s.get("model"), s.get("thinking")) for s in team}) == 1


def head(
    key: str, team: Sequence[SessionInfo], depth: int, wide: int, models: int, work: Counter[str | None]
) -> dict[str, Any]:
    """The line of a team."""
    sign, counts, cost = summary(team)
    tag = team[0]["tags"][0]
    name = cut(f"#{tag}", fits(depth))
    text = (
        Text("  " * depth)
        .append_text(sign)
        .append(name)
        .append(" " * (wide - 2 * depth - len(name)))
        .append("  ")
        .append_text(counts)
    )
    text = columns(text, wide, models, model(team[0]) if alike(team) else Text(), "", cost, lasted(team))
    active, more = (
        [s["name"] for s in team if busy(s) or work[s["name"]]],
        len(below(*(s["name"] for s in team))),
    )
    keys = {"@": ("write", lambda: write_to(tag, team))}
    if active:
        keys["delete"] = (
            f"stop all {len(active)}" if len(active) > 1 else f"stop {active[0]}",
            lambda: end(active, key),
        )
    else:
        keys["delete"] = f"close all {len(team)}", lambda: shut_all([s["name"] for s in team])
    facts = (
        [f"{len(team)} agents" + (f" and {more} below them" if more else "")]
        + ([model(team[0]).plain] if alike(team) else [])
        + ([cost] if cost else [])
    )
    return {
        "id": f"team {key}",
        "text": text,
        "do": None if all(map(shows, team)) and not large(team) else lambda: unfold(key, team),
        "stay": True,
        "keys": keys,
        "more": lambda: [
            Text("  task   ", "dim").append(plain(whole(team[0]), 300)),
            Text("  " + "   ".join(facts), "dim"),
        ],
    }


def finished(key: str, those: Sequence[SessionInfo], depth: int) -> dict[str, Any]:
    """The line of those that have finished and that you have seen, or of your conversations that sleep."""

    def turn() -> None:
        """Show them, or fold them again; closing the list folds them, too."""
        box.view["finished"] = box.view.get("finished", set()) ^ {key.removesuffix(OVER)}
        app.draw_panels()

    box = app.base.query_one("#dock")
    if key == OVER:  # your own
        bad = sum(map(cut_off, those))
        return {
            "id": f"team {key}",
            "text": Text(f"○ {len(those)} asleep", "dim")
            .append(f", {bad} cut off" * bool(bad), "yellow")
            .append("  " + ", ".join(s["name"] for s in those), "dim"),
            "do": turn,
            "stay": True,
            "keys": {"delete": (f"close all {len(those)}", lambda: shut_all([s["name"] for s in those]))},
        }
    bad = sum(kind(s) == "failed" for s in those)
    names = dict.fromkeys(f"#{s['tags'][0]}" if s.get("tags") else s["name"] for s in those)
    return {
        "id": f"team {key}",
        "text": Text(
            "  " * depth + f"✓ {len(those)} finished" + f", {bad} of them failed" * bool(bad), "dim"
        ),
        "do": turn,
        "stay": True,
        "keys": {"delete": (f"close all {len(those)}", lambda: shut_all([s["name"] for s in those]))},
        "more": lambda: [Text("  " + ", ".join(names), "dim")],
    }


def write_to(tag: str, team: Iterable[SessionInfo]) -> None:
    """The tag means this team only if no other in the conversation on screen has it."""
    names = [s["name"] for s in team if s["status"] not in ENDED] or [s["name"] for s in team]
    mention(*([f"#{tag}"] if set(app.named(f"#{tag}")) == {*names} else names))


def mention(*names: str) -> None:
    """Put names in front of what you are writing."""
    box = app.base.query_one("#prompt")
    there = re.sub("[:,]", " ", re.match(r"\s*(@\S+\s*)*", box.text)[0]).split()
    app.type()
    box.put("".join(f"@{n} " for n in names if f"@{n}" not in there) + box.text)


def started(rows: Rows) -> dict[str, list[SessionInfo]]:
    """{team: its members}. The tag is the team: those that one agent has started with the same tag, the first if they have several."""
    teams: dict[str, list[SessionInfo]] = {}
    for s, depth in rows:
        if depth and s.get("tags"):
            teams.setdefault(f"{s['parent']} #{s['tags'][0]}", []).append(s)
    return {k: t for k, t in teams.items() if len(t) > 1}


def needs(s: SessionInfo) -> str | None:
    """What it needs of you: that you answer, look at its failure, or let it go on. None if nothing."""
    k = kind(s)
    return k if k in ("asks", "paused") or k in ("failed", "cut off") and fresh(s) else None


def shows(s: SessionInfo) -> bool:
    """Does it work or need you, so that it has a line also in a folded team?"""
    return kind(s) in ("working", "idle") and not asleep(s) or bool(needs(s))


def large(team: Iterable[SessionInfo]) -> bool:
    return sum(kind(s) == "working" for s in team) > MANY


def lines(rows: Rows, box: Dock) -> list[Line]:
    """What has a line: every agent without a team, every team, and of its members those that work or need you, or all if it is unfolded.
    What has finished and you have seen, an agent or a whole team, with all below it, is in one line after the others of the same parent,
    and so are those of your conversations that sleep, the one used last first.
    What has a line keeps it until the list closes, so nothing moves away while you look."""
    keep, stay, teams = box.view.setdefault("keep", set()), box.view.setdefault("stay", set()), started(rows)
    keep |= {app.current, *({(box.at or [""])[-1]} - box.view.get("under", set()))}
    under_ = box.view["under"] = set[
        str
    ]()  # they have a line below that of their kind, and stay there when you go to them
    inside, up = set(), app.current
    while up in app.sessions:
        inside.add(up)
        up = app.sessions[up].get("parent")
    team = {s["name"]: k for k, t in teams.items() for s in t}
    open_ = {k: unfolded.get(k, any(x["name"] in inside for x in t)) for k, t in teams.items()}
    quiet: set[str] = set()  # members of large teams, and all below them
    for s, _ in rows:
        key = team.get(s["name"])
        if s.get("parent") in quiet or key and large(teams[key]) and not open_[key]:
            quiet.add(s["name"])
    children: dict[str | None, list[SessionInfo]] = {}
    for s, depth in reversed(rows):  # children come before their parents
        name, parent = s["name"], s.get("parent") if depth else None
        children.setdefault(parent, []).insert(0, s)
        if name in keep or (needs(s) if name in quiet else shows(s)):
            keep |= {name, parent}
        if name in keep or name in stay or kind(s) not in ENDED and not asleep(s) or fresh(s):
            stay |= {name, parent}

    def stays(s: SessionInfo) -> bool:
        return any(x["name"] in stay for x in teams.get(team.get(s["name"], ""), [s]))

    def walk(parent: str | None, depth: int, all_: bool = False) -> Iterator[Line]:
        """What is below this one; all_: also what has finished has its own line."""
        those = children.get(parent, [])
        over = [] if all_ else [s for s in those if not stays(s)]
        if parent is None:
            over = sorted(over, key=used_at, reverse=True) if len(over) > 1 else []
        yield from each([s for s in those if s not in over], depth, all_)
        if over:
            yield (
                f"{parent or ''}{OVER}",
                over + (below(*(s["name"] for s in over)) if parent else []),
                min(depth, 6),
            )
            if (parent or "") in box.view.get("finished", ()):
                under_.update(s["name"] for s in [*over, *below(*(s["name"] for s in over))])
                yield from each(over, depth + 1, True)

    def each(those: Iterable[SessionInfo], depth: int, all_: bool) -> Iterator[Line]:
        begun = set()
        for s in those:
            key = team.get(s["name"])
            if not key:
                yield None, s, min(depth, 6)
                yield from walk(s["name"], depth + 1, all_)
            elif key not in begun:
                begun.add(key)
                yield key, teams[key], min(depth, 6)
                for x in teams[key]:
                    if open_[key] or x["name"] in keep:
                        yield None, x, min(depth + 1, 6)
                        yield from walk(x["name"], depth + 2, all_ or open_[key])

    return list(walk(None, 0))


def unfold(key: str, team: Iterable[SessionInfo]) -> None:
    box = app.base.query_one("#dock")
    names = {s["name"] for s in team}
    unfolded[key] = not names <= {r["id"][1] for r in box.rows}
    if not unfolded[key]:
        box.view["keep"] = {n for n in box.view.get("keep", ()) if n not in names}
    app.draw_panels()


def look(box: Dock) -> None:
    """Once you close the list you have seen the rows that it has shown, and with a team those that have no row and have not failed.
    The agent on screen lane knows itself."""
    if app.app_focus and box.lines:
        there = {at[1] for at in box.lines if at and at[0] == "agents"}
        for k, t in started(tree()).items():
            if f"team {k}" in there:
                there |= {s["name"] for s in [*t, *below(*(s["name"] for s in t))] if kind(s) != "failed"}
        listed.update(
            {s["name"]: s["done_at"] for s in app.sessions.values() if s["name"] in there and fresh(s)}
        )
    if not box.open:
        for name, at in listed.items():
            app.send("seen", session=name, done_at=at)
        listed.clear()


def chosen(box: Dock) -> set[str] | None:
    """The agents that the open list was asked for, those with a tag or of a team, and all below them; None: every one."""
    tag, only = box.view.get("tag"), box.view.get("team")
    if tag or only:
        asked = {n for n, s in app.sessions.items() if (tag in (s.get("tags") or []) if tag else n in only)}  # ty: ignore[unsupported-operator]
        return asked | {s["name"] for s in below(*asked)}


@dock("agents")
def agents_line() -> tuple[Text | None, list[dict[str, Any]], str] | None:
    """All agents in one line; when you go there, one row for each team and each that works, with what it does now."""
    rows, box = tree(), app.base.query_one("#dock")
    if not rows:
        return None
    for s, _ in rows:
        if s.get("began") and not s.get("done_at"):
            touch(s["name"])  # its time moves on
    look(box)
    line, all_ = (
        closed(rows, box.room) if len(rows) > 1 or app.session is None else None,
        tokens(used(*app.sessions.values())) if len(rows) > 1 else "",
    )
    if not (box.open or box.fresh):  # the rows are made when somebody looks
        return line, [{"id": s["name"], "text": ""} for s, _ in rows], all_
    work, teams = under(rows), started(rows)
    if (asked := chosen(box)) is not None:
        rows = [(s, d) for s, d in rows if s["name"] in asked]
        least = min((d for _, d in rows), default=0)
        shown = [(None, s, min(d - least, 6)) for s, d in rows]
    elif box.find.words:  # also those that stand in one line with others
        shown = [(None, s, 0) for s, _ in rows]
    else:
        shown = lines(rows, box)
    mates = {s["name"]: t for k, t in teams.items() for s in t}
    named = [x for x in shown if not (x[0] or "").endswith(OVER)]
    wide = (
        0
        if app.size.width < 60
        else min(
            34,
            max((len("#" + x[0]["tags"][0] if key else x["name"]) + 2 * d for key, x, d in named), default=0),  # ty: ignore[invalid-argument-type, invalid-typed-dict-key]
        )
    )
    models = max(
        (model(x[0] if key else x).cell_len for key, x, _ in named if not key or alike(x)),  # ty: ignore[invalid-argument-type, invalid-typed-dict-key]
        default=0,
    )
    return (
        line,
        [
            finished(key, x, d)  # ty: ignore[invalid-argument-type]
            if (key or "").endswith(OVER)
            else head(key, x, d, wide, models, work)  # ty: ignore[invalid-argument-type]
            if key
            else row(
                x,  # ty: ignore[invalid-argument-type]
                d,
                wide,
                models,
                work[x["name"]],  # ty: ignore[invalid-argument-type]
                () if asked is not None else mates.get(x["name"], ()),  # ty: ignore[invalid-argument-type]
            )
            for key, x, d in shown
        ],
        all_,
    )


@dock("jobs")
def jobs_line() -> tuple[Text, list[dict[str, Any]]] | None:
    """What runs in the background of the agent on screen and of those below it, with the last that each has printed. What has ended stays
    until you close it or the agent on screen gets its next message; what ends in the others is their business. An open list has those of its agents."""
    asked = chosen(app.base.query_one("#dock"))
    s: SessionInfo = app.session or {}
    jobs = [(s, j) for j in sorted(s.get("jobs", []) + s.get("ended", []), key=lambda j: j["since"])] + [
        (s, j) for s in below(app.current) for j in s.get("jobs", [])
    ]
    if asked is not None:
        jobs = [(s, j) for s in app.sessions.values() if s["name"] in asked for j in s.get("jobs", [])]
    if not jobs:
        return None
    wide, rows, short = min(30, max(called(j).cell_len for _, j in jobs)), [], []
    for s, j in jobs:
        sign, colour = (
            ("◌", "cyan")
            if not j.get("ended")
            else ("✓", "green")
            if not j["how"]
            else ("■", "dim")
            if j["how"].startswith(("stopped", "an exit code that is not known"))
            else ("✗", "red")
        )
        last, name, whose = printed(j), called(j), "" if s is app.session else f"{s['name']}  "
        now = (
            Text()
            .append(f"{j['how']}  " if j.get("how") else "", colour)
            .append(whose, "cyan")
            .append_text(
                coloured(last[-1].strip(), "dim")
                if last
                else Text("no output" + " yet" * (not j.get("ended")), "dim")
            )
        )
        time_ = span((j.get("ended") or time.time()) - j["since"])
        shorten(name, wide)
        short.append(
            (
                colour == "red",
                Text()
                .append(f"{sign} ", colour)
                .append_text(name)
                .append(f"  {time_}  ", "dim")
                .append_text(now),
            )
        )
        text = Text().append(f"{sign} ", colour).append_text(name)
        text.pad_right(wide - name.cell_len)
        rows.append(
            {
                "id": (s["name"], j["name"]),
                "text": text.append(f"  {time_:>3}  ", "dim").append_text(now),
                "stay": True,
                "do": lambda s=s, j=j: beside(s, j),
                "more": lambda j=j, last=last: details_of(j, last),
                "keys": {
                    "y": ("copy", lambda j=j: copy_output(j)),
                    "q": ("quote", lambda j=j: quote_output(j)),
                    "delete": (
                        "close",
                        lambda s=s, j=j: app.ask("job.close", session=s["name"], name=j["name"]),
                    )
                    if j.get("ended")
                    else (
                        "stop",
                        lambda s=s, j=j: app.send(
                            "python",
                            session=s["name"],
                            text=f"me.jobs[{j['name']!r}].stop(quiet=False)",
                            quiet=True,
                        ),
                    ),
                },
            }
        )
    room = app.base.query_one("#dock").room
    short = [t for _, t in sorted(short, key=lambda x: not x[0])]  # what has failed comes first
    some = max(1, min(len(short), room // 45))
    rest = f"{len(short) - some} more" if len(short) > some else ""
    line = Text(no_wrap=True, overflow="ellipsis")
    for t in short[:some]:
        shorten(t, (room - len(rest)) // some - 3, pad=some > 1)
        line.append_text(t).append("   ")
    return line.append(rest, "dim"), rows


def named(j: dict[str, Any]) -> bool:
    """Has somebody given it a name? Else it is called like its file."""
    return os.path.splitext(os.path.basename(j["path"]))[0] != j["name"]


def called(j: dict[str, Any]) -> Text:
    """Its name, or its code if it has none."""
    if named(j):
        return Text(first(j["name"]))
    return (
        Text().append_text(highlight(first(j["title"], 200), "python" if j["kind"] == "cell" else "bash"))
        if j["title"]
        else Text(j["name"])
    )


def printed(j: dict[str, Any]) -> list[str]:
    """The last three lines of its output."""
    try:
        with open(j["path"], "rb") as f:
            f.seek(max(0, os.path.getsize(j["path"]) - 4000))
            return [x for x in settled(f.read().decode("utf-8", "replace")).splitlines() if x.strip()][-3:]
    except OSError:
        return []


def details_of(j: dict[str, Any], last: Sequence[str]) -> list[Text]:
    """Its code, since when it says nothing, and what it has printed before the last line."""
    with contextlib.suppress(OSError):
        silent = time.time() - os.path.getmtime(j["path"])
        code = (
            Text()
            .append("  " if named(j) else f"  {j['name']}  ", "dim")
            .append_text(highlight(first(j["title"], 200), "python" if j["kind"] == "cell" else "bash"))
        )
        if not j.get("ended") and silent > QUIET:
            code = Text().append(f"  quiet {span(silent)}", "yellow").append_text(code)
        return [code, *(Text("  ").append_text(coloured(x, "dim")) for x in last[:-1])]
    return [Text("  its output has been deleted", "dim")]


def copy_output(j: dict[str, Any]) -> None:
    """Of an output that is too long for a clipboard, the name of its file."""
    if (size := os.path.getsize(j["path"])) > COPIED:
        app.copy_to_clipboard(j["path"])
        return app.notify(
            f"{size / 1e6:.0f} MB are too much to copy; you have copied the name of the file: {j['path']}",
            timeout=10,
        )
    with open(j["path"], errors="replace") as f:
        app.copy_to_clipboard(settled(f.read()), "copied")


def quote_output(j: dict[str, Any]) -> None:
    """Which one it is, and the end of its output: the agent can read the rest."""
    how = f", {j['how'] or 'done'}" if j.get("ended") else ""
    lines = [ESCAPE.sub("", x) for x in printed(j)]
    app.cite("\n".join([f"job {first(j['name'])}{how}, {j['path']}", *lines]))


@dock("pane")
def pane_line() -> tuple[Text, list[dict[str, Any]]] | None:
    """What agents and plugins show; enter opens it in the place of the conversation."""
    return app.pane.line()


def beside(s: SessionInfo, j: dict[str, Any]) -> None:
    """The output of a job of this agent, which it follows until you leave it."""
    whose = "" if s["name"] == app.current else f"{s['name']}: "
    app.pane.again(name := f"job {whose}{first(j['name'])}", passing=True)
    app.send("show", path=j["path"], name=name, passing=True)


# -- a question of the agent on screen --------------------------------------------------------------------------------
@panel("question", "bottom")
def question() -> Text | None:
    """Directly above the message box. If it is long, or the window is low, its text gives way to the choices; /answer shows all of it."""
    a, box = app.question(app.current), app.base.query_one("#prompt")
    if a is None:
        return (
            Text("the question is gone; what you are writing will be a message", "dim")
            if box.began in app.gone
            else None
        )
    wide, room = app.size.width - 3, max(3, app.lines_left("#dock") - 3)
    text = Text(a["question"].strip(), "yellow")
    picks: list[Text] = []
    for i, o in enumerate(a.get("options") or []):
        picks.append(
            link(
                Text(f"{i + 1} " * numbered(a), "bold") + Text(first(o, 10**4), "not bold"),
                f"/answer #{a['id']} {i + 1}",
            )
        )
    if box.sign == "!" or box.sign == ">" and box.text[1:2] != " ":
        picks.append(Text(f"{box.sign} runs it; as an answer: /answer {box.sign}…", "dim"))
    elif box.began and not app.answers(a, box.began):
        picks.append(Text("what you are writing stays a message", "dim"))
    elif a.get("free") or not a.get("options"):
        picks.append(Text("or write your answer" if picks else "write your answer", "dim"))
    if a.get("maybe"):
        picks.append(Text(first(f"asked by {' or '.join(app.whose(a))}", 60), "dim"))
    rows: list[Text] = []
    short = sum(len(x.wrap(app.console, wide)) for x in picks) > max(
        room - 2, app.size.height // 3
    )  # no room for all of the long ones
    for x in picks:  # one that is longer than a line begins a line
        if rows and rows[-1].cell_len + 3 + x.cell_len <= wide:
            rows[-1].append("   ").append_text(x)
        else:
            rows += [shorten(x, wide)] if short else x.wrap(app.console, wide)
    if "\n" not in text.plain and len(rows) < 2 and text.cell_len + 3 + sum(x.cell_len for x in rows) <= wide:
        return Text("   ").join([text, *rows])
    text, more, field = (
        [*text.wrap(app.console, wide)],
        link(Text("… all of it: /answer", "dim underline"), "/answer"),
        "field" in a,
    )  # the name of a field is at the end
    if short or len(text[:2]) + len(rows) > room:
        rows = rows[: room - 2]
        some = max(1, min(2, room - 1 - len(rows)))
        text, rows = text[-some:] if field else text[:some], [*rows, more]
    elif len(text) > (most := min(room - len(rows), max(3, app.size.height // 5 - len(rows)))):
        text = [more, *text[1 - most :]] if field else [*text[: most - 1], more]
    return Text("\n").join([*text, *rows])


@command(
    "answer", "answer the question above the message box: /answer [number or text]; alone it shows all of it"
)
async def answer(args: str) -> None:
    a = app.question(app.current)
    if args.startswith("#"):  # a link, which means this question and no other, and the place of a choice
        name, _, n = args[1:].partition(" ")
        if a := app.asking.get(name):
            return app.reply(a, a["options"][int(n) - 1])
        return app.notify("this question is no longer open")
    if a is None:
        asks = [n for n in app.sessions if app.question(n)]
        app.notify(
            f"{app.current} asks nothing"
            + (f"; {', '.join(asks)} does" if len(asks) == 1 else f"; {', '.join(asks)} do" if asks else "")
        )
    elif not args:
        app.show_whole(a)
    elif not app.answer(a, args):
        raise RuntimeError(app.wants(a))


# -- agents in the conversation of the one that started them ---------------------------------------------------------------
def together(b: BlockInfo) -> list[BlockInfo]:
    """The agents that were started one directly after the other, by one call."""
    every: list[BlockInfo] = list(app.blocks.get(app.current, {}).values())
    i = j = next((n for n, x in enumerate(every) if x is b), -1)
    if i < 0:
        return [b]
    while i and every[i - 1]["kind"] == "agent":
        i -= 1
    while j + 1 < len(every) and every[j + 1]["kind"] == "agent":
        j += 1
    return every[i : j + 1]


def title(b: BlockInfo) -> Text:
    s = app.sessions.get(b["name"])
    if s is None:  # from an earlier run
        out = Text.assemble(("● ", "dim"), (b["name"], "bold"), "  ", (plain(b.get("task")), "dim"))
    else:
        out = (
            mark(s)
            .append(s["name"], "bold")
            .append(f"  {took(s)}".rstrip() + "  ", "dim")
            .append_text(doing(s))
        )
    out = link(out, f"/agents {b['name']}")
    out.no_wrap, out.overflow = True, "ellipsis"
    return out


def inside(b: BlockInfo) -> Group:
    """The task, and the full answer; while it works, its last five calls."""
    s, last = app.sessions.get(b["name"]), app.said(b["name"])
    parts = [Text(b.get("task") or "", "italic")]
    if s and s["status"] == "done" and last:
        return Group(*parts, Marked(last))
    for x in [x for x in app.blocks.get(b["name"], {}).values() if x["kind"] == "tool"][-5:]:
        parts.append(Text(f"{MARKS.get(x.get('state'), '●')} ", "dim").append_text(headline(x)))
    return Group(*parts)


class Members:
    """The tasks and answers of many, made only when somebody unfolds them."""

    def __init__(self, run: Sequence[BlockInfo]) -> None:
        self.run = run

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for x in self.run:
            yield title(x)
            yield Padding(inside(x), (0, 0, 1, 2))


@render("agent", fold=True)
def card(b: BlockInfo) -> tuple[None, None] | tuple[Text, Padding] | tuple[Text, Padding, bool, Group]:
    """An agent. Many of one call are one block: the first draws them all, the others nothing."""
    run = together(b)
    lead = cards[b["name"]] = run[0] if len(run) > CARDS else b
    if lead is not b:
        return None, None
    if len(run) <= CARDS:
        b["md"] = app.said(b["name"]) or b.get("task", "")  # what y copies and q quotes
        return title(b), Padding(inside(b), (0, 0, 0, 2))
    b["md"] = "\n\n".join(f"## {x['name']}\n\n{app.said(x['name']) or x.get('task')}" for x in run)
    every = [app.sessions[x["name"]] for x in run if x["name"] in app.sessions]
    head = Text("● ", "dim").append(f"{len(run)} agents", "bold")
    if every:
        sign, counts, cost = summary(every)
        tags_ = {(s.get("tags") or [""])[0] for s in every}
        head = (
            sign.append(
                f"#{tags_.pop()}" if len(tags_) == 1 and "" not in tags_ else f"{len(run)} agents", "bold"
            )
            .append(f"  {lasted(every)}  ", "dim")
            .append_text(counts)
            .append(f"  {cost}", "dim")
        )
    head = link(head, f"/agents team {b['name']}")
    head.no_wrap, head.overflow = True, "ellipsis"
    shown = [
        x
        for k in ("asks", "failed", "working")
        for x in run
        if x["name"] in app.sessions and kind(app.sessions[x["name"]]) == k
    ][:6]
    return (
        head,
        Padding(Members(run), (0, 0, 0, 2)),
        True,
        Group(head, *(Text("  ", no_wrap=True, overflow="ellipsis").append_text(title(x)) for x in shown)),
    )


def touch(name: str) -> None:
    if name in cards:
        app.dirty[cards[name]["id"]] = cards[name]


@on("block")
@on("session")
@on("delta")
def follow(m: Request) -> None:
    name: str = m["session"]["name"] if isinstance(m.get("session"), dict) else m.get("session")  # ty: ignore[invalid-assignment]
    if m["op"] in ("block", "delta"):
        signs[name] = time.time()
    if m["op"] != "delta":
        touch(name)
    if m["op"] == "block" and m["block"].get("kind") == "agent" and name == app.current:  # it may join others
        app.dirty.update({x["id"]: x for x in together(app.blocks[name][m["block"]["id"]])})


@on("gone")
def gone(m: Request) -> None:
    name = m["name"]
    for d in (cards, signs, listed):
        d.pop(name, None)
    for k in [k for k in unfolded if k.startswith(f"{name} #")]:
        del unfolded[k]


@on("renamed")
def renamed(m: Request) -> None:
    old, new = m["old"], m["new"]
    for d in (cards, signs, listed):
        if old in d:
            d[new] = d.pop(old)  # ty: ignore[invalid-assignment]
    for k in [k for k in unfolded if k.startswith(f"{old} #")]:
        unfolded[new + k[len(old) :]] = unfolded.pop(k)
    box, put = (
        app.base.query_one("#dock"),
        lambda x: tuple(map(put, x)) if isinstance(x, tuple) else new if x == old else x,
    )
    box.at, box.view = (
        put(box.at),
        {k: {*map(put, v)} if isinstance(v, set) else v for k, v in box.view.items()},
    )


@on("ask")
@on("asked")
def answered(m: Request) -> None:
    for name in list(cards):
        touch(name)


# -- going from one to another ------------------------------------------------------------------------------
async def step(n: int) -> None:
    """To the next one that the same agent has started, or of your own; if there is none, to any other."""
    names = [s["name"] for s, _ in tree()]
    if app.session is None:
        return await up()
    beside = [n for n in names if app.sessions[n].get("parent") == app.session.get("parent")]
    names = beside if len(beside) > 1 else names
    if len(names) > 1:
        await app.show_session(names[(names.index(app.current) + n) % len(names)])


async def up() -> None:
    if (
        to := app.before(app.current)
        if app.session is None
        else app.session.get("parent") in app.sessions and app.session["parent"]
    ):
        await app.show_session(to)
    elif app.lanes:
        await app.sleep()


key("ctrl+pagedown", "next agent beside this one")(lambda: step(1))
key("ctrl+pageup", "previous agent beside this one")(lambda: step(-1))
key(
    "left",
    "back to the agent that started this one"
    + ", and from a conversation of yours to `lanes`" * bool(getattr(app, "lanes", False)),
    typing=True,
)(lambda: up())


LARGE = ("table", "chart", "curves", "page", "picture")  # what enter shows on the whole screen


@key(
    "enter",
    "fold or unfold the block; on an agent, a table or a visual, open it",
    short=lambda: (
        "open"
        if app.here() and (app.here().folded or app.here().data["kind"] in ("agent", *LARGE))
        else "fold"
    ),
)
def enter() -> None:
    b = (w := app.chosen()) and w.data
    if b and b["kind"] in LARGE:
        app.pane.open(b)
    elif not b or b["kind"] != "agent":
        app.fold()
    else:
        app.run_command(f"/agents team {b['name']}" if len(together(b)) > CARDS else f"/agents {b['name']}")


def others(before: Sequence[str]) -> dict[str, str]:
    """What can follow /agents, /pause and /stop."""
    return {n: how for n, how in app.known().items() if n != app.current and n not in before}


@command(
    "agents", "the list of agents, one of them, or those with a tag: /agents [name | #tag]", words=others
)
async def agents(args: str) -> None:
    args, box = (
        "" if args == "all" and args not in app.sessions else args.lstrip("@"),
        app.base.query_one("#dock"),
    )
    if not client.several(args, app.sessions) and (names := app.named(args)):
        await app.show_session(names[0])
    elif args[:5] == "team " and args[5:] in cards:  # from its block
        box.enter(team={b["name"] for b in together(cards[args[5:]])})
    elif args and not (
        args[0] == "#" and any(args[1:] in (s.get("tags") or []) for s in app.sessions.values())
    ):  # as the list, of all conversations
        app.notify(f"no agent {args}; there are {', '.join(app.known())}", severity="error")
    elif len(app.sessions) < 2:
        app.notify("there are no other agents; /new opens another conversation of your own")
    else:
        box.enter(tag=args[1:])


# -- steering ----------------------------------------------------------------------------------------------------
def who(args: str, own: bool = True) -> list[str]:
    """The agents a command is about; without a name the one on screen. "all" is this conversation with all its agents; own=False: only these."""
    out: list[str] = []
    work = under(tree())
    for w in args.replace(",", " ").split() or [app.current]:
        w = w.lstrip("@")
        names = app.named(w)
        one = not client.several(w, app.sessions)
        if w == "all" and own:
            names = [app.origin(), *names]
        if w == "all" and not own:
            names = [n for n in names or () if n != app.origin()]
        if w == "all" and not own and not below(app.origin()):
            raise RuntimeError(f"{app.origin()} has no agents")
        if not names and w != "all" and not app.tagged(w):
            raise RuntimeError(f"no agent {w}; there are {', '.join(app.known())}")
        out += [
            n
            for n in names
            if n not in out
            and (one or n == app.origin() or app.sessions[n]["status"] not in ENDED or work[n])
        ]
    if not out:
        raise RuntimeError("all of them have finished")
    return out


@command(
    "close",
    "close what is open from the pane, else the conversation or agents, with those below them: /close [names]; the history (ctrl+r, tab) has them",
    words=others,
)
async def close(args: str) -> None:
    if not args and app.pane.large:  # what you see
        return app.pane.close(app.pane.large)
    names = [x.lstrip("@") for x in args.replace(",", " ").split()] or [app.current]
    if unknown := [n for n in names if n not in app.sessions]:
        raise RuntimeError(f"no agent {unknown[0]}; there are {', '.join(app.known())}")
    await shut_sure(names, f"/close {args}".strip())


async def shut_sure(names: Sequence[str], line: str = "") -> None:
    if await sure(names, " ".join(names), line):
        await shut(*names)


async def shut_all(names: Sequence[str]) -> None:
    """Close several that have ended, or sleep, which a second press confirms."""
    if await app.again.pressed(("close", *names)):
        return await shut(*names)
    once_more(f"to close all {len(names)}", names, "")


async def shut(*names: str) -> None:
    """Close agents, with those below them. What you look at goes on with the one above, or with another conversation."""
    gone = {*names, *(s["name"] for s in below(*names))}
    to = app.sessions.get(app.current, {}).get("parent")
    while to in gone:
        to = app.sessions[to].get("parent")
    app.closing |= gone
    top, kept = [n for n in names if not app.sessions[n].get("parent")], used_at(app.sessions[names[0]]) > 0
    box = app.base.query_one("#dock")
    if app.current in gone and (to := to or app.before(app.origin())):
        await app.show_session(to, stay=box.has_focus)
    under_ = {s["name"] for s in below(*names)}
    try:
        got = await asyncio.gather(
            *(app.ask("end", session=n, another=True) for n in names if n not in under_)
        )
        if new := next((r["new"] for r in got if r.get("new")), None):
            await app.show_session(new, stay=box.has_focus)
    finally:
        app.closing -= gone
    ended = " and ".join(
        f"{n} {x}{'s' * (n != 1)}" for x in ("agent", "job") if (n := sum(r.get(f"{x}s", 0) for r in got))
    )
    what = names[0] if len(names) == 1 else f"{len(names)} agents"
    found = "; the history (ctrl+r, tab) has " if top else "; search the history (ctrl+r, tab) for "
    app.notify(
        f"{what} {'is' if len(names) == 1 else 'are'} closed{f', and {ended} ended' if ended else ''}"
        + (found + ("it" if len(names) == 1 else "them")) * kept
    )


@command(
    "name",
    "another name for the agent on screen, or for one that you name: /name [agent] new-name",
    words=lambda before: {} if before else {n: s["status"] for n, s in app.sessions.items()},
)
async def name(args: str) -> None:
    *old, new = [w.lstrip("@") for w in args.split()] or [""]
    if not new or len(old) > 1:
        raise RuntimeError("Usage: /name new-name, or /name agent new-name")
    old = old[0] if old else app.current
    if old not in app.sessions:
        raise RuntimeError(f"no agent {old}; there are {', '.join(app.sessions)}")
    app.notify(f"{old} is called {(await app.ask('name', session=old, name=new))['name']} now")


def more(names: Sequence[str]) -> list[str]:
    """What has not finished below these."""
    return [s["name"] for s in below(*names) if goes_on(s) and s["name"] not in names]


def once_more(what: str, names: Sequence[str], line: str, jobs: Sequence[str] = ()) -> None:
    """Say what a second press is for. A command that you typed stands in the box again; what you type now replaces it."""
    some = lambda x: f": {', '.join(x[:5])}{f' and {len(x) - 5} more' * (len(x) > 5)}" if x else ""
    ends = f"; this ends {len(jobs)} job{'s' * (len(jobs) > 1)}{some(jobs)}" if jobs else ""
    text = f"{'enter' if line else 'delete'} again {what}{some(names)}{ends}"
    if all(n.message != text for n in app._notifications):  # a key that is held down says it once
        app.notify(text, timeout=app.again.SECONDS)
    if line:
        app.begin(line)
        app.base.query_one("#prompt").select_all()


async def sure(names: Sequence[str], asked: str, line: str = "") -> bool:
    """Whether to end these and all below them. One press ends one agent; if more is lost with it, it says so, and a second one for
    what was `asked` does it."""
    gone = [*names, *more(names)]
    try:
        jobs = (await app.ask("beside", names=gone))["jobs"]
    except RuntimeError:  # an older lane, which this window has joined
        jobs = [j["name"] for n in gone for j in app.sessions[n].get("jobs") or []]
    known = {j["name"]: called(j).plain for n in gone for j in app.sessions[n].get("jobs") or []}
    jobs = [first(known.get(j, j), 48) for j in jobs]
    top = client.origin(names[0], app.sessions)
    few = len(gone) < 2 or {*gone} <= {*re.findall(r"[\w-]+", line)}  # you have typed each of them
    if few and not jobs or await app.again.pressed(("end", app.origin(), asked)):
        return True
    agents = any(app.sessions[x].get("parent") for x in names)
    every = {s["name"] for s in below(top) if goes_on(s)}
    if len(gone) < 2:
        whom = names[0]
    elif (n := len({client.origin(x, app.sessions) for x in names})) > 1:
        whom = f"{len(gone)} agents" if agents else f"{n} conversations"
    elif not every <= {*gone}:
        whom = f"{len(gone)} agents"
    elif top in gone:
        whom = f"{top} and all its {len(every)} agents".replace(" 1 agents", " agent")
    else:
        whom = f"all {len(gone)} agents of {top}"
    how = "close" if line.startswith("/close") else "stop"
    once_more(f"to {how} {whom}", [n for n in gone if n not in whom.split()], line, jobs)
    return False


async def end(names: Sequence[str], asked: str, line: str = "") -> None:
    if await sure(names, asked, line):
        under_ = {
            s["name"] for s in below(*names)
        }  # they end with these, so that no end is news for one that ends, too
        await asyncio.gather(*(app.ask("agent.stop", session=n) for n in names if n not in under_))


@command(
    "pause",
    "hold agents back until you write to them: /pause [names | #tag | all]; again for those below them",
    words=others,
)
async def pause(args: str) -> None:
    names = who(args)
    its = more(names)
    if its and not await app.again.pressed(("pause", *names)):
        once_more("to pause those below, too", its, f"/pause {args}".strip())
        its = []
    for n in (*names, *its):
        app.send("stop", session=n, hold=True)


@command(
    "stop",
    "end agents and all that are below them: /stop [names | #tag | all]; they stay listed",
    words=others,
)
async def stop(args: str) -> None:
    names = who(args, own=False)
    await end(names, args, f"/stop {args}".strip())


@command(
    "restart",
    "a new interpreter; conversation and jobs stay: /restart [names | #tag | all], or all of lane: /restart lane",
    words=lambda before: others(before) | ({} if before else {"lane": "lane itself, after an update"}),
)
async def restart(args: str) -> None:
    if args.strip() == "lane":
        return await restart_lane()
    for n in who(args):
        app.send("restart", session=n)


async def restart_lane() -> None:
    """Asks first, as it ends what is only in memory."""
    r = await app.ask("restart_all", dry=True)
    its = Counter([*r["jobs"], *r["made"], *r["programs"]])  # of many agents
    ends = ["variables", *(f"{n} × {x}" if n > 1 else x for x, n in its.items())]
    if await app.pick(
        f"Restart lane? Conversations, agents and shell jobs go on.\nThis ends: {', '.join(ends)}.",
        [(True, "restart"), (False, "no")],
        search=False,
    ):
        app.notify("trying whether lane starts …", timeout=30)
        await app.ask("restart_all")
