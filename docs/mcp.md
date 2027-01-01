# MCP servers

lane connects to [MCP](https://modelcontextprotocol.io) servers on this computer (stdio) and on the net (streamable HTTP).
Files, commands and options are those of pi: what pi's documentation says about `pi mcp`, `~/.pi/agent/mcp.json` and
`.pi/mcp.json` holds for `lane mcp`, `~/.config/lane/mcp.json` and `.lane/mcp.json`. [What differs](#other-than-in-pi) stands at the end.

## Quick setup

Add a local server, check the connection, then start lane:

    lane mcp add filesystem -- npx -y @modelcontextprotocol/server-filesystem .
    lane mcp list
    lane

A server on the net:

    lane mcp add docs --url https://example.com/mcp --bearer-token-env-var DOCS_TOKEN
    lane mcp add sentry --url https://mcp.sentry.dev/mcp
    lane mcp login sentry                                      # opens the browser

With `--local` or `-l` the server goes into the project's file:

    lane mcp add -l tools --env API_KEY='${TOOLS_KEY}' -- uvx tools-mcp

A lane that runs takes over what you change in the files or with `lane mcp`, also a sign-in: when an agent uses a server or you open `/mcp`.
Agents call the tools in Python: `mcp.docs.search(query="…")`; `print(mcp)` shows the servers, `print(mcp.docs)` its tools.

## /mcp

`/mcp`, also in `/settings`, lists the servers; those that need you come first. Enter opens one: there are its tools, the whole error, and what you can do,
such as sign in, reconnect, or turn it off. A change goes into the file that defines the server; "in this project" it goes into `.lane/mcp.json`,
as do later changes there. `/mcp login NAME`, and `logout`, `reconnect`, `enable` and `disable` in place of `login`, do it at once. Without the interface (`lane run "/mcp"`, editors) `/mcp` prints the state.

## The files

| File | |
|---|---|
| `~/.config/lane/mcp.json` | your servers, in all projects |
| `.mcp.json` | the project's, as Claude Code and others have it. if you trust the project, else lane asks before it connects one |
| `.lane/mcp.json` | the project's own for lane, only if you trust the project, see [Safety](safety.md#what-a-project-brings) |

If two have a server of the same name, the lower one in this table counts. An entry in `.lane/mcp.json` without `command`,
`url` and `type` changes only `enabled`, `exposure` and `toolExposure` of the server above it:

```json
{ "mcpServers": { "internal-tools": { "enabled": false } } }
```

A whole entry:

```json
{
  "mcpServers": {
    "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."], "cwd": "~/work" },
    "docs": {
      "url": "https://example.com/mcp",
      "headers": { "Authorization": "Bearer ${DOCS_TOKEN}" },
      "description": "Search and read the product documentation"
    }
  }
}
```

- On this computer: `command` (one program), `args`, `env`, `cwd`. `~/` at the beginning of a command, an argument or `cwd` is your home folder.
- On the net: `url`, `headers`, and `oauth` or `auth`, see below.
- Both: `description` (agents read it in their prompt), `timeout` (seconds without an answer or a sign of progress, 60 if you do not say),
  `enabled`, `exposure`, `toolExposure`, `protocol` (`"2026-07-28"`: only the new one), `type` (not needed).
- Values in `env` and `headers` may contain `${NAME}` from your environment, or be a whole `!command`, such as
  `"Authorization": "!echo Bearer $(gh auth token)"`. In `.mcp.json` it is as in Claude Code: `${NAME}` and `${NAME:-default}` everywhere, no commands,
  and `timeout` is in milliseconds, of which less than 1000 do not count.
  `$NAME` is the same as `${NAME}`, so write `$$` for a plain `$`, as in a password; not in `.mcp.json`.
- Names have letters, digits, `_` and `-`. A wrong entry is reported and left out; the others go on. While lane runs, a mistake changes nothing:
  a file that cannot be read, or the entry that is wrong, counts as it was before, and lane tells you which file and where.
  If a name stands there twice, the last one counts, lane tells you, and `lane mcp remove` takes out all of them.

`exposure` is `codemode`, `deferred`, `direct` or `hidden`: since agents in lane call all tools in Python, the first three mean the same,
and `hidden` keeps the tools from them. `toolExposure` sets it for single tools or patterns: `{"delete_*": "hidden"}`.

## Prompts

A server with prompts is a command of yours: `/linear triage lane` is the prompt `triage` of the server `linear`. After `/linear ` a list shows them and what
they take, such as `project [since]`; what is in brackets can be left out. The last argument gets the rest of the line, and quotes keep the words of the others together.
The conversation shows what you typed, and the agent reads the text of the prompt. A server that is not connected is connected first.
A command that has the name already comes first; then give the server another name.

## When a server asks for something

A question of a server stands above the message box in the conversation of the agent that called it, and only what you write there answers it. A form asks for
one field after the other, says what each takes, and refuses what the server would. If several agents use the server when it asks, and it does not say for which of them, the
question names them and stands in the conversation of each.
If it wants you to open a page, as to link an account, there is a quiet line under the message box:

    ? MCP linear  asks you to open github.com: Link your GitHub account

`↓` shows the whole address. Enter copies it and opens your browser if there is one on this computer, `Ctrl+X` only copies it, and Delete declines. Nothing is
opened before that.

## In an editor

With `lane acp`, the MCP servers of the editor come along: each conversation gets those that the editor names for it, and no other conversation does.
Their values are taken as they are, without `$VAR` or `!command`, and lane saves none of them. If another server has the name already, the editor's gets
a number, as in `linear-2`; one that is the same as in your `mcp.json` is used only once.

## Signing in

A server that wants OAuth needs nothing in the file. Below the message box you see `? MCP NAME  needs sign-in`; a click, or `↓` and `Enter`, opens its page, as
do `/mcp login NAME` and, in a shell, `lane mcp login NAME`.

If lane runs on another computer than your browser, such as a VM over ssh:

1. The address of the page is in your clipboard; `Ctrl+X` on the line copies it again. Open it in your browser and sign in.
2. The browser ends at an address that begins with `http://127.0.0.1` and does not load, as it means the VM. Copy that address.
3. Paste it into lane: into the field that is open below the message box, or wherever the cursor is. The agent does not get to see it.

If the clipboard does not reach your computer: `↓` shows the whole address below the message box, as text. The browser on lane's computer is `$BROWSER`, or else
that of the desktop.

Your clipboard is reached through the terminal (OSC 52). kitty, tmux and herdr need no setting for that; only if you use ssh inside of tmux, that tmux
needs `set -g set-clipboard on`. `logout` forgets the sign-in. The credentials are in `~/.config/lane/mcp-auth/`, for each name and address.

`oauth` helps with servers that need more: `clientId`, `clientSecret`, `callbackPort`, `callbackUrl`, `scope`, `clientName`,
`clientRegistration` (`auto` or `dcr`) and `authServerMetadataUrl`.

`"auth": {"provider": "NAME"}` sends the key that you have stored for a model provider with `/login`. It is only allowed in your own file, and with https.

## If something does not work

`lane mcp list` connects to all servers and shows each with its state, tools and errors as soon as it has answered; it ends with 1 if one of them does not work.
lane says once after its start what needs you, and `/mcp` shows why. What servers log is in `~/.config/lane/mcp.log`,
and what local ones write to stderr in `.lane/s/lane.log`.

## Other than in pi

- Programs get your environment without the variables that hold model keys; name one in `env` if a server needs it. Servers of `.mcp.json` get only `PATH`, `HOME` and the like.
- A server with resources has two more functions in Python: `mcp.docs.list_resources()` and `mcp.docs.read_resource(uri="…")`.
- `exposure` only decides between `hidden` and not hidden. The project's `.mcp.json` is read, too.
- Servers may ask you questions and to open a page (elicitation), their prompts are commands, and the old transport works with `"type": "sse"`.
- `clientRegistration: "cimd"`, `autoEnableCodemode` and `--no-mcp` are not there. In place of `pi.registerMcpServer` there is `mcp.add(…)` in Python, with which an agent connects a server for this run, or with `save=True` for all; only with a sandbox you are asked. An agent cannot take the name of a server that you or the project have.
- With a sandbox lane asks before it connects a server that `.lane/mcp.json` defines or changes, because agents can write that file.
