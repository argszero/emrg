"""The on-demand release reading (issue #3212).

The subject is the one path in the upgrade module that *wants* to ask GitHub, so every test
here stubs the releases client explicitly: `tests/conftest.py::_guard_upgrade_hermeticity`
turns any real request into an assertion failure, and the stub is what makes the request a
reading instead of a side effect.

Reading is now the whole of the manager: the host pressing the button is the only way a
version comparison is made, and the daemon reads only when that button is pressed.
"""

import asyncio
import time

from emrg.server.upgrade import (
    CHECK_CACHE_SECONDS,
    UpgradeManager,
    is_newer,
    parse_version,
)


def _atom(*releases) -> str:
    """The release feed's own text: one `<entry>` per `(tag, age_seconds)` pair.

    The daemon reads `github.com/…/releases.atom` (see `upgrade.RELEASES_FEED_URL`), so the
    stub answers with the feed itself rather than with the API's JSON: a stub still
    answering JSON would stay green over a reading that can no longer parse its own source.
    """
    entries = []
    for tag, age_seconds in releases:
        updated = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_seconds)
        )
        entries.append(
            "<entry>"
            f"<title>EMRG {tag}</title>"
            f"<updated>{updated}</updated>"
            f'<link rel="alternate" href="https://github.com/argszero/emrg/releases/tag/{tag}"/>'
            "</entry>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(entries) + "</feed>"
    )


class _Feed:
    """The stubbed release feed: one queued outcome per request.

    An outcome is a feed text (a 200 whose body it is), an int (that HTTP status) or an
    exception (a request that never completed). Queued rather than fixed so one test can
    take a good reading and then a failing one from the same manager.
    """

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests: list[str] = []

    def client(self):
        feed = self

        class _Resp:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self.text = body

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url):
                feed.requests.append(url)
                outcome = feed.outcomes.pop(0) if feed.outcomes else []
                if isinstance(outcome, Exception):
                    raise outcome
                if isinstance(outcome, int):
                    return _Resp(outcome, None)
                return _Resp(200, outcome)

        return _Client


def _manager(monkeypatch, feed) -> UpgradeManager:
    """A manager over the stubbed feed."""
    import emrg.server.upgrade as up

    monkeypatch.setattr(up.httpx, "AsyncClient", feed.client())
    return UpgradeManager()


def test_the_reading_answers_with_the_newest_release(monkeypatch):
    """The reading names the newest tag, whether it is newer, and what it compared to."""
    feed = _Feed(_atom(("v0.3.77", 3000), ("v0.3.79", 3000)))
    mgr = _manager(monkeypatch, feed)

    answer = asyncio.run(mgr.check_latest("0.3.78"))

    assert answer["ok"] is True
    assert answer["tag"] == "v0.3.79"
    assert answer["version"] == "0.3.79"
    assert answer["is_newer"] is True
    assert answer["cached"] is False
    assert answer["compare_version"] == "0.3.78"
    assert feed.requests, "the reading must have asked the releases endpoint"


def test_a_second_press_inside_the_window_does_not_ask_again(monkeypatch):
    """The cache is what keeps a button from becoming the rate limit's cause."""
    feed = _Feed(_atom(("v0.3.79", 3000)), _atom(("v9.9.9", 3000)))
    mgr = _manager(monkeypatch, feed)

    first = asyncio.run(mgr.check_latest("0.3.78"))
    second = asyncio.run(mgr.check_latest("0.3.78"))

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["version"] == "0.3.79", "the cache answered, not the second feed entry"
    assert len(feed.requests) == 1, "the second press reached GitHub"


def test_force_bypasses_the_cache(monkeypatch):
    feed = _Feed(_atom(("v0.3.79", 3000)), _atom(("v0.3.80", 3000)))
    mgr = _manager(monkeypatch, feed)

    asyncio.run(mgr.check_latest("0.3.78"))
    forced = asyncio.run(mgr.check_latest("0.3.78", force=True))

    assert forced["version"] == "0.3.80"
    assert forced["cached"] is False
    assert len(feed.requests) == 2


def test_a_failed_reading_is_not_stored_and_keeps_the_last_good_one(monkeypatch):
    """"I could not ask" must not become "there is nothing", nor lose a right answer."""
    feed = _Feed(_atom(("v0.3.79", 3000)), 500)
    mgr = _manager(monkeypatch, feed)

    good = asyncio.run(mgr.check_latest("0.3.78"))
    assert good["ok"] is True

    failed = asyncio.run(mgr.check_latest("0.3.78", force=True))
    assert failed["ok"] is False
    assert failed["error"], "a failure names its cause"
    assert failed["version"] is None
    # The last good reading still stands, with the instant it was taken.
    assert failed["checked_at"] == good["checked_at"]
    assert mgr.last_reading()["version"] == "0.3.79"


def test_an_unreachable_endpoint_is_a_reading_that_names_itself(monkeypatch):
    feed = _Feed(RuntimeError("connection reset"))
    mgr = _manager(monkeypatch, feed)

    answer = asyncio.run(mgr.check_latest("0.3.78"))

    assert answer["ok"] is False
    assert "releases endpoint" in answer["error"]
    assert mgr.last_reading() is None


def test_an_empty_feed_is_not_reported_as_current(monkeypatch):
    """No release in the answer is not "you are up to date" — that is the act-on-able lie."""
    feed = _Feed(_atom())
    mgr = _manager(monkeypatch, feed)

    answer = asyncio.run(mgr.check_latest("0.3.78"))

    assert answer["ok"] is False
    assert mgr.last_reading() is None


def test_the_reading_asks_the_feed_and_not_the_rate_limited_api(monkeypatch):
    """Host 2026-12-29: the check failed with 403 `API rate limit exceeded`.

    `api.github.com` allows 60 unauthenticated requests an hour for a whole network, and the
    GUI's own five-minute heartbeat spent 12 of them. The repository's `.atom` feed carries
    the same tags and dates with no such budget, so the reading must ask it.
    """
    feed = _Feed(_atom(("v0.3.79", 3000)))
    mgr = _manager(monkeypatch, feed)

    answer = asyncio.run(mgr.check_latest("0.3.78"))

    assert answer["ok"] is True
    assert answer["tag"] == "v0.3.79"
    assert feed.requests, "the reading must have asked the feed"
    assert all("api.github.com" not in url for url in feed.requests), feed.requests
    assert all(url.endswith(".atom") for url in feed.requests), feed.requests


def test_nothing_is_known_before_the_first_press():
    """`last_reading` is None, never a stand-in — a pong must not claim a comparison."""
    mgr = UpgradeManager()
    assert mgr.last_reading() is None


def test_is_newer_is_strictly_newer():
    """The reading's verdict is the module's own rule, not a second one written here."""
    assert is_newer(parse_version("v0.3.79"), parse_version("0.3.78")) is True
    assert is_newer(parse_version("v0.3.78"), parse_version("0.3.78")) is False
    assert is_newer(parse_version("v0.3.77"), parse_version("0.3.78")) is False
    assert CHECK_CACHE_SECONDS > 0
