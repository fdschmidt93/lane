"""Many requests to a vLLM server, with the answers in one file; run it again and it does only what is missing."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import http.client
import itertools
import json
import os
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import numpy as np

SCORE = ("queries", "documents")  # how the server calls them; older versions of vLLM: ("text_1", "text_2")
KINDS = {  # kind: (path, columns it writes, body of the request for a row, what to keep of the answer)
    "chat": (
        "/v1/chat/completions",
        ("reasoning", "answer", "finish"),
        lambda r: {"messages": r.get("messages") or [{"role": "user", "content": r["prompt"]}]},
        lambda a: _answer(a["choices"][0]),
    ),
    "score": (
        "/score",
        ("scores",),
        lambda r: {SCORE[0]: r["query"], SCORE[1]: r["documents"]},
        lambda a: {"scores": [x["score"] for x in sorted(a["data"], key=lambda x: x["index"])]},
    ),
    "embed": (
        "/v1/embeddings",
        ("embedding",),
        lambda r: {"input": r["text"], "encoding_format": "base64"},
        lambda a: {"embedding": a["data"][0]["embedding"]},
    ),
}


def _answer(choice: Mapping[str, Any]) -> dict[str, Any]:
    m = choice["message"]
    thought = m.get("reasoning") or m.get("reasoning_content")
    return {
        **({"reasoning": thought} if thought else {}),
        "answer": m.get("content"),
        "finish": choice.get("finish_reason"),
    }


def infer(
    rows: Iterable[Mapping[str, Any]] | str | Path,
    out: str,
    model: str,
    kind: str = "chat",
    url: str = "http://localhost:8000",
    *,
    at_once: int = 64,
    patience: float = 900,
    headers: Mapping[str, str] | None = None,
    **params: object,
) -> dict[str, Any]:
    """Ask the server for each row. A line of `out` is the row with "answer", "scores" or "embedding", or with "error". The lines are
    in the order in which the answers came, not in that of the rows: join by a column of yours, such as "id".

    chat: rows with "prompt" or "messages"; score: "query" and "documents"; embed: "text". params go to the server as they are, but of an
    answer only the text, the reasoning and why it ended are kept, and with n only the first: for more samples repeat the row.
    What `out` has already is not asked again; what failed is. Another model or other params are new questions, whose answers are added to
    the old ones: take another `out`. While the server cannot be reached, it waits `patience` seconds.

    # from here, through a tunnel that comes back when it breaks
    bg("while true; do kubectl port-forward pod/$1 8000:8000; sleep 1; done", pod, name="tunnel")
    run = bg(infer, rows, "runs/a.jsonl", "org/model", max_tokens=512, temperature=0)
    show("runs/a.jsonl", "answers")  # fills while it runs

    # on the pod, for long runs: the same, with the answers in GCS; fetch() brings them here meanwhile. Copy infer.py there; it needs gcloud
    #   python infer.py gs://bucket/a/rows.jsonl gs://bucket/a/out org/model --kind score --params '{"instruction": "..."}'
    run = bg(fetch, "gs://bucket/a/out", "runs/b.jsonl")
    """
    path, columns, body, keep = KINDS[kind]
    store = (Bucket if out.startswith("gs://") else File)(out)
    try:
        asked: list[tuple[Mapping[str, Any], str, dict[str, Any]]] = []
        seen: Counter[str] = Counter()
        for r in read(rows) if isinstance(rows, (str, Path)) else rows:
            if taken := r.keys() & {*columns, "error", "key"}:
                raise ValueError(
                    f"rename {', '.join(sorted(taken))} in your rows: infer() writes a column of this name"
                )
            b = {"model": model, **body(r), **params}
            key = hashlib.sha256(json.dumps([path, b], sort_keys=True).encode()).hexdigest()[:16]
            seen[key] += 1
            key += f"-{seen[key]}" if seen[key] > 1 else ""  # the same again: another sample
            if key not in store.done:
                asked.append((r, key, b))
        count, began, said = Counter(), time.monotonic(), time.monotonic()
        for r, key, answer in _each(asked, url, path, headers or {}, at_once, patience):
            if "error" not in answer:
                answer = keep(answer)
            count["failed" if "error" in answer else "new"] += 1
            store.add({**r, **answer, "key": key})
            if (
                count["failed"] >= 20 and not count["new"] and len(asked) == seen.total()
            ):  # none of them ever had an answer
                raise RuntimeError(f"the first {count['failed']} requests have all failed: {answer['error']}")
            if time.monotonic() - said > 30:
                n, said = count.total(), time.monotonic()
                print(
                    f"{n:,} of {len(asked):,}, {n / (said - began):.1f}/s, {count['failed']} failed",
                    flush=True,
                )
        result = {
            "rows": seen.total(),
            "new": count["new"],
            "failed": count["failed"],
            "seconds": round(time.monotonic() - began, 1),
            "out": out,
        }
        store.end(result)
        return result
    except Exception as e:
        store.end({"error": f"{type(e).__name__}: {e}"})
        raise
    finally:
        store.close()


def fetch(source: str, out: str, every: float = 30) -> dict[str, Any]:
    """Bring the answers that infer() puts into gs://... here into one file, until it has ended. Returns what infer() returned, or raises its error.

    Replaces `out`. Start it when infer() is running: before that it returns what the run before has left. It does not notice that a pod was killed.
    """
    b = Bucket(source, fresh=False)
    have: set[str] = set()
    lines: dict[str, dict[str, Any]] = {}
    while True:
        end = b.ended()  # first: then all parts are there
        new = [p for p in b.parts() if p not in have]
        if new or not have:
            lines |= {x["key"]: x for x in b.read(new)}  # a later answer takes the place of an error
            _write(out, lines.values())
            have.update(new)
        if end and "error" in end:
            raise RuntimeError(f"infer() has ended with {end['error']}")
        if end:
            return {**end, "out": out}
        time.sleep(every)


def read(path: str | Path) -> list[dict[str, Any]]:
    """The rows of a JSONL file, also from gs://. A last line that is only half there is left out."""
    if str(path).startswith("gs://"):
        return _parse(_gcs("cat", str(path)))
    return _parse(Path(path).read_text())


def vectors(lines: str | Path | Sequence[Mapping[str, Any]]) -> np.ndarray:
    """The embeddings of infer(kind="embed") as an array. Row i belongs to line i of the file, or of what you give of read(file); see infer()
    for their order. A line with an error has none, so that it raises."""
    lines = read(lines) if isinstance(lines, (str, Path)) else lines
    if bad := sum("error" in x for x in lines):
        raise ValueError(
            f"{bad} of {len(lines)} lines have an error and no embedding: give the others, [x for x in read(file) if 'error' not in x]"
        )
    import numpy as np

    return np.stack([np.frombuffer(base64.b64decode(x["embedding"]), "<f4") for x in lines])


# -- where the answers go ----------------------------------------------------------------------------------------------------------


class File:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.done: set[str] = set()
        with _alone(path) as old:
            _write(path, self.good(old))
            self.f = _alone(path)

    def good(self, old: Iterable[bytes]) -> Iterator[dict[str, Any]]:
        """The lines without the errors and the half line of a run that was killed; one after the other, as the file may be large."""
        for line in old:
            if not line.strip():
                continue
            try:
                x = json.loads(line)
            except ValueError:
                if line.endswith(b"\n"):
                    raise
                return
            if "error" not in x:
                self.done.add(x["key"])
                yield x

    def add(self, line: dict[str, Any]) -> None:
        self.f.write(json.dumps(line).encode() + b"\n")
        self.f.flush()

    def end(self, result: Mapping[str, Any]) -> None:
        pass

    def close(self) -> None:
        self.f.close()


class Bucket:
    """A folder in GCS, where no file can grow: a new part each minute."""

    EVERY = 60

    def __init__(self, url: str, fresh: bool = True) -> None:
        self.url, self.since = url.rstrip("/"), time.monotonic()
        self.new: list[dict[str, Any]] = []
        if fresh:
            _gcs("rm", f"{self.url}/done.json", ok=True)
            self.done = {x["key"] for x in self.read(self.parts()) if "error" not in x}

    def parts(self) -> list[str]:
        return sorted(_gcs("ls", f"{self.url}/part-*.jsonl", ok=True).splitlines())

    def read(self, parts: Sequence[str]) -> list[dict[str, Any]]:
        return _parse(_gcs("cat", *parts)) if parts else []

    def add(self, line: dict[str, Any]) -> None:
        self.new.append(line)
        if time.monotonic() - self.since > self.EVERY:
            self.close()

    def ended(self) -> dict[str, Any] | None:
        text = _gcs("cat", f"{self.url}/done.json", ok=True)
        return json.loads(text) if text else None

    def end(self, result: Mapping[str, Any]) -> None:
        self.close()
        _gcs("cp", "-", f"{self.url}/done.json", input=json.dumps(result))

    def close(self) -> None:
        if self.new:
            _gcs(
                "cp",
                "-",
                f"{self.url}/part-{time.time_ns()}.jsonl",
                input="".join(json.dumps(x) + "\n" for x in self.new),
            )
        self.new, self.since = [], time.monotonic()


def _gcs(*args: str, input: str | None = None, ok: bool = False) -> str:
    """gcloud storage ...; ok: that there is no such file is no error."""
    p = subprocess.run(["gcloud", "storage", *args], input=input, capture_output=True, text=True)
    if p.returncode and not (ok and "matched no objects" in p.stderr):  # "not found" is the bucket
        raise OSError(f"gcloud storage {args[0]}: {p.stderr.strip()[-500:]}")
    return "" if p.returncode else p.stdout


def _parse(text: str) -> list[dict[str, Any]]:
    lines = text.split("\n")
    out = [json.loads(x) for x in lines[:-1] if x.strip()]
    try:
        return [*out, json.loads(lines[-1])] if lines[-1].strip() else out
    except ValueError:
        return out


def _alone(path: str | Path) -> BinaryIO:
    """Open for one run only: another would go on writing into a file that has been replaced."""
    f = open(path, "ab+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise BlockingIOError(f"another run writes into {path}") from None
    f.seek(0)
    return f


def _write(path: str | Path, lines: Iterable[object]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as d:
        with open(f"{d}/new", "w") as f:
            f.writelines(json.dumps(x) + "\n" for x in lines)
        os.replace(f.name, path)


# -- the requests ------------------------------------------------------------------------------------------------------------------


def _each(
    asked: Sequence[tuple[Mapping[str, Any], str, dict[str, Any]]],
    url: str,
    path: str,
    headers: Mapping[str, str],
    at_once: int,
    patience: float,
) -> Iterator[tuple[Mapping[str, Any], str, dict[str, Any]]]:
    """(row, key, answer) as they come. When whoever reads this ends, each thread ends with the answer that it waits for."""
    todo, got, stop = iter(asked), queue.Queue(), threading.Event()
    lock = threading.Lock()

    def work() -> None:
        c = Connection(url, headers, patience, stop)
        while not stop.is_set():
            with lock:
                r, key, body = next(todo, (None, None, None))
            if body is None:
                return
            try:
                got.put((r, key, c.post(path, body)))
            except Exception as e:
                got.put(e)
                return

    for _ in range(min(at_once, len(asked))):
        threading.Thread(target=work, daemon=True).start()
    try:
        for _ in asked:
            x = got.get()
            if isinstance(x, Exception):
                raise x
            yield x
    finally:
        stop.set()


class Connection:
    """One connection that stays open, and is made anew when the tunnel or the server was away."""

    def __init__(self, url: str, headers: Mapping[str, str], patience: float, stop: threading.Event) -> None:
        self.at, self.patience, self.stop = urlsplit(url), patience, stop
        self.headers = {"Content-Type": "application/json", **headers}
        self.c: http.client.HTTPConnection | None = None

    def post(self, path: str, body: object) -> dict[str, Any]:
        """The answer, or {"error": …} if the server refuses this request or fails at it five times. While the server is away or has too
        much to do, the request is made again."""
        since, data, broke = None, json.dumps(body), 0
        for n in itertools.count():
            try:
                if not self.c:
                    kind = (
                        http.client.HTTPSConnection
                        if self.at.scheme == "https"
                        else http.client.HTTPConnection
                    )
                    self.c = kind(self.at.netloc, timeout=3600)
                self.c.request("POST", self.at.path.rstrip("/") + path, data, self.headers)
                r = self.c.getresponse()
                text = r.read().decode(errors="replace")
                if r.status == 200:
                    return json.loads(text)
                why = f"{r.status} {text[:1000]}"
                broke += r.status == 500
                if r.status < 500 and r.status not in (408, 429) or broke == 5:
                    return {"error": why}
            except (OSError, http.client.HTTPException, ValueError) as e:
                why, self.c = f"{type(e).__name__}: {e}", None
            since = since or time.monotonic()  # not from the start: an answer may take long
            if time.monotonic() - since > self.patience:
                raise ConnectionError(f"{self.at.geturl()} for {self.patience:.0f} s: {why}")
            self.stop.wait(min(30, 2 ** min(n, 5)) * random.uniform(0.2, 1))
            if self.stop.is_set():
                raise ConnectionError("stopped")


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("rows"), a.add_argument("out"), a.add_argument("model")
    a.add_argument("--kind", default="chat", choices=KINDS)
    a.add_argument("--url", default="http://localhost:8000")
    a.add_argument("--at-once", type=int, default=64)
    a.add_argument("--params", type=json.loads, default={}, help="JSON, such as '{\"max_tokens\": 512}'")
    a = a.parse_args()
    print(json.dumps(infer(a.rows, a.out, a.model, a.kind, a.url, at_once=a.at_once, **a.params)))
    sys.exit(0)
