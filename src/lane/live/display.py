"""What the user sees, as plain data. @render(kind) changes how a block looks before it is sent."""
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
from contextlib import suppress
from pathlib import Path

from lane.core.live import Registry

from . import attention, files, pictures, state, tables

_ids = itertools.count(1)
MOST = 200_000  # characters of one text; more would hold up the interface
renderers = Registry(state.live)


def block(kind, id=None, **fields):
    """Send or update a block. Kinds: user, text, tool, say, file, event, notice, or your own."""
    b = {"id": id or f"{state.ids}-{state.run}-{next(_ids)}", "kind": kind, **fields}
    for r in list(renderers):
        if r["kind"] in (kind, "*"):
            try:
                new = dict(b)
                new = json.loads(json.dumps(r["do"](new) or new, default=repr))
                b = {**new, "id": b["id"], "kind": new.get("kind") or kind}
            except Exception as e:
                attention.once(r, f"[renderer {r['do'].__qualname__} failed: {type(e).__name__}: {e}; the block is shown unchanged]")
    if kind != "user":  # what you wrote comes back to you, and is sent again after a restart
        b = {k: f"{v[:MOST]}\n[… {len(v) - MOST} more characters]" if isinstance(v, str) and len(v) > MOST else v for k, v in b.items()}
    state.send("block", block=json.loads(json.dumps(b, default=repr)))
    return b["id"]


def notice(text, id=None, **fields):
    """The same for a line of lane itself that no renderer may hold up. Returns the id."""
    id = id or f"{state.ids}-{state.run}-{next(_ids)}"
    state.send("block", block={"id": id, "kind": "notice", "text": text, **fields})
    return id


def render(kind):
    """@render("tool") def f(block): change and return the block dict (set block["md"] for your own Markdown).

    Widgets, panels, keys and colours belong in an interface plugin: see lane/skills/ui/SKILL.md.
    """
    def register(fn):
        renderers.drop(lambda r: (r["kind"], r["do"].__qualname__) == (kind, fn.__qualname__))
        renderers.add({"kind": kind, "do": fn})
        return fn

    return register


# -- texts and files --------------------------------------------------------------------------------------------------

LONG = 50_000  # characters of one place in a file
LARGE = 1_000_000  # bytes of a file of which only the end is shown
LAST = 200  # lines of a log
STUCK = 3  # seconds without a change after which half a file is no longer being written
PATH = re.compile(r"(?!\w+://)\S*/\S*\.[A-Za-z]\w*(:\S*\w)?")  # src/a.py:9, but no address and no text such as "a.py: is done"


def show(value, name=None, *, y=None, x=None, by=None):
    """Show the user a table, curves, a picture, a place in a file, what a command printed, or Markdown, and print it for the agent. With a name it goes to the pane."""
    _show(_from_here(value), name, y, x, by)


def _from_here(value):
    """Below here, and for the user, names count from the project's folder. For the agent they do from where Python is, so if that is elsewhere, the whole path stands for it."""
    if not isinstance(value, (str, Path)) or hasattr(value, "shown") or "\n" in str(value) or str(value).startswith("gs://") or (at := state.here()) == state.root:
        return value
    there = at / os.path.expanduser(str(value))
    return str(there) if _file(there) or _place(str(there)) else there if _file(value) or _expected(value) else value


def _show(value, name, y=None, x=None, by=None):
    from .cells import sink
    from .jobs import Output

    where = {"id": f"{state.ids}-{state.run}-{next(_ids)}"} if name is None else {"id": f"{state.ids}-pane-{name}", "pane": str(name)}
    of = {k: v for k, v in (("y", y), ("x", x), ("by", by)) if v}
    if of and not y:
        raise TypeError("curves need y, the column or the list of columns to draw")
    file = picture = None
    if isinstance(value, (str, Path)) and not isinstance(value, Output):
        value = _fetched(value) if str(value).startswith("gs://") else value
        file = _file(value) or _expected(value)
        if name is None and not file.is_file() if file else PATH.fullmatch(value) and not _place(value):
            raise FileNotFoundError(f"there is no file {file or value}")
    with _lock:
        readers.pop(where["id"], None)
        if value is None and name is not None:
            _rows_of(where["id"]).unlink(missing_ok=True)
            _printed.pop(where["id"], None)
            block("", state="gone", **where)
            return
    out, known = sink(), _printed.get(where["id"])
    again = name is not None and known is not None and (not out or known in (out, YOU))  # what is updated in a loop or by a timer: once is enough
    opens = {"closed": False} if name is not None and (not again or known == YOU) else {}  # also what you have closed: it is shown anew
    if name is not None:
        _printed[where["id"]] = out or True
    if file and (name is not None or file.suffix.lower() in tables.FILES or file.is_file() and file.stat().st_size > LARGE):
        there, text = file.is_file(), f"there is no {file} yet; it is shown as soon as it is there"
        r = _follow(value, file, where, of, opens=opens if there else {})  # beside you, as this may take long
        if not there:
            block("say", md=text, state="waiting", follows=str(value), of=of, **where, **opens)
        elif not again:
            r["done"].wait(10)
            with _lock:
                r["late"] = not r["done"].is_set()
            text, picture = (f"{value} is still being read; you get it with a later step", None) if r["late"] else (r["text"], r["picture"])
    else:
        kind, fields = ("curves", tables.curves(value, **of)) if of else _drawn(value, where["id"])
        block(kind, **fields, **where, **opens)
        text, picture = _for_agent(kind, fields), fields if kind == "picture" else None
    if not again:  # in a cell or a job it belongs to its output; a timer, a hook or a thread has none that you would read
        if picture:
            pictures.give(picture)
        (print if out else attention.hold)(f"[shown to the user{'' if name is None else ', in the pane'}]\n{text}")  # first, as the last line of a job stands in the list of jobs


def shown(value, text):
    """What a cell returns: a figure as a picture, as in a notebook, anything else as text."""
    if not isinstance(value, type) and (hasattr(value, "savefig") or hasattr(value, "_repr_png_")):
        show(value)
    else:
        print(text)


def beside(path, name=None):
    """/show of the user, who always means a file: one that is there, or a table or log still to come."""
    name = name or path
    p = state.dir / "pane" / _rows_of(id := f"{state.ids}-pane-{name}").name
    of = {}
    with suppress(OSError, ValueError, AttributeError):  # there is no tile of this name
        old = json.loads(p.read_text())
        of = (old.get("of") or {}) if old.get("follows") == path else {}  # the same curves of it
    if path.startswith("gs://") or _file(path) or _expected(path) or _place(path):
        _printed[id] = YOU
        _show(path, name, **of)
        _printed.pop(id, None)
    elif p.exists():  # a tile that you want back, not a file
        _resume(p)
    else:
        block("notice", text=f"there is no file {path}", level="error")


def _for_agent(kind, fields):
    """What the user sees, for the log of the agent: to read is cheap, to write it again is not."""
    return pictures.for_agent(fields) if kind == "picture" else tables.plain(fields) if kind == "table" else fields.get("code") or fields.get("text") or fields.get("md", "")


_printed = {}  # {id in the pane: the output that it was printed to, or True}
YOU = "you"  # instead of that: the user asks for it, so it is not for the agent
readers = {}  # {id of the block: Entry}
_turn, _lock, _reader = threading.Event(), threading.RLock(), None


def _follow(value, file, where, of=None, opens=None, last=None):
    """opens: what only the first block says; last: the one that is there already."""
    global _reader
    r = readers[where["id"]] = {"value": str(value), "file": file, "where": where, "of": of, "opens": opens or {}, "last": last, "half": None, "seen": None, "at": 0, "text": "", "picture": None, "done": threading.Event()}
    _turn.set()
    if not (_reader and _reader.is_alive()):
        _reader = threading.Thread(target=_read_all, daemon=True, name="lane-show")
        _reader.start()
    return r


def _read_all():
    while True:
        _turn.clear()
        for id, r in list(readers.items()):
            now = _stamp(r["file"])
            if now is None and r["last"]:
                _trouble(id, r, "the file is gone")
            if r["at"] > time.monotonic() or now in (r["seen"], None):
                continue
            began, rows, pane, half = time.monotonic(), _rows_of(id), "pane" in r["where"], False
            try:
                got = _of_file(r, rows.with_suffix(".new"))
            except Exception as e:
                got, half = ("notice", {"text": f"{r['value']}: {e}", "level": "error"}), isinstance(e, tables.Half) or _stamp(r["file"]) is None
            r["at"] = time.monotonic() + max(1, 10 * (time.monotonic() - began))  # at most a tenth of the time goes into reading
            with _lock:  # by now something else may be shown there
                if readers.get(id) is not r or half and r["last"]:  # half a file is no reason to lose the table
                    rows.with_suffix(".new").unlink(missing_ok=True)
                    r["half"] = r["half"] if r["half"] and r["half"][0] == now else (now, began)
                    if began - r["half"][1] > STUCK:  # nobody goes on writing it
                        _trouble(id, r, "the file cannot be read")
                    continue
                r["seen"], r["half"] = now, None
                kind, fields = got or ("notice", {"text": f"{r['value']}: there is no table in it", "level": "error"})
                if "all" in fields:
                    rows.with_suffix(".new").replace(rows)
                    fields["all"] = rows.name
                b = {"kind": kind, **fields, **r["where"], **({"follows": r["value"], "of": r["of"]} if pane else {})}
                block(**b, **r["opens"])
                r["opens"], r["last"] = {}, b if pane else None
                first, text, picture = not r["done"].is_set(), _for_agent(kind, fields), fields if kind == "picture" else None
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


def _trouble(id, r, what):
    """The title says why the tile no longer changes; what was read last stays."""
    with _lock:
        if readers.get(id) is r and r["last"].get("trouble") != what:
            r["last"], r["seen"] = {**r["last"], "trouble": what}, None  # it is read again even if it comes back as it was
            block(**r["last"])


def _of_file(r, out):
    """(kind, fields) of a file, or None if there is no table in it. All rows of a long table go to the file `out`."""
    from . import turn

    f = r["file"]
    if r["of"]:
        t = _table_in(f, out, r["of"])
        return t and ("curves", {**t, "md": f"{t['title']}\n\n{t['md']}"})
    if f.suffix.lower() in tables.FILES:
        return (t := _table_in(f, out)) and ("table", t)
    if f.suffix.lower() in pictures.KINDS:
        try:
            if p := pictures.of(f):
                return "picture", p
        except (OSError, ValueError) as e:
            raise tables.Half(str(e)) from None
        raise tables.Half("it is gone")
    if f.suffix in tables.LOGS or f.stat().st_size > LARGE:  # what comes last matters
        with open(f, "rb") as x:
            x.seek(max(0, f.stat().st_size - 3_000_000))
            text = x.read().decode(errors="replace")
        lines = text.rstrip("\n").split("\n")
        text = turn.view("\n".join(lines[-LAST:]), None, len(text) + 1)  # no colours, and of a progress bar only how it stands
        return "say", {"md": _fenced(text[-MOST + 100 :]) if text.strip() else "no output", "end": True, **({"last": LAST} if len(lines) > LAST else {})}
    return _drawn(r["value"], r["where"]["id"])


def _table_in(f, out, of=None):
    args = [sys.executable, tables.__file__, f, out, *([json.dumps(of)] if of else [])]
    said = None
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=state.root) as run:
        try:
            while said is None:
                with suppress(subprocess.TimeoutExpired):
                    said, err = run.communicate(timeout=0.2)  # in short steps, as a stop comes only between them
        finally:
            run.kill()
    if run.returncode:
        raise ValueError((err.strip().splitlines() or [f"exit {run.returncode}"])[-1])
    t = json.loads(said)
    if "error" in t:
        raise (tables.Half if t["half"] else ValueError)(t["error"])
    if not t:
        return None
    what = t.pop("what")
    return {**t, "title": f"{state.rel(f)}{what}" + (f", {lost}" if (lost := tables.damaged(t)) else "")}


def _rows_of(id):
    """Where the interface finds all rows of a table; the block has only the first."""
    return state.dir / "tables" / f"{hashlib.sha256(id.encode()).hexdigest()[:16]}.json"


def resume():
    """After a restart: what was in the pane follows its file again."""
    for p in (state.dir / "pane").glob("*.json"):
        _resume(p)


def _resume(p):
    """A tile follows its file again, if it has one and is not closed."""
    with suppress(OSError, ValueError, TypeError, KeyError):
        b = json.loads(p.read_text())
        if not b.pop("closed", False) and b["id"] not in readers:
            last = None if b.get("state") == "waiting" else b
            _follow(b["follows"], state.root / os.path.expanduser(b["follows"]), {"id": b["id"], "pane": b["pane"]}, b.get("of"), last=last)


def _stamp(file):
    try:
        s = file.stat()
        return (s.st_mtime_ns, s.st_size) if stat.S_ISREG(s.st_mode) else None  # a pipe may never end
    except OSError:
        return None


def _drawn(value, id):
    """(the kind of block, its fields)"""
    from .jobs import Output

    if isinstance(value, Output):
        return "say", {"md": _fenced(value.shown())}
    if isinstance(value, (str, Path)) and not hasattr(value, "_repr_markdown_"):
        if p := "\n" not in str(value) and pictures.of(value):
            return "picture", p
        place = _place(str(value)) if "\n" not in str(value) else None
        if not place:
            return "say", {"md": str(value)}
        if place.file.suffix == ".md":
            return "say", {"md": place.text[place.start : place.stop]}
        code, first, _ = _lines(place)
        return "file", {"path": place.name, "code": code, "line": first, "title": f"{place.name}:{first}-{first + len(code.splitlines()) - 1}"}
    if t := tables.table(value):
        return "table", tables.save(t, _rows_of(id))
    if p := pictures.of(value):
        return "picture", p
    text = _markdown(value)
    return "say", {"md": _fenced(str(value) if hasattr(value, "to_markdown") else repr(value)) if text is None else text}


def _fetched(address):
    """A copy of a file in Google Cloud Storage, as it is now."""
    file = state.dir / "fetched" / address.removeprefix("gs://")
    state.make(file.parent)
    p = subprocess.run(["gcloud", "storage", "cp", address, str(file)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise OSError(f"gcloud storage cp {address}: {p.stderr.strip()[-500:]}")
    return file


def _file(name):
    """The file of this name in the project, or None."""
    try:
        f = state.root / os.path.expanduser(name := str(name))
        return f if name.strip() and "\n" not in name and f.is_file() else None
    except (OSError, ValueError):  # too long for a name
        return None


def _expected(value):
    """The file that is meant if there is none of this name (yet), None if this is a text."""
    name = str(value)
    if isinstance(value, Path) or re.fullmatch(r"[^\s#]+\.\w+", name) and Path(name).suffix.lower() in (*tables.FILES, *tables.LOGS, *pictures.KINDS) and not _place(name):
        return state.root / os.path.expanduser(name)
    return None


def _markdown(value):
    """What a value says of itself, as in a notebook, or None."""
    for f in ("_repr_markdown_", "to_markdown"):
        try:
            if isinstance(text := getattr(value, f)(), str):
                return text
        except Exception:  # noqa: S110  (a class instead of a value, a package that is missing …)
            pass
    return None


_outs = itertools.count(1)


def display(*values, display_id=None, update=False, **_):
    """IPython's display() for lane: what is more than text is shown to the user, too; with a display_id in the pane, where update() changes it."""
    from IPython.display import DisplayHandle

    display_id = f"out {next(_outs)}" if display_id is True else display_id
    for v in values:
        if display_id:
            show(v, display_id)
        elif tables.table(v, tables.FEW) or _markdown(v) is not None or hasattr(v, "savefig") or hasattr(v, "_repr_png_"):
            show(v)
        else:
            print(state.shell.display_formatter.format(v, include={"text/plain"})[0].get("text/plain", ""))
    return DisplayHandle(display_id) if display_id else None


def _place(path):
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


def _lines(place):
    """(code, number of its first line, how many more there are); of a whole file the beginning."""
    code = place.text[place.start : place.stop].rstrip("\n").split("\n")
    most = len(code) if place.part else 200
    return _cut("\n".join(code[:most]), place), place.text.count("\n", 0, place.start) + 1, len(code[most:])


def _fenced(code, lang=""):
    """A code block whose fence is longer than any inside it."""
    fence = "`" * max([3, *(len(x) + 1 for x in re.findall(r"`{3,}", code))])
    return f"{fence}{lang}\n{code}\n{fence}"


def _cut(text, place):
    return text if len(text) <= LONG else f"{text[:LONG]}\n[… {len(text) - LONG} more characters in {place.name}]"


def ask(question, options=None):
    """Ask the user and wait for the answer in this cell. options: list of short choices."""
    options = [options] if isinstance(options, str) else [str(o) for o in options or []]
    r = state.call("ask", question=str(question), options=options, _timeout=None)
    if r.get("declined"):
        from .hooks import Block

        raise Block("the user declined to answer")  # in a hook, what it was asked about does not run
    return r.get("answer")


def notify(text, title=None, urgent=False):
    """Tell the user now: a message in the interface, and a desktop notification if they look at something else."""
    state.send("notify", text=str(text), title=title or f"lane: {state.id}", urgent=urgent)


class UI:
    """The interface: ui.set(name, value), ui.status(text), ui.do("command")."""

    def set(self, name, value):
        """Share a value with interface plugins, which read it as state["name"]."""
        state.send("ui.set", name=name, value=json.loads(json.dumps(value, default=repr)))

    def status(self, text):
        """One short text in the status line; empty text removes it."""
        self.set("status", str(text))

    def look(self, timeout=3):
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

    def do(self, command):
        """Run an interface command, such as "fold all". What is for the user to decide (/trust, /cap, /model, …) is only proposed."""
        state.send("ui.do", command=command)


ui = UI()
