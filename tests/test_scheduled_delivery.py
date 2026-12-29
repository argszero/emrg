"""Scheduled messages: the tick that turns a due record into a letter.

Two subjects, read off the files the daemon itself reads:

* what a pass writes into the inbox — one row per due moment, the moment as the row's
  ``timestamp``, the address line naming both its times, the sender and the recipient
  the record named;
* what it leaves behind in the record file — ``next_at`` moved past ``now``, the record
  gone when no rule has a moment left, and a record whose session is gone skipped rather
  than left holding the timer.

No daemon is started, stopped or restarted: ``_deliver_due_scheduled`` is called directly
with an explicit ``now``, the LLM is a stub, and the record file, the key file, the agent
register and the session all live under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

from emrg.address import session_address
from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import inbox as inbox_store
from emrg.server import remote_config
from emrg.server import scheduled_messages as scheduled
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.server.remote_config import AuthRecord
from emrg.session import DELIVERED_MARKER, Session, session_dir

USER = "u_account"
MID = "m_machine"
CALLER = "s_caller"
TARGET = "s_target"


def _decoded(address: str) -> str:
    """The payload an address carries, read here without the code under test."""
    body = address[: -len("@emrg")]
    padded = body + "=" * (-len(body) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")

TZ = timezone(timedelta(hours=8))


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    """An instant in December 2026, in the offset the records are written in."""
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def _answer(server: EmrgServer, text: str) -> None:
    """The turn answers `text`."""

    async def fake_stream(messages, tools=None, exchange=None):
        yield {"content": text, "tool_calls": None, "finish_reason": "stop",
               "usage": {"prompt_tokens": 5, "completion_tokens": 2}}

    async def fake_chat(messages, tools=None, exchange=None):
        return {"content": "", "tool_calls": None}

    server.llm.chat_stream = fake_stream
    server.llm.chat = fake_chat


def _rig(tmp_path, monkeypatch, answer: str = "the target answered"):
    """A logged-in server, a register row for `tmp_path`, and the target session.

    Answers `(server, caller_address, target_address)`. The record file needs nothing:
    the suite roots the daemon's global directory under `tmp_path`, so
    `scheduled.records_path()` is already this test's own file.
    """
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "fire-marker")
    monkeypatch.setattr(
        daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", tmp_path / "fire-round",
    )
    auth = tmp_path / "auth.json"
    remote_config.write_auth(
        AuthRecord(token="tok", machine_id=MID, login="me", user_id=USER), path=auth,
    )
    monkeypatch.setattr(remote_config, "auth_file", lambda: auth)
    aid = str(
        AgentRegistry(daemon_mod.register_for_reading()).upsert("work", str(tmp_path))["aid"]
    )
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._get_or_create_session(TARGET, tmp_path)
    _answer(server, answer)
    return (
        server,
        session_address(USER, MID, aid, CALLER),
        session_address(USER, MID, aid, TARGET),
    )


def _inbox(tmp_path: Path) -> Path:
    return inbox_store.inbox_path(session_dir(tmp_path, TARGET))


def _rows(tmp_path: Path) -> list[dict]:
    return inbox_store.read_rows(_inbox(tmp_path))


def _history(tmp_path: Path) -> list[dict]:
    return Session.load(TARGET, tmp_path)._read_history()


def _deliver(server: EmrgServer, now: datetime, *, wait_for_turn: bool = True) -> int:
    """One delivery pass at `now`, waiting for the turn it woke so the loop can close."""

    async def go() -> int:
        written = await server._deliver_due_scheduled(now)
        task = server._session_turn_task.get(TARGET)
        if wait_for_turn and task is not None and not task.done():
            await task
        return written

    return asyncio.run(go())


# ── one moment, one letter ─────────────────────────────────────────────────


def test_a_due_moment_becomes_a_letter_and_the_record_is_gone(tmp_path, monkeypatch):
    server, caller, _target = _rig(tmp_path, monkeypatch)
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-one", session_id=TARGET, sender=caller, message="早上好",
        rules=[{"start": "2026-12-26T07:00:00+08:00"}], now=_at(26, 6),
    ))

    written = _deliver(server, _at(26, 9, 5))

    assert written == 1, "one due moment is one letter"
    assert scheduled.read_records() == [], (
        "a one-shot rule with no moment left must leave no record behind"
    )
    user = [
        record for record in _history(tmp_path)
        if record.get("type") == "message" and record.get("role") == "user"
    ]
    assert user, f"the letter never reached the conversation: {_history(tmp_path)}"
    assert user[-1]["content"] == (
        f"{DELIVERED_MARKER} — a different conversation, which cannot see this one\n"
        f"sender : {_decoded(caller)}\n"
        "sent : 2026-12-26 07:00, now 2026-12-26 09:05\n"
        "body:\n\n早上好"
    ), user[-1]["content"]


def test_a_late_delivery_names_the_slot_it_missed_and_the_moment_it_arrived(
    tmp_path, monkeypatch,
):
    """The machine was off at 07:00 and wakes at 09:05: the two times say so."""
    server, caller, _target = _rig(tmp_path, monkeypatch)
    server._session_busy[TARGET] = True  # keep the rows in the inbox to read them
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-late", session_id=TARGET, sender=caller, message="开会",
        rules=[{"start": "2026-12-26T07:00:00+08:00"}], now=_at(26, 6),
    ))

    _deliver(server, _at(26, 9, 5))

    rows = _rows(tmp_path)
    assert len(rows) == 1, rows
    assert rows[0]["timestamp"] == "2026-12-26T07:00:00+08:00", (
        "the row's own timestamp is the moment the message was meant to be sent"
    )
    assert rows[0]["prompt"].split("\n\n", 1)[0] == (
        f"{DELIVERED_MARKER} — a different conversation, which cannot see this one\n"
        f"sender : {_decoded(caller)}\n"
        "sent : 2026-12-26 07:00, now 2026-12-26 09:05\n"
        "body:"
    ), rows[0]["prompt"]


# ── several missed moments ─────────────────────────────────────────────────


def test_missed_moments_are_each_a_row_and_the_next_is_after_now(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    server._session_busy[TARGET] = True  # a busy session: the rows stay where we can read them
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-cron", session_id=TARGET, sender=caller, message="整点报时",
        rules=[{
            "start": "2026-12-25T20:00:00+08:00", "end": "2026-12-25T23:00:00+08:00",
            "cron": "0 * * * *",
        }],
        now=_at(25, 19),
    ))

    written = _deliver(server, _at(25, 22, 30))

    assert written == 3, "20:00, 21:00 and 22:00 all passed while the machine was away"
    rows = _rows(tmp_path)
    assert [row["timestamp"] for row in rows] == [
        "2026-12-25T20:00:00+08:00",
        "2026-12-25T21:00:00+08:00",
        "2026-12-25T22:00:00+08:00",
    ]
    assert [row["request_id"] for row in rows] == [
        scheduled.request_id_for("sc-cron", _at(25, 20)),
        scheduled.request_id_for("sc-cron", _at(25, 21)),
        scheduled.request_id_for("sc-cron", _at(25, 22)),
    ], "each letter's id comes from the schedule and its own moment"
    assert all(row["touched"] for row in rows), (
        "a busy session reads marked rows at its next round boundary"
    )
    assert all(row["sender"] == caller for row in rows), rows
    assert all(row["recipient"] == target for row in rows), rows
    assert not server._session_turn_task.get(TARGET), "a busy session must not be woken again"
    records = scheduled.read_records()
    assert [record["next_at"] for record in records] == [
        "2026-12-25T23:00:00+08:00"
    ], "the record moves to the first moment after now, keeping its last one"


def test_an_idle_session_gets_one_turn_for_several_rows(tmp_path, monkeypatch):
    server, caller, _target = _rig(tmp_path, monkeypatch)
    starts: list[str] = []
    original = server._start_turn

    def counting(session, req, ws=None):
        starts.append(req.prompt)
        return original(session, req, ws)

    monkeypatch.setattr(server, "_start_turn", counting)
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-many", session_id=TARGET, sender=caller, message="整点报时",
        rules=[{"start": "2026-12-25T20:00:00+08:00", "cron": "0 * * * *"}],
        now=_at(25, 19),
    ))

    written = _deliver(server, _at(25, 22, 30))

    assert written == 3, written
    assert len(starts) == 1, (
        f"one wake per session per pass, however many moments arrived: {starts}"
    )


def test_a_record_whose_session_is_gone_is_skipped_and_moves_on(
    tmp_path, monkeypatch, caplog,
):
    server, caller, _target = _rig(tmp_path, monkeypatch)
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-gone", session_id="s_nowhere", sender=caller, message="还在吗",
        rules=[{"start": "2026-12-26T07:00:00+08:00"}], now=_at(26, 6),
    ))

    with caplog.at_level("WARNING"):
        written = _deliver(server, _at(26, 9, 5))

    assert written == 0, "nobody can deliver a letter to a conversation that is gone"
    assert scheduled.read_records() == [], (
        "the moment is skipped and the record moves on, or the timer would retry it forever"
    )
    assert "s_nowhere" in caplog.text, caplog.text


# ── the sleep between two passes ───────────────────────────────────────────


def test_the_timer_sleeps_to_the_nearest_moment_and_never_past_a_minute(
    tmp_path, monkeypatch,
):
    server, _caller, _target = _rig(tmp_path, monkeypatch)
    assert server._scheduled_sleep_seconds(_at(26, 9)) == 60.0, (
        "with no record there is nothing to wait for: the full minute"
    )

    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-nearest", session_id=TARGET, sender="", message="x",
        rules=[{"start": "2026-12-26T09:00:30+08:00"}], now=_at(26, 9),
    ))
    assert server._scheduled_sleep_seconds(_at(26, 9)) == 30.0, (
        "the nearest moment is half a minute away, so the timer sleeps half a minute"
    )

    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-far", session_id=TARGET, sender="", message="y",
        rules=[{"start": "2026-12-26T09:20:00+08:00"}], now=_at(26, 9),
    ))
    assert server._scheduled_sleep_seconds(_at(26, 9)) == 30.0, (
        "a farther moment never lengthens the wait past the nearest one"
    )
    scheduled.cancel_record("sc-nearest")
    assert server._scheduled_sleep_seconds(_at(26, 9)) == 60.0, (
        "a moment 20 minutes out still sleeps only a minute"
    )

    scheduled.cancel_record("sc-far")
    scheduled.add_record(scheduled.build_record(
        schedule_id="sc-past", session_id=TARGET, sender="", message="z",
        rules=[{"start": "2026-12-26T08:00:00+08:00"}], now=_at(26, 7),
    ))
    assert server._scheduled_sleep_seconds(_at(26, 9)) == 0.05, (
        "a moment already past is retried at once, but not in a hot loop"
    )
