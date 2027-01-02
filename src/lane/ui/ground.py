"""On a light terminal: grey text that can be read, and bars that fit. lane draws on the terminal's own background, so it asks what that is."""

from __future__ import annotations

import codecs
import os
import re
import select
import termios
import time
import tty
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import copy
from dataclasses import replace
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import rich.color
from rich.control import Control
from rich.segment import Segment
from rich.style import Style
from rich.terminal_theme import TerminalTheme
from textual._compositor import ChopsUpdate
from textual._xterm_parser import XTermParser
from textual.app import App
from textual.color import Color
from textual.drivers.linux_driver import LinuxDriver
from textual.events import Event, Key
from textual.filter import LineFilter
from textual.message import Message
from textual.theme import BUILTIN_THEMES

from .choices import CONTROL, Again

if TYPE_CHECKING:
    from rich.console import Console

    from lane.ui.app import LaneApp

READABLE = 4.5  # what WCAG asks of running text
ASK = "".join(
    f"\x1b]{n};?\x1b\\" for n in ("10", *(f"4;{n}" for n in range(1, 7)), "11")
)  # the text, red to cyan of its palette, and last the background
Shown = dict[int, tuple[int, str]]
AGAIN = 75  # the interface ends with this if it is to be started again
RGB = r"\](1[01]|4;\d+);rgba?:([\da-fA-F]+)/([\da-fA-F]+)/([\da-fA-F]+)[^\x07\x1b]*(?:\x07|\x1b\\)"


class Colours(Message):
    """The terminal has others now."""

    def __init__(
        self, text: Color | None, back: Color | None, palette: Mapping[int, Color] | None = None
    ) -> None:
        super().__init__()
        self.colours = text, back, palette or {}


class Given(Event):
    """The terminal has the picture with this number."""

    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number


def colour(rgb: Iterable[str]) -> Color:
    return Color(*(round(int(x, 16) / (16 ** len(x) - 1) * 255) for x in rgb))


def three(told: Mapping[str, Color]) -> tuple[Color | None, Color | None, dict[int, Color]]:
    """(text, background, {number: colour} of its palette) of what it told; None for what it did not."""
    return told.get("10"), told.get("11"), {int(n[2:]): c for n, c in told.items() if n.startswith("4;")}


def ask(
    fd: int = 0, out: int = 1, wait: float = 1
) -> tuple[Color | None, Color | None, bytes, dict[int, Color]]:
    """(text, background, what was typed meanwhile, {number: colour} of its palette) of the terminal; None for a colour that it does not tell."""
    try:
        was = termios.tcgetattr(fd)
    except termios.error:  # no terminal
        return None, None, b"", {}
    got, end = b"", time.monotonic() + wait
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        os.write(
            out, ASK.encode() + b"\x1b[c"
        )  # each terminal answers the last one, so nobody waits for one that knows no colours
        while (
            not (done := re.search(rb"\x1b\[\?[\d;]*c", got))
            and select.select([fd], [], [], max(0, end - time.monotonic()))[0]
        ):
            if not (more := os.read(fd, 4096)):
                break
            got += more
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, was)
    said = (got.replace(done[0], b"", 1) if done else got).decode("latin-1")
    told: dict[str, Color] = {}
    typed = re.sub("\x1b" + RGB, lambda m: told.update({m[1]: colour(m.groups()[1:])}) or "", said)
    text, back, palette = three(told)
    return text, back, typed.encode("latin-1"), palette


class Parser(XTermParser):
    """Without what a terminal answers: of its colours, to a picture, and for its clipboard. Textual would take the letters of it for keys. told(match) gets it."""

    ANSWER = re.compile(
        rf"\x1b(?:{RGB}|\[\?997;\d(n)|_G(?:i=(\d+))?[^\x1b]*\x1b\\|\]5522;[^\x07\x1b]*(?:\x07|\x1b\\))"
    )
    BEGUN = re.compile(
        r"\x1b(?:\](?:(?:1[01]|4|5522);[^\x07\x1b]*\x1b?|1[01]?|4|55?|552|5522)?|\[(?:\?(?:9[\d;]*)?)?|_(?:G[^\x1b]*\x1b?)?)\Z"
    )
    since: float
    rest, since = "", 0  # the beginning of one, which waits half a second for its end

    def __init__(self, told: Callable[[re.Match[str]], None] = lambda m: None) -> None:
        super().__init__()
        self.told = told

    def feed(self, data: str) -> Iterable[Message]:
        text = self.ANSWER.sub(lambda m: self.told(m) or "", self.rest + data)
        text, self.rest, self.since = (
            (text[: m.start()], m[0], time.monotonic()) if (m := self.BEGUN.search(text)) else (text, "", 0)
        )
        return super().feed(text) if text or not data else ()  # without a text it would end

    def tick(self) -> Iterator[Message]:
        if self.rest and time.monotonic() - self.since > 0.5:  # it was none
            text, self.rest = self.rest, ""
            yield from super().feed(text)
        yield from super().tick()


class Changes(ChopsUpdate):
    """What Textual draws anew, without what is there already: as an answer grows, all lines come again and few are others, which counts over ssh.
    `there` is what each line of the screen shows: {column: (the column behind it, its text with the codes)}."""

    def __init__(self, update: ChopsUpdate, there: dict[int, Shown]) -> None:
        super().__init__(update.chops, update.spans, update.chop_ends)
        self.there = there

    def render_segments(self, console: Console) -> str:
        out = []
        for y, left, right in self.spans:
            for end, (x, strip) in zip(self.chop_ends[y], self.chops[y].items(), strict=False):
                if strip is None or x >= right or end <= left:
                    continue
                end = min(end, right)
                line, new = self.there.get(y, {}), (end, strip.crop(0, end - x).render(console))
                if line.get(x) != new:
                    out.append(Control.move_to(x, y).segment.text + new[1])
                    self.there[y] = {a: old for a, old in line.items() if old[0] <= x or a >= end} | {x: new}
        return "".join(out)


class Terminal(LinuxDriver):
    """Textual's own, but it gives the terminal back at once: that one looks ten times a second whether it is to stop reading, and then waits once more.
    `typed` is what was typed before it was there. And it has the terminal say when its colours change, as many do that go with the time of day."""

    typed = b""
    been = False
    its: dict[str, Color] = {}

    def start_application_mode(self) -> None:
        self.bell = os.pipe()
        self.there: dict[int, Shown] = {}
        super().start_application_mode()
        self.write("\x1b[?2031h" + ASK * self.been)  # while another program had the terminal nobody told us
        self.been = True

    def stop_application_mode(self) -> None:
        self.write("\x1b[?2031l")
        super().stop_application_mode()

    def told(self, m: re.Match[str]) -> None:
        if m[5]:  # its colours are others now
            self.write(ASK), self.flush()
        elif m[6]:
            self.process_message(Given(int(m[6])))
        elif m[1]:
            self.its = {**self.its, m[1]: colour(m.groups()[1:4])}
            if m[1] == "11":
                self.process_message(Colours(*three(self.its)))

    def disable_input(self) -> None:
        if self._key_thread and self._key_thread.is_alive():
            os.write(self.bell[1], b"\n")
        super().disable_input()

    def run_input_thread(self) -> None:
        parser, decode = Parser(self.told), codecs.getincrementaldecoder("utf-8")("replace").decode
        bell, ring = self.bell
        text, self.typed = self.typed.decode(errors="ignore"), b""
        for event in Parser().feed(text) if text else ():
            self.process_message(event)
        while bell not in (there := select.select([self.fileno, bell], [], [], 0.1)[0]):
            for event in parser.feed(text) if there and (text := decode(os.read(self.fileno, 4096))) else ():
                self.process_message(event)
            for event in parser.tick():
                self.process_message(event)
        os.close(bell), os.close(ring)


def driver(ahead: bytes) -> type[Terminal]:
    """The one of lane, which has each key noted, see Kept in app.py."""

    class Driver(Terminal):
        if TYPE_CHECKING:
            _app: LaneApp

        typed, begun = ahead, False  # after ctrl+z it begins again

        def process_message(self, message: Message) -> None:
            self._app.kept.came(message)
            super().process_message(message)

        def start_application_mode(self) -> None:
            super().start_application_mode()
            if (
                self.attrs_before
            ):  # what your editor and the shell get: Enter is a new line again there, see ahead() in cli.py
                self.attrs_before[0] |= termios.ICRNL

        def disable_input(self) -> None:
            if self._app.return_code != AGAIN:
                return super().disable_input()
            # the next interface reads on: Textual would drop what waits in the terminal, and Enter would become a new line
            self._disable_mouse_support()
            if self._key_thread and self._key_thread.is_alive():
                os.write(self.bell[1], b"\n")
                self._key_thread.join()
            if self.attrs_before:
                self.attrs_before[0] &= ~termios.ICRNL

        def run_input_thread(self) -> None:
            for event in (
                [*self._app.kept.keys] if not self.begun else ()
            ):  # those that the interface before this one did not get to
                super().process_message(event)
            self.begun = True
            super().run_input_thread()

    return Driver


def contrast(a: Color, b: Color) -> float:
    """From 1, the same, to 21, black on white."""
    light = [
        sum(
            w * (v / 12.92 if v <= 0.04 else ((v + 0.055) / 1.055) ** 2.4)
            for w, v in zip((0.2126, 0.7152, 0.0722), c.normalized, strict=True)
        )
        + 0.05
        for c in (a, b)
    ]
    return max(light) / min(light)


class Ground:
    """The colours of this terminal. On a dark one, or one that says nothing, all is as Textual and the terminal have it."""

    def __init__(
        self,
        text: Color | None = None,
        back: Color | None = None,
        palette: Mapping[int, Color] | None = None,
    ) -> None:
        self.colours = _, self.back, self.palette = text, back, palette or {}  # None: it did not say
        self.light = bool(back) and contrast(back, Color(0, 0, 0)) > contrast(back, Color(255, 255, 255))
        self.theme = replace(BUILTIN_THEMES["textual-dark"], name="terminal")
        if back:
            text = text or (Color(0, 0, 0) if self.light else Color(255, 255, 255))
            bar = back.blend(text, 0.1)
            self.grey = next(
                (c for n in range(50, 100, 5) if contrast(c := back.blend(text, n / 100), bar) >= READABLE),
                text,
            )
        if self.light:
            self.theme = replace(
                BUILTIN_THEMES["textual-light"],
                name="terminal",
                foreground=text.hex,
                background=back.hex,
                surface=back.hex,
                panel=bar.hex,
                variables={"surface-lighten-2": bar.hex, "text-muted": self.grey.hex},
            )

    @property
    def curves(self) -> list[str] | None:
        """What the curves of ui/curves.py have here: the same colours for a chart as a picture. None if the terminal does not say, or if one can hardly be seen."""
        its = [self.palette.get(n) for n in (6, 3, 2, 5, 1, 4)]  # cyan, yellow, green, magenta, red, blue
        if self.back and all(c and contrast(c, self.back) > 2 for c in its):
            return [c.hex6 for c in (*its, *(c.blend(self.back, 0.4) for c in its))]

    def filters(self) -> list[Grey]:
        return [Grey(self.grey)] if self.back else []


@lru_cache(1024)
def clear(style: Style, colour: rich.color.Color) -> Style:
    """This style without `dim`, in this colour if it has none."""
    return style + (
        Style(color=colour, dim=False) if style.color is None or style.color.is_default else Style(dim=False)
    )


class Grey(LineFilter):
    """`dim` text in this colour: how pale the terminal would make it nobody knows, on a light one often too pale to read."""

    def __init__(self, colour: Color) -> None:
        super().__init__()
        self.colour = colour.rich_color

    def apply(self, segments: list[Segment], background: Color) -> list[Segment]:
        return [
            Segment(x.text, clear(x.style, self.colour), x.control) if x.style and x.style.dim else x
            for x in segments
        ]


ORDERS = dict.fromkeys([*CONTROL, 9, 10])  # for str.translate: without what a terminal would obey


class Clean(LineFilter):
    """What is drawn gives the terminal no orders, whoever wrote it: no control characters, in the text nor in where a link leads."""

    def apply(self, segments: list[Segment], background: Color) -> list[Segment]:
        if all(
            x.text.isprintable()
            and not x.control
            and (not (x.style and x.style.link) or x.style.link.isprintable())
            for x in segments
        ):
            return segments
        return [
            Segment(
                x.text.translate(ORDERS),
                x.style.update_link(x.style.link.translate(ORDERS)) if x.style and x.style.link else x.style,
            )
            for x in segments
            if not x.control
        ]


CLEAN = Clean()


class Grounded(App):
    """An app that draws on the background of the terminal, and goes along when that changes. That is the theme `terminal`; any other has
    text and background of its own, for all that is drawn."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.again = Again()

    async def on_event(self, event: Event) -> None:
        if isinstance(event, Key) and not event.is_forwarded:
            self.again.key(event, self.focused)
        await super().on_event(event)

    @property
    def native_ansi_color(self) -> bool:
        """Only there, and without colours, is drawn in those of the terminal."""
        return getattr(self, "no_color", False) or self.theme == "terminal"  # asked first before it is known

    @property
    def ansi_theme(self) -> TerminalTheme:
        """What "the default colour" and the sixteen named ones are in a theme with its own."""
        its = copy(super().ansi_theme)
        if not self.native_ansi_color:
            said = self.get_css_variables()
            for name in ("foreground", "background"):
                if (c := Color.parse(said[name])).ansi is None:  # ansi-dark and ansi-light say none
                    setattr(its, f"{name}_color", c.rich_color.triplet)
        return its

    @property
    def drawn_on(self) -> Ground:
        """The colours that a picture has to fit."""
        if self.native_ansi_color:
            return self.ground
        its = self.ansi_theme
        return Ground(Color(*its.foreground_color), Color(*its.background_color))

    def stand_on(self, ground: Ground) -> None:
        self.ground = ground
        self.register_theme(ground.theme)
        kept = [f for f in self._filters if not isinstance(f, Clean | Grey)]
        self._filters = [*kept, CLEAN, *ground.filters()]

    def on_colours(self, event: Colours) -> None:
        if event.colours != self.ground.colours:
            self.stand_on(Ground(*event.colours))
            self.mutate_reactive(App.theme)
            for screen in self.screen_stack:
                for w in screen.walk_children(with_self=True):
                    w.refresh()
