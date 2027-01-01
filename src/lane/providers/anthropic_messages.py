"""POST {baseUrl}/v1/messages: Anthropic's API, also offered by gateways. Follows pi's api/anthropic-messages.ts (MIT).

Thinking blocks carry signatures and must go back unchanged and in place, so replies with thinking keep their blocks
in message["native"]["blocks"]; tool calls in there are only references to message["tool_calls"].
"""

from __future__ import annotations

import json
from typing import Any

from lane.core.wire import ChatMessage, ModelInfo

from . import common
from .common import Body, Emit, Usage, compat

POINT = {"cache_control": {"type": "ephemeral"}}  # everything up to here is cached for five minutes
FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "model_context_window_exceeded": "context",
}


def blocks(m: ChatMessage, c: dict[str, Any]) -> list[dict]:
    """The content blocks of an assistant message."""
    calls = {
        t["id"]: {"type": "tool_use", "id": t["id"], "name": t["name"], "input": json.loads(t["arguments"])}
        for t in m["tool_calls"]
    }
    if not m.get("native"):
        return ([{"type": "text", "text": m["content"]}] if (m.get("content") or "").strip() else []) + list(
            calls.values()
        )
    out: list[dict] = []
    for b in m["native"]["blocks"]:
        if b["type"] == "tool_use":
            out += [calls[b["id"]]] if b["id"] in calls else []
        elif b["type"] != "thinking" or b["signature"] or c.get("allowEmptySignature"):
            out.append(b)
        elif b["thinking"].strip():
            out.append({"type": "text", "text": b["thinking"]})
    while out and "thinking" in out[-1]["type"]:  # a message may not end with thinking
        out.pop()
    return out


def word(model: ModelInfo, lvl: str) -> str:
    return (model.get("thinkingLevelMap") or {}).get(lvl) or {"minimal": "low"}.get(lvl, lvl)


def messages(
    model: ModelInfo, body: dict[str, Any], c: dict[str, Any], changes: dict[int, str]
) -> list[dict]:
    out: list[dict] = []
    for i, m in enumerate(common.history(model, body)):
        if m["role"] == "system":
            continue
        seen = [
            {"type": "image", "source": {"type": "base64", "media_type": x["mime"], "data": x["data"]}}
            for x in m.get("images") or []
        ]
        if m["role"] == "assistant":
            content = blocks(m, c)
        elif m["role"] == "tool":
            content = [
                {
                    "type": "tool_result",
                    "tool_use_id": m["tool_call_id"],
                    "content": [{"type": "text", "text": m["content"]}, *seen] if seen else m["content"],
                }
            ]
            if out and out[-1]["content"][0]["type"] == "tool_result":  # all results of a turn in one message
                out[-1]["content"] += content
                continue
        else:
            content = [*([{"type": "text", "text": m["content"]}] if m["content"].strip() else []), *seen]
        if content:
            if i in changes:
                out.append(
                    {"role": "system", "content": [], "output_config": {"effort": word(model, changes[i])}}
                )
            out.append({"role": "assistant" if m["role"] == "assistant" else "user", "content": content})
    if out and out[-1]["role"] == "user":
        out[-1]["content"][-1] = {**out[-1]["content"][-1], **POINT}
    return out


def tools(body: dict[str, Any], c: dict[str, Any]) -> list[dict]:
    out: list[dict] = []
    for t in body.get("tools") or []:
        # refused at the root
        schema = {k: v for k, v in t["parameters"].items() if k not in ("anyOf", "oneOf", "allOf")}
        eager = {"eager_input_streaming": True} if c.get("supportsEagerToolInputStreaming", True) else {}
        out.append(
            {
                "name": t["name"],
                "description": t["description"],
                **eager,
                "input_schema": {"type": "object", "properties": {}, **schema},
            }
        )
    if out and c.get("supportsCacheControlOnTools", True):
        out[-1] |= POINT
    return out


def payload(model: ModelInfo, body: dict[str, Any], c: dict[str, Any]) -> tuple[dict, list[str]]:
    """The body, and the beta features it needs."""
    (lvl, changes), betas = common.changes(model, body), []
    limit = common.max_tokens(model, body)
    out: dict[str, Any] = {
        "model": model["id"],
        "messages": messages(model, body, c, changes),
        "max_tokens": limit,
        "stream": True,
    }
    system = "\n\n".join(m["content"] for m in body["messages"] if m["role"] == "system")
    if system.strip():
        out["system"] = [{"type": "text", "text": system, **POINT}]
    given = tools(body, c)
    if given:
        out["tools"] = given
        if not c.get("supportsEagerToolInputStreaming", True):
            betas.append("fine-grained-tool-streaming-2025-05-14")
    budget = min(common.BUDGETS.get(lvl, 0), limit - 1024)
    if not model.get("reasoning"):
        pass
    elif lvl == "off":
        out["thinking"] = {"type": "disabled"}
    elif c.get("forceAdaptiveThinking") or c.get("supportsMidConvoEffort"):
        out["thinking"] = {"type": "adaptive", "display": "summarized"}
        out["output_config"] = {"effort": word(model, lvl)}
        if c.get("supportsMidConvoEffort"):
            # These models tie thinking to everything before it. After a change there (a new tool, say) the API would
            # refuse every further request; this makes it drop the old thinking instead.
            out["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}  # ty: ignore[invalid-assignment]
            betas.append("thinking-binding-controls-2026-08-01")
        if changes:
            betas.append("mid-conversation-output-config-2026-07-01")
    elif budget >= 1024:
        out["thinking"] = {"type": "enabled", "budget_tokens": budget, "display": "summarized"}
        betas.append("interleaved-thinking-2025-05-14")
    if others := c.get("allowedFallbackModels"):  # one of them answers if this model refuses
        out["fallbacks"] = [{"model": x["model"]} for x in others]
        betas.append("server-side-fallback-2026-07-01")
    return out, betas


async def stream(model: ModelInfo, body: Body, key: str | None, emit: Emit, *, timeout: float) -> dict:
    if key and "sk-ant-oat" in key:
        raise common.ProviderError(
            "This is a login token of a Claude subscription. lane needs an API key from platform.claude.com.",
            kind="auth",
        )
    c = compat(model)
    parts, used = {}, {}
    seen: dict[str, Any] = {"stop": None, "why": "", "end": False, "model": None}

    def handle(event: str, e: dict[str, Any]) -> bool | None:
        kind = e.get("type") or event
        if kind == "message_start":
            used.update(e["message"].get("usage") or {})
            seen["model"] = e["message"].get("model")
        elif kind == "content_block_start":
            b = parts[e["index"]] = dict(e["content_block"])
            if b["type"] == "tool_use":
                b["json"] = ""
                emit("tool", b["name"])
            elif b["type"] in ("text", "thinking") and b.setdefault(
                b["type"], ""
            ):  # gateways may leave out what is empty
                emit("reasoning" if b["type"] == "thinking" else "text", b[b["type"]])
        elif kind == "content_block_delta":
            b, d = parts[e["index"]], e["delta"]
            if d["type"] == "text_delta":
                b["text"] += d["text"]
                emit("text", d["text"])
            elif d["type"] == "thinking_delta":
                b["thinking"] += d["thinking"]
                emit("reasoning", d["thinking"])
            elif d["type"] == "signature_delta":
                b["signature"] = (b.get("signature") or "") + d["signature"]
            elif d["type"] == "input_json_delta":
                b["json"] += d["partial_json"]
                emit("tool", d["partial_json"])
        elif kind == "message_delta":
            used.update(common.told(e.get("usage") or {}))
            seen["stop"] = e["delta"].get("stop_reason") or seen["stop"]
            seen["why"] = (e["delta"].get("stop_details") or {}).get("explanation") or ""
        elif kind == "message_stop":
            seen["end"] = True
            return True

    data, betas = payload(model, body, c)
    own = (
        {"anthropic-version": "2023-06-01"}
        | ({"x-api-key": key} if key else {})
        | ({"anthropic-beta": ",".join(betas)} if betas else {})
    )
    if c.get("sendSessionAffinityHeaders"):
        own |= common.affinity(body, c, ["x-session-affinity"], ["x-session-affinity"])
    await common.post(model, "/v1/messages", common.headers(model, own), data, handle, timeout)

    stop = seen["stop"] if seen["end"] else None
    finish = common.ending(model, stop, FINISH, why=seen["why"].rstrip("."))
    with common.reading(model):
        out = reply(model, [parts[i] for i in sorted(parts)], finish, used)
        other = next(
            (
                x
                for x in c.get("allowedFallbackModels") or []
                if (x["provider"], x["model"]) == (model["provider"], seen["model"])
            ),
            None,
        )
        if other and out["usage"]:
            out["usage"].setdefault("cost", common.cost(other, out["usage"]))
        return out


def reply(model: ModelInfo, parts: list[dict], finish: str, used: dict[str, int]) -> dict:
    text = "".join(b["text"] for b in parts if b["type"] == "text")
    thought = "\n\n".join(b["thinking"] for b in parts if b["type"] == "thinking" and b["thinking"])
    # before `native`, which refers to them
    used_tools = common.own_ids([b for b in parts if b["type"] == "tool_use"])
    calls = [
        {"id": b["id"], "name": b["name"], "arguments": b["json"] or json.dumps(b.get("input") or {})}
        for b in used_tools
    ]
    native: dict | None = None
    if any("thinking" in b["type"] for b in parts):
        keep = {
            "thinking": ("thinking", "signature"),
            "redacted_thinking": ("data",),
            "text": ("text",),
            "tool_use": ("id",),
        }
        rows = [
            {"type": b["type"], **{k: b.get(k) or "" for k in keep[b["type"]]}}
            for b in parts
            if b["type"] in keep
        ]
        native = {
            "api": model["api"],
            "blocks": [b for b in rows if b["type"] != "text" or b["text"].strip()],
        }
    return {
        "message": common.answer(text, thought, calls, native),
        "finish": finish,
        "usage": usage(model, used) if used else None,
    }


def usage(model: ModelInfo, u: dict[str, Any]) -> Usage:
    return {
        "input": u.get("input_tokens") or 0,
        "cached": u.get("cache_read_input_tokens") or 0,
        "written": u.get("cache_creation_input_tokens") or 0,
        "output": u.get("output_tokens") or 0,
        **common.billed(model, u),
    }
