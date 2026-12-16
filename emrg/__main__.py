"""EMRG CLI entry point.

Usage:
    emrg                    Run client (auto-starts daemon if needed)
    emrg server             Run daemon in foreground
    emrg server stop        Stop the running daemon
    emrg server restart     Restart the daemon
    emrg stop               Stop ALL running emrg processes (daemon, TUI, GUI)
    emrg update             git pull + reinstall from source
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from emrg import __version__
from emrg._win import win32_no_window_kwargs
from emrg.connect import AuthError, cleanup_server, connect_to_server
# The credential rule's single home (#2151, issue #2156). A leaf module — stdlib only, and
# `emrg.server` resolves its package lazily — so this costs the CLI no daemon import.
from emrg.server.redaction import redact_string
from websockets.exceptions import ConnectionClosed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="emrg",
        description=(
            "EMRG — a self-evolving AI coding agent.\n\n"
            "Run 'emrg' without arguments to start the interactive TUI\n"
            "(reads files, runs commands, makes edits, learns from feedback)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run 'emrg <command> --help' for more on a specific command.",
    )
    parser.add_argument(
        "-v", "--version", action="version", version=f"emrg {__version__}"
    )
    parser.add_argument(
        "--init-auto-evolve",
        action="store_true",
        help="Enable auto-evolution for the current agent on connect.",
    )

    sub = parser.add_subparsers(dest="command", metavar="[command]")

    # emrg server [action]
    server_parser = sub.add_parser(
        "server",
        help="Manage the EMRG daemon",
        description="Manage the EMRG daemon lifecycle.",
    )
    server_actions = server_parser.add_subparsers(dest="server_action")

    server_actions.add_parser(
        "stop", help="Stop the running daemon", description="Stop the running EMRG daemon."
    )
    server_actions.add_parser(
        "restart",
        help="Restart the daemon",
        description="Stop the running daemon and start a new one. The start is "
        "verified against the daemon port before it is announced, and the exit "
        "code is non-zero when the replacement never came up (by then the old "
        "daemon is already stopped).",
    )
    # (no action = foreground run, handled in main())

    # emrg stop
    stop_parser = sub.add_parser(
        "stop",
        help="Stop ALL running emrg processes (daemon, TUI, GUI)",
        description="Stop every running emrg process: the daemon, TUI clients and "
        "the GUI app. Graceful stop first, force-kill stragglers. Also kills the "
        "bundled git tree on Windows and exits non-zero when residual processes "
        "remain (used by the Windows installer pre-stop).",
    )
    stop_parser.add_argument(
        "--skip-gui",
        action="store_true",
        help="Do not stop the GUI app and exclude it from the residual verify "
        "(used by the GUI's restart-to-apply: the GUI is the caller and "
        "relaunches itself after stop_all exits).",
    )

    # emrg update
    sub.add_parser(
        "update",
        help="Update emrg (git pull + reinstall from source)",
        description="Update emrg by pulling latest source and reinstalling.",
    )

    # emrg rant [--agent <name>] <message>
    rant_parser = sub.add_parser(
        "rant",
        help="Send feedback/complaint to EMRG for evolution analysis",
        description="Send a rant (feedback, complaint, suggestion) that the "
        "evolution system will use to discover improvement opportunities.",
    )
    rant_parser.add_argument(
        "-p", "--agent",
        help="Target agent (from agents.yml). Omit for emrg itself.",
        default=None,
    )
    rant_parser.add_argument(
        "message", nargs="+", help="Your rant/feedback/suggestion",
    )

    # emrg send — deliver a message into a session by id
    #
    # The same delivery the `send_to_session` tool makes, reached from a shell
    # instead of from a conversation (host request, 2026-12-14). That is also the
    # whole of the cross-machine route: `ssh <host> emrg send --session <id> "…"`
    # runs this command against the daemon on the machine the session lives on.
    send_parser = sub.add_parser(
        "send",
        help="Deliver a message into a session by id",
        description="Deliver a message into a session on this machine, so that "
        "session answers in its own conversation. Works over ssh — "
        "'ssh <host> emrg send --session <id> \"<text>\"' reaches a session on "
        "<host>, and 'emrg send --list' prints the ids that exist here.",
    )
    send_parser.add_argument("--session", default="", help="Target session id")
    send_parser.add_argument(
        "--cwd", default="",
        help="The session's directory; default: read from "
        "~/.emrg/global/sessions_index.json",
    )
    send_parser.add_argument(
        "--from", dest="from_session", default="",
        help="Sender's session id, named in the delivered message",
    )
    send_parser.add_argument(
        "--wait", type=int, default=0,
        help="Seconds to wait for the target's answer (0 = return once delivered)",
    )
    send_parser.add_argument(
        "--list", action="store_true",
        help="List this machine's sessions instead of sending",
    )
    send_parser.add_argument("message", nargs="*", help="The message to deliver")

    # emrg machines — the account's other machines, as the relay reports them.
    #
    # The roster a host asks for when EMRG runs on two machines: which of them are running, and
    # what sessions each has. The daemon answers from the cache its own relay link keeps, so this
    # command costs no network round trip of its own.
    sub.add_parser(
        "machines",
        help="List this account's machines and what each is running",
        description="Print every machine of this account that the relay service reports, with "
        "whether its EMRG is running and the sessions it published. A machine appears only "
        "while its daemon is connected — 'connected' is the whole of the presence this can "
        "honestly report.",
    )

    return parser


def _harden_redirected_output() -> None:
    """Keep redirected CLI output from aborting on a legacy codec.

    When stdout/stderr is a pipe or a file, Python encodes with the *locale*
    codec — ASCII under ``LANG=C``/POSIX, ``cp1252`` on older Windows, GBK on
    zh-CN hosts. Typography the CLI prints freely (em dash, arrows in the
    ``emrg update`` hints) has no mapping in some of those, so the ``print``
    raises ``UnicodeEncodeError`` mid-write and the command dies with a
    traceback: ``emrg --help > log.txt`` under an ASCII locale exited 1 and
    printed nothing at all.

    ``errors="replace"`` degrades an unencodable character to ``?`` instead of
    aborting. That is the right trade for human-facing CLI text — the typography
    is decorative, and a readable line beats a traceback. Interactive terminals
    are deliberately left alone: they can encode the text, and the TUI must not
    have its output rewritten.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            # Not a TextIOWrapper (already wrapped/closed), or the platform
            # forbids it — the status quo is no worse than before the call.
            pass


def _migrate_home_root(command: str | None) -> None:
    """Move an existing installation's global entries into ``global/`` before anything reads it.

    Runs once per start of the process that owns the root, and only for the two commands
    that own it: the daemon and the client. ``stop`` and ``update`` are left out on
    purpose — they are the paths an installation is repaired or replaced through, and a
    move that happened underneath them would be a second change while the first is in
    flight.

    Repeatable by construction (:func:`emrg.home_layout.migrate_into_global` answers an
    empty list once there is nothing left to move), and it prints nothing on a run that
    moved nothing, so a normal start stays silent.
    """
    if command not in (None, "server"):
        return
    from emrg.home_layout import half_migration_report, migrate_into_global

    moved = migrate_into_global()
    if not moved:
        # A root this pass moved nothing in may still be part migrated — the pass that
        # should have carried the register fails on the hosts that need it most — and a
        # traceback naming a module does not tell a host that a directory moved
        # (issue #3143). One line, and only when the repair could not reach it.
        report = half_migration_report()
        if report:
            try:
                print(report, flush=True)
            except (OSError, ValueError):
                pass
        return
    try:
        print(f"emrg: moved {len(moved)} global entr{'y' if len(moved) == 1 else 'ies'} "
              f"into the global/ root", flush=True)
    except (OSError, ValueError):
        pass


def main() -> None:
    _harden_redirected_output()
    parser = _build_parser()
    parsed = parser.parse_args()
    _migrate_home_root(parsed.command)

    init_auto_evolve = getattr(parsed, "init_auto_evolve", False)

    if parsed.command == "server":
        if parsed.server_action == "stop":
            _stop_daemon()
        elif parsed.server_action == "restart":
            _restart_daemon()
        else:
            _run_daemon()
    elif parsed.command == "rant":
        _send_rant(" ".join(parsed.message), agent=parsed.agent)
    elif parsed.command == "machines":
        sys.exit(_list_machines())
    elif parsed.command == "send":
        if getattr(parsed, "list", False):
            sys.exit(_list_sessions_for_sending())
        sys.exit(_send_session_message(
            parsed.session, " ".join(parsed.message), parsed.cwd,
            parsed.from_session, parsed.wait,
        ))
    elif parsed.command == "stop":
        # Windows installer pre-stop depends on the non-zero exit code when
        # residual processes remain (emrg/_stop_all.py owns the full logic).
        # --skip-gui (rant 2026-08-21T12:44:34): the GUI's restart-to-apply
        # calls `emrg stop --skip-gui` so its own process survives to relaunch.
        sys.exit(_stop_all(skip_gui=getattr(parsed, "skip_gui", False)))
    elif parsed.command == "update":
        _run_update()
    else:
        _run_client(init_auto_evolve=init_auto_evolve)


# ── Daemon lifecycle ────────────────────────────────────────────

def _start_daemon_and_report() -> int:
    """Start the daemon in the background, and say what actually happened.

    Returns the CLI's exit code: 0 once a daemon is *measured* to be up, 1 when
    the replacement never answered.

    The CLI used to spawn here itself — `subprocess.Popen(…, stderr=DEVNULL)` and
    no readiness probe — and `emrg server restart` printed `daemon started
    (pid=N).` straight after it (issue #1321). So a child that died at import or
    config-parse stage was announced as started, and the host discovered the
    truth later, from somewhere else, with no cause attached.

    Both halves of the answer already exist in `client/daemon_manager.py`, the
    path the TUI and the GUI use: it redirects the child's own stderr to
    `~/.emrg/logs/emrgd-start.err` — the only channel a child that dies before
    installing its logging handler leaves behind (issue #1276) — and it waits for
    the port before calling a start done. This path does not re-implement them, it
    *is* that path. One background start in the product instead of two that drift,
    which is precisely how one got the diagnostic and the other did not; the
    spawn-storm gate and the fail-fast exit-code check come along with it.

    `start_daemon()` raises `RuntimeError` carrying the evidence (the child's exit
    code, what this attempt appended to `emrgd.log`, the child's own stderr) when
    the daemon never answers, and that evidence is what the caller must print.
    """
    from emrg.client import daemon_manager as dm

    try:
        proc = asyncio.run(dm.start_daemon())
    except RuntimeError as exc:
        print(_start_failure_message(exc))
        return 1
    print(f"daemon started (pid={proc.pid}).")
    return 0


async def _send_shutdown() -> bool:
    """Send a graceful shutdown message to the daemon. Returns True on success."""
    try:
        ws = await asyncio.wait_for(connect_to_server(), timeout=3)
    except (ConnectionRefusedError, FileNotFoundError, OSError, asyncio.TimeoutError, AuthError):
        return False

    try:
        await ws.send(json.dumps({"type": "shutdown", "source": "emrg server stop"}, ensure_ascii=False))
        frame = await asyncio.wait_for(ws.recv(), timeout=3)
        try:
            await ws.close()
        except Exception:
            pass
        data = json.loads(frame)
        return data.get("type") == "shutdown_ack"
    except (ConnectionClosed, OSError, asyncio.TimeoutError, json.JSONDecodeError):
        return False
    return False


# An auth rejection is the one connection failure that proves a daemon answered:
# a bad or missing token, or a CLI and a daemon from different versions. Calling
# it "not running" is a lie the host then acts on — they go hunting for a process
# that is right there — and the v0.2.7-era "install ≠ running" gap is exactly how
# a version mismatch presents.
_AUTH_REFUSED = ("the daemon is running but rejected this CLI (auth failed) — "
                 "check the token / daemon version")


def _stop_failure_message(exc: BaseException) -> str:
    """The line `emrg server stop` prints when its graceful path could not run.

    Derived as a function over the exception so both branches can be asserted
    without exercising the stop path itself (a test that runs `_stop_daemon`
    would SIGTERM the daemon that is hosting the evolution — MANIFESTO 第四条
    附则二).
    """
    if isinstance(exc, AuthError):
        return f"daemon was NOT stopped: {_AUTH_REFUSED}."
    return "daemon not running."


def _start_failure_message(exc: BaseException) -> str:
    """The line `emrg server restart` prints when its replacement never answered.

    Derived as a function over the exception, the shape `_stop_failure_message`
    already uses, so the branch is assertable without stopping or starting
    `emrgd` — a test that ran the restart path would do both (MANIFESTO 第四条
    附则二).

    The exception's own text is carried through rather than summarised. It is
    `daemon_manager._startup_failure_detail`: the child's exit code, the bytes
    this attempt appended to `emrgd.log`, and the child's own stderr. Those three
    facts are what name a cause, so a tidy one-line version would put the host
    back exactly where the defect left them — told that something failed, and
    nothing more.
    """
    return (
        "daemon was NOT started: the old daemon is stopped and the replacement "
        "never answered on the daemon port —\n"
        f"{str(exc).strip()}"
    )


def _stop_daemon() -> None:
    """Stop the running emrg daemon gracefully (shutdown msg, fallback to SIGTERM)."""
    # Try graceful shutdown via protocol
    if asyncio.run(_send_shutdown()):
        print("daemon stopped (graceful shutdown).")
        return

    # Fallback: SIGTERM via ping PID
    try:
        async def _get_pid():
            ws = await asyncio.wait_for(connect_to_server(), timeout=3)
            await ws.send(json.dumps({"type": "ping"}, ensure_ascii=False))
            frame = await asyncio.wait_for(ws.recv(), timeout=3)
            try:
                await ws.close()
            except Exception:
                pass
            return json.loads(frame) if frame else {}

        info = asyncio.run(_get_pid())
        pid = info.get("pid", 0)
        if pid:
            print(f"stopping daemon (pid={pid}) via SIGTERM ...")
            os.kill(pid, signal.SIGTERM)
            # Wait on the pid, not on the port file: the wait is what keeps a
            # restart from spawning a second daemon (rant 2026-08-18T12:49:09).
            # ⚠️ The probe is `emrg._stop_all.pid_alive`, never a bare
            # `os.kill(pid, 0)`: signal.CTRL_C_EVENT is 0, so on Windows that
            # call is a Ctrl+C to the pid's console process group — every
            # process sharing the console, this shell included (issue #1349).
            from emrg._stop_all import pid_alive

            for _ in range(20):
                if not pid_alive(pid):
                    break
                time.sleep(0.15)
            cleanup_server()
            print("daemon stopped.")
        else:
            print("daemon not running (no pid from ping).")
    except (ConnectionClosed, OSError, asyncio.TimeoutError, json.JSONDecodeError,
            AuthError) as exc:
        print(_stop_failure_message(exc))


# ── Stop everything (`emrg stop`) ──────────────────────────────

def _match_emrg_client(cmd: str) -> bool:
    """True if a process command line belongs to an emrg process (TUI/daemon/GUI).

    Delegates to ``emrg._stop_all.match_cmdline`` — the single source of truth
    shared with the standalone installer script (bin/stop_all.py).
    """
    from emrg._stop_all import match_cmdline
    return match_cmdline(cmd)


def _scan_emrg_client_pids(ps_output: str, own_pid: int) -> list[int]:
    """Parse `ps -axww -o pid=,command=` output → pids of emrg processes.

    `own_pid` is excluded so `emrg stop` (itself `python -m emrg stop`) never
    kills the CLI that is running it. Delegates to ``emrg._stop_all.scan_pids``.
    """
    from emrg._stop_all import scan_pids
    return scan_pids(ps_output, own_pid)


def _stop_all(skip_gui: bool = False) -> int:
    """Stop every running emrg process: daemon, TUI, GUI (+ bundled git on
    Windows) and verify. Returns 0 on clean stop, 1 when residual processes
    remain — the Windows installer aborts on the non-zero exit.

    ``skip_gui=True`` (CLI ``--skip-gui``, rant 2026-08-21T12:44:34): the
    GUI's restart-to-apply keeps its own process alive and excluded from the
    residual verify — forwarded to ``stop_all``.

    All logic lives in ``emrg/_stop_all.py`` (pure stdlib) so the installer
    can also run it standalone with the runtime's Python; this function is
    the ``emrg stop`` CLI entry point that propagates the exit code.
    """
    from emrg._stop_all import stop_all
    return stop_all(skip_gui=skip_gui)


def _restart_daemon() -> None:
    """Stop the daemon, start a replacement, and report the start it measured.

    The exit code follows the outcome (issue #1321): a restart that leaves no
    daemon listening exits non-zero instead of announcing a start that never
    happened, so a script — or the host — can tell the two apart.
    """
    print("restarting daemon ...")
    _stop_daemon()

    # Wait a beat for the old socket to be cleaned up
    time.sleep(0.3)

    sys.exit(_start_daemon_and_report())


# ── Foreground daemon ───────────────────────────────────────────

def _run_daemon() -> None:
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Suppress noisy httpcore/httpx DEBUG logs (rant #24)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from emrg.config import load_config
    from emrg.memory import NotARegularFile
    from emrg.tool_path import ensure_tool_dirs

    # Rant 2026-09-27T19:45:54 defect B — the same normalization the `emrgd`
    # launcher's entry does, so `emrg server` (foreground) and a GUI-started
    # daemon see the same tool directories.
    ensure_tool_dirs()

    try:
        config = load_config()
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except NotARegularFile as e:
        # `load_config` refuses a config that is not a regular file (issue #2103) before
        # opening it — a FIFO there would otherwise block this process forever, with no
        # output on either channel. A refusal this command cannot act on is reported the
        # same way a missing config is: one line, exit 1.
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    from emrg.server.daemon import run_server

    # The foreground daemon runs on the file it just read, section by section, so its
    # registry, upgrade manager and MCP connections come from the same text as its `[llm]`.
    asyncio.run(
        run_server(
            config.llm,
            update_config=config.update,
            sandbox_config=config.sandbox,
            mcp_config=config.mcp,
        )
    )


# ── Rant ──────────────────────────────────────────────────────

def _send_rant(message: str, agent: str | None = None) -> None:
    """Send a rant/feedback message to the daemon for evolution analysis."""
    # Parse @agent from message if -p/--agent not explicitly set
    # (matching TUI /rant @agent behavior — app.py:1365-1369)
    if agent is None and message.startswith("@"):
        parts = message.split(None, 1)
        agent = parts[0][1:]  # strip @
        message = parts[1] if len(parts) > 1 else ""

    async def _do() -> None:
        try:
            ws = await asyncio.wait_for(connect_to_server(), timeout=3)
        except AuthError:
            print(f"rant not sent: {_AUTH_REFUSED}.")
            # Today this path ends in an unhandled AuthError, so the exit code is
            # already 1 — keep it. (The sibling "not running" branch exits 0; that
            # is pre-existing and a separate intent, not smuggled in here.)
            raise SystemExit(1)
        except (ConnectionError, FileNotFoundError, OSError, asyncio.TimeoutError):
            print("daemon not running. Start it first with: emrg")
            return

        payload: dict = {
            "type": "rant",
            "message": message,
            "timestamp": datetime.now().isoformat(),
        }
        if agent:
            payload["agent"] = agent

        await ws.send(json.dumps(payload, ensure_ascii=False))

        frame = await asyncio.wait_for(ws.recv(), timeout=5)
        try:
            await ws.close()
        except Exception:
            pass

        resp = json.loads(frame)
        if resp.get("ok"):
            print(f"rant recorded ({resp.get('count', 0)} total). The evolution system will review it.")
        else:
            print(f"error: {resp.get('error', 'unknown')}")

    asyncio.run(_do())


# ── Client ────────────────────────────────────────────────────

class _RedactClientLogRecords(logging.Filter):
    """Mask inline credentials in every record the client's log sink writes.

    The client's log is the same kind of artefact as the daemon's: a file a host pastes into
    an issue. It carries the host's own text by design — the submitted message, the stream
    coming back, and the chat rows on every delta — and the rule's origin (rant
    ``2026-08-06T10:21:26``) is a credential typed into the TUI, which is exactly what those
    records hold: measured 2026-10-12 on the host's own ``~/.emrg/emrg-client.log``, five
    sites in ``emrg/client/app.py`` print it (``ENTER``, ``SUBMIT``, ``DONE: stream_buffer``
    and the two ``ROWS`` lines, the last of which runs once per delta).

    Applied at the **sink** rather than at each of those call sites, and that is the point:
    the rule has one home (``emrg/server/redaction.py``, #2151) and a site added later is
    covered by construction instead of by remembering. A record's own text is redacted
    *before* formatting, so ``%r`` and ``%s`` both see the masked value.

    Only string parts are touched: a non-string argument keeps its identity, so a caller
    that logs an object still sees the object in ``record.args``.
    """

    @staticmethod
    def _redact(value):
        return redact_string(value) if isinstance(value, str) else value

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.msg)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(self._redact(a) for a in args)
        elif isinstance(args, dict):
            record.args = {k: self._redact(v) for k, v in args.items()}
        else:
            record.args = self._redact(args)
        return True


def _configure_client_logging() -> Path:
    """Write client logs to ``<cwd>/.emrg/emrg-client.log`` — unless that is not a regular file.

    A module-level helper rather than a block inside `_run_client`, because a test that
    had to reach this through the client would have to start the TUI — which is why this
    sink was still asking nothing while its three siblings were fixed. Returns the path
    it derived, so a caller can assert the derivation without opening anything.
    """
    log_dir = Path.cwd() / ".emrg"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "emrg-client.log"

    from logging.handlers import RotatingFileHandler

    from emrg.tools.base import non_regular_kind

    handlers: list[logging.Handler] = []
    # ── An open is not a read, and this one is on the client's startup path ──
    #
    # `RotatingFileHandler` opens its subject at **construction**, so a FIFO at this path
    # blocks here — before the TUI exists, where nothing the host can press reaches it —
    # and `open()` on a FIFO raises nothing, so no `except OSError` could bound it. A
    # directory is the same defect in the other shape: it raises `IsADirectoryError`
    # straight out of `_run_client`, so the client never starts at all. Measured
    # 2026-10-12 (`cyc20261012-060054`) on master `23bec8dc`, the block below replicated in
    # a child, one child per subject kind, 10 s cap: a FIFO **did not return within 10 s**,
    # a directory raised `IsADirectoryError` in 0.08 s, a regular file returned in 0.22 s.
    # The path is under `<cwd>/.emrg/` — the **workspace**, the agent's own write surface —
    # so this is reachable rather than theoretical.
    #
    # Skipped rather than raised, for the daemon's own reason one sink over (#2117): a log
    # sink must not become a startup dependency, and a client that refuses to start over a
    # log file is down for a reason the host never chose. The reason is said on stderr
    # instead of swallowed — still the terminal here, because the TUI has not taken the
    # screen yet.
    #
    # Absent is not a refusal: the normal case is a file that does not exist yet, and
    # `non_regular_kind` *stats*, so absence arrives as an `OSError` rather than as a
    # `None` kind.
    try:
        kind = non_regular_kind(log_path)
    except OSError:
        kind = None
    if kind is not None:
        sys.stderr.write(
            f"emrg: {log_path} is {kind}, not a regular file — no client file log this run\n"
        )
        sys.stderr.flush()
    else:
        file_handler = RotatingFileHandler(
            str(log_path), maxBytes=10 * 1024 * 1024, backupCount=3,
            # encoding="utf-8" — symmetric with the daemon's #556 fix:
            # the default locale code page (GBK on zh-CN Windows) cannot
            # encode U+FFFD and logging.emit would crash with "--- Logging
            # error ---", polluting the shared TUI terminal. errors=
            # "backslashreplace" is defense-in-depth: logging must never
            # crash on exotic characters (rant 2026-08-08T09:35:30).
            encoding="utf-8", errors="backslashreplace",
        )
        # The sink states the rule for everything it writes (issue #2156), so a call site
        # added later cannot silently reprint a credential into this file.
        file_handler.addFilter(_RedactClientLogRecords())
        handlers.append(file_handler)

    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )

    # Suppress noisy third-party DEBUG logs
    logging.getLogger("markdown_it").setLevel(logging.WARNING)
    # Frame-level DEBUG *is* the conversation (rant 2026-08-06T10:21:26): `websockets`
    # logs every frame it sends and receives with the payload inside the record, so with
    # the root at DEBUG the client's own log file collected them — measured 2026-10-12 on
    # the host's `~/.emrg/emrg-client.log`: 3226 `websockets.client` records, 3129 of them
    # received `TEXT` frames, half the file's lines. The daemon's sink states the same rule
    # for the same library (`emrg/server/__main__.py`); this is the client's half of it.
    # INFO is the trade the daemon already makes: connection open/closed survives, the
    # per-frame records do not.
    logging.getLogger("websockets").setLevel(logging.INFO)
    return log_path


# ── Session messaging ──────────────────────────────────────────

def _list_sessions_for_sending() -> int:
    """Print this machine's sessions: id, last update, title, directory.

    Read from the same index a delivery is resolved through, so the ids printed
    here are exactly the ids `--session` accepts — a listing computed another way
    would be a second answer to one question, and the wrong one when they parted.
    """
    from emrg.sessions_index import _load, sessions_index_path

    index = _load(sessions_index_path())
    rows: list[tuple[str, str, str, str]] = []
    for sid, entry in (index or {}).items():
        if not isinstance(entry, str) or not entry:
            continue
        # Ask the subject's kind before opening it: a `meta.json` that is a FIFO
        # blocks the read until a peer appears, and this listing is a command a host
        # (or an ssh hop) runs interactively — it must answer or say why, not wait.
        from emrg.tools.base import non_regular_kind

        meta_path = Path(entry) / "meta.json"
        if non_regular_kind(meta_path) is not None:
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        rows.append((
            str(meta.get("updated_at") or ""),
            str(sid),
            str(meta.get("title") or ""),
            str(meta.get("cwd") or ""),
        ))
    rows.sort(reverse=True)
    if not rows:
        print("no sessions on this machine (~/.emrg/global/sessions_index.json is empty)")
        return 0
    for updated, sid, title, cwd in rows:
        print(f"{sid}  {updated[:19]:19}  {(title or '(untitled)')[:28]:28}  {cwd}")
    print(f"\n{len(rows)} session(s). Send with: emrg send --session <id> \"<message>\"")
    return 0


def _list_machines() -> int:
    """Print the account's machines: which are running, and the sessions each published.

    Read from the local daemon rather than from the service, so one command answers even when the
    service is the thing that is down — and so the answer is what this machine's link last heard,
    which is the same cache the interface reads.
    """
    async def _do() -> int:
        try:
            ws = await asyncio.wait_for(connect_to_server(), timeout=5)
        except AuthError:
            print(f"not read: {_AUTH_REFUSED}.")
            return 1
        except (ConnectionError, FileNotFoundError, OSError, asyncio.TimeoutError):
            print("no daemon on this machine, so there is no roster to read. "
                  "Start one with: emrg server")
            return 1
        try:
            await ws.send(json.dumps({"type": "list_machines"}))
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        finally:
            try:
                await ws.close()
            except Exception:
                pass
        if not frame.get("linked"):
            print("this machine is not linked to the account — log in first "
                  "(the relay publishes a machine only after a login).")
            return 0
        machines = frame.get("machines") or []
        if not machines:
            print("no other machine of this account is running EMRG right now.")
            return 0
        for machine in machines:
            listing = machine.get("listing") or {}
            sessions = listing.get("sessions") or []
            agents = listing.get("agents") or []
            # Host, 2026-12-16: the roster now carries every machine of the account, a name a
            # person gave each one, and whether it is online — a machine that is off has no
            # listing to print and says so instead of "running".
            live = machine.get("online") is True
            label = machine.get("name") or machine.get("machine_id", "")
            this_one = "  (this machine)" if machine.get("this_machine") else ""
            if live:
                print(
                    f"{label}  {machine.get('machine_id', '')[:12]}  running{this_one}  "
                    f"{len(agents)} agent(s)  {len(sessions)} session(s)  "
                    f"seen {machine.get('seen_seconds_ago', 0)}s ago"
                )
            else:
                print(f"{label}  {machine.get('machine_id', '')[:12]}  offline{this_one}")
            for row in sessions:
                print(
                    f"    remote|{machine.get('machine_id', '')}|{row.get('session_id', '')}"
                    f"  {(row.get('title') or '(untitled)')[:40]:40}  "
                    f"[{row.get('agent', '')}]  {str(row.get('updated_at') or '')[:19]}"
                )
        print("\nOpen one of these from the GUI or the TUI: a remote session behaves as a local "
              "one, and its id is the one printed above.")
        return 0

    return asyncio.run(_do())


def _send_session_message(
    session: str, message: str, cwd: str = "", sender: str = "", wait_s: int = 0,
) -> int:
    """Deliver one message into one session and report what happened.

    Answers with the exit code a script can act on: 0 once the daemon accepted the
    message (and, with `--wait`, printed the answer), 1 when the delivery or the
    wait failed, 2 when the command itself was incomplete.
    """
    if not session:
        print("error: --session <id> is required "
              "(list this machine's ids with: emrg send --list)")
        return 2
    if not message.strip():
        print("error: the message is empty")
        return 2
    budget = max(wait_s, 0)

    async def _do() -> int:
        try:
            ws = await asyncio.wait_for(connect_to_server(), timeout=5)
        except AuthError:
            print(f"not sent: {_AUTH_REFUSED}.")
            return 1
        except (ConnectionError, FileNotFoundError, OSError, asyncio.TimeoutError):
            print("no daemon on this machine, so nothing was delivered. "
                  "Start one with: emrg server")
            return 1
        payload = {
            "type": "deliver",
            "session_id": session,
            "cwd": cwd,
            "prompt": message,
            "from_session_id": sender,
            "wait_s": budget,
        }
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            # The daemon answers `delivered` at once and `deliver_result` after the
            # wait it was given; the extra 30 s is this side's own bound on a
            # daemon that stopped answering, never a second wait budget.
            deadline = time.monotonic() + budget + 30
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print("the daemon did not answer in time; the message may still "
                          "have been delivered — check the target session")
                    return 1
                frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
                kind = frame.get("type")
                if kind == "delivered":
                    if frame.get("error"):
                        print(f"error: {frame['error']}")
                        return 1
                    if frame.get("queued"):
                        print(f"queued behind the target's running turn "
                              f"(position {frame.get('position', 0)})")
                    if budget <= 0:
                        print(f"delivered to {session}")
                        return 0
                elif kind == "deliver_result":
                    if frame.get("error"):
                        print(f"error: {frame['error']}")
                        return 1
                    print(frame.get("text", ""))
                    return 0
        finally:
            try:
                await ws.close()
            except Exception:
                pass

    return asyncio.run(_do())


def _run_client(init_auto_evolve: bool = False) -> None:
    _configure_client_logging()

    from emrg.client.app import run_client

    # No local configuration is created here any more: configuration lives on the service
    # and the daemon is its only reader (design 2026-12-12 §01).
    run_client(init_auto_evolve=init_auto_evolve)


# ── Update ────────────────────────────────────────────────────

def _run_update() -> None:
    """git pull the latest source and reinstall via uv tool install.

    Packaged mode (rant #12 §9 R86): when no source dir is detectable the
    binary install cannot self-update — print a pointer to GitHub Releases
    and exit (v1.1 adds binary self-update).
    """
    source_dir = _find_source_dir()
    if source_dir is None:
        print(
            "EMRG is installed in packaged mode — self-update is not supported yet.\n"
            "Please download the new version from GitHub Releases:\n"
            "  https://github.com/argszero/emrg/releases",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"source: {source_dir}")

    # Step 0: stop the running daemon (if any)
    _stop_daemon()

    # Step 1: git pull (10s timeout, skip if stuck)
    print("→ git pull ...")
    try:
        result = subprocess.run(
            ["git", "pull"],
            cwd=source_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            **win32_no_window_kwargs(),
        )
        if result.returncode != 0:
            print(f"git pull failed:\n{result.stderr}", file=sys.stderr)
            sys.exit(1)
        print(result.stdout.strip() or "Already up to date.")
    except subprocess.TimeoutExpired:
        print("git pull timed out (>10s), skipping to install ...")

    # Step 2: reinstall
    print("→ uv tool install --reinstall -e . ...")
    result = subprocess.run(
        ["uv", "tool", "install", "--reinstall", "-e", "."],
        cwd=source_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        **win32_no_window_kwargs(),
    )
    if result.returncode != 0:
        print(f"reinstall failed:\n{result.stderr}", file=sys.stderr)
        sys.exit(1)
    print(result.stdout.strip())

    # Step 3: show version info
    print(
        f"emrg {__version__} — update complete (daemon will restart on next emrg)"
    )


def _find_source_dir() -> Path | None:
    """Find the emrg source directory (the git repo root).

    R86 (rant #12 §9): only the emrg package's parent directory is a valid
    source dir. NEVER fall back to the current working directory or walk up
    from cwd — in packaged mode a user running ``emrg update`` from any git
    repo would otherwise have an unrelated repo pulled/upgraded (dangerous).
    """
    import emrg

    # Editable install path: emrg.__file__ → parent → parent is the git repo
    pkg_dir = Path(emrg.__file__).resolve().parent  # .../site-packages/emrg/
    source_dir = pkg_dir.parent  # repo root when installed with -e .
    git_dir = source_dir / ".git"
    if git_dir.exists():
        return source_dir
    return None


if __name__ == "__main__":
    main()
