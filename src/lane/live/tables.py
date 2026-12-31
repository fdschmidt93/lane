"""Values as tables and curves, for show()."""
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
from pathlib import Path

MOST = 10_000  # rows that the screen gets
WIDE = 200  # columns; where each row has other keys, as in {query: {document: score}}, all of them would be a cell for each pair
LONG = 2000  # characters of one cell
FEW = 50  # rows in the block itself, which goes through the process that all agents share, and in the log of the agent


class Half(ValueError):
    """There is nothing in a file yet, or only half of what is being written."""


def table(value, most=MOST):
    """{columns, rows, total} of a DataFrame, an array, a list of dicts, tuples or dataclasses, or a dict. None: it is no table."""
    try:
        got = _frame(value, most) or _records(value, most)
        if not got or not got[0]:
            return None
        columns, rows = _narrow(*got[:2])
        if got[3:]:
            rows = ([None if isinstance(x, float) and x != x else x for x in r] for r in rows)
        return {"columns": [str(c) for c in columns], "rows": [[_cell(x) for x in r] for r in rows], "total": got[2]}
    except (AttributeError, TypeError, ValueError):  # it only looked like one
        return None


def _narrow(columns, rows):
    """At most WIDE columns, and one that says how many more there are."""
    if len(columns) <= WIDE:
        return columns, rows
    return [*columns[:WIDE], f"… {len(columns) - WIDE:,} more columns"], ([*itertools.islice(r, WIDE), None] for r in rows)


LINES = 12  # curves in one picture; more cannot be told apart
POINTS = 400  # of all curves together, which is more than a terminal has columns


def curves(value, y, x=None, by=None):
    """{lines, more, x, ends, md} of the columns y over x: by default "step" if there is one, else the number of the row. by: a line for each value
    of this column. value: what can be a table, or an iterator of dicts, of which only what is drawn is kept."""
    if not hasattr(value, "__next__"):
        value = _dicts(value, [*([y] if isinstance(y, str) else y), x or "step", by])
    ys, seen, lines, broke = [y] if isinstance(y, str) else list(y), {}, {}, {}  # broke: {line: where it is no number any more}
    for n, row in enumerate(value, 1):
        if x is None and not lines and "step" in row:
            x = "step"
        seen.update(row)
        at = _cell(row.get(x)) if x else n
        if at in (None, "", "nan") or at in INFINITE:
            continue
        for k in ys:
            v = _cell(row.get(k))
            name = " ".join([str(row.get(by))] * bool(by) + [k] * (not by or len(ys) > 1))
            line = lines.get(name, [])
            if type(v) in (int, float):
                lines[name] = line
                line.append((at, v))
                broke.pop(name, None)
                if len(line) >= 40 * POINTS:
                    line[:] = _thin(line, 20 * POINTS)
            elif str(row.get(k)).lower() in ("nan", *INFINITE):
                broke.setdefault(name, at)
                lines[name] = line
    if not seen:
        raise Half("it is empty")
    later, drawn = [k for k in ys if k not in seen], any(lines.values())
    if missing := [k for k in (x, by, *(() if drawn else later)) if k and k not in seen]:
        raise ValueError(f"there is no column {missing[0]!r}, but {', '.join(map(str, seen))}")
    if not drawn:
        raise ValueError(f"there are no numbers in {', '.join(ys)}")
    names = None
    if any(isinstance(at, str) for line in lines.values() for at, _ in line):  # dates and names have no distance: one after the other
        order = {at: i for i, at in enumerate(sorted({at for line in lines.values() for at, _ in line}, key=_counted))}
        names = [*map(str, order)]
        lines = {k: [(order[at], v) for at, v in line] for k, line in lines.items()}
    if str(x).endswith("step"):
        lines = {k: _resumed(line) for k, line in lines.items()}
    few = dict(sorted(lines.items(), key=lambda o: not o[1])[:LINES])  # those that never had a number last
    out = [{"name": k, "points": _thin(sorted(line, key=lambda p: p[0]), max(20, POINTS // len(few))), **({"nan": broke[k]} if k in broke else {})} for k, line in few.items()]
    more = len(lines) - len(few)
    md = "\n".join(f"- {_said(o, names)}" for o in out) + (f"\n\n… {more} more" if more else "") + (f"\n\nno column so far: {', '.join(later)}" if later else "")
    return {"lines": out, "more": more, "later": later, "x": x or "row", "ends": names and [names[0], names[-1]], "md": md}


INFINITE = ("inf", "-inf", "infinity", "-infinity")


def _dicts(value, wanted):
    """The rows of a value, of a DataFrame only the columns that are wanted: all of them would take long."""
    if hasattr(value, "columns") and hasattr(value, "head") and all(w in value.columns for w in wanted if w not in ("step", None)):
        value = value[[c for c in value.columns if c in wanted]]
    if isinstance(value, (list, tuple)) and value and all(isinstance(r, dict) for r in value):
        return map(_flat, value)
    try:
        got = _frame(value, sys.maxsize, sys.maxsize) or _records(value, sys.maxsize)
    except (AttributeError, TypeError, ValueError):
        got = None
    if not got or not got[0]:
        raise ValueError("there is no table in it")
    names = [str(c) for c in got[0]]
    return (dict(zip(names, r, strict=True)) for r in got[1])


def _resumed(line):
    """Of a run that went on from an earlier step only what counts. If steps go back often, the rows have another order, such as the newest first."""
    if sum(b[0] < a[0] for a, b in itertools.pairwise(line)) > max(1, len(line) / 3):
        return line
    out = []
    for p in line:
        while out and out[-1][0] >= p[0]:
            out.pop()
        out.append(p)
    return out


def _counted(x):
    """For sorting: checkpoint-500 comes before checkpoint-1000."""
    return re.sub(r"\d+", lambda m: m[0].zfill(20), str(x))


def _thin(points, most):
    """At most this many points: of each stretch the lowest and the highest, so that no peak gets lost, and always the last."""
    if len(points) <= most:
        return points
    size, out = -(-len(points) // (most // 2 - 1)), []
    for i in range(0, len(points), size):
        part = range(i, min(i + size, len(points)))
        out += [points[j] for j in sorted({min(part, key=lambda j: points[j][1]), max(part, key=lambda j: points[j][1])})]
    return out if out[-1] == points[-1] else [*out, points[-1]]


def _said(line, names=None, some=8):
    """A curve in words: a few points, evenly, then the lowest and the highest."""
    p = line["points"]
    if not p:
        return f"{line['name']}: no number (nan or infinite) from {line['nan']} on"
    pick = [p[round(i * (len(p) - 1) / (some - 1))] for i in range(some)] if len(p) > some else p
    word = lambda q: f"{q[1]:.4g} at {names[q[0]] if names else format(q[0], '.10g')}"  # noqa: E731
    low, high = (f(p, key=lambda q: q[1]) for f in (min, max))
    end = f"; no number any more (nan or infinite) from {line['nan']} on" if "nan" in line else ""
    return f"{line['name']}: {', '.join(map(word, pick))} (last){end}; lowest {word(low)}, highest {word(high)}"


FILES = (".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".parquet")
LOGS = (".log", ".out", ".txt")
LARGEST = 300_000_000  # bytes of a JSON file: it can only be read as a whole, which takes about eight times as much memory


def read(path):
    """The same of a file, with how many lines are "damaged", if any, and what in it that is: "" or "#results". None: it holds no table.
    Of lines only those are read that are shown; the others are counted."""
    kind = path.suffix.lower()
    if kind in (".json", ".parquet"):
        value, what = _whole(path)
        return table(value), what
    with _text(path) as f:
        some = _lines(f, bad := []) if kind not in (".csv", ".tsv") else _records_of(f, kind)
        rows = list(itertools.islice(some, MOST + (kind in (".csv", ".tsv"))))
        if kind not in (".csv", ".tsv"):
            t, more = table(rows), sum(1 for x in f if x.strip()) if len(rows) == MOST else 0
            t = t and t | ({"damaged": len(bad)} if bad else {})
        elif rows:
            width = max(map(len, rows))
            rows = [r + [""] * (width - len(r)) for r in rows]
            columns, rows = _narrow(rows[0], rows[1:])
            t, more = {"columns": columns, "rows": [[_cell(x) for x in r] for r in zip(*map(_numbers, zip(*rows, strict=True)), strict=True)]}, sum(1 for _ in some)
        else:
            t = None
        if not t:
            raise Half("there is no table in it yet")
        return {**t, "total": len(t["rows"]) + more}, ""


def read_curves(path, **of):
    """The curves of a file, and what in it they are of."""
    kind = path.suffix.lower()
    if kind in (".json", ".parquet"):
        value, what = _whole(path)
        return curves(value, **of), what
    with _text(path) as f:
        if kind in (".csv", ".tsv"):
            some = _records_of(f, kind)
            head = next(some, [])
            return curves(({k: _number(x) for k, x in zip(head, r, strict=False)} for r in some), **of), ""
        bad = []
        return curves((_flat(x) for x in _lines(f, bad) if isinstance(x, dict)), **of) | ({"damaged": len(bad)} if bad else {}), ""


def _text(path):
    return open(path, errors="replace", newline="", encoding="utf-8-sig")  # Excel puts a mark before the first heading


def damaged(t):
    """What is said of a table or curves if not all lines of the file could be read, else ""."""
    n = t.get("damaged")
    return f"without {n} damaged line{'s' * (n > 1)}" if n else ""


def _lines(f, bad):
    """The values of JSON lines. Of those that are none, as when a run was killed while it wrote, the numbers go to `bad`. A last line without an end
    is still being written."""
    for n, x in enumerate(f, 1):
        if x.strip():
            try:
                yield json.loads(x)
            except ValueError:
                if x.endswith("\n"):
                    bad.append(n)
                if len(bad) == 20 > n - 20:
                    raise ValueError(f"these are no JSON lines, such as line {n}: {x.strip()[:80]}") from None


def _records_of(f, kind):
    csv.field_size_limit(1 << 30)  # what a model wrote may be long
    sep = "\t" if kind == ".tsv" else ","
    spaced = {x[:1] for x in f.readline().split(sep)[1:]} == {" "}  # "step, loss"
    f.seek(0)
    return (r for r in csv.reader(f, delimiter=sep, skipinitialspace=spaced) if r)


def _whole(path):
    """(value, what in the file it is) of a file that can only be read as a whole."""
    if path.suffix.lower() == ".parquet":
        return _parquet(path), ""
    if path.stat().st_size > LARGEST:
        raise ValueError(f"{path.name} has {path.stat().st_size / 1e6:,.0f} MB; only as JSON lines or CSV can a file of this size be shown in part")
    try:
        with _text(path) as f:
            value = json.load(f)
    except ValueError as e:
        raise Half(f"it is no whole JSON: {e}") from None
    lists = [k for k, v in value.items() if isinstance(v, list) and _records(v)] if isinstance(value, dict) else []
    return (value[lists[0]], f"#{lists[0]}") if len(lists) == 1 else (value, "")  # {"when": …, "results": […]}


def save(t, out):
    """Write the rows for the interface, which reads them itself. Returns what a block says of the table: few rows, and where all are."""
    few = {**t, "rows": t["rows"][:FEW], "md": markdown(t)}
    if len(t["rows"]) > FEW:
        out.parent.mkdir(exist_ok=True)
        part = out.with_suffix(f".{threading.get_ident()}.part")  # several jobs may show it at once
        part.write_text(text := json.dumps(t["rows"]))
        part.replace(out)  # nobody sees half of it
        few |= {"all": out.name, "stamp": hashlib.sha256(text.encode(errors="replace")).hexdigest()[:16]}
    return few


def _parquet(path):
    for name in ("polars", "pandas"):
        try:
            return importlib.import_module(name).read_parquet(path)
        except ImportError:
            pass
        except Exception as e:  # each package has its own
            raise Half(str(e)) from None
    raise ValueError("a Parquet file needs polars or pandas in this Python")


MARKS = re.compile(r"[\\`*\[<&~|]|(?<![^\W_])_|_(?![^\W_])")  # an _ within a word, as in eval_loss, is none


def literal(x):
    """A text that Markdown shows as it is, in one line."""
    return MARKS.sub(r"\\\g<0>", str(x)).replace("\n", " ")


def markdown(t, most=FEW):
    """For those who cannot draw it themselves."""
    line = lambda cells: "| " + " | ".join("" if x is None else literal(x) for x in cells) + " |"  # noqa: E731
    more = t["total"] - min(most, len(t["rows"]))
    return "\n".join([line(t["columns"]), "|" + "---|" * len(t["columns"]), *map(line, t["rows"][:most])]) + (f"\n\n… {more:,} more rows" if more else "")


def plain(t):
    """For the agent: as short as it gets."""
    out = io.StringIO()
    rows = t["rows"][:FEW]
    csv.writer(out, lineterminator="\n").writerows([t["columns"], *(["" if x is None else x for x in r] for r in rows)])
    more = t["total"] - len(rows)
    return out.getvalue().rstrip("\n") + (f"\n… {more:,} more rows" if more else "") + (f"\n[{damaged(t)}]" if damaged(t) else "")


def _frame(v, most=MOST, wide=WIDE):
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
    numbered = type(v.index).__name__ == "RangeIndex" and getattr(v.index, "name", None) is None  # it says nothing
    names, rows = [] if numbered else ["" if n is None else n for n in v.index.names], top.itertuples(index=not numbered, name=None)
    if len(names) > 1:
        rows = ((*r[0], *r[1:]) for r in rows)
    return [*names, *(" ".join(map(str, c)) if isinstance(c, tuple) else c for c in v.columns)], rows, len(v), True  # nan is what pandas has for a missing value


def _records(v, most=MOST):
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


def _flat(d, before=""):
    """{"metrics": {"acc": 1}} → {"metrics.acc": 1}"""
    out = {}
    for k, x in d.items():
        out |= _flat(x, f"{before}{k}.") if isinstance(x, dict) and x else {f"{before}{k}": x}
    return out


def _cell(x):
    if type(x) is not float and hasattr(x, "item") and getattr(x, "ndim", 1) == 0:  # a number of numpy
        x = x.item()
    if x is None or type(x).__name__ in ("NAType", "NaTType"):  # these are what pandas has for it
        return None
    if type(x) in (int, float) and abs(x) < 1e300:
        return x
    x = str(x)
    return x if len(x) <= LONG else f"{x[:LONG]} … {len(x) - LONG:,} more characters"


NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+([eE][-+]?\d+)?|[eE][-+]\d+)?")


def _number(x):
    """A number if this is how one is written: not 007, a hash like 1234e5, or nan."""
    if not NUMBER.fullmatch(x):
        return x
    v = float(x) if set(x) & set(".eE") else int(x)
    return v if abs(v) < 1e300 else x


def _numbers(column):
    """A column of a CSV file: numbers if all in it are and none loses anything by it, as version 3.10 would."""
    given = [x for x in column if x and x.lower() not in ("nan", *INFINITE)]
    after = [x.partition(".")[2] for x in given if "e" not in x.lower()]
    if not given or any(isinstance(_number(x), str) for x in given) or len({len(d) for d in after}) > 1 and any(d.endswith("0") and d != "0" for d in after):
        return column
    return [_number(x) if x else None for x in column]


if __name__ == "__main__":  # reading a large file would hold up the interpreter of the agent, so this is a process of its own
    sys.path.pop(0)  # the folder of this file: its modules are none of the packages one may need here
    try:
        if len(sys.argv) > 3:
            got, what = read_curves(Path(sys.argv[1]), **json.loads(sys.argv[3]))
        else:
            got, what = read(Path(sys.argv[1]))
            got = got and save(got, Path(sys.argv[2]))
        print(json.dumps({**got, "what": what} if got else {}))
    except (OSError, ValueError, MemoryError) as e:
        print(json.dumps({"error": str(e) or type(e).__name__, "half": isinstance(e, Half)}))
