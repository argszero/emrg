"""Session management for EMRG.

Session ID format: s_YYMMDD_HHMM_xxxx
  - s_260713_2130_a3f9 = 2026-07-13 21:30, a3f9 = random suffix

Directory structure:
  <cwd>/.emrg/sessions/<session_id>/
    meta.json                        # Session metadata
    history.jsonl                    # Current conversation (compacted)
    llm.jsonl                        # Raw LLM request/response
    history/history_YYMMDD.jsonl     # Daily full history (never compacted)
"""

from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

from emrg.agent import Agent, as_agent
from emrg.memory import NotARegularFile, SessionMemoryStore
from emrg.sandbox.grants import GRANT_REGISTRY, RootGrant
from emrg.sandbox.policy import SANDBOX_MODES
from emrg.sandbox.roots import canonical_path, canonical_target
from emrg.sessions_index import remove_session_index, upsert_session_index
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

# ── llm.jsonl rotation ────────────────────────────────────────
#: 8 MB, not 50: this file is the raw request/response log a host reads when a round went
#: wrong, and one session holding 50 MB × 3 generations × every session is what put
#: 1.2 GB of logs on the development host (measured 2026-12-28, 34 files). A generation of
#: 8 MB still holds the last rounds in full.
_LLM_LOG_MAX_BYTES = 8 * 1024 * 1024  # 8 MB
_LLM_LOG_BACKUP_COUNT = 2

#: How many prompts a session's input history keeps (issue #2349). Recall is a list walked
#: backwards from the newest, so what matters is that a long-lived session's cost stays
#: flat — 200 is far past what anyone scrolls to and small enough that the file is one
#: cheap read on every append.
_INPUT_HISTORY_MAX = 200

# ── input history · a rename a second handle can refuse (issue #2900) ─────────
#: How long the rename of a freshly written input history keeps being retried before the
#: save counts as failed. ``os.replace`` opens nothing and is atomic, but on Windows it
#: also raises ``PermissionError`` (``WinError 5``) whenever another handle is open on the
#: destination **at that instant** — a second handle in this process, an indexer, a
#: scanner, a reader that has the file open for a moment. Nothing in the caller prevents
#: that, and treating it as fatal loses the write: the new `.tmp` is left on disk, the old
#: file stays, so the cap is not applied and the next read returns the previous content
#: with nothing reporting that the save did not happen. Measured on Windows Server 2022
#: against an unpatched tree: 11 failures in 14 samples of one test, the same command on
#: the same tree answering differently between runs.
#:
#: The window is short on purpose. ``daemon.py`` calls the save from the message handler,
#: on the event loop every other session shares, so this number is also the longest a
#: stuck rename may stall them.
_INPUT_HISTORY_REPLACE_BUDGET_SECONDS = 0.5

#: The first pause between attempts, doubled after each failure, so a holder that lets go
#: within milliseconds is not waited out at the full step.
_INPUT_HISTORY_REPLACE_FIRST_DELAY_SECONDS = 0.02


def _replace_input_history(tmp: Path, path: Path, budget: float | None = None) -> int:
    """Rename the freshly written ``tmp`` over ``path``, retrying a transient holder.

    Returns **the number of retried attempts**, and zero means the first one landed. The
    caller reports a non-zero answer rather than discarding it: a save that needed a retry
    is a save that would have been lost without one, and a silent retry would turn this
    defect into a hidden one.

    The bound is explicit — ``budget`` seconds, not "until it works" — and computed from
    ``time.monotonic`` so a clock change cannot stretch it. When it is exhausted the
    ``PermissionError`` is raised with the destination path and the operation named, which
    is the part of the message this code controls; the platform's own wording rides along
    as ``__cause__`` and is never asserted on, because it differs by locale.

    This lives here rather than beside ``emrg/server/atomic.py``'s writers because of the
    import direction: this module imports nothing from ``emrg.server``, and the server layer
    is what imports *it*. The same failure mode reaches ``sessions_index._write`` and the
    YAML writers that share ``atomic.py``; retrying those is a separate change, and this one
    deliberately does not touch a writer whose promise is "never raises".
    """
    if budget is None:
        budget = _INPUT_HISTORY_REPLACE_BUDGET_SECONDS
    deadline = time.monotonic() + budget
    delay = _INPUT_HISTORY_REPLACE_FIRST_DELAY_SECONDS
    attempts = 0
    while True:
        try:
            os.replace(tmp, path)
        except PermissionError as exc:
            attempts += 1
            if budget <= 0 or time.monotonic() >= deadline:
                raise PermissionError(
                    f"could not replace {path} with {tmp.name}: another handle on the "
                    f"destination did not let go within {budget:g}s ({attempts} attempt(s))"
                ) from exc
            time.sleep(delay)
            delay *= 2
            continue
        return attempts


def generate_session_id(cwd: Path) -> str:
    """Generate a human-friendly session ID: s_YYMMDD_HHMM_xxxxxxxx.

    Suffix uses 4 random bytes (32 bits of entropy) — a 2-byte suffix
    (16 bits, 65536 possibilities) made the 10-sample uniqueness test
    flaky via the birthday paradox (~0.07% collision per run; observed
    on CI master push run 31145421676).
    """
    now = datetime.now()
    prefix = f"s_{now.strftime('%y%m%d_%H%M')}_"
    sessions_dir = as_agent(cwd).sessions_dir
    for _ in range(100):
        suffix = secrets.token_hex(4)
        sid = prefix + suffix
        if not (sessions_dir / sid).exists():
            return sid
    # Fallback: same 4-byte entropy (loop exhaustion is astronomically rare)
    suffix = secrets.token_hex(4)
    return prefix + suffix


def _parse_instant(value: object) -> datetime | None:
    """An ISO-8601 instant from a stored timestamp, or `None` if unreadable.

    `None` is "could not measure", never "epoch": the caller keeps the record
    when this returns `None`, because excluding evidence is the direction that
    cannot be noticed.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def records_since(records: list[dict], since: str) -> list[dict]:
    """The records from `since` (an ISO-8601 instant) onward — the run's own.

    A task session is **one session for every run of that task**: the task's own name is
    reused cycle after cycle, so its history holds all of them. Anything reading
    "the recent history" as evidence about *this* run therefore reads the previous
    run's work as if it were this one's, unless it knows where the run began. This
    function is that knowledge, applied: `since` is the instant the run was dispatched,
    and it is carried in the `task` frame the scheduler already sends, so no clock is
    consulted and no state is kept.

    Fail-open in both directions, deliberately:

    * an empty or unparseable `since` returns the list **unchanged** — a window whose
      start is unknown is the window the session always had, and guessing a boundary
      would be worse than not having one;
    * a record whose own timestamp is missing or unreadable is **kept** — dropping it
      would delete evidence silently, and a summary that read one record too many is
      the smaller error than one that cannot see a tool call at all.

    Comparing a naive timestamp with an aware one raises, and a stored timestamp is
    naive local time (`datetime.now().isoformat()`), so exactly one side being aware
    is treated as unmeasurable rather than as an order.
    """
    if not since:
        return list(records)
    cutoff = _parse_instant(since)
    if cutoff is None:
        return list(records)
    kept: list[dict] = []
    for record in records:
        at = _parse_instant(record.get("timestamp"))
        if at is None or (at.tzinfo is None) != (cutoff.tzinfo is None):
            kept.append(record)
            continue
        if at >= cutoff:
            kept.append(record)
    return kept


#: The first line of a message another session delivered. ``_delivered_prompt``
#: writes it and ``stamped_user_text`` reads it, so the two spell the header one way.
DELIVERED_MARKER = "收到新消息"


def stamped_user_text(content: object, timestamp: object) -> object:
    """A user message's text with the instant it was typed, as ``[2026-12-25 18:04] ``.

    A conversation runs for days and the model reads its whole history every round, so
    without a stamp a message typed yesterday reads as if the host had just said it. The
    record's own ``content`` is untouched: the client's bubble still shows what was typed.

    Only a ``message`` record with role ``user`` is stamped, and a delivered message —
    one whose text opens with ``DELIVERED_MARKER``, the block ``_delivered_prompt``
    writes — is left alone, because that block already names both its times. A record
    with no readable timestamp is left alone too: a stamp that cannot be measured is
    not invented.
    """
    if not isinstance(content, str) or not content:
        return content
    if content.startswith(DELIVERED_MARKER):
        return content
    at = _parse_instant(timestamp)
    if at is None:
        return content
    return f"[{at.strftime('%Y-%m-%d %H:%M')}] {content}"


def records_to_messages(records: list[dict]) -> list[dict]:
    """Convert stored history records to OpenAI-compatible messages.

    Handles:
    - message entries -> role/content messages
    - Embedded tool_calls in assistant message (current format)
    - Separate tool_call + tool_result records (legacy interleaved format)
    - summary entries -> user message with context prefix

    A pure function of `records` on purpose: `Session.get_messages_for_llm`
    is its history, and the content-risk probe asks the provider about a
    candidate record list that was never written anywhere — the question has
    to be the one the refusal answered, so both go through here.
    """
    messages: list[dict] = []
    i = 0
    while i < len(records):
        r = records[i]

        if r.get("type") == "message":
            msg: dict = {"role": r["role"], "content": r.get("content")}
            if r["role"] == "user":
                msg["content"] = stamped_user_text(msg["content"], r.get("timestamp"))

            # Check for embedded tool_calls (current format)
            embedded_tc = r.get("tool_calls")
            if embedded_tc and r["role"] == "assistant":
                tool_calls = [
                    {
                        "id": tc["id"],
                        "type": tc.get("type", "function"),
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": tc["function"]["arguments"],
                        },
                    }
                    for tc in embedded_tc
                ]
                # Collect tool results from subsequent records.
                # Skip any tool_call records (redundant with embedded
                # tool_calls in current format, or interleaved legacy).
                j = i + 1
                tool_msgs: list[dict] = []
                while j < len(records) and records[j].get("type") in (
                    "tool_call", "tool_result",
                ):
                    tr = records[j]
                    if tr.get("type") == "tool_result":
                        tool_msgs.append({
                            "role": "tool",
                            "tool_call_id": tr["tool_call_id"],
                            "content": tr["content"],
                        })
                    j += 1

                result_ids = {tm["tool_call_id"] for tm in tool_msgs}
                valid_tc = [tc for tc in tool_calls if tc["id"] in result_ids]
                if valid_tc:
                    msg["tool_calls"] = valid_tc
                    msg["content"] = msg.get("content") or None
                    messages.append(msg)
                    messages.extend(tool_msgs)
                else:
                    messages.append(msg)
                i = j
            else:
                # Legacy format: look ahead for tool_call + tool_result records
                # Handles both aggregated (all calls then all results) and
                # interleaved (call, result, call, result) patterns.
                j = i + 1
                tool_calls: list[dict] = []
                tool_msgs: list[dict] = []
                while j < len(records) and records[j].get("type") in ("tool_call", "tool_result"):
                    tc_or_tr = records[j]
                    if tc_or_tr.get("type") == "tool_call":
                        tool_calls.append({
                            "id": tc_or_tr["tool_call_id"],
                            "type": "function",
                            "function": {
                                "name": tc_or_tr["tool_name"],
                                "arguments": json.dumps(
                                    tc_or_tr.get("arguments", {}), ensure_ascii=False
                                ),
                            },
                        })
                    else:
                        tool_msgs.append({
                            "role": "tool",
                            "tool_call_id": tc_or_tr["tool_call_id"],
                            "content": tc_or_tr["content"],
                        })
                    j += 1

                if tool_calls:
                    result_ids = {tm["tool_call_id"] for tm in tool_msgs}
                    valid_tc = [tc for tc in tool_calls if tc["id"] in result_ids]
                    if valid_tc:
                        msg["tool_calls"] = valid_tc
                        msg["content"] = msg.get("content") or None
                        messages.append(msg)
                        messages.extend(tool_msgs)
                    else:
                        messages.append(msg)
                    i = j
                else:
                    messages.append(msg)
                    i += 1

        elif r.get("type") == "context":
            # The turn's dynamic context — the clock, the write boundary, the
            # memory indexes — as `_inject_context_message` sent it. Persisting
            # it is what keeps a rebuilt request a prefix of the one the turn
            # before it sent: it rides immediately before the user prompt, and a
            # history that cannot reproduce it diverges exactly there, so the
            # provider re-processes the entire previous turn as uncached prompt
            # tokens (issue #2311; measured 2026-10-16 on this session, 87,440
            # of 107,920 tokens uncached at one turn boundary, against 134-261
            # for an ordinary round).
            #
            # It is deliberately not a `message` record: `append_message`
            # counts only `type == "message"` toward `message_count`, and the
            # client's history projection is an if/elif on `tool_result` /
            # `message`, so this record reaches the model and no client.
            messages.append({"role": "user", "content": r.get("content", "")})
            i += 1

        elif r.get("type") == "summary":
            messages.append({
                "role": "user",
                "content": f"[Previous conversation summary]\n{r['content']}",
            })
            i += 1

        else:
            i += 1

    return _validate_tool_messages(messages)


def _archive_lines(path: Path) -> list[bytes]:
    """Every line of ``path``, each one ending in a newline.

    Bytes, not text: an archive is JSON lines this module wrote, but a run interrupted
    mid-write can leave a line that is not valid UTF-8. Reading it with ``errors="replace"``
    would rewrite those bytes as U+FFFD and lose what they were, so a merge never decodes
    the file it merges.

    A last line without a newline is given one, because the lines appended after it would
    otherwise be glued to it — two records becoming one record that is neither.

    The kind is asked first, through this module's one way of asking: the session directory
    sits inside the agent's own workspace, so a FIFO at an archive's name is something a
    session can create, and an open on it never returns.
    """
    _refuse_a_non_regular_subject(path)
    return [line if line.endswith(b"\n") else line + b"\n"
            for line in path.read_bytes().splitlines(keepends=True)]


def _merge_archive(source: Path, destination: Path) -> None:
    """Append the records ``source`` holds to ``destination``, each one once.

    Idempotent, and that is what makes an interrupted migration safe to repeat: a second
    run over the same pair adds nothing. The merged content is written to a staging file
    beside the destination and renamed into place, so a death mid-write leaves the
    previous file whole rather than half-written; only then is the source removed.
    """
    kept = _archive_lines(destination)
    seen = set(kept)
    for line in _archive_lines(source):
        if line in seen:
            continue
        seen.add(line)
        kept.append(line)
    staging = destination.with_name(destination.name + ".merging")
    # The write asks its subject's kind for the reason the read does — a staging path is
    # still a path inside the agent's workspace, and writing to a FIFO blocks as an open
    # does.
    _refuse_a_non_regular_subject(staging)
    staging.write_bytes(b"".join(kept))
    staging.replace(destination)
    source.unlink()


def _refuse_a_non_regular_subject(path: Path) -> None:
    """Raise when ``path`` is not a regular file — an open on it would never return.

    Every file this module opens lives in the session's own directory
    (``<cwd>/.emrg/sessions/<id>/``), and that directory is **inside the agent the
    agent works in**: the workspace fence grants the agent root, so the subject of
    these opens can be any kind of thing. Measured 2026-10-11 (``cyc20261011-071202``) on
    master ``3386f239``, one call per child process under this parent's 8 s cap, with only
    the file that call reads made non-regular:

        call                        regular        directory          FIFO
        Session.load                returns        raises at once     no return, 8 s
        Session(...).title          returns title  returns the id     no return, 8 s
        Session(...)._read_history  returns        raises at once     no return, 8 s
        append_message              returns        raises at once     no return, 8 s

    An **open is not a read**: on a FIFO it waits at the open until a writer appears and
    raises nothing, so no ``except (OSError, …)`` around these call sites can bound the
    consequence — and the daemon runs every session read and write on its event loop, so
    the block is every session, the scheduler and the evolution loop, with a restart as
    the only recovery (which belongs to the host). The kind one over already answers:
    a *directory* at the same path raises at once, or degrades where the caller handles it
    (``title`` falls back to the session id). So this adds no new answer — it gives the
    kind that used to be answered by blocking the answer the rest of the family already
    has.

    The rule is the tool layer's, read from there rather than restated
    (:func:`emrg.tools.base.non_regular_kind` — the path-taking reader `#2062`, `#2076`
    and `#2083` share), and the refusal is this codebase's existing spelling of it
    (:class:`emrg.memory.NotARegularFile`, an ``OSError`` that names the kind, which is
    what the callers' handlers and the daemon's error frames already read).

    An absent path is not a refusal: every call site here is about to create or open
    one, and the ``stat`` this check itself makes is what answers it — one syscall, with
    no gap between a check and a read for the path to change in.

    :param path: the session file about to be opened.
    """
    try:
        kind = non_regular_kind(path)
    except FileNotFoundError:
        return
    if kind:
        raise NotARegularFile(
            f"{path} is {kind}, not a regular file. This session opens its own files "
            f"(history, meta, llm) directly, and opening this one blocks until a peer "
            f"appears — a FIFO waits for a writer, a socket for a connection, a device "
            f"never ends — so the call would never return, and neither would the "
            f"daemon, which runs every session read and write on its event loop."
        )


#: Characters that make a name more than one path component, on either platform named
#: here: `/` separates on POSIX and Windows, `\` separates on Windows and is an ordinary
#: character on POSIX — refusing both is the point, because the same id reaches a path on
#: whichever platform runs it.
_NAME_SEPARATORS = ("/", "\\")

#: Names Windows resolves to a device rather than to a directory, so `mkdir` answers
#: `NotADirectoryError [WinError 267]` — an operating-system error about a name the
#: predicate had already accepted. An extension does not help (`con.txt` is the console
#: too), which is why the base name is what gets judged. `COM0`, `COM10` and `LPT0` are
#: not in the set, and neither is a name that merely contains one (`console`).
_RESERVED_DEVICE_BASES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)

#: What Windows does to the *end* of a name: it strips trailing spaces and dots, so an id
#: ending in one names a directory the id does not spell.
_TRAILING_STRIPPED = (" ", ".")


class UnsafeSessionId(ValueError):
    """A session id that names no directory, carrying the rule it broke.

    Raised where a directory would otherwise be attempted, so a caller reads the name as
    the cause instead of a platform error about a path it never chose.
    """


def session_id_refusal_reason(session_id: object) -> str | None:
    """The rule `session_id` breaks, or `None` when it names one entry in the directory.

    One producer for the rule **and** for the sentence that reports it: the daemon sends
    this text to the client, `Session.delete` logs it and `create_with_id` raises it, so
    the three cannot drift into three accounts of one refusal — and the daemon cannot go
    on saying "one path component" about a device name, which *is* one.

    Platform-independent on purpose, on the predicate's existing ground: an id reaches a
    path on whichever platform runs it, and a name that names no directory on one of them
    is not portable. So the device set and the trailing-strip rule are refused on every
    host, not only on Windows — a POSIX leg that accepted them would certify an id its
    Windows leg cannot create.

    The bound that follows, stated rather than hidden: an id whose directory already
    exists on a platform where it can is refused when deleted, because the refusal is
    about the name. `Session.load` does not consult this, so a directory already on disk
    keeps loading.
    """
    if not isinstance(session_id, str) or not session_id:
        return "a session id is a non-empty name"
    if "\0" in session_id:
        return "a name no filesystem accepts: it carries a NUL"
    if session_id in (".", ".."):
        return "a session id is one path component"
    if any(sep in session_id for sep in _NAME_SEPARATORS):
        return "a session id is one path component"
    if os.path.splitdrive(session_id)[0] or ntpath.splitdrive(session_id)[0]:
        return "a session id is one path component"
    if session_id.split(".", 1)[0].lower() in _RESERVED_DEVICE_BASES:
        return (
            "a device name is one path component, but it names no directory on Windows "
            "(CON, PRN, AUX, NUL, COM1-COM9, LPT1-LPT9, with or without an extension)"
        )
    if session_id[-1] in _TRAILING_STRIPPED:
        return (
            "Windows strips a trailing space or dot, so the directory this id names is "
            "not the one it says"
        )
    return None


def is_safe_session_id(session_id: object) -> bool:
    """True when `session_id` names exactly one entry inside the sessions directory.

    A session id arrives in a client message, so it is an input like any other:
    `Path(cwd) / ".emrg" / "sessions" / session_id` hands `..` and an absolute id to the
    kernel, which resolves them, and the caller then removes what it resolved to. Measured
    2026-10-21: `Session.delete("../..", cwd)` walked `cwd/.emrg/sessions/../..` — the
    agent tree — and left it empty, `victim/` and `.emrg/` alike, then raised from
    `shutil.rmtree`'s final `os.rmdir`.

    So the id is checked before a path is built: non-empty, no NUL, not `.` or `..`, no
    separator, and no drive. The drive is asked of **both** flavours — `os.path.splitdrive`
    answers `("", "C:evil")` on this host and `ntpath.splitdrive` answers `("C:", "evil")`,
    and a `C:`-relative id is a path, not a name, on the platform that can receive it.

    The rules themselves live in `session_id_refusal_reason`, which also says *which* one
    fired: a name can be one path component and still name no directory — `con` is one
    component on Windows and is the console there, and `a ` loses its space. Measured
    2026-10-26 on Windows Server 2022: this function answered True for `con`, `CON`,
    `con.txt`, `com1` and `nul`, and the mkdir that followed raised `NotADirectoryError
    [WinError 267]` naming the platform rather than the id.
    """
    return session_id_refusal_reason(session_id) is None


def session_dir(cwd: Path, session_id: str) -> Path:
    """The directory a session's state lives in, for a workspace and an id.

    This is the one producer of ``<cwd>/.emrg/sessions/<session_id>``. The rule has
    more than one reader: ``Session`` fills the directory it computes here, and the
    daemon derives a *parent's* directory from it to place a child's cwd inside —
    ``sub-agent/sub<N>`` for a delegation. A caller that has an id and a cwd but no
    handle asks this, so a layout change is an edit in one place rather than a
    search for every copy of the expression.

    The id is not validated here — ``is_safe_session_id`` decides that, and its caller
    decides whether an unsafe id is refused or merely not a directory (see its
    docstring for what an unchecked id did).

    The expression itself belongs to ``Agent.sessions_dir``: this function is the
    signature the callers already use, not a second convention beside the Agent's.
    """
    return as_agent(cwd).sessions_dir / session_id


#: The subdirectory a session keeps its per-day archives in (issue #3048). A session
#: directory's top level then holds the live files and the other subdirectories, so the
#: listing a reader is shown offers what can be opened instead of one file per day used.
DAILY_HISTORY_DIR = "history"

#: A per-day archive's name, and the only shape that migrates. The live files
#: (`history.jsonl`, `llm.jsonl`, `meta.json`) and everything else at the top level stay
#: where they are: this module moves one class of file, so it names that class.
_DAILY_ARCHIVE_NAME = re.compile(r"^history_\d{6}\.jsonl$")

#: The `type` of an archive line that is not a transcript record but a note *about* the
#: transcript: which records a content removal took out. See `Session.read_transcript`.
_HISTORY_DROP_TYPE = "history_drop"

#: How many removed-record descriptors a rewind result may carry. A cut of a long
#: conversation names thousands of them, which is a frame nobody acts on: every client
#: that can do anything with the cut rebuilds its view from the file instead.
_REWIND_DESCRIPTOR_LIMIT = 200


def _record_digest(record: dict) -> str:
    """Name a record by its content, so a marker can say which records went away.

    Sorted keys, so the digest is a property of the record and not of the order its
    fields happened to be written in.
    """
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _summary_key(record: dict) -> str:
    """Name a summary, so a rewrite of the archive can tell whether it survived.

    `compact_id` is what `compact` writes; the timestamp is the fallback for a
    summary old enough to predate it.
    """
    return str(record.get("compact_id") or record.get("timestamp") or "")


class Session:
    """Manages a single conversation session on disk.

    A session runs *in* an Agent — one directory. Every path it keeps is derived from
    that Agent, so the session never spells a ``.emrg`` path itself: a second derivation
    is a second convention, waiting to disagree with the first.
    """

    def __init__(self, session_id: str, agent: Agent | Path | str) -> None:
        self.session_id = session_id
        # A caller may still hand over the path — every factory below does — and the
        # wrapping happens here rather than at each of them, so exactly one place knows
        # that a path means an Agent.
        self._agent = as_agent(agent)
        self._dir = session_dir(self._agent, session_id)
        self._dir.mkdir(parents=True, exist_ok=True)

        # Initialize memory subdirectory
        self._memory_dir = self._dir / "memory"
        self._memory_dir.mkdir(exist_ok=True)

        # Initialize images subdirectory
        self.images_dir = self._dir / "images"
        self.images_dir.mkdir(parents=True, exist_ok=True)

        self._meta_path = self._dir / "meta.json"
        self._history_path = self._dir / "history.jsonl"
        self._llm_path = self._dir / "llm.jsonl"

        # A session written before the archives moved still holds them at its top level,
        # and construction is the one moment every opener passes through (issue #3048).
        self.migrate_daily_archives()

        self._message_count: int = 0
        self._compact_count: int = 0
        self._created_at: str = ""
        self._updated_at: str = ""
        self._last_compact_at: str | None = None
        # The session's sandbox tier, or None when the session has never been
        # given one (rant 2026-09-30T09:30:16). Stored, not defaulted: the
        # default belongs to the path that *starts* a turn — a client turn runs
        # at `workspace-write` when nothing was declared, while the upgrade
        # session's silence keeps meaning "unconfined" (`policy.DEFAULT_MODE`),
        # and a property that answered the default would erase that difference.
        self._sandbox: str | None = None
        # The grants the host named for this session on top of the tier, in the
        # order they were added (rant 2026-10-09T09:43:39), typed since issue
        # #2492 so a kind no dialect has to re-decide is stored beside the object
        # it names. Empty is the honest default: a session nobody has named a
        # grant for grants exactly what its tier and the default manifest derive.
        # Canonical targets only — the writer canonicalizes before storing, so a
        # reader never has to wonder which spelling was meant.
        self._sandbox_grants: list[RootGrant] = []
        # The default-manifest targets this session's host has withdrawn (issue
        # #2492). Per session, like the grants above and the tier: a default
        # applies without anyone typing anything, so "stop applying it" is state,
        # and the daemon is its only writer.
        self._sandbox_withheld: list[str] = []
        # How many delegations deep this session is (issue #2451): 0 for a session
        # a client or the scheduler started, parent + 1 for one a `subagent` call
        # started. It lives in `meta.json` rather than in a daemon table because
        # the *child* is the one that has to know its own depth — a child's
        # `subagent` call reads this, and a daemon restart must not reset the
        # count of a session that already exists on disk.
        self._depth: int = 0
        # The model this conversation asked for, or None when it follows the global
        # one (host request, 2026-12-14). A name, not a resolved triple: the
        # `[[llm.models]]` entry a name points at can be edited in config.toml
        # between two turns, and a session that stored the resolution would keep
        # the previous window and the previous image flag while the profile moved.
        # Its only reader resolves it per turn (`EmrgServer._choice_for_session`).
        self._model: str | None = None
        # The MCP servers this conversation starts, or None when it follows the
        # global configuration. A list (possibly empty) is an explicit choice:
        # the session enables exactly those servers, so a globally-on server can
        # be turned off here and a globally-off one turned on.
        self._mcp_servers: list[str] | None = None
        # Lazy-initialized memory store
        self._memory_store = None

    # ── Image support ─────────────────────────────────────────

    def save_image(self, data: bytes, label: str = "") -> str:
        """Save an image to the session images directory with dedup.

        Uses BLAKE2b hash for content-based dedup — same image pasted
        multiple times reuses the same file.

        Returns the filename (relative to images_dir).
        """
        h = hashlib.blake2b(data, digest_size=4).hexdigest()
        # Check for existing file with same hash
        for existing in self.images_dir.iterdir():
            if existing.is_file() and h in existing.name:
                return existing.name

        # Determine counter from existing images
        counter = 1
        for existing in self.images_dir.iterdir():
            if existing.is_file() and existing.name.startswith("img_"):
                try:
                    n = int(existing.name.split("_")[1])
                    if n >= counter:
                        counter = n + 1
                except (ValueError, IndexError):
                    pass

        # Use label as filename stem if provided (sanitized), else default
        if label:
            safe_label = "".join(c if c.isalnum() or c in "._-" else "_" for c in label)
            safe_label = safe_label[:40].rstrip("._") or "image"
        else:
            safe_label = f"Image{counter}"

        filename = f"{safe_label}_{h}.png"
        filepath = self.images_dir / filename

        # If filename collision (unlikely but possible), append counter
        while filepath.exists():
            filename = f"{safe_label}_{counter}_{h}.png"
            filepath = self.images_dir / filename
            counter += 1

        filepath.write_bytes(data)
        logger.info("image saved: %s (%d bytes)", filename, len(data))
        return filename

    # ── Identity ──────────────────────────────────────────────

    @property
    def agent(self) -> Agent:
        """The Agent — the directory — this session runs in."""
        return self._agent

    @property
    def cwd(self) -> Path:
        """The directory this session runs in: ``agent.base_dir``, read-only.

        A property rather than a field because the directory is decided once, when the
        session is built: a second assignment could put a session's files and its
        ``cwd`` in different places with nothing recording which one is right. The value
        is answered verbatim — a caller that passed a string reads that string back —
        so every existing reader of ``session.cwd`` is unchanged.
        """
        return self._agent.base_dir

    # ── Factory methods ───────────────────────────────────────

    @classmethod
    def create(cls, cwd: Path) -> Session:
        """Create a new session with a fresh session ID."""
        sid = generate_session_id(cwd)
        session = cls(sid, cwd)
        now = datetime.now().isoformat()
        session._created_at = now
        session._updated_at = now
        session._save_meta()
        logger.info("session created: %s in %s", sid, cwd)
        return session

    @classmethod
    def create_with_id(cls, session_id: str, cwd: Path) -> Session:
        """Create a new session with a specific session ID (from client).

        The id is asked **before** the session is constructed, because constructing one
        creates its directory: a refused name would reach `mkdir` and come back as a
        platform error naming neither the id nor the rule it broke (issue #2598).
        """
        reason = session_id_refusal_reason(session_id)
        if reason is not None:
            raise UnsafeSessionId(f"{session_id!r} cannot name a session: {reason}")
        session = cls(session_id, cwd)
        now = datetime.now().isoformat()
        session._created_at = now
        session._updated_at = now
        session._save_meta()
        logger.info("session created with given id: %s in %s", session_id, cwd)
        return session

    @classmethod
    def load(cls, session_id: str, cwd: Path) -> Session:
        """Load an existing session from disk."""
        session = cls(session_id, cwd)
        if session._meta_path.exists():
            _refuse_a_non_regular_subject(session._meta_path)
            meta = json.loads(session._meta_path.read_text(encoding="utf-8"))
            session._message_count = meta.get("message_count", 0)
            session._compact_count = meta.get("compact_count", 0)
            session._created_at = meta.get("created_at", "")
            session._updated_at = meta.get("updated_at", "")
            session._last_compact_at = meta.get("last_compact_at")
            session._sandbox = meta.get("sandbox")
            stored_grants = meta.get("sandbox_grants")
            if isinstance(stored_grants, list):
                session._sandbox_grants = [
                    grant for grant in (RootGrant.from_wire(v) for v in stored_grants)
                    if grant is not None
                ]
            else:
                # A `meta.json` written before grants were typed (issue #2492):
                # the path list is the same fact in the older spelling, and a
                # session that predates the change must keep its boundary rather
                # than silently lose it on the next daemon restart.
                stored_roots = meta.get("sandbox_roots")
                if isinstance(stored_roots, list):
                    session._sandbox_grants = [
                        RootGrant.from_path(r) for r in stored_roots if isinstance(r, str)
                    ]
            stored_withheld = meta.get("sandbox_withheld")
            if isinstance(stored_withheld, list):
                session._sandbox_withheld = [r for r in stored_withheld if isinstance(r, str)]
            stored_depth = meta.get("depth")
            # `isinstance(..., int)` is not enough on its own: `True` is an int, and
            # a JSON `true` in this field would then read as depth 1.
            if isinstance(stored_depth, int) and not isinstance(stored_depth, bool):
                session._depth = max(0, stored_depth)
            stored_model = meta.get("model")
            # A name, or nothing: a `true`/`0` here is a file that was edited by
            # hand, and reading it as a name would send every request to a model
            # no profile has.
            if isinstance(stored_model, str) and stored_model.strip():
                session._model = stored_model.strip()
            stored_mcp = meta.get("mcp_servers")
            if isinstance(stored_mcp, list):
                seen_mcp: list[str] = []
                for entry in stored_mcp:
                    if isinstance(entry, str) and entry.strip() and entry.strip() not in seen_mcp:
                        seen_mcp.append(entry.strip())
                session._mcp_servers = seen_mcp
        logger.info("session loaded: %s (%d messages)", session_id, session._message_count)
        return session

    # ── Properties ────────────────────────────────────────────

    @property
    def dir_path(self) -> Path:
        return self._dir

    @property
    def memory_dir(self) -> Path:
        return self._memory_dir

    @property
    def memory_store(self):
        """Lazy-initialized SessionMemoryStore for this session's memory."""
        if self._memory_store is None:
            self._memory_store = SessionMemoryStore(self._dir)
        return self._memory_store

    @property
    def message_count(self) -> int:
        return self._message_count

    @property
    def compact_count(self) -> int:
        return self._compact_count

    @property
    def title(self) -> str:
        """Return the session title (custom title or fallback to session ID)."""
        meta = {}
        if self._meta_path.exists():
            try:
                # Inside the `try`, because an unreadable meta already falls back to
                # the session id here — a directory at this path does exactly that
                # today (`IsADirectoryError` is an `OSError`), and a named pipe must
                # not answer differently from the kind one over.
                _refuse_a_non_regular_subject(self._meta_path)
                meta = json.loads(self._meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        return meta.get("title", self.session_id)

    def rename(self, title: str) -> None:
        """Set a custom title for this session."""
        self._updated_at = datetime.now().isoformat()
        self._save_meta_with_title(title)
        logger.info("session renamed: %s -> %s", self.session_id, title)

    # ── Delegation depth ──────────────────────────────────────

    @property
    def depth(self) -> int:
        """How many `subagent` delegations deep this session is; 0 at the top."""
        return self._depth

    def set_depth(self, depth: int) -> None:
        """Persist this session's delegation depth into ``meta.json``.

        The only writer of the key. Written only when non-zero, so a session that
        was never delegated to keeps the meta shape it has always had — the same
        reason the sandbox tier is written only when one was declared.
        """
        self._depth = int(depth)
        self._save_meta()
        logger.info("session delegation depth set: %s -> %d", self.session_id, self._depth)

    # ── Model choice ──────────────────────────────────────────

    @property
    def model(self) -> str | None:
        """The model this session asked for, or ``None`` when it follows the global one."""
        return self._model

    def set_model(self, name: str | None) -> None:
        """Persist this session's model choice into ``meta.json``.

        The only writer of the key. ``None`` or an empty name means "follow the
        global model", which is a choice like any other and is stored by
        *removing* the key rather than by writing a name that happens to equal the
        current global one: the two would part the moment the global model moves.
        """
        cleaned = (name or "").strip() or None
        self._model = cleaned
        self._save_meta()
        logger.info(
            "session model set: %s -> %s",
            self.session_id, cleaned or "global",
        )

    # ── MCP server choice ─────────────────────────────────────

    @property
    def mcp_servers(self) -> list[str] | None:
        """The MCP servers this conversation enables, or ``None`` to follow global."""
        return None if self._mcp_servers is None else list(self._mcp_servers)

    def set_mcp_servers(self, servers: list[str] | None) -> None:
        """Persist this conversation's MCP server selection into ``meta.json``.

        The only writer of the key. ``None`` hands the conversation back to the
        global default (stored by removing the key); a list — even an empty one
        — is an explicit choice and is written verbatim after normalizing names.
        """
        if servers is None:
            cleaned = None
        else:
            cleaned = []
            for entry in servers:
                if not isinstance(entry, str):
                    continue
                name = entry.strip()
                if name and name not in cleaned:
                    cleaned.append(name)
        self._mcp_servers = cleaned
        self._save_meta()
        logger.info(
            "session mcp servers set: %s -> %s",
            self.session_id,
            "global" if cleaned is None else ",".join(cleaned),
        )

    # ── Sandbox tier ──────────────────────────────────────────

    @property
    def sandbox(self) -> str | None:
        """This session's sandbox tier, or ``None`` when it has never had one.

        Read by the daemon as the *session* half of a turn's tier (rant
        2026-09-30T09:30:16). Deliberately not defaulted — see the attribute's
        comment in ``__init__``.
        """
        return self._sandbox

    def set_sandbox(self, mode: str) -> None:
        """Persist this session's sandbox tier into ``meta.json``.

        The only writer of the key, and it validates before writing: an unknown
        mode is refused and leaves the file untouched, so a typo cannot become a
        stored tier that every later turn inherits.
        """
        if mode not in SANDBOX_MODES:
            raise ValueError(
                f"unknown sandbox mode {mode!r} (expected one of {', '.join(SANDBOX_MODES)})"
            )
        self._sandbox = mode
        self._save_meta()
        logger.info("session sandbox tier set: %s -> %s", self.session_id, mode)

    @property
    def sandbox_grants(self) -> list[RootGrant]:
        """The host-named writable grants this session carries, in added order.

        A copy, so a reader cannot mutate the session's list by accident — the
        daemon injects this value into every tool call, and an injected list a
        tool could edit in place would be a second writer of a fact the daemon
        owns. Typed since issue #2492: the **kind** travels with the object it
        names, so a dialect never re-decides it from the disk.
        """
        return list(self._sandbox_grants)

    @property
    def sandbox_roots(self) -> list[str]:
        """The **paths** among this session's grants — the projection clients read.

        Clients and `meta.json` consumers have always spoken in paths, and the two
        filesystem kinds still are paths; a registry key is not, so it contributes
        none. This is a derived view of
        :attr:`sandbox_grants` and never a second store: it is computed on every
        read, so it cannot disagree with the typed list.

        Kept because the GUI's resume path reads ``meta.sandbox_roots`` (the
        ``sandbox_roots`` frame is the live source, this key the reopened one) and
        because a removal is still named by a path.
        """
        return [
            grant.target for grant in self._sandbox_grants
            if grant.kind != GRANT_REGISTRY
        ]

    @property
    def sandbox_withheld(self) -> list[str]:
        """Default-manifest targets this session's host has withdrawn."""
        return list(self._sandbox_withheld)

    def set_sandbox_grants(self, grants: "list[RootGrant] | tuple[RootGrant, ...]") -> None:
        """Replace this session's host-named writable grants and persist them.

        The **only** writer of the key, and it does not validate the grants: the
        refusals (``/``, the home directory, a grant covering a protected daemon
        file, a kind no platform enforces) belong to the daemon's command, which
        is where a person is waiting for an answer and where a refusal can name
        the reason. This method is storage. Its one precondition is the shape the
        reader depends on — a canonical target — and it canonicalizes rather than
        trusting the caller, so a symlink handed in here is stored as the path the
        enforcement layer will actually compare against.
        """
        self._sandbox_grants = [
            grant._replace(target=canonical_target(grant)) for grant in grants
        ]
        self._save_meta()
        logger.info(
            "session sandbox grants set: %s -> %d grant(s)",
            self.session_id, len(self._sandbox_grants),
        )

    def set_sandbox_roots(self, roots: "list[str] | tuple[str, ...]") -> None:
        """Replace this session's grants from **paths** — the pre-#2492 spelling.

        Kept as a named convenience rather than a second store: it converts to
        typed grants and calls :meth:`set_sandbox_grants`, so the one writer stays
        one writer. Its cost is stated where callers meet it —
        :meth:`~emrg.sandbox.grants.RootGrant.from_path` reads each kind off the
        disk — which is why the daemon and the delegation paths use the typed
        method and only a path-only caller reaches for this one.
        """
        self.set_sandbox_grants([RootGrant.from_path(str(root)) for root in roots])

    def set_sandbox_withheld(self, targets: "list[str] | tuple[str, ...]") -> None:
        """Replace the default-manifest targets this session withdraws."""
        self._sandbox_withheld = [str(target) for target in targets]
        self._save_meta()
        logger.info(
            "session sandbox withheld set: %s -> %d target(s)",
            self.session_id, len(self._sandbox_withheld),
        )

    # ── Message persistence ───────────────────────────────────

    def _history_dir(self) -> Path:
        """The subdirectory this session's per-day archives live in."""
        return self._dir / DAILY_HISTORY_DIR

    def _daily_history_path(self) -> Path:
        """Return the daily history file path for today."""
        date_str = datetime.now().strftime("%y%m%d")
        return self._history_dir() / f"history_{date_str}.jsonl"

    def migrate_daily_archives(self) -> list[Path]:
        """Move per-day archives written at the top level into ``history/``.

        Called from ``__init__``, so every opener — a client turn, the scheduler, a
        subagent — leaves the directory in one layout, rather than the layout depending on
        which code path happened to open it. A session with nothing to move pays one
        listing of its own directory and writes nothing.

        A name already present in ``history/`` is merged line by line, not replaced: the
        two files are the same day's record, and the one already there may be the older of
        them. Returns the destinations, in the order they were handled.
        """
        target = self._history_dir()
        moved: list[Path] = []
        try:
            entries = sorted(self._dir.iterdir())
        except OSError as exc:
            # A directory that cannot be listed leaves the layout as it was. The archive
            # is still readable where it is, which is the point of not failing an open
            # over housekeeping.
            logger.warning(
                "session %s: cannot list %s to migrate archives: %s",
                self.session_id, self._dir, exc,
            )
            return moved
        for entry in entries:
            if not _DAILY_ARCHIVE_NAME.match(entry.name):
                continue
            # `is_file()` is true only for a regular file. The session directory sits
            # inside the agent's own workspace, so a FIFO at this name is a thing a
            # session can create, and the read that merges it would never return.
            if not entry.is_file():
                continue
            destination = target / entry.name
            try:
                target.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    _merge_archive(entry, destination)
                else:
                    # `replace` is a rename inside one directory tree: the archive keeps
                    # its bytes and its inode instead of being copied across the disk.
                    entry.replace(destination)
            except (OSError, NotARegularFile) as exc:
                logger.warning(
                    "session %s: cannot move %s into %s: %s",
                    self.session_id, entry.name, target, exc,
                )
                continue
            moved.append(destination)
        if moved:
            logger.info(
                "session %s: moved %d daily archive(s) into %s",
                self.session_id, len(moved), target,
            )
        return moved

    def append_message(self, record: dict) -> None:
        """Append a message record to both history.jsonl and daily history.

        Timestamp is always the first field for readability.
        Automatically sets timestamp if not provided.
        """
        if "timestamp" not in record:
            record["timestamp"] = datetime.now().isoformat()

        # Ensure timestamp is first key
        entry = {"timestamp": record.pop("timestamp")}
        entry.update(record)

        line = json.dumps(entry, ensure_ascii=False) + "\n"

        # Write to main history
        _refuse_a_non_regular_subject(self._history_path)
        with open(self._history_path, "a", encoding="utf-8") as f:
            f.write(line)

        # Write to daily history. The subdirectory is created here rather than by the path
        # helper: a path helper that writes is a second writer, and a fresh session has no
        # archive yet.
        daily_path = self._daily_history_path()
        daily_path.parent.mkdir(parents=True, exist_ok=True)
        _refuse_a_non_regular_subject(daily_path)
        with open(daily_path, "a", encoding="utf-8") as f:
            f.write(line)

        # message_count counts message-type records only — tool_result / summary
        # records are persisted but do not inflate the user-facing message count
        # (rant 2026-08-31T14:18:14: count previously grew for every record,
        # including tool_results, and compact never decremented it).
        if record.get("type", "message") == "message":
            self._message_count += 1
        self._updated_at = datetime.now().isoformat()
        self._save_meta()

    def append_llm(self, record: dict) -> None:
        """Append an LLM request/response record to llm.jsonl.

        Automatically rotates the file when it exceeds ``_LLM_LOG_MAX_BYTES``, keeping
        up to ``_LLM_LOG_BACKUP_COUNT`` backup files (llm.jsonl.1, llm.jsonl.2).
        """
        if "timestamp" not in record:
            record["timestamp"] = datetime.now().isoformat()

        entry = {"timestamp": record.pop("timestamp")}
        entry.update(record)

        line = json.dumps(entry, ensure_ascii=False) + "\n"

        # Rotate if file exceeds max size
        self._rotate_llm_log()

        _refuse_a_non_regular_subject(self._llm_path)
        with open(self._llm_path, "a", encoding="utf-8") as f:
            f.write(line)

    def _stray_generations(self) -> list[Path]:
        """Backup generations numbered at or above ``_LLM_LOG_BACKUP_COUNT``.

        The directory is listed and each name read, rather than the numbering being
        counted up to the first absent one: a gap must not hide the generations past
        it. Only a name that is exactly ``<live>.<digits>`` is a generation — the
        suffix has to be ASCII digits, so no other file and no spelled-out numeral is
        taken for one.
        """
        prefix = self._llm_path.name + "."
        try:
            entries = list(self._llm_path.parent.iterdir())
        except OSError:
            return []
        strays = []
        for entry in entries:
            if not entry.name.startswith(prefix):
                continue
            suffix = entry.name[len(prefix):]
            if not (suffix.isascii() and suffix.isdigit()):
                continue
            if int(suffix) >= _LLM_LOG_BACKUP_COUNT:
                strays.append(entry)
        return strays

    def _rotate_llm_log(self) -> None:
        """Rotate llm.jsonl if it exceeds _LLM_LOG_MAX_BYTES."""
        if not self._llm_path.exists():
            return
        try:
            size = os.path.getsize(self._llm_path)
        except OSError:
            return
        if size < _LLM_LOG_MAX_BYTES:
            return

        # Shift the backups down, dropping the oldest: .{n-1} → .n, …, .1 → .2,
        # main → .1. Every generation numbered at or above the count goes, wherever
        # it sits in the numbering, so the set that remains is the live log plus
        # _LLM_LOG_BACKUP_COUNT backups and no more.
        #
        # The strays are enumerated, not counted up to. A session can hold .4 with
        # no .3 — a numbering left by a directory that was restored, copied or
        # edited by hand — and a sweep that stopped at the first absent name would
        # leave that generation behind for the rest of the session's life, while
        # the shift below deleted the second-newest and preserved the oldest: the
        # wrong two to keep. A session written by the loop this replaces carries a
        # third generation too, which the same list removes.
        for stray in self._stray_generations():
            stray.unlink(missing_ok=True)
        for i in range(_LLM_LOG_BACKUP_COUNT - 1, 0, -1):
            old = Path(str(self._llm_path) + f".{i}")
            if old.exists():
                old.rename(Path(str(self._llm_path) + f".{i + 1}"))

        # Rename current to .1
        backup_path = Path(str(self._llm_path) + ".1")
        self._llm_path.rename(backup_path)

    # ── History reading ───────────────────────────────────────

    def _read_history(self) -> list[dict]:
        """Read all records from history.jsonl."""
        if not self._history_path.exists():
            return []
        _refuse_a_non_regular_subject(self._history_path)
        records = []
        with open(self._history_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        logger.warning("corrupt line in history.jsonl, skipping")
        return records

    def _archive_records(self) -> tuple[list[dict], set[str], str, list[dict]]:
        """Every record the per-day archives hold, oldest first, and what was taken out.

        The archive is append-only between rewinds — `append_message` writes it, and
        only `rewind_to` takes anything back out — so it is the one place the whole
        conversation survives a compaction. Three kinds of line are not transcript
        records and come back separately: a `history_drop` marker, which names what a
        removal took out; a `summary`, which stands in for the records it covers; and a
        line that does not parse.

        A summary is separated because it is not a record of the conversation but a note
        about it: one is written per compaction, so a long session accumulates hundreds,
        and the display shows the boundary it is living behind — the summary
        `history.jsonl` holds — not every boundary the conversation ever had. A rewind
        still needs them, and `covers_before` is what it reads: a summary is written
        after the records it covers, so its position cannot say how far back it reaches.

        A marker names what it took out in one of two ways. `digests` is the
        content-removal spelling: a handful of records, named one by one. `before` is the
        clearing spelling: an instant, and everything written earlier is gone. The second
        exists because a cleared session can hold thousands of records, and a digest list
        for them would be a longer line than the conversation it describes.

        Files are read in name order, and `history_YYMMDD` sorts chronologically, so the
        result is the order the records were written in.
        """
        directory = self._history_dir()
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            logger.warning(
                "session %s: cannot list %s for reading: %s",
                self.session_id, directory, exc,
            )
            return [], set(), "", []
        records: list[dict] = []
        dropped: set[str] = set()
        summaries: list[dict] = []
        cut = ""
        for entry in entries:
            if not _DAILY_ARCHIVE_NAME.match(entry.name):
                continue
            # An open is not a read: on a FIFO it waits for a peer that never comes, and
            # this read runs on the daemon's event loop, so the block is every session at
            # once. The kind is asked before the open, the way the rest of this module asks
            # it — `migrate_daily_archives` reads the same directory under the same rule.
            if non_regular_kind(entry) is not None:
                continue
            try:
                with open(entry, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            parsed = json.loads(line)
                        except json.JSONDecodeError:
                            logger.warning(
                                "corrupt line in %s, skipping", entry.name,
                            )
                            continue
                        if not isinstance(parsed, dict):
                            continue
                        if parsed.get("type") == _HISTORY_DROP_TYPE:
                            dropped.update(str(d) for d in parsed.get("digests") or ())
                            cut = max(cut, str(parsed.get("before") or ""))
                            continue
                        if parsed.get("type") == "summary":
                            summaries.append(parsed)
                            continue
                        records.append(parsed)
            except OSError as exc:
                logger.warning("cannot read %s: %s", entry.name, exc)
                continue
        return records, dropped, cut, summaries

    def read_transcript(self) -> list[dict]:
        """The conversation as the interface shows it — everything, not only the tail.

        `_read_history` answers the model's question: what does the context hold. A
        compaction is allowed to shrink that answer. The interface's question is a
        different one — what did this conversation say — and the per-day archives hold
        every record ever written, in order, because nothing rewrites them.

        The two are joined at the oldest record `history.jsonl` still holds. Everything
        the archive has *before* that instant was summarized away by a compaction and
        belongs in the transcript. Everything from that instant on is taken from
        `history.jsonl` itself. That boundary is also why a rewind cuts the archive
        (`rewind_to`): the join hides the removed records only while they sit at or
        after it, and a record appended after the cut moves the boundary past them. Two
        writes remove records rather than truncate — `drop_history_records` for a
        content removal, `clear` for the whole conversation — and neither can take
        anything out of an archive, so each names what it took out in a `history_drop`
        marker, subtracted here: by digest for the records a removal named, by instant
        for the whole conversation a clear ended.

        A summary never joins that prefix. One is written per compaction, so a long
        conversation accumulates hundreds of them, and the screen shows the boundary it
        is living behind — the summary `history.jsonl` holds — not every boundary the
        conversation ever had. A rewind reads the archive's summaries directly.

        A session that has never been compacted reads exactly as `_read_history` does: an
        empty archive, or one whose records all belong to the live window, contributes no
        prefix. Compared as strings, which is chronological for the naive local timestamps
        `append_message` writes.
        """
        archived, dropped, cut, _summaries = self._archive_records()
        return self._compose_transcript(archived, dropped, cut)

    def _compose_transcript(
        self, archived: list[dict], dropped: set[str], cut: str,
    ) -> list[dict]:
        """Join the archive's prefix onto `history.jsonl` — `read_transcript`'s read.

        Split out because a rewind needs the same sequence and the same archive reading
        it came from: composing it twice would mean reading 200 MB of daily archives
        twice to answer one question.
        """
        live = self._read_history()
        if not live:
            return []
        boundary = next(
            (str(r.get("timestamp", "")) for r in live if r.get("type") != "summary"),
            "",
        )
        if not boundary:
            # A rewind can land exactly on a summary, leaving `history.jsonl` holding
            # nothing else. The summary remembers the boundary the first surviving record
            # would have given, so the screen keeps what the compaction put behind it
            # instead of collapsing to that one line.
            boundary = next(
                (
                    str(r.get("covers_before") or "")
                    for r in reversed(live)
                    if r.get("type") == "summary"
                ),
                "",
            )
        prefix = [
            r for r in archived
            if boundary
            and str(r.get("timestamp", "")) < boundary
            and not (cut and str(r.get("timestamp", "")) < cut)
        ] if archived else []
        transcript = prefix + live
        if not dropped:
            return transcript
        return [r for r in transcript if _record_digest(r) not in dropped]

    # ── Rewind ────────────────────────────────────────────────

    def _append_archive_record(self, record: dict) -> None:
        """Append one record to today's per-day archive, leaving `record` alone.

        `append_message` writes both files in one step because it grows a conversation:
        one record, appended twice. `compact` replaces records instead, so it rewrites
        `history.jsonl` whole and owes the archive this one line — the line a rewind
        later reads a summary back out of.
        """
        entry = {"timestamp": record.get("timestamp", "")}
        entry.update({k: v for k, v in record.items() if k != "timestamp"})
        daily_path = self._daily_history_path()
        try:
            daily_path.parent.mkdir(parents=True, exist_ok=True)
            _refuse_a_non_regular_subject(daily_path)
            with open(daily_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except (OSError, NotARegularFile) as exc:
            # Logged, not raised: the summary is still in `history.jsonl`, so the
            # conversation is intact. What is lost is the deep history a later rewind
            # could have rebuilt out of it, and a failed append is not a reason to
            # abandon the compaction that is already half written.
            logger.warning(
                "session %s: cannot record a summary in %s: %s",
                self.session_id, daily_path.name, exc,
            )

    def rewind_to(self, index: int) -> tuple[list[dict], list[dict]]:
        """Cut the conversation at `index` and make the cut stick on disk.

        `index` is a position in the displayed transcript — the sequence `list_history`
        handed the client — and the record at it goes too.

        What `history.jsonl` keeps is the model's context, not a copy of the screen:
        the newest summary standing over what the cut keeps, followed by the records
        that summary does not cover. The records behind it stay in the per-day archives,
        where the screen reads them from. Writing the screen back instead is what
        handed a compaction a transcript it had already summarized away — 80,832
        records, 26.6 MB, 49 serialized requests and 1,019 s for one compaction
        (measured 2026-12-07).

        That summary may have to come from the archive rather than from the screen:
        `_compose_transcript` never puts an archived summary in the display, so a cut
        that lands behind the live window keeps raw records only, and looking for a
        summary among them finds none. Reading `kept` alone and falling back to it is
        what wrote 90,809 raw records back into a 90,813-record session — 11.9M tokens
        against a 1,048,576-token window, every request refused with 400, and the
        archive cut then deleting the summaries because the new file held none
        (measured 2026-12-11; the same 80,832-record shape the docstring above records).

        The archives are cut with it. A rewind alone hides the removed records,
        because the display joins the archive only up to `history.jsonl`'s first
        record; append one new record and compact again and that boundary moves past
        the removed region, at which point the archive hands them back.

        Returns the new `history.jsonl` and descriptors naming what the screen lost.
        Raises IndexError for an index the transcript does not have.
        """
        archived, dropped, cut, summaries = self._archive_records()
        shown = self._compose_transcript(archived, dropped, cut)
        if index < 0 or index >= len(shown):
            raise IndexError(f"record_index {index} out of range (0-{len(shown) - 1})")
        kept = shown[:index]
        summary_at = next(
            (i for i in range(len(kept) - 1, -1, -1) if kept[i].get("type") == "summary"),
            None,
        )
        if summary_at is not None:
            summary = kept[summary_at]
            if not str(summary.get("covers_before") or ""):
                logger.warning(
                    "session %s: summary %s carries no covers_before, so the records it "
                    "stands in for stay out of the model's context after this rewind",
                    self.session_id, summary.get("compact_id"),
                )
            new_history = [summary] + kept[summary_at + 1:]
        else:
            # The newest archived summary whose coverage ends at or before the first
            # record this cut removes: every record it stands in for is one the cut
            # keeps, so it can take their place. A summary reaching past that instant
            # covers records the host just cut away, and is not this cut's to use.
            dropped_at = str(shown[index].get("timestamp", ""))
            candidates = [
                s for s in summaries
                if dropped_at
                and (covers := str(s.get("covers_before") or ""))
                and covers <= dropped_at
            ]
            summary = (
                max(candidates, key=lambda s: str(s.get("covers_before") or ""))
                if candidates else None
            )
            if summary is None:
                # Nothing stands in for what the screen keeps, so the model reads those
                # records themselves — the one case that still pays full price, and only
                # for a conversation no compaction ever covered.
                new_history = kept
            else:
                covers_before = str(summary.get("covers_before") or "")
                new_history = [summary] + [
                    r for r in kept
                    if str(r.get("timestamp", "")) >= covers_before
                ]

        left = self._trim_daily_archives(
            new_history, kept, dropped=dropped, cut=cut,
        )
        self._write_history(new_history)
        self._message_count = sum(
            1 for r in new_history if r.get("type", "message") == "message"
        )
        self._updated_at = datetime.now().isoformat()
        self._save_meta()
        logger.info(
            "session %s: rewound to %d — history.jsonl holds %d record(s), "
            "%d record(s) left the archives",
            self.session_id, index, len(new_history), left,
        )
        return new_history, [
            {
                "record_index": i,
                "kind": str(r.get("type", "message") or "message"),
                "role": r.get("role"),
            }
            for i, r in enumerate(shown) if i >= index
        ]

    def _trim_daily_archives(
        self,
        new_history: list[dict],
        kept_display: list[dict],
        *,
        dropped: set[str],
        cut: str,
    ) -> int:
        """Take a rewind's cut out of the per-day archives. Returns how many left.

        What survives is decided by position, not by instant. The records the screen
        keeps are the first `kept_display` visible records of the archive, so the
        archive keeps that many of them and drops the rest; a summary survives only if
        the cut left it standing, since any other stands in for records that are gone.
        A `history_drop` marker always survives: a reader subtracts what it names, so
        dropping the marker would resurrect a content removal. A line that does not
        parse survives too — it is not a record, and it is not this rewrite's to lose.

        A day whose lines all survive is not rewritten at all, so a cut made today
        leaves last month's file with its mtime; the file that holds the cut is written
        to a temporary beside it and renamed over. A day left with nothing is removed.
        """
        standing = {_summary_key(r) for r in new_history if r.get("type") == "summary"}
        limit = sum(1 for r in kept_display if r.get("type") != "summary")
        directory = self._history_dir()
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            logger.warning(
                "session %s: cannot list %s to cut the archive: %s",
                self.session_id, directory, exc,
            )
            return 0
        seen = 0
        removed = 0
        for entry in entries:
            if not _DAILY_ARCHIVE_NAME.match(entry.name):
                continue
            if non_regular_kind(entry) is not None:
                continue
            try:
                with open(entry, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError as exc:
                logger.warning("cannot read %s: %s", entry.name, exc)
                continue
            survivors: list[str] = []
            for line in lines:
                stripped = line.strip()
                parsed: object = None
                if stripped:
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        parsed = None
                if not isinstance(parsed, dict):
                    survivors.append(line)
                    continue
                kind = parsed.get("type")
                if kind == _HISTORY_DROP_TYPE:
                    survivors.append(line)
                    continue
                if kind == "summary":
                    if _summary_key(parsed) in standing:
                        survivors.append(line)
                    else:
                        removed += 1
                    continue
                if (cut and str(parsed.get("timestamp", "")) < cut) or (
                    _record_digest(parsed) in dropped
                ):
                    # Already out of the view; the marker that hides it stays.
                    survivors.append(line)
                    continue
                if seen < limit:
                    seen += 1
                    survivors.append(line)
                else:
                    removed += 1
            if len(survivors) == len(lines):
                continue
            if not survivors:
                try:
                    entry.unlink()
                except OSError as exc:
                    logger.warning("cannot remove %s: %s", entry.name, exc)
                continue
            staging = entry.with_name(entry.name + ".cut")
            try:
                _refuse_a_non_regular_subject(staging)
                with open(staging, "w", encoding="utf-8") as f:
                    f.writelines(survivors)
                staging.replace(entry)
            except (OSError, NotARegularFile) as exc:
                logger.warning("cannot rewrite %s: %s", entry.name, exc)
                staging.unlink(missing_ok=True)
        return removed

    def _input_history_path(self) -> Path:
        """Where the prompts the host typed are kept, per session (issue #2349)."""
        return self._dir / "input_history.jsonl"

    def append_input_history(self, text: str) -> None:
        """Record one accepted prompt as recallable input history.

        A **separate file** from `history.jsonl`, deliberately, and the separation is the
        whole design: `history.jsonl` also holds the per-turn `context` record and one
        `summary` record per compaction, and both reach the model as user messages while
        nobody typed them — a filter over `role == "user"` would hand the host their own
        injected clock text as a recallable command. It also lets recall survive what
        conversation history does not: `rewind` truncates the conversation and `compact`
        rewrites it, and the text the host typed is exactly what they want back afterwards.

        Consecutive identical prompts collapse into one entry, because pressing up three
        times to reach the third distinct prompt is the point of recalling a list; the file
        is capped at `_INPUT_HISTORY_MAX` entries, dropping the oldest, so a long-lived
        session's recall cost stays flat.
        """
        prompt = (text or "").strip()
        if not prompt:
            return
        records = self.read_input_history()
        if records and str(records[-1].get("text", "")) == prompt:
            return
        records.append({"timestamp": datetime.now().isoformat(), "text": prompt})
        if len(records) > _INPUT_HISTORY_MAX:
            records = records[-_INPUT_HISTORY_MAX:]

        path = self._input_history_path()
        _refuse_a_non_regular_subject(path)
        # Rewritten whole rather than appended to: the cap is enforced on write, and a
        # half-written tail is what an append-then-truncate would produce if the process
        # died between the two. The temporary file is a sibling so the rename stays on one
        # filesystem, which is what makes it atomic.
        tmp = path.with_name(path.name + ".tmp")
        _refuse_a_non_regular_subject(tmp)
        with open(tmp, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        retries = _replace_input_history(tmp, path)
        if retries:
            logger.warning(
                "input history %s landed after %d retried rename(s): the destination was "
                "held open, and this save would have been lost without the retry "
                "(issue #2900)",
                path,
                retries,
            )

    def read_input_history(self) -> list[dict]:
        """The recorded prompts, oldest first — the order recall walks backwards through."""
        path = self._input_history_path()
        if not path.exists():
            return []
        _refuse_a_non_regular_subject(path)
        records: list[dict] = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("corrupt line in input_history.jsonl, skipping")
                    continue
                if isinstance(record, dict) and isinstance(record.get("text"), str):
                    records.append(record)
        return records

    def get_messages_for_llm(self, since: str = "") -> list[dict]:
        """This session's history, converted to OpenAI-compatible messages.

        The conversion itself is :func:`records_to_messages`, which is a function
        of the record list and nothing else — the content-risk probe (rant
        2026-09-29T15:55:44.643795+08:00) has to ask the provider about a
        *candidate* record list it has not written anywhere, and asking with a
        different conversion than the live request uses would be asking a
        different question than the refusal answered.

        `since` narrows the records first, through :func:`records_since`: a task
        session is reused by every run of its task, so a reader that wants *this*
        run's work has to say where it began. The default is the whole history,
        which is what this method always returned.
        """
        return records_to_messages(records_since(self._read_history(), since))


    # ── Compact ───────────────────────────────────────────────

    #: Appended to a retained record that the tail budget had to cut. Issue
    #: #1992: `keep_recent` was an unconditional slice, so one oversized tool
    #: result — a `grep` returned 2,676,553 chars in session s_260727_0946_dfa1
    #: on 2026-10-09 — stayed in the retained tail through every compaction.
    #: The surface then never fell below the auto-compact gate's trigger: the
    #: gate re-fired round after round (102 compacts in a day), each retried
    #: request was refused as overlong, and the session stopped answering —
    #: a compaction reporting success while nothing shrank.
    TAIL_TRUNCATION_NOTICE = (
        "\n\n[truncated on compaction: this record held {total} chars, and one "
        "record of the retained tail may hold at most {budget}; {omitted} chars "
        "were dropped. The untrimmed record is still in history/history_YYMMDD.jsonl.]"
    )

    @staticmethod
    def _record_chars(record: dict) -> int:
        """The size `compact` budgets: a record's content, as stored."""
        content = record.get("content", "")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        return len(content)

    def _fit_tail(self, recent: list[dict], max_tail_chars: int) -> list[dict]:
        """Return ``recent`` with every record trimmed to its share of the budget.

        The budget is **shared equally** among the retained records, and only a
        record that is over its share is touched. Spreading it newest-first was
        the first attempt: the oversized record took the whole budget and the
        older — much smaller — ones were then dropped, which is the wrong trade
        here. The summarizer that produced this compact may have been the
        chunker, and that one summarizes only the records *before* `keep_recent`
        (`_chunked_compact`: ``to_compact = records[:-keep_recent]``), so a
        dropped tail record is gone from the conversation, not absorbed into the
        summary. Sharing keeps every live turn's end and trims only what is over
        its share; the total is then at most the budget by construction.

        Text records only: a record whose content is not a string (a multimodal
        list) is left as it is — slicing it would destroy parts — and the
        estimator bounds those with `_TOKENS_PER_IMAGE`.
        """
        share = max(1, max_tail_chars // max(1, len(recent)))
        fitted: list[dict] = []
        for record in recent:
            if self._record_chars(record) > share:
                record = self._trim_record(record, share)
            fitted.append(record)
        return fitted

    def _trim_record(self, record: dict, max_chars: int) -> dict:
        """Copy ``record`` with its text content cut to ``max_chars`` + the notice."""
        record = dict(record)
        content = record.get("content", "")
        if not isinstance(content, str):
            return record
        notice = self.TAIL_TRUNCATION_NOTICE.format(
            total=len(content),
            budget=max_chars,
            omitted=len(content) - max_chars,
        )
        record["content"] = content[: max(0, max_chars - len(notice))] + notice
        record["truncated"] = True
        return record

    def compact(
        self,
        summary: str,
        keep_recent: int = 5,
        max_tail_chars: int | None = None,
    ) -> int:
        """Replace old messages with a summary, keeping the most recent ones.

        Args:
            summary: The LLM-generated summary text.
            keep_recent: Number of most recent records to preserve.
            max_tail_chars: Budget for the retained tail. ``None`` keeps the
                historical behaviour — ``keep_recent`` records whatever their
                size; a number gives the retained records an equal share of it
                and trims those over their share (issue #1992).

        Returns:
            Number of messages that were compacted. A record trimmed to the tail
            budget is still in the history, so it does not count.
        """
        records = self._read_history()

        if len(records) <= keep_recent:
            if max_tail_chars is None:
                return 0
            # Nothing left to summarize away, but the retained tail can still be
            # over budget — and returning 0 here without trimming is exactly
            # issue #1992's trap: the gate re-fires on every round forever.
            recent = self._fit_tail(records, max_tail_chars)
            if recent == list(records):
                return 0
            compacted = []
        else:
            compacted = records[:-keep_recent]
            recent = records[-keep_recent:]
            if max_tail_chars is not None:
                recent = self._fit_tail(recent, max_tail_chars)

        summary_record = {
            "timestamp": datetime.now().isoformat(),
            "type": "summary",
            "content": summary,
            "compact_id": f"c_{self._compact_count + 1:03d}",
            "compacted_message_count": len(compacted),
            # The instant the records this summary stands in for end. Position cannot
            # say it: the summary is written after those records, and the retained tail
            # was written after them too, so a reader comparing instants would call the
            # tail covered as well. This is the boundary the display would otherwise read
            # off the first record left behind, remembered because a rewind can take that
            # record away and leave the summary alone in `history.jsonl`.
            "covers_before": str(recent[0].get("timestamp", "")) if recent else "",
        }

        new_history = [summary_record] + recent
        self._write_history(new_history)
        # The summary belongs in the per-day archive like every other record: a later
        # rewind builds the model's context back out of one, and this write is the only
        # one that bypasses `append_message`, which is what puts records there.
        self._append_archive_record(summary_record)

        # Recompute message_count from the surviving records — compact replaces
        # the compacted messages with one summary, so the count must shrink with
        # them (rant 2026-08-31T14:18:14: previously the count was never
        # decremented, inflating the TUI/GUI "msgs" display). Same semantics as
        # the rewind handler (daemon.py): count message-type records only.
        self._message_count = sum(
            1 for r in new_history if r.get("type", "message") == "message"
        )

        self._compact_count += 1
        self._last_compact_at = datetime.now().isoformat()
        self._updated_at = self._last_compact_at
        self._save_meta()

        # `len(compacted)` is still the honest count: a record trimmed to fit the
        # tail budget is *retained* (it keeps its place in the history), so it is
        # not one of the records the summary replaced.
        trimmed = sum(1 for r in recent if r.get("truncated"))
        logger.info(
            "compact: %d messages → summary (kept %d%s)",
            len(compacted), len(recent),
            f", {trimmed} trimmed to the tail budget" if trimmed else "",
        )
        return len(compacted)

    def _note_dropped_records(
        self,
        records: Iterable[dict] = (),
        *,
        before: str | None = None,
    ) -> None:
        """Name, in the archive, what a write is about to take out of the view.

        The per-day archive is append-only, so it cannot forget a record, and
        `read_transcript` joins it back onto `history.jsonl`. A removal therefore has to
        leave its mark where that read looks: a `history_drop` line naming what it took
        out, which the read subtracts. `records` names them one digest each, which is what
        a removal of a few records wants. `before` names an instant instead, and everything
        written earlier is gone — what `clear` wants, since a cleared conversation can hold
        thousands of records and a digest list for them would be the longer line.

        Written *before* the removal rewrites `history.jsonl`, because the two orders fail
        differently. A death between the two leaves a record hidden from the interface
        while the model can still read it — wrong until the next look, and visible. The
        other order leaves removed content coming back in the interface, which is the
        failure this exists to prevent: a content removal that leaks.

        A marker that cannot be written is logged, not raised. The removal it describes is
        still the caller's decision, and refusing it would leave the content in the file
        the model reads.
        """
        digests = sorted({_record_digest(r) for r in records})
        if not digests and before is None:
            return
        marker: dict = {
            "timestamp": datetime.now().isoformat(),
            "type": _HISTORY_DROP_TYPE,
        }
        if digests:
            marker["digests"] = digests
        if before is not None:
            marker["before"] = before
        path = self._daily_history_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _refuse_a_non_regular_subject(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(marker, ensure_ascii=False) + "\n")
        except (OSError, NotARegularFile) as exc:
            logger.warning(
                "session %s: cannot record %d dropped record(s) in %s: %s",
                self.session_id, len(digests), path.name, exc,
            )

    def drop_history_records(self, positions: Iterable[int]) -> int:
        """Remove records at the given positions from the conversation.

        Rant 2026-09-29T15:55:44.643795+08:00 (content-risk L2): the only cure for
        a trigger that is a word rather than a replaceable codepoint is taking the
        offending record out of the history, and this is that write. Positions are
        absolute record indexes into `read_transcript`, the same handle
        `list_history include_records` hands out, so a caller that located a record
        by reading can name it here — a record a compaction took out of
        `history.jsonl` included, because the interface shows that one too.

        Such a record lives in one of two places. `history.jsonl` loses it in this
        write; the per-day archive cannot, so the digests go into a drop marker that
        `read_transcript` subtracts. A record only the archive held leaves no line
        behind in the live file and is still gone from the transcript.

        The message count is recomputed the way `compact` recomputes it
        (message-type records only) rather than decremented: the caller may hand
        in a tool round's worth of records, and a count derived from the surviving
        records is the one that cannot drift from disk. Out-of-range positions are
        ignored, so a stale index removes nothing instead of removing a neighbour.

        Returns the number of records that left the transcript.
        """
        transcript = self.read_transcript()
        doomed_positions = sorted(
            p for p in positions if isinstance(p, int) and 0 <= p < len(transcript)
        )
        if not doomed_positions:
            return 0
        taken = [transcript[p] for p in doomed_positions]
        doomed = {_record_digest(r) for r in taken}
        records = self._read_history()
        kept = [r for r in records if _record_digest(r) not in doomed]
        # The archive keeps every record it ever received, so the removal has to say
        # which ones it took out — otherwise the transcript read hands them back.
        self._note_dropped_records(taken)
        if len(kept) != len(records):
            self._write_history(kept)
        removed = len(taken)
        self._message_count = sum(
            1 for r in kept if r.get("type", "message") == "message"
        )
        self._updated_at = datetime.now().isoformat()
        self._save_meta()
        logger.warning(
            "history: dropped %d record(s) at %s (%d left, %d message(s))",
            removed, sorted(doomed), len(kept), self._message_count,
        )
        return removed

    def _write_history(self, records: list[dict]) -> None:
        """Overwrite history.jsonl with new records."""
        _refuse_a_non_regular_subject(self._history_path)
        with open(self._history_path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # ── Meta persistence ──────────────────────────────────────

    def _save_meta(self) -> None:
        self._save_meta_with_title(None)

    def _save_meta_with_title(self, title: str | None) -> None:
        meta = {
            "session_id": self.session_id,
            "created_at": self._created_at,
            "updated_at": self._updated_at,
            "cwd": str(self.cwd),
            "message_count": self._message_count,
            "compact_count": self._compact_count,
            "last_compact_at": self._last_compact_at,
        }
        # Only when one was set: a session that never declared a tier must not
        # gain a key saying it did — the silence is what tells the upgrade
        # session's path from a client turn's (rant 2026-09-30T09:30:16).
        if self._sandbox:
            meta["sandbox"] = self._sandbox
        if self._sandbox_grants:
            meta["sandbox_grants"] = [grant.as_wire() for grant in self._sandbox_grants]
            # The path projection is written beside the typed list because the
            # GUI's resume path reads `meta.sandbox_roots` (its live source is the
            # `sandbox_roots` frame). One producer — `sandbox_roots` is computed
            # from the grants — so the two keys cannot disagree.
            meta["sandbox_roots"] = self.sandbox_roots
        if self._sandbox_withheld:
            meta["sandbox_withheld"] = list(self._sandbox_withheld)
        # Same rule as `sandbox`: a session nobody delegated to must not gain a
        # key saying it is zero deep.
        if self._depth:
            meta["depth"] = self._depth
        # And the same rule again: a session that follows the global model carries
        # no key, so "never chose" and "chose the global model back" stay one state.
        if self._model:
            meta["model"] = self._model
        if self._mcp_servers is not None:
            meta["mcp_servers"] = list(self._mcp_servers)
        if title is not None:
            meta["title"] = title
        else:
            # Preserve existing title if present
            if self._meta_path.exists():
                try:
                    _refuse_a_non_regular_subject(self._meta_path)
                    old = json.loads(self._meta_path.read_text(encoding="utf-8"))
                    if "title" in old:
                        meta["title"] = old["title"]
                except (json.JSONDecodeError, OSError):
                    pass
        _refuse_a_non_regular_subject(self._meta_path)
        self._meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        # Global cross-agent index (rant 2026-08-13T16:42:22): record this
        # session so other agents can locate it. Idempotent (no-op when the
        # path is unchanged) and never raises — a failed index write must not
        # break session creation or message persistence.
        upsert_session_index(self.session_id, self._dir)

    # ── Clear ──────────────────────────────────────────────────

    def clear(self) -> None:
        """Clear the session's message history, keeping metadata intact.

        Writes an empty history.jsonl file, resets message_count to 0,
        and creates a system note about the reset.
        """
        now = datetime.now().isoformat()
        reset_record = {
            "timestamp": now,
            "type": "message",
            "role": "system",
            "content": "[Session cleared]",
        }
        # Everything written before this instant leaves the view, and the archive still
        # holds it — the records a compaction had already summarized away included, which
        # `history.jsonl` no longer names. Without this mark the transcript read would show
        # the cleared conversation again from the archive, which is the opposite of what
        # clearing means.
        self._note_dropped_records(before=now)
        self._write_history([reset_record])
        # The inbox goes with the history: clearing makes the letters still waiting
        # void, and leaving the file behind would deliver them into the fresh start.
        try:
            (self._dir / "inbox.jsonl").unlink()
        except FileNotFoundError:
            pass
        self._message_count = 0
        self._updated_at = now
        self._save_meta()
        logger.info("session cleared: %s", self.session_id)

    # ── Static: delete session ────────────────────────────────

    @staticmethod
    def delete(session_id: str, cwd: Path) -> bool:
        """Delete a session directory and all its contents.

        Returns True if the session was deleted, False if it didn't exist — and False,
        with a warning, for an id that is not a single path component, because the id
        comes from a client message and `shutil.rmtree` follows whatever it resolves to.
        """
        import shutil

        reason = session_id_refusal_reason(session_id)
        if reason is not None:
            logger.warning(
                "refusing to delete a session named %r: %s", session_id, reason,
            )
            return False

        target = session_dir(cwd, session_id)
        if target.exists():
            shutil.rmtree(target)
            logger.info("session deleted: %s", session_id)
            # Global index (rant 2026-08-13T16:42:22): drop the deleted session.
            remove_session_index(session_id)
            return True
        logger.warning("session not found for deletion: %s", session_id)
        return False

    # ── Static: list sessions ─────────────────────────────────

    @staticmethod
    def list_sessions(cwd: Path) -> list[dict]:
        """List all sessions in cwd/.emrg/sessions/, sorted by last activity desc.

        Last activity is ``updated_at`` — refreshed by append_message, rename,
        compact and rewind (rant 2026-09-30T10:27:20) — with ``created_at`` as
        the fallback for a meta written before that key existed. Sorting is the
        single point both clients read, so TUI and GUI order agree.

        Returns a list of metadata dicts with keys:
            session_id, created_at, updated_at, cwd, message_count,
            compact_count, last_compact_at, title (if set)
        """
        sessions_dir = as_agent(cwd).sessions_dir
        if not sessions_dir.exists():
            return []

        results: list[dict] = []
        for entry in sorted(sessions_dir.iterdir(), reverse=True):
            if not entry.is_dir():
                continue
            meta_path = entry / "meta.json"
            if not meta_path.exists():
                continue
            try:
                _refuse_a_non_regular_subject(meta_path)
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                results.append(meta)
            except (json.JSONDecodeError, OSError):
                logger.warning("corrupt meta.json in %s, skipping", entry.name)

        # Rant 2026-09-30T10:27:20：按「最后活动」排序。仅看 created_at 时，一个天天在用的
        # 会话会随着新会话不断创建而沉到列表底部——顺序必须跟着它变的是哪一种「新」。
        # `updated_at` 缺失（老 meta）时回退 `created_at`，不丢行也不抛错。
        results.sort(
            key=lambda m: m.get("updated_at") or m.get("created_at", ""),
            reverse=True,
        )
        return results


def last_n_messages(messages: list[dict], n: int) -> list[dict]:
    """Take the last ``n`` messages of a validated LLM message list.

    The list must already be OpenAI-valid (e.g. produced by
    ``_validate_tool_messages``). Slicing a valid list can still orphan a
    leading ``role: "tool"`` message: its matching assistant message with
    ``tool_calls`` lies just before the window boundary, so the API rejects
    it with "Messages with role 'tool' must be a response to a preceding
    message with 'tool_calls'" (observed on task_vibe_check, 2026-08-19).
    Leading orphaned tool messages are dropped; the remaining window keeps
    its original order.
    """
    window = messages[-n:]
    while window and window[0].get("role") == "tool":
        window.pop(0)
    return window


def _validate_tool_messages(messages: list[dict]) -> list[dict]:
    """Post-process messages to ensure OpenAI API validity.

    - Assistant messages with tool_calls must be followed by matching tool messages.
    - Strips tool_calls that don't have matching tool messages immediately after.
    - Strips orphaned tool messages (no preceding assistant with tool_calls).

    Safety net for corrupted history (e.g. daemon crash during tool execution).
    """
    result: list[dict] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        if "tool_calls" in m:
            tc_needed = {tc["id"] for tc in m["tool_calls"]}
            j = i + 1
            tool_msgs: list[dict] = []
            while j < len(messages) and messages[j].get("role") == "tool":
                tool_msgs.append(messages[j])
                j += 1
            found = {tm["tool_call_id"] for tm in tool_msgs}
            valid = tc_needed & found

            if valid:
                m["tool_calls"] = [tc for tc in m["tool_calls"] if tc["id"] in valid]
                m["content"] = m.get("content") or None
                result.append(m)
                result.extend(tm for tm in tool_msgs if tm["tool_call_id"] in valid)
            else:
                m.pop("tool_calls", None)
                if m.get("content") is None:
                    m["content"] = ""
                result.append(m)
            i = j
        elif m.get("role") == "tool":
            i += 1
        else:
            result.append(m)
            i += 1

    return result
