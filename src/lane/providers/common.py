"""What the four APIs share: errors, HTTP with server-sent events, thinking levels, history, cost.

The rules for errors, thinking levels and history follow pi (github.com/earendil-works/pi, MIT).
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import html
import json
import math
import platform
import re
import socket
import sys
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import aclosing, contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib import metadata
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx2

from lane.core import config
from lane.core.config import LEVELS
from lane.core.wire import ChatMessage, ModelInfo

Emit = Callable[[str, str], object]  # emit("text" | "reasoning" | "tool", piece)
Body = dict[str, Any]  # what is asked of a model: {"messages", "tools", "thinking", …}, see docs/internals.md
Usage = dict[str, Any]  # {"input", "cached", "written", "output", "cost"}
Stream = Callable[..., Awaitable[dict]]  # async stream(model, body, key, emit, *, timeout)
APIS: dict[str, Stream] = {}  # see register()
# models, by name(), that rejected a change of level inside the conversation since lane started
REFUSED: set[str] = set()
# thinking tokens
BUDGETS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 16384,
    "max": 16384,
}


class ProviderError(Exception):
    """A failed model call: what happened and, in `advice`, what the user can do, unless lane tries it again. kind: auth|quota|rate|overload|context|model|bad|network."""

    def __init__(
        self,
        message: str,
        retry: bool | None = None,
        after: float | None = None,
        kind: str = "bad",
        advice: str = "",
    ) -> None:
        super().__init__(f"{message} {advice}".rstrip())
        retry = kind in ("rate", "overload", "network") if retry is None else retry
        self.what, self.retry, self.after, self.kind, self.advice = message, retry, after, kind, advice


def register(api: str, stream: Stream) -> None:
    """Teach lane another API: `async stream(model, body, key, emit, *, timeout)` as in docs/internals.md."""
    APIS[api] = stream


# -- errors ---------------------------------------------------------------------------------------------------

TOO_LONG = re.compile(  # pi's utils/overflow.ts
    r"prompt (is )?too long|prompt exceeds max length|request_too_large|decoded body exceeds \d+ bytes|input is too long"
    r"|exceeds (the )?context window|context window (exceeded|exceeds limit)|exceeds (the )?(model'?s )?maximum context length"
    r"|input token count.*exceeds the maximum|maximum prompt length is \d|reduce the length of the messages"
    r"|maximum context length is \d|context length is only \d|maximum allowed input length|longer than the model'?s context length"
    r"|exceeds the available context size|greater than the context length|exceeded model token limit"
    r"|configured context size|context[_ ]length[_ ]exceeded|context_window_exceeded|range of input length should be"
    r"|token limit exceeded|too many tokens(?! per)|too large for model with \d+ maximum context length",
    re.I,
)
NO_CREDIT = re.compile(
    r"insufficient.?(quota|balance|credits?)|billing|out of budget|exceeded your current quota"
    r"|credit balance|usage limit|UsageLimitError",
    re.I,
)
# "try again in 7m12.5s", "Please retry in 21 seconds"
AGAIN = re.compile(r"(?:re)?try (?:again )?(?:in|after) ((?:\d+(?:\.\d+)? ?(?:ms|h|m|s)[a-z]*,? ?)+)", re.I)
# sent as HTTP 400, too
BAD_KEY = re.compile(
    r"(incorrect|invalid) api.?key|api.?key (not valid|not found|expired|is invalid)|api_key_invalid", re.I
)
TYPES = {
    "authentication_error": "auth", "permission_error": "auth", "invalid_api_key": "auth",
    "insufficient_quota": "quota", "billing_error": "quota",
    "rate_limit_error": "rate", "rate_limit_exceeded": "rate",
    "overloaded_error": "overload", "api_error": "overload", "server_error": "overload", "timeout_error": "overload",
    "request_too_large": "context", "context_length_exceeded": "context",
    "invalid_request_error": "bad", "not_found_error": "bad", "invalid_prompt": "bad",
}  # fmt: skip
SAY = {
    "auth": (
        "did not accept the API key",
        "Check its key; /login {provider} stores another one, which counts more than {keys}.",
    ),
    "quota": ("reports no credit left, or a plan limit", "Top up the account or choose another model."),
    "rate": ("got too many requests", "Wait {time}, then send the message again."),
    "overload": ("has a problem of its own or is overloaded", "Try again {later} or choose another model."),
    "context": (
        "cannot take a conversation this long",
        "Choose a model with a larger context window, or use /compact if lane may not shorten it by itself.",
    ),
    "network": ("lost its connection in the middle of the reply", "Try again."),
    "bad": ("rejected the request", "Check the model id, and `compat` for this model in {file}."),
}


def file() -> str:
    """Where the user corrects what lane knows of a provider."""
    path = config.user_dir() / "models.json"
    return f"~/{path.relative_to(Path.home())}" if path.is_relative_to(Path.home()) else str(path)


def error(
    model: ModelInfo, kind: str, detail: str = "", retry: bool | None = None, after: float | None = None
) -> ProviderError:
    """A ProviderError in the words of SAY."""
    what, advice = SAY[kind]
    # hide before cutting: half a key is a leak
    detail = " ".join(hide(str(detail), model.get("secrets") or []).split())[:600].rstrip(".")
    keys = " and ".join([*(model.get("env") or []), file()])
    time = after and (f"{math.ceil(after / 60)} min" if after > 60 else f"{math.ceil(after)} s")
    later = f"in {time}" if time else "later"
    advice = advice.format(
        keys=keys, provider=model["provider"], time=time or "a little", later=later, file=file()
    )
    return ProviderError(
        f"{model['provider']} {what}{': ' + detail if detail else ''}.",
        retry,
        after,
        kind,
        advice,
    )


def refused(model: ModelInfo, why: str) -> ProviderError:
    """The provider does not want to answer this; neither the key nor the configuration is at fault."""
    return ProviderError(
        f"{model['provider']} stopped the reply: {why}. Rephrase the last message or choose another model."
    )


def web_page(model: ModelInfo, detail: str) -> ProviderError:
    """Not the provider has answered, or not at the address of its API. A train or hotel does that until one has signed in there."""
    detail = " ".join(hide(detail, model.get("secrets") or []).split())[:200]
    return ProviderError(
        f"{model['provider']} answered with a web page{': ' + detail if detail else ''}.",
        advice=f"If this network wants you to sign in, do that in a browser; else correct baseUrl in {file()}.",
    )


def hide(text: str, secrets: Iterable[str | None]) -> str:
    """Providers like to quote what they were sent."""
    for s in secrets:
        if s and len(s) > 3:
            text = text.replace(s, "***")
    return text


def at(model: ModelInfo, ids: str, *hosts: str) -> bool:
    """Is it one of these providers, also under another name?"""
    return model["provider"] in ids.split() or any(h in model["baseUrl"].lower() for h in hosts)


def is_glm(model: ModelInfo) -> bool:
    return at(model, "zai zai-api zai-coding-cn", "api.z.ai", "open.bigmodel.cn")


def is_openrouter(model: ModelInfo) -> bool:
    return at(model, "openrouter", "openrouter.ai")


def compat(model: ModelInfo) -> dict[str, Any]:
    """What lane knows of the server beside its API: a guess, corrected by the model's `compat`."""
    router = {"sendSessionAffinityHeaders": True, "sessionAffinityFormat": "openrouter"}
    given = {k: v for k, v in (model.get("compat") or {}).items() if v is not None}
    return {**(router if is_openrouter(model) else {}), **given}


def affinity(body: Body, c: dict[str, Any], openai: Sequence[str], other: Sequence[str]) -> dict[str, str]:
    """The headers that say which conversation it is, so that it goes to the server with its cache."""
    names = {"openrouter": ["x-session-id"], "openai": openai}
    return dict.fromkeys(names.get(c.get("sessionAffinityFormat", "openai"), other), conversation(body))


def billed(model: ModelInfo, used: Mapping[str, Any]) -> dict[str, float]:
    """{"cost": what OpenRouter says it took}, with the bill of the provider behind it if the key there is your own. Else {}."""
    if not is_openrouter(model) or not isinstance(used.get("is_byok"), bool):
        return {}
    parts: list[Any] = [used.get("cost")]
    more = used.get("cost_details") or {}
    if used["is_byok"]:
        whole = more.get("upstream_inference_cost")
        parts += (
            [whole]
            if whole is not None
            else [more.get("upstream_inference_prompt_cost"), more.get("upstream_inference_completions_cost")]
        )
    return {"cost": sum(parts)} if all(isinstance(x, int | float) and x >= 0 for x in parts) else {}


def failure(
    model: ModelInfo,
    body: dict[str, Any] | str,
    status: int = 0,
    headers: Mapping[str, str] | None = None,
) -> ProviderError:
    """Turn what a provider sent instead of a reply, or in the middle of one, into a ProviderError."""
    headers = headers or {}
    if 300 <= status < 400:
        return web_page(model, f"(HTTP {status}) {headers.get('location', '')}")
    if status in (0, 403, 404, 405) and "text/html" in headers.get("content-type", ""):
        title = re.search(r"(?is)<title\b[^>]*>(.*?)</title>", body)  # ty: ignore[no-matching-overload]
        return web_page(
            model, (f"(HTTP {status}) " if status else "") + (html.unescape(title[1]) if title else "")
        )
    try:
        data = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        # a web page
        data = {"message": re.sub(r"(?s)<(style|script)\b.*?(</\1>|\Z)|<[^<>]*>", " ", str(body)[:200_000])}
    err = data.get("error") or data
    err = err if isinstance(err, dict) else {"message": err}
    code = str(err.get("code") or "")
    names = [code, str(err.get("type") or ""), str(err.get("status") or "")]
    text = str(err.get("message") or err.get("msg") or data.get("message") or data.get("detail") or "")
    # OpenRouter: the upstream's words
    raw = err["metadata"].get("raw") if isinstance(err.get("metadata"), dict) else None
    if raw and str(raw) not in text:
        text += f" ({raw})"
    if not status and re.fullmatch(r"[45]\d\d", code):
        status = int(code)
    details = (
        [d for d in err.get("details") or [] if isinstance(d, dict)]
        if isinstance(err.get("details"), list)
        else []
    )
    everything = " ".join([*names, text])
    after = wait(headers, details, everything)
    if not status and not everything.strip():
        return ProviderError(
            f"{model['provider']} sent JSON that is neither an error nor a stream. Check `api` and baseUrl in {file()}."
        )

    kind, retry = next((TYPES[n] for n in names if n in TYPES), None), None
    glm = int(code) if is_glm(model) and code.isdigit() else 0
    if status == 413 or (  # a limit speaks of too many tokens, too, but those of a minute
        status != 429
        and TOO_LONG.search(everything)
        and not re.search("rate limit|too many requests|throttl", everything, re.I)
    ):
        kind = "context"
    elif glm == 1113 or 1308 <= glm <= 1321:  # balance and plan limits, sent as HTTP 429
        kind = "quota"
    elif glm in (1302, 1305):
        kind = "rate"
    elif (
        kind == "quota"
        or status == 402
        # Google's word for a limit of a day; a request that is larger than what fits into a minute
        or status == 429
        and re.search("PerDay|request too large", json.dumps(err), re.I)
    ):
        kind = "quota"
    # Google says "quota" and "billing" for limits per minute, too, also through a gateway
    elif status == 429 and (after or "RESOURCE_EXHAUSTED" in everything):
        kind = "rate"
    elif NO_CREDIT.search(re.sub(r"https?://\S+", "", everything)) and status in (0, 400, 403, 429):
        kind = "quota"
    elif (
        status in (401, 403)
        or status in (0, 400)
        and (kind == "auth" or BAD_KEY.search(everything + json.dumps(details)))
    ):
        kind = "auth"
    elif status == 429:
        kind = "rate"
    elif status in (408, 409) or status >= 500:
        kind = "overload"
    elif status:
        kind = "bad"
    elif kind is None:  # in the middle of a reply, so the request itself was fine
        kind = "overload"
    if headers.get("x-should-retry") in ("true", "false") and kind in ("rate", "overload", "bad"):
        retry = headers["x-should-retry"] == "true"
    label = ", ".join(
        x
        for x in (f"HTTP {status}" if status else "", f"code {code}" if code and code != str(status) else "")
        if x
    )
    return error(model, kind, " ".join(x for x in (label and f"({label})", text) if x), retry, after)


def wait(
    headers: Mapping[str, str], details: Sequence[Mapping[str, Any]] = (), text: str = ""
) -> float | None:
    """Seconds the provider asks us to wait, or None."""
    units = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    said = AGAIN.search(text)
    try:
        if headers.get("retry-after-ms"):
            seconds = float(headers["retry-after-ms"]) / 1000
        elif value := headers.get("retry-after"):
            seconds = (
                float(value)
                if re.fullmatch(r"[\d.]+", value)
                else (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            )
        else:
            seconds = next(
                (float(str(d["retryDelay"]).rstrip("s")) for d in details if d.get("retryDelay")),
                sum(
                    float(n) * units[u.lower()]
                    for n, u in re.findall(r"([\d.]+) ?(ms|h|m|s)", said[1] if said else "", re.I)
                ),
            )
        return seconds if seconds > 0 else None  # 0 is no hint: all tries would be over at once
    except (ValueError, TypeError):  # an unreadable hint is no hint
        return None


def broken_off(model: ModelInfo) -> ProviderError:
    what = f"The reply of {model['provider']} broke off before it was complete."
    return ProviderError(what, kind="network", advice="Try again.")


def ending(
    model: ModelInfo, word: str | None, known: Mapping[str, str], calls: object = (), why: str = ""
) -> str:
    """How a reply ended: stop, length or tool_calls. known: the API's words for that, and for kinds of errors."""
    if word is None:
        raise broken_off(model)
    how = known.get(word)
    if how in SAY:
        raise error(model, how, f"the reply ended with {word!r}")
    if how is None:
        raise refused(model, why or f"it ended with {word!r}")
    return "tool_calls" if calls and how == "stop" else how


# -- HTTP -----------------------------------------------------------------------------------------------------


async def sse(chunks: AsyncIterator[bytes]) -> AsyncGenerator[tuple[str, str]]:
    """Yield (event, data) of a server-sent event stream, whatever the pieces it arrives in."""
    rest, event, data = b"", "", []
    async for chunk in chunks:
        if not re.search(rb"[\r\n]", chunk) and not rest.endswith(
            b"\r"
        ):  # do not search a line of megabytes again for each piece
            rest += chunk
            continue
        *lines, rest = re.split(rb"\r\n|\n|\r(?!\Z)", rest + chunk)  # a \r at the end may be half of a \r\n
        for line in lines:
            if not line:
                if any(data):
                    yield event, "\n".join(data)
                event, data = "", []
                continue
            field, _, value = line.decode("utf-8", "replace").partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                data.append(value)
            elif field == "event":
                event = value
    if rest.startswith(b"data:"):
        data.append(rest[5:].decode("utf-8", "replace").strip())
    if any(data):
        yield event, "\n".join(data)


# reading them takes longer than everything else in a request
certificates = functools.cache(httpx2.create_ssl_context)


@functools.cache
def client() -> str:
    """How lane names itself to a provider: like pi/1.12.0 (linux; node/v24.1.0; x64) of pi."""
    with contextlib.suppress(metadata.PackageNotFoundError):
        python = f"python/{platform.python_version()}"
        return f"lane/{metadata.version('lane')} ({sys.platform}; {python}; {platform.machine()})"
    return "lane"


def headers(model: ModelInfo, own: dict[str, str]) -> httpx2.Headers:
    """Request headers; those of the model, already resolved, win over the API's own."""
    try:
        out = httpx2.Headers(
            {"user-agent": client(), "accept": "text/event-stream", "content-type": "application/json", **own}
        )
        for k, v in (model.get("headers") or {}).items():
            out[k] = v  # update() would send both of X-A and x-a
        bad = any(not v.isprintable() or not v.isascii() for v in out.values())
    except UnicodeEncodeError:
        bad = True
    if bad:
        raise ProviderError(
            f"The API key or a header of provider {model['provider']} has characters that cannot be sent. Store it again.",
            kind="auth",
        )
    return out


async def keepalive(event: str, info: dict[str, Any]) -> None:
    """Let the system ask a silent server whether it is still there. Else a reply that was on its way when the computer was
    suspended or changed its network would be waited for until the timeout."""
    if event.endswith("connect_tcp.complete"):
        sock = info["return_value"].get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in {
            "TCP_KEEPIDLE": 30,
            "TCP_KEEPALIVE": 30,
            "TCP_KEEPINTVL": 10,
            "TCP_KEEPCNT": 3,
        }.items():  # lost after a minute
            if hasattr(socket, name):  # KEEPALIVE is what macOS calls KEEPIDLE
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


async def post(
    model: ModelInfo,
    path: str,
    head: httpx2.Headers,
    payload: dict[str, Any],
    handle: Callable[[str, dict], bool | None],
    timeout: float,
) -> None:
    """Send a request and pass each event to handle(event, data) until that returns True or the stream ends.

    How long a server may be silent, stream() in __init__.py decides. Leaving early, also by cancellation, closes the connection.
    """
    base, _, query = model["baseUrl"].partition("?")
    who = model["provider"]
    url = base.rstrip("/") + path + (query and f"{'&' if '?' in path else '?'}{query}")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
    try:
        limits = httpx2.Timeout(None, connect=min(timeout, 30))
        async with (
            httpx2.AsyncClient(timeout=limits, verify=certificates()) as client,
            client.stream("POST", url, headers=head, content=data, extensions={"trace": keepalive}) as r,
        ):
            if r.status_code != 200 or any(
                x in r.headers.get("content-type", "") for x in ("application/json", "text/html")
            ):
                await r.aread()
                raise failure(model, r.text, r.status_code if r.status_code != 200 else 0, r.headers)
            async with aclosing(sse(r.aiter_bytes())) as events:
                async for event, text in events:
                    if text.strip() == "[DONE]":
                        return
                    if step(model, handle, event, text):
                        return
    except (httpx2.InvalidURL, httpx2.UnsupportedProtocol):
        raise ProviderError(
            f"The base URL of provider {who} is not a valid address. Correct baseUrl in {file()}."
        ) from None
    except httpx2.HTTPError as e:
        host = httpx2.URL(url).host
        raise ProviderError(
            f"The connection to {who} ({host}) failed: {str(e).rstrip('.') or type(e).__name__}.",
            kind="network",
            advice="Check the network and baseUrl, then try again.",
        ) from None


def step(model: ModelInfo, handle: Callable[[str, dict], bool | None], event: str, text: str) -> bool | None:
    with reading(model):
        data = json.loads(text)
        if data.get("error"):
            raise failure(model, data)
        return handle(event, data)


@contextmanager
def reading(model: ModelInfo) -> Generator[None]:
    """What a provider sent may lack any field; say so in a sentence."""
    try:
        yield
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as e:
        what = f"{type(e).__name__}: {e}"[:200]
        raise ProviderError(
            f"{model['provider']} sent something that is not a valid {model['api']} stream ({what}).",
            kind="network",
            advice=f"Try again; if it stays, check `api` and baseUrl in {file()}.",
        ) from None


# -- the request ----------------------------------------------------------------------------------------------


def levels(model: ModelInfo) -> list[str]:
    """The thinking levels a model offers."""
    if not model.get("reasoning"):
        return ["off"]
    given = model.get("thinkingLevelMap") or {}
    return [x for x in LEVELS if (given[x] is not None if x in given else x not in ("xhigh", "max"))]


def level(model: ModelInfo, wanted: str | None) -> str:
    """The nearest level the model offers, looking upwards first. No wish means medium, as in pi."""
    wanted = wanted or "medium"
    if wanted not in LEVELS:
        raise ProviderError(f"There is no thinking level {wanted!r}. Use one of: {', '.join(LEVELS)}.")
    offered, i = levels(model), LEVELS.index(wanted)
    return next((x for x in [*LEVELS[i:], *LEVELS[:i][::-1]] if x in offered), "off")


def marks(model: ModelInfo) -> bool:
    """Whether this model can change its level inside the conversation, which keeps the provider's cache of what came before."""
    known = model.get("api") in ("anthropic-messages", "openai-responses") and (
        model.get("compat") or {}
    ).get("supportsMidConvoEffort")
    return bool(known) and name(model) not in REFUSED


def changes(model: ModelInfo, body: dict[str, Any]) -> tuple[str, dict[int, str]]:
    """(level of the whole request, {index of a user message: the level from there on}).

    With marks() the first level stays at the top, so that the start of the request never changes. A user message without
    a reply does not count: its level may be the one the provider refused. A level that a hook set goes to the top.
    """
    now, asked, new = level(model, body.get("thinking")), [], None
    if now == "off" or not marks(model):
        return now, {}
    for i, m in enumerate(body["messages"]):
        if m["role"] == "user" and m.get("thinking"):
            new = i, level(model, m["thinking"])
        elif m["role"] == "assistant" and new:
            asked, new = [*asked, new], None
    asked = [x for x in [*asked, new] if x and x[1] != "off"]
    if not asked or asked[-1][1] != now:
        return now, {}
    return asked[0][1], {i: lvl for (_, old), (i, lvl) in pairwise(asked) if lvl != old}


def about_marks(e: ProviderError) -> bool:
    """Whether an error may be about the changes of level inside a request. Gateways are vague, so any rejected request counts."""
    return SAY["bad"][0] in str(e) or bool(re.search(r"output.config|configuration_update", str(e)))


def effort(model: ModelInfo, lvl: str) -> str:
    """The provider's word for a level."""
    return (model.get("thinkingLevelMap") or {}).get(lvl) or lvl


def sampling(model: ModelInfo, lvl: str) -> dict[str, Any]:
    return {
        **(model.get("samplingParams") or {}),
        **((model.get("samplingParamsByThinkingLevel") or {}).get(lvl) or {}),
    }


def max_tokens(model: ModelInfo, body: dict[str, Any]) -> int:
    """Output limit that still fits into the window next to the input, whose size is what lane knows of it, or a guess."""
    # 1e6 in a file is a float
    limit = int(min(body.get("max_tokens") or math.inf, model.get("maxTokens") or 16384))
    window = int(model.get("contextWindow") or 0)
    if not window:
        return limit
    used = (
        body.get("used")
        or len(json.dumps([[{**m, "native": None} for m in body["messages"]], body.get("tools")])) // 4
    )
    room = window - used - max(4096, used * 15 // 100)
    if room < 32768:
        room = min(32768, window - used - 4096)
    return min(limit, max(1024, room))


def conversation(body: dict[str, Any]) -> str:
    """An id that stays the same while a conversation grows; caches and routers of providers want one."""
    first = [m.get("content") for m in body["messages"][:2]]
    return "lane-" + hashlib.sha256(json.dumps(first).encode()).hexdigest()[:32]


def name(model: ModelInfo) -> str:
    return f"{model['provider']}/{model['id']}"


def history(model: ModelInfo, body: dict[str, Any], limit: int = 64) -> list[ChatMessage]:
    """The messages, cleaned for this model: reasoning and native parts only if it wrote them itself; ids, names and
    arguments of tool calls in a form every API accepts."""
    ids, used, out = {}, set(), []
    for m in body["messages"]:
        m = dict(m)
        if m["role"] == "assistant":
            own = m.get("model") == name(model)
            if not own:
                m.pop("reasoning_content", None)
            if not own or (m.get("native") or {}).get("api") != model["api"]:
                m.pop("native", None)
            calls: list[dict[str, str]] = []
            for c in m.get("tool_calls") or []:
                id = c["id"] if own else short(c["id"], limit)
                if id in used and not own:  # some servers count from call_0 in every reply
                    id = short(f"{id}|{len(used)}", limit)
                ids[c["id"]] = id
                used.add(id)
                calls.append({"id": id, "name": plain(c["name"]), "arguments": valid(c.get("arguments"))})
            m["tool_calls"] = calls
        elif m["role"] == "tool":
            m["tool_call_id"] = ids.get(m["tool_call_id"], m["tool_call_id"])
            m |= {"name": plain(m.get("name")), "content": m["content"] or "(no tool output)"}  # ty: ignore[invalid-argument-type]
        out.append(m)
    return out


def apart(messages: list[ChatMessage]) -> list[ChatMessage]:
    """For APIs whose tool results are only text: the pictures of results come in a message after them."""
    out, held = [], []
    for m in [*messages, None]:
        if held and (m is None or m["role"] != "tool"):
            out.append({"role": "user", "content": "[the pictures of the results above]", "images": held})
            held = []
        if m and m["role"] == "tool":
            held = [*held, *m.pop("images", [])]
        out += [m] * (m is not None)
    return out


def short(id: str, limit: int) -> str:
    """A tool-call id of another provider in at most `limit` plain characters."""
    if re.fullmatch(rf"[\w-]{{1,{limit}}}", id, re.A):
        return id
    return (
        re.sub(r"[^\w-]", "_", id, flags=re.A)[: limit - 9]
        + "_"
        + hashlib.sha256(id.encode()).hexdigest()[:8]
    )


def plain(name: str) -> str:
    """A tool's name as APIs accept it: a model may have made up `os.listdir`, and that must not block the conversation for ever."""
    return re.sub(r"[^\w-]", "_", name or "unknown", flags=re.A)[:64]


def valid(arguments: str) -> str:
    """Arguments as the text of a JSON object; what the model garbled is passed back as it was, inside one."""
    for strict in (
        True,
        False,
    ):  # a line break as it is runs, too (arguments() in core/wire.py), but is not JSON
        with contextlib.suppress(ValueError):
            if isinstance(args := json.loads(arguments or "{}", strict=strict), dict):
                text = json.dumps(args, allow_nan=False)  # Python reads Infinity, but it is not JSON
                return (arguments or "{}") if strict else text
    return json.dumps({"invalid_arguments": arguments})


def own_ids(calls: list[dict], key: str = "id") -> list[dict]:
    """Give each call an id of its own, in place: servers and plugins may leave them out, repeat them or send numbers."""
    used: set[str] = set()
    for c in calls:
        id = str(c.get(key) or "")
        c[key] = id if id and id not in used else f"call_{uuid.uuid4().hex[:24]}"
        used.add(c[key])
    return calls


def answer(
    text: str, reasoning: str | None, calls: Sequence[Mapping[str, Any]] | None, native: dict | None = None
) -> ChatMessage:
    """The assistant message in lane's form. Some servers and plugins send arguments as an object."""
    m: ChatMessage = {"role": "assistant", "content": text or ""}
    if reasoning:
        m["reasoning_content"] = reasoning
    if calls:
        m["tool_calls"] = []
        for c in own_ids([dict(c) for c in calls]):
            args = c.get("arguments") or "{}"
            m["tool_calls"].append(
                {
                    "id": c["id"],
                    "name": str(c["name"] or ""),
                    "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                }
            )
    if native:
        m["native"] = native
    return m


# -- cost -----------------------------------------------------------------------------------------------------


def told(u: Mapping[str, Any]) -> dict[str, Any]:
    """What an event says of the usage. A zero says nothing: Anthropic ends with one for what it has said before."""
    return {k: v for k, v in u.items() if v or "token" not in k.lower()}


def used(read: int | None, cached: int | None, written: int | None, output: int | None) -> Usage:
    """Tokens in lane's form, of an API that counts what came from the cache among what it has read."""
    fresh = max(0, (read or 0) - (cached or 0) - (written or 0))
    return {"input": fresh, "cached": cached or 0, "written": written or 0, "output": output or 0}


def cost(model: ModelInfo, usage: Mapping[str, float] | None, when: datetime | None = None) -> float | None:
    """US dollars for one reply, or None if the price is unknown.

    `cost.tiers` as in pi. `cost.peak` is lane's own: {"factor": 2, "days": [0 = Monday, …], "utc": [["01:00", "04:00"], …]}.
    """
    rates = model.get("cost")
    if not rates or usage is None:
        return None
    total = usage["input"] + usage["cached"] + usage["written"]
    fitting = [t for t in rates.get("tiers") or [] if total > t["inputTokensAbove"]]
    peak = rates.get("peak")
    if fitting:
        rates = max(fitting, key=lambda t: t["inputTokensAbove"])
    fields = {"input": "input", "output": "output", "cached": "cacheRead", "written": "cacheWrite"}
    dollars = sum(usage[k] * (rates.get(f) or 0) for k, f in fields.items()) / 1e6
    if peak:
        when, factor = when or datetime.now(UTC), peak["factor"]
        if when.weekday() in peak["days"] and any(a <= when.strftime("%H:%M") < b for a, b in peak["utc"]):
            dollars *= factor
    return dollars
