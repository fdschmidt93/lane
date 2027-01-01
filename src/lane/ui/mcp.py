"""The screen /mcp, made of the list of /settings: the servers, and with Enter one of them with its tools and what can be done. A plugin like defaults.py."""

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.screen import ModalScreen

from lane.core.wire import Request
from lane.ui import choices
from lane.ui.agents import plain
from lane.ui.api import app, command, dock, link, on
from lane.ui.app import Prompt
from lane.ui.defaults import first
from lane.ui.settings import Row, Rows

Server = dict[str, Any]  # a server as the "mcp" request lists it
EXPOSURES = [
    ("codemode", "codemode   agents call the tools in Python"),
    ("hidden", "hidden     agents do not get the tools"),
]
begun: set[str] = set()  # the servers that you sign in to from here
NEED = "needs-auth", "needs-permission", "failed"  # the states in which a server waits for you


def short(path: str) -> str:
    """A file as you would write it here."""
    here = path and Path(path).is_relative_to(app.root)
    return str(Path(path).relative_to(app.root)) if here else choices.short(path)


class Servers(Rows):
    """All servers, or the one that is open."""

    def __init__(self) -> None:
        super().__init__()
        self.servers: list[Server] = []
        self.errors: list[str] = []
        self.project = False
        self.open: str | None = None  # name of a server
        self.doing, self.asked = 0, False  # how many requests run; did a question of one close the screen?

    def on_mount(self) -> None:
        super().on_mount()
        self.set_interval(
            0.5, lambda: self.do or app.call(self.load, what="mcp")
        )  # what connects changes by itself

    async def load(self) -> None:
        try:
            got = await app.ask("mcp", what="list")
            self.servers, self.errors, self.project = got["servers"], got["errors"], got["project"]
        except RuntimeError as e:  # told here, not twice a second
            self.servers, self.errors = [], [str(e)]
        self.fill()

    def fill(self) -> None:
        x = next((x for x in self.servers if x["name"] == self.open), None)
        if x:
            self.rows, self.head = (
                self.one(x),
                Text.assemble((f"MCP server {x['name']}", "bold"), f"  {x['status'].split(':')[0]}"),
            )
            self.keys = ("enter", "do it"), ("esc", "back")
        else:
            if self.open:  # it was taken out of the file
                self.open, self.words, self.query_one("#words").value = None, "", ""  # ty: ignore[missing-attribute]
            self.rows, self.head = (
                self.all(),
                Text.assemble(
                    ("MCP servers", "bold"),
                    ("  add one in a shell: lane mcp add" if self.servers else "", "dim"),
                ),
            )
            self.keys = Rows.keys
        file = short(f"{app.settings.get('userDir')}/mcp.json")
        self.none = f"None yet. In a shell: lane mcp add NAME -- COMMAND, or --url URL; lane mcp --help says more\nThose of this project are in .mcp.json or .lane/mcp.json, yours in {file}"
        self.draw()

    def all(self) -> list[Row]:
        need, others, wrong = [], [], self.told("need attention", "\n".join(self.errors))
        for x in sorted(self.servers, key=lambda x: (x["state"] == "disabled", x["name"])):
            about = (x["error"] or x["description"]).split("\n")[0], " ".join(x["transport"].split())
            unusual = (
                x["exposure"] != "codemode" and x["exposure"],
                x["scope"] != "global" and x["scope"],
                x["override"] and "project override",
            )
            (need if x["state"] in NEED else others).append(
                {
                    "id": x["name"],
                    "name": x["name"],
                    "value": x["status"],
                    "note": " · ".join(filter(None, unusual)),
                    "wrong": x["state"] in NEED,
                    "dim": x["state"] == "disabled",
                    "help": "\n".join(filter(None, about)),
                }
            )
        return (
            [{**r, "group": "need attention"} for r in need]
            + wrong
            + [{**r, "group": "others" if need or wrong else None} for r in others]
        )

    def one(self, x: Server) -> list[Row]:
        """What can be done, what went wrong, where it is, and its tools."""
        state, rows = x["state"], []
        saved = (
            "for this run"
            if x["scope"] in ("session", "editor")
            else f"in {short(x['override'] or x['source'])}"
        )
        here = self.project and x["scope"] == "global" and not x["override"]

        def can(name: str, value: str, what: str, **more: bool) -> None:
            rows.append(
                {
                    "id": name.replace("Enable", "Disable"),
                    "group": "what you can do",
                    "name": name,
                    "value": value,
                    "do": {"what": what, **more},
                }
            )

        if state == "needs-auth":
            can("Sign in", f"with /login {x['provider']}" if x["provider"] else "opens the browser", "login")
        if state == "needs-permission":
            can("Connect", "the project brought it, so lane asks you first", "reconnect")
        elif state not in ("disabled", "connecting"):
            can("Connect" if state == "off" else "Reconnect", "", "reconnect")
        if state == "connected" and x["signed"]:
            can("Sign out", "forgets the sign-in", "logout")
        if x["enabled"]:
            can("Exposure", x["exposure"], "exposure")
        what = "Disable" if x["enabled"] else "Enable"
        can(what, saved, what.lower())
        if here:
            can(f"{what} in this project", "in .lane/mcp.json", what.lower(), project=True)
        rows += self.told("what went wrong", x["error"] or "")
        for name, value in (
            ("Address" if "://" in x["transport"].split(" ")[0] else "Command", x["transport"]),
            ("Defined in", short(x["source"])),
            ("Changed in", short(x["override"])),
            ("Description", x["description"]),
        ):
            if value:
                rows.append(
                    {
                        "id": name,
                        "group": "connection",
                        "name": name,
                        "value": value,
                        "help": " ".join(value.split()),
                    }
                )
        for t in x["tools"]:
            rows.append(
                {
                    "id": f"tool {t['name']}",
                    "group": "tools",
                    "name": t["name"],
                    "value": t["description"].strip().split("\n")[0],
                    "help": " ".join(t["description"].split()),
                    "note": t["exposure"] if t["exposure"] != x["exposure"] else "",
                }
            )
        return rows

    def told(self, group: str, text: str) -> list[Row]:
        """All of a text, as rows."""
        lines = [
            y
            for x in text.splitlines()
            if x.strip()
            for y in Text(x).wrap(app.console, min(100, self.size.width) - 5)
        ]
        return [
            {"id": f"{group} {i}", "group": group, "name": line.plain.rstrip()}
            for i, line in enumerate(lines)
        ]

    def go(self, name: str | None, at: str | None = None) -> None:
        """Open a server, or with None go back to all."""
        self.open = name
        self.fill()
        self.narrow("", at)

    def action_back(self) -> None:
        self.go(None, self.open) if self.open and not self.do else super().action_back()

    async def enter(self, row: Row) -> None:
        x, do = next((x for x in self.servers if x["name"] == (self.open or row["id"])), None), row.get("do")
        if do:
            self.narrow("", row["id"])
        if x and not self.open:
            self.go(x["name"])
        elif do and (a := waiting(do["what"], x["name"])):  # you are asked already
            self.dismiss()
            if a.get("sign"):
                copy(a)
            elif a["session"] != app.current:
                await app.show_session(a["session"])
        elif do and do["what"] == "exposure":
            self.choose(
                EXPOSURES,
                lambda value: self.act(exposure=value, **do),
                at="hidden" if x["exposure"] == "hidden" else "codemode",
            )
        elif do and do["what"] == "login" and x["provider"]:
            self.dismiss()
            app.run_command(f"/login {x['provider']}")
        elif do:
            await self.act(**do)

    async def act(self, **do: Any) -> None:
        """Do it and show how the server is then. If you have left the screen, you are told; if a question closed it, it comes back."""
        name = self.open
        self.doing += 1
        try:
            said = await run(name=name, **do)
        except RuntimeError as e:
            if app.screen is self:
                await self.load()
            if app.screen is not self or not any(
                x["error"] and x["error"] in str(e) for x in self.servers
            ):  # else it stands there
                raise
            return
        finally:
            self.doing -= 1
            if self.asked and not isinstance(app.screen, ModalScreen) and not app.base.query_one(Prompt).text:
                again = Servers()
                again.open = name
                app.push_screen(again)
        if app.screen is self:
            await self.load()
        else:
            app.notify(said)


async def run(what: str, name: str | None, **more: str | bool) -> str:
    if what == "login":
        begun.update([name] if name else [x["name"] for x in app.unsigned])
    try:
        return (await app.ask("mcp", session=app.current, what=what, name=name, **more))["result"]
    finally:
        begun.clear()


def signing(name: str | None = None) -> list[Request]:
    """The open sign-ins, or that of one server."""
    return [
        a
        for a in app.asking.values()
        if a.get("sign") and not a["sign"].get("page") and name in (None, a["sign"]["server"])
    ]


def waiting(what: str, name: str) -> Request | None:
    """The question that is open already for what you want to do with a server: its sign-in, or whether it may be connected."""
    if what == "login":
        return next(iter(signing(name)), None)
    return next((a for a in app.asking.values() if what == "reconnect" and a.get("server") == name), None)


def copy(a: Request) -> None:
    app.copy_to_clipboard(a["sign"]["url"])
    a["copied"] = True
    app.draw_panels()


def address(url: str) -> list[Text]:
    """All of it, in lines."""
    wide = max(20, app.size.width - 10)
    return [Text(f"    {url[i : i + wide]}", "dim") for i in range(0, len(url), wide)]


def field() -> list[Text]:
    """Where the address goes that a sign-in ends at; pasted elsewhere, it is recognized, too."""
    return [
        Text("    address it ends at: ").append("▏", "green").append("paste it here", "dim"),
        Text("    That page may not load; its address is enough.", "dim"),
    ]


def pasted(a: Request, text: str) -> None:
    if not app.signed(text):
        app.notify(
            f"this is not the address that the sign-in ends at; that begins with {a['sign']['back']}",
            severity="warning",
        )


def open_page(a: Request) -> None:
    app.copy_to_clipboard(a["sign"]["url"])
    app.reply(a, "open")
    app.notify("the address is copied" + "; open it in your browser" * ("SSH_CONNECTION" in os.environ))


def page(a: Request) -> list[dict[str, Any]]:
    """A page that a server asks you to open: where it leads, why, and the whole address before you agree."""
    x = a["sign"]
    keys = {
        "ctrl+x": ("copy the address", lambda: app.copy_to_clipboard(x["url"], "copied")),
        "delete": ("decline", lambda: app.reply(a, "decline")),
    }
    text = (
        Text()
        .append("? ", "yellow")
        .append("MCP ", "dim")
        .append(x["server"])
        .append("  asks you to open ", "dim")
        .append(x["page"])
    )
    if not x["page"].isascii() or "xn--" in x["page"]:
        text.append(" (unusual letters: is it the right place?)", "yellow")
    text.append(
        f": {' '.join(plain(x['why']).split())}"
        + (f" (for {first(' or '.join(who), 40)})" if (who := app.whose(a)) else ""),
        "dim",
    )
    return [
        {"id": f"page {a['id']} {i}", "text": t, "do": lambda: open_page(a), "keys": keys, "first": not i}
        for i, t in enumerate([text, *address(x["url"])])
    ]


@dock("mcp")
def unsigned() -> tuple[Text, list[dict[str, Any]]] | None:
    """The MCP servers that wait for a sign-in or ask you to open a page, and what to do for a sign-in that you have begun."""
    wait = signing()
    pages = [r for a in app.asking.values() if a.get("sign", {}).get("page") for r in page(a)]
    rows: list[dict[str, Any]] = [*pages]
    for a in wait:
        x = a["sign"]
        text = Text().append("◌ ", "yellow").append("MCP ", "dim").append(x["server"]).append("  ")
        if x["opened"] and not a.get("copied"):
            text.append("sign in in your browser", "dim")
        else:
            text.append("address copied: " if a.get("copied") else "", "green").append(
                "open it" if a.get("copied") else "open the sign-in page", f"underline link {x['url']}"
            )
            text.append(" in your browser, then paste the address it ends at", "dim")
        rows += [
            {
                "id": f"mcp {x['server']}" + f" {i}" * bool(i),
                "text": t,
                "first": not i,
                "paste": lambda text, a=a: pasted(a, text),
                "keys": {
                    "ctrl+x": ("copy the address", lambda a=a: copy(a)),
                    "delete": ("cancel", lambda a=a: app.reply(a, "cancel")),
                },
            }
            for i, t in enumerate([text, *address(x["url"]), *field()])
        ]
    for x in app.unsigned:
        if not signing(x["name"]):
            rows.append(
                {
                    "id": f"mcp {x['name']}",
                    "text": Text()
                    .append("? ", "yellow")
                    .append("MCP ", "dim")
                    .append(x["name"])
                    .append("  needs sign-in", "dim"),
                    "do": x["login"],
                    "stay": not x["provider"],
                    "needs": "sign-in",
                }
            )
    if not rows:
        return None
    if len(rows) == 1 or wait or pages:
        line = rows[0]["text"].copy() if wait or pages else link(rows[0]["text"], rows[0]["do"])
    else:
        line = (
            Text()
            .append("? ", "yellow")
            .append("MCP ", "dim")
            .append(", ".join(x["name"] for x in app.unsigned))
            .append("  need sign-in", "dim")
        )
    line.no_wrap, line.overflow = True, "ellipsis"
    return line, rows


@on("ask")
def asked(m: Request) -> None:
    """What lane asks because of something you did here, such as to sign in, stands in the conversation."""
    if (
        m.get("sign")
        and not m["sign"].get("page")
        and m["sign"]["server"] in begun
        and ("SSH_CONNECTION" in os.environ or not m["sign"]["opened"])
    ):
        copy(m)
    if (
        isinstance(app.screen, Servers)
        and app.screen.doing
        and m.get("session") in (None, app.current)
        and not m.get("free")
    ):
        app.screen.asked = True
        app.screen.dismiss()


def following(before: Sequence[str]) -> dict[str, str]:
    return (
        {}
        if before
        else {
            "login": "sign in",
            "logout": "forget the sign-in",
            "reconnect": "connect again",
            "enable": "turn it on",
            "disable": "turn it off",
        }
    )


@command(
    "mcp",
    "see MCP servers, sign in, turn them on and off; `lane mcp add` in a shell adds one",
    words=following,
)
async def mcp(args: str) -> None:
    what, _, name = args.partition(" ")
    if what == "login" and (a := next(iter(signing(name.strip() or None)), None)):  # it waits already
        copy(a)
    elif what and what != "list":
        app.notify(await run(what, name.strip()))
    elif not isinstance(app.screen, ModalScreen):
        app.push_screen(Servers())
