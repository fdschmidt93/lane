"""Which models exist, where they live and which key opens them.

Read in this order, later ones win: the built-in catalog (tools/make_catalog.py), plugins in <user_dir>/providers/*.py,
<user_dir>/models.json, <project_dir>/models.json. The files are pi's (github.com/earendil-works/pi, MIT), unchanged.
"""

from __future__ import annotations

import contextlib
import copy
import difflib
import fnmatch
import gzip
import json
import math
import os
import re
import signal
import subprocess
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, ValuesView
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lane.core import config, packages
from lane.core.wire import ModelInfo

from .common import APIS, ProviderError, cost, file, register

if TYPE_CHECKING:
    import builtins


AUTH_HEADERS = {"authorization", "x-api-key", "x-goog-api-key", "api-key", "cf-aig-authorization"}
FIELDS = {
    "baseUrl": str,
    "api": str,
    "apiKey": str,
    "name": str,
    "authHeader": bool,
    "headers": dict,
    "compat": dict,
    "models": list,
    "modelOverrides": dict,
}
MODEL_FIELDS = {
    "id": str, "name": str, "api": str, "baseUrl": str, "reasoning": bool, "input": list, "cost": dict, "headers": dict, "compat": dict,
    "thinkingLevelMap": dict, "samplingParams": dict, "samplingParamsByThinkingLevel": dict, "contextWindow": (int, float), "maxTokens": (int, float),
}  # fmt: skip
AFRESH = "end lane with /quit and start it again."  # leaving is not enough: what runs on has the variables of its start
FREE = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
# servers that are found if they run here, at their usual ports
LOCAL = {
    "vllm": ("vLLM", 8000),
    "ollama": ("Ollama", 11434),
    "lmstudio": ("LM Studio", 1234),
}
COMPAT = {
    **dict.fromkeys(
        ("chatTemplateKwargs", "chatTemplateArgs", "openRouterRouting", "vercelGatewayRouting"), dict
    ),
    **dict.fromkeys(
        (
            "maxTokensField",
            "thinkingFormat",
            "thinkingTokenBudgetField",
            "sessionAffinityFormat",
            "cacheControlFormat",
        ),
        str,
    ),
    "allowedFallbackModels": list,
}


class Model(dict):
    """What is known about a model, safe to print and to send. Headers from configuration may be secrets: they are in
    `secret`, and the dict only names them in "hiddenHeaders". So pass this object to stream(), not a copy."""

    secret: dict[str, str] = {}


def served(url: str, key: str | None) -> list[dict]:
    """The models of a server as entries for models.json, from GET /models; vLLM also says there how long their context is. [] if it does not answer."""
    import httpx2

    try:
        with httpx2.Client(
            timeout=1, trust_env="//127.0.0.1" not in url and "//localhost" not in url
        ) as c:  # no proxy leads to this computer
            rows = (
                c.get(f"{url.rstrip('/')}/models", headers={"Authorization": f"Bearer {key}"} if key else {})
                .raise_for_status()
                .json()["data"]
            )
        vllm = lambda m: (
            {"contextWindow": n, "maxTokens": n, "cost": dict(FREE)}
            if isinstance(n := m.get("max_model_len"), int)
            else {}
        )
        return [
            {"id": m["id"], "name": m["id"].rstrip("/").split("/")[-1], **vllm(m)}
            for m in rows
            if m.get("id")
        ]
    except Exception:  # it does not run, or is another program
        return []


class Registry:
    def __init__(self, user_dir: Path, project_dir: Path | None = None, trusted: bool = False) -> None:
        self.user_dir = Path(user_dir)
        self.project_dir = project_dir and Path(project_dir)
        self.trusted = trusted
        # plugin or file -> (the APIs it registered, its entries) as it last worked
        self.good: dict[
            Path, tuple[dict[str, Callable[..., Awaitable[dict]]], builtins.list[tuple[str, dict]]]
        ] = {}
        self.known: set[str] = set()  # names by which a model has been found
        self.apis = dict(APIS)
        self.whole = None, {}, {}  # (models, the same by "provider/id", {id: its providers})
        self.catalog = (
            Path(__file__).parent / "catalog.json.gz"
        ).read_bytes()  # once: an update of lane takes the file away while this one goes on
        # when servers were asked for their models, and what they said: {provider: entries}
        self.asked = 0
        self.served: dict[str, builtins.list[dict]] = {}
        self.reload()

    def __repr__(self) -> str:
        return f"<Registry: {len(self.models)} models, {len(self.problems)} problems>"

    def reload(self) -> None:
        """Read everything again. `problems` lists, in sentences, what could not be used."""
        self.problems, self.providers, self.seen, self.before, self.good = [], {}, self.files(), self.good, {}
        APIS.clear()
        APIS.update(self.apis)  # a plugin that wraps one of them must not wrap itself
        data = json.loads(gzip.decompress(self.catalog))
        for name, p in data["providers"].items():
            models = {m["id"]: Model(m, provider=name) for m in p["models"]}
            self.providers[name] = {
                "name": p["name"],
                "env": p["env"],
                "note": p.get("note"),
                "headers": {},
                "models": models,
            }
        here = {name: f"http://127.0.0.1:{port}/v1" for name, (_, port) in LOCAL.items()}
        for name, url in here.items():
            self.providers[name], _ = self.configure(
                name, {"name": LOCAL[name][0], "baseUrl": url, "api": "openai-completions", "apiKey": "none"}
            )
        for path in sorted({*self.plugins(), *(p for p in self.before if p.suffix == ".py")}):
            self.layer(path)
        self.layer(self.user_dir / "models.json")
        if self.project_dir:
            path = self.project_dir / "models.json"
            if self.trusted:
                self.layer(path)
            elif path.exists():
                self.problems.append(
                    f"{path} is ignored because this project is not trusted. It could send your keys elsewhere; trust the project to use it."
                )
        # see look()
        self.silent = {
            name: p["baseUrl"]
            for name, p in self.providers.items()
            if p.get("baseUrl") and not p["models"] and not p.get("named")
        }
        for name in self.silent:
            self.providers[name], _ = self.configure(
                name,
                {
                    "api": self.providers[name].get("api") or "openai-completions",
                    "models": self.served.get(name, []),
                    "modelOverrides": self.providers[name].get("changes", {}),
                },
            )
            if self.silent[name] == here.get(name) and not self.served.get(name):
                del self.providers[name]  # none runs here, and nobody has said so
        self.models = [m for name, p in self.providers.items() for m in self.finish(name, p)]
        try:
            self.stored()
        except ProviderError as e:
            self.problems.append(str(e))
        auth = self.user_dir / "auth.json"
        if auth.exists() and auth.stat().st_mode & 0o077:
            self.problems.append(
                f"Other users of this computer can read your keys in {auth}. Run: chmod 600 {auth}"
            )

    def files(self) -> set[bool | tuple[Path, int, int]]:
        """The files read here, each with its size and the time it was last touched, and whether those of the project count."""
        paths = [
            self.user_dir / "models.json",
            *self.plugins(),
            *([self.project_dir / "models.json"] if self.project_dir else []),
        ]
        found = {self.trusted}
        for p in paths:
            with contextlib.suppress(OSError):
                # unlike mtime it also changes with chmod
                found.add((p, (s := p.stat()).st_ctime_ns, s.st_size))
        return found

    def plugins(self) -> builtins.list[Path]:
        return [f for d in packages.folders(self.user_dir, "providers") for f in d.glob("*.py")]

    def follow(self) -> None:
        """Read changed files again."""
        if self.files() != self.seen:
            self.again()

    def again(self) -> None:
        new = copy.copy(self)  # a thread may be looking for a key meanwhile
        new.reload()
        self.problems = new.problems
        self.providers = new.providers
        self.models = new.models
        self.seen = new.seen
        self.good = new.good
        self.silent = new.silent

    def look(self) -> bool:
        """Ask the servers of which no file names a model which ones they have. True if that is news. Those that do not answer within a second
        keep what they said before."""
        self.follow()
        self.asked = time.monotonic()

        def ask(name: str) -> list[dict] | None:
            try:
                key = self.key({"provider": name})
            except ProviderError:  # that is said when a model of it is used; the others have models
                return None
            return served(self.silent[name], key)

        with ThreadPoolExecutor(8) as pool:
            said = pool.map(ask, names := list(self.silent))
            new = {
                **self.served,
                **{name: models for name, models in zip(names, said, strict=True) if models},
            }
        if news := new != self.served:
            self.served = new
            self.again()
        return news

    # -- layers -----------------------------------------------------------------------------------------------

    def layer(self, path: Path) -> None:
        """Lay a file over what is known. If it is broken or gone, it counts as it last was, and so does an entry with a mistake:
        without its baseUrl, say, a conversation would go to another server from one step to the next."""
        apis, (old_apis, old) = dict(APIS), self.before.get(path, ({}, []))
        entries, plugin = [], path.suffix == ".py"
        try:
            text = path.read_text("utf-8-sig")
            if plugin:
                self.run(path, text, entries)
            else:
                twice: list[str] = []
                entries += config.parse(text, twice)["providers"].items()
                self.problems += [f"{path}: {x}" for x in twice]
        except (Exception, SystemExit) as e:
            kept = " What it said before still counts." if path in self.before else ""
            if not path.exists():
                if not kept:
                    return
                self.problems.append(f"{path} is gone. What it said counts until lane ends.")
            elif plugin:
                self.problems.append(
                    f"The provider plugin {path} failed with {type(e).__name__}: {e}. Correct it or remove it.{kept}"
                )
            else:
                why = (
                    f"it cannot be read: {e.strerror}"
                    if isinstance(e, OSError)
                    else f"it is not valid JSON: {e}"
                    if isinstance(e, ValueError)
                    else 'it must be an object with "providers", as in pi\'s models.json'
                )
                self.problems.append(f"{path} is ignored: {why}.{kept}")
            APIS.clear()
            APIS.update({**apis, **old_apis})
            entries = old
        used = []
        for name, conf in entries:
            p, wrong = self.configure(name, conf, plugin)
            last = next((c for n, c in old if n == name), conf)
            if wrong and last is not conf:
                conf, (p, _) = last, self.configure(name, last, plugin)
                wrong = [
                    f"{w.removesuffix(' This model is left out.')} The provider stays as it was until this is corrected."
                    for w in wrong
                ]
            self.problems += [f"{path}, provider {name}{w}" for w in wrong]
            if p:
                self.providers[name] = p
                used.append((name, conf))
        self.good[path] = {k: f for k, f in APIS.items() if apis.get(k) is not f}, used

    def run(self, path: Path, text: str, entries: builtins.list[tuple[str, dict]]) -> None:
        """Run a provider plugin; what it registers goes to `entries`."""

        def register_provider(name: str, conf: dict[str, Any]) -> None:
            if callable(conf.get("stream")):
                register(conf["api"], conf["stream"])
            entries.append((name, conf))

        exec(
            compile(text, str(path), "exec"),
            {
                "__name__": f"lane_provider_{path.stem}",
                "__file__": str(path),
                "register": register,
                "register_provider": register_provider,
            },
        )

    def configure(
        self, name: str, conf: dict[str, Any], replace: bool = False
    ) -> tuple[dict[str, Any] | None, builtins.list[str]]:
        """(a provider with one entry laid over what is known of it, or None; what is wrong with the entry).
        `replace`: its models are all there are (pi's registerProvider)."""
        if wrong := mistake(conf, FIELDS):
            return None, [f" is ignored: {wrong}."]
        p: dict[str, Any] = {
            "name": name,
            "env": [],
            "headers": {},
            "models": {},
            **self.providers.get(name, {}),
        }
        problems = []
        p["models"] = {id: copy.copy(m) for id, m in p["models"].items()}
        p |= {k: conf[k] for k in ("name", "baseUrl", "api", "apiKey", "authHeader") if k in conf}
        p["headers"] = {**p["headers"], **conf.get("headers", {})}
        p["compat"] = merge(p.get("compat"), conf.get("compat"))
        for m in p["models"].values():
            if "baseUrl" in conf:
                m["baseUrl"] = conf["baseUrl"]
            if "compat" in conf:
                m["compat"] = merge(m.get("compat"), conf["compat"])
        # for models that a server names later
        p["changes"] = {
            **p.get("changes", {}),
            **conf.get("modelOverrides", {}),
        }
        p["named"] = p.get("named") or bool(conf.get("models"))  # even if none of them can be used
        before = dict(p["models"])
        if replace and conf.get("models"):
            p["models"] = {}
        for entry in conf.get("models", []):
            if isinstance(entry, dict) and entry.get("type", "chat") != "chat":
                continue  # image and decision models
            problems += misplaced(entry)
            wrong = mistake(entry, MODEL_FIELDS) or (None if entry.get("id") else 'a model has no "id"')
            model = None if wrong else self.define(name, p, entry, {**before, **p["models"]})
            wrong = wrong or next(
                (
                    f'model {entry["id"]} has no "{k}", neither here nor at the provider'
                    for k in ("api", "baseUrl")
                    if not model[k]
                ),
                None,
            )
            if wrong:
                problems.append(f": {wrong}. This model is left out.")
            else:
                p["models"][model["id"]] = model
        for id, change in conf.get("modelOverrides", {}).items():
            problems += misplaced(change)
            if wrong := mistake(change, MODEL_FIELDS):
                problems.append(f", override of {id} is ignored: {wrong}.")
            elif id in p["models"]:
                old, deep = p["models"][id], ("compat", "samplingParamsByThinkingLevel")
                fields = {
                    k: v for k, v in change.items() if k not in ("id", "api", "baseUrl", "headers", "apiKey")
                }
                new = Model(
                    {
                        **old,
                        **{
                            k: merge(old.get(k), v, k in deep) if isinstance(v, dict) else v
                            for k, v in fields.items()
                        },
                    }
                )
                p["models"][id] = new
                if "cost" in change and "peak" not in change["cost"]:
                    new["cost"] = {**all_day(old.get("cost")), **change["cost"]}
                if "cost" in change:
                    new["free"] = "output" in change["cost"] and not any(new["cost"].values())
                new.secret = {**old.secret, **change.get("headers", {})}
        return p, problems

    def define(self, name: str, p: dict[str, Any], entry: dict[str, Any], before: dict[str, Model]) -> Model:
        """A model of its own; api and address may come from the provider or a model it already has."""
        first = {m["api"]: m for m in reversed(before.values())}
        like = (
            before.get(entry["id"])
            or first.get(entry.get("api") or p.get("api"))
            or first.get("openai-completions")
            or next(iter(before.values()), {})
        )
        model = Model(
            {
                "name": entry["id"],
                "reasoning": False,
                "input": ["text"],
                "cost": dict(FREE),
                "contextWindow": 128000,
                "maxTokens": 16384,
            }
            | {k: v for k, v in entry.items() if k not in ("headers", "type", "apiKey")},
            provider=name,
            api=entry.get("api") or p.get("api") or like.get("api"),
            baseUrl=entry.get("baseUrl") or p.get("baseUrl") or like.get("baseUrl"),
            compat=merge(p.get("compat"), entry.get("compat")),
        )
        model.secret = dict(entry.get("headers", {}))
        given = entry.get("cost") or {}
        if "output" in given and not any(
            given.values()
        ):  # said to cost nothing, unlike one of which we know no price
            model["free"] = True
        return model

    def finish(self, name: str, p: dict[str, Any]) -> ValuesView[Model]:
        """The provider's models with what they inherit; those with an unknown API are left out."""
        if not p["models"]:
            at = self.silent.get(name)
            self.problems.append(
                f"Provider {name}: "
                + (
                    f"{at}/models does not say which models it has; name them in models.json, or start it."
                    if at and self.asked
                    else f"its models are not known yet; {at} is asked when you choose one."
                    if at
                    else "lane knows no models of it."
                )
            )
        for id, m in list(p["models"].items()):
            if m["api"] not in APIS:
                self.problems.append(
                    f"{name}/{id} is left out: lane does not speak the API {m['api']!r}. It knows {', '.join(APIS)}; a plugin can add more."
                )
                del p["models"][id]
                continue
            try:
                for rates in [m["cost"], *(m["cost"].get("tiers") or [])] if m["cost"] else []:
                    (
                        0.0
                        + rates["input"]
                        + rates["output"]
                        + rates["cacheRead"]
                        + rates["cacheWrite"]
                        + rates.get("inputTokensAbove", 0)
                    )
                cost(m, {"input": 0, "cached": 0, "written": 0, "output": 0})
            except (KeyError, TypeError, ValueError, AttributeError):
                self.problems.append(
                    f"The prices of {name}/{id} are not usable, so its cost is unknown. Compare `cost` with pi's models.json."
                )
                m["cost"] = None
            # the key takes its place
            own = {k.lower() for k in m.secret} | ({"authorization"} if p.get("authHeader") else set())
            m.secret = {**{k: v for k, v in p["headers"].items() if k.lower() not in own}, **m.secret}
            extra = {
                "env": p["env"],
                "note": p.get("note"),
                "authHeader": p.get("authHeader"),
                "hiddenHeaders": sorted(m.secret),
            }
            m.update({k: v for k, v in extra.items() if v})
        return p["models"].values()

    # -- looking up -------------------------------------------------------------------------------------------

    def list(self, available: bool = False) -> builtins.list[Model]:
        """All models, or those whose provider has a key. Key commands are not run for this."""
        self.follow()
        if not available:
            return list(self.models)
        usable = {name for name in self.providers if self.has_key(name)}
        return [m for m in self.models if m["provider"] in usable]

    def find(self, text: str) -> Model:
        """A model by "provider/id", "id", or part of an id or name ("*" allowed): the newest, if they differ only in their version.
        Providers with a key come first."""
        self.follow()
        wanted = text.strip().lower()
        provider, _, rest = wanted.partition("/")
        if (
            self.models is not self.whole[0]
        ):  # this is asked twice for each step of an agent, and there are thousands of models
            whose: dict[str, builtins.list[str]] = {}
            for m in self.models:
                whose.setdefault(m["id"], []).append(m["provider"])
            self.whole = (
                self.models,
                {f"{m['provider']}/{m['id']}".lower(): m for m in reversed(self.models)},
                whose,
            )
        if whole := self.whole[1].get(wanted):
            self.known.add(wanted)
            return whole
        inside = [m for m in self.models if m["provider"].lower() == provider and rest and like(m, rest)]
        found = (
            [m for m in self.models if m["id"].lower() == wanted]
            or inside
            or [m for m in self.models if wanted and like(m, wanted)]
        )
        if not found and self.silent and time.monotonic() - self.asked > 5 and self.look():
            return self.find(text)
        if (
            not found or wanted in self.known
        ):  # its entry was removed: a conversation with it must not go to a similar one
            known = dict.fromkeys(
                f"{m['provider']}/{m['id']}" if "/" in wanted else m["id"] for m in self.models
            )
            near = difflib.get_close_matches(wanted, known, 3)
            hint = f"Did you mean {' or '.join(near)}?" if near else "Give it as provider/id."
            raise ProviderError(f"There is no model {text!r}. {hint}", kind="model")
        usable = {p for p in {m["provider"] for m in found} if self.has_key(p)}
        found = [m for m in found if m["provider"] in usable] or found
        rank, ids = min(m.get("rank", 0) for m in found), {m["id"] for m in found}
        found = [m for m in found if m.get("rank", 0) == rank]
        # x-20260101 loses, and so do x:batch and x-mini if x itself fits, too
        undated = [
            m
            for m in found
            if not re.search(r"-\d{8}$", m["id"])
            and not ((x := re.search(r"[-:][a-z]+$", m["id"])) and m["id"][: x.start()] in ids)
        ] or found
        # ~x is OpenRouter's name for the newest x
        newest = {kind(m["id"]): m for m in sorted(undated[::-1], key=lambda m: m["id"].replace("~", " "))}
        if len(newest) > 1:
            names = sorted((f"{m['provider']}/{m['id']}" for m in newest.values()), key=len)
            raise ProviderError(
                f"{text!r} fits several models. Say which: {', '.join(names[:6])}{', …' if len(names) > 6 else '.'}",
                kind="model",
            )
        best = [m for m in undated if m["id"] == next(iter(newest.values()))["id"]]
        if len(best) > 1:
            raise ProviderError(
                f"Several providers have {best[0]['id']}. Say which: {', '.join(m['provider'] + '/' + m['id'] for m in best)}.",
                kind="model",
            )
        return best[0]

    def alone(self, model: ModelInfo) -> bool:
        """Is it the only model of this name that has a key? Else the name does not say whose it is."""
        return not any(p != model["provider"] and self.has_key(p) for p in self.whole[2].get(model["id"], ()))

    # -- keys -------------------------------------------------------------------------------------------------

    def key(self, model: ModelInfo) -> str | None:
        """The API key, or None: auth.json, models.json, environment. May run the user's key command for up to 10 seconds, so call it in a thread."""
        name = model["provider"]
        p = self.providers.get(name, {})
        if stored := self.stored().get(name):
            return resolve(stored, f"The stored key of provider {name}")
        if p.get("apiKey"):
            return resolve(p["apiKey"], f"apiKey of provider {name} in models.json")
        return next((os.environ[v] for v in p.get("env", []) if os.environ.get(v)), None)

    def has_key(self, name: str) -> bool:
        p = self.providers[name]
        try:
            value = self.stored().get(name) or p.get("apiKey")
        except ProviderError:  # already in `problems`
            value = p.get("apiKey")
        if value:
            return value.startswith("!") or None not in expand(value)
        return any(os.environ.get(v) for v in p["env"])

    def variables(self) -> set[str]:
        """Names of the environment variables that hold model keys."""
        names: set[str] = set()
        for p in self.providers.values():
            names |= set(p.get("env") or [])
            heads = [p.get("headers") or {}, *(m.secret for m in p["models"].values())]
            for text in [p.get("apiKey"), *(v for h in heads for v in h.values())]:
                found = {a or b for a, b in re.findall(r"\$\{(\w+)\}|\$([A-Za-z_]\w*)", text or "")}
                # a command also needs HOME
                names |= (
                    {x for x in found if config.SECRET.search(x)} if (text or "").startswith("!") else found
                )
        return names

    def stored(self) -> dict[str, str]:
        """Provider → key as written in auth.json. Logins (OAuth) of pi are left alone; lane has no use for them."""
        keys = {
            k: v["key"]
            for k, v in read_auth(self.user_dir).items()
            if isinstance(v, dict) and v.get("type") == "api_key" and v.get("key")
        }
        if wrong := [k for k, v in keys.items() if not isinstance(v, str)]:
            raise ProviderError(
                f"The key of {' and '.join(wrong)} in {self.user_dir / 'auth.json'} is not a text. Store it again.",
                kind="auth",
            )
        return keys


# -- one request ----------------------------------------------------------------------------------------------


def ready(model: ModelInfo, key: str | None) -> ModelInfo:
    """The model for one request: headers and address filled in. Only for the functions that send it."""
    name, secret = model["provider"], getattr(model, "secret", {})
    if sorted(secret) != model.get("hiddenHeaders", []):
        raise ProviderError(
            f"The headers of {name} got lost: stream() needs the very object that Registry.find() returned."
        )
    head = dict(model.get("headers") or {})
    head |= {k: resolve(v, f"The header {k} of provider {name}") for k, v in secret.items()}
    if model.get("authHeader") and key and "authorization" not in {k.lower() for k in head}:
        head["Authorization"] = f"Bearer {key}"
    if not key and not AUTH_HEADERS & {k.lower() for k in head}:
        names = " or ".join(model.get("env") or [])
        place = f", or set {names}, {AFRESH}" if names else "."
        raise ProviderError(
            f"There is no API key for {name}. Store one with /login {name}{place} If the server needs none, set apiKey to any word in {file()}.",
            kind="auth",
        )
    url = model["baseUrl"]
    for variable in re.findall(r"\{([A-Z_]+)\}", url):  # Cloudflare has the account in the address
        if not os.environ.get(variable):
            raise ProviderError(
                f"Provider {name} needs the environment variable {variable}. Set it, {AFRESH}", kind="auth"
            )
        url = url.replace(f"{{{variable}}}", os.environ[variable])
    hidden = [v for k, v in head.items() if k in secret or k == "Authorization"]
    hidden += [x.partition("=")[2] for x in url.partition("?")[2].split("&")]
    # A provider may quote "Bearer abc" as "abc".
    return {
        **model,
        "headers": head,
        "baseUrl": url,
        "secrets": [key, *hidden, *(v.split()[-1] for v in hidden if v.strip())],
    }


def expand(value: str) -> list[str | None]:
    """The pieces of "text $NAME ${NAME} $$ $!", None for a variable that is not set."""

    def piece(m: re.Match[str]) -> str | None:
        if m[1]:
            return m[1]
        return os.environ.get(m[2] or m[3]) or None if m[2] or m[3] else m[0]

    return [
        piece(m) for m in re.finditer(r"\$([$!])|\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)|[^$]+|\$", value, re.A)
    ]


def resolve(value: str, what: str, limit: int = 10) -> str:
    """A key or header as pi writes it: literal, with $NAME, or "!command" whose output it is."""
    if value.startswith("!"):
        with subprocess.Popen(
            value[1:],
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            process_group=0,
        ) as p:
            try:
                out = p.communicate(timeout=limit)[0].decode("utf-8", "replace").strip()
                if p.returncode == 0 and out:
                    return out
                why = f"ended with code {p.returncode}" if p.returncode else "printed nothing"
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)  # the shell and whatever it started
                why = f"took longer than {limit:g} seconds"
        raise ProviderError(
            f"{what} comes from a command that {why}. Run the command by hand to see what is wrong.",
            kind="auth",
        )
    parts = expand(value)
    if None in parts:
        names = [
            n
            for pair in re.findall(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", value.replace("$$", ""), re.A)
            for n in pair
            if n
        ]
        missing = [n for n in dict.fromkeys(names) if not os.environ.get(n)]
        raise ProviderError(
            f"{what} needs the environment variable {' and '.join(missing)}. Set it, {AFRESH}", kind="auth"
        )
    return "".join(parts).strip()  # ty: ignore[no-matching-overload]


# -- files ----------------------------------------------------------------------------------------------------


def mistake(conf: object, fields: Mapping[str, type | tuple[type, ...]]) -> str | None:
    """What is wrong with the types of an entry, without quoting values: they may be secret."""
    if not isinstance(conf, dict):
        return "it must be an object"
    for k, kind in fields.items():
        if k in conf and (
            not isinstance(conf[k], kind) or kind == (int, float) and not 0 < conf[k] < math.inf
        ):
            return f'"{k}" has the wrong kind of value'
    if "compat" in conf and (
        wrong := mistake({k: v for k, v in conf["compat"].items() if v is not None}, COMPAT)
    ):
        return f"in compat, {wrong}"
    if not all(
        isinstance(x, dict) and x.get("provider") and x.get("model")
        for x in (conf.get("compat") or {}).get("allowedFallbackModels") or []
    ):
        return 'every entry of "allowedFallbackModels" must have a "provider" and a "model"'
    if not all(isinstance(v, str) for v in conf.get("headers", {}).values()):
        return "every header must be a text"
    if not all(v is None or isinstance(v, str) for v in conf.get("thinkingLevelMap", {}).values()):
        return 'every level in "thinkingLevelMap" must be a text or null'
    if not all(isinstance(v, dict) for v in conf.get("samplingParamsByThinkingLevel", {}).values()):
        return 'every level in "samplingParamsByThinkingLevel" must be an object'
    return None


def misplaced(entry: object) -> list[str]:
    if isinstance(entry, dict) and "apiKey" in entry:  # it must not end up in the model, which clients see
        return [": an apiKey of a single model is not used. Put it at the provider."]
    return []


def merge(old: Mapping[str, Any] | None, new: Mapping[str, Any] | None, deep: bool = True) -> dict[str, Any]:
    """New fields win; `deep`: the objects in them are merged field by field, too."""
    out = dict(old or {})
    for k, v in (new or {}).items():
        out[k] = {**out[k], **v} if deep and isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def all_day(rates: dict[str, Any]) -> dict[str, Any]:
    """Prices as pi has them: where they depend on the hour, that of the dear hours."""
    rates = dict(rates or {})
    try:
        factor = rates.pop("peak")["factor"]
        return {k: v * factor if k in FREE else v for k, v in rates.items()}
    except (KeyError, TypeError):  # there is no such hour; and what is no number is found later
        return rates


def kind(id: str) -> str:
    """An id without its version: "claude-opus" for anthropic/claude-opus-5.6 and ~anthropic/claude-opus-latest."""
    return re.sub(r"[-:]?v?\d[\w.]*|-latest|-preview", "", id.lower().rpartition("/")[2])


def like(model: Model, text: str) -> bool:
    return any(fnmatch.fnmatchcase(model[k].lower(), f"*{text}*") for k in ("id", "name"))


def read_auth(user_dir: Path) -> dict[str, Any]:
    path = Path(user_dir) / "auth.json"
    try:
        return config.read_json(path)
    except OSError as e:
        why = f"cannot be read ({e.strerror})"
    except ValueError:
        why = "is not valid JSON, or no object"
    raise ProviderError(
        f"{path} {why}, so stored keys cannot be used. Correct it, or delete it and store your keys again.",
        kind="auth",
    )


def no_provider(name: str, known: Iterable[str]) -> str:
    """What to say if `name` is not one of the known."""
    near = difflib.get_close_matches(name.lower(), known, 1)
    return f"there is no provider {name!r}" + (f"; did you mean {near[0]}?" if near else "")


def store_key(user_dir: Path, provider: str, key: str) -> None:
    """Keep an API key in auth.json, in pi's format."""
    if not key.strip():
        raise ProviderError("The key is empty. Nothing was stored.", kind="auth")
    literal = re.sub(r"^!", "$!", key.strip().replace("$", "$$"))
    _change_auth(user_dir, provider, {"type": "api_key", "key": literal})


def remove_key(user_dir: Path, provider: str) -> bool:
    """Forget a stored key. True if there was one."""
    had = provider in read_auth(user_dir)
    if had:
        _change_auth(user_dir, provider, None)
    return had


def _change_auth(user_dir: Path, provider: str, entry: dict[str, str] | None) -> None:
    read_auth(user_dir)  # says what is wrong with it
    config.rewrite(Path(user_dir) / "auth.json", lambda text: config.put(text, [provider], entry), 0o600)
