"""Screens over the interface: choose from a list, type one line, read something long."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static

from .choices import Choices, cut
from .find import Names


class Search(ModalScreen):
    """A list, and a field #words that searches it: self.words is what it was searched for, typed(words) searches again."""

    DEFAULT_CSS = """
    Search { background: ansi_default; }
    Search #found { height: 1fr; layout: horizontal; }
    Search #preview { height: 100%; border-left: solid $surface-lighten-2; padding: 0 1; scrollbar-size-vertical: 1; }
    Search #said, Search #keys { height: auto; }
    Search #keys { padding: 0 1; border-top: solid $surface-lighten-2; }
    """
    AUTO_FOCUS = "Input"
    words = ""
    if TYPE_CHECKING:

        def typed(self, words: str) -> object: ...

    @staticmethod
    def keys_for(actions: Mapping[str, str]) -> list[BindingType]:
        """Bindings that come before those of the field, and yet after what you typed before them: the field may still have to get it."""
        return [Binding(k, f"then({do!r})", priority=True) for k, do in actions.items()]

    BINDINGS = keys_for({"up": "step(-1)", "down": "step(1)", "pageup": "step(-10)", "pagedown": "step(10)"})

    def action_step(self, n: int) -> None:
        self.query_one(Choices).move(n)

    def action_then(self, do: str) -> None:
        (self.focused if isinstance(self.focused, Input) else self).call_later(self.do_now, do)

    async def do_now(self, do: str) -> None:
        if self.is_current:
            self.on_input_changed()
            await self.app.run_action(do, self)

    def on_input_changed(self) -> None:
        for field in self.query("#words").results(Input):
            if field.value != self.words:
                self.typed(field.value)


class Pick(Search):
    """Choose from a list; typing narrows it, if there is something to search."""

    BINDINGS = Search.keys_for({"enter": "take", "escape,ctrl+c": "dismiss(None)"})

    def __init__(
        self,
        title: str,
        rows: Iterable[tuple[int | str, str]],
        now: int | str | None = None,
        search: bool = True,
    ) -> None:
        super().__init__()
        self.search, self.label, self.rows = search, title, [*rows]
        self.now = next((i for i, (value, _) in enumerate(self.rows) if value == now), 0)
        self.names = Names(label for _, label in self.rows)

    def compose(self) -> Iterator[Widget]:
        with Vertical(classes="dialog"):
            with Vertical(classes="above"):
                with VerticalScroll(classes="label"):
                    yield Static(self.label, markup=False)
                if self.search:
                    yield Input(placeholder="type to narrow", id="words")
            yield (box := Choices(self.line, range(len(self.rows))))
            box.at = self.now

    def line(self, i: int, chosen: bool, width: int) -> Text:
        return Text(cut(self.rows[i][1], width), "reverse" if chosen else "")

    def typed(self, words: str) -> None:
        self.words = words
        found = self.names.best(words, len(self.rows))
        found = sorted(
            found, key=lambda i: self.rows[i][1].endswith("(no key)")
        )  # you can hardly mean one of these
        self.query_one(Choices).show(found, 0 if words or self.now not in found else found.index(self.now))

    def action_take(self) -> None:
        if (i := self.query_one(Choices).row) is not None:
            self.dismiss(self.rows[i][0])

    on_choices_chosen = action_take


class Line(ModalScreen):
    """Ask for one line of text."""

    BINDINGS = [("escape,ctrl+c", "dismiss(None)", "cancel")]
    AUTO_FOCUS = "Input"

    def __init__(self, title: str, password: bool = False) -> None:
        super().__init__()
        self.label, self.password = title, password

    def compose(self) -> Iterator[Widget]:
        with Vertical(classes="dialog"):
            with VerticalScroll(classes="label"):
                yield Static(self.label, markup=False)
            yield Input(password=self.password)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)
