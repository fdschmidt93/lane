"""Files and values as rows, and as tables for show()."""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import importlib
import io
import itertools
import json
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

MOST = 10_000  # rows that the screen gets
WIDE = 200  # columns; where each row has other keys, as in {query: {document: score}}, all of them would be a cell for each pair
LONG = 2000  # characters of one cell
FEW = 50  # rows in the block itself, which goes through the process that all agents share, and in the log of the agent
Table = dict[str, Any]  # {"columns": names, "rows": lists of cells, "total": how many rows there are, …}


END: Any = object()  # after the last one


class Half(ValueError):
    """There is nothing in a file yet, or only half of what is being written."""


def table(value: Any, most: int = MOST) -> Table | None:
    """{columns, rows, total} of a DataFrame, an array, a list of dicts, tuples or dataclasses, or a dict. None: it is no table."""
    try:
        got = _frame(value, most) or _records(value, most)
        if not got or not got[0]:
            return None
        columns, rows = _narrow(*got[:2])
        if got[3:]:
            rows = ([None if isinstance(x, float) and x != x else x for x in r] for r in rows)
        return {
            "columns": [str(c) for c in columns],
            "rows": [[cell(x) for x in r] for r in rows],
            "total": got[2],
        }
    except (AttributeError, TypeError, ValueError):  # it only looked like one
        return None


def _narrow(
    columns: Sequence[Any], rows: Iterable[Iterable[Any]]
) -> tuple[Sequence[Any], Iterable[Iterable[Any]]]:
    """At most WIDE columns, and one that says how many more there are."""
    if len(columns) <= WIDE:
        return columns, rows
    return [*columns[:WIDE], f"… {len(columns) - WIDE:,} more columns"], (
        [*itertools.islice(r, WIDE), None] for r in rows
    )


def no_number(x: object) -> bool:
    """Is it how nan and infinite are written?"""
    return isinstance(x, str) and x.lower() in ("nan", "inf", "-inf", "infinity", "-infinity")


def counted(x: object) -> str:
    """For sorting: checkpoint-500 comes before checkpoint-1000."""
    return re.sub(r"\d+", lambda m: m[0].zfill(20), str(x))


FILES = (".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".parquet")
LOGS = (".log", ".out", ".txt")
LARGEST = 300_000_000  # bytes of a JSON file: it can only be read as a whole, which takes about eight times as much memory


def read(path: Path) -> tuple[Table | None, str]:
    """The same of a file, with how many lines are "damaged", if any, and what in it that is: "" or "#results". None: it holds no table.
    Of lines only those are read that are shown; the others are counted."""
    kind = path.suffix.lower()
    if kind in (".json", ".parquet"):
        value, what = whole(path)
        return table(value), what
    with Lines(path) as f:
        some = _values(f, bad := []) if kind not in (".csv", ".tsv") else _records_of(f, kind)
        rows = list(itertools.islice(some, MOST + (kind in (".csv", ".tsv"))))
        if kind not in (".csv", ".tsv"):
            t, more = table(rows), sum(1 for x in f if x.strip()) if len(rows) == MOST else 0
            t = t and t | ({"damaged": len(bad)} if bad else {})
        elif rows:
            width = max(map(len, rows))
            rows = [r + [""] * (width - len(r)) for r in rows]
            columns, rows = _narrow(rows[0], rows[1:])
            t = {
                "columns": columns,
                "rows": [
                    [cell(x) for x in r] for r in zip(*map(_numbers, zip(*rows, strict=True)), strict=True)
                ],
            }
            more = sum(1 for _ in some)
        else:
            t = None
        if not t:
            raise Half("there is no table in it yet")
        return {**t, "total": len(t["rows"]) + more}, ""  # ty: ignore[invalid-argument-type]


def rows(
    source: Any, root: Path | str = ".", notes: dict[str, Any] | None = None, place: Place | None = None
) -> Iterator[dict[str, Any]]:
    """The dicts of a file, a DataFrame, a list of dicts, tuples or numbers, or {column: values}, one after the other. notes gets how many lines are
    "damaged" and "what" in the file it is, if there is something to say. Of a file of lines come only those from `place` on, which goes along."""
    notes = {} if notes is None else notes
    if isinstance(source, (str, Path)):
        path = Path(root) / Path(source).expanduser()
        if path.suffix.lower() in (".json", ".parquet"):
            value, what = whole(path)
            notes["what"] = what
            yield from rows(value)
            return
        yield from _rows_from(path, place or Place(), notes)
        return
    if hasattr(source, "__next__"):
        yield from map(_flat, source)
        return
    if (
        isinstance(source, dict)
        and source
        and all(isinstance(v, (list, tuple, range)) or getattr(v, "ndim", 0) == 1 for v in source.values())
    ):
        yield from (dict(zip(source, r, strict=True)) for r in zip(*source.values(), strict=True))
        return
    first = source[0] if isinstance(source, (list, tuple)) and source else None
    if type(first) in (int, float) or getattr(source, "ndim", 0) == 1 and not hasattr(source, "to_frame"):
        yield from ({"value": x} for x in source)
        return
    # as ECharts has it: the first row is the head
    if (
        isinstance(first, (list, tuple))
        and not hasattr(first, "_fields")
        and all(isinstance(c, str) for c in first)
    ):
        yield from (dict(zip(first, r, strict=True)) for r in source[1:])
        return
    if isinstance(source, (list, tuple)) and source and all(isinstance(r, dict) for r in source):
        yield from map(_flat, source)
        return
    try:
        got = _frame(source, sys.maxsize, sys.maxsize) or _records(source, sys.maxsize)
    except (AttributeError, TypeError, ValueError):
        got = None
    if not got or not got[0]:
        raise ValueError("there is no table in it")
    names = [str(c) for c in got[0]]
    names = ["x", "value"] if names == ["1", "2"] else names  # pairs
    yield from (dict(zip(names, r, strict=True)) for r in got[1])


def _text(path: Path) -> io.TextIOWrapper:
    # Excel puts a mark before the first heading
    return open(path, errors="replace", newline="", encoding="utf-8-sig")


def damaged(t: Mapping[str, Any]) -> str:
    """What is said of a table or chart if it does not show all of its data as it is now, else ""."""
    n = t.get("damaged")
    lines = f"without {n} damaged line{'s' * (n > 1)}" if n else ""
    asof = t.get("asof")
    if isinstance(asof, float):  # else the interface has made words of it, in the zone of the user
        asof = time.strftime("%H:%M", time.localtime(asof))
    return "; ".join(filter(None, [lines, t.get("without"), asof and f"data of {asof}"]))


@dataclasses.dataclass
class Place:
    """Where the last row of a file of lines begins that was read, and what is before it: how many lines, the numbers of the damaged ones, and how this text
    begins and ends."""

    at: int = 0
    line: int = 0
    bad: list[int] = dataclasses.field(default_factory=list)
    ends: tuple[bytes, bytes] = b"", b""

    def _ends(self, path: Path) -> tuple[bytes, bytes]:
        with open(path, "rb") as f:
            first = f.read(min(self.at, 4096))
            f.seek(max(0, self.at - 4096))
            return first, f.read(min(self.at, 4096))

    def mark(self, path: Path) -> None:
        self.ends = self._ends(path)

    def holds(self, path: Path) -> bool:
        """Has the file only grown since mark()?"""
        return self._ends(path) == self.ends


class Lines:
    """The lines of a text file from a place on, `at` which byte the next one begins, and how many came."""

    def __init__(self, path: Path, at: int = 0, line: int = 0) -> None:
        self.path, f = path, open(path, "rb")
        # Excel puts a mark before the first heading
        self.at, self.line = at or 3 * (f.read(3) == b"\xef\xbb\xbf"), line
        f.seek(self.at)
        self.f = io.TextIOWrapper(f, "utf-8", "surrogateescape", newline="")

    def __enter__(self) -> Lines:
        return self

    def __exit__(self, *_: object) -> None:
        self.f.close()

    def __iter__(self) -> Lines:
        return self

    def __next__(self) -> str:
        x = next(self.f)
        self.line += 1
        if x.isascii():
            self.at += len(x)
            return x
        raw = x.encode("utf-8", "surrogateescape")
        self.at += len(raw)
        return raw.decode("utf-8", "replace")


def _rows_from(path: Path, place: Place, notes: dict[str, Any]) -> Iterator[dict[str, Any]]:
    kind, bad = path.suffix.lower(), [*place.bad]
    with Lines(path) as top:
        head = next(_records_of(top, kind), []) if kind in (".csv", ".tsv") else None
        begin = top.at if head else 0
    with Lines(path, max(place.at, begin), place.line) as f:
        some = _values(f, bad) if head is None else _records_of(f, kind)
        while (now := (f.at, f.line, len(bad))) and (x := next(some, END)) is not END:
            if isinstance(x, dict if head is None else list):
                place.at, place.line, place.bad = *now[:2], bad[: now[2]]
                yield (
                    _flat(x)
                    if isinstance(x, dict)
                    else {k: _number(v) for k, v in zip(head or (), x, strict=False)}
                )
    notes["damaged"] = notes.get("damaged", 0) + len(bad)


def _values(f: Lines, bad: list[int]) -> Iterator[Any]:
    """The values of JSON lines. Of those that are none, as when a run was killed while it wrote, the numbers go to `bad`. A last line without an end
    is still being written."""
    for x in f:
        if x.strip():
            try:
                yield json.loads(x)
            except ValueError:
                if x.endswith("\n"):
                    bad.append(f.line)
                if len(bad) == 20 > f.line - 20:
                    raise ValueError(
                        f"these are no JSON lines, such as line {f.line}: {x.strip()[:80]}"
                    ) from None


def _records_of(f: Lines, kind: str) -> Iterator[list[str]]:
    csv.field_size_limit(1 << 30)  # what a model wrote may be long
    with Lines(f.path) as top:
        first = next(top, "")
    sep = "\t" if kind == ".tsv" else ","
    spaced = {x[:1] for x in first.split(sep)[1:]} == {" "}  # "step, loss"
    return (r for r in csv.reader(f, delimiter=sep, skipinitialspace=spaced) if r)


def whole(path: Path) -> tuple[Any, str]:
    """(value, what in the file it is) of a file that can only be read as a whole."""
    if path.suffix.lower() == ".parquet":
        return _parquet(path), ""
    if path.stat().st_size > LARGEST:
        raise ValueError(
            f"{path.name} has {path.stat().st_size / 1e6:,.0f} MB; only as JSON lines or CSV can a file of this size be shown in part"
        )
    try:
        with _text(path) as f:
            value = json.load(f)
    except ValueError as e:
        raise Half(f"it is no whole JSON: {e}") from None
    lists = (
        [k for k, v in value.items() if isinstance(v, list) and _records(v)]
        if isinstance(value, dict)
        else []
    )
    # {"when": …, "results": […]}
    return (value[lists[0]], f"#{lists[0]}") if len(lists) == 1 else (value, "")


def save(t: Table, out: Path) -> Table:
    """Write the rows for the interface, which reads them itself. Returns what a block says of the table: few rows, and where all are."""
    few = {**t, "rows": t["rows"][:FEW], "md": markdown(t)}
    return few | aside(t["rows"], out) if len(t["rows"]) > FEW else few


def aside(value: Any, out: Path) -> dict[str, str]:
    """Put it into a file of its own, which only the interface reads: what a block says of that."""
    out.parent.mkdir(exist_ok=True)
    part = out.with_suffix(f".{threading.get_ident()}.part")  # several jobs may show it at once
    part.write_text(text := json.dumps(value))
    part.replace(out)  # nobody sees half of it
    return {"all": out.name, "stamp": hashlib.sha256(text.encode(errors="replace")).hexdigest()[:16]}


def _parquet(path: Path) -> Any:
    for name in ("polars", "pandas"):
        try:
            return importlib.import_module(name).read_parquet(path)
        except ImportError:
            pass
        except Exception as e:  # each package has its own
            raise Half(str(e)) from None
    raise ValueError("a Parquet file needs polars or pandas in this Python")


MARKS = re.compile(r"[\\`*\[<&~|]|(?<![^\W_])_|_(?![^\W_])")  # an _ within a word, as in eval_loss, is none


def literal(x: float | str) -> str:
    """A text that Markdown shows as it is, in one line."""
    return MARKS.sub(r"\\\g<0>", str(x)).replace("\n", " ")


def markdown(t: Table, most: int = FEW) -> str:
    """For those who cannot draw it themselves."""
    line = lambda cells: "| " + " | ".join("" if x is None else literal(x) for x in cells) + " |"
    more = t["total"] - min(most, len(t["rows"]))
    return "\n".join([line(t["columns"]), "|" + "---|" * len(t["columns"]), *map(line, t["rows"][:most])]) + (
        f"\n\n… {more:,} more rows" if more else ""
    )


def plain(t: Table) -> str:
    """For the agent: as short as it gets."""
    out = io.StringIO()
    rows = t["rows"][:FEW]
    csv.writer(out, lineterminator="\n").writerows(
        [t["columns"], *(["" if x is None else x for x in r] for r in rows)]
    )
    more = t["total"] - len(rows)
    return (
        out.getvalue().rstrip("\n")
        + (f"\n… {more:,} more rows" if more else "")
        + (f"\n[{damaged(t)}]" if damaged(t) else "")
    )


def _frame(v: Any, most: int = MOST, wide: int = WIDE) -> tuple[Any, ...] | None:
    """pandas, polars, numpy and what can be turned into them, without importing any."""
    if isinstance(v, type):
        return None
    if hasattr(v, "to_frame"):  # a column or an index
        v = v.to_frame(index=False) if hasattr(type(v), "names") else v.to_frame()
    if hasattr(v, "to_pylist"):  # arrow
        return _records(v.to_pylist(), most)
    if getattr(v, "ndim", 0) == 2 and hasattr(v, "tolist"):
        return range(v.shape[1]), v[:most, :wide].tolist(), len(v)
    if not hasattr(v, "columns") or not hasattr(v, "head"):
        return None
    top = v.head(most)
    if not hasattr(v, "itertuples"):
        return v.columns, top.rows(), len(v)
    # such an index says nothing
    numbered = type(v.index).__name__ == "RangeIndex" and getattr(v.index, "name", None) is None
    names = [] if numbered else ["" if n is None else n for n in v.index.names]
    rows = top.itertuples(index=not numbered, name=None)
    if len(names) > 1:
        rows = ((*r[0], *r[1:]) for r in rows)
    # nan is what pandas has for a missing value
    return (
        [*names, *(" ".join(map(str, c)) if isinstance(c, tuple) else c for c in v.columns)],
        rows,
        len(v),
        True,
    )


def _records(v: Any, most: int = MOST) -> tuple[Any, ...] | None:
    if isinstance(v, dict) and v:
        if all(isinstance(x, dict) for x in v.values()):  # {"run 1": {…}, "run 2": {…}}
            return _records([{"": k, **x} for k, x in v.items()], most)
        return ("", "value"), list(v.items())[:most], len(v)
    if not isinstance(v, (list, tuple)) or not v or hasattr(v, "_fields"):
        return None
    top, total = v[:most], len(v)
    if all(dataclasses.is_dataclass(x) and not isinstance(x, type) for x in top):
        top = [{f.name: getattr(x, f.name) for f in dataclasses.fields(x)} for x in top]
    top = [_flat(x) if isinstance(x, dict) else x for x in top]
    if all(hasattr(x, "keys") for x in top):  # dicts, rows of sqlite3
        columns = list(dict.fromkeys(k for x in top for k in x.keys()))  # noqa: SIM118
        return columns, ((x[k] if k in x.keys() else None for k in columns) for x in top), total  # noqa: SIM118
    if all(isinstance(x, (list, tuple)) and len(x) == len(top[0]) for x in top):
        return getattr(top[0], "_fields", range(1, len(top[0]) + 1)), top, total
    return None


def _flat(d: Mapping[str, Any], before: str = "") -> dict[str, Any]:
    """{"metrics": {"acc": 1}} → {"metrics.acc": 1}"""
    out: dict[str, Any] = {}
    for k, x in d.items():
        out |= _flat(x, f"{before}{k}.") if isinstance(x, dict) and x else {f"{before}{k}": x}
    return out


def cell(x: Any) -> float | str | None:
    if type(x) is not float and hasattr(x, "item") and getattr(x, "ndim", 1) == 0:  # a number of numpy
        x = x.item()
    if x is None or type(x).__name__ in ("NAType", "NaTType"):  # these are what pandas has for it
        return None
    if type(x) in (int, float) and abs(x) < 1e300:
        return x
    x = str(x)
    return x if len(x) <= LONG else f"{x[:LONG]} … {len(x) - LONG:,} more characters"


NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+([eE][-+]?\d+)?|[eE][-+]\d+)?")


def _number(x: str) -> float | str:
    """A number if this is how one is written: not 007, a hash like 1234e5, or nan."""
    if not NUMBER.fullmatch(x):
        return x
    v = float(x) if set(x) & set(".eE") else int(x)
    return v if abs(v) < 1e300 else x


def _numbers(column: Sequence[str]) -> Sequence[float | str | None]:
    """A column of a CSV file: numbers if all in it are and none loses anything by it, as version 3.10 would."""
    given = [x for x in column if x and not no_number(x)]
    after = [x.partition(".")[2] for x in given if "e" not in x.lower()]
    if (
        not given
        or any(isinstance(_number(x), str) for x in given)
        or len({len(d) for d in after}) > 1
        and any(d.endswith("0") and d != "0" for d in after)
    ):
        return column
    return [_number(x) if x else None for x in column]


def answer(make: Callable[[], object]) -> None:
    """Print what make() gives, or why it fails, for _apart() in display.py."""
    try:
        print(json.dumps(make()))
    except (OSError, ValueError, MemoryError) as e:
        print(json.dumps({"error": str(e) or type(e).__name__, "half": isinstance(e, Half)}))


def _saved(path: Path, out: Path) -> Table:
    got, what = read(path)
    return {**save(got, out), "what": what} if got else {}


# reading a large file would hold up the interpreter of the agent, so this is a process of its own
if __name__ == "__main__":
    sys.path.pop(0)  # the folder of this file: its modules are none of the packages one may need here
    answer(lambda: _saved(Path(sys.argv[1]), Path(sys.argv[2])))
