"""Settings: defaults, then the user's, then a trusted project's, then the command line. Key names follow pi's settings.json."""

from __future__ import annotations

import collections
import contextlib
import fcntl
import functools
import hmac
import json
import os
import re
import secrets
import shlex
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from .box import open_own, worktree_of

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
RESTART, NEW, LANE = "after /restart", "in new conversations", "when lane starts again"
# in the name of a value that is not shown
SECRET = re.compile(r"key|token(?!iz)|secret|pass|auth|cookie|credential|(?<![a-z])pat(?![a-z])", re.I)
PASSWORD = re.compile(r"(://[^/\s:@]*:)([^/\s@]+)(?=@)")  # in postgres://user:password@host
VALUE = re.compile(rf"""(?ix) (?<![\w/-]) ( [\w-]* (?:{SECRET.pattern}) [\w-]* ["']? \s* [:=] \s* (?:(?:bearer|basic)\s+)?   # NAME=value, Name: value
    | --?[\w-]* (?:{SECRET.pattern}) [\w-]* \s+ | \bbearer\s+ )   # --name value
    ("[^"]*" | '[^']*' | [^\s"'&]+)""")


def masked(v: list[str] | str) -> str:
    """A text, or a command as a list, as it is shown: without what looks like a secret."""
    if isinstance(v, str):
        return VALUE.sub(r"\1…", PASSWORD.sub(r"\1…", v))
    out, hide = [], False
    for w in v:
        name, is_, _ = w.partition("=")
        m = (
            "…"
            if hide
            else f"{name}=…"
            if is_ and re.fullmatch(r"[\w-]+", name) and SECRET.search(name)
            else masked(w)
        )
        out.append(shlex.quote(w) if m == w else m)
        hide = w[:1] == "-" and not is_ and " " not in w and bool(SECRET.search(w))
    return " ".join(out)


def plain(text: str) -> str:
    """Without control characters: what agents and servers write must not steer your terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def zone(name: bool | str | None) -> ZoneInfo | None:
    """The time zone of this name, or None, that of the computer, if it is no name. Raises what zoneinfo does if there is no such zone here."""
    from zoneinfo import ZoneInfo  # few need it

    return ZoneInfo(name) if isinstance(name, str) else None


class Setting(NamedTuple):
    """One setting. This is the only place that says what it is: the screen /settings, the checks and docs/settings.md come from it."""

    key: str  # in settings.json; "retry.enabled" is "enabled" in "retry"
    kind: str  # yes/no, number, seconds, dollars, text, list, command, choice, model, zone, or an object that only the file can have
    default: Any
    name: str  # on the screen; "" if it is only in the file
    help: str
    empty: str = ""  # what the screen shows if nothing is set
    choices: dict[str, str | None] = {}  # with what each means
    least: int = 0
    user_only: bool = False  # only you can set it, not a project
    counts: str = ""  # when a change counts, if not at once

    @property
    def allowed(self) -> str:
        """What a file may have here, in words."""
        return {
            "yes/no": "true or false",
            "number": f"a whole number from {self.least} on",
            "seconds": f"a number of seconds from {self.least} on",
            "dollars": f"a number of dollars from {self.least} on",
            "list": 'a list of texts, ["…"]',
            "command": 'a text or a list of texts, ["…"]',
            "object": "an object, {…}",
            "zone": 'true, false or a time zone that this computer knows, such as "Europe/Berlin"',
            "choice": " or ".join(f'"{x}"' for x in self.choices),
        }.get(self.kind, "a text")

    def fits(self, v: Any) -> bool:
        if v is None:
            return self.default is None and "." not in self.key
        if self.kind in ("number", "seconds", "dollars"):
            return (
                isinstance(v, int if self.kind == "number" else (int, float))
                and not isinstance(v, bool)
                and v >= self.least
            )
        if self.kind == "zone":
            with contextlib.suppress(LookupError, ValueError, OSError):  # OSError: "Europe" is a folder
                zone(v)
                return isinstance(v, (bool, str))
            return False
        if self.kind == "list" or self.kind == "command" and isinstance(v, list):
            return isinstance(v, list) and all(isinstance(x, str) for x in v)
        return isinstance(v, {"yes/no": bool, "object": dict}.get(self.kind, str)) and (
            not self.choices or v in self.choices
        )

    def text(self, v: Any) -> str:
        """A text or a list as a person types it."""
        return (
            ""
            if v is None
            else str(v)
            if not isinstance(v, list)
            else shlex.join(v)
            if self.kind == "command"
            else ", ".join(v)
        )

    def safe(self, v: Any) -> str:
        """The same without what looks like a secret."""
        return masked(v if self.kind == "command" and v else self.text(v))

    def show(self, v: Any) -> str:
        """The value as a person reads it."""
        if v is None or v in ("", []):
            return self.empty
        if isinstance(v, bool):
            return "yes" if v else "no"
        if self.kind in ("seconds", "dollars"):
            return f"{v:g} s" if self.kind == "seconds" else f"${v:.2f}" if round(v, 2) == v else f"${v:g}"
        return self.safe(v)

    def read(self, text: str) -> float | list[str] | str | None:
        """The value that a person has typed; nothing: None, so that the default counts; no such value: False, which does not fit."""
        text = text.strip()
        if self.kind == "zone" and text in ("yes", "no"):
            return text == "yes"
        try:
            if self.kind in ("number", "seconds", "dollars") and text:
                n = float(text.strip("$s "))
                return int(n) if n == int(n) else n
            return (
                (
                    shlex.split(text)
                    if self.kind == "command"
                    else [x.strip() for x in text.split(",") if x.strip()]
                    if self.kind == "list"
                    else text
                )
                if text
                else None
            )
        except (ValueError, OverflowError):
            return False


GROUPS = {
    "model and thinking": [
        Setting("defaultProvider", "text", None, "", "The provider of `defaultModel`."),
        Setting(
            "defaultModel",
            "model",
            None,
            "Model",
            "What conversations begin with; the one on screen changes, too.",
            "none",
        ),
        Setting(
            "defaultThinkingLevel",
            "choice",
            None,
            "Thinking level",
            "How much the model thinks; in the conversation on screen, too.",
            "medium",
            dict.fromkeys(LEVELS),
        ),
        Setting(
            "enabledModels",
            "list",
            [],
            "Models for ctrl+p",
            "Names or patterns such as deepseek/*; ctrl+p goes through these.",
            "all with a key",
        ),
    ],
    "conversation": [
        Setting(
            "compaction.enabled",
            "yes/no",
            True,
            "Shorten long conversations",
            "Before the model's memory is full, old turns move to a file and a digest stays.",
        ),
        Setting(
            "compaction.reserveTokens",
            "number",
            None,
            "",
            "So many tokens stay free; the default is 16384, or a quarter of the context window if that is less.",
        ),
        Setting(
            "compaction.keepRecentTokens",
            "number",
            None,
            "",
            "About so many of the last tokens stay as they are; the default is 20000.",
        ),
        Setting(
            "compaction.modelOverrides",
            "object",
            None,
            "",
            'The same for single models: `{"deepseek/deepseek-flash": {"reserveTokens": 100000}}`.',
        ),
        Setting(
            "contextFiles",
            "yes/no",
            True,
            "Read AGENTS.md",
            "Agents get AGENTS.md or CLAUDE.md of the project and of your settings folder.",
            counts=NEW,
        ),
        Setting(
            "retry.enabled",
            "yes/no",
            True,
            "Try failed calls again",
            "When the provider is busy or the connection breaks, for two minutes at most. If the provider wants a longer wait, lane stops at once and says so. At a limit the two minutes begin again whenever the model answers another agent.",
        ),
        Setting(
            "retry.maxRetries",
            "number",
            None,
            "Tries after a failure",
            "Stop after so many, even if the two minutes are not over.",
            "no limit",
        ),
        Setting(
            "retry.baseDelayMs",
            "number",
            2000,
            "",
            "The wait before the first of these tries, unless the provider names one. It doubles each time, up to 10 seconds, and may take up to twice as long, so that agents do not all come back at once.",
        ),
        Setting(
            "httpIdleTimeoutMs",
            "number",
            600000,
            "",
            "A model call that brings nothing of a reply for so long has failed.",
            least=1,
        ),
    ],
    "agents": [
        Setting(
            "maxAgents",
            "number",
            None,
            "Agents at work at once",
            "More wait for their turn.",
            "no limit",
            least=1,
            user_only=True,
        ),
        Setting(
            "idleAgentSeconds",
            "seconds",
            300,
            "End idle agents after",
            "Only the process of a finished agent ends; a message brings it back.",
        ),
        Setting(
            "freezeSeconds",
            "seconds",
            600,
            "Restart stuck agents after",
            "The Python of an agent does not answer during a long call into C code, such as `json.loads` of some GB. After 30 s the agent is shown as frozen; after this time its process ends, and with it all variables. `/restart` ends it at once, `Esc` once it is shown as frozen.",
            least=1,
            user_only=True,
        ),
        Setting(
            "python",
            "command",
            None,
            "Python of the agents",
            "A command that starts Python.",
            "the project's",
            user_only=True,
            counts=RESTART,
        ),
    ],
    "safety": [
        Setting(
            "sandbox",
            "choice",
            "off",
            "Sandbox",
            "What agents can reach. Needs bwrap.",
            user_only=True,
            counts=LANE,
            choices={
                "off": "all that you can",
                "on": "write only in the project",
                "closed": "also see nothing else, no network",
                "readonly": "closed, and write nothing",
            },
        ),
        Setting(
            "spendingCap",
            "dollars",
            None,
            "Spending cap",
            "For each run of lane; calls that could pass it wait until there is room or you raise it, those of scripts and editors are refused. /cap changes only this run.",
            "none",
            user_only=True,
        ),
        Setting(
            "passEnv",
            "list",
            [],
            "Keys that agents may see",
            "Names of variables with model keys, such as OPENAI_API_KEY.",
            "none",
            user_only=True,
            counts=RESTART,
        ),
    ],
    "display": [
        Setting(
            "theme",
            "theme",
            "terminal",
            "Theme",
            "The colours of the interface. `terminal` fits a dark and a light one.",
        ),
        Setting(
            "hideThinkingBlock",
            "yes/no",
            False,
            "Hide the thinking",
            "Unless you open it with ctrl+t; else each thought is one line.",
        ),
        Setting(
            "timestamps",
            "zone",
            False,
            "Time of each turn",
            "When the turn began, at the right of your message or of what woke the agent. `true` takes the time zone of the computer on which lane runs.",
        ),
        Setting(
            "copyOnSelect",
            "yes/no",
            True,
            "Copy what you select",
            "Text that you select with the mouse is in the clipboard at once.",
        ),
        Setting(
            "externalEditor",
            "text",
            None,
            "Editor",
            "The command that ctrl+g and o start.",
            "$VISUAL, $EDITOR or vi",
            user_only=True,
        ),
    ],
    "tools and skills": [
        Setting(
            "skills",
            "list",
            [],
            "More folders with skills",
            "Beside .agents/skills, .claude/skills and skills in your settings folder.",
            "none",
        ),
        Setting(
            "shellCommandPrefix",
            "text",
            None,
            "Before each command",
            "Bash runs this first, such as shopt -s expand_aliases.",
            "nothing",
            user_only=True,
        ),
    ],
}
SETTINGS = {s.key: s for group in GROUPS.values() for s in group}
USER_ONLY = {s.key for s in SETTINGS.values() if s.user_only}
# lane does not start with a mistake in these: the default would protect less than you meant
STRICT = ("sandbox", "spendingCap")
DEFAULTS: dict[str, Any] = {}
for _s in SETTINGS.values():
    _top, _, _key = _s.key.rpartition(".")
    if not _top or _s.default is not None:
        (DEFAULTS.setdefault(_top, {}) if _top else DEFAULTS)[_key] = _s.default


def user_dir() -> Path:
    return Path(
        os.environ.get("LANE_HOME")
        or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "lane"
    )


def read_json(path: Path, notes: list[str] | None = None) -> dict[str, Any]:
    """JSON that may contain // comments and trailing commas. {} if there is no such file. notes: gets what is odd in it, see parse()."""
    twice: list[str] = []
    try:
        # some editors put a mark at the beginning
        return parse(Path(path).read_text("utf-8-sig"), twice)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None
    finally:
        if notes is not None:
            notes += [f"{path}: {x}" for x in twice]


def names(path: Path, key: str) -> list[str]:
    """The list of texts under this key of a file."""
    found = read_json(path).get(key, [])
    if not isinstance(found, list) or not all(isinstance(x, str) for x in found):
        raise ValueError(f"{path}: {key} must be a list of texts")
    return found


def parse(text: str, notes: list[str] | None = None) -> dict[str, Any]:
    """notes: gets a line for each name that stands more than once in the same object, where JSON takes the last one and says nothing."""

    def members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if notes is not None and len(out) < len(pairs):
            n = collections.Counter(k for k, _ in pairs)
            notes.extend(
                f"{json.dumps(k, ensure_ascii=False)} stands {n[k]} times in the same object; only the last one counts"
                for k in out
                if n[k] > 1
            )
        return out

    text = re.sub(
        r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or "\n" * m[0].count("\n"), text, flags=re.S
    )
    text = re.sub(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', lambda m: m[1] or "", text)
    data = json.loads(text if text.strip() else "{}", object_pairs_hook=members)
    if not isinstance(data, dict):
        raise ValueError("must be an object, {…}")
    return data


def merge(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, Any]:
    """b over a; dicts merge, lists of only +name/-name entries change the list below."""
    out = dict(a)
    for k, v in b.items():
        old = out.get(k)
        if isinstance(old, dict) and isinstance(v, dict):
            out[k] = merge(old, v)
        elif (
            isinstance(v, list)
            and isinstance(old, list)
            and v
            and all(isinstance(x, str) and x[:1] in ("+", "-") for x in v)
        ):
            cut = {x[1:] for x in v if x[0] == "-"}
            out[k] = [x for x in old if x not in cut] + [x[1:] for x in v if x[0] == "+" and x[1:] not in old]
        else:
            out[k] = v
    return out


def checked(file: Path | str, data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """(settings of a file without those that have a wrong value, what is wrong with these)."""
    data, notes = {k: dict(v) if isinstance(v, dict) else v for k, v in data.items()}, []
    if isinstance(data.get("sandbox"), bool):
        data["sandbox"] = "on" if data["sandbox"] else "off"
    for s in SETTINGS.values():
        top, _, key = s.key.rpartition(".")
        inside = data.get(top, {}) if top else data
        if not isinstance(inside, dict):
            del data[top]
            notes.append(f"{file}: {top} must be an object, {{…}}; it is not used")
        elif key in inside and not s.fits(inside[key]):
            if s.key in STRICT:
                raise ValueError(f"{file}: {s.key} must be {s.allowed}")
            del inside[key]
            notes.append(f"{file}: {s.key} must be {s.allowed}; it is not used")
    models = data.get("compaction", {}).get("modelOverrides", {})
    for model, change in models.items():
        got, wrong = checked(f"{file}: {model}", {"compaction": change})
        models[model] = got.get("compaction", {})
        notes += wrong
    return data, notes


def layers(root: Path, given: dict[str, Any] | None = None) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """({"you": …, "this project": …, "this run": …}, notes); later ones count more. `given` is of the command line."""
    yours, its = user_dir() / "settings.json", Path(root) / ".lane" / "settings.json"
    notes: list[str] = []
    mine, wrong = checked(yours, read_json(yours, notes))
    notes += wrong
    project: dict[str, Any] = {}
    if trusted(root) and its.is_file():  # an agent could have put a pipe there
        try:
            project = read_json(its, notes)
        except (OSError, ValueError) as e:  # yours still count
            notes.append(f"{e}; it is not used")
        if ignored := USER_ONLY & set(project):
            notes.append(f"{its}: {', '.join(sorted(ignored))} can only be set in {yours}")
        project, wrong = checked(its, {k: v for k, v in project.items() if k not in USER_ONLY})
        notes += wrong
    return {"you": mine, "this project": project, "this run": checked("lane", given or {})[0]}, notes


def load(
    root: Path, given: dict[str, Any] | None = None, asks: bool = True
) -> tuple[dict[str, Any], list[str]]:
    """(settings, notes). Project settings count only if the project is trusted, and never for USER_ONLY keys. What is left out of one that is not is in
    the notes. asks: is there somebody who is asked about the servers of its .mcp.json when they are used?"""
    all, notes = layers(root, given)
    out = functools.reduce(merge, all.values(), DEFAULTS)
    out["userDir"] = str(user_dir())
    out["trusted"] = (given or {}).get("trusted", True) and trusted(root)
    if not out["trusted"] and (its := [x for x in brings(root) if not (asks and x.startswith(".mcp.json"))]):
        more = f" and {len(its) - 4} more" * (len(its) > 4)
        notes.append(
            f"not used, as this project is not trusted: {', '.join(its[:4])}{more}; /trust in lane to use it"
        )
    # they run in the interface, outside the sandbox: with it on, nothing that an agent can write
    out["projectPlugins"] = out["trusted"] and out["sandbox"] == "off"
    return out, notes


def at(data: Any, key: str, default: Any = None) -> Any:
    """data["a"]["b"] for "a.b"."""
    for k in key.split("."):
        data = data[k] if isinstance(data, dict) and k in data else default
    return data


def shown(
    root: Path, given: dict[str, Any] | None = None, known: Callable[[str], object] = lambda name: False
) -> dict[str, dict[str, Any]]:
    """{key: {"value", "from": "", "you", "this project" or "this run", "yours": what it is without the last two}} of all with a name. A list that the
    project has also stands as it is there: "own". known: see model()."""
    all, none = layers(root, given)[0], object()
    now, yours = functools.reduce(merge, all.values(), DEFAULTS), merge(DEFAULTS, all["you"])
    value = lambda x, k: model(x, known) if k == "defaultModel" else at(x, k)
    return {
        k: {
            "value": value(now, k),
            "from": next((who for who in reversed(all) if at(all[who], k, none) is not none), ""),
            "yours": value(yours, k),
            **({"own": own} if isinstance(own := at(all["this project"], k), list) else {}),
        }
        for k, s in SETTINGS.items()
        if s.name
    }


def model(settings: Mapping[str, Any], known: Callable[[str], object] = lambda name: False) -> str | None:
    """The default model with its provider. known: whether there is one of this name, as openrouter also has anthropic/…"""
    p, m = settings.get("defaultProvider"), settings.get("defaultModel")
    return f"{p}/{m}" if p and m and ("/" not in m or known(f"{p}/{m}")) else m


def _trust_file() -> Path:
    return user_dir() / "trust.json"


def brings(root: Path) -> list[str]:
    """What a project has for lane that would run, or say what runs, without anybody asking for it."""
    lane = Path(root) / ".lane"
    out = [
        str(f.relative_to(root))
        for x in ("plugins/*.py", "ui/*.py", "skills/*/ui/*.py")
        for f in sorted(lane.glob(x))
    ]
    out += [str(f.relative_to(root)) for f in (lane / "settings.json", lane / "models.json") if f.exists()]
    for file in Path(root) / ".mcp.json", lane / "mcp.json":
        try:
            found = read_json(file).get("mcpServers") if file.is_file() else None
        except (OSError, ValueError):
            found = {"?": {}}
        for name, x in found.items() if isinstance(found, dict) else ():
            x = x if isinstance(x, dict) else {}
            what = x.get("url") or " ".join(map(str, [x.get("command", ""), *(x.get("args") or [])]))
            out.append(f"{file.relative_to(root)}: MCP server {name} {what}".strip())
    return out


def trusted(root: Path) -> bool:
    """Trusted by you, or nothing there that needs trust."""
    return known(root) or not brings(root)


def known(root: Path) -> bool:
    """Is it, or the repository of which it is a worktree, one that you trust?"""
    root, yours = Path(root).resolve(), names(_trust_file(), "projects")
    return str(root) in yours or bool(main := worktree_of(root)) and str(main) in yours


def refused(root: Path) -> bool:
    """Have you said no? That of a worktree does not count once you trust its repository."""
    return str(Path(root).resolve()) in names(_trust_file(), "refused") and not known(root)


def unused(file: Path, root: Path) -> str | None:
    """Why a file of a project does not count, or None."""
    return (
        f"{file} is not used because this project is not trusted yet; /trust in lane to use it."
        if file.exists() and not trusted(root)
        else None
    )


def trust(root: Path, yes: bool = True) -> bool:
    """Remember what you said. True if you trust it now and did not before."""
    me, f = str(Path(root).resolve()), _trust_file()
    before, to, other = known(root), *(("projects", "refused") if yes else ("refused", "projects"))
    if me not in names(f, to) or me in names(f, other):

        def change(text: str) -> str:
            now = parse(text)
            text = put(text, [to], sorted({*now.get(to, []), me}))
            return (
                put(text, [other], sorted({*now.get(other, [])} - {me})) if me in now.get(other, []) else text
            )

        rewrite(f, change)
    return yes and not before


@contextlib.contextmanager
def _names(file: Path) -> Generator[None]:
    """An error in this block says which file it is about; one in the middle of writing, as on a full disk, does not by itself."""
    try:
        yield
    except OSError as e:
        raise OSError(e.errno, e.strerror, str(file)) if e.errno else e from None


def rewrite(file: Path, change: Callable[[str], str], mode: int = 0o666) -> None:
    """Replace the text of a JSON file with change(text), while no other lane can. mode: the most that
    anybody may do with it; with 0o600, for what can hold keys, a new folder is only for you, too.
    The old file stays if this fails, as on a full disk. A link to a file elsewhere stays a link."""
    # not a project that is gone
    file.parent.mkdir(0o700 if mode == 0o600 else 0o777, parents=file.parent.name != ".lane", exist_ok=True)
    lock = os.open(file.parent, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        read_json(file)  # says what is wrong with it
        # with the line ends that it has
        text = change(file.read_bytes().decode("utf-8-sig") if file.exists() else "")
        parse(text)
        real = file.resolve()
        new = real.with_name(f"{real.name}.{secrets.token_hex(4)}")
        try:
            with _names(real):
                new.touch(real.stat().st_mode & mode if real.exists() else mode)
                new.write_text(text, newline="")
                os.replace(new, real)
        finally:
            new.unlink(missing_ok=True)
    finally:
        os.close(lock)


def _mark(folder: Path) -> str:
    """What only this user's lanes can put into this very session folder, also after it was moved: an agent can read the mark, but not use it for another one."""
    f = user_dir() / "secret"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        new = f.with_name(f"secret.{secrets.token_hex(4)}")
        try:
            with _names(f), contextlib.suppress(FileExistsError):  # another lane was faster
                new.write_text(secrets.token_hex(16))
                os.link(new, f)
        finally:
            new.unlink(missing_ok=True)
    return hmac.new(
        f.read_bytes(), str(os.stat(folder, follow_symlinks=False).st_ino).encode(), "sha256"
    ).hexdigest()[:32]


def _old_mark(root: Path) -> str | None:
    """The mark was the same in all projects once. It still counts where you have said that you trust the project."""
    f = user_dir() / "mark"
    return f.read_text() if known(root) and f.exists() else None


def foreign(root: Path) -> bool:
    """Is there a session folder that your lanes did not make? Continuing a conversation runs code from it."""
    s = Path(root) / ".lane" / "s"
    if s.is_symlink() or not s.exists():
        return s.is_symlink()
    if not any(
        s.iterdir()
    ):  # asked first: the mark is what another lane, which starts just now, puts there first
        return False
    try:
        with open_own(s / ".mark", "r") as f:  # a link or a pipe there could hold us for ever
            return f.read(99) not in (_mark(s), _old_mark(root))
    except OSError:
        return True


def sessions(root: Path, own: bool = False) -> list[str]:
    """Make the session folder. One that came with the project is set aside, unless own=True says it is yours. Returns notes."""
    s, notes = Path(root) / ".lane" / "s", []
    s.parent.mkdir(exist_ok=True)
    lock = os.open(s.parent, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)  # several lanes may start here at once
        if (not own or s.is_symlink()) and foreign(root):
            with contextlib.suppress(FileNotFoundError), open_own(s / ".lock", "r") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError(
                        f"a lane of another user, or with another home, runs in {root}; end it there first"
                    ) from None
            n = next(n for n in range(1, 10**6) if not os.path.lexists(f"{s}.{n}"))
            s.rename(f"{s}.{n}")
            notes.append(
                f"the conversations in {s} came with the project, or from an older lane, and are not used; they are now in {s}.{n}. Copy a folder back if it is yours"
            )
        s.mkdir(exist_ok=True)
        with contextlib.suppress(OSError):  # another user's
            s.chmod(0o700)  # what agents have read is in there
        if own or not (s / ".mark").exists() or _old_mark(root):  # so that the old one can go one day
            (new := s.parent / ".mark").unlink(missing_ok=True)
            with _names(new), open_own(new, "x") as f:
                f.write(_mark(s))
            # at once, as another window may ask foreign() now; if it is a link, what it leads to stays as it is
            os.replace(new, s / ".mark")
        # each hides itself, so git neither shows nor takes what is in it, whatever becomes of the files beside. After the mark, as an empty folder is yours
        for d in (s, s.parent / "trees"):
            if d.is_dir():
                with contextlib.suppress(OSError), open_own(d / ".gitignore", "x") as f:
                    f.write("*\n")
    finally:
        os.close(lock)
    return notes


def sandbox(root: Path, *kind: str | None) -> str | None:
    """The sandbox that a command line has asked for here last, which counts until another one does; with a `kind`: from now on this one, None for none.
    It is kept with your settings, where no agent in a sandbox can write."""
    f, me = user_dir() / "sandbox.json", str(Path(root).resolve())
    try:
        now = read_json(f).get(me)
        if kind and kind[0] != now:
            rewrite(f, lambda text: put(text, [me], kind[0]), mode=0o600)
        return kind[0] if kind else now
    except (OSError, ValueError, AttributeError):  # damaged, or a folder in which nothing can be written
        return None


def save(changes: Mapping[str, Any], project: Path | None = None) -> bool:
    """Store {key: value} in your settings.json, or in that of a project, which then is one that you trust; True if that is new.
    None: not set any more. All else in the file stays as it is, also its comments."""
    for k, v in changes.items():
        if k not in SETTINGS or v is not None and not SETTINGS[k].fits(v):
            raise ValueError(
                f"{k} must be {SETTINGS[k].allowed}" if k in SETTINGS else f"there is no setting {k!r}"
            )
        if project and k in USER_ONLY:
            raise ValueError(f"{k} can only be set for you, not for a project")
    if project and not trusted(project):
        raise ValueError("this project is not trusted yet; /trust to use its settings")

    def change(text: str) -> str:
        for k, v in changes.items():
            text = put(text, k.split("."), v)
        return text

    rewrite(Path(project) / ".lane" / "settings.json" if project else user_dir() / "settings.json", change)
    return bool(project) and trust(project)


# -- changing one value in the text of a file ---------------------------------------------------------------------
PIECE = re.compile(r'\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"/]+', re.S)


def _members(text: str, at: int) -> tuple[list[dict[str, Any]], int]:  # ty: ignore[invalid-implicit-return]
    """(members, where the "}" is) of the object that begins there. A member: key, begin, value (where that begins), end, comma."""
    out, depth = [], 0
    for m in PIECE.finditer(text, at):
        t = m[0]
        if t.isspace() or t[:2] in ("//", "/*"):
            continue
        depth -= t in "}]"
        if not depth and t == "}":
            return out, m.start()
        if depth == 1 and t == ",":
            out[-1]["comma"] = m.start()
        elif depth == 1 and (not out or "comma" in out[-1]):
            out.append({"key": json.loads(t), "begin": m.start()})
        elif depth and (t != ":" or "value" in out[-1]):
            out[-1].setdefault("value", m.start())
            out[-1]["end"] = m.end()
        depth += t in "{["


def put(text: str, path: Sequence[str], value: Any) -> str:
    """The text of a JSON file with this value at path, ["retry", "enabled"]; None takes it out, also if it stands there twice. Nothing else changes."""
    start = next((m.start() for m in PIECE.finditer(text) if m[0] == "{"), None)
    if start is None:
        text += "\n" * (text[-1:] not in ("", "\n"))  # a comment may end there
        text, start = text + "{\n}\n", len(text)
    for depth, key in enumerate(path, 1):
        members, end = _members(text, start)
        old = next((m for m in reversed(members) if m["key"] == key), None)
        if not old or depth == len(path) or text[old["value"]] != "{":
            break
        start = old["value"]
    if value is None:
        if not old or depth < len(path):
            return text
        return put(_without(text, members, old), path, None)
    for k in reversed(path[depth:]):
        value = {k: value}
    new = json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n" + "  " * depth)
    if old:
        return text[: old["value"]] + new + text[old["end"] :]
    if members and "comma" not in members[-1]:
        text, end = text[: members[-1]["end"]] + "," + text[members[-1]["end"] :], end + 1
    return f"{text[:end].rstrip()}\n{'  ' * depth}{json.dumps(key)}: {new}\n{'  ' * (depth - 1)}{text[end:]}"


def _without(text: str, members: list[dict[str, Any]], old: dict[str, Any]) -> str:
    n = members.index(old)
    comma = old.get("comma") or (members[n - 1]["comma"] if n else None)
    cuts = [(old["begin"], old["end"]), *([(comma, comma + 1)] if comma else [])]
    for a, b in sorted(cuts, reverse=True):
        text = text[:a] + text[b:]
    at = old["begin"] - (comma is not None and comma < old["begin"])
    a, b = text.rfind("\n", 0, at) + 1, (text.find("\n", at) + 1) or len(text)
    return text if text[a:b].strip() else text[:a] + text[b:]  # no empty line where it stood
