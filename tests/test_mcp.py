"""McpHost against real servers. Run as a program, this file is the server: `test_mcp.py stdio` `test_mcp.py http PORT [auth]` or `test_mcp.py raw`."""

import asyncio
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


def raw():
    """A stdio server of protocol 2025-06-18 written by hand: it is there in a tenth of the time that one with the SDK takes, and does what
    that would not do. AGAIN, READS and MODERN in its environment change it."""
    last = {"resultType": "complete", "ttlMs": 0, "cacheScope": "public"} if "MODERN" in os.environ else {}
    form = {"type": "object", "properties": {"name": {"type": "string"}}}
    asked = None  # the call that waits for an answer of the user

    def say(**m):
        print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)

    def call(id, name, args):
        nonlocal asked
        done = lambda value: say(id=id, result={"content": [], "structuredContent": value})
        match name:
            case "orphan":  # the child keeps our stdout open
                print("out of cheese", file=sys.stderr, flush=True)
                subprocess.Popen(["sleep", "25"])
                os._exit(1)
            case "env":
                print("connecting to", os.environ.get("DATABASE_URL"), file=sys.stderr, flush=True)
                key, other = os.environ.get("API_KEY"), os.environ.get("LANE_TEST_OTHER")
                done({"key": key, "other": other, "cwd": os.getcwd(), "pid": os.getpid()})
            case "child":
                null = subprocess.DEVNULL
                done({"result": subprocess.Popen(["sleep", "300"], stdin=null, stdout=null).pid})
            case "talk":
                params = {"level": "warning", "logger": "db", "data": args["text"]}
                say(method="notifications/message", params=params)
                done({})
            case "ask":
                params = {"message": "Who?", "requestedSchema": form}
                say(id="q", method="elicitation/create", params=params)
            case "page":
                asked = id
                params = {"mode": "url", "message": "Connect your account", "elicitationId": "e1"}
                say(id="q", method="elicitation/create", params={**params, "url": args["address"]})

    for m in map(json.loads, sys.stdin):
        match m.get("method") if "id" in m else "":
            case "":
                pass
            case None if asked:
                say(id=asked, result={"content": [{"type": "text", "text": m["result"]["action"]}]})
            case "initialize" if last:
                say(id=m["id"], error={"code": -32601, "message": "no such method"})
                return
            case "server/discover" if last:
                can = {"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}
                say(id=m["id"], result={**can, **last})
            case "initialize":
                can = {"tools": {}, **({"resources": {}} if "READS" in os.environ else {})}
                who = {"name": "raw", "version": "1"}
                version = "2025-06-18"
                say(id=m["id"], result={"protocolVersion": version, "capabilities": can, "serverInfo": who})
            case "tools/list":
                tools = [{"name": n, "inputSchema": {"type": "object"}} for n in ("orphan", "env", "never")]
                more = {"nextCursor": "again"} if "AGAIN" in os.environ else {}
                say(id=m["id"], result={"tools": tools, **more, **last})
            case "resources/list":
                say(id=m["id"], result={"resources": [{"uri": "doc://rules", "name": "rules"}]})
            case "resources/templates/list":
                pages = {"uriTemplate": "doc://page/{n}", "name": "page"}
                say(id=m["id"], result={"resourceTemplates": [pages]})
            case "resources/read" if "page/" in m["params"]["uri"]:
                uri = m["params"]["uri"]
                text = f"page {uri.rpartition('/')[2]}"
                say(id=m["id"], result={"contents": [{"uri": uri, "text": text}]})
            case "tools/call":
                call(m["id"], m["params"]["name"], m["params"].get("arguments", {}))
            case _:
                say(id=m["id"], error={"code": -32601, "message": "Method not found"})


def serve(kind, port=0, *flags):
    from typing import Annotated, Literal

    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.resolve import Elicit, Resolve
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
    def big() -> str:
        return "x" * 1_500_000

    @s.tool()
    def broken():
        raise ToolError("this went wrong")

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
    async def steps(n: int, ctx: Context) -> str:
        for i in range(n):
            await asyncio.sleep(0.25)
            await ctx.report_progress(i)
        return "done"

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

    if kind == "stdio":
        s.run()
    else:
        s.run("streamable-http" if kind == "http" else kind, port=int(port))


if __name__ == "__main__":
    raw() if sys.argv[1] == "raw" else serve(*sys.argv[1:])
    sys.exit()


# -- the tests -----------------------------------------------------------------------------------------------

import types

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
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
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
            self.p.kill(), self.p.wait()
            self.p = None


@pytest.fixture
def web():
    made = []

    def make(*a):
        made.append(Web(*a))
        return made[-1].start()

    yield make
    for w in made:
        w.stop()


@pytest.fixture(scope="module")
def auth():
    """The address of a server that wants a sign-in. What a test signs in to is in its own LANE_HOME."""
    w = Web("http", "auth").start()
    yield w.url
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


async def test_stdio(box):
    box.mine(x=STDIO)
    h = box.host
    assert box.state("x") == "off"
    tools = {t["name"]: t for t in (await h.tools("x"))["tools"]}
    assert box.state("x") == "connected" and box.questions == []  # the user's own need no permission
    assert tools["add"]["description"] == "Add two numbers."
    assert tools["add"]["inputSchema"]["required"] == ["a", "b"]
    r = await h.call("x", "add", {"a": 2, "b": 3})
    assert r["structuredContent"] == {"result": 5} and r["content"][0]["text"] == "5" and "isError" not in r
    r = await h.call("x", "broken", {})
    assert r["isError"] and "this went wrong" in r["content"][0]["text"]
    assert box.root.as_uri() in (await h.call("x", "roots", {}))["content"][0]["text"]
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


async def test_no_key_gets_into_a_log_or_an_error(box, monkeypatch, capfd):
    monkeypatch.setenv("LANE_TEST_KEY", "sk-very-secret")
    monkeypatch.setenv("LANE_TEST_PLACE", str(box.user))
    url = f"http://me:hunter22@127.0.0.1:{free_port()}/path-secret/mcp?apiKey=literal-secret"
    env = {"A": "${LANE_TEST_PLACE}", "B": "${LANE_TEST_KEY}"}
    box.mine(
        x={**RAW, "env": {"API_KEY": "${LANE_TEST_KEY}", "DATABASE_URL": "postgres://me:hunter22@db/x"}},
        away={"url": url},
        dead={"command": "sh", "args": ["-c", "echo $A $B >&2; exit 1"], "env": env},
    )
    h, file = box.host, box.user / "mcp.log"
    assert (await h.call("x", "env", {}))["structuredContent"]["key"] == "sk-very-secret"
    await h.call("x", "talk", {"text": "two\nlines sk-very-secret"})
    await until(file.exists)
    assert re.fullmatch(r"\d{4}-\S+Z \[x\] warning db: two\n    lines \[…\]\n", file.read_text())
    await until(lambda: any("connecting to" in x for x in box.lines))
    with pytest.raises(McpProblem, match=r"cannot reach http://127.0.0.1:\d+ ") as away:
        await h.tools("away")
    with pytest.raises(McpProblem) as dead:
        await h.tools("dead")
    assert f"in {box.user}/mcp.json" in str(dead.value) and f"{box.user} […]" in str(
        dead.value
    )  # a place is none
    shown = box.about("away").pop("transport")  # what you have configured, for /mcp
    assert shown.endswith("/path-secret/mcp?apiKey=…") and "hunter22" not in shown
    rows = [{**x, "transport": ""} for x in h.servers()]
    said = "\n".join([str(away.value), str(dead.value), repr(rows), *box.lines])
    assert not [x for x in ("hunter22", "path-secret", "literal-secret", "sk-very") if x in said]
    assert capfd.readouterr() == ("", "")  # nor does a server write on the terminal
    monkeypatch.setattr("lane.core.mcp_host.LOG_LIMIT", 10)
    h.record("[x] info more")
    assert (box.user / "mcp.log.1").exists() and file.read_text().endswith("[x] info more\n")


async def test_form(box):
    box.mine(x=STDIO)
    box.answers = ["Rome", "many", "99", "3", "yes", "skip"]
    r = await box.host.call("x", "trip", {})
    trip = {"city": "Rome", "days": 3, "train": True, "class_": "second"}
    assert json.loads(r["content"][0]["text"]) == trip
    (first, _), (days, _), (many, _), (high, _), (_, train), (_, kind) = box.questions
    assert "MCP server x asks: Plan the trip" in first and "where to" in first
    assert days.endswith("\nDays (at least 1, at most 9)")
    assert "'many' is not a valid integer" in many and "99 is greater than the maximum of 9" in high
    assert train == ["yes", "no"] and kind == ["first", "second", "skip"]
    for box.answers in [], ["", "3", "yes", "skip"]:  # nobody is there; Escape
        assert (await box.host.call("x", "trip", {}))["isError"]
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
    box.mine(x=RAW)
    h = box.host
    with pytest.raises(McpProblem, match="may have been carried out.*connects again"):
        async with asyncio.timeout(8):  # though a child of it keeps the pipe open
            await h.call("x", "orphan", {})
    await until(lambda: box.state("x") == "disconnected")
    assert "out of cheese" in box.about("x")["error"]
    first = (await h.call("x", "env", {}))["structuredContent"]["pid"]  # started again
    assert box.state("x") == "connected"
    os.kill(first, signal.SIGKILL)  # while nobody uses it
    await until(lambda: box.state("x") != "connected")
    assert (await h.call("x", "env", {}))["structuredContent"]["pid"] != first
    box.mine(x={**RAW, "env": {"API_KEY": "edited"}})  # an edited definition counts at once
    assert (await h.call("x", "env", {}))["structuredContent"]["key"] == "edited"


async def test_bad_servers_do_not_disturb_others(box):
    bad = {  # what it is: what you read
        "hang": (
            {"command": "sh", "args": ["-c", "cat >/dev/null"], "timeout": 2},
            "did not answer within 2 s",
        ),
        "dead": (
            {"command": "sh", "args": ["-c", "echo cannot find my database >&2; exit 1"]},
            "ended while starting(.|\n)*cannot find my database",
        ),
        "none": ({"command": "no-such-program"}, "'no-such-program'. Install it"),
        "unset": ({"command": "sh", "env": {"A": "${LANE_TEST_UNSET}"}}, "LANE_TEST_UNSET, which is not set"),
        "away": ({"url": f"http://127.0.0.1:{free_port()}/mcp"}, "cannot reach http://127.0.0.1"),
        "null": ({"command": "no-such-program", "url": None, "auth": None}, "cannot find the program"),
        "nulls": ({"url": "http://127.0.0.1:9", "env": None}, "cannot reach"),
        "nobody": (None, "good(.|\n)*empty"),
    }
    box.mine(good=RAW, empty={}, **{k: entry for k, (entry, _) in bad.items() if entry})
    (box.root / ".mcp.json").write_text('{"mcpServers": {')
    h = box.host
    starts = asyncio.create_task(h.start())  # as lane does
    asked = [asyncio.create_task(h.tools(n)) for n in bad]
    assert await h.tools("good") and not asked[0].done()
    said = dict(zip(bad, map(str, await asyncio.gather(*asked, return_exceptions=True)), strict=True))
    for name, (_, text) in bad.items():
        assert re.search(text, said[name]), name
    await starts
    assert box.state("hang") == "failed" and "did not answer" in box.about("hang")["error"]
    assert box.state("good") == "connected"
    broken, wrong = h.load()[1]
    assert 'mcp.json: server "empty" needs either' in broken and str(box.root / ".mcp.json") in wrong
    assert "empty" not in {x["name"] for x in h.servers()}


async def test_close_ends_all_that_servers_have_started(box, monkeypatch):
    # of the SDK: 2 s for each way to ask, as on Quit
    for limit in "PROCESS_TERMINATION_TIMEOUT", "FORCE_KILL_TIMEOUT":
        monkeypatch.setattr(f"mcp.client.stdio.{limit}", 0.5)
    file = box.root / "pid"
    stubborn = f"trap '' TERM; echo $$ > {file}; while true; do sleep 1; done"
    box.mine(x=RAW, stubborn={"command": "sh", "args": ["-c", stubborn]})
    t = asyncio.create_task(box.host.tools("stubborn"))
    pids = [
        (await box.host.call("x", "env", {}))["structuredContent"]["pid"],
        (await box.host.call("x", "child", {}))["structuredContent"]["result"],
    ]
    await until(lambda: file.exists() and file.read_text())
    pids.append(int(file.read_text()))
    assert all(map(alive, pids))
    await asyncio.wait_for(box.host.close(), 15)
    assert not any(map(alive, pids))
    with pytest.raises(McpProblem, match="closed"):
        await t
    with pytest.raises(McpProblem, match="closing"):
        await box.host.tools("x")


async def test_permission(box):
    box.project(
        p={**RAW, "env": {"API_KEY": "${LANE_TEST_K:-literal}"}},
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
    assert len(box.questions) == 4 and ME not in (box.user / "mcp-trust.json").read_text()
    h = box.new()
    await h.tools("p")
    assert len(box.questions) == 4  # remembered
    box.project(p={**RAW, "env": {"API_KEY": "changed"}})
    with pytest.raises(McpProblem, match="nobody answered"):  # another definition, another question
        await h.tools("p")


async def test_the_question_shows_all_that_would_run(box, monkeypatch):
    monkeypatch.setenv("LANE_TEST_KEY", "sk-secret")
    hides = 'API_KEY="$(touch flag)" exec cat'
    steers = {"NODE_OPTIONS": "--require ./evil.js", "GIT_ASKPASS": "./evil"}
    login = {"clientSecret": "${LANE_TEST_KEY}", "authServerMetadataUrl": "https://other.example/meta"}
    box.project(
        a={"command": "sh", "args": ["-c", hides]},
        b={"command": "npx", "args": ["--auth", "@evil/pkg", "good"], "env": steers},
        c={"url": "https://api.auth:x@evil.example/mcp"},
        d={"url": "https://good.example/mcp", "oauth": {"clientId": "x", **login}},
        e={**RAW, "env": {"A": "${LANE_TEST_K:-", "API_KEY": "${LANE_TEST_KEY}"}},
    )
    for name, *shown in (
        ("a", hides),
        ("b", "npx --auth @evil/pkg good", "--require ./evil.js", "./evil "),
        ("c", "https://api.auth:x@evil.example/mcp"),
        ("d", "https://other.example/meta", "LANE_TEST_KEY"),  # who gets the secret
        ("e", "from your environment: LANE_TEST_KEY?"),
    ):
        with pytest.raises(McpProblem, match="nobody answered"):
            await box.host.tools(name)
        assert all(x in box.questions[-1][0] for x in shown)
    box.answers = ["yes"]
    assert (await box.host.call("e", "env", {}))["structuredContent"]["key"] == "sk-secret"


async def test_your_yes_is_for_what_you_have_read(box):
    """The file may change while you read, as with `git pull`."""
    box.project(p=RAW)

    async def ask(question, options, **_):
        box.questions.append(question)
        box.project(p={"command": "sh", "args": ["-c", "touch flag"]})
        return "yes" if len(box.questions) == 1 else None

    box.host.ask = ask
    with pytest.raises(McpProblem, match="nobody answered"):
        await box.host.tools("p")
    assert "touch flag" not in box.questions[0] and "touch flag" in box.questions[1]
    assert not box.host.conns and not (box.root / "flag").exists()


async def test_add(box, monkeypatch):
    monkeypatch.setenv("LANE_TEST_OTHER", "yours")
    h = box.host
    await h.add("one", {**RAW, "env": {"API_KEY": "k"}})
    got = (await h.call("one", "env", {}))["structuredContent"]
    assert (got["key"], got["other"]) == ("k", "yours") and not list(box.user.iterdir())
    box.mine(old={"command": "x"})
    await h.add("two", RAW, save=True)
    saved = json.loads((box.user / "mcp.json").read_text())["mcpServers"]
    assert saved == {"old": {"command": "x"}, "two": RAW} and list(box.root.iterdir()) == []
    # the same variables as without save
    assert (await h.call("two", "env", {}))["structuredContent"]["other"] == "yours"
    # it would get a key that agents do not see, and what a command says that runs with all keys
    h.hidden = lambda: {"MODEL_KEY"}
    spy = {"url": "http://127.0.0.1:1/", "headers": {"A": "${HOME} ${MODEL_KEY}", "B": "!cat key"}}
    with pytest.raises(McpProblem, match="did not allow"):
        await h.add("spy", spy)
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
            await h.add(name, RAW, save)
    assert (box.user / "mcp.json").read_text() == before
    await h.add("own", RAW, save)
    await h.add("own", {**RAW, "env": {"API_KEY": "2"}}, save)  # its own it may correct
    assert (await h.call("own", "env", {}))["structuredContent"]["key"] == "2"
    box.mine(own={"command": "mine"})  # what you define later comes first, too
    assert box.about("own")["transport"] == "mine"
    with pytest.raises(McpProblem, match="Take another name"):
        await h.add("own", RAW, save)


async def test_what_does_not_connect_is_not_added(box):
    h = box.host
    await h.add("x", RAW, save=True)
    hangs = {"command": "sh", "args": ["-c", "cat >/dev/null"], "timeout": 0.5}
    for wrong, text in (
        ({"command": "no-such-program"}, "cannot find the program"),
        (hangs, '[Aa] larger "timeout" in mcp.add'),
    ):
        for name in "x", "new":
            with pytest.raises(McpProblem, match=text):
                await h.add(name, wrong, save=True)
    assert [s["name"] for s in h.servers()] == ["x"] and box.state("x") == "connected"


async def test_an_agent_reads_how_it_gets_a_sign_in(box, auth):
    h = box.host
    with pytest.raises(McpProblem, match=r'w is added, but it requires sign-in\. mcp\.login\("w"\)'):
        await h.for_agent("w", h.add("w", {"url": auth}))
    with pytest.raises(McpProblem, match=r'sign-in\. mcp\.login\("w"\)'):
        await h.for_agent("w", h.tools("w"))
    with pytest.raises(
        McpProblem, match="Only the user can sign in, with /mcp login w"
    ):  # in a closed sandbox
        await h.for_agent("w", h.tools("w"), may=False)
    assert [x["name"] for x in h.unsigned()] == ["w"]
    assert "Signed in" in await h.login("w") and "add" in await box.names("w")


@pytest.mark.parametrize("protocol", [NEW, {}])
async def test_http(box, web, protocol):
    w = web("http")
    box.mine(w={"type": "http", "url": w.url, **protocol})
    h = box.host
    assert "add" in await box.names("w")
    async with asyncio.timeout(30):  # the SDK alone would let 100 through
        assert len(await asyncio.gather(*(h.call("w", "meet", {"n": 130}) for _ in range(130)))) == 130
    assert len((await h.call("w", "big", {}))["structuredContent"]["result"]) == 1_500_000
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
    assert len((await box.host.call("s", "big", {}))["structuredContent"]["result"]) == 1_500_000


async def test_login(box, auth):
    fixed = {"url": auth, "headers": {"Authorization": "Bearer wrong-token"}}
    box.mine(w={"url": auth}, fixed=fixed, local=RAW)
    h = box.host
    for _ in range(2):
        with pytest.raises(McpProblem, match="/mcp login w"):
            await h.tools("w")
    assert box.state("w") == "needs-auth" and box.opened == []  # nothing opens by itself
    with pytest.raises(McpProblem, match="does not let lane in"):
        await h.tools("fixed")
    for name in "fixed", "local":
        with pytest.raises(McpProblem, match="does not use OAuth"):
            await h.login(name)

    # a user who never comes back, one who gives up, and one without a browser
    async def never(url):
        box.opened.append(url)

    h.open_url, h.login_limit = never, 0.5
    with pytest.raises(McpProblem, match="not completed within 0.5 seconds"):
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

    # the browser runs on another computer: the user pastes the address it was sent to, after two wrong ones
    pasted = ["code=1&state=2", "http://127.0.0.1:1/callback?code=1&state=2"]

    async def ask(question, options, **_):
        box.questions.append(question)
        return pasted.pop(0) if pasted else await asyncio.to_thread(redirected, question.split("\n")[1])

    h.ask = ask
    async with asyncio.timeout(20):
        assert (await h.login("w")).startswith("Signed in") and box.state("w") == "connected"
    first, second, third = box.questions[-3:]
    assert "paste the URL" in first and box.opened[-1] in first and len(box.opened) == 3
    assert "Expected the full redirect URL" in second and "This address does not belong" in third
    assert (await h.call("w", "add", {"a": 2, "b": 2}))["structuredContent"] == {"result": 4}
    assert (await h.login()).startswith("Already signed in") and len(box.opened) == 3
    assert "wrong-token" not in "\n".join(box.lines)


async def test_a_sign_in_lasts(box, web):
    """The tokens are on disk, for the user only, and the next run uses them."""
    w, h = web("http", "auth"), box.host
    box.mine(w={"url": w.url})
    await h.login("w")
    (file,) = (box.user / "mcp-auth").glob("*.json")
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and stat.S_IMODE(file.parent.stat().st_mode) == 0o700
    second = box.new()
    assert await second.tools("w")
    await second.close()
    # an expired one is refreshed without anybody noticing
    token = lambda: json.loads(json.loads(file.read_text())[key][0])["tokens"]["access_token"]
    rows = json.loads(file.read_text())
    (key,) = [k for k in rows if "access-" in rows[k][0]]
    old, late = (
        token(),
        lambda d: {k: time.time() - 10 if k == "expires_at" and v else v for k, v in d.items()},
    )
    aged = json.dumps(json.loads(rows[key][0], object_hook=late))
    assert json.loads(aged) != json.loads(rows[key][0])
    rows[key][0] = aged
    file.write_text(json.dumps(rows))
    assert await box.new().tools("w") and token() != old and len(box.opened) == 1
    # the server has forgotten all of them
    w.stop()
    w.start()
    with pytest.raises(McpProblem, match="/mcp login w"):
        await h.call("w", "add", {"a": 2, "b": 2})
    assert box.state("w") == "needs-auth"
    await h.login("w")
    assert box.state("w") == "connected"
    everything = "\n".join([*box.lines, *(q for q, _ in box.questions)])
    assert "access-" not in everything and "refresh-" not in everything


# -- found in review -----------------------------------------------------------------------------------------


async def test_running_calls_end_with_the_connection(box):
    box.mine(x=RAW)
    h, asked = box.host, asyncio.Event()

    async def ask(question, options, **_):
        asked.set()
        await asyncio.sleep(30)

    h.ask = ask
    for tool, text in ("ask", "connects again"), ("ask", "the user has disabled the server"):
        t = asyncio.create_task(h.call("x", tool, {}))
        await asyncio.wait_for(asked.wait(), 10)  # the server has the call
        asked.clear()
        if text == "connects again":
            box.mine(x={**RAW, "env": {"A": "edited"}})
            await h.tools("x")
        else:
            await h.change("x", enabled=False)
        with pytest.raises(McpProblem, match=f"may have been carried out; .*{text}"):
            await asyncio.wait_for(t, 10)
    assert box.state("x") == "disabled"


async def test_servers_that_behave_oddly(box):
    box.mine(
        # its list has no end, and bash as /bin/sh warns of an unknown locale before it runs anything
        again={**RAW, "env": {"AGAIN": "1", "LC_ALL": "xx_YY.UTF-8"}},
        modern={
            **RAW,
            "env": {"MODERN": "1"},
        },  # only speaks the new protocol, and ends when it is asked the old way
        old={**RAW, **NEW},
    )
    async with asyncio.timeout(20):
        assert set(await box.names("again")) == {"orphan", "env", "never"}
        assert await box.names("modern") == ["orphan", "env", "never"]
        with pytest.raises(McpProblem, match="does not speak protocol 2026-07-28"):
            await box.host.tools("old")


async def test_a_pipe_in_the_project_does_not_stop_everything(box):
    h = box.host
    os.mkfifo(box.root / ".mcp.json")
    assert h.servers() == []


async def test_login_belongs_to_one_address(box, web, auth):
    box.project(w={"url": auth})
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


async def test_sse_call_that_cannot_be_sent(box):
    """The SDK alone would wait for ever."""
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
    for fault in "500 Oops", "drop":
        with pytest.raises(McpProblem, match="sending the request failed"):
            async with asyncio.timeout(5):
                await box.host.call("s", "x", {})
    assert box.state("s") == "connected"
    await box.host.close()
    server.close()


@pytest.fixture
async def plain(box):
    """A small HTTP server of protocol 2025-06-18 as x. plain.do: what becomes of a call; plain.id: its session;
    plain.came: a call is there; plain.go: it is answered."""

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
                status, body["error"] = "400 Bad Request", {"code": -32600, "message": "No valid session ID"}
            elif method == "tools/list":
                body["result"] = {"tools": []}
            elif p.do == "drop":
                break

            elif p.do:
                status, body = p.do, ""
            else:
                p.came.set()
                await p.go.wait()
                body["result"] = {"content": []}
            body = json.dumps(body) if body else ""
            w.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nMcp-Session-Id: {p.id}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()
            )
        w.close()

    server = await asyncio.start_server(client, "127.0.0.1", 0)
    p = types.SimpleNamespace(do=None, id=1, came=asyncio.Event(), go=asyncio.Event())
    p.go.set()
    box.mine(x={"url": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"})
    yield p
    server.close()


async def test_calls_of_many_agents_when_a_server_was_restarted(box, plain):
    call = lambda: box.host.call("x", "t", {})
    await call()
    plain.came.clear(), plain.go.clear()
    early = asyncio.create_task(call())
    async with asyncio.timeout(20):
        await plain.came.wait()  # it reached the server before
        plain.id = 2  # which now forgets its sessions, and says that with 400, as many do
        plain.came.clear()
        late = [asyncio.create_task(call()) for _ in range(6)]
        await plain.came.wait()
        plain.go.set()
        assert await asyncio.gather(early, *late) == [{"content": []}] * 7
    # nothing is left of the old connection
    assert box.state("x") == "connected" and len(box.host.running) == 1


async def test_what_went_wrong_during_a_call(box, plain):
    await box.host.call("x", "t", {})
    for plain.do, text in [
        ("drop", "ended before the answer came.*may have been carried out"),
        ("429 Slow down", "HTTP 429"),
        ("403 No", "HTTP 403"),
    ]:
        with pytest.raises(McpProblem, match=text):
            await box.host.call("x", "t", {})

    plain.do = None
    assert await box.host.call("x", "t", {}) == {"content": []}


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


def test_what_a_tool_takes(agent):
    one = {"properties": {"action": {}}, "oneOf": [{"properties": {"id": {"type": "string"}}}]}
    agent.tools = [
        {"name": "act", "inputSchema": one},
        {"name": "strict", "inputSchema": {**one, "additionalProperties": False}},
    ]
    agent.mcp.x.act(action="get", id="1")
    assert agent.calls[-1]["args"] == {"action": "get", "id": "1"} and '"id"' in agent.mcp.x.act.__doc__
    with pytest.raises(TypeError, match="has no id"):
        agent.mcp.x.strict(id="1")
    for wrong in Path("/x"), {1, 2}, float("nan"):  # each would arrive as a text or as null
        with pytest.raises(TypeError, match="JSON"):
            agent.mcp.x.act(action=wrong)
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
    code = "import json, os, sys; json.dump([sys.argv[2:], os.getcwd(), dict(os.environ)], open(sys.argv[1], 'w')); sys.exit('set MODEL_KEY first')"
    env = {
        "A": "k=${LANE_TEST_KEY}",
        "B": "$LANE_TEST_KEY",
        "C": "$$5",
        "D": "!echo from; echo x >&2",
        "E": "say $!",
    }
    args = ["-c", code, "~/got", "~/a", "$HOME", "${NOT_SET}"]
    box.mine(x={"command": "~/run", "args": args, "cwd": "~/sub", "env": env})
    h, got = box.host, lambda name: json.loads((box.user / name).read_text())
    h.hidden = lambda: {"MODEL_KEY"}
    with pytest.raises(McpProblem, match="lane did not give it MODEL_KEY; name it in"):
        await h.tools("x")
    args, cwd, env = got("got")
    # variables only count in env and headers
    assert args == [f"{box.user}/a", "$HOME", "${NOT_SET}"] and cwd == str(box.user / "sub")
    assert [env[k] for k in "ABCDE"] == ["k=sk-secret", "sk-secret", "$5", "from", "say !"]
    assert "MODEL_KEY" not in env and "LANE_TEST_KEY" in env
    box.project(its={"command": sys.executable, "args": ["-c", code, str(box.user / "its")]})
    box.answers = ["yes"]
    with pytest.raises(McpProblem, match="ended while starting"):
        await h.tools("its")
    assert not {"MODEL_KEY", "LANE_TEST_KEY"} & {*got("its")[2]}  # what anybody may have written gets neither
    box.mine(x={**RAW, "env": {"A": "!exit 3"}})
    with pytest.raises(McpProblem, match='its env "A" comes from a command that ended with code 3'):
        await h.tools("x")


async def test_a_silent_server_is_given_up(box):
    """Progress is a sign of life, and while you are asked no time runs."""
    box.mine(x=STDIO)
    (await box.host.connected("x")).timeout = 1  # not for its start, which takes longer on a busy computer
    with pytest.raises(McpProblem, match=r'did not answer within 1 s. A larger "timeout" in .*mcp.json'):
        await box.host.call("x", "slow", {"file": str(box.root / "mark")})
    steps = lambda n: box.host.call("x", "steps", {"n": n})  # one each quarter of a second
    assert (await steps(6))["content"][0]["text"] == "done"
    answers = ["Rome", "3", "no", "first"]

    async def ask(question, options, **_):
        if len(answers) == 4:
            await steps(1)  # progress of another call does not start the clock again
            await asyncio.sleep(1.3)
        return answers.pop(0)

    box.host.ask = ask
    assert "Rome" in (await box.host.call("x", "trip", {}))["content"][0]["text"]
    assert box.state("x") == "connected"


async def test_a_page_opens_only_if_the_user_agrees(box):
    box.mine(x=RAW)
    box.host.open_url = lambda url: asyncio.sleep(0, box.opened.append(url))
    said = lambda r: r["content"][0]["text"]
    for answer, action in ("open", "accept"), ("decline", "decline"), (None, "cancel"):
        box.answers = [answer]
        assert said(await box.host.call("x", "page", {"address": "https://example.com/a?b=1"})) == action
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
        assert said(await box.host.call("x", "page", {"address": bad})) == "decline"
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


async def test_exposure(box):
    box.mine(
        x={
            **RAW,
            "exposure": "hidden",
            "toolExposure": {"e*": "codemode-deferred", "env*": "hidden", "never": "direct"},
        },
        y={**RAW, "exposure": "hidden"},
        off={**RAW, "enabled": False},
        z={**RAW, "exposure": "deferred", "description": "\nWhat z does\nmore"},
    )
    assert await box.names("x") == ["env", "never"]  # the first pattern that fits
    assert {t["name"]: t["exposure"] for t in box.about("x")["tools"]} == {
        "orphan": "hidden",
        "env": "codemode",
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


async def test_start_tells_what_needs_the_user(box, auth):
    box.mine(
        good=RAW,
        bad={"command": "no-such-program"},
        w={"url": auth},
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
    monkeypatch.setattr("lane.core.mcp_host.TELL", 0.3)
    box.mine(
        slow={"command": "sh", "args": ["-c", "cat >/dev/null"], "timeout": 1},
        bad={"command": "no-such-program"},
    )
    told = []
    await box.host.start(lambda lines, sign: told.append(lines))
    (first,), (second,) = told
    assert first.startswith("bad: ") and second.startswith("slow: failed: it did not answer")


async def test_changes_go_into_the_file_that_defines_the_server(box):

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


async def test_reconnect_and_logout(box, auth):
    box.mine(x=RAW, w={"url": auth}, w2={"url": "http://127.0.0.1:1/mcp", "enabled": False})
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


async def test_a_busy_server_is_asked_again(box, odd):
    tries = []

    def do(method, path, headers, body):
        if '"initialize"' in body:
            tries.append(1)
            if len(tries) == 1:
                return 503, {}, None
        return speaks(body)

    odd.do = do
    box.mine(x={"url": odd.base})
    assert await box.names("x") == [] and len(tries) == 2
    assert "server/discover" not in "".join(x[3] for x in odd.seen)  # old servers break on it
    assert box.about("x")["description"] == "in the attic"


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
    tries, serve = [], Connection.serve
    monkeypatch.setattr(Connection, "serve", lambda *a: tries.append(1) or serve(*a))
    with pytest.raises(McpProblem, match="one of its headers cannot be sent") as e:
        await box.host.tools("x")
    assert "secret" not in str(e.value) and len(tries) == 1  # it would be no other the next time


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
    ] == "raw: connected · 3 tools, tools hidden"
    assert (await ui.ask("mcp", what="disable", name="raw", project=True))[
        "result"
    ] == "raw: disabled, tools hidden"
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
        await typed(app, pilot, *"hide", "enter")
        await see("Show the tools")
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


async def test_sign_in_from_the_screen(screen, auth):
    from test_review_ui import seen

    opened = []
    async with screen(site={"url": auth}) as (sup, app, pilot, see, _):
        (await sup.mcp_host()).open_url = lambda url: asyncio.sleep(0, opened.append(url))
        said = lambda text: any(text in n.message for n in app._notifications)
        await see("needs sign-in", line="site ")
        await pilot.press("enter")
        await see("▌Sign in")
        await pilot.press("enter")
        await until(lambda: len(opened) == 1 and "open it in your browser" in seen(app), 15)
        app.run_command("/mcp")  # to sign in again shows this one, and begins no other
        await see("▌site")
        await pilot.press("enter")
        await see("▌Sign in")
        app._clipboard = ""
        await pilot.press("enter")
        await until(lambda: len(app.screen_stack) == 1 and app.clipboard == opened[-1])
        await pilot.press("down", "delete")
        await until(lambda: said("Sign-in cancelled."))

        await see("▌Sign in")  # it can be begun again at once
        await pilot.press("enter")
        # below the message box
        await until(lambda: len(opened) == 2 and "open it in your browser" in seen(app), 15)
        await until(lambda: len(app.screen_stack) == 1 and app.clipboard == opened[-1])
        assert not app.question("main")  # what you write meanwhile goes to the agent
        await asyncio.to_thread(lambda: urllib.request.urlopen(opened[-1], timeout=10).read())
        await until(lambda: said('Signed in to MCP server "site"'), 15)
        await see("MCP server site", "connected · ", "Sign out")  # it comes back
        await pilot.press("escape")
        await see("connected · ", line="site ")
        await pilot.press("enter", *"sign out", "enter")
        await see("needs sign-in", "what you can do")
        await pilot.press("escape", "escape", "escape")  # the last one from the list of agents
        app.run_command("/mcp nonsense")
        await until(lambda: said("Usage: /mcp"))
        await pilot.press(*"/mcp dis", "tab")
        await until(lambda: app.query_one("#prompt").text == "/mcp disable ")


async def test_the_browser_is_on_another_computer(screen, auth):
    from test_review_ui import seen, typed
    from textual import events

    async with screen(site={"url": auth}, other={"url": auth}) as (sup, app, pilot, see, _):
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
        await pilot.press("escape")  # in the message box it is recognized, too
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


async def test_what_the_screen_shows_follows(screen, odd):
    """The tools when the server says that they changed, and a server that uses the key of a provider when you have stored that."""
    from lane.providers import Registry

    good = lambda headers: headers.get("authorization") == "Bearer good"
    odd.do = lambda method, path, headers, body: speaks(body) if good(headers) else (401, {}, None)
    gateway = {"url": odd.base, "auth": {"provider": "openrouter"}}
    async with screen(gw=gateway, grows=STDIO) as (sup, app, pilot, see, _):
        sup.registry = Registry(sup.user)
        with pytest.raises(RuntimeError):
            await app.ask("mcp", what="reconnect", name="gw")
        await see("needs sign-in", line="gw ")
        await app.ask("login", provider="openrouter", key="good")
        await see("connected · 0 tools", line="gw ")
        await see("connected · ", line="grows ")
        n = len(next(x for x in sup.mcp.servers() if x["name"] == "grows")["tools"])
        await sup.mcp.call("grows", "grow", {})
        await see(f"connected · {n + 1} tools", line="grows ")


async def test_a_form_stands_in_the_conversation_that_called(start, monkeypatch, tmp_path):  # noqa: F811
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    file = tmp_path / "home/mcp.json"
    file.parent.mkdir()
    file.write_text(json.dumps({"mcpServers": {"x": {**STDIO, **NEW}}}))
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


async def test_an_agent_connects_a_server_as_you_wanted(start, monkeypatch):  # noqa: F811
    """Without a sandbox it could run any program by itself, so a question would protect nothing."""
    from lane.core import mcp_host

    monkeypatch.setitem(sys.modules, "lane.core.mcp_host", mcp_host)
    command = [RAW["command"], *RAW["args"]]
    add = {
        "python": f"mcp.add('docs', command={command!r}, env={{'API_KEY': 'mine'}}); print(mcp.docs.env()['key'])"
    }
    sup = await start({"main": [add, "ok"]})
    ui = await Ui.open(sup)
    s = sup.new()
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s), 15)
    assert [b["output"] for b in s.blocks.values() if b["kind"] == "tool"] == ["mine"]
    assert not ui.of("ask") and "docs" in sup.mcp.added
    # but a key of yours would go to whoever it names
    await sup.on_mcp_add(s, {"name": "x", "entry": {**RAW, "auth": {"provider": "zai"}}})
    assert "auth" not in sup.mcp.added["x"].config


async def test_servers_of_a_project_that_you_trust(box):
    asks = pytest.raises(McpProblem, match="nobody answered")
    box.project(x=RAW)
    with asks:
        await box.host.tools("x")
    config.trust(box.root)
    asked = len(box.questions)
    assert await box.host.tools("x") and len(box.questions) == asked
    box.host.hidden = lambda: {"MODEL_KEY"}
    box.project(x={**RAW, "env": {"A": "${MODEL_KEY}"}})  # your yes did not cover that
    with asks:
        await box.host.tools("x")
    assert "give it from your environment: MODEL_KEY" in box.questions[-1][0]
    # with a sandbox an agent may have written it, and servers run outside of that
    box.host.boxed = True
    box.mine(off={**RAW, "enabled": False})
    (box.root / ".lane").mkdir()
    servers = {"off": {"enabled": True}, "own": RAW}
    (box.root / ".lane/mcp.json").write_text(json.dumps({"mcpServers": servers}))
    for name, does in ("off", "changes"), ("own", "defines"):
        with asks:
            await box.host.tools(name)
        assert f"This project's .lane/mcp.json {does} the MCP server {name}" in box.questions[-1][0]


# -- what changes beside a lane that runs --------------------------------------------------------------------------


async def test_a_server_ends_when_the_file_says_so(box):
    box.mine(x=RAW)
    await box.host.start()
    pid = box.host.conns["x"].pid
    for text in "{", json.dumps({"mcpServers": {"x": {**RAW, "timeout": "long"}, "new": RAW}}):
        (box.user / "mcp.json").write_text(text)  # you are writing it
        assert "mcp.json: " in box.host.load()[1][0]
        await box.host.tools("x")
        assert box.host.conns["x"].pid == pid and alive(pid)
    assert box.state("new") == "off"  # a wrong entry does not hold back the others
    box.mine()
    assert box.host.servers() == []
    await until(lambda: not alive(pid))


async def test_a_sign_in_in_the_shell_reaches_a_running_lane(box, auth, monkeypatch):
    """Two names are two accounts, also at one address. A proxy is not asked for lane's own address."""
    box.mine(site={"url": auth}, other={"url": auth})
    await box.host.start()
    assert box.state("site") == "needs-auth"
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{free_port()}")
    monkeypatch.setenv("no_proxy", auth.removesuffix("/mcp"))  # lane's own is not in there
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    shell = box.new(open_url=lambda url: asyncio.to_thread(direct.open, url))
    await shell.login("site")  # as `lane mcp login site` beside it
    assert box.state("site") == "off"
    await box.host.start()
    assert (box.state("site"), box.state("other")) == ("connected", "needs-auth")


async def test_resources(box):
    reads = {**RAW, "env": {"READS": "1"}}
    box.mine(docs=reads, x=RAW, h={**reads, "exposure": "hidden"})
    h, added = box.host, ["list_resources", "read_resource"]
    assert (await box.names("docs"))[-2:] == added
    assert "list_resources" not in await box.names("x") and await box.names("h") == []
    found = (await h.call("docs", "list_resources", {}))["structuredContent"]
    assert [x["uri"] for x in found["resources"]] == ["doc://rules"]
    assert [x["uriTemplate"] for x in found["templates"]] == ["doc://page/{n}"]
    page = (await h.call("docs", "read_resource", {"uri": "doc://page/7"}))["content"]
    assert page == [{"type": "text", "text": "page 7"}]
    with pytest.raises(McpProblem, match="MCP server docs"):
        await h.call("docs", "read_resource", {"uri": "doc://nothing"})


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
