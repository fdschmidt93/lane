"""JSON lines over a stream. Both ends are plain dicts with an "op"."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from typing import IO, Any, Literal, TypedDict, TypeVar

Request = dict[str, Any]  # a line between the processes of lane: {"op": ..., ...}, see docs/internals.md
LogRow = Mapping[
    str, Any
]  # a line of messages.jsonl or blocks.jsonl: a message or a block, or what docs/internals.md says of the others
T = TypeVar("T")
ModelInfo = dict[str, Any]  # an entry of the registry: {"provider", "id", ...}


class Handed(TypedDict):
    """How an agent stands when lane starts again, for the lane that takes it over: Supervisor.restart_all()."""

    old: float  # dollars, before the first of these lanes was started
    status: str
    goes_on: bool  # else it sleeps, as after any start
    busy: bool
    stopped: str | bool
    halt: bool
    made: dict[str, list[str]]  # see Session.made
    jobs: list[dict[str, Any]]


class SessionInfo(TypedDict, total=False):
    """An agent as the supervisor describes it to the interfaces: Session.public()."""

    name: str
    status: str
    parent: str | None
    task: str
    root: str
    folder: str  # in .lane/s, for good
    model: str | None
    alone: bool  # no other provider has this model
    thinking: str | None
    levels: list[str]
    change: dict[str, Any] | None  # what another model or level costs with the next turn
    usage: dict[str, Any]
    earlier: dict[str, Any]
    screens: int
    context: int
    hit: float | None
    window: int | None
    input: list[str]
    python: str
    jobs: list[dict[str, Any]]
    ended: list[dict[str, Any]]
    timers: int
    heard: int
    rests: bool
    since: float
    unread: list[BlockInfo]
    ids: str
    was: list[str]
    tags: list[str]
    report: str
    cut: bool  # it failed only because lane ended: a message goes on with it
    data: str | None  # only with `agents`, where the report is whole
    began: float | None
    done_at: float | None
    seen: float
    alive: bool
    variables: bool  # code has run in its process, which ends with it
    error: str  # these two if its turn has failed
    trouble: str | None


class ToolCall(TypedDict, total=False):
    """A call in a message of the model."""

    id: str
    name: str
    arguments: str  # JSON, as the model wrote it


class ChatMessage(TypedDict, total=False):
    """A message of a conversation, as it is kept. Each module of providers/ makes of it what its API takes."""

    role: str
    content: str
    images: list[Any]  # paths; for a provider {"mime", "data"}, see Supervisor._with_pictures()
    noted: str  # of a digest: the notes in it, as the model wrote them
    thinking: str | None  # of a message of the user: the level from here on
    said: bool | str  # whether it is of the user, or which part of it
    blocks: list[str]  # what the user sees of it
    reasoning_content: str
    tool_calls: list[ToolCall]
    native: dict[str, Any]  # what the same API wants back as it was
    model: str
    tokens: int  # the length of the conversation up to here
    usage: dict[str, Any]
    tool_call_id: str
    name: str
    read: dict[str, str | None]


class BlockInfo(TypedDict, total=False):
    """One thing on the screen, or what is new in it. docs/internals.md says under "Blocks" what each kind has."""

    id: str
    kind: str
    time: float
    nr: list[int]
    session: str
    state: str
    text: str
    md: str
    title: str
    name: str
    # user, text, tool, agent, notice
    by: str
    sender: str
    window: str | None
    reasoning: str
    final: bool
    usage: dict[str, Any]
    note: str | None  # why it waits to try again, and until when
    again: float | None
    tool: str
    args: dict[str, Any]
    output: str
    seconds: float
    took: dict[str, Any]
    quiet: bool | None
    job: str
    task: str
    tags: list[str]
    count: int
    level: str | None
    context: int
    cut: bool
    trouble: str
    anew: bool
    unsaved: str | Literal[False]
    # what show() shows
    path: str
    code: str
    line: int
    diff: str
    columns: list[str]
    rows: list[list[Any]]
    total: int
    width: int
    height: int
    option: dict[str, Any]
    later: list[str]
    what: str
    url: str
    file: str
    far: list[str]
    lines: list[dict[str, Any]]
    x: str
    ends: list[str] | None
    all: str  # a file in tables/
    stamp: str
    # in the pane
    pane: str
    closed: bool
    asked: bool  # the user has asked for it, not the agent
    passing: bool  # only as long as a window shows it
    stand: dict[str, Any]
    follows: str
    of: dict[str, Any] | None
    end: bool
    last: int
    damaged: int
    without: str
    asof: float


def without(m: ChatMessage, *fields: str) -> ChatMessage:
    """The message, but for these fields."""
    rest: Any = {k: v for k, v in m.items() if k not in fields}
    return rest


def valid(x: T) -> T:  # noqa: UP047 (sessions run on 3.10)
    """`x` as other languages can read it: Python also writes and reads NaN and Infinity, which are no JSON."""
    text = json.dumps(x)
    return json.loads(text, parse_constant=str) if "NaN" in text or "Infinity" in text else x


def arguments(text: str | None) -> dict[str, Any]:
    """What a call gives its tool; ValueError if that is no JSON object. Some models write a line break in it as it is."""
    args = json.loads(text or "{}", strict=False)
    if not isinstance(args, dict):
        raise ValueError(f"expected an object, got {type(args).__name__}")
    return args


class Wire:
    """Thread-safe sender; `read()` yields messages until the other side goes away."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        self.reader, self.writer, self.lock = reader, writer, threading.Lock()

    def send(self, op: str, **kw: object) -> bool:
        data = (json.dumps({"op": op, **kw}, ensure_ascii=False, default=repr) + "\n").encode(
            "utf-8", "replace"
        )
        with self.lock:
            try:
                self.writer.write(data)
                self.writer.flush()
            except (OSError, ValueError):
                return False
        return True

    def read(self) -> Iterator[Request]:
        while True:
            try:
                line = self.reader.readline()
            except (OSError, ValueError):
                return
            if not line:
                return
            try:
                yield json.loads(line)
            except ValueError:
                continue
