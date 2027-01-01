# Working on lane

README.md says what lane does, docs/internals.md how it is put together and what the protocol is. The first line of each module says what it is for:
`head -qn1 src/lane/*/*.py`. `core/` is fixed while lane runs, `live/` is what an agent can change in its session, `ui/` the terminal interface.

    uv sync
    uv run ruff check --fix . && uv run ruff format .        # before you are done
    uv run tools/check.py                                  # ruff, ty and all tests, 5 to 10 minutes
    uv run tools/check.py tests/test_loop.py -k timer      # some of them; what you changed first
    uv run tools/check.py run SCRIPT.py                    # a script of yours that runs lane's code

Run lane's code only like this: there it has no network and an empty home, so nothing reaches the settings, keys and conversations of the user.

- No test calls a model. `tests/conftest.py` has a session on its own (`lane`), whose model says what the test wrote; `tests/test_supervisor.py` a supervisor with
  sessions (`start`), `tests/test_review_ui.py` the interface with agents that are made up (`ui`). New tests take these.
- A test says what somebody would notice, not how a text is worded.
- For a fault that was found, extend the test that should have seen it, before you write a new one. It waits for what it needs, never for a time.
- `lane.fake` is a made-up model for tests, the desk and plugins: it says what a script or the message tells it, also errors and broken connections.
- To see and use the interface: `tools/desk/desk.py`, real kitty windows on a display that nobody sees, with a made-up model. `tools/desk/crowd.py 300`
  shows hundreds of made-up agents; `tools/desk/tracker.py` is a made-up MCP server with a sign-in. `tools/desk/film.py` records the GIFs of the
  README anew, when what they show has changed.
- In real terminals: `tools/ways.py` does the same things in kitty, tmux and herdr, also over ssh, and prints a table. For changes to keys, clipboard, colours,
  pictures, notifications and to how lane starts and ends; `-k copy` or `ssh-herdr` for a part. `tools/ways.py get` fetches the programs once.
- How well models do with lane: `lane bench`, see docs/bench.md. That costs money: ask first.

What lane is meant to be:

- Small. One way to do a thing, few settings, no limits that nobody asked for, nothing that guesses what the agent or the user might have meant.
- What an agent reads costs tokens in each session: `live/prompt.py`, the docstrings of `live/kit.py`, errors and hints. Each rule is in one place, and what a
  model knows already is in none. Examples have type hints and short docstrings.
- Each function has type hints, and data that goes around has a name (`core/wire.py`). `ruff` and `ty` check it on each push. What is imported only for a hint is under
  `TYPE_CHECKING`; `# ty: ignore[rule]` only where types cannot say it.
- What an agent or a user can do is ordinary Python that they can replace: a hook, a plugin, a copy of a module, before a new option.
- Sessions run on the project's Python: `core/` as far as sessions import it, and `live/`, work on 3.10 and need only IPython.
- docs/settings.md comes from `tools/make_settings.py`, the catalog of models from `tools/make_catalog.py`.
