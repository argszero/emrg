"""One `list_history` answer is a page, not the whole conversation.

Issue #3283 made the interface's history read reach past the last compaction, so the
sequence behind it is no longer bounded by what `history.jsonl` happens to hold. Both
clients ask for the records mode **without a limit** — the TUI's replay request names
only `include_records` — so without a default page the answer is whatever the session ever
wrote. Measured on this host's own session before the bound was added: 76,132 records,
~172 MB in one frame, against a client that waits 5 s for it.

What is asserted here is the bound, the way back, and what the bound may not touch: a page
is never smaller than the live window it replaces, because that window is exactly what the
answer held before the archives joined it. A client that does not page keeps the reach it
had, and the truncation falls on the records the archive added.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from emrg.server.daemon import _HISTORY_PAGE_DEFAULT
from emrg.session import Session

from tests.test_history_projection_carries_images import _FakeWs, _make_server


def _session_with(tmp_path, count: int) -> Session:
    session = Session.create_with_id("page-history", tmp_path)
    for i in range(count):
        session.append_message({"type": "message", "role": "user", "content": f"msg {i}"})
    return session


def _compacted_session(tmp_path, count: int) -> Session:
    """A session whose live file holds a summary and a short tail, the way `compact` leaves it.

    The per-day archive is append-only, so it still holds every record while the live file
    keeps four. That gap is the shape the page bound exists for: a session that was never
    compacted has no archive prefix, and a page test written on one asserts the bound
    against a sequence the bound was never needed for.
    """
    session = _session_with(tmp_path, count)
    live = session._read_history()
    summary = {
        "timestamp": datetime.now().isoformat(),
        "type": "summary",
        "content": "the turns before the compaction",
    }
    session._write_history([summary] + live[-3:])
    return session


def _answer(tmp_path, session, **msg) -> dict:
    server = _make_server(tmp_path)
    ws = _FakeWs()
    asyncio.run(server._process_message(
        {"type": "list_history", "session_id": session.session_id,
         "cwd": str(tmp_path), **msg},
        ws,
    ))
    frames = [f for f in ws.sent if f.get("type") == "history_list"]
    assert frames, f"no history_list frame was sent: {ws.sent}"
    return frames[0]


def test_the_records_mode_with_no_limit_is_a_page(tmp_path):
    """The TUI's own request, which names no limit, cannot carry everything."""
    session = _compacted_session(tmp_path, 400)

    frame = _answer(tmp_path, session, include_records=True)

    assert len(frame["messages"]) == _HISTORY_PAGE_DEFAULT
    assert frame["has_more"] is True


def test_the_page_is_the_newest_records(tmp_path):
    """A client that never pages back still sees the end of the conversation."""
    session = _compacted_session(tmp_path, 400)

    frame = _answer(tmp_path, session, include_records=True)

    assert frame["messages"][-1]["content"] == "msg 399"


def test_a_live_window_larger_than_the_page_is_never_cut(tmp_path):
    """The default is a floor, never a cap on what the client already had.

    Before the archives joined the read, this answer was the whole of `history.jsonl`. A
    bound that trims it would shorten a client that cannot page, and neither the TUI nor
    its request says how long a conversation is.
    """
    session = _session_with(tmp_path, _HISTORY_PAGE_DEFAULT + 50)

    frame = _answer(tmp_path, session, include_records=True)

    assert len(frame["messages"]) == _HISTORY_PAGE_DEFAULT + 50
    assert frame["has_more"] is False


def test_the_cursor_reaches_every_record_the_pages_left_out(tmp_path):
    """`has_more` is honest only if the cursor it implies actually works."""
    session = _compacted_session(tmp_path, 400)

    first = _answer(tmp_path, session, include_records=True)
    older = _answer(
        tmp_path, session, include_records=True,
        before_index=first["messages"][0]["record_index"],
    )
    oldest = _answer(
        tmp_path, session, include_records=True,
        before_index=older["messages"][0]["record_index"],
    )

    seen = [m["record_index"] for f in (first, older, oldest) for m in f["messages"]]
    # Three pages cover the transcript end to end: 400 messages plus the summary the
    # compaction wrote, which records mode projects too, and no record in two pages.
    assert len(seen) == len(set(seen)), "a page repeated a record"
    assert len(seen) == 401
    assert min(seen) == 0
    assert max(seen) == 400
    assert oldest["has_more"] is False


def test_a_short_session_is_one_page_with_nothing_more(tmp_path):
    """The bound must not manufacture a second page out of a conversation that fits."""
    session = _session_with(tmp_path, 5)

    frame = _answer(tmp_path, session, include_records=True)

    assert len(frame["messages"]) == 5
    assert frame["has_more"] is False


def test_the_message_mode_is_bounded_the_same_way(tmp_path):
    """The user-only mode read the same unbounded sequence, so it gets the same page."""
    session = _compacted_session(tmp_path, 420)

    frame = _answer(tmp_path, session)

    assert len(frame["messages"]) == _HISTORY_PAGE_DEFAULT
    assert frame["has_more"] is True


def test_a_client_that_names_a_limit_still_gets_it(tmp_path):
    """The default is a floor for silence, never a ceiling on the client."""
    session = _session_with(tmp_path, _HISTORY_PAGE_DEFAULT + 20)

    frame = _answer(tmp_path, session, include_records=True, limit=7)

    assert len(frame["messages"]) == 7


def test_the_bound_keeps_one_answer_small(tmp_path):
    """The measurement the bound exists for: bytes in the frame, not records counted."""
    session = _compacted_session(tmp_path, 250)
    session.append_message(
        {"type": "message", "role": "user", "content": "x" * 200_000}
    )

    frame = _answer(tmp_path, session, include_records=True)

    # 200 records of ordinary prose plus one very large one. The number is a ceiling for
    # this shape, not a target: what it rules out is the answer growing with the session.
    assert len(json.dumps(frame["messages"], ensure_ascii=False)) < 1_000_000
