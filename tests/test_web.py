"""The web layer: a real server with real sessions behind it, over HTTP and in a browser; the model is a fake one."""

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import httpx2 as httpx
import pytest
import uvicorn
from browser import Browser, Page
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route

import lane
from lane import embed
from lane.web import Web, visitor

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
DOCS = Path(__file__).parent.parent / "docs/embedding.md"
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def serve(model, tmp_path, monkeypatch):
    """serve(**options) -> address of an app with lane.web(**options) at /lane, whose visitors say who they are in a cookie."""
    running = []
    monkeypatch.setattr("lane.web.SWEEP", 0.2)

    def start(allow=lambda r: r.cookies.get("who"), port=0, **options):
        web = Web(tmp_path / "project", allow, **options)
        s = socket.create_server(("127.0.0.1", port))
        own = Route(
            "/own",
            lambda r: HTMLResponse(re.search(r"```html\n(<!DOCTYPE.*?)```", DOCS.read_text(), re.S)[1]),
        )
        server = uvicorn.Server(
            uvicorn.Config(
                Starlette(routes=[Mount("/lane", web.app()), own]),
                log_level="warning",
                timeout_graceful_shutdown=0.2,
            )
        )  # for open pages, whose events never end

        async def run():
            await server.serve([s])
            await web.close()

        t = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        t.start()
        running.append((server, t))
        start.web, start.stop = web, lambda: setattr(server, "should_exit", True) or t.join(20)
        return f"http://127.0.0.1:{s.getsockname()[1]}/lane"

    yield start
    for server, t in running:
        server.should_exit = True
        t.join(20)


class Visitor:
    def __init__(self, url, who="anna", **headers):
        self.http = httpx.Client(base_url=url, headers={"Cookie": f"who={who}", **headers}, timeout=60)

    def get(self, path, status=200):
        r = self.http.get(path)
        assert r.status_code == status, r.text
        return r.json()

    def post(self, path, status=200, **data):
        r = self.http.post(path, json=data)
        assert r.status_code == status, r.text
        return r.json()

    def events(self, id, last=None):
        """(id of the event, message) as they come."""
        with self.http.stream(
            "GET", f"/chats/{id}/events", headers={"Last-Event-ID": last} if last else {}
        ) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            n = None
            for line in r.iter_lines():
                if line.startswith("id: "):
                    n = line[4:]
                elif line.startswith("data: "):
                    yield n, json.loads(line[6:])
                    n = None

    def done(self, id, status="idle", timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            c = self.get(f"/chats/{id}")
            if c["status"] == status:
                return c
            time.sleep(0.1)
        raise AssertionError(c)


def follow(events, until):
    """The state that a client has when it does what the documentation says."""
    blocks, last = {}, None
    for n, m in events:
        last = n or last
        if m["type"] == "block":
            b = m["block"]
            if "add" in b:
                for k, v in b["add"].items():
                    blocks[b["id"]][k] = blocks[b["id"]].get(k, "") + v
            else:
                blocks[b["id"]] = b
        if until(m, blocks):
            return blocks, last


def over(m, blocks):
    return m["type"] == "chat" and m["chat"]["status"] == "idle"


def test_talk_and_events(serve, model):
    text = "A long answer with ünïcode, piece by piece. " * 5
    model.script["*"] = [{"bash": "echo hi"}, text, "second"]
    v = Visitor(serve())
    chat = v.post("/chats", text="Hello\nthere")
    assert re.fullmatch(r"chat-\w{12}", chat["id"]) and chat["turn"] == 1
    seen = []
    blocks, last = follow((seen.append(m) or (n, m) for n, m in v.events(chat["id"])), over)
    kinds = [b["kind"] for b in blocks.values()]
    assert kinds == ["user", "text", "tool", "text"] and seen[0] == {"type": "reset"}
    assert list(blocks.values())[-1]["md"] == text and list(blocks.values())[2]["output"] == "hi"
    assert any("add" in m.get("block", {}) for m in seen)  # what grows is not sent again and again
    state = v.get(f"/chats/{chat['id']}")
    assert (
        state["blocks"] == list(blocks.values())
        and state["event"] == last
        and state["title"] == "Hello there"
        and '"cost"' not in json.dumps(state)
    )
    # resumed: only what came after
    assert v.post(f"/chats/{chat['id']}", text="more") == {"id": chat["id"], "turn": 2}
    more, _ = follow(v.events(chat["id"], last), over)
    assert [b.get("md") or b.get("text") for b in more.values()] == ["more", "second"]
    everything, _ = follow(v.events(chat["id"], "other-5"), over)
    assert everything == {**blocks, **more}
    assert [c["id"] for c in v.get("/chats")] == [chat["id"]]
    assert "root" not in json.dumps(state) and "usage" not in json.dumps(state)


def test_visitors_are_kept_apart(serve, model):
    url = serve()
    anna, ben, nobody = Visitor(url), Visitor(url, "ben"), httpx.Client(base_url=url)
    id = anna.post("/chats", text="mine")["id"]
    anna.done(id)
    assert ben.get("/chats") == []
    for path in (f"/chats/{id}", f"/chats/{id}/events", "/chats/chat-000000000000"):
        ben.get(path, 404)
    for path in ("", "/stop", "/answer"):
        ben.post(f"/chats/{id}{path}", 404, text="x", id="ask-1", answer="yes")
    assert (
        nobody.get("/chats").status_code == 403
        and nobody.post("/chats", json={"text": "x"}).status_code == 403
    )
    assert len(model.requests) == 1


def test_a_careless_allow_is_an_error(serve):
    v = Visitor(serve(lambda r: True))  # all would see each other's chats
    assert v.http.get("/chats").status_code == 500


def test_only_our_own_pages(serve, model):
    """Another web page in the visitor's browser must not be able to use a lane that runs on this machine."""
    url = serve(lambda r: "me", names=["app.example.com", "localhost:5173"])
    host = url.split("/")[2]
    send = lambda **h: httpx.post(f"{url}/chats", content='{"text": ""}', headers={**JSON, **h}).status_code
    fine, refused = 400, 403  # an empty message is refused later
    assert (
        send()
        == send(Origin=f"http://{host}")
        == send(Host="app.example.com", Origin="https://app.example.com")
        == fine
    )
    assert (
        send(Origin="http://localhost:5173")
        == send(Host="localhost:9")
        == send(Host="[::1]:9")
        == send(Host="192.168.1.5")
        == fine
    )
    assert (
        send(Host="evil.example")
        == send(Host="evil.example", Origin="http://evil.example")
        == send(Host="localhost.evil.example")
        == refused
    )
    assert (
        send(Origin="http://evil.example")
        == send(Origin="null")
        == send(Origin="http://localhost:3000")
        == send(Origin="http://127.0.0.1:1")
        == refused
    )
    assert send(Host="") == send(Host="[") == refused
    assert (
        httpx.post(
            f"{url}/chats", content='{"text": "x"}', headers={"Content-Type": "text/plain"}
        ).status_code
        == 415
    )
    asked = httpx.options(
        f"{url}/chats", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"}
    )
    assert (
        asked.status_code == 204 and asked.headers["access-control-allow-origin"] == "http://localhost:5173"
    )
    asked = httpx.options(
        f"{url}/chats", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"}
    )
    assert asked.status_code == 403 and "access-control-allow-origin" not in asked.headers
    assert not model.requests


def test_token(serve, model, capsys):
    url = serve(None, token="t0ken")
    v = Visitor(url, Authorization="Bearer t0ken")
    for h in (
        {},
        {"Authorization": "Bearer t0ke"},
        {"Authorization": "t0ken"},
        {"Authorization": "Bearer ü".encode()},
    ):
        r = httpx.get(f"{url}/chats", headers=h)
        assert r.status_code == 401 and "t0ken" not in r.text
    id = v.post("/chats", text="x")["id"]
    assert v.done(id)["cost"] == pytest.approx(0.002)
    # an app that has the token can speak for its visitors
    assert Visitor(url, Authorization="Bearer t0ken", **{"Lane-Visitor": "7"}).get("/chats") == []
    lane.web(".")  # no token given: a new one is printed
    a = capsys.readouterr().err
    lane.web(".")
    assert "token" in a and a != capsys.readouterr().err


def test_limits(serve, model):
    url = serve(
        max_text=20, chats_per_day=3, cap=0.021
    )  # a call is refused if it could go over the cap: here the fifth
    v = Visitor(url)
    for bad in ({}, {"text": 5}, {"text": "  "}, {"text": None}):
        v.post("/chats", 400, **bad)
    v.post("/chats", 413, text="x" * 21)
    assert (
        v.http.post("/chats", content=b"[1]", headers=JSON).status_code
        == v.http.post("/chats", content=b"{", headers=JSON).status_code
        == 400
    )
    assert v.http.post("/chats", content=b"x" * 10_000, headers=JSON).status_code == 413
    ids = [v.post("/chats", text=f"n{i}")["id"] for i in range(3)]
    assert "too many" in v.post("/chats", 429, text="one more")["error"]
    ben = Visitor(url, "ben")
    ben.done(ben.post("/chats", text="ben may")["id"])
    for id in ids:  # so that nobody else takes a step of the script
        v.done(id)
    model.script["*"] = [{"python": "1"}] * 9
    v.post(f"/chats/{ids[0]}", text="again")
    c = v.done(ids[0], "failed")
    assert c["blocks"][-1]["text"] == "This conversation has reached its limit." and c["kind"] == "cap"
    assert next(c for c in v.get("/chats") if c["id"] == ids[0])["kind"] == "cap"


def test_unused_chats_end_and_come_back(serve, model):
    v = Visitor(serve(cap=1))
    model.script["*"] = [{"python": "agent('look', name='helper').wait()"}, "one", "two"]
    model.script["helper"] = ["found it"]
    id = v.post("/chats", text="first")["id"]
    v.done(id)
    web = serve.web
    before = v.get(f"/chats/{id}")
    web.idle, end = 0, time.time() + 20
    while web.chats and time.time() < end:
        time.sleep(0.2)
    assert not web.chats and not web.family
    web.idle = 600
    after = v.get(f"/chats/{id}")  # from disk, no process is started for it
    for agent in (None, "helper"):  # the order between two agents does not matter
        assert (
            [b for b in after["blocks"] if b.get("agent") == agent]
            == [b for b in before["blocks"] if b.get("agent") == agent]
            != []
        )
    assert after["agents"] == before["agents"]
    assert [b.get("md") for b in after["blocks"] if b.get("agent") == "helper"][-1] == "found it"
    assert not web.chats[id].open
    cost = web.known[id]["cost"]
    assert cost == pytest.approx(0.006)
    v.post(f"/chats/{id}", text="second")
    c = v.done(id)
    assert [b["md"] for b in c["blocks"] if b["kind"] == "text" and b.get("final") and "agent" not in b] == [
        "one",
        "two",
    ]
    assert "one" in model.text() and web.known[id]["cost"] == pytest.approx(
        0.008
    )  # what it cost before counts


def test_a_chat_that_was_left_with_a_timer_ends(serve, model):
    model.script["*"] = [
        {
            "python": "from lane.api import loop, wake\nloop.timer(0.5, lambda: wake('look again'), repeat=True)"
        }
    ] + ["looked"] * 90
    v = Visitor(serve(idle_seconds=1.5))
    v.done(v.post("/chats", text="look")["id"])
    end = time.time() + 20
    while serve.web.chats:
        assert time.time() < end
        time.sleep(0.2)


def test_a_job_that_was_left_makes_room(serve, model):
    model.script["*"] = [{"python": "bg(bash, 'sleep 1000', name='server')"}, "it runs"]
    url = serve(idle_seconds=3, active_total=1)
    id = Visitor(url).post("/chats", text="x")["id"]
    Visitor(url).done(id, "waiting")
    ben = Visitor(url, "ben")
    ben.post("/chats", 429, text="hello")
    end = time.time() + 20
    while ben.http.post("/chats", json={"text": "hello"}).status_code == 429:
        assert time.time() < end
        time.sleep(0.2)
    assert id not in serve.web.chats or not serve.web.chats[id].open


def test_few_processes(serve, model):
    v = Visitor(serve(active_per_visitor=2))
    slow = {"bash": "sleep 30"}
    a = v.post("/chats", text="a")["id"]
    v.done(a)
    model.script["*"] = [slow, slow]
    b, c = v.post("/chats", text="b")["id"], v.post("/chats", text="c")["id"]
    web = serve.web
    assert not web.chats[a].open and web.chats[b].open and web.chats[c].open  # the unused one has made room
    assert "still at work" in v.post("/chats", 429, text="d")["error"]
    v.post(f"/chats/{a}", 429, text="again")
    while model.script["*"]:  # until both are at work, else c takes the answer that is for a
        time.sleep(0.02)
    v.post(f"/chats/{b}/stop")
    v.done(b, "stopped")
    model.script["*"] = ["fine"]
    v.post(f"/chats/{a}", text="again")
    assert v.done(a)["blocks"][-1]["md"] == "fine"


def test_stop_at_once_and_time_limit(serve, model):
    v = Visitor(serve(timeout=2))
    model.script["*"] = [{"bash": "sleep 30"}] * 2
    id = v.post("/chats", text="x")["id"]
    v.post(f"/chats/{id}/stop")  # its process is still starting
    v.done(id, "stopped", 15)
    model.script["*"] = [{"bash": "sleep 30"}]
    v.post(f"/chats/{id}", text="y")
    start = time.time()
    assert any("too long" in b.get("text", "") for b in v.done(id, "stopped", 15)["blocks"])
    assert time.time() - start < 10
    model.script["*"] = ["still here"]
    v.post(f"/chats/{id}", text="z")
    assert v.done(id)["blocks"][-1]["md"] == "still here"


def test_the_time_limit_is_that_of_one_message(serve, model, tmp_path):
    """Not of the chat: jobs may run on for long, and timers wake the agent hours later."""
    v, web, there = Visitor(serve()), serve.web, tmp_path / "project"
    model.script["*"] = [
        {"python": "bg(bash, 'sleep 1000', name='server')"},
        "it runs",
        {"bash": "until test -e go; do sleep 0.05; done", "wait": 60},
        "said hi",
    ]
    id = v.post("/chats", text="x")["id"]
    v.done(id, "waiting")
    web.chats[id].began -= 100  # it has waited that long
    v.post(f"/chats/{id}", text="say hi")
    web.timeout = 50
    time.sleep(1)  # it looks each 0.2 s
    (there / "go").touch()
    v.done(id, "waiting")
    assert v.get(f"/chats/{id}")["blocks"][-1]["md"] == "said hi"
    web.timeout = None
    timer = "import os\nfrom lane.api import loop, wake\nloop.timer(0.2, lambda: os.path.exists('later') and wake('look'), repeat=True)"
    model.script["*"] = [{"python": timer}, "I wait", {"bash": "rm later; sleep 1", "wait": 60}, "looked"]
    id = v.post("/chats", text="y")["id"]
    v.done(id)
    web.chats[id].began -= 100
    web.timeout = 50
    (there / "later").touch()
    end = time.time() + 30
    while "looked" not in (
        said := [b.get("md") or b.get("text", "") for b in v.get(f"/chats/{id}")["blocks"]]
    ):
        assert time.time() < end and not any("too long" in x for x in said)
        time.sleep(0.1)


def test_questions(serve, model):
    url = serve()
    anna, ben = Visitor(url), Visitor(url, "ben")
    model.script["*"] = [
        {"python": "from lane.api import ask; print(ask('Which?', ['a', 'b']), ask('Why?'))"},
        "ok",
    ]
    id = anna.post("/chats", text="x")["id"]
    q = next(m["question"] for _, m in anna.events(id) if m["type"] == "question")
    assert (
        q["text"] == "Which?" and q["options"] == ["a", "b"] and anna.get(f"/chats/{id}")["questions"] == [q]
    )
    other = ben.post("/chats", text="y")["id"]
    ben.post(f"/chats/{other}/answer", 404, id=q["id"], answer="a")  # not in his own chat either
    anna.post(f"/chats/{id}/answer", 400, id=q["id"], answer=5)
    anna.post(f"/chats/{id}/answer", 404, id=["x"], answer="a")
    anna.post(f"/chats/{id}/answer", id=q["id"], answer="b")
    events = anna.events(id)
    q = next(
        m["question"] for _, m in events if m["type"] == "question" and m["question"].get("text") == "Why?"
    )
    anna.post(f"/chats/{id}/answer", id=q["id"], answer=None)
    c = anna.done(id)
    assert c["questions"] == [] and next(b for b in c["blocks"] if b["kind"] == "tool")["output"] == "b None"


def test_a_question_stays_while_somebody_listens(serve, model):
    v = Visitor(serve(idle_seconds=0.5))
    model.script["*"] = [{"python": "from lane.api import ask; print(ask('Which?', ['a', 'b']))"}, "ok"]
    id = v.post("/chats", text="x")["id"]
    events = v.events(id)
    next(1 for _, m in events if m["type"] == "question")
    time.sleep(1.5)
    assert v.get(f"/chats/{id}")["questions"]
    serve.web.idle = 2
    events.close()
    chat, end = serve.web.chats[id], time.time() + 5
    while chat.watchers and time.time() < end:
        time.sleep(0.01)
    assert (
        time.time() - chat.seen < 1 and v.get(f"/chats/{id}")["questions"]
    )  # it may come back, as a page does that is loaded again
    assert (
        next(b for b in v.done(id, timeout=10)["blocks"] if b["kind"] == "tool")["output"] == "None"
    )  # now nobody is going to answer


def test_functions_know_their_visitor(serve, model):
    def orders() -> list:
        "Orders of whoever asks."
        return [visitor.get()]

    async def later() -> str:
        return visitor.get()

    url = serve(tools=[orders, later])
    model.script["*"] = [{"python": "print(orders(), later())"}, "ok"] * 2
    for who in ("anna", "ben"):
        v = Visitor(url, who)
        c = v.done(v.post("/chats", text="x")["id"])
        assert next(b for b in c["blocks"] if b["kind"] == "tool")["output"] == f"['{who}'] {who}"


def test_visitors_do_not_see_what_is_wrong_here(serve, model, caplog, tmp_path):
    model.script["*"] = [{"status": 500, "text": f"nobody answers at {model.url}"}]
    v = Visitor(serve())
    with caplog.at_level(logging.WARNING, "lane.web"):
        c = v.done(v.post("/chats", text="x")["id"], "failed")
    assert c["blocks"][-1]["text"] == "Something went wrong here." and "127.0.0.1" not in json.dumps(c)
    assert "turn failed" in caplog.text
    v = Visitor(serve(python="/nowhere/python"))
    c = v.done(v.post("/chats", text="x")["id"], "failed")
    assert "nowhere" not in json.dumps(c) and "/nowhere/python" in caplog.text
    v = Visitor(serve(maxAgents=7))  # with the same settings it would use the lane that runs
    (tmp_path / "home/settings.json").write_text("{nonsense")
    assert v.post("/chats", 503, text="x")["error"] == "The assistant is not available right now."
    assert len(v.get("/chats")) == 2 and "settings.json" in caplog.text


def test_mistakes_show_when_the_app_starts(model, tmp_path):
    project = tmp_path / "project"
    for error, says, options in (
        (NotADirectoryError, "no folder", {"cwd": tmp_path / "nothing"}),
        (TypeError, "no setting instruction", {"instruction": "x"}),
        (TypeError, "cap is a number", {"cap": "0.5"}),
        (ValueError, "readonly", {"sandbox": "close"}),
        (lane.Failed, "nonsense-9", {"model": "nonsense-9"}),
        (lane.Failed, "no thinking level", {"thinking": "hgh"}),
        (TypeError, "allow is a function", {"allow": "anna"}),
        (TypeError, "chats_per_day", {"chats_per_day": "5"}),
    ):
        with pytest.raises(error, match=says):
            Web(**{"cwd": project, "allow": lambda r: "x", "model": "fake/m", **options})


def test_what_visitors_can_reach(serve, model, tmp_path):
    """Unless you say otherwise, an agent only reads the folder, and has none of your MCP servers."""
    (tmp_path / "home/mcp.json").write_text(
        json.dumps({"mcpServers": {"files": {"command": "no-such-program"}}})
    )
    (tmp_path / "project/shop.py").write_text("price = 5\n")
    look = "import lane.live.state as state\nfor f in (lambda: open('shop.py').read(), lambda: open('shop.py', 'a'), lambda: open('.lane/lib/x.py', 'w'), lambda: state.call('mcp.call', server='files', tool='x', args={})):\n    try: print(f())\n    except Exception as e: print(e)\nprint(mcp)"
    model.script["*"] = [{"python": look}, "ok"]
    v = Visitor(serve())
    out = next(b["output"] for b in v.done(v.post("/chats", text="x")["id"])["blocks"] if b["kind"] == "tool")
    assert (
        "price = 5" in out
        and out.count("Read-only file system") == 2
        and "no MCP server 'files' for you" in out
        and out.endswith("mcp.add('name', url=... or command=[...])")
    ), out
    assert "mcp.{" not in model.requests[0]["messages"][0]["content"]


def test_without_steps(serve, model):
    model.script["*"] = [
        {
            "python": "show('Look at this')\nshow([{'order': 7}])\nshow([{'y': 1}], y='y')\nagent('x', name='kid').wait(20)"
        },
        "secret-free",
    ]
    model.script["kid"] = [{"bash": "echo s3cret"}, "s3cret"]
    v = Visitor(serve(steps=False))
    id = v.post("/chats", text="x")["id"]
    c = v.done(id)
    assert (
        {b["kind"] for b in c["blocks"]} == {"user", "text", "say", "table", "chart"}
        and c["agents"] == []
        and "s3cret" not in json.dumps(c)
        and not any("reasoning" in b for b in c["blocks"])
    )
    assert c["blocks"][-1]["md"] == "secret-free" and "s3cret" not in json.dumps(
        [m for _, m in zip(range(4), v.events(id))]
    )


def test_without_steps_only_what_is_for_the_visitor(serve, model):
    """Not that its process is a new one, but that something has failed, and why it does not go on."""
    model.script["*"] = [{"python": "x = 1"}, "one", "two", {"status": 400, "text": "no"}]
    url = serve(steps=False, idle_seconds=0.5)
    v = Visitor(url)
    id = v.post("/chats", text="x")["id"]
    v.done(id)
    end = time.time() + 10
    while serve.web.chats.get(id) and time.time() < end:  # its process ends, as nobody is there
        time.sleep(0.05)
    v.post(f"/chats/{id}", text="y")
    assert [b.get("md") or b.get("text") for b in v.done(id)["blocks"] if b.get("md") != ""] == [
        "x",
        "one",
        "y",
        "two",
    ]
    v.post(f"/chats/{id}", text="z")
    c = v.done(id, "failed")
    assert c["blocks"][-1]["text"] == "Something went wrong here." and c["kind"] == "bad"


@pytest.mark.parametrize("steps", [True, False])
def test_the_pane_has_only_what_is_there_now(serve, model, steps):
    model.script["*"] = [
        {
            "python": "show([{'order': 7}], 'jobs')\nshow('x', 'jobs')\nshow([{'order': 8}], 'gone')\nshow([{'order': 9}], 'gone')"
        },
        "one",
        {"python": "show(None, 'gone')"},
        "two",
    ]
    v = Visitor(serve(steps=steps))
    id = v.post("/chats", text="x")["id"]
    pane = lambda blocks: {b["pane"]: b for b in blocks if "pane" in b}
    now = pane(v.done(id)["blocks"])
    assert "columns" not in now["jobs"] and now["jobs"]["md"] == "x" and "9" in now["gone"]["md"]
    _, last = follow(v.events(id), over)
    v.post(f"/chats/{id}", text="y")
    c = v.done(id)
    assert list(pane(c["blocks"])) == ["jobs"]
    assert [b["id"] for b in follow(v.events(id, last), over)[0].values() if b.get("state") == "gone"] == [
        now["gone"]["id"]
    ]  # whoever has it is told
    serve.web.chats.clear()  # as after a restart
    assert pane(v.get(f"/chats/{id}")["blocks"]) == pane(c["blocks"])
    # what is in the pane does not hide that the work was broken off
    folder = serve.web.root / ".lane/s" / id
    with open(folder / "blocks.jsonl", "a") as f:
        f.write(
            json.dumps({"id": "u", "kind": "user", "text": "go", "nr": [2**60, 1]})
            + "\n"
            + json.dumps({"id": "t", "kind": "tool", "state": "done", "nr": [2**60, 2]})
            + "\n"
        )
    (folder / "pane/x.json").write_text(
        json.dumps({"id": "p", "pane": "x", "kind": "notice", "text": "no table yet"})
    )
    serve.web.chats.clear()
    assert "interrupted" in [b["id"] for b in v.get(f"/chats/{id}")["blocks"]]


def test_the_end_of_a_very_long_past(serve, model):
    v = Visitor(serve())
    id = v.post("/chats", text="x")["id"]
    v.done(id)
    with open(serve.web.root / ".lane/s" / id / "blocks.jsonl", "a") as f:
        for i in range(20):
            f.write(json.dumps({"id": f"b{i}", "kind": "say", "md": "x" * 900_000}) + "\n")
        f.write(
            json.dumps({"id": "last", "kind": "text", "md": "THE END", "state": "done", "final": True}) + "\n"
        )
    serve.web.chats.clear()  # as after a restart
    assert v.get(f"/chats/{id}")["blocks"][-1]["md"] == "THE END"


def test_values_that_are_no_json(serve, model):
    model.script["*"] = [{"bash": "echo 1", "wait": float("inf")}, "ok"]
    v = Visitor(serve())
    id = v.post("/chats", text="x")["id"]
    v.done(id)
    strict = lambda text: json.loads(text, parse_constant=pytest.fail)
    assert (
        next(b for b in strict(v.http.get(f"/chats/{id}").text)["blocks"] if b["kind"] == "tool")["args"][
            "wait"
        ]
        == "Infinity"
    )
    assert v.http.post("/chats", content=b"[" * 90_000, headers=JSON).status_code == 400


def test_another_event_loop(model, tmp_path):
    """As with a TestClient that is not used in a `with`: that would wait for ever."""
    web = Web(tmp_path / "project", lambda r: "7")

    async def post():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(web.app()), base_url="http://localhost"
        ) as c:
            return await c.post("/chats", json={"text": "x"})

    assert asyncio.run(post()).status_code == 200
    with pytest.raises(RuntimeError, match="with TestClient"):
        asyncio.run(asyncio.wait_for(post(), 10))
    [left] = [
        o for o in embed._Lane.all.values() if o.key[1] == tmp_path / "project"
    ]  # its loop is gone, so nothing else ends it
    left.leave()
    left.started.result()[0].terminate()


def test_numbers_as_visitors_and_a_second_process(serve, model, tmp_path, caplog):
    url = serve(lambda r: int(r.cookies["who"]))
    id = Visitor(url, "7").post("/chats", text="x")["id"]
    assert Visitor(url, "0").get("/chats") == [] and [c["id"] for c in Visitor(url, "7").get("/chats")] == [
        id
    ]
    code = "import asyncio, logging, sys; from lane.web import Web; w = Web(sys.argv[1], lambda r: 1); asyncio.run(w.connect())"
    p = subprocess.run(
        [sys.executable, "-c", code, tmp_path / "project"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        timeout=30,
    )
    assert "one worker" in p.stderr


def test_a_lane_that_dies(serve, model):
    v = Visitor(serve())
    model.script["*"] = [{"bash": "sleep 30"}]
    id = v.post("/chats", text="x")["id"]
    next(1 for _, m in v.events(id) if m.get("block", {}).get("kind") == "tool")
    v.post(f"/chats/{id}", text="not read")
    next(1 for _, m in v.events(id) if m.get("block", {}).get("text") == "not read")
    pid = subprocess.run(
        ["pgrep", "-P", str(os.getpid()), "-f", "supervisor import embedded"], capture_output=True, text=True
    ).stdout.split()[-1]
    os.kill(int(pid), signal.SIGKILL)
    c = v.done(id, "stopped")
    assert [b["state"] for b in c["blocks"][-2:]] == ["failed", "withdrawn"]
    serve.web.chats.clear()  # as after a restart
    assert v.get(f"/chats/{id}")["blocks"][-2]["state"] == "withdrawn"
    model.script["*"] = ["back again"]
    end = time.time() + 20
    while time.time() < end and v.http.post(f"/chats/{id}", json={"text": "and now?"}).status_code != 200:
        time.sleep(0.5)
    time.sleep(0.5)
    blocks = v.done(id)["blocks"]
    assert (
        blocks[-1].get("md") == "back again" and "b1" not in blocks[-2]["text"]
    )  # its lost command starts no turn
    assert sum(t.get_coro().__name__ == "_sweep" for t in asyncio.all_tasks(serve.web.loop)) == 1


def test_stop_while_it_waits_and_words_in_the_news(serve, model):
    model.script["*"] = [
        {"python": "bg(bash, 'sleep 1', name='b')\nbash('sleep 2')"},
        "one",
        {"python": "bg(bash, 'sleep 1000', name='server')"},
        "it runs",
    ]
    v = Visitor(serve())
    id = v.post("/chats", text="x")["id"]
    next(1 for _, m in v.events(id) if m.get("block", {}).get("kind") == "tool")
    v.post(f"/chats/{id}", text="b")
    blocks = v.done(id)["blocks"]
    assert [b["text"] for b in blocks if b["kind"] == "user"] == ["x", "b"] and "[shell b" in next(
        b["text"] for b in blocks if b["kind"] == "event"
    )
    v.post(f"/chats/{id}", text="y")
    v.done(id, "waiting")
    v.post(f"/chats/{id}/stop")
    v.done(id, "stopped")
    time.sleep(1.5)  # now it says again what it waits for
    assert v.get(f"/chats/{id}")["status"] == "stopped"


def test_a_long_message_of_emojis(serve, model):
    v, text = Visitor(serve(max_text=1000)), "\U0001f600" * 1000  # sent as 12 bytes each
    assert v.http.post("/chats", content=json.dumps({"text": text}), headers=JSON).status_code == 200


def test_stopped_while_a_helper_writes(serve, model):
    model.script["*"] = [{"python": "agent('t', name='helper').wait()", "wait": 60}]
    model.script["helper"] = [lambda body: time.sleep(3) or "late"]
    v = Visitor(serve())
    id = v.post("/chats", text="x")["id"]
    next(
        1
        for _, m in v.events(id)
        if m.get("block", {}).get("agent") == "helper" and m["block"].get("state") == "running"
    )
    v.post(f"/chats/{id}/stop")
    assert not [b for b in v.done(id, "stopped")["blocks"] if b.get("state") == "running"]


def test_a_session_that_dies_goes_on(serve, model):
    model.script["*"] = [{"python": "import os; os.kill(os.getpid(), 9)"}, "back again"]
    v = Visitor(serve())
    c = v.done(v.post("/chats", text="x")["id"])
    assert c["blocks"][-1]["md"] == "back again" and [
        b["state"] for b in c["blocks"] if b["kind"] == "tool"
    ] == ["failed"]
    assert len(model.requests) == 2 and model.text().count("Go on") == 1  # told once, by the supervisor
    assert [b["text"] for b in c["blocks"] if b["kind"] == "user"] == ["x"]


def test_chats_that_came_with_the_project_are_not_shown(serve, model, tmp_path):
    folder = tmp_path / "project/.lane/s"
    folder.mkdir(parents=True)
    (folder / "web.jsonl").write_text(
        json.dumps(
            {"id": "chat-0", "owner": "anna", "title": "t", "made": 0, "last": 0, "cost": 0, "agents": {}}
        )
        + "\n"
    )
    v = Visitor(serve())
    assert v.get("/chats") == []
    id = v.post("/chats", text="x")["id"]
    v.done(id)
    assert [c["id"] for c in v.get("/chats")] == [id] and (tmp_path / "project/.lane/s.1/web.jsonl").exists()


def test_app_of_ones_own(model, tmp_path):
    """Mounted the documented way, with a page open when the app is told to end: nothing stays behind."""
    (tmp_path / "app.py").write_text(
        textwrap.dedent(f"""
        import lane, uvicorn
        from starlette.applications import Starlette
        from starlette.routing import Mount
        app = Starlette(routes=[Mount("/lane", lane.web({str(tmp_path / "project")!r}, allow=lambda request: "me"))])
        import socket
        s = socket.create_server(("127.0.0.1", 0))
        print(s.getsockname()[1], flush=True)
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run([s])
    """)
    )
    p = subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    v = Visitor(f"http://127.0.0.1:{p.stdout.readline().strip()}/lane")
    id = v.post("/chats", text="x")["id"]
    v.done(id)
    ended = threading.Event()

    def listen():
        with contextlib.suppress(httpx.HTTPError):
            for _ in v.events(id):
                pass
        ended.set()

    threading.Thread(target=listen, daemon=True).start()
    time.sleep(1)
    p.terminate()
    p.wait(10)
    assert ended.wait(5)
    end = time.time() + 10
    while (
        left := subprocess.run(
            ["pgrep", "-f", str(tmp_path / "project")], capture_output=True, text=True
        ).stdout
    ) and time.time() < end:
        time.sleep(0.2)
    assert not left


NODE = """
const { lane } = await import("./example.mjs"), http = await import("node:http");
const s = http.createServer((req, res) => lane(req, res, decodeURIComponent(req.headers.who))).listen(0, "127.0.0.1", () => console.log(s.address().port));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="no node")
def test_the_node_example(serve, model, tmp_path):
    """Also with a visitor whose name cannot stand in a header."""
    port = serve(None, token="t0ken").split(":")[2].split("/")[0]
    example = re.search(r"```js\n(.*?)```", DOCS.with_name("embedding-http.md").read_text(), re.S)[1]
    (tmp_path / "example.mjs").write_text(
        example.replace("port: 8010", f"port: {port}").replace("path: ", 'path: "/lane" + ')
    )
    (tmp_path / "server.mjs").write_text(NODE)
    p = subprocess.Popen(
        ["node", "server.mjs"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "LANE_TOKEN": "t0ken"},
    )
    try:
        url = f"http://127.0.0.1:{int(p.stdout.readline())}/lane"
        id = Visitor(url, Who="%C5%81ukasz").post("/chats", text="x")["id"]
        assert [c["id"] for c in Visitor(url, Who="%C5%81ukasz").get("/chats")] == [id] and Visitor(
            url, Who="Anna"
        ).get("/chats") == []
        id = Visitor(url, Who="auth0|7@example.com").post("/chats", text="x")["id"]
        assert serve.web._index()[id]["owner"] == "auth0|7@example.com"  # functions get it as it is
    finally:
        p.terminate()
        p.wait(10)


# -- in a browser ------------------------------------------------------------------------------------------------------------

EVIL = (
    """<script>window.pwned = 1</script> <img src=x onerror="window.pwned = 2">

[a](javascript:window.pwned=3) [b](data:text/html,x) [c](/logout) [https://bank.example](https://evil.example/x) [www.bank.example](https://evil.example/?www.bank.example) \
[https://ok.example/a](https://ok.example/a/b) ![d](https://evil.example/d.png) [e](https://ok.example "t")

```html
<iframe src="javascript:window.pwned=4"></iframe>
```

| <b>x</b> | y |
|---|---|
| **1** | """
    + "y" * 500
    + " |\n\n"
    + "W" * 500
    + "\n\n**never `closed"
)


@pytest.fixture
def browser(tmp_path):
    if not shutil.which("chromium"):
        pytest.skip("no chromium")
    b = Browser(tmp_path / "profile")
    yield b
    b.close()


def test_page(serve, model, browser):
    url = serve(lambda r: "me", sandbox="closed")
    model.script["*"] = [
        [{"bash": "echo one"}, {"python": "write('new.txt', 'hello\\n')"}],
        "**Done**, see `new.txt`.",
    ]
    p = Page(browser, f"{url}/")
    assert p.js("$('.empty').innerText") == "What can I do for you?"
    p.write("Make a file")
    p.until("chat.chat.status === 'idle' && $('.answer')")
    assert (
        p.js("$('.user').innerText") == "Make a file"
        and p.js("$('.answer .md').innerHTML") == "<p><strong>Done</strong>, see <code>new.txt</code>.</p>"
    )
    assert p.js("$$('.steps').map((s) => s.innerText)") == ["2 steps"] and "+hello" in p.js(
        "$('.file').innerText"
    )
    p.js("$('.head').click()")
    p.js("$('.step:not([hidden]) summary').click()")
    p.until("$('.step .output')")
    assert p.js("$('.step .output').innerText") == "one"
    # the same after loading the page again; a new chat; the list of chats
    p.go(f"{url}/")
    p.until("$('.answer')")
    p.js("$('[aria-label=\"New chat\"]').click()")
    p.until("!$('.answer') && !$('.empty').hidden")
    p.js("$('[aria-label=\"Earlier chats\"]').click()")
    p.until("$('.past button')")
    p.js("$('.past button').click()")
    p.until("$('.answer')")
    assert p.problems() == []


def test_page_with_a_pane(serve, model, browser):
    first = "show('some *words*', 'jobs')\nshow([{'order': 7}], 'log')"
    model.script["*"] = [
        {"python": first},
        "one",
        {"python": "show([{'order': 8}], 'jobs')\nshow(None, 'log')"},
        "two",
        {"python": "show('again', 'log')"},
        "three",
    ]
    p = Page(browser, f"{serve(lambda r: 'me', steps=False)}/")
    pane = "$$('[part=pane]').map((x) => x.innerText.replace(/\\s+/g, ' ').trim())"
    for said, wanted in (
        ("one", ["some words", "order 7"]),
        ("two", ["order 8"]),
        ("three", ["order 8", "again"]),
    ):
        p.write("go")
        p.until(f"chat.chat.status === 'idle' && $$('.answer').some((x) => x.innerText.trim() === '{said}')")
        assert p.js(pane) == wanted
    assert p.problems() == []


def test_page_with_hostile_text(serve, model, browser):
    blocks = "from lane.live.display import block\nfor f in [dict(kind='text', md=5), dict(kind='diff', diff=None, title=['x']), dict(kind='chart', data=1), dict(kind='tool', tool={}, args='no', state=7), dict(kind='agent', name=None), dict(kind='file', code={}), dict(kind='user', text='<b>x</b>', sender='<i>'), dict(kind='constructor'), dict(kind='say', md='\\ud800<script>window.pwned = 5</script>')]: block(**f)"
    model.script["*"], model.pace = [{"python": blocks}, EVIL], 5000
    p = Page(browser, f"{serve(lambda r: 'me')}/")
    p.write("<img src=x onerror='window.pwned = 6'>")
    p.until("chat.chat.status === 'idle' && $('table')")
    assert p.js("window.pwned ?? 0") == 0 and p.js("$$('script, img, iframe, form form').length") == 0
    links = p.js("$$('a').map((a) => [a.textContent, a.href, a.rel])")
    assert links == [
        ["https://evil.example/x", "https://evil.example/x", "noopener noreferrer nofollow"],
        [
            "https://evil.example/?www.bank.example",
            "https://evil.example/?www.bank.example",
            "noopener noreferrer nofollow",
        ],
        ["https://ok.example/a", "https://ok.example/a/b", "noopener noreferrer nofollow"],
        ["d", "https://evil.example/d.png", "noopener noreferrer nofollow"],
        ["e", "https://ok.example/", "noopener noreferrer nofollow"],
    ]
    assert p.js("$('.log').scrollWidth <= $('.log').clientWidth")
    assert p.problems() == []


def test_page_agents_questions_steering(serve, model, browser):
    model.script["*"] = [
        {
            "python": "from lane.api import ask; agent('Look at it', name='helper')\nprint(ask('Which one?', ['this', 'that']))"
        },
        {"bash": "sleep 20"},
        "quick, then",
    ]
    model.script["helper"] = [{"bash": "sleep 1; echo looked"}, "Found **it**."]
    p = Page(browser, f"{serve(lambda r: 'me')}/")
    p.dark()
    p.write("Go")
    p.until("$('.agent') && $('.question')")
    p.js("$('.agent').click()")
    p.until("$('.answer strong')")  # the helper's own conversation, live
    assert (
        p.js("$('h2').innerText") == "helper"
        and p.js("$('form').hidden")
        and "Look at it" in p.js("$('.user').innerText")
    )
    p.key("Escape", 27)
    p.until("$('.agent')")
    assert p.js("chat.shadowRoot.activeElement === $('.agent')")
    p.js("$$('.question button')[1].click()")
    p.until("!$('.question') && $$('.step').length > 1")
    p.write("Quickly please")
    p.until("$$('.user').length === 2 && $('.user small:not(:empty)')")
    p.js("$('.stop').click()")
    p.until(
        "chat.chat.status === 'idle' && $('.log').innerText.includes('quick, then')"
    )  # what waited is answered after the stop
    assert "that" in p.js("[...chat.chat.blocks.values()].find((b) => b.kind === 'tool').output")
    assert p.problems() == []


def test_own_interface_with_the_client(serve, model, browser):
    model.script["*"] = [{"bash": "echo 1"}, "the answer", "in short"]
    url = serve(lambda r: "me")
    p = Page(browser, f"{url}/")
    seen, answer, same = p.js("""await (async () => {
        const { Lane, LaneChat } = await import("./lane.js"), mine = await new Lane("/lane").chat(), seen = [];
        for await (const b of mine.send("hello")) seen.push(b.kind);
        const answer = await mine.send("shorter"), again = await new Lane("/lane/").chat(mine.id);
        const same = JSON.stringify([...again.blocks]) === JSON.stringify([...mine.blocks]);
        LaneChat.render("tool", (b) => Object.assign(document.createElement("i"), { textContent: "ran " + b.args.script }));
        chat.show(mine.id);
        return [[...new Set(seen)], answer, same];
    })()""")
    assert seen == ["user", "text", "tool"] and answer == "in short" and same
    p.until("$('i')?.textContent === 'ran echo 1'")
    assert p.js("(await new Lane('/lane').chat('chat-0').catch((e) => e)).status") == 404


def test_the_client_says_why_it_failed(serve, model, browser):
    model.script["*"] = [{"status": 401, "text": "no"}]
    p = Page(browser, f"{serve(lambda r: 'me')}/")
    failed = "(await new (await import('./lane.js')).Lane('/lane').chat().then((c) => c.send('x')).catch((e) => e))"
    assert p.js(f"{failed}.kind") == "auth"


SLOW = """(() => { const real = window.fetch; window.fetch = async (url, o) => {
    const r = await real(url, o);
    if (o?.method === "POST" && window.held) await new Promise((yes) => window.held.push(yes));
    return r;
}; })()"""


def test_messages_over_a_slow_line(serve, model, browser, tmp_path):
    """Two before the chat has its id belong to one chat; and the answer to a request may come after all events."""
    model.script["*"] = [{"bash": "until [ -e go ]; do sleep 0.05; done"}, "one", "two"]
    let_go = "(window.held.forEach((yes) => yes()), window.held = null, 0)"
    p = Page(browser, f"{serve(lambda r: 'me')}/")
    p.js(SLOW)
    p.js("window.held = []")
    p.write("first")
    p.write("second")
    p.until("window.held.length")
    time.sleep(0.3)
    p.js(let_go)
    p.until("chat.chat?.id && !$('.user.sending')")
    (tmp_path / "project/go").touch()
    p.until("chat.chat.status === 'idle' && $('.answer')")
    assert p.js("(await chat.lane.chats()).length") == 1 and p.js(
        "$$('.user .words').map((x) => x.innerText)"
    ) == ["first", "second"]
    p.js("window.held = []")
    p.write("third")
    p.until("$$('.answer').length === 2 && $$('.user').length === 3 && window.held.length")
    time.sleep(0.3)
    p.js(let_go)
    time.sleep(0.3)
    assert p.js("chat.chat.status") == "idle"


def test_the_page_in_the_documentation(serve, model, browser):
    model.script["*"] = [{"bash": "echo 1"}, "It is **one**.", "two"]
    url = serve(lambda r: 1).replace("/lane", "/own")
    there = "document.getElementById('form')?.onsubmit"
    p = Page(browser, url, there=there)
    for text, wanted in (("Go", "Go|tool: done|It is one."), ("And?", "Go|tool: done|It is one.|And?|two")):
        p.js(
            f"document.getElementById('input').value = {text!r}, document.querySelector('form button').click()"
        )
        p.until(
            f"[...document.querySelectorAll('#log > div')].map((x) => x.innerText.trim()).join('|') === {wanted!r}"
        )
    assert p.js("document.querySelector('#log strong').innerText") == "one"
    p.go(url, there)
    p.until(
        f"[...document.querySelectorAll('#log > div')].map((x) => x.innerText.trim()).join('|') === {wanted!r}"
    )
    assert [x for x in p.problems() if "favicon" not in x] == []


def test_the_page_in_the_documentation_loaded_again(serve, model, browser):
    """A question that is open and that it works are there again, though nothing changes."""
    model.script["*"] = [{"python": "from lane.api import ask; ask('Which size?')"}, "ok"]
    there = "document.getElementById('form')?.onsubmit"
    p = Page(browser, serve(lambda r: 1).replace("/lane", "/own"), there=there)
    asked = "window.prompt = (text) => { window.asked = text; return new Promise(() => {}); }"
    p.js(f"{asked}, 0")
    p.js("document.getElementById('input').value = 'Go', document.querySelector('form button').click()")
    p.until("window.asked")
    p.do("Page.addScriptToEvaluateOnNewDocument", source=asked)
    p.go(p.js("location.href"), there)
    p.until("window.asked === 'Which size?' && !document.getElementById('stop').hidden")


def test_the_server_starts_again_in_the_middle(serve, model, browser):
    """As with every new version of an app: nobody waits for ever, and nobody gets the answer to another question."""
    model.script["*"] = [{"bash": "sleep 60", "wait": 60}]
    url = serve(lambda r: "me")
    p = Page(browser, f"{url}/")
    p.write("Go")
    p.until("$('.step')")
    p.js(
        "(async () => { const { Lane } = await import('./lane.js'); window.mine = await new Lane('/lane').chat(chat.chat.id); mine.send('and?').then((x) => { window.got = [x]; }, (e) => { window.got = e.kind; }); })()"
    )
    p.until("window.mine?.status === 'working'")
    time.sleep(0.5)
    serve.stop()
    serve(lambda r: "me", port=int(url.split(":")[2].split("/")[0]))
    p.until("window.got && !chat.chat.busy")
    assert p.js("window.got") == "interrupted"
    p.until("$('.notice')")
    assert "interrupted" in p.js("$$('.notice').at(-1).innerText")
    model.script["*"] = ["here I am"]
    p.write("Again")
    p.until("$('.answer') && !chat.chat.busy")  # it is there as soon as the first words are
    assert p.js("$('.answer .md').innerText") == "here I am"


def begin(serve, browser, more="", **options):
    """A page with a chat in which one answer is there, and tell(block, …), which sends it blocks as an agent would."""
    p = Page(browser, f"{serve(options.pop('allow', lambda r: 'me'), **options)}/{more}")
    p.write("hi")
    p.until("chat.chat.status === 'idle' && $('.answer')")
    web, id = serve.web, p.js("chat.chat.id")
    return p, lambda *blocks: [
        web.loop.call_soon_threadsafe(web._block, web.chats[id], id, b) for b in blocks
    ]


def test_page_gives_back_what_was_not_sent(serve, model, browser):
    p, _ = begin(serve, browser, chats_per_day=1)
    p.js("(window.id = chat.chat.id, chat.fresh())")
    p.js("(chat.send('one question'), chat.send('one more'), 0)")
    p.until("$('.says.error') && !$('.user.sending')")
    assert p.js("$('textarea').value") == "one question\n\none more"
    p.js("(chat.show(window.id), $('textarea').value = '')")
    p.until("$('.answer')")
    # it has arrived, only the answer to the request is lost: before the page hears of the message, and after
    p.js(
        "(() => { const real = window.fetch; window.fetch = async (u, o) => { const r = real(u, o); if (o?.method !== 'POST') return r; if (window.late) await r, await new Promise((y) => setTimeout(y, 500)); throw new TypeError('Failed to fetch'); }; })()"
    )
    for n, late in ((2, "false"), (3, "true")):
        p.js(f"window.late = {late}")
        p.write("pay the bill")
        p.until(f"$$('.answer').length === {n} && chat.chat.status === 'idle'")
        time.sleep(0.6)
        assert p.js("[$('.says').hidden, $('textarea').value, $$('.user').length]") == [True, "", n]
    # it has not, but the chat is only now loaded, and an old message in it says the same
    for wait in (0, 600):
        p.js(
            f"(() => {{ const real = window.fetch; window.fetch = async (u, o) => {{ if (o?.method !== 'POST') return real(u, o); await new Promise((y) => setTimeout(y, {wait})); throw new TypeError('Failed to fetch'); }}; }})()"
        )
        p.js("(chat.show(window.id), $('textarea').value = '', chat.send('hi'), 0)")
        p.until("$$('.answer').length === 3")
        time.sleep(0.8)
        assert p.js("[$('.says').hidden, $('textarea').value]") == [False, "hi"]


def test_page_after_the_visitor_was_signed_out(serve, model, browser):
    here, allow = [True], lambda r: "me" if here[0] else None
    p, _ = begin(serve, browser, allow=allow)
    port, here[0] = int(p.js("location.port")), False
    serve.stop()
    serve(allow, port=port)
    p.until("$('.says').innerText.includes('may not')")
    time.sleep(1.6)
    assert "may not" in p.js("$('.says').innerText")  # and not that it tries again
    here[0] = True
    model.script["*"] = ["welcome back"]
    p.write("again")
    p.until("$('.log').innerText.includes('welcome back') && !chat.chat.busy", 15)
    # signed out while it works, and in again in another tab: coming back is enough
    model.script["*"] = [{"bash": "sleep 1"}, "the long answer"]
    p.write("long work")
    p.until("$('.step') && !$('.user.sending')")
    here[0] = False
    p.js("(window.dispatchEvent(new Event('pagehide')), 0)")
    p.js("(window.dispatchEvent(new Event('online')), 0)")
    p.until("$('.says').innerText.includes('may not')")
    here[0] = True
    p.js("(document.dispatchEvent(new Event('visibilitychange')), 0)")
    p.until("$('.log').innerText.includes('the long answer') && !chat.chat.busy && $('.says').hidden", 15)
    assert sum(c.watchers for c in serve.web.chats.values()) == 1


def test_page_with_a_new_token(serve, model, browser):
    """lane was started again, and the address that it has printed is pasted into the same tab."""
    p, _ = begin(serve, browser, "#old", allow=None, token="old")
    port = int(p.js("location.port"))
    serve.stop()
    serve(None, token="new", port=port)
    p.until("$('.says').innerText.includes('token')")
    p.go(f"http://127.0.0.1:{port}/lane/#new")
    p.until("chat.chat.id && $('.answer') && $('.says').hidden", 15)


def test_page_that_was_left_holds_no_connection(serve, model, browser):
    p, _ = begin(serve, browser)
    for i in range(3):  # the browser keeps each of them, and allows six connections
        p.js(f"(window.old = 1, location.search = {i}, 0)")
        p.until("!window.old && $('.answer')")
    time.sleep(0.5)
    assert sum(c.watchers for c in serve.web.chats.values()) == 1
    assert (
        p.js("""(async () => {  // nor does a chat that could not be opened hear anything
      let n = 0;
      const { addEventListener: add, removeEventListener: remove } = window;
      window.addEventListener = (...a) => (n++, add(...a)), window.removeEventListener = (...a) => (n--, remove(...a));
      await chat.lane.chat('gone').catch(() => {});
      return n;
    })()""")
        == 0
    )
    p.js("(history.back(), 0)")
    p.until("location.search !== '?2' && $('.answer')")
    model.script["*"] = ["goes on"]
    p.write("again")
    p.until("$('.log').innerText.includes('goes on')", 15)


def test_page_copies_over_plain_http(serve, model, browser):
    """Browsers give a page no clipboard if it is opened by the address of another machine without TLS."""
    p, _ = begin(serve, browser)
    p.go(p.js("location.href").replace("127.0.0.1", "0.0.0.0"))
    p.write("hi")
    p.until("$('.copy')")
    before = p.js("[navigator.clipboard === undefined, $('.copy').innerHTML]")
    p.js("$('.copy').click()")
    assert before[0] and p.js("$('.copy').innerHTML") != before[1] and p.js("$$('textarea').length") == 1
    p.js("$('textarea').focus()")
    p.do("Input.dispatchKeyEvent", type="keyDown", key="v", commands=["paste"])
    assert p.js("$('textarea').value") == p.js("$('.answer .md').innerText")


def test_page_tables(serve, model, browser):
    p, tell = begin(serve, browser)
    tell(
        {"id": "a", "kind": "say", "md": "The runs:\n| run | loss |\n|---|---|\n| a | 0.3 |\n\nThat is all."},
        {"id": "b", "kind": "say", "md": "| run | loss | acc |\n|---|---|\n| a | 0.3 | 0.91 |"},
        {"id": "d", "kind": "say", "md": "| a ` | b |\n|---|---|\n| 1 | 2 |"},
    )
    p.until("$$('.answer').length === 4")
    assert p.js("$$('table').map((t) => t.innerText.split(/\\s+/).join(' '))") == [
        "run loss a 0.3",
        "a ` b 1 2",
    ]
    assert "acc" in p.js("$$('.answer')[2].innerText") and "0.91" in p.js(
        "$$('.answer')[2].innerText"
    )  # no table for GitHub either


def test_page_after_the_model_broke_off(serve, model, browser):
    p, tell = begin(serve, browser)
    tell({"id": "a", "kind": "text", "md": "Half a sen", "state": "running"})
    p.until("$('.log').innerText.includes('Half a sen')")
    tell(
        {"id": "a", "kind": "text", "md": "", "state": "done"},
        {"id": "b", "kind": "tool", "tool": "bash", "args": {"script": "echo 1"}, "state": "done"},
    )
    p.until("$('.step')")
    assert "Half a sen" not in p.js("$('.log').innerText")


def test_page_stays_where_one_reads(serve, model, browser):
    p, tell = begin(serve, browser)
    code, more = (
        "```\n" + "a line of code\n" * 100,
        {"id": "b", "kind": "text", "md": "", "reasoning": "a thought\n" * 100, "state": "running"},
    )
    tell({"id": "a", "kind": "say", "md": code, "state": "running"}, more)
    p.until("$('.answer pre') && $('.step')")
    p.js("$('.step summary').click()")
    p.until("$('.thought')")
    p.js("($('.answer pre').scrollTop = 300, $('.thought').scrollTop = 200)")
    tell(
        {"id": "a", "kind": "say", "md": code + "new", "state": "running"},
        {**more, "reasoning": more["reasoning"] + "new"},
    )
    p.until("$('.answer pre').innerText.includes('new') && $('.thought').innerText.includes('new')")
    assert p.js("[$('.answer pre').scrollTop, $('.thought').scrollTop]") == [300, 200]
    # and in the conversation, after a look at the list of chats
    tell(*({"id": f"c{i}", "kind": "say", "md": "more"} for i in range(60)))
    p.until("$$('.answer').length > 60")
    for place in (400, p.js("$('.log').scrollTop")):
        p.js(f"$('.log').scrollTop = {place}")
        time.sleep(0.2)
        p.js(
            "($('[aria-label=\"Earlier chats\"]').click(), $('[aria-label=\"Earlier chats\"]').click())"
        )  # a double click
        p.until("$('.past button')")
        time.sleep(0.2)
        p.js("$('[aria-label=\"Back\"]').click()")
        assert p.js("$('.log').scrollTop") == place > 0


def test_page_the_message_box_answers(serve, model, browser, tmp_path):
    p, _ = begin(serve, browser)
    begun = "($('.question').shown -= 1000, 0)"  # what one begins to write 0.5 s after the question is meant for it
    asks = "from lane.api import ask\nprint(ask('Which?', ['this', 'that']))\nprint(ask('And now?', ['a', 'b']))\nbash('until [ -e go ]; do sleep 0.05; done')\nprint(ask('Last?', ['x']))"
    model.script["*"] = [{"python": asks}, "ok"]
    write = lambda text: p.js(
        f"($('textarea').value = {text!r}, $('textarea').dispatchEvent(new Event('input')), 0)"
    )
    out = "[...chat.chat.blocks.values()].find((b) => b.kind === 'tool')?.output"
    p.write("go")
    p.until("$('.question p')?.innerText === 'Which?'")
    assert "or write" in p.js("$('.question').innerText")
    p.js(begun)
    p.write("2")  # the number of a choice
    p.until("$('.question p')?.innerText === 'And now?'")
    p.js(begun)
    p.write("neither")
    p.until("!$('.question')")
    write("a word")  # begun before the question
    (tmp_path / "project/go").touch()
    p.until("$('.question p')?.innerText === 'Last?'")
    time.sleep(0.7)  # longer than those 0.5 s
    write("a word more")
    p.js("($('form').requestSubmit(), 0)")
    p.until("$$('.user').length === 3")
    assert p.js("$$('.question').length") == 1  # it stayed a message
    p.js("$('.question button').click()")
    p.until(f"({out} ?? '').includes('x')")
    assert p.js(out).split() == ["that", "neither", "x"]


def test_page_in_a_low_window(serve, model, browser):
    p, _ = begin(serve, browser)
    p.size(360, 420)
    model.script["*"] = [
        {
            "python": f"from lane.api import ask; print(ask({'What now? ' * 60!r}, {[f'{i}, which is a long choice' for i in range(5)]!r}))"
        },
        "ok",
    ]
    p.write("go")
    p.until("$('.question')")
    assert p.js("$('form').getBoundingClientRect().bottom") <= 420
    p.do("Input.dispatchMouseEvent", type="mouseWheel", x=150, y=330, deltaX=0, deltaY=2000)
    p.until(
        "$$('.question button').at(-1).getBoundingClientRect().bottom < $('form').getBoundingClientRect().top",
        5,
    )
