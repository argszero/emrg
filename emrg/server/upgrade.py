"""On-demand reading of the newest release (issue #3212; auto-upgrade removed, host 2026-12-23).

Nothing here installs anything. The daemon does not poll GitHub and never starts an upgrade by
itself: the host presses 「检查更新」 in the settings page, and this module answers "what is the
newest published release, and is it newer than the version this daemon runs". The GUI main
process downloads that release and applies it (`emrg/gui/main.js`).
"""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional
from urllib.parse import unquote

import httpx

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────
# The repository's release feed: the same releases, served as Atom from github.com itself.
#
# Not api.github.com, and the reason is measured (host 2026-12-29 11:31: `检查更新失败`):
# the API's unauthenticated budget is 60 requests an hour **per network**, shared with every
# other program behind the same address, and this daemon's own 5-minute heartbeat spent 12 of
# them. GitHub answered 403 `x-ratelimit-remaining: 0` while the repository page and this feed
# answered 200 — a check that reads a budget it does not own reports "could not reach" about a
# host that is perfectly reachable.
RELEASES_FEED_URL = "https://github.com/argszero/emrg/releases.atom"
CHECK_TIMEOUT_SECONDS = 10.0
# How long an on-demand reading is reused before the feed is asked again (issue #3212). The
# button can be pressed as often as a host likes and the GUI's heartbeat asks every 5 minutes,
# so the cache is what makes those presses cost one request rather than one each.
CHECK_CACHE_SECONDS = 300

_ATOM = "{http://www.w3.org/2005/Atom}"
_TAG_IN_HREF = re.compile(r"/releases/tag/([^/?#]+)")


def _entries_of(feed: str) -> list:
    """The feed's entries as `{tag_name, published_at}` — the shape the reading reasons over.

    The tag is read from the entry's own link (`…/releases/tag/v0.4.68`) and never from its
    title: GitHub fills the title with the release's *name* when it has one, which is a
    sentence and not a tag. The time is the entry's `<updated>`, which for a release is its
    publish instant — checked against the API's `published_at` for v0.4.64 and v0.4.68 on
    2026-12-29, equal to the second.
    """
    try:
        root = ET.fromstring(feed)
    except ET.ParseError:
        return []
    out = []
    for entry in root.findall(f"{_ATOM}entry"):
        tag = ""
        for link in entry.findall(f"{_ATOM}link"):
            hit = _TAG_IN_HREF.search(link.get("href") or "")
            if hit:
                tag = unquote(hit.group(1))
                break
        if not tag:
            continue
        out.append({
            "tag_name": tag,
            "published_at": (entry.findtext(f"{_ATOM}updated") or "").strip(),
        })
    return out


def parse_version(tag: str) -> tuple:
    """Parse a version tag like 'v0.2.18' into a numeric tuple for comparison.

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


def _published_epoch(published_at: str) -> Optional[float]:
    """ISO published_at → epoch seconds; None on unparseable input."""
    try:
        iso = published_at.replace("Z", "+00:00")
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return None


class UpgradeManager:
    """The newest published release, read on demand.

    The daemon holds one of these for the life of the process; `check_latest` is answered
    from a cached reading for `CHECK_CACHE_SECONDS`, and `last_reading` feeds the `pong`
    a client receives on connect.
    """

    def __init__(self) -> None:
        # The last successful on-demand reading of the releases feed (issue #3212), as
        # `{"tag", "version", "published_at", "checked_at"}`, or None for "never asked".
        # In-memory by design: it caches an *answer*, and a daemon restart is a good
        # reason to ask again rather than a reason to remember what was true before.
        self._latest_reading: Optional[dict] = None

    async def _fetch_releases(self) -> Optional[list]:
        """The feed's entries, or ``None`` for a reading that could not be taken.

        Network failure and a non-200 are one answer here, because every caller does the
        same thing with them: say nothing and ask again when asked again.
        """
        try:
            async with httpx.AsyncClient(
                timeout=CHECK_TIMEOUT_SECONDS, follow_redirects=True
            ) as client:
                resp = await client.get(RELEASES_FEED_URL)
                if resp.status_code != 200:
                    return None
                return _entries_of(resp.text)
        except Exception:
            logger.debug("release reading: fetch failed", exc_info=True)
            return None

    async def check_latest(self, compare_to: str, *, force: bool = False) -> dict:
        """The newest published release, and whether it is newer than ``compare_to``.

        The reading is cached for `CHECK_CACHE_SECONDS`, and the cache holds the **remote
        facts only** — `is_newer` is judged against `compare_to` on every call, so a
        reading of "newer" cannot outlive the version it was about.

        :param compare_to: the version to judge against, without a leading ``v``.
        :param force: bypass the cache, for a caller with its own reason to re-ask.
        :returns: a frame-shaped dict. ``ok`` is False for a reading that was **not taken**,
            and such a failure is never stored: the next press should try again.
        """
        # `time.time`, not a monotonic clock: this instant is compared against a cache
        # window *and* shown to the host as "when this was read", and a wall-clock number
        # is the one both readers understand. A clock step costs at most one extra request.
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
