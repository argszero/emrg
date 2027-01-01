"""`scripts/check-release-orphan-tags.py` -- the fleet reading over the release collection.

`scripts/check-release-published.py` answers one tag. The question this file exists for is
the one no cycle thought to ask: *is any tag on this repository published-less right now?*
It was answered by hand exactly once, and the hand answer was wrong by two: the cycle that
found `v0.3.51`'s skipped release job asked the repository the next cycle and got **three**
orphans -- `v0.3.51`, `v0.3.34`, `v0.3.8` (measured 2026-11-12 against `argszero/emrg`).

What is pinned here, and why each one is a separate arm:

* the **difference** is read from two paginated collections, and both keep `--paginate` and
  a full page size -- this repository holds more than one page of releases, so dropping
  either would report every tag past the first page as an orphan;
* every candidate is **confirmed** by the per-tag endpoint before it is reported, so a
  short collection cannot name a published release as missing; and a candidate the
  endpoint contradicts is `not measurable`, never a fault and never clean;
* the three unusable states (draft, prerelease, no asset) are separate faults, because a
  draft is not an orphan -- it is invisible to `releases/latest`, which is a different
  sentence with a different remedy;
* an empty tag collection is `not measurable`: a scan whose subject is empty has measured
  nothing, which is not the verdict that nothing is wrong.

The fakes never touch the network: `_gh` is replaced by a routing table keyed on the
argument list, and every payload below is shaped like the one the live endpoint returns
(measured 2026-11-12).
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check-release-orphan-tags.py"

REPO = "argszero/emrg"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_release_orphan_tags", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod():
    return _load_module()


@pytest.fixture
def no_baseline(mod, monkeypatch):
    """An empty record, for every arm that is not about the record.

    A recorded row whose tag a fixture leaves out is audited like any other row, so an arm
    that does not mean to exercise the record has to say so -- otherwise its fixture picks
    the subject by accident, and a change to the record reddens an arm about something else
    while looking like a regression in it.
    """
    monkeypatch.setattr(mod, "ABANDONED_TAGS", {})
    return mod


def _baseline(mod, monkeypatch, *tags: str) -> None:
    """Narrow the record to `tags`, in the words production gives them.

    The counterpart of `no_baseline`: that one says "this arm is not about the record", this
    one says "it is about *these* rows". A fixture collection that leaves out a recorded tag is
    audited -- correctly -- as a row that no longer describes the repository, so an arm whose
    subject is the record's behaviour must name the rows it exercises. Inheriting the whole
    dictionary instead couples every such arm to a list that grows: recording one more tag in
    production then reddens arms about something else, and the red reads as a regression in
    them. The real wording is reused, so a row still reads the way a host would see it.
    """
    monkeypatch.setattr(mod, "ABANDONED_TAGS", {t: mod.ABANDONED_TAGS[t] for t in tags})


class FakeGh:
    """`_gh` replaced by a routing table: prefix of argv -> verbatim text or exception."""

    def __init__(self, routes: dict[tuple[str, ...], object]) -> None:
        self.routes = routes
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        for prefix, payload in self.routes.items():
            if tuple(args[: len(prefix)]) == prefix:
                if isinstance(payload, BaseException):
                    raise payload
                return payload  # already text: both readers parse lines themselves
        raise AssertionError(f"unrouted gh call: gh {' '.join(args)}")

    def called(self, *prefix: str) -> bool:
        return any(tuple(c[: len(prefix)]) == prefix for c in self.calls)


#: The two collection reads, by the exact argv prefix each one is asked with. Keying on the
#: full prefix is what lets the pagination arms below assert on it too.
TAGS = ("api", f"repos/{REPO}/tags?per_page=100")
RELEASES = ("api", f"repos/{REPO}/releases?per_page=100")


def _tags(*names: str) -> str:
    return "".join(f"{n}\n" for n in names)


def _releases(*rows: tuple[str, str, str, str]) -> str:
    """rows are (tag, draft, prerelease, assets) -- the @tsv shape the reader parses."""
    return "".join("\t".join(row) + "\n" for row in rows)


def _published(*names: str) -> tuple:
    return tuple((n, "false", "false", "9") for n in names)


def _routes(tags: str, releases: str, extra=None) -> dict:
    routes = {TAGS: tags, RELEASES: releases}
    if extra:
        routes.update(extra)
    return routes


def _check(mod, monkeypatch, capsys, routes, only=None):
    fake = FakeGh(routes)
    monkeypatch.setattr(mod, "_gh", fake)
    code = mod.check(REPO, only)
    return code, capsys.readouterr().out, fake


def _confirmed_absent(mod, tag) -> BaseException:
    """The 404 `_gh` builds from a real call: process code 1, the status in the message."""
    return mod.GhError(1, ["api", f"repos/{REPO}/releases/tags/{tag}"],
                       "gh: Not Found (HTTP 404)", http_status=404)


def _tag_not_found(mod, tag) -> BaseException:
    """The same 404 for a tag ref that does not exist: a collection's absence, confirmed."""
    return mod.GhError(1, ["api", f"repos/{REPO}/git/ref/tags/{tag}"],
                       "gh: Not Found (HTTP 404)", http_status=404)


# --------------------------------------------------------------------------- 0


def test_every_tag_published_is_the_only_pass(mod, monkeypatch, capsys, no_baseline):
    routes = _routes(_tags("v0.3.2", "v0.3.1"), _releases(*_published("v0.3.2", "v0.3.1")))
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 0
    assert out.splitlines()[0] == f"repo: {REPO}"
    assert "tags read: 2" in out
    assert "OK: all 2 tag(s) read carry a published release" in out


# --------------------------------------------------------------------------- 1


def test_a_tag_with_no_release_is_named_with_the_per_tag_reading(
    mod, monkeypatch, capsys, no_baseline
):
    """The whole point: the orphan is named, and the remedy explains it rather than guesses."""
    routes = _routes(
        _tags("v0.3.51", "v0.3.50"),
        _releases(*_published("v0.3.50")),
        {("api", f"repos/{REPO}/releases/tags/v0.3.51"): _confirmed_absent(mod, "v0.3.51")},
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "tag: v0.3.51 -- NO RELEASE" in out
    assert "v0.3.50 -- NO RELEASE" not in out, "a published tag must not be named"
    assert "scripts/check-release-published.py <tag>" in out
    assert "uv run --no-sync python3" in out, "a printed command carries its runner"
    assert fake.called("api", f"repos/{REPO}/releases/tags/v0.3.51")


def test_every_candidate_is_confirmed_so_the_collection_alone_never_convicts(
    mod, monkeypatch, capsys, no_baseline
):
    """Absence read from a collection is a screen; the per-tag call is the verdict."""
    routes = _routes(
        # Two tags outside the recorded baseline: on a recorded tag the verdict is
        # reclassified, and this arm is about the confirmation, not about the record.
        _tags("v0.3.52", "v0.3.51"),
        _releases(),
        {
            ("api", f"repos/{REPO}/releases/tags/v0.3.52"): _confirmed_absent(mod, "v0.3.52"),
            ("api", f"repos/{REPO}/releases/tags/v0.3.51"): _confirmed_absent(mod, "v0.3.51"),
        },
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "tag: v0.3.52 -- NO RELEASE" in out and "tag: v0.3.51 -- NO RELEASE" in out
    assert fake.called("api", f"repos/{REPO}/releases/tags/v0.3.52")
    assert fake.called("api", f"repos/{REPO}/releases/tags/v0.3.51")


def test_a_draft_is_its_own_fault_not_an_orphan(mod, monkeypatch, capsys, no_baseline):
    routes = _routes(
        _tags("v0.3.1"), _releases(("v0.3.1", "true", "false", "8"))
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "release unusable: it is a DRAFT" in out
    assert "NO RELEASE" not in out
    assert not fake.called("api", f"repos/{REPO}/releases/tags/v0.3.1"), (
        "a draft is present in the collection, so there is nothing to confirm"
    )


def test_a_prerelease_is_its_own_fault(mod, monkeypatch, capsys, no_baseline):
    routes = _routes(_tags("v0.3.1"), _releases(("v0.3.1", "false", "true", "9")))
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "PRERELEASE" in out


def test_a_release_with_no_asset_is_a_fault(mod, monkeypatch, capsys, no_baseline):
    """The v0.3.1 incident: eight of nine uploads, and `other side closed`."""
    routes = _routes(_tags("v0.3.1"), _releases(("v0.3.1", "false", "false", "0")))
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "carries no asset" in out


# --------------------------------------------------------------------------- 2


def test_an_empty_tag_collection_is_not_measurable_never_clean(mod, monkeypatch, capsys):
    routes = _routes(_tags(), _releases())
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 2
    assert "no tags at all" in out
    assert "not a pass" in out
    assert "OK" not in out


def test_a_candidate_the_endpoint_contradicts_is_not_measurable(mod, monkeypatch, capsys):
    """The collection was short of its own subject: its premise is gone, so it decides nothing."""
    routes = _routes(
        _tags("v0.3.50"), _releases(), {("api", f"repos/{REPO}/releases/tags/v0.3.50"): "{}"}
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 2
    assert "did not appear in the" in out and "answers that a release exists" in out
    assert "not a pass" in out
    assert "NO RELEASE" not in out, "a contradicted candidate must never be printed as a fault"


def test_a_confirmation_that_fails_to_answer_is_not_measurable(mod, monkeypatch, capsys):
    routes = _routes(
        _tags("v0.3.51"),
        _releases(),
        {
            ("api", f"repos/{REPO}/releases/tags/v0.3.51"): mod.GhError(
                1, ["api"], "gh: Server Error (HTTP 502)", http_status=502
            )
        },
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 2
    assert "not measurable" in out
    assert "FAULT" not in out


def test_gh_missing_is_not_measurable(mod, monkeypatch, capsys):
    def boom(args):
        raise mod.GhError(None, args, "gh is not available on this machine (No such file)")

    monkeypatch.setattr(mod, "_gh", boom)
    code = mod.check(REPO, None)
    out = capsys.readouterr().out
    assert code == 2
    assert "not measurable" in out and "not a pass" in out


def test_an_absent_tag_asked_for_by_name_is_not_measurable(mod, monkeypatch, capsys):
    routes = _routes(_tags("v0.3.50"), _releases(*_published("v0.3.50")))
    code, out, _ = _check(mod, monkeypatch, capsys, routes, only="v9.9.9")
    assert code == 2
    assert "not in the 1 tags read" in out
    assert "nothing was compared" in out


# ---------------------------------------------------------------- the window, which is not
# ---------------------------------------------------------------------------- the subject


def test_both_collections_are_read_paginated_at_a_full_page(
    mod, monkeypatch, capsys, no_baseline
):
    """This repo holds more than one page of releases.

    Dropping `--paginate`, or lowering the page size, makes every tag past the first page
    read as an orphan -- a loud fault about published releases, and the expensive direction
    to be wrong in. Asserted on the argv because that is the only place it is visible.
    """
    routes = _routes(_tags("v0.3.2"), _releases(*_published("v0.3.2")))
    _code, _out, fake = _check(mod, monkeypatch, capsys, routes)
    for prefix in (TAGS, RELEASES):
        call = next(c for c in fake.calls if tuple(c[:2]) == prefix)
        assert "--paginate" in call, f"{prefix} must be read paginated"
        assert "per_page=100" in prefix[1]
        assert call[2] == "--paginate"


def test_the_counts_actually_read_are_printed_before_any_verdict(
    mod, monkeypatch, capsys, no_baseline
):
    """A reading has to name its subject size; a short collection then reads as a short one."""
    routes = _routes(_tags("v0.3.2", "v0.3.1"), _releases(*_published("v0.3.2", "v0.3.1")))
    _code, out, _ = _check(mod, monkeypatch, capsys, routes)
    lines = out.splitlines()
    assert any(l.startswith("tags read: 2") for l in lines)
    assert any(l.startswith("releases read: 2") for l in lines)
    assert "drafts included" in out


def test_a_narrowed_subject_still_reads_the_whole_collection(mod, monkeypatch, capsys):
    """`--tag` narrows what is reported, never what is known: a tag outside a short list
    would otherwise read as an orphan."""
    routes = _routes(_tags("v0.3.51", "v0.3.50"), _releases(*_published("v0.3.50")),
                     {("api", f"repos/{REPO}/releases/tags/v0.3.51"):
                      _confirmed_absent(mod, "v0.3.51")})
    code, out, _ = _check(mod, monkeypatch, capsys, routes, only="v0.3.51")
    assert code == 1
    assert "tags read: 2" in out
    assert "v0.3.50 -- NO RELEASE" not in out


# ------------------------------------------------- the recorded baseline, in both directions
#
# Some tags on this repository will never carry a release: each lost its build and was
# superseded by a published successor. A screen that faults on them for ever is an exit code its
# reader learns to ignore, so they are recorded -- and every arm below pins a way the record must
# NOT grow: an unrecorded tag faults, a row taken away faults, a different fault on a recorded
# tag faults, and a row that stops describing the repository faults -- both ways it can, by
# being contradicted and by naming a tag that is gone. Suppression is one tag's verdict, never a
# class of them.


def test_a_recorded_abandoned_tag_is_named_and_does_not_fault(mod, monkeypatch, capsys):
    """Recorded is not skipped: the per-tag reading still runs, the baseline reclassifies it."""
    _baseline(mod, monkeypatch, "v0.3.8", "v0.3.34")
    routes = _routes(
        _tags("v0.3.8", "v0.3.34", "v0.3.50"),
        _releases(*_published("v0.3.50")),
        {
            ("api", f"repos/{REPO}/releases/tags/v0.3.8"): _confirmed_absent(mod, "v0.3.8"),
            ("api", f"repos/{REPO}/releases/tags/v0.3.34"): _confirmed_absent(mod, "v0.3.34"),
        },
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 0
    assert "v0.3.8 -- ABANDONED" in out, "the record is printed, not silently dropped"
    assert "NO RELEASE" not in out
    assert "FAULT" not in out
    assert "abandoned above carry none by recorded decision" in out
    assert fake.called("api", f"repos/{REPO}/releases/tags/v0.3.8"), (
        "an abandoned tag is still confirmed by the per-tag endpoint: the baseline "
        "reclassifies a verdict it did not take a shortcut around"
    )


def test_an_orphan_outside_the_baseline_still_faults(mod, monkeypatch, capsys):
    """The baseline names specific tags, not a class: anything else keeps the full verdict."""
    _baseline(mod, monkeypatch, "v0.3.8", "v0.3.34")
    routes = _routes(
        _tags("v9.9.9", "v0.3.8", "v0.3.34"),
        _releases(),
        {
            ("api", f"repos/{REPO}/releases/tags/{t}"): _confirmed_absent(mod, t)
            for t in ("v9.9.9", "v0.3.8", "v0.3.34")
        },
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "v9.9.9 -- NO RELEASE" in out
    assert "FAULT: 1 tag(s) with no release" in out, "only the unrecorded orphan is counted"
    assert "2 more carry no release by recorded decision" in out


def test_dropping_a_baseline_row_makes_that_tag_fault_again(mod, monkeypatch, capsys):
    """The other direction: the record is the only thing suppressing it."""
    monkeypatch.setattr(mod, "ABANDONED_TAGS", {})
    routes = _routes(
        _tags("v0.3.8"),
        _releases(),
        {("api", f"repos/{REPO}/releases/tags/v0.3.8"): _confirmed_absent(mod, "v0.3.8")},
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "v0.3.8 -- NO RELEASE" in out
    assert "ABANDONED" not in out


def test_a_tag_beneath_the_newest_published_release_is_superseded_not_faulted(
    mod, monkeypatch, capsys, no_baseline
):
    """A later release already replaced it: named on one line, never a fault, still confirmed."""
    routes = _routes(
        _tags("v0.4.70", "v0.4.79"),
        _releases(*_published("v0.4.79")),
        {("api", f"repos/{REPO}/releases/tags/v0.4.70"): _confirmed_absent(mod, "v0.4.70")},
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 0, "a superseded tag is the state the repository has no work for"
    assert "superseded: 1 tag(s)" in out
    assert "newest published release v0.4.79: v0.4.70" in out
    assert "NO RELEASE" not in out
    assert "FAULT" not in out
    assert fake.called("api", f"repos/{REPO}/releases/tags/v0.4.70"), (
        "the class reclassifies a verdict the per-tag endpoint still had to reach"
    )


def test_an_orphan_at_or_above_the_newest_published_release_still_faults(
    mod, monkeypatch, capsys, no_baseline
):
    """The class sweeps in only what is beneath the newest release: the top orphan is the news."""
    routes = _routes(
        _tags("v0.4.80", "v0.4.70"),
        _releases(*_published("v0.4.79")),
        {
            ("api", f"repos/{REPO}/releases/tags/{t}"): _confirmed_absent(mod, t)
            for t in ("v0.4.80", "v0.4.70")
        },
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "v0.4.80 -- NO RELEASE" in out
    assert "FAULT: 1 tag(s) with no release" in out, "only the tag nothing supersedes is counted"
    line = next(l for l in out.splitlines() if "superseded:" in l)
    assert "v0.4.70" in line
    assert "v0.4.80" not in line, "the faulting tag is never filed under a class that clears it"


def test_a_tag_name_no_version_parses_from_still_faults(mod, monkeypatch, capsys, no_baseline):
    """Fail closed: a name the comparison cannot order is not read as an old version."""
    routes = _routes(
        _tags("nightly", "v0.4.79"),
        _releases(*_published("v0.4.79")),
        {("api", f"repos/{REPO}/releases/tags/nightly"): _confirmed_absent(mod, "nightly")},
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "nightly -- NO RELEASE" in out
    assert "superseded" not in out, "nothing was compared, so no class was reached"


def test_a_draft_release_publishes_nothing_and_supersedes_nothing(
    mod, monkeypatch, capsys, no_baseline
):
    """A draft is not a version anyone runs, so it is not the release that replaced a tag."""
    routes = _routes(
        _tags("v0.4.70"),
        _releases(("v0.4.60", "false", "false", "9"), ("v0.4.80", "true", "false", "9")),
        {("api", f"repos/{REPO}/releases/tags/v0.4.70"): _confirmed_absent(mod, "v0.4.70")},
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "v0.4.70 -- NO RELEASE" in out
    assert "superseded" not in out, "the newest *published* release is v0.4.60, below the tag"


def test_the_baseline_never_suppresses_a_different_fault_on_a_recorded_tag(
    mod, monkeypatch, capsys
):
    """A draft on a recorded tag is a draft, with a draft's remedy and nothing to confirm."""
    _baseline(mod, monkeypatch, "v0.3.8", "v0.3.34")
    routes = _routes(
        _tags("v0.3.8", "v0.3.34"),
        _releases(("v0.3.8", "true", "false", "8")),
        {
            ("api", f"repos/{REPO}/releases/tags/v0.3.34"): _confirmed_absent(mod, "v0.3.34"),
        },
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "release unusable: it is a DRAFT" in out
    assert "v0.3.8 -- ABANDONED" not in out, "the record reclassified nothing here"
    assert not fake.called("api", f"repos/{REPO}/releases/tags/v0.3.8")


def test_a_baseline_row_that_no_longer_describes_the_repository_is_a_fault(
    mod, monkeypatch, capsys
):
    """A suppression that outlives its reason is how a baseline becomes permanent rot."""
    _baseline(mod, monkeypatch, "v0.3.8", "v0.3.34")
    routes = _routes(
        _tags("v0.3.8", "v0.3.34", "v0.3.50"),
        _releases(*_published("v0.3.8", "v0.3.50")),
        {
            ("api", f"repos/{REPO}/releases/tags/v0.3.34"): _confirmed_absent(mod, "v0.3.34"),
        },
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "baseline row: v0.3.8 -- STALE" in out
    assert "remove it from ABANDONED_TAGS" in out
    assert "v0.3.8 -- ABANDONED" not in out, "a tag with a release is not abandoned"


def test_a_baseline_row_for_a_tag_the_collection_no_longer_has_is_a_fault(
    mod, monkeypatch, capsys
):
    """The second way a row stops describing the repository, and it faults for the same reason.

    A gone tag does not make its row true: the row names a tag the repository no longer has,
    so it suppresses nothing and can never be retired by anyone who is not told to retire it.
    The remedy is the same one line the contradicted row's remedy is, so this fault is neither
    permanent nor unactionable -- which is what an asymmetry between the two cases would have
    to rest on. The absence is confirmed on the tag's own ref first, because it was read from
    a collection.
    """
    _baseline(mod, monkeypatch, "v0.3.8", "v0.3.34")
    routes = _routes(
        _tags("v0.3.50"),
        _releases(*_published("v0.3.50")),
        {
            ("api", f"repos/{REPO}/git/ref/tags/{tag}"): _tag_not_found(mod, tag)
            for tag in ("v0.3.8", "v0.3.34")
        },
    )
    code, out, fake = _check(mod, monkeypatch, capsys, routes)
    assert code == 1
    assert "baseline row: v0.3.8 -- STALE" in out, "the row is named with its verdict"
    assert "not among the 1 tags read" in out, "the reason states what was actually read"
    assert "remove it from ABANDONED_TAGS" in out, "the one-line remedy rides the line"
    assert "v0.3.8 -- ABANDONED" not in out, "a tag with no ref is not abandoned by decision"
    assert fake.called("api", f"repos/{REPO}/git/ref/tags/v0.3.8"), (
        "the absence came from a collection, so the tag's own ref confirms it"
    )


def test_a_recorded_tag_the_collection_omits_but_its_ref_reports_is_not_measurable(
    mod, monkeypatch, capsys
):
    """The other direction of the same reading: a short collection must not convict a row.

    A tag collection can be short for a reason that has nothing to do with the tag, and this
    file's rule is that only the per-tag answer convicts. So a row whose tag the ref endpoint
    still reports is `not measurable` -- never a fault telling someone to delete a suppression
    that is still doing its job.
    """
    _baseline(mod, monkeypatch, "v0.3.8")
    routes = _routes(
        _tags("v0.3.50"),
        _releases(*_published("v0.3.50")),
        {("api", f"repos/{REPO}/git/ref/tags/v0.3.8"): "{}"},
    )
    code, out, _ = _check(mod, monkeypatch, capsys, routes)
    assert code == 2
    assert "not measurable" in out
    assert "answers that it exists" in out
    assert "not a pass" in out
    assert "STALE" not in out, "an unconfirmed absence must never be printed as a fault"


def test_the_baseline_is_exactly_the_measured_tags_and_each_carries_its_evidence(mod):
    """The record is a reading, so a reading of it is pinned: every row names its failed run.

    Growing this dict is the decision this arm exists to make deliberate -- a new row is a new
    permanent suppression, and it arrives as an edit to this test as well. The count is not in
    this test's name any more: it read "the two", and a name cannot grow a row, so the tag
    recorded without touching the name would have been the one nobody re-read.
    """
    assert set(mod.ABANDONED_TAGS) == {"v0.3.8", "v0.3.34", "v0.3.70"}
    assert "36956685533" in mod.ABANDONED_TAGS["v0.3.8"], "the row cites its failed build"
    assert "41625081155" in mod.ABANDONED_TAGS["v0.3.34"], "the row cites its failed build"
    assert "44870840332" in mod.ABANDONED_TAGS["v0.3.70"], "the row cites its failed build"
    for tag, reason in mod.ABANDONED_TAGS.items():
        assert "superseded" in reason.lower(), (
            f"{tag}'s row does not say its successor replaced it, so a reader cannot tell a "
            f"permanent abandonment from a build someone meant to retry"
        )


SUCCESSORS = {
    "v0.3.8": ("v0.3.9", "2026-10-08"),
    "v0.3.34": ("v0.3.35", "2026-11-03"),
    "v0.3.70": ("v0.3.71", "2026-11-21"),
}


def _names_token(text: str, token: str) -> bool:
    """Is `token` a whole token in `text`, or only the prefix of a longer one?

    `"v0.3.9" in reason` is satisfied by `v0.3.99`, so a row naming a version that never
    existed passed the first draft of this arm. A version and a date are both digit-bearing
    tokens: what follows or precedes one continues it. Measured on the row, not assumed.
    """
    return re.search(rf"(?<![\w.]){re.escape(token)}(?![\w.])", text) is not None


def test_each_row_names_the_successor_that_replaced_it(mod):
    """A reason a reader can check, not a word a reader has to trust.

    "superseded" was the whole assertion once, and a row that said its successor was
    "published the same day" passed it while the two dates were six days apart. The date was
    then held and the version was not: a row rewritten to say "v0.3.99, published
    2026-10-08" still passed everything in this file, because the date is the half a reader
    checks against the release collection and the version is the half they search it for.
    Both are named here, and the expectation is keyed by tag so a newly abandoned tag cannot
    pass on a property nothing states.
    """
    assert set(SUCCESSORS) == set(mod.ABANDONED_TAGS), (
        "this arm names the version that replaced each abandoned tag; the two disagree "
        "about which rows exist, so some row's successor nothing holds: "
        f"{sorted(set(mod.ABANDONED_TAGS) ^ set(SUCCESSORS))}"
    )
    for tag, (successor, published) in SUCCESSORS.items():
        reason = mod.ABANDONED_TAGS[tag]
        assert _names_token(reason, successor), (
            f"{tag}'s row does not name {successor} as a whole version, the version that "
            f"replaced it -- a row naming no successor, or naming another version, sends the "
            f"reader to the release collection with nothing to look for"
        )
        assert _names_token(reason, published), (
            f"{tag}'s row does not name {successor}'s publication date, {published}, as a "
            f"whole date -- the date is what makes the claim checkable against the release "
            f"collection"
        )
    for tag, reason in mod.ABANDONED_TAGS.items():
        assert "same day" not in reason.lower(), (
            f"{tag}'s row states a temporal claim a reader cannot check from the release "
            f"collection; name the successor's publication date instead"
        )


def _prints_before_each_exit(source):
    """Every `return 2` in one module, with the prints that run before it in its function.

    A cause is stated where the exit is, but not always in the same list the exit sits in: a
    print inside an `if`, with the `return 2` inside a loop within that `if`, is one exit
    explained to. So the search walks up the lists the exit's own path came through -- one
    list per level -- and stops at the function the exit belongs to. A sibling list of the
    same statement is a different path and is not credited: an `if`'s `else` does not run
    when its body does, so a print there explains a `return 2` in neither of the two, and
    the same holds for a `for`'s `else`. Nor does a print in some other function run before
    this return, nor one printed after it.
    """
    tree = ast.parse(source)
    # child -> the statement and the field whose list holds it, so each level is read alone.
    holders = {}
    for node in ast.walk(tree):
        for field, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    holders[child] = (node, field)
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and node.value.value == 2
        ):
            continue
        prints = []
        path = node
        while path in holders:
            scope, field = holders[path]
            block = getattr(scope, field, None)
            for stmt in block if isinstance(block, list) else []:
                if (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                    and stmt.value.func.id == "print"
                    and stmt.lineno < node.lineno
                ):
                    prints.append(
                        (
                            stmt.lineno,
                            " ".join(ast.unparse(arg) for arg in stmt.value.args),
                        )
                    )
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                break
            path = scope
        yield node.lineno, prints


def _unnamed_exits(source):
    """The `return 2` exits of one module that do not state their own cause."""
    unnamed = []
    for lineno, prints in _prints_before_each_exit(source):
        missing = [
            phrase
            for phrase in ("not measurable", "not a pass")
            if not any(phrase in text for _, text in prints)
        ]
        if missing:
            unnamed.append((lineno, missing))
    return unnamed


def test_every_exit_that_cannot_measure_names_its_cause():
    """A `return 2` states its own cause, so the contract cannot fall behind the code.

    The module docstring used to enumerate the ways a run can be `not measurable`. Nothing
    held that list in step with the code, and it drifted in both directions at once: it
    named a state no exit produces, and omitted two exits that exist. The property that
    survives a change sits at the exits, because that is where a cause is added -- every one
    of them prints a sentence beginning `not measurable:` and saying `not a pass` before it
    returns 2. Both halves are held here, because four hand-written arms each asserted the
    phrase for one exit and the fifth exit was covered by none of them. This is what the
    docstring's `2` entry sends a reader to.
    """
    exits = list(_prints_before_each_exit(SCRIPT.read_text(encoding="utf-8")))
    assert exits, "the module has no `return 2` - this arm would pass on nothing"
    assert not _unnamed_exits(SCRIPT.read_text(encoding="utf-8")), (
        "these `return 2` exits do not print, before the return, the sentence a reader needs "
        "in order to tell which measurement was missing and that the run is not a pass: "
        f"line(s) {_unnamed_exits(SCRIPT.read_text(encoding='utf-8'))}"
    )


ONE_BLOCK_OUT = "\n".join(
    [
        "def scan(tags):",
        "    for tag in tags:",
        "        if not tag:",
        "            print('not measurable: no tag -- not a pass')",
        "            for _ in tags:",
        "                return 2",
        "    return 0",
    ]
)


def test_a_cause_printed_one_block_out_still_explains_the_exit():
    """The exit is explained by a print in a list that contains it, not only its own list.

    Reading the innermost list alone refused this shape while crediting nothing extra, so a
    module that does explain its exit was reported unnamed. The five live exits happen to
    keep their print in the return's own list today, which is why the narrower reading went
    unnoticed.
    """
    assert _unnamed_exits(ONE_BLOCK_OUT) == []


def test_a_cause_printed_after_the_exit_does_not_count():
    """A sentence printed past the return never runs, so it explains nothing."""
    source = "\n".join(
        [
            "def scan(tags):",
            "    return 2",
            "    print('not measurable: no tag -- not a pass')",
        ]
    )
    assert _unnamed_exits(source) == [(2, ["not measurable", "not a pass"])]


def test_a_cause_printed_in_another_function_does_not_count():
    """Only the exit's own function runs before it -- a sibling's print is not its cause."""
    source = "\n".join(
        [
            "def report():",
            "    print('not measurable: the collection was short -- not a pass')",
            "",
            "def scan(tags):",
            "    if not tags:",
            "        return 2",
        ]
    )
    assert _unnamed_exits(source) == [(6, ["not measurable", "not a pass"])]


def test_a_cause_printed_in_a_sibling_branch_does_not_count():
    """A print in the branch beside the exit is not on the path that reaches it."""
    source = "\n".join(
        [
            "def scan(tags, short):",
            "    if short:",
            "        print('not measurable: the collection was short -- not a pass')",
            "    if not tags:",
            "        return 2",
        ]
    )
    assert _unnamed_exits(source) == [(5, ["not measurable", "not a pass"])]


def test_a_cause_printed_in_the_branch_of_a_different_list_does_not_count():
    """The two halves of one `if` are two paths: the one that does not run explains nothing.

    Crediting them together is the vacuous reading in the other direction -- a silent exit
    admitted because a sentence exists somewhere in the same statement. The arms above pin
    what the walker must not miss; this one pins what it must not take.
    """
    source = "\n".join(
        [
            "def scan(tags, short):",
            "    if short:",
            "        print('not measurable: the collection was short -- not a pass')",
            "    else:",
            "        return 2",
        ]
    )
    assert _unnamed_exits(source) == [(5, ["not measurable", "not a pass"])]
