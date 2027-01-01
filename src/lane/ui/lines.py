"""What a block shows, as finished lines. Each part is drawn once per width: after that it only costs its lines on the screen."""

from __future__ import annotations

import functools
import re
import textwrap
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len, split_graphemes
from rich.console import Console, ConsoleOptions, Group, RenderableType
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.geometry import Offset, Region
from textual.selection import Selection
from textual.strip import Strip
from textual.style import Style as TextualStyle
from textual.visual import RenderOptions, RulesMap, Visual
from textual.widget import Widget
from textual.widgets import Static
from textual.widgets._toast import Toast

from ..core.wire import BlockInfo
from .code import Marked

if TYPE_CHECKING:
    from textual.selection import SelectState

    from lane.ui.app import LaneApp


class Growing:
    """What is still being written, in parts: Growing(text, paragraphs, marked). Only the last part is drawn again with each word."""

    def __init__(
        self,
        text: str,
        split: Callable[[str], list[str]],
        make: Callable[[str], RenderableType],
    ) -> None:
        self.markup, self.parts, self.make = text, split(text.rstrip("\n")) or [""], make

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[RenderableType]:
        yield from map(self.make, self.parts)


def dim(text: str) -> Text:
    return Text(text, "dim italic")


ALONE = re.compile(
    r"(?![-*+][ \t]|\d+[.)][ \t]|>|[^\n]*\|)\S"
)  # after an empty line: text, a heading or code, but no table. An item may go on with its list
SPACELESS = re.compile(r"\s*([-*_])\s*(\1\s*){2,}$")  # a rule: no empty line comes after it
FENCE = re.compile(
    r"(\s*((?:[-*+]|\d+[.)])\s+)?)(`{3,}|~{3,})"
)  # (what is before it, the mark of its item, the fence)
LINK = re.compile(r"\s*(?:(?:>|[-*+]|\d+[.)])\s*)*\[[^\]]+\]:")  # says where a link in another part goes


def paragraphs(md: str) -> list[str]:
    """Markdown in parts that look the same as in one piece."""
    out, fence, empty, before = [""], None, False, ""
    for line in md.splitlines(keepends=True):
        text = line.strip()
        deep = len(line) - len(line.lstrip())
        if fence and text and fence[2] and deep < len(fence[1]):  # the item has ended, and its code with it
            fence = None
        if empty and not fence and ALONE.match(line) and not SPACELESS.match(before):
            out.append("")
        out[-1] += line
        if fence:
            if (
                text.startswith(fence[3]) and not text.strip(fence[3][0]) and deep <= len(fence[1]) + 3
            ):  # further in, it is part of the code
                fence = None
        elif LINK.match(line):
            return [md]
        else:
            fence = FENCE.match(line)
        empty = not text
        before = before if empty else line
    return out


def marked(part: str, plain: bool = False) -> Marked | Group:
    """One of them, with the empty line that separates it from the next."""
    md = Marked(part, plain)
    return Group(md, Text("")) if part.endswith("\n") else md


unmarked = functools.partial(marked, plain=True)  # always the same one, as what is drawn is kept by it


def flat(x: Any) -> list[Any]:
    return [z for y in x.renderables for z in flat(y)] if isinstance(x, Group) else [x]


class Lines(Visual):
    """Parts below each other. Textual asks for the height, and then for the lines: here that is one drawing, not two."""

    def __init__(
        self,
        app: LaneApp,
        parts: list[Any],
        guard: Callable[[Any], Any],
        done: dict[tuple[int, Callable, str], list[Strip]],
    ) -> None:
        """guard: makes something that cannot fail of a part; done: the finished parts of the last time, {(width, make, text): lines}"""
        self.app, self.parts, self.guard, self.done, self.drawn, self.styled = (
            app,
            parts,
            guard,
            done,
            (0, []),
            (None, []),
        )

    def lines(self, width: int) -> list[Strip]:
        if self.drawn[0] != width:
            out, done = [], {}
            for x in self.parts:
                if not isinstance(x, Growing):
                    out += self.draw(x, width)
                    continue
                *finished, last = x.parts
                for text in finished:
                    key = width, x.make, text
                    done[key] = self.done.get(key) or self.draw(x.make(text), width)
                    out += done[key]
                out += self.draw(x.make(last), width)
            self.done.clear()
            self.done.update(done)
            self.drawn, self.styled = (width, out), (None, [])
        return self.drawn[1]

    def now(self, old: Lines, n: int) -> int:
        """Where line n of `old`, which was here before, is now that something above it may have come in between."""
        was, new = (v.lines(old.drawn[0]) for v in (old, self))
        want = [x.text for x in was[n : n + 9]]
        if [x.text for x in new[n : n + len(want)]] == want:
            return n
        new = [x.text for x in new]
        return max(
            range(len(new)),
            key=lambda i: (sum(map(str.__eq__, want, new[i : i + 9])), -abs(i - n)),
            default=n,
        )

    def draw(self, x: Any, width: int) -> list[Strip]:
        console = self.app.console
        segments = console.render(
            self.guard(x), self.app.console_options.update(highlight=False, width=width, height=None)
        )
        return [
            Strip(line)
            for line in Segment.split_and_crop_lines(segments, width, include_new_lines=False, pad=False)
        ]

    def get_height(self, rules: RulesMap, width: int) -> int:
        return len(self.lines(width))

    def get_optimal_width(self, rules: RulesMap, container_width: int) -> int:
        return max((x.cell_length for x in self.lines(container_width)), default=0)

    def render_strips(
        self,
        width: int,
        height: int | None,
        style: Style | TextualStyle,
        options: RenderOptions,
    ) -> list[Strip]:
        lines, style = self.lines(width), style.rich_style
        if self.styled[0] != style:
            self.styled = style, [x.apply_style(style) for x in lines]
        return self.styled[1][:height]


def as_written(strip: Strip, span: tuple[int, int], had: set[int]) -> list[str]:
    """What is selected of a line in which something stands in place of what was written, such as a picture of a formula: that text, once."""
    out, at, drawn = "", 0, False
    for text, style, _ in strip:
        a, b = max(0, span[0] - at), max(0, span[1] - at)
        at += len(text)
        written = style.meta.get("written") if style else None
        if text[a:b] and written:
            number, source = written
            drawn = True
            out += "" if number in had else source
            had.add(number)
        else:
            out += text[a:b]
    return out.rstrip().split("\n") if out.strip() or not drawn else []


def unwrap(lines: list[str], source: str, room: list[int]) -> str:
    """Selected screen lines as text: a line the window broke is one line again, a break of the text itself stays.
    room: for each line how many columns were left if the first word of the next one stood there, too. The window breaks a line only if the gap is wider."""
    bare = lambda x: re.sub(r"((?<!\S)[*_`~\\]+(?!\S))|[*_`~\\]", r"\1", x)
    source = bare(re.sub(r"!?\[([^\]\n]*)\]\([^)\n]*\)", r"\1", source))
    gaps, source = re.findall(r"[^\S\n]+", source), re.sub(r"[^\S\n]+", " ", source)
    out: list[str] = []
    for n, line in enumerate(
        textwrap.dedent("\n".join(re.sub(r"^(\s*)▌ ", r"\1", x).rstrip() for x in lines)).split("\n")
    ):
        if n and line.strip() and out[-1].strip():
            a, b = " ".join(bare(out[-1][-300:]).split()[-3:]), " ".join(bare(line).split()[:3])
            at = source.find(f"{a} {b}")
            gap = gaps[source.count(" ", 0, at + len(a))] if at >= 0 else "" if a + b in source else None
            if gap is not None and len(gap) > room[n - 1]:
                out[-1] += gap + line.strip()
                continue
        out.append(line)
    return "\n".join(out).strip("\n")


class Page(Static):
    """What Rich draws, for the mouse to select: Textual by itself cannot do it for Markdown, code and diffs."""

    if TYPE_CHECKING:
        app: LaneApp

    data: BlockInfo | None = None  # the block it shows

    @staticmethod
    def span(selection: Selection, y: int, text: str) -> tuple[int, int] | None:
        """(first, end) of what is selected in a line, or None. What is one letter on the screen, such as many an emoji, is never cut in two."""
        if not (span := selection.get_span(y)):
            return None
        a, b = span[0], len(text) if span[1] == -1 else span[1]
        for i, end, _ in () if text.isascii() else split_graphemes(text)[0]:
            a, b = i if i < a < end else a, end if i < b < end else b
        return a, b

    def letter(self, x: int, y: int) -> Offset:
        """The place in the text that is at this place of the widget, for a selection."""
        y, high = max(0, y), self.content_size.height
        if y >= high:
            x, y = self.content_size.width, max(0, high - 1)
        text = self.render_line(y).text
        for i, _, wide in split_graphemes(text)[0]:
            if x < wide:
                return Offset(i, y)
            x -= wide
        return Offset(len(text), y)

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        picked = self.text_selection
        span = self.span(picked, y, strip.text) if picked else None
        if span:
            (start, end), at, parts = span, 0, []
            for text, style, control in strip:
                a, b = max(0, min(len(text), start - at)), max(0, min(len(text), end - at))
                for piece, on in ((text[:a], False), (text[a:b], True), (text[b:], False)):
                    if piece:
                        parts.append(
                            Segment(piece, (style or Style()) + Style(reverse=True) if on else style, control)
                        )
                at += len(text)
            strip = Strip(parts, strip.cell_length)
        return strip

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        strips = [super(Page, self).render_line(y) for y in range(self.content_size.height)]
        rows, had = [x.text for x in strips], set()
        lines, room, (first, wide) = [], [], self.numbers(rows)
        for y, text in enumerate(rows):
            if span := self.span(selection, y, text):
                if any(x.style and x.style.meta.get("written") for x in strips[y]):
                    if said := as_written(strips[y], span, had):
                        lines += said
                        room += [10**6] * len(said)
                    continue
                skip = wide if y >= first else 0
                a, b, text = max(0, span[0] - skip), max(0, span[1] - skip), text[skip:]
                lines.append(" " * a + text[a:b] if a and text[a:b] and not text[:a].strip() else text[a:b])
                after = rows[y + 1].replace("▌", "").split() if y + 1 < len(rows) else []
                room.append(
                    self.content_size.width - 3 - cell_len(rows[y].rstrip()) - cell_len(after[0])
                    if after
                    else 10**6
                )
        source = f"{self.data.get('reasoning') or ''}\n{self.app.text_of(self.data)}" if self.data else ""
        return (unwrap(lines, source, room), "\n") if lines else None

    def numbers(self, rows: list[str]) -> tuple[int, int]:
        """The first line with a number, and how many columns the line numbers of a file take; they are not copied."""
        for y, row in enumerate(rows[:2] if self.data and self.data["kind"] == "file" else ()):
            if (m := re.match(r" +\d+ ", row)) and str(self.data.get("code")).lstrip().startswith(
                row[m.end() :].strip()[:20]
            ):
                return y, m.end()
        return 0, 0


class Selecting:
    """For a screen with pages: what you mark with the mouse is what is copied."""

    if TYPE_CHECKING:
        _select_state: SelectState | None

        def get_widgets_at(self, x: int, y: int) -> Iterator[tuple[Widget, Region]]: ...

    def get_widget_and_offset_at(self, x: int, y: int) -> tuple[Widget | None, Offset | None]:
        """Textual finds no place in an empty line, counts emoji as several letters, and takes the words of a notice that lies over what you select."""
        w, at = super().get_widget_and_offset_at(x, y)  # ty: ignore[missing-attribute]
        if (
            isinstance(w, Toast)
            and self._select_state
            and not isinstance(self._select_state.start.content_widget, Toast)
        ):
            w, at = next((w for w, _ in self.get_widgets_at(x, y) if not isinstance(w, Toast)), None), None
        return (
            (w, w.letter(x - w.content_region.x, y - w.content_region.y)) if isinstance(w, Page) else (w, at)
        )
