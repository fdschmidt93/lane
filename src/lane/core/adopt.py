"""How a file that runs again keeps what is there: tables keep what others put into them, functions and classes stay the same objects with new code."""

from __future__ import annotations

import abc
import ast
import collections
import contextlib
import copy
import gc
import sys
import types
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from types import CodeType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import enum

    from lane.core.code import Unit

CHANGE = set(
    "append appendleft extend insert add update setdefault pop popitem popleft remove discard clear sort reverse".split()
)

Table = dict | list | set  # one that a statement can put things into

# -- tables: what a statement has put into them -------------------------------------------------------------


def tables_in(v: object, deep: int = 1) -> Iterator[Table]:
    """v and the lists, dicts and sets in it, if it is one itself."""
    if isinstance(v, (dict, list, set)) and type(v).__module__ in ("builtins", "collections"):
        yield v
        for x in list(v.values() if isinstance(v, dict) else v) if deep else ():
            yield from tables_in(x, deep - 1)


def filled(ns: Mapping[str, object], writes: Collection[tuple[str, str]]) -> list[tuple[Table, bool]]:
    """The tables that a statement may change: [(table, does it use setdefault()?)]."""
    names = {x for x, how in writes if not how or how in CHANGE}
    return [*{id(t): (t, (x, "setdefault") in writes) for x in names for t in tables_in(ns.get(x))}.values()]


def _without(a: list[Any], b: list[Any]) -> list[tuple[int, Any]]:
    """[(place, item)] of the list `a`, without what is in `b`, too."""
    n = collections.Counter(map(id, b))
    out = []
    for i, x in enumerate(a):
        n[id(x)] -= 1
        out += [(i, x)] if n[id(x)] < 0 else []
    return out


def _undo(v: Table, was: Any, now: Any, shared: bool) -> Callable[[], None] | None:
    """A function that takes back what turned the table `v` from `was` into `now`, and nothing that others do; None if that is nothing.
    `shared`: a list that it got for a new key is there for others, too, as with setdefault()."""
    if isinstance(v, dict):
        came = {k: x for k, x in now.items() if was.get(k, v) is not x}
        gone = {k: x for k, x in was.items() if now.get(k, v) is not x}
        inner = [
            x for x in came.values() if (shared or isinstance(v, collections.defaultdict)) and [*tables_in(x)]
        ]
        clean = [f for x in inner if (f := _undo(x, type(x)(), copy.copy(x), False))]

        def back() -> None:
            for f in clean:
                f()
            for k in [
                k for k, x in came.items() if v.get(k, came) is x and not (x and any(x is i for i in inner))
            ]:
                del v[k]
            for k, x in gone.items():
                v.setdefault(k, x)
    elif isinstance(v, set):
        came, gone = now - was, was - now

        def back() -> None:
            v.difference_update(came), v.update(gone)
    else:
        # `came` is a list, as _merge() looks through lists
        came = [x for _, x in _without(now, was)]
        gone = _without(was, now)

        def back() -> None:
            for x in reversed(came):
                if at := [i for i, y in enumerate(v) if y is x]:
                    del v[at[-1]]
            for i, x in gone:
                v.insert(i, x)

    return back if came or gone else None


def track(
    tables: Sequence[tuple[Table, bool]],
    undo: list[tuple[Table | None, Callable[[], None]]],
    do: Callable[[], object],
) -> list[tuple[Table, Callable[[], None]]]:
    """Run do(); returns [(table, function that takes back what it did to it)], also added to `undo`."""
    was, done = [copy.copy(t) for t, _ in tables], []
    try:
        do()
    finally:
        now = [copy.copy(t) for t, _ in tables]  # at once, as jobs may be filling them, too
        done += [
            (t, back)
            for (t, shared), a, b in zip(tables, was, now, strict=True)
            if (back := _undo(t, a, b, shared))
        ]
        undo += done
    return done


# -- the old functions and classes become the new ones ------------------------------------------------------


def shift(code: CodeType, delta: int, path: str) -> CodeType:
    consts = tuple(shift(c, delta, path) if isinstance(c, types.CodeType) else c for c in code.co_consts)
    return code.replace(
        co_firstlineno=max(1, code.co_firstlineno + delta), co_consts=consts, co_filename=path
    )


def functions_in(obj: Any, seen: tuple[Any, ...] = ()) -> Iterator[types.FunctionType]:
    """Plain functions inside a function, the wrapper of a decorator or a class (for keeping line numbers right)."""
    if isinstance(obj, (staticmethod, classmethod)):
        obj = obj.__func__
    if not isinstance(obj, type) and getattr(obj, "__wrapped__", None) is not None:
        yield from functions_in(obj.__wrapped__)
    if isinstance(obj, types.FunctionType):
        yield obj
        for c in obj.__closure__ or ():  # a wrapper that does not say what it wraps
            with contextlib.suppress(ValueError):  # an empty one
                if isinstance(f := c.cell_contents, types.FunctionType) and not any(f is x for x in seen):
                    yield from functions_in(f, (*seen, obj))
    elif isinstance(obj, property):
        yield from (f for f in (obj.fget, obj.fset, obj.fdel) if isinstance(f, types.FunctionType))
    elif isinstance(obj, type):
        for v in list(vars(obj).values()):
            if not isinstance(v, type):
                yield from functions_in(v)


def adopt_function(old: types.FunctionType, new: types.FunctionType, closure: bool = False) -> bool:
    """Give the old function the code of the new one. With `closure` also what it has closed over: the wrapper that a decorator made."""
    if old is new:
        return True
    free = old.__code__.co_freevars
    if old.__qualname__ != new.__qualname__:  # another function that took over the name
        return False
    if (
        free != new.__code__.co_freevars
        or old.__globals__ is not new.__globals__
        or free not in ((), ("__class__",))
        and not closure
    ):
        return False
    for name, a, b in zip(free, old.__closure__ or (), new.__closure__ or (), strict=True) if closure else ():
        with contextlib.suppress(ValueError):  # it may be empty
            if name != "__class__":
                a.cell_contents = old if b.cell_contents is new else b.cell_contents
    old.__code__, old.__defaults__, old.__kwdefaults__ = new.__code__, new.__defaults__, new.__kwdefaults__
    old.__doc__ = new.__doc__
    old.__annotations__ = new.__annotations__ if sys.version_info < (3, 14) else {}
    if sys.version_info >= (3, 14):
        old.__annotate__ = new.__annotate__
    old.__dict__.clear()
    old.__dict__.update(new.__dict__)
    return True


_SKIP = {"__dict__", "__weakref__", "__qualname__", "__name__", "_abc_impl"}


def adopt_class(
    old: type, new: type, swap: Sequence[tuple[Any, Any]] = (), data: Collection[str] = ()
) -> bool:
    """Turn the old class into the new one, keeping its identity. False if Python does not allow it.

    `swap` has pairs (new, old) of classes that were kept, for the bases; `data` names what keeps its value."""
    if old is new:
        return True
    if (
        type(old) is not type(new)
        or type(old) not in (type, abc.ABCMeta)
        or old.__qualname__ != new.__qualname__
        or "__slots__" in {*vars(old), *vars(new)}
    ):
        return False
    before, bases = dict(vars(old)), tuple(next((o for n, o in swap if n is b), b) for b in new.__bases__)
    try:
        if old.__bases__ != bases:
            old.__bases__ = bases
    except TypeError:
        return False
    for k in [k for k in before if k not in vars(new) and k not in _SKIP]:
        with contextlib.suppress(AttributeError, TypeError):
            delattr(old, k)
    for k, v in list(vars(new).items()):
        was = before.get(k)
        if k in _SKIP or k in data and k in before:
            continue
        if (
            isinstance(v, types.FunctionType)
            and isinstance(was, types.FunctionType)
            and adopt_function(was, v)
        ):
            continue  # in place, so stored bound methods follow
        if isinstance(v, type) and isinstance(was, type) and adopt_class(was, v):
            continue
        with contextlib.suppress(AttributeError, TypeError):
            setattr(old, k, v)
    for c in gc.get_referrers(new):
        if isinstance(c, types.CellType):
            c.cell_contents = old  # so super() keeps working, also in decorated methods
    return True


def keep_members(old: type[enum.Enum], new: type[enum.Enum]) -> None:
    """Members of an Enum that others hold stay its members, so comparing with them still works."""
    for name, now in list(new.__members__.items()):
        was = old.__members__.get(name)
        if was is None or was.value != now.value:
            continue
        with contextlib.suppress(TypeError):
            was.__class__ = new
            was.__dict__.update(now.__dict__)
            new._member_map_[name] = was
            for v in [v for v, x in new._value2member_map_.items() if x is now]:
                new._value2member_map_[v] = was
            here: Any = vars(new).get(name)
            if here is now:
                type.__setattr__(new, name, was)
            elif getattr(here, "member", None) is now:
                here.member = was


def swap_in(table: Any, to: Mapping[int, object]) -> None:
    """Put to[id(x)] in the place of every x in a list, dict or set."""
    if type(table) is set:
        for x in [x for x in table if id(x) in to]:
            table.remove(x), table.add(to[id(x)])
        return
    for k, x in list(table.items() if isinstance(table, dict) else enumerate(table)):
        if id(x) in to:
            table[k] = to[id(x)]
    for k in [k for k in table if id(k) in to] if isinstance(table, dict) else ():
        table[to[id(k)]] = table.pop(k)


def named(ns: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """The names of a namespace, without IPython's _, __ and _12."""
    return [(k, v) for k, v in list(ns.items()) if k.strip("_") and not k.strip("_").isdigit()]


def objects_made(unit: Unit) -> dict[str, ast.AST]:
    """The names that `def`, `class` and `x = lambda` make, with their statements."""
    lambdas = [
        s.node for s in unit.stmts if isinstance(s.node, ast.Assign) and isinstance(s.node.value, ast.Lambda)
    ]
    return {n.targets[0].id: n for n in lambdas if isinstance(n.targets[0], ast.Name)} | unit.known


def borrowed(x: str, v: object, ns: Mapping[str, object]) -> bool:
    """Is `v` the thing of another name, to which `x` only points as well?"""
    return getattr(v, "__name__", None) != x and any(o is v for k, o in named(ns) if k != x)
