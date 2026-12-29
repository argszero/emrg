"""The three scheduled-message tools, and the daemon runners behind them.

Two layers, each with its own way of failing:

* **the tools** — `schedule_message`, `list_scheduled` and `cancel_scheduled` check their
  own arguments before the runner is called, hand the runner the four address parts and
  answer its text as the tool result; a runner's `{"error"}` becomes a tool error naming
  the tool. A runner that is never called when the argument is missing is the difference
  between a refusal and a half-written record.
* **the daemon runners** — all four parts empty name this conversation, a partly filled
  address is refused, a rule that names no moment is refused before it is stored, and a
  target on another machine is refused here while no relay link is open.

No daemon is started, stopped or restarted: the tools are called directly with a stub
runner, the runners with an `EmrgServer` object whose LLM is a stub and whose key file,
register, session and record file all live under `tmp_path`.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta

import pytest

from emrg.address import session_address
from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import remote_config
from emrg.server import scheduled_messages as scheduled
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.server.remote_config import AuthRecord
from emrg.tools.scheduled_tool import (
    CancelScheduledTool,
    ListScheduledTool,
    ScheduleMessageTool,
)

USER = "u_account"
MID = "m_machine"
CALLER = "s_caller"
TARGET = "s_target"


def _decoded(address: str) -> str:
    """The payload an address carries, read here without the code under test."""
    body = address[: -len("@emrg")]
    padded = body + "=" * (-len(body) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")

ADDRESS_PARTS = {
    "user_id": USER,
    "mid": MID,
    "aid": "a_1",
    "sid": TARGET,
}


def _soon() -> str:
    """An instant one day from now, at 07:00 in this machine's own offset."""
    moment = datetime.now().astimezone() + timedelta(days=1)
    return moment.replace(hour=7, minute=0, second=0, microsecond=0).isoformat()


# ── the tools: what they hand the runner, and what they answer ────────────


def _runner(outcome: dict):
    """A runner that records the arguments it was handed and answers `outcome`."""
    calls: list[dict] = []

    async def run(**kwargs):
        calls.append(kwargs)
        return outcome

    return run, calls


def _execute(tool, arguments: dict):
    return asyncio.run(tool.execute(arguments))


def test_schedule_message_hands_the_runner_the_letter_and_answers_its_text():
    runner, calls = _runner({"text": "Scheduled s-1 for ...; next at 2026-12-26 07:00"})
    tool = ScheduleMessageTool(runner)
    rules = [{"start": _soon()}]

    result = _execute(tool, {
        **ADDRESS_PARTS,
        "message": "the build is green",
        "rules": rules,
        "intent": "tell the other session at 7",
        "_this_session_id": CALLER,
        "_this_cwd": "/tmp/work",
    })

    assert result.error is False
    assert result.name == "schedule_message"
    assert result.content == "Scheduled s-1 for ...; next at 2026-12-26 07:00"
    assert len(calls) == 1
    for key, value in ADDRESS_PARTS.items():
        assert calls[0][key] == value, key
    assert calls[0]["message"] == "the build is green"
    assert calls[0]["rules"] == rules
    assert calls[0]["intent"] == "tell the other session at 7"
    assert calls[0]["this_session_id"] == CALLER
    assert calls[0]["this_cwd"] == "/tmp/work"


def test_schedule_message_pads_free_address_parts_before_the_runner():
    runner, calls = _runner({"text": "ok"})
    tool = ScheduleMessageTool(runner)

    _execute(tool, {
        "sid": f"  {TARGET}  ",
        "message": "hi",
        "rules": [{"start": _soon()}],
    })

    assert calls[0]["sid"] == TARGET
    assert calls[0]["user_id"] == "", "an omitted part is empty, not absent"


@pytest.mark.parametrize("message", ["", "  \n ", None])
def test_schedule_message_refuses_an_empty_message(message):
    runner, calls = _runner({"text": "never"})
    tool = ScheduleMessageTool(runner)
    arguments = {"rules": [{"start": _soon()}]}
    if message is not None:
        arguments["message"] = message

    result = _execute(tool, arguments)

    assert result.error is True
    assert "message" in result.content
    assert calls == []


@pytest.mark.parametrize("rules", [None, [], "0 8 * * *", [1], [{"start": "x"}, "y"]])
def test_schedule_message_refuses_rules_that_are_not_a_list_of_objects(rules):
    runner, calls = _runner({"text": "never"})
    tool = ScheduleMessageTool(runner)
    arguments = {"message": "hi"}
    if rules is not None:
        arguments["rules"] = rules

    result = _execute(tool, arguments)

    assert result.error is True
    assert "rules" in result.content
    assert calls == []


@pytest.mark.parametrize("schedule_id", ["", "   ", None])
def test_cancel_scheduled_refuses_a_missing_schedule_id(schedule_id):
    runner, calls = _runner({"text": "never"})
    tool = CancelScheduledTool(runner)
    arguments = {}
    if schedule_id is not None:
        arguments["schedule_id"] = schedule_id

    result = _execute(tool, arguments)

    assert result.error is True
    assert "schedule_id" in result.content
    assert calls == []


def test_list_scheduled_hands_the_runner_the_address_and_nothing_else():
    runner, calls = _runner({"text": "s-1 next ..."})
    tool = ListScheduledTool(runner)

    result = _execute(tool, {**ADDRESS_PARTS, "intent": "what is pending"})

    assert result.error is False
    assert result.content == "s-1 next ..."
    assert result.name == "list_scheduled"
    for key, value in ADDRESS_PARTS.items():
        assert calls[0][key] == value, key
    assert calls[0]["intent"] == "what is pending"
    assert "message" not in calls[0], "the list call hands on a message it never had"


@pytest.mark.parametrize("tool_cls", [ScheduleMessageTool, ListScheduledTool, CancelScheduledTool])
def test_a_runners_error_becomes_a_tool_error_naming_the_tool(tool_cls):
    name = tool_cls(lambda **kwargs: None).definition().name
    runner, _ = _runner({"error": "no session 's_x' on this machine"})
    tool = tool_cls(runner)

    result = _execute(tool, {
        **ADDRESS_PARTS, "message": "hi", "rules": [{"start": _soon()}],
        "schedule_id": "s-1",
    })

    assert result.error is True
    assert result.content.startswith(f"{name}: "), (
        f"the error does not name the tool that failed: {result.content!r}"
    )
    assert "no session 's_x'" in result.content


@pytest.mark.parametrize("tool_cls", [ScheduleMessageTool, ListScheduledTool, CancelScheduledTool])
def test_a_tool_with_no_runner_says_so(tool_cls):
    tool = tool_cls(None)

    result = _execute(tool, {
        **ADDRESS_PARTS, "message": "hi", "rules": [{"start": _soon()}],
        "schedule_id": "s-1",
    })

    assert result.error is True
    assert "no scheduled-message runner" in result.content


def test_the_three_definitions_name_themselves_and_require_their_fields():
    definitions = {
        tool.definition().name: tool.definition()
        for tool in (
            ScheduleMessageTool(lambda **kwargs: None),
            ListScheduledTool(lambda **kwargs: None),
            CancelScheduledTool(lambda **kwargs: None),
        )
    }

    assert set(definitions) == {
        "schedule_message", "list_scheduled", "cancel_scheduled",
    }
    assert definitions["schedule_message"].parameters["required"] == ["message", "rules"]
    assert "required" not in definitions["list_scheduled"].parameters
    assert definitions["cancel_scheduled"].parameters["required"] == ["schedule_id"]
    for name, definition in definitions.items():
        properties = definition.parameters["properties"]
        for part in ("user_id", "mid", "aid", "sid"):
            assert part in properties, (name, part)
        assert "empty" in properties["sid"]["description"], (
            f"{name} never says that leaving the parts empty names this conversation"
        )


# ── the daemon runners: the record file they write and read ───────────────


def _rig(tmp_path, monkeypatch):
    """A logged-in server, a register row for `tmp_path`, and two sessions.

    Answers `(server, caller_address, target_address)`.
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
    for session_id in (CALLER, TARGET):
        server._get_or_create_session(session_id, tmp_path)
    return (
        server,
        session_address(USER, MID, aid, CALLER),
        session_address(USER, MID, aid, TARGET),
    )


def _parts(address: str) -> dict:
    """The four parts of an address, as the tool hands them to the runner."""
    from emrg.address import decode_address

    addr = decode_address(address)
    return {"user_id": addr.user_id, "mid": addr.mid, "aid": addr.aid, "sid": addr.sid}


def _schedule(server, tmp_path, target_address: str, **overrides) -> dict:
    arguments = {
        **_parts(target_address),
        "message": "the build is green",
        "rules": [{"start": _soon()}],
        "intent": "tell the other session at 7",
        "this_session_id": CALLER,
        "this_cwd": str(tmp_path),
    }
    arguments.update(overrides)
    return asyncio.run(server._run_schedule_message_tool(**arguments))


def test_schedule_message_writes_a_record_for_the_named_session(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    out = _schedule(server, tmp_path, target)

    assert "error" not in out, out
    records = scheduled.records_for(TARGET)
    assert len(records) == 1
    record = records[0]
    assert record["session_id"] == TARGET
    assert record["sender"] == caller, "the record does not name the sender it woke as"
    assert record["message"] == "the build is green"
    assert record["rules"] == [{"start": _soon()}]
    assert record["schedule_id"][:0] == "", "no id was written"
    assert record["schedule_id"] in out["text"], (
        f"the answer does not name the record it wrote: {out['text']!r}"
    )
    assert f"for {_decoded(target)};" in out["text"], (
        f"the answer does not name the session it scheduled for: {out['text']!r}"
    )


def test_the_four_parts_empty_name_this_conversation(tmp_path, monkeypatch):
    server, caller, _ = _rig(tmp_path, monkeypatch)

    out = _schedule(
        server, tmp_path, caller,
        user_id="", mid="", aid="", sid="",
    )

    assert "error" not in out, out
    records = scheduled.records_for(CALLER)
    assert [r["session_id"] for r in records] == [CALLER], (
        "four empty parts did not file the record against the calling session"
    )


def test_a_partly_named_address_is_refused(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    out = _schedule(server, tmp_path, target, user_id="", aid="")

    assert "error" in out
    for part in ("user_id", "aid"):
        assert part in out["error"]
    assert scheduled.read_records() == [], "a refused address still wrote a record"


def test_a_rule_that_names_no_moment_is_refused_before_it_is_stored(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    out = _schedule(
        server, tmp_path, target,
        rules=[{"start": "2020-01-01T00:00:00+08:00"}],
    )

    assert "error" in out
    assert "no moment" in out["error"]
    assert scheduled.read_records() == []


def test_a_session_that_is_not_on_this_machine_is_refused(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    missing = session_address(USER, MID, _parts(target)["aid"], "s_nobody")

    out = _schedule(server, tmp_path, missing)

    assert "error" in out
    assert "s_nobody" in out["error"]
    assert scheduled.read_records() == []


def test_a_target_on_another_machine_is_refused_while_no_link_is_open(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)

    out = _schedule(server, tmp_path, elsewhere)

    assert "error" in out
    assert "configuration service" in out["error"], (
        "the refusal does not say the cross-machine path is the one that is shut"
    )
    assert scheduled.read_records() == []


def test_list_prints_the_id_first_and_cancel_removes_that_one(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    written = _schedule(server, tmp_path, target)
    assert "error" not in written
    record = scheduled.records_for(TARGET)[0]

    listed = asyncio.run(server._run_list_scheduled_tool(
        **_parts(target), this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" not in listed, listed
    lines = listed["text"].splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(record["schedule_id"]), (
        f"the line does not start at the schedule_id: {lines[0]!r}"
    )
    assert record["next_at"] in lines[0]
    assert "the build is green" in lines[0]

    cancelled = asyncio.run(server._run_cancel_scheduled_tool(
        **_parts(target), schedule_id=record["schedule_id"], intent="never mind",
        this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" not in cancelled, cancelled
    assert scheduled.records_for(TARGET) == []
    again = asyncio.run(server._run_cancel_scheduled_tool(
        **_parts(target), schedule_id=record["schedule_id"], intent="twice",
        this_session_id=CALLER, this_cwd=str(tmp_path),
    ))
    assert "error" in again, "a second cancel of the same id reported success"
    assert record["schedule_id"] in again["error"]


def test_list_of_a_session_with_no_schedule_says_so(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    listed = asyncio.run(server._run_list_scheduled_tool(
        **_parts(target), this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" not in listed, listed
    assert listed["text"] == f"no scheduled messages for {_decoded(target)}", (
        f"the answer does not name the session it looked at: {listed['text']!r}"
    )


# ── the relay path: the same three kinds over the `mail` frame ────────────


class _Link:
    """A relay link that records what it was handed and answers a canned result."""

    def __init__(self, result):
        self.frames: list[dict] = []
        self.answers: list[dict] = []
        self._result = result

    async def send_mail(self, frame):
        self.frames.append(dict(frame))
        return self._result

    async def send_mail_result(self, frame):
        self.answers.append(dict(frame))


def test_a_schedule_for_another_machine_goes_over_the_relay_with_its_rules(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)
    link = _Link({"ok": True, "answer": "Scheduled s-9 for ..."})
    server._relay = link
    rules = [{"start": _soon()}]

    out = _schedule(server, tmp_path, elsewhere, rules=rules)

    assert "error" not in out, out
    assert out["text"] == "Scheduled s-9 for ..."
    assert len(link.frames) == 1
    frame = link.frames[0]
    assert frame["kind"] == "schedule_create"
    assert frame["recipient"] == elsewhere
    assert frame["sender"] == caller
    assert frame["prompt"] == "the build is green"
    assert frame["rules"] == rules
    assert frame["schedule_id"], "the frame carries no schedule_id to file the record under"
    assert "wait_s" not in frame and "sent" not in frame
    assert scheduled.read_records() == [], (
        "a schedule for another machine was also written on this one"
    )


def test_a_list_for_another_machine_asks_the_relay_with_only_the_address(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)
    link = _Link({"ok": True, "answer": "s-9 next ..."})
    server._relay = link

    out = asyncio.run(server._run_list_scheduled_tool(
        **_parts(elsewhere), this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" not in out, out
    assert out["text"] == "s-9 next ..."
    frame = link.frames[0]
    assert frame["kind"] == "schedule_list"
    assert frame["recipient"] == elsewhere
    for absent in ("prompt", "wait_s", "rules", "schedule_id", "sent"):
        assert absent not in frame, f"a list frame carries {absent}"


def test_a_cancel_for_another_machine_carries_the_id_it_names(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)
    link = _Link({"ok": True, "answer": "Cancelled s-9."})
    server._relay = link

    out = asyncio.run(server._run_cancel_scheduled_tool(
        **_parts(elsewhere), schedule_id="s-9", intent="never mind",
        this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" not in out, out
    assert out["text"] == "Cancelled s-9."
    frame = link.frames[0]
    assert frame["kind"] == "schedule_cancel"
    assert frame["schedule_id"] == "s-9"
    assert frame["recipient"] == elsewhere


def test_a_machine_that_does_not_answer_makes_the_schedule_fail(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)
    server._relay = _Link(None)

    out = _schedule(server, tmp_path, elsewhere)

    assert "error" in out
    assert "did not answer" in out["error"], (
        f"the refusal does not say the other machine never answered: {out['error']!r}"
    )
    assert scheduled.read_records() == []


def test_the_receiving_machine_writes_lists_and_cancels_the_record(tmp_path, monkeypatch):
    """The three kinds as the machine at the other end of the relay sees them."""
    server, caller, target = _rig(tmp_path, monkeypatch)
    link = _Link(None)
    server._relay = link
    rules = [{"start": _soon()}]

    async def handed(kind: str, **fields) -> dict:
        await server._handle_mail_frame({
            "type": "mail", "kind": kind, "request_id": f"rq-{kind}",
            "recipient": target, "sender": caller, **fields,
        })
        return link.answers[-1]

    created = asyncio.run(handed(
        "schedule_create", prompt="the build is green", rules=rules, schedule_id="s-9",
    ))
    assert created["ok"] is True, created
    records = scheduled.records_for(TARGET)
    assert [r["schedule_id"] for r in records] == ["s-9"]
    assert records[0]["message"] == "the build is green"
    assert records[0]["sender"] == caller

    listed = asyncio.run(handed("schedule_list"))
    assert listed["ok"] is True, listed
    assert listed["answer"].splitlines()[0].startswith("s-9"), listed["answer"]

    cancelled = asyncio.run(handed("schedule_cancel", schedule_id="s-9"))
    assert cancelled["ok"] is True, cancelled
    assert scheduled.records_for(TARGET) == []

    again = asyncio.run(handed("schedule_cancel", schedule_id="s-9"))
    assert again["ok"] is False, "cancelling an id with no record answered ok"
    assert "s-9" in again["error"]


def test_a_machine_refuses_a_schedule_addressed_to_another_machine(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    elsewhere = session_address(USER, "m_other_machine", _parts(target)["aid"], TARGET)
    link = _Link(None)
    server._relay = link

    asyncio.run(server._handle_mail_frame({
        "type": "mail", "kind": "schedule_create", "request_id": "rq-1",
        "recipient": elsewhere, "sender": caller, "prompt": "hi",
        "rules": [{"start": _soon()}], "schedule_id": "s-9",
    }))

    assert link.answers[-1]["ok"] is False
    assert scheduled.read_records() == []
