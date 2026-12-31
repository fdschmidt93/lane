"""MCP servers as Python objects: mcp.github.search_issues(query="...") returns plain values.

The connections and logins live in the supervisor and are shared by all agents, so nothing here restarts.
"""
import base64
import contextlib
import inspect
import json
import keyword
import unicodedata

from . import state

_OTHERS = "oneOf", "anyOf", "allOf", "patternProperties"  # where a schema can name more arguments
_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}


def _idents(names, taken=()):
    """{Python name: name}, no two alike; names that are fine as they are stay, and the order in which they come does not matter."""
    def ident(name):
        n = "".join(c if f"x{c}".isidentifier() else "_" for c in unicodedata.normalize("NFKC", name))  # as Python does with your code
        return n if n.isidentifier() and n[0] != "_" else "x" + n  # what starts with _ is not looked up

    names, short = list(names), {}
    for name in sorted(names, key=lambda n: (ident(n) != n, n)):
        n = ident(name)
        while n in short.values() or n in taken or keyword.iskeyword(n):
            n += "_"
        short[name] = n
    return {short[name]: name for name in names}


def _call(op, **kw):
    """Send a request and wait, however long it takes. What is not JSON would arrive as its repr."""
    try:
        json.dumps(kw, allow_nan=False)
    except (TypeError, ValueError) as e:
        raise TypeError(f"MCP takes plain JSON values: {e}") from None
    return state.call(op, _timeout=None, **kw)


class Tool:
    """Call it with keyword arguments."""

    def __init__(self, server, name, spec):
        self._server, self._spec = server, spec
        self.__name__ = self.__qualname__ = name
        schema = spec.get("inputSchema") or {}
        props, need = ({} if not isinstance(schema.get(k), kind) else schema[k] for k, kind in (("properties", dict), ("required", list)))
        self._names, self._more = _idents(props), schema.get("additionalProperties", any(k in schema for k in _OTHERS)) is not False
        short = {v: k for k, v in self._names.items()}
        ps = []
        for k in sorted(props, key=lambda k: k not in need):
            p = props[k] if isinstance(props[k], dict) else {}
            default = inspect.Parameter.empty if k in need else p.get("default")
            kind = _TYPES.get(p.get("type"), inspect.Parameter.empty) if isinstance(p.get("type"), str) else inspect.Parameter.empty
            ps.append(inspect.Parameter(short[k], inspect.Parameter.KEYWORD_ONLY, default=default, annotation=kind))
        self.__signature__ = inspect.Signature(ps)
        rows = []
        for k, p in props.items():
            p = p if isinstance(p, dict) else {}
            more = {a: b for a, b in p.items() if a not in ("title", "type", "description", "default")}
            rows.append(" ".join(filter(None, [f"  {short[k]}:", str(p.get("description") or ""), more and json.dumps(more)])))
        rows += [f"  {k}: {json.dumps(schema[k])}" for k in (*_OTHERS, "$defs", "definitions", "additionalProperties") if schema.get(k)]
        self.__doc__ = "\n".join([spec.get("description") or "", *rows]).strip()

    def __call__(self, /, *args, **kw):
        if args:
            raise TypeError(f"{self.__name__} takes its arguments by name: {self.__signature__}")
        unknown = [k for k in kw if k not in self._names and k not in self._names.values()]
        if unknown and self._names and not self._more:
            raise TypeError(f"{self.__name__} has no {', '.join(unknown)}; it takes {self.__signature__}")
        args = {self._names.get(k, k): v for k, v in kw.items()}
        return _value(_call("mcp.call", server=self._server, tool=self._spec["name"], args=args)["result"])

    def __repr__(self):
        first = (self._spec.get("description") or "").strip().split("\n")[0]
        return f"{self.__name__}{self.__signature__}  # {first[:100]}"


class Binary(bytes):
    """An image or the like, decoded: open("a.png", "wb").write(it)"""

    def __repr__(self):
        return f"<{len(self):,} bytes>"


def _value(r):
    """Structured result if there is one, else text (parsed if it is JSON). With images and the like, all of the content."""
    content, s = r.get("content") or [], r.get("structuredContent")
    texts = [c.get("text", "") for c in content if c.get("type") == "text"]
    if r.get("isError"):
        raise RuntimeError("\n".join(texts) or (json.dumps(s) if s else "the tool reported an error"))
    if len(texts) < len(content):
        for c in content:
            for part, k in ((c, "data"), (c.get("resource") or {}, "blob")):
                with contextlib.suppress(KeyError, TypeError, ValueError):
                    part[k] = Binary(base64.b64decode(part[k], validate=True))
        return content if s is None else r
    if s is not None:
        return s["result"] if isinstance(s, dict) and set(s) == {"result"} else s
    text = "\n".join(texts)
    try:
        return json.loads(text) if text[:1] in "[{" else text
    except ValueError:
        return text


class Server:
    """Print it to see its tools; server.tool? shows one in full."""

    def __init__(self, name):
        self._name, self._tools, self._about = name, None, ""

    def _load(self):
        found = _call("mcp.tools", server=self._name)  # a first start may download it, or ask the user
        specs, self._about = {t["name"]: t for t in found["tools"]}, found.get("instructions") or ""
        self._tools = {k: Tool(self._name, k, specs[name]) for k, name in _idents(specs).items()}
        return self._tools

    def __getattr__(self, k):
        if k.startswith("_"):
            raise AttributeError(k)
        tools = self._load()
        if k not in tools:
            raise AttributeError(f"{self._name} has no tool {k!r}; it has {', '.join(tools)}")
        return tools[k]

    def __dir__(self):
        return list(self._tools or self._load())

    def __repr__(self):
        tools = self._load().values()
        return "\n".join([f"{self._name}: {self._about}", *(f"  {t!r}" for t in tools)])


def servers(**kw):
    """{Python name: {"name", "status", "description"}}"""
    found = {s["name"]: s for s in state.call("mcp.list", **kw)["servers"]}
    return {k: found[name] for k, name in _idents(found, taken=("add", "login")).items()}


class Servers:
    """mcp shows the servers; mcp.name.tool(arg=...) calls one; mcp.add("name", url=... or command=[...]) connects one."""

    def add(self, name, url=None, command=None, env=None, headers=None, save=False):
        """Connect a server for this run (save=True: also for later runs). The user is asked to allow it."""
        _call("mcp.add", name=name, url=url, command=command, env=env, headers=headers, save=save)
        return Server(name)

    def login(self, name):
        """Ask the user to log in to a server in the browser."""
        _call("mcp.login", server=name)
        return "logged in"

    def __getattr__(self, k):
        if k.startswith("_"):
            raise AttributeError(k)
        names = servers()
        if k not in names:
            off = k in _idents(state.call("mcp.list").get("disabled", ()))
            raise AttributeError(f"the user has disabled the MCP server {k!r}" if off else f"no MCP server {k!r}; there are:\n{self}", name=k, obj=None)  # so that Python does not guess another name
        return Server(names[k]["name"])

    def __dir__(self):
        return [*servers(), "add", "login"]

    def __repr__(self):
        return "\n".join(f"{k}: {s['status']}" + (f" · {s['description']}" if s.get("description") else "") for k, s in servers().items()) or "no MCP servers; mcp.add('name', url=... or command=[...])"


mcp = Servers()
