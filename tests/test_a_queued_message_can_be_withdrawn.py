"""Withdrawing one letter from a session's inbox, and the queue the answer carries.

The inbox is one file per session, `<session dir>/inbox.jsonl`: every reader counts rows
from it, so a withdrawal is a rewrite of that file and the answer carries the queue as it
now stands — the client redraws from that, rather than renumbering its own copy. Two
computers of one number is how they come to disagree.

The withdrawal resolves the session through the global sessions index (the same lookup a
resume does), so every session here is created through `_get_or_create_session`, which
registers it there; the index itself is the suite's redirected temp one.

`_process_message` is driven directly with a writer stand-in, the way the rest of this
suite does it. No daemon is started, stopped or restarted.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from emrg.config import LlmConfig
from emrg.server import inbox as inbox_store
from emrg.server.daemon import EmrgServer, _queue_preview


class _FakeWriter:
    """Minimal writer stand-in: `_send` reaches the client through `ws.send`."""

    def __init__(self) -> None:
        self._frames: list[bytes] = []

    async def send(self, data) -> None:
        if isinstance(data, (bytes, bytearray)):
            self._frames.append(bytes(data))
        else:
            self._frames.append(data.encode() if isinstance(data, str) else data)


def _server() -> EmrgServer:
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    # Never the host's real register: a test that writes it has already failed outside
    # its own assertions.
    server._agents_log = Path(tempfile.mkdtemp()) / "agents.yml"
    return server


def _drive(server: EmrgServer, msg: dict) -> list[dict]:
    """One `_process_message` call, returning the frames it sent."""
    writer = _FakeWriter()
    asyncio.run(server._process_message(msg, writer))  # type: ignore[arg-type]
    return [json.loads(raw) for raw in writer._frames]


def _queue(server: EmrgServer, cwd: Path, session_id: str, *ids: str) -> Path:
    """Put `ids` in the session's inbox file, in order; answer the file's path."""
    session = server._get_or_create_session(session_id, cwd)
    path = inbox_store.inbox_path(session._dir)
    for rid in ids:
        inbox_store.append_row(path, {
            "request_id": rid,
            "prompt": f"prompt {rid}",
            "images": None,
            "sandbox": None,
            "tools": None,
            "timestamp": "",
            "sender": "",
            "recipient": "",
            "input_history": True,
            "touched": False,
        })
    return path


def _positions(path: Path) -> list[tuple[str, int]]:
    return [(row["request_id"], row["position"]) for row in inbox_store.queue_view(path)]


def _ack(frames: list[dict]) -> dict:
    """The frame answering a withdrawal."""
    acks = [f for f in frames if f.get("type") == "inbox_withdrawn"]
    assert acks, f"no inbox_withdrawn frame in {frames!r}"
    return acks[-1]


# ── the withdrawal itself ─────────────────────────────────────────


def test_withdrawing_one_leaves_the_others_and_renumbers_them(tmp_path):
    """The queue the answer carries is the one that exists, numbered from 1.

    The remaining letters are asserted **by name**, not by count: a withdrawal that
    removed the wrong row leaves the same length behind.
    """
    server = _server()
    path = _queue(server, tmp_path, "s1", "r1", "r2", "r3")

    frames = _drive(
        server, {"type": "withdraw_message", "session_id": "s1", "request_id": "r1"},
    )

    assert _positions(path) == [("r2", 1), ("r3", 2)]
    ack = _ack(frames)
    assert ack["ok"] is True
    assert ack["changed"] is True
    assert ack["session_id"] == "s1"
    assert ack["request_id"] == "r1"
    assert [row["request_id"] for row in ack["queue"]] == ["r2", "r3"]
    assert [row["position"] for row in ack["queue"]] == [1, 2]


def test_the_last_one_leaves_no_empty_queue_behind(tmp_path):
    """The file is left with no rows, not with a row that says "empty"."""
    server = _server()
    path = _queue(server, tmp_path, "s1", "r1")

    frames = _drive(
        server, {"type": "withdraw_message", "session_id": "s1", "request_id": "r1"},
    )

    assert inbox_store.read_rows(path) == []
    ack = _ack(frames)
    assert ack["ok"] is True
    assert ack["changed"] is True
    assert ack["queue"] == []


def test_withdrawing_something_not_queued_changes_nothing(tmp_path):
    """Not an error: the letter may have been delivered or withdrawn a moment earlier.

    The queue in the answer still says what is true now, which is the only thing the
    interface needs — a refusal here would show a host an error for a race they did not
    cause and cannot act on.
    """
    server = _server()
    path = _queue(server, tmp_path, "s1", "r1", "r2")

    frames = _drive(
        server, {"type": "withdraw_message", "session_id": "s1", "request_id": "gone"},
    )

    assert _positions(path) == [("r1", 1), ("r2", 2)]
    ack = _ack(frames)
    assert ack["ok"] is True
    assert ack["changed"] is False
    assert [row["request_id"] for row in ack["queue"]] == ["r1", "r2"]


def test_a_frame_missing_a_field_is_refused_and_named(tmp_path):
    """The refusal says which field is missing, so the reader does not have to guess."""
    server = _server()
    path = _queue(server, tmp_path, "s1", "r1")

    frames = _drive(server, {"type": "withdraw_message", "session_id": "s1"})

    ack = _ack(frames)
    assert "request_id" in ack["error"]
    assert "ok" not in ack
    # …and nothing was removed on the way to saying so.
    assert _positions(path) == [("r1", 1)]


def test_a_session_the_index_does_not_know_is_refused_and_named():
    """The withdrawal finds the inbox through the session index; no session, no guess."""
    server = _server()

    frames = _drive(
        server, {"type": "withdraw_message", "session_id": "s_nowhere", "request_id": "r1"},
    )

    ack = _ack(frames)
    assert "s_nowhere" in ack["error"]
    assert "ok" not in ack


def test_a_withdrawal_is_broadcast_so_a_second_client_sees_it(tmp_path):
    """An inbox belongs to the session, not to the connection that typed into it."""
    server = _server()
    _queue(server, tmp_path, "s1", "r1", "r2")
    broadcasts: list[tuple[str, dict]] = []

    async def _record(session_id: str, data: dict) -> None:
        broadcasts.append((session_id, data))

    server._broadcast = _record  # type: ignore[method-assign]
    _drive(server, {"type": "withdraw_message", "session_id": "s1", "request_id": "r1"})

    inbox_frames = [(sid, data) for sid, data in broadcasts if data.get("type") == "inbox"]
    assert len(inbox_frames) == 1
    sid, frame = inbox_frames[0]
    assert sid == "s1"
    assert [(row["request_id"], row["position"]) for row in frame["queue"]] == [("r2", 1)]


def test_a_withdrawal_that_changed_nothing_is_not_broadcast(tmp_path):
    """No change, no frame: subscribers redraw on the ack's queue, not on noise."""
    server = _server()
    _queue(server, tmp_path, "s1", "r1")
    broadcasts: list[tuple[str, dict]] = []

    async def _record(session_id: str, data: dict) -> None:
        broadcasts.append((session_id, data))

    server._broadcast = _record  # type: ignore[method-assign]
    _drive(server, {"type": "withdraw_message", "session_id": "s1", "request_id": "gone"})

    assert [data for _sid, data in broadcasts if data.get("type") == "inbox"] == []


# ── the view a client draws ───────────────────────────────────────


def test_the_view_numbers_from_one_and_carries_the_opening_words(tmp_path):
    server = _server()
    path = _queue(server, tmp_path, "s1", "r1", "r2")

    view = inbox_store.queue_view(path)

    assert [row["position"] for row in view] == [1, 2]
    assert [row["preview"] for row in view] == ["prompt r1", "prompt r2"]


def test_an_empty_queue_is_an_empty_view(tmp_path):
    """`[]`, not a missing key and not a crash — the shape a client redraws from."""
    assert inbox_store.queue_view(inbox_store.inbox_path(tmp_path / "no-session")) == []


def test_a_preview_is_one_line_and_marks_where_it_was_cut():
    """A multi-line prompt must not break the summary row, and a cut must be visible.

    An unmarked cut is the worse half: the fragment reads as a whole sentence, so a host
    comparing two queued messages would compare two truncations and think they match.
    """
    assert _queue_preview("line one\nline two") == "line one line two"

    long = "x" * 200
    preview = _queue_preview(long)
    assert preview.endswith("…")
    assert len(preview) == 61  # 60 characters plus the ellipsis
    assert preview[:-1] == long[:60]


def test_a_preview_that_fits_is_left_alone():
    exact = "y" * 60
    assert _queue_preview(exact) == exact
    assert not _queue_preview(exact).endswith("…")


def test_nothing_to_preview_is_an_empty_string():
    """A prompt that is empty or whitespace gets no invented placeholder."""
    assert _queue_preview("") == ""
    assert _queue_preview("   \n\t ") == ""
