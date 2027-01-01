"""No edits to some paths. After pi's protected-paths.ts (MIT)."""

from lane.api import Block, hook, notify

PROTECTED = [".env", ".git/", "node_modules/"]


@hook("write")
def protect(path: str) -> None:
    if any(p in path for p in PROTECTED):
        notify(f"Blocked write to {path}")
        raise Block(f"{path} is protected")
