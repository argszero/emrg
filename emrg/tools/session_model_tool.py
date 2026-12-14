"""SessionModelTool — pick the model one conversation runs on.

Host request, 2026-12-14: a conversation may name its own model, and may be given
back to the global one. The daemon owns the state (`Session.set_model`, persisted
in that session's ``meta.json``) and the resolution
(`EmrgServer._resolve_choice`); this tool is only the door the model can reach, so
that "这个会话用 X 模型" and "改回全局模型" are things a host can say in a
conversation rather than only commands a client implements.

Which conversation: ``session_id`` names one, and leaving it out means the one
this turn is running in — injected by the daemon as ``_this_session_id``, because
a model that had to name its own session would sometimes name a neighbour's.

``model: ""`` is the second half of the request, not an omission: it hands the
conversation back to the global model. Spelled as an empty string rather than a
word like "global", so a profile that happens to contain a model by that name
cannot be mistaken for the revert.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor

#: The runner the daemon supplies: ``await runner(this_session_id=…, this_cwd=…,
#: session_id=…, model=…)`` answering ``{"text": …}`` or ``{"error": …}``.
Runner = Callable[..., Awaitable[dict]]


class SessionModelTool(ToolExecutor):
    """Set, or clear, the model choice of one conversation."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="session_model",
            description=(
                "Choose which model a conversation runs on, or give it back to the "
                "global model. Use it when the host says a conversation should use "
                "a particular model, or should stop using one. It applies to the "
                "conversation it is named in unless `session_id` names another; the "
                "choice is stored with that session and survives a daemon restart, "
                "and it changes only that conversation — the global model every "
                "other session follows is untouched. Pass an empty `model` to "
                "revert. The names are the ones `/model` lists: the profile's "
                "default model or an entry from `[[llm.models]]`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": (
                            "The model name to use for this conversation, or an "
                            "empty string to follow the global model again."
                        ),
                    },
                    "session_id": {
                        "type": "string",
                        "description": (
                            "The conversation to change. Omit it to change the one "
                            "this turn is running in."
                        ),
                    },
                },
                "required": ["model"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        model = arguments.get("model")
        if not isinstance(model, str):
            return ToolResult(
                name="session_model", error=True,
                content="session_model: `model` is required — a name, or an empty "
                        "string to follow the global model again.",
            )
        session_id = arguments.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            return ToolResult(
                name="session_model", error=True,
                content="session_model: `session_id` must be a string when given.",
            )
        outcome = await self._runner(
            this_session_id=str(arguments.get("_this_session_id", "") or ""),
            this_cwd=str(arguments.get("_this_cwd", "") or ""),
            session_id=(session_id or "").strip(),
            model=model,
        )
        if "error" in outcome:
            return ToolResult(name="session_model", error=True, content=outcome["error"])
        return ToolResult(name="session_model", content=outcome.get("text", ""))
