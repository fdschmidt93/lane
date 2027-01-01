# Changing lane while it runs

What you change counts for your session. Agents that you start from then on begin with copies of your kit.py, lib/ and live/, not of plugins/ and ui/.
A changed file is loaded before your next cell; if that fails, the version before it stays and you are told why.

| To change | Edit |
|---|---|
| the functions in your prompt | `me.folder / "kit.py"` |
| functions of your own, to import | lib/ in `me.folder`, which get lane's with `from lane.api import bash, me`; for later sessions `.lane/lib` (this project) or `~/.config/lane/lib` (all) |
| a module of lane | the copy that `me.copy_of("turn")` makes; delete it to go back |
| what happens before and after commands, calls and messages | plugins/ in `me.folder`, see hooks.py; for all agents, also those that you start: `.lane/plugins` (this project) or `~/.config/lane/plugins` (all) |
| the user's screen | ui/ in `me.folder`, `.lane/ui` or `~/.config/lane/ui`; read ../skills/ui/SKILL.md first |

The modules, in this folder:

- turn.py: the tool, turns and settings
- attention.py: what wakes you, and with which words
- prompt.py: the system prompt; compact.py: compaction
- jobs.py: commands and background jobs; cells.py: how cells run; hints.py: hints after errors
- files.py, versions.py: `edit()` and `write()`
- agents.py: `agent()`; display.py, tables.py, pictures.py: `show()`
- me.py: `me`; libs.py: how kit.py, copies and libraries are loaded; skills.py; mcp.py

`../core/` is fixed for a session: loop.py is the event loop, supervisor.py makes the calls to models.

    write(me.folder / "lib/tests.py", source)          # then: from tests import failing
    path = me.copy_of("attention")                     # then edit(path, …)
    edit(me.folder / "kit.py", "def show(", "def failing(*tests: str) -> dict[str, str]: …\n\n\ndef show(")
