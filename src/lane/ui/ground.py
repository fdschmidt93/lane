"""On a light terminal: grey text that can be read, and bars that fit. lane draws on the terminal's own background, so it asks what that is."""

import codecs
import os
import re
import select
import termios
import time
import tty
from dataclasses import replace
from functools import lru_cache

from rich.segment import Segment
from rich.style import Style
from textual._xterm_parser import XTermParser
from textual.app import App
from textual.color import Color
from textual.drivers.linux_driver import LinuxDriver
from textual.filter import LineFilter
from textual.message import Message
from textual.theme import BUILTIN_THEMES

READABLE = 4.5  # what WCAG asks of running text
ASK = "\x1b]10;?\x1b\\\x1b]11;?\x1b\\"
TOLD = re.compile(r"\x1b\](1[01]);rgba?:([\da-fA-F]+)/([\da-fA-F]+)/([\da-fA-F]+)[^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[\?997;\dn")  # a colour, or that they are others now
BEGUN = re.compile(r"\x1b(\]1[01]?(;[^\x07\x1b]*\x1b?)?|\[\?9[\d;]*)\Z")  # the rest of it comes next


class Colours(Message):
    """The terminal has others now."""

    def __init__(self, text, back):
        super().__init__()
        self.text, self.back = text, back


def colour(*rgb):
    return Color(*(round(int(x, 16) / (16 ** len(x) - 1) * 255) for x in rgb))


def ask(fd=0, out=1, wait=1):
    """(text, background, what was typed meanwhile) of the terminal; None for a colour that it does not tell."""
    try:
        was = termios.tcgetattr(fd)
    except termios.error:  # no terminal
        return None, None, b""
    got, end = b"", time.monotonic() + wait
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        os.write(out, ASK.encode() + b"\x1b[c")  # each terminal answers the last one, so nobody waits for one that knows no colours
        while not (done := re.search(rb"\x1b\[\?[\d;]*c", got)) and select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
            if not (more := os.read(fd, 4096)):
                break
            got += more
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, was)
    told = {}
    for n, *rgb in re.findall(rb"\x1b\](1[01]);rgba?:([\da-fA-F]+)/([\da-fA-F]+)/([\da-fA-F]+)", got):
        told[n] = colour(*rgb)
    typed = re.sub(rb"\x1b\]1[01];[^\x07\x1b]*(\x07|\x1b\\)", b"", got.replace(done[0], b"", 1) if done else got)
    return told.get(b"10"), told.get(b"11"), typed


class Terminal(LinuxDriver):
    """Textual's own, but it gives the terminal back at once: that one looks ten times a second whether it is to stop reading, and then waits once more.
    `typed` is what was typed before it was there. And it has the terminal say when its colours change, as many do that go with the time of day."""

    typed, been = b"", False

    def start_application_mode(self):
        self.bell = os.pipe()
        super().start_application_mode()
        self.write("\x1b[?2031h" + ASK * self.been)  # while another program had the terminal nobody told us
        self.been = True

    def stop_application_mode(self):
        self.write("\x1b[?2031l")
        super().stop_application_mode()

    def told(self, m):
        if not m[1]:
            self.write(ASK), self.flush()
        elif m[1] == "10":
            self.text = colour(*m.groups()[1:])
        else:
            self.process_message(Colours(getattr(self, "text", None), colour(*m.groups()[1:])))
        return ""

    def disable_input(self):
        if self._key_thread and self._key_thread.is_alive():
            os.write(self.bell[1], b"\n")
        super().disable_input()

    def run_input_thread(self):
        parser, decode = XTermParser(), codecs.getincrementaldecoder("utf-8")("replace").decode
        bell, ring = self.bell
        text, self.typed = self.typed.decode(errors="ignore"), b""
        for event in XTermParser().feed(text) if text else ():
            self.process_message(event)
        rest = ""
        while bell not in (there := select.select([self.fileno, bell], [], [], 0.1)[0]):
            text, rest = TOLD.sub(self.told, rest + (decode(os.read(self.fileno, 4096)) if there else "")), ""
            if there and (m := BEGUN.search(text)):
                text, rest = text[:m.start()], m[0]
            for event in parser.feed(text) if text else ():
                self.process_message(event)
            for event in parser.tick():
                self.process_message(event)
        os.close(bell), os.close(ring)


def driver(ahead):
    """The one of lane, which has each key noted, see Kept in app.py."""

    class Driver(Terminal):
        typed, begun = ahead, False  # after ctrl+z it begins again

        def process_message(self, message):
            self._app.kept.came(message)
            super().process_message(message)

        def start_application_mode(self):
            super().start_application_mode()
            if self.attrs_before:  # what your editor and the shell get: Enter is a new line again there, see ahead() in cli.py
                self.attrs_before[0] |= termios.ICRNL

        def run_input_thread(self):
            for event in [*self._app.kept.keys] if not self.begun else ():  # those that the interface before this one did not get to
                super().process_message(event)
            self.begun = True
            super().run_input_thread()

    return Driver


def contrast(a, b):
    """From 1, the same, to 21, black on white."""
    light = [sum(w * (v / 12.92 if v <= 0.04 else ((v + 0.055) / 1.055) ** 2.4) for w, v in zip((0.2126, 0.7152, 0.0722), c.normalized, strict=True)) + 0.05 for c in (a, b)]
    return max(light) / min(light)


class Ground:
    """The colours of this terminal. On a dark one, or one that says nothing, all is as Textual and the terminal have it."""

    def __init__(self, text=None, back=None):
        self.colours = text, back
        self.light = bool(back) and contrast(back, Color(0, 0, 0)) > contrast(back, Color(255, 255, 255))
        self.theme = replace(BUILTIN_THEMES["textual-dark"], name="terminal")
        if self.light:
            text = text or Color(0, 0, 0)
            bar = back.blend(text, 0.1)
            self.grey = next((c for n in range(50, 100, 5) if contrast(c := back.blend(text, n / 100), bar) >= READABLE), text)
            self.theme = replace(BUILTIN_THEMES["textual-light"], name="terminal", foreground=text.hex, background=back.hex, surface=back.hex, panel=bar.hex, variables={"surface-lighten-2": bar.hex, "text-muted": self.grey.hex})

    def filters(self):
        return [Grey(self.grey)] if self.light else []


@lru_cache(1024)
def clear(style, colour):
    """This style without `dim`, in this colour if it has none."""
    return style + (Style(color=colour, dim=False) if style.color is None or style.color.is_default else Style(dim=False))


class Grey(LineFilter):
    """`dim` text in this colour: how pale the terminal would make it nobody knows, on a light one often too pale to read."""

    def __init__(self, colour):
        super().__init__()
        self.colour = colour.rich_color

    def apply(self, segments, background):
        return [Segment(x.text, clear(x.style, self.colour), x.control) if x.style and x.style.dim else x for x in segments]


class Grounded(App):
    """An app that draws on the background of the terminal, and goes along when that changes."""

    def stand_on(self, ground):
        self.ground = ground
        self.register_theme(ground.theme)
        self._filters = [f for f in self._filters if not isinstance(f, Grey)] + ground.filters()

    def on_colours(self, event):
        if (event.text, event.back) != self.ground.colours:
            self.stand_on(Ground(event.text, event.back))
            self.mutate_reactive(App.theme)
            for screen in self.screen_stack:
                for w in screen.walk_children(with_self=True):
                    w.refresh()
