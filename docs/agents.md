# Agents

An agent starts others with `agent("review src/a.py")`. They work side by side and report to the one that started them. Each is a conversation like your own,
which you can open, write to and stop.

The line below the message box says which agents need you, have news or work. `↓` opens it as a list, with the jobs that run in the background:

| Key | On an agent | On a job |
|---|---|---|
| `Enter` | opens it; `←` in its empty message box comes back | opens its output in the place of the conversation; `Esc` comes back |
| `@` | writes to it | |
| `Delete` | stops it, then closes it | stops it, then closes it |
| `y`, `q` | copies its last answer; quotes it in your message | copies its output; quotes the end of it |
| a digit | answers its question | |
| `Tab` | goes to the next one that needs you | |
| `Shift+↑` `Shift+↓` | from group to group: agents, jobs, the pane | |
| `/` | searches all three, also by task and in what shares one line; `Esc` shows all again | |

`Delete` goes one step further each time. An agent that works is stopped, with those below it; a conversation of yours then sleeps: its process ends, and a message goes on with it. The next `Delete` closes it: it is in the list no more, and the history (`Ctrl+R`, `Tab`) opens it again. Its Python variables go with the process, which the key says before. Conversations that sleep share one line, `○ 3 asleep`, and `Enter` shows them. If a press would end a job or more than one agent, it says which, and a second one within 3 seconds does it.

## What an agent can build with them

Say that you want agents, and how many or for what: "review the modules in src with one agent each". Most models do not start any by themselves. The code is what the
agent writes then; you need not know it.

**A line of work for each part.** Each is fixed as soon as its review is done, whatever the others do:

```python
def care(part: str) -> str:
    bugs = agent(f"Review {part}. For each bug: file, line, what", tags=["review"], returns=list[dict]).wait()
    return agent(f"Fix these, each with a test: {bugs}", tags=["fix"]).wait() if bugs else "clean"

for p in parts: bg(care, p)        # wakes the agent with each result
```

**Independent answers.** Three look for the cause without knowing of each other, and the agent reads only where they differ:

```python
causes = [agent("Why does test_reload fail only on CI?", returns=Cause) for _ in range(3)]
[c.wait()["what"] for c in causes]
```

| | |
|---|---|
| `fork=me`, `fork=scout` | it begins with the whole conversation and the variables of that agent |
| `agents=[a, b]` | these report to the new one: so a tree grows from below |
| `returns=list[dict]` | its result is data of this type |
| `worktree=True` | it works on a git branch of its own; `a.diff()` shows what it changed |
| `a.tell(…)`, `a.ask(…)` | write to it; ask it something. A finished one works again |
| `a.on("turn.end", f)` | run `f` here when that happens there |
| `a.parent = b`, `a.stop()` | it reports to another one; it ends, with all below it |

There is no limit on how many work, or how deep the tree is, unless you set `maxAgents`. `/skill delegate` has the recipes for hard tasks: agents build, others check, and only what
stands comes back.

## Keep an eye on another agent

One conversation can follow another without disturbing it. In the one that watches:

```python
main = me.agents["main"]
main.on("turn.end", lambda e: wake(e.report), status="failed")
main.on("compact.done", lambda e: wake(f"{e.of} was compacted: {e.before} → {e.after} tokens"))
```

The functions run in the agent that wrote them, so `wake()` wakes that one. `main` gets no message and has no turn for it. Besides [the events of lane](extending.md)
it can send its own: what it does with `emit("epoch", n=3, loss=0.2)`, `main.on("epoch", f)` hears. In a file in `plugins/` they are back after a restart. A process that
hangs or has ended sends nothing; `main.status` says so.

## Write to several

| At the beginning of a message | goes to |
|---|---|
| `@tests use python 3.12` | the agent `tests` |
| `@tests @docs …` | both |
| `@all …` | all below this conversation that have not finished |
| `@#review …` | those of them with the tag `review` |

From a shell, `lane @tests use python 3.12` does the same, and `git diff | lane @tests review this` sends the diff along. If the provider was away and a whole
team has failed, `@all go on` lets each go on where it was.

## Teams

Agents with the same tag, `agent("…", tags="review")`, share one line, `#review  2 working, 5 done`. Those that work or need you have a row below it; while more
than 12 of them work, only those that need you: they ask, are paused, or have failed and you have not seen it yet. `Enter` on the line shows them all.

What has finished folds into a last line, `✓ 14 finished`, once the list has shown it to you: agents, whole teams, and failures. `Enter` shows them again until
you close the list. They stay as they are; one that works again has its own line back.

## Questions

An agent that asks stands first in the line. Inside it the question is above the message box: write a number or your own answer. `Esc` stops the agent, and its
question goes with that; if it only asks in the background, `Esc` declines this one question. `/answer` shows all of a long one, and sends as an answer what begins with
`!`, `>` or `/`.

## Commands

| | |
|---|---|
| `/new [name]` | another conversation in this folder; `Ctrl+PgUp` and `Ctrl+PgDn` go from one to the next |
| `/close [names]` | closes them and their agents, as `Delete` does in the end |
| `/name docs` | gives the agent on screen another name, `/name tests docs` another one. What you write to the old name still arrives, and its folder in `.lane/s` stays what it is |
| `/pause [name]` | holds it back altogether until you write to it; `Enter` once more also those below it |
| `/stop`, `/restart`, `/agents [name]` | take names and tags, too. With `/pause` and `/restart`, `all` is also the agent you talk to |

What you stop yourself does not wake the agent you talk to: it reads of it with its next turn. One that works for another agent hears of it at once.
