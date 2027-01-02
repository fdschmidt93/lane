"""The list above the message box: commands after /, files after @, at the beginning also agents, and with Tab whatever fits the word.

Nothing waits for what comes after it. What you type is drawn at once, and soon() notes that there is something to look for. look()
then searches for what is in the box by now, a short time at once, and hands over the rows that it has. Choices draws those you see.
Only Enter and Tab wait, and what you type after them, until the folder that you mean has been read: whole().
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import stat
import subprocess
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len
from rich.text import Text
from textual.worker import Worker, WorkerError

from ..live.tables import FILES, LOGS
from .api import commands
from .choices import Choices, cut
from .find import Names, marks

if TYPE_CHECKING:
    from lane.ui.app import LaneApp, Prompt

MOST = 20_000  # entries that are read in a folder without git
SLICE = 0.006  # seconds that it searches at a time, so that a letter you type never waits long
SKIP = {"node_modules", "__pycache__"}
ODD = re.compile(
    "[\0-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)  # what changes lines or the direction of the text, or is no text
AT = re.compile(
    r"""(?:^|(?<=[\s("'`\[{<=,:]))(?:(@")([^"]*)|(@)(\S*))$"""
)  # not in name@example.org; in quotes also with spaces
Listing = tuple[Path, bool, bool]  # what files() is asked: (folder, browse, data)


def files(folder: Path, browse: bool = False, data: bool = False) -> tuple[list[str], bool]:
    """(what is in a folder and below it, without what git ignores, whether that is all); folders end with a slash.

    The last changed comes first, or when you browse what is directly in it, and then also what git ignores, as the last.
    data: tables and logs before all else, also those that git ignores.
    """
    try:
        r = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=folder,
            capture_output=True,
            timeout=10,
        )
        names = {*filter(None, os.fsdecode(r.stdout).split("\0"))}
    except (OSError, subprocess.SubprocessError):
        names = set()
    names |= {f"{p}/" for n in names for p in map(str, Path(n).parents) if p != "."}
    known, when, all_ = names, {}, True
    table = lambda n: data and n.lower().endswith((*FILES, *LOGS))
    if browse or data or not names:
        more, all_ = walk(folder)
        names = names | {n for n in more if browse or not known or table(n)}
    try:
        base = os.open(
            folder, os.O_RDONLY
        )  # from an open folder the system finds each entry in a third of the time
    except OSError:
        return [], True
    for n in names:
        try:
            if not ODD.search(n):  # it goes into your message
                s = os.stat(n, dir_fd=base, follow_symlinks=False)
                down = n[-1] != "/" and (
                    stat.S_ISDIR(s.st_mode)
                    or stat.S_ISLNK(s.st_mode)
                    and os.path.isdir(os.path.join(folder, n))
                )
                when[n + "/" * down] = s.st_mtime  # git names a submodule or a link to a folder like a file
        except OSError:
            pass  # deleted, but git still has it
    os.close(base)
    if browse:
        return sorted(
            when,
            key=lambda n: (
                bool(known) and not data and not {n, n.rstrip("/")} & known,
                n.rstrip("/").count("/"),
                n.startswith("."),
                n.lower(),
            ),
        ), all_
    return sorted(when, key=lambda n: (n.endswith("/"), not table(n), -when[n])), all_


def walk(folder: Path) -> tuple[set[str], bool]:
    """(the nearest entries, whether these are all), on this file system only, and not what is in hidden folders."""
    out, todo = set(), [""]
    try:
        disk = os.stat(folder).st_dev
    except OSError:
        return out, True
    for at in todo:
        try:
            with os.scandir(os.path.join(folder, at)) as entries:
                for e in entries:
                    down = False
                    with contextlib.suppress(OSError):  # a link that nobody can follow
                        down = e.is_dir()
                    out.add(f"{at}{e.name}/" if down else at + e.name)
                    if (
                        down
                        and not e.is_symlink()
                        and e.name[0] != "."
                        and e.name not in SKIP
                        and e.stat().st_dev == disk
                    ):
                        todo.append(f"{at}{e.name}/")
        except OSError:
            pass
        if len(out) > MOST:
            return out, at == todo[-1]
    return out, True


def best(query: str, names: Sequence[str]) -> list[str]:
    return [names[i] for i in Names(names).best(query, len(names))]


class Menu(Choices):
    """It follows what you type; the keys stay with the message box."""

    if TYPE_CHECKING:
        app: LaneApp

    def __init__(self, box: Prompt) -> None:
        super().__init__(self.line, id="menu")
        self.box, self.kind, self.title, self.wide = box, "", "", 0
        self.words: list[str] = []
        self.waiting = False
        # where the word begins, whether with an @, and the rest of it
        self.start: int | None = None
        self.lead, self.word = "", ""
        # what it last looked at; a word you closed it for; one you pressed Tab at
        self.seen: tuple[str, tuple[int, int]] | None = None
        self.quiet: int | None = None
        self.asked: int | None = None
        self.lists: dict[Listing, tuple[list[str], Names, bool]] = {}  # {folder: names}
        self.wait: Listing | None = None  # the folder that is being read
        self.fresh: tuple[int | None, Listing] | None = None  # the word it was read for
        self.reads: Worker | None = None  # what reads it
        self.part = False  # whether not all of the folder was searched

    @property
    def open(self) -> bool:
        return bool(self.display and self.rows)

    def shut(self, quiet: bool = False) -> None:
        self.quiet = self.start if quiet else self.quiet
        self.rows, self.display, self.asked, self.fresh = [], False, None, None

    @property
    def reading(self) -> bool:
        """Whether the folder for this word is still being read, so that the list may be an old one."""
        return self.fresh is not None and self.fresh == (self.start, self.wait)

    async def whole(self) -> None:
        """What you typed is looked up, in the folder as it is now."""
        self.look()
        if self.reading:
            with contextlib.suppress(WorkerError):  # you leave
                await self.reads.wait()

    @property
    def shell(self) -> bool:
        return self.box.text[:1] == "!"

    @property
    def here(self) -> Path:
        """The folder where paths begin: the agent's, and in a line for its shell the one that this is in."""
        at = self.app.folder(self.app.current) / "shell.json" if self.shell and self.app.home else None
        with contextlib.suppress(OSError, ValueError, LookupError, TypeError):  # no command has run yet
            if at:
                return Path(json.loads(at.read_bytes())["bash"])
        return Path((self.app.session or {}).get("root") or self.app.root)

    def soon(self) -> None:
        """Look when what you typed is on the screen, and only once if you type faster than that."""
        if not self.waiting:
            self.waiting = True
            self.app.call_after_refresh(self.look)

    def look(self, tab: bool = False) -> None:
        """Bring the list in line with the word before the cursor."""
        box, self.waiting = self.box, False
        now = box.text, box.cursor_location
        if self.seen and now[0] == self.seen[0] and (now == self.seen or not self.open) and not tab:
            return  # to go through a text opens no list
        self.seen = now
        before = box.get_text_range((0, 0), box.cursor_location)
        if shown := re.fullmatch(r"/show (@?)(.*)", before):  # all of the rest is one path
            lead, word = shown.groups()
        else:
            line = before[before.rfind("\n") + 1 :]
            at = AT.search(line)
            lead, word = (
                [x for x in at.groups() if x is not None]
                if at
                else ("", re.split(r"""\s|(?<![\w"'`])[bfrBFR]{0,2}["'`]""", line)[-1])
            )
        start = len(before) - len(word) - len(lead)
        if start != self.quiet or not lead + word:
            self.quiet = None
        if tab:
            self.asked, self.quiet = start, None
        elif start != self.asked or not box.text:
            self.asked = None
        if box.selected_text or self.quiet is not None or box.text == box.given and not tab:
            return self.shut()
        self.start, self.lead, self.word = start, lead, word
        self.kind, rows = self.find(before, word, lead)
        if tab and self.reading:
            rows = []  # it looks again when the folder has been read
        self.fill(rows)
        if (
            tab and len(rows) == 1 and (word or self.kind != "files")
        ):  # else there is nothing to complete, and you only see what there is
            self.take()

    def find(self, before: str, word: str, lead: str) -> tuple[str, list[tuple[str, str, str]]]:
        """(kind, [(what is inserted, what is shown, what it is)]) for the word that ends what is before the cursor."""
        app, first, self.part = self.app, before.split(" ")[0], False
        if re.fullmatch(r"/[^\s/]*", before):
            helps = app.commands()
            rows = [(f"/{n}", f"/{n}", helps[n]) for n in best(word[1:], sorted(helps))]
            if rows or self.asked is None:
                return "commands", rows
        if words := app.words().get(first[1:]) if re.fullmatch(r"/\S+ \S*", before) else None:
            return "words", [
                (k, k, " · ".join(filter(None, words[k].values()))) for k in best(word, sorted(words))
            ]
        if before.startswith("/show "):
            tiles = {
                b["pane"]: "closed" if b.get("closed") else "in the pane"
                for b in app.pinned.get(app.current, {}).values()
            }
            return "show", [
                *((n, n, tiles[n]) for n in best(word, [*tiles])),
                *((p, p, "") for p in self.paths(word, data=True) if p not in tiles),
            ]
        code = before[:1] == ">" and before[1:2] != " "
        if self.asked is None and (not lead or code):
            return "", []
        if (
            not lead
            and (words := next((c["words"] for c in reversed(commands) if "/" + c["name"] == first), None))
            and " " in before
        ):
            words = words(before[: self.start].split()[1:])
            return first[1:], [(x, x, words[x]) for x in best(word, [*words])]
        agents: dict[str, str] = {}
        if (
            lead == "@" and not self.shell and app.to_agents(before[: self.start])
        ):  # whom you write to stands at the beginning
            agents = {
                n: how
                for n, how in app.known().items()
                if n != app.current and f"@{n}" not in before[: self.start].split()
            }
        return "files", [
            *((f"@{n}", n, agents[n]) for n in best(word, [*agents])),
            *((quoted(p, self.shell), p, "") for p in self.paths("~/" if word == "~" else word)),
        ]

    def paths(self, want: str, data: bool = False) -> list[str]:
        """Files that fit, written as you began: from the project, ~/ or /. With data one that has just this name is the first."""
        root = self.here
        head, slash, part = want.rpartition("/")
        head += slash
        folder = root / os.path.expanduser(head)
        try:
            browse = bool(slash) and folder.is_dir()
        except (OSError, ValueError):
            browse = False
        if not browse:
            folder, head, part = root, "", want
        what = folder, browse, data
        if self.fresh != (self.start, what):  # what it has is shown until it has read the folder again
            self.fresh = self.start, what
            self.read(*what)
        names, found, all_ = self.lists.get(what, ([], None, True))
        self.part = not all_
        out = (
            [
                head + names[i]
                for i in found.best(part, *[] if part or not browse else [len(names)], seconds=SLICE)
            ]
            if names
            else []
        )
        if data and part and (folder / part).is_file():
            out = [want, *(p for p in out if p != want)]
        if names and found.more:  # it goes on as soon as you have seen these
            self.seen = None
            self.soon()
        return out

    @staticmethod
    def ready(*what: Any) -> tuple[list[str], Names, bool]:
        names, all_ = files(*what)
        return names, Names(names), all_

    def read(self, *what: Any) -> None:
        self.wait = what

        async def go() -> None:
            names, found, all_ = await asyncio.to_thread(self.ready, *what)
            if self.wait != what:  # you went on to another folder
                return
            asked = self.asked is not None and not self.open
            new, self.wait = asked or self.lists.get(what, [None])[0] != names, None
            self.lists = {k: v for k, v in self.lists.items() if not k[1]} | {
                what: (names, found, all_)
            }  # the project stays, and the folder you are in
            if (
                new
                and self.start is not None
                and self.fresh == (self.start, what)
                and self.seen == (self.box.text, self.box.cursor_location)
            ):
                self.seen = None
                self.look(tab=asked)

        self.reads = self.app.call(go, what="files")

    def fill(self, rows: list[tuple[str, str, str]]) -> None:
        at = self.row[0] if self.open and self.at else None  # the one you went to stays
        self.display = bool(rows or self.part)
        self.styles.max_height = max(
            3, min(11, self.box.region.y)
        )  # it stands above the box, in a short window with less room
        self.show(rows, next((i for i, r in enumerate(rows) if r[0] == at), 0))
        self.words = re.findall(r"[^\s/@:]+:?", self.word.lower())
        self.wide = max((cell_len(name) for _, name, what in rows if what), default=0)

    def line(self, row: tuple[str, str, str], chosen: bool, width: int) -> Text:
        _, name, what = row
        name = cut(unicodedata.normalize("NFC", name), width, end=True)
        out = Text(name, "reverse" if chosen else "")
        for a, b in marks(name, self.words):
            out.stylize("bold yellow", a, b)
        if what:
            out.append(" " * (self.wide + 2 - cell_len(name))).append(
                cut(what, max(1, width - self.wide - 2)), "dim"
            )
        return out

    def move(self, n: int) -> None:
        super().move(n)
        if not self.rows:
            keys: list[tuple[str, str]] = []
        elif self.kind in ("commands", "words") or self.kind == "show" and not self.folder:
            keys = [("tab", "complete"), ("enter", "run")] if self.runs else [("enter", "complete")]
        else:
            keys = (
                [("enter", "open")]
                if self.kind == "show"
                else [("tab", "open"), ("enter", "insert")]
                if self.folder
                else [("tab", "insert")]
            )
            keys += [("shift+tab", "absolute path")] * self.path
        keys += [("esc", "keep what you typed")] * bool(keys)
        title = "  ".join(
            [
                *(f"[b]{k}[/b] {what}" for k, what in keys),
                *[f"only the nearest {MOST:,} files were searched"] * self.part,
            ]
        )
        if title != self.title:
            self.title = self.border_title = title

    @property
    def runs(self) -> bool:
        """Whether Enter runs the chosen command. One that only resembles what you typed is just completed: /start is not /restart.
        So is one that needs more words, a skill your task, an MCP server the name of a prompt, and most prompts their arguments, unless you typed all of it."""
        name, word, words = self.row[1], self.word.lstrip("/"), self.app.words()
        if self.kind not in ("commands", "words") or name[1:] in words and self.kind == "commands":
            return self.kind == "show"
        if self.kind == "words" and word == name:  # typed in full
            return True
        takes = words[self.box.text.split()[0][1:]][name]["takes"] if self.kind == "words" else ""
        return takes[:1] in ("", "[") and bool(
            re.search(rf"(?<![^\W_]){re.escape(word.lower())}", name.lower())
        )

    @property
    def path(self) -> bool:
        """Whether a file is chosen, and not an agent or a tile."""
        return self.kind in ("files", "show") and not self.row[2]

    @property
    def folder(self) -> bool:
        return self.path and self.row[1].endswith("/")

    def key(self, k: str) -> bool:
        """What a key does while the list is open. False if it is a key like any other."""
        self.look()  # what you typed just before may not have been noticed yet
        if not self.open:
            return False
        if k in ("up", "down"):
            self.move(-1 if k == "up" else 1)
        elif k == "escape":
            self.shut(quiet=True)
        elif self.folder and (k == "tab" or k == "enter" and self.kind == "show"):
            self.put(
                ('@"' if self.kind == "files" and re.search(r"\s", self.row[1]) else self.lead) + self.row[1]
            )
        elif k in ("tab", "enter"):
            run = self.runs
            self.take()
            if self.kind in ("commands", "words", "show") and k == "enter" and run:
                self.box.submit(later=False)
        elif k == "shift+tab" and self.path:
            self.take(absolute=True)
        else:
            return False
        return True

    @property
    def place(self) -> tuple[int, int]:
        """The location in the message box where the word begins, or of a path with spaces all that you typed of it."""
        row, column = self.box.cursor_location
        line = self.box.document.get_line(row)[:column]
        n = len(self.box.get_text_range((0, 0), (row, column))) - self.start  # ty: ignore[unsupported-operator]
        if self.kind == "files" and self.path and not self.lead:
            for name in (self.row[1], self.row[1].replace(" ", "\\ ")):
                n = next(
                    (
                        i
                        for i in range(min(len(name), column), n, -1)
                        if line[-i:].lower() == name[:i].lower() and not re.search(r"[\w./~\\-]$", line[:-i])
                    ),
                    n,
                )
        return row, column - n

    def put(self, text: str) -> None:
        self.box.move_cursor(
            self.box.replace(
                text, self.place, self.box.cursor_location, maintain_selection_offset=False
            ).end_location
        )

    def take(self, absolute: bool = False) -> None:
        """Put the chosen one into the message, with a space behind it. In quotes that you opened there is none, and you close them."""
        value, name, _ = self.row
        row, column = self.place
        opened = self.path and self.box.document.get_line(row)[:column][-1:] in ('"', "'", "`")
        if absolute:
            name = os.path.abspath(os.path.join(self.here, os.path.expanduser(name))) + "/" * name.endswith(
                "/"
            )
        if self.path:
            value = name if self.kind == "show" else quoted(name, self.shell, opened)
        if self.kind == "show":
            self.put(value)
            self.box.given = self.box.text
            return self.shut()
        row, column = self.box.cursor_location
        after = self.box.document.get_line(row)[column:]
        rest = re.match(r"\S*", after)[0]
        if value.endswith(rest):  # you are inside of its name
            self.box.move_cursor((row, column + len(rest)))
            after = after[len(rest) :]
        self.put(value + " " * (not opened and bool(re.match(r"\w|$", after))))
        if after[:1] == " " and not opened:
            self.box.move_cursor_relative(columns=1)
        self.shut()

    def on_choices_chosen(self) -> None:
        self.take()


def quoted(path: str, shell: bool, opened: bool = False) -> str:
    """One word, for a shell with quotes around all that it would read, if there are none yet; ~/ means nothing inside of them."""
    path = "./" * (shell and path[0] == "-") + path  # it is no option
    home = "~/" * path.startswith("~/")
    return (
        home + shlex.quote(path[len(home) :])
        if not opened and re.search(r"[^\w@%+=:,./-]" if shell else r"\s", path)
        else path
    )
