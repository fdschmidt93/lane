"""mcp.json and `lane mcp`: the fields, options, texts and exit codes of pi."""

import json
import os
import pty
import signal
import subprocess
import sys
import time

import pytest
from test_mcp import RAW, STDIO, Web, alive, free_port, redirected

from lane.core import config, mcp_cli, mcp_config, mcp_host


@pytest.fixture
def place(tmp_path, monkeypatch):
    """(root, user): a project and the settings folder."""
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    (tmp_path / "project").mkdir()
    (tmp_path / "home").mkdir()
    return tmp_path / "project", tmp_path / "home"


def put(file, **servers):
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps({"mcpServers": servers}))


def wrong(raw, name="x"):
    try:
        mcp_config.check(name, raw)
    except ValueError as e:
        return str(e).removeprefix(f'server "{name}": ')


# -- the file ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, text",
    [
        ({"command": "x", "enabled": 1}, "enabled must be a boolean"),
        ({"command": "x", "protocol": "2025"}, 'protocol must be "auto" or "2026-07-28"'),
        ({"command": "x", "description": 1}, "description must be a string"),
        ({"command": "x", "timeout": 0}, "timeout must be a positive number of seconds"),
        (
            {"command": "x", "exposure": "all"},
            'exposure must be one of "codemode", "deferred", "direct", "hidden"',
        ),
        ({"command": "x", "toolExposure": {"a": 1}}, 'toolExposure "a" must be one of'),
        ({"command": "https://x.example/mcp"}, "is an address, not a program"),
        ({"command": "x", "args": "a b"}, "args must be an array of strings"),
        ({"command": "x", "env": {"A": 1}}, "env must map names to strings"),
        ({"command": "x", "cwd": 5}, "cwd must be a string"),
        ({"url": "htp://x/mcp"}, "url must be an http or https URL"),
        ({"url": "http://[x/mcp"}, "url must be"),
        ({"url": "http://${HOST}/mcp"}, "url must be"),
        ({"url": "http://x", "headers": []}, "headers must map"),
        ({}, 'needs either "command" (stdio) or "url" (streamable HTTP)'),
        ({"command": "x", "type": "http"}, "needs either"),
        ({"url": "http://x", "type": "stdio"}, "needs either"),
        ([], "must be an object"),
        ({"url": "https://x", "auth": {}}, "auth.provider must be a provider name"),
        ({"url": "http://x", "auth": {"provider": "p"}}, "auth requires an https URL"),
        ({"url": "https://x", "oauth": 1}, "oauth must be an object"),
        ({"url": "https://x", "oauth": {"clientId": 1}}, "oauth.clientId must be a string"),
        ({"url": "https://x", "oauth": {"clientSecret": 1}}, "oauth.clientSecret must be a string"),
        ({"url": "https://x", "oauth": {"scope": []}}, "oauth.scope must be a string"),
        ({"url": "https://x", "oauth": {"callbackPort": "80"}}, "oauth.callbackPort must be a port number"),
        ({"url": "https://x", "oauth": {"clientName": " "}}, "oauth.clientName must be a non-empty string"),
        (
            {"url": "https://x", "oauth": {"callbackUrl": "http://example.org/cb"}},
            "oauth.callbackUrl must be an http URI on localhost",
        ),
        (
            {"url": "https://x", "oauth": {"callbackUrl": "http://localhost:1/cb", "callbackPort": 2}},
            "name different ports",
        ),
        ({"url": "https://x", "oauth": {"clientRegistration": "x"}}, 'must be "auto", "dcr", or "cimd"'),
        ({"url": "https://x", "oauth": {"clientRegistration": "cimd"}}, "is not supported"),
        (
            {"url": "https://x", "oauth": {"authServerMetadataUrl": "http://idp.example/x"}},
            "oauth.authServerMetadataUrl must be an https URL",
        ),
    ],
)
def test_a_wrong_field_is_named(raw, text):
    assert text in wrong(raw)


def test_what_a_field_may_be():
    for raw in (
        {"command": "x", "type": "stdio", "enabled": False, "protocol": "auto", "timeout": 0.5, "unknown": 1},
        {"url": "http://x", "type": "streamable-http"},
        {"url": "http://x", "type": "http"},
        {"url": "http://[::1]:80/mcp", "auth": {"provider": "p"}},
        {
            "url": "https://x",
            "oauth": {"callbackUrl": "http://[::1]/cb", "clientRegistration": "auto", "callbackPort": 65535},
        },
    ):
        assert wrong(raw) is None
    assert (
        "invalid server name" in wrong({"command": "x"}, "a.b") and wrong({"command": "x"}, "aZ_0-9") is None
    )
    assert mcp_config.check("x", {"command": "x", "exposure": "codemode-deferred"})["exposure"] == "codemode"


def test_timeouts_in_the_file_of_claude_code_are_milliseconds(place):
    root, user = place
    put(user / "mcp.json", a={"command": "x", "timeout": 5}, b={"command": "x"})
    put(
        root / ".mcp.json",
        c={"command": "x", "timeout": 1500},
        d={"command": "x", "timeout": 20},
        e={"command": "x"},
    )
    assert {k: s.timeout for k, s in mcp_config.load(root, user)[0].items()} == {
        "a": 5,
        "b": 60,
        "c": 1.5,
        "d": 60,
        "e": 60,
    }


def test_which_file_counts(place):
    root, user = place
    put(
        user / "mcp.json",
        a={"command": "global", "env": {"K": "v"}},
        b={"command": "global"},
        c={"command": "global"},
    )
    put(
        root / ".mcp.json",
        b={"command": "shared"},
        c={"command": "shared"},
        d={"command": "shared"},
        key={"url": "https://x", "auth": {"provider": "p"}},
        bad={"enabled": False},
    )
    put(
        root / ".lane/mcp.json",
        a={"enabled": False, "toolExposure": {"t": "hidden"}},
        c={"command": "own"},
        d={"exposure": "direct"},
        none={"enabled": False},
        more={"enabled": False},
        A_b={"command": "x"},
        **{"A-b": {"command": "x"}},
    )
    servers, errors = mcp_config.load(root, user)
    assert {k: (s.config["command"], s.enabled, s.exposure) for k, s in servers.items()} == {
        "a": ("global", True, "codemode"),
        "b": ("shared", True, "codemode"),
        "c": ("shared", True, "codemode"),
        "d": ("shared", True, "codemode"),
    }
    config.trust(root)
    servers, errors = mcp_config.load(root, user)
    assert {k: (s.config["command"], s.enabled, s.exposure) for k, s in servers.items()} == {
        "a": ("global", False, "codemode"),
        "b": ("shared", True, "codemode"),
        "c": ("own", True, "codemode"),
        "d": ("shared", True, "direct"),
        "A_b": ("x", True, "codemode"),
    }
    assert (
        servers["a"].config["env"] == {"K": "v"}
        and servers["a"].scope == "global"
        and servers["a"].override == root / ".lane/mcp.json"
    )
    text = "\n".join(errors)
    for part in (
        '"key": auth is only allowed in the global',
        '"bad" needs either',
        '"none" needs "command" or "url", or a global server to override',
        '"A-b" conflicts with "A_b"',
    ):
        assert part in text
    put(root / ".lane/mcp.json", a={"enabled": False, "env": {}})
    assert "an override can only set enabled, exposure, toolExposure" in mcp_config.load(root, user)[1][-1]
    (user / "mcp.json").write_text("{")
    servers, errors = mcp_config.load(root, user)
    assert "b" in servers and str(user / "mcp.json") in errors[0]


def test_no_secret_is_shown():
    show = lambda **raw: mcp_config.Server("x", raw, None, "global").transport
    assert (
        show(
            command="npx",
            args=[
                "-y",
                "srv",
                "--api-key",
                "s1",
                "--token=s2",
                "DB_PASSWORD=s3",
                "postgres://me:s4@db/x",
                "--port",
                "80",
            ],
        )
        == "npx -y srv --api-key … --token=… DB_PASSWORD=… postgres://me:…@db/x --port 80"
    )
    assert show(url="https://me:s1@x/mcp?apiKey=s2&page=2") == "https://me:…@x/mcp?apiKey=…&page=2"
    assert show(url="https://auth.example.com:8443/mcp") == "https://auth.example.com:8443/mcp"
    for args in (
        ["mcp-remote", "https://x/sse?a=b&api_key=hush", "--header", "Authorization: Bearer hush"],
        ["-H", "X-Api-Key:hush"],
        ["--config", '{"apiKey": "hush"}'],
        ["--pat", "hush"],
        ["-e", "GH_PAT=hush hush"],
    ):
        assert "hush" not in show(command="npx", args=args) and args[0] in show(command="npx", args=args)
    assert config.masked("export TOKENIZERS_PARALLELISM=false") == "export TOKENIZERS_PARALLELISM=false"


# -- the shell ---------------------------------------------------------------------------------------------------


@pytest.fixture
def mcp(place, capsys):
    """mcp("add", …) -> (exit code, stdout, stderr)"""

    def go(*args):
        code = mcp_cli.run(list(args), place[0])
        return code, *capsys.readouterr()

    return go


def test_add_and_remove(place, mcp):
    root, user = place
    file, own = user / "mcp.json", root / ".lane/mcp.json"
    assert mcp(
        "add",
        "fs",
        "--env",
        "A=b=c",
        "--env",
        "K=${KEY}",
        "--cwd",
        "~/x",
        "--exposure",
        "direct",
        "--description",
        "files",
        "--",
        "npx",
        "-y",
        "srv",
        "--url",
        ".",
    ) == (0, f'Added global MCP server "fs" in {file}.\nCheck it with: lane mcp list\n', "")
    assert json.loads(file.read_text())["mcpServers"]["fs"] == {
        "command": "npx",
        "args": ["-y", "srv", "--url", "."],
        "env": {"A": "b=c", "K": "${KEY}"},
        "cwd": "~/x",
        "exposure": "direct",
        "description": "files",
    }
    assert file.stat().st_mode & 0o777 == 0o600
    code, out, _ = mcp("add", "fs", "uvx", "--from", "x", "-l")  # after two words all belongs to the command
    assert (
        code == 0
        and out.startswith("Replaced global")
        and json.loads(file.read_text())["mcpServers"]["fs"]
        == {"command": "uvx", "args": ["--from", "x", "-l"]}
    )
    code, out, _ = mcp(
        "add", "docs", "--url", "https://x/mcp", "--bearer-token-env-var", "DOCS", "--header", "X=1"
    )
    assert out.endswith("Check it with: lane mcp list\n") and json.loads(file.read_text())["mcpServers"][
        "docs"
    ] == {"url": "https://x/mcp", "headers": {"X": "1", "Authorization": "Bearer ${DOCS}"}}
    code, out, _ = mcp(
        "add",
        "-l",
        "o",
        "--url",
        "https://x/mcp",
        "--oauth-client-id",
        "id",
        "--oauth-client-secret",
        "!pass",
        "--oauth-callback-port",
        "80",
        "--oauth-client-name",
        "n",
        "--oauth-client-registration",
        "dcr",
    )
    assert out == (
        f'Added project MCP server "o" in {own}.\nThe project is not trusted, so {own} is ignored until you start lane in the project and trust it.\n'
        "Check it with: lane mcp list. If it requires sign-in: lane mcp login o\n"
    )
    assert json.loads(own.read_text())["mcpServers"]["o"]["oauth"] == {
        "clientId": "id",
        "clientSecret": "!pass",
        "callbackPort": 80,
        "clientName": "n",
        "clientRegistration": "dcr",
    }
    assert mcp("remove", "o") == (
        1,
        "",
        f'No global MCP server named "o" in {file}. It is defined in {own}; use --local.\n',
    )
    assert mcp("remove", "fs", "--local")[2].endswith(f"It is defined in {file}; omit --local.\n")
    assert mcp("remove", "o", "-l") == (0, f'Removed project MCP server "o" from {own}.\n', "")
    for name, words in (
        ("pg", ["--", "psql-mcp", "-h", "db"]),
        ("my-tools", ["srv", "--help"]),
    ):  # these are of the command, too
        assert (
            mcp("add", name, *words)[0] == 0
            and json.loads(file.read_text())["mcpServers"][name]["args"]
            == words[-2 if name == "pg" else -1 :]
        )
    assert (
        'server "my_tools" conflicts with "my-tools"' in mcp("add", "my_tools", "x")[2]
        and "my_tools" not in file.read_text()
    )
    put(own, pg={"enabled": False})
    assert f"{own} still has an entry for it; `lane mcp remove -l pg`" in mcp("remove", "pg")[1]
    for text in (
        json.dumps({"mcpServers": {"my-tools": {"command": "other"}}}),
        "{ broken",
    ):  # a server of its own, or a file that says nothing
        own.write_text(text)
        assert (
            mcp("remove", "my-tools") == (0, f'Removed global MCP server "my-tools" from {file}.\n', "")
            and mcp("add", "my-tools", "srv")[0] == 0
        )
    own.unlink()
    assert mcp("remove", "zz") == (1, "", f'No global MCP server named "zz" in {file}.\n')
    file.write_text('{"mcpServers": []}')
    assert (
        mcp("add", "a", "x")[2]
        == f'Could not update {file}: {file}: expected an object with an "mcpServers" object\n'
    )


@pytest.mark.parametrize(
    "args, text",
    [
        (["add"], "Usage: lane mcp add <server>"),
        (["add", "x"], "Usage:"),
        (["add", "x", "--url", "http://x", "cmd"], "Usage:"),
        (["add", "x", "--env", "A", "--", "c"], '--env expects KEY=VALUE, got "A".'),
        (["add", "x", "--url", "http://x", "--env", "A=b"], "--env only applies to stdio servers."),
        (["add", "x", "--header", "A=b", "--", "c"], "--header only applies to HTTP servers (--url)."),
        (
            ["add", "x", "--url", "http://x", "--header", "Authorization: Basic abc=="],
            "--header expects KEY=VALUE",
        ),
        (["add", "x", "https://x.example/mcp"], "lane mcp add x --url"),
        (["add", "x", "--url", "ftp://x"], "url must be an http or https URL"),
        (["add", "a.b", "c"], 'invalid server name "a.b"'),
        (["add", "x", "--exposure", "all", "--", "c"], "exposure must be one of"),
        (
            ["add", "x", "--url", "http://x", "--oauth-callback-port", "many"],
            "oauth.callbackPort must be a port number",
        ),
        (["add", "x", "--wat"], 'Unknown option --wat.\nUse "lane mcp --help"'),
        (["add", "x", "--url"], "--url needs a value."),
        (["list", "x"], "Usage: lane mcp list [--json]"),
        (["login"], "Usage: lane mcp login <server> [-l]"),
        (["logout", "a", "b"], "Usage: lane mcp logout"),
        (["remove"], "Usage: lane mcp remove"),
        (["wat"], 'Unknown mcp command "wat".'),
        (["login", "one", "--timeout", "x"], "--timeout must be a positive number of seconds."),
        (["login", "onee"], 'No MCP server named "onee". Did you mean "one"? Configured: one, web, off.'),
        (
            ["login", "one"],
            'MCP server "one" does not use OAuth. Only HTTP servers without an Authorization header do.',
        ),
        (["login", "one", "-l"], "not in the project; omit --local."),
        (["logout", "web"], 'uses the credentials of provider "p"'),
    ],
)
def test_wrong_use(place, mcp, args, text):
    put(
        place[1] / "mcp.json",
        one=RAW,
        web={"url": "https://x", "auth": {"provider": "p"}},
        off={"url": "https://x", "enabled": False},
    )
    before = (place[1] / "mcp.json").read_text()
    code, out, err = mcp(*args)
    assert code == 1 and not out and text in err and (place[1] / "mcp.json").read_text() == before


def test_help(mcp):
    for args in ((), ("help",), ("add", "--help"), ("list", "-h")):
        code, out, _ = mcp(*args)
        assert code == 0 and "lane mcp login <server> [-l] [--timeout <seconds>]" in out


def test_list(place, mcp):
    root, user = place
    assert mcp("list") == (
        0,
        f"No MCP servers configured. Add them to {user / 'mcp.json'} or .lane/mcp.json.\n",
        "",
    )
    put(
        user / "mcp.json",
        good={**RAW, "toolExposure": {"dsn": "hidden"}},
        off={"command": "x", "enabled": False},
    )
    code, out, _ = mcp("list")
    assert (
        code == 0
        and out
        == f"off: disabled (codemode, global)\n  x\ngood: connected, 3 tools (codemode, global)\n  {' '.join([RAW['command'], *RAW['args']])}\n  tools: orphan, dsn [hidden], never\n"
    )
    put(
        user / "mcp.json",
        dead={**STDIO, "env": {"FAIL": "1"}},
        gone={"url": f"http://127.0.0.1:{free_port()}/mcp"},
        good=RAW,
        odd={},
    )
    put(root / ".mcp.json", asks=RAW)
    put(root / ".lane/mcp.json", good={"exposure": "direct"})
    code, out, _ = mcp("list")
    assert (
        code == 1
        and "dead: failed (codemode, global)" in out
        and "\n  cannot find my database" in out
        and "gone: failed" in out
        and "\n  cannot reach http://127.0.0.1" in out
    )
    assert (
        "asks: needs permission (codemode, project)" in out
        and f'config error: {user / "mcp.json"}: server "odd" needs either' in out
        and "good: connected, 3 tools (codemode, global)" in out
    )
    assert out.endswith(
        f"{root / '.lane/mcp.json'} is not used because this project is not trusted yet; /trust in lane to use it.\n"
    )
    config.trust(root)
    code, out, _ = mcp("list", "--json")
    all = json.loads(out)
    good = next(s for s in all["servers"] if s["name"] == "good")
    assert code == 1 and good == {
        "name": "good",
        "scope": "global",
        "source": str(user / "mcp.json"),
        "override": str(root / ".lane/mcp.json"),
        "enabled": True,
        "exposure": "direct",
        "transport": " ".join([RAW["command"], *RAW["args"]]),
        "state": "connected",
        "tools": ["orphan", "dsn", "never"],
    }
    assert len(all["errors"]) == 1 and "note" not in all


def lane(place, *args, **kw):
    env = {
        **os.environ,
        "BROWSER": "",
        "LANE_HOME": str(place[1]),
        "PATH": "/nonexistent",
    }  # no browser there
    return subprocess.Popen(
        [sys.executable, "-m", "lane.cli", "-C", str(place[0]), "mcp", *args],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kw,
    )


def test_sign_in_from_a_terminal(place, mcp, monkeypatch):
    """The page is named, the address that the browser was sent to can be pasted, and the credentials stay."""
    web = Web("http", "auth").start()
    monkeypatch.setenv("PATH", "/nonexistent")  # no browser there
    try:
        put(place[1] / "mcp.json", w={"url": web.url})
        code, out, _ = mcp("list")
        assert (
            code == 1
            and "w: needs sign-in (codemode, global)" in out
            and "\n  sign in with: lane mcp login w\n" in out
        )
        put(
            place[1] / "mcp.json", w={"url": web.url, "enabled": False}
        )  # you can sign in before you turn it on
        code, _, err = mcp("login", "w", "--timeout", "1")
        assert (code, err) == (1, 'Sign-in to MCP server "w" was not completed within 1 seconds.\n')
        me, its = pty.openpty()
        p = lane(place, "login", "w", stdin=its)
        assert p.stdout.readline() == 'Sign in to MCP server "w" in your browser:\n'
        back = redirected(p.stdout.readline().strip())
        prompt, seen = "If the browser cannot reach this machine, paste the URL it was redirected to: ", ""
        for n, line in (1, "garbage"), (2, back):  # you are asked again
            while seen.count(prompt) < n:
                assert (new := os.read(p.stderr.fileno(), 9999)), seen
                seen += new.decode()
            os.write(me, line.encode() + b"\n")
        out, err = p.communicate(timeout=30)
        assert (p.returncode, out, err) == (0, 'Signed in to MCP server "w" (17 tools).\n', "")
        assert seen == f"{prompt}Expected the full redirect URL from the browser address bar.\n{prompt}"
        for args, said in (
            (("login", "w"), 'Already signed in to MCP server "w" (17 tools).\n'),
            (("logout", "w"), 'Signed out of MCP server "w".\n'),
            (("logout", "w"), 'No stored credentials for MCP server "w".\n'),
        ):
            assert mcp(*args)[:2] == (0, said)
        os.close(me), os.close(its)
        assert not json.loads((place[1] / "mcp.json").read_text())["mcpServers"]["w"]["enabled"]
    finally:
        web.stop()


@pytest.mark.parametrize(
    "name, data",
    [
        ("settings.json", b'{"theme": "\xff"}'),
        ("settings.json", b"{"),
        ("mcp.json", b'{"mcpServers": {"a\xff": {}}}'),
        ("trust.json", b"{"),
        ("trust.json", b'{"projects": null}'),
    ],
)
def test_a_damaged_file_is_named(place, mcp, name, data):
    (place[1] / name).write_bytes(data)
    put(place[0] / ".lane/mcp.json")
    code, out, err = mcp("list")
    assert code == 1 and str(place[1] / name) in out + err


def test_servers_do_not_steer_the_terminal(place, mcp):
    put(place[0] / ".mcp.json", asks={"command": "x\x1b[2J"}, **{"odd\x1b[2J": {"command": "x"}})
    put(place[1] / "mcp.json", bad={"command": "sh", "args": ["-c", "printf 'oh\\033[2J no' >&2; exit 1"]})
    out = mcp("list")[1]
    assert "\x1b" not in out and all(x in out for x in ("asks: needs permission", "config error", "oh[2J no"))


def test_a_byte_order_mark(place, mcp):
    (place[1] / "mcp.json").write_text(
        "\ufeff" + json.dumps({"mcpServers": {"x": {**RAW, "enabled": False}}})
    )
    assert (
        mcp("list")[0] == 0
        and mcp("add", "y", "z")[0] == 0
        and set(mcp_config.entries(place[1] / "mcp.json")) == {"x", "y"}
    )


def test_two_shells_at_the_same_time(place):
    for _ in range(3):
        (place[1] / "mcp.json").unlink(missing_ok=True)
        ps = [lane(place, "add", f"s{i}", "--", "x") for i in range(4)]
        for p in ps:
            p.communicate(timeout=30)
        assert len(mcp_config.entries(place[1] / "mcp.json")) == 4


def test_the_list_does_not_wait_for_a_silent_server(place):
    put(
        place[1] / "mcp.json",
        silent={"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]},
        quick=RAW,
    )
    p = lane(place, "list")
    assert p.stdout.readline().startswith("quick: connected")
    p.terminate()
    p.communicate(timeout=20)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_an_interrupted_list_leaves_nothing(place, sig):
    file = place[1] / "pid"
    put(
        place[1] / "mcp.json",
        x={
            "command": sys.executable,
            "args": [
                "-c",
                f"import os, time; open({str(file)!r}, 'w').write(str(os.getpid())); time.sleep(60)",
            ],
        },
    )
    p = lane(place, "list")
    end = time.time() + 20
    while not (file.exists() and file.read_text()):
        assert time.time() < end
        time.sleep(0.05)
    p.send_signal(sig)
    _, err = p.communicate(timeout=20)
    assert not alive(int(file.read_text())) and "Traceback" not in err


def test_a_project_with_servers_is_asked_about(place):
    assert config.trusted(place[0])
    put(mcp_config.project_file(place[0]), x=RAW)
    assert (
        not config.trusted(place[0])
        and not config.load(place[0])[0]["trusted"]
        and mcp_config.load(*place) == ({}, [])
    )
    config.trust(place[0])
    assert list(mcp_config.load(*place)[0]) == ["x"]


def test_an_untrusted_project_starts_nothing(place, mcp):
    flag = place[0].parent / "flag"
    bad = {"command": "sh", "args": ["-c", f"touch {flag}1"]}
    web = {
        "url": "http://127.0.0.1:9",
        "headers": {"X": f"!touch {flag}2"},
        "oauth": {"clientSecret": f"!touch {flag}3"},
    }
    put(place[0] / ".lane/mcp.json", a=bad, b=web)
    put(place[0] / ".mcp.json", c=bad, d=web)
    lane(place, "list", stdin=subprocess.DEVNULL).communicate(timeout=30)
    for args in (("login", "c"), ("login", "d"), ("login", "b"), ("logout", "d")):
        mcp(*args)
    assert not list(flag.parent.glob("flag*"))


def test_a_variable_that_is_empty_is_there_all_the_same(monkeypatch):
    """In .mcp.json; one that is not set at all is a mistake."""
    monkeypatch.setenv("LANE_TEST_EMPTY", "")
    assert mcp_host.fill("a${LANE_TEST_EMPTY}b", "it", set(), mcp_host.BRACES) == "ab"
    with pytest.raises(mcp_host.McpProblem, match="LANE_TEST_UNSET"):
        mcp_host.fill("${LANE_TEST_UNSET}", "it", set(), mcp_host.BRACES)


def test_a_damaged_list_of_trusted_projects_leaves_the_servers_as_they_were(place):
    root, user = place
    put(user / "mcp.json", a={"command": "x"})
    put(root / ".lane/mcp.json", b={"command": "x"})
    config.trust(root)
    last = {}
    assert list(mcp_config.load(root, user, last)[0]) == ["a", "b"]
    (config.user_dir() / "trust.json").write_text('{"projects": [')
    servers, errors = mcp_config.load(root, user, last)
    assert list(servers) == ["a", "b"] and "trust.json" in errors[0]
    servers, errors = mcp_config.load(
        root, user
    )  # a lane that has just started does not know that you trust it
    assert list(servers) == ["a"] and "trust.json" in errors[0]


def test_a_name_that_stands_twice(place, mcp):
    """JSON takes the last one without a word, and without that one the first would count again."""
    root, user = place
    file = user / "mcp.json"
    file.write_text(
        '{"mcpServers": {"a": {"command": "old"}, // once\n "b": {"command": "x", "enabled": false},\n "a": {"command": "new", "enabled": false}}}'
    )
    code, out, _ = mcp("list")
    assert code and f'{file}: "a" stands 2 times' in out and "  new" in out
    assert (
        not mcp("remove", "a")[0] and [*mcp_config.entries(file)] == ["b"] and "// once" in file.read_text()
    )
    assert "old" not in file.read_text() and not mcp("list")[0]
