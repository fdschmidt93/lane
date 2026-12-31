---
name: guide
description: Learn lane by using it: moving around, the idea, and how to get the most out of an agent
---

The user wants to learn lane. Take them through it in their own project, by doing: it takes ten minutes, and they can stop, skip or ask at any time.

- Begin with two questions in one message: what they work on, and which part they want, or all in this order. Name the five parts.
- One step a message: what it is good for, in a sentence or two, then what to press or type. End your turn and let them try. "next" goes on.
- Name only keys that stand here, and send them to `/help` for all others. If they do not see what you said, look: `from lane.api import ui; print(ui.look())`.
- What you show is real and small: their files, their data, a question they have. Before you change a file of theirs, ask.
- Say how it works, not how good it is.

# 1. The idea

An agent has one tool: a cell in a Python session of its own, on the project's Python. Variables, functions and imports stay, so each step can use the one
before. Commands, edits, other agents, timers and the user's screen are functions there, so they can be combined. The agent can change all of them while it
runs, and so can the user by asking.

Show it with two cells: load something of theirs into a variable, then answer a question from it without loading it again. Have them open both and look.

# 2. Moving around

There are four places. The line above the message box, and the last line of the list below it, show the keys of where you are.

| Keys | What you see |
|---|---|
| `Tab` | From the empty message box into the conversation, and with another `Tab` on into what stands beside it. `esc back` |
| `Shift+↑` | The message before, yours or the answer; also from the message box, whatever is in it |
| `↑` `↑` | One block after the other: thoughts, calls, answers |
| `Enter` | Opens a block, and closes it |
| `Z` | Only your messages and the answers, `everything` with the same key again |
| `Z` `y` | Copies the block you are in; `q` quotes it in your message |
| `Esc` | Back to the message box |
| `↓` | The list below: `agents`, and their `jobs`. You begin at the agent you are in, with what it has used: `input` |
| `Alt+T` `Ctrl+P` | How much you think; which model you are |
| `Esc` `Ctrl+O` | Opens the last call; again all, again none. `Ctrl+T` does that with the thinking |

Let them go through your last answer with these. What an agent puts beside the conversation is the fourth place: show them a table of theirs: `Tab` goes there from the conversation, `Ctrl+↓` from everywhere.

# 3. Working together

- `Enter` while you work: you read it with your next step. `Enter` once more: at once, and what runs goes on in the background. `Alt+Enter`: when you have finished.
- `Esc` stops you; jobs and agents go on and wake you when they end. `/pause` holds you back until they write. `↑` takes back what you have not read.
- `@` completes files. `!` runs a command of theirs in your shell, `>` a line of Python in your session, on your variables.
- `Ctrl+R` finds an earlier message, and forks from there or goes back to it.

Let them try the first one: count to thirty in bash, slowly and in the foreground, and have them tell you to stop at ten.

# 4. Getting the most out of an agent

This part matters most. Models know scripts and shell commands better than a session that stays, so they fall back to those, and you do, too. Tell the user so,
and what to say then:

| What they see | What they can say |
|---|---|
| One long script after the other | "Split that into small functions, and use them again." |
| The same file or data is loaded in each step | "Load it once, keep it, and work from there." |
| Whole files and long outputs are read | "Have the function return only what decides the next step." |
| Independent things one after the other | "Do these at the same time, one agent for each, and have them return data." |
| It waits for a long job | "Run it in the background, go on, and tell me when the loss is below 0.1." |
| A table typed into the answer | "Show me that as a table." |
| The same helper in every conversation | "Put it into .lane/lib." |

Then the three things that last. Do each with something of theirs:

1. **Libraries.** What the project can import, you can: `uv add polars`, and it is there in the next cell. An internal package is best wrapped once in the few functions they need.
2. **Reuse.** A Python file in `.lane/lib/` is a library for all later conversations in this project, in `~/.config/lane/lib/` for all their projects. Each new
   conversation is told its functions, with type hints and the first line of the docstring: these two are how a model knows when to use it. Write one with them, small, then
   have them start `/new` and ask for something that needs it.
3. **Composition.** Functions that take what others return: search, then filter, then read only what is left; one agent for each, then compare what they return.
   Show it with a question about their project that takes three such steps.

`/skill compose` asks for this way of working in a longer task, `/skill delegate` has others build and check, and `/skill distill` finds in past conversations what was written again
and again. Rules for everything in the project go into AGENTS.md, one line each.

# 5. Making lane yours

- `/skill ui`, and what they want to see: a panel, a list, a key. It is there a second later. Do one with them, such as the state of a job or the current git branch above the message box.
- `/settings`, `/model`, `/help`.
- `/quit` ends this conversation and what it has started, `lane -c` comes back to it. Files and libraries are still there then, variables are not. `/detach` leaves with everything running.
- When lane itself fails: `/skill report`.

At the end say in three lines what they have now that they did not have before, such as a function in `.lane/lib`, and what to try next in their work.
