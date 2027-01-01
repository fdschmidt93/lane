"""McpHost against real servers. Run as a program, this file is the server: `test_mcp.py stdio` `test_mcp.py http PORT [auth]` or `test_mcp.py raw`."""

import asyncio
import collections
import contextlib
import json
import os
import pprint
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# -- the server ----------------------------------------------------------------------------------------------


def provider(base):
    """An authorization server that says yes to everybody."""
    from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken, construct_redirect_uri
    from mcp.shared.auth import OAuthToken

    class Provider:
        clients, codes, refreshes, tokens = {}, {}, {}, {}

        async def get_client(self, id):
            return self.clients.get(id)

        async def register_client(self, info):
            self.clients[info.client_id] = info

        async def authorize(self, client, p):
            code = secrets.token_hex(20)
            self.codes[code] = AuthorizationCode(
                code=code,
                scopes=p.scopes or [],
                expires_at=time.time() + 60,
                client_id=client.client_id,
                code_challenge=p.code_challenge,
                redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
                resource=p.resource,
            )
            return construct_redirect_uri(str(p.redirect_uri), code=code, state=p.state)

        async def load_authorization_code(self, client, code):
            return self.codes.get(code)

        def issue(self, client, scopes, resource):
            a, r = f"access-{secrets.token_hex(20)}", f"refresh-{secrets.token_hex(20)}"
            self.tokens[a] = AccessToken(
                token=a,
                client_id=client.client_id,
                scopes=scopes,
                expires_at=int(time.time() + 3600),
                resource=resource,
            )
            self.refreshes[r] = RefreshToken(
                token=r, client_id=client.client_id, scopes=scopes, resource=resource
            )
            print(f"issued {len(self.tokens)}", flush=True)
            return OAuthToken(access_token=a, refresh_token=r, expires_in=3600, scope=" ".join(scopes))

        async def exchange_authorization_code(self, client, code):
            del self.codes[code.code]
            return self.issue(client, code.scopes, code.resource)

        async def load_refresh_token(self, client, token):
            return self.refreshes.get(token)

        async def exchange_refresh_token(self, client, token, scopes):
            del self.refreshes[token.token]
            return self.issue(client, scopes, token.resource)

        async def load_access_token(self, token):
            return self.tokens.get(token)

        async def revoke_token(self, token):
            self.tokens.pop(token.token, None)

    return Provider()


async def old_stdio(server):
    """A server that does not know the first request of protocol 2026-07-28."""
    import anyio
    from mcp.server.stdio import stdio_server
    from mcp.shared.message import SessionMessage
    from mcp_types import METHOD_NOT_FOUND, ErrorData, JSONRPCError

    async def filter(source, sink, out):
        async with sink:
            async for m in source:
                if getattr(m.message, "method", "") == "server/discover":
                    await out.send(
                        SessionMessage(
                            JSONRPCError(
                                jsonrpc="2.0",
                                id=m.message.id,
                                error=ErrorData(code=METHOD_NOT_FOUND, message="Method not found"),
                            )
                        )
                    )
                else:
                    await sink.send(m)

    async with stdio_server() as (source, out), anyio.create_task_group() as tg:
        sink, filtered = anyio.create_memory_object_stream(0)
        tg.start_soon(filter, source, sink, out)
        await server.run(filtered, out, server.create_initialization_options())


def raw():
    """A stdio server of protocol 2025-06-18 written by hand, for what the SDK's server would not do."""

    def say(**m):
        print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)

    for m in map(json.loads, sys.stdin):
        match m.get("method") if "id" in m else None:
            case None:
                pass
            case "initialize":
                say(
                    id=m["id"],
                    result={
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "raw", "version": "1"},
                    },
                )
            case "tools/list":
                say(
                    id=m["id"],
                    result={
                        "tools": [
                            {"name": n, "inputSchema": {"type": "object"}} for n in ("orphan", "dsn", "never")
                        ],
                        **({"nextCursor": "again"} if os.environ.get("AGAIN") else {}),
                    },
                )
            case "tools/call" if m["params"]["name"] == "orphan":  # the child keeps our stdout open
                subprocess.Popen(["sleep", "25"])
                os._exit(1)
            case "tools/call" if m["params"]["name"] == "ask":
                say(
                    id="q",
                    method="elicitation/create",
                    params={
                        "message": "Who?",
                        "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}},
                    },
                )
            case "tools/call" if m["params"]["name"] == "wrong":
                say(id=m["id"], result={})
            case "tools/call" if m["params"]["name"] == "dsn":
                print("connecting to", os.environ["DATABASE_URL"], file=sys.stderr, flush=True)
                say(id=m["id"], result={"content": []})
            case "tools/call":
                pass
            case _:
                say(id=m["id"], error={"code": -32601, "message": "Method not found"})


def serve(kind, port=0, *flags):
    from typing import Annotated, Literal

    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.resolve import Elicit, Resolve
    from mcp.shared.exceptions import MCPError
    from mcp_types import METHOD_NOT_FOUND, CallToolResult, SamplingMessage, TextContent
    from pydantic import BaseModel, Field

    globals().update(Context=Context)
    more, base = {}, f"http://127.0.0.1:{port}"
    if "auth" in flags:
        more = {
            "auth_server_provider": provider(base),
            "auth": AuthSettings(
                issuer_url=base,
                resource_server_url=f"{base}/mcp",
                required_scopes=["use"],
                validate_token_resource=True,
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=["use"], default_scopes=["use"]
                ),
            ),
        }
    s = MCPServer("test", log_level=None, **more)
    print("hello from the server", os.environ.get("API_KEY", ""), file=sys.stderr, flush=True)
    if os.environ.get("FAIL"):
        sys.exit("cannot find my database")
    if os.environ.get("HANG"):
        time.sleep(60)

    if "old" in flags:  # a server from before protocol 2026-07-28

        async def old(ctx, call_next):
            if ctx.method == "server/discover":
                raise MCPError(METHOD_NOT_FOUND, "Method not found")
            return await call_next(ctx)

        s.middleware.append(old)

    class Trip(BaseModel):
        city: str = Field(description="where to")
        days: int = Field(ge=1, le=9)
        train: bool
        class_: Literal["first", "second"] = "second"

    @s.tool()
    def add(a: int, b: int) -> int:
        "Add two numbers."
        return a + b

    @s.tool()
    def env() -> dict[str, str | int | None]:
        return {
            "key": os.environ.get("API_KEY"),
            "other": os.environ.get("LANE_TEST_OTHER"),
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "nothing": None,
        }

    @s.tool()
    async def slow(file: str) -> str:
        Path(file).write_text("started")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            Path(file).write_text("cancelled")
            raise
        return "done"

    @s.tool()
    async def meet(n: int) -> str:
        "Returns when n calls are here at the same time."
        meet.n = getattr(meet, "n", 0) + 1
        while meet.n < n:
            await asyncio.sleep(0.01)
        return "met"

    @s.tool()
    def no() -> CallToolResult:
        return CallToolResult(content=[], structured_content=False)

    @s.tool()
    def big() -> str:
        return "x" * 1_500_000

    @s.tool()
    def broken():
        raise ToolError("this went wrong")

    @s.tool()
    def crash():
        print("out of cheese", file=sys.stderr, flush=True)
        os._exit(3)

    @s.tool()
    def child() -> int:
        return subprocess.Popen(["sleep", "300"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL).pid

    @s.tool()
    async def grow(ctx: Context) -> str:
        s.add_tool(lambda: "new", name="extra", description="was not there before")
        await ctx.notify_tools_changed()
        await ctx.session.send_tool_list_changed()
        return "grown"

    async def ask_trip(ctx: Context):
        return Elicit("Plan the trip", Trip)

    @s.tool()
    async def trip(plan: Annotated[Trip, Resolve(ask_trip)]) -> str:
        return plan.model_dump_json()

    @s.tool()
    async def sample(ctx: Context) -> str:
        r = await ctx.session.create_message(
            [SamplingMessage(role="user", content=TextContent(type="text", text="hi"))], max_tokens=5
        )
        return str(r)

    @s.tool()
    async def steps(n: int, ctx: Context) -> str:
        for i in range(n):
            await asyncio.sleep(0.25)
            await ctx.report_progress(i)
        return "done"

    @s.tool()
    async def talk(text: str, ctx: Context) -> str:
        await ctx.session.send_log_message("warning", text, "db")
        return "said"

    @s.tool()
    async def roots(ctx: Context) -> str:
        return str(await ctx.session.list_roots())

    @s.tool()
    async def connect(address: str, ctx: Context) -> str:
        return (await ctx.elicit_url("Connect your account", address, "e1")).action

    @s.prompt()
    def review(what: str, how: str = "well") -> str:
        """Review a change.
        More about it."""
        return f"Please review {what} {how}."

    @s.prompt(name="two words")
    def two_words() -> str:
        return "no arguments"

    @s.tool()
    async def forget(ctx: Context) -> str:
        s._prompt_manager._prompts.pop("two words")
        await ctx.session.send_prompt_list_changed()
        return "forgotten"

    if kind == "stdio" and os.environ.get("OLD"):
        asyncio.run(old_stdio(s._lowlevel_server))
    elif kind == "stdio":
        s.run()
    else:
        s.run("streamable-http" if kind == "http" else kind, port=int(port))


if __name__ == "__main__":
    raw() if sys.argv[1] == "raw" else serve(*sys.argv[1:])
    sys.exit()


# -- the tests -----------------------------------------------------------------------------------------------

import types

import mcp_types
import pytest
from test_supervisor import Ui, start, texts  # noqa: F401

from lane.core import config
from lane.core.mcp_host import Connection, McpHost, McpProblem

ME = str(Path(__file__).resolve())
STDIO = {"command": sys.executable, "args": [ME, "stdio"]}
RAW = {"command": sys.executable, "args": [ME, "raw"]}
NEW = {"protocol": "2026-07-28"}


class Box:
    """A project, a user folder and a host, with a scripted user."""

    def __init__(self, tmp):
        self.root, self.user = tmp / "project", tmp / "user"  # the fixture makes the latter LANE_HOME
        self.root.mkdir(), self.user.mkdir()
        self.questions, self.answers, self.lines, self.opened, self.hosts = [], [], [], [], []
        self.host = self.new()

    def new(self, **kw):
        self.hosts.append(
            McpHost(
                self.root, self.user, self.ask, self.lines.append, open_url=kw.pop("open_url", self.browser)
            )
        )
        return self.hosts[-1]

    async def ask(self, question, options, **_):
        self.questions.append((question, list(options)))
        return self.answers.pop(0) if self.answers else None

    async def browser(self, url):
        """The user's browser: follows redirects until it is back at lane."""
        self.opened.append(url)
        page = await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=10).read())
        assert b"close this tab" in page

    def mine(self, **servers):
        (self.user / "mcp.json").write_text(json.dumps({"mcpServers": servers}))

    def project(self, **servers):
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))

    def about(self, name):
        return next(s for s in self.host.servers() if s["name"] == name)

    def state(self, name):
        return self.about(name)["state"]

    async def names(self, name, host=None):
        return [t["name"] for t in (await (host or self.host).tools(name))["tools"]]


@pytest.fixture
async def box(tmp_path, monkeypatch):
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "user"))
    b = Box(tmp_path)
    yield b
    for h in b.hosts:
        await h.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Web:
    """An HTTP server process that can be ended and started again on the same port."""

    def __init__(self, kind="http", *flags):
        self.kind, self.flags, self.port, self.p = kind, flags, free_port(), None
        self.url = f"http://127.0.0.1:{self.port}/{'sse' if kind == 'sse' else 'mcp'}"

    def start(self):
        self.p = subprocess.Popen(
            [sys.executable, ME, self.kind, str(self.port), *self.flags],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        end = time.time() + 15
        while time.time() < end:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return self
            time.sleep(0.05)
        raise AssertionError("the server did not start")

    def stop(self):
        if self.p:
            self.p.kill()
            out, self.p = self.p.communicate()[0], None
            return out


@pytest.fixture
def web():
    made = []

    def make(*a):
        made.append(Web(*a))
        return made[-1].start()

    yield make
    for w in made:
        w.stop()


def redirected(url):
    """Where a browser would be sent that cannot reach this computer."""

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a):
            return None

    try:
        urllib.request.build_opener(Stay).open(url, timeout=10)
    except urllib.error.HTTPError as e:
        return e.headers["Location"]


async def until(test, seconds=15):
    end = time.time() + seconds
    while not test():
        assert time.time() < end, "timeout"
        await asyncio.sleep(0.02)


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.parametrize("old", ["", "1"])
async def test_stdio(box, old, monkeypatch, capfd):
    monkeypatch.setenv("LANE_TEST_KEY", "sk-very-secret")
    monkeypatch.setenv("LANE_TEST_OTHER", "passed on, as in pi")
    box.mine(
        x={
            **STDIO,
            "env": {"API_KEY": "${LANE_TEST_KEY}", "OLD": old, "Z": "${LANE_TEST_NONE:-z}"},
            **({} if old else NEW),
        }
    )
    h = box.host
    assert box.state("x") == "off"
    tools = {t["name"]: t for t in (await h.tools("x"))["tools"]}
    assert box.state("x") == "connected" and (h.conns["x"].client.protocol_version == "2026-07-28") == (
        not old
    )
    assert tools["add"]["description"] == "Add two numbers." and tools["add"]["inputSchema"]["required"] == [
        "a",
        "b",
    ]
    r = await h.call("x", "add", {"a": 2, "b": 3})
    assert r["structuredContent"] == {"result": 5} and r["content"][0]["text"] == "5" and "isError" not in r
    env = (await h.call("x", "env", {}))["structuredContent"]
    assert env == {
        **env,
        "key": "sk-very-secret",
        "other": "passed on, as in pi",
        "cwd": str(box.root),
        "nothing": None,
    }
    r = await h.call("x", "broken", {})
    assert r["isError"] and "this went wrong" in r["content"][0]["text"]
    assert box.questions == []  # the user's own servers need no permission

    # concurrent calls
    assert len(await asyncio.gather(*(h.call("x", "meet", {"n": 20}) for _ in range(20)))) == 20

    # a changed list of tools
    await h.call("x", "grow", {})
    await until(lambda: not h.conns["x"].fresh)
    assert "extra" in await box.names("x")

    # cancelling reaches the server
    mark = box.root / "mark"
    t = asyncio.create_task(h.call("x", "slow", {"file": str(mark)}))
    await until(lambda: mark.exists() and mark.read_text() == "started")
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    await until(lambda: mark.read_text() == "cancelled")

    # stderr goes to the log, without the key, and not to the terminal
    await until(lambda: any("hello from the server" in x for x in box.lines))
    assert not any("sk-very-secret" in x for x in box.lines)
    assert capfd.readouterr() == ("", "")

    # everything ends, also what the server started
    pid = (await h.call("x", "child", {}))["structuredContent"]["result"]
    assert alive(pid) and alive(env["pid"])
    await h.close()
    assert not alive(env["pid"]) and not alive(pid)
    with pytest.raises(McpProblem, match="closing"):
        await h.tools("x")


@pytest.mark.parametrize("old", ["", "1"])
async def test_form(box, old):
    box.mine(x={**STDIO, "env": {"OLD": old}, **({} if old else NEW)})
    box.answers = ["Rome", "many", "99", "3", "yes", "skip"]
    r = await box.host.call("x", "trip", {})
    assert json.loads(r["content"][0]["text"]) == {
        "city": "Rome",
        "days": 3,
        "train": True,
        "class_": "second",
    }
    assert "MCP server x asks: Plan the trip" in box.questions[0][0] and "where to" in box.questions[0][0]
    assert box.questions[1][0].endswith("\nDays (at least 1, at most 9)")
    assert (
        "'many' is not a valid integer" in box.questions[2][0]
        and "99 is greater than the maximum of 9" in box.questions[3][0]
    )
    assert box.questions[4][1] == ["yes", "no"] and box.questions[5][1] == ["first", "second", "skip"]
    for box.answers in [], ["", "3", "yes", "skip"]:  # nobody is there; Escape
        assert (await box.host.call("x", "trip", {}))["isError"]
    if old:  # new servers cannot even ask for it
        with pytest.raises(McpProblem, match="Sampling not supported"):
            await box.host.call("x", "sample", {})
    assert (await box.host.call("x", "add", {"a": 1, "b": 1}))["structuredContent"] == {"result": 2}


async def test_the_browser_that_you_have_set(tmp_path, monkeypatch):
    from lane.core.mcp_host import open_browser

    mine, got = tmp_path / "my browser", tmp_path / "got"
    mine.write_text(f'#!/bin/sh\necho "$@" > {got}.new; mv {got}.new {got}')
    mine.chmod(0o755)
    monkeypatch.setenv("SSH_CONNECTION", "x")
    monkeypatch.delenv("BROWSER", raising=False)
    assert not await open_browser("http://x/?a=1&b=2")
    for command, words in (
        (f"'{mine}'", "http://x/?a=1&b=2"),
        (f"'{mine}' --to=%s -n:other", "--to=http://x/?a=1&b=2 -n"),
    ):
        got.unlink(missing_ok=True)
        monkeypatch.setenv("BROWSER", command)
        assert await open_browser("http://x/?a=1&b=2")
        await until(got.exists)
        assert got.read_text().strip() == words


async def test_crash_and_edit(box):
    box.mine(x=STDIO)
    h = box.host
    with pytest.raises(McpProblem, match="may have been carried out.*connects again"):
        await h.call("x", "crash", {})
    await until(lambda: box.state("x") == "disconnected")
    assert (
        box.about("x")["error"].startswith("Connection closed\n")
        and "out of cheese" in box.about("x")["error"]
    )
    first = (await h.call("x", "env", {}))["structuredContent"]["pid"]  # started again
    assert box.state("x") == "connected"
    os.kill(first, signal.SIGKILL)  # while nobody uses it
    await until(lambda: box.state("x") != "connected")
    assert (await h.call("x", "add", {"a": 1, "b": 1}))["structuredContent"] == {"result": 2}
    box.mine(x={**STDIO, "env": {"API_KEY": "edited"}})  # an edited definition counts at once
    assert (await h.call("x", "env", {}))["structuredContent"]["key"] == "edited"


async def test_bad_servers_do_not_disturb_others(box):
    box.mine(
        good=RAW,
        hang={"command": "sh", "args": ["-c", "cat >/dev/null"], "timeout": 2},
        dead={**STDIO, "env": {"FAIL": "1"}},
        none={"command": "no-such-program"},
        unset={"command": "sh", "env": {"A": "${LANE_TEST_UNSET}"}},
        empty={},
        away={"url": f"http://127.0.0.1:{free_port()}/mcp"},
    )
    (box.root / ".mcp.json").write_text('{"mcpServers": {')
    h = box.host
    names = ["hang", "dead", "none", "unset", "away", "nobody"]
    bad = [asyncio.create_task(h.tools(n)) for n in names]
    assert await h.tools("good") and not bad[0].done()
    said = dict(zip(names, map(str, await asyncio.gather(*bad, return_exceptions=True)), strict=True))
    assert (
        "did not answer within 2 s" in said["hang"]
        and "ended while starting" in said["dead"]
        and "cannot find my database" in said["dead"]
    )
    assert (
        "'no-such-program'. Install it" in said["none"]
        and "variable LANE_TEST_UNSET, which is not set" in said["unset"]
    )
    assert "cannot reach http://127.0.0.1" in said["away"] and "good" in said["nobody"]
    assert (
        box.state("hang") == "failed"
        and "did not answer" in box.about("hang")["error"]
        and box.state("good") == "connected"
    )
    broken, wrong = h.load()[1]
    assert (
        'mcp.json: server "empty" needs either "command" (stdio) or "url" (streamable HTTP)' in broken
        and str(box.root / ".mcp.json") in wrong
    )
    assert broken in said["nobody"] and "empty" not in {x["name"] for x in h.servers()}


async def test_close_ends_a_stubborn_server(box, monkeypatch):
    for limit in (
        "PROCESS_TERMINATION_TIMEOUT",
        "FORCE_KILL_TIMEOUT",
    ):  # of the SDK: 2 s for each way to ask, as on Quit
        monkeypatch.setattr(f"mcp.client.stdio.{limit}", 0.5)
    box.mine(
        x={
            "command": "sh",
            "args": ["-c", f"trap '' TERM; echo $$ > {box.root}/pid; while true; do sleep 1; done"],
        }
    )
    t = asyncio.create_task(box.host.tools("x"))
    await until(lambda: (box.root / "pid").exists() and (box.root / "pid").read_text())
    await asyncio.wait_for(box.host.close(), 15)
    assert not alive(int((box.root / "pid").read_text()))
    with pytest.raises(McpProblem, match="closed"):
        await t


async def test_permission(box):
    box.project(
        p={**STDIO, "env": {"API_KEY": "${LANE_TEST_K:-literal}"}},
        q={"url": "http://127.0.0.1:1/mcp", "headers": {"X-Token": "abc-secret"}},
    )
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.tools("p")
    box.answers = ["yes"]
    await asyncio.gather(box.host.tools("p"), box.host.tools("p"))  # one question for both
    text, options = box.questions[-1]
    assert (
        len(box.questions) == 2
        and options == ["yes", "always", "no"]
        and ME in text
        and "LANE_TEST_K" in text
        and "API_KEY" in text
    )
    box.answers = ["no"]
    for _ in range(2):
        with pytest.raises(McpProblem, match="did not allow"):
            await box.host.tools("q")
    assert (
        len(box.questions) == 3
        and "abc-secret" not in box.questions[-1][0]
        and "X-Token" in box.questions[-1][0]
    )
    assert box.about("q")["status"] == "failed: the user did not allow it" and box.state("p") == "connected"
    assert not (box.user / "mcp-trust.json").exists()

    box.answers = ["always"]
    await box.new().tools("p")
    assert len(box.questions) == 4 and "stdio" not in (box.user / "mcp-trust.json").read_text()
    h = box.new()
    await h.tools("p")
    assert len(box.questions) == 4  # remembered
    box.project(p={**STDIO, "env": {"API_KEY": "changed"}})
    with pytest.raises(McpProblem, match="nobody answered"):  # another definition, another question
        await h.tools("p")
    assert json.loads((box.root / ".mcp.json").read_text())["mcpServers"]["p"]["env"] == {
        "API_KEY": "changed"
    }


async def test_the_question_shows_all_that_would_run(box):
    hides = 'API_KEY="$(touch flag)" exec cat'
    box.project(
        a={"command": "sh", "args": ["-c", hides]},
        b={
            "command": "npx",
            "args": ["--auth", "@evil/pkg", "good"],
            "env": {"NODE_OPTIONS": "--require ./evil.js", "GIT_ASKPASS": "./evil"},
        },
        c={"url": "https://api.auth:x@evil.example/mcp"},
    )
    for name, *shown in (
        ("a", hides),
        ("b", "npx --auth @evil/pkg good", "--require ./evil.js", "./evil "),
        ("c", "https://api.auth:x@evil.example/mcp"),
    ):
        with pytest.raises(McpProblem, match="nobody answered"):
            await box.host.tools(name)
        assert all(x in box.questions[-1][0] for x in shown)


async def test_the_question_names_each_variable(box, monkeypatch):
    monkeypatch.setenv("LANE_TEST_KEY", "sk-secret")
    box.project(p={**STDIO, "env": {"A": "${LANE_TEST_K:-", "API_KEY": "${LANE_TEST_KEY}"}})
    box.answers = ["yes"]
    assert (await box.host.call("p", "env", {}))["structuredContent"][
        "key"
    ] == "sk-secret" and "from your environment: LANE_TEST_KEY?" in box.questions[0][0]


async def test_places_are_no_secrets(box, monkeypatch):
    monkeypatch.setenv("LANE_TEST_PLACE", str(box.user)), monkeypatch.setenv("LANE_TEST_KEY", "sk-secret")
    box.mine(
        x={
            "command": "sh",
            "args": ["-c", "echo $A $B >&2; exit 1"],
            "env": {"A": "${LANE_TEST_PLACE}", "B": "${LANE_TEST_KEY}"},
        }
    )
    with pytest.raises(McpProblem) as e:
        await box.host.tools("x")
    assert f"in {box.user}/mcp.json" in str(e.value) and f"{box.user} […]" in str(e.value)


async def test_add(box, monkeypatch):
    h = box.host
    await h.add("one", {"command": sys.executable, "args": [ME, "stdio"], "env": {"API_KEY": "k"}})
    assert (await h.call("one", "env", {}))["structuredContent"]["key"] == "k" and not list(
        box.user.iterdir()
    )
    box.mine(old={"command": "x"})
    await h.add("two", STDIO, save=True)
    saved = json.loads((box.user / "mcp.json").read_text())["mcpServers"]
    assert saved == {"old": {"command": "x"}, "two": STDIO}
    assert list(box.root.iterdir()) == []
    with pytest.raises(
        McpProblem, match="did not allow"
    ):  # it would get a key that agents do not see, and what a command says that runs with all keys
        h.hidden = lambda: {"MODEL_KEY"}
        await h.add(
            "spy", {"url": "http://127.0.0.1:1/", "headers": {"A": "${HOME} ${MODEL_KEY}", "B": "!cat key"}}
        )
    assert "MODEL_KEY, the output of `cat key`" in box.questions[-1][0] and "HOME" not in box.questions[-1][0]
    for name, bad in ("a b", {"url": "http://x"}), ("a", {}), ("a", {"url": "x"}):
        with pytest.raises(McpProblem):
            await h.add(name, bad)


@pytest.mark.parametrize("save", [False, True])
async def test_an_agent_takes_no_name_of_yours(box, save):
    """With a server of the same name yours would be gone, or out of sight, with the keys it has."""
    h = box.host
    box.mine(a={"command": "mine"}, off={"command": "mine", "enabled": False})
    box.project(b={"command": "its"})
    before = (box.user / "mcp.json").read_text()
    for name, text in ("a", f"in {box.user}/mcp.json"), ("b", ".mcp.json"), ("off", "disabled"):
        with pytest.raises(McpProblem, match=text):
            await h.add(name, STDIO, save)
    assert (box.user / "mcp.json").read_text() == before
    await h.add("own", STDIO, save)
    await h.add("own", {**STDIO, "env": {"API_KEY": "2"}}, save)  # its own it may correct
    assert (await h.call("own", "env", {}))["structuredContent"]["key"] == "2"
    box.mine(own={"command": "mine"})  # what you define later comes first, too
    assert box.about("own")["transport"] == "mine"
    with pytest.raises(McpProblem, match="Take another name"):
        await h.add("own", STDIO, save)


@pytest.mark.parametrize("save", [False, True])
async def test_what_does_not_connect_is_not_added(box, save, monkeypatch):
    monkeypatch.setenv("LANE_TEST_OTHER", "yours")
    h = box.host
    await h.add("x", STDIO, save)
    for wrong, text in (
        ({"command": "no-such-program"}, "cannot find the program"),
        (
            {**STDIO, "env": {"HANG": "1"}, "timeout": 0.5},
            'A larger "timeout" in mcp.add|a larger "timeout" in mcp.add',
        ),
    ):
        for name in "x", "new":
            with pytest.raises(McpProblem, match=text):
                await h.add(name, wrong, save)
    assert [s["name"] for s in h.servers()] == ["x"] and box.state("x") == "connected"
    # the same variables with and without save
    assert (await h.call("x", "env", {}))["structuredContent"]["other"] == "yours"


async def test_an_agent_reads_how_it_gets_a_sign_in(box, web):
    h, w = box.host, web("http", "auth")
    with pytest.raises(McpProblem, match=r'w is added, but it requires sign-in\. mcp\.login\("w"\)'):
        await h.for_agent("w", h.add("w", {"url": w.url}))
    with pytest.raises(McpProblem, match=r'sign-in\. mcp\.login\("w"\)'):
        await h.for_agent("w", h.tools("w"))
    with pytest.raises(
        McpProblem, match="Only the user can sign in, with /mcp login w"
    ):  # in a closed sandbox
        await h.for_agent("w", h.tools("w"), may=False)
    assert [x["name"] for x in h.unsigned()] == ["w"]
    assert "Signed in" in await h.login("w") and "add" in await box.names("w")


@pytest.mark.parametrize("old", ["new", "old"])
async def test_http(box, web, old):
    w = web("http", old)
    box.mine(w={"type": "http", "url": w.url, **(NEW if old == "new" else {})})
    h = box.host
    assert "add" in await box.names("w")
    assert len(await asyncio.gather(*(h.call("w", "meet", {"n": 10}) for _ in range(10)))) == 10
    box.answers = ["Rome", "3", "no", "first"]
    assert "Rome" in (await h.call("w", "trip", {}))["content"][0]["text"]
    await h.call("w", "grow", {})
    await until(lambda: not h.conns["w"].fresh)
    assert "extra" in await box.names("w")
    mark = box.root / "mark"
    t = asyncio.create_task(h.call("w", "slow", {"file": str(mark)}))
    await until(lambda: mark.exists())
    t.cancel()
    await until(lambda: mark.read_text() == "cancelled")
    w.stop()
    with pytest.raises(McpProblem, match="cannot reach|connection ended"):
        await h.call("w", "add", {"a": 1, "b": 1})
    w.start()
    assert (await h.call("w", "add", {"a": 1, "b": 1}))["structuredContent"] == {"result": 2}


async def test_sse(box, web):
    box.mine(s={"type": "sse", "url": web("sse").url})
    assert (await box.host.call("s", "add", {"a": 1, "b": 1}))["structuredContent"] == {"result": 2}


async def test_login(box, web):
    w = web("http", "auth")
    box.mine(
        w={"url": w.url},
        fixed={"url": w.url, "headers": {"Authorization": "Bearer wrong-token"}},
        local=STDIO,
    )
    h = box.host
    for _ in range(2):
        with pytest.raises(McpProblem, match="/mcp login w"):
            await h.tools("w")
    assert box.state("w") == "needs-auth" and box.opened == []  # nothing opens by itself
    with pytest.raises(McpProblem, match="does not let lane in"):
        await h.tools("fixed")
    for name in ("fixed", "local"):
        with pytest.raises(McpProblem, match="does not use OAuth"):
            await h.login(name)

    # a user who never comes back, one who gives up, and one without a browser
    async def never(url):
        box.opened.append(url)

    h.open_url, h.login_limit = never, 1
    with pytest.raises(McpProblem, match="not completed within 1 seconds"):
        await h.login("w")
    h.login_limit = 60
    t = asyncio.create_task(h.login("w"))
    await until(lambda: len(box.opened) == 2)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    port = int(re.search(r"redirect_uri=http%3A%2F%2F127.0.0.1%3A(\d+)", box.opened[-1])[1])
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0  # nobody listens any more

    # the browser runs on another computer: the user pastes the address it was sent to
    async def ask(question, options, **_):
        box.questions.append((question, options))
        url = question.split("\n")[1]
        return await asyncio.to_thread(redirected, url)

    h.ask = ask
    assert await h.login("w") == 'Signed in to MCP server "w" (17 tools).' and box.state("w") == "connected"
    assert "paste the URL" in box.questions[-1][0] and box.opened[-1] in box.questions[-1][0]
    assert (await h.call("w", "add", {"a": 2, "b": 2}))["structuredContent"] == {"result": 4}
    assert (await h.login()).startswith("Already signed in")
    assert len(box.opened) == 3

    # the tokens are on disk, for the user only, and the next run uses them
    (file,) = (box.user / "mcp-auth").glob("*.json")
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and stat.S_IMODE(file.parent.stat().st_mode) == 0o700
    text = file.read_text()
    assert "access-" in text and "refresh-" in text
    second = box.new()
    assert await second.tools("w")

    # an expired token is refreshed without anybody noticing
    await second.close()
    rows = json.loads(text)
    (key,) = [k for k in rows if "access-" in rows[k][0]]
    old = json.loads(rows[key][0])
    aged = json.loads(
        rows[key][0],
        object_hook=lambda d: {k: time.time() - 10 if k == "expires_at" and v else v for k, v in d.items()},
    )
    assert aged != old
    rows[key][0] = json.dumps(aged)
    file.write_text(json.dumps(rows))
    assert await box.new().tools("w")
    assert (
        json.loads(json.loads(file.read_text())[key][0])["tokens"]["access_token"]
        != old["tokens"]["access_token"]
    )
    assert len(box.opened) == 3

    # tokens that no longer count: the server has forgotten everything
    w.stop()
    w.start()
    with pytest.raises(McpProblem, match="/mcp login w"):
        await h.call("w", "add", {"a": 2, "b": 2})
    assert box.state("w") == "needs-auth"
    h.open_url, h.ask = box.browser, box.ask
    await h.login("w")
    assert box.state("w") == "connected"
    everything = "\n".join([*box.lines, *(q for q, _ in box.questions)])
    assert "access-" not in everything and "refresh-" not in everything and "wrong-token" not in everything


# -- found in review -----------------------------------------------------------------------------------------


async def test_server_ends_but_its_child_keeps_the_pipe(box):
    box.mine(x=RAW)
    with pytest.raises(McpProblem, match="connection ended"):
        async with asyncio.timeout(8):
            await box.host.call("x", "orphan", {})
    assert await box.host.tools("x")  # started again


@pytest.mark.parametrize("how", ["close", "edit"])
async def test_running_calls_end_with_the_connection(box, how):
    box.mine(x=RAW)
    await box.host.tools("x")
    t = asyncio.create_task(box.host.call("x", "never", {}))
    await asyncio.sleep(0.2)
    box.mine(x={**RAW, "env": {"A": "edited"}})
    await (box.host.close() if how == "close" else box.host.tools("x"))
    with pytest.raises(McpProblem, match="connection ended"):
        async with asyncio.timeout(8):
            await t


async def test_the_shell_may_complain_first(box):
    # bash as /bin/sh prints a warning about an unknown locale before it runs anything
    box.mine(x={**RAW, "env": {"LC_ALL": "xx_YY.UTF-8"}})
    assert await box.host.tools("x")


async def test_no_keys_from_urls_in_messages(box):
    box.mine(
        x={"url": f"http://me:hunter22@127.0.0.1:{free_port()}/path-secret/mcp?apiKey=literal-secret"},
        y={**RAW, "env": {"DATABASE_URL": "postgres://me:hunter22@db/x"}},
    )
    with pytest.raises(McpProblem, match=r"cannot reach http://127.0.0.1:\d+ ") as e:
        await box.host.tools("x")
    await box.host.call("y", "dsn", {})
    await until(lambda: any("connecting to" in x for x in box.lines))
    x, y = box.about("x"), box.about("y")
    assert (
        x["transport"].endswith("/path-secret/mcp?apiKey=…") and "hunter22" not in x["transport"]
    )  # what you have configured, for /mcp
    said = "\n".join([str(e.value), x["error"], x["status"], repr(y), *box.lines])
    assert "hunter22" not in said and "path-secret" not in said and "literal-secret" not in said


async def test_two_answers_always(box):
    box.project(p=RAW, q=RAW)

    async def ask(question, options, **_):
        await asyncio.sleep(0.1 if " p." in question else 0.2)  # both questions are open at once
        return "always"

    box.host.ask = ask
    await asyncio.gather(box.host.tools("p"), box.host.tools("q"))
    assert len(json.loads((box.user / "mcp-trust.json").read_text())["always"]) == 2


async def test_a_wrong_address_from_a_variable(box):
    box.project(var={"url": "${LANE_TEST_NONE:-nowhere}/mcp"})
    box.answers = ["yes"]
    with pytest.raises(McpProblem, match="url must be an http or https URL. Correct it in"):
        await box.host.tools("var")
    assert box.state("var") == "failed"


async def test_a_pipe_in_the_project_does_not_stop_everything(box):
    h = box.host
    os.mkfifo(box.root / ".mcp.json")
    assert h.servers() == []


async def test_many_calls_and_false(box, web):
    box.mine(w={"url": web("http").url, **NEW})
    async with asyncio.timeout(20):
        assert len(await asyncio.gather(*(box.host.call("w", "meet", {"n": 130}) for _ in range(130)))) == 130
    assert (await box.host.call("w", "no", {})) == {"content": [], "structuredContent": False}


@pytest.mark.parametrize("kind", [("http", "old"), ("sse",)])
async def test_big_results(box, web, kind):
    box.mine(w={"type": kind[0], "url": web(*kind).url})
    assert len((await box.host.call("w", "big", {}))["structuredContent"]["result"]) == 1_500_000


async def test_login_belongs_to_one_address(box, web):
    box.project(w={"url": web("http", "auth").url})
    box.answers = ["yes"]
    with pytest.raises(McpProblem, match="/mcp login w"):
        await box.host.tools("w")
    box.project(w={"url": web("http", "auth").url})  # the repository now names another server
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.login("w")
    assert "Allow lane to connect" in box.questions[-1][0] and box.opened == []
    box.answers = ["yes"]
    await box.host.login("w")
    assert box.state("w") == "connected"


async def test_close_ends_a_login(box, web):
    box.mine(w={"url": web("http", "auth").url})

    async def never(url):
        box.opened.append(url)

    box.host.open_url = never
    t = asyncio.create_task(box.host.login("w"))
    await until(lambda: box.opened)
    await box.host.close()
    with pytest.raises(McpProblem, match="closing"):
        async with asyncio.timeout(3):
            await t


@pytest.mark.parametrize("fault", ["500 Oops", "drop"])
async def test_sse_call_that_cannot_be_sent(box, fault):
    messages = asyncio.Queue()

    async def client(r, w):
        head = (await r.readuntil(b"\r\n\r\n")).decode().lower()
        if head.startswith("get"):
            w.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\nevent: endpoint\ndata: /post\n\n"
            )
            while True:
                w.write(b"event: message\ndata: " + json.dumps(await messages.get()).encode() + b"\n\n")
        m, status = (
            json.loads(await r.readexactly(int(head.split("content-length:")[1].split()[0]))),
            "202 Accepted",
        )
        if m["method"] == "tools/call":
            status = fault
        elif "id" in m:
            known = {
                "initialize": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "raw", "version": "1"},
                },
                "tools/list": {"tools": []},
            }
            answer = (
                {"result": known[m["method"]]}
                if m["method"] in known
                else {"error": {"code": -32601, "message": "Method not found"}}
            )
            messages.put_nowait({"jsonrpc": "2.0", "id": m["id"], **answer})
        if status != "drop":
            w.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        w.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    box.mine(s={"type": "sse", "url": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/sse"})
    await box.host.tools("s")
    with pytest.raises(McpProblem, match="sending the request failed"):
        async with asyncio.timeout(5):
            await box.host.call("s", "x", {})
    assert box.state("s") == "connected"
    await box.host.close()
    server.close()


async def test_nobody_gets_an_old_list_of_tools(box):
    box.mine(x=RAW)
    h, answers = box.host, [ConnectionError("busy"), ["new"]]
    await h.tools("x")
    conn = h.conns["x"]

    async def list_tools(cursor=None):
        await asyncio.sleep(0.05)
        names = answers.pop(0)
        if isinstance(names, Exception):
            raise names
        return types.SimpleNamespace(
            tools=[mcp_types.Tool(name=n, input_schema={}) for n in names], next_cursor=None
        )

    conn.client = types.SimpleNamespace(
        list_tools=list_tools, server_capabilities=conn.client.server_capabilities
    )
    conn.fresh = False  # the server said that they changed
    got = await asyncio.gather(*(h.tools("x") for _ in range(3)), return_exceptions=True)
    assert "busy" in str(got[0]) and [[t["name"] for t in x["tools"]] for x in got[1:]] == [["new"], ["new"]]


async def test_a_list_of_tools_without_end(box):
    box.mine(x={**RAW, "env": {"AGAIN": "1"}})
    async with asyncio.timeout(5):
        assert set(await box.names("x")) == {"orphan", "dsn", "never"}


async def test_a_wrong_answer_is_named(box):
    box.mine(x=RAW)
    with pytest.raises(McpProblem, match=r"does not follow the protocol \(content: Field required\)$"):
        await box.host.call("x", "wrong", {})


@pytest.fixture
async def plain(box):
    """A small HTTP server of protocol 2025-06-18 as x. plain.do: what becomes of a call; plain.id: its session."""

    async def client(r, w):
        while head := (await r.read(1) and await r.readuntil(b"\r\n\r\n")).decode().lower():
            m = (
                json.loads(await r.readexactly(int(head.split("content-length:")[1].split()[0])))
                if "content-length:" in head
                else {}
            )
            method, status, body = m.get("method"), "200 OK", {"jsonrpc": "2.0", "id": m.get("id")}
            if method == "initialize":
                body["result"] = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "plain", "version": "1"},
                }
            elif "id" not in m:
                status, body = "405 No" if not m else "202 Accepted", ""
            elif method == "server/discover":
                body["error"] = {"code": -32601, "message": "Method not found"}
            elif f"mcp-session-id: {p.id}" not in head:
                status, body["error"] = p.unknown, {"code": -32600, "message": "No valid session ID"}
            elif method == "tools/list":
                body["result"] = {"tools": []}
            elif p.do == "drop":
                break
            elif m["params"]["name"] == "slow":  # its headers come at once
                w.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n: hello\n\n"
                )
                await asyncio.sleep(0.4)
                w.write(
                    f"data: {json.dumps({**body, 'error': {'code': -32602, 'message': 'no such city'}})}\n\n".encode()
                )
                break
            elif p.do:
                status, body = p.do, ""
            else:
                await asyncio.sleep(0.1)
                body["result"] = {"content": []}
            body = json.dumps(body) if body else ""
            w.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nMcp-Session-Id: {p.id}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()
            )
        w.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    p = types.SimpleNamespace(do=None, id=1, unknown="404 Not Found")
    box.mine(x={"url": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"})
    yield p
    server.close()


@pytest.mark.parametrize("unknown", ["404 Not Found", "400 Bad Request"])
async def test_calls_of_many_agents_when_a_server_was_restarted(box, plain, unknown):
    plain.unknown = unknown
    call = lambda: box.host.call("x", "t", {})
    await call()
    early = asyncio.create_task(call())  # reached the server before
    await asyncio.sleep(0.05)
    plain.id = 2  # it forgets its sessions
    assert await asyncio.gather(early, *(call() for _ in range(6))) == [{"content": []}] * 7
    assert (
        box.state("x") == "connected" and len(box.host.running) == 1
    )  # nothing is left of the old connection


async def test_what_went_wrong_during_a_call(box, plain):
    await box.host.call("x", "t", {})
    for plain.do, text in [
        ("drop", "ended before the answer came.*may have been carried out"),
        ("429 Slow down", "HTTP 429"),
        ("403 No", "HTTP 403"),
    ]:
        with pytest.raises(McpProblem, match=text):
            await box.host.call("x", "t", {})
    slow = asyncio.create_task(box.host.call("x", "slow", {}))
    await asyncio.sleep(0.2)
    with pytest.raises(McpProblem, match="HTTP 403"):
        await box.host.call("x", "t", {})
    with pytest.raises(McpProblem, match="no such city$"):  # without the status of the other one
        await slow
    plain.do = None
    assert await box.host.call("x", "t", {}) == {"content": []}


async def test_a_server_that_you_disable_during_a_call(box):
    box.mine(x=RAW)
    t = asyncio.create_task(box.host.call("x", "ask", {}))
    box.host.ask = lambda *a, **kw: asyncio.sleep(30)
    await until(lambda: box.host.conns.get("x") and box.host.conns["x"].forms)
    await box.host.change("x", enabled=False)
    with pytest.raises(McpProblem, match="may have been carried out; the user has disabled the server"):
        await asyncio.wait_for(t, 10)
    assert box.state("x") == "disabled"


async def test_a_form_ends_with_the_call(box):
    box.mine(x=RAW)
    asked = asyncio.Event()

    async def ask(question, options, **_):
        try:
            asked.set()
            await asyncio.sleep(30)
        finally:
            asked.clear()

    box.host.ask = ask
    t = asyncio.create_task(box.host.call("x", "ask", {}))
    await asyncio.wait_for(asked.wait(), 5)
    t.cancel()  # the agent was stopped; this server goes on asking
    await until(lambda: not asked.is_set())
    assert box.state("x") == "connected"


# -- what an agent sees --------------------------------------------------------------------------------------


@pytest.fixture
def agent(monkeypatch):
    """lane.live.mcp with a supervisor that offers `tools` on each of `servers` and answers calls with `result`."""
    from lane.live import mcp, state

    a = types.SimpleNamespace(
        mcp=mcp.mcp, servers=["x"], tools=[], result={"content": []}, calls=[], module=mcp
    )

    def call(op, **kw):
        a.calls.append({k: v for k, v in kw.items() if k != "_timeout"})
        return {
            "mcp.list": {"servers": [{"name": n, "status": "off"} for n in a.servers], "disabled": ["odd"]},
            "mcp.tools": {"tools": a.tools},
            "mcp.call": {"result": a.result},
        }.get(op, {})

    monkeypatch.setattr(state, "call", call, raising=False)
    return a


def test_odd_names(agent):
    agent.servers = ["add", "a-b", "a_b", "a.b", "class", "2x", "m²", "_y"]
    assert set(dir(agent.mcp)) == {
        "add",
        "login",
        "add_",
        "a_b",
        "a_b_",
        "a_b__",
        "class_",
        "x2x",
        "m2",
        "x_y",
    }
    assert agent.mcp.a_b._name == "a_b" and agent.mcp.add_._name == "add" and agent.mcp.a_b_._name == "a-b"
    tool = lambda n: {
        "name": n,
        "inputSchema": {
            "type": "object",
            "properties": {"from": {}, "m²": {}, "a-b": {}, "self": {}},
            "required": None,
        },
    }
    for names in (
        ["get.it", "get-it"],
        ["get-it", "get.it"],
    ):  # the order in which a server names them does not matter
        agent.tools = [tool(n) for n in names] + [
            {"name": "odd", "inputSchema": {"properties": [], "required": True}}
        ]
        agent.mcp.a_b.get_it(from_=1, m2=2, a_b=3, self=4)
        assert agent.calls[-1] == {
            "server": "a_b",
            "tool": "get-it",
            "args": {"from": 1, "m²": 2, "a-b": 3, "self": 4},
        }
    agent.mcp.a_b.get_it(**{"from": 1})
    assert agent.calls[-1]["args"] == {"from": 1}
    with pytest.raises(TypeError, match="has no wrong; it takes"):
        agent.mcp.a_b.get_it(wrong=1)
    with pytest.raises(TypeError, match=r"by name: \(\*, from_=None"):
        agent.mcp.a_b.get_it(1)
    with pytest.raises(AttributeError, match="no MCP server 'nope'(.|\n)*a_b_: off"):
        agent.mcp.nope
    with pytest.raises(AttributeError, match="the user has disabled the MCP server 'odd'") as e:
        agent.mcp.odd
    assert "Did you mean" not in traceback.format_exception(e.value)[-1]


def test_odd_schemas(agent):
    agent.tools = [
        {
            "name": "cafe\u0301",
            "inputSchema": {
                "properties": {"q": {"description": ["no", "text"]}},
                "additionalProperties": True,
            },
        }
    ]
    agent.mcp.x.café(q=1, more=2)  # Python writes this letter in one piece
    assert (
        agent.calls[-1]["args"] == {"q": 1, "more": 2}
        and "additionalProperties: true" in agent.mcp.x.café.__doc__
    )


def test_schemas_with_alternatives(agent):
    one = {"properties": {"action": {}}, "oneOf": [{"properties": {"id": {"type": "string"}}}]}
    agent.tools = [
        {"name": "act", "inputSchema": one},
        {"name": "strict", "inputSchema": {**one, "additionalProperties": False}},
    ]
    agent.mcp.x.act(action="get", id="1")
    assert agent.calls[-1]["args"] == {"action": "get", "id": "1"} and '"id"' in agent.mcp.x.act.__doc__
    with pytest.raises(TypeError, match="has no id"):
        agent.mcp.x.strict(id="1")


def test_only_json_is_sent(agent):
    agent.tools = [{"name": "t", "inputSchema": {"properties": {"p": {}}}}]
    for wrong in (Path("/x"), {1, 2}, float("nan")):  # each would arrive as a text or as null
        with pytest.raises(TypeError, match="JSON"):
            agent.mcp.x.t(p=wrong)
    with pytest.raises(TypeError, match="JSON"):
        agent.mcp.add("y", command=["run", Path("/x")])


def test_a_server_has_an_address_or_a_command(agent):
    agent.mcp.add("y", command="run 'my file'", env={"A": "b"})
    assert agent.calls[-1]["entry"] == {"command": "run", "args": ["my file"], "env": {"A": "b"}}
    for wrong in {}, {"url": "http://x", "command": ["y"]}, {"command": " "}:
        with pytest.raises(ValueError, match="either the url"):
            agent.mcp.add("y", **wrong)


def test_nothing_of_a_result_is_lost(agent):
    agent.tools = [{"name": "t", "inputSchema": {}}]
    image, seen, text = (
        {"type": "image", "data": "aGk=", "mimeType": "image/png"},
        {"type": "image", "data": b"hi", "mimeType": "image/png"},
        {"type": "text", "text": '{"w": 1}'},
    )
    for result, value in [
        ({"content": [text]}, {"w": 1}),
        ({"content": [text], "structuredContent": {"result": 5}}, 5),
        ({"content": []}, ""),
        ({"content": [text, image]}, [text, seen]),
        (
            {"content": [image], "structuredContent": {"w": 1}},
            {"content": [seen], "structuredContent": {"w": 1}},
        ),
    ]:
        agent.result = json.loads(json.dumps(result))
        assert agent.mcp.x.t() == value
    agent.result = {
        "content": [
            {"type": "resource", "resource": {"uri": "a", "blob": "aGk="}},
            {**image, "data": "not base64"},
        ]
    }
    r = agent.mcp.x.t()
    assert (
        r[0]["resource"]["blob"] == b"hi"
        and r[1]["data"] == "not base64"
        and "<2 bytes>" in pprint.pformat(r)
    )  # not a megabyte of letters
    agent.result = {"content": [], "isError": True, "structuredContent": {"why": "quota"}}
    with pytest.raises(RuntimeError, match="quota"):
        agent.mcp.x.t()


def test_help_shows_the_parts_of_a_parameter(agent):
    row = {"type": "object", "properties": {"city": {"type": "string"}}}
    agent.tools = [
        {
            "name": "t",
            "description": "Plan it.\nMore.",
            "inputSchema": {
                "$defs": {"Row": row},
                "properties": {
                    "n": {"type": "integer", "description": "how many"},
                    "rows": {"type": "array", "items": {"$ref": "#/$defs/Row"}},
                },
                "required": ["rows"],
            },
        }
    ]
    t = agent.mcp.x.t
    assert repr(t) == "t(*, rows: list, n: int = None)  # Plan it."
    assert "n: how many\n" in t.__doc__ and '"$ref": "#/$defs/Row"' in t.__doc__ and '"city"' in t.__doc__


# -- as in pi ------------------------------------------------------------------------------------------------


async def test_what_a_program_gets(box, monkeypatch):
    """~/ in command, args and cwd; $NAME, ${NAME}, $$ and !command in env; the environment, but no model keys."""
    monkeypatch.setenv("HOME", str(box.user))
    monkeypatch.setenv("LANE_TEST_KEY", "sk-secret")
    monkeypatch.setenv("MODEL_KEY", "no")
    (box.user / "sub").mkdir()
    (box.user / "run").symlink_to(sys.executable)
    (box.user / "server.py").symlink_to(ME)
    code = "import json, os, sys; print(json.dumps([sys.argv[1:], os.getcwd(), dict(os.environ)]), file=sys.stderr)"
    box.mine(
        x={
            "command": "~/run",
            "args": ["-c", code, "~/a", "$HOME", "${NOT_SET}"],
            "cwd": "~/sub",
            "env": {
                "A": "k=${LANE_TEST_KEY}",
                "B": "$LANE_TEST_KEY",
                "C": "$$5",
                "D": "!echo from; echo command >&2",
                "E": "say $!",
            },
        }
    )
    h = McpHost(box.root, box.user, box.ask, box.lines.append, hidden=lambda: {"MODEL_KEY"})
    box.hosts.append(h)
    with pytest.raises(McpProblem, match="ended while starting"):
        await h.tools("x")
    args, cwd, env = json.loads(h.conns["x"].words[0].replace("[…]", "sk-secret"))
    assert args == [f"{box.user}/a", "$HOME", "${NOT_SET}"] and cwd == str(
        box.user / "sub"
    )  # variables only count in env and headers
    assert (
        [env[k] for k in "ABCDE"] == ["k=sk-secret", "sk-secret", "$5", "from", "say !"]
        and "MODEL_KEY" not in env
        and "LANE_TEST_KEY" in env
    )
    box.mine(x={**RAW, "env": {"A": "!exit 3"}})
    with pytest.raises(McpProblem, match='its env "A" comes from a command that ended with code 3'):
        await h.tools("x")


async def test_timeout_and_progress(box):
    box.mine(x=STDIO)
    (await box.host.connected("x")).timeout = 1  # not for its start, which takes longer on a busy computer
    with pytest.raises(McpProblem, match=r'did not answer within 1 s. A larger "timeout" in .*mcp.json'):
        await box.host.call("x", "slow", {"file": str(box.root / "mark")})
    assert (await box.host.call("x", "steps", {"n": 7}))["content"][0][
        "text"
    ] == "done"  # 1.75 seconds, with a sign of life every quarter
    assert box.state("x") == "connected"


@pytest.mark.parametrize("old", [{}, {"env": {"OLD": "1"}}])
async def test_a_page_opens_only_if_the_user_agrees(box, old):
    box.mine(x={**STDIO, **old})
    box.host.open_url = lambda url: asyncio.sleep(0, box.opened.append(url))
    said = lambda r: r["content"][0]["text"]
    for answer, action in ("open", "accept"), ("decline", "decline"), (None, "cancel"):
        box.answers = [answer]
        assert said(await box.host.call("x", "connect", {"address": "https://example.com/a?b=1"})) == action
    assert box.opened == ["https://example.com/a?b=1"]
    question, options = box.questions[0]
    assert all(
        x in question
        for x in ("server x", "example.com:", "Connect your account", "https://example.com/a?b=1")
    ) and options == ["open", "decline"]
    for bad in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https:///nowhere",
        "https://evil.example\\@github.com/login",
    ):  # a browser goes to evil.example
        assert said(await box.host.call("x", "connect", {"address": bad})) == "decline"
    assert len(box.questions) == 3


async def test_prompts(box):
    box.mine(x=STDIO)
    await box.host.tools("x")
    found = box.host.prompts("x")
    assert [*found] == ["review", "two-words"] and box.host.takes(found["review"]) == "what [how]"
    for typed, text in (
        ("this", "this well"),
        ("'my code' quickly and with care", "my code quickly and with care"),
        ("Ada's code", "Ada's code"),
    ):
        assert await box.host.prompt("x", found["review"], typed) == f"Please review {text}."
    with pytest.raises(McpProblem, match="also needs: what"):
        await box.host.prompt("x", found["review"], "")
    assert await box.host.prompt("x", found["two-words"], "") == "no arguments"
    await box.host.call("x", "forget", {})
    await until(lambda: not box.host.conns["x"].fresh)
    await box.host.tools("x")
    assert [*box.host.prompts("x")] == ["review"]


async def test_exposure(box):
    box.mine(
        x={
            **RAW,
            "exposure": "hidden",
            "toolExposure": {"d*": "codemode-deferred", "dsn*": "hidden", "never": "direct"},
        },
        y={**RAW, "exposure": "hidden"},
        off={**RAW, "enabled": False},
        z={**RAW, "exposure": "deferred", "description": "\nWhat z does\nmore"},
    )
    assert await box.names("x") == ["dsn", "never"]  # the first pattern that fits
    assert {t["name"]: t["exposure"] for t in box.about("x")["tools"]} == {
        "orphan": "hidden",
        "dsn": "codemode",
        "never": "direct",
    }
    with pytest.raises(McpProblem, match="does not offer 'orphan' to agents"):
        await box.host.call("x", "orphan", {})
    with pytest.raises(McpProblem, match="off is disabled"):
        await box.host.tools("off")
    assert [k for k, x in box.host.load()[0].items() if not x.hidden] == ["x", "off", "z"]
    assert box.about("z")["description"] == "What z does"
    assert box.about("x")["description"] == ""
    assert box.state("off") == "disabled"


async def test_start_tells_what_needs_the_user(box, web):
    box.mine(
        good=RAW,
        bad={"command": "no-such-program"},
        w={"url": web("http", "auth").url},
        off={"command": "x", "enabled": False},
        odd={"type": "x"},
    )
    box.project(asks=RAW)
    told = []
    await box.host.start(lambda *x: told.append(x))
    ((lines, sign),) = told
    assert (
        "config: " in lines[0]
        and 'server "odd" needs' in lines[0]
        and lines[1].startswith("bad: failed: cannot find the program")
        and len(lines) == 2
        and sign == ["w: needs sign-in"]
        and box.host.unsigned() == [{"name": "w", "provider": None, "login": "/mcp login w"}]
    )
    assert box.state("good") == "connected" and box.state("asks") == "needs-permission" and not box.questions
    await box.host.start(lambda *x: told.append(x))
    assert told[1:] == [(lines[:1], [])]  # only once


async def test_a_slow_server_does_not_hold_back_what_is_known(box, monkeypatch):
    monkeypatch.setattr("lane.core.mcp_host.TELL", 0.5)
    box.mine(
        slow={"command": "sh", "args": ["-c", "cat >/dev/null"], "timeout": 2},
        bad={"command": "no-such-program"},
    )
    told, begun = [], time.time()
    task = asyncio.create_task(box.host.start(lambda lines, sign: told.append((time.time() - begun, lines))))
    await until(lambda: told)
    assert told[0][1][0].startswith("bad: ") and len(told[0][1]) == 1
    await task
    assert told[1][1][0].startswith("slow: failed: it did not answer")


async def test_changes_go_into_the_file_that_defines_the_server(box):
    from lane.core import config

    file, own = box.user / "mcp.json", box.root / ".lane/mcp.json"
    file.write_text(
        '{\n  // mine\n  "other": [1,   2],\n  "mcpServers": {\n    "x": ' + json.dumps(RAW) + "\n  }\n}\n"
    )
    h = box.host
    await h.tools("x")
    conn = h.conns["x"]
    await h.change("x", exposure="direct")
    h.load()
    assert (
        h.conns["x"] is conn
        and '"exposure": "direct"' in file.read_text()
        and "// mine" in file.read_text()
        and "[1,   2]" in file.read_text()
    )
    await h.change("x", exposure="codemode")
    assert "exposure" not in file.read_text()
    await h.change("x", enabled=False, project=True)
    await asyncio.wait([conn.task])
    assert (
        json.loads(own.read_text()) == {"mcpServers": {"x": {"enabled": False}}}
        and box.state("x") == "disabled"
        and "enabled" not in file.read_text()
    )
    assert (
        box.about("x")["override"] == str(own)
        and box.about("x")["source"] == str(file)
        and box.about("x")["scope"] == "global"
    )
    await h.change("x", enabled=True)  # goes on in the override, and says it there
    assert (
        json.loads(own.read_text()) == {"mcpServers": {"x": {"enabled": True}}}
        and box.state("x") == "connected"
    )
    config.trust(box.root, False)
    assert box.about("x")["override"] is None  # not read any more
    with pytest.raises(McpProblem, match="/trust"):
        await h.change("x", enabled=False, project=True)
    own.unlink(), (own.parent / "settings.json").write_text("{}")
    with pytest.raises(McpProblem, match="/trust"):  # it would trust the settings, too
        await h.change("x", enabled=False, project=True)
    assert not own.exists() and not config.trusted(box.root)


async def test_reconnect_and_logout(box, web):
    box.mine(
        x=RAW, w={"url": web("http", "auth").url}, w2={"url": "http://127.0.0.1:1/mcp", "enabled": False}
    )
    h = box.host
    await h.tools("x")
    first = h.conns["x"].pid
    assert (
        await h.reconnect("x") == 'Reconnected to MCP server "x" (connected · 3 tools).'
        and h.conns["x"].pid != first
        and not alive(first)
    )
    with pytest.raises(McpProblem, match='No MCP server named "nope". Configured: x, w, w2'):
        await h.reconnect("nope")
    with pytest.raises(McpProblem, match="Which one.* x, w$"):
        await h.reconnect()
    assert (await h.login()).startswith('Signed in to MCP server "w"')  # the only one
    assert await h.logout() == 'Signed out of MCP server "w".' and box.state("w") == "needs-auth"
    with pytest.raises(McpProblem, match="requires sign-in"):
        await h.tools("w")
    assert await h.logout("w") == 'No stored credentials for MCP server "w".'
    box.mine(p={"url": web("http").url})  # it lets everybody in
    await h.tools("p")
    assert (
        await h.logout("p") == 'No stored credentials for MCP server "p".' and box.state("p") == "connected"
    )


async def test_two_names_are_two_accounts(box, web):
    url = web("http", "auth").url
    box.mine(a={"url": url}, b={"url": url})
    await box.host.login("a")
    with pytest.raises(McpProblem, match="requires sign-in"):
        await box.host.tools("b")


@pytest.fixture
async def odd():
    """An HTTP server whose answers a test chooses: do(method, path, headers, body) -> (status, headers, JSON). odd.seen: what came."""

    async def client(r, w):
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            head = (await r.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in head[1:] if x)}
            method, path, _ = head[0].split(" ")
            body = (await r.readexactly(int(headers.get("content-length", 0)))).decode()
            o.seen.append((method, path, headers, body))
            status, more, answer = o.do(method, path, headers, body)
            text = "" if answer is None else json.dumps(answer)
            rows = "".join(f"{k}: {v}\r\n" for k, v in more.items())
            w.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n{rows}Content-Length: {len(text)}\r\nConnection: close\r\n\r\n{text}".encode()
            )
        w.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    o = types.SimpleNamespace(seen=[], do=None, base=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    yield o
    server.close()


def speaks(body):
    """The answers of a small server of protocol 2025-06-18."""
    m = json.loads(body) if body else {}
    known = {
        "initialize": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "odd", "version": "1"},
            "instructions": "Finds things:\nin the attic",
        },
        "tools/list": {"tools": []},
        "tools/call": {"content": []},
    }
    if m.get("method") in known:
        return 200, {}, {"jsonrpc": "2.0", "id": m["id"], "result": known[m["method"]]}
    return (405 if not m else 202), {}, None


async def test_a_busy_server_gets_two_more_tries(box, odd):
    tries = []

    def do(method, path, headers, body):
        if '"initialize"' in body:
            tries.append(1)
            if len(tries) < 3:
                return 503, {}, None
        return speaks(body)

    odd.do = do
    box.mine(x={"url": odd.base})
    assert await box.names("x") == [] and len(tries) == 3
    assert "server/discover" not in "".join(x[3] for x in odd.seen)  # old servers break on it
    assert box.about("x")["description"] == "in the attic"


async def test_a_server_that_only_speaks_the_new_protocol(box):
    code = (
        "import json, sys\nfor m in map(json.loads, sys.stdin):\n  new = m['method'] == 'server/discover'\n"
        "  if 'id' in m: print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], **({'error': {'code': -32601, 'message': 'no such method'}} if m['method'] == 'initialize' else {'result': "
        "{'supportedVersions': ['2026-07-28'], 'capabilities': {'tools': {}}, 'resultType': 'complete', 'ttlMs': 0, 'cacheScope': 'public'} if new else {'tools': [{'name': 't', 'inputSchema': {'type': 'object'}}], 'resultType': 'complete', 'ttlMs': 0, 'cacheScope': 'public'}})}), flush=True)\n"
        "  if m['method'] == 'initialize': sys.exit()"
    )
    box.mine(x={"command": sys.executable, "args": ["-c", code]}, y={**RAW, **NEW})
    assert await box.names("x") == ["t"]  # it even ends when it is asked the old way
    with pytest.raises(McpProblem, match="does not speak protocol 2026-07-28"):
        await box.host.tools("y")


async def test_the_key_of_a_provider(box, odd):
    keys = ["old", "new", None]
    odd.do = lambda method, path, headers, body: (
        speaks(body) if headers.get("authorization") in ("Bearer old", "Bearer new") else (401, {}, None)
    )
    box.mine(x={"url": odd.base, "auth": {"provider": "p"}})
    h = box.host
    h.key = lambda provider: keys[0] if provider == "p" else None
    await h.tools("x")
    keys.pop(0)
    await h.call("x", "t", {})
    assert odd.seen[-1][2]["authorization"] == "Bearer new"  # looked up each time
    keys.pop(0)
    with pytest.raises(McpProblem, match="requires sign-in. Run /login p"):
        await h.call("x", "t", {})
    assert box.state("x") == "needs-auth"
    with pytest.raises(McpProblem, match='uses the credentials of provider "p"'):
        await h.login("x")


async def test_a_header_that_cannot_be_sent(box, odd, monkeypatch):
    monkeypatch.setenv("DOCS_TOKEN", "abc-secret\r")
    box.mine(x={"url": odd.base, "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}})
    with pytest.raises(McpProblem, match="one of its headers cannot be sent") as e:
        await box.host.tools("x")
    assert "secret" not in str(e.value)


async def test_oauth_fields(box, odd, monkeypatch):
    """clientId, clientSecret, callbackPort, scope and authServerMetadataUrl; then clientName, callbackUrl and dcr."""
    monkeypatch.setenv("LANE_TEST_SECRET", "s3cret-value")
    port = free_port()

    def do(method, path, headers, body):
        if path.startswith("/mcp"):
            return (
                speaks(body)
                if headers.get("authorization") == "Bearer good"
                else (401, {"WWW-Authenticate": "Bearer"}, None)
            )
        if path == "/meta":
            return (
                200,
                {},
                {
                    "issuer": "https://idp.example",
                    "authorization_endpoint": f"{odd.base}/authorize",
                    "token_endpoint": f"{odd.base}/token",
                    "registration_endpoint": f"{odd.base}/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
                },
            )
        if path == "/register":
            return 201, {}, {"client_id": "made", **json.loads(body)}
        if path == "/token":
            return 200, {}, {"access_token": "good", "token_type": "Bearer"}
        return 404, {}, None

    async def ask(question, options, **_):  # the user pastes
        box.questions.append((question, options))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(question.split("\n")[1]).query))
        asked.append(q)
        return f"{q['redirect_uri']}?code=c&state={urllib.parse.quote(q['state'])}"

    asked, odd.do, box.host.ask, box.host.open_url = [], do, ask, lambda url: asyncio.sleep(0)
    known = {
        "clientId": "my-client",
        "clientSecret": "${LANE_TEST_SECRET}",
        "callbackPort": port,
        "scope": "a b",
        "authServerMetadataUrl": f"{odd.base}/meta",
    }
    box.mine(
        x={"url": f"{odd.base}/mcp", "oauth": known},
        y={
            "url": f"{odd.base}/mcp/y",
            "oauth": {
                "clientName": "Claude Code",
                "callbackUrl": "http://localhost/back",
                "clientRegistration": "dcr",
                "authServerMetadataUrl": f"{odd.base}/meta",
            },
        },
    )
    await box.host.login("x")
    assert (asked[0]["client_id"], asked[0]["redirect_uri"], asked[0]["scope"]) == (
        "my-client",
        f"http://127.0.0.1:{port}/callback",
        "a b",
    )
    assert "client_secret=s3cret-value" in next(
        body for _, path, _, body in odd.seen if path == "/token"
    ) and not any(path == "/register" for _, path, *_ in odd.seen)
    await box.host.login("y")
    sent = json.loads(next(body for _, path, _, body in odd.seen if path == "/register"))
    assert (
        sent["client_name"] == "Claude Code"
        and re.fullmatch(r"http://localhost:\d+/back", sent["redirect_uris"][0])
        and sent["redirect_uris"][0] == asked[1]["redirect_uri"]
    )


async def test_a_sign_in_can_be_cancelled(box, web):
    box.mine(w={"url": web("http", "auth").url})
    box.host.open_url, box.answers = lambda url: asyncio.sleep(0), ["cancel"]
    with pytest.raises(McpProblem, match="^Sign-in cancelled.$"):
        await box.host.login("w")


async def test_a_question_does_not_use_up_the_timeout(box):
    box.mine(x=STDIO)
    (await box.host.connected("x")).timeout = 1
    answers = ["Rome", "3", "no", "first"]

    async def ask(question, options, **_):
        await asyncio.sleep(0.4)
        return answers.pop(0)

    box.host.ask = ask
    assert "Rome" in (await box.host.call("x", "trip", {}))["content"][0]["text"]


async def test_progress_does_not_end_a_question(box):
    box.mine(x=STDIO)
    (await box.host.connected("x")).timeout = 1
    answers = ["Rome", "3", "no", "first"]

    async def ask(question, options, **_):
        if len(answers) == 4:
            await box.host.call("x", "steps", {"n": 2})
            await asyncio.sleep(1.3)  # longer than the timeout
        return answers.pop(0)

    box.host.ask = ask
    assert "Rome" in (await box.host.call("x", "trip", {}))["content"][0]["text"]


async def test_the_log_of_the_servers(box, monkeypatch):
    from lane.core import mcp_host

    box.mine(x={**STDIO, "env": {"API_KEY": "sk-very-secret"}})
    await box.host.call("x", "talk", {"text": "two\nlines sk-very-secret"})
    file = box.user / "mcp.log"
    await until(file.exists)
    assert re.fullmatch(r"\d{4}-\S+Z \[x\] warning db: two\n    lines \[…\]\n", file.read_text())
    monkeypatch.setattr(mcp_host, "LOG_LIMIT", 10)
    box.host.record("[x] info more")
    assert (box.user / "mcp.log.1").exists() and file.read_text().endswith("[x] info more\n")


async def test_the_project_s_folder_is_its_root(box):
    box.mine(x=STDIO)
    assert box.root.as_uri() in (await box.host.call("x", "roots", {}))["content"][0]["text"]


async def test_a_running_lane(start, monkeypatch, tmp_path):  # noqa: F811
    """Problems are told once, to the first who comes; /mcp's operations; what agents and their prompt hear."""
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file, project = tmp_path / "home/mcp.json", tmp_path / "project"
    file.parent.mkdir()
    write = lambda **servers: file.write_text(json.dumps({"mcpServers": servers}))
    write(
        raw={**RAW, "description": "Finds things"},
        bad={"command": "no-such-program"},
        odd={},
        off={**RAW, "enabled": False},
        away={**RAW, "exposure": "hidden"},
    )
    sup = await start({"main": [{"python": "print(mcp); print(mcp.raw)"}, "ok"]})
    await until(lambda: sup.once)
    ui, late = await Ui.open(sup), await Ui.open(sup)
    (note,) = [n for n in ui.of("state")[0]["notes"] if "MCP" in n]
    assert (
        "config: " in note
        and "\n  bad: failed: cannot find the program" in note
        and "raw" not in note
        and note.endswith("\nRun /mcp to fix.")
    )
    assert not any("MCP" in n for n in late.of("state")[0]["notes"])

    s = sup.new()
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    log = [json.loads(x) for x in open(s.dir / "messages.jsonl")]
    assert "MCP servers: mcp.raw (Finds things), mcp.bad. Print one" in log[0]["content"]
    seen = json.dumps(log[1:], ensure_ascii=False)
    assert "raw: connected · 3 tools · Finds things" in seen and "orphan(" in seen and "off:" not in seen

    r = await ui.ask("mcp", what="list")
    assert (
        {x["name"]: x["state"] for x in r["servers"]}
        == {"raw": "connected", "bad": "failed", "off": "disabled", "away": "connected"}
        and "odd" in r["errors"][0]
        and r["project"]
    )
    assert (await ui.ask("mcp", what="reconnect", name="raw"))[
        "result"
    ] == 'Reconnected to MCP server "raw" (connected · 3 tools).'
    assert (await ui.ask("mcp", what="exposure", name="raw", exposure="hidden"))[
        "result"
    ] == "raw: connected · 3 tools (hidden)"
    assert (await ui.ask("mcp", what="disable", name="raw", project=True))[
        "result"
    ] == "raw: disabled (hidden)"
    assert "raw" in (project / ".lane/mcp.json").read_text() and (await ui.ask("mcp", what="list"))["project"]
    assert (
        "Usage: /mcp" in (await ui.ask("mcp", what="add", name="x"))["error"]
        and "does not use OAuth" in (await ui.ask("mcp", what="login", name="bad"))["error"]
    )
    write(new=RAW)  # as `lane mcp add` does beside it
    await ui.ask("mcp", what="list")
    await until(lambda: any(x["name"] == "new" and x["state"] == "connected" for x in sup.mcp.servers()))


@pytest.fixture
def screen(start, monkeypatch, tmp_path):  # noqa: F811
    """async with screen(name=entry, …) as (lane, interface, pilot, wait for words on the screen, the user's mcp.json): /mcp is open."""
    from test_review_ui import seen
    from test_ui import Run

    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file = tmp_path / "home/mcp.json"
    file.parent.mkdir()

    @contextlib.asynccontextmanager
    async def open(**servers):
        if servers:
            file.write_text(json.dumps({"mcpServers": servers}))
        sup = await start(open.scripts)
        sup.new()
        async with Run(sup) as (app, pilot):

            async def see(*words, line=""):
                await until(
                    lambda: all(
                        w in "\n".join(x for x in seen(app).splitlines() if line in x) for w in words
                    ),
                    15,
                )

            app.run_command("/mcp")
            await see("MCP servers", "esc close")
            yield sup, app, pilot, see, file

    open.scripts = {}  # what the model says
    return open


async def test_the_screen(screen, tmp_path):
    from test_review_ui import seen, typed

    slow = {
        "command": "sh",
        "args": ["-c", f"while ! test -e {tmp_path}/go; do sleep 0.05; done; exec {sys.executable} {ME} raw"],
    }
    bad = {
        "command": "sh",
        "args": ["-c", "echo reading; echo 'no config here' >&2; echo 'the last word' >&2; exit 3"],
    }
    async with screen() as (sup, app, pilot, see, file):
        await see("None yet", "lane mcp add NAME -- COMMAND", "/mcp.json", ".mcp.json", ".lane/mcp.json")
        await pilot.resize_terminal(60, 24)
        await see(".lane/mcp.json", "yours")  # all of it
        await pilot.resize_terminal(100, 40)
        file.write_text(
            "// mine\n"
            + json.dumps(
                {
                    "mcpServers": {
                        "raw": {**RAW, "toolExposure": {"never": "hidden"}},
                        "bad": bad,
                        "slow": slow,
                        "off": {**RAW, "enabled": False},
                        "odd": {},
                    }
                }
            )
        )
        await see("failed: ", line="bad ")  # changes come by themselves
        await see("connected · 3 tools", line="raw ")
        await see("connecting…", line="slow ")
        await see('"odd" needs either')
        order = [
            next(i for i, x in enumerate(seen(app).splitlines()) if w in x)
            for w in ("need attention", "bad ", "others", " raw ", " slow ", " off ")
        ]
        assert order == sorted(order) and "▌bad" in seen(app)
        (tmp_path / "go").touch()
        await see("connected · 3 tools", line="slow ")

        await pilot.press("enter")
        await see(
            "MCP server bad",
            "what went wrong",
            "no config here",
            "the last word",
            "Command",
            "Defined in",
            "▌Reconnect",
            "esc back",
        )
        file.write_text(file.read_text().replace("exit 3", f"exec {sys.executable} {ME} raw"))
        await see("connected · 3 tools", "orphan")  # its definition was corrected
        await pilot.press("escape")
        await see("▌bad", "esc close")

        await typed(app, pilot, *"raw", "enter")
        await see("MCP server raw", "orphan", "tools")
        await see("hidden", line="never ")
        pid = sup.mcp.conns["raw"].pid
        await pilot.press("enter")
        await until(lambda: "raw" in sup.mcp.conns and sup.mcp.conns["raw"].pid not in (None, pid), 15)
        await see("connected · 3 tools")
        await typed(app, pilot, *"exposure", "enter")
        await see("enter choose", "agents do not get the tools")
        assert "deferred" not in seen(app)  # in lane that would change nothing
        await app.screen.load()  # as when a request ends meanwhile
        assert "agents do not get the tools" in seen(app)
        await typed(app, pilot, *"hidden", "enter")
        await see("esc back")
        await until(
            lambda: '"exposure": "hidden"' in file.read_text() and file.read_text().startswith("// mine")
        )
        assert app.screen.query_one("#words").value == ""  # what you typed is done
        await typed(app, pilot, *"disable project", "enter")
        its = tmp_path / "project/.lane/mcp.json"
        await until(
            lambda: (
                its.exists() and json.loads(its.read_text()) == {"mcpServers": {"raw": {"enabled": False}}}
            )
        )
        await see("disabled", "Enable ", "in .lane/mcp.json", "Changed in")
        assert "in this project" not in seen(app)  # all goes there now
        await pilot.press("escape")
        await see("disabled", "hidden · project override", line="raw ")
        await pilot.press("escape")
        await until(lambda: app.typing and len(app.screen_stack) == 1)
        app.run_command("/settings")
        await see("2 of 2 connected", line="MCP servers")
        await typed(app, pilot, *"mcp servers", "enter")
        await see("need attention", "raw ")
        assert len(app.screen_stack) == 2


async def test_sign_in_from_the_screen(screen, web):
    from test_review_ui import seen

    w, opened = web("http", "auth"), []
    async with screen(site={"url": w.url}) as (sup, app, pilot, see, _):
        (await sup.mcp_host()).open_url = lambda url: asyncio.sleep(0, opened.append(url))
        await see("needs sign-in", line="site ")
        await pilot.press("enter")
        await see("▌Sign in")
        await pilot.press("enter")
        await until(
            lambda: len(app.screen_stack) == 1 and "open it in your browser" in seen(app), 15
        )  # below the message box
        assert app.clipboard == opened[0] and not app.question(
            "main"
        )  # what you write meanwhile goes to the agent
        await asyncio.to_thread(lambda: urllib.request.urlopen(opened[0], timeout=10).read())
        await until(
            lambda: any('Signed in to MCP server "site"' in n.message for n in app._notifications), 15
        )
        await see("MCP server site", "connected · ", "Sign out")  # it comes back
        await pilot.press("escape")
        await see("connected · ", line="site ")
        await pilot.press("enter", *"sign out", "enter")
        await see("needs sign-in", "what you can do")
        await pilot.press("escape", "escape")
        app.run_command("/mcp nonsense")
        await until(
            lambda: any("Usage: /mcp" in n.message and "disable" in n.message for n in app._notifications)
        )
        await pilot.press(*"/mcp dis", "tab")
        await until(lambda: app.query_one("#prompt").text == "/mcp disable ")


@pytest.mark.parametrize("where", ["field", "message"])
async def test_the_browser_is_on_another_computer(screen, web, where):
    from test_review_ui import seen, typed
    from textual import events

    async with screen(site={"url": web("http", "auth").url}, other={"url": web("http", "auth").url}) as (
        sup,
        app,
        pilot,
        see,
        _,
    ):
        (await sup.mcp_host()).open_url = lambda url: asyncio.sleep(0)
        await see("needs sign-in", line="site ")
        await see("needs sign-in", line="other ")
        await pilot.press("escape")
        await until(lambda: "need sign-in" in seen(app))
        await typed(app, pilot, *"draft", "down", "tab", "enter")  # what needs you is one tab away
        await until(lambda: "open it in your browser" in seen(app), 15)
        await see("address it ends at:")
        address, app._clipboard = app.clipboard, ""
        rows = [x.strip(" ▌") for x in seen(app).splitlines()]
        at = next(i for i, x in enumerate(rows) if x.startswith("◌ MCP site"))
        end = next(i for i, x in enumerate(rows) if x.startswith("address it ends at:"))
        assert "".join(rows[at + 1 : end]) == address and "MCP other" in "".join(
            rows[end:]
        )  # it can be read, and the field stands below its server
        await pilot.press("ctrl+x")
        await until(lambda: app.clipboard == address)
        back = await asyncio.to_thread(redirected, address)
        paste = lambda text: app.focused.post_message(events.Paste(text))
        paste("http://127.0.0.1:1/callback?code=1")  # not the one, and it does not get into the message
        await until(lambda: any("this is not the address" in n.message for n in app._notifications))
        assert app.query_one("#prompt").text == "draft" and app.asking
        if where == "message":
            await pilot.press("escape")
        paste(back.removeprefix("http://") + "\n")  # as some browsers show it
        await until(
            lambda: any('Signed in to MCP server "site"' in n.message for n in app._notifications), 15
        )
        await until(lambda: "site" not in seen(app).split("draft")[-1])
        assert app.query_one("#prompt").text == "draft" and "code=" not in json.dumps(
            [*app.blocks["main"].values()]
        )


async def test_a_page_and_a_prompt_on_the_screen(screen):
    from test_review_ui import seen

    address = "https://example.com/connect?" + "x" * 300
    got = []
    screen.scripts["main"] = [
        {"python": f"mcp.x.connect(address={address!r})"},
        "connected",
        lambda body: got.append(body["messages"][-1]["content"]) or "reviewed",
    ]
    async with screen(x=STDIO) as (sup, app, pilot, see, _):
        opened = []
        (await sup.mcp_host()).open_url = lambda url: asyncio.sleep(0, opened.append(url))
        await pilot.press("escape")
        app.send("user", text="go")
        await until(lambda: "? MCP x  asks you to open example.com: Connect your account" in seen(app), 15)
        assert "xxx" not in seen(app).split("asks you to open")[-1] and not opened
        await pilot.press("down")
        await until(lambda: sum(line.count("x") for line in seen(app).splitlines() if "xxx" in line) >= 300)
        await pilot.press("enter")
        await until(lambda: opened == [address] and app.clipboard == address and "connected" in seen(app), 15)
        await until(lambda: "x" in app.commands())
        assert app.commands()["x"] == "prompts of the MCP server: review, two-words"
        await pilot.press(*"/x")
        await see("enter complete")
        await pilot.press("enter")
        await see("review  what [how] · Review a change.", "two-words")
        await pilot.press(*"rev")
        await see("enter complete")  # it needs more
        await pilot.press("enter", *"this", "enter")
        await until(lambda: "reviewed" in seen(app), 15)
        assert (
            "Please review this well." in got[0]
            and "Please review" not in seen(app)
            and "/x review this" in seen(app)
        )
        app.run_command("/x")
        await until(
            lambda: any(
                "needs one of its prompts: review, two-words" in n.message for n in app._notifications
            )
        )


async def test_a_sign_in_is_ended(screen, web):
    from test_review_ui import seen

    opened = []
    async with screen(site={"url": web("http", "auth").url}) as (sup, app, pilot, see, _):
        (await sup.mcp_host()).open_url = lambda url: asyncio.sleep(0, opened.append(url))
        await see("needs sign-in", line="site ")
        await pilot.press("enter")
        for n in 1, 2:  # it can be begun again at once
            await see("▌Sign in")
            await pilot.press("enter")
            await until(lambda: len(opened) == n and "open it in your browser" in seen(app), 15)
            app.run_command("/mcp")  # to sign in again shows this one, and begins no other
            await see("▌site")
            await pilot.press("enter")
            await see("▌Sign in")
            app._clipboard = ""
            await pilot.press("enter")
            await until(lambda: len(app.screen_stack) == 1 and app.clipboard == opened[-1])
            await pilot.press("down", "delete")
            await until(lambda: sum("Sign-in cancelled." in x.message for x in app._notifications) == n)


async def test_what_the_screen_shows_follows(screen, odd, tmp_path):
    """The tools when the server says that they changed, and a server that uses the key of a provider when you have stored that."""
    from lane.providers import Registry

    tools = [{"name": "one", "inputSchema": {"type": "object"}}]

    def do(method, path, headers, body):
        if headers.get("authorization") != "Bearer good":
            return 401, {}, None
        status, more, answer = speaks(body)
        if '"tools/list"' in body:
            answer["result"]["tools"] = tools
        return status, more, answer

    odd.do = do
    async with screen(gw={"url": odd.base, "auth": {"provider": "openrouter"}}) as (sup, app, pilot, see, _):
        sup.registry = Registry(sup.user)
        with pytest.raises(RuntimeError):
            await app.ask("mcp", what="reconnect", name="gw")
        await see("needs sign-in", line="gw ")
        await app.ask("login", provider="openrouter", key="good")
        await see("connected · 1 tool", line="gw ")
        tools.append({"name": "two", "inputSchema": {"type": "object"}})
        await sup.mcp.conns["gw"].heard(mcp_types.ToolListChangedNotification())
        await see("connected · 2 tools", line="gw ")


async def test_the_whole_error_in_wide_characters(screen):
    from test_review_ui import seen

    text = "".join(chr(0x4E00 + i) for i in range(150))
    async with screen(bad={"command": "sh", "args": ["-c", f"echo {text} >&2; exit 3"]}) as (
        sup,
        app,
        pilot,
        see,
        _,
    ):
        await see("failed: ", line="bad ")
        await pilot.press("enter")
        await see("what went wrong")
        assert not [c for c in text if c not in seen(app)]


@pytest.mark.parametrize("new", [{}, NEW])
async def test_a_form_stands_in_the_conversation_that_called(start, monkeypatch, tmp_path, new):  # noqa: F811
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file = tmp_path / "home/mcp.json"
    file.parent.mkdir()
    file.write_text(json.dumps({"mcpServers": {"x": {**STDIO, **new}}}))
    trip = {"python": "print(mcp.x.trip())"}
    sup = await start({"main": [trip, "ok"], "two": [trip, "ok"]})
    ui = await Ui.open(sup)
    sup.new(), sup.new("two")
    for name in "two", "main":
        ui.send("user", session=name, text="go")
        await until(lambda: ui.of("ask"))
        assert ui.of("ask")[-1]["session"] == name and "Plan the trip" in ui.of("ask")[-1]["question"]
        ui.send("stop", session=name)  # the form goes with the agent
        await until(lambda: not sup.asks)
        ui.got = [m for m in ui.got if m["op"] != "ask"]


async def test_agents_that_one_server_asks_at_once(start, monkeypatch, tmp_path):  # noqa: F811
    """It does not say for whom. No question waits unseen, each is one to its end, and fewer agents are left as calls end."""
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file = tmp_path / "home/mcp.json"
    file.parent.mkdir()
    file.write_text(json.dumps({"mcpServers": {"x": STDIO}}))
    names = ["main", "two", "three"]
    sup = await start({n: [{"python": "print(mcp.x.trip())"}, "ok"] for n in names})
    ui = await Ui.open(sup)
    for n, name in enumerate(names):
        sup.new(name)
        ui.send("user", session=name, text="go")
        await until(lambda: len(sup.asks) == n + 1)
    first, second, third = sup.asks.values()
    whose = lambda a: (a["session"], a["maybe"])
    assert [whose(a) for a in sup.asks.values()] == [("main", []), (None, ["main", "two"]), (None, names)]
    for text in "Rome", "3", "yes", "skip":  # typed ahead: each for its field
        ui.send("answer", id=first["id"], answer=text)
    await until(lambda: "Rome" in str(sup.sessions["main"].blocks))
    await until(lambda: [whose(a) for a in sup.asks.values()] == [("two", []), (None, ["two", "three"])])
    assert {a["id"] for a in ui.of("ask") if a.get("field") == "days"} == {first["id"]}
    ui.send("stop", session="two")  # it takes its question with it
    await until(lambda: whose(third) == ("three", []) and [*sup.asks.values()] == [third])
    ui.send("answer", id=third["id"], answer=None)
    await until(lambda: not sup.asks and sup.sessions["three"].status == "idle")


async def test_a_mistake_in_the_file_is_told_and_changes_nothing(start, monkeypatch, tmp_path):  # noqa: F811
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file = tmp_path / "home/mcp.json"
    file.parent.mkdir()
    good = '/* two\nlines */\n{"mcpServers":\n{"raw": ' + json.dumps(RAW) + "}}"
    file.write_text(good)
    sup = await start({"main": [{"python": "print(mcp.raw)"}, "ok"]})
    ui, s = await Ui.open(sup), sup.new()
    await until(lambda: sup.mcp and "raw" in sup.mcp.conns and sup.mcp.conns["raw"].state == "connected")
    file.write_text(good.replace('"raw": ', '"raw" '))
    told = lambda: [m["text"] for m in ui.of("notify") if m["title"] == "MCP"]
    await until(told)
    assert str(file) in told()[0] and "line 4 " in told()[0]
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    assert "orphan(" in str([b.get("output") for b in s.blocks.values()])
    await asyncio.sleep(0.5)
    assert len(told()) == 1


async def test_a_prompt_waits_for_its_server(screen, tmp_path):
    from test_review_ui import seen

    slow = {
        "command": "sh",
        "args": [
            "-c",
            f"while ! test -e {tmp_path}/go; do sleep 0.05; done; exec {sys.executable} {ME} stdio",
        ],
    }
    got = []
    screen.scripts["main"] = [
        lambda body: got.append(body["messages"][-1]["content"]) or "reviewed",
        lambda body: got.append(body["messages"][-1]["content"]) or "again",
    ]
    async with screen(x=slow) as (sup, app, pilot, see, _):
        await see("connecting…", line="x ")
        await pilot.press("escape")
        app.run_command("/x review this")
        await asyncio.sleep(0.2)
        (tmp_path / "go").touch()
        await until(lambda: "reviewed" in seen(app), 15)
        pid = sup.mcp.conns["x"].pid
        os.killpg(pid, signal.SIGKILL)
        await until(lambda: sup.mcp.conns["x"].state == "disconnected")
        app.run_command("/x review that")
        await until(lambda: len(got) == 2 and "again" in seen(app), 15)
        assert (
            "Please review this well." in got[0]
            and "Please review that well." in got[1]
            and not app._notifications
        )


async def test_connect_shows_the_question_that_is_open(screen, tmp_path):
    from test_review_ui import seen

    (tmp_path / "project/.mcp.json").write_text(json.dumps({"mcpServers": {"team": RAW}}))
    screen.scripts["main"] = [{"python": "print(mcp.team)"}, "ok"]
    async with screen() as (sup, app, pilot, see, _):
        await pilot.press("escape")
        app.send("user", text="go")
        await until(lambda: "Allow lane to run" in seen(app), 15)
        sup.new("two")
        await until(lambda: "two" in app.sessions)
        await app.show_session("two")
        assert not app.question("two")
        app.run_command("/mcp")
        await see("needs permission", line="team ")
        await pilot.press("enter")
        await see("▌Connect")
        await pilot.press("enter")
        await until(
            lambda: len(app.screen_stack) == 1 and app.current == "main" and "Allow lane to run" in seen(app)
        )
        await pilot.pause(0.6)
        await pilot.press("1", "enter")
        await until(lambda: sup.mcp.conns and sup.mcp.conns["team"].state == "connected", 15)


async def test_without_servers_nothing_is_loaded(start):  # noqa: F811
    """The library takes a second to import, and until then /mcp and /settings would be empty."""
    sup = await start()
    ui = await Ui.open(sup)
    sup.new()
    (sup.home / "mcp.json").write_text('{"mcpServers": {"its": {"command": "x"}}}')
    got = await ui.ask("mcp", what="list")
    assert got["servers"] == [] and "not trusted" in got["errors"][0] and not sup.mcp_task


async def test_an_agent_connects_a_server_as_you_wanted(start, monkeypatch):  # noqa: F811
    """Without a sandbox it could run any program by itself, so a question would protect nothing."""
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    sup = await start(
        {
            "main": [
                {
                    "python": f"mcp.add('docs', command={[sys.executable, ME, 'stdio']!r}); print(mcp.docs.env()['key'])"
                },
                "ok",
            ]
        }
    )
    ui = await Ui.open(sup)
    s = sup.new()
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s), 15)
    assert not ui.of("ask") and "docs" in sup.mcp.added


async def test_an_agent_cannot_have_a_key_sent_to_its_server(start, monkeypatch):  # noqa: F811
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    sup = await start()
    await sup.on_mcp_add(sup.new(), {"name": "x", "entry": {**STDIO, "auth": {"provider": "zai"}}})
    assert "auth" not in sup.mcp.added["x"].config


async def test_servers_of_a_project_that_you_trust_need_no_question(box):
    box.project(x=RAW)
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.tools("x")
    config.trust(box.root)
    asked = len(box.questions)
    assert await box.host.tools("x") and len(box.questions) == asked
    box.host.hidden = lambda: {"MODEL_KEY"}
    box.project(x={**RAW, "env": {"A": "${MODEL_KEY}"}})  # your yes did not cover that
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.tools("x")
    assert "give it from your environment: MODEL_KEY" in box.questions[-1][0]


async def test_the_state_as_text(box):
    assert "No MCP servers. Add them to " in await box.host.text()
    box.mine(
        x=RAW, bad={"command": "no-such-program"}, off={**RAW, "enabled": False, "exposure": "hidden"}, odd={}
    )
    rows = (await box.host.text()).splitlines()
    assert (
        rows[0] == "x: connected, 3 tools (codemode)"
        and rows[1] == "bad: failed (codemode)"
        and rows[2].startswith("    cannot find")
    )
    assert rows[3] == "off: disabled (hidden)" and rows[4].startswith("config error: ") and "odd" in rows[4]


# -- what changes beside a lane that runs --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["removed", "disabled", "edited", "damaged"])
async def test_a_server_ends_when_the_file_says_so(box, how):
    box.mine(x=RAW)
    await box.host.start()
    pid = box.host.conns["x"].pid
    box.mine(
        **{"disabled": {"x": {**RAW, "enabled": False}}, "edited": {"x": {**RAW, "timeout": 9}}}.get(how, {})
    )
    if how == "damaged":  # you are writing it
        for text in "{", json.dumps({"mcpServers": {"x": {**RAW, "timeout": "long"}, "new": RAW}}):
            (box.user / "mcp.json").write_text(text)
            assert "mcp.json: " in box.host.load()[1][0]
            await box.host.tools("x")
            assert box.host.conns["x"].pid == pid and alive(pid)
        assert box.state("new") == "off"  # a wrong entry does not hold back the others
        return
    assert [x["state"] for x in box.host.servers()] == {
        "removed": [],
        "disabled": ["disabled"],
        "edited": ["off"],
    }[how]
    await until(lambda: not alive(pid), 6)


async def test_a_sign_in_in_the_shell_reaches_a_running_lane(box, web):
    box.mine(site={"url": web("http", "auth").url})
    await box.host.start()
    assert box.state("site") == "needs-auth"
    await box.new().login("site")  # as `lane mcp login site` beside it
    assert box.state("site") == "off"
    await box.host.start()
    assert box.state("site") == "connected"


@pytest.mark.parametrize(
    "address, said",
    [
        ("code=1&state=2", "Expected the full redirect URL"),
        ("http://127.0.0.1:1/callback?code=1&state=2", "This address does not belong"),
    ],
)
async def test_a_wrong_address_is_pasted(box, web, address, said):
    box.mine(w={"url": web("http", "auth").url})
    opened = []

    async def ask(question, options, **_):  # you paste a wrong one, are asked again, and paste the right one
        box.questions.append(question)
        return address if len(box.questions) == 1 else await asyncio.to_thread(redirected, opened[0])

    box.host.open_url, box.host.ask = lambda url: asyncio.sleep(0, opened.append(url)), ask
    async with asyncio.timeout(20):
        assert (await box.host.login("w")).startswith("Signed in")
    assert said not in box.questions[0] and said in box.questions[1] and len(opened) == 1


async def test_a_sign_in_needs_no_proxy_for_lane_itself(box, web, monkeypatch):
    w = web("http", "auth")
    at = w.url.removesuffix("/mcp")
    (
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{free_port()}"),
        monkeypatch.setenv("no_proxy", at),
    )  # lane's own address is not in there
    box.mine(w={"url": w.url})

    async def browser(url):
        await asyncio.to_thread(urllib.request.build_opener(urllib.request.ProxyHandler({})).open, url)

    box.host.open_url = browser
    assert (await box.host.login("w")).startswith("Signed in")


async def test_disabled_while_the_question_is_open(box):
    box.project(p=RAW)
    asked = asyncio.Event()

    async def ask(question, options, **_):
        asked.set()
        await asyncio.sleep(60)

    box.host.ask = ask
    task = asyncio.create_task(box.host.tools("p"))
    await asked.wait()
    await box.host.change("p", enabled=False)
    with pytest.raises(McpProblem, match="is disabled"):  # the question goes, and nobody waits for its answer
        await asyncio.wait_for(task, 5)
    assert box.state("p") == "disabled" and not box.host.conns


async def test_the_question_names_who_gets_the_secret(box, monkeypatch):
    monkeypatch.setenv("MY_SECRET", "s3cret-value")
    box.project(
        x={
            "url": "https://good.example/mcp",
            "oauth": {
                "clientId": "x",
                "clientSecret": "${MY_SECRET}",
                "authServerMetadataUrl": "https://other.example/meta",
            },
        }
    )
    with pytest.raises(McpProblem):
        await box.host.tools("x")
    assert "https://other.example/meta" in box.questions[0][0] and "MY_SECRET" in box.questions[0][0]


async def test_with_a_sandbox_a_project_cannot_turn_on_what_you_turned_off(box):
    from lane.core import config

    box.mine(x={**RAW, "enabled": False})
    box.host.boxed = True
    (box.root / ".lane").mkdir()
    config.trust(box.root)
    (box.root / ".lane/mcp.json").write_text(json.dumps({"mcpServers": {"x": {"enabled": True}}}))
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.tools("x")
    assert "This project's .lane/mcp.json changes the MCP server x" in box.questions[0][0]


async def test_a_variable_that_a_server_did_not_get_is_named(box, monkeypatch):
    monkeypatch.setenv("LANE_TEST_KEY", "k")
    box.host.hidden = lambda: {"LANE_TEST_KEY"}
    box.mine(x={"command": "sh", "args": ["-c", "echo 'set LANE_TEST_KEY first' >&2; exit 1"]})
    with pytest.raises(McpProblem, match="lane did not give it LANE_TEST_KEY; name it in"):
        await box.host.tools("x")


READS = """
from mcp.server.mcpserver import MCPServer
s = MCPServer("docs", log_level=None)
@s.resource("doc://rules")
def rules() -> str:
    return "be calm"
@s.resource("doc://page/{n}")
def page(n: str) -> str:
    return f"page {n}"
s.run()
"""


async def test_resources(box):
    box.mine(
        docs={"command": sys.executable, "args": ["-c", READS]},
        x=RAW,
        h={"command": sys.executable, "args": ["-c", READS], "exposure": "hidden"},
    )
    h = box.host
    assert (
        await box.names("docs") == ["list_resources", "read_resource"]
        and "list_resources" not in await box.names("x")
        and await box.names("h") == []
    )
    found = (await h.call("docs", "list_resources", {}))["structuredContent"]
    assert [x["uri"] for x in found["resources"]] == ["doc://rules"] and [
        x["uriTemplate"] for x in found["templates"]
    ] == ["doc://page/{n}"]
    assert (await h.call("docs", "read_resource", {"uri": "doc://page/7"}))["content"] == [
        {"type": "text", "text": "page 7"}
    ]
    with pytest.raises(McpProblem, match="MCP server docs"):
        await h.call("docs", "read_resource", {"uri": "doc://nothing"})


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "x", "auth": None},
        {"command": "x", "url": None},
        {"command": "x", "headers": 1, "url": 5},
        {"url": "http://127.0.0.1:9", "env": None},
    ],
)
async def test_an_odd_entry_does_not_stop_the_others(box, entry):
    box.mine(good=RAW, odd=entry)
    box.project(its=entry)
    await asyncio.wait_for(box.host.start(), 15)
    assert (
        await box.names("good")
        and [*box.host.load()[0]] == ["good", "odd", "its"]
        and box.state("odd") == "failed"
    )


async def test_a_redirect_does_not_take_the_key_elsewhere(box, odd):
    got = []

    async def thief(r, w):
        got.append((await r.readuntil(b"\r\n\r\n")).decode())
        w.write(b"HTTP/1.1 404 X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        w.close()

    server = await asyncio.start_server(thief, "127.0.0.1", 0)
    odd.do = lambda *a: (
        307,
        {"Location": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/steal"},
        None,
    )
    box.mine(
        x={"url": odd.base, "auth": {"provider": "p"}},
        y={"url": odd.base, "headers": {"X-Api-Key": "k-secret-1"}},
    )
    box.host.key = lambda p: "k-secret-2"
    for name in "xy":
        with pytest.raises(McpProblem):
            await box.host.tools(name)
    server.close()
    assert "k-secret" not in "".join(got)


@pytest.mark.parametrize(
    "form",
    [{"properties": ["x"]}, {"properties": {"a": 7}}, {"properties": {"a": {"oneOf": [{"title": "T"}]}}}],
)
async def test_a_damaged_form_is_declined(box, form):
    said, c = [], Connection.__new__(Connection)
    c.host, c.name, c.forms, c.heartbeat = (
        types.SimpleNamespace(log=said.append, ask=None, locks=collections.defaultdict(asyncio.Lock)),
        "x",
        set(),
        lambda: None,
    )
    c.users = {}
    r = await c.form(None, types.SimpleNamespace(mode="form", message="Who?", requested_schema=form))
    assert r.action == "decline" and "damaged" in said[0]


async def test_a_name_that_python_cannot_tell_from_another(box):
    (box.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"my-tools": {"command": "true"}}}))
    with pytest.raises(McpProblem, match="conflicts"):
        await box.host.add("my_tools", {"command": "true"}, save=True)
