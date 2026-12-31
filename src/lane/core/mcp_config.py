"""The files that say which MCP servers there are, with pi's fields and rules. Nothing is connected here.

~/.config/lane/mcp.json counts for all projects. Over it comes the project's .mcp.json, which other programs use, too, and
over both .lane/mcp.json, which is read in trusted projects only."""
import contextvars
import functools
import re
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import config

EXPOSURES = ("codemode", "deferred", "direct", "hidden")
OVERRIDE = ("enabled", "exposure", "toolExposure")  # what .lane/mcp.json may change of a server that another file defines
LOOPBACK = ("localhost", "127.0.0.1", "::1")
STATELESS = "2026-07-28"
caller = contextvars.ContextVar("caller", default=None)  # the agent (Session) for which a server is used now: what has to be asked is asked in its conversation


@dataclass(frozen=True)
class Server:
    name: str
    config: dict
    file: Path            # that defines it
    scope: str            # "global", "project", "session": from mcp.add() in this run, or "editor": given to some conversations by an editor
    override: Path = None  # the project's file, if that changes some of it

    @property
    def enabled(self):
        return self.config.get("enabled", True)

    @property
    def exposure(self):
        return self.config.get("exposure", "codemode")

    @property
    def shared(self):
        """From .mcp.json, whose rules are those of Claude Code, and which anybody can have put into the project."""
        return self.file.name == ".mcp.json"

    @property
    def timeout(self):
        """In seconds. .mcp.json has milliseconds, and as in Claude Code less than 1000 does not count."""
        t = self.config.get("timeout", 60)
        return t if not self.shared else t / 1000 if t >= 1000 else 60

    @property
    def wire(self):
        """What a connection depends on."""
        return {k: v for k, v in self.config.items() if k not in (*OVERRIDE, "description")}

    @property
    def provider(self):
        return self.config.get("auth", {}).get("provider")

    @property
    def oauth(self):
        """Servers that you sign in to: all on the net for which no other way is configured."""
        return "url" in self.config and not self.provider and not any(k.lower() == "authorization" for k in self.config.get("headers", {}))

    def exposure_of(self, tool):
        """An exact name wins over patterns, and the first pattern over the others."""
        own = self.config.get("toolExposure", {})
        fits = (v for k, v in own.items() if "*" in k and re.fullmatch(".*".join(map(re.escape, k.split("*"))), tool, re.S))
        return own.get(tool) or next(fits, self.exposure)

    @property
    def transport(self):
        """The address or the command, without what looks like a secret."""
        return config.masked(self.config["url"] if "url" in self.config else [self.config["command"], *self.config.get("args", [])])


def user_file(user):
    return Path(user) / "mcp.json"


def project_file(root):
    return Path(root) / ".lane" / "mcp.json"


def load(root, user, last=None):
    """({name: Server}, what is wrong with the files). last: {file: its good entries}, kept from one time to the next, so that a mistake changes nothing:
    a file that cannot be read counts as it was, and so does a wrong entry."""
    servers, errors, last = {}, [], {} if last is None else last
    for file, scope in ((user_file(user), "global"), (Path(root) / ".mcp.json", "project"), (project_file(root), "project")):
        try:
            if file == project_file(root) and not config.trusted(root):
                continue
            data = config.read_json(file) if file.is_file() else {}  # an agent could have put a pipe there
            found = data.get("mcpServers", {}) if isinstance(data, dict) else None
            if not isinstance(found, dict):
                raise ValueError(f'{file}: expected an object with an "mcpServers" object')
        except (OSError, ValueError) as e:
            errors.append(str(e))
            found = last.get(file, {})
        before, last[file] = last.get(file, {}), {}
        for name, raw in found.items():
            for entry in [raw, *([before[name]] if before.get(name, raw) != raw else [])]:
                try:
                    servers[name] = server_from(name, entry, file, scope, servers, file == project_file(root))
                    last[file][name] = entry
                    break
                except ValueError as e:
                    errors += [f"{file}: {e}"] if entry is raw else []
    return servers, errors


def server_from(name, raw, file, scope, servers, may_override):
    """A server from an entry of a file. ValueError says what is wrong with it."""
    if may_override and isinstance(raw, dict) and not {"command", "url", "type"} & set(raw):
        if name not in servers:
            raise ValueError(f'server "{name}" needs "command" or "url", or a global server to override')
        if set(raw) - set(OVERRIDE):
            raise ValueError(f'server "{name}": an override can only set {", ".join(OVERRIDE)}')
        return replace(servers[name], config=check(name, {**servers[name].config, **raw}, servers[name].shared), override=file)
    server = Server(name, check(name, raw, file.name == ".mcp.json"), file, scope)
    alone(name, servers)
    if scope == "project" and server.provider:
        raise ValueError(f'server "{name}": auth is only allowed in the global mcp.json')
    return server


def alone(name, servers):
    """In Python my-tools and my_tools are the same."""
    if clash := next((x for x in servers if x != name and x.replace("-", "_") == name.replace("-", "_")), None):
        raise ValueError(f'server "{name}" conflicts with "{clash}"')


# -- what an entry may be ----------------------------------------------------------------------------------------

def check(name, raw, later=False):
    """The entry with today's names for exposures. ValueError says what is wrong. later: its address may still have ${VAR} in it."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError(f'invalid server name "{name}" (use letters, digits, "_" and "-")')
    if not isinstance(raw, dict):
        raise ValueError(f'server "{name}" must be an object')
    alias = lambda x: "codemode" if x == "codemode-deferred" else x  # noqa: E731
    raw = {**raw, **({"exposure": alias(raw["exposure"])} if "exposure" in raw else {})}
    if isinstance(raw.get("toolExposure"), dict):
        raw["toolExposure"] = {k: alias(v) for k, v in raw["toolExposure"].items()}
    kind = raw.get("type")
    if isinstance(raw.get("url"), str) and kind in (None, "http", "streamable-http", "sse"):
        rules, others = {**BOTH, **HTTP}, {"command", *STDIO}
    elif isinstance(raw.get("command"), str) and kind in (None, "stdio"):
        if split(raw["command"]):
            raise ValueError(f'server "{name}": its command is an address, not a program; that belongs to "url" (lane mcp add {name} --url …)')
        rules, others = {**BOTH, **STDIO}, {"url", *HTTP}
    else:
        raise ValueError(f'server "{name}" needs either "command" (stdio) or "url" (streamable HTTP)')
    raw = {k: v for k, v in raw.items() if k not in others}  # what belongs to the other kind means nothing
    wrong = next((text for k, (good, text) in rules.items() if (v := config.at(raw, k, NONE)) is not NONE and not good(v)), None)
    if wrong := wrong or together(raw, later):
        raise ValueError(f'server "{name}": {wrong}')
    return raw


def is_a(*types):
    return lambda x: isinstance(x, types) and (bool in types or not isinstance(x, bool))


def texts(x):
    return isinstance(x, dict) and all(isinstance(v, str) for v in x.values())


def split(url):
    """The parts of an http address, or None."""
    try:
        parts = urlsplit(url)
        good = parts.scheme in ("http", "https") and parts.hostname and not re.search(r"[\s${}<>|\\^`]", parts.netloc) and (parts.port or 1) > 0
    except ValueError:
        return None
    return parts if good else None


def safe(url):
    """May a credential go there?"""
    parts = split(url) if isinstance(url, str) else None
    return bool(parts) and (parts.scheme == "https" or parts.hostname in LOOPBACK)


def loopback(url):
    parts = split(url) if isinstance(url, str) else None
    return bool(parts) and parts.scheme == "http" and parts.hostname in LOOPBACK and not parts.query and not parts.fragment


MODES, NONE = ", ".join(f'"{x}"' for x in EXPOSURES), object()
# field: (what is right, what lane says if it is not); the words are pi's
BOTH = {
    "enabled": (is_a(bool), "enabled must be a boolean"),
    "protocol": (lambda x: x in ("auto", STATELESS), f'protocol must be "auto" or "{STATELESS}"'),
    "description": (is_a(str), "description must be a string"),
    "timeout": (lambda x: is_a(int, float)(x) and x > 0, "timeout must be a positive number of seconds"),
    "exposure": (lambda x: x in EXPOSURES, f"exposure must be one of {MODES}"),
    "toolExposure": (is_a(dict), "toolExposure must map tool names to exposures"),
}
STDIO = {
    "args": (lambda x: isinstance(x, list) and all(isinstance(v, str) for v in x), "args must be an array of strings"),
    "env": (texts, "env must map names to strings"),
    "cwd": (is_a(str), "cwd must be a string"),
}
HTTP = {
    "headers": (texts, "headers must map names to strings"),
    "auth": (lambda x: isinstance(x, dict) and isinstance(x.get("provider"), str) and x["provider"], "auth.provider must be a provider name"),
    "oauth": (is_a(dict), "oauth must be an object"),
    "oauth.clientId": (is_a(str), "oauth.clientId must be a string"),
    "oauth.clientSecret": (is_a(str), "oauth.clientSecret must be a string"),
    "oauth.scope": (is_a(str), "oauth.scope must be a string"),
    "oauth.callbackPort": (lambda x: is_a(int)(x) and 0 < x < 2**16, "oauth.callbackPort must be a port number"),
    "oauth.callbackUrl": (loopback, "oauth.callbackUrl must be an http URI on localhost, 127.0.0.1, or [::1] without query or fragment"),
    "oauth.clientName": (lambda x: isinstance(x, str) and x.strip(), "oauth.clientName must be a non-empty string"),
    "oauth.clientRegistration": (lambda x: x in ("auto", "dcr", "cimd"), 'oauth.clientRegistration must be "auto", "dcr", or "cimd"'),
    "oauth.authServerMetadataUrl": (safe, "oauth.authServerMetadataUrl must be an https URL, or http on localhost, 127.0.0.1, or [::1]"),
}


def together(raw, later):
    """What is wrong although each field is right by itself."""
    if tool := next((k for k, v in raw.get("toolExposure", {}).items() if v not in EXPOSURES), None):
        return f'toolExposure "{tool}" must be one of {MODES}'
    if "url" not in raw:
        return None
    if not split(raw["url"]) and not (later and "${" in raw["url"]):
        return "url must be an http or https URL"
    if "auth" in raw and not safe(raw["url"]):
        return "auth requires an https URL, or http on localhost, 127.0.0.1, or [::1]"
    o = raw.get("oauth", {})
    if "callbackPort" in o and (urlsplit(o.get("callbackUrl", "")).port or o["callbackPort"]) != o["callbackPort"]:
        return "oauth.callbackUrl and oauth.callbackPort name different ports"
    if o.get("clientRegistration") == "cimd":  # pi has such documents on pi.dev; with them lane would call itself pi
        return 'oauth.clientRegistration "cimd" is not supported: lane has no Client ID Metadata Documents'
    return None


# -- changes to a file, which leave the rest of it as it is ------------------------------------------------------

def entries(file):
    """The servers in a file as they stand there."""
    data = config.read_json(file) if Path(file).exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f'{file}: expected an object with an "mcpServers" object')
    return data.get("mcpServers", {})


def write(file, changes):
    """changes: [(path in the file, value, or None to take it out)]"""
    def change(text):
        for path, value in changes:
            text = config.put(text, ["mcpServers", *path], value)
        return text

    config.rewrite(file, change, 0o600)  # there may be keys in it


def updates(do):
    """Its errors begin with what could not be done."""
    @functools.wraps(do)
    def f(file, *a, **kw):
        try:
            return do(file, *a, **kw)
        except (OSError, ValueError) as e:
            raise ValueError(f"Could not update {file}: {e}") from None

    return f


@updates
def add(file, name, entry):
    """True if it replaced one."""
    there = entries(file)
    alone(name, there)
    write(file, [([name], entry)])
    return name in there


@updates
def remove(file, name):
    """False if the file has no such server."""
    if name not in entries(file):
        return False
    write(file, [([name], None)])
    return True


@updates
def change(file, name, override=False, **fields):
    """Set `enabled` and `exposure` of a server. override: the project's file may get an entry for it that has only these."""
    old = entries(file).get(name, {} if override else None)
    if not isinstance(old, dict):
        raise ValueError(f'{file} does not define MCP server "{name}"')
    whole = {"command", "url", "type"} & set(old)  # an override has to say it, also if it is the default
    default = {"enabled": True, "exposure": "codemode"}
    write(file, [([name, k], None if whole and v == default[k] else v) for k, v in fields.items()])
