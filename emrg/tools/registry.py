"""Tool registry — holds all registered tools and serializes them
for the OpenAI function-calling API format.

Tools are registered at startup and read-only during execution,
so the registry is safe for concurrent access without locks.
"""

from __future__ import annotations

from typing import Optional

from emrg.server.tool_schedule import BATCH_NUM_PARAM, BATCH_NUM_SCHEMA
from emrg.tools.base import ToolExecutor


def with_batch_num(parameters: dict | None) -> dict:
    """The tool's own schema plus the scheduling parameter every tool carries.

    One injection point, so a tool's ``definition()`` states only the arguments
    its work needs and no tool can forget the parameter. The tool's own schema
    is not mutated — the copy returned here is what the request carries.
    """
    params = dict(parameters or {})
    params.setdefault("type", "object")
    properties = dict(params.get("properties") or {})
    properties[BATCH_NUM_PARAM] = dict(BATCH_NUM_SCHEMA)
    params["properties"] = properties
    return params


class ToolRegistry:
    """Registry of all available tools. Read-only after init."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolExecutor] = {}

    def register(self, executor: ToolExecutor) -> None:
        """Register a tool executor. Must be called before server starts."""
        name = executor.definition().name
        self._tools[name] = executor

    def unregister(self, name: str) -> None:
        """Remove a tool by name, if it is there.

        The registry is read-only for the tools this build ships, but an MCP
        server publishes a tool list that can change while the daemon runs, so a
        name that no longer exists on the server has to leave the catalogue. An
        absent name is not a fault: a teardown retires names it is not sure of,
        and a refusal there would turn a double close into a crash.
        """
        self._tools.pop(name, None)

    def get(self, name: str) -> Optional[ToolExecutor]:
        """Look up a tool by name. Returns None if not found."""
        return self._tools.get(name)

    def to_openai_tools(self, names: list[str] | None = None) -> list[dict]:
        """Serialize registered tools to OpenAI function-calling format.

        :param names: the only tool names to serialize, in registry order.
            ``None`` (the default) serializes the whole registry, which is what
            a caller that is not narrowing a turn's set wants. A name this
            registry does not hold is simply not there — the list narrows, it
            does not create (issue #2465).

        Returns a list of dicts suitable for the `tools` field
        of a chat completions API request:
            [{"type": "function", "function": {"name": ..., "description": ..., "parameters": ...}}]
        """
        allowed = None if names is None else set(names)
        result: list[dict] = []
        for tool in self._tools.values():
            d = tool.definition()
            if allowed is not None and d.name not in allowed:
                continue
            result.append({
                "type": "function",
                "function": {
                    "name": d.name,
                    "description": d.description,
                    "parameters": with_batch_num(d.parameters),
                },
            })
        return result

    @property
    def names(self) -> list[str]:
        """List all registered tool names."""
        return sorted(self._tools.keys())
