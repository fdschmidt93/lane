"""The files of a session that are its own: kit.py with its functions, copies of lane's modules in live/, libraries in lib/."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import os
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import lane
from lane.core import packages
from lane.core.code import IMPORTS, defines

from . import state

HERE = Path(lane.__file__).parent / "live"
shown: dict[str, Any] = {}  # name -> what kit.py last put there in the namespace


def load_kit() -> None:
    """Load kit.py, at first a copy of the template. If it fails: the last one that did load, and the next sync() says why."""
    own, last = state.dir / "kit.py", state.dir / ".kit.py"
    if not own.exists():
        state.store(own, (HERE / "kit.py").read_bytes())
    spec = importlib.util.find_spec("kit")  # a project may have a module `kit`; a plain folder is none
    state.kit = (
        "lane_kit"
        if spec and (spec.origin or any(any(Path(d).glob("*.py")) for d in spec.submodule_search_locations))  # ty: ignore[not-iterable]
        else "kit"
    )
    for path in (own, last, HERE / "kit.py"):
        try:
            state.live.import_file(state.kit, str(path))
            break
        except Exception:
            if path.parent == HERE:
                raise
    if path != own:
        state.live.units[state.kit].path, state.live.stamps[state.kit] = str(own), None
    sys.modules["lane_kit"] = sys.modules[state.kit]  # for libraries: a name that is right in every project
    show_kit()


def show_kit() -> None:
    """Put what kit.py defines into the namespace, unless a cell has given the name another meaning."""
    source, ns, module = state.live.units[state.kit].source, state.shell.user_ns, sys.modules[state.kit]
    lanes = {
        x for n in ast.parse((HERE / "kit.py").read_text()).body if isinstance(n, IMPORTS) for x in defines(n)
    }
    # only kit.py needs those modules; re and types such as Job are for all
    lanes = {x for x in lanes if getattr(getattr(module, x, None), "__name__", "").startswith("lane.")}
    names = {x for n in ast.parse(source).body for x in defines(n) if not x.startswith("_")} - lanes
    now = {x: getattr(module, x) for x in names if hasattr(module, x)}
    for x in {**shown, **now}:
        if x not in ns or x in shown and ns[x] is shown[x] or x in now and shown.get(x) is not now[x]:
            if x in ns and x not in shown and x in now:
                state.live.moved(x, state.kit)
            ns.pop(x, None)
            if x in now:
                ns[x] = now[x]
    shown.clear(), shown.update(now)
    state.given |= set(now)
    with contextlib.suppress(OSError):
        state.store(state.dir / ".kit.py", source.encode())


def copies() -> None:
    """A file in live/ of the session takes the place of lane's module of that name, until it is deleted."""
    mine = {f"lane.live.{p.stem}": str(p.resolve()) for p in (state.dir / "live").glob("*.py")}
    for name in {*mine, *state.live.redirect}:
        if state.live.redirect.get(name) != mine.get(name) and name in state.live.units:
            state.live.move(name, mine.get(name))


def nearer() -> None:
    """A library that is now also in a more important folder is taken from there."""
    dirs = [os.path.realpath(d) for d in folders()]
    for name, unit in sorted(state.live.units.items()):  # a package before what is in it
        file = name.replace(".", "/")
        at = next(
            (i for i, d in enumerate(dirs) if unit.path in (f"{d}/{file}.py", f"{d}/{file}/__init__.py")), 0
        )
        if any(os.path.isfile(f"{d}/{file}{x}") for d in dirs[:at] for x in (".py", "/__init__.py")):
            state.live.move(name, None)


def copy_of(module: str) -> Path:
    """The path of the session's own copy of a module of lane, made from lane's if there is none yet."""
    name = module.removeprefix("lane.live.").removesuffix(".py")
    if name == "kit":
        return state.dir / "kit.py"
    if not (HERE / f"{name}.py").is_file():
        raise LookupError(
            f"lane has no module {name!r}; it has {', '.join(sorted(p.stem for p in HERE.glob('[a-z]*.py')))}"
        )
    own = state.dir / "live" / f"{name}.py"
    if not own.exists():
        state.store(own, (HERE / f"{name}.py").read_bytes())
    return own


def sync() -> tuple[dict[str, list[str]], dict[str, BaseException]]:
    """Take over every file that was changed. Returns ({module: names}, {module: error})."""
    if not state.dir.exists():  # `git clean -dfx` deletes it
        try:
            state.make(state.dir)
        except FileNotFoundError:  # with the project: whoever wants to do something there hears of it
            return {}, {}
        (state.dir / "kit.py").write_text(state.live.units[state.kit].source)
    if not (state.dir / "kit.py").exists():
        state.store(state.dir / "kit.py", (HERE / "kit.py").read_bytes())
    copies(), nearer()
    done, failed = state.live.sync()
    if done:  # kit.py may import from any file
        show_kit()
    return done, failed


def told(done: Mapping[str, list[str]], failed: Mapping[str, BaseException]) -> str:
    """What sync() returned, as a text for the agent."""
    from .cells import explain

    rows: list[str] = []
    for m, names in done.items():
        if hasattr(names, "files"):
            old = (
                f"; {', '.join(names[:6])}{', …' if len(names) > 6 else ''} still {'has' if len(names) == 1 else 'have'} the old code"
                if names
                else ""
            )
            rows.append(
                f"[live: {m} was loaded anew{f' ({names.files} modules)' if names.files > 1 else ''}{old}]"  # ty: ignore[unsupported-operator]
            )
            continue
        gone = [n for n in names if not hasattr(sys.modules.get(m), n)]
        parts = [
            f"{what} {', '.join(x[:6])}{', …' if len(x) > 6 else ''}"
            for what, x in (("now has the new", [n for n in names if n not in gone]), ("no longer has", gone))
            if x
        ]
        rows.append(f"[live: {m.replace('lane.live.', '')} {' and '.join(parts)}]")
    for m, e in failed.items():
        if isinstance(e, FileNotFoundError) and str(e.filename) == state.live.units[m].path:
            rows.append(f"[live: the file of {m} is gone; what was loaded from it stays]")
        else:
            rows.append(f"[not loaded, {_active(m)} version of {m} stays active]\n{explain(e)}")
    return "\n".join(rows)


def _active(module: str) -> str:
    """Whose version is loaded now: lane's, if none of the session's own has loaded since it began."""
    file = HERE / f"{'kit' if module == state.kit else module.removeprefix('lane.live.')}.py"
    return (
        "lane's" if file.is_file() and file.read_text() == state.live.units[module].source else "the previous"
    )


def follows(file: str) -> bool:
    """Does saving this file change something in this process at once?"""
    own = os.path.realpath(state.dir)
    dirs = (os.path.realpath(d) for d in [*folders("plugins"), *folders()])
    return file.startswith((f"{own}/live/", *(f"{d}/" for d in dirs))) or any(
        os.path.basename(u.path) == os.path.basename(file) and os.path.realpath(u.path) == file
        for u in list(state.live.units.values())
    )


def outline(path: Path | str) -> list[str]:
    """One line per public function or class of a module."""
    try:
        tree = ast.parse(Path(path).read_text())
    except (SyntaxError, OSError, ValueError) as e:
        return [f"(cannot read: {e})"]
    out: list[str] = []
    for n in tree.body:
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) or n.name.startswith("_"):
            continue
        out.append(line(n, marks=False))
    return out


def line(n: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Assign, marks: bool = True) -> str:
    """A function or class in one line, as its source says, `marks`: with its decorators."""
    if isinstance(n, ast.Assign):  # f = lambda x: …
        return f"{n.targets[0].id}({ast.unparse(n.value.args)})"  # ty: ignore[missing-attribute]
    doc = (ast.get_docstring(n) or "").split("\n")[0]
    head = (
        f"class {n.name}"
        if isinstance(n, ast.ClassDef)
        else f"{n.name}({ast.unparse(n.args)}){f' -> {ast.unparse(n.returns)}' if n.returns else ''}"
    )
    return (
        "".join(f"@{ast.unparse(d)} " for d in n.decorator_list if marks)
        + head
        + (f"  # {doc}" if doc else "")
    )


def signatures(source: str) -> str:
    """A module as you read it in the system prompt: functions with their docstrings, but without imports and code."""
    rows, out = source.split("\n"), set()
    tree = ast.parse(source)
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # lane's own decorators
            out |= {
                k
                for d in n.decorator_list
                if ast.unparse(d).startswith("files.")
                for k in range(d.lineno, d.end_lineno + 1)  # ty: ignore[unsupported-operator]
            }
            first = n.body[1:2] if ast.get_docstring(n) is not None else n.body[:1]
            if first and first[0].lineno > n.lineno:
                out |= {*range(first[0].lineno, n.end_lineno + 1)}  # ty: ignore[unsupported-operator]
    out |= {
        k
        for n in tree.body
        if isinstance(n, IMPORTS) or n is tree.body[0] and ast.get_docstring(tree)
        for k in range(n.lineno, n.end_lineno + 1)  # ty: ignore[unsupported-operator]
    }
    return re.sub(r"\n{3,}", "\n\n", "\n".join(x for k, x in enumerate(rows, 1) if k not in out)).strip()


def folders(part: str = "lib") -> list[Path]:
    """Where libraries or plugins are, the most important first: of this session, of the project, of the user for all projects, of packages."""
    return [state.dir / part, state.home / part, *packages.folders(state.config.get("userDir"), part)]


def index(where: Iterable[Path] | None = None) -> str:
    """Each library with what it is for and the signatures in it; only their names if that gets long."""
    found, full, short = {}, [], []
    for d in where or folders():
        for p in sorted([*d.glob("*.py"), *d.glob("*/__init__.py")]):
            found.setdefault(p.parent.name if p.name == "__init__.py" else p.stem, p)
    for name, p in found.items():
        try:
            doc = (ast.get_docstring(ast.parse(p.read_text())) or "").split("\n")[0]
        except (SyntaxError, OSError, ValueError):
            doc = "(does not parse)"
        with contextlib.suppress(ValueError):  # an odd module that has no __spec__
            if (
                name.isidentifier()
                and (spec := importlib.util.find_spec(name))
                and spec.origin
                and os.path.realpath(spec.origin) != str(p.resolve())
            ):
                doc = f"cannot be imported, `import {name}` gives {spec.origin}; give it another name"
        if not name.isidentifier():
            doc = "cannot be imported by this name; give it another name"
        inside = outline(p)
        names = [re.match(r"(?:class )?(\w*)", x)[1] for x in inside]
        short.append(
            f"{name}: {doc}{' — ' if doc else ''}{', '.join(names[:10])}{', …' if len(names) > 10 else ''}"
        )
        full += [
            f"{name}: {doc}".rstrip(),
            *(
                "  " + re.sub(r"^(class )?(?=\w)", lambda m, n=name: f"{m[0]}{n}.", x)
                for x in inside
                if "cannot be imported" not in doc
            ),
        ]
    return "\n".join(full if len("\n".join(full)) < 6000 else short)
