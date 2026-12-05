"""The tool-facing shape of an MCP server's tools.

One executor per published tool, because the model chooses a tool by reading its
schema: a single ``mcp`` dispatcher would hide every server's parameters behind a
generic ``arguments`` object, which is the difference between a tool an agent can
use and a tool it has to guess at.

The schema is read from the connection each time it is asked for rather than
captured at registration. A server may change a tool's description or its
parameters without changing its name, and a cached copy would then describe an
older server than the one being called.

A server's own instructions are carried on the first of its tools only. They
describe the server, not the tool, so repeating them on every tool would spend
the same words a dozen times in one prompt.
"""

from __future__ import annotations

from typing import Optional

from emrg.mcp.client import McpConnection
from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor


class McpToolExecutor(ToolExecutor):
    """One tool published by one MCP server, dispatched over that connection."""

    def __init__(
        self,
        connection: McpConnection,
        public_name: str,
        raw_name: str,
        carries_instructions: bool = False,
    ) -> None:
        self._connection = connection
        self._public_name = public_name
        self._raw_name = raw_name
        self._carries_instructions = carries_instructions

    @property
    def public_name(self) -> str:
        return self._public_name

    @property
    def connection(self) -> McpConnection:
        return self._connection

    @property
    def raw_name(self) -> str:
        return self._raw_name

    def definition(self) -> ToolDefinition:
        tool = self._connection.tools.get(self._raw_name)
        description = tool.description if tool is not None else ""
        parameters = (
            dict(tool.parameters) if tool is not None
            else {"type": "object", "properties": {}}
        )
        header = (
            f"{self._connection.name} (MCP server) — {self._raw_name}"
        )
        instructions = (
            self._connection.instructions
            if self._carries_instructions and self._connection.instructions
            else ""
        )
        parts = [header]
        if instructions:
            parts.append(f"Server instructions:\n{instructions}")
        if description:
            parts.append(description)
        # `intent` is this repo's own convention for a tool call's stated purpose
        # and the loop reads it; a server that already declares one keeps its own.
        # The published schema is copied, never mutated: it is the server's object
        # and the same dict answers the next call to `definition()`.
        properties = parameters.get("properties")
        if isinstance(properties, dict) and "intent" not in properties:
            properties = dict(properties)
            properties["intent"] = {
                "type": "string",
                "description": (
                    "The purpose of this call: why you are invoking it and what "
                    "you want to achieve. One human-readable sentence."
                ),
            }
            parameters = dict(parameters, properties=properties)
            required = list(parameters.get("required") or [])
            if "intent" not in required:
                required.append("intent")
            parameters["required"] = required
        return ToolDefinition(
            name=self._public_name,
            description="\n\n".join(part for part in parts if part),
            parameters=parameters,
        )

    async def execute(self, arguments: dict) -> ToolResult:
        # `intent` is this agent's convention, not the server's: a server whose
        # schema has no such field would reject it as an unknown argument.
        #
        # Nothing else is stripped. Trimming the call down to what this build
        # believes the schema declares would answer a wrong call as a successful
        # one — the server is the only party that knows its own arguments, so an
        # extra or missing one comes back as the server's own refusal.
        payload = dict(arguments)
        payload.pop("intent", None)
        result = await self._connection.call(self._raw_name, payload)
        return ToolResult(
            name=self._public_name,
            content=result.text,
            error=result.error,
        )


class McpServerTool(ToolExecutor):
    """A read-only listing of what the configured MCP servers carry.

    Registered once, and answered from the manager rather than from any one
    server: the question "which servers are there, and what do they publish" is
    about the set, and a per-server answer would leave the caller to join them.
    """

    NAME = "list_mcp_servers"

    def __init__(self, manager: "McpManagerProtocol") -> None:
        self._manager = manager

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.NAME,
            description=(
                "List the MCP servers this instance is configured with, whether "
                "each is connected, and the tools each publishes. Use it when a "
                "tool you expected is missing, or before guessing at a server's "
                "tool name."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "server": {
                        "type": "string",
                        "description": (
                            "Only report this server. Absent means every "
                            "configured server."
                        ),
                    },
                    "intent": {
                        "type": "string",
                        "description": "Why you are listing them, in one sentence.",
                    },
                },
                "required": ["intent"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        wanted = arguments.get("server")
        lines: list[str] = []
        found_any = False
        for row in self._manager.describe():
            if wanted and row["name"] != wanted:
                continue
            found_any = True
            state = row["state"]
            detail = f" — {row['error']}" if row["error"] else ""
            lines.append(f"## {row['name']} ({row['transport']}, {state}){detail}")
            if row["tools"]:
                for tool_name in row["tools"]:
                    lines.append(f"- {tool_name}")
            else:
                lines.append("- (no tools published)")
        if not found_any:
            configured = ", ".join(r["name"] for r in self._manager.describe()) or "none"
            return ToolResult(
                name=self.NAME,
                content=(
                    f"No MCP server matches {wanted!r}. Configured: {configured}. "
                    f"An MCP server is configured under [mcp] in "
                    f"~/.emrg/global/config.toml as a [[mcp.servers]] entry."
                ),
                error=True,
            )
        return ToolResult(name=self.NAME, content="\n".join(lines))


class _ResourceTool(ToolExecutor):
    """Shared shape of the three tools that read a server's resources.

    A resource is addressed by URI and an MCP resource URI means nothing outside
    the server that published it, so every one of these takes a server name and
    answers for that server alone. Naming none asks every connected server and
    labels each answer with the server it came from, because the alternative — a
    name-less read — would have to pick a server for the caller.
    """

    NAME = ""
    DESCRIPTION = ""
    #: Properties beyond ``server`` and ``intent``, in schema order.
    EXTRA: dict = {}
    #: Which of the schema's properties the caller must supply.
    REQUIRED: tuple[str, ...] = ()

    def __init__(self, manager: "McpManagerProtocol") -> None:
        self._manager = manager

    def definition(self) -> ToolDefinition:
        properties: dict = {
            "server": {
                "type": "string",
                "description": (
                    "The MCP server to ask. Absent asks every connected server."
                ),
            },
        }
        properties.update(self.EXTRA)
        properties["intent"] = {
            "type": "string",
            "description": "Why you are reading this, in one sentence.",
        }
        required = [name for name in self.REQUIRED if name in properties]
        required.append("intent")
        return ToolDefinition(
            name=self.NAME,
            description=self.DESCRIPTION,
            parameters={
                "type": "object",
                "properties": properties,
                "required": required,
            },
        )

    async def _ask(self, connection, arguments: dict) -> str:  # pragma: no cover
        raise NotImplementedError

    async def execute(self, arguments: dict) -> ToolResult:
        wanted = arguments.get("server")
        connections = self._manager.connections()
        if wanted:
            connections = [c for c in connections if c.name == wanted]
            if not connections:
                configured = ", ".join(
                    row["name"] for row in self._manager.describe()
                ) or "none"
                return ToolResult(
                    name=self.NAME,
                    content=(
                        f"No connected MCP server is named {wanted!r}. "
                        f"Configured: {configured}. `list_mcp_servers` reports "
                        f"which of them are connected."
                    ),
                    error=True,
                )
        elif "server" in self.REQUIRED:
            # The schema says this tool needs a server, and it is right to: a
            # resource URI means nothing outside the server that published it, so
            # a fan-out would answer the same URI from several servers at once.
            return ToolResult(
                name=self.NAME,
                content=(
                    "`server` is required: a resource URI is only meaningful on "
                    "the server that published it. `list_mcp_servers` names the "
                    "servers, and `list_mcp_resources` takes one too."
                ),
                error=True,
            )
        if not connections:
            return ToolResult(
                name=self.NAME,
                content=(
                    "No MCP server is connected. An MCP server is configured "
                    "under [mcp] in ~/.emrg/global/config.toml as a [[mcp.servers]] "
                    "entry; `list_mcp_servers` reports whether it connected."
                ),
                error=True,
            )
        parts: list[str] = []
        for connection in connections:
            text = await self._ask(connection, arguments)
            parts.append(
                text if len(connections) == 1
                else f"## {connection.name} (MCP server)\n{text}"
            )
        return ToolResult(name=self.NAME, content="\n\n".join(parts))


class ListMcpResourcesTool(_ResourceTool):
    """Every resource the servers publish, by URI."""

    NAME = "list_mcp_resources"
    DESCRIPTION = (
        "List the resources an MCP server publishes: readable items it names by "
        "URI, each with its name. Use it before reading one, since reading needs "
        "the exact URI."
    )
    EXTRA = {
        "cursor": {
            "type": "string",
            "description": "Continue from this cursor when the last page said there are more.",
        },
    }

    async def _ask(self, connection, arguments: dict) -> str:
        return await connection.list_resources(arguments.get("cursor"))


class ListMcpResourceTemplatesTool(_ResourceTool):
    """Every parameterised resource URI template the servers publish."""

    NAME = "list_mcp_resource_templates"
    DESCRIPTION = (
        "List the resource URI templates an MCP server publishes — the "
        "parameterised ones, whose placeholders are filled in to form a URI that "
        "`read_mcp_resource` accepts."
    )
    EXTRA = {
        "cursor": {
            "type": "string",
            "description": "Continue from this cursor when the last page said there are more.",
        },
    }

    async def _ask(self, connection, arguments: dict) -> str:
        return await connection.list_resource_templates(arguments.get("cursor"))


class ReadMcpResourceTool(_ResourceTool):
    """One resource, read by URI."""

    NAME = "read_mcp_resource"
    DESCRIPTION = (
        "Read one resource from an MCP server by its URI, as text, or as a path "
        "when it is binary. Get the URI from `list_mcp_resources` or fill in a "
        "template from `list_mcp_resource_templates`."
    )
    EXTRA = {
        "uri": {
            "type": "string",
            "description": "The resource's URI, exactly as the server published it.",
        },
    }
    REQUIRED = ("server", "uri")

    async def _ask(self, connection, arguments: dict) -> str:
        uri = arguments.get("uri")
        if not uri:
            return "No `uri` was given, so nothing was read."
        return await connection.read_resource(uri)


#: Every tool that describes the servers rather than being one of their tools.
#: Registered together, and only while at least one server is connected.
LISTING_TOOLS = (
    McpServerTool,
    ListMcpResourcesTool,
    ListMcpResourceTemplatesTool,
    ReadMcpResourceTool,
)


class _McpManagerProtocol:
    """The facts a listing tool needs from its manager."""

    def describe(self) -> list[dict]:  # pragma: no cover - structural only
        raise NotImplementedError

    def connections(self) -> list:  # pragma: no cover - structural only
        raise NotImplementedError


McpManagerProtocol = _McpManagerProtocol
