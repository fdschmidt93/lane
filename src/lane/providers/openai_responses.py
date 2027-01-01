"""POST {baseUrl}/responses: OpenAI's own API, also spoken by xAI and gateways. Follows pi's api/openai-responses.ts (MIT).

Nothing is stored at OpenAI. Reasoning comes back encrypted and is kept in message["native"]["items"], in the order of
the reply; tool calls in there are only references, so a call that lane dropped is not sent back either.
"""

from __future__ import annotations

from typing import Any

from lane.core.wire import ChatMessage, ModelInfo

from . import common
from .common import Body, Emit, Usage, compat


def replay(m: ChatMessage) -> list[dict]:
    """The input items for an assistant message."""
    calls = {
        c["id"]: {
            "type": "function_call",
            "call_id": c["id"],
            "name": c["name"],
            "arguments": c["arguments"],
            "status": "completed",
        }
        for c in m["tool_calls"]
    }
    if not m.get("native"):
        return ([{"role": "assistant", "content": m["content"]}] if m.get("content") else []) + list(
            calls.values()
        )
    out: list[dict] = []
    for x in m["native"]["items"]:
        if x["type"] == "function_call":
            if x["call_id"] in calls:
                out.append(calls[x["call_id"]] | ({"id": x["id"]} if x.get("id") else {}))
        elif x["type"] == "message":
            out.append(
                {
                    "role": "assistant",
                    "status": "completed",
                    **x,
                    "content": [{"type": "output_text", "text": x["content"], "annotations": []}],
                }
            )
        else:
            out.append(x)
    while out and out[-1]["type"] == "reasoning":  # refused without the item it led to
        out.pop()
    return out


def payload(model: ModelInfo, body: dict[str, Any], c: dict[str, Any]) -> dict[str, Any]:
    (lvl, changes), items = common.changes(model, body), []
    for i, m in enumerate(common.history(model, body)):
        if i in changes:
            items.append(
                {"type": "configuration_update", "reasoning": {"effort": common.effort(model, changes[i])}}
            )
        seen = [
            {"type": "input_image", "image_url": f"data:{x['mime']};base64,{x['data']}"}
            for x in m.get("images") or []
        ]
        if m["role"] == "system":
            items.append(
                {
                    "role": "developer"
                    if model.get("reasoning") and c.get("supportsDeveloperRole", True)
                    else "system",
                    "content": m["content"],
                }
            )
        elif m["role"] == "user":
            items.append({"role": "user", "content": [{"type": "input_text", "text": m["content"]}, *seen]})
        elif m["role"] == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m["tool_call_id"],
                    "output": [{"type": "input_text", "text": m["content"]}, *seen] if seen else m["content"],
                }
            )
        else:
            items += replay(m)
    out = {"model": model["id"], "input": items, "stream": True, "store": False}
    if c.get("promptCacheKeyMode") != "disabled":
        out["prompt_cache_key"] = common.conversation(body)
    if c.get("supportsMaxOutputTokens", True):
        out["max_output_tokens"] = max(16, common.max_tokens(model, body))
    if body.get("tools"):
        strict = {"strict": False} if c.get("supportsStrictMode") else {}
        out["tools"] = [{"type": "function", **t, **strict} for t in body["tools"]]
    if model.get("reasoning"):
        words = {
            "effort": common.effort(model, lvl)
            if lvl != "off"
            else (model.get("thinkingLevelMap") or {}).get("off", "none")
        }
        if lvl != "off":
            out["reasoning"] = {**words, "summary": "auto"}
        elif words["effort"]:
            out["reasoning"] = words
        out["include"] = ["reasoning.encrypted_content"]
    return out | common.sampling(model, common.level(model, body.get("thinking")))


async def stream(model: ModelInfo, body: Body, key: str | None, emit: Emit, *, timeout: float) -> dict:
    c = compat(model)
    done, open_calls = {}, {}
    seen: dict[str, Any] = {"text": 0, "end": None}

    def handle(event: str, e: dict[str, Any]) -> bool | None:
        kind, i = e.get("type") or event, e.get("output_index")
        if kind == "response.output_item.added":
            item = e["item"]
            if item["type"] == "function_call":
                open_calls[i] = 0
                emit("tool", item["name"])
            elif item["type"] == "message":
                seen["text"] += 1
                if seen["text"] > 1:
                    emit("text", "\n\n")
        elif kind in ("response.output_text.delta", "response.refusal.delta"):
            emit("text", e["delta"])
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            emit("reasoning", e["delta"])
        elif kind == "response.reasoning_summary_part.done":
            emit("reasoning", "\n\n")
        elif kind == "response.function_call_arguments.delta":
            open_calls[i] += len(e["delta"])
            emit("tool", e["delta"])
        elif kind == "response.output_item.done":
            item = done[i] = e["item"]
            if item["type"] == "function_call" and not open_calls.pop(i, 0) and item.get("arguments"):
                emit("tool", item["arguments"])  # a server that sends the arguments in one piece
        elif kind == "error":
            raise common.failure(model, e)
        elif kind == "response.failed":
            raise common.failure(
                model, {"error": e["response"].get("error") or "the reply failed without a reason"}
            )
        elif kind in ("response.completed", "response.incomplete"):
            seen["end"] = e["response"]
            return True

    names = ["x-client-request-id"]
    own = {"authorization": f"Bearer {key}"} if key else {}
    own |= common.affinity(body, c, ["session-id", *names], names)
    await common.post(
        model, "/responses", common.headers(model, own), payload(model, body, c), handle, timeout
    )

    end = seen["end"]
    if end is None:
        raise common.broken_off(model)
    reason = (end.get("incomplete_details") or {}).get("reason")
    if end.get("status") == "incomplete" and reason != "max_output_tokens":
        raise common.refused(model, reason or "no reason given")
    if end.get("status") in ("failed", "cancelled"):
        raise common.failure(
            model, {"error": end.get("error") or f"the reply was {end['status']} without a reason"}
        )
    cut = end.get("status") == "incomplete"
    if open_calls and not cut and not end.get("output"):
        raise common.broken_off(model)
    items = end.get("output") or []
    with common.reading(model):
        return reply(
            model,
            items if len(items) >= len(done) else [done[i] for i in sorted(done)],
            cut,
            end.get("usage"),
        )


def reply(model: ModelInfo, items: list[dict], cut: bool, used: dict[str, int] | None) -> dict:
    text, thought, calls, native = [], [], [], []
    common.own_ids([x for x in items if x["type"] == "function_call"], "call_id")
    for x in items:
        if x["type"] == "message":
            words = "".join(p.get("text") or p.get("refusal") or "" for p in x.get("content") or [])
            text.append(words)
            # gateways may lack ids
            native.append(
                {"type": "message", "content": words} | {k: x[k] for k in ("id", "phase") if x.get(k)}
            )
        elif x["type"] == "reasoning":
            thought += [p["text"] for p in x.get("summary") or x.get("content") or []]
            native.append(x)
        elif x["type"] == "function_call" and not (cut and x.get("status") == "incomplete"):
            calls.append({"id": x["call_id"], "name": x["name"], "arguments": x.get("arguments")})
            native.append({"type": "function_call", "id": x.get("id"), "call_id": x["call_id"]})
    message = common.answer(
        "\n\n".join(text), "\n\n".join(thought), calls, {"api": model["api"], "items": native}
    )
    return {
        "message": message,
        "finish": "length" if cut else "tool_calls" if calls else "stop",
        "usage": usage(model, used) if used else None,
    }


def usage(model: ModelInfo, u: dict[str, Any]) -> Usage:
    fine = u.get("input_tokens_details") or {}
    cached, written = fine.get("cached_tokens"), fine.get("cache_write_tokens")
    return common.used(u.get("input_tokens"), cached, written, u.get("output_tokens"))
