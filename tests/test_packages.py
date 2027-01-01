"""`lane add`: plugins, skills and libraries of others, from git or a folder."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from lane.core import packages

GIT = {
    **os.environ,
    "GIT_AUTHOR_NAME": "a",
    "GIT_AUTHOR_EMAIL": "a@localhost",
    "GIT_COMMITTER_NAME": "a",
    "GIT_COMMITTER_EMAIL": "a@localhost",
}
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


def cli(tmp_path, *args):
    r = subprocess.run(
        [sys.executable, "-m", "lane.cli", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "LANE_HOME": str(tmp_path / "user")},
        timeout=30,
    )
    return r.returncode, r.stdout + r.stderr


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("github.com/x/y", ("https://github.com/x/y", "", "y")),
        ("github.com/x/y@v1.2", ("https://github.com/x/y", "v1.2", "y")),
        ("https://github.com/x/y.git", ("https://github.com/x/y.git", "", "y")),
        ("git@github.com:x/y.git", ("git@github.com:x/y.git", "", "y")),
        ("git@github.com:x/y@main", ("git@github.com:x/y", "main", "y")),
        ("ssh://git@host:22/x/y", ("ssh://git@host:22/x/y", "", "y")),
        ("ssh://git@github.com/x/y", ("ssh://git@github.com/x/y", "", "y")),
        ("https://me:tok@github.com/x/y.git", ("https://me:tok@github.com/x/y.git", "", "y")),
        ("https://tok@github.com/x/y@v1", ("https://tok@github.com/x/y", "v1", "y")),
        ("github.com/x/y@feature/a", ("https://github.com/x/y", "feature/a", "y")),
    ],
)
def test_addresses(text, want):
    assert packages.address(text) == want


def test_from_git(repo, tmp_path):
    url, there = f"file://{repo}", tmp_path / "user/packages/lane-kube"
    code, out = cli(tmp_path, "add", url)
    assert not code and "plugins/deploys.py" in out and "AGENTS.md" not in out and there.is_dir()
    assert "up to date" in cli(tmp_path, "add", url)[1]
    commit(repo, "two", **{"lib/kube.py": "def pods() -> int:\n    return 4\n"})
    (there / "lib/kube.py").write_text("mine")
    assert (
        cli(tmp_path, "add", url)[0]
        and cli(tmp_path, "remove", "lane-kube")[0]
        and (there / "lib/kube.py").read_text() == "mine"
    )
    (there / "lib/kube.py").write_text(FILES["lib/kube.py"])
    assert cli(tmp_path, "add", url)[0] == 0 and "return 4" in (there / "lib/kube.py").read_text()
    assert url in cli(tmp_path, "add")[1]
    assert cli(tmp_path, "remove", "lane-kube")[0] == 0 and not there.exists() and repo.exists()


def test_no_login_is_shown(repo, tmp_path):
    out = cli(tmp_path, "add", "https://me:ghp_SECRET@127.0.0.1:1/x/y.git")[1]
    assert "127.0.0.1:1/x/y.git" in out and "SECRET" not in out
    cli(tmp_path, "add", f"file://{repo}")
    there = tmp_path / "user/packages/lane-kube"
    git = lambda *a: (
        subprocess.run(["git", "-C", there, *a], capture_output=True, text=True, check=True).stdout
    )
    git("remote", "set-url", "origin", "https://ghp_SECRET@127.0.0.1:1/x/lane-kube")
    out = cli(tmp_path, "add")[1]
    assert "https://127.0.0.1:1/x/lane-kube" in out and "SECRET" not in out
    cli(tmp_path, "add", "https://127.0.0.1:1/x/lane-kube")  # as it was shown
    assert "ghp_SECRET@" in git("remote", "get-url", "origin")
    cli(tmp_path, "add", "https://NEW@127.0.0.1:1/x/lane-kube")
    assert "NEW@" in git("remote", "get-url", "origin")


@pytest.mark.parametrize("args", [["update"], ["update", "lane-kube"], ["remove"]])
def test_what_is_no_command_starts_no_agent(tmp_path, args):
    code, out = cli(tmp_path, *args)
    assert code == 2 and "the same again updates it" in out and f"lane -- {args[0]}" in out


def test_a_folder_is_used_where_it_is(repo, tmp_path):
    assert cli(tmp_path, "add", "./src/lane-kube")[0] == 0
    assert (tmp_path / "user/packages/lane-kube").resolve() == repo and cli(
        tmp_path, "add", "./src/lane-kube"
    )[0] == 0  # once more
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
    assert "kube.pods() -> int" in s.py(
        "from lane.live import libs; print(libs.index())"
    ) and "who work on the package" not in s.py("from lane.live import prompt; prompt.context_files()")
    assert Registry(user).find("own/m")["provider"] == "own"
    assert [str(Path(d).relative_to(user)) for d in packages.folders(user, "ui")] == [
        "ui",
        "packages/lane-kube/ui",
    ]


def test_your_command_counts_more_than_that_of_a_package(lane, repo, tmp_path):
    user = tmp_path / "user"
    (user / "plugins").mkdir(parents=True)
    (user / "plugins/mine.py").write_text(FILES["plugins/deploys.py"].replace("deployed", "my way"))
    packages.add(user, str(repo))
    s = lane(config={"userDir": str(user)})

    def deploy(where):
        s.wire.send("command", line=f"/deploy {where}")
        s.wait_for(lambda: any(where in str(b) for b in s.blocks.values()))
        return next(b["text"] for b in s.blocks.values() if where in str(b))

    assert "my way here" in deploy("here")
    theirs = repo / "plugins/deploys.py"
    theirs.write_text(theirs.read_text().replace("deployed", "anew"))
    s.py("1")
    assert "my way there" in deploy("there")
    (user / "plugins/mine.py").unlink()
    s.py("1"), s.py("1")
    assert "anew everywhere" in deploy("everywhere")


def test_what_you_have_committed_in_a_package_is_not_lost(repo, tmp_path):
    url, there = f"file://{repo}", tmp_path / "user/packages/lane-kube"
    assert cli(tmp_path, "add", url)[0] == 0
    commit(there, "mine", **{"lib/kube.py": "def pods() -> int:\n    return 5\n"})
    commit(repo, "two", **{"lib/other.py": ""})
    for args in (("add", url), ("remove", "lane-kube")):
        code, out = cli(tmp_path, *args)
        assert code and str(there) in out and "return 5" in (there / "lib/kube.py").read_text()
