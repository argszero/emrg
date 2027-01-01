"""The two client messages behind the scheduled-message page (host, 2027-01-01).

The tool side (`schedule_message`, `list_scheduled`, `cancel_scheduled`) answers the
model about one session address. The host has no address in mind: the page shows every
schedule this machine keeps, and deletes one by its `schedule_id`. So there are two
more client messages — `list_scheduled` → `scheduled_list`, `cancel_scheduled` →
`scheduled_cancel_result` — and this file is what says they answer.

What each test names:

* a row carries the record's own fields plus the title of the session it targets, and
  the rows come soonest-first, so the page reads the way the host would;
* a record whose session is no longer on this machine is still listed and says so,
  because a schedule nobody can deliver is exactly what the host needs to see;
* a cancel removes exactly the named record and answers `ok`; an id no record has is an
  error rather than a silent success;
* the listing is a read: it leaves the record file byte-identical.

No daemon is started, stopped or restarted: the messages are handed to `_process_message`
with a writer that records what came back, and every path (record file, index, auth) is
this test's own tmp directory.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta

import pytest

from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import remote_config
from emrg.server import scheduled_messages as scheduled
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.server.remote_config import AuthRecord
from emrg.sessions_index import upsert_session_index

USER = "u_account"
MID = "m_machine"
TARGET = "s_target"
MISSING = "s_gone"


class _Writer:
    """Records every frame the daemon writes back."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, data) -> None:
        self.sent.append(json.loads(data))


def _ask(server: EmrgServer, message: dict) -> list[dict]:
    """Send one client message; answer the frames it came back with."""
    writer = _Writer()
    asyncio.run(server._process_message(message, writer))
    return writer.sent


def _frames(sent: list[dict], kind: str) -> list[dict]:
    return [frame for frame in sent if frame.get("type") == kind]


def _rig(tmp_path, monkeypatch) -> tuple[EmrgServer, datetime]:
    """A logged-in server with one titled session on this machine, and `now`."""
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "fire-marker")
    monkeypatch.setattr(
        daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", tmp_path / "fire-round",
    )
    auth = tmp_path / "auth.json"
    remote_config.write_auth(
        AuthRecord(token="tok", machine_id=MID, login="me", user_id=USER), path=auth,
    )
    monkeypatch.setattr(remote_config, "auth_file", lambda: auth)
    AgentRegistry(daemon_mod.register_for_reading()).upsert("work", str(tmp_path))
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    session = server._get_or_create_session(TARGET, tmp_path)
    session.rename("修登录")
    return server, datetime.now().astimezone()


def _record(
    session_id: str, schedule_id: str, *, now: datetime, hours: int,
    message: str = "the build is green",
) -> dict:
    """One record whose one moment lands `hours` from `now`."""
    start = (now + timedelta(hours=hours)).replace(microsecond=0).isoformat()
    record = scheduled.build_record(
        schedule_id=schedule_id, session_id=session_id, sender=USER,
        message=message, rules=[{"start": start}], now=now,
    )
    scheduled.add_record(record)
    return record


# ── the listing ───────────────────────────────────────────────────────────


def test_the_listing_answers_this_machines_records_soonest_first(tmp_path, monkeypatch):
    """The page shows every schedule the machine keeps, with the record's own fields."""
    server, now = _rig(tmp_path, monkeypatch)
    _record(TARGET, "sch-late", now=now, hours=5, message="the late one")
    _record(TARGET, "sch-soon", now=now, hours=1, message="the soon one")

    frame, = _frames(_ask(server, {"type": "list_scheduled"}), "scheduled_list")
    rows = frame["schedules"]
    assert [row["schedule_id"] for row in rows] == ["sch-soon", "sch-late"], (
        "soonest first — the order the page reads in"
    )
    soon = rows[0]
    for field in ("schedule_id", "session_id", "sender", "message", "rules",
                  "tz_offset", "next_at", "created_at"):
        assert field in soon, f"the row lost the record's own field {field}"
    assert soon["message"] == "the soon one"
    assert soon["session_id"] == TARGET
    assert soon["session_title"] == "修登录", (
        "the row names the conversation, not only its id"
    )
    assert soon["session_found"] is True


def test_a_record_whose_session_is_gone_is_listed_and_says_so(tmp_path, monkeypatch):
    """A schedule nobody can deliver is the one the host most needs to see."""
    server, now = _rig(tmp_path, monkeypatch)
    _record(MISSING, "sch-orphan", now=now, hours=1)

    frame, = _frames(_ask(server, {"type": "list_scheduled"}), "scheduled_list")
    row, = frame["schedules"]
    assert row["schedule_id"] == "sch-orphan"
    assert row["session_found"] is False
    assert row["session_title"] == "", "an absent session invents no title"


def test_the_listing_is_a_read(tmp_path, monkeypatch):
    """Asking does not write: the record file is the delivery loop's to rewrite."""
    server, now = _rig(tmp_path, monkeypatch)
    _record(TARGET, "sch-one", now=now, hours=1)
    before = scheduled.records_path().read_bytes()

    _ask(server, {"type": "list_scheduled"})

    assert scheduled.records_path().read_bytes() == before


def test_the_listing_of_an_empty_machine_is_an_empty_list(tmp_path, monkeypatch):
    server, _ = _rig(tmp_path, monkeypatch)

    frame, = _frames(_ask(server, {"type": "list_scheduled"}), "scheduled_list")

    assert frame["schedules"] == [], "no records is an empty list, not a missing key"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
def test_a_fifo_where_a_sessions_meta_belongs_does_not_wedge_the_listing(tmp_path, monkeypatch):
    """The listing runs on the daemon's own message loop: it asks the kind before it reads."""
    server, now = _rig(tmp_path, monkeypatch)
    _record("s_fifo", "sch-fifo", now=now, hours=1)
    holder = tmp_path / "fifo-session"
    holder.mkdir()
    os.mkfifo(holder / "meta.json")
    upsert_session_index("s_fifo", holder)

    frame, = _frames(_ask(server, {"type": "list_scheduled"}), "scheduled_list")
    row = next(item for item in frame["schedules"] if item["schedule_id"] == "sch-fifo")

    assert row["session_found"] is False, "a meta that cannot be read is not a session that is here"
    assert row["session_title"] == ""


# ── the cancel ────────────────────────────────────────────────────────────


def test_cancel_removes_exactly_the_named_record(tmp_path, monkeypatch):
    server, now = _rig(tmp_path, monkeypatch)
    _record(TARGET, "sch-keep", now=now, hours=1)
    _record(TARGET, "sch-drop", now=now, hours=2)

    frame, = _frames(
        _ask(server, {"type": "cancel_scheduled", "schedule_id": "sch-drop"}),
        "scheduled_cancel_result",
    )
    assert frame["ok"] is True
    assert frame["schedule_id"] == "sch-drop"
    kept = [record["schedule_id"] for record in scheduled.read_records()]
    assert kept == ["sch-keep"], "the other record is not collateral"


def test_cancel_with_an_unknown_id_is_an_error_and_leaves_the_file_alone(tmp_path, monkeypatch):
    server, now = _rig(tmp_path, monkeypatch)
    _record(TARGET, "sch-keep", now=now, hours=1)
    before = scheduled.records_path().read_bytes()

    frame, = _frames(
        _ask(server, {"type": "cancel_scheduled", "schedule_id": "sch-nope"}),
        "scheduled_cancel_result",
    )
    assert frame["ok"] is False and "sch-nope" in frame["error"]
    assert scheduled.records_path().read_bytes() == before


def test_cancel_without_an_id_is_refused_before_the_file_is_touched(tmp_path, monkeypatch):
    """A cancel that named nothing must not be answered as a success."""
    server, now = _rig(tmp_path, monkeypatch)
    _record(TARGET, "sch-keep", now=now, hours=1)
    before = scheduled.records_path().read_bytes()

    frame, = _frames(
        _ask(server, {"type": "cancel_scheduled"}),
        "scheduled_cancel_result",
    )
    assert frame["ok"] is False and "schedule_id" in frame["error"]
    assert scheduled.records_path().read_bytes() == before
