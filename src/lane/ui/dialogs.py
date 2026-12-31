"""Screens over the interface: choose from a list, type one line, read something long."""
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from .choices import Choices, cut, safe
from .find import Names
from .lines import Selecting


class Pick(ModalScreen):
    """Choose from a list; typing narrows it, if there is something to search."""

    BINDINGS = [("escape,ctrl+c", "dismiss(None)", "cancel")]
    AUTO_FOCUS = "Input"

    def __init__(self, title, rows, now=None, search=True):
        super().__init__()
        self.search, self.label, self.rows = search, safe(title), [(value, safe(label)) for value, label in rows]
        self.now = next((i for i, (value, _) in enumerate(self.rows) if value == now), 0)
        self.names = Names(label for _, label in self.rows)

    def compose(self):
        with Vertical(classes="dialog"):
            with Vertical(classes="above"):
                with VerticalScroll(classes="label"):
                    yield Static(self.label, markup=False)
                if self.search:
                    yield Input(placeholder="type to narrow")
            yield (box := Choices(self.line, range(len(self.rows))))
            box.at = self.now

    def line(self, i, chosen, width):
        return Text(cut(self.rows[i][1], width), "reverse" if chosen else "")

    def on_input_changed(self, event):
        found = self.names.best(event.value, len(self.rows))
        found = sorted(found, key=lambda i: self.rows[i][1].endswith("(no key)"))  # you can hardly mean one of these
        self.query_one(Choices).show(found, 0 if event.value or self.now not in found else found.index(self.now))

    def on_input_submitted(self, event=None):
        if (i := self.query_one(Choices).row) is not None:
            self.dismiss(self.rows[i][0])

    on_choices_chosen = on_input_submitted

    def on_key(self, event):
        if event.key in (steps := {"up": -1, "down": 1, "pageup": -10, "pagedown": 10}):
            self.query_one(Choices).move(steps[event.key])
        elif event.key == "enter":  # the field does not have the focus
            event.stop()  # else the dialog that comes next gets it, too
            self.on_input_submitted()


class Search(ModalScreen):
    """A list below a field to search it: self.words is what it was searched for, typed(words) searches again."""

    @staticmethod
    def keys_for(actions):
        """Bindings that come before those of the field, and yet after what you typed before them: the field may still have to get it."""
        return [Binding(k, f"then({do!r})", priority=True) for k, do in actions.items()]

    def action_then(self, do):
        (self.focused if isinstance(self.focused, Input) else self).call_later(self.do_now, do)

    async def do_now(self, do):
        if self.is_current:
            self.on_input_changed()
            await self.app.run_action(do, self)

    def on_input_changed(self):
        if (words := self.query_one("#words", Input).value) != self.words:
            self.typed(words)


class Line(ModalScreen):
    """Ask for one line of text."""

    BINDINGS = [("escape,ctrl+c", "dismiss(None)", "cancel")]
    AUTO_FOCUS = "Input"

    def __init__(self, title, password=False):
        super().__init__()
        self.label, self.password = safe(title), password

    def compose(self):
        with Vertical(classes="dialog"):
            with VerticalScroll(classes="label"):
                yield Static(self.label, markup=False)
            yield Input(password=self.password)

    def on_input_submitted(self, event):
        self.dismiss(event.value)


class Reader(Selecting, ModalScreen):
    """Something long to read, over all else."""

    BINDINGS = [("escape,q,ctrl+c", "dismiss(None)", "back")]
    DEFAULT_CSS = """
    Reader { background: ansi_default; }
    Reader VerticalScroll { height: 1fr; padding: 0 1; scrollbar-size-vertical: 1; }
    Reader VerticalScroll > * { height: auto; }
    Reader #keys { height: auto; padding: 0 1; border-top: solid $surface-lighten-2; }
    """
    AUTO_FOCUS = "VerticalScroll"

    def __init__(self, page):
        super().__init__()
        self.page = page

    def compose(self):
        with VerticalScroll():
            yield self.page
        yield Static("[b]↑↓[/b] scroll  [b]esc[/b] back", id="keys")
