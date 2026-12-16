"""Tool-call batching: every tool carries `batch_num`, and the daemon plans batches by it."""

from __future__ import annotations

import asyncio
import json

from emrg.config import LlmConfig
from emrg.protocol import TaskRequest
from emrg.server import daemon as daemon_mod
from emrg.server.daemon import EmrgServer
from emrg.server.tool_schedule import BATCH_NUM_PARAM, batch_number, plan_batches
from emrg.server.tool_types import ToolDefinition, ToolResult
from emrg.session import Session
from emrg.tools.base import ToolExecutor
from emrg.tools.registry import ToolRegistry, with_batch_num


class _Bare(ToolExecutor):
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="bare",
            description="A tool with no arguments of its own.",
            parameters={"type": "object", "properties": {}},
        )

    async def execute(self, arguments: dict) -> ToolResult:
        return ToolResult(tool_call_id="", name="bare", content="ok")


class _Own(ToolExecutor):
    own = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}

    def definition(self) -> ToolDefinition:
        return ToolDefinition(name="own", description="Has its own arguments.", parameters=self.own)

    async def execute(self, arguments: dict) -> ToolResult:
        return ToolResult(tool_call_id="", name="own", content="ok")


def test_every_tool_schema_carries_batch_num():
    registry = ToolRegistry()
    registry.register(_Bare())
    registry.register(_Own())
    for tool in registry.to_openai_tools():
        params = tool["function"]["parameters"]
        assert params["properties"][BATCH_NUM_PARAM]["type"] == "integer"
        assert BATCH_NUM_PARAM not in params.get("required", [])


def test_the_injection_leaves_the_tools_own_schema_alone():
    assert with_batch_num(_Own.own)["properties"] == {
        "x": {"type": "string"},
        BATCH_NUM_PARAM: with_batch_num({})["properties"][BATCH_NUM_PARAM],
    }
    # the tool's own dict is not mutated by the injection
    assert set(_Own.own["properties"]) == {"x"}
    assert _Bare().definition().parameters == {"type": "object", "properties": {}}


def test_lowest_number_runs_first():
    calls = [(0, {"batch_num": 3}), (1, {"batch_num": 1}), (2, {"batch_num": 2})]
    assert plan_batches(calls) == [[1], [2], [0]]


def test_one_number_is_one_batch_in_written_order():
    calls = [(0, {"batch_num": 2}), (1, {"batch_num": 2}), (2, {"batch_num": 1})]
    assert plan_batches(calls) == [[2], [0, 1]]


def test_gaps_in_the_numbering_are_tolerated():
    calls = [(0, {"batch_num": 7}), (1, {"batch_num": 1}), (2, {"batch_num": 4})]
    assert plan_batches(calls) == [[1], [2], [0]]


def test_a_string_number_counts():
    assert batch_number({"batch_num": "2"}) == 2


def test_what_is_not_a_batch_number_is_no_number():
    assert batch_number({"batch_num": 0}) is None
    assert batch_number({"batch_num": -1}) is None
    assert batch_number({"batch_num": "two"}) is None
    assert batch_number({"batch_num": True}) is None
    assert batch_number({}) is None
    assert batch_number(None) is None


def test_calls_without_a_number_run_after_them_one_at_a_time():
    calls = [
        (0, {}),
        (1, {"batch_num": 1}),
        (2, {"intent": "x"}),
        (3, {"batch_num": 1}),
    ]
    assert plan_batches(calls) == [[1, 3], [0], [2]]


def _drive_probe_round(tmp_path, monkeypatch, calls):
    """Run one tool loop that asks for `calls`, and return the tool's own log."""
    monkeypatch.setattr(
        daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "planted-fire-heartbeat"
    )
    monkeypatch.setattr(
        daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
        tmp_path / "planted-fire-round-complete",
    )
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._agents_log = tmp_path / "agents.yml"
    log: list[str] = []

    class _Probe(ToolExecutor):
        def definition(self) -> ToolDefinition:
            return ToolDefinition(
                name="probe",
                description="probe",
                parameters={"type": "object", "properties": {"tag": {"type": "string"}}},
            )

        async def execute(self, arguments: dict) -> ToolResult:
            tag = arguments.get("tag")
            log.append("start:%s:%s" % (tag, sorted(arguments)))
            if tag == "a":
                await asyncio.sleep(0.05)
            log.append("end:%s" % tag)
            return ToolResult(tool_call_id="", name="probe", content="ok")

    server.tools.register(_Probe())
    session = Session.create_with_id("batch-num-loop", tmp_path)
    rounds = iter(range(2))

    async def stream(messages, tools=None, exchange=None):
        if next(rounds) == 0:
            yield {"content": "", "tool_calls": calls,
                   "finish_reason": "tool_calls", "usage": None}
        else:
            yield {"content": "done", "tool_calls": None,
                   "finish_reason": "stop", "usage": None}

    async def fake_chat(messages, tools=None, exchange=None):
        return {"content": "summary"}

    async def fake_broadcast(session_id, payload):
        return None

    server.llm.chat_stream = stream
    server.llm.chat = fake_chat
    server._broadcast = fake_broadcast
    req = TaskRequest(
        id="req-batch", session_id=session.session_id, prompt="hi", tools=["probe"],
    )
    asyncio.run(server._run_tool_loop(req, None, session))
    return log


def _tc(index, tag, batch):
    args = {"tag": tag, "intent": "probe"}
    if batch is not None:
        args["batch_num"] = batch
    return {
        "index": index,
        "id": "call_%d" % index,
        "type": "function",
        "function": {"name": "probe", "arguments": json.dumps(args)},
    }


def test_the_loop_runs_a_batch_together_then_waits_for_the_next(tmp_path, monkeypatch):
    log = _drive_probe_round(tmp_path, monkeypatch, [
        _tc(0, "a", 1), _tc(1, "b", 1), _tc(2, "c", 2), _tc(3, "d", None),
    ])
    assert [":".join(entry.split(":")[:2]) for entry in log] == [
        "start:a", "start:b", "end:b", "end:a",
        "start:c", "end:c", "start:d", "end:d",
    ], log
    assert not any("batch_num" in entry for entry in log), log
