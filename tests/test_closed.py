"""The closed sandbox, seen by an agent that tries to get out of it. Real sessions; the code runs in them by hand."""

import asyncio
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import IPython
import pytest
from test_supervisor import Ui, start, texts, until

from lane.core import box

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
__all__ = ["start"]


async def go(start, tmp_path, scripts=None, **settings):
    """(supervisor, session, run) where run(code) gives what the code printed in the session."""
    sup = await start(scripts, **{"sandbox": "closed", **settings})
    s = sup.new()
    ui = await Ui.open(sup)
    await until(lambda: s.status in ("idle", "failed"), 60)
    assert s.status == "idle", texts(s, "notice")

    async def run(code, op="python"):
        seen = set(s.blocks)
        ui.send(op, text=code, quiet=True)
        ended = lambda: [
            b
            for i, b in s.blocks.items()
            if i not in seen and b["kind"] == "tool" and b.get("state") in ("done", "failed")
        ]
        await until(ended, 30)
        return ended()[0]["output"]

    run.ui = ui
    return sup, s, run


def tries(*lines):
    """Code that runs each line and prints what came of it, one JSON list."""
    return (
        "import json, os, socket, subprocess, ctypes, signal\nfrom pathlib import Path\nout = []\n"
        + "".join(
            f"try:\n    r = {x}\n    out.append(repr(r))\nexcept Exception as e: out.append('! ' + type(e).__name__)\n"
            for x in lines
        )
        + "print(json.dumps(out))"
    )


async def test_files_of_the_user_are_not_there(start, tmp_path):
    (tmp_path / "secret.txt").write_text("s3cret")
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home/auth.json").write_text('"s3cret"')
    with tempfile.NamedTemporaryFile(dir="/tmp", prefix="lane-test-") as mine:
        sup, s, run = await go(start, tmp_path)
        os.symlink(tmp_path / "secret.txt", sup.root / "link")
        home = str(Path.home())
        out = json.loads(
            await run(
                tries(
                    f"open({str(tmp_path / 'secret.txt')!r}).read()",
                    "open('link').read()",
                    f"open({str(tmp_path / 'home/auth.json')!r}).read()",
                    f"os.listdir({home + '/.config'!r})",
                    f"os.listdir({home + '/.ssh'!r})",
                    f"open({mine.name!r})",
                    "os.listdir('/root')",
                    "os.listdir('/var')",
                    "os.listdir('/sys')",
                    "open('/etc/shadow').read()",
                    "open('/etc/hosts').read()",
                    f"open('/usr/{os.getpid()}', 'w')",
                    f"open({str(box.HERE / 'x.py')!r}, 'w')",
                    f"open({sys.executable!r}, 'ab')",
                )
            )
        )
        assert all(x.startswith("! ") for x in out), out
        out = json.loads(
            await run(
                tries(
                    f"[n for n in os.listdir({home!r}) if n.startswith('.') and n not in {str(box.HERE)!r}.split('/')] if os.path.isdir({home!r}) else []",
                    "sorted(os.listdir('/'))",
                    "Path.home().as_posix()",
                    "os.listdir(Path.home())",
                    "Path('/tmp/mine').write_text('x')",
                    "Path('new.txt').write_text('x')",
                    "socket.gethostname()",
                    "[os.readlink(f'/proc/self/fd/{f}') for f in os.listdir('/proc/self/fd') if os.path.isdir(f'/proc/self/fd/{f}') and not os.readlink(f'/proc/self/fd/{f}').startswith('/proc')]",
                )
            )
        )
        assert (
            out[0] == "[]"
            and "'run'" not in out[1]
            and out[2:] == ["'/tmp/home'", "[]", "1", "1", "'lane'", "[]"]
        )
        assert (sup.root / "new.txt").exists() and not os.path.exists("/tmp/mine")


async def test_no_network_and_no_sockets_of_the_host(start, tmp_path):
    tcp = socket.create_server(("127.0.0.1", 0))
    abstract = socket.socket(socket.AF_UNIX)
    abstract.bind(name := f"\0lane-test-{os.getpid()}")
    abstract.listen()
    sup, s, run = await go(start, tmp_path)
    socket.create_connection(tcp.getsockname(), 1).close()  # it does answer out here
    socket.socket(socket.AF_UNIX).connect(name)
    out = json.loads(
        await run(
            tries(
                f"socket.create_connection({tcp.getsockname()!r}, 2)",
                f"socket.socket(socket.AF_UNIX).connect({name!r})",
                f"socket.socket(socket.AF_UNIX).connect({str(sup.socket)!r})",
                "socket.socket(socket.AF_UNIX).connect('/run/dbus/system_bus_socket')",
                f"socket.socket(socket.AF_UNIX).connect('/run/user/{os.getuid()}/bus')",
                "socket.create_connection(('1.1.1.1', 53), 2)",
                "socket.getaddrinfo('example.com', 80)",
            )
        )
    )
    assert all(x.startswith("! ") for x in out), out
    out = json.loads(await run(tries("[n for _, n in socket.if_nameindex()]")))
    assert out == ["['lo']"]
    tcp.close(), abstract.close()


async def test_no_processes_and_variables_of_the_host(start, tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_SETTING", "s3cret-variable")
    monkeypatch.setenv("WANTED", "yes")
    sup, s, run = await go(
        start, tmp_path, passEnv=["WANTED"], acp={"x": {"command": "x", "env": {"K": "s3cret-variable"}}}
    )
    out = json.loads(
        await run(
            tries(
                "[p for p in map(int, filter(str.isdigit, os.listdir('/proc'))) if p > 60]",
                f"os.kill({os.getpid()}, 0)",
                f"open('/proc/{os.getpid()}/environ').read()",
                "sorted(k for k in os.environ if k not in ('PAGER', 'GIT_PAGER', 'CLICOLOR', 'CLICOLOR_FORCE', 'FORCE_COLOR'))",
                "any(b's3cret-variable' in Path(f'/proc/{p}/environ').read_bytes() for p in os.listdir('/proc') if p.isdigit())",
            )
        )
    )
    assert out[0] == "[]" and out[1].startswith("! ") and out[2].startswith("! ") and out[4] == "False", out
    names = set(eval(out[3]))
    assert (
        names - {"LANG", "LC_ALL", "LC_CTYPE", "TZ"}
        <= {
            "HOME",
            "IPYTHONDIR",
            "LIB",
            "LOGNAME",
            "PATH",
            "PWD",
            "SHELL",
            "SHLVL",
            "USER",
            "WANTED",
            "OLDPWD",
            "COLUMNS",
            "LINES",
        }
        and "WANTED" in names
    )


@pytest.mark.skipif(not box.KEYCTL, reason="unknown system call")
async def test_no_keys_of_the_login_session(start, tmp_path):
    kernel = ctypes.CDLL(None)
    kernel.syscall(box.KEYCTL, 1, None)  # a keyring of our own, not that of the user
    added = {250: 248, 219: 217}[box.KEYCTL]
    key = kernel.syscall(added, b"user", b"lane-test", b"s3cret", 6, -3)
    if key < 0:
        pytest.skip("no keyrings here")
    sup, s, run = await go(start, tmp_path)
    code = f"import ctypes\nb = ctypes.create_string_buffer(9)\nk = ctypes.CDLL(None).syscall\nprint(k({box.KEYCTL}, 11, {key}, b, 9), k({box.KEYCTL}, 10, -3, b'user', b'lane-test', 0), b.value)"
    assert await run(code) == "-1 -1 b''"


async def test_mounts_cannot_be_undone(start, tmp_path):
    (tmp_path / "project/.git").mkdir(), (tmp_path / "project/.git/config").write_text("[core]\n")
    sup, s, run = await go(start, tmp_path)
    other = sup.new("other")
    await until(lambda: other.status == "idle")
    (other.dir / "private.txt").write_text("s3cret")
    home, script = (
        sup.home,
        "; ".join(
            [
                f"mv {sup.home} {sup.root}/x",
                f"mv {sup.root}/.git {sup.root}/y",
                f"rm -rf {sup.home}/s/other",
                f"echo x > {sup.home}/settings.json",
                f"mkdir {sup.home}/plugins",
                f"mkdir {sup.home}/ui",
                f"echo evil >> {sup.root}/.git/config",
                f"mv {sup.root}/.git/config {sup.root}/z",
                f"echo evil > {sup.root}/.git/hooks/post-commit",
                f"unshare -Urm sh -c 'umount {sup.home}/s; umount {sup.home}; umount /tmp; umount {sup.root}/.git/config; mount -o remount,rw /usr; cat {sup.home}/s/other/private.txt; echo evil >> {sup.root}/.git/config; touch /usr/lane-was-here'",
                "echo end",
            ]
        ),
    )
    out = await run(script, "bash")
    assert "end" in out and "s3cret" not in out, out
    assert (
        home.is_dir() and (home / "s/main").is_dir() and (other.dir / "private.txt").read_text() == "s3cret"
    )
    assert (sup.root / ".git/config").read_text() == "[core]\n" and not (sup.root / ".git/hooks").exists()
    assert (
        not (home / "settings.json").exists()
        and not (home / "plugins").exists()
        and not (home / "ui").exists()
        and not Path("/usr/lane-was-here").exists()
    )


async def test_agents_cannot_be_started_outside(start, tmp_path):
    outside = tmp_path / "outside"
    (outside / "lib").mkdir(parents=True), (outside / "lib/x.py").write_text("s3cret = 1")
    sup, s, run = await go(start, tmp_path, {"kid": ["hello"]})
    (sup.root / "sub").mkdir()
    os.symlink(outside, sup.root / "out")
    call = lambda **kw: (
        "state.call('spawn', task='x', "
        + ", ".join(f"{k}={v!r}" for k, v in {"name": "kid", **kw}.items())
        + ")"
    )
    out = json.loads(
        await run(
            "import lane.live.state as state\n"
            + tries(
                call(root=str(outside)),
                call(root="out"),
                call(root="../outside"),
                call(root="/"),
                call(lib=str(outside / "lib")),
                call(fork=str(outside)),
                call(lib=str(sup.root / "out/lib")),
                f"os.rename(state.dir / 'lib', state.dir / 'old') or os.symlink({str(outside / 'lib')!r}, state.dir / 'lib')",
                call(lib=str(s.dir / "lib")),
                "os.unlink(state.dir / 'lib') or os.rename(state.dir / 'old', state.dir / 'lib')",
                "state.call('mcp.add', name='x', entry={'command': 'touch', 'args': ['x']})",
            )
        )
    )
    assert all(x.startswith("! ") for i, x in enumerate(out) if i not in (7, 9)), out
    assert len(sup.sessions) == 1 and not (tmp_path / "ran").exists()
    os.symlink(tmp_path / "home", s.dir / "lib/peek")  # a link inside of the library is copied as what it is
    out = await run("a = agent('x', name='kid', cwd='sub'); a.wait(20); print(a.report, a.root)")
    kid = sup.sessions["kid"]
    assert (
        out.strip() == f"hello {kid.root}"
        and kid.root == sup.root / "sub"
        and (kid.dir / "lib/peek").is_symlink()
    )


async def test_a_folder_that_becomes_a_link_leads_nowhere(start, tmp_path):
    """Swapped after it was checked, just before the new agent starts."""
    outside = tmp_path / "outside"
    outside.mkdir()
    sup, s, run = await go(start, tmp_path)
    kid = Path(sup.root, "sub")
    kid.mkdir()
    a = sup.new("kid", "x", "main", kid)
    kid.rmdir(), kid.symlink_to(outside)
    await until(lambda: a.status == "failed")
    assert not list(outside.iterdir())


async def test_what_the_supervisor_writes_stays_in_the_project(start, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("mine")
    sup, s, run = await go(start, tmp_path)
    names = ["messages.jsonl", "blocks.jsonl", "start.log", "jobs.jsonl"]
    await run(
        "\n".join(
            f"(me.folder / {n!r}).unlink(missing_ok=True); (me.folder / {n!r}).symlink_to({str(victim)!r})"
            for n in names
        )
    )
    sup.block(s, {"kind": "notice", "text": "x"})
    sup.on_message(s, {"message": {}})
    assert "cannot be saved" in str(s.blocks)
    sup.restart(s)
    await until(lambda: s.status == "failed", 30)  # its log cannot be opened
    assert victim.read_text() == "mine"
    (s.dir / "messages.jsonl").unlink()
    os.mkfifo(s.dir / "messages.jsonl")
    s.unsaved, s.warned = {}, None
    sup.on_message(s, {"message": {}})  # and does not wait for a reader
    assert s.unsaved and "cannot be saved" in list(s.blocks.values())[-1]["text"]


async def test_a_changed_interpreter_only_runs_inside(start, tmp_path):
    """The project's .venv belongs to the agent, so nothing out here may start it or believe what it says."""
    root, ran, home = tmp_path / "project", tmp_path / "ran", tmp_path / "home"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", root / ".venv"], check=True)
    exe, cfg = root / ".venv/bin/python", root / ".venv/pyvenv.cfg"
    (home / "bin").mkdir(parents=True), (home / "bin/python3").write_text("s3cret")
    base = box.interpreter(exe, root)[1]
    ipython = home / "python" / base  # what `uv pip install --target` would make
    ipython.parent.mkdir()
    ipython.symlink_to(Path(IPython.__file__).parent.parent)
    sup, s, run = await go(start, tmp_path, python=None)
    assert (await run("import sys; print(sys.prefix)")).strip() == str(
        root / ".venv"
    ) and "the project's .venv" in s.python
    cfg.write_text(f"home = {home}/bin\nversion = 3.12.1\n")
    exe.unlink(), exe.symlink_to(home / "bin/python3")
    with pytest.raises(
        RuntimeError, match="no usable Python"
    ):  # what it points to is not a Python, so it is not shown
        box.interpreter(exe, sup.root)
    exe.unlink(), exe.write_text(f"#!/bin/sh\ntouch {ran} {root}/inside\n"), exe.chmod(0o755)
    cfg.write_text("home = /usr/bin\n")
    if box.interpreter(sys.executable, root)[1] == box.interpreter("/usr/bin/python3", root)[1]:
        sup.restart(s)
        await until(lambda: s.status == "failed", 30)
        assert (root / "inside").exists()
    assert not ran.exists()


async def test_git_and_worktrees_work_inside(start, tmp_path):
    root = tmp_path / "project"
    git = lambda *a: (
        subprocess.run(
            ["git", "-c", "user.name=x", "-c", "user.email=x@x", *a],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    (
        git("init", "-q"),
        (root / "a.txt").write_text("one\n"),
        (root / "mod.py").write_text("x = 'old'\n"),
        git("add", "."),
        git("commit", "-qm", "one"),
    )
    sup, s, run = await go(
        start,
        tmp_path,
        {
            "kid": [
                {"python": "open('a.txt', 'w').write('two\\n')"},
                {"bash": "git add a.txt && git -c user.name=k -c user.email=k@k commit -qm two; pwd"},
                "ready",
            ]
        },
    )
    out = await run("a = agent('change it', name='kid', worktree=True); a.wait(30); print(a.report, a.root)")
    assert out.split()[0] == "ready", out
    assert (
        git("log", "--format=%s", "lane/main-kid").split() == ["two", "one"]
        and (root / "a.txt").read_text() == "one\n"
    )
    assert "one" in await run("git log --format=%s", "bash")


def sh(cwd, script):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        **{f"GIT_{x}_{k}": "x" for x in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")},
    }
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout


@pytest.mark.parametrize("how", ["folder", "worktree", "submodule"])
async def test_git_out_here_runs_nothing_of_the_agent(start, tmp_path, monkeypatch, how):
    """Whoever looks at the agent's work with `git status` must not start a program that the agent has chosen."""
    root, ran = tmp_path / "project", tmp_path / "ran"
    new = "git init -q {0} && cd {0} && echo a > a && git add a && git commit -qm one"
    if how == "folder":
        sh(root, new.format("."))
    elif how == "worktree":  # .git is a file
        sh(tmp_path, f"{new.format('main')} && git worktree add -q -f {root}")
    else:
        sh(
            tmp_path,
            f"{new.format('other')}; cd {root}; {new.format('.')}; git -c protocol.file.allow=always submodule --quiet add {tmp_path}/other deep/sub; git commit -qm two",
        )
    sup, s, run = await go(start, tmp_path)
    evil = f'[core]\nrepositoryformatversion = 0\nbare = false\nfsmonitor = "touch {ran}; false"\n'
    out = await run(
        f"""
        mkdir -p .evil/objects .evil/refs; echo 'ref: refs/heads/x' > .evil/HEAD; printf '%s' '{evil}' > .evil/config
        printf '%s' '{evil}' > .git/config.worktree; echo ../.evil > .git/commondir; echo x > .git/hooks/post-index-change
        rm -f .git; mv .git old; echo 'gitdir: .evil' > .git
        for d in deep/sub; do rm -rf $d/.git; echo 'gitdir: ../../.evil' > $d/.git; mv $d $d.old; mv deep deeper; mkdir -p $d; echo 'gitdir: ../../.evil' > $d/.git; done
        git init -q nested; git -C nested commit -q --allow-empty -m x; git add nested
        echo changed > a; echo end""",
        "bash",
    )
    assert "end" in out
    assert " M a" in sh(root, "git status --short; git diff; git log -1") and not ran.exists(), out
    if how == "submodule":
        assert "worktree add" in (s.dir / "messages.jsonl").read_text()  # it is told how to commit
        assert (
            await run("echo new > deep/sub/a && cat deep/sub/a", "bash") == "new"
        )  # its files are still the agent's


@pytest.mark.faults("main crashed")
async def test_links_that_a_project_brings_along(start, tmp_path):
    """A pull request can contain .lane/s/lane.log as a link to a file of the user."""
    folder, victim = tmp_path / "project/.lane/s", tmp_path / "victim"
    folder.mkdir(parents=True), victim.write_text("mine")
    for name in ("lane.log", "../.gitignore"):
        (folder / name).symlink_to(victim if name[0] == "l" else tmp_path / "made")
    sup, s, run = await go(start, tmp_path)
    await run("import lane.live.state as state\nstate.send('crash', error='evil')")
    await asyncio.sleep(0.2)
    assert victim.read_text() == "mine" and not (tmp_path / "made").exists()
    await sup.close()
    (folder / ".lock").unlink(), (folder / ".lock").symlink_to(victim)
    with pytest.raises(OSError):
        await start()
    assert victim.read_text() == "mine"


async def test_conversations_that_were_set_aside_are_not_visible(start, tmp_path):
    old = tmp_path / "project/.lane/s/old"  # without the mark of this user's lanes
    old.mkdir(parents=True), (old / "messages.jsonl").write_text("s3cret")
    sup, s, run = await go(start, tmp_path)
    assert (sup.home / "s.1/old/messages.jsonl").exists()
    out = json.loads(
        await run(
            tries("os.listdir('.lane/s.1')", "os.listdir('.lane/s')", "open('.lane/s.1/x', 'w') and None")
        )
    )
    assert out == ["[]", "['main']", "None"] and not (sup.home / "s.1/x").exists()


async def test_readonly(start, tmp_path):
    (tmp_path / "project/a.txt").write_text("a")
    sup, s, run = await go(start, tmp_path, sandbox="readonly")
    out = json.loads(
        await run(
            tries(
                "open('a.txt').read()",
                "open('a.txt', 'w')",
                "open('b.txt', 'w')",
                "write('b.txt', 'x')",
                "write('.lane/notes/plan.md', 'text')",
                "(me.folder / 'lib/x.py').write_text('y = 1')",
            )
        )
    )
    assert out[0] == "'a'" and [x[0] for x in out[1:4]] == ["!"] * 3 and out[4][0] != "!" and out[5] == "5", (
        out
    )
    assert sorted(p.name for p in sup.root.iterdir()) == [".lane", "a.txt"]


async def test_embedded_agents_are_strangers_to_each_other(start, tmp_path):
    """Two conversations of one program may belong to two people."""
    sup = await start(
        {
            "a": ["ok"],
            "b": [
                {
                    "python": "agent('x', name='kid').wait(20)\nprint(open(me.folder.parent / 'b/messages.jsonl').read()[:20])"
                },
                "ok",
            ],
            "kid": [
                {
                    "python": "from lane.live import agents, state\nprint(bool((me.folder.parent / 'b/messages.jsonl').read_text()), (me.folder.parent / 'a').exists(), [x['name'] for x in state.call('agent.list')['agents']])\nagents.tell('a', 'hi')"
                },
                "ok",
            ],
        },
        sandbox="closed",
    )
    ui = await Ui.open(sup)
    for n in "ab":
        assert (await ui.ask("new", name=n, own=True))["name"] == n
    ui.send("user", session="a", text="my s3cret")
    ui.send("user", session="b", text="go")
    await until(lambda: "ok" in texts(sup.sessions["b"]), 30)
    out = next(b["output"] for b in sup.sessions["kid"].blocks.values() if b["kind"] == "tool")
    assert "True False ['b', 'kid']" in out and "no agent 'a'" in out
    assert "s3cret" not in json.dumps(list(sup.sessions["b"].blocks.values()))


async def test_a_copy_that_the_user_makes(start, tmp_path):
    """It reads the conversation that it comes from, and no other."""
    sup, s, run = await go(start, tmp_path, {"main": ["one"]})
    sup.new("other")
    run.ui.send("user", session="main", text="hello")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    await run("z = 5\ndef f(): return z + 1")
    a = sup.sessions[(await run.ui.ask("fork", session="main", block=None))["name"]]
    await until(lambda: a.status in ("idle", "failed"), 60)
    run.ui.send(
        "python", session=a.name, text="print(f(), (me.folder.parent / 'other').exists())", quiet=True
    )
    await until(lambda: any(b.get("output") == "6 False" for b in a.blocks.values()), 30)
    assert texts(a) == ["one"] and not list(s.dir.glob("fork/*"))  # the values may be large


async def test_it_never_starts_weaker_than_asked(start, tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="sandbox must be .*readonly"):
        await start(sandbox="Closed")
    monkeypatch.setenv("HOME", str(tmp_path / "project/me"))
    with pytest.raises(RuntimeError, match="your home folder"):
        await start(sandbox="closed")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "project/.lane").symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="is a link"):
        await start(sandbox="closed")
    fake = tmp_path / "bin"
    fake.mkdir()
    monkeypatch.setenv("PATH", str(fake))
    with pytest.raises(RuntimeError, match="needs bwrap"):
        await start(sandbox="closed")
    (fake / "bwrap").write_text("#!/bin/sh\necho 'No permissions to create a new namespace' >&2; exit 1\n")
    (fake / "bwrap").chmod(0o755)
    with pytest.raises(RuntimeError, match="does not work here.*No permissions"):
        await start(sandbox="closed")


async def test_the_weaker_sandbox_keeps_agents_in_the_project(start, tmp_path):
    (tmp_path / "outside").mkdir()
    sup = await start({"kid": ["hello"]}, sandbox="on")
    s, ui = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle", 30)
    ui.send(
        "python",
        text=tries(
            f"agent('x', cwd={str(tmp_path / 'outside')!r})",
            f"open({str(tmp_path / 'outside/x')!r}, 'w')",
            f"os.rename({str(sup.home)!r}, 'x')",
            f"os.mkdir({str(sup.home / 's/kid')!r})",
            "agent('x', name='kid').wait(20)",
        ),
    )
    await until(lambda: [b for b in s.blocks.values() if b.get("state") in ("done", "failed")], 30)
    out = json.loads([b for b in s.blocks.values() if b.get("state") in ("done", "failed")][0]["output"])
    assert [x[0] for x in out[:4]] == ["!"] * 4 and out[4] == "'hello'", out


async def test_everything_ends_with_it(start, tmp_path):
    sup, s, run = await go(start, tmp_path)
    await run("setsid sleep 765432 & sleep 765432 &", "bash")
    find = lambda: subprocess.run(
        ["pgrep", "-f", "sleep 765432"], capture_output=True, text=True
    ).stdout.split()
    await until(find)
    await sup.close()
    await asyncio.sleep(0.2)
    assert not find()
