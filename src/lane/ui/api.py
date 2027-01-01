"""What interface plugins use: `from lane.ui.api import render, key, panel, command, css, on, app`. See lane/skills/ui/SKILL.md."""

from __future__ import annotations

import inspect
import os
import re
import sys
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any

from lane.core.live import Live, Registry
from lane.core.packages import command_name

if TYPE_CHECKING:
    import rich.text
    import textual.timer
    import textual.worker

    from .app import LaneApp

live = Live()
live.add_root(
    os.path.dirname(__file__)
)  # all that is imported from here on follows its file, also what app.py uses
renderers, fences, keys, panels, docks, commands, styles, watchers, timers = (
    Registry(live) for _ in range(9)
)

NAMES = {
    "esc": "escape",
    "return": "enter",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "del": "delete",
}  # of keys, as others call them


class _App:
    """The running interface; usable inside any plugin function."""

    now: LaneApp | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(_App.now, name)

    def __setattr__(self, name: str, value: object) -> None:
        setattr(_App.now, name, value)

    def set_interval(self, seconds: float, do: Callable[[], object], **options: Any) -> textual.timer.Timer:
        """Run `do` again and again. The timer ends when the plugin that starts it, or this line of it, changes or goes."""

        def run() -> Coroutine[None, None, None] | None:
            out = _App.now.safely(do, what="timer")
            return _App.now._await(out, "timer") if inspect.isawaitable(out) else None

        timer = _App.now.set_interval(seconds, run, **options)
        if live.current[0]:
            timers.add({"do": do, "close": timer.stop})
        return timer

    def call(self, do: Callable[..., object], *args: object, **options: Any) -> textual.worker.Worker | None:
        """Run `do` once, now. What a plugin starts while it loads ends as its timers do."""
        run = _App.now.call(do, *args, **options)
        if run and live.current[0]:
            timers.add({"do": do, "close": run.cancel})
        return run


app = _App()


def _put(registry: Registry, same: tuple[str, ...], **item: Any) -> Callable:
    """The newest entry wins, but none of a package over yours; an entry of the same file with the same name is replaced."""
    mine = live.current and live.current[0]
    if any(registry is r for r in (renderers, fences, panels, docks)) and inspect.iscoroutinefunction(
        item["do"]
    ):
        raise TypeError(
            f"{item['do'].__name__}() draws, so it cannot be async; app.set_interval(5, f) runs a function that is"
        )
    registry.drop(lambda x: x["src"] and x["src"][0] == mine and all(x[k] == item[k] for k in same))
    registry.add(item)
    return item["do"]


def render(kind: str, fold: bool | None = None) -> Callable[[Callable], Callable]:
    """@render("tool") def f(b): return a renderable, (title, body) or (title, body, fold). fold=True starts folded. "*" matches every kind."""
    return lambda fn: _put(renderers, ("kind",), kind=kind, fold=fold, do=fn)


def fence(lang: str) -> Callable[[Callable], Callable]:
    """@fence("mermaid") def f(code): what Markdown shows in place of a finished block of code in this language, from Rich; None: the code. A formula that stands
    alone is one in "math". What the user copies of it is the text as it was written. app.draw_anew(code) draws it once more, when there is more to show."""
    return lambda fn: _put(fences, ("lang",), lang=lang, do=fn)


def key(
    name: str, help: str = "", typing: bool = False, short: Callable[[], str] | str = ""
) -> Callable[[Callable], Callable]:
    """@key("ctrl+t", "what it does") def f(): … typing=True: also while the cursor is in the prompt (default for ctrl/alt/F keys). short: a word
    or two for the line above the message box, which shows the keys while you are in the conversation; or a function that returns it."""
    from textual._keyboard_protocol import FUNCTIONAL_KEYS
    from textual.keys import Keys, _character_to_key

    name, usual = name if len(name) == 1 else name.lower(), {k.value for k in Keys}
    *held, last = re.split(r"\+(?=.)", name)
    known = (
        {x.split("+")[-1] for x in usual}
        | {*FUNCTIONAL_KEYS.values()}
        | {_character_to_key(chr(c)) for c in range(33, 592)}
    )
    if (
        len(last) != 1
        and NAMES.get(last, last) not in known
        or not {*held} <= {"ctrl", "alt", "shift", "super", "hyper", "meta"}
    ):
        raise ValueError(
            f"there is no key {name!r}; names are such as ctrl+k, alt+left, shift+tab, f5, pageup and ?"
        )
    if name not in usual:  # there "?" is question_mark, but ctrl+@ is ctrl+@
        name = "+".join([*sorted(held), _character_to_key(last) if len(last) == 1 else NAMES.get(last, last)])
    if _App.now and any(b.priority for b in _App.now._bindings.key_to_bindings.get(name, ())):
        raise ValueError(f"lane itself has the key {name}; take another one")
    typing = typing or name.startswith(
        ("ctrl+", "alt+", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9")
    )
    return lambda fn: _put(
        keys, ("key",), key=name, help=help or (fn.__doc__ or "").strip(), typing=typing, short=short, do=fn
    )


def panel(name: str, where: str = "pane") -> Callable[[Callable], Callable]:
    """@panel("name", "pane" | "top" | "bottom" | "status") def f(): return a renderable, or None to hide it."""
    where = "pane" if where == "right" else where  # as it was called when the pane was a column
    if where not in ("pane", "top", "bottom", "status"):
        raise ValueError(f"there is no place {where!r} for a panel; there are pane, top, bottom and status")
    return lambda fn: _put(panels, ("name",), name=name, where=where, do=fn)


def dock(name: str) -> Callable[[Callable], Callable]:
    """@dock("name") def f(): return (line, rows), or None to hide it. The line stands below the message box; the rows open when you go there.
    With a third text, (line, rows, more), that stands beside the name above the rows; without a line, None, there are only the rows.

    A row is {"id", "text": Text, "do": "/command" or a function, "keys": {"delete": ("stop", "/command" or a function)}}. If you like also
    "here" or "first": True, it is selected when the list opens ("first" wins); "stay": True, the list stays open after Enter;
    "more": a function that returns up to three lines about the row, shown while it is selected; "paste": a function that gets what is pasted then.
    """
    if not (isinstance(name, str) and name.isprintable()):
        raise ValueError(f"the name of a dock is one line of text, not {name!r}")
    return lambda fn: _put(docks, ("name",), name=name, do=fn)


def command(
    name: str, help: str = "", words: Callable[[list[str]], Mapping[str, str]] | None = None
) -> Callable[[Callable], Callable]:
    """@command("name", "what it does") def f(args): … for /name args. May be async. What Tab offers after the name: words(those that are there
    already) gives {word: what it is}; without `words` it is files."""
    command_name(name, {"skill"})  # the others of the interface can be replaced
    return lambda fn: _put(
        commands,
        ("name",),
        name=name,
        help=help or (fn.__doc__ or "").strip().split("\n")[0],
        do=fn,
        words=words,
    )


def on(op: str) -> Callable[[Callable], Callable]:
    """@on("notify") def f(m): … for any message of the client protocol, such as block, session, notify, ui.set."""
    return lambda fn: _put(
        watchers,
        ("op", "name"),
        op=op,
        name=fn.__qualname__ if "<lambda>" not in fn.__qualname__ else repr(fn),  # ty: ignore[missing-attribute]
        do=fn,
    )


def css(text: str) -> None:
    """Add Textual CSS. The same call edited later replaces it."""
    caller = sys._getframe(1)
    styles.add({"css": text, "at": (caller.f_code.co_filename, caller.f_lineno)})


def link(text: rich.text.Text, line: str) -> rich.text.Text:
    """Text that runs an interface command when it is clicked: link(Text("open"), "/agents review")."""
    from rich.style import Style
    from rich.text import Text

    out = text.copy() if isinstance(text, Text) else Text(str(text))
    out.stylize(Style(meta={"@click": f"app.command({line!r})"}))
    return out
