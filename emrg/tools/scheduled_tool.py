"""The scheduled-message tools: schedule_message, list_scheduled, cancel_scheduled.

A scheduled message is a record kept by the machine that owns the target session
(``~/.emrg/global/scheduled-messages.jsonl``), and that machine's daemon writes the letter
into the target's inbox when its moment comes. The address is the four parts every mailbox
tool names — ``user_id``, ``mid``, ``aid``, ``sid`` — and all four left empty mean this very
conversation.

The time rule is a list of ``{start, end, cron}``, every field optional: ``start`` is the
first instant (with its offset), ``end`` the last, ``cron`` the five-field pattern between
them. The model turns "tomorrow at 7" into those instants; the tool never reads a phrase.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor

#: The runner the daemon supplies: it receives the tool's arguments plus the calling turn's
#: ``_this_session_id``/``_this_cwd`` and answers ``{"text": ...}`` or ``{"error": ...}``.
Runner = Callable[..., Awaitable[dict]]

#: The four parts of a session address, in the order an address carries them.
ADDRESS_PARTS = ("user_id", "mid", "aid", "sid")

_ADDRESS_PROPERTIES = {
    key: {
        "type": "string",
        "description": (
            f"The {key} of the target session's address. Leave all four parts empty to "
            "name this conversation."
        ),
    }
    for key in ADDRESS_PARTS
}


class _ScheduledTool(ToolExecutor):
    """Shared execution path: the runner owns every fact about addresses and records."""

    #: The tool's name (the runner's refusal prefix).
    _name = ""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def _refuse(self, message: str) -> ToolResult:
        return ToolResult(name=self._name, error=True, content=f"{self._name}: {message}")

    async def _run(self, arguments: dict, **kwargs) -> ToolResult:
        if not self._runner:
            return self._refuse("this build has no scheduled-message runner")
        parts = {}
        for key in ADDRESS_PARTS:
            value = arguments.get(key, "")
            parts[key] = value.strip() if isinstance(value, str) else ""
        outcome = await self._runner(
            intent=str(arguments.get("intent", "") or ""),
            this_session_id=str(arguments.get("_this_session_id", "") or ""),
            this_cwd=str(arguments.get("_this_cwd", "") or ""),
            **parts,
            **kwargs,
        )
        if "error" in outcome:
            return self._refuse(str(outcome["error"]))
        return ToolResult(name=self._name, content=outcome.get("text", ""))


class ScheduleMessageTool(_ScheduledTool):
    """``schedule_message`` — one message to be delivered at its instants."""

    _name = "schedule_message"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="schedule_message",
            description=(
                "Schedule one message for a session. The record is kept by the machine "
                "that owns the target session and its daemon writes the letter into that "
                "session's inbox when the moment comes — the sender need not be there. "
                "The time rule is a list of {start, end, cron}, every field optional: "
                "start (an ISO instant with an offset, itself included) is the first "
                "moment, end the last, and cron a five-field pattern (minute, hour, day "
                "of month, month, day of week) between them — with no cron the message "
                "goes once, at start. cron admits `*`, a number, `a-b`, `/n` and a comma "
                "list; the weekday runs 0-7 with both 0 and 7 Sunday. Turn a spoken time "
                "into those instants yourself: the tool reads no phrase. Leave the four "
                "address parts empty to send to this conversation; the target's own "
                "machine must be online, or the call fails and nothing is kept."
            ),
            parameters={
                "type": "object",
                "properties": {
                    **_ADDRESS_PROPERTIES,
                    "message": {
                        "type": "string",
                        "description": (
                            "The message's text. The target's model reads it as a user "
                            "message carrying this session's address and both of its "
                            "times."
                        ),
                    },
                    "rules": {
                        "type": "array",
                        "description": (
                            "At least one time rule; two rules landing on one instant "
                            "send one message."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "start": {
                                    "type": "string",
                                    "description": (
                                        "The first moment, an ISO instant with its "
                                        "offset, e.g. 2026-12-26T07:00:00+08:00."
                                    ),
                                },
                                "end": {
                                    "type": "string",
                                    "description": (
                                        "The last moment, the same spelling; omit it to "
                                        "repeat until cancelled."
                                    ),
                                },
                                "cron": {
                                    "type": "string",
                                    "description": (
                                        "Five fields: minute, hour, day of month, month, "
                                        "day of week — e.g. `0 8 * * 6,0`."
                                    ),
                                },
                            },
                        },
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this message is scheduled.",
                    },
                },
                "required": ["message", "rules"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        message = arguments.get("message")
        rules = arguments.get("rules")
        if not isinstance(message, str) or not message.strip():
            return self._refuse("`message` is required, and an empty one would carry nothing.")
        if not isinstance(rules, list) or not rules:
            return self._refuse(
                "`rules` must be a list holding at least one {start, end, cron}."
            )
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                return self._refuse(
                    f"`rules[{index}]` must be an object with start, end and cron."
                )
        return await self._run(arguments, message=message, rules=rules)


class ListScheduledTool(_ScheduledTool):
    """``list_scheduled`` — the scheduled messages of one session, soonest first."""

    _name = "list_scheduled"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="list_scheduled",
            description=(
                "List the scheduled messages waiting for a session — one line each, "
                "starting with its schedule_id, then the next moment, the rules and the "
                "head of the message. The address names the session; leave all four parts "
                "empty for this conversation. The list is read off the record file of the "
                "machine that owns that session."
            ),
            parameters={
                "type": "object",
                "properties": {
                    **_ADDRESS_PROPERTIES,
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why the list is read.",
                    },
                },
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        return await self._run(arguments)


class CancelScheduledTool(_ScheduledTool):
    """``cancel_scheduled`` — drop one scheduled message by its schedule_id."""

    _name = "cancel_scheduled"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="cancel_scheduled",
            description=(
                "Cancel one scheduled message, by the schedule_id list_scheduled shows. "
                "The record is deleted from the file of the machine that owns the target "
                "session; a schedule_id with no record there is an error, not a silent "
                "success. Leave the four address parts empty when the session is this "
                "conversation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    **_ADDRESS_PROPERTIES,
                    "schedule_id": {
                        "type": "string",
                        "description": "The schedule_id list_scheduled prints.",
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why this schedule is cancelled.",
                    },
                },
                "required": ["schedule_id"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        schedule_id = arguments.get("schedule_id")
        if not isinstance(schedule_id, str) or not schedule_id.strip():
            return self._refuse("`schedule_id` is required — the id list_scheduled printed.")
        return await self._run(arguments, schedule_id=schedule_id.strip())
