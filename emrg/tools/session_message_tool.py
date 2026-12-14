"""SendToSessionTool — deliver a message into another session of this machine.

Host request, 2026-12-14: "support conversation between sessions — in session A,
tell EMRG to send session B a message", and, across machines, "ssh to machine B
and send session C a message there".

The daemon already runs a whole turn with no client attached (the upgrade session
does, and a scheduled task does), so a delivered message is that ability pointed
at a session the sender names rather than at one the daemon owns. What this tool
adds is only the entry the model can reach: the session id, the text, and how long
to wait for the answer.

**Not `subagent`.** A subagent is a fresh child session the parent pays for and
throws away; this one addresses a conversation that already exists, with its own
history, its own model choice and its own tools. A caller that wants a new
throwaway session should still use `subagent`.

**The answer is optional on purpose.** With `wait_s` left at 0 the call returns as
soon as the target has accepted the message, which is what "send a message" means
and costs the sender one round. A caller that wants a reply names a budget, and
the target's final answer comes back — the same blocking shape `subagent` has.

**Across machines** this tool deliberately does nothing special: the same delivery
is `emrg send --session <id> "<text>"`, a command that talks to the daemon on the
machine it runs on. So a cross-machine message is `ssh <host> emrg send …`, run
through the `bash` tool — one mechanism, not two that could drift.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor

#: The runner the daemon supplies: ``await runner(session_id=…, message=…,
#: wait_s=…, intent=…)`` answering ``{"text": …}`` or ``{"error": …}``.
Runner = Callable[..., Awaitable[dict]]


class SendToSessionTool(ToolExecutor):
    """Deliver one message into one existing session, and optionally wait."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="send_to_session",
            description=(
                "Deliver a message into another EMRG session on this machine, so "
                "that session runs a turn of its own and answers in its own "
                "conversation. Use it when the host asks you to tell, ask or "
                "hand something to another conversation — 'send session B this', "
                "'ask the task session whether it is done'. The target keeps its "
                "own history, model and tools; it is NOT a fresh child session "
                "(that is `subagent`). With `wait_s` at 0 the call returns once "
                "the message is accepted, which is what sending means; name a "
                "budget to get the target's final answer back. Session ids are in "
                "`~/.emrg/global/sessions_index.json` (id → directory; the title "
                "is in that directory's meta.json). For another machine, run "
                "`ssh <host> emrg send --session <id> \"<text>\"` with the bash "
                "tool — same delivery, one hop away."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": (
                            "The target session's id, as listed in "
                            "`~/.emrg/global/sessions_index.json`. Its directory "
                            "comes from that index, so it may live under any project."
                        ),
                    },
                    "message": {
                        "type": "string",
                        "description": (
                            "The whole message. The target sees it as one user "
                            "turn, prefixed with a line naming this session, and "
                            "knows nothing else about this conversation — say "
                            "what you want and what to do with the answer."
                        ),
                    },
                    "wait_s": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Whole seconds to wait for the target's final answer "
                            "before returning without it (0, the default, returns "
                            "as soon as the message is accepted). The target's "
                            "turn keeps running either way, and its answer stays "
                            "in its own conversation."
                        ),
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this message is sent.",
                    },
                },
                "required": ["session_id", "message"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        session_id = arguments.get("session_id")
        message = arguments.get("message")
        if not isinstance(session_id, str) or not session_id.strip():
            return ToolResult(
                name="send_to_session", error=True,
                content="send_to_session: `session_id` is required — the target "
                        "session's id, as listed in "
                        "`~/.emrg/global/sessions_index.json`.",
            )
        if not isinstance(message, str) or not message.strip():
            return ToolResult(
                name="send_to_session", error=True,
                content="send_to_session: `message` is required, and an empty one "
                        "would run a turn with nothing to answer.",
            )
        wait_s = arguments.get("wait_s", 0)
        if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s < 0:
            return ToolResult(
                name="send_to_session", error=True,
                content=f"send_to_session: `wait_s` must be a whole number of "
                        f"seconds, 0 or more; got {wait_s!r}.",
            )
        outcome = await self._runner(
            session_id=session_id.strip(),
            message=message,
            wait_s=wait_s,
            intent=str(arguments.get("intent", "") or ""),
        )
        if "error" in outcome:
            return ToolResult(
                name="send_to_session", error=True, content=outcome["error"],
            )
        return ToolResult(name="send_to_session", content=outcome.get("text", ""))
