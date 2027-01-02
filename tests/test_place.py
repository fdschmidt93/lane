"""A name means the same file everywhere; and if the project, a worktree or a folder is gone, the work stops there and does not go on in another place."""

import json
import shutil
import subprocess

import pytest
from conftest import linux, pythons
from test_review_supervisor import cell, texts
from test_supervisor import Ui, start, until  # noqa: F401

from lane.core import config


@pytest.fixture
def s(lane):
    return lane()


def output(s):
    return [b["output"] for b in s.blocks.values() if b["kind"] == "tool"][-1]


async def talk(ui, s, text):
    n = texts(s).count("ok")
    ui.send("user", session=s.name, text=text)
    await until(lambda: texts(s).count("ok") > n)


# -- a folder that is gone -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["bash", "python"])
def test_a_script_whose_folder_is_gone_does_not_run(s, tmp_path, by):
    run = lambda script: s.run("bash", script) if by == "bash" else s.py(f"%%bash\n{script}")
    (tmp_path / "thesis.md").write_text("years of work")
    run("mkdir -p build; cd build; touch junk")
    shutil.rmtree(tmp_path / "build")
    out = run("rm -rf *; echo ran")
    gone = f"FileNotFoundError: the folder {tmp_path / 'build'} is gone. Nothing was run"
    assert out.startswith(f"[tool failed]\n{gone}") and len(out.splitlines()) == 2
    assert (tmp_path / "thesis.md").exists() and run("pwd") == str(tmp_path)  # as it said
    (tmp_path / "real").mkdir(), (tmp_path / "link").symlink_to("real")  # these are there
    run("cd link; mkdir ' a '")
    assert run("pwd; cd ' a '") == f"{tmp_path}/link"
    assert run("pwd; cd - >/dev/null; pwd") == f"{tmp_path}/link/ a \n{tmp_path}/link"


def test_python_in_a_folder_that_is_gone(s, tmp_path):
    (tmp_path / "f.txt").write_text("mine\n")
    s.py("import os, shutil; os.mkdir('out'); os.chdir('out'); shutil.rmtree('../out')")
    for code in "write('f.txt', 'x')", "edit('f.txt', 'mine', 'x')", "bash('rm -f *')", "show('f.txt')":
        out = s.py(code)
        assert "the folder that Python is in is gone. Nothing was done; os.chdir(" in out, code
    assert "could not look" not in s.py("open('f.txt')") and not [
        m for m in s.messages if "could not look" in str(m)
    ]
    assert (tmp_path / "f.txt").read_text() == "mine\n"
    s.py(f"os.chdir({str(tmp_path)!r})")
    assert "changed" in s.py("edit('f.txt', 'mine', 'yours')")


async def test_an_agent_whose_worktree_is_gone_stops_there(start):  # noqa: F811
    code = {
        "kid": [
            {"python": "write('b.txt', 'x')"},
            {"python": "%%bash\ngit stash; echo ran"},
            {"python": "bash('git stash')"},
            "ok",
        ]
        + [{"python": "%%bash\ncat a.txt"}, "ok"]
    }
    sup = await start(
        {
            "main": [{"python": "a = agent('go', name='kid', worktree=True)"}, "ok"],
            **code,
            "kid": ["ok", *code["kid"]],
        }
    )
    git = lambda script: (
        subprocess.run(script, shell=True, cwd=sup.root, check=True, capture_output=True, text=True).stdout
    )
    git(
        "git init -q . && echo one > a.txt && printf .lane > .gitignore && git add . && git -c user.name=a -c user.email=a@b commit -q -m x"
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "go")
    kid = sup.sessions["kid"]
    await until(lambda: "ok" in texts(kid))
    git("echo mine >> a.txt; git worktree remove --force .lane/trees/main-kid")
    await talk(ui, kid, "work")
    done = [b["output"] for b in kid.blocks.values() if b["kind"] == "tool"]
    assert len(done) == 3 and all(
        "is gone" in x and "git worktree add" in x and len(x.splitlines()) <= 2 for x in done
    ), done
    assert (
        (sup.root / "a.txt").read_text() == "one\nmine\n"
        and not git("git stash list")
        and not kid.root.exists()
    )
    assert "no diff: the worktree" in await cell(ui, s, "print(a.diff())")
    for _ in range(2):  # it says how to get it back, once however often it is tried
        ui.send("restart", session="kid")
        await until(lambda: kid.status == "failed" and not kid.running)
    assert [
        x
        for x in texts(kid, "notice")
        if "cannot start" in x and "git worktree add" in x and "Errno" not in x
    ] == [texts(kid, "notice")[-1]]
    git("git worktree prune; git worktree add -q .lane/trees/main-kid lane/main-kid")
    await talk(ui, kid, "and now")
    assert output(kid) == "one"


async def test_a_project_that_is_moved_while_lane_runs(start, tmp_path):  # noqa: F811
    sup = await start(
        {
            "main": [
                "ok",
                {"python": "write('a.txt', 'new')"},
                {"python": "%%bash\necho ran > a.txt"},
                "ok",
                "ok",
            ]
        }
    )
    (sup.root / "a.txt").write_text("one")
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "before")
    sup.root.rename(tmp_path / "moved")
    await talk(ui, s, "after")
    ui.send("bash", session="main", text="pwd > here", later=True)
    await until(lambda: len([x for x in texts(s, "notice") if "is not there (any more)" in x]) == 2)
    assert (
        not sup.root.exists()
        and (tmp_path / "moved/a.txt").read_text() == "one"
        and not (tmp_path / "moved/here").exists()
    )
    assert (
        len([x for x in texts(s, "notice") if f"cannot be saved: the folder {sup.root} is not there" in x])
        == 1
    )
    await until(lambda: not s.unread)  # nor does it run later
    assert (await ui.ask("set", session="main", project=True, settings={"theme": "x"}))[
        "error"
    ] and not sup.root.exists()
    (tmp_path / "moved").rename(sup.root)  # all is there again, also what was said meanwhile
    await until(lambda: not s.unsaved)
    await talk(ui, s, "back")
    said = [json.loads(x).get("content") for x in (s.dir / "messages.jsonl").read_text().splitlines()]
    assert [x for x in said if x in ("before", "after", "back")] == ["before", "after", "back"]


# -- one name, one file --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("python", pythons())
def test_after_chdir_a_name_is_the_same_file_everywhere(lane, tmp_path, python):
    s = lane(python=python)
    for d in "", "pkg/":
        (
            (tmp_path / "pkg").mkdir(exist_ok=True),
            (tmp_path / f"{d}conf.py").write_text(f"in = '{d or 'root'}'\n"),
        )
    s.run("bash", "true")
    assert (
        s.py("import os; os.chdir('pkg'); print(open('conf.py').read(), bash('cat conf.py'), end='')")
        == "in = 'pkg/'\n in = 'pkg/'"
    )
    assert s.py("%%bash\npwd; cd ..") == str(tmp_path / "pkg") and s.py("%%bash\npwd") == str(
        tmp_path
    )  # as with variables: what Python has changed since, else its own
    assert (
        "in = 'pkg/'" in s.py("show('conf.py:1')")
        and "in = 'pkg/'" in s.py("show('conf.py', 'c')")
        and "**hi**" in s.py("show('**hi**')")
    )
    assert s.py("print(edit('conf.py', 'in', 'on'))").startswith("pkg/conf.py: changed") and s.py(
        "write('conf.py', 'x = 1')"
    ).startswith("pkg/conf.py: written")
    assert (tmp_path / "conf.py").read_text() == "in = 'root'\n" and (
        tmp_path / "pkg/conf.py"
    ).read_text() == "x = 1\n"
    s.wire.send("show", path="conf.py")  # the user names files as they stand in the project
    s.wait_for(lambda: any(b.get("pane") == "conf.py" and "root" in str(b) for b in s.blocks.values()))


# -- a full disk ------------------------------------------------------------------------------------------------------------------

FULL = "import resource; was = resource.getrlimit(resource.RLIMIT_FSIZE); resource.setrlimit(resource.RLIMIT_FSIZE, ({}, was[1]))\ntry: {}\nfinally: resource.setrlimit(resource.RLIMIT_FSIZE, was)"


@linux
def test_a_file_is_whole_after_a_full_disk(s, tmp_path):
    """One that has another name, and a picture that is shown once more."""
    from test_pictures import png

    f, old = tmp_path / "f.txt", "first\n" + "line\n" * 5000 + "LAST\n"
    f.write_text(old), (tmp_path / "same.txt").hardlink_to(f)
    for room in -100, 5:
        assert "OSError" in s.py(FULL.format(len(old) + room, "edit('f.txt', 'first', 'the very first')"))
        assert f.read_text() == old
    s.py("edit('f.txt', 'first', 'the very first')"), s.py("edit('f.txt', 'line\\n' * 5000, '')")
    assert f.read_text() == (tmp_path / "same.txt").read_text() == "the very first\nLAST\n"
    assert f.stat().st_nlink == 2
    (tmp_path / "a.png").write_bytes(data := png(300, 300) + b"x" * 5000)
    assert "OSError" in s.py(FULL.format(1000, "show('a.png')"))
    s.py("show('a.png')")
    assert [f.read_bytes() == data for f in (s.dir / "images").iterdir()] == [True]


async def test_the_agents_of_a_copied_project_work_in_the_copy(start, tmp_path):  # noqa: F811
    """Also one with a worktree of its own, once git knows of the copy: until then a commit there would go to the original."""
    spawn = "a = agent('go', name='kid'); b = agent('go', name='tree', worktree=True)"
    sup = await start({"main": [{"python": spawn}, "ok"], "kid": ["ok"], "tree": ["ok"]})

    def git(script, at):
        return subprocess.run(script, shell=True, cwd=at, check=True, capture_output=True, text=True).stdout

    git(
        "git init -q . && echo one > a.txt && git add a.txt && git -c user.name=a -c user.email=a@b commit -q -m x",
        sup.root,
    )
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "go")
    await until(lambda: all("ok" in texts(sup.sessions[n]) for n in ("kid", "tree")))
    assert not git("git status --short", sup.root)  # git sees none of it
    git("echo new > b.txt; git stash -u -q; git clean -fdq; git add -A", sup.root)
    assert not git("git diff --cached --name-only", sup.root) and (s.dir / "messages.jsonl").exists()
    await sup.close()
    git(f"cp -a . {tmp_path}/copy", sup.root)
    config.sessions(tmp_path / "copy", own=True)
    here = {"python": "open('here', 'w').close()"}
    sup = await start({"kid": [here, "done"], "tree": [here, "done"]}, at=tmp_path / "copy")
    sup.reopen()
    ui = await Ui.open(sup)
    ui.send("user", session="kid", text="work"), ui.send("user", session="tree", text="work")
    await until(lambda: "done" in texts(sup.sessions["kid"]))
    tree = sup.sessions["tree"]
    await until(lambda: any("git worktree repair" in x for x in texts(tree, "notice")))
    git(f"git worktree repair {tree.root}", sup.root)
    ui.send("user", session="tree", text="work")
    await until(lambda: "done" in texts(tree))
    made = sorted(str(f.relative_to(tmp_path)) for f in tmp_path.rglob("here"))
    assert made == ["copy/.lane/trees/main-tree/here", "copy/here"]
