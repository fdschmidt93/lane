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
from lane.ui.images import HOLDER, MARKS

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


@pytest.mark.parametrize(
    "code",
    [
        "fig",
        "show(fig)",
        "display(fig)",
        "show('a.png')",
        "from IPython.display import Image; display(Image('a.png'))",
    ],
)
def test_a_figure_goes_to_you_and_to_the_model(lane, tmp_path, code):
    (tmp_path / "a.png").write_bytes(png())
    s = lane([{"python": f"{FIGURE}\n{code}"}, {"python": "1 + 1"}, "ok"], **SEES)
    s.turn("plot it")
    [b] = [b for b in s.blocks.values() if b["kind"] == "picture"]
    first, second = results(s)
    assert (b["width"], b["height"]) == (30, 20) and open(b["path"], "rb").read() == png()
    assert (
        len(first["images"]) == 1
        and (tmp_path / ".lane" / first["images"][0]).read_bytes() == png()
        and "images" not in second
    )
    assert (
        "30 × 20" in first["content"]
        and "shown to the user" in first["content"]
        and "does not read" not in first["content"]
    )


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
    s = lane()
    assert "a.png yet" in s.py("show('a.png', 'loss')")
    (tmp_path / "a.png").write_bytes(png(40))
    s.wait_for(lambda: any(b.get("width") == 40 and b["pane"] == "loss" for b in s.blocks.values()))
    (tmp_path / "a.png").write_bytes(png(50))
    s.wait_for(lambda: any(b.get("width") == 50 and b["pane"] == "loss" for b in s.blocks.values()))


def test_a_picture_that_is_being_written_does_not_take_the_last_one_away(lane, tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(png())
    s = lane()
    s.py("show('a.png', 'loss')")
    s.py(
        "open('a.png', 'w').close(); display = __import__('lane.live.display').live.display; r = display.readers['main-pane-loss']; before = r['at']"
    )
    s.py("import time\nwhile r['at'] == before: time.sleep(0.05)")
    assert s.blocks["main-pane-loss"]["kind"] == "picture"
    s.py(
        "of = display.pictures.of; display.pictures.of = lambda f: None; before = r['at']; open('a.png', 'wb').write(b'x')"
    )  # it is gone just now
    s.py("while r['at'] == before: time.sleep(0.05)\ndisplay.pictures.of = of")
    f.write_bytes(png(50))
    s.wait_for(lambda: s.blocks["main-pane-loss"].get("width") == 50)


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


def test_photos(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    for name, value in (("root", tmp_path), ("home", tmp_path), ("dir", tmp_path)):
        monkeypatch.setattr(state, name, value, raising=False)
    exif = image.Exif()
    exif[0x112] = 6  # to be turned by 90 degrees
    image.new("CMYK", (30, 20)).save(tmp_path / "a.jpg", exif=exif)
    assert (p := pictures.of("a.jpg"))["path"].endswith(".png") and (p["width"], p["height"]) == (20, 30)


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
    folder = sup.home / "s/main/images"
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"data")
    (sup.root / "secret.png").write_bytes(b"secret")
    (folder / "link.png").symlink_to(sup.root / "secret.png")
    ask = lambda model, *paths: sup._with_pictures(
        model, {"messages": [{"role": "user", "content": "x", "images": [*paths]}]}
    )["messages"][0]
    assert ask(MODEL, "s/main/images/a.png")["images"] == [{"mime": "image/png", "data": "ZGF0YQ=="}]
    for bad in (
        "../secret.png",
        "s/main/images/link.png",
        str(sup.root / "secret.png"),
        "s/main/images/none.png",
    ):
        assert ask(MODEL, bad) == {"role": "user", "content": f"x\n[the picture {bad} is gone]"}
    assert ask({"input": ["text"]}, "s/main/images/a.png") == {"role": "user", "content": "x"}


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


@pytest.mark.parametrize("screen", [lambda: Pick("which", [("a", "a")]), lambda: Line("name")])
async def test_a_dialog_leaves_the_picture_behind_it(ui, tmp_path, screen):  # noqa: F811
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
    app.push_screen(screen())
    await until(lambda: app.screen is not app.base)
    await settle(pilot)
    assert colours() == before


@pytest.mark.parametrize("data", [b"hello", png()[:20]])
def test_what_is_no_picture_is_said(lane, tmp_path, data):
    (tmp_path / "a.png").write_bytes(data)
    out = lane().py("show('a.png')")
    assert "ValueError: this is not a" in out


@pytest.mark.parametrize(
    "env, can",
    [
        ({"KITTY_WINDOW_ID": "1"}, True),
        ({"TERM": "xterm-ghostty"}, True),
        ({"KITTY_WINDOW_ID": "1", "TMUX": "x"}, False),
        ({"KITTY_WINDOW_ID": "1", "STY": "x"}, False),
        ({}, False),
    ],
)
def test_which_terminals_get_pictures(monkeypatch, env, can):
    for k in ("KITTY_WINDOW_ID", "TMUX", "STY", "TERM"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from lane.ui.images import drawable

    assert drawable() is can
