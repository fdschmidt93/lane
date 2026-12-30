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
  that stands in its last calls, until that file changes; if there is none, without all plugins.

How changed code gets into a running process: `core/live.py` for lane's own modules, plugins and libraries, `core/project.py` for the modules of the
project. `core/code.py` says what follows from an edit, `core/adopt.py` keeps objects and tables. What `lane add` installs is in `core/packages.py`.

All messages are JSON lines with an `op` (`core/wire.py`). A request has `rid`; its answer is `{"op": "answer", "rid": …}` with
either the result fields or `error`.

## Work in a session

- Every cell, script and function is a `Job` (`live/jobs.py`) with an output file. `bash()` waits and returns an `Output`; `bg()` returns the job. A
  `%%bash` cell writes stdout and stderr to one file; those of `bash()` and `bg()` are apart, and for `bg()` also merged line by line for `.out`,
  where a line that has not ended stands last.
  On a full disk bash reads the script from memory, so that `rm` still runs (Linux). A command says if some of its output may be missing, and if
  its folder and variables could not be handed on: then those from before it stay.
- Stopping a cell or function also ends the processes that it has started and what it gave to a pool. Its other threads are only ended
  if it does not end otherwise, as a library may need them later. What `bg()` started goes on.
- A hook runs on a thread of its own, while the code that it was asked by waits. So a stop also ends one that sits in a long call. A guard that
  was stopped has not said yes: what it was asked about does not run.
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
  them, are imported again as in a new process. Names in cells and libraries then point to the new version, older objects keep their old code.
- An edit of `live/` that loads but fails when it runs would leave the agent without its tool. So lane's own modules go back to the last version that
  worked, and the agent is told. Changes in `core/` count after a restart of the session or, for the supervisor, of lane.
- A stop ends the turn and nothing else: what jobs, agents and timers bring later wakes the agent again, but no rule for the end of that turn does.
  With `hold: true` (`/pause`, and always for a session of a program) nothing starts a turn until the agent gets a message or the user runs a command
  (`Session.halt`, `engine["halted"]` in `live/turn.py`), also in a new process.
- A command of `bash()` that failed without anyone looking at `.ok`, `.returncode` or `.stderr` is reported after the cell.

## Messages of a conversation (stored, and passed to providers)

    {"role": "system", "content": str}                         only the first message
    {"role": "user", "content": str, "thinking": level?,       the level it is answered with, see below
     "said": bool|str?,                                        is it of the user, or news of jobs, timers, agents? if both: his words
     "blocks": [id]?}                                          its blocks on the screen, also in the reply of a model
    {"role": "assistant", "content": str, "reasoning_content": str?, "tool_calls": [{"id", "name", "arguments": json-str}]?,
     "native": {...}?, "model": "provider/id"}                 "native" is whatever the provider needs back unchanged
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}

Tools: `[{"name", "description", "parameters": json-schema}]`.

`messages.jsonl` and `blocks.jsonl` in the folder of a session only ever get lines appended, so read up to some line they are the
conversation as it was then (`core/past.py`). A line `{"reset": […]}` replaces what came before it: with messages after a shortening or
when the user goes back, with the ids of the blocks that are left. A line `{"model", "thinking"}` says that another one was chosen.
`tokens` in a reply is the length of the conversation up to there, as the provider has counted it. A line
`{"of": session, "usage": …}` in `blocks.jsonl` is a call that has no block, such as one that was tried again or asked for notes. That is all there
is to resuming and forking from a message, also from before a shortening or in a part that was cut. In logs without `blocks` in the messages these are found by their text and order.

`now.json` in the same folder has what these files do not have yet: `{"busy": does it work?, "blocks": those that are not through, "jobs": the names of those
that run}`, of a reply that is streamed what has come of it, at most two seconds old. So nothing is missing if lane is killed: when the conversation goes on, such blocks
end where they were, half an answer also in the messages, a notice says that it was cut off, and another one which jobs have ended. The agent reads that, too.

What the supervisor cannot write there, as on a full disk, stays in memory (`write()`, `s.unsaved`) and is tried again every two seconds; a new
process of the session gets it, too. One notice in the conversation says so, with `unsaved: reason` until all is written. If lane ends before
that, the terminal says which conversations are not whole, and with the next `lane -c` the notice and the agent do, as far as the notice could be written.

`open.json` beside these folders has the names of the conversations that the user has `open`, and which one was on the screen `last`. `lane -c` (the op
`reopen`) opens them again and shows that one. Those of an editor or a program are not in it, one that `/close` has ended is no longer in it,
and one in which the user has done nothing yet changes nothing: `lane -c` ends it if it still runs.

## Thinking level

The level changes only with a user message, never within a turn, as Anthropic and OpenAI document it. `turn.add` stores the
level in the message. The model is not told the one it begins with, as pi does it: `me.thinking` has it, and a line about it changes
how much it thinks. Only a change adds `[your thinking level: high]`. It waits for the next
turn, which may also start with a finished job, a timer or an agent. Models with one level store nothing and get no line.
`lane -c` goes on with the model and level that were chosen or used last; `-t` and `-m` win.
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
- `finish`: `stop | tool_calls | length | error`. Cancelling the task must close the connection.
- `usage`: `{"input": uncached, "cached": read from cache, "written": written to cache, "output": incl. reasoning, "cost": usd|None}`;
  a plugin may leave out what it does not know, also `finish` and the ids of tool calls.
- Failures raise `ProviderError(message, retry: bool, after: seconds|None, kind: "auth|quota|rate|overload|context|model|bad|network", advice)`. `message`
  says what happened, `advice` what the user can do; while lane tries again by itself only the first is shown.
- A model dict: `{"provider", "id", "name", "api", "baseUrl", "contextWindow", "maxTokens", "reasoning", "thinkingLevelMap",
  "cost": {"input", "output", "cacheRead", "cacheWrite"}, "headers", "compat", "samplingParams", …}`: the field names of pi's models.json.

## MCP (`lane/core/mcp_host.py`)

    host = McpHost(root, user_dir, ask: async (question, options, sign=, server=) -> str|None, log, open_url=, key=, hidden=, boxed=)
    host.load() -> ({name: Server}, [what is wrong with the files])          from mcp_config.py, read each time; what is wrong counts as it was
    host.servers() -> [server]                                               connects nothing
    await host.text() -> the same as text
    await host.start(tell)                                                   connects all that are "off"; tell(lines) gets what needs the user
    await host.tools(name) -> {"instructions", "tools": [{"name", "description", "inputSchema"}]}   without hidden ones
    await host.call(name, tool, args) -> {"content": [...], "structuredContent"?, "isError"?}       plain JSON
    await host.reconnect(name), login(name), logout(name) -> text for the user
    await host.change(name, enabled=, exposure=, project=False); await host.add(name, url=, command=, env=, headers=, save=); await host.close()
    Problems raise McpProblem(text) where text says what to do next.

A server is `{"name", "state": "disabled|off|needs-permission|connecting|connected|needs-auth|failed|disconnected", "status": the state in words,
"error": text with the end of stderr, or null, "enabled", "exposure", "scope": "global|project|session|editor", "source": file, "override": file or null,
"description", "transport": address or command without secrets, "signed": is there a sign-in?, "provider", "resources": bool, "tools": [{"name", "description", "exposure"}]}`.
A lane with an interface connects all when it starts; one in a program connects what is used. mcp_cli.py is `lane mcp`.

`mcp {what, name}` of the client protocol: `list` → `{servers, errors, project: may something be saved for this project?}`; `login`, `logout`, `reconnect`
(name can be left out if there is only one), `enable`, `disable` and `exposure {exposure}` → `{result: text}`. With `project: true` the last three are saved in
`.lane/mcp.json` as an override, else in the file that has the server. `text` → `{result}`: what `/mcp` prints where there is no
interface. What has to be asked meanwhile stands in the conversation `session`, if that is given. `give {session, servers: {name: entry}}` → `{wrong: [text]}`: the servers that an editor has for one conversation; only its agents get them, and nothing
is saved. The screen is `ui/mcp.py`; it asks for the list twice a second. `login` asks with `ask`, where the user can paste an address.

## Client protocol

Client → supervisor: `hello {answers?}` (whether it can answer questions; yes if not said), `user {session, text, later?}` (`later`: when the agent has finished; also of `bash`, `python` and `command`, all in the order in which they were sent),
`unqueue {session}` → `{text}` (takes back what the agent has not read yet: messages, cells and commands, as they were written), `agent.stop {session}`, `now {session}` (the agent reads at once what waits for its next step), `stop|background|restart {session}`, `python|bash {session, text, quiet}`, `show {session, path, name?}`, `unshow {session, id}`,
`command {session, line}`, `answer {id, answer}`, `event {session, event, fields}` (the interface sends `ui.error`, `ui.wake` and `ui.look`, each with a `text`), `set {session, model?, thinking?, cap?, save?, settings?, project?}` (below), `quit {last?}` (last: only if no other client is connected),
`back {rid, session, block}` → `{text}` (it stops and goes on from this block: before a message of the user, whose text comes back, or after an answer and its calls; what it had not read comes back below it),
`fork {rid, session, block?}` → `{name, text}` (another agent of the user goes on from there; `session` may be a conversation that is not open, and does not change; the blocks of the copy keep their ids, which begin with the name of the conversation in which they were made),
`history {rid, session?}` → `{conversations: [{name, open, agent, blocks}]}` (what was said, of all conversations or one; blocks with `cut: true` are no longer in it),
`models {rid}` (each with `available`), `mcp {rid, what, …}`, `new {rid, name, task?, model?, thinking?, resume?, own?, …}` → `{name}`,
`result {id, value | raised}`, `end {session}`, `delete {name}`, `login {provider, key}`, `logout {provider}`, `trust {yes}`. A request with `rid` always
gets an answer or `error`, then with `kind` if it is known (`cap`, `model`, or that of a ProviderError). `stop {session, all: true}`
also ends the agents below it. `end` ends a session and those below it and forgets them (`gone`); the conversation stays on disk. `delete` also sets its folder aside, as `NAME.DATE`.
Supervisor → client: first `state {root, began: when lane started, notes, settings, sessions: [session], blocks: {session: [block]}, ui: {name: value}, asks: [ask], unsigned: [server]}`, then
`session {session}`, `gone {name}`, `block {session, block}`, `blocks {session, blocks}` (these are all it has now; `lane web` and ACP clients see that only when they load it again), `delta {session, block, text?, reasoning?, tool?, reset?, note?, again?}` (`note`: why the reply does not come yet; `again`: the time of the next try. Who connects meanwhile gets both with the block in `state`), `settings {settings}`,
`notify {session, text, title, urgent}`, `mcp {unsigned: [{name, provider}]}` (the servers that wait for a sign-in), `ask {id, session, question, options, free, sign?}`
(`sign {server, url, back, opened}`: the answer is the address that begins with `back`; with `page` and `why` an MCP server only wants the page opened; `server`: may this MCP server be connected?), `asked {id}`, `ui.set {name, value, session}` (lane itself sets `commands:AGENT`, the commands
that a session adds, and `words:AGENT`, what can follow them: `{command: {word: {takes, help}}}`), `ui.do {command, session}`, `ready {session}` (its process has started, also after a restart), `ending` (somebody ends lane; its agents stop now),
`dropped {session}` (a hook has kept a message of the user from the agent), `call`, `call.end` (below).

`set` with `save: true` also makes the model and the level the default. `settings {key: value}` stores settings, `null` takes one out; the
answer then has `settings {key: {value, from, yours, late}}` as the files say now: where it comes from, what it is without the project and this run, and when it will count if it does not yet.
With `project: true` both go to `.lane/settings.json`. All that a setting is stands in `GROUPS` in `core/config.py`: the screen (`ui/settings.py`),
the checks and docs/settings.md come from there.

A `session` is `{"name", "status": "waiting|starting|idle|working|failed|stopped|frozen|done", "parent", "task", "model", "alone": is there no other provider with a key that has a model of this name?, "thinking",
"usage": {input, cached, written, output, cost}, "earlier": the same before lane was started again, "context": tokens, "hit": the part of the last request that came from the cache, 0 to 1, "window": tokens, "input": ["text", "image"?] (what the model reads), "root", "python", "jobs": [{name, title, kind, since, path, …}], "ended": the same with "ended" and "how" ("" if it went well): the last 20 jobs that have ended since its last message, "timers": n, "waiting": n, "since": when this status began, "tags": [str], "report": the first 300 characters,
"levels": [level], "change": {"from": level, "tokens": n, "cost": usd|None, "rereads": [level]}|None, "began", "done_at"}`. `status` can also be `paused`: an agent of another one that was stopped, or a conversation that is held back. `began` and `done_at` are the times of its
present work, without pauses. `change` compares with the last request: `rereads` are the levels at which the next turn makes the provider read `tokens` again, for about `cost` more.
`unread` is what the user has sent and the agent has not read or run yet, from the moment it is sent, also while its process cannot start or answer:
blocks of the kind `user` with `state` `queued` or `later`, `by: "user"` for a cell or command, and `sender` for the task of an agent that has not begun. Only the
supervisor knows this (`pending`), and before a session reads or runs something it asks whether that was taken back (`read` → `back`). So a message comes into the
conversation where the agent reads it, and one that was taken back never does. `unread.json` in the folder of the session keeps it over the end of lane; there
an agent of another one sleeps on until it gets a message. A program or an editor does not wait for it any more: it gets a block with `state: "withdrawn"`.
When failed it also has `"error"` and `"trouble"`: the kind of the last failed model call or null. `rests` is true when its work is over: no turn runs,
nothing is on the way to it, no job, agent or timer that it waits for (`waiting`) will wake it, and no handler works on the end of its turn. `user`, `command` and `stop`
are answered with a number `n`: a `session` with `heard` of at least `n` shows what has come of that request, one with less is about the time before.
So nobody has to wait and see whether something still comes. The process says these things of itself, all in one message (`Session.picture()` in `core/session.py`). Repeated timers
do not count, nor those that a file sets while it loads or in its handlers, such as one of a plugin that sets itself again. Values of `ui.set` are kept under `"<session>:<name>"`.

### Sessions of a program

`new` with `own: true` makes a session that belongs to this connection. It takes a name that was never used (`run`, `run-2`, …), or with
`resume: true` continues that conversation (an error if there is none, or if it is open anywhere). It and all agents below it

- end when the connection does;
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

Blocks are dicts `{"id", "kind", "time", …}`; a later block with the same id replaces fields of the earlier one, but not in the pane, see below. `time`: when it was first seen.

    user {text}   text {md, reasoning, state: running|done, final, usage}   tool {tool, args, state: running|done|failed, output, seconds}
    agent {name, task, tags}   an agent this one started
    say {md, title}   file {path, code, line, title}   diff {title, diff}   event {text, count?}   notice {text, level?, state?: running|done, context?: the size after a shortening, cut?}   cut: its process was ended in the middle of its work
    table {columns, rows, total, md, title?, all?, stamp?}   rows: lists of numbers, texts and null, at most the first 50 of `total`
    picture {path, title, width, height, md}   path: a file of lane's; width and height are 0 if it is no PNG
    curves {lines: [{name, points: [[x, y]]}], x, ends, md, title?}   x: the name of that axis; ends: what stands at its ends if x is no number, else null

`md` says the same as Markdown, for clients that do not draw a kind themselves. `all` is the name of a file in the folder `tables/` of the
session with up to 10,000 rows, a JSON list; only the terminal reads it. `stamp` is another one when these rows are.

A block with `pane`, a name, comes from `show(value, name)` and stands beside the conversation. It can be of any kind, and its id is always
the same for a name, `<session>-pane-<name>`. Each time it comes it replaces the earlier one as a whole, also by another kind. With
`state: "gone"` it is to be removed, with `closed: true` the user has closed it (`unshow {session, id}`); it stays so while only its file changes, and opens when it is shown again, which says `closed: false`. `follows` is the file it shows; it comes
again when that changes, at most once a second, and with `trouble`, a text for the title, if the file is gone or stays unreadable: the rest is then what was read last. `of`
says which curves of the file: `{y, x?, by?}`, else it is empty or null. Of a log it is the end (`end: true`), `last` lines of it if there are more. `time` says in which order they stand. These blocks are not in `blocks.jsonl`: each has a file in `pane/` as it is now.
Going back leaves them as they are.

Blocks are valid JSON: `NaN` and `Infinity`, which Python would write, arrive as texts. Outside the pane an id is never used again, also not after a
restart or when a conversation is continued. `blocks.jsonl` gets a row when a block has ended. `past.blocks()` gives them in the order in which they
began. What a session was sent, but had not in its conversation yet when its process died, is sent again, also a cell or command that had not begun. If it died in
the middle of its work, the supervisor tells it to go on, at most three times; clients need not do that. If it was at rest, the new process wakes it
only if functions, cells or timers have ended with the old one.

## Agents and questions

An agent that another one started is a full agent with the same interface. Everything about it is in `sessions` and
`blocks`; `ui/agents.py` draws the line below the message box, the list, the cards and the question from that. `ui/menu.py` is the
list of commands and files above the message box. `ui/ground.py` asks the terminal for its colours. `ui/find.py` searches and `ui/choices.py` draws a list to choose from; both know
nothing of each other, and every list you can search uses them. Typing waits for neither: a letter is drawn first, then the search
runs a few milliseconds at a time, always for what is in the box by then, and only the lines on screen are drawn.
Only `Enter` and `Tab` wait until the folder of the path you typed has been read. What you have written and not sent belongs to `Prompt` in
`ui/app.py` (`own`, `unsent`), and for the agents that are not on screen to `app.drafts`; whatever puts another text into the box goes through it.

- `user {session, text}` steers it, wakes it and makes it go on after a pause or a failure. The agent that started it is
  told what you wrote. `agent.stop` ends it and what it started.
- `stop` ends its turn, or keeps it from beginning. It has not reported then, so it is `paused` until it gets a message from you or another
  agent, or until something wakes it that it had started; with `hold: true` only a message does.
- When a conversation is continued, its agents are back, too, with their reports, and sleep until they get a message. `agents.jsonl` in the
  session folder of the agent that started them says how they stood. One that was at work or had not begun when lane ended counts as stopped.
  With its next step the agent reads what it was not told of them.
- Any agent can write to any other: `me.agents["name"]` finds those it did not start, too, and `me.parent` is the one that started it.
  A report goes only to the one that started the agent, so `wait()` is an error for all others. When an agent writes while a cell waits in
  `wait()`, the cell goes on in the background, so that the question can be answered. Agents of an embedded lane see only their own family.
- Tags are words an agent gives to those it starts: `agent(task, tags=["review"])`. They select:
  `me.agents.tagged("review")` in Python, `@#review text`, `/agents #review` and `/stop #review` in the interface. In the list, two or more that one
  agent has started with the same tag (the first, if they have several) share a line. Agents without a tag always have a row of their own.
- `ask` with `free: true` comes from an agent, and any text is an answer. Without it lane itself asks, about MCP servers or a
  permission: only a choice counts, or any text if there are none, and `null` means no. It is answered only in the conversation where it stands: that of its
  `session`, or without one the conversation that is on screen when it comes. `stop` withdraws the questions of the agent it is for.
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
  once with uv. A worktree uses the `.venv` of the project, with its own code first.
- Folders, libraries and forks for new agents must be in the project, also after following links; the new session copies them itself, so
  it gets only what it may read. No `mcp.add`; with `on` there is.
  The supervisor follows no links when it writes logs, with and without a sandbox.
- If it cannot be had (no bwrap, no user namespaces, a project that contains the home folder), lane does not start.
- Not limited: memory, processor time, disk space.
