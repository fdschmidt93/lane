"""Which conversations a project has. Each keeps the folder in .lane/s that it began in, `2027-01-02-fix-login`, and conversations.json
says what the one in a folder is called now, and whether it is listed. Only this module reads and writes that file."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import itertools
import json
import os
import re
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, TypedDict

from .box import open_own

FILE = "conversations.json"
FORMAT = 1  # of all that is in .lane/s. Who changes it writes a script that ports what is there


class NewerError(RuntimeError):
    """A later lane has written these conversations. This one would take away what it does not know."""


class Conversation(TypedDict):
    """What is written down of one."""

    name: str  # only one of those that are listed has it
    agent_of: str | None  # the folder of the one that started it
    first: str  # what was said first
    used: float  # when the user did something in it last
    listed: bool
    deleted: bool  # by the user in an editor: only the history still has it


Folder = str  # its name in .lane/s


class Conversations:
    """Those of one project. Several lanes may run there: what you read is what is on disk, and who changes something holds the folder."""

    def __init__(self, there: Path) -> None:
        self.there = there
        self._read: tuple[object, dict[Folder, Conversation], Folder | None] | None = None
        self.damaged = False  # the file says nothing; it is set aside before another one takes its place

    def all(self) -> dict[Folder, Conversation]:
        """Every conversation on disk. One that the file does not know, as it was copied here or the file was lost, is not listed."""
        return self._now()[0]

    def last(self) -> Folder | None:
        """The one that was on the screen last, if it is still listed."""
        all_, last = self._now()
        return last if last in all_ and all_[last]["listed"] else None

    def find(self, name: str) -> Folder | None:
        """The folder of a conversation by its name, or by the folder itself. Of several with this name the listed one, else the one used last."""
        all_ = self.all()
        if name in all_:
            return name
        its = [f for f, c in all_.items() if c["name"] == name]
        return max(its, key=lambda f: (all_[f]["listed"], all_[f]["used"], f), default=None)

    def path(self, name: str) -> Path:
        """Where a conversation is, by its name or folder. If there is none, a place where nothing is."""
        return self.there / (self.find(name) or "none")

    def names(self) -> dict[Folder, str]:
        """What each is called: its name, or the folder if that means another one."""
        all_, its = self.all(), {}
        for f, c in sorted(all_.items(), key=lambda x: (x[1]["listed"], x[1]["used"], x[0])):
            its[c["name"]] = f  # as find() has it
        return {f: c["name"] if its[c["name"]] == f and c["name"] not in all_ else f for f, c in all_.items()}

    def make(self, name: str, agent_of: Folder | None = None, listed: bool = True) -> Folder:
        """A new folder for a conversation that begins today. If there is no room to write it down, the folder still says what it is."""
        for n in itertools.count(1):
            folder = f"{time.strftime('%Y-%m-%d')}-{name}{f'-{n}' * (n > 1)}"
            with contextlib.suppress(FileExistsError):
                (self.there / folder).mkdir()
                break
        with contextlib.suppress(OSError), self.change() as all_:
            all_[folder] = Conversation(
                name=name, agent_of=agent_of, first="", used=time.time(), listed=listed, deleted=False
            )
        return folder

    def note(self, folder: Folder, **fields: Any) -> None:
        """Write down something else of a conversation."""
        if folder not in self.all():  # or the whole project was moved
            raise FileNotFoundError(errno.ENOENT, "the conversation is gone", folder)
        if any(self.all()[folder].get(k) != v for k, v in fields.items()):
            with self.change() as all_:
                all_[folder] = Conversation(**{**all_[folder], **fields})

    def show(self, folder: Folder | None) -> None:
        """This one is on the screen now."""
        if folder != self._now()[1]:
            with self.change(folder):
                pass

    @contextlib.contextmanager
    def change(self, last: Folder | None = None) -> Generator[dict[Folder, Conversation]]:
        """Change several at once: all of it is written, or nothing."""
        held = os.open(self.there, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            self._read = None
            all_, before = self._now()
            yield all_
            self._write(all_, last or before)
        finally:
            self._read = None
            os.close(held)

    def _now(self) -> tuple[dict[Folder, Conversation], Folder | None]:
        stamp = tuple(self._stamp(p) for p in (self.there / FILE, self.there))
        if not self._read or self._read[0] != stamp:
            self._read = (stamp, *self._load())
        return self._read[1], self._read[2]

    @staticmethod
    def _stamp(path: Path) -> tuple[int, ...]:
        with contextlib.suppress(OSError):
            s = os.stat(path, follow_symlinks=False)
            return s.st_ino, s.st_mtime_ns, s.st_size
        return ()

    def _load(self) -> tuple[dict[Folder, Conversation], Folder | None]:
        kept, self.damaged = {}, False
        try:
            with open_own(self.there / FILE, "r") as f:
                kept = json.load(f)
        except (ValueError, RecursionError):
            self.damaged = True
        except OSError as e:
            self.damaged = e.errno in (None, errno.ELOOP, errno.EISDIR)  # a link, or no file at all
            if not self.damaged and e.errno != errno.ENOENT:
                raise
        if not isinstance(kept, dict):
            kept, self.damaged = {}, True
        if isinstance(n := kept.get("format"), int) and n > FORMAT:
            raise NewerError(
                f"a newer lane has written the conversations in {self.there} (format {n}, this one knows {FORMAT}). Nothing was changed. `uv tool upgrade lane` updates it"
            )
        known = kept.get("conversations")
        known = known if isinstance(known, dict) else {}
        out: dict[Folder, Conversation] = {}
        with contextlib.suppress(FileNotFoundError), os.scandir(self.there) as entries:
            # an agent could have written the file: only what is a folder here counts
            for e in sorted(entries, key=lambda e: e.name):
                if re.fullmatch(r"[\w-]+", e.name) and e.is_dir(follow_symlinks=False):
                    out[e.name] = self._whole(e.name, known.get(e.name))
        last = kept.get("last")
        return out, last if isinstance(last, str) else None

    @staticmethod
    def _whole(folder: Folder, x: Any) -> Conversation:
        """What the file says of a folder, as far as it makes sense."""
        x = x if isinstance(x, dict) else {}
        name, of, used = x.get("name"), x.get("agent_of"), x.get("used")
        return Conversation(
            name=name
            if isinstance(name, str) and re.fullmatch(r"[\w-]+", name)
            else re.sub(r"\A\d{4}-\d\d-\d\d-(?=.)", "", folder),
            agent_of=of if isinstance(of, str) else None,
            first=str(x.get("first") or ""),
            used=float(used) if isinstance(used, (int, float)) else 0.0,
            listed=x.get("listed") is True,
            deleted=x.get("deleted") is True,
        )

    def _write(self, all_: dict[Folder, Conversation], last: Folder | None) -> None:
        """A line for each, so that it can be read and searched. What was there stays until all of the new one is on disk."""
        rows = ",\n".join(f"  {json.dumps(f)}: {json.dumps(c, ensure_ascii=False)}" for f, c in all_.items())
        text = f'{{"format": {FORMAT}, "last": {json.dumps(last)}, "conversations": {{\n{rows}\n}}}}\n'
        new = self.there / f"{FILE}.new"
        with open_own(new, "w", Path(os.path.realpath(self.there))) as f:
            f.write(text)
        if self.damaged:
            os.replace(self.there / FILE, self.there / f"{FILE}.damaged")
        os.replace(new, self.there / FILE)
