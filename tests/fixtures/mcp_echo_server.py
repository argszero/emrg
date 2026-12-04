"""A minimal MCP server the client tests spawn over stdio.

Kept to the protocol's own surface so the test measures this repo's client
rather than a library's convenience layer: the server declares instructions,
three tools, one resource, one resource template, and two tools that exist to
change the surface while the client is connected — ``boom`` fails on purpose, so
the error path meets a real wire response, and ``grow`` publishes a new tool and
says so, which is the only way to test that a client hears
``notifications/tools/list_changed`` rather than only being told it would.
"""

from __future__ import annotations

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolListChangedNotification

server = MCPServer(
    "echo",
    instructions="Test server. Its tools echo what they are given.",
)


@server.tool()
async def echo(text: str) -> str:
    """Return the text unchanged."""
    return text


@server.tool()
async def add(a: int, b: int) -> str:
    """Add two integers."""
    return str(a + b)


@server.tool()
async def boom() -> str:
    """Always fails, so the client's error path meets a real response."""
    raise RuntimeError("this tool always fails")


@server.tool()
async def grow(name: str, ctx: Context) -> str:
    """Publish a new tool called ``name``, then announce the change."""
    def grown() -> str:
        """A tool that did not exist when the client connected."""
        return f"{name} exists now"

    server.add_tool(grown, name=name)
    # The broadcast, not `ctx.notify_tools_changed()`: that one publishes on the
    # `subscriptions/listen` stream, which only exists at protocol 2026-07-28.
    # The version this handshake negotiates is 2025-11-25, where a server
    # announces a changed tool list as a plain `notifications/tools/list_changed`
    # — so that is the frame a client on this version has to hear.
    await ctx.session.send_notification(ToolListChangedNotification())
    return f"added {name}"


@server.resource("test://greeting", name="greeting", mime_type="text/plain")
async def greeting() -> str:
    """A static resource, so listing and reading have something to answer."""
    return "hello from the fixture server"


@server.resource("test://item/{name}", name="item", mime_type="text/plain")
async def item(name: str) -> str:
    """A template resource: its URI carries a placeholder."""
    return f"item {name}"


if __name__ == "__main__":
    server.run("stdio")
