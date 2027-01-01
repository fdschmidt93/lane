"""Does lane work as others install it, without the packages for working on it? Run with the Python of an installed one: one run with a made-up model."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import lane
from lane.fake import Fake

here = Path(tempfile.mkdtemp())
for folder in ("home", "project"):
    (here / folder).mkdir()
model = Fake({"*": [{"python": "print(6 * 7)"}, "it is 42"]})
env = os.environ | {"LANE_HOME": model.home(here / "home"), "LANE_NO_DESKTOP": "1"}
out = subprocess.run(
    [Path(sys.executable).with_name("lane"), "run", "go"],
    cwd=here / "project",
    env=env,
    stdin=subprocess.DEVNULL,
    capture_output=True,
    text=True,
    timeout=120,
)
print(lane.__file__, out.stdout, out.stderr, sep="\n")
sys.exit(out.returncode or "it is 42" not in out.stdout)
