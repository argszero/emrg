"""One conversation's model, and one conversation writing to another.

Two host requests on 2026-12-14, measured item by item because each item is a way
the mechanism can be wrong without looking wrong:

1. a session's model choice survives a reload, and going back to the global model
   is stored as the *absence* of a choice rather than as a name;
2. the choice resolves to the API id, the context window and the image flag of the
   entry it names — not just to the string the host typed;
3. a turn's requests carry its session's model, and the shared LLM config is not
   touched by that (two sessions run at once);
4. two concurrent turns each see their own model, and the scope is retracted when
   the turn ends, so a later call is back on the global model;
5. the daemon-wide switch still moves the daemon's model, and a session's choice
   survives it;
6. a delivered message runs a turn in the *target* session, with a line naming the
   sender, and its answer stays in that conversation;
7. a delivery to a busy session waits in that session's own queue;
8. an id neither the index nor the request can place is refused by name, not run
   in an invented directory;
9. the two tools report what happened, including the target's answer when the
   caller paid for the wait.

No daemon is started, stopped or restarted: the handlers and runners are called
directly, the LLM is a stub and `_broadcast` goes nowhere. Session directories live
under `tmp_path`, and the global session index is redirected by the suite's own
fixture.
"""

from __future__ import annotations

from datetime import datetime

import asyncio
import base64
import json
import tempfile
from pathlib import Path

from emrg.address import session_address
from emrg.config import LlmConfig
from emrg.protocol import TaskRequest
from emrg.server import daemon as daemon_mod
from emrg.server import inbox as inbox_store
from emrg.server import model_scope
from emrg.server.daemon import EmrgServer
from emrg.session import DELIVERED_MARKER, Session


def _run(coro):
    return asyncio.run(coro)


def _server(tmp_path, monkeypatch, models: list[dict] | None = None) -> EmrgServer:
    """A server whose planted-fire markers and agents log stay under `tmp_path`."""
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "fire-marker")
    monkeypatch.setattr(
        daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", tmp_path / "fire-round"
    )
    server = EmrgServer(LlmConfig(
        base_url="http://localhost",
        api_key="test",
        model="global-model",
        models=models or [],
    ))
    server._agents_log = Path(tempfile.mkdtemp()) / "agents.yml"
    return server


def _answer(server: EmrgServer, text: str, seen: list | None = None) -> None:
    """The turn answers `text`, and an optional list records each round's model."""

    async def fake_stream(messages, tools=None, exchange=None):
        if seen is not None:
            seen.append(model_scope.current())
        yield {
            "content": text, "tool_calls": None, "finish_reason": "stop",
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }

    async def fake_chat(messages, tools=None, exchange=None):
        return {"content": "", "tool_calls": None}

    server.llm.chat_stream = fake_stream
    server.llm.chat = fake_chat


def _signed_in(tmp_path: Path, monkeypatch) -> str:
    """A key file and a register row for `tmp_path`; answers the register row's aid.

    An address names the account, the machine, the agent and the session, so a test
    that addresses a session needs the first three to be real ones: the key file the
    daemon reads (`_mail_identity`), the register row that gives a directory its `aid`
    (`_agent_id_for_cwd`), and the session index the `sid` is located through.
    """
    from emrg.server import remote_config
    from emrg.server.agents import AgentRegistry
    from emrg.server.remote_config import AuthRecord

    auth = tmp_path / "auth.json"
    remote_config.write_auth(
        AuthRecord(token="tok", machine_id="m_1", login="me", user_id="u_1"), path=auth,
    )
    monkeypatch.setattr(remote_config, "auth_file", lambda: auth)
    row = AgentRegistry(daemon_mod.register_for_reading()).upsert("work", str(tmp_path))
    return str(row["aid"])


class _FakeWS:
    """Collects the frames a handler sends, in order."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send(self, data: str) -> None:
        self.frames.append(json.loads(data))

    @property
    def kinds(self) -> list[str]:
        return [f.get("type", "") for f in self.frames]


class _Choice:
    """Stands in for a session when only its stored model name matters."""

    def __init__(self, model: str | None) -> None:
        self.model = model


# ── 1. the choice is stored, and given back by removing it ─────────────────


def test_a_sessions_model_survives_a_reload_and_clears_by_absence(tmp_path):
    session = Session.create_with_id("s_model", tmp_path)
    session.set_model("big")

    assert Session.load("s_model", tmp_path).model == "big"
    meta = json.loads((session.dir_path / "meta.json").read_text(encoding="utf-8"))
    assert meta["model"] == "big", (
        "the choice must live in the session's own meta.json, or a restart loses it "
        f"and the conversation silently goes back to the global model: {meta}"
    )

    session.set_model("")

    assert Session.load("s_model", tmp_path).model is None
    meta = json.loads((session.dir_path / "meta.json").read_text(encoding="utf-8"))
    assert "model" not in meta, (
        "'follow the global model' must be stored as the absence of a key: a name "
        "written here would stop meaning the global model the moment that moves — "
        f"{meta}"
    )


# ── 2. the name resolves to the entry's facts ──────────────────────────────


def test_the_choice_carries_the_entrys_api_id_window_and_vision(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[{
        "name": "big", "model": "api-big", "context_window": 200000, "vision": True,
    }])

    choice = server._choice_for_session(_Choice("big"))

    assert choice.api_model == "api-big"
    assert choice.context_window == 200000
    assert choice.vision is True
    assert choice.inherits_global is False


def test_an_inheriting_session_answers_with_the_global_model(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[{"name": "big", "model": "api-big"}])

    choice = server._choice_for_session(_Choice(None))

    assert choice.api_model == "global-model"
    assert choice.inherits_global is True, (
        "a session that chose nothing and one that chose the global model's name are "
        "different states; the flag is what tells them apart once the global moves"
    )


# ── 3. a turn's requests carry the session's model ─────────────────────────


def test_a_turn_sends_its_sessions_model_and_leaves_the_global_one_alone(
    tmp_path, monkeypatch,
):
    server = _server(tmp_path, monkeypatch, models=[{
        "name": "big", "model": "api-big", "context_window": 200000,
    }])
    seen: list = []
    _answer(server, "ok", seen)
    session = server._get_or_create_session("s_turn", tmp_path)
    session.set_model("big")
    req = TaskRequest(
        id="t1", session_id="s_turn", cwd=str(tmp_path), prompt="hi", timestamp="",
    )

    _run(server._run_tool_loop_locked(req, None, session, asyncio.Event(), allow_tools=True))

    assert seen and seen[0] is not None, (
        "the turn ran on no model scope at all, so the request went to the global "
        "model while the session had chosen another"
    )
    assert seen[0].api_model == "api-big"
    assert server.llm.config.model == "global-model", (
        "the session's choice must not be written onto the shared LLM config: two "
        f"sessions run at once, and that write is one overwriting the other — {server.llm.config.model}"
    )
    assert model_scope.current() is None, (
        "the scope outlived its turn, so the next call made outside any turn (a "
        "title, a summary) would be sent to the previous session's model"
    )


def test_two_concurrent_turns_each_see_their_own_model(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[
        {"name": "big", "model": "api-big", "context_window": 200000},
        {"name": "small", "model": "api-small", "context_window": 32000},
    ])
    seen: list = []
    _answer(server, "ok", seen)
    big = server._get_or_create_session("s_big", tmp_path)
    big.set_model("big")
    small = server._get_or_create_session("s_small", tmp_path)
    small.set_model("small")

    async def _both():
        await asyncio.gather(
            server._run_tool_loop_locked(
                TaskRequest(id="a", session_id="s_big", cwd=str(tmp_path),
                            prompt="one", timestamp=""),
                None, big, asyncio.Event(), allow_tools=True,
            ),
            server._run_tool_loop_locked(
                TaskRequest(id="b", session_id="s_small", cwd=str(tmp_path),
                            prompt="two", timestamp=""),
                None, small, asyncio.Event(), allow_tools=True,
            ),
        )

    _run(_both())

    answered = sorted(choice.api_model for choice in seen if choice is not None)
    assert answered == ["api-big", "api-small"], (
        "both turns read one model, so the choice is shared state rather than "
        f"carried beside each turn: {answered}"
    )


# ── 4. the two switch scopes ───────────────────────────────────────────────


def test_the_daemon_switch_moves_the_daemon_and_not_a_sessions_choice(
    tmp_path, monkeypatch,
):
    server = _server(tmp_path, monkeypatch, models=[
        {"name": "big", "model": "api-big", "context_window": 200000},
        {"name": "small", "model": "api-small", "context_window": 32000},
    ])
    session = server._get_or_create_session("s_keep", tmp_path)
    session.set_model("big")
    ws = _FakeWS()

    _run(server._handle_set_model("small", ws))

    assert server.llm.config.model == "api-small"
    assert ws.frames[0]["type"] == "model_set"
    assert ws.frames[0]["session_id"] == "", (
        "the daemon-wide switch names no session; a client reads that empty field "
        "as 'this is not one conversation's model'"
    )
    assert Session.load("s_keep", tmp_path).model == "big"
    assert server._choice_for_session(session).api_model == "api-big"


def test_a_session_switch_names_its_own_frame_and_persists(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[{
        "name": "big", "model": "api-big", "context_window": 200000, "vision": True,
    }])
    ws = _FakeWS()

    _run(server._handle_set_model("big", ws, "s_switch", str(tmp_path)))

    frame = ws.frames[0]
    assert frame["type"] == "session_model_set", (
        "a session's switch must not answer with `model_set`: both clients resolve a "
        f"pending /model on that name — {frame}"
    )
    assert frame["session_id"] == "s_switch"
    assert frame["api_model"] == "api-big"
    assert frame["inherits_global"] is False
    assert Session.load("s_switch", tmp_path).model == "big"
    assert server.llm.config.model == "global-model", (
        "a session's switch must leave the daemon's model where it was"
    )


def test_an_empty_name_hands_the_session_back_to_the_global_model(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[{"name": "big", "model": "api-big"}])
    ws = _FakeWS()
    _run(server._handle_set_model("big", ws, "s_back", str(tmp_path)))

    _run(server._handle_set_model("", ws, "s_back", str(tmp_path)))

    frame = ws.frames[-1]
    assert frame["inherits_global"] is True
    assert frame["model"] == ""
    assert frame["api_model"] == "global-model"
    assert Session.load("s_back", tmp_path).model is None


def test_the_resume_snapshot_carries_the_sessions_model(tmp_path, monkeypatch):
    """A client opening the conversation must learn its model, not wait to be told.

    ``session_model_set`` is a broadcast and a broadcast is never replayed, so this
    snapshot is the only frame a client that opens the session *later* — another
    GUI, or this one after a restart — can learn the choice from. The GUI half of
    the host's 2026-12-14 request reads it here.
    """
    server = _server(tmp_path, monkeypatch, models=[{"name": "big", "model": "api-big"}])
    session = Session.create_with_id("s_resume_model", tmp_path)
    session.append_message({"type": "message", "role": "user", "content": "hi"})
    session.set_model("big")
    ws = _FakeWS()

    _run(server._handle_resume_session(session.session_id, tmp_path, ws))

    frames = [f for f in ws.frames if f.get("type") == "resume_result"]
    assert frames, ws.kinds
    assert frames[-1]["meta"]["model"] == "big"


def test_the_resume_snapshot_of_an_inheriting_session_says_none(tmp_path, monkeypatch):
    """Following the global model is a fact, and it is not the global model's name.

    Substituting the name would make the two states read the same until the global
    model moved — which is the difference ``inherits_global`` exists to carry.
    """
    server = _server(tmp_path, monkeypatch)
    session = Session.create_with_id("s_resume_inherit", tmp_path)
    session.append_message({"type": "message", "role": "user", "content": "hi"})
    ws = _FakeWS()

    _run(server._handle_resume_session(session.session_id, tmp_path, ws))

    frames = [f for f in ws.frames if f.get("type") == "resume_result"]
    assert frames[-1]["meta"]["model"] is None


# ── 5. delivery into another session ───────────────────────────────────────


def _decoded(address: str) -> str:
    """The payload an address carries, read here without the code under test."""
    body = address[: -len("@emrg")]
    padded = body + "=" * (-len(body) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def test_a_delivered_message_runs_in_the_target_session(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    _answer(server, "the target answered")
    aid = _signed_in(tmp_path, monkeypatch)
    # The sender is named by its address, and an address is located through the
    # index — so the source session has a row there.
    Session.create_with_id("s_source", tmp_path)

    async def _deliver():
        # `_deliver_offer` starts the target's turn with `create_task`, so it needs
        # the loop it will run on — in production that is the daemon's own.
        started = server._deliver_offer(
            "s_target", "what is the status?", source="s_source", cwd=str(tmp_path),
        )
        assert "error" not in started, started
        await started["task"]
        return started

    started = _run(_deliver())

    records = started["session"]._read_history()
    user = [r for r in records if r.get("type") == "message" and r.get("role") == "user"]
    assert user, f"the delivered message was never recorded in the target session: {records}"
    assert "what is the status?" in user[-1]["content"]
    sender = session_address("u_1", "m_1", aid, "s_source")
    head, _, body = user[-1]["content"].partition("\n\n")
    lines = head.splitlines()
    assert lines[0] == (
        f"{DELIVERED_MARKER} — a different conversation, which cannot see this one"
    ), (
        "the target's model must be told this is another conversation's message, or "
        f"it answers a stranger as if it were its own host: {user[-1]['content']}"
    )
    assert lines[1] == f"sender : {_decoded(sender)}", head
    assert lines[2].startswith("sent : 20") and ", now 20" in lines[2], head
    assert lines[3] == "body:", head
    assert body == "what is the status?", body
    assert server._last_assistant_text(started["session"]) == "the target answered"


def test_a_delivery_to_an_unknown_session_is_refused_by_name(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    ws = _FakeWS()

    _run(server._handle_deliver(
        {"session_id": "s_nowhere", "prompt": "hello"}, ws,
    ))

    assert ws.frames and ws.frames[0]["type"] == "delivered"
    assert "s_nowhere" in ws.frames[0]["error"]
    assert not (tmp_path / ".emrg" / "sessions" / "s_nowhere").exists(), (
        "a refused delivery must not create the directory it could not place"
    )


def test_a_delivery_to_a_busy_session_queues_in_that_sessions_queue(
    tmp_path, monkeypatch,
):
    server = _server(tmp_path, monkeypatch)
    _answer(server, "ok")
    server._session_busy["s_busy"] = True

    started = server._deliver_offer("s_busy", "wait your turn", cwd=str(tmp_path))

    assert started["queued"] is True
    assert started["task"] is None
    assert started["position"] == 1
    rows = inbox_store.read_rows(inbox_store.inbox_path(started["session"]._dir))
    assert len(rows) == 1 and "wait your turn" in rows[0]["prompt"], rows
    assert rows[0]["touched"] is True, (
        "a busy session's letter must be marked, or the turn holding the session "
        "never reads it at its next round boundary"
    )


def test_the_waiting_caller_receives_the_targets_answer(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    _answer(server, "all done here")
    ws = _FakeWS()

    _run(server._handle_deliver(
        {"session_id": "s_ask", "prompt": "are you done?", "cwd": str(tmp_path),
         "from_session_id": "s_src", "wait_s": 30},
        ws,
    ))

    assert ws.kinds == ["delivered", "deliver_result"], ws.kinds
    assert ws.frames[0]["queued"] is False
    assert ws.frames[0]["from_session_id"] == "s_src"
    assert "all done here" in ws.frames[1]["text"]


def test_a_message_with_no_sender_claims_none(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)

    assert server._delivered_prompt("hi", "") == "hi", (
        "a message with no sender must arrive unlabelled; a marker saying 'from an "
        "unknown session' is a claim with no evidence behind it"
    )
    marked = server._delivered_prompt("hi", "s_src")
    head, _, body = marked.partition("\n\n")
    lines = head.splitlines()
    assert lines[0] == (
        f"{DELIVERED_MARKER} — a different conversation, which cannot see this one"
    ), marked
    assert lines[1] == "sender : s_src", marked
    assert lines[2].startswith("sent : "), marked
    assert lines[3] == "body:", marked
    assert body == "hi", marked


def test_a_delivered_message_dates_its_slot_and_its_arrival(tmp_path, monkeypatch):
    """The line names the moment it was meant to be sent and the moment it arrived.

    Both are written at delivery and stay put: a scheduled message delivered late reads
    as late because the two times differ, and no other word is needed.
    """
    sent = datetime(2026, 12, 25, 20, 0)
    arrived = datetime(2026, 12, 26, 9, 5)

    marked = EmrgServer._delivered_prompt("报告好了", "s_src", sent=sent, now=arrived)

    assert marked == (
        f"{DELIVERED_MARKER} — a different conversation, which cannot see this one\n"
        "sender : s_src\n"
        "sent : 2026-12-25 20:00, now 2026-12-26 09:05\n"
        "body:\n\n报告好了"
    ), marked


# ── 6. the two tools ───────────────────────────────────────────────────────


def test_the_message_tool_returns_the_targets_answer(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    _answer(server, "the answer you paid for")
    aid = _signed_in(tmp_path, monkeypatch)
    # The tool names an address and no directory, so the target has to be findable the
    # way production finds one: through the session index. Creating the session
    # writes that row (`Session._save_meta_with_title` → `upsert_session_index`),
    # and the suite redirects the index into the test's own directory.
    target = server._get_or_create_session("s_tool", tmp_path)
    inbox_store.append_row(inbox_store.inbox_path(target._dir), {
        "request_id": "letter-1", "prompt": "please answer", "touched": False,
    })

    outcome = _run(server._run_touch_session_tool(
        address=session_address("u_1", "m_1", aid, "s_tool"), wait_s=30,
        this_session_id="s_caller", this_cwd=str(tmp_path),
    ))

    assert "error" not in outcome, outcome
    assert "the answer you paid for" in outcome["text"]
    assert "letter-1" in outcome["text"], (
        f"the answer does not say which letter started the turn: {outcome['text']!r}"
    )


def test_the_model_tool_changes_one_conversation_and_says_so(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, models=[{
        "name": "big", "model": "api-big", "context_window": 200000, "vision": True,
    }])

    outcome = _run(server._run_session_model_tool(
        this_session_id="s_here", this_cwd=str(tmp_path), model="big",
    ))

    assert "error" not in outcome, outcome
    assert "api-big" in outcome["text"]
    assert Session.load("s_here", tmp_path).model == "big"
    assert server.llm.config.model == "global-model"

    back = _run(server._run_session_model_tool(
        this_session_id="s_here", this_cwd=str(tmp_path), model="",
    ))
    assert "global model" in back["text"]
    assert Session.load("s_here", tmp_path).model is None


def test_the_model_tool_refuses_when_it_cannot_tell_which_conversation(
    tmp_path, monkeypatch,
):
    server = _server(tmp_path, monkeypatch)

    outcome = _run(server._run_session_model_tool(model="big"))

    assert "error" in outcome
    assert "session" in outcome["error"]


# ── 7. the listing a sender (or an ssh hop) needs ──────────────────────────


def test_the_cli_lists_the_sessions_the_delivery_resolves_through(
    tmp_path, monkeypatch, capsys,
):
    from emrg import __main__ as cli

    session = Session.create_with_id("s_listed", tmp_path)
    index = {"s_listed": str(session.dir_path)}
    monkeypatch.setattr(
        "emrg.sessions_index.sessions_index_path", lambda: tmp_path / "sessions_index.json"
    )
    monkeypatch.setattr("emrg.sessions_index._load", lambda _path=None: dict(index))

    code = cli._list_sessions_for_sending()

    printed = capsys.readouterr().out
    assert code == 0
    assert "s_listed" in printed
    assert "emrg send --session" in printed


def test_the_cli_parses_a_send_with_its_wait():
    from emrg.__main__ import _build_parser

    parsed = _build_parser().parse_args(
        ["send", "--session", "s_1", "--wait", "15", "hello", "there"]
    )

    assert parsed.command == "send"
    assert parsed.session == "s_1"
    assert parsed.wait == 15
    assert parsed.message == ["hello", "there"]
