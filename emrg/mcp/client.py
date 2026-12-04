"""One MCP server connection, held open for as long as the daemon lives.

The SDK's transports and ``ClientSession`` are async context managers, so a
connection that outlives a call has to be owned by a task: the task enters the
contexts, publishes the session it built, and waits there until the daemon asks
it to stop. Every caller — a tool executor, the tool-list sync, a resource read —
talks to the published session and never touches the contexts. Entering and
leaving them in different tasks is what breaks an ``anyio`` context, and that is
the shape this class exists to keep out of the call sites.

Reconnect is bounded exponential backoff, and it is *automatic*: a server that
dies while the daemon runs is retried, because the alternative is tools that
silently stop working until the host restarts the daemon. The attempt budget
resets after a connection has stayed up longer than the backoff ceiling, so a
server that flaps once an hour is not eventually abandoned.

Two things are deliberately not done here. Tool results are parsed for their text
and images; the wire's own content blocks never reach a tool executor. And nothing
is imported from ``emrg.server``: this package knows the protocol, not the agent.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from emrg.mcp.config import McpServerConfig
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

#: Environment names a spawned server does not inherit. A server is a third
#: party, and the daemon's environment carries the model credential; a server
#: that needs a credential of its own is given one in its config's ``env``.
_SECRET_MARKERS = ("API_KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")

#: Substrings that mark a variable as this agent's own. Never inherited.
_OWN_MARKERS = ("EMRG_",)

#: How long a single connect-and-handshake may take before it is called a failure.
CONNECT_TIMEOUT_SECONDS = 30.0


def child_env(extra: dict[str, str]) -> dict[str, str]:
    """The environment a spawned MCP server inherits.

    The parent environment minus credential-shaped names and this agent's own
    markers, plus whatever the entry declared. The subtraction is what keeps a
    third-party server from reading the model key by accident; the addition is
    how a server that needs its own key gets one.
    """
    scrubbed: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in _SECRET_MARKERS):
            continue
        if any(marker in upper for marker in _OWN_MARKERS):
            continue
        scrubbed[key] = value
    scrubbed.update(extra)
    return scrubbed


@dataclass
class McpTool:
    """One tool as the server published it."""

    raw_name: str
    description: str
    parameters: dict


@dataclass
class McpResult:
    """What one tool call produced, already flattened off the wire."""

    text: str = ""
    error: bool = False
    #: Files an image or audio block was written to, in the order received. The
    #: paths are absolute so a GUI can render them the way it renders any other.
    attachments: list[str] = field(default_factory=list)


def _save_block(data: bytes, suffix: str, stem: str) -> str:
    """Write one binary content block where a client can read it back.

    Images travel as base64 on this protocol and this agent hands pictures to a
    model as paths, so the bytes become a file. The directory is shared rather
    than per-session: a connection has no session to belong to, and a path the
    host can open is worth more than a directory that is tidier.
    """
    directory = Path(tempfile.gettempdir()) / "emrg-mcp-attachments"
    directory.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)[:48]
    target = directory / f"{safe}{suffix}"
    counter = 0
    while True:
        if not target.exists():
            break
        # The name is taken, and the *kind* of what took it decides whether this
        # write could ever return: a FIFO or a device left in this shared
        # directory blocks, and this runs on the event loop. So the kind is asked
        # rather than existence alone — both cases end the same way (the next
        # name), and the log is what says which one happened.
        kind = non_regular_kind(target)
        if kind is not None:
            logger.warning("mcp: %s is a %s; writing beside it", target, kind)
        counter += 1
        target = directory / f"{safe}-{counter}{suffix}"
    target.write_bytes(data)
    return str(target)


_SUFFIX_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/wav": ".wav",
    "audio/mp3": ".mp3",
    "audio/mpeg": ".mp3",
}


def render_result(result: Any, server: str, tool: str) -> McpResult:
    """Flatten one ``CallToolResult`` into text plus attachments.

    Every block kind the protocol defines is answered: text as itself, an image
    or an audio clip as a saved file named in the text, an embedded resource as
    its own text or a named file, a resource link as its URI. A kind this build
    does not know is named rather than dropped, so a server that grows one does
    not become a tool that silently answers nothing.
    """
    out = McpResult()
    lines: list[str] = []
    blocks = getattr(result, "content", None) or []
    for block in blocks:
        kind = getattr(block, "type", "")
        if kind == "text":
            lines.append(getattr(block, "text", ""))
        elif kind in ("image", "audio"):
            mime = getattr(block, "mime_type", "") or ""
            raw = getattr(block, "data", "") or ""
            try:
                payload = base64.b64decode(raw, validate=True)
            except Exception:
                lines.append(f"[{kind} block could not be decoded as base64]")
                continue
            path = _save_block(
                payload, _SUFFIX_BY_MIME.get(mime, ".bin"), f"{server}-{tool}",
            )
            out.attachments.append(path)
            lines.append(f"[{kind} {mime or 'unknown type'} written to {path}]")
        elif kind == "resource":
            resource = getattr(block, "resource", None)
            text = getattr(resource, "text", None)
            if text is not None:
                lines.append(text)
            else:
                mime = getattr(resource, "mime_type", "") or ""
                raw = getattr(resource, "blob", "") or ""
                uri = getattr(resource, "uri", "")
                try:
                    payload = base64.b64decode(raw, validate=True)
                except Exception:
                    lines.append(f"[resource {uri} could not be decoded]")
                    continue
                path = _save_block(
                    payload, _SUFFIX_BY_MIME.get(mime, ".bin"), f"{server}-resource",
                )
                out.attachments.append(path)
                lines.append(f"[resource {uri} written to {path}]")
        elif kind == "resource_link":
            lines.append(f"[resource link {getattr(block, 'uri', '')}]")
        else:
            lines.append(f"[{kind or 'unknown'} content block]")

    out.text = "\n".join(line for line in lines if line != "")
    if not out.text and not out.attachments:
        out.text = "(the server returned no content)"
    # Every field is read by the name the SDK's own model gives it. The wire
    # spells these camelCase and the models spell them snake_case, so a reader
    # written against the wire's spelling finds `None` for all of them and
    # silently answers an empty result — which is how an empty schema, an
    # unpaginated list and a lost error flag all look like a server's choice.
    structured = getattr(result, "structured_content", None)
    # Only when the blocks said nothing: a server that answers both ways sends
    # the same value twice, and a duplicate spends prompt on nothing. Writing
    # this as `if not out.text … elif` would append in both cases — the second
    # arm absorbs the case the first one exists to separate.
    if structured and not out.text:
        out.text = f"structuredContent: {structured}"
    out.error = bool(getattr(result, "is_error", False))
    return out


class McpConnection:
    """The live link to one server: its task, its session, its tool list.

    Construct, then ``await start()``. A connection that failed to start is not
    an error the caller must handle — ``state`` says what happened and
    ``last_error`` says why, so a daemon can log it and carry on.
    """

    def __init__(self, config: McpServerConfig) -> None:
        self.config = config
        self.state = "idle"
        self.last_error: Optional[str] = None
        self.instructions = ""
        self._tools: dict[str, McpTool] = {}
        self._session: Any = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        #: Raised when the published tool list changes, so a caller can rebuild
        #: the catalogue without polling the server.
        self.tools_changed = asyncio.Event()
        #: Called — not awaited — when the server says its tool list moved. A
        #: plain call and not a coroutine because the caller is a protocol
        #: notification handler, which the server's own request is waiting on:
        #: awaiting a re-list there would make this client's answer depend on a
        #: request the server has not answered yet.
        self._change_callbacks: list[Callable[[], None]] = []

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def tools(self) -> dict[str, McpTool]:
        return dict(self._tools)

    @property
    def connected(self) -> bool:
        return self.state == "ready" and self._session is not None

    async def start(self) -> bool:
        """Begin the background task and wait for the first handshake.

        :returns: whether the connection is usable. A failure is reported here
            rather than raised, because the caller decides what a dead server
            costs — usually one log line and one absent tool set.
        """
        self._task = asyncio.create_task(self._run(), name=f"mcp-{self.name}")
        try:
            await asyncio.wait_for(self._ready.wait(), CONNECT_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            self.state = "failed"
            self.last_error = (
                f"no handshake within {CONNECT_TIMEOUT_SECONDS:.0f}s"
            )
        return self.connected

    async def _run(self) -> None:
        """Own the transports for the connection's whole life, reconnecting."""
        attempts = 0
        delay = self.config.reconnect_initial_ms / 1000.0
        while not self._stop.is_set():
            started_at = asyncio.get_running_loop().time()
            try:
                await self._hold()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a dead server is data, not a crash
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.state == "idle":
                    self.state = "failed"
                logger.warning("mcp %s: connection ended: %s", self.name, self.last_error)
            finally:
                self._session = None
                if self.state == "ready":
                    self.state = "closed"
            if self._stop.is_set():
                return
            if not self.config.reconnect_enabled:
                self.state = "failed"
                self._ready.set()
                return
            # A connection that stayed up past the backoff ceiling was healthy,
            # so the next outage starts from a fresh budget rather than from the
            # count a previous outage left behind.
            uptime = asyncio.get_running_loop().time() - started_at
            if uptime >= self.config.reconnect_max_ms / 1000.0:
                attempts = 0
                delay = self.config.reconnect_initial_ms / 1000.0
            attempts += 1
            if attempts > self.config.reconnect_max_attempts:
                self.state = "failed"
                self.last_error = (
                    f"gave up after {self.config.reconnect_max_attempts} "
                    f"reconnect attempts"
                )
                logger.error("mcp %s: %s", self.name, self.last_error)
                self._ready.set()
                return
            self.state = "reconnecting"
            self._ready.set()
            logger.info(
                "mcp %s: reconnecting in %.1fs (attempt %d/%d)",
                self.name, delay, attempts, self.config.reconnect_max_attempts,
            )
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
                return
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.config.reconnect_max_ms / 1000.0)

    async def _hold(self) -> None:
        """Enter the transport and session, publish, then wait for the stop."""
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        timeout = self.config.call_timeout_ms / 1000.0
        if self.config.transport == "stdio":
            params = StdioServerParameters(
                command=self.config.command,
                args=list(self.config.args),
                env=child_env(self.config.env),
                cwd=self.config.cwd or None,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(
                    read, write, read_timeout_seconds=timeout,
                    message_handler=self._on_message,
                ) as session:
                    await self._session_life(session)
        else:
            import httpx2
            from mcp.client.streamable_http import streamable_http_client

            # Headers ride the HTTP client, not the transport: this SDK's
            # `streamable_http_client` takes a client whose defaults it uses, and
            # has no header argument of its own.
            http_client = (
                httpx2.AsyncClient(headers=dict(self.config.headers))
                if self.config.headers else None
            )
            try:
                async with streamable_http_client(
                    self.config.url, http_client=http_client,
                ) as streams:
                    read, write = streams[0], streams[1]
                    async with ClientSession(
                        read, write, read_timeout_seconds=timeout,
                        message_handler=self._on_message,
                    ) as session:
                        await self._session_life(session)
            finally:
                if http_client is not None:
                    await http_client.aclose()

    async def _session_life(self, session: Any) -> None:
        """Publish the handshake, listen for changes, then wait for the stop.

        A server on the current protocol announces a changed tool list on a
        ``subscriptions/listen`` stream instead of broadcasting it, so the stream
        is opened here and read in its own task. Entering and leaving a stream is
        a context manager, and a connection outlives any one call, so the task is
        what keeps it open for the session's life.
        """
        await self._publish(session)
        watcher = asyncio.create_task(
            self._watch(session), name=f"mcp-watch-{self.name}",
        )
        try:
            await self._stop.wait()
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher

    async def _watch(self, session: Any) -> None:
        """Read the change stream until it ends, reporting each change.

        A protocol that predates the stream raises ``ListenNotSupportedError``
        here and the older broadcast path in :meth:`_on_message` covers it, so
        both eras of server reach the same callback. A lost stream is reported as
        a change too: the server may have changed its list while this client was
        not listening, so the next re-list is due either way.
        """
        from mcp.client.subscriptions import (
            ListenNotSupportedError,
            SubscriptionLost,
            listen,
        )

        try:
            async with listen(session, tools_list_changed=True) as subscription:
                async for _event in subscription:
                    self._mark_tools_changed()
        except ListenNotSupportedError:
            logger.debug(
                "mcp %s: no change stream at protocol %s; using its broadcasts",
                self.name, getattr(session, "protocol_version", "?"),
            )
        except SubscriptionLost as exc:
            logger.info("mcp %s: change stream lost (%s); re-listing", self.name, exc)
            self._mark_tools_changed()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a watcher never fails the session
            logger.warning("mcp %s: change stream failed: %s", self.name, exc)

    def _mark_tools_changed(self) -> None:
        """Record that the catalogue is stale and tell whoever listens."""
        self.tools_changed.set()
        for callback in list(self._change_callbacks):
            try:
                callback()
            except Exception:  # noqa: BLE001 — a listener must not fail the wire
                logger.warning("mcp %s: change listener failed", self.name, exc_info=True)

    async def _publish(self, session: Any) -> None:
        """Handshake, read the server's own words, and sync the tool list."""
        init = await session.initialize()
        self.instructions = self._bounded_instructions(
            getattr(init, "instructions", "") or ""
        )
        self._session = session
        await self.sync()
        self.state = "ready"
        self._ready.set()
        logger.info(
            "mcp %s: connected (%d tool(s))", self.name, len(self._tools),
        )

    def on_tools_changed(self, callback: Callable[[], None]) -> None:
        """Register what to call when the server's tool list moves."""
        self._change_callbacks.append(callback)

    async def _on_message(self, message: Any) -> None:
        """Handle one server notification.

        Only the tool list matters to this caller: a server that swaps a tool
        mid-session leaves the registry describing an older server, so the
        catalogue is rebuilt rather than waiting for the host to restart the
        daemon. The re-list runs in its own task — see `_change_callbacks` — and
        every other notification is left to the SDK, which has already parsed and
        routed it.
        """
        if getattr(message, "method", "") != "notifications/tools/list_changed":
            return
        logger.info("mcp %s: server reports its tool list changed", self.name)
        self._mark_tools_changed()

    def _bounded_instructions(self, text: str) -> str:
        """The server's instructions, cut to the configured byte budget."""
        limit = self.config.max_instruction_bytes
        if limit <= 0:
            return ""
        encoded = text.encode("utf-8")
        if len(encoded) <= limit:
            return text
        # Cut on a character boundary: decoding a half character would throw.
        return encoded[:limit].decode("utf-8", errors="ignore") + "\n[truncated]"

    async def sync(self) -> dict[str, McpTool]:
        """Re-read the server's tool list, following its pagination cursors.

        :returns: the tools now published. An unchanged list raises nothing; a
            changed one sets the `tools_changed` event.
        """
        session = self._session
        if session is None:
            return self._tools
        discovered: dict[str, McpTool] = {}
        cursor = None
        while True:
            page = await session.list_tools(params={"cursor": cursor} if cursor else None)
            for tool in getattr(page, "tools", []) or []:
                raw = getattr(tool, "name", "")
                if not raw:
                    continue
                discovered[raw] = McpTool(
                    raw_name=raw,
                    description=getattr(tool, "description", "") or "",
                    parameters=getattr(tool, "input_schema", None) or {
                        "type": "object", "properties": {},
                    },
                )
            cursor = getattr(page, "next_cursor", None)
            if not cursor:
                break
        if set(discovered) != set(self._tools):
            self.tools_changed.set()
        self._tools = discovered
        return discovered

    async def call(self, raw_name: str, arguments: dict) -> McpResult:
        """Run one tool by the name the server published.

        A call on a connection that is not ready rebuilds it first: the round
        the model spent choosing this tool should not be lost to a link that
        dropped between two messages.
        """
        if not self.connected:
            if self._task is not None and not self._task.done():
                # The loop is already retrying; wait for it rather than opening
                # a second connection to the same server.
                try:
                    await asyncio.wait_for(
                        self._ready.wait(), CONNECT_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    pass
            if not self.connected:
                return McpResult(
                    text=(
                        f"MCP server {self.name!r} is not connected"
                        f"{': ' + self.last_error if self.last_error else ''}. "
                        f"No call was sent."
                    ),
                    error=True,
                )
        session = self._session
        try:
            result = await session.call_tool(
                raw_name, arguments, read_timeout_seconds=self.config.call_timeout_ms / 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            return McpResult(
                text=f"MCP call {self.name}/{raw_name} failed: {type(exc).__name__}: {exc}",
                error=True,
            )
        return render_result(result, self.name, raw_name)

    async def read_resource(self, uri: str) -> str:
        """Read one resource by URI and flatten it to text."""
        if not self.connected:
            return f"MCP server {self.name!r} is not connected. Nothing was read."
        try:
            result = await self._session.read_resource(uri)
        except Exception as exc:  # noqa: BLE001
            return f"MCP resource read {uri} failed: {type(exc).__name__}: {exc}"
        parts: list[str] = []
        for item in getattr(result, "contents", []) or []:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(text)
                continue
            mime = getattr(item, "mime_type", "") or ""
            blob = getattr(item, "blob", "") or ""
            try:
                payload = base64.b64decode(blob, validate=True)
            except Exception:
                parts.append(f"[resource {getattr(item, 'uri', uri)} could not be decoded]")
                continue
            path = _save_block(
                payload, _SUFFIX_BY_MIME.get(mime, ".bin"), f"{self.name}-resource",
            )
            parts.append(f"[resource {getattr(item, 'uri', uri)} written to {path}]")
        return "\n".join(parts) or "(the resource was empty)"

    async def list_resources(self, cursor: Optional[str] = None) -> str:
        """List the resources this server publishes, as text for the model."""
        if not self.connected:
            return f"MCP server {self.name!r} is not connected. Nothing was listed."
        try:
            page = await self._session.list_resources(
                params={"cursor": cursor} if cursor else None,
            )
        except Exception as exc:  # noqa: BLE001
            return f"MCP resource list failed: {type(exc).__name__}: {exc}"
        rows = [
            f"- {getattr(r, 'uri', '')}  {getattr(r, 'name', '')}"
            for r in (getattr(page, "resources", []) or [])
        ]
        nxt = getattr(page, "next_cursor", None)
        if nxt:
            rows.append(f"(more: cursor {nxt})")
        return "\n".join(rows) or "(no resources published)"

    async def list_resource_templates(self, cursor: Optional[str] = None) -> str:
        """List the parameterised URI templates this server publishes."""
        if not self.connected:
            return f"MCP server {self.name!r} is not connected. Nothing was listed."
        try:
            page = await self._session.list_resource_templates(
                params={"cursor": cursor} if cursor else None,
            )
        except Exception as exc:  # noqa: BLE001
            return f"MCP template list failed: {type(exc).__name__}: {exc}"
        rows = [
            f"- {getattr(t, 'uri_template', '')}  {getattr(t, 'name', '')}"
            for t in (getattr(page, "resource_templates", []) or [])
        ]
        nxt = getattr(page, "next_cursor", None)
        if nxt:
            rows.append(f"(more: cursor {nxt})")
        return "\n".join(rows) or "(no resource templates published)"

    async def stop(self) -> None:
        """Ask the task to leave its contexts and wait for it to finish."""
        self._stop.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, CONNECT_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        except Exception:  # noqa: BLE001 — teardown never raises at the caller
            logger.warning("mcp %s: stop raised", self.name, exc_info=True)
        self.state = "stopped"

    def set_sync_result(self, tools: dict[str, McpTool]) -> None:
        """Record a tool list a caller obtained outside :meth:`sync`."""
        self._tools = tools
