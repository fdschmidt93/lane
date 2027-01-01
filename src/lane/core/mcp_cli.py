"""`lane mcp`: add, remove and check MCP servers and sign in to them without a running lane. Options, texts and exit codes are pi's.

A lane that runs takes the changes over by itself, because it reads the files again each time."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import signal
import sys
from collections.abc import AsyncGenerator, Coroutine, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config, mcp_config

if TYPE_CHECKING:
    from lane.core.mcp_host import McpHost

HELP = """Usage:
  lane mcp add <server> [options] -- <command> [args...]
  lane mcp add <server> [options] --url <url>
  lane mcp remove <server> [-l]
  lane mcp list [--json]
  lane mcp login <server> [-l] [--timeout <seconds>]
  lane mcp logout <server> [-l]

Configure and check MCP servers and sign in to OAuth servers without starting a session.
Reads ~/.config/lane/mcp.json, the project's .mcp.json and, in trusted projects, .lane/mcp.json.

Commands:
  add <server>            Add or replace a server in mcp.json
  remove <server>         Remove a server from mcp.json
  list                    Show state, tools, and errors (exits 1 on failure)
  login <server>          Sign in through the browser
  logout <server>         Delete the stored OAuth credentials

Options for add, remove, login, and logout:
  -l, --local             Use .lane/mcp.json in the current project instead of the global file

Options for add:
  --url <url>             Streamable HTTP server URL (instead of a command)
  --env <KEY=VALUE>       Environment variable for a stdio server (repeatable)
  --cwd <dir>             Working directory for a stdio server
  --header <KEY=VALUE>    HTTP header (repeatable)
  --bearer-token-env-var <NAME>
                          Send "Authorization: Bearer ${NAME}"
  --oauth-client-id <id>  Pre-registered OAuth client id
  --oauth-client-secret <secret>
                          OAuth client secret (may be ${NAME} or !command)
  --oauth-callback-port <port>
                          Fixed OAuth callback port
  --oauth-client-name <name>
                          Client name sent when registering with the OAuth server
  --oauth-client-registration <mode>
                          auto (default) or dcr
  --exposure hidden       Agents do not get its tools (pi's other modes all mean that they do)
  --description <text>    What the server offers, shown in the system prompt

Other options:
  --json                  Print the list as JSON
  --timeout <seconds>     Time limit for the whole sign-in (default: 300)"""
HINT = 'Use "lane mcp --help" for usage.'
OAUTH = {
    "oauth-client-id": "clientId",
    "oauth-client-secret": "clientSecret",
    "oauth-callback-port": "callbackPort",
    "oauth-client-name": "clientName",
    "oauth-client-registration": "clientRegistration",
}
HTTP, STDIO = ("header", "bearer-token-env-var", *OAUTH), ("env", "cwd")
OPTIONS = {  # flag: no value; list: may be given more than once
    "add": {
        "local": "flag",
        "env": "list",
        "header": "list",
        **dict.fromkeys(["url", "cwd", "bearer-token-env-var", *OAUTH, "exposure", "description"], "value"),
    },
    "remove": {"local": "flag"},
    "list": {"json": "flag"},
    "login": {"local": "flag", "timeout": "value"},
    "logout": {"local": "flag"},
}


class Wrong(Exception):
    """The text goes to stderr, and the exit code is 1."""


def options(
    args: Iterable[str], known: Mapping[str, str], most: int | None = None
) -> tuple[list[str], dict[str, Any]]:
    """(words, options). After `--`, or `most` words, all the rest are words: the options of a server's command are its own."""
    words, found = [], {}
    rest = iter(args)
    for typed in rest:
        if typed == "--" or len(words) == most:
            return [*words, *([] if typed == "--" else [typed]), *rest], found
        arg = {"-l": "--local", "-h": "--help"}.get(typed, typed)
        if not arg.startswith("--"):
            words.append(arg)
            continue
        name = arg[2:]
        if name == "help":
            return words, {"help": True}
        if name not in known:
            raise Wrong(f"Unknown option {typed}.\n{HINT}")
        value = True if known[name] == "flag" else next(rest, None)
        if value is None:
            raise Wrong(f"{arg} needs a value.")
        found[name] = [*found.get(name, []), value] if known[name] == "list" else value
    return words, found


def say(text: object, **kw: Any) -> None:
    print(config.plain(str(text)), **kw)


def pairs(option: str, texts: list[str]) -> dict[str, str]:
    for x in texts:
        if x.find("=") <= 0 or option == "header" and ":" in x.partition("=")[0]:  # as curl has it
            raise Wrong(f'--{option} expects KEY=VALUE, got "{x}".')
    return dict(x.split("=", 1) for x in texts)


def run(args: list[str], root: Path) -> int:
    """The exit code."""
    what, *rest = args or ["help"]
    if what in ("help", "--help", "-h"):
        print(HELP)
        return 0
    try:
        if what not in OPTIONS:
            raise Wrong(f'Unknown mcp command "{what}".\n{HINT}')
        words, o = options(rest, OPTIONS[what], 2 if what == "add" else None)
        if "help" in o:
            print(HELP)
            return 0
        if what == "add":
            return add(root, words, o)
        if len(words) != (what != "list"):
            raise Wrong(f"Usage: lane mcp {what} {'[--json]' if what == 'list' else '<server> [-l]'}\n{HINT}")
        if what == "remove":
            return remove(root, words[0], "local" in o)
        return asyncio.run(listing(root, "json" in o) if what == "list" else sign(root, what, words[0], o))
    except (Wrong, ValueError) as e:
        say(e, file=sys.stderr)
        return 1
    except asyncio.CancelledError:  # the terminal was closed, or somebody ended us
        return 143


def place(root: Path, local: bool) -> tuple[Path, str]:
    return (
        (mcp_config.project_file(root), "project")
        if local
        else (mcp_config.user_file(config.user_dir()), "global")
    )


# -- the files ---------------------------------------------------------------------------------------------------


def add(root: Path, words: list[str], o: dict[str, Any]) -> int:
    name, *command = words or [None]
    url = o.get("url")
    if not name or (url is None) == (not command):
        raise Wrong(f"Usage: lane mcp add <server> [options] (--url <url> | -- <command> [args...])\n{HINT}")
    if misplaced := next((k for k in (HTTP if url is None else STDIO) if k in o), None):
        raise Wrong(
            f"--{misplaced} only applies to {'HTTP servers (--url)' if url is None else 'stdio servers'}."
        )
    if url is None:
        entry = {
            "command": command[0],
            "args": command[1:],
            "env": pairs("env", o.get("env", [])),
            "cwd": o.get("cwd"),
        }
    else:
        headers = pairs("header", o.get("header", []))
        if "bearer-token-env-var" in o:
            headers["Authorization"] = f"Bearer ${{{o['bearer-token-env-var']}}}"
        oauth = {new: o[k] for k, new in OAUTH.items() if k in o}
        with contextlib.suppress(KeyError, ValueError):  # else the check says what a port is
            oauth["callbackPort"] = int(oauth["callbackPort"])
        entry = {"url": url, "headers": headers, "oauth": oauth}
    entry = {
        k: v
        for k, v in {**entry, "exposure": o.get("exposure"), "description": o.get("description")}.items()
        if v not in (None, {}, [])
    }
    entry = mcp_config.check(name, entry)
    file, scope = place(root, "local" in o)
    mcp_config.alone(name, mcp_config.load(root, config.user_dir())[0])
    replaced = mcp_config.update(file, name, lambda _: [([], entry)])
    print(f'{"Replaced" if replaced else "Added"} {scope} MCP server "{name}" in {file}.')
    if "local" in o and not config.trusted(root):
        print(
            f"The project is not trusted, so {file} is ignored until you start lane in the project and trust it."
        )
    login = mcp_config.Server(name, entry, file, scope).oauth
    print(
        f"Check it with: lane mcp list{f'. If it requires sign-in: lane mcp login {name}' if login else ''}"
    )
    return 0


def remove(root: Path, name: str, local: bool) -> int:
    file, scope = place(root, local)
    if name in mcp_config.entries(file):
        mcp_config.update(file, name, lambda _: [([], None)])
        print(f'Removed {scope} MCP server "{name}" from {file}.')
        its, own = None, mcp_config.project_file(root)
        with contextlib.suppress(OSError, ValueError):  # what is wrong there is not about this
            its = mcp_config.entries(own).get(name)
        if (
            not local and isinstance(its, dict) and not {"command", "url"} & set(its)
        ):  # it only changes the one that is gone
            print(f"{own} still has an entry for it; `lane mcp remove -l {name}` removes that, too.")
        return 0
    other = next(
        (f for f, _ in (place(root, not local), (root / ".mcp.json", "")) if name in mcp_config.entries(f)),
        None,
    )
    where = (
        ""
        if not other
        else f" It is defined in {other}"
        + (
            "; omit --local."
            if local and other.name == "mcp.json"
            else "; use --local."
            if other.name == "mcp.json"
            else "."
        )
    )
    raise Wrong(f'No {scope} MCP server named "{name}" in {file}.{where}')


# -- with connections --------------------------------------------------------------------------------------------


def typed(prompt: str) -> Coroutine[Any, Any, str | None]:
    """A line from the terminal, in a way that can be cancelled. None without a terminal, or at its end."""
    loop = asyncio.get_running_loop()
    line = loop.create_future()

    def read() -> None:
        if not line.done():
            line.set_result(sys.stdin.readline().strip() or None)

    async def wait() -> str | None:
        if not (sys.stdin and sys.stdin.isatty()):
            return None
        say(prompt, end="", file=sys.stderr, flush=True)
        loop.add_reader(sys.stdin, read)
        try:
            return await line
        finally:
            loop.remove_reader(sys.stdin)

    return wait()


@contextlib.asynccontextmanager
async def host(root: Path) -> AsyncGenerator[McpHost]:
    from lane.providers import Registry

    from .mcp_host import McpHost

    registry = Registry(config.user_dir())
    settings, _ = config.load(root)

    async def ask(question: str, choices: list[str], **_: object) -> str | None:
        async with h.locks["terminal"]:  # several servers may ask at once
            answer = await typed(f"{question} [{'/'.join(choices)}] ")
            return (
                next((c for c in choices if answer and c.startswith(answer.lower())), None)
                if choices
                else answer
            )

    for s in signal.SIGTERM, signal.SIGHUP:
        # so that the servers end
        asyncio.get_running_loop().add_signal_handler(s, asyncio.current_task().cancel)
    h = McpHost(
        root,
        config.user_dir(),
        ask,
        lambda text: None,
        hidden=lambda: registry.variables() - set(settings["passEnv"] or []),
        key=lambda provider: registry.key({"provider": provider}),
        boxed=settings["sandbox"] != "off",
    )
    try:
        yield h
    finally:
        await h.close()


async def listing(root: Path, as_json: bool) -> int:
    from .mcp_host import McpProblem

    note = config.unused(mcp_config.project_file(root), root)
    async with host(root) as h:
        servers, errors = h.load()

        async def one(server: mcp_config.Server) -> None:
            if server.enabled:
                with contextlib.suppress(McpProblem):  # its state says it
                    await h.connected(server.name)
            if not as_json:  # each as soon as it has answered, but not into a question
                async with h.locks["terminal"]:
                    show(h.about(server))

        await asyncio.gather(*(one(s) for s in servers.values()))
        rows = h.servers()
    failed = bool(errors) or any(r["enabled"] and r["state"] != "connected" for r in rows)
    if as_json:
        print(
            json.dumps(
                {"servers": [report(r) for r in rows], "errors": errors, **({"note": note} if note else {})},
                indent=2,
                ensure_ascii=False,
            )
        )
        return int(failed)
    if not rows and not errors:
        print(
            f"No MCP servers configured. Add them to {mcp_config.user_file(config.user_dir())} or .lane/mcp.json."
        )
    for e in errors:
        say(f"config error: {e}")
    if note:
        print(note)
    return int(failed)


def show(r: dict[str, Any]) -> None:
    """A server and how it is."""
    lines = [
        f"{r['name']}: {r['status'].replace(' · ', ', ') if r['state'] != 'failed' else 'failed'}{', tools hidden' * (r['exposure'] == 'hidden')} ({r['scope']})",
        r["transport"],
    ]
    if r["override"]:
        lines.append(f"project override: {r['override']}")
    if r["state"] == "needs-auth":
        lines.append(
            f"sign in with: /login {r['provider']} in lane"
            if r["provider"]
            else f"sign in with: lane mcp login {r['name']}"
        )
    if r["state"] == "needs-permission":
        lines.append(f"{r['source']} came with the project: lane asks you before it connects")
    if r["tools"]:
        lines.append(
            "tools: "
            + ", ".join(
                t["name"] + " [hidden]" * (t["exposure"] == "hidden" != r["exposure"]) for t in r["tools"]
            )
        )
    if r["resources"]:
        lines.append("offers resources")
    say("\n  ".join([*lines, *(r["error"] or "").splitlines()]), flush=True)


def report(r: dict[str, Any]) -> dict[str, Any]:
    """A server as pi writes it with --json."""
    other = {t["name"]: t["exposure"] for t in r["tools"] if t["exposure"] != r["exposure"]}
    out = {k: r[k] for k in ("name", "scope", "source", "override", "enabled", "exposure", "transport")}
    out |= {
        "authProvider": r["provider"],
        "state": r["state"],
        "tools": [t["name"] for t in r["tools"]],
        "toolExposure": other,
        "resources": r["resources"],
        "error": r["error"],
    }
    return {k: v for k, v in out.items() if v or k in ("enabled", "tools")}


async def sign(root: Path, what: str, name: str, o: dict[str, Any]) -> int:
    from .mcp_host import McpProblem

    try:
        limit = float(o.get("timeout", 300))
    except ValueError:
        limit = 0
    if not 0 < limit < float("inf"):
        raise Wrong("--timeout must be a positive number of seconds.")

    async def page(name: str, url: str, wrong: str) -> str | None:
        if wrong:
            say(wrong, file=sys.stderr)
        else:
            say(f'Sign in to MCP server "{name}" in your browser:\n{url}', flush=True)
            await h.open_url(url)
        return await typed("If the browser cannot reach this machine, paste the URL it was redirected to: ")

    async with host(root) as h:
        servers = h.load()[0]
        if name not in servers:
            like = difflib.get_close_matches(name, servers, 1)
            raise Wrong(
                " ".join(  # ty: ignore[no-matching-overload]
                    filter(
                        None,
                        [
                            f'No MCP server named "{name}".',
                            like and f'Did you mean "{like[0]}"?',
                            config.unused(mcp_config.project_file(root), root),
                            f"Configured: {', '.join(servers) or 'none'}.",
                        ],
                    )
                )
            )
        if "local" in o and servers[name].scope != "project":
            raise Wrong(
                f'MCP server "{name}" is defined in {servers[name].file}, not in the project; omit --local.'
            )
        if not servers[name].enabled:  # you can sign in before you turn it on
            h.added[name] = replace(servers[name], config={**servers[name].config, "enabled": True})
        h.login_limit = limit
        try:
            print(await (h.login(name, page) if what == "login" else h.logout(name)))
        except McpProblem as e:
            raise Wrong(str(e)) from None
    return 0
