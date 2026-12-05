"""Shared pytest fixtures — hermeticity guards.

2026-08-13 incident: the full test suite intermittently wrote pytest
temp paths into the real ~/.emrg/global/agents.yml. The mechanism is a
feedback loop — once a stale entry lands in the file (seeded by the
workspace self-heal family), subsequent tests re-read it and re-write
it, advancing the pytest-N counter on every full run. The daemon's
per-cycle repair (#734) eventually cleans it, but until then the host's
GUI agent picker shows a dead path.

CI finding (PR #738): test_ws_e2e._boot_server only patched
daemon/connect config_dir, but EmrgServer.serve() builds a real
TaskScheduler whose load_and_start() → _ensure_emrg_agent_entry()
writes config_dir()/agents.yml, and whose reader/writer (`read_table`,
`write_table`) touch tasks.yml — all through scheduler.py's own
(unpatched) config_dir → on a fresh runner this hits the real ~/.emrg/
files.

This autouse fixture makes any write to the REAL ~/.emrg/global/config.toml,
~/.emrg/global/agents.yml or ~/.emrg/global/tasks.yml a hard test failure: the offending
test is named immediately instead of the pollution being discovered later
(precedent: #583 assertPortFileInTmp sandbox guard for the emrgd.token file).
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

_REAL_CONFIG_FILES = (
    (Path.home() / ".emrg" / "global" / "config.toml").resolve(),
    (Path.home() / ".emrg" / "global" / "agents.yml").resolve(),
    (Path.home() / ".emrg" / "global" / "tasks.yml").resolve(),
    # The 24-hour token ledger (rant 2026-11-19T09:31:00). Not a config file, but the one
    # file whose contents the host actually reads to see what a day cost — a test that
    # appended fabricated tokens to it would move that answer, silently and for a day.
    (Path.home() / ".emrg" / "global" / "usage-ledger.jsonl").resolve(),
)


def _is_real_config_target(path) -> bool:
    """Is ``path`` one of the host's real config files?

    The ``.emrg`` substring is a cheap pre-filter, not the rule. ``open`` is
    called for every file the suite touches, so resolving each one would put a
    ``stat`` on that path thousands of times per run; a path that cannot even
    spell the directory is answered without one.

    A pure predicate: it resolves the argument and opens nothing, which is what
    lets a test name the host's own path without the test depending on a guard
    that is working.
    """
    try:
        text = os.fspath(path)
    except TypeError:
        return False
    if isinstance(text, bytes):
        return False
    if ".emrg" not in text:
        return False
    return Path(text).resolve() in _REAL_CONFIG_FILES


def _refuse_real_config(path, seam: str) -> None:
    raise AssertionError(
        f"test attempted to write a real ~/.emrg config file via {seam}; "
        f"keep tests hermetic (target={path!r})"
    )


@pytest.fixture(autouse=True)
def _guard_real_config_files(monkeypatch):
    """Fail any test that writes a real ~/.emrg config file.

    Three files and two seams, both widened together because widening one
    without the other measures nothing.

    **The third file is ``config.toml``.** It was the one file of the three this
    fixture did not name, and it is the one whose corruption is on record: a
    stray line appended to it made ``tomllib`` raise at line 48, and the daemon
    exited during startup with the traceback landing in ``emrgd-crash.log``
    rather than in any channel a startup-failure report reads.

    **The second seam is the plain one.** ``atomic_write_yaml`` is how
    ``agents.yml`` and ``tasks.yml`` are saved, and patching it was enough
    while those were the only two files here. ``config.toml`` is not YAML: it is
    written by ``ensure_config`` through ``cfg_path.write_text``, which that
    patch never sees. So a guard naming only the YAML seam would leave
    ``config.toml`` protected by nothing but ``_redirect_the_config_path`` — and
    that redirect is precisely what a mutation arm exists to break, so it cannot
    be the only thing between a test and the host's file.
    """
    import builtins
    import io

    import emrg.server.agents as agents_mod
    import emrg.server.daemon as daemon_mod
    import emrg.server.scheduler as sched_mod

    # Every module that *writes* a config file imports the same function; a module
    # that stops importing it stops being covered here, which is why each one is
    # named rather than discovered. `agents.py` is the register's only writer since
    # #2527, so the daemon no longer imports this at all.
    orig = sched_mod.atomic_write_yaml
    assert orig is agents_mod.atomic_write_yaml, (
        "the register's writer and the task table's must share atomic_write_yaml"
    )

    def guarded(data, path, **kwargs):
        if _is_real_config_target(path):
            _refuse_real_config(path, "atomic_write_yaml")
        return orig(data, path, **kwargs)

    monkeypatch.setattr(sched_mod, "atomic_write_yaml", guarded)
    monkeypatch.setattr(agents_mod, "atomic_write_yaml", guarded)

    orig_open = builtins.open
    orig_io_open = io.open

    def guarded_open(file, mode="r", *args, **kwargs):
        # An append is the shape the incident on record took, and it is the one
        # shape a `Path` method cannot be asked about: `Path.write_text` only
        # ever truncates, so a guard over the modes is the only thing that sees
        # a line appended to a file that already exists.
        if any(flag in mode for flag in "wax+"):
            if _is_real_config_target(file):
                _refuse_real_config(file, f"open(mode={mode!r})")
        return orig_open(file, mode, *args, **kwargs)

    def guarded_io_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            if _is_real_config_target(file):
                _refuse_real_config(file, f"io.open(mode={mode!r})")
        return orig_io_open(file, mode, *args, **kwargs)

    # Two seams and no more. `Path.write_text` / `Path.write_bytes` are not
    # patched separately because they reach `io.open` through `Path.open`, so a
    # patch of their own would be a second wrapper over one write — and a guard
    # that names a seam no write reaches is a claim, not a guard. What is left
    # is one seam per call shape: the module-level `open`, and `io.open`, which
    # is what `Path.open` calls. They are separate attributes, so each has to be
    # patched; measured, dropping either one leaves the other's callers open.
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_io_open)


@pytest.fixture(autouse=True)
def _no_mcp_servers_unless_a_test_asks(monkeypatch):
    """No test connects to an MCP server this host happens to have configured.

    The daemon reads ``[mcp]`` from ``~/.emrg/global/config.toml`` and connects every
    server it finds when it serves. This host carries no such section today, so
    nothing would redden here — and that is exactly the reading worth
    distrusting: a green suite would then be a statement about this machine's
    config file rather than about the code, and the first host that configures a
    server would see a suite that spawns it.

    A test that wants a server passes ``mcp_config=`` to ``EmrgServer`` or builds
    an ``McpManager`` of its own, which is the same seam the other sections use.
    """
    import emrg.mcp.config as mcp_config_mod
    import emrg.server.daemon as daemon_mod

    monkeypatch.setattr(mcp_config_mod, "load_mcp_config", lambda: mcp_config_mod.McpConfig())
    monkeypatch.setattr(daemon_mod, "load_mcp_config", lambda: mcp_config_mod.McpConfig())


@pytest.fixture(autouse=True)
def _redirect_the_usage_ledger(monkeypatch, tmp_path):
    """Every test's 24-hour token ledger is its own file.

    Nineteen test modules drive `_run_tool_loop`, and the loop records the provider's
    usage in the daemon's ledger on every round it finishes (rant 2026-11-19T09:31:00).
    Left alone, one suite run would append thousands of fabricated tokens to the HOST's
    ``~/.emrg/usage-ledger.jsonl`` — changing the very number the host opens the status
    band to read, and keeping it wrong for a day.

    Autouse for the same reason as the guards above: the test that would leak is the one
    written three commits from now. The path is a module-level constant read per call, so
    patching it here reaches every write.
    """
    import emrg.server.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "_USAGE_LEDGER_PATH", tmp_path / "usage-ledger.jsonl")


@pytest.fixture(autouse=True)
def _redirect_the_agent_register(monkeypatch, tmp_path):
    """Every test's agent register is its own file.

    Opening a session registers the directory it runs in (#2527), so the write now sits
    on a path nearly every daemon test reaches: a test that builds an `EmrgServer` and
    sends one message would otherwise append to the HOST's ``~/.emrg/global/agents.yml``.
    Autouse for the same reason as the guard above — the test that would leak is the one
    written three commits from now.

    The seam is ``register_for_reading``, which is how the daemon asks where the register
    lives — the file that is there, not the name it belongs at (#2549). A test that wants
    to inspect or steer the register sets ``server._agents_log`` afterwards, and that
    assignment wins: the registry is rebuilt from it.

    ``life.config_dir`` is redirected with it because the judge agent's directory is a
    **sibling of the register** (``life.judge_dir``): ``serve()`` creates that directory
    before it writes the row, so a test that redirects the register alone still makes a
    ``life-judge`` directory in the host's config dir on every run that serves. The two
    are redirected together because they are one fact — where this installation's agent
    bookkeeping lives — read through two names.
    """
    import emrg.server.daemon as daemon_mod
    import emrg.server.life as life_mod

    monkeypatch.setattr(
        daemon_mod,
        "register_for_reading",
        lambda base=None: tmp_path / "agent-register" / "agents.yml",
    )
    monkeypatch.setattr(
        life_mod, "config_dir", lambda: tmp_path / "agent-register",
    )


@pytest.fixture(autouse=True)
def _redirect_abort_run_state(monkeypatch, tmp_path):
    """Redirect the abort-run counter's state file to a per-test tmp path.

    ``emrg/server/abort_runs.py`` writes its state the first time a turn aborts
    (rant 2026-09-28T15:57:31, requirement L3), so any test that drives a
    content-filter failure would otherwise count aborts in the HOST's
    ``~/.emrg/logs/abort-runs.json`` — the same class of leak
    ``_guard_real_config_files`` above closes for the config files. Autouse
    rather than opted into, because the test that would leak is the one written
    three commits from now, which will not remember this paragraph exists.
    """
    import emrg.server.abort_runs as abort_runs_mod

    monkeypatch.setattr(
        abort_runs_mod, "default_path",
        lambda: tmp_path / "abort-runs.json",
    )


@pytest.fixture(autouse=True)
def _redirect_sessions_index(monkeypatch, tmp_path):
    """Redirect the global session index to a per-test tmp file.

    Rant 2026-08-13T16:42:22 added a global ~/.emrg/sessions_index.json that
    Session._save_meta_with_title / Session.delete write to on every session
    create/append/delete. Without redirection, the whole session test suite
    would pollute the host's real index with pytest temp paths (same class as
    the agents.yml leak guarded above).
    """
    import emrg.sessions_index as sidx

    monkeypatch.setattr(
        sidx, "sessions_index_path",
        lambda: tmp_path / "sessions_index.json",
    )


@pytest.fixture(autouse=True)
def _redirect_the_config_path(monkeypatch, tmp_path):
    """Point `config_path()` at this test's scratch tree, in every module that binds it.

    The read half of what `_guard_real_config_files` enforces for writes. The
    suite never intends to touch the host's `~/.emrg/global/config.toml`, and it was
    reading it constantly: constructing a real `EmrgServer` resolves the default
    path in `ConfigReloader.__init__` (it fingerprints the file as its baseline,
    `fingerprint` reads bytes rather than statting). Measured with a spy on
    `open`/`io.open` (2026-09-18): **202 reads of the host's real file per
    full-suite run** — 201 attributed to that construction (`daemon.py:259` →
    `config_reload.py:167` → the `fingerprint` read) and 1 to a poll that let the
    reloader tick (`daemon.py:650`). Nothing failed, which is the point — a host
    read that no assertion depends on is invisible until a later edit makes an
    expectation depend on it, which is how `tests/test_ws_e2e.py`'s upgrade
    isolation became dead code and how `tests/test_config_reload.py` inherited
    14 host resolutions.

    Counting `config_path()` calls is not the same instrument: `ConfigReloader`
    resolves the path and then reads it, so a fixture that patched the reloader
    would hide the read from that spy without ever stopping it. The default path
    is only *used* when no explicit `path=` is passed — the upgrade loop's
    `load_update_config()` is the other caller, and it is not reached by the
    suite (that path's isolation is a separate red line).

    Two modules are re-pointed, because neither name is the other's alias:
    `emrg.config` (where `config_path` is defined, and where `load_config` /
    `load_update_config` call it) and `emrg.server.config_reload`, which imported
    the name by value — patching only the first leaves the reloader on the host.

    The scratch path keeps the shape of the real one — `config.toml` under a
    directory named `.emrg` — so the test whose subject *is* the default
    resolution (`tests/test_config.py::test_config_path`) still asserts what it
    means to. A test that wants a config file of its own patches `config_path`
    after this fixture, as `tests/test_upgrade.py` already does.
    """
    import emrg.config as cfg_mod
    import emrg.server.config_reload as cr_mod

    cfg_path = tmp_path / ".emrg" / "global" / "config.toml"
    monkeypatch.setattr(cfg_mod, "config_path", lambda: cfg_path)
    monkeypatch.setattr(cr_mod, "config_path", lambda: cfg_path)


@pytest.fixture(autouse=True)
def _root_the_daemon_in_a_scratch_tree(monkeypatch, tmp_path):
    """Point the daemon's global root at this test's scratch tree.

    Constructing a real `EmrgServer` resolves the global data root and **creates** it —
    `__init__` makes the root and the `skills/` directory inside it — so a suite that
    builds a server without saying where its root is writes the host's own
    `~/.emrg/global`. Before the root moved it wrote the host's `~/.emrg`, where those
    directories already existed and the create was a silent no-op; the sandbox refuses
    the write now, which is how the leak surfaced rather than being fixed.

    One module is re-pointed, and it is not the one that defines the name:
    `emrg.server.daemon` imported `config_dir` by value, so patching `emrg.config`
    would leave the constructor on the host's root. A test that wants a root of its own
    passes `runtime_dir=` and wins over this default.
    """
    import emrg.home_layout as layout_mod

    # One seam, not one per module: every caller does `from emrg.config import
    # config_dir` and binds that function by value, but its body resolves
    # `emrg.home_layout.global_dir()` at call time, which asks `home_root()`. Patching
    # the name they all share therefore moves every derived path at once — the daemon's
    # root, the scheduler's log directory, the skills catalog, the register, the install
    # tree — where patching each module's binding would be a list to fall behind.
    monkeypatch.setattr(layout_mod, "home_root", lambda: tmp_path / ".emrg")


@pytest.fixture(autouse=True)
def _ensure_git_on_path(monkeypatch):
    """Make bare ``git`` subprocess calls work on hosts without PATH git.

    Tests shell out to bare ``git`` (``git ls-files``, ``git rev-parse``,
    ``git init``, ``git clone``, ...) while the product code resolves git
    through git_utils.resolve_git_gh() (install-info cache → bundled
    ~/.emrg/install → PATH). Named by that rule rather than by a list of
    callers: the "Three tests" that stood here had already fallen behind them,
    which is what a count in prose does. On packaged installs git is NOT on
    PATH, so those tests raise FileNotFoundError even though the daemon works
    (2026-08-24: 3/972 failures on a PATH-less host). When PATH has no git,
    prepend the directory of the same resolved git binary the product would
    use (same tier order, no cache write). No-op on dev/CI where git is on
    PATH.
    """
    import os
    import shutil

    if shutil.which("git"):
        return  # git already reachable (dev / CI) — nothing to do

    from emrg.server.git_utils import _cached_tool_path, _tool_in_install

    git = _cached_tool_path("git")
    if not (git and Path(git).exists()):
        git = _tool_in_install("git") or shutil.which("git")
    if not git:
        return  # no git anywhere — let the tests fail with their own error

    git_dir = str(Path(git).resolve().parent)
    monkeypatch.setenv("PATH", git_dir + os.pathsep + os.environ.get("PATH", ""))


@pytest.fixture(scope="session")
def run_guard_once():
    """Run a guard against the real checkout **once per session**, keyed on the command.

    Issue #2296 R2. The guards in ``scripts/check*.py`` that read this checkout are
    among the suite's most expensive tests: ``check-undefined-names.py`` walks the whole
    tree (~3.2 s here, and process creation costs 3-9x more on the Windows runner), and
    three legs of ``tests/test_check_undefined_names.py`` ask it the *identical*
    question — ``--root <checkout>``, same cwd, same answer — so two of those three runs
    re-measure an answer already in hand. ``tests/test_a_tree_reading_guard_names_its_tree.py``
    does the same to all seven members of the family: the verdict leg and the naming leg
    both run ``[script]`` in ``REPO_ROOT``.

    The **predicate is untouched**: the same command runs in the same cwd through the
    same interpreter and the caller reads the same ``CompletedProcess``. Only the number
    of times it runs changes, which is why the collected/passed/skipped counts are
    identical with the cache on and off.

    Safe to cache because a guard's verdict is a function of the tree it named, and
    nothing in this suite mutates a subject between two asks: tests never write the
    checkout, and they never write its ``.emrg/`` (the hermeticity fixtures above see to
    the host's copy). Keyed on ``(argv, cwd)`` — so two different questions can never
    share one answer, and a guard run from ``tmp_path`` (every naming leg's second cwd)
    always runs for real.

    **Session**-scoped, so under ``-n auto --dist loadfile`` it is per worker and shared
    by every file that worker runs; the guaranteed hits are *within* a file, which is
    exactly where the repetition is.
    """
    import subprocess
    import sys

    runs: dict[tuple[tuple[str, ...], str], subprocess.CompletedProcess] = {}

    def run(argv, cwd, *, timeout: int = 180) -> subprocess.CompletedProcess:
        key = (tuple(str(arg) for arg in argv), str(cwd))
        proc = runs.get(key)
        if proc is None:
            proc = subprocess.run(
                [sys.executable, *[str(arg) for arg in argv]],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            runs[key] = proc
        return proc

    return run


@pytest.fixture(autouse=True)
def _guard_stop_all_hermeticity(monkeypatch, request):
    """⛔ Red line (host 2026-08-18T22:58, extended by rant 2026-08-25T10:42:47):
    tests must NEVER trigger a real stop step. stop_daemon() sends a shutdown
    over the websocket and kills the live emrgd (2026-08-20 16:18/16:25 real
    incidents; the daemon is EMRG's life core; rant 2026-08-20T16:32:30), and
    stop_gui()/stop_tui()/stop_bundled_git()/stop_lock_owners() kill the live
    GUI/TUI/processes on a Windows run (rant 2026-08-25T10:42:47:
    test_stop_all.py:770 only isolated stop_daemon, so the other four ran for
    real under the mocked Windows branch). Any test that calls stop_all()/
    stop_*() without isolating the killer now fails loudly with AssertionError
    instead of killing processes. Tests that DO isolate (monkeypatch.setattr(
    _stop_all, "stop_x", lambda: None)) patch after this fixture and override
    it as usual.

    Escape hatch: a test that calls a stop function directly while having
    already isolated its internals (e.g. stop_lock_owners with
    find_install_module_holders + _lock_owner_ps mocked, or a POSIX noop)
    opts out per function with @pytest.mark.allow_real_stop("stop_lock_owners").
    """
    import emrg._stop_all as stop_mod

    _STOP_FUNCS = (
        "stop_daemon", "stop_gui", "stop_tui", "stop_bundled_git",
        "stop_lock_owners",
    )

    allowed = set()
    marker = request.node.get_closest_marker("allow_real_stop")
    if marker is not None:
        allowed = set(marker.args)

    def _no_real_stop(name):
        def _raises(*args, **kwargs):
            raise AssertionError(
                f"test triggered a REAL {name}() — ⛔ red-line violation "
                f"(host 2026-08-18T22:58 / rant 2026-08-25T10:42:47); tests must "
                f"isolate it via monkeypatch.setattr(emrg._stop_all, {name!r}, "
                f"lambda: None)"
            )
        _raises.__name__ = f"_no_real_{name}"
        return _raises

    for name in _STOP_FUNCS:
        if name not in allowed:
            monkeypatch.setattr(stop_mod, name, _no_real_stop(name))


@pytest.fixture(scope="session")
def _stop_log_scratch(tmp_path_factory):
    """One scratch directory for the whole session — the whole suite shares it,
    so this does not create a temp dir per test."""
    return tmp_path_factory.mktemp("stop-logs")


@pytest.fixture(autouse=True)
def _guard_stop_log_is_not_host_state(monkeypatch, _stop_log_scratch):
    """⛔ A suite run must not write into the host's ``~/.emrg/logs`` (issue
    #1337, measured 2026-09-17 on this workspace).

    The stop log is host state. ``tests/test_stop_all.py``'s
    ``test_stop_all_retries_lock_kill`` and
    ``test_stop_all_process_residual_still_aborts`` call ``stop_all()``
    in-process — legitimate, all five killers isolated — and ``stop_all()``
    opens its forensic log on the way through, so each run created a real
    ``stop_all-YYYYMMDD-HHMMSS.log`` in the host's logs directory: **1877**
    were counted, one per run, each carrying the Windows-shaped fixture fake
    (``C:/locked.pyd``, ``daemon (pid 1234)``) on a macOS host.

    Containing it here rather than in each test: the stopper resolves the
    directory through ``EMRG_STOP_LOG_DIR`` (``emrg/_stop_all.py::
    _stop_log_dir``), so one pin covers every route — in-process calls from any
    test file, and a child process that inherits the environment (``python -m
    emrg stop``). Tests that assert the *default* resolution clear the variable
    themselves (``monkeypatch.delenv``), which patches after this fixture and
    overrides it as usual.
    """
    monkeypatch.setenv("EMRG_STOP_LOG_DIR", str(_stop_log_scratch))


# ── a logger's level is process-global state ──────────────────────────────────
#
# Issue #2296. `-n auto --dist loadfile` puts several test *files* in one worker
# process, so a level one file moves is read by whichever file runs there next —
# and which one that is moves run to run. Measured 2026-10-15 on the head of #2297:
# a named logger left at DEBUG turned five tests in three other files red, on the
# `test-windows` leg only (run 38708589495), while the `test` leg passed. Serially
# the same shape reproduces by running the leaking file first, which is exactly why
# the order the suite had before the split hid it.


def _named_logger_levels() -> dict[str, int]:
    """The level of every named logger that exists right now.

    Discovered rather than listed: a hand-written set of names omits the member a
    future leak uses, and no rule inside the list can see the omission.
    ``logging.Logger.manager.loggerDict`` is CPython's own registry, so this reads
    the class itself. The root logger is deliberately out of scope — pytest's own
    logging plugin saves and restores it around every test phase, and two owners of
    one value is how a restore gets clobbered.
    """
    return {
        name: logger.level
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }


def _restore_named_logger_levels(before: dict[str, int]) -> list[str]:
    """Put back what ``before`` recorded; return the names that had actually moved.

    ``setLevel`` rather than an attribute write: it is the only setter that clears
    the logger's ``isEnabledFor`` cache, so one call closes the stale-cache half of
    the defect (#2296) as well as the level half. A logger *created* during the test
    is left where it is — it began at ``NOTSET``, and what it holds afterwards is the
    subject's own doing rather than the test's leak.
    """
    moved: list[str] = []
    for name, level in before.items():
        logger = logging.Logger.manager.loggerDict.get(name)
        if isinstance(logger, logging.Logger) and logger.level != level:
            logger.setLevel(level)
            moved.append(name)
    return moved


@pytest.fixture(autouse=True)
def _fence_the_named_logger_levels():
    """Put every **named** logger's level back after each test (issue #2296).

    A level is process-global state, so a test that writes one is not merely untidy:
    it writes into every later test's environment in that worker, and the parallel
    split is what decides which tests those are. Nothing here judges the product's
    own level handling — a test that sets a level and reads it back still sees
    exactly what the subject did. This only undoes what the *test* moved.
    """
    before = _named_logger_levels()
    try:
        yield
    finally:
        _restore_named_logger_levels(before)


# ── the daemon is EMRG's life core: no suite run may signal it ────────────────
#
# Issue #1337, item 2. `_guard_stop_all_hermeticity` above covers
# `emrg._stop_all`'s five stop functions — the *in-process* route. Two other
# routes reach a live daemon without passing through them, and neither was
# covered by anything:
#
#   * the client-side restart, `emrg.client.daemon_manager.
#     check_and_restart_if_stale()` — it SIGTERMs the pid the pong frame named
#     whenever the source looks newer than the daemon's start time;
#   * a child process — `python -m emrg server stop`, `emrg server restart`,
#     `pkill -f emrg.server`.
#
# The shape this exists for is measured, not hypothetical: on 2026-09-17 a
# full-suite run SIGTERMed the live daemon mid-run (`~/.emrg/emrgd-exit.log`:
# `reason sigterm exit_code 143`). It respawned, the scheduler re-sent the cycle
# task while the tree still held uncommitted work, and the dirty-tree guard
# pinned that cycle to read-only — the cost of one unguarded route.
#
# Both halves refuse *before* anything is signalled or spawned, and that is what
# makes the positive controls in tests/test_hermeticity_guard.py safe to write:
# they call these paths and never cause the event they forbid.

_RED_LINE = "⛔ red-line violation (host 2026-08-18T22:58, issue #1337)"


def _kill_is_a_liveness_probe(sig, platform: str = "") -> bool:
    """Is `os.kill(pid, sig)` on this platform a pure existence check?

    POSIX `kill(pid, 0)` is: it delivers nothing and reports ESRCH / EPERM.
    **Windows has no such call.** `signal.CTRL_C_EVENT` is **0**, and CPython's
    `os_kill_impl` routes `CTRL_C_EVENT` / `CTRL_BREAK_EVENT` to
    `GenerateConsoleCtrlEvent(pid, sig)` before it ever reaches
    `TerminateProcess` — so there `kill(pid, 0)` is a **Ctrl+C to that process
    group**, delivered to every process sharing the console, pytest included.

    This is why the guard below cannot delegate `sig == 0` unconditionally: on
    Windows that single value *is* a signal, and signalling the daemon is the one
    act the red line forbids. `emrg/client/daemon_manager.py`'s restart path
    skips its probe on win32 for the same reason, so refusing it there costs the
    suite nothing.

    The platform is a parameter rather than a `sys.platform` read so the decision
    can be pinned on any runner — a guard whose behaviour on Windows is only
    testable on Windows is a guard whose Windows behaviour is only discovered on
    Windows.
    """
    if not platform:
        import sys

        platform = sys.platform
    return sig == 0 and not platform.startswith("win")


class _NoSignalOs:
    """`os` as `emrg/client/daemon_manager.py` sees it: identical, minus signals.

    Scoped to that module's own namespace rather than patching `os.kill` itself,
    because `daemon_manager` is the only place in the client that signals a
    process and the only process it signals is the daemon. A global patch would
    also intercept `Popen.kill()` on a child a test spawned deliberately — a
    different act, and one the suite needs.

    `kill(pid, 0)` is delegated only where it is genuinely a probe — see
    `_kill_is_a_liveness_probe`: on POSIX it is the liveness check this module
    uses to wait for the old daemon to die (rant 2026-08-18T12:49:09 ②) and
    refusing it would replace a benign check with an error; on Windows the same
    value is `signal.CTRL_C_EVENT`, i.e. a delivered signal, so it is refused
    like any other.

    `is_probe` is injected so a test can drive both decisions on either platform
    without ever delegating to a real `os.kill`.

    `killpg` is refused alongside `kill`. `__getattr__` would otherwise delegate it
    to the real `os` — measured on the revision before this one,
    `guard.killpg(4242, 15)` reached the stand-in `os` — which made "signal the
    daemon's process group" the one signal route out of this wrapper. Nothing in
    the restart path signals a group today, so this is scope rather than a live
    hole; it is here because the act the red line forbids does not get narrower
    when the target is a group, and because the blast radius is *larger*: the
    daemon shares its group with whatever else the host started.

    ``holder`` is the module the shim is installed on. It is named in the refusal
    because two modules carry a kill that reaches the daemon and the message is
    the only thing that says which one fired — `emrg.client.daemon_manager`'s
    restart path and `emrg.__main__`'s own `emrg server stop` fallback. One class
    for both keeps one rule: a second wrapper would be a second place to forget
    something, and the two routes are the same act.
    """

    def __init__(self, real, is_probe=_kill_is_a_liveness_probe,
                 holder="emrg.client.daemon_manager"):
        self._real = real
        self._is_probe = is_probe
        self._holder = holder

    def __getattr__(self, name):
        return getattr(self._real, name)

    def kill(self, pid, sig):
        if self._is_probe(sig):
            return self._real.kill(pid, sig)
        raise AssertionError(
            f"{_RED_LINE}: {self._holder} tried to signal pid {pid} "
            f"with signal {sig!r}. A test must never stop or restart the live "
            f"daemon — it is EMRG's life core. Isolate the restart path you are "
            f"testing instead, as tests/test_daemon_manager.py's restart tests do "
            f"(`@patch('emrg.client.daemon_manager.os.kill')`)."
        )

    def killpg(self, pgid, sig):
        raise AssertionError(
            f"{_RED_LINE}: {self._holder} tried to signal the process "
            f"group {pgid} with signal {sig!r}. A test must never stop or restart "
            f"the live daemon — it is EMRG's life core. Isolate the restart path "
            f"you are testing instead, as tests/test_daemon_manager.py's restart "
            f"tests do (`@patch('emrg.client.daemon_manager.os.kill')`)."
        )


_EMRG_PROGRAMS = ("emrg", "emrgd")
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
_SIGNALLERS = ("pkill", "killall", "kill")
_STOP_VERBS = ("stop", "restart")

#: Punctuation a shell may leave glued to a token's **ends**: `(emrg`, `emrg)`,
#: `'emrg'`, `` `emrg` ``, `$(which` — see `_normalise_token`.
_SHELL_PUNCTUATION = "(){}[]$`'\"<>"

#: Characters a **shell drops wherever they appear** rather than at an edge: a
#: backslash escapes the character after it, and quotes join adjacent pieces into
#: one word. Applied only where a shell re-parses the token — a `sh -c` payload, or
#: an argv handed to `Popen` as a *string* (which `shell=True` sends to a shell) —
#: never to a list argv, which reaches exec/CreateProcess literally. That is the
#: `shell_parsed` argument of `_normalise_token` / `_spawns_a_daemon_stop_or_restart`.
_SHELL_DROPPED = "\\'\""


def _normalise_token(token: str, *, shell_parsed: bool = False) -> str:
    """The token as the *program* would receive it — glued shell punctuation stripped.

    A shell line arrives here already split on whitespace by `Popen`, and shell
    punctuation is not whitespace, so it stays glued to its neighbour:
    `sh -c "(emrg server restart)"` tokenises to `["(emrg", "server",
    "restart)"]` and `sh -c "$(which emrg) server stop"` to `["$(which",
    "emrg)", "server", "stop"]`. Read literally, neither carries an `emrg`
    basename or a bare `stop`/`restart` verb, so the first revision of this guard
    allowed **all** of them (measured, this PR's veto, cycle `cyc20260918-043412`): seven spellings of the
    one act the red line forbids, including the substitution form a test reaches
    for when it wants the installed script's path — and that form reaches the
    *live* daemon.

    None of them needs a shell parser. The punctuation is a fixed set, it is
    stripped from both ends, and what is left is what the program is handed; where
    a spelling is still ambiguous after this, the caller keeps its bias toward
    refusing (`_spawns_a_daemon_stop_or_restart`). Stripping is deliberately blind
    to *purpose*: `$(which emrg)` is not evaluated here, because evaluating it
    would mean running a command to answer a question about an argv.

    Two spellings survived the first pass of that rule and are closed here, both
    measured with a stub `emrg` on `PATH` (the stub ran, with argv
    ``server stop``, in both cases — i.e. they reach the **live** daemon, not a
    lookalike):

    * a **leading backslash** — `sh -c "\\emrg server stop"`: the shell removes
      the escape and runs `emrg`. The old set had no backslash, so the token was
      `"\\emrg"`, whose basename is not `emrg`;
    * **quote concatenation** — `sh -c "'e''mrg' server stop"`: adjacent quoted
      and unquoted pieces are one word to the shell, so the program is `emrg`.
      `str.strip` only reaches the *ends* of a token and left `e''mrg`.

    That is why this is a *removal* rule and not a wider strip: the shell drops
    those characters wherever they are, so `e\\mrg` and `sto\\p` are the program
    `emrg` and the verb `stop` too, and an edge-only rule would close the two
    measured spellings while leaving their siblings open. The set stays small on
    purpose — these are the characters whose shell meaning *is* "delete me"; a
    substitution (`$(…)`, `` `…` ``) is only closed at an edge, and a token that
    expands to something else is the same evasion class as a `-c` string.

    And one row that looks like the third of the family and is **refused**, on
    purpose, at a measured cost: `sh -c "emrg\\ server\\ stop"`. The shell reads
    the escapes as joining three words into one command name, `emrg server stop`,
    which cannot exist — it answers `emrg server stop: command not found`
    (measured), so refusing it is over-broad. It is refused anyway because the
    split here is whitespace-only **by design** (a shell-parsing split is the thing
    this function exists to avoid), so the token stream after it is exactly
    `["emrg", "server", "stop"]` — the act's own spelling — and the two are not
    distinguishable without modelling `\\ ` as a joiner. Accepted rather than
    repaired: no test writes an escaped space before a verb, and the alternative
    (deciding "the verb is only a verb when nothing was escaped before it")
    reopens the hole this rule closes. `tests/test_hermeticity_guard.py` pins the
    row so both halves of that trade are visible.

    **Those two are shell transformations, so they apply only where a shell
    re-parses the token** (`shell_parsed`): inside a `sh -c` payload, or in an
    argv handed over as a *string* (which `shell=True` sends to a shell). A list
    argv is handed to exec/CreateProcess as it stands — nothing drops anything —
    and on Windows the backslash in that token is a **path separator**, so
    dropping it moved the basename off `emrg` and the guard stopped refusing the
    act outright. Measured on the windows-2025 leg of run 35286596898, the first
    CI round of this rule: `test-windows` failed both ways at once — the
    known-cost row `git -C <…>\\emrg log --grep restart` no longer refused, and
    the refusal corpus really spawned its stub (`OSError: [WinError 193] %1 is
    not a valid Win32 application`), because the refusal that keeps those stubs
    from being executed is the very thing that had stopped firing. So the flag is
    the fix, not a caution: a rule about what a *shell* deletes cannot be applied
    to an argv no shell touches, on either platform.
    """
    stripped = token.strip(_SHELL_PUNCTUATION)
    if not shell_parsed:
        return stripped
    for dropped in _SHELL_DROPPED:
        stripped = stripped.replace(dropped, "")
    return stripped


def _token_readings(token: str, *, shell_parsed: bool = False) -> tuple[str, ...]:
    """Every spelling of this token a shell/platform might really hand over.

    `_normalise_token` answers "what does the *shell* make of this token"; that is
    the right answer only where a shell is, and only on a platform whose shell
    does the deleting. The windows-2025 leg of run 35287972569 is the report for
    treating it as universal: a string argv (`shell=True`) naming a Windows path —
    `C:\\ws\\bin\\pkill -f 'python -m emrg'` — is *shell-parsed*, and the drop rule
    then deleted the path separators inside `tokens[0]`, whose basename stopped
    being `pkill`. The signaller check missed, the guard allowed, and the corpus
    spawned its stub (`OSError: [WinError 193]`). `cmd.exe` does not delete a
    backslash; `sh` does. Neither reading is wrong — the mistake was picking one.

    So a token is judged under **every** reading, and the guard refuses if any of
    them is the act (the bias below). A list argv has exactly one reading, because
    nothing drops anything before exec/CreateProcess.
    """
    literal = _normalise_token(token, shell_parsed=False)
    if not shell_parsed:
        return (literal,)
    dropped = _normalise_token(token, shell_parsed=True)
    return (literal,) if dropped == literal else (literal, dropped)


def _basenames(token: str, *, shell_parsed: bool = False) -> tuple[str, ...]:
    """The program names this token could be, under either path flavour.

    `Path(...).name` is the *host's* basename, which is what made the verdict
    depend on which machine evaluated it: `C:\\ws\\bin\\emrg` has the basename
    `emrg` to `ntpath` and the whole string to `posixpath`. The guard's question is
    about the shape of an argv, so both flavours are asked and a match on either
    refuses. On POSIX this widens nothing that a test writes (a backslash in a
    *list* argv token is a filename character there); on Windows it is the flavour
    that was already in force, now visible to a control that runs on any host.
    """
    names: list[str] = []
    for reading in _token_readings(token, shell_parsed=shell_parsed):
        for name in (PurePosixPath(reading).name, PureWindowsPath(reading).name):
            if name not in names:
                names.append(name)
    return tuple(names)


def _emrg_entry_index(tokens, *, shell_parsed: bool = False) -> int:
    """Where in this argv the emrg program itself would be run, or -1.

    The program is not necessarily `tokens[0]`: a wrapper hands it over (`env emrg
    …`, `nohup emrg …`, `timeout 5 emrg …`, `uv run emrg …` — `uv run` is how this
    repo runs its own tools), and an interpreter names it with `-m emrg` /
    `-m emrg.server`. Reading only `tokens[0]` missed every one of those: measured
    on the revision before this one, `uv run emrg server stop`, `env emrg stop`,
    `nohup emrg stop`, `timeout 5 emrg server restart` and `nice -n 5 pkill -f
    emrg.server` all passed a guard whose own docstring claims it refuses "the emrg
    entry points … carrying a `stop`/`restart` verb".

    An interpreter's `-c` string is *not* read here: that would mean parsing Python,
    and a test hiding the act inside a language string is evading the guard rather
    than reaching the daemon by an ordinary route.

    Matching goes through `_normalise_token`, so a program the shell glued to its
    own punctuation (`$(which emrg)`, `(emrg`, `'emrg'`) is the same program here.

    The scan accepts **any** position whose basename is `emrg`/`emrgd`, not only
    command position, and that is a deliberate asymmetry rather than an oversight:
    the wider rule costs a false refusal whenever an `emrg`-named path is used as
    data (`git -C <this repo> log --grep restart` is refused — measured by this
    PR's veto, with this repo's own path), while narrowing it to `tokens[0]` plus
    the wrappers would allow an `emrg` program handed over by anything not on that
    list (`xargs -I{} emrg {} stop`). Of the two, only the second is the incident:
    a false refusal fails a test at its own assertion, naming the red line, and a
    false allowance SIGTERMs the live daemon mid-suite (#1337 item 2, one cycle
    lost to read-only). The verb test that follows is what keeps the common
    data-verb shapes allowed — `git commit -m stop`, `git log --grep emrg` — and
    they are pinned in `tests/test_hermeticity_guard.py`.
    """
    for i, token in enumerate(tokens):
        if any(name in _EMRG_PROGRAMS for name in _basenames(token, shell_parsed=shell_parsed)):
            return i
        if token == "-m" and tokens[i + 1 : i + 2] in (["emrg"], ["emrg.server"]):
            return i + 1
    return -1


#: `env`'s string handover: the flag whose *value* `env` splits into an argv and
#: execs. BSD/macOS `env` takes `-S <string>` (measured on this host: `env -S
#: 'printf RAN'` prints `RAN`, `env -S 'printf %s' MARK` prints `MARK`), GNU
#: coreutils also takes `--split-string`.
_ENV_SPLIT_STRING_FLAGS = ("-S", "--split-string")


def _env_split_string_argvs(tokens) -> list[list[str]]:
    """The argvs an ``env -S <string> …`` hands over, for the guard to classify.

    `env -S "emrg server stop"` execs `emrg` with the argv `["server", "stop"]`:
    the act, spelled as somebody else's argument. Measured, the tokens written
    after the string join the argv `env` execs, so both are read together.

    A **list** argv is where this reader is reachable. A shell line is split on
    whitespace before it arrives, so `sh -c 'env -S "emrg server stop"'` already
    arrives as the act's own token stream (that is the corpus row pinned in
    `tests/test_hermeticity_guard.py`); the argv spelling did not, which left the
    one reading of the act the harness could really spawn.

    The string is split on whitespace and judged with ``shell_parsed=True``,
    which is what `env`'s own splitter does with quotes and escapes (`env -S
    'printf "RAN"'` prints `RAN`, not `"RAN"` — measured) — and that reading can
    only widen, the direction this guard takes. Nesting is bounded rather than
    trusted, for the same reason the product's classifier bounds it: neither is
    allowed to hang on adversarial input.
    """
    out: list[list[str]] = []
    for i, token in enumerate(tokens):
        if "env" not in _basenames(token):
            continue
        for j in range(i + 1, len(tokens)):
            tok = str(tokens[j])
            if tok in _ENV_SPLIT_STRING_FLAGS:
                value, rest = tokens[j + 1 : j + 2], tokens[j + 2 :]
            elif tok.startswith("--split-string="):
                value, rest = [tok.split("=", 1)[1]], tokens[j + 1 :]
            else:
                continue
            if value:
                out.append(str(value[0]).split() + [str(t) for t in rest])
    return out


def _spawns_a_daemon_stop_or_restart(args, *, shell_parsed: bool = False, _depth: int = 0) -> bool:
    """Would this `Popen` argv stop or restart the emrg daemon?

    Keyed on the **act**, not on the mention: the emrg program carrying a
    `stop`/`restart` verb, or a process-signalling command whose text names emrg.
    The verb must come *after* the program, so a verb passed as data (`git commit
    -m stop`) or a name in a pattern (`git log --grep emrg`) stays allowed — the
    suite spawns git, node, pytest and the read-only `emrg` verbs, and a guard that
    refused those would break them and teach the next reader to distrust it.

    Two spellings the first revision read as somebody else's argv, both of them
    this repo's own idiom, and both closed by looking past `tokens[0]`:

    * a **shell** runs the string it was handed, so `sh -c "emrg server stop"` is
      the same act as `emrg server stop` — the line inside is classified;
    * a **wrapper** hands the program over — `env emrg stop`, `nohup emrg stop`,
      `timeout 5 emrg server restart`, `uv run emrg server stop`, `nice -n 5 pkill
      -f emrg.server`.

    The bias is deliberate: a false refusal is loud, immediate and cheap (the test
    fails where it stands, with a message naming the red line), while a false
    allowance is the incident — a SIGTERM to the live daemon, which cost a cycle
    read-only on 2026-09-17 and is unrecoverable mid-run. Where the two spellings
    of the act are distinguishable only by shell parsing this cannot do, the guard
    refuses rather than guesses.

    **Every token match goes through `_normalise_token`** (this PR's veto, cycle
    `cyc20260918-043412`), which closed seven measured spellings that the
    token-literal reading allowed — all of them the same act, and one of them
    (`$(which emrg) server stop`) the form a test reaches for when it wants the
    installed script's path, i.e. a route to the *live* daemon:

    * `sh -c "(emrg server restart)"` — the program glued to a grouping paren;
    * `sh -c "$(which emrg) server stop"` — a command substitution's result;
    * ``sh -c "`emrg server stop`"`` — the older substitution spelling;
    * `sh -c "'emrg' server stop"` — a quoted program name;
    * `sh -c 'env -S "emrg server stop"'` — `env -S` handing over one string;
    * `[..., "emrg", "server", "(stop)"]` — the *verb* glued to punctuation, no
      shell involved at all.

    **`env -S` is read on both sides of that line**, which is the second revision
    of this rule (review of cycle `cyc20260922-032844`): the *string* is what
    `env` splits and execs, so it is the act in a shell line (`sh -c 'env -S
    "emrg server stop"'`, above — the split-on-whitespace path already reaches
    it) and in a list argv (`["env", "-S", "emrg server stop"]`, which this
    reader missed while the product's classifier reads it). What is *not* read is
    the same string in the **write** walk — it is argv-shaped, not shell text:
    measured, `env -S 'printf %s RAN > <marker>'` prints `RAN>` and writes no
    file, so reading it as shell text there would refuse a write that cannot
    happen.

    The rules they all sit on top of are unchanged, and the shapes that must stay
    allowed are pinned beside these in `tests/test_hermeticity_guard.py`: the verb
    must come *after* the program, so `git commit -m stop` and `emrg --help | grep
    stop` remain allowed. One qualification the veto measured, kept rather than
    papered over: the program scan accepts any position whose basename is
    `emrg`/`emrgd`, so an `emrg`-named path used as *data* makes the verb decisive
    — `git -C <this repo> log --grep restart` is refused. That direction is loud
    and cheap and its repair is a narrowing whose own hole (an `emrg` program
    handed over by a wrapper not on any list) is the incident; see
    `_emrg_entry_index`, and `test_an_emrg_named_path_costs_a_false_refusal` for
    the shape pinned as a known cost.

    **Shell semantics are applied where a shell is** (`shell_parsed`): the `sh -c`
    recursion and the string-argv branch, never a list argv. Getting that wrong is
    not a subtlety — it failed the windows-2025 leg of run 35286596898 outright,
    in both directions at once, because a Windows `str(tmp_path / "emrg")` is
    backslash-separated and the drop rule deleted those backslashes: the basename
    stopped being `emrg`, the refusal stopped firing, and the corpus below then
    really spawned its stub. Two of its rows are the report
    (`OSError: [WinError 193] %1 is not a valid Win32 application`, and "the known
    cost narrowed" on the `git -C … log --grep restart` row).
    `test_a_list_argv_is_not_shell_dropped` pins the rule on any host.

    **No single reading is treated as *the* reading** (`_token_readings`,
    `_basenames`): the confirmation that no shell is involved is not the same as
    knowing which shell *is*, so a shell-parsed token is judged both as the shell
    would hand it over and as exec/CreateProcess would receive it, and a token is
    compared under both path flavours. That is the second windows-2025 report
    (run 35287972569): with the drop applied to the only reading, a *string* argv
    naming a Windows path had its separators deleted inside `tokens[0]`, so
    `C:\\ws\\bin\\pkill -f 'python -m emrg'` stopped being a signaller and the stub
    it named was really executed. The guard refuses if *any* reading is the act,
    which is the bias this function already documents — with two readings there is
    no longer a guess to bias against.
    """
    if isinstance(args, bytes):
        args = args.decode("utf-8", "replace")
    if isinstance(args, str):
        tokens = args.split()
        # A string argv goes to a shell (`shell=True`), which drops escapes and
        # joins quotes. A list argv does not — it is passed through literally —
        # so only the string form and the `sh -c` recursion below are shell-parsed.
        shell_parsed = True
    else:
        try:
            tokens = [str(a) for a in args]
        except TypeError:
            return False  # not an argv at all — let Popen raise its own error
    if not tokens:
        return False

    if any(name in _SHELLS for name in _basenames(tokens[0], shell_parsed=shell_parsed)):
        # `sh -c <line>` / `bash -lc <line>`: what runs is the line, so decide on
        # what the line would run — one *simple command* at a time, because a line
        # is a pipeline of them and only one of them may be the act. Splitting on
        # the separators is what keeps `sh -c "emrg --help | grep stop"` allowed
        # (the verb is a pattern there) while `sh -c "emrg server stop && echo ok"`
        # is refused. A newline separates two commands exactly as `;` does, so it
        # is a separator too. The split drops quotes and leaves the punctuation at
        # the segment edges, which is why both the token match below and the verb
        # test go through `_normalise_token` — with `shell_parsed=True`, because a
        # shell is what will run every segment of this line.
        return any(
            _spawns_a_daemon_stop_or_restart(segment.split(), shell_parsed=True)
            for segment in re.split(r"[;&|\n]+", " ".join(tokens[1:]))
        )

    for i, token in enumerate(tokens):
        if (
            any(name in _SIGNALLERS for name in _basenames(token, shell_parsed=shell_parsed))
            and "emrg" in " ".join(tokens[i + 1 :]).lower()
        ):
            return True

    if _depth < 3:
        for borrowed in _env_split_string_argvs(tokens):
            if _spawns_a_daemon_stop_or_restart(
                borrowed, shell_parsed=True, _depth=_depth + 1
            ):
                return True

    entry = _emrg_entry_index(tokens, shell_parsed=shell_parsed)
    if entry < 0:
        return False
    return any(
        reading in _STOP_VERBS
        for token in tokens[entry + 1 :]
        for reading in _token_readings(token, shell_parsed=shell_parsed)
    )


@pytest.fixture
def daemon_spawn_refusal():
    """The argv predicate the guard keys on, for a test that must classify a shape
    without spawning it.

    The shapes worth pinning as *allowed* include the live `emrg` CLI, and a test
    that proves allowance by running it is asserting two things at once: that the
    guard permitted the spawn, and that the CLI behaves on this platform. The
    second is `tests/test_cli_output_encoding.py`'s job, and it already runs this
    CLI here (`--help` under ascii and cp1252). Exposing the predicate lets this
    file pin the first, over more shapes than one invocation could cover.
    """
    return _spawns_a_daemon_stop_or_restart


@pytest.fixture
def token_normaliser():
    """`_normalise_token`, so a token's reading can be pinned without an argv.

    The predicate above answers "would this argv be refused"; the `shell_parsed`
    rule underneath it is about a single token, and the Windows failure that made
    the rule explicit (run 35286596898) is visible at that level on any host —
    `Path(...).name` on Windows is `ntpath.basename`, so a test can evaluate the
    guard's own comparison the way Windows would. Exposed for the same reason the
    predicate is: no spawn, no signal, just the classification.
    """
    return _normalise_token


@pytest.fixture
def daemon_kill_is_a_probe():
    """The guard's "is this call a probe?" decision, for the platform table.

    Exposed for the reason `daemon_spawn_refusal` is: Windows is the platform
    where the decision flips, and a test that could only observe it by running on
    Windows would leave the flip unmeasured on every other runner.
    """
    return _kill_is_a_liveness_probe


@pytest.fixture
def daemon_kill_refusal():
    """The guard's `os` substitute, constructible with a supplied decision.

    A test that wants to see the refusal for a Windows-shaped `kill(pid, 0)`
    cannot do it by calling the installed guard: on POSIX that reaches a real
    `os.kill`, and on Windows the whole point is that it must not reach one.
    Building the guard over a stand-in `os` lets both branches be pinned while
    nothing is signalled on any platform.
    """
    return _NoSignalOs


@pytest.fixture(autouse=True)
def _guard_no_live_daemon_is_signalled(monkeypatch):
    """⛔ No suite run may stop or restart a live daemon, by any route.

    The in-process route is covered by `_guard_stop_all_hermeticity`; this covers
    the other three — the client-side restart's `os.kill`, the `emrg server stop`
    CLI's own SIGTERM fallback, and a child process spawned from a test (issue
    #1337, item 2).

    **Two modules, not one.** `emrg/__main__.py::_stop_daemon` SIGTERMs the pid it
    read from a `ping` frame, and it does *not* go through `emrg._stop_all`'s five
    stop functions — so `_guard_stop_all_hermeticity` above never sees it, and a
    test calling it in-process would signal the daemon the evolution is running
    on. Measured shape, not a hypothesis: both files that describe the stop path
    (`tests/test_cli_failure_reporting.py`, `tests/test_stop_all.py`) say in prose
    that they must never run it, and prose is not a guard. One shim class covers
    both so there is one rule to read and one place to change.

    Tests that really do exercise the restart path keep working: their own
    `@patch('emrg.client.daemon_manager.os.kill')` layers over this fixture and
    replaces the refusal with their mock, which is the visible, deliberate act
    the red line asks for.
    """
    import subprocess

    import emrg.__main__ as cli_mod
    import emrg.client.daemon_manager as daemon_manager

    for module, holder in (
        (daemon_manager, "emrg.client.daemon_manager"),
        (cli_mod, "emrg.__main__"),
    ):
        monkeypatch.setattr(module, "os", _NoSignalOs(module.os, holder=holder))

    real_popen = subprocess.Popen

    class _GuardedPopen(real_popen):
        """`Popen` with the refusal in front of it — and still a *type*.

        A plain function patched over `subprocess.Popen` answers
        `isinstance(x, subprocess.Popen)` with `TypeError: isinstance() arg 2 must
        be a type, a tuple of types, or a union`. The patch is autouse for the whole
        suite, so a plain function would make that question unanswerable everywhere
        — and the error it raises names `isinstance`, not the red line, so the next
        reader debugs the wrong thing. No test asks it today (grepped the tree);
        subclassing removes the class of failure instead of pinning it, since
        `isinstance`, `issubclass` and the inherited `__init__` all stay honest
        while the refusal is identical.
        """

        def __init__(self, args, *rest, **kwargs):
            if _spawns_a_daemon_stop_or_restart(args):
                raise AssertionError(
                    f"{_RED_LINE}: a test tried to spawn {args!r}, which stops or "
                    f"restarts the emrg daemon. A child process can kill the live "
                    f"daemon just as a direct call can; test the CLI's behaviour by "
                    f"calling it in-process with its stop path isolated."
                )
            super().__init__(args, *rest, **kwargs)

    _GuardedPopen.__name__ = "Popen"
    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)


@pytest.fixture(autouse=True)
def _guard_upgrade_hermeticity(monkeypatch, tmp_path):
    """⛔ Red line (host 2026-08-21T10:35:57): tests must NEVER trigger the
    real auto-upgrade chain — real GitHub releases request, real
    ~/.emrg/install/version.txt read/write, real emrg-upgrade session write.

    Empirical evidence: a long-running pytest session (PID 72994, 21h) really
    executed the upgrade tick every 5 minutes — real releases API requests,
    real install/version.txt reads, real emrg-upgrade session writes with the
    downgrade prompt (delay=1440, target=v0.2.57) — continuing across daemon
    restarts and even after `emrg stop` stopped all real processes (writes at
    10:23:12 / 10:28:15 / 10:33:17 after the 10:22:56 stop).

    This autouse fixture blocks every side-effect endpoint of the chain:
      1. httpx.AsyncClient in emrg.server.upgrade → AssertionError on
         instantiation (module-local: only the upgrade module's reference is
         replaced, the global httpx module is untouched). Tests that
         legitimately exercise tick() stub it per-test (e.g. test_upgrade.py's
         fake client) by patching after this fixture.
      2. upgrade.VERSION_FILE → per-test tmp path (the real
         ~/.emrg/install/version.txt must never be read or written).
      3. EmrgServer._get_or_create_session for SESSION_ID ("emrg-upgrade")
         → AssertionError (no real emrg-upgrade session may be created or
         written). Tests that exercise the session runner isolate the factory
         (monkeypatch.setattr(server, "_get_or_create_session", fake)) after
         this fixture, overriding it as usual.
    """
    import emrg.server.daemon as daemon_mod
    import emrg.server.upgrade as up_mod

    # 1. Network — any real GitHub releases request is a loud failure.
    class _BlockedHttpx:
        class AsyncClient:
            def __init__(self, *args, **kwargs):
                raise AssertionError(
                    "test triggered a REAL GitHub releases request through the "
                    "auto-upgrade chain — ⛔ red-line violation (host "
                    "2026-08-21T10:35:57); stub emrg.server.upgrade.httpx."
                    "AsyncClient in your test"
                )

    monkeypatch.setattr(up_mod, "httpx", _BlockedHttpx)

    # 2. Version files — never the real ~/.emrg/install/*.txt. Both are read by
    #    the retention policy below, so both are redirected: a test's verdict
    #    must not depend on which versions this host happens to have installed.
    monkeypatch.setattr(up_mod, "VERSION_FILE", tmp_path / "upgrade-version.txt")
    monkeypatch.setattr(
        up_mod, "PREVIOUS_VERSION_FILE", tmp_path / "upgrade-previous-version.txt"
    )

    # 3. Upgrade session — creating/writing the real emrg-upgrade session is a
    #    loud failure; tests that exercise the runner stub the factory after.
    _orig_get_or_create = daemon_mod.EmrgServer._get_or_create_session

    def _guarded_get_or_create(self, session_id, cwd, **kwargs):
        if session_id == up_mod.SESSION_ID:
            raise AssertionError(
                "test attempted to create the REAL emrg-upgrade session — ⛔ "
                "red-line violation (host 2026-08-21T10:35:57); isolate the "
                "session factory (monkeypatch.setattr(server, "
                "'_get_or_create_session', lambda sid, cwd: <fake>))"
            )
        # `**kwargs` passes straight through: this wrapper's subject is the session
        # *id*, and a call shape it cannot express would break every test that reaches
        # the factory for a reason of its own (`register=False`, #2527).
        return _orig_get_or_create(self, session_id, cwd, **kwargs)

    monkeypatch.setattr(
        daemon_mod.EmrgServer, "_get_or_create_session", _guarded_get_or_create
    )

    # 4. Snapshot retention — the upgrade tick prunes ~/.emrg/upgrade-backup
    #    (issue #1389), and that directory holds the host's only rollback
    #    snapshot: a test that ticked for real would delete it. Redirected at
    #    the module constant, which the prune resolves at call time, so a test
    #    that wants the sweep exercises it against its own tmp directory.
    monkeypatch.setattr(up_mod, "BACKUP_DIR", tmp_path / "upgrade-backup")


@pytest.fixture(autouse=True)
def _refuse_a_real_probe_on_windows(monkeypatch):
    """No test may perform a real ``os.kill(pid, 0)`` on Windows (issue #1351).

    On Windows ``signal.CTRL_C_EVENT`` is 0, so that call is a delivered Ctrl+C to
    the pid's console process group — the runner's own pytest included (measured
    on PR #1350's first CI round, run 35258286311). ``tests/test_stop_all.py``
    guards *its own* file with an AST scan; nothing stopped a test elsewhere from
    leaving ``kill`` at its default.

    The rule is about the act, so the guard is too: ``pid_alive`` resolves
    ``(kill or os.kill)`` at call time, and replacing ``os.kill`` here reaches a
    probe from any module — a test's own call, a helper's, a default argument.
    Inert on POSIX and inert for every signal but 0, so stopping a process stays
    the caller's business. Both states of the Windows decision are pinned on any
    runner in tests/test_signal_probe_guard.py.
    """
    import os
    import sys

    from tests.signal_probe_guard import RefusingProbe

    monkeypatch.setattr(os, "kill", RefusingProbe(os.kill, platform=sys.platform))


@pytest.fixture(autouse=True)
def _empty_default_manifest(monkeypatch):
    """Keep the host's ``~`` out of every sandbox reading (issue #2492).

    ``emrg/sandbox/grants.py::DEFAULT_MANIFEST`` is a **real** deployment
    manifest: it names the directories ``lark-cli`` renews its token in, and on
    this host ``~/.lark-cli`` exists, so ``default_grants()`` returns it and every
    ``workspace-write`` derivation grants it. A test asserting an exact profile
    would then be measuring the host's home rather than the code — the same
    defect ``_redirect_the_config_path`` prevents for ``config.toml``, one layer
    over: the host's state is not a test input.

    Pinned to **empty** rather than to a fixed table, because a fixed table is a
    second manifest that can drift from the real one. A test whose subject is the
    manifest patches :data:`~emrg.sandbox.grants.DEFAULT_MANIFEST` itself, so
    "a default applies without a command" is proved against a table the test
    wrote, and the test that measures the real table reads it directly, past this
    fixture — so "the real table is well formed" is proved on the real one.
    """
    from emrg.sandbox import grants

    monkeypatch.setattr(grants, "DEFAULT_MANIFEST", {})


@pytest.fixture
def pin_default_manifest(monkeypatch):
    """Give the default manifest a table the **test** wrote (issue #2492).

    The autouse fixture above pins the manifest empty, so no ordinary test reads
    the host's home. A test whose subject *is* the manifest needs a table, and
    the safe table is one it wrote: pinning to the real deployment rows instead
    would make "a default applies without a command" a claim about whether this
    machine runs ``lark-cli``.

    Every platform family gets the same rows, so the fixture answers the same on
    all three CI legs rather than encoding the leg it was written on.

    :returns: a callable taking the targets to grant as directories, which
        returns the rows it installed.
    """
    from emrg.sandbox.grants import GRANT_DIRECTORY
    from emrg.sandbox import grants

    def _pin(*targets: str, kind: str = GRANT_DIRECTORY) -> tuple:
        rows = tuple((kind, str(target)) for target in targets)
        monkeypatch.setattr(
            grants, "DEFAULT_MANIFEST",
            {family: rows for family in ("darwin", "linux", "win32", "other")},
        )
        return rows

    return _pin


@pytest.fixture(autouse=True)
def _the_key_file_is_never_the_hosts(monkeypatch, tmp_path):
    """No test reads the host's real key file, so no test can reach the service.

    The daemon's reload tick asks `remote_config.read_auth()` which copy of the
    configuration is authoritative (issue #3277). On a host that has logged in the real
    `~/.emrg/global/auth.json` exists, so an unguarded suite would read host state and —
    on the service's own tick — post a request to the real service. That is the shape of
    the upgrade-chain accident and it is silent for the same reason: the test that trips
    it is not the test that owns the path, and the result no assertion depends on stays
    invisible until a later edit makes one depend on it.

    Autouse and suite-wide because any test may construct `EmrgServer`, and a test whose
    subject *is* the source decision replaces the server's `_config_service_auth` seam
    rather than writing here.
    """
    from emrg.server import remote_config

    monkeypatch.setattr(remote_config, "auth_file", lambda: tmp_path / "no-auth.json")
