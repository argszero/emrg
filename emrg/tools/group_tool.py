"""The group tools: ``group`` and ``group_item``.

A group is two things: a **roster** of sessions, kept by the configuration service and pushed
to every machine of the account on its link, and a **board** — a directory of files on the
machine that made the group. ``group`` reads and edits the roster; ``group_item`` reads and
writes the board. The roster is already here, so listing costs no round trip; the board is
asked machine to machine, and on the machine that owns it the board is a plain directory.

The gardener — the session that watches a group's board — is not a member and has no field
here: only the owner machine's daemon reports it, through the same PATCH these tools use.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.tools.base import ToolExecutor

#: The runner the daemon supplies: the tool has no path to the roster of its own.
Runner = Callable[..., Awaitable[dict]]


class _GroupBaseTool(ToolExecutor):
    """Shared execution path: the runner owns every fact about groups and the board."""

    #: The tool's name (the runner's refusal prefix).
    _name = ""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner

    def _refuse(self, message: str) -> ToolResult:
        return ToolResult(name=self._name, error=True, content=f"{self._name}: {message}")

    async def _run(self, arguments: dict, **kwargs) -> ToolResult:
        if not self._runner:
            return self._refuse("this build has no group runner")
        outcome = await self._runner(
            intent=str(arguments.get("intent", "") or ""),
            this_session_id=str(arguments.get("_this_session_id", "") or ""),
            this_cwd=str(arguments.get("_this_cwd", "") or ""),
            **kwargs,
        )
        if "error" in outcome:
            return self._refuse(str(outcome["error"]))
        return ToolResult(name=self._name, content=outcome.get("text", ""))


def _address_list(value) -> tuple[list[str], str]:
    """A list of session addresses, or the refusal naming what was sent instead."""
    if value is None:
        return [], ""
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return [], "`members` must be a list of session addresses (session:…@emrg)"
    return [item.strip() for item in value if item.strip()], ""


class GroupTool(_GroupBaseTool):
    """``group`` — the account's group roster: make, list, show, change, delete."""

    _name = "group"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="group",
            description=(
                "The account's group roster. A group is a named list of sessions kept by the "
                "configuration service; its board (its files) lives on the machine that made "
                "it, and `group_item` reads that. Actions: create (answers the new group_id), "
                "list, show, update (add or remove members, rename, pause or resume), delete "
                "(marks the group deleted — its board stays on the owner machine's disk). "
                "list names only groups that have not been deleted; show and update need a "
                "group_id. A paused group can still be sent to, woken and written to — the "
                "mark says it is paused, and what to do about that is the reader's call."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "list", "show", "update", "delete"],
                        "description": "What to do with the roster.",
                    },
                    "group_id": {
                        "type": "string",
                        "description": (
                            "The group, e.g. g_270102_1003_a1b2c3d4 — the id create answered "
                            "with. Needed by show, update and delete."
                        ),
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "A label for people: given to create, or changed by update. It "
                            "names nothing — the group_id is the identity."
                        ),
                    },
                    "members": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "For create: the sessions to put in the group, each a full session "
                            "address — session:<user_id>/<mid>/<aid>/<sid>@emrg. May be empty: "
                            "an empty group can be filled later."
                        ),
                    },
                    "add": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "For update: session addresses to add to the group.",
                    },
                    "remove": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "For update: session addresses to take out of the group.",
                    },
                    "paused": {
                        "type": "boolean",
                        "description": (
                            "For update: true marks the group paused at this moment, false "
                            "clears the mark. Pausing takes the gardener's own scheduled "
                            "wake-up away; nothing else changes."
                        ),
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why the roster is read or changed.",
                    },
                },
                "required": ["action"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        action = arguments.get("action")
        if not isinstance(action, str) or not action.strip():
            return self._refuse(
                "`action` is required — create, list, show, update or delete."
            )
        what = action.strip().lower()
        if what not in ("create", "list", "show", "update", "delete"):
            return self._refuse(
                f"unknown action {action!r} — group does create, list, show, update or delete."
            )
        group_id = arguments.get("group_id")
        group_id = group_id.strip() if isinstance(group_id, str) else ""
        if what in ("show", "update", "delete") and not group_id:
            return self._refuse(f"`group_id` is required to {what} a group.")
        name = arguments.get("name")
        name = name.strip() if isinstance(name, str) else ""
        members, refusal = _address_list(arguments.get("members"))
        if refusal:
            return self._refuse(refusal)
        add, refusal = _address_list(arguments.get("add"))
        if refusal:
            return self._refuse(refusal.replace("`members`", "`add`"))
        remove, refusal = _address_list(arguments.get("remove"))
        if refusal:
            return self._refuse(refusal.replace("`members`", "`remove`"))
        paused = arguments.get("paused")
        if paused is not None and not isinstance(paused, bool):
            return self._refuse(f"`paused` is true or false; got {paused!r}.")
        return await self._run(
            arguments,
            action=what,
            group_id=group_id,
            name=name,
            members=members,
            add=add,
            remove=remove,
            paused=paused,
        )


class GroupItemTool(_GroupBaseTool):
    """``group_item`` — one file on a group's board: list, read, write, delete."""

    _name = "group_item"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="group_item",
            description=(
                "Read and write a group's board — a directory of files on the machine that "
                "made the group, one item per file. Actions: list, get, put, delete. `key` is "
                "a relative path inside the board (no `..`, no absolute path, at most 128 "
                "bytes); an item is UTF-8 text of at most 256 KB. A put replaces the whole "
                "item and nothing checks versions — the last write wins, so read before you "
                "write and say in the group when you are about to change something another "
                "member may also change. A session on the owner machine can use the ordinary "
                "file tools on the board directory instead; the board's path is printed by "
                "`group` show."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "get", "put", "delete"],
                        "description": "What to do with the board.",
                    },
                    "group_id": {
                        "type": "string",
                        "description": "The group whose board is read or written.",
                    },
                    "key": {
                        "type": "string",
                        "description": (
                            "The item's path inside the board, relative, e.g. `plan.md` or "
                            "`notes/2027-01-02.md`. Needed by get, put and delete."
                        ),
                    },
                    "body": {
                        "type": "string",
                        "description": "For put: the item's whole text, UTF-8, up to 256 KB.",
                    },
                    "intent": {
                        "type": "string",
                        "description": "One sentence on why the board is read or written.",
                    },
                },
                "required": ["action", "group_id"],
            },
        )

    async def execute(self, arguments: dict) -> ToolResult:
        action = arguments.get("action")
        if not isinstance(action, str) or not action.strip():
            return self._refuse("`action` is required — list, get, put or delete.")
        what = action.strip().lower()
        if what not in ("list", "get", "put", "delete"):
            return self._refuse(f"unknown action {action!r} — group_item does list, get, put or delete.")
        group_id = arguments.get("group_id")
        group_id = group_id.strip() if isinstance(group_id, str) else ""
        if not group_id:
            return self._refuse("`group_id` is required — its roster row says which machine holds the board.")
        key = arguments.get("key")
        key = key.strip() if isinstance(key, str) else ""
        if what in ("get", "put", "delete") and not key:
            return self._refuse(f"`key` is required to {what} an item.")
        body = arguments.get("body")
        if what == "put" and not isinstance(body, str):
            return self._refuse("`body` is required — the item's whole text.")
        return await self._run(
            arguments, action=what, group_id=group_id, key=key, body=body,
        )
