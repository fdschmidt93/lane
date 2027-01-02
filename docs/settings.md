# Settings

`/settings` shows and changes them. They are stored in `~/.config/lane/settings.json` for you and in `.lane/settings.json` for a project,
where they count once you trust it (`/trust`) and more than yours. The command line counts more than both. The names are those of pi where
pi has the same thing. `"retry.enabled"` below stands for `{"retry": {"enabled": …}}` in the file.

The files may have `//` comments and trailing commas. `/settings` changes only the one value and leaves the rest as it is, also what lane
does not know. A list of only `"+name"` and `"-name"` in a project changes your list instead of replacing it. A wrong value is not used, and
lane says so; with one in `sandbox` or `spendingCap` it does not start. What you change in the files, or for all
projects in another one, counts when you come back to a lane that runs, when you open `/settings` there, and when lane starts again.

Those with a * are only for you; a project cannot set them.

This file is made from `src/lane/core/config.py` by `tools/make_settings.py`.

## Model and thinking

| Setting | Value | Default | |
|---|---|---|---|
| `defaultProvider` | a text |  | The provider of `defaultModel`. |
| `defaultModel` | a text | none | What conversations begin with; the one on screen changes, too. |
| `defaultThinkingLevel` | "off" or "minimal" or "low" or "medium" or "high" or "xhigh" or "max" | medium | How much the model thinks; in the conversation on screen, too. |
| `enabledModels` | a list of texts, ["…"] | `[]` | Names or patterns such as deepseek/*; ctrl+p goes through these. |

## Conversation

| Setting | Value | Default | |
|---|---|---|---|
| `compaction.enabled` | true or false | `true` | Before the model's memory is full, old turns move to a file and a digest stays. |
| `compaction.reserveTokens` | a whole number from 0 on |  | So many tokens stay free; the default is 16384, or a quarter of the context window if that is less. |
| `compaction.keepRecentTokens` | a whole number from 0 on |  | About so many of the last tokens stay as they are; the default is 20000. |
| `compaction.modelOverrides` | an object, {…} |  | The same for single models: `{"deepseek/deepseek-flash": {"reserveTokens": 100000}}`. |
| `contextFiles` | true or false | `true` | Agents get AGENTS.md or CLAUDE.md of the project and of your settings folder. Counts in new conversations. |
| `retry.enabled` | true or false | `true` | When the provider is busy or the connection breaks, for two minutes at most. If the provider wants a longer wait, lane stops at once and says so. At a limit the two minutes begin again whenever the model answers another agent. |
| `retry.maxRetries` | a whole number from 0 on | no limit | Stop after so many, even if the two minutes are not over. |
| `retry.baseDelayMs` | a whole number from 0 on | `2000` | The wait before the first of these tries, unless the provider names one. It doubles each time, up to 10 seconds, and may take up to twice as long, so that agents do not all come back at once. |
| `httpIdleTimeoutMs` | a whole number from 1 on | `600000` | A model call that brings nothing of a reply for so long has failed. |

## Agents

| Setting | Value | Default | |
|---|---|---|---|
| `maxAgents`\* | a whole number from 1 on | no limit | More wait for their turn. |
| `idleAgentSeconds` | a number of seconds from 0 on | `300` | Only the process of a finished agent ends; a message brings it back. |
| `freezeSeconds`\* | a number of seconds from 1 on | `600` | The Python of an agent does not answer during a long call into C code, such as `json.loads` of some GB. After 30 s the agent is shown as frozen; after this time its process ends, and with it all variables. `/restart` ends it at once, `Esc` once it is shown as frozen. |
| `python`\* | a text or a list of texts, ["…"] | the project's | A command that starts Python. Counts after /restart. |

## Safety

| Setting | Value | Default | |
|---|---|---|---|
| `sandbox`\* | "off" or "on" or "closed" or "readonly" | `"off"` | What agents can reach. Needs bwrap. `"off"`: all that you can. `"on"`: write only in the project. `"closed"`: also see nothing else, no network. `"readonly"`: closed, and write nothing. Counts when lane starts again. |
| `spendingCap`\* | a number of dollars from 0 on | none | For each run of lane; calls that could pass it wait until there is room or you raise it, those of scripts and editors are refused. /cap changes only this run. |
| `passEnv`\* | a list of texts, ["…"] | `[]` | Names of variables with model keys, such as OPENAI_API_KEY. Counts after /restart. |

## Display

| Setting | Value | Default | |
|---|---|---|---|
| `theme` | a text | `"terminal"` | The colours of the interface. `terminal` fits a dark and a light one. |
| `hideThinkingBlock` | true or false | `false` | Unless you open it with ctrl+t; else each thought is one line. |
| `timestamps` | true, false or a time zone that this computer knows, such as "Europe/Berlin" | `false` | When the turn began, at the right of your message or of what woke the agent. `true` takes the time zone of the computer on which lane runs. |
| `copyOnSelect` | true or false | `true` | Text that you select with the mouse is in the clipboard at once. |
| `externalEditor`\* | a text | $VISUAL, $EDITOR or vi | The command that ctrl+g and o start. |

## Tools and skills

| Setting | Value | Default | |
|---|---|---|---|
| `skills` | a list of texts, ["…"] | `[]` | Beside .agents/skills, .claude/skills and skills in your settings folder. |
| `shellCommandPrefix`\* | a text | nothing | Bash runs this first, such as shopt -s expand_aliases. |
