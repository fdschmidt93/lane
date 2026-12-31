"""A list to choose from, as long as you like: it draws only the lines you see."""
import os

from rich.cells import cell_len
from textual.message import Message
from textual.strip import Strip
from textual.widget import Widget


HOME = os.path.realpath(os.path.expanduser("~"))


def short(path):
    """A folder as you would write it."""
    return "~" + path[len(HOME):] if f"{path}/".startswith(f"{HOME}/") else path


class Choices(Widget, can_focus=False):
    """The keys stay where you type. `draw(row, chosen, width)` gives the Text of one line, and is asked only for those on screen."""

    ALLOW_SELECT = False
    head = 0  # lines above the rows, which a subclass draws

    class Chosen(Message):
        """You clicked on a row, which is now the chosen one."""

    def __init__(self, draw, rows=(), **more):
        super().__init__(**more)
        self.draw, self.rows, self.at, self.top = draw, list(rows), 0, 0

    @property
    def row(self):
        return self.rows[self.at] if self.rows else None

    def get_content_height(self, container, viewport, width):
        return len(self.rows) + self.head

    @property
    def room(self):
        return max(1, self.size.height - self.head)

    def show(self, rows, at=0, keep=False):
        """Other rows; keep: without moving the list."""
        room, before = self.size.height - self.head, len(self.rows)
        self.rows, self.at, self.top = rows, at, self.top if keep else 0
        self.move(0)
        if len(rows) != before and min(len(rows), before) <= room:  # else it stays as high as it is, and that saves most of the work
            self.refresh(layout=True)

    def move(self, n):
        """n rows on; it goes along with the chosen one."""
        self.at = max(0, min(self.at + n, len(self.rows) - 1))
        self.top = max(0, self.at - self.room + 1, min(self.top, self.at, len(self.rows) - self.room))
        self.refresh()

    def on_resize(self):
        self.move(0)

    def render_line(self, y):
        i, width, style = self.top + y - self.head, self.size.width, self.rich_style
        if not 0 <= i < len(self.rows):
            return Strip.blank(width, style)
        text = self.draw(self.rows[i], i == self.at, width)
        text.end, console = "", self.app.console
        if i == self.at and "reverse" in str(text.style) + "".join(str(s.style) for s in text.spans[:1]):  # dim on the bright bar cannot be read
            text.spans = [s for s in text.spans if s.style != "dim"]
        return Strip(text.render(console)).adjust_cell_length(width).apply_style(style + console.get_style(text.style))  # also what is behind it

    def on_click(self, event):
        event.stop()
        at = event.get_content_offset(self)
        if at and 0 <= (i := self.top + at.y - self.head) < len(self.rows):
            self.at = i
            self.move(0)
            self.post_message(self.Chosen())

    def on_mouse_scroll_down(self, event, n=1):
        event.stop()
        self.move(n)

    def on_mouse_scroll_up(self, event):
        self.on_mouse_scroll_down(event, -1)


CONTROL = {**{i: 0x2400 + i for i in range(32) if i not in (9, 10)}, 127: 0x2421, **{i: 0xFFFD for i in range(128, 160)}}


def letter(event):
    """Whether a key is a character of a text, also one that you do not see, such as the one that joins emoji, or joins or parts letters in Persian."""
    return event.is_printable or len(event.character or "") == 1 and event.character >= "\xa0"


def safe(text):
    """A text whose orders to the terminal are shown instead of sent."""
    return str(text).translate(CONTROL)


def cut(text, width, end=False):
    """A plain text that is not wider than this; end: keep its end, which says most of a path."""
    if cell_len(text) <= width:
        return text
    kept = text[1 - width :] if end else text[: width - 1]
    while cell_len(kept) >= width > 1:  # some characters take two columns
        kept = kept[1:] if end else kept[:-1]
    return "…" + kept if end else kept + "…"
