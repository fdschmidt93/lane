"""`lane tour`: lane itself in a folder that is thrown away, with a conversation that is there already and a model that is made up; cards.py explains it."""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from lane.core import config

# with a place to push to
REPO = """git init -q --bare ../origin; git init -q -b main; git remote add origin ../origin
git config user.name tour; git config user.email tour@localhost; git add -A; git commit -qm begin"""


def run() -> int:
    """Start it in this terminal, and delete all of it when you leave, however that happens."""
    from lane.tour.scene import FILES, Model

    for s in signal.SIGTERM, signal.SIGHUP:
        signal.signal(s, lambda *_: sys.exit(1))
    at = Path(tempfile.mkdtemp(prefix="lane-tour-"))
    home, project = at / "home", at / "project"
    (home / "ui").mkdir(parents=True), (home / "plugins").mkdir(), project.mkdir()
    for name, text in FILES.items():
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text(text)
    shutil.copy(Path(__file__).with_name("cards.py"), home / "ui/tour.py")
    shutil.copy(Path(__file__).with_name("guard.py"), home / "plugins/guard.py")
    from lane.skills.visuals.ui import _tg

    (home / "tgk").mkdir()
    (home / f"tgk/asked-{_tg.VERSION}").touch()  # charts as pictures only if you have tgk already
    if (yours := config.user_dir() / "tgk" / _tg.VERSION).is_dir():
        (home / "tgk" / _tg.VERSION).symlink_to(yours)
    model = Model()
    # lane's own Python is there already; the one of an empty folder would have to be made
    settings = {"python": shlex.quote(sys.executable), "defaultThinkingLevel": "high"}
    env = {**os.environ, "LANE_HOME": model.home(home, settings=settings, id="made-up")}
    env.pop("LANES", None)
    env["GIT_CONFIG_GLOBAL"] = os.devnull  # no keys, hooks or names of yours
    lane = [sys.executable, "-P", "-m", "lane.cli"]
    try:
        subprocess.run(["sh", "-c", REPO], cwd=project, env=env, check=False)
        return subprocess.run([*lane, model.first], cwd=project, env=env, check=False).returncode
    finally:
        subprocess.run([*lane, "stop"], cwd=project, env=env, capture_output=True, check=False)
        model.close()
        shutil.rmtree(at, ignore_errors=True)
