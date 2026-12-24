"""The session inbox file: ``<session dir>/inbox.jsonl``.

One line is one letter not yet handled. The file is the only state of the queue: every
reader counts rows from it, every writer rewrites it whole through a temp file and
``os.replace``. All functions here are synchronous on purpose — a read-modify-write with
an await inside lets another coroutine overwrite a row appended meanwhile.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from emrg.server.atomic import atomic_write_bytes
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

#: The file's name inside a session directory, beside ``history.jsonl``.
INBOX_FILENAME = "inbox.jsonl"

#: Same permission as ``history.jsonl`` and ``meta.json``.
INBOX_MODE = 0o644

#: The fields a row carries, as documented in the design (§03).
ROW_FIELDS = (
    "request_id", "prompt", "images", "sandbox", "tools",
    "timestamp", "sender", "recipient", "input_history", "touched",
)


class InboxUnwritable(Exception):
    """The file exists and could not be written; the caller reports rather than pretends."""


class InboxNotRegular(Exception):
    """There is something at the path that is not a regular file."""

    def __init__(self, path: Path, kind: str) -> None:
        self.path = path
        self.kind = kind
        super().__init__(
            f"{path} is {kind}, not a regular file — refusing to open it"
        )


def inbox_path(session_dir: Path) -> Path:
    """The inbox file of one session directory."""
    return Path(session_dir) / INBOX_FILENAME


def _read_raw(path: Path) -> list[str]:
    """The file's lines, or ``[]`` when there is none. Raises for a non-regular path."""
    try:
        opened_kind = non_regular_kind(path)
    except FileNotFoundError:
        return []
    except OSError:
        return []
    if opened_kind is not None:
        raise InboxNotRegular(path, opened_kind)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        logger.warning("inbox: could not read %s", path, exc_info=True)
        return []
    return [line for line in text.splitlines() if line.strip()]


def _parse_lines(lines: list[str]) -> list[tuple[Optional[dict], str]]:
    """Pair each line with its parsed record (``None`` when it does not parse).

    An unparseable line is kept verbatim by every rewrite: this file is the letter's
    receipt, and a reader must not delete a letter it could not read.
    """
    out: list[tuple[Optional[dict], str]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            logger.warning("inbox: unparseable line skipped: %.80s", line)
            out.append((None, line))
            continue
        if not isinstance(record, dict) or not isinstance(record.get("request_id"), str):
            logger.warning("inbox: row without request_id skipped: %.80s", line)
            out.append((None, line))
            continue
        out.append((record, line))
    return out


def _write(path: Path, pairs: list[tuple[Optional[dict], str]]) -> None:
    """Rewrite the whole file: parsed rows re-serialised, unparseable lines verbatim."""
    chunks: list[str] = []
    for record, raw in pairs:
        if record is None:
            chunks.append(raw.rstrip("\n") + "\n")
        else:
            chunks.append(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        atomic_write_bytes("".join(chunks), path, mode=INBOX_MODE)
    except OSError as exc:
        raise InboxUnwritable(f"{path}: {exc}") from exc


def read_rows(path: Path) -> list[dict]:
    """Every parsed row, in file order."""
    return [record for record, _ in _parse_lines(_read_raw(path)) if record is not None]


def append_row(path: Path, row: dict) -> bool:
    """Append one row; ``False`` when a row with that ``request_id`` is already there."""
    pairs = _parse_lines(_read_raw(path))
    rid = row.get("request_id")
    if any(record is not None and record.get("request_id") == rid for record, _ in pairs):
        return False
    pairs.append((dict(row), ""))
    _write(path, pairs)
    return True


def mark_all_touched(path: Path) -> int:
    """Set the ``touched`` flag on every row; answers how many rows were there."""
    pairs = _parse_lines(_read_raw(path))
    count = 0
    for record, _ in pairs:
        if record is not None:
            record["touched"] = True
            count += 1
    if count:
        _write(path, pairs)
    return count


def remove_row(path: Path, request_id: str, *, sender: Optional[str] = None) -> bool:
    """Delete the row named by ``request_id`` (and, when named, written by ``sender``)."""
    pairs = _parse_lines(_read_raw(path))
    kept: list[tuple[Optional[dict], str]] = []
    removed = False
    for record, raw in pairs:
        if (
            record is not None
            and record.get("request_id") == request_id
            and (sender is None or record.get("sender") == sender)
        ):
            removed = True
            continue
        kept.append((record, raw))
    if removed:
        _write(path, kept)
    return removed


def drop_touched(path: Path) -> int:
    """Delete every touched row; answers how many went."""
    pairs = _parse_lines(_read_raw(path))
    kept = [(record, raw) for record, raw in pairs if not (record is not None and record.get("touched"))]
    dropped = sum(1 for record, _ in pairs if record is not None and record.get("touched"))
    if dropped:
        _write(path, kept)
    return dropped


def clear_rows(path: Path) -> int:
    """Delete the whole file; answers how many rows it held."""
    try:
        rows = read_rows(path)
    except InboxNotRegular:
        return 0
    try:
        path.unlink()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise InboxUnwritable(f"{path}: {exc}") from exc
    return len(rows)


def queue_view(path: Path) -> list[dict[str, Any]]:
    """The queue as a client draws it: ``request_id``, ``position``, ``preview``.

    Positions are counted here, now — the row's place in the file is the only
    algorithm there is.
    """
    from emrg.server.daemon import _queue_preview  # one place cuts a preview

    out: list[dict[str, Any]] = []
    for index, row in enumerate(read_rows(path), start=1):
        out.append({
            "request_id": row.get("request_id", ""),
            "position": index,
            "preview": _queue_preview(row.get("prompt", "")),
        })
    return out


def earliest_touched(path: Path) -> Optional[dict]:
    """The oldest touched row, or ``None`` when none is marked."""
    for row in read_rows(path):
        if row.get("touched"):
            return row
    return None
