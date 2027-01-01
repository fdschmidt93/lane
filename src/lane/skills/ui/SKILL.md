---
name: ui
description: Change the user's screen: a panel, monitor, list, key, command, colour, or how something is drawn
---

A plugin is a Python file. It is live within a second of being saved and follows every edit; nothing is restarted, and what
it keeps in plain variables stays. Which folder decides where it counts:

- `me.folder / "ui"`: while you are on screen; when the user comes back to you, it begins anew. Start here.
- `.lane/ui`: this project, for every session.
- `~/.config/lane/ui`: everywhere.

# How to go about it

1. For something that watches a command, a service or files, begin with a copy of [monitor.py](monitor.py): it has a line
   below the message box that opens as a list, a command and a message to you, and polls without blocking.
2. Save it: `write(me.folder / "ui/jobs.py", source)`.
3. Look at it: `from lane.api import ui; print(ui.look())` gives the user's screen as text, after your last save. None: you are not on screen.
4. If something fails, the default is used and you are told the line. "not loaded" means that the project is not trusted (the user
   types /trust) or that the sandbox is on: then only `~/.config/lane/ui` counts.

A table, a text or a file that the user comes back to needs no plugin: `show("results.json", "name")` puts it into the pane
and follows the file, `show(rows, "name")` replaces it there. The user can sort, search and copy it.

You need not read lane's source for this. To change something that is there already, copy its function from `ui/defaults.py` or, for
agents and jobs, `ui/agents.py`, for the history `ui/history.py`, in lane's folder: the newest entry for a kind, key, panel, dock or command wins.

# What there is

    from rich.text import Text
    from lane.ui.api import render, fence, panel, dock, key, command, css, on, app

    @render("tool", fold=True)              # a kind of block, "*" for all others
    def tool(b):                            # b is a dict: kind, args, state, output, md, …
        return Text(b["args"].get("code") or b["args"].get("script", "")), Text(b.get("output", ""))   # (title, body), or only a body

    @fence("dot")                           # a finished block of code in this language, in Markdown; "math": a formula that stands alone
    def dot(code):                          # None: as code. app.draw_anew(code) asks again, such as when a picture is ready
        return app.state.get(code)

    @panel("todo", "bottom")                # always there: top, bottom (above the message box) or status
    def todo():                             # None hides it. Without a place it is in the pane, see below
        return app.state.get("todo")        # what you shared: ui.set("todo", …)

    @key("ctrl+t", "run the tests")
    def tests():
        app.send("user", text="run the tests")

    @command("open", "open a file in the editor")
    def open_(args):
        app.editor(args)

    css(".tool { color: $text-muted; }")    # Textual CSS; classes are the kinds, .block, .turn, .folded, ids #log #prompt #status

    @on("session")                          # any message of the client protocol, see docs/internals.md
    def changed(m): ...

    @dock("builds")                         # a line below the message box; ↓ opens its rows
    def builds():                           # None hides it
        rows = [{"id": b, "text": Text(b), "do": "/open " + b, "keys": {"delete": ("stop", "/kill " + b)}} for b in app.state.get("builds") or []]
        return (Text(f"{len(rows)} builds"), rows) if rows else None

A renderer returns text, anything from Rich (Text, Markdown, Syntax, Table, Group…) or a Textual widget; with
`None, None` the block is hidden. A panel does too; make its widget once, keep it in a variable and return the same one each time.

A widget can be composed of others, all of Textual's work: `Horizontal`, `Vertical`, `Grid` for tiles side by side,
`TabbedContent`, `DataTable`, `Tree`, `Sparkline`, `ProgressBar`. The user goes into a panel with ctrl+down and back with escape.
While it is there, the line above the message shows the keys: those of `def hints(self): return [("enter", "open")]` of your widget, and those of a
`@key("w", "wrap long lines", short="wrap")` in the conversation.

    from textual.containers import Horizontal
    from textual.widgets import Sparkline, Static

    class Load(Horizontal):
        DEFAULT_CSS = "Load { height: 4; } Load > * { width: 1fr; }"

        def compose(self):
            yield Sparkline([1, 5, 2], id="cpu")
            yield Static("", id="says")

    load = Load()

    @panel("load", "bottom")
    def show_load():
        return load                         # elsewhere: load.query_one("#cpu").data = [...]

- Drawing functions (render, panel, dock) are never `async` and must be quick: they run whenever something changes, and once a
  second. They show what a variable holds; something else fills it.
- That something is `app.set_interval(5, f)` with `async def f()`, which awaits
  `asyncio.create_subprocess_exec(…)`. It ends when its line or file changes or goes. `app.call(f)` runs it once, now.
- Keys, commands and `@on` functions may be `async`, too. What blocks for 8 seconds has the interface started again without
  your plugin, until its file changes.
- `@panel("name")` puts it into the pane: listed below the message box, and when the user opens it in the place of the conversation, so there is room for much.
  What should always be in sight is a panel at the `bottom` or a dock, in few lines: `Text(…, no_wrap=True, overflow="ellipsis")`.
- `app.notify(text, title="", severity="information", timeout=5)` tells the user; severity is information, warning or error.
- `app.wake(text)` tells the agent on screen and starts its turn: only for what it should act on, and once.

`app` has: `state` (values of the agent on screen), `session` (status, model, usage…), `sessions`, `blocks`,
`send(op, …)`, `await ask(op, …)`, `submit(text)`, `write(agent, text)`, `question(agent)`, `answer(question, text)`,
`run_command("/…")`, `notify(text)`, `wake(text)`, `show(renderable, title)`,
`await pick(title, [(value, label)])`, `await prompt(title)`, `go(±1)`, `go_message(±1)`, `fold()`, `fold_all()`,
`fold_kind(kind)`, `await visit(block)`, `editor(*args)`, `call(function)`.

For a screen with a list, as `/settings` and `/mcp` are, make a class from `Rows` in `lane.ui.settings`: it has the rows, the narrowing and
the line about the chosen row, and opens options or a field in place. `app.push_screen(Yours())` shows it.

Plugins run with the user's rights in lane's own Python, which has Rich and Textual, but not the packages of the project. A file
whose name begins with `_` is not a plugin; the others in its folder can import it: `from _colours import GREEN`. No two of these
folders may have one of the same name.
