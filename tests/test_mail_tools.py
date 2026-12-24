"""The three mailbox tools, and the daemon runners that refuse what cannot be addressed.

Two layers, each with its own way of failing:

* **the tools** — `send_message`, `touch_session`, `recall_message` check their own
  arguments before the runner is called, hand the runner the letter and answer its text
  as the tool result; a runner's `{"error"}` becomes a tool error naming the tool. A
  runner that is never called when the argument is missing is the difference between a
  refusal and a half-sent letter.
* **the daemon runners** — a machine with no login has no address to send from, the
  host's own address has no inbox to receive into, and a `touch_session` that named no
  `wait_s` returns at once with the answer left in the target's own conversation.

No daemon is started, stopped or restarted: the tools are called directly with a stub
runner, the runners with an `EmrgServer` object whose LLM is a stub and whose key file,
register and session index live under `tmp_path`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from emrg.address import host_address, session_address
from emrg.config import LlmConfig
from emrg.server import daemon as daemon_mod
from emrg.server import inbox as inbox_store
from emrg.server import remote_config
from emrg.server.agents import AgentRegistry
from emrg.server.daemon import EmrgServer
from emrg.server.remote_config import AuthRecord
from emrg.tools.mail_tool import RecallMessageTool, SendMessageTool, TouchSessionTool

ADDRESS = session_address("u_1", "m_1", "a_1", "s_1")
CALLER = "s_caller"
TARGET = "s_target"


def _runner(outcome: dict):
    """A runner that records the arguments it was handed and answers `outcome`."""
    calls: list[dict] = []

    async def run(**kwargs):
        calls.append(kwargs)
        return outcome

    return run, calls


def _execute(tool, arguments: dict):
    return asyncio.run(tool.execute(arguments))


# ── the tools: what they hand the runner, and what they answer ────────────


def test_send_message_hands_the_runner_the_letter_and_answers_its_text():
    runner, calls = _runner({"text": "Sent to ... request_id: r-1"})
    tool = SendMessageTool(runner)

    result = _execute(tool, {
        "address": f"  {ADDRESS}  ",
        "message": "hello there",
        "intent": "ask about the build",
        "_this_session_id": CALLER,
        "_this_cwd": "/tmp/work",
    })

    assert result.error is False
    assert result.name == "send_message"
    assert result.content == "Sent to ... request_id: r-1"
    assert len(calls) == 1
    assert calls[0]["address"] == ADDRESS, "the address handed on carried the padding"
    assert calls[0]["message"] == "hello there"
    assert calls[0]["intent"] == "ask about the build"
    assert calls[0]["this_session_id"] == CALLER
    assert calls[0]["this_cwd"] == "/tmp/work"


@pytest.mark.parametrize("address", ["", "   ", None])
def test_send_message_refuses_a_missing_address_before_the_runner(address):
    runner, calls = _runner({"text": "never"})
    tool = SendMessageTool(runner)
    arguments = {"message": "hello"}
    if address is not None:
        arguments["address"] = address

    result = _execute(tool, arguments)

    assert result.error is True
    assert "address" in result.content
    assert calls == [], "a letter with no address was handed to the runner"


@pytest.mark.parametrize("message", ["", "  \n ", None])
def test_send_message_refuses_an_empty_message(message):
    runner, calls = _runner({"text": "never"})
    tool = SendMessageTool(runner)
    arguments = {"address": ADDRESS}
    if message is not None:
        arguments["message"] = message

    result = _execute(tool, arguments)

    assert result.error is True
    assert "message" in result.content
    assert calls == []


@pytest.mark.parametrize("tool_cls", [SendMessageTool, TouchSessionTool, RecallMessageTool])
def test_a_runners_error_becomes_a_tool_error_naming_the_tool(tool_cls):
    name = tool_cls(lambda **kwargs: None).definition().name
    runner, _ = _runner({"error": "no session 's_x' on this machine"})
    tool = tool_cls(runner)

    result = _execute(tool, {"address": ADDRESS, "message": "hi", "request_id": "r-1"})

    assert result.error is True
    assert result.content.startswith(f"{name}: "), (
        f"the error does not name the tool that failed: {result.content!r}"
    )
    assert "no session 's_x'" in result.content


@pytest.mark.parametrize("tool_cls", [SendMessageTool, TouchSessionTool, RecallMessageTool])
def test_a_tool_with_no_runner_says_so(tool_cls):
    tool = tool_cls(None)

    result = _execute(tool, {"address": ADDRESS, "message": "hi", "request_id": "r-1"})

    assert result.error is True
    assert "mailbox" in result.content


def test_touch_session_passes_the_default_wait_as_zero():
    runner, calls = _runner({"text": "woke it"})
    tool = TouchSessionTool(runner)

    result = _execute(tool, {"address": ADDRESS})

    assert result.error is False
    assert calls[0]["wait_s"] == 0
    assert calls[0]["address"] == ADDRESS


@pytest.mark.parametrize("wait_s", [30, 0])
def test_touch_session_passes_a_whole_number_of_seconds(wait_s):
    runner, calls = _runner({"text": "woke it"})
    tool = TouchSessionTool(runner)

    result = _execute(tool, {"address": ADDRESS, "wait_s": wait_s})

    assert result.error is False
    assert calls[0]["wait_s"] == wait_s


@pytest.mark.parametrize("wait_s", [-1, 2.5, "5", True, None])
def test_touch_session_refuses_a_wait_that_is_not_a_whole_number(wait_s):
    runner, calls = _runner({"text": "never"})
    tool = TouchSessionTool(runner)

    result = _execute(tool, {"address": ADDRESS, "wait_s": wait_s})

    assert result.error is True
    assert "wait_s" in result.content
    assert calls == []


def test_recall_message_refuses_a_missing_request_id():
    runner, calls = _runner({"text": "never"})
    tool = RecallMessageTool(runner)

    result = _execute(tool, {"address": ADDRESS, "request_id": "  "})

    assert result.error is True
    assert "request_id" in result.content
    assert calls == []


def test_recall_message_hands_on_the_request_id_it_was_given():
    runner, calls = _runner({"text": "Recalled r-1"})
    tool = RecallMessageTool(runner)

    result = _execute(tool, {"address": ADDRESS, "request_id": " r-1 "})

    assert result.error is False
    assert result.content == "Recalled r-1"
    assert calls[0]["request_id"] == "r-1"
    assert calls[0]["address"] == ADDRESS


def test_the_three_definitions_name_themselves_and_require_their_fields():
    definitions = {
        tool.definition().name: tool.definition()
        for tool in (
            SendMessageTool(lambda **kwargs: None),
            TouchSessionTool(lambda **kwargs: None),
            RecallMessageTool(lambda **kwargs: None),
        )
    }

    assert set(definitions) == {"send_message", "touch_session", "recall_message"}
    assert definitions["send_message"].parameters["required"] == ["address", "message"]
    assert definitions["touch_session"].parameters["required"] == ["address"]
    assert definitions["recall_message"].parameters["required"] == ["address", "request_id"]
    for name, definition in definitions.items():
        properties = definition.parameters["properties"]
        assert "address" in properties, name
        given = definition.description + " " + properties["address"]["description"]
        assert "@emrg" in given, (
            f"{name} never tells the model what an address looks like: {given!r}"
        )


# ── the daemon runners: what has no address cannot be addressed ───────────


def _server(tmp_path) -> EmrgServer:
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._agents_log = tmp_path / "agents.yml"
    return server


def test_a_machine_with_no_login_cannot_send_from_an_address(tmp_path):
    """With no key file there is no address to sign the letter with."""
    server = _server(tmp_path)

    outcome = asyncio.run(server._run_send_message_tool(
        address=ADDRESS, message="hi", this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" in outcome, outcome
    assert "not logged in" in outcome["error"]
    assert "send_message" in outcome["error"], (
        f"the refusal does not say which tool refused: {outcome['error']}"
    )


def test_a_machine_with_no_login_cannot_wake_or_recall_a_session(tmp_path):
    server = _server(tmp_path)

    woke = asyncio.run(server._run_touch_session_tool(
        address=ADDRESS, this_session_id=CALLER, this_cwd=str(tmp_path),
    ))
    recalled = asyncio.run(server._run_recall_message_tool(
        address=ADDRESS, request_id="r-1", this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "not logged in" in woke.get("error", "")
    assert "not logged in" in recalled.get("error", "")


def _signed_in(server: EmrgServer) -> None:
    """An identity and an agent id, without a key file or a register on disk."""
    server._mail_identity = lambda: ("u_1", "m_1", "")  # type: ignore[method-assign]
    server._agent_id_for_cwd = lambda cwd: "a_1"  # type: ignore[method-assign]


@pytest.mark.parametrize("address", [host_address("u_1")])
def test_the_hosts_own_address_is_refused_as_a_recipient(tmp_path, address):
    """The host has no inbox — a letter must name a session."""
    server = _server(tmp_path)
    _signed_in(server)

    outcome = asyncio.run(server._run_send_message_tool(
        address=address, message="hi", this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "error" in outcome, outcome
    assert "host's own" in outcome["error"]
    assert "inbox" in outcome["error"]


def test_the_hosts_own_address_cannot_be_woken_or_recalled_either(tmp_path):
    server = _server(tmp_path)
    _signed_in(server)
    address = host_address("u_1")

    woke = asyncio.run(server._run_touch_session_tool(
        address=address, this_session_id=CALLER, this_cwd=str(tmp_path),
    ))
    recalled = asyncio.run(server._run_recall_message_tool(
        address=address, request_id="r-1", this_session_id=CALLER, this_cwd=str(tmp_path),
    ))

    assert "host's own" in woke.get("error", "")
    assert "host's own" in recalled.get("error", "")


def test_a_string_that_is_not_an_address_is_refused_by_name(tmp_path):
    server = _server(tmp_path)
    _signed_in(server)

    outcome = asyncio.run(server._run_send_message_tool(
        address="not-an-address", message="hi", this_session_id=CALLER,
        this_cwd=str(tmp_path),
    ))

    assert "error" in outcome, outcome
    assert "@emrg" in outcome["error"], (
        f"the refusal must name the suffix an address carries: {outcome['error']}"
    )


def _ready_target(tmp_path: Path, monkeypatch) -> tuple[EmrgServer, str]:
    """A signed-in server whose register names `tmp_path`, and the target's address."""
    auth = tmp_path / "auth.json"
    remote_config.write_auth(
        AuthRecord(token="tok", machine_id="m_1", login="me", user_id="u_1"), path=auth,
    )
    monkeypatch.setattr(remote_config, "auth_file", lambda: auth)
    aid = str(
        AgentRegistry(daemon_mod.register_for_reading()).upsert("work", str(tmp_path))["aid"]
    )
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    session = server._get_or_create_session(TARGET, tmp_path)
    inbox_store.append_row(
        inbox_store.inbox_path(session._dir),
        {"request_id": "letter-1", "prompt": "wake up", "touched": False},
    )
    return server, session_address("u_1", "m_1", aid, TARGET)


def test_touch_session_without_a_wait_s_does_not_wait_for_the_answer(tmp_path, monkeypatch):
    """No `wait_s` means the wake is recorded and the call returns at once.

    The answer stays in the target's own conversation, which is the whole reason the
    wait is opt-in: a caller that pays nothing gets the acknowledgement, not the reply.
    """
    server, target = _ready_target(tmp_path, monkeypatch)

    async def slow_stream(messages, tools=None, exchange=None):
        yield {"content": "thinking", "tool_calls": None, "finish_reason": None,
               "usage": None}
        await asyncio.sleep(30)
        yield {"content": "the late answer", "tool_calls": None, "finish_reason": "stop",
               "usage": None}

    server.llm.chat_stream = slow_stream

    async def _touch_and_release():
        try:
            return await server._run_touch_session_tool(
                address=target, this_session_id=CALLER, this_cwd=str(tmp_path),
            )
        finally:
            task = server._session_turn_task.get(TARGET)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    outcome = asyncio.run(_touch_and_release())

    assert "error" not in outcome, outcome
    assert "Woke the session" in outcome["text"]
    assert "Its answer stays in that conversation" in outcome["text"]
    assert "the late answer" not in outcome["text"], (
        "a call with no wait_s waited for, and returned, the target's answer"
    )
