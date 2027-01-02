"""The history: search what was said, and take it into your message, go there, fork from there or go back to it. One screen, and a plugin like defaults.py."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.containers import Container, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static

from lane.core.wire import BlockInfo, Request
from lane.ui.agents import plain, whose
from lane.ui.api import app, command, key, on
from lane.ui.choices import Choices, keys_line, span
from lane.ui.code import Marked
from lane.ui.dialogs import Search
from lane.ui.find import MOST, Texts, marks, places

SLICE = 0.03  # seconds to search for letters at a time; then you see what there is, and it goes on


Row = dict[str, Any]  # one thing that was said, as entry() makes it


# -- searching -------------------------------------------------------------------------------------------------
def entry(
    name: str,
    b: BlockInfo,
    cut: bool = False,
    open: bool = True,
    agent: bool = False,
    folder: str | None = None,
) -> Row:
    """One thing that was said. "open": its conversation is; "cut": it is no longer in it; "folder": of the conversation, whatever it is called."""
    text = str((b.get("text") if b["kind"] == "user" else b.get("md")) or "")
    old = re.search(r"-(\d{13})[.-]", str(b["id"]))  # of a log without times: when that lane was started
    when = b["time"] if isinstance(b.get("time"), (int, float)) else int(old[1]) / 1000 if old else 0
    folder = folder or app.sessions.get(name, {}).get("folder") or name
    return {
        "at": (folder, b["id"]),
        "name": name,
        "id": b["id"],
        "mine": b["kind"] == "user",
        "text": text,
        "when": when,
        "cut": cut,
        "open": open,
        "agent": agent,
        "folder": folder,
    }


def said(name: str, blocks: Iterable[BlockInfo], **more: Any) -> list[Row]:
    """The rows of a conversation."""
    return [
        entry(name, b, **{"cut": b.get("cut", False), **more})  # ty: ignore[invalid-argument-type]
        for b in blocks
        if b["kind"] in ("user", "text")
        and b.get("text" if b["kind"] == "user" else "md")
        and b.get("state") not in ("running", "withdrawn")
    ]


def count(text: str, words: Iterable[str]) -> int:
    """How many of the words are in a text."""
    low = text.lower()
    return sum(bool(places(w, low)) for w in words)


def search(texts: Texts, query: str) -> list[int]:
    """The numbers of the texts that have all words, the best first: as you typed them, at the beginning of a word, beside each
    other. If those are few, also what has only their letters. Among equals the order stays."""
    words, low, texts.more = query.lower().split(), texts.low, False
    begins, whole = [re.compile(rf"(?<!\w){re.escape(w)}") for w in words], " ".join(words)
    fits = lambda x: sum(
        f" {w}" in x or bool(b.search(x)) for w, b in zip(words, begins, strict=True)
    )  # after a space is the usual case, and quick
    hits = sorted(texts.having(words), key=lambda i: -fits(low[i]) - (len(words) > 1 and whole in low[i]))
    if len(hits) < MOST:
        hits += [i for i in texts.near(words, MOST, SLICE) if i not in hits]
    return hits


def line(text: str, words: Sequence[str]) -> str:
    """The line that shows most of the words, without the signs of Markdown; else the first one."""
    best = max(text.split("\n"), key=lambda x: count(x, words)) if words else text
    return plain(best, 10_000) or plain(text, 10_000)


def part(text: str, words: Sequence[str], most: int) -> str:
    """At most so much of a text, from a little before its first match on: a long one takes too long to draw for each key."""
    first = min(marks(text, words), default=(0, 0))[0] if len(text) > most else 0
    start = text.rfind("\n", 0, first - most // 4) + 1 if first > most // 2 else 0
    return "…\n\n" * bool(start) + text[start : start + most] + "\n\n…" * (len(text) > start + most)


# -- the screen ------------------------------------------------------------------------------------------------
class Found(Choices):
    if TYPE_CHECKING:
        screen: History

    def move(self, n: int) -> None:
        super().move(n)
        if self.is_mounted:
            self.screen.draw()


class History(Search):
    """The list with the search box below it, and beside or below that the chosen message with what it answers, or its answer."""

    DEFAULT_CSS = """
    History #left { width: 9fr; height: 100%; }
    History #list { height: 1fr; align-vertical: bottom; }
    History #rows { height: auto; max-height: 100%; }
    History #preview { width: 11fr; align-vertical: bottom; }
    History Input, History Input:focus { height: 2; border: none; border-top: solid $surface-lighten-2; padding: 0 1; background: ansi_default; border-title-color: $text-muted; }
    History.narrow #found { layout: vertical; }
    History.narrow #left, History.narrow #preview { width: 100%; height: 1fr; }
    History.narrow #preview { align-vertical: top; border-left: none; border-top: solid $surface-lighten-2; }
    """
    BINDINGS = Search.keys_for(
        {
            "ctrl+up": "step(-1, True)",
            "ctrl+down": "step(1, True)",
            "pageup": "page(-1)",
            "pagedown": "page(1)",
            "shift+up": "scroll(-3)",
            "shift+down": "scroll(3)",
            "ctrl+r": "older",
            "enter": "do('enter')",
            "ctrl+g": "do('ctrl+g')",
            "ctrl+f": "do('ctrl+f')",
            "ctrl+b": "do('ctrl+b')",
            "tab": "everywhere",
            "escape,ctrl+c": "dismiss(None)",
        }
    )

    def __init__(self, query: str = "", everywhere: bool = False, going: bool = False) -> None:
        super().__init__()
        self.words, self.everywhere, self.list = query, False, Found(self.one, id="rows")
        # Enter goes there: you look for a place, or as with lane -r for a conversation, not for a message to take
        self.choosing = everywhere or going
        self.left: dict[bool, tuple[str, str] | None] = {}  # everywhere → at: what was chosen there
        self.titles: dict[
            tuple[str, str], str
        ] = {}  # at → how its conversation began: without words there is one row for each of all conversations
        self.coming = everywhere  # whether those of all conversations are still to come
        self.waits: str | None = None  # a key that was pressed before they came
        # of this conversation; True: of all. The texts to search in have the last one first
        self.rows: dict[bool, list[Row]] = {}
        self.texts: dict[bool, Texts] = {}
        self.have(False, said(app.current, app.blocks.get(app.current, {}).values()))
        self.find(query)
        if self.hits and not query:  # your last message, or the one before the block where you are
            ids, here = list(app.blocks[app.current]), app.here()
            before = set(ids[: ids.index(here.data["id"])] if here else ids)
            self.list.at = next(
                (i for i, r in reversed([*enumerate(self.hits)]) if r["mine"] and r["id"] in before), 0
            )
        if everywhere:
            self.call_after_refresh(self.action_everywhere)

    def have(self, everywhere: bool, rows: list[Row]) -> None:
        self.rows[everywhere], self.texts[everywhere] = (
            rows,
            Texts(f"{r['name']} {r['text']}" if everywhere else r["text"] for r in reversed(rows)),
        )  # in the list of all it begins with that

    def compose(self) -> Iterator[Widget]:
        with Container(id="found"):
            with Vertical(id="left"):
                with Vertical(id="list"):
                    yield self.list
                yield Input(self.words, id="words", placeholder="search", select_on_focus=False)
            with VerticalScroll(id="preview", can_focus=False):
                yield Static(id="said", markup=False)
        yield Static(id="keys", markup=False)

    def on_mount(self) -> None:
        app.call(self.load, app.current, what="history")

    async def load(self, name: str | None = None) -> None:
        """Also what was cut, and what is not open: only the files have that."""
        try:
            got = (await app.ask("history", session=name))["conversations"]
        finally:
            self.coming = self.coming and bool(name)
        if self not in app.screen_stack:  # closed meanwhile
            return
        all_, best = (
            [
                said(
                    c["name"], c["blocks"], open=c["open"], agent=c["agent"] and not name, folder=c["folder"]
                )
                for c in got
            ],
            {},
        )
        # a copy has the same blocks: a search finds them once, where they still are, on screen, open, or where they were said
        for r in sorted(
            (r for x in all_ for r in x),
            key=lambda r: (
                r["cut"],
                r["name"] != app.current,
                not r["open"],
                whose(r["id"]) != r["folder"],
            ),
        ):
            r["again"] = best.setdefault(r["id"], r) is not r
        rows = [
            r
            for x in sorted(
                filter(None, all_), key=lambda x: (x[0]["name"] == app.current, max(r["when"] for r in x))
            )
            for r in x
        ]
        if not name or any(r["cut"] for r in rows):
            self.have(not name, rows)
            self.find(self.words, stay=True)
        if self.waits and not self.coming:
            self.action_do(self.waits)

    # -- choosing
    @property
    def row(self) -> Row | None:
        return self.list.row

    @property
    def hits(self) -> list[Row]:
        return self.list.rows

    @property
    def at(self) -> tuple[str, str] | None:
        return self.row["at"] if self.row else None

    def find(self, query: str, stay: bool = False) -> None:
        """List what has these words. The best is chosen, or with `stay` what was chosen before."""
        at, self.words, rows, texts = (
            self.at,
            query,
            self.rows.get(self.everywhere, []),
            self.texts.get(self.everywhere),
        )
        hits = (
            [r for i in reversed(search(texts, query)) if not (r := rows[~i]).get("again")]
            if query.strip() and texts
            else [r for r in rows if not r["agent"]]
        )
        self.titles = {}
        if self.everywhere and not query.strip():
            mine = [r for r in hits if r["mine"]]
            left = {
                r["folder"] for r in mine if not r["cut"]
            }  # one that went back to before its first message has a row, too
            mine = [r for r in mine if r["folder"] not in left or not r["cut"]]
            last, begin = {r["folder"]: r for r in mine}, {r["folder"]: r["text"] for r in reversed(mine)}
            hits, self.titles = (
                [r for r in mine if last[r["folder"]] is r],
                {r["at"]: begin[n] for n, r in last.items()},
            )
        self.list.show(
            hits,
            next((i for i, r in enumerate(hits) if r["at"] == at), len(hits) - 1) if stay else len(hits) - 1,
        )
        if query.strip() and texts and texts.more:
            self.call_after_refresh(lambda: self.words == query and self.find(query, stay=True))

    def action_step(self, n: int, mine: bool = False) -> None:
        """n rows on, as far as there are some, or to the next message of yours."""
        i = self.list.at
        there = range(i + 1, len(self.hits)) if n > 0 else range(i - 1, -1, -1)
        if mine:
            n = next((j - i for j in there if self.hits[j]["mine"]), 0)
        self.list.move(n)

    def action_older(self) -> None:
        """As in a shell: the match before this one; as long as you search for nothing, your message before."""
        self.action_step(-1, mine=not self.words.strip())

    def action_page(self, n: int) -> None:
        self.action_step(n * max(1, self.list.size.height - 1))

    def action_scroll(self, n: int) -> None:
        self.query_one("#preview").scroll_relative(y=n, animate=False)

    def action_everywhere(self) -> None:
        if self.everywhere and not app.sessions:  # there is no other list
            return
        self.left[self.everywhere] = self.at
        self.everywhere = not self.everywhere
        if first := True not in self.rows:
            self.have(True, self.rows[False])
            self.coming = True
        self.find(self.words, stay=True)
        if self.at != (old := self.left.get(self.everywhere)) and old in (
            ats := [r["at"] for r in self.hits]
        ):  # as you left it
            self.list.move(ats.index(old) - self.list.at)
        if first:
            app.call(self.load, what="history")

    def action_do(self, key: str) -> None:
        if self.coming and (self.choosing or not self.row):
            self.waits = key
            return
        if do := next((do for k, do, _ in self.keys() if k == key and do), None):
            app.call(self.leave, do, {**self.row, "whole": self.at in self.titles}, what="history")  # ty: ignore[invalid-argument-type]

    async def leave(self, do: str, row: Row) -> None:
        where = (
            f" {row['name']} to “{plain(row['text'], 60)}”" * self.everywhere
        )  # it may be another one than that on screen
        if do != "back" or await app.pick(
            f"Rewind{where}? Files, variables, jobs, agents and the pane stay as they are now, and what is cut stays in the history.",
            [(True, "rewind"), (False, "no")],
            search=False,
        ):
            self.dismiss((do, row, self.words.lower().split()))

    def keys(self) -> list[tuple[str, str | None, str]]:
        """[(key, what act() does, how it is called)] for the chosen row. Enter takes a message, and opens a conversation."""
        r = self.row
        out = [
            *[("tab", None, "back to this conversation" if self.everywhere else "all conversations")]
            * bool(app.sessions),
            ("esc", None, "close"),
        ]
        if not r:
            return out
        whole = r["at"] in self.titles
        there = [] if r["cut"] and not whole else [("go", "go there")] if r["open"] else [("open", "open it")]
        take = not whole and not self.choosing
        first = (
            [("enter", "take", "take it"), *(("ctrl+g", *x) for x in there)]
            if take
            else [("enter", *x) for x in there]
        )
        return [
            *first,
            ("ctrl+f", "fork", "fork from there"),
            *[("ctrl+b", "back", "rewind to there")] * r["open"],
            *out,
        ]

    # -- drawing
    def draw(self) -> None:
        if not self.query("#keys"):  # not on the screen yet
            return
        wide = self.size.width >= 100
        some = (
            ", loading …"
            if self.everywhere and self.coming
            else f", {len(self.hits)} of {len(self.rows[self.everywhere])}"
            if self.words.strip()
            else ""
        )
        self.query_one(
            Input
        ).border_title = f" {'all conversations' if self.everywhere else 'this conversation'}{some} "
        keys = ((k, what if wide else what.split(" ")[0]) for k, _, what in self.keys())
        self.query_one("#keys", Static).update(keys_line(keys, 3 if wide else 2))
        self.call_after_refresh(self.preview, self.at, self.words)

    def one(self, r: Row, chosen: bool, width: int) -> Text:
        """A row: how long ago, and what was said, or the line of it that matches."""
        words = self.words.lower().split()
        out = (
            Text(no_wrap=True, overflow="ellipsis", end="")
            .append("▌" if chosen else " ", "bold cyan")
            .append(f"{span(time.time() - r['when']) if r['when'] else '':>4} ", "dim")
        )
        if self.everywhere:
            out.append(f"{r['name'][:10]:<10} ", "" if r["open"] else "dim")
        out.append("› " if r["mine"] else "    ", "cyan")
        text = line(self.titles.get(r["at"], r["text"]), words)
        first = min((a for a, _ in marks(text, words)), default=0)
        if first > (room := max(0, width - len(out) - 12)):  # so that the match can be seen
            text = "…" + text[first - room // 3 :]
        said = Text(text, "bold" if r["mine"] else "")
        for a, b in marks(text, words):
            said.stylize("yellow", a, b)
        out.append_text(said)
        if r["at"] in self.titles and r["text"] != self.titles[r["at"]]:
            last = f"  … {line(r['text'], ())}"
            out.truncate(max(width * 4 // 5, width - len(last)), overflow="ellipsis")
            out.append(last, "dim")
        if r["cut"]:
            out.stylize("dim")
        out.truncate(width, overflow="ellipsis")
        return out

    def pair(self, r: Row) -> tuple[Row | None, Row | None]:
        """What stands above and below a message in the preview: the question of an answer, the last answer to a question."""
        rows = [x for x in self.rows[self.everywhere] if x["folder"] == r["folder"]]
        i = rows.index(r)
        if not r["mine"]:
            return next((x for x in reversed(rows[:i]) if x["mine"]), None), None
        end = next((n for n in range(i + 1, len(rows)) if rows[n]["mine"]), len(rows))
        return None, rows[end - 1] if end > i + 1 else None

    def drawn(self, r: Row, text: str, width: int) -> Text:
        """What is shown of a message, as in the conversation, as one text."""
        out, console = Text().append("› " if r["mine"] else "", "bold cyan"), self.app.console
        body = Text(text, "bold") if r["mine"] else Marked(text)
        for s in console.render(body, console.options.update_width(width)):
            out.append(s.text, s.style)
        return out

    def preview(self, at: list[int] | tuple[str, str] | None, query: str) -> None:
        """The chosen message, from the first match on."""
        if (at, query) != (self.at, self.words) or not self.query(
            "#said"
        ):  # you went on meanwhile, or closed it
            return
        r, view, words = self.row, self.query_one("#preview"), query.lower().split()
        if not r:
            return self.query_one("#said", Static).update("")
        width, (above, below) = max(10, view.size.width - 2), self.pair(r)
        out, above, below = (
            self.drawn(r, part(r["text"], words, 10_000), width),
            *(x and self.drawn(x, part(x["text"], (), 1000), width) for x in (above, below)),
        )
        spots = marks(out.plain, words)
        if not spots:  # a long word is broken over two lines
            at = [i for m in re.finditer(r"\S(.*\S)?", out.plain) for i in range(*m.span())]
            spots = [(at[a], at[b - 1] + 1) for a, b in marks("".join(out.plain[i] for i in at), words)]
        for a, b in spots:
            out.stylize("black on yellow", a, b)
        for x in (above, below):
            x and x.stylize("dim")
        self.query_one("#said", Static).update(Text("\n").join([x for x in (above, out, below) if x]))  # ty: ignore[invalid-argument-type]
        top = (above.plain.count("\n") + 1 if above else 0) + (
            out.plain.count("\n", 0, min(spots)[0]) if spots else 0
        )
        view.scroll_to(y=max(0, top - view.size.height // 3), animate=False)

    # -- events
    def on_resize(self) -> None:
        self.set_class(self.size.width < 100, "narrow")
        self.call_after_refresh(self.draw)

    def typed(self, words: str) -> None:
        self.find(words)


@on("renamed")
def renamed(m: Request) -> None:
    """The list is open."""
    for s in app.screen_stack:
        if isinstance(s, History):
            for r in {id(r): r for rows in s.rows.values() for r in rows}.values():
                if r["name"] == m["old"]:
                    r["name"] = m["new"]
            s.find(s.words, stay=True)


# -- what the keys do ------------------------------------------------------------------------------------------
@key(
    "ctrl+r",
    "history: search it, take an earlier message or answer into yours, go there, fork from there or go back to it",
)
def history() -> None:
    open_("")


@command(
    "history", "search what was said: take it into your message, go there, fork from there or go back to it"
)
def open_(args: str) -> None:
    """/history --all: at once in all conversations, as with lane -r. /history --go: Enter goes there, as with `/` in the conversation."""
    how, _, rest = args.partition(" ")
    everywhere, going = how == "--all", how == "--go"

    def then(did: tuple[str, Row, list[str]] | None) -> None:
        if did:
            app.call(act, *did, what="history")
        elif not app.sessions:  # lane -r in a folder that lists none
            app.run_command("/new")

    if not isinstance(app.screen, ModalScreen):
        app.push_screen(History(rest.strip() if everywhere or going else args, everywhere, going), then)


async def wait_for(hint: str, op: str, **fields: str | None) -> dict[str, Any]:
    app.hint(hint)  # a call that runs may take seconds to stop, and large values to copy
    try:
        return await app.ask(op, **fields)
    finally:
        app.hint("")


async def act(do: str, r: Row, words: list[str]) -> bool | None:
    """take: put it into the message you are writing, an answer as a quote; go: to that place; back: its conversation goes on from there; fork: another agent goes on from there; open: one that is closed goes on.
    With "whole" a conversation was chosen, not a place in it: you are at its end and can write.
    An answer that takes a while is for the conversation in which you asked: if you have gone on meanwhile, the screen stays."""
    box, name = app.base.query_one("#prompt"), r["name"]
    where = lambda: (app.current, app.screen, box.text)
    here = where()
    if do == "take":
        if not r["mine"]:
            return app.cite(r["text"])
        start, end = (box.document.get_index_from_location(x) for x in sorted(box.selection))
        before, after = (
            " " * bool(x.strip()) for x in (box.text[:start][-1:], box.text[end:][:1])
        )  # it is no part of the word beside it
        return app.insert(before + r["text"] + after)
    if do in ("go", "back") and name not in app.sessions:
        raise RuntimeError(f"{name} was closed meanwhile")
    if do == "back":
        if name != app.current:
            await app.show_session(name)
        queued = [
            b["text"]
            for b in app.unread(name)
            if not (b.get("by") or b.get("sender") or b["text"][:1] in ("/", "!", ">"))
        ]  # as Supervisor.plain()
        app.bring(name, text := "\n".join([r["text"]] * r["mine"] + queued))  # at once
        got = (await wait_for("going back …", "back", session=name, block=r["id"]))["text"]
        return got != text and app.bring(name, got, instead=text)  # several messages came as one
    if do == "open":
        name = (await app.ask("bring", name=r["folder"]))["name"]
    elif do != "go":
        got = await wait_for(
            "forking …",
            "fork",
            session=name if name in app.sessions and r["open"] else r["folder"],
            block=r["id"],
        )
        name = got["name"]
        app.bring(name, got["text"])
    if where() != here:
        return app.notify(f"{name} is there now")
    if name != app.current:
        await app.show_session(name)
    if do == "fork" or r.get("whole") or app.current != name:
        return
    if do == "go" and r["id"] not in app.blocks[name]:
        raise RuntimeError("this message is no longer in the conversation")
    if w := await app.visit(app.blocks[name].get(r["id"]), top=r["mine"]):
        await app.drawing()
        rows, view = (
            [w.render_line(y).text for y in range(w.content_size.height)] if words else [],
            app.log_view.region,
        )
        y = max(range(len(rows)), key=lambda y: count(rows[y], words), default=0)
        if not view.y <= w.region.y + y < view.bottom:  # the line that was found
            app.back_to(r["id"], y - view.height // 3)
