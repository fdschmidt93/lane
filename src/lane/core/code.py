"""What Python code does, as far as its text says so: what a statement defines, reads, calls and changes, and what follows from an edit. Nothing runs here."""

import ast
import collections
import copy
import functools
from collections.abc import Collection, Iterable, Iterator, Mapping
from typing import Any

FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
IMPORTS = (ast.Import, ast.ImportFrom)


def outer(node: ast.AST) -> Iterator[ast.AST]:
    """Nodes that run when the statement runs: everything except function bodies."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        if isinstance(n, (*FUNCS, ast.Lambda)):
            todo += [
                *getattr(n, "decorator_list", []),
                *n.args.defaults,
                *[d for d in n.args.kw_defaults if d],
            ]
        else:
            todo += ast.iter_child_nodes(n)


def defines(node: ast.AST) -> set[str]:
    """The names that a statement gives a value, or deletes."""
    todo, out = [node], set()
    while todo:
        n = todo.pop()
        if isinstance(n, (*FUNCS, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, IMPORTS):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            out.add(n.id)
        elif not isinstance(n, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            todo += ast.iter_child_nodes(n)
    return out


def _path(node: ast.AST) -> set[str]:
    """`a.b.c` as text, with all that it begins with: a, a.b, a.b.c."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts, node = [node.attr, *parts], node.value
    if not isinstance(node, ast.Name):
        return set()
    parts = [node.id, *parts]
    return {".".join(parts[: i + 1]) for i in range(len(parts))}


def reads(node: ast.AST, skip: Collection[ast.AST] = ()) -> set[str]:
    """The names that a statement reads when it runs, `a.b` as well as `a`."""
    out = {node.target.id} if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) else set()
    for n in outer(node):
        if (
            isinstance(n, ast.Attribute)
            or isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)
            and n not in skip
        ):
            out |= _path(n)
    return out


def _called(node: ast.AST) -> list[ast.expr]:
    return [node.func] if isinstance(node, ast.Call) else getattr(node, "decorator_list", [])


def calls_of(node: ast.AST) -> set[str]:
    """The functions and classes that run when the statement runs."""
    return set().union(*[_path(f) for n in outer(node) for f in _called(n)])


def _values(node: ast.AST) -> list[ast.expr]:
    """What `x = a` or `x = {"k": a, "l": [b]}` stores: a, b."""
    todo, out = [node.value] if isinstance(node, (ast.Assign, ast.AnnAssign)) else [], []
    while todo:
        n = todo.pop()
        inner = n.values if isinstance(n, ast.Dict) else getattr(n, "elts", None)
        out += [n] if inner is None else []
        todo += inner or []
    return out


def _inside(node: ast.AST) -> set[str]:
    """The names of the module that a function reads when somebody calls it; of a class: its bases and what its methods read."""
    out = set().union(*map(_path, getattr(node, "bases", [])))
    for f in [n for n in outer(node) if isinstance(n, (*FUNCS, ast.Lambda))]:
        inner, own, free = list(ast.walk(f)), set(), set()
        for n in inner:
            if isinstance(n, ast.arg) or isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                own.add(n.arg if isinstance(n, ast.arg) else n.id)
            elif isinstance(n, ast.Global):
                free.update(n.names)
        names = set().union(*[_path(n) for n in inner if isinstance(n, (ast.Name, ast.Attribute))])
        out |= {x for x in names if x.split(".")[0] not in own - free}
    return out


def _writes(nodes: Iterable[ast.AST]) -> set[tuple[str, str]]:
    """What code changes in place: ("a", "append") for `a.append(1)`, ("a", "") for `a[0] = 1` or `a.b = 1`."""
    out: set[tuple[str, str]] = set()
    for n in nodes:
        stored = isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load)
        todo = (
            [(n, "")]
            if stored
            else [(n.target, "")]
            if isinstance(n, ast.AugAssign)
            else [(f, f.attr) for f in _called(n) if isinstance(f, ast.Attribute)]
        )
        for x, how in todo:
            while isinstance(x, (ast.Attribute, ast.Subscript)):
                x = x.value
            out |= {(x.id, how)} if isinstance(x, ast.Name) else set()
    return out


def _touches(node: ast.AST) -> set[str]:
    """`x.append(1)` or `x[0] = 1` at top level changes x, so it belongs with the statements that make x."""
    nodes = (
        [node]
        if isinstance(node, ast.AugAssign)
        else [node.value]
        if isinstance(node, ast.Expr)
        else getattr(node, "targets", [])
    )
    return {x for x, _ in _writes(nodes)}


class Stmt:
    """A statement of a file or a class. Its key is its text, and how often that was there before."""

    def __init__(self, key: tuple[str, int], node: ast.AST) -> None:
        self.key, self.node, self.defines = key, node, defines(node)
        self.imports = isinstance(node, IMPORTS)
        self.name = node.name if isinstance(node, (*FUNCS, ast.ClassDef)) else None


class Unit:
    """The statements of a file or a class, in order."""

    def __init__(self, source: ast.ClassDef | str, path: str = None) -> None:  # ty: ignore[invalid-parameter-default]
        self.source, self.path, self.stmts, self.flags, seen = source, path, [], 0, collections.Counter()
        self.tree = ast.parse(source, path) if isinstance(source, str) else source
        for n in self.tree.body:
            seen[text := ast.dump(n)] += 1
            self.stmts.append(Stmt((text, seen[text]), n))
            if isinstance(n, ast.ImportFrom) and n.module == "__future__":
                import __future__

                for a in n.names:
                    self.flags |= getattr(__future__, a.name).compiler_flag
        self.keys, self.names = {s.key for s in self.stmts}, names_of(self.stmts)
        self.known = {s.name: s.node for s in self.stmts if s.name}  # its functions and classes

    def at(self, line: int) -> tuple[str, int]:
        """The key of the statement in this line."""
        return next(
            s.key
            for s in reversed(self.stmts)
            if min([s.node.lineno, *[d.lineno for d in getattr(s.node, "decorator_list", [])]]) <= line
        )

    @functools.cached_property
    def inside(self) -> dict[str, set[str]]:
        """What the functions and classes read when they are called."""
        return {x: _inside(n) for x, n in self.known.items()}

    @functools.cached_property
    def wrote(self) -> dict[str, set[tuple[str, str]]]:
        """What they change in place then."""
        return {
            x: {(y, how) for y, how in _writes(ast.walk(n)) if y in self.inside[x]}
            for x, n in self.known.items()
        }

    def reach(self, node: ast.AST) -> set[str]:
        """The names that are read when a statement runs, also by the functions of this file that it uses."""
        names, more = set(), reads(node)
        while more:
            names |= more
            more = set().union(*[self.inside[x] for x in more if x in self.known]) - names
        return names

    def spread(self, names: set[str]) -> set[str]:
        """These names, and the functions and classes that read one of them when somebody calls them."""
        names, size = set(names), -1
        while size != len(names):
            size = len(names)
            names |= {x for x, inside in self.inside.items() if inside & names}
        return names

    def writes(self, node: ast.AST) -> set[tuple[str, str]]:
        """What a statement may change in place when it runs: see _writes()."""
        return _writes(outer(node)).union(*[self.wrote[x] for x in self.reach(node) if x in self.known])

    def plain(self) -> set[str]:
        """The classes, and the functions without decorators, whose name has no second meaning here."""
        n = collections.Counter(x for s in self.stmts for x in s.defines | _touches(s.node))
        return {
            x
            for x, node in self.known.items()
            if n[x] == 1 and (isinstance(node, ast.ClassDef) or not node.decorator_list)
        }


def names_of(stmts: list[Stmt]) -> set[str]:
    return set().union(*[s.defines for s in stmts])


def shape(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    """A function without what it does, or a class without its texts and the methods that do not matter when an object is made."""
    out, making = copy.copy(node), ("__new__", "__init__", "__post_init__")
    if isinstance(node, ast.ClassDef):
        out.body = [
            b
            for b in node.body
            if not isinstance(b, (*FUNCS, ast.Expr)) or getattr(b, "name", None) in making
        ]
    else:
        out.body = [b for b in node.body[:1] if isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant)]
    return ast.dump(out)


def span(node: ast.stmt) -> tuple[int, int]:
    return min([node.lineno, *[d.lineno for d in getattr(node, "decorator_list", [])]]), node.end_lineno  # ty: ignore[invalid-explicit-return]


def _origins(unit: Unit) -> set[tuple[str, str, str | None, str | None, int]]:
    """What each top-level import binds: (name, where it comes from)."""
    return {
        (
            (a.asname or a.name).split(".")[0],
            a.name,
            a.asname,
            getattr(s.node, "module", None),
            getattr(s.node, "level", 0),
        )
        for s in unit.stmts
        if s.imports
        for a in s.node.names
    }


def changes(
    old: Unit, new: Unit, news: Mapping[str, str], anew: Collection[str] = ()
) -> tuple[set[tuple[str, int]], set[str]]:
    """What follows from an edit that turns the unit `old`, which is loaded, into `new`: the keys of the statements that must
    run, and the names that mean something else or do something else.

    `news`: what other files have changed: {name: "new"} for another thing, "code" or "class" for the same one with new code. New code
    only counts for statements that call it, or an edit of a helper would run half a project again.
    `anew`: classes whose objects do not follow their new code, so that it counts as another thing."""
    imports, (was, now) = names_of([s for s in new.stmts if s.imports]), (_origins(old), _origins(new))
    same = {x[0] for x in was & now} - {x[0] for x in was ^ now}  # `import a` → `import a, b`: a is no news
    makes = {s.key: s.defines | _touches(s.node) - imports for s in [*old.stmts, *new.stmts]}
    fresh = {s.key: makes[s.key] - same if s.imports else makes[s.key] for s in [*old.stmts, *new.stmts]}
    todo = new.keys - old.keys

    # these get their new code in place, which is enough where they are only stored
    kept = (old.plain() & new.plain()) - set(anew)
    classes = {x for x, n in new.known.items() if isinstance(n, ast.ClassDef)} | {
        x for x in news if news[x] == "class"
    }
    # if only methods of a class have changed, objects made from it live on
    code = {
        s.name
        for s in new.stmts
        if s.key in todo and s.name in kept & classes and shape(s.node) == shape(old.known[s.name])
    }
    uses, calls, fills = {}, {}, {}
    for s in new.stmts:
        stored = _values(s.node)
        built = {
            max(_path(v.func), key=len, default="") for v in stored if isinstance(v, ast.Call)
        } & classes  # `x = C(...)`
        uses[s.key] = reads(s.node, [v for v in stored if getattr(v, "id", None) in kept])
        calls[s.key] = calls_of(s.node) - built if makes[s.key] else set()
        fills[s.key] = {x for x, _ in new.writes(s.node)}

    dirty = {x for x in news if news[x] == "new"}.union(*[fresh[k] for k in old.keys - new.keys])
    dirty |= {"*"} if old.names - new.names else set()  # `from a import *` may have what is gone here
    last = {x: i for i, s in enumerate(new.stmts) if not s.imports for x in s.defines}
    while True:
        for i, k in enumerate(s.key for s in new.stmts):
            if k in todo:  # `x = 1; y = f(x); x = 2`: before the second runs again, the first must
                dirty |= fresh[k] | {x for x in uses[k] - makes[k] if last.get(x, 0) > i}
        dirty -= code
        other = new.spread(dirty | code | news.keys())  # what does something else when it is called
        more = {k for k in new.keys - todo if (makes[k] | uses[k] | fills[k]) & dirty or calls[k] & other}
        if not more:
            return todo, other
        todo |= more


def kept_data(old: Any, new: Any, dirty: Iterable[str]) -> set[str]:
    """The names in a class whose values stay, as their lines are the same and nothing they use has changed."""
    old, new = Unit(old), Unit(new)
    todo = changes(old, new, dict.fromkeys(dirty, "new"))[0]
    return names_of(
        [s for s in new.stmts if isinstance(s.node, (ast.Assign, ast.AnnAssign)) and s.key not in todo]
    )


def imported_as(tree: ast.Module, package: str, module: str, names: Mapping[str, str]) -> dict[str, str]:
    """What a file calls the names of `module` that it imports: {"x": value} or {"module.x": value}, for `names` = {"x": value}."""
    out: dict[str, str] = {}
    for a, n in [(a, i) for s in tree.body for i in outer(s) if isinstance(i, IMPORTS) for a in i.names]:
        here = a.asname or a.name
        if isinstance(n, ast.Import):
            whole = a.name == module or not a.asname and a.name.startswith(module + ".")
            here = a.asname or module
        else:
            source = (
                ".".join([*package.split(".")[: -n.level + 1 or None], *filter(None, [n.module])])
                if n.level
                else n.module
            )
            whole = f"{source}.{a.name}" == module
            if source == module and a.name == "*":
                out |= {x: v for x, v in names.items() if not x.startswith("_")} | {"*": "new"}
            elif source == module and a.name in names:
                out[here] = names[a.name]
        if whole:
            out |= {f"{here}.{x}": v for x, v in names.items()}
    return out
