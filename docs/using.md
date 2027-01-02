# Using lane

`?` or `/help` shows all keys, also those of plugins, and typing searches them. The line above the message box shows those of where you are.

## Start and leave

| | |
|---|---|
| `lane` | in your project: its conversations as you left them, with the last one open |
| `lane "fix the failing test"` | a new conversation with this message, also beside one that runs |
| `lane @main "also the docs"` | writes to an agent that runs, without opening anything |
| `lane -c "task"` | gives it to the conversation that you used last |
| `lane -r` | chooses one from the history |
| `lane tour`, or `/tour` | explains the interface in a made-up project, which is deleted afterwards |
| `lane ls`, `lane stop` | what runs here; end all of it |
| `uv tool upgrade lane` | a newer lane. One that runs goes on as it was until `/restart lane` |

| To leave | What happens |
|---|---|
| `/quit`, or `Ctrl+C` or `Ctrl+D` twice | ends what runs in the conversations of this window, except in those that another window has open. They stay listed and sleep until you write in them; `lane` opens them again, with the one that was on the screen. See [Agents](agents.md) for going from one to another and closing them |
| `/detach`, a closed terminal, a lost connection | everything goes on; `lane` returns to it |
| `/restart lane` | after an update: asks first, then starts all of lane again in its place. Conversations, agents at work, shell jobs and windows go on; variables, timers and functions in the background end. If the new lane does not start, nothing has ended |

What you have written and not sent is printed in the terminal when you leave.

A project has one lane, which each terminal in it joins. A project is a git repository, else the folder where lane was started, with all folders below it.
Two windows can show the same agent, or one a chart and the other the conversation: they share all but what you are typing, and `↑` takes back only what this window has sent.

## Write

| Key | |
|---|---|
| `Enter` | sends. While the agent works, it reads this with its next step |
| `Enter` again | it reads it now: it stops thinking, and what runs goes on in the background |
| `Alt+Enter` | it waits until the agent has finished, also a command |
| `Ctrl+J` | a new line |
| `↑` | takes back the last message that waits; brings back what `Ctrl+C` cleared |
| `Ctrl+Y` | brings back what `Ctrl+U`, `Ctrl+W` or `Ctrl+K` deleted |
| `Ctrl+G` | opens the message in your editor |
| `Esc` | stops the agent. What it has started goes on, and wakes it when it ends |
| `Ctrl+B` | sends a running call to the background |
| `Alt+T`, `Ctrl+P` | how much the model thinks; the next model |

Messages that wait stand below the conversation. `/pause` holds all of it back until you write again. After the end of lane, `lane` still has your
messages, but no command.

| At the beginning | |
|---|---|
| `/` | commands and skills. `Tab` completes, `Enter` runs |
| `!ls` | a command in the agent's shell |
| `>df` | a line of Python on the agent's variables. `> ` with a space begins a quote |
| `@tests` | writes to another agent, see [Agents](agents.md) |

`/btw question` asks something on the side: another agent, `btw`, knows this conversation and answers, while this one goes on with its work. `/agents btw`
opens it, `/close btw` closes it. It has what was said, not the variables.

### Files

`@` searches files by any letters of their path: `@uiapp` finds `ui/app.py`, and a bare `@` lists the last changed first.

- `Tab` puts the path into your message, `Shift+Tab` the absolute one. Nothing is read for it: the agent gets exactly what you see.
- What git ignores is left out, unless you go into its folder, as with `@results/`. `@~/`, `@../` and `@/` search elsewhere.
- Without an `@`, `Tab` completes a path anywhere in a message. In a `!` line, paths begin where the agent's shell is.

## Read

| Key | |
|---|---|
| `Tab` | from the empty message box into the conversation, or [what stands in its place](pane.md), and back |
| `↑` `↓` | from block to block |
| `Shift+↑` `Shift+↓` | from message to message, yours and the last answer to each; also from the message box |
| `Enter` | opens a block |
| `Z` | only the messages, the answers and what went wrong |
| `y`, `q` | copies the block; quotes it in your message |
| `/` | searches this conversation; `Enter` goes there |
| `s`, `S` | this block, or everything, without pictures: formulas and diagrams as they were written, charts in characters |
| `Ctrl+O`, `Ctrl+T` | opens the last call, then all, then none; the same for the thinking |
| `Esc`, `Ctrl+End` | back to the message box, and you stay where you read; to the end |

## History

`Ctrl+R` or `/history` opens it with your last message chosen. Typing searches, also with letters left out; `Ctrl+R` again goes to the one before or to the next match.

| Key | |
|---|---|
| `Ctrl+↑` `Ctrl+↓` | through your messages; `↑` `↓` `PgUp` `PgDn` through all |
| `Shift+↑` `Shift+↓` | scroll the message beside the list |
| `Enter` | takes the message into the one you are writing, an answer as a quote |
| `Ctrl+G` | goes there |
| `Ctrl+B` | rewinds to there, and asks first. Your message comes back into the box. Only the conversation is cut: files, variables, the pane, jobs and agents stay, and the history keeps all |
| `Ctrl+F` | forks: another agent goes on from there, with the files, variables and pane as they are now |
| `Tab` | all conversations of the project, also those that are not open; `Enter` opens one |

Long conversations are compacted by themselves. `/compact` does it now, `/compact words` says what to mind.

## All projects in one window

`lanes` lists the lanes that run on this computer, with what they do and who asks you something, and below them the folders in which you have used `lane`, with their conversations.

| Key | |
|---|---|
| typing | searches all folders below your home by parts of the path: `do pap` finds `~/docs/papers` |
| `Enter` | opens `lane` there |
| `←` | in the empty message box of a conversation: back to the list, and the lane goes on |
| `!` | your own shell in the same window; `lane` opens where you go |
| `Delete` twice | stops the chosen lane. The first says what runs there. Once more closes the folder, until you use `lane` there again |
| `Ctrl+C` | closes the list; all lanes go on |

## Your terminal

- **Notifications** say when an agent has finished, failed or asks something while you look elsewhere. Over ssh your terminal has to show them: kitty, foot,
  iTerm2, Ghostty and WezTerm do.
- **tmux**: `set -g focus-events on` and `set -g allow-passthrough on`; for `Shift+Enter` also `set -g extended-keys always` and
  `set -g extended-keys-format csi-u`.
- **herdr** over ssh: `delivery = "terminal"` under `[ui.toast]` in its settings, for notifications.
- **kitty**: `map shift+enter send_text all \x1b[13;2u` in kitty.conf, for `Shift+Enter`.
- **Ghostty** keeps `Ctrl+-` (undo), `Shift+Home`, `Shift+End` and `Ctrl+Shift+A` for itself: `keybind = ctrl+-=unbind` in its settings, and so on, gives them to lane.
- `Ctrl+B` is the first key of tmux and herdr themselves: press it twice there.
- Over ssh `Ctrl+V` pastes what you last copied in lane, and the key of your terminal, such as `Ctrl+Shift+V`, what is in your clipboard.
- `/theme` chooses the colours, `/theme NAME!` keeps them. `terminal` goes along when your terminal turns light or dark; every other one brings its own text and background.
