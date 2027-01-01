"""Agents in a web page.

    app.mount("/lane", lane.web("assistant", allow=visitor))      in any ASGI app; the script is then /lane/lane.js
    def visitor(request): return request.session.get("user")      an id for whoever asks, or None to refuse

    <script type="module" src="/lane/lane.js"></script>
    <lane-chat src="/lane"></lane-chat>

Visitors can talk to agents and see what these do, nothing else: they choose no model, folder or settings, and they see only
their own chats. But an agent does what its visitor says, and it can read everything in the folder: so give it one that was made
for it, not that of your app. It writes nothing there unless you say sandbox="closed"; then what one agent writes the others can
read, and your app would run what they changed in its code. Everything is kept in one process, so run the app with one worker.
For apps in other languages `lane serve` is the same as a program of its own.

What lane.js uses, below the address where it is mounted (JSON; errors are {"error": text, "kind"}):

    POST /chats {text}              -> {id, turn}      begin a chat
    GET  /chats                     -> [{id, title, updated, status, turn}]   one's own; status: idle working waiting paused stopped failed
    GET  /chats/{id}                -> the same with blocks, agents, questions, and event, the id of the last event
    POST /chats/{id} {text}         -> {id, turn}      go on; while the agent works it reads it with its next step
    POST /chats/{id}/stop           -> {}
    POST /chats/{id}/answer {id, answer}               to a question; null: no answer
    GET  /chats/{id}/events         server-sent events; Last-Event-ID goes on after an interruption, without it all is sent
        {"type": "reset"}                              forget what you have, all of it follows
        {"type": "block", "block": {id, kind, agent?, …}}      new or changed, see docs/internals.md; agent: whose it is, if a
                                                       subagent's. {id, agent?, "add": {field: text}}: append this to the block
                                                       {id, agent?, "state": "gone"}: it is no longer there
        {"type": "agent", "agent": {name, task, status, parent?}}
        {"type": "question", "question": {id, text, options, agent?}}, later {id, "over": true}
        {"type": "chat", "chat": {id, title, status, turn, updated, kind?}}   kind: why it has failed, as of lane.Failed; a message is done when its turn is no longer working or waiting
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import fcntl
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import os
import secrets
import signal
import socket
import sys
import time
import types
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, Response, StreamingResponse
from starlette.routing import Route

from . import embed
from .core import config, past
from .core.box import open_own
from .core.conversations import Conversations
from .core.wire import BlockInfo, Request, SessionInfo, valid

if TYPE_CHECKING:
    import builtins

    import starlette.requests

    from lane.client import Client

log = logging.getLogger("lane.web")
# in a function given as tools=: visitor.get() is the id of whoever it works for
visitor = contextvars.ContextVar("visitor")
SCRIPT = Path(__file__).parent / "web" / "lane.js"
# options of one conversation; the others are settings of the lane
CONVERSATION = (
    "model",
    "thinking",
    "instructions",
)
# kinds of blocks that visitors get with steps=False, beside errors and what is said here
WORDS = (
    "user",
    "text",
    "say",
    "table",
    "chart",
    "curves",
    "picture",
)
LARGEST = 2**20  # characters of a block that a browser gets
DAY = 86400
SWEEP = 1  # seconds after which it looks again for chats that nobody uses, or that take too long


Key = str | tuple[str, str]  # of an item of a chat: a name, or (agent, block)


class No(Exception):
    """Refused, with the HTTP status that says so."""

    def __init__(self, status: int, text: str, kind: str | None = None) -> None:
        super().__init__(text)
        self.status, self.kind = status, kind


class Chat:
    """One conversation as its visitor sees it: items that change, each with the number of its last change."""

    def __init__(self, id: str, about: dict[str, Any]) -> None:
        self.id, self.about = id, about  # about: what is kept in web.jsonl
        self.items: dict[tuple[str, Key], tuple[int, dict[str, Any]]] = {}
        self.n, self.epoch, self.changed = 0, secrets.token_hex(3), asyncio.Event()
        self.lock, self.open, self.watchers, self.seen = asyncio.Lock(), False, 0, time.time()
        self.status, self.turn = "idle", 0
        self.kind = "failed"  # why it has failed, if it has: as of lane.Failed
        self.began: float = 0
        # as its session says; the number of what the visitor said last, None: on its way
        self.state: SessionInfo = {}
        self.sent: int | None = 0
        self.halt = False
        self.unread: list[str] = []  # ids of what it has not read yet
        self.asked = False  # is it at work for its visitor, or only because of a timer?
        self.before = about["cost"]
        self.costs: dict[str, float] = {}

    busy = property(lambda self: self.status in ("working", "waiting"))

    def put(self, kind: str, key: Key, value: dict[str, Any]) -> None:
        self.n += 1
        self.items[kind, key] = (self.n, value)
        self.changed.set()
        self.changed = asyncio.Event()

    def get(self, kind: str, key: Key) -> dict[str, Any]:
        return self.items.get((kind, key), (0, {}))[1]

    def all(self, kind: str) -> list[dict[str, Any]]:
        return [v for (k, _), (_, v) in self.items.items() if k == kind]


class Web:
    def __init__(
        self,
        cwd: Path | str,
        allow: Callable | None = None,
        *,
        token: str | None = None,
        names: Sequence[str] = (),
        max_text: int = 100_000,
        chats_per_day: int = 50,
        active_per_visitor: int = 3,
        active_total: int = 20,
        idle_seconds: float = 600,
        steps: bool = True,
        tools: Sequence[Callable] = (),
        mcp: str | Iterable[str] = (),
        cap: float | None = None,
        timeout: float | None = None,
        sandbox: str | None = None,
        **options: Any,
    ) -> None:
        # what is wrong shows when the app starts, not to the first visitor
        if bad := {"answer", "on_block", "session", "name"} & options.keys():
            raise TypeError(f"lane.web takes no {', '.join(sorted(bad))}")
        if allow is not None and not callable(allow):
            raise TypeError(f"allow is a function (request) -> id of the visitor or None, not {allow!r}")
        embed.numbers(
            cap=cap,
            timeout=timeout,
            max_text=max_text,
            chats_per_day=chats_per_day,
            active_per_visitor=active_per_visitor,
            active_total=active_total,
            idle_seconds=idle_seconds,
        )
        self.allow, self.steps = allow, steps
        self.token = None if allow else token or secrets.token_urlsafe(24)
        self.names = {
            h.split("//")[-1].rstrip("/").lower() for h in ([names] if isinstance(names, str) else names)
        }
        self.size = max_text
        self.per_day = chats_per_day
        self.each = active_per_visitor
        self.most = active_total
        self.idle = idle_seconds
        self.cap, self.timeout = cap, timeout
        self.tools, specs = embed.offered(list(tools))
        self.new: dict[str, Any] = {
            "own": True,
            "answers": True,
            "tools": specs,
            "mcp": [mcp] if isinstance(mcp, str) else list(mcp),
            **{k: options.pop(k, None) for k in CONVERSATION},
        }
        # never empty, so the lane is our own
        self.root, self.settings = embed.checked(
            cwd, {"sandbox": "readonly" if sandbox is None else sandbox, **options}
        )
        if self.new["model"] or self.new["thinking"]:
            from .providers import ProviderError, Registry, level

            try:
                level({}, self.new["thinking"])
                if self.new["model"]:
                    Registry(
                        config.user_dir(),
                        self.root / ".lane",
                        config.load(self.root, self.settings)[0]["projectPlugins"],
                    ).find(self.new["model"])
            except ProviderError as e:
                raise embed.Failed(str(e), kind="model") from None
        self.client: Client | None = None
        self.end: Callable[[], Awaitable[None]] | None = None
        self.connecting = asyncio.Lock()
        self.tasks: dict[str, asyncio.Task[object]] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.alone: IO[Any] | None = None  # the lock that says this process has the chats
        self.known: dict[str, dict[str, Any]] | None = None
        self.chats: dict[str, Chat] = {}
        # name of any agent -> its chat
        self.family: dict[str, Chat] = {}
        self.asks: dict[str, Chat] = {}

    # -- the lane behind it -----------------------------------------------------------------------------------------------
    async def connect(self) -> None:
        async with self.connecting:
            if not self.client:
                self.client, self.end = await embed.connect(self.root, **self.settings)
                self.loop = asyncio.get_running_loop()
                self._task("read", self._read(self.client))
                if "sweep" not in self.tasks:
                    self._task("sweep", self._sweep())
                self._only_one()

    def _only_one(self) -> None:
        if not self.alone:
            self.alone = open_own(self.root / ".lane/s/web.lock", "a")
            try:
                fcntl.flock(self.alone, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log.warning(
                    "lane: another process has chats for %s too, and neither knows those of the other; run the app with one worker",
                    self.root,
                )

    async def close(self) -> None:
        end, self.end, self.client, self.loop = self.end, None, None, None
        if end:
            await end()
        for t in list(self.tasks.values()):
            t.cancel()

    def _task(self, key: str, coro: Coroutine[Any, Any, object]) -> None:
        self.tasks[key] = t = asyncio.create_task(coro)

        def ended(t: asyncio.Task) -> None:
            if self.tasks.get(key) is t:
                del self.tasks[key]
            if not t.cancelled() and t.exception():
                log.error("lane: %s failed", key, exc_info=t.exception())

        t.add_done_callback(ended)

    async def _read(self, client: Client) -> None:
        async for m in client:
            try:
                self._hear(m)
            except Exception:
                log.exception("lane: message %s", m.get("op"))
        if self.client is client:
            self.client = None  # the next message starts another one
        for chat in [c for c in self.chats.values() if c.open]:
            self._ended(chat, "stopped")

    def _hear(self, m: Request) -> None:
        op = m["op"]
        if op == "session":
            s = m["session"]
            chat = self.family.get(s["name"]) or self.family.get(s["parent"])
            if chat:
                self.family[s["name"]] = chat
                chat.costs[s["name"]] = s["usage"]["cost"] or 0
                chat.about["cost"] = chat.before + sum(chat.costs.values())
                self._main(chat, s) if s["name"] == chat.id else self._agent(chat, s)
        elif op == "call":
            chat = self.family[m["session"]]
            visitor.set(chat.about["owner"])  # the task starts with a copy
            self._task(m["id"], embed.serve_call(self.client, self.tools, m))  # ty: ignore[invalid-argument-type]
        elif op == "call.end" and m["id"] in self.tasks:
            self.tasks[m["id"]].cancel()
        elif op == "asked" and m["id"] in self.asks:
            self.asks.pop(m["id"]).put("question", m["id"], {"id": m["id"], "over": True})
        elif chat := self.family.get(m.get("session")):
            if op == "block":
                self._block(chat, m["session"], m["block"])
            elif op == "delta":
                self._delta(chat, m["session"], m)
            elif op == "ask":
                self.asks[m["id"]] = chat
                chat.seen = time.time()
                chat.put(
                    "question",
                    m["id"],
                    {
                        "id": m["id"],
                        "text": str(m["question"]),
                        "options": [str(x) for x in m["options"]],
                        "free": bool(m.get("free")),
                        **self._whose(chat, m["session"]),
                    },
                )
            elif op == "notify":
                if self.steps or m["session"] == chat.id:
                    self._tell(chat, f"notify-{chat.n}", m["text"], m["session"])

    def _whose(self, chat: Chat, name: str) -> dict[str, str]:
        return {} if name == chat.id else {"agent": name}

    def _agent(self, chat: Chat, s: SessionInfo) -> None:
        if not self.steps:
            return
        a = {
            "name": s["name"],
            "task": s["task"],
            "status": "working" if s["status"] == "background" else s["status"],
            **({} if s["parent"] == chat.id else {"parent": s["parent"]}),
        }
        if a != chat.get("agent", a["name"]):
            chat.about["agents"][a["name"]] = {k: v for k, v in a.items() if k != "status"}
            chat.put("agent", a["name"], a)

    def _main(self, chat: Chat, s: SessionInfo) -> None:
        chat.state = s
        was, chat.unread = chat.unread, [b["id"] for b in s["unread"]]
        for b in [
            b for b in s["unread"] if b["id"] not in was and s["status"] in ("working", "frozen")
        ]:  # else it reads it at once
            self._block(chat, chat.id, b)
        for i in [i for i in was if i not in chat.unread]:  # read or taken back
            self._block(chat, chat.id, {"id": i, "state": "gone"})
        if s["status"] == "working" and chat.halt:
            chat.halt = False
            self.client.send("stop", session=chat.id, all=True)
        self._judge(chat)

    def _judge(self, chat: Chat) -> None:
        """Is the chat at work, or only something that it has started, or is it over?"""
        s = chat.state
        if chat.sent is None or s and (s["heard"] < chat.sent or s["status"] in ("working", "frozen")):
            self._set(chat, "working")
        elif s and s["status"] == "background":
            self._set(chat, "waiting")
        elif s and chat.busy and s["rests"]:
            self._over(chat)

    def _over(self, chat: Chat) -> None:
        if chat.asked or chat.watchers:
            chat.seen = time.time()
        chat.asked, chat.kind = False, chat.state.get("trouble") or "failed"
        self._set(
            chat, chat.state["status"] if chat.state["status"] in ("failed", "stopped", "paused") else "idle"
        )
        self._save(chat)
        if chat.open and self._alone(
            chat
        ):  # a timer can wake it so often that _sweep() always finds it at work
            self._task(f"end {chat.id}", self._shut(chat))

    def _set(self, chat: Chat, status: str) -> None:
        if status != chat.status:
            if not chat.busy:  # a timer can begin work, too
                chat.began = time.time()
            chat.status = status
            self._show(chat)

    def _show(self, chat: Chat) -> None:
        chat.put("chat", "", self._about(chat.id, chat.about, chat))

    def _about(self, id: str, about: dict[str, Any], chat: Chat | None = None) -> dict[str, Any]:
        cost = {} if self.allow else {"cost": round(about["cost"], 6)}
        return {
            "id": id,
            "title": about["title"],
            "updated": about["last"],
            "status": chat.status if chat else "idle",
            "turn": chat.turn if chat else 0,
            **({"kind": chat.kind} if chat and chat.status == "failed" else {}),
            **cost,
        }

    # -- blocks ----------------------------------------------------------------------------------------------------------
    def _block(self, chat: Chat, name: str, new: BlockInfo) -> dict[str, Any] | None:
        """Agents make blocks as they like, so nothing about their fields is sure."""
        new, id = valid(new), str(new.get("id"))
        old = chat.get("block", (name, id))
        if new.get("state") == "gone":
            return old and chat.put(
                "block", (name, id), {"id": id, "kind": "", "state": "gone", **self._whose(chat, name)}
            )
        if new.get("kind") == "notice" and new.get("cut"):  # _chat() says that in its own words
            return
        if new.get("kind") == "user" and not old and "text" not in new:
            return
        b: dict[str, Any] = {k: v for k, v in new.items() if k not in ("note", "again")}  # _delta() says that
        b |= {"id": id, **self._whose(chat, name)}
        b.pop("usage", None)
        if self.allow and isinstance(b.get("took"), dict):
            b["took"] = {k: v for k, v in b["took"].items() if k != "cost"}
        if not self.steps:
            failed = b.get("kind") == "notice" and b.get("level") == "error"
            if name != chat.id or b.get("kind") not in WORDS and not failed:
                return
            b.pop("reasoning", None)
        for k in ("kind", "md", "reasoning", "text", "title", "output", "diff", "code"):
            if k in b and not isinstance(b[k], str):
                b[k] = "" if b[k] is None else str(b[k])
        if b.get("sender") == chat.id:
            del b["sender"]
        if b["kind"] == "notice" and b.get("level") == "error" and self.allow:
            # for you; it may name folders, servers and accounts
            log.warning("lane: chat %s: %s", chat.id, b["text"])
            b["text"] = (
                "This conversation has reached its limit."
                if b.get("trouble") == "cap"
                else "Something went wrong here."
            )
        if len(json.dumps(b)) > LARGEST:
            return self._tell(chat, id, "This is too large to be shown.", name)
        chat.put("block", (name, id), b)

    def _tell(self, chat: Chat, id: str, text: str, name: str | None = None) -> None:
        """Say something to the visitor that is no block of an agent."""
        name = name or chat.id
        b = {"id": id, "kind": "notice", "text": str(text), **self._whose(chat, name)}
        chat.put("block", (name, id), b)

    def _delta(self, chat: Chat, name: str, m: Request) -> None:
        key = name, m["block"]
        b = dict(chat.get("block", key))
        if not b:
            return
        if m.get("reset"):
            b.update(md="", reasoning="", writing=0)
        for k, field in (("text", "md"), ("reasoning", "reasoning")):
            if m.get(k) and (self.steps or k == "text"):
                b[field] = b.get(field, "") + m[k]
        if m.get("tool") and self.steps:
            b["writing"] = b.get("writing", 0) + len(m["tool"])
        if "note" in m or b.get("note"):
            b["note"] = (
                ""
                if "note" not in m
                else "The model does not answer; trying again…"
                if self.allow
                else m["note"]
            )
        chat.put("block", key, b)

    # -- conversations ------------------------------------------------------------------------------------------------------
    def _index(self) -> dict[str, Any]:
        """{id: about} of all chats there were. Agents in a sandbox cannot write to this file."""
        if self.known is None:
            self.known = {}
            if config.foreign(
                self.root
            ):  # it came with the project, and is set aside when the first agent starts
                return self.known
            with contextlib.suppress(FileNotFoundError), open_own(self.root / ".lane/s/web.jsonl", "r") as f:
                for line in f:
                    with contextlib.suppress(ValueError, KeyError):  # a line cut short by a crash
                        about = json.loads(line)
                        self.known[about.pop("id")] = about
        return self.known

    def _save(self, chat: Chat) -> None:
        chat.about["last"] = time.time()
        with open_own(self.root / ".lane/s/web.jsonl", "a") as f:
            f.write(json.dumps({"id": chat.id, **chat.about}) + "\n")

    def _past(self, name: str) -> builtins.list[BlockInfo]:
        """The blocks of a conversation on disk. The agent could have written there."""
        out, folder = {}, Conversations((self.root / ".lane/s").resolve()).path(name)
        for path in (folder / "blocks.jsonl", *sorted((folder / "pane").glob("*.json"))):
            with contextlib.suppress(OSError), open_own(path, "rb", folder) as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - 2**24))  # the newest part is what counts
                out |= past.blocks(past.rows(f.read(2**24).splitlines()))[0]
        with (
            contextlib.suppress(OSError, ValueError, TypeError, LookupError, RecursionError),
            open_own(folder / "unread.json", "r", folder) as f,
        ):
            out |= {
                x["id"]: {"id": x["id"], "kind": "user", "text": x["text"], "state": "queued"}
                for x in json.load(f)
                if x["op"] == "user"  # the rest is of other agents, or of its own process
            }
        return [b for b in out.values() if isinstance(b.get("kind"), str)]

    async def _chat(self, request: starlette.requests.Request, who: str) -> Chat:
        id = request.path_params["id"]
        about = self._index().get(id)
        if not about or about["owner"] != who:
            raise No(404, "There is no such chat.")
        if id not in self.chats:
            names = [id, *about["agents"]]
            past = await run_in_threadpool(lambda: [(n, self._past(n)) for n in names])
            if id not in self.chats:
                chat = Chat(id, about)
                self._show(chat)
                for a in about["agents"].values():
                    chat.put("agent", a["name"], {**a, "status": "done"})
                for name, blocks in past:
                    for b in blocks:
                        self._block(chat, name, b)
                self._cut(chat)
                said = [b for b in past[0][1] if "pane" not in b]
                said = said[
                    max(
                        (i for i, b in enumerate(said) if b["kind"] == "user" and not b.get("sender")),
                        default=len(said),
                    ) :
                ]
                if said and not any(
                    b["kind"] == "notice" and not b.get("cut") or b["kind"] == "text" and b.get("final")
                    for b in said
                ):
                    self._tell(chat, "interrupted", "This was interrupted. Write again to go on.")
                self.chats[id] = chat
        return self.chats[id]

    async def _open(self, chat: Chat) -> None:
        """Start its session, if it has none."""
        left = None if self.cap is None else self.cap - chat.about["cost"]
        if left is not None and left <= 0:
            raise No(403, "This conversation has reached its limit.", "cap")
        for some, limit, why in (
            (
                [c for c in self.chats.values() if c.about["owner"] == chat.about["owner"]],
                self.each,
                "Your other chats are still at work. Stop one or wait until it is done.",
            ),
            (
                list(self.chats.values()),
                self.most,
                "Too many people are here right now. Try again in a moment.",
            ),
        ):
            some = [c for c in some if c.open]
            if len(some) >= limit:
                free = min(
                    (c for c in some if (not c.busy or self._left(c)) and not c.lock.locked()),
                    key=lambda c: (c.busy, c.seen),
                    default=None,
                )
                if not free:
                    raise No(429, why, "busy")
                await self._shut(free)
        chat.open, chat.before, chat.costs, chat.state = True, chat.about["cost"], {}, SessionInfo()
        self.family[chat.id] = chat  # before it is made, to hear everything about it
        try:
            await self.connect()
            begun = (Conversations(self.root / ".lane/s").path(chat.id) / "messages.jsonl").exists()
            await self.client.ask("new", name=chat.id, resume=begun, cap=left, **self.new)
        except BaseException as e:
            self._ended(chat)
            if isinstance(e, RuntimeError | embed.Failed | OSError):
                raise self._trouble(e) from e
            raise

    def _trouble(self, e: Exception) -> No:
        log.error("lane: %s", e)
        return No(
            503,
            "The assistant is not available right now." if self.allow else str(e),
            getattr(e, "kind", None),
        )

    def _left(self, chat: Chat) -> bool:
        """Only a job of it still runs, and nobody has been there for long."""
        return chat.status == "waiting" and self._alone(chat)

    def _alone(self, chat: Chat) -> bool:
        return not chat.watchers and time.time() - chat.seen > self.idle

    async def _shut(self, chat: Chat) -> None:
        async with chat.lock:
            if chat.open and (not chat.busy or self._left(chat)):
                with contextlib.suppress(RuntimeError, OSError):
                    await self.client.ask("end", session=chat.id)
                self._ended(chat)

    def _ended(self, chat: Chat, status: str = "idle") -> None:
        """Its session is gone; the next message starts it again."""
        chat.open = chat.halt = False
        chat.unread, chat.state, chat.sent = [], SessionInfo(), 0
        self.family = {n: c for n, c in self.family.items() if c is not chat}
        for i in [i for i, c in self.asks.items() if c is chat]:
            self.asks.pop(i).put("question", i, {"id": i, "over": True})
        for a in chat.all("agent"):
            if a["status"] not in ("done", "failed", "stopped"):
                chat.put("agent", a["name"], {**a, "status": "stopped"})
        self._cut(chat)
        if chat.busy:
            self._set(chat, status)
            self._save(chat)

    def _cut(self, chat: Chat) -> None:
        """Lane is gone, so what still ran there will not say that it has ended."""
        for (kind, key), (_, b) in list(chat.items.items()):
            if kind == "block" and b.get("state") == "running":
                chat.put("block", key, {**b, "state": "failed" if b["kind"] == "tool" else "done"})
            elif kind == "block" and b.get("state") == "queued":
                chat.put("block", key, {**b, "state": "withdrawn"})

    async def _say(self, chat: Chat, text: str) -> dict[str, Any]:
        async with chat.lock:
            if not chat.open:
                await self._open(chat)
            if not chat.busy:
                chat.turn += 1
            chat.sent, chat.asked, chat.halt = None, True, False
            chat.began = chat.seen = time.time()
            self._judge(chat)
            self._show(chat)
            try:
                chat.sent = (await self.client.ask("user", session=chat.id, text=text))["n"]
            except (RuntimeError, OSError, AttributeError) as e:
                self._ended(chat)
                raise self._trouble(e) from e
            self._judge(chat)
        return {"id": chat.id, "turn": chat.turn}

    async def _sweep(self) -> NoReturn:
        """End chats that nobody uses, stop those that take too long."""
        while True:
            await asyncio.sleep(SWEEP)
            now = time.time()
            for chat in list(self.chats.values()):
                if chat.busy and self.timeout and now - chat.began > self.timeout:
                    chat.began = now
                    self._tell(chat, f"timeout-{chat.n}", "Stopped, because it took too long.")
                    await self._halt(chat, why=f"as its time of {self.timeout:g} s was over")
                if now - chat.seen > self.idle:
                    for i in [
                        i for i, c in self.asks.items() if c is chat and not chat.watchers
                    ]:  # nobody is going to answer
                        self.client.send("answer", id=i, answer=None)
                    if chat.open and not chat.busy:
                        await self._shut(chat)
                    if not chat.open and not chat.watchers and not chat.lock.locked():
                        self.chats.pop(chat.id, None)

    async def _halt(self, chat: Chat, **why: str) -> None:
        if chat.open and self.client:
            # then again when it has begun; while its process starts there is nobody yet who could stop
            s = chat.state
            chat.halt = chat.sent is None or (
                s["status"] != "working"
                and (s["heard"] < chat.sent or s["status"] in ("waiting", "starting"))
            )
            for i in [i for i, c in self.asks.items() if c is chat]:
                self.client.send("answer", id=i, answer=None)
            with contextlib.suppress(RuntimeError):
                await self.client.ask("stop", session=chat.id, all=True, **why)

    # -- requests ------------------------------------------------------------------------------------------------------------------
    def check(self, request: starlette.requests.Request) -> None:
        """Only pages of this server may use it. A page elsewhere can send requests here, and with a name of its own that
        points to this machine (DNS rebinding) it even passes for one of ours; Host and Origin show it."""
        host, origin = request.headers.get("host", "").lower(), request.headers.get("origin")
        if not (_name(host) in self.names or host in self.names or _local(_name(host))):
            raise No(
                403,
                f'The host {host[:100]!r} is not known here. If it is yours, add it: names=["{_name(host)[:100]}"]',
                "host",
            )
        if origin is not None:
            origin = urlsplit(origin.lower()).netloc
            if origin != host and origin not in self.names and _name(origin) not in self.names:
                raise No(
                    403,
                    "Requests from other sites are refused. If it is your site, add it: names=[…]",
                    "origin",
                )

    async def who(self, request: starlette.requests.Request) -> str:
        if not self.allow:
            kind, _, token = request.headers.get("authorization", "").partition(" ")
            if kind.lower() != "bearer" or not hmac.compare_digest(
                token.strip().encode(), self.token.encode()
            ):
                raise No(401, "This needs the token that lane has printed.", "token")
            # an app that has the token may serve many people
            return request.headers.get("lane-visitor") or "token"
        ask = inspect.iscoroutinefunction(self.allow) or inspect.iscoroutinefunction(
            type(self.allow).__call__
        )
        id = await self.allow(request) if ask else await run_in_threadpool(self.allow, request)
        if id is None:
            raise No(403, "You may not use this.", "refused")
        if isinstance(id, int | uuid.UUID) and not isinstance(id, bool):  # as they come from a database
            id = str(id)
        if not isinstance(id, str) or not id:  # True for everybody would show them each other's chats
            raise TypeError(
                f"allow must give an id for the visitor (text or a whole number) or None, not {id!r}"
            )
        return id

    async def body(self, request: starlette.requests.Request) -> dict[str, Any]:
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise No(415, "Send application/json.")
        data = b""
        async for part in request.stream():
            data += part
            if len(data) > 12 * self.size + 1000:  # one character may take 12 bytes in JSON
                raise No(413, f"Too long: at most {self.size} characters.")
        try:
            data = json.loads(data)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise No(400, "Send a JSON object.")
        return data

    def text(self, data: dict[str, Any], key: str) -> str:
        text = data.get(key)
        if not isinstance(text, str) or not text.strip():
            raise No(400, f"{key!r} must be a text.")
        if len(text) > self.size:
            raise No(413, f"Too long: at most {self.size} characters.")
        return text

    async def begin(self, request: starlette.requests.Request, who: str) -> dict[str, Any]:
        text, now = self.text(await self.body(request), "text"), time.time()
        known = self._index()
        if sum(a["owner"] == who and now - a["made"] < DAY for a in known.values()) >= self.per_day:
            raise No(429, "You have begun too many chats today. Go on in one of them.", "chats")
        id = f"chat-{secrets.token_hex(6)}"
        title = " ".join(text.split())
        known[id] = {
            "owner": who,
            "title": title[:79] + "…" if len(title) > 80 else title,
            "made": now,
            "last": now,
            "cost": 0.0,
            "agents": {},
        }
        chat = self.chats[id] = Chat(id, known[id])
        self._show(chat)
        try:
            out = await self._say(chat, text)
        except BaseException:
            known.pop(id), self.chats.pop(id, None)
            raise
        self._save(chat)
        return out

    async def list(self, request: starlette.requests.Request, who: str) -> builtins.list[dict[str, Any]]:
        mine = [self._about(i, a, self.chats.get(i)) for i, a in self._index().items() if a["owner"] == who]
        return sorted(mine, key=lambda c: -c["updated"])

    async def show(self, request: starlette.requests.Request, who: str) -> dict[str, Any]:
        chat = await self._chat(request, who)
        return {
            **self._about(chat.id, chat.about, chat),
            "blocks": [b for b in chat.all("block") if b.get("state") != "gone"],
            "agents": chat.all("agent"),
            "questions": [q for q in chat.all("question") if not q.get("over")],
            "event": f"{chat.epoch}-{chat.n}",
        }

    async def say(self, request: starlette.requests.Request, who: str) -> dict[str, Any]:
        chat = await self._chat(request, who)
        return await self._say(chat, self.text(await self.body(request), "text"))

    async def stop(self, request: starlette.requests.Request, who: str) -> dict[str, Any]:
        await self._halt(await self._chat(request, who))
        return {}

    async def answer(self, request: starlette.requests.Request, who: str) -> dict[str, Any]:
        chat, data = await self._chat(request, who), await self.body(request)
        answer = None if data.get("answer", "") is None else self.text(data, "answer")
        if self.asks.get(data.get("id") if isinstance(data.get("id"), str) else None) is not chat:
            raise No(404, "This question is no longer open.")
        chat.seen = time.time()
        self.client.send("answer", id=data["id"], answer=answer)
        return {}

    async def events(self, request: starlette.requests.Request, who: str) -> StreamingResponse:
        chat = await self._chat(request, who)
        chat.seen = time.time()
        return StreamingResponse(
            self._events(chat, request.headers.get("last-event-id", "")),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    async def _events(self, chat: Chat, last: str) -> AsyncIterator[bytes | str]:
        """What has changed since `last`, then what changes. Items come in the order in which they were made; only the last
        one of a batch has an id, so whoever is cut off in the middle gets the batch again."""
        epoch, _, n = last.partition("-")
        seen, sent, quiet = int(n) if epoch == chat.epoch and n.isdecimal() else -1, {}, time.monotonic()
        chat.watchers += 1
        try:
            yield ": here\n\n" if seen >= 0 else f"data: {json.dumps({'type': 'reset'})}\n\n"
            while not _leaving():
                changed = chat.changed
                new = [(k, v) for k, (n, v) in chat.items.items() if n > seen]
                new.sort(key=lambda x: x[0][0] == "chat")  # that it is done comes after what it has done
                if new:
                    seen, rows = chat.n, []
                    for key, v in new:
                        rows.append(
                            json.dumps(
                                {"type": key[0], key[0]: _growth(sent.get(key), v)}, ensure_ascii=False
                            )
                        )
                        sent[key] = v
                    yield (
                        "".join(f"data: {r}\n\n" for r in rows[:-1])
                        + f"id: {chat.epoch}-{seen}\ndata: {rows[-1]}\n\n"
                    ).encode("utf-8", "replace")
                    quiet = time.monotonic()
                    await asyncio.sleep(0.05)  # many small changes go out together
                    continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), 1)
                if time.monotonic() - quiet > 15:
                    quiet = time.monotonic()
                    yield ": still here\n\n"
        finally:
            chat.watchers -= 1
            chat.seen = time.time()

    def app(self) -> Starlette:
        def api(
            f: Callable[[starlette.requests.Request, str], Awaitable[object]],
        ) -> Callable[[starlette.requests.Request], Awaitable[Response]]:
            async def run(request: starlette.requests.Request) -> Response:
                if self.loop not in (
                    None,
                    asyncio.get_running_loop(),
                ):  # its connection to the agents would hang here
                    raise RuntimeError(
                        "lane.web was used in another event loop before; in tests use `with TestClient(app) as client:`"
                    )
                try:
                    self.check(request)
                    if (
                        request.method == "OPTIONS"
                    ):  # a browser asks before a page on another host of yours may send
                        r = Response(
                            status_code=204,
                            headers={
                                "Access-Control-Allow-Methods": "GET, POST",
                                "Access-Control-Allow-Headers": "authorization, content-type, last-event-id",
                                "Access-Control-Max-Age": "600",
                            },
                        )
                    else:
                        out = await f(request, await self.who(request))
                        r = out if isinstance(out, Response) else _json(out)
                except No as e:
                    r = _json({"error": str(e), "kind": e.kind}, e.status)
                    if e.kind in ("host", "origin"):
                        log.warning("lane: %s", e)
                        return r
                r.headers["Cache-Control"] = "no-store"
                if origin := request.headers.get("origin"):
                    r.headers.update(
                        {
                            "Access-Control-Allow-Origin": origin,
                            "Access-Control-Allow-Credentials": "true",
                            "Vary": "Origin",
                        }
                    )
                return r

            return run

        async def script(request: starlette.requests.Request) -> FileResponse:
            return FileResponse(
                SCRIPT,
                media_type="text/javascript",
                headers={
                    "Cache-Control": "no-cache",
                    "Access-Control-Allow-Origin": "*",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        async def page(request: starlette.requests.Request) -> Response:
            return Response(
                PAGE,
                media_type="text/html",
                headers={
                    "Content-Security-Policy": POLICY,
                    "Cache-Control": "no-cache",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        @contextlib.asynccontextmanager
        async def life(
            app: Starlette,
        ) -> AsyncGenerator[
            None
        ]:  # not used when mounted in another app; then the agents end with the process
            yield
            await self.close()

        get, post = (
            lambda path, f, m=m: Route(path, api(f), methods=[m, "OPTIONS"]) for m in ("GET", "POST")
        )
        return Starlette(
            lifespan=life,
            routes=[
                Route("/", page),
                Route("/lane.js", script),
                get("/chats", self.list),
                post("/chats", self.begin),
                get("/chats/{id}", self.show),
                post("/chats/{id}", self.say),
                post("/chats/{id}/stop", self.stop),
                post("/chats/{id}/answer", self.answer),
                get("/chats/{id}/events", self.events),
            ],
        )


def _json(data: object, status: int = 200) -> Response:
    # ASCII: half a character of an agent is no error
    return Response(json.dumps(data), status, media_type="application/json")


def _name(host: str) -> str:
    try:
        return urlsplit(f"//{host}").hostname or ""
    except ValueError:
        return ""


def _local(name: str) -> bool:
    """A name that no other site can have: this machine, or an address in numbers."""
    with contextlib.suppress(ValueError):
        return bool(ipaddress.ip_address(name))
    return name == "localhost" or name.endswith(".localhost")


def _leaving() -> bool:
    """uvicorn waits for open connections before it ends, and these stay open: so look whether it wants to."""
    return getattr(getattr(signal.getsignal(signal.SIGINT), "__self__", None), "should_exit", False)


def _growth(old: Mapping[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Of a text that has only become longer, {"add": {field: what is new}} instead of all of it again."""
    if not old:
        return new
    grown = {
        k: new[k][len(old.get(k) or "") :]
        for k in ("md", "reasoning")
        if new.get(k) and new[k] != old.get(k) and new[k].startswith(old.get(k) or "")
    }
    rest = lambda b: {k: v for k, v in b.items() if k not in grown}
    return (
        {"id": new["id"], **({"agent": new["agent"]} if "agent" in new else {}), "add": grown}
        if grown and rest(old) == rest(new)
        else new
    )


START = """
const token = location.hash.slice(1) || sessionStorage.getItem("lane-token");
if (token) sessionStorage.setItem("lane-token", token);
history.replaceState(null, "", location.pathname);
addEventListener("hashchange", () => location.reload());  // the address with a new token was pasted into this tab
const chat = document.querySelector("lane-chat");
chat.token = token;
chat.src = ".";
"""
LOOK = ":root { color-scheme: light dark } body { margin: 0 } lane-chat { height: 100dvh }"
PAGE = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">
<title>Chat</title><link rel="icon" href="data:,"><style>{LOOK}</style>
<script type="module" src="lane.js"></script></head>
<body><lane-chat></lane-chat><script type="module">{START}</script></body></html>
"""
_sha = lambda text: f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"
POLICY = (
    f"default-src 'none'; script-src 'self' {_sha(START)}; style-src {_sha(LOOK)}; connect-src 'self'; img-src data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)


def web(cwd: Path | str, allow: Callable | None = None, **options: Any) -> Starlette:
    """An ASGI app to mount in yours, for agents that work in the folder `cwd`. Every visitor can read all that is in it.

    allow      a function (request) -> id of the visitor (text or a whole number), or None to refuse; may be async. Without it
               whoever has the token can use everything: `token`, or a new one that is printed. With the token, an app may say
               for whom it asks in the header Lane-Visitor
    names      those under which your site is reached, such as "app.example.com"; needed for all but localhost and addresses in
               numbers. Pages there may use it too, also from another port ("localhost:5173")
    cap        dollars that one chat may cost; spendingCap: all of them together, until the app is started again
    timeout    seconds that one message may take
    steps      False: visitors see what the agent says and the tables and curves it shows, not its reasoning, code, output and subagents
    sandbox    "readonly" unless you say otherwise; "closed": it may also write in the folder
    mcp        names of the servers in your mcp.json that visitors' agents may use, none unless you say
    tools, model, thinking, instructions, and settings: as in lane.open
    max_text   characters of a message, 100000
    chats_per_day        that a visitor may begin, 50
    active_per_visitor, active_total    chats that have a process at the same time, 3 and 20; one that is not at work makes room
    idle_seconds         after which the process of an unused chat ends, 600; the next message brings it back
    A function in `tools` finds the visitor's id with lane.web.visitor.get(), as text.
    """
    w = Web(cwd, allow, **options)
    if w.token and not options.get("token"):
        print(
            f"lane: whoever uses the chat for {w.root} needs this token: {w.token}\n      (or give lane.web an allow=…)",
            file=sys.stderr,
            flush=True,
        )
    return w.app()


async def serve(cwd: Path | str, host: str = "127.0.0.1", port: int = 8010, **options: Any) -> None:
    """`lane serve`: the same as a program of its own. Raises Failed or OSError if it cannot start."""
    import uvicorn

    w = Web(cwd, **options)
    with socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET) as s:
        await w.connect()  # so that it fails now if it is going to
        name = f"[{host}]" if ":" in host else host
        print(
            f"lane: http://{name}:{s.getsockname()[1]}/"
            + (f"#{w.token}" if w.token and not options.get("token") else ""),
            flush=True,
        )
        await uvicorn.Server(uvicorn.Config(w.app(), log_level="warning", timeout_graceful_shutdown=2)).serve(
            sockets=[s]
        )


class _Callable(types.ModuleType):  # so that lane.web(cwd) works, and `from lane.web import visitor` too
    def __call__(self, *args: Any, **options: Any) -> Starlette:
        return web(*args, **options)


sys.modules[__name__].__class__ = _Callable
