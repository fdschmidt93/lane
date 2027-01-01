"""Functions of the program this agent is embedded in (lane/embed.py). They look like any other function here; a call goes
through the supervisor to that program and comes back with a plain JSON value or an exception."""

import builtins
import inspect
import json
from collections.abc import Callable, Iterable
from typing import Any

from . import state

functions: dict[str, Callable[..., Any]] = {}
told = ""  # instructions of that program


class Shown:
    """An annotation or default value of the other side, of which only the text is known here."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return self.text


def load(specs: Iterable[dict[str, Any]], instructions: str | None = None) -> dict[str, Callable[..., Any]]:
    """Make the functions described by {"name", "doc", "params": [{"name", "kind", "type"?, "default"?}], "returns"?}."""
    global told
    told = instructions or ""
    functions.clear()
    functions.update({s["name"]: _function(s) for s in specs})
    return functions


def _function(spec: dict[str, Any]) -> Callable[..., Any]:
    empty = inspect.Parameter.empty
    text = lambda d, k: Shown(d[k]) if d.get(k) is not None else empty
    signature = inspect.Signature(
        [
            inspect.Parameter(
                p["name"],
                getattr(inspect.Parameter, p["kind"]),
                default=text(p, "default"),
                annotation=text(p, "type"),
            )
            for p in spec["params"]
        ],
        return_annotation=text(spec, "returns"),
    )

    def call(*args: Any, **kwargs: Any) -> Any:
        signature.bind(*args, **kwargs)  # a wrong call fails here, with Python's own message
        try:
            json.dumps([args, kwargs])
        except (TypeError, ValueError) as e:
            raise TypeError(f"{spec['name']} takes plain JSON values: {e}") from None
        r = state.call("host", tool=spec["name"], args=args, kwargs=kwargs, _timeout=None)
        if not r.get("raised"):
            return r.get("value")
        kind, message = r["raised"]
        error = getattr(builtins, kind, None)
        if (
            isinstance(error, type)
            and issubclass(error, Exception)
            and not issubclass(error, UnicodeError)
            and kind != "ExceptionGroup"
        ):
            raise error(message)
        raise RuntimeError(f"{kind}: {message}")

    call.__name__ = call.__qualname__ = spec["name"]
    call.__signature__, call.__doc__ = signature, spec.get("doc") or ""  # ty: ignore[missing-attribute]
    return call


def about() -> str:
    """What the system prompt says about them."""
    out = ""
    if functions:
        rows = [
            f"  {n}{f.__signature__}"  # ty: ignore[missing-attribute]
            + (f"  # {f.__doc__.strip().splitlines()[0]}" if f.__doc__.strip() else "")
            for n, f in functions.items()
        ]
        out += (
            "\nFunctions of the program you work for, ready to call in python like the others (f? shows help)\n"
            + "\n".join(rows)
            + "\n"
        )
    return out + (f"\n{told.strip()}\n" if told.strip() else "")
