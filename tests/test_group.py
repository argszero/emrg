"""The group core: the roster this machine holds, the board on the owner, and the fan-out.

A group is a roster row the configuration service pushes on the link, and a board — a
directory of files on the machine that made the group. Three things are checked here and
nowhere else:

* **the board** — a key is a relative path inside it, an item is UTF-8 text under the cap,
  and a write replaces what was there because nothing compares a version;
* **the gardener** — the owner machine gives each of its own groups one session on the
  board, files its own wake-up once, and takes that wake-up away when the group is paused
  or has left the roster; another machine's group is not this machine's work;
* **the fan-out** — a letter to a group address is copied to every member but its sender,
  a mention is woken (whether or not it is a member), and a host message that mentions
  nobody wakes the gardener because a person speaking into a group is not waiting to be
  asked.

No daemon is started, stopped or restarted: the servers here are `EmrgServer` objects whose
LLM is a stub, whose key file, register, board root and scheduled-message file all live
under `tmp_path`, and whose relay link is a two-method stub.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from emrg.address import group_address, host_address, session_address
from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import remote_config, scheduled_messages
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.tools.group_tool import GroupItemTool, GroupTool
from emrg.tools.mail_tool import SendMessageTool, TouchSessionTool

UID = "52026"
MID = "m_1"
GID = "g_270102_1330_aaaaaaaa"
GADDR = group_address(UID, GID)
GARDENER = session_address(UID, MID, "a_g", f"gardener-{GID}")
MEMBER_A = {"machine_id": "m_a", "aid": "a_a", "sid": "s_a"}
MEMBER_B = {"machine_id": MID, "aid": "a_b", "sid": "s_b"}
MEMBER_A_ADDRESS = session_address(UID, "m_a", "a_a", "s_a")
MEMBER_B_ADDRESS = session_address(UID, MID, "a_b", "s_b")


class _Link:
    """The relay link as far as the group core reads it: a roster, and two senders."""

    def __init__(self, groups: list[dict] | None = None) -> None:
        self.groups: list[dict] = list(groups or [])
        self.machines: list[dict] = []
        self.mail_frames: list[dict] = []
        self.results: list[dict] = []
        self.answer: dict | None = None

    async def send_mail(self, frame: dict) -> dict | None:
        self.mail_frames.append(frame)
        return self.answer

    async def send_mail_result(self, frame: dict) -> None:
        self.results.append(frame)


def _group_row(**over) -> dict:
    row = {
        "user_id": UID,
        "group_id": GID,
        "name": "一军",
        "owner_machine": MID,
        "gardener": "",
        "paused_at": None,
        "deleted_at": None,
        "rev": 3,
        "members": [dict(MEMBER_A), dict(MEMBER_B)],
    }
    row.update(over)
    return row


def _server(tmp_path: Path, monkeypatch, groups: list[dict] | None = None):
    """A server whose board root, register and scheduled messages are all under `tmp_path`."""
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(
        scheduled_messages, "records_path",
        lambda: tmp_path / "scheduled-messages.jsonl",
    )
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._agents_log = tmp_path / "agents.yml"
    server._mail_identity = lambda: (UID, MID, "")  # type: ignore[method-assign]
    server._agent_id_for_cwd = lambda cwd: "a_b"  # type: ignore[method-assign]
    link = _Link([_group_row()] if groups is None else groups)
    server._relay = link  # type: ignore[assignment]
    return server, link


def _recorder(server: EmrgServer):
    """Stub the two senders a fan-out uses, and record who got a letter and who was woken."""
    letters: list[tuple[str, str, str]] = []
    touches: list[str] = []

    async def mail_send(recipient_text, prompt, *, sender, sent=None):
        letters.append((recipient_text, prompt, sender))
        return {"request_id": "r", "session_id": "s"}

    async def mail_touch(recipient_text, *, sender, wait_s=0):
        touches.append(recipient_text)
        return {"text": "woke it"}

    server._mail_send = mail_send  # type: ignore[method-assign]
    server._mail_touch = mail_touch  # type: ignore[method-assign]
    return letters, touches


# ── the board's keys ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key",
    ["", "   ", "..", "../escape.md", "notes/../../x.md", "/etc/passwd", "C:\\x.md", "a" * 129],
)
def test_a_board_key_must_be_a_relative_path_inside_the_board(tmp_path, monkeypatch, key):
    server, _ = _server(tmp_path, monkeypatch)

    out = server._group_item_path(GID, key)

    assert "error" in out, f"{key!r} was accepted as a board key: {out}"


def test_a_board_key_names_a_path_under_the_board(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)

    out = server._group_item_path(GID, " notes/a.md ")

    assert "error" not in out, out
    assert out["key"] == "notes/a.md"
    assert out["path"] == tmp_path / "groups" / GID / "notes" / "a.md"


# ── one item on the board ─────────────────────────────────────────────────


def test_a_put_then_a_get_round_trips_and_the_next_put_replaces_it(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)

    first = server._group_item_at(GID, "put", "notes/a.md", "第一版")
    assert "error" not in first, first
    assert "nothing here checks a version" in first["text"]
    assert server._group_item_at(GID, "get", "notes/a.md", None)["text"] == "第一版"

    second = server._group_item_at(GID, "put", "notes/a.md", "第二版")
    assert "error" not in second, second
    assert server._group_item_at(GID, "get", "notes/a.md", None)["text"] == "第二版"


def test_an_item_over_the_cap_is_refused(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    over = "x" * (server._GROUP_ITEM_MAX_BYTES + 1)

    out = server._group_item_at(GID, "put", "big.md", over)

    assert "error" in out, out
    assert str(server._GROUP_ITEM_MAX_BYTES) in out["error"]
    assert not (server._group_board_dir(GID) / "big.md").exists()


def test_a_non_regular_subject_is_refused_rather_than_read(tmp_path, monkeypatch):
    """A directory where the key points is not a board item; the file kind is asked first."""
    server, _ = _server(tmp_path, monkeypatch)
    (server._group_board_dir(GID) / "folder").mkdir(parents=True)

    out = server._group_item_at(GID, "get", "folder", None)

    assert "error" in out, out
    assert "nothing" not in out


def test_a_deleted_item_is_gone_and_a_get_says_there_is_none(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    server._group_item_at(GID, "put", "a.md", "x")

    deleted = server._group_item_at(GID, "delete", "a.md", None)
    gone = server._group_item_at(GID, "get", "a.md", None)

    assert "error" not in deleted, deleted
    assert "Deleted" in deleted["text"]
    assert "no item" in gone["error"]


def test_list_names_the_items_that_are_on_the_board(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    server._group_item_at(GID, "put", "notes/a.md", "hello")

    out = server._group_item_at(GID, "list", "", None)

    assert "error" not in out, out
    assert "notes/a.md" in out["text"]
    assert "5 bytes" in out["text"]


def test_an_unknown_action_is_refused_by_name(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)

    out = server._group_item_at(GID, "frobnicate", "a.md", "x")

    assert "unknown action" in out["error"]


# ── 一个群自己的对话：owner 机器板上的 messages.jsonl（宿主 2027-01-02） ──


def test_an_append_keeps_what_the_item_already_said(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)

    first = server._group_item_at(GID, "append", "messages.jsonl", '{"text": "一"}')
    server._group_item_at(GID, "append", "messages.jsonl", '{"text": "二"}')

    assert "Appended" in first["text"], first
    whole = server._group_item_at(GID, "get", "messages.jsonl", None)["text"]
    assert [line for line in whole.splitlines() if line] == ['{"text": "一"}', '{"text": "二"}']


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
def test_appending_to_a_board_name_that_is_not_a_regular_file_is_refused(tmp_path, monkeypatch):
    """一个 FIFO 当 messages.jsonl：追加也不打开它（打开就永不返回，整个 daemon 卡住）。"""
    server, _ = _server(tmp_path, monkeypatch)
    board = server._group_board_dir(GID)
    board.mkdir(parents=True, exist_ok=True)
    os.mkfifo(board / "messages.jsonl")

    out = server._group_item_at(GID, "append", "messages.jsonl", '{"text": "一"}')

    assert "error" in out, out
    assert "FIFO" in out["error"], out["error"]


def test_an_append_past_the_cap_drops_the_oldest_lines_instead_of_breaking_the_item(
    tmp_path, monkeypatch,
):
    """超限的条目 get 拒收 ⇒ 追加者丢最旧的行，不造出一个自己写、自己读不了的文件。"""
    server, _ = _server(tmp_path, monkeypatch)
    cap = server._GROUP_ITEM_MAX_BYTES
    line = "值" * 1300  # 一条像样的消息那么长，远小于上限
    rounds = cap // len(line.encode("utf-8")) + 5

    for _ in range(rounds):
        out = server._group_item_at(GID, "append", "chat.jsonl", line)

    assert "error" not in out, out
    assert "Dropped" in out["text"], out["text"]
    path = server._group_board_dir(GID) / "chat.jsonl"
    assert path.stat().st_size <= cap
    assert "error" not in server._group_item_at(GID, "get", "chat.jsonl", None)


def test_an_append_line_over_the_cap_is_refused_by_name(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    over = "x" * (server._GROUP_ITEM_MAX_BYTES + 1)

    out = server._group_item_at(GID, "append", "big.jsonl", over)

    assert "error" in out, out
    assert str(server._GROUP_ITEM_MAX_BYTES) in out["error"]
    assert not (server._group_board_dir(GID) / "big.jsonl").exists()


def test_the_groups_own_history_never_grows_past_the_cap(tmp_path, monkeypatch):
    """群自己的写者（_group_history_append 的本地分支）走的是同一个上限。"""
    server, _ = _server(tmp_path, monkeypatch)
    _recorder(server)

    for i in range(60):
        asyncio.run(server._group_history_append(GID, _group_row(), {
            "at": f"2027-01-03T00:00:{i:02d}",
            "from": host_address(UID),
            "text": "值班表" * 2000,
            "mention": [],
        }))

    path = server._group_board_dir(GID) / "messages.jsonl"
    assert path.stat().st_size <= server._GROUP_ITEM_MAX_BYTES
    assert "error" not in server._group_item_at(GID, "get", "messages.jsonl", None)
    rows = server._group_history_local(GID)
    assert rows, "群自己的对话还读得出来"
    assert rows[-1]["at"] == "2027-01-03T00:00:59"


def test_a_group_letter_is_written_onto_the_boards_history(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    _recorder(server)

    asyncio.run(server._mail_group_send(GADDR, "今晚谁值班", sender=host_address(UID)))

    rows = server._group_history_local(GID)
    assert [row["text"] for row in rows] == ["今晚谁值班"]
    assert rows[0]["from"] == host_address(UID)
    assert rows[0]["at"], "每一行都带着说话的时刻"


def test_the_history_line_carries_who_was_named(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    _recorder(server)

    asyncio.run(server._mail_group_send(
        GADDR, "看这个", sender=MEMBER_B_ADDRESS, mention=[MEMBER_A_ADDRESS],
    ))

    rows = server._group_history_local(GID)
    assert rows[0]["mention"] == [MEMBER_A_ADDRESS]


def test_a_board_line_that_is_not_a_message_is_dropped_not_the_whole_history():
    rows = EmrgServer._group_history_parse(
        '{"text": "one"}\nnot json\n{"no_text": 1}\n\n{"text": "two"}\n'
    )
    assert [row["text"] for row in rows] == ["one", "two"]


# ── the gardener on the machine that made the group ───────────────────────


def _stub_roster_work(server: EmrgServer):
    """Record what the roster frame asks for instead of building sessions and schedules."""
    ensured: list[str] = []
    cancelled: list[str] = []
    broadcasts: list[int] = []

    async def ensure(group_id, row):
        ensured.append(group_id)

    async def broadcast():
        broadcasts.append(1)

    server._group_ensure_gardener = ensure  # type: ignore[method-assign]
    server._group_cancel_gardener_schedule = cancelled.append  # type: ignore[method-assign]
    server._broadcast_groups = broadcast  # type: ignore[method-assign]
    return ensured, cancelled, broadcasts


def test_a_group_of_mine_gets_a_gardener(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row()])
    ensured, cancelled, broadcasts = _stub_roster_work(server)

    asyncio.run(server._on_groups())

    assert ensured == [GID]
    assert cancelled == []
    assert set(server._group_own) == {GID}
    assert broadcasts == [1], "the roster was not handed to the clients connected here"


def test_another_machines_group_is_not_this_machines_work(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row(owner_machine="m_other")])
    ensured, cancelled, _ = _stub_roster_work(server)

    asyncio.run(server._on_groups())

    assert ensured == []
    assert server._group_own == {}


def test_a_paused_group_loses_the_gardeners_wake_up(tmp_path, monkeypatch):
    server, _ = _server(
        tmp_path, monkeypatch,
        groups=[_group_row(paused_at="2027-01-02T13:00:00+08:00")],
    )
    _, cancelled, _ = _stub_roster_work(server)

    asyncio.run(server._on_groups())

    assert cancelled == [GID]


def test_a_group_that_left_the_roster_loses_the_gardeners_wake_up(tmp_path, monkeypatch):
    server, link = _server(tmp_path, monkeypatch, groups=[_group_row()])
    _, cancelled, _ = _stub_roster_work(server)

    asyncio.run(server._on_groups())
    link.groups = []
    asyncio.run(server._on_groups())

    assert cancelled == [GID], "a group that vanished from the roster kept its wake-up"


def test_the_gardener_files_its_own_wake_up_once_and_pause_takes_it_away(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    sid = server._group_gardener_session_id(GID)
    session = server._get_or_create_session(sid, tmp_path / "board")
    assert sid == f"gardener-{GID}", "the gardener's session id is derived, never stored"

    server._group_schedule_gardener(GID, session)
    first = scheduled_messages.records_for(sid)
    assert len(first) == 1
    assert first[0]["schedule_id"] == f"sched_{GID}_gardener"
    assert f"group {GID}" in first[0]["message"]
    assert first[0]["rules"] == [{"cron": server._GARDENER_CRON}]

    server._group_schedule_gardener(GID, session)
    assert len(scheduled_messages.records_for(sid)) == 1, "a second call filed a second wake-up"

    server._group_cancel_gardener_schedule(GID)
    assert scheduled_messages.records_for(sid) == []


def test_the_gardener_wake_up_is_cancelled_by_its_own_group_id_only(tmp_path, monkeypatch):
    """The cancel path derives the session id from the group, so it survives a restart."""
    server, _ = _server(tmp_path, monkeypatch)
    other = "g_270102_1400_bbbbbbbb"
    sid = server._group_gardener_session_id(GID)
    session = server._get_or_create_session(sid, tmp_path / "board")
    server._group_schedule_gardener(GID, session)

    server._group_cancel_gardener_schedule(other)

    assert len(scheduled_messages.records_for(sid)) == 1


def test_making_the_gardener_lays_down_the_board_the_register_row_and_the_session(
    tmp_path, monkeypatch,
):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row()])
    patched: list[tuple[str, dict]] = []

    def patch_group(group_id, edit):
        patched.append((group_id, edit))
        return {"ok": True, "group": _group_row(**edit)}

    monkeypatch.setattr(remote_config, "command_patch_group", patch_group)

    asyncio.run(server._group_ensure_gardener(GID, _group_row()))

    board = server._group_board_dir(GID)
    assert board.is_dir(), "the board directory is what the gardener's session runs in"
    assert (tmp_path / "agents.yml").exists(), "no register row means no address to reach it"
    sid = server._group_gardener_session_id(GID)
    assert len(scheduled_messages.records_for(sid)) == 1
    # The address is read off the register row the board directory just got (`a_b` is the
    # aid this test's register stub answers), so it names the session that may be reached.
    assert patched == [(GID, {"gardener": session_address(UID, MID, "a_b", sid)})], (
        f"the address was not reported back to the roster: {patched}"
    )


def test_a_group_that_already_has_a_gardener_is_left_alone(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    patched: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        remote_config, "command_patch_group",
        lambda gid, edit: patched.append((gid, edit)) or {"ok": True, "group": _group_row()},
    )

    asyncio.run(server._group_ensure_gardener(GID, _group_row(gardener=GARDENER)))

    assert not server._group_board_dir(GID).exists()
    assert patched == []


# ── a letter to a group address ───────────────────────────────────────────


def test_a_group_letter_is_copied_to_every_member_but_its_sender(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    letters, touches = _recorder(server)

    out = asyncio.run(server._mail_group_send(
        GADDR, "今晚谁值班", sender=MEMBER_B_ADDRESS,
    ))

    assert "error" not in out, out
    assert [who for who, _, _ in letters] == [MEMBER_A_ADDRESS]
    assert touches == [], "a letter wakes nobody"
    assert "Nothing was woken" in out["text"]


def test_a_mention_is_lettered_once_and_woken_once(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    letters, touches = _recorder(server)
    stranger = session_address(UID, "m_z", "a_z", "s_z")

    out = asyncio.run(server._mail_group_send(
        GADDR, "看这个", sender=MEMBER_B_ADDRESS,
        mention=[MEMBER_A_ADDRESS, stranger, MEMBER_A_ADDRESS],
    ))

    assert "error" not in out, out
    recipients = [who for who, _, _ in letters]
    assert recipients.count(MEMBER_A_ADDRESS) == 1, f"one address was written to twice: {recipients}"
    assert stranger in recipients, "a mention that is not a member still gets the words"
    assert touches == [MEMBER_A_ADDRESS, stranger]


def test_a_host_message_that_mentions_nobody_wakes_the_gardener(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row(gardener=GARDENER)])
    letters, touches = _recorder(server)

    out = asyncio.run(server._mail_group_send(GADDR, "把计划写下来", sender=host_address(UID)))

    assert "error" not in out, out
    recipients = [who for who, _, _ in letters]
    assert recipients.count(GARDENER) == 1
    assert touches == [GARDENER]
    assert "the gardener" in out["text"]


def test_a_member_letter_that_mentions_nobody_wakes_nobody(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row(gardener=GARDENER)])
    letters, touches = _recorder(server)

    asyncio.run(server._mail_group_send(GADDR, "报一下进度", sender=MEMBER_B_ADDRESS))

    recipients = [who for who, _, _ in letters]
    assert GARDENER not in recipients, "a member's letter is not the host speaking"
    assert touches == []


def test_a_group_this_account_does_not_have_is_refused_by_name(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[])
    letters, _ = _recorder(server)

    out = asyncio.run(server._mail_group_send(GADDR, "hi", sender=MEMBER_B_ADDRESS))

    assert "no group" in out["error"]
    assert letters == []


def test_an_address_that_names_no_group_is_refused_by_name(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    _recorder(server)

    out = asyncio.run(server._mail_group_send(MEMBER_A_ADDRESS, "hi", sender=MEMBER_B_ADDRESS))

    assert "does not name a group" in out["error"]


def test_touch_on_a_group_address_lands_on_the_gardener(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row(gardener=GARDENER)])
    _, touches = _recorder(server)

    out = asyncio.run(server._mail_group_touch(GADDR, sender=host_address(UID)))

    assert "error" not in out, out
    assert touches == [GARDENER]


def test_a_group_with_no_gardener_yet_says_so_rather_than_waking_nobody(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[_group_row(gardener="")])
    _, touches = _recorder(server)

    out = asyncio.run(server._mail_group_touch(GADDR, sender=host_address(UID)))

    assert "no gardener yet" in out["error"]
    assert touches == []


# ── a board item asked for from another machine ───────────────────────────


def test_a_remote_item_request_is_answered_with_the_same_request_id(tmp_path, monkeypatch):
    server, link = _server(tmp_path, monkeypatch)
    server._group_item_at = lambda gid, action, key, body: {"text": "hello"}  # type: ignore[method-assign]

    asyncio.run(server._handle_group_item_frame({
        "request_id": "r-9", "group_id": GID, "action": "get", "key": "a.md",
    }))

    assert link.results == [{
        "type": "group_item_result",
        "request_id": "r-9",
        "ok": True,
        "error": "",
        "answer": "hello",
    }]


def test_a_machine_that_does_not_hold_the_board_refuses_the_request(tmp_path, monkeypatch):
    server, link = _server(tmp_path, monkeypatch, groups=[_group_row(owner_machine="m_other")])

    asyncio.run(server._handle_group_item_frame({
        "request_id": "r-10", "group_id": GID, "action": "get", "key": "a.md",
    }))

    assert link.results[0]["ok"] is False
    assert "is on m_other, not on this machine" in link.results[0]["error"]


def test_a_request_for_a_group_this_machine_does_not_have_is_refused(tmp_path, monkeypatch):
    server, link = _server(tmp_path, monkeypatch, groups=[])

    asyncio.run(server._handle_group_item_frame({
        "request_id": "r-11", "group_id": GID, "action": "get", "key": "a.md",
    }))

    assert link.results[0]["ok"] is False
    assert "no group" in link.results[0]["error"]


# ── the two tools' runners ────────────────────────────────────────────────


def test_the_group_tool_reads_the_roster_this_machine_holds(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)

    listed = asyncio.run(server._run_group_tool(action="list"))
    shown = asyncio.run(server._run_group_tool(action="show", group_id=GID))

    assert "error" not in listed, listed
    assert GID in listed["text"]
    assert "2 member(s)" in listed["text"]
    assert "error" not in shown, shown
    assert f"group_id : {GID}" in shown["text"]
    assert f"owner_machine : {MID}" in shown["text"]
    assert MEMBER_A_ADDRESS in shown["text"]


def test_a_group_write_goes_through_the_configuration_service(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    calls: list[tuple] = []

    monkeypatch.setattr(
        remote_config, "command_create_group",
        lambda name, members: calls.append(("create", name, members)) or {
            "ok": True, "group": _group_row(group_id="g_new", name=name),
        },
    )
    monkeypatch.setattr(
        remote_config, "command_patch_group",
        lambda gid, edit: calls.append(("patch", gid, edit)) or {"ok": True, "group": _group_row()},
    )
    monkeypatch.setattr(
        remote_config, "command_delete_group",
        lambda gid: calls.append(("delete", gid)) or {
            "ok": True, "group": _group_row(deleted_at="2027-01-02T13:00:00+08:00"),
        },
    )

    created = asyncio.run(server._run_group_tool(
        action="create", name="新组", members=[MEMBER_A_ADDRESS],
    ))
    updated = asyncio.run(server._run_group_tool(
        action="update", group_id=GID, name="改名", paused=True,
    ))
    deleted = asyncio.run(server._run_group_tool(action="delete", group_id=GID))

    assert calls == [
        ("create", "新组", [MEMBER_A_ADDRESS]),
        ("patch", GID, {"name": "改名", "paused": True}),
        ("delete", GID),
    ]
    assert "error" not in created and "error" not in updated and "error" not in deleted


def test_an_update_with_nothing_to_change_is_refused_before_the_service(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    called: list[tuple] = []
    monkeypatch.setattr(
        remote_config, "command_patch_group",
        lambda gid, edit: called.append((gid, edit)) or {"ok": True, "group": _group_row()},
    )

    out = asyncio.run(server._run_group_tool(action="update", group_id=GID))

    assert "nothing to change" in out["error"]
    assert called == []


def test_a_service_refusal_comes_back_with_the_reason_it_gave(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(
        remote_config, "command_create_group",
        lambda name, members: {"ok": False, "detail": "that member address is not yours"},
    )

    out = asyncio.run(server._run_group_tool(action="create", name="x"))

    assert "that member address is not yours" in out["error"]


def test_a_read_only_session_reads_the_board_and_writes_none_of_it(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch)
    server._session_sandbox_mode = lambda sid: "read-only"  # type: ignore[method-assign]

    refused = asyncio.run(server._run_group_item_tool(
        action="put", group_id=GID, key="a.md", body="x", this_session_id="s_1",
    ))
    allowed = asyncio.run(server._run_group_item_tool(
        action="list", group_id=GID, this_session_id="s_1",
    ))

    assert "read-only" in refused["error"]
    assert "error" not in allowed, allowed
    assert not (server._group_board_dir(GID) / "a.md").exists()


def test_a_board_item_for_a_group_that_is_gone_is_refused_by_name(tmp_path, monkeypatch):
    server, _ = _server(tmp_path, monkeypatch, groups=[])

    out = asyncio.run(server._run_group_item_tool(
        action="list", group_id=GID, this_session_id="s_1",
    ))

    assert "no group" in out["error"]


def test_the_item_tool_asks_the_machine_that_holds_the_board(tmp_path, monkeypatch):
    server, link = _server(tmp_path, monkeypatch, groups=[_group_row(owner_machine="m_other")])
    link.answer = {"ok": True, "error": "", "answer": "the item's text"}

    out = asyncio.run(server._run_group_item_tool(
        action="get", group_id=GID, key="a.md", this_session_id="s_1",
    ))

    assert "error" not in out, out
    assert out["text"] == "the item's text"
    frame = link.mail_frames[0]
    assert frame["type"] == "group_item"
    assert frame["to_machine"] == "m_other"
    assert (frame["group_id"], frame["action"], frame["key"]) == (GID, "get", "a.md")
    assert frame["request_id"], "a request with no id can never be answered"


def test_a_machine_that_does_not_answer_says_so_rather_than_inventing_an_answer(
    tmp_path, monkeypatch,
):
    server, link = _server(tmp_path, monkeypatch, groups=[_group_row(owner_machine="m_other")])
    link.answer = None

    out = asyncio.run(server._run_group_item_tool(
        action="get", group_id=GID, key="a.md", this_session_id="s_1",
    ))

    assert "did not answer" in out["error"]


# ── the tools themselves ──────────────────────────────────────────────────


def _tool_definitions() -> dict:
    return {
        tool.definition().name: tool.definition()
        for tool in (GroupTool(lambda **kwargs: None), GroupItemTool(lambda **kwargs: None))
    }


def test_the_two_tools_name_themselves_and_their_actions():
    definitions = _tool_definitions()

    assert set(definitions) == {"group", "group_item"}
    assert definitions["group"].parameters["required"] == ["action"]
    assert definitions["group_item"].parameters["required"] == ["action", "group_id"]
    assert definitions["group"].parameters["properties"]["action"]["enum"] == [
        "create", "list", "show", "update", "delete",
    ]
    assert definitions["group_item"].parameters["properties"]["action"]["enum"] == [
        "list", "get", "put", "delete",
    ]


@pytest.mark.parametrize("action", ["show", "update", "delete"])
def test_the_group_tool_refuses_an_action_that_needs_a_group_id_without_one(action):
    runner, calls = _runner({"text": "never"})
    tool = GroupTool(runner)

    result = asyncio.run(tool.execute({"action": action}))

    assert result.error is True
    assert "group_id" in result.content
    assert calls == [], "a roster change with no group was handed to the runner"


def test_the_group_tool_hands_the_runner_what_it_was_given():
    runner, calls = _runner({"text": "shown"})
    tool = GroupTool(runner)

    result = asyncio.run(tool.execute({
        "action": " update ",
        "group_id": f" {GID} ",
        "name": " 改名 ",
        "add": [f" {MEMBER_A_ADDRESS} "],
        "paused": True,
        "intent": "rename it",
        "_this_session_id": "s_1",
        "_this_cwd": "/tmp/work",
    }))

    assert result.error is False
    assert result.content == "shown"
    assert calls[0]["action"] == "update"
    assert calls[0]["group_id"] == GID
    assert calls[0]["name"] == "改名"
    assert calls[0]["add"] == [MEMBER_A_ADDRESS]
    assert calls[0]["paused"] is True
    assert calls[0]["intent"] == "rename it"
    assert calls[0]["this_session_id"] == "s_1"


@pytest.mark.parametrize("spelling, value", [("false", False), ("true", True)])
def test_a_quoted_paused_is_read_as_the_value_it_names(spelling, value):
    """A model that quotes a boolean means the boolean: `"false"` is False, not truthy."""
    runner, calls = _runner({"text": "shown"})
    tool = GroupTool(runner)

    result = asyncio.run(tool.execute({
        "action": "update", "group_id": GID, "paused": spelling,
    }))

    assert result.error is False, result.content
    assert calls[0]["paused"] is value


def test_a_paused_outside_the_domain_is_refused_before_the_runner():
    runner, calls = _runner({"text": "never"})
    tool = GroupTool(runner)

    result = asyncio.run(tool.execute({
        "action": "update", "group_id": GID, "paused": "maybe",
    }))

    assert result.error is True
    assert "paused" in result.content
    assert calls == [], "an update was handed a paused value it had to guess at"


def test_an_absent_paused_asks_for_no_change():
    """Absent is not False: an update that never named paused must not unpause."""
    runner, calls = _runner({"text": "shown"})
    tool = GroupTool(runner)

    asyncio.run(tool.execute({"action": "update", "group_id": GID, "name": "改名"}))

    assert calls[0]["paused"] is None


def test_the_item_tool_refuses_a_put_with_no_body_before_the_runner():
    runner, calls = _runner({"text": "never"})
    tool = GroupItemTool(runner)

    result = asyncio.run(tool.execute({"action": "put", "group_id": GID, "key": "a.md"}))

    assert result.error is True
    assert "body" in result.content
    assert calls == []


def test_a_runners_error_becomes_a_tool_error_naming_its_own_tool():
    runner, _ = _runner({"error": "no item 'a.md' on the board"})
    tool = GroupItemTool(runner)

    result = asyncio.run(tool.execute({"action": "get", "group_id": GID, "key": "a.md"}))

    assert result.error is True
    assert result.content.startswith("group_item: ")
    assert "no item" in result.content


def _runner(outcome: dict):
    calls: list[dict] = []

    async def run(**kwargs):
        calls.append(kwargs)
        return outcome

    return run, calls


@pytest.mark.parametrize("tool_cls", [GroupTool, GroupItemTool])
def test_a_tool_with_no_runner_says_so(tool_cls):
    tool = tool_cls(None)

    result = asyncio.run(tool.execute({"action": "list", "group_id": GID}))

    assert result.error is True
    assert "runner" in result.content


def test_the_mailbox_tools_spell_out_the_group_address_grammar():
    definitions = {
        tool.definition().name: tool.definition()
        for tool in (SendMessageTool(lambda **kwargs: None), TouchSessionTool(lambda **kwargs: None))
    }

    for name, definition in definitions.items():
        given = definition.description + " " + " ".join(
            str(value.get("description", ""))
            for value in definition.parameters["properties"].values()
        )
        assert "group:<user_id>/<group_id>@emrg" in given, (
            f"{name} never tells the model what a group address looks like: {given!r}"
        )


class _Writer:
    """The client end `_process_message` answers: every frame `_send` wrote, parsed."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send(self, data) -> None:
        self.frames.append(json.loads(data))


def test_group_create_answers_the_new_group_and_waits_for_the_roster(
    tmp_path, monkeypatch,
):
    """建群走 GUI 的那条命令（宿主 2027-01-02「怎么新建 group?」）。

    服务端建出来，名册推给本账号的每台机器 —— 这一帧到的时刻与回执的时刻之间有一个缝，
    所以命令等它落到本机名册上才作答：客户端拿到 group_id 的那一刻，重读的名册里已经有
    这一行了。组是别人的机器建的，这台机器因此不建园丁（owner_machine 不是本机）。
    """
    server, link = _server(tmp_path, monkeypatch, groups=[])
    new_id = "g_270102_1500_bbbbbbbb"
    created = _group_row(
        group_id=new_id, name="值班群", members=[], gardener="", owner_machine="m_other",
    )
    calls: list[tuple[str, list[str]]] = []

    def create_group(name, members):
        calls.append((name, list(members)))
        return {"ok": True, "group": created}

    monkeypatch.setattr(remote_config, "command_create_group", create_group)
    writer = _Writer()

    async def drive():
        async def push():
            # The service's roster frame, arriving after the write it reports.
            while not calls:
                await asyncio.sleep(0.01)
            link.groups = [created]
            await server._on_groups()

        pushing = asyncio.create_task(push())
        await server._process_message(
            {"type": "group_create", "name": "值班群", "members": []}, writer,  # type: ignore[arg-type]
        )
        await pushing

    asyncio.run(drive())

    assert calls == [("值班群", [])]
    answered = [f for f in writer.frames if f.get("type") == "group_created"]
    assert answered, f"the command answered nothing: {writer.frames}"
    assert answered[-1]["group_id"] == new_id
    assert "error" not in answered[-1], answered[-1]
    assert answered[-1]["group"]["name"] == "值班群"
    assert server._group_row(new_id) is not None, (
        "the answer named a group the roster this machine holds does not have"
    )


def test_a_refused_create_answers_the_reason_it_was_refused(tmp_path, monkeypatch):
    """The service's refusal is the answer: no group_id, and the reason it gave."""
    server, _link = _server(tmp_path, monkeypatch, groups=[])
    monkeypatch.setattr(
        remote_config, "command_create_group",
        lambda name, members: {"error": "bad_request", "detail": "members must be addresses"},
    )
    writer = _Writer()

    asyncio.run(server._process_message(
        {"type": "group_create", "name": "", "members": ["nonsense"]}, writer,  # type: ignore[arg-type]
    ))

    answered = [f for f in writer.frames if f.get("type") == "group_created"]
    assert answered, writer.frames
    assert "group_id" not in answered[-1]
    assert "members must be addresses" in answered[-1]["error"]


def test_group_candidates_hands_the_address_of_every_session_it_can_pick(
    tmp_path, monkeypatch,
):
    """可选的成员名单（宿主 2027-01-02「成员应该支持选择才对」）。

    成员是一个会话，所以可选的是一组会话：本机注册表里的、以及别的机器报上来的那份清
    单。四段齐的才给地址 —— 缺一段的地址不是「挑一个」该交出去的东西。
    """
    server, link = _server(tmp_path, monkeypatch, groups=[])
    aid = str(AgentRegistry(server._agents_log).upsert("emrg", str(tmp_path))["aid"])
    monkeypatch.setattr(
        daemon_mod.Session, "list_sessions",
        staticmethod(lambda path: [
            {"session_id": "s_local", "title": "值班表", "updated_at": "2027-01-02T14:00:00"},
            {"session_id": "s_no_aid", "title": "另一台", "updated_at": "2027-01-01T09:00:00"},
        ]),
    )
    link.machines = [
        {
            "machine_id": MID,
            "listing": {"sessions": [{"session_id": "s_own", "aid": aid, "title": "自己"}]},
        },
        {
            "machine_id": "m_other",
            "listing": {"sessions": [
                {"session_id": "s_remote", "aid": "a_other", "agent": "work",
                 "title": "远端那个", "updated_at": "2027-01-02T13:00:00"},
                {"session_id": "s_hole", "aid": "", "title": "没有 aid"},
            ]},
        },
    ]
    writer = _Writer()

    asyncio.run(server._process_message({"type": "group_candidates"}, writer))  # type: ignore[arg-type]

    answered = [f for f in writer.frames if f.get("type") == "group_candidates"]
    assert answered, writer.frames
    picks = answered[-1]["candidates"]
    by_sid = {row["session_id"]: row for row in picks}
    assert by_sid["s_local"]["address"] == session_address(UID, MID, aid, "s_local")
    assert by_sid["s_local"]["remote"] is False
    assert by_sid["s_remote"]["address"] == session_address(UID, "m_other", "a_other", "s_remote")
    assert by_sid["s_remote"]["remote"] is True
    assert "s_hole" not in by_sid, "an address with a hole in it was offered as a member"
    assert "s_own" not in by_sid, (
        "a group's own machine is read from disk; a report about itself is not a second source"
    )
