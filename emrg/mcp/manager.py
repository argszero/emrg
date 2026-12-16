"""Every configured MCP server, as one catalogue the daemon can offer.

The daemon builds its tool registry synchronously, before it serves, and its
registry is read-only for the life of the process. MCP is the opposite: its tools
are discovered by asking a server, they can change under a running daemon, and a
server can be absent for a while. This class is the seam between those two
shapes. It owns the connections, keeps the registry in step with what they
publish, and answers a name-to-raw-name mapping so a call never has to parse its
own name.

A server that fails to connect is reported and left out. The alternative — one
misconfigured entry stopping the daemon — would mean an agent that cannot run
because a tool it never used is broken.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from emrg.mcp.client import McpConnection
from emrg.mcp.config import McpConfig
from emrg.mcp.naming import public_tool_name
from emrg.mcp.tools import LISTING_TOOLS, McpToolExecutor

logger = logging.getLogger(__name__)

#: The name of the tool that reports what the servers carry.
SERVER_TOOL_NAME = LISTING_TOOLS[0].NAME


class McpManager:
    """Holds every configured connection and mirrors their tools into a registry."""

    def __init__(self, config: McpConfig) -> None:
        self.config = config
        self._connections: dict[str, McpConnection] = {}
        self._executors: dict[str, McpToolExecutor] = {}
        #: Registry the tools are registered into, set by :meth:`start`.
        self._registry = None
        self._started = False
        #: The in-flight re-sync, if any. One at a time: a server that changes its
        #: tool list twice in a second should cost one read of the new list, not
        #: two racing writes to the same registry.
        self._refresh_task: Optional[asyncio.Task] = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled and bool(self.config.servers)

    def tool_names(self) -> list[str]:
        """Every public tool name this manager currently offers.

        The servers' own tools plus the ones that describe them: both are
        registered into the same registry, so a name missing from here is a tool
        the default set never reaches.
        """
        return sorted(set(self._executors) | set(self._listing_names()))

    def _listing_names(self) -> list[str]:
        registry = self._registry
        if registry is None:
            return []
        return [cls.NAME for cls in LISTING_TOOLS if registry.get(cls.NAME) is not None]

    def connections(self) -> list[McpConnection]:
        """The servers that are connected right now, in configured order.

        Read from the live connections rather than by looking each configured
        entry up by name: two entries can carry one name, and a lookup would
        answer the same connection twice.
        """
        return [
            connection
            for connection in self._connections.values()
            if connection.connected
        ]

    def connection(self, server: str) -> Optional[McpConnection]:
        return self._connections.get(server)

    def describe(self) -> list[dict]:
        """One row per configured server: state, error, and its public tools."""
        rows: list[dict] = []
        seen: set[str] = set()
        for cfg in self.config.servers:
            if cfg.name in seen:
                # A duplicate entry owns no namespace of its own, so it would be
                # reported as a second row describing the first entry's connection.
                # One name, one row; the refusal is in the log.
                continue
            seen.add(cfg.name)
            connection = self._connections.get(cfg.name)
            if connection is None:
                rows.append({
                    "name": cfg.name,
                    "transport": cfg.transport,
                    "enabled": bool(cfg.enabled and self.config.enabled),
                    "state": "disabled" if not (cfg.enabled and self.config.enabled)
                    else "not started",
                    "error": "",
                    "tools": [],
                })
                continue
            owned = [
                public
                for public, exec_ in self._executors.items()
                if exec_.connection is connection
            ]
            rows.append({
                "name": cfg.name,
                "transport": cfg.transport,
                "enabled": bool(cfg.enabled and self.config.enabled),
                "state": connection.state,
                "error": connection.last_error or "",
                "tools": sorted(owned),
            })
        return rows

    async def start(self, registry) -> list[str]:
        """Connect every server and register what it publishes.

        :param registry: the daemon's tool registry.
        :returns: the public names added. The caller needs them because the
            default tool set is a separate list from the registry, and a name
            missing from both is a tool no turn can reach.
        """
        self._registry = registry
        self._started = True
        if not self.config.enabled:
            return []
        problems = [
            f"{cfg.name or '<unnamed>'}: {cfg.problem()}"
            for cfg in self.config.servers
            if cfg.problem()
        ]
        for problem in problems:
            logger.error("mcp: refusing a server entry — %s", problem)
        usable: list = []
        seen: set[str] = set()
        for cfg in self.config.servers:
            if cfg.problem():
                continue
            if cfg.name in seen:
                # Two entries with one name would share one tool namespace, so the
                # second would silently win the names the first had already claimed.
                # Refused by name, and the first entry keeps the namespace.
                logger.error(
                    "mcp: refusing a duplicate server name %r — the earlier entry "
                    "keeps the namespace; one name owns one set of tool names",
                    cfg.name,
                )
                continue
            seen.add(cfg.name)
            if cfg.enabled:
                usable.append(cfg)
        if not usable:
            return []
        fatal = await self._start_many(usable)
        if fatal:
            await self.stop()
            raise RuntimeError("; ".join(fatal))
        return self._sync_registry()

    def _usable_configured(self) -> dict[str, object]:
        """Configured, valid, first-name-wins entries."""
        configured: dict[str, object] = {}
        for cfg in self.config.servers:
            if cfg.problem() or cfg.name in configured:
                continue
            configured[cfg.name] = cfg
        return configured

    async def _start_many(self, cfgs: list) -> list[str]:
        """Open connections for ``cfgs`` and report the fatal ones."""
        fresh = [cfg for cfg in cfgs if cfg.name not in self._connections]
        for cfg in fresh:
            connection = McpConnection(cfg)
            connection.on_tools_changed(self._schedule_refresh)
            self._connections[cfg.name] = connection
        if not fresh:
            return []
        results = await asyncio.gather(
            *(self._connections[cfg.name].start() for cfg in fresh),
            return_exceptions=True,
        )
        fatal: list[str] = []
        for cfg, outcome in zip(fresh, results):
            if isinstance(outcome, BaseException):
                logger.error("mcp %s: start raised: %s", cfg.name, outcome)
                if cfg.fail_on_startup_error:
                    fatal.append(f"{cfg.name}: {outcome}")
                continue
            connection = self._connections[cfg.name]
            if not connection.connected:
                logger.error(
                    "mcp %s: not connected — %s", cfg.name,
                    connection.last_error or "unknown reason",
                )
                if cfg.fail_on_startup_error:
                    fatal.append(f"{cfg.name}: {connection.last_error}")
        return fatal

    async def apply_config(self, config: McpConfig) -> list[str]:
        """Adopt a changed ``[mcp]`` section: connect newly enabled, drop disabled.

        Servers that are still configured and enabled keep their live events;
        a server turned off is disconnected and its tools leave the registry.
        """
        self.config = config
        configured = self._usable_configured()
        for name, connection in list(self._connections.items()):
            cfg = configured.get(name)
            if cfg is None or not cfg.enabled or not config.enabled:
                try:
                    await connection.stop()
                except Exception:  # noqa: BLE001
                    logger.warning("mcp %s: stop failed", name, exc_info=True)
                self._connections.pop(name, None)
        if config.enabled:
            to_start = [
                cfg for name, cfg in configured.items()
                if cfg.enabled and name not in self._connections
            ]
            if to_start:
                await self._start_many(to_start)
        return self._sync_registry()

    async def ensure(self, names: list[str]) -> list[str]:
        """Connect any configured server in ``names`` that is not yet connected.

        Used by a session whose override enables a server that is disabled
        globally: its turn needs the server's tools, and the connection is
        shared with every other turn that later selects the same name.
        """
        if self._registry is None:
            return []
        configured = self._usable_configured()
        to_start = [
            configured[name] for name in names
            if name in configured and name not in self._connections
        ]
        if not to_start:
            return self.tool_names()
        await self._start_many(to_start)
        return self._sync_registry()

    def tool_names_for(self, servers: list[str] | None) -> list[str]:
        """The MCP tool names a turn selecting ``servers`` may use.

        ``None`` keeps every currently registered MCP tool (the pre-session
        behaviour). A list narrows to tools owned by those servers; the listing
        tools ride along only when one of the selected servers is connected, so
        an all-off session is offered no MCP surface at all.
        """
        if servers is None:
            return self.tool_names()
        allowed = set(servers)
        names = [
            public for public, exec_ in self._executors.items()
            if exec_.connection.name in allowed
        ]
        if any(
            connection.name in allowed and connection.connected
            for connection in self._connections.values()
        ):
            names.extend(self._listing_names())
        return sorted(set(names))

    def _sync_registry(self) -> list[str]:
        """Rebuild the registry entries from what the connections now publish.

        Names that vanished are removed, names that appeared are added, and the
        executors that survive are kept so a live turn holding one keeps working.
        """
        registry = self._registry
        if registry is None:
            return []
        wanted: dict[str, tuple[McpConnection, str]] = {}
        for connection in self._connections.values():
            if not connection.connected:
                continue
            for raw_name in sorted(connection.tools):
                wanted[public_tool_name(connection.name, raw_name)] = (
                    connection, raw_name,
                )

        for name in list(self._executors):
            if name not in wanted:
                registry.unregister(name)
                del self._executors[name]

        for public, (connection, raw_name) in wanted.items():
            existing = self._executors.get(public)
            if existing is not None and existing.raw_name == raw_name:
                continue
            # The server's instructions ride on exactly one of its tools: the
            # first by sorted raw name, so the carrier does not move between two
            # syncs of an unchanged server.
            carrier = connection.tools and raw_name == sorted(connection.tools)[0]
            executor = McpToolExecutor(
                connection, public, raw_name, carries_instructions=carrier,
            )
            registry.register(executor)
            self._executors[public] = executor

        # The tools that describe the servers are offered only while a server is
        # actually connected: an empty catalogue is what their absence says.
        has_server = any(c.connected for c in self._connections.values())
        for cls in LISTING_TOOLS:
            registered = registry.get(cls.NAME) is not None
            if has_server and not registered:
                registry.register(cls(self))
            elif not has_server and registered:
                registry.unregister(cls.NAME)
        return self.tool_names()

    def _schedule_refresh(self) -> None:
        """Queue one re-sync, unless one is already queued.

        Called from the connection's notification handler, which runs on the
        protocol's own receive path while the server that sent it waits: the
        re-list is a request of its own and cannot run there.
        """
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        try:
            self._refresh_task = asyncio.create_task(
                self.refresh(), name="mcp-refresh",
            )
        except RuntimeError:  # no running loop: a manager built but not started
            logger.debug("mcp: tool list changed with no loop to re-sync on")

    async def refresh(self) -> list[str]:
        """Re-read every connected server's tool list and rebuild the registry.

        Called when a server reports that its list changed, and available for a
        caller that knows it changed by other means.
        """
        for connection in self._connections.values():
            if connection.connected:
                try:
                    await connection.sync()
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "mcp %s: tool sync failed: %s", connection.name, exc,
                    )
        return self._sync_registry()

    async def settle(self) -> None:
        """Wait for a re-sync that a server's notification queued, if one is queued.

        A caller that has just changed what a server publishes — a test, or a
        host that reloaded the section — asks this instead of sleeping: the work
        is already scheduled, and this is when it is done.
        """
        task = self._refresh_task
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)

    async def call(self, public_name: str, arguments: dict):
        """Dispatch one call to the executor that owns ``public_name``."""
        executor = self._executors.get(public_name)
        if executor is None:
            return None
        return await executor.execute(arguments)

    async def stop(self) -> None:
        """Close every connection. Best effort, and never raises."""
        if not self._started:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        for connection in self._connections.values():
            try:
                await connection.stop()
            except Exception:  # noqa: BLE001
                logger.warning("mcp %s: stop failed", connection.name, exc_info=True)
        self._connections = {}
        registry = self._registry
        if registry is not None:
            for name in list(self._executors):
                registry.unregister(name)
            for cls in LISTING_TOOLS:
                registry.unregister(cls.NAME)
        self._executors = {}
        self._started = False
