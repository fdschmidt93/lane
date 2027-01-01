"""Modules of the project follow their files: new bodies of functions go in place, for more the packages are loaded anew.

live.py takes over lane's own files and libraries statement by statement. In a big package that goes wrong without a word: tables,
metaclasses and what was computed at import keep parts of the old version. So here all counts as in a fresh process, or nothing does:
  * if only bodies changed, and nothing that ran at import has used them, every live function gets its new code, and all objects follow;
  * else the packages concerned, and what imports them, are imported again. Objects made before keep their old code, but are pickled as new ones;
  * if that fails, the modules that worked are back.
What the changed module had put into a table of another top-level module stays there, as only modules that import it are loaded anew."""

from __future__ import annotations

import ast
import contextlib
import functools
import gc
import importlib.util
import os
import re
import sys
import types
from collections.abc import Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any, SupportsIndex

if TYPE_CHECKING:
    from .live import Live

FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
# they only pass a function on
PLAIN = {
    "staticmethod",
    "classmethod",
    "property",
    "setter",
    "getter",
    "deleter",
    "abstractmethod",
    "override",
    "overload",
}
# These run for an object, so only if its class was used. The other special methods Python may call at any time.
OBJECT = {
    f"__{x}__"
    for x in "init post_init repr str call len iter next getitem setitem enter exit aenter aexit".split()
}


class Anew(list):
    """The names in the main namespace that still have old code, after `files` modules were loaded anew."""

    files = 0


def _names(node: ast.AST) -> set[str]:
    return {
        n.id if isinstance(n, ast.Name) else n.attr
        for n in ast.walk(node)
        if isinstance(n, (ast.Name, ast.Attribute))
    }


def _is_main(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and isinstance(node.test, ast.Compare) and "__name__" in _names(node.test)


def _kept(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Does a decorator keep the function, or what it gave, in a cache or a table?"""
    return any(not _names(d) & PLAIN for d in node.decorator_list)


def _outline(source: str) -> tuple[str, list[tuple[str, str | None, bool, str]]]:
    """(all but the bodies of functions as a text, [(name, class, _kept(), body)])."""
    tree, lines = ast.parse(source), source.splitlines()
    found: list[tuple[str, str | None, bool, str]] = []

    def visit(node: ast.AST, cls: str | None) -> None:
        if isinstance(node, FUNCS):
            first = node.body[0]
            found.append(
                (
                    node.name,
                    cls,
                    _kept(node),
                    "\n".join(
                        [lines[first.lineno - 1][first.col_offset :], *lines[first.lineno : node.end_lineno]]
                    ),
                )
            )
            node.body = []
        elif not isinstance(node, ast.expr):
            for x in ast.iter_child_nodes(node):
                visit(x, node.name if isinstance(node, ast.ClassDef) else cls)

    visit(tree, None)
    return ast.dump(tree), found


@functools.lru_cache(5000)
def _used(source: str) -> tuple[set[str], dict[str, set[str]]]:
    """(names used at import, {function or class: names it uses})."""
    ran: set[str] = set()
    uses: dict[str, set[str]] = {}

    def visit(node: ast.AST, cls: str | None) -> None:
        if isinstance(node, FUNCS):
            inside = set().union(*map(_names, node.body))
            if cls and node.name in OBJECT:
                uses.setdefault(f"object of {cls}", set()).update(inside)
            elif node.name[:2] == "__":
                ran.update(inside)
            uses.setdefault(node.name, set()).update(inside)
            if _kept(node):
                ran.add(node.name), ran.update(*map(_names, node.decorator_list))
            for x in [node.args, node.returns]:
                visit(x, cls) if x else None
            return
        if isinstance(node, ast.ClassDef):
            uses.setdefault(node.name, {f"object of {node.name}"}).update(*map(_names, node.bases))
            for x in [*node.decorator_list, *node.keywords]:
                ran.update(_names(x))
            cls = node.name
        elif isinstance(node, ast.Call):  # with what is handed to it
            ran.update(_names(node))
            return
        elif isinstance(node, ast.Attribute):
            ran.add(node.attr)
        elif isinstance(node, ast.Lambda) or _is_main(node):
            return
        elif isinstance(node, ast.ImportFrom):  # another name for it, as in the next case
            for x in node.names:
                uses.setdefault(x.asname or x.name, set()).add(x.name)
        elif isinstance(node, ast.Assign):
            for x in set().union(*map(_names, node.targets)):
                uses.setdefault(x, set()).update(_names(node.value))
        for x in ast.iter_child_nodes(node):
            visit(x, cls)

    visit(ast.parse(source), None)
    return ran, uses


def _bodies(old: str, new: str) -> list[tuple[str, str | None]] | None:
    """[(name, class)] of the functions with a new body, or None if more than that changed."""
    (was, a), (now, b) = _outline(old), _outline(new)
    if was != now:
        return None
    changed = [(x, y) for x, y in zip(a, b, strict=True) if x[3] != y[3]]
    if any(x[2] or x[0][:2] == "__" and x[0] not in OBJECT for x, _ in changed):
        return None
    return [(x[0], x[1]) for x, _ in changed]


def _ran(names: Iterable[tuple[str, str | None]], sources: Sequence[str]) -> bool:
    """Has code that runs at import used one of these functions, also by way of others?"""
    todo, seen = {f"object of {c}" if c and n in OBJECT else n for n, c in names}, set()
    while todo:
        name = todo.pop()
        seen.add(name)
        if len(seen) > 60:
            return True  # too much has to do with it to be sure
        word = re.compile(rf"\b{re.escape(name.removeprefix('object of '))}\b")
        for source in sources:
            if word.search(source):
                ran, uses = _used(source)
                if name in ran:
                    return True
                todo |= {f for f, used in uses.items() if name in used} - seen
    return False


def _pairs(old: types.CodeType, new: types.CodeType) -> Iterator[tuple[types.CodeType, types.CodeType]]:
    """The code objects of two versions, function by function."""
    yield old, new
    a, b = ([c for c in x.co_consts if isinstance(c, types.CodeType)] for x in (old, new))
    if [c.co_name for c in a] == [c.co_name for c in b]:
        for x, y in zip(a, b, strict=True):
            yield from _pairs(x, y)


def _in_place(live: Live, texts: dict[str, str]) -> bool:
    """Give all live functions of these files their new code; False, and nothing has changed, if Python does not allow it."""
    to: dict[tuple[str, types.CodeType], types.CodeType] = {}
    for name, new in texts.items():
        unit = live.units[name]
        pairs = _pairs(*(compile(s, unit.path, "exec", dont_inherit=True) for s in (unit.source, new)))
        to |= {(unit.path, a): b for a, b in pairs}  # the same code in two files is equal for Python
    found = [
        (f, code)
        for f in gc.get_objects()
        if type(f) is types.FunctionType and (code := to.get((f.__code__.co_filename, f.__code__)))
    ]
    if any(f.__code__.co_freevars != code.co_freevars for f, code in found):
        return False
    for f, code in found:
        doc = lambda c: (
            types.FunctionType(c, {}, None, None, tuple(types.CellType() for _ in c.co_freevars)).__doc__
        )
        if f.__doc__ == doc(f.__code__):
            f.__doc__ = doc(code)
        f.__code__ = code
    return True


def _concerned(live: Live, names: Iterable[str], mine: Sequence[str]) -> set[str]:
    """The first parts of the names of all modules to load again: of these, and of those that import them."""
    tops, more = {n.partition(".")[0] for n in names}, True
    while more:
        some = re.compile(rf"^[ \t]*(?:from|import)\b[^\n#]*\b(?:{'|'.join(map(re.escape, tops))})\b", re.M)
        more = {
            n.partition(".")[0]
            for n in mine
            if n.partition(".")[0] not in tops and some.search(live.units[n].source)
        }
        tops |= more
    return tops


def _again(
    live: Live, texts: Iterable[str], mine: Sequence[str]
) -> tuple[set[str], dict[str, types.ModuleType]]:
    """Import the packages anew. Returns (their first names, the old modules)."""
    tops = _concerned(live, texts, mine)
    old = {
        n: m
        for n, m in list(sys.modules.items())
        if n.partition(".")[0] in tops and (n in mine or not getattr(m, "__file__", None))
    }
    order = [(n, live.units[n].path) for n in mine if n in old]
    kept = {
        n: {d: getattr(live, d).pop(n, None) for d in ("units", "stamps", "tried", "effects")} for n in old
    }
    try:
        for n in old:
            del sys.modules[n]
        importlib.invalidate_caches()
        for n, path in order:
            if os.path.exists(path):
                importlib.import_module(n)
    except BaseException:
        for n in [n for n in sys.modules if n.partition(".")[0] in tops and n in live.units]:
            del sys.modules[n]
        sys.modules.update(old)
        for n, was in kept.items():
            for d, x in was.items():
                getattr(live, d).pop(n, None) if x is None else getattr(live, d).update({n: x})
        raise
    for n in old.keys() - sys.modules.keys():
        live.forget(n)
    for n, m in old.items():
        for x in [x for x in vars(m).values() if isinstance(x, type) and x.__module__ == n]:
            _saved_as_new(x)
    return tops, old


def _saved_as_new(old: type) -> None:
    """Objects of a class whose module was imported anew keep their code, but are pickled as those of the class that has its name now:
    pickle refuses any other, and what runs meanwhile could not write its checkpoint. A copy() stays with the old class."""
    was: Any = old.__reduce_ex__

    def reduce(self: Any, protocol: SupportsIndex) -> Any:
        out, new = was(self, protocol), getattr(sys.modules.get(old.__module__), old.__name__, None)
        by = sys._getframe(1).f_globals.get("__name__")
        if type(self) is not old or not isinstance(new, type) or isinstance(out, str) or by == "copy":
            return out
        make, args, *rest = out
        # partial(): pickle looks at the class once more if it is told to make an object of it
        return functools.partial(*(new if x is old else x for x in (make, *args))), (), *rest

    with contextlib.suppress(TypeError):
        old.__reduce_ex__ = reduce  # ty: ignore[invalid-assignment]


def _follow(live: Live, old: dict[str, types.ModuleType]) -> list[str]:
    """Names of cells and libraries that had something of the old modules get it from the new ones. Returns what is still old in cells."""
    for other in [None, *[n for n in list(live.units) if n not in old and n in sys.modules]]:
        ns = vars(sys.modules[other]) if other else live.main
        for k, v in list(ns.items()):
            name, x = live.taken.get(k, (None, None)) if other is None else (None, None)
            if isinstance(v, types.ModuleType):
                if old.get(v.__name__) is v and v.__name__ in sys.modules:
                    ns[k] = sys.modules[v.__name__]
                continue
            if name not in old and isinstance(v, (type, types.FunctionType)):
                name, x = v.__module__, v.__name__
            if name in old and getattr(old[name], x, None) is v:  # ty: ignore[no-matching-overload]
                new = vars(sys.modules[name]) if name in sys.modules else {}
                ns.update({k: new[x]}) if x in new else ns.pop(k)
        if other:  # what a library has made of them at import
            for n, m in old.items():
                if n in sys.modules and n.partition(".")[0] in live.units[other].source:
                    now = {
                        x: "new"
                        for x, v in vars(sys.modules[n]).items()
                        if x[:2] != "__" and v is not vars(m).get(x)
                    }
                    live.news.setdefault(other, {}).setdefault(n, {}).update(now)
                    live.fresh.add(other)

    def stale(v: Any) -> bool:
        kinds = v.__mro__ if isinstance(v, type) else type(v).__mro__
        return any(k.__module__ in old and getattr(old[k.__module__], k.__name__, None) is k for k in kinds)

    return [k for k, v in list(live.main.items()) if k[:1] != "_" and stale(v)]


def sync(live: Live, names: set[str]) -> tuple[dict[str, list[str]], dict[str, BaseException]]:
    """Load what changed in the project, with `names` among it. Returns ({module: names}, {module: error}) as Live.sync() does."""
    done: dict[str, list[str]] = {}
    failed: dict[str, BaseException] = {}
    texts: dict[str, str] = {}
    stamps: dict[str, tuple[int, ...]] = {}
    mine = [n for n in list(live.units) if n in sys.modules and live.whole(n)]
    for n in mine:
        path = live.units[n].path
        stamps[n] = live._stamp(path)
        try:
            live.tried[n] = text = live._read(path)
            if text == live.units[n].source:
                live.errors.pop(n, None)
                continue
            ast.parse(text)
            texts[n] = text
            # Python takes a cached text of the same second and size for this one
            with contextlib.suppress(OSError):
                os.unlink(importlib.util.cache_from_source(path))
        except (OSError, SyntaxError, ValueError) as e:
            live._note(n, path, e)
            live.errors[n] = e.with_traceback(None)
            if n in names:
                failed[n] = e
    if not texts:
        return done, failed
    bodies: dict[str, list[tuple[str, str | None]] | None] = {}
    for n, t in sorted(texts.items(), key=lambda x: len(x[1])):
        bodies[n] = None if getattr(live.units[n], "moved", False) else _bodies(live.units[n].source, t)
        if bodies[n] is None:
            break
    if (
        None not in bodies.values()
        and not _ran(
            [f for b in bodies.values() for f in b],  # ty: ignore[not-iterable]
            [texts.get(n, live.units[n].source) for n in mine],
        )
        and _in_place(live, texts)
    ):
        for n, t in texts.items():
            live._loaded(n, live.units[n].path, t, stamps[n])
            if bodies[n]:
                done[n] = sorted({c or f for f, c in bodies[n]})  # ty: ignore[not-iterable]
        return done, failed
    try:
        tops, old = _again(live, texts, mine)
    except BaseException as e:
        if live.stopped(e, *[live.units[n].path for n in texts]):
            raise
        for n in texts:
            live._note(n, live.units[n].path, e)
            live.errors[n], live.tried[n] = e, texts[n]
        first = next((n for n in texts if n.partition(".")[0] in live.units), next(iter(texts)))
        failed[first.partition(".")[0] if first.partition(".")[0] in live.units else first] = e
        return done, failed
    failed = {n: e for n, e in failed.items() if n in live.units}  # a file that is gone was needed by nobody
    stale = _follow(live, old)
    for top in sorted(tops):
        done[top] = Anew(stale)
        done[top].files, stale = sum(n.partition(".")[0] == top for n in old if n in live.units), []  # ty: ignore[missing-attribute]
    return done, failed
