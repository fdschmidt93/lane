"""A made-up issue tracker as an MCP server, to look at in the interface."""

from mcp.server.mcpserver import Context, MCPServer

s = MCPServer("tracker", log_level=None)


@s.tool()
async def link_github(ctx: Context) -> str:
    "Link the user's GitHub account."
    r = await ctx.elicit_url(
        "Link your GitHub account to see its pull requests",
        "https://github.com/login/oauth/authorize?client_id=Iv1.0123456789abcdef&scope=repo%20read%3Aorg&state=0f9c2d7e55aa41c8b2b7&redirect_uri=https%3A%2F%2Ftracker.example%2Fgithub%2Fcallback",
        "g1",
    )
    return r.action


@s.prompt()
def triage(project: str, since: str = "last week") -> str:
    """Sort the new issues of a project"""
    return f"Look at the issues of {project} opened since {since}. Group them by cause and name the three that matter most."


@s.prompt()
def standup() -> str:
    """What changed since yesterday"""
    return "Summarize what changed since yesterday."


s.run()
