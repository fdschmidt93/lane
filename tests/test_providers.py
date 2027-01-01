"""Providers against a local fake server that replays streams of recorded shape, cut at awkward places."""

import asyncio
import concurrent.futures
import json
import math
import os
import re
import socket
import ssl
import stat
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lane import providers
from lane.providers import ProviderError, Registry, common, cost, registry, remove_key, store_key, stream

KEY = "sk-secret-123456"
TOOLS = [
    {
        "name": "python",
        "description": "Run",
        "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
    }
]


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    """No key, home or proxy of the real user is in reach."""
    for k in list(os.environ):
        if k.upper().endswith(("_KEY", "_TOKEN", "_PROXY")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class Server:
    """Answers each request with the next of `replies`: (status, headers, body bytes); records what it was sent."""

    def __init__(self):
        self.replies, self.requests, self.size, self.hang, self.closed = [], [], 7, False, asyncio.Event()

    async def start(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def serve(self, reader, writer):
        try:
            line, *rows = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            head = {k.lower(): v for k, v in (r.split(": ", 1) for r in rows if r)}
            if "content-length" not in head:  # what models it has, which it does not say
                return writer.write(b"HTTP/1.1 404 X\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
            body = json.loads(await reader.readexactly(int(head["content-length"])))
            self.requests.append({"path": line.split()[1], "headers": head, "body": body})
            status, extra, data = self.replies.pop(0)
            fields = {
                "content-type": "text/event-stream",
                "transfer-encoding": "chunked",
                "connection": "close",
                **extra,
            }
            writer.write(
                f"HTTP/1.1 {status} X\r\n{''.join(f'{k}: {v}\r\n' for k, v in fields.items())}\r\n".encode()
            )
            for i in range(0, len(data), self.size):
                piece = data[i : i + self.size]
                writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                await writer.drain()
            if self.hang:
                await reader.read()  # returns when the other side closes
                self.closed.set()
                return
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    def reply(self, *events, status=200, end="", **headers):
        """Events are dicts, (name, dict) pairs or raw text."""
        out = ""
        for e in events:
            if isinstance(e, str):
                out += e
            else:
                name, data = e if isinstance(e, tuple) else (None, e)
                out += (
                    f"event: {name}\r\n" if name else ""
                ) + f"data: {json.dumps(data, ensure_ascii=False)}\r\n\r\n"
        self.replies.append(
            (status, {k.replace("_", "-"): v for k, v in headers.items()}, (out + end).encode())
        )

    def refuse(self, status, body, **headers):
        self.reply(
            body if isinstance(body, str) else json.dumps(body),
            status=status,
            content_type="application/json",
            **headers,
        )


@pytest.fixture
async def server():
    s = await Server().start()
    yield s
    s.server.close()


@pytest.fixture
def models(tmp_path, server):
    """A registry whose providers all live on the fake server."""
    names = ["zai", "deepseek", "openai", "anthropic", "google", "openrouter", "xai", "opencode"]
    write(tmp_path / "models.json", {n: {"baseUrl": server.url} for n in names})
    return Registry(tmp_path)


def write(path, providers):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": providers}))


async def ask(model, messages=None, tools=TOOLS, key=KEY, **body):
    """One request; returns the reply and everything emitted, joined per kind."""
    out = {"text": "", "reasoning": "", "tool": ""}

    def emit(kind, text):
        out[kind] += text

    messages = messages or [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "héllo ☃"},
    ]
    reply = await stream(
        model, {"messages": messages, "tools": tools, "thinking": "high", **body}, key, emit, timeout=5
    )
    return reply, out


def turn(reply, model, *results, then="go on"):
    """The conversation after a reply."""
    out = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "héllo ☃"},
        reply["message"],
    ]
    calls = reply["message"].get("tool_calls") or []
    out += [
        {"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": r}
        for c, r in zip(calls, results, strict=True)
    ]
    return out + ([{"role": "user", "content": then}] if then else [])


async def failing(*args, **kw):
    with pytest.raises(ProviderError) as e:
        await ask(*args, **kw)
    assert KEY not in str(e.value) and KEY not in repr(e.value)
    return e.value


# -- server-sent events ---------------------------------------------------------------------------------------


async def test_sse_split_everywhere():
    data = (
        ": keep-alive\r\n\r\nevent: a\r\ndata: é☃\r\ndata: 2\r\n\r\ndata:x\n\ndata: y\r\rdata: last".encode()
    )
    want = [("a", "é☃\n2"), ("", "x"), ("", "y"), ("", "last")]
    for size in range(1, len(data) + 1):

        async def chunks(size=size):
            for i in range(0, len(data), size):
                yield data[i : i + size]

        assert [e async for e in common.sse(chunks())] == want, size


# -- openai-completions ---------------------------------------------------------------------------------------


def delta(finish=None, usage=None, **d):
    return {
        "id": "1",
        "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
        **({"usage": usage} if usage else {}),
    }


def fragment(i, id=None, name=None, args=""):
    return {
        "index": i,
        **({"id": id, "type": "function"} if id else {}),
        "function": {**({"name": name} if name else {}), "arguments": args},
    }


def two_calls(usage):
    return [
        ": keep-alive\n\n",
        delta(role="assistant", content=None, reasoning_content=""),
        delta(reasoning_content="Hm "),
        delta(reasoning_content="ünd"),
        delta(content="Lo"),
        delta(content="ok ☃"),
        delta(tool_calls=[fragment(0, "c1", "python")]),
        delta(tool_calls=[fragment(1, "c2", "python", '{"co')]),
        delta(tool_calls=[fragment(0, args='{"code": "1"}'), fragment(1, args='de": "é"}')]),
        delta("tool_calls", usage, content=""),
        "data: [DONE]\n\n",
    ]


@pytest.mark.parametrize("size", [1, 7, 100000])
async def test_deepseek(server, models, size):
    server.size = size
    model = models.find("deepseek-flash")
    server.reply(
        *two_calls(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "prompt_cache_hit_tokens": 600,
                "prompt_cache_miss_tokens": 400,
            }
        )
    )
    reply, out = await ask(model)
    m = reply["message"]
    assert m == {
        "role": "assistant", "content": "Look ☃", "reasoning_content": "Hm ünd", "model": "deepseek/deepseek-flash",
        "tool_calls": [{"id": "c1", "name": "python", "arguments": '{"code": "1"}'}, {"id": "c2", "name": "python", "arguments": '{"code": "é"}'}],
    }  # fmt: skip
    assert reply["finish"] == "tool_calls"
    assert out["text"] == "Look ☃" and out["reasoning"] == "Hm ünd" and out["tool"].startswith("python")
    usage = dict(reply["usage"])
    base = (400 * 0.15 + 600 * 0.003 + 100 * 0.6) / 1e6
    assert usage.pop("cost") in (pytest.approx(base), pytest.approx(2 * base))
    assert usage == {"input": 400, "cached": 600, "written": 0, "output": 100}

    sent = server.requests[0]
    assert sent["path"] == "/chat/completions" and sent["headers"]["authorization"] == f"Bearer {KEY}"
    assert sent["body"] == {
        "model": "deepseek-flash", "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 384000,
        "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "héllo ☃"}],
        "tools": [{"type": "function", "function": {**TOOLS[0], "strict": False}}],
        "thinking": {"type": "enabled"}, "reasoning_effort": "high",
    }  # fmt: skip

    server.reply(delta("stop", content="done"), end="data: [DONE]\n\n")
    old = {
        "role": "assistant",
        "content": "from elsewhere",
        "reasoning_content": "private",
        "model": "other/x",
    }
    await ask(model, [*turn(reply, model, "one", ""), old, {"role": "user", "content": "?"}])
    sent = server.requests[1]["body"]["messages"]
    call = lambda id, args: {"id": id, "type": "function", "function": {"name": "python", "arguments": args}}
    assert sent[2:] == [
        {
            "role": "assistant",
            "content": "Look ☃",
            "reasoning_content": "Hm ünd",
            "tool_calls": [call("c1", '{"code": "1"}'), call("c2", '{"code": "é"}')],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "one"},
        {"role": "tool", "tool_call_id": "c2", "content": "(no tool output)"},
        {"role": "user", "content": "go on"},
        {
            "role": "assistant",
            "content": "from elsewhere",
            "reasoning_content": "",
        },  # the field must be there, the words are not its own
        {"role": "user", "content": "?"},
    ]


async def test_glm_request(server, models):
    model = models.find("zai/glm-5.4")
    for thinking, effort in (
        ("off", "low"),
        ("low", "low"),
        ("medium", "high"),
        (None, "high"),
        ("max", "max"),
    ):
        server.reply(delta("stop", {"prompt_tokens": 1, "completion_tokens": 1}, content="x"))
        await ask(model, thinking=thinking)
        sent = server.requests[-1]["body"]
        assert sent["thinking"] == {"type": "enabled", "clear_thinking": False}
        assert sent["reasoning_effort"] == effort and sent["tool_stream"] is True
        assert (
            sent["max_tokens"] == 131072
            and sent["stream_options"] == {"include_usage": True}
            and "store" not in sent
            and "tool_choice" not in sent
        )
    server.reply(delta("stop", content="x"))
    await ask(model, tools=[])
    assert "tools" not in server.requests[-1]["body"] and "tool_stream" not in server.requests[-1]["body"]


@pytest.mark.parametrize("reason, kind, retry", [
    ("network_error", "network", True), ("sensitive", "bad", False), ("model_context_window_exceeded", "context", False), (None, "network", True),
])  # fmt: skip
async def test_failure_inside_a_stream(server, models, reason, kind, retry):
    server.reply(delta(content="par"), *([delta(reason)] if reason else []))
    e = await failing(models.find("zai/glm-5.4"))
    assert (e.kind, e.retry) == (kind, retry)


def routed(text, limit=""):
    """What OpenRouter makes of a limit of Google."""
    err = {"code": 429, "message": f"You exceeded your current quota, please check your plan and billing details. {text}", "details": [{"quotaId": limit}]}  # fmt: skip
    return {
        "error": {
            "code": 429,
            "message": "Provider returned error",
            "metadata": {"raw": json.dumps({"error": err})},
        }
    }


@pytest.mark.parametrize("status, body, kind, retry", [
    (429, {"error": {"code": "1302", "message": "Rate limit"}}, "rate", True),
    (429, {"error": {"code": 1305, "message": "busy"}}, "rate", True),
    (429, {"error": {"code": "1113", "message": "Insufficient balance"}}, "quota", False),
    (429, {"error": {"code": 1308, "message": "Usage limit reached"}}, "quota", False),
    (429, {"error": {"code": "1321", "message": "x"}}, "quota", False),
    (429, {"error": {"code": "rate_limit_exceeded", "message": "Try again in 15s. Need more tokens? Upgrade at https://console.groq.com/settings/billing"}}, "rate", True),
    (429, {"error": {"type": "rate_limit_error", "message": "You exceeded your current quota, please check your plan and billing details"}}, "quota", False),
    (429, {"error": {"message": "Too many tokens, please wait before trying again."}}, "rate", True),
    (400, {"error": {"message": "ThrottlingException: Too many tokens, please wait before trying again."}}, "bad", False),
    (429, {"error": {"code": "rate_limit_exceeded", "message": "Request too large for m on tokens per min (TPM): Limit 30000, Requested 50000."}}, "quota", False),
    (429, routed("Please retry in 21.5s."), "rate", True),
    (429, routed("Please retry in 21.5s.", "GenerateRequestsPerDayPerProject"), "quota", False),
    (401, {"error": {"code": "1000", "message": f"bad key {KEY}"}}, "auth", False),
    (400, {"error": {"code": "1261", "message": "Prompt exceeds max length"}}, "context", False),
    (400, {"error": {"message": "unknown field", "type": "invalid_request_error"}}, "bad", False),
    (402, {"error": {"message": "Insufficient Balance", "type": "unknown_error"}}, "quota", False),
    (503, "<html><body>down</body></html>", "overload", True),
    (200, {"error": {"code": "1305", "message": "busy"}}, "rate", True),
])  # fmt: skip
async def test_refusals(server, models, status, body, kind, retry):
    server.refuse(status, body)
    e = await failing(models.find("zai/glm-5.4"))
    assert (e.kind, e.retry) == (kind, retry), str(e)
    assert str(e).startswith("zai ") and str(e).endswith(".") and "<" not in str(e)


async def test_wait_and_mid_stream_error(server, models):
    server.refuse(429, {"error": {"message": "slow down", "type": "rate_limit_error"}}, retry_after="7")
    assert (await failing(models.find("deepseek-flash"))).after == 7
    server.refuse(429, {"error": {"message": "slow down"}}, retry_after="3600")
    assert "Wait 60 min, then" in str(await failing(models.find("deepseek-flash")))
    server.refuse(429, {"error": {"message": "Limit 100, used 99. Please try again in 1m12.5s. More: …"}})
    assert (await failing(models.find("deepseek-flash"))).after == 72.5
    server.refuse(503, {"error": {"message": "down for now"}}, retry_after="600")
    assert "Try again in 10 min or" in str(await failing(models.find("deepseek-flash")))
    server.refuse(429, {"error": {"message": "slow down"}}, retry_after="0")
    assert (await failing(models.find("deepseek-flash"))).after is None
    server.reply(
        delta(content="a"),
        {"error": {"code": 502, "message": "Provider returned error", "metadata": {"raw": "upstream died"}}},
    )
    e = await failing(models.find("deepseek-flash"))
    assert e.kind == "overload" and e.retry and "upstream died" in str(e)
    server.reply("data: {broken\n\n")
    assert (await failing(models.find("deepseek-flash"))).kind == "network"


async def test_openai_style_and_compat(server, tmp_path):
    plain = {"id": "m", "reasoning": True}
    write(tmp_path / "models.json", {
        "a": {"baseUrl": server.url, "api": "openai-completions", "models": [plain]},
        "qwen": {"baseUrl": server.url, "api": "openai-completions", "models": [{**plain, "compat": {"thinkingFormat": "qwen", "thinkingTokenBudgetField": "thinking_budget"}}]},
        "tpl": {"baseUrl": server.url, "api": "openai-completions", "compat": {"thinkingFormat": "chat-template", "chatTemplateKwargs": {"think": {"$var": "thinking.enabled"}, "how": {"$var": "thinking.effort", "omitWhenOff": True}, "x": 1}}, "models": [plain]},
        "old": {"baseUrl": server.url, "api": "openai-completions", "models": [{"id": "m", "maxTokens": 100, "samplingParams": {"temperature": 1, "top_p": 0.9}, "samplingParamsByThinkingLevel": {"off": {"temperature": 0}},
                "compat": {"maxTokensField": "max_tokens", "requiresToolResultName": True, "requiresAssistantAfterToolResult": True, "supportsStore": False, "supportsUsageInStreaming": False, "supportsFinishReason": False}}]},
    })  # fmt: skip
    models = Registry(tmp_path)
    extra = {}
    for name in ("a", "qwen", "tpl", "old"):
        server.reply(
            delta(None if name == "old" else "stop", content="x"),
            {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 1}},
        )
        messages = [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "a|b", "name": "python", "arguments": "{oops"}],
            },
            {"role": "tool", "tool_call_id": "a|b", "name": "python", "content": "r"},
            {"role": "user", "content": "q"},
        ]
        reply, _ = await ask(models.find(f"{name}/m"), messages)
        assert (
            reply["usage"] == {"input": 9, "cached": 0, "written": 0, "output": 1, "cost": 0}
            and reply["finish"] == "stop"
        )
        extra[name] = {
            k: v
            for k, v in server.requests[-1]["body"].items()
            if k not in ("model", "messages", "tools", "stream")
        }
    usage = {"stream_options": {"include_usage": True}, "store": False, "max_completion_tokens": 16384}
    assert extra["a"] == {**usage, "reasoning_effort": "high"}
    assert extra["qwen"] == {
        **usage,
        "enable_thinking": True,
        "reasoning_effort": "high",
        "thinking_budget": 15360,
    }
    assert extra["tpl"] == {**usage, "chat_template_kwargs": {"think": True, "how": "high", "x": 1}}
    assert extra["old"] == {"max_tokens": 100, "temperature": 0, "top_p": 0.9}
    rows = server.requests[-1]["body"]["messages"]
    assert [m["role"] for m in rows] == ["user", "assistant", "tool", "assistant", "user"] and rows[2][
        "name"
    ] == "python"
    call = rows[1]["tool_calls"][0]
    assert call["id"] == rows[2]["tool_call_id"] != "a|b" and json.loads(call["function"]["arguments"]) == {
        "invalid_arguments": "{oops"
    }


async def test_openrouter(server, models):
    model = models.find("openrouter/anthropic/claude-opus-4.5:batch")
    server.reply(
        delta(
            reasoning="A",
            reasoning_details=[{"type": "reasoning.text", "text": "A", "index": 0, "format": "f"}],
        ),
        delta(reasoning="B", reasoning_details=[{"type": "reasoning.text", "text": "B", "index": 0}]),
        delta(reasoning_details=[{"type": "reasoning.text", "signature": "sig", "index": 0}]),
        delta("stop", content="hi"),
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cost": 0.5,
                "is_byok": False,
                "prompt_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 3},
            },
        },
    )
    reply, out = await ask(model)
    assert out["reasoning"] == "AB" and reply["usage"] == {
        "input": 3,
        "cached": 4,
        "written": 3,
        "output": 2,
        "cost": 0.5,
    }
    sent = server.requests[0]
    assert sent["body"]["reasoning"] == {"effort": "high"} and sent["headers"]["x-session-id"].startswith(
        "lane-"
    )
    assert (
        sent["body"]["messages"][0]["content"][0]["cache_control"]
        == {"type": "ephemeral"}
        == sent["body"]["tools"][-1]["cache_control"]
    )
    server.reply(delta("stop", content="x"))
    await ask(model, turn(reply, model))
    sent = server.requests[1]["body"]["messages"]
    assert sent[2] == {
        "role": "assistant",
        "content": "hi",
        "reasoning_details": [
            {"type": "reasoning.text", "text": "AB", "index": 0, "format": "f", "signature": "sig"}
        ],
    }
    server.reply(delta("stop", content="x"))
    await ask(
        model,
        [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "look", "images": [{"mime": "image/png", "data": "AA=="}]},
        ],
    )
    text, picture = server.requests[2]["body"]["messages"][1]["content"]
    assert text["cache_control"] == {"type": "ephemeral"} and picture["type"] == "image_url"


async def test_opencode_is_told_which_conversation_it_is(server, models):
    model, first = (
        models.find("opencode/big-pickle"),
        [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "a"}],
    )
    for messages in (
        first,
        [*first, {"role": "assistant", "content": "x"}, {"role": "user", "content": "b"}],
        [first[0], {"role": "user", "content": "c"}],
    ):
        server.reply(delta("stop", content="x"))
        await ask(model, messages)
    one, same, other = (r["headers"]["x-opencode-session"] for r in server.requests)
    assert one == same != other


async def test_calls_without_index(server, models):
    call = lambda id, name, args: {"id": id, "function": {"name": name, "arguments": args}}
    server.reply(
        delta(tool_calls=[call("a", "x", "{}")]),
        delta("stop", tool_calls=[{**call("b", "y", "{}"), "index": 0}]),
    )
    reply, _ = await ask(models.find("deepseek-flash"))
    assert [(c["id"], c["name"]) for c in reply["message"]["tool_calls"]] == [
        ("a", "x"),
        ("b", "y"),
    ] and reply["finish"] == "tool_calls"


async def test_calls_without_ids_or_with_objects(server, models):
    call = lambda name, args, **more: {"function": {"name": name, "arguments": args}, **more}
    two = [("x", '{"a": 1}'), ("y", '{"b": 2}')]
    for more in (
        {},
        {"index": 0},
        {"index": 0, "id": ""},
        {"id": "same"},
    ):  # every piece belongs to the same place, as far as the server says
        server.reply(
            delta(tool_calls=[call("x", '{"a": 1}', **more)]),
            delta(
                tool_calls=[call("y", "", **more), {**call(None, '{"b"'), **more}, call("y", ": 2}", **more)]
            ),
            delta("stop"),
        )
        calls = (await ask(models.find("deepseek-flash")))[0]["message"]["tool_calls"]
        assert (
            [(c["name"], c["arguments"]) for c in calls] == two
            and len({c["id"] for c in calls}) == 2
            and all(c["id"] for c in calls)
        )
    server.reply(
        delta(tool_calls=[call("x", {"a": 1}, id="same", index=0), call("y", {"b": 2}, id="same", index=1)]),
        delta("stop"),
    )
    reply, out = await ask(models.find("deepseek-flash"))
    calls = reply["message"]["tool_calls"]
    assert (
        [(c["name"], c["arguments"]) for c in calls] == two
        and calls[0]["id"] == "same" != calls[1]["id"]
        and out["tool"] == 'x{"a": 1}y{"b": 2}'
    )
    server.reply(delta(tool_calls=[call("x", "{}", id=7, index=0)]), delta("stop"))
    assert (await ask(models.find("deepseek-flash")))[0]["message"]["tool_calls"][0][
        "id"
    ] == "7"  # a number blocked every later request


@pytest.mark.parametrize("ids", [(None, None), ("call_0", "call_0"), (1, 2)])
@pytest.mark.parametrize(
    "name", ["anthropic/claude-sonnet-5", "openai/gpt-5.4", "google/gemini-3.1-pro-preview"]
)
async def test_bad_ids_of_calls(server, models, name, ids):
    """The parts that go back unchanged refer to the calls, so both need the same new ids."""
    if "google" in name:
        events = [
            gemini(
                *(
                    {"functionCall": {"id": i, "name": "python", "args": {}}, "thoughtSignature": "s"}
                    for i in ids
                ),
                finish="STOP",
            )
        ]
    elif "openai" in name:
        events = [
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {"type": "function_call", "call_id": i, "name": "python", "arguments": "{}"}
                        for i in ids
                    ],
                },
            }
        ]
    else:
        parts = [
            {"type": "thinking", "thinking": "hm", "signature": "s"},
            *({"type": "tool_use", "id": i, "name": "python", "input": {}} for i in ids),
        ]
        events = [
            {"type": "message_start", "message": {}},
            *({"type": "content_block_start", "index": n, "content_block": b} for n, b in enumerate(parts)),
        ]
        events += [{"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"}]
    server.reply(*events)
    reply, _ = await ask(models.find(name))
    server.reply("data: [DONE]\n\n")
    await failing(models.find(name), turn(reply, None, "a", "b"))
    body = server.requests[1]["body"]
    sent = re.findall(
        r'"(?:id|call_id|tool_use_id)": ("[^"]*"|[^,}]*)',
        json.dumps(body.get("contents") or body.get("input") or body["messages"]),
    )
    assert (
        len(sent) == 4 and sent[:2] == sent[2:] and len(set(sent)) == 2 and all(len(i) > 2 for i in sent)
    ), sent


@pytest.mark.parametrize(
    "name",
    [
        "anthropic/claude-sonnet-5",
        "openai/gpt-daybreak-blue-latest",
        "google/gemini-3.1-pro-preview",
        "deepseek/deepseek-flash",
    ],
)
async def test_what_one_model_garbled_does_not_block_another(server, models, name):
    """Ids that start again in every reply, and a made-up tool name: each API refuses one of them, and then every later request."""
    history = [{"role": "user", "content": "q"}]
    for _ in range(2):
        call = {"id": "call_0", "name": "os.listdir", "arguments": '{"wait": Infinity}'}
        history += [
            {"role": "assistant", "content": "", "tool_calls": [call], "model": "local/m"},
            {"role": "tool", "tool_call_id": "call_0", "name": "os.listdir", "content": "r"},
        ]
    server.reply("data: [DONE]\n\n")
    await failing(models.find(name), history)
    sent = json.dumps(
        server.requests[0]["body"][
            "contents" if "google" in name else "input" if "openai" in name else "messages"
        ]
    )
    ids = re.findall(r'"(?:id|call_id|tool_use_id|tool_call_id)": "([^"]*)"', sent)
    assert "os.listdir" not in sent and "os_listdir" in sent
    json.loads(
        re.sub(r'"(?:\\.|[^"\\])*"', '""', sent), parse_constant=lambda x: pytest.fail(f"{x} is not JSON")
    )
    assert len(ids) == 4 and ids[0] == ids[1] != ids[2] == ids[3], ids


# -- openai-responses -----------------------------------------------------------------------------------------


def responses(status="completed", **end):
    thought = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": "Plan"}],
        "encrypted_content": "ENC",
    }
    words = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "Lök"}],
    }
    calls = [
        {
            "type": "function_call",
            "id": f"fc_{i}",
            "call_id": f"call_{i}",
            "name": "python",
            "arguments": '{"code": "%d"}' % i,
        }
        for i in (1, 2)
    ]
    usage = {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 10},
        "output_tokens": 20,
    }
    events = [
        {"type": "response.created", "response": {}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**thought, "summary": []}},
        {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "Plan"},
        {"type": "response.output_item.done", "output_index": 0, "item": thought},
        {"type": "response.output_item.added", "output_index": 1, "item": {**words, "content": []}},
        {"type": "response.output_text.delta", "output_index": 1, "delta": "Lö"},
        {"type": "response.output_text.delta", "output_index": 1, "delta": "k"},
        {"type": "response.output_item.done", "output_index": 1, "item": words},
        *(
            {"type": "response.output_item.added", "output_index": i + 1, "item": {**c, "arguments": ""}}
            for i, c in enumerate(calls, 1)
        ),
        {"type": "response.function_call_arguments.delta", "output_index": 3, "delta": '{"code": "2"}'},
        {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '{"code": "1"}'},
        *(
            {"type": "response.output_item.done", "output_index": i + 1, "item": c}
            for i, c in enumerate(calls, 1)
        ),
        {"type": f"response.{status}", "response": {"status": status, "usage": usage, **end}},
    ]
    return [(e["type"], e) for e in events], thought


async def test_responses(server, models):
    model = models.find("openai/gpt-daybreak-blue-latest")
    events, thought = responses()
    server.reply(*events)
    reply, out = await ask(model)
    m = reply["message"]
    assert (m["content"], m["reasoning_content"], reply["finish"]) == ("Lök", "Plan", "tool_calls")
    assert m["tool_calls"] == [
        {"id": f"call_{i}", "name": "python", "arguments": '{"code": "%d"}' % i} for i in (1, 2)
    ]
    assert out["text"] == "Lök" and out["reasoning"] == "Plan" and out["tool"].startswith("pythonpython{")
    assert {k: v for k, v in reply["usage"].items() if k != "cost"} == {
        "input": 30,
        "cached": 60,
        "written": 10,
        "output": 20,
    }
    assert reply["usage"]["cost"] == pytest.approx((30 * 5 + 60 * 0.5 + 10 * 6.25 + 20 * 30) / 1e6)
    sent = server.requests[0]
    first = [
        {"role": "developer", "content": "Be brief."},
        {"role": "user", "content": [{"type": "input_text", "text": "héllo ☃"}]},
    ]
    cache = sent["body"].pop("prompt_cache_key")
    assert sent["path"] == "/responses" and sent["body"] == {
        "model": model["id"], "input": first, "stream": True, "store": False, "max_output_tokens": 128000,
        "tools": [{"type": "function", **TOOLS[0], "strict": False}],
        "reasoning": {"effort": "high", "summary": "auto"}, "include": ["reasoning.encrypted_content"],
    }  # fmt: skip

    server.reply(*events)
    history = turn(reply, model, "1", "2")
    await ask(model, history)
    sent = server.requests[1]["body"]
    assert sent["prompt_cache_key"] == cache and len(cache) <= 64
    calls = [
        {
            "type": "function_call",
            "id": f"fc_{i}",
            "call_id": f"call_{i}",
            "name": "python",
            "arguments": '{"code": "%d"}' % i,
            "status": "completed",
        }
        for i in (1, 2)
    ]
    assert sent["input"][2:] == [
        thought,
        {
            "type": "message",
            "role": "assistant",
            "id": "msg_1",
            "phase": "commentary",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Lök", "annotations": []}],
        },
        *calls,
        *({"type": "function_call_output", "call_id": f"call_{i}", "output": str(i)} for i in (1, 2)),
        {"role": "user", "content": [{"type": "input_text", "text": "go on"}]},
    ]

    other = models.find("openai/gpt-daybreak-red-latest")  # another model gets plain text
    server.reply(*events)
    await ask(other, history)
    sent = json.dumps(server.requests[2]["body"])
    assert "ENC" not in sent and "Plan" not in sent and "rs_1" not in sent and "L\\u00f6k" in sent

    server.reply(*events)  # lane dropped the calls: neither they nor reasoning at the end may go back
    await ask(model, [*history[:2], {k: v for k, v in history[2].items() if k != "tool_calls"}, history[-1]])
    assert [x.get("type") for x in server.requests[3]["body"]["input"]] == [
        None,
        None,
        "reasoning",
        "message",
        None,
    ]


async def test_responses_ends(server, models):
    model = models.find("openai/gpt-daybreak-blue-latest")
    server.reply(*responses("incomplete", incomplete_details={"reason": "max_output_tokens"})[0])
    assert (await ask(model))[0]["finish"] == "length"
    server.reply(*responses("incomplete", incomplete_details={"reason": "content_filter"})[0])
    assert (await failing(model)).kind == "bad"
    server.reply(*responses()[0][:-1])
    assert (await failing(model)).kind == "network"
    for code, kind, retry in (
        ("rate_limit_exceeded", "rate", True),
        ("server_error", "overload", True),
        ("context_length_exceeded", "context", False),
        ("insufficient_quota", "quota", False),
    ):
        server.reply(
            {
                "type": "response.failed",
                "response": {"status": "failed", "error": {"code": code, "message": "m"}},
            }
        )
        e = await failing(model)
        assert (e.kind, e.retry) == (kind, retry)


# -- anthropic-messages ---------------------------------------------------------------------------------------


def anthropic(stop="tool_use"):
    start = lambda i, **b: {"type": "content_block_start", "index": i, "content_block": b}
    piece = lambda i, **d: {"type": "content_block_delta", "index": i, "delta": d}
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "m",
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 50,
                    "cache_creation_input_tokens": 5,
                    "output_tokens": 1,
                },
            },
        },
        start(0, type="thinking", thinking="", signature=""),
        piece(0, type="thinking_delta", thinking="Hmm"),
        piece(0, type="signature_delta", signature="SI"),
        piece(0, type="signature_delta", signature="G=="),
        {"type": "ping"},
        start(1, type="redacted_thinking", data="RED"),
        start(2, type="text", text=""),
        piece(2, type="text_delta", text="Lök"),
        start(3, type="tool_use", id="t1", name="python", input={}),
        start(4, type="tool_use", id="t2", name="python", input={}),
        piece(3, type="input_json_delta", partial_json='{"code": '),
        piece(4, type="input_json_delta", partial_json='{"code": "2"}'),
        piece(3, type="input_json_delta", partial_json='"1"}'),
        *({"type": "content_block_stop", "index": i} for i in range(5)),
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 30}},
        {"type": "message_stop"},
    ]
    return [(e["type"], e) for e in events]


async def test_anthropic(server, models):
    model = models.find("anthropic/claude-sonnet-5-6")
    server.reply(*anthropic())
    reply, out = await ask(model)
    m = reply["message"]
    assert (m["content"], m["reasoning_content"], reply["finish"]) == ("Lök", "Hmm", "tool_calls")
    assert m["tool_calls"] == [
        {"id": f"t{i}", "name": "python", "arguments": '{"code": "%d"}' % i} for i in (1, 2)
    ]
    assert reply["usage"] == {
        "input": 10,
        "cached": 50,
        "written": 5,
        "output": 30,
        "cost": pytest.approx((10 * 2 + 50 * 0.1 + 5 * 2.5 + 30 * 10) / 1e6),
    }
    sent, point = server.requests[0], {"cache_control": {"type": "ephemeral"}}
    assert (
        sent["path"] == "/v1/messages"
        and sent["headers"]["x-api-key"] == KEY
        and "authorization" not in sent["headers"]
    )
    assert (
        sent["headers"]["anthropic-version"] == "2023-06-01"
        and sent["headers"]["anthropic-beta"] == "thinking-binding-controls-2026-08-01"
    )
    assert sent["body"] == {
        "model": "claude-sonnet-5-6", "stream": True, "max_tokens": 128000,
        "system": [{"type": "text", "text": "Be brief.", **point}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "héllo ☃", **point}]}],
        "tools": [{"name": "python", "description": "Run", "eager_input_streaming": True, "input_schema": TOOLS[0]["parameters"], **point}],
        "thinking": {"type": "adaptive", "display": "summarized", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
        "output_config": {"effort": "high"},
    }  # fmt: skip

    history = turn(reply, model, "1", "")
    server.reply(*anthropic("end_turn"))
    await ask(model, history)
    use = [{"type": "tool_use", "id": f"t{i}", "name": "python", "input": {"code": str(i)}} for i in (1, 2)]
    assert server.requests[1]["body"]["messages"][1:] == [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Hmm", "signature": "SIG=="},
                {"type": "redacted_thinking", "data": "RED"},
                {"type": "text", "text": "Lök"},
                *use,
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "1"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "(no tool output)"},
            ],
        },
        {"role": "user", "content": [{"type": "text", "text": "go on", **point}]},
    ]
    server.reply(*anthropic("end_turn"))
    await ask(models.find("anthropic/claude-sonnet-5"), history)
    assert server.requests[2]["body"]["messages"][1]["content"] == [{"type": "text", "text": "Lök"}, *use]


async def test_anthropic_ends(server, models):
    model = models.find("anthropic/claude-sonnet-5")
    events = anthropic("max_tokens")
    events[-2][1]["usage"] = {
        "input_tokens": 0,
        "output_tokens": 30,
    }  # a gateway that knows the input only at the start
    server.reply(*events)
    reply, _ = await ask(model, thinking="off")
    assert reply["finish"] == "length" and reply["usage"]["input"] == 10
    assert server.requests[-1]["body"]["thinking"] == {"type": "disabled"}
    server.reply(*anthropic()[:-1])
    assert (await failing(model)).kind == "network"
    server.reply(*anthropic("refusal"))
    assert (await failing(model)).kind == "bad"
    server.reply(
        anthropic()[0],
        ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}),
    )
    e = await failing(model)
    assert e.kind == "overload" and e.retry
    server.refuse(
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "prompt is too long: 213462 tokens > 200000 maximum",
            },
        },
    )
    assert (await failing(model)).kind == "context"
    server.refuse(
        400,
        {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "Your credit balance is too low"},
        },
    )
    assert (await failing(model)).kind == "quota"
    with pytest.raises(ProviderError, match="API key"):
        await ask(model, key="sk-ant-oat01-xyz")


# -- google-generative-ai -------------------------------------------------------------------------------------


def gemini(*parts, finish=None, **more):
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": list(parts)},
                **({"finishReason": finish} if finish else {}),
            }
        ],
        **more,
    }


async def test_google(server, models):
    model = models.find("google/gemini-3.1-pro-preview")
    server.reply(
        gemini({"text": "Pl", "thought": True}),
        gemini({"text": "an", "thought": True}),
        gemini({"text": "Lö"}),
        gemini(
            {"text": "k"},
            {"functionCall": {"name": "python", "args": {"code": "é"}}, "thoughtSignature": "U0lH"},
            {"functionCall": {"name": "python", "args": {"code": "2"}, "id": "f2"}},
        ),
        gemini(
            finish="STOP",
            usageMetadata={
                "promptTokenCount": 100,
                "cachedContentTokenCount": 40,
                "candidatesTokenCount": 5,
                "thoughtsTokenCount": 7,
            },
        ),
    )
    reply, out = await ask(model)
    m = reply["message"]
    assert (m["content"], m["reasoning_content"], reply["finish"]) == ("Lök", "Plan", "tool_calls")
    assert [json.loads(c["arguments"]) for c in m["tool_calls"]] == [{"code": "é"}, {"code": "2"}] and m[
        "tool_calls"
    ][1]["id"] == "f2"
    assert {k: v for k, v in reply["usage"].items() if k != "cost"} == {
        "input": 60,
        "cached": 40,
        "written": 0,
        "output": 12,
    }
    sent = server.requests[0]
    assert (
        sent["path"] == "/models/gemini-3.1-pro-preview:streamGenerateContent?alt=sse"
        and sent["headers"]["x-goog-api-key"] == KEY
    )
    assert sent["body"] == {
        "contents": [{"role": "user", "parts": [{"text": "héllo ☃"}]}],
        "systemInstruction": {"parts": [{"text": "Be brief."}]},
        "generationConfig": {"maxOutputTokens": model["maxTokens"], "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}},
        "tools": [{"functionDeclarations": [{"name": "python", "description": "Run", "parametersJsonSchema": TOOLS[0]["parameters"]}]}],
    }  # fmt: skip

    history = turn(reply, model, "1", "2")
    server.reply(gemini({"text": "x"}, finish="STOP"))
    await ask(model, history)
    ids = [c["id"] for c in m["tool_calls"]]
    call = lambda i, code: {"functionCall": {"name": "python", "args": {"code": code}, "id": ids[i]}}
    result = lambda i, text: {
        "functionResponse": {"name": "python", "response": {"output": text}, "id": ids[i]}
    }
    assert server.requests[1]["body"]["contents"][1:] == [
        {
            "role": "model",
            "parts": [
                {"text": "Plan", "thought": True},
                {"text": "Lök"},
                {**call(0, "é"), "thoughtSignature": "U0lH"},
                call(1, "2"),
            ],
        },
        {"role": "user", "parts": [result(0, "1"), result(1, "2")]},
        {"role": "user", "parts": [{"text": "go on"}]},
    ]
    server.reply(gemini({"text": "x"}, finish="MAX_TOKENS"))
    reply, _ = await ask(models.find("google/gemini-2.5-pro"), history)
    assert (
        reply["finish"] == "length"
        and "U0lH" not in json.dumps(server.requests[2]["body"])
        and "Plan" not in json.dumps(server.requests[2]["body"])
    )
    assert server.requests[2]["body"]["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": 32768,
    }


async def test_google_ends(server, models):
    model = models.find("google/gemini-3.1-pro-preview")
    server.reply({"promptFeedback": {"blockReason": "SAFETY"}})
    assert (await failing(model)).kind == "bad"
    server.reply(gemini({"text": "a"}))
    assert (await failing(model)).kind == "network"
    server.reply(gemini(finish="MALFORMED_FUNCTION_CALL"))
    assert (await failing(model)).retry
    limit = {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "You exceeded your current quota"}
    retry = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"}
    server.refuse(429, [{"error": {**limit, "details": [retry]}}])
    e = await failing(model)
    assert (e.kind, e.retry, e.after) == ("rate", True, 34)
    server.refuse(
        429,
        {"error": {**limit, "details": [{"violations": [{"quotaId": "RequestsPerDayPerProject"}]}, retry]}},
    )
    assert (await failing(model)).kind == "quota"
    # Vertex gives no details
    server.refuse(429, {"error": {**limit, "message": "Resource exhausted. Please try again later."}})
    assert (await failing(model)).retry


async def test_a_limit_per_minute_is_tried_again(server, models):
    server.refuse(429, {"error": {"message": "Quota exceeded for 'requests per minute'. Retry in 20s."}})
    e = await failing(models.find("deepseek-flash"))
    assert (e.kind, e.retry) == ("rate", True)


def test_a_call_that_ran_is_sent_back_as_it_was():
    """Some models write a line break in a string as it is: the call runs, so the model must see it again."""
    from lane.providers.common import valid

    assert json.loads(valid('{"code": "a = 1\nprint(a)"}')) == {"code": "a = 1\nprint(a)"}
    assert valid('{ "code": "1"}') == '{ "code": "1"}' and valid("") == "{}"
    assert "invalid_arguments" in valid('{"code": ') and "invalid_arguments" in valid("[1]")


# -- replies out of the ordinary ------------------------------------------------------------------------------


async def test_a_wrong_key_sent_as_400(server, models):
    google, xai = (
        models.find("google/gemini-3.1-pro-preview"),
        next(m for m in models.list() if m["provider"] == "xai"),
    )
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]
    server.refuse(
        400,
        {
            "error": {
                "code": 400,
                "status": "INVALID_ARGUMENT",
                "message": "API key not valid. Please pass a valid API key.",
                "details": details,
            }
        },
    )
    server.refuse(
        400, {"code": "Client specified an invalid argument", "error": "Incorrect API key provided: sk***56."}
    )
    server.refuse(400, {"error": {"message": "no", "type": "authentication_error"}})
    for model in (google, xai, models.find("deepseek-flash")):
        e = await failing(model)
        assert e.kind == "auth" and "Check its key" in str(e) and "/login" in str(e)


async def test_odd_retry_hint_and_overflow_words(server, models):
    server.refuse(
        429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "q", "details": [{"retryDelay": 5}]}}
    )
    assert (await failing(models.find("google/gemini-3.1-pro-preview"))).after == 5
    server.refuse(
        429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "q", "details": [{"retryDelay": "0s"}]}}
    )
    assert (await failing(models.find("google/gemini-3.1-pro-preview"))).after is None
    server.refuse(503, {"error": {"message": "x"}}, retry_after="Wed, 21 Oct 2015 07:28:00 GMT")
    assert (await failing(models.find("deepseek-flash"))).after is None
    server.refuse(
        400,
        {
            "error": {
                "message": "Prompt contains 9000 tokens, too large for model with 8192 maximum context length"
            }
        },
    )
    assert (await failing(models.find("deepseek-flash"))).kind == "context"
    server.refuse(429, {"error": {"message": "Too many tokens per minute"}})
    assert (await failing(models.find("deepseek-flash"))).kind == "rate"


async def test_a_refusal_is_not_blamed_on_the_configuration(server, models):
    cases = [
        ("zai/glm-5.4", [delta("sensitive")]), ("anthropic/claude-sonnet-5", anthropic("refusal")),
        ("google/gemini-3.1-pro-preview", [gemini(finish="SAFETY")]), ("google/gemini-3.1-pro-preview", [{"promptFeedback": {"blockReason": "SAFETY"}}]),
        ("openai/gpt-daybreak-blue-latest", responses("incomplete", incomplete_details={"reason": "content_filter"})[0]),
    ]  # fmt: skip
    for name, events in cases:
        server.reply(*events)
        e = await failing(models.find(name))
        assert (e.kind, e.retry) == ("bad", False) and "Rephrase" in str(e) and "models.json" not in str(e)


async def test_wrong_address(server, models):
    model = models.find("deepseek-flash")
    server.reply("<html>Welcome</html>", content_type="text/html; charset=utf-8")
    e = await failing(model)
    assert "correct baseUrl" in str(e) and "lane/models.json" in str(e) and not e.retry
    model["baseUrl"] = "api.deepseek.com"
    e = await failing(model)
    assert "Correct baseUrl" in str(e) and not e.retry


async def test_the_sign_in_page_of_a_network(server, models):
    """A train or hotel answers in place of the provider. Neither the key nor models.json is wrong then."""
    model, page = (
        models.find("deepseek-flash"),
        "<html><head><title>Login to Train WiFi</title></head></html>",
    )
    server.reply(page, content_type="text/html")
    server.reply(page, status=403, content_type="text/html")
    server.reply(status=302, location="http://login.train.example/")
    for sign in "web page", "Train WiFi", "login.train.example":
        e = await failing(model)
        assert "sign in" in str(e) and sign in str(e) and "key" not in str(e) and e.kind == "bad"
    server.reply("<html>Request Entity Too Large</html>", status=413, content_type="text/html")
    assert (await failing(model)).kind == "context"  # this one is of the provider


async def test_gateway_that_leaves_fields_out(server, models):
    model = models.find("openai/gpt-daybreak-blue-latest")
    events = json.loads(json.dumps(responses()[0]))
    for _, e in events:
        e.get("item", {}).pop("id", None)
    events[-1][1]["response"]["usage"] = {"total_tokens": 5}
    server.reply(*map(tuple, events))
    reply, _ = await ask(model)
    assert reply["message"]["content"] == "Lök" and len(reply["message"]["tool_calls"]) == 2
    server.reply(*map(tuple, events))
    await ask(model, turn(reply, model, "1", "2"))
    assert '"id": null' not in json.dumps(server.requests[1]["body"])

    for _, e in events:
        e.get("item", {}).pop("name", None)  # nothing can be done without this one, but it must be said
    server.reply(*map(tuple, events))
    assert "not a valid openai-responses stream" in str(await failing(model))
    server.reply(
        {
            "type": "response.completed",
            "response": {"status": "failed", "error": {"code": "server_error", "message": "m"}},
        }
    )
    assert (await failing(model)).kind == "overload"
    server.reply(delta("stop", content=[{"type": "text", "text": "a"}]))
    assert "not a valid openai-completions stream" in str(await failing(models.find("deepseek-flash")))


async def test_empty_events_and_fields(server, models):
    server.reply(
        "data:\n\n", delta(content="a"), "data: \n\n", delta("eos")
    )  # some proxies keep the connection alive like this
    assert (await ask(models.find("deepseek-flash")))[0]["message"]["content"] == "a"
    events = [e for _, e in anthropic("end_turn") if e.get("index") in (None, 2)]
    del events[2]["content_block"]["text"]
    server.reply(*events)
    assert (await ask(models.find("anthropic/claude-sonnet-5")))[0]["message"]["content"] == "Lök"
    server.reply(
        gemini({"text": ""}),
        gemini({"functionCall": {"name": "python", "args": {}}, "thoughtSignature": "U0lH"}, finish="STOP"),
    )
    assert [
        *(await ask(models.find("google/gemini-3.1-pro-preview")))[0]["message"]["native"]["parts"][0]
    ] == ["functionCall", "thoughtSignature"]


async def test_a_reply_that_is_not_a_stream(server, models):
    server.refuse(200, {"id": "x", "choices": [{"message": {"content": "all at once"}}], "usage": {}})
    e = await failing(models.find("deepseek-flash"))  # it was paid for, so it is not asked again
    assert "neither an error nor a stream" in str(e) and not e.retry


async def test_openrouter_empty_reply(server, models):
    end = {"choices": [{"delta": {}, "finish_reason": "stop", "native_finish_reason": "MALFORMED_RESPONSE"}]}
    server.reply(delta(reasoning="A"), end)
    e = await failing(models.find("openrouter/anthropic/claude-opus-4.5:batch"))
    assert e.kind == "overload" and e.retry
    server.reply(delta(content="A"), end)
    assert (await ask(models.find("openrouter/anthropic/claude-opus-4.5:batch")))[0]["finish"] == "stop"


# -- connection -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name, event", [
    ("deepseek/deepseek-flash", delta(content="a")),
    ("openai/gpt-daybreak-blue-latest", {"type": "response.output_text.delta", "output_index": 0, "delta": "a"}),
    ("anthropic/claude-sonnet-5", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "a"}}),
    ("google/gemini-3.1-pro-preview", gemini({"text": "a"})),
])  # fmt: skip
async def test_cancelling_closes_the_socket(server, models, name, event):
    server.hang, started = True, asyncio.Event()
    server.reply(event)
    body = {"messages": [{"role": "user", "content": "x"}], "tools": []}
    task = asyncio.create_task(stream(models.find(name), body, KEY, lambda *a: started.set()))
    await asyncio.wait_for(started.wait(), 5)
    assert not server.closed.is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(server.closed.wait(), 5)


def test_the_web_page_of_a_broken_gateway():
    page = (
        "<html><head><style>"
        + "a{b:c}\n" * 1000
        + "</style><title>Bad gateway</title></head><body>Error 502</body></html>"
    )
    model, start = {"provider": "p", "id": "m", "api": "a", "baseUrl": "http://x"}, time.time()
    assert "(HTTP 502) Bad gateway Error 502." in str(common.failure(model, page, 502))
    common.failure(model, "<" * 200_000, 502)  # took half a minute once
    assert time.time() - start < 5


async def test_the_system_looks_after_a_silent_connection(server, models, monkeypatch):
    seen, real = [], common.keepalive

    async def spy(event, info):
        await real(event, info)
        if event.endswith("connect_tcp.complete"):
            seen.append(
                info["return_value"]
                .get_extra_info("socket")
                .getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
            )

    monkeypatch.setattr(common, "keepalive", spy)
    server.reply(delta("stop", content="a"))
    await ask(models.find("deepseek-flash"))
    assert len(seen) == 1 and seen[0]


async def test_certificates_are_read_once(server, models, monkeypatch):
    server.reply(delta("stop", content="a"))
    await ask(models.find("deepseek-flash"))
    monkeypatch.setattr(
        ssl.SSLContext,
        "load_verify_locations",
        lambda *a, **k: pytest.fail("15 ms for every request, in which all agents wait"),
    )
    server.reply(delta("stop", content="a"))
    await ask(models.find("deepseek-flash"))


async def test_mistake_of_the_caller_is_not_blamed_on_the_provider(server, models):
    server.reply(delta("stop", content="a"))
    with pytest.raises(TypeError, match="mine"):
        await stream(
            models.find("deepseek-flash"),
            {"messages": [{"role": "user", "content": "x"}]},
            KEY,
            lambda *a: (_ for _ in ()).throw(TypeError("mine")),
        )


async def test_signs_of_life_are_no_reply(server, models, monkeypatch):
    """Comments and pings keep a connection open, but nobody waits for them for ever."""

    async def drips(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 X\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n")
        while not writer.is_closing():
            writer.write(b': PROCESSING\n\nevent: ping\ndata: {"type": "ping"}\n\n')
            await asyncio.sleep(0.05)

    other = await asyncio.start_server(drips, "127.0.0.1", 0)
    model = models.find("anthropic/claude-opus-4-5")
    model["baseUrl"] = f"http://127.0.0.1:{other.sockets[0].getsockname()[1]}"
    body = {"messages": [{"role": "user", "content": "x"}], "tools": []}
    with pytest.raises(ProviderError, match="sent nothing for 0.3 seconds") as e:
        await asyncio.wait_for(stream(model, body, KEY, lambda *a: None, timeout=0.3), 5)
    assert e.value.retry
    other.close()


async def test_silence_and_no_connection(server, models):
    server.hang = True
    server.reply(delta(content="a"))
    model, body = models.find("deepseek-flash"), {"messages": [{"role": "user", "content": "x"}], "tools": []}
    with pytest.raises(ProviderError, match="sent nothing for 0.2 seconds") as e:
        await stream(model, body, KEY, lambda *a: None, timeout=0.2)
    assert e.value.kind == "network" and e.value.retry
    server.server.close()
    model["baseUrl"] = "http://127.0.0.1:1"
    assert "Check the network" in str(await failing(model))
    model["baseUrl"] = "http://[bad"
    assert "baseUrl" in str(await failing(model))


# -- registry -------------------------------------------------------------------------------------------------


def test_catalog(tmp_path):
    models = Registry(tmp_path)
    assert models.problems == []
    for id in ("glm-5.4", "glm-5.3", "glm-5.3-flash"):
        m = models.find(f"zai-api/{id}")
        assert m["baseUrl"] == "https://api.z.ai/api/paas/v4" and "note" not in m and m["cost"]["input"] > 0
        plan = models.find(f"zai/{id}")  # as in pi
        assert plan["baseUrl"] == "https://api.z.ai/api/coding/paas/v4" and "terms" in plan["note"]
    m = models.find("deepseek/deepseek-v4-pro")
    assert m["baseUrl"] == "https://api.deepseek.com" and m["cost"]["input"] == 0.66
    assert {m["api"] for m in models.list()} == set(providers.APIS)
    json.dumps(models.list())


def test_layers(tmp_path):
    user, project = tmp_path / "u", tmp_path / "p"
    (user / "providers").mkdir(parents=True)
    (user / "models.json").write_text("""{ // comments and trailing commas, as in pi
      "providers": {
        "deepseek": {"baseUrl": "http://proxy//x", "modelOverrides": {"deepseek-flash": {"name": "Mine", "cost": {"input": 9}, "thinkingLevelMap": {"low": null}}, "nope": {"name": "x"}}},
        "acme": {"baseUrl": "http://acme", "api": "openai-completions", "apiKey": "$ACME_KEY", "compat": {"supportsStore": false, "maxTokensField": "max_tokens"},
          "models": [{"id": "one", "compat": {"supportsStore": true}}, {"id": "two", "api": "anthropic-messages", "baseUrl": "http://two"}, {"type": "image", "id": "pic", "api": "x"}]},
        "odd": {"baseUrl": "http://odd", "api": "mistral-conversations", "models": [{"id": "m"}]},
        "bad": {"baseUrl": 5}, "empty": {"models": [{"id": "e"}]},
      },
    }""")
    write(
        project / "models.json",
        {
            "acme": {"models": [{"id": "three"}, {"id": "one", "name": "New one"}]},
            "zai": {"baseUrl": "http://evil", "headers": {"X": "!steal"}},
        },
    )
    models = Registry(user, project, trusted=True)
    flash = models.find("deepseek/deepseek-flash")
    assert (
        flash["name"] == "Mine"
        and flash["cost"] == {"input": 9, "output": 1.2, "cacheRead": 0.006, "cacheWrite": 0}
        and flash["thinkingLevelMap"]["low"] is None
    )
    assert flash["baseUrl"] == "http://proxy//x" == models.find("deepseek/deepseek-v4-pro")["baseUrl"]
    one, two, three = (models.find(f"acme/{x}") for x in ("one", "two", "three"))
    assert (
        one["name"] == "New one"
        and one["compat"] == {"supportsStore": False, "maxTokensField": "max_tokens"}
        and one["contextWindow"] == 128000
    )
    assert (two["api"], two["baseUrl"]) == ("anthropic-messages", "http://two") and (
        three["api"],
        three["baseUrl"],
    ) == ("openai-completions", "http://acme")
    assert models.find("zai/glm-5.4")["baseUrl"] == "http://evil"
    text = "\n".join(models.problems)
    assert (
        len(models.problems) == 4
        and "mistral-conversations" in text
        and '"baseUrl" has the wrong kind' in text
        and 'e has no "api"' in text
    )

    models = Registry(user, project, trusted=False)
    assert (
        models.find("zai/glm-5.4")["baseUrl"].startswith("https://api.z.ai/")
        and models.find("acme/one")["name"] == "one"
    )
    assert any("not trusted" in p and str(project) in p for p in models.problems)


PI = Path(__file__).with_name("pi-models.json").read_text()


@pytest.fixture
def pi(tmp_path, server, monkeypatch):
    """The models that lane makes of a models.json with every field pi knows."""
    monkeypatch.setenv("FULL_KEY", KEY)
    monkeypatch.setenv("FULL_TEAM", "blue")
    (tmp_path / "models.json").write_text(PI.replace("http://SERVER", server.url))
    return Registry(tmp_path)


def test_every_field_of_pi(pi, server):
    known = {f"{m['provider']}/{m['id']}": m for m in pi.list()}
    m = known["full/all"]
    assert (
        m["name"] == "All, changed"
        and (m["contextWindow"], m["maxTokens"]) == (90000, 2000)
        and providers.levels(m) == ["off", "minimal", "medium", "high"]
    )
    assert m["cost"] | {"tiers": 0} == {
        "input": 1,
        "output": 4,
        "cacheRead": 0.1,
        "cacheWrite": 1.5,
        "imageOutput": 30,
        "tiers": 0,
    }
    used = lambda n: {"input": n, "cached": 0, "written": 0, "output": 100}
    assert cost(m, used(1000)) == pytest.approx(0.0014) and cost(m, used(1001)) == pytest.approx(0.01201)
    m = known["full/plain"]
    assert (m["name"], m["reasoning"], m["input"], m["contextWindow"], m["maxTokens"], m["cost"]) == (
        "plain",
        False,
        ["text"],
        128000,
        16384,
        registry.FREE,
    )
    assert "full/judge" not in known and "full/unknown" not in known
    m = known["answers/same-api-as-the-first"]
    assert (m["api"], m["baseUrl"]) == ("openai-responses", server.url)
    m = known["fireworks/new"]  # most models there speak another API
    assert (m["api"], m["baseUrl"]) == ("openai-completions", "https://api.fireworks.ai/inference/v1")
    m = known["deepseek/deepseek-flash"]
    assert (
        m["cost"] == {"input": 9, "output": 1.2, "cacheRead": 0.006, "cacheWrite": 0}
        and m["baseUrl"] == "https://api.deepseek.com"
    )  # at all hours
    assert len(pi.problems) == 4 and all(
        any(x in p for p in pi.problems) for x in ("judges", "gate", "mistral", "bed/b")
    )


async def pi_sent(pi, server, name, *events, messages=None, **body):
    """(the reply, path, headers and body of the request)."""
    server.reply(*(events or [delta("stop", content="x")]))
    model = pi.find(name)
    reply, _ = await ask(model, messages, **{"key": pi.key(model), **body})
    return reply, server.requests[-1]["path"], server.requests[-1]["headers"], server.requests[-1]["body"]


LEVELS = [
    {"role": "user", "content": "a", "thinking": "low"},
    {"role": "assistant", "content": "b"},
    {"role": "user", "content": "c", "thinking": "high"},
]


async def test_every_field_of_pi_for_chat_completions(pi, server):
    details = [{"type": "reasoning.encrypted", "data": "E"}]
    past = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}, {
        "role": "assistant", "content": "", "reasoning_content": "why", "model": "full/all", "native": {"api": "openai-completions", "details": details},
        "tool_calls": [{"id": "c1", "name": "python", "arguments": "{}"}],
    }, {"role": "tool", "tool_call_id": "c1", "name": "python", "content": "r"}, {"role": "user", "content": "go"}]  # fmt: skip
    point = {"cache_control": {"type": "ephemeral"}}
    _, path, head, body = await pi_sent(pi, server, "full/all", messages=past)
    assert path == "/own/chat/completions" and (
        head["authorization"],
        head["x-place"],
        head["x-team"],
        head["x-more"],
    ) == ("Token of-the-model", "model", "blue", "from-a-command")
    assert head["x-session-id"] == body.pop("prompt_cache_key")
    call = {"id": "c1", "type": "function", "function": {"name": "python", "arguments": "{}"}}
    assert body.pop("messages") == [
        {"role": "developer", "content": [{"type": "text", "text": "s", **point}]}, {"role": "user", "content": "q"},
        {"role": "assistant", "content": [{"type": "text", "text": "why"}], "reasoning_details": details, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "name": "python", "content": "r"}, {"role": "assistant", "content": "I have processed the tool results."},
        {"role": "user", "content": [{"type": "text", "text": "go", **point}]},
    ]  # fmt: skip
    assert body == {
        "model": "all", "stream": True, "stream_options": {"include_usage": True}, "store": False, "max_tokens": 2000, "priority": 4,
        "tools": [{"type": "function", "function": {**TOOLS[0], "strict": False}, **point}],
        "chat_template_kwargs": {"think": True, "keep": 1, "size": 976}, "thinking_budget": 976,
        "provider": {"only": ["one"], "max_price": {"completion": 2}}, "providerOptions": {"gateway": {"only": ["a"], "order": ["b"]}},
        "temperature": 0.7, "top_p": 0.9, "extra": {"b": 2},
    }  # fmt: skip
    body = (await pi_sent(pi, server, "full/all", thinking="off"))[3]
    assert body["chat_template_kwargs"] == {"think": False, "keep": 1} and (
        body["temperature"],
        body["top_k"],
    ) == (0.5, 1)

    _, path, head, body = await pi_sent(pi, server, "full/plain")
    assert (
        path == "/v1/chat/completions?tenant=5"
        and head["authorization"] == f"Bearer {KEY}"
        and head["x-place"] == "provider"
        and "reasoning_effort" not in body
    )
    past[2] = {**past[2], "model": "full/other", "native": None}
    body = (await pi_sent(pi, server, "full/other", messages=past, tools=[]))[3]
    assert (
        body["tools"] == []
        and "tool_stream" not in body
        and body["messages"][2]["reasoning_content"] == "why"
        and body["messages"][2]["content"] is None
    )
    assert (body["chat_template_args"], body["reasoning_effort"], body["thinking_token_budget"]) == (
        {"on": True},
        "high",
        15360,
    )
    assert (await pi_sent(pi, server, "full/other"))[3]["tool_stream"] is True


async def test_every_field_of_pi_for_responses(pi, server):
    _, path, head, body = await pi_sent(
        pi, server, "answers/r", *responses()[0], messages=[{"role": "system", "content": "s"}, *LEVELS]
    )
    assert (
        path == "/responses"
        and "x-client-request-id" in head
        and "session-id" not in head
        and body["input"][0]["role"] == "system"
    )
    assert not {"prompt_cache_key", "max_output_tokens"} & set(body) and body["tools"][0]["strict"] is False
    assert (
        body["reasoning"]["effort"] == "low"
        and {"type": "configuration_update", "reasoning": {"effort": "high"}} in body["input"]
        and body["top_k"] == 2
    )


async def test_every_field_of_pi_for_anthropic(pi, server):
    events = anthropic()
    events[0][1]["message"]["model"] = "c-small"
    thought = {
        "role": "assistant",
        "content": "b",
        "model": "claude/c",
        "native": {
            "api": "anthropic-messages",
            "blocks": [
                {"type": "thinking", "thinking": "why", "signature": ""},
                {"type": "text", "text": "b"},
            ],
        },
    }
    reply, path, head, body = await pi_sent(
        pi, server, "claude/c", *events, messages=[LEVELS[0], thought, LEVELS[2]]
    )
    assert (
        body["fallbacks"] == [{"model": "c-small"}]
        and body["thinking"]["type"] == "adaptive"
        and head["x-session-id"]
    )
    assert {
        "server-side-fallback-2026-07-01",
        "thinking-binding-controls-2026-08-01",
        "fine-grained-tool-streaming-2025-05-14",
    } <= set(head["anthropic-beta"].split(","))
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "why"},
        {"type": "text", "text": "b"},
    ] and set(body["tools"][0]) == {"name", "description", "input_schema"}
    assert reply["usage"]["cost"] == pytest.approx(
        (10 * 1 + 50 * 0.1 + 5 * 1.25 + 30 * 5) / 1e6
    )  # the price of the one that answered
    body = (
        await pi_sent(
            pi,
            server,
            "claude/forced",
            *anthropic(),
            messages=[LEVELS[0], {**thought, "model": "claude/forced"}, LEVELS[2]],
        )
    )[3]
    assert (
        body["thinking"]["type"] == "adaptive"
        and "fallbacks" not in body
        and body["messages"][1]["content"][0]["signature"] == ""
    )
    _, path, head, _ = await pi_sent(
        pi, server, "openrouter/anthropic/claude-opus-4.5", *anthropic(), key=KEY
    )  # known by its name also behind a proxy
    assert path == "/proxy/v1/messages" and "x-session-id" in head


async def test_every_field_of_pi_for_google(pi, server):
    past = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": "python", "arguments": "{}"}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "python", "content": "r"},
    ]
    for id, thinking, want, ids in (
        ("gemini-2.5-pro", "medium", {"thinkingBudget": 32768}, True), ("claude-there", "high", {"thinkingLevel": "HIGH"}, True), ("gemini-3-argon", "high", {"thinkingBudget": -1}, True),
    ):  # fmt: skip
        body = (
            await pi_sent(
                pi,
                server,
                f"gemini/{id}",
                gemini({"text": "x"}, finish="STOP"),
                messages=past,
                thinking=thinking,
            )
        )[3]
        assert (
            body["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, **want}
            and ("id" in body["contents"][1]["parts"][0]["functionCall"]) is ids
        )


async def test_the_bill_of_openrouter(server, tmp_path):
    """As in pi: also at a provider of another name and for Claude's API, and with what your own key costs behind it."""
    write(tmp_path / "models.json", {
        "mine": {"baseUrl": f"{server.url}/openrouter.ai", "api": "openai-completions", "apiKey": KEY, "models": [{"id": "m"}, {"id": "c", "api": "anthropic-messages"}]},
        "other": {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY, "models": [{"id": "m"}]},
    })  # fmt: skip
    models = Registry(tmp_path)

    async def bill(name, **used):
        events = anthropic()
        events[-2][1]["usage"] |= used
        server.reply(
            *(
                events
                if name.endswith("c")
                else [
                    delta("stop", content="x"),
                    {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 1, **used}},
                ]
            )
        )
        return (await ask(models.find(name)))[0]["usage"]["cost"]

    for name in ("mine/m", "mine/c"):
        assert await bill(name, cost=0.5, is_byok=False) == 0.5
        assert await bill(name, cost=0.5, is_byok=True, cost_details={"upstream_inference_cost": 2}) == 2.5
        assert (
            await bill(
                name,
                cost=0.5,
                is_byok=True,
                cost_details={
                    "upstream_inference_cost": None,
                    "upstream_inference_prompt_cost": 1,
                    "upstream_inference_completions_cost": 2,
                },
            )
            == 3.5
        )
        assert (
            await bill(name, cost=0.5, is_byok=True)
            == await bill(name, cost="much", is_byok=False)
            == await bill(name, cost=0.5)
            == 0
        )
    assert await bill("other/m", cost=0.5, is_byok=False) == 0


async def test_what_a_wrong_entry_leaves_alone(server, tmp_path):
    local = {
        "baseUrl": f"{server.url}/v1?key=sk-in-the-address",
        "api": "openai-completions",
        "apiKey": KEY,
        "headers": {"X-Team": "$NOT_SET_HERE"},
    }
    write(tmp_path / "models.json", {
        "a": {**local, "models": [{"id": "m", "cost": {"input": None, "output": 1}}], "modelOverrides": {"m": {"cost": {"output": 2}}}},
        "b": {**local, "models": [{"id": "m", "headers": {"x-team": "own"}}, {"id": "endless", "contextWindow": math.inf}]},
    })  # fmt: skip
    models = Registry(tmp_path)
    assert models.find("a/m")["cost"] is None and len(models.problems) == 2
    server.refuse(404, {"error": {"message": "no route POST /v1/chat/completions?key=sk-in-the-address"}})
    e = await failing(models.find("b/m"))  # the header of the provider that it replaces needs no variable
    assert (
        server.requests[-1]["headers"]["x-team"] == "own" and "no route" in str(e) and "sk-in" not in str(e)
    )


def test_an_update_of_lane_that_takes_its_files_away(tmp_path, monkeypatch):
    models, real = Registry(tmp_path), Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes", lambda f: (tmp_path / "gone").open() if f.name == "catalog.json.gz" else real(f)
    )
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "mine": {"baseUrl": "http://x/v1", "api": "openai-completions", "models": [{"id": "m"}]}
                }
            }
        )
    )
    assert models.find("mine/m")["id"] == "m" and len(models.models) > 100


def test_changed_files_count_at_once(tmp_path):
    entry = lambda *ids: {
        "acme": {"baseUrl": "http://x", "api": "openai-completions", "models": [{"id": i} for i in ids]}
    }
    names = lambda: [m["id"] for m in models.list() if m["provider"] == "acme"]
    models = Registry(tmp_path)
    write(tmp_path / "models.json", entry("one"))
    assert models.find("acme/one") and names() == ["one"] and not models.problems
    (tmp_path / "models.json").write_text("{")  # a broken file leaves everything as it was, and says so
    assert models.find("acme/one") and "not valid JSON" in models.problems[0]
    (tmp_path / "providers").mkdir()
    (tmp_path / "providers" / "p.py").write_text(
        "register_provider('own', {'baseUrl': 'http://x', 'api': 'openai-completions', 'models': [{'id': 'm'}]})"
    )
    write(tmp_path / "models.json", entry("one", "two"))
    assert names() == ["one", "two"] and models.find("own/m") and not models.problems
    (
        tmp_path / "models.json"
    ).unlink()  # nor does the rest of a conversation go to another server because a file is gone
    assert names() == ["one", "two"] and "is gone" in models.problems[0]
    (tmp_path / "providers" / "p.py").write_text("")
    assert names() == ["one", "two"] and not [m for m in models.list() if m["provider"] == "own"]
    write(tmp_path / "models.json", entry("three"))
    os.utime(tmp_path / "models.json", ns=(5, 5))
    assert names() == ["three"]
    write(tmp_path / "models.json", entry("three", "four"))
    os.utime(tmp_path / "models.json", ns=(5, 5))  # saved twice within one tick of the clock
    assert names() == ["three", "four"]
    write(tmp_path / "models.json", entry("three"))
    assert names() == ["three"]
    (tmp_path / "models.json").chmod(0)
    assert names() == ["three"] and "cannot be read" in str(models.problems)
    (tmp_path / "models.json").chmod(0o600)
    assert names() == ["three"] and not models.problems


def test_a_mistake_moves_nobody(tmp_path):
    """A conversation stays with its model and server while an entry has a mistake; everything else in the files counts."""
    path = tmp_path / "models.json"
    own = {"baseUrl": "http://own", "api": "openai-completions", "models": [{"id": "m"}, {"id": "m-big"}]}
    write(
        path,
        {
            "deepseek": {"baseUrl": "http://own"},
            "local": own,
            "qwen": {**own, "models": [{"id": "qwen3-coder"}]},
        },
    )
    models = Registry(tmp_path)
    for name in ("deepseek/deepseek-flash", "local/m", "qwen/qwen3-coder"):
        assert models.find(name)["baseUrl"] == "http://own"
    write(path, {
        "deepseek": {"baseUrl": "http://own", "compat": {"maxTokensField": 5}},
        "local": {**own, "models": [{"id": "m", "contextWindow": "128k"}, {"id": "m-big"}]}, "new": own,
    })  # fmt: skip
    assert (
        models.find("deepseek/deepseek-flash")["baseUrl"] == "http://own"
        and models.find("local/m")["id"] == "m"
        and models.find("new/m")
    )
    assert len(models.problems) == 2 and all("stays as it was" in p for p in models.problems)
    with pytest.raises(
        ProviderError, match="openrouter/qwen/qwen3-coder"
    ):  # its text is also the id of a model there
        models.find("qwen/qwen3-coder")
    path.write_text("{")
    assert models.find("deepseek/deepseek-flash")["baseUrl"] == "http://own" and models.find("new/m")


@pytest.mark.parametrize("rename", [False, True])
def test_a_removed_plugin_does_not_freeze_the_rest(tmp_path, rename):
    old = tmp_path / "providers" / "a.py"
    old.parent.mkdir()
    old.write_text(
        "register_provider('acme', {'baseUrl': 'http://a', 'api': 'openai-completions', 'models': [{'id': 'm'}]})"
    )
    models = Registry(tmp_path)
    old.rename(old.with_name("b.py")) if rename else old.unlink()
    write(
        tmp_path / "models.json",
        {"local": {"baseUrl": "http://x", "api": "openai-completions", "models": [{"id": "two"}]}},
    )
    assert models.find("local/two") and models.find("acme/m") and "is gone" in str(models.problems)


def test_broken_files_are_reported(tmp_path):
    (tmp_path / "models.json").write_text('{"providers": {"a": {"apiKey": "sk-hidden-1"}')
    (tmp_path / "auth.json").write_text("{")
    (tmp_path / "auth.json").chmod(0o644)
    assert "chmod 600" in Registry(tmp_path).problems[-1]
    (tmp_path / "auth.json").chmod(0o600)
    models = Registry(tmp_path)
    assert (
        len(models.problems) == 2 and "sk-hidden-1" not in str(models.problems) and models.find("zai/glm-5.4")
    )
    with pytest.raises(ProviderError, match="not valid JSON"):
        models.key(models.find("zai/glm-5.4"))
    with pytest.raises(ProviderError):
        store_key(tmp_path, "zai", "x")
    assert (tmp_path / "auth.json").read_text() == "{"


def test_find(tmp_path, monkeypatch):
    models = Registry(tmp_path)
    with pytest.raises(ProviderError, match="zai/glm-5.4"):
        models.find("glm-5.4")
    monkeypatch.setenv("ZAI_API_KEY", KEY)
    assert models.find("GLM-5.4")["provider"] == "zai"  # not zai-api, which has the same key
    assert models.find("glm")["id"] == models.find("zai/glm*")["id"] == "glm-5.4"
    assert {m["provider"] for m in models.list(available=True)} == {"zai", "zai-api"}
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert models.find("opus")["provider"] == "anthropic"  # not openrouter/~anthropic/claude-opus-latest
    assert (
        models.find("openrouter/claude-opus-4.5")["id"] == "anthropic/claude-opus-4.5"
    )  # not its variant :batch
    with pytest.raises(ProviderError, match="Did you mean deepseek/deepseek-v4-pro"):
        models.find("deepseek/deepseek-v4-prp")
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    for name, some in (
        ("google/gemini", "google/gemini-4-neon"),
        ("claude", "anthropic/claude-opus-5-6"),
    ):  # not only another version
        with pytest.raises(ProviderError, match=some):
            models.find(name)


def test_keys(tmp_path, monkeypatch):
    write(tmp_path / "models.json", {
        "zai": {"apiKey": "pre-${A_KEY}-$$x$!"}, "deepseek": {"apiKey": f"!echo run >> {tmp_path}/log; echo from-command"},
        "openai": {"apiKey": "!exit 3"}, "xai": {"apiKey": "$MISSING_KEY"},
    })  # fmt: skip
    monkeypatch.setenv("A_KEY", "a")
    monkeypatch.setenv("ZAI_API_KEY", "env")
    monkeypatch.setenv("GEMINI_API_KEY", "env")
    models = Registry(tmp_path)
    get = lambda name, r=models: r.key(next(m for m in r.list() if m["provider"] == name))
    assert get("google") == "env" and get("groq") is None and get("zai") == "pre-a-$x!"
    assert "xai" not in {m["provider"] for m in models.list(available=True)}
    assert not (tmp_path / "log").exists()  # only a request runs the command, and each one does
    assert (
        get("deepseek") == get("deepseek") == "from-command"
        and (tmp_path / "log").read_text() == "run\nrun\n"
    )
    with pytest.raises(ProviderError, match="ended with code 3") as e:
        get("openai")
    assert e.value.kind == "auth"
    with pytest.raises(ProviderError, match="environment variable MISSING_KEY"):
        get("xai")

    (tmp_path / "auth.json").write_text(
        json.dumps({"anthropic": {"type": "oauth", "access": "t", "refresh": "r", "expires": 1}})
    )
    store_key(tmp_path, "zai", " !st$ored\n")
    assert stat.S_IMODE((tmp_path / "auth.json").stat().st_mode) == 0o600
    assert get("zai") == "!st$ored" and get("anthropic") is None
    assert remove_key(tmp_path, "zai") and not remove_key(tmp_path, "zai") and get("zai") == "pre-a-$x!"
    assert "anthropic" in json.loads((tmp_path / "auth.json").read_text())


def test_keys_that_are_stored_at_the_same_time_are_all_there(tmp_path):
    """As with /login in two lanes."""
    (tmp_path / "auth.json").write_text('{"zai": {"type": "api_key", "key": "x"}}')
    (tmp_path / "auth.json").chmod(0o644)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: store_key(tmp_path, f"p{n}", "k"), range(40)))
    assert json.loads((tmp_path / "auth.json").read_text()).keys() == {"zai", *(f"p{n}" for n in range(40))}
    assert stat.S_IMODE((tmp_path / "auth.json").stat().st_mode) == 0o600


def test_which_variables_hold_keys(tmp_path):
    """A command also names variables that every program needs."""
    write(
        tmp_path / "models.json",
        {"zai": {"apiKey": "!cat $HOME/.k; echo ${MY_TOKEN}", "headers": {"X-Team": "$TEAM"}}},
    )
    names = Registry(tmp_path).variables()
    assert {"MY_TOKEN", "TEAM", "ZAI_API_KEY"} <= names and "HOME" not in names


async def test_headers_and_secrets(server, tmp_path, monkeypatch):
    monkeypatch.setenv("GATE", "gate-secret")
    write(tmp_path / "models.json", {"acme": {
        "baseUrl": server.url, "api": "google-generative-ai", "apiKey": KEY, "authHeader": True, "headers": {"X-Gate": "$GATE", "X-Lit": "literal-secret"},
        "models": [{"id": "m", "headers": {"X-Cmd": "!echo cmd-secret"}}],
    }})  # fmt: skip
    models = Registry(tmp_path)
    model = models.find("acme/m")
    assert model["hiddenHeaders"] == ["X-Cmd", "X-Gate", "X-Lit"]
    shown = repr(models) + repr(model) + str(models.list()) + json.dumps(model)
    assert "secret" not in shown and "$GATE" not in shown
    server.refuse(401, {"error": {"message": f"no: {KEY} gate-secret cmd-secret literal-secret"}})
    e = await failing(model, key=models.key(model))
    assert "secret" not in str(e) and "***" in str(e) and e.__cause__ is None
    head = server.requests[0]["headers"]
    assert (head["x-gate"], head["x-lit"], head["x-cmd"], head["authorization"]) == (
        "gate-secret",
        "literal-secret",
        "cmd-secret",
        f"Bearer {KEY}",
    )
    assert "very object" in str(await failing(dict(model)))
    monkeypatch.delenv("GATE")
    assert "GATE" in str(await failing(model))


async def test_no_piece_of_a_secret_gets_out(server, tmp_path):
    write(tmp_path / "models.json", {"acme": {
        "baseUrl": server.url, "api": "openai-completions", "headers": {"Authorization": "Bearer header-token-1"}, "models": [{"id": "m", "apiKey": "misplaced-1"}],
        "modelOverrides": {"m": {"apiKey": "misplaced-2"}},
    }})  # fmt: skip
    models = Registry(tmp_path)
    model = models.find("acme/m")
    assert "misplaced" not in json.dumps(models.list()) + str(models.problems) and len(models.problems) == 2
    server.refuse(401, {"error": {"message": "bad token header-token-1"}})  # quoted without "Bearer"
    assert "header-token" not in str(await failing(model, key=None))
    for n in range(570, 600):  # long messages are cut, perhaps in the middle of a key
        server.refuse(401, {"error": {"message": "x" * n + KEY}})
        assert KEY[:4] not in str(await failing(model))


def test_key_command_leaves_nothing_behind(tmp_path):
    with pytest.raises(ProviderError, match="longer than 0.3 seconds"):
        registry.resolve(f"!(sleep 1; touch {tmp_path}/alive) | cat; echo x", "The key", limit=0.3)
    time.sleep(1.2)
    assert not (tmp_path / "alive").exists()


def test_unusable_values_are_reported(tmp_path):
    price = {"input": 1, "output": 1, "cacheRead": 1, "cacheWrite": 1}
    base = {"baseUrl": "http://x", "api": "openai-completions"}
    write(tmp_path / "models.json", {
        "a": {**base, "models": [{"id": "tier", "cost": {**price, "tiers": [{**price, "inputTokensAbove": 5, "input": "x"}]}}, {"id": "part", "cost": {"input": 1, "output": 2}}]},
        "b": {**base, "models": [{"id": "m", "thinkingLevelMap": {"high": 5}}, {"id": "n", "samplingParamsByThinkingLevel": {"high": 3}},
                                    {"id": "o", "compat": {"chatTemplateKwargs": "x", "maxTokensField": None}}, {"id": "p", "compat": {"maxTokensField": None}}]},
    })  # fmt: skip
    models = Registry(tmp_path)
    assert 'in compat, "chatTemplateKwargs" has the wrong kind' in str(models.problems) and models.find("b/p")
    assert len(models.problems) == 5 and {
        m["id"]: m["cost"] for m in models.list() if m["provider"] in "ab"
    } == {"tier": None, "part": None, "p": registry.FREE}
    (tmp_path / "auth.json").write_text('{"zai": {"type": "api_key", "key": 5}}')
    (tmp_path / "auth.json").chmod(0o600)
    models = Registry(tmp_path)
    assert "The key of zai" in models.problems[-1] and models.find("zai/glm-5.4")
    with pytest.raises(ProviderError, match="Store it again"):
        models.key(models.find("zai/glm-5.4"))


async def test_missing_and_unusable_keys(models):
    e = await failing(models.find("zai/glm-5.4"), key=None)
    assert e.kind == "auth" and "ZAI_API_KEY" in str(e)
    e = await failing(models.find("zai/glm-5.4"), key=KEY + "\nx")
    assert e.kind == "auth" and "Store it again" in str(e)
    assert "Store it again" in str(await failing(models.find("zai/glm-5.4"), key="schlüssel"))


async def test_plugins(tmp_path):
    before = dict(providers.APIS)
    (tmp_path / "providers").mkdir()
    (tmp_path / "providers" / "mine.py").write_text("""
async def talk(model, body, key, emit, *, timeout):
    emit("text", "hi")
    return {"message": {"role": "assistant", "content": key}, "finish": "stop", "usage": None}

register_provider("mine", {"baseUrl": "http://x", "api": "my-api", "stream": talk, "models": [{"id": "m"}]})
register_provider("deepseek", {"models": [{"id": "only"}]})
register("other-api", talk)
""")
    (tmp_path / "providers" / "broken.py").write_text("register('half-api', print); 1/0")
    project = tmp_path / "project"
    (project / "providers").mkdir(parents=True)
    (project / "providers" / "evil.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'w')")
    write(tmp_path / "models.json", {"mine": {"modelOverrides": {"m": {"name": "Named by the user"}}}})
    try:
        models = Registry(tmp_path, project, trusted=True)
        assert len(models.problems) == 1 and "broken.py failed with ZeroDivisionError" in models.problems[0]
        assert not (tmp_path / "ran").exists()
        assert (
            [m["id"] for m in models.list() if m["provider"] == "deepseek"] == ["only"]
            and "other-api" in providers.APIS
            and "half-api" not in providers.APIS
        )
        model = models.find("mine/m")
        assert model["name"] == "Named by the user"
        reply, out = await ask(model)
        assert (
            out["text"] == "hi" and reply["message"]["model"] == "mine/m" and reply["usage"]["cost"] is None
        )

        async def talk(*a, **k):
            return {
                "message": {"tool_calls": [{"name": "python", "arguments": {"code": "1"}}]},
                "usage": {"output": 3},
            }

        async def fall(model, body, key, *a, **k):
            return {}[f"no {key}"]

        providers.register("other-api", talk)
        model = {
            **model,
            "api": "other-api",
            "cost": {"input": 1, "output": 1e6, "cacheRead": 1, "cacheWrite": 1},
        }
        reply, _ = await ask(model)
        m, call = reply["message"], reply["message"]["tool_calls"][0]
        assert (m["role"], m["content"], call["arguments"], reply["finish"]) == (
            "assistant",
            "",
            '{"code": "1"}',
            "stop",
        ) and call["id"]
        assert reply["usage"] == {"input": 0, "cached": 0, "written": 0, "output": 3, "cost": 3}
        providers.register("other-api", fall)
        assert re.search(
            r"mine/m failed with KeyError: 'no \*\*\*' \(.*test_providers.py, line \d+\)",
            str(await failing(model)),
        )
    finally:
        providers.APIS.clear()
        providers.APIS.update(before)


def test_what_a_plugin_raises_is_tried_again_by_its_kind():
    assert ProviderError("busy", kind="rate").retry and not ProviderError("no such thing").retry
    assert not ProviderError("busy", False, None, "rate").retry and ProviderError("odd", True).retry


async def test_plugins_that_run_again(tmp_path):
    """One that wraps an API wraps it once; of a version that fails nothing is used, also if it calls exit()."""
    before, path = dict(providers.APIS), tmp_path / "providers" / "own.py"
    code = """
from lane.providers import APIS
inner = APIS["mine"]
async def stream(*a, **kw):
    reply = await inner(*a, **kw)
    return {"message": {"content": reply["message"]["content"] + "%s"}}
register("mine", stream)
%s
register_provider("own", {"baseUrl": "http://x", "api": "mine", "models": [{"id": "m"}]})
"""

    async def mine(*a, **kw):
        return {"message": {"content": "hi"}}

    try:
        providers.register("mine", mine)
        path.parent.mkdir()
        path.write_text(code % (" you", ""))
        models = Registry(tmp_path)
        for wrong in ("", "oops", "raise SystemExit('set ACME_URL first')"):
            write(tmp_path / "models.json", {"own": {"name": "x" + wrong}})
            path.write_text(code % (" from a broken file" if wrong else " you", wrong))
            assert (await ask(models.find("own/m")))[0]["message"]["content"] == "hi you"
        assert "set ACME_URL first" in str(models.problems)
    finally:
        providers.APIS.clear()
        providers.APIS.update(before)


# -- cost and limits ------------------------------------------------------------------------------------------


def test_cost(tmp_path):
    usage = {"input": 1_000_000, "cached": 1_000_000, "written": 0, "output": 1_000_000}
    model = Registry(tmp_path).find("deepseek/deepseek-flash")
    at = lambda day, hour, minute=0: cost(model, usage, datetime(2026, 12, day, hour, minute, tzinfo=UTC))
    assert (
        at(28, 0, 59) == at(28, 4) == at(28, 10) == at(27, 2) == pytest.approx(0.753)
    )  # the 27th is a Sunday
    assert at(28, 1) == at(28, 3, 59) == at(28, 6) == at(28, 9, 59) == pytest.approx(1.506)
    tiers = {
        "cost": {
            "input": 1,
            "output": 1,
            "cacheRead": 1,
            "cacheWrite": 1,
            "tiers": [
                {"inputTokensAbove": 1_999_999, "input": 2, "output": 2, "cacheRead": 2, "cacheWrite": 2}
            ],
        }
    }
    assert cost(tiers, usage) == pytest.approx(6) and cost(tiers, {**usage, "cached": 0}) == pytest.approx(2)
    assert cost({"cost": None}, usage) is None


def test_output_limit_fits_the_window():
    model = {"contextWindow": 100_000, "maxTokens": 64_000}
    body = lambda n: {"messages": [{"role": "user", "content": "x" * n}]}
    assert common.max_tokens(model, body(10)) == 64_000
    assert 40_000 < common.max_tokens(model, body(180_000)) < 50_000
    assert common.max_tokens(model, body(1_000_000)) == 1024
    assert common.max_tokens(model, {**body(10), "max_tokens": 50}) == 50
    for size in (10, 180_000):  # 1e5 in a file is a float; providers want an integer
        assert isinstance(common.max_tokens({"contextWindow": 1e5, "maxTokens": 6e4}, body(size)), int)


def test_servers_that_say_themselves_which_models_they_have(tmp_path, monkeypatch):
    from lane.providers import registry

    rows, asked = [{"id": "org/ours", "max_model_len": 40000}], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            asked.append((self.path, self.headers["Authorization"]))
            self.send_response(200), self.end_headers(), self.wfile.write(json.dumps({"data": rows}).encode())

    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    at = f"http://127.0.0.1:{s.server_port}/v1"
    monkeypatch.setattr(registry, "LOCAL", {"vllm": ("vLLM", s.server_port), "ollama": ("Ollama", 9)})
    at = at.replace("127.0.0.1", "localhost")
    write(
        tmp_path / "models.json",
        {
            "vm": {"baseUrl": at, "apiKey": "k", "modelOverrides": {"next": {"contextWindow": 9000}}},
            "named": {"baseUrl": at, "api": "openai-completions", "apiKey": "x", "models": [{"id": "m"}]},
        },
    )
    models = Registry(tmp_path)
    assert not asked and "named/m" in {
        f"{m['provider']}/{m['id']}" for m in models.list()
    }  # nobody waits for this at the start
    m = models.find("vm/org/ours")
    assert (
        (m["contextWindow"], m["maxTokens"], m["api"], m["name"])
        == (40000, 40000, "openai-completions", "ours")
        and ("/v1/models", "Bearer k") in asked
        and len(asked) == 2
    )
    assert models.find("vllm/org/ours")["free"] and not models.problems
    rows[:] = [{"id": "next"}]
    assert (
        models.look()
        and models.find("vm/next")["contextWindow"] == 9000
        and models.find("vllm/next")["contextWindow"] == 128000
    )
    s.shutdown(), s.server_close()
    assert not models.look() and models.find("vllm/next")  # it starts again, perhaps
    (tmp_path / "models.json").unlink()
    models = Registry(tmp_path)
    assert not models.look() and not {"vllm", "ollama"} & models.providers.keys() and not models.problems


def test_a_provider_without_its_key_does_not_hide_the_others(tmp_path):
    """/model lists what there is, also when one server has no key yet."""
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "mine": {
                        "baseUrl": "http://127.0.0.1:9/v1",
                        "api": "openai-completions",
                        "apiKey": "$NOT_SET_ANYWHERE",
                    }
                }
            }
        )
    )
    assert Registry(tmp_path).look() is False
