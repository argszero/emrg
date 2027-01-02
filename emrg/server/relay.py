"""The daemon's link to the relay service, and the machine's presence on it.

Host request, 2026-12-14: `账号A1` 在 S1、S2 上登录，希望在 S1 上看到 S2 的会话、知道 S2 的 emrg
是否在跑，并能打开那个会话继续对话。Neither machine has a public address — measured on this
host the same day, one local UDP socket was answered by three different external ports, so hole
punching would fail on exactly the networks this is for. The service relays, and this module is
the daemon's end of it.

What this side does
-------------------
* **One outbound connection, kept open.** A daemon that is running is a daemon with this
  connection up; that *is* the answer to 「S2 的 emrg 启动了没有」, and it is a fact rather than a
  probe. Nothing listens here, so no new port opens on the host's machine.
* **It publishes a listing, and nothing else.** Agents (name and directory) and sessions (id,
  title, timestamps, message count) — the titles a person reads to pick a conversation. No
  message content leaves the machine until a tunnel is opened, and then it is the tunnel's own
  frames, relayed unread.
* **The roster comes back.** The service tells every connected machine of the account which of
  its siblings are connected and what they published, so `list_machines` answers from a cache
  this link keeps rather than from a request per call.
* **A tunnel becomes a client.** When another machine opens a session here, the service sends
  `open_tunnel`; this side hands the daemon a socket-shaped object whose first frame is a
  synthetic `auth`, and from there `EmrgServer._handle_client` runs the turn exactly as it does
  for a local window. That is the whole trick: the daemon's protocol is unchanged, and a remote
  window is a client that happens to arrive through the service.

Why a synthetic `auth` frame
----------------------------
`_handle_client` begins every connection by asking for one, and it is right to: it cannot know
who dialled it. A tunnel has already been authenticated twice by the time it reaches here — once
by the service (the account) and once by that machine's own token — so this side primes the
socket with the frame the loop expects. The token is this daemon's own `_auth_token`, never one
that travelled over the network.

A link that cannot reach the service is not an error the host must act on: the machine works
alone as it always has, and the next attempt is a minute away. Every failure is logged once per
transition, because a daemon that logs a dead network every ten seconds buries everything else.
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import quote
from pathlib import Path
from typing import Optional

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from emrg.server.remote_config import (
    API_PREFIX,
    DEFAULT_BASE_URL,
    MACHINE_HEADER,
    read_auth,
)

logger = logging.getLogger(__name__)

#: How long to wait before dialling again after a failure, and the ceiling that backoff climbs to.
#: A daemon that restarts the service must not meet a reconnect storm, and a host who starts a
#: second machine wants it visible in a minute rather than in an hour.
RECONNECT_FIRST_SECONDS = 5.0
RECONNECT_MAX_SECONDS = 60.0

#: The prefix a client uses to name another machine's session: ``remote|<machine_id>|<session_id>``.
#: It has to be distinguishable inside a session id, because every existing client path is keyed by
#: one string; `|` is not a character a session id can carry (`session_id_refusal_reason`).
REMOTE_PREFIX = "remote|"


def split_remote(session_id: str) -> tuple[str, str] | None:
    """``(machine_id, session_id)`` for a remote id, or ``None`` for a local one."""
    if not session_id.startswith(REMOTE_PREFIX):
        return None
    rest = session_id[len(REMOTE_PREFIX):]
    machine, _, target = rest.partition("|")
    if not machine or not target:
        return None
    return machine, target


def remote_session_id(machine: str, session: str) -> str:
    """The id a client and a daemon agree on for one session on another machine."""
    return f"{REMOTE_PREFIX}{machine}|{session}"


class TunnelSocket:
    """A daemon-side client connection whose other end is the relay service.

    Only the three methods `EmrgServer._handle_client` and `_send` call are here — `recv`, `send`
    and `close` — because a bigger surface would be a second protocol to keep in step. Frames
    arrive from the service already unwrapped; what this class adds is the first one.
    """

    def __init__(self, *, tunnel: str, send_frame, cwd: str = "") -> None:
        self._tunnel = tunnel
        self._send_frame = send_frame
        #: The directory the session lives in on this machine. Filled into frames that arrive
        #: without one — see `_with_cwd`.
        self._cwd = cwd
        self._inbox: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._closed = False

    def deliver(self, payload: str) -> None:
        """Hand one frame from the service to whoever is reading this connection."""
        if not self._closed:
            self._inbox.put_nowait(payload)

    def end(self) -> None:
        """The service closed the tunnel: a reader gets ``None`` and the loop ends as it does for
        a client that disconnected."""
        if not self._closed:
            self._closed = True
            self._inbox.put_nowait(None)

    async def recv(self) -> str:
        item = await self._inbox.get()
        if item is None:
            # `_handle_client` catches `ConnectionClosed` as "the client went away", which is
            # exactly what happened.
            raise ConnectionClosed(None, None)
        return self._with_cwd(item)

    def _with_cwd(self, payload: str) -> str:
        """Give a frame the directory the dialling machine could not know.

        The other end strips `cwd` on the way out — a path over there does not exist here — and
        every session-scoped command this daemon serves asks for one (`resume_session`,
        `list_history`, `task`). This machine already resolved it when it accepted the tunnel
        (`_open_tunnel`), so it is supplied here rather than guessed on the far side.
        """
        if not self._cwd:
            return payload
        try:
            frame = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            return payload
        if isinstance(frame, dict) and frame.get("session_id") and not frame.get("cwd"):
            frame["cwd"] = self._cwd
            return json.dumps(frame, ensure_ascii=False)
        return payload

    async def send(self, data: str) -> None:
        if self._closed:
            raise ConnectionClosed(None, None)
        await self._send_frame(self._tunnel, data)

    async def close(self) -> None:
        self._closed = True

    def prime_auth(self, token: str) -> None:
        """Put the frame `_handle_client` opens with in front of anything the service sends.

        Documented at the module's head: a tunnel has been authenticated by the service and by
        this machine's own token, so the loop is handed the frame it asks for rather than being
        taught a second way in.
        """
        self._inbox.put_nowait(json.dumps({"type": "auth", "token": token}))


#: How long a `mail` frame waits for the other machine's `mail_result` before the
#: caller is told the service did not answer. The service carries the frame; this is
#: the whole of our part of the round trip.
MAIL_TIMEOUT_SECONDS = 10


class RelayLink:
    """This machine's presence on the relay service, and the tunnels that arrive through it."""

    def __init__(
        self,
        server,
        *,
        token: str,
        machine_id: str,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        self._server = server
        self._token = token
        self._machine_id = machine_id
        self._base = (
            base_url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
            + API_PREFIX
        )
        self._url = self._base + "/relay/daemon"
        self.clients = ClientTunnels()
        #: What the service last told us about this account's machines. Read by `list_machines`,
        #: so a client's answer costs no network round trip.
        self.machines: list[dict] = []
        #: What the service last told us about this account's groups: the roster frame, carried
        #: here the way `machines` is. The `group` tool reads it, so a listing costs no round trip
        #: and no polling; a group that has been deleted is simply not in it.
        self.groups: list[dict] = []
        #: Live tunnels, by the service's own id. Kept so a `tunnel_frame` finds its socket and a
        #: `tunnel_closed` can end it.
        self._tunnels: dict[str, TunnelSocket] = {}
        #: `mail` frames waiting for their `mail_result`, by request id.
        self._mail_waiting: dict[str, asyncio.Future] = {}
        self._ws = None
        self._closed = False

    # ── the connection ────────────────────────────────────────────────

    async def run(self) -> None:
        """Dial, serve, and dial again — until the daemon stops."""
        delay = RECONNECT_FIRST_SECONDS
        failing = False
        while not self._closed:
            try:
                await self._session()
                failing = False
                delay = RECONNECT_FIRST_SECONDS
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — one link, never the daemon
                # Logged on the transition, not on every attempt: a machine on a train would
                # otherwise fill emrgd.log with one line per ten seconds.
                if not failing:
                    logger.info("relay: not connected (%s) — retrying in the background", exc)
                    failing = True
                else:
                    logger.debug("relay: still not connected (%s)", exc)
            if self._closed:
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    def _headers(self) -> dict[str, str]:
        """Who is asking: the account's token, and which machine is asking.

        Both sockets this daemon opens to the service carry them. A tunnel dialled without them
        is refused at the handshake with HTTP 401 (measured 2026-12-15 on this host), and that
        refusal reaches the host as a remote conversation that will not open.
        """
        return {"Authorization": f"Bearer {self._token}", MACHINE_HEADER: self._machine_id}

    async def _session(self) -> None:
        """One connection, from the handshake to the close."""
        async with connect(
            self._url,
            additional_headers=self._headers(),
            # A machine id that is not a header is not a connection: the service refuses it with
            # a 400 and this raises, which the caller reports as "not connected".
            open_timeout=15,
            ping_interval=20,
            ping_timeout=60,
            max_size=16 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            logger.info("relay: connected to %s as %s", self._url, self._machine_id)
            await self._publish_listing()
            async for raw in ws:
                try:
                    frame = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    logger.warning("relay: unparseable frame from the service")
                    continue
                await self._handle(frame)
        self._ws = None

    def close(self) -> None:
        self._closed = True

    # ── carrying a client's remote conversation ───────────────────────

    def _session_url(self, machine: str, session: str) -> str:
        return (
            f"{self._base}/relay/session"
            f"?machine={quote(machine, safe='')}&session={quote(session, safe='')}"
        )

    async def carry(self, client_ws, machine: str, session: str, data: dict) -> bool:
        """Send one client frame to another machine's daemon, opening the tunnel if needed.

        False means the tunnel could not be opened, and the client has been told why — the caller
        stops there. The frame is otherwise the client's own, unread: what a `task` means is the
        remote daemon's business, and this machine is only the way there.
        """
        key = remote_session_id(machine, session)

        async def _dial() -> Optional[ClientTunnel]:
            try:
                return await self.clients.dial(
                    client_ws=client_ws, machine=machine, session=session,
                    url=self._session_url(machine, session),
                    headers=self._headers(),
                )
            except Exception as exc:  # noqa: BLE001 — one conversation, not the daemon
                logger.info("relay: could not open %s: %s", key, exc)
                await self._tell_client(client_ws, {
                    "type": "error",
                    "session_id": key,
                    "error": (
                        f"could not reach machine {machine[:12]}: {exc}. That machine's EMRG may "
                        "have stopped since the roster was read."
                    ),
                })
                return None

        tunnel = self.clients.get(client_ws, key)
        if tunnel is None:
            tunnel = await _dial()
            if tunnel is None:
                return False
        if not await tunnel.forward(data):
            # The tunnel died between the lookup and this frame (a service restart, a
            # dropped link). One fresh dial, one retry; a frame that still cannot be sent
            # is reported rather than swallowed — a request vanishing with no error is
            # what left a remote turn showing as running for minutes (2026-12-16).
            self.clients.forget(client_ws, key)
            tunnel = await _dial()
            if tunnel is None or not await tunnel.forward(data):
                await self._tell_client(client_ws, {
                    "type": "error",
                    "session_id": key,
                    "error": "the tunnel to that machine closed; try again",
                })
                return False
        return True

    async def _tell_client(self, client_ws, frame: dict) -> None:
        try:
            await client_ws.send(json.dumps(frame, ensure_ascii=False))
        except (ConnectionClosed, OSError):
            return

    # ── the roster ────────────────────────────────────────────────────

    def listing(self) -> dict:
        """What this machine tells the account about itself.

        Titles and timestamps only. A session's messages are the one thing that does not travel
        here: a listing that carried them would put every conversation of every machine of an
        account on the service's disk, which is not what a roster is for.
        """
        from emrg.session import Session

        agents: list[dict] = []
        sessions: list[dict] = []
        for entry in self._server._agents.entries():
            path = entry.get("path", "")
            name = entry.get("name", "")
            if not path:
                continue
            agents.append({"name": name, "path": path, "aid": str(entry.get("aid") or "")})
            try:
                rows = Session.list_sessions(Path(path))
            except (OSError, ValueError):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sessions.append({
                    "session_id": row.get("session_id", ""),
                    "agent": name,
                    "aid": str(entry.get("aid") or ""),
                    "title": row.get("title", ""),
                    "updated_at": row.get("updated_at", ""),
                    "message_count": row.get("message_count", 0),
                })
        return {
            "machine_id": self._machine_id,
            "agents": agents,
            "sessions": sessions,
        }

    async def _publish_listing(self) -> None:
        if self._ws is None:
            return
        await self._ws.send(json.dumps(
            {"type": "listing", "listing": self.listing()}, ensure_ascii=False,
        ))

    # ── the frames ────────────────────────────────────────────────────

    async def _handle(self, frame: dict) -> None:
        kind = frame.get("type")
        if kind == "machines":
            machines = frame.get("machines")
            self.machines = machines if isinstance(machines, list) else []
            return
        if kind == "open_tunnel":
            await self._open_tunnel(
                str(frame.get("tunnel") or ""), str(frame.get("session") or ""),
            )
            return
        if kind == "tunnel_frame":
            sock = self._tunnels.get(str(frame.get("tunnel") or ""))
            if sock is not None:
                sock.deliver(str(frame.get("payload") or ""))
            return
        if kind == "tunnel_closed":
            sock = self._tunnels.pop(str(frame.get("tunnel") or ""), None)
            if sock is not None:
                sock.end()
            return
        if kind == "mail":
            # Another machine of this account wrote to one of ours: the daemon answers
            # it, and the answer goes back as `mail_result` on its own.
            await self._server._handle_mail_frame(frame)
            return
        if kind == "groups":
            # The account's group roster. The daemon acts on it: a group of this machine without a
            # gardener gets one, and a pause or a delete takes the gardener's schedule away.
            groups = frame.get("groups")
            self.groups = groups if isinstance(groups, list) else []
            await self._server._on_groups()
            return
        if kind == "group_item":
            # The board lives on one machine; this is another machine asking it for one item.
            await self._server._handle_group_item_frame(frame)
            return
        if kind in ("mail_result", "group_item_result"):
            # Both answers ride the same wait: whatever was asked for, the asker is keyed by the
            # request id it sent.
            waiting = self._mail_waiting.pop(str(frame.get("request_id") or ""), None)
            if waiting is not None and not waiting.done():
                waiting.set_result(frame)
            return

    async def _open_tunnel(self, tunnel: str, session: str) -> None:
        """Accept one tunnel: run it as a client connection on this daemon.

        A refusal is named and sent back, because the machine on the other end is a person's
        window that would otherwise wait out a timeout to learn nothing.
        """
        if not tunnel:
            return
        if not session:
            await self._refuse(tunnel, "no session was named")
            return
        # The session must exist here. `_get_or_create_session` would create one, which would let a
        # mistyped id on another machine plant an empty conversation on this one.
        _cwd, session_obj = self._locate(session)
        if session_obj is None:
            await self._refuse(tunnel, f"no session {session!r} on this machine")
            return
        sock = TunnelSocket(tunnel=tunnel, send_frame=self._send_payload, cwd=_cwd or "")
        sock.prime_auth(self._server._auth_token)
        self._tunnels[tunnel] = sock
        await self._ws_send({"type": "tunnel_ready", "tunnel": tunnel})
        logger.info("relay: tunnel %s opened on session %s", tunnel, session)
        # The daemon's own client loop, unchanged: it sees a connection that has already sent
        # `auth`, and a session it already knows.
        asyncio.create_task(self._server._handle_client(sock))

    def _locate(self, session_id: str):
        """The session and its directory, from this machine's own register and index."""
        from emrg.session import Session
        from emrg.sessions_index import _load, sessions_index_path

        index = _load(sessions_index_path())
        entry = index.get(session_id) if isinstance(index, dict) else None
        if not isinstance(entry, str) or not entry:
            return None, None
        # The kind first: a `meta.json` that is a FIFO blocks the read until a peer appears, and
        # this runs on the daemon's event loop — the same rule every other reader here follows.
        from emrg.tools.base import non_regular_kind

        meta_path = Path(entry) / "meta.json"
        if non_regular_kind(meta_path) is not None:
            return None, None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        cwd = meta.get("cwd") if isinstance(meta, dict) else None
        if not isinstance(cwd, str) or not cwd:
            return None, None
        try:
            return cwd, Session.load(session_id, Path(cwd))
        except (OSError, ValueError):
            return None, None

    async def _refuse(self, tunnel: str, reason: str) -> None:
        await self._ws_send({"type": "tunnel_closed", "tunnel": tunnel, "reason": reason})

    async def _send_payload(self, tunnel: str, payload: str) -> None:
        await self._ws_send({"type": "tunnel_frame", "tunnel": tunnel, "payload": payload})

    async def _ws_send(self, frame: dict) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps(frame, ensure_ascii=False))
        except (ConnectionClosed, OSError):
            logger.debug("relay: the service connection went away while sending")

    async def send_mail(self, frame: dict) -> Optional[dict]:
        """Send one `mail` frame and wait for its `mail_result`, or ``None``.

        ``None`` is "no answer": this machine is not on the relay service, or the
        service did not route the frame back within MAIL_TIMEOUT_SECONDS. The caller
        turns that into a sentence; nothing is retried here, because a letter
        delivered twice is worse than one reported undelivered.
        """
        ws = self._ws
        if ws is None:
            return None
        request_id = str(frame.get("request_id") or "")
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._mail_waiting[request_id] = future
        try:
            await self._ws_send(frame)
            return await asyncio.wait_for(future, MAIL_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return None
        finally:
            self._mail_waiting.pop(request_id, None)

    async def send_mail_result(self, frame: dict) -> None:
        """The answer to a `mail` frame this machine was handed."""
        await self._ws_send(frame)



# ── the client's end: a remote session as a keyword in one local id ───────────

#: The frame keys that name a session. Rewriting them is the whole of the projection: a client and
#: a daemon both key their state by this string, so one of them must translate at the boundary.
_SESSION_KEYS = ("session_id", "cancel_sid")


class ClientTunnel:
    """One client's connection to one remote session, through the service.

    A client (the GUI, the TUI) knows a remote conversation by `remote|<machine>|<session>`. The
    daemon on the other end knows it by `<session>`. This class sits between them: it strips the
    prefix on the way out and puts it back on the way in, and does nothing else — every frame is
    the daemon's own, unread.
    """

    def __init__(self, *, machine: str, session: str, client_ws) -> None:
        self.machine = machine
        self.session = session
        self._client = client_ws
        self._ws = None
        #: The forwarding task. Held so closing the tunnel stops it: a pump left running on
        #: the old connection keeps sending the remote daemon's frames to the same client
        #: socket, so every chunk of a reply arrives twice (host, 2026-12-26).
        self._pump: Optional[asyncio.Task] = None
        #: Set when the tunnel ends on purpose (replaced, forgotten, or its client left):
        #: the client is not told the stream ended, because it did not.
        self._quiet = False

    @property
    def alive(self) -> bool:
        """Whether this tunnel still has a connection to the service."""
        return self._ws is not None

    async def dial(self, url: str, *, headers: Optional[dict[str, str]] = None) -> None:
        self._ws = await connect(url, additional_headers=headers, open_timeout=15,
                                 ping_interval=20, ping_timeout=60,
                                 max_size=16 * 1024 * 1024)

    def start_pump(self) -> None:
        """Start forwarding what the remote daemon says, once."""
        if self._pump is None:
            self._pump = asyncio.create_task(self.pump())

    async def pump(self) -> None:
        """Everything the remote daemon says, to the client, with its session id restored."""
        assert self._ws is not None
        try:
            async for raw in self._ws:
                try:
                    frame = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(frame, dict):
                    for key in _SESSION_KEYS:
                        if frame.get(key) == self.session:
                            frame[key] = remote_session_id(self.machine, self.session)
                    # A frame that describes a *neighbour* session is that session's business and
                    # does not belong on this client's stream of one conversation.
                    sid = frame.get("session_id")
                    if isinstance(sid, str) and sid and not sid.startswith(REMOTE_PREFIX):
                        continue
                await self._client.send(json.dumps(frame, ensure_ascii=False))
        except (ConnectionClosed, OSError):
            pass
        finally:
            self.close()
            if not self._quiet:
                await self._tell_client_dropped()

    async def _tell_client_dropped(self) -> None:
        """The tunnel ended: tell the client so its turn stops showing as running.

        Host, 2026-12-16: a turn ran on the other machine, that machine's GUI showed it
        finished, and the local GUI stayed on "running" for minutes. The reason was here —
        the service connection carrying the conversation went away (a service restart, a
        dropped network), so the remote daemon's `done` frame had no way back, and nothing
        else ever told the client the stream was over.

        `disconnected` is the frame every client already clears a session's busy state on
        (`emrg/gui/renderer/src/lib/daemonBridge.ts`, `emrg/client/app.py`), and the next
        frame the client sends dials a fresh tunnel through `carry`.
        """
        try:
            await self._client.send(json.dumps({
                "type": "disconnected",
                "session_id": remote_session_id(self.machine, self.session),
            }, ensure_ascii=False))
        except Exception:  # noqa: BLE001 — the client may be gone; that is its own event
            return

    async def forward(self, data: dict) -> bool:
        """One client frame, to the remote daemon, with its session id stripped.

        False when the tunnel has no connection left — the caller dials a fresh one rather
        than dropping the frame (host, 2026-12-16: a stale tunnel was reused after the
        service restarted, and every later request timed out in silence).
        """
        if self._ws is None:
            return False
        out = dict(data)
        for key in _SESSION_KEYS:
            value = out.get(key)
            if isinstance(value, str) and value.startswith(REMOTE_PREFIX):
                split = split_remote(value)
                if split is not None:
                    out[key] = split[1]
        # A frame that carries its own directory keeps it: the terminal frames' path comes
        # from a tree on the machine that owns the session, and the dialling side sends none
        # for the rest (main.js), so what arrives with no cwd is exactly what this machine's
        # session directory fills in on the way in (`TunnelSocket._with_cwd`).
        try:
            await self._ws.send(json.dumps(out, ensure_ascii=False))
        except (ConnectionClosed, OSError):
            self._ws = None
            return False
        return True

    def close(self, *, quiet: bool = False) -> None:
        """Stop this tunnel: end its connection and the pump that was forwarding from it.

        Stopping the pump is the point, not a tidy-up. A pump left running on an ended
        connection keeps sending the remote daemon's frames to the same client socket, so
        after a redial every chunk of a reply arrives twice (host, 2026-12-26). `quiet`
        marks a tunnel that ended on purpose — replaced, forgotten, or its client left — so
        the client is not told the stream ended.
        """
        if quiet:
            self._quiet = True
        pump, self._pump = self._pump, None
        if pump is not None and not pump.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:  # no loop: nothing is running, so nothing to cancel
                current = None
            if pump is not current:
                try:
                    pump.cancel()
                except RuntimeError:
                    pass
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            asyncio.get_running_loop().create_task(ws.close())
        except RuntimeError:
            # No loop: this is a teardown after the loop that carried the tunnel is gone, and
            # there is no transport left to close. Marking it closed is the whole job.
            return


class ClientTunnels:
    """Every remote conversation this daemon is currently carrying for a client."""

    def __init__(self) -> None:
        self._by_client: dict[int, dict[str, ClientTunnel]] = {}
        #: One dial per client and session at a time. Two frames arriving before the first dial
        #: returned used to open two connections for one conversation, and each of them
        #: forwarded every frame to the same client socket (host, 2026-12-26).
        self._dialing: dict[tuple[int, str], asyncio.Task] = {}

    def get(self, client_ws, session_id: str) -> Optional[ClientTunnel]:
        """The live tunnel for this client and session, or None.

        A tunnel whose connection is gone is dropped here rather than handed back: its
        `forward` would do nothing and its replies would never arrive, which is a request
        that times out with no error anywhere (measured 2026-12-16, after the service
        restarted under a remote conversation).
        """
        tunnels = self._by_client.get(id(client_ws))
        tunnel = tunnels.get(session_id) if tunnels else None
        if tunnel is not None and not tunnel.alive:
            tunnels.pop(session_id, None)
            tunnel.close(quiet=True)
            return None
        return tunnel

    def forget(self, client_ws, session_id: str) -> None:
        """Drop one recorded tunnel and stop it (the next frame dials again)."""
        tunnels = self._by_client.get(id(client_ws))
        if tunnels is None:
            return
        tunnel = tunnels.pop(session_id, None)
        if tunnel is not None:
            # Dropping the record alone leaves its pump forwarding the remote daemon's frames
            # to this client beside the tunnel that replaces it.
            tunnel.close(quiet=True)

    def drop_client(self, client_ws) -> None:
        """A client went away: its own tunnels go with it, or the remote daemon keeps a turn
        running for a window that no longer exists."""
        for tunnel in self._by_client.pop(id(client_ws), {}).values():
            tunnel.close(quiet=True)

    async def dial(
        self, *, client_ws, machine: str, session: str, url: str,
        headers: Optional[dict[str, str]] = None,
    ) -> ClientTunnel:
        key = remote_session_id(machine, session)
        slot = (id(client_ws), key)
        inflight = self._dialing.get(slot)
        if inflight is not None:
            return await inflight
        task = asyncio.ensure_future(self._dial_new(
            client_ws=client_ws, machine=machine, session=session, url=url,
            headers=headers, key=key,
        ))
        self._dialing[slot] = task
        try:
            return await task
        finally:
            self._dialing.pop(slot, None)

    async def _dial_new(
        self, *, client_ws, machine: str, session: str, url: str,
        headers: Optional[dict[str, str]], key: str,
    ) -> ClientTunnel:
        tunnel = ClientTunnel(machine=machine, session=session, client_ws=client_ws)
        await tunnel.dial(url, headers=headers)
        tunnels = self._by_client.setdefault(id(client_ws), {})
        previous = tunnels.get(key)
        if previous is not None and previous is not tunnel:
            previous.close(quiet=True)
        tunnels[key] = tunnel
        tunnel.start_pump()
        return tunnel

def link_from_auth(server) -> Optional[RelayLink]:
    """The link this machine should run, or ``None`` when it has never logged in.

    A machine with no key file is not misconfigured — it is a fresh install or a host who has not
    logged in yet — so this answers ``None`` and the daemon runs exactly as it did before.
    """
    record = read_auth()
    if record is None or not record.token or not record.machine_id:
        return None
    return RelayLink(server, token=record.token, machine_id=record.machine_id)
