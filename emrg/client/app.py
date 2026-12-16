"""EMRG client — TUI interface (python-tui inlined).
Keeps interactive_demo.py's input handling, renders chat in viewport.
"""

from __future__ import annotations

import asyncio, json, logging, os, platform, re, signal, subprocess, sys, threading, time
try:
    import fcntl  # POSIX-only（TUI 非阻塞 stdin）；Windows 无此模块
except ImportError:  # pragma: no cover - Windows
    fcntl = None
from datetime import datetime
from pathlib import Path, PurePath
from emrg._win import win32_no_window_kwargs
from emrg.client import daemon_manager, login_flow
from emrg.client.python_tui import ChatRow, Diff, InputParser, StatusLine, Terminal, ToolCard
from emrg.client.python_tui.pending_rows import ParkedUserRows
from emrg.client.python_tui.widgets.markdown import StreamingMarkdown
from emrg.client.widgets import (
    InputWidget, RewindSelector, SessionSelector, AgentSelector,
    TaskSelector, ModelSelector, SandboxSelector, CommandDropdown, ChatHistory,
    SelectorState, _COMMAND_HELP,
    ToolSelector,
)
from websockets.exceptions import ConnectionClosed
from emrg.protocol import TaskResponse, ToolEnd, ToolStart, new_task_id
from emrg.sandbox.escalation import APPROVAL_TIMEOUT_SECONDS
from emrg.sandbox.grants import split_kind_flag
from emrg.sandbox.policy import SANDBOX_MODES
from emrg.session import generate_session_id, session_dir
# The credential rule is a stdlib-only leaf (`emrg/server/redaction.py`), deliberately
# importable from outside the daemon: this is the client's own log surface, and a window
# applied there before the rule sees the text is the defect that module exists to prevent.
from emrg.server.redaction import redact_string
from emrg.skills.loader import load_skills_with_shadows
# The "is this path a regular file" rule is the tool layer's, reached at a path — the same
# import `emrg/client/daemon_manager.py` makes for the same reason (`#2062`, `#2081`).
from emrg.tools.base import non_regular_kind
from emrg.tools.shell_dialects import SHELL_TOOL_NAMES
# The credential rule is a stdlib-only leaf (`emrg/server/redaction.py`, #2151), deliberately
# importable from outside the daemon: this is the client's own log surface, and a window
# applied there before the rule sees the text is the defect that module exists to prevent.
from emrg.server.redaction import redact_string

logger = logging.getLogger(__name__)


def skills_listing(agent_dir: Path | None) -> list[str]:
    """The host's `/skills` screen: what is offered, and what a name collision displaced.

    Returns the lines to print, or an empty list when this tree has no skill at all — the
    caller keeps its own "no skills loaded" message, which is advice rather than a list.

    Two things this must not do. It must not ask the loader for the list with the shadows
    dropped: ``load_skills(...)`` is ``load_skills_with_shadows(...)[0]``, so a host whose
    user-root ``foo`` was displaced by an agent-root ``foo`` was shown one ``foo`` labelled
    ``agent`` and nothing saying the other declaration existed (#2569). And it must not
    change what a tree *without* a collision shows: the shadow paragraph appears only
    where a declaration was actually displaced, so every other host reads today's list.

    The per-shadow line is worded as the loader and ``system.j2`` word it, because those
    two already print this pair to the model — a test compares all three carriers, so the
    host's screen cannot drift into a third account of the same fact.
    """
    skills, shadows = load_skills_with_shadows(agent_dir)
    if not skills:
        return []
    lines = ["**Loaded Skills:**", ""]
    for s in skills:
        lines.append(f"- **{s.name}** ({s.source}) — {s.description}")
    if shadows:
        lines.append("")
        lines.append(
            f"**Shadowed names.** {len(shadows)} declaration(s) name a skill that another "
            "declaration already names, so they are not offered under it. The file in effect "
            "is listed above; the declaration that lost the name is named here. Renaming one "
            "of the two declarations, or giving it a distinct `name:`, settles it."
        )
        for shadow in shadows:
            lines.append(
                f"- **{shadow.name}**: in effect - {shadow.kept.source}, "
                f"`{shadow.kept.path}`; shadowed - {shadow.dropped.source}, "
                f"`{shadow.dropped.path}`"
            )
    return lines


def _rows_for_log(rows, width: int) -> str:
    """The chat rows as one log line, each row's content **redacted and then** windowed.

    The order is the whole point, and it is why this is a name rather than a convention at
    two call sites: ``content[:width]`` applied *before* the rule cannot see a credential
    the cut lands inside. Every pattern in ``emrg.server.redaction.INLINE_SECRET_PATTERNS``
    has a minimum length (``sk-`` needs 16 alphanumerics, ``ghp_`` 20, a base64 run 40), so a
    secret sliced early stops matching and its surviving prefix is written in the clear —
    measured 2026-10-13 on master ``daab42c6``: a key starting 13 characters in, windowed at
    30, left ``sk-A1b2C3d4E5F6G7`` (17 characters of a live key) in the line, where the order
    below leaves ``***``.

    ``width`` is a display choice, not a rule: ``ROWS after delta`` reads 30 and ``ROWS after
    asst`` 20, and this helper does not reconcile them. The rule is only the order.
    """
    return ", ".join(
        f"{r.role}={redact_string(r.content)[:width]}"
        for r in rows
        if isinstance(r, ChatRow)
    )


def _csi_modifier_action(data: bytes) -> str | None:
    """Map modifier-prefixed CSI arrow sequences to an editing action.

    macOS terminals (iTerm2/Ghostty) send \x1b[1;3D for Option+←, \x1b[1;3C
    for Option+→, \x1b[1;5D for Ctrl+← etc. — the plain handler only inspects
    data[2] (the '1' parameter) and drops the sequence, so the cursor never
    moves while Option+Backspace (\x17) works (rant 2026-08-21T11:36:56).
    Also handles the Kitty keyboard protocol form \x1b[68;3u (key code 68 =
    'D' = Left, 67 = 'C' = Right) with an Alt modifier.

    Returns 'word_left' / 'word_right' for Alt/Ctrl+←/→, else None.
    """
    if len(data) < 4 or data[0] != 0x1B or data[1] != 0x5B:
        return None
    if b";" not in data:
        return None
    final = data[-1]
    if not (0x40 <= final <= 0x7E):
        return None
    try:
        parts = data[2:-1].split(b";")
        if not parts or any(not p.isdigit() for p in parts):
            return None
        params = [int(p) for p in parts]
    except ValueError:
        return None
    if len(params) < 2:
        return None
    mod = params[1]
    if mod not in (3, 5, 7):  # Alt(3) / Ctrl(5) / Alt+Ctrl(7)
        return None
    if final in (0x44, 0x43):  # legacy CSI: D=← C=→
        return "word_left" if final == 0x44 else "word_right"
    if final == 0x75 and params[0] in (67, 68):  # Kitty CSI-u: 68='D' 67='C'
        return "word_left" if params[0] == 68 else "word_right"
    return None


def _short_tokens(value: object) -> str:
    """A token count as the status line writes it: `830`, `12.3k`, `1.1M`, or `—`.

    The abbreviations the GUI uses, spelled the same way here so the two clients put the
    same figure on screen for the same ledger (rant 2026-11-19T09:31:00, item 7).
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return "—"
    if value < 1000:
        return str(int(value))
    if value < 1_000_000:
        return f"{value / 1000:.1f}k"
    return f"{value / 1_000_000:.1f}M"


def format_usage_window(usage: dict | None) -> str:
    """The daemon's 24-hour window as one status segment (rant 2026-11-19T09:31:00).

    Three figures and never their sum: the host reads this to see where the spend went,
    and a total cannot say whether it went into the prompt or into the answer.

    Each figure is a pair since issue #3072 — **this session's** first, the **machine's**
    second — because the two answer different questions and one number cannot be read as
    both. The order is stated in the text itself, not only in a hover: a terminal line
    has no title attribute, so a bare `15.2M/262.6M` would be a puzzle. The pair is
    worded exactly as the GUI's English band says it, so the two clients do not describe
    one reading in two dialects.

    An empty string when the daemon has not answered — the line then stays exactly as it
    was, the same rule `vision` and `sandbox` follow for an older daemon. A single field
    no response reported prints `—` for that side alone, never 0: nothing measured is a
    different claim from nothing spent. A request that named no session has no session
    side at all, and prints `—/…` rather than the machine figure on both sides.
    """
    if not isinstance(usage, dict):
        return ""
    session = usage.get("session")
    mine = session if isinstance(session, dict) else {}
    return (
        f"24h this session/machine in {_short_tokens(mine.get('input'))}"
        f"/{_short_tokens(usage.get('input'))}"
        f" · cache {_short_tokens(mine.get('cache'))}"
        f"/{_short_tokens(usage.get('cache'))}"
        f" · out {_short_tokens(mine.get('output'))}"
        f"/{_short_tokens(usage.get('output'))}"
    )


def _format_status_left(
    title: str, sid: str, model: str = "", vision: bool | None = None,
    sandbox: str | None = None, usage: dict | None = None,
) -> str:
    """Format left status: version + session title + short ID + model (+ images).

    Module-level so it is unit-testable (rant 2026-08-13T14:11:03).

    ``vision`` is the **effective** image capability the daemon reported, not
    ``config.toml``'s declaration (rant 2026-09-17T16:53:02): the host's complaint
    was that the only way to learn whether images work was to send one and read
    the refusal, while the answer had already been decided by a priority rule
    (entry key → top-level default). Both directions are shown, because the
    silent failure is symmetric — a vision model degraded to text and a
    text-only model handed an image look the same from the outside. ``None``
    (an older daemon that does not report it) prints nothing extra, keeping the
    segment byte-identical to before.
    """
    import emrg
    ver = getattr(emrg, "__version__", "dev")
    parts = [f"v{ver}"]
    if title:
        parts.append(f"{title} ({sid})")
    else:
        parts.append(sid)
    if model:
        if vision is None:
            parts.append(f"[{model}]")
        else:
            parts.append(f"[{model} {'img' if vision else 'no-img'}]")
    # The session's sandbox tier, as the daemon reports it (rant 2026-09-30T09:30:16).
    # Shown on the same rule as `vision`: only once a value arrived, so the segment
    # stays absent while an older daemon says nothing and the line is unchanged for
    # a host who never sets a tier. Without it there is no way to see that a tier set
    # in another client took effect — which is most of what the setting is for.
    if sandbox:
        parts.append(f"[{sandbox}]")
    # The last 24 hours, read from the daemon's ledger (rant 2026-11-19T09:31:00). Absent
    # until the daemon answers, so the line is byte-identical to before for a daemon that
    # does not know the request; it is never summed here, because a client's own total is
    # the reading that resets whenever a session is switched.
    window = format_usage_window(usage)
    if window:
        parts.append(window)
    return " ".join(parts)


def _auto_title_from_prompt(text: str, max_len: int = 30) -> str | None:
    """Derive a short session title from the first user message.

    Codex #40492 borrow: unnamed tasks/sessions get a descriptive title
    automatically. Deterministic text-derived (no LLM call, zero latency,
    no token cost) — unlike the on-demand LLM auto-title via ``/rename``
    with an empty title.

    Returns ``None`` when the message is a slash command or has no usable
    text (session stays untitled in that case). Module-level so it is
    unit-testable.
    """
    if not text or text.lstrip().startswith("/"):
        return None
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first:
        return None
    first = re.sub(r"\s+", " ", first)
    if len(first) <= max_len:
        return first
    return first[: max_len - 1] + "…"


def _task_session_target(task: dict | None) -> tuple[str, str] | None:
    """The ``(cwd, session_id)`` that opening a task's session needs.

    ``list_tasks`` rows already carry both (`handler.status()` → `agent_path`,
    `session_id`), so /task-session needs no server change (rant
    2026-09-17T18:36:08). Returns ``None`` when they cannot be used — a task
    that has never run, or a row without them — and the caller then reports that
    instead of asking the daemon to resume a session that is not there, which
    would create the ghost session the resume docstring warns about.

    Module-level and pure so it is unit-testable without a terminal: the branch
    it feeds is otherwise only reachable by driving the TUI. Missing, empty and
    non-string fields all count as unusable — `os.getcwd`-style falsiness is not
    an answer to "where is this agent".
    """
    if not isinstance(task, dict):
        return None
    cwd = task.get("agent_path")
    sid = task.get("session_id")
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    if not isinstance(sid, str) or not sid.strip():
        return None
    return cwd, sid


def _task_open_switch(pending: tuple[str, str] | None, resumed_sid: str) -> str | None:
    """The cwd to move into once a resume answers a /task-session open, or ``None``.

    ``None`` means "stay where you are", and it covers two cases that a plain
    truthiness test would confuse: no open was pending at all, and the daemon's
    answer is about a *different* session than the one the open asked for. The
    second is not hypothetical — an open whose verdict never arrived (the
    connection dropped) leaves its target behind, and a later `/resume <id>`
    succeeding must not then drag the host into an agent they never picked,
    which is the defect a cwd is the wrong place to discover.
    """
    if pending is None or pending[1] != resumed_sid:
        return None
    return pending[0]


def _resume_target_from_resolution(
    result: dict, pending_sid: str | None, fallback_cwd: str
) -> tuple[str, str] | None:
    """``(session_id, cwd)`` to resume with, from a ``session_cwd_result``.

    Rant 2026-09-29T15:52:49 (requirement 6, the client half). The client used to
    send its **own** cwd with every ``resume_session``, which is only ever right
    by accident: a session belonging to another agent — a scheduled task's
    cycle above all — lives under a different ``.emrg/sessions/``, and the
    daemon's broadcast filter is keyed by ``(session, cwd)``, so the wrong cwd
    both fails to open it and, where it opens, leaves the live frames addressed
    to nobody. It now asks the daemon, which has held the fact all along.

    ``None`` means "this answer is not for me": no open is pending, or the answer
    names a different session than the one asked for. Same discipline as
    ``_task_open_switch`` at the other end of the same round trip, and for the
    same reason — a verdict that arrives after its request was abandoned must not
    move the host into an agent they never picked.

    An ``unknown`` answer is **not** the same reading as an answer that carries a
    cwd. The daemon cannot vouch for the session's agent when the global index
    does not know it, so the client keeps the cwd it has (correct for a session in
    the current agent) rather than treating a guess as a fact.
    """
    if not pending_sid or result.get("session_id") != pending_sid:
        return None
    resolved = result.get("cwd")
    if isinstance(resolved, str) and resolved.strip():
        return pending_sid, resolved
    return pending_sid, fallback_cwd


def _parse_arguments(raw) -> dict:
    """A tool call's arguments as a dict, whether they arrive parsed or as JSON text.

    A call that cannot be parsed keeps its text under `_raw` rather than becoming
    an empty input: the detail pane shows what the provider actually sent, which
    is the only honest thing to show for a call this cannot read.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"_raw": raw}
    return {}


def _cards_from_tool_calls(tool_calls) -> list[ToolCard]:
    """One `ToolCard` per call in an assistant record's `tool_calls`.

    The same fields the live stream fills, from the same material — the name and
    the arguments (`function.arguments` is the provider's JSON *string*, hence
    `_parse_arguments`). A call that carries nothing readable still becomes a card
    with its name and no arguments: dropping it would put a resumed session back
    on the flat-line path, which is the difference this removes.
    """
    cards: list[ToolCard] = []
    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(fn.get("name") or call.get("name") or "tool")
        args = _parse_arguments(fn.get("arguments"))
        cards.append(ToolCard(
            name=name,
            command=_format_args(args, name),
            status="pending",
            tool_call_id=str(call.get("id") or ""),
            arguments=args,
            # The daemon agents `call_label` into every history entry it returns,
            # so a resumed session shows the same label the live one did — including
            # a session recorded before the field existed (rant 2026-10-20T12:22:21).
            call_label=str(call.get("call_label") or ""),
        ))
    return cards


def _rewind_fill_text(message: dict | None) -> str:
    """The text a rewind puts back in the input box, taken from the picked entry.

    `content`, never `preview`: the daemon sends the whole message as `content` and
    an 80-character summary as `preview`, so filling the input from the summary would
    hand the host a prompt they never wrote — truncated at exactly the point where
    "/rewind then send it again" is supposed to reproduce what was there before
    (issue #2384). Anything not a dict, and a missing body, fill nothing rather than
    the word "None".
    """
    if not isinstance(message, dict):
        return ""
    return str(message.get("content") or "")


def _rewind_note(record_index: int | None, removed: int, kept: int) -> str:
    """The line a completed rewind leaves on the transcript.

    It counts **records**, not messages: one turn with tool calls is several records,
    so the old wording ("N messages removed") reported a cut many times larger than
    the conversation it removed (issue #2384, item 3). The wording also says what is
    above it on screen, because the screen is no longer blank.
    """
    where = "the rewind point" if record_index is None else f"message #{record_index}"
    return (
        f"↶ Rewound to {where} — {removed} record(s) removed, {kept} kept. "
        "The transcript above is what survives."
    )


def _rewind_replay_request(session_id: str, cwd: str) -> dict:
    """The question a rewind asks before it redraws its screen.

    The TUI used to answer `rewind_result` by clearing the chat area and printing a
    count, so the conversation that survived the cut vanished from the screen while
    the daemon still held it (issue #2384, item 2). `include_records=True` is the
    mode `/resume` redraws from — the daemon's own records, in record order, tool
    pairs never cut apart — so a rewound session is painted by the same path as a
    reopened one instead of by a second, hand-rolled guess. Returned as the keyword
    arguments of `list_history` so the request has one definition.
    """
    return {"session_id": session_id, "cwd": cwd, "include_records": True}


def _paint_replay_rows(chat, rows) -> None:
    """Paint replay rows onto the chat area — one implementation for both callers.

    `/resume` and `/rewind` both rebuild the screen from the daemon's records, and
    the two used to be separate loops only because they were written apart; a second
    copy of "how a record becomes a row" is a second answer to one question, which
    drifts while both stay green. An assistant row is fed through `StreamingMarkdown`
    for colour, a tool row is the widget itself (so the detail selector has something
    to read), and everything else is a plain role row.
    """
    for kind, content, stamp in rows:
        if kind == "assistant":
            md = StreamingMarkdown()
            md.feed(content)
            md.timestamp = stamp
            chat.add(md)
        elif kind == "tool_card":
            chat.add(content)
        else:
            chat.add(kind, content, timestamp=stamp)


def _replay_rows(messages) -> list[tuple[str, object, str]]:
    """The rows a resumed session replays, from the daemon's record list.

    Rant 2026-09-29T15:52:49, requirement 4. The TUI used to render a session by
    reading `<cwd>/.emrg/sessions/<sid>/history.jsonl` straight off disk, while the
    GUI asked the daemon; two paths over one file can drift, and the daemon's answer
    is the one that carries what the live stream showed — records in record order,
    a tool call and its results never cut apart, each with its absolute
    `record_index`. So the material now comes from the daemon, and this is the
    mapping from its records onto chat rows, kept pure so it is testable without a
    terminal (the same split `_task_session_target` uses for the picker).

    A tool becomes a **widget**, not a line (rant 2026-09-30T09:17:54, requirement
    4): a resumed session has to behave exactly like a live one, and a live one has
    a `ToolCard` per call with the detail selector reading it. Flattening a tool
    record to one text line left a resumed session with no cards at all, so Tab
    over it opened an empty list — a resumed session was quietly a different
    client. The card is built from the **call** (the `tool_calls` on the assistant
    message, which carries the arguments) and completed by the result that answers
    it, matched by `tool_call_id` — the same pairing the live stream uses, never by
    position.

    The rows are `(kind, payload, timestamp)` triples; `assistant` is deliberately its own kind
    rather than pre-wrapped, because the caller renders it through
    `StreamingMarkdown` for colour. What the daemon's records mode emits is its own
    contract: `kind: "message"` for the user, assistant and system roles,
    `kind: "tool_result"` for tool output, and `kind: "summary"` for a compaction
    boundary. A record outside that set is skipped rather than rendered as a blank
    row — a role the file on disk may hold and the records mode does not agent is
    invented nowhere here, because inventing it would put the TUI and the GUI back on
    two different content paths, which is the defect that requirement removes.

    The system role and the summary record are the two #2351 restored, and each is
    rendered with the wording its own **live** path used, so a reopen matches the
    screen the host closed: a system note is the record's text (the live note for
    `/clear` was written from the same record), and a compaction row is the string
    `compact_result` produced, rebuilt from the count and the first 200 characters of
    the summary body the record carries.
    """
    rows: list[tuple[str, object, str]] = []
    calls: dict[str, ToolCard] = {}
    for record in messages or []:
        if not isinstance(record, dict):
            continue
        kind = record.get("kind")
        if kind == "message":
            role = record.get("role")
            # The record's own moment, read straight off it: the row a reopen
            # shows must carry the value the daemon persisted, not a fresh one
            # (rant 2026-10-09T09:25:00). Absent on records written before the
            # field was carried, which renders as no clock at all.
            stamp = str(record.get("timestamp") or "")
            if role in ("user", "assistant", "system"):
                rows.append((str(role), str(record.get("content") or ""), stamp))
            if role == "assistant":
                for card in _cards_from_tool_calls(record.get("tool_calls")):
                    rows.append(("tool_card", card, ""))
                    if card.tool_call_id:
                        calls[card.tool_call_id] = card
        elif kind == "summary":
            # The live note the daemon's `compact_result` produced, rebuilt from the
            # record (#2351). Same wording, same 200-character cut: a replay that
            # said it differently would be a second transcript again.
            try:
                compacted = int(record.get("compacted_message_count") or 0)
            except (TypeError, ValueError):
                compacted = 0
            body = str(record.get("content") or "")
            rows.append(("system",
                         f"Compact complete — {compacted} messages compressed into summary.\n"
                         f"Summary: {body[:200]}...",
                         str(record.get("timestamp") or "")))
        elif kind == "tool_result":
            card = calls.get(str(record.get("tool_call_id") or ""))
            if card is not None:
                card.update(
                    "failed" if record.get("error") else "done",
                    output=str(record.get("content") or ""),
                )
                continue
            # A result whose call is not in this page — a cursor can land inside a
            # group the daemon's own cut guard normally keeps whole — is still
            # shown, in the flat shape, rather than vanishing.
            name = str(record.get("tool_name") or "tool")
            body = str(record.get("content") or "").strip()
            mark = "error" if record.get("error") else "result"
            rows.append(("tool", f"  {name} {mark}: {body[:500]}", ""))
    return rows


# ── Stopping a turn: ask the session, wait for its receipt ───
#
# Rant 2026-09-20T12:50:13. A cancel used to be two statements about one event:
# the client cleared busy, stopped the timer and printed "⏸ Interrupted" the
# moment Esc was pressed, then sent a `cancel` that named no session; the daemon
# answered the *connection* that asked. So a client could read "interrupted"
# about a turn it never stopped (a peer client's Esc reached nothing, because the
# turn belongs to the session, not to the connection that started it), and the
# client that did stop one had already said so before the daemon knew.
#
# The daemon now resolves the turn from the session's own registration and
# broadcasts one receipt to every client watching that session (PR #1474), so the
# two halves below are the client's side of that: the request names the session,
# and the receipt — not the keystroke — is what ends the turn this client shows.

#: What every client prints when a cancel's receipt arrives. One wording, because
#: the client that asked is not privileged: the same cancel from a peer reads the
#: same here, which is the property the old optimistic branch could not have.
CANCELLED_LINE = "⏸ Interrupted — response stopped. You can continue."


def esc_stops_the_session_turn(*, busy: bool, turn_running: bool) -> bool:
    """Whether Esc has a turn to stop, so the keystroke asks instead of doing nothing.

    The two facts are not the same question and neither implies the other:

    * ``busy`` is **this client's own send in flight** — it is true only for a turn
      this connection started;
    * ``turn_running`` is **the session's turn**, fed by the daemon's `turn_start` /
      `done` frames and by the resume snapshot, so it is true for a turn a scheduled
      task or another client started as well.

    Asking ``busy`` alone left the host pressing Esc at a scheduled task's turn with
    nothing happening: the session was on screen, the elapsed timer was counting, and
    the keystroke was silent. The daemon's cancel is session-scoped (it resolves the
    turn from the named session), so a client watching that session can stop the same
    turn whichever client began it — the fact to ask is therefore the wider one.

    The keystroke still only *asks*: `request_cancel` sends the frame and the daemon's
    ``cancelled`` receipt remains the only statement that anything stopped.
    """
    return busy or turn_running


async def request_cancel(conn, session_id: str) -> None:
    """Ask the daemon to stop ``session_id``'s turn; send nothing if unknown.

    The session is named because that is what a cancel is about: the daemon
    resolves the turn from the session's registration, so any client watching
    that session can stop the same turn with the same frame. A bare
    ``{"type": "cancel"}`` is not a fallback but the defect — the daemon answers
    it by resolving *this connection's* last session, i.e. a client that cannot
    say which session it is stopping gets whichever one it happened to touch
    last. With no session to name there is nothing to ask for, so nothing is
    sent (the turn, if any, ends on its own and its `done` frame says so).
    """
    if not session_id:
        return
    await conn.send_command("cancel", session_id=session_id)


def cancelled_line(data: dict, session_id: str) -> str | None:
    """The line a ``cancelled`` receipt earns on the client showing that session.

    ``None`` means "not this client's to narrate", and it covers two shapes a
    plain type check would confuse: a frame that is not a receipt at all, and a
    receipt for a *different* session — the daemon broadcasts to every client
    watching the cancelled session, and a client that has moved to another one
    must not print an interruption about a turn it is not showing.

    A receipt carrying no ``session_id`` is narrated: the daemon stamps every
    one it sends (`daemon.py` cancel branch), so a missing stamp means an older
    daemon, whose broadcast went to the session's subscribers and no further.
    """
    if data.get("type") != "cancelled":
        return None
    stamp = data.get("session_id") or ""
    if stamp and session_id and stamp != session_id:
        return None
    return CANCELLED_LINE


def receipt_is_about_a_turn_this_client_shows(
    *, busy: bool, turn_ended_cancelled: bool
) -> bool:
    """True when the receipt's turn is the one on screen, so the line is true.

    Two facts answer it together, because the receipt and the ending it reports
    reach a client in *either* order and both have to narrate (measured on the
    in-process daemon harness, cycles cyc20260921-010110 and -031413):

    * the asker's own cancel — the daemon awaits the turn *it owns* before
      broadcasting the receipt, and the unwinding tool loop broadcasts
      ``done{cancelled: true}`` on the way out, so that frame lands **first** and
      has already cleared ``busy``. Asking only ``busy`` printed nothing at all:
      the host pressed Esc, the response stopped, and the TUI said nothing;
    * a peer's cancel — the same cancel branch does not await a task this
      connection does not own, so the receipt is broadcast immediately and lands
      **first**, with nothing known about the ending yet.

    `busy` is this client's own claim that a turn is in flight; `turn_ended_cancelled`
    is set from the ``done`` frame's own ``cancelled`` field — the frame that
    ended the turn, and the only place that says *why* it ended. The flag has to
    be read rather than assumed false: a receipt can also arrive after a turn
    that **completed**, when the cancel reached the daemon too late to stop it
    (the task is already done, so the branch does not cancel it but still
    broadcasts). Narrating that one would print "response stopped" under a
    response that finished.

    The second order is the one this cannot answer alone — at that moment all
    four combinations are still open — so the receipt is held instead of dropped
    and the question is asked again where the ending lands:
    `the_ending_completes_a_receipt_this_client_holds`.
    """
    return busy or turn_ended_cancelled


def the_ending_completes_a_receipt_this_client_holds(
    *, receipt_held: bool, turn_ended_cancelled: bool
) -> bool:
    """Whether the turn that just ended is the one a held receipt was about.

    The peer's order, and the reason a receipt that arrives with ``busy`` false
    and no ending known yet cannot simply be dropped: the daemon broadcasts it
    before the cancelled turn unwinds, so the ``done{cancelled: true}`` that says
    what happened lands *after* it. Holding the receipt and printing the line
    where the second fact arrives makes the two orders one rule — one statement,
    from the receipt, whichever frame makes it true.

    Both halves are load-bearing. Without the held receipt the client that
    pressed Esc is told nothing; without the flag, a receipt held for a cancel
    that arrived too late would narrate under a turn that **completed** when the
    next ending came in. So a held receipt is spent by the first ``done`` whatever
    it says (see the frame loop) and dropped by the start of a new turn.
    """
    return receipt_held and turn_ended_cancelled


def approval_question_is_still_live(*, now: float, deadline: float) -> bool:
    """Whether a line typed at ``now`` is still the answer to a pending question.

    Rant 2026-09-29T15:52:38.987951+08:00 follow-up (issue #1757). The daemon
    gives a question `APPROVAL_TIMEOUT_SECONDS` and then refuses the call, so a
    line typed after that instant answers nothing. The TUI held the question
    until the host typed and took whatever they typed as the answer, so a
    *prompt* typed after the daemon had already given up was consumed as an
    answer and never sent. The client now carries its own deadline — stamped
    when the request frame arrives — and this is the one decision between the
    two readings: inside it the line is the answer, outside it the line is the
    host typing.

    The client's stamp is set when the frame *arrives*, so its deadline falls
    later than the daemon's by the frame's flight time. The direction is the
    safe one: the two clocks disagree only in a window the daemon has already
    stopped waiting in, never the other way round.
    """
    return now < deadline


def approval_resolution_closes(pending: tuple | None, request_id: str) -> bool:
    """Whether a resolution frame names the question this client is holding.

    Rant 2026-09-29T15:52:38.987951+08:00 follow-up (issue #1757), requirement 2's
    first half. The frame is the primary path that ends a question — the deadline
    above is the backstop for one that never arrives — and this client holds one
    question at a time, so the decision is whether *this* frame is about it. A
    resolution for another request must not dismiss the question on screen: the
    daemon can be holding two questions for two sessions at once, and the
    direction that fails silently is this one — the host's question disappears
    and the answer they then type reaches nobody.

    The comparison is on the request id and never on the outcome word, so a
    future ending cannot reintroduce a stuck question. It is also why the
    predicate is here rather than inline: the branch it decides sits inside the
    frame loop, which needs a connection and a terminal, and a decision no test
    can name is a requirement that does not exist — the rule the sibling above
    was extracted for.
    """
    return pending is not None and pending[0] == request_id


def turn_start_instant(data: dict) -> float | None:
    """The instant a ``turn_start`` frame says the session's turn began, or None.

    Rant 2026-09-27T18:41:52, requirement 3 ("客户端没有任何逻辑 … 计时由 daemon
    给"): the timer belongs to the **session's** turn, not to this client's send.
    The frame was previously honoured only when this client had started the turn
    (``busy``), so a turn started by a peer client or by a scheduled task ticked
    only on the machine that started it — the daemon broadcast ``turn_start`` to
    every subscriber and all of them but one ignored it.

    A missing/zero/non-numeric stamp answers ``None`` rather than zero: an older
    daemon that does not send ``started_at`` must leave the reader's clock alone
    instead of parking the timer at the epoch.
    """
    started = data.get("started_at")
    if isinstance(started, (int, float)) and not isinstance(started, bool) and started > 0:
        return float(started)
    return None


def resume_turn_instant(meta: dict) -> float | None:
    """The instant of the turn a ``resume_result`` snapshot says is running.

    Requirement 1 gave ``meta["turn"]`` the session's turn state
    (``{"running": bool, "started_at": epoch | None}``) — the daemon owns the
    fact, the client renders it. Opening a session whose turn is already running
    must therefore show the time it has **already** run: the instant travels and
    the elapsed time is derived here against the same clock, which is why this
    returns an instant and not a duration.

    ``None`` covers every shape that says nothing to render: no snapshot, a
    session with no turn, a running flag with no usable instant.
    """
    turn = meta.get("turn") if isinstance(meta, dict) else None
    if not isinstance(turn, dict) or not turn.get("running"):
        return None
    started = turn.get("started_at")
    if isinstance(started, (int, float)) and not isinstance(started, bool) and started > 0:
        return float(started)
    return None


# ── Clipboard image support (platform-adaptive) ─────────────

# Reading a clipboard *file path* must not go through the console locale codec.
#
# Every subprocess below asks a native tool (osascript / xclip / powershell) for a
# file path, and a path follows the OS filesystem encoding - UTF-8 on macOS and
# Linux - not the console code page. `text=True` with no `encoding=` decodes with
# the *locale* codec, which on a cp936/GBK or cp1252 host is not UTF-8:
#
#   measured (PYTHONUTF8=0 LANG=zh_CN.GBK LC_ALL=zh_CN.GBK), clipboard holding
#   图片.png: the label came back as U+9365 U+5267 instead of U+56FE U+7247, and
#   a name containing a byte GBK cannot map raised UnicodeDecodeError straight
#   into the `except Exception` below - i.e. pasting an image whose filename is
#   not ASCII either mislabels it or silently reports "no image on the clipboard".
#
# Pinning UTF-8 is correct here in a way it is NOT for console output: these tools
# emit bytes, and the byte source is a path, not the console. `emrg/tools/bash_tool_v2.py`
#   keeps the opposite policy (locale first, then UTF-8) for exactly that reason -
# it reads *console* output, which on Windows really does use the console code page.
_PATH_DECODE = {"encoding": "utf-8", "errors": "replace"}


def _detect_clipboard_image() -> tuple[bool, str | None]:
    """Check system clipboard for image data.
    Returns (has_image, label_or_None).
    """
    system = platform.system()
    try:
        if system == "Darwin":
            result = subprocess.run(
                ['osascript', '-e', 'clipboard info'],
                capture_output=True, text=True, timeout=3, **_PATH_DECODE,
                **win32_no_window_kwargs(),
            )
            out = result.stdout
            has_image = any(tag in out for tag in (
                '«class PNGf»', '«class TIFF»', '«class jpg»',
                '«class GIFf»', '«class BMP »', 'picture',
            ))
            if not has_image:
                return False, None
            # Try to get filename from file reference
            label = None
            try:
                r2 = subprocess.run(
                    ['osascript', '-e',
                     'try\n  set f to (the clipboard as «class furl»)\n'
                     '  return POSIX path of f\nend try'],
                    capture_output=True, text=True, timeout=2, **_PATH_DECODE,
                    **win32_no_window_kwargs(),
            )
                if r2.stdout.strip():
                    label = Path(r2.stdout.strip()).name
            except Exception:
                pass
            return True, label

        elif system == "Linux":
            result = subprocess.run(
                ['xclip', '-selection', 'clipboard', '-t', 'TARGETS', '-o'],
                capture_output=True, text=True, timeout=3, **_PATH_DECODE,
                **win32_no_window_kwargs(),
            )
            out = result.stdout
            if 'image/png' not in out:
                return False, None
            # Try to get filename from URI list
            label = None
            if 'text/uri-list' in out:
                try:
                    r2 = subprocess.run(
                        ['xclip', '-selection', 'clipboard', '-t',
                         'text/uri-list', '-o'],
                        capture_output=True, text=True, timeout=2, **_PATH_DECODE,
                        **win32_no_window_kwargs(),
            )
                    uri = r2.stdout.strip()
                    if uri:
                        label = Path(uri.replace('file://', '')).name
                except Exception:
                    pass
            return True, label

        elif system == "Windows":
            ps_cmd = (
                'Add-Type -AssemblyName System.Windows.Forms; '
                '$img = [System.Windows.Forms.Clipboard]::GetImage(); '
                'if ($img -ne $null) { Write-Output "IMAGE" } else { Write-Output "TEXT" }'
            )
            result = subprocess.run(
                ['powershell', '-Command', ps_cmd],
                capture_output=True, text=True, timeout=5, **_PATH_DECODE,
                **win32_no_window_kwargs(),
            )
            if 'IMAGE' not in result.stdout:
                return False, None
            # Try to get filename from FileDropList
            label = None
            try:
                r2 = subprocess.run(
                    ['powershell', '-Command',
                     'Add-Type -AssemblyName System.Windows.Forms; '
                     '$files = [System.Windows.Forms.Clipboard]::GetFileDropList(); '
                     'if ($files -ne $null -and $files.Count -gt 0) '
                     '{ Write-Output $files[0] }'],
                    capture_output=True, text=True, timeout=3, **_PATH_DECODE,
                    **win32_no_window_kwargs(),
            )
                if r2.stdout.strip():
                    label = Path(r2.stdout.strip()).name
            except Exception:
                pass
            return True, label

    except Exception:
        return False, None
    return False, None


def _clipboard_extraction_verdict(target_path: str) -> bool:
    """Whether an extraction attempt produced an image — and leave nothing behind.

    Every branch below opens the target **before** the data arrives, so an attempt
    that fails still leaves a file: the AppleScript `open for access` creates it,
    `open(target_path, "wb")` truncates it, and `$img.Save(...)` can write a header
    and then fail. What is left is a **0-byte** file in the session's `images/`
    directory — not an image, and not visible to anyone: the placeholder is never
    inserted, so the reader cannot tell it apart from a paste that carried nothing.

    Measured 2026-10-08 (cycle cyc20261008-150345): an AppleScript that opens a POSIX
    file for access and then fails its `write` leaves the file at 0 bytes. That is
    exactly the shape of a macOS clipboard that advertises an image flavour the
    extractor cannot convert — `clipboard info` lists `«class TIFF»`, which
    `_detect_clipboard_image` counts as an image, while the extraction below always
    writes the `«class PNGf»` flavour.

    The verdict and the cleanup are therefore one decision rather than two: a target
    holding no bytes is *removed* and reported as a failure, so no caller can keep
    the litter by forgetting a branch, and a caller that gets `False` can say the
    clipboard yielded no image without tripping over a leftover file.

    **The kind is asked before the size**, because `st_size` is a *size* only for a regular
    file: a directory's is its own metadata (96 bytes on this host), so a png-named
    directory read as "bytes were written" — measured 2026-10-12 (`cyc20261012-112323`) on
    master `aff0d59a`, this function called directly with each kind at the target:
    **directory → `True`**, FIFO → `False`, regular file → `True`, absent → `False`. The
    caller believed the `True`: `handle_key` goes on to `tmp_path.read_bytes()`, which raises
    `IsADirectoryError`, which the TUI's main loop turns into `TUI main loop crashed` — the
    client exits.

    A subject of another kind is **not removed**, unlike the 0-byte file above, and the
    difference is whose bytes they are: the cleanup half of this decision exists for the
    empty file *the attempt itself created*, while a FIFO or a directory at this path was
    created by somebody else — `unlink` on it is either a deletion of a channel another
    process may hold open or, for a directory, an operation that cannot succeed at all.
    """
    path = Path(target_path)
    try:
        kind = non_regular_kind(path)
    except OSError:
        # Nothing was created at all: a failure with no litter to remove.
        return False
    if kind is not None:
        logger.warning(
            "clipboard: %s is %s, not a regular file — not an extracted image", path, kind)
        return False
    try:
        if path.stat().st_size > 0:
            return True
    except OSError:
        return False
    try:
        path.unlink()
    except OSError:
        logger.debug("clipboard: could not remove the empty target %s", path)
    return False


def _report_clipboard_extraction_failure(chat, target_path: str) -> None:
    """The one place the TUI says an advertised clipboard image produced nothing.

    Two call sites reach it — a paste, and the `/image` token — so the wording cannot
    diverge between them. The `/image` path has said this all along; the paste path
    returned in silence, which is literally the first report in this line of work
    ("Cmd+V does nothing", rant 2026-09-30T09:35:04) and the reason the silence was
    mistaken for "the paste carried no image".
    """
    logger.warning("clipboard: no image could be extracted to %s", target_path)
    chat.add("system", "无法从剪贴板提取图片。")


def _extract_clipboard_image(target_path: str) -> bool:
    """Extract clipboard image as PNG to target_path. Returns True on success.

    The target's kind is asked **before any arm runs**, because one of the three opens it
    itself: the Linux arm does `open(target_path, "wb")` with no bound at all, so a FIFO
    there waits for a reader that never comes and the TUI process stops — measured
    2026-10-12 (`cyc20261012-112323`) on master `aff0d59a`, this function with
    `platform.system` pinned to each arm and a `mkfifo` at the target: the Linux arm **did
    not return within 5 s**, while the Darwin arm returned in 0.4–1.0 s (its open lives in
    `osascript`, bounded by `subprocess.run(..., timeout=5)` — safe incidentally, which is
    exactly the shape that hides a defect on a single-platform host). The target is the
    app's own `…/.emrg/sessions/<id>/images/_clipboard_tmp_<n>.png`, i.e. inside the
    workspace the agent writes to, so the kind is not exotic there.

    A non-regular target is answered `False` rather than opened: the caller reads that as
    "no image could be extracted" and tells the reader so (`_report_clipboard_extraction_failure`),
    and the refusal names the path and the kind in the log.
    """
    system = platform.system()
    try:
        kind = non_regular_kind(target_path)
    except OSError:
        kind = None  # absent is the normal case: every arm creates the file it writes into
    if kind is not None:
        logger.warning(
            "clipboard: %s is %s, not a regular file — not an extraction target",
            target_path, kind)
        return False
    try:
        if system == "Darwin":
            # Use osascript to write clipboard as PNG
            escaped = target_path.replace('"', '\\"')
            applescript = (
                f'set f to open for access (POSIX file "{escaped}")'
                ' with write permission\n'
                'set eof f to 0\n'
                'try\n'
                '  write (the clipboard as «class PNGf») to f\n'
                'end try\n'
                'close access f'
            )
            subprocess.run(
                ['osascript', '-e', applescript],
                capture_output=True, timeout=5,
                **win32_no_window_kwargs(),
            )
            return _clipboard_extraction_verdict(target_path)

        elif system == "Linux":
            with open(target_path, 'wb') as f:
                subprocess.run(
                    ['xclip', '-selection', 'clipboard', '-t',
                     'image/png', '-o'],
                    stdout=f, timeout=5,
                    **win32_no_window_kwargs(),
            )
            return _clipboard_extraction_verdict(target_path)

        elif system == "Windows":
            ps_cmd = (
                'Add-Type -AssemblyName System.Windows.Forms; '
                'Add-Type -AssemblyName System.Drawing; '
                '$img = [System.Windows.Forms.Clipboard]::GetImage(); '
                f'$img.Save("{target_path}", '
                '[System.Drawing.Imaging.ImageFormat]::Png)'
            )
            subprocess.run(
                ['powershell', '-Command', ps_cmd],
                capture_output=True, timeout=5,
                **win32_no_window_kwargs(),
            )
            return _clipboard_extraction_verdict(target_path)

    except Exception as e:
        logger.debug("clipboard image extract failed: %s", e)
    return False


class _StderrContainment:
    """Handle for a contained ``sys.stderr``; ``restore()`` undoes it.

    Always returned (also when there was nothing to do) so the caller never has
    to test for ``None``.
    """

    def __init__(self, original=None, sink=None, repointed=None):
        self._original = original
        self._sink = sink
        self._repointed = repointed or []

    def restore(self) -> None:
        if self._original is None:
            return
        for handler, stream in self._repointed:
            handler.stream = stream
        sys.stderr = self._original
        self._original = None
        try:
            self._sink.flush(); self._sink.close()
        except Exception:
            pass
        self._sink = None


def _handlers_bound_to(stream):
    """Handlers that would still write to ``stream`` — root's and named loggers'.

    The repoint loop used to walk ``logging.getLogger().handlers`` only. A
    ``StreamHandler`` attached to a *named* logger is the same defect one logger
    over: it bound ``sys.stderr`` at construction and keeps writing to the
    terminal after the swap, while this function's sibling docstring already
    claimed "handlers that already captured the terminal are repointed".

    ``logging.lastResort`` is deliberately not walked: it is a
    ``_StderrHandler`` whose ``stream`` is a read-only property returning the
    *current* ``sys.stderr``, so it follows the swap by itself — assigning to
    it raises ``AttributeError`` from inside ``_contain_stderr_for_tui``.
    """
    found = []
    for handler in logging.getLogger().handlers:
        if (isinstance(handler, logging.StreamHandler)
                and getattr(handler, "stream", None) is stream):
            found.append(handler)
    # A snapshot on purpose: ``loggerDict`` is live, and a thread that creates a
    # logger while this runs makes the view raise "dictionary changed size
    # during iteration" — out of ``run_client``, onto the terminal.
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if not isinstance(logger, logging.Logger):      # placeholders are not loggers
            continue
        for handler in logger.handlers:
            if (isinstance(handler, logging.StreamHandler)
                    and getattr(handler, "stream", None) is stream):
                found.append(handler)
    return found


def _contain_stderr_for_tui() -> _StderrContainment:
    """Keep internal errors off the TUI's screen, into a file (rant 2026-09-14T21:50:54).

    The host's screen had received ``logging.Handler.handleError``'s report
    (verbatim paste: ``tests/test_client_stderr_containment.py``):

        --- Logging error ---
        ...
          File ".../emrg/client/app.py", line 308, in interactive
            await conn.send_command("ping")
          ...
          File ".../websockets/protocol.py", line 755, in send_frame
            self.logger.debug("> %s", frame)

    ``handleError`` writes to ``sys.stderr`` — and for a TUI, ``sys.stderr``
    **is the screen**. It fires whenever any handler's ``emit`` raises (there a
    ``RotatingFileHandler`` whose stream had gone bad), so the client's own log
    records are not the only thing that can land there: an unhandled traceback,
    asyncio's default exception handler, or any third-party
    ``print(..., file=sys.stderr)`` all do too. The host's requirement is the
    policy, not one cause:

        「任何时候，tui都不应该显示内部错误。也就是内部异常只应该在日志里，
          不应该出现在tui里」

    This is the client's counterpart of the daemon's ``_redirect_std_streams``
    (rant 2026-08-25T09:25:32): the daemon already dies *silently* into
    ``~/.emrg/logs/emrgd-crash.log``; the client died *visibly*, because nothing
    had claimed its stderr.

    Installed by ``run_client`` for the whole client session — *before*
    ``asyncio.run``, so records emitted while the event loop is being created
    are covered too, and deliberately **not** handed back when an exception
    ends the session: that traceback is printed by ``run_client``'s caller,
    after the session is over, and it is exactly what the host saw on screen.
    The messages a user must read (no TTY, "Failed to connect to emrgd") are
    printed to the stream ``run_client`` captured *before* installing this,
    never to ``sys.stderr`` — see ``interactive``'s ``console`` argument.

    Sink: ``<cwd>/.emrg/emrg-client-crash.log`` — next to the structured client
    log and deliberately a separate file, for the same reason the daemon keeps
    ``emrgd-crash.log`` apart from ``emrgd.log`` (this is unstructured,
    multi-line, and written by code that is already failing).

    Boundaries, stated rather than implied:

    * Only when ``sys.stderr`` is a TTY. If the user wrote ``emrg 2>errors.txt``
      they asked for stderr there, and that terminal cannot be corrupted.
    * ``sys.stdout`` is deliberately untouched — it is the surface the TUI
      renders through.
    * Containment is object-level (``sys.stderr`` and handlers built from it).
      Output written straight to file descriptor 2 — ``faulthandler``,
      C-level aborts — still reaches the terminal; that needs an
      ``os.dup2`` and is left for its own change.
    """
    try:
        if not sys.stderr.isatty():
            return _StderrContainment()
    except (AttributeError, ValueError, OSError):
        return _StderrContainment()

    crash_log = Path.cwd() / ".emrg" / "emrg-client-crash.log"
    try:
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        # An open is not a read, and this one is on the startup path: `open()` on a FIFO
        # blocks until a reader appears and raises nothing, so the `except OSError` below
        # cannot bound it — the client would never reach its own first screen. The path is
        # `<cwd>/.emrg/`, which is the **workspace** — the agent's own write surface — so
        # this is reachable rather than theoretical. A subject that is not a regular file
        # takes the answer this block already has for a crash log it cannot open. Measured
        # 2026-10-12 (`cyc20261012-000836`) on master `17d3dadc`: `_contain_stderr_for_tui()`
        # **did not return in 10 s** under a `mkfifo`, versus 0.12 s with a regular file.
        #
        # Absent is not a refusal: the normal case is a file that does not exist yet, and
        # `non_regular_kind` *stats*, so absence arrives as an `OSError` rather than as a
        # `None` kind — exactly as `daemon_manager._capture_child_stderr` reads it.
        #
        # Named limit, so the POSIX-gated arm that carries this is a stated gap rather than an
        # unremarked one: the pipe is the **only** shape here the `except OSError` below cannot
        # answer. A directory already raises out of the open and takes that same answer —
        # measured on master `f4fe92c3` (2026-10-12, `cyc20261012-022400`) with a directory at
        # this sink and a TTY stderr: **RETURNED** an inert `_StderrContainment`, no raise. So
        # nothing FIFO-free can discriminate this site, and no Windows-leg hole is left open.
        try:
            kind = non_regular_kind(crash_log)
        except OSError:
            kind = None
        if kind is not None:
            return _StderrContainment()
        sink = open(str(crash_log), "a", encoding="utf-8",
                    errors="backslashreplace", buffering=1)
    except OSError:
        # Best effort, exactly as the daemon's version: a screen that still
        # works beats a crash log that cannot be opened.
        return _StderrContainment()

    original = sys.stderr
    # ``StreamHandler(stream=None)`` binds ``sys.stderr`` **at construction**,
    # so a handler created before this call keeps writing to the terminal even
    # after ``sys.stderr`` is swapped. Repoint the ones that still target it —
    # root's *and* the ones on named loggers (``websockets.client`` is the one
    # in the host's traceback).
    # (``FileHandler`` is a ``StreamHandler`` subclass but its stream is a file,
    # so the identity test cannot catch it.)
    repointed = []
    for handler in _handlers_bound_to(original):
        repointed.append((handler, handler.stream))
        handler.stream = sink
    sys.stderr = sink
    return _StderrContainment(original, sink, repointed)


def _redacted_window(text: str, width: int) -> str:
    """A log window over ``text``, with the credential rule applied **before** the window.

    The order is the whole point, and it is why this is a name rather than a convention at a
    call site: ``text[:width]`` applied first cannot be redacted afterwards, because the rule
    works on the text it is given and every pattern in
    ``emrg/server/redaction.py::INLINE_SECRET_PATTERNS`` has a minimum length (``sk-`` needs
    16 alphanumerics, ``ghp_`` 20, a base64 run 40). Measured 2026-10-13 on master
    ``579a24ca``: a key starting at offset 70 of the stream buffer, windowed at 80, left
    ``sk-A1b2C3d`` — 9 characters of a live key — in ``.emrg/emrg-client.log``, where the
    order below leaves ``***``.

    ``width`` is a display choice and stays the caller's (the ``DONE`` line reads 80); the
    rule is only the order. The whole value goes through the rule, so a caller pays one scan
    of it — for this site, once per completed turn.
    """
    return redact_string(text)[:width]


async def interactive(init_auto_evolve: bool = False, console=None):
    """Run one TUI session; ``console`` receives the messages a user must read.

    ``run_client`` passes the terminal stream as it was *before* it installed
    the stderr containment (rant 2026-09-14T21:50:54), because by the time
    this coroutine runs ``sys.stderr`` is already the crash-log sink. Called
    directly (tests, embedding), ``sys.stderr`` is used as-is.
    """
    console = console if console is not None else sys.stderr
    if not sys.stdin.isatty():
        print("This client requires a real terminal (TTY).", file=console); return

    try: conn = await daemon_manager.ensure_connected()
    except Exception as e:
        print(f"Failed to connect to emrgd: {e}", file=console); return
    logger.info("connected to emrgd")

    # Session setup
    cwd = os.getcwd()
    session_id = generate_session_id(Path(cwd))
    agent_name = Path(cwd).name

    # Send init_auto_evolve if requested (before ping, so daemon
    # processes it before any user interaction starts)
    if init_auto_evolve:
        await conn.send_command("init_auto_evolve", cwd=cwd)
        # Read the response to consume it (daemon replies {"ok": ...} synchronously)
        try:
            await conn.recv(timeout=5)
        except asyncio.TimeoutError:
            pass

    await conn.send_command("ping")
    # Rant 2026-11-19T09:31:00: the window is asked for once the connection is up, so
    # the first screen already carries it instead of waiting for a turn to finish.
    # The session id rides along since issue #3072: without it the daemon answers the
    # machine's figures and "not measured" for the session side, which is a reading of
    # the machine on a line whose first number claims to be this conversation's.
    await conn.send_command("usage_window", session_id=session_id)
    term = Terminal(); stdin_fd = sys.stdin.fileno()
    stdin_queue: asyncio.Queue = asyncio.Queue()

    def _status_left(
        title: str, sid: str, model: str = "", vision: bool | None = None,
        sandbox: str | None = None,
    ) -> str:
        """Format left status: version + session title + short ID + model + 24h window."""
        return _format_status_left(title, sid, model, vision, sandbox, current_usage)
    busy = False; server_id = ""; need_new_assistant = False; session_title = ""
    # The rows this client echoed locally for its own user messages, and the ids
    # of the requests they belong to. The moment a message was written does not
    # exist in this client — only the daemon knows it, and it arrives in a frame
    # that names the request — so rows are parked here until that frame lands.
    # Keyed by request id, never "the last one": the frame is a broadcast, so a
    # peer client's turn (or a scheduled task's) reaches this client too, and
    # more than one row can be in flight while a turn is queued behind another
    # (rant 2026-10-09T09:25:00; the keyed shape is the fix for the finding on
    # #1978, where one slot let a second submit orphan the first row).
    parked_user_rows = ParkedUserRows()
    # Set from a `done` frame whose `cancelled` field is true, so a receipt that
    # arrives after the ending still finds a turn this client is showing (rant
    # 2026-09-20T12:50:13; both frame orders are measured and named in
    # receipt_is_about_a_turn_this_client_shows). Cleared when the line is told and
    # when a new turn starts.
    #
    # ⚠️ One binding, owned here and shared with the frame loop and the send path
    # (`nonlocal` at both) — the first version of this declared it in each function,
    # so `read_server`'s receipt branch read a local that no `done` had assigned
    # yet and raised UnboundLocalError out of the loop, killing the reader task
    # silently (measured, cycle cyc20260921-031413). A flag the loop reads has to
    # live where the loop and the keystrokes both look.
    turn_ended_cancelled = False
    # The other order: a peer's cancel is broadcast before its turn unwinds, so the
    # receipt arrives with nothing yet known about the ending. It is held here
    # rather than dropped, and the line is printed where the second fact lands.
    cancel_receipt_held = False
    current_model = ""  # model name tracked independently of server_id (rant 2026-08-11T20:02:43)
    # Effective image capability, as the daemon reports it (rant 2026-09-17T16:53:02).
    # None until a pong or model_set frame says — an older daemon never does.
    current_vision: bool | None = None
    # This session's sandbox tier, as the daemon reports it (rant 2026-09-30T09:30:16).
    # None until the session's snapshot or a `sandbox_set` frame says; this client
    # never decides it, it only displays what the daemon resolved.
    current_sandbox: str | None = None
    # This session's host-named writable roots, as the daemon reports them
    # (rant 2026-10-09T09:43:39). Display only, exactly like the tier above: the
    # daemon owns the list, this client renders what a frame or a session
    # snapshot says.
    current_roots: list[str] = []
    # The daemon's rolling 24-hour token window (rant 2026-11-19T09:31:00), as the last
    # `usage_window` answer gave it. None until then: display only, and this client never
    # adds anything up — the ledger is the daemon's, which is what makes the number
    # survive a session switch and a restart on both clients.
    current_usage: dict | None = None

    def _narrate_the_stop() -> None:
        """Say that the turn stopped, from whichever frame made that knowable.

        The one place the line is printed, and the one place the two facts are
        spent: it is reached by the receipt this client was still busy for, and by
        the `done{cancelled: true}` the receipt arrived *before*
        (`the_ending_completes_a_receipt_this_client_holds`). A second site would be
        a second wording waiting to drift, and two clients of one session are
        supposed to read the same statement.
        """
        nonlocal busy, _elapsed_task, _last_center
        nonlocal turn_ended_cancelled, cancel_receipt_held, turn_running
        turn_ended_cancelled = False  # spent: nothing later can borrow this ending
        cancel_receipt_held = False
        busy = False
        turn_running = False  # the turn this narrated is over
        if _elapsed_task:
            _elapsed_task.cancel()
            _elapsed_task = None
        status.elapsed = ""
        # Rant 2026-09-02T10:31:11：与 done 路径（:617）一致的标题复位——中断
        # 漏清 term.set_title 会让标题残留 [m:ss] 计时停住。
        term.set_title(f"{session_title or session_id} @ {agent_name}")
        chat.add("system", CANCELLED_LINE)
        _last_center = server_id or "emrg"
        status.update(center=_last_center)
        chat.dirty = True; term.render()

    status = StatusLine(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center="connecting...")
    inp = InputWidget(); chat = ChatHistory()
    term.mount(status=status, composer=inp, chat=chat)

    loop = asyncio.get_event_loop()
    history, paste_mode, stream_buffer = [], False, ""
    _pending_images: list[dict] = []  # images accumulated during current input
    history_index: int = -1  # -1 = editing, 0..len-1 = navigating history
    history_saved_input: str = ""  # saved input when navigating history
    msg_count = 0
    _welcomed = False  # show welcome message once on first connect
    _request_start: float = 0.0  # timestamp when current request started
    _elapsed_task: asyncio.Task | None = None  # background timer task
    # Whether the **session's** turn is running — the daemon's fact, fed by
    # `turn_start` / `done` / the resume snapshot, and the lifetime of the elapsed
    # timer (requirement 3). `busy` keeps its own meaning: this client's send is in
    # flight, which is what the queue logic asks about; ESC asks both facts through
    # `esc_stops_the_session_turn`, so a turn this client did not start is stoppable.
    turn_running: bool = False
    # P1 queue-injection client side (daemon #655): messages sent while the
    # session is busy are queued daemon-side (task_queued). Track them here so
    # `queued_requeue` can re-send with the same request id (without re-adding
    # chat rows) and `queued_cancelled` clears on abort/disconnect.
    _queued_sends: list[dict] = []  # {"id", "prompt", "images"}

    def _short_path(p: str) -> str:
        home = os.path.expanduser("~")
        if p.startswith(home):
            p = "~" + p[len(home):]
        if len(p) > 30:
            p = "…" + p[-29:]
        return p

    def _update_left_extra() -> None:
        if msg_count > 0:
            status.update(left_extra=f"· {msg_count} msgs · {_short_path(cwd)}")
        else:
            status.update(left_extra="Enter=send  Esc=quit  /help")
    _update_left_extra()

    _status_base: str = ""  # base center text without timer, for elapsed timer overlay
    _last_center: str = ""  # last center text set via status.update, for timer overlay

    async def _run_elapsed_timer() -> None:
        """Background task: update status line elapsed time and terminal title every second.

        Lives as long as the **session's** turn (`turn_running`), not as long as this
        client's send (`busy`): a peer client's turn, or a scheduled task's, is on
        screen and is what the host opened the session to watch (requirement 3).
        """
        nonlocal _request_start
        while turn_running:
            try:
                elapsed = int(time.time() - _request_start)
                mins, secs = divmod(elapsed, 60)
                timer = f"[{mins}:{secs:02d}]"
                status.elapsed = timer
                term.set_title(f"{timer} {session_title or session_id} @ {agent_name}")
                term.render()
            except Exception as e:
                logger.error("elapsed timer error: %s", e)
            await asyncio.sleep(1)

    def _ensure_elapsed_timer() -> None:
        """Start the elapsed timer unless one is already running.

        `done` finishes the timer by cancelling it and clearing the handle, but a
        turn can also end without this client seeing that frame — a `turn_end`, an
        error ending, a session switch — and then the task has stopped while the
        handle still points at it. Asking `is None` alone would read "a timer is
        running" and start nothing, leaving the new turn untimed; asking `done()`
        as well is what keeps the handle and the truth together.
        """
        nonlocal _elapsed_task
        if _elapsed_task is None or _elapsed_task.done():
            _elapsed_task = asyncio.create_task(_run_elapsed_timer())

    _tool_start_times: dict[str, float] = {}  # track tool start time by tool_call_id for timing logs

    # Selector state — each selector has an active flag, widget ref, and pending flag.
    session_sel = SelectorState()
    delete_sel = SelectorState()
    agent_sel = SelectorState()
    model_sel = SelectorState()
    sandbox_sel = SelectorState()
    rewind_sel = SelectorState()
    task_sel = SelectorState()
    tool_sel = SelectorState()  # Tab: the tool-detail selector (rant 2026-09-30T09:17:54)
    _rant_agent: str | None = None  # Set after agent selection, used on next Enter
    _skills_confirm: tuple | None = None  # (skill_name, install_cmd) — next Enter answers the prompt
    # (request_id, question, deadline) while the daemon is waiting on this
    # client's answer to an escalation request — the next line typed is the
    # answer (rant 2026-09-29T15:52:38.987951+08:00, requirement 1). The
    # deadline is this client's backstop for the daemon's own timeout: a line
    # typed after it is a prompt, never an answer.
    _approval_pending: tuple | None = None
    # /task-session (rant 2026-09-17T18:36:08). `_task_list_intent` is set by the
    # command that asked for the list, so the picker can be built with the right
    # intent; `_task_open_pending` holds the (cwd, session_id) a confirmed pick
    # asked the daemon to resume, and is applied only when the daemon says the
    # session exists — a task that has never run must not move the client's cwd.
    _task_list_intent: str = "trigger"
    _task_open_pending: tuple[str, str] | None = None
    # /login 正在等授权的那一次：设备码、服务给的间隔、下一次该问的时刻（design §04）。
    # 时钟挂在下面收帧循环里——它本来就每 0.1 秒醒一次——不再起第二个时间源。
    _login_pending: dict | None = None
    # `get_config_result` 的两种来意：开局那句提示（"gate"）与 `/profile` 的列表（"profiles"）。
    _config_intent: str = "gate"
    # `/profile <name>` 点名了一个账号里还没有的 profile 时，那次切换按"建一个再选它"来办；
    # 名字留在这里，等 daemon 的 `not_found` 回来认领。
    _profile_create_name: str = ""
    # The session a `resolve_session_cwd` was asked about, waiting for its answer
    # (rant 2026-09-29T15:52:49, requirement 6). Held separately from the tuple
    # above because the cwd is exactly what is not yet known when the question is
    # asked — the pair can only be completed once the daemon answers.
    _resume_pending_sid: str | None = None
    # The session whose history replay is in flight, with the meta the resume
    # answer carried (rant 2026-09-29T15:52:49, requirement 4): the rows are
    # rendered from the daemon's answer rather than read off disk, so the one
    # thing the replay path must remember is what it asked about. The meta rides
    # along because the "Resumed session" line is written after the rows it
    # summarises, not before them.
    _replay_pending: tuple[str, dict] | None = None

    # A rewind's own two pieces of state (issue #2384). `_rewind_fill` is the text of
    # the message the host picked, whole, waiting for the honoured answer; a rewind
    # that fails must leave the input box alone rather than clobber a draft with the
    # text of a cut that did not happen. `_rewind_replay` names the redraw question
    # in flight, so its answer is painted as a rewind rather than as a picker fill.
    _rewind_fill: str = ""
    _rewind_replay: dict | None = None

    # Command autocomplete state (shows dropdown when user types /)
    _autocomplete_active = False
    _autocomplete_widget: CommandDropdown | None = None

    # Render throttling: limit renders during streaming to ~60fps
    _last_render_time = 0.0
    _RENDER_MIN_INTERVAL = 0.016  # ~60fps

    def _render_throttled():
        nonlocal _last_render_time
        now = time.monotonic()
        if now - _last_render_time >= _RENDER_MIN_INTERVAL:
            _last_render_time = now
            term.render()

    async def read_server():
        nonlocal stream_buffer, status, history, chat, busy, server_id, need_new_assistant, session_id, session_title, msg_count, _welcomed
        nonlocal history_index, history_saved_input
        nonlocal turn_ended_cancelled, cancel_receipt_held
        nonlocal current_model, current_vision, current_sandbox, current_roots
        nonlocal current_usage
        nonlocal _last_center, _elapsed_task, conn
        nonlocal _request_start, turn_running
        # /task-session: the daemon's verdict on a task's session decides whether
        # the client moves into that task's agent at all (rant 2026-09-17T18:36:08).
        nonlocal cwd, agent_name, _task_list_intent, _task_open_pending
        nonlocal _resume_pending_sid
        nonlocal _replay_pending
        nonlocal _rewind_fill, _rewind_replay
        nonlocal _login_pending, _config_intent
        nonlocal _profile_create_name

        async def _reconnect():
            """Attempt reconnection — blocks until successful."""
            nonlocal conn, busy, _elapsed_task
            nonlocal _resume_pending_sid, _replay_pending, _rewind_replay
            # stop elapsed timer
            if _elapsed_task is not None:
                _elapsed_task.cancel(); _elapsed_task = None
            busy = False  # pending request is lost
            _queued_sends.clear()  # daemon drops the queue on disconnect (queued_cancelled)
            # Every marker here names a question whose answer died with the
            # connection, and each is matched by session id alone — so a stale one
            # is not inert, it takes the *next* answer for that session. A fresh
            # `/rewind` asks for the rows its picker draws and would have them
            # painted as a rewind redraw instead: no selector, and a note about a
            # cut that never happened (issue #2390). They are dropped with the
            # queue, for the same reason.
            _resume_pending_sid = None
            _replay_pending = None
            _rewind_replay = None
            chat.add("system", "⏸ server connection lost — reconnecting...")
            status.update(center="reconnecting...")
            term.render()
            # close stale connection
            try: await conn.close()
            except Exception: pass
            # Rant 2026-08-09T13:16:36 ⑤: spawn 节流命中后提示宿主手动启动
            # （否则每 1s 静默重试 spawn 一台新 daemon，Windows 上即弹窗风暴）。
            _throttle_warned = False
            while True:
                try:
                    await asyncio.sleep(1)
                    conn = await daemon_manager.ensure_connected()
                    await conn.send_command("ping")
                    logger.info("reconnected to emrgd")
                    chat.add("system", "✓ server reconnected")
                    status.update(center=server_id or "emrg")
                    term.render()
                    return
                except RuntimeError as e:
                    if "failed to start after" in str(e) and not _throttle_warned:
                        _throttle_warned = True
                        chat.add("system", f"⚠ {e}")
                        status.update(center="daemon down — run 'emrg server'")
                        term.render()
                    continue
                except Exception:
                    continue

        while True:
            try:
                data = await conn.recv(0.1)
            except asyncio.TimeoutError:
                continue
            except ConnectionClosed:
                await _reconnect()
                continue
            # /login 的轮询时钟：这个循环本来就每 0.1 秒醒一次，迟到一步就补问一次。
            # 计时器属于客户端（daemon 一次只答一次轮询），所以取消也就是把这个字典清空。
            if _login_pending is not None and time.monotonic() >= _login_pending["next_at"]:
                _login_pending["next_at"] = time.monotonic() + _login_pending["interval"]
                try:
                    await conn.send_command("login_poll", device_code=_login_pending["device_code"])
                except ConnectionClosed:
                    await _reconnect()
                    continue
            if data is None:
                continue
            try:
                if "uptime_seconds" in data:
                    ident = data.get("identity", {}); hid = ident.get("instance_id", "?")[:8]
                    host = ident.get("host_name", "?")
                    model = data.get("model", "")
                    if model:
                        current_model = model
                    # The effective image capability, decided daemon-side by the
                    # priority rule (rant 2026-09-17T16:53:02). Reported on the
                    # pong so a client that just connected is not blind until its
                    # first `/model`; an older daemon simply omits the key and the
                    # segment stays as it was.
                    if isinstance(data.get("vision"), bool):
                        current_vision = data["vision"]
                    server_id = f"{hid} @ {host}"
                    if not _welcomed:
                        _welcomed = True
                        import emrg
                        ver = getattr(emrg, "__version__", "dev")
                        chat.add("system", f"EMRG {ver}  |  {server_id}\nType /help for shortcuts, or just start chatting.")
                        # 未登录的机器连任务都发不出去（daemon 用 `unconfigured:` 拒绝），
                        # 所以开局问一次配置，把该走的命令说出来；只问这一次，之后的提示
                        # 由 /login 与 /profile 给。
                        _config_intent = "gate"
                        await conn.send_command("get_config")
                    status.update(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center=server_id)
                    term.set_title(f"{session_title or session_id} @ {agent_name}")
                    term.render(); continue

                # P1 queue-injection client side (daemon #655): messages sent
                # while the session is busy are queued daemon-side and injected
                # at the next round boundary. The TUI tracks them so a
                # queued_requeue re-sends with the same request id.
                if data.get("type") == "task_queued":
                    # Daemon queued our task (session busy). The user row is
                    # already shown; confirm the queue position.
                    pos = data.get("position", 0)
                    chat.add("system", f"⏳ Queued (position {pos}) — will run after the current turn.")
                    chat.dirty = True; term.render()
                    continue

                if data.get("type") == "steer_committed":
                    # Injected into the running turn — no longer needs requeue.
                    # This is also the frame that carries the moment for a
                    # message typed while the turn was running: its record has
                    # two producers and this is the second one, so the live row
                    # needs the same fill the `user_message` branch does
                    # (finding on #1978). Without it the clock appeared only
                    # after a reopen, which is the divergence the rant names.
                    rid = data.get("request_id", "")
                    if rid:
                        _queued_sends[:] = [q for q in _queued_sends if q.get("id") != rid]
                        if parked_user_rows.fill(rid, str(data.get("timestamp") or "")):
                            chat.dirty = True
                            _render_throttled()
                    continue

                if data.get("type") == "queued_requeue":
                    # Turn ended with queued messages never injected — re-send
                    # them through the normal path (the daemon lock is released
                    # now). Rows were already added at the original submit, so
                    # do NOT re-add them or double-count msg_count.
                    ids = set(data.get("request_ids", []) or [])
                    to_resend = [q for q in _queued_sends if q.get("id") in ids]
                    _queued_sends.clear()
                    if to_resend:
                        was_busy = busy
                        turn_ended_cancelled = False  # a new turn is this client's to show
                        cancel_receipt_held = False   # and no earlier receipt is this turn's
                        busy = True; need_new_assistant = True; stream_buffer = ""
                        turn_running = True  # this turn is on screen from now on
                        _request_start = time.time()
                        _ensure_elapsed_timer()
                        for i, q in enumerate(to_resend):
                            rid = await conn.send_task(
                                session_id=session_id, cwd=cwd, prompt=q["prompt"],
                                images=q.get("images"), id=q["id"],
                            )
                            # Track every re-sent message the daemon will queue:
                            # re-send #1 starts a new turn (busy=True above), so
                            # re-sends #2+ arrive while busy and get queued
                            # daemon-side (task_queued) — untracked they would be
                            # silently lost at the next queued_requeue. Also
                            # track all re-sends when a turn was already running
                            # (multi-client). steer_committed removes ids that
                            # get injected mid-turn, so the loop converges.
                            if was_busy or i > 0:
                                _queued_sends.append({"id": rid, "prompt": q["prompt"], "images": q.get("images")})
                        chat.add("system", f"→ Re-sending {len(to_resend)} queued message(s).")
                        chat.dirty = True; term.render()
                    continue

                if data.get("type") == "queued_cancelled":
                    if _queued_sends:
                        _queued_sends.clear()
                        chat.add("system", "⏹ Queued message(s) cancelled.")
                        chat.dirty = True; term.render()
                    continue

                # Tool lifecycle: create a ToolCard on start, update on end.
                if data.get("type") == "tool_start":
                    ts = ToolStart.from_dict(data)
                    _tool_start_times[ts.tool_call_id] = time.time()
                    # Rant 2026-08-19T10:35:24: display the agent's intent
                    # (why this call happened) as the card header when present;
                    # fall back to formatted args.
                    display = ts.intent if ts.intent else _format_args(ts.arguments, ts.tool_name)
                    # The card carries the call's arguments and its id (rant
                    # 2026-09-30T09:17:54): they used to live in a separate dict
                    # that `tool_end` popped, so by the time the detail selector
                    # ran there was nothing on the card to show as input. One
                    # holder, not two.
                    card = ToolCard(
                        name=ts.tool_name,
                        command=display,
                        status="running",
                        tool_call_id=ts.tool_call_id,
                        arguments=ts.arguments,
                        # Printed as handed over: which call of its batch this is was
                        # decided in the daemon (rant 2026-10-20T12:22:21).
                        call_label=ts.call_label,
                    )
                    chat.add(card)
                    _last_center = f"running {ts.tool_name}..."
                    status.update(center=_last_center)
                    _render_throttled()
                    continue

                if data.get("type") == "tool_end":
                    te = ToolEnd.from_dict(data)
                    elapsed = time.time() - _tool_start_times.pop(te.tool_call_id, time.time())
                    logger.info("tool %s %s in %.2fs", te.tool_name,
                                "FAILED" if te.error else "done", elapsed)
                    # The card for this call, found by the daemon's id rather than
                    # by position: it holds the arguments the summaries below read
                    # (rant 2026-09-30T09:17:54), and `last_tool_card()` stays the
                    # fallback for a stream that lost the start frame.
                    card = chat.tool_card_by_id(te.tool_call_id) or chat.last_tool_card()
                    args = card.arguments if (card is not None and card.name == te.tool_name) else {}
                    # Show diff for successful edit operations
                    if te.tool_name == "edit" and not te.error and args:
                        old_str = args.get("old_string", "")
                        new_str = args.get("new_string", "")
                        if old_str or new_str:
                            diff_widget = Diff(
                                old=old_str,
                                new=new_str,
                                old_label="old",
                                new_label="new",
                                mode="unified",
                            )
                            chat.add(diff_widget)
                    # Show summary for successful write operations
                    elif te.tool_name == "write" and not te.error and args:
                        fp = args.get("file_path", "?")
                        short_fp = f"…/{PurePath(fp).name}" if len(fp) > 50 else fp
                        content_len = len(args.get("content", ""))
                        chat.add("system", f"✓ Wrote {content_len} bytes to {short_fp}")
                    if card and card.name == te.tool_name:
                        card.update(
                            "failed" if te.error else "done",
                            output=te.content,
                            elapsed=elapsed,
                        )
                    else:
                        # Fallback: no matching start card
                        prefix = "✗ " if te.error else "✓ "
                        chat.add("tool", f"{prefix}{te.tool_name} result")
                    chat.dirty = True  # ToolCard updated inside; force ChatHistory re-render
                    need_new_assistant = True
                    _last_center = server_id or "emrg"
                    status.update(center=_last_center)
                    # Title managed by _run_elapsed_timer during busy — don't overwrite
                    term.render()
                    continue

                if data.get("type") == "cancelled":
                    # The receipt, not the Esc that asked for it, is what ends the
                    # turn (rant 2026-09-20T12:50:13). It reaches this client in
                    # either order relative to the ending it reports — the asker's
                    # own cancel broadcasts it *after* the turn unwinds and clears
                    # `busy` first, a peer's broadcasts it *before* — so the two
                    # facts are asked here and in the `done` branch below, and the
                    # line is printed by whichever frame finishes the sentence.
                    line = cancelled_line(data, session_id)
                    if line:
                        if receipt_is_about_a_turn_this_client_shows(
                            busy=busy, turn_ended_cancelled=turn_ended_cancelled
                        ):
                            _narrate_the_stop()
                        else:
                            # Nothing here says a turn stopped yet, and the frame
                            # that would is still in flight: keep the receipt.
                            cancel_receipt_held = True
                    continue

                if data.get("type") == "user_message":
                    # The daemon writes the host's message and tells every client
                    # the moment it did (rant 2026-10-09T09:25:00). This client
                    # already put its own row on screen at submit — echoing text
                    # is instant and must stay instant — so the clock is filled in
                    # here, from the daemon's value, which is why a reopen shows
                    # the same one.
                    #
                    # Matched by request id inside `parked_user_rows`, never by
                    # "the last user row": the frame is a broadcast, so a peer
                    # client's turn (or a scheduled task's) reaches this client
                    # too, and position would let it stamp a row belonging to
                    # someone else's message. More than one row can be parked at
                    # once, which is why the match is a lookup and not a
                    # comparison against one stored id.
                    if parked_user_rows.fill(
                            str(data.get("request_id") or ""),
                            str(data.get("timestamp") or "")):
                        chat.dirty = True
                        _render_throttled()
                    elif data.get("content"):
                        # Another client sent it (host, 2026-12-16): this TUI never drew a
                        # row for it, so the broadcast's text becomes one.
                        parked_user_rows.park(
                            str(data.get("request_id") or ""),
                            chat.add("user", str(data.get("content") or "")),
                        )
                        parked_user_rows.fill(
                            str(data.get("request_id") or ""),
                            str(data.get("timestamp") or ""),
                        )
                        chat.dirty = True
                        _render_throttled()
                    continue

                if data.get("type") == "turn_start":
                    # Rant 2026-09-02T10:36:26：daemon 权威 turn 开始帧——把本地计时
                    # 对齐到实际执行时刻（排队请求目前从发送时刻起算，计时偏大）。
                    # started_at 为 epoch 秒。
                    #
                    # Rant 2026-09-27T18:41:52 要求 3：这段曾以 `busy`（本端发起的轮）
                    # 为前提，于是别人发起的轮——对端客户端、或定时任务——在本端只字不提；
                    # 现在按 daemon 的帧开始计时（`turn_running`），谁的轮都显示。
                    #
                    # A held receipt expires at this boundary (the peer order above): it
                    # belongs to the turn that just ended, and the daemon broadcasts
                    # `turn_start` for every turn of the session, so a hold can never
                    # outlive it. Without this it would also answer the cancelled `done`
                    # of a *later* turn cut off by a disconnect — the one cancel that
                    # broadcasts no receipt of its own — and print an interruption under
                    # that turn instead.
                    cancel_receipt_held = False
                    # The tier this turn runs at travels with the frame (rant
                    # 2026-09-30T09:30:16): a session nobody has set a tier on
                    # still shows what its turns are confined to, and a change made
                    # in another client lands here on the next turn as well as in
                    # the `sandbox_set` broadcast. Display only — the daemon resolved
                    # it, and this client never decides a tier.
                    sandbox_now = data.get("sandbox")
                    if sandbox_now and sandbox_now != current_sandbox:
                        current_sandbox = sandbox_now
                        status.update(
                            left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox),
                            center=_last_center,
                        )
                    started = turn_start_instant(data)
                    if started is not None:
                        _request_start = started
                        turn_running = True
                        _ensure_elapsed_timer()
                        logger.info("turn_start aligned: _request_start=%.3f", _request_start)
                    # A turn starting means the one before it finished, so the 24-hour
                    # window has moved: re-read it (rant 2026-11-19T09:31:00). Same
                    # source as the GUI's reading, and the same three segments, each
                    # with this session's share beside the machine's (issue #3072).
                    await conn.send_command("usage_window", session_id=session_id)
                    continue

                if data.get("type") == "usage_window":
                    # The daemon's answer (rant 2026-11-19T09:31:00), stored as it came:
                    # this client shows the three segments and never adds them up. The
                    # session's share rides beside them since issue #3072, kept under
                    # the key the daemon used (`session`) so a reader cannot mistake one
                    # reading for the other; `None` there is "not measured", never the
                    # machine figure repeated.
                    answer_session = data.get("session")
                    current_usage = {
                        "input": data.get("input"),
                        "cache": data.get("cache"),
                        "output": data.get("output"),
                        "session": answer_session if isinstance(answer_session, dict) else None,
                    }
                    status.update(
                        left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox),
                        center=_last_center,
                    )
                    continue

                resp = TaskResponse.from_dict(data)
                if resp.delta and resp.content:
                    if need_new_assistant:
                        md = StreamingMarkdown()
                        md.feed(resp.content)
                        chat.add(md)
                        stream_buffer = resp.content
                        need_new_assistant = False
                    else:
                        stream_buffer += resp.content
                        md = chat.last_markdown()
                        if md:
                            md.feed(resp.content)
                            chat.dirty = True
                        else:
                            # Fallback: no StreamingMarkdown found, use plain text
                            chat.update_last(stream_buffer)
                    logger.debug("ROWS after delta: %d [%s]", len(chat.rows),
                        _rows_for_log(chat.rows, 30))
                    _last_center = "streaming..."
                    status.update(center=_last_center); _render_throttled()
                if resp.done:
                    logger.info("response complete, %d chars", len(stream_buffer) if stream_buffer else 0)
                    # The rule first, the window second (issue #2166): the handler's filter
                    # (#2159) cannot cover this record, because `stream_buffer[:80]` hands it
                    # an already-cut argument and a credential the cut lands inside stops
                    # matching the rule's patterns.
                    logger.debug("DONE: stream_buffer=%r", _redacted_window(stream_buffer, 80))
                    # Why this turn ended, read off the frame that ended it
                    # (rant 2026-09-20T12:50:13): a cancel's receipt arrives *after*
                    # this frame, because the daemon awaits the turn it owns before
                    # broadcasting it, so the receipt's own turn is already past
                    # `busy` by then. False for every other outcome, so an unrelated
                    # receipt cannot borrow this turn's ending.
                    turn_ended_cancelled = data.get("cancelled") is True
                    busy = False
                    turn_running = False  # the session's turn is over, whoever started it
                    # The round has just been recorded, so both readings moved — the
                    # session's because this conversation is the one that spent, the
                    # machine's because it always does. Re-read here and not only at the
                    # next `turn_start`, which is a whole turn away (issue #3072 item 8).
                    await conn.send_command("usage_window", session_id=session_id)
                    # The reply's own moment, written by the daemon into the record
                    # and sent on the frame that ends the turn — the live row must
                    # show what a reopen will read, and this client has no clock of
                    # its own to offer (rant 2026-10-09T09:25:00). Absent on the
                    # endings that persist no reply (cancel, max rounds, error), so
                    # the row keeps the empty clock those replies deserve.
                    _reply_stamp = str(data.get("timestamp") or "")
                    if _reply_stamp:
                        _md = chat.last_markdown()
                        if _md is not None:
                            _md.timestamp = _reply_stamp
                            _md.dirty = True
                            chat.dirty = True
                    # Cancel elapsed timer
                    if _elapsed_task:
                        _elapsed_task.cancel()
                        _elapsed_task = None
                    status.elapsed = ""
                    if stream_buffer:
                        # Final flush: if streaming markdown, it already has content;
                        # if plain text fallback, update the ChatRow
                        md = chat.last_markdown()
                        if not md:
                            chat.update_last(stream_buffer)
                        stream_buffer = ""
                    # Show hints from server (e.g. max tool rounds exceeded)
                    if resp.content and ("Exceeded" in resp.content or "exceeded" in resp.content.lower()):
                        chat.add("system", f"⚠ {resp.content}  Try '继续' to resume.")
                    _last_center = server_id or "emrg"
                    status.update(center=_last_center)
                    term.set_title(f"{session_title or session_id} @ {agent_name}")
                    # rant 21:52:18: daemon's done frame reports the authoritative
                    # current-context message count (system + history + tool results);
                    # fall back to the local +1 approximation when absent.
                    if data.get("context_messages") is not None:
                        msg_count = int(data["context_messages"])
                    else:
                        msg_count += 1
                    _update_left_extra()
                    term.render()
                    # The other half of the receipt's sentence: a peer's cancel
                    # broadcasts the receipt before its turn unwinds, so this is the
                    # frame that says *why* the turn ended, and the line becomes true
                    # here. Printed after the buffer flush above, so the system row it
                    # adds is the last row and cannot be overwritten by that flush.
                    if the_ending_completes_a_receipt_this_client_holds(
                        receipt_held=cancel_receipt_held,
                        turn_ended_cancelled=turn_ended_cancelled,
                    ):
                        _narrate_the_stop()
                    # Spent either way: a held receipt is about one ending, and a
                    # cancel that arrived too late must not narrate under the next one.
                    cancel_receipt_held = False
                if "error" in data:
                    err = data["error"]; logger.error("server error: %s", err)
                    chat.add("system", f"Error: {err}"); term.render()

                # Clear result
                if data.get("type") == "clear_result":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Clear failed: {err}")
                    else:
                        # Clear the TUI chat display
                        chat.rows.clear()
                        # The rows parked for this session's unsent moments go
                        # with it: their frames named a transcript that no longer
                        # exists (rant 2026-10-09T09:25:00).
                        parked_user_rows.clear()
                        chat.dirty = True
                        chat.add("system", "Session cleared — starting fresh.")
                        msg_count = 0
                        _update_left_extra()
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Session deleted
                if data.get("type") == "session_deleted":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Delete failed: {err}")
                    else:
                        deleted_sid = data.get("session_id", "")
                        chat.add("system", f"🗑 Session {deleted_sid} deleted.")
                        if deleted_sid == session_id:
                            # Deleted the current session — create a new one
                            new_sid = generate_session_id(Path(cwd))
                            session_id = new_sid
                            session_title = ""
                            # A brand-new session has no tier of its own yet: the
                            # previous session's must not be shown against it (the
                            # next turn's `turn_start` says what it really runs at).
                            # The same is true of the host-named writable roots —
                            # they belong to the session that was named, and a new
                            # one starts with none (rant 2026-10-09T09:43:39 §9).
                            current_sandbox = None
                            current_roots = []
                            chat.rows.clear()
                            chat.dirty = True
                            chat.add("system", f"Created new session {new_sid} — continue chatting.")
                            status.update(left=_status_left("", new_sid, current_model, current_vision, current_sandbox), center=server_id or "emrg")
                            term.set_title(f"{new_sid} @ {agent_name}")
                            msg_count = 0
                            _update_left_extra()
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Rewind result
                if data.get("type") == "rewind_result":
                    nonlocal _rewind_fill
                    err = data.get("error", "")
                    result_sid = data.get("session_id") or session_id
                    if err:
                        chat.add("system", f"Rewind failed: {err}")
                        # The cut did not happen, so the text the picker handed over
                        # is not a rewind's to fill: the input box keeps whatever the
                        # host had in it.
                        _rewind_fill = ""
                    elif result_sid != session_id:
                        # Another client rewound a session this one is not showing.
                        # Its records changed, this screen's did not — repainting here
                        # would show one session's history under another's name.
                        chat.add("system",
                                 f"Session {result_sid} was rewound by another client.")
                    else:
                        # The conversation survives the cut, so the screen is rebuilt
                        # from the daemon's records rather than blanked (issue #2384):
                        # clearing the chat area and printing a count erased everything
                        # the host had just chosen to keep. This is the same path
                        # `/resume` redraws by (rant 2026-09-29T15:52:49).
                        chat.rows.clear()
                        parked_user_rows.clear()
                        chat.dirty = True
                        msg_count = 0
                        info = {
                            "session_id": session_id,
                            "record_index": data.get("record_index"),
                            "removed": data.get("removed_count", 0),
                            "kept": data.get("kept_count", 0),
                        }
                        # The message the host picked goes back in the input box, whole
                        # and editable: `/rewind` means "that was wrong, let me say it
                        # again", and the text has been in hand since the picker was
                        # filled (`_rewind_fill_text`). Never sent — the host decides.
                        fill = _rewind_fill
                        _rewind_fill = ""
                        inp.text = fill
                        inp.cursor = len(fill)
                        inp.dirty = True
                        _rewind_replay = info
                        await conn.send_command(
                            "list_history", **_rewind_replay_request(session_id, cwd))
                        _update_left_extra()
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Compact result
                if data.get("type") == "compact_result":
                    # Skip progress notifications (auto-compact "compacting..." messages)
                    if data.get("auto") and data.get("messages_compacted", 1) == 0:
                        continue
                    compacted = data.get("messages_compacted", 0)
                    summary = data.get("summary", "")
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Compact failed: {err}")
                    else:
                        chat.add("system",
                            f"Compact complete — {compacted} messages compressed into summary.\n"
                            f"Summary: {summary[:200]}..."
                        )
                    # Rant 2026-09-02T10:31:11：auto-compact 可在 tool loop round 之间
                    # 触发（turn 未结束）——此时 compact_result 是旁路事件，绝不能把
                    # busy 置 False（否则 _run_elapsed_timer 的 while turn_running 退出，
                    # 计时器死亡、状态栏 elapsed 被清空、终端标题残留停住）。仅当 turn
                    # 空闲（手动 /compact）时才按终态处理。msg_count 两种情况下都应减去。
                    if not busy:
                        busy = False
                        status.elapsed = ""
                        status.update(center=server_id or "emrg")
                    msg_count = max(0, msg_count - compacted)
                    _update_left_extra()
                    term.render()
                    continue

                # An escalation approval question (rant
                # 2026-09-29T15:52:38.987951+08:00, requirement 1): the daemon
                # blocks the confined call until this client answers, and a
                # client that never answers is a refusal, so the question is
                # shown where the host is already typing rather than in a modal
                # the TUI does not have.
                if data.get("type") == "approval_request":
                    nonlocal _approval_pending
                    question = str(data.get("question", ""))
                    _approval_pending = (
                        str(data.get("request_id", "")),
                        question,
                        # The client's own deadline (rant 2026-09-29T15:52:38.987951+08:00
                        # follow-up): the daemon refuses the call after this long, so a
                        # line typed after that is a prompt, not an answer. The frame
                        # below normally clears the state first — this is the backstop
                        # for a client that never received it.
                        time.monotonic() + APPROVAL_TIMEOUT_SECONDS,
                    )
                    chat.add("system",
                        f"⚠️ The daemon asks for approval — {question}\n"
                        f"Type `yes` to allow it for this one call, or anything "
                        f"else to refuse.")
                    status.update(center="approval needed — yes/no")
                    _render_throttled()
                    continue

                # The question is over — answered, refused, expired, or cancelled
                # under the turn (rant 2026-09-29T15:52:38.987951+08:00
                # follow-up). Without this the TUI held the question until the
                # host typed something, and a *prompt* typed after the timeout was
                # swallowed as the answer while the daemon had already refused the
                # call. An outcome the host's own answer produced needs no line —
                # the line above it already said what they chose — so only the two
                # endings they did *not* cause are reported here.
                if data.get("type") == "approval_resolved":
                    request_id = str(data.get("request_id", ""))
                    if approval_resolution_closes(_approval_pending, request_id):
                        _approval_pending = None
                        outcome = str(data.get("outcome", ""))
                        if outcome == "timed_out":
                            chat.add("system",
                                "The approval question expired unanswered — that "
                                "call stays at its default tier.")
                        elif outcome == "cancelled":
                            chat.add("system",
                                "The approval question was cancelled with the turn "
                                "— no answer was needed.")
                        status.update(center=server_id or "emrg")
                        _render_throttled()
                    continue

                # Sessions list
                if data.get("type") == "sessions_list":
                    nonlocal session_sel, delete_sel
                    sessions = data.get("sessions", [])
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                        session_sel.pending = False
                        delete_sel.pending = False
                    elif delete_sel.pending and sessions:
                        # /delete interactive mode — current session on top with (current) tag
                        delete_sel.pending = False
                        reordered = []
                        if sessions:
                            # Move current session to top
                            for s in sessions:
                                if s.get("session_id") == session_id:
                                    reordered.append(s)
                                    break
                            for s in sessions:
                                if s.get("session_id") != session_id:
                                    reordered.append(s)
                        delete_sel.widget = SessionSelector(reordered, current_session_id=session_id)
                        delete_sel.active = True
                        chat.add(delete_sel.widget)
                        status.update(center="select session to delete: ↑↓ Enter Esc  (j/k vim) — no confirmation")
                    elif session_sel.pending and sessions:
                        # Enter interactive selection mode
                        session_sel.pending = False
                        session_sel.widget = SessionSelector(sessions)
                        session_sel.active = True
                        chat.add(session_sel.widget)
                        status.update(center="select session: ↑↓ Enter Esc  (j/k vim)")
                    else:
                        session_sel.pending = False
                        if sessions:
                            # /sessions also enters interactive selection mode
                            session_sel.widget = SessionSelector(sessions)
                            session_sel.active = True
                            chat.add(session_sel.widget)
                            status.update(center="select session: ↑↓ Enter Esc  (j/k vim)")
                        else:
                            chat.add("system", "No saved sessions yet. Start chatting to create one.")
                    term.render()
                    continue

                # The prompts the host typed in **this** session (issue #2349). The
                # daemon owns them, so this is an adoption rather than a merge: the list
                # is what the session's file holds, which is what makes recall survive a
                # client restart, a rewind, a compaction, and the other client.
                if data.get("type") == "input_history":
                    err = data.get("error", "")
                    if err:
                        # Recall is a convenience; failing to load it must not take the
                        # session down. Said once, on the transcript, because a silently
                        # empty list and a list that could not be read look identical to
                        # the arrow keys.
                        chat.add("system", f"Could not load input history: {err}")
                        term.render()
                        continue
                    if data.get("session_id") == session_id:
                        history[:] = [
                            str(entry.get("text", ""))
                            for entry in data.get("entries", [])
                            if entry.get("text")
                        ]
                        history_index = -1
                        history_saved_input = ""
                    continue

                # History list (for /rewind)
                if data.get("type") == "history_list":
                    nonlocal rewind_sel
                    # The answer to a rewind's own redraw question (issue #2384).
                    # Told apart the same way the resume answer below is — by the
                    # question that asked it — so neither a replay nor a picker fill
                    # can be painted as the other.
                    if _rewind_replay is not None and data.get("session_id") == _rewind_replay["session_id"]:
                        info = _rewind_replay
                        _rewind_replay = None
                        err = data.get("error", "")
                        if err:
                            # The cut itself succeeded, so the session is shorter
                            # than it was; what failed is redrawing it. Saying that
                            # is the difference between "your transcript is gone"
                            # and "it could not be read back".
                            chat.add("system",
                                     f"Rewound, but the transcript could not be reloaded: {err}")
                            status.update(center=server_id or "emrg")
                            term.render()
                            continue
                        records = data.get("messages", [])
                        rows = _replay_rows(records)
                        # A message record is one message; the tool results and the
                        # compaction summaries in the same list are not, which is
                        # why this counts kinds rather than rows (`_rewind_note`
                        # keeps the same distinction in the line below).
                        msg_count = sum(
                            1 for r in records
                            if isinstance(r, dict) and r.get("kind") == "message"
                        )
                        _paint_replay_rows(chat, rows)
                        chat.add("system", _rewind_note(
                            info.get("record_index"),
                            info.get("removed", 0),
                            info.get("kept", 0),
                        ))
                        _update_left_extra()
                        term.render()
                        continue

                    # A replay answer and a /rewind answer arrive on the same
                    # message type, and they are told apart by the question that
                    # asked: the records mode is only ever requested by the resume
                    # path (rant 2026-09-29T15:52:49, requirement 4), while /rewind
                    # sends no `include_records`. Reading the flag rather than the
                    # payload also means a /rewind answer arriving after a resume
                    # does not get rendered as a replay.
                    if _replay_pending is not None and data.get("session_id") == _replay_pending[0]:
                        pending_sid, meta = _replay_pending
                        _replay_pending = None
                        err = data.get("error", "")
                        if err:
                            # The session is open but its history could not be
                            # read: say so on the transcript rather than silently
                            # showing an empty session, which is the difference
                            # between "nothing was said" and "nothing was read".
                            chat.add("system", f"Could not load history: {err}")
                            term.render()
                            continue
                        rows = _replay_rows(data.get("messages", []))
                        # The message count is a fact about the session, so it
                        # comes from the session's meta, not from counting the
                        # rows on screen — those differ from the records on
                        # purpose (a tool call and its results are several
                        # records and fewer rows). Counting rows is the fallback
                        # for a daemon that reported no count at all.
                        count = meta.get("message_count")
                        if not isinstance(count, int) or count < 0:
                            count = len(rows)
                        msg_count = count
                        # One painter for both replay callers (`/resume` here,
                        # `/rewind` below): a resumed session's cards must be the
                        # same objects a live one builds, or the detail selector
                        # would have nothing to read (rant 2026-09-30T09:17:54).
                        _paint_replay_rows(chat, rows)
                        title_extra = ""
                        if meta.get("title"):
                            title_extra = f" [{meta['title']}]"
                            session_title = meta["title"]
                        else:
                            session_title = ""
                        # Rant 2026-09-30T10:27:20：提示行同步给出最后活动时刻（选择器行
                        # 显示的是它）；创建时刻保留在此处，二者不再只有其一可见。
                        # updated_at 缺失（老 meta）时回退 created_at，不留空串。
                        _created = str(meta.get("created_at", ""))[:16].replace("T", " ")
                        _updated = str(meta.get("updated_at") or meta.get("created_at", ""))[:16].replace("T", " ")
                        chat.add("system",
                            f"Resumed session {pending_sid}{title_extra} "
                            f"({count} messages, "
                            f"created {_created}, updated {_updated})")
                        status.update(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center=server_id or "emrg")
                        term.set_title(f"{session_title or pending_sid} @ {agent_name}")
                        _update_left_extra()
                        term.render()
                        continue

                    messages = data.get("messages", [])
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                        rewind_sel.pending = False
                    elif messages:
                        rewind_sel.pending = False
                        rewind_sel.widget = RewindSelector(messages)
                        rewind_sel.active = True
                        chat.add(rewind_sel.widget)
                        status.update(center="select message to rewind to: ↑↓ Enter Esc  (j/k vim)")
                    else:
                        rewind_sel.pending = False
                        chat.add("system", "No user messages in this session to rewind to.")
                    term.render()
                    continue

                # Agents list
                if data.get("type") == "agents_list":
                    nonlocal agent_sel
                    agents = data.get("agents", [])
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                        agent_sel.pending = False
                    elif agent_sel.pending and agents:
                        agent_sel.pending = False
                        agent_sel.widget = AgentSelector(agents)
                        agent_sel.active = True
                        chat.add(agent_sel.widget)
                        status.update(center="select agent: ↑↓ Enter Esc  (j/k vim)")
                    else:
                        agent_sel.pending = False
                        if agents:
                            agent_sel.widget = AgentSelector(agents)
                            agent_sel.active = True
                            chat.add(agent_sel.widget)
                            status.update(center="select agent: ↑↓ Enter Esc  (j/k vim)")
                        else:
                            chat.add("system", "No agents configured. Use emrg in a git repo to auto-register.")
                    term.render()
                    continue

                # Models list response (for /model interactive picker)
                if data.get("type") == "models_list":
                    nonlocal model_sel
                    models = data.get("models", [])
                    current = data.get("current", "")
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                        model_sel.pending = False
                    elif models:
                        model_sel.pending = False
                        model_sel.widget = ModelSelector(models, current)
                        model_sel.active = True
                        chat.add(model_sel.widget)
                        status.update(center="select model: ↑↓ Enter Esc  (j/k vim)")
                    else:
                        model_sel.pending = False
                        chat.add("system", "No models configured. Add one in the EMRG GUI's settings page.")
                    term.render()
                    continue

                # A config.toml edit the daemon applied to itself (issue #1374).
                # It moves no model, so no `/model` happened — but a value the
                # status segment shows did, and the daemon broadcasts it rather
                # than only logging it. Without this branch the segment keeps the
                # previous frame's answer until a reconnect or a switch, which is
                # exactly the host's original complaint: the only way to learn the
                # effective image capability was to send an image and read the refusal.
                if data.get("type") == "config_applied":
                    if data.get("model"):
                        current_model = data["model"]
                    if isinstance(data.get("vision"), bool):
                        current_vision = data["vision"]
                    moved = ", ".join(data.get("applied", [])) or "config"
                    vision_note = ""
                    if current_vision is not None:
                        vision_note = f" (images: {'yes' if current_vision else 'no'})"
                    chat.add("system", f"config.toml reloaded: {moved}{vision_note}")
                    status.update(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center=server_id)
                    term.render()
                    continue

                # ── The configuration login（design §04）──────────────────────
                # 四帧一条流程：要显示的码、一次轮询的答复（计时器在上面那个循环里）、
                # profile 列表、切换的回执。文字全在 `login_flow` 里，所以两个客户端读到
                # 的是同一句话，而且不需要 daemon 就能测。
                if data.get("type") == "login_start_result":
                    for line in login_flow.device_lines(data):
                        chat.add("system", line)
                    if data.get("ok") and data.get("device_code"):
                        interval = float(data.get("interval") or login_flow.DEFAULT_INTERVAL)
                        if interval <= 0:
                            interval = login_flow.DEFAULT_INTERVAL
                        _login_pending = {
                            "device_code": data["device_code"],
                            "interval": interval,
                            "next_at": time.monotonic() + interval,
                        }
                    else:
                        _login_pending = None
                    chat.dirty = True; term.render()
                    continue

                if data.get("type") == "login_poll_result":
                    for line in login_flow.poll_lines(data):
                        chat.add("system", line)
                    delay = login_flow.poll_delay(data)
                    if delay is None:
                        _login_pending = None
                        if data.get("ok"):
                            # 登录成功就是这台机器不再"未配置"的那一刻：daemon 已经取回并
                            # 应用了它跑的 profile，这里只需要再问一次配置，好把还差什么
                            # （通常是 API Key）说出来。
                            _config_intent = "gate"
                            await conn.send_command("get_config")
                    elif _login_pending is not None:
                        _login_pending["interval"] = delay
                        _login_pending["next_at"] = time.monotonic() + delay
                    chat.dirty = True; term.render()
                    continue

                if data.get("type") == "get_config_result":
                    intent = _config_intent
                    _config_intent = "gate"
                    if intent == "profiles":
                        for line in login_flow.profile_lines(data):
                            chat.add("system", line)
                    else:
                        hint = login_flow.gate_hint(data)
                        if hint:
                            chat.add("system", hint)
                    chat.dirty = True; term.render()
                    continue

                if data.get("type") == "switch_profile_result":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", login_flow.switched_line(data))
                    elif data.get("ok") is False and data.get("kind") == "not_found" and _profile_create_name:
                        # 账号里还没有这个名字：建一个空的再选它。空 profile 不阻碍登录，
                        # 它只是还没有 API Key——选上之后 /login 之后那句提示会说清楚。
                        name = _profile_create_name
                        _profile_create_name = ""
                        await conn.send_command("put_profile", name=name, body="")
                        await conn.send_command("switch_profile", name=name)
                        status.update(center=f"creating profile {name}...")
                    else:
                        _profile_create_name = ""
                        chat.add("system", login_flow.switched_line(data))
                    chat.dirty = True; term.render()
                    continue

                # One conversation's model moved (host request, 2026-12-14): this
                # client's switch, or another client's on the same session. It has
                # its own frame type, so "the model every session follows" and "this
                # conversation's model" never have to be told apart by reading an
                # empty session id out of one shared answer.
                if data.get("type") == "session_model_set":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Session model switch failed: {err}")
                    else:
                        sid = data.get("session_id", "")
                        # Another conversation's change is not this view's state.
                        if not sid or sid == session_id:
                            ctx_win = data.get("context_window", 0) or 0
                            if data.get("inherits_global"):
                                chat.add("system", (
                                    "This conversation follows the global model "
                                    f"({data.get('api_model', '')}, context: {ctx_win:,})"
                                ))
                                current_model = data.get("api_model", "") or current_model
                            else:
                                chat.add("system", (
                                    f"This conversation's model: {data.get('model', '')}"
                                    f" (context: {ctx_win:,}, images: "
                                    f"{'yes' if data.get('vision') else 'no'})"
                                ))
                                current_model = data.get("model", "") or current_model
                            if isinstance(data.get("vision"), bool):
                                current_vision = data["vision"]
                            status.update(
                                left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox),
                                center=server_id,
                            )
                    term.render()
                    continue

                # Model set response
                if data.get("type") == "model_set":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Model switch failed: {err}")
                    else:
                        model_name = data.get("model", "")
                        ctx_win = data.get("context_window", 0)
                        previous = data.get("previous", "")
                        # The effective value and where it came from (rant
                        # 2026-09-17T16:53:02): "source: entry" means the model
                        # entry declared it, "top-level-default" means the
                        # fallback applied because the entry said nothing — the
                        # distinction the host could only infer by sending an image.
                        if isinstance(data.get("vision"), bool):
                            current_vision = data["vision"]
                        vision_note = ""
                        if current_vision is not None:
                            src = data.get("vision_source", "")
                            vision_note = (
                                f", images: {'yes' if current_vision else 'no'}"
                                + (f" ({src})" if src else "")
                            )
                        chat.add("system",
                                 f"Model switched: {previous} → {model_name}"
                                 f" (context: {ctx_win:,}{vision_note})")
                        # Track model independently and refresh the left section
                        current_model = model_name
                        status.update(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center=server_id)
                    term.render()
                    continue

                # Session sandbox tier (rant 2026-09-30T09:30:16). Reached both by
                # this client's own `/sandbox` and by another client's — the frame
                # is broadcast, which is what makes a tier set elsewhere visible
                # here without a reload. Nothing is derived locally: the mode that
                # arrives is the daemon's, and it is what the status line shows.
                if data.get("type") == "sandbox_set":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Sandbox tier failed: {err}")
                    else:
                        sid = data.get("session_id", "")
                        mode = data.get("mode", "")
                        # Another session's change is not this view's state: the
                        # daemon broadcasts to every connection, and a client
                        # watching session B must not relabel session A. The
                        # status line is about the session on screen, so a foreign
                        # broadcast is absorbed silently rather than announced.
                        if not sid or sid == session_id:
                            current_sandbox = mode
                            status.update(
                                left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox),
                                center=server_id,
                            )
                            chat.add("system", f"Sandbox tier set: {mode}")
                    term.render()
                    continue

                # Host-named writable roots — the `/sandbox add|remove|list`
                # replies and their broadcast (rant 2026-10-09T09:43:39). One
                # frame shape for the three ops, so this is one branch: an
                # `error` is a refusal (the daemon names the rule), a `notice` is
                # "nothing changed, and here is why", and neither means the list
                # below is the state the session now carries. The `op` only picks
                # the sentence, never the list — the list is always the daemon's.
                if data.get("type") == "sandbox_roots":
                    err = data.get("error", "")
                    notice = data.get("notice", "")
                    sid = data.get("session_id", "")
                    op = data.get("op", "")
                    if not sid or sid == session_id:
                        current_roots = list(data.get("roots") or [])
                    if err:
                        chat.add("system", f"Sandbox roots: {err}")
                    elif notice:
                        chat.add("system", f"Sandbox roots: {notice}")
                    elif op == "list":
                        # The whole surface, typed, with where each grant came
                        # from (issue #2492): the session's own grants and the
                        # installation's defaults. A default shown without its
                        # provenance would read as something the host named, and
                        # one not shown at all could not be withdrawn — which is
                        # the deployment constant host decision D5 deleted, back
                        # under a new name.
                        grants = [
                            grant for grant in (data.get("grants") or [])
                            if isinstance(grant, dict)
                        ]
                        if grants:
                            listing = "\n  ".join(
                                f"\n  {grant.get('target')!s}"
                                f"  [{grant.get('kind')!s}, {grant.get('source')!s}]"
                                for grant in grants
                            )
                        else:
                            listing = (
                                "none — this session writes only inside its workspace"
                            )
                        chat.add("system", f"Writable grants:{listing}")
                    elif op == "remove":
                        chat.add("system", "Sandbox root removed.")
                    else:
                        added = current_roots[-1] if current_roots else ""
                        chat.add("system", f"Sandbox root added: {added}")
                    term.render()
                    continue

                # Tasks list response (for /trigger + /task-session interactive mode)
                if data.get("type") == "tasks_list":
                    nonlocal task_sel
                    tasks = data.get("tasks", [])
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                    elif tasks:
                        # Re-trigger guard: a previous TaskSelector may still be
                        # in the chat (duplicate /trigger) — drop it before
                        # stacking a new one (rant 2026-08-21T16:47:44).
                        if task_sel.widget is not None:
                            chat.remove(task_sel.widget)
                        task_sel.widget = TaskSelector(tasks, intent=_task_list_intent)
                        task_sel.active = True
                        task_sel.pending = False
                        chat.add(task_sel.widget)
                        status.update(center=(
                            "select a task to open its session (↑↓/j/k, Enter, Esc)"
                            if _task_list_intent == "session"
                            else "select a task to trigger (↑↓/j/k, Enter, Esc)"
                        ))
                    else:
                        chat.add("system", "No scheduled tasks found.")
                    term.render()
                    continue

                # Trigger result response
                if data.get("type") == "trigger_result":
                    err = data.get("error", "")
                    name = data.get("name", "?")
                    result = data.get("result", "")
                    detail = data.get("detail", "")
                    if err:
                        chat.add("system", f"Trigger failed: {err}")
                    elif result == "running":
                        chat.add("system", f"Task '{name}' is already running — {detail}")
                    elif result == "triggered":
                        chat.add("system", f"Task '{name}' triggered: {detail}")
                    else:
                        chat.add("system", f"Task '{name}': {result} — {detail}")
                    term.render()
                    continue

                # Skills available result (installable-skills catalog)
                if data.get("type") == "skills_available_result":
                    skills = data.get("skills", [])
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                    elif not skills:
                        chat.add("system", "No catalog skills found. Check ~/.emrg/skills/skill-catalog.md")
                    else:
                        lines = ["**Available Skills (catalog):**", ""]
                        for s in skills:
                            mark = "✅ installed" if s.get("installed") else "not installed"
                            if s.get("managed"):
                                mark += " · managed"
                            lines.append(f"- **{s.get('name', '?')}** — {s.get('description', '')} ({mark})")
                        lines.append("")
                        lines.append("Install: `/skills install <name>` · Refresh: `/skills update`")
                        chat.add("system", "\n".join(lines))
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Skills install result
                if data.get("type") == "skills_install_result":
                    nonlocal _skills_confirm
                    name = data.get("name", "")
                    if data.get("confirm_required"):
                        cmd = data.get("install_command", "")
                        _skills_confirm = (name, cmd)
                        chat.add("system",
                                 f"⚠️  Skill `{name}` needs its CLI installed first:\n"
                                 f"`{cmd}`\n\n"
                                 f"Type `yes` to confirm, or anything else to cancel.")
                    elif data.get("error"):
                        chat.add("system", f"Install failed for `{name}`: {data['error']}")
                    elif data.get("ok"):
                        chat.add("system",
                                 f"✅ Skill `{name}` installed"
                                 + (f" (v{data.get('version', '?')})" if data.get("version") else "")
                                 + ". It will appear in the next session's Available Skills.")
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Skills update result
                if data.get("type") == "skills_update_result":
                    err = data.get("error", "")
                    checked = data.get("checked", 0)
                    updated = data.get("updated", [])
                    skipped = data.get("skipped", [])
                    errors = data.get("errors", [])
                    if err:
                        chat.add("system", f"Skill update failed: {err}")
                    else:
                        lines = [f"**Skill update check:** {checked} managed skill(s)"]
                        if updated:
                            lines.append(f"Updated: {', '.join(updated)}")
                        if skipped:
                            lines.append(f"Skipped (CLI missing): {', '.join(skipped)}")
                        if errors:
                            lines.append(f"Failed: {', '.join(errors)}")
                        if not updated and not skipped and not errors:
                            lines.append("All up to date.")
                        chat.add("system", "\n".join(lines))
                    status.update(center=server_id or "emrg")
                    term.render()
                    continue

                # Where a session lives, asked before resuming it (rant
                # 2026-09-29T15:52:49, requirement 6). The client used to send its
                # own cwd with every resume; the daemon answers with the session's
                # real agent instead, and the pair is then handed to the same
                # `_task_open_pending` machinery that moves the client into it.
                if data.get("type") == "session_cwd_result":
                    target = _resume_target_from_resolution(
                        data, _resume_pending_sid, cwd
                    )
                    _resume_pending_sid = None
                    if target is None:
                        continue  # an answer to a question this client is not waiting on
                    sid, target_cwd = target
                    _task_open_pending = (target_cwd, sid)
                    await conn.send_command(
                        "resume_session", session_id=sid, cwd=target_cwd
                    )
                    status.update(center=f"resuming {sid}...")
                    term.render()
                    continue

                # Resume result
                if data.get("type") == "resume_result":
                    err = data.get("error", "")
                    if err:
                        # A failed /task-session open must leave the host exactly
                        # where they were: no cwd move, no ghost session
                        # (rant 2026-09-17T18:36:08).
                        _task_open_pending = None
                        chat.add("system", f"Resume failed: {err}")
                        term.render()
                        continue

                    new_sid = data.get("session_id", "")
                    meta = data.get("meta", {})

                    # Requirement 2: a session whose turn is **already** running —
                    # a scheduled task's cycle, a peer client's turn — must show the
                    # time it has run, not start from zero and not stay blank. The
                    # daemon's snapshot carries the instant; the elapsed time is
                    # derived against this reader's clock, the same way `turn_start`
                    # does it, so both channels say one thing.
                    resumed = resume_turn_instant(meta)
                    if resumed is not None:
                        _request_start = resumed
                        turn_running = True
                        _ensure_elapsed_timer()
                    else:
                        # No turn running: nothing to time, and a timer left over
                        # from the previous session must not keep ticking here.
                        turn_running = False
                        status.elapsed = ""

                    # Switch session
                    session_id = new_sid
                    # The figures on the status line were the session that was open a
                    # moment ago (issue #3072): its share must not stand under the new
                    # session's name, so that side is dropped — "not measured" is the
                    # truth until the answer arrives — and the question is asked again
                    # now rather than at the next turn. The machine's three figures are
                    # the window's, not a conversation's, and they stay.
                    if isinstance(current_usage, dict):
                        current_usage = {**current_usage, "session": None}
                    await conn.send_command("usage_window", session_id=session_id)

                    # The session's sandbox tier travels with the same snapshot and
                    # for the same reason `turn` does (rant 2026-09-30T09:30:16):
                    # `sandbox_set` is a broadcast that is never replayed, so a
                    # client opening a session must learn the tier the opener set —
                    # otherwise the setting is invisible until someone changes it
                    # again. Reset for every resume: this is the new session's.
                    current_sandbox = meta.get("sandbox") or None
                    current_roots = list(meta.get("sandbox_roots") or [])

                    # /task-session: the session exists, so the client now moves
                    # into that task's agent — before the history replay below,
                    # which reads it from `cwd`.
                    switch_to = _task_open_switch(_task_open_pending, new_sid)
                    _task_open_pending = None
                    if switch_to is not None:
                        cwd = switch_to
                        agent_name = Path(cwd).name

                    # Clear and replay: the material comes from the daemon, not
                    # from disk (rant 2026-09-29T15:52:49, requirement 4 — two
                    # content paths over one file can drift, and the daemon's
                    # records are the ones that carry what the live stream showed).
                    # The replay itself happens when the answer arrives, so the
                    # "Resumed session" line lands after the rows it summarises
                    # rather than above them.
                    chat.rows.clear()
                    # Same reason as the clear path: these rows belong to the
                    # session being replaced, and the frame that would have filled
                    # one is the other session's business now (rant
                    # 2026-10-09T09:25:00).
                    parked_user_rows.clear()
                    chat.dirty = True
                    _replay_pending = (session_id, meta)
                    # Recall belongs to the session, so the list this client held is
                    # dropped with the transcript and re-read from the daemon (issue
                    # #2349): one list shared across sessions means the up arrow in a
                    # freshly opened session recalls what the host typed in the previous
                    # one, and a list held only here is gone when the client exits.
                    history.clear()
                    history_index = -1
                    history_saved_input = ""
                    await conn.send_command(
                        "list_input_history",
                        session_id=session_id,
                        cwd=cwd,
                    )
                    await conn.send_command(
                        "list_history",
                        session_id=session_id,
                        cwd=cwd,
                        include_records=True,
                    )
                    term.render()
                    continue

                # Rename result
                if data.get("type") == "rename_result":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Rename failed: {err}")
                    else:
                        new_title = data.get("title", "")
                        session_title = new_title
                        chat.add("system", f"Session renamed to: {new_title}")
                        status.update(left=_status_left(session_title, session_id, current_model, current_vision, current_sandbox), center=server_id or "emrg")
                        term.set_title(f"{session_title} @ {agent_name}")
                    term.render()
                    continue

                # Memories list
                if data.get("type") == "memories_list":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                    else:
                        scope = data.get("scope", "agent")
                        directory = data.get("directory", "")
                        memories = data.get("memories", [])
                        lines = [f"Memories ({scope}):", f"  Directory: {directory}", ""]
                        if memories:
                            for m in memories:
                                status_tag = f" [{m.get('status', '')}]" if m.get('status') != 'active' else ""
                                lines.append(
                                    f"  [{m.get('type', '?')}] {m.get('title', '?')}{status_tag}"
                                )
                                lines.append(f"    id: {m.get('id', '?')}  file: {m.get('file', '?')}")
                                created = m.get('created_at', '')[:16].replace('T', ' ')
                                event = m.get('event_at', '')[:10]
                                lines.append(f"    recorded: {created}  event: {event}")
                            lines.append("")
                            lines.append("Type /memory <id> to read a specific memory.")
                            lines.append("Type /memory session for session memories.")
                            lines.append("Type /memory agent for agent memories.")
                        else:
                            lines.append("  (no memories yet)")
                        chat.add("system", "\n".join(lines))
                    term.render()
                    continue

                if data.get("type") == "memory_content":
                    err = data.get("error", "")
                    if err:
                        chat.add("system", f"Error: {err}")
                    else:
                        mem_file = data.get("file", "?")
                        mem_path = data.get("path", "?")
                        mem_body = data.get("body", "")
                        frontmatter = data.get("frontmatter", {})
                        lines = [
                            f"Memory: {frontmatter.get('title', mem_file)}",
                            f"  id: {data.get('memory_id', '?')}",
                            f"  type: {frontmatter.get('type', '?')}",
                            f"  scope: {frontmatter.get('scope', '?')}",
                            f"  status: {frontmatter.get('status', '?')}",
                            f"  file: {mem_path}",
                            "",
                            mem_body,
                        ]
                        chat.add("system", "\n".join(lines))
                        status.update(center=server_id or "emrg")
                    term.render()
                    continue

            except json.JSONDecodeError: pass

    read_task = asyncio.create_task(read_server())

    # ── Terminal resize handler ──────────────────────────────
    # R123: Windows 无 SIGWINCH + ProactorEventLoop 不支持 add_signal_handler
    # → 轮询线程每 500ms 检测 get_terminal_size 变化；POSIX 保持 SIGWINCH。
    _resize_event = asyncio.Event()
    _win_resize_thread: threading.Thread | None = None
    _win_resize_stop = threading.Event()
    _last_size = os.get_terminal_size() if sys.platform == "win32" else None

    def _on_sigwinch() -> None:
        _resize_event.set()

    if sys.platform == "win32":
        def _poll_resize() -> None:
            nonlocal _last_size
            while not _win_resize_stop.is_set():
                try:
                    size = os.get_terminal_size()
                    if size != _last_size:
                        _last_size = size
                        loop.call_soon_threadsafe(_resize_event.set)
                except (OSError, ValueError):
                    pass
                _win_resize_stop.wait(0.5)

        _win_resize_thread = threading.Thread(
            target=_poll_resize, name="emrg-resize-poll", daemon=True)
        _win_resize_thread.start()
    else:
        sigwinch = getattr(signal, "SIGWINCH", None)
        if sigwinch is not None:
            loop.add_signal_handler(sigwinch, _on_sigwinch)

    # ── Stdin reader ────────────────────────────────────────
    # R123: Windows ProactorEventLoop 无 add_reader → daemon 线程阻塞
    # os.read + call_soon_threadsafe 填充同一 stdin_queue；POSIX 保持
    # asyncio-native add_reader + O_NONBLOCK（rant #SIGWINCH-leak）。
    _win_stdin_thread: threading.Thread | None = None
    _win_stdin_stop = threading.Event()

    def _stdin_reader() -> None:
        try:
            data = os.read(stdin_fd, 4096)
            if data:
                stdin_queue.put_nowait(data)
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass

    if sys.platform == "win32":
        def _win_stdin_loop() -> None:
            # ReadConsoleInputW 主路径（rant 2026-08-07T21:35:47）：
            # os.read 字节流按 OEM 代码页（中文系统 GBK）交付 IME 字符，
            # UTF-8 假设的输入链必然乱码；宽字符 API 直接给 UTF-16。
            from emrg.client.python_tui.win32 import (
                flush_console_input,
                read_console_unicode,
            )
            try:
                flush_console_input(stdin_fd)  # 丢弃切换前的字节流残余
            except (OSError, ValueError):
                pass
            while not _win_stdin_stop.is_set():
                try:
                    data = read_console_unicode(stdin_fd)
                    if data:
                        loop.call_soon_threadsafe(stdin_queue.put_nowait, data)
                    else:
                        _win_stdin_stop.wait(0.005)  # 防忙轮询
                except (OSError, ValueError):
                    break

        _win_stdin_thread = threading.Thread(
            target=_win_stdin_loop, name="emrg-stdin-reader", daemon=True)
        _win_stdin_thread.start()
    else:
        if fcntl is not None:  # POSIX-only（Windows 无 fcntl）
            _stdin_flags = fcntl.fcntl(stdin_fd, fcntl.F_GETFL)
            fcntl.fcntl(stdin_fd, fcntl.F_SETFL, _stdin_flags | os.O_NONBLOCK)
        loop.add_reader(stdin_fd, _stdin_reader)

    def _handle_selector_nav(data: bytes, widget) -> bool:
        """Handle arrow key and j/k navigation for any selector widget.
        Returns True if navigation was handled, False otherwise.
        """
        if len(data) >= 3 and data[0] == 0x1B and data[1] == 0x5B:
            c = data[2]
            if c == 0x41:  # Up
                widget.move_up()
                return True
            elif c == 0x42:  # Down
                widget.move_down()
                return True
        if data == b"j":
            widget.move_down()
            return True
        if data == b"k":
            widget.move_up()
            return True
        return False

    async def handle_key(data: bytes) -> bool:
        nonlocal inp, status, history, paste_mode, stream_buffer, conn, chat, busy, need_new_assistant, session_id, session_title, msg_count, cwd
        nonlocal turn_ended_cancelled, cancel_receipt_held
        nonlocal current_model, agent_name, current_sandbox
        nonlocal session_sel, delete_sel, agent_sel, model_sel, rewind_sel, task_sel
        nonlocal _rewind_fill
        nonlocal sandbox_sel, tool_sel
        nonlocal _task_list_intent, _task_open_pending
        nonlocal _login_pending, _config_intent, _profile_create_name
        nonlocal _resume_pending_sid
        nonlocal history_index, history_saved_input
        nonlocal _autocomplete_active, _autocomplete_widget
        nonlocal _request_start, _last_center, _elapsed_task, _pending_images
        nonlocal turn_running
        nonlocal _skills_confirm
        # The daemon is holding a tool call open on this answer; `handle_key`
        # consumes it at the "next line is the answer" branch below. Declared
        # here because it both reads and rebinds it: an undeclared name is
        # local by assignment, so the read raised UnboundLocalError on every
        # Enter (v0.3.6, issue #1759) — the whole TUI was unusable.
        nonlocal _approval_pending
        if len(data) == 0: return True
        if data == b"\x1b[200~": paste_mode = True; return True
        if data == b"\x1b[201~":
            paste_mode = False
            # After paste, check clipboard for images
            has_image, label = _detect_clipboard_image()
            if has_image:
                images_dir = session_dir(cwd, session_id) / "images"
                images_dir.mkdir(parents=True, exist_ok=True)
                counter = len(_pending_images) + 1
                tmp_path = images_dir / f"_clipboard_tmp_{counter}.png"
                if _extract_clipboard_image(str(tmp_path)):
                    # Re-read and save with dedup via session's hash convention
                    import hashlib
                    data = tmp_path.read_bytes()
                    h = hashlib.blake2b(data, digest_size=4).hexdigest()
                    safe_label = "".join(
                        c if c.isalnum() or c in "._-" else "_" for c in (label or f"Image{counter}")
                    )[:40].rstrip("._") or "image"
                    filename = f"{safe_label}_{h}.png"
                    final_path = images_dir / filename
                    # Dedup: check if already exists
                    if not final_path.exists():
                        tmp_path.rename(final_path)
                    else:
                        tmp_path.unlink()
                    placeholder = f"[📷 {label or f'Image {counter}'}]"
                    _pending_images.append({
                        "path": str(final_path),
                        "label": placeholder,
                        "position": len(inp.text),
                    })
                    inp.insert(placeholder + "\n")
                    logger.info("clipboard image saved: %s", filename)
                else:
                    # An image was advertised and none could be extracted, so the paste
                    # must say so rather than look like a paste that carried nothing —
                    # the two are indistinguishable from outside, which is the original
                    # report ("Cmd+V does nothing", rant 2026-09-30T09:35:04) and the
                    # reason this branch existed without an `else` for so long.
                    _report_clipboard_extraction_failure(chat, tmp_path)
            term.render()
            return True

        # ── Tool-detail selector mode (rant 2026-09-30T09:17:54) ──
        # Deliberately **above** the Esc-interrupt below, unlike every other
        # selector: this one is a read-only viewer whose point is to be opened
        # *during* a running turn, so its Esc must close the panel rather than
        # kill the turn the user was reading about. Esc closes, ↑↓/j/k moves, and
        # every other key is ignored while it is active — the same shape
        # `session_sel` has, so a keystroke meant for the panel cannot reach the
        # input line.
        if tool_sel.active and tool_sel.widget:
            if data == b"\x1b":  # Esc — close
                tool_sel.active = False
                chat.remove(tool_sel.widget)
                tool_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if _handle_selector_nav(data, tool_sel.widget):
                chat.dirty = True; term.render()
                return True
            return True

        # ── ESC interrupt: this client's send, or the session's turn ──
        # Mimics Claude Code: Esc stops the current response mid-turn,
        # keeping work done so far. Dialogs (selector/autocomplete) are
        # handled below — this only fires when there is a turn to stop.
        # Nothing is cleared or narrated here (rant 2026-09-20T12:50:13): the
        # daemon's `cancelled` receipt is the only statement of what stopped, so
        # a keypress cannot claim a stop the session never took. The typing
        # indicator keeps turning until that receipt arrives.
        # `esc_stops_the_session_turn` asks both facts: `busy` alone is this
        # client's own send, so a scheduled task's turn — or a peer client's —
        # was on screen and counted down while Esc did nothing.
        if data == b"\x1b" and esc_stops_the_session_turn(busy=busy, turn_running=turn_running):
            await request_cancel(conn, session_id)
            return True

        # ── Session selector mode ──────────────────────────
        if session_sel.active and session_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                session_sel.active = False
                chat.add("system", "Session selection cancelled.")
                chat.remove(session_sel.widget)
                session_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — confirm
                sid = session_sel.widget.selected_session_id
                session_sel.active = False
                chat.remove(session_sel.widget)
                session_sel.widget = None
                if sid:
                    # Same question as `/resume <id>`, for the same reason: the
                    # row came from a list scoped to this cwd, but "which cwd the
                    # session is really in" is the daemon's fact, and this path
                    # must not disagree with the other one about it (rant
                    # 2026-09-29T15:52:49, requirement 6).
                    _resume_pending_sid = sid
                    await conn.send_command(
                        "resolve_session_cwd", session_id=sid, cwd=cwd
                    )
                    status.update(center=f"opening {sid}...")
                    term.render()
                else:
                    chat.add("system", "No session selected.")
                    status.update(center=server_id or "emrg")
                    term.render()
                return True
            if _handle_selector_nav(data, session_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys when in selector mode
            return True

        # ── Delete session selector mode ────────────────────
        if delete_sel.active and delete_sel.widget:
            if data == b"\x1b":  # Esc — cancel
                delete_sel.active = False
                chat.add("system", "Delete cancelled.")
                chat.remove(delete_sel.widget)
                delete_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — delete immediately
                sid = delete_sel.widget.selected_session_id
                delete_sel.active = False
                chat.remove(delete_sel.widget)
                delete_sel.widget = None
                if sid:
                    await conn.send_command("delete_session", session_id=sid, cwd=cwd)
                    status.update(center=f"deleting {sid}...")
                    term.render()
                else:
                    chat.add("system", "No session selected.")
                    status.update(center=server_id or "emrg")
                    term.render()
                return True
            if _handle_selector_nav(data, delete_sel.widget):
                chat.dirty = True; term.render()
                return True
            return True

        # ── Agent selector mode ──────────────────────────
        if agent_sel.active and agent_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                agent_sel.active = False
                chat.add("system", "Agent selection cancelled.")
                chat.remove(agent_sel.widget)
                agent_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — confirm
                pname = agent_sel.widget.selected_agent_name
                agent_sel.active = False
                chat.remove(agent_sel.widget)
                agent_sel.widget = None
                if pname:
                    nonlocal _rant_agent
                    _rant_agent = pname
                    chat.add("system", f"Rant to agent '@{pname}' — type your message and press Enter:")
                    status.update(center=f"rant to @{pname}")
                else:
                    chat.add("system", "No agent selected.")
                    status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if _handle_selector_nav(data, agent_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys when in agent selector mode
            return True

        # ── Model selector mode ──────────────────────────
        if model_sel.active and model_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                model_sel.active = False
                chat.add("system", "Model selection cancelled.")
                chat.remove(model_sel.widget)
                model_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — confirm
                mname = model_sel.widget.selected_model_name
                model_sel.active = False
                chat.remove(model_sel.widget)
                model_sel.widget = None
                if mname:
                    # The picker's choice is this conversation's too (host request,
                    # 2026-12-14): a list opened from a session names a model for
                    # that session, not for every session on the machine.
                    await conn.send_command(
                        "set_model", model=mname, session_id=session_id, cwd=cwd,
                    )
                    status.update(center=f"switching model to {mname}...")
                else:
                    chat.add("system", "No model selected.")
                    status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if _handle_selector_nav(data, model_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys when in model selector mode
            return True

        # ── Sandbox tier selector mode ───────────────────
        # Rant 2026-09-30T09:30:16. Shaped like the model selector beside it, and
        # for the same reason: choosing only *sends* the choice, so this list can
        # never become a second place the tier is stored.
        if sandbox_sel.active and sandbox_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                sandbox_sel.active = False
                chat.add("system", "Sandbox tier selection cancelled.")
                chat.remove(sandbox_sel.widget)
                sandbox_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — confirm
                mode = sandbox_sel.widget.selected_mode
                sandbox_sel.active = False
                chat.remove(sandbox_sel.widget)
                sandbox_sel.widget = None
                if mode:
                    await conn.send_command(
                        "set_sandbox", session_id=session_id, cwd=cwd, mode=mode
                    )
                    status.update(center=f"setting sandbox tier to {mode}...")
                else:
                    chat.add("system", "No sandbox tier selected.")
                    status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if _handle_selector_nav(data, sandbox_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys while the sandbox picker is open
            return True

        # ── Rewind selector mode ──────────────────────────
        if rewind_sel.active and rewind_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                rewind_sel.active = False
                chat.add("system", "Rewind cancelled.")
                chat.remove(rewind_sel.widget)
                rewind_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — confirm
                idx = rewind_sel.widget.selected_record_index
                # The words, not the row: `preview` is the 80-character summary the
                # picker drew, and the point of a rewind is to say the same thing
                # again (issue #2384). Taken here because the widget is dropped on the
                # next line, and kept until the honoured answer: a failed rewind must
                # not put it in the input box.
                _rewind_fill = _rewind_fill_text(rewind_sel.widget.selected_message)
                rewind_sel.active = False
                chat.remove(rewind_sel.widget)
                rewind_sel.widget = None
                if idx is not None:
                    await conn.send_command("rewind_session", session_id=session_id,
                                            cwd=cwd, record_index=idx)
                    status.update(center=f"rewinding to message #{idx}...")
                    term.render()
                else:
                    _rewind_fill = ""
                    chat.add("system", "No message selected.")
                    status.update(center=server_id or "emrg")
                    term.render()
                return True
            if _handle_selector_nav(data, rewind_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys when in rewind selector mode
            return True

        # ── Task selector mode ──────────────────────────
        if task_sel.active and task_sel.widget:
            if data == b"\x1b":  # Esc — cancel selection
                task_sel.active = False
                chat.add("system", "Task selection cancelled.")
                chat.remove(task_sel.widget)
                task_sel.widget = None
                status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if data in (b"\r", b"\n"):  # Enter — confirm
                task_name = task_sel.widget.selected_task_name
                task_intent = task_sel.widget.intent
                task_row = task_sel.widget.selected_task
                task_sel.active = False
                chat.remove(task_sel.widget)
                task_sel.widget = None
                if task_intent == "session":
                    # /task-session (rant 2026-09-17T18:36:08): open the task's
                    # session instead of triggering it. The cwd the daemon is
                    # asked with is the TASK's agent — the client's own cwd
                    # only moves once the daemon confirms the session exists, so
                    # a never-run task leaves the host where they were.
                    target = _task_session_target(task_row)
                    if target is None:
                        chat.add("system", (
                            f"Task '{task_name}' has no session yet "
                            "(it has never run) — nothing to open."
                            if task_name else "No task selected."
                        ))
                        status.update(center=server_id or "emrg")
                    else:
                        _task_open_pending = target
                        await conn.send_command("resume_session",
                                                session_id=target[1], cwd=target[0])
                        chat.add("system", f"Opening session of task: {task_name}")
                        status.update(center=f"opening {task_name}'s session...")
                elif task_name:
                    await conn.send_command("trigger_task", name=task_name,
                                            session_id=session_id, cwd=cwd)
                    chat.add("system", f"Triggering task: {task_name}")
                    status.update(center=f"triggering {task_name}...")
                else:
                    chat.add("system", "No task selected.")
                    status.update(center=server_id or "emrg")
                chat.dirty = True; term.render()
                return True
            if _handle_selector_nav(data, task_sel.widget):
                chat.dirty = True; term.render()
                return True
            # Ignore other keys when in task selector mode
            return True

        # ── Command autocomplete: recompute on every keystroke ──
        if not session_sel.active and not rewind_sel.active and not task_sel.active and not busy:
            text_stripped = inp.text.lstrip()
            if text_stripped.startswith("/"):
                cmd_prefix = text_stripped.split(None, 1)[0]
                # If the prefix already is a full command (with args or not),
                # don't show autocomplete — let Enter submit directly
                if cmd_prefix in _COMMAND_HELP:
                    if _autocomplete_active:
                        _autocomplete_active = False
                        if _autocomplete_widget:
                            chat.remove(_autocomplete_widget)
                        chat.dirty = True
                elif not _autocomplete_active:
                    _autocomplete_active = True
                    _autocomplete_widget = CommandDropdown(prefix=cmd_prefix)
                    _autocomplete_widget.visible = True
                    chat.add(_autocomplete_widget)
                    chat.dirty = True
                else:
                    _autocomplete_widget._recompute(cmd_prefix)
                    chat.dirty = True
            elif _autocomplete_active:
                _autocomplete_active = False
                if _autocomplete_widget:
                    chat.remove(_autocomplete_widget)
                chat.dirty = True

        # ── Command autocomplete: intercept navigation keys ──
        if _autocomplete_active and _autocomplete_widget:
            if data == b"\x1b":  # Esc — dismiss and clear input
                _autocomplete_active = False
                chat.remove(_autocomplete_widget)
                # Clear the partial command so autocomplete doesn't re-trigger
                inp.text = ""; inp.cursor = 0; inp.dirty = True
                chat.dirty = True; term.render()
                return True
            if data == b"\r" or data == b"\n":  # Enter — complete
                cmd = _autocomplete_widget.selected_command
                if cmd:
                    old_prefix = inp.text.lstrip().split(None, 1)[0]
                    rest = inp.text.lstrip()[len(old_prefix):]
                    leading = inp.text[:len(inp.text) - len(inp.text.lstrip())]
                    inp.text = leading + cmd + rest
                    inp.cursor = len(inp.text)
                    inp.dirty = True
                _autocomplete_active = False
                chat.remove(_autocomplete_widget)
                chat.dirty = True; term.render()
                return True
            if len(data) >= 3 and data[0] == 0x1B and data[1] == 0x5B:
                c = data[2]
                if c == 0x41:  # Up
                    _autocomplete_widget.move_up()
                    chat.dirty = True; term.render()
                    return True
                elif c == 0x42:  # Down
                    _autocomplete_widget.move_down()
                    chat.dirty = True; term.render()
                    return True
            # Tab in autocomplete mode: cycle selection
            if data == b"\t" or data[0] == 0x09:
                cmds = _autocomplete_widget._matching
                if cmds:
                    _autocomplete_widget.selected_index = (
                        (_autocomplete_widget.selected_index + 1) % len(cmds)
                    )
                    _autocomplete_widget._dirty = True
                    chat.dirty = True; term.render()
                return True
            # For any other key: fall through to normal processing
            # (autocomplete will recompute on the next keystroke)

        b = data[0]
        if b in (0x03, 0x04): return False
        # Ctrl+A (home), Ctrl+E (end), Ctrl+U (delete to line start),
        # Ctrl+W (delete word), Ctrl+K (kill to end of line)
        if b == 0x01: inp.move_home(); term.render(); return True
        if b == 0x05: inp.move_end(); term.render(); return True
        if b == 0x15: inp.delete_to_beginning_of_line(); term.render(); return True
        if b == 0x17: inp.delete_word_backward(); term.render(); return True
        if b == 0x0B: inp.delete_to_end_of_line(); term.render(); return True
        if b >= 0x80:
            try:
                for c in data.decode("utf-8"): inp.insert(c)
            except UnicodeDecodeError: pass
            if not paste_mode: term.render()
            return True

        # Tab: command completion (when / prefix) or the tool-detail selector
        if b == 0x09:
            text = inp.text.lstrip()
            if text.startswith("/"):
                cmd_prefix = text.split(None, 1)[0]
                # If autocomplete already handles this (partial command), skip
                if cmd_prefix not in _COMMAND_HELP:
                    # Partial command — let autocomplete intercept handle it
                    pass
                # else: full command typed, Tab does nothing (Enter to submit)
            else:
                # Tool details (rant 2026-09-30T09:17:54, the host's option C).
                # In-place expansion is gone: the terminal's viewport is
                # write-only, so the card the old handler picked — the earliest
                # unexpanded one — was almost always already scrolled off-screen
                # and pressing Tab changed nothing. The selector re-renders on
                # every keystroke, so its detail lands at the bottom of the
                # viewport, and its list reaches tools whose cards have scrolled
                # away — which is the whole point of it existing.
                tool_cards = [r for r in chat.rows if isinstance(r, ToolCard)]
                if not tool_cards:
                    chat.add("system", "No tool calls in this session yet.")
                    chat.dirty = True; term.render()
                else:
                    tool_sel.active = True
                    tool_sel.widget = ToolSelector(tool_cards)
                    chat.add(tool_sel.widget)
                    status.update(center="tool details")
                    chat.dirty = True; term.render()
            return True

        if b == 0x1B and len(data) >= 3:
            if data[1] == 0x5B:
                c = data[2]
                # Modifier-prefixed arrows (macOS Option/Ctrl+←→): map to word
                # movement (rant 2026-08-21T11:36:56).
                _csi_action = _csi_modifier_action(data)
                if _csi_action is not None:
                    if _csi_action == "word_left":
                        inp.move_word_left()
                    else:
                        inp.move_word_right()
                    term.render()
                    return True
                if c == 0x41:  # Up
                    avail = max(1, term.viewport.viewport_width - 2)
                    if inp._cursor_vrow(avail) == 0:
                        # Cursor on first visual row → navigate command history
                        if history:
                            if history_index == -1:
                                history_saved_input = inp.text
                                history_index = len(history) - 1
                            elif history_index > 0:
                                history_index -= 1
                            inp.text = history[history_index]
                            inp.cursor = len(inp.text)
                            inp.dirty = True
                    else:
                        inp.move_up(avail)
                elif c == 0x42:  # Down
                    avail = max(1, term.viewport.viewport_width - 2)
                    rows = inp._visual_rows(avail)
                    if inp._cursor_vrow(avail) >= len(rows) - 1:
                        # Cursor on last visual row → navigate command history forward
                        if history_index >= 0:
                            if history_index < len(history) - 1:
                                history_index += 1
                                inp.text = history[history_index]
                            else:
                                history_index = -1
                                inp.text = history_saved_input
                            inp.cursor = len(inp.text)
                            inp.dirty = True
                    else:
                        inp.move_down(avail)
                elif c == 0x43: inp.move_right()
                elif c == 0x44: inp.move_left()
                elif c == 0x48: inp.move_home()
                elif c == 0x46: inp.move_end()
                elif c == 0x33 and len(data) >= 4 and data[3] == 0x7E: inp.delete_forward()
            term.render(); return True
        if b in (0x7F, 0x08):
            inp.backspace()
            if not paste_mode: term.render()
            return True
        if b == 0x0D:
            if paste_mode:
                if not inp.text.endswith("\n"): inp.insert("\n")
                term.render(); return True
            logger.debug("ENTER: text=%r busy=%s len=%d", inp.text, busy, len(inp.text))
            text = inp.text.strip()
            if text:
                if text.lower() in ("quit", "exit"): return False

                # If a rant agent was selected, use this message as the rant
                # (rant 2026-08-17T11:51:59: routes through the agent for
                # polish/confirm, then the submit_rant tool records it)
                if _rant_agent:
                    hint = (
                        f"[Host wants to submit this rant — polish it, ask for "
                        f"confirmation if needed, then call submit_rant "
                        f"(agent: {_rant_agent})]\n{text}"
                    )
                    # This path echoes its own user row too, so it parks it the
                    # same way the ordinary submit does — the id is minted here,
                    # before the send, and handed to `send_task` so the frame
                    # that answers this request fills this row (rant
                    # 2026-10-09T09:25:00; every echoed row, not just the main
                    # submit's).
                    rid = new_task_id()
                    parked_user_rows.park(
                        rid, chat.add("user", f"/rant @{_rant_agent} {text}"))
                    chat.add("assistant", "")
                    msg_count += 1; _update_left_extra()
                    _last_center = "thinking..."
                    status.update(center=_last_center)
                    term.render()
                    # Capture the pre-send busy state here, as the main submit
                    # path does before ITS send: `was_busy` is this function's
                    # own local (the assignment further down is what binds it),
                    # so a read that does not follow one raises
                    # UnboundLocalError — the /rant-with-agent path crashed
                    # on every Enter (issue #1759).
                    was_busy = busy
                    rid = await conn.send_task(session_id=session_id, cwd=cwd,
                                               prompt=hint, id=rid)
                    if was_busy:
                        _queued_sends.append({"id": rid, "prompt": hint, "images": None})
                    _rant_agent = None
                    status.update(center=server_id or "emrg")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Pending escalation approval — the next line is the answer.
                # Handled before every other command: the daemon is holding a
                # call open on this answer, and a line meant as "yes" must not
                # be read as a prompt to send. **Only while the deadline holds**:
                # the daemon refuses the call at its own timeout, so an expired
                # question must not swallow the host's next prompt (rant
                # 2026-09-29T15:52:38.987951+08:00 follow-up).
                if _approval_pending is not None:
                    request_id, _question, _deadline = _approval_pending
                    _approval_pending = None
                    if not approval_question_is_still_live(
                        now=time.monotonic(), deadline=_deadline,
                    ):
                        # Expired: the daemon already refused the call, so this
                        # line is the host typing, not an answer to anything —
                        # and it is left to the ordinary prompt path below
                        # rather than consumed and erased here. Consuming it was
                        # the swallow the deadline exists to prevent: the host's
                        # prompt vanished along with the question.
                        chat.add("system",
                            "The approval question expired unanswered — that call "
                            "stays at its default tier.")
                        status.update(center=server_id or "emrg")
                        term.render()
                    else:
                        approved = text.strip().lower() in ("y", "yes", "approve", "ok")
                        await conn.send_command(
                            "approval_response",
                            request_id=request_id,
                            approved=approved,
                        )
                        chat.add("system",
                            "Approved for this one call." if approved
                            else "Refused — the command stays at its default tier.")
                        status.update(center=server_id or "emrg")
                        inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                        return True

                # Pending /skills install confirmation — next line is the answer
                if _skills_confirm is not None:
                    name, cmd = _skills_confirm
                    _skills_confirm = None
                    if text.lower() in ("y", "yes"):
                        await conn.send_command("skills_install", name=name, confirmed=True)
                        chat.add("system", f"Confirmed — installing `{name}` (CLI: `{cmd}`)…")
                    else:
                        chat.add("system", "Install cancelled.")
                    status.update(center=server_id or "emrg")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /memory command
                if text.lower().startswith("/memory"):
                    parts = text.split(None, 1)
                    sub = parts[1].strip() if len(parts) > 1 else ""
                    scope = "agent"
                    mem_id = ""
                    if sub:
                        # /memory session → list session memories
                        # /memory <id> → read specific memory
                        if sub.lower() == "session":
                            scope = "session"
                        elif sub.lower() == "agent":
                            scope = "agent"
                        else:
                            mem_id = sub
                            # Could be a read request — send as read
                            await conn.send_command("read_memory", scope=scope,
                                                    memory_id=mem_id, session_id=session_id,
                                                    cwd=cwd)
        
                            status.update(center="reading memory...")
                            inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                            return True

                    # List memories
                    await conn.send_command("list_memories", scope=scope,
                                            session_id=session_id, cwd=cwd)

                    status.update(center=f"listing {scope} memories...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /compact command
                if text.lower() == "/compact":
                    await conn.send_command("compact", session_id=session_id, cwd=cwd)

                    status.update(center="compacting...")
                    chat.add("system", "Compact requested — summarizing conversation...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /rename command
                if text.lower().startswith("/rename"):
                    parts = text.split(None, 1)
                    title = parts[1].strip() if len(parts) > 1 else ""
                    await conn.send_command("rename_session", session_id=session_id,
                                            cwd=cwd, title=title)

                    if title:
                        status.update(center=f"renaming to {title}...")
                        chat.add("system", f"Renaming session to: {title}")
                    else:
                        status.update(center="generating title...")
                        chat.add("system", "Auto-generating title...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /sessions command
                if text.lower() == "/sessions":
                    await conn.send_command("list_sessions", cwd=cwd)

                    status.update(center="listing sessions...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /delete command
                if text.lower().startswith("/delete"):
                    parts = text.split(None, 1)
                    if len(parts) < 2:
                        # No argument: fetch sessions and enter interactive delete mode
                        delete_sel.pending = True
                        await conn.send_command("list_sessions", cwd=cwd)
                        status.update(center="loading sessions for delete...")
                    else:
                        target_sid = parts[1].strip()
                        # Direct delete by session ID
                        await conn.send_command("delete_session", session_id=target_sid, cwd=cwd)
                        status.update(center=f"deleting {target_sid}...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /skills command (list / available / install / update)
                if text.lower().startswith("/skills"):
                    parts = text.split(None, 1)
                    sub = parts[1].strip() if len(parts) > 1 else ""
                    sub_l = sub.lower()
                    if sub_l == "available":
                        # Installable-skills catalog (rant 2026-08-08T10:14:29)
                        await conn.send_command("skills_available")
                        status.update(center="checking available skills…")
                    elif sub_l.startswith("install "):
                        name = sub[8:].strip()
                        if not name:
                            chat.add("system", "Usage: /skills install <name>")
                        else:
                            await conn.send_command("skills_install", name=name, confirmed=False)
                            status.update(center=f"installing {name}…")
                    elif sub_l == "update":
                        await conn.send_command("skills_update")
                        status.update(center="checking skill updates…")
                    else:
                        # The session's directory, not this process's: the agent
                        # skills a session has are the ones under its own root.
                        lines = skills_listing(Path(cwd) if cwd else None)
                        if lines:
                            chat.add("system", "\n".join(lines))
                        else:
                            chat.add("system", "No skills loaded. Add .md files to ~/.emrg/skills/ or .emrg/skills/")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /image token — detect independent /image token anywhere in input
                if "/image" in inp.text:
                    def _is_image_token(s, i):
                        """Check if /image at position i is an independent token."""
                        before_ok = i == 0 or s[i-1].isspace()
                        after_ok = i + 6 == len(s) or s[i+6].isspace()
                        return before_ok and after_ok
                    pos = inp.text.find("/image")
                    while pos != -1:
                        if _is_image_token(inp.text, pos):
                            has_image, label = _detect_clipboard_image()
                            if has_image:
                                images_dir = session_dir(cwd, session_id) / "images"
                                images_dir.mkdir(parents=True, exist_ok=True)
                                counter = len(_pending_images) + 1
                                tmp_path = images_dir / f"_clipboard_tmp_{counter}.png"
                                if _extract_clipboard_image(str(tmp_path)):
                                    import hashlib
                                    data = tmp_path.read_bytes()
                                    h = hashlib.blake2b(data, digest_size=4).hexdigest()
                                    safe_label = "".join(
                                        c if c.isalnum() or c in "._-" else "_" for c in (label or f"Image{counter}")
                                    )[:40].rstrip("._") or "image"
                                    filename = f"{safe_label}_{h}.png"
                                    final_path = images_dir / filename
                                    if not final_path.exists():
                                        tmp_path.rename(final_path)
                                    else:
                                        tmp_path.unlink()
                                    placeholder = f"[📷 {label or f'Image {counter}'}]"
                                    inp.text = inp.text[:pos] + placeholder + inp.text[pos+6:]
                                    # Adjust cursor if it was after the replaced token
                                    if inp.cursor > pos:
                                        inp.cursor += len(placeholder) - 6
                                    _pending_images.append({
                                        "path": str(final_path),
                                        "label": placeholder,
                                        "position": pos,
                                    })
                                    inp.dirty = True
                                    logger.info("/image token: clipboard image saved: %s at pos %d", filename, pos)
                                else:
                                    # Extraction failed — remove the token
                                    inp.text = inp.text[:pos] + inp.text[pos+6:]
                                    if inp.cursor > pos:
                                        inp.cursor -= 6
                                    inp.dirty = True
                                    _report_clipboard_extraction_failure(chat, tmp_path)
                            else:
                                # No image in clipboard — remove the token
                                inp.text = inp.text[:pos] + inp.text[pos+6:]
                                if inp.cursor > pos:
                                    inp.cursor -= 6
                                inp.dirty = True
                                chat.add("system", "剪贴板中没有图片。请先复制图片到剪贴板（CMD+C 或截图）。")
                            term.render()
                            return True
                        pos = inp.text.find("/image", pos + 1)

                # Handle /version command
                if text.lower() == "/version":
                    import emrg
                    ver = getattr(emrg, "__version__", "dev")
                    chat.add("system", f"EMRG {ver}  |  {server_id}\nSession: {session_title or session_id}\nCWD: {cwd}")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /help command
                if text.lower() == "/help":
                    help_text = """Keyboard Shortcuts
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Editing
  Type text           Insert at cursor
  Enter               Send message
  Esc                 Interrupt response (when busy) / close dialog
  Ctrl+C / Ctrl+D     Quit
  Backspace           Delete left
  Del (Fn+Delete)     Delete right
  Ctrl+U              Delete to line start
  Ctrl+W              Delete word left
  Ctrl+K              Delete to end of line
  ← →                 Move cursor
  Ctrl+A / Ctrl+E     Jump to line start/end
  ↑ ↓                 Navigate history / move between lines
  Home / End          Jump to line start/end
  Opt+Enter           Insert newline (not send)

Navigation
  Scroll/mouse wheel   Browse history (terminal native)
  Tab                  Complete command (/ prefix) or open tool details (↑↓, Esc)
  /                    Type / to show command menu (↑↓ to select, type to filter)
  j / k                Vim-style up/down in session picker

Commands
  /help               Show this help
  /skills             List loaded skills (user + agent)
  /version            Show EMRG version and instance info
  /image              Insert clipboard image into input field
  /compact            Compress conversation history
  /clear              Clear current session and start fresh
  /memory [session|agent|<id>]  Browse memories
  /sessions           Interactive session picker (↑↓/j/k to select)
  /resume [id]        Switch to session (no args = interactive picker, ↑↓/j/k)
  /rename [title]     Rename current session
  /delete [id]        Delete session (no args = interactive picker, ↑↓/j/k)
  /rant <msg>         Send feedback to evolution system
  /rant @<agent> <msg>  Rant to a specific agent
  /rant               Interactive agent picker, then type message
  /model [name]        Switch LLM model (no args = interactive picker)
  /login               Log in to the configuration service (device code)
  /profile [name]      Switch the configuration profile (no args = list them)
  /trigger             List scheduled tasks (type name to trigger)
  /trigger <name>      Manually trigger a scheduled task now
  /task-session        Open a scheduled task's session (↑↓/j/k picker, Enter opens)
  quit / exit         Exit EMRG

Streaming
  ● assistant         Markdown + syntax-highlighted
  ◇ tool              Green tool prefix
  ○ system            Dim system messages
  > user              Cyan user messages"""
                    chat.add("system", help_text)
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /clear command
                if text.lower() == "/clear":
                    await conn.send_command("clear_session", session_id=session_id, cwd=cwd)

                    status.update(center="clearing session...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /rewind command
                if text.lower() == "/rewind":
                    await conn.send_command("list_history", session_id=session_id, cwd=cwd)

                    rewind_sel.pending = True
                    status.update(center="loading session history...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /rant command
                # Rant 2026-08-17T11:51:59: /rant is no longer a direct write —
                # it is a hint that the user wants to submit a rant. The text
                # goes through the normal conversation so the agent can
                # clarify / polish / confirm, then call the submit_rant tool.
                if text.lower().startswith("/rant"):
                    parts = text.split(None, 2)
                    message = parts[1].strip() if len(parts) > 1 else ""
                    agent = None
                    if message.startswith("@"):
                        # /rant @<agent> <message> — agent-targeted rant
                        sub = text.split(None, 2)
                        agent = sub[1][1:]  # strip @
                        message = sub[2].strip() if len(sub) > 2 else ""
                    if not message:
                        if agent:
                            chat.add("system", "Usage: /rant @<agent> <message>")
                            inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                            return True
                        # /rant without args → interactive agent selector
                        agent_sel.pending = True
                        await conn.send_command("list_agents")

                        status.update(center="loading agents...")
                        inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                        return True
                    target = f" (@{agent})" if agent else ""
                    hint = (
                        f"[Host wants to submit this rant — polish it, ask for "
                        f"confirmation if needed, then call submit_rant "
                        f"(agent: {agent if agent else 'emrg'})]\n{message}"
                    )
                    # Parked before the send, under an id minted here — the other
                    # `/rant` shape does the same, so an echoed row on either path
                    # can be filled by the frame that answers it (rant
                    # 2026-10-09T09:25:00).
                    rid = new_task_id()
                    parked_user_rows.park(
                        rid, chat.add("user", f"/rant{target} {message}"))
                    chat.add("assistant", "")
                    msg_count += 1; _update_left_extra()
                    _last_center = "thinking..."
                    status.update(center=_last_center)
                    term.render()
                    # Same capture as the other two send sites — `was_busy` is a
                    # local of this function, so the read below needs a
                    # preceding binding (issue #1759).
                    was_busy = busy
                    rid = await conn.send_task(session_id=session_id, cwd=cwd,
                                               prompt=hint, id=rid)
                    if was_busy:
                        _queued_sends.append({"id": rid, "prompt": hint, "images": None})
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /sandbox command (rant 2026-09-30T09:30:16, extended by
                # rant 2026-10-09T09:43:39). Three shapes now, and the client
                # only ever sends a command: `add`/`remove`/`list` go to
                # `set_sandbox_roots`, a recognised mode goes to `set_sandbox`,
                # and no argument opens the picker. The daemon validates,
                # persists and broadcasts in every case, so this client keeps no
                # tier and no root list of its own — it displays what arrives.
                if text.lower().startswith("/sandbox"):
                    parts = text.split(None, 2)
                    sub = parts[1].strip() if len(parts) > 1 else ""
                    rest = parts[2].strip() if len(parts) > 2 else ""
                    if sub in ("add", "remove", "list"):
                        # The kind is *stated*, never inferred, and the mapping
                        # lives in `grants.split_kind_flag` so this client cannot
                        # spell a kind the model does not have (issue #2492
                        # requirement 1). No flag means a path, which is what
                        # every command before `--registry` did.
                        kind, target = split_kind_flag(rest)
                        await conn.send_command(
                            "set_sandbox_roots",
                            session_id=session_id, cwd=cwd, op=sub, path=target,
                            kind=kind,
                        )
                        status.update(center=f"sandbox roots: {sub}...")
                    elif sub:
                        await conn.send_command(
                            "set_sandbox", session_id=session_id, cwd=cwd, mode=sub
                        )
                        status.update(center=f"setting sandbox tier to {sub}...")
                    else:
                        sandbox_sel.widget = SandboxSelector(
                            list(SANDBOX_MODES), current_sandbox or ""
                        )
                        sandbox_sel.active = True
                        chat.add(sandbox_sel.widget)
                        status.update(center="select sandbox tier")
                        # The picker shows the tier; the roots are the daemon's and
                        # are asked for, never remembered — one read, one reply, so
                        # what `/sandbox` shows cannot drift from what the session
                        # actually carries (rant 2026-10-09T09:43:39 §1).
                        await conn.send_command(
                            "set_sandbox_roots",
                            session_id=session_id, cwd=cwd, op="list", path="",
                        )
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # /login 与 /profile（design §04/§06）：没有登录的机器连一条任务都发不出去，
                # 所以这两条命令是这台机器从"什么都跑不了"到"能跑"的唯一入口。
                if text.lower().startswith("/login"):
                    _login_pending = None
                    await conn.send_command("login_start")
                    status.update(center="starting login...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                if text.lower().startswith("/profile"):
                    parts = text.split(None, 1)
                    name = parts[1].strip() if len(parts) > 1 else ""
                    if name:
                        # 账号里还没有这个名字时，daemon 的 `not_found` 会让收帧那边先建
                        # 一个空的再选它——宿主只需要说一次想要的后果。
                        _profile_create_name = name
                        await conn.send_command("switch_profile", name=name)
                        status.update(center=f"switching to profile {name}...")
                    else:
                        _config_intent = "profiles"
                        await conn.send_command("get_config")
                        status.update(center="reading profiles...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /model command (host request, 2026-12-14). A name named
                # here applies to **this conversation**: the model every other
                # session follows is left alone, and `/model global` is how a
                # conversation goes back to following it. The daemon stores the
                # choice with the session, so it survives a restart and a second
                # client sees it.
                if text.lower().startswith("/model"):
                    parts = text.split(None, 1)
                    model_arg = parts[1].strip() if len(parts) > 1 else ""
                    if model_arg:
                        name = "" if model_arg.lower() in ("global", "reset") else model_arg
                        await conn.send_command(
                            "set_model", model=name,
                            session_id=session_id, cwd=cwd,
                        )
                        status.update(center=(
                            f"switching to {model_arg}..." if name
                            else "back to the global model..."
                        ))
                    else:
                        # /model without args → interactive picker for this session
                        model_sel.pending = True
                        await conn.send_command(
                            "list_models", session_id=session_id, cwd=cwd,
                        )
    
                        status.update(center="loading models...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /task-session command (rant 2026-09-17T18:36:08): the
                # same picker as /trigger, but Enter opens the task's session
                # rather than triggering it. Only the no-argument form exists —
                # a name argument would be a second way to say what the picker
                # already shows, so it is refused rather than half-supported.
                if text.lower().startswith("/task-session"):
                    parts = text.split(None, 1)
                    if len(parts) > 1 and parts[1].strip():
                        chat.add("system", "Usage: /task-session (no arguments — pick from the list)")
                        status.update(center=server_id or "emrg")
                    else:
                        _task_list_intent = "session"
                        await conn.send_command("list_tasks")
                        status.update(center="loading tasks...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /trigger command
                if text.lower().startswith("/trigger"):
                    parts = text.split(None, 1)
                    task_name = parts[1].strip() if len(parts) > 1 else ""
                    if task_name:
                        # /trigger <name> → direct trigger
                        await conn.send_command("trigger_task", name=task_name)
                        status.update(center=f"triggering task '{task_name}'...")
                    else:
                        # /trigger without args → list tasks
                        _task_list_intent = "trigger"
                        await conn.send_command("list_tasks")
                        status.update(center="loading tasks...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # Handle /resume command
                if text.lower().startswith("/resume"):
                    parts = text.split(None, 1)
                    if len(parts) < 2:
                        # No argument: enter interactive session selection
                        session_sel.pending = True
                        await conn.send_command("list_sessions", cwd=cwd)
    
                        status.update(center="loading sessions...")
                    else:
                        target_sid = parts[1].strip()
                        # Deactivate selector if active
                        session_sel.active = False
                        chat.remove(session_sel.widget)
                        session_sel.widget = None
                        session_sel.pending = False
                        # Ask where the session lives instead of assuming it is
                        # here: the id may name another agent's session — a
                        # scheduled task's, above all — and `cwd` is this
                        # client's, not that session's (rant 2026-09-29T15:52:49,
                        # requirement 6). The answer drives the resume.
                        _resume_pending_sid = target_sid
                        await conn.send_command(
                            "resolve_session_cwd", session_id=target_sid, cwd=cwd
                        )
    
                        status.update(center=f"opening {target_sid}...")
                    inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render()
                    return True

                # P1 queue-injection (daemon #655): sending while busy no longer
                # blocks — the daemon queues the task (task_queued) and injects
                # it at the next round boundary, or re-sends via queued_requeue
                # when the turn ends. Track the send for requeue.
                was_busy = busy

                turn_ended_cancelled = False  # a new turn is this client's to show
                cancel_receipt_held = False   # and no earlier receipt is this turn's
                busy = True; need_new_assistant = True  # rant #32: force new StreamingMarkdown per response
                turn_running = True  # this turn is on screen from now on
                _request_start = time.time()
                # The timer reads `_request_start` every second, so a running one
                # needs no restart to re-align — only one that has stopped needs
                # starting (issue: a stale finished task blocked the restart).
                _ensure_elapsed_timer()
                logger.debug("SUBMIT: text=%r", text)
                # Echoed at once so typing stays instant, and parked: the clock on
                # it can only come from the daemon, which writes the record and
                # answers with `user_message` (rant 2026-10-09T09:25:00).
                rid = new_task_id()
                parked_user_rows.park(rid, chat.add("user", inp.text))
                # Mirror the daemon's rule here so the list this client walks back
                # through is the one the daemon will hold: consecutive identical prompts
                # collapse, and the authoritative copy is re-read on the next session
                # switch (issue #2349).
                if text.strip() and (not history or history[-1] != text.strip()):
                    history.append(text.strip())
                stream_buffer = ""
                history_index = -1  # reset history navigation on submit
                chat.add("assistant", "")
                msg_count += 1; _update_left_extra()
                logger.debug("ROWS after asst: %d [%s]", len(chat.rows),
                    _rows_for_log(chat.rows, 20))
                _last_center = "thinking..."
                status.update(center=_last_center)
                term.render()
                # Drop images whose placeholder was deleted from the input text
                if _pending_images:
                    _pending_images[:] = [img for img in _pending_images if img.get("label") in inp.text]
                images = _pending_images or None
                _pending_images = []
                # Auto-title a fresh, untitled session from its first user
                # message (Codex #40492 borrow: unnamed sessions/tasks get a
                # descriptive title automatically). Deterministic text-derived
                # title — free, no LLM call. Skips slash commands.
                if msg_count == 1 and not session_title:
                    auto_title = _auto_title_from_prompt(text)
                    if auto_title:
                        await conn.send_command("rename_session", session_id=session_id,
                                                cwd=cwd, title=auto_title)
                rid = await conn.send_task(session_id=session_id, cwd=cwd, prompt=text,
                                           images=images, id=rid)
                if was_busy:
                    _queued_sends.append({"id": rid, "prompt": text, "images": images})
                logger.info("task sent, prompt_len=%d chars", len(text))
            inp.text = ""; inp.cursor = 0; inp.dirty = True; term.render(); return True
        if b == 0x1B and len(data) >= 2 and data[1] in (0x0D, 0x0A):
            inp.insert("\n")
            if not paste_mode: term.render()
            return True
        if b == 0x1B: return True
        if 0x20 <= b <= 0x7E:
            inp.insert(chr(b))
            if not paste_mode: term.render()
            return True
        # Multi-byte UTF-8 (CJK, emoji, etc.) — decode the full sequence
        if b >= 0x80:
            try:
                char = data.decode("utf-8")
                inp.insert(char)
            except UnicodeDecodeError:
                pass
            if not paste_mode: term.render()
            return True
        if b == 0x0A:
            if paste_mode:
                if not inp.text.endswith("\n"): inp.insert("\n")
            else: inp.insert("\n")
            if not paste_mode: term.render()
            return True
        return True

    parser = InputParser()
    try:
        while True:
            # Race stdin queue get against SIGWINCH resize event
            # (add_reader + Queue — no thread pool, no leaked os.read threads)
            stdin_ft = asyncio.ensure_future(stdin_queue.get())
            resize_ft = asyncio.ensure_future(_resize_event.wait())
            done, pending = await asyncio.wait(
                [stdin_ft, resize_ft], return_when=asyncio.FIRST_COMPLETED)

            # Cancel whichever future didn't fire (both are safe to cancel)
            for ft in pending:
                ft.cancel()
                try: await ft
                except (asyncio.CancelledError, Exception): pass

            # Process resize immediately (real-time, no keypress needed)
            if _resize_event.is_set():
                _resize_event.clear()
                try: term.handle_resize()
                except Exception:
                    logger.debug("resize handler failed", exc_info=True)

            # Skip data processing if stdin didn't fire
            if stdin_ft not in done:
                continue

            data = stdin_ft.result()
            if not data: break

            for seq in parser.feed(data):
                if not await handle_key(seq): return
            while parser.has_pending():
                try:
                    more = await asyncio.wait_for(stdin_queue.get(), timeout=0.05)
                    for seq in parser.feed(more):
                        if not await handle_key(seq): return
                except asyncio.TimeoutError:
                    # Flush standalone Escape (Claude Code style: 50ms timer for lone ESC)
                    if parser._buf == bytearray(b'\x1b'):
                        parser._buf.clear()
                        if not await handle_key(b'\x1b'): return
                    break
    except Exception: logger.exception("TUI main loop crashed")
    finally:
        # R123: Windows 无 add_reader（线程 reader）→ remove_reader 需保护；
        # 停掉轮询/读线程（daemon=True 兜底，显式 stop 更干净）。
        if sys.platform == "win32":
            _win_resize_stop.set()
            _win_stdin_stop.set()
        else:
            try:
                loop.remove_reader(stdin_fd)
            except (NotImplementedError, ValueError):
                pass
        logger.info("disconnecting from emrgd")
        read_task.cancel()
        try: await read_task
        except (asyncio.CancelledError, Exception): pass
        try:
            await conn.close()
        except Exception:
            pass
        term.shutdown(); sys.stdout.write("\n"); sys.stdout.flush()


def _format_args(args: dict, tool_name: str = "") -> str:
    """Format tool arguments for compact, human-readable display in the ToolCard header.

    Instead of raw JSON, shows the most relevant argument for each tool type.
    """
    if not args:
        return ""

    # Tool-specific human-readable formats
    # Both shell dialects share one layout, because they share one argument name
    # (`command`) and one meaning — the dialect is the tool's identity, not a
    # difference the header should show (design §14.5 item 7). The set comes from
    # the roster's one definition rather than repeating "bash" here, where a
    # second dialect would have been silently mis-formatted.
    if tool_name in SHELL_TOOL_NAMES:
        cmd = args.get("command", "")
        workdir = args.get("workdir")
        if cmd:
            # Show first non-empty line, truncate long commands
            first_line = ""
            for raw_line in cmd.split("\n"):
                stripped = raw_line.strip()
                if stripped:
                    first_line = stripped
                    break
            if not first_line:
                first_line = cmd.split("\n")[0].strip()
            # Prefix with workdir if set
            prefix = f"[{workdir}] " if workdir else ""
            remaining = 70 - len(prefix)
            # Guard: always show at least 8 chars of the command
            if remaining < 8:
                remaining = 8
                # Truncate the workdir to fit — keep last 20 chars
                if workdir:
                    short_dir = workdir if len(workdir) <= 20 else "…" + workdir[-19:]
                    prefix = f"[{short_dir}] "
                    remaining = 70 - len(prefix)
                    if remaining < 8:
                        remaining = 8
            if len(first_line) > remaining:
                first_line = first_line[:remaining - 3] + "..."
            return prefix + first_line
    elif tool_name in ("read", "write", "edit"):
        fp = args.get("file_path", "")
        if fp:
            name = PurePath(fp).name
            # Compact path display
            short = "…/" + name if len(fp) > 50 else fp
            # Add context: size for write, range for read
            if tool_name == "write":
                content_len = len(args.get("content", ""))
                if content_len >= 1024:
                    short += f" ({content_len // 1024}KB)"
                elif content_len > 0:
                    short += f" ({content_len}B)"
            elif tool_name == "read":
                sl = args.get("start_line") or args.get("offset")
                ll = args.get("line_limit") or args.get("limit")
                if sl and ll:
                    short += f" [L{sl}:L{int(sl) + int(ll)}]"
                elif sl:
                    short += f" [from L{sl}]"
            return short

    # Fallback: JSON dump (truncated)
    arg_str = json.dumps(args, ensure_ascii=False)
    if len(arg_str) > 60:
        arg_str = arg_str[:57] + "..."
    return arg_str


def run_client(init_auto_evolve: bool = False):
    """Start the TUI client; the terminal belongs to the TUI for the session.

    Containment is installed *here*, before ``asyncio.run`` builds the event
    loop, so nothing internal — a record emitted during loop creation, a
    handler whose own ``emit`` fails, an unhandled traceback — can reach the
    screen (rant 2026-09-14T21:50:54). The only escape hatch is ``console``,
    the terminal stream captured before installation, which carries the
    messages a user must actually read.
    """
    console = sys.stderr
    containment = _contain_stderr_for_tui()
    try:
        asyncio.run(interactive(init_auto_evolve=init_auto_evolve, console=console))
    except BaseException:
        # Deliberately no restore(): the traceback of the exception that ended
        # the session is printed by *our* caller, after this function returns.
        raise
    containment.restore()
