"""Shared rant logic — single source of truth for rants.jsonl.

Extracted from the daemon's ``rant`` handler (rant 2026-08-17T11:51:59: rant
submission moves from a command-only path to "Agent auto-detects in normal
conversation, confirms with the user, then calls the submit_rant tool").
Both the daemon ``rant`` command and the ``submit_rant`` tool call
:func:`append_rant`, so behavior stays identical.

Rant 2026-08-18T16:42:52: this module is also the only code allowed to
rewrite rants.jsonl — the ``submit_rant`` tool exposes ``list`` / ``update`` /
``cleanup`` actions on top of it so the evolution loop never hand-writes the
file with inline bash/python (the 2026-08-18 incident: format drift to array
rows, field loss, history pruning).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from emrg.memory import NotARegularFile
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

# Canonical field order: timestamp → agent → status → progress → completed → message
# (agent right after timestamp per user feedback; message last)
_RANT_FIELDS = ("timestamp", "agent", "status", "progress", "completed", "message")

# State machine: pending → in_progress → completed (never skip a level)
_ALLOWED_STATUS_TRANSITIONS = {
    "pending": {"pending", "in_progress"},
    "in_progress": {"in_progress", "completed"},
    "completed": {"completed"},
}


def default_rants_log() -> Path:
    """The ledger this installation writes — the one derivation of its path.

    Two readers had spelled `config_dir() / "rants.jsonl"` for themselves: the
    ``submit_rant`` tool and the path policy. A third reader is arriving with the
    scheduler's ``rant`` wake condition (issue #2592), and three copies of a path is how
    a reader comes to watch a file nobody writes. The import is local because
    ``emrg.config`` is imported by nearly everything and this module is imported early.
    """
    from emrg.config import config_dir

    return config_dir() / "rants.jsonl"


def _normalize_rant(raw) -> dict | None:
    """Normalize one parsed line to the canonical 6-field dict.

    Accepts dict rows (canonical). Converts legacy array rows
    ``[timestamp, agent, status, progress, completed, message]`` back to
    dicts (the 2026-08-18 format-drift incident). Unknown field shapes /
    corrupt rows return None and are skipped.

    The array form maps by **position**, and the rename left that position where it was:
    the second slot still holds the target's name, so a row written before the rename
    converts to ``agent`` with no move of its own. Nothing here reads a dict row's
    ``project`` key — a ledger still carrying it is moved by
    :func:`migrate_rant_agent_field` before any reader sees it, and a fallback here
    would keep both spellings alive, which is what the move exists to end.
    """
    if isinstance(raw, dict):
        return {k: raw.get(k) for k in _RANT_FIELDS}
    if isinstance(raw, list) and len(raw) == len(_RANT_FIELDS) and isinstance(raw[0], str):
        return dict(zip(_RANT_FIELDS, raw))
    return None


def _rant_log_refusal(rants_log: Path, kind: str) -> str:
    """The one reason the store refuses a subject, shared by its reader and its writer."""
    return (
        f"{rants_log} is {kind}, not a regular file. The rant log is opened directly, and "
        f"opening this one blocks until a peer appears — a FIFO waits for a writer, a socket "
        f"for a connection, a device never ends — so the call would never return, and neither "
        f"would the daemon, which runs the rant tool on its event loop."
    )


def _read_rants(rants_log: Path) -> list[dict]:
    """Read all rant entries, tolerantly converting legacy array rows to dicts.

    The subject's **kind** is asked before it is opened, because opening it is what decides
    whether this call returns at all: a FIFO blocks at the *open* until a writer appears and
    raises nothing, so a caller's `except OSError` cannot bound the consequence. This runs on
    the daemon's event loop, so the block is the whole server.

    Measured 2026-10-11 (`cyc20261011-114739`) on `cf9304c7`, one child process per arm under
    an 8 s cap: `_read_rants` against a FIFO **did not return in 8 s**, where the same call
    with the log absent answered at once.

    A subject that is not a regular file is **refused**, not reported as empty: `[]` already
    means "there are no rants" and its callers act on that reading, so answering a FIFO with
    it would state a falsehood about the host's own feedback channel. `NotARegularFile` is an
    `OSError`, which is what every caller of this store already handles.
    """
    rants: list[dict] = []
    try:
        kind = non_regular_kind(rants_log)
    except OSError:
        # Absent (or unstattable) — the empty list this function has always answered a
        # missing log with. `non_regular_kind` *stats*, so absence reaches us as an OSError
        # rather than as `None`, and it must keep meaning "no rants", not "refuse".
        return rants
    if kind:
        raise NotARegularFile(_rant_log_refusal(rants_log, kind))
    with open(rants_log, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            entry = _normalize_rant(raw)
            if entry is not None:
                rants.append(entry)
    return rants


def _write_rants(rants_log: Path, rants: list[dict]) -> None:
    """Sort by timestamp ascending and rewrite the file (dict 6-field order,
    ensure_ascii=False — the ONLY writer for rants.jsonl).

    Asks the subject's kind before opening it, for the reason :func:`_read_rants` states —
    and the writer needs its own guard rather than inheriting the reader's:
    `open(rants_log, "w")` on a FIFO blocks until a **reader** appears, so a guard on the
    read alone would not remove the block, only move it here (`append_rant` reads and then
    writes, so both are on one path).

    Absence is the writer's **normal** case, not a refusal: `non_regular_kind` stats its
    subject and `stat` raises on a missing path, and this function exists to create it. That
    branch is why the `except OSError` below is empty — without it the stat would raise on
    every fresh install, and a caller's `except OSError` would swallow it into a write that
    silently did not happen.
    """
    try:
        kind = non_regular_kind(rants_log)
    except OSError:
        kind = None  # absent: this writer is about to create it
    if kind:
        raise NotARegularFile(_rant_log_refusal(rants_log, kind))
    rants.sort(key=lambda r: r.get("timestamp", ""))
    rants_log.parent.mkdir(parents=True, exist_ok=True)
    with open(rants_log, "w", encoding="utf-8") as f:
        for r in rants:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def migrate_rant_agent_field(rants_log: Path | None = None) -> int:
    """Move every row's target from ``project`` to ``agent``, in place.

    Returns how many rows this call rewrote, so the caller can say whether it did
    anything rather than guess.

    **This is the half the rename cannot do by itself.** :func:`_normalize_rant` builds
    every row as ``{k: raw.get(k) for k in _RANT_FIELDS}``, so a row still carrying the
    old key reads back with ``agent: None`` — and :func:`_write_rants` is the only writer
    while :func:`append_rant` is a read-modify-write, so the next submission would
    rewrite the whole ledger and drop every pre-rename target. That is also why the move
    is code rather than a fallback in the reader: a fallback would keep both spellings
    alive, which is the ambiguity the rename exists to end.

    **Called from the daemon's process entry and nowhere else** — the separation
    :func:`emrg.config.migrate_legacy_registry` and
    :func:`emrg.server.scheduler.migrate_task_config_keys` both use, for the same reason:
    the suite drives this store against ledgers of its own, and a migration reachable
    from those paths would rewrite a host's live feedback channel under a daemon still
    reading the old key. The reader never writes — :func:`_read_rants` answers a row
    exactly as written, old key and all — which is the property the migration's tests pin.

    The key moves **at its own position**, so every other key, its order and its value
    travel across unchanged, and a line that needs no move is written back verbatim
    rather than re-serialized. A row already carrying ``agent`` keeps it and loses the
    stale ``project``; a row with neither key, an array row (:func:`_normalize_rant`
    already maps it by position) and an unparsable line are left exactly as they are.
    The rewrite is one atomic ``os.replace`` of a sibling file, so a reader sees the old
    ledger or the new one and never a half-written one, and a ledger with nothing to move
    is never opened for writing at all.

    ``rants_log`` defaults to the one derivation of the host's ledger
    (``config_dir()/rants.jsonl``), imported here rather than at module scope so this
    store does not depend on the config module to be importable.
    """
    if rants_log is None:
        from emrg.config import config_dir

        rants_log = config_dir() / "rants.jsonl"
    try:
        kind = non_regular_kind(rants_log)
    except OSError:
        # Absent: nothing to move, and this migrates a ledger — it never seeds one.
        return 0
    if kind:
        # A FIFO would block this open until a writer appears, and this runs at startup.
        logger.warning("%s not migrated — %s", rants_log, _rant_log_refusal(rants_log, kind))
        return 0
    try:
        with open(rants_log, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as exc:
        logger.warning("%s not migrated — %s", rants_log, exc)
        return 0

    out: list[str] = []
    changed = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError:
            out.append(line)
            continue
        if not isinstance(raw, dict) or "project" not in raw:
            out.append(line)
            continue
        moved: dict = {}
        for key, value in raw.items():
            if key == "project":
                if "agent" not in raw:
                    moved["agent"] = value
                continue
            moved[key] = value
        out.append(json.dumps(moved, ensure_ascii=False) + ("\n" if line.endswith("\n") else ""))
        changed += 1
    if not changed:
        return 0

    tmp = rants_log.with_name(rants_log.name + ".migrating")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(out)
        os.replace(tmp, rants_log)
    except OSError as exc:
        logger.warning("%s not migrated — %s", rants_log, exc)
        try:
            tmp.unlink()
        except OSError:
            pass
        return 0
    return changed


def append_rant(rants_log: Path, message: str, agent: str = "") -> int:
    """Append a rant entry to ``rants_log``, sorted by timestamp.

    Args:
        rants_log: Path to rants.jsonl (e.g. ``~/.emrg/global/rants.jsonl``).
        message: The rant body (already user-confirmed / polished).
        agent: Optional target agent name (empty = EMRG itself).

    Returns:
        The new total rant count.
    """
    # Timestamp is daemon-authoritative local time (rant 2026-08-07T13:34Z):
    # clients previously supplied timestamps — GUI sent new Date().toISOString()
    # (UTC, 8h behind on UTC+8 hosts), TUI sent naive local time. A tz-aware
    # local ISO timestamp (+08:00) is self-describing, sorts correctly, and is
    # consistent regardless of which client submitted the rant.
    entry: dict = {
        "timestamp": datetime.now().astimezone().isoformat(),
        "agent": agent,
        "status": "pending",
        "progress": None,
        "completed": None,
    }
    # message last, so status fields stay visible when scanning the file
    entry["message"] = message

    rants = _read_rants(rants_log)
    rants.append(entry)
    _write_rants(rants_log, rants)

    return len(rants)


def list_rants(
    rants_log: Path,
    status: str | None = None,
    agent: str | None = None,
) -> list[dict]:
    """Return rant entries, optionally filtered by status and/or agent."""
    return [
        r for r in _read_rants(rants_log)
        if (status is None or r.get("status") == status)
        and (agent is None or r.get("agent") == agent)
    ]


def _instant(text) -> datetime | None:
    """`text` as an instant, or `None` when it is not one (never a silent zero)."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _completion_ordering_error(timestamp: str, completed: str) -> str | None:
    """Why `completed` may not be written on the row submitted at `timestamp`, or `None`.

    The retention rule ranks a completed rant by ``completed or timestamp`` (see
    `cleanup_rants`), and `scripts/check-issue-links.py` reads that same key to decide whether
    the *absence* of a record a rant citation names can be explained by pruning at all. Its
    loudest sentence — "the retention rule cannot explain the absence ... this ledger never
    held it" — counts the completed records **at or after** the cited instant and therefore
    rests on one premise: **a completion stamp is never earlier than the row's own submission
    instant**. Prose cannot hold that premise: a record whose stamp precedes its submission
    ranks *below* an instant it was submitted after, so the store can prune it while the
    reading counts it as never held — a definite sentence about a record that really existed.

    So the premise is enforced where the field is written rather than assumed by its reader,
    and enforced **fail-closed**: a stamp that cannot be *shown* to follow the submission
    instant is refused too, not accepted as probably fine. The three ways that happens — the
    stamp is not an instant, the row's own timestamp is not one, and the two disagree about
    carrying a UTC offset (a naive instant and an aware one have no order at all) — are each
    named in the message, because "refused" without the reason is a second problem.
    """
    submitted = _instant(timestamp)
    stamp = _instant(completed)
    if stamp is None:
        return (
            f"invalid completed: {completed!r} is not an ISO instant "
            "(the stamp is the key the retention rule ranks a completed rant by)"
        )
    if submitted is None:
        return (
            f"invalid completed: the rant's submission instant {timestamp!r} is not an ISO "
            "instant, so a completion stamp cannot be shown to follow it"
        )
    if (stamp.tzinfo is None) != (submitted.tzinfo is None):
        return (
            f"invalid completed: {completed!r} and the submission instant {timestamp!r} "
            "cannot be ordered (one carries a UTC offset and the other does not) - spell "
            "the stamp with the same offset as the timestamp it belongs to"
        )
    if stamp < submitted:
        return (
            f"invalid completed: {completed!r} precedes the rant's submission instant "
            f"{timestamp!r} - a rant cannot be completed before it was submitted, and the "
            "retention rule would rank the record below an instant it was submitted after"
        )
    return None


def update_rant(
    rants_log: Path,
    timestamp: str,
    status: str | None = None,
    progress: str | None = None,
    completed: str | None = None,
) -> tuple[bool, str]:
    """Update a rant identified by its timestamp.

    Validates the status state machine (pending → in_progress → completed,
    never skip a level). When the status transitions to ``completed`` the
    ``completed`` timestamp is auto-written (ISO local time); leaving
    ``completed`` clears the field.

    The ``completed`` timestamp is the ``completed`` status's shadow: it is written
    **only** when the resulting status is ``completed`` — auto-written by the
    transition when none is given, or replaced by an explicit one — and cleared when
    the status moves off ``completed``. An explicit stamp whose resulting status is
    anything else is refused, so no row carries a stamp the state machine calls unfinished.

    The completion stamp this call **writes** — explicit, or auto-written by the
    transition — is checked against the row's own submission instant and the
    update is refused when it does not follow it (`_completion_ordering_error`
    carries why). Nothing is written when the update is refused.

    Returns:
        ``(ok, message)`` — ok=False with a reason on invalid transition /
        unknown timestamp / a completion stamp out of order or off the
        ``completed`` status.
    """
    rants = _read_rants(rants_log)
    for r in rants:
        if r.get("timestamp") != timestamp:
            continue
        current = r.get("status") or "pending"
        target = current
        if status is not None:
            if status not in ("pending", "in_progress", "completed"):
                return False, f"invalid status: {status!r} (pending/in_progress/completed)"
            if status != current:
                allowed = _ALLOWED_STATUS_TRANSITIONS.get(current, set())
                if status not in allowed:
                    return False, (
                        f"invalid transition: {current} -> {status} "
                        f"(must be pending→in_progress→completed, no skipping)"
                    )
                target = status
        # A completion stamp is the completed status's shadow, and it is written only with it.
        # Without this the two branches disagreed: the transition cleared the field for every
        # target but `completed`, while the explicit-argument branch wrote it unconditionally
        # further down — so `status='in_progress', completed=<stamp>` (and a bare `completed`
        # on a `pending` row) stored a completion stamp on a row the state machine calls
        # unfinished, and `action="list"` printed both facts in one row.
        if completed is not None and target != "completed":
            return False, (
                f"invalid completed: {completed!r} is a completion stamp, but the resulting "
                f"status would be {target!r} - a completion stamp is written only together "
                f"with status='completed'"
            )
        # The stamp the transition writes, or the explicit one when given: validated as the
        # value it is about to store, so the auto-written path is covered too (a row whose
        # own timestamp is in the future cannot be completed either).
        stamp = completed
        if stamp is None and target == "completed" and current != "completed":
            stamp = datetime.now().astimezone().isoformat()
        if stamp is not None:
            problem = _completion_ordering_error(timestamp, stamp)
            if problem:
                return False, problem
        if target != current:
            r["status"] = target
            r["completed"] = stamp if target == "completed" else None
        if progress is not None:
            r["progress"] = progress
        if completed is not None:
            r["completed"] = completed
        _write_rants(rants_log, rants)
        return True, f"updated rant {timestamp}: status={r.get('status')!r}"
    return False, f"rant not found: {timestamp}"


def delete_rant(rants_log: Path, timestamp: str) -> tuple[bool, str]:
    """Remove one rant from the ledger, identified by its timestamp.

    This is **not** a status transition: the state machine has no "gone" state, and
    nothing in the lifecycle deletes a row. It exists because the GUI's rant panel
    offers the same delete every other row carries (issue #2959 item 7: "all three
    kinds of row can be deleted"), and the alternative — a button with nothing behind
    it — is a control that looks alive and does nothing.

    A caller gets ``(False, ...)`` when no row carries that timestamp: a deletion that
    matched nothing is reported rather than reported as success, because the two
    readings differ and only one of them means the row is gone.

    The rewrite goes through :func:`_write_rants`, so this stays a second *caller* of
    the single writer rather than a second writer — the format, the ordering and the
    kind guard are the ones that file already owns.
    """
    rants = _read_rants(rants_log)
    kept = [r for r in rants if r.get("timestamp") != timestamp]
    if len(kept) == len(rants):
        return False, f"rant not found: {timestamp}"
    _write_rants(rants_log, kept)
    return True, f"deleted rant {timestamp}"


def cleanup_rants(rants_log: Path, keep: int = 10) -> int:
    """Prune old completed rants, keeping all pending/in_progress plus the
    ``keep`` most recent completed (by completed timestamp, fallback
    timestamp). Returns the total number of entries kept."""
    rants = _read_rants(rants_log)
    active = [r for r in rants if r.get("status") != "completed"]
    completed = [
        r for r in rants if r.get("status") == "completed"
    ]
    completed.sort(key=lambda r: r.get("completed") or r.get("timestamp") or "")
    kept_completed = completed[-keep:] if keep > 0 else []
    _write_rants(rants_log, active + kept_completed)
    return len(active) + len(kept_completed)
