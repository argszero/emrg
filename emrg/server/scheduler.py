"""Task-based scheduler — replaces BackgroundThread with independent coroutines.

The file ~/.emrg/global/tasks.yml is the whole truth: `read_table` is its only reader and
`write_table` its only writer, and a handler reads its own record at every wake
instead of holding a copy. `reconcile()` starts a handler for an enabled record
that has none and can do nothing else, so a write cannot disturb a running cycle
(rant 2026-09-28T09:54:10).

agents.yml remains for agent registration (emrg/server/agents.py only).

Task config schema:
  name, type, enabled, interval — common base fields.
  schedule — optional; time-of-day windows that answer with their own interval while
    open. Read in **local time only** (`datetime.now()`), so it follows the host's
    clock and whatever its zone does with DST. Weekdays only: no holidays, no make-up
    workdays.
  when — optional; a mapping from a built-in condition name to seconds. While a
    condition holds, the task is woken again at most that long after its last run, so a
    task can keep a long `interval` and still answer a pulse. It only ever advances a
    run: `interval` and `schedule` decide the task's own cadence and `when` never
    suppresses one. The vocabulary is `emrg.server.wake.CONDITIONS` (`rant`, `feishu`),
    and unlike `schedule` it is a **poll** — each condition is asked once per its own
    seconds, inside the wait this scheduler already performs.
  config — type-specific config, and the mapping the templates see as ``task``. For
    evolution: config.agent links to agents.yml name.
  sandbox — optional; also accepted under config, where the record-level value wins.
  extra_prompt — optional; also accepted at the record's top level, where config wins
    (the templates read it as ``task.extra_prompt``; see ``_template_task_context``).
  description — optional; carried for humans, read by no code today.
  Anything else is ignored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import yaml

from emrg.config import agents_file, config_dir, register_for_reading
from emrg.connect import connect_to_server
from emrg.memory import NotARegularFile
from emrg.tools.base import non_regular_kind
# The tier vocabulary, from the module that owns it: the legacy scanner kept its
# own literal too, and `tests/test_bash_v2_policy.py` pins the two equal until P7
# deletes that file (issue #1675). Reading it from here is what makes this the
# last production import of the doomed module go away.
from emrg.sandbox.policy import SANDBOX_MODES
from websockets.exceptions import ConnectionClosed
from emrg.protocol import EvolutionLog, InstanceIdentity
from emrg.server.agents import AgentRegistry
# The judge's round (`emrg/server/life_review.py`): who is on the roster, how much
# each one presents, and whether the round may start at all. Imported as pure
# functions so the gate can be asked without building a handler.
#: The judge's registered name, from the module that owns it. The review task's
#: record takes its subject from here, so the seed and the registration that logs
#: `life: registered the judge agent ...` cannot drift apart.
from emrg.server.life import JUDGE_AGENT_NAME
from emrg.server.life_review import (
    LIFE_REVIEW_TASK_TYPE,

    read_watermark,
    render_roster,
    roster,
    skip_reason,
    watermark_path,
    write_watermark,
)
from emrg.server.atomic import atomic_write_yaml
# The credential rule, imported rather than restated: this module logs text it did not
# author — an error string off the daemon's wire, and an abort reason built from an
# exception or a failed request — and the daemon's log is the artefact the rule exists
# for (`emrg/server/redaction.py` calls it "a file hosts paste into issues"). `redact_prefix`
# is the *windowed* form, so the rule runs over the whole value and only then is it cut:
# every pattern has a minimum length, so a value windowed first cannot match a credential
# that crosses the cut.
from emrg.server.redaction import redact_prefix, redact_string
# The `when` conditions live in their own module: this file already carries the field
# schema, the windows and the loop, and a condition shells out to a CLI — a different
# kind of code from everything else here. `validate_when` is called from the one
# validator both the loader and the CRUD path use, so a record cannot be accepted by one
# and dropped by the other.
from emrg.server.wake import shortest_when_seconds, validate_when, wakes
from emrg.server.git_utils import (
    _detect_git_remote,
    ensure_local_exclude,
    repo_scope,
)

logger = logging.getLogger("emrg.server.scheduler")


def _receipt_note(receipt: str | None) -> str:
    """The sentence a recovery owes when it could not write its receipt (issue #1284).

    The receipt is the audit half of a safety rule's release, so a release that
    cannot write one must not read as plain success - and "could not write one" is
    exactly the failure ``_write_recovery_receipt`` anticipates and returns ``None``
    for. Its return value used to be discarded at the only call site, which is how a
    missing receipt stayed silent (measured: the path pre-created as a directory, so
    ``open(..., "w")`` raises ``OSError`` -> detail said only "HEAD unmoved").
    """
    if receipt is not None:
        return ""
    return "; no receipt could be written (the stash is the durable record)"


#: Where a *unique* tree's work is pinned before anything moves (host directive
#: 2026-09-23). A ref rather than a file, because the question this guard asks is
#: "does this content exist somewhere git can reach it?" — and a ref is the answer to
#: exactly that question, so pinning makes the criterion *true* instead of making the
#: tree absorbing (#1465).
RESCUE_REF_PREFIX = "refs/emrg/rescue"


def rescue_recipe(rescue_ref: str) -> str:
    """The one place the *pinned* work's undo spelling is written.

    Separate from :func:`recovery_recipe` because the selector differs, and the
    difference is the reason the pin exists: an ordinary recovery is undone through the
    stash list's ordinal, while a rescued tree is undone by **naming the ref**, which no
    later stash, no `git stash drop` and no `git stash clear` can invalidate. Measured
    in a scratch repository before this was written: after `git stash push
    --include-untracked`, a ref at ``refs/emrg/rescue/<stamp>`` and then `git stash
    clear` — so ``refs/stash`` is gone and every stash-shaped object is unreachable
    *except* through the pin — `git stash apply --index refs/emrg/rescue/<stamp>`
    restored the modification, the staged addition and the untracked file byte for byte,
    with the index side still staged. `--index` carries the same requirement it has in
    :data:`RECOVERY_RECIPE_TEMPLATE`.
    """
    return (
        f"`git stash apply --index {rescue_ref}` (the ref outlives `git stash clear`; "
        "`--index` restores the staged side too)"
    )


#: The undo recipe, written **once** (issue #1284). `{message}` is the stash message
#: the recovery made; the placeholder form is what a reader sees when the receipt
#: could not be read, because then there is no *this run's* message to name.
#:
#: This is a template rather than two strings because the spelling is the whole
#: content of the claim: the receipt's copy and the tool's hand-written fallback
#: were two copies of it, and two copies of a spelling is how the wrong one gets
#: printed (measured: the daemon's receipt said `apply --index` while the tool's
#: `reversible:` line — a paraphrase — said a bare `git stash pop`, and the tool is
#: where the reader looks). The prose *around* it can still drift; the spelling
#: cannot, and `tests/test_recover_worktree.py` drives both printers to prove it.
RECOVERY_RECIPE_TEMPLATE = (
    "`git stash list` -> the entry whose message is {message}, then "
    "`git stash apply --index stash@{{N}}` with the `N` that list prints "
    "(`--index` restores the staged side too, and a bare `git stash pop` "
    "takes the newest and consumes it)"
)


def recovery_recipe(stash_message: str) -> str:
    """The one place the undo spelling is written (issue #1284).

    Both printers go through here: the receipt the daemon writes carries
    ``recovery_recipe(message)`` for its own stash, and the manual tool's fallback —
    the branch reached when the receipt is missing, unreadable or older than the run
    that just finished — prints it with ``"<message>"`` standing in for the message
    the reader substitutes from ``git stash list``. `--index` is not decoration: a
    stash carries the index side as well, and without it a stash whose change is
    index-only is popped as "Already up to date." and **dropped**, leaving that blob
    unreferenced (measured: plain `pop` left the index at HEAD's blob and 4
    unreachable objects behind, while `pop --index` restored the staged content byte
    for byte).

    **Why the selector is the list's ordinal and not the message** (measured with
    git 2.50.1, in the state this recipe's own warning names — a *later* stash in the
    same repository, which is the next ordinary recovery, since `apply` keeps the
    first stash forever; there the named stash is at `stash@{1}` and a later
    `emrg-recovery-…` sits at `stash@{0}`):

        stash^{/<message>}  -> `rev-parse` rc=128; `apply` rc=1, `error: … is not a
                               valid reference`; the geometry is NOT restored
        stash@{/<message>}  -> `rev-parse` rc=0 but resolves to `stash@{0}`, the LATER
                               stash, whatever message is passed; `apply` rc=0 and
                               restores the WRONG stash's content
        stash@{N}           -> `rev-parse` rc=0, the named entry; `apply` rc=0, the
                               named geometry restored, both stashes kept

    `gitrevisions(7)` allows `@{<n>}`, `@{<date>}`, `@{upstream}`, `@{push}`,
    `@{-<n>}` — there is **no** message form, which is why the middle row succeeds
    while pointing at the wrong stash: it is not a selector, and a silent wrong-stash
    apply is worse than the loud failure above it. `^{/<text>}` *is* documented, but
    as "the commit whose message matches, searching ancestry", and an older stash
    commit is not an ancestor of a newer one, so the older name stops resolving the
    moment a later stash exists. The list the recipe's first half tells the reader to
    read is the store that does name every stash, so the recipe takes the ordinal
    from it. Pinned by
    `tests/test_recover_worktree.py::test_the_advertised_selector_survives_a_later_stash`.
    """
    return RECOVERY_RECIPE_TEMPLATE.format(message=stash_message)


# ── Module-level constants ───────────────────────────────
# Template files for each task type. Every one renders from the same Jinja2
# context, declared once in `TaskHandler._build_evolution_prompt` below —
# there is no separate list of variables to keep in step (the enumeration
# that used to sit here named `{instance_id}, {host_name}, {uptime}`, all
# three retired on 2026-09-29).
TASK_TEMPLATES: dict[str, str] = {
    "evolution": "evolution_prompt.md",
    "paper": "paper_prompt.md",
    "open-source": "open_source_prompt.md",
    # The free form of the type above: `open-source` binds one task to one repository,
    # while `free-open-source` faces a workspace of clones and picks its own repository
    # from five levels of source (rant 2026-11-17T16:58:18, issue #2929). Registered here
    # like every other built-in type, so the validator accepts it and one table names
    # every template.
    "free-open-source": "free_open_source_prompt.md",
    "promote": "promote_prompt.md",
    "journal": "journal_prompt.md",
    "competition": "competition_prompt.md",
    "ios-app": "ios_app_prompt.md",
    "feishu": "feishu_prompt.md",
    "self-media": "self_media_prompt.md",
    # The judge's own round (`emrg/server/life_review.py`). Registered like every
    # other built-in type; the task *record* that runs it is the host's to add,
    # because a schedule spends tokens and that decision is not this table's.
    "life-review": "life_review_prompt.md",
}

# ── Task CRUD constants (rant 2026-08-12T18:23:15 P2) ─────────────
#
# 这条规则是**路径安全**规则，不是命名风格规则。任务名同时是文件名与会话 id：
# `~/.emrg/logs/task-runs/<name>.jsonl`、`<name>.heartbeat.json`、`~/.emrg/next-run/
# <name>.json`、会话 id `{name}`。所以它必须挡住分隔符、跳转、空格与
# 超长——那些会逃出目录或造出非法文件名。大小写不在其中。
#
# 原先只收小写，于是一条**已经在 tasks.yml 里**的记录被加载器每个 tick 拒绝：
# `OfficeCLI-opensource-task`（宿主照 agents.yml 里真实的项目名 `OfficeCLI` 命名）。
# 实测 2026-09-30：`~/.emrg/emrgd.log` 里同一条错误 3963 行，06:51:45 首发、11:19:11
# 仍在发，任务整上午一次没跑——而记录里仍写着 `enabled: true`，因为任务列表就是从
# 这个文件建的，一个被拒的任务看起来和正在跑的一模一样。同一处校验还挡着 CRUD 的
# `task_update`，所以宿主连「从 GUI 关掉它」都做不到。
#
# 「文件是唯一真源」意味着加载器不得拒绝自己文件里的内容——这正是本条被违反的方式。
# 模式只写一处，错误信息引用它，免得改了规则而信息仍在说旧规则。
TASK_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]*$"
TASK_NAME_RE = re.compile(TASK_NAME_PATTERN)
TASK_NAME_MAX = 32
MIN_INTERVAL = 60
DEFAULT_INTERVAL = 1800

# ── Scheduling windows (issue #2486) ─────────────────────────────────────────
#
# A task carries one frequency — `interval` — and that stays the only knob unless it
# states `schedule`: optional windows that answer with a different frequency while
# they are open. Inside a window, that window's `interval`; outside every window and
# between windows, the top-level one. Time is read with `datetime.now()` and nothing
# else — no timezone argument, no DST rule, no holiday table — so the windows follow
# the host's own clock, which is the clock the host works by.
#
#   schedule:
#     - days: mon-fri      # optional = every day; mon, mon-fri, mon,fri, fri-mon
#       from: "09:00"      # quoted: unquoted, YAML 1.1 reads 09:00 as a number
#       to: "18:00"        # 24:00 allowed; to must be later than from
#       interval: 900      # the frequency inside this window
#
# Two windows of the same day may not overlap: one instant cannot have two answers.
# `effective_interval` is the one producer of "how often, right now" — the heartbeat,
# the connection backoff, the wait and every reported row read it and none re-derives
# the rule. `seconds_to_next_boundary` is what keeps a long wait from sleeping through
# a window: a wait that would run past an edge is cut to it.
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WINDOW_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _minutes_to_hhmm(minutes: int) -> str:
    """`540` → `09:00` — the one spelling of a window edge inside a message."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _days_label(days) -> str:
    """A sorted `mon,tue` label for a set of weekday indices."""
    return ",".join(WEEKDAY_NAMES[day] for day in sorted(days))


def _parse_window_time(text) -> int | None:
    """`HH:MM` → minutes since midnight (`24:00` is 1440), or None when unparsable."""
    if not isinstance(text, str):
        return None
    match = _WINDOW_TIME_RE.match(text.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 24 or minute > 59:
        return None
    return hour * 60 + minute


def _parse_window_days(text) -> set[int] | None:
    """`mon`, `mon-fri`, `mon,fri`, `fri-mon` → weekday indices (0 = Monday), or None.

    Case and surrounding whitespace are irrelevant, and a range expands **around the
    ring**, so `fri-mon` is Fri, Sat, Sun, Mon. Absent or null means every day: a window
    naming no weekday is a time-of-day window, not a weekly one.
    """
    if text is None:
        return set(range(7))
    if not isinstance(text, str):
        return None
    days: set[int] = set()
    for part in text.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if "-" in part:
            first, _, last = part.partition("-")
            first, last = first.strip(), last.strip()
            if first not in WEEKDAY_NAMES or last not in WEEKDAY_NAMES:
                return None
            start, end = WEEKDAY_NAMES.index(first), WEEKDAY_NAMES.index(last)
            for step in range((end - start) % 7 + 1):
                days.add((start + step) % 7)
        else:
            if part not in WEEKDAY_NAMES:
                return None
            days.add(WEEKDAY_NAMES.index(part))
    return days or None


def _normalise_schedule(schedule) -> list[dict]:
    """The windows as parsed numbers; `[]` when the field is absent or unusable.

    Unusable is not an exception path here: `validate_schedule` is what refuses a bad
    window, and it runs in the loader (`validate_task_record`) and in both CRUD write
    paths, so a record that reaches the loop has already been accepted. A hand edit that
    slipped past every writer falls back to the top-level interval — a cadence that is
    wrong until the next wake is recoverable; a raise on the event loop is not.
    """
    if not isinstance(schedule, list):
        return []
    windows: list[dict] = []
    for entry in schedule:
        if not isinstance(entry, dict):
            return []
        days = _parse_window_days(entry.get("days"))
        start = _parse_window_time(entry.get("from"))
        end = _parse_window_time(entry.get("to"))
        interval = entry.get("interval")
        if days is None or start is None or end is None:
            return []
        if not isinstance(interval, int) or isinstance(interval, bool):
            return []
        windows.append({"days": days, "start": start, "end": end, "interval": interval})
    return windows


def validate_schedule(schedule) -> str | None:
    """Return why a `schedule` field cannot be run, or None when it is usable.

    The one validator for the field: the loader and the daemon's create/update path
    both call it, so a window means the same thing to the task that reads it and to the
    form that writes it. Every message names the value it refused and the shape it
    expects, because "invalid schedule" leaves a host with a file and no next step.
    """
    if schedule is None:
        return None
    if not isinstance(schedule, list):
        return f"schedule of type {type(schedule).__name__}, not a list of windows"
    if not schedule:
        return "an empty schedule list - drop the field for one frequency all day"
    parsed: list[dict] = []
    for index, entry in enumerate(schedule, 1):
        where = f"schedule window {index}"
        if not isinstance(entry, dict):
            return (
                f"{where} of type {type(entry).__name__}, not a mapping of "
                "days/from/to/interval"
            )
        days = _parse_window_days(entry.get("days"))
        if days is None:
            return (
                f"{where} has days {entry.get('days')!r} - expected weekdays such as "
                "`mon`, `mon-fri` or `mon,fri` (a range may wrap, e.g. `fri-mon`)"
            )
        start = _parse_window_time(entry.get("from"))
        if start is None:
            return (
                f"{where} has from {entry.get('from')!r} - expected `HH:MM` written as a "
                "quoted string (`\"09:00\"`; unquoted, YAML reads it as a number)"
            )
        end = _parse_window_time(entry.get("to"))
        if end is None:
            return (
                f"{where} has to {entry.get('to')!r} - expected `HH:MM` written as a "
                "quoted string, with 24:00 allowed"
            )
        if end <= start:
            return (
                f"{where} runs {_minutes_to_hhmm(start)}-{_minutes_to_hhmm(end)}, which "
                "does not move forward - a window crossing midnight is two windows"
            )
        interval = entry.get("interval")
        if not isinstance(interval, int) or isinstance(interval, bool) or interval < MIN_INTERVAL:
            return f"{where} has interval {interval!r} (must be an integer >= {MIN_INTERVAL})"
        parsed.append({"days": days, "start": start, "end": end, "interval": interval})
    for index, first in enumerate(parsed):
        for second in parsed[index + 1:]:
            shared = first["days"] & second["days"]
            if not shared:
                continue
            if first["start"] < second["end"] and second["start"] < first["end"]:
                return (
                    f"schedule windows overlap on {_days_label(shared)}: "
                    f"{_minutes_to_hhmm(first['start'])}-{_minutes_to_hhmm(first['end'])} "
                    f"and {_minutes_to_hhmm(second['start'])}-"
                    f"{_minutes_to_hhmm(second['end'])} - one instant cannot have two "
                    "frequencies"
                )
    return None


def schedule_window_at(schedule, now: datetime) -> dict | None:
    """The window `now` falls inside, or None when it falls outside every one."""
    minutes = now.hour * 60 + now.minute
    weekday = now.weekday()
    for window in _normalise_schedule(schedule):
        if weekday in window["days"] and window["start"] <= minutes < window["end"]:
            return window
    return None


def effective_interval(record: dict, now: datetime | None = None) -> int:
    """The frequency in force at `now` — the only place that answers it.

    Inside a window, that window's interval; outside every window and between windows,
    the record's top-level one. Without `schedule` the answer is the same at every
    instant, which is exactly the cadence a task had before windows existed.
    """
    now = now or datetime.now()
    window = schedule_window_at(record.get("schedule"), now)
    if window is None:
        return record.get("interval", DEFAULT_INTERVAL)
    return window["interval"]


def seconds_to_next_boundary(record: dict, now: datetime | None = None) -> float | None:
    """Seconds until the effective interval next changes, or None without windows.

    Every window edge — a start or an end, on every weekday that window names — is a
    boundary, and a wait that would run past one is cut to it: a three-hour weekend wait
    beginning at 06:59 must wake at 09:00 rather than sleep through the window it was
    about to enter. Strictly in the future, so waking at an edge recomputes under the
    frequency that edge selects instead of finding the same edge zero seconds away.
    """
    windows = _normalise_schedule(record.get("schedule"))
    if not windows:
        return None
    now = now or datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    soonest: datetime | None = None
    # Nine days reach every weekday at least once more, whichever day `now` falls on.
    for offset in range(9):
        day = midnight + timedelta(days=offset)
        weekday = day.weekday()
        for window in windows:
            if weekday not in window["days"]:
                continue
            for edge_minutes in (window["start"], window["end"]):
                edge = day + timedelta(minutes=edge_minutes)
                if edge > now and (soonest is None or edge < soonest):
                    soonest = edge
    if soonest is None:
        return None
    return (soonest - now).total_seconds()

# ── tasks.yml is the only source of truth (rant 2026-09-28T09:54:10) ──
#
# The host's principle, verbatim: 「tasks.yml 本身不做任何内存缓存。什么时候用，
# 什么时候直接读文件。读取时如果发现文件不在，则默认生成文件。写 tasks.yml 时，
# 不影响现有任务的执行。新增、修改、删除的任务可以自动发现并生效。」
#
# Measured at the time of the change: the whole file is 6,968 bytes / 95 lines and a
# full `read_text + yaml.safe_load` costs 1.593 ms — 0.08% duty cycle at the poll
# interval below. A cache buys nothing and costs four layers of consistency (a
# construct-time snapshot, a start-time cfg copy, a change signature, and an applier
# whose only means of applying a change was `coro.cancel()`), which is where every
# scheduling defect in this area came from. There are exactly three verbs now:
# `read_table` (the only reader), `write_table` (the only writer — it touches no
# memory and starts/stops nothing) and `reconcile` (the only way the live set moves).
TABLE_POLL_SECONDS = 2.0
#: How long a handler waits after finding the table unreadable. The same order of
#: magnitude as the poll above, and for the same product reason: this is "how long may
#: a broken table take to matter", not a new knob.
TABLE_RETRY_SECONDS = 30

#: The longest single wait a handler takes before it reads the wall clock again.
#:
#: The instant a task is due is a wall-clock reading while the wait that reaches it is
#: measured on the monotonic clock — `time.monotonic()` is `mach_absolute_time()` on
#: macOS — and that clock stands still while the machine is suspended. One wait for a
#: whole interval therefore makes the machine owe its sleep back as awake time: an
#: interval of two hours that spans a two-hour suspend waits almost two hours more
#: after the lid opens. Taken in slices, the machine wakes owing at most one slice,
#: because the first reading of the wall clock after the wake already sees the instant
#: passed. A slice only ever shortens the wait; what ends it is still the instant.
SLEEP_SLICE_SECONDS = 30.0

# ── The stall watchdog (rant 2026-09-29T15:52:43, requirement 5) ──
#
# A cycle that stops producing frames must not hold its slot forever. Measured
# 2026-09-27: a backgrounded bash call killed the whole turn, nothing was ever
# written to the socket again, and the handler sat in `recv` until the host
# restarted the daemon — `_cycle_running` stayed true, `_next_run_at` stayed
# None, and the heartbeat file kept ticking, so *nothing* about the task read as
# stuck. That is why the signal below is a frame and not the heartbeat: the
# heartbeat is this handler's own timer, written whether or not the cycle is
# alive.
#
# What is bounded here is a **stall** — how long the cycle has gone without a
# frame — never its **runtime**. A cycle may legitimately run for an hour; what
# it may not do is go silent for longer than the step it is in can justify.
# Two steps go silent by nature and their bounds differ by two orders of
# magnitude, which is why a single flat number cannot work:
#
#   * a streaming LLM round emits a `delta` frame every few hundred
#     milliseconds (`daemon.py`, `chat_stream` → `_broadcast`), so silence here
#     is already abnormal, and the prefill that precedes the first token is
#     minutes at worst — `_ROUND_SILENCE_SECONDS`;
#   * a tool call is silent for exactly as long as it runs, and the cycle
#     itself declares that bound in the `tool_start` frame's `timeout`
#     argument. Measured over this task's own history (all `timeout` values in
#     `history_2609*.jsonl` + `llm.jsonl`): the most common are 60s, 120s, 180s,
#     300s, 600s and 1800s, and the longest ever asked for is **3700s**. A flat
#     bound would therefore either fire during a legitimate 40-minute command or
#     be so high that it detects nothing an hour late.
#: Silence a cycle may produce with no tool call in flight.
_ROUND_SILENCE_SECONDS = 600.0
#: Added to a tool call's own declared `timeout`, so the bound fires on a stall
#: rather than on the tool merely finishing a moment late.
_TOOL_SILENCE_GRACE_SECONDS = 120.0
#: The `timeout` a tool call runs under when it declares none — `_as_timeout`'s
#: own default in `bash_tool_v2.py`, so the watchdog and the tool agree on what
#: "no timeout given" means.
_TOOL_SILENCE_DEFAULT_SECONDS = 30.0


def _tool_silence_seconds(arguments: object) -> float:
    """How long a tool call may legitimately silence the socket.

    Read from the call's own `timeout` argument, because the cycle has already
    said how long it expects this command to take; the watchdog only adds the
    grace that separates "still running" from "stopped reporting". A tool with
    no `timeout` argument is bounded by the tool layer's own default, so a
    non-bash call cannot buy an unbounded silence by omitting the field.
    """
    declared = None
    if isinstance(arguments, dict):
        declared = arguments.get("timeout")
    if isinstance(declared, bool) or declared is None:
        declared = _TOOL_SILENCE_DEFAULT_SECONDS
    try:
        # `_as_timeout` in the shell tool also reads a numeric string, so this
        # must not reject one the tool would honour.
        timeout = float(declared)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        timeout = _TOOL_SILENCE_DEFAULT_SECONDS
    if not (math.isfinite(timeout) and timeout > 0):
        # Not a bound at all — zero and below cannot bound anything (the shell tool
        # refuses such a value outright, so the call returns at once, and a tool that
        # accepted one would return just as fast), and an infinite one would disable
        # the watchdog while the tool waited just as long. Falling back keeps the rule
        # one sentence long ("a positive declared value, else the default") and always
        # yields a finite bound.
        timeout = _TOOL_SILENCE_DEFAULT_SECONDS
    return timeout + _TOOL_SILENCE_GRACE_SECONDS


def _silence_deadline(now: float, last_frame_at: float, tool_deadline: float | None) -> float:
    """The instant this cycle's silence stops being expected.

    `tool_deadline` is when an in-flight tool call's own declared `timeout`
    expires (`None` when no tool is running). The later of the two bounds wins,
    so a tool call that legitimately outlasts the round bound is not mistaken
    for a stall — and the caller subtracts `now` to get its wait, which is
    negative exactly when the bound has already passed.
    """
    return max(last_frame_at + _ROUND_SILENCE_SECONDS,
               tool_deadline if tool_deadline is not None else 0.0)


#: The table seeded when the file does not exist. `interval` is 600, not the 60 the
#: old self-heal hardcoded — 600 is what this host actually ran (`~/.emrg/global/tasks.yml`),
#: so the seed reproduces the working state rather than a third number.
DEFAULT_TASK_RECORD: dict = {
    "name": "emrg-task",
    "type": "evolution",
    "config": {"agent": "emrg"},
    "interval": 600,
    "enabled": True,
}


#: How often the judge's round is scheduled. Half an hour is the cadence the value's
#: own band vocabulary is written against ("this half hour" in the roster's prose),
#: and it is the interval the host's hand-written record used.
REVIEW_TASK_INTERVAL = 1800


def review_task_record() -> dict:
    """The record that puts the judge's round on a schedule.

    Every string it carries comes from the constant that owns it —
    ``LIFE_REVIEW_TASK_TYPE`` for both the name and the type, ``JUDGE_AGENT_NAME`` for
    the subject — so renaming the judge or the type moves this record with it. The
    name and the type are the same word deliberately: the type is what the gate asks
    for, and `name` is also this task's session id and log file name, so one word
    names it everywhere a reader looks.
    """
    return {
        "name": LIFE_REVIEW_TASK_TYPE,
        "type": LIFE_REVIEW_TASK_TYPE,
        "config": {"agent": JUDGE_AGENT_NAME},
        "interval": REVIEW_TASK_INTERVAL,
        "enabled": True,
    }


def _is_review_record(record: dict) -> bool:
    """Whether this record is the review task, under either of the two words it carries.

    **Name or type**, because both spellings describe a review round already on the
    schedule: a host who wrote ``name: judge-run`` with ``type: life-review`` has the
    round, and seeding a second record beside it would run the judge twice per window.
    Reading only the name would do that; reading only the type would miss a record the
    host named ``life-review`` and mistyped.

    `enabled: false` is such a record. Stopping the review is what that flag is for,
    and a stopped record is not an absent one.
    """
    return (record.get("name") == LIFE_REVIEW_TASK_TYPE
            or record.get("type") == LIFE_REVIEW_TASK_TYPE)



class TableUnreadable(Exception):
    """tasks.yml exists but could not be read as a list of task records.

    Raised, never swallowed into an empty list, because the two mean opposite things:
    "no tasks" retires every handler at its next cycle boundary, while "unreadable"
    must change nothing (see `reconcile`). A host editor's non-atomic save is the
    ordinary way this happens, so the wrong reading here stops every scheduled task.
    """


class _TaskTableDumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings as literal `|` blocks.

    `yaml.safe_dump` folds a multi-line `extra_prompt` into single-quoted, hard-wrapped
    lines — measured — so one GUI edit used to reflow the host's own `|` blocks in
    every record of the file, including the ones the edit did not touch.
    """


def _represent_multiline_str(dumper: yaml.SafeDumper, data: str):
    """Represent a string as a `|` literal block when it spans lines."""
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_TaskTableDumper.add_representer(str, _represent_multiline_str)


def _tasks_yml_path() -> Path:
    """The tasks.yml this process reads and writes."""
    return config_dir() / "tasks.yml"


def _refuse_non_regular(path: Path, opened: str) -> None:
    """Refuse a subject that is not a regular file, naming its kind (issue #2095).

    ``kind`` comes from the tool layer's path-taking reader
    (:func:`emrg.tools.base.non_regular_kind` — the one ``#2062``, ``#2076`` and the
    daemon's own readers share), and the refusal is
    :class:`emrg.memory.NotARegularFile`, which is an ``OSError`` naming the kind.

    Being an ``OSError`` is the point rather than an implementation detail: every call
    site in this module already answers a file it cannot read — a missing one, a
    corrupt one — from its own ``except``, so routing the refusal through that same
    class keeps each reader's contract exactly as written. The only behaviour that
    changes is that the answer *arrives*: measured 2026-10-11 (``cyc20261011-102355``)
    on ``171d90d0``, a FIFO at any of these subjects left the reader **not returned**
    under an 8 s cap, because an open is not a read — it waits at the open and raises
    nothing, so no handler can fire.
    """
    try:
        kind = non_regular_kind(path)
    except FileNotFoundError:
        # A path that does not exist yet is not a refusal: `read_table` seeds a missing
        # tasks.yml, and `_append_task_run` creates the JSONL it appends to. The `stat`
        # raising is the `FileNotFoundError` those callers already handle, and the check
        # is one syscall with no gap for the path to change in.
        return
    if kind:
        raise NotARegularFile(
            f"{path} is {kind}, not a regular file. This {opened} opens the path "
            f"directly, and opening it blocks until a peer appears — a FIFO waits for "
            f"a writer, a socket for a connection — so the call would never return, and "
            f"neither would the daemon, which runs every scheduler read **and write** "
            f"on its event loop."
        )


def _read_text(path: Path) -> str:
    """``path.read_text()`` after asking its kind (``_refuse_non_regular``)."""
    _refuse_non_regular(path, "reader")
    return path.read_text(encoding="utf-8")


def _open_text(path, mode: str):
    """``open(path, mode)`` after asking its kind (``_refuse_non_regular``).

    The write side blocks in the same place as the read side: opening a FIFO for
    writing waits for a reader, so a writer needs the same guard before its ``open``.
    """
    _refuse_non_regular(Path(path), "writer")
    return open(path, mode, encoding="utf-8")


def _write_text(path: Path, data: str) -> None:
    """``path.write_text(data)`` after asking its kind (``_refuse_non_regular``).

    The third of the three shapes an open takes, and the one that was left out.
    ``Path.write_text`` is ``open(path, "w")``, so it blocks on a FIFO exactly where the
    two above do — and the scheduler writes five paths that way (the custom template's
    temp file, the saturation flag, the heartbeat, the next-run slot, and the final
    summary), every one of them reached from the daemon's event loop.

    Measured 2026-10-11 (``cyc20261011-113605``) on this branch's own head ``a36eee38``
    — the commit whose body says "every site routed through them" — one child process per
    arm under an 8 s cap, driving each real writer with a ``mkfifo`` planted at its
    subject:

        _write_heartbeat         DID NOT RETURN within 8s
        _save_saturation_state   DID NOT RETURN within 8s
        _save_next_run_state     DID NOT RETURN within 8s
        _write_final_summary     DID NOT RETURN within 8s
        _write_custom_template   DID NOT RETURN within 8s

    ``_read_text`` and ``_open_text`` were the two the module was routed through; this is
    the third. A reader (or writer) that reaches its subject through ``Path``'s own
    convenience method is the shape that keeps being missed, so the census leg in
    ``tests/test_scheduler.py`` now asks it directly: no ``.write_text(`` may appear in
    this module outside this function.
    """
    _refuse_non_regular(path, "writer")
    path.write_text(data, encoding="utf-8")


#: The durable per-task execution record's extension. Rant 2026-08-19T20:50:36 (host Plan
#: B): every completed cycle is appended as one JSON object per line to
#: ``<logs>/task-runs/<task>.jsonl``, which is what replaced the ``evolution-*.json``
#: single-file archival whose writer was removed the same day (rant 2026-08-19T14:18:40,
#: commit ``e401246e`` — the same change that left its readers behind).
TASK_RUN_SUFFIX = ".jsonl"


def task_run_files(task_runs_dir: Path) -> list[Path]:
    """Every task-run file in the durable store, by name.

    A missing directory is no files rather than an error: a host that has not run a
    scheduled task yet has no store. The directory also holds ``<task>.heartbeat.json``
    — a liveness slot, not a record — which this suffix excludes by name.
    """
    try:
        return sorted(task_runs_dir.glob(f"*{TASK_RUN_SUFFIX}"))
    except OSError:
        return []


def read_task_run_records(path: Path) -> list[dict]:
    """Every record in one task-run file, oldest first, each naming its task.

    **One derivation of the durable task-run store**, shared by its readers: a handler
    restores its own file at init (:meth:`TaskHandler._load_task_runs`) and the daemon
    reports the instance's record from every file in the store
    (:meth:`EmrgServer._evolution_count` and the ``evolution_summary`` frame).

    Those two daemon readings used to walk ``<logs>/evolution-*.json`` instead — a
    directory whose writer was removed with the store it belonged to. Measured on this
    host, 2026-10-13 (``cyc20261013-080459``): that directory holds 27 files whose newest
    is ``evolution-2026-08-23T21-33-49``, while this store then held 699 records, the
    newest written that morning — and it keeps growing. So the "recent improvements" list
    could not show a cycle written after 2026-08-23, and the count's disk half answered
    27 — a number that reaches the reader whenever it is the larger of the two (a host
    whose tasks are all disabled, or a daemon whose scheduler is not up).

    Each returned dict is the JSONL line with ``task`` (the file's stem) added, so a
    reader walking several files can say which task ran without a second derivation of
    the name. A line that is not JSON is skipped one at a time — a torn line is a lost
    record, not a lost file — and a file whose kind is not a regular file is skipped
    whole, the rule the writers and the per-handler restore apply: a pipe at one of these
    names would block the daemon's event loop at the open. A missing file is no records.
    """
    records: list[dict] = []
    try:
        text = _read_text(path)
    except NotARegularFile as exc:
        logger.debug("task-run record %s skipped: %s", path.name, exc)
        return records
    except (OSError, ValueError):
        # A file that cannot be read is no records — `ValueError` because a decode
        # failure is one of the ways a read fails and is not an `OSError`.
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except (ValueError, TypeError):
            logger.warning("task-runs: skipping a corrupt line in %s", path)
            continue
        if isinstance(data, dict):
            records.append({**data, "task": path.stem})
    return records


def read_table(path: Path | None = None) -> list[dict]:
    """Read tasks.yml. The only reader in the codebase.

    - File missing ⇒ write the default table (the evolution task **and** the review
      task), then return it. This is a general rule and not an install step (host
      principle): deleting the file re-seeds both. The review record belongs here
      rather than to an install step for the same reason the other one does — a
      table this code writes is a table whose judge is scheduled.
    - Parse failure, or a root that is not a list ⇒ `TableUnreadable`. Never `[]`.
    - Otherwise the records exactly as written: keys not rewritten, order not changed,
      fields not filled in.
    """
    path = path or _tasks_yml_path()
    if not path.exists():
        table = [dict(DEFAULT_TASK_RECORD), review_task_record()]
        write_table(table, path)
        logger.info("TaskScheduler: %s was missing — seeded the default table", path)
        return table
    try:
        data = yaml.safe_load(_read_text(path))
    except (yaml.YAMLError, OSError) as exc:
        raise TableUnreadable(f"{path}: {exc}") from exc
    if data is None:
        raise TableUnreadable(f"{path}: empty document")
    if not isinstance(data, list):
        raise TableUnreadable(f"{path}: root is {type(data).__name__}, not a list")
    return [e for e in data if isinstance(e, dict)]


def write_table(records: list[dict], path: Path | None = None) -> None:
    """Replace tasks.yml atomically. The only writer in the codebase.

    It writes the file and does nothing else: no in-memory set is touched and no
    handler is started, stopped or cancelled. That is why "writing tasks.yml does not
    affect running tasks" is a property of the structure rather than a rule somebody
    has to remember.
    """
    path = path or _tasks_yml_path()
    atomic_write_yaml(records, path, prefix=".tasks_", dumper=_TaskTableDumper)


def ensure_review_task(path: Path | None = None) -> list[dict]:
    """Add the review task's record when the table holds none; change nothing else.

    Returns the table **as it now stands**, so a caller gets the read and the top-up
    as one answer instead of reading the file twice.

    The one write it can make appends a record, and only after a successful read: a
    table that cannot be read raises out of :func:`read_table` before anything here
    reaches the writer, so a damaged file is never replaced — and never replaced by an
    empty table, which would retire every task at its next wake. A record that is
    already there is returned exactly as written: this function adds, it never
    normalises, because a host's own `interval`, `enabled` and extra fields are the
    host's.

    Why the top-up lives here rather than in an install step: an install step runs
    once, at one version, and a host who missed that version would never be scheduled
    again. This is answered by the table's own contents at every reconcile, so it is
    the same rule for a fresh install, an upgrade, and a record deleted by hand.
    """
    path = path or _tasks_yml_path()
    table = read_table(path)
    if any(_is_review_record(r) for r in table):
        return table
    table = [*table, review_task_record()]
    write_table(table, path)
    logger.info("TaskScheduler: %s held no review record — seeded %r",
                path, LIFE_REVIEW_TASK_TYPE)
    return table


def migrate_task_config_keys(path: Path | None = None) -> int:
    """Move a task record's agent key from ``project`` to ``agent``, in place.

    Returns how many records this call rewrote, so a caller can say whether it did
    anything rather than guess.

    **One spelling, no compat read** (issue #2531). The resolution reads
    ``config.agent`` and only ``config.agent``: a tree that answered both spellings
    would keep alive exactly the ambiguity the rename exists to remove — every
    reader would again have to decide which of the two a given record meant. So the
    old key is not a fallback; it is moved, once, and then it is gone.

    **Called from the daemon's process entry and nowhere else.** The same separation
    `emrg.config.migrate_legacy_registry` uses, for the same reason: the test suite
    constructs schedulers and drives `load_and_start` against tables of its own, and
    a migration reachable from those paths would rewrite a host's live ``tasks.yml``
    under a daemon that is still reading the old key. The reader never writes —
    :func:`read_table` returns a record exactly as written, old key and all — which is
    the property ``test_scheduler.py`` pins.

    A record is rewritten at the key's own position, so every other key, its order and
    its value travel across unchanged. A record already carrying ``agent`` keeps it
    and loses the stale ``project`` rather than gaining a second value. A record with
    neither is untouched, a table that cannot be read is left exactly where it lies
    (the caller is starting up, and refusing to start over a table it could not parse
    would be a worse failure than the one it reports), and a file that does not exist
    is not created — this moves an existing table, it never seeds one.
    """
    path = path or _tasks_yml_path()
    if not path.exists():
        return 0
    try:
        records = read_table(path)
    except TableUnreadable as exc:
        logger.warning("TaskScheduler: %s not migrated — %s", path, exc)
        return 0
    changed = 0
    for record in records:
        cfg = record.get("config")
        if not isinstance(cfg, dict) or "project" not in cfg:
            continue
        moved: dict = {}
        for key, value in cfg.items():
            if key == "project":
                if "agent" not in cfg:
                    moved["agent"] = value
                continue
            moved[key] = value
        record["config"] = moved
        changed += 1
    if changed:
        write_table(records, path)
        logger.info(
            "TaskScheduler: %s migrated — %d task record(s) moved to config.agent",
            path, changed,
        )
    return changed


def _template_task_context(config: dict, record: dict) -> dict:
    """The ``task`` mapping the prompt templates render against.

    ``task`` is the record's ``config``: every name a template reads there —
    ``extra_prompt``, ``agent``, ``role``, ``author_id``, ``keywords``, ``platform`` —
    lives under ``config:`` in tasks.yml.

    ``extra_prompt`` is **also honoured at the record's top level**, which is the position
    this module's schema comment advertised beside ``sandbox`` until 2026-10-11. A file that
    used that position lost the whole section in silence: the templates read
    ``{% if task.extra_prompt %}`` under ``jinja2.Undefined``, so a name that is not in the
    context renders as the empty string, the condition takes the false branch, and the
    heading and body both disappear — no error, no warning, no log line. Measured
    2026-10-11 (``cyc20261011-193407``) through the real builder: a record carrying
    ``extra_prompt`` at its top level rendered **without** it; the same value under
    ``config`` rendered with it.

    The host reported the cost of that silence (rant 2026-10-11T11:23:55): the ``promote``
    task's 4601-char ``extra_prompt`` and the ``competition`` task's 3042-char one sat at the
    top level without ever entering a prompt, and one competition round was spent
    diagnosing the missing section instead of doing its work. The feedback the host asks
    for first is not leniency but **audibility** — so the losing copy is named in a warning
    here rather than dropped quietly.

    Precedence, when a record carries both: ``config`` wins. It is the canonical home — the
    whole ``task`` namespace comes from it, and the design that introduced ``extra_prompt``
    (PR #964) renders ``task`` *as* the config — so the fallback exists for the file that
    was written against the old comment, not to make the top level a second equal spelling.
    ``sandbox`` resolves the other way round (``_resolve_sandbox`` prefers the record-level
    value); the asymmetry is deliberate and stated in both docstrings, because the two
    fields have different canonical homes.

    Blank counts as absent on both sides: ``{% if task.extra_prompt %}`` renders nothing for
    ``""``, so a blank copy is not a value anyone can lose by falling back.

    The rule this leaves is one-sided and deliberate: **the top-level copy is never dropped
    silently** — either it renders, or it is named in a warning (because ``config`` also
    supplies one, or because it is not a string the templates can interpolate). A malformed
    ``config.extra_prompt`` beside a usable top-level one is the one case left unwarned, since
    the value the file meant does render.
    """
    task = dict(config)
    top = record.get("extra_prompt")

    def usable(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())

    if usable(top):
        if usable(task.get("extra_prompt")):
            logger.warning(
                "task %r carries extra_prompt both under config: and at its top level — "
                "config: wins and the top-level copy (%d chars) is ignored; keep one",
                record.get("name"), len(top),
            )
        else:
            task["extra_prompt"] = top
    elif top is not None:
        # Present at the top level, and not a non-blank string: it renders nothing whether or
        # not `config` supplies one. Warned here rather than skipped, because "nothing renders
        # it" is the same silent loss this function exists to end — a `{% if %}` over a value
        # the templates cannot interpolate is not a value anyone can see going missing.
        logger.warning(
            "task %r has a top-level extra_prompt of type %s — the templates interpolate a "
            "non-blank string, so this one renders nothing; move it under config: as text",
            record.get("name"), type(top).__name__,
        )
    return task


def validate_task_record(record: dict) -> str | None:
    """Return why a record cannot be run, or None when it is usable.

    One function for both the loader and the CRUD path. They used to differ, and the
    difference was a live defect: the IPC side rejected an unknown `type`, while the
    loader fell back to `evolution_prompt.md` in silence, so a typo in a hand-edited
    file ran the evolution prompt for a task that meant something else.
    """
    if not isinstance(record, dict):
        return f"record is {type(record).__name__}, not a mapping"
    name = record.get("name")
    if not isinstance(name, str) or not name or not TASK_NAME_RE.match(name):
        return f"invalid or missing name {name!r}"
    if len(name) > TASK_NAME_MAX:
        return f"name {name!r} is longer than {TASK_NAME_MAX} chars"
    task_type = record.get("type")
    if not isinstance(task_type, str) or not task_type:
        return f"task {name!r} has no type"
    if task_type not in TASK_TEMPLATES and task_type not in _custom_templates():
        return f"task {name!r} has unknown type {task_type!r} (not builtin, no custom template)"
    interval = record.get("interval", DEFAULT_INTERVAL)
    if not isinstance(interval, int) or isinstance(interval, bool) or interval < MIN_INTERVAL:
        return f"task {name!r} has interval {interval!r} (must be an integer >= {MIN_INTERVAL})"
    schedule_error = validate_schedule(record.get("schedule"))
    if schedule_error:
        return f"task {name!r} has {schedule_error}"
    when_error = validate_when(record.get("when"))
    if when_error:
        return f"task {name!r} has {when_error}"
    cfg = record.get("config")
    if cfg is not None and not isinstance(cfg, dict):
        return f"task {name!r} has config of type {type(cfg).__name__}, not a mapping"
    return None


def _task_templates_dir() -> Path:
    """Directory holding user-defined task type templates."""
    return config_dir() / "task-templates"


def _custom_templates() -> list[str]:
    """Names of user-defined task types (sorted, *.md basenames)."""
    d = _task_templates_dir()
    if not d.is_dir():
        return []
    try:
        return sorted(p.stem for p in d.glob("*.md"))
    except OSError:
        return []


def _read_custom_template(name: str) -> str | None:
    """Read a user template's prompt text; None if missing."""
    p = _task_templates_dir() / f"{name}.md"
    try:
        if p.exists():
            return _read_text(p)
    except OSError:
        pass
    return None


def _write_custom_template(name: str, prompt: str) -> None:
    """Atomically write a user template."""
    d = _task_templates_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}.md"
    tmp = p.with_suffix(".md.tmp")
    _write_text(tmp, prompt)
    tmp.replace(p)


def _delete_custom_template(name: str) -> None:
    p = _task_templates_dir() / f"{name}.md"
    try:
        p.unlink()
    except OSError:
        pass


def _resolve_task_template(task_type: str) -> Path:
    """Resolve the prompt template for a task type.

    Built-in TASK_TEMPLATES take priority; custom task types (rant
    2026-08-12T18:14:46 P2) fall back to a user template in
    ``~/.emrg/global/task-templates/<type>.md``, then to the generic
    evolution prompt. Pure helper so P2 can unit-test lookup without
    a scheduler instance.
    """
    builtin = TASK_TEMPLATES.get(task_type)
    if builtin:
        return Path(__file__).parent / builtin
    user_tpl = config_dir() / "task-templates" / f"{task_type}.md"
    if user_tpl.exists():
        return user_tpl
    return Path(__file__).parent / "evolution_prompt.md"


def _resolve_agent_path(name: str) -> str | None:
    """Resolve an agent name to its path from the register.

    The register is opened through :func:`emrg.config.register_for_reading`, so a
    host whose file is still at the pre-rename name resolves here instead of
    answering `None` (#2545).
    """
    register = register_for_reading(config_dir())
    if not register.exists():
        return None
    try:
        data = yaml.safe_load(_read_text(register))
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, list):
        return None
    for entry in data:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry.get("path")
    return None


def _load_agent_config(name: str, source_dir: str) -> dict:
    """Return the full register entry matching the current agent.

    Matches by ``name`` first, then by ``path`` against ``source_dir``.
    Returns an empty dict when no match is found. Custom fields added by
    the user in agents.yml are preserved, so templates can reference
    them via ``{{ agent.<field> }}`` without code changes.
    """
    register = register_for_reading(config_dir())
    if not register.exists():
        return {}
    try:
        data = yaml.safe_load(_read_text(register))
    except (yaml.YAMLError, OSError):
        return {}
    if not isinstance(data, list):
        return {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        if name and entry.get("name") == name:
            return entry
        if source_dir and entry.get("path") == source_dir:
            return entry
    return {}


def evolution_context(
    *,
    instance_id: str,
    host_name: str,
    repo_url: str,
    local_source: str,
    owner: str,
    repo: str,
    source_dir: str,
    session_id: str,
    task: dict,
    agent: dict,
    life_roster: str = "",
    now: datetime | None = None,
) -> dict:
    """The one definition of the context a prompt template is rendered with.

    ``_build_evolution_prompt`` renders with this and nothing else, and a test that
    renders a built-in template starts from it too. A second, hand-written copy of
    this mapping is a second reader of the same template, and the copies drift
    silently: `jinja2.Undefined` renders an omitted name as the empty string, so
    "the template renders" is measured against a context no round ever supplies.

    That drift was measured, not assumed (issue #2752): of the twenty-three render
    contexts written into `tests/test_scheduler.py`, nineteen still passed
    `git_path` / `gh_path` — retired here on 2026-09-29 and read by no built-in
    template — while only four passed `current_time_human`, which every cycle
    supplies. A name added to this function could not redden one of those copies,
    and a name retired from it reddened nothing either.

    The instant is taken once so `timestamp` and `current_time_human` cannot
    disagree, which two calls to `datetime.now()` allowed across a second boundary.
    """
    stamp = now or datetime.now()
    return {
        "instance_id": instance_id,
        "host_name": host_name,
        "repo_url": repo_url,
        "local_source": local_source,
        "owner": owner,
        "repo": repo,
        "source_dir": source_dir,
        "session_id": session_id,
        "timestamp": stamp.strftime("%Y%m%d-%H%M%S"),
        "current_time_human": stamp.strftime("%Y-%m-%d %H:%M"),
        "task": task,
        "agent": agent,
        # `life_roster` is the one name only the judge's template reads. It is stated
        # here rather than passed as an extra variable for the reason this function
        # exists: a template name supplied by a second, hand-written mapping is the
        # drift measured in issue #2752.
        "life_roster": life_roster,
    }


# ── TaskHandler ────────────────────────────────────────────


class TaskHandler:
    """Self-contained evolution loop for one agent (or emrg itself).

    Each handler runs its own while+sleep(interval) coroutine,
    independent of all other handlers.

    **A handler holds a name and nothing that can go stale** (rant 2026-09-28T09:54:10).
    It used to be constructed from the task's cfg — type, interval, config, agent
    path, owner/repo, template path, sandbox — and kept all of it, which is why editing
    `extra_prompt` in tasks.yml had no effect until a daemon restart, and why the only
    way to apply a config change was to cancel and rebuild the handler mid-cycle.

    It now reads its own record out of tasks.yml at the top of every cycle
    (`_read_own_record`) and derives everything from *that*. A configuration change is
    therefore not an event this class has to be told about: the next cycle simply reads
    the new values. See `_apply_record` for the derived set.
    """

    EMRG_REPO_URL = "https://github.com/argszero/emrg.git"
    OWNER = "argszero"
    REPO = "emrg"

    #: The roster this round is about, rendered for the judge's template. Empty for
    #: every type but `life-review`, whose gate fills it after admitting a round —
    #: a class-level default rather than a constructor field, because a handler that
    #: has not run a review yet is the same handler as one that never will.
    _life_roster_text: str = ""

    def __init__(
        self,
        name: str,
        identity: InstanceIdentity,
    ) -> None:
        self.name = name
        self.identity = identity
        #: The record this handler is currently running under. Empty until the first
        #: cycle reads the table; every cfg-derived value below reads it, so a handler
        #: that has never run a cycle falls back to the defaults rather than to a
        #: snapshot taken before anything existed.
        self._task: dict = {}
        self._derived: dict = {}
        #: The table to read, injected by the TaskScheduler so a test that points the
        #: scheduler at a tmp path points its handlers at the same file. Plumbing, not
        #: configuration: it says *where* the truth is, never what it says.
        self._tasks_file: Path | None = None
        # Rant 2026-08-19T10:18:44: per-task logger — LoggerAdapter injects a
        # `task` extra; the daemon's custom Formatter renders it as a dedicated
        # [task] column in emrgd.log (scheduler lines are otherwise hard to
        # tell apart when several tasks interleave). TaskScheduler-level logs
        # keep the module logger (no task extra → "-" column).
        self._logger = logging.LoggerAdapter(logger, {"task": self.name})
        self._running = False
        self._cycle_start_time: float | None = None  # per-cycle start (rant 2026-08-22T07:18:35 elapsed display)
        self._trigger_event = asyncio.Event()
        self._cycle_running = False
        self._next_run_at: float | None = None
        self._logs_dir = config_dir() / "logs"
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        self.evolutions: list[EvolutionLog] = []
        # Rant 2026-08-19T20:50:36 (host Plan B): execution records persist to
        # disk (~/.emrg/logs/task-runs/<task>.jsonl, append-only JSONL) so the
        # GUI task recent-runs survive daemon restarts. In-memory
        # self.evolutions stays the primary source (status() reads it); the
        # JSONL is a durable copy restored on init (bounded to the last N).
        self._task_runs_dir = self._logs_dir / "task-runs"
        self._task_runs_file = self._task_runs_dir / f"{self.name}.jsonl"
        restored = self._load_task_runs()
        if restored:
            self.evolutions = restored

        # ── Cycle progress heartbeat (rant 2026-08-25T09:25:32 ③) ──
        # While a cycle is running, periodic + event-driven writes to
        # <task>.heartbeat.json persist how far the cycle got (tool_count /
        # timestamps). A daemon killed mid-cycle leaves the file with
        # status=running — the next start reports exactly where the
        # previous cycle was interrupted, so silent-death incidents become
        # diagnosable (8-24 20:40 R46 / 8-25 02:00 emrg-task 01:26 lessons).
        # The `round` field this payload used to carry is gone (rant
        # 2026-09-27T19:45:54, item 3): measured, no frame the daemon sends has
        # ever carried a `round` key, so it was written as 0 for every cycle and
        # the report it fed read "interrupted at round 0" — necessarily false.
        # `tool_count` is the progress measure that actually moves, because it is
        # written on each tool frame.
        self._heartbeat_file = self._task_runs_dir / f"{self.name}.heartbeat.json"
        self._cycle_progress: dict = {
            "cycle_started_at": None,
            "tool_count": 0,
        }
        self._report_interrupted_cycle()

        # ── Saturation — slow down, never stop (rant 2026-08-09T09:35:55) ──
        # Rant 2026-08-20T10:58:55 (host design-finalized): the empty-cycle
        # counter / slowdown-vote / threshold machinery is DELETED. Slowdown
        # is decided solely by the agent's vibe-check recommend_slowdown:
        #   - true  → _slowdown_active=True  → next run at heartbeat interval
        #   - false → _slowdown_active=False → back to normal interval
        #   - vibe unavailable / truncated / aborted → state unchanged
        #   - Manual trigger (/trigger) → _slowdown_active=False (host
        #     manually paying attention = back to high frequency) + persist
        # heartbeat = max(interval, min(interval*8, 8h)) — 60s task → 8min
        #
        # The flag is persisted to disk (~/.emrg/saturation/<task>.json) so
        # it survives daemon restarts.
        # G129: 连续连接失败告警阈值——达到后升级为 ERROR（防静默吞掉，
        # rant 2026-08-09T08:03:46：GUI 测试覆盖真实 emrgd.token 致 10h 连不上）。
        self._CONNECT_FAIL_ALERT = 3
        self._connect_failures = 0
        self._saturation_dir = config_dir() / "saturation"
        self._saturation_dir.mkdir(parents=True, exist_ok=True)
        self._saturation_file = self._saturation_dir / f"{self.name}.json"
        self._slowdown_active = False
        self._slowdown_active = self._load_saturation_state()

        # ── Next-run persistence (rant 2026-08-25T09:25:32 ④) ──
        # The scheduled next-run time is persisted to
        # ~/.emrg/next-run/<task>.json so a daemon restart does not reset the
        # schedule: the handler resumes at the original slot (only ever
        # shortens the wait, never extends; a slot that passed during downtime
        # runs immediately instead of waiting a fresh full interval).
        self._next_run_dir = config_dir() / "next-run"
        self._next_run_file = self._next_run_dir / f"{self.name}.json"
        self._resume_next_run_at: float | None = self._load_next_run_state()

        # ── `when` watermarks (issue #2592) ──
        # ~/.emrg/wake-state/<task>.json holds what a condition has already seen —
        # when each was last consulted, and the Feishu message ids already woken on.
        # It is written by `emrg.server.wake`, not here: this class only says where the
        # file lives, the way `_tasks_file` says where the truth lives and not what it
        # says. Created on first write, because a task with no `when` writes nothing.
        self._wake_state_dir = config_dir() / "wake-state"

    # ── The record this handler runs under (rant 2026-09-28T09:54:10) ──

    def _read_own_record(self) -> dict | None:
        """This task's record from tasks.yml, or None when it is gone or disabled.

        Raises `TableUnreadable` upward: a table that cannot be read is not a table
        that lost this task, and only the caller knows which of the two it is holding.
        """
        table = read_table(self._tasks_file)
        for record in table:
            if record.get("name") != self.name:
                continue
            problem = validate_task_record(record)
            if problem:
                self._logger.error(
                    "TaskHandler[%s]: record is not usable (%s) — not running",
                    self.name, problem,
                )
                return None
            return record
        return None

    def _apply_record(self, record: dict) -> None:
        """Derive everything this cycle needs from `record`.

        Called once per cycle with the record read at that moment — which is what makes
        a hand edit take effect at the next cycle boundary with nothing to invalidate:
        there is no cached copy to compare against, so there is no comparison to get
        wrong. The rules are unchanged from when the same values were computed in
        `__init__`; only their input has moved (construction argument → this cycle's
        record).
        """
        self._task = dict(record)
        cfg = record.get("config") if isinstance(record.get("config"), dict) else {}
        # Resolve agent path from config (new schema) or fall back to
        # config.path for backward-compat with old tasks.yml entries.
        agent_name = cfg.get("agent", "")
        path = _resolve_agent_path(agent_name) if agent_name else cfg.get("path", "")
        # Derive owner/repo/git from config override → path git remote → defaults.
        # (rant 2026-08-19T14:20:52: workspace self-heal deleted — these fields
        # remain for prompt context {repo}/{owner} and task-config resolution;
        # the agent manages its own git workspace via tools.)
        repo_spec = _detect_git_remote(path) if path else ""
        cfg_owner = cfg.get("owner")
        cfg_repo = cfg.get("repo")
        if cfg_owner and cfg_repo:
            owner, repo = cfg_owner, cfg_repo
            repo_url = f"https://github.com/{owner}/{repo}.git"
            repo_configured = True
        elif repo_spec and "/" in repo_spec:
            owner, repo = repo_spec.split("/", 1)
            repo_url = f"https://github.com/{owner}/{repo}.git"
            repo_configured = True
        else:
            owner, repo = self.OWNER, self.REPO
            repo_url = self.EMRG_REPO_URL
            repo_configured = agent_name == "emrg"
        sandbox = self._resolve_sandbox(cfg, record.get("sandbox"))
        self._derived = {
            "config": cfg,
            "agent_name": agent_name,
            "agent_path": path or self.name,  # default to name for emrg itself
            "owner": owner,
            "repo": repo,
            "repo_url": repo_url,
            "repo_configured": repo_configured,
            "session_id": self.name,
            "source_dir": path or self.name,
            "sandbox": sandbox,
            # The template follows the record's type, so changing a task's type in
            # tasks.yml switches its prompt at the next cycle (design §4).
            "template_path": _resolve_task_template(record.get("type", "evolution")),
        }

    # The derived set, read exactly as the old attributes were read. Each falls back
    # to a live default — never to a snapshot — so a handler that has not yet read a
    # record still answers coherently (a test constructing one, a status() call
    # before the first cycle).
    @property
    def _config(self) -> dict:
        return self._derived.get("config", {})

    @property
    def interval(self) -> int:
        return self._task.get("interval", DEFAULT_INTERVAL)

    @property
    def _agent_name(self) -> str:
        return self._derived.get("agent_name", "")

    @property
    def agent_path(self) -> str:
        return self._derived.get("agent_path", self.name)

    @property
    def _owner(self) -> str:
        return self._derived.get("owner", self.OWNER)

    @property
    def _repo(self) -> str:
        return self._derived.get("repo", self.REPO)

    @property
    def _repo_url(self) -> str:
        return self._derived.get("repo_url", self.EMRG_REPO_URL)

    @property
    def _repo_configured(self) -> bool:
        return bool(self._derived.get("repo_configured", False))

    @property
    def _session_id(self) -> str:
        return self._derived.get("session_id", self.name)

    @property
    def _source_dir(self) -> str:
        return self._derived.get("source_dir", self.name)

    @property
    def _sandbox(self) -> str:
        return self._derived.get("sandbox", "workspace-write")

    @property
    def _template_path(self) -> Path:
        return self._derived.get(
            "template_path", Path(__file__).parent / "evolution_prompt.md"
        )

    @staticmethod
    def _resolve_sandbox(config: dict, explicit: str | None) -> str:
        """Effective bash sandbox tier for a task.

        Rant 2026-08-20T18:05:20: unified rule — configured value wins,
        otherwise ``"workspace-write"``. No task-name builtin defaults
        (emrg-task/opensource special cases removed), no implicit
        danger-full-access fallback. Invalid values fall through to the
        default rather than breaking the task.
        """
        for cand in (explicit, config.get("sandbox")):
            if cand in SANDBOX_MODES:
                return cand
        return "workspace-write"

    def _exclude_own_runtime_dir(self) -> None:
        """Let the repository this task works in ignore this instance's own runtime data.

        EMRG writes ``.emrg/`` (sessions, memory, the client log) into the
        directories it works in. Where that directory is *in* a git repository —
        an open-source task's clone is the case that cost 38 consecutive
        read-only cycles (rant 2026-09-21T10:12:01) — the dirt is EMRG's own and
        must not be read as the host's uncommitted work.

        The entry goes in the repository's *local* ``.git/info/exclude``: per-clone,
        never committed, and never the upstream ``.gitignore``, which belongs to the
        agent's maintainers. Both halves are asked of git rather than derived from
        the path (``repo_scope`` / ``ensure_local_exclude``), because "is this
        directory the root of a checkout?" is not the question: a task directory one
        level down has no ``<dir>/.git`` and still writes its runtime data *inside* a
        repository (community issue #1507). Idempotent and silent by design — a
        failure here (no git, a read-only git dir) must never stop a cycle, and the
        probe below still answers for itself.
        """
        source_dir = str(self._source_dir)
        # The dirty-tree probe below reads the same scope and fails open on it, so
        # there is no tree to protect when the directory is in no repository — and
        # no git call is worth making for it beyond the one that answered that.
        if repo_scope(source_dir) is None:
            return
        status = ensure_local_exclude(source_dir)
        if status == "added":
            self._logger.warning(
                "TaskHandler[%s]: %s now ignores EMRG's own runtime directory "
                "(.git/info/exclude, local and uncommitted) — a dirty tree "
                "holding only this instance's bookkeeping is not the host's "
                "work (rant 2026-09-21T10:12:01)",
                self.name, source_dir,
            )
        elif status.startswith("error"):
            self._logger.warning(
                "TaskHandler[%s]: could not write the local exclude for %s "
                "(%s) — the dirty-tree probe answers for the tree as it is",
                self.name, source_dir, status,
            )

    @staticmethod
    def _is_dirty_tree_sync(source_dir: str) -> bool:
        """Sync core of the dirty-tree probe (community issue #979).

        Local ``subprocess`` import on purpose: the module must keep its
        no-subprocess attribute invariant (rant 2026-08-19T14:20:52 — the
        self-heal git machinery was deleted). Run via ``asyncio.to_thread``
        so the event loop is never blocked by the git call.

        Fail-open by design: a directory in no repository, or a failing git call,
        returns False — there is no uncommitted state to protect, and the guard
        itself must never block a cycle.

        **The directory is judged where the task may write, not where the repository
        ends.** Asking git for the root (`repo_scope`) answers "is this directory in a
        tree?" — the question a `.git` marker test cannot answer, since the marker is
        absent for every directory that is not a root, and returned False for a task
        directory whose own `git status` listed the work it was about to be allowed to
        remove (community issue #1507). The reading is then limited to that directory
        (`-- <prefix>`), because dirt elsewhere in the repository is work this task
        cannot reach: its writes are confined to its workspace by the sandbox, so a
        verdict over the parent's tree would hold a cycle read-only — and hand the
        recovery below a repo-wide stash — for somebody else's work. A task directory
        *at* the root passes no pathspec at all, so its reading is byte-identical to
        what it was.
        """
        import subprocess as _sp  # noqa: PLC0415 — local import keeps the module invariant

        scope = repo_scope(source_dir)
        if scope is None:
            return False
        root, prefix = scope
        spec = [] if not prefix else ["--", prefix]
        try:
            out = _sp.run(
                ["git", "-C", root, "status", "--porcelain", *spec],
                capture_output=True, text=True, timeout=10,
                # Paths, not console output: `git status` emits UTF-8 filenames.
                # Default `core.quotePath=true` escapes non-ASCII to ASCII octal
                # (`"\345\233\276..."`), which hid this - a host with
                # `core.quotePath=false` gets the raw UTF-8 bytes, and an
                # unpinned decode mojibakes them under a non-UTF-8 locale
                # (measured with a CJK filename under GBK: 0x9365/0x5267/0x5896
                # instead of 0x56fe/0x7247). The dirty/clean verdict only needs
                # "any output?", but a corrupt decode of a command-line reader is
                # the same class the sibling `ps` readers were pinned for.
                encoding="utf-8", errors="replace",
            )
        except (OSError, _sp.SubprocessError):
            return False
        return bool(out.stdout.strip()) if out.returncode == 0 else False

    @staticmethod
    def _dirty_tree_would_lose_work_sync(source_dir: str) -> tuple[bool, str]:
        """Whether discarding the working tree could lose content found nowhere else.

        The question the guard actually needs (host directive 2026-09-16, issue
        #1237): *would anything be lost?* — not *is the tree dirty?*. Those differ,
        and the difference cost 33 consecutive zero-commit cycles: a tree can be
        "dirty" because two files carry bytes that upstream's own commit already
        holds, and forcing such a cycle read-only protects nothing while disabling
        the git verbs it would need to converge the tree itself.

        Answers ``(True, why)`` when the dirt is **unique** — the caller must then
        keep the cycle read-only — and ``(False, why)`` when every listed change is
        already recoverable from a commit git holds, so discarding it loses nothing.
        Read-only operations only, so it runs under the tier it is deciding about.

        The criterion, per ``git status --porcelain -z`` entry — the ``-z`` form on
        purpose, because the plain one **quotes** a path that needs it and every
        comparison below is about a *path* (see the note at the call site):

        * ``??`` untracked is unique **unless its content is already in ``HEAD``
          under the same path** (issue #1277) — the ``git rm --cached f`` shape,
          where ``f`` is unchanged so discarding it restores exactly what ``HEAD``
          holds. Measured against ``HEAD`` only, and path-exact: a match in another
          ref alone, or a blob with the same bytes at another path, is not
          evidence that this file is a re-checkout. The other shapes on this line —
          a staged addition, a conflict, a rename — stay unique unconditionally;
        * a **deletion** loses nothing (discarding restores the blob from ``HEAD``);
        * a **modification** is recoverable when its blob is **already published at
          that path somewhere git can reach it** — ``HEAD``, the upstream tip, or the
          tip of any other ref the repository holds (issue #1338). The criterion used
          to ask only the first two, and the third is where a cycle's own dirt usually
          lives: the diff it just pushed sits at ``refs/remotes/origin/<branch>`` (or a
          ``refs/cdrain/prNNNN`` tip) while the criterion called it unique and pinned
          the next cycle read-only. That claim was measured against the workspace
          (2026-09-17): four staged files, their bytes byte-identical to the head of the
          branch that had been pushed, and no remedy available — the recovery refuses
          on the same criterion, the landing-tree route needs `git worktree add`, and
          refreshing needs `git merge` + `git push`, all three refused at read-only;
        * a **staged** change is measured on the index side as well, because the
          worktree cannot evidence it: in ``MM`` (staged, then the worktree copy
          reverted to ``HEAD``) the worktree blob *is* ``HEAD``'s, and in ``MD``
          (staged, then the worktree copy removed) there is no worktree blob at all.
          Measured before this clause existed: both answered "recoverable" while
          `git log --all --find-object` found the staged blob in **no commit**, so
          the tier was released over content a plain `git stash pop` then dropped as
          an unreferenced object. Content must now be published on *both* sides before
          the tier is released;
        * a commit that exists in **no ref other than this checkout's own two
          self-references** is unique: it is work kept nowhere else, so it forces
          ``read-only``. The reason is *not* the recovery - that is a stash, which is
          indifferent to commits (measured: a recovery leaves ``HEAD`` at the same
          sha) - but the cycle's own write access, which could reset the branch away.
          The clause asked ``upstream..HEAD`` until issue #1338, which counts a branch
          already pushed to ``refs/remotes/origin/<branch>`` as ahead, so a cycle whose
          every byte was published stayed read-only; that is the same deadlock the blob
          clause above was widened for, arriving by a second route;

        Fail-closed throughout: an unreadable status, an unreadable file, a batch
        read whose answers do not line up with its questions, an unreadable ``HEAD``,
        or no ref to compare against at all answer *unique*, i.e. exactly the
        pre-existing read-only behaviour. Only a positive, complete measurement of
        "recoverable" ever releases the tier. The widened clause keeps that direction
        by asking only for **tips**: a blob recorded at this path in an *older* commit
        of some branch is still counted unique even though `git log --all
        --find-object` would find it — the safe side, and the reason the release
        message names the ref it matched rather than claiming the bytes are nowhere.
        """
        import subprocess as _sp  # noqa: PLC0415 — local import keeps the module invariant

        # The same scope the probe reads, for the same reason (issue #1507): paths are
        # resolved *from the repository root* (`hash-object -- <path>`, `HEAD:<path>`,
        # `ls-files -s -- <path>`) so the reading is taken from the root, and limited to
        # the directory the guard was pointed at — the only place the task can write, and
        # therefore the only place whose loss is this guard's business. At the root the
        # pathspec is absent and every call is what it was.
        scope = repo_scope(source_dir)
        if scope is None:
            return False, "not in a git repository, so there is no tree to lose"
        root, prefix = scope
        spec = [] if not prefix else ["--", prefix]

        def git(*args: str, stdin: str | None = None):
            return _sp.run(
                ["git", "-C", root, *args],
                # `None` is the inherited stdin every other call here has always had;
                # only the one batched read below passes a spec list (`cat-file
                # --batch-check` takes its questions on stdin, which is what makes one
                # process per *path* possible instead of one per ref).
                input=stdin,
                capture_output=True, text=True, timeout=10,
                # Paths, not console output — same pinning as the sibling probe.
                encoding="utf-8", errors="replace",
            )

        # `-z` is not a formatting preference, it is what makes the paths in here the
        # *paths*. The v1 short format **quotes** any path that needs it — a space, a
        # quote, a backslash, or any byte > 0x7f under the default `core.quotePath=true`
        # — so `"a b.txt"` and `"\346\226\207\346\241\243.txt"` arrived with literal
        # quote characters in them, and every comparison below (`hash-object -- <path>`,
        # `HEAD:<path>`, `<upstream>:<path>`, `ls-files -s -- <path>`) was asked about a
        # name that cannot resolve. Measured before this line existed: the ` M` geometry
        # whose bytes are the upstream tip's — the 33-cycle deadlock shape — answered
        # *unique* for a path with a space or a non-ASCII name, i.e. the guard refused a
        # tree it has no reason to refuse, on a host whose filenames are not all ASCII.
        status = git("status", "--porcelain", "-z", "--untracked-files=normal", *spec)
        if status.returncode != 0:
            return True, "the working tree state could not be read"
        if not status.stdout.strip():
            return False, "the tree is clean"

        # In `-z` mode a rename or copy spends a **second** NUL-separated field on the
        # origin path, which carries no status prefix of its own (measured:
        # `R  moved name.txt\0orig name.txt\0`). Left in the walk it would be read as an
        # entry whose "status" is the first two characters of a filename — an unexamined
        # entry, which is the fail-open direction. The condition is the index column
        # alone, which is what git emits it for: measured that a worktree-side rename
        # never appears as `R` (` D` + `??` instead), including with
        # `status.renames=true` and `status.renames=copies` set.
        fields = status.stdout.split("\0")
        lines: list[str] = []
        i = 0
        while i < len(fields):
            entry = fields[i]
            i += 1
            if not entry:
                continue
            lines.append(entry)
            if entry[0] in ("R", "C"):
                i += 1  # the origin path, which is not an entry of its own

        # The second place a blob can already live. A repo with no upstream keeps
        # only HEAD, which can only make *more* dirt count as unique (safe side).
        upstream = None
        upstream_name = ""
        for ref in ("origin/master", "FETCH_HEAD"):
            probe = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            if probe.returncode == 0 and probe.stdout.strip():
                upstream = probe.stdout.strip()
                upstream_name = ref
                break

        # The **third** place, and the one a cycle's own workflow fills (issue #1338):
        # a remote-tracking branch, a tag, a `refs/cdrain/prNNNN` tip, a stash — any
        # tip the repository already holds. The two places above are a subset of this
        # list, so the clause only ever widens: dirt whose bytes are published is no
        # longer called unique, and the tier it was pinning stays at what the task
        # configured. Discovered rather than enumerated (`for-each-ref` needs no fetch
        # and no network; measured 2383 refs / 0.015s in this workspace).
        #
        # Tips are *not* deduplicated, deliberately: two names for one tip are not
        # interchangeable downstream, because the commit clause below has to tell "a
        # remote-tracking ref also holds this" from "this is my own branch ref" — and
        # those two refs are exactly the pair that shares a tip. HEAD is appended first
        # so that when a blob matches several refs the message names the most specific
        # owner it saw first.
        candidates: list[tuple[str, str]] = [("HEAD", "HEAD")]
        if upstream:
            candidates.append((upstream, upstream_name))
        named = git("for-each-ref", "--format=%(objectname) %(refname)")
        if named.returncode == 0:
            for line in named.stdout.splitlines():
                tip, _, refname = line.partition(" ")
                if tip and refname:
                    candidates.append((tip, refname))

        # `(digest -> the ref that publishes it)` per path, read once per path and
        # memoised: a walk asks about each entry twice in the `MM` geometry (index
        # side, then worktree side).
        copies_cache: dict[str, dict[str, str] | None] = {}
        # The refs that carried the bytes of the entries measured recoverable, in
        # walk order — the release message's evidence, and the receipt's (`reason`
        # reaches the recovery receipt verbatim).
        published: list[str] = []

        def copies_at(path: str) -> dict[str, str] | None:
            """``{blob digest: the ref publishing these bytes at ``path``}``, or None.

            One batched ``cat-file --batch-check`` for every candidate tip. The
            process-per-ref form would spend ~2400 forks on a predicate that runs at
            the tier it is deciding about; batched, this workspace measures 0.038s
            for all 2383 refs, and the questions are the *same expressions* the
            per-ref form asked (``<rev>:<path>``), so path-exactness (issue #1277) is
            preserved by construction: the only thing ever asked about a tip is what
            it holds at this very path.

            ``None`` — "could not be answered" — is returned when there is no
            candidate at all, when the batch exited non-zero, or when its answers do
            not line up with its questions (a path carrying a newline splits one spec
            into two lines). Callers read that as *unique*: fail-closed, never a pass.
            """
            if path in copies_cache:
                return copies_cache[path]
            answer: dict[str, str] | None = None
            if candidates:
                spec = "".join(f"{rev}:{path}\n" for rev, _ in candidates)
                batch = git("cat-file", "--batch-check", stdin=spec)
                lines = batch.stdout.splitlines()
                if batch.returncode == 0 and len(lines) == len(candidates):
                    found: dict[str, str] = {}
                    for (_rev, name), line in zip(candidates, lines):
                        # Only a `blob` answer is about content; a path that is a
                        # directory answers `tree`, a missing one echoes the spec and
                        # `missing`. The digest shape is checked too, so an echoed spec
                        # can never be read as an answer.
                        fields = line.split()
                        if (len(fields) == 3 and fields[1] == "blob"
                                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fields[0])):
                            found.setdefault(fields[0], name)
                    answer = found
            copies_cache[path] = answer
            return answer

        unique: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            # The path is taken verbatim, not stripped: with `-z` there is no newline
            # to remove, and a name may legitimately begin or end with a space.
            code, path = line[:2], line[3:]
            # Porcelain v1 is two columns: the index status and the worktree status.
            # Naming them is what makes "which side is this fact about?" askable —
            # several defects here came from reading the pair as one flag.
            index_side, worktree_side = code[0], code[1]
            if "U" in code or code in ("AA", "DD"):
                unique.append(f"{path} exists only in this checkout")
                continue
            if code == "??":
                # An untracked path is unique **unless `HEAD` already holds these
                # very bytes under this very name** (issue #1277). The shape is
                # ordinary: `git rm --cached f` — the standard "stop tracking this,
                # keep the file" gesture — on unchanged content reports `D  f` *and*
                # `?? f` for one path, and the `??` line used to short-circuit
                # before anything was hashed, so a tree that loses nothing stayed
                # read-only and disabled the git verbs that could clean it.
                #
                # The measurement is **path-exact and HEAD-only**, and both halves
                # of that are decisions rather than conveniences:
                #
                # * HEAD-only, not "HEAD or the upstream tip" as the modification
                #   branch does: an untracked path is one git is not tracking now,
                #   so a match in the upstream tip alone says only that *a* copy was
                #   published once — and for a path absent from HEAD that is a file
                #   the host has, not a re-checkout of a commit. Pinned by
                #   `test_an_untracked_file_is_unique_even_when_upstream_has_those_bytes`;
                # * path-exact, not "a blob with these bytes exists in history":
                #   a blob-level test releases the tier over an untracked file that
                #   merely duplicates unrelated content, which is a host file, not
                #   evidence about this one. Pinned by
                #   `test_an_untracked_file_duplicating_another_path_is_unique`.
                blob = git("hash-object", "--", path)
                if blob.returncode != 0 or not blob.stdout.strip():
                    unique.append(f"{path} could not be read to compare")
                    continue
                have = git("rev-parse", "--verify", "--quiet", f"HEAD:{path}")
                if have.returncode != 0 or have.stdout.strip() != blob.stdout.strip():
                    unique.append(f"{path} exists only in this checkout")
                continue
            if "A" in code:
                unique.append(f"{path} is staged but not committed")
                continue
            if "R" in code or "C" in code:
                unique.append(f"{path} was renamed")
                continue
            if index_side not in (" ", "D"):
                # The index is the third place content can live, and the *worktree
                # cannot evidence it*: `MM` is a staged change whose worktree copy was
                # reverted to HEAD (so `hash-object` returns HEAD's own blob and the
                # comparison below passes), and `MD` is a staged change whose worktree
                # copy was removed (so there is no worktree blob to read at all). Both
                # were measured answering "recoverable" while `git log --all
                # --find-object` found the staged blob in **no commit** — the tier was
                # released over content that a plain `git stash pop` then dropped as an
                # unreferenced object (measured: index back to HEAD's blob, 4
                # unreachable objects). ' ' is HEAD's own blob and 'D' a staged
                # deletion, so neither can hide content the index alone holds.
                staged = git("ls-files", "-s", "--", path)
                fields = staged.stdout.split()
                if staged.returncode != 0 or len(fields) < 2:
                    unique.append(f"{path} is staged but its index content could not be read")
                    continue
                index_digest = fields[1]
                # Published at this path on *some* ref tip — HEAD, the upstream tip, or
                # any other the repository holds (issue #1338). The staged side is
                # compared to the same set as the worktree side below: a blob git can
                # already reach from a tip is content a discard cannot destroy.
                found = copies_at(path)
                if found is not None and index_digest in found:
                    published.append(found[index_digest])
                else:
                    unique.append(
                        f"{path} is staged with content that is in no ref at this path"
                    )
                    continue
            if index_side == "D" or worktree_side == "D":
                # No worktree copy of this path exists, so there is nothing to read and
                # nothing to lose — `HEAD` holds the blob, and whatever the index side
                # held has just been measured above.
                #
                # Both halves of this are load-bearing, and each was measured by
                # removing it: ` D` needs the worktree half. `D ` (a staged deletion,
                # so the index has no entry *and* no file is on disk) needs the index
                # half — without it the walk asks `hash-object` about a path with no
                # file, reads the failure as "could not be read to compare", and
                # refuses a tree that loses nothing. This is what a blanket
                # `"D" in code` got right by accident and everything else wrong.
                continue
            blob = git("hash-object", "--", path)
            if blob.returncode != 0 or not blob.stdout.strip():
                unique.append(f"{path} could not be read to compare")
                continue
            digest = blob.stdout.strip()
            found = copies_at(path)
            if found is not None and digest in found:
                published.append(found[digest])
            else:
                unique.append(f"{path} differs from what every ref holds at this path")

        # A commit that exists in **no other ref** is work the cycle's own write access
        # could reset away, so it keeps the cycle read-only. The set to differ against is
        # therefore every ref tip except this checkout's own two self-references: `HEAD`,
        # and the local branch ref HEAD is attached to. Those two are excluded **by name**
        # and not by tip, which is why the candidate list above keeps duplicate tips: a
        # branch already pushed has `refs/remotes/origin/<branch>` *at the same commit as
        # HEAD*, and that one is elsewhere while `refs/heads/<branch>` is here. The clause
        # used to ask the narrower `upstream..HEAD`, which counts the pushed branch as
        # ahead — measured 2026-09-17, that is exactly how a cycle whose every byte was
        # published stayed read-only: the same deadlock the blob clause above was widened
        # for, arriving by a second route. A detached HEAD has no branch ref to exclude
        # and needs none. A ref that is not a commit (an annotated tag is *peeled* by
        # rev-list; a ref to a blob is ignored rather than rejected, measured) cannot
        # make the answer smaller, so it stays on the safe side.
        self_refs = {"HEAD"}
        current = git("symbolic-ref", "--quiet", "HEAD")
        if current.returncode == 0 and current.stdout.strip():
            self_refs.add(current.stdout.strip())
        elsewhere = list(dict.fromkeys(
            rev for rev, name in candidates if name not in self_refs
        ))
        if elsewhere:
            # The tips go in on **stdin**, not as arguments: a workspace holds thousands
            # of refs (2383 here), and a command line that long is refused outright on
            # Windows (32767 characters) — i.e. the argument form would break the
            # predicate on a host whose tree is perfectly ordinary. Measured: 0.05s.
            reach = git("rev-list", "--count", "HEAD", "--stdin",
                        stdin="".join(f"^{rev}\n" for rev in elsewhere))
            if reach.returncode == 0 and reach.stdout.strip() not in ("", "0"):
                unique.append(
                    f"{reach.stdout.strip()} commit(s) exist only in this checkout"
                )

        if unique:
            shown = "; ".join(unique[:3])
            if len(unique) > 3:
                shown += f"; and {len(unique) - 3} more"
            return True, shown
        if published:
            # Name what carried the bytes: the release message is the evidence a human
            # reads, and "already published" is only believable with the ref in it.
            return False, (
                "every change is already published in "
                + ", ".join(dict.fromkeys(published))
            )
        return False, "every change is already in HEAD or in the upstream tip"

    @staticmethod
    def _git_state_dir(source_dir: str) -> str | None:
        """The git dir, where a recovery receipt belongs (issue #1237).

        Measured while writing this recovery: a receipt beside the tree
        (``<repo>/.emrg/...``) re-dirtied the tree it had just cleaned in any
        repository that does not ignore ``.emrg/``, re-arming the guard on the next
        cycle - the action causing the condition it exists to clear. Nothing inside
        the git dir is tracked or reported by ``git status``, and it is where git
        keeps its own recovery records (``ORIG_HEAD``, ``stash``).

        Returns None when it cannot be resolved: a receipt is not worth failing a
        verified recovery over, but the caller reports that it is missing.
        """
        import subprocess as _sp  # noqa: PLC0415 — local import keeps the module invariant

        for args in (("rev-parse", "--absolute-git-dir"), ("rev-parse", "--git-dir")):
            try:
                out = _sp.run(
                    ["git", "-C", source_dir, *args],
                    capture_output=True, text=True, timeout=10,
                    encoding="utf-8", errors="replace",
                )
            except (OSError, _sp.SubprocessError):
                return None
            if out.returncode == 0 and out.stdout.strip():
                path = out.stdout.strip()
                if not os.path.isabs(path):
                    path = os.path.join(source_dir, path)
                # One spelling per path (#1292, Windows CI): git prints an absolute
                # git dir with forward slashes (`C:/.../.git`), so returning its
                # verbatim answer gave whoever appends a file name a mixed-separator
                # path (`C:/.../.git\emrg-recovery-receipt.json`) - the same file
                # spelled two ways depending on which branch here answered, and only
                # one of them equal to `str(Path(state) / name)`. Normalising both
                # branches makes the answer a property of the file, not of the branch.
                return os.path.normpath(path)
        return None

    @staticmethod
    def _write_recovery_receipt(source_dir: str, payload: dict) -> str | None:
        """Write the receipt of a recovery into the git dir; return its path or None.

        Best-effort by design: by the time this runs the recovery has already
        happened and been verified, and the stash itself is the durable record of
        what moved - so a missing receipt is worth reporting, not worth undoing a
        verified recovery over. ``None`` is that report: the caller turns it into a
        sentence in the action's detail *and* it is logged here, because the caller
        is not the only reader (issue #1284).
        """
        state = TaskHandler._git_state_dir(source_dir)
        if state is None:
            logger.warning("no git state dir for %s: the recovery receipt cannot be written",
                           source_dir)
            return None
        target = os.path.join(state, "emrg-recovery-receipt.json")
        try:
            with _open_text(target, "w") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
        except OSError as exc:
            logger.warning("could not write the recovery receipt at %s: %s", target, exc)
            return None
        return target

    @staticmethod
    def _recover_dirty_tree_sync(source_dir: str) -> tuple[str, str]:
        """Converge a working tree whose dirt is reconstructible, reversibly (issue #1237).

        The exit the downgrade never had, performed by the daemon **itself** (host
        directive 2026-09-16: dirt must be recovered from, not merely detected and
        reported). Nothing here is a decision for a human: the move is a stash, which
        holds every byte, and is undone with ``git stash apply --index``, the spelling
        the receipt names: a bare ``git stash pop`` is *not* the inverse, since it takes
        the newest stash, brings a staged change back unstaged, and consumes the stash
        (issue #1284). No branch is reset and no commit is dropped: ``HEAD`` is compared
        before and after, and a moved ``HEAD`` is reported.

        **Work the criterion calls unique is pinned, not refused** (host directive
        2026-09-23: a dirty tree must clean itself up, it must not get stuck — the
        absorbing state tracked as #1465). "Found nowhere else" is a statement about
        reachability, and a ref is reachability, so the tree is recorded under
        ``refs/emrg/rescue/`` and the statement stops being true; the pin outlives
        ``git stash clear``, which is measured rather than assumed
        (:func:`rescue_recipe`). Refusing instead is what made the state absorbing: the
        refusal arrived together with ``read-only``, and that tier refuses the git verbs
        that would have converged the tree, so no cycle could leave it.

        **The criterion is measured here, always, and no caller can supply an
        answer.** An earlier revision accepted the caller's already-measured verdict
        so a second ``git status`` could be avoided - and that turned the net into a
        conditional one: an independent review (#1274) measured
        ``_recover_dirty_tree_sync(repo, "reported by the caller")`` stashing a tree
        holding an untracked file, i.e. *unique* work, with the receipt calling it a
        recovery. The parameter is gone rather than documented, because a guarantee
        that holds only while every caller passes the truth is not a guarantee. It
        also closes a window the old shape left open: the verdict and the stash were
        two separate ``git status`` runs, so a file that became unique in between was
        described by the earlier answer while being moved by the later one.

        Answers ``(status, detail)``, and callers must **branch on the status** rather
        than on truthiness - the three are not two:

        ``"recovered"``  the tree was converged and verified clean; ``detail`` names the
                         stash to reverse it, and — when the criterion called the dirt
                         unique — the ``refs/emrg/rescue/`` refs that pin it;
        ``"clean"``      there was nothing to recover, no stash was made;
        ``"error"``      the question could not be answered, or the convergence failed;
                         ``detail`` says which, and when the tree *was* converged before
                         the failure it names the stash holding every byte.

        There is deliberately **no "refused"** any more: the status meant "the tree holds
        work found nowhere else", which is now answered by pinning it instead of by
        touching nothing. A guard whose only exit is an action a human must take is the
        guard that strands the tree (#1465), and the criterion's own claim — that the
        bytes are reachable from nowhere — is the claim a ref is able to falsify.
        """
        import subprocess as _sp  # noqa: PLC0415 — local import keeps the module invariant

        # The scope the probe and the criterion read, and load-bearing here for a second
        # reason: `git stash push` is **repository-wide** — measured for issue #1507, a
        # stash run in a task directory one level down moved the parent repository's
        # untracked file as well — so the pathspec is what keeps a convergence from
        # touching work this task does not own, and the post-check below is asked in the
        # same scope so the parent's surviving dirt is not read as a failed convergence.
        scope = repo_scope(source_dir)
        if scope is None:
            return "error", "the recovery could not run: not a git repository"
        root, prefix = scope
        spec = [] if not prefix else ["--", prefix]

        def git(*args: str):
            return _sp.run(
                ["git", "-C", root, *args],
                capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="replace",
            )

        try:
            head = git("rev-parse", "--verify", "--quiet", "HEAD")
        except (OSError, _sp.SubprocessError) as exc:
            return "error", f"the recovery could not run: {exc}"
        if head.returncode != 0 or not head.stdout.strip():
            return "error", "the recovery could not run: not a git repository with a commit"

        porcelain = git("status", "--porcelain", "--untracked-files=normal", *spec)
        if porcelain.returncode != 0:
            return "error", "the recovery could not run: `git status` failed"
        before = [line for line in porcelain.stdout.splitlines() if line.strip()]
        if not before:
            return "clean", "the tree was already clean; nothing to recover"

        loses, reason = TaskHandler._dirty_tree_would_lose_work_sync(source_dir)
        # Unique work no longer refuses the convergence (host directive 2026-09-23:
        # a dirty tree must clean itself up, it must not leave the cycle stuck). The
        # criterion keeps its useful half and loses the half that froze the tree:
        #
        #   * the stash was never the lossy step. `push --include-untracked` holds every
        #     byte of an untracked file and of a staged change, and `refs/stash` is a
        #     ref, so nothing it names can be collected while it stands;
        #   * what made this state **absorbing** was the tier, not the move (#1465): the
        #     refusal came with `read-only`, and read-only refuses the very git verbs
        #     that would have converged the tree, so the state could only be left by a
        #     human — measured over this host: 10/10 git mutators blocked, and even
        #     `pytest` could not start.
        #
        # So the unique tree is **pinned** rather than refused: `HEAD` and then the stash
        # commit are recorded under `refs/emrg/rescue/`, which is what "exists nowhere
        # else" was about in the first place. Nothing is discarded at any point, and the
        # pin survives `git stash clear` (measured — see `rescue_recipe`).
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        head_ref = f"{RESCUE_REF_PREFIX}/{stamp}-head"
        head_pin_error = ""
        if loses:
            # Pinned BEFORE anything moves, because the clause that made this tree unique
            # can be about a **commit** rather than about the worktree ("a commit that
            # exists in no ref other than this checkout's own two self-references", issue
            # #1338) — and a stash does not move HEAD, so it cannot pin that. Recording
            # HEAD first is also the only pin that can be taken without touching the tree.
            #
            # A failure here is recorded rather than fatal: the stash pin below is what
            # holds the worktree's bytes, and refusing to converge because an *extra* pin
            # could not be taken would rebuild the absorbing state (#1465) out of a
            # belt-and-braces step. The receipt carries the reason either way.
            pin = git("update-ref", head_ref, head.stdout.strip())
            if pin.returncode != 0:
                head_pin_error = (
                    f"pinning HEAD at {head_ref} failed: "
                    f"{(pin.stderr or pin.stdout).strip() or 'no output'}"
                )

        message = "emrg-recovery-" + stamp
        stash = git("stash", "push", "--include-untracked", "-m", message, *spec)
        # `stash push -- <pathspec>` exits 1 with "No valid patches in input" when the
        # *tracked* diff under the pathspec is empty — measured for issue #1507: a staged
        # deletion under a task directory one level down is that shape, and the scope was
        # converged anyway. So the exit code is not the verdict here and the state below
        # is (#464's lesson — test the output, not the exit code — arriving inside the
        # guard rather than in a shell check), while any *other* failure keeps the
        # fail-closed path it has always had.
        empty_patch = ""
        if stash.returncode != 0:
            complaint = (stash.stderr or stash.stdout).strip()
            if "No valid patches" not in complaint:
                return "error", f"the recovery could not run: `git stash push` failed: {complaint}"
            empty_patch = complaint

        after = git("status", "--porcelain", "--untracked-files=normal", *spec)
        if after.returncode != 0 or after.stdout.strip():
            return "error", (
                "the tree is still not clean after stashing"
                + (f" ({empty_patch})" if empty_patch else "")
                + "; recover the stash with "
                f"`git stash list` -> {message} and investigate"
            )

        head_after = git("rev-parse", "HEAD").stdout.strip()

        # The second pin, and the one that carries the worktree's bytes: the stash commit
        # itself. Read back and compared rather than trusted, because a pin that silently
        # did not resolve is indistinguishable from no pin at all - and the failure that
        # would follow (a later `git stash clear`, then a collectable object) is exactly
        # the loss this whole path exists to make impossible.
        rescue_ref = ""
        if loses:
            stash_sha = git("rev-parse", "refs/stash").stdout.strip()
            if not stash_sha:
                return "error", (
                    "the tree was converged, but the stash it went into could not be read "
                    "back to pin it; the stash itself is intact and holds every byte "
                    f"(`git stash list` -> {message})"
                )
            rescue_ref = f"{RESCUE_REF_PREFIX}/{stamp}"
            pin = git("update-ref", rescue_ref, stash_sha)
            pinned_sha = git(
                "rev-parse", "--verify", "--quiet", rescue_ref
            ).stdout.strip()
            if pin.returncode != 0 or pinned_sha != stash_sha:
                return "error", (
                    f"the tree was converged, but its work could not be pinned at "
                    f"{rescue_ref} "
                    f"({(pin.stderr or pin.stdout).strip() or 'the ref did not resolve'}); "
                    "the stash itself is intact and holds every byte "
                    f"(`git stash list` -> {message})"
                )
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "repo": source_dir,
            "reason": reason,
            "head_before": head.stdout.strip(),
            "head_after": head_after,
            "status_before": before,
            "status_after": [],
            "stash_message": message,
            "action": "git stash push --include-untracked",
            # The spelling has one owner (`recovery_recipe`) so that the receipt and
            # the manual tool's fallback cannot disagree about the inverse — the two
            # copies were the defect, not the wording (see the template).
            "reversible_with": recovery_recipe(message),
        }
        if empty_patch:
            # Recorded rather than swallowed: the convergence is claimed on the state
            # below, so the receipt says what git reported alongside that claim.
            payload["stash_note"] = empty_patch
        if loses:
            # The half of the receipt a rescue adds: the criterion's own reason (why these
            # bytes were treated as unique) and the two refs that now hold them. The
            # manual tool reads `reversible_with`, so the pin's recipe goes there too -
            # one spelling, one owner, exactly as the stash's does.
            payload["rescued_unique"] = True
            payload["rescue_reason"] = reason
            payload["rescue_head_ref"] = head_ref
            payload["rescue_ref"] = rescue_ref
            payload["reversible_with"] = rescue_recipe(rescue_ref)
            if head_pin_error:
                payload["rescue_head_pin_note"] = head_pin_error
        receipt = TaskHandler._write_recovery_receipt(source_dir, payload)
        if head_after != head.stdout.strip():
            # Not expected - a stash does not move HEAD - so this is asserted rather
            # than assumed, and the receipt above is the evidence either way.
            return "error", (
                f"the recovery moved HEAD ({head.stdout.strip()[:8]} -> {head_after[:8]}); "
                f"the stash is intact, inspect it before continuing "
                f"(`git stash list` -> {message})"
                + _receipt_note(receipt)
            )
        if loses:
            return "recovered", (
                f"{len(before)} change(s) holding work that exists nowhere else "
                f"({reason}) were stashed as {message} and PINNED: the work at "
                f"{rescue_ref}, HEAD at {head_ref} (unmoved at {head_after[:8]}); "
                f"reverse with {rescue_recipe(rescue_ref)}"
                + (f"; {head_pin_error}" if head_pin_error else "")
                + _receipt_note(receipt)
            )
        return "recovered", (
            f"{len(before)} reconstructible change(s) stashed as {message}; "
            f"HEAD unmoved at {head_after[:8]}"
            + _receipt_note(receipt)
        )

    async def _effective_sandbox(self) -> str:
        """Per-cycle effective bash sandbox tier for the task message.

        Structural dirty-tree guard (community issue #979 — heinrichneb's
        "audited override" pattern: inconvenient by default, possible on
        explicit human override, every exception is a receipt), **keyed on loss
        rather than on dirt** (host directive 2026-09-16, issue #1237).

        The guard exists so a cycle cannot destroy work that lives only in the
        host's working tree. "The tree is dirty" was a proxy for that, and a bad
        one: it fired on states that hold no unique work at all — most expensively
        on the 33-cycle stretch where two modified files were byte-identical to
        upstream's own blobs — while making the cycle read-only *also* disabled
        the git verbs it would have needed to converge the tree, so the state that
        triggered the downgrade kept the cycle locked in it.

        So the question is now asked directly, by ``_dirty_tree_would_lose_work_sync``,
        and answered, by ``_recover_dirty_tree_sync`` (host directive 2026-09-16: dirt
        must be recovered from, not merely detected and reported - a guard whose exit
        is a command a human has to run is a guard that strands the tree):

        * a dirty tree is **converged by the daemon itself**, reversibly (stash, ``HEAD``
          compared, receipt in the git dir), and the configured tier is left intact —
          whether or not its changes are recoverable from a commit the repository
          already holds, because a stash holds either kind;
        * a dirty tree holding anything found nowhere else is **pinned before it is
          converged**: ``HEAD`` and the stash commit are recorded under
          ``refs/emrg/rescue/``, which is what "found nowhere else" was about, so the
          criterion is made *true* rather than merely reported. Host directive
          2026-09-23: *a dirty tree must clean itself up, it must not get stuck.* No
          byte is discarded in either case;
        * only a convergence that **failed** forces ``read-only``, and that is no longer
          an absorbing state: such a failure either moved nothing, or converged the tree
          and named the ref holding the bytes.

        The action re-measures the criterion and **its answer governs what is pinned**,
        so the safety of the tree does not depend on how this method's own parameters
        were filled in — and there are no such parameters any more. ``dirty`` and
        ``loses_unique`` were seams for the tests, and the pair was the same defect
        ``_recover_dirty_tree_sync`` had already removed one level down (#1274): a
        verdict a caller supplies is a verdict the guard believes, and believing it is
        what makes the guarantee conditional. ``dirty=False`` on a tree that is dirty
        was a guard bypass; ``dirty=True`` on a tree the test had not built was a
        *destructive* seam — measured 2026-09-23, the flag alone drove a real
        ``git stash push -u`` against this repository and moved an uncommitted fix out
        of the working tree (recovered from the pinned stash). The probe and the
        criterion are cheap, and the only production caller passed neither, so the
        parameters are gone rather than documented.

        A human may still override with the env var ``EMRG_TASK_DIRTY_OVERRIDE``
        (comma-separated task names, or ``*`` for all); every release of the guard is
        logged as a receipt.
        """
        # EMRG's own runtime directory is not the host's work (rant
        # 2026-09-21T10:12:01). Written *before* the probe below reads the
        # tree, so the judge never sees the sessions, memory and logs this
        # instance writes there: the dirt that forced 38 consecutive cycles to
        # `read-only` was EMRG's own, and the tier that followed from it is
        # what refused the git verbs that would have converged it.
        self._exclude_own_runtime_dir()
        dirty = await asyncio.to_thread(
            self._is_dirty_tree_sync, str(self._source_dir)
        )
        if not dirty:
            return self._sandbox
        override = os.environ.get("EMRG_TASK_DIRTY_OVERRIDE", "")
        names = [n.strip() for n in override.split(",") if n.strip()]
        if "*" in names or self.name in names:
            self._logger.warning(
                "TaskHandler[%s]: dirty tree + EMRG_TASK_DIRTY_OVERRIDE — "
                "read-only guard overridden (sandbox=%s, audited receipt)",
                self.name, self._sandbox,
            )
            return self._sandbox
        loses_unique, why = await asyncio.to_thread(
            self._dirty_tree_would_lose_work_sync, str(self._source_dir)
        )
        # Both verdicts take the same action now (host directive 2026-09-23: a dirty tree
        # must clean itself up, it must not leave the cycle stuck). What used to differ
        # was not the *action* — a stash holds unique bytes exactly as it holds
        # reconstructible ones — but the **tier** the verdict bought: unique work forced
        # `read-only`, and read-only refuses the git verbs that converge a tree, so the
        # verdict became self-fulfilling (#1465, #1552). The criterion is still measured,
        # and still governs, in the one way that costs nothing: the action pins a unique
        # tree (see `_recover_dirty_tree_sync`) before it moves anything.
        #
        # The action measures the criterion itself, so it is the freshest answer there is;
        # what the tier now keys on is whether the convergence **succeeded**, which is a
        # question about the tree rather than about a prediction of what discarding it
        # would cost.
        status, detail = await asyncio.to_thread(
            self._recover_dirty_tree_sync, str(self._source_dir)
        )
        if status == "error":
            # Kept as the fail-closed direction, and it is no longer absorbing: the
            # recovery has either left the tree exactly as it found it (an "error" that
            # moved nothing) or converged it and said where the bytes are (an "error"
            # whose detail names the stash), so the next cycle's probe sees a clean tree.
            self._logger.warning(
                "TaskHandler[%s]: dirty working tree — self-recovery did not clear "
                "it (%s) — cycle forced read-only (structural guard, community "
                "issue #979 / #1237, audited receipt)",
                self.name, detail,
            )
            return "read-only"
        self._logger.warning(
            "TaskHandler[%s]: dirty working tree holding %s work (%s) — self-recovery "
            "%s; cycle keeps %s (structural guard, community issue #979 / #1237, "
            "audited receipt)",
            self.name,
            "work that exists nowhere else, now pinned" if loses_unique else "no unique",
            why, detail, self._sandbox,
        )
        return self._sandbox

    # ── Saturation state (restored from disk across daemon restarts) ──

    def _load_saturation_state(self) -> bool:
        """Restore the slowdown flag from disk (daemon restarts).

        Rant 2026-08-20T10:58:55 (host design-finalized): file content is
        ``{"slowdown_active": bool}``. A daemon restart keeps a throttled
        task at heartbeat cadence until the next vibe check says false or a
        manual trigger resets it. Old files (empty_cycles/slowdown_hits)
        simply read as False — no migration needed.
        """
        try:
            if self._saturation_file.exists():
                data = json.loads(_read_text(self._saturation_file))
                active = bool(data.get("slowdown_active", False))
                if active:
                    self._logger.info(
                        "TaskHandler[%s]: restored slowdown state (heartbeat active)",
                        self.name,
                    )
                return active
        except Exception:
            pass
        return False

    def _save_saturation_state(self) -> None:
        """Persist the slowdown flag to disk."""
        try:
            _write_text(
                self._saturation_file,
                json.dumps({"slowdown_active": self._slowdown_active},
                           ensure_ascii=False),
            )
        except Exception:
            pass

    # ── Cycle progress heartbeat (rant 2026-08-25T09:25:32 ③) ──
    # The heartbeat file (<task>.heartbeat.json, sibling of the task-runs
    # JSONL) exists ONLY while a cycle is running. It is written periodically
    # by _heartbeat_loop and on every tool frame; removed on clean cycle end.
    # A daemon killed mid-cycle leaves it behind with status=running, and the
    # next handler start logs exactly where the cycle was interrupted.
    _HEARTBEAT_PERIOD = 60  # seconds between periodic heartbeat writes

    def _write_heartbeat(self, status: str, **extra: object) -> None:
        """Persist current cycle progress (best-effort, never raises)."""
        try:
            self._task_runs_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "task": self.name,
                "status": status,
                "cycle_started_at": self._cycle_progress.get("cycle_started_at"),
                "last_heartbeat_at": datetime.now().isoformat(timespec="seconds"),
                "tool_count": self._cycle_progress.get("tool_count", 0),
            }
            payload.update(extra)
            _write_text(
                self._heartbeat_file,
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception:
            pass  # heartbeat is best-effort; never affects the running cycle

    #: A cycle that ends this way leaves no marker: the cycle finished, so there
    #: is nothing to report and nothing to diagnose.
    _CLEAN_END = "done"

    #: A cycle that never reached the daemon at all. No workspace work happened,
    #: and the connect-failure warning — escalating to ERROR at
    #: `_CONNECT_FAIL_ALERT` — already carries everything a marker could say.
    _NOT_STARTED = "not-started"

    #: The ending of a cycle that returned without ever seeing a terminal frame.
    #: A fallback rather than an expected value: the frame loop names the concrete
    #: shape (`connection-closed`) when it can, and this one stands for "nothing
    #: recorded an ending here", which has to read as *unfinished* — never as
    #: finished (rant 2026-09-28T13:03:33).
    _NO_TERMINAL_FRAME = "no-terminal-frame"

    #: The ending of a cycle that went silent past the bound the step it was in
    #: justifies (rant 2026-09-29T15:52:43, requirement 5). Distinct from
    #: `connection-closed` because the socket is still open — the turn, not the
    #: transport, stopped producing frames — and distinct from `running` because
    #: the handler is done with the cycle and has moved on; only the record of
    #: *why* it moved on would otherwise be lost to a log line nobody reads.
    _STALLED = "stalled"

    #: The ending of a cycle the daemon accepted but never started as this
    #: connection's turn: the session was busy, so the letter went into that
    #: session's inbox file and waits there (the `inbox` frame carries the queue,
    #: with this request's own row and its position), until the turn that holds
    #: the session reads it or drops it. A queued request never gets a `done` of
    #: its own.
    #:
    #: Distinct from `_STALLED`, and not cosmetically: a stall says a turn that
    #: was running stopped reporting, which is a wedge to investigate; this says
    #: no turn of this cycle ever began here, which is a busy session and needs
    #: nothing. Reading one as the other sends the next cycle — and whoever reads
    #: the marker — after a fault that did not happen.
    #:
    #: Measured 2026-10-02 (issue #1815): the competition task's cycle began at
    #: 09:09:25 while the host's own turn held that session, and the marker it
    #: left reads `stalled / tool_count 0 / ended 09:19:25` — exactly the 600s
    #: round bound — while the session's own history shows the cycle prompt
    #: arriving in that turn at 10:09:56 and working until at least 13:50. The
    #: request was never lost; only the reading of what happened was wrong.
    _QUEUED = "queued"

    #: Endings that leave no marker behind: the cycle finished, or it never
    #: started.
    _SILENT_ENDINGS = frozenset({_CLEAN_END, _NOT_STARTED})

    #: How each other ending reads in the restart report, one grep-able phrase.
    _END_REASONS = {
        "running": "was killed mid-cycle (left running, no terminal record)",
        "shutdown-cancelled": "was cancelled by shutdown",
        "crashed": "crashed",
        "connection-closed": (
            "ended without a terminal frame (the daemon connection closed first)"
        ),
        _STALLED: (
            "stalled (no frame past the bound for the step it was in)"
        ),
        _QUEUED: (
            "was queued behind a busy session (merged into that turn, never "
            "started as this connection's own)"
        ),
        _NO_TERMINAL_FRAME: "ended without a terminal frame",
    }

    def _end_heartbeat(self, reason: str) -> None:
        """End the cycle's marker: remove it only when the cycle really finished.

        Rant 2026-09-27T19:45:54 (defect A). This used to unlink the marker on
        *every* exit, which erased the evidence exactly where it was needed: a
        graceful shutdown cancels the handler coroutine (`stop_all` →
        `coro.cancel()`), and a crash is caught one frame up (`except Exception`),
        so neither ending reached `_report_interrupted_cycle` — it only speaks for
        a marker still carrying `status=running`, i.e. a hard kill. Measured
        2026-09-27: a cycle wedged for 45 minutes, then a host restart, and the
        daemon log contained no line saying the previous cycle had ended at all.

        Any ending other than a silent one therefore writes its reason into the
        marker and keeps the file; `_report_interrupted_cycle` reads it back on
        the next start (or the next cycle) and then consumes it, so a record is
        reported exactly once.
        """
        if reason in self._SILENT_ENDINGS:
            try:
                self._heartbeat_file.unlink(missing_ok=True)
            except Exception:
                pass
            return
        self._write_heartbeat(
            reason, ended_at=datetime.now().isoformat(timespec="seconds")
        )

    async def _heartbeat_loop(self) -> None:
        """Periodically persist cycle progress while a cycle is running."""
        try:
            while True:
                await asyncio.sleep(self._HEARTBEAT_PERIOD)
                self._write_heartbeat("running")
        except asyncio.CancelledError:
            pass

    def _report_interrupted_cycle(self) -> None:
        """Report — and consume — the marker a previous cycle left behind.

        Two endings leave one (rant 2026-08-25T09:25:32 ③, extended by rant
        2026-09-27T19:45:54 defect A): the daemon was killed mid-cycle, so the
        marker still says `running`, and a cycle that ended by cancellation or by
        a crash, which now records its own reason instead of being erased. Both
        are reported with the reason and the last progress on one grep-able line;
        the marker is then removed, so a record is reported once and a later
        cycle cannot half-overwrite it.
        """
        try:
            if not self._heartbeat_file.exists():
                return
            data = json.loads(_read_text(self._heartbeat_file))
            status = str(data.get("status") or "")
            if status == self._CLEAN_END:
                return
            tool_n = int(data.get("tool_count") or 0)
            self._cycle_progress["tool_count"] = tool_n
            self._cycle_progress["cycle_started_at"] = data.get("cycle_started_at")
            self._logger.warning(
                "TaskHandler[%s]: previous cycle %s (tool_count=%s, started %s, "
                "ended %s, last heartbeat %s) — see %s",
                self.name,
                self._END_REASONS.get(status, f"ended with status={status!r}"),
                tool_n,
                data.get("cycle_started_at"), data.get("ended_at") or "-",
                data.get("last_heartbeat_at"), self._heartbeat_file,
            )
            self._heartbeat_file.unlink(missing_ok=True)
        except Exception:
            pass

    # ── Next-run persistence (rant 2026-08-25T09:25:32 ④) ──

    def _load_next_run_state(self) -> float | None:
        """Restore the persisted next-run time (~/.emrg/next-run/<task>.json).

        Returns the epoch timestamp only when it is still in the future (a
        daemon restart must not reset the schedule); None when absent, stale,
        or unreadable.
        """
        try:
            if self._next_run_file.exists():
                data = json.loads(_read_text(self._next_run_file))
                ts = data.get("next_run_at")
                if isinstance(ts, (int, float)) and ts > time.time():
                    return float(ts)
        except Exception:
            pass
        return None

    def _save_next_run_state(self) -> None:
        """Persist the current _next_run_at; delete the file when cleared."""
        try:
            if self._next_run_at is None:
                self._next_run_file.unlink(missing_ok=True)
                return
            self._next_run_dir.mkdir(parents=True, exist_ok=True)
            _write_text(
                self._next_run_file,
                json.dumps({"next_run_at": self._next_run_at}, ensure_ascii=False),
            )
        except Exception:
            pass

    def _resume_wait_timeout(self, wait_timeout: float) -> float:
        """Fold the restored next-run time into the wait (one-shot).

        Rant 2026-08-25T09:25:32 ④: a daemon restart must not reset the next
        run — if the persisted slot is still ahead, wait only the remainder
        (never longer than the normal interval); if it already passed during
        downtime, run immediately instead of waiting a fresh full interval.
        """
        resume = self._resume_next_run_at
        if resume is None:
            return wait_timeout
        self._resume_next_run_at = None
        remaining = resume - time.time()
        if remaining <= 0:
            return 0.0
        return min(wait_timeout, remaining)

    # ── Task-run persistence (rant 2026-08-19T20:50:36, host Plan B) ──
    # Execution records persist to ~/.emrg/logs/task-runs/<task>.jsonl
    # (append-only JSONL, one line per cycle) so the GUI task recent-runs
    # secondary list survives daemon restarts. self.evolutions (in-memory)
    # stays the primary source for status(); the JSONL is a durable copy
    # restored on init, in full — the 50-record cap that used to bound this
    # restoration made the restored list a window, not a history, and the
    # `{{ evolution_count }}` line printed it as a total (rant
    # 2026-09-29T09:29:21).
    def _load_task_runs(self) -> list[EvolutionLog]:
        """Restore the execution records from this task's own JSONL.

        The read itself — a missing file as no records, a torn line skipped one at a
        time — is :func:`read_task_run_records`, the one derivation of this store, which
        the daemon's readings of it share; fault-tolerance is the point (rant
        2026-08-19T20:50:36): a file that cannot be read at all yields an empty list and
        never raises.
        """
        records: list[EvolutionLog] = []
        try:
            records = [
                EvolutionLog(
                    timestamp=str(data.get("timestamp") or ""),
                    work=str(data.get("work") or ""),
                    recommend_slowdown=bool(data.get("recommend_slowdown")),
                    slowdown_reason=str(data.get("slowdown_reason") or ""),
                    tool_count=int(data.get("tool_count") or 0),
                )
                for data in read_task_run_records(self._task_runs_file)
            ]
            if records:
                self._logger.info(
                    "TaskHandler[%s]: restored %d execution record(s) from %s",
                    self.name, len(records), self._task_runs_file,
                )
        except Exception:
            # unreadable file → start empty, never crash the handler
            records = []
            self._logger.warning(
                "TaskHandler[%s]: failed to read task-run file %s (starting empty)",
                self.name, self._task_runs_file,
            )
        return records

    def _append_task_run(self, log: EvolutionLog) -> None:
        """Append one execution record to the task JSONL.

        Appends one line and never rewrites the file: the trim to the most
        recent `_TASK_RUNS_MAX` records was removed with the cap itself (rant
        2026-09-29T09:29:21). Fault-tolerant: a write failure only logs a
        warning and never affects the running cycle.
        """
        try:
            self._task_runs_dir.mkdir(parents=True, exist_ok=True)
            with _open_text(self._task_runs_file, "a") as f:
                f.write(json.dumps({
                    "timestamp": log.timestamp,
                    "work": log.work,
                    "recommend_slowdown": log.recommend_slowdown,
                    "slowdown_reason": log.slowdown_reason,
                    "tool_count": log.tool_count,
                }, ensure_ascii=False) + "\n")
        except Exception as exc:
            self._logger.warning(
                "TaskHandler[%s]: failed to persist task-run record: %s",
                self.name, exc,
            )

    # ── Reading the record: the handler's only input (rant 2026-09-28T09:54:10) ──

    #: Returned by `_refresh_record` when the cycle may run / must be skipped /
    #: must never run again.
    RECORD_OK = "ok"
    RECORD_GONE = "gone"
    RECORD_UNREADABLE = "unreadable"

    async def _refresh_record(self) -> str:
        """Read this task's record now and apply it. Returns one of the three above.

        Called twice per iteration — once before the wait (so the wait uses the
        interval the file currently states) and once when the wait ends (so a record
        deleted or edited while the handler slept is caught on waking). Two reads per
        interval is the whole cost of having no cache: measured, a full read of this
        file is 1.593 ms.

        Both steps run in a worker thread: deriving the record probes the agent's git
        remote, which is a subprocess, and this coroutine runs on the event loop
        (rant 2026-08-19T01:05:47).
        """
        try:
            record = await asyncio.to_thread(self._read_own_record)
        except TableUnreadable as exc:
            # Fail closed and change nothing. A table an editor is mid-write on must
            # not be read as "this task was deleted", which is why read_table raises
            # instead of returning [] — the wrong reading here retires every handler.
            self._logger.error(
                "TaskHandler[%s]: %s — cycle skipped, retrying in %ds",
                self.name, exc, TABLE_RETRY_SECONDS,
            )
            return self.RECORD_UNREADABLE
        if record is None or not record.get("enabled", True):
            return self.RECORD_GONE
        await asyncio.to_thread(self._apply_record, record)
        return self.RECORD_OK

    def _clear_runtime_state(self) -> None:
        """Remove this handler's own runtime files (it is not coming back).

        Without this a deleted task leaves a heartbeat, a next-run slot and its `when`
        watermark behind, and all three read as "something is scheduled here" to anyone
        who looks. The watermark is `emrg.server.wake`'s file, so its path comes from
        that module rather than being spelled again here.
        """
        wake_state = self._wake_state_dir / f"{self.name}.json"
        for path in (self._heartbeat_file, self._next_run_file, wake_state):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self._logger.warning(
                    "TaskHandler[%s]: could not remove %s: %s", self.name, path, exc,
                )

    def _life_review_gate(self) -> str | None:
        """Why this round must not start, or ``None`` once it is admitted.

        The question is asked here, between "the wait ended" and "the cycle is
        dispatched", because a cycle that starts and then finds no subject has already
        spent the request — and the whole point of the empty-roster rule is that such a
        window costs nothing.

        Admitting a round does two things and both are why this is a method rather than
        a predicate: it hands the judge its roster, and it **advances the window**. The
        window is written before the round runs, so a round that dies mid-way has
        consumed it — and that is not a loss, because the agents it was about still
        carry their old `life_at`, so their spans are presented again by the next
        roster. Writing it afterwards would leave a crashed round's window to be
        presented for ever.

        A skipped round advances nothing: the gap carries to the next wake, which is
        what makes "nobody was active this half hour" cost no request rather than lose
        the half hour.
        """
        if self._task.get("type") != LIFE_REVIEW_TASK_TYPE:
            # A handler whose record changed type must not carry the previous type's
            # roster into its prompt.
            self._life_roster_text = ""
            return None
        path = watermark_path(self.name)
        since = read_watermark(path)
        rows = AgentRegistry(agents_file()).entries()
        now = datetime.now().astimezone()
        reason = skip_reason(rows, since, now)
        if reason is not None:
            return reason
        self._life_roster_text = render_roster(roster(rows, since, now))
        write_watermark(path, now)
        return None

    async def run(self) -> None:
        """Run evolution cycles at configured interval.

        Uses an asyncio.Event for interruptible sleep — manual triggers
        via trigger() wake the coroutine immediately.

        The record is read from tasks.yml at every wake rather than held from
        construction (rant 2026-09-28T09:54:10): editing `interval`, `config`,
        `agent` or `type` in the file takes effect at the next cycle boundary with
        nothing to invalidate, and deleting the record (or setting `enabled: false`)
        ends the handler at its next wake instead of leaving it running a task nothing
        declares. A cycle already underway always runs to completion — this loop only
        ever exits between cycles, never inside one.
        """
        self._running = True
        # The "started" line is printed on the first wake, not here: the interval
        # it names is read from tasks.yml at that wake (rant 2026-09-28T09:54:10),
        # so a handler whose record is gone never announces a schedule nothing
        # declares. `_start_time` is not kept — the template that read it is gone
        # (rant 2026-09-29T09:23:55), and this loop only needs to know whether it
        # has already said this once.
        _started_logged = False
        #: When this task's own cadence next comes due, as an instant. A `when` poll
        #: shortens one wait but must not restart the interval it shortens: without this
        #: the interval would be recomputed from now at every poll, and the task's own
        #: run would never arrive at all (issue #2592).
        natural_due: float | None = None

        while self._running:
            outcome = await self._refresh_record()
            if outcome == self.RECORD_GONE:
                break
            if outcome == self.RECORD_UNREADABLE:
                await asyncio.sleep(TABLE_RETRY_SECONDS)
                continue
            if not _started_logged:
                self._logger.info(
                    "TaskHandler[%s] started — every %ds",
                    self.name, self._effective_interval(),
                )
                _started_logged = True

            # A poll re-arm resumes what is left of the task's own cadence instead of
            # recomputing it. The cuts inside `_natural_wait` already shaped that
            # instant; recomputing here would restart the interval at every poll and push
            # the task's own run out for ever (issue #2592).
            if natural_due is not None:
                wait_timeout = max(1.0, natural_due - time.time())
            else:
                wait_timeout = self._natural_wait()
                natural_due = time.time() + wait_timeout
            # `when` (issue #2592): a condition may wake this task ahead of its own
            # cadence, so the condition poll takes a slot in the same wait. It only ever
            # shortens that wait, and a poll that finds nothing re-arms instead of
            # running — so the task's own interval is untouched in either direction.
            _poll = self._wake_poll_seconds()
            _polled = _poll is not None and _poll < wait_timeout
            if _polled:
                wait_timeout = _poll
            # Diagnostic log (rant 2026-08-18T20:48:45): expose which
            # scheduling mode drove the wait — normal | heartbeat | backoff —
            # so the saturation/backoff state machine is traceable end-to-end.
            if self._slowdown_active:
                _mode = "heartbeat"
            elif self._connect_failures > 0:
                _mode = "backoff"
            else:
                _mode = "normal"
            self._logger.debug(
                "TaskHandler[%s]: next run in %ds (mode=%s, interval %ds)",
                self.name, int(wait_timeout), _mode, self._effective_interval(),
            )
            # Wait for interval or manual trigger (interruptible)
            # A poll is internal: the next run reported stays the task's own cadence, so
            # `next_run_at` never claims the task runs more often than it does.
            due_at = time.time() + wait_timeout
            self._next_run_at = natural_due if _polled else due_at
            self._save_next_run_state()  # survives daemon restarts (rant 2026-08-25T09:25:32 ④)
            manual_trigger = await self._wait_until(due_at)
            if not manual_trigger:
                # Normal scheduled run — unless this wait was a `when` poll, in which case
                # the run has to be earned: a holding condition wakes the task, and one
                # that does not re-arms the remainder of its own cadence (issue #2592).
                # The poll lives here, outside the cycle, which is what makes a wake that
                # arrives while the task is already running harmless — it neither
                # interrupts the cycle nor marks anything read, and the condition is
                # judged again at the next poll.
                if _polled:
                    _woken, _notes = await self._condition_wake()
                    for _note in _notes:
                        self._logger.debug(
                            "TaskHandler[%s]: when %s", self.name, _note
                        )
                    if not _woken:
                        continue

            if not self._running:
                break
            # Woken: the record may have been edited, deleted or disabled during the
            # wait. Re-read before spending a cycle on it.
            outcome = await self._refresh_record()
            if outcome == self.RECORD_GONE:
                break
            if outcome == self.RECORD_UNREADABLE:
                await asyncio.sleep(TABLE_RETRY_SECONDS)
                continue

            # Manual triggers always clear the slowdown flag — the host
            # manually paying attention means back to high frequency
            # (rant 2026-08-20T10:58:55, host-confirmed semantics).
            if manual_trigger:
                if self._slowdown_active:
                    self._logger.info(
                        "TaskHandler[%s]: resumed via manual trigger "
                        "(was throttled at heartbeat cadence)",
                        self.name,
                    )
                self._slowdown_active = False
                self._save_saturation_state()

            # This run consumes the cadence: the next wait is computed fresh from the
            # record rather than resumed from the instant this one was made for
            # (issue #2592).
            natural_due = None
            self._logger.debug("TaskHandler[%s] tick", self.name)
            _no_round = self._life_review_gate()
            if _no_round is not None:
                # The cadence is consumed and nothing is spent. The persisted slot is
                # cleared like a running cycle's, so a daemon restart inside this
                # window does not read a past instant as "run immediately" and start
                # the round this skip just declined.
                self._logger.info(
                    "TaskHandler[%s] no round: %s", self.name, _no_round,
                )
                self._next_run_at = None
                self._save_next_run_state()
                continue
            self._cycle_running = True
            self._cycle_start_time = time.time()  # per-cycle elapsed base (rant 2026-08-22T07:18:35)
            self._next_run_at = None  # running — no next time yet
            self._save_next_run_state()  # clear the persisted slot (cycle starting now)
            await self._run_cycle_bounded()

        self._clear_runtime_state()
        await self._write_final_summary()
        self._logger.info("TaskHandler[%s] stopped", self.name)

    async def _wait_until(self, due_at: float) -> bool:
        """Wait until the wall-clock instant `due_at`, or until a manual trigger.

        Returns True when the trigger woke the wait, False when the instant arrived.

        The wait is taken in slices of `SLEEP_SLICE_SECONDS`, each followed by a fresh
        reading of the wall clock (issue #2804). The instant is a wall-clock reading
        while the wait itself is measured on the monotonic clock, and those two
        disagree across a suspend: `time.monotonic()` is `mach_absolute_time()` on
        macOS, which does not advance while the machine sleeps. One wait for a whole
        interval therefore owes the machine's sleep back as awake time. A slice bounds
        that to one slice, and a task already past its instant returns at once.

        A slice only ever shortens the wait. What ends it is still `due_at`, so the
        cadence a task was armed for is unchanged in either direction (issue #2592).
        """
        while True:
            slice_seconds = min(SLEEP_SLICE_SECONDS, due_at - time.time())
            if slice_seconds <= 0:
                return False
            try:
                await asyncio.wait_for(
                    self._trigger_event.wait(),
                    timeout=slice_seconds,
                )
            except asyncio.TimeoutError:
                continue
            # Manual trigger fired — clear and proceed
            self._trigger_event.clear()
            self._logger.debug("TaskHandler[%s] manually triggered", self.name)
            return True

    async def _run_cycle_bounded(self) -> str:
        """Run one cycle under its progress marker; return how it ended.

        The marker's whole lifetime lives here — opened before the cycle starts
        and closed with the reason it ended (rant 2026-09-27T19:45:54, defect A).
        The reason is decided by catching here rather than by asking the cycle,
        for the same reason the daemon's turn wrapper decides its own terminal
        frame (issue #1668): every path passes through this `finally`, and the
        endings that matter most are exactly the ones that reach no other code —
        `CancelledError` is not an `Exception`, so the old `except Exception` let
        a shutdown sail past while the `finally` erased the marker it should have
        kept.

        `CancelledError` still propagates: this wrapper reports the ending, it
        does not swallow the cancellation.

        Since rant 2026-09-28T13:03:33 the reason also covers an ending that
        raises nothing: a cycle whose connection closes before any terminal
        frame returns normally, and it used to arrive here indistinguishable
        from a finished one. The cycle returns its own ending now, so this reads
        as `_NO_TERMINAL_FRAME` unless the cycle says otherwise.
        """
        # Cycle progress heartbeat (rant 2026-08-25T09:25:32 ③): a
        # periodic writer keeps <task>.heartbeat.json fresh while the
        # cycle runs; if the daemon dies mid-cycle the file survives and
        # the next start reports where the cycle was interrupted.
        # Anything the previous cycle left is read and consumed first, so an
        # ending recorded inside this process (a crash, a cancellation) is not
        # silently overwritten by the marker this cycle is about to write.
        self._report_interrupted_cycle()
        self._cycle_progress = {
            "cycle_started_at": datetime.now().isoformat(timespec="seconds"),
            "tool_count": 0,
        }
        # Written before the cycle starts, not on its first tool frame: a cycle
        # can spend minutes in its first LLM round, and a daemon killed in that
        # window used to leave no marker at all — nothing to report, which reads
        # exactly like a clean end.
        self._write_heartbeat("running")
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        # How the cycle ended is the cycle's own word, not a default that a
        # missing signal can inherit: it returns `done` only when a terminal
        # frame arrived, and the endings that matter most reach no exception at
        # all (rant 2026-09-28T13:03:33 — a closed socket used to be read as
        # "the cycle said it finished").
        end_reason = self._NO_TERMINAL_FRAME
        try:
            end_reason = await self._run_evolution_cycle() or self._NO_TERMINAL_FRAME
        except asyncio.CancelledError:
            end_reason = "shutdown-cancelled"
            raise
        except Exception:
            end_reason = "crashed"
            self._logger.warning(
                "TaskHandler[%s] crashed", self.name, exc_info=True
            )
        finally:
            self._cycle_running = False
            self._cycle_start_time = None
            heartbeat_task.cancel()
            self._end_heartbeat(end_reason)
            self._trigger_event.clear()  # clear any spurious set during cycle
        return end_reason

    def stop(self) -> None:
        self._running = False

    def trigger(self) -> tuple[str, str | None]:
        """Manually trigger an immediate evolution cycle.

        Returns (result, detail):
          - ("running", detail) — cycle is currently executing
          - ("triggered", detail) — cycle will start immediately
        """
        if self._cycle_running:
            return ("running", "task is currently executing")
        if self._next_run_at is not None:
            remaining = max(0, int(self._next_run_at - time.time()))
            if remaining > 0:
                detail = (
                    f"next run moved from ~{remaining}s from now to immediately"
                )
            else:
                detail = "triggered immediately"
        else:
            detail = "triggered immediately"
        self._trigger_event.set()
        return ("triggered", detail)

    def status(self) -> dict:
        """Return current handler status."""
        remaining = None
        if self._next_run_at is not None:
            remaining = max(0, int(self._next_run_at - time.time()))
        # rant 2026-08-18T10:45:52: expose the LAST-execution dimension so the
        # GUI tasks panel can show when a task last ran, what it did, and
        # whether it is being throttled (saturation). All data is in-memory /
        # on disk already — no extra I/O beyond the in-memory evolutions list.
        # Rant 2026-08-20T10:58:55: last_cycle_summary deleted (GUI primary
        # list no longer uses it since rant 2026-08-19T18:25:14); last_run_at
        # is derived from the restored evolutions and survives restarts via
        # the task-runs JSONL.
        last_run_at: str | None = None
        if self.evolutions:
            last_run_at = self.evolutions[-1].timestamp
        # rant 2026-08-18T21:32:32: last 5 run records for the GUI accordion
        # subtable — {timestamp, work, impact, recommend_slowdown,
        # slowdown_reason, tool_count} (fields unified rant 2026-08-20T10:58:55);
        # all in-memory, no extra I/O.
        recent_runs = []
        for log in self.evolutions[-5:]:
            recent_runs.append({
                "timestamp": log.timestamp,
                "work": log.work,
                "impact": list(log.impact),
                "recommend_slowdown": log.recommend_slowdown,
                "slowdown_reason": log.slowdown_reason,
                "tool_count": log.tool_count,
            })
        saturation = {
            "heartbeat_interval": self._heartbeat_interval(),
            "heartbeat_active": self._slowdown_active,
        }
        # rant 2026-08-22T07:18:35: expose the CURRENT cycle's start time so the
        # GUI tasks panel can show "已运行 XXs" (elapsed, ticking up). Epoch
        # seconds; valid only while running — None when idle/completed.
        # (Uses _cycle_start_time — the per-cycle base. There is no handler
        # start time to confuse it with any more: it existed only to render
        # `{{ uptime }}` and went with that placeholder, rant 2026-09-29T09:23:55.)
        started_at = self._cycle_start_time if self._cycle_running else None
        # Issue #2486 ⑦: the frequency in force right now and when it next changes, so
        # a client renders what the scheduler is actually doing instead of re-deriving
        # it from the windows (and getting a different answer at a different instant).
        boundary = seconds_to_next_boundary(self._task)
        return {
            "name": self.name,
            "running": self._cycle_running,
            "started_at": started_at,
            "next_run_in_seconds": remaining,
            # Issue #2804: the instant `remaining` was derived from. A duration alone
            # cannot say whether the frame is live — a client that keeps a number on a
            # screen needs the instant to tell a frame that is merely old from one whose
            # task is genuinely due.
            "next_run_at": self._next_run_at,
            "interval": self.interval,
            "effective_interval": self._effective_interval(),
            "schedule": self._task.get("schedule"),
            "next_window_boundary_in_seconds": None if boundary is None else int(boundary),
            "last_run_at": last_run_at,
            "recent_runs": recent_runs,
            "saturation": saturation,
            # rant 2026-08-21T17:46:12: expose the task→session link so the GUI
            # tasks panel can add an "open session" action. All in-memory —
            # agent name (config.agent), resolved agent path, and the
            # fixed task session_id (the task name).
            "agent": self._agent_name,
            "agent_path": self.agent_path,
            "session_id": self._session_id,
        }

    def _heartbeat_interval(self) -> int:
        """Low-frequency heartbeat interval (rant 2026-08-09T09:35:55):
        heartbeat = max(task_interval, min(task_interval * 8, 8 hours)).
        Protection = slow down, never stop. Long-interval tasks (>= 8h)
        keep their original cadence (the 8x/8h caps don't apply).

        The base is the interval **in force right now** (`_effective_interval`), so a
        window's frequency gets its own heartbeat instead of the out-of-window one
        being slowed eightfold while the host is at work (issue #2486 ⑧).
        """
        interval = self._effective_interval()
        return max(interval, min(interval * 8, 8 * 3600))

    # ── `when`: what may wake this task ahead of its cadence (issue #2592) ──

    def _natural_wait(self) -> float:
        """How long this task would wait if nothing woke it early.

        The whole cadence chain in one place: the slowdown's heartbeat, the connection
        backoff, the persisted slot a restart must not reset, and the cut to the next
        window edge. `run` takes this once per cycle and keeps the instant it makes, so a
        `when` poll can shorten a wait without restarting the interval behind it.

        Slowdown → wait at the heartbeat interval (low-frequency full cycle, rant
        2026-08-09T09:35:55; flag set by vibe check `recommend_slowdown`, rant
        2026-08-20T10:58:55); otherwise the normal interval. A manual trigger wakes
        immediately either way, and a cycle is never skipped.
        """
        wait_timeout = (
            self._heartbeat_interval()
            if self._slowdown_active
            # Rant 2026-08-09T13:16:36: exponential backoff while the daemon is
            # unreachable — stops the retry/window storm.
            else self._connect_backoff()
        )
        # Rant 2026-08-25T09:25:32 ④: a daemon restart must not reset the next run — fold
        # the persisted slot into the wait (one-shot: shorten to the remainder, or run
        # immediately when the slot already passed during downtime).
        wait_timeout = self._resume_wait_timeout(wait_timeout)
        # Issue #2486 ④⑨: cut the wait to the next window edge. A wait that spans an edge
        # would sleep through the whole window it was about to enter — the 3-hour weekend
        # wait that begins at 06:59 must wake at 09:00, not at 09:59 — and waking at the
        # edge recomputes under the frequency that edge selects, so this re-arms rather
        # than spins. The resume slot folded in just above is clipped by the same rule,
        # which is why a daemon restart inside a window does not drop the task to the
        # out-of-window frequency. The cut only ever shortens: the slowdown and the
        # backoff still set the wait it shortens.
        boundary = seconds_to_next_boundary(self._task)
        if boundary is not None and boundary < wait_timeout:
            wait_timeout = boundary
        return wait_timeout

    def _wake_poll_seconds(self) -> int | None:
        """The tightest `when` this task states, or None when it states none.

        The wait is sized for the shortest one; each condition is still consulted on its
        own clock (the watermark `wakes` keeps), so one condition's cadence does not
        become another's.
        """
        return shortest_when_seconds(self._task)

    async def _condition_wake(self) -> tuple[bool, list[str]]:
        """Ask this record's `when` conditions whether the task should run now.

        In a worker thread: a condition reads a store or runs a CLI, and this coroutine
        runs on the daemon's event loop — the same reason `_refresh_record` does.
        """
        if not self._task:
            return False, []
        agent = str(self._derived.get("agent_name") or self.name)
        return await asyncio.to_thread(
            wakes,
            self._task,
            task_name=self.name,
            agent=agent,
            state_dir=self._wake_state_dir,
        )

    def _effective_interval(self) -> int:
        """How often this task runs right now, from its own record's windows.

        The one producer of that answer: `_heartbeat_interval`, `_connect_backoff`, the
        wait and the reported rows all take their base from here and none re-derives
        the rule, so the slowdown and the backoff apply to the frequency actually in
        force rather than fighting the window (issue #2486 ③⑧).
        """
        return effective_interval(self._task)

    def _connect_backoff(self) -> float:
        """Exponential backoff while the daemon is unreachable.

        Rant 2026-08-09T13:16:36 (v0.2.15 Windows regression): when the
        daemon is down (emrgd.token missing), every tick's connect failure
        returned immediately and the loop re-ran at full interval — with
        multiple handlers that produced a per-second retry/window storm.
        Backoff = max(30s, interval * 2^n) capped at 10 minutes, where n
        is the consecutive-failure count. Returns the normal interval when
        there are no consecutive failures.
        The base is the interval in force right now (`_effective_interval`), for the
        same reason the heartbeat's is: the backoff grows from the cadence the window
        has selected, never from the one it overrode (issue #2486 ⑧).
        """
        interval = self._effective_interval()
        if self._connect_failures <= 0:
            return float(interval)
        n = min(self._connect_failures, 10)  # cap the exponent growth
        backoff = max(30.0, float(interval) * (2 ** n))
        return min(backoff, 600.0)  # never wait longer than 10 minutes

    def _saturation_heartbeat_active(self) -> bool:
        """Whether this tick should run at the low-frequency heartbeat interval
        instead of the normal interval.

        Rant 2026-08-20T10:58:55 (host design-finalized): the flag is set
        solely by the agent's vibe-check recommend_slowdown (true → throttled)
        and cleared by a false recommendation or a manual trigger. Kept as a
        method for call-site compatibility.
        """
        return self._slowdown_active

    async def _request_vibe_check(self, ws, prompt: str, completion_summary: str,
                                  cycle_started_at: str = "") -> dict | None:
        """Ask the daemon for a structured vibe check on the SAME connection.

        Sends ``task_vibe_check`` and waits for ``vibe_check_result``. Rant
        2026-08-20T20:19:31: the wait was unbounded so that a single call
        exceeding 20s would not drop the data — waiting longer for an accurate
        work/reason beats losing it (the daemon's LLM call has its own
        retry/timeout, and a dead daemon raises ConnectionClosed).
        Fully defensive — any failure/connection-close returns None; the
        caller conservatively leaves the slowdown state unchanged.

        The one failure that remainder did not survive is the one requirement 5
        exists for (rant 2026-09-29T15:52:43): a socket that stays *open* and
        never speaks again. `ConnectionClosed` was handled, silence was not, so
        the handler could still wedge on this exact line while the cycle looked
        finished. The bound is the round bound and not a new number, because this
        is a round — one request, one reply — and the daemon's own LLM call behind
        it is what the wait has to cover; timing out returns the conservative
        answer the docstring above already promised.
        """
        try:
            await ws.send(json.dumps({
                "type": "task_vibe_check",
                "session_id": self._session_id,
                "cwd": self._source_dir,
                "task_name": self.name,
                "prompt": (prompt or "")[:2000],
                "completion_summary": (completion_summary or "")[:3000],
                # The instant this cycle was dispatched — the same value the
                # `task` frame carries as its `timestamp`, so the daemon can tell
                # this run's records from the previous run's inside a session
                # that both share. Without it the summariser reads the shared
                # session and can describe the neighbour (measured 2026-09-30).
                "cycle_started_at": cycle_started_at or "",
            }, ensure_ascii=False))
            while True:
                try:
                    frame = json.loads(await asyncio.wait_for(
                        ws.recv(), timeout=_ROUND_SILENCE_SECONDS,
                    ))
                except asyncio.TimeoutError:
                    self._logger.warning(
                        "TaskHandler[%s]: vibe check got no answer in %ds — "
                        "treating it as unavailable (slowdown state unchanged)",
                        self.name, int(_ROUND_SILENCE_SECONDS),
                    )
                    return None
                except ConnectionClosed:
                    break
                if frame.get("type") != "vibe_check_result":
                    continue
                if not frame.get("ok"):
                    # The rule before the window: the error text is the daemon's, and a
                    # value windowed first cannot match a credential that crosses the cut.
                    self._logger.warning(
                        "TaskHandler[%s]: vibe check error: %s",
                        self.name, redact_prefix(frame.get("error") or "", 120),
                    )
                    return None
                result = frame.get("result") or {}
                return {
                    "work": str(result.get("work", "")),
                    "recommend_slowdown": bool(result.get("recommend_slowdown")),
                    "slowdown_reason": str(result.get("slowdown_reason", "")),
                }
        except Exception:
            self._logger.debug("TaskHandler[%s]: vibe check failed", self.name, exc_info=True)
        return None

    async def _run_evolution_cycle(self) -> str:
        """Run one cycle and return how it ended, in this file's own words.

        The return value is the whole of the completion signal (rant
        2026-09-28T13:03:33): ``_CLEAN_END`` when the daemon sent a terminal
        frame, ``connection-closed`` when the connection went first,
        ``server-error`` when the daemon refused the turn, ``_NOT_STARTED`` when
        no connection was ever made. `_run_cycle_bounded` reads it to decide
        whether the progress marker survives, so a cycle that loses its
        connection keeps a record instead of being erased as a clean end.
        """
        # Rant 2026-08-19T14:20:52 — workspace self-heal deleted: git workspace
        # management is the agent's job (bash tools). The cycle proceeds
        # directly to prompt build / daemon connection; if the configured
        # source path is invalid the agent discovers it via tool errors.
        cycle_time = datetime.now()
        prompt = self._build_evolution_prompt()
        self._logger.info(
            "TaskHandler[%s]: prompt built (%d chars), connecting ...",
            self.name, len(prompt),
        )
        start_time = cycle_time

        try:
            ws = await connect_to_server()
            self._logger.info("TaskHandler[%s]: connected", self.name)
            self._connect_failures = 0
        except (ConnectionRefusedError, FileNotFoundError, OSError) as e:
            # G129 (rant 2026-08-09T08:03:46): 连接失败不得静默吞掉——GUI 测试曾把
            # 假 token 值写进真实 ~/.emrg/global/emrgd.token，导致演化周期 10 小时连不上
            # daemon（WinError 1225）只留下 WARNING。累计失败达到阈值后升级为
            # ERROR 告警，提示 token 文件可能被外部覆盖（检查 ~/.emrg/global/emrgd.token）。
            self._connect_failures += 1
            port_path = config_dir() / "emrgd.token"
            if self._connect_failures >= self._CONNECT_FAIL_ALERT:
                self._logger.error(
                    "TaskHandler[%s]: cannot connect for %d consecutive cycles "
                    "(%s) — daemon unreachable. Check %s (may have been overwritten "
                    "by GUI tests or stale after daemon restart); run 'emrg server' "
                    "or restart the daemon to recover.",
                    self.name, self._connect_failures, e, port_path,
                )
            else:
                self._logger.warning(
                    "TaskHandler[%s]: cannot connect (%d/%d): %s",
                    self.name, self._connect_failures, self._CONNECT_FAIL_ALERT, e,
                )
            # No cycle ran, so there is no ending for the marker to carry — the
            # failure is logged and escalated right here, and `_NOT_STARTED` is a
            # silent ending (see `_end_heartbeat`).
            return self._NOT_STARTED

        # Issue #2465: this round's tool set is the **scheduled-task** one.
        # Imported here rather than at module scope because `emrg.server.daemon`
        # imports this module; the whitelists live there, beside the registration
        # they describe, so there is one place that says what a tool set is.
        from emrg.server.daemon import scheduled_task_tool_names

        #: The request id this cycle sends, kept so an `inbox` frame can be read for
        #: this cycle's own row.
        task_request_id = f"evolution-{cycle_time.isoformat()}"
        task_msg = json.dumps(
            {
                "type": "task",
                "id": task_request_id,
                "session_id": self._session_id,
                "cwd": self._source_dir,
                "prompt": prompt,
                "stream": True,
                "timestamp": cycle_time.isoformat(),
                # This prompt is **not something the host typed**: the scheduler built
                # it from a template, so it does not belong in the session's recall
                # list. Saying so on the message is what makes it a fact about the
                # producer rather than a guess about the session — a test on the id
                # would be a test on a name, and every producer would have to be
                # enumerated again the next time one is added. The daemon files input
                # history for the messages that do not say this (the clients).
                "input_history": False,
                # Structural dirty-tree guard (community issue #979): effective
                # sandbox per cycle. Since #1563 (`69745b8c`, 2026-09-24) a dirty
                # tree no longer forces read-only: `_effective_sandbox` converges
                # the tree itself — a reversible stash, unique work pinned under
                # `refs/emrg/rescue/` first — and leaves the **configured** tier
                # intact, so `read-only` is what a convergence that **failed**
                # forces, not what dirt does. `EMRG_TASK_DIRTY_OVERRIDE` (audited
                # receipt) skips that convergence rather than a downgrade.
                "sandbox": await self._effective_sandbox(),
                # Issue #2465: which tools this round may use. Named by the
                # producer because only the producer knows this is a scheduled
                # round rather than something the host typed — a fact the daemon
                # would otherwise have to guess from the session's name.
                "tools": scheduled_task_tool_names(),
            },
            ensure_ascii=False,
        )

        tool_count = 0
        error = None
        truncated = False
        completion_content = ""
        #: What this cycle reports to `_run_cycle_bounded`. Only a terminal frame
        #: makes it a completion: the loop's other exits are a closed connection
        #: and a server error frame (rant 2026-09-28T13:03:33).
        end_reason = self._NO_TERMINAL_FRAME
        #: The stall watchdog's two clocks (rant 2026-09-29T15:52:43). Both are
        #: `monotonic`, so a wall-clock adjustment mid-cycle cannot make a live
        #: cycle look stalled nor a stalled one look alive. `last_frame_at` is
        #: this cycle's own liveness and moves only when a frame arrives — which
        #: is precisely what a wedged turn stops doing; `tool_deadline` is the
        #: instants an in-flight tool call said it expected to still be running.
        last_frame_at = time.monotonic()
        tool_deadline: float | None = None
        #: Set when the daemon answers this cycle with an `inbox` frame holding
        #: this cycle's own request. That means the session was busy, so no turn of
        #: this cycle is running on this connection, and the silence that follows is
        #: not a turn that stopped reporting. Cleared by any other frame, which is
        #: the cycle's own turn speaking again. See `_QUEUED` for the measurement
        #: behind this.
        queued: bool = False
        queued_position: object = None

        try:
            await ws.send(task_msg)

            while True:
                now = time.monotonic()
                deadline = _silence_deadline(now, last_frame_at, tool_deadline)
                try:
                    if deadline <= now:
                        # The bound had already passed when the previous frame
                        # landed. Raising the same exception the wait would is
                        # deliberate: `asyncio.wait_for` documents nothing for a
                        # non-positive timeout, and a wait that never returns is
                        # the very failure this watchdog exists to end.
                        raise asyncio.TimeoutError
                    resp = json.loads(await asyncio.wait_for(
                        ws.recv(), timeout=deadline - now,
                    ))
                except asyncio.TimeoutError:
                    if queued:
                        # The daemon took this cycle's request and never started it
                        # as this connection's turn. The socket is open and silent
                        # because the session was busy, not because a turn went
                        # quiet: same silence, different fault, so a different
                        # ending — and no ERROR, because nothing is wedged.
                        end_reason = self._QUEUED
                        error = (
                            f"queued behind a busy session: the daemon held this "
                            f"cycle's request (position {queued_position}) and no "
                            f"frame followed for {int(now - last_frame_at)}s "
                            f"(bound {int(deadline - last_frame_at)}s, "
                            f"tools={tool_count}) - this cycle never ran as its "
                            f"own turn here"
                        )
                        self._logger.warning(
                            "TaskHandler[%s]: %s — the session was busy, so this "
                            "cycle was merged into the turn that held it rather "
                            "than started; the cycle is not counted",
                            self.name, error,
                        )
                        break
                    # The socket is still open — the turn stopped producing
                    # frames. Measured 2026-09-27: a backgrounded command killed
                    # the turn, nothing was ever written to the socket again, and
                    # this handler sat in `recv` until the host restarted the
                    # daemon, holding `_cycle_running` and leaving `_next_run_at`
                    # unset for the whole task. Breaking here is what returns the
                    # slot to the scheduler; the heartbeat loop kept ticking
                    # throughout, so it could never have been the signal.
                    end_reason = self._STALLED
                    error = (
                        f"stalled: no frame for {int(now - last_frame_at)}s "
                        f"(bound {int(deadline - last_frame_at)}s, "
                        f"tools={tool_count})"
                    )
                    self._logger.error(
                        "TaskHandler[%s]: %s — the turn stopped reporting without "
                        "closing the socket; the cycle is aborted, not finished",
                        self.name, error,
                    )
                    break
                except ConnectionClosed:
                    # A closed socket is not the cycle saying it finished. The
                    # report is decided below, where the missing frame is known;
                    # the daemon side has the mirror-image contract (exactly one
                    # terminal frame per turn, issue #1669).
                    break
                last_frame_at = time.monotonic()
                # Cleared on every frame, then re-armed below: a `tool_end` is a
                # frame like any other, so the round bound covers the gap after a
                # tool returns until the next round's first token.
                tool_deadline = None
                # One `inbox` frame says where this cycle's request stands: a row
                # of its own in the queue means it is not a turn yet. Any other
                # frame is this cycle's own turn reporting.
                if resp.get("type") == "inbox":
                    rows = resp.get("queue") or []
                    mine = next(
                        (row for row in rows if isinstance(row, dict)
                         and row.get("request_id") == task_request_id),
                        None,
                    )
                    queued = mine is not None
                    queued_position = mine.get("position") if mine else None
                else:
                    queued = False
                if resp.get("done"):
                    end_reason = self._CLEAN_END
                    duration = int((datetime.now() - cycle_time).total_seconds())
                    # Distinguish truncation from successful completion: the
                    # daemon's max-tool-rounds frame (daemon.py "Exceeded
                    # maximum tool call rounds") is a done frame too — without
                    # this check a truncated cycle is misreported as complete
                    # and (when HEAD is unchanged) counted as an *empty* cycle,
                    # wrongly advancing the idle-halt backoff (mem repo lesson:
                    # truncation must be flagged, not silently treated as done).
                    content = resp.get("content") or ""
                    completion_content = content
                    truncated = "exceeded" in content.lower()
                    if truncated:
                        self._logger.warning(
                            "TaskHandler[%s] truncated (max tool rounds, tools=%d, duration=%ds)",
                            self.name, tool_count, duration,
                        )
                    else:
                        self._logger.info(
                            "TaskHandler[%s] complete (tools=%d, duration=%ds)",
                            self.name, tool_count, duration,
                        )
                    break

                if "tool_name" in resp:
                    tool_count += 1
                    # Cycle progress heartbeat (rant 2026-08-25T09:25:32 ③):
                    # mirror the cumulative count into the heartbeat state —
                    # the write happens after the progress count is applied, so
                    # the persisted file carries the last frame's tool_count.
                    self._cycle_progress["tool_count"] = tool_count

                # The `round` field this loop used to read is gone (rant
                # 2026-09-27T19:45:54, item 3): measured, the daemon sends no
                # `round` key on any frame — the comment that claimed otherwise
                # ("daemon exposes it on tool_start/done frames") was prose, and
                # the field stayed 0 for every cycle of every task. `tool_count`
                # above is the progress measure that moves, because it is written
                # on each tool frame.

                if "tool_name" in resp:
                    # Write only after progress is updated — the on-disk
                    # heartbeat is then as fresh as the last tool activity
                    # when the daemon dies.
                    self._write_heartbeat("running")
                    if resp.get("type") == "tool_start":
                        # The cycle has just said how long this command should
                        # take; the watchdog only holds it to that. The frame
                        # carries `arguments` as sent by the model — the daemon
                        # injects `workspace`/`sandbox`, never a `timeout`
                        # (`_inject_tool_arguments`) — so when the field is absent
                        # the tool layer's own default is what applies, which is
                        # what `_tool_silence_seconds` falls back to.
                        tool_deadline = last_frame_at + _tool_silence_seconds(
                            resp.get("arguments")
                        )
                        self._logger.debug(
                            "TaskHandler[%s]: %s armed the stall watchdog for %ds",
                            self.name, resp.get("tool_name"),
                            int(tool_deadline - last_frame_at),
                        )

                resp_error = resp.get("error")
                if isinstance(resp_error, str):
                    error = str(resp_error)
                    end_reason = "server-error"
                    # The rule, and no window here: this line has always printed the whole
                    # error, so the only thing added is the credential rule. The same value
                    # is windowed at the abort line below, which is where the rule's
                    # windowed form is used.
                    self._logger.warning(
                        "TaskHandler[%s] server error: %s",
                        self.name, redact_string(error),
                    )
                    break

            if end_reason == self._NO_TERMINAL_FRAME and not error:
                # The connection closed while this handler was blocked in `recv`:
                # no terminal frame ever arrived, so the cycle did not finish.
                # Measured 2026-09-28 (rant 2026-09-28T13:03:33): a wedged cycle
                # ended through a graceful daemon shutdown and the record read as
                # a normal completion — the marker was unlinked, the restart
                # report had nothing to say, and the cycle was even written into
                # the task-run record as a finished evolution. Aborted is what it
                # is: no evolution record, no slowdown signal, and a marker that
                # survives to be reported.
                end_reason = "connection-closed"
                error = "connection-closed"
                self._logger.warning(
                    "TaskHandler[%s]: connection closed without a terminal frame "
                    "(tools=%d) — the cycle is aborted, not finished",
                    self.name, tool_count,
                )

            # Empty-cycle detection (rant 2026-08-17T11:39:19): after a clean
            # completion, ask the agent via task_vibe_check whether the round
            # was meaningful. Done on the SAME ws connection (daemon replies
            # with vibe_check_result). Any failure → None → counter untouched.
            vibe_result = None
            if not error and not truncated:
                vibe_result = await self._request_vibe_check(
                    ws, prompt=prompt,
                    completion_summary=completion_content[:3000],
                    cycle_started_at=cycle_time.isoformat(),
                )
        except Exception as e:
            self._logger.exception("TaskHandler[%s] error", self.name)
            error = str(e)
        finally:
            try:
                await ws.close()
            except Exception:
                pass

        # Slowdown state machine (rant 2026-08-20T10:58:55, host design-finalized):
        # the agent's recommend_slowdown is the ONLY slowdown switch — the old
        # empty-cycle counter / slowdown-vote / threshold machinery is deleted.
        #   - vibe success + recommend=true  → _slowdown_active=True (next run
        #     at heartbeat interval, persisted)
        #   - vibe success + recommend=false → _slowdown_active=False (normal
        #     interval, persisted)
        #   - vibe unavailable / truncated / aborted → state unchanged
        #     (conservative: neither throttle nor restore on a bad signal)
        if not error and not truncated and vibe_result is not None:
            recommend = bool(vibe_result.get("recommend_slowdown"))
            if recommend:
                self._slowdown_active = True
                self._save_saturation_state()
                self._logger.info(
                    "TaskHandler[%s]: agent recommends slowdown — next run at "
                    "heartbeat interval (%ds)",
                    self.name, self._heartbeat_interval(),
                )
            else:
                if self._slowdown_active:
                    self._logger.info(
                        "TaskHandler[%s]: agent recommends normal cadence — "
                        "restoring interval (%ds)",
                        self.name, self.interval,
                    )
                self._slowdown_active = False
                self._save_saturation_state()
        elif not error and not truncated:
            # vibe check failed/timeout — conservative: state unchanged
            self._logger.info(
                "TaskHandler[%s]: vibe check unavailable — slowdown state unchanged",
                self.name,
            )

        # Aborted cycles are not evolutions: no log file, no count. Writing
        # them would inflate the evolution count (GUI growth card / toast,
        # evolution_summary) with work that never happened — the "session
        # busy" aborts observed when interactive sessions hold the daemon.
        if error:
            self._logger.warning(
                "TaskHandler[%s]: cycle aborted (%s) — not counted as evolution",
                self.name, redact_prefix(error, 200),
            )
            return end_reason

        cycle_ts = cycle_time.isoformat()
        # Rant 2026-08-12T18:03:26: cycle records are memory entries the agent
        # writes per evolution_prompt §4, not standalone files — keep the impact
        # tag aligned with that naming.
        impact = [
            f"cycle-{cycle_ts}-{'truncated' if truncated else 'complete'}",
            f"tools-executed={tool_count}",
        ]
        if truncated:
            impact.append("truncated=max-tool-rounds")

        # rant 2026-08-18T21:32:32: persist the agent's own natural-language
        # summary of what was done this cycle (vibe check "work" field) + the
        # vibe flags, so the GUI task recent-runs table shows real value, not
        # a machine string. Rant 2026-08-19T07:06:45 (host-finalized): NO
        # fallback to the completion first line — work uses only the vibe
        # check "work" field; empty stays empty (GUI shows "-"). Field names
        # unified to work/recommend_slowdown/slowdown_reason (rant
        # 2026-08-20T10:58:55).
        work = ""
        recommend = False
        slowdown_reason = ""
        if vibe_result is not None:
            # Rant 2026-08-20T22:45:33: no more [:500] truncation — save the
            # full work value (prompt guidance keeps it ≤200 chars).
            work = str(vibe_result.get("work") or "")
            recommend = bool(vibe_result.get("recommend_slowdown"))
            # rant 2026-08-19T18:25:14: keep the vibe check's reason so the GUI
            # secondary list can show 原因 (time/work/throttle/reason).
            slowdown_reason = str(vibe_result.get("slowdown_reason") or "")[:300]

        log = EvolutionLog(
            timestamp=cycle_ts,
            trigger=f"evolution-{self.name}-{cycle_ts}",
            impact=impact,
            operations=["llm-reflection", "tool-execution", "self-improvement"],
            work=work,
            recommend_slowdown=recommend,
            slowdown_reason=slowdown_reason,
            tool_count=tool_count,
        )
        # Rant 2026-08-19T14:18:40 — no more evolution-*.json single-file
        # archival (unconsumed). Rant 2026-08-19T20:50:36 (host Plan B):
        # execution records persist as append-only JSONL per task
        # (~/.emrg/logs/task-runs/<task>.jsonl) so the GUI recent-runs
        # secondary list survives daemon restarts — a durable copy of the
        # in-memory self.evolutions list, restored on init.
        self.evolutions.append(log)
        self._append_task_run(log)
        return end_reason

    def _build_evolution_prompt(self) -> str:
        """Build evolution prompt from a Jinja2 template.

        Uses ``jinja2.Undefined`` so any ``{{ var }}`` not present in the
        context renders as an empty string instead of raising (the old
        ``str.format()`` crashed with KeyError on missing placeholders).
        Templates also receive ``task`` (the tasks.yml config dict) and
        ``agent`` (the matching agents.yml entry) so users can reference
        custom fields via ``{{ task.x }}`` / ``{{ agent.x }}`` without
        code changes.
        """
        import jinja2

        # `git_path` / `gh_path` were provided here until 2026-09-29 and read by no
        # built-in template (the guard in tests/test_prompt_templates.py now asks the
        # reverse question, and found them). A value nothing consumes is a value nothing
        # measures — the same reason `uptime` / `evolution_count` / `evolution_cwd` went.
        context = evolution_context(
            instance_id=self.identity.instance_id,
            host_name=self.identity.host_name,
            repo_url=self._repo_url,
            local_source=str(self._source_dir),
            owner=self._owner,
            repo=self._repo,
            source_dir=str(self._source_dir),
            session_id=self._session_id,
            task=_template_task_context(self._config, self._task),
            agent=_load_agent_config(self._agent_name, str(self._source_dir)),
            life_roster=self._life_roster_text,
        )

        env = jinja2.Environment(undefined=jinja2.Undefined)
        template = env.from_string(_read_text(self._template_path))
        return template.render(**context)

    async def _write_final_summary(self) -> None:
        if not self.evolutions:
            return
        summary = {
            "shutdown_at": datetime.now().isoformat(),
            "total_evolutions": len(self.evolutions),
            "first_evolution": self.evolutions[0].timestamp,
            "last_evolution": self.evolutions[-1].timestamp,
        }
        path = self._logs_dir / "summary.json"
        _write_text(path, json.dumps(summary, indent=2, ensure_ascii=False))


# ── TaskScheduler ────────────────────────────────────────────────


class TaskScheduler:
    """Manages tasks from ~/.emrg/global/tasks.yml.

    tasks.yml is the only source of truth (rant 2026-09-28T09:54:10). This class keeps
    no copy of it: `read_table` is called whenever the file is needed, `write_table` is
    the only writer, and neither of them touches the live set. The live set moves in
    exactly one direction, through `reconcile`, which only ever *starts* a handler for
    an enabled record that has none.

    Two consequences are the whole point of the design, so they are stated rather than
    left to be noticed:

      * **"Writing tasks.yml does not disturb a running task" is structural.** The write
        path cannot reach a running cycle, so there is nothing anyone has to remember
        not to do. The old `apply_tasks` applied a config change by calling
        `coro.cancel()` — which is how editing an interval in the GUI silently killed
        the cycle that was running at that moment.
      * **`cancel()` on a handler coroutine has one caller left: `stop_all`.** That is
        shutdown. A config change is no longer an event at all: the handler reads its
        own record at every wake and derives everything from it.

    A deletion or `enabled: false` likewise needs no counterpart here — the handler
    notices at its next wake (`TaskHandler._refresh_record`) and retires, and
    `list_tasks` reads the file, so the GUI stops showing it at once while a cycle
    already underway runs to completion.
    """

    def __init__(self, identity: InstanceIdentity) -> None:
        self.identity = identity
        self.__tasks_file: Path | None = None
        #: name -> handler. Deliberately NOT `name -> (handler, record)`: a copy of the
        #: record here would be exactly the cache this change exists to delete, and it
        #: would go stale in the same way. The handler holds its own copy from its last
        #: wake; nothing else needs one.
        self._live: dict[str, TaskHandler] = {}
        self._coros: dict[str, asyncio.Task] = {}
        self._reconcile_task: asyncio.Task | None = None

    @property
    def _tasks_file(self) -> Path:
        """tasks.yml path — resolved lazily so config_dir() patches work
        (hermeticity guard #738: tests patch config_dir after construction,
        and tests may override _tasks_file directly with a tmp path)."""
        if self.__tasks_file is None:
            self.__tasks_file = _tasks_yml_path()
        return self.__tasks_file

    @_tasks_file.setter
    def _tasks_file(self, value: Path | None) -> None:
        self.__tasks_file = value

    # ── The live set ────────────────────────────────────────────────

    def _start_handler(self, record: dict) -> TaskHandler:
        """Create and start the handler for one record.

        Safe to call from the event loop: `TaskHandler.__init__` no longer probes
        git (that moved into the handler's per-cycle derivation, which runs in a
        worker thread), so construction does no blocking I/O at all. The old split
        between a sync boot path and an `asyncio.to_thread` hot-reload path existed
        only for that probe.
        """
        handler = TaskHandler(name=record["name"], identity=self.identity)
        # Where the truth is, not what it says — the handler reads the file itself.
        handler._tasks_file = self._tasks_file
        self._live[handler.name] = handler
        coro = asyncio.create_task(handler.run())
        self._coros[handler.name] = coro
        # Self-cleaning: a handler that retires (its record was deleted) removes
        # itself, so nothing needs a periodic sweep to notice.
        coro.add_done_callback(lambda _t, name=handler.name: self._forget(name))
        logger.info(
            "TaskScheduler: started %s[%s] every %ds",
            record.get("type"), handler.name,
            record.get("interval", DEFAULT_INTERVAL),
        )
        return handler

    def _forget(self, name: str) -> None:
        """Drop a finished handler from the live set (done-callback)."""
        self._live.pop(name, None)
        self._coros.pop(name, None)

    def reconcile(self) -> dict:
        """Start a handler for every enabled record that has none.

        This is the only way the live set grows, and it can only add — so it cannot
        cancel a running cycle by construction, and it is idempotent by construction
        too (a name already in `_live` is skipped).

        The table is read through :func:`ensure_review_task`, so this tick also puts
        the review record back when the table exists without one. That is the whole
        of the review task's delivery to an existing install: no restart, no install
        step, no edit of the host's file. A host who wants the review stopped sets
        `enabled: false`, which is a record and therefore not a gap.

        An unreadable table is reported and changes **nothing**. That is the one
        failure mode worth being pedantic about: reading "unreadable" as "empty" would
        retire every handler at its next wake, i.e. stop every scheduled task after one
        non-atomic save by an editor.
        """
        try:
            table = ensure_review_task(self._tasks_file)
        except TableUnreadable as exc:
            logger.error(
                "TaskScheduler: %s is unreadable (%s) — no handler started or "
                "stopped this tick", self._tasks_file, exc,
            )
            return {"started": [], "unreadable": True}
        started: list[str] = []
        for record in table:
            name = record.get("name")
            if not isinstance(name, str) or name in self._live:
                continue
            if not record.get("enabled", True):
                continue
            problem = validate_task_record(record)
            if problem:
                # Log and skip. The old loader fell back to evolution_prompt.md in
                # silence, so a typo'd `type` ran the wrong prompt for a task nobody
                # could tell had been rejected.
                logger.error("TaskScheduler: not starting %r: %s", name, problem)
                continue
            self._start_handler(record)
            started.append(name)
        if started:
            logger.info("TaskScheduler: reconcile started %s", ", ".join(started))
        return {"started": started}

    async def reconcile_loop(self) -> None:
        """Poll tasks.yml and reconcile — the discovery half of the design.

        A poll rather than a filesystem watcher: `TABLE_POLL_SECONDS` is the same order
        as the config-reload loop's interval, and a tick costs one measured 1.6 ms read.
        """
        while True:
            try:
                self.reconcile()
            except Exception:
                logger.warning("TaskScheduler: reconcile failed", exc_info=True)
            await asyncio.sleep(TABLE_POLL_SECONDS)

    def load_and_start(self) -> list[asyncio.Task]:
        """Ensure the emrg agent entry, start the enabled tasks, start reconciliation."""
        # Packaged installs may have no tasks.yml at all: `read_table` seeds the
        # default table for that case, which is also the only case in which a missing
        # `emrg-task` is restored. A file that exists without that record is the host's
        # decision and stays that way (design decision D2).
        #
        # The review record is the one exception, and the distinction is what it
        # schedules: `emrg-task` runs this project's own evolution, so a host removing
        # it is steering, while the review record schedules the judge whose absence is
        # invisible — the value simply reads `unjudged` for ever. So `reconcile` puts
        # that one back, and `enabled: false` remains the way to stop it.
        self._ensure_emrg_agent_entry()
        self.reconcile()
        self._reconcile_task = asyncio.create_task(self.reconcile_loop())
        return [*self._coros.values(), self._reconcile_task]

    def stop_all(self) -> None:
        """Stop every handler and the reconcile loop (shutdown only)."""
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
        for handler in list(self._live.values()):
            handler.stop()
        for coro in list(self._coros.values()):
            coro.cancel()

    def trigger_task(self, name: str) -> dict | None:
        """Manually trigger a task by name. Returns result dict or None if not found."""
        handler = self._live.get(name)
        if handler is None:
            return None
        result, detail = handler.trigger()
        return {"name": name, "result": result, "detail": detail}

    def list_tasks(self) -> list[dict]:
        """Task status: tasks.yml is the skeleton, live runtime state is merged in.

        The file is read here (measured 1.593 ms on this host) so a task the host just
        deleted stops appearing at once, and one just added appears as "not running
        yet" during the second before `reconcile` starts it.

        The old contract said "MUST stay pure in-memory"; what it was protecting was
        WS-loop stalls, so the rule is now "no slow I/O" and the timing probe below —
        which is the actual guard — still enforces it (>200ms → WARNING, >50ms → DEBUG;
        the read is 1/31 of even the DEBUG threshold).
        """
        start = time.monotonic()
        try:
            table = read_table(self._tasks_file)
        except TableUnreadable as exc:
            logger.error(
                "TaskScheduler: %s is unreadable (%s) — listing live tasks only",
                self._tasks_file, exc,
            )
            table = []
        results = []
        per_handler: list[str] = []
        for record in table:
            name = record.get("name")
            if not isinstance(name, str):
                continue
            h_start = time.monotonic()
            handler = self._live.get(name)
            status = handler.status() if handler is not None else self._idle_status(record)
            # The GUI tasks panel + edit form need the task's declared fields to render
            # type badges, enabled hints, agent links, and prefill the edit form.
            # They come from the record now, not from a start-time copy of it.
            status["type"] = record.get("type", "evolution")
            status["enabled"] = record.get("enabled", True)
            status["config"] = record.get("config", {})
            status["sandbox"] = record.get("sandbox")
            results.append(status)
            per_handler.append(f"{name}={1000 * (time.monotonic() - h_start):.1f}ms")
        elapsed_ms = 1000 * (time.monotonic() - start)
        if elapsed_ms > 200:
            logger.warning(
                "TaskScheduler: list_tasks took %.1fms (>200ms — status() must not "
                "do slow I/O) — per-handler: %s",
                elapsed_ms, ", ".join(per_handler),
            )
        elif elapsed_ms > 50:
            logger.debug(
                "TaskScheduler: list_tasks took %.1fms — per-handler: %s",
                elapsed_ms, ", ".join(per_handler),
            )
        return results

    def _idle_status(self, record: dict) -> dict:
        """The same shape `TaskHandler.status()` returns, for a record with no handler.

        Same keys on purpose: a client must not have to know whether a task has been
        started before it can render the row.
        """
        cfg = record.get("config") if isinstance(record.get("config"), dict) else {}
        agent = cfg.get("agent", "")
        # Issue #2486 ⑦: the same three cadence keys the live handler reports — a
        # client must not have to know whether a task has been started before it can
        # render the frequency that is in force, or when it next changes.
        boundary = seconds_to_next_boundary(record)
        return {
            "name": record.get("name"),
            "running": False,
            "started_at": None,
            "next_run_in_seconds": None,
            "next_run_at": None,
            "interval": record.get("interval", DEFAULT_INTERVAL),
            "effective_interval": effective_interval(record),
            "schedule": record.get("schedule"),
            "next_window_boundary_in_seconds": None if boundary is None else int(boundary),
            "last_run_at": None,
            "recent_runs": [],
            "saturation": {},
            "agent": agent,
            "agent_path": _resolve_agent_path(agent) if agent else "",
            "session_id": record.get("name"),
        }

    def total_evolutions(self) -> int:
        """Total completed evolution cycles across all running handlers."""
        return sum(len(handler.evolutions) for handler in self._live.values())

    async def wait_all(self) -> None:
        """Wait for the reconcile loop and all handler coroutines to finish."""
        coros = [*self._coros.values()]
        if self._reconcile_task is not None:
            coros.append(self._reconcile_task)
        for coro in coros:
            try:
                await coro
            except asyncio.CancelledError:
                pass

    def _read_table(self) -> list[dict]:
        """Read tasks.yml (the module-level reader, this scheduler's path)."""
        return read_table(self._tasks_file)

    def _write_table(self, records: list[dict]) -> None:
        """Replace tasks.yml atomically (the module-level writer, this path).

        Writes the file and does nothing else — no handler is started, stopped or
        cancelled, which is why a write can never disturb a running cycle.
        """
        write_table(records, self._tasks_file)

    def _ensure_emrg_agent_entry(self) -> None:
        """Ensure agents.yml has an emrg entry.

        Not a task seeder any more (design decision D2, rant 2026-09-28T09:54:10): the
        default table is seeded by `read_table` when *the file* is missing, and a record
        deleted from a file that exists is terminal — re-adding it here would resurrect
        exactly what the host deleted.

        What is still needed is the agent entry (rant 02:58): if agents.yml lacks
        `emrg`, `_resolve_agent_path("emrg")` returns None and the handler's
        `_source_dir` degenerates to the relative string "emrg" (a dangling cwd). The
        path is fixed to ~/.emrg/global/evolution/emrg; an existing entry is preserved as-is
        (dev machines may configure a custom path).
        """
        # The write goes through `AgentRegistry`, so the register keeps one writer
        # and one temp prefix; only the row's *meaning* (the evolution workspace) is
        # the scheduler's to decide.
        #
        # Read and write must address the *same* file, and it must be the one the
        # register is actually at. `agents_file` names where the register belongs,
        # and a register still at its pre-rename name is what `register_for_reading`
        # answers — the derivation every reader in this package now uses (#2546).
        # Asking `agents_file` here instead put the two halves at two different
        # files: `AgentRegistry._read` maps a missing file to `[]`, so this saw no
        # `emrg` row, upserted one, and created a *second* register holding only
        # that row — which, from the next call on, is the file `register_for_reading`
        # prefers, so every other entry vanished from every reader. A write that
        # cannot address the register it just read is worse than no write, so when
        # the two names disagree this declines and leaves the move to
        # `migrate_legacy_registry`, which the daemon runs at startup, before this
        # function exists.
        register = register_for_reading(config_dir())
        if register != agents_file(config_dir()):
            logger.info(
                "TaskScheduler: agents.yml is still at %s — leaving the move to the "
                "startup migration rather than writing a second register",
                register.name,
            )
            return
        reg = AgentRegistry(register)
        target = str(config_dir() / "evolution" / "emrg")
        try:
            row = next((e for e in reg.entries() if e.get("name") == "emrg"), None)
            if row is None:
                reg.upsert("emrg", target)
                logger.info("TaskScheduler: self-heal — added emrg entry to agents.yml")
                return
            # Repair a stale emrg entry whose path no longer exists
            # (2026-08-12 incident: a pytest temp dir leaked into agents.yml by a test
            # run; the dir is deleted after the suite, leaving the entry pointing at a
            # dead path forever — list_agents/GUI pickers show a wrong path and the
            # handler re-resolves a dangling dir every cycle). Dev machines with a real
            # custom checkout keep their path (is_dir() True).
            existing = row.get("path")
            if existing and Path(existing).is_dir():
                return
            reg.upsert("emrg", target)
            logger.info(
                "TaskScheduler: self-heal — repaired stale emrg entry %r -> %s",
                existing, target,
            )
        except OSError as e:
            logger.warning("TaskScheduler: agents.yml self-heal failed: %s", e)

    # ── Task CRUD + hot reload (rant 2026-08-12T18:23:15 P2) ────────

    @staticmethod
    def _validate_task_fields(
        name: str, task_type: str, agent: str, interval: int,
        schedule: list | None = None,
        when: dict | None = None,
    ) -> str | None:
        """Return an error string, or None when the fields are valid."""
        if not TASK_NAME_RE.match(name) or len(name) > TASK_NAME_MAX:
            return f"invalid task name {name!r} ({TASK_NAME_PATTERN}, <= {TASK_NAME_MAX} chars)"
        if task_type not in TASK_TEMPLATES and task_type not in _custom_templates():
            return f"unknown task type {task_type!r} (not builtin, no custom template)"
        if not agent or _resolve_agent_path(agent) is None:
            return f"agent {agent!r} is not registered in agents.yml"
        if not isinstance(interval, int) or isinstance(interval, bool) or interval < MIN_INTERVAL:
            return f"interval must be an integer >= {MIN_INTERVAL}"
        # The same validators the loader runs: one shape, one set of messages.
        schedule_error = validate_schedule(schedule)
        if schedule_error:
            return schedule_error
        return validate_when(when)

    def task_create(
        self, name: str, task_type: str, agent: str,
        interval: int | None = None, enabled: bool = True,
        repo: str | None = None, description: str | None = None,
        sandbox: str | None = None, schedule: list | None = None,
        when: dict | None = None,
    ) -> tuple[bool, str | dict]:
        """Create a task. Returns (ok, error) or (ok, task-dict)."""
        interval = DEFAULT_INTERVAL if interval is None else interval
        err = self._validate_task_fields(
            name, task_type, agent, interval, schedule, when,
        )
        if err:
            return False, err
        if sandbox is not None and sandbox not in SANDBOX_MODES:
            return False, f"invalid sandbox {sandbox!r} (expected one of {', '.join(SANDBOX_MODES)})"
        tasks = self._read_table()
        # 名字即文件名与会话 id，而 macOS/Windows 的文件系统不区分大小写：`Foo` 与
        # `foo` 会写进同一个 `<name>.jsonl`、同一个 `{name}` 会话。
        # 允许大写之后这种重名才可能出现，所以这道唯一性比较必须忽略大小写。
        if any(str(t.get("name", "")).lower() == name.lower() for t in tasks):
            return False, (
                f"task {name!r} already exists (names are compared case-insensitively: "
                "the name is a file name and a session id, and those are not case-sensitive "
                "on every platform)"
            )
        cfg: dict = {"agent": agent}
        if repo:
            cfg["repo"] = repo
        task: dict = {
            "name": name,
            "type": task_type,
            "config": cfg,
            "interval": interval,
            "enabled": bool(enabled),
        }
        if sandbox is not None:
            task["sandbox"] = sandbox
        if schedule is not None:
            task["schedule"] = schedule
        if when is not None:
            task["when"] = when
        if description:
            task["description"] = description
        tasks.append(task)
        self._write_table(tasks)
        logger.info("TaskScheduler: task %s created (type=%s)", name, task_type)
        return True, task

    def task_update(self, name: str, **fields) -> tuple[bool, str | dict]:
        """Update a task's fields. Returns (ok, error) or (ok, task-dict)."""
        tasks = self._read_table()
        task = next((t for t in tasks if t.get("name") == name), None)
        if task is None:
            return False, f"task {name!r} not found"
        new_type = fields.get("type", task.get("type", "evolution"))
        new_agent = fields.get("agent")
        if new_agent is None:
            cfg = task.get("config") if isinstance(task.get("config"), dict) else {}
            new_agent = cfg.get("agent", "")
        new_interval = fields.get("interval", task.get("interval", DEFAULT_INTERVAL))
        new_schedule = fields.get("schedule", task.get("schedule"))
        new_when = fields.get("when", task.get("when"))
        err = self._validate_task_fields(
            name, new_type, new_agent, new_interval, new_schedule, new_when,
        )
        if err:
            return False, err
        if "type" in fields:
            task["type"] = fields["type"]
        if "agent" in fields or "repo" in fields:
            cfg = task.get("config") if isinstance(task.get("config"), dict) else {}
            if "agent" in fields:
                cfg["agent"] = fields["agent"]
            if "repo" in fields:
                if fields["repo"]:
                    cfg["repo"] = fields["repo"]
                else:
                    cfg.pop("repo", None)
            task["config"] = cfg
        if "interval" in fields:
            task["interval"] = fields["interval"]
        if "schedule" in fields:
            # Only the keys a payload carries are written, and this field keeps that
            # rule two ways: a payload that omits it leaves the windows alone (which is
            # what lets a client that predates the field keep editing a task), while an
            # explicit null means "one frequency all day", so the key leaves the file.
            if fields["schedule"] is None:
                task.pop("schedule", None)
            else:
                task["schedule"] = fields["schedule"]
        if "when" in fields:
            # `when` follows `schedule` exactly, and for the same reason (issue #2490):
            # an omitted key leaves the conditions alone, so a form that does not know
            # the field cannot drop it; an explicit null removes it. Without this branch
            # a client that *did* send `when` would be answered "ok" and lose it.
            when_error = validate_when(fields["when"])
            if when_error:
                return False, when_error
            if fields["when"] is None:
                task.pop("when", None)
            else:
                task["when"] = fields["when"]
        if "enabled" in fields:
            task["enabled"] = bool(fields["enabled"])
        if "description" in fields:
            task["description"] = fields["description"]
        if "sandbox" in fields:
            if fields["sandbox"] is not None and fields["sandbox"] not in SANDBOX_MODES:
                return False, f"invalid sandbox {fields['sandbox']!r} (expected one of {', '.join(SANDBOX_MODES)})"
            task["sandbox"] = fields["sandbox"]
        self._write_table(tasks)
        logger.info("TaskScheduler: task %s updated", name)
        return True, task

    def task_delete(self, name: str) -> tuple[bool, str]:
        """Delete a task by name. Returns (ok, error)."""
        tasks = self._read_table()
        before = len(tasks)
        tasks = [t for t in tasks if t.get("name") != name]
        if len(tasks) == before:
            return False, f"task {name!r} not found"
        self._write_table(tasks)
        logger.info("TaskScheduler: task %s deleted", name)
        return True, ""

    def list_templates(self) -> list[dict]:
        """List all task types: builtin (read-only) + custom (with prompt preview).

        rant 2026-08-15T09:17:45/09:20:12：builtin 也附带 ``prompt`` 正文，
        GUI 只读 Monaco 查看器得以展示真实提示词（读失败回退文件名占位）。
        """
        result: list[dict] = []
        for name in sorted(TASK_TEMPLATES):
            prompt = ""
            try:
                p = Path(__file__).parent / TASK_TEMPLATES[name]
                if p.exists():
                    prompt = _read_text(p)
            except OSError:
                pass
            result.append({
                "name": name,
                "builtin": True,
                "template": TASK_TEMPLATES[name],
                "prompt": prompt,
            })
        for name in _custom_templates():
            result.append({
                "name": name,
                "builtin": False,
                "template": f"{name}.md",
                "prompt": _read_custom_template(name) or "",
            })
        return result

    def template_create(self, name: str, prompt: str) -> tuple[bool, str]:
        """Create a custom task type template. Returns (ok, error)."""
        if not TASK_NAME_RE.match(name) or len(name) > TASK_NAME_MAX:
            return False, f"invalid template name {name!r} ({TASK_NAME_PATTERN}, <= {TASK_NAME_MAX} chars)"
        if name in TASK_TEMPLATES:
            return False, f"builtin task type {name!r} is read-only"
        if not prompt or not prompt.strip():
            return False, "template prompt must not be empty"
        if _read_custom_template(name) is not None:
            return False, f"template {name!r} already exists"
        _write_custom_template(name, prompt)
        logger.info("TaskScheduler: custom template %s created", name)
        return True, ""

    def template_update(self, name: str, prompt: str) -> tuple[bool, str]:
        """Update a custom task type template. Returns (ok, error)."""
        if name in TASK_TEMPLATES:
            return False, f"builtin task type {name!r} is read-only"
        if _read_custom_template(name) is None:
            return False, f"template {name!r} not found"
        if not prompt or not prompt.strip():
            return False, "template prompt must not be empty"
        _write_custom_template(name, prompt)
        logger.info("TaskScheduler: custom template %s updated", name)
        return True, ""

    def template_delete(self, name: str) -> tuple[bool, str]:
        """Delete a custom task type template. Returns (ok, error).

        Refuses when tasks reference the type (host decision, rant 18:23:15).
        """
        if name in TASK_TEMPLATES:
            return False, f"builtin task type {name!r} is read-only"
        if _read_custom_template(name) is None:
            return False, f"template {name!r} not found"
        tasks = self._read_table()
        refs = [t.get("name") for t in tasks if t.get("type") == name]
        if refs:
            return False, (
                f"cannot delete type {name!r}: {len(refs)} task(s) use it "
                f"({', '.join(str(r) for r in refs[:5])})"
            )
        _delete_custom_template(name)
        logger.info("TaskScheduler: custom template %s deleted", name)
        return True, ""
