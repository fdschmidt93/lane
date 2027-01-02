"""One program that is connected to the supervisor, such as the terminal interface: what it may ask for (do_…), and what it is sent."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from . import config, mcp_config
from .wire import Request

if TYPE_CHECKING:
    from .supervisor import Session, Supervisor

ORDER = itertools.count()


class Client:
    """One connected interface."""

    def __init__(self, sup: Supervisor, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.sup = sup
        self.reader = reader
        self.writer = writer
        self.answers = False
        self.editor = False
        self.out: list[bytes] = []
        self.calls: dict[str, asyncio.Future] = {}  # calls of its functions that it has not answered yet
        self.since = next(ORDER)  # when it came
        self.shows: str | None = None  # the conversation on its screen
        # of the window or editor, which may connect again, see Session.windows
        self.id = f"client-{self.since}"
        self.tells = False  # `lanes`: what the desktop has to say, it says, as it knows which window you see
        self.most = 2**26  # bytes that may wait for it to read them

    @property
    def window(self) -> bool:
        """Is it a terminal, where a person sees what lane says?"""
        return self.answers and not self.editor

    def write(self, data: bytes) -> None:
        """Everything from one pass of the loop goes out in one piece; many small writes are slow in asyncio."""
        if not self.out:
            asyncio.get_running_loop().call_soon(self._flush)
        self.out.append(data)

    def _flush(self) -> None:
        data, self.out = b"".join(self.out), []
        if self.writer.transport.get_write_buffer_size() > self.most:  # a client that stopped reading
            self.writer.transport.abort()
            self.close()
        elif not self.writer.is_closing():
            self.writer.write(data)
            self.most = max(self.most, 2**26 + len(data))  # one answer alone may be more

    def send(self, op: str, **kw: Any) -> None:
        self.write((json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n").encode("utf-8", "replace"))

    def close(self) -> None:
        self.sup.clients.discard(self), self.sup.holders.discard(self)
        self.sup.look_away(self)
        if s := self.sup.sessions.get(self.shows):
            self.sup.changed(s)
        for s in self.sup.sessions.values():
            self.sup.ran(s, lambda p: p.out is self)  # it may have been that which ended the window
        if self.out and not self.writer.is_closing():
            self.writer.write(b"".join(self.out))
            self.out = []
        self.writer.close()
        for fut in self.calls.values():
            if not fut.done():
                fut.set_exception(RuntimeError("the program that offers this function has gone"))
        for s in list(self.sup.sessions.values()):
            if s.host is self and not s.closing:
                self.sup.spawn_task(self.sup.drop(s))

    async def run(self) -> None:
        sup = self.sup
        while line := await self.reader.readline():
            rid: int | None = None
            try:
                m = json.loads(line)
                rid, op = m.pop("rid", None), m.pop("op")
                handler = getattr(self, "do_" + op.replace(".", "_"), None)
                if handler is None:
                    raise LookupError(f"unknown request {op}")
                for k in ("text", "line", "task"):  # another kind would break the conversation for ever
                    if not isinstance(m.get(k), str | None):
                        raise TypeError(f"{k} has to be a string")
                if op in ("user", "command", "python", "bash"):
                    self._here()
                out = handler(m)
                if asyncio.iscoroutine(out):
                    sup.spawn_task(self._later(rid, out))
                    # it begins before the next request: a message sent after a stop is not dropped by it
                    await asyncio.sleep(0)
                elif rid is not None:
                    self.send("answer", rid=rid, **(out or {}))
            except Exception as e:
                self.send("answer", rid=rid, error=str(e) or type(e).__name__, kind=getattr(e, "kind", None))

    async def _later(self, rid: int | None, coro: Coroutine[Any, Any, dict[str, Any] | None]) -> None:
        try:
            out = await coro
            if rid is not None:
                self.send("answer", rid=rid, **(out or {}))
        except Exception as e:
            self.send("answer", rid=rid, error=str(e) or type(e).__name__, kind=getattr(e, "kind", None))

    def session(self, m: Request) -> Session:
        name, all = m.get("session") or "main", self.sup.sessions
        # a window may have sent this before it heard of another name
        if not (s := all.get(name) or next((s for s in all.values() if name in s.was), None)):
            raise LookupError(f"no agent {name!r}")
        return s

    def do_hello(self, m: Request) -> None:
        sup = self.sup
        sup.look_at_settings()
        self.answers = m.get("answers", True)
        self.editor = m.get("kind") == "acp"
        self.tells = m.get("kind") == "lanes"
        self.id = m.get("window") or self.id
        # it goes on with what was left running, and with what has had no window yet
        for s in self.open(with_nobody=True) if self.window else ():
            s.editor = False
            if s.closing != "asleep":
                s.windows = {self.id}
            else:
                s.windows = set()  # nor that of a window that was lost
        self.send(
            "state",
            root=str(sup.root),
            spent=sup.cost,
            last=sup.on_screen(),
            sessions=[s.public() for s in sup.sessions.values()],
            blocks={s.name: [*s.blocks.values()] for s in sup.sessions.values()},
            ui=sup.ui,
            notes=sup.notes + sup.wrong + (sup.once if self.window else []),
            asks=[sup.shown_ask(a) for a in sup.asks.values() if not a["host"]],
            settings=sup.shown_settings(),
            unsigned=sup.unsigned,
            updated=sup.updated,
        )
        sup.clients.add(self)  # now, so that this is the first thing it hears
        sup.once = [] if self.window else sup.once

    def do_user(self, m: Request) -> dict[str, int]:
        s = self.session(m)
        self.sup.steer(s, m["text"], bool(m.get("later")), by=self.id)
        return {"n": s.told}

    def do_name(self, m: Request) -> dict[str, str]:
        return {"name": self.sup.rename(self.session(m), m["name"])}

    def do_unqueue(self, m: Request) -> dict[str, Any]:
        """Take back what the agent has not read yet and this window has sent, or nobody knows who; last: only what was sent last, one command or the messages after it."""
        s = self.session(m)
        its = [p for p in self.sup.open(s) if p.by in (None, self.id)]
        if m.get("last") and its:
            n = next((n for n, p in enumerate(reversed(its)) if not self.sup.plain(p)), len(its))
            its = its[-max(n, 1) :]
        return self.sup.take_back(s, its)

    def do_ran(self, m: Request) -> None:
        """The window has run a command that had waited; again: it did not, as it shows another conversation."""
        self.sup.ran(self.session(m), lambda p: p.id == m["id"], m.get("again", False))

    async def do_agent_stop(self, m: Request) -> None:
        """Stop an agent and those it started. It stays listed: a message to it goes on with it."""
        s = self.session(m)
        await (self.sup.stop_agent(s, "by the user") if s.parent else self.sup.sleep([s], by_user=True))

    async def do_stop(self, m: Request) -> dict[str, int]:
        """maybe: only if it is at work, or is about to be."""
        s = self.session(m)
        if m.get("maybe") and not s.busy and s.heard == s.told:
            return {"n": s.told}
        await self.sup.stop_turn(
            s, below=m.get("all"), hold=m.get("hold", False), why=m.get("why") or "by the user"
        )
        return {"n": s.told}

    async def do_back(self, m: Request) -> dict[str, str]:
        """Go on from an earlier block: before a message of the user, after an answer. What the agent does now is stopped first. The messages
        that it has not read go back to the user with the text; a command waits on, until they write. What runs beside the turn goes on, and so do
        its questions; nothing begins a turn by itself while they think of what to write."""
        s = self.session(m)
        back = self.sup.take_back(s, [p for p in self.sup.open(s) if self.sup.plain(p)])["text"]
        done = self.sup.request(s, "back", block=m["block"])
        await self.sup.stop_turn(s, hold=True, own=False)
        try:
            return {"text": "\n".join(x for x in ((await done)["text"], back) if x)}
        except RuntimeError as e:
            raise RuntimeError(f"{e}; it had not read: {back}") if back else e

    async def do_fork(self, m: Request) -> dict[str, str]:
        """Another agent with the conversation as it was at `block`, or all of it. aside: a question that it answers while the first one goes on."""
        s, text = await self.sup.fork(m["session"], m.get("block"), m.get("aside") or "")
        if self.window:
            s.windows.add(self.id)
        if m.get("aside"):
            self.sup.steer(s, m["aside"], False)
        return {"name": s.name, "text": text}

    async def do_history(self, m: Request) -> dict[str, Any]:
        return {"conversations": await asyncio.to_thread(self.sup.history, m.get("session"))}

    def do_now(self, m: Request) -> None:
        self.session(m).send("now")

    def do_background(self, m: Request) -> None:
        self.session(m).send("background")

    def do_restart(self, m: Request) -> None:
        self.sup.restart(self.session(m))

    async def do_restart_all(self, m: Request) -> dict[str, Any]:
        """All of lane starts again. dry: only say what would end with that."""
        ends = self.sup.ends_with()
        if not m.get("dry"):
            await self.sup.restart_all()
        return ends

    def do_python(self, m: Request, op: str = "python") -> None:
        self.sup.reach(
            self.session(m),
            op,
            text=m["text"],
            quiet=m.get("quiet", False),
            later=m.get("later", False),
            by=self.id,
        )

    def do_show(self, m: Request) -> None:
        s = self.session(m)
        b = s.blocks.get(id := f"{s.ids}-pane-{m.get('name') or m['path']}")
        # from the list of jobs you look at it in passing, unless it is in the pane already
        kept = b and not b.get("closed") and not b.get("passing")
        self.sup.look(self, id, bool(m.get("passing")) and not kept)
        if b:
            self.sup.block(s, {**b, "closed": False, "asked": True})
        self.sup.reach(s, "show", path=m["path"], name=m.get("name"))

    def do_unshow(self, m: Request) -> None:
        self.sup.look_away(self, m.get("id") or f"{self.session(m).ids}-pane-{m['name']}")

    def do_job_close(self, m: Request) -> None:
        self.sup.close_job(self.session(m), m["name"])

    def do_stand(self, m: Request) -> None:
        self.sup.keep_stand(self.session(m), m["id"], m["stand"])

    def do_bash(self, m: Request) -> None:
        self.do_python(m, "bash")

    async def do_command(self, m: Request) -> dict[str, int]:
        s, line = self.session(m), m["line"]
        name, word, said = (*line.lstrip("/").split(maxsplit=2), "", "", "")[:3]
        mcp_config.caller.set(s)
        if m.get("window"):  # it is one of the interface, for when the agent has finished
            self.sup.post(s, "command", line, later=True, window=True, client=self, by=self.id)
        elif name not in (s.commands or {}) and (its := await self.sup.prompts_of(s, name)):
            if word not in its:
                raise LookupError(f"/{name} needs one of its prompts: {', '.join(its)}")
            text = await self.sup.mcp.prompt(name, its[word], said.strip())
            self.sup.steer(
                s,
                line,
                bool(m.get("later")),
                by=self.id,
                full=f'<prompt server="{name}" name="{its[word].name}">\n{text}\n</prompt>\n\n{line}',
            )
        else:
            self.sup.reach(s, "command", text=line, later=m.get("later", False), by=self.id)
        return {"n": s.told}

    def do_shows(self, m: Request) -> None:
        sup, before, self.shows = self.sup, self.shows, m["session"]
        for x in (sup.sessions.get(before), sup.sessions.get(self.shows)):
            # on how many screens it is
            before != self.shows and x and sup.changed(x)
        self._here()
        s = sup.sessions.get(self.shows)
        if s and s.ended and s.seen < s.ended:
            sup.changed(s)
        if s and self.window:
            self.do_open(m)
        s and sup.flow(s)  # a command may wait for a window that shows it

    def _here(self) -> None:
        """The user is in this window now: what it shows was on the screen last."""
        sup, s = self.sup, self.sup.sessions.get(self.shows)
        if s and sup.top(s) in sup._yours() and sup.top(s).name != sup.seen:
            sup.seen = sup.top(s).name
            if sup._touched(sup.top(s)):
                sup._note_open()

    def do_seen(self, m: Request) -> None:
        """The user has seen in a list how an agent stands that has ended at this time."""
        s = self.session(m)
        s.seen = max(s.seen, float(m["done_at"]))
        self.sup.changed(s)

    def do_event(self, m: Request) -> None:
        s, kw = self.session(m), {"event": m["event"], "fields": m.get("fields") or {}}
        if m["event"] == "ui.wake" and any(
            c.shows == s.name and c.since < self.since for c in self.sup.clients
        ):
            return  # the same plugin runs in each terminal that shows this conversation; the first of them wakes it
        # its process may still start: a plugin that does not load is told at once
        s.send("event", **kw) or s.once.append(("event", kw))

    def do_fault(self, m: Request) -> None:
        self.sup.log("the interface failed", str(m["text"])[:50_000])

    def do_answer(self, m: Request) -> None:
        a = self.sup.asks.get(m["id"])
        if (
            not (a and a["host"] in (None, self) and self.sup.answer(a, m["answer"]))
            and m["answer"] is not None
        ):
            raise LookupError("the question was no longer open; your answer has not arrived")

    def do_new(self, m: Request) -> dict[str, str]:
        """own=True: the session belongs to this client. It gets a name that is not used yet, unless it resumes one."""
        sup, name, own = self.sup, m.get("name") or "main", bool(m.get("own"))
        if (
            own
            and m.get("resume")
            and name not in sup.sessions
            and not (sup._at(name) / "messages.jsonl").exists()
        ):
            raise LookupError(f"there is no conversation {name!r}")
        if m.get("model") and not sup.fake_model:
            sup.registry.find(m["model"])  # says what is wrong now, not at the first call
        conf = {
            k: m[k]
            for k in (
                "model",
                "thinking",
                *(("root", "tools", "instructions", "cap", "answers", "mcp") if own else ()),
            )
            if m.get(k) is not None
        }
        s = sup.new(
            name,
            m.get("task"),
            resume=m.get("resume", False),
            host=self if own else None,
            editor=self.editor,
            **conf,
        )
        if self.window or self.editor:
            s.windows.add(self.id)
        if not own:
            for x in sup.family(s):
                self._show_again(x)
            if sup._counts(s):
                sup._note_open()
        return {"name": s.name}

    async def do_reopen(self, m: Request) -> dict[str, str | None]:
        sup = self.sup
        before = {*sup.sessions}
        last, name = sup.talks.last(), sup.reopen()
        for s in sup.sessions.values():
            if s.name not in before:
                self._show_again(s)
        return {"name": name, "missing": None if not last or sup._session(last) else sup._called(last)}

    def _show_again(self, s: Session) -> None:
        """One that was closed is open again."""
        if s.blocks:
            self.sup.tell_clients("blocks", session=s.name, blocks=list(s.blocks.values()))
        for k, v in self.sup.ui.items():
            if k.startswith(f"{s.name}:"):
                self.sup.tell_clients("ui.set", session=s.name, name=k.partition(":")[2], value=v)

    def do_result(self, m: Request) -> None:
        """The answer to a `call`: a value, or `raised` = [type, message]."""
        fut = self.calls.get(m["id"])
        if fut and not fut.done():
            fut.set_result({"raised": m["raised"]} if m.get("raised") else {"value": m.get("value")})

    async def do_end(self, m: Request) -> dict[str, Any]:
        """Close a conversation, with the agents below it: it is in the list no more. another: if the user has no other one, an empty one begins."""
        s = self.session(m)
        its = self.sup.family(s)
        ended = {
            "agents": sum(not x.reported for x in its[1:]),
            "jobs": sum(len(self.sup.beside(x)) for x in its),
        }
        await self.sup.drop(s)
        if m.get("another") and not self.sup._yours():
            (new := self.sup.new()).windows.add(self.id)
            ended["new"] = new.name
        return ended

    def do_beside(self, m: Request) -> dict[str, list[str]]:
        """What ends with these agents, as their processes do: jobs and timers."""
        its = [s for n in m["names"] if (s := self.sup.sessions.get(n))]
        return {"jobs": [x for s in its for x in [*self.sup.beside(s), *["a timer"] * s.timers]]}

    async def do_bring(self, m: Request) -> dict[str, str]:
        """List one again that was closed."""
        if (s := self.sup._session(m["name"])) and s.over and s.closing != "asleep":
            await asyncio.wait({s.over})  # it is being closed just now
        name = self.sup.bring(m["name"])
        for x in self.sup.family(self.sup.sessions[name]):
            self._show_again(x)
        self.sup._note_open()
        return {"name": name}

    async def do_delete(self, m: Request) -> None:
        """End a conversation, if it is open. No list shows it any more, also not that of an editor; the history does."""
        await self.sup.delete(m["name"])

    async def do_models(self, m: Request) -> dict[str, Any]:
        reg = self.sup.registry
        await asyncio.to_thread(reg.look)
        usable = {x["provider"] for x in reg.list(available=True)}
        return {
            "models": [
                {
                    k: x.get(k)
                    for k in (
                        "provider",
                        "id",
                        "name",
                        "contextWindow",
                        "cost",
                        "reasoning",
                        "thinkingLevelMap",
                        "note",
                    )
                }
                | {"available": x["provider"] in usable}
                for x in reg.list()
            ],
            "providers": [*reg.providers],
            "problems": reg.problems,
        }

    def do_set(self, m: Request) -> dict[str, Any]:
        """Model, thinking level or spending cap; save=True makes it the default, for this project with project=True.
        settings={key: value} stores any others; the answer then has all that a person may want to change, see config.GROUPS."""
        from lane.providers import level

        s, sup, save = self.session(m), self.sup, dict(m.get("settings") or {})
        model, thinking = m.get("model") and sup.registry.find(m["model"]), m.get("thinking")
        if thinking:
            # says so if there is no such level; what is wrong comes before anything has changed
            level({}, thinking)
        if "cap" in m and not config.SETTINGS["spendingCap"].fits(m["cap"]):
            raise ValueError(f"cap must be {config.SETTINGS['spendingCap'].allowed}")
        if model and m.get("save"):
            save |= {"defaultProvider": model["provider"], "defaultModel": model["id"]}
        if thinking and m.get("save"):  # what you chose, also if this model does not offer it
            save["defaultThinkingLevel"] = thinking
        if save:
            sup.save(save, m.get("project"))
        elif m.get("settings") is not None:
            sup.read_settings()
        if model:
            s.model, s.refused = f"{model['provider']}/{model['id']}", None
        # back to the default, as one that you choose reaches the conversation, too
        if save.get("defaultThinkingLevel", "") is None:
            sup.think(s, sup.settings["defaultThinkingLevel"])
        if thinking:
            sup.think(s, thinking)
        if "cap" in m:
            sup.settings["spendingCap"] = sup.given["spendingCap"] = m["cap"]
        now = s.choice()
        s.send("config", **now)
        sup.changed(s)
        out = {
            **now["turn"],
            "levels": now["config"]["limits"]["levels"],
            "cap": sup.settings.get("spendingCap"),
            "spent": sup.spent,
        }
        if model and not sup.registry.has_key(model["provider"]):
            out["no_key"] = model["provider"]
        return out if m.get("settings") is None else {**out, "settings": self.all_settings(s)}

    def all_settings(self, s: Session) -> dict[str, dict[str, Any]]:
        """What config.shown() says, and "late": when a change will count that does not count yet."""
        out = config.shown(self.sup.root, self.sup.given, self.sup.find_model)
        for k, x in out.items():
            when = config.SETTINGS[k].counts
            old = self.sup.settings if when == config.LANE else s.settings
            x["late"] = when if when and old and config.at(old, k) != x["value"] else ""
        return out

    def do_login(self, m: Request) -> dict[str, Any]:
        """Store an API key. It stays here and in the user's auth.json (mode 600)."""
        from lane.providers import no_provider, store_key

        if m["provider"] not in self.sup.registry.providers:
            raise LookupError(no_provider(m["provider"], self.sup.registry.providers))
        store_key(self.sup.user, m["provider"], m["key"])
        self.sup.signed[m["provider"]] += 1
        conns = self.sup.mcp.conns if self.sup.mcp else {}
        for name in [
            n for n, c in conns.items() if c.state == "needs-auth" and c.server.provider == m["provider"]
        ]:
            del conns[name]  # the next use connects it with the new key
        return {}

    def do_logout(self, m: Request) -> dict[str, str]:
        from lane.providers import no_provider, remove_key

        if remove_key(self.sup.user, m["provider"]):
            return {"result": "forgotten"}
        if m["provider"] not in self.sup.registry.providers:
            raise LookupError(no_provider(m["provider"], self.sup.registry.providers))
        return {"result": f"no key was stored for {m['provider']}"}

    def do_trust(self, m: Request) -> dict[str, str]:
        config.trust(self.sup.root, m.get("yes", True))
        self.sup.clean.discard(self.sup.root)
        self.sup.given["trusted"] = m.get("yes", True)
        self.sup.read_settings()
        self.sup.spawn_task(self.sup.start_mcp())  # those of .lane/mcp.json
        return {
            "result": "trusted; /restart applies the project's settings and plugins to a running session"
            if m.get("yes", True)
            else "no longer trusted; /restart takes the project's settings and plugins out of a running session"
        }

    async def do_mcp(self, m: Request) -> dict[str, Any]:
        """What /mcp does, see docs/internals.md. `name` is the server."""
        what, name = m["what"], m.get("name")
        if what == "give" and not m["servers"] and not self.sup.mcp:
            return {"wrong": []}
        mcp_config.caller.set(m.get("session") and self.session(m))
        h = None if what == "list" and self.sup.no_mcp() else await self.sup.mcp_host()
        if what == "list":
            servers, errors = (h.servers(), h.load()[1]) if h else ([], [])
            if any(x["state"] == "off" for x in servers):  # added while lane runs
                self.sup.spawn_task(h.start())
            for n in [n for n, c in h.conns.items() if c.state == "connected" and not c.fresh] if h else ():
                self.sup.spawn_task(h.tools(n))  # the server has said that they changed
            if note := config.unused(mcp_config.project_file(self.sup.root), self.sup.root):
                errors.append(note)
            return {"servers": servers, "errors": errors, "project": config.trusted(self.sup.root)}
        if what == "give":
            wrong = h.give(self.sup.top(self.session(m)).name, m["servers"])
            self.sup.spawn_task(self.sup.start_mcp())
            return {"wrong": wrong}
        if what == "text":
            return {"result": await h.text()}
        if what in ("login", "logout", "reconnect"):
            try:
                return {"result": await getattr(h, what)(name)}
            finally:
                self.sup.look_at_mcp()
        if what in ("enable", "disable", "exposure"):
            if await h.change(
                name,  # ty: ignore[invalid-argument-type]
                project=m.get("project", False),
                **({"exposure": m["exposure"]} if what == "exposure" else {"enabled": what == "enable"}),
            ):
                self.sup.say_trusted()
            x = h.about(h.server(name))  # ty: ignore[invalid-argument-type]
            return {"result": f"{name}: {x['status']}{', tools hidden' * (x['exposure'] == 'hidden')}"}
        raise LookupError(
            "Usage: /mcp, /mcp login, logout or reconnect [server], /mcp enable or disable server. To add one, in a shell: lane mcp add NAME -- COMMAND, or --url URL"
        )

    def do_quit(self, m: Request) -> None:
        """Everything ends, whoever has it open."""
        self.sup.spawn_task(self.sup.close())

    def do_hold(self, m: Request) -> None:
        """The process of a window, from before the interface comes until after the last one has gone: a window that starts or begins anew counts, too."""
        if not self.sup.server.is_serving():  # lane is ending: the window starts another one
            return self.close()
        self.id = m["window"]
        self.sup.holders.add(self), self.sup.clients.discard(self)

    def do_open(self, m: Request) -> None:
        """This window or editor has the conversation open; open=False: no longer."""
        s = self.sup.top(self.session(m))
        s.windows.add(self.id) if m.get("open", True) else s.windows.discard(self.id)

    def others(self, terminals: bool = False) -> set[str]:
        """The other windows and editors that are there; terminals: only windows."""
        return {
            c.id
            for c in (*self.sup.holders, *self.sup.clients)
            if c in self.sup.holders or c.window or c.editor and not terminals
        } - {self.id}

    def open(self, with_nobody: bool = False) -> list[Session]:
        """The conversations of windows and editors, not those of programs; or only those that no other one has open now."""
        return [
            s
            for s in self.sup.sessions.values()
            if not (s.parent or s.host) and not (with_nobody and s.windows & self.others())
        ]

    async def do_leave(self, m: Request) -> dict[str, Any]:
        """The user quits this window or editor. What no other one has open ends, and lane if nothing is left. What was left running, by /detach or as its
        window was lost, goes on, which the answer says: `stays`, and how many `agents` at work and `jobs` end. dry: only say what would happen."""
        sup, there, last = self.sup, self.others(), self.window and not self.others(terminals=True)
        # who has just come and has not said yet what it shows gets the one that was on the screen last
        new = self.others(terminals=True) - {w for s in sup.sessions.values() for w in s.windows}
        free = [s for s in self.open(with_nobody=True) if not (new and s.name == sup.on_screen())]
        its = [s for s in free if self.id in s.windows or last and not s.windows]
        stays = [
            s.name
            for s in free
            if s not in its
            and any(
                sup.at_it(x) or sup.beside(x) or x.name in {a["session"] for a in sup.asks.values()}
                for x in sup.family(s)
            )
        ]
        all, seen = [x for s in its for x in sup.family(s)], sup.sessions.get(self.shows)
        says = {
            "here": not seen or sup.top(seen) in its,
            "agents": sum(map(sup.at_it, all)),
            "jobs": sum(len(sup.beside(x)) for x in all),
            "stays": stays,
        }
        if m.get("dry"):
            return says
        sup.holders = {c for c in sup.holders if c.id != self.id}
        for s in self.open():
            s.windows.discard(self.id)
            # it is the user's now, who has it in a window
            s.editor = s.editor and not s.windows & self.others(terminals=True)
        if (
            not there
            and not sup.anybody(self)
            and len(its) == sum(not s.parent for s in sup.sessions.values())
        ):
            sup.spawn_task(sup.close())
            return {**says, "lane": True}
        sup.clients.discard(self)  # it need not hear how they go
        rest = [s for s in its if not sup._counts(s)]  # nobody has done anything in them
        await asyncio.gather(
            sup.sleep([s for s in its if s not in rest]), *(sup.drop(s, "closed") for s in rest)
        )
        asyncio.get_running_loop().call_soon(self.close)  # after the answer
        awake = any(s.closing != "asleep" for s in sup.sessions.values())
        if not awake and not sup.anybody():  # another one has left meanwhile
            sup.spawn_task(sup.close())
        return says
