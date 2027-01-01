"""What the user sees, as plain data. @render(kind) changes how a block looks before it is sent."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from lane.core.live import Registry
from lane.core.wire import BlockInfo

from . import attention, charts, files, pictures, state, tables

if TYPE_CHECKING:
    from IPython.display import DisplayHandle

_ids = itertools.count(1)
MOST = 200_000  # characters of one text; more would hold up the interface
SLOW = 10  # seconds: a file that is read again only so much later has its time in the title
renderers = Registry(state.live)


def block(kind: str, id: str | None = None, **fields: Any) -> str:
    """Send or update a block. Kinds: user, text, tool, say, file, event, notice, or your own."""
    b = {"id": id or f"{state.ids}-{state.run}-{next(_ids)}", "kind": kind, **fields}
    for r in list(renderers):
        if r["kind"] in (kind, "*"):
            try:
                new = dict(b)
                new = json.loads(json.dumps(r["do"](new) or new, default=repr))
                b = {**new, "id": b["id"], "kind": new.get("kind") or kind}
            except Exception as e:
                attention.once(
                    r,
                    f"[renderer {r['do'].__qualname__} failed: {type(e).__name__}: {e}; the block is shown unchanged]",
                )
    if kind != "user":  # what you wrote comes back to you, and is sent again after a restart
        b = {
            k: f"{v[:MOST]}\n[… {len(v) - MOST} more characters]"
            if isinstance(v, str) and len(v) > MOST
            else v
            for k, v in b.items()
        }
    state.send("block", block=json.loads(json.dumps(b, default=repr)))
    return b["id"]


def notice(text: str, id: str | None = None, **fields: Any) -> str:
    """The same for a line of lane itself that no renderer may hold up. Returns the id."""
    id = id or f"{state.ids}-{state.run}-{next(_ids)}"
    state.send("block", block={"id": id, "kind": "notice", "text": text, **fields})
    return id


def render(kind: str) -> Callable[..., Any]:
    """@render("tool") def f(block): change and return the block dict (set block["md"] for your own Markdown).

    Widgets, panels, keys and colours belong in an interface plugin: see lane/skills/ui/SKILL.md.
    """

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        mine = (state.live.current[0], kind, fn.__qualname__)  # ty: ignore[missing-attribute]
        renderers.drop(lambda r: (r["src"][0], r["kind"], r["do"].__qualname__) == mine)
        renderers.add({"kind": kind, "do": fn})
        return fn

    return register


# -- texts and files --------------------------------------------------------------------------------------------------

LONG = 50_000  # characters of one place in a file
LARGE = 1_000_000  # bytes of a file of which only the end is shown
LAST = 200  # lines of a log
STUCK = 3  # seconds without a change after which half a file is no longer being written
# src/a.py:9, but no address and no text such as "a.py: is done"
PATH = re.compile(r"(?!\w+://)\S*/\S*\.[A-Za-z]\w*(:\S*\w)?")


def show(
    value: Any,
    name: str | None = None,
    *,
    y: str | list[str] | None = None,
    x: str | None = None,
    by: str | None = None,
) -> None:
    """Show the user a table, a chart, a picture, a page, a place in a file, what a command printed, or Markdown, and print it for the agent. With a name it goes to the pane."""
    if (x or by) and not y:
        raise TypeError("curves need y, the column or the list of columns to draw")
    _show(_from_here(charts.xy("line", value, y, x, by) if y else value), name)


def _from_here(value: Any) -> Any:
    """Below here, and for the user, names count from the project's folder. For the agent they do from where Python is, so if that is elsewhere, the whole path stands for it."""
    if charts.is_option(value):
        return charts.moved(value, _from_here)
    if (
        not isinstance(value, (str, Path))
        or hasattr(value, "shown")
        or "\n" in str(value)
        or str(value).startswith("gs://")
        or (at := state.here()) == state.root
    ):
        return value
    there = at / os.path.expanduser(str(value))
    return (
        str(there)
        if _file(there) or _place(str(there))
        else there
        if _file(value) or _expected(value)
        else value
    )


def _files(value: Any) -> list[Path]:
    """The files that a value is of: those of a chart, or the one that a name means, also if it is not there yet."""
    if charts.is_option(value):
        return [state.root / os.path.expanduser(f) for f in charts.files(value)]
    return (
        [f]
        if isinstance(value, (str, Path))
        and not hasattr(value, "shown")
        and (f := _file(value) or _expected(value))
        else []
    )


def _show(value: Any, name: str | None) -> None:
    from .cells import sink

    where = (
        {"id": f"{state.ids}-{state.run}-{next(_ids)}"}
        if name is None
        else {"id": f"{state.ids}-pane-{name}", "pane": str(name)}
    )
    value = charts.moved(value, _fetched) if charts.is_option(value) else _fetched(value)
    there = _files(value)
    missing = next((f for f in there if not f.is_file()), None)
    if name is None and (
        missing or not there and isinstance(value, str) and PATH.fullmatch(value) and not _place(value)
    ):
        raise FileNotFoundError(f"there is no file {missing or value}")
    with _lock:
        readers.pop(where["id"], None)
        if value is None and name is not None:
            _rows_of(where["id"]).unlink(missing_ok=True)
            _printed.pop(where["id"], None)
            block("", state="gone", **where)
            return
    out, known, failed = sink(), _printed.get(where["id"]), False
    # what is updated in a loop or by a timer: once is enough
    again = name is not None and known is not None and (not out or known in (out, YOU))
    # also what you have closed: it is shown anew
    opens = {"closed": False} if name is not None and (not again or known == YOU) else {}
    if name is not None:
        _printed[where["id"]] = out or True
    if there and (
        name is not None
        or charts.is_option(value)
        or there[0].suffix.lower() in tables.FILES
        or there[0].stat().st_size > LARGE
    ):
        r = _follow(value, where, opens={} if missing else opens)  # beside you, as this may take long
        text, picture = f"there is no {missing} yet; it is shown as soon as it is there", None
        if missing:
            block("say", md=text, state="waiting", **_followed(value), **where, **opens)
        elif not again:
            r["done"].wait(10)
            with _lock:
                r["late"] = not r["done"].is_set()
                failed = not r["late"] and r["failed"]
            text, picture = (
                (f"{_followed(value)['follows']} is still being read; you get it with a later step", None)
                if r["late"]
                else (r["text"], r["picture"])
            )
    else:
        kind, fields = _made(value, _rows_of(where["id"]))
        block(kind, **fields, **where, **opens)
        text, picture = _for_agent(kind, fields), fields if kind == "picture" else None
    if not again:  # in a cell or a job it belongs to its output; a timer, a hook or a thread has none that you would read
        if picture:
            pictures.give(picture)
        # first, as the last line of a job stands in the list of jobs
        how = "could not be shown" if failed else "shown to the user"
        (print if out else attention.hold)(f"[{how}{'' if name is None else ', in the pane'}]\n{text}")


def shown(value: Any, text: str) -> None:
    """What a cell returns: a figure as a picture, as in a notebook, anything else as text."""
    if not isinstance(value, type) and (hasattr(value, "savefig") or hasattr(value, "_repr_png_")):
        show(value)
    else:
        print(text)


def beside(path: str, name: str | None = None) -> None:
    """/show of the user, who always means a file: one that is there, or a table or log still to come."""
    name = name or path
    p = state.dir / "pane" / _rows_of(id := f"{state.ids}-pane-{name}").name
    value = path
    with suppress(OSError, ValueError, AttributeError):  # there is no tile of this name
        old = json.loads(p.read_text())
        value = _asked(old) if old.get("follows") == path else path  # the same chart of it
    if path.startswith("gs://") or _file(path) or _expected(path) or _place(path):
        _printed[id] = YOU
        _show(value, name)
        _printed.pop(id, None)
    elif p.exists():  # a tile that you want back, not a file
        _resume(p)
    else:
        block("notice", text=f"there is no file {path}", level="error")


def _for_agent(kind: str, fields: dict[str, Any]) -> str:
    """What the user sees, for the log of the agent: to read is cheap, to write it again is not."""
    return (
        pictures.for_agent(fields)
        if kind == "picture"
        else tables.plain(fields)
        if kind == "table"
        else fields.get("code") or fields.get("text") or fields.get("md", "")
    )


_printed: dict[str, Any] = {}  # {id in the pane: the output that it was printed to, or True}
YOU = "you"  # instead of that: the user asks for it, so it is not for the agent
readers: dict[str, dict[str, Any]] = {}  # {id of the block: Entry}
# what the tile that is made now has read of its files, see charts.filled()
_so_far: ContextVar[dict[str, str] | None] = ContextVar("so_far", default=None)
_turn, _lock = threading.Event(), threading.RLock()
_reader: threading.Thread | None = None


def _followed(value: Any) -> dict[str, Any]:
    """What a tile says of the files that it follows: the name of the first, and `of`, the option that they are the data of."""
    return (
        {"follows": charts.files(value)[0], "of": value}
        if charts.is_option(value)
        else {"follows": str(value), "of": None}
    )


def _asked(b: BlockInfo) -> Any:
    """What a tile was asked to show."""
    return b.get("of") or b["follows"]


def _follow(
    value: Any, where: dict[str, str], opens: dict[str, Any] | None = None, last: BlockInfo | None = None
) -> dict[str, Any]:
    """opens: what only the first block says; last: the one that is there already."""
    global _reader
    r = readers[where["id"]] = {
        "value": value,
        "files": _files(value) or [state.root / str(value)],
        "where": where,
        "opens": opens or {},
        "last": last,
        "half": None,
        "seen": None,
        "failed": False,
        "at": 0,
        "text": "",
        "picture": None,
        "so_far": {},
        "done": threading.Event(),
    }
    _turn.set()
    if not (_reader and _reader.is_alive()):
        _reader = threading.Thread(target=_read_all, daemon=True, name="lane-show")
        _reader.start()
    return r


def _read_all() -> None:
    while True:
        _turn.clear()
        for id, r in list(readers.items()):
            now = _stamps(r["files"])
            if now is None and r["last"]:
                _trouble(id, r, "the file is gone")
            if r["at"] > time.monotonic() or now in (r["seen"], None):
                continue
            began, rows, pane, half = time.monotonic(), _rows_of(id), "pane" in r["where"], False
            _so_far.set(r["so_far"] if pane else None)
            try:
                kind, fields = _made(r["value"], rows.with_suffix(".new"))
            except Exception as e:
                kind, fields, half = (
                    "notice",
                    {"text": f"{_followed(r['value'])['follows']}: {e}", "level": "error"},
                    isinstance(e, tables.Half)
                    or r["files"][0].suffix.lower() in pictures.KINDS
                    or _stamps(r["files"]) is None,
                )
            # at most a tenth of the time goes into reading
            wait = max(1, 10 * (time.monotonic() - began))
            r["at"] = time.monotonic() + wait
            if pane and wait > SLOW:  # then the tile says how old its data is
                fields["asof"] = time.strftime("%H:%M", time.localtime(max(ns for ns, _ in now) / 1e9))
            with _lock:  # by now something else may be shown there
                # half a file is no reason to lose the table
                if readers.get(id) is not r or half and r["last"]:
                    rows.with_suffix(".new").unlink(missing_ok=True)
                    r["half"] = r["half"] if r["half"] and r["half"][0] == now else (now, began)
                    if began - r["half"][1] > STUCK:  # nobody goes on writing it
                        _trouble(id, r, "the file cannot be read")
                    continue
                r["seen"], r["half"] = now, None
                if "all" in fields:
                    rows.with_suffix(".new").replace(rows)
                    fields["all"] = rows.name
                b = {"kind": kind, **fields, **r["where"], **(_followed(r["value"]) if pane else {})}
                block(**b, **r["opens"])
                r["opens"], r["last"] = {}, b if pane else None
                first, text = not r["done"].is_set(), _for_agent(kind, fields)
                r["failed"] = kind == "notice"
                picture = fields if kind == "picture" else None
                if r.get("late") if first else kind == "notice" and text != r["text"]:
                    attention.hold(f"[show: {text}]")
                    if picture:
                        pictures.give(picture)
                r["text"], r["picture"] = text, picture
                r["done"].set()
                if not pane:
                    readers.pop(id, None)
        if not readers:
            time.sleep(0.2)
        _turn.wait(1)


def _trouble(id: str, r: dict[str, Any], what: str) -> None:
    """The title says why the tile no longer changes; what was read last stays."""
    with _lock:
        if readers.get(id) is r and r["last"].get("trouble") != what:
            # it is read again even if it comes back as it was
            r["last"], r["seen"] = {**r["last"], "trouble": what}, None
            block(**r["last"])


# -- what a value becomes: (the kind of block, its fields), or None if it is nothing of this sort. All rows and points of a long one go to the file `out`
Made = tuple[str, dict[str, Any]]
PAGES = (".html", ".htm", ".svg")
# what a page loads from the web
FAR = re.compile(
    r"""(?i)<(?:script|link|img|iframe|video|audio)\b[^>]*?\b(?:src|href)=["']?(?:https?:)?//([\w.:-]+)|\b(?:from|import)\s*\(?["']https?://([\w.:-]+)"""
)
ADDRESS = re.compile(r"(https?://|localhost:\d)\S+")


def _output(value: Any, out: Path) -> Made | None:
    return (
        ("say", {"md": _fenced(value.shown())})
        if hasattr(value, "shown") and isinstance(value, str)
        else None
    )


def _chart(value: Any, out: Path) -> Made | None:
    if not charts.is_option(value):
        return None
    if there := charts.files(value):
        so_far = _so_far.get()
        made = _apart(charts, state.root, out, stdin=json.dumps([value, so_far]))
        if new := made.pop("so_far"):
            (so_far or {}).update(new)
    else:
        made = charts.block(charts.filled(value, state.root), out)
    title = [*(state.rel(state.root / f) for f in there[:3]), *filter(None, [tables.damaged(made)])]
    return "chart", {**made, **({"title": ", ".join(title)} if title else {})}


def _text(value: Any, out: Path) -> Made | None:
    """An address, a file or a place in one, or Markdown."""
    if not isinstance(value, (str, Path)) or hasattr(value, "_repr_markdown_"):
        return None
    if ADDRESS.fullmatch(str(value)):
        return "page", {"url": str(value), "md": str(value)}
    if f := _file(value):
        return _of_file(f, out)
    return (
        _of_place(p) if "\n" not in str(value) and (p := _place(str(value))) else ("say", {"md": str(value)})
    )


def _table(value: Any, out: Path) -> Made | None:
    return (t := tables.table(value)) and ("table", tables.save(t, out))  # ty: ignore[invalid-explicit-return]


def _picture(value: Any, out: Path) -> Made | None:
    return (p := pictures.of(value)) and ("picture", p)  # ty: ignore[invalid-explicit-return]


def _markdown(value: Any, out: Path) -> Made | None:
    return ("say", {"md": text}) if (text := says(value)) is not None else None


def _page(value: Any, out: Path) -> Made | None:
    return (p := pictures.web(value)) and ("page", p)  # ty: ignore[invalid-explicit-return]


def _repr(value: Any, out: Path) -> Made:
    return "say", {"md": _fenced(str(value) if hasattr(value, "to_markdown") else repr(value))}


# the first one that makes something of it
makers = [_output, _chart, _text, _table, _picture, _markdown, _page, _repr]


def _made(value: Any, out: Path) -> Made:
    return next(got for make in makers if (got := make(value, out)))


def _of_file(f: Path, out: Path) -> Made:
    """The same of a file."""
    from . import turn

    kind = f.suffix.lower()
    if kind in PAGES:
        name = state.rel(f)
        asks = sorted(
            {h.lower() for hs in FAR.findall(f.read_text(errors="replace")[:LARGE]) for h in hs if h}
        )
        md = (
            f"page: {name}"
            + f"; it asks for {', '.join(asks)}, but a file has no network here: HTML(open({name!r}).read()) has it, and no files"
            * bool(asks)
        )
        return "page", {
            "file": str(f),
            "stamp": str(_stamp(f)),
            "title": name,
            "md": md,
            **({"far": asks} if asks else {}),
        }
    if kind in tables.FILES:
        if not (t := _apart(tables, f, out)):
            raise ValueError("there is no table in it")
        what = t.pop("what")
        return "table", {
            **t,
            "title": f"{state.rel(f)}{what}" + (f", {lost}" if (lost := tables.damaged(t)) else ""),
        }
    if kind in pictures.KINDS:
        if p := pictures.of(f):
            return "picture", p
        raise tables.Half("it is gone")
    if f.suffix in tables.LOGS or f.stat().st_size > LARGE:  # what comes last matters
        with open(f, "rb") as x:
            x.seek(max(0, f.stat().st_size - 3_000_000))
            text = x.read().decode(errors="replace")
        lines = text.rstrip("\n").split("\n")
        # no colours, and of a progress bar only how it stands
        text = turn.view("\n".join(lines[-LAST:]), None, len(text) + 1)
        return "say", {
            "md": _fenced(text[-MOST + 100 :]) if text.strip() else "no output",
            "end": True,
            **({"last": LAST} if len(lines) > LAST else {}),
        }
    return _of_place(files.Place(f))


def _of_place(place: files.Place) -> Made:
    if place.file.suffix == ".md":
        return "say", {"md": place.text[place.start : place.stop]}
    code, first, _ = _lines(place)
    return "file", {
        "path": place.name,
        "code": code,
        "line": first,
        "title": f"{place.name}:{first}-{first + len(code.splitlines()) - 1}",
    }


def _apart(module: ModuleType, *args: Path | str, stdin: str | None = None) -> dict[str, Any]:
    """What this module says when it reads a file in a process of its own."""
    said = None
    with subprocess.Popen(  # ty: ignore[no-matching-overload]
        [sys.executable, module.__file__, *args],
        stdin=None if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=state.root,
    ) as run:
        try:
            while said is None:
                with suppress(subprocess.TimeoutExpired):
                    # in short steps, as a stop comes only between them; what is left to send stays with `run`
                    given, stdin = stdin, None
                    said, err = run.communicate(given, timeout=0.2)  # ty: ignore[invalid-argument-type]
        finally:
            run.kill()
    if run.returncode:
        raise ValueError((err.strip().splitlines() or [f"exit {run.returncode}"])[-1])
    t = json.loads(said)
    if "error" in t:
        raise (tables.Half if t["half"] else ValueError)(t["error"])
    return t


def _rows_of(id: str) -> Path:
    """Where the interface finds all rows of a table; the block has only the first."""
    return state.dir / "tables" / f"{hashlib.sha256(id.encode()).hexdigest()[:16]}.json"


def resume() -> None:
    """After a restart: what was in the pane follows its file again."""
    for p in (state.dir / "pane").glob("*.json"):
        _resume(p)


def _resume(p: Path) -> None:
    """A tile follows its file again, if it has one and is not closed."""
    with suppress(OSError, ValueError, TypeError, KeyError):
        b = json.loads(p.read_text())
        if not b.pop("closed", False) and b["id"] not in readers:
            last = None if b.get("state") == "waiting" else b
            _follow(_asked(b), {"id": b["id"], "pane": b["pane"]}, last=last)


def _stamps(there: Iterable[Path]) -> list[tuple[int, int]] | None:
    """None if one is missing."""
    all_ = [*map(_stamp, there)]
    return None if None in all_ else all_  # ty: ignore[invalid-explicit-return]


def _stamp(file: Path) -> tuple[int, int] | None:
    try:
        s = file.stat()
        return (s.st_mtime_ns, s.st_size) if stat.S_ISREG(s.st_mode) else None  # a pipe may never end
    except OSError:
        return None


def _fetched(address: Any) -> Any:
    """A copy of a file in Google Cloud Storage, as it is now; anything else as it is."""
    if not isinstance(address, str) or not address.startswith("gs://") or hasattr(address, "shown"):
        return address
    file = state.dir / "fetched" / address.removeprefix("gs://")
    state.make(file.parent)
    p = subprocess.run(
        ["gcloud", "storage", "cp", address, str(file)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    if p.returncode:
        raise OSError(f"gcloud storage cp {address}: {p.stderr.strip()[-500:]}")
    return file


def _file(name: Path | str) -> Path | None:
    """The file of this name in the project, or None."""
    try:
        f = state.root / os.path.expanduser(name := str(name))
        return f if name.strip() and "\n" not in name and f.is_file() else None
    except (OSError, ValueError):  # too long for a name
        return None


def _expected(value: Path | str) -> Path | None:
    """The file that is meant if there is none of this name (yet), None if this is a text."""
    name = str(value)
    if (
        isinstance(value, Path)
        or re.fullmatch(r"[^\s#]+\.\w+", name)
        and Path(name).suffix.lower() in (*tables.FILES, *tables.LOGS, *pictures.KINDS, *PAGES)
        and not _place(name)
    ):
        return state.root / os.path.expanduser(name)
    return None


def says(value: Any) -> str | None:
    """What a value says of itself, as in a notebook, or None."""
    for f in ("_repr_markdown_", "to_markdown"):
        try:
            if isinstance(text := getattr(value, f)(), str):
                return text
        except Exception:
            pass
    return None


_outs = itertools.count(1)


def display(
    *values: Any, display_id: bool | str | None = None, update: bool = False, **_: Any
) -> DisplayHandle | None:
    """IPython's display() for lane: what is more than text is shown to the user, too; with a display_id in the pane, where update() changes it."""
    from IPython.display import DisplayHandle

    display_id = f"out {next(_outs)}" if display_id is True else display_id
    for v in values:
        if display_id:
            show(v, display_id)
        elif (
            tables.table(v, tables.FEW)
            or says(v) is not None
            or hasattr(v, "savefig")
            or hasattr(v, "_repr_png_")
        ):
            show(v)
        else:
            print(state.shell.display_formatter.format(v, include={"text/plain"})[0].get("text/plain", ""))
    return DisplayHandle(display_id) if display_id else None


def _place(path: str) -> files.Place | None:
    """The place in the project or in .lane/notes, None if there is no such file."""
    notes, end = state.home / "notes", re.search(r":|$", path).start()
    for p in (state.root / os.path.expanduser(path), notes / path, notes / f"{path[:end]}.md{path[end:]}"):
        try:
            return files.Place(p)
        except PermissionError:
            raise
        except OSError:  # it is not there, a folder, or too long for a name
            pass
    return None


def _lines(place: files.Place) -> tuple[str, int, int]:
    """(code, number of its first line, how many more there are); of a whole file the beginning."""
    code = place.text[place.start : place.stop].rstrip("\n").split("\n")
    most = len(code) if place.part else 200
    return _cut("\n".join(code[:most]), place), place.text.count("\n", 0, place.start) + 1, len(code[most:])


def _fenced(code: str, lang: str = "") -> str:
    """A code block whose fence is longer than any inside it."""
    fence = "`" * max([3, *(len(x) + 1 for x in re.findall(r"`{3,}", code))])
    return f"{fence}{lang}\n{code}\n{fence}"


def _cut(text: str, place: files.Place) -> str:
    return (
        text
        if len(text) <= LONG
        else f"{text[:LONG]}\n[… {len(text) - LONG} more characters in {place.name}]"
    )


def ask(question: str, options: Iterable[object] | str | None = None) -> str | None:
    """Ask the user and wait for the answer in this cell. options: list of short choices."""
    options = [options] if isinstance(options, str) else [str(o) for o in options or []]
    r = state.call("ask", question=str(question), options=options, _timeout=None)
    if r.get("declined"):
        from .hooks import Block

        raise Block("the user declined to answer")  # in a hook, what it was asked about does not run
    return r.get("answer")


def notify(text: str, title: str | None = None, urgent: bool = False) -> None:
    """Tell the user now: a message in the interface, and a desktop notification if they look at something else."""
    state.send("notify", text=str(text), title=title or f"lane: {state.id}", urgent=urgent)


class UI:
    """The interface: ui.set(name, value), ui.status(text), ui.do("command")."""

    def set(self, name: str, value: Any) -> None:
        """Share a value with interface plugins, which read it as state["name"]."""
        state.send("ui.set", name=name, value=json.loads(json.dumps(value, default=repr)))

    def status(self, text: str) -> None:
        """One short text in the status line; empty text removes it."""
        self.set("status", str(text))

    def look(self, timeout: float = 3) -> str | None:
        """The user's screen as text, once what you have just saved in ui/ is there; without the message box. None if you are not on screen."""
        got = queue.SimpleQueue()
        rule = state.loop.on("ui.look", lambda e: got.put(e.text))
        try:
            self.do("look")
            return got.get(timeout=timeout)
        except queue.Empty:
            return None
        finally:
            state.loop.rules.take(lambda r: r is rule)

    def do(self, command: str) -> None:
        """Run an interface command, such as "fold all". What is for the user to decide (/trust, /cap, /model, …) is only proposed."""
        state.send("ui.do", command=command)


ui = UI()
