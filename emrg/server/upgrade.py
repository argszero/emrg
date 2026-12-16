"""Automatic upgrade trigger (rant 2026-08-20T12:33:59 — 自动升级重构).

Design (host-specified boundaries, verbatim intent):
- The upgrade does NOT download an installer package, but the effect must be
  fully equivalent to "installing the corresponding release installer".
- The local evolution repo (~/.emrg/global/evolution/emrg, a git repo with all
  tags/full history) already has the latest code — upgrade takes it from
  there.
- The PROGRAM only triggers: query GitHub releases API → delay-filter →
  compare with local install/version.txt → render upgrade_prompt.j2 → start
  an agent session ("emrg-upgrade"). No success/failure judgment, no state
  files, no retries, no version.txt comparison for success — the agent does
  all of that, template-driven. The program's ONLY state is the in-flight
  re-entry flag.
- The old mechanism (emrg/update_check.py: download installer / state file /
  check-TTL) is fully removed — parse_version / is_newer are migrated here.
"""

from __future__ import annotations

import logging
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx

from emrg.config import UpdateConfig, config_dir
from emrg.memory import NotARegularFile

# The "is this a regular file" rule is the tool layer's (`special_file_kind`, a whitelist of
# `S_ISREG`), reached at a *path* rather than at a mode — the shape `emrg/config.py`,
# `emrg/memory.py`, `emrg/connect.py` and `emrg/sessions_index.py` already use. Imported
# rather than restated: a second spelling of the boundary is a second boundary that can
# drift. `emrg.tools.base` imports only `emrg.server.tool_types`, and `emrg.config` is
# already in this module's import graph, so this adds no cycle.
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────
# releases list (per_page=30, includes tag_name + published_at) — never the
# /latest endpoint: delay filtering needs published_at of every recent release.
RELEASES_URL = "https://api.github.com/repos/argszero/emrg/releases?per_page=30"
# Fixed work directory: isolated clone of the evolution repo — the agent can
# freely checkout any tag without touching the evolution task's worktree.
UPGRADE_WORK_DIR = config_dir() / "upgrade-work" / "emrg"
def running_install_dir(start: Path | None = None) -> Path | None:
    """The install tree this process is running from, or ``None`` in a checkout.

    **Derived from the running tree, not from the root.** ``config_dir() / "install"``
    answers a different directory depending on which version is asking, because
    ``config_dir()`` is the post-split ``global`` root: the version running an upgrade
    computes the pre-split path, and a version that knows about the split computes the
    other one. An upgrade across that boundary writes the new tree — and ``version.txt``
    with it — somewhere the running version does not look, and this module's own
    documented answer for a missing ``version.txt`` is "nothing installed yet", which
    re-installs the release the host is already running.

    Measured on a host mid-window: the live tree is ``~/.emrg/install`` holding
    ``version.txt`` = 0.3.69, while the constant answered ``~/.emrg/global/install``, where
    nothing exists.

    The rule is ``bin/emrg``'s own — walk up from the thing that knows where it is
    (``PREFIX="$(dirname "$DIR")"``) rather than from the home directory. Both halves are
    required: ``version.txt`` alone matches a stray file, ``bin/`` alone matches a tree
    with no version. A checkout has neither, and the honest answer there is ``None``, not
    a guess at a home path.
    """
    try:
        here = Path(__file__).resolve() if start is None else Path(start).resolve()
    except OSError:  # pragma: no cover - resolve answers a path or raises
        return None
    for candidate in here.parents:
        try:
            if (candidate / "version.txt").is_file() and (candidate / "bin").is_dir():
                return candidate
        except OSError:
            continue
    return None


INSTALL_DIR = running_install_dir()
VERSION_FILE = INSTALL_DIR / "version.txt" if INSTALL_DIR is not None else None
# The version the install replaced last time (written by the upgrade prompt
# before it overwrites version.txt — PR #912). It names the one backup that a
# failed upgrade can still be restored from, so the retention below keeps it.
PREVIOUS_VERSION_FILE = (
    INSTALL_DIR / "previous-version.txt" if INSTALL_DIR is not None else None
)
BACKUP_DIR = config_dir() / "upgrade-backup"
GUI_SRC = Path(__file__).parent.parent / "gui"  # evolution repo's emrg/gui
# Hard-coded 5-minute check interval (host: not configurable).
TICK_INTERVAL = 300
# What one *attempt* costs, and therefore how long an attempt that did not install
# is held back (issue #1598). `_trigger` starts a full LLM session, so a target
# whose install can never succeed costs one session per tick — 288 a day — and
# before this the code had no way to tell that attempt from the first one. The
# base wait is 30 minutes, doubling per consecutive ineffective attempt up to the
# ceiling; a *different* target is never held back (see `_is_waiting`).
INEFFECTIVE_ATTEMPT_BACKOFF_SECONDS = 30 * 60
MAX_INEFFECTIVE_ATTEMPT_BACKOFF_SECONDS = 6 * 60 * 60
CHECK_TIMEOUT_SECONDS = 10.0
# How long an on-demand reading of the releases feed is reused before it is asked again
# (issue #3212). The unauthenticated endpoint allows 60 requests an hour, and the reading
# sits behind a button a host can press as often as they like — so the cache is not an
# optimisation, it is what keeps the button from becoming the rate limit's cause.
CHECK_CACHE_SECONDS = 300
# Fixed upgrade session id — traceable, one session per upgrade.
SESSION_ID = "emrg-upgrade"
# How many pre-upgrade snapshots survive a prune, counted newest-first **by
# version, never by mtime** (issue #1389). One snapshot is a full copy of the
# install — 599 MB measured on the host that filed the issue — and the upgrade
# prompt writes one per upgraded version, so the directory grew without bound:
# 14 snapshots / 8.2 GB, of which exactly one was still restorable.
#
# One is enough because the count is not the only protection: the versions the
# install can still name (`version.txt`, `previous-version.txt`) are kept
# whatever their rank, and `previous-version.txt` *is* the rollback target — the
# prompt only ever restores from `backup_dir/<current_version>` (step 4). So the
# surviving snapshot is the one a failed upgrade can actually be rolled back to;
# a larger bound would only keep generations that nothing can name. The host
# reached the same rule by hand before this policy existed (the cleanup of
# 2026-09-18 kept `previous-version.txt`'s snapshot and nothing else).
BACKUP_KEEP = 1


def parse_version(tag: str) -> tuple:
    """Parse a version tag like 'v0.2.18' into a numeric tuple for comparison.

    Migrated from the removed emrg/update_check.py (rant 2026-08-20T12:33:59).
    Only dot-separated pieces that are entirely digits are kept; the first
    piece with any non-digit (prerelease/build suffix like '-beta1' or
    '18-rc.2') terminates parsing — prerelease tags can never compare as
    newer than a released version. Unparseable input → () (never newer).
    """
    if not tag:
        return ()
    s = tag.strip()
    if s.startswith("v"):
        s = s[1:]
    parts = []
    for piece in s.split("."):
        if piece.isdigit():
            parts.append(int(piece))
        else:
            break  # prerelease/build suffix — stop, drop the rest
    return tuple(parts)


def is_newer(latest: tuple, current: tuple) -> bool:
    """True iff latest > current (pure tuple comparison)."""
    return bool(latest) and latest > current


# ── Retention of the pre-upgrade snapshots (issue #1389) ───────────────────


def _snapshot_version(name: str) -> tuple:
    """The version a snapshot directory's name denotes, or () if it denotes none.

    Stricter than `parse_version` on purpose. `parse_version` is a *comparison*
    helper that deliberately stops at a suffix ("0.2.18-rc.2" → (0, 2, 18)), and
    that is right for ordering prereleases. It is wrong for *recognition*, which
    here decides a deletion: reading it that way, a directory named
    `0.2.18-rc.2` would pass for the snapshot of `0.2.18` and could be removed
    in that snapshot's place. The prompt writes `backup_dir/<current_version>`
    and `version.txt` holds a plain version (a `v` prefix at most), so the whole
    name must be the version — nothing else is this feature's to delete.
    """
    stripped = name.lstrip("v")
    version = parse_version(stripped)
    if not version or ".".join(str(piece) for piece in version) != stripped:
        return ()
    return version


def backup_snapshot_versions(backup_dir: Path) -> list[tuple[tuple, str]]:
    """The snapshot directories in `backup_dir`, ascending by parsed version.

    A snapshot is a **directory whose name is a version**, because that is the
    only shape this feature writes: the upgrade prompt backs the current install
    up to `backup_dir/<current_version>/` (step 4 of
    `prompts/upgrade_prompt.j2`). Everything else is left alone rather than
    guessed at — a name this module cannot read as a version is not a file it
    may delete, and neither is a symlink (which `rmtree` would follow) or a
    plain file. A missing or unreadable directory is `[]`, not an error: a fresh
    install has no backups at all, and that must stay a non-event.
    """
    try:
        entries = list(backup_dir.iterdir())
    except OSError:
        return []
    snapshots = [
        (_snapshot_version(entry.name), entry.name)
        for entry in entries
        if not entry.is_symlink() and entry.is_dir() and _snapshot_version(entry.name)
    ]
    snapshots.sort()
    return snapshots


def backup_snapshots_to_prune(
    backup_dir: Path, keep: int = BACKUP_KEEP, keep_versions: tuple = ()
) -> list[str]:
    """Which snapshot names a prune would remove — the decision, doing nothing.

    Separated from the removal so the policy can be read and tested without a
    filesystem side effect, which is the property the issue asks for: "the
    policy must be executable and testable with a scratch `backup_dir`".

    Two protections, and they answer different questions:

    * the newest `keep` snapshots by **version** — the floor. At `BACKUP_KEEP=1`
      this is the safety net for a snapshot directory whose version files are
      missing or unreadable, where the protection below has nothing to name;
    * every snapshot whose parsed version is named by `keep_versions` — the
      versions `version.txt` and `previous-version.txt` record, i.e. what the
      install can actually restore from. That is what keeps the snapshots that
      matter alive even when they are not the newest (a downgrade, or a
      hand-copied install), and it is why `keep=1` cannot drop the rollback
      target.

    Names, not paths, so the caller cannot be handed a path outside the
    directory it scanned. Ascending, so a caller that logs the removals logs
    them oldest-first.
    """
    snapshots = backup_snapshot_versions(backup_dir)
    protected = {parse_version(name) for name in keep_versions if parse_version(name)}
    survivors = {name for _ver, name in snapshots[len(snapshots) - keep :]} if keep > 0 else set()
    survivors |= {name for ver, name in snapshots if ver in protected}
    return [name for _ver, name in snapshots if name not in survivors]


def _installed_versions() -> tuple:
    """The versions the install can still name: what runs, and what it replaced.

    Both files are read defensively — the policy must not depend on them being
    there. `version.txt` and `previous-version.txt` hold the *tag* (the prompt
    writes `{{ target_tag }}`), so the leading `v` is stripped before parsing;
    `parse_version` would drop it anyway, but saying so keeps the two readers in
    step with `_read_local_version`.
    """
    versions = []
    for path in (VERSION_FILE, PREVIOUS_VERSION_FILE):
        if path is None:
            continue  # no install tree here: there is no file to ask about
        # Asked before it is opened, because the open decides whether this call returns at
        # all: `read_text` on a FIFO waits for a writer and raises nothing, so the
        # `except OSError` below could never fire and the block would be the daemon's own
        # tick. Measured 2026-10-12 (`cyc20261012-091639`) on master `aff0d59a`, one child
        # per arm under a 10 s cap: this function **did not return** with a pipe at either
        # path, where a regular file returned the version, an absent path returned `()`, and
        # a directory returned `()`.
        #
        # **Refused rather than degraded to `()`, which is the opposite of the answer its own
        # directory case used to give** — and the reading decides it, not a preference. This
        # function's answer is not "which version is installed" but "which snapshots the
        # retention must not delete": a version missing from the protected set can be pruned,
        # and the snapshot it protects can be the one a failed upgrade is restored from. So a
        # subject that cannot be read must not be answered *as absent*. The caller already
        # has the handler — `UpgradeManager.tick` wraps `prune_upgrade_backups()` in
        # `try/except Exception` and logs "backup retention failed" — so refusing skips the
        # sweep and deletes nothing.
        #
        # `NotARegularFile` rather than a bare `OSError`: it is the family's own refusal
        # (`emrg/memory.py`, raised the same way by `emrg/config.py`), it **is** an `OSError`
        # so every `except OSError` here keeps working, and the class carries the kind into
        # frames that render `type(exc).__name__` (`tests/test_daemon.py` pins exactly that).
        try:
            kind = non_regular_kind(path)
        except OSError:
            continue  # absent: nothing installed yet, the answer this loop already gave
        if kind is not None:
            raise NotARegularFile(
                f"{path} is {kind}, not a regular file — the version it names decides which "
                f"pre-upgrade snapshots the retention may remove, so it is refused rather "
                f"than read as 'no version installed'."
            )
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            versions.append(text.lstrip("v"))
    return tuple(versions)


def prune_upgrade_backups(backup_dir: Optional[Path] = None, keep: int = BACKUP_KEEP) -> list[str]:
    """Remove the pre-upgrade snapshots the retention no longer keeps.

    Returns the names it removed, oldest-first, so a caller (or a test) reads
    back what happened rather than inferring it. Removal is one `shutil.rmtree`
    per snapshot, each in its own try: a snapshot that cannot be removed is
    logged and skipped, never allowed to abort the sweep or to hide the ones
    that were.

    `backup_dir` is resolved **at call time** from the module constant, which is
    what makes the daemon's own call site patchable: a test that boots a server
    must never point this at the host's real snapshots (see `tests/conftest.py`'s
    upgrade guard), and a default argument would bind the real path at import.
    """
    target = Path(backup_dir) if backup_dir is not None else BACKUP_DIR
    removed: list[str] = []
    for name in backup_snapshots_to_prune(target, keep=keep, keep_versions=_installed_versions()):
        try:
            shutil.rmtree(target / name)
        except OSError:
            logger.warning(
                "upgrade: could not remove the superseded backup %s", target / name,
                exc_info=True,
            )
            continue
        removed.append(name)
    if removed:
        logger.info(
            "upgrade: removed %d superseded upgrade backup(s), kept the newest %d: %s",
            len(removed), keep, ", ".join(removed),
        )
    return removed


def _session_install_applies_here() -> bool:
    """Whether an upgrade session is the way a release gets onto this machine.

    On Windows an installed copy is replaced by its release installer: the GUI's
    「立即升级」 downloads it, checks its SHA-256 and runs it, and the installer stops
    the old processes itself (`packaging/make-installer.sh` → `stop_all.py`). A session
    would have to overwrite a running `EMRG.exe`, which Windows refuses — 40 recorded
    attempts over 2026-12-03..12-15, none completed — so none is started. A checkout
    (no `INSTALL_DIR`) keeps the old behaviour; `tick` already returns there.
    """
    return not (sys.platform == "win32" and INSTALL_DIR is not None)


def _published_epoch(published_at: str) -> Optional[float]:
    """ISO published_at → epoch seconds; None on unparseable input."""
    try:
        iso = published_at.replace("Z", "+00:00")
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return None


def _now() -> float:
    """The clock the attempt wait is measured against.

    A function rather than an inline `time.monotonic()` for the reason
    `prune_upgrade_backups` resolves `BACKUP_DIR` at call time: a module global a
    test can move. `monotonic`, not `time.time` — the quantity is an interval, and a
    host clock step (NTP, sleep/resume) must not skip or extend the wait.
    """
    return time.monotonic()


class UpgradeManager:
    """Program-side upgrade trigger (all logic lives here — daemon only
    references it; the daemon must NOT grow upgrade logic, host decision).

    tick() is called by the daemon every TICK_INTERVAL seconds.
    """

    def __init__(self, config: UpdateConfig, run_session_cb: Callable):
        self._config = config
        self._run_session_cb = run_session_cb  # daemon-provided session runner
        self._inflight = False  # upgrade session in progress (re-entry guard)
        # Attempts that did not move version.txt (issue #1598). In-memory by
        # design: a daemon restart forgets the wait and tries again, which is
        # the same shape `_trigger`'s docstring gives an interrupted session.
        self._attempted_tag: Optional[str] = None
        self._attempted_at: float = 0.0
        self._ineffective_attempts = 0
        # The last successful on-demand reading of the releases feed (issue #3212), as
        # `{"tag", "version", "published_at", "checked_at"}`, or None for "never asked".
        # In-memory by design: it caches an *answer*, and a daemon restart is a good
        # reason to ask again rather than a reason to remember what was true before.
        self._latest_reading: Optional[dict] = None

    # ── Public: called by the daemon every 5 minutes ──────────────────────
    async def tick(self) -> None:
        if not self._config.enabled:
            return
        if VERSION_FILE is None:
            # No install tree here — a checkout, or a host whose tree is somewhere this
            # process cannot derive from its own file. Reading a version from a guessed
            # home path is how a host gets offered the release it already runs, so this
            # concludes "nothing to upgrade" instead of falling back. Asked of the file
            # rather than of :data:`INSTALL_DIR`, because the file is what the rest of this
            # module already reads and what a test replaces to stand a tree up.
            return
        if self._inflight:
            return  # re-entry guard: skip while an upgrade session runs
        # Retention of the pre-upgrade snapshots (issue #1389). Here, and after
        # the re-entry guard, because this is the only process that outlives the
        # upgrades that fill the directory — and never while a session may be
        # writing the next snapshot. A failed sweep is not a failed tick.
        try:
            prune_upgrade_backups()
        except Exception:
            logger.warning("upgrade: backup retention failed", exc_info=True)
        if not _session_install_applies_here():
            return  # Windows installs are replaced by the release installer
        target = await self._find_target_tag()
        if not target:
            return  # nothing eligible this round
        local = self._read_local_version()
        # **Strictly newer, not merely different** (issue #2404). `_find_target_tag`
        # picks the highest release outside the delay window and does not look at what
        # is installed, so an *equality* test lets every older target through: with a
        # newer release still inside its delay window, the newest eligible tag is
        # older than the host, and the tick would start a session asking to downgrade.
        # Observed live at 0.2.58 offered `v0.2.54`; the agent refused, but that made
        # the install's safety a property of the agent's judgement rather than of this
        # guard. An unreadable or absent `version.txt` reads as `""` → `()` and is
        # still "not yet installed", so the documented trigger-on-`""` path survives.
        if not is_newer(parse_version(target), parse_version(local)):
            return  # same version, or a target older than what is installed
        if self._is_waiting(target):
            return  # an attempt at THIS tag did not move version.txt; still paying it off
        await self._trigger(target)
        self._record_attempt(target, before=local)

    # ── What an attempt that did not install costs the next one ───────────
    def _ineffective_backoff(self) -> float:
        """Seconds to wait before re-attempting a tag that did not install.

        The shape the scheduler's `_connect_backoff` uses — exponential in the
        consecutive-ineffective count, with a ceiling — because the defect is the
        same one a level down: a per-tick retry whose cost is not the tick but the
        work a tick starts. Measured live while writing this (2026-09-25): the
        upgrade session's own record was rewritten at 06:44:30 local, i.e. a full
        LLM session every five minutes for a target whose writes are refused, so
        `version.txt` never moves (issue #1598 holds the probe table and `Tick 221`).
        """
        if self._ineffective_attempts <= 0:
            return 0.0
        n = min(self._ineffective_attempts, 10)  # cap the exponent growth
        return min(
            INEFFECTIVE_ATTEMPT_BACKOFF_SECONDS * (2 ** (n - 1)),
            MAX_INEFFECTIVE_ATTEMPT_BACKOFF_SECONDS,
        )

    def _is_waiting(self, target: str) -> bool:
        """Whether `target` was attempted too recently to be attempted again.

        A different tag is *never* held back, and that clause is the one that keeps
        this from delaying the repair it is meant to make affordable: a new release
        may be the one that installs, and for a host whose chain is blocked by the
        release it keeps re-installing, the next release **is** the fix arriving.
        """
        if self._ineffective_attempts <= 0 or self._attempted_tag != target:
            return False
        return (_now() - self._attempted_at) < self._ineffective_backoff()

    def _record_attempt(self, target: str, before: str) -> None:
        """Charge the next attempt for how this one ended.

        `version.txt` moving is the only evidence an upgrade session did its job,
        and it is read here rather than inside `_trigger`, which keeps its single
        responsibility. A *whole* upgrade is not waited for: `_trigger` returns when
        the session ends, so this reads what the session left behind.

        Counted whether the session was refused or crashed — the same slot of the
        host's budget is spent either way, and the alternative (distinguishing them
        here) would need `_trigger` to report *why* it ended, which is knowledge the
        caller cannot use: the wait is bounded, and a new target resets it.

        A third outcome is neither: an attempt that leaves **no** readable version at
        all. `_read_local_version` answers `""` for a file that is missing or
        unreadable, so it is not compared — an empty answer is the absence of
        evidence, and reading it as a new version would clear the wait for a session
        that destroyed `version.txt`, which is the moment the chain is most broken
        rather than the one where it worked.
        """
        after = self._read_local_version()
        if after and after != before:
            self._ineffective_attempts = 0  # the install moved: this path works
            self._attempted_tag = None
            return
        self._ineffective_attempts += 1
        self._attempted_tag = target
        self._attempted_at = _now()
        logger.info(
            "upgrade: %s left version.txt at %r (%d ineffective attempt(s)); "
            "next attempt of that tag in %.0f s",
            target,
            after,
            self._ineffective_attempts,
            self._ineffective_backoff(),
        )

    # ── Target discovery ──────────────────────────────────────────────────
    async def _fetch_releases(self) -> Optional[list]:
        """The releases feed, or ``None`` for a reading that could not be taken.

        Network failure, a non-200 and a body that is not a list are one answer here,
        because every caller does the same thing with them: say nothing this round and ask
        again later. Named once so the automatic path and the on-demand one (issue #3212)
        cannot drift about what "could not read" means.
        """
        try:
            async with httpx.AsyncClient(
                timeout=CHECK_TIMEOUT_SECONDS, follow_redirects=True
            ) as client:
                resp = await client.get(RELEASES_URL)
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if not isinstance(data, list):
                    return None
                return data
        except Exception:
            logger.debug("upgrade: releases fetch failed (retry next tick)", exc_info=True)
            return None

    async def _find_target_tag(self) -> Optional[str]:
        """Delay-filtered newest eligible release tag, or None.

        Network failure / non-200 / 429 → None (silent, retried next tick —
        5-minute cadence is well below the unauthenticated 60/h rate limit,
        no complex backoff needed).
        """
        data = await self._fetch_releases()
        if data is None:
            return None

        cutoff = time.time() - self._config.delay_minutes * 60
        best_tag: Optional[str] = None
        best_ver: tuple = ()
        for rel in data:
            if not isinstance(rel, dict):
                continue
            tag = rel.get("tag_name") or ""
            published_ts = _published_epoch(rel.get("published_at") or "")
            if published_ts is None or published_ts > cutoff:
                continue  # unparseable or not yet eligible (delay window)
            ver = parse_version(tag)
            if not ver:
                continue
            if ver > best_ver:
                best_tag = tag
                best_ver = ver
        return best_tag

    # ── On demand: what exists, not what may be installed (issue #3212) ───
    async def check_latest(self, compare_to: str, *, force: bool = False) -> dict:
        """The newest published release, and whether it is newer than ``compare_to``.

        **Deliberately not gated on ``[update] enabled``.** That switch governs whether
        this daemon installs a release by itself; it has never governed whether the host
        may learn that one exists. The host who turned it off is exactly the host with no
        other way to find out, so gating this reading on it would answer only the hosts who
        do not need it.

        **Deliberately not `_find_target_tag`.** That method answers "what may I install
        now" and drops everything inside `delay_minutes`. This answers "what exists", so a
        release still inside its window is reported: a host asking about the world is not
        asking about the part this daemon has already cleared to install. That window is
        the only difference between the two, and it is the point of the second method.

        The reading is cached for `CHECK_CACHE_SECONDS`, and the cache holds the **remote
        facts only** — `is_newer` is judged against `compare_to` on every call, so a
        reading of "newer" cannot outlive the version it was about.

        :param compare_to: the version to judge against, without a leading ``v``.
        :param force: bypass the cache, for a caller with its own reason to re-ask.
        :returns: a frame-shaped dict. ``ok`` is False for a reading that was **not taken**,
            and such a failure is never stored: the next press should try again.
        """
        # `time.time`, not `_now()`: this instant is compared against a cache window *and*
        # shown to the host as "when this was read", and a wall-clock number is the one
        # both readers understand. A clock step costs at most one extra request.
        now = time.time()
        held = self._latest_reading
        if (
            held is not None
            and not force
            and now - held["checked_at"] < CHECK_CACHE_SECONDS
        ):
            return self._reading_frame(held, compare_to, fresh=False)

        data = await self._fetch_releases()
        if data is None:
            # The last good reading is not replaced: "I could not ask" must not turn into
            # "there is nothing", and must not lose an answer that was already right.
            return self._no_reading(
                "could not reach the releases endpoint", compare_to, held
            )

        best_tag: Optional[str] = None
        best_ver: tuple = ()
        best_published: Optional[str] = None
        for rel in data:
            if not isinstance(rel, dict):
                continue
            published_at = rel.get("published_at") or ""
            if _published_epoch(published_at) is None:
                continue  # no publish date: not a release this daemon can reason about
            ver = parse_version(rel.get("tag_name") or "")
            if not ver:
                continue
            if ver > best_ver:
                best_tag, best_ver, best_published = rel.get("tag_name") or "", ver, published_at
        if best_tag is None:
            # An empty or unreadable list is not "you are current", and saying so would be
            # the one answer a host would act on.
            return self._no_reading(
                "no released version could be read from the releases endpoint",
                compare_to,
                held,
            )

        self._latest_reading = {
            "tag": best_tag,
            "version": ".".join(str(n) for n in best_ver),
            "published_at": best_published,
            "checked_at": now,
        }
        return self._reading_frame(self._latest_reading, compare_to, fresh=True)

    @staticmethod
    def _no_reading(error: str, compare_to: str, held: Optional[dict]) -> dict:
        """One failure as the answer to :meth:`check_latest`.

        The last good `checked_at` rides along, because "last read 4 minutes ago" is the
        useful fact when this attempt failed — a client can then say how stale what it
        still shows has become.
        """
        return {
            "ok": False,
            "error": error,
            "tag": None,
            "version": None,
            "published_at": None,
            "checked_at": held["checked_at"] if held else None,
            "cached": False,
            "is_newer": False,
            "compare_version": compare_to,
        }

    @staticmethod
    def _reading_frame(held: dict, compare_to: str, *, fresh: bool) -> dict:
        """One stored reading as the answer to :meth:`check_latest`.

        Shared by the cache branch and the just-taken branch so a cached answer cannot
        differ from the answer it cached.
        """
        return {
            "ok": True,
            "tag": held["tag"],
            "version": held["version"],
            "published_at": held["published_at"],
            "checked_at": held["checked_at"],
            "cached": not fresh,
            "is_newer": is_newer(parse_version(held["tag"]), parse_version(compare_to)),
            "compare_version": compare_to,
        }

    def last_reading(self) -> Optional[dict]:
        """The last successful reading, for a client that has only just connected.

        No network, ever: `pong` is answered on connect and must never wait on GitHub. A
        daemon that has not been asked answers ``None``, which a client must read as "not
        asked" rather than as "current".
        """
        return dict(self._latest_reading) if self._latest_reading else None

    # ── Local state ───────────────────────────────────────────────────────
    def _read_local_version(self) -> str:
        """Current installed version from install/version.txt ("" on failure).

        Normalized without the leading 'v' — the target tag keeps its 'v'
        prefix when passed to the template/agent (git tag lookup needs it).

        ``""`` when this process runs from no install tree at all — a checkout. The
        answer is the same one a missing file gives, which is deliberate: the caller's
        documented reading of it is "nothing installed yet", and :meth:`tick` returns
        before ever asking when :data:`INSTALL_DIR` is ``None``.
        """
        if VERSION_FILE is None:
            return ""
        # Asked before it is opened, because the open decides whether this call returns at
        # all: `read_text` on a FIFO waits for a writer and raises nothing, so the
        # `except OSError` below could never fire and `tick()` would stop there instead —
        # on the daemon's own schedule. Measured 2026-10-12 (`cyc20261012-091639`) on master
        # `aff0d59a`, one child per arm under a 10 s cap: **did not return** with a pipe at
        # this path, where a regular file returned `'0.3.9'`, an absent one `''` and a
        # directory `''`.
        #
        # `""` is **kept** rather than refused, unlike `_installed_versions` five hundred
        # lines up, because `""` is the answer the docstring above already gives an
        # unreadable file *and* the answer a missing one gives today: the tick then reads the
        # target as not-yet-installed, which is this module's documented "version.txt
        # unchanged → trigger again" semantics. Refusing would invent an outcome for a
        # function whose whole contract is "`""` on failure"; naming the kind in a warning is
        # what makes the skip visible instead of silent.
        try:
            kind = non_regular_kind(VERSION_FILE)
        except OSError:
            kind = None  # absent: the ordinary "nothing installed yet" path
        if kind is not None:
            logger.warning(
                "upgrade: %s is %s, not a regular file — read as no local version; opening "
                "it would never return, and this runs on the daemon's own tick",
                VERSION_FILE, kind,
            )
            return ""
        try:
            text = VERSION_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return text.lstrip("v")

    # ── Trigger ───────────────────────────────────────────────────────────
    async def _trigger(self, tag: str) -> None:
        """Render the upgrade prompt and start the agent session.

        in-flight is set BEFORE the session starts and cleared in finally —
        a daemon restart kills the session and the next tick re-triggers
        naturally (version.txt unchanged → trigger again; correct semantics).
        """
        self._inflight = True
        try:
            prompt = self._render_prompt(tag)
            await self._run_session_cb(
                session_id=SESSION_ID,
                cwd=str(UPGRADE_WORK_DIR),
                prompt=prompt,
            )
        except Exception:
            logger.debug("upgrade: session trigger failed (retry next tick)", exc_info=True)
        finally:
            self._inflight = False

    def _render_prompt(self, target_tag: str) -> str:
        """Render upgrade_prompt.j2 (same live-reload FileSystemLoader
        mechanism as system.j2 / vibe_check.j2 — host edits take effect
        without a daemon restart)."""
        import jinja2  # type: ignore[import-untyped]

        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(Path(__file__).parent / "prompts"),
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        template = env.get_template("upgrade_prompt.j2")
        return template.render(
            source_repo=str(config_dir() / "evolution" / "emrg"),
            upgrade_work=str(UPGRADE_WORK_DIR),
            install_dir=str(INSTALL_DIR) if INSTALL_DIR is not None else "",
            target_tag=target_tag,
            current_version=self._read_local_version(),
            delay_minutes=self._config.delay_minutes,
            version_file=str(VERSION_FILE) if VERSION_FILE is not None else "",
            gui_src=str(GUI_SRC),
            backup_dir=str(BACKUP_DIR),
        )
