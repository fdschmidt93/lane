"""JSON lines over a stream. Both ends are plain dicts with an "op"."""
import json
import threading


def valid(x):
    """`x` as other languages can read it: Python also writes and reads NaN and Infinity, which are no JSON."""
    text = json.dumps(x)
    return json.loads(text, parse_constant=str) if "NaN" in text or "Infinity" in text else x


class Wire:
    """Thread-safe sender; `read()` yields messages until the other side goes away."""

    def __init__(self, reader, writer):
        self.reader, self.writer, self.lock = reader, writer, threading.Lock()

    def send(self, op, **kw):
        data = (json.dumps({"op": op, **kw}, ensure_ascii=False, default=repr) + "\n").encode("utf-8", "replace")
        with self.lock:
            try:
                self.writer.write(data)
                self.writer.flush()
            except (OSError, ValueError):
                return False
        return True

    def read(self):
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
