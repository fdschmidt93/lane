"""Subagents: what each one is doing, a click to look inside, and ways to steer them. A plugin like defaults.py."""
import asyncio
import contextlib
import functools
import json
import os
import re
import time
from collections import Counter

from rich.console import Group
from rich.padding import Padding
from rich.text import Text

from lane.ui.api import app, command, dock, key, link, on, panel, render
from lane.ui.app import LEVELS
from lane.ui.code import Marked, coloured, highlight, settled
from lane.ui.defaults import ENDED, MARKS, count, delayed, first, headline, parsed, spent, span, tokens, used, waits

COLOUR = {"working": "yellow", "idle": "cyan", "failed": "red", "paused": "magenta", "stopped": "red", "frozen": "red", "waiting": "dim", "starting": "dim"}
KINDS = {"asks": "yellow", "failed": "red", "paused": "magenta", "working": "", "idle": "", "waiting": "", "stopped": "", "done": ""}  # and the colour of their number
CARDS = 8  # more agents than this from one call are one block in the conversation
MANY = 12  # of a team with more at work than this only those have a line that need you, until you unfold it
NEWS, QUIET = 20, 120  # seconds: how long the closed line tells what an agent has found; after how long without a sign it is called quiet
cards = {}  # agent → the block that shows it in the conversation of the agent that started it
signs = {}  # agent → when something last came from it
listed = {}  # agent → when the work ended of which the open list has shown the end
unfolded = {}  # team → whether you want its rows; without an entry only while you are inside


# -- about one agent -------------------------------------------------------------------------------------------
def tree():
    """[(session, depth)], each agent below the one that started it, in the order in which they were started."""
    below = {}
    for s in app.sessions.values():
        below.setdefault(s["parent"] if s.get("parent") in app.sessions else None, []).append(s)

    def walk(parent, depth):
        for s in below.pop(parent, ()):
            yield s, depth
            yield from walk(s["name"], depth + 1)

    return list(walk(None, 0))


def own():
    """Your own conversations, those that no agent has started."""
    return [s for s, depth in tree() if not depth]


def under(rows):
    """{agent: how many it started, and those started in turn, that have not ended}; rows as from tree()."""
    out = Counter()
    for s, _ in reversed(rows):  # children come before their parents
        out[s.get("parent")] += out[s["name"]] + (s["status"] not in ENDED)
    return out


def asks(s):
    """The question of an agent, or None."""
    return next((a for a in app.asking.values() if s["name"] in app.whose(a)), None)


def choices(a):
    """[(what you type for it, choice)] of a question that can be answered from the list. A page to open shows where it leads only below the list."""
    return [(str(i + 1) if app.numbered(a) else o.strip(), o) for i, o in enumerate(a.get("options") or [])] if a and not a.get("sign") else []


def kind(s):
    """What matters about an agent: asks, failed, paused, working, idle, waiting, done or stopped."""
    if asks(s):
        return "asks"
    return "working" if s["status"] in ("starting", "frozen") or s["status"] == "idle" and s.get("waiting") else s["status"]


def took(s):
    """How long it has worked. The time stands still when it has finished."""
    return span((s.get("done_at") or time.time()) - s["began"]) if s.get("began") else ""


def plain(text, n=200):
    """The first line that says something, without the signs of Markdown."""
    line = next((x for x in str(text or "").splitlines() if re.search(r"\w", x) and not x.strip().startswith("```")), "")
    line = re.sub(r"^\s*(#+|>|[-*+]|\d+\.)\s+", "", line)
    return first(re.sub(r"\*\*|`", "", re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", line)), n)


def level(s):
    """(how much an agent thinks, its colour, that of the line above the message); nothing if its model has no levels."""
    now = s.get("thinking") if len(s.get("levels") or []) > 1 else None
    return now, LEVELS.get(now, "").removeprefix("ansi_")


def mark(s):
    """The shape says how an agent is, the colour how much it thinks, unless it needs you."""
    colour = COLOUR.get(s["status"], "green")
    return Text().append("? ", "bold yellow") if asks(s) else Text().append(MARKS.get(s["status"], "●") + " ", colour if colour == "red" else level(s)[1] or colour)


def model(s):
    """`glm-5.4 • high`"""
    now, colour = level(s)
    return Text().append(first((s.get("model") or "no model").rsplit("/", 1)[-1], 28), "dim").append(" • " if now else "", "dim").append(now or "", colour)


def tags(s):
    return Text(" ").join(link(Text(f"#{t}", "dim"), f"/agents #{t}") for t in s.get("tags") or [])


def said(name):
    """The last thing an agent said, as it wrote it."""
    return next((b["md"] for b in reversed(app.blocks.get(name, {}).values()) if b["kind"] == "text" and b.get("md")), "")


def doing(s):
    """What an agent is doing right now, or how it ended, in one line; before it what you wrote and it has not read yet."""
    unread = next((b["text"] for b in app.unread(s["name"]) if not b.get("sender")), "")
    return Text().append(f"› {plain(unread, 40)}  " if unread else "", "cyan").append_text(does(s))


def does(s):
    what, status = asks(s), s["status"]
    if what:
        return Text(plain(what["question"]), "yellow")
    if status == "failed":
        return Text(plain(s.get("report")) or "failed", "red")
    if status in ("done", "stopped"):
        return Text(gist(said(s["name"]) if status == "done" and said(s["name"]) else s.get("report")) or status, "dim")
    if status == "idle":
        asking = sum(1 for x in below(s["name"]) if asks(x))
        return Text(waits(s) + (f", {asking} ask{'s' * (asking == 1)}" if asking else "") if s.get("waiting") else "" if about(s) else "idle", "dim")
    if status != "working":
        return Text({"waiting": "waits for a free place", "paused": "paused; write to it to go on"}.get(status, status), "dim")
    b = next((b for b in reversed(app.blocks.get(s["name"], {}).values()) if b["kind"] in ("tool", "text", "notice")), {"kind": ""})
    silent = time.time() - signs.setdefault(s["name"], time.time())
    out = Text().append(f"quiet {span(silent)}  " if silent > QUIET else "", "yellow")
    if b["kind"] == "tool":
        return out.append({"bash": "$ ", "python": "> "}.get(b.get("tool"), ""), "dim").append_text(headline(b))
    thought = plain("\n".join(reversed((b.get("reasoning") or "").splitlines())))  # its last line
    return out.append(plain(delayed(b) or b.get("text")) or ("writes a call" if b.get("tool") else plain(b.get("md")) or thought or "thinks"), "dim" if not thought or b.get("md") else "dim italic")


def whose(b):
    """What the ids of the conversation begin with in which a block was made: a copy has those of another one."""
    return b["id"].rsplit("-", 2)[0]


def about(s):
    """How a conversation of yours began, or how a copy went on: that tells it from the others."""
    said_ = [] if s.get("parent") else [b for b in app.blocks.get(s["name"], {}).values() if b["kind"] == "user" and b.get("text")]
    return plain(next((b["text"] for b in said_ if whose(b) == s.get("ids", s["name"])), said_[0]["text"] if said_ else ""))


def outline(value):
    """A result with fields in one line: how many entries a list has, then the texts."""
    if isinstance(value, list):
        return f"{len(value)} entr{'y' if len(value) == 1 else 'ies'}"
    rows = [f"{k}: {len(v) if isinstance(v, (list, dict)) else plain(v) if isinstance(v, str) else json.dumps(v)}" for k, v in sorted(value.items(), key=lambda x: isinstance(x[1], str))]
    return " · ".join(rows)


def gist(text, n=200):
    """The beginning of a text as one line: a heading alone says little."""
    if value := parsed(text):
        return first(outline(value), n)
    lines = [x for x in str(text or "").splitlines()[:30] if x.strip()]
    return first(" · ".join(x for x in map(plain, [x for x in lines if x[0] not in "#|"] or lines) if x), n)


def whole(s):
    """The task of an agent. A session has only the beginning."""
    return next((b.get("text") for b in app.blocks.get(s["name"], {}).values() if b["kind"] == "user" and b.get("text")), None) or s.get("task") or ""


@functools.lru_cache(1000)
def telling(task, others):
    """The line of a task that has the most words the tasks of the others do not have: many begin alike."""
    known = {w for x in others for w in re.findall(r"\w+", x)}
    best = max(task.splitlines() or [""], key=lambda x: len(set(re.findall(r"\w+", x)) - known))
    return plain(best if set(re.findall(r"\w+", best)) - known else task, 300)


def details(s, mates=()):
    """Three lines about the selected agent."""
    asked, failed, blocks = asks(s), s["status"] == "failed" or "error" in s, app.blocks.get(s["name"], {}).values()
    calls = sum(b["kind"] == "tool" for b in blocks)
    facts = [tokens(used(s)), f"{calls} call{'s' * (calls != 1)}"] + ([f"ended {span(time.time() - s['done_at'])} ago"] if s["status"] in ENDED and s.get("done_at") else [])
    if there := [b["pane"] for b in app.pinned.get(s["name"], {}).values() if not b.get("closed")]:
        facts.append("in its pane: " + ", ".join(there))
    if s.get("parent"):
        task = telling(whole(s), tuple(whole(x) for x in mates if x is not s))
    else:
        task = plain(next((b.get("text") for b in reversed(blocks) if b["kind"] == "user"), ""), 300)
    last = "" if asked else str(s.get("report")) if failed else said(s["name"])
    rows = [Text().append("  task   ", "dim").append_text(tags(s)).append(" " if s.get("tags") else "").append(task),
            Text().append("  error  " if failed else "  said   ", "dim").append(gist(last, 300) or "nothing yet", "red" if failed else ""),
            Text("  " + "   ".join(facts), "dim")]
    if asked:  # you can answer from here
        question = Text(" ".join(asked["question"].split()), "yellow")
        lines = [*question.wrap(app.console, app.size.width - 4)]
        picks = Text("   ").join(Text(f"{k} " * app.numbered(asked), "bold").append(first(o), "not bold") for k, o in choices(asked))
        end = lines[-2:] if picks else lines[-3:]
        rows = [Text(space).append_text(x) for space, x in zip(["  " if end == lines else "… ", "  ", "  "], [*end, picks], strict=False)]
    for x in rows:
        x.no_wrap, x.overflow = True, "ellipsis"
    return rows


# -- teams: those with the same tag ---------------------------------------------------------------
def below(*names):
    """All agents that these have started, and those started in turn."""
    out, names = [], {*names}
    while names:
        new = [s for s in app.sessions.values() if s.get("parent") in names]
        out, names = out + new, {s["name"] for s in new}
    return out


def lasted(team):
    """How long somebody of a team was at work."""
    total = end = 0
    for a, b in sorted((s["began"], s.get("done_at") or time.time()) for s in team if s.get("began")):
        total, end = total + max(0, b - max(a, end)), max(end, b)
    return span(total) if total else ""


def summary(team):
    """(its sign, how many work, ask and so on, what it cost with all below it)"""
    counts = Counter(map(kind, team))
    busy = any(s["status"] not in ENDED for s in team)
    sign = Text("? ", "bold yellow") if counts["asks"] else Text("◌ ", "yellow") if busy else Text("● ", "green")
    text = Text(", ").join(Text(f"{counts[k]} {'ask' if k == 'asks' else k}", colour) for k, colour in KINDS.items() if counts[k])
    cost = sum(map(spent, [*team, *below(*(s["name"] for s in team))]))
    return sign, text, f"${cost:.2f}" if cost else ""


# -- the line below the message box, and the list it opens -----------------------------------------------------------
def cut(name, n):
    """A name that is too long loses its middle: many begin alike."""
    return name if len(name) <= n else f"{name[: n // 2]}…{name[len(name) - (n - 1) // 2 :]}"


def group(sign, colour, names, bright=False):
    """`◌ a  b  +3`, then the same with ever fewer names, at last only how many there are."""
    out = []
    for k in range(min(len(names), 12), 0, -1):
        text = Text().append(sign + " ", colour)
        for i, n in enumerate(names[:k]):
            text.append("  " * (i > 0)).append_text(link(Text(cut(n, 24), colour if bright else "bold" if n == app.current else "dim"), f"/agents {n}"))
        out.append(text.append(f"  +{len(names) - k}" if k < len(names) else "", "dim"))
    return [*out, link(Text(f"{sign} {len(names)}", colour), "/agents")]


def shorten(text, width, pad=False):
    """Cut a line at this width. One that was cut just there before has one ellipsis, not two."""
    text.truncate(width, overflow="ellipsis")
    if text.plain.endswith("……"):
        text.right_crop(1)
    if pad:
        text.pad_right(width - text.cell_len)
    return text


def shorter(text, *widths):
    """The same line in several lengths."""
    return [text, *(shorten(text.copy(), n) for n in widths)]


def fresh(s):
    """Has it ended, and you have not seen it yet?"""
    return bool(s.get("done_at") and s["done_at"] > s.get("seen", 0))


def news(rows):
    """The one that has something to tell: a conversation of yours that you are not in, an agent you asked something, or the last that has finished."""
    def yours(s):
        said_ = [b for b in app.blocks.get(s["name"], {}).values() if b["kind"] == "user"]
        return not s.get("parent") or len(said_) > 1 and not said_[-1].get("sender")

    new = [s for s, _ in rows if s["name"] != app.current and fresh(s) and (said(s["name"]) or s.get("report")) and (s["status"] == "done" or not s.get("parent") and kind(s) == "idle")]
    new = [s for s in new if yours(s) or time.time() - s["done_at"] < NEWS]
    return max(new, key=lambda s: (not s.get("parent"), yours(s), s["done_at"]), default=None)


def yours(mine, k, root):
    """k of your conversations, with the one you are in, then how many more there are and how many of them work."""
    others, busy = [s for s in mine if s["name"] != root], lambda s: kind(s) == "working"
    out = others[k - (len(mine) - len(others)) :]
    some = [s for s in mine if s not in out]
    names = [link(Text("◌ " if busy(s) else "", "yellow").append(cut(s["name"], 24), "bold underline" if s["name"] == root else "not bold dim"), f"/agents {s['name']}") for s in some]
    if out:
        names.append(link(Text(f"+{len(out)}", "dim").append(f" ◌ {n}" if (n := sum(map(busy, out))) else "", "not dim yellow"), "/agents"))
    return Text("  ").join(names)


def closed(rows, room):
    """One line: your conversations if there are several, who needs you, who has something to tell, and who works. Those of other
    conversations are in it only when they need you."""
    root, mine, kinds = app.origin(), own(), {}
    family = {root, *(s["name"] for s in below(root))}
    teams = [t for t in started(rows).values() if t[0]["name"] in family and any(kind(s) in ("working", "waiting") for s in t)]  # who needs you has a place of his own
    inside = {s["name"] for t in teams for s in t}
    inside |= {s["name"] for s in below(*inside)}
    teams = [t for t in teams if t[0]["parent"] not in inside]  # those below others are counted with them
    for s, depth in rows:
        k = kind(s)
        k = "seen" if k == "failed" and not fresh(s) else k
        if k in ("asks", "failed") or depth and s["name"] in family:
            kinds.setdefault(k, []).append(s)
    names = {k: [s["name"] for s in sorted(v, key=lambda s: -(s.get("done_at") or 0)) if k in ("asks", "failed", "paused") or s["name"] not in inside] for k, v in kinds.items()}
    who = list(dict.fromkeys(n for a in app.asking.values() for n in app.whose(a) if n in names.get("asks", ())))
    parts, question = [], None  # each as [the whole, shorter, …]
    if len(mine) > 1 or root != app.current or app.session is None:
        parts.append([yours(mine, k, root) for k in range(len(mine), 0, -1)])
    if who:
        one = link(Text(f"? {cut(who[0], 24)}", "yellow"), f"/agents {who[0]}")
        text = one + link(Text(": " + plain(asks(app.sessions[who[0]])["question"])), f"/agents {who[0]}") if who[0] != app.current else one
        question = [*shorter(text, *range(86, one.cell_len + 6, -1)), one, link(Text(f"? {cut(who[0], 8)}", "yellow"), f"/agents {who[0]}")]
        parts.append(question)
        if who[1:]:
            parts.append(group("?", "yellow", who[1:], True))
    parts += [group(sign, colour, names[k], bright) for k, sign, colour, bright in (("failed", "✗", "red", True), ("paused", "‖", "magenta", False)) if names.get(k)]
    needs = len(parts)
    if new := news(rows):
        text = link(Text().append("● ", "green").append(cut(new["name"], 24), "bold" if not new.get("parent") else "dim").append(f": {gist(said(new['name']) or new.get('report'))}", "dim"), f"/agents {new['name']}")
        parts.append(shorter(text, 62, 40, 24))
    for t in teams:
        counts = Counter(map(kind, t))
        text = Text("◌ ", "yellow").append(cut(f"#{t[0]['tags'][0]}", 24)).append(" " + ", ".join(f"{counts[k]} {k}" for k in ("working", "waiting") if counts[k]), "dim")
        parts.append([link(x, "/agents") for x in (text + Text(f" {lasted(t)}", "dim"), text, Text("◌ ", "yellow").append(cut(f"#{t[0]['tags'][0]}", 10)))])
    parts += [group(sign, colour, names[k]) for k, sign, colour in (("working", "◌", "yellow"), ("idle", "○", "cyan")) if names.get(k)]
    if names.get("waiting"):
        parts.append([link(Text(f"{len(names['waiting'])} waiting", "dim"), "/agents")])
    if not (teams or names.get("working") or names.get("waiting")) and (rest := [f"{len(kinds[k])} {what}" for k, what in (("seen", "failed"), ("stopped", "stopped"), ("done", "done")) if k in kinds]):
        parts.append([link(Text(", ".join(rest), "dim"), "/agents")])
    parts = parts or [[link(Text(f"{len(rows)} conversations and agents", "dim"), "/agents")]]
    for last in [*reversed(parts[needs:]), *([question] if question else []), *reversed(parts[:needs])]:  # what stands first keeps its room longest, but names count more than the question
        while len(last) > 1 and sum(x[0].cell_len + 3 for x in parts) - 3 > room:
            last.pop(0)
    line = Text("   " if sum(x[0].cell_len + 3 for x in parts) - 3 <= room else "  ").join(x[0] for x in parts)
    line.no_wrap, line.overflow = True, "ellipsis"
    return line


def columns(left, wide, models, model_, context, cost, time_):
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


def fits(depth):
    """How long a name can be, with its sign before it and the time after it."""
    return max(8, min(30, app.size.width - 2 * depth - 14))


def row(s, depth, wide, models, at_work, mates=()):
    here, name = s["name"] == app.current, cut(s["name"], fits(depth))
    text = Text("  " * depth).append_text(mark(s)).append(name, "underline" if here else "").append(" " * (wide - 2 * depth - len(name)))
    now = doing(s)
    if begin := about(s):
        text.append("  ").append(first(begin, 48) if now else begin, "bold")
    text.append("  ").append_text(now)
    cost = spent(s)
    text = columns(text, wide, models, Text() if alike(mates) else model(s), count(s["context"]) if s.get("context") else "", f"${cost:.2f}" if cost else "", took(s))
    keys, asked = {}, asks(s)
    picks = [(k, o) for k, o in choices(asked) if re.fullmatch("[0-9]", k)]
    for k, o in picks:
        keys[k] = first(o, max(4, min(16, (app.size.width - 48) // len(picks) - 4))), lambda a=asked, o=o: app.answers(a, time.time()) and app.reply(a, o)
    keys["@"] = "write", lambda: mention(s["name"])
    if said(s["name"]):
        keys["ctrl+x"] = "copy answer", lambda: app.copy_answer(s["name"])
    if s.get("parent") and (s["status"] not in ENDED or at_work):
        keys["delete"] = "stop" + (f" with its {at_work} agent{'s' * (at_work > 1)}" if at_work else ""), f"/stop {s['name']}"
    return {"id": s["name"], "text": text, "do": f"/agents {s['name']}", "keys": keys, "here": here, "more": lambda: details(s, mates), "needs": needs(s)}


def alike(team):
    """Have all of a team the same model and level? Then the line of the team says it."""
    return len(team) > 1 and len({(s.get("model"), s.get("thinking")) for s in team}) == 1


def head(key, team, depth, wide, models, work):
    """The line of a team."""
    sign, counts, cost = summary(team)
    tag = team[0]["tags"][0]
    name = cut(f"#{tag}", fits(depth))
    text = Text("  " * depth).append_text(sign).append(name).append(" " * (wide - 2 * depth - len(name))).append("  ").append_text(counts)
    text = columns(text, wide, models, model(team[0]) if alike(team) else Text(), "", cost, lasted(team))
    busy, more = [s["name"] for s in team if s["status"] not in ENDED or work[s["name"]]], len(below(*(s["name"] for s in team)))
    keys = {"@": ("write", lambda: write_to(tag, team))}
    if busy:
        keys["delete"] = f"stop all {len(busy)}" if len(busy) > 1 else f"stop {busy[0]}", "/stop " + " ".join(busy)
    facts = [f"{len(team)} agents" + (f" and {more} below them" if more else "")] + ([model(team[0]).plain] if alike(team) else []) + ([cost] if cost else [])
    return {"id": f"team {key}", "text": text, "do": None if all(map(shows, team)) and not large(team) else lambda: unfold(key, team), "stay": True, "keys": keys,
            "more": lambda: [Text("  task   ", "dim").append(plain(whole(team[0]), 300)), Text("  " + "   ".join(facts), "dim")]}


def write_to(tag, team):
    """The tag means this team only if no other in the conversation on screen has it."""
    names = [s["name"] for s in team]
    mention(*([f"#{tag}"] if set(app.named(f"#{tag}")) == {*names} else names))


def mention(*names):
    """Put names in front of what you are writing."""
    box = app.base.query_one("#prompt")
    there = re.sub("[:,]", " ", re.match(r"\s*(@\S+\s*)*", box.text)[0]).split()
    app.type()
    box.put("".join(f"@{n} " for n in names if f"@{n}" not in there) + box.text)


def started(rows):
    """{team: its members}. The tag is the team: those that one agent has started with the same tag, the first if they have several."""
    teams = {}
    for s, depth in rows:
        if depth and s.get("tags"):
            teams.setdefault(f"{s['parent']} #{s['tags'][0]}", []).append(s)
    return {k: t for k, t in teams.items() if len(t) > 1}


def needs(s):
    """What it needs of you: that you answer, look at its failure, or let it go on. None if nothing."""
    k = kind(s)
    return k if k in ("asks", "paused") or k == "failed" and fresh(s) else None


def shows(s):
    """Does it work or need you, so that it has a line also in a folded team?"""
    return kind(s) in ("working", "idle") or bool(needs(s))


def large(team):
    return sum(kind(s) == "working" for s in team) > MANY


def lines(rows, box):
    """[(team, its members, depth) or (None, agent, depth)], what has a line: every team, and of its members those that work or need you, or
    all if it is unfolded. What has one keeps it until the list closes, so nothing moves away while you look."""
    keep, teams, depths, out = box.view.setdefault("keep", set()), started(rows), {None: -1}, []
    keep |= {app.current, (box.at or [""])[-1]}
    inside, up = set(), app.current
    while up in app.sessions:
        inside.add(up)
        up = app.sessions[up].get("parent")
    team = {s["name"]: k for k, t in teams.items() for s in t}
    open_ = {k: unfolded.get(k, any(x["name"] in inside for x in t)) for k, t in teams.items()}
    quiet = set()  # members of large teams, and all below them
    for s, _ in rows:
        key = team.get(s["name"])
        if s.get("parent") in quiet or key and large(teams[key]) and not open_[key]:
            quiet.add(s["name"])
    for s, _ in reversed(rows):  # children come before their parents
        if s["name"] in keep or (needs(s) if s["name"] in quiet else shows(s)):
            keep |= {s["name"], s.get("parent")}
    for s, _ in rows:
        name, parent = s["name"], s.get("parent") if s.get("parent") in app.sessions else None
        if parent not in depths:  # it has no line itself
            continue
        key, depth = team.get(name), min(depths[parent] + 1, 6)
        if key:
            if f"team {key}" not in depths:
                depths[f"team {key}"] = depth
                out.append((key, teams[key], depth))
            if not open_[key] and name not in keep:
                continue
            depth += 1
        depths[name] = depth
        out.append((None, s, depth))
    order = {id(x): i for i, x in enumerate(out)}  # members stand below their team, also those started after somebody else
    top = {s["name"]: next((i for i, x in enumerate(out) if x[0] == k), None) for k, t in teams.items() for s in t}

    def place(x):
        path, s = [], x[1] if x[0] is None else x[1][0]
        if x[0] is not None:
            path, s = [(order[id(x)], 0)], app.sessions.get(s.get("parent"))
        while s:
            path.insert(0, (order[id(at[s["name"]])], 1))
            if top.get(s["name"]) is not None:
                path.insert(0, (top[s["name"]], 0))
            s = app.sessions.get(s.get("parent"))
        return path

    at = {x[1]["name"]: x for x in out if x[0] is None}
    return sorted(out, key=place)


def unfold(key, team):
    box = app.base.query_one("#dock")
    names = {s["name"] for s in team}
    unfolded[key] = not names <= {r["id"][1] for r in box.rows}
    if not unfolded[key]:
        box.view["keep"] = {n for n in box.view.get("keep", ()) if n not in names}
    app.draw_panels()


def look(box):
    """Once you close the list you have seen the rows that it has shown. The agent on screen lane knows itself."""
    listed.update({s["name"]: s["done_at"] for s in app.sessions.values() if app.app_focus and ("agents", s["name"]) in box.lines and fresh(s)})
    if not box.open:
        for name, at in listed.items():
            app.send("seen", session=name, done_at=at)
        listed.clear()


def chosen(box):
    """The agents that the open list was asked for, those with a tag or of a team, and all below them; None: every one."""
    tag, only = box.view.get("tag"), box.view.get("team")
    if tag or only:
        asked = {n for n, s in app.sessions.items() if (tag in (s.get("tags") or []) if tag else n in only)}
        return asked | {s["name"] for s in below(*asked)}


@dock("agents")
def agents_line():
    """All agents in one line; when you go there, one row for each team and each that works, with what it does now."""
    rows, box = tree(), app.base.query_one("#dock")
    if not rows:
        return None
    for s, _ in rows:
        if s.get("began") and not s.get("done_at"):
            touch(s["name"])  # its time moves on
    look(box)
    line, all_ = closed(rows, box.room) if len(rows) > 1 or app.session is None else None, tokens(used(*app.sessions.values())) if len(rows) > 1 else ""
    if not (box.open or box.fresh):  # the rows are made when somebody looks
        return line, [{"id": s["name"], "text": ""} for s, _ in rows], all_
    work, teams = under(rows), started(rows)
    if (asked := chosen(box)) is not None:
        rows = [(s, d) for s, d in rows if s["name"] in asked]
        least = min((d for _, d in rows), default=0)
        shown = [(None, s, min(d - least, 6)) for s, d in rows]
    else:
        shown = lines(rows, box)
    mates = {s["name"]: t for k, t in teams.items() for s in t}
    wide = 0 if app.size.width < 60 else min(34, max((len("#" + x[0]["tags"][0] if key else x["name"]) + 2 * d for key, x, d in shown), default=0))
    models = max((model(x[0] if key else x).cell_len for key, x, _ in shown if not key or alike(x)), default=0)
    return line, [head(key, x, d, wide, models, work) if key else row(x, d, wide, models, work[x["name"]], () if asked is not None else mates.get(x["name"], ())) for key, x, d in shown], all_


@dock("jobs")
def jobs_line():
    """What runs in the background of the agent on screen and of those below it, with the last that each has printed. What has ended stays
    until the agent on screen gets its next message; what ends in the others is their business. An open list has those of its agents."""
    s, asked = app.session or {}, chosen(app.base.query_one("#dock"))
    jobs = [(s, j) for j in sorted(s.get("jobs", []) + s.get("ended", []), key=lambda j: j["since"])] + [(s, j) for s in below(app.current) for j in s.get("jobs", [])]
    if asked is not None:
        jobs = [(s, j) for s in app.sessions.values() if s["name"] in asked for j in s.get("jobs", [])]
    if not jobs:
        return None
    wide, rows, short = min(30, max(called(j).cell_len for _, j in jobs)), [], []
    for s, j in jobs:
        sign, colour = ("◌", "cyan") if not j.get("ended") else ("✓", "green") if not j["how"] else ("■", "dim") if j["how"].startswith(("stopped", "an exit code that is not known")) else ("✗", "red")
        last, name, whose = printed(j), called(j), "" if s is app.session else f"{s['name']}  "
        now = Text().append(f"{j['how']}  " if j.get("how") else "", colour).append(whose, "cyan").append_text(coloured(last[-1].strip(), "dim") if last else Text("no output" + " yet" * (not j.get("ended")), "dim"))
        time_ = span((j.get("ended") or time.time()) - j["since"])
        shorten(name, wide)
        short.append((colour == "red", Text().append(f"{sign} ", colour).append_text(name).append(f"  {time_}  ", "dim").append_text(now)))
        text = Text().append(f"{sign} ", colour).append_text(name)
        text.pad_right(wide - name.cell_len)
        rows.append({
            "id": (s["name"], j["name"]), "text": text.append(f"  {time_:>3}  ", "dim").append_text(now), "stay": True,
            "do": lambda s=s, j=j: beside(s, j), "more": lambda j=j, last=last: details_of(j, last),
            "keys": {"ctrl+x": ("copy", lambda j=j: copy_output(j))} | ({} if j.get("ended") else {"delete": ("stop", lambda s=s, j=j: app.send("python", session=s["name"], text=f"me.jobs[{j['name']!r}].stop(quiet=False)", quiet=True))}),
        })
    room = app.base.query_one("#dock").room
    short = [t for _, t in sorted(short, key=lambda x: not x[0])]  # what has failed comes first
    some = max(1, min(len(short), room // 45))
    rest = f"{len(short) - some} more" if len(short) > some else ""
    line = Text(no_wrap=True, overflow="ellipsis")
    for t in short[:some]:
        shorten(t, (room - len(rest)) // some - 3, pad=some > 1)
        line.append_text(t).append("   ")
    return line.append(rest, "dim"), rows


def named(j):
    """Has somebody given it a name? Else it is called like its file."""
    return os.path.splitext(os.path.basename(j["path"]))[0] != j["name"]


def called(j):
    """Its name, or its code if it has none."""
    if named(j):
        return Text(first(j["name"]))
    return Text().append_text(highlight(first(j["title"], 200), "python" if j["kind"] == "cell" else "bash")) if j["title"] else Text(j["name"])


def printed(j):
    """The last three lines of its output."""
    try:
        with open(j["path"], "rb") as f:
            f.seek(max(0, os.path.getsize(j["path"]) - 4000))
            return [x for x in settled(f.read().decode("utf-8", "replace")).splitlines() if x.strip()][-3:]
    except OSError:
        return []


def details_of(j, last):
    """Its code, since when it says nothing, and what it has printed before the last line."""
    with contextlib.suppress(OSError):
        silent = time.time() - os.path.getmtime(j["path"])
        code = Text().append("  " if named(j) else f"  {j['name']}  ", "dim").append_text(highlight(first(j["title"], 200), "python" if j["kind"] == "cell" else "bash"))
        if not j.get("ended") and silent > QUIET:
            code = Text().append(f"  quiet {span(silent)}", "yellow").append_text(code)
        return [code, *(Text("  ").append_text(coloured(x, "dim")) for x in last[:-1])]
    return [Text("  its output has been deleted", "dim")]


def copy_output(j):
    with open(j["path"], errors="replace") as f:
        app.copy_to_clipboard(settled(f.read()))
    app.notify("copied")


def beside(s, j):
    """The output of a job of this agent in the pane, where it follows."""
    whose = "" if s["name"] == app.current else f"{s['name']}: "
    app.pane.again(name := f"job {whose}{first(j['name'])}")
    app.send("show", path=j["path"], name=name)


# -- a question of the agent on screen --------------------------------------------------------------------------------
@panel("question", "bottom")
def question():
    """Directly above the message box. If it is long, or the window is low, its text gives way to the choices; /answer shows all of it."""
    a, box = app.question(app.current), app.base.query_one("#prompt")
    if a is None:
        return Text("the question is gone; what you are writing will be a message", "dim") if box.began in app.gone else None
    wide, room = app.size.width - 3, max(3, app.lines_left("#dock") - 3)
    text, picks = Text(a["question"].strip(), "yellow"), []
    for i, o in enumerate(a.get("options") or []):
        picks.append(link(Text(f"{i + 1} " * app.numbered(a), "bold") + Text(first(o, 10**4), "not bold"), f"/answer #{a['id']} {i + 1}"))
    if box.sign == "!" or box.sign == ">" and box.text[1:2] != " ":
        picks.append(Text(f"{box.sign} runs it; as an answer: /answer {box.sign}…", "dim"))
    elif box.began and not app.answers(a, box.began):
        picks.append(Text("what you are writing stays a message", "dim"))
    elif a.get("free") or not a.get("options"):
        picks.append(Text("or write your answer" if picks else "write your answer", "dim"))
    if a.get("maybe"):
        picks.append(Text(first(f"asked by {' or '.join(app.whose(a))}", 60), "dim"))
    rows = []
    short = sum(len(x.wrap(app.console, wide)) for x in picks) > max(room - 2, app.size.height // 3)  # no room for all of the long ones
    for x in picks:  # one that is longer than a line begins a line
        if rows and rows[-1].cell_len + 3 + x.cell_len <= wide:
            rows[-1].append("   ").append_text(x)
        else:
            rows += [shorten(x, wide)] if short else x.wrap(app.console, wide)
    if "\n" not in text.plain and len(rows) < 2 and text.cell_len + 3 + sum(x.cell_len for x in rows) <= wide:
        return Text("   ").join([text, *rows])
    text, more, field = [*text.wrap(app.console, wide)], link(Text("… all of it: /answer", "dim underline"), "/answer"), "field" in a  # the name of a field is at the end
    if short or len(text[:2]) + len(rows) > room:
        rows = rows[: room - 2]
        some = max(1, min(2, room - 1 - len(rows)))
        text, rows = text[-some:] if field else text[:some], [*rows, more]
    elif len(text) > (most := min(room - len(rows), max(3, app.size.height // 5 - len(rows)))):
        text = [more, *text[1 - most :]] if field else [*text[: most - 1], more]
    return Text("\n").join([*text, *rows])


@command("answer", "answer the question above the message box: /answer [number or text]; alone it shows all of it")
async def answer(args):
    a = app.question(app.current)
    if args.startswith("#"):  # a link, which means this question and no other, and the place of a choice
        name, _, n = args[1:].partition(" ")
        if a := app.asking.get(name):
            return app.reply(a, a["options"][int(n) - 1])
        return app.notify("this question is no longer open")
    if a is None:
        asks = [n for n in app.sessions if app.question(n)]
        app.notify(f"{app.current} asks nothing" + (f"; {', '.join(asks)} does" if len(asks) == 1 else f"; {', '.join(asks)} do" if asks else ""))
    elif not args:
        app.show_whole(a)
    elif not app.answer(a, args):
        raise RuntimeError(app.wants(a))


# -- agents in the conversation of the one that started them ---------------------------------------------------------------
def together(b):
    """The agents that were started one directly after the other, by one call."""
    every = list(app.blocks.get(app.current, {}).values())
    i = j = next((n for n, x in enumerate(every) if x is b), None)
    if i is None:
        return [b]
    while i and every[i - 1]["kind"] == "agent":
        i -= 1
    while j + 1 < len(every) and every[j + 1]["kind"] == "agent":
        j += 1
    return every[i : j + 1]


def title(b):
    s = app.sessions.get(b["name"])
    if s is None:  # from an earlier run
        out = Text.assemble(("● ", "dim"), (b["name"], "bold"), "  ", (plain(b.get("task")), "dim"))
    else:
        out = mark(s).append(s["name"], "bold").append(f"  {took(s)}".rstrip() + "  ", "dim").append_text(doing(s))
    out = link(out, f"/agents {b['name']}")
    out.no_wrap, out.overflow = True, "ellipsis"
    return out


def inside(b):
    """The task, and the full answer; while it works, its last five calls."""
    s, last = app.sessions.get(b["name"]), said(b["name"])
    parts = [Text(b.get("task") or "", "italic")]
    if s and s["status"] == "done" and last:
        return Group(*parts, Marked(last))
    for x in [x for x in app.blocks.get(b["name"], {}).values() if x["kind"] == "tool"][-5:]:
        parts.append(Text(f"{MARKS.get(x.get('state'), '●')} ", "dim").append_text(headline(x)))
    return Group(*parts)


class Members:
    """The tasks and answers of many, made only when somebody unfolds them."""

    def __init__(self, run):
        self.run = run

    def __rich_console__(self, console, options):
        for x in self.run:
            yield title(x)
            yield Padding(inside(x), (0, 0, 1, 2))


@render("agent", fold=True)
def card(b):
    """An agent. Many of one call are one block: the first draws them all, the others nothing."""
    run = together(b)
    lead = cards[b["name"]] = run[0] if len(run) > CARDS else b
    if lead is not b:
        return None, None
    if len(run) <= CARDS:
        b["md"] = said(b["name"]) or b.get("task")  # what y copies and q quotes
        return title(b), Padding(inside(b), (0, 0, 0, 2))
    b["md"] = "\n\n".join(f"## {x['name']}\n\n{said(x['name']) or x.get('task')}" for x in run)
    every = [app.sessions[x["name"]] for x in run if x["name"] in app.sessions]
    head = Text("● ", "dim").append(f"{len(run)} agents", "bold")
    if every:
        sign, counts, cost = summary(every)
        tags_ = {(s.get("tags") or [""])[0] for s in every}
        head = sign.append(f"#{tags_.pop()}" if len(tags_) == 1 and "" not in tags_ else f"{len(run)} agents", "bold").append(f"  {lasted(every)}  ", "dim").append_text(counts).append(f"  {cost}", "dim")
    head = link(head, f"/agents team {b['name']}")
    head.no_wrap, head.overflow = True, "ellipsis"
    shown = [x for k in ("asks", "failed", "working") for x in run if x["name"] in app.sessions and kind(app.sessions[x["name"]]) == k][:6]
    return head, Padding(Members(run), (0, 0, 0, 2)), True, Group(head, *(Text("  ", no_wrap=True, overflow="ellipsis").append_text(title(x)) for x in shown))


def touch(name):
    if name in cards:
        app.dirty[cards[name]["id"]] = cards[name]


@on("block")
@on("session")
@on("delta")
def follow(m):
    name = m["session"]["name"] if isinstance(m.get("session"), dict) else m.get("session")
    if m["op"] in ("block", "delta"):
        signs[name] = time.time()
    if m["op"] != "delta":
        touch(name)
    if m["op"] == "block" and m["block"].get("kind") == "agent" and name == app.current:  # it may join others
        app.dirty.update({x["id"]: x for x in together(app.blocks[name][m["block"]["id"]])})


@on("renamed")
def renamed(m):
    old, new = m["old"], m["new"]
    for d in (cards, signs, listed):
        if old in d:
            d[new] = d.pop(old)
    for k in [k for k in unfolded if k.startswith(f"{old} #")]:
        unfolded[new + k[len(old):]] = unfolded.pop(k)
    box, put = app.base.query_one("#dock"), lambda x: tuple(map(put, x)) if isinstance(x, tuple) else new if x == old else x
    box.at, box.view = put(box.at), {k: {*map(put, v)} if isinstance(v, set) else v for k, v in box.view.items()}


@on("ask")
@on("asked")
def answered(m):
    for name in list(cards):
        touch(name)


# -- going from one to another ------------------------------------------------------------------------------
async def step(n):
    """To the next one that the same agent has started, or of your own; if there is none, to any other."""
    names = [s["name"] for s, _ in tree()]
    if app.session is None:
        return await up()
    beside = [n for n in names if app.sessions[n].get("parent") == app.session.get("parent")]
    names = beside if len(beside) > 1 else names
    if len(names) > 1:
        await app.show_session(names[(names.index(app.current) + n) % len(names)])


async def up():
    if to := app.before(app.current) if app.session is None else app.session.get("parent") in app.sessions and app.session["parent"]:
        await app.show_session(to)
    elif app.lanes:
        await app.sleep()


key("ctrl+pagedown", "next agent beside this one")(lambda: step(1))
key("ctrl+pageup", "previous agent beside this one")(lambda: step(-1))
key("left", "back to the agent that started this one" + ", and from a conversation of yours to `lanes`" * bool(getattr(app, "lanes", False)), typing=True)(lambda: up())


@key("enter", "fold or unfold the block; on an agent or a table, open it", short=lambda: "open" if app.here() and (app.here().folded or app.here().data["kind"] in ("agent", "table")) else "fold")
def enter():
    b = (w := app.chosen()) and w.data
    if b and b["kind"] == "table":
        app.pane.open(b)
    elif not b or b["kind"] != "agent":
        app.fold()
    else:
        app.run_command(f"/agents team {b['name']}" if len(together(b)) > CARDS else f"/agents {b['name']}")


def others(before):
    """What can follow /agents, /pause and /stop."""
    return {n: how for n, how in app.known().items() if n != app.current and n not in before}


@command("agents", "the list of agents, one of them, or those with a tag: /agents [name | #tag]", words=others)
async def agents(args):
    args, box = "" if args == "all" and args not in app.sessions else args.lstrip("@"), app.base.query_one("#dock")
    if args in app.sessions:
        await app.show_session(args)
    elif args[:5] == "team " and args[5:] in cards:  # from its block
        box.enter(team={b["name"] for b in together(cards[args[5:]])})
    elif args and not (args[0] == "#" and any(args[1:] in (s.get("tags") or []) for s in app.sessions.values())):  # as the list, of all conversations
        app.notify(f"no agent {args}; there are {', '.join(app.known())}", severity="error")
    elif len(app.sessions) < 2:
        app.notify("there are no other agents; /new opens another conversation of your own")
    else:
        box.enter(tag=args[1:])


# -- steering ----------------------------------------------------------------------------------------------------
def who(args, own=True):
    """The agents a command is about; without a name the one on screen. "all" is this conversation with all its agents; own=False: only these."""
    out, work = [], under(tree())
    for w in args.replace(",", " ").split() or [app.current]:
        w = w.lstrip("@")
        names = app.named(w)
        if w == "all" and own:
            names = [app.origin(), *names]
        if w == "all" and not own and not below(app.origin()):
            raise RuntimeError(f"{app.origin()} has no agents")
        if not names and w != "all":
            raise RuntimeError(f"no agent {w}; there are {', '.join(app.known())}")
        out += [n for n in names if n not in out and (n == w or n == app.origin() or app.sessions[n]["status"] not in ENDED or work[n])]
    if not out:
        raise RuntimeError("all of them have finished")
    return out


@command("close", "end one of your conversations and its agents: /close [name]; it stays in the history", words=lambda _: {s["name"]: s["status"] for s in own()})
async def close(args):
    name, mine = args.lstrip("@") or app.current, [s["name"] for s in own()]
    if name not in mine:
        raise RuntimeError(f"{name} is not a conversation of your own; there are {', '.join(mine)}. /stop ends subagents")
    if app.origin() == name and (to := app.before(name)):
        await app.show_session(to)
    r = await app.ask("end", session=name, others=True)  # a call that runs may take seconds to stop
    ended = " and ".join(f"{n} {x}{'s' * (n != 1)}" for x, n in (("agent", r.get("agents")), ("job", r.get("jobs"))) if n)
    app.notify(f"{name} is closed{f', and with it {ended} ended' if ended else ''}; the history (ctrl+r, tab) opens it again")


@command("name", "another name for the agent on screen, or for one that you name: /name [agent] new-name", words=lambda before: {} if before else {n: s["status"] for n, s in app.sessions.items()})
async def name(args):
    *old, new = [w.lstrip("@") for w in args.split()] or [""]
    if not new or len(old) > 1:
        raise RuntimeError("Usage: /name new-name, or /name agent new-name")
    old = old[0] if old else app.current
    if old not in app.sessions:
        raise RuntimeError(f"no agent {old}; there are {', '.join(app.sessions)}")
    app.notify(f"{old} is called {(await app.ask('name', session=old, name=new))['name']} now")


@command("pause", "hold agents back, also from what ends in the background; each goes on when you write to it: /pause [names | #tag | all], all with the one you talk to", words=others)
async def pause(args):
    for n in who(args):
        app.send("stop", session=n, hold=True)


@command("stop", "end subagents: /stop [names | #tag | all]", words=others)
async def stop(args):
    await asyncio.gather(*(app.ask("agent.stop", session=n) for n in who(args, own=False)))  # at once, so that no end wakes or starts another


@command("restart", "restart the interpreter of this agent, or of others; conversation and jobs stay: /restart [names | #tag | all]", words=others)
async def restart(args):
    for n in who(args):
        app.send("restart", session=n)
