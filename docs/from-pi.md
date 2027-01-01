# Moving pi extensions to lane

A pi extension is a TypeScript function that gets `pi`. A lane plugin is a plain Python module: what it registers at the
top is active, and saving the file updates it in place. Put files in `~/.config/lane/plugins/`, or in `.lane/plugins/`
of a project you trust; things that draw go in `ui/` beside it, model providers in `~/.config/lane/providers/`. An agent
puts its own in `plugins/` and `ui/` of its session's folder; those that it starts do not get them.

A plugin is one `*.py` file, no folder. Its name must not be that of another module, or it is not loaded. You see at once
that a plugin does not load, and the agent hears of it with its next step. What several of them share goes into a file whose name begins with `_`, which they import; no other plugin folder
may have one of the same name. If two make the same command, the newest one runs, but never that of a package instead of yours; a plugin with
`/help` or another command of the interface is not loaded either, as these can only be replaced in `ui/`.

Copy pi's `models.json` to `~/.config/lane/` or to `.lane/` of a project you trust: it means the same there. So do API keys in `auth.json`
(but not `env` beside a key) and the settings `defaultProvider`, `defaultModel`, `defaultThinkingLevel`, `compaction`, `retry`,
`enabledModels`, `externalEditor` and `shellCommandPrefix`, which `/settings` shows and changes; [settings.md](settings.md) has all.
`theme` has other names here. `AGENTS.md` or `CLAUDE.md` are read too. What differs:

- lane speaks `openai-completions`, `openai-responses`, `anthropic-messages` and `google-generative-ai`. It leaves out a model with
  another `api` and says so. pi's providers `amazon-bedrock`, `azure`, `cloudflare-ai-gateway`, `github-copilot`, `google-ai-ultra`,
  `google-vertex`, `mistral`, `openai-codex`, `radius` and `typesafe` are not built in.
- Models that make images, classifier models, `inputLimits`, `promptCache` and the long cache retention are accepted and have no effect.
- `compaction` makes a digest of the old part without a model. It never keeps more than half of what fits before it starts, or a
  small window would soon be full again. If you do not set `reserveTokens`, it is at most a quarter of the window.
- With a mistake in `models.json` only that entry is left out, not the whole file. DeepSeek's own prices are halved outside its peak
  hours, unless you set a `cost`.
- `zai` is the GLM Coding Plan, as in pi; `zai-api` is lane's own name for the same models paid by use.

MCP servers are set up as in pi: `lane mcp add`, `lane mcp list`, the screen `/mcp`, and `mcp.json` in the same format, which you can copy to `~/.config/lane/`.
[mcp.md](mcp.md) says more.

Skills (`SKILL.md`) are called with `/skill name words`, in pi `/skill:name words`; `Tab` completes the name. The text comes with your message, also in `@agent /skill …`,
`agent("/skill … ")` and `lane run "/skill …"`. Unlike in pi the system prompt does not mention skills. Instead `/skill Use "unslop" and
"ui" to …` sends the list of all with your words, as no skill has that name, and the agent reads the ones it needs; `/skill` alone shows you the list. They are found in `.agents/skills` and `.claude/skills` of the project, of the folders above
it up to the repository and of your home folder, in `skills` of `.lane` and `~/.config/lane`, and in the folders of the setting `skills`. lane brings `compose`, `delegate`, `distill`, `report`, `ui` and `visuals`. A skill may have a library in its folder `lib/`: it can always be imported, but the agent hears of it, with its signatures, only when you call the skill. One in `~/.config/lane`, in a package, or in `.lane` of a project you trust can also bring plugins of the interface, in its folder `ui/`.

`/` and `@` in the message box list commands and files as in pi. The `@` of a file you choose goes away, though, and `Shift+Tab`
puts its absolute path into the message.

## Events and hooks

In pi one `pi.on` both observes and changes. Here `@on` observes and `@hook` changes.

    pi.on("input")                    @hook("input") def f(text)          return new text, or raise Block("shown to the user")
    pi.on("tool_call")                @hook("tool.call") def f(call)      call["name"], call["args"]; raise Block("reason")
      … for bash commands             @hook("shell") def f(script)        %%bash cells, bash() and bg()
      … for write and edit            @hook("write") def f(path)
    pi.on("tool_result")              @hook("tool.result") def f(text, call)
    pi.on("before_agent_start")       @hook("prompt") def f(text)         the system prompt, for a new or shortened conversation
    pi.on("context")                  @hook("context") def f(messages)
    pi.on("before_provider_request")  @hook("request") def f(body)        before it is turned into the provider's format
    pi.on("session_before_compact")   @hook("compact") def f(messages)    return a shorter list; compact.ask and compact.notes add to lane's
    pi.on("agent_start")              @on("turn.start")
    pi.on("agent_settled")            @on("turn.end")                     e.report, e.stopped
    pi.on("tool_execution_end")       @on("tool.done")                    e.name, e.ok, e.seconds
    pi.on("session_start")            top level of the module

As in pi, a guard (`tool.call`, `shell`, `write`) of a plugin that crashes blocks the call. So does one that you stop with `Esc`,
also while it asks you something; the next call is guarded as before. If its file can no longer be loaded, all that it guards is blocked until it is repaired. What you run
yourself with `!` or `>` is only blocked if the guard says no.

## What pi and ctx offer

    pi.registerTool                   a function: list it in __all__ and the agent is told about it. add_tool(f) if it
                                      really must be a declared tool
    pi.registerCommand                @command("name") def f(args): "help"      returned text is shown
    pi.registerShortcut               @key("ctrl+t", "help") in a ui plugin
    pi.registerMcpServer              mcp.add("name", url=…) or command=[…]
    pi.registerProvider               register_provider("name", {…same fields…}) in providers/
    pi.registerMessageRenderer        @render("kind") in a ui plugin; send with block("kind", …), and hold("text") if
                                      the agent should read it too
    pi.sendUserMessage                wake("text"); without starting a turn: hold("text")
    pi.exec                           bash("…")                            stdout as a str, .stderr, .returncode
    pi.events                         emit("name", key=value) and @on("name")
    pi.appendEntry                    a module variable while it runs; to outlive a restart a file in lib.parent, the
                                      session's folder (from lane.api import lib)
    ctx.ui.notify                     notify("text")
    ctx.ui.confirm, select, input     ask("question", ["yes", "no"]), ask("question") (from lane.api import ask)
    ctx.ui.setStatus                  ui.status("text")
    ctx.ui.setWidget, setFooter       ui.set("name", data) here, @panel("name", where) in a ui plugin
    ctx.ui.custom                     a Textual screen: app.push_screen(…) in a ui plugin
    ctx.abort                         turn.stop()
    ctx.compact                       compact.compact(about="")

Pictures: `Ctrl+V` pastes a screenshot, `@plot.png` in a message sends a file, and a figure that a cell returns or shows goes to you and to the model, if `input` of its entry in `models.json` has `"image"`. kitty and ghostty draw them.

Not there: pi's OAuth logins for subscriptions. In place of `/tree`, `/fork` and `/resume` there is one screen, `Ctrl+R`, also as `lane -r`: see [History](using.md#history).

Subagents have no types, chains or limits: `agent("task", tags="review")` starts one with everything you have, and a plan of
several is Python. Tags take the place of phases and groups. `↓` in the message box opens the list.

## Examples

`examples/` holds ports of pi's permission-gate, protected-paths, input-transform, notify, todo and registerProvider;
`tests/` runs them. The todo list shows the difference best: 304 lines there, about 60 here.
