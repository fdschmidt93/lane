"""Model providers: which models there are (Registry) and how to talk to them (stream).

    models = Registry(user_dir, project_dir, trusted=False)
    model = models.find("zai/glm-5.4")
    reply = await stream(model, {"messages": [...], "tools": [...], "thinking": "high"}, models.key(model), emit)

A provider plugin is a Python file in <user_dir>/providers/. It finds two functions ready to call:

    register("my-api", stream)                a new API; stream as in docs/internals.md
    register_provider("acme", {...})          the same fields as in pi's registerProvider and models.json;
                                              "stream" (pi: streamSimple) registers a function for its "api"
"""

from __future__ import annotations

import asyncio
import traceback

from lane.core.wire import ModelInfo

from . import anthropic_messages, google_generative_ai, openai_completions, openai_responses
from .common import (
    APIS,
    REFUSED,
    Body,
    Emit,
    ProviderError,
    about_marks,
    answer,
    changes,
    conversation,
    cost,
    effort,
    hide,
    level,
    levels,
    marks,
    name,
    register,
)
from .registry import Model, Registry, no_provider, ready, remove_key, store_key

__all__ = [
    "APIS",
    "Model",
    "ProviderError",
    "Registry",
    "cost",
    "level",
    "levels",
    "no_provider",
    "register",
    "remove_key",
    "rereads",
    "store_key",
    "stream",
]

OWN = {
    "openai-completions": openai_completions,
    "openai-responses": openai_responses,
    "anthropic-messages": anthropic_messages,
    "google-generative-ai": google_generative_ai,
}
for _api, _module in OWN.items():
    register(_api, _module.stream)


def rereads(model: ModelInfo, old: str, new: str) -> bool:
    """Whether the provider reads the whole conversation again after this change of level: most models have the level at
    the start of the prompt, so that its cache does not fit any more. Two levels with the same request cost nothing."""
    if marks(model) and "off" not in (old, new):
        return False
    return _sent(model, old) != _sent(model, new)


def _sent(model: ModelInfo, lvl: str) -> object:
    body = {"messages": [{"role": "user", "content": "x"}], "thinking": lvl}
    own = OWN.get(model.get("api"))  # of a plugin's API only the words are known
    return own.payload(model, body, own.compat(model)) if own else effort(model, lvl)


async def stream(model: ModelInfo, body: Body, key: str | None, emit: Emit, *, timeout: float = 300) -> dict:
    """One model reply. emit("text" | "reasoning" | "tool", piece) is called as it arrives; `timeout` is the longest
    time in seconds without a piece, whatever else the server sends. Returns {"message", "finish", "usage"} or raises ProviderError; see docs/internals.md."""
    secrets, own, came = [key], [], []
    plain = {**body, "messages": [{k: v for k, v in m.items() if k != "thinking"} for m in body["messages"]]}

    def out(kind: str, text: str) -> None:
        if not isinstance(text, str):
            raise TypeError(f"{kind} is not a text")
        came.append(kind)
        if text:
            quiet.reschedule(asyncio.get_running_loop().time() + timeout)
        try:
            emit(kind, text)
        except Exception as e:
            own.append(e)  # the caller's mistake, not one of the provider
            raise

    quiet = asyncio.timeout(timeout)
    try:
        async with quiet:
            request = await asyncio.to_thread(ready, model, key)  # header values may come from a command
            if model["provider"].startswith("opencode"):
                request["headers"].setdefault("x-opencode-session", conversation(body))
            secrets = request["secrets"]
            marked = bool(changes(model, body)[1])
            try:
                reply = await APIS[model["api"]](
                    request, body if marked else plain, key, out, timeout=timeout
                )
            except ProviderError as e:
                if not marked or came or not about_marks(e):
                    raise
                reply = await APIS[model["api"]](request, plain, key, out, timeout=timeout)
                REFUSED.add(name(model))  # it was the marks: do without them from now on
        m, given = reply["message"], reply.get("usage")
        usage = {k: (given or {}).get(k) or 0 for k in ("input", "cached", "written", "output")}
        dollars = (given or {}).get("cost")
        return {
            "message": answer(
                m.get("content"), m.get("reasoning_content"), m.get("tool_calls"), m.get("native")
            )
            | {"model": name(model)},
            "finish": reply.get("finish") or "stop",
            "usage": {
                **usage,
                "cost": cost(model, None if given is None else usage) if dollars is None else dollars,
            },
        }
    except Exception as e:
        if own:
            raise own[0] from None
        if quiet.expired():
            what = f"{model['provider']} sent nothing for {timeout:g} seconds."
            raise ProviderError(what, kind="network", advice="Try again.") from None
        if isinstance(e, ProviderError):
            raise ProviderError(hide(e.what, secrets), e.retry, e.after, e.kind, e.advice) from None
        at = traceback.extract_tb(e.__traceback__)[-1]  # a provider plugin, most likely
        raise ProviderError(
            hide(
                f"The code for {name(model)} failed with {type(e).__name__}: {e} ({at.filename}, line {at.lineno}).",
                secrets,
            )
        ) from None
