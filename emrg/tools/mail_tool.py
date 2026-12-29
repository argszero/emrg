"""The session mailbox tools: send_message, touch_session, recall_message.

A session has an address — ``base64({"user_id","mid","aid","sid"})@emrg``. Sending writes
one line into the target's inbox and does not wake anybody; waking marks every letter and
starts a turn on the oldest when the target is idle. Until the target reads a letter the
sender can recall it by the ``request_id`` that ``send_message`` answers with.

**Not `subagent`.** A subagent is a fresh child session the parent pays for and throws
away; these address a conversation that already exists, with its own history, model and
tools.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor

#: The runner the daemon supplies. It receives the tool's arguments plus the calling
#: turn's ``_this_session_id``/``_this_cwd`` (injected by the daemon, like
#: ``session_model``'s) and answers ``{"text": ...}`` or ``{"error": ...}``.
Runner = Callable[..., Awaitable[dict]]


class _MailTool(ToolExecutor):
    """Shared execution path: the runner owns every fact about addresses."""

    #: The tool's name (the runner's refusal prefix).
    _name = ""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def _refuse(self, message: str) -> ToolResult:
        return ToolResult(name=self._name, error=True, content=f"{self._name}: {message}")

    async def _run(self, arguments: dict, **kwargs) -> ToolResult:
        if not self._runner:
            return self._refuse("this build has no session mailbox runner")
        outcome = await self._runner(
            intent=str(arguments.get("intent", "") or ""),
            this_session_id=str(arguments.get("_this_session_id", "") or ""),
            this_cwd=str(arguments.get("_this_cwd", "") or ""),
            **kwargs,
        )
        if "error" in outcome:
            return self._refuse(str(outcome["error"]))
        return ToolResult(name=self._name, content=outcome.get("text", ""))


class SendMessageTool(_MailTool):
    """``send_message`` — one letter into another session's inbox; no wake."""

    _name = "send_message"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="send_message",
            description=(
                "Write one message into another EMRG session's inbox. It does NOT wake "
                "the target: the letter stays unread until that session is woken "
                "(touch_session, a host message, or `emrg send`). The answer carries "
                "the request_id, which recall_message takes while the letter is unread. "
                "The address is base64({\"user_id\",\"mid\",\"aid\",\"sid\"})@emrg — the "
                "four fields name the account, the machine, the agent and the session; "
                "ask the sender's own address from a session you reached, or build one "
                "from auth.json's user_id and machine_id, the agent row's aid in "
                "~/.emrg/global/agents.yml, and the session id."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": (
                            "The target session's address: base64 of "
                            "{\"user_id\",\"mid\",\"aid\",\"sid\"} followed by @emrg; "
                            "the decoded JSON text of an address names the same session."
                        ),
                    },
                    "message": {
                        "type": "string",
                        "description": (
                            "The whole message. The target's model sees it as one user "
                            "message, prefixed with this session's address."
                        ),
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this message is sent.",
                    },
                },
                "required": ["address", "message"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        address = arguments.get("address")
        message = arguments.get("message")
        if not isinstance(address, str) or not address.strip():
            return self._refuse("`address` is required — a session address ending in @emrg.")
        if not isinstance(message, str) or not message.strip():
            return self._refuse("`message` is required, and an empty one would carry nothing.")
        return await self._run(arguments, address=address.strip(), message=message)


class TouchSessionTool(_MailTool):
    """``touch_session`` — wake a session: mark its inbox and start the oldest letter."""

    _name = "touch_session"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="touch_session",
            description=(
                "Wake another EMRG session: every letter in its inbox is marked 'to be "
                "read', and if the session is idle the oldest marked letter starts a "
                "turn. With wait_s 0 the call returns once the wake is recorded; name "
                "a budget to wait for that turn's final answer. Waking an idle session "
                "whose inbox is empty does nothing and says so."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": (
                            "The target session's address: base64 of "
                            "{\"user_id\",\"mid\",\"aid\",\"sid\"} followed by @emrg; "
                            "the decoded JSON text of an address names the same session."
                        ),
                    },
                    "wait_s": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Whole seconds to wait for the target's turn to finish "
                            "before returning without its answer (0, the default, "
                            "returns as soon as the wake is recorded)."
                        ),
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this session is woken.",
                    },
                },
                "required": ["address"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        address = arguments.get("address")
        if not isinstance(address, str) or not address.strip():
            return self._refuse("`address` is required — a session address ending in @emrg.")
        wait_s = arguments.get("wait_s", 0)
        if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s < 0:
            return self._refuse(f"`wait_s` must be a whole number of seconds, 0 or more; got {wait_s!r}.")
        return await self._run(arguments, address=address.strip(), wait_s=wait_s)


class RecallMessageTool(_MailTool):
    """``recall_message`` — withdraw a letter that is still in the target's inbox."""

    _name = "recall_message"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="recall_message",
            description=(
                "Withdraw a letter from another session's inbox. Only its sender can "
                "recall it, and only while it is unread — a delivered letter is in the "
                "target's history and cannot be recalled. The request_id is the one "
                "send_message answered with."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": (
                            "The target session's address: base64 of "
                            "{\"user_id\",\"mid\",\"aid\",\"sid\"} followed by @emrg; "
                            "the decoded JSON text of an address names the same session."
                        ),
                    },
                    "request_id": {
                        "type": "string",
                        "description": "The letter's request_id, as send_message answered.",
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this letter is recalled.",
                    },
                },
                "required": ["address", "request_id"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        address = arguments.get("address")
        request_id = arguments.get("request_id")
        if not isinstance(address, str) or not address.strip():
            return self._refuse("`address` is required — a session address ending in @emrg.")
        if not isinstance(request_id, str) or not request_id.strip():
            return self._refuse("`request_id` is required — the id send_message answered with.")
        return await self._run(
            arguments, address=address.strip(), request_id=request_id.strip(),
        )
