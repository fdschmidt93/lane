"""Skills: /skill name brings the text of a SKILL.md, and the agent does not hear of them otherwise."""

import asyncio
import json
import shutil

import pytest
from test_supervisor import start, until  # noqa: F401
from test_ui import Run, say

from lane.ui.app import Prompt

BODY = "1. Run checks.sh.\n2. Ask before you tag."


def skill(root, name="release", head="description: Make a release", body=BODY, at=".agents/skills"):
    d = root / at / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n{head}\n---\n\n{body}\n")


def test_the_text_comes_with_the_message(lane, tmp_path):
    skill(tmp_path)
    s = lane(["ok", "ok"])
    assert "release" not in json.dumps(s.messages[0])
    s.turn("/skill release 1.4\nbut do not publish")
    d = tmp_path / ".agents/skills/release"  # as a whole: a cell may have gone to another folder
    frame = f'<skill name="release" location="{d}/SKILL.md">\nReferences are relative to {d}.\n\n{BODY}\n</skill>\n\n'
    m = next(m for m in s.messages if m["role"] == "user")
    assert (
        m["content"] == f"{frame}/skill release 1.4\nbut do not publish"
        and m["said"] == "/skill release 1.4\nbut do not publish"
    )
    assert [b["text"] for b in s.blocks.values() if b["kind"] == "user"] == [
        "/skill release 1.4\nbut do not publish"
    ]  # you see your own words
    s.turn("no /skill release here")
    assert s.messages[-2]["content"] == "no /skill release here"


def test_each_is_a_command_also_a_new_one(lane, tmp_path):
    s = lane(["ok", "ok", "ok"])
    names = lambda: next(
        (m["value"] for m in reversed(s.sent) if m["op"] == "ui.set" and m["name"] == "words:main"), {}
    ).get("skill", {})
    s.turn("hi")
    assert sorted(names()) == [
        "compose",
        "delegate",
        "distill",
        "guide",
        "report",
        "ui",
        "visuals",
    ]  # lane's own
    skill(tmp_path)
    s.wire.send("command", line="/skill release now")
    s.wait_for(lambda: s.messages[-1]["role"] == "assistant" and "now" in s.messages[-2]["content"])
    assert BODY in s.messages[-2]["content"] and names()["release"]["help"] == "Make a release"
    skill(tmp_path, "PDF Processing", body="Use pdftotext.")
    s.wire.send("command", line="/skill PDF-Processing a.pdf")
    s.wait_for(lambda: s.messages[-1]["role"] == "assistant" and "a.pdf" in s.messages[-2]["content"])
    assert "Use pdftotext." in s.messages[-2]["content"] and "PDF-Processing" in names()


def test_a_name_with_a_space(lane, tmp_path):
    skill(tmp_path, head="name: Code Review")
    s = lane(["ok"])
    s.wire.send("command", line="/skill Code-Review now")
    s.wait_for(lambda: s.messages[-1]["role"] == "assistant")
    assert BODY in s.messages[1]["content"]


def test_the_list_follows_the_folders_while_nothing_runs(lane, tmp_path):
    s = lane()
    names = lambda: next(
        (m["value"] for m in reversed(s.sent) if m["op"] == "ui.set" and m["name"] == "words:main"), {}
    ).get("skill", {})
    skill(tmp_path)
    s.wait_for(lambda: s.wire.send("ping") or "release" in names(), 3)  # lane does so every two seconds
    s.py("text = open('.agents/skills/release/SKILL.md').read()")
    f = tmp_path / ".agents/skills/release/SKILL.md"
    f.write_text(f.read_text().replace("Make a", "Undo a"))
    s.wait_for(lambda: s.wire.send("ping") or names()["release"]["help"] == "Undo a release", 3)
    assert "FileChanged" in s.py(
        "write('.agents/skills/release/SKILL.md', text)"
    )  # lane has seen the change, the agent not
    shutil.rmtree(f.parent)
    s.wait_for(lambda: s.wire.send("ping") or "release" not in names(), 3)


@pytest.mark.parametrize(
    "head,name,help",
    [
        ("name: tagger # short name\ndescription: 'It''s quoted' # so", "tagger", "It's quoted"),
        ('name: "C#"\ndescription: "Say \\"hi\\" in C#"', "C#", 'Say "hi" in C#'),
        ("name: plain\ndescription: 'a' or 'b', see #12", "plain", "'a' or 'b', see"),
        ("name: block\ndescription: >\n  Issue #12\n  first", "block", "Issue #12 first"),
    ],
)
def test_a_header_means_what_yaml_says(lane, tmp_path, head, name, help):
    d = tmp_path / ".agents/skills/x"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"\ufeff---\n{head}\n---\n{BODY}\n", encoding="utf-8"
    )  # Notepad puts a mark first
    assert lane().py(
        "from lane.live import skills; s = skills.find()[%r]; s['description'], s['text']" % name
    ) == repr((help, BODY))


def test_the_nearest_counts(lane, tmp_path):
    project = tmp_path / "repo/part"
    project.mkdir(parents=True)
    (tmp_path / "repo/.git").mkdir()
    skill(tmp_path / "repo", body="of the repository")
    skill(tmp_path / "repo", "other", body="only there", at=".claude/skills")
    skill(project, body="of this folder")
    s = lane(["ok", "ok"], tmp=project)
    s.turn("/skill release")
    s.turn("/skill other")
    texts = [m["content"] for m in s.messages if m["role"] == "user"]
    assert (
        "of this folder" in texts[0]
        and "only there" in texts[1]
        and f'location="{tmp_path}/repo/.claude/skills/other/SKILL.md"' in texts[1]
    )


def test_shortened_it_leaves_its_name_and_your_words(lane, tmp_path):
    skill(tmp_path, body="long text " * 3000)
    s = lane(["ok", *["fine " * 200] * 3])
    s.turn("/skill release 1.4")
    for n in range(3):
        s.turn(f"more {n}")
    s.py("from lane.live import compact; compact.compact(keep=100)")
    text = next(m["content"] for m in s.messages if m["role"] == "user")
    assert (
        "USER: /skill release 1.4" in text and ".agents/skills/release/SKILL.md" in text and len(text) < 6000
    )


def test_taken_back_nothing_of_it_stays(lane, tmp_path):
    skill(tmp_path)
    s = lane([{"python": "import time; time.sleep(1.5)"}, "ok", "ok"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="/skill release 1.4")
    s.wait_for(lambda: any("/skill" in b.get("text", "") for b in s.blocks.values()))
    s.wire.send("unqueue")
    s.wait_for(lambda: s.messages[-1].get("content") == "ok")
    assert BODY not in json.dumps(s.messages)


def test_an_agent_can_be_started_with_one(lane, tmp_path):
    skill(tmp_path, "review", body="Look for races.")
    s = lane(["ok"], parent="boss")
    s.wire.send("user", text="/skill review src/a.py", sender="boss")
    s.wait_for(lambda: s.messages[-1]["role"] == "assistant")
    assert "Look for races." in s.messages[1]["content"] and s.messages[1]["content"].endswith(
        "/skill review src/a.py"
    )


def test_the_list_comes_with_the_message(lane, tmp_path):
    skill(tmp_path, "unslop", "description: >\n  Plain words,\n  no filler\nlicense: x")
    skill(tmp_path, "ui", 'description: "Build a panel: always look at it"')
    skill(tmp_path, "bar", "description: |-\n  one\n\n  two")
    (tmp_path / ".agents/skills/broken/SKILL.md").mkdir(
        parents=True
    )  # a folder: one that cannot be read hides no other
    s = lane(["ok", "ok"])
    s.turn('/skill Use "unslop" and "ui" for this')
    m = s.messages[1]
    head = f"<skills>\nRead the file of a skill before you use it. These paths are relative to {tmp_path}, references in a file to its folder.\n"
    assert (
        m["content"].startswith(head)
        and m["content"].endswith('</skills>\n\n/skill Use "unslop" and "ui" for this')
        and m["said"] == '/skill Use "unslop" and "ui" for this'
    )
    assert (
        "- unslop: Plain words, no filler (.agents/skills/unslop/SKILL.md)\n" in m["content"]
        and "- ui: Build a panel: always look at it (" in m["content"]
        and BODY not in m["content"]
    )
    assert (
        "- bar: one two (" in m["content"]
        and "- broken: (could not be read: Is a directory) (" in m["content"]
    )
    assert [b["text"] for b in s.blocks.values() if b["kind"] == "notice"] == [
        "no skill is called Use: the agent gets the list of all"
    ]  # it may have been a slip
    s.turn("/skills are fun")
    assert s.messages[-2]["content"] == "/skills are fun"


def test_its_name_alone_is_no_command_and_you_hear_how_to_call_it(lane, tmp_path):
    skill(tmp_path)
    s = lane()
    s.wire.send("command", line="/release 1.4")
    s.wait_for(
        lambda: any("no command /release; the skill is /skill release" in str(b) for b in s.blocks.values())
    )


def test_alone_it_shows_the_list_to_you(lane, tmp_path):
    s = lane()
    s.wire.send("command", line="/skill")
    s.wait_for(lambda: any("- ui: Change the user's screen" in str(b) for b in s.blocks.values()))
    skill(tmp_path)
    s.wire.send("command", line="/skill")
    s.wait_for(lambda: any("- release: Make a release" in str(b) for b in s.blocks.values()))
    assert not s.requests and len(s.messages) == 1


async def test_it_waits_like_any_message(start):  # noqa: F811
    go = asyncio.Event()

    async def slow():
        await go.wait()
        return "first"

    sup = await start({"main": [lambda body: slow(), "second"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        app.submit("begin")
        await until(lambda: s.status == "working")
        app.submit("/skill ui a monitor", later=True)
        await until(lambda: [(b["text"], b["state"]) for b in s.unread] == [("/skill ui a monitor", "later")])
        go.set()
        await until(lambda: any(b.get("md") == "second" for b in s.blocks.values()))


async def test_in_the_interface(start):  # noqa: F811
    """Tab completes the name, enter sends it, and you see your own words."""
    sup = await start({"main": ["ok"]})
    skill(sup.root)
    sup.new()
    async with Run(sup) as (app, pilot):
        await until(lambda: "release" in app.words().get("skill", {}))
        await pilot.press(*"/skill", "space", *"rel")
        await until(lambda: app.menu.open and app.menu.row[0] == "release")
        await pilot.press("enter")  # it still needs a task
        assert app.query_one(Prompt).text == "/skill release "
        await pilot.press("1", "enter")
        await until(
            lambda: any(
                b["kind"] == "text" and b.get("md") == "ok" for b in sup.sessions["main"].blocks.values()
            )
        )
        assert [b["text"] for b in sup.sessions["main"].blocks.values() if b["kind"] == "user"] == [
            "/skill release 1"
        ]


async def test_with_a_message_it_waits_as_any_other(start):  # noqa: F811
    sup = await start({"main": [{"python": "import time; time.sleep(30)"}, *["ok"] * 5]})
    skill(sup.root)
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
        await say(app, pilot, "/skill release 1.4")
        await until(lambda: s.unread)
        await say(app, pilot, "/restart")
        await until(lambda: BODY.split("\n")[0] in (s.dir / "messages.jsonl").read_text())


def test_its_library(lane, tmp_path):
    """It can be imported at any time, but the agent hears of it only with the skill. A copy in a lib folder takes its place."""
    skill(tmp_path)
    lib = tmp_path / ".agents/skills/release/lib"
    lib.mkdir()
    (lib / "tagging.py").write_text(
        '"""Tags."""\n\n\ndef tag(version: str) -> str:\n    """Make one."""\n    return f"v{version}"\n'
    )
    lib.parent.rename(tmp_path / "away")
    s = lane([{"python": "import tagging"}, "ok"])
    assert "tagging" not in json.dumps(s.messages[0])
    (tmp_path / "away").rename(lib.parent)  # it is new, and can be used at once
    s.turn("/skill release 1.4")
    assert (
        "tagging.tag(version: str) -> str" in s.messages[1]["content"]
        and s.messages[3]["content"] == "[ok, no output]"
    )
    assert s.py("import tagging; tagging.tag('1')") == "'v1'"
    (lib / "tagging.py").write_text((lib / "tagging.py").read_text().replace('f"v', 'f"V'))
    assert "'V1'" in s.py("tagging.tag('1')")


def test_a_folder_that_cannot_be(lane):
    s = lane(["ok"], config={"skills": ["~skills"]})
    s.turn("hi")
    assert s.messages[-1]["content"] == "ok" and not [b for b in s.blocks.values() if b["kind"] == "notice"]
