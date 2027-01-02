"""The Agent Client Protocol: editors drive lane."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import itertools
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

import acp
from acp import schema as sc
from pydantic import ValidationError

from lane.client import ENDED, source
from lane.core import past
from lane.core.config import LEVELS
from lane.core.conversations import Conversations
from lane.core.wire import BlockInfo, ModelInfo, Request, SessionInfo

if TYPE_CHECKING:
    from acp.connection import StreamEvent
    from acp.exceptions import RequestError

    from lane.client import Client

log = logging.getLogger(__name__)
LIMIT = 50 * 1024 * 1024  # longest protocol line
STOP_WAIT = 5  # seconds in which a stop should have come through
PICTURES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
MCP = "MCP servers: /mcp, /mcp login, logout, reconnect, enable or disable [server]"
McpServer = sc.HttpMcpServer | sc.SseMcpServer | sc.McpServerStdio  # what an editor gives for an MCP server


def problem(text: str) -> RequestError:
    """An error whose sentence the editor shows to the user."""
    return acp.RequestError(-32603, text)


async def serve(
    root: Path | str, connect: Callable[[], Awaitable[Client]], chosen: dict[str, Any] | None = None
) -> None:
    """Speak ACP on stdin/stdout until the editor closes them.

    `await connect()` gives a client connection to the supervisor: `send(op, **fields)`, and `async for message in it`.
    It is called at the first session, and again after a lost connection; whoever made it closes it.
    """
    reader, writer = await acp.stdio_streams(LIMIT)  # own copies of both pipes
    os.dup2(2, 1)  # so a stray print, here or in a child process, cannot get between the protocol messages
    with open(os.devnull) as null:
        os.dup2(null.fileno(), 0)
    agent = LaneAgent(root, connect, chosen)
    conn = acp.AgentSideConnection(agent, writer, reader, listening=False, observers=[agent.sent])
    try:
        await conn.listen()
    finally:
        await agent.close()
        await conn.close()
        writer.close()


# -- the agent --------------------------------------------------------------------------------------------------------


class Open:
    """A lane session the editor has open."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.ready = False
        # note what there is, without a word to the editor
        self.silent = False
        # what the editor already has: text by (block, field), tool calls by block id
        self.sent: dict[tuple[str, str] | str, Any] = {}
        # (kind of chunk, block) of the last text sent
        self.last: tuple[type[sc.ContentChunk], str] | None = None
        self.prompts: list[Prompt] = []
        self.notes: list[str] = []
        self.question: str | None = None
        self.error: str | None = None
        self.commands: dict[str, str] | None = None
        self.meter: tuple[int, int, float | None] | None = None
        self.config: list[sc.SessionConfigOptionSelect] | None = None


class Prompt:
    """One session/prompt request that waits for its turn to end."""

    def __init__(self, text: str, loose: bool, started: bool) -> None:
        self.done: asyncio.Future[sc.StopReason] = asyncio.get_running_loop().create_future()
        self.loose = loose  # a command or an answer: there may be no turn at all
        self.text = None if loose else text  # until lane has repeated it
        self.n: int | None = None  # the number of the request, see `heard` in docs/internals.md
        self.started = started
        self.echoed = False
        self.cancelled = False
        self.timer: asyncio.TimerHandle | None = None


class LaneAgent:
    """Translates between the client protocol of lane and ACP.

    Everything that goes to the editor passes one queue (`inbox`), so updates always come before the answer that ends a turn.
    """

    def __init__(
        self,
        root: Path | str,
        connect: Callable[[], Awaitable[Client]] | None,
        chosen: dict[str, Any] | None = None,
    ) -> None:
        # model and level of the command line, for each conversation that this editor opens
        self.chosen = chosen or {}
        self.root = Path(root).resolve()
        self.connect = connect
        self.editor: acp.Client | None = None
        self.gone = False
        self.lane: Client | None = None
        self.lock = asyncio.Lock()
        self.inbox: asyncio.Queue[Request] = asyncio.Queue()
        self.tasks: set[asyncio.Task[None]] = set()
        self.sessions: dict[str, SessionInfo] = {}
        self.talks = Conversations(self.root / ".lane/s")
        self.notes: list[
            str
        ] = []  # what lane says when one connects, such as what of the project is not used
        self.blocks: dict[str, dict[str, BlockInfo]] = {}
        self.ui: dict[str, Any] = {}
        self.asks: dict[str, Request] = {}
        self.models: list[ModelInfo] = []
        self.open: dict[str, Open] = {}
        self.asking: dict[str, asyncio.Task[None]] = {}
        # by rid, or "state" for the first picture, whose result is None
        self.waiting: dict[str, asyncio.Future[Any]] = {}
        # {conversation: its MCP servers} that the editor has open, also after lane or somebody in a terminal has ended them
        self.threads: dict[str, list[McpServer] | None] = {}
        self.begun: set[str] = set()  # conversations that run because this editor opened them
        self.n = itertools.count(1)

    def on_connect(self, editor: acp.Client) -> None:
        self.editor = editor

    def spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    async def close(self) -> None:
        self.gone = True
        for t in list(self.tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    # -- the connection to lane --------------------------------------------------------------------------------
    async def attach(self) -> None:
        """Connect to the supervisor once and wait for its first picture of everything."""
        async with self.lock:
            if self.lane is not None:
                return
            try:
                lane = await self.connect()  # ty: ignore[not-callable]
            except Exception as e:
                raise problem(f"lane could not start for {self.root}: {e}") from e
            self.lane, first = lane, asyncio.get_running_loop().create_future()
            self.waiting["state"] = first
            self.spawn(self.read(lane))
            if not any(t.get_name() == "pump" for t in self.tasks):
                self.spawn(self.pump()).set_name("pump")
            await self.send("hello", kind="acp", window=f"editor-{os.getpid()}")
            try:
                await asyncio.wait_for(first, 30)
            except TimeoutError:
                self.lane = None
                raise problem(
                    f"lane's supervisor for {self.root} does not answer; end it and try again"
                ) from None

    async def read(self, lane: Client) -> None:
        why = "it ended"
        try:
            async for m in lane:
                self.inbox.put_nowait(m)
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        self.inbox.put_nowait({"op": "lost", "why": why, "lane": lane})

    async def send(self, op: str, **fields: object) -> None:
        if self.lane is None:
            raise problem("lane is not connected; send it again")
        try:
            self.lane.send(op, **fields)
        except OSError as e:
            raise problem(f"lane's supervisor went away ({e}); send it again") from e

    async def request(self, op: str, wait: float = 30, **fields: object) -> Request:
        rid = f"acp{next(self.n)}"
        f = self.waiting[rid] = asyncio.get_running_loop().create_future()
        try:
            await self.send(op, rid=rid, **fields)
            m = await asyncio.wait_for(f, wait)
        except TimeoutError:
            raise problem(f"lane did not answer {op!r} within {wait} seconds") from None
        finally:
            self.waiting.pop(rid, None)
        if m.get("error"):
            raise problem(m["error"])
        return m

    async def pump(self) -> None:
        while True:
            m = await self.inbox.get()
            try:
                await getattr(self, "on_" + m["op"].replace(".", "_"), self.other)(m)
            except ConnectionError:
                return  # the editor is gone, serve() ends too
            except Exception as e:
                log.exception("could not pass on %r", m.get("op"))
                for o in self.open.values():
                    self.fail(
                        o,
                        f"lane acp could not pass on a message ({type(e).__name__}: {e}); please report this",
                    )

    async def other(self, m: Request) -> None:
        """Messages an editor has no use for, such as ui.do."""

    # -- what the editor asks for --------------------------------------------------------------------------------
    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: sc.ClientCapabilities | None = None,
        client_info: sc.Implementation | None = None,
        **_: object,
    ) -> acp.InitializeResponse:
        from importlib.metadata import version

        return acp.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=sc.Implementation(name="lane", title="lane", version=version("lane")),
            agent_capabilities=sc.AgentCapabilities(
                load_session=True,
                prompt_capabilities=sc.PromptCapabilities(embedded_context=True, image=True),
                mcp_capabilities=sc.McpCapabilities(http=True, sse=True),
                session_capabilities=sc.SessionCapabilities(
                    list=sc.SessionListCapabilities(),
                    resume=sc.SessionResumeCapabilities(),
                    close=sc.SessionCloseCapabilities(),
                    delete=sc.SessionDeleteCapabilities(),
                ),
            ),
        )

    async def new_session(
        self, cwd: str, mcp_servers: list[McpServer] | None = None, **_: object
    ) -> acp.NewSessionResponse:
        """A new conversation, with a name of its own, so that session/load finds it again."""
        self.check(cwd)
        await self.attach()
        name = (await self.request("new", name=time.strftime("chat-%Y%m%d-%H%M%S"), **self.chosen))["name"]
        self.begun.add(name)
        o = await self.enter(name, mcp_servers)
        return acp.NewSessionResponse(session_id=name, config_options=o.config)

    async def load_session(
        self, cwd: str, session_id: str, mcp_servers: list[McpServer] | None = None, **_: object
    ) -> acp.LoadSessionResponse:
        return acp.LoadSessionResponse(config_options=await self.back(cwd, session_id, mcp_servers))

    async def resume_session(
        self, cwd: str, session_id: str, mcp_servers: list[McpServer] | None = None, **_: object
    ) -> sc.ResumeSessionResponse:
        """As load, but the editor has the conversation already, so it is not sent again."""
        return sc.ResumeSessionResponse(
            config_options=await self.back(cwd, session_id, mcp_servers, silent=True)
        )

    async def close_session(self, session_id: str, **_: object) -> sc.CloseSessionResponse:
        """End what this editor has opened. A conversation that ran before, as in a terminal, goes on there, without what the editor had asked."""
        if o := self.open.get(session_id):
            if o.prompts:
                await self.cancel(session_id)
            if session_id in self.begun:
                await self.request("end", session=session_id)
            else:
                await self.send("open", session=session_id, open=False)
            self.leave(o)
        self.threads.pop(session_id, None)
        return sc.CloseSessionResponse()

    async def delete_session(self, session_id: str, **_: object) -> sc.DeleteSessionResponse:
        await self.attach()
        if o := self.open.get(session_id):
            self.leave(o)
        self.threads.pop(session_id, None)
        await self.request("delete", name=session_id)
        return sc.DeleteSessionResponse()

    def leave(self, o: Open) -> None:
        self.open.pop(o.name, None)
        self.begun.discard(o.name)
        for p in list(o.prompts):
            p.cancelled = True
            self.settle(o, p)

    async def back(
        self, cwd: str | Path, session_id: str, mcp_servers: list[McpServer] | None, silent: bool = False
    ) -> list[sc.SessionConfigOptionSelect] | None:
        """Open a conversation that there is. Returns its options."""
        self.check(cwd)
        await self.attach()
        kept = self.talks.path(session_id) / "messages.jsonl"
        if session_id not in self.sessions and re.fullmatch(r"[\w-]+", session_id) and kept.exists():
            await self.request("new", name=session_id, resume=True, **self.chosen)
            self.begun.add(session_id)
        if session_id not in self.sessions:
            raise problem(
                f"lane has no session {session_id!r}; there are: {', '.join(self.sessions) or 'none'}"
            )
        o = await self.enter(session_id, mcp_servers)
        o.silent = silent
        done = asyncio.get_running_loop().create_future()
        self.inbox.put_nowait({"op": "opened", "session": session_id, "done": done})
        await done
        return o.config

    async def list_sessions(self, cwd: str | None = None, **_: object) -> sc.ListSessionsResponse:
        """The open conversations, and those that editors had here before, the newest first."""
        await self.attach()
        names = [
            *self.sessions,
            *sorted(
                {
                    c["name"]
                    for f, c in self.talks.all().items()
                    if c["name"].startswith("chat-")
                    and not c["deleted"]
                    and (self.talks.there / f / "messages.jsonl").exists()
                }
                - set(self.sessions),
                reverse=True,
            ),
        ]
        return sc.ListSessionsResponse(
            sessions=[
                sc.SessionInfo(session_id=n, cwd=cwd or str(self.root), title=self.title(n))
                for n in names
                if self.here(cwd)
            ]
        )

    def kept(self, name: str) -> Iterator[BlockInfo]:
        """The blocks of a conversation on disk."""
        with contextlib.suppress(OSError):
            yield from past.read(self.talks.path(name) / "blocks.jsonl")

    def title(self, name: str) -> str:
        """The first thing that was said in a conversation."""
        said = next((b.get("text") for b in self.kept(name) if b.get("kind") == "user"), None)
        return _line(said or self.sessions.get(name, {}).get("task") or name, 80)

    def here(self, cwd: str | Path | None) -> bool:
        """The editor may have only a part of the project open."""
        return cwd is None or Path(cwd).resolve().is_relative_to(self.root)

    def check(self, cwd: str | Path) -> None:
        if not self.here(cwd):
            raise problem(
                f"this lane works in {self.root}, but the editor asked for {cwd}; open that folder, or start `lane acp` in {cwd}"
            )

    async def enter(self, name: str, mcp_servers: list[McpServer] | None) -> Open:
        old, o = self.open.get(name), Open(name)
        o.notes, self.notes = self.notes, []  # once, in the first conversation
        o.notes += (
            await self.request(
                "mcp", session=name, what="give", servers={s.name: _entry(s) for s in mcp_servers or []}
            )
        ).get("wrong") or []
        try:
            m = await self.request("models")
            self.models = [x for x in m["models"] if x.get("available", True)]
            o.notes += [str(x) for x in m.get("problems") or []]
        except acp.RequestError as e:
            o.notes.append(f"The list of models is not available: {e}")
        o.prompts = old.prompts if old else []
        o.config = self.options(name)
        self.open[name], self.threads[name] = o, mcp_servers
        await self.send("open", session=name)
        return o

    def sent(self, event: StreamEvent) -> None:
        """Watches outgoing messages: updates for a new session may only follow the answer that names it."""
        result = event.message.get("result")
        if event.direction.value == "outgoing" and isinstance(result, dict) and "sessionId" in result:
            self.inbox.put_nowait({"op": "opened", "session": result["sessionId"], "done": None})

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **_: object
    ) -> acp.SetSessionConfigOptionResponse:
        o = await self.at(session_id)
        option = next((c for c in self.options(session_id) if c.id == config_id), None)
        if option is None:
            raise problem(
                f"lane has no option {config_id!r}; there are: {', '.join(c.id for c in self.options(session_id))}"
            )
        if not value or value not in [x.value for x in option.options]:
            raise problem(f"{value!r} is not a choice for {config_id}")
        if value != option.current_value:
            await self.request("set", session=session_id, **{config_id: value})  # ty: ignore[invalid-argument-type]
        o.config = self.options(session_id)
        return acp.SetSessionConfigOptionResponse(config_options=o.config)

    def options(self, name: str) -> list[sc.SessionConfigOptionSelect]:
        """The model and how much it thinks, as choices."""
        s = self.sessions[name]
        out = [
            _select(
                "model",
                "Model",
                "model",
                s.get("model"),
                {f"{m['provider']}/{m['id']}": m.get("name") or m["id"] for m in self.models},
            )
        ]
        fit = s.get("levels") or LEVELS  # none: the model is not known
        if len(fit) > 1:
            out.append(
                _select("thinking", "Thinking", "thought_level", s.get("thinking"), {x: x for x in fit})
            )
        return out

    def commands(self, name: str) -> dict[str, str]:
        """The slash commands of a session: {name: help}."""
        return {
            "mcp": MCP,
            **{k: x for k, x in (self.ui.get(f"{name}:commands:{name}") or {}).items() if k != "mcp"},
        }

    async def at(self, name: str) -> Open:
        """What the editor has open. If it has ended meanwhile, it goes on, as after `lane` in a terminal."""
        if name not in self.threads:
            raise problem(f"session {name!r} is not open; load it first")
        if name not in self.open:
            await self.back(self.root, name, self.threads[name], silent=True)
        return self.open[name]

    async def prompt(
        self,
        session_id: str,
        prompt: list[
            sc.TextContentBlock
            | sc.ImageContentBlock
            | sc.AudioContentBlock
            | sc.ResourceContentBlock
            | sc.EmbeddedResourceContentBlock
        ],
        **_: object,
    ) -> acp.PromptResponse:
        """Hand the text to lane and wait until the agent's turn is over. What it does later, when a job or an agent of its own
        has ended, the editor sees as updates: it could not send a message while a prompt goes on."""
        o, text = await self.at(session_id), _words(prompt, lambda b: self.picture(session_id, b))
        if not text.strip():  # lane ignores it, so no turn would ever end
            raise problem("the message is empty; write something")
        name = text.strip().split()[0][1:] if text.strip().startswith("/") else None
        if name == "mcp":
            work = self.spawn(self.mcp(o, *text.split()[1:3]))
            if (
                "login" not in text.split()
            ):  # that asks something, and an editor sends no answer while a prompt goes on
                await work
            return acp.PromptResponse(stop_reason="end_turn")
        command = name in self.commands(session_id)
        p = Prompt(text, command or o.question is not None, self.sessions[session_id]["status"] == "working")
        o.prompts.append(p)
        o.error = None
        try:
            if command:
                p.n = (await self.request("command", session=session_id, line=text.strip()))["n"]
            elif o.question is not None:
                ask, o.question = o.question, None
                self.asks.pop(ask, None)
                await self.request("answer", id=ask, answer=text)
                p.n = 0
            else:
                p.n = (await self.request("user", session=session_id, text=text))["n"]
            self.judge(o)
            return acp.PromptResponse(stop_reason=await p.done)
        except asyncio.CancelledError:
            if not self.gone:
                await self.halt(session_id)
            raise
        finally:
            self.settle(o, p)

    def picture(self, name: str, b: sc.ImageContentBlock) -> str:
        """Keep a picture with the conversation. Returns how a message names it."""
        if b.mime_type not in PICTURES:
            raise problem(f"lane takes pictures as {', '.join(PICTURES.values())}, not {b.mime_type}")
        try:
            data = base64.b64decode(b.data, validate=True)
        except ValueError:
            raise problem("the picture is damaged: its data is not base64") from None
        f = (
            self.talks.path(name)
            / "images"
            / f"{hashlib.sha256(data).hexdigest()[:16]}.{PICTURES[b.mime_type]}"
        )
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(data)
        return f" @{os.path.relpath(f, self.folder(name))} "

    def folder(self, name: str) -> Path:
        """Where a session works: an agent can have a worktree of its own."""
        return Path(self.sessions[name].get("root") or self.root)

    async def mcp(self, o: Open, what: str = "text", name: str | None = None) -> None:
        """/mcp, whose results are text here."""
        try:
            text = (
                await self.request(
                    "mcp", 330, session=o.name, what="text" if what == "list" else what, name=name
                )
            ).get("result")
        except acp.RequestError as e:
            text = str(e)
        await self.tell(o, text or "")

    async def cancel(self, session_id: str, **_: object) -> None:
        if not (o := self.open.get(session_id)):  # nothing of it runs
            return
        for p in o.prompts:
            p.cancelled = True
            self.later(STOP_WAIT, o, p)
        await self.halt(session_id)
        o.question = None
        for ask in [a["id"] for a in self.asks.values() if self.asks_in(a) is o]:
            self.asks.pop(ask, None)
            if ask in self.asking:
                self.asking[ask].cancel()
            await self.send("answer", id=ask, answer=None)

    async def halt(self, name: str) -> None:
        await self.send("unqueue", session=name)  # what it has not read yet would start its next turn
        await self.send("stop", session=name)

    # -- the end of a turn ------------------------------------------------------------------------------------------
    def later(self, seconds: float, o: Open, p: Prompt) -> None:
        """End the prompt after a while, unless something else happens first."""
        if p.timer:
            p.timer.cancel()
        p.timer = asyncio.get_running_loop().call_later(
            seconds, self.inbox.put_nowait, {"op": "timeup", "open": o, "prompt": p}
        )

    async def on_timeup(self, m: Request) -> None:
        o, p = m["open"], m["prompt"]
        if (
            p in o.prompts
            and p.cancelled
            and self.sessions.get(o.name, {}).get("status") in ("working", "frozen")
        ):
            await self.tell(o, "lane was told to stop but is still busy.")
        self.settle(o, p)

    def settle(self, o: Open, p: Prompt, error: str | None = None) -> None:
        if p.timer:
            p.timer.cancel()
        if p in o.prompts:
            o.prompts.remove(p)
        if p.done.done():
            return
        if error and not p.cancelled:
            p.done.set_exception(problem(error))
            p.done.exception()  # prompt() may have ended already, with an error of its own
        else:
            p.done.set_result("cancelled" if p.cancelled else "end_turn")

    def fail(self, o: Open, text: str) -> None:
        for p in list(o.prompts):
            self.settle(o, p, text)

    def judge(self, o: Open) -> None:
        """Which prompts are over?"""
        s = self.sessions[o.name]
        for p in list(o.prompts):
            p.started = p.started or s["status"] == "working"
            if p.n is None or s["heard"] < p.n or s["status"] in ("waiting", "starting", "working", "frozen"):
                continue
            if (s["status"] == "failed" or "error" in s) and not (p.loose and not p.started):
                self.settle(o, p, o.error or f"the session {o.name} failed; send a message to go on")
            else:
                p.cancelled = p.cancelled or p.started and s["status"] in ("stopped", "paused")
                self.settle(o, p, None if p.started else o.error)

    # -- messages from lane -------------------------------------------------------------------------------------------
    async def on_state(self, m: Request) -> None:
        self.sessions = {s["name"]: s for s in m["sessions"]}
        self.blocks = {n: {b["id"]: b for b in bs} for n, bs in (m.get("blocks") or {}).items()}
        self.ui, self.asks = dict(m.get("ui") or {}), {a["id"]: a for a in m.get("asks") or []}
        self.notes = [str(x) for x in m.get("notes") or []]
        first = self.waiting.pop("state", None)
        if first and not first.done():
            first.set_result(None)

    async def on_lost(self, m: Request) -> None:
        if m["lane"] is not self.lane:
            return
        self.lane, text = None, f"lane's supervisor went away ({m['why']}); your next message starts it again"
        for f in self.waiting.values():
            if not f.done():
                f.set_exception(problem(text))
        for o in self.open.values():
            self.fail(o, text)
        self.open.clear(), self.begun.clear()
        for t in self.asking.values():  # the next supervisor may give the same id to another question
            t.cancel()
        self.asking.clear()

    async def on_ending(self, m: Request) -> None:
        for o in self.open.values():
            self.fail(o, f"{ENDED}; your next message starts it again")

    async def on_answer(self, m: Request) -> None:
        f = self.waiting.get(m.get("rid"))
        if f and not f.done():
            f.set_result(m)

    async def on_opened(self, m: Request) -> None:
        """The editor knows the session now: show what it does not have yet, then what waits."""
        o = self.open.get(m["session"])
        try:
            if o and not o.ready:
                o.ready = True
                for b in list(self.blocks.get(o.name, {}).values()):
                    await self.show(o, b)
                o.silent, o.last = False, None
                await self.extras(o)
                for text in o.notes:
                    await self.tell(o, text)
                for a in list(self.asks.values()):
                    await self.put(a)
        except Exception as e:
            if m["done"] and not m["done"].done():
                m["done"].set_exception(
                    problem(
                        f"lane acp could not show the session {m['session']} ({type(e).__name__}: {e}); please report this"
                    )
                )
            raise
        if m["done"] and not m["done"].done():
            m["done"].set_result(None)

    async def on_session(self, m: Request) -> None:
        s = m["session"]
        self.sessions[s["name"]] = s
        o = self.open.get(s["name"])
        if o and o.ready:
            await self.extras(o)
            self.judge(o)

    async def on_gone(self, m: Request) -> None:
        self.sessions.pop(m["name"], None), self.blocks.pop(m["name"], None)
        self.begun.discard(m["name"])
        o = self.open.pop(m["name"], None)
        if o:
            self.fail(o, f"the session {m['name']} was closed")

    async def on_ui_set(self, m: Request) -> None:
        self.ui[f"{m['session']}:{m['name']}"] = m["value"]
        for o in self.open.values():
            if o.ready:
                await self.extras(o)

    async def on_notify(self, m: Request) -> None:
        o = self.owner(m.get("session"))
        if o:
            await self.tell(
                o, "\n\n".join(x for x in (f"**{m['title']}**" if m.get("title") else "", m["text"]) if x)
            )

    async def on_delta(self, m: Request) -> None:
        o = self.open.get(m["session"])
        if o and o.ready:
            if m.get("reset"):  # the model starts over, as the note before has said
                o.sent.pop((m["block"], "text"), None), o.sent.pop((m["block"], "reasoning"), None)
            if m.get("note"):  # why nothing comes
                await self.tell(
                    o, m["note"] + (f" in {m['again'] - time.time():.0f} s." if m.get("again") else "")
                )
            for field, kind in (("reasoning", sc.AgentThoughtChunk), ("text", sc.AgentMessageChunk)):
                if m.get(field):
                    key = (m["block"], field)
                    o.sent[key] = o.sent.get(key, "") + m[field]
                    await self.chunk(o, kind, m["block"], m[field])

    async def on_blocks(self, m: Request) -> None:
        self.blocks[m["session"]] = {b["id"]: b for b in m["blocks"]}

    async def on_block(self, m: Request) -> None:
        mine, b = self.blocks.setdefault(m["session"], {}), m["block"]
        mine[b["id"]] = b
        if b.get("state") == "gone":
            del mine[b["id"]]
        o = self.open.get(m["session"])
        if not o or not o.ready:
            return
        if b["kind"] == "user" and (b["id"], "text") not in o.sent:
            p = next((p for p in o.prompts if p.text and p.text == b.get("text")), None)
            if p:  # the editor shows this message already
                o.sent[b["id"], "text"], p.text = p.text, None
            p = p or next(
                (p for p in o.prompts if not p.echoed and not p.loose), None
            )  # a hook may have changed its words
            if p:
                p.echoed = True
        failed = (
            b["kind"] == "notice"
            and str(b.get("text")).startswith("turn failed: ")
            and any(not p.cancelled for p in o.prompts)
        )
        if not failed:  # else it is the error with which the prompt ends
            await self.show(o, b)
        if b["kind"] == "notice" and "pane" not in b and b.get("level") == "error":
            o.error = b.get("text")

    # -- questions -------------------------------------------------------------------------------------------------------
    def owner(self, name: str | None) -> Open | None:
        """The open session a message belongs to: the session itself or the nearest one above it. What belongs to a conversation that is
        not open here is left to others; what belongs to none, such as a question about an MCP server, goes to the first one."""
        if name is None:
            return next((o for o in self.open.values() if o.ready), None)
        while name and not (name in self.open and self.open[name].ready):
            name = self.sessions.get(name, {}).get("parent")
        return self.open.get(name)

    def asks_in(self, ask: Request) -> Open | None:
        """The open session in which a question is asked: that of an agent that it is from, or may be from."""
        return next((o for name in ask.get("maybe") or [ask.get("session")] if (o := self.owner(name))), None)

    async def on_ask(self, m: Request) -> None:
        if (old := self.asks.get(m["id"])) and old["question"] != m[
            "question"
        ]:  # another client has answered this field of a form
            await self.on_asked(m)
        self.asks[m["id"]] = m
        await self.put(m)

    async def on_asked(self, m: Request) -> None:
        self.asks.pop(m["id"], None)
        if m["id"] in self.asking:
            self.asking[m["id"]].cancel()  # answered in another client
        for o in self.open.values():
            if o.question == m["id"]:
                o.question = None
        for a in list(self.asks.values()):  # one that had to wait
            await self.put(a)

    async def put(self, ask: Request) -> None:
        """Show a question. Choices become a permission request; ACP has nothing stable for free text, so that ends the turn."""
        o = self.asks_in(ask)
        if o is None or ask["id"] in self.asking or o.question == ask["id"]:
            return
        whose = " or ".join(ask.get("maybe") or [ask.get("session") or o.name])
        text = ask["question"] if whose == o.name else f"{whose}: {ask['question']}"
        if ask.get("options"):
            self.asking[ask["id"]] = self.spawn(self.permit(o, ask, text))
            return
        if o.question is not None:
            return  # one after the other: a message can answer only one
        o.question = ask["id"]
        await self.tell(o, f"{text}\n\n*Your next message is the answer.*")
        for p in list(o.prompts):
            self.settle(o, p)

    async def permit(self, o: Open, ask: Request, text: str) -> None:
        choices = {str(i): x for i, x in enumerate(ask["options"])}
        answer = None
        try:
            r = await self.editor.request_permission(
                session_id=o.name,
                tool_call=sc.ToolCallUpdate(
                    tool_call_id=f"ask-{ask['id']}",
                    title=_line(text),
                    kind="other",
                    status="pending",
                    content=[_text(text)],
                ),
                options=[
                    sc.PermissionOption(option_id=i, name=x, kind=_kind_of_choice(x))
                    for i, x in choices.items()
                ],
            )
            if r.outcome.outcome == "selected":
                answer = choices.get(r.outcome.option_id)
        except ConnectionError:
            return  # the editor left; the question stays open for other clients
        except (acp.RequestError, ValidationError) as e:
            await self.tell(
                o, f"The editor could not ask “{_line(text)}” ({_line(str(e))}); it counts as not answered."
            )
        finally:
            if self.asking.get(ask["id"]) is asyncio.current_task():
                del self.asking[ask["id"]]
        self.asks.pop(ask["id"], None)
        await self.send("answer", id=ask["id"], answer=answer)

    # -- what the editor sees -----------------------------------------------------------------------------------------------
    async def update(self, o: Open, update: sc.BaseModel) -> None:
        if not o.silent:
            await self.editor.session_update(session_id=o.name, update=update)  # ty: ignore[invalid-argument-type]

    async def chunk(self, o: Open, kind: type[sc.ContentChunk], bid: str, text: str) -> None:
        """Text of a block. Editors join neighbouring chunks, so another block starts a new paragraph."""
        if o.last and o.last[0] is kind and o.last[1] != bid:
            text = "\n\n" + text
        o.last = (kind, bid)
        await self.update(o, kind(content=sc.TextContentBlock(text=text), message_id=bid))

    async def tell(self, o: Open, text: str) -> None:
        await self.chunk(o, sc.AgentMessageChunk, f"acp-{next(self.n)}", text)

    async def write(
        self, o: Open, kind: type[sc.ContentChunk], bid: str, field: str, full: str | None
    ) -> None:
        """Bring the text of a block up to date. Sent text cannot be taken back: a change is sent again from its line on."""
        old = o.sent.get((bid, field), "")
        if not full or full == old:
            return
        o.sent[bid, field] = full
        if full.startswith(old):
            await self.chunk(o, kind, bid, full[len(old) :])
        else:
            same = len(os.path.commonprefix([old, full]))
            await self.chunk(o, kind, bid, "\n\n" + full[full.rfind("\n", 0, same) + 1 :])

    async def extras(self, o: Open) -> None:
        """Slash commands, choices and the context meter, when they changed."""
        commands = self.commands(o.name)
        if commands != (o.commands or {}):
            o.commands = dict(commands)
            hint = sc.UnstructuredCommandInput(hint="arguments")
            await self.update(
                o,
                sc.AvailableCommandsUpdate(
                    available_commands=[
                        sc.AvailableCommand(name=n, description=h or n, input=hint)
                        for n, h in commands.items()
                    ]
                ),
            )
        config = self.options(o.name)
        if config != o.config:
            o.config = config
            await self.update(o, sc.ConfigOptionUpdate(config_options=config))
        s = self.sessions[o.name]
        cost = (s.get("usage") or {}).get("cost")
        cost = cost if cost is None else cost + s["earlier"]["cost"]
        meter = (s.get("context") or 0, s.get("window") or 0, cost)
        if meter[1] and meter != o.meter:
            o.meter = meter
            await self.update(
                o,
                sc.UsageUpdate(
                    used=meter[0],
                    size=meter[1],
                    cost=None if cost is None else sc.Cost(amount=cost, currency="USD"),
                ),
            )

    async def show(self, o: Open, b: BlockInfo) -> None:
        kind, bid = b["kind"], b["id"]
        if "pane" in b:  # a tool call, as its content can be replaced
            await self.tool(
                o,
                bid,
                title=b["pane"],
                kind="other",
                status="completed",
                content=[_text(text)] if (text := _markdown(b)) else [],
            )
        elif kind == "user":
            await self.write(o, sc.UserMessageChunk, bid, "text", b.get("text"))
        elif kind == "text":
            await self.write(o, sc.AgentThoughtChunk, bid, "reasoning", b.get("reasoning"))
            await self.write(o, sc.AgentMessageChunk, bid, "text", b.get("md"))
        elif kind == "event":  # what the agent was told meanwhile
            await self.write(o, sc.AgentThoughtChunk, bid, "text", b.get("text"))
        elif kind == "tool":
            state = {"running": "in_progress", "failed": "failed"}.get(b.get("state"), "completed")
            await self.tool(
                o,
                bid,
                title=_title(b),
                kind=_kind(b),
                status=state,
                raw_input=b.get("args"),
                content=_content(b),
            )
        elif kind == "diff" and (parts := _hunks(b.get("diff") or "")):
            root = self.folder(o.name)
            await self.tool(
                o,
                bid,
                title=b.get("title") or "edited files",
                kind="edit",
                status="completed",
                content=[
                    sc.FileEditToolCallContent(path=str(root / f), old_text=old, new_text=new)
                    for f, _, old, new in parts
                ],
                locations=[sc.ToolCallLocation(path=str(root / f), line=line) for f, line, _, _ in parts],
            )
        else:
            await self.write(o, sc.AgentMessageChunk, bid, "text", _markdown(b))

    async def tool(self, o: Open, bid: str, **fields: Any) -> None:
        new = bid not in o.sent
        if o.sent.get(bid) != fields:
            o.sent[bid] = fields
            if new:  # a change of one that is there stands where that is, and not between two texts
                o.last = None
            await self.update(
                o, (sc.ToolCallStart if new else sc.ToolCallProgress)(tool_call_id=bid, **fields)
            )


def _select(
    id: str, name: str, category: str, current: str | None, choices: dict[str, str]
) -> sc.SessionConfigOptionSelect:
    current = current or ""
    if current not in choices:
        choices = {current: current or "(not chosen)", **choices}
    options = [sc.SessionConfigSelectOption(value=v, name=n) for v, n in choices.items()]
    return sc.SessionConfigOptionSelect(
        id=id, name=name, category=category, current_value=current, options=options
    )


def _entry(s: McpServer) -> dict[str, str | list[str] | dict[str, str]]:
    """An MCP server from the editor, as an entry of mcp.json."""
    pairs = lambda rows: {x.name: x.value for x in rows or []}
    if isinstance(s, sc.McpServerStdio):
        out = {"command": s.command, "args": s.args, "env": pairs(s.env)}
    else:
        out = {"type": s.type, "url": s.url, "headers": pairs(s.headers)}
    return {k: v for k, v in out.items() if v}


def _words(
    blocks: Iterable[
        sc.TextContentBlock
        | sc.ImageContentBlock
        | sc.AudioContentBlock
        | sc.ResourceContentBlock
        | sc.EmbeddedResourceContentBlock
    ],
    picture: Callable[[sc.ImageContentBlock], str],
) -> str:
    """A prompt as text: files are named by path, attached text is quoted, and a picture is a file, too."""
    out: list[str] = []
    for b in blocks:
        if b.type == "text":
            out.append(b.text)
        elif b.type == "resource_link":
            out.append(_path(b.uri))
        elif b.type == "resource" and hasattr(b.resource, "text"):
            out.append(f"\n{_path(b.resource.uri)}:\n{_fence(b.resource.text)}\n")
        elif b.type == "image":
            out.append(picture(b))
        else:
            raise problem(
                f"lane takes text, pictures and files here, not {b.type}; save it to a file and name the file"
            )
    return "".join(out)


def _path(uri: str) -> str:
    u = urlparse(uri)
    return unquote(u.path) + (f"#{u.fragment}" if u.fragment else "") if u.scheme == "file" else uri


def _line(text: str, limit: int = 120) -> str:
    """The first line that says something, shortened."""
    lines = [x.strip() for x in text.splitlines() if x.strip()] or [""]
    return lines[0][:limit] + (" …" if len(lines) > 1 or len(lines[0]) > limit else "")


def _fence(text: str, lang: str = "") -> str:
    ticks = "`" * max([3, *(len(x) + 1 for x in re.findall(r"`+", text))])
    return f"{ticks}{lang}\n{text.rstrip(chr(10))}\n{ticks}"


def _text(text: str) -> sc.ContentToolCallContent:
    return sc.ContentToolCallContent(content=sc.TextContentBlock(text=text))


def _title(b: BlockInfo) -> str:
    if b.get("title"):
        return b["title"]
    code = source(b)[1]
    return (
        _line(code)
        if code
        else _line(f"{b.get('tool')} {json.dumps(b.get('args') or {}, ensure_ascii=False)}")
    )


def _kind(b: BlockInfo) -> str:
    name = (b.get("tool") or "").lower()
    if name in ("python", "bash"):
        return "execute"
    return next(
        (k for k in ("read", "edit", "delete", "move", "search", "fetch", "think", "execute") if k in name),
        "other",
    )


def _kind_of_choice(text: str) -> sc.PermissionOptionKind:
    """How an editor draws a choice; what it means is decided by lane alone."""
    word = (re.findall(r"\w+", text.lower()) or [""])[0]
    if word in ("no", "not", "never", "deny", "reject", "cancel", "stop", "skip", "don", "dont"):
        return "reject_once"
    return "allow_always" if word == "always" else "allow_once"


def _content(b: BlockInfo) -> list[sc.ContentToolCallContent]:
    if b.get("md"):
        return [_text(b["md"])]
    (lang, code), out = source(b), (b.get("output") or "").strip("\n")
    parts = [_fence(code.strip("\n"), lang)] if "\n" in code.strip("\n") else []
    return [_text(x) for x in parts + ([_fence(out)] if out else [])]


def _markdown(b: BlockInfo) -> str:
    """say, file, notice, a diff without hunks, and kinds that plugins made up."""
    title = f"**{b['title']}**\n\n" if b.get("title") else ""
    if b.get("md"):
        return title + b["md"]
    if b["kind"] == "file":
        return (title or f"**{b.get('path')}:{b.get('line')}**\n\n") + _fence(
            b.get("code") or "", Path(b.get("path") or "").suffix[1:]
        )
    if b["kind"] == "diff":
        return title + _fence(b.get("diff") or "", "diff")
    return title + ("Error: " if b.get("level") == "error" else "") + (b.get("text") or "")


def _hunks(diff: str) -> list[tuple[str, int, str | None, str]]:
    """[(path, line, old text or None, new text)] of a unified diff, one per hunk."""
    out: list[tuple[str, int, list[str], list[str]]] = []
    old_name, name, a, b = "", "", 0, 0
    for x in diff.split("\n"):
        if a > 0 or b > 0:
            if x[:1] != "+" and x[:1] != "\\":
                out[-1][2].append(x[1:])
                a -= 1
            if x[:1] != "-" and x[:1] != "\\":
                out[-1][3].append(x[1:])
                b -= 1
        elif x.startswith("--- "):
            old_name = x[4:].split("\t")[0]
        elif x.startswith("+++ "):
            name = x[4:].split("\t")[0]
            if (
                old_name.startswith("a/")
                and name == "/dev/null"
                or name.startswith("b/")
                and old_name in ("/dev/null", "a/" + name[2:])
            ):
                old_name, name = re.sub("^a/", "", old_name), re.sub("^b/", "", name)
        elif m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", x):
            a, b = (int(n) if n else 1 for n in (m[1], m[3]))
            out.append((old_name if name == "/dev/null" else name, max(1, int(m[2])), [], []))
    join = lambda lines: "".join(x + "\n" for x in lines)
    return [(f, line, join(old) if old else None, join(new)) for f, line, old, new in out]
