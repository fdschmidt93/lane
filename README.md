# lane

A small agent harness that its agents can change while it runs.

Every agent lives in its own IPython session and has one tool: a cell in it. Its functions, hooks, timers, monitors, prompts, compaction and the interface are
ordinary Python that it can redefine from a cell or by editing a file. The change is live at once, keeps data, and stays
in that session. A small fixed supervisor keeps what an agent must not break: the stop button, your
keys, the spending cap, the log.

lane runs on Linux and macOS. With [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`):

    uv tool install git+https://github.com/fdschmidt93/lane      # later: uv tool upgrade lane
    lane                       # in your project; then /login and /model
    lane "fix the failing test"  # a new conversation, also beside one that runs
    lane @main "also the docs" # write to an agent that runs, without opening anything
    lane -c                    # go on with the conversations that were open last
    lane -r                    # choose one from the history
    lane ls, lane stop
    lane models gpt            # models with this in their name; without a word, those you have a key for

New here? Start lane in a project of yours and type `/skill guide`: the agent shows you around, and how to get the most out of it ([what it goes by](src/lane/skills/guide/SKILL.md)).

`/quit`, or `Ctrl+C` or `Ctrl+D` twice, ends the conversations of this window with their agents and jobs, except those that another window has open. `lane -c` goes on with
them, and says what was cut off. `/detach` leaves everything running, and so does a closed terminal or a lost connection: `lane` returns to it. `lane stop` ends everything in the project. Without a model you can still work by hand: `!command` runs in the agent's shell,
`>code` in its interpreter; `> ` with a space begins a quote.

Two windows can show the same agent: they share all but what you are typing, and `↑` takes back only what this window has sent.
A project has one lane, which each terminal in it joins: a project is a git repository, else the folder where lane was started, with all folders below it.

## All projects in one window

`lanes` lists the lanes that run on this computer, with what they do and who asks you something; it shows nothing else until you type. Type to search
all folders below your home, too, by parts of the path: `do pap` finds `~/docs/papers`, and what fits the last part in the folder's own name comes first; `Enter` opens `lane` there. `!` is your own shell in the same window: go where you like, and `lane` opens there. `←` in the empty message box of a conversation of yours comes back to the list, and the lane
goes on meanwhile; you are there again at once. Lanes that you start elsewhere are in the list, too, and none depends on it. `Delete` twice stops the chosen one, as `lane stop` does; the
first says what runs there. `Ctrl+C` closes the list and nothing else: all lanes go on. A lane keeps running, also without a window, until you end it with `/quit`, `lane stop` or here.

## Without the interface

    lane run "which tests are slow, and why?"          # prints the answer and ends
    git diff | lane run "review this" > review.md      # stdin is material for the task
    lane run -c "now fix the first problem"            # continues the last run
    lane run --schema s.json --timeout 10m --cap 1 "…" # JSON that fits the schema

Many at once, for a batch or a benchmark, are much lighter from one Python program than with a `lane run` for each:
[docs/embedding.md](docs/embedding.md#many-at-once).

    lane serve                                         # chats over HTTP, with a page to try them

In a terminal you see each step on stderr; `-v` shows them elsewhere too, `--json` gives them to programs. What lane itself has to say, such as that
the provider makes it wait, is always there. Exit codes: 1 failed, 2 wrong use, 3 no model or key, 4 cap or timeout. `lane --help` shows all options.

To build agents into a Python program, a web page or GitHub: [docs/embedding.md](docs/embedding.md).

## Keys

`Enter` sends, `Ctrl+J` starts a new line, `Esc` stops the agent; what it has started goes on, and wakes it when it ends. While the agent works, it reads your
message with its next step. Press `Enter` again and it reads it now: it stops thinking, and what runs goes on in the background. With `Alt+Enter`
it waits until the agent has finished, also a command. The agent then reads all messages up to the next command together. They stand below the conversation until then, and `↑` takes back the last of them, up to a command, or that command.
`/pause` holds all of it back until you write again, and so does the end of lane: `lane -c` still has your messages, but no command. Then what you sent with `Enter` is read first,
in its order, and what you queued when that turn has ended. `Ctrl+Y` brings back what `Ctrl+U`,
`Ctrl+W` or `Ctrl+K` deleted, `↑` what `Ctrl+C` cleared. When you leave, what you have written and not sent is printed in the terminal.

`Tab` goes from the empty message box into the conversation, from there into the pane beside it, and back to the message box. In the conversation:
`↑` `↓` go from block to block, `Shift+↑` `Shift+↓` from message to message, yours and the last answer to each; `Shift+↑` also goes there from the first line
of the message box. `Enter` opens a block, `Z` shows only the messages, the answers and what went wrong, `y` copies, `q` quotes, `Esc` returns to the message box and leaves the conversation where you read it, `Ctrl+End` goes to its end.
`Ctrl+X` copies what you are in: a block, the last answer of an agent in the list, the output of a job, a table.
`Alt+T` changes how much the model thinks, `Ctrl+P` takes the next model; `/thinking high!` and `/model NAME!` also make it the default, and `/theme NAME!` keeps the colours. The theme `terminal` goes along when your terminal turns light or dark; every other one brings its own text and background.
`Ctrl+O` opens the last tool call, then all, then none, `Ctrl+T` does so with the thinking. `Ctrl+B` sends a running call to the
background, `Ctrl+G` opens the prompt in your editor. `↓` goes to the agents and jobs below the message, always to the agent
you are in, whose tokens stand there, `Ctrl+↓` into a pane from everywhere. The line above the message shows the keys of where you are; `?` or `/help` has all, also those of plugins, and typing searches them.

`Ctrl+R` (or `/history`) opens the history with your last message chosen: `Ctrl+R` again goes to the one
before, or, when you search, to the next match, as in a shell. `Ctrl+↑` and `Ctrl+↓` step through your messages, `↑` `↓` `PgUp` `PgDn` through all, and typing searches them, also with letters left out. `Shift+↑` and `Shift+↓` scroll the
message beside the list. `Enter` takes the message into the one you are writing, an answer as a quote, and you stay where you were. `Ctrl+G` goes there. `Ctrl+B` rewinds to there, and asks first: the conversation goes on before a message of yours, which comes
back into the message box, or after an answer. What came later is cut from the conversation, but stays in the history; files, variables, the pane, jobs, agents and what they ask you stay as they are. `Ctrl+F` forks:
another agent goes on from there, with the files, variables and pane as they are now, and this one stays as it is.
`Tab` shows all conversations of the project, also those that are not open, whose names are dim: one row for each until you search, and `Enter` opens it. `lane -r` starts with this list.

While you look at another window, or have none open, a notification of your desktop says when the agent has finished, failed or asks something. Over ssh your
terminal has to show it (kitty, foot, iTerm2, Ghostty and WezTerm do), and tmux needs `set -g focus-events on` and `set -g allow-passthrough on`; for `Shift+Enter` in tmux also
`set -g extended-keys always` and `set -g extended-keys-format csi-u`, and in kitty.conf `map shift+enter send_text all \x1b[13;2u`; `Ctrl+J` begins a new line everywhere. In herdr
over ssh notifications need `delivery = "terminal"` under `[ui.toast]` in its settings. `Ctrl+B` is the first key of tmux and herdr themselves: press it twice there. Over ssh `Ctrl+V` pastes what you last copied in lane, and the key of your
terminal, such as `Ctrl+Shift+V`, what is in your clipboard.

`/btw question` asks something on the side: another agent, `btw`, knows this conversation and answers, while the one here goes on with its work.
The answer shows in the line of agents; `/agents btw` opens it, to ask on or to work there as in any conversation, and `/close btw` ends it.
It has what was said, not the variables; `Ctrl+F` in the history takes these along.

`/` lists the commands and skills as you type: `Tab` completes one, `Enter` runs it. `@` searches files the same way, by any
letters of their path (`@uiapp` finds `ui/app.py`): a bare `@` lists the last changed first, with letters the best and shortest
match comes first. What git ignores is left out, unless you go into its folder, as with `@results/`. `Tab` puts the path into
your message, relative to the project, and `Shift+Tab` the absolute one. The `@` goes away, so the agent gets exactly what
you see, and nothing is read for it. `@~/`, `@../` and `@/` search elsewhere, and `Tab` on a folder goes into it. In a `!` line, paths begin where the agent's shell is. An `@` inside
a word, as in an address, opens nothing, and `Esc` keeps what you typed. Without an `@`, `Tab` completes a path anywhere in a
message.

## Tables and the pane

`/show` lists your tables and logs as you type, the last changed first, also those that git ignores; `Tab` completes one and `Enter` shows it. `/show results.json` puts a file into the pane beside the conversation, where it follows the file: JSON, JSONL, CSV, TSV and, if the
project has pandas or polars, Parquet as tables, others as text; so does `gs://…` for a file as it is now, with your `gcloud`. Agents do the same with `show("results.json", "results")`, and
with values: `show(rows, "jobs")` for a DataFrame or a list of dicts, where the same name replaces it. Without a name it goes into the
conversation. `>df` shows you a variable, and `display(df, display_id="results")` works as in a notebook.

`Ctrl+↓` goes into the pane and back, `Tab` to the next tile, and after the last one to the message box. In a table letters search, `←` `→` choose a column, `Shift+↑`
`Shift+↓` sort by it, `Enter` makes it large and shows all of a row, where `PgDn` reads on in a long one, `Ctrl+X` copies what you see as
CSV, `Delete` closes the tile until the agent shows it again or you type its `/show`. When you come back to a conversation, its pane is as you left it. What you send makes a large one small again. `Enter` on a table in the conversation opens it in the same way. Of long tables you see the
first 10,000 rows and 200 columns, and the agent that shows one reads the first 50 rows.

`show("runs.jsonl", "loss", y="loss", by="run")` draws curves that follow the file, and agents know charts of any kind, web pages, HTML and SVG as well (`/skill visuals`). In kitty and Ghostty lane draws
them as pictures with [tgk](https://github.com/terminal-graphics/tgk), a browser in the terminal: it asks once whether to download it, 87 MB for this version of lane, and `/tgk` asks again. Elsewhere, and without it, curves are
drawn with characters. Point at a chart for its values; click it, then the wheel or `+` `-` zoom, dragging or `←` `→` move, `0` shows all, `Enter` makes it large, `Y` copies the picture, `y` the numbers and `q` quotes them in your message. The agent can
look at what you see, zoomed as you have it. A page from the web sees none of your files, and one from a file of the project has no network.

## Agents

The line below the message box says which agents need you, have news or work. `↓` opens it as a list: `Enter` goes to an agent,
`←` in an empty message comes back, `@` writes to it, `Delete` stops it, and a digit answers its question. `?` has all keys. One press ends one agent: if more would end, with `Delete`, `/stop` or `/close`, the first press says which, and a second one within 3 seconds does it.
An agent on screen is a conversation like your own. `/pause` holds one back altogether, until you write to it, and `Enter` once more also those below it.

Agents with the same tag, `agent("…", tags="review")`, share one line, `#review  2 working, 5 done`, with rows for those that work or need
you; `Enter` shows them all. While more than 12 of them work, only those that need you have a row: they ask, are paused, or have failed and you have not seen it yet.
`Tab` goes from one agent that needs you to the next, in all teams.

What runs in the background stands in the same place, with the last line that each job has printed: `Enter` opens its output beside the conversation, where
it follows, `Delete` stops it. A job that has ended stays with how it ended until you write again. What still runs in agents below the one on screen is listed, too.

At the beginning of a message `@tests use python 3.12` writes to an agent from anywhere, `@tests @docs …` to several, and in the conversation you are in `@all …` to
all that have not finished and `@#review …` to those of them with the tag `review`. `@` completes their names there, too. If the provider was away and a whole team has failed, `@all go on` lets each go on where it was.
`/name docs` gives the agent on screen another name, `/name tests docs` another one, and all go on under it; what you write to the old name still arrives.
From a shell, `lane @tests use python 3.12` does the same, and `git diff | lane @tests review this` sends the diff along. `/new [name]` opens another conversation of your own beside this one, `/close` ends it and its agents and goes back to the one it came from, and the history (`Ctrl+R`, `Tab`) opens it
again; `Ctrl+PgUp` and `Ctrl+PgDn` go from one to the next. One that was closed in another window or by its script stays on your screen until you go elsewhere. `/agents`, `/pause`, `/restart` and `/stop` take the same names and tags; with `/pause` and `/restart`
`all` is also the agent you talk to. What you stop yourself does not wake the agent you talk to: it reads of it with its next turn. One that works for another agent hears of it at once. An agent that asks stands first in the line. Inside it the
question is above the message box: write a number or your own answer. `Esc` stops the agent, and its question goes with that; if it only asks in the background, `Esc` declines this one question. `/answer` shows all of a long one, and sends as an answer what begins with `!`, `>` or `/`.

## Models

About 1300 models of 35 providers are known. Keys come from `/login`, `models.json` or the usual environment variables;
agents do not get them, but without a sandbox one that looks for them can find them. A subscription, such as that of ChatGPT or Claude, cannot be used. Own servers and overrides go in
`~/.config/lane/models.json`, which has pi's format and counts as soon as it is saved. A vLLM, Ollama or LM Studio server on this computer is
found by itself; elsewhere its address is enough: `{"providers": {"vm": {"baseUrl": "http://HOST:8000/v1", "apiKey": "none"}}}`.
APIs: OpenAI chat completions and responses, Anthropic messages, Google generative AI; others through a small plugin.

`--cap 5` or `/cap 5` holds back model calls that could take this run over $5, with all `lane run` in the project that use it. Your agents wait and go on as soon as you raise it;
a script or an editor gets an error.

## Your project's Python

If the project has a `.venv`, sessions run on it through `uv run --no-sync` with IPython added on the side, so nothing in
the project changes and your packages are importable. That needs `uv` in PATH, and Python 3.10 or newer in the project. Without one, a plain environment is used.

## What an agent can do in a cell

    edit("src/a.py", "retries = 3", "retries = 5")            # exact text; `write` writes a file or one part of it
    fleet = [agent(f"review {f}") for f in files]             # all start at once and report back
    [f for f in bash("git ls-files").lines if "test" in f]    # waits; the output is an ordinary str
    bg(bash, "npm run dev", name="dev").on_line("ERROR", wake)      # beside it; wakes the agent when it happens
    loop.timer(600, lambda: wake("Is the deploy through?"))   # wakes it in ten minutes
    print(me), me.messages, loop.log                          # how it stands, what was said, what happened

These functions are in a file of the session, `.lane/s/<agent>/kit.py`, which the agent has read and may change. A Python file
in its `lib/`, in `.lane/lib/` for all sessions of the project, or in `~/.config/lane/lib/` for all projects, is a library; it counts as
soon as it is saved. So does a hook in `.lane/s/<agent>/plugins/` for this agent alone, or in `.lane/plugins/` for all:

    from lane.api import Block, hook

    @hook("shell")
    def guard(script):
        if "git push" in script: raise Block("ask first")

A command of your own is made the same way. Saved as `~/.config/lane/plugins/review.py`, this adds `/review` to all your sessions:

    from lane.api import command, wake

    @command("review")
    def review(args):
        "review what has changed: /review [what to mind]"
        wake(f"Review `git diff`. {args}")              # begins a turn with it; a returned text is only shown to you


## Extending

- Instructions: `AGENTS.md`, or `CLAUDE.md` where there is none, in `~/.config/lane/` and in each folder from the top of the repository down to where you started lane. Those of folders below, of other programs (`~/.claude`, `~/.codex`) and files that they name with `@` are not read
- Session plugins (tools, hooks, commands): `~/.config/lane/plugins/*.py`, `.lane/plugins/*.py`, `.lane/s/<agent>/plugins/*.py`
- Skills: `.agents/skills/NAME/SKILL.md`, here or in your home folder. `/skill NAME words` sends its text with your words (`Tab` completes the name), with the signatures of its own library if it has a folder `lib/`; `/skill words` the list of all, from which the agent reads what it needs; `/skill` shows it to you. Agents do not hear of skills otherwise
- `/skill compose your task`: for longer work; the agent builds small functions and uses them again, and tests and long jobs run in the background ([the skill](src/lane/skills/compose/SKILL.md)).
- `/skill delegate your task`: agents build, others check, and only what stands comes back; also a survey of a whole project, area by area ([the skill](src/lane/skills/delegate/SKILL.md)).
- `/skill report what went wrong`: when lane itself fails, the agent finds the cause in `.lane/s/lane.log`, where versions and tracebacks are, and drafts an issue; nothing is sent before you have read it ([the skill](src/lane/skills/report/SKILL.md)).
- Long conversations: the agent notes down goal, decisions, open work and a map of the places that matter; that and a digest of what was said take the place of the old part. `/compact` does it now, `/compact words` says what to mind; if the notes fail, nothing is changed. Only a conversation that the model no longer takes is shortened without them, if the model you had before cannot write them either. `me.history` keeps everything. The hooks `compact.ask` and `compact.notes` change what it asks itself and what is always put in
- Interface plugins (rendering, keys, panels, colours): `ui/` beside those, `/skill ui a monitor for my kubectl jobs` has the agent write one, [the skill](src/lane/skills/ui/SKILL.md) says how
- To try a plugin without a real model: `lane.fake` has one that says and does what you tell it, in a script or in the message itself.
- Plugins, skills and libraries of others: `lane add github.com/someone/lane-kubectl` gets it and says what it brings; the same again updates it, `lane add ./folder` uses a folder where it is, `lane remove NAME`. Such a repository has some of the folders `plugins/`, `ui/`, `providers/`, `skills/` and `lib/`
- Coming from pi: [docs/from-pi.md](docs/from-pi.md); ported examples are in `examples/`; libraries for inference, evals and a cluster in [examples/ml](examples/ml/README.md)
- MCP: `lane mcp add NAME -- command` or `--url URL`, then `lane mcp list`; `/mcp` in lane shows them, signs in and turns them on and off; agents call `mcp.name.tool(…)`. See [docs/mcp.md](docs/mcp.md)
- ACP: `lane acp` for editors
- How well a model does with lane: `lane bench` runs cases, and tasks in repositories with hidden tests, behind a wall, over models, thinking levels, versions of lane and pi, and says whether a difference is more than chance. See [docs/bench.md](docs/bench.md)
- Settings: `/settings`; what there is, also in the files, is in [docs/settings.md](docs/settings.md)
- How it is put together: [docs/internals.md](docs/internals.md); to work on lane itself: [AGENTS.md](AGENTS.md)

## Safety

Agents run with your permissions. `--sandbox on` (needs `bwrap`) lets them write only in the project; with `--sandbox closed`
they also see nothing else and have no network, and with `--sandbox readonly` they write nothing. `lane -c` keeps what you chose; `--sandbox off` ends it.

lane asks before something runs that neither you nor your agent has asked for. The first time in a project it lists what that brings for lane
and would run by itself: plugins, MCP servers, settings, models, old conversations. Most bring nothing, and then there is no question. After a yes nothing there asks again;
after a no, agents work without it and on lane's own Python; `/trust` and `/trust off` change it. `lane run`, editors and programs cannot ask; they leave such things out and say so.
What you or your agent do ask for is done: `lane add`, an MCP server that the agent connects. There are two exceptions: with a sandbox, each server that is defined
in the project or by an agent, as it runs outside of the sandbox, and any server that wants a key of yours which agents do not get.

An agent's Python is that of the folder, started at once as `uv run` would, so start lane where you would also run the tests, or with `--sandbox closed`.
Without a sandbox all this guards against what a project brings, not against an agent that means harm.

## Licence

MIT, see [LICENSE](LICENSE). Parts follow pi, see [NOTICE](NOTICE).
