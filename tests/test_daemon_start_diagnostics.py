"""What a failed daemon start reports (issue #1276).

⚠️ Nothing in this file starts, stops or restarts a daemon. MANIFESTO 第四条附则二
forbids any test that terminates or restarts the server, so the pieces these tests
cover are the PURE ones: the log-delta reader, the diagnostic text, and the startup
wait loop driven by a stub child and a stub probe. No process is spawned, no port
is probed, and `start_daemon()` is never called — it calls `cleanup_server()`.

The two host-visible defects: a start failure printed the *previous* run's normal
SIGTERM shutdown as the crash that explained it, and a child that died in 50 ms
cost the whole 4.5 s window while reporting no exit code.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from emrg.client import daemon_manager as dm  # noqa: E402
from emrg.server import daemon as srv  # noqa: E402
from tests.bounded_read import DEADLINE_SECONDS, within  # noqa: E402


# ── the log delta, not the file ─────────────────────────────────────────────


def test_the_tail_is_empty_when_this_attempt_appended_nothing(tmp_path):
    """The defect: history presented as this attempt's cause."""
    log = tmp_path / "emrgd.log"
    log.write_text("old run: SystemExit: SIGTERM (15) received\n", encoding="utf-8")
    mark = dm._log_mark(log)
    assert dm._read_log_tail(log, lines=15, since=mark) == ""
    # and the same reader still answers when there IS something new
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt: config.toml is not valid TOML\n")
    got = dm._read_log_tail(log, lines=15, since=mark)
    assert "this attempt" in got and "old run" not in got


def test_the_delta_reader_counts_lines_within_the_delta(tmp_path):
    log = tmp_path / "emrgd.log"
    log.write_text("old\n", encoding="utf-8")
    mark = dm._log_mark(log)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("\n".join(f"new{i}" for i in range(20)) + "\n")
    got = dm._read_log_tail(log, lines=3, since=mark).splitlines()
    assert got == ["new17", "new18", "new19"]


def test_a_missing_or_unreadable_log_is_not_an_exception(tmp_path):
    assert dm._read_log_tail(tmp_path / "nope.log", since=(0, None)) == ""
    assert dm._log_mark(tmp_path / "nope.log") == (0, None)


def _handler(path, cap):
    """The handler emrgd itself installs (`emrg/server/__main__.py`)."""
    from logging.handlers import RotatingFileHandler

    handler = RotatingFileHandler(path, maxBytes=cap, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def _emit(handler, message: str) -> None:
    handler.emit(logging.LogRecord("emrg", logging.ERROR, __file__, 0, message, None, None))


@pytest.mark.parametrize("pre_spawn_bytes,new_record_bytes", [(1017, 120), (135, 1200)])
def test_a_rotated_log_is_read_from_the_start_not_from_a_stale_offset(
    tmp_path, pre_spawn_bytes, new_record_bytes
):
    """The log is *replaced* by its handler, so a bare offset indexes another file.

    Measured on this handler's own rollover, in both size regimes that produce a
    wrong answer, because the identity is the discriminator and the size is not
    (the inode changes in both):

    * large pre-spawn log (1017 + 120 over a 1024 cap): the mark lands **past** the
      new file's end, the read answers `""`, and the host is told "this start
      attempt wrote nothing" while the new file holds this attempt's error text —
      R124's swallowing, reintroduced by the diagnostic that exists to close it;
    * small pre-spawn log (135 + 1200): the mark lands **inside** a line of the new
      file, and a fragment is reported as this attempt's output.
    """
    cap = 1024
    log = tmp_path / "emrgd.log"
    log.write_text("previous " * (pre_spawn_bytes // 9), encoding="utf-8")
    mark = dm._log_mark(log)

    _emit(_handler(log, cap), "THIS-ATTEMPT " + "y" * new_record_bytes)

    assert (tmp_path / "emrgd.log.1").exists(), "the handler must really have rotated"
    assert log.stat().st_ino != mark[1], "a rotation replaces the file, which is the point"
    # both size regimes, asserted rather than assumed, so this cannot stop testing one
    if new_record_bytes > mark[0]:
        assert log.stat().st_size > mark[0], "regime: the mark is inside the new file"
    else:
        assert log.stat().st_size < mark[0], "regime: the mark is past the new file's end"

    got = dm._read_log_tail(log, lines=15, since=mark)
    assert "THIS-ATTEMPT" in got, "this attempt's own first bytes must survive the rotation"
    assert "previous" not in got, "the file the mark named is gone; none of its text is new"


def test_a_log_truncated_in_place_is_read_from_the_start(tmp_path):
    """The one case the inode cannot see: same file, fewer bytes than the mark.

    Not a rotation (a `RotatingFileHandler` replaces the file), so this is the
    half the size comparison owns — the identity comparison cannot catch it.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous run: SystemExit: SIGTERM (15) received\n", encoding="utf-8")
    mark = dm._log_mark(log)
    log.write_text("this attempt: config.toml is not valid TOML\n", encoding="utf-8")
    assert log.stat().st_ino == mark[1], "truncated in place: still the file the mark named"
    assert log.stat().st_size < mark[0], "the mark is past the end of what is there now"

    got = dm._read_log_tail(log, lines=15, since=mark)
    assert "this attempt" in got and "SIGTERM" not in got


def test_a_bare_offset_is_not_a_mark(tmp_path):
    """The shape that caused the defect cannot be written any more.

    An offset alone cannot identify a file the handler replaces, so it is not
    accepted as a mark at all: the failure is a loud `TypeError` at the call, not
    a silent mis-read of a different file — which is how this defect survived a
    suite that had a whole-file and a delta reader.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    with pytest.raises(TypeError):
        dm._read_log_tail(log, lines=15, since=log.stat().st_size)


def test_the_mark_is_taken_before_the_child_can_write(tmp_path):
    """A size taken after the spawn would already include this attempt's output.

    The expected size is read back from the **file**, never from ``len(text)``:
    a text-mode write turns ``\\n`` into ``\\r\\n`` on Windows, so a byte count
    derived from the string is a POSIX assumption. Measured the hard way — the
    Windows leg of CI rejected exactly that assertion.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous run\n", encoding="utf-8")
    mark = dm._log_mark(log)
    assert mark[0] == log.stat().st_size > 0 and mark[1] == log.stat().st_ino
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt\n")
    assert dm._log_mark(log)[0] > mark[0], "the mark must be a point in the file, not a constant"
    assert dm._read_log_tail(log, since=mark).strip() == "this attempt"


def test_a_silent_child_is_reported_as_silent_not_as_an_older_run(tmp_path):
    log = tmp_path / "emrgd.log"
    log.write_text("previous run: SystemExit: SIGTERM (15) received\n", encoding="utf-8")
    mark = dm._log_mark(log)

    class Dead:
        returncode = 7

    detail = dm._startup_failure_detail(log, mark, Dead())
    assert "wrote nothing" in detail
    assert "exit=7" in detail
    assert "SIGTERM" not in detail, "an older run's shutdown must not be shown as the cause"
    assert "previous run" in detail, "it is still named as old, so it cannot be mistaken"


def test_a_child_that_wrote_something_reports_those_lines(tmp_path):
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    mark = dm._log_mark(log)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt: Traceback ...\nRuntimeError: bad config\n")

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(log, mark, Dead())
    assert "本次启动新增" in detail
    assert "RuntimeError: bad config" in detail


# ── the startup wait: fail fast, and say what is known ──────────────────────


class StubProc:
    """A child stand-in: no process, just the two facts the loop reads."""

    def __init__(self, returncode=None):
        self.returncode = returncode


def test_a_dead_child_fails_fast_instead_of_burning_the_window(tmp_path):
    """issue #1276 item 3: the loop never asked whether the child was alive."""
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    ticks: list[float] = []

    async def fake_sleep(seconds):
        ticks.append(seconds)

    real_sleep = asyncio.sleep
    asyncio.sleep = fake_sleep
    try:
        with pytest.raises(RuntimeError) as err:
            asyncio.run(dm._await_daemon_ready(
                StubProc(returncode=143), log, dm._log_mark(log),
                probe=lambda: False, attempts=15, delay=0.3))
    finally:
        asyncio.sleep = real_sleep
    assert len(ticks) == 1, "one tick, not fifteen"
    assert "exited during startup" in str(err.value)
    assert "exit=143" in str(err.value)


def test_a_live_child_that_never_comes_up_reports_the_window(tmp_path):
    log = tmp_path / "emrgd.log"

    async def fake_sleep(seconds):
        return None

    real_sleep = asyncio.sleep
    asyncio.sleep = fake_sleep
    try:
        with pytest.raises(RuntimeError) as err:
            asyncio.run(dm._await_daemon_ready(
                StubProc(returncode=None), log, (0, None),
                probe=lambda: False, attempts=4, delay=0.25))
    finally:
        asyncio.sleep = real_sleep
    assert "failed to start within 1.0s" in str(err.value)
    assert "still running" in str(err.value), "a live child is a different fact"


def test_a_child_that_comes_up_returns_quietly(tmp_path):
    async def fake_sleep(seconds):
        return None

    real_sleep = asyncio.sleep
    asyncio.sleep = fake_sleep
    try:
        asyncio.run(dm._await_daemon_ready(
            StubProc(returncode=None), tmp_path / "emrgd.log", (0, None),
            probe=lambda: True, attempts=4, delay=0.01))
    finally:
        asyncio.sleep = real_sleep


# ── the start window is the host's to set (issue #1276 item 5) ───────────────


def test_the_window_defaults_to_the_pair_the_signature_used_to_hold(monkeypatch):
    """No variable set → the window is unchanged, so this is not a behaviour change.

    15 x 0.3 s is what the loop waited before it was configurable, and a host who
    never sets anything must keep waiting exactly that.
    """
    monkeypatch.delenv(dm._START_WINDOW_ENV, raising=False)
    assert dm._start_window_seconds() == 4.5
    assert dm._start_window_attempts() == 15


def test_the_window_is_what_the_host_asked_for(tmp_path, monkeypatch):
    """`EMRG_START_TIMEOUT` reaches the loop, and the failure reports it.

    Driven end to end through `_await_daemon_ready` rather than asserted on the
    resolver alone: a value that is read but never used is the defect this whole
    issue is about, so the test has to see the wait change, not the variable.
    """
    log = tmp_path / "emrgd.log"
    ticks: list[float] = []

    async def fake_sleep(seconds):
        ticks.append(seconds)

    monkeypatch.setenv(dm._START_WINDOW_ENV, "1.2")
    real_sleep = asyncio.sleep
    asyncio.sleep = fake_sleep
    try:
        with pytest.raises(RuntimeError) as err:
            asyncio.run(dm._await_daemon_ready(
                StubProc(returncode=None), log, dm._log_mark(log),
                probe=lambda: False))
    finally:
        asyncio.sleep = real_sleep

    assert "failed to start within 1.2s" in str(err.value)
    # 1.2 s at the 0.3 s poll — four polls, not the default fifteen.
    assert len(ticks) == 4


@pytest.mark.parametrize("raw", ["soon", "-5", "0", "nan", "inf"])
def test_a_window_that_is_not_a_duration_falls_back_instead_of_failing(raw, monkeypatch):
    """A typo in a tuning variable must not be able to fail a start.

    The same rule `_truncate_start_stderr` follows: a diagnostic never gets to be
    the reason a start dies. `-5`, `0` and `nan` are the interesting ones — each
    parses as a float and would otherwise produce a loop that never waits, so
    "float-shaped" is not the same test as "a duration".
    """
    monkeypatch.setenv(dm._START_WINDOW_ENV, raw)
    assert dm._start_window_seconds() == 4.5
    assert dm._start_window_attempts() == 15


def test_a_whitespace_only_window_is_unset_not_a_parse_error(monkeypatch):
    """`EMRG_START_TIMEOUT=""` is how a shell says unset; it must not warn."""
    monkeypatch.setenv(dm._START_WINDOW_ENV, "   ")
    assert dm._start_window_seconds() == 4.5


def test_a_window_too_short_for_one_poll_still_polls_once(monkeypatch):
    """A floor of one poll: a zero-iteration loop would report a start it never waited for."""
    monkeypatch.setenv(dm._START_WINDOW_ENV, "0.01")
    assert dm._start_window_attempts() == 1


# ── the shape, against the one list both entry points read ──────────────────

SHAPE_FIXTURE = Path(__file__).resolve().parent / "data" / "start_window_shapes.json"


class _Warnings(logging.Handler):
    """What the resolver logged. Attached to its logger rather than read through
    `caplog`: this asserts on what the module said, not on what the root logger
    happened to keep, so a conftest that reconfigures logging cannot quiet it."""

    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def test_every_shape_in_the_shared_list_means_what_it_says(monkeypatch):
    """The client half of `tests/data/start_window_shapes.json`.

    The same file is read by the GUI's suite (`emrg/gui/test/daemon_client.test.js`), so a
    value the two resolvers disagree about cannot pass on one side only. That is the claim
    #1404 makes — "the GUI honours the start window the TUI honours" — and it was untested
    before this list existed: measured on #1404's head, `float()` and `Number()` disagreed on
    7 of these values, and `EMRG_START_TIMEOUT=0x10` gave the GUI a 16 s window while the
    client fell back to 4.5 s. The fixture is the authority here, not this docstring.

    The malformed half is the load-bearing one (`1_000` is a thousand seconds to `float()`,
    `４` is four), so its size is asserted too: a list that quietly lost it would still pass.
    """
    import json

    cases = json.loads(SHAPE_FIXTURE.read_text(encoding="utf-8"))["values"]
    malformed = [c for c in cases if c["kind"] == "malformed"]
    assert len(cases) >= 25, f"the shared list shrank: {len(cases)} values"
    assert len(malformed) >= 10, f"the malformed half shrank: {len(malformed)} values"

    warnings = _Warnings()
    dm.logger.addHandler(warnings)
    try:
        for case in cases:
            raw, kind = case["value"], case["kind"]
            warnings.messages.clear()
            monkeypatch.setenv(dm._START_WINDOW_ENV, raw)
            seconds = dm._start_window_seconds()
            warned = any(dm._START_WINDOW_ENV in m for m in warnings.messages)

            if kind == "duration":
                assert seconds == pytest.approx(case["seconds"]), raw
                assert not warned, f"{raw!r} is a duration and must not warn"
                assert dm._start_window_attempts() >= 1, raw
            elif kind == "malformed":
                assert seconds == dm._START_WINDOW_DEFAULT_SECONDS, f"{raw!r} must fall back"
                assert warned, f"{raw!r} must warn — a silent fallback hides the typo"
            else:  # "unset"
                assert seconds == dm._START_WINDOW_DEFAULT_SECONDS, raw
                assert not warned, f"{raw!r} is how a shell says unset; it must not warn"
    finally:
        dm.logger.removeHandler(warnings)


# ── a stop is not a crash ───────────────────────────────────────────────────


def test_sigterm_is_logged_as_a_stop_without_a_traceback():
    level, message, exc_info = srv._serve_exit_log_record("sigterm", SystemExit("SIGTERM (15) received"))
    assert level == logging.INFO
    assert "stopped" in message and "not a crash" in message
    assert exc_info is False, "a signal handler's frames name no cause"


def test_a_real_crash_keeps_the_word_and_the_traceback():
    level, message, exc_info = srv._serve_exit_log_record("crash", RuntimeError("boom"))
    assert level == logging.CRITICAL
    assert "crashed" in message and "RuntimeError: boom" in message
    assert exc_info is True


def test_the_classification_in_run_server_is_the_one_used():
    """The defect was a computed `reason` that the log line ignored: assert the
    caller routes through the helper rather than re-deciding the wording.

    Line endings are normalised first: on a CRLF checkout the `not in` half would
    otherwise be satisfied by the newline alone and stop guarding anything, which
    is the silent-pass failure mode rather than a red one.
    """
    src = Path(srv.__file__).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "level, message, with_traceback = _serve_exit_log_record(reason, exc)" in src
    assert 'logger.critical(\n            "daemon crashed' not in src


# ── the child's own stderr: the channel a start that dies before logging has ─


def test_the_captured_stderr_is_truncated_so_it_is_only_this_attempt(tmp_path):
    """The same rule as the log mark, one level down: history is not this attempt.

    ``emrgd-start.err`` is truncated at spawn, so everything a failure report can
    quote from it was written by *this* attempt. Appending instead would put an
    earlier run's traceback back in front of the host — the defect the log-delta
    reader exists for (issue #1276), reintroduced through the new file.
    """
    err = tmp_path / "emrgd-start.err"
    err.write_bytes(b"previous attempt: ImportError: no such patch\n")
    handle = dm._truncate_start_stderr(err)
    assert handle is not None
    try:
        assert err.read_bytes() == b"", "the earlier attempt's bytes must be gone"
        handle.write(b"this attempt: ImportError: real cause\n")
    finally:
        handle.close()
    assert dm._read_start_stderr(err).strip() == "this attempt: ImportError: real cause"


def test_the_child_itself_writes_into_the_captured_stderr(tmp_path):
    """The plumbing, driven by a **stand-in** child: nothing here is the daemon.

    MANIFESTO 第四条附则二 forbids any test that stops or restarts `emrgd`, and
    this one can only ever spawn `python -c "exit(3)"` — a process that is not the
    server, does not read a port file and cannot terminate a daemon. What it
    proves is the mechanism the real spawn now relies on: a handle from
    `_truncate_start_stderr` passed as a child's stderr really does land in that
    file, which is the only channel a child that dies before installing its
    logging handler leaves behind.
    """
    import subprocess

    err = tmp_path / "emrgd-start.err"
    handle = dm._truncate_start_stderr(err)
    assert handle is not None
    try:
        proc = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.stderr.write('Traceback ...\\nImportError: boom\\n'); sys.exit(3)"],
            stderr=handle,
        )
    finally:
        handle.close()
    assert proc.returncode == 3
    got = dm._read_start_stderr(err)
    assert "Traceback ..." in got and "ImportError: boom" in got


def test_a_child_that_died_before_logging_has_its_own_stderr_reported(tmp_path):
    """issue #1276's second symptom: the report was *nothing at all*.

    A child that fails at import stage writes only to stderr, so before this
    section existed the host was shown an empty emrgd.log and told nothing — the
    first-run symptom was a mislabelled cause, the second was no cause at all.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous run: SystemExit: SIGTERM (15) received\n", encoding="utf-8")
    mark = dm._log_mark(log)
    err = tmp_path / "emrgd-start.err"
    err.write_bytes(b"Traceback (most recent call last):\nImportError: boom\n")

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(log, mark, Dead(), err)
    assert "ImportError: boom" in detail, "the child's own cause is the one fact this adds"
    assert "SIGTERM" not in detail, "the older run's shutdown still must not be shown"
    assert "wrote nothing to emrgd.log" in detail, "the log half is still reported"


def test_the_child_stderr_is_reported_before_the_log_tail(tmp_path):
    """Both channels can be non-empty, and the order is the argument.

    The child's own stderr is what it said *while dying*; the log tail is what its
    logging was already able to record. The more direct fact comes first, so a
    reader who stops after the first section has read the cause.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    mark = dm._log_mark(log)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt: config.toml is not valid TOML\n")
    err = tmp_path / "emrgd-start.err"
    err.write_bytes(b"child: ImportError: no module named 'x'\n")

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(log, mark, Dead(), err)
    assert "ImportError" in detail and "config.toml" in detail
    assert detail.index("ImportError") < detail.index("config.toml"), (
        "the child's own last words come first"
    )


def test_an_uncaptured_child_is_named_uncaptured_not_silent(tmp_path):
    """A channel nobody read is not a silent channel.

    Silence is a *measurement*, so it needs a channel to have been read. The
    reader is given no path here — the parameter's default, and what the spawn
    hands over when it could not open the file, so the child's stderr went to
    DEVNULL — and the earlier shape answered "the child wrote nothing to its own
    stderr" anyway: a claim about a channel the report never opened. The log half
    is still named as silent, because that channel *was* read.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")

    class Dead:
        returncode = 9

    detail = dm._startup_failure_detail(log, dm._log_mark(log), Dead())
    assert "wrote nothing to emrgd.log" in detail
    assert "was not captured" in detail, "the channel that was not read is named as such"
    assert "wrote nothing to its own stderr" not in detail, (
        "nothing was read from that channel, so its silence cannot be claimed"
    )
    assert "exit=9" in detail


def test_an_uncaptured_channel_is_named_when_a_log_tail_is_reported(tmp_path):
    """The same fact, in the branch that prints the tail: an absent section is read.

    With a log tail to show, the report has no sentence left to say "the child
    wrote nothing to its own stderr" — so the *absence* of that section is what a
    host would read as silence. The unread channel is named in the tail branch
    instead, which is why the note is not dead code.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    mark = dm._log_mark(log)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt: RuntimeError: bad config\n")

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(log, mark, Dead(), None)
    assert "RuntimeError: bad config" in detail, "the tail is still what this attempt wrote"
    assert "未捕获" in detail, "the unread channel is named next to the tail"
    assert "wrote nothing to its own stderr" not in detail


def test_the_unreadable_channel_names_the_file_it_could_not_read(tmp_path):
    """The third state's own line, which had no test behind it.

    ``elif child_err is None:`` is the only place in `_startup_failure_detail` that
    prints the failing *path*, and deleting that branch alone left this file
    **green** — measured on head `29722b94` by the reviewing cycle, reproduced here:
    the cells that reach this state are asserted through the English summary, which
    is built from ``stderr_path is None`` and the reader's value rather than from
    ``child_section``, so the branch could go without a symptom. It is not
    decoration: with a tail to show, the section *is* the whole report of that
    channel, and the file's name is the actionable half.

    The path is a **directory** on purpose — a path that exists and still cannot be
    read, which is the state the reader answers ``None`` for and the one the
    absent-file case above does not distinguish from a spelling.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    mark = dm._log_mark(log)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("this attempt: RuntimeError: bad config\n")
    unreadable = tmp_path / "emrgd-start.err"
    unreadable.mkdir()

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(log, mark, Dead(), unreadable)
    assert str(unreadable) in detail, "the file that could not be read is named"
    assert "读取失败" in detail, "and the state is named, not borrowed from silence"
    assert "RuntimeError: bad config" in detail, "the tail is still shown beside it"
    assert "wrote nothing to its own stderr" not in detail


def test_a_captured_child_that_wrote_nothing_is_still_named_silent(tmp_path):
    """The other half of the same distinction: the claim survives where it is true.

    The file exists, this attempt truncated it, and it came back empty — that is a
    measurement of the channel, and the report makes the claim it supports.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    err = tmp_path / "emrgd-start.err"
    handle = dm._truncate_start_stderr(err)
    assert handle is not None
    handle.close()

    class Dead:
        returncode = 9

    detail = dm._startup_failure_detail(log, dm._log_mark(log), Dead(), err)
    assert "wrote nothing to its own stderr" in detail
    assert "未捕获" not in detail
    assert "exit=9" in detail


def test_a_channel_that_cannot_be_read_is_not_called_silent(tmp_path):
    """The third state: the file was named, and reading it failed — that is not silence.

    The distinction the previous shape drew had two states, not three: a path whose
    read came back ``""`` was reported as "the child wrote nothing", and a reader
    that could not open the file at all produced the *same* ``""`` — so the sentence
    this section exists to stop making was printed about a channel nothing had been
    read from. Measured on that head: a named-but-absent file and a read-and-empty
    file answered **byte-identically**.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")

    class Dead:
        returncode = 9

    absent = tmp_path / "emrgd-start.err"  # never created, so the read fails
    detail = dm._startup_failure_detail(log, dm._log_mark(log), Dead(), absent)
    assert "wrote nothing to its own stderr" not in detail, (
        "nothing was read from that channel, so its silence cannot be claimed"
    )
    assert "could not be read" in detail
    assert str(absent) in detail, (
        "the path is the actionable half of this state, and both clients have to carry it: "
        "the GUI prefixes its child section in *both* of its returns, and this one - the "
        "return with no tail to show - kept only the sentence"
    )
    assert "exit=9" in detail

    # The third state must not be bought by giving up the second: the same path,
    # now opened and left empty, has really been read, and there the claim stands.
    handle = dm._truncate_start_stderr(absent)
    assert handle is not None
    handle.close()
    detail = dm._startup_failure_detail(log, dm._log_mark(log), Dead(), absent)
    assert "wrote nothing to its own stderr" in detail
    assert "could not be read" not in detail


def test_the_stderr_reader_answers_three_ways(tmp_path):
    """Where the collapse happened: the reader's own three answers.

    ``except OSError: return ""`` made a failed read indistinguishable from an empty
    file, so the caller could not keep the facts apart even in principle. Three
    answers, and each one is a fact about a different thing.
    """
    assert dm._read_start_stderr(None) is None, "no path is not a path that read empty"

    missing = tmp_path / "never-written.err"
    assert dm._read_start_stderr(missing) is None, "a failed read is reported as one"

    empty = tmp_path / "empty.err"
    empty.write_bytes(b"")
    assert dm._read_start_stderr(empty) == "", "read and empty is a measurement"

    spoken = tmp_path / "spoken.err"
    spoken.write_text("ImportError: boom\n", encoding="utf-8")
    assert dm._read_start_stderr(spoken) == "ImportError: boom"


def test_the_uncaptured_channel_cannot_quote_an_earlier_attempt(tmp_path):
    """Both faces of one bug, at the call site's own reduction.

    ``emrgd-start.err`` readable but not writable (mode 444, or one left behind by
    an earlier ``sudo emrg …``) is the shape where the spawn falls back to DEVNULL
    while the *reader* would still succeed: the report quoted an older attempt's
    bytes as this failure's cause, and the sentence that replaced the quote then
    published the silence claim about the channel it had never opened. What the
    call site hands over is ``stderr_path if stderr_handle is not None else None``,
    and that reduction is applied here to a file that really is unwritable.
    """
    log = tmp_path / "emrgd.log"
    log.write_text("previous\n", encoding="utf-8")
    err = tmp_path / "emrgd-start.err"
    err.write_bytes(b"ImportError: STALE-FROM-AN-EARLIER-ATTEMPT\n")
    err.chmod(0o444)
    try:
        handle = dm._truncate_start_stderr(err)
    finally:
        err.chmod(0o644)
    if handle is not None:
        handle.close()
        pytest.skip("this filesystem lets the owner write a 444 file — unmeasurable here")

    class Dead:
        returncode = 1

    detail = dm._startup_failure_detail(
        log, dm._log_mark(log), Dead(), err if handle is not None else None
    )
    assert "STALE-FROM-AN-EARLIER-ATTEMPT" not in detail, (
        "an earlier attempt's bytes are not this attempt's cause"
    )
    assert "wrote nothing to its own stderr" not in detail, (
        "the child's stderr went to DEVNULL: its silence is unknown, not measured"
    )
    assert "was not captured" in detail


def test_the_stderr_line_cap_keeps_the_end_of_a_traceback(tmp_path):
    """A traceback's cause is its *end*, and 15 lines is not enough for that.

    The log tail's cap is 15 because a log line is self-contained; a traceback is
    not — its useful half is the exception line at the bottom. Measured here with
    a body longer than either cap.
    """
    err = tmp_path / "emrgd-start.err"
    err.write_bytes(
        ("Traceback (most recent call last):\n"
         + "".join(f'  File "f{i}.py", line {i}, in <module>\n' for i in range(60))
         + "ImportError: the cause\n").encode()
    )
    got = dm._read_start_stderr(err)
    assert "ImportError: the cause" in got, "the last line is the one that names the cause"
    assert len(got.splitlines()) == 40, "the cap is 40 lines, and it is applied"
    # These two used to assert `== ""`, which is the conflation this test's sibling
    # fixed: a failed read and an empty file were the same answer, so the report could
    # not keep them apart and claimed silence for a channel it never read. `None` is
    # the third answer now, and it is still not an exception.
    assert dm._read_start_stderr(tmp_path / "nope.err") is None, "unreadable is not an exception"
    assert dm._read_start_stderr(None) is None, "no path is not an exception either"


def test_start_daemon_captures_the_child_stderr_instead_of_discarding_it():
    """The wiring itself, asserted on the source: the diagnostic above is dead code
    unless the spawn passes the handle through.

    A text assertion rather than a call, because calling `start_daemon()` spawns —
    and, worse, calls `cleanup_server()` first, which is a stop path. Line endings
    are normalised so a CRLF checkout cannot satisfy the assertion with a newline.

    Four fragments, each a different way for the channel to go dead: the handle is
    opened from the path the diagnostic reads, the child's stderr is that handle,
    and what the report is handed is that handle's *outcome* — `… if … is not None
    else None`, the reduction that keeps an uncaptured channel from being quoted
    and from being called silent. Dosing the open line leaves the other three
    present with the feature dead: measured on the mutant, 1 failed (the reviewer
    of this head found the same gap).
    """
    src = Path(dm.__file__).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "stderr=stderr_handle if stderr_handle is not None else subprocess.DEVNULL" in src
    assert "stderr_path = _start_stderr_path()" in src
    assert "stderr_handle = _truncate_start_stderr(stderr_path)" in src
    assert "stderr_path=stderr_path if stderr_handle is not None else None" in src


# ── a startup failure before the event loop reaches the channel the report reads ──


def test_an_unconfigured_startup_reaches_emrgd_log(monkeypatch, caplog):
    """A start with no configuration is a *warned* start — not a silent one, and not a crash.

    Design 2026-12-12 §06 puts the configuration on the service and makes all three ways of
    having none (no login, no profile chosen, service unreachable) states this daemon serves
    in: the login travels through this same process, so exiting here would leave the host with
    no way to configure anything.

    The 2026-09-27 defect is what this holds shut from the other side: a startup decision that
    reaches no channel at all. The warning record below *is* the channel the client's failure
    report reads, so the host is told "not configured" instead of "the child was silent".

    Nothing here starts, stops or restarts a daemon: `run_server` is a stub returning an exit,
    and the three file-touching migrations are stubbed so no host file moves.
    """
    from emrg.server import __main__ as server_main
    from emrg.server.config_apply import StartupConfigError

    monkeypatch.setattr(server_main, "ensure_tool_dirs", lambda: [])
    # Stubbed because their real bodies open the host's `~/.emrg/logs/emrgd.log` and
    # `~/.emrg/logs/emrgd-crash.log`: the *log call* is this test's subject, and `caplog`
    # captures it without either file existing.
    monkeypatch.setattr(server_main, "_configure_logging", lambda: None)
    monkeypatch.setattr(server_main, "_redirect_std_streams", lambda: None)
    # The real calls move the host's register, task table and rant ledger; the subject here is
    # the log line, so they are stubbed for the reason the neighbouring tests stub them.
    monkeypatch.setattr(server_main, "migrate_legacy_registry", lambda: None)
    monkeypatch.setattr(server_main, "migrate_task_config_keys", lambda *a, **k: 0)
    monkeypatch.setattr(server_main, "migrate_rant_agent_field", lambda *a, **k: 0)

    def _no_login(**kwargs):
        raise StartupConfigError(
            "https://app.args.fun", "not_logged_in", None, "this machine has not logged in"
        )

    monkeypatch.setattr("emrg.server.config_apply.load_config_for_startup", _no_login)

    seen: list[object] = []

    class _Exit:
        exit_code = 0

        def write_record(self) -> None:
            pass

    async def _run_server(_llm, startup_error=None, **_sections):
        seen.append(startup_error)
        return _Exit()

    monkeypatch.setattr(server_main, "run_server", _run_server)
    monkeypatch.setattr(server_main, "DaemonExit", _Exit)

    with caplog.at_level(logging.WARNING, logger="emrg.server"):
        with pytest.raises(SystemExit) as exit_info:
            server_main.main()

    assert exit_info.value.code == 0, (
        "an unconfigured start is not a failed start: the host has to be able to log in"
    )
    assert seen and isinstance(seen[0], StartupConfigError), (
        "the daemon was handed no reason, so its screen cannot name the next step: "
        f"{seen!r}"
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("not_logged_in" in m or "no configuration to start on" in m for m in warnings), (
        "nothing reached emrgd.log, so the client's failure report — which reads that log's "
        f"delta — would still show this start as silent: {warnings}"
    )


# ── the kind is asked before the subject is opened (issue #2109) ─────────────
#
# The three sites above (`_truncate_start_stderr`, `_read_start_stderr`, `_read_log_tail`)
# each opened their subject without asking what it was. An **open is not a read**: on a
# FIFO the open waits for a peer and raises nothing, so the `except OSError` around it can
# never fire — measured 2026-10-11 on master `60541e39`, one child process per arm under an
# 8 s cap, a FIFO at the subject leaving all three **not returned in 8 s** where a regular
# file returned at once. Each call is bounded here by `tests.bounded_read.within`, because
# the failure mode of this section without it is a wedged pytest run rather than a red
# test: a cancelled run reads as `no_verdict`, whose remedy is to re-trigger the same head.
#
# Every FIFO arm carries an `os.mkfifo` gate and therefore skips where there are no FIFOs
# (Windows). `test_a_directory_subject_names_its_kind_on_every_platform` is the arm that
# covers those legs, and it is **discriminating** rather than merely green there: both
# trees answer the same *value* for a directory (it has always produced this function's
# "cannot read" answer), so what the arm pins is the sentence the guard leaves behind.


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="a FIFO needs os.mkfifo (POSIX)")
def test_a_fifo_start_stderr_is_refused_rather_than_opened(tmp_path):
    """The writer: `start_daemon` opens the child's stderr *before* it spawns.

    `open(path, "wb")` waits for a **reader**, so before the guard a FIFO here stopped
    every start attempt at this line rather than only failing to capture stderr — and the
    `except OSError` written for a failed open could not fire.
    """
    path = tmp_path / "emrgd-start.err"
    os.mkfifo(path)

    assert within(DEADLINE_SECONDS, lambda: dm._truncate_start_stderr(path)) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="a FIFO needs os.mkfifo (POSIX)")
def test_a_fifo_child_stderr_reads_as_unreadable(tmp_path):
    """The reader: `read_bytes` waits for a *writer* while the failure report is built."""
    path = tmp_path / "emrgd-start.err"
    os.mkfifo(path)

    assert within(DEADLINE_SECONDS, lambda: dm._read_start_stderr(path)) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="a FIFO needs os.mkfifo (POSIX)")
def test_a_fifo_log_tail_is_empty_instead_of_blocking(tmp_path):
    """The log reader, whose `path.exists()` was the reading that let the block through.

    `exists()` is true for a FIFO, so it answered "yes, read it" and the `open` that
    followed waited for a writer.
    """
    path = tmp_path / "emrgd.log"
    os.mkfifo(path)

    assert within(DEADLINE_SECONDS, lambda: dm._read_log_tail(path, since=(0, None))) == ""


def test_the_controls_with_a_regular_subject_are_unchanged(tmp_path):
    """The kind is the axis: all three still do their job on a regular file."""
    log = tmp_path / "emrgd.log"
    log.write_text("this attempt: boom\n", encoding="utf-8")
    stderr = tmp_path / "emrgd-start.err"
    stderr.write_text("Traceback: boom\n", encoding="utf-8")

    handle = dm._truncate_start_stderr(tmp_path / "fresh.err")
    assert handle is not None, "a writer must still be able to create the file"
    handle.write(b"child stderr\n")
    handle.close()
    assert (tmp_path / "fresh.err").read_bytes() == b"child stderr\n"

    assert dm._read_start_stderr(stderr) == "Traceback: boom"
    assert "this attempt: boom" in dm._read_log_tail(log, since=(0, None))


def test_an_absent_subject_still_means_what_it_meant(tmp_path):
    """The branch the kind check must not narrow — and a writer's *normal* case.

    ``non_regular_kind`` **stats**, so absence arrives as an ``OSError`` rather than as a
    ``None`` kind: a writer's subject does not exist yet (creating it is the job), while
    both readers already answer "cannot read" for one. FIFO-free, so it runs everywhere.

    The readers get their own names because the writer's call **creates** its subject —
    which is the behaviour being pinned, and would otherwise turn the next assertion into
    a read of the empty file the line above just made.
    """
    handle = dm._truncate_start_stderr(tmp_path / "written.err")
    assert handle is not None, "absence is not a refusal for the writer"
    handle.close()
    assert (tmp_path / "written.err").exists(), "the writer still creates its subject"

    assert dm._read_start_stderr(tmp_path / "unread.err") is None
    assert dm._read_log_tail(tmp_path / "unlogged.log", since=(0, None)) == ""


def test_a_directory_subject_names_its_kind_on_every_platform(tmp_path, caplog):
    """**FIFO-free, and it discriminates** — what the Windows leg needs.

    Both trees answer the same value for a directory — it has always produced each
    site's "cannot read"/"cannot open" answer — so the value cannot tell them apart.
    What can is the log line the guard leaves, and that is the arm's assertion:

    ============  =========================================================
    base          the exception's own text, which differs by platform
    this tree     ``… it is a directory, not a regular file`` + the path
    ============  =========================================================

    The family's own phrase is pinned, not the sentence around it: the exception text
    is ``Is a directory`` here and something else on Windows, which is exactly why a
    guard asserting *that* would not have survived the Windows leg.
    """
    subjects = {
        "start stderr (write)": tmp_path / "w" / "emrgd-start.err",
        "start stderr (read)": tmp_path / "r" / "emrgd-start.err",
        "log tail": tmp_path / "t" / "emrgd.log",
    }
    for path in subjects.values():
        path.mkdir(parents=True)

    with caplog.at_level(logging.DEBUG, logger="emrg.client.daemon_manager"):
        assert dm._truncate_start_stderr(subjects["start stderr (write)"]) is None
        assert dm._read_start_stderr(subjects["start stderr (read)"]) is None
        assert dm._read_log_tail(subjects["log tail"], since=(0, None)) == ""

    assert "not a regular file" in caplog.text, caplog.text
    assert "a directory" in caplog.text, caplog.text
    for path in subjects.values():
        assert str(path) in caplog.text, (
            f"the refusal must name the file it refused: {path} — a kind check that does "
            f"not say which path it judged is not diagnosable"
        )
