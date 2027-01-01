"""A conversation as it was at any time. Its files, messages.jsonl and blocks.jsonl, only ever get lines appended: read up to
some line, they are what it was then. A line {"reset": […]} says what is left of what came before, by going back or shortening."""

from __future__ import annotations

import json
import re
from collections.abc import Container, Iterable, Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from .wire import BlockInfo, ChatMessage, LogRow, without

RUNS = "[no result yet: {!r} is still running this]"  # in a copy, for a call of the conversation that it was made from
# states of a message of the user that the agent has not in its conversation
UNREAD = (
    "queued",
    "later",
    "withdrawn",
)


def called(folder: Path) -> str:
    """The name of the conversation in this folder: that of the folder, or if the user has given it another one, what is in the file beside it."""
    with suppress(OSError, ValueError):
        return folder.with_name(f"{folder.name}.name").read_text(encoding="utf-8")
    return folder.name


def folder(there: Path, name: str) -> Path:
    """Where the conversation of this name is in `there`, the folder of all. It stays in the one in which it began. If there is none, where one would be made."""
    d, n = there / name, 2
    if d.is_dir() and called(d) == name:
        return d
    for f in there.glob("*.name"):
        if f.with_suffix("").is_dir() and called(f.with_suffix("")) == name:
            return f.with_suffix("")
    while d.exists():  # that one has another name by now
        d, n = there / f"{name}-{n}", n + 1
    return d


def rows(lines: Iterable[bytes | str]) -> Iterator[Any]:
    """The dicts of a file; damaged lines are skipped."""
    for line in lines:
        try:
            x = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(x, dict):
            yield x


def read(path: Path | str) -> Iterator[Any]:
    """The same of a file by its name; nothing if it is not there yet."""
    with suppress(FileNotFoundError), open(path, encoding="utf-8", errors="replace") as f:
        yield from rows(f)


def messages(rows: Iterable[Any]) -> list[ChatMessage]:
    """The conversation as its process has it: what a message brought of what was on its way, `read`, is only in the file."""
    out: list[ChatMessage] = []
    for m in rows:
        if isinstance(m.get("reset"), list):
            out = list(m["reset"])
        elif "role" in m:  # else it says which model was chosen
            out.append(without(m, "read"))
    return out


def blocks(rows: Iterable[LogRow]) -> tuple[dict[str, BlockInfo], dict[str, BlockInfo]]:
    """({id: block} of what is on the screen, the same of all there ever was). A later row with the same id replaces fields."""
    shown: dict[str, Any] = {}
    every: dict[str, Any] = {}
    for b in rows:
        id = b.get("id")
        if isinstance(b.get("reset"), list):
            shown = {i: every[i] for i in b["reset"] if isinstance(i, str) and i in every}
        elif isinstance(id, str):
            new = {**every.get(id, {}), **b}
            if id in shown or id not in every:
                shown[id] = new
            every[id] = new
    return begun(shown), begun(every)


def heard(sender: str, text: str, question: bool | None = False) -> str:
    """A message of another agent, as an agent reads it."""
    how = (
        f"question from {sender}, answer with me.agents[{sender!r}].tell(…)"
        if question
        else f"message from {sender}"
    )
    return f"[{how}]\n{text}"


def begun(blocks: Mapping[str, BlockInfo]) -> dict[str, BlockInfo]:
    """The same in the order in which they began, which is that of `nr`. In the file they are in that in which they ended, and a call ends after
    what it shows."""
    return dict(sorted(blocks.items(), key=lambda x: x[1].get("nr") or []))


NAMED = "[You are now {new}, as the user has given you another name]"
LOST = "[ended with the old one: "  # what a new process says of the jobs of the one before


def name_in(messages: Iterable[ChatMessage]) -> str | None:
    """The name by which the agent of a conversation knows itself: what the last of its messages that speaks of it says, or None."""
    said = "\n".join(str(m.get("content")) for m in messages)
    return (
        re.findall(
            r"(?:\bYou are|\[You are now) ([\w-]+), (?:an agent working in|a copy of|as the user has given)",
            said,
        )
        or [None]
    )[-1]


def since(every: Mapping[str, BlockInfo], kept: Container[str]) -> tuple[float | None, float | None]:
    """(when the last message of these blocks began, when what came after them did, also if that was cut before); None if there is none."""
    # others may have a time of their own
    said = [(id, b.get("time")) for id, b in every.items() if b.get("kind") in ("user", "text")]
    last = max((n for n, (id, _) in enumerate(said) if id in kept), default=-1)
    time = lambda rows: next((t for _, t in rows if isinstance(t, (int, float))), None)
    return time(said[: last + 1][::-1]), time(said[last + 1 :])


def upto(
    said: list[LogRow], shown: list[LogRow], at: str | None = None
) -> tuple[list[LogRow], list[LogRow], str]:
    """(rows of messages.jsonl, rows of blocks.jsonl, text) as far as they went at block `at`, or all: before a message of the
    user, whose text comes back; after an answer and the calls it made."""
    every = blocks(shown)[1]
    if at is not None and at not in every:
        raise LookupError("this message is not on disk yet")
    b, n, k, ids = every.get(at, {}), len(said), len(shown), [at]
    if at and b.get("state") not in UNREAD:
        n = _message(said, b)
        if b["kind"] == "user":
            ids = said[n].get("blocks") or ids  # several messages of the user may have come as one
            k = next(i for i, x in enumerate(shown) if x.get("id") in ids and x.get("state") not in UNREAD)
        else:
            calls = said[n].get("tool_calls")
            n = n + 1
            k = next(i for i, x in enumerate(shown) if x.get("id") == at) + 1
            for i in range(n, len(said)):
                if said[i].get("role") == "tool":
                    n = i + 1
                elif "role" in said[i]:  # a call may have shortened the conversation or chosen a model
                    break
            while calls and k < len(shown) and not _next(shown[k]):
                k += 1
    mine = ids if b.get("kind") == "user" else ()
    left = [
        i
        for i, x in blocks(shown[:k])[0].items()
        if i not in mine and x.get("state") not in ("queued", "later")
    ]
    return (
        said[:n],
        [*shown[:k], {"reset": left}],
        "\n".join(str(every[i].get("text", "")) for i in mine if i in every),
    )


def _next(row: LogRow) -> bool:
    """Does the next step begin with this row?"""
    return (
        "reset" in row
        or row.get("kind") in ("text", "event")
        or row.get("kind") == "user"
        and row.get("state") not in UNREAD
    )


def _message(said: list[LogRow], b: BlockInfo) -> int:
    """Where the message of a block is."""
    if (n := next((n for n, m in enumerate(said) if b["id"] in (m.get("blocks") or ())), None)) is not None:
        return n
    raise LookupError("this message cannot be found in the conversation")
