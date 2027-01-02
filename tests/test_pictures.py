"""Pictures for the user, and for a model that reads them."""

import re
import struct
import sys
import zlib

import pytest
from rich.color import ColorSystem
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import start, until  # noqa: F401

from lane.live import pictures, state
from lane.providers import anthropic_messages, google_generative_ai, openai_completions, openai_responses
from lane.ui.dialogs import Line, Pick
from lane.ui.images import HOLDER, MARKS, drawable

SEES = {"config": {"limits": {"context": 100_000, "input": ["text", "image"]}}}


def png(w=30, h=20):
    part = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
    return (
        b"\x89PNG\r\n\x1a\n"
        + part(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
        + part(b"IDAT", zlib.compress((b"\0" + b"\x80" * w) * h))
        + part(b"IEND", b"")
    )


FIGURE = f"class Figure:\n    def savefig(self, f, **kw): f.write({png()!r})\nfig = Figure()"


def results(s):
    return [m for m in s.messages if m["role"] == "tool"]


def test_a_figure_goes_to_you_and_to_the_model(lane, tmp_path):
    """Whether it is the last value, a file, or shown as in a notebook."""
    (tmp_path / "a.png").write_bytes(png())
    last = "fig", "show('a.png')", "from IPython.display import Image; display(Image('a.png'))"
    s = lane([*({"python": f"{FIGURE}\n{code}"} for code in last), {"python": "1 + 1"}, "ok"], **SEES)
    s.turn("plot it")
    shown = [b for b in s.blocks.values() if b["kind"] == "picture"]
    *pictures, other = results(s)
    assert len(shown) == len(pictures) == len(last) and "images" not in other
    for b, m in zip(shown, pictures, strict=True):
        assert (b["width"], b["height"]) == (30, 20) and open(b["path"], "rb").read() == png()
        [image] = m["images"]
        assert (tmp_path / ".lane" / image).read_bytes() == png()
        assert "30 × 20" in m["content"] and "shown to the user" in m["content"]
        assert "does not read" not in m["content"]


def test_only_what_the_agent_shows_goes_to_the_model(lane, tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(png())
    shown = lambda name, w: s.wait_for(
        lambda: any(b.get("pane") == name and b.get("width") == w for b in s.blocks.values())
    )
    s = lane(
        [
            {"python": f"{FIGURE}\nfor i in range(3): show(fig, 'loss')\nshow('a.png', 'followed')"},
            {"python": "import time\nwhile not open('go').read(): time.sleep(0.1)"},
            {"python": "show('a.png', 'a.png')"},
            "ok",
        ],
        **SEES,
    )
    (tmp_path / "go").write_text("")
    s.wire.send("user", text="plot it")
    shown("followed", 30)
    f.write_bytes(png(40)), shown("followed", 40)
    s.wire.send("show", path="a.png"), shown("a.png", 40)  # the user looks at it
    (tmp_path / "go").write_text("go")
    s.wait_for(lambda: len(results(s)) == 3)
    assert [len(m.get("images", [])) for m in results(s)] == [
        1,
        0,
        1,
    ]  # in the first both show the same picture


def test_a_model_that_reads_no_pictures_is_told(lane):
    s = lane([{"python": f"{FIGURE}\nfig"}, "ok"])
    s.turn("plot it")
    [m] = results(s)
    assert (
        "images" not in m
        and "this model does not read pictures" in m["content"]
        and [b for b in s.blocks.values() if b["kind"] == "picture"]
    )


def test_a_picture_in_the_pane_follows_its_file(lane, tmp_path):
    """Half a file does not take the last one away."""
    f, s = tmp_path / "a.png", lane()
    shown = lambda: s.blocks["main-pane-loss"]
    assert "a.png yet" in s.py("show('a.png', 'loss')")
    f.write_bytes(png(40))
    s.wait_for(lambda: shown().get("width") == 40)
    n = len(s.sent)
    s.py("import time; from lane.live import display; r = display.readers['main-pane-loss']")
    for broken in "open('a.png', 'w').close()", "open('a.png', 'wb').write(b'x')":
        s.py(f"at = r['at']; {broken}\nwhile r['at'] == at: time.sleep(0.05)")  # it has looked
    f.write_bytes(png(50))
    s.wait_for(lambda: shown().get("width") == 50)
    blocks = [m["block"] for m in s.sent[n:] if m["op"] == "block" and m["block"]["id"] == "main-pane-loss"]
    assert {b.get("kind", "picture") for b in blocks} == {"picture"}


JPEG = b"\xff\xd8\xff\xe0" + b"x" * 30


def test_the_kind_of_a_picture_is_what_is_in_it(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)  # as if it were not installed
    for name, value in (("root", tmp_path), ("home", tmp_path), ("dir", tmp_path)):
        monkeypatch.setattr(state, name, value, raising=False)
    for name, data, kind in (
        ("jpeg.png", JPEG, "jpeg"),
        ("png.jpg", png(), "png"),
        ("webp.png", b"RIFF\n\0\0\0WEBP" + b"x" * 30, "webp"),
    ):
        (tmp_path / name).write_bytes(data)
        p = pictures.of(name)
        assert p["path"].endswith(f".{kind}") and (p["width"], p["height"]) == (
            (30, 20) if kind == "png" else (0, 0)
        )
    (tmp_path / "page.jpg").write_bytes(b"<html>" * 10)
    with pytest.raises(ValueError, match="this is not a"):
        pictures.of("page.jpg")


def test_a_picture_you_name_comes_with_your_message(lane, tmp_path):
    (tmp_path / "shot.png").write_bytes(png())
    s = lane(["ok"] * 5, **SEES)
    s.turn("look at @shot.png."), s.turn("look (@shot.png)")
    assert [len(m["images"]) for m in s.messages if m["role"] == "user"] == [1, 1]
    s.turn("what is wrong in @shot.png? not in @other.png, @shot.png.bak or a@shot.png")
    m = [m for m in s.messages if m["role"] == "user"][-1]
    assert len(m["images"]) == 1 and m["content"].startswith("what is wrong in @shot.png?")
    (tmp_path / "my shot.png").write_bytes(png(20))
    s.turn('see @"my shot.png", @"shot.png"')
    assert len([m for m in s.messages if m["role"] == "user"][-1]["images"]) == 2
    assert s.py("from lane.live import compact, turn; compact.tokens(turn.messages[-2:])") >= "1500"


BODY = {
    "messages": [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "look", "images": [{"mime": "image/png", "data": "AAA"}]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "name": "python", "arguments": "{}"},
                {"id": "c2", "name": "python", "arguments": "{}"},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "python",
            "content": "one",
            "images": [{"mime": "image/png", "data": "BBB"}],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "python", "content": "two"},
        {"role": "assistant", "content": "done"},
    ]
}
MODEL = {
    "provider": "p",
    "id": "m",
    "input": ["text", "image"],
    "reasoning": False,
    "maxTokens": 1000,
    "contextWindow": 100_000,
}


def test_how_the_apis_get_pictures():
    model = {**MODEL, "api": "openai-completions", "baseUrl": "http://x/v1"}
    out = openai_completions.messages(model, BODY, openai_completions.compat(model))
    assert out[1]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]
    assert (
        [m["role"] for m in out] == ["system", "user", "assistant", "tool", "tool", "user", "assistant"]
        and "BBB" in str(out[5])
        and out[3]["content"] == "one"
    )
    out = anthropic_messages.messages({**MODEL, "api": "anthropic-messages"}, BODY, {}, {})
    assert out[0]["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "AAA"}
    assert [x["type"] for x in out[2]["content"][0]["content"]] == ["text", "image"] and out[2]["content"][1][
        "content"
    ] == "two"
    items = openai_responses.payload({**MODEL, "api": "openai-responses"}, BODY, {})["input"]
    assert items[1]["content"][1] == {"type": "input_image", "image_url": "data:image/png;base64,AAA"}
    assert [
        x["type"] for x in next(x for x in items if x.get("call_id") == "c1" and "output" in x)["output"]
    ] == ["input_text", "input_image"]
    out = google_generative_ai.payload({**MODEL, "api": "google-generative-ai"}, BODY, {})["contents"]
    assert (
        out[0]["parts"][1] == {"inlineData": {"mimeType": "image/png", "data": "AAA"}}
        and "BBB" in str(out[3])
        and len(out[2]["parts"]) == 2
    )


async def test_only_pictures_in_the_folder_of_lane_are_sent(start, tmp_path):  # noqa: F811
    sup = await start({"main": ["ok"]})
    folder = sup.new().dir / "images"
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"data")
    (sup.root / "secret.png").write_bytes(b"secret")
    (folder / "link.png").symlink_to(sup.root / "secret.png")
    ask = lambda model, *paths: sup._with_pictures(
        model, {"messages": [{"role": "user", "content": "x", "images": [*paths]}]}
    )["messages"][0]
    assert ask(MODEL, f"{folder.relative_to(sup.home)}/a.png")["images"] == [
        {"mime": "image/png", "data": "ZGF0YQ=="}
    ]
    for bad in (
        "../secret.png",
        f"{folder.relative_to(sup.home)}/link.png",
        str(sup.root / "secret.png"),
        f"{folder.relative_to(sup.home)}/none.png",
    ):
        assert ask(MODEL, bad) == {"role": "user", "content": f"x\n[the picture {bad} is gone]"}
    assert ask({"input": ["text"]}, f"{folder.relative_to(sup.home)}/a.png") == {
        "role": "user",
        "content": "x",
    }


async def test_it_is_drawn_where_the_terminal_can(ui, tmp_path):  # noqa: F811
    f = tmp_path / "a.png"
    f.write_bytes(png(90, 90))
    fake, app, pilot = await ui()
    app.pictures, sent = None, []
    app.to_terminal = sent.append
    b = {"kind": "picture", "path": str(f), "width": 90, "height": 90, "title": "loss"}
    fake.block(**b)
    await until(lambda: "90 × 90" in seen(app) and "loss" in seen(app))
    assert not sent
    app.pictures = {}
    fake.block(**b), fake.block(**b)
    await until(lambda: seen(app).count(HOLDER + MARKS[4] + MARKS[9]) == 2)  # 10 columns, 5 lines
    assert HOLDER + MARKS[5] not in seen(app) and HOLDER + MARKS[0] + MARKS[10] not in seen(app)
    assert (
        len(sent) == 1 and "a=T,U=1,q=2,f=100," in sent[0] and "c=10,r=5," in sent[0]
    )  # the terminal gets it once
    color = next(
        s.style.color for line in app.screen._compositor.render_strips() for s in line if HOLDER in s.text
    )
    id = int(re.search(r"i=(\d+),", sent[0])[1])
    assert (
        color.downgrade(ColorSystem.EIGHT_BIT) == color
        and color.number == id % 256
        and f"{HOLDER}{MARKS[4]}{MARKS[9]}{MARKS[id >> 24]}" in seen(app)
    )  # also with 256 colours it is this one
    app.screen.get_selected_text = lambda: "\n".join(
        [
            "above",
            *("".join(HOLDER + MARKS[y] + MARKS[x] + MARKS[9] for x in range(10)) for y in range(5)),
            "below",
        ]
    )
    app.on_text_selected(None)
    assert app.picked == "above\nbelow"
    fake.block(**{**b, "path": str(tmp_path / "gone.png")})
    await until(lambda: "No such file" in seen(app))


async def test_a_dialog_leaves_the_picture_behind_it(ui, tmp_path):  # noqa: F811
    """The colour of the placeholders says which picture stands there."""
    (tmp_path / "a.png").write_bytes(png(90, 90))
    fake, app, pilot = await ui()
    app.pictures, app.to_terminal = {}, lambda codes: None
    fake.block(kind="picture", path=str(tmp_path / "a.png"), width=90, height=90)
    colours = lambda: {
        s.style.color for line in app.screen._compositor.render_strips() for s in line if HOLDER in s.text
    }
    await until(colours)
    before = colours()
    for dialog in Pick("which", [("a", "a")]), Line("name"):
        app.push_screen(dialog)
        await until(lambda d=dialog: app.screen is d)
        await settle(pilot)
        assert colours() == before
        await pilot.press("escape")
        await until(lambda: app.screen is app.base)


def test_which_terminals_get_pictures(monkeypatch):
    for k in ("KITTY_WINDOW_ID", "HERDR_ENV", "TMUX", "STY", "TERM"):
        monkeypatch.delenv(k, raising=False)
    for env, can in (
        ({}, False),
        ({"TERM": "xterm-ghostty"}, True),
        ({"TERM": "xterm", "HERDR_ENV": "1"}, True),
        ({"TERM": "xterm", "KITTY_WINDOW_ID": "1"}, True),
        ({"TMUX": "x"}, False),
        ({"TMUX": "", "STY": "x"}, False),
    ):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert drawable() is can, env
