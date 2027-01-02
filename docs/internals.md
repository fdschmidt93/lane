# How lane is put together

Three kinds of process. Only the first is fixed; the other two are live. How to build lane into something: docs/embedding.md.

- **Supervisor** (`lane/core/supervisor.py`, asyncio, lane's own Python): starts and restarts sessions, holds keys, makes model
  calls, enforces the spending cap, keeps logs, holds MCP connections, talks to clients over a unix socket. What a client may ask for
  is in `core/connection.py`, a method `do_…` for each `op`.
- **Session** (`lane/core/session.py`, one per agent, the *project's* Python 3.10+): IPython namespace, event loop, tools, turns.
  Code it runs lives in `lane/live/`. Needs nothing but IPython.
- **Mother** (`lane/core/mother.py`, from the second session on): has loaded all that sessions have in common and forks them, so that they
  share that memory. There is one for each Python and environment; another one starts when lane's files or the `.venv` have changed. If it
  dies, its sessions end and start again. In a sandbox each session has a process of its own instead.
- **Client**: the terminal interface (`lane/ui/`), `lane acp`, `lane run`, a Python program (`lane/embed.py`), the web layer. All speak
  the same protocol. `cli.py` runs the interface in a process of its own and starts it again if it fails or says nothing for 8 seconds, without the plugin
  that stands in its last calls, until that file changes; if there is none, without all plugins. What the user
  was writing, and the keys that the one before did not get to, are there again (`Kept` in `ui/app.py`).

How changed code gets into a running process: `core/live.py` for lane's own modules, plugins and libraries, `core/project.py` for the modules of the
project. `core/code.py` says what follows from an edit, `core/adopt.py` keeps objects and tables. What `lane add` installs is in `core/packages.py`;
it counts less than what the user has, and more than lane's own (`Live.ranked`).

All messages are JSON lines with an `op` (`core/wire.py`). A request has `rid`; its answer is `{"op": "answer", "rid": …}` with
either the result fields or `error`.

## Work in a session

- Every cell, script and function is a `Job` (`live/jobs.py`) with an output file. `bash()` waits and returns an `Output`; `bg()` returns the job. A
  `%%bash` cell writes stdout and stderr to one file; those of `bash()` and `bg()` are apart, and for `bg()` also merged line by line for `.out`,
  where a line that has not ended stands last.
  On a full disk bash reads the script from memory, so that `rm` still runs (Linux). A command says if some of its output may be missing, and if
  its folder and variables could not be handed on: then those from before it stay.
- A name without a folder counts from where Python is, for `edit()`, `write()`, `show()`, `bash()` and `agent(cwd=)` as for `open()` (`state.path`). `%%bash`
  has a folder of its own, that of the last one, until `os.chdir()` moves both. What the user names counts from the project.
- If the project, the worktree of an agent or the folder of a script is gone, nothing is made, written or run in its place (`box.gone`, `state.standing`): git in
  a folder that only looks like the worktree would work on the project. An error says so. The conversation waits in memory, as on a full disk, until the project is back.
- Stopping a cell or function also ends the processes that it has started and what it gave to a pool. Its other threads are only ended
  if it does not end otherwise, as a library may need them later. What `bg()` started goes on.
- A hook runs on a thread of its own, while the code that it was asked by waits. So a stop also ends one that sits in a long call. A guard that
  was stopped has not said yes: what it was asked about does not run.
- Neither does it if a guard (`tool.call`, `shell`, `write`) of a plugin fails, or cannot be loaded, also as its package is gone; the error names the
  file and the line. `guards.json` beside your settings has which plugin files are guards, as they last loaded, so that a new process knows it, too, in every project. A file that does not load guards as well what its
  text says that it registers, so one that never has loaded guards, too. A guard that the
  agent has made itself is skipped then, or it could not repair it. What users run themselves goes on without a guard that fails, is not loaded or does
  not end within `loop.patience`, so they can repair it from inside lane; a notice says so.
- When something waits for code that does not end, the user and the agent hear after 10 s where that is (`loop.patient()`): a hook, a file that
  loads, a handler or timer that is due again. The time in which it waits for an answer of the user does not count. A command of a plugin is on the
  screen after a second, and a stop ends it.
- `job.exit` is sent for jobs of `bg()` and for calls that moved to the background, not for `bash()`. A rule does not hear of jobs
  that its own handler started, nor of its events, unless they have the very name it waits for.
- The loop (`core/loop.py`) only matches events. Each handler runs on a thread of its rule, one run at a time, as long as it likes; when the
  rule is cancelled or replaced, it is stopped. Only `where` and the attention policy run on the loop itself, for at most 2 s.
- A handler or timer that fails wakes the agent, once for each kind of event until it works again; if the agent's own steps caused the event, it is told with the
  next one. If `policy` or `describe` fails, ends of jobs, agents and messages still wake it, with all fields of the event as text.
- A t-string becomes a script with variables `__1`, `__2`, … that hold its values; hooks see the script, not the values. Only
  in a text after `<<'EOF'`, where bash replaces nothing, the values stand in the script itself.
- lane's own modules and libraries take over a changed file statement by statement and keep their data (`core/live.py`). Modules of the project
  (`core/project.py`) take new bodies of functions in place if nothing that ran at import has used them; else the packages concerned, and what imports
  them, are imported again as in a new process. Names in cells and libraries then point to the new version, older objects keep their old code, but
  are pickled as those of the new class, so what runs meanwhile can write its checkpoint.
- An edit of `live/` that loads but fails when it runs would leave the agent without its tool. So lane's own modules go back to the last version that
  worked, and the agent is told. Changes in `core/` count after a restart of the session or, for the supervisor, of lane.
- A stop ends the turn and nothing else: what jobs, agents and timers bring later wakes the agent again, but no rule for the end of that turn does.
  With `hold: true` (`/pause`, and always for a session of a program) nothing starts a turn until the agent gets a message or the user runs a command
  (`Session.halt`, `engine["halted"]` in `live/turn.py`), also in a new process.
- Each cell has its own output: `redirect_stdout()`, `%%capture` and a `;` at the end count for the cell that uses them and its threads
  (`Session.own_output()`). What a thread prints after its cell has ended goes to the file of that cell, and the agent reads it with its next step.
- What `wait()` may still give to the cell that started a job is held back until that cell ends, but a failure is told at once.
- Before a session ends, its open files are flushed and the functions of `atexit` run, for at most 2 s.
- A command of `bash()` that failed without anyone looking at `.ok`, `.returncode` or `.stderr` is reported after the cell.

## Messages of a conversation (stored, and passed to providers)

    {"role": "system", "content": str}                         only the first message
    {"role": "user", "content": str, "thinking": level?,       the level it is answered with, see below
     "said": bool|str?,                                        is it of the user, or news of jobs, timers, agents? if both: their words
     "blocks": [id]?,                                          its blocks on the screen, also in the reply of a model
     "read": {id: id of its block or null}?}                   what it brought of what was on its way, see unread.json
    {"role": "assistant", "content": str, "reasoning_content": str?, "tool_calls": [{"id", "name", "arguments": json-str}]?,
     "native": {...}?, "model": "provider/id"}                 "native" is whatever the provider needs back unchanged
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}

Tools: `[{"name", "description", "parameters": json-schema}]`.

`messages.jsonl` and `blocks.jsonl` in the folder of a session only ever get lines appended, so read up to some line they are the
conversation as it was then (`core/past.py`). A line `{"reset": […]}` replaces what came before it: with messages after a shortening or
when the user goes back, with the ids of the blocks that are left.
`tokens` in a reply is the length of the conversation up to there, as the provider has counted it. A line
`{"of": ids, "usage": …}` in `blocks.jsonl` is a call that has no block, such as one that was tried again or asked for notes. That is all there
is to resuming and forking from a message, also from before a shortening or in a part that was cut.
The log of a copy begins with that of the original. What the agent reads names a file of its own
as `me.folder / "…"`, and `jobs.jsonl` has paths from the folder, as a project can be moved. The folder of an agent in `agents.jsonl` is relative to
the project, too, unless it lies outside. A worktree belongs to a copy only after `git worktree repair`: until then lane does not start its agent.

`format` in `conversations.json` is the number of all that is in `.lane/s` (`FORMAT` in `core/conversations.py`). A lane that finds a higher one than its
own does not start there, as it would take away what it does not know. Who changes what is written raises it, with a script in `tools/` that ports what is there.

`shell.json` is what one `%%bash` cell leaves for the next: the folder of Python and of bash, and `{name: [in Python, in bash]}` of the variables that differ.
Nothing else of the environment is written down.

`now.json` in the same folder has what these files do not have yet: `{"busy": does it work?, "blocks": those that are not through, "jobs": the names of those
that run, "ended": those that have ended since its last message, "sandbox": the one it has, if any}`, of a reply that is streamed what has come of it, at most two seconds old. So nothing is missing if lane is killed: when the conversation goes on, such blocks
end where they were, half an answer also in the messages, a notice says that it was cut off, and another one which jobs have ended. The agent reads that, too.
If the sandbox lets it do more than the last time, a notice says that.

`handed.json` in `.lane/s` is there only while lane starts again (`/restart lane`, `Supervisor.restart_all()`): for each conversation how it stood (`Handed` in `core/wire.py`), and the
dollars spent, so that the cap holds. First `lane _try` starts the files that are there now in an empty folder, with one session on the project's Python. Only then the
processes end, but not the shell jobs, and the supervisor replaces itself (`exec`) with the same number, socket and options. Clients hear `ending` with `again`; a window waits as
long as that process is there, and then loads its interface anew. If the new one dies, `handed.json` stays, and the next lane goes on from it. What a lane cannot read there, as another version
wrote it, it says, and that conversation sleeps.

`unread.json` in the same folder has all that is on its way to the agent, as the rows of `Session.pending` (`Sent` in `core/supervisor.py` says what is known of each): `{"op", "text", …}`, where `op` is `user`, `bash`, `python` or
`command` from the user, `message` from another agent, `agent` for the report of one of its own, or `news` that its process or the supervisor has for it. What it runs for the user stays there until the agent can hear what came of it; `runs` is the block of that, or "": then nobody knows whether it ran, which both are told. What a `command` did only the user is told. The task of an agent that has not begun is
in `agents.jsonl`. A message in `messages.jsonl` says with `read` what it brought, `{id: its block or null}`: that is not on its way any more, whatever `unread.json` says. When the conversation goes on, none of it starts a turn: the agent reads it with the next message. An older lane kept the news in `now.json` and the reports in `agents.jsonl`; both are still read.

Files with one row per line get lines appended; the others are written beside and take the place of the old one at once (`Supervisor._replace()`), so a full disk or a kill leaves the one before.

What the supervisor cannot write there, as on a full disk, stays in memory (`write()`, `s.unsaved`) and is tried again every two seconds; a new
process of the session gets it, too. One notice in the conversation says so, with `unsaved: reason` until all is written. If lane ends before
that, the terminal says which conversations are not whole, and with the next `lane` the notice and the agent do, as far as the notice could be written.

`state.json` in the same folder has how the conversation stands: `model` and `thinking`, chosen for its next request, and `used`, those of the last one; `began`, `ended` and
`seen` (below), if its last turn has failed, why (`failed`, `trouble`), and whether the user has `stopped` it (true, or `"paused"` with `/pause`). The supervisor writes it whenever it tells the clients of a change (`_keep_state()`), so the next `lane` shows what the
screen showed, whatever still came of a request before. A conversation in which nothing was said or chosen has none, and begins with the default of then. An older lane wrote rows with the model into `messages.jsonl`.

Each conversation has a folder for good, `.lane/s/2027-01-02-fix-login`: the day on which it began and its first name, with `-2` if that is taken. Nothing renames it or uses it again, and
what is written down, as in `agents.jsonl`, speaks of folders. `conversations.json` beside them says what belongs to them, one line for each: its `name` now, which only one of those that are listed has; `agent_of`, the folder of the one that
started it; what was said `first`; when it was `used` last; whether it is `listed`; and which one was on the screen `last`. Only `core/conversations.py` reads and writes it, and holds the folder while it does, as `lane run` may work beside `lane`.
What the file does not know is not listed, and the history still finds it; a damaged file is kept as `conversations.json.damaged`. No name is that of a folder. If the user gives a conversation another name (`Supervisor.rename()`), only the file changes; a new process looks in the conversation whether the agent knows its name.
`ids` in `state.json` is what the ids of its blocks begin with, its folder; a copy has blocks of another one. A conversation in which nobody has done anything leaves no folder.

Every lane that starts lists the same conversations (`Supervisor.reopen()`), whoever starts it. They sleep: a session without a process (`Session.closing == "asleep"`), until somebody writes in it. Only `lane` wakes the one that was on the screen last. What is stopped with `Delete`
or ends with its window falls asleep where it is (`sleep()`), and a message that comes meanwhile wakes it as soon as its process has ended. Those of a program are not listed, nor is one that was closed (the op `end`) until `bring` lists it again. The sandbox that the command line asked for is
in `sandbox.json` beside your settings, where no agent in a sandbox can write, and every lane here has it until another one is asked for.

The supervisor knows which windows and editors have a conversation open (`Session.windows`): those that have shown, made or loaded it. With the last of them that sends `leave` it ends. If a window has connected and not said yet what it shows, the conversation seen last stays for it. A lane that is ending closes the connection of a window that sends `hold`, which then starts another one.
One that goes without that, with `/detach`, a hangup or a crash, leaves everything running, and the next window that opens has all of that open. A window that was there already does not: when it
quits as the last one, it says what goes on. A hangup is the same
signal for a closed terminal and for a lost connection, so lane does not tell them apart. What has ended with its window sleeps, and is still listed.

`lanes` (`lane/lanes.py`) is a client of all lanes (`running()` in `client.py`), and a shell for their windows: it starts `lane --lanes` as a process group, gives it the terminal and waits until it stops.
With `←` or `ctrl+z` the interface ends its connection, leaves the terminal and stops its group (`sleep` in `ui/app.py`), so that lane takes it for no screen that shows something, and does not keep messages for it. The window
is still there, by the `hold` of its process, and has open what it had. Awake again, the interface draws what it had, connects, and takes what is new. When `lanes` quits, it ends these
windows with SIGTERM, which is for a lane as if their terminal had been closed: it goes on. If it dies, the kernel wakes them with a hangup, and they end. `lanes` only looks: a lane ends as if it was not connected.

## Room in the window

`Session.window()` in `core/supervisor.py` alone knows how much fits: the window of the model, or fewer tokens if the provider has refused that many in this
conversation, until it takes more or a model is chosen. The status line, the limit of a reply and `live/compact.py`, which shortens, have it from there. Shortening asks
the model that is chosen for notes, in the conversation as it is; one that is too long for it is given to the model that has read it before, once. If that fails,
too, it is shortened without. `_fitting()` cuts long thoughts first, then the longest texts, results and arguments of calls.

A request waits for room under the cap, or to be tried again, in `_model()` and `_attempts()`. Meanwhile it follows the user: another model or another key is
asked at once (a call from Python stays with its model). If the conversation is too long for the new one, the session shortens it first.

## Thinking level

The level changes only with a user message, never within a turn, as Anthropic and OpenAI document it. `turn.add` stores the
level in the message. The model is not told the one it begins with, as pi does it: `me.thinking` has it, and a line about it changes
how much it thinks. Only a change adds `[your thinking level: high]`. It waits for the next
turn, which may also start with a finished job, a timer or an agent. Models with one level store nothing and get no line.
A conversation goes on with the model and level that the conversation had; `-t` and `-m` choose others for the one on screen, also in a lane that runs already.
The agent can choose the level of its next turn, and a text to start it with: `me.thinking = "high"; wake("Now prove it.")`. Its next choice
replaces this one.

Most models have the level at the start of the prompt, so after a change the provider reads the whole conversation again once.
`rereads(model, old, new)` in `lane.providers` says when. Newer Claude models and GPT-6 (`supportsMidConvoEffort` in `compat`)
can change it inside the conversation: the first level stays at the top of the request, and a mark goes before each user message
that changes it (`changes()` in `providers/common.py`). User messages without a reply get no mark, so a level that the provider
refused does not stay in every later request. From and to `off` there are no marks, and the conversation is read again.

**The marks follow the documentation of both vendors, but were never sent to a real API**, nor through OpenRouter or opencode.
If a request with marks is rejected, lane sends it once more without them; if that works, it leaves them out for this model until
lane ends. To never send them, set `"supportsMidConvoEffort": false` in the model's `compat` in `models.json`.

## Providers (`lane/providers/`)

    models = Registry(user_dir: Path, project_dir: Path|None, trusted: bool)
    models.list(available=False) -> [model dict]; models.find("provider/id" | "id" | pattern) -> model dict
    models.key(model) -> str|None                              resolves credentials; never logged, never sent to a session
    async stream(model, body, key, emit, *, timeout) -> {"message": assistant message, "finish": str, "usage": usage}

Changed files (`models.json`, `providers/*.py`) are read again at the next `list` or `find`. A file that is broken or gone, and a provider entry
with a mistake, count as they last were. All plugins run again then, each time from the built-in APIs.

- `body`: `{"messages", "tools", "thinking": "off|minimal|low|medium|high|xhigh|max"|None, "max_tokens"?, "used"?}`; `used` is how
  many tokens the messages are, as far as the provider has counted them.
- `emit(kind, text)` with kind `"text"`, `"reasoning"` or `"tool"` (a call's name, then argument fragments), as they arrive.
  After `timeout` seconds without one lane ends the call, whatever else the server sends.
- `finish`: `stop | tool_calls | length | error`. Cancelling the task must close the connection.
- `usage`: `{"input": uncached, "cached": read from cache, "written": written to cache, "output": incl. reasoning, "cost": usd|None}`;
  a plugin may leave out what it does not know, also `finish` and the ids of tool calls.
- Failures raise `ProviderError(message, retry: bool|None, after: seconds|None, kind: "auth|quota|rate|overload|context|model|bad|network", advice)`. `message`
  says what happened, `advice` what the user can do; while lane tries again by itself only the first is shown. Without `retry` it does for rate, overload and network.
  It does so for two minutes after the first failure (`PATIENCE`); for `rate` they begin again whenever the same model writes something for another agent.
- Each of the four APIs is a module with `stream`, `payload(model, body, c)`, `compat(model) -> c` and `usage(model, what the API says of it)`; what they share,
  also how a reply ends, is in `common.py`. A plugin needs only `stream`, and gives it to `register("api", stream)`.
- A model dict: `{"provider", "id", "name", "api", "baseUrl", "contextWindow", "maxTokens", "reasoning", "thinkingLevelMap",
  "cost": {"input", "output", "cacheRead", "cacheWrite"}, "headers", "compat", "samplingParams", …}`: the field names of pi's models.json.

## MCP (`lane/core/mcp_host.py`)

    host = McpHost(root, user_dir, ask: async (question, options, sign=, server=, form=, field=, wrong=) -> str|None, log, open_url=, key=, hidden=, boxed=)
    host.load() -> ({name: Server}, [what is wrong with the files])          from mcp_config.py, read each time; what is wrong counts as it was
    host.servers() -> [server]                                               connects nothing
    await host.text() -> the same as text
    await host.start(tell)                                                   connects all that are "off"; tell(lines) gets what needs the user
    await host.tools(name) -> {"instructions", "tools": [{"name", "description", "inputSchema"}]}   without hidden ones
    await host.call(name, tool, args) -> {"content": [...], "structuredContent"?, "isError"?}       plain JSON
    await host.reconnect(name), login(name), logout(name) -> text for the user
    await host.change(name, enabled=, exposure=, project=False); await host.close()
    await host.add(name, entry, save=)                                       connects one for an agent; it is defined only if that works, or waits for a sign-in, and takes the name of no server of a file
    await host.for_agent(name, …)                                            errors that say what an agent can do, `mcp.login("name")`, in place of what the user types
    Problems raise McpProblem(text) where text says what to do next.

A server is `{"name", "state": "disabled|off|needs-permission|connecting|connected|needs-auth|failed|disconnected", "status": the state in words,
"error": text with the end of stderr, or null, "enabled", "exposure", "scope": "global|project|session|editor", "source": file, "override": file or null,
"description", "transport": address or command without secrets, "signed": is there a sign-in?, "provider", "login": what to type for one, "resources": bool, "tools": [{"name", "description", "exposure"}]}`.
A lane with an interface connects all when it starts; one in a program connects what is used. mcp_cli.py is `lane mcp`.

`mcp {what, name}` of the client protocol: `list` → `{servers, errors, project: may something be saved for this project?}`; `login`, `logout`, `reconnect`
(name can be left out if there is only one), `enable`, `disable` and `exposure {exposure}` → `{result: text}`. With `project: true` the last three are saved in
`.lane/mcp.json` as an override, else in the file that has the server. `text` → `{result}`: what `/mcp` prints where there is no
interface. What has to be asked meanwhile stands in the conversation `session`, if that is given. `give {session, servers: {name: entry}}` → `{wrong: [text]}`: the servers that an editor has for one conversation; only its agents get them, and nothing
is saved. The screen is `ui/mcp.py`; it asks for the list twice a second. `login` asks with `ask`, where the user can paste an address.

## Client protocol

Client → supervisor: `hello {answers?, window?}` (whether it can answer questions; yes if not said; the id of its window or editor, the same when it connects again), `user {session, text, later?}` (`later`: when the agent has finished; also of `bash`, `python` and `command`, in the order in which they were sent, and the messages up to the next of these together),
`seen {session, done_at}` (the user has seen in a list how it stood then; what is on a screen, `shows {session}`, counts by itself), `unqueue {session, last?}` → `{text, time}` (takes back what the agent has not read yet and this window has sent: messages, cells and commands, as they were written; `last`: only the last command, or the messages after it; `time`: when the first of them was sent), `agent.stop {session}`, `job.close {session, name}` (one that has ended leaves the list), `now {session}` (the agent reads at once what waits for its next step), `stop|background|restart {session}`, `python|bash {session, text, quiet}`, `show {session, path, name?}`, `unshow {session, id}`, `stand {session, id, stand}` (how the user has zoomed, sorted or searched it: kept in its file, and told to nobody),
`command {session, line}`, `answer {id, answer}`, `event {session, event, fields}` (the interface sends `ui.error`, `ui.wake` and `ui.look`, each with a `text`; `ui.mended` takes back the error with the same `about`, if the agent has not read it yet), `set {session, model?, thinking?, cap?, save?, settings?, project?}` (below), `quit` (everything ends), `leave {rid?, dry?}` → `{here, agents, jobs, stays, lane?}` (the user quits this window or editor: what no other one has open ends, and lane if nothing is left, then with `lane: true`; `here`: does the conversation on its screen end?; `agents`, `jobs`: how many at work end with it; `stays`: conversations that work on although nobody has them open any more; `dry`: it only says what would happen), `open {session, open?}` (an editor has loaded a conversation, or closed it), `hold {window}` (instead of `hello`: the process of a window, which counts from before its interface comes until it ends),
`back {rid, session, block}` → `{text}` (it stops and goes on from this block: before a message of the user, whose text comes back, or after an answer and its calls; what it had not read comes back below it; what runs beside the turn goes on, but nothing begins a turn before the next message),
`fork {rid, session, block?}` → `{name, text}` (another agent of the user goes on from there; `session` may be a conversation that is not open, and does not change; the blocks of the copy keep their ids, which begin with the name of the conversation in which they were made),
`name {rid, session, name}` → `{name}` (another name; an error if it is taken, or if a program or an editor has it open),
`history {rid, session?}` → `{conversations: [{name, ids, open, agent, blocks}]}` (what was said, of all conversations or one; blocks with `cut: true` are no longer in it),
`models {rid}` (each with `available`), `mcp {rid, what, …}`, `new {rid, name, task?, model?, thinking?, resume?, own?, …}` → `{name}`,
`result {id, value | raised}`, `end {session, another?}` (another: if it was the only conversation of the user, an empty one begins), `bring {name}`, `delete {name}`, `login {provider, key}`, `logout {provider}`, `trust {yes}`. A request with `rid` always
gets an answer or `error`, then with `kind` if it is known (`cap`, `model`, or that of a ProviderError). `stop {session, all: true}`
also ends the agents below it, and `why` replaces "by the user" in what the agent reads: `[stopped by the user]`. With `maybe: true` it is only for an agent that is at work, or about to be: `Esc` right after a message. `end` ends a session and those below it and forgets them (`gone`); the conversation stays on disk. `delete` also takes it from the list of an editor; only the history still has it.
Supervisor → client: first `state {root, spent: dollars since lane was started, and what the open conversations had cost before, notes, settings, sessions: [session], blocks: {session: [block]}, ui: {name: value}, asks: [ask], unsigned: [server]}`, then
`session {session, spent}`, `gone {name, spent}`, `block {session, block}` (all of the block as it is now, though a session sends only what is new in it; `delta` adds to it), `blocks {session, blocks}` (these are all it has now; `lane web` and ACP clients see that only when they load it again), `delta {session, block, text?, reasoning?, tool?, reset?, note?, again?}` (each says all that holds now. `note`: why the reply does not come yet; `again`: the time of the next try; without a note the request is out. `reset`: what came of the reply before is replaced by what comes now; until then it stands. Who connects meanwhile gets all of this with the block in `state`), `settings {settings}`,
`notify {session, text, title, urgent}` (what comes while no window is connected stands in the `notes` of the first one that comes), `ring {title, text, urgent}` (news for the user, also that a conversation of theirs has finished or failed, or that somebody asks: a window or `lanes` hands it to the desktop if they look at something else, and the supervisor does if neither is there), `mcp {unsigned: [{name, provider, login: what to type}]}` (the servers that wait for a sign-in), `ask {id, session, maybe: [session], question, options, free, sign?, field?, wrong?}`
(with an `id` that is open already it says how that question is now; `maybe`: the agents it may be from, if that is not certain; `field`: it is one of a form, whose next one has the same `id`; `wrong`: the last answer to it was refused; `sign {server, url, back, opened}`: the answer is the address that begins with `back`; with `page` and `why` an MCP server only wants the page opened; `server`: may this MCP server be connected?), `asked {id}`, `ui.set {name, value, session}` (lane itself sets `commands:AGENT`, the commands
that a session adds, and `words:AGENT`, what can follow them: `{command: {word: {takes, help}}}`), `ui.do {command, session}`, `ready {session}` (its process has started, also after a restart), `ending` (somebody ends lane; its agents stop now, and nobody can connect any more. Without it lane has failed),
`dropped {session}` (a hook has kept a message of the user from the agent), `call`, `call.end` (below).

`set` with `save: true` also makes the model and the level the default; the answer has both as they are now, the `levels` of the model, and `no_key: provider` if there is none for it. If anything in it is wrong, nothing changes. `settings {key: value}` stores settings, `null` takes one out; the
answer then has `settings {key: {value, from, yours, late}}` as the files say now: where it comes from, what it is without the project and this run, and when it will count if it does not yet.
With `project: true` both go to `.lane/settings.json`. All that a setting is stands in `GROUPS` in `core/config.py`: the screen (`ui/settings.py`),
the checks and docs/settings.md come from there.

A `session` is `{"name", "was": [the names it had before, since it was opened: a client that knows it by one of them takes over the new one], "ids": what the ids of its blocks begin with, "status": "waiting|starting|idle|background|working|failed|stopped|paused|frozen|done", "parent", "task", "model", "alone": is there no other provider with a key that has a model of this name?, "thinking",
"usage": {input, cached, written, output, cost}, "earlier": the same before it was opened this time, "context": tokens, "hit": the part of the last request that came from the cache, 0 to 1, "window": tokens that fit, fewer than models.json says if the provider has refused so many, "input": ["text", "image"?] (what the model reads), "root", "python", "jobs": [{name, title, kind, since, path, …}], "ended": the same with "ended" and "how" ("" if it went well): the last 20 jobs that have ended since its last message, "timers": n, "since": when this status began, "tags": [str], "report": the first 300 characters,
"levels": [level], "change": {"from": level, "tokens": n, "cost": usd|None, "rereads": [level]}|None, "began", "done_at", "seen", "alive": does its process run?}`. `waiting` is for a free place. `background`: it has no turn, but something that it has started will wake it. `paused`: an agent of another one that was stopped, or a conversation that is held back. Signs and colours for all of them are in `STANDS` of client.py. `began` and `done_at` are the times of its
present work, without pauses; what has ended after `seen` nobody has had on a screen yet. `change` compares with the last request: `rereads` are the levels at which the next turn makes the provider read `tokens` again, for about `cost` more.
`unread` is what the user has sent and the agent has not read or run yet, from the moment it is sent, also while its process cannot start or answer:
blocks of the kind `user` with `state` `queued` or `later`, `by: "user"` for a cell or command, and `sender` for the task of an agent that has not begun. Only the
supervisor knows this (`pending`), and what waits until the agent has finished, or is held back, has not left it: `flow()` hands it on. Before a session reads or runs something it asks
whether that was taken back (`read` → `back`). A command of the interface that has waited goes to a window that shows the conversation (`ui.do` with an `id`), which answers with `ran {session, id, again?}`. So a message comes into the
conversation where the agent reads it, and one that was taken back never does. `unread.json` keeps it over the end of lane; then it is held back until the user writes, which ends the hold for all of it: what was sent for now goes at once, in its order, and what was sent for later waits for the end of that turn. And
an agent of another one sleeps on until it gets a message. A program or an editor does not wait for it any more: it gets a block with `state: "withdrawn"`.
When failed it also has `"error"` and `"trouble"`: the kind of the last failed model call or null. If a turn has failed, but something will still wake the agent, such as agents below it, that is not its end:
it is `background` with an `error`, and reports when nothing comes any more; only a session of a program is `failed` at once. `rests` is true when its work is over: no turn runs,
nothing is on the way to it, no job, agent or timer that it waits for will wake it, and no handler works on the end of its turn. `user`, `command` and `stop`
are answered with a number `n`: a `session` with `heard` of at least `n` shows what has come of that request, one with less is about the time before.
So nobody has to wait and see whether something still comes. The process says these things of itself, all in one message (`Session.picture()` in `core/session.py`). Repeated timers
do not count, nor those that a file sets while it loads or in its handlers, such as one of a plugin that sets itself again. Values of `ui.set` are kept under `"<session>:<name>"`.

### Sessions of a program

`new` with `own: true` makes a session that belongs to this connection. It takes a name that was never used (`run`, `run-2`, …), or with
`resume: true` continues that conversation (an error if there is none, or if it is open anywhere). It and all agents below it

- end when the connection does;
- are `stopped` after a `stop`, but `paused` if that had `hold: true`, as with `/pause` in a terminal: a message of anybody makes them go on, and
  `lane.embed` waits for that. After `/restart` they go on by themselves, as the agents of an agent do;
- are asked for by `ask` only here, and only with `answers: true` in `new`; otherwise the agent gets None at once;
- can call the functions in `tools`: `[{"name", "doc"?, "params": [{"name", "kind", "type"?, "default"?}], "returns"?}]`, where `kind` is
  that of `inspect.Parameter` and the rest is text to show. The supervisor sends `call {id, session, tool, args: [], kwargs: {}}`;
  answer with `result {id, value}` (JSON) or `result {id, raised: [type, message]}`. `call.end {id}`: the agent no longer waits;
- get `instructions` (text) at the end of their system prompt;
- see only the MCP servers named in `mcp`, a list; without it all of the user's `mcp.json`;
- may together cost no more than `cap` dollars, counted from this `new` on;
- cannot see, list or write to agents of others, nor others to them: two conversations may belong to two people.

    client, close = await lane.embed.connect(cwd, **settings)      settings as in settings.json; none: a running lane is used
    name = (await client.ask("new", name="chat", own=True, answers=True, cap=1.0))["name"]
    await client.ask("user", session=name, text="hello")
    async for m in client: ...                                     the messages above, of all sessions of that lane
    await close()

An error in `on_block` or `answer` stops the agent and comes out of `ask`. A message larger than 64 MB is refused by the client.
A lane that already runs in the project is used if no settings are given. Otherwise `connect` starts a private supervisor
(`supervisor.embedded`), which is not listed by `lane ls`, runs beside others in the same project and ends within about a second of the
program that started it. Each conversation folder is locked, so no two supervisors ever write to the same one.
`embed.checker(type or schema)` → `(schema, check(text))` finds and checks the JSON in an answer.
`import lane` loads nothing. `lane.web` is the module `lane/web.py`; for `lane.web(cwd)` to work also after somebody imported it, the
module has to be callable: `sys.modules[__name__].__class__ = <a ModuleType subclass with __call__>`.

### Blocks

Blocks are dicts `{"id", "kind", "time", …}`; a later block with the same id replaces fields of the earlier one, but not in the pane, see below. `time`: when it was first seen. `nr`: its place, `[lane, number]`, which the supervisor gives to each block as it comes, so a conversation stands in the order in which it happened also when it is open again.

    user {text}   text {md, reasoning, state: running|done, final, usage}   tool {tool, args, state: running|done|failed, output, seconds, by?: "user", quiet?, job?}   quiet: the agent does not hear of it; job: the shell job that it is
    agent {name, task, tags}   an agent this one started
    say {md, title}   file {path, code, line, title}   diff {title, diff}   event {text, count?}   notice {text, level?, state?: running|done, context?: the size after a shortening, cut?, trouble?: if its turn has failed, the kind of that, as of the session}   cut: its process was ended in the middle of its work; `anew: true`: it has a new one, said once as long as nothing follows
    table {columns, rows, total, md, title?, all?, stamp?}   rows: lists of numbers, texts and null, at most the first 50 of `total`
    picture {path, title, width, height, md}   path: a file of lane's; width and height are 0 if it is no PNG
    chart {option, md, title?, all?, stamp?, later?, damaged?, what?}   option: one of ECharts, each series with its `data`; later: columns that are not in the file yet
    page {url | file, stamp, far? | path, md, title?}   an address; a file of the project (.html, .svg); one of lane's, from HTML(…). far: what the file asks of the web, which it does not get
    curves {lines: [{name, points: [[x, y]]}], x, ends, md, title?}   as lanes before `chart` wrote it, still drawn; x: the name of that axis; ends: what stands at its ends if x is no number, else null

`md` says the same as Markdown, for clients that do not draw a kind themselves. `all` is the name of a file in the folder `tables/` of the
session with up to 10,000 rows, a JSON list, or with the option of a chart that has all points; only the terminal reads it. `stamp` is another one when these rows are.

A block with `pane`, a name, comes from `show(value, name)` and is listed below the message box instead of standing in the conversation. It can be of any kind, and its id is always
the same for a name, `<ids>-pane-<name>`. Each time it comes it replaces the earlier one as a whole, also by another kind. With
`state: "gone"` it is to be removed, with `closed: true` the user has closed it (`unshow {session, id}`); it stays so while only its file changes, and opens when it is shown again, which says `closed: false`. `stand` is how the user has it: `{zoom, hidden}` of a chart, `{search, sort: [column, down?]}` of a table. `follows` is the file it shows; it comes
again when that changes, at most once a second, and with `trouble`, a text for the title, if the file is gone or stays unreadable: the rest is then what was read last. `of`
says which curves of the file: `{y, x?, by?}`, else it is empty or null. Of a log it is the end (`end: true`), `last` lines of it if there are more. `damaged`: so many of its lines could not be read. `without` is a text that says which values a chart lacks. `asof` is the time of the file in seconds, as in `time`, if reading it takes so long that the tile may show an older one. `time` says in which order they stand. These blocks are not in `blocks.jsonl`: each has a file in `pane/` as it is now.
Going back leaves them as they are.

Blocks are valid JSON: `NaN` and `Infinity`, which Python would write, arrive as texts. Outside the pane an id is never used again, also not after a
restart or when a conversation is continued. `blocks.jsonl` gets a row when a block has ended. `past.blocks()` gives them in the order in which they
began. What a session was sent, but had not in its conversation yet when its process died, is sent again, also a cell or command that had not begun.
The same goes for what the process has found out itself, such as the end of a job, a `wake()` or the output of what the user ran: the supervisor keeps it (`news` in `pending`, from
`attention.put()`) until a message brings it or the agent has looked itself. Each entry of `pending` has an id: the session names those that a message brings (`news` in `message`), and those that nobody has to read any more (`forget`). A text of `wake()` begins with `[wake()]`, so that nobody takes it for words of the user. What the user ran stays in `pending` (`runs`) until its outcome is there or it goes on in the background. A shell command that the user ran goes on over a restart as theirs. If the process died in
the middle of its work, the supervisor tells it to go on, at most three times without a call that has finished in between; clients need not do that. If it has failed after that, only a message or a command makes it go on. If it was at rest, the new process wakes it
only if functions, cells or timers have ended with the old one.

### Charts and pages

Four things others count on, each held by a test that is named after it in `tests/test_visuals_promises.py` and `tests/test_visuals.py`:

- What an agent writes is an option of ECharts. lane reads four things of its own in it: a `source` that is a file or a DataFrame, `by` and `smooth` in `encode`, and the series type `histogram` with `bins`.
  It adds what is not there (tooltip, zoom, colours, room) and changes nothing that is.
- The blocks `chart` and `page` above. What was written once is drawn by every later lane, without tgk as well: `tests/visuals.jsonl` is such a conversation, to which rows are only added.
- `look()`, `state()` and `save()` of `skills/visuals/lib` get what the window that you used last answers (`ui.visual`), with the same fields whether tgk draws or not. Of a chart: `text`; with
  an x axis `x`, its first and last value on the screen, and `zoomed`; `pointer` {x, y, nearest?} once you have pointed; `hidden`, the names you have switched off in the legend. Of a page: `url`, and
  `title` and `console` if there are any. Without a picture `look()` gives only this and `save()` a LookupError, as all three do without a window.
- What lane expects of `tg serve` is in the first lines of `skills/visuals/ui/_tg.py`; `tests/tg.py` takes and says nothing else. It is one version, `VERSION`, with its checksums; another one is not used.

tg draws all charts in turn in one page (`_charts.py`, which also says what in it goes with which issue of tgk), so many cost no more than one. Each picture has the number of its drawing in its first line, and lane takes
no other: tg may still send the one before, or an empty one after a change of size. Pages have a browser each, of which one lives; it sees the project without the network, or the web without files. The
pictures go to the terminal as `give()` in `ui/images.py` says; the order there is what keeps them from flickering.

Formulas and diagrams are not blocks but part of the Markdown of an answer. `ui/formulas.py` finds them and says simple ones in letters; what a plugin has registered with `@fence(language)` may draw the others,
and the text they stand for goes along in the style (`written`), so that it is what is copied. `_set.py` is the page in which KaTeX and Mermaid, both in `_set/`, draw one after the other. What
they drew is kept in `~/.config/lane/drawn`, each until nobody has seen it for 30 days: a conversation that you open again needs no browser for it.

## Agents and questions

An agent that another one started is a full agent with the same interface. Everything about it is in `sessions` and
`blocks`; `ui/agents.py` draws the line below the message box, the list, the cards and the question from that. `ui/menu.py` is the
list of commands and files above the message box. `ui/ground.py` asks the terminal for its colours, and decides that only the theme `terminal` is drawn in them. `ui/find.py` searches and `ui/choices.py` draws a list to choose from; both know
nothing of each other, and every list you can search uses them. Typing waits for neither: a letter is drawn first, then the search
runs a few milliseconds at a time, always for what is in the box by then, and only the lines on screen are drawn.
Only `Enter` and `Tab` wait until the folder of the path you typed has been read. What you have written and not sent belongs to `Prompt` in
`ui/app.py` (`own`, `unsent`), and for the agents that are not on screen to `app.drafts`; whatever puts another text into the box goes through it.

- `user {session, text}` steers it, wakes it and makes it go on after a pause or a failure. The agent that started it is
  told what you wrote. `agent.stop` ends it and all below it; the agent above reads of that, and gets a turn for it if it works for another one itself. It reads nothing of what it has ended itself with `.stop()`.
- `stop` ends its turn, or keeps it from beginning. It has not reported then, so it is `paused` until it gets a message from you or another
  agent, or until something wakes it that it had started; with `hold: true` only your message does, and it reads then what others wrote.
  The agent above reads one line about it with its next turn.
- `ask()` ends with an error if the other one fails, was ended or cannot start, or says nothing at the end of its turn.
- A finished agent goes to sleep after `idleAgentSeconds`: its process ends. It does not while it has jobs or timers, or while something runs that its commands have left, such as a `nohup … &`.
  In the closed sandbox lane does not see the latter, and it ends with the process.
- An agent that does not answer for 30 s is `frozen`, until it answers again. Its process ends after `freezeSeconds`, after 30 s if you have pressed `Esc`, and at once with `/restart`.
- When a conversation is continued, its agents are back, too, with their reports, and sleep until they get a message. `agents.jsonl` in the
  session folder of the agent that started them says how they stood. One that was at work or had not begun when lane ended has failed; one that was paused still is; one that was closed with `end` is not back.
  With its next step the agent reads what it was not told of them.
- Any agent can write to any other: `me.agents["name"]` finds those it did not start, too, and `me.parent` is the one that started it.
  A report is all its answers since it got the work: what it says when a job of its own ends, or to a word of yours in between, does not replace what came before.
  With `returns=` the last one that fits counts. It is given once its jobs, agents and timers have ended; if only repeating timers are left, the agent is told so once (`notice_timers()`). It goes only to its parent, so `wait()` is an error for all others.
  All others read only what it `tell()`s them.
- `x.ask(text)` is a job that ends with the answer (`question`, `Session.questions`); without `wait()` its end is a message, and until
  then the one that asks is not done. What is an answer and what a report is decided in `_answer()`: the next `tell()` of x to the one that asks is the
  answer, else what x says at the end of the turn in which it has read the question. All after that is a message if it is told, or its report if it ends its work.
  One that had reported keeps its report while it only answers (`Session.aside`), and its parent hears nothing; as soon as something else wakes it, or one of its
  agents reports, what it says is a new report.
  A text that is both, to its parent, is read once.
- `x.on(event, f)` is a rule of the one that calls it, marked with the folder of x (`Event._of`). The supervisor tells x which names others follow (`follow`, `followed`), and only
  those come over (`event` with `of`). Your own rules, also for `"*"`, do not hear them, nor does `policy(e)`. Who follows somebody keeps its process.
- The parent is the one that started it, until that gives it another: `x.parent = y`, or `agent(task, agents=[x])` for a new one, which starts at once and not when x is done.
  `_move()` does both: the old parent forgets the agent and what it has not read of it, the new one gets its report, also an earlier one, and works again if it was done.
- `like` is the agent whose conversation, values, libraries and folder a new one begins with, for `fork=`; it may be any of the same conversation. If its process has ended, its folder is taken, without values.
- `stop()` ends an agent with all below it, as the user's `Delete` does. After that no agent can write to it, only the user, also when the conversation is continued.
  One that had reported already keeps its report and can go on.
- When an agent writes while a cell waits in
  `wait()`, the cell goes on in the background, so that the question can be answered. Agents of an embedded lane see only their own family.
- Tags are words an agent gives to those it starts: `agent(task, tags=["review"])`. They select:
  `me.agents.tagged("review")` in Python, `@#review text`, `/agents #review` and `/stop #review` in the interface. In the list, two or more that one
  agent has started with the same tag (the first, if they have several) share a line. Agents without a tag always have a row of their own.
- `ask` with `free: true` comes from an agent, and any text is an answer. Without it lane itself asks, about MCP servers or a
  permission: only a choice counts, or any text if there are none, and `null` means no. It is answered only in the conversation where it stands: that of its
  `session` or of those in `maybe`, or without them the conversation that is on screen when it comes.
- A question belongs to the call that asks: it is open until it is answered or declined, or that call ends, as when `stop` ends the cell. What asks in the
  background goes on asking, unless the agent is paused (`hold: true`). `answer` with `null` declines one question; `ask()` then raises `Block`, so that a hook that asks does not let through what it
  was asked about; an agent of a program gets None. For a form of an MCP server the call is one of those that ran when it came (`mcp_host.Form`).
- What you write answers a question only if you began to write after it had been on screen for half a second (`SEEN` in
  `ui/app.py`). Otherwise it is a message. `Esc` and the digits in the list do not count for a younger question either.

## Sandbox (`lane/core/box.py`)

The setting `sandbox` is `off`, `on`, `closed` or `readonly` (also `false` and `true` for the first two), with these names everywhere.

`on`: sessions may write only in the project (and uv's cache). They can still read most files and use the network, but do not see lane's
settings and keys and the sockets of the login session. No protection against an agent that means harm.

`closed`: a session sees its project, `/usr`, a few files of `/etc`, its Python (read-only) and nothing else: own processes,
own network without any connection, empty `/tmp` and HOME in memory, an empty keyring, and of the environment only `LANG`, `LC_ALL`,
`LC_CTYPE`, `TZ` and what `passEnv` names. Models, MCP servers of the user's `mcp.json` and functions of a program still work, because
the supervisor does that. The user's own plugins, skills and AGENTS.md are not visible. `readonly`: closed, and the project cannot be written
either; notes then last only as long as the session's process.

- In `.lane` an agent writes to its own `s/<name>`, `lib`, `notes` and `trees`. It can read the session folders of the agents above it;
  other conversations are not visible, nor are those that were set aside (`s.1`, …) because they came with the project.
- `.git` is read-only except `objects`, `refs`, `logs` and `worktrees`, and so are the `.git` of submodules. Much of what is in there can start
  programs for whoever uses git later (`config`, `hooks`, `commondir`, an index that names another repository), and `git status` is how people
  look at what an agent did. So an agent commits in a worktree (`agent(…, worktree=True)`), not in the project folder itself. It can still
  move branches and delete commits. If there was no `.git` when lane started, nothing protects one that an agent makes.
- Lane's own Python and code are read-only if they are in the project.
- Everything else in the project is the agent's. Look at it before you run it outside, and before `git add -A`: a folder that is a repository
  of its own brings settings that can start programs.
- The project's `.venv` is used, but never started outside; if it lacks IPython, that comes from `<user dir>/python/<version>`, made
  once with uv. A worktree uses the `.venv` of the project, with its own code first (`box.own_code`). Outside of the closed sandbox it does so only if it has no `uv.lock`; else it gets an environment of its own.
- Folders, libraries and forks for new agents must be in the project, also after following links; the new session copies them itself, so
  it gets only what it may read. No `mcp.add`; with `on` there is.
  The supervisor follows no links when it writes logs, with and without a sandbox.
- If it cannot be had (no bwrap, no user namespaces, a project that contains the home folder), lane does not start.
- Not limited: memory, processor time, disk space.
