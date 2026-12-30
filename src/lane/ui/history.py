"""The history: search what was said, and take it into your message, go there, fork from there or go back to it. One screen, and a plugin like defaults.py."""
import re
import time

from rich.text import Text
from textual.binding import Binding
from textual.containers import Container, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from lane.ui.agents import plain, span
from lane.ui.api import app, command, key
from lane.ui.choices import Choices, safe
from lane.ui.code import Marked
from lane.ui.find import MOST, Texts, marks, places

SLICE = 0.03  # seconds to search for letters at a time; then you see what there is, and it goes on


# -- searching -------------------------------------------------------------------------------------------------
def entry(name, b, cut=False, open=True, agent=False):
    """One thing that was said. "open": its conversation is; "cut": it is no longer in it."""
    text = str((b.get("text") if b["kind"] == "user" else b.get("md")) or "")
    old = re.search(r"-(\d{13})[.-]", str(b["id"]))  # of a log without times: when that lane was started
    when = b["time"] if isinstance(b.get("time"), (int, float)) else int(old[1]) / 1000 if old else 0
    return {"at": (name, b["id"]), "name": name, "id": b["id"], "mine": b["kind"] == "user", "text": text, "when": when,
            "cut": cut, "open": open, "agent": agent}


def said(name, blocks, **more):
    """The rows of a conversation."""
    return [entry(name, b, **{"cut": b.get("cut", False), **more}) for b in blocks
            if b["kind"] in ("user", "text") and b.get("text" if b["kind"] == "user" else "md") and b.get("state") not in ("running", "withdrawn")]


def count(text, words):
    """How many of the words are in a text."""
    low = text.lower()
    return sum(bool(places(w, low)) for w in words)


def search(texts, query):
    """The numbers of the texts that have all words, the best first: as you typed them, at the beginning of a word, beside each
    other. If those are few, also what has only their letters. Among equals the order stays."""
    words, low, texts.more = query.lower().split(), texts.low, False
    begins, whole = [re.compile(rf"(?<!\w){re.escape(w)}") for w in words], " ".join(words)
    fits = lambda x: sum(f" {w}" in x or bool(b.search(x)) for w, b in zip(words, begins, strict=True))  # after a space is the usual case, and quick
    hits = sorted(texts.having(words), key=lambda i: -fits(low[i]) - (len(words) > 1 and whole in low[i]))
    if len(hits) < MOST:
        hits += [i for i in texts.near(words, MOST, SLICE) if i not in hits]
    return hits


def line(text, words):
    """The line that shows most of the words, without the signs of Markdown; else the first one."""
    best = max(text.split("\n"), key=lambda x: count(x, words)) if words else text
    return plain(best, 10_000) or plain(text, 10_000)


def part(text, words, most):
    """At most so much of a text, from a little before its first match on: a long one takes too long to draw for each key."""
    first = min(marks(text, words), default=(0, 0))[0] if len(text) > most else 0
    start = text.rfind("\n", 0, first - most // 4) + 1 if first > most // 2 else 0
    return "…\n\n" * bool(start) + text[start : start + most] + "\n\n…" * (len(text) > start + most)


def ago(when):
    n = time.time() - when
    return "" if not when else span(n) if n < 86400 else f"{int(n // 86400)}d"


# -- the screen ------------------------------------------------------------------------------------------------
class Found(Choices):
    def move(self, n):
        super().move(n)
        if self.is_mounted:
            self.screen.draw()


class History(ModalScreen):
    """The list with the search box below it, and beside or below that the chosen message with what it answers, or its answer."""

    DEFAULT_CSS = """
    History { background: ansi_default; }
    History #found { height: 1fr; layout: horizontal; }
    History #left { width: 9fr; height: 100%; }
    History #list { height: 1fr; align-vertical: bottom; }
    History #rows { height: auto; max-height: 100%; }
    History #preview { width: 11fr; height: 100%; border-left: solid $surface-lighten-2; padding: 0 1; scrollbar-size-vertical: 1; }
    History #preview { align-vertical: bottom; }
    History #said, History #keys { height: auto; }
    History Input, History Input:focus { height: 2; border: none; border-top: solid $surface-lighten-2; padding: 0 1; background: ansi_default; border-title-color: $text-muted; }
    History #keys { padding: 0 1; border-top: solid $surface-lighten-2; }
    History.narrow #found { layout: vertical; }
    History.narrow #left, History.narrow #preview { width: 100%; height: 1fr; }
    History.narrow #preview { align-vertical: top; border-left: none; border-top: solid $surface-lighten-2; }
    """
    AUTO_FOCUS = "Input"
    BINDINGS = [Binding(k, do, priority=True) for k, do in {
        "up": "step(-1)", "down": "step(1)", "ctrl+up": "step(-1, True)", "ctrl+down": "step(1, True)", "pageup": "page(-1)", "pagedown": "page(1)", "shift+up": "scroll(-3)", "shift+down": "scroll(3)",
        "ctrl+r": "older", "enter": "do('enter')", "ctrl+g": "do('ctrl+g')", "ctrl+f": "do('ctrl+f')", "ctrl+b": "do('ctrl+b')", "tab": "everywhere", "escape,ctrl+c": "dismiss(None)"}.items()]

    def __init__(self, query="", everywhere=False):
        super().__init__()
        self.words, self.everywhere, self.list = query, False, Found(self.one, id="rows")
        self.left = {}  # everywhere → at: what was chosen there
        self.titles = {}  # at → how its conversation began: without words there is one row for each of all conversations
        self.coming = False  # whether those of all conversations are still to come
        self.rows, self.texts = {}, {}  # of this conversation; True: of all. The texts to search in have the last one first
        self.have(False, said(app.current, app.blocks.get(app.current, {}).values()))
        self.find(query)
        if self.hits and not query:  # your last message, or the one before the block where you are
            ids, here = list(app.blocks[app.current]), app.here()
            before = set(ids[: ids.index(here.data["id"])] if here else ids)
            self.list.at = next((i for i, r in reversed([*enumerate(self.hits)]) if r["mine"] and r["id"] in before), 0)
        if everywhere:
            self.call_after_refresh(self.action_everywhere)

    def have(self, everywhere, rows):
        self.rows[everywhere], self.texts[everywhere] = rows, Texts(r["text"] for r in reversed(rows))

    def compose(self):
        with Container(id="found"):
            with Vertical(id="left"):
                with Vertical(id="list"):
                    yield self.list
                yield Input(self.words, placeholder="search", select_on_focus=False)
            with VerticalScroll(id="preview", can_focus=False):
                yield Static(id="said", markup=False)
        yield Static(id="keys", markup=False)

    def on_mount(self):
        app.call(self.load, app.current, what="history")

    async def load(self, name=None):
        """Also what was cut, and what is not open: only the files have that."""
        try:
            got = (await app.ask("history", session=name))["conversations"]
        finally:
            self.coming = self.coming and bool(name)
        if self not in app.screen_stack:  # closed meanwhile
            return
        seen, all_ = set(), []
        for c in sorted(got, key=lambda c: (c["name"] != app.current, not c["open"])):  # a copy has the same blocks: they are listed once
            all_ += [[r for r in said(c["name"], c["blocks"], open=c["open"], agent=c["agent"] and not name) if r["id"] not in seen]]
            seen |= {r["id"] for r in all_[-1]}
        rows = [r for x in sorted(filter(None, all_), key=lambda x: (x[0]["name"] == app.current, max(r["when"] for r in x))) for r in x]
        if not name or any(r["cut"] for r in rows):
            self.have(not name, rows)
            self.find(self.words, stay=True)

    # -- choosing
    @property
    def row(self):
        return self.list.row

    @property
    def hits(self):
        return self.list.rows

    @property
    def at(self):
        return self.row and self.row["at"]

    def find(self, query, stay=False):
        """List what has these words. The best is chosen, or with `stay` what was chosen before."""
        at, self.words, rows, texts = self.at, query, self.rows.get(self.everywhere, []), self.texts.get(self.everywhere)
        hits = [rows[~i] for i in reversed(search(texts, query))] if query.strip() and texts else [r for r in rows if not r["agent"]]
        self.titles = {}
        if self.everywhere and not query.strip():
            mine = [r for r in hits if r["mine"] and not r["cut"]]
            last, begin = {r["name"]: r for r in mine}, {r["name"]: r["text"] for r in reversed(mine)}
            hits, self.titles = [r for r in mine if last[r["name"]] is r], {r["at"]: begin[n] for n, r in last.items()}
        self.list.show(hits, next((i for i, r in enumerate(hits) if r["at"] == at), len(hits) - 1) if stay else len(hits) - 1)
        if query.strip() and texts and texts.more:
            self.call_after_refresh(lambda: self.words == query and self.find(query, stay=True))

    def action_step(self, n, mine=False):
        """n rows on, as far as there are some, or to the next message of yours."""
        i = self.list.at
        there = range(i + 1, len(self.hits)) if n > 0 else range(i - 1, -1, -1)
        if mine:
            n = next((j - i for j in there if self.hits[j]["mine"]), 0)
        self.list.move(n)

    def action_older(self):
        """As in a shell: the match before this one; as long as you search for nothing, your message before."""
        self.action_step(-1, mine=not self.words.strip())

    def action_page(self, n):
        self.action_step(n * max(1, self.list.size.height - 1))

    def action_scroll(self, n):
        self.query_one("#preview").scroll_relative(y=n, animate=False)

    def action_everywhere(self):
        self.left[self.everywhere] = self.at
        self.everywhere = not self.everywhere
        if first := True not in self.rows:
            self.have(True, self.rows[False])
            self.coming = True
        self.find(self.words, stay=True)
        if self.at != (old := self.left.get(self.everywhere)) and old in (ats := [r["at"] for r in self.hits]):  # as you left it
            self.list.move(ats.index(old) - self.list.at)
        if first:
            app.call(self.load, what="history")

    def action_do(self, key):
        if do := next((do for k, do, _ in self.keys() if k == key and do), None):
            app.call(self.leave, do, {**self.row, "whole": self.at in self.titles}, what="history")

    async def leave(self, do, row):
        if do != "back" or await app.pick("Rewind? The conversation goes on from there. What came later leaves it, but stays in the history.", [(True, "rewind"), (False, "no")]):
            self.dismiss((do, row, self.words.lower().split()))

    def keys(self):
        """[(key, what act() does, how it is called)] for the chosen row. Enter takes a message, and opens a conversation."""
        r = self.row
        out = [("tab", None, "back to this conversation" if self.everywhere else "all conversations"), ("esc", None, "close")]
        if not r:
            return out
        there = [] if r["cut"] and r["open"] else [("go", "go there")] if r["open"] else [("open", "open it")]
        take = r["at"] not in self.titles and app.sessions  # with lane -r there is no message yet to take it into
        first = [("enter", "take", "take it"), *(("ctrl+g", *x) for x in there)] if take else [("enter", *x) for x in there]
        return [*first, ("ctrl+f", "fork", "fork from there"), *[("ctrl+b", "back", "rewind to there")] * r["open"], *out]

    # -- drawing
    def draw(self):
        if not self.query("#keys"):  # not on the screen yet
            return
        wide = self.size.width >= 100
        some = ", loading …" if self.everywhere and self.coming else f", {len(self.hits)} of {len(self.rows[self.everywhere])}" if self.words.strip() else ""
        self.query_one(Input).border_title = f" {'all conversations' if self.everywhere else 'this conversation'}{some} "
        hint = Text("   " if wide else "  ").join(Text.assemble((k, "bold"), " ", (what if wide else what.split(" ")[0], "dim")) for k, _, what in self.keys())
        self.query_one("#keys").update(hint)
        self.call_after_refresh(self.preview, self.at, self.words)

    def one(self, r, chosen, width):
        """A row: how long ago, and what was said, or the line of it that matches."""
        words = self.words.lower().split()
        out = Text(no_wrap=True, overflow="ellipsis", end="").append("▌" if chosen else " ", "bold cyan").append(f"{ago(r['when']):>4} ", "dim")
        if self.everywhere:
            out.append(f"{r['name'][:10] if r['open'] else '':<10} ", "dim")  # without a name: one that is not open
        out.append("› " if r["mine"] else "    ", "cyan")
        text = safe(line(self.titles.get(r["at"], r["text"]), words))
        first = min((a for a, _ in marks(text, words)), default=0)
        if first > (room := max(0, width - len(out) - 12)):  # so that the match can be seen
            text = "…" + text[first - room // 3 :]
        said = Text(text, "bold" if r["mine"] else "")
        for a, b in marks(text, words):
            said.stylize("yellow", a, b)
        out.append_text(said)
        if r["at"] in self.titles and r["text"] != self.titles[r["at"]]:
            last = f"  … {safe(line(r['text'], ()))}"
            out.truncate(max(width * 4 // 5, width - len(last)), overflow="ellipsis")
            out.append(last, "dim")
        if r["cut"]:
            out.stylize("dim")
        out.truncate(width, overflow="ellipsis")
        return out

    def pair(self, r):
        """What stands above and below a message in the preview: the question of an answer, the last answer to a question."""
        rows = [x for x in self.rows[self.everywhere] if x["name"] == r["name"]]
        i = rows.index(r)
        if not r["mine"]:
            return next((x for x in reversed(rows[:i]) if x["mine"]), None), None
        end = next((n for n in range(i + 1, len(rows)) if rows[n]["mine"]), len(rows))
        return None, rows[end - 1] if end > i + 1 else None

    def drawn(self, r, text, width):
        """What is shown of a message, as in the conversation, as one text."""
        out, console = Text().append("› " if r["mine"] else "", "bold cyan"), self.app.console
        body = Text(safe(text), "bold") if r["mine"] else Marked(text)
        for s in console.render(body, console.options.update_width(width)):
            out.append(s.text if s.text.isprintable() or s.text == "\n" else safe(s.text), s.style)
        return out

    def preview(self, at, query):
        """The chosen message, from the first match on."""
        if (at, query) != (self.at, self.words) or not self.is_attached:  # you went on meanwhile
            return
        r, view, words = self.row, self.query_one("#preview"), query.lower().split()
        if not r:
            return self.query_one("#said").update("")
        width, (above, below) = max(10, view.size.width - 2), self.pair(r)
        out, above, below = self.drawn(r, part(r["text"], words, 10_000), width), *(x and self.drawn(x, part(x["text"], (), 1000), width) for x in (above, below))
        spots = marks(out.plain, words)
        if not spots:  # a long word is broken over two lines
            at = [i for m in re.finditer(r"\S(.*\S)?", out.plain) for i in range(*m.span())]
            spots = [(at[a], at[b - 1] + 1) for a, b in marks("".join(out.plain[i] for i in at), words)]
        for a, b in spots:
            out.stylize("black on yellow", a, b)
        for x in (above, below):
            x and x.stylize("dim")
        self.query_one("#said").update(Text("\n").join([x for x in (above, out, below) if x]))
        top = (above.plain.count("\n") + 1 if above else 0) + (out.plain.count("\n", 0, min(spots)[0]) if spots else 0)
        view.scroll_to(y=max(0, top - view.size.height // 3), animate=False)

    # -- events
    def on_resize(self):
        self.set_class(self.size.width < 100, "narrow")
        self.call_after_refresh(self.draw)

    def on_input_changed(self, event):
        if event.value != self.words:
            self.find(event.value)


# -- what the keys do ------------------------------------------------------------------------------------------
@key("ctrl+r", "history: search it, take an earlier message or answer into yours, go there, fork from there or go back to it")
def history():
    open_("")


@command("history", "search what was said: take it into your message, go there, fork from there or go back to it")
def open_(args):
    """/history --all: at once in all conversations, as with lane -r."""
    everywhere = args.partition(" ")[0] == "--all"

    def then(did):
        if did:
            app.call(act, *did, what="history")
        elif not app.sessions:  # lane -r, and you have chosen none
            app.run_command("/new")

    if not isinstance(app.screen, ModalScreen):
        app.push_screen(History(args.removeprefix("--all").strip() if everywhere else args, everywhere), then)


async def wait_for(hint, op, **fields):
    app.hint(hint)  # a call that runs may take seconds to stop, and large values to copy
    try:
        return await app.ask(op, **fields)
    finally:
        app.hint("")


async def act(do, r, words):
    """take: put it into the message you are writing, an answer as a quote; go: to that place; back: its conversation goes on from there; fork: another agent goes on from there; open: one that is closed goes on.
    With "whole" a conversation was chosen, not a place in it: you are at its end and can write."""
    if do == "take":
        return app.insert(r["text"]) if r["mine"] else app.cite(r["text"])
    box, text = app.base.query_one("#prompt"), r["text"] * r["mine"]
    if do in ("go", "back") and r["name"] not in app.sessions:
        raise RuntimeError(f"{r['name']} was closed meanwhile")
    if do in ("go", "back") and r["name"] != app.current:
        await app.show_session(r["name"])
    if do == "back":
        box.rewrite(text)  # at once
        ids = [*app.blocks[app.current]]
        later = ids[ids.index(r["id"]) :] if r["id"] in ids else []
        files = dict.fromkeys(b["title"].partition(" ")[2] for b in map(app.blocks[app.current].get, later) if b["kind"] == "diff" and b.get("title"))
        got = await wait_for("going back …", "back", session=r["name"], block=r["id"])
        if got["text"] != text:  # several messages came as one
            box.rewrite(got["text"])
        if files:
            names = f"{', '.join([*files][:5])}{', …' if len(files) > 5 else ''}"
            app.notify(f"{len(files)} file{'s' * (len(files) > 1)} changed since then stay{'s' * (len(files) == 1)} as now: {names}", timeout=10, markup=False)
    elif do == "open" and not r["agent"] and re.fullmatch(r"[\w-]+", r["name"]):
        await app.show_session((await app.ask("new", name=r["name"], resume=True))["name"])
    elif do != "go":  # also the conversation of a subagent, and one whose name another has now
        got = await wait_for("forking …", "fork", session=r["name"], block=None if do == "open" else r["id"])
        await app.show_session(got["name"])
        box.rewrite(got["text"])
    if r.get("whole") and do in ("go", "open"):
        return
    if do == "go" and r["id"] not in app.blocks[app.current]:
        raise RuntimeError("this message is no longer in the conversation")
    if do in ("go", "open") and (w := await app.visit(app.blocks[app.current].get(r["id"]), top=r["mine"])):
        await app.drawing()
        rows, view = [w.render_line(y).text for y in range(w.content_size.height)] if words else [], app.log_view.region
        y = max(range(len(rows)), key=lambda y: count(rows[y], words), default=0)
        if not view.y <= w.region.y + y < view.bottom:  # the line that was found
            app.back_to(r["id"], y - view.height // 3)
