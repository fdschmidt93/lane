"""An agent harness that can be built into anything: lane.run(task), lane.open(folder), lane.web(folder). See docs/embedding.md.

    reply = lane.run("Which tests are slow, and why?", "path/to/project")

Many at once, such as a batch or a benchmark: from one program they share one lane and most of their memory. Each has a process and a
conversation of its own, in its own folder, and all conversations are kept in runs/.lane. help(lane.open) lists the options.

    replies = await asyncio.gather(*(lane.arun(task, cwd=folder, home="runs", maxAgents=64) for task, folder in jobs), return_exceptions=True)

Sessions of agents import this package too, on the project's own Python, so nothing is imported before it is used.
"""

_EMBED = ("Agent", "AsyncAgent", "Failed", "Reply", "TimedOut", "aopen", "arun", "open", "run")


def __getattr__(name: str) -> object:
    from importlib import import_module

    if name in _EMBED:
        return getattr(import_module("lane.embed"), name)
    if name == "web":  # the module itself can be called, see there
        return import_module("lane.web")
    raise AttributeError(f"module 'lane' has no attribute {name!r}")
