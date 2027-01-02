# Extending lane

What an agent or you can do is ordinary Python, and counts as soon as it is saved. The simplest way is to ask: "make me a command that …".

| What | For this agent | For the project | For all projects |
|---|---|---|---|
| Tools, hooks, commands | `.lane/s/<agent>/plugins/` | `.lane/plugins/` | `~/.config/lane/plugins/` |
| Interface: rendering, keys, panels, colours | | `.lane/ui/` | `~/.config/lane/ui/` |
| Libraries to import | `.lane/s/<agent>/lib/` | `.lane/lib/` | `~/.config/lane/lib/` |
| Skills | | `.agents/skills/NAME/SKILL.md` | `~/.agents/skills/NAME/SKILL.md` |
| Instructions | | `AGENTS.md` | `~/.config/lane/AGENTS.md` |

The functions of an agent, such as `edit`, `bash` and `agent`, are in `.lane/s/<agent>/kit.py`, which it has read and may change.

## A hook

```python
from lane.api import Block, ask, hook

ASK = "git push", "uv add", "uv publish"


@hook("shell")
def guard(script: str) -> None:
    """Some commands need your yes, whoever runs them."""
    if any(x in script for x in ASK) and ask(f"Run {script.strip()}?", ["yes", "no"]) != "yes":
        raise Block("the user said no")
```

## A command

Saved as `~/.config/lane/plugins/review.py`, this adds `/review` to all your sessions:

```python
from lane.api import command, wake

@command("review")
def review(args):
    "review what has changed: /review [what to mind]"
    wake(f"Review `git diff`. {args}")              # begins a turn with it; a returned text is only shown to you
```

## The interface

`/skill ui a monitor for my kubectl jobs` has the agent write one; [the skill](../src/lane/skills/ui/SKILL.md) says how. To try a plugin without a real model,
`lane.fake` has one that says and does what you tell it.

## Skills

`/skill NAME words` sends its text with your words, and the signatures of its library if it has a folder `lib/`. `/skill words` sends the list of all, from which the
agent reads what it needs; `/skill` shows it to you. Agents do not hear of skills otherwise. These come with lane:

| | |
|---|---|
| [`guide`](../src/lane/skills/guide/SKILL.md) | shows how to work with an agent, in your own project; for the interface there is `/tour` |
| [`compose`](../src/lane/skills/compose/SKILL.md) | longer work: the agent builds small functions and uses them again, and tests and long jobs run in the background |
| [`delegate`](../src/lane/skills/delegate/SKILL.md) | agents build, others check, and only what stands comes back; also a survey of a whole project |
| [`distill`](../src/lane/skills/distill/SKILL.md) | reads past sessions for what went wrong again and again, and makes libraries and notes of it for later ones |
| [`visuals`](../src/lane/skills/visuals/SKILL.md) | charts and pages |
| [`ui`](../src/lane/skills/ui/SKILL.md) | plugins for the interface |
| [`report`](../src/lane/skills/report/SKILL.md) | when lane itself fails: finds the cause in `.lane/s/lane.log` and drafts an issue. Nothing is sent before you have read it |

## Instructions

`AGENTS.md`, or `CLAUDE.md` where there is none, is read from `~/.config/lane/` and from each folder between the top of the repository and where you started lane.
Those of folders below, of other programs (`~/.claude`, `~/.codex`) and files that they name with `@` are not read.

## Plugins of others

| | |
|---|---|
| `lane add github.com/someone/lane-kubectl` | gets it and says what it brings; the same again updates it |
| `lane add ./folder` | uses a folder where it is |
| `lane remove NAME` | |

Such a repository has some of the folders `plugins/`, `ui/`, `providers/`, `skills/` and `lib/`.

- Coming from pi: [from-pi.md](from-pi.md), with ported examples in `examples/`
- Inference, evals and a cluster: [examples/ml](../examples/ml/README.md)
- MCP servers: [mcp.md](mcp.md)

## Compaction

When a conversation gets long, the agent notes down goal, decisions, open work and a map of the places that matter. That and a digest of what was said take the
place of the old part; `me.history` keeps everything. If the notes fail, nothing is changed. Only a conversation that the model no longer takes is shortened
without them, if the model you had before cannot write them either. The hooks `compact.ask` and `compact.notes` change what it asks itself and what is always put in;
`on("compact.done")` runs afterwards, with the tokens `before` and `after`.

For work over days, [plan.py](../examples/plugins/plan.py) keeps a plan in front of the agent: at a size you choose it is asked to bring the file up to date and to
shorten its conversation itself. The file, as it then is, stands at the beginning each time, whoever shortens.

## Your project's Python

If the project has a `.venv`, sessions run on it through `uv run --no-sync` with IPython added on the side, so nothing in the project changes and your packages are
importable. That needs `uv` in PATH, and Python 3.10 or newer in the project. Without one, a plain environment is used.
