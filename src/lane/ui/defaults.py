"""How everything looks and works by default, written as an ordinary plugin: any of it can be replaced by yours."""

from __future__ import annotations

import contextlib
import difflib
import itertools
import json
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Coroutine, Iterator
from typing import Any

from rich.console import Console, ConsoleOptions, Group
from rich.padding import Padding
from rich.syntax import Syntax
from rich.text import Text

from lane.client import STANDS, asleep, stands
from lane.core.config import LEVELS, SETTINGS
from lane.core.wire import BlockInfo, SessionInfo
from lane.live import charts
from lane.ui.api import app, command, key, panel, panels, render, renderers
from lane.ui.choices import short, span
from lane.ui.code import Marked, Output, coloured, highlight, settled
from lane.ui.curves import Curves, frames
from lane.ui.images import Picture
from lane.ui.lines import Growing, dim, marked, paragraphs, unmarked
from lane.ui.pane import Few

THEME = "ansi_dark"
WIDE = 1000  # characters of one line of a change that are drawn, as of data in one line
LONG = 200_000  # characters of your message that are drawn; more would hold up the interface
LANG = {"python": "python", "bash": "bash"}
MARKS = {"running": "◌", "done": "✓", "failed": "✗"}  # of a call


def code(text: str, lang: str, **kw: Any) -> Syntax:
    """Highlighted, unless it is so long that this would hold up the interface."""
    return Syntax(text, lang if len(text) < 30_000 else "text", theme=THEME, background_color="default", **kw)


def bare(text: str | None) -> str:
    """Without the ``` around it."""
    return re.sub(r"\A```(?:json)?\n|\n```\Z", "", str(text or "").strip())


def parsed(text: str | None) -> dict[str, Any] | list[Any] | None:
    """The value of a text that is JSON with fields or entries, else None."""
    text = bare(text)
    if text[:1] in ("{", "["):
        with contextlib.suppress(ValueError):
            return json.loads(text)


def indented(text: str) -> str:
    """JSON with a line for each field and entry, and each value as it was written: Python would make 1.1 of 1.10."""
    out: list[str] = []
    deep, before = 0, ""
    for x in re.findall(r'"(?:[^"\\]|\\.)*"|[\[\]{},:]|[^\s\[\]{},:"]+', text):
        ends = x in ("]", "}")
        deep -= ends
        if before == "," or (before in ("[", "{")) != ends:
            out.append("\n" + "  " * deep)
        out.append(": " if x == ":" else x)
        deep += x in ("[", "{")
        before = x
    return "".join(out)


ENDED = ("done", "failed", "stopped")


def first(text: object, n: int = 100) -> str:
    line = next((x.strip() for x in str(text).splitlines() if x.strip()), "")
    return line[: n - 1] + "…" if len(line) > n else line


# -- blocks ------------------------------------------------------------------------------------------
@render("user")
def user(b: BlockInfo) -> Text:
    out = Text(f"{b['sender']}: ", "cyan") if b.get("sender") else Text()
    text = b.get("text", "")
    out.append(
        text if len(text) <= LONG else f"{text[:LONG]}\n[… {len(text) - LONG} more characters]", "bold"
    )
    if b.get("state") in ("queued", "later"):
        status = (app.session or {}).get("status", "")
        note = (
            "waits for a free place"
            if status == "waiting"
            else "waits until it has started"
            if status == "starting"
            else "waits until you write to it"
            if status == "paused"
            else "waits until it starts again"
            if status not in ("working", "frozen", "idle", "background")
            else (
                "waits until Python is free"
                if b.get("by") and text[:1] != "/"
                else "waits until it has finished"
                if b["state"] == "later"
                else "arrives with its next step"
                + "; enter again: now" * (not app.base.query_one("Prompt").text)
            )
        )
        out.append(
            f"\n  {note}" + ("" if b.get("sender") else f"{',' if ';' in note else ';'} ↑: take it back"),
            "dim",
        )
    if b.get("state") == "withdrawn":
        out.stylize("dim strike")
        out.append("\n  did not run" if b.get("by") else "\n  was not read", "dim")
    return out


def delayed(b: BlockInfo) -> str:
    """Why a reply does not come yet, and when it is asked for again."""
    left = (b.get("again") or 0) - time.time()
    return note + (f" in {left:.0f} s" if left > 0.5 else "") if (note := b.get("note")) else ""


def prose(b: BlockInfo, md: str = "") -> Marked:
    return Marked(md or b["md"], plain=app.is_plain(b))


@render("text")
def text(b: BlockInfo) -> Group | Text | tuple[None, None] | tuple[None, Group, bool, Group]:
    parts, thought = [], b.get("reasoning")
    if b.get("md"):
        value = (
            None if b.get("state") == "running" else parsed(b["md"])
        )  # the result of an agent that was to return data
        parts.append(
            Growing(b["md"], paragraphs, unmarked if app.is_plain(b) else marked)
            if b.get("state") == "running"
            else prose(b, "" if value is None else f"```json\n{indented(bare(b['md']))}\n```")
        )
    elif b.get("final") and not b.get("cut"):
        parts.append(Text("no answer", "dim"))
    if b.get("tool"):
        parts.append(Text(f"writing a call, {len(b['tool'])} characters", "dim"))
    if b.get("note"):
        parts.append(Text(delayed(b), "yellow"))
    if t := b.get("took"):  # the last answer of a turn with steps
        parts += [
            Text(""),
            Text(
                f"{t['steps']} step{'s' * (t['steps'] != 1)} · {span(t['seconds'])}"
                + (f" · ${t['cost']:.2f}" if t["cost"] >= 0.005 else ""),
                "dim",
            ),
        ]
    if not thought:
        return (
            Group(*parts) if parts else Text("…", "dim") if b.get("state") == "running" else (None, None)
        )  # only calls came: there is nothing to see
    if b.get("state") == "running" and not b.get("md"):
        line = Text("thinking  " + thought[-300:].replace("\n", " "), "dim italic")
    else:
        line = Text(f"thought: {first(thought, 200)}", "dim italic", overflow="ellipsis", no_wrap=True)
    whole = Growing(thought.strip(), str.splitlines, dim)
    return (
        None,
        Group(whole, *([Text("")] if b.get("md") else []), *parts),
        True,
        Group(line, *parts),
    )  # only the thought folds


def telling(code: str, lang: str) -> list[Text]:
    """The lines of a call that say what it does, coloured: without imports, `cd` and `set` at the start."""
    lines = list(highlight(code.strip("\n"), lang).split("\n", allow_blank=True))
    if lang == "bash" and (m := re.match(r"\s*cd\s+\S+\s*(&&|;)\s*(?=\S)", lines[0].plain)):
        lines[0] = lines[0][m.end() :]
    dull = re.compile(r"\s*$|(from\s+\S+\s+)?import\s|cd\s+\S+\s*$|set\s+-\w+(\s+pipefail)?\s*$|%%bash\s*$")
    n = next((n for n, x in enumerate(lines) if not dull.match(x.plain)), 0)
    return [x for x in lines[n:] if x.plain.strip()] or lines[:1]


def source(b: BlockInfo) -> str:
    """The code of a call, or all it was given if that has none."""
    args = b.get("args") or {}
    code = args.get("code") or args.get("script")
    return code if isinstance(code, str) else json.dumps(args, ensure_ascii=False)


def headline(b: BlockInfo) -> Text:
    """One coloured line for a call."""
    lines = telling(source(b), LANG.get(b.get("tool"), "json"))
    return Text(first(b["title"])) if b.get("title") else lines[0]


def few[T](lines: list[T], n: int, end: bool = False) -> tuple[list[T], int]:
    """At most n lines, and how many are left out; a single line is never left out."""
    if len(lines) <= n + 1:
        return lines, 0
    return (lines[-n:] if end else lines[:n]), len(lines) - n


CHANGED = re.compile(
    r"(?m)^(\S.*): (?:changed|created|written|\d+ changes)\b"
)  # as edit() and write() tell it


def came(out: str) -> str:
    """What came of a call, in a few words. What it changed in files stands below it, as a diff."""
    lines, files = [x for x in out.splitlines() if x.strip()], list(dict.fromkeys(CHANGED.findall(out)))
    if files:
        return files[0] if len(files) == 1 else f"{len(files)} files"
    return lines[0].strip() if len(lines) == 1 else f"{total(len(lines), out)} lines" if lines else ""


def total(n: int, out: str) -> int | str:
    """n lines, and those that are not in a long output: one line says how many, as view() writes it."""
    left = re.search(r"(?m)^\[… (over )?(\d+) lines, \d+ characters left out", out)
    return f"{left[1] or ''}{n - 1 + int(left[2])}" if left else n


class Row:
    """One line: the left part is cut if there is no room, the right one stands at the edge."""

    def __init__(self, left: Text, right: Text) -> None:
        self.left, self.right = left, right

    @property
    def markup(self) -> str:
        return f"{self.left.plain}  {self.right.plain}"

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Text]:
        left, right, width = self.left.copy(), self.right.copy(), options.max_width
        right.truncate(max(0, width // 2), overflow="ellipsis")
        left.truncate(max(1, width - right.cell_len - 2), overflow="ellipsis")
        yield left + Text(" " * max(0, width - left.cell_len - right.cell_len)) + right


@render("tool", fold=True)
def tool(b: BlockInfo) -> tuple[Text, Padding | None, bool, Row | Group]:
    code, state, lang = source(b), b.get("state", "running"), LANG.get(b.get("tool"), "json")
    sign = Text.assemble(
        (MARKS.get(state, "●") + " ", {"failed": "red", "running": "yellow"}.get(state, "green")),
        (
            ">" if b.get("tool") == "python" else "$" if b.get("tool") == "bash" else str(b.get("tool")),
            "bold",
        ),
        " ",
    )
    took = f"  {b['seconds']:.0f}s" if (b.get("seconds") or 0) >= 1 else ""
    out = settled(b.get("output") or "").strip("\n")

    # open: everything; the title is the first line, the body goes on from there
    whole = list(highlight(code.strip("\n"), lang).split("\n", allow_blank=True))
    title = (Text() + sign).append_text(whole[0]).append(took, "dim")
    parts = [*([Text("\n").join(whole[1:])] if whole[1:] else []), *([Output(out)] if out.strip() else [])]

    if state == "done":  # folded: one line, and what it changed
        lines = [Text(first(b["title"]))] if b.get("title") else telling(code, lang)
        left = (Text() + sign).append_text(lines[0]).append("  …" if len(lines) > 1 else "", "dim")
        right = Text(came("" if out == "[ok, no output]" else out) + took, "dim")
        return (
            title,
            Padding(Group(*parts), (0, 0, 0, 2)) if parts else None,
            b.get("by") != "user",
            Row(left, right),
        )

    # while it runs, or if it failed: what it does and what came of it
    lines, more = few([Text(first(b["title"]))] if b.get("title") else telling(code, lang), 3)
    result, hidden = few(
        [] if out == "[ok, no output]" else [x for x in out.splitlines() if x.strip()],
        3 if state == "failed" else 2,
        end=True,
    )
    rows = [(Text() + sign).append_text(lines[0]).append(took, "dim"), *(Text("    ") + x for x in lines[1:])]
    if more:
        rows.append(Text(f"    … {more} more lines", "dim"))
    if hidden:
        rows.append(Text(f"  … {total(hidden, out)} lines of output", "dim"))
    rows += [Text("  ").append_text(coloured(x, "red" if state == "failed" else "dim")) for x in result]
    for x in rows:
        x.no_wrap, x.overflow = True, "ellipsis"
    return (
        title,
        Padding(Group(*parts), (0, 0, 0, 2)) if parts else None,
        b.get("by") != "user",
        Group(*rows),
    )  # what you ran yourself is open


@render("say")
def say(b: BlockInfo) -> Marked | tuple[Text, Marked]:
    md = prose(b) if b.get("md") else Marked("")
    return (Text(b["title"], "bold"), md) if b.get("title") else md


@render("table")
def table(b: BlockInfo) -> tuple[Text, Few] | tuple[None, Few, None, Text]:
    return (
        (Text(b["title"], "bold"), Few(b))
        if b.get("title")
        else (None, Few(b), None, Text(f"table, {b['total']:,} rows", "dim"))
    )


@render("curves")
def curves(b: BlockInfo) -> tuple[Text, Curves] | tuple[None, Curves, None, Text]:
    return (
        (Text(b["title"], "bold"), Curves(b))
        if b.get("title")
        else (None, Curves(b), None, Text("curves", "dim"))
    )


@render("chart")
def chart(
    b: BlockInfo,
) -> tuple[Text, Curves | Few | Marked] | tuple[None, Curves | Few | Marked, None, Text]:
    """What a terminal without pictures shows of it: curves, or the numbers."""
    drawn = (
        Curves(*f)
        if (f := frames(b))
        else Few(t)
        if (t := charts.table(b["option"]))
        else Marked(b.get("md", ""))
    )
    return (Text(b["title"], "bold"), drawn) if b.get("title") else (None, drawn, None, Text("chart", "dim"))


@render("page")
def page(b: BlockInfo) -> Text:
    return Text(b.get("url") or b.get("title") or b.get("md", ""), "underline" if b.get("url") else "dim")


@render("picture")
def picture(b: BlockInfo) -> tuple[Text, Picture] | tuple[None, Picture, None, Text]:
    drawn = Picture(b, app)
    return (
        (Text(b["title"], "bold"), drawn) if b.get("title") else (None, drawn, None, Text("picture", "dim"))
    )


@render("file")
def file(b: BlockInfo) -> tuple[Text, Syntax | Marked]:
    n = b.get("line") or 1
    where = f"{b.get('path', '')}:{n}"
    if str(b.get("path", "")).endswith((".md", ".markdown")):
        return Text(where, "bold"), Marked(b.get("code", ""))
    lang = Syntax.guess_lexer(str(b.get("path", "")), b.get("code", ""))
    return Text(b.get("title") or where, "bold"), code(
        b.get("code", ""), lang, line_numbers=True, start_line=n, word_wrap=True
    )


@render("diff")
def diff(b: BlockInfo) -> tuple[Text, Text]:
    lines = re.sub(
        r"(?m)^--- .*\n\+\+\+ .*(\n(?=@@ )|\Z)", "", b.get("diff", "")
    ).splitlines()  # without the names; "--- x" may also be a "-- x" that went
    lines = [x if len(x) <= WIDE else f"{x[:WIDE]} … {len(x) - WIDE:,} more characters" for x in lines]
    plus, minus = (sum(x.startswith(c) for x in lines) for c in "+-")
    out = [
        Text(x, "green" if x[:1] == "+" else "red" if x[:1] == "-" else "cyan" if x[:2] == "@@" else "dim")
        for x in lines
    ]
    for was, new in changed(lines):  # the words that differ stand out
        words = [re.findall(r"\w+|\s+|.", lines[n][1:]) for n in (was, new)]
        same = difflib.SequenceMatcher(None, *words, autojunk=False)
        if same.ratio() > 0.5:
            for _, a, z, c, y in (x for x in same.get_opcodes() if x[0] != "equal"):
                for n, row, x, end in ((was, words[0], a, z), (new, words[1], c, y)):
                    out[n].stylize("reverse", 1 + len("".join(row[:x])), 1 + len("".join(row[:end])))
    return Text.assemble(
        (b.get("title") or "changes", "dim"), (f"  +{plus}", "green"), (f" −{minus}", "red")
    ), Text("\n").join(out)


def changed(lines: list[str]) -> Iterator[tuple[int, int]]:
    """(number of a line that went, of the one that came in its place), where as many went as came."""
    for m in re.finditer(r"(-+)(\++)", "".join(x[:1] or " " for x in lines)):
        if len(m[1]) == len(m[2]) and max(len(x) for x in lines[m.start() : m.end()]) < 400:
            yield from zip(range(m.start(1), m.end(1)), range(m.start(2), m.end(2)), strict=True)


@render("event", fold=True)
def event(b: BlockInfo) -> tuple[Text, Text]:
    lines = b.get("text", "").splitlines() or [""]
    more = (b.get("count") or 1) - 1
    return Text("· " + first(lines[0]) + (f" and {more} more" if more else ""), "dim"), Text(
        "\n".join(lines[1:]), "dim"
    )


@render("notice")
def notice(b: BlockInfo) -> Text | tuple[Text, Marked, bool]:
    line = Text(
        "\n".join(filter(None, (b.get("text"), delayed(b)))), "red" if b.get("level") == "error" else "yellow"
    )
    return (line, prose(b), True) if b.get("md") else line


@render("*")
def anything(b: BlockInfo) -> Marked | tuple[Text, Text]:
    """A kind nobody draws yet: its Markdown, else its fields."""
    if b.get("md"):
        return prose(b)
    return Text(b["kind"], "bold"), Text(
        json.dumps(
            {k: v for k, v in b.items() if k not in ("id", "kind", "time")}, indent=1, ensure_ascii=False
        )
    )


# -- status line ----------------------------------------------------------------------------------------
def count(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1000 else str(n)


def rereads(s: SessionInfo, level: str | None, price: bool = False) -> str:
    """What the provider reads again if the next turn has this level; nothing if its cache stays valid."""
    c = s.get("change") or {}
    if level not in c.get("rereads", ()):
        return ""
    dollars = f", ${c['cost']:.2f}" if price and (c.get("cost") or 0) >= 0.005 else ""
    return f"reads about {count(c['tokens'])} again{dollars}"


def thinks(s: SessionInfo) -> str:
    """The level, until the next turn also the one before it, and what the change costs."""
    now, was = s.get("thinking"), (s.get("change") or {}).get("from")
    level = (
        f" • {f'{was} → ' if was not in (None, now) else ''}{now}" if len(s.get("levels") or []) > 1 else ""
    )
    return level + (f", {rereads(s, now)}" if rereads(s, now) else "")


def used(*sessions: SessionInfo) -> dict[str, float]:
    """Tokens of each kind and dollars, also from before lane was started again."""
    return {
        k: sum((x.get(k) or 0) for s in sessions for x in (s["usage"], s["earlier"]))
        for k in ("input", "cached", "written", "output", "cost")
    }


def spent(s: SessionInfo) -> float:
    return used(s)["cost"]


def tokens(u: dict[str, float]) -> str:
    """`input 12k   cached 210k   output 8k   $0.01`"""
    return "   ".join(
        [
            f"{k} {count(u[k])}"
            for k in ("input", "cached", "written", "output")
            if u[k] or k not in ("cached", "written")
        ]
        + [f"${u['cost']:.2f}"]
    )


def waits(s: SessionInfo) -> str:
    """What an agent whose turn is over still waits for, also if that has failed."""
    return "failed; " * ("error" in s) + awaited(s)


def unfinished(s: SessionInfo) -> list[SessionInfo]:
    """The agents that it has started and waits for."""
    return [x for x in app.sessions.values() if x.get("parent") == s["name"] and x["status"] not in ENDED]


def still(s: SessionInfo) -> bool:
    """Is it paused, or does it wait for nothing but such agents?"""
    if s["status"] != "background" or s.get("jobs") or s.get("timers"):
        return s["status"] == "paused"
    return bool(its := unfinished(s)) and all(map(still, its))


def awaited(s: SessionInfo) -> str:
    if its := unfinished(s):
        held = sum(map(still, its))
        return f"waits for {len(its)} agent{'s' * (len(its) > 1)}{f', {held} paused' if held else ''}"
    if jobs := s.get("jobs"):
        return (
            f"waits for {first(jobs[0]['name'], 30)}, {span(time.time() - jobs[0]['since'])}"
            if len(jobs) == 1
            else f"waits for {len(jobs)} jobs"
        )
    return "waits for a timer" if s.get("timers") else "waits for a command"


def at_work() -> BlockInfo | None:
    """What goes on for you though the agent has no turn, such as shortening its conversation or a command of yours."""
    return next(
        (
            b
            for b in app.blocks.get(app.current, {}).values()
            if (b["kind"] == "notice" or b.get("by") == "user") and b.get("state") == "running"
        ),
        None,
    )


QUIET = 120  # seconds without a sign after which an agent or a job is called quiet
signs: dict[str, float] = {}  # agent → when something last came from it, see follow() in agents.py


def quiet(name: str) -> str:
    """For how long nothing has come from an agent that works, if that is unusual."""
    silent = time.time() - signs.setdefault(name, time.time())
    return f"quiet {span(silent)}" if silent > QUIET else ""


def cut_off(s: SessionInfo) -> bool:
    """Did it end before it had finished, and not because you have stopped it?"""
    blocks = reversed(app.blocks.get(s["name"], {}).values())
    last = itertools.takewhile(lambda b: b["kind"] == "notice", blocks)  # what came after all work
    return any(b.get("cut") and b["text"] != "stopped" for b in last)


@panel("status", "status")
def status() -> Text:
    s = app.session
    out = Text(no_wrap=True, overflow="ellipsis")
    if not s:
        return out.append(f"■ {app.current} is closed", "yellow") if app.sessions else out
    works, began, what = (
        s["status"] == "working",
        s["since"],
        waits(s) if s["status"] == "background" else "asleep" if asleep(s) else stands(s),
    )
    if cut := bool(s.get("cut")) or s["status"] == "idle" and cut_off(s):
        what = "cut off"
    if not works and (b := at_work()):
        works, began, what = True, b.get("time"), "working"
    since = f" {time.time() - began:.0f}s" if works and began else ""
    if app.question(s["name"], sign=True):
        out.append(f"? {s['name']} asks you", "yellow")
    else:
        out.append(
            f"{STANDS['working' if works else stands(s)][0]} {s['name']} {what}{since}",
            "yellow" if works else "red" if "error" in s else "yellow" if cut else "green",
        )
        if works and (silent := quiet(s["name"])):
            out.append(f"  {silent}", "yellow")
        if "error" in s and any(x.get("parent") == s["name"] and "error" in x for x in app.sessions.values()):
            out.append("  @all go on: its agents, too", "dim")
        if app.lanes:
            out.append(f"  {short(str(app.root))}", "dim")
        if app.pane.answered:
            out.append("  ● new answer", "cyan")
        if works and app.typing and not app.pane.large:  # elsewhere it brings you back to the message
            out.append("  esc stops", "dim")
    if s.get("model"):
        out.append(
            f"  {s['model'].split('/', 1)[-1] if s.get('alone', True) else s['model']}" + thinks(s), "dim"
        )
    else:
        out.append("  no model: /model, /login", "yellow")
    if s.get("context"):
        out.append(f"  {count(s['context'])}" + (f"/{count(s['window'])}" if s.get("window") else ""), "dim")
    if s.get("hit") is not None and used(s)["cached"]:
        out.append(f"  cache {s['hit']:.0%}", "dim")
    if app.spent:
        out.append("  " + (f"${spent(s):.2f} of " if s.get("parent") else "") + f"${app.spent:.2f}", "dim")
    if s.get("timers"):
        out.append(f"  {s['timers']} timer{'s' if s['timers'] > 1 else ''}", "cyan")
    if app.state.get("status"):
        out.append(f"  {app.state['status']}")
    if app.updated:
        out.append("  lane was updated: /quit and start it again", "yellow")
    return out


@command("look", "send the agent on screen what you see, without the message box")
def look(args: str) -> None:
    def send() -> None:
        box = app.base.query_one("#prompt").region
        rows = ["".join(s.text for s in x).rstrip() for x in app.screen._compositor.render_strips()]
        app.send(
            "event",
            event="ui.look",
            fields={"text": "\n".join("" if box.y < y < box.bottom else x for y, x in enumerate(rows))},
        )

    app.tick()  # what was saved just now is loaded
    app.call_after_refresh(lambda: app.call_after_refresh(send))


# -- keys ---------------------------------------------------------------------------------------------------
def working() -> bool | str | None:
    """Is there something to stop? An agent that another one started can also be kept from beginning."""
    s = app.session or {"status": ""}
    return s["status"] == "working" or s.get("parent") and s["status"] in ("waiting", "starting")


@key(
    "escape",
    "back to the conversation and the message box; there stop the agent, else decline a question",
    typing=True,
    short="back",
)
def escape() -> None:
    if (
        app.pane.asked and not app.pane.asked.passing
    ):  # it may never come, and is no reason to do nothing else
        app.pane.forget()
    asked = app.question(app.current)
    if asked and not app.answers(asked, time.time()):  # it came just now, so you meant something else
        asked = None
    if not app.typing:
        app.type()
    elif app.pane.large or app.pane.asked and app.pane.asked.passing:
        app.pane.put_away()
    elif app.whole and app.whole[1].is_attached:
        app.close_whole()
    elif asked and not (
        asked.get("free") and working()
    ):  # this one and nothing else; what a turn asks goes with the turn
        app.reply(asked, None)
    elif (
        working() or at_work() or any(b["state"] == "queued" for b in app.unread())
    ):  # a hook has it, which may hang
        app.send("stop")
    else:
        app.send(
            "stop", maybe=True
        )  # what you sent just now may have begun, and lane knows it before we hear of it


def scroll(n: int) -> None:
    if app.pane.large:
        return app.pane.large.page(n)
    page = app.log_view.size.height - 2
    if n < 0 or app.reading:  # else you are at the end and stay there
        app.log_view.scroll_relative(
            y=n * page, animate=False, immediate=True
        )  # the next key may come before it is drawn


key("shift+down", "next message, yours or the answer", short="message")(lambda: app.go_message(1))
key("shift+up", "previous message, yours or the answer; also from the message box, while the agent works")(
    lambda: app.go_message(-1)
)
key("tab", "on to the message box, and from there back")(lambda: app.pane.step(1))
key(
    "Z",
    "hide all steps: only your messages and the last answer to each; again: everything",
    short=lambda: "everything" if app.all_folded else "answers",
)(lambda: app.fold_all())
key("z", "hide or show the steps of this turn")(lambda: app.fold_turn())
key(
    "s",
    "the block without pictures: formulas and diagrams as they were written, charts in characters; again: with them",
    short=lambda: ("pictures" if app.is_plain(app.here().data) else "text") if app.turns(app.here()) else "",
)(lambda: app.turn_over(app.chosen()) if app.turns(app.chosen()) else None)
key("S", "the same for everything, also in the pane")(lambda: app.turn_over())
key("y", "copy the block", short="copy")(lambda: app.copy())
key("Y", "copy the picture", short=lambda: "picture" if app.picture_of(app.here()) else "")(
    lambda: app.copy_picture(app.picture_of(app.chosen()))
)
key("q", "quote the selected text, or the block, in your message", short="quote")(lambda: app.quote())
key("ctrl+o", "calls, with their code and output: open the last one, all, or none", short="calls")(
    lambda: app.fold_kind("tool")
)
key("ctrl+t", "thinking: open the last one, all, or none", short="thinking")(
    lambda: app.fold_kind("thinking")
)
key("o", "open the block in your editor", short="editor")(lambda: app.open_block())
key("down", "next block")(lambda: app.go(1))
key("up", "previous block")(lambda: app.go(-1))
key("j", "next block")(lambda: app.go(1))
key("k", "previous block")(lambda: app.go(-1))
key("J", "next message, yours or the answer")(lambda: app.go_message(1))
key("K", "previous message, yours or the answer")(lambda: app.go_message(-1))
key("pageup", "scroll up", typing=True)(lambda: scroll(-1))
key("pagedown", "scroll down", typing=True)(lambda: scroll(1))
key("ctrl+home", "beginning of the conversation")(lambda: app.to_start())
key("ctrl+end", "end of the conversation")(lambda: app.to_end())
key("g", "first block")(lambda: app.go_first())
key("G", "last block")(lambda: app.go_last())
key("space", "fold or unfold the block, also an agent or a table, which enter opens")(lambda: app.fold())
key("alt+q", "quote the selected text in your message", typing=True)(lambda: app.quote())
key("alt+t", "think more: the next thinking level, after the highest the lowest", typing=True)(
    lambda: level_step()
)
key("shift+tab", "back to the place before: the message box, or what stands above it", typing=True)(
    lambda: app.pane.step(-1)
)
key("ctrl+l", "choose a model")(lambda: app.run_command("/model"))
key("ctrl+p", "next model")(lambda: model_step(1))
key("ctrl+g", "write the message in your editor")(lambda: app.edit_prompt())
key(
    "ctrl+x",
    "copy what you are in: the block, the agent's last answer, the table; in the message box cut what is selected",
)(lambda: app.copy())
key("ctrl+z", "suspend lane; `fg` brings it back")(lambda: app.press_z())
key(
    "ctrl+down",
    "open what was shown last in the pane, or without that the list below the message box; and back",
    typing=True,
)(lambda: app.pane.enter())
key("ctrl+minus", "undo in the message box")(lambda: app.base.query_one("#prompt").action_undo())
key("ctrl+b", "move the running call to the background")(lambda: app.send("background"))
key("question_mark", "all keys and commands", short="keys")(lambda: app.run_command("/help"))


# -- commands ------------------------------------------------------------------------------------------------------
async def model_rows() -> list[tuple[str, str]]:
    """[(name, label)] of all models, those with a key first."""
    s = app.session or {}  # of the agent that is on the screen now, whatever is there when lane has answered
    models, now = (await app.ask("models"))["models"], s.get("model")
    return [
        (
            name := f"{m['provider']}/{m['id']}",
            name + "   now" * (name == now) + "   (no key)" * (not m.get("available")),
        )
        for m in sorted(models, key=lambda m: not m.get("available"))
    ]


def covered(r: dict[str, Any], key: str, save: bool) -> str:
    """What to add when you made something the default, but this project has its own; r: the answer of `set`."""
    return "; new conversations here begin with the default of this project" * (
        save and r["settings"][key]["from"] == "this project"
    )


def nothing(before: list[str]) -> dict[str, str]:
    """For a command that asks with a list if nothing follows it."""
    return {}


@command("model", "choose a model: /model [name], add ! to keep it as the default", words=nothing)
async def model(args: str, to: str | None = None) -> None:
    """to: the agent it is for, else the one on screen as it is called."""
    to, was = to or app.current, (app.session or {}).get("model")
    want, save = args.rstrip("!").strip(), args.endswith("!")
    if not want:
        with app.coming():
            rows = await model_rows()
        want = await app.pick("Model", rows, was)
        if not want:
            return
    r = await app.ask("set", session=to, model=want, save=save, **({"settings": {}} if save else {}))
    missing = f"; there is no key for {r['no_key']}: /login {r['no_key']}" if r.get("no_key") else ""
    app.notify(
        f"model {r['model']}{missing}{covered(r, 'defaultModel', save)}",
        severity="warning" if missing else "information",
    )


def level_rows(to: str | None = None) -> list[tuple[str, str]]:
    """[(level, label)] of what the model of an agent, or of the one on screen, offers, and what a change costs."""
    s: SessionInfo = app.sessions.get(to or app.current) or {}
    fit = s.get("levels") or ()
    return [
        (
            x,
            "   ".join(
                y for y in (x, "now" if x == s.get("thinking") else "", rereads(s, x, price=True)) if y
            ),
        )
        for x in (fit if len(fit) > 1 else LEVELS)
    ]


async def offered(to: str) -> list[str] | tuple[str, ...]:
    """The levels of the model of an agent. If it had none, lane looks again: models.json may say something else by now."""
    if len((app.sessions.get(to) or {}).get("levels") or LEVELS) < 2:
        await app.ask("set", session=to)
    return (app.sessions.get(to) or {}).get("levels") or LEVELS


async def level_step() -> None:
    to = app.current
    async with app.stepping:
        r = await app.ask("set", session=to)  # what is on the screen may be a key behind
        fit = r["levels"] or LEVELS
        if len(fit) < 2:
            app.notify("this model has no thinking levels")
        else:
            await thinking(fit[(fit.index(r["thinking"] or "medium") + 1) % len(fit)], to)


async def model_step(n: int) -> None:
    """Through the models of `enabledModels` in your settings, else through those you have a key for."""
    from fnmatch import fnmatch

    to = app.current
    names = [f"{m['provider']}/{m['id']}" for m in (await app.ask("models"))["models"] if m.get("available")]
    wanted = [
        re.sub(rf":({'|'.join(LEVELS)})$", "", p.lower()) for p in app.settings.get("enabledModels") or []
    ]
    if wanted:
        names = [
            x
            for x in names
            if any(fnmatch(x.lower(), p) or fnmatch(x.lower().split("/", 1)[1], p) for p in wanted)
        ]
        if not names:
            raise RuntimeError(
                f"no model with a key fits {', '.join(wanted)}, your models for ctrl+p in /settings"
            )
    async with app.stepping:
        now = (await app.ask("set", session=to))["model"]
        if names:
            await model(names[(names.index(now) + n) % len(names) if now in names else 0], to)


@command(
    "thinking",
    "how much the model thinks: /thinking [level], add ! to keep it as the default",
    words=lambda _: dict.fromkeys((app.session or {}).get("levels") or LEVELS, ""),
)
async def thinking(args: str, to: str | None = None) -> None:
    to = to or app.current  # as in model()
    level, save = args.rstrip("!").strip(), args.endswith("!")
    if level and level not in LEVELS:
        raise RuntimeError(f"There is no thinking level {level!r}. Use one of: {', '.join(LEVELS)}.")
    if not level:
        s = app.sessions.get(to) or {}
        with app.coming():
            fit = await offered(to)
        if len(fit) < 2:
            return app.notify("this model has no thinking levels")
        level = await app.pick("Thinking", level_rows(to), s.get("thinking"))
    if level:
        r = await app.ask("set", session=to, thinking=level, save=save, **({"settings": {}} if save else {}))
        now, s = r.get("thinking", level), app.sessions.get(to) or {}
        late = s.get("status") == "working" and now != (s.get("change") or {}).get("from")
        app.notify(
            f"thinking: {now}"
            + (f" ({level} is not offered)" if now != level else "")
            + (", from the next turn. Esc stops the agent if you want it now." if late else "")
            + (more := covered(r, "defaultThinkingLevel", save)),
            timeout=5 if late or more else 2,
        )


@command("login", "store an API key: /login provider", words=nothing)
async def login(args: str) -> None:
    with app.coming():
        got = await app.ask("models")
    if args and args not in got["providers"]:
        from lane.providers import no_provider

        raise RuntimeError(no_provider(args, got["providers"]))
    provider = args or await app.pick(
        "Provider", [(p, p) for p in sorted({m["provider"] for m in got["models"]})]
    )
    k = provider and await app.prompt(f"API key for {provider}", password=True)
    if k:
        await app.ask("login", provider=provider, key=k)
        app.notify(f"key for {provider} stored")


@command("logout", "forget a stored API key: /logout provider", words=nothing)
async def logout(args: str) -> None:
    if not args:
        raise RuntimeError("Usage: /logout provider")
    app.notify((await app.ask("logout", provider=args))["result"])


@command(
    "cap", "spending cap in dollars for this run: /cap 5, or /cap off", words=lambda _: {"off": "no cap"}
)
async def cap(args: str) -> None:
    s = SETTINGS["spendingCap"]
    want = None if args == "off" else s.read(args)
    if not s.fits(want):
        raise RuntimeError(f"not an amount: {args}")
    r = await app.ask("set", session=app.current, **({"cap": want} if args else {}))
    app.notify(
        f"${r['spent']:.2f} spent since lane was started here, also by scripts; cap {'off' if r['cap'] is None else '${:.2f}'.format(r['cap'])}"
    )


@command("new", "another conversation in this folder: /new [name]")
async def new(args: str) -> None:
    with app.coming():
        name = (await app.ask("new", name=args or "main"))["name"]
        app.drafts.pop(name, None)  # it was for a closed one of this name
        await app.show_session(name)


@command(
    "btw",
    "ask on the side while the agent here goes on; the agent btw answers: /btw question",
)
async def btw(args: str) -> None:
    if not args:
        raise RuntimeError("Usage: /btw question")
    await app.ask("fork", session=app.current, aside=args)


@command("reload", "restart the interface; plugins do not need it")
def reload(args: str) -> None:
    app.reload()


@command(
    "trust",
    "use this project's settings, models, plugins and MCP servers; /trust off",
    words=lambda _: {"off": "no longer"},
)
async def trust(args: str) -> None:
    if args not in ("", "off"):
        raise RuntimeError("Usage: /trust or /trust off")
    app.notify((await app.ask("trust", yes=args != "off"))["result"])


@command(
    "theme",
    "colours of the interface: /theme [name], add ! to keep them",
    words=lambda _: dict.fromkeys(sorted(app.available_themes), ""),
)
async def theme(args: str) -> None:
    name, save = args.rstrip("!").strip(), args.endswith("!")
    name = name or await app.pick(
        "Theme", [(t, f"{t}   now" if t == app.theme else t) for t in sorted(app.available_themes)], app.theme
    )
    if name and name not in app.available_themes:
        raise RuntimeError(f"no theme {name!r}")
    if (
        name
        and save
        and (await app.ask("set", session=app.current, settings={"theme": name}))["settings"]["theme"]["from"]
        == "this project"
    ):
        app.notify("this project has a theme of its own, which counts here when lane starts")
    if name:
        app.theme = name


def kinds() -> set[str]:
    return {
        "thinking",
        *(r["kind"] for r in renderers),
        *(b["kind"] for b in app.blocks.get(app.current, {}).values()),
    } - {"*"}


@command(
    "fold",
    "hide all steps (all), show them again (none), or open and fold a kind, such as tool",
    words=lambda _: {
        "all": "only messages and answers",
        "none": "all steps again",
        **dict.fromkeys(sorted(kinds()), ""),
    },
)
def fold(args: str) -> Coroutine[None, None, None] | None:
    if args in ("all", "none"):
        return app.fold_all(args == "all")
    known = kinds()
    if args and args not in known:
        return app.notify(
            f"there is no kind {args!r}; there are {', '.join(sorted(known))}", severity="error"
        )
    app.fold_kind(args or "tool")


@command("show", "open a file, as a table if it is one, or what is in the pane: /show results.json")
def show(args: str) -> None:
    if not args:
        app.begin("/show ")
        return app.menu.look(tab=True)
    with contextlib.suppress(ValueError):  # an apostrophe
        args = word[0] if len(word := shlex.split(args)) == 1 else args  # in quotes, as @ writes it
    app.pane.again(args)
    if any(p["name"] == args for p in panels):
        if f"panel-{args}" not in app.pane.panels:
            app.notify(f"the panel {args} is empty; it opens when it shows something")
    else:  # the agent knows all others, also by their names
        app.send("show", path=args)


@command("tour", "the interface, explained in a made-up project; then you are back here")
def tour(args: str) -> None:
    app.alive(b"p\n")  # we are silent meanwhile
    try:
        with app.elsewhere():
            subprocess.run([sys.executable, "-P", "-m", "lane.cli", "tour"], check=False)
    finally:
        app.alive()


@command("detach", "leave; everything here goes on, and `lane` returns to it")
def detach(args: str) -> None:
    app.leave(
        *[] if app.lanes else ["lane goes on here; `lane` returns to it, `lane stop` ends it"]
    )  # `lanes` lists it


@command("quit", "leave, and end what runs here; the conversations stay listed, `lane` goes on with them")
async def quit_(args: str) -> None:
    await app.quit()
