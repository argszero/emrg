"""The session mailbox tools: send_message, touch_session, recall_message.

A session has an address — ``session:<user_id>/<mid>/<aid>/<sid>@emrg``, one grammar for
three kinds of address (``host:``, ``group:``, ``session:``). Sending writes one line into
the target's inbox and does not wake anybody; waking marks every letter and starts a turn on
the oldest when the target is idle. A letter to a group address is copied into every member's
inbox, and the addresses named in ``mention`` are woken as well. Until the target reads a
letter the sender can recall it by the ``request_id`` that ``send_message`` answers with.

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
                "The address is session:<user_id>/<mid>/<aid>/<sid>@emrg — the account, "
                "the machine, the agent and the session, in that order. Ask a session you "
                "reached for its own address, or build one from auth.json's user_id and "
                "machine_id, the agent row's aid in ~/.emrg/global/agents.yml, and the "
                "session id. Sent to a **group** address "
                "(group:<user_id>/<group_id>@emrg) the same letter is copied into every "
                "member's inbox except the sender's own, and only the addresses named in "
                "`mention` are woken."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": (
                            "The target's address, one grammar with three kinds: host:<user_id>@emrg, "
                            "group:<user_id>/<group_id>@emrg, or a session's "
                            "session:<user_id>/<mid>/<aid>/<sid>@emrg. The kind fixes how "
                            "many segments follow it, so the four-part form is the one that "
                            "names a session."
                        ),
                    },
                    "message": {
                        "type": "string",
                        "description": (
                            "The whole message. The target's model sees it as one user "
                            "message, prefixed with this session's address."
                        ),
                    },
                    "mention": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Session addresses to wake — each is a full "
                            "session:<user_id>/<mid>/<aid>/<sid>@emrg. Only meaningful when "
                            "`address` is a group address: every one of these gets the letter "
                            "and is then woken, whether or not it is a member (a member "
                            "already in the copy list gets no second letter). A member that "
                            "the sender wants woken names its own address here too. Writing "
                            "@name in the text is display only — this field is what wakes."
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
        mention = arguments.get("mention")
        if mention is None:
            mention = []
        if not isinstance(mention, list) or any(not isinstance(item, str) for item in mention):
            return self._refuse(
                "`mention` is a list of session addresses "
                "(session:<user_id>/<mid>/<aid>/<sid>@emrg)."
            )
        return await self._run(
            arguments, address=address.strip(), message=message,
            mention=[item.strip() for item in mention if item.strip()],
        )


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
                "whose inbox is empty does nothing and says so. On a group address "
                "(group:<user_id>/<group_id>@emrg) the wake lands on the group's "
                "gardener — its board watcher, which is not a member."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": (
                            "The target's address, one grammar with three kinds: host:<user_id>@emrg, "
                            "group:<user_id>/<group_id>@emrg, or a session's "
                            "session:<user_id>/<mid>/<aid>/<sid>@emrg. The kind fixes how "
                            "many segments follow it, so the four-part form is the one that "
                            "names a session."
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
                            "The target's address, one grammar with three kinds: host:<user_id>@emrg, "
                            "group:<user_id>/<group_id>@emrg, or a session's "
                            "session:<user_id>/<mid>/<aid>/<sid>@emrg. The kind fixes how "
                            "many segments follow it, so the four-part form is the one that "
                            "names a session."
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
