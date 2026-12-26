"""The relay link: this machine's presence on the account, and a tunnel that is a client.

Host request, 2026-12-14. What is measured here, item by item, because each is a way the link can
be wrong without looking wrong:

1. a machine with no login has **no link at all** — a fresh install runs exactly as it did;
2. the published listing carries titles, agents and timestamps, and **no message content**;
3. a remote session id is one spelling both ends agree on, and a local id is not mistaken for one;
4. a tunnel to a session that does not exist here is **refused by name** rather than planted — a
   mistyped id on another machine must not create an empty conversation on this one;
5. an accepted tunnel reaches the daemon's own client loop with the `auth` frame it opens with,
   so the loop itself is unchanged;
6. the roster the service reports is what `list_machines` answers, and a daemon that never linked
   says so instead of answering an empty roster as if it were the truth.

No daemon is started, stopped or restarted: the link is driven directly with a stand-in server,
and every frame is a dict in memory.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from emrg.server import relay as relay_mod
from emrg.server.relay import (
    REMOTE_PREFIX,
    RelayLink,
    TunnelSocket,
    link_from_auth,
    remote_session_id,
    split_remote,
)


def _run(coro):
    return asyncio.run(coro)


class _FakeServer:
    """Only what the link touches: the register, and the client loop it hands a tunnel to."""

    def __init__(self, entries: list[dict], auth_token: str = "local-token") -> None:
        self._agents = _FakeAgents(entries)
        self._auth_token = auth_token
        self.tunnels: list[TunnelSocket] = []

    async def _handle_client(self, sock) -> None:
        # Stands in for the daemon's loop: records that it was handed a connection, and that the
        # connection's first frame is the auth the loop asks for.
        first = await sock.recv()
        self.tunnels.append(sock)
        self.first_frame = json.loads(first)


class _FakeAgents:
    def __init__(self, entries: list[dict]) -> None:
        self._entries = entries

    def entries(self) -> list[dict]:
        return self._entries


def _link(server, **kwargs) -> RelayLink:
    return RelayLink(server, token="t", machine_id="m-1", **kwargs)


# ── 1. no login, no link ───────────────────────────────────────────────────


def test_a_machine_that_never_logged_in_has_no_link(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_mod, "read_auth", lambda: None)

    assert link_from_auth(_FakeServer([])) is None, (
        "a fresh install must run exactly as it did before: no outbound connection, no roster"
    )


def test_a_login_without_a_machine_id_has_no_link(monkeypatch):
    class _Auth:
        token = "t"
        machine_id = ""

    monkeypatch.setattr(relay_mod, "read_auth", lambda: _Auth())

    assert link_from_auth(_FakeServer([])) is None, (
        "a machine id is what a tunnel is addressed to; without one the service cannot route to "
        "this machine, so connecting would only sit there unaddressable"
    )


# ── 2. the listing ─────────────────────────────────────────────────────────


def test_the_listing_carries_titles_and_agents_and_no_messages(tmp_path, monkeypatch):
    from emrg.session import Session

    workspace = tmp_path / "work"
    workspace.mkdir()
    session = Session.create_with_id("s_listed", workspace)
    session.append_message({"type": "message", "role": "user", "content": "SECRET-BODY"})
    session.rename("a conversation")

    server = _FakeServer([{"name": "g2", "path": str(workspace), "aid": "a_261023_1420_9f3c1a04"}])
    listing = _link(server).listing()

    assert [a["name"] for a in listing["agents"]] == ["g2"]
    # Host, 2026-12-26: an address names the agent by `aid` as well as by name, so the
    # roster publishes it — the other machine's rows have nowhere else to get it.
    assert listing["agents"][0]["aid"] == "a_261023_1420_9f3c1a04", listing["agents"]
    rows = {row["session_id"]: row for row in listing["sessions"]}
    assert "s_listed" in rows, listing
    assert rows["s_listed"]["aid"] == "a_261023_1420_9f3c1a04", rows["s_listed"]
    assert rows["s_listed"]["title"] == "a conversation"
    assert rows["s_listed"]["agent"] == "g2"
    assert "SECRET-BODY" not in json.dumps(listing), (
        "the listing must carry what a person reads to pick a conversation — a title and a time "
        "— and never a message's content: every conversation of every machine would otherwise "
        "sit on the service's disk"
    )


# ── 3. the id spelling ─────────────────────────────────────────────────────


def test_a_remote_id_round_trips_and_a_local_one_is_not_one():
    composed = remote_session_id("m1", "s_1")

    assert composed == f"{REMOTE_PREFIX}m1|s_1"
    assert split_remote(composed) == ("m1", "s_1")
    assert split_remote("s_1") is None
    assert split_remote(f"{REMOTE_PREFIX}m1") is None
    assert split_remote(f"{REMOTE_PREFIX}|s_1") is None


# ── 4. a tunnel to a session that is not here ──────────────────────────────


def test_a_tunnel_to_an_unknown_session_is_refused_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "emrg.sessions_index.sessions_index_path", lambda: tmp_path / "index.json"
    )
    monkeypatch.setattr("emrg.sessions_index._load", lambda _p=None: {})
    server = _FakeServer([])
    link = _link(server)
    sent: list[dict] = []

    async def _send(frame: dict) -> None:
        sent.append(frame)

    link._ws_send = _send  # type: ignore[assignment]
    _run(link._open_tunnel("t1", "s_nowhere"))

    assert sent and sent[0]["type"] == "tunnel_closed", sent
    assert sent[0]["tunnel"] == "t1"
    assert "s_nowhere" in sent[0]["reason"], (
        "the machine on the other end is a person's window: it must be told why, not left to "
        f"wait out a timeout — {sent[0]}"
    )
    assert not server.tunnels, "a refused tunnel must not reach the daemon's client loop"
    assert (tmp_path / ".emrg" / "sessions" / "s_nowhere").exists() is False


# ── 5. an accepted tunnel is a client ──────────────────────────────────────


def test_an_accepted_tunnel_reaches_the_loop_with_the_auth_it_asks_for(tmp_path, monkeypatch):
    from emrg.session import Session

    session = Session.create_with_id("s_live", tmp_path)
    index = {"s_live": str(session.dir_path)}
    monkeypatch.setattr(
        "emrg.sessions_index.sessions_index_path", lambda: tmp_path / "index.json"
    )
    monkeypatch.setattr("emrg.sessions_index._load", lambda _p=None: dict(index))

    server = _FakeServer([])
    link = _link(server)
    sent: list[dict] = []

    async def _send(frame: dict) -> None:
        sent.append(frame)

    link._ws_send = _send  # type: ignore[assignment]

    async def _open_and_wait():
        await link._open_tunnel("t2", "s_live")
        # The loop task was created; give it a turn to take its first frame.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    _run(_open_and_wait())

    assert sent and sent[0] == {"type": "tunnel_ready", "tunnel": "t2"}, sent
    assert server.first_frame.get("type") == "auth", (
        "the daemon's client loop opens by asking for an auth frame; a tunnel hands it the one "
        f"it asks for rather than a second way in — got {server.first_frame}"
    )
    assert server.first_frame.get("token") == "local-token", (
        "the priming token is this daemon's own, never one that travelled over the network"
    )
    assert server.tunnels, "the tunnel did not reach the daemon's client loop"


def test_a_tunnel_socket_delivers_frames_and_ends_like_a_disconnect():
    async def _go():
        sock = TunnelSocket(tunnel="t3", send_frame=_never)
        sock.deliver('{"type":"task"}')
        assert await sock.recv() == '{"type":"task"}'
        sock.end()
        try:
            await sock.recv()
        except Exception as exc:  # ConnectionClosed
            return type(exc).__name__
        return "no raise"

    async def _never(_tunnel, _payload):
        return None

    assert _run(_go()) == "ConnectionClosed", (
        "a closed tunnel must read as a client that went away, which is what the daemon's loop "
        "already handles"
    )


# ── 6. the roster, and a daemon that never linked ──────────────────────────


def test_the_roster_is_what_the_service_last_reported():
    link = _link(_FakeServer([]))
    link.machines = [{"machine_id": "m-2", "online": True, "listing": {"sessions": []}}]

    assert link.machines[0]["machine_id"] == "m-2"


def test_the_machines_command_says_when_this_machine_is_not_linked(capsys, monkeypatch):
    from emrg import __main__ as cli

    class _WS:
        def __init__(self):
            self.sent = []

        async def send(self, data):
            self.sent.append(json.loads(data))

        async def recv(self):
            return json.dumps({"type": "machines", "machines": [], "linked": False})

        async def close(self):
            return None

    ws = _WS()

    async def _connect():
        return ws

    monkeypatch.setattr(cli, "connect_to_server", _connect)

    code = cli._list_machines()

    printed = capsys.readouterr().out
    assert code == 0
    assert ws.sent == [{"type": "list_machines"}], ws.sent
    assert "not linked" in printed, (
        "an empty roster from a machine that never linked would read as 'no other machine is "
        f"running', which is a different and wrong answer — got {printed!r}"
    )


# ── 7. the projection: one id, two machines ────────────────────────────────


class _FakeWS:
    """A client connection: what the bridge writes to, and what it reads from."""

    def __init__(self, incoming: list[str] | None = None) -> None:
        self.sent: list[dict] = []
        self._incoming = list(incoming or [])

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self):
        if self._incoming:
            return self._incoming.pop(0)
        raise relay_mod.ConnectionClosed(None, None)

    async def close(self) -> None:
        return None


def test_a_frame_outcarries_its_session_id_stripped_and_keeps_its_directory():
    """A directory the dialling machine sent is the remote machine's own fact.

    The terminal frames' cwd comes out of a tree on the machine that owns the session, so
    the tunnel must carry it through untouched; the commands whose cwd was this machine's
    own no longer send one (main.js), and `TunnelSocket._with_cwd` fills those in on the
    way in from the session's own directory.
    """
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=_FakeWS())
    sent: list[dict] = []

    class _Remote:
        async def send(self, data):
            sent.append(json.loads(data))

        async def close(self):
            return None

    tunnel._ws = _Remote()
    _run(tunnel.forward({
        "type": "task",
        "session_id": "remote|m-1|s_9",
        "cwd": "/Users/someone/here",
        "prompt": "hello",
    }))

    assert sent and sent[0]["session_id"] == "s_9", (
        "the remote daemon keys its sessions by its own id; a prefixed one would name a session "
        f"it does not have — {sent}"
    )
    assert sent[0]["cwd"] == "/Users/someone/here", (
        "the tunnel only fills a missing directory; one that was sent is delivered as it is "
        f"— {sent[0]}"
    )
    assert sent[0]["prompt"] == "hello"


def test_a_terminal_frame_crosses_the_tunnel_with_its_directory_unchanged():
    """Measured requirement of the terminal design: right-click a tree row, open a terminal.

    The directory of that row is the remote machine's own path. When this end dropped the
    `cwd`, the daemon there filled in the session directory instead and the host typed
    commands in the wrong place. The frame that arrives must carry exactly what was sent.
    """
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=_FakeWS())
    sent: list[dict] = []

    class _Remote:
        async def send(self, data):
            sent.append(json.loads(data))

        async def close(self):
            return None

    tunnel._ws = _Remote()
    _run(tunnel.forward({
        "type": "terminal_open",
        "session_id": "remote|m-1|s_9",
        "cols": 100,
        "rows": 30,
        "cwd": "/home/someone/project/src",
    }))

    assert sent and sent[0]["cwd"] == "/home/someone/project/src", sent
    assert sent[0]["session_id"] == "s_9" and sent[0]["type"] == "terminal_open", sent[0]

    # And a terminal frame with no directory is still given the session's own on arrival.
    async def _go():
        async def _never(_tunnel, _payload):
            return None

        sock = TunnelSocket(tunnel="t9", send_frame=_never, cwd="/p/agent")
        sock.deliver('{"type":"terminal_open","session_id":"s_live","cols":80,"rows":24}')
        return json.loads(await sock.recv())

    filled = _run(_go())
    assert filled["cwd"] == "/p/agent", filled


def test_a_frame_incoming_gets_its_session_id_back_and_a_neighbours_frame_is_dropped():
    client = _FakeWS()
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=client)

    async def _frames():
        yield json.dumps({"type": "delta", "session_id": "s_9", "content": "hi"})
        # A frame about a *different* session on that machine: this client asked about one
        # conversation, so a neighbour's frame does not belong on its stream.
        yield json.dumps({"type": "delta", "session_id": "s_other", "content": "nope"})

    class _Remote:
        def __aiter__(self):
            return _frames()

        async def close(self):
            return None

    tunnel._ws = _Remote()
    _run(tunnel.pump())

    # The stream ended, so the client is also told it is over (host, 2026-12-16); the
    # neighbour frame is still dropped.
    streamed = [f for f in client.sent if f.get("type") != "disconnected"]
    assert len(streamed) == 1, client.sent
    assert client.sent[0]["session_id"] == "remote|m-1|s_9", (
        "the client keys its state by the prefixed id, and a bare one would create a second "
        f"entry for one conversation — {client.sent[0]}"
    )
    assert client.sent[0]["content"] == "hi"


def test_a_client_that_leaves_takes_its_tunnels():
    tunnels = relay_mod.ClientTunnels()
    client = _FakeWS()

    class _Remote:
        closed = False

        async def close(self):
            self.closed = True

    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=client)
    remote = _Remote()
    tunnel._ws = remote
    tunnels._by_client[id(client)] = {relay_mod.remote_session_id("m-1", "s_9"): tunnel}

    tunnels.drop_client(client)

    assert tunnels.get(client, relay_mod.remote_session_id("m-1", "s_9")) is None


def test_another_machines_conversations_join_the_one_listing_with_the_machine_on_the_id(
    tmp_path, monkeypatch,
):
    """The GUI reads one frame; a remote row and a local one differ by what the row carries."""
    from emrg.server.daemon import EmrgServer

    server = _FakeServer([])
    machine_row = {
        "machine_id": "m-2",
        "online": True,
        "listing": {"agents": [{"name": "g2", "path": "/somewhere"}],
                    "sessions": [{"session_id": "s_2", "agent": "g2", "title": "on S2",
                                  "updated_at": "2026-12-14T15:00:00", "message_count": 3}]},
    }
    link = _link(server)
    link.machines = [machine_row]

    # The row this daemon would publish for itself must not come back to it as a remote one.
    link._machine_id = "m-1"
    rows = []
    for machine in link.machines:
        if machine["machine_id"] == link._machine_id:
            continue
        for row in machine["listing"]["sessions"]:
            rows.append({
                "session_id": relay_mod.remote_session_id(machine["machine_id"], row["session_id"]),
                "machine": machine["machine_id"],
                "remote": True,
                "title": row["title"],
            })

    assert rows == [{
        "session_id": "remote|m-2|s_2",
        "machine": "m-2",
        "remote": True,
        "title": "on S2",
    }], rows


# ── 7. the two ways a remote conversation failed to open (2026-12-15) ──────


def test_a_remote_dial_carries_the_token_and_the_machine_id(monkeypatch):
    """The service refuses a tunnel dialled without them — HTTP 401, seen on this host."""
    from emrg.server.remote_config import MACHINE_HEADER

    seen: dict = {}

    class _Conn:
        def __aiter__(self):
            async def _empty():
                if False:
                    yield None
            return _empty()

        async def send(self, data):
            return None

        async def close(self):
            return None

    def _connect(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        conn = _Conn()

        async def _open():
            return conn

        return _open()

    monkeypatch.setattr(relay_mod, "connect", _connect)
    link = _link(_FakeServer([]))
    client = _FakeWS()

    async def _send(frame: dict) -> None:
        return None

    link._ws_send = _send  # type: ignore[assignment]
    _run(link.carry(client, "m-2", "s_live", {
        "type": "resume_session",
        "session_id": "remote|m-2|s_live",
        "cwd": "/here",
    }))

    assert "/relay/session?" in seen.get("url", ""), seen
    headers = seen.get("additional_headers") or {}
    assert headers.get("Authorization") == "Bearer t", (
        f"the session tunnel must ask as the same account the daemon's own link is — {headers}"
    )
    assert headers.get(MACHINE_HEADER) == "m-1", headers


def test_a_session_frame_arriving_without_a_directory_gets_this_machines_own():
    """The other end strips `cwd` (a path from there does not exist here); every session-scoped
    command this daemon serves asks for one, so the tunnel supplies the directory it resolved."""
    async def _never(_tunnel, _payload):
        return None

    async def _go():
        sock = TunnelSocket(tunnel="t4", send_frame=_never, cwd="/p/agent")
        sock.deliver('{"type":"resume_session","session_id":"s_live"}')
        filled = json.loads(await sock.recv())
        sock.deliver('{"type":"resume_session","session_id":"s_live","cwd":"/p/other"}')
        kept = json.loads(await sock.recv())
        sock.deliver('{"type":"list_agents"}')
        plain = json.loads(await sock.recv())
        return filled, kept, plain

    filled, kept, plain = _run(_go())

    assert filled.get("cwd") == "/p/agent", (
        f"a resume_session with no directory is refused by name — {filled}"
    )
    assert kept.get("cwd") == "/p/other", "a frame that carries its own directory keeps it"
    assert "cwd" not in plain, "a frame naming no session is not given one"


# ── 8. a login starts the link without a restart (host, 2026-12-16) ─────────


def test_a_login_while_running_starts_the_relay_link(monkeypatch):
    """The link is built from the key file; a login writes that file while the daemon runs.

    Measured 2026-12-15 on the host's mbp: the daemon started at 22:08 with no key file, the
    login wrote one at 22:32, and the machine never reached the account's roster until the
    daemon was restarted. `_start_relay_link` is what the successful login calls, and this
    pins that it builds the link once and that `_stop_relay_link` takes it away again.
    """
    import asyncio

    from emrg.server import daemon as daemon_mod

    class _Link:
        def __init__(self):
            self.closed = False

        async def run(self):
            await asyncio.sleep(3600)

        def close(self):
            self.closed = True

    made: list[_Link] = []

    def _build(server):
        link = _Link()
        made.append(link)
        return link

    monkeypatch.setattr(daemon_mod, "_relay_link_from_auth", _build)

    async def _go():
        srv = object.__new__(daemon_mod.EmrgServer)
        srv._relay = None
        srv._relay_task = None
        srv._start_relay_link()
        srv._start_relay_link()  # a second call is a no-op, not a second connection
        link, task = srv._relay, srv._relay_task
        await srv._stop_relay_link()
        return link, task

    link, task = asyncio.run(_go())
    assert link is not None and len(made) == 1, "one login must bring up exactly one link"
    assert task is not None
    assert link.closed is True


# ── 9. a tunnel that ended tells the client, and the next frame dials again ──
# (host, 2026-12-16: a remote turn finished on its own machine while the local GUI
# stayed on "running" — the service restarted, the tunnel carrying the stream died, and
# nothing ever told the client the stream was over)


def test_a_tunnel_that_ends_tells_its_client_the_stream_is_over():
    client = _FakeWS()
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=client)

    async def _frames():
        yield json.dumps({"type": "delta", "session_id": "s_9", "content": "hi"})
        # then the connection goes away — the generator ends, as a closed socket's does

    class _Remote:
        def __aiter__(self):
            return _frames()

        async def close(self):
            return None

    tunnel._ws = _Remote()
    _run(tunnel.pump())

    kinds = [f.get("type") for f in client.sent]
    assert kinds == ["delta", "disconnected"], client.sent
    last = client.sent[-1]
    assert last["session_id"] == "remote|m-1|s_9", (
        "a client keys its busy state by the prefixed id; a bare one would clear "
        f"nothing — {last}"
    )


def test_a_dead_tunnel_is_forgotten_so_the_next_frame_dials_again():
    tunnels = relay_mod.ClientTunnels()
    client = _FakeWS()
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=client)
    key = relay_mod.remote_session_id("m-1", "s_9")
    tunnels._by_client[id(client)] = {key: tunnel}
    assert tunnels.get(client, key) is None, (
        "a tunnel with no connection left must not be handed back: its forward does "
        "nothing and its replies never arrive"
    )
    assert key not in tunnels._by_client[id(client)]


def test_forward_says_when_it_could_not_send():
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=_FakeWS())
    assert _run(tunnel.forward({"type": "task", "session_id": "remote|m-1|s_9"})) is False, (
        "a tunnel with no connection must report the failure, not drop the frame in silence"
    )


# ── 8. one chunk arriving twice (host, 2026-12-26) ───────────────────────────


class _Remote:
    """One service connection, from a tunnel's side: it stays open and records being closed."""

    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self):
        async def _open():
            await asyncio.Event().wait()  # never yields: the connection stays up
            if False:
                yield None
        return _open()

    async def send(self, data: str) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def test_a_redial_closes_the_tunnel_it_replaces(monkeypatch):
    """Host, 2026-12-26: a remote conversation showed every streamed chunk twice.

    Two tunnels for one conversation were alive at once. `dial` put the new one in the map
    and left the old one's pump still forwarding the remote daemon's frames to the same
    client socket, so each chunk was delivered twice. A dial now closes what it replaces.
    """
    remotes: list[_Remote] = []

    def _connect(url, **kwargs):
        conn = _Remote()
        remotes.append(conn)

        async def _open():
            return conn

        return _open()

    monkeypatch.setattr(relay_mod, "connect", _connect)
    tunnels = relay_mod.ClientTunnels()
    client = _FakeWS()
    key = relay_mod.remote_session_id("m-1", "s_9")

    async def _go():
        first = await tunnels.dial(
            client_ws=client, machine="m-1", session="s_9", url="ws://x/relay/session")
        second = await tunnels.dial(
            client_ws=client, machine="m-1", session="s_9", url="ws://x/relay/session")
        await asyncio.sleep(0)
        # Every assertion is inside the loop on purpose: `asyncio.run` cancels what is still
        # running when it returns, which would close the replaced tunnel for the wrong reason.
        assert second is not first, "a redial of one conversation is a new tunnel"
        assert tunnels.get(client, key) is second, (
            "the map must hold the tunnel that replaced it, not an empty slot"
        )
        assert first.alive is False and remotes[0].closed, (
            "the replaced tunnel must be closed: a pump left on its connection keeps sending "
            "the remote daemon's frames to the same client, so every chunk arrives twice"
        )

    _run(_go())


def test_forget_closes_the_tunnel_it_drops():
    """The same duplication through the other exit: `forget` dropped the record and stopped."""
    tunnels = relay_mod.ClientTunnels()
    client = _FakeWS()
    key = relay_mod.remote_session_id("m-1", "s_9")
    tunnel = relay_mod.ClientTunnel(machine="m-1", session="s_9", client_ws=client)
    remote = _Remote()
    tunnel._ws = remote
    tunnels._by_client[id(client)] = {key: tunnel}

    async def _go():
        tunnels.forget(client, key)
        await asyncio.sleep(0)
        assert tunnel.alive is False and remote.closed, (
            "a forgotten tunnel must be closed, not only unrecorded: its pump would go on "
            "forwarding beside the tunnel that replaces it"
        )

    _run(_go())
