"""MCP support: the protocol client, and the bridge into this agent's tools.

The package reads as four parts, each holding one subject:

* :mod:`emrg.mcp.config` — the ``[mcp]`` section of ``~/.emrg/config.toml``.
* :mod:`emrg.mcp.naming` — the public name a tool is offered under.
* :mod:`emrg.mcp.client` — one server: connect, sync, call, reconnect, close.
* :mod:`emrg.mcp.manager` — every server, as one catalogue the daemon offers.
"""

from __future__ import annotations

from emrg.mcp.client import McpConnection, McpResult, McpTool
from emrg.mcp.config import McpConfig, McpServerConfig, load_mcp_config
from emrg.mcp.manager import SERVER_TOOL_NAME, McpManager
from emrg.mcp.naming import public_tool_name

__all__ = [
    "McpConfig",
    "McpConnection",
    "McpManager",
    "McpResult",
    "McpServerConfig",
    "McpTool",
    "SERVER_TOOL_NAME",
    "load_mcp_config",
    "public_tool_name",
]
