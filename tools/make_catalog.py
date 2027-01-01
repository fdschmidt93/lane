"""Make src/lane/providers/catalog.json.gz from pi's model catalog (github.com/earendil-works/pi, MIT).

    python tools/make_catalog.py <pi>/packages/ai <folder with zai.json, deepseek.json, …>

The first folder is pi's source, read as text for provider names and key variables. The second holds the generated
model data, which is not in pi's repository but in its npm package: dist/providers/data. Nothing of pi is executed.
"""

import gzip
import json
import re
import sys
from pathlib import Path
from typing import Any

APIS = ("openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai")
DROP = ("type", "provider", "inputLimits", "promptCache", "lab", "enabled", "providers", "discount", "free")
SKIP = {
    "github-copilot": "needs GitHub's login and headers that pose as another editor",
    "cloudflare-ai-gateway": "takes its key in a header of its own",
}
GLM = "https://api.z.ai/api/paas/v4"  # docs.z.ai: the general, pay-as-you-go endpoint
PLAN = "GLM Coding Plan: its terms name the tools it may be used with. Without such a tool, use provider zai-api."
# api-docs.deepseek.com/quick_start/pricing: twice the price at these times (UTC). pi lists the peak price.
PEAK = {"factor": 2, "days": [0, 1, 2, 3, 4], "utc": [["01:00", "04:00"], ["06:00", "10:00"]]}


def variables(source: Path) -> dict[str, list[str]]:
    """Provider → names of its key variables, from env-api-keys.ts."""
    text = (source / "src/env-api-keys.ts").read_text()
    rows = re.findall(r'^\t\t"?([\w-]+)"?: ("[A-Z0-9_]+"|\[[^\]]+\]),', text, re.M)
    # pi also reads ANTHROPIC_OAUTH_TOKEN, which belongs to a subscription login; lane takes API keys only.
    return {
        "anthropic": ["ANTHROPIC_API_KEY"],
        **{name: re.findall(r"[A-Z0-9_]{3,}", value) for name, value in rows},
    }


def convert(source: Path, data: Path) -> dict[str, dict[str, Any]]:
    env = variables(source)
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(data.glob("*.json")):
        name = path.stem
        if name.startswith(".") or name in SKIP:
            continue
        models = [
            {k: v for k, v in m.items() if k not in DROP}
            for api, group in json.loads(path.read_text()).items()
            if api in APIS
            for m in group.values()
            if m.get("type", "chat") == "chat" and m["baseUrl"]
        ]
        if not models:
            continue
        title = re.search(
            rf'id: "{name}",\s*name: "([^"]+)"', (source / f"src/providers/{name}.ts").read_text()
        )
        out[name] = {"name": title[1], "env": env[name], "models": sorted(models, key=lambda m: m["id"])}

    for m in out["deepseek"]["models"]:
        m["cost"] = {**{k: round(v / PEAK["factor"], 9) for k, v in m["cost"].items()}, "peak": PEAK}
    for m in out["google"]["models"]:
        if (
            m["id"] == "gemini-2.5-pro"
        ):  # ai.google.dev/gemini-api/docs/thinking: its thinking cannot be turned off
            m["thinkingLevelMap"] = {**(m.get("thinkingLevelMap") or {}), "off": None}
    plan = out["zai"]  # as in pi, or a models.json for pi would mean something else here
    out["zai-api"] = {
        **plan,
        "name": "Z.AI pay as you go",
        "models": [{**m, "baseUrl": GLM} for m in plan["models"]],
    }
    plan["note"] = out["zai-coding-cn"]["note"] = PLAN
    for name in (
        "zai-api",
        "zai-coding-cn",
    ):  # a higher rank loses when several providers have the same model
        out[name]["models"] = [{**m, "rank": 1} for m in out[name]["models"]]
    return out


def main() -> None:
    source, data = map(Path, sys.argv[1:])
    providers = convert(source, data)
    version = json.loads((source / "package.json").read_text())["version"]
    text = json.dumps(
        {"source": f"pi-ai {version}, MIT", "providers": providers}, separators=(",", ":"), sort_keys=True
    )
    target = Path(__file__).parent.parent / "src/lane/providers/catalog.json.gz"
    target.write_bytes(gzip.compress(text.encode(), 9, mtime=0))
    print(
        f"{target}: {len(providers)} providers, {sum(len(p['models']) for p in providers.values())} models, {target.stat().st_size} bytes"
    )


if __name__ == "__main__":
    main()
