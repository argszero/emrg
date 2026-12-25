"""Session terminals — pty processes the daemon owns, and the buffer a window replays.

Design: `docs/20261225-终端.html`. The terminal is the daemon's resource and the GUI is
only its display: the pty lives here, so folding the panel, closing the window or opening
the same session from another machine leaves the shell running. A window subscribes to a
terminal (`terminal_open` / `terminal_attach`), receives `terminal_output` until it
unsubscribes or disconnects, and the terminal stays in this table either way.

What is kept here and for how long:

* the pty and its shell process — until `terminal_close`, the shell exiting, or the daemon
  exiting (the table is memory only, so a daemon restart starts with no terminals);
* the terminal list (id, title, cwd, shell, exit code) — in memory, same lifetime;
* the last 128 KiB of output — in memory, same lifetime, replayed to a window that attaches.

A terminal inherits the daemon process's rights: no sandbox, no path limits, and no extra
authorisation — a client holding the token can already ask the agent to run bash.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import signal
import sys
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Reply frame name per command — the one place this daemon names them. The client's
#: `RESPONSE_TYPES` (`emrg/gui/daemon_client.js`) is the other end of the pair, and
#: `emrg/gui/test/daemon_client.test.js` compares the two tables. An error frame's `type`
#: is the reply name too, never the command name: the client pairs by reply name.
REPLY_TYPES = {
    "terminal_list": "terminal_list_result",
    "terminal_open": "terminal_opened",
    "terminal_attach": "terminal_attached",
    "terminal_rename": "terminal_renamed",
    "terminal_close": "terminal_closed",
}

#: Every message type this module serves (the five above plus the two with no reply).
COMMAND_TYPES = frozenset(REPLY_TYPES) | {"terminal_input", "terminal_resize"}

MAX_TERMINALS_PER_SESSION = 8
BUFFER_LIMIT = 128 * 1024
#: Flush the pending output once this much has piled up, or after BATCH_SECONDS.
BATCH_BYTES = 64 * 1024
#: One frame never carries more than this (base64 makes it ~4/3 of it on the wire).
FRAME_BYTES = 128 * 1024
BATCH_SECONDS = 0.016
TITLE_MAX = 64
#: Chunks the reader may run ahead of the sender by. Bounded on purpose: a full queue
#: blocks the reader thread, the pty buffer fills, and the process blocks itself.
OUT_QUEUE_CHUNKS = 64
#: Windows shell names the client may ask for; POSIX resolves its own from $SHELL.
WINDOWS_SHELLS = ("powershell", "cmd")


class TerminalError(Exception):
    """A request the daemon refuses; the message is what the error frame carries."""


def default_shell() -> str:
    """The login shell on POSIX: $SHELL, then the passwd entry, then /bin/sh."""
    env = os.environ.get("SHELL")
    if env:
        return env
    try:
        import pwd

        shell = pwd.getpwuid(os.getuid()).pw_shell
        if shell:
            return shell
    except Exception:  # noqa: BLE001 — a host without pwd still gets a shell
        pass
    return "/bin/sh"


def _trim_buffer(buffer: bytearray) -> None:
    """Keep at most BUFFER_LIMIT bytes, dropping whole lines from the head.

    Over the limit the head goes up to and including the next newline, so the replay
    starts at a line boundary rather than in the middle of an ANSI sequence. A buffer
    with no newline in it (a very long single line) is cut to the limit instead.
    """
    while len(buffer) > BUFFER_LIMIT:
        index = buffer.find(b"\n")
        drop = index + 1 if index != -1 else len(buffer) - BUFFER_LIMIT
        if drop <= 0:
            drop = len(buffer) - BUFFER_LIMIT
        del buffer[:drop]


class Terminal:
    """One pty, its reader thread, its sender coroutine and its last 128 KiB."""

    def __init__(
        self,
        *,
        session_id: str,
        terminal_id: str,
        title: str,
        cwd: str,
        shell: str,
        cols: int,
        rows: int,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.session_id = session_id
        self.terminal_id = terminal_id
        self.title = title
        self.cwd = cwd
        self.shell = shell
        self.cols = cols
        self.rows = rows
        self.alive = True
        self.exit_code: Optional[int] = None
        self.buffer = bytearray()
        #: The connections watching this terminal. The daemon's disconnect tail drops a
        #: connection from every list; nothing here holds a connection that went away.
        self.subscribers: list[Any] = []
        self._loop = loop
        self._out: asyncio.Queue = asyncio.Queue(maxsize=OUT_QUEUE_CHUNKS)
        self._closing = False
        self._sent_eof = False
        self._proc: Any = None
        self._master: Optional[int] = None
        self._winpty: Any = None
        self._sender_task: Optional[asyncio.Task] = None
        self._reader: Optional[threading.Thread] = None
        self._spawn()
        self._sender_task = loop.create_task(self._sender())
        self._reader = threading.Thread(
            target=self._read_loop, name=f"terminal-{terminal_id}", daemon=True
        )
        self._reader.start()

    # ── spawning ──────────────────────────────────────────────────────────

    def _spawn(self) -> None:
        if sys.platform == "win32":
            self._spawn_windows()
        else:
            self._spawn_posix()

    def _spawn_posix(self) -> None:
        import fcntl
        import pty
        import struct
        import subprocess
        import termios

        master, slave = pty.openpty()
        try:
            fcntl.ioctl(
                slave, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0)
            )
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
            # `-l` as the design says: a login shell, so the user's own profile is read.
            proc = subprocess.Popen(
                [self.shell, "-l"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.cwd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            os.close(master)
            raise
        finally:
            try:
                os.close(slave)
            except OSError:
                pass
        self._master = master
        self._proc = proc

    def _spawn_windows(self) -> None:
        try:
            from winpty import PtyProcess  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001 — a Windows install without pywinpty
            raise TerminalError(f"pywinpty is not available: {exc}") from exc
        argv = (
            ["powershell.exe", "-NoLogo"] if self.shell == "powershell" else ["cmd.exe"]
        )
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        try:
            self._winpty = PtyProcess.spawn(
                argv, cwd=self.cwd, env=env, dimensions=(self.rows, self.cols)
            )
        except Exception as exc:  # noqa: BLE001 — surfaced as an error frame
            raise TerminalError(f"could not start {self.shell}: {exc}") from exc

    # ── reading (a thread; it never touches a websocket) ───────────────────

    def _read_loop(self) -> None:
        try:
            while True:
                chunk = self._read_chunk()
                if not chunk:
                    break
                self.buffer.extend(chunk)
                _trim_buffer(self.buffer)
                if self._loop.is_closed():
                    break
                try:
                    # Blocks the reader while the queue is full: that is the backpressure the
                    # design asks for, and it ends at the pty, which blocks the process.
                    future = asyncio.run_coroutine_threadsafe(self._out.put(chunk), self._loop)
                    future.result()
                except RuntimeError:
                    # The loop went away under us (daemon shutting down, a test ending).
                    break
        except Exception:  # noqa: BLE001 — the thread reports through _eof below
            logger.debug("terminal %s reader stopped", self.terminal_id, exc_info=True)
        finally:
            code = self._reap()
            if not self._loop.is_closed():
                try:
                    asyncio.run_coroutine_threadsafe(self._eof(code), self._loop)
                except RuntimeError:
                    # The loop is gone: the daemon is shutting down and nobody is listening.
                    pass

    def _read_chunk(self) -> bytes:
        if self._winpty is not None:
            try:
                if not self._winpty.isalive():
                    return b""
                text = self._winpty.read(65536)
            except EOFError:
                return b""
            return text.encode("utf-8", "replace") if isinstance(text, str) else bytes(text)
        try:
            return os.read(self._master, 65536)
        except OSError:
            return b""

    def _reap(self) -> int:
        """The process's exit code, waiting briefly for it if it has not been reaped."""
        if self._winpty is not None:
            try:
                self._winpty.wait()
            except Exception:  # noqa: BLE001
                pass
            status = getattr(self._winpty, "exitstatus", None)
            return status if isinstance(status, int) else 0
        proc = self._proc
        if proc is None:
            return -1
        try:
            return proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            return -1

    async def _eof(self, code: int) -> None:
        if self._closing:
            return
        self.exit_code = code
        self.alive = False
        try:
            self._out.put_nowait(None)
        except asyncio.QueueFull:
            await self._out.put(None)

    # ── sending (one coroutine per terminal, in the event loop) ────────────

    async def _sender(self) -> None:
        pending = bytearray()
        eof = False
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(self._out.get(), timeout=BATCH_SECONDS)
                except asyncio.TimeoutError:
                    if pending:
                        await self._flush(pending)
                        pending.clear()
                    continue
                if chunk is None:
                    eof = True
                else:
                    pending.extend(chunk)
                while not eof and len(pending) < BATCH_BYTES:
                    try:
                        chunk = self._out.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if chunk is None:
                        eof = True
                    else:
                        pending.extend(chunk)
                if pending and (eof or len(pending) >= BATCH_BYTES):
                    await self._flush(pending)
                    pending.clear()
                if eof:
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if eof and not self._sent_eof and not self._closing:
                self._sent_eof = True
                await self._notify(
                    {
                        "type": "terminal_exit",
                        "session_id": self.session_id,
                        "terminal_id": self.terminal_id,
                        "code": self.exit_code,
                    }
                )

    async def _flush(self, pending: bytearray) -> None:
        for offset in range(0, len(pending), FRAME_BYTES):
            piece = bytes(pending[offset : offset + FRAME_BYTES])
            await self._notify(
                {
                    "type": "terminal_output",
                    "session_id": self.session_id,
                    "terminal_id": self.terminal_id,
                    "data": base64.b64encode(piece).decode("ascii"),
                }
            )

    async def _notify(self, frame: dict) -> None:
        """One frame to every connection watching this terminal, and to nobody else."""
        payload = json.dumps(frame, ensure_ascii=False)
        for ws in list(self.subscribers):
            try:
                await ws.send(payload)
            except Exception:  # noqa: BLE001 — one dead watcher is not the others' problem
                logger.debug(
                    "terminal %s: subscriber gone during send", self.terminal_id, exc_info=True
                )

    # ── the operations the daemon dispatches ──────────────────────────────

    def descriptor(self) -> dict:
        return {
            "terminal_id": self.terminal_id,
            "title": self.title,
            "cwd": self.cwd,
            "shell": self.shell,
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.alive,
            "exit_code": self.exit_code,
        }

    def replay(self) -> str:
        return base64.b64encode(bytes(self.buffer)).decode("ascii")

    def subscribe(self, ws: Any) -> None:
        if ws not in self.subscribers:
            self.subscribers.append(ws)

    def unsubscribe(self, ws: Any) -> None:
        try:
            self.subscribers.remove(ws)
        except ValueError:
            pass

    def write(self, raw: bytes) -> None:
        if not self.alive:
            return
        if self._winpty is not None:
            try:
                self._winpty.write(raw.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 — a write to a dying pty is not fatal
                logger.debug("terminal %s: write failed", self.terminal_id, exc_info=True)
            return
        if self._master is None:
            return
        try:
            os.write(self._master, raw)
        except OSError:
            logger.debug("terminal %s: write failed", self.terminal_id, exc_info=True)

    def resize(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        if not self.alive:
            return
        if self._winpty is not None:
            try:
                self._winpty.setwinsize(rows, cols)
            except Exception:  # noqa: BLE001
                logger.debug("terminal %s: resize failed", self.terminal_id, exc_info=True)
            return
        if self._master is None:
            return
        try:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(
                self._master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
            )
        except Exception:  # noqa: BLE001
            logger.debug("terminal %s: resize failed", self.terminal_id, exc_info=True)

    async def close(self) -> None:
        """Kill the process group, tell those watching, and stop the two helpers.

        A terminal whose shell already exited has nothing left to kill; closing its tab
        only removes the row, so no second `terminal_exit` is sent.
        """
        self._closing = True
        was_alive = self.alive
        self._kill_group()
        if was_alive:
            code = await asyncio.to_thread(self._reap)
            self.alive = False
            self.exit_code = code
        self._close_fds()
        if was_alive:
            await self._notify(
                {
                    "type": "terminal_exit",
                    "session_id": self.session_id,
                    "terminal_id": self.terminal_id,
                    "code": self.exit_code,
                }
            )
        await self._notify(
            {
                "type": REPLY_TYPES["terminal_close"],
                "session_id": self.session_id,
                "terminal_id": self.terminal_id,
            }
        )
        task, self._sender_task = self._sender_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: B014
                pass

    def _kill_group(self) -> None:
        if self._winpty is not None:
            try:
                self._winpty.terminate(force=True)
            except Exception:  # noqa: BLE001
                pass
            return
        proc = self._proc
        if proc is None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _close_fds(self) -> None:
        master, self._master = self._master, None
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass


class TerminalRegistry:
    """Every session's terminals, in memory only (a daemon restart starts empty)."""

    def __init__(self) -> None:
        self._terms: dict[str, dict[str, Terminal]] = {}
        self._seq: dict[str, int] = {}

    def list(self, session_id: str) -> list[Terminal]:
        return list(self._terms.get(session_id, {}).values())

    def get(self, session_id: str, terminal_id: str) -> Optional[Terminal]:
        return self._terms.get(session_id, {}).get(terminal_id)

    def count(self, session_id: str) -> int:
        return len(self._terms.get(session_id, {}))

    @staticmethod
    def _next_title(table: dict[str, Terminal]) -> str:
        """The smallest positive integer this session is not using as a title."""
        used = {t.title for t in table.values()}
        n = 1
        while str(n) in used:
            n += 1
        return str(n)

    def create(
        self,
        session_id: str,
        *,
        cwd: str,
        shell: str,
        cols: int,
        rows: int,
        loop: asyncio.AbstractEventLoop,
    ) -> Terminal:
        table = self._terms.setdefault(session_id, {})
        if len(table) >= MAX_TERMINALS_PER_SESSION:
            raise TerminalError(
                f"this session already has {MAX_TERMINALS_PER_SESSION} terminals — close one first"
            )
        seq = self._seq.get(session_id, 0) + 1
        self._seq[session_id] = seq
        terminal = Terminal(
            session_id=session_id,
            terminal_id=f"t{seq}",
            title=self._next_title(table),
            cwd=cwd,
            shell=shell,
            cols=cols,
            rows=rows,
            loop=loop,
        )
        table[terminal.terminal_id] = terminal
        return terminal

    def remove(self, session_id: str, terminal_id: str) -> None:
        self._terms.get(session_id, {}).pop(terminal_id, None)

    def unsubscribe(self, ws: Any) -> None:
        """A connection went away: drop it from every terminal's watcher list.

        Without this the connection stays in the list and every terminal would keep
        sending it a frame every 16 ms for as long as the daemon lives. The pty and the
        terminal stay — only the watcher goes.
        """
        for table in self._terms.values():
            for terminal in table.values():
                terminal.unsubscribe(ws)

    async def close_session(self, session_id: str) -> None:
        """Every terminal of one session goes (the session's directory is being deleted)."""
        table = self._terms.pop(session_id, {})
        for terminal in list(table.values()):
            try:
                await terminal.close()
            except Exception:  # noqa: BLE001 — one stuck pty must not keep the rest alive
                logger.warning(
                    "terminal %s: close failed during session delete",
                    terminal.terminal_id,
                    exc_info=True,
                )
        self._seq.pop(session_id, None)

    def shutdown(self) -> None:
        """Kill every process group without waiting for the frames (daemon exit)."""
        for table in self._terms.values():
            for terminal in table.values():
                terminal._closing = True
                terminal._kill_group()
        self._terms.clear()


# ── dispatch ──────────────────────────────────────────────────────────────


def _positive_int(value: Any, name: str, *, default: Optional[int] = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise TerminalError(f"{name} must be an integer")
    if value < 1 or value > 2000:
        raise TerminalError(f"{name} out of range")
    return value


def _resolve_cwd(server: Any, session_id: str, requested: Any) -> str:
    """Where a new terminal starts.

    Without `cwd` it is the session's own agent directory, resolved the same way the
    session resolves it (`_canonical_session_cwd`); a session the index cannot place gets
    no terminal rather than one in a guessed directory. With `cwd` it is that path: a
    directory is used as it is, a file becomes its parent, and neither — or a relative
    path — is refused instead of quietly falling back to the agent directory, so nobody
    ends up typing commands in the wrong place.
    """
    if requested is not None and requested != "":
        if not isinstance(requested, str) or not os.path.isabs(requested):
            raise TerminalError("cwd must be an absolute path")
        if os.path.isdir(requested):
            return requested
        if os.path.isfile(requested):
            return os.path.dirname(requested)
        raise TerminalError(f"no such directory: {requested}")
    cwd = server._canonical_session_cwd(session_id)
    if not cwd:
        raise TerminalError(f"no directory is known for session {session_id!r}")
    if not os.path.isdir(cwd):
        raise TerminalError(f"no such directory: {cwd}")
    return cwd


def _resolve_shell(requested: Any) -> str:
    if sys.platform == "win32":
        shell = requested if isinstance(requested, str) and requested else "powershell"
        if shell not in WINDOWS_SHELLS:
            raise TerminalError(f"unknown shell: {shell!r}")
        return shell
    return default_shell()


async def handle(server: Any, msg_type: str, msg: dict, ws: Any) -> None:
    """One terminal message, dispatched from the daemon's `_process_message`."""
    session_id = str(msg.get("session_id") or "")
    reply = REPLY_TYPES.get(msg_type)

    async def fail(reason: str) -> None:
        if reply:
            await server._send(ws, {"type": reply, "error": reason})

    if not session_id:
        await fail("session_id is required")
        return

    registry: TerminalRegistry = server._terminals

    if msg_type == "terminal_list":
        await server._send(
            ws,
            {
                "type": reply,
                "session_id": session_id,
                "terminals": [t.descriptor() for t in registry.list(session_id)],
            },
        )
        return

    if msg_type == "terminal_open":
        try:
            cols = _positive_int(msg.get("cols"), "cols", default=80)
            rows = _positive_int(msg.get("rows"), "rows", default=24)
            cwd = _resolve_cwd(server, session_id, msg.get("cwd"))
            shell = _resolve_shell(msg.get("shell"))
            terminal = registry.create(
                session_id,
                cwd=cwd,
                shell=shell,
                cols=cols,
                rows=rows,
                loop=asyncio.get_running_loop(),
            )
        except TerminalError as exc:
            await fail(str(exc))
            return
        except OSError as exc:
            await fail(f"could not start a shell: {exc}")
            return
        terminal.subscribe(ws)
        await server._send(
            ws,
            {
                "type": reply,
                "session_id": session_id,
                "terminal_id": terminal.terminal_id,
                "title": terminal.title,
                "cwd": terminal.cwd,
                "shell": terminal.shell,
                "cols": terminal.cols,
                "rows": terminal.rows,
            },
        )
        return

    terminal_id = str(msg.get("terminal_id") or "")
    terminal = registry.get(session_id, terminal_id)

    if msg_type == "terminal_attach":
        if terminal is None:
            await fail(f"no such terminal: {terminal_id!r}")
            return
        terminal.subscribe(ws)
        await server._send(
            ws,
            {
                "type": reply,
                "session_id": session_id,
                "terminal_id": terminal.terminal_id,
                "title": terminal.title,
                "cols": terminal.cols,
                "rows": terminal.rows,
                "alive": terminal.alive,
                "exit_code": terminal.exit_code,
                "replay": terminal.replay(),
            },
        )
        return

    if msg_type == "terminal_input":
        if terminal is None:
            return
        try:
            raw = base64.b64decode(str(msg.get("data") or ""), validate=False)
        except Exception:  # noqa: BLE001 — a malformed paste is dropped, not fatal
            return
        if raw:
            terminal.write(raw)
        return

    if msg_type == "terminal_resize":
        if terminal is None:
            return
        try:
            cols = _positive_int(msg.get("cols"), "cols")
            rows = _positive_int(msg.get("rows"), "rows")
        except TerminalError:
            return
        terminal.resize(cols, rows)
        return

    if msg_type == "terminal_rename":
        if terminal is None:
            await fail(f"no such terminal: {terminal_id!r}")
            return
        title = str(msg.get("title") or "").strip()[:TITLE_MAX]
        if not title:
            await fail("title must not be empty")
            return
        terminal.title = title
        await terminal._notify(
            {
                "type": reply,
                "session_id": session_id,
                "terminal_id": terminal.terminal_id,
                "title": terminal.title,
            }
        )
        return

    if msg_type == "terminal_close":
        if terminal is None:
            await fail(f"no such terminal: {terminal_id!r}")
            return
        registry.remove(session_id, terminal_id)
        await terminal.close()
        return
