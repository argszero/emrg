"""WebSocket-based IPC connection layer for EMRG (Phase 1).

Replaces the platform-adaptive Unix Domain Socket / Named Pipe transport
with a unified TCP loopback + WebSocket transport:

    ws://127.0.0.1:<port>   (local, all platforms)
    wss://<host>:<port>     (remote, Phase 5 — same protocol + TLS + token)

The daemon listens on the fixed port ``127.0.0.1:EMRGD_PORT`` (56031, rant
2026-08-19T08:05:21 — fixed-port bind exclusivity is the single-instance
admission) and writes its auth token to ``~/.emrg/global/emrgd.token``
(single-line token, mode 0o600). Clients read that file for the token, and
connect to the fixed port.
Clients then send
a first-frame auth message; the daemon confirms with ``auth_ok`` before the
normal protocol loop. Auth failure raises :class:`AuthError` so callers can
distinguish it from a transient disconnect (which should be retried).
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket as _socket
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from emrg.config import config_dir

# The "is this path a regular file" rule is the tool layer's, reached at a path — the same
# import `emrg/config.py`, `emrg/session.py` and `emrg/memory.py` make at their own readers,
# because the boundary is one fact and a second spelling of it is a second boundary.
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

# ── Connection identifier ───────────────────────────────────────
# Auth token file lives at ~/.emrg/global/emrgd.token (single-line token, 0o600)
CONNECT_ID = "emrgd"

# Fixed daemon port (host rant 2026-08-19T08:05:21): the daemon binds a FIXED
# loopback port so kernel-level bind exclusivity (EADDRINUSE) is the single-
# instance admission — no PID file to forge/delete, no race window. The
# token file only carries the auth token; the port itself is a constant.
# Keep in sync with emrg._stop_all._EMRGD_PORT (that module is pure stdlib).
EMRGD_PORT = 56031


class AuthError(Exception):
    """Raised when the daemon rejects the auth handshake.

    Distinct from transient connection failures: a token mismatch is a
    configuration/install problem, not something reconnection can fix.
    """


def get_server_path() -> str:
    """Return the path of the daemon auth token file."""
    return str(config_dir() / f"{CONNECT_ID}.token")


async def connect_to_server():
    """Connect to the emrgd server over WebSocket.

    Reads the auth token from ``~/.emrg/global/emrgd.token`` (single line, rant
    2026-08-20T14:32:52 — the file carries ONLY the token), connects to the
    FIXED daemon port ``ws://127.0.0.1:<EMRGD_PORT>`` (rant
    2026-08-19T08:05:21 — the port is a constant; the file only carries the
    token), sends the first-frame auth message and waits for the
    ``auth_ok`` confirmation.
    Returns the connected WebSocket object (single ws — no
    ``(reader, writer)`` tuple anymore).

    Raises:
        AuthError: auth rejected (bad/missing token, or daemon version mismatch).
        ConnectionRefusedError / OSError / FileNotFoundError: daemon not running.
    """
    port_path = Path(get_server_path())
    # The subject's kind is asked before it is opened, because the open decides whether this
    # call returns at all: `read_text` on a FIFO waits for a writer and raises nothing, so the
    # `FileNotFoundError` this docstring promises for "daemon not running" could never fire and
    # this coroutine — reached by every Python client **and** by the scheduler's own
    # `connect_to_server` (`emrg/server/scheduler.py`, which is how a scheduled task reaches the
    # daemon) — would stop there instead. `non_regular_kind` *stats*, so a token that is not
    # there still arrives as the `FileNotFoundError` callers already answer; only a subject that
    # cannot be read to an end gets a new answer, and it is the `OSError` those callers catch.
    kind = non_regular_kind(port_path)
    if kind is not None:
        raise OSError(
            f"the daemon auth token at {port_path} is {kind}, not a regular file — opening "
            f"it blocks until a peer appears, so no client can authenticate and no scheduled "
            f"task can reach the daemon until the path is a file again."
        )
    token = port_path.read_text(encoding="utf-8").strip()
    # proxy=None: loopback connections must never go through a system proxy.
    # websockets 17 defaults proxy=True and reads the OS proxy settings — when a
    # Windows system proxy is enabled (e.g. 10.10.0.28:6501 for HN/Reddit access),
    # the ws://127.0.0.1 handshake is sent to the proxy → InvalidMessage → all
    # Python clients (TUI `emrg`, scheduler internal connections) cannot reach the
    # local daemon, while the Node.js GUI is unaffected (2026-08-14 incident; root
    # cause of continuous emrg-task/emrg-promote-task crashes since 2026-08-13).
    ws = await connect(
        f"ws://127.0.0.1:{EMRGD_PORT}",
        proxy=None,
        max_size=16 * 1024 * 1024,
    )
    await ws.send(json.dumps({"type": "auth", "token": token}))
    # Wait for auth_ok: received → ready; ConnectionClosed (rejected) /
    # timeout (no response) → AuthError.
    try:
        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
    except (ConnectionClosed, asyncio.TimeoutError):
        await ws.close()
        raise AuthError("authentication failed — check token / daemon version")
    if ack.get("type") != "auth_ok":
        await ws.close()
        raise AuthError(f"unexpected auth response: {ack!r}")
    return ws


def cleanup_server() -> None:
    """Remove the daemon auth token file on shutdown.

    ⚠️ Guards against deleting a HEALTHY daemon's token (rant 2026-08-27T14:48:50):
    a mis-triggered spawn cleanup (the background start path —
    `client/daemon_manager.py:start_daemon`, which is also what `emrg server
    restart` uses — runs this unconditionally) must never remove the token of a
    daemon that is actually listening on the fixed port — the fixed port is the single-instance ground
    truth, and a transient TCP probe miss while a daemon is alive caused the token
    to be deleted and the doomed spawn (EADDRINUSE suicide) never rewrote it.

    Only delete when the fixed-port probe confirms NO daemon is accepting
    connections. A fresh daemon start rewrites the token atomically
    (_assert_token_file / atomic_write_bytes), so a stale token from a crashed
    daemon is harmless on the next successful start.
    """
    if is_server_running_sync():
        logger.debug("daemon still listening on the fixed port — keeping token file")
        return
    port_path = Path(get_server_path())
    if port_path.exists():
        port_path.unlink()
        logger.debug("removed token file: %s", port_path)


def is_server_running_sync(timeout: float = 2.0) -> bool:
    """Synchronous health-check probe (for client startup).

    Blocking TCP connect to the FIXED daemon port ``127.0.0.1:EMRGD_PORT``
    (rant 2026-08-19T08:05:21). No token-file read: the fixed port is the
    ground truth, so a missing/stale ``emrgd.token`` never makes the probe
    report "not running" while a daemon is actually alive (the dual-instance
    root cause). Real auth happens on the first frame of a real connection.
    """
    sock = None
    try:
        sock = _socket.create_connection(("127.0.0.1", EMRGD_PORT), timeout=timeout)
        return True
    except (ConnectionRefusedError, OSError):
        return False
    finally:
        if sock is not None:
            sock.close()
