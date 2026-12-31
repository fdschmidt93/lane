"""Live modules: when a file changes, run only what changed, in place, or change nothing at all. (For those of the project: project.py.)

A loaded file stays an ordinary Python module. After an edit:
  * only changed top-level statements run, plus those that depend on them, here and in files that import from it;
  * functions and classes keep their identity, so callbacks, tables, `from x import f` copies and
    existing objects all follow the new code;
  * plain data (`count = 0`), also in a class, keeps its live value while its own line is unchanged;
  * whatever a statement registered (hooks, timers, keys, ...) or put into a table is taken out before it runs again;
  * until all has run, the last version works; if anything raises, it stays, with its registrations and tables;
  * a line that was only moved does not run again; importlib.reload() runs all of them.
"""
import ast
import collections
import contextlib
import copy
import enum
import functools
import gc
import importlib.machinery
import importlib.util
import os
import re
import sys
import threading
import time
import traceback
import types

from . import adopt, code, project, version

STDLIB = os.path.dirname(os.path.realpath(os.__file__))
LANE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
FAULTS = Exception, SystemExit, KeyboardInterrupt  # what goes wrong in code that is not lane's; anything else, such as a Stop, comes from outside


class Registry(list):
    """A list whose entries remember which statement added them, so reloading can take them back.

    What a thread adds and drops while it loads a file counts for others only when all of the file has run: see Live._change()."""

    def __init__(self, live):
        super().__init__()
        self.live, self.lock = live, threading.RLock()
        live.registries.append(self)

    def add(self, item):
        name, key = self.live.current
        if key == "?":  # see Live._hook()
            frame = sys._getframe(1)
            while frame and (frame.f_globals.get("__name__"), frame.f_code.co_name) != (name, "<module>"):
                frame = frame.f_back
            key = frame and frame.f_lineno
        item["src"] = name, key
        if self.live.change:
            self.live.change.came.append((self, item))
        else:
            with self.lock:
                super().append(item)
        return item

    append = add

    def now(self):
        """What counts for this thread."""
        if not (change := self.live.change):
            return list(self)
        return [x for x in self if not any(x is g for g in change.gone)] + [x for r, x in change.came if r is self]

    def take(self, test):
        """Remove the entries that pass the test, without closing them."""
        with self.lock:
            gone = [x for x in self if test(x)]
            self[:] = [x for x in self if not any(x is g for g in gone)]
        return gone

    def drop(self, test):
        """Remove and close the entries that pass the test."""
        if not (change := self.live.change):
            gone = _close(self.take(test))
            for x in gone:
                if x["src"][0] == "__main__":
                    self.live.dropped(getattr(x.get("do"), "__name__", ""))
            return gone
        change.gone += [x for x in self.now() if test(x)]

    def __delitem__(self, i):
        gone = self.now()[i] if isinstance(i, slice) else [self.now()[i]]
        self.drop(lambda x: any(x is g for g in gone))

    def remove(self, item):
        del self[self.now().index(item)]

    def pop(self, i=-1):
        item = self.now()[i]
        del self[i]
        return item

    def clear(self):
        del self[:]


def _close(items):
    for x in items:
        if callable(x.get("close")):
            with contextlib.suppress(Exception):
                x["close"]()
    return items


class Live:
    """Keeps the modules under `roots` in step with their files."""

    def __init__(self, main=None):
        self.main = main if main is not None else {}
        self.roots, self.registries, self.skip = [], [], [STDLIB]
        self.units, self.redirect = {}, {}  # module -> its path and the text that is loaded; -> another file that takes its place
        self.stamps, self.tried, self.missing = {}, {}, set()  # what _look() has seen: of the file, its text; files that are away
        self.errors, self.failed = {}, {}  # module -> why it did not load; plugin -> the files on which that depends
        self.taken = {}  # name in the main namespace -> (module, name) it was imported from
        self.starred = set()  # modules of which a cell has imported *: what they get later comes, too
        self.late = {}  # what sync() had loaded when it was stopped, for the next one
        self.news, self.fresh = {}, set()  # module -> {other: what changed there for it}, see code.changes(); those that have to load it
        self.effects = {}  # module -> {statement: what it put into tables, see adopt.track()}
        self.dropped = lambda what: None  # called when a hook or the like that a cell made was taken back
        self.moved = lambda what, name: None  # called when a function of a cell, which was a hook or the like, stands in file `name` now
        self.good, self.began = {}, {}  # the texts() of lane's own modules when the last step that worked began, and when this turn did
        self.anew = ()  # classes of which an object must be made again when their code changes, as it has drawn itself already
        self.lock, self.here = threading.RLock(), threading.local()
        self._hook()

    @property
    def current(self):
        """(module, statement) that this thread is loading; what it registers belongs to that."""
        return getattr(self.here, "current", (None, None))

    @current.setter
    def current(self, value):
        self.here.current = value

    @property
    def change(self):
        """What the file that this thread loads has registered (.came) and dropped (.gone) so far; None if it loads none."""
        return getattr(self.here, "change", None)

    @contextlib.contextmanager
    def _change(self, name, stale):
        """What file `name` registers while it runs counts when all went well. Then the entries that are `stale` end."""
        outer = self.change
        self.here.change = change = types.SimpleNamespace(came=[], gone=[x for r in self.registries for x in r if stale(x)])
        try:
            yield
        except BaseException:
            _close([x for _, x in change.came])
            raise
        finally:
            self.here.change = outer
        gone = {id(x) for x in change.gone}
        for r in self.registries:
            with r.lock:
                r[:] = [x for x in [*r, *[x for q, x in change.came if q is r]] if id(x) not in gone]
        _close(change.gone)
        for x in change.gone:
            if x["src"][0] in (None, "__main__") and (what := getattr(x.get("do"), "__qualname__", "")).isidentifier():
                self.moved(what, name)

    # -- which modules are live ----------------------------------------------------------------
    def add_root(self, path, own=False):
        """Follow modules under `path`. With own=True it is also importable, after all else, and its hooks are tracked exactly."""
        path = os.path.realpath(path)
        if path not in [r for r, _ in self.roots]:
            self.roots.append((path, own))
        if own and path not in sys.path:
            sys.path.append(path)

    def import_file(self, name, path):
        """Import one file as module `name` and follow it. If it fails, nothing of it stays."""
        folder = os.path.dirname(os.path.realpath(path))
        if folder not in [r for r, _ in self.roots]:
            self.roots.append((folder, True))
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except BaseException as e:
            self.forget(name)
            self._note(name, path, e)
            raise
        return module

    @staticmethod
    def stopped(e, *paths):
        """Was `e` a stop that hit lane at its work with these files, and not one of them, which may hang?"""
        return not isinstance(e, FAULTS) and not any(f.f_code.co_filename in paths for f, _ in traceback.walk_tb(e.__traceback__))

    def _note(self, name, path, e):
        """The file failed with `e`: keep how the files stood that had to do with it. If a module is missing, any new one may help."""
        files = {path, getattr(e, "filename", None), *[f.f_code.co_filename for f, _ in traceback.walk_tb(e.__traceback__)]}
        self.failed[name] = {} if isinstance(e, ModuleNotFoundError) else {f: self._stamp(f) for f in files if f}

    def hopeless(self, name, path):
        """Has the file failed to load, and none of the files changed since that had to do with it?"""
        times = self.failed.get(name, {})
        return path in times and all(self._stamp(f) == t for f, t in times.items())

    def leave_out(self, name, files, since):
        """Do not load a plugin again before one of these files changes. False if one has, after `since`."""
        times = {f: self._stamp(f) for f in files}
        if any(t[0] > since * 1e9 for t in times.values()):
            return False
        self.failed[name] = times
        return True

    def find_spec(self, name, path=None, target=None):
        """Python asks this last. importlib.reload(kit) needs it, as kit.py is in no folder where Python looks."""
        if name in self.units:
            return importlib.util.spec_from_file_location(name, self.units[name].path)

    def alone(self, name, path):
        """An error if `import name` gives another file than `path`. A plain folder of that name does not count: a file goes before it."""
        there = importlib.util.find_spec(name)
        origin = there and there.origin
        if there and (origin or name in sys.modules) and os.path.realpath(origin or "") != os.path.realpath(path):
            raise ImportError(f"there is a module {name} already{f', {origin}' if there.has_location else ''}; give the file another name")

    def forget(self, name):
        """Drop a module and everything it registered."""
        self._unregister(name)
        for d in (sys.modules, self.units, self.stamps, self.errors, self.news, self.tried, self.effects):
            d.pop(name, None)

    def _unregister(self, name):
        return [x for r in self.registries for x in _close(r.take(lambda x: x["src"][0] == name))]

    def _root(self, path):
        """The root that a file is followed for. Installed packages inside of one are not; lane itself may be installed as one."""
        real = os.path.realpath(path)
        hits = [(r, p[len(r[0]) :]) for p in (real, os.path.abspath(path)) for r in self.roots if p.startswith(r[0] + os.sep)]
        root, inside = max(hits, key=lambda h: len(h[0][0]), default=(None, ""))
        skipped = any(real.startswith(d + os.sep) and not (root and root[0].startswith(d + os.sep)) for d in self.skip)
        return None if skipped or "site-packages" in inside or f"{os.sep}.venv{os.sep}" in inside else root

    def whole(self, name):
        """Is it a module of the project, not one of lane or a library? Then project.py loads it anew."""
        path = self.units[name].path
        root = self._root(path)
        return bool(root) and not root[1] and name not in self.redirect and not os.path.realpath(path).startswith(LANE + os.sep)

    def _hook(self):
        live, original = self, importlib.machinery.SourceFileLoader.exec_module
        if getattr(original, "lane_live", None):
            original = original.lane_live

        def exec_module(loader, module):
            name = module.__name__
            path = live.redirect.get(name, loader.path)
            root = live._root(path) if path == loader.path else (path, True)  # a copy that takes its place is never run by Python itself
            if not root or name == "__main__":
                return original(loader, module)
            if name in live.units and sys.modules.get(name) is module and not live.whole(name):  # importlib.reload()
                return live.load(name, again=True)
            stamp, source = live._stamp(path), live._read(path)  # live.lock must not be held: Python locks modules itself
            live.effects.pop(name, None)
            with live._change(name, lambda x: x["src"][0] == name):  # it may have been taken out of sys.modules
                if path == loader.path and os.path.realpath(path).startswith(LANE + os.sep):
                    # Python itself runs lane's own files, ten times as fast. For what they register the line is kept, see load().
                    was, live.current = live.current, (name, "?")
                    try:
                        original(loader, module)
                    finally:
                        live.current = was
                elif root[1] or re.search(r"\b(lane|kit)\b", source):  # it may register something
                    unit = code.Unit(source, path)
                    module.__doc__, module.__file__ = ast.get_docstring(unit.tree), path
                    live._run(name, module.__dict__, unit, unit.keys)
                else:
                    original(loader, module)
            live._loaded(name, path, source, stamp)

        exec_module.lane_live = original
        importlib.machinery.SourceFileLoader.exec_module = exec_module
        sys.meta_path[:] = [*[f for f in sys.meta_path if not isinstance(f, Live)], self]

    def _loaded(self, name, path, source, stamp):
        """Only the text is kept: the syntax trees of a big project would take gigabytes."""
        self.units[name] = types.SimpleNamespace(path=path, source=source)
        if stamp:
            self.tried[name], self.stamps[name] = source, stamp
        self.errors.pop(name, None), self.news.pop(name, None)

    @staticmethod
    def _stamp(path):
        """(when it was changed, size, number) of a file."""
        try:
            st = os.stat(path)
            return st.st_ctime_ns, st.st_size, st.st_ino
        except OSError:
            return 0, 0, 0

    @staticmethod
    def _read(path):
        import tokenize

        with tokenize.open(path) as f:
            return f.read()

    # -- running code ----------------------------------------------------------------------------
    def _run(self, name, ns, unit, todo, gone=(), lost=(), bare=None):
        """Run the statements `todo`. If one fails, what all did to tables is taken back.

        What the last version of them, and those that are `gone`, put into tables is taken out before the first one that fills a table.
        Names that are `lost` go when a statement asks for them. `bare`: see _bodies()."""
        was, bare, had = self.current, bare or {}, self.effects.get(name, {})
        stay = {k: k for k in had.keys() - gone - todo} | {k: old for k, (old, _) in bare.items()}
        stale, undo = [e for k in had if k not in stay.values() for e in had[k]], []
        effects = {k: had[old] for k, old in stay.items() if old in had}
        mine = code.names_of([s for s in unit.stmts if s.key not in todo and not s.imports]) & ns.keys()

        def clear():
            while stale:
                table, back = stale.pop()
                adopt.track([(t, False) for t in adopt.tables_in(table)], undo, back)

        try:
            for s in [s for s in unit.stmts if s.key in todo]:
                node = bare[s.key][1] if s.key in bare else s.node
                reads, star = unit.reach(node) if lost else (), "*" in s.defines
                for x in [x for x in lost if x in reads or star]:
                    lost.discard(x), ns.pop(x, None)
                ready = compile(ast.Module([node], []), unit.path, "exec", unit.flags, dont_inherit=True)
                own = {x: ns[x] for x in (mine if star else mine & s.defines)} if s.imports else {}  # not what the file defines itself further down
                if tables := adopt.filled(ns, unit.writes(node)):
                    clear()
                self.current, earlier = (name, s.key), ns.get(s.name)
                if done := adopt.track(tables, undo, lambda: exec(ready, ns)):
                    effects[s.key] = done
                if isinstance(earlier, enum.EnumMeta) and isinstance(now := ns[s.name], enum.EnumMeta):  # before others take its members
                    adopt.keep_members(earlier, now)
                    undo.append((None, functools.partial(adopt.keep_members, now, earlier)))
                ns.update(own)
            clear()
        except BaseException:
            for _, back in reversed(undo):
                back()
            raise
        finally:
            self.current = was
        self.effects[name] = effects

    def load(self, name, source=None, again=False):
        """Bring module `name` in line with its file (or with `source`), or run all of it `again`. Returns the names that changed."""
        with self.lock:
            module, unit, news = sys.modules[name], self.units[name], {}
            path, ns = self._path(name), module.__dict__
            stamp = self._stamp(path)
            if source is None:
                source = self.tried[name] = self._read(path)
            else:  # it goes back to a text that worked: what was seen of the file stays, else the mistake in it would count as new
                stamp = None
            tree = ast.parse(unit.source)
            for other, names in self.news.get(name, {}).items():
                news |= code.imported_as(tree, module.__package__ or "", other, names)
            calls = set().union(*map(code.calls_of, tree.body))
            if (source, path) == (unit.source, unit.path) and not again and not any(kind == "new" or x in calls for x, kind in news.items()):
                self._loaded(name, path, source, stamp)
                return []
            old, new = code.Unit(unit.source, unit.path), code.Unit(source, path)
            for x in [x for r in self.registries for x in r if x["src"][0] == name and isinstance(x["src"][1], int)]:
                x["src"] = name, old.at(x["src"][1])
            todo, dirty = code.changes(old, new, news, [x for x, v in ns.items() if isinstance(v, type) and issubclass(v, self.anew)])
            todo, gone = new.keys if again else todo, old.keys - new.keys

            away = (old.names | (news.keys() if "*" in news else set())) & ns.keys() - new.names
            away -= {x for x in away if ns[x] is sys.modules.get(f"{name}.{x}")}  # Python puts a submodule there only once
            if name in self.redirect:  # a copy, maybe of an older lane: what it lacks stays as it is in lane
                away = set()
            runs = code.names_of([s for s in new.stmts if s.key in todo])
            before, lost, bare = dict(ns), set(away), self._bodies(name, ns, old, new, todo, dirty | news.keys())
            try:
                with self._change(name, lambda x: x["src"][0] == name and x["src"][1] in gone | todo):
                    self._run(name, ns, new, todo, gone, lost, bare)
            except BaseException:
                for k in [k for k in {*ns, *before} if k in away | runs or "*" in runs]:  # jobs may have changed others
                    ns.update({k: before[k]}) if k in before else ns.pop(k, None)
                raise
            for _, node in bare.values():
                vars(ns[node.name]).update(vars(before[node.name]))  # what its decorators put there
            changed = (runs | away | (news.keys() if "*" in runs else set())) & (ns.keys() | before.keys())
            were, made = adopt.objects_made(old), adopt.objects_made(new)
            self._merge(name, ns, before, changed, were, made, dirty)
            for x in lost:  # not earlier: until now others have used the last version
                ns.pop(x, None)
            self._relocate(ns, old, new, todo)
            module.__doc__, module.__file__ = ast.get_docstring(new.tree), path
            self._loaded(name, path, source, stamp)
            self._tell(name, ns, before, changed, dirty, were, made)
            return sorted(changed)

    def _bodies(self, name, ns, old, new, todo, dirty):
        """The decorated functions of which only the body is new, and whose decorators gave them back as they were:
        {statement: (the old one, the function without decorators)}. They get their code in place, so an app or a table that has
        them needs not take them twice. If a hook or the like belongs to one, it is registered again instead."""
        out, busy = {}, {x["src"] for r in self.registries for x in r}
        old = {(s.name, code.shape(s.node)): s for s in old.stmts if s.key not in new.keys and isinstance(s.node, code.FUNCS) and s.node.decorator_list}
        for s in [s for s in new.stmts if s.key in todo and isinstance(s.node, code.FUNCS) and not code.reads(s.node) & dirty]:
            was, its = old.get((s.name, code.shape(s.node))), getattr(ns.get(s.name), "__code__", None)
            if was and its and (name, was.key) not in busy:
                (first, last), where = code.span(was.node), (its.co_name, its.co_filename)
                if where == (s.name, self.units[name].path) and first <= its.co_firstlineno <= last:
                    node = copy.copy(s.node)
                    node.decorator_list = []
                    out[s.key] = was.key, node
        return out

    def _tell(self, name, ns, before, changed, dirty, were, made):
        """Let cells follow what they took from module `name`, and note for the files that import from it what has changed."""
        for x, (there, y) in self.taken.items():  # `from a import x` in a cell; it goes and comes back with a's x
            if there == name and y in changed:
                self.main.update({x: ns[y]}) if y in ns else self.main.pop(x, None)
        if name in self.starred:
            public = ns.get("__all__") or [x for x in ns if x[:1] != "_"]
            come = {x: ns[x] for x in public if x in changed and x in ns and x not in self.main}  # what a cell has made itself stays
            self.main.update(come)
            self.taken |= {x: (name, x) for x in come}
        kinds = {}  # see code.changes()
        for x in changed | dirty & made.keys():
            if x in were and x in made and x in ns:  # all that had the old one follow already
                kinds[x] = ("new" if issubclass(ns[x], self.anew) else "class") if isinstance(ns[x], type) else "code" if ns[x] is before.get(x) else "new"
            elif ns.get(x, made) is not before.get(x, made):
                kinds[x] = "new"
        some, last = re.compile(rf"\b({'|'.join(map(re.escape, kinds))})\b|import \*"), name.rpartition(".")[2]
        for other, unit in list(self.units.items()) if kinds else ():
            if other != name and (last in unit.source or other.startswith(name + ".")) and some.search(unit.source):
                noted = self.news.setdefault(other, {}).setdefault(name, {})
                noted |= {x: kind for x, kind in kinds.items() if noted.get(x) != "new"}
                self.fresh |= {other} if self.tried[other] == unit.source else set()  # else it is broken just now

    def _merge(self, name, ns, before, changed, were=(), made=(), dirty=()):
        """Keep the identity of redefined functions and classes; where impossible, swap every reference.

        `were` and `made` have the statements that define them, as far as they are known; `dirty` what has changed."""
        swap, kept, taken = [], [], [v for k, v in adopt.named(ns) if before.get(k) is not v]  # `taken`: what got a (new) name just now
        for x in sorted(changed & before.keys() & ns.keys(), key=lambda x: len(ns[x].__mro__) if isinstance(ns[x], type) else 0):
            old, new, both = before[x], ns[x], x in were and x in made
            if old is new or not callable(old) or not callable(new):
                continue
            home = getattr(old, "__module__", None)
            if home != name and (not both or (self.main if home == "__main__" else vars(sys.modules.get(home, ast))).get(x) is old):
                continue  # somebody has put his own thing there
            if not (both or getattr(old, "__qualname__", None) == x == getattr(new, "__qualname__", None)):
                continue  # `x = table["a"]`, then `x = table["b"]`: two things, not two versions of one
            if any(v is old for v in taken) or adopt.borrowed(x, old, before) or adopt.borrowed(x, new, ns):
                continue  # `orig = f; def f()...` or `callback = g`: a new meaning for x, not a new version of the old thing
            same = False  # as with lru_cache and other wrappers
            if isinstance(old, types.FunctionType) and isinstance(new, types.FunctionType):
                same = adopt.adopt_function(old, new, closure=both)
            elif isinstance(old, type) and isinstance(new, type):
                same = adopt.adopt_class(old, new, swap, code.kept_data(were[x], made[x], dirty) if both else ())
                if not same and isinstance(old, enum.EnumMeta) and isinstance(new, enum.EnumMeta):
                    adopt.keep_members(old, new)
            swap.append((new, old) if same else (old, new))
            kept += [new] if same else []
        if swap:
            mine = {id(t) for t in (kept, taken, before)}
            self._replace(swap, [t for t in gc.get_referrers(*[a for a, _ in swap]) if id(t) not in mine and type(t) in (list, dict, set)])

    def _replace(self, pairs, tables):
        """Point live namespaces, registrations, these tables and instances from the first of each pair to the second."""
        to = {id(a): b for a, b in pairs}
        for t in [self.main, *[sys.modules[m].__dict__ for m in self.units if m in sys.modules], *[x for r in self.registries for x in r], *tables]:
            adopt.swap_in(t, to)
        for a, b in pairs:
            for o in gc.get_referrers(a) if isinstance(a, type) else ():
                if type(o) is a:
                    with contextlib.suppress(TypeError):
                        (type if isinstance(o, type) else object).__setattr__(o, "__class__", b)  # a class, if `a` is a metaclass
            for c in type.__subclasses__(a) if isinstance(a, type) and isinstance(b, type) else ():
                with contextlib.suppress(TypeError):
                    c.__bases__ = tuple(b if x is a else x for x in c.__bases__)

    def _relocate(self, ns, old, new, todo):
        """Unchanged code that moved in the file gets its new line numbers, so tracebacks stay right."""
        lines, done = {s.key: s.node for s in old.stmts}, []
        for s in new.stmts:
            if s.key in todo or s.key not in lines or s.name not in ns:
                continue
            delta, (first, last) = s.node.lineno - lines[s.key].lineno, code.span(lines[s.key])
            for f in adopt.functions_in(ns[s.name]) if delta or old.path != new.path else ():
                if any(f is d for d in done) or f.__code__.co_filename != old.path or not first <= f.__code__.co_firstlineno <= last:
                    continue  # made elsewhere, such as the wrapper of a decorator
                done.append(f)
                f.__code__ = adopt.shift(f.__code__, delta, new.path)

    # -- following files ---------------------------------------------------------------------------
    def _path(self, name):
        return self.redirect.get(name, self.units[name].path)

    def _look(self, name):
        """Has a module to be loaded, as its file has a new text or is gone?"""
        path, was, text = self._path(name), self.stamps.get(name), ""
        stamp = self._stamp(path)
        if was and not was[0] and not stamp[0] and self.move(name, None):  # it is back in another place
            path, was = self._path(name), None
            stamp = self._stamp(path)
        if was and ("site-packages" in path or stamp == was and time.time_ns() - stamp[0] > 1e8):
            return False  # a new lane is being installed: what runs stays as it is; or nothing new, also not within one tick of the clock
        with contextlib.suppress(OSError, SyntaxError, ValueError):
            text = self._read(path)
        if text:
            self.missing.discard(name)
        elif self.tried[name] and name not in self.missing:
            self.missing.add(name)  # it may be just being written, so look once more
            return False
        if was and text == self.tried[name] and (stamp == was or name not in self.errors):  # only touched
            self.stamps[name] = stamp
            return False
        if name.startswith("lane.") and version.replaced():
            return False  # lane was updated: the new modules may need the new fixed part, too
        if not stamp[0] and self.move(name, None):  # one.py is one/__init__.py now
            stamp = self._stamp(self.units[name].path)
        self.stamps[name] = stamp
        if not stamp[0] and self._unregister(name):  # its hooks end with the file; when it is back, all of it runs again
            self.units[name].source = self.tried[name] = ""
            return False
        return True

    def texts(self):
        """Lane's own modules as they are loaded now."""
        return {n: unit.source for n, unit in list(self.units.items()) if n.startswith("lane.live.")}

    def own_mistake(self, e):
        """Is `e` a mistake in the code of lane, and not in a hook or tool of the agent, a missing model or a full disk?"""
        if not isinstance(e, (LookupError, NameError, AttributeError, TypeError, ValueError, AssertionError)):
            return False
        units = {unit.path: n for n, unit in list(self.units.items())}
        files = [f.f_code.co_filename for f, _ in traceback.walk_tb(e.__traceback__)]
        return ["lane.live.", *(units.get(f, f) for f in files if f in units or f[:1] == "<")][-1].startswith("lane.live.")

    def take_back(self, e):
        """Lane's own code has failed with `e`. If it was changed since it last worked, that version counts again until the files change:
        else an agent that makes a mistake there could not repair it. Returns what to tell it, or ""."""
        if not self.own_mistake(e):
            return ""
        now = self.texts()
        texts = next((t for t in (self.good, self.began) if any(now.get(n, text) != text for n, text in t.items())), None)
        if not texts:
            return ""
        names = [n for n, text in texts.items() if now.get(n, text) != text]
        self.good = dict(texts)  # another one: the step that runs now has not worked
        self.sync(texts)
        return f"[lane's own code failed after a change, so the last version that worked counts again until you change the file: {', '.join(names)}]"

    def sync(self, texts=None):
        """Load every followed file that changed, or go back to these `texts` of modules. Returns ({module: names}, {module: error}).
        If another thread runs a slow file just now, or waits for this one, that is left to the next call, and so is what a stop breaks off."""
        done, failed, count, todo = {}, {}, collections.Counter(), []
        if not self.lock.acquire(timeout=1):
            return done, failed
        try:
            done, self.late = self.late, {}
            for name in [n for n in list(self.units) if n not in sys.modules]:
                self.forget(name)
            back = texts or {}
            for n in list(self.units):
                if back.get(n, self.units[n].source) != self.units[n].source if back else self._look(n):
                    todo.append(n)
            again = [n for n in self.errors if n in self.units and n not in todo and not back and not self.hopeless(n, self._path(n))]  # as sums.py is repaired
            new, loaded = {*todo, *[n for n in again if self.failed[n]]}, True  # these are told if they fail
            todo, self.fresh = todo + again, set()
            if (mine := {n for n in todo if self.whole(n)}) and not back:
                news, failed = project.sync(self, mine & new)
                done |= news
                new |= self.fresh
                todo = [*[n for n in todo if n not in mine], *self.fresh]
            while todo and loaded:
                loaded, self.fresh = False, set()
                for name in todo:
                    count[name] += 1
                    try:
                        names = self.load(name, back.get(name))
                    except BaseException as e:
                        if self.stopped(e, self._path(name)):
                            raise
                        self._note(name, self._path(name), e)
                        self.errors[name] = e.with_traceback(None) if name in self.missing else e
                        if name in new:
                            failed[name] = e
                    else:
                        loaded = True
                        failed.pop(name, None)
                        if names:
                            done[name] = names
                # then the files that use what has changed, and once more what failed, now or earlier, for want of something that may be there now
                new |= self.fresh
                todo = [n for n in list(self.units) if n in self.fresh or isinstance(self.errors.get(n), (ImportError, AttributeError)) and not self.whole(n)]
                todo = [n for n in todo if count[n] < 3]  # two files that use each other would go round for ever
        except BaseException:
            self.stamps.update(dict.fromkeys(self.units.keys() & {*todo}))  # they count as not seen yet
            self.late = done
            raise
        finally:
            self.lock.release()
        return done, failed

    def move(self, name, path):
        """Take module `name` from another file from now on (None: where Python finds it). The next sync() loads it."""
        module, unit = sys.modules[name], self.units[name]
        if path:
            self.redirect[name] = os.path.realpath(path)
        else:
            self.redirect.pop(name, None)
            importlib.invalidate_caches()
            spec = importlib.machinery.PathFinder.find_spec(name, getattr(sys.modules.get(name.rpartition(".")[0]), "__path__", None))
            if not spec or not spec.origin or not self._root(spec.origin):
                return False
            unit.moved = True
            unit.path, module.__file__, module.__spec__, module.__package__ = spec.origin, spec.origin, spec, spec.parent
            if spec.submodule_search_locations:
                module.__path__ = spec.submodule_search_locations
        self.stamps[name] = None
        return True

    def cell(self, before, source=""):
        """After a cell redefined names in the main namespace, let old objects and copies follow."""
        mine = self.lock.acquire(timeout=1)  # another thread may run a slow file for minutes
        try:
            new = {k for k, v in adopt.named(self.main) if before.get(k, before) is not v}
            self._merge("__main__", self.main, before, new & before.keys())
            for x in new & self.taken.keys():  # it has another meaning now, unless it was edit() in this cell that changed it
                if self.main.get(x) is not getattr(sys.modules.get(self.taken[x][0]), self.taken[x][1], None):
                    del self.taken[x]
            with contextlib.suppress(SyntaxError, ValueError):
                for n in [n for s in ast.parse(source).body for n in code.outer(s) if isinstance(n, ast.ImportFrom) and not n.level]:
                    self.starred |= {n.module} if n.names[0].name == "*" else set()
                    there = getattr(sys.modules.get(n.module), "__dict__", {}) if n.names[0].name == "*" else {}
                    self.taken |= {x: (n.module, x) for x in new if x in there and there[x] is self.main[x]} | {a.asname or a.name: (n.module, a.name) for a in n.names}
        finally:
            if mine:
                self.lock.release()
