"""The session mailbox, driven through the daemon: send, touch, recall.

Four facts, each read off the inbox file and the target's history rather than off a mock:

* `send_message` writes one untouched row — the letter is in the target's inbox and
  nobody was woken;
* `touch_session` marks the rows and, for an idle session, starts a turn that carries
  the letter into the target's history;
* `touch_session` on a busy session only marks: the letter waits for the round boundary
  of the turn that holds the session;
* `recall_message` takes back an unread letter, and a delivered one cannot be recalled.

The delivered prompt opens with a block naming its sender and its two times
(``收到新消息 — a different conversation, which cannot see this one`` / ``sender : {…}``
/ ``sent : <slot>, now <arrival>`` / ``body:``): the target's model would otherwise read
a stranger's text as its own host's words, and the two times are what make a late
delivery read as late rather than as fresh. The ``sender`` line carries the sender's
payload base64-decoded and unmodified.

No daemon is started, stopped or restarted: the runners are called directly, the LLM is
a stub, and the key file, the agent register and the session index live under `tmp_path`.
"""

from __future__ import annotations

import asyncio
import base64
import re
from pathlib import Path

from emrg.address import host_address, session_address

from emrg.session import DELIVERED_MARKER
from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import inbox as inbox_store
from emrg.server import remote_config
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.server.remote_config import AuthRecord
from emrg.session import Session, session_dir

USER = "u_account"
MID = "m_machine"
CALLER = "s_caller"
TARGET = "s_target"


def _decoded(address: str) -> str:
    """The payload an address carries, read here without the code under test."""
    body = address[: -len("@emrg")]
    padded = body + "=" * (-len(body) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")

#: The address line, matched rather than spelled: the two times come off the clock.
MARKER = re.compile(
    r"^" + re.escape(DELIVERED_MARKER)
    + r" — a different conversation, which cannot see this one\n"
    r"sender : (?P<sender>.+)\n"
    r"sent : \d{4}-\d{2}-\d{2} \d{2}:\d{2}, now \d{4}-\d{2}-\d{2} \d{2}:\d{2}\n"
    r"body:$"
)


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

    Answers `(server, caller_address, target_address)`. The key file is written here and
    `remote_config.auth_file` points at it, so the daemon's own `_mail_identity` reads a
    real record; the register row is written through `register_for_reading()` (the
    suite's redirected path), which is where `_agent_id_for_cwd` reads.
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


def _send(server: EmrgServer, target: str, tmp_path, message: str = "hello"):
    return asyncio.run(server._run_send_message_tool(
        address=target, message=message, this_session_id=CALLER,
        this_cwd=str(tmp_path),
    ))


def _touch(server: EmrgServer, target: str, tmp_path, wait_s: int = 0):
    return asyncio.run(server._run_touch_session_tool(
        address=target, wait_s=wait_s, this_session_id=CALLER, this_cwd=str(tmp_path),
    ))


def _recall(server: EmrgServer, target: str, request_id: str, tmp_path):
    return asyncio.run(server._run_recall_message_tool(
        address=target, request_id=request_id, this_session_id=CALLER,
        this_cwd=str(tmp_path),
    ))


def _history(tmp_path: Path) -> list[dict]:
    return Session.load(TARGET, tmp_path)._read_history()


# ── send_message: one untouched letter ─────────────────────────────────────


def test_send_message_writes_one_untouched_row_and_wakes_nobody(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    outcome = _send(server, target, tmp_path, message="hello there")

    assert "error" not in outcome, outcome
    rows = _rows(tmp_path)
    assert len(rows) == 1, f"one letter must be one row: {rows}"
    row = rows[0]
    assert row["touched"] is False, "send_message woke the target; it must not"
    assert row["sender"] == caller
    assert row["recipient"] == target
    assert row["request_id"] and row["request_id"] in outcome["text"], (
        f"the answer must carry the request_id the recall takes: {outcome}"
    )
    assert not server._session_turn_task.get(TARGET), "a turn was started by a send"
    assert not server._session_busy.get(TARGET)
    assert _history(tmp_path) == [], "the letter reached the history before any wake"


def test_the_stored_prompt_carries_the_senders_address_line(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    _send(server, target, tmp_path, message="hello there")

    prompt = _rows(tmp_path)[0]["prompt"]
    head, _, body = prompt.partition("\n\n")
    assert body == "hello there", f"the letter's own text changed: {prompt!r}"
    match = MARKER.match(head)
    assert match is not None, (
        "the target's model would read a stranger's text as its own host's words: "
        f"{prompt!r}"
    )
    assert match.group("sender") == _decoded(caller), (
        f"the line must name the sender's four fields as the address holds them, and "
        f"{match.group('sender')} is not that: {prompt!r}"
    )


def test_the_answer_prints_the_decoded_address_and_takes_it_back(tmp_path, monkeypatch):
    """The answer spells the target's payload in full, and that text addresses the
    session again — a reader can hand the line back without encoding anything."""
    server, _caller, target = _rig(tmp_path, monkeypatch)

    outcome = _send(server, target, tmp_path, message="hello there")

    assert f"Sent to {_decoded(target)}." in outcome["text"], outcome["text"]
    assert target not in outcome["text"], (
        f"the answer still prints the base64 address: {outcome['text']!r}"
    )
    again = _send(server, _decoded(target), tmp_path, message="second")
    assert "error" not in again, (
        f"the text the answer prints is not an address again: {again}"
    )
    assert len(_rows(tmp_path)) == 2


def test_the_hosts_own_address_prints_its_payload_too():
    """The host's address carries one key; the line names that key, not a summary."""
    marked = EmrgServer._delivered_prompt("hi", host_address(USER))

    assert f'sender : {{"user_id":"{USER}"}}' in marked, (
        f"the host's own address must print the payload it carries: {marked!r}"
    )


def test_a_second_send_is_a_second_row(tmp_path, monkeypatch):
    """Two letters are two rows; neither replaces the other."""
    server, caller, target = _rig(tmp_path, monkeypatch)

    first = _send(server, target, tmp_path, message="one")
    second = _send(server, target, tmp_path, message="two")

    rows = _rows(tmp_path)
    assert [row["request_id"] for row in rows] == [
        first["text"].split("request_id: ", 1)[1].split(" ", 1)[0],
        second["text"].split("request_id: ", 1)[1].split(" ", 1)[0],
    ]


# ── touch_session: mark, then wake when idle ───────────────────────────────


def test_touch_session_marks_and_starts_a_turn_when_the_target_is_idle(
    tmp_path, monkeypatch,
):
    server, caller, target = _rig(tmp_path, monkeypatch, answer="the answer you paid for")
    _send(server, target, tmp_path, message="please answer")
    letter = _rows(tmp_path)[0]

    woke = _touch(server, target, tmp_path, wait_s=30)

    assert "error" not in woke, woke
    assert letter["request_id"] in woke["text"], (
        f"the answer does not say which letter started the turn: {woke['text']!r}"
    )
    assert "the answer you paid for" in woke["text"], (
        f"the caller paid for a wait and did not get the target's answer: {woke['text']!r}"
    )
    assert _rows(tmp_path) == [], "a delivered letter stayed in the inbox"

    user = [r for r in _history(tmp_path) if r.get("role") == "user"]
    assert user, f"the letter never reached the target's history: {_history(tmp_path)}"
    assert user[-1]["request_id"] == letter["request_id"]
    head = user[-1]["content"].split("\n\n", 1)[0]
    match = MARKER.match(head)
    assert match is not None and match.group("sender") == _decoded(caller), (
        "the delivered prompt does not name its sender: "
        f"{user[-1]['content']!r}"
    )
    assert "please answer" in user[-1]["content"]


def test_touch_session_on_a_busy_session_only_marks_the_letters(tmp_path, monkeypatch):
    """A busy session is not woken into a second turn; the letter waits, marked."""
    server, caller, target = _rig(tmp_path, monkeypatch)
    _send(server, target, tmp_path)
    server._session_busy[TARGET] = True

    woke = _touch(server, target, tmp_path)

    assert "error" not in woke, woke
    assert "mid-turn" in woke["text"], (
        f"the answer does not say the session was busy: {woke['text']!r}"
    )
    rows = _rows(tmp_path)
    assert len(rows) == 1 and rows[0]["touched"] is True, (
        f"the letter was not marked to be read at the round boundary: {rows}"
    )
    assert not server._session_turn_task.get(TARGET), (
        "a second turn was started on a session that was mid-turn"
    )
    server._session_busy[TARGET] = False


def test_touch_session_with_an_empty_inbox_does_nothing_and_says_so(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)

    woke = _touch(server, target, tmp_path)

    assert "error" not in woke, woke
    assert "nothing unread" in woke["text"], woke["text"]
    assert not server._session_turn_task.get(TARGET)
    assert _history(tmp_path) == []


# ── recall_message: unread comes back, delivered does not ──────────────────


def test_recall_message_removes_an_unread_letter(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    _send(server, target, tmp_path, message="never mind")
    request_id = _rows(tmp_path)[0]["request_id"]

    recalled = _recall(server, target, request_id, tmp_path)

    assert "error" not in recalled, recalled
    assert "Recalled" in recalled["text"] and request_id in recalled["text"]
    assert _rows(tmp_path) == [], "the recalled letter is still in the inbox"
    assert _history(tmp_path) == [], "the recalled letter reached the history"


def test_recall_message_refuses_a_letter_that_was_already_delivered(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    _send(server, target, tmp_path, message="read me")
    request_id = _rows(tmp_path)[0]["request_id"]
    woke = _touch(server, target, tmp_path, wait_s=30)
    assert "error" not in woke, woke

    recalled = _recall(server, target, request_id, tmp_path)

    assert "error" not in recalled, recalled
    assert "cannot be recalled" in recalled["text"], (
        f"a delivered letter must be refused by name: {recalled['text']!r}"
    )
    user = [r for r in _history(tmp_path) if r.get("role") == "user"]
    assert user and user[-1]["request_id"] == request_id, (
        "the delivered letter left the target's history"
    )


def test_a_letter_from_another_sender_cannot_be_recalled(tmp_path, monkeypatch):
    server, caller, target = _rig(tmp_path, monkeypatch)
    inbox_store.append_row(_inbox(tmp_path), {
        "request_id": "someone-elses-1",
        "prompt": "not yours to take back",
        "sender": "another-session-address",
        "recipient": target,
        "touched": False,
    })

    recalled = _recall(server, target, "someone-elses-1", tmp_path)

    assert "only the sender" in recalled.get("error", ""), recalled
    assert [row["request_id"] for row in _rows(tmp_path)] == ["someone-elses-1"]
