"""Pictures: files and figures, kept as a file in your folder, for the user's screen and for a model that reads them."""
import base64
import hashlib
import io
import os
import re
import struct
from pathlib import Path

from . import libs, state

KINDS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
START = re.compile(rb"(?s)(?P<png>\x89PNG\r\n\x1a\n)|(?P<jpeg>\xff\xd8\xff)|(?P<gif>GIF8)|(?P<webp>RIFF....WEBP)")  # what is in a file; its name may be wrong
LARGE = 2000  # pixels of the longer side; larger ones are made smaller, as in pi
fresh = []  # those shown since the last result; the next one takes them along to the model


def of(value):
    """The picture of a file, a matplotlib figure, or anything that shows itself as PNG in a notebook: the fields of its block, or None."""
    title = ""
    if isinstance(value, (str, Path)):
        f = state.root / os.path.expanduser(str(value))
        if f.suffix.lower() not in KINDS or not f.is_file():
            return None
        data, title = f.read_bytes(), state.rel(f)
    elif isinstance(value, type):
        return None
    elif hasattr(value, "savefig"):
        value.savefig(out := io.BytesIO(), format="png", bbox_inches="tight")
        data = out.getvalue()
    else:
        data = next((x for f in ("_repr_png_", "_repr_jpeg_") if hasattr(value, f) and (x := getattr(value, f)())), None)
        data = data[0] if isinstance(data, tuple) else data  # (data, metadata)
        data = base64.b64decode(data) if isinstance(data, str) else data
        if not isinstance(data, bytes):
            return None
    data, kind = _fitting(data)
    f = state.dir / "images" / f"{hashlib.sha256(data).hexdigest()[:16]}.{kind}"
    f.parent.mkdir(exist_ok=True)
    if not f.exists():
        libs.whole(f, data)
    width, height = struct.unpack(">II", data[16:24]) if kind == "png" else (0, 0)
    return {"path": str(f), "title": title, "width": width, "height": height, "md": f"picture: {title or f.name}"}


def _fitting(data):
    """(data, kind): as PNG, which is what terminals draw, and not too large. Without Pillow it stays as it is."""
    try:
        from PIL import Image, ImageOps

        im = Image.open(io.BytesIO(data))
        if im.format == "PNG" and max(im.size) <= LARGE:
            return data, "png"
        im = ImageOps.exif_transpose(im)  # a photo says apart how it is to be turned
        im = im.convert("RGB") if im.mode == "CMYK" else im
        im.thumbnail((LARGE, LARGE))
        im.save(out := io.BytesIO(), "PNG")
        return out.getvalue(), "png"
    except ImportError:
        if not (start := START.match(data)) or len(data) < 24:
            raise ValueError("this is not a PNG, JPEG, GIF or WebP file") from None
        return data, start.lastgroup
    except OSError as e:
        raise ValueError(f"this is not a picture, or only a part of one: {e}") from None


def _name(p):
    """As messages name it: where it is in .lane, whatever folder the agent works in."""
    return os.path.relpath(p["path"], state.home)


def reads():
    return "image" in ((state.config.get("limits") or {}).get("input") or [])


def named(said):
    """{"images": [paths]} for the @files in what the user says, which then are on the screen, too."""
    from .display import block

    out = []
    kind = f"(?:{'|'.join(map(re.escape, KINDS))})"
    for quoted, name in dict.fromkeys(re.findall(rf"(?<![^\s(\[\x22'])@(?:\x22([^\x22\n]+{kind})\x22|(\S+{kind})(?!\w|\.\w))", said or "", re.I)):
        name = quoted or name
        try:
            if p := of(name):
                block("picture", **p)
                out.append(_name(p))
        except Exception as e:
            block("notice", text=f"{name}: {e}", level="error")
    if out and not reads():
        block("notice", text="this model does not read pictures; it only gets the name of the file")
        return {}
    return {"images": out} if out else {}


def give(p):
    """A model that reads pictures gets it with the next result."""
    if reads() and _name(p) not in fresh:
        fresh.append(_name(p))


def for_agent(p):
    """What the log of the agent says of it."""
    size = f", {p['width']} × {p['height']}" if p["width"] else ""
    return f"[picture {p['title'] or 'of this value'}{size}: {state.rel(p['path'])}{'' if reads() else '; this model does not read pictures'}]"
