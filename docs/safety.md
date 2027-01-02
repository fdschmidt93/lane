# Safety

Agents run with your permissions.

| | Agents write | and see |
|---|---|---|
| without a sandbox | everywhere | everything |
| `--sandbox on` | only in the project | everything |
| `--sandbox closed` | only in the project | only the project, without a network |
| `--sandbox readonly` | nothing | only the project, without a network |

The sandbox needs Linux and `bwrap` (the package `bubblewrap`). Each `lane` here keeps what you chose; `--sandbox off` ends it.

Conversations lie in `.lane/s`, with all that agents have read. Git leaves that out, but what packs or copies the whole folder takes it along.

## What a project brings

lane asks before something runs that neither you nor your agent has asked for. The first time in a project it lists what that brings for lane and would run by
itself: plugins, MCP servers, settings, models, old conversations. Most bring nothing, and then there is no question.

- After a yes nothing there asks again. After a no, agents work without it and on lane's own Python. `/trust` and `/trust off` change it.
- `lane run`, editors and programs cannot ask. They leave such things out and say so.

What you or your agent do ask for is done: `lane add`, an MCP server that the agent connects. There are two exceptions, which ask:

- with a sandbox, each server that is defined in the project or by an agent, as it runs outside of the sandbox
- any server that wants a key of yours which agents do not get

An agent's Python is that of the folder, started at once as `uv run` would. So start lane where you would also run the tests, or with `--sandbox closed`.
Without a sandbox all this guards against what a project brings, not against an agent that means harm.
