"""Settings: defaults, then the user's, then a trusted project's, then the command line. Key names follow pi's settings.json."""
import contextlib
import fcntl
import hmac
import json
import os
import re
import secrets
import shlex
import tempfile
from pathlib import Path
from typing import NamedTuple

from .box import open_own

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
RESTART, NEW, LANE = "after /restart", "in new conversations", "when lane starts again"
SECRET = re.compile(r"key|token(?!iz)|secret|pass|auth|cookie|credential|(?<![a-z])pat(?![a-z])", re.I)  # in the name of a value that is not shown
PASSWORD = re.compile(r"(://[^/\s:@]*:)([^/\s@]+)(?=@)")  # in postgres://user:password@host
VALUE = re.compile(rf"""(?ix) (?<![\w/-]) ( [\w-]* (?:{SECRET.pattern}) [\w-]* ["']? \s* [:=] \s* (?:(?:bearer|basic)\s+)?   # NAME=value, Name: value
    | --?[\w-]* (?:{SECRET.pattern}) [\w-]* \s+ | \bbearer\s+ )   # --name value
    ("[^"]*" | '[^']*' | [^\s"'&]+)""")


def masked(v):
    """A text, or a command as a list, as it is shown: without what looks like a secret."""
    if isinstance(v, str):
        return VALUE.sub(r"\1…", PASSWORD.sub(r"\1…", v))
    out, hide = [], False
    for w in v:
        name, is_, _ = w.partition("=")
        m = "…" if hide else f"{name}=…" if is_ and re.fullmatch(r"[\w-]+", name) and SECRET.search(name) else masked(w)
        out.append(shlex.quote(w) if m == w else m)
        hide = w[:1] == "-" and not is_ and " " not in w and bool(SECRET.search(w))
    return " ".join(out)


def plain(text):
    """Without control characters: what agents and servers write must not steer your terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


class Setting(NamedTuple):
    """One setting. This is the only place that says what it is: the screen /settings, the checks and docs/settings.md come from it."""

    key: str              # in settings.json; "retry.enabled" is "enabled" in "retry"
    kind: str             # yes/no, number, seconds, dollars, text, list, command, choice, model, or an object that only the file can have
    default: object
    name: str             # on the screen; "" if it is only in the file
    help: str
    empty: str = ""       # what the screen shows if nothing is set
    choices: dict = {}    # with what each means
    least: int = 0
    user_only: bool = False  # only you can set it, not a project
    counts: str = ""      # when a change counts, if not at once

    @property
    def allowed(self):
        """What a file may have here, in words."""
        return {"yes/no": "true or false", "number": f"a whole number from {self.least} on", "seconds": f"a number of seconds from {self.least} on",
                "dollars": f"a number of dollars from {self.least} on", "list": 'a list of texts, ["…"]', "command": 'a text or a list of texts, ["…"]', "object": "an object, {…}",
                "choice": " or ".join(f'"{x}"' for x in self.choices)}.get(self.kind, "a text")

    def fits(self, v):
        if v is None:
            return self.default is None and "." not in self.key
        if self.key == "sandbox" and isinstance(v, bool):
            return True
        if self.kind in ("number", "seconds", "dollars"):
            return isinstance(v, int if self.kind == "number" else (int, float)) and not isinstance(v, bool) and v >= self.least
        if self.kind == "list" or self.kind == "command" and isinstance(v, list):
            return isinstance(v, list) and all(isinstance(x, str) for x in v)
        return isinstance(v, {"yes/no": bool, "object": dict}.get(self.kind, str)) and (not self.choices or v in self.choices)

    def text(self, v):
        """A text or a list as a person types it."""
        return "" if v is None else str(v) if not isinstance(v, list) else shlex.join(v) if self.kind == "command" else ", ".join(v)

    def safe(self, v):
        """The same without what looks like a secret."""
        return masked(v if self.kind == "command" and v else self.text(v))

    def show(self, v):
        """The value as a person reads it."""
        if self.key == "sandbox" and isinstance(v, bool):
            return "on" if v else "off"
        if v is None or v in ("", []):
            return self.empty
        if self.kind in ("yes/no", "seconds", "dollars"):
            return ("yes" if v else "no") if self.kind == "yes/no" else f"{v:g} s" if self.kind == "seconds" else f"${v:.2f}" if round(v, 2) == v else f"${v:g}"
        return self.safe(v)

    def read(self, text):
        """The value that a person has typed; nothing: None, so that the default counts; no such value: False, which does not fit."""
        text = text.strip()
        try:
            if self.kind in ("number", "seconds", "dollars") and text:
                n = float(text.strip("$s "))
                return int(n) if n == int(n) else n
            return (shlex.split(text) if self.kind == "command" else [x.strip() for x in text.split(",") if x.strip()] if self.kind == "list" else text) if text else None
        except (ValueError, OverflowError):
            return False


GROUPS = {
    "model and thinking": [
        Setting("defaultProvider", "text", None, "", "The provider of `defaultModel`."),
        Setting("defaultModel", "model", None, "Model", "What conversations begin with; the one on screen changes, too.", "none"),
        Setting("defaultThinkingLevel", "choice", None, "Thinking level", "How much the model thinks; in the conversation on screen, too.", "medium", dict.fromkeys(LEVELS)),
        Setting("enabledModels", "list", [], "Models for ctrl+p", "Names or patterns such as deepseek/*; ctrl+p goes through these.", "all with a key"),
    ],
    "conversation": [
        Setting("compaction.enabled", "yes/no", True, "Shorten long conversations", "Before the model's memory is full, old turns move to a file and a digest stays."),
        Setting("compaction.reserveTokens", "number", None, "", "So many tokens stay free; the default is 16384, or a quarter of the context window if that is less."),
        Setting("compaction.keepRecentTokens", "number", None, "", "About so many of the last tokens stay as they are; the default is 20000."),
        Setting("compaction.modelOverrides", "object", None, "", 'The same for single models: `{"deepseek/deepseek-flash": {"reserveTokens": 100000}}`.'),
        Setting("contextFiles", "yes/no", True, "Read AGENTS.md", "Agents get AGENTS.md or CLAUDE.md of the project and of your settings folder.", counts=NEW),
        Setting("retry.enabled", "yes/no", True, "Try failed calls again", "When the provider is busy or the connection breaks."),
        Setting("retry.maxRetries", "number", 10, "Tries after a failure", "How often a model call is tried again."),
        Setting("retry.baseDelayMs", "number", 2000, "", "The wait before the first of these tries; it doubles each time."),
        Setting("retry.maxAgentDelayMs", "number", 10000, "", "The wait grows up to this; each may take up to twice as long, so that agents do not all come back at once. With the defaults lane tries for about two minutes. If the provider names a time, that counts instead, but if it is more than a minute and more than this, lane does not try again."),
        Setting("httpIdleTimeoutMs", "number", 600000, "", "A model call that sends nothing for so long has failed.", least=1),
    ],
    "agents": [
        Setting("maxAgents", "number", None, "Agents at work at once", "More wait for their turn.", "no limit", least=1, user_only=True),
        Setting("idleAgentSeconds", "seconds", 300, "End idle agents after", "Only the process of a finished agent ends; a message brings it back."),
        Setting("freezeSeconds", "seconds", 30, "Restart stuck agents after", "For an agent whose Python does not answer for so long.", least=1, user_only=True),
        Setting("python", "command", None, "Python of the agents", "A command that starts Python.", "the project's", user_only=True, counts=RESTART),
    ],
    "safety": [
        Setting("sandbox", "choice", False, "Sandbox", "What agents can reach. Needs bwrap.", user_only=True, counts=LANE, choices={
            "off": "all that you can", "on": "write only in the project", "closed": "also see nothing else, no network", "readonly": "closed, and write nothing"}),
        Setting("spendingCap", "dollars", None, "Spending cap", "For each run of lane; calls that could pass it wait until there is room or you raise it, those of scripts and editors are refused. /cap changes only this run.", "none", user_only=True),
        Setting("passEnv", "list", [], "Keys that agents may see", "Names of variables with model keys, such as OPENAI_API_KEY.", "none", user_only=True, counts=RESTART),
    ],
    "display": [
        Setting("theme", "theme", "terminal", "Theme", "The colours of the interface. `terminal` fits a dark and a light one."),
        Setting("hideThinkingBlock", "yes/no", False, "Hide the thinking", "Unless you open it with ctrl+t; else each thought is one line."),
        Setting("copyOnSelect", "yes/no", True, "Copy what you select", "Text that you select with the mouse is in the clipboard at once."),
        Setting("externalEditor", "text", None, "Editor", "The command that ctrl+g and o start.", "$VISUAL, $EDITOR or vi", user_only=True),
    ],
    "tools and skills": [
        Setting("skills", "list", [], "More folders with skills", "Beside .agents/skills, .claude/skills and skills in your settings folder.", "none"),
        Setting("bashTool", "yes/no", False, "A tool for bash", "Agents have a tool of its own for bash beside python.", counts=RESTART),
        Setting("shellCommandPrefix", "text", None, "Before each command", "Bash runs this first, such as shopt -s expand_aliases.", "nothing", user_only=True),
    ],
}
SETTINGS = {s.key: s for group in GROUPS.values() for s in group}
USER_ONLY = {s.key for s in SETTINGS.values() if s.user_only}
STRICT = "sandbox", "spendingCap"  # lane does not start with a mistake in these: the default would protect less than you meant
DEFAULTS = {}
for _s in SETTINGS.values():
    _top, _, _key = _s.key.rpartition(".")
    if not _top or _s.default is not None:
        (DEFAULTS.setdefault(_top, {}) if _top else DEFAULTS)[_key] = _s.default


def user_dir():
    return Path(os.environ.get("LANE_HOME") or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "lane")


def read_json(path):
    """JSON that may contain // comments and trailing commas. {} if there is no such file."""
    try:
        return parse(Path(path).read_text("utf-8-sig"))  # some editors put a mark at the beginning
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None


def names(path, key):
    """The list of texts under this key of a file."""
    found = read_json(path).get(key, [])
    if not isinstance(found, list) or not all(isinstance(x, str) for x in found):
        raise ValueError(f"{path}: {key} must be a list of texts")
    return found


def parse(text):
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or "\n" * m[0].count("\n"), text, flags=re.S)
    text = re.sub(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', lambda m: m[1] or "", text)
    data = json.loads(text if text.strip() else "{}")
    if not isinstance(data, dict):
        raise ValueError("must be an object, {…}")
    return data


def merge(a, b):
    """b over a; dicts merge, lists of only +name/-name entries change the list below."""
    out = dict(a)
    for k, v in b.items():
        old = out.get(k)
        if isinstance(old, dict) and isinstance(v, dict):
            out[k] = merge(old, v)
        elif isinstance(v, list) and isinstance(old, list) and v and all(isinstance(x, str) and x[:1] in ("+", "-") for x in v):
            cut = {x[1:] for x in v if x[0] == "-"}
            out[k] = [x for x in old if x not in cut] + [x[1:] for x in v if x[0] == "+" and x[1:] not in old]
        else:
            out[k] = v
    return out


def checked(file, data):
    """(settings of a file without those that have a wrong value, what is wrong with these)."""
    data, notes = {k: dict(v) if isinstance(v, dict) else v for k, v in data.items()}, []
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


def layers(root, given=None):
    """({"you": …, "this project": …, "this run": …}, notes); later ones count more. `given` is of the command line."""
    yours, its = user_dir() / "settings.json", Path(root) / ".lane" / "settings.json"
    mine, notes = checked(yours, read_json(yours))
    project = {}
    if note := unused(its, root):
        notes.append(note)
    elif its.is_file():  # an agent could have put a pipe there
        try:
            project = read_json(its)
        except (OSError, ValueError) as e:  # yours still count
            notes.append(f"{e}; it is not used")
        if ignored := USER_ONLY & set(project):
            notes.append(f"{its}: {', '.join(sorted(ignored))} can only be set in {yours}")
        project, wrong = checked(its, {k: v for k, v in project.items() if k not in USER_ONLY})
        notes += wrong
    return {"you": mine, "this project": project, "this run": given or {}}, notes


def load(root, given=None):
    """(settings, notes). Project settings count only if the project is trusted, and never for USER_ONLY keys."""
    out, (all, notes) = DEFAULTS, layers(root, given)
    for x in all.values():
        out = merge(out, x)
    out["sandbox"] = next((v for k, v in (("on", True), ("off", False), (None, False)) if out["sandbox"] == k), out["sandbox"])
    out["userDir"] = str(user_dir())
    # interface plugins run outside the sandbox, so with it on, nothing an agent can write is loaded there
    out["trusted"] = (given or {}).get("trusted", True) and trusted(root)
    out["projectPlugins"] = out["trusted"] and not out["sandbox"]
    return out, notes


def at(data, key, default=None):
    """data["a"]["b"] for "a.b"."""
    for k in key.split("."):
        data = data[k] if isinstance(data, dict) and k in data else default
    return data


def shown(root, given=None, known=lambda name: False):
    """{key: (value, where it comes from: "", "you", "this project" or "this run", what it is without a project and this run)} of all with a name.
    known: see model()."""
    now, (all, _) = load(root, given)[0], layers(root, given)
    yours, none = merge(DEFAULTS, all["you"]), object()
    value = lambda x, k: model(x, known) if k == "defaultModel" else at(x, k)  # noqa: E731
    return {k: (value(now, k), next((who for who in reversed(all) if at(all[who], k, none) is not none), ""), value(yours, k)) for k, s in SETTINGS.items() if s.name}


def model(settings, known=lambda name: False):
    """The default model with its provider. known: whether there is one of this name, as openrouter also has anthropic/…"""
    p, m = settings.get("defaultProvider"), settings.get("defaultModel")
    return f"{p}/{m}" if p and m and ("/" not in m or known(f"{p}/{m}")) else m


def _trust_file():
    return user_dir() / "trust.json"


def carries_code(root):
    lane = Path(root) / ".lane"
    return any([(lane / "settings.json").exists(), (lane / "models.json").exists(), (lane / "mcp.json").exists(), *lane.glob("plugins/*.py"), *lane.glob("ui/*.py"), *lane.glob("lib/*")])


def trusted(root):
    """Trusted by you, or nothing there that needs trust."""
    return not carries_code(root) or known(root)


def known(root):
    """Have you said that you trust it?"""
    return str(Path(root).resolve()) in names(_trust_file(), "projects")


def unused(file, root):
    """Why a file of a project does not count, or None."""
    return f"{file} is not used because this project is not trusted yet; /trust to use it" if file.exists() and not trusted(root) else None


def trust(root, yes=True):
    """True if that is new."""
    me, f = str(Path(root).resolve()), _trust_file()
    if (me in names(f, "projects")) == yes:
        return False
    rewrite(f, lambda text: put(text, ["projects"], sorted({*parse(text).get("projects", []), me} if yes else {*parse(text).get("projects", [])} - {me})))
    return True


def write_private(path, data):
    """Replace a JSON file in one step; only the user can read it. A symlink into somebody's dotfiles stays."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created with mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise


@contextlib.contextmanager
def _names(file):
    """An error in this block says which file it is about; one in the middle of writing, as on a full disk, does not by itself."""
    try:
        yield
    except OSError as e:
        raise OSError(e.errno, e.strerror, str(file)) if e.errno else e from None


def rewrite(file, change, mode=0o666):
    """Replace the text of a JSON file with change(text), while no other lane can. mode: of a new file.
    The old file stays if this fails, as on a full disk. A link to a file elsewhere stays a link."""
    file.parent.mkdir(parents=file.parent.name != ".lane", exist_ok=True)  # not a project that is gone
    lock = os.open(file.parent, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        read_json(file)  # says what is wrong with it
        text = change(file.read_bytes().decode("utf-8-sig") if file.exists() else "")  # with the line ends that it has
        parse(text)
        real = file.resolve()
        new = real.with_name(f"{real.name}.{secrets.token_hex(4)}")
        try:
            with _names(real):
                new.touch(real.stat().st_mode & 0o777 if real.exists() else mode)
                new.write_text(text, newline="")
                os.replace(new, real)
        finally:
            new.unlink(missing_ok=True)
    finally:
        os.close(lock)


def _mark(folder):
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
    return hmac.new(f.read_bytes(), str(os.stat(folder, follow_symlinks=False).st_ino).encode(), "sha256").hexdigest()[:32]


def _old_mark(root):
    """The mark was the same in all projects once. It still counts where you have said that you trust the project."""
    f = user_dir() / "mark"
    return f.read_text() if known(root) and f.exists() else None


def foreign(root):
    """Is there a session folder that your lanes did not make? Continuing a conversation runs code from it."""
    s = Path(root) / ".lane" / "s"
    if s.is_symlink() or not s.exists():
        return s.is_symlink()
    try:
        with open_own(s / ".mark", "r") as f:  # a link or a pipe there could hold us for ever
            return f.read(99) not in (_mark(s), _old_mark(root))
    except OSError:
        return any(s.iterdir())


def sessions(root, own=False):
    """Make the session folder. One that came with the project is set aside, unless own=True says it is yours. Returns notes."""
    s, notes = Path(root) / ".lane" / "s", []
    s.parent.mkdir(exist_ok=True)
    lock = os.open(s.parent, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)  # several lanes may start here at once
        if (not own or s.is_symlink()) and foreign(root):
            n = next(n for n in range(1, 10**6) if not os.path.lexists(f"{s}.{n}"))
            s.rename(f"{s}.{n}")
            notes.append(f"the conversations in {s} came with the project, or from an older lane, and are not used; they are now in {s}.{n}. Copy a folder back if it is yours")
        s.mkdir(exist_ok=True)
        if own or not (s / ".mark").exists():
            (new := s.parent / ".mark").unlink(missing_ok=True)
            with _names(new), open_own(new, "x") as f:
                f.write(_mark(s))
            os.replace(new, s / ".mark")  # at once, as another window may ask foreign() now; if it is a link, what it leads to stays as it is
    finally:
        os.close(lock)
    return notes


def sandbox(root, *kind):
    """The sandbox that the command line of the last lane here had asked for, for `lane -c`; with a `kind`: from now on this one, None for none.
    It is kept with your settings, where no agent in a sandbox can write."""
    f, me = user_dir() / "sandbox.json", str(Path(root).resolve())
    try:
        now = read_json(f).get(me)
        if kind and kind[0] != now:
            rewrite(f, lambda text: put(text, [me], kind[0]), mode=0o600)
        return kind[0] if kind else now
    except (OSError, ValueError, AttributeError):  # damaged, or a folder in which nothing can be written
        return None


def save(changes, project=None):
    """Store {key: value} in your settings.json, or in that of a project, which then is one that you trust; True if that is new.
    None: not set any more. All else in the file stays as it is, also its comments."""
    for k, v in changes.items():
        if k not in SETTINGS or v is not None and not SETTINGS[k].fits(v):
            raise ValueError(f"{k} must be {SETTINGS[k].allowed}" if k in SETTINGS else f"there is no setting {k!r}")
        if project and k in USER_ONLY:
            raise ValueError(f"{k} can only be set for you, not for a project")
    if project and not trusted(project):
        raise ValueError("this project is not trusted yet; /trust to use its settings")

    def change(text):
        for k, v in changes.items():
            text = put(text, k.split("."), v)
        return text

    rewrite(Path(project) / ".lane" / "settings.json" if project else user_dir() / "settings.json", change)
    return bool(project) and trust(project)


# -- changing one value in the text of a file ---------------------------------------------------------------------
PIECE = re.compile(r'\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"/]+', re.S)


def _members(text, at):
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


def put(text, path, value):
    """The text of a JSON file with this value at path, ["retry", "enabled"]; None takes it out. Nothing else changes."""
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
        return _without(text, members, old) if old and depth == len(path) else text
    for k in reversed(path[depth:]):
        value = {k: value}
    new = json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n" + "  " * depth)
    if old:
        return text[: old["value"]] + new + text[old["end"] :]
    if members and "comma" not in members[-1]:
        text, end = text[: members[-1]["end"]] + "," + text[members[-1]["end"] :], end + 1
    return f"{text[:end].rstrip()}\n{'  ' * depth}{json.dumps(key)}: {new}\n{'  ' * (depth - 1)}{text[end:]}"


def _without(text, members, old):
    n = members.index(old)
    comma = old.get("comma") or (members[n - 1]["comma"] if n else None)
    cuts = [(old["begin"], old["end"]), *([(comma, comma + 1)] if comma else [])]
    for a, b in sorted(cuts, reverse=True):
        text = text[:a] + text[b:]
    at = old["begin"] - (comma is not None and comma < old["begin"])
    a, b = text.rfind("\n", 0, at) + 1, (text.find("\n", at) + 1) or len(text)
    return text if text[a:b].strip() else text[:a] + text[b:]  # no empty line where it stood
