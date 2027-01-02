"""The cards of `lane tour`, a plugin as any other: each points at a part of the screen and says what it is for, and what to press. You press it in lane itself."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import NamedTuple

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual.events import Click
from textual.geometry import Offset, Region
from textual.widget import Widget
from textual.widgets import Static

from lane.ui.api import app, css, key
from lane.ui.app import Block, Dock, Prompt


class Card(NamedTuple):
    title: str
    text: str
    at: str  # what it points at
    tries: dict[str, Callable[[], object]] = {}
    message: str = ""  # what stands in the message box for you


def asks() -> bool:
    return any(app.question(name) for name in app.sessions)


def sent() -> bool:
    return app.base.query_one(Prompt).text == ""


CARDS = [
    Card("Welcome", "This is lane itself, in a folder that is deleted when you leave. **The model is made up**: it plays a script, knows nothing and costs nothing.\n\n"
         "You have asked why a run is bad. The agent has looked, changed a file, and started two agents and a new run.", "#log"),
    Card("The conversation", "Your messages, what the agent thought and did, and its answers. What it did is one line each, until you open it.", "#log",
         {"`Tab`  go in": lambda: isinstance(app.focused, Block),
          "`↑`  from block to block": lambda: isinstance(app.focused, Block) and app.focused is not app.items()[-1],
          "`Enter`  open a line with ✓, and close it": lambda: any(not folded for folded in app.folds.values())}),
    Card("Only what was said", "In a long conversation, hide what was done. `Shift+↑` goes from message to message.", "#log",
         {"`Z`  only messages and answers": lambda: app.all_folded,
          "`Z`  everything again": lambda: "folded" in seen and not app.all_folded}),
    Card("The pane", "Curves, tables, files: each follows its file. The agent puts them there, or you do with `/show`. The line below says what there is and what is new; one that you open stands in the place of the conversation, and you can write meanwhile.", "#dock",
         {"`↓`, then `Enter` on `loss`": lambda: app.base.has_class("large"),
          "`Esc`  back to the conversation": lambda: "large" in seen and not app.base.has_class("large")}),
    Card("Agents and jobs", "All that is at work, in two lines. An agent can start others, and they can, too. One of them wants to run `git push`, and a small plugin asks you first.", "#dock",
         {"`↓`  open the list, from the message box": lambda: app.base.query_one(Dock).open,
          "`Tab` `1`  to the one that asks, and answer": lambda: "asks" in seen and not asks()}),
    Card("Inside an agent", "Each agent is a conversation like yours: read it, write to it, stop it. The line above the message box says where you are.", "#prompt",
         {"`↓`, then `Enter` on `loader`": lambda: app.current == "loader",
          "`←`  back to `main`": lambda: app.current == "main" and "loader" in seen}),
    Card("While it works", "You need not wait. `Enter` sends at once: it reads that with its next step. `Alt+Enter` sends when it has finished. `Esc` stops it; agents and jobs go on.", "#prompt",
         {"`Enter`  send this": lambda: sent() and app.session["status"] == "working",
          "`Esc`  stop it": lambda: (6, 0) in done and app.session["status"] != "working"},
         "Count to a hundred, slowly."),
    Card("Change lane", "Panels, keys, commands and colours are small Python files. The agent writes them while lane runs, so ask for what you miss. `/skill ui` tells a real model how.", "#prompt",
         {"`Enter`  send this": lambda: app.base.query_one("#bottom").display}, "Show the load of this computer above the message box."),
    Card("The line below", "Which agent, what it does, its model, how much it thinks, how full its context is, and what it has cost.", "#status",
         {"`Alt+T`  think more or less": lambda: app.session["thinking"] != "high",
          "`/`  all commands": lambda: app.base.query_one(Prompt).text.startswith("/")}),
    Card("Leaving", "`/quit` ends what runs, and `lane` goes on with your conversations. `/detach` leaves, and everything works on. `?` shows all keys.\n\n"
         "In your own project begin with `/login` and `/model`. `/skill guide` shows how to work with an agent there.", "#prompt"),
]  # fmt: skip

css("""
Tour { overlay: screen; position: absolute; width: 62; max-width: 100%; height: auto; border: round $accent; border-title-style: bold; border-subtitle-color: $text-muted; padding: 0 1; background: ansi_default; }
.toured { outline-left: thick $accent; }
""")
seen: set[str] = set()  # what has been so since the card came
done: set[tuple[int, int]] = set()


class Tour(Static):
    """The card that is shown. It lies over the interface and takes no keys from it."""

    def __init__(self) -> None:
        super().__init__(id="tour")
        self.n, self.before = 0, None

    async def on_mount(self) -> None:
        await self.turn(0)
        self.set_interval(0.1, self.look)

    async def turn(self, step: int) -> None:
        """To another card; after the last one lane ends."""
        if self.n + step == len(CARDS):
            app.base.query_one(Prompt).text = ""
            return app.run_command("/quit")
        n = max(0, self.n + step)
        card = CARDS[n]
        if app.current != "main" and "main" in app.sessions:  # each begins at the same place
            await app.show_session("main")
        app.pane.put_away()
        seen.clear()
        for w in app.base.query(".toured"):
            w.remove_class("toured")
        app.base.query_one(card.at).add_class("toured")
        app.base.query_one(Prompt).text = card.message
        self.n, self.before = n, None
        self.look()

    def look(self) -> None:
        """Tick what you have done, and stay out of the way of what the card is about."""
        seen.update({"folded"} if app.all_folded else (), {app.current})
        seen.update({"large"} if app.base.has_class("large") else (), {"asks"} if asks() else ())
        card = CARDS[self.n]
        done.update((self.n, i) for i, did in enumerate(card.tries.values()) if did())
        if (now := (self.n, len(done))) != self.before:
            self.before = now
            self.border_title = f"{card.title}  {self.n + 1}/{len(CARDS)}"
            self.border_subtitle = f"ctrl+n {'next' if card is not CARDS[-1] else 'end'} · alt+n back"
            self.update(Group(*self.lines(card)))
        self.styles.offset = self.place(app.base.query_one(card.at))

    def lines(self, card: Card) -> Iterator[Markdown | Text]:
        yield Markdown(card.text)
        for i, what in enumerate(card.tries):
            keys, _, says = what.partition("  ")
            ok = (self.n, i) in done
            line = Text("\n" * (not i)).append("✓ " if ok else "○ ", "green" if ok else "dim")
            yield line.append(keys.replace("`", ""), "bold").append(
                f"  {says.replace('`', '')}", "dim" if ok else ""
            )

    def place(self, to: Widget) -> Offset:
        """Where it hides the least of what it is about: beside it, above it, or in its corner."""
        size, room, its = self.outer_size, app.size.region, to.region
        box = app.base.query_one(Prompt).region  # which stays free, and all that is below it
        right = Offset(max(its.right + 1, room.right - size.width - 1), box.y - size.height)
        left = Offset(its.x - size.width - 1, its.y + 1)
        above = Offset(room.right - size.width - 2, box.y - size.height if its.y >= box.y else -1)
        corner = Offset(max(0, its.right - size.width - 2), its.y + 1)
        return next((at for at in (right, left, above) if room.contains_region(Region(*at, *size))), corner)

    async def on_click(self, event: Click) -> None:
        event.stop()
        if event.y == self.size.height + 1:
            await self.turn(1)


@key("ctrl+n", "the next card of the tour", typing=True)
async def forth() -> None:
    await app.base.query_one(Tour).turn(1)


@key("alt+n", "the card before", typing=True)
async def back() -> None:
    await app.base.query_one(Tour).turn(-1)


async def begin() -> None:
    """The card stays when this file changes."""
    for old in app.base.query(Tour):
        await old.remove()
    await app.base.mount(Tour())


app.call(begin)
