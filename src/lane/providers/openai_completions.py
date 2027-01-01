"""POST {baseUrl}/chat/completions, spoken by most providers with small differences.

The differences (`compat`), their defaults and the thinking formats follow pi's api/openai-completions.ts (MIT).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import partial
from typing import Any

from lane.core.wire import ChatMessage, ModelInfo

from . import common
from .common import Body, Emit, Usage

FIELDS = ("reasoning_content", "reasoning", "reasoning_text")  # where servers put the model's reasoning
BRIDGE = {"role": "assistant", "content": "I have processed the tool results."}
FINISH = {  # also what stands for a kind of error
    "stop": "stop",
    "end": "stop",
    "eos": "stop",
    "eos_token": "stop",
    "stop_sequence": "stop",
    "length": "length",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
    "network_error": "network",
    "insufficient_system_resource": "overload",
    "error": "overload",
    "abort": "overload",  # vLLM
    "model_context_window_exceeded": "context",
}


def compat(model: ModelInfo) -> dict[str, Any]:
    """What this server understands: guessed from provider and URL, then corrected by the model's `compat`."""
    on = partial(common.at, model)
    glm = common.is_glm(model)
    deepseek = on("deepseek", "deepseek.com")
    together = on("together", "api.together.ai", "api.together.xyz")
    moonshot = on("moonshotai moonshotai-cn", "api.moonshot.")
    openrouter = common.is_openrouter(model)
    nvidia = on("nvidia", "integrate.api.nvidia.com")
    ling = on("ant-ling", "api.ant-ling.com")
    gateway = on("cloudflare-ai-gateway", "gateway.ai.cloudflare.com")
    grok = on("xai", "api.x.ai")
    chutes = on("", "chutes.ai")
    short = glm or deepseek or together or moonshot or nvidia or ling or gateway or chutes
    other = (
        short
        or grok
        or on("cerebras opencode cloudflare-workers-ai", "cerebras.ai", "opencode.ai", "api.cloudflare.com")
    )
    out = {
        "supportsStore": not other,
        "supportsDeveloperRole": on("openai", "api.openai.com"),
        "supportsReasoningEffort": not (grok or glm or moonshot or together or gateway or nvidia or ling),
        "supportsUsageInStreaming": True,
        "supportsFinishReason": True,
        "maxTokensField": "max_tokens" if short else "max_completion_tokens",
        "requiresReasoningContentOnAssistantMessages": deepseek,
        "thinkingFormat": "deepseek"
        if deepseek or ling
        else "zai"
        if glm
        else "together"
        if together
        else "openrouter"
        if openrouter
        else "openai",
        "zaiToolStream": False,  # the catalog has it where it is needed
        "cacheControlFormat": "anthropic"
        if model["provider"] == "openrouter" and model["id"].startswith("anthropic/")
        else None,
        "promptCacheKeyMode": "auto",
    }
    out |= common.compat(model)
    if out["thinkingFormat"] == "ant-ling":
        out["thinkingFormat"] = "deepseek"
    return out


# -- request --------------------------------------------------------------------------------------------------


def messages(model: ModelInfo, body: dict[str, Any], c: dict[str, Any]) -> list[dict]:
    out, last = [], None
    for m in common.apart(common.history(model, body, 40)):
        role = m["role"]
        if role == "system":
            out.append(
                {
                    "role": "developer"
                    if model.get("reasoning") and c["supportsDeveloperRole"]
                    else "system",
                    "content": m["content"],
                }
            )
        elif role == "user":
            if last == "tool" and c.get("requiresAssistantAfterToolResult"):
                out.append(dict(BRIDGE))
            seen = [
                {"type": "image_url", "image_url": {"url": f"data:{x['mime']};base64,{x['data']}"}}
                for x in m.get("images") or []
            ]
            out.append(
                {
                    "role": "user",
                    "content": [{"type": "text", "text": m["content"]}, *seen] if seen else m["content"],
                }
            )
        elif role == "tool":
            result = {
                "role": "tool",
                "tool_call_id": m["tool_call_id"],
                "content": m["content"],
            }
            out.append(result | ({"name": m["name"]} if c.get("requiresToolResultName") else {}))
        else:
            sent = assistant(model, m, c)
            if not sent["content"] and "tool_calls" not in sent:
                continue  # nothing but reasoning: a reply that was stopped
            out.append(sent)
        last = role
    return out


def assistant(model: ModelInfo, m: ChatMessage, c: dict[str, Any]) -> dict[str, Any]:
    text, thought, native = m.get("content") or "", m.get("reasoning_content"), m.get("native") or {}
    out = {"role": "assistant", "content": text}
    if not text and not (
        c.get("requiresAssistantAfterToolResult") or c.get("requiresNonNullAssistantContent")
    ):
        out["content"] = None
    if native.get("details"):
        out["reasoning_details"] = native["details"]
    if thought and c.get("requiresThinkingAsText"):
        out["content"] = [{"type": "text", "text": t} for t in (thought, text) if t]
    elif thought and not native.get("details"):
        out[native.get("field") or "reasoning_content"] = thought
    if c["requiresReasoningContentOnAssistantMessages"] and model.get("reasoning"):
        out.setdefault("reasoning_content", "")  # DeepSeek answers 400 if any earlier message lacks it
    if m["tool_calls"]:
        out["tool_calls"] = [
            {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": t["arguments"]}}
            for t in m["tool_calls"]
        ]
    return out


def thinking(model: ModelInfo, c: dict[str, Any], lvl: str, limit: int) -> dict[str, Any]:
    """The fields that switch reasoning on and off, in the dialect of the server."""
    if not model.get("reasoning"):
        return {}
    on, form, given = lvl != "off", c["thinkingFormat"], model.get("thinkingLevelMap") or {}
    word = common.effort(model, lvl) if on else given.get("off")  # None: this server has no word for "off"
    can_stop = "off" not in given or given["off"] is not None
    strength = {"reasoning_effort": word} if on and c["supportsReasoningEffort"] else {}
    budget = min(common.BUDGETS[lvl], max(0, limit - 1024)) if on else 0
    out: dict[str, Any] = {}
    if form == "zai":
        out = {
            "thinking": {"type": "enabled", "clear_thinking": False} if on else {"type": "disabled"},
            **strength,
        }
    elif form == "deepseek":
        out = ({"thinking": {"type": "enabled" if on else "disabled"}} if on or can_stop else {}) | strength
    elif form == "qwen":
        out = {"enable_thinking": on, **strength}
    elif form == "qwen-chat-template":
        out = {"chat_template_kwargs": {"enable_thinking": on, "preserve_thinking": True}}
    elif form == "chat-template":
        out = template("chat_template_kwargs", c.get("chatTemplateKwargs"), on, word, budget)
    elif form == "baseten":
        out = template("chat_template_args", c.get("chatTemplateArgs"), on, word, budget)
        if c["supportsReasoningEffort"] and word:
            out["reasoning_effort"] = word
    elif form == "openrouter":
        out = {"reasoning": {"effort": word or "none"}} if on or can_stop else {}
    elif form == "together":
        out = {"reasoning": {"enabled": on}, **strength}
    elif form == "string-thinking":
        out = {"thinking": word or "none"} if on or can_stop else {}
    elif c["supportsReasoningEffort"] and word:
        out = {"reasoning_effort": word}
    field = c.get("thinkingTokenBudgetField") or (
        "thinking_token_budget" if c.get("supportsThinkingTokenBudget") else None
    )
    return out | ({field: budget} if field and budget else {})


def template(
    field: str, values: Mapping[str, Any] | None, on: bool, word: str | None, budget: int
) -> dict[str, Any]:
    """Fill {"$var": "thinking.enabled|effort|budget"} in the arguments of a chat template."""
    known, out = {"thinking.enabled": on, "thinking.effort": word, "thinking.budget": budget or None}, {}
    for k, v in (values or {}).items():
        if isinstance(v, dict):
            v = None if v.get("omitWhenOff") and not on else known.get(str(v.get("$var")))
            if v is None:
                continue
        out[k] = v
    return {field: out} if out else {}


def payload(model: ModelInfo, body: dict[str, Any], c: dict[str, Any]) -> dict[str, Any]:
    lvl, limit = common.level(model, body.get("thinking")), common.max_tokens(model, body)
    out = {"model": model["id"], "messages": messages(model, body, c), "stream": True}
    if c["supportsUsageInStreaming"]:
        out["stream_options"] = {"include_usage": True}
    if c["supportsStore"]:
        out["store"] = False
    mode = c["promptCacheKeyMode"]
    if mode == "enabled" or mode == "auto" and "api.openai.com" in model["baseUrl"]:
        out["prompt_cache_key"] = common.conversation(body)
    out[c["maxTokensField"]] = limit
    if body.get("tools"):
        strict = {"strict": False} if c.get("supportsStrictMode") else {}
        out["tools"] = [{"type": "function", "function": {**t, **strict}} for t in body["tools"]]
        if c["zaiToolStream"]:
            out["tool_stream"] = True
    elif c.get("requiresToolsWithToolHistory") and any(m["role"] == "tool" for m in body["messages"]):
        out["tools"] = []
    if c["cacheControlFormat"] == "anthropic":
        mark(out)
    if c.get("vllmPriority") is not None:
        out["priority"] = c["vllmPriority"]
    out |= thinking(model, c, lvl, limit)
    if c.get("openRouterRouting"):
        out["provider"] = c["openRouterRouting"]
    routing = {k: v for k, v in (c.get("vercelGatewayRouting") or {}).items() if k in ("only", "order") and v}
    if routing:
        out["providerOptions"] = {"gateway": routing}
    return out | common.sampling(model, lvl)


def mark(out: dict[str, Any]) -> None:
    """Anthropic's cache breakpoints: system prompt, last tool, last message with text."""
    point = {"cache_control": {"type": "ephemeral"}}
    if out.get("tools"):
        out["tools"][-1] = {**out["tools"][-1], **point}
    rows = out["messages"]
    first = next((m for m in rows if m["role"] in ("system", "developer")), None)
    last = next((m for m in reversed(rows) if m is not first and m["content"]), None)
    for m in (first, last):
        if m and isinstance(m["content"], str) and m["content"]:
            m["content"] = [{"type": "text", "text": m["content"], **point}]
        elif m and (
            texts := [x for x in m["content"] if x["type"] == "text" and x["text"]]
        ):  # beside a picture
            texts[-1] |= point


# -- reply ----------------------------------------------------------------------------------------------------


async def stream(model: ModelInfo, body: Body, key: str | None, emit: Emit, *, timeout: float) -> dict:
    c = compat(model)
    text, thought, calls, details = [], [], [], []
    seen = {"finish": None, "usage": None, "field": None, "native": None}

    def call(d: dict[str, Any]) -> dict:
        """The tool call a fragment belongs to. Servers may leave out the index or repeat the id."""
        i, id, f = d.get("index"), d.get("id"), d.get("function") or {}
        found = [x for x in calls if (x["index"] == i if i is not None else x["id"] == id if id else True)]
        if found:
            last = found[-1]
            # A piece with a name may begin the next call: if the ids differ or, without other ids or an index, if the last call is complete.
            more = f.get("arguments") or f.get("name") != last["name"]
            other = last["id"] != id if id and last["id"] else False
            if not (
                f.get("name") and (other or (not id or i is None) and more and complete(last["arguments"]))
            ):
                return last
        calls.append({"index": i, "id": id, "name": "", "arguments": ""})
        return calls[-1]

    def handle(event: str, chunk: dict[str, Any]) -> None:
        choice = (chunk.get("choices") or [{}])[0]
        used = chunk.get("usage") or choice.get("usage")  # Moonshot puts it into the choice
        if used:
            seen["usage"] = usage(model, used)
        seen["finish"] = choice.get("finish_reason") or seen["finish"]
        seen["native"] = choice.get("native_finish_reason") or seen["native"]
        delta = choice.get("delta") or {}
        field = next((f for f in FIELDS if delta.get(f)), None)
        if field:
            seen["field"] = field
            thought.append(delta[field])
            emit("reasoning", delta[field])
        for d in delta.get("reasoning_details") or []:
            collect(details, d)
        piece = delta.get("content") or delta.get("refusal")
        if piece:
            text.append(piece)
            emit("text", piece)
        for d in delta.get("tool_calls") or []:
            x, f = call(d), d.get("function") or {}
            x["id"] = x["id"] or d.get("id")
            if f.get("name") and not x["name"]:
                x["name"] = f["name"]
                emit("tool", f["name"])
            if args := f.get("arguments"):
                args = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                x["arguments"] += args
                emit("tool", args)

    own = {"authorization": f"Bearer {key}"} if key else {}
    if c.get("sendSessionAffinityHeaders"):
        names = ["x-client-request-id", "x-session-affinity"]
        own |= common.affinity(body, c, ["session_id", *names], names)
    await common.post(
        model, "/chat/completions", common.headers(model, own), payload(model, body, c), handle, timeout
    )

    word = seen["finish"] or (None if c["supportsFinishReason"] else "stop")
    finish = common.ending(model, word, FINISH, calls)
    if str(seen["native"]).lower() == "malformed_response" and not calls and not "".join(text).strip():
        # OpenRouter calls this accident of Gemini "stop"
        raise common.error(model, "overload", "the reply was empty")
    native: dict[str, Any] = {}
    if details:
        native = {"api": model["api"], "details": details}
    elif seen["field"] not in (None, "reasoning_content") and model["provider"] != "opencode-go":
        native = {"api": model["api"], "field": seen["field"]}
    return {
        "message": common.answer("".join(text), "".join(thought), calls, native),
        "finish": finish,
        "usage": seen["usage"],
    }


def complete(arguments: str) -> bool:
    try:
        return isinstance(json.loads(arguments, strict=False), dict)
    except ValueError:
        return False


def collect(details: list[dict], d: dict[str, Any]) -> None:
    """OpenRouter streams `reasoning_details` in pieces; pieces of one text belong together."""
    last = details[-1] if details else {}
    part = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(d.get("type"))
    same = d.get("index") is None or last.get("index") is None or d["index"] == last["index"]
    if part and last.get("type") == d["type"] and same:
        last[part] = (last.get(part) or "") + (d.get(part) or "")
        for k, v in d.items():
            last[k] = last.get(k) if last.get(k) is not None else v
    elif part or d.get("type") == "reasoning.encrypted":
        details.append(dict(d) | ({part: d.get(part) or ""} if part else {}))


def usage(model: ModelInfo, u: dict[str, Any]) -> Usage:
    fine = u.get("prompt_tokens_details") or {}
    cached = fine.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or u.get("cached_tokens")
    out = common.used(
        u.get("prompt_tokens"), cached, fine.get("cache_write_tokens"), u.get("completion_tokens")
    )
    return out | common.billed(model, u)
