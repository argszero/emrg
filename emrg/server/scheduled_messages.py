"""Scheduled messages: a record kept by the receiving machine, delivered by its daemon.

The record file is ``~/.emrg/global/scheduled-messages.jsonl`` on the machine that owns the
target session. One line is one schedule; that machine's daemon is its only writer and
rewrites the whole file through ``atomic_write_bytes``, exactly as ``emrg/server/inbox.py``
does for a session's inbox.

A rule is ``{start, end, cron}``, every field optional:

* ``start`` — an instant with an offset, and that instant itself counts; absent means "from
  the moment the record was created";
* ``end`` — an instant with an offset, itself included; absent means "until cancelled";
* ``cron`` — five fields (minute, hour, day of month, month, day of week); absent means
  "only at ``start``", which is one message.

The cron parser is written here rather than taken from a library: the spellings this
interface admits (``*``, ``a``, ``a-b``, ``/n``, ``a,b``) are all it needs, and ``croniter``
would bring ``python-dateutil`` with it and leak its extended spellings into the contract.

The weekday field takes 0-7, where 0 and 7 are both Sunday. As in Vixie cron, a day-of-month
and a weekday that are both restricted are alternatives — either one matches — and either
one being ``*`` lets the other decide alone.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from emrg.server.atomic import atomic_write_bytes
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

#: The file's name inside the global root, beside ``auth.json`` and ``agents.yml``.
SCHEDULED_FILENAME = "scheduled-messages.jsonl"

#: Same permission as an inbox row's file.
RECORD_MODE = 0o644

#: The fields one record carries (design §03).
RECORD_FIELDS = (
    "schedule_id", "session_id", "sender", "message",
    "rules", "tz_offset", "next_at", "created_at",
)

#: The fields one rule carries (design §02). Every one of them may be absent.
RULE_FIELDS = ("start", "end", "cron")

#: How far ahead a cron rule is searched for its next match. Eight years covers the longest
#: gap a spelling this interface admits can have — 29 February, four years — and still ends
#: the search for a rule that never matches at all (``0 0 30 2 *``).
_SEARCH_YEARS = 8

#: The names of the five cron fields, in order, for the refusal's own words.
_FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")

#: The domain of each of those five fields. The weekday's upper bound is 7, and 7 folds to 0
#: (Sunday) while it is read.
_FIELD_DOMAINS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

#: The namespace ``uuid5`` derives a letter's ``request_id`` in. A fixed value, so the same
#: record and the same instant give the same id on every run — which is what lets an
#: interrupted delivery be repeated with the repeats dropped by ``append_row``.
_REQUEST_NAMESPACE = uuid.UUID("6f1c6d0e-4a4d-5f0b-9a55-0d2a6a3f0c11")


class ScheduleError(ValueError):
    """A rule, a record or a request the caller sent and this module refuses."""


class CronError(ScheduleError):
    """A cron expression this interface does not admit, with the reason it does not."""


@dataclass(frozen=True)
class Cron:
    """One parsed five-field expression: its five value sets, and which fields were ``*``."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    day_star: bool
    weekday_star: bool

    def matches(self, moment: datetime) -> bool:
        """Whether this moment's wall time is one the expression names."""
        if moment.minute not in self.minutes or moment.hour not in self.hours:
            return False
        if moment.month not in self.months:
            return False
        # Cron's weekday counts from Sunday as 0; Python's counts from Monday as 0.
        weekday = (moment.weekday() + 1) % 7
        day_ok = moment.day in self.days
        weekday_ok = weekday in self.weekdays
        if self.day_star and self.weekday_star:
            return True
        if self.day_star:
            return weekday_ok
        if self.weekday_star:
            return day_ok
        return day_ok or weekday_ok


# ── cron parsing ─────────────────────────────────────────────────────────────


def _parse_field(text: str, index: int) -> tuple[frozenset[int], bool]:
    """One field's values and whether it was a bare ``*``.

    Admits ``*``, ``a``, ``a-b`` and the same with ``/n``, in a comma-separated list. Every
    other spelling is refused with the field's own name and the token that was wrong.
    """
    name = _FIELD_NAMES[index]
    low, high = _FIELD_DOMAINS[index]
    raw = (text or "").strip()
    if not raw:
        raise CronError(f"the {name} field is empty — five fields are required")
    values: set[int] = set()
    star = raw == "*"
    for item in raw.split(","):
        item = item.strip()
        if not item:
            raise CronError(f"the {name} field has an empty item in its list: {text!r}")
        base, _, step_text = item.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(
                    f"the {name} field's step must be a positive number: {item!r}"
                )
            step = int(step_text)
        if base == "*":
            first, last = low, high
        elif "-" in base:
            left, _, right = base.partition("-")
            if not (left.isdigit() and right.isdigit()):
                raise CronError(
                    f"the {name} field's range must be two numbers: {item!r} — spellings "
                    "like L, W and # are not accepted"
                )
            first, last = int(left), int(right)
        elif base.isdigit():
            first = int(base)
            # `a/n` is a range that starts at a and runs to the field's own end.
            last = high if step_text else first
        else:
            raise CronError(
                f"the {name} field does not admit {item!r} — this interface knows `*`, a "
                "number, a range `a-b`, a step `/n` and a comma list of those"
            )
        if first < low or last > high or first > last:
            raise CronError(
                f"the {name} field's value is outside {low}-{high}: {item!r}"
            )
        values.update(range(first, last + 1, step))
    if index == 4 and 7 in values:
        # 7 is Sunday under another spelling, and one day is one value here.
        values.discard(7)
        values.add(0)
    return frozenset(values), star


def parse_cron(expression: str) -> Cron:
    """Parse a five-field expression, or refuse it and say why."""
    if not isinstance(expression, str) or not expression.strip():
        raise CronError("a cron expression cannot be empty")
    text = expression.strip()
    if text.startswith("@"):
        raise CronError(
            f"{text!r} is a shorthand rather than five fields — write minute, hour, day "
            "of month, month and day of week"
        )
    fields = text.split()
    if len(fields) != 5:
        raise CronError(
            "a cron expression has five fields (minute, hour, day of month, month, day "
            f"of week); {text!r} has {len(fields)}"
        )
    parsed = [_parse_field(field, index) for index, field in enumerate(fields)]
    return Cron(
        minutes=parsed[0][0],
        hours=parsed[1][0],
        days=parsed[2][0],
        months=parsed[3][0],
        weekdays=parsed[4][0],
        day_star=parsed[2][1],
        weekday_star=parsed[4][1],
    )


# ── instants ─────────────────────────────────────────────────────────────────


def parse_instant(text: Any, *, what: str = "instant") -> datetime:
    """An ISO instant with an offset, or a refusal that names what was wrong."""
    if isinstance(text, datetime):
        moment = text
    elif isinstance(text, str) and text.strip():
        try:
            moment = datetime.fromisoformat(text.strip())
        except ValueError as exc:
            raise ScheduleError(f"{what} is not an ISO instant: {text!r} ({exc})") from exc
    else:
        raise ScheduleError(f"{what} must be an ISO instant string, got {text!r}")
    if moment.tzinfo is None:
        raise ScheduleError(
            f"{what} must carry a timezone offset — {text!r} has none, so the moment it "
            "names is a different instant on every machine"
        )
    return moment


def parse_offset(text: Any) -> timezone:
    """A ``+08:00`` style offset, as the record stores it."""
    if not isinstance(text, str) or not text.strip():
        raise ScheduleError(f"tz_offset must be an offset like +08:00, got {text!r}")
    raw = text.strip()
    sign = 1
    if raw[0] in "+-":
        sign = -1 if raw[0] == "-" else 1
        raw = raw[1:]
    parts = raw.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise ScheduleError(f"tz_offset must be an offset like +08:00, got {text!r}")
    hours, minutes = int(parts[0]), int(parts[1])
    if hours > 23 or minutes > 59:
        raise ScheduleError(f"tz_offset is out of range: {text!r}")
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def offset_text(moment: datetime) -> str:
    """The ``+08:00`` spelling of a moment's own offset."""
    delta = moment.utcoffset()
    if delta is None:
        raise ScheduleError("a moment without an offset has no offset text")
    total = int(delta.total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def normalize_rules(rules: Any) -> list[dict]:
    """Validate the rules a caller sent and return them as plain JSON-ready dicts.

    Everything a rule can be wrong about is refused here, at the writer, so the receiving
    machine never stores a schedule it cannot compute: an unknown field, a cron the parser
    does not admit, an instant with no offset, an ``end`` before its ``start``.
    """
    if not isinstance(rules, list) or not rules:
        raise ScheduleError("rules must be a list holding at least one rule")
    out: list[dict] = []
    for index, rule in enumerate(rules):
        where = f"rules[{index}]"
        if not isinstance(rule, dict):
            raise ScheduleError(f"{where} must be an object with start, end and cron")
        unknown = sorted(key for key in rule if key not in RULE_FIELDS)
        if unknown:
            raise ScheduleError(
                f"{where} names {', '.join(unknown)} — a rule has only start, end and cron"
            )
        clean: dict = {}
        for key in ("start", "end"):
            value = rule.get(key)
            if value in (None, ""):
                continue
            clean[key] = parse_instant(value, what=f"{where}.{key}").isoformat()
        cron = rule.get("cron")
        if cron not in (None, ""):
            if not isinstance(cron, str):
                raise ScheduleError(f"{where}.cron must be a string, got {cron!r}")
            parse_cron(cron)  # refuses here, with the parser's own words
            clean["cron"] = cron.strip()
        if "start" in clean and "end" in clean:
            if parse_instant(clean["end"]) < parse_instant(clean["start"]):
                raise ScheduleError(
                    f"{where}.end is before its start — a window cannot run backwards"
                )
        out.append(clean)
    return out


def _rule_window(rule: dict, created: datetime) -> tuple[datetime, Optional[datetime]]:
    """A rule's own start and end as instants (an absent end is open-ended)."""
    start = parse_instant(rule["start"]) if rule.get("start") else created
    end = parse_instant(rule["end"]) if rule.get("end") else None
    return start, end


def _days(first: datetime, last: datetime) -> Iterator[Any]:
    """Every calendar day from ``first``'s date to ``last``'s, inclusive."""
    day = first.date()
    while day <= last.date():
        yield day
        day = day + timedelta(days=1)


def rule_instants(
    rule: dict, *, created: datetime, tz: timezone, lo: datetime, hi: datetime,
    limit: Optional[int] = None,
) -> list[datetime]:
    """Every instant of one rule inside ``[lo, hi]``, in order, at most ``limit`` of them.

    ``tz`` is the offset the record was written in: cron matches that offset's wall time,
    which is what keeps a message's moment where it was after the machine's own timezone
    changes.
    """
    start, end = _rule_window(rule, created)
    low = lo if lo > start else start
    high = hi if end is None else min(hi, end)
    if high < low:
        return []
    cron_text = rule.get("cron")
    if not cron_text:
        # One message, at the rule's own start.
        return [start] if lo <= start <= hi else []
    cron = parse_cron(cron_text)
    out: list[datetime] = []
    for day in _days(low.astimezone(tz), high.astimezone(tz)):
        if day.month not in cron.months:
            continue
        weekday = (day.weekday() + 1) % 7
        day_ok = day.day in cron.days
        weekday_ok = weekday in cron.weekdays
        if cron.day_star and cron.weekday_star:
            matched_day = True
        elif cron.day_star:
            matched_day = weekday_ok
        elif cron.weekday_star:
            matched_day = day_ok
        else:
            matched_day = day_ok or weekday_ok
        if not matched_day:
            continue
        for hour in sorted(cron.hours):
            for minute in sorted(cron.minutes):
                moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
                if moment < low or moment > high:
                    continue
                out.append(moment)
                if limit is not None and len(out) >= limit:
                    return out
    return out


def next_moment(
    rules: Iterable[dict], *, created: datetime, tz: timezone, after: datetime,
    inclusive: bool = False,
) -> Optional[datetime]:
    """The earliest instant of these rules at or after ``after``, or ``None`` if there is none.

    ``inclusive`` asks for "at or after"; without it the search starts strictly after
    ``after``, which is what keeps the moment just delivered from coming back as the next one.
    """
    lo = after if inclusive else after + timedelta(microseconds=1)
    hi = lo + timedelta(days=365 * _SEARCH_YEARS)
    best: Optional[datetime] = None
    for rule in rules:
        found = rule_instants(rule, created=created, tz=tz, lo=lo, hi=hi, limit=1)
        if found and (best is None or found[0] < best):
            best = found[0]
    return best


def request_id_for(schedule_id: str, moment: datetime) -> str:
    """The letter's ``request_id``: one id per (schedule, original instant).

    Derived rather than generated, so a delivery interrupted halfway repeats with the same
    ids and ``append_row`` drops the repeats instead of writing a second letter.
    """
    instant = moment.astimezone(timezone.utc).isoformat()
    return str(uuid.uuid5(_REQUEST_NAMESPACE, f"emrg-schedule/{schedule_id}/{instant}"))


# ── the record file ──────────────────────────────────────────────────────────


def records_path() -> Path:
    """Where this machine keeps its scheduled messages."""
    from emrg.config import config_dir

    return config_dir() / SCHEDULED_FILENAME


def _read_lines(path: Path) -> list[str]:
    """The file's lines, or ``[]`` when there is none. Raises for a non-regular path."""
    try:
        kind = non_regular_kind(path)
    except FileNotFoundError:
        return []
    except OSError:
        return []
    if kind is not None:
        raise ScheduleError(f"{path} is {kind}, not a regular file — refusing to open it")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        logger.warning("scheduled messages: could not read %s", path, exc_info=True)
        return []
    return [line for line in text.splitlines() if line.strip()]


def read_records(path: Optional[Path] = None) -> list[dict]:
    """Every record in file order. A line that does not parse is skipped, and said so."""
    target = path or records_path()
    out: list[dict] = []
    for line in _read_lines(target):
        try:
            record = json.loads(line)
        except ValueError:
            logger.warning("scheduled messages: unparseable line skipped: %.80s", line)
            continue
        if not isinstance(record, dict) or not record.get("schedule_id"):
            logger.warning("scheduled messages: row without schedule_id skipped: %.80s", line)
            continue
        out.append(record)
    return out


def write_records(records: list[dict], path: Optional[Path] = None) -> None:
    """Rewrite the whole file, one record per line."""
    target = path or records_path()
    text = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    try:
        atomic_write_bytes(text, target, mode=RECORD_MODE)
    except OSError as exc:
        raise ScheduleError(f"could not write {target}: {exc}") from exc


def build_record(
    *, schedule_id: str, session_id: str, sender: str, message: str, rules: Any,
    now: Optional[datetime] = None,
) -> dict:
    """One record, its ``next_at`` computed here and this machine's offset written down."""
    moment = now or datetime.now().astimezone()
    tz = timezone(moment.utcoffset() or timedelta(0))
    clean = normalize_rules(rules)
    due = next_moment(clean, created=moment, tz=tz, after=moment, inclusive=True)
    if due is None:
        raise ScheduleError(
            "these rules name no moment from now on — no message would ever be sent"
        )
    return {
        "schedule_id": schedule_id,
        "session_id": session_id,
        "sender": sender,
        "message": message,
        "rules": clean,
        "tz_offset": offset_text(moment),
        "next_at": due.astimezone(tz).isoformat(),
        "created_at": moment.isoformat(),
    }


def add_record(record: dict, path: Optional[Path] = None) -> None:
    """Append one record — the file is rewritten whole, as every writer here does."""
    schedule_id = record.get("schedule_id")
    records = [item for item in read_records(path) if item.get("schedule_id") != schedule_id]
    records.append(record)
    write_records(records, path)


def cancel_record(
    schedule_id: str, *, session_id: Optional[str] = None, path: Optional[Path] = None,
) -> bool:
    """Delete one record by its ``schedule_id``; ``False`` when no record had that id."""
    records = read_records(path)
    kept = [
        item for item in records
        if not (
            item.get("schedule_id") == schedule_id
            and (session_id is None or item.get("session_id") == session_id)
        )
    ]
    if len(kept) == len(records):
        return False
    write_records(kept, path)
    return True


def records_for(session_id: str, path: Optional[Path] = None) -> list[dict]:
    """Every record that targets one session, soonest first."""
    mine = [item for item in read_records(path) if item.get("session_id") == session_id]
    return sorted(mine, key=lambda item: str(item.get("next_at") or ""))


# ── due computation ──────────────────────────────────────────────────────────


def due_moments(record: dict, now: datetime) -> list[datetime]:
    """Every moment this record owes at ``now``: its own ``next_at`` up to ``now``, inclusive.

    Two rules that land on one instant are one moment — one message. Each moment comes back
    in the record's own offset, which is the spelling it is written down in.
    """
    next_at = record.get("next_at")
    if not next_at:
        return []
    lo = parse_instant(next_at, what="next_at")
    if lo > now:
        return []
    tz = parse_offset(record.get("tz_offset"))
    created = parse_instant(record.get("created_at"), what="created_at")
    moments: set[datetime] = set()
    for rule in record.get("rules") or []:
        for moment in rule_instants(rule, created=created, tz=tz, lo=lo, hi=now):
            moments.add(moment.astimezone(tz))
    return sorted(moments)


def advance_record(record: dict, now: datetime) -> Optional[dict]:
    """The record with ``next_at`` moved to the first moment after ``now``.

    ``None`` when no rule has a moment left — the caller deletes the whole record then.
    """
    tz = parse_offset(record.get("tz_offset"))
    created = parse_instant(record.get("created_at"), what="created_at")
    nxt = next_moment(record.get("rules") or [], created=created, tz=tz, after=now)
    if nxt is None:
        return None
    updated = dict(record)
    updated["next_at"] = nxt.astimezone(tz).isoformat()
    return updated


def due_records(records: list[dict], now: datetime) -> list[dict]:
    """The records that owe something at ``now``, soonest first, ties broken by id."""
    due: list[dict] = []
    for record in records:
        try:
            nxt = parse_instant(record.get("next_at"), what="next_at")
        except ScheduleError:
            logger.warning(
                "scheduled messages: record %s has no usable next_at, skipped",
                record.get("schedule_id"),
            )
            continue
        if nxt <= now:
            due.append(record)
    return sorted(due, key=lambda item: (str(item.get("next_at") or ""), str(item.get("schedule_id") or "")))
