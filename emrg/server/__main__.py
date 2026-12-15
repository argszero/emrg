"""Entry point for EMRG daemon: python -m emrg.server"""
import asyncio
import logging
import sys
import traceback
from logging.handlers import RotatingFileHandler

from emrg.config import logs_dir, migrate_legacy_registry
from emrg.logfiles import migrate_legacy_logs
from emrg.server.daemon import DaemonExit, _non_regular_kind, run_server
from emrg.server.logcontext import session_label
from emrg.server.rants import migrate_rant_agent_field
from emrg.server.scheduler import migrate_task_config_keys
from emrg.tool_path import ensure_tool_dirs


class _TaskColumnFormatter(logging.Formatter):
    """Formatter with dedicated [task] + [session] columns.

    Rant 2026-08-19T10:18:44 ([task]): scheduler TaskHandler logs carry a
    ``task`` extra (per-task LoggerAdapter in scheduler.py); this formatter
    renders it as a short, eye-scanable ``[task-name]`` column.
    Rant 2026-08-24T10:48:50 ([session]): daemon session-core logs carry the
    current session label via the ``emrg.server.logcontext.session_label``
    ContextVar (set around each message's tool loop); rendered as a
    ``[session]`` column (``session_id`` or ``session_id:name``).

    Records without a task/session context fall back to ``-`` so the columns
    never break formatting. Log consumers that grep ``TaskHandler[...]`` keep
    working — the in-message prefix is retained.
    """

    def format(self, record: logging.LogRecord) -> str:
        task = getattr(record, "task", "-")
        record.task = task if task else "-"
        sess = session_label.get()
        record.session = sess if sess else "-"
        return super().format(record)


_fmt = _TaskColumnFormatter(
    "%(asctime)s [%(levelname)s] [%(task)s] [%(session)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def _configure_logging() -> None:
    """Write daemon logs to ``~/.emrg/logs/emrgd.log`` so they survive stderr=DEVNULL.

    The directory comes from the one derivation (`emrg.config.logs_dir`, rant
    2026-10-09T14:20:18). The migration of any log left in the config root runs
    **here and only here** — before the handler below is constructed, because a
    `RotatingFileHandler` freezes its path at construction and would recreate the
    old one (see `emrg/logfiles.py`).
    """
    log_dir = logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    migrate_legacy_logs(log_dir)
    log_file = log_dir / "emrgd.log"
    handlers: list[logging.Handler] = []
    # ── An open is not a read, and this one runs before the daemon can serve anything ──
    #
    # `RotatingFileHandler` opens its subject at **construction**, so a FIFO at this path
    # would block here — on the daemon's startup path, before it has answered anyone — and
    # `open()` on a FIFO raises nothing, so no handler can bound it. A directory is the same
    # defect in a different shape: it raises `IsADirectoryError` straight out of `main()`.
    # Measured 2026-10-12 (`cyc20261012-000836`) on master `17d3dadc`: `_configure_logging()`
    # **did not return in 10 s** under a `mkfifo`, where the same fixture with a regular file
    # returned in 0.12 s.
    #
    # Skipped rather than raised, because a log sink must not become a startup dependency: a
    # daemon that cannot write its log file still serves, while a daemon that refuses to start
    # over one is down for a reason the host never chose. The reason is said on stderr instead
    # of swallowed. Named limit: a spawned daemon's stderr is DEVNULL (`daemon_manager`
    # spawns it that way, which is the whole reason this file log exists), so the note is
    # readable in an interactive run only — the degraded mode is silent by construction, and
    # what is visible is the file's absence under `~/.emrg/logs/`.
    kind = _non_regular_kind(log_file)
    if kind is not None:
        sys.stderr.write(
            f"emrg: {log_file} is {kind}, not a regular file — no file log this run\n"
        )
        sys.stderr.flush()
    else:
        file_handler = RotatingFileHandler(
            str(log_file), maxBytes=10 * 1024 * 1024, backupCount=3,
            encoding="utf-8",  # rant 2026-08-07T14:00Z: default locale code page (GBK on zh-CN Windows) mojibakes CJK log lines
        )
        file_handler.setFormatter(_fmt)
        handlers.append(file_handler)
    # StreamHandler only for interactive runs: daemon_manager spawns emrgd
    # with stderr=DEVNULL, so the stream handler is pure waste there — and
    # since _redirect_std_streams() later points sys.stderr at the crash log,
    # a stream handler would duplicate the whole log into it (rant
    # 2026-08-25T09:25:32 wants an *independent* crash log).
    if sys.stderr.isatty():
        stream_handler = logging.StreamHandler()  # visible when run directly
        stream_handler.setFormatter(_fmt)
        handlers.append(stream_handler)

    logging.basicConfig(
        level=logging.DEBUG,
        handlers=handlers,
    )
    # Suppress noisy httpcore/httpx DEBUG logs (rant #24)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Suppress websockets frame-level DEBUG (rant 2026-08-06T10:21:26):
    # 帧级收发日志占 emrgd.log ~90% 纯噪音。设 INFO 保留连接建立/关闭事件，
    # 仅滤掉 DEBUG 帧收发（比 WARNING 更细——不丢连接生命周期信息）。
    logging.getLogger("websockets").setLevel(logging.INFO)


def _crash_log_path():
    """Where the daemon's stdout/stderr sink lives (one derivation, rant 2026-10-09T14:20:18).

    A named site rather than an expression inside `_redirect_std_streams`, so the
    path can be asserted without re-pointing this process's own `sys.stdout` and
    `sys.stderr` — which is what the writer does and why a test may only call it
    in a subprocess.
    """
    return logs_dir() / "emrgd-crash.log"


def _redirect_std_streams() -> None:
    """Redirect sys.stdout/sys.stderr to ~/.emrg/logs/emrgd-crash.log (rant
    2026-08-25T09:25:32 — daemon silent death).

    daemon_manager spawns emrgd with stdout/stderr=DEVNULL, so anything that
    bypasses logging — asyncio's default exception handler output, C-level
    abort/assert traces, faulthandler dumps — vanished silently. This gives
    the daemon a second, independent sink for such output, and enables
    faulthandler so even a fatal-signal death (SIGSEGV etc., where no Python
    code runs) leaves a stack dump behind.
    """
    crash_log = _crash_log_path()
    try:
        # The directory is created here rather than assumed: `_configure_logging`
        # runs first in `main()` and makes it, but this function is best-effort
        # and self-sufficient by design — a crash sink that silently vanishes
        # because a directory was missing is the defect it exists to prevent.
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        # The same subject as `_configure_logging`, one file over, and the same reason: this
        # is an open on the startup path, and a FIFO here would hold it for ever. A crash
        # sink that cannot be opened is already this function's answered case — the
        # `except OSError` below keeps the original DEVNULL sinks — so a subject that is not
        # a regular file takes that answer rather than a new one. Measured 2026-10-12
        # (`cyc20261012-000836`) on master `17d3dadc`: this function **did not return in 10 s**
        # under a `mkfifo` at the crash log, versus 0.24 s with a regular file.
        #
        # Named limit, so the POSIX-gated arm that carries this is a stated gap rather than an
        # unremarked one: the pipe is the **only** shape here that the `except OSError` below
        # cannot answer. A directory — the one non-regular shape every platform has — already
        # raises out of the open, and that handler returns the DEVNULL sinks exactly as this
        # guard does; measured on master `f4fe92c3` (2026-10-12, `cyc20261012-022400`) with a
        # directory at this crash log: **RETURNED**, no raise. So no FIFO-free arm can carry a
        # reading for this site, and there is no Windows-leg hole to close.
        if _non_regular_kind(crash_log) is not None:
            return  # best-effort: keep the original DEVNULL sinks
        stream = open(str(crash_log), "a", encoding="utf-8", buffering=1)
    except OSError:
        return  # best-effort: keep the original DEVNULL sinks
    sys.stdout = stream
    sys.stderr = stream
    try:
        import faulthandler

        faulthandler.enable(file=stream)
    except Exception:
        pass  # best-effort: faulthandler may reject the stream (no fileno)


def main() -> None:
    from emrg.config import EmrgConfig
    from emrg.server.config_apply import StartupConfigError, load_config_for_startup

    # The root's migration runs **here**, and first, because this is the process every
    # launch path ends in: the GUI spawns `python -m emrg.server`, the TUI client spawns
    # the same, and `emrg server` reaches it through the client's daemon manager. Wiring
    # it into the CLI alone left the two paths a host actually uses uncovered, and the
    # failure is not subtle: `load_config()` raises when its file is absent, so an
    # upgraded host's daemon would find nothing at ``global/config.toml`` — the config
    # still being at the pre-split path — and exit before it ever bound a port, which the
    # GUI reports as a daemon that will not start. Measured on this repository's own GUI
    # integration suite (CI run 44860021369, `test` leg): seven tests, `daemon token file
    # timeout`, because the daemon died before writing a token.
    #
    # It also has to run *before* `_configure_logging()`, and that is not tidiness: the
    # first thing the logging setup does is create its directory, which is now
    # ``global/logs/``. Once that exists, a host's pre-split ``logs/`` at the top level has
    # a name already taken in ``global/`` and is set aside as ``logs.pre-global`` instead
    # of landing where its reader looks — a silent split of the host's own logs.
    from emrg.home_layout import half_migration_report, migrate_into_global

    migrate_into_global()
    # The daemon is the process a GUI-only host starts, so it carries the same one-line
    # report the CLI does: a half-migrated root is otherwise visible only as a traceback.
    # Written to stderr directly, not logged: the migration runs *before*
    # `_configure_logging()`, so a record here has no handler yet - the same reason the
    # sibling guard above this writes to stderr.
    _report = half_migration_report()
    if _report:
        try:
            sys.stderr.write(_report + "\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass

    _configure_logging()
    _redirect_std_streams()
    # Rant 2026-09-27T19:45:54 defect B: the PATH this daemon was started with is
    # not the PATH its tools need. A daemon launched from the GUI inherits the
    # Dock's minimal environment, so every scheduled task's uv/gh/homebrew tool
    # vanished with it. Normalizing here — the one process all three launch paths
    # end in — also records the effective PATH in emrgd.log, where the next
    # occurrence is one grep away.
    ensure_tool_dirs()
    # Startup is inside the guard, not only the event loop. `load_config()` used to
    # run before it, so a corrupt `~/.emrg/config.toml` — measured on the host
    # 2026-09-27: a stray `probe` line appended to line 48 by a sandbox probe — raised
    # out of `main()` **having called no logger at all**. `emrgd.log` received nothing,
    # and by then `_redirect_std_streams()` had already re-pointed this child's own
    # stderr at `emrgd-crash.log`, so the captured stderr was empty as well. The
    # client's failure report reads exactly those two channels
    # (`client/daemon_manager.py::_startup_failure_detail`), so the host was told
    # "the child is already exited (exit=1)" with both channels silent — while the
    # traceback, naming the file, the line and the column, was one file over, in a
    # file no failure report reads. The guard is the fix: every startup failure now
    # reaches `emrgd.log` (the channel that report *does* read) and the exit record,
    # whatever the crash log keeps as the low-level sink.
    try:
        # One read, at startup, and no timer after it (design §06). A machine that has
        # not logged in, whose selection is empty, or whose service does not answer is
        # **unconfigured** — and that is a state this daemon serves in, not a crash: the
        # login travels through this same process, so exiting here would leave the host
        # with no way to configure anything. It refuses every task instead of running one
        # on defaults nobody chose.
        startup_error: StartupConfigError | None = None
        try:
            config = load_config_for_startup()
        except StartupConfigError as exc:
            startup_error = exc
            config = EmrgConfig()
            logging.getLogger("emrg.server").warning("%s — this daemon runs no task", exc)
        # The agent register's move from its pre-rename name runs here and only here
        # (#2521): this is the one process that owns the file, and it runs before the
        # server object below asks `emrg.config.register_for_reading()` which file to
        # open, so a host whose move succeeds is already at the new name before anything
        # reads or writes it (#2549). It is placed after `load_config()` so a startup
        # whose configuration is broken fails without touching the host's register at
        # all, and it sits in no path derivation — asking where the register lives must
        # never move it.
        migrate_legacy_registry()
        # The task table's agent key moved from `project` to `agent` (issue #2531),
        # and it moves here for the same reason: this is a process that owns the
        # file, it runs before the scheduler is constructed below, and no test path
        # reaches it — so a suite run cannot rewrite a host's live table under a
        # daemon still reading the old key. Asking a record for its agent never
        # writes; only this call does.
        migrate_task_config_keys()
        # The rant ledger's target key moved from `project` to `agent` (issue #2533),
        # and it moves here for the reason the two calls above do: this process owns
        # the file, it runs before the daemon opens the ledger, and no test path
        # reaches it. It is not a reader-side fallback on purpose — a row still
        # carrying the old key normalizes to `agent: None`, and `append_rant` is a
        # read-modify-write, so the first submission after the rename would have
        # rewritten the ledger and dropped every pre-rename target.
        migrated_rants = migrate_rant_agent_field()
        if migrated_rants:
            logging.getLogger("emrg.server").info(
                "rant ledger: moved %d row(s) from `project` to `agent`", migrated_rants
            )
        # MCP configuration lives on this machine, not in the configuration service:
        # its `[mcp]` section is read from the local config.toml, and a legacy remote
        # section is migrated there once if the local file has none yet.
        from emrg.mcp.config import ensure_local_mcp_config

        mcp_config = ensure_local_mcp_config(config.mcp)
        result = asyncio.run(
            run_server(
                config.llm,
                startup_error=startup_error,
                update_config=config.update,
                sandbox_config=config.sandbox,
                mcp_config=mcp_config,
            )
        )
    except KeyboardInterrupt:
        # SIGINT delivered at the event-loop poll point escapes the main
        # coroutine — record it here so no stop path is ever silent.
        result = DaemonExit("sigint", 130, None)
        logging.getLogger("emrg.server").info(
            "daemon terminated by SIGINT outside the event loop"
        )
    except SystemExit:
        # POSIX SIGTERM handler (daemon._sigterm_handler) → SystemExit that
        # escaped the loop.
        result = DaemonExit("sigterm", 143, None)
        logging.getLogger("emrg.server").info(
            "daemon terminated by SIGTERM outside the event loop"
        )
    except BaseException:
        result = DaemonExit("crash", 1, traceback.format_exc())
        logging.getLogger("emrg.server").critical(
            "daemon crashed outside the event loop", exc_info=True
        )
    result.write_record()
    sys.exit(result.exit_code)


if __name__ == "__main__":
    main()
