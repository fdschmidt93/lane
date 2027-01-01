"""mcp.json and `lane mcp`: the fields, options, texts and exit codes of pi."""

import json
import os
import pty
import subprocess
import sys
import time

import pytest
from test_mcp import RAW, alive, auth, redirected  # noqa: F401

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


def test_a_wrong_field_is_named():
    oauth = lambda **fields: {"url": "https://x", "oauth": fields}
    for raw, text in (
        ({"command": "x", "enabled": 1}, "enabled must be a boolean"),
        ({"command": "x", "timeout": 0}, "timeout must be a positive number of seconds"),
        ({"command": "x", "toolExposure": {"a": 1}}, 'toolExposure "a" must be one of'),
        ({"command": "x", "args": "a b"}, "args must be an array of strings"),
        ({"command": "x", "env": {"A": 1}}, "env must map names to strings"),
        ({"command": "https://x.example/mcp"}, "is an address, not a program"),
        ({"url": "http://[x/mcp"}, "url must be an http or https URL"),
        ({}, 'needs either "command" (stdio) or "url" (streamable HTTP)'),
        ({"command": "x", "type": "http"}, "needs either"),
        ([], "must be an object"),
        ({"url": "http://x", "auth": {"provider": "p"}}, "auth requires an https URL"),
        (oauth(callbackPort="80"), "oauth.callbackPort must be a port number"),
        (oauth(callbackUrl="http://example.org/cb"), "must be an http URI on localhost"),
        (oauth(callbackUrl="http://localhost:1/cb", callbackPort=2), "name different ports"),
        (oauth(clientRegistration="cimd"), "is not supported"),
        (oauth(authServerMetadataUrl="http://idp.example/x"), "must be an https URL"),
    ):
        assert text in (wrong(raw) or "nothing is wrong"), raw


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
    servers = lambda file=file: json.loads(file.read_text())["mcpServers"]
    options = "--env A=b=c --env K=${KEY} --cwd ~/x --exposure direct --description files"
    code, out, err = mcp("add", "fs", *options.split(), *"-- npx -y srv --url .".split())
    assert code == 0 and str(file) in out and "lane mcp list" in out and not err
    assert servers()["fs"] == {
        "command": "npx",
        "args": ["-y", "srv", "--url", "."],
        "env": {"A": "b=c", "K": "${KEY}"},
        "cwd": "~/x",
        "exposure": "direct",
        "description": "files",
    }
    assert file.stat().st_mode & 0o777 == 0o600
    code, out, _ = mcp("add", "fs", "uvx", "--from", "x", "-l")  # after two words all belongs to the command
    assert code == 0 and out.startswith("Replaced")
    assert servers()["fs"] == {"command": "uvx", "args": ["--from", "x", "-l"]}
    assert mcp("add", "my-tools", "srv", "--help")[0] == 0 and servers()["my-tools"]["args"] == ["--help"]
    mcp(*"add docs --url https://x/mcp --bearer-token-env-var DOCS --header X=1".split())
    headers = {"X": "1", "Authorization": "Bearer ${DOCS}"}
    assert servers()["docs"] == {"url": "https://x/mcp", "headers": headers}
    oauth = "--oauth-client-id id --oauth-client-secret !pass --oauth-callback-port 80 --oauth-client-name n --oauth-client-registration dcr"
    code, out, _ = mcp(*"add -l o --url https://x/mcp".split(), *oauth.split())
    assert code == 0 and "not trusted" in out and "lane mcp login o" in out
    assert servers(own)["o"]["oauth"] == {
        "clientId": "id",
        "clientSecret": "!pass",
        "callbackPort": 80,
        "clientName": "n",
        "clientRegistration": "dcr",
    }
    code, _, err = mcp("add", "my_tools", "x")
    assert code == 1 and 'conflicts with "my-tools"' in err and "my_tools" not in servers()

    for args, where in ((("o",), f"{own}; use --local"), (("fs", "--local"), f"{file}; omit --local")):
        code, _, err = mcp("remove", *args)  # it is in the other file
        assert code == 1 and where in err
    assert mcp("remove", "o", "-l")[0] == 0 and "o" not in servers(own)
    put(own, fs={"enabled": False})
    code, out, _ = mcp("remove", "fs")
    assert code == 0 and "`lane mcp remove -l fs`" in out and "fs" not in servers()  # the rest of it
    own.write_text("{ broken")
    assert mcp("remove", "my-tools")[0] == 0 and [*servers()] == ["docs"]
    assert mcp("remove", "zz")[0] == 1
    file.write_text('{"mcpServers": []}')
    code, _, err = mcp("add", "a", "x")
    assert code == 1 and str(file) in err and file.read_text() == '{"mcpServers": []}'


def test_wrong_use(place, mcp):
    """It is said, and nothing is changed."""
    file = place[1] / "mcp.json"
    put(file, one=RAW, web={"url": "https://x", "auth": {"provider": "p"}})
    before = file.read_text()
    for line, text in (
        ("add", "Usage: lane mcp add <server>"),
        ("add x --env A -- c", '--env expects KEY=VALUE, got "A".'),
        ("add x --url http://x --env A=b", "--env only applies to stdio servers."),
        ("add x --url http://x --header Authorization:Basic_abc==", "--header expects KEY=VALUE"),
        ("add x https://x.example/mcp", "lane mcp add x --url"),
        ("add a.b c", 'invalid server name "a.b"'),
        ("add x --wat", "Unknown option --wat."),
        ("add x --url", "--url needs a value."),
        ("wat", 'Unknown mcp command "wat".'),
        ("login one --timeout x", "--timeout must be a positive number"),
        ("login onee", 'Did you mean "one"?'),
        ("login one", "does not use OAuth"),
        ("login one -l", "omit --local"),
        ("logout web", 'uses the credentials of provider "p"'),
    ):
        code, out, err = mcp(*line.split())
        assert code == 1 and not out and text in err and file.read_text() == before, line
    for line in "", "help", "add --help":
        code, out, _ = mcp(*line.split())
        assert code == 0 and "lane mcp login <server> [-l] [--timeout <seconds>]" in out


def test_list(place, mcp):
    root, user = place
    code, out, _ = mcp("list")
    assert code == 0 and str(user / "mcp.json") in out  # where they would be
    good = {**RAW, "toolExposure": {"env": "hidden"}}
    put(user / "mcp.json", good=good, off={"command": "x", "enabled": False})
    code, out, _ = mcp("list")
    assert code == 0 and "off: disabled" in out and "good: connected, 3 tools" in out
    assert " ".join([RAW["command"], *RAW["args"]]) in out and "tools: orphan, env [hidden], never" in out
    dead = {"command": "sh", "args": ["-c", "echo cannot find my database >&2; exit 1"]}
    put(user / "mcp.json", dead=dead, good=RAW, odd={})
    put(root / ".mcp.json", asks=RAW)
    put(root / ".lane/mcp.json", good={"exposure": "direct"})
    code, out, _ = mcp("list")
    assert code == 1 and "dead: failed" in out and "cannot find my database" in out
    assert "asks: needs permission (project)" in out and 'server "odd" needs either' in out
    assert "good: connected, 3 tools" in out
    assert f"{root / '.lane/mcp.json'} is not used" in out and "/trust" in out
    config.trust(root)
    code, out, _ = mcp("list", "--json")
    all = json.loads(out)
    assert code == 1 and next(s for s in all["servers"] if s["name"] == "good") == {
        "name": "good",
        "scope": "global",
        "source": str(user / "mcp.json"),
        "override": str(root / ".lane/mcp.json"),
        "enabled": True,
        "exposure": "direct",
        "transport": " ".join([RAW["command"], *RAW["args"]]),
        "state": "connected",
        "tools": ["orphan", "env", "never"],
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


def test_sign_in_from_a_terminal(place, mcp, auth, monkeypatch):  # noqa: F811
    """The page is named, the address that the browser was sent to can be pasted, and the credentials stay."""
    monkeypatch.setenv("PATH", "/nonexistent")  # no browser there
    file = place[1] / "mcp.json"
    put(file, w={"url": auth})
    code, out, _ = mcp("list")
    assert code == 1 and "w: needs sign-in" in out and "lane mcp login w" in out
    put(file, w={"url": auth, "enabled": False})  # you can sign in before you turn it on
    code, _, err = mcp("login", "w", "--timeout", "0.5")
    assert code == 1 and "not completed within 0.5 seconds" in err
    me, its = pty.openpty()
    p = lane(place, "login", "w", stdin=its)
    assert 'Sign in to MCP server "w"' in p.stdout.readline()
    back = redirected(p.stdout.readline().strip())
    prompt, seen = "paste the URL it was redirected to: ", ""
    for n, line in (1, "garbage"), (2, back):  # you are asked again
        while seen.count(prompt) < n:
            assert (new := os.read(p.stderr.fileno(), 9999)), seen
            seen += new.decode()
        os.write(me, line.encode() + b"\n")
    out, err = p.communicate(timeout=30)
    os.close(me), os.close(its)
    assert p.returncode == 0 and out.startswith("Signed in") and not err
    assert "Expected the full redirect URL" in seen
    for what, said in ("login", "Already signed in"), ("logout", "Signed out"), ("logout", "No stored"):
        code, out, _ = mcp(what, "w")
        assert code == 0 and out.startswith(said)
    assert not json.loads(file.read_text())["mcpServers"]["w"]["enabled"]


@pytest.mark.parametrize(
    "name, data",
    [
        ("settings.json", b"{"),
        ("mcp.json", b'{"mcpServers": {"a\xff": {}}}'),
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


def test_two_shells_at_the_same_time(place):
    ps = [lane(place, "add", f"s{i}", "--", "x") for i in range(4)]
    for p in ps:
        p.communicate(timeout=30)
    assert len(mcp_config.entries(place[1] / "mcp.json")) == 4


def test_a_list_with_a_silent_server(place):
    """The others are shown at once, and when you have enough of waiting nothing stays behind."""
    file = place[1] / "pid"
    silent = {"command": "/bin/sh", "args": ["-c", f"echo $$ > {file}; exec /bin/sleep 60"]}
    put(place[1] / "mcp.json", silent=silent, quick=RAW)
    p = lane(place, "list")
    assert p.stdout.readline().startswith("quick: connected")
    end = time.time() + 20
    while not (file.exists() and file.read_text()):
        assert time.time() < end
        time.sleep(0.05)
    p.terminate()
    _, err = p.communicate(timeout=20)
    assert not alive(int(file.read_text())) and "Traceback" not in err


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
    for args in (("list",), ("login", "c"), ("login", "d"), ("login", "b"), ("logout", "d")):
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
