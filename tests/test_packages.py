"""`lane add`: plugins, skills and libraries of others, from git or a folder."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lane.core import packages

GIT = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@localhost", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@localhost"}
FILES = {
    "plugins/deploys.py": "from lane.api import command\n@command('deploy')\ndef deploy(args): return 'deployed ' + args\n",
    "lib/kube.py": "def pods() -> int:\n    return 3\n",
    "skills/roll/SKILL.md": "---\nname: roll\ndescription: roll back\n---\nRoll it back.",
    "ui/look.py": "",
    "providers/own.py": "register_provider('own', {'baseUrl': 'http://x', 'api': 'openai-completions', 'models': [{'id': 'm'}]})",
    "AGENTS.md": "for those who work on the package",
}


def commit(folder, message, **files):
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", message]):
        subprocess.run(["git", *args], cwd=folder, env=GIT, check=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src/lane-kube").mkdir(parents=True)
    commit(tmp_path / "src/lane-kube", "one", **FILES)
    return tmp_path / "src/lane-kube"


def cli(tmp_path, *args, says=""):
    r = subprocess.run([sys.executable, "-m", "lane.cli", *args], input=says, capture_output=True, text=True, cwd=tmp_path, env={**os.environ, "LANE_HOME": str(tmp_path / "user")}, timeout=30)
    return r.returncode, r.stdout + r.stderr


@pytest.mark.parametrize(("text", "want"), [
    ("github.com/x/y", ("https://github.com/x/y", "", "y")),
    ("github.com/x/y@v1.2", ("https://github.com/x/y", "v1.2", "y")),
    ("https://github.com/x/y.git", ("https://github.com/x/y.git", "", "y")),
    ("git@github.com:x/y.git", ("git@github.com:x/y.git", "", "y")),
    ("git@github.com:x/y@main", ("git@github.com:x/y", "main", "y")),
    ("ssh://git@host:22/x/y", ("ssh://git@host:22/x/y", "", "y")),
])
def test_addresses(text, want):
    assert packages.address(text) == want


def test_from_git(repo, tmp_path):
    url, there = f"file://{repo}", tmp_path / "user/packages/lane-kube"
    code, out = cli(tmp_path, "add", url, says="n\n")
    assert code and "plugins/deploys.py" in out and "AGENTS.md" not in out and not there.exists()
    assert cli(tmp_path, "add", url, says="y\n")[0] == 0 and there.is_dir()
    assert "up to date" in cli(tmp_path, "add", url)[1]
    commit(repo, "two", **{"lib/kube.py": "def pods() -> int:\n    return 4\n"})
    code, out = cli(tmp_path, "add", url, says="n\n")
    assert code and "+    return 4" in out and "return 3" in (there / "lib/kube.py").read_text()
    (there / "lib/kube.py").write_text("mine")
    assert cli(tmp_path, "add", url, says="y\n")[0] and cli(tmp_path, "remove", "lane-kube")[0] and (there / "lib/kube.py").read_text() == "mine"
    (there / "lib/kube.py").write_text(FILES["lib/kube.py"])
    assert cli(tmp_path, "add", url, says="y\n")[0] == 0 and "return 4" in (there / "lib/kube.py").read_text()
    assert url in cli(tmp_path, "add")[1]
    assert cli(tmp_path, "remove", "lane-kube")[0] == 0 and not there.exists() and repo.exists()


def test_a_folder_is_used_where_it_is(repo, tmp_path):
    assert cli(tmp_path, "add", "./src/lane-kube")[0] == 0
    assert (tmp_path / "user/packages/lane-kube").resolve() == repo and cli(tmp_path, "add", "./src/lane-kube")[0] == 0  # once more
    assert cli(tmp_path, "add", "./user")[0] and cli(tmp_path, "remove", "../x")[0]
    repo.rename(repo.with_name("moved"))
    assert f"lane-kube: {repo} is missing" in cli(tmp_path, "add")[1]
    repo.with_name("moved").rename(repo)
    assert cli(tmp_path, "remove", "lane-kube")[0] == 0 and (repo / "lib/kube.py").exists()


def test_what_it_brings_is_there(lane, repo, tmp_path):
    from lane.providers import Registry

    user = tmp_path / "user"
    packages.add(user, str(repo))
    s = lane(config={"userDir": str(user)})
    assert s.py("import kube; kube.pods()") == "3"
    s.wire.send("command", line="/deploy now")
    s.wait_for(lambda: any("deployed now" in str(b) for b in s.blocks.values()))
    assert "Roll it back." in s.py("from lane.live import skills; skills.find()['roll']['text']")
    assert "kube.pods() -> int" in s.py("from lane.live import libs; print(libs.index())") and "who work on the package" not in s.py("from lane.live import prompt; prompt.context_files()")
    assert Registry(user).find("own/m")["provider"] == "own"
    assert [str(Path(d).relative_to(user)) for d in packages.folders(user, "ui")] == ["ui", "packages/lane-kube/ui"]


def test_what_you_have_committed_in_a_package_is_not_lost(repo, tmp_path):
    url, there = f"file://{repo}", tmp_path / "user/packages/lane-kube"
    assert cli(tmp_path, "add", url, says="y\n")[0] == 0
    commit(there, "mine", **{"lib/kube.py": "def pods() -> int:\n    return 5\n"})
    commit(repo, "two", **{"lib/other.py": ""})
    for args in (("add", url), ("remove", "lane-kube")):
        code, out = cli(tmp_path, *args, says="y\n")
        assert code and str(there) in out and "return 5" in (there / "lib/kube.py").read_text()
