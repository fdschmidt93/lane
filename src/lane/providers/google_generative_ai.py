"""POST {baseUrl}/models/{id}:streamGenerateContent, the Gemini API. Follows pi's api/google-shared.ts (MIT).

Gemini signs parts of its reply and wants the signatures back on the same parts, so signed replies keep their parts in
message["native"]["parts"]; function calls in there are only references to message["tool_calls"].
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from lane.core.wire import ModelInfo

from . import common
from .common import Body, Emit, Usage, compat

FINISH = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "CONTINUATION": "length",
    "MALFORMED_FUNCTION_CALL": "overload",  # an accident of this one reply
    "MALFORMED_RESPONSE": "overload",
}
BUDGETS = {  # by model family; other models decide themselves (-1)
    "2.5-pro": {"minimal": 128, "low": 2048, "medium": 8192, "high": 32768},
    "2.5-flash-lite": {"minimal": 512, "low": 2048, "medium": 8192, "high": 24576},
    "2.5-flash": {"minimal": 128, "low": 2048, "medium": 8192, "high": 24576},
}


def generation(model: ModelInfo) -> int:
    found = re.search(r"gemini(?:-live)?-(\d+)", model["id"].lower())
    return int(found[1]) if found else 0


def thinking(model: ModelInfo, c: dict[str, Any], lvl: str) -> dict[str, Any]:
    if not model.get("reasoning"):
        return {}
    by_level = generation(model) >= 4 or re.search(
        r"gemini-3(\.\d+)?-(pro|flash)|gemma-?4|^gemini-flash(-lite)?-latest$", model["id"].lower()
    )
    if c.get("thinkingConfig"):
        by_level = c["thinkingConfig"] == "level"
    if lvl == "off":
        out = {"thinkingBudget": 0}
    elif by_level:
        out = {"includeThoughts": True, "thinkingLevel": common.effort(model, lvl).upper()}
    else:
        sizes = next((v for k, v in BUDGETS.items() if k in model["id"]), {})
        word = common.effort(model, lvl).lower()
        out = {
            "includeThoughts": True,
            "thinkingBudget": sizes.get("high" if word in ("xhigh", "max") else word, -1),
        }
    return {"thinkingConfig": out}


def contents(model: ModelInfo, body: dict[str, Any], ids: bool) -> list[dict]:
    """The conversation; `ids`: whether this model wants the ids of function calls."""
    out: list[dict] = []
    for m in common.apart(common.history(model, body)):
        if m["role"] == "system":
            continue
        if m["role"] == "assistant":
            calls = {
                t["id"]: {
                    "name": t["name"],
                    "args": json.loads(t["arguments"]),
                    **({"id": t["id"]} if ids else {}),
                }
                for t in m["tool_calls"]
            }
            if m.get("native"):
                known = [
                    p for p in m["native"]["parts"] if "functionCall" not in p or p["functionCall"] in calls
                ]
                parts = [
                    {**p, "functionCall": calls[p["functionCall"]]} if "functionCall" in p else p
                    for p in known
                ]
            else:
                parts = ([{"text": m["content"]}] if m.get("content") else []) + [
                    {"functionCall": x} for x in calls.values()
                ]
        elif m["role"] == "tool":
            parts = [
                {
                    "functionResponse": {
                        "name": m["name"],
                        "response": {"output": m["content"]},
                        **({"id": m["tool_call_id"]} if ids else {}),
                    }
                }
            ]
            if out and "functionResponse" in out[-1]["parts"][-1]:  # all results of a turn in one message
                out[-1]["parts"] += parts
                continue
        else:
            parts = [
                {"text": m["content"]},
                *({"inlineData": {"mimeType": x["mime"], "data": x["data"]}} for x in m.get("images") or []),
            ]
        if parts:
            out.append({"role": "model" if m["role"] == "assistant" else "user", "parts": parts})
    return out


def payload(model: ModelInfo, body: dict[str, Any], c: dict[str, Any]) -> dict[str, Any]:
    lvl = common.level(model, body.get("thinking"))
    ids = c.get(
        "requiresToolCallId", generation(model) >= 3 or model["id"].startswith(("claude-", "gpt-oss-"))
    )
    out = {
        "contents": contents(model, body, ids),
        "generationConfig": {"maxOutputTokens": common.max_tokens(model, body), **thinking(model, c, lvl)},
    }
    system = "\n\n".join(m["content"] for m in body["messages"] if m["role"] == "system")
    if system:
        out["systemInstruction"] = {"parts": [{"text": system}]}
    if body.get("tools"):
        out["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "parametersJsonSchema": t["parameters"],
                    }
                    for t in body["tools"]
                ]
            }
        ]
    return out


async def stream(model: ModelInfo, body: Body, key: str | None, emit: Emit, *, timeout: float) -> dict:
    parts, calls, seen = [], [], {"finish": None, "usage": None, "blocked": None}

    def handle(event: str, chunk: dict[str, Any]) -> None:
        seen["usage"] = chunk.get("usageMetadata") or seen["usage"]
        blocked = chunk.get("promptFeedback") or {}
        if blocked.get("blockReason"):
            seen["blocked"] = f"{blocked['blockReason']} {blocked.get('blockReasonMessage') or ''}"
        candidate = (chunk.get("candidates") or [{}])[0]
        seen["finish"] = candidate.get("finishReason") or seen["finish"]
        for p in (candidate.get("content") or {}).get("parts") or []:
            sign = {"thoughtSignature": p["thoughtSignature"]} if p.get("thoughtSignature") else {}
            if "functionCall" in p:
                f = p["functionCall"]
                args = json.dumps(f.get("args") or {}, ensure_ascii=False)
                common.own_ids([*calls, call := {"id": f.get("id"), "name": f["name"], "arguments": args}])
                calls.append(call)
                parts.append({"functionCall": call["id"], **sign})
                emit("tool", f["name"])
                emit("tool", args)
            elif "text" in p:
                thought = {"thought": True} if p.get("thought") else {}
                last = parts[-1] if parts else {}
                # A signature closes its part; text after it starts a new one.
                if (
                    "text" in last
                    and "thoughtSignature" not in last
                    and last.get("thought") == thought.get("thought")
                ):
                    last["text"] += p["text"]
                    last.update(sign)
                elif p["text"] or sign:
                    parts.append({"text": p["text"], **thought, **sign})
                if p["text"]:
                    emit("reasoning" if thought else "text", p["text"])

    path = f"/models/{quote(model['id'], safe='')}:streamGenerateContent?alt=sse"
    own = {"x-goog-api-key": key} if key else {}
    await common.post(
        model,
        path,
        common.headers(model, own),
        payload(model, body, compat(model)),
        handle,
        timeout,
    )

    if seen["finish"] is None and seen["blocked"]:
        raise common.refused(model, f"the prompt was blocked, {seen['blocked'].strip().rstrip('.')}")
    finish = common.ending(model, seen["finish"], FINISH, calls)
    text = "".join(p["text"] for p in parts if "text" in p and "thought" not in p)
    thought = "".join(p["text"] for p in parts if "thought" in p)
    signed = any("thoughtSignature" in p for p in parts)
    message = common.answer(text, thought, calls, {"api": model["api"], "parts": parts} if signed else None)
    return {"message": message, "finish": finish, "usage": seen["usage"] and usage(model, seen["usage"])}


def usage(model: ModelInfo, u: dict[str, Any]) -> Usage:
    output = (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0)
    return common.used(u.get("promptTokenCount"), u.get("cachedContentTokenCount"), 0, output)
