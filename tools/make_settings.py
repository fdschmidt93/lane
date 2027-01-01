"""Write docs/settings.md from src/lane/core/config.py, where all settings are described: python tools/make_settings.py"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
from lane.core import config

TEXT = """# Settings

`/settings` shows and changes them. They are stored in `~/.config/lane/settings.json` for you and in `.lane/settings.json` for a project,
where they count once you trust it (`/trust`) and more than yours. The command line counts more than both. The names are those of pi where
pi has the same thing. `"retry.enabled"` below stands for `{"retry": {"enabled": …}}` in the file.

The files may have `//` comments and trailing commas. `/settings` changes only the one value and leaves the rest as it is, also what lane
does not know. A list of only `"+name"` and `"-name"` in a project changes your list instead of replacing it. A wrong value is not used, and
lane says so; with one in `sandbox` or `spendingCap` it does not start. What you change in the files, or for all
projects in another one, counts when you come back to a lane that runs, when you open `/settings` there, and when lane starts again.

Those with a * are only for you; a project cannot set them.

This file is made from `src/lane/core/config.py` by `tools/make_settings.py`.
"""


def row(s: config.Setting) -> str:
    more = [
        s.help,
        *(f'`"{k}"`: {what}.' for k, what in s.choices.items() if what),
        f"Counts {s.counts}." * bool(s.counts),
    ]
    default = (
        s.empty if s.default is None else f"`{json.dumps(s.show(s.default) if s.choices else s.default)}`"
    )
    return f"| `{s.key}`{'\\*' * s.user_only} | {s.allowed.replace('|', '/')} | {default} | {' '.join(filter(None, more))} |"


def text() -> str:
    out = [TEXT]
    for group, settings in config.GROUPS.items():
        out.append(
            f"## {group.capitalize()}\n\n| Setting | Value | Default | |\n|---|---|---|---|\n"
            + "\n".join(map(row, settings))
            + "\n"
        )
    return "\n".join(out)


if __name__ == "__main__":
    (ROOT / "docs/settings.md").write_text(text())
