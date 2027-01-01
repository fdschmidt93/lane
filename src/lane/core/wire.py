"""JSON lines over a stream. Both ends are plain dicts with an "op"."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from typing import IO, Any

Request = dict[str, Any]  # a line between the processes of lane: {"op": ..., ...}, see docs/internals.md
SessionInfo = dict[str, Any]  # an agent as the supervisor describes it to the interfaces: Session.public()
BlockInfo = dict[str, Any]  # one thing on the screen: {"id", "kind", ...}
ChatMessage = dict[str, Any]  # of a conversation: {"role", "content", ...}
ModelInfo = dict[str, Any]  # an entry of the registry: {"provider", "id", ...}


def valid(x: dict[str, Any]) -> dict[str, Any]:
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
