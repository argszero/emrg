"""MCP support: the name a tool is offered under, the section that configures a
server, and a round trip over a real stdio pipe.

The end-to-end tests spawn ``tests/fixtures/mcp_echo_server.py`` rather than
stubbing the SDK. A stub would prove the shapes this file happens to assume; a
spawned server proves the handshake, the tool list, the call and the error path
against a real one, which is the only reading that survives an SDK upgrade.

Nothing here reaches the network: the only transport exercised end to end is a
child process on this machine, and the HTTP branch is not started at all.
"""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from emrg.mcp.client import McpConnection, child_env, render_result
from emrg.mcp.config import (
    DEFAULT_CALL_TIMEOUT_MS,
    McpConfig,
    McpServerConfig,
    _mcp_from,
)
from emrg.mcp.manager import McpManager
from emrg.mcp.naming import (
    MAX_PUBLIC_NAME_LENGTH,
    public_tool_name,
    valid_server_name,
)
from emrg.tools.registry import ToolRegistry

FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


def _run(coro):
    return asyncio.run(coro)


def _stdio_config(name: str = "echo", **overrides) -> McpServerConfig:
    values = {
        "name": name,
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(FIXTURE_SERVER)],
        "call_timeout_ms": 20_000,
        "reconnect_max_attempts": 1,
    }
    values.update(overrides)
    return McpServerConfig(**values)


# ── the public name ─────────────────────────────────────────────────────────


def test_clean_name_is_the_identity_spelled_out():
    assert public_tool_name("echo", "add") == "mcp__echo__add"


def test_a_lossy_normalization_appends_a_digest_so_two_tools_stay_apart():
    first = public_tool_name("srv", "read file")
    second = public_tool_name("srv", "read.file")
    assert first != second
    assert " " not in first and "." not in second
    # Determinism: the same identity answers the same name on a later call.
    assert public_tool_name("srv", "read file") == first


def test_a_long_name_is_cut_to_the_api_contract_and_stays_unique():
    long_raw = "x" * 200
    name = public_tool_name("srv", long_raw)
    assert len(name) <= MAX_PUBLIC_NAME_LENGTH
    assert public_tool_name("srv", long_raw + "y") != name


def test_a_name_that_already_fits_is_not_shortened():
    name = public_tool_name("srv", "y" * (MAX_PUBLIC_NAME_LENGTH - len("mcp__srv__")))
    assert len(name) == MAX_PUBLIC_NAME_LENGTH
    assert name == "mcp__srv__" + "y" * (MAX_PUBLIC_NAME_LENGTH - len("mcp__srv__"))


def test_server_name_pattern_matches_what_it_is_interpolated_into():
    assert valid_server_name("cua-driver")
    assert valid_server_name("a" * 32)
    assert not valid_server_name("a" * 33)
    assert not valid_server_name("has space")
    assert not valid_server_name("")


# ── the config section ──────────────────────────────────────────────────────


def test_an_absent_section_is_idle_not_broken():
    cfg = _mcp_from({})
    assert cfg.enabled is True
    assert cfg.servers == []


def test_servers_are_read_from_the_array_of_tables():
    cfg = _mcp_from({"mcp": {"servers": [
        {"name": "one", "command": "srv", "args": ["--flag"]},
        {"name": "two", "transport": "http", "url": "https://example.com/mcp",
         "headers": {"Authorization": "Bearer x"}},
    ]}})
    assert [s.name for s in cfg.servers] == ["one", "two"]
    assert cfg.servers[0].transport == "stdio"
    assert cfg.servers[0].args == ["--flag"]
    assert cfg.servers[1].transport == "http"
    assert cfg.servers[1].headers == {"Authorization": "Bearer x"}


def test_a_missing_number_falls_back_rather_than_refusing_the_file():
    cfg = _mcp_from({"mcp": {"servers": [
        {"name": "one", "command": "srv", "call_timeout_ms": "soon"},
    ]}})
    assert cfg.servers[0].call_timeout_ms == DEFAULT_CALL_TIMEOUT_MS


def test_a_bad_entry_names_its_fault():
    assert "name" in McpServerConfig(name="", command="x").problem()
    assert "command" in McpServerConfig(name="ok").problem()
    assert "url" in McpServerConfig(name="ok", transport="http").problem()
    assert "transport" in McpServerConfig(
        name="ok", transport="carrier-pigeon",
    ).problem()
    assert McpServerConfig(name="ok", command="x").problem() is None


def test_the_section_can_be_turned_off_without_deleting_the_servers():
    cfg = _mcp_from({"mcp": {"enabled": False, "servers": [
        {"name": "one", "command": "srv"},
    ]}})
    manager = McpManager(cfg)
    assert manager.enabled is False


# ── the environment a spawned server inherits ───────────────────────────────


def test_a_server_does_not_inherit_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("SOME_TOKEN", "t")
    monkeypatch.setenv("EMRG_INTERNAL", "x")
    monkeypatch.setenv("PLAIN_VALUE", "kept")
    env = child_env({"ITS_OWN_KEY": "declared"})
    assert env["PLAIN_VALUE"] == "kept"
    assert env["ITS_OWN_KEY"] == "declared"
    for dropped in ("OPENAI_API_KEY", "SOME_TOKEN", "EMRG_INTERNAL"):
        assert dropped not in env


# ── one result, flattened off the wire ──────────────────────────────────────


class _FutureBlock:
    """A content kind this build has never seen, which no model would validate."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FutureResult:
    """The smallest result shape that carries one such block."""

    def __init__(self, content):
        self.content = content
        self.is_error = False
        self.structured_content = None


def _answer(*content, is_error: bool = False) -> CallToolResult:
    """A real ``CallToolResult``, so the reading is pinned to the wire's fields.

    A hand-written stand-in spelled the way this module spells things would
    agree with a wrong reader, and did: the SDK's models say ``is_error`` and
    ``mime_type`` while the wire frames say ``isError`` and ``mimeType``, so a
    fake built from the wire's names hid the mistake it was meant to catch.
    """
    return CallToolResult(content=list(content), is_error=is_error)


def test_text_blocks_become_the_answer():
    out = render_result(_answer(TextContent(type="text", text="hello")), "s", "t")
    assert out.text == "hello"
    assert out.error is False
    assert out.attachments == []


def test_an_image_block_is_written_to_a_path_and_named_in_the_text():
    payload = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    out = render_result(
        _answer(ImageContent(
            type="image", mime_type="image/png",
            data=base64.b64encode(payload).decode(),
        )),
        "srv", "shot",
    )
    assert len(out.attachments) == 1
    path = Path(out.attachments[0])
    assert path.is_file()
    assert path.read_bytes() == payload
    assert str(path) in out.text


def test_an_unknown_block_kind_is_named_rather_than_dropped():
    """A kind the SDK's union does not know is named, not silently dropped.

    Today the union rejects such a block before this code runs, so the object
    here is deliberately not a ``CallToolResult``: the claim is about the
    fallback's behaviour if the wire ever carries a kind this build predates,
    and a shape that cannot arrive is the only way to ask the question.
    """
    out = render_result(
        _FutureResult([_FutureBlock(type="hologram")]), "s", "t",
    )
    assert "hologram" in out.text


def test_an_error_result_carries_the_flag():
    out = render_result(
        _answer(TextContent(type="text", text="nope"), is_error=True), "s", "t",
    )
    assert out.error is True


# ── a real server, over a real pipe ─────────────────────────────────────────


def test_a_spawned_server_answers_a_real_round_trip():
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            names = await manager.start(registry)
            assert "mcp__echo__echo" in names, names
            assert "mcp__echo__add" in names, names
            tool = registry.get("mcp__echo__add")
            result = await tool.execute(
                {"a": 6, "b": 7, "intent": "prove the bridge carries arguments"},
            )
            assert not result.error, result.content
            assert result.content.strip() == "13"
            return names
        finally:
            await manager.stop()

    _run(scenario())
    # Teardown takes the tools back out: a stopped manager offers nothing.
    assert registry.get("mcp__echo__add") is None


def test_the_servers_instructions_ride_exactly_one_of_its_tools():
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            descriptions = [
                registry.get(name).definition().description
                for name in manager.tool_names()
                if name.startswith("mcp__echo__")
            ]
            carrying = [d for d in descriptions if "Test server" in d]
            assert len(carrying) == 1, descriptions
            # Every tool the server published, and only those: the listing tools
            # are this agent's own and carry no server instructions.
            owned = [n for n in manager.tool_names() if n.startswith("mcp__echo__")]
            assert len(descriptions) == len(owned)
        finally:
            await manager.stop()

    _run(scenario())


def test_intent_is_this_agents_convention_and_never_reaches_the_server():
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            tool = registry.get("mcp__echo__echo")
            # The fixture's `echo` takes one argument. If `intent` leaked through,
            # the server would reject the call as an unknown argument.
            result = await tool.execute({"text": "kept", "intent": "name the purpose"})
            assert not result.error, result.content
            assert result.content.strip() == "kept"
        finally:
            await manager.stop()

    _run(scenario())


def test_a_failing_tool_comes_back_as_an_answer_not_a_crash():
    """A tool that raises answers; it does not take the daemon down with it.

    The protocol carries "this call failed" in two places — the ``isError`` flag
    and the text — and a server is free to use only the second. The fixture's
    server does exactly that: its ``isError`` is false while the content reads
    ``Error executing tool boom``. So the reading that survives a server's choice
    is that the call **returned**, carrying the server's own words; the client
    adds no failure of its own on top.
    """
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            tool = registry.get("mcp__echo__boom")
            result = await tool.execute({"intent": "prove an error is an answer"})
            assert "Error executing tool boom" in result.content
        finally:
            await manager.stop()

    _run(scenario())


def test_is_error_flag_is_carried_through():
    """When a server does set ``isError``, the flag reaches the tool result."""
    out = render_result(
        _answer(TextContent(type="text", text="refused"), is_error=True), "s", "t",
    )
    assert out.error is True


def test_the_listing_tool_names_the_connected_server():
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            tool = registry.get("list_mcp_servers")
            assert tool is not None, registry.names
            result = await tool.execute({"intent": "see what is connected"})
            assert not result.error, result.content
            assert "echo" in result.content
            assert "mcp__echo__add" in result.content
        finally:
            await manager.stop()

    _run(scenario())


def test_a_server_that_cannot_start_costs_only_its_own_tools():
    config = McpConfig(servers=[
        _stdio_config("broken", command=sys.executable,
                      args=["-c", "raise SystemExit(2)"]),
        _stdio_config("echo"),
    ])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            names = await manager.start(registry)
            assert any(name.startswith("mcp__echo__") for name in names)
            assert not any(name.startswith("mcp__broken__") for name in names)
            described = {row["name"]: row for row in manager.describe()}
            assert described["broken"]["state"] != "ready"
            assert described["echo"]["state"] == "ready"
        finally:
            await manager.stop()

    _run(scenario())


def test_a_fatal_entry_stops_the_start_and_leaves_nothing_registered():
    config = McpConfig(servers=[
        _stdio_config("required", command=sys.executable,
                      args=["-c", "raise SystemExit(2)"],
                      fail_on_startup_error=True),
        _stdio_config("echo"),
    ])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        with pytest.raises(RuntimeError) as caught:
            await manager.start(registry)
        assert "required" in str(caught.value)
        assert registry.get("mcp__echo__echo") is None

    _run(scenario())


def test_effective_tool_names_offers_the_servers_tools_to_a_default_turn():
    from emrg.server.daemon import effective_tool_names

    registry = ToolRegistry()
    registry.register(_FakeTool("read"))
    registry.register(_FakeTool("mcp__echo__add"))

    default = effective_tool_names(registry, None, extra=["mcp__echo__add"])
    assert "mcp__echo__add" in default
    # A caller that named its own list keeps exactly that list.
    named = effective_tool_names(
        registry, ["read"], extra=["mcp__echo__add"],
    )
    assert named == ["read"]


class _FakeTool:
    """A tool with a definition and nothing else — enough for a name set."""

    def __init__(self, name: str) -> None:
        self._name = name

    def definition(self):
        from emrg.server.tool_types import ToolDefinition

        return ToolDefinition(name=self._name, description="", parameters={})

    async def execute(self, arguments):  # pragma: no cover - never called
        raise AssertionError("not executed")


# ── resources, and the tools that reach them ────────────────────────────────


def test_the_resource_tools_are_offered_only_while_a_server_is_connected():
    """A tool that reads resources is useless with no server to read from."""
    from emrg.mcp.tools import LISTING_TOOLS

    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            names = await manager.start(registry)
            for cls in LISTING_TOOLS:
                assert cls.NAME in names, (cls.NAME, names)
            for cls in LISTING_TOOLS:
                assert registry.get(cls.NAME) is not None
        finally:
            await manager.stop()
        for cls in LISTING_TOOLS:
            assert registry.get(cls.NAME) is None

    _run(scenario())


def test_a_disabled_section_offers_nothing():
    from emrg.mcp.tools import LISTING_TOOLS

    config = McpConfig(enabled=False, servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        assert await manager.start(registry) == []
        for cls in LISTING_TOOLS:
            assert registry.get(cls.NAME) is None

    _run(scenario())


def test_listing_and_reading_a_resource_round_trips():
    """The three resource tools, against a server that really publishes them."""
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)

            listed = await registry.get("list_mcp_resources").execute(
                {"intent": "see what this server publishes"},
            )
            assert not listed.error, listed.content
            assert "test://greeting" in listed.content

            templates = await registry.get(
                "list_mcp_resource_templates",
            ).execute({"intent": "find a parameterised URI"})
            assert not templates.error, templates.content
            assert "test://item/{name}" in templates.content

            read = await registry.get("read_mcp_resource").execute({
                "server": "echo",
                "uri": "test://greeting",
                "intent": "read the greeting",
            })
            assert not read.error, read.content
            assert "hello from the fixture server" in read.content

            filled = await registry.get("read_mcp_resource").execute({
                "server": "echo",
                "uri": "test://item/widget",
                "intent": "read through the template",
            })
            assert not filled.error, filled.content
            assert "item widget" in filled.content
        finally:
            await manager.stop()

    _run(scenario())


def test_a_resource_read_needs_a_server_and_a_uri():
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            no_server = await registry.get("read_mcp_resource").execute({
                "uri": "test://greeting", "intent": "try without a server",
            })
            assert no_server.error
            assert "uri" not in no_server.content  # it did read, it just could not pick a server
            unknown = await registry.get("read_mcp_resource").execute({
                "server": "nope", "uri": "test://greeting",
                "intent": "try an unconfigured server",
            })
            assert unknown.error
            assert "nope" in unknown.content
        finally:
            await manager.stop()

    _run(scenario())


# ── a server that changes its surface while the daemon runs ─────────────────


def test_a_server_that_publishes_a_new_tool_reaches_the_catalogue():
    """``notifications/tools/list_changed`` rebuilds the catalogue, by itself.

    The fixture's ``grow`` tool publishes a tool and then announces the change.
    Nothing here restarts the manager or calls ``refresh()``: if the
    notification were dropped, the new tool would be reachable only after a
    daemon restart — the failure this test exists to catch.
    """
    config = McpConfig(servers=[_stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            await manager.start(registry)
            assert registry.get("mcp__echo__grown") is None

            result = await registry.get("mcp__echo__grow").execute({
                "name": "grown", "intent": "publish a tool mid-session",
            })
            assert not result.error, result.content

            for _ in range(50):
                await manager.settle()
                if registry.get("mcp__echo__grown") is not None:
                    break
                await asyncio.sleep(0.02)
            tool = registry.get("mcp__echo__grown")
            assert tool is not None, "the notification did not reach the catalogue"
            answer = await tool.execute({"intent": "prove the new tool is callable"})
            assert not answer.error, answer.content
            assert "grown exists now" in answer.content
        finally:
            await manager.stop()

    _run(scenario())


def test_only_a_tool_list_change_queues_a_resync():
    """A handler that reacted to every notification would pass the test above.

    It would also re-list the whole server on a log line or a progress tick. So
    the negative is asserted on the connection: another list's notification is
    named, and nothing is queued.
    """
    from mcp.types import ResourceListChangedNotification, ToolListChangedNotification

    config = McpConfig(servers=[_stdio_config()])
    manager = McpManager(config)

    async def scenario():
        connection = McpConnection(_stdio_config())
        calls: list[int] = []
        connection.on_tools_changed(lambda: calls.append(1))

        await connection._on_message(ResourceListChangedNotification())
        assert calls == []

        await connection._on_message(ToolListChangedNotification())
        assert calls == [1]

    _run(scenario())
    assert manager.tool_names() == []


# ── two entries, one namespace ──────────────────────────────────────────────


def test_a_duplicate_server_name_is_refused_rather_than_shadowing(caplog):
    """The second entry cannot take a namespace the first already owns."""
    import logging as _logging

    config = McpConfig(servers=[_stdio_config(), _stdio_config()])
    registry = ToolRegistry()
    manager = McpManager(config)

    async def scenario():
        try:
            with caplog.at_level(_logging.ERROR, logger="emrg.mcp.manager"):
                names = await manager.start(registry)
            assert len(manager.connections()) == 1
            assert [row["name"] for row in manager.describe()] == ["echo"]
            assert names.count("mcp__echo__add") == 1
            assert any("duplicate server name" in rec.message for rec in caplog.records)
        finally:
            await manager.stop()

    _run(scenario())
