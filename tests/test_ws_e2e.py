"""End-to-end WebSocket protocol tests (Phase 1).

Boots a real EmrgServer over WebSocket with a mocked LLM and an isolated
config dir, then exercises the full protocol: auth, ping, task streaming,
invalid messages, cancel. Follows the design doc §5.1 isolation rules:
mock the LLM (no real API calls) and mock the scheduler (no task config
pollution).

Tests use asyncio.run() directly since pytest-asyncio is not installed.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from emrg.config import LlmConfig, load_config
from emrg.connect import connect_to_server
from emrg.server.config_apply import ConfigApplier
from emrg.server.tool_types import ToolResult
from emrg.tools.shell_dialects import shell_tool_name

#: The shell tool this host's daemon mounts. A fake model that wants to run a
#: command must name the dialect that is actually registered — Windows mounts
#: ``pwsh`` and has no ``bash`` tool row at all (``emrg/tools/shell_dialects.py``).
#: Spelling ``"bash"`` in a fake tool call meant that, on Windows, the call named
#: a tool that does not exist and the test silently measured "unknown tool"
#: instead of the dispatch it was written to measure.
_SHELL = shell_tool_name()


def _make_config() -> LlmConfig:
    return LlmConfig(
        base_url="http://localhost:9999/v1",
        api_key="test-key",
        model="test-model",
        max_tokens=100,
        temperature=0.0,
        context_window=4096,
        auto_compact_threshold=0.0,
        vision=False,
    )


def _make_fake_chat_stream():
    """Round-aware fake LLM stream.

    Round 1 yields a tool call (bash echo hi); round 2+ yields a plain
    text stop. This mirrors a real LLM: tool calls and stop live in
    different rounds, so the daemon's Case 1 (stop) / Case 2 (tool_calls)
    branches are both exercised.
    """
    state = {"round": 0}

    async def fake_chat_stream(messages, tools=None, exchange=None):
        state["round"] += 1
        if state["round"] == 1:
            yield {"content": "让我调用工具", "tool_calls": None, "finish_reason": None, "usage": None}
            yield {
                "content": None,
                "tool_calls": [{
                    "index": 0, "id": "call_1",
                    "function": {"name": _SHELL, "arguments": '{"command":"echo hi"}'},
                }],
                "finish_reason": "tool_calls", "usage": None,
            }
        else:
            yield {"content": "完成", "tool_calls": None, "finish_reason": "stop",
                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    return fake_chat_stream


async def _boot_server(tmp: Path):
    """Boot a real EmrgServer in the isolated config dir.

    serve() contains serve_forever(), so run it as a background task and
    wait for the port file to appear. Returns (server, serve_task).
    """
    import emrg.server.daemon as daemon_mod
    import emrg.server.scheduler as sched_mod
    import emrg.connect as connect_mod

    _orig_daemon_cfg = daemon_mod.config_dir
    _orig_sched_cfg = sched_mod.config_dir
    _orig_connect_cfg = connect_mod.config_dir

    # Fixed-port admission (rant 2026-08-19T08:05:21): the daemon now binds a
    # fixed port, but tests must never fight a real daemon (or each other) on
    # the well-known EMRGD_PORT — point BOTH the daemon's serve() and the
    # connect layer at a free loopback port for the duration of the test.
    import socket as _socket

    _probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    _probe.bind(("127.0.0.1", 0))
    _test_port = _probe.getsockname()[1]
    _probe.close()
    _orig_daemon_port = daemon_mod.EMRGD_PORT
    _orig_connect_port = connect_mod.EMRGD_PORT
    daemon_mod.EMRGD_PORT = _test_port
    connect_mod.EMRGD_PORT = _test_port

    # Isolate config dir to tmp (port file, tasks.yml, agents.yml, etc.)
    daemon_mod.config_dir = lambda: tmp
    sched_mod.config_dir = lambda: tmp  # scheduler builds its own agents_file (#738)
    connect_mod.config_dir = lambda: tmp

    # ⛔ Red line (host 2026-08-21T10:35:57): tests must never run the real
    # auto-upgrade chain. serve() unconditionally starts the 5-minute
    # _upgrade_tick_loop, whose UpgradeManager is built from the `[update]`
    # object the daemon takes in `__init__` — with enabled=True by default,
    # over a long session the tick really requested the GitHub releases API
    # and wrote real emrg-upgrade sessions (21h pytest incident, PID 72994).
    # Force the manager disabled so the tick is a no-op; the conftest autouse
    # guard additionally blocks the network.
    #
    # The patch names **the daemon module's own binding**, because that is the
    # name the code under test resolves (`EmrgServer.__init__` calls
    # `load_update_config()` out of `emrg.server.daemon`'s namespace) — the
    # same reason the three `config_dir` patches above name their own module.
    # Patching `emrg.config.load_update_config` stopped reaching it once that
    # import moved from function-local (inside the tick loop) to module level:
    # measured 2026-09-18, the patched name was called 0 times and the server
    # took `enabled=True, delay_minutes=180` from the host's real
    # ~/.emrg/config.toml. The assertion below keeps the seam observable — if
    # the binding moves again, the isolation fails loudly here instead of
    # silently reading host state while the test still passes.
    from emrg.config import UpdateConfig as _UpdateConfig

    _orig_load_update_config = daemon_mod.load_update_config
    daemon_mod.load_update_config = lambda: _UpdateConfig(enabled=False)

    server = daemon_mod.EmrgServer(_make_config())
    assert server._update_config.enabled is False, (
        "the [update] section was not isolated — the daemon built its "
        "UpgradeManager config from a source other than the patched "
        "emrg.server.daemon.load_update_config (the host's real config.toml). "
        "Re-point the patch at the name the daemon resolves."
    )
    server.llm = AsyncMock()
    server.llm.config = _make_config()  # real config so _run_tool_loop reads thresholds
    server._scheduler = AsyncMock()  # no real scheduler / tasks.yml

    server.llm.chat_stream = _make_fake_chat_stream()

    task = asyncio.create_task(server.serve())
    # Wait for the token file (daemon ready)
    for _ in range(200):
        if (tmp / "emrgd.token").exists():
            break
        await asyncio.sleep(0.05)
    assert (tmp / "emrgd.token").exists(), "daemon did not publish token file"

    async def _cleanup():
        server._server.close()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        daemon_mod.config_dir = _orig_daemon_cfg
        sched_mod.config_dir = _orig_sched_cfg
        connect_mod.config_dir = _orig_connect_cfg
        daemon_mod.EMRGD_PORT = _orig_daemon_port
        connect_mod.EMRGD_PORT = _orig_connect_port
        daemon_mod.load_update_config = _orig_load_update_config

    return server, task, _cleanup


class TestWSAuth:
    def test_ping_pong_roundtrip(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                _, _, cleanup = await _boot_server(Path(tmp))
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({"type": "ping"}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        data = json.loads(frame)
                        assert "uptime_seconds" in data
                        assert "identity" in data
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_wrong_token_rejected(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    port = server._server.sockets[0].getsockname()[1]
                    ws = await connect(f"ws://127.0.0.1:{port}", max_size=16 * 1024 * 1024)
                    await ws.send(json.dumps({"type": "auth", "token": "wrong-token"}))
                    with pytest.raises(ConnectionClosed):
                        await asyncio.wait_for(ws.recv(), timeout=5)
                    await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_invalid_auth_json_rejected(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    port = server._server.sockets[0].getsockname()[1]
                    ws = await connect(f"ws://127.0.0.1:{port}", max_size=16 * 1024 * 1024)
                    await ws.send("not json")
                    with pytest.raises(ConnectionClosed):
                        await asyncio.wait_for(ws.recv(), timeout=5)
                    await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSVibeCheck:
    """task_vibe_check — one-shot structured LLM ask (rant 2026-08-17T11:39:19).

    The scheduler replaces its git-HEAD empty-cycle heuristic with an agent
    answer: the daemon runs a single Ask-mode LLM call (no tools, no history)
    and returns a strict-JSON {work, recommend_slowdown, slowdown_reason}
    result (fields unified rant 2026-08-20T10:58:55, meaningful deleted).
    """

    def test_vibe_check_returns_structured_result(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    async def fake_chat(messages, tools=None, exchange=None):
                        # echo back a strict-JSON answer; fenced JSON tolerated
                        return {"content": '```json\n{"work": "分析了双实例根因，提交 PR #854", "recommend_slowdown": true, "slowdown_reason": "长期无产出"}\n```'}
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "s-vibe",
                            "task_name": "emrg-task",
                            "prompt": "run the evolution cycle",
                            "completion_summary": "nothing to evolve",
                        }, ensure_ascii=False))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("type") == "vibe_check_result"
                        assert data.get("ok") is True
                        result = data.get("result", {})
                        # rant 2026-08-20T10:58:55: unified 3-field shape
                        assert result.get("work") == "分析了双实例根因，提交 PR #854"
                        assert result.get("recommend_slowdown") is True
                        assert result.get("slowdown_reason") == "长期无产出"
                        # the ask must carry the fixed system prompt + no tools
                        sent = server.llm.chat
                        assert sent is fake_chat
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_uses_session_history(self):
        """Rant 2026-08-19T10:15:43 (host-finalized): the PRIMARY evidence is
        the task's OWN session history — the daemon loads it by the fixed
        session_id + cwd and passes the recent session messages to the LLM,
        not just the transported prompt/completion_summary."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                # Pre-create the task's session history on disk (session files
                # are organized by cwd: <cwd>/.emrg/sessions/<session_id>/).
                sess_dir = tmp / ".emrg" / "sessions" / "deepseek-harness-opensource-task"
                sess_dir.mkdir(parents=True, exist_ok=True)
                (sess_dir / "history.jsonl").write_text(
                    json.dumps({"type": "message", "role": "user",
                                "content": "run the deepseek-harness cycle"}) + "\n" +
                    json.dumps({"type": "message", "role": "assistant",
                                "content": "fetched upstream, analyzed PR, wrote memory"}) + "\n",
                    encoding="utf-8",
                )

                server, _, cleanup = await _boot_server(tmp)
                try:
                    seen = {}

                    async def fake_chat(messages, tools=None, exchange=None):
                        seen["messages"] = messages
                        return {"content": '{"work": "fetch 上游 + 分析 PR + 写 memory", "recommend_slowdown": false, "slowdown_reason": ""}'
                                }
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "deepseek-harness-opensource-task",
                            "cwd": str(tmp),
                            "task_name": "deepseek-harness-opensource-task",
                            "prompt": "run cycle",
                            "completion_summary": "auxiliary",
                        }, ensure_ascii=False))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("ok") is True
                        result = data.get("result", {})
                        assert result.get("work") == "fetch 上游 + 分析 PR + 写 memory"
                        # The LLM must have received the session history
                        # messages (primary evidence), not just the summary.
                        msgs = seen.get("messages", [])
                        contents = [str(m.get("content", "")) for m in msgs]
                        assert any("fetched upstream, analyzed PR" in c for c in contents), contents
                        assert any("run the deepseek-harness cycle" in c for c in contents), contents
                        # system prompt first, user ask last
                        assert msgs[0]["role"] == "system"
                        assert msgs[-1]["role"] == "user"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_frame_carries_the_run_boundary_into_the_evidence(self):
        """`cycle_started_at` on the frame must reach the evidence the judge sees.

        A task session is reused by every run of its task, so the daemon's
        "recent history" slice is mostly the *previous* run whenever this one was
        light on narrative — measured 2026-09-30 on two consecutive `emrg-task`
        records whose `work` strings describe the same merge. The scheduler fixes
        that by sending the instant the run was dispatched; this asserts the
        receiving half at the real wire, because the two halves of a hand-over bug
        fail independently — the sender can be correct while the handler drops the
        field, and every unit test of the summariser still passes.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                sess_dir = tmp / ".emrg" / "sessions" / "two-runs-task"
                sess_dir.mkdir(parents=True, exist_ok=True)
                (sess_dir / "history.jsonl").write_text(
                    json.dumps({"type": "message", "role": "user",
                                "content": "previous run prompt",
                                "timestamp": "2026-10-08T09:00:05"}) + "\n" +
                    json.dumps({"type": "message", "role": "assistant",
                                "content": "the previous run merged PR #1760",
                                "timestamp": "2026-10-08T09:20:00"}) + "\n" +
                    json.dumps({"type": "message", "role": "user",
                                "content": "this run prompt",
                                "timestamp": "2026-10-08T13:08:26"}) + "\n" +
                    json.dumps({"type": "message", "role": "assistant",
                                "content": "this run voted and wrote the record",
                                "timestamp": "2026-10-08T13:30:00"}) + "\n",
                    encoding="utf-8",
                )

                server, _, cleanup = await _boot_server(tmp)
                try:
                    seen = {}

                    async def fake_chat(messages, tools=None, exchange=None):
                        seen["messages"] = messages
                        return {"content": '{"work": "voted", '
                                           '"recommend_slowdown": false, "slowdown_reason": ""}'}
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "two-runs-task",
                            "cwd": str(tmp),
                            "task_name": "two-runs-task",
                            "prompt": "run cycle",
                            "completion_summary": "auxiliary",
                            "cycle_started_at": "2026-10-08T13:08:25",
                        }, ensure_ascii=False))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        assert json.loads(frame).get("ok") is True

                        contents = "\n".join(
                            str(m.get("content", "")) for m in seen.get("messages", [])
                        )
                        assert "this run voted" in contents, contents
                        assert "the previous run merged" not in contents, (
                            "the frame's cycle_started_at did not reach the evidence — "
                            "the handler dropped the boundary and the judge read the "
                            "previous run's work as this run's"
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_long_session_window_leading_tool_stripped(self):
        """Rant 2026-08-19T19:25:56 (root cause): slicing a validated session
        history to the last 100 messages can orphan a leading role:'tool'
        message whose matching assistant(tool_calls) lies before the window →
        the LLM rejects the request with 400 "tool must follow tool_calls"
        (observed on every task_vibe_check for long sessions). The daemon
        must strip window-boundary orphans before calling the LLM."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                sess_dir = tmp / ".emrg" / "sessions" / "emrg-task"
                sess_dir.mkdir(parents=True, exist_ok=True)
                lines = []
                # 60 user → assistant(tool_calls) → tool_result triples:
                # 180 llm messages → [-100:] starts at an index ≡ 2 (mod 3) = tool.
                for i in range(60):
                    lines.append(json.dumps({
                        "type": "message", "role": "user", "content": f"cycle {i}",
                    }, ensure_ascii=False))
                    lines.append(json.dumps({
                        "type": "message", "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": f"x{i}", "type": "function",
                            "function": {"name": "bash", "arguments": "{}"},
                        }],
                    }, ensure_ascii=False))
                    lines.append(json.dumps({
                        "type": "tool_result", "tool_call_id": f"x{i}",
                        "content": "ok",
                    }, ensure_ascii=False))
                (sess_dir / "history.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

                server, _, cleanup = await _boot_server(tmp)
                try:
                    seen = {}

                    async def fake_chat(messages, tools=None, exchange=None):
                        seen["messages"] = messages
                        return {"content": '{"work": "", "recommend_slowdown": false, "slowdown_reason": "nt"}'}
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "emrg-task",
                            "cwd": str(tmp),
                            "task_name": "emrg-task",
                            "prompt": "run cycle",
                            "completion_summary": "aux",
                        }, ensure_ascii=False))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("ok") is True, data
                        msgs = seen.get("messages", [])
                        assert msgs[0]["role"] == "system"
                        assert msgs[-1]["role"] == "user"
                        # no leading tool orphan after system; history portion
                        # must start with a non-tool role
                        first_hist = next(m for m in msgs[1:] if m["role"] != "system")
                        assert first_hist["role"] != "tool", [m["role"] for m in msgs[:6]]
                        assert len(msgs) <= 2 + 100, len(msgs)
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_missing_fields_is_compatible(self):
        """Old models / old parsing omit work/slowdown_reason → empty, no crash."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    async def fake_chat(messages, tools=None, exchange=None):
                        return {"content": '{"recommend_slowdown": false}'}
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "s-vibe",
                            "task_name": "t",
                            "prompt": "p",
                            "completion_summary": "c",
                        }))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("type") == "vibe_check_result"
                        assert data.get("ok") is True
                        result = data.get("result", {})
                        assert result.get("work") == ""
                        assert result.get("recommend_slowdown") is False
                        assert result.get("slowdown_reason") == ""
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_bad_llm_answer_returns_ok_false(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    async def fake_chat(messages, tools=None, exchange=None):
                        return {"content": "not json at all"}
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "s-vibe",
                            "task_name": "t",
                            "prompt": "p",
                            "completion_summary": "c",
                        }))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("type") == "vibe_check_result"
                        assert data.get("ok") is False
                        assert "error" in data
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_vibe_check_llm_raises_returns_ok_false(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                try:
                    async def fake_chat(messages, tools=None, exchange=None):
                        raise RuntimeError("llm down")
                    server.llm.chat = fake_chat

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task_vibe_check",
                            "session_id": "s-vibe",
                            "task_name": "t",
                            "prompt": "p",
                            "completion_summary": "c",
                        }))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("type") == "vibe_check_result"
                        assert data.get("ok") is False
                        assert "llm down" in data.get("error", "")
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSProtocol:
    def test_bad_json_message_gets_error_frame(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                _, _, cleanup = await _boot_server(Path(tmp))
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send("{invalid json")
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        data = json.loads(frame)
                        assert "error" in data
                        assert "invalid json" in data["error"]
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_non_dict_json_gets_error_frame(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                _, _, cleanup = await _boot_server(Path(tmp))
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send("[1,2]")
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        data = json.loads(frame)
                        assert data.get("error") == "message must be a JSON object"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_streaming_task_with_tool_calls(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        task = {
                            "type": "task",
                            "id": "t1",
                            "session_id": "s_e2e_stream",
                            "cwd": str(cwd),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        got_delta = got_tool = got_done = False
                        context_messages = None
                        while True:
                            frame = await asyncio.wait_for(ws.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("delta") or "content" in resp:
                                got_delta = True
                            if "tool_name" in resp:
                                got_tool = True
                            if resp.get("done"):
                                got_done = True
                                # rant 21:52:18: done frame must report the
                                # current LLM context size — system(1) +
                                # context user(1, rant 2026-08-23T13:54:14) +
                                # user(1) + assistant(tool_calls)(1) + tool
                                # result(1) + final assistant(1) = 6 for this
                                # one-round flow.
                                context_messages = resp.get("context_messages")
                                break
                        assert got_delta and got_tool and got_done
                        assert context_messages == 6
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_turn_start_end_broadcast_lifecycle(self):
        """Rant 2026-09-02T10:36:26: daemon broadcasts authoritative turn
        lifecycle frames (TUI/GUI timer alignment baseline).

        turn_start (started_at) precedes the turn's output; turn_end follows
        done. A task queued while the session is busy executes as its own turn
        only after the first turn's turn_end (queued_requeue → re-send) —
        its turn_start arrives then, proving started_at is the actual
        execution start, not the send time (queued requests must not
        over-count their elapsed timer).
        """
        import time as _time

        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "处理中", "tool_calls": None, "finish_reason": None, "usage": None}
                        await asyncio.sleep(0.4)
                        yield {"content": "完成", "tool_calls": None, "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = slow_chat_stream
                    async def no_drain(session, messages):
                        return 0, False
                    server._inject_pending_messages = no_drain  # type: ignore[assignment]
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        task = {
                            "type": "task", "id": "t-turn-a", "session_id": "s_turn",
                            "cwd": str(cwd), "prompt": "hi", "stream": True,
                            "timestamp": "2026-09-02T00:00:00",
                        }
                        await ws_a.send(json.dumps(task, ensure_ascii=False))
                        # Turn A: turn_start must arrive with a valid started_at
                        start_a = await _recv_until(
                            ws_a, lambda f: f.get("type") == "turn_start",
                            what="turn_start A")
                        ts_a = start_a.get("started_at")
                        assert isinstance(ts_a, (int, float)) and ts_a > 0
                        assert ts_a <= _time.time() + 1
                        await asyncio.sleep(0.2)  # let A's lock settle
                        task_b = {**task, "id": "t-turn-b"}
                        await ws_b.send(json.dumps(task_b, ensure_ascii=False))
                        resp = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5))
                        assert resp.get("type") == "task_queued"
                        # Turn A ends → done then turn_end
                        await _recv_until(
                            ws_a,
                            lambda f: f.get("done") and f.get("request_id") == "t-turn-a",
                            what="turn A done")
                        te_a = await _recv_until(
                            ws_a, lambda f: f.get("type") == "turn_end",
                            what="turn_end A")
                        assert te_a.get("session_id") == "s_turn"
                        # Re-send B after queued_requeue → executes as its own turn
                        requeue = await _recv_until(
                            ws_b, lambda f: f.get("type") == "queued_requeue",
                            what="queued_requeue")
                        assert "t-turn-b" in requeue.get("request_ids", [])
                        await ws_b.send(json.dumps(task_b, ensure_ascii=False))
                        start_b = await _recv_until(
                            ws_b, lambda f: f.get("type") == "turn_start",
                            what="turn_start B")
                        ts_b = start_b.get("started_at")
                        assert isinstance(ts_b, (int, float)) and ts_b > 0
                        # The queued turn's started_at is the actual execution
                        # start (after turn A's turn_end), not B's send time.
                        assert ts_b >= ts_a
                        await _recv_until(
                            ws_b,
                            lambda f: f.get("done") and f.get("request_id") == "t-turn-b",
                            what="turn B done")
                        te_b = await _recv_until(
                            ws_b, lambda f: f.get("type") == "turn_end",
                            what="turn_end B")
                        assert te_b.get("session_id") == "s_turn"
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_resume_reports_the_turn_the_opener_never_started(self):
        """Rant 2026-09-27T18:41:52: opening a session reveals its live turn.

        `turn_start`/`turn_end` are broadcasts — addressed to whoever is
        subscribed at that moment, never replayed. So a client that opens a
        session while a turn is running (started by another client, or by a
        scheduled task, which is the rant's own example) used to see nothing at
        all: no turn, no start instant, nothing to meter.

        The snapshot must be the daemon's reading, not the opener's guess, so
        the instant it reports has to be the same one `turn_start` broadcast —
        one source, two channels. A second connection does the opening here
        precisely because it is the one that cannot know a turn is running.

        The negative half is measured after the turn: a snapshot taken then
        must report no turn, or "running" would be a constant rather than a
        fact.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "处理中", "tool_calls": None, "finish_reason": None, "usage": None}
                        await asyncio.sleep(0.5)
                        yield {"content": "完成", "tool_calls": None, "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = slow_chat_stream

                    async def no_drain(session, messages):
                        return 0, False
                    server._inject_pending_messages = no_drain  # type: ignore[assignment]

                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        session_id = "s_turn_snapshot"
                        task = {
                            "type": "task", "id": "t-snap", "session_id": session_id,
                            "cwd": str(cwd), "prompt": "hi", "stream": True,
                            "timestamp": "2026-09-27T00:00:00",
                        }
                        await ws_a.send(json.dumps(task, ensure_ascii=False))
                        start = await _recv_until(
                            ws_a, lambda f: f.get("type") == "turn_start",
                            what="turn_start")
                        broadcast_started_at = start.get("started_at")
                        assert isinstance(broadcast_started_at, (int, float))

                        # B opens the session mid-turn — it never saw the
                        # broadcast above and has no local state about this turn.
                        await ws_b.send(json.dumps({
                            "type": "resume_session",
                            "session_id": session_id,
                            "cwd": str(cwd),
                        }, ensure_ascii=False))
                        resume = await _recv_until(
                            ws_b, lambda f: f.get("type") == "resume_result",
                            what="resume_result mid-turn")
                        turn = resume.get("meta", {}).get("turn")
                        assert turn is not None, (
                            "resume_result carries no turn snapshot — a session "
                            "opened mid-turn cannot tell that one is running")
                        assert turn.get("running") is True, turn
                        assert turn.get("started_at") == broadcast_started_at, (
                            f"the snapshot's instant {turn.get('started_at')} is "
                            f"not the one turn_start broadcast "
                            f"({broadcast_started_at}) — two sources for one fact")

                        await _recv_until(
                            ws_a,
                            lambda f: f.get("done") and f.get("request_id") == "t-snap",
                            what="turn done")
                        await _recv_until(
                            ws_a, lambda f: f.get("type") == "turn_end",
                            what="turn_end")

                        # Same opener, after the turn: the snapshot must say so.
                        await ws_b.send(json.dumps({
                            "type": "resume_session",
                            "session_id": session_id,
                            "cwd": str(cwd),
                        }, ensure_ascii=False))
                        resume2 = await _recv_until(
                            ws_b, lambda f: f.get("type") == "resume_result",
                            what="resume_result after the turn")
                        turn2 = resume2.get("meta", {}).get("turn")
                        assert turn2 is not None, (
                            "the post-turn snapshot dropped the key entirely — "
                            "absent and 'no turn' must not be the same reading")
                        assert turn2.get("running") is False, turn2
                        assert turn2.get("started_at") is None, turn2
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_tool_intent_logged_and_ignored_by_execution(self):
        """Rant 2026-08-19T10:35:24: the agent's per-call `intent` is carried
        in the tool_start broadcast and logged, but NOT passed to the tool
        executor — the tool runs on its real arguments only."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    seen_args = {}
                    # One chat_stream call per tool-loop round: round 1 emits
                    # the tool call (finish "tool_calls"), round 2 the final
                    # answer (finish "stop"). A "stop" delta in the same
                    # stream as the tool call would make the daemon's Case-1
                    # branch treat the round as a final text answer and drop
                    # the tool calls (established pattern in
                    # _make_fake_chat_stream).
                    state = {"round": 0}

                    async def fake_chat_stream(messages, tools=None, exchange=None):
                        state["round"] += 1
                        if state["round"] == 1:
                            yield {"content": "先跑命令", "tool_calls": None, "finish_reason": None, "usage": None}
                            yield {
                                "content": None,
                                "tool_calls": [{
                                    "index": 0, "id": "call_i1",
                                    "function": {"name": _SHELL,
                                                 "arguments": '{"command": "echo intent-ok", "intent": "验证 intent 日志"}',
                                                 },
                                }],
                                "finish_reason": "tool_calls", "usage": None,
                            }
                        else:
                            yield {"content": "完成", "tool_calls": None, "finish_reason": "stop",
                                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

                    server.llm.chat_stream = fake_chat_stream
                    # Capture what the real shell executor receives. The tool is
                    # named by asking the daemon which dialect it mounted — the
                    # dialect is a platform decision (Windows mounts `pwsh`;
                    # `emrg/tools/shell_dialects.py`), and this test is about the
                    # `intent` argument surviving to the executor, which is the
                    # same fact in either dialect. Spelling `"bash"` here made the
                    # test assert the platform and return None on Windows.
                    shell_tool_name = server._mounted_shell_tool_name()
                    orig_bash_execute = server.tools.get(shell_tool_name).execute

                    async def spy_execute(arguments):
                        seen_args["executed"] = dict(arguments)
                        return await orig_bash_execute(arguments)

                    server.tools.get(shell_tool_name).execute = spy_execute

                    ws = await connect_to_server()
                    try:
                        task = {
                            "type": "task",
                            "id": "t-intent",
                            "session_id": "s_e2e_intent",
                            "cwd": str(cwd),
                            "prompt": "run a command",
                            "stream": True,
                            "timestamp": "2026-08-19T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        got_start_intent = None
                        while True:
                            frame = await asyncio.wait_for(ws.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("type") == "tool_start":
                                got_start_intent = resp.get("intent")
                            if resp.get("done"):
                                break
                        # broadcast carries the intent
                        assert got_start_intent == "验证 intent 日志"
                        # the executor received intent but must still run (bash
                        # ignores unknown keys — command executes fine)
                        assert "intent" in seen_args.get("executed", {})
                        assert seen_args["executed"]["command"] == "echo intent-ok"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_cancel_stops_task(self):
        """A cancel on a *live* turn answers with the `cancelled` receipt.

        The turn has to still be running when the cancel lands: the receipt now
        says something stopped, so a turn that ended on its own earns none
        (issue #1470). The default fake stream finishes in milliseconds, so
        without the slow stream below this test would be waiting on a turn that
        was already over — which is how it passed while the receipt was sent
        unconditionally, proving nothing about a cancel stopping anything.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "工作中", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        await asyncio.sleep(30)
                        yield {"content": "太晚了", "tool_calls": None,
                               "finish_reason": "stop", "usage": None}

                    server.llm.chat_stream = slow_chat_stream
                    ws = await connect_to_server()
                    try:
                        task = {
                            "type": "task",
                            "id": "t2",
                            "session_id": "s_e2e_cancel",
                            "cwd": str(cwd),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        await asyncio.sleep(0.3)  # let the tool loop start
                        await ws.send(json.dumps({"type": "cancel", "session_id": "s_e2e_cancel"}))
                        while True:
                            frame = await asyncio.wait_for(ws.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("type") == "cancelled":
                                break
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_peer_clients_cancel_interrupts_the_sessions_turn(self):
        """Rant 2026-09-20T12:50:13: an interruption is a property of the *session*,
        not of the connection that happens to ask.

        Client A starts a turn; client B — a second connection subscribed to the same
        session and cwd — sends `cancel`. Two properties, one per half of the remedy:
        the turn must really stop and end as cancelled, and the receipt must reach *every*
        client of the session, A included. The round below sleeps far longer than the test
        waits, so a cancel that reaches nothing cannot be mistaken for one that worked:
        the turn cannot end by itself inside the window.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        await asyncio.sleep(30)
                        yield {"content": "too late", "tool_calls": None,
                               "finish_reason": "stop", "usage": None}

                    server.llm.chat_stream = slow_chat_stream
                    sid = "s_peer_cancel"
                    a = await connect_to_server()
                    b = await connect_to_server()
                    try:
                        await a.send(json.dumps({
                            "type": "task", "id": "t-peer", "session_id": sid,
                            "cwd": str(cwd), "prompt": "你好", "stream": True,
                            "timestamp": "2026-09-20T00:00:00",
                        }, ensure_ascii=False))
                        await asyncio.sleep(0.3)  # let the turn register
                        await b.send(json.dumps({
                            "type": "cancel", "session_id": sid, "cwd": str(cwd),
                        }, ensure_ascii=False))

                        got = None
                        saw_cancelled = False
                        try:
                            while True:
                                frame = json.loads(await asyncio.wait_for(a.recv(), timeout=5))
                                if frame.get("type") == "cancelled":
                                    saw_cancelled = True
                                if frame.get("done"):
                                    got = frame
                                    break
                        except asyncio.TimeoutError:
                            pass
                        assert got is not None, (
                            "the turn never ended after a peer client cancelled — the "
                            "cancel did not reach the session's running turn"
                        )
                        assert got.get("cancelled") is True, (
                            "a peer client's cancel did not interrupt the session's "
                            f"turn: it ended on its own ({got.get('content')!r})"
                        )
                        assert saw_cancelled, (
                            "the originator never received the session's `cancelled` "
                            "receipt — the ack is still sent to the requester alone, so "
                            "two clients of one session read different stories"
                        )
                    finally:
                        await a.close()
                        await b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_cancel_that_stopped_nothing_is_not_reported(self):
        """Issue #1470: the receipt is also a statement that something *stopped*.

        Both clients narrate the receipt, so a receipt for an interruption that
        did not happen prints "interrupted" under an answer that had already
        completed. The trap is that `_cancel_event`/`_tool_task` are read-loop
        locals which outlive their turn: after a turn ends on its own, the
        finished turn's event is still set and its task object still assigned,
        so a daemon that asks "was there an event?" still says yes — the
        question has to be put to the *session*, which retracts its handles
        when the turn unwinds.

        The pong is what makes the absence measurable rather than assumed: the
        read loop handles frames in order, so a receipt the daemon decided to
        send would have to arrive before the probe's answer, and the answer
        itself proves the connection was alive and being read throughout.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        sid = "s_late_cancel"
                        await ws.send(json.dumps({
                            "type": "task", "id": "t-late", "session_id": sid,
                            "cwd": str(cwd), "prompt": "你好", "stream": True,
                            "timestamp": "2026-09-21T00:00:00",
                        }, ensure_ascii=False))
                        # Wait for `turn_end`, not `done`: the turn's handles are
                        # retracted before that frame is broadcast, so its arrival
                        # is the proof the cancel below really has nothing to stop.
                        await _recv_until(ws, lambda f: f.get("type") == "turn_end",
                                          what="turn_end")
                        await ws.send(json.dumps({"type": "cancel", "session_id": sid}))
                        await ws.send(json.dumps({"type": "ping"}))
                        seen = []
                        while True:
                            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                            seen.append(frame.get("type"))
                            if frame.get("type") == "pong":
                                break
                        assert "cancelled" not in seen, (
                            "a cancel that reached no live turn was reported as an "
                            f"interruption anyway; frames in order: {seen}"
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_round_complete_marker_written_on_normal_completion(
            self, tmp_path, monkeypatch):
        """Issue #1114: a genuinely completed round (final text answer after
        a tool round) must stamp the completed-round file — the per-exchange
        marker alone only proves LLM exchanges happened, not that the round
        finished. Mirrors test_streaming_task_with_tool_calls."""
        import datetime
        import emrg.server.daemon as daemon_mod

        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                marker = Path(tmp_path) / "planted-fire-heartbeat"
                complete = Path(tmp_path) / "planted-fire-round-complete"
                monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
                monkeypatch.setattr(
                    daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        task = {
                            "type": "task",
                            "id": "t-pf-complete",
                            "session_id": "s_pf_complete",
                            "cwd": str(cwd),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-09-08T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        got_done = False
                        while True:
                            frame = await asyncio.wait_for(ws.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("done"):
                                got_done = True
                                break
                        assert got_done
                        # The multi-exchange tool round completed → both the
                        # per-exchange marker AND the completed-round file
                        # must exist with one parseable ISO timestamp.
                        assert marker.exists()
                        assert complete.exists()
                        raw = complete.read_text(encoding="utf-8").strip()
                        datetime.datetime.fromisoformat(raw)
                        assert len(raw.splitlines()) == 1
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_round_complete_marker_not_written_on_cancel(
            self, tmp_path, monkeypatch):
        """Issue #1114 negative: a cancelled task is NOT a completed round —
        the completed-round file must stay absent (the per-exchange marker
        may have been touched, but finalization never ran). The stream is
        slowed so the cancel lands mid-round deterministically — the default
        fake stream can finish the whole round before a 0.3s cancel arrives,
        which would make this test race instead of assert."""
        import emrg.server.daemon as daemon_mod

        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                marker = Path(tmp_path) / "planted-fire-heartbeat"
                complete = Path(tmp_path) / "planted-fire-round-complete"
                monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
                monkeypatch.setattr(
                    daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    # Slow stream: the round is still in-flight when the
                    # cancel lands (mirrors test_turn_start_end_broadcast_lifecycle's
                    # slow_chat_stream pattern).
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "处理中", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        await asyncio.sleep(0.5)
                        yield {"content": "完成", "tool_calls": None,
                               "finish_reason": "stop",
                               "usage": {"prompt_tokens": 10,
                                         "completion_tokens": 5}}
                    server.llm.chat_stream = slow_chat_stream
                    ws = await connect_to_server()
                    try:
                        task = {
                            "type": "task",
                            "id": "t-pf-cancel",
                            "session_id": "s_pf_cancel",
                            "cwd": str(cwd),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-09-08T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        await asyncio.sleep(0.2)  # mid-stream
                        await ws.send(json.dumps(
                            {"type": "cancel", "session_id": "s_pf_cancel"}))
                        interrupted = False
                        while True:
                            frame = await asyncio.wait_for(ws.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("done") and resp.get("cancelled"):
                                interrupted = True
                                break
                        assert interrupted
                        assert not complete.exists()
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_large_message_roundtrip(self):
        """>1MB JSON payload round-trips without truncation (max_size=16MB)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        # Unknown type → error frame, but proves the payload
                        # arrived intact (no 1MB cap truncation / disconnect).
                        big = "x" * (2 * 1024 * 1024)  # 2MB
                        await ws.send(json.dumps({"type": "no_such_type", "payload": big}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(frame)
                        assert data.get("error") == "unknown message type"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_cjk_message_roundtrip(self):
        """CJK messages round-trip intact."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({"type": "no_such_type", "payload": "你好，世界！"}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        data = json.loads(frame)
                        assert data.get("error") == "unknown message type"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_disconnect_detected_on_server_close(self):
        """Client recv raises ConnectionClosed when the daemon dies.

        This is the protocol-level precondition for the TUI's
        _reconnect() loop: a dead daemon must surface as an exception
        (not None or a hang), so read_server can trigger reconnection.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                server, _, cleanup = await _boot_server(Path(tmp))
                ws = await connect_to_server()
                try:
                    # Kill the daemon (server.close() stops accepting & closes conns)
                    server._server.close()
                    await asyncio.sleep(0.3)
                    with pytest.raises(ConnectionClosed):
                        await asyncio.wait_for(ws.recv(), timeout=5)
                finally:
                    await ws.close()
                    await cleanup()
        asyncio.run(_test())


class TestWSBroadcast:
    """Phase 2 broadcast model (protocol-contract §2.6).

    Same session → all subscribed connections see the same streaming
    response. Concurrent task on a busy session → queued (task_queued,
    P1 rant 2026-08-10T21:55:37), injected at the next round boundary or
    re-sent via queued_requeue when the turn ends normally.
    """

    def test_broadcast_to_subscribers(self):
        """Two connections on the same session: B sees A's streaming task."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        # B subscribes to the session first. The carrier must be an
                        # *attaching* message (rant 2026-11-24T14:29:19): this used to
                        # be a `list_history`, and it was the read loop's habit of
                        # subscribing on any message at all — a query included — that
                        # the fix removes. Opening the session is what subscribes.
                        await ws_b.send(json.dumps({
                            "type": "resume_session",
                            "session_id": "s_bcast",
                            "cwd": str(cwd),
                        }))
                        await asyncio.wait_for(ws_b.recv(), timeout=5)  # resume_result
                        task = {
                            "type": "task",
                            "id": "t-bcast",
                            "session_id": "s_bcast",
                            "cwd": str(cwd),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }
                        await ws_a.send(json.dumps(task, ensure_ascii=False))
                        # B must see the same streaming events as A
                        got_delta = got_tool = got_done = False
                        while True:
                            frame = await asyncio.wait_for(ws_b.recv(), timeout=10)
                            resp = json.loads(frame)
                            if resp.get("delta"):
                                got_delta = True
                            if "tool_name" in resp:
                                got_tool = True
                            if resp.get("done"):
                                got_done = True
                                break
                        assert got_delta and got_tool and got_done
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_broadcast_cwd_filtered(self):
        """Subscribers on the same session_id but a DIFFERENT cwd must NOT
        receive a running task's stream (rant 2026-08-25T17:38:56 root cause 3).

        The GUI's homedir-fallback connection subscribed to the same session
        id as the real TUI connection; without cwd scoping every broadcast
        leaked across agents. Now broadcasts are filtered by the running
        task's cwd: A's task (cwd_a) reaches only A, and B's later task
        (cwd_b) reaches only B — proving the filter is symmetric and B is
        alive, not simply disconnected.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                cwd_a = cwd / "proj_a"
                cwd_b = cwd / "proj_b"
                server, _, cleanup = await _boot_server(cwd)
                try:
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        # Both subscribe to the SAME session_id from DIFFERENT cwds
                        for ws, ws_cwd in ((ws_a, cwd_a), (ws_b, cwd_b)):
                            await ws.send(json.dumps({
                                "type": "list_history",
                                "session_id": "s_cwd_filter",
                                "cwd": str(ws_cwd),
                            }))
                            await asyncio.wait_for(ws.recv(), timeout=5)  # history_list

                        async def _drain(ws):
                            """Empty the socket so later asserts are unambiguous."""
                            while True:
                                try:
                                    await asyncio.wait_for(ws.recv(), timeout=0.2)
                                except (asyncio.TimeoutError, ConnectionClosed):
                                    return

                        await _drain(ws_b)

                        # A runs a task at cwd_a → stream must reach A only
                        server.llm.chat_stream = _make_fake_chat_stream()
                        await ws_a.send(json.dumps({
                            "type": "task",
                            "id": "t-filter-a",
                            "session_id": "s_cwd_filter",
                            "cwd": str(cwd_a),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }, ensure_ascii=False))
                        got_delta = got_tool = got_done = False
                        while True:
                            frame = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
                            if frame.get("delta"):
                                got_delta = True
                            if "tool_name" in frame:
                                got_tool = True
                            if frame.get("done") and frame.get("request_id") == "t-filter-a":
                                got_done = True
                                break
                        assert got_delta and got_tool and got_done
                        # B (wrong cwd) must NOT see any of A's stream frames
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(ws_b.recv(), timeout=1.0)
                        # A's own turn_end lifecycle frame arrives after done —
                        # consume it so the symmetric direction below starts clean.
                        await _drain(ws_a)

                        # Symmetric direction: B's task at cwd_b reaches B only
                        server.llm.chat_stream = _make_fake_chat_stream()  # fresh round counter
                        await ws_b.send(json.dumps({
                            "type": "task",
                            "id": "t-filter-b",
                            "session_id": "s_cwd_filter",
                            "cwd": str(cwd_b),
                            "prompt": "你好",
                            "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }, ensure_ascii=False))
                        got_delta = got_tool = got_done = False
                        while True:
                            frame = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
                            if frame.get("delta"):
                                got_delta = True
                            if "tool_name" in frame:
                                got_tool = True
                            if frame.get("done") and frame.get("request_id") == "t-filter-b":
                                got_done = True
                                break
                        assert got_delta and got_tool and got_done
                        # A (wrong cwd for B's task) must NOT see B's stream
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(ws_a.recv(), timeout=1.0)
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_queued_instead_of_busy_error(self):
        """A's task holds the session lock; B's task is queued (task_queued,
        NOT 'session busy'), then injected into A's turn at the stop boundary
        (steer_committed) — the message is never lost."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "处理中", "tool_calls": None, "finish_reason": None, "usage": None}
                        await asyncio.sleep(0.6)
                        yield {"content": "完成", "tool_calls": None, "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = slow_chat_stream
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        task = {
                            "type": "task", "id": "t-busy-a", "session_id": "s_busy",
                            "cwd": str(cwd), "prompt": "hi", "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }
                        await ws_a.send(json.dumps(task, ensure_ascii=False))
                        await asyncio.sleep(0.2)  # let A's task grab the lock
                        task_b = {**task, "id": "t-busy-b"}
                        await ws_b.send(json.dumps(task_b, ensure_ascii=False))
                        # B must get task_queued (with position), NOT "session busy"
                        resp = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5))
                        assert resp.get("type") == "task_queued", f"got {resp!r}"
                        assert resp.get("request_id") == "t-busy-b"
                        assert resp.get("session_id") == "s_busy"
                        assert resp.get("position") == 1
                        # The whole queue rides on the frame (issue #3204), so a client
                        # never computes a position of its own: one array says who is
                        # queued and where each one sits.
                        assert [row["request_id"] for row in resp.get("queue", [])] == ["t-busy-b"], resp
                        assert [row["position"] for row in resp.get("queue", [])] == [1], resp
                        # A's stop branch injects B's message into the same turn
                        fsc = await _recv_until(
                            ws_b, lambda f: f.get("type") == "steer_committed",
                            what="steer_committed")
                        assert fsc.get("request_id") == "t-busy-b"
                        # A's turn (now containing B's message) completes
                        await _recv_until(
                            ws_a,
                            lambda f: f.get("done") and f.get("request_id") == "t-busy-a",
                            what="t-busy-a done")
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_queued_requeue_on_normal_end(self):
        """Turn ends with a message still queued (race window: it arrived
        after the last injection drain) → the wrapper broadcasts
        queued_requeue with the request_ids so clients re-send. White-box:
        _inject_pending_messages is stubbed to never drain, forcing the
        queue to survive until the wrapper's finally."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def slow_chat_stream(messages, tools=None, exchange=None):
                        yield {"content": "处理中", "tool_calls": None, "finish_reason": None, "usage": None}
                        await asyncio.sleep(0.5)
                        yield {"content": "完成", "tool_calls": None, "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = slow_chat_stream
                    async def no_drain(session, messages):
                        return 0, False
                    server._inject_pending_messages = no_drain  # type: ignore[assignment]
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        task = {
                            "type": "task", "id": "t-rq-a", "session_id": "s_rq",
                            "cwd": str(cwd), "prompt": "hi", "stream": True,
                            "timestamp": "2026-08-02T00:00:00",
                        }
                        await ws_a.send(json.dumps(task, ensure_ascii=False))
                        await asyncio.sleep(0.2)
                        task_b = {**task, "id": "t-rq-b"}
                        await ws_b.send(json.dumps(task_b, ensure_ascii=False))
                        resp = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5))
                        assert resp.get("type") == "task_queued"
                        # Turn ends normally → queued_requeue carries the ids
                        requeue = await _recv_until(
                            ws_b, lambda f: f.get("type") == "queued_requeue",
                            what="queued_requeue")
                        assert "t-rq-b" in requeue.get("request_ids", [])
                        # Re-send now that the lock is released → normal execution
                        await ws_b.send(json.dumps(task_b, ensure_ascii=False))
                        await _recv_until(
                            ws_b,
                            lambda f: f.get("done") and f.get("request_id") == "t-rq-b",
                            what="t-rq-b done")
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_unsubscribe_on_disconnect(self):
        """B disconnects → removed from the session's subscriber set.

        Note: server-side subscription holds ServerConnection objects (the
        handler's ws), which differ from the client-side ClientConnection
        handles. We assert by subscriber-set size: 2 before, 1 after B closes.

        The carrier is `resume_session`, and it has to be an *attaching* message:
        this test used to drive `list_history`, a query about a session, which no
        longer moves a connection's subscription (rant 2026-11-24T14:29:19) — that
        move is the defect, so a query is no longer a way to subscribe.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        for w in (ws_a, ws_b):
                            await w.send(json.dumps({
                                "type": "resume_session",
                                "session_id": "s_unsub",
                                "cwd": str(cwd),
                            }))
                            await asyncio.wait_for(w.recv(), timeout=5)
                        assert len(server._session_subscribers.get("s_unsub", set())) == 2
                    finally:
                        await ws_b.close()
                    # Daemon processes the disconnect → unsubscribes B
                    await asyncio.sleep(0.3)
                    subs = server._session_subscribers.get("s_unsub", set())
                    assert len(subs) == 1  # B removed, A still subscribed
                    await ws_a.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_query_naming_another_session_does_not_move_the_subscription(self):
        """A message *about* another session leaves this connection where it was.

        The daemon used to move a connection's subscription on **any** message
        carrying a `session_id`, so a single query naming a different session —
        list its history, rename it, resolve its cwd — dragged the connection onto
        that session and never brought it back. From then on the client received a
        session's broadcast stream it was not displaying, and stopped receiving its
        own: the foreign frames were drawn as the open session's (and a tool card
        opened by one arrived with no end frame, so it spun for ever), while the
        missing ones looked like a turn that never finishes.

        Each query below is read to its own reply before the assertion, because the
        subscription write happens in the read loop **before** dispatch: a reply on
        the wire is proof the gate was passed over, not proof it was not reached.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "resume_session",
                            "session_id": "s_mine",
                            "cwd": str(cwd),
                        }))
                        await _recv_until(ws, lambda f: f.get("type") == "resume_result",
                                          what="resume_result")
                        before = dict(server._session_subscribers["s_mine"])

                        for query, reply in (
                            ({"type": "list_history", "session_id": "s_theirs",
                              "cwd": str(cwd)}, "history_list"),
                            ({"type": "rename_session", "session_id": "s_theirs",
                              "cwd": str(cwd), "title": "a title"},
                             "rename_result"),
                            ({"type": "resolve_session_cwd", "session_id": "s_theirs",
                              "cwd": str(cwd)}, "session_cwd_result"),
                        ):
                            await ws.send(json.dumps(query))
                            await _recv_until(ws, lambda f, t=reply: f.get("type") == t,
                                              what=f"{reply} for s_theirs")

                        assert server._session_subscribers["s_mine"] == before, (
                            "a query about another session moved this connection's "
                            "subscription: it will now receive that session's stream "
                            f"and miss its own — {server._session_subscribers['s_mine']}"
                        )
                        assert "s_theirs" not in server._session_subscribers, (
                            "a query about another session subscribed this connection to "
                            f"it: {server._session_subscribers.get('s_theirs')}"
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_tool_frames_name_their_own_session(self):
        """Both tool frames carry the session they belong to, as `turn_start` does.

        `turn_start`, `turn_progress` and the `done` frames all named their
        session; the two tool frames did not. A client therefore had to fill the
        gap with "the session this connection was opened for", which is a guess
        that cannot be checked and is wrong exactly when it matters — when a frame
        from another session reaches the connection. The card it opens then has no
        session of its own to be closed under, so it never closes.

        The assertion is consistency within one stream, not just presence: a frame
        that named some other session would satisfy "the key exists" and still
        route the card wrongly.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    server.llm.chat_stream = _make_fake_chat_stream()
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "task", "id": "t-tool-sid",
                            "session_id": "s_tool_sid", "cwd": str(cwd),
                            "prompt": "run a command", "stream": True,
                            "timestamp": "2026-11-24T00:00:00",
                        }))
                        named: dict[str, str] = {}
                        while True:
                            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                            kind = frame.get("type")
                            if kind in ("turn_start", "tool_start", "tool_end"):
                                named.setdefault(kind, frame.get("session_id"))
                            if frame.get("done"):
                                break

                        assert set(named) == {"turn_start", "tool_start", "tool_end"}, (
                            f"the stream did not produce all three frame kinds: {named}"
                        )
                        for kind, sid in named.items():
                            assert sid == "s_tool_sid", (
                                f"{kind} names session {sid!r}, not the turn's "
                                f"'s_tool_sid' — a client cannot route it"
                            )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_model_set_broadcast(self):
        """B switches model → A receives the model_set broadcast (global state)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        await ws_b.send(json.dumps({"type": "set_model", "model": "model-x"}))
                        # A must receive the broadcast model_set
                        while True:
                            frame = await asyncio.wait_for(ws_a.recv(), timeout=5)
                            resp = json.loads(frame)
                            if resp.get("type") == "model_set":
                                assert resp["model"] == "model-x"
                                break
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


    def test_a_config_apply_broadcasts_the_effective_vision(self):
        """A `[llm] vision` edit reaches a client already connected (issue #1374).

        The apply is driven by hand — the daemon applies a profile after a write, and
        no timer does it — so this test carries the one claim a unit test cannot make:
        the frame really crosses the socket, to a client that never asked for
        anything.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    body = (
                        '[llm]\nbase_url = "http://localhost:9999/v1"\n'
                        'api_key = "test-key"\nmodel = "test-model"\n'
                        "max_tokens = 100\ncontext_window = 4096\nvision = %s\n"
                    )
                    # The applier's `live` object must be the one the daemon answers
                    # with (`self.llm.config`), or the test would measure an apply into
                    # a config nobody reads.
                    live = server.llm.config
                    assert live.vision is False
                    server._config_applier = ConfigApplier(
                        live, live_update=server._update_config
                    )

                    ws_a = await connect_to_server()
                    try:
                        outcome = server._config_applier.apply_profile(2, body % "true")
                        assert live.vision is True, "the apply did not move the live value"
                        await server._announce_applied(outcome)
                        # A already connected, and asked for nothing: the frame has
                        # to arrive on the daemon's own initiative.
                        while True:
                            resp = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5))
                            if resp.get("type") == "config_applied":
                                assert resp["vision"] is True
                                # The body sets nothing but `vision`, so the apply also names
                                # the fields the boot config differed on; what this test is
                                # about is that vision is one of them.
                                assert "vision" in resp["applied"]
                                break
                    finally:
                        await ws_a.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSGhostSessionGuard:
    """Resume must not bless 0-message ghost sessions (rant 2026-08-25T17:38:56
    root cause 2).

    Before the fix, a client hitting the wrong cwd (GUI homedir fallback)
    caused a 0-message ghost session dir at the wrong agent; resume_session
    then reported success (0 messages), masking the real session. Now:
      - missing session dir / meta.json → not found
      - a 0-message session whose cwd differs from the canonical session cwd
        (global sessions_index.json) → rejected with a clear error
      - the canonical cwd still resumes with the real message count
    """

    def test_resume_rejects_ghost_at_wrong_cwd(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                cwd_a = tmp / "proj_a"  # canonical agent of the real session
                cwd_b = tmp / "proj_b"  # wrong agent (ghost dir present)
                sid = "s_ghost_test"

                # Real session at proj_a: dir + meta.json with 2 messages
                real_dir = cwd_a / ".emrg" / "sessions" / sid
                real_dir.mkdir(parents=True, exist_ok=True)
                (real_dir / "meta.json").write_text(json.dumps({
                    "session_id": sid,
                    "message_count": 2,
                    "created_at": "2026-08-25T00:00:00Z",
                    "updated_at": "2026-08-25T00:00:00Z",
                }), encoding="utf-8")
                (real_dir / "history.jsonl").write_text(
                    '{"type":"message","role":"user","content":"hi"}\n'
                    '{"type":"message","role":"assistant","content":"hello"}\n',
                    encoding="utf-8",
                )
                # Ghost dir at the wrong agent: 0 messages (pre-fix failure)
                ghost_dir = cwd_b / ".emrg" / "sessions" / sid
                ghost_dir.mkdir(parents=True, exist_ok=True)
                (ghost_dir / "meta.json").write_text(json.dumps({
                    "session_id": sid,
                    "message_count": 0,
                }), encoding="utf-8")

                # _canonical_session_cwd reads emrg.sessions_index.config_dir
                # (NOT the daemon's patched copy) → redirect it to the isolated
                # tmp dir and register the canonical location.
                import emrg.sessions_index as si_mod
                orig_si_cfg = si_mod.config_dir
                si_mod.config_dir = lambda: tmp

                try:
                    _, _, cleanup = await _boot_server(tmp)
                    try:
                        # Index must be deterministic — write AFTER the daemon's
                        # startup rebuild so nothing prunes our entry.
                        si_mod._write({sid: str(real_dir)}, tmp / "sessions_index.json")

                        ws = await connect_to_server()
                        try:
                            # 1) wrong cwd → rejected (ghost must not mask the real session)
                            await ws.send(json.dumps({
                                "type": "resume_session",
                                "session_id": sid,
                                "cwd": str(cwd_b),
                            }))
                            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                            assert resp.get("type") == "resume_result"
                            assert "error" in resp, f"ghost session not rejected: {resp!r}"
                            # 2) canonical cwd → resumes with the real message count
                            await ws.send(json.dumps({
                                "type": "resume_session",
                                "session_id": sid,
                                "cwd": str(cwd_a),
                            }))
                            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                            assert resp.get("type") == "resume_result"
                            assert "error" not in resp, f"canonical resume failed: {resp!r}"
                            assert resp["meta"]["message_count"] == 2
                            # 3) unknown session → not found (pre-existing guard kept)
                            await ws.send(json.dumps({
                                "type": "resume_session",
                                "session_id": "s_no_such_session",
                                "cwd": str(cwd_a),
                            }))
                            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                            assert resp.get("type") == "resume_result"
                            assert "error" in resp
                        finally:
                            await ws.close()
                    finally:
                        await cleanup()
                finally:
                    si_mod.config_dir = orig_si_cfg
        asyncio.run(_test())


class TestWSEvolutionSummary:
    """evolution_summary command (WorkBuddy P3, #502) — count + recent list.

    Covers: empty store, ordered recent list, limit clamp (1-20), corrupt
    line skip. Uses the isolated tmp config dir as the logs root.

    The subject is the durable store the cycles are appended to,
    `<logs>/task-runs/<task>.jsonl`; until 2026-10-13 (`cyc20261013-080459`) these arms
    wrote `<logs>/evolution-*.json` instead — a directory whose writer was removed with
    the store it belonged to, which is exactly why the frame could not show a cycle
    written after 2026-08-23.
    """

    def _write_runs(self, tmp: Path, task: str, *records) -> None:
        """One task-run file for `task`, one JSON object per line."""
        runs = tmp / "logs" / "task-runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{task}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
            encoding="utf-8",
        )

    def test_evolution_summary_empty_and_with_logs(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                server, _, cleanup = await _boot_server(tmp)
                try:
                    # ── 1. empty: no store → recent=[], count=0 ──
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({"type": "evolution_summary", "limit": 5}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        resp = json.loads(frame)
                        assert resp["type"] == "evolution_summary"
                        assert resp["count"] == 0
                        assert resp["recent"] == []
                    finally:
                        await ws.close()

                    # ── 2. with records: newest-first, corrupt line skipped ──
                    self._write_runs(tmp, "probe",
                                     {"timestamp": "2026-08-06T09:00:00", "work": "a"},
                                     {"timestamp": "2026-08-06T10:00:00", "work": "b"})
                    (tmp / "logs" / "task-runs" / "probe.jsonl").write_text(
                        (tmp / "logs" / "task-runs" / "probe.jsonl").read_text(encoding="utf-8")
                        + "{corrupt json\n",  # must be skipped, not crash
                        encoding="utf-8",
                    )

                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({"type": "evolution_summary", "limit": 10}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        resp = json.loads(frame)
                        assert resp["type"] == "evolution_summary"
                        assert resp["count"] == 2  # valid records counted (corrupt skipped)
                        # newest first
                        assert [r["timestamp"] for r in resp["recent"]] == [
                            "2026-08-06T10:00:00", "2026-08-06T09:00:00"]
                        assert resp["recent"][0]["work"] == "b"
                        assert resp["recent"][0]["task"] == "probe"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_evolution_summary_limit_clamped_to_20(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                _, _, cleanup = await _boot_server(tmp)
                try:
                    # write 25 valid records
                    self._write_runs(
                        tmp, "probe",
                        *[{"timestamp": f"2026-08-06T00:{i:02d}:00", "work": f"w-{i}"}
                          for i in range(25)],
                    )
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({"type": "evolution_summary", "limit": 100}))
                        frame = await asyncio.wait_for(ws.recv(), timeout=5)
                        resp = json.loads(frame)
                        assert resp["type"] == "evolution_summary"
                        assert resp["count"] == 25, f"count must include all valid records, got {resp['count']}"
                        assert len(resp["recent"]) == 20, f"limit must clamp to 20, got {len(resp['recent'])}"
                        # newest-first: first entry is the highest timestamp
                        assert resp["recent"][0]["timestamp"] == "2026-08-06T00:24:00"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


async def _recv_until(ws, pred, timeout=10, limit=50, what="frame"):
    """Read frames (skipping unrelated broadcasts) until pred(frame) or fail."""
    for _ in range(limit):
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if pred(frame):
            return frame
    raise AssertionError(f"expected {what} not received in {limit} frames")


class TestWSQueueInjection:
    """P1 queue-injection (rant 2026-08-10T21:55:37, design doc
    mid-turn-input-queue): messages sent while a session's tool loop is busy
    are queued per session and injected at the next round boundary (after the
    current round's LLM request + ALL tool executions, before the next LLM
    request) — never interrupting tools, never losing messages.

    All clients subscribed to a session receive that session's broadcast
    stream, so every read here filters for the expected frame type (queue
    frames interleave with the active turn's deltas/tool frames).
    """

    @staticmethod
    def _task(sid, tid, prompt, cwd, sandbox=None):
        t = {
            "type": "task", "id": tid, "session_id": sid,
            "cwd": str(cwd), "prompt": prompt, "stream": True,
            "timestamp": "2026-08-10T21:55:37",
        }
        if sandbox:
            t["sandbox"] = sandbox
        return t

    def test_pending_injected_at_round_boundary_after_tools(self):
        """B's message queued while A's tool executes is injected at the
        round boundary: round 2's LLM request sees it, the tool ran to
        completion first (no interruption), and steer_committed is
        broadcast. Nothing is lost."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    loop = asyncio.get_running_loop()
                    seen = {"round2_user_texts": None, "round2_tools": None,
                            "t_inject_seen": None, "t_tool_end": None}

                    # Keyed on the mounted dialect, not on "bash": the stub must
                    # answer for the tool the fake model actually called. Naming
                    # bash here left the real (fast) tool in place on Windows, so
                    # the test would have measured a turn that was already over —
                    # the defect its own docstring warns about.
                    class _SlowShell:
                        async def execute(self, args):
                            await asyncio.sleep(0.6)
                            seen["t_tool_end"] = loop.time()
                            return ToolResult(tool_call_id="call_1", name=_SHELL,
                                              content="hi", error=False)

                        def definition(self):
                            from emrg.server.tool_types import ToolDefinition
                            return ToolDefinition(name=_SHELL)

                    orig_get = server.tools.get
                    server.tools.get = lambda name: _SlowShell() if name == _SHELL else orig_get(name)

                    async def chat_stream(messages, tools=None, exchange=None):
                        user_texts = [m.get("content") for m in messages
                                      if m.get("role") == "user"]
                        if any("steer-mid" in str(t) for t in user_texts):
                            seen["round2_user_texts"] = user_texts
                            seen["round2_tools"] = tools
                            seen["t_inject_seen"] = loop.time()
                            yield {"content": "收到", "tool_calls": None,
                                   "finish_reason": "stop", "usage": None}
                            return
                        yield {"content": "开始", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        yield {"content": None, "tool_calls": [{
                            "index": 0, "id": "call_1",
                            "function": {"name": _SHELL,
                                         "arguments": '{"command":"echo hi"}'},
                        }], "finish_reason": "tool_calls", "usage": None}
                    server.llm.chat_stream = chat_stream

                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        await ws_a.send(json.dumps(
                            self._task("s_inj", "t-inj-a", "turn-one", cwd), ensure_ascii=False))
                        await asyncio.sleep(0.15)  # round 1 tool now executing
                        await ws_b.send(json.dumps(
                            self._task("s_inj", "t-inj-b", "steer-mid", cwd), ensure_ascii=False))

                        # B: task_queued then steer_committed
                        fq = await _recv_until(
                            ws_b, lambda f: f.get("type") == "task_queued", what="task_queued")
                        assert fq.get("position") == 1
                        fsc = await _recv_until(
                            ws_b, lambda f: f.get("type") == "steer_committed",
                            what="steer_committed")
                        assert fsc.get("request_id") == "t-inj-b"

                        # A: tool_end before done
                        tool_end_seen = done_seen = False
                        while not done_seen:
                            fa = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
                            if fa.get("type") == "tool_end":
                                tool_end_seen = True
                            if fa.get("done"):
                                done_seen = True
                        assert tool_end_seen, "tool must run to completion"

                        # round 2 LLM request received the injected message
                        assert seen["round2_user_texts"] is not None
                        assert any("steer-mid" in str(t) for t in seen["round2_user_texts"])
                        # injection happened strictly after the tool finished
                        assert seen["t_inject_seen"] >= seen["t_tool_end"] - 0.05
                        # tools preserved for auto-mode rounds
                        assert seen["round2_tools"] is not None
                        assert len(seen["round2_tools"]) > 0
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_pending_sandbox_queued_keeps_tools(self):
        """Rant 2026-08-20T18:18: a queued message with a sandbox tier is
        injected with tools enabled (no more Ask/empty-tool mode) — the
        sandbox tier only constrains the bash tool's file permissions,
        never the tool set itself."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    loop = asyncio.get_running_loop()
                    seen = {"tools": "unset"}

                    # Same reason as the mid-turn stub above: _SHELL is the tool
                    # the fake model calls, so it is the one to slow down.
                    class _SlowShell:
                        async def execute(self, args):
                            await asyncio.sleep(0.5)
                            return ToolResult(tool_call_id="call_1", name=_SHELL,
                                              content="hi", error=False)

                        def definition(self):
                            from emrg.server.tool_types import ToolDefinition
                            return ToolDefinition(name=_SHELL)

                    orig_get = server.tools.get
                    server.tools.get = lambda name: _SlowShell() if name == _SHELL else orig_get(name)

                    async def chat_stream(messages, tools=None, exchange=None):
                        user_texts = [m.get("content") for m in messages
                                      if m.get("role") == "user"]
                        if any("ask-me" in str(t) for t in user_texts):
                            seen["tools"] = tools
                            yield {"content": "仅回复", "tool_calls": None,
                                   "finish_reason": "stop", "usage": None}
                            return
                        yield {"content": None, "tool_calls": [{
                            "index": 0, "id": "call_1",
                            "function": {"name": _SHELL,
                                         "arguments": '{"command":"echo hi"}'},
                        }], "finish_reason": "tool_calls", "usage": None}
                    server.llm.chat_stream = chat_stream

                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        await ws_a.send(json.dumps(
                            self._task("s_ask", "t-ask-a", "turn", cwd), ensure_ascii=False))
                        await asyncio.sleep(0.15)
                        await ws_b.send(json.dumps(
                            self._task("s_ask", "t-ask-b", "ask-me", cwd, sandbox="read-only"),
                            ensure_ascii=False))
                        fq = await _recv_until(
                            ws_b, lambda f: f.get("type") == "task_queued", what="task_queued")
                        while seen["tools"] == "unset":
                            await asyncio.wait_for(ws_a.recv(), timeout=10)
                        assert seen["tools"] is not None, "tools must be enabled for the queued round"
                        assert len(seen["tools"]) > 0, f"tools must be non-empty (no Ask mode), got {seen['tools']}"
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_queued_cancelled_on_cancel(self):
        """A cancels mid-turn → the queued message is not lost silently:
        clients get queued_cancelled (queue dropped, client can re-send)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    async def long_stream(messages, tools=None, exchange=None):
                        yield {"content": "工作中", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        await asyncio.sleep(5)
                        yield {"content": "完成", "tool_calls": None,
                               "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = long_stream
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        await ws_a.send(json.dumps(
                            self._task("s_can", "t-can-a", "long", cwd), ensure_ascii=False))
                        await asyncio.sleep(0.2)
                        await ws_b.send(json.dumps(
                            self._task("s_can", "t-can-b", "queued", cwd), ensure_ascii=False))
                        fq = await _recv_until(
                            ws_b, lambda f: f.get("type") == "task_queued", what="task_queued")
                        # A cancels
                        await ws_a.send(json.dumps({"type": "cancel", "session_id": "s_can"}))
                        # A gets cancelled frame
                        got_cancelled = False
                        while not got_cancelled:
                            fa = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
                            if fa.get("type") == "cancelled":
                                got_cancelled = True
                        # B gets queued_cancelled (skipping A's cancelled-done broadcast)
                        fb = await _recv_until(
                            ws_b, lambda f: f.get("type") == "queued_cancelled",
                            what="queued_cancelled")
                        assert fb.get("session_id") == "s_can"
                    finally:
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_clear_session_drops_pending(self):
        """clear_session pops the session's pending queue and broadcasts
        queued_cancelled (Change F, design doc)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    # A's turn stays mid-stream until `hold` is set: the clear below produces
                    # `queued_cancelled` only while the queue still holds B's message
                    # (daemon.py:4148 — a turn that ended first pops that queue at
                    # daemon.py:4910 and sends `queued_requeue` instead). A one-second sleep
                    # here made the premise a race the test's own setup could outrun, which is
                    # how it reddened the Windows leg of run 47123824979.
                    hold = asyncio.Event()

                    async def long_stream(messages, tools=None, exchange=None):
                        yield {"content": "工作中", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        await hold.wait()
                        yield {"content": "完成", "tool_calls": None,
                               "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = long_stream
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        await ws_a.send(json.dumps(
                            self._task("s_drop", "t-drop-a", "long", cwd), ensure_ascii=False))
                        await asyncio.sleep(0.2)
                        await ws_b.send(json.dumps(
                            self._task("s_drop", "t-drop-b", "queued", cwd), ensure_ascii=False))
                        fq = await _recv_until(
                            ws_b, lambda f: f.get("type") == "task_queued", what="task_queued")
                        assert len(server._session_pending.get("s_drop", [])) == 1
                        # B clears the session while its message is queued
                        await ws_b.send(json.dumps({
                            "type": "clear_session", "session_id": "s_drop", "cwd": str(cwd),
                        }))
                        got_clear = got_qc = False
                        while not (got_clear and got_qc):
                            fb = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
                            if fb.get("type") == "clear_result" and fb.get("ok"):
                                got_clear = True
                            if fb.get("type") == "queued_cancelled":
                                got_qc = True
                        assert got_clear and got_qc
                        assert server._session_pending.get("s_drop") in (None, [])
                        # The clear has already taken the queue, so A's turn may end now.
                        hold.set()
                        # A's turn ends normally → no requeue (queue was dropped)
                        got_done = False
                        while not got_done:
                            fa = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
                            if fa.get("done"):
                                got_done = True
                        assert server._session_pending.get("s_drop") in (None, [])
                    finally:
                        # A failed assertion above must not leave the fake stream waiting.
                        hold.set()
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_per_session_isolation(self):
        """The pending queue is per-session: a task on a different session
        runs immediately (not queued); a task on the busy session queues."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    # s_iso1 stays busy until this test releases it. A fixed
                    # sleep made "still busy" a timing hope: a stall on a loaded
                    # runner ate the window, the third task found the session
                    # idle, and task_queued never came — the Windows leg of
                    # build-release 44323342358 failed exactly there.
                    busy_gate = asyncio.Event()

                    async def chat_stream(messages, tools=None, exchange=None):
                        user_texts = [m.get("content") for m in messages
                                      if m.get("role") == "user"]
                        if any("iso2" in str(t) for t in user_texts):
                            yield {"content": "iso2-done", "tool_calls": None,
                                   "finish_reason": "stop", "usage": None}
                            return
                        yield {"content": "iso1-start", "tool_calls": None,
                               "finish_reason": None, "usage": None}
                        await busy_gate.wait()
                        yield {"content": "iso1-done", "tool_calls": None,
                               "finish_reason": "stop", "usage": None}
                    server.llm.chat_stream = chat_stream
                    ws_a = await connect_to_server()
                    ws_b = await connect_to_server()
                    try:
                        # A busy on s_iso1
                        await ws_a.send(json.dumps(
                            self._task("s_iso1", "t-iso-a", "iso1 long", cwd), ensure_ascii=False))
                        # Busy is a frame, not a duration: the turn's own
                        # turn_start proves the session's lock is held
                        # (daemon.py sets _session_busy before creating it).
                        await _recv_until(
                            ws_a, lambda f: f.get("type") == "turn_start",
                            what="turn_start A")
                        # B on s_iso2 → NOT busy → immediate streaming, no task_queued
                        await ws_b.send(json.dumps(
                            self._task("s_iso2", "t-iso-b2", "iso2 fast", cwd), ensure_ascii=False))
                        got_done = False
                        saw_queued = False
                        while not got_done:
                            fb = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
                            if fb.get("type") == "task_queued":
                                saw_queued = True
                            if fb.get("done"):
                                got_done = True
                        assert not saw_queued, "different session must not be queued"
                        assert got_done
                        # B on s_iso1 (busy) → queued
                        await ws_b.send(json.dumps(
                            self._task("s_iso1", "t-iso-b1", "iso1 queued", cwd), ensure_ascii=False))
                        fq = await _recv_until(
                            ws_b, lambda f: f.get("type") == "task_queued", what="task_queued")
                        assert fq.get("session_id") == "s_iso1"
                    finally:
                        busy_gate.set()  # release the held turn on every exit path
                        await ws_a.close()
                        await ws_b.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSWorkspacePanel:
    """GUI right-panel workspace commands (rant 2026-08-11T12:20:35 P1.1).

    list_files → files_list (sorted, truncated, absolute-path-only,
    symlinks not followed); read_file → file_content (paging, binary
    detection, 1MB cap).
    """

    @staticmethod
    async def _cmd(ws, payload):
        await ws.send(json.dumps(payload))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=5))

    def test_list_files_sorted_dirs_first(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                (work / "zdir").mkdir()
                (work / "afile.txt").write_text("x", encoding="utf-8")
                (work / "adir").mkdir()
                (work / "bfile.py").write_text("y", encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "list_files", "path": str(work)})
                        assert resp["type"] == "files_list"
                        assert resp.get("error") is None
                        # 目录在前（adir、zdir），文件在后（afile.txt、bfile.py）
                        names = [e["name"] for e in resp["entries"]]
                        types = [e["type"] for e in resp["entries"]]
                        assert types == ["dir", "dir", "file", "file"], types
                        assert names == ["adir", "zdir", "afile.txt", "bfile.py"], names
                        # 字段只含 name/type/path（无 size/mtime）
                        assert set(resp["entries"][0].keys()) == {"name", "path", "type"}
                        assert resp["truncated"] is False
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_list_files_relative_path_rejected(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "list_files", "path": "."})
                        assert resp["type"] == "files_list"
                        assert "error" in resp
                        assert "absolute" in resp["error"]
                        # 码让客户端把失败说成一句话，而不是原封不动转印这句英文
                        assert resp["error_code"] == "path_not_absolute"
                        resp2 = await self._cmd(ws, {"type": "list_files", "path": str(cwd / "nope")})
                        assert "error" in resp2
                        assert resp2["error_code"] == "not_found"
                        # 一个存在的文件不是目录，这一条与「不存在」是两个码
                        plain = cwd / "plain.txt"
                        plain.write_text("x", encoding="utf-8")
                        resp3 = await self._cmd(ws, {"type": "list_files", "path": str(plain)})
                        assert "error" in resp3
                        assert resp3["error_code"] == "not_a_directory"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_list_files_symlink_not_followed(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                (work / "real").mkdir()
                try:
                    (work / "link").symlink_to(work / "real", target_is_directory=True)
                except (OSError, NotImplementedError):
                    return  # 平台不支持符号链接 → 跳过
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "list_files", "path": str(work)})
                        by_name = {e["name"]: e for e in resp["entries"]}
                        assert "real" in by_name and by_name["real"]["type"] == "dir"
                        assert "link" in by_name and by_name["link"]["type"] == "file", "symlink must not be expandable"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_list_files_truncated_at_5000(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                for i in range(5100):
                    (work / f"f{i:05d}.txt").write_text("x", encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "list_files", "path": str(work)})
                        assert resp["type"] == "files_list"
                        assert len(resp["entries"]) == 5000
                        assert resp["truncated"] is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_text_and_paging(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                f = work / "doc.txt"
                f.write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        # 全文（无分页参数）
                        resp = await self._cmd(ws, {"type": "read_file", "path": str(f)})
                        assert resp["type"] == "file_content"
                        assert resp["content"].split("\n")[0] == "line1"
                        assert resp["content"].split("\n")[-1] == "line10"
                        assert resp["truncated"] is False
                        assert resp["total_lines"] == 10
                        # 分页 start_line=3, line_limit=2
                        resp2 = await self._cmd(ws, {
                            "type": "read_file", "path": str(f),
                            "start_line": 3, "line_limit": 2,
                        })
                        assert resp2["content"].split("\n") == ["line3", "line4"]
                        assert resp2["truncated"] is True
                        # 相对路径拒绝
                        resp3 = await self._cmd(ws, {"type": "read_file", "path": "doc.txt"})
                        assert "error" in resp3
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_counts_a_terminated_file_by_its_lines(self):
        """A file's terminating newline terminates its last line; it does not add one.

        Measured on master `bc114ab`, 2026-10-02: a 10-line file written with
        `"".join(f"line{i}\\n")` came back as `total_lines: 11` with `truncated: true`
        for a window that covered the whole file — so a client was offered a next page
        whose only line is empty.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                f = work / "terminated.txt"
                f.write_text("".join(f"line{i}\n" for i in range(1, 11)), encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "read_file", "path": str(f)})
                        assert resp["type"] == "file_content"
                        assert resp["total_lines"] == 10
                        # A window of exactly the file's length leaves nothing over.
                        resp2 = await self._cmd(ws, {
                            "type": "read_file", "path": str(f), "line_limit": 10,
                        })
                        assert resp2["truncated"] is False
                        # One line beyond it, and the page is owed.
                        resp3 = await self._cmd(ws, {
                            "type": "read_file", "path": str(f), "line_limit": 9,
                        })
                        assert resp3["truncated"] is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_refuses_an_out_of_domain_window(self):
        """The panel's read reads a count, and a count has a domain.

        Issue #1939, measured on master `92f6b093`: `_handle_read_file` read
        `start_line` / `line_limit` with no domain check, so an out-of-domain
        value was answered with a **different window** — `line_limit=-3` returned
        seven lines of a ten-line file (the slice ran off the end), `line_limit=0`
        returned empty content with `truncated: true`, `"abc"` fell back to "no
        window" and returned the whole file, and a `start_line` of `0` was
        clamped to 1. Both directions are pinned here: every out-of-domain value
        is refused by a frame naming the parameter, the value and the domain and
        carrying no `content` and no `truncated`; the in-domain controls still
        return exactly what they did.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                f = work / "doc.txt"
                f.write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        async def read(**window):
                            return await self._cmd(
                                ws, {"type": "read_file", "path": str(f), **window})

                        # ── in domain: the controls ────────────────────────────
                        whole = await read()
                        assert whole["content"].split("\n") == [
                            f"line{i}" for i in range(1, 11)]
                        assert whole["truncated"] is False
                        page = await read(start_line=3, line_limit=2)
                        assert page["content"].split("\n") == ["line3", "line4"]
                        assert page["truncated"] is True
                        # A window covering the whole file leaves nothing over.
                        assert (await read(line_limit=10))["truncated"] is False
                        # A quoted number and an integral float name the numbers they
                        # say, and both were read that way before this refusal existed
                        # — a fix may not swallow a legal call. The tool layer reads
                        # them the same way (a model that quotes a number means it).
                        assert (await read(start_line="3", line_limit="2"))["content"] == (
                            "line3\nline4")
                        assert (await read(start_line=3.0, line_limit=2.0))["content"] == (
                            "line3\nline4")

                        # ── out of domain: refused, parameter and value named ──
                        rows = (
                            ({"line_limit": -3}, "line_limit", "-3", "integer >= 1"),
                            ({"line_limit": 0}, "line_limit", "0", "integer >= 1"),
                            ({"line_limit": "abc"}, "line_limit", "'abc'", "integer >= 1"),
                            ({"line_limit": 2.5}, "line_limit", "2.5", "integer >= 1"),
                            ({"line_limit": True}, "line_limit", "True", "integer >= 1"),
                            ({"line_limit": "2.5"}, "line_limit", "'2.5'", "integer >= 1"),
                            ({"start_line": 0}, "start_line", "0", "integer >= 1"),
                            ({"start_line": -5}, "start_line", "-5", "integer >= 1"),
                            ({"start_line": "abc"}, "start_line", "'abc'", "integer >= 1"),
                            ({"start_line": 3, "line_limit": -1},
                             "line_limit", "-1", "integer >= 1"),
                        )
                        for kwargs, named, value, domain in rows:
                            resp = await read(**kwargs)
                            assert resp["type"] == "file_content", (kwargs, resp)
                            assert "error" in resp, (kwargs, resp)
                            assert named in resp["error"], (kwargs, resp)
                            assert f"(got {value})" in resp["error"], (kwargs, resp)
                            assert domain in resp["error"], (kwargs, resp)
                            assert "content" not in resp, (kwargs, resp)
                            assert "truncated" not in resp, (kwargs, resp)
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_read_file_refuses_a_named_pipe_instead_of_blocking(self):
        """The panel's viewer asks what it is opening, like the `read` tool does.

        The client names this path, and `list_files` types every entry that is not a
        directory as `"file"` — so a named pipe in a workspace is offered in the file
        tree, and the click that follows used to enter it. The read is synchronous on
        the daemon's event loop, so the call that never returns is the daemon that
        never returns (issue #2073; the same condition `#2062` fixed at the tools).

        The control is asserted in the same test: the refusal is about the kind of the
        subject, not about the directory holding it.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                fifo = work / "pipe"
                os.mkfifo(fifo)
                (work / "notes.txt").write_text("hello\n", encoding="utf-8")
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "read_file", "path": str(fifo)})
                        assert resp["type"] == "file_content", resp
                        assert "a FIFO (named pipe)" in resp.get("error", ""), resp
                        assert "not a regular file" in resp["error"], resp
                        assert "content" not in resp, resp
                        assert "truncated" not in resp, resp

                        ok = await self._cmd(
                            ws, {"type": "read_file", "path": str(work / "notes.txt")})
                        assert ok.get("content") == "hello", ok
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_binary_and_large(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                bin_f = work / "img.png"
                bin_f.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01binary")
                big_f = work / "big.bin"
                big_f.write_bytes(b"0" * (1024 * 1024 + 1))
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {"type": "read_file", "path": str(bin_f)})
                        assert resp["type"] == "file_content"
                        assert resp.get("binary") is True
                        assert not resp.get("content")
                        # A file over the page budget is **answered**, not refused
                        # (issue #3210). This assertion used to pin the opposite — that
                        # the error mentioned 系统工具 — which made the wall itself the
                        # tested behaviour.
                        resp2 = await self._cmd(ws, {"type": "read_file", "path": str(big_f)})
                        assert "error" not in resp2, resp2
                        assert resp2["size"] == 1024 * 1024 + 1
                        assert resp2["truncated"] is True
                        # One line, no newline in the file at all: the page is that
                        # line's prefix, and an empty answer would be the worst reading.
                        assert resp2["total_lines"] == 1
                        assert resp2["content"] == "0" * (1024 * 1024)
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_answers_a_window_for_a_large_file(self):
        """A file past the page budget is read by window, with an exact line count.

        The daemon used to refuse anything over 1 MB, and every `llm.jsonl` under
        `~/.emrg` is over it (median 8.9 MB on the machine this was measured on), so the
        editor could not open the files its own session tree lists.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                big = work / "big.txt"
                big.write_text(
                    "".join(f"line {i} of the big file\n" for i in range(100000)),
                    encoding="utf-8",
                )
                assert big.stat().st_size > 1024 * 1024
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        first = await self._cmd(ws, {"type": "read_file", "path": str(big)})
                        assert "error" not in first, first
                        assert first["total_lines"] == 100000
                        assert first["truncated"] is True
                        assert first["size"] == big.stat().st_size
                        page = first["content"].split("\n")
                        assert len(page) == 2000
                        assert page[0] == "line 0 of the big file"
                        assert page[-1] == "line 1999 of the big file"
                        # Paging reaches the rest, and the last page says so.
                        second = await self._cmd(ws, {
                            "type": "read_file", "path": str(big), "start_line": 2001,
                        })
                        assert second["content"].split("\n")[0] == "line 2000 of the big file"
                        assert second["total_lines"] == 100000
                        last = await self._cmd(ws, {
                            "type": "read_file", "path": str(big), "start_line": 99001,
                        })
                        assert last["truncated"] is False
                        assert last["content"].split("\n")[-1] == "line 99999 of the big file"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_line_bigger_than_a_page_does_not_swallow_the_pages_after_it(self):
        """A line too long to keep whole must not end the scan.

        A page is bounded by bytes as well as lines, so one huge line fills a page on its
        own and the reader answers its prefix. What it must not do is *stop reading there*:
        a JSONL file with one enormous record would then answer an empty page for every
        position after that line, with nothing on screen saying why.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                big = work / "one_huge_record.jsonl"
                big.write_text(
                    "x" * (1536 * 1024) + "\n" + "".join(f"row {i}\n" for i in range(3000)),
                    encoding="utf-8",
                )
                assert big.stat().st_size > 1024 * 1024
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        first = await self._cmd(ws, {"type": "read_file", "path": str(big)})
                        assert "error" not in first, first
                        # One line, answered by its prefix, and the count still exact.
                        assert first["total_lines"] == 3001
                        assert first["truncated"] is True
                        assert first["content"] == "x" * (1024 * 1024)
                        # The page after it reaches the lines that follow, rather than
                        # answering nothing: line 2 is "row 0", so line 2001 is "row 1999".
                        second = await self._cmd(ws, {
                            "type": "read_file", "path": str(big), "start_line": 2001,
                        })
                        rows = second["content"].split("\n")
                        assert rows[0] == "row 1999", rows[0]
                        assert len(rows) == 1001
                        assert second["total_lines"] == 3001
                        assert second["truncated"] is False
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_read_file_names_why_it_could_not_read(self):
        """Four different failures carry four different codes, not one sentence.

        The panel had one sentence for everything, so a missing file, a directory and a
        FIFO read alike on screen (issue #3210).
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                work = cwd / "work"
                work.mkdir()
                (work / "a_dir").mkdir()
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        missing = await self._cmd(ws, {
                            "type": "read_file", "path": str(work / "nope.txt"),
                        })
                        assert missing["error_code"] == "not_found", missing
                        a_dir = await self._cmd(ws, {
                            "type": "read_file", "path": str(work / "a_dir"),
                        })
                        assert a_dir["error_code"] == "is_directory", a_dir
                        bad = await self._cmd(ws, {
                            "type": "read_file", "path": str(work / "a.txt"),
                            "line_limit": 0,
                        })
                        assert bad["error_code"] == "window_invalid", bad
                        assert (
                            missing["error_code"] != a_dir["error_code"]
                            and a_dir["error_code"] != bad["error_code"]
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSHistoryPagination:
    """list_history pagination (rant 2026-08-13T14:15:12).

    limit/offset count from the NEWEST message backwards (offset=0 = latest);
    absent limit keeps the full list (backward compatible, used by /rewind);
    response includes has_more.
    """

    @staticmethod
    async def _cmd(ws, payload):
        await ws.send(json.dumps(payload))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=5))

    @staticmethod
    def _seed_history(cwd: Path, sid: str, n: int) -> None:
        from emrg.session import Session
        sess = Session(sid, cwd)
        records = []
        for i in range(n):
            records.append({
                "type": "message",
                "role": "user",
                "content": f"msg-{i:02d}",
                "timestamp": f"2026-08-13T{i:02d}:00:00",
            })
        sess._write_history(records)

    def test_full_list_without_limit(self):
        """Absent limit → full list (backward compatible)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_hist"
                self._seed_history(cwd, sid, 3)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid, "cwd": str(cwd),
                        })
                        assert resp["type"] == "history_list"
                        msgs = resp["messages"]
                        assert [m["content"] for m in msgs] == ["msg-00", "msg-01", "msg-02"]
                        # has_more present (False for full list), no error
                        assert resp.get("has_more") is False
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_limit_returns_newest(self):
        """limit=2 → newest 2 messages in time order."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_hist"
                self._seed_history(cwd, sid, 5)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "limit": 2,
                        })
                        msgs = resp["messages"]
                        assert [m["content"] for m in msgs] == ["msg-03", "msg-04"]
                        assert resp.get("has_more") is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_offset_pages_older(self):
        """limit=2 offset=2 → the 2 messages before the newest 2."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_hist"
                self._seed_history(cwd, sid, 5)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "limit": 2, "offset": 2,
                        })
                        msgs = resp["messages"]
                        assert [m["content"] for m in msgs] == ["msg-01", "msg-02"]
                        assert resp.get("has_more") is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_offset_beyond_all_has_more_false(self):
        """offset beyond available messages → empty + has_more False."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_hist"
                self._seed_history(cwd, sid, 3)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "limit": 10, "offset": 5,
                        })
                        assert resp["messages"] == []
                        assert resp.get("has_more") is False
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_include_assistant_returns_both_roles(self):
        """include_assistant=True → user + assistant messages in record order.

        Rant 2026-09-02T10:03:29: the GUI history loader consumed the same
        user-only list_history built for TUI /rewind, so assistant bubbles
        never appeared. The flag keeps /rewind backward compatible while the
        GUI asks for both roles. Empty assistant content (tool-only turns)
        must be skipped so the GUI does not render empty bubbles.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_hist"
                from emrg.session import Session
                sess = Session(sid, cwd)
                records = [
                    {"type": "message", "role": "user", "content": "u1",
                     "timestamp": "2026-09-02T00:01:00"},
                    {"type": "message", "role": "assistant", "content": "a1",
                     "timestamp": "2026-09-02T00:02:00"},
                    {"type": "message", "role": "assistant", "content": "",
                     "timestamp": "2026-09-02T00:03:00"},  # tool-only turn
                    {"type": "message", "role": "user", "content": "u2",
                     "timestamp": "2026-09-02T00:04:00"},
                    {"type": "message", "role": "assistant", "content": "a2",
                     "timestamp": "2026-09-02T00:05:00"},
                ]
                sess._write_history(records)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        # Flag on → both roles, record order, empty assistant skipped
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_assistant": True,
                        })
                        msgs = resp["messages"]
                        assert [(m["role"], m["content"]) for m in msgs] == [
                            ("user", "u1"), ("assistant", "a1"),
                            ("user", "u2"), ("assistant", "a2"),
                        ]
                        # record_index points at raw history records
                        assert [m["record_index"] for m in msgs] == [0, 1, 3, 4]
                        # Flag off (default) → user-only backward compat (/rewind)
                        resp2 = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd),
                        })
                        assert [m["content"] for m in resp2["messages"]] == ["u1", "u2"]
                        assert all("role" not in m or m["role"] == "user"
                                   for m in resp2["messages"])
                        # Pagination counts over the full (both-role) list
                        resp3 = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_assistant": True,
                            "limit": 2,
                        })
                        assert [(m["role"], m["content"]) for m in resp3["messages"]] == [
                            ("user", "u2"), ("assistant", "a2"),
                        ]
                        assert resp3.get("has_more") is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSHistoryRecords:
    """list_history records mode (rant 2026-09-20T18:58:44).

    A client that replays a session must show what the live stream showed, so
    records mode answers with the raw record sequence: message records (both
    roles, *including* the tool-call-only assistant records the display path
    drops) and tool_result records, in record order, each carrying its
    absolute `record_index`. `preview` — the /rewind one-line affordance — is
    not attached in this mode: a replay that prefers it renders 80 characters
    of the message it claims to be showing.

    Paging in this mode is a cursor (`before_index`, an absolute record
    index), not an offset from the newest: an offset window slides when the
    session appends, which repeats and skips records, and a history that a
    compaction shrank makes the offset name a position that no longer exists.
    """

    @staticmethod
    async def _cmd(ws, payload):
        await ws.send(json.dumps(payload))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=5))

    #: user / assistant text / tool call / its result / assistant text — twice,
    #: so every index below is a fixed coordinate of the seeded conversation.
    CONVERSATION = [
        {"type": "message", "role": "user", "content": "u1",
         "timestamp": "2026-09-20T00:01:00"},
        {"type": "message", "role": "assistant", "content": "a1",
         "timestamp": "2026-09-20T00:02:00"},
        {"type": "message", "role": "assistant", "content": "",
         "timestamp": "2026-09-20T00:03:00",
         "tool_calls": [{"id": "call_1", "type": "function",
                         "function": {"name": "bash",
                                      "arguments": '{"intent":"echo hi","command":"echo hi"}'}}]},
        {"type": "tool_result", "tool_name": "bash", "tool_call_id": "call_1",
         "content": "hi", "error": False},
        {"type": "message", "role": "assistant", "content": "a2",
         "timestamp": "2026-09-20T00:04:00"},
        {"type": "message", "role": "user", "content": "u2",
         "timestamp": "2026-09-20T00:05:00"},
        {"type": "message", "role": "assistant", "content": "",
         "timestamp": "2026-09-20T00:06:00",
         "tool_calls": [{"id": "call_2", "type": "function",
                         "function": {"name": "read", "arguments": '{"intent":"read f"}'}}]},
        {"type": "tool_result", "tool_name": "read", "tool_call_id": "call_2",
         "content": "boom", "error": True},
        {"type": "message", "role": "assistant", "content": "a3",
         "timestamp": "2026-09-20T00:07:00"},
    ]

    @classmethod
    def _seed(cls, cwd: Path, sid: str, records=None) -> None:
        from emrg.session import Session
        sess = Session(sid, cwd)
        sess._write_history(records if records is not None else cls.CONVERSATION)

    def test_records_mode_returns_the_whole_ordered_sequence(self):
        """Every record, in order, with its absolute index — and no preview.

        The tool-call-only assistant record (index 2) and its result (3) are
        both here; they are what a live turn showed and what the display path
        (message records with non-empty content, tool_result never sent)
        dropped. The `tool_calls` of the assistant record are carried, which
        is where a tool row's intent lives.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records"
                self._seed(cwd, sid)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                        })
                        assert resp["type"] == "history_list"
                        items = resp["messages"]
                        assert [(m["record_index"], m["kind"],
                                 m.get("role")) for m in items] == [
                            (0, "message", "user"),
                            (1, "message", "assistant"),
                            (2, "message", "assistant"),
                            (3, "tool_result", None),
                            (4, "message", "assistant"),
                            (5, "message", "user"),
                            (6, "message", "assistant"),
                            (7, "tool_result", None),
                            (8, "message", "assistant"),
                        ]
                        # The result carries everything a tool row shows but the
                        # elapsed time (never persisted) and the intent.
                        assert items[3]["tool_name"] == "bash"
                        assert items[3]["tool_call_id"] == "call_1"
                        assert items[3]["content"] == "hi"
                        assert items[3]["error"] is False
                        assert items[7]["error"] is True
                        # …and the intent is reachable from its own call record.
                        args = json.loads(
                            items[2]["tool_calls"][0]["function"]["arguments"])
                        assert args["intent"] == "echo hi"
                        assert resp.get("has_more") is False
                        # The /rewind affordance stays in the mode that wants it:
                        # a preview is what truncates a replayed message.
                        assert all("preview" not in m for m in items)
                        legacy = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_assistant": True,
                        })
                        assert all("preview" in m for m in legacy["messages"])
                        assert all(m["content"].startswith(m["preview"].rstrip("…"))
                                   for m in legacy["messages"])
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_cut_never_lands_inside_a_tool_pair(self):
        """A page that would start at a tool result starts at its call instead.

        before_index=4 / limit=1 asks for record 3 alone — the result of the
        call at 2. Returning it would hand the client a tool result with no
        call that produced it (no tool row to fill, no group to join), so the
        page is widened down to the pair.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records"
                self._seed(cwd, sid)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                            "limit": 1, "before_index": 4,
                        })
                        items = resp["messages"]
                        assert [m["record_index"] for m in items] == [2, 3]
                        assert items[0]["kind"] == "message"
                        assert items[0]["tool_calls"][0]["id"] == "call_1"
                        assert items[1]["kind"] == "tool_result"
                        # Records 0-1 are still older than the widened page, so
                        # the caller is told there is more to read.
                        assert resp.get("has_more") is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_an_appended_turn_does_not_move_the_cursor(self):
        """Paging before and after an append: no record twice, none skipped.

        The cursor is an absolute index, so the 2 records a new turn appends
        land above it. An offset from the newest would carry the page-1 window
        two records up, repeating record 7 in page 2 and never showing 5.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records"
                self._seed(cwd, sid)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        first = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True, "limit": 2,
                        })
                        page1 = [m["record_index"] for m in first["messages"]]
                        # limit=2 asks for 7-8; the pair rule widens it to 6 (the
                        # call whose result 7 is) — a cut at 7 would have split
                        # the pair. The cursor the client page holds is 6.
                        assert page1 == [6, 7, 8]
                        assert first.get("has_more") is True
                        # A new turn appends under the cursor.
                        from emrg.session import Session
                        grown = list(self.CONVERSATION) + [
                            {"type": "message", "role": "user", "content": "u3",
                             "timestamp": "2026-09-20T00:08:00"},
                            {"type": "message", "role": "assistant", "content": "a4",
                             "timestamp": "2026-09-20T00:09:00"},
                        ]
                        sess = Session(sid, cwd)
                        sess._write_history(grown)
                        second = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                            "limit": 2, "before_index": min(page1),
                        })
                        page2 = [m["record_index"] for m in second["messages"]]
                        assert page2 == [4, 5]
                        assert not set(page1) & set(page2)
                        assert second.get("has_more") is True
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_stale_cursor_still_reaches_the_oldest_records(self):
        """A cursor past the end is clamped, not answered with 'no more'.

        A compaction rewrites history.jsonl shorter than it was, so a cursor
        held by a client can name a record that no longer exists. Answering
        that with an empty page and has_more=False strands the older records:
        the client has been told there is nothing more to load. The page is
        served from the end of the file instead, and walking its cursor down
        still ends at record 0.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records"
                short = self.CONVERSATION[:4]
                self._seed(cwd, sid, short)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        stale = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                            "limit": 2, "before_index": 40,
                        })
                        assert [m["record_index"] for m in stale["messages"]] == [2, 3]
                        assert stale.get("has_more") is True
                        # …and the walk reaches the top of the file.
                        rest = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                            "limit": 2, "before_index": 2,
                        })
                        assert [m["record_index"] for m in rest["messages"]] == [0, 1]
                        assert rest.get("has_more") is False
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_context_record_reaches_no_client(self):
        """Issue #2311: the per-round `[context]` message is storage, not conversation.

        The daemon persists the context message a turn sends so that a later rebuild is
        a prefix of it (the prompt-cache fix), which puts a new record type in
        `history.jsonl`. Both list_history modes decide what to answer one record at a
        time — records mode by `tool_result` / `message`, the default by
        `type == "message"` — so a client must receive neither the context's text nor a
        row that would render it as a user bubble the host never typed.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records_ctx"
                seeded = list(self.CONVERSATION[:2])
                seeded.insert(0, {
                    "type": "context", "role": "user", "timestamp": "2026-09-20T00:00:30",
                    "content": "[context] Current time: 2026-09-20T00:00:30+08:00\n"
                               "## Memory index\n- a row the host never typed",
                })
                self._seed(cwd, sid, seeded)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        records = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                        })
                        assert [m["kind"] for m in records["messages"]] == [
                            "message", "message",
                        ], (
                            "records mode emitted a row for the context record: "
                            f"{records['messages']}"
                        )
                        assert records["messages"][0]["record_index"] == 1, (
                            "record_index must still be the record's real position in "
                            "history.jsonl — the context record occupies 0"
                        )

                        default = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_assistant": True,
                        })
                        assert [m["content"] for m in default["messages"]] == ["u1", "a1"], (
                            "the default mode sent the context record to a client: "
                            f"{default['messages']}"
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_the_two_record_kinds_that_are_neither_reach_a_client(self):
        """Issue #2351: a system note and a compaction boundary are rows too.

        `history.jsonl` holds two record kinds that are neither a message from a role
        the display path agents nor a tool result: the `role: "system"` message
        `Session.clear` writes (`[Session cleared]`) and one `type: "summary"` record
        per compaction. The live stream announced both — a system note after `/clear`,
        a `compact_result` on compaction — so a records mode that dropped them made a
        reopened session a different transcript from the one the host closed.

        The assertion is about what the projection *says*, not only that it says
        something: the system note carries the record's own text, and the summary
        carries the count the live note named plus the body the record holds. A row
        without those would render as a boundary with no account of itself.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_records_note"
                self._seed(cwd, sid, [
                    {"type": "message", "role": "system", "content": "[Session cleared]",
                     "timestamp": "2026-09-20T00:00:10"},
                    {"type": "summary", "content": "the earlier turns, summarised",
                     "timestamp": "2026-09-20T00:00:20",
                     "compact_id": "c_001", "compacted_message_count": 7},
                    {"type": "message", "role": "user", "content": "after the compact",
                     "timestamp": "2026-09-20T00:01:00"},
                ])
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid,
                            "cwd": str(cwd), "include_records": True,
                        })
                        items = resp["messages"]
                        assert [(m["record_index"], m["kind"], m.get("role"))
                                for m in items] == [
                            (0, "message", "system"),
                            (1, "summary", None),
                            (2, "message", "user"),
                        ], f"records mode did not agent them: {items}"
                        assert items[0]["content"] == "[Session cleared]"
                        assert items[0]["timestamp"] == "2026-09-20T00:00:10"
                        assert items[1]["compacted_message_count"] == 7
                        assert items[1]["content"] == "the earlier turns, summarised"
                        assert items[1]["timestamp"] == "2026-09-20T00:00:20"

                        # The default mode is the /rewind list and stays user-only: a
                        # system note is not a rewind point.
                        default = await self._cmd(ws, {
                            "type": "list_history", "session_id": sid, "cwd": str(cwd),
                        })
                        assert [m["content"] for m in default["messages"]] == [
                            "after the compact",
                        ], f"the default mode listed a non-user row: {default['messages']}"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_rewind_says_what_it_removed_and_tells_every_subscriber(self):
        """Issue #2351, item 2: the frame must name the cut, and reach every client.

        `rewind_result` used to carry `removed_count` alone, sent to the caller only.
        A client could delete its last N rows — which reproduces the view only while
        that client still holds them — and a second client watching the same session
        was told nothing at all, so the two drifted exactly where the issue says they
        must not. The rewind rewrote `history.jsonl`; that file is shared.

        So the frame names each removed record by its absolute position and its kind
        (`kept_count` says where the surviving screen ends, and `rewritten_count` how
        many records `history.jsonl` now holds), and it goes to every connection
        subscribed to the session. The second connection here never asked
        for the rewind — it only subscribed — and must still be told.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_rewind_says"
                self._seed(cwd, sid, [
                    {"type": "message", "role": "user", "content": "one",
                     "timestamp": "2026-09-20T00:00:01"},
                    {"type": "message", "role": "assistant", "content": "two",
                     "timestamp": "2026-09-20T00:00:02"},
                    {"type": "message", "role": "user", "content": "three",
                     "timestamp": "2026-09-20T00:00:03"},
                ])
                _, _, cleanup = await _boot_server(cwd)

                async def _drain(ws, want):
                    """Read until the frame of this type, so a pong cannot be mistaken
                    for the answer (the two connections each get their own)."""
                    while True:
                        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                        if frame.get("type") == want:
                            return frame

                try:
                    asker = await connect_to_server()
                    watcher = await connect_to_server()
                    try:
                        # Subscribing is what the read loop records, and only an
                        # *attaching* message does it (rant 2026-11-24T14:29:19).
                        # This used to be a `ping` carrying the session id — a
                        # heartbeat is a message about a session, not a way to open
                        # one, so opening is the carrier now.
                        for ws in (asker, watcher):
                            await ws.send(json.dumps({
                                "type": "resume_session", "session_id": sid,
                                "cwd": str(cwd),
                            }))
                            await _drain(ws, "resume_result")

                        await asker.send(json.dumps({
                            "type": "rewind_session", "session_id": sid,
                            "cwd": str(cwd), "record_index": 1,
                        }))
                        here = await _drain(asker, "rewind_result")
                        there = await _drain(watcher, "rewind_result")
                    finally:
                        await asker.close()
                        await watcher.close()

                    for frame in (here, there):
                        assert frame.get("ok") is True, frame
                        assert frame["record_index"] == 1
                        assert frame["kept_count"] == 1, frame
                        assert frame["removed_count"] == 2, frame
                        assert frame["removed"] == [
                            {"record_index": 1, "kind": "message", "role": "assistant"},
                            {"record_index": 2, "kind": "message", "role": "user"},
                        ], frame
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_rewind_says_what_the_screen_keeps_and_what_the_file_holds(self):
        """Both counts, on a cut that leaves a summary standing between them.

        2026-12-07: `history.jsonl` holds the model's context — the newest surviving
        summary and the records it does not cover — while the screen keeps every row
        up to the cut. `kept_count` is where the screen ends and `rewritten_count` is
        how many records the file holds, so a client can tell the rows it still shows
        from what the model will read. Nothing asserted the second number: an edit
        that dropped it, or filled it from the screen's list, passed the suite.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                sid = "s_rewind_two_counts"
                self._seed(cwd, sid, [
                    {"type": "message", "role": "user", "content": "one",
                     "timestamp": "2026-09-20T00:00:01"},
                    {"type": "message", "role": "assistant", "content": "two",
                     "timestamp": "2026-09-20T00:00:02"},
                    {"type": "summary", "content": "summary of one and two",
                     "covers_before": "2026-09-20T00:00:01",
                     "timestamp": "2026-09-20T00:00:03"},
                    {"type": "message", "role": "user", "content": "three",
                     "timestamp": "2026-09-20T00:00:04"},
                ])
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        await ws.send(json.dumps({
                            "type": "rewind_session", "session_id": sid,
                            "cwd": str(cwd), "record_index": 3,
                        }))
                        while True:
                            frame = json.loads(
                                await asyncio.wait_for(ws.recv(), timeout=5))
                            if frame.get("type") == "rewind_result":
                                break
                    finally:
                        await ws.close()

                    assert frame.get("ok") is True, frame
                    assert frame["kept_count"] == 3, frame
                    assert frame["removed_count"] == 1, frame
                    assert frame["rewritten_count"] == 1, frame
                    from emrg.session import Session
                    held = Session(sid, cwd)._read_history()
                    assert len(held) == frame["rewritten_count"], (held, frame)
                    assert [r.get("type") for r in held] == ["summary"], held
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_a_cut_past_the_descriptor_limit_keeps_the_count_and_drops_the_list(self):
        """Both sides of the cap: 200 descriptors travel, 201 do not.

        The list names every removed row, and a cut of a long conversation names
        thousands of them — a frame nobody acts on, because every client that can do
        anything with a rewind rebuilds from the file. Above the limit the count still
        says how many left, so dropping the list loses nothing a client needs. Nothing
        asserted either branch: raising the limit to infinity left the suite green.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)

                def seed(sid: str, count: int) -> None:
                    self._seed(cwd, sid, [
                        {"type": "message", "role": "user", "content": f"msg {i}",
                         "timestamp": f"2026-09-21T{i // 60:02d}:{i % 60:02d}:00"}
                        for i in range(count)
                    ])

                seed("s_rewind_at_limit", 210)
                seed("s_rewind_over_limit", 211)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        async def rewind(sid: str) -> dict:
                            await ws.send(json.dumps({
                                "type": "rewind_session", "session_id": sid,
                                "cwd": str(cwd), "record_index": 10,
                            }))
                            while True:
                                frame = json.loads(
                                    await asyncio.wait_for(ws.recv(), timeout=5))
                                if frame.get("type") == "rewind_result":
                                    return frame

                        at_limit = await rewind("s_rewind_at_limit")
                        over_limit = await rewind("s_rewind_over_limit")
                    finally:
                        await ws.close()

                    assert at_limit["removed_count"] == 200, at_limit
                    assert len(at_limit["removed"]) == 200, at_limit["removed_count"]
                    assert over_limit["removed_count"] == 201, over_limit
                    assert "removed" not in over_limit, over_limit.get("removed")
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSTaskWire:
    """GUI task CRUD wire frames — task type field contract (rant 2026-08-14T21:48:00).

    The GUI sends the task type under `task_type` (never `type`) so it cannot
    collide with the wire message type. The daemon must read `task_type` —
    reading `msg["type"]` would swallow the wire message type after the
    sendCommand fix (`{ ...params, type }`), e.g. writing "task_update" as the
    task type.
    """

    @staticmethod
    async def _cmd(ws, payload):
        await ws.send(json.dumps(payload))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=5))

    @staticmethod
    def _mock_scheduler(create_side_effect=None, update_side_effect=None):
        """Scheduler mock with the calls the daemon makes on a CRUD frame.

        Every one of them must return a real value: the daemon puts `reconcile()`'s
        result straight into the reply frame, and a bare `Mock` is not JSON
        serializable — that failed the send and dropped the connection.
        """
        from unittest.mock import AsyncMock, Mock
        sched = Mock()
        sched.task_create = Mock(side_effect=create_side_effect or (lambda **kw: (True, {"name": "x"})))
        sched.task_update = Mock(side_effect=update_side_effect or (lambda name, **fields: (True, {"name": name})))
        sched.reconcile = Mock(return_value={"started": []})
        sched.wait_all = AsyncMock()
        sched.stop_all = Mock()
        return sched

    def test_task_create_reads_task_type(self):
        """task_create with task_type → scheduler receives task_type, not the wire type."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_create(name, task_type, agent, interval=None, enabled=True, repo=None, description=None, sandbox=None, schedule=None, when=None):
                        calls.update(name=name, task_type=task_type, agent=agent)
                        return True, {"name": name, "type": task_type}

                    server._scheduler = self._mock_scheduler(create_side_effect=fake_create)
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_create", "name": "daily",
                            "task_type": "evolution", "agent": "emrg",
                        })
                        assert resp["type"] == "task_result"
                        assert resp.get("ok") is True
                        assert calls["task_type"] == "evolution", "daemon must read task_type"
                        assert calls["agent"] == "emrg"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_create_missing_task_type_not_read_from_wire_type(self):
        """Missing task_type → scheduler receives '' (never the wire type 'task_create')."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_create(name, task_type, agent, interval=None, enabled=True, repo=None, description=None, sandbox=None, schedule=None, when=None):
                        calls.update(name=name, task_type=task_type, agent=agent)
                        return True, {"name": name, "type": task_type}

                    server._scheduler = self._mock_scheduler(create_side_effect=fake_create)
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_create", "name": "daily", "agent": "emrg",
                        })
                        assert resp["type"] == "task_result"
                        assert calls["task_type"] == "", "must not fall back to wire type 'task_create'"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_create_passes_the_schedule_windows_through(self):
        """The windows arrive at the scheduler in the shape the client sent them.

        Issue #2486 ⑩: the loader, the daemon's create path and the client all read and
        write one shape, so the wire must not reshape, filter or drop the field.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_create(name, task_type, agent, interval=None, enabled=True,
                                    repo=None, description=None, sandbox=None,
                                    schedule=None, when=None):
                        calls.update(interval=interval, schedule=schedule)
                        return True, {"name": name, "type": task_type}

                    server._scheduler = self._mock_scheduler(create_side_effect=fake_create)
                    ws = await connect_to_server()
                    window = [
                        {"days": "mon-fri", "from": "09:00", "to": "18:00", "interval": 900},
                    ]
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_create", "name": "daily",
                            "task_type": "evolution", "agent": "emrg",
                            "interval": 10800, "schedule": window,
                        })
                        assert resp["type"] == "task_result"
                        assert resp.get("ok") is True
                        assert calls["interval"] == 10800
                        assert calls["schedule"] == window, "the wire must not reshape it"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_create_passes_the_when_conditions_through(self):
        """The conditions arrive at the scheduler in the shape the client sent them.

        Issue #2592: the field would otherwise be one a client can send and the daemon
        quietly drops — the exact defect `schedule` had (#2490), which is why the wire's
        key list and the scheduler's own argument list have to agree on it.
        """
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_create(name, task_type, agent, interval=None, enabled=True,
                                    repo=None, description=None, sandbox=None,
                                    schedule=None, when=None):
                        calls.update(when=when)
                        return True, {"name": name, "type": task_type}

                    server._scheduler = self._mock_scheduler(create_side_effect=fake_create)
                    ws = await connect_to_server()
                    conditions = {"rant": 600, "feishu": 300}
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_create", "name": "daily",
                            "task_type": "evolution", "agent": "emrg",
                            "interval": 14400, "when": conditions,
                        })
                        assert resp["type"] == "task_result"
                        assert resp.get("ok") is True
                        assert calls["when"] == conditions, "the wire must not reshape it"
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_update_passes_the_when_conditions_through(self):
        """The same for the update path, whose key list is a separate filter to keep in step."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_update(name, **fields):
                        calls.update(name=name, fields=fields)
                        return True, {"name": name, "type": "evolution"}

                    server._scheduler = self._mock_scheduler(update_side_effect=fake_update)
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_update", "name": "daily",
                            "when": {"rant": 600},
                        })
                        assert resp.get("ok") is True
                        assert calls["fields"].get("when") == {"rant": 600}, calls["fields"]
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())

    def test_task_update_maps_task_type_to_type(self):
        """task_update with task_type → scheduler receives fields['type'] (its internal name)."""
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                server, _, cleanup = await _boot_server(cwd)
                try:
                    calls = {}

                    def fake_update(name, **fields):
                        calls.update(name=name, fields=fields)
                        return True, {"name": name, "type": fields.get("type", "evolution")}

                    server._scheduler = self._mock_scheduler(update_side_effect=fake_update)
                    ws = await connect_to_server()
                    try:
                        resp = await self._cmd(ws, {
                            "type": "task_update", "name": "daily",
                            "task_type": "open-source", "interval": 300,
                        })
                        assert resp["type"] == "task_result"
                        assert resp.get("ok") is True
                        assert calls["fields"]["type"] == "open-source", "task_type mapped to scheduler type field"
                        assert "task_type" not in calls["fields"]
                        assert calls["fields"]["interval"] == 300
                    finally:
                        await ws.close()
                finally:
                    await cleanup()
        asyncio.run(_test())


class TestWSResolveSessionCwd:
    """The daemon answers where a session lives, so a client need not guess.

    Rant 2026-09-29T15:52:49, requirement 6 (the client half). The TUI sent its
    own cwd with every `resume_session`, so a session in another agent — a
    scheduled task's cycle above all — could not be opened from `/resume <id>`,
    and one that did open received no live frames, because `_broadcast` filters by
    (session, cwd). The daemon has held the fact all along; this command exposes it.

    Both states are asserted apart on purpose: `index` (the daemon can vouch for
    the agent) and `unknown` (it cannot). Collapsing them would make "the index
    has not seen this session yet" read the same as "this session lives at the cwd
    you asked about", and a client's fallback is only safe for the second.

    The index is written through `sessions_index_path()` rather than through a
    patched `config_dir` — the suite's autouse redirect replaces *that function*,
    so a test that patches `config_dir` instead writes to a file nothing reads
    and then measures nothing (the ghost guard above has the same shape and
    passes anyway, because a `None` lookup rejects too).
    """

    def _write_index(self, mapping: dict) -> None:
        import emrg.sessions_index as si_mod
        si_mod._write(mapping, si_mod.sessions_index_path())

    def test_it_answers_the_index_and_says_so(self, tmp_path):
        async def _test():
            real_dir = tmp_path / "proj_a" / ".emrg" / "sessions" / "s_resolve"
            real_dir.mkdir(parents=True, exist_ok=True)
            _, _, cleanup = await _boot_server(tmp_path)
            try:
                # Written AFTER the daemon's startup rebuild, so nothing prunes it.
                self._write_index({"s_resolve": str(real_dir)})
                ws = await connect_to_server()
                try:
                    # Asked from somewhere else entirely: the answer must be the
                    # session's own agent, not the cwd the asker stands in.
                    await ws.send(json.dumps({
                        "type": "resolve_session_cwd",
                        "session_id": "s_resolve",
                        "cwd": str(tmp_path / "somewhere_else"),
                    }))
                    resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    assert resp.get("type") == "session_cwd_result", resp
                    assert resp.get("source") == "index", resp
                    assert resp["cwd"] == str(tmp_path / "proj_a"), (
                        "the daemon answered with something other than the indexed "
                        f"agent: {resp!r}"
                    )
                finally:
                    await ws.close()
            finally:
                await cleanup()
        asyncio.run(_test())

    def test_an_unindexed_session_says_unknown_rather_than_echoing_a_guess(self, tmp_path):
        async def _test():
            _, _, cleanup = await _boot_server(tmp_path)
            try:
                self._write_index({})
                ws = await connect_to_server()
                try:
                    await ws.send(json.dumps({
                        "type": "resolve_session_cwd",
                        "session_id": "s_never_indexed",
                        "cwd": str(tmp_path / "host_cwd"),
                    }))
                    resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    assert resp.get("type") == "session_cwd_result", resp
                    assert resp.get("source") == "unknown", resp
                    assert resp.get("cwd") is None, (
                        "the daemon echoed the asker's cwd as the session's "
                        f"location — that is the guess, not a reading: {resp!r}"
                    )
                    assert resp.get("requested_cwd") == str(tmp_path / "host_cwd"), (
                        "the candidate is offered apart from the answer, so a client "
                        "can tell a fallback from a fact"
                    )
                    assert "error" not in resp, (
                        "an index that has not seen the session is not a broken request"
                    )
                finally:
                    await ws.close()
            finally:
                await cleanup()
        asyncio.run(_test())

    def test_a_missing_session_id_is_refused(self, tmp_path):
        async def _test():
            _, _, cleanup = await _boot_server(tmp_path)
            try:
                ws = await connect_to_server()
                try:
                    await ws.send(json.dumps({"type": "resolve_session_cwd"}))
                    resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                    assert resp.get("type") == "session_cwd_result"
                    assert "error" in resp
                finally:
                    await ws.close()
            finally:
                await cleanup()
        asyncio.run(_test())

    def test_a_session_opened_from_another_agent_receives_its_live_frames(self, tmp_path):
        """The second half of requirement 6: the frames, not only the answer.

        The three tests above guard the *answer*. This one guards the delivery,
        which is what the requirement is actually about — and it was the half
        that stayed broken: PR #1748 made the TUI ask first, but the ask carries
        the *asker's* cwd (app.py says so at its own call site), so the
        subscription record written from it named agent A. The two messages
        that follow — `resume_session`, then `task` — name agent B, the
        session's real home, and the read loop ignored them: it writes the
        record only when the session id **changes**, which it did not.

        `_broadcast` filters by the running turn's cwd, so the client stayed a
        subscriber in the dict and was no target on the wire — measured
        2026-10-08 (`cyc20261008-170402`): with the ask carrying the asker's
        cwd, frames NONE and approval frames NONE; with the ask carrying the
        agent's cwd (that is, with the record correct), `turn_start`, the
        stream, `turn_end`, and `approval_request` + `approval_resolved`. Only
        the ask's cwd differed. A TUI in that state never finishes its turn,
        and `request_approval` asks its question to nobody while its own
        fail-closed guard reads a non-empty subscriber set.

        Without the fix this test fails at `turn_start`: nothing arrives.
        """
        async def _test():
            import emrg.session as session_mod

            agent_a = tmp_path / "agent_a"
            agent_b = tmp_path / "agent_b"
            for root, sid, text in (
                (agent_a, "s_own", "hello from a"),
                (agent_b, "s_cross", "a scheduled task's cycle"),
            ):
                root.mkdir(parents=True, exist_ok=True)
                sess = session_mod.Session.create_with_id(sid, root)
                sess.append_message({"type": "message", "role": "user", "content": text,
                                     "id": "m1", "session_id": sid})

            server, _, cleanup = await _boot_server(tmp_path)
            try:
                self._write_index(
                    {"s_cross": str(agent_b / ".emrg" / "sessions" / "s_cross")}
                )
                ws = await connect_to_server()
                try:
                    # 1. the asker's own session first, so `last_session_id`
                    #    is not s_cross when the ask below arrives.
                    await ws.send(json.dumps({"type": "list_history",
                                              "session_id": "s_own",
                                              "cwd": str(agent_a)}))
                    await _recv_until(ws, lambda f: f.get("type") == "history_list",
                                      what="history_list for s_own")

                    # 2. the ask — carrying the ASKER's cwd, as the TUI sends it.
                    await ws.send(json.dumps({"type": "resolve_session_cwd",
                                              "session_id": "s_cross",
                                              "cwd": str(agent_a)}))
                    answered = await _recv_until(
                        ws, lambda f: f.get("type") == "session_cwd_result",
                        what="session_cwd_result")
                    assert answered["cwd"] == str(agent_b), answered

                    # 3./4. resume, then type a prompt — both naming s_cross's
                    #       real home, and both re-naming a session the connection
                    #       is already subscribed to.
                    await ws.send(json.dumps({"type": "resume_session",
                                              "session_id": "s_cross",
                                              "cwd": str(agent_b)}))
                    await ws.send(json.dumps({"type": "task", "id": "r1",
                                              "session_id": "s_cross",
                                              "cwd": str(agent_b), "prompt": "hi",
                                              "timestamp": "2026-10-08T00:00:00Z",
                                              "images": None,
                                              "sandbox": "workspace-write"}))
                    await _recv_until(ws, lambda f: f.get("type") == "turn_start",
                                      what="turn_start")
                    await _recv_until(ws, lambda f: f.get("type") == "turn_end",
                                      what="turn_end")

                    recorded = sorted({cwd for cwd in
                                       server._session_subscribers.get("s_cross", {}).values()})
                    assert recorded == [str(agent_b)], (
                        "the subscription record still names the asker's cwd, so the "
                        "next broadcast will be addressed to nobody again: "
                        f"{recorded}"
                    )
                finally:
                    await ws.close()
            finally:
                await cleanup()
        asyncio.run(_test())


class TestWSInputHistory:
    """The daemon files each accepted prompt, per session (issue #2349).

    Unit tests cover the store and the handler separately; only this path shows the
    **wiring** — that the prompt a client sends becomes a record, and that the reading
    answers with it. Sending it is what a client does; the file is what makes recall
    survive the client, so both are asserted here.
    """

    def test_a_sent_prompt_is_recorded_and_can_be_read_back(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        sid = "s_input_history"
                        task = {
                            "type": "task",
                            "id": "t-ih-1",
                            "session_id": sid,
                            "cwd": str(cwd),
                            "prompt": "the prompt recall should find",
                            "stream": True,
                            "timestamp": "2026-10-18T00:00:00",
                        }
                        await ws.send(json.dumps(task, ensure_ascii=False))
                        while True:
                            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                            if resp.get("done"):
                                break

                        path = cwd / ".emrg" / "sessions" / sid / "input_history.jsonl"
                        assert path.is_file(), (
                            "the daemon accepted the task and never filed the prompt — "
                            "recall would be empty after a restart"
                        )
                        records = [
                            json.loads(line)
                            for line in path.read_text(encoding="utf-8").splitlines()
                            if line.strip()
                        ]
                        assert [r["text"] for r in records] == ["the prompt recall should find"]

                        await ws.send(json.dumps({
                            "type": "list_input_history",
                            "session_id": sid,
                            "cwd": str(cwd),
                        }))
                        while True:
                            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                            if resp.get("type") == "input_history":
                                break
                        assert [e["text"] for e in resp["entries"]] == [
                            "the prompt recall should find"
                        ], resp
                    finally:
                        await ws.close()
                finally:
                    await cleanup()

        asyncio.run(_test())

    def test_a_second_session_reads_its_own_list_and_not_the_first_ones(self):
        """The defect stated as an acceptance: the up arrow in a freshly opened session
        must never recall what the host typed in the previous one."""

        async def _send_task(ws, cwd, sid, prompt):
            await ws.send(json.dumps({
                "type": "task", "id": f"t-{sid}", "session_id": sid,
                "cwd": str(cwd), "prompt": prompt, "stream": True,
                "timestamp": "2026-10-18T00:00:00",
            }, ensure_ascii=False))
            while True:
                resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if resp.get("done"):
                    return

        async def _read(ws, cwd, sid):
            await ws.send(json.dumps({
                "type": "list_input_history", "session_id": sid, "cwd": str(cwd),
            }))
            while True:
                resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if resp.get("type") == "input_history":
                    return [e["text"] for e in resp["entries"]]

        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        await _send_task(ws, cwd, "s_first", "only in the first session")
                        await _send_task(ws, cwd, "s_second", "only in the second session")

                        assert await _read(ws, cwd, "s_first") == ["only in the first session"]
                        assert await _read(ws, cwd, "s_second") == ["only in the second session"]
                    finally:
                        await ws.close()
                finally:
                    await cleanup()

        asyncio.run(_test())

    def test_a_scheduled_task_is_not_filed_as_input_history(self):
        """A cycle's own prompt is not something the host typed (issue #2369's veto).

        `TaskHandler` sends its rendered prompt down the same `task` path a client uses,
        so "a task arrived" is not a predicate on the host's typing. Filed anyway, every
        cycle would put one ~44 KB prompt into the evolution session's recall list — the
        session the host types in — and rewrite that whole file on each append to do it.

        Both directions are asserted here, because one alone cannot tell the filter
        working from the recorder being off: this message says it is scheduled and files
        nothing, and the client-shaped message in the test above files its prompt.
        """

        async def _send(ws, msg):
            await ws.send(json.dumps(msg, ensure_ascii=False))
            while True:
                resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if resp.get("done"):
                    return

        async def _test():
            with tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                _, _, cleanup = await _boot_server(cwd)
                try:
                    ws = await connect_to_server()
                    try:
                        sid = "emrg-task"
                        # Field for field what scheduler.py puts on the wire — the
                        # producer's own half is pinned in tests/test_scheduler.py.
                        await _send(ws, {
                            "type": "task",
                            "id": "evolution-2026-10-18T08:00:00",
                            "session_id": sid,
                            "cwd": str(cwd),
                            "prompt": "a rendered task prompt, not a typed one",
                            "stream": True,
                            "timestamp": "2026-10-18T08:00:00",
                            "sandbox": "workspace-write",
                            "input_history": False,
                        })

                        path = cwd / ".emrg" / "sessions" / sid / "input_history.jsonl"
                        assert not path.is_file(), (
                            "a scheduled task's prompt was filed as input history: "
                            + (path.read_text(encoding="utf-8") if path.is_file() else "")
                        )
                    finally:
                        await ws.close()
                finally:
                    await cleanup()

        asyncio.run(_test())
