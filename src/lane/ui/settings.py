"""The screen /settings, and the list it is made of, which other screens can use. A plugin like defaults.py."""

import asyncio
import textwrap
import zoneinfo
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.containers import Container
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static
from textual.worker import Worker

from lane.core import config
from lane.ui import api
from lane.ui.api import app, command
from lane.ui.app import SIGNS
from lane.ui.choices import Choices, keys_line
from lane.ui.defaults import level_rows, model_rows
from lane.ui.dialogs import Search
from lane.ui.find import places

Row = dict[str, Any]  # one row of a list, see Rows
Answer = Callable[[str], Awaitable[object]]  # gets what was chosen or written


class Lines(Choices):
    """The wheel chooses, as the arrows do."""

    if TYPE_CHECKING:
        screen: "Rows"

    def move(self, n: int) -> None:
        self.screen.action_step(n) if n else super().move(0)


class Rows(Search):
    """A quiet list: rows with a value each, in groups. Typing narrows it, and below it stands more about the chosen row.

    A class made from it has `async load()`, which fills self.rows and calls draw(), and `async enter(row)`. That can change something and
    load again, or open what can be done with the row: self.choose([(value, label)], do) shows options below it, self.write(text, do) a
    field in its place, where an unchanged text does nothing; then comes `await do(value)`, and if it raises RuntimeError, this is told and they stay open.
    A row: {"id", "group", "name", "value", "note": at the right, "late": True if the note matters, "wrong": True if the value does, "help", "more": quiet words after it, "dim"}.
    """

    DEFAULT_CSS = """
    Rows Static { padding: 0 1; }
    Rows #list { height: 1fr; margin: 1 0 0 0; }
    Rows #rows { height: 100%; padding: 0; }
    Rows #keys { border: none; }
    Rows #about { height: 3; border-top: solid $surface-lighten-2; }
    Rows Input, Rows Input:focus { height: 1; border: none; padding: 0 1; background: ansi_default; }
    Rows #field, Rows #field:focus { position: absolute; display: none; padding: 0; background: $surface-lighten-1; }
    """
    AUTO_FOCUS = "#words"
    BINDINGS = Search.keys_for(
        {
            "enter": "enter",
            "escape,ctrl+c": "back",
        }
    )
    if TYPE_CHECKING:

        async def load(self) -> None: ...
        async def enter(self, row: Row) -> object: ...

    head: str | Text = ""  # the first line
    keys: tuple[tuple[str, str], ...] = (("enter", "open"), ("esc", "close"))  # the last one
    none = ""  # what stands there without rows

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[Row] = []
        self.at: str | tuple[str, str] | None = None  # id of the chosen row
        self.list = Lines(
            lambda line, chosen, width: line[1], id="rows"
        )  # of lines(): its rows with headings and options
        # what is open: the row, its options as rows or None for the field, and what gets the answer
        self.row: Row | None = None
        self.options: list[Row] | None = None
        self.do: Answer | None = None
        self.before = self.was = ""  # the words before that, and the text in the field

    def compose(self) -> Iterator[Widget]:
        yield Static(id="head", markup=False)
        with Container(id="list"):
            yield self.list
            yield Input(id="field", select_on_focus=False)
        yield Static(id="about", markup=False)
        yield Input(id="words", placeholder="type to narrow", select_on_focus=False)
        yield Static(id="keys", markup=False)

    def on_mount(self) -> None:
        app.call(self.load, what="settings")

    def on_resize(self) -> None:
        self.call_after_refresh(self.draw)

    # -- choosing
    @staticmethod
    def fit(
        rows: Iterable[Row], words: str, where: Sequence[str] = ("group", "name", "value", "more")
    ) -> list[Row]:
        each = words.lower().split()
        return [
            r
            for r in rows
            if all(places(w, " ".join(str(r.get(k, "")) for k in where).lower()) for w in each)
        ]

    def hits(self) -> tuple[list[Row], Row | None]:
        """(what can be chosen now, the chosen one): the rows, or the options of one. After typing the first whose name has the words."""
        hits = self.fit(self.options if self.options is not None else self.rows, self.words)
        return hits, next(
            (r for r in hits if r["id"] == self.at),
            next(iter(self.fit(hits, self.words, ("name",)) or hits), None),
        )

    def action_step(self, n: int) -> None:
        hits, chosen = self.hits()
        if chosen and (self.options or not self.do):
            self.at = hits[max(0, min(len(hits) - 1, hits.index(chosen) + n))]["id"]
            self.draw()

    def action_enter(self) -> None:
        chosen = self.hits()[1]
        if self.do and (chosen or self.options is None):
            app.call(
                self.answer,
                self.query_one("#field", Input).value if self.options is None else chosen["id"],
                what="settings",
            )
        elif chosen and not self.do:
            app.call(self.enter, chosen, what="settings")

    def action_back(self) -> None:
        self.close() if self.do else self.dismiss()

    def typed(self, words: str) -> None:
        self.words, self.at = words, None
        self.draw()

    def on_choices_chosen(self, event: Choices.Chosen) -> None:
        """Choose a row; a click on the chosen one is Enter."""
        (hits, chosen), row = self.hits(), self.list.row[0]
        if row in hits and (self.options or not self.do):
            self.at = row["id"]
            self.action_enter() if row is chosen else self.draw()
        else:
            self.draw()

    # -- what a row opens
    def choose(
        self, options: Iterable[tuple[str, str]], do: Answer, at: str | tuple[str, str] | None = None
    ) -> None:
        self.row, self.options, self.do, self.before = (
            self.hits()[1],
            [{"id": value, "name": label} for value, label in options],
            do,
            self.words,
        )
        self.narrow("", at)

    def write(self, text: str, do: Answer) -> None:
        self.row, self.do, self.before, self.was = self.hits()[1], do, self.words, text
        field = self.query_one("#field", Input)
        field.value, field.cursor_position, field.display = text, len(text), True
        field.focus()
        self.query_one("#words").disabled = True  # else other rows would come under the field
        self.draw()

    async def answer(self, value: str) -> None:
        if self.options is not None or value != self.was:
            await self.do(value)  # ty: ignore[not-callable]
        self.close()

    def close(self) -> None:
        """Back from the options or the field to the rows."""
        self.options = self.do = None
        self.query_one("#field").display = False
        words = self.query_one("#words")
        words.disabled = False
        words.focus()
        self.narrow(self.before, self.row["id"])

    def narrow(self, words: str, at: str | tuple[str, str] | None) -> None:
        box = self.query_one("#words")
        self.words, self.at, box.value, box.cursor_position = words, at, words, len(words)  # ty: ignore[missing-attribute]
        self.draw()

    # -- drawing
    def lines(self, room: int) -> list[tuple[Row | None, Text]]:
        """[(row, or None if it cannot be chosen, Text)] of the groups with their rows, and of the options below theirs."""
        (hits, chosen), out, group = self.hits(), [], None
        now = self.row if self.do else chosen
        for r in hits if self.options is None else self.fit(self.rows, self.before):
            if r.get("group") != group:
                group = r.get("group")
                out.append((None, Text(f" {group}", "dim")))
            mark = bool(now) and r["id"] == now["id"]  # the rows may be new ones since you opened it
            out.append((r, self.line(r, mark)))
            if mark and self.options is not None:
                many = max(3, min(12, room - 4))
                first = max(0, min(hits.index(chosen) - many // 2, len(hits) - many)) if hits else 0  # ty: ignore[invalid-argument-type]
                for o in hits[first : first + many]:
                    out.append(
                        (
                            o,
                            Text("     ")
                            .append("▌" if o is chosen else " ", "bold cyan")
                            .append(o["name"], "bold" * (o is chosen)),
                        )
                    )
                if len(hits) > many or not hits:
                    out.append(
                        (
                            None,
                            Text(
                                f"      {len(hits) - many} more; type to narrow"
                                if hits
                                else "      nothing with these words"
                                if self.options
                                else "      …",
                                "dim",
                            ),
                        )
                    )
        text = f"nothing with {self.words!r}" if self.words else self.none
        return out or [
            (None, Text(f" {y}"))
            for x in text.split("\n")
            for y in textwrap.wrap(x, max(20, self.size.width - 3))
        ]

    def line(self, r: Row, chosen: bool) -> Text:
        style, note = (
            "bold" * chosen or "dim" * bool(r.get("dim")),
            Text(f"  {r.get('note') or ''} ", "yellow" if r.get("late") else "dim"),
        )
        name, value = (" ".join(str(r.get(k) or "").split("\n")) for k in ("name", "value"))
        out = (
            Text(" ")
            .append("▌" if chosen else " ", "bold cyan")
            .append(name.ljust(self.column - 3) + " " * bool(value), style)
        )
        out.append(value, f"{style} yellow" if r.get("wrong") else style)
        if not r.get("note"):
            return out
        out.truncate(min(100, self.list.size.width) - len(note), overflow="ellipsis", pad=True)
        return out.append_text(note)

    def draw(self) -> None:
        if not self.query("#keys") or not self.list.size.width:  # not on the screen yet
            return
        box, field, chosen = self.list, self.query_one("#field"), self.hits()[1]
        room, names = max(1, box.size.height), [len(r["name"]) for r in self.rows if r.get("value")]
        self.column = min(max(names, default=0) + 6, box.size.width // 2)  # where the values begin
        lines = self.lines(room)
        i = next((i for i, (r, _) in enumerate(lines) if r and r is chosen), 0)
        for _, line in lines:
            line.truncate(box.size.width, overflow="ellipsis")
        if box.top == i and i and not lines[i - 1][0]:  # with its heading
            box.top -= 1
        box.rows, box.at = lines, i
        box.move(0)
        field.styles.offset, field.styles.width = (
            (self.column, i - box.top),
            max(10, min(100, box.size.width) - self.column - 1),
        )
        about = (self.row if self.do else chosen) or {}
        keys = (
            (("enter", "choose" if self.options is not None else "save"), ("esc", "back"))
            if self.do
            else self.keys
        )
        self.query_one("#about", Static).update(
            Text(about.get("help", "")).append(f"  {about.get('more', '')}", "dim")
        )
        self.query_one("#head", Static).update(self.head)
        self.query_one("#keys", Static).update(keys_line(keys))


# -- /help -----------------------------------------------------------------------------------------------------
BOX = {
    "enter": "send it; once more, and the agent reads it at once: it stops thinking, and what runs moves to the background",
    "alt+enter": "send it, also a command, for when the agent has finished",
    "ctrl+j": "a new line, or shift+enter",
    "tab": "complete commands, names and paths; in an empty box: into the conversation, or the pane if it is open",
    "@": "a file; at the beginning the agent you write to",
    "!command": "run it yourself, in the agent's shell",
    ">python": "run it yourself, in the agent's interpreter; > and a space is a quote",
    "↑": "take back what the agent has not read yet, else the earlier message you sent",
    "↓": "the later one, and below the last line the list of agents and jobs",
    "ctrl+y": "bring back what ctrl+u, ctrl+w or ctrl+k deleted",
    "ctrl+c": "copy what is selected, or clear the message; if it is empty, twice to quit",
    "ctrl+x": "cut what is selected",
    "ctrl+d": "twice to quit, if the message is empty",
}
PANEL = {
    "↑↓": "choose an agent, a job, or what is in the pane",
    "shift+↑↓": "from group to group",
    "enter": "go to the agent; show what the job prints; open what is in the pane",
    "@": "write to it",
    "delete": "stop it; once it is stopped, or if there is nothing to stop, close it; backspace, too",
    "y": "copy the last answer, the output of the job, or what is in the pane",
    "q": "quote it in your message: the last answer, the end of the output, the panel",
    "/": "search in the list, also in what stands folded in one line; esc shows all again",
    "tab": "the next one that needs you",
    "1 2 3": "answer its question",
}
PANE = {
    "↑↓": "scroll, or choose a row",
    "/": "search: only the rows or lines with what you type stay; esc shows all again",
    "←→": "choose a column",
    "shift+↑↓": "sort the table by the column",
    "y": "copy it",
    "q": "quote it in your message, of a table the row you have chosen",
    "tab": "write a message, and back",
    "esc": "back to the conversation",
    "delete": "close it; backspace, too",
}
PAST = {
    "ctrl+r": "the message before; or type to search",
    "enter": "take it into your message",
    "ctrl+g": "go there",
    "ctrl+f": "fork: a new conversation from there",
    "ctrl+b": "rewind: this conversation goes on from there; it asks first",
    "tab": "find in all conversations",
    "ctrl+↑ ctrl+↓": "only your messages",
    "shift+↑↓": "scroll the text",
}


def alike(some: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """{what it does: the keys or commands that do it}"""
    out: dict[str, list[str]] = {}
    for name, what in some:
        out.setdefault(what, []).append(name)
    return out


class Help(Rows):
    """All keys and commands, also those of plugins and of the agent."""

    BINDINGS = Search.keys_for({"home": "step(-1000)", "end": "step(1000)"})

    async def load(self) -> None:
        keys = {k["key"]: k for k in api.keys}.values()
        self.rows = [
            {"group": group, "id": (group, name), "name": name, "value": what, "help": what}
            for group, some in (
                ("In the message box", BOX.items()),
                (
                    "Everywhere",
                    [
                        (
                            "← in an empty message" if k["key"] == "left" else SIGNS.get(k["key"], k["key"]),
                            k["help"],
                        )
                        for k in keys
                        if ("+" in k["key"] or k["typing"])
                        and "shift+" not in k["key"][:6]
                        or k["key"] == "shift+tab"
                    ],
                ),
                (
                    "In the conversation (tab)",
                    [
                        (
                            {"down": "↓", "up": "↑", "shift+down": "shift+↓", "shift+up": "shift+↑"}.get(
                                k["key"]
                            )
                            or SIGNS.get(k["key"], k["key"]),
                            k["help"],
                        )
                        for k in keys
                        if "+" not in k["key"] and not k["typing"] or k["key"] in ("shift+up", "shift+down")
                    ],
                ),
                ("In the list below the message (↓)", PANEL.items()),
                ("In the pane, in the place of the conversation (↓, enter)", PANE.items()),
                ("In the history (ctrl+r)", PAST.items()),
                (
                    "Commands",
                    [
                        ("/" + name, what)
                        for name, what in sorted({c["name"]: c["help"] for c in api.commands}.items())
                    ],
                ),
                (
                    "Commands of the agent",
                    [
                        ("/" + name, what)
                        for name, what in (app.state.get(f"commands:{app.current}") or {}).items()
                    ],
                ),
            )
            for what, names in alike(some).items()
            for name in [" or ".join(names)]
        ]
        self.draw()

    @property
    def keys(self) -> tuple[tuple[str, str], ...]:  # ty: ignore[incompatible-property-override]
        chosen = self.hits()[1]
        return (*([("enter", "write it")] if chosen and self.writes(chosen) else []), ("esc", "close"))

    def writes(self, row: Row) -> bool:
        return row["name"][0] == "/" and len(row["name"]) > 1 and not app.base.query_one("#prompt").text

    async def enter(self, row: Row) -> None:
        if self.writes(row):
            self.dismiss()
            app.insert(row["name"] + " ")


@command("help", "keys and commands")
def help_(args: str) -> None:
    app.push_screen(Help())


def zone_rows() -> list[tuple[str, str]]:
    """What the setting for the times can be, as [(value, label)]."""
    zones = sorted(zoneinfo.available_timezones())
    return [("no", "no"), ("yes", "yes, in the time zone of this computer"), *zip(zones, zones, strict=True)]


# -- /settings -------------------------------------------------------------------------------------------------
class Settings(Rows):
    """What a person may want to change. What each setting is stands in lane/core/config.py."""

    BINDINGS = Search.keys_for({"tab": "whose", "ctrl+r": "reset"})
    project = False  # whether what you change counts for this project, or for you

    async def load(self, **change: Any) -> None:
        """Store a change, if any, and show how the settings are now, also those that were changed in the files."""
        try:
            got = (
                await app.ask(
                    "set", **{"session": app.current, "settings": {}, "project": self.project, **change}
                )
            )["settings"]
        except RuntimeError as e:
            if change:
                raise
            self.rows, self.none = [], str(e)  # what is wrong with the file
            return self.draw()
        try:
            servers = [s for s in (await app.ask("mcp", what="list"))["servers"] if s["enabled"]]
            mcp = (
                f"{sum(s['state'] == 'connected' for s in servers)} of {len(servers)} connected"
                if servers
                else "none"
            )
        except RuntimeError as e:  # this must not hide the settings
            mcp = str(e)
        self.rows = []
        for group, settings in config.GROUPS.items():
            if group == "tools and skills":
                self.rows.append(
                    {
                        "id": "mcp",
                        "group": group,
                        "name": "MCP servers",
                        "value": mcp,
                        "help": "Tools of other programs; this opens /mcp.",
                    }
                )
            for s in (s for s in settings if s.name):
                now, only = got[s.key], self.project and s.user_only
                value, note, late = now["value"], now["late"] or now["from"], bool(now["late"])
                if not self.project and now["from"] not in (
                    "",
                    "you",
                ):  # yours stands here, and what counts more beside it
                    counts = s.show(value)
                    value, note, late = (
                        now["yours"],
                        f"{now['from']}: {counts[:24]}{'…' * (len(counts) > 24)}",
                        True,
                    )
                lost = s.kind == "theme" and value not in app.available_themes
                more = [
                    s.key,
                    now["from"] and f"default: {s.show(s.default)}",
                    s.counts and f"counts {s.counts}",
                ]
                self.rows.append(
                    {
                        "id": s.key,
                        "group": group,
                        "name": s.name,
                        "value": s.show(value) + "  there is no such theme" * lost,
                        "note": note,
                        "late": late,
                        "wrong": lost,
                        "help": "Only for you, not for a project. " * only + s.help,
                        "more": " · ".join(filter(None, more)),
                        "dim": only,
                        "is": now.get("own", value) if self.project else value,
                    }
                )
        whose, where, other = (
            ("this project", "in .lane/settings.json", "you")
            if self.project
            else ("you", "in all projects", "this project")
        )
        self.head = Text.assemble(("Settings", "bold"), f"  for {whose}  ", (where, "dim"))
        self.keys = ("enter", "change"), ("tab", f"for {other}"), ("ctrl+r", "default"), ("esc", "close")
        self.draw()

    async def save(self, key: str, value: bool | float | str | list[str] | None) -> None:
        """None: the default."""
        change = {"settings": {key: value}}
        if key == "defaultModel":
            change = (
                {"model": value, "save": True}
                if value
                else {"settings": {"defaultProvider": None, key: None}}
            )
        elif key == "defaultThinkingLevel" and value:
            change = {"thinking": value, "save": True}
        await self.load(**change)
        if (
            key == "theme" and app.settings["theme"] in app.available_themes
        ):  # also after /theme, which stores nothing
            app.theme = app.settings["theme"]

    async def enter(self, row: Row) -> Worker | None:
        if row["id"] == "mcp":
            self.dismiss()
            return app.run_command("/mcp")
        s, now = config.SETTINGS[row["id"]], row["is"]
        if row["dim"]:
            raise RuntimeError(f"{s.key} can only be set for you; tab goes there")
        if s.kind == "yes/no":
            await self.save(s.key, not now)
        elif s.kind in ("model", "zone"):
            self.choose(
                [], do := lambda value: self.save(s.key, s.read(value)), at=row["value"]
            )  # open at once: what you type while the list comes is for it
            options = [
                {"id": value, "name": label}
                for value, label in await (
                    model_rows() if s.kind == "model" else asyncio.to_thread(zone_rows)
                )
            ]
            if self.do is do:
                self.options = options
                self.draw()
        elif s.kind in ("choice", "theme"):
            if s.kind == "theme":
                options = [(t, t) for t in sorted(app.available_themes)]
            else:
                options = (
                    level_rows()
                    if s.key == "defaultThinkingLevel"
                    else [(x, f"{x:10} {what}") for x, what in s.choices.items()]
                )
            at = now if s.kind == "theme" else row["value"]
            if s.kind != "theme" and at not in dict(options):  # a level that this model does not have
                options = [(at, at), *options]
            self.choose(options, lambda value: self.save(s.key, value), at=at)
        elif s.safe(now) != s.text(now):
            raise RuntimeError(f"there is something secret in it; change {s.key} in the file")
        else:
            text = s.text(now)
            self.write(text, lambda text: self.save(s.key, s.read(text)))

    def action_whose(self) -> None:
        if not app.settings.get("trusted", True):
            app.notify("this project is not trusted yet; /trust to use its settings", severity="error")
        elif not self.do:
            self.project = not self.project
            app.call(self.load, what="settings")

    def action_reset(self) -> None:
        chosen = self.hits()[1]
        if chosen and not self.do and chosen["id"] != "mcp":
            app.call(self.save, chosen["id"], None, what="settings")


@command("settings", "see and change all settings")
def settings(args: str) -> None:
    if not isinstance(app.screen, ModalScreen):
        app.push_screen(Settings())
