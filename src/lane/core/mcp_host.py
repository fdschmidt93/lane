"""The connections to MCP servers, shared by all agents. Which servers there are: mcp_config.py.

One task owns a connection from beginning to end, because the SDK's cancel scopes must be entered and left in the same task.
Everybody else only waits for it and sends requests. Problems are McpProblem, whose text tells the user what to do next.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import sys
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Generator,
    Mapping,
    Sequence,
)
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import parse_qsl, urlsplit

import anyio
import httpx2
import mcp_types as types
from jsonschema import Draft202012Validator, FormatChecker
from mcp.client.client import Client
from mcp.client.oauth import (
    AuthorizationRequiredError,
    AuthorizationServerMetadata,
    Discovery,
    OAuthApp,
    OAuthError,
    OAuthSteps,
    OAuthUnavailableError,
    RegisteredClient,
    ServerSettings,
    authorize_in_browser,
)
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import SubscriptionLost
from mcp.shared.exceptions import ConnectionClosedError, MCPError, RequestTimeoutError, SessionNotFoundError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError

from lane.providers.common import ProviderError
from lane.providers.registry import resolve

from . import config, mcp_config
from .config import PASSWORD, SECRET
from .mcp_config import STATELESS, Server, caller
from .version import number

if TYPE_CHECKING:
    import builtins

    import anyio.streams.memory
    import mcp
    import mcp.client
    import mcp.client.oauth
    import mcp.server.streamable_http
    import mcp.shared.message
    import pydantic_core
    from mcp_types import (
        ElicitRequestFormParams,
        ElicitRequestURLParams,
        ElicitResult,
        GetPromptResult,
        ListRootsResult,
        LoggingMessageNotificationParams,
        Prompt,
    )

    from lane.core.supervisor import Session

# all of a definition in .mcp.json, as in Claude Code
BRACES = re.compile(r"()\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}()", re.A)
# in the values of env and headers of mcp.json, as in pi
VALUE = re.compile(r"\$([$!])|\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}|\$([A-Za-z_]\w*)", re.A)
LOG_LIMIT = 5 * 2**20  # bytes of mcp.log
# of a field of a form, in words
LIMITS = {
    "minimum": "at least {}",
    "exclusiveMinimum": "more than {}",
    "maximum": "at most {}",
    "exclusiveMaximum": "less than {}",
    "multipleOf": "a multiple of {}",
    "minLength": "at least {} characters",
    "maxLength": "at most {} characters",
    "pattern": "like {}",
    "format": "{}",
}
TELL = 5  # seconds until you hear which servers have failed so far
RESOURCES: list[dict[str, Any]] = [  # tools that lane adds to a server that has something to read
    {
        "name": "list_resources",
        "description": "What this server has to read, and templates for more addresses.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_resource",
        "description": "Read one of them.",
        "inputSchema": {"type": "object", "properties": {"uri": {"type": "string"}}, "required": ["uri"]},
    },
]


class McpProblem(Exception):
    """Something the user has to know; the text says what to do."""


# -- values from the environment and from commands ---------------------------------------------------------------


def each(x: Any, do: Callable[[str], object]) -> Any:
    """A definition with do(text) in place of every text in it."""
    return (
        {k: each(v, do) for k, v in x.items()}
        if isinstance(x, dict)
        else [each(v, do) for v in x]
        if isinstance(x, list)
        else do(x)
        if isinstance(x, str)
        else x
    )


def values(server: Server) -> tuple[list[str], re.Pattern[str]]:
    """The texts of a definition that lane fills in, and the pattern for their variables."""
    c = server.config
    if server.scope == "editor":  # its values are meant as they are
        return [], VALUE
    if server.shared:
        found = []
        # one by one, as they are filled in: in the JSON text a variable could seem to reach over several
        each(server.wire, found.append)
        return found, BRACES
    return [
        *c.get("env", {}).values(),
        *c.get("headers", {}).values(),
        *filter(None, [c.get("oauth", {}).get("clientSecret")]),
    ], VALUE


def reads(server: Server) -> list[str]:
    """What a definition takes from your environment: names of variables, and commands."""
    found, pattern = values(server)
    names = {m[2] or m[4] for v in found if server.shared or v[:1] != "!" for m in pattern.finditer(v)} - {
        "",
        None,
    }
    return sorted(names) + [f"the output of `{v[1:]}`" for v in found if v[:1] == "!" and not server.shared]


def fill(text: str, what: str, used: set[str], pattern: re.Pattern[str] = VALUE) -> str:
    """The text with its variables, or the output of "!command". What was filled in is added to `used`."""
    if text[:1] == "!" and pattern is VALUE:
        try:
            used.add(out := resolve(text, what))
        except ProviderError as e:
            raise McpProblem(str(e)) from None
        return out

    def piece(m: re.Match[str]) -> str:
        name = m[2] or m[4]
        if not name:
            return m[1]
        if found := os.environ.get(name):
            if not (
                os.path.isabs(found) and os.path.exists(found)
            ):  # a place such as $HOME is no secret, and errors name files
                used.add(found)
            return found
        if m[3] is None and not (pattern is BRACES and name in os.environ):
            raise McpProblem(f"{what} needs the environment variable {name}, which is not set")
        return m[3] or ""

    return pattern.sub(piece, text)


def expand(server: Server, used: set[str]) -> dict[str, Any]:
    """The definition as it is used. A "!command" may take a while, so this runs in a thread."""
    if server.scope == "editor":
        # nobody is to read them in an error
        used |= {v for k in ("env", "headers") for v in server.config.get(k, {}).values()}
        return server.wire
    if server.shared:
        return mcp_config.check(server.name, each(server.wire, lambda x: fill(x, "it", used, BRACES)))
    spec = dict(server.wire)
    for k, one in (("env", "env"), ("headers", "header")):
        if k in spec:
            spec[k] = {name: fill(v, f'its {one} "{name}"', used) for name, v in spec[k].items()}
    return spec


def without(text: str, secrets: set[str]) -> str:
    """The text without the keys that a server was given."""
    for s in sorted(secrets, key=len, reverse=True):
        if len(s) >= 6:
            text = text.replace(s, "[…]")
    return text


def home(text: str) -> str:
    """~ and ~/… are your home folder; ~other is not known."""
    return os.path.expanduser(text) if text == "~" or text.startswith("~/") else text


# -- signing in --------------------------------------------------------------------------------------------------


class TokenFile:
    """The SDK's OAuthStore in one JSON file per server: tokens, client registration, logins under way."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> dict[str, tuple[str, float | None]]:
        try:
            rows = config.read_json(self.path)
        except ValueError:
            raise OAuthError(f"{self.path} is damaged. Delete it and log in again") from None
        return {k: (v, until) for k, (v, until) in rows.items() if until is None or until > time.time()}

    def tokens(self) -> dict[str, tuple[str, float | None]] | None:
        with contextlib.suppress(OAuthError):
            return {k: v for k, v in self.read().items() if "/tokens/" in k}

    async def get(self, key: mcp.client.oauth.StoreKey, /) -> str | None:
        return self.read().get(str(key), (None, None))[0]

    async def compare_and_set(
        self, key: mcp.client.oauth.StoreKey, expected: str | None, value: str | None, ttl: int | None, /
    ) -> bool:
        same = False

        def change(text: str) -> str:
            nonlocal same
            rows = self.read()
            if same := rows.get(str(key), (None, None))[0] == expected:
                rows.pop(str(key), None)
                if value is not None:
                    rows[str(key)] = (value, None if ttl is None else time.time() + ttl)
            return json.dumps(rows, indent=2)

        config.rewrite(self.path, change, 0o600)  # other lanes use the same files
        return same


class Steps(OAuthSteps):
    """What "oauth" in mcp.json says, where the SDK would look elsewhere."""

    def __init__(self, server: Server, secrets: set[str]) -> None:
        self.server, self.oauth, self.secrets = server, server.config.get("oauth", {}), secrets
        if server.shared:
            self.oauth = {
                k: fill(v, f"its oauth.{k}", set(), BRACES)
                if isinstance(v, str) and k != "clientSecret"
                else v
                for k, v in self.oauth.items()
            }

    async def discover(self, ctx: mcp.client.oauth.StepContext, /) -> Discovery:
        if not (url := self.oauth.get("authServerMetadataUrl")):
            return await super().discover(ctx)
        async with httpx2.AsyncClient(timeout=30, follow_redirects=True) as c:
            try:
                r = (await c.get(url)).raise_for_status()
                found = AuthorizationServerMetadata.model_validate(r.json())
            except (httpx2.HTTPError, ValueError) as e:
                raise OAuthError(f"cannot use the authServerMetadataUrl {url}: {type(e).__name__}") from None
        return Discovery(
            authorization_server=found,
            resource=ctx.server_url,
            scopes=ctx.challenge.scopes if ctx.challenge else (),
        )

    async def get_client(
        self, ctx: mcp.client.oauth.StepContext, discovery: Discovery, scopes: Sequence[str], /
    ) -> RegisteredClient:
        if not (id := self.oauth.get("clientId")):
            return await super().get_client(ctx, discovery, scopes)
        secret = self.oauth.get("clientSecret")
        secret = secret and await asyncio.to_thread(
            fill, secret, "its oauth.clientSecret", self.secrets, BRACES if self.server.shared else VALUE
        )
        return RegisteredClient(
            issuer=discovery.authorization_server.issuer, client_id=id, client_secret=secret or None
        )

    def settings(self) -> ServerSettings:
        o = self.oauth
        more: dict[str, Any] = {}
        if (
            url := o.get("callbackUrl")
            or ("callbackPort" in o or "clientId" in o)
            and "http://127.0.0.1/callback"
        ):
            parts = urlsplit(url)
            more = {
                "redirect_uri": parts._replace(
                    netloc=parts.netloc if parts.port else f"{parts.netloc}:{o.get('callbackPort', 0)}"
                ).geturl(),
                "allow_fixed_redirect_uri": True,
            }
        return ServerSettings(
            scopes=o["scope"].split() if o.get("scope") else None, client_registration="dynamic", **more
        )


class ProviderKey(httpx2.Auth):
    """Sends the key of a model provider, which is looked up each time, so that a new one counts at once."""

    def __init__(self, key: Callable[[], str | None]) -> None:
        self.key = key

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        if key := await asyncio.to_thread(self.key):
            request.headers["Authorization"] = f"Bearer {key}"
        yield request


# -- one connection ------------------------------------------------------------------------------------------


class Watched:
    """The receiving end of a transport; sets `gone` when the server goes away."""

    def __init__(
        self,
        stream: anyio.streams.memory.MemoryObjectReceiveStream
        | mcp.server.streamable_http.ContextReceiveStream,
        gone: asyncio.Event,
    ) -> None:
        self.stream, self.gone = stream, gone

    def __getattr__(self, k: str) -> Any:
        return getattr(self.stream, k)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stream.aclose()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> mcp.shared.message.SessionMessage | pydantic_core.ValidationError:
        try:
            return await self.stream.__anext__()
        except (StopAsyncIteration, anyio.ClosedResourceError):
            self.gone.set()
            raise


class SseClient(httpx2.AsyncClient):
    """The SDK's old SSE transport never answers a call whose POST failed. This is the error that it does pass on to the caller."""

    async def send(self, request: httpx2.Request, **kw: Any) -> httpx2.Response:
        if request.method != "POST":
            return await super().send(request, **kw)
        try:
            response = await super().send(request, **kw)
            problem = f"HTTP {response.status_code}" if response.status_code >= 400 else None
        except httpx2.RequestError as e:
            problem = type(e).__name__
        if problem:
            raise OAuthUnavailableError(
                f"sending the request failed ({problem}). It may have been carried out; try again"
            )
        return response


def find(e: BaseException | None, kind: type | tuple[type, ...]) -> Any:
    """The first error of a kind among a group's members and causes."""
    todo, seen = [e], set()
    while todo:
        x = todo.pop(0)
        if x is None or id(x) in seen:
            continue
        if isinstance(x, kind):
            return x
        seen.add(id(x))
        todo += [*getattr(x, "exceptions", ()), x.__cause__, x.__context__]
    return None


class Form:
    """What a server asks the user. Old servers do not say for which call: it is one of those that ran when it came, and when they have ended nobody waits for it."""

    def __init__(self, calls: dict[object, Session | None]) -> None:
        self.calls, self.scope, self.over = calls, anyio.CancelScope(), False  # calls: {call: its agent}
        self.changed = lambda: None  # who shows it hears here that calls have ended, or the form

    def ended(self, call: object) -> None:
        if self.calls.pop(call, self) is not self:
            self.changed() if self.calls else self.scope.cancel()


class Connection:
    """One run of one server. When it is over, the next use makes a new one."""

    def __init__(self, host: McpHost, server: Server) -> None:
        self.host, self.server, self.name, self.file = host, server, server.name, server.file
        self.state = "connecting"
        self.error: str | None = None
        self.client: Client | None = None
        self.tools: builtins.list[dict[str, Any]] = []
        self.prompts: builtins.list[Prompt] = []
        self.fresh = False
        self.listing = asyncio.Lock()
        self.secrets: set[str] = set()
        self.words: collections.deque[str] = collections.deque(maxlen=40)
        self.code: int | None = None  # the HTTP status of the last answer that was an error
        self.pid: int | None = None
        self.instructions = ""
        self.gone, self.scope, self.closing = asyncio.Event(), anyio.CancelScope(), False
        # {request: the agent it runs for}; questions to the user; the server does not know us any more
        self.users: dict[object, Session | None] = {}
        self.forms: set[Form] = set()
        self.lost = False
        self.timeout = server.timeout
        self.clocks: set[anyio.CancelScope] = set()
        # the file with its sign-in, and what that held when the server wanted a new one
        self.store: TokenFile | None = None
        self.had: dict[str, tuple[str, float | None]] | None = None
        self.ready = asyncio.get_running_loop().create_future()  # None, or the text of a problem
        self.task = asyncio.create_task(self.run(), name=f"mcp {self.name}")

    @property
    def over(self) -> bool:
        return self.closing or self.lost or self.ready.done() and self.gone.is_set()

    def stop(self, state: str = "disconnected") -> None:
        self.state, self.closing, self.had = state, True, self.store and self.store.tokens()  # ty: ignore[invalid-assignment]
        self.gone.set()
        self.scope.cancel()

    @contextlib.contextmanager
    def used(self) -> Generator[None]:
        """Forms hear that a request has ended, and nobody needs a lost connection after the last one."""
        self.users[call := object()] = caller.get()
        try:
            yield
        finally:
            del self.users[call]
            for form in list(self.forms):
                form.ended(call)
            if self.lost and not self.users:
                self.stop()

    @contextlib.contextmanager
    def patient(self) -> Generator[None]:
        """Ends a request when the server has been silent for its `timeout`. Progress counts, and so does the time that a form is open."""
        with anyio.CancelScope(deadline=anyio.current_time() + self.timeout) as clock:
            self.clocks.add(clock)
            try:
                yield
            finally:
                self.clocks.discard(clock)
        if clock.cancelled_caught:
            raise McpProblem(
                f'it did not answer within {self.timeout:g} s. A larger "timeout" in {self.file} gives it more'
            )

    def heartbeat(self) -> None:
        for clock in self.clocks:
            clock.deadline = math.inf if self.forms else anyio.current_time() + self.timeout

    async def progress(self, *_: object) -> None:
        self.heartbeat()

    async def run(self) -> None:
        error: Exception | None = None
        caller.set(None)  # it is for all of them
        try:
            with self.scope:
                await self.connect()
        except Exception as e:
            error = e
        finally:
            was = self.ready.done()
            self.gone.set()
            if self.closing:
                text = f"it was closed; {self.then()}"
            elif error is None and not was:
                text = self.failed(
                    f'it did not answer within {self.timeout:g} s. The next use tries again; a larger "timeout" in {self.file} gives it more{self.last_words()}'
                )
            elif error is None:
                text = self.failed(f"Connection closed{self.last_words()}")
            else:
                try:
                    text = self.explain(error)
                except Exception as e:  # whatever it is, nobody may wait for ever
                    text = f"{type(e).__name__}: {e}"
                if not self.closing:
                    self.failed(text)
            if was and not self.closing:
                self.state = "disconnected"
            if not self.closing:
                self.host.log(f"mcp {self.name}: {self.state}: {self.error}")
            if not was:
                self.ready.set_result(f"MCP server {self.name}: {text}")

    async def connect(self) -> None:
        """As pi does it: `initialize` first, because old servers break on what they do not know; who refuses it is asked the new way.
        An HTTP server that is busy or cannot be reached gets two more tries."""
        new = self.server.config.get("protocol") == STATELESS
        first, waits = None, [0.25, 1] if "url" in self.server.config else []
        while True:
            self.scope.deadline, self.code = anyio.current_time() + self.timeout, None
            self.gone.clear()
            try:
                return await self.serve("auto" if new or first else "legacy", new)
            except Exception as e:
                refused = find(e, MCPError)
                if self.ready.done() or self.closing:
                    raise
                if waits and (
                    self.code in (408, 429)
                    or (self.code or 0) >= 500
                    and self.code != 501
                    or find(e, httpx2.RequestError)
                    and not find(
                        e, httpx2.LocalProtocolError
                    )  # what cannot be sent, such as a header with a line break
                ):
                    await anyio.sleep(waits.pop(0))
                elif (
                    not (new or first)
                    and refused
                    and not isinstance(
                        refused, (RequestTimeoutError, ConnectionClosedError, SessionNotFoundError)
                    )
                ):
                    first = e
                else:
                    raise first or e

    async def serve(self, mode: str, new: bool) -> None:
        async def roots(_: mcp.client.ClientRequestContext) -> ListRootsResult:
            return types.ListRootsResult(
                roots=[types.Root(uri=self.host.root.resolve().as_uri(), name=self.host.root.name)]
            )

        async with Client(
            self.streams(),
            mode=mode,
            cache=None,
            validate_tool_results=False,
            message_handler=self.heard,
            client_info=types.Implementation(name="lane", version=number()),
            list_roots_callback=roots,  # ty: ignore[invalid-argument-type]
            logging_callback=self.wrote,
            log_level="info",
            elicitation_callback=self.form,
        ) as self.client:
            if new and self.client.protocol_version not in MODERN_PROTOCOL_VERSIONS:
                raise McpProblem(
                    f'it does not speak protocol {STATELESS}. Take "protocol" out of {self.file}'
                )
            self.instructions = (self.client.instructions or "").strip()
            await self.list()
            self.scope.deadline, self.state, self.error = math.inf, "connected", None
            self.ready.set_result(None)
            async with anyio.create_task_group() as tg:
                tg.start_soon(self.follow)
                await self.gone.wait()
                tg.cancel_scope.cancel()

    async def wrote(self, params: LoggingMessageNotificationParams) -> None:
        """A log message of the server, for mcp.log."""
        data = params.data if isinstance(params.data, str) else json.dumps(params.data, default=str)
        who = f" {params.logger}:" if params.logger else ""
        self.host.record(f"[{self.name}] {params.level}{who} {self.clean(data)}")

    async def list(self) -> None:
        """Fetch the tools, all pages of them, unless we have them."""
        async with self.listing:
            if self.fresh:
                return
            # a change that comes in meanwhile makes it stale again
            self.fresh = True
            can = self.client.server_capabilities
            try:
                self.tools = (
                    [
                        t.model_dump(mode="json", by_alias=True, exclude_none=True)
                        async for t in self.pages(self.client.list_tools, "tools")
                    ]
                    if can.tools
                    else []
                )
                try:
                    self.prompts = (
                        [p async for p in self.pages(self.client.list_prompts, "prompts")]
                        if can.prompts
                        else []
                    )
                except MCPError as e:  # its tools are of use without them
                    self.host.log(self.clean(f"mcp {self.name}: does not list its prompts: {e}"))
            except BaseException:
                self.fresh = False
                raise

    async def pages(self, ask: Callable[..., Awaitable[Any]], key: str) -> AsyncIterator[Any]:
        """What a server lists, page by page."""
        seen = [None]
        while True:
            page = await ask(cursor=seen[-1])
            for x in getattr(page, key):
                yield x
            if (
                not page.next_cursor or page.next_cursor in seen
            ):  # some do not know pages, but always say that there is one more
                return
            seen.append(page.next_cursor)

    def reads(self, tool: str) -> bool:
        """Is this one of lane's tools for resources here? A tool of the server with the same name comes first."""
        return (
            bool(self.client.server_capabilities.resources)
            and any(t["name"] == tool for t in RESOURCES)
            and not any(t["name"] == tool for t in self.tools)
        )

    async def resources(self) -> dict[str, Any]:
        out = {}
        for key, ask in (
            ("resources", self.client.list_resources),
            ("resource_templates", self.client.list_resource_templates),
        ):
            rows = []
            try:
                async for x in self.pages(ask, key):
                    rows.append(
                        x.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"icons"})
                    )
            except MCPError:  # many servers have no templates, and say so in this way
                if key == "resources":
                    raise
            out[key.removeprefix("resource_")] = rows
        return {"content": [], "structuredContent": out}

    async def read(self, uri: str) -> dict[str, builtins.list[dict[str, Any]]]:
        found = (await self.client.read_resource(uri)).model_dump(
            mode="json", by_alias=True, exclude_none=True
        )["contents"]
        return {
            "content": [
                {"type": "text", "text": x["text"]} if "text" in x else {"type": "resource", "resource": x}
                for x in found
            ]
        }

    async def heard(self, message: object) -> None:
        if isinstance(message, types.ToolListChangedNotification | types.PromptListChangedNotification):
            self.fresh = False

    async def follow(self) -> None:
        """Since protocol 2026-07-28 changes of the lists have to be subscribed to; before, they just arrive."""
        can = self.client.server_capabilities
        said: dict[str, Any] = {
            f"{k}_list_changed": True
            for k in ("tools", "prompts")
            if (x := getattr(can, k)) and x.list_changed
        }
        if self.client.protocol_version not in MODERN_PROTOCOL_VERSIONS or not said:
            return
        while True:
            try:
                async with self.client.listen(**said) as changes:
                    self.fresh = False  # it may have changed before we listened
                    async for _ in changes:
                        self.fresh = False
            except (SubscriptionLost, ConnectionClosedError):
                pass  # a dropped stream: listen again, and read the list again
            except (MCPError, OAuthError) as e:
                self.host.log(self.clean(f"mcp {self.name}: does not report changes of its lists: {e}"))
                return
            self.fresh = False
            await anyio.sleep(5)

    # -- transports --

    @contextlib.asynccontextmanager
    async def streams(self) -> AsyncGenerator[tuple[Any, Any]]:
        try:
            spec = await asyncio.to_thread(expand, self.server, self.secrets)
        except ValueError as e:
            raise McpProblem(
                f"{e}. Correct it in {self.file}, or the environment variables it uses"
            ) from None
        for k, v in {**spec.get("env", {}), **spec.get("headers", {})}.items():
            if SECRET.search(k):
                self.secrets |= {v, *v.split()}
        for text in (spec.get("url", ""), *spec.get("args", []), *spec.get("env", {}).values()):
            self.secrets |= {x for _, x in PASSWORD.findall(text)}
        self.secrets |= {v for k, v in parse_qsl(urlsplit(spec.get("url", "")).query) if SECRET.search(k)}
        async with self.http(spec) if "url" in spec else self.process(spec) as (read, write):
            yield Watched(read, self.gone), write

    @contextlib.asynccontextmanager
    async def http(self, spec: dict[str, Any]) -> AsyncGenerator[tuple[Any, Any]]:
        async def saw(response: httpx2.Response) -> None:
            if (
                response.status_code == 400
                and "mcp-session-id" in response.request.headers
                and b"session" in (await response.aread()).lower()
            ):
                response.status_code = (
                    404  # many servers say it with 400 that they do not know the session any more
                )
            self.code = response.status_code if response.status_code >= 400 else None

        def client(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
            kind: type[httpx2.AsyncClient] = httpx2.AsyncClient,
        ) -> httpx2.AsyncClient:
            # every running call holds a connection
            limits = httpx2.Limits(max_connections=None, max_keepalive_connections=20)
            return kind(
                headers=headers, timeout=timeout, auth=auth, limits=limits, event_hooks={"response": [saw]}
            )

        url, headers, auth = spec["url"], spec.get("headers", {}), None
        if self.server.oauth:
            self.store = TokenFile(self.host.tokens(self.server, url))
            auth = self.host.auth(self.server, url, self.secrets)
        elif self.server.provider:
            auth = ProviderKey(functools.partial(self.host.key, self.server.provider))
        if spec.get("type") == "sse":
            async with sse_client(
                url,
                headers,
                30,
                3600,
                functools.partial(client, kind=SseClient),
                auth,
                max_sse_event_size=None,
            ) as streams:
                yield streams
        else:
            async with (
                client(
                    headers, httpx2.Timeout(30, read=max(3600, self.timeout)), auth
                ) as c,  # a tool may be silent for long
                streamable_http_client(
                    url, http_client=c, keep_open_on_network_error=True, max_sse_event_size=None
                ) as streams,
            ):
                yield streams

    @contextlib.asynccontextmanager
    async def process(self, spec: dict[str, Any]) -> AsyncGenerator[tuple[Any, Any]]:
        cwd, command = self.host.root / home(spec.get("cwd", "")), home(spec["command"])
        command = str(cwd / command) if "/" in command else command
        env = {**self.host.environment(self.server), **spec.get("env", {})}
        if not shutil.which(command, path=env.get("PATH")):
            raise McpProblem(
                f'cannot find the program {spec["command"]!r}. Install it, or correct "command" in {self.file}'
            )
        if not cwd.is_dir():
            raise McpProblem(f'its folder {cwd} does not exist. Correct "cwd" in {self.file}')
        # The SDK does not tell the process id, which we need to end what a server leaves behind: the shell says it first.
        start = StdioServerParameters(
            command="/bin/sh",
            args=["-c", 'echo $$ >&2; exec "$0" "$@"', command, *map(home, spec.get("args", []))],
            env=env,
            cwd=cwd,
        )
        r, w = os.pipe()
        reader = asyncio.StreamReader()
        with open(w, "wb") as errlog, open(r, "rb") as source:
            pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), source
            )
            helpers: builtins.list[asyncio.Task] = []
            try:
                async with stdio_client(start, errlog) as streams:  # ty: ignore[invalid-argument-type]
                    errlog.close()  # so that the pipe ends with the server
                    while not (
                        line := (await reader.readline()).strip()
                    ).isdigit():  # the shell may complain first, about the locale
                        if reader.at_eof():
                            raise McpProblem(f"/bin/sh could not start it{self.last_words()}")
                        self.said(line)
                    self.pid = int(line)
                    helpers = [asyncio.create_task(self.stderr(reader)), asyncio.create_task(self.watch())]
                    yield streams
            finally:
                with anyio.CancelScope(shield=True):
                    if self.kill(signal.SIGTERM):  # children that outlived the server
                        await asyncio.sleep(0.5)
                        self.kill()
                    if helpers:
                        await asyncio.wait(helpers[:1], timeout=0.5)
                    for t in helpers:
                        t.cancel()
                    pipe.close()

    async def watch(self) -> None:
        """Notice the end of a server whose child keeps its output open."""
        with contextlib.suppress(ProcessLookupError):
            while True:
                await asyncio.sleep(1)
                with contextlib.suppress(PermissionError):
                    os.kill(self.pid, 0)  # ty: ignore[invalid-argument-type]
        await asyncio.sleep(0.5)  # its last answer may still be on the way
        self.gone.set()

    def kill(self, how: signal.Signals = signal.SIGKILL) -> bool:
        """Signal the server's process group; False if nothing of it is left."""
        if not self.pid:
            return False
        try:
            os.killpg(self.pid, how)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    async def stderr(self, reader: asyncio.StreamReader) -> None:
        rest = b""
        while data := await reader.read(2**16):
            *lines, rest = (rest + data).split(b"\n")
            rest = rest[-(2**16) :]
            for line in lines:
                self.said(line)
        self.said(rest)

    def said(self, line: bytes) -> None:
        if text := self.clean(line.decode(errors="replace").strip()):
            self.words.append(text)
            self.host.log(f"mcp {self.name}: {text}")

    # -- problems --

    def clean(self, text: str) -> str:
        return without(text, self.secrets)

    def last_words(self) -> str:
        """The end of what a program wrote to stderr."""
        return "\n" + "\n".join(self.words)[-2000:] if self.words else ""

    def failed(self, text: str) -> str:
        self.state, self.error = "failed", self.clean(text)
        return self.error

    def explain(self, e: Exception) -> str:
        """What to tell the user about an error. A missing login ends the connection."""
        if self.server.provider and self.code == 401:
            self.stop("needs-auth")
            return f"it requires sign-in. Run {self.server.login}"
        if x := find(e, AuthorizationRequiredError):
            self.host.challenges[self.name] = (self.server.wire, x.challenge)
            if x.reason == "insufficient_scope" and self.client and not self.gone.is_set():
                return f"this needs more rights than the last sign-in gave. Run /mcp login {self.name}"
            self.stop("needs-auth")
            return f"it requires sign-in. Run {self.server.login}"
        if (x := find(e, OAuthError)) and not isinstance(x, OAuthUnavailableError):
            self.host.challenges[self.name] = (self.server.wire, None)
            self.stop("needs-auth")
            return self.clean(f"{x}. Run /mcp login {self.name}")
        return self.clean(self.describe(e))

    def then(self) -> str:
        now = self.host.load()[0].get(self.name)
        return (
            "the next use connects again"
            if now and now.enabled
            else "the user has disabled the server"
            if now
            else "the server is no longer configured"
        )

    def describe(self, e: BaseException) -> str:
        if x := find(e, (McpProblem, OAuthUnavailableError)):
            return str(x)
        # the rest may hold a key
        url = re.sub(
            r"^([^/]*//)?(?:[^/@]*@)?([^/?#]*).*", r"\1\2", self.server.config.get("url", ""), flags=re.S
        )
        x = find(e, httpx2.RequestError)
        if isinstance(x, httpx2.LocalProtocolError):
            return f'one of its headers cannot be sent. Look for a line break or the like in "headers" in {self.file}, and in the values they use'
        if (
            self.ready.done()
            and (x or find(e, ConnectionClosedError))
            and not isinstance(x, (httpx2.ConnectError, httpx2.ConnectTimeout))
        ):
            return f"the connection ended before the answer came. The request may have been carried out; {self.then()}{self.last_words()}"
        if x:
            return f"cannot reach {url} ({type(x).__name__}). Check the address, the network, and that the server runs"
        if url and self.code and not self.ready.done():
            return f"{url} answered HTTP {self.code}. " + (
                f'It does not let lane in; set or correct its key under "headers" in {self.file}'
                if self.code in (401, 403)
                else f'Check the address in {self.file}; a server of the old kind also needs "type": "sse"'
                if self.code in (400, 404, 405, 406)
                else "Try again later"
            )
        if find(e, ConnectionClosedError):
            words = self.last_words()
            kept = {x for x in re.findall(r"[A-Z][A-Z0-9_]{3,}", words) if x in os.environ} - {
                *self.host.environment(self.server),
                *self.server.config.get("env", {}),
            }
            why = f'. lane did not give it {", ".join(sorted(kept))}; name it in "env"' if kept else ""
            return f"it ended while starting{why}. Check its definition in {self.file}{words}"
        while getattr(e, "exceptions", None):
            e = e.exceptions[0]
        if isinstance(e, ValidationError):
            return f"its answer does not follow the protocol ({'; '.join(f'{".".join(map(str, x["loc"]))}: {x["msg"]}' for x in e.errors()[:3])})"
        plain = "Server returned an error response"  # the SDK's words for an answer without any; else the code may be that of another call
        return (
            str(e) + (f" (HTTP {self.code})" if self.code and str(e) == plain else "")
            if isinstance(e, MCPError)
            else f"{type(e).__name__}: {e}"
        )

    # -- questions of the server --

    async def form(
        self,
        context: mcp.client.ClientRequestContext | None,
        params: ElicitRequestURLParams | ElicitRequestFormParams,
    ) -> ElicitResult:
        """The server asks the user something."""
        form = Form({call: who for call, who in self.users.items() if caller.get() in (None, who)})
        with form.scope:
            self.forms.add(form)
            self.heartbeat()
            try:
                return await (self.page if params.mode == "url" else self.fill)(params, form)  # ty: ignore[invalid-argument-type]
            except (AttributeError, KeyError, TypeError, ValueError) as e:
                self.host.log(
                    f"mcp {self.name}: declined its form, which is damaged: {type(e).__name__}: {e}"
                )
                return types.ElicitResult(action="decline")
            finally:
                self.forms.discard(form)
                form.over = True
                form.changed()
                self.heartbeat()
        return types.ElicitResult(action="cancel")

    async def page(self, params: ElicitRequestURLParams, form: Form) -> ElicitResult:
        """The server wants the user to open a page, as to sign in to a third party. It is opened only if the user says so, and what happens there is not ours."""
        to = mcp_config.split(params.url)
        if not to or not params.url.isprintable():
            self.host.log(f"mcp {self.name}: declined to open {params.url!r}")
            return types.ElicitResult(action="decline")
        answer = await self.host.ask(
            f"MCP server {self.name} asks you to open a page at {to.hostname}: {params.message}\n{params.url}",
            ["open", "decline"],
            form=form,
            sign={
                "server": self.name,
                "url": params.url,
                "back": None,
                "opened": False,
                "page": to.hostname,
                "why": params.message,
            },
        )
        if answer == "open":
            await self.host.open_url(params.url)
        return types.ElicitResult(action={"open": "accept", "decline": "decline"}.get(answer, "cancel"))  # ty: ignore[invalid-argument-type]

    async def fill(self, params: ElicitRequestFormParams, form: Form) -> ElicitResult:
        """One field after the other. Its name stands last, as a long question is cut."""
        fields = params.requested_schema.get("properties") or {}
        need = params.requested_schema.get("required") or []
        head, content = f"MCP server {self.name} asks: {params.message}", {}
        if not fields:
            answer = await self.host.ask(head, ["accept", "decline"], form=form)
            return types.ElicitResult(
                action=answer if answer in ("accept", "decline") else "cancel",
                content={} if answer == "accept" else None,
            )
        for key, f in fields.items():
            kind = f.get("type", "string")
            if kind == "boolean":
                choices = {"yes": True, "no": False}
            elif "oneOf" in f:
                choices = {str(o.get("title", o["const"])): o["const"] for o in f["oneOf"]}
            elif "enum" in f:
                choices = dict(zip(f.get("enumNames") or map(str, f["enum"]), f["enum"], strict=False))
            elif kind in ("string", "number", "integer"):
                choices = {}
            else:
                self.host.log(
                    f"mcp {self.name}: declined its form, because lane cannot ask for {key!r} of type {kind!r}"
                )
                return types.ElicitResult(action="decline")
            skip = [] if key in need else ["skip"]
            takes = (
                []
                if choices
                else [says.format(f[k]) for k, says in LIMITS.items() if k in f] + ["or: skip"] * bool(skip)
            )
            name = f"{f.get('title') or key}" + f" ({', '.join(takes)})" * bool(takes)
            check = Draft202012Validator(f, format_checker=FormatChecker())
            wrong = ""
            while True:
                answer = await self.host.ask(
                    "\n".join(filter(None, [head, f.get("description"), wrong, name])),
                    [*choices, *skip] if choices else [],
                    form=form,
                    field=key,
                    wrong=bool(wrong),
                )
                if not answer:  # nobody is there, or you pressed Escape
                    return types.ElicitResult(action="cancel")
                if skip and answer.strip() == "skip":
                    if "default" in f:
                        content[key] = f["default"]
                    break
                try:
                    value = (
                        choices[answer]
                        if choices
                        else {"integer": int, "number": float}.get(kind, str)(answer)
                    )
                except (KeyError, ValueError):
                    wrong = f"{first(answer)[:60]!r} is not {'one of the choices' if choices else f'a valid {kind}'}"
                    continue
                if choices or not (e := next(check.iter_errors(value), None)):  # ty: ignore[invalid-argument-type]
                    content[key] = value
                    break
                wrong = (
                    e.message
                    if len(e.message) < 100
                    else f"it breaks the {e.validator} of {e.validator_value}"
                )
        return types.ElicitResult(action="accept", content=content)


# -- all of them ---------------------------------------------------------------------------------------------


async def open_browser(url: str) -> bool:
    """Open an address in the user's browser: $BROWSER, or that of the desktop. Returns whether there is one here: over ssh it is on another computer."""
    screen = "SSH_CONNECTION" not in os.environ and (
        sys.platform == "darwin" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    own = shlex.split(os.environ.get("BROWSER", "").split(os.pathsep)[0])
    command = (
        own
        if own and shutil.which(own[0])
        else ["open" if sys.platform == "darwin" else "xdg-open"]
        if screen
        else []
    )
    if not command or not shutil.which(command[0]):
        return False
    null = asyncio.subprocess.DEVNULL
    command = [x.replace("%s", url) for x in command] if any("%s" in x for x in command) else [*command, url]
    await asyncio.create_subprocess_exec(
        *command, stdin=null, stdout=null, stderr=null, start_new_session=True
    )
    return True


def told(content: types.ContentBlock) -> str:
    """A part of a prompt as text."""
    x = getattr(content, "resource", content)
    return getattr(x, "text", None) or (
        str(x.uri) if hasattr(x, "uri") else f"[{x.type}, which lane does not pass on]"
    )


def first(text: str) -> str:
    """The first line that says something, as pi does it for the description of a server."""
    rows = [x.strip() for x in text.strip().split("\n")]
    return next((x for x in rows if x and x[-1] != ":"), rows[0])


def plural(n: int, what: str = "tool") -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


class SdkLog(logging.Handler):
    """Warnings of the SDK go to lane's log; Python would print them on the terminal."""

    def __init__(self, log: Callable[[str], object]) -> None:
        super().__init__(logging.WARNING)
        self.log = log

    def emit(self, record: logging.LogRecord) -> None:
        self.log(f"mcp: {record.getMessage()}")


class McpHost:
    """All MCP servers of a project. See docs/internals.md for the interface."""

    def __init__(
        self,
        root: Path,
        user_dir: Path,
        ask: Callable[..., Awaitable[str | None]],
        log: Callable[[str], object],
        open_url: Callable[[str], Awaitable[object]] = open_browser,
        key: Callable[[str], str | None] = lambda provider: None,
        hidden: Callable[[], Collection[str]] = set,
        boxed: bool = False,
    ) -> None:
        """key: finds the key of a model provider. hidden: names of variables that servers do not get by themselves.
        boxed: agents are in a sandbox, so what they can write is not started without a question."""
        self.root = Path(root)
        self.user = Path(user_dir)
        self.ask = ask
        self.log = log
        self.open_url = open_url
        self.key, self.hidden, self.boxed = key, hidden, boxed
        self.login_limit: float = 300  # seconds
        # by agents for this run, and by `lane mcp` to sign in to one that is disabled
        self.added: dict[str, Server] = {}
        # {name: definition} of those that agents have saved in this run
        self.saved: dict[str, dict[str, Any]] = {}
        self.conns: dict[str, Connection] = {}
        self.running: set[Connection] = set()
        # servers from editors, and the conversations that got them
        self.given: dict[str, Server] = {}
        self.holders: collections.defaultdict[str, set[str]] = collections.defaultdict(set)
        # hashes of project definitions, for this run
        self.allowed: set[str] = set()
        self.denied: set[str] = set()
        # see mcp_config.load
        self.last: dict[Path, dict[str, dict[str, Any]]] = {}
        # the servers for which a permission is asked now: name -> (hash, scope of the question)
        self.permits: dict[str, tuple[str, anyio.CancelScope]] = {}
        # server -> (definition, what it said when it asked for a sign-in)
        self.challenges: dict[str, tuple[dict[str, Any], mcp.client.oauth.Challenge | None]] = {}
        self.locks, self.closed = collections.defaultdict(asyncio.Lock), False
        self.logins: set[asyncio.Timeout] = set()
        self.sdk_log = SdkLog(log)
        logging.getLogger("mcp").addHandler(self.sdk_log)

    # -- which there are --

    def load(self) -> tuple[dict[str, Server], list[str]]:
        """({name: Server}, what is wrong with the files). Those of this run come last. Files are read each time, so changes count at once:
        a server that is no longer there, is disabled or defined in another way ends. One in a file comes before one of an agent."""
        servers, errors = mcp_config.load(self.root, self.user, self.last)
        added = {k: x for k, x in self.added.items() if x.scope != "session" or k not in servers}
        servers = {**self.given, **servers, **added}
        for name, conn in list(self.conns.items()):
            now = servers.get(name)
            if not now or not now.enabled or now.wire != conn.server.wire:
                self.conns.pop(name).stop()
        for name, (mark, scope) in self.permits.items():  # nor is it asked about any more
            now = servers.get(name)
            if not now or not now.enabled or self.mark(now) != mark:
                scope.cancel()
        return servers, errors

    def server(self, name: str) -> Server:
        servers, errors = self.load()
        if name not in servers:
            wrong = "".join(f"\n{e}" for e in errors)
            raise McpProblem(
                f'No MCP server named "{name}". Configured: {", ".join(servers) or "none"}. `lane mcp add` adds one{wrong}'
            )
        return servers[name]

    def state(self, server: Server) -> tuple[str, str | None]:
        """disabled, off (not used yet), needs-permission, connecting, connected, needs-auth, failed or disconnected."""
        if not server.enabled:
            return "disabled", None
        if (conn := self.conns.get(server.name)) and not (
            conn.state == "needs-auth" and conn.store and conn.store.tokens() != conn.had
        ):  # else you have signed in elsewhere
            return conn.state, conn.error
        if self.asks(server):
            return (
                ("failed", "the user did not allow it")
                if self.mark(server) in self.denied
                else ("needs-permission", None)
            )
        return "off", None

    def servers(self) -> list[dict[str, Any]]:
        """All that is known about each server, without connecting."""
        return [self.about(s) for s in self.load()[0].values()]

    def about(self, server: Server) -> dict[str, Any]:
        (state, error), conn = self.state(server), self.conns.get(server.name)
        tools = conn.tools if conn and state == "connected" else []
        said = {
            "needs-auth": "needs sign-in",
            "needs-permission": "needs permission",
            "failed": f"failed: {first(error or '')}",
            "connected": f"connected · {plural(len(tools))}",
            "connecting": "connecting…",
            "off": "not connected yet",
        }.get(state, state)
        return {
            "name": server.name,
            "state": state,
            "error": error if state in ("failed", "disconnected") else None,
            "status": said,
            "enabled": server.enabled,
            "exposure": server.exposure,
            "scope": server.scope,
            "source": str(server.file),
            "override": server.override and str(server.override),
            "description": first(server.config.get("description") or conn and conn.instructions or ""),  # ty: ignore[invalid-argument-type]
            "transport": server.transport,
            "signed": bool(conn and conn.store and conn.store.tokens()),
            "provider": server.provider,
            "login": server.login,
            "resources": bool(conn and state == "connected" and conn.client.server_capabilities.resources),
            "tools": [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "exposure": server.exposure_of(t["name"]),
                }
                for t in tools
            ],
        }

    def unsigned(self) -> list[dict[str, str | None]]:
        """The servers that wait for a sign-in."""
        if not any(c.state == "needs-auth" for c in self.conns.values()):  # then no file has to be read
            return []
        return [
            {"name": s.name, "provider": s.provider, "login": s.login}
            for s in self.load()[0].values()
            if self.state(s)[0] == "needs-auth"
        ]

    def prompts(self, name: str) -> dict[str, Prompt]:
        """{word: Prompt}: what a server offers the user as /server word."""
        c = self.conns.get(name)
        return {"-".join(p.name.split()): p for p in c.prompts} if c and c.state == "connected" else {}

    @staticmethod
    def takes(prompt: Prompt) -> str:
        """The arguments of a prompt, as a help text has them."""
        return " ".join(a.name if a.required else f"[{a.name}]" for a in prompt.arguments or [])

    async def prompt(self, name: str, prompt: Prompt, said: str) -> str:
        """The text of a prompt. said: what the user typed after its name; the last argument takes all that is left."""
        args = prompt.arguments or []
        try:
            words = shlex.split(said) if len(args) > 1 else [said] if said else []
        except ValueError:  # an apostrophe
            words = said.split()
        words = (
            [*words[: len(args) - 1], " ".join(words[len(args) - 1 :])]
            if len(words) > len(args) > 0
            else words
        )
        if missing := [a.name for a in args[len(words) :] if a.required]:
            raise McpProblem(
                f"{prompt.name} also needs: {', '.join(missing)}. It takes: {self.takes(prompt)}"
            )

        async def get(conn: Connection) -> GetPromptResult:
            return await conn.client.get_prompt(
                prompt.name, {a.name: w for a, w in zip(args, words, strict=False)}
            )

        rows = (await self.use(name, get)).messages
        mark = any(m.role == "assistant" for m in rows)
        return "\n\n".join(f"{m.role}: " * mark + told(m.content) for m in rows)

    async def text(self) -> str:
        """/mcp without an interface: a line for each server, as in pi, and what is wrong."""
        with contextlib.suppress(TimeoutError):  # what takes longer goes on connecting
            await asyncio.wait_for(
                asyncio.gather(
                    *(self.connected(x["name"]) for x in self.servers() if x["state"] == "off"),
                    return_exceptions=True,
                ),
                10,
            )
        rows = []
        for x in self.servers():
            said = "failed" if x["state"] == "failed" else x["status"].replace(" · ", ", ")
            said += f", run {x['login']}" if x["state"] == "needs-auth" else ""
            rows += [
                f"{x['name']}: {said}{', tools hidden' * (x['exposure'] == 'hidden')}",
                *(f"    {y}" for y in (x["error"] or "").splitlines()),
            ]
        rows += [f"config error: {e}" for e in self.load()[1]]
        return (
            "\n".join(rows)
            or f"No MCP servers. Add them to {mcp_config.user_file(self.user)} or .lane/mcp.json."
        )

    def environment(self, server: Server) -> dict[str, str]:
        """What a program gets beside its `env`: all, as in pi, but no model keys. What anybody may have written gets PATH, HOME and the like."""
        if server.shared or server.scope == "editor":
            return get_default_environment()
        return {k: v for k, v in os.environ.items() if k not in self.hidden()}

    def record(self, text: str) -> None:
        """Add to mcp.log what a server has said."""
        file = self.user / "mcp.log"
        with contextlib.suppress(OSError):
            if file.exists() and file.stat().st_size > LOG_LIMIT:
                os.replace(file, f"{file}.1")
            with open(file, "a") as f:
                f.write(
                    f"{time.strftime('%FT%TZ', time.gmtime())} {text}\n".replace("\n", "\n    ").removesuffix(
                        "    "
                    )
                )

    # -- changes --

    def free(self, name: str, entry: dict[str, Any]) -> Server:
        """The server that an agent wants to add. An error if the name belongs to one of the user or of the project, which agents neither replace nor hide."""
        try:
            server, there = (
                Server(name, mcp_config.check(name, entry), Path("mcp.add"), "session"),
                self.load()[0],
            )
            mcp_config.alone(name, there)
        except ValueError as e:
            raise McpProblem(str(e)) from None
        if (old := there.get(name)) and not old.enabled:
            raise McpProblem(f"the user has disabled the MCP server {name}. Take another name for yours")
        if old and old.scope != "session" and self.saved.get(name) != old.config:
            raise McpProblem(
                f"there is an MCP server {name} already, in {old.file}. Take another name for yours, or change it there"
            )
        return server

    async def add(self, name: str, entry: dict[str, Any], save: bool = False) -> None:
        """Connect a server for an agent, and define it for this run, or with save=True in the user's mcp.json. entry: as it stands there.
        What does not connect is not defined, unless it only waits for a sign-in."""
        server = self.free(name, entry)
        if (names := self.secrets(server)) and await self.ask(
            f"The new MCP server {name} would get these from lane's environment: {', '.join(names)}. Allow it?",
            ["yes", "no"],
        ) != "yes":
            raise McpProblem(f"the user did not allow MCP server {name} to read {', '.join(names)}")
        conn = self.begin(server)
        try:
            problem = await asyncio.shield(conn.ready)
            if problem and conn.state != "needs-auth":
                raise McpProblem(problem)
            self.free(name, entry)  # the user may have taken it meanwhile
            if save:
                file = mcp_config.user_file(self.user)
                try:
                    mcp_config.update(file, name, lambda _: [([], entry)])
                except ValueError as e:
                    raise McpProblem(str(e)) from None
                self.added.pop(name, None)
                self.saved[name] = server.config
                conn.server, conn.file = replace(server, file=file, scope="global"), file
            else:
                self.added[name] = server
        except BaseException:
            conn.stop()
            raise
        if old := self.conns.get(name):
            old.stop()
        self.conns[name] = conn
        if problem:
            raise McpProblem(problem.replace(": ", " is added, but ", 1))

    def give(self, session: str, servers: Mapping[str, dict[str, Any]]) -> list[str]:
        """The servers {name: entry as in mcp.json} that an editor gives to a conversation, in place of those from before; they are never saved.
        One whose name stands for another server already gets a number. Returns what is wrong with them."""
        there, wrong = self.load()[0], []
        for names in self.holders.values():
            names.discard(session)
        there = {k: x for k, x in there.items() if x.scope != "editor" or self.holders[k]}
        for said, raw in servers.items():
            name = base = re.sub(r"[^A-Za-z0-9_-]+", "-", said).strip("-") or "server"
            try:
                server, n = Server(name, mcp_config.check(name, raw), Path("the editor"), "editor"), 2
            except ValueError as e:
                wrong.append(str(e))
                continue
            while (old := there.get(name)) and not (
                old.enabled and old.wire == server.wire and old.scope in ("editor", "global")
            ):
                name, n = f"{base}-{n}", n + 1
            if not old or old.scope == "editor":
                self.given[name] = there[name] = old or replace(server, name=name)
                self.holders[name].add(session)
        self.given = {k: x for k, x in self.given.items() if self.holders[k]}
        self.load()  # ends those that nobody has any more
        return wrong

    async def change(self, name: str, project: bool = False, **fields: bool | str) -> bool:
        """Save `enabled` or `exposure` where the server is defined, or with project=True for this project only, and act on it.
        True if you trust the project since then: else our own file would be a reason to ask."""
        server, new = self.server(name), False
        if (kept := {"session": self.added, "editor": self.given}.get(server.scope)) is not None:
            kept[name] = replace(server, config={**server.config, **fields})
        else:
            file = mcp_config.project_file(self.root) if project else server.override or server.file
            if project and not config.trusted(self.root):
                raise McpProblem("this project is not trusted yet; /trust to use its settings")
            try:
                mcp_config.change(file, name, override=project, **fields)
            except ValueError as e:
                raise McpProblem(str(e)) from None
            new = project and config.trust(self.root)
        self.load()  # ends it if it is disabled now
        if fields.get("enabled"):
            with contextlib.suppress(McpProblem):  # its state says it
                await self.connected(name)
        return new

    # -- permission for servers that came with the project --

    def mark(self, server: Server) -> str:
        return hashlib.sha256(
            json.dumps([str(self.root.resolve()), server.name, server.wire], sort_keys=True).encode()
        ).hexdigest()

    def always(self) -> list[str]:
        path = self.user / "mcp-trust.json"
        try:
            return config.names(path, "always")
        except ValueError as e:
            raise McpProblem(f"cannot read which servers you trust ({e}). Correct or delete {path}") from None

    def asks(self, server: Server) -> bool:
        """Does the user still have to allow this exact definition? One of a project that they do not trust, one that an agent in a sandbox could have
        written, as servers run outside of it, and one of any project that takes a key which agents do not get."""
        its = server.scope == "project" or bool(server.override)
        if (
            not (its and (self.boxed or not config.known(self.root) or self.secrets(server)))
            or (key := self.mark(server)) in self.allowed
        ):
            return False
        try:
            return key not in self.always()
        except McpProblem:  # said when it is used
            return True

    def secrets(self, server: Server) -> list[str]:
        """What a definition takes that agents do not get: keys of models, and what commands say that run with those."""
        return [x for x in reads(server) if x in self.hidden() or " " in x]

    async def allow(self, server: Server) -> None:
        name, key = server.name, self.mark(server)
        refused = f"the user did not allow the project's MCP server {name}. /mcp reconnect {name} asks again"
        if key in self.denied:
            raise McpProblem(refused)
        self.always()  # says what is wrong with the file
        raw, its_own = server.config, server.scope == "project"
        what = server.transport
        if its_own:  # whole: who wrote the file must not choose what you do not see
            what = raw["url"] if "url" in raw else shlex.join([raw["command"], *raw.get("args", [])])
        env = raw.get("env", {})
        more = [f"in the folder {raw['cwd']}"] if raw.get("cwd") else []
        more += (
            [f"with {shlex.join(f'{k}={v}' for k, v in env.items()) if its_own else ', '.join(env)} set"]
            if env
            else []
        )
        more += [f"with {', '.join(raw['headers'])} set"] if raw.get("headers") else []
        more += (
            [f"and sign in through {url}"]
            if (url := raw.get("oauth", {}).get("authServerMetadataUrl"))
            else []
        )
        more += [f"and give it from your environment: {', '.join(names)}"] if (names := reads(server)) else []
        its, does = (server.file, "defines") if its_own else (server.override, "changes")
        text = f"This project's {its.relative_to(self.root)} {does} the MCP server {name}. Allow lane to {'connect to' if 'url' in raw else 'run:'} {' '.join([what, *more])}?"
        with anyio.CancelScope() as scope:
            self.permits[name] = key, scope
            try:
                answer = await self.ask(
                    "".join(c if c.isprintable() else "\ufffd" for c in text),
                    ["yes", "always", "no"],
                    server=name,
                )
            except mcp_config.Nobody:
                trust = " /trust in `lane` in this project allows it, or" * (
                    not self.boxed and not self.secrets(server)
                )
                raise McpProblem(
                    f"the project's MCP server {name} needs the user's permission, and nobody can answer here. Go on without it, and tell the user:{trust} `lane mcp add` makes it a server of theirs"
                ) from None
            finally:
                del self.permits[name]
        if scope.cancelled_caught:  # it is another server now, or disabled
            return
        if answer is None:
            raise McpProblem(
                f"the project's MCP server {name} needs the user's permission, and nobody answered. Use it again to be asked again"
            )
        if answer not in ("yes", "always"):
            self.denied.add(key)
            raise McpProblem(refused)
        if answer == "always":
            config.rewrite(
                self.user / "mcp-trust.json",
                lambda text: config.put(text, ["always"], [*config.parse(text).get("always", []), key]),
                0o600,
            )
        self.allowed.add(key)

    # -- use --

    async def start(self, tell: Callable[[list[str], list[str]], object] = lambda lines, sign: None) -> None:
        """Connect what is not connected yet, as pi does when it starts. What still needs a permission waits for its first use.
        tell gets a line for everything that needs the user, and those that only need a sign-in: after 5 seconds what is known by then, later the rest."""
        servers, errors = self.load()

        async def one(name: str) -> str:
            with contextlib.suppress(McpProblem):
                await self.connected(name)
            return name

        late = {asyncio.create_task(one(s.name)) for s in servers.values() if self.state(s)[0] == "off"}
        lines = [f"config: {e}" for e in errors]
        for wait in TELL, None:
            done, late = await asyncio.wait(late, timeout=wait) if late else ((), ())
            names = {t.result() for t in done}
            now = [x for x in self.servers() if x["name"] in names]
            lines += [f"{x['name']}: {x['status']}" for x in now if x["state"] == "failed"]
            sign = [f"{x['name']}: {x['status']}" for x in now if x["state"] == "needs-auth"]
            if lines or sign:
                tell(lines, sign)
            lines = []

    def begin(self, server: Server) -> Connection:
        conn = Connection(self, server)
        self.running.add(conn)
        conn.task.add_done_callback(lambda _: self.running.discard(conn))
        return conn

    async def connected(self, name: str) -> Connection:
        """The live connection of a server, made now if there is none."""
        self.server(name)
        async with self.locks[name]:
            while (server := self.server(name)).enabled and self.asks(
                server
            ):  # it may be changed while you are asked
                await self.allow(server)
            if not server.enabled:
                raise McpProblem(f"MCP server {name} is disabled. The user can enable it with /mcp")
            if self.closed:
                raise McpProblem("lane is closing")
            conn = self.conns.get(name)
            if not conn or conn.over:
                conn = self.conns[name] = self.begin(server)
        if problem := await asyncio.shield(conn.ready):
            raise McpProblem(problem)
        return conn

    async def use[T](self, name: str, fn: Callable[[Connection], Awaitable[T]]) -> T:  # ty: ignore[invalid-implicit-return]
        for last in (False, True):
            conn = await self.connected(name)
            with conn.used():
                try:
                    with conn.patient():
                        return await fn(conn)
                except SessionNotFoundError:  # the server was restarted and did not run this
                    conn.lost = True
                    if last:
                        raise McpProblem(
                            f"MCP server {name} keeps forgetting its session. Try again later"
                        ) from None
                except Exception as e:
                    raise McpProblem(f"MCP server {name}: {conn.explain(e)}") from None

    async def for_agent[T](self, name: str, do: Awaitable[T], may: bool = True) -> T:
        """Where an error says what the user types to sign in, an agent reads what it can do."""
        try:
            return await do
        except McpProblem as e:
            if not (server := self.load()[0].get(name)):
                raise
            raise McpProblem(str(e).replace(f"Run {server.login}", server.asks_login(may))) from None

    async def tools(self, name: str) -> dict[str, Any]:
        """What agents may call, and what the server says about itself."""

        async def get(conn: Connection) -> dict[str, Any]:
            await conn.list()
            server = self.server(name)
            more = [t for t in RESOURCES if conn.reads(t["name"])]
            return {
                "instructions": conn.instructions,
                "tools": [
                    {"description": "", **{k: t[k] for k in ("name", "description", "inputSchema") if k in t}}
                    for t in conn.tools + more
                    if server.exposure_of(t["name"]) != "hidden"
                ],
            }

        return await self.use(name, get)

    async def call(self, name: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run a tool. Cancelling this tells the server to stop."""
        if self.server(name).exposure_of(tool) == "hidden":
            raise McpProblem(f"MCP server {name} does not offer {tool!r} to agents")

        async def run(conn: Connection) -> dict[str, Any]:
            if conn.reads(tool):
                return await conn.resources() if tool == "list_resources" else await conn.read(**(args or {}))
            r = await conn.client.call_tool(tool, args or {}, progress_callback=conn.progress)  # ty: ignore[invalid-argument-type]
            return r.model_dump(mode="json", by_alias=True, exclude_none=True)

        out = await self.use(name, run)
        if not out.get("isError"):
            out.pop("isError", None)
        return {k: out[k] for k in ("content", "structuredContent", "isError") if k in out}

    # -- what the user does: /mcp and `lane mcp` --

    def pick(self, what: str, name: str | None = None) -> Server:
        """The server that /mcp login, logout or reconnect means; without a name the only one, or the only one that needs it."""
        if name:
            return self.server(name)
        all = [s for s in self.load()[0].values() if s.enabled and (what == "reconnect" or s.oauth)]
        need = [
            s
            for s in all
            if self.state(s)[0] in (("failed", "disconnected") if what == "reconnect" else ("needs-auth",))
        ]
        if not all:
            raise McpProblem(
                "No enabled MCP server to reconnect."
                if what == "reconnect"
                else "No enabled MCP server uses OAuth. Only HTTP servers without an Authorization header do."
            )
        if len(all) > 1 and len(need) != 1:
            raise McpProblem(f"Which one? /mcp {what} with {', '.join(s.name for s in all)}")
        return (all if len(all) == 1 else need)[0]

    async def reconnect(self, name: str | None = None) -> str:
        name = self.pick("reconnect", name).name
        self.denied.discard(self.mark(self.server(name)))
        if name in self.conns:
            conn = self.conns.pop(name)
            conn.stop()
            await asyncio.wait([conn.task], timeout=5)
        await self.connected(name)
        return f'Reconnected to MCP server "{name}" ({self.about(self.server(name))["status"]}).'

    def oauth(self, name: str | None, what: str) -> Server:
        """The server, if it is one that you sign in to."""
        server = self.pick(what, name)
        if server.provider:
            raise McpProblem(
                f'MCP server "{server.name}" uses the credentials of provider "{server.provider}". Run /{what} {server.provider} in lane'
            )
        if not server.oauth:
            raise McpProblem(
                f'MCP server "{server.name}" does not use OAuth. Only HTTP servers without an Authorization header do.'
            )
        return server

    def tokens(self, server: Server, url: str) -> Path:
        """The file with a sign-in. It belongs to the name and the address, so two names can be two accounts."""
        return (
            self.user
            / "mcp-auth"
            / f"{hashlib.sha256(f'{server.name.replace("-", "_")}|{url}'.encode()).hexdigest()[:32]}.json"
        )

    def auth(self, server: Server, url: str, secrets: set[str]) -> mcp.client.oauth.UserAuth:
        """Sends the stored token of a server and refreshes it. Never opens a browser. The client secret is added to `secrets`."""
        steps = Steps(server, secrets)
        settings = steps.settings()

        async def look(_: mcp.client.oauth.AuthContext) -> ServerSettings:
            return settings

        return OAuthApp(
            steps.oauth.get("clientName", "lane"),
            store=TokenFile(self.tokens(server, url)),
            steps=steps,
            server_settings=look,
        ).auth(url, user_id="local")

    async def sign_in(self, name: str, url: str, wrong: str = "") -> str | None:
        """Show the page, and wait for an address that the user pastes. The browser ends the waiting by itself. "": the user pressed Escape.
        wrong: what was wrong with the last one; the page is open already."""
        opened = not wrong and bool(await self.open_url(url))
        back = dict(parse_qsl(urlsplit(url).query)).get("redirect_uri")
        answer = await self.ask(
            f'Sign in to MCP server "{name}" in your browser:\n{url}\nIf the browser cannot reach this machine, paste the URL it was redirected to (or: cancel)'
            + f"\n{wrong}" * bool(wrong),
            [],
            sign={"server": name, "url": url, "back": back, "opened": opened},
        )
        if answer is not None and answer.strip() in ("", "cancel"):
            raise McpProblem("Sign-in cancelled.")
        return answer

    async def login(
        self, name: str | None = None, show: Callable[[str, str, str], Awaitable[str | None]] | None = None
    ) -> str:
        """Let the user sign in to a server in the browser. Returns when the server accepts us. show: what to do instead of sign_in."""
        server = self.oauth(name, "login")
        name = server.name
        async with self.locks["login", name]:

            def asked() -> bool:  # by this very server, not by one that had the name before
                return self.challenges.get(name, (None,))[0] == server.wire

            def done(how: str) -> str:
                return f'{how} to MCP server "{name}" ({plural(len(self.conns[name].tools))}).'

            if not asked():
                try:
                    await self.connected(name)
                    return done("Already signed in")
                except McpProblem:
                    if not asked():
                        raise

            async def open_page(start: str) -> None:  # an address of ours, which leads to the real one
                async with httpx2.AsyncClient(timeout=30, trust_env=False) as c:  # no proxy can reach it
                    url = (await c.get(start)).headers["location"]
                    wrong = ""
                    while pasted := await (show or self.sign_in)(name, url, wrong):
                        if not (back := mcp_config.split(pasted.strip())):
                            wrong = "Expected the full redirect URL from the browser address bar."
                        elif (
                            await c.get(f"{start.rpartition('/')[0]}{back.path}?{back.query}")
                        ).status_code == 404:  # what the browser would have done
                            wrong = "This address does not belong to this sign-in."
                        else:
                            break

            url, secrets = expand(server, set())["url"] if server.shared else server.config["url"], set()
            try:
                async with asyncio.timeout(self.login_limit) as limit:
                    self.logins.add(limit)
                    await authorize_in_browser(
                        self.auth(server, url, secrets),
                        self.challenges[name][1],
                        open_url=open_page,
                        timeout=self.login_limit + 1,
                    )
            except TimeoutError:
                if self.closed:
                    raise McpProblem("lane is closing") from None
                raise McpProblem(
                    f'Sign-in to MCP server "{name}" was not completed within {self.login_limit:g} seconds.'
                ) from None
            except (OAuthError, httpx2.HTTPError) as e:
                if x := find(e, McpProblem):
                    raise x from None
                raise McpProblem(
                    f'Sign-in to MCP server "{name}" failed: {without(str(e), secrets)}'
                ) from None
            finally:
                self.logins.discard(limit)
            self.challenges.pop(name, None)
            if name in self.conns:
                self.conns[name].stop()
            try:
                await self.connected(name)
            except McpProblem as e:
                raise McpProblem(f"Signed in, but {e}") from None
            return done("Signed in")

    async def logout(self, name: str | None = None) -> str:
        server = self.oauth(name, "logout")
        url = expand(server, set())["url"] if server.shared else server.config["url"]
        file = self.tokens(server, url)
        had = file.exists()
        file.unlink(missing_ok=True)
        self.challenges.pop(server.name, None)
        if had and (conn := self.conns.get(server.name)):
            conn.stop("needs-auth")
        return (
            f'Signed out of MCP server "{server.name}".'
            if had
            else f'No stored credentials for MCP server "{server.name}".'
        )

    async def close(self) -> None:
        """End all servers and their child processes, within about 5 seconds."""
        self.closed = True
        for limit in self.logins:
            if not limit.expired():
                limit.reschedule(0)
        conns = list(self.running)
        for c in conns:
            c.stop()
        if conns:
            _, late = await asyncio.wait([c.task for c in conns], timeout=4.5)
            for c in conns:
                if c.task in late:
                    c.kill()
                    c.task.cancel()
        logging.getLogger("mcp").removeHandler(self.sdk_log)
