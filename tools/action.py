"""The step of action.yml that runs `lane run` and hands on what comes out. Inputs are the variables LANE_…"""

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def inside(path: str) -> str:
    """A path in the workspace must not lead out of it: in a pull request it can be a link to something secret."""
    work, p = Path(os.environ["GITHUB_WORKSPACE"]), Path(os.path.abspath(path))
    if p.is_relative_to(work) and not p.resolve().is_relative_to(work.resolve()):
        raise ValueError(f"{path} is a link that leads out of the workspace")
    return str(p)


def lane(given: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """(exit code, result) of `lane run`."""
    schema, material = given["SCHEMA"], given["INPUT_FILE"]
    if schema and not schema.startswith("{"):
        schema = inside(schema)
    options = {
        "model": given["MODEL"],
        "schema": schema,
        "sandbox": given["SANDBOX"] or "closed",
        "cap": given["CAP"],
        "timeout": given["TIMEOUT"],
    }
    cmd = [
        sys.executable,
        "-P",
        "-m",
        "lane.cli",
        "run",
        "--json",
        "-v",
        f"-C{inside(given['DIRECTORY'] or '.')}",
    ]
    cmd += [f"--{k}={v}" for k, v in options.items() if v]
    with open(inside(material) if material else os.devnull, "rb") as f:
        p = subprocess.run([*cmd, "--", given["TASK"]], stdin=f, stdout=subprocess.PIPE)
    last = p.stdout.decode(errors="replace").rstrip("\n").rpartition("\n")[2]
    if last.startswith('{"kind": "result"'):
        return p.returncode, json.loads(last)
    return p.returncode or 1, {"error": "the agent did not start; the log of this step says why"}


def main() -> int:
    env = os.environ
    given = {
        k: env.pop(f"LANE_{k}", "").strip()
        for k in ("TASK", "MODEL", "INPUT_FILE", "SCHEMA", "SANDBOX", "CAP", "TIMEOUT", "DIRECTORY")
    }
    # settings and keys of this job only: on a machine of your own, those in the home folder are not for pull requests
    env.setdefault("LANE_HOME", str(Path(env["RUNNER_TEMP"], "lane-home")))
    env["PATH"] += f":{env['RUNNER_TEMP']}/uv/bin"
    mark = uuid.uuid4().hex
    print(f"::stop-commands::{mark}", flush=True)  # what the agent writes must not be a command to the runner
    try:
        code, r = lane(given)
    except (OSError, ValueError) as e:
        code, r = 2, {"error": f"{e.filename}: {e.strerror}" if isinstance(e, OSError) else str(e)}
    answer, error, cost = r.get("answer") or "", r.get("error"), f"{r.get('cost') or 0:.4f}"
    print(f"{answer}\n::{mark}::")
    if error:
        print("::error title=lane::" + error.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"))
    data = "" if r.get("data") is None else json.dumps(r["data"], ensure_ascii=False)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        for name, value in (("answer", answer), ("data", data), ("cost", cost)):
            f.write(f"{name}<<{mark}\n{value}\n{mark}\n")
    parts = ["### lane: not done" if code else "### lane", error, answer, f"<sub>${cost}</sub>"]
    with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        f.write("\n\n".join(x for x in parts if x) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
