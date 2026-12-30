"""The session process: one agent, one IPython namespace, one event loop. Started by the supervisor."""
import itertools
import json
import os
import queue
import shutil
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor


def main(fds=None, base=None):
    rfd, wfd = fds or json.loads(os.environ.pop("LANE_SESSION"))
    os.set_inheritable(rfd, False), os.set_inheritable(wfd, False)  # a child that holds them would hide our end
    from lane.core.wire import Wire

    wire = Wire(os.fdopen(rfd, "rb"), os.fdopen(wfd, "wb"))
    r, w = os.pipe()  # everything written to file descriptor 1 or 2 reaches the current cell
    os.dup2(w, 1), os.dup2(w, 2)
    os.close(w)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    conf = next(wire.read(), None)
    if conf is None:  # lane has gone
        return
    wire.send("began")
    try:
        Session(conf, wire, r, base).run()
    except OSError as e:  # such as a full disk: where the code stood when it met that helps nobody
        wire.send("crash", error=traceback.format_exc(), why=f"{e.strerror or e}: {e.filename2 or e.filename or conf['dir']}")
        sys.exit(1)
    except BaseException:
        wire.send("crash", error=traceback.format_exc())
        raise


def prepare(folder, site=None):
    """(shell, live) with IPython and lane's own modules loaded: all that is the same for every session, see mother.py. IPython gets a folder."""
    if site:
        sys.path.append(site)
    os.environ["IPYTHONDIR"] = folder
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    from lane.core.live import Live
    from lane.core.loop import Loop

    c = Config()
    c.HistoryManager.enabled = False
    c.InteractiveShell.colors = "nocolor"
    c.InteractiveShell.xmode = "Plain"
    shell = InteractiveShell.instance(config=c)
    live = Live(shell.user_ns)
    live.add_root(os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "live"), own=False)
    live.roots[-1] = (live.roots[-1][0], True)  # tracked exactly, but not put on sys.path
    import lane.live.state as state

    state.shell, state.live, state.loop = shell, live, Loop(live)
    import lane.api  # noqa: F401
    from lane.live import agents, attention, cells, host, jobs, libs, versions  # noqa: F401

    return shell, live


class Session:
    def __init__(self, conf, wire, out, base=None):
        self.conf, self.wire, self.waiting, self.ids = conf, wire, {}, itertools.count(1)
        self.bad, self.loading = {}, threading.Lock()  # plugin files that do not load, and why; held while they are looked at
        self.said = 0  # when the last message came
        self.heard = self.through = 0  # numbers of requests, see picture()
        self.doing, self.given, self.telling = [], [], threading.Lock()  # commands that run, and events that not all rules have got yet
        self.typed = self.queued = None  # the thread that hands on the last message, and the last one that waits with something for later
        self.hand = threading.local()  # .sent: the id of the message that this thread hands on, until it is shown
        from pathlib import Path

        from lane.core.loop import Guard

        root, home, dir = Path(conf["root"]), Path(conf["home"]), Path(conf["dir"])
        self.guard = Guard()
        dir.mkdir(parents=True, exist_ok=True)
        (dir / "lib").mkdir(exist_ok=True)
        os.environ["LIB"] = str(dir / "lib")
        os.chdir(root)
        for name in ("lib", "live", "kit.py", ".kit.py", *(["plugins"] if conf.get("fork") else ())) if conf.get("lib") else ():  # copies from the agent that started this one
            src = Path(conf["lib"]).with_name(name)
            if src.is_dir():
                shutil.copytree(src, dir / name, symlinks=True, dirs_exist_ok=True)
            elif src.is_file():
                shutil.copy(src, dir / name)
        self.shell, live = shell, _ = base or prepare(str(dir / "ipython"), conf.get("site"))
        if base:
            os.environ["IPYTHONDIR"] = shell.ipython_dir = str(dir / "ipython")
            shell.init_profile_dir(None)
            shell.starting_dir, shell.history_manager.dir_hist[:] = os.getcwd(), [Path.cwd()]
        ns = shell.user_ns
        import lane.live.state as state

        state.id, state.root, state.home, state.dir = conf["id"], root, home, dir
        state.run, state.parent, state.config = conf["run"], conf.get("parent"), conf.get("config") or {}
        state.python_source = conf.get("python", "")
        state.bash_tool = bool(state.config.get("bashTool"))
        state.wire, state.send, state.call, state.given = wire, self.send, self.call, set()
        self.state = state

        live.add_root(root)
        if str(root) not in sys.path:
            sys.path.append(str(root))
        for d in (root / "src",):
            if d.is_dir() and str(d) not in sys.path:
                sys.path.append(str(d))
        import lane.api as api
        from lane.live import host, libs

        for d in libs.folders():  # last: a library must not hide a package or a module of the project
            live.add_root(d, own=True)
        state.given = set(ns)
        libs.load_kit()
        ns["mcp"] = api.mcp

        for name, f in host.load(conf.get("tools") or [], conf.get("instructions")).items():
            ns[name] = f
            if not hasattr(api, name):  # libraries of the agent get it with `from lane.api import …`; one named `jobs` must not break lane
                setattr(api, name, f)
                api.__all__.append(name)
        state.given |= set(ns)
        self.api = api

        from lane.live import cells

        live.good = live.texts()
        done, failed = libs.sync()  # its own copies of lane's modules, which may be broken; what failed keeps lane's version
        if failed:
            api.hold(libs.told({}, failed))
        self.cells = cells
        sys.stdout = sys.stderr = cells.OUT
        shell.showtraceback = shell.showsyntaxerror = lambda *a, **k: cells.failed(sys.exc_info()[1])
        hook = shell.displayhook
        hook.write_output_prompt = lambda: None  # no "Out[3]: ", it costs tokens every time
        hook.write_format_data = lambda data, md=None: api.display.shown(self.last, data["text/plain"])  # and no blank line before long values
        hook.log_output = lambda data: self.forget_shown()
        keep, self.last = hook.update_user_ns, None
        hook.update_user_ns = lambda value: (keep(value), setattr(self, "last", value))
        shell.loop_runner = lambda coro: cells.run_async(coro)
        from IPython.core import display_functions

        import IPython.display
        display_functions.display = IPython.display.display = api.display.display
        shell.builtin_trap.auto_builtins["display"] = api.display.display
        cells.bang(shell)
        self.follow_threads()
        threading.Thread(target=cells.pump, args=(out,), daemon=True, name="lane-pump").start()

    def follow_threads(self):
        """What a thread prints belongs to the cell or function that started it, and it is stopped with that."""
        cells, start, submit = self.cells, threading.Thread.start, ThreadPoolExecutor.submit

        def begin(thread):
            thread.lane_hooks = getattr(threading.current_thread(), "lane_hooks", ())
            by = sys._getframe(1).f_globals.get("__name__", "")
            if not by.startswith("lane.") and by != "concurrent.futures.thread":  # the worker of a pool belongs to its task, see below
                thread.lane_sink = cells.sink()
            start(thread)

        def hand_on(self, fn, /, *args, **kw):
            sink, busy = cells.sink(), getattr(threading.current_thread(), "lane_hooks", ())

            def run():
                me = threading.current_thread()
                me.lane_sink, me.lane_hooks = sink, busy
                try:
                    return sink.job.part(lambda: fn(*args, **kw)) if sink else fn(*args, **kw)
                finally:
                    me.lane_sink = None

            return submit(self, run)

        threading.Thread.start, ThreadPoolExecutor.submit = begin, hand_on

    def forget_shown(self):
        """IPython would keep every value shown, and its text, for ever: _, __ and ___ are enough."""
        ns, hidden = self.shell.user_ns, self.shell.user_ns_hidden
        for n in sorted(ns["_oh"])[:-2]:
            del ns["_oh"][n]
            ns.pop(f"_{n}", None), hidden.pop(f"_{n}", None)

    # -- requests to the supervisor -------------------------------------------------------------------
    def call(self, op, _timeout=30, _stop=None, **kw):
        """Send a request and wait for its answer. It is called off once `_stop()` is true."""
        rid, r = next(self.ids), None
        q = self.waiting[rid] = queue.SimpleQueue()
        self.wire.send(op, rid=rid, **kw)
        import time

        end, told = None if _timeout is None else time.monotonic() + _timeout, False
        try:
            while True:
                try:
                    r = q.get(timeout=0.1)
                    break
                except queue.Empty:
                    if _stop is not None and _stop() and not told:
                        self.wire.send("cancel", target=rid)
                        end, told = time.monotonic() + 15, True
                    if end and time.monotonic() > end:
                        raise TimeoutError(f"no answer to {op} within {_timeout}s") from None
        finally:
            self.waiting.pop(rid, None)
            if r is None and not told:  # nobody waits for it any more: close the question, end the model call
                self.wire.send("cancel", target=rid)
        if op == "ask" and r.get("error") == "cancelled":  # by a stop, which this answer may have overtaken
            from lane.core.loop import Stop

            self.api.turn.stop()
            raise Stop
        if r.get("error"):
            e = RuntimeError(r["error"])
            e.kind = r.get("kind")
            raise e
        return r

    def read(self, todo):
        """Deliver answers at once, so that requests work from the start and from anywhere; the rest is done in order."""
        for m in self.wire.read():
            if m["op"] != "answer" or m.get("finish") == "stopped":  # that comes of a stop, which has to count first
                todo.put(m)
            else:
                self.answered(m)
        todo.put(None)

    def answered(self, m):
        if q := self.waiting.get(m["rid"]):
            q.put(m)

    # -- life -----------------------------------------------------------------------------------------------
    def run(self):
        s, api, turn = self.state, self.api, self.api.turn
        todo = queue.SimpleQueue()
        threading.Thread(target=self.read, args=(todo,), daemon=True, name="lane-reader").start()
        s.loop.start()
        dirs = self.plugin_folders()  # cells import from them, too
        self.restore()
        turn.choice.update({k: v for k, v in (self.conf.get("turn") or {}).items() if v is not None})
        self.plugins(dirs)
        s.ui_changed = lambda: self.plugins(dirs)  # every sync() calls it
        if not turn.messages:
            turn.add({"role": "system", "content": api.prompt.build()})
        from lane.live import agents, attention, jobs, versions

        if why := self.conf.get("restarted"):
            turn.engine["halted"], lost = bool(self.conf.get("halted")), self.conf.get("lost")
            text = self.cells.anew(why) + (f"\n[ended with the old one: {', '.join(lost)}]" if lost else "")
            attention.put(text, wake=self.conf.get("wake", False) or self.conf.get("timers", 0) > len(s.loop.timers), about="hold()")  # it may be at rest and wait for one of them
        for j in jobs.adopt():
            api.hold(f"[{j.name} kept running through the restart: me.jobs[{j.name!r}]]")
        sys.addaudithook(lambda event, args: event in ("open", "os.rename") and versions.opened(event, args))
        turn.engine["thread"] = threading.Thread(target=lambda: turn.run(), daemon=True, name="lane-turn")
        turn.engine["thread"].start()
        self.wire.send("ready", pid=os.getpid(), python=sys.version.split()[0])
        if self.conf.get("task"):
            self.user(self.conf["task"], self.conf.get("parent"))
        self.heard = self.conf.get("n", 0)
        while (m := todo.get()) is not None:
            op = m["op"]
            try:
                if op == "ping":
                    if not turn.engine["busy"]:
                        threading.Thread(target=turn.notice, daemon=True).start()
                    self.send("pong")
                elif op == "user":
                    if m.get("later") and self.queued and self.queued.is_alive():
                        self.apart(True, self.user, m["text"], None, False, m.get("full"), m.get("id"))
                    else:
                        self.user(m["text"], later=m.get("later", False), full=m.get("full"), sent=m.get("id"))
                elif op == "unqueue":
                    attention.withdraw()
                elif op == "answer":
                    self.answered(m)
                elif op == "stop":
                    threading.Thread(target=s.loop._press, args=({"guard": self.guard},), daemon=True).start()
                    turn.stop(m.get("hold", False))
                elif op == "back":
                    turn.back(m["block"], m["id"])
                elif op == "fork":
                    threading.Thread(target=self.fork, args=(m["id"],), daemon=True, name="lane-fork").start()
                elif op == "now":
                    turn.now()
                elif op == "background":
                    turn.background()
                elif op == "agent":
                    agents.update(m)
                elif op == "message":
                    self.given.append(s.loop.emit("message", sender=m["sender"], text=m["text"]))
                elif op == "event":
                    if m["event"] == "ui.error":
                        (api.wake if turn.engine["busy"] else api.hold)(f"[{m['fields'].get('text')}]")
                    elif m["event"] == "ui.wake":
                        api.wake(m["fields"]["text"])
                    elif m["event"] == "ui.look" and not any(r["on"] == "ui.look" for r in s.loop.rules):  # the user has typed /look
                        api.hold(f"[What the user sees:]\n{m['fields']['text']}")
                    self.given.append(s.loop.emit(m["event"], **(m.get("fields") or {})))
                elif op == "config":
                    s.config.update(m["config"])
                    turn.choice.update({k: v for k, v in (m.get("turn") or {}).items() if v is not None})
                elif op == "command":
                    turn.engine["halted"] = False  # it may start a turn, or something that will
                    self.doing.append(m)
                    self.apart(m.get("later"), self.command, m)
                elif op == "show":  # the user opens a file in the pane
                    self.apart(False, self.api.display.beside, m["path"], m.get("name"))
                elif op in ("python", "bash"):  # the user drives the session by hand
                    args = {"code" if op == "python" else "script": m["text"]}
                    self.apart(m.get("later"), self.by_hand, op, args, bool(m.get("quiet")), m.get("id"))
                elif op == "exit":
                    break
            except Exception as e:
                self.failed(op, e)
            self.heard = m.get("n", self.heard)
        sys.setswitchinterval(1e-5)  # a cell that computes must not hold this up
        self.wire.lock.acquire()  # nothing is sent any more: the turn would go on when its command ends, and report "done"
        for j in api.jobs.running():
            if j.kind == "shell":
                j.stop(grace=0.5)
        if m is None:  # lane was killed, and nobody else ends what cells have started
            os.killpg(0, signal.SIGKILL)
        os._exit(0)

    def send(self, op, **kw):
        if op == "block" and kw["block"].get("kind") == "user" and "text" in kw["block"] and (sent := vars(self.hand).pop("sent", None)):
            kw["block"]["sent"] = sent  # which of the messages it is
        if op not in ("status", "pong"):
            return self.wire.send(op, **kw)
        with self.telling:  # so that the last one is the newest
            self.wire.send(op, **{**kw, **self.picture()})

    def picture(self):
        """How things stand here. `heard`: the last request that nothing here has still to begin with, so what it came to shows in the rest."""
        from lane.live import attention, turn

        api, loop, heard = self.api, self.state.loop, self.heard  # this first, as what comes meanwhile is not in the rest
        waiting, self.given = turn.waiting(), [e for e in self.given if not e._given]
        typed = bool(self.typed and self.typed.is_alive())
        if not (typed or self.doing or self.given or attention.waking()):
            self.through = heard
        return {
            "busy": turn.engine["busy"], "heard": self.through, "waiting": waiting, **self.beside(), "quiet": any(j.quiet for j in api.jobs.running()), "timers": len(loop.timers), "rules": len(loop.rules),
            "unread": [x["about"] if isinstance(x["about"], str) else "" for x in list(attention.inbox)] + [""] * (typed or bool(self.queued and self.queued.is_alive())) + [r["name"] for j in api.jobs.running() for r in j.reports],
        }

    def failed(self, op, e):
        s = self.state
        if s.live.own_mistake(e):
            self.wire.send("fault", text="".join(traceback.format_exception(type(e), e, e.__traceback__)))
        self.wire.send("block", block={"id": f"{s.id}-{s.run}-err{next(self.ids)}", "kind": "notice", "level": "error", "text": f"{op}: {type(e).__name__}: {e}\n{s.live.take_back(e)}".rstrip()})

    def user(self, text, sender=None, later=False, full=None, sent=None):
        """Hand on a message, in order but beside the rest: a hook may ask you or a model about it."""
        from lane.core.loop import Guard

        self.said = time.time()
        before = self.typed

        def work():
            if before:
                before.join()
            self.guard, self.hand.sent = Guard(), sent
            _, e = self.guard.run(lambda: self.api.turn.user(text, sender, later, **({"full": full} if full else {})))
            if e is not None:
                self.failed("this message was not delivered", e)
            if not sender:
                self.state.loop.emit("user", text=text)

        self.typed = threading.Thread(target=work, daemon=True, name="lane-user")
        self.typed.start()
        self.typed.join(1)

    def apart(self, later, do, *args):
        """Do what the user asks for beside the rest. `later`: when the agent has finished, one after the other as they were sent."""
        from lane.live import attention, jobs

        def begin():
            job = jobs.Thread(do, args, name=do.__name__)
            job.quiet = True
            return job

        def wait():
            for t in filter(None, before):
                t.join()
            with attention.cv:
                while self.api.turn.engine["busy"] or attention.waking():
                    attention.cv.wait(0.5)
            begin().done.wait()

        if not later:
            return begin()
        before = self.queued, self.typed
        self.queued = threading.Thread(target=wait, daemon=True, name="lane-queue")
        self.queued.start()

    def beside(self):
        """What runs in the background, and the last 20 that have ended there since the last message, also those of the process before."""
        every, before = list(self.api.jobs.values()), [b for b in self.conf.get("ended") or [] if b["ended"] > self.said]
        return {"jobs": [j.brief() for j in every if j.running and (j.backgrounded or not j.quiet)],
                "ended": [*before, *(j.brief() for j in every if not j.running and j.backgrounded and not j.quiet and j.ended > self.said)][-20:]}

    def fork(self, id):
        """The user wants another agent like this one: what agent(fork=True) takes along, while the work here goes on."""
        from lane.live import agents

        try:
            self.wire.send("done", id=id, **agents._inherit(True))
        except Exception as e:
            self.wire.send("done", id=id, error=f"{type(e).__name__}: {e}")

    def taken_back(self, id):
        """Has the user taken back what he wants to run? If not he no longer can."""
        return bool(id and self.call("read", ids=[id])["back"])

    def command(self, m):
        from lane.live import hooks

        line = m["line"]
        try:
            if not self.taken_back(m.get("id")) and (out := hooks.run_command(line)) is not None:
                self.api.block("notice", text=str(out))
        except (Exception, SystemExit) as e:
            self.api.block("notice", level="error", text=f"{line.split()[0]}: {self.cells.explain(e)}")
        finally:
            self.doing.remove(m)
            self.send("pong")

    def by_hand(self, name, args, quiet, id=None):
        """The user ran a cell: same path as the agent's, and unless `quiet` the agent sees it with its next step."""
        from lane.live import attention

        if self.taken_back(id):
            return
        self.last, call = None, {"id": "user", "name": name, "args": args}
        try:
            text = self.api.turn.run_tool(call)
            if self.api.display.tables.table(self.last, self.api.display.tables.FEW):  # you asked for it, so you get it as a table
                self.api.show(self.last)
        except Exception as e:
            return self.failed(name, e)
        block = call.get("block", "hold()")
        if quiet or block in self.api.turn.engine.get("cut", ()):
            return
        src = next(iter(args.values()))
        attention.put(f"[the user ran {name}]\n{src}\n→ {self.api.turn.view(text, None, 1500)}", about=block)

    def restore(self):
        """After a restart: the conversation; nothing of it is run again. In a fork also the definitions and picklable values of the one that works."""
        from pathlib import Path

        from lane.core import past
        from lane.live import versions

        s, turn = self.state, self.api.turn
        self.api.display.resume()
        fork, source = self.conf.get("fork"), self.conf.get("source")  # source: the user has made this copy, and the conversation is here already
        src = Path(fork or s.dir)
        works = src.parent.name == "fork"  # taken from an agent that works; else it is the folder of a conversation that is not open
        log = (s.dir if source else src) / "messages.jsonl"
        if log.exists() and not self.conf.get("fresh"):
            rows, late = list(turn.rows(log)), list(past.rows(self.conf.get("unsaved") or ()))
            n = next(n for n in range(len(late), -1, -1) if rows[len(rows) - n :] == late[:n])  # so many are in the file by now
            turn.messages[:] = turn.closed([m for m in past.messages(rows + late[n:]) if turn.good(m)], *([past.RUNS.format(source)] if self.conf.get("runs") else []))
            if fork:
                for m in () if source else turn.messages:
                    s.send("message", message=m)
                turn.messages.append({"role": "user", "content": f"[You are now {s.id}, a copy of {source or self.conf.get('parent')!r}{' that the user made' if source else ' made'} at this point, working in {s.root}. "
                                      f"Your folder, me.folder, is now {s.rel(s.dir)}, with a kit.py and libraries of your own. "
                                      + (f"Files and variables are as they are now, also those that {source!r} changed after this point; jobs and agents stay with it.]" if source and works else
                                         f"The user asks something on the side while {source!r} goes on with the work, its jobs and its agents: just answer. You have none of its variables; its cells are in me.cells.]" if self.conf.get("aside") else
                                         "Jobs and agents did not come along.]" if source else
                                         f"Work on the next message; your last message is your report to {self.conf.get('parent')!r}.]")})
                s.send("message", message=turn.messages[-1])
                for f in ("cells.jsonl", "known.jsonl", "cwd", "env.sh", "env.json"):
                    if (src / f).exists() and not (f == "cwd" and not works and str(s.home / "trees") in (src / f).read_text(errors="replace")):
                        shutil.copy(src / f, s.dir)  # for its own forks, and when it is restarted; it does not work in the worktree of one that is closed
        if fork and not works and not self.conf.get("aside"):
            self.api.hold(self.cells.anew("this is a copy"))
        if not self.conf.get("fresh"):
            versions.restore(src / "known.jsonl", self.conf.get("since"))
            if fork and works and (failed := self.cells.rebuild(src / "cells.jsonl")):
                self.api.hold("[some earlier definitions could not be restored: " + "; ".join(failed) + "]")
        if fork and (src / "values.pickle").exists():
            import pickle

            data = pickle.loads((src / "values.pickle").read_bytes())
            left = list(data["left"])
            for k, v in data["values"].items():
                try:
                    s.shell.user_ns[k] = pickle.loads(v)
                except Exception:
                    left.append(k)
            if left := [k for k in left if k not in s.shell.user_ns]:  # imports and functions may be back already
                self.api.hold(f"[values that could not come along: {', '.join(left)}]")

    def plugin_folders(self):
        from lane.core import packages

        """Session plugins: .lane/plugins/*.py of the user, the project and this session. They are live modules."""

        s = self.state
        dirs = [*packages.folders(s.config.get("userDir"), "plugins"), *([s.home / "plugins"] if s.config.get("trusted", True) else []), s.dir / "plugins"]
        for d in dirs:
            if not os.path.isdir(d):
                continue
            s.live.add_root(d, own=True)
        return dirs

    def plugins(self, dirs):
        if self.loading.acquire(blocking=False):  # else another thread is at it, or a plugin that is being imported edits files
            try:
                self._plugins(dirs)
            finally:
                self.loading.release()

    def unloaded(self, file, e, how="not loaded"):
        """The user hears at once that a plugin does not load, as it may be a guard. The agent does with its next step, unless it is repaired by then."""
        from lane.live import attention

        text, about = e and self.cells.explain(e).strip(), f"plugin({file})"
        if self.bad.get(file) == text:
            return
        self.bad[file] = text
        attention.drop(about)
        if e:
            self.api.block("notice", level="error", text=f"plugin {self.state.rel(file)} {how}: {text}")
            if how == "not loaded":  # else libs.told() says it
                attention.put(f"[plugin {self.state.rel(file)} not loaded: {text}]", about=about)

    def _plugins(self, dirs):
        """Import plugin files that are new; changed ones follow by themselves. Those with an __all__ have something for the agent."""
        import importlib

        s, ns, mine = self.state, self.shell.user_ns, {}
        for name, file in [(f[:-3], os.path.join(d, f)) for d in dirs if os.path.isdir(d) for f in sorted(os.listdir(d)) if f.endswith(".py")]:
            if name.startswith(("__", ".")) or not os.path.isfile(file):
                continue
            try:
                if name in s.live.units and not os.path.exists(s.live.units[name].path):  # it was moved here from another folder
                    s.live.add_root(os.path.dirname(file), own=True)
                    s.live.move(name, None)
                s.live.alone(name, file)  # a plugin must not hide a module of the project, nor a helper that of another folder
                if not name.startswith("_"):
                    if name not in sys.modules:
                        if s.live.hopeless(name, file):
                            continue
                        s.live.add_root(os.path.dirname(file), own=True)
                        importlib.invalidate_caches()
                        s.live.import_file(name, file)
                    if getattr(sys.modules[name], "__all__", None):
                        mine[name] = sys.modules[name]
                self.unloaded(file, s.live.errors.get(name), "not loaded, the previous version stays active")
            except (Exception, SystemExit) as e:
                self.unloaded(file, e)
        for name, m in s.plugins.items() - mine.items():
            if ns.get(name) is m:
                del ns[name]
        for name, m in mine.items() - s.plugins.items():
            if name not in ns:  # else a cell has given it another meaning
                ns[name] = m
                s.given.add(name)
        s.plugins = mine


if __name__ == "__main__":
    main()
