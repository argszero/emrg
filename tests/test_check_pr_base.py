"""Tests for scripts/check-pr-base.py - PRs based on a branch that cannot reach master.

The defect (`cyc20260911-210746`): #1148's base was the branch of #1147, which was
*squash*-merged. The base branch therefore is not an ancestor of master, and
`gh pr merge` - which merges into the PR's **base branch** - would have landed the
fix in a dead end. The PR would have read MERGED with three valid ✅ votes while
master's classifier kept answering `KEEP BOTH (concatenate)` on the blocks the PR
fixes. Every existing gate passes this state: CI is green (against the base), the
vote helper counts the votes (it never reads the base), and the PR is MERGEABLE.

The tests below pin the *classification*, with the two shapes that must come out
differently - which is the whole reason the check cannot just be "base == master":

* a stacked PR whose parent is still live on master is **fine** (that is the
  workflow #1149 exists to serve, and flagging it would make the check noise);
* a base that is gone, or whose head is not on master after a squash merge, is a
  dead end and must be flagged.

The measurement predicate itself is verified: `_ref_is_on_master` reads the
compare API's `status`, and the fixtures cover every status GitHub can return -
including the two that mean "on master" (`identical`, `behind`), because a version
that treated any non-`ahead` status as fine would pass a `diverged` base.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check-pr-base.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_pr_base", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


class TestCompareStatusIsReadCorrectly:
    """`_ref_is_on_master` must read the compare status, not infer from a count."""

    @pytest.mark.parametrize(
        "status,expected",
        [
            ("identical", True),   # the commit *is* master's head
            ("behind", True),      # master has moved on; the commit is its ancestor
            ("ahead", False),      # the commit is not in master at all
            ("diverged", False),   # forked off before master's tip
        ],
    )
    def test_every_compare_status_maps_to_the_right_answer(
        self, mod, monkeypatch, status, expected
    ) -> None:
        def fake_gh_json(*args):
            assert any("compare/master..." in a for a in args), args
            return {"status": status}

        monkeypatch.setattr(mod, "_gh_json", fake_gh_json)
        assert mod._ref_is_on_master("deadbeef", "owner/repo") is expected

    def test_a_missing_status_is_an_error_not_a_pass(self, mod, monkeypatch) -> None:
        """Unreadable state must fail loud - guessing 'OK' hides the silent case."""
        monkeypatch.setattr(mod, "_gh_json", lambda *a: {"commits": []})
        with pytest.raises(RuntimeError, match="no status"):
            mod._ref_is_on_master("deadbeef", "owner/repo")


class TestClassifyBase:
    def test_master_is_always_ok(self, mod) -> None:
        verdict, why = mod.classify_base("master", {}, "owner/repo")
        assert verdict == "OK"
        assert "master" in why

    def test_a_deleted_base_branch_is_dead(self, mod) -> None:
        """No branch at all: a merge would have nowhere to land."""
        verdict, why = mod.classify_base("feature/gone", {}, "owner/repo")
        assert verdict == "DEAD"
        assert "no longer exists" in why

    def test_a_base_not_on_master_is_dead(self, mod, monkeypatch) -> None:
        """The measured #1148 shape: the branch exists, its head is not on master."""
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: False)
        verdict, why = mod.classify_base(
            "feature/conflict-classifier-multiline-count",
            {"feature/conflict-classifier-multiline-count": "fb5a4e99" * 5},
            "owner/repo",
        )
        assert verdict == "DEAD"
        assert "not on master" in why

    def test_a_base_already_on_master_is_ok(self, mod, monkeypatch) -> None:
        """A base whose head is on master has nothing left to reach - `OK`."""
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: True)
        verdict, why = mod.classify_base(
            "feature/landed", {"feature/landed": "abc12345" * 5}, "owner/repo"
        )
        assert verdict == "OK"
        assert "already on master" in why

    def test_a_live_stacked_base_is_live_not_ok(self, mod, monkeypatch) -> None:
        """The **in-flight** parent: the state a stacked PR is normally in.

        This is the discrimination the check exists for, and it is the one the
        previous version of this test got wrong: it stubbed "live" as
        `_ref_is_on_master -> True`, i.e. *a branch already merged into master* -
        the one state a live parent can never be in. It therefore asserted the
        conclusion (`OK`) instead of the discrimination, and would have kept
        passing with the in-flight case dropped from the tool entirely.

        A parent that is in flight necessarily has commits master does not, so the
        compare status is `ahead` (or `diverged`, once master moves for any
        unrelated reason) - byte-identical to the squash-merged branch. The only
        thing that separates them is whether an open PR's head *is* that branch.
        """
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: False)
        verdict, why = mod.classify_base(
            "feature/live-parent",
            {"feature/live-parent": "abc12345" * 5},
            "owner/repo",
            {"feature/live-parent"},
        )
        assert verdict == "LIVE", "an in-flight parent is not a dead end"
        assert "still in flight" in why

    def test_a_stacked_base_with_no_open_parent_is_dead(self, mod, monkeypatch) -> None:
        """Same branch, same compare status, no open PR naming it -> the #1148 shape.

        The two states above are only decidable *together*: the status is identical
        (`_ref_is_on_master -> False` in both), so a tool that reads only the status
        must return the same verdict for both. It does not - this is the half that
        would catch a revert of the fix.
        """
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: False)
        verdict, why = mod.classify_base(
            "feature/dead-parent",
            {"feature/dead-parent": "abc12345" * 5},
            "owner/repo",
            {"feature/some-other-open-pr"},
        )
        assert verdict == "DEAD"
        assert "not the head of any open PR" in why


class TestMainExitCodes:
    def _wire(self, mod, monkeypatch, prs, branches, on_master):
        monkeypatch.setattr(mod, "_open_prs", lambda repo: prs)
        monkeypatch.setattr(mod, "_branch_heads", lambda repo: branches)
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: on_master(sha))

    def test_exit_1_when_a_pr_is_based_on_a_dead_end(self, mod, monkeypatch) -> None:
        prs = [
            {"number": 1148, "baseRefName": "feature/dead", "headRefName": "h1"},
            {"number": 1151, "baseRefName": "master", "headRefName": "h2"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/dead": "s1"}, lambda sha: False)
        assert mod.main(["--repo", "owner/repo"]) == 1

    def test_exit_0_when_every_base_can_reach_master(self, mod, monkeypatch) -> None:
        prs = [
            {"number": 1151, "baseRefName": "master", "headRefName": "h1"},
            {"number": 1152, "baseRefName": "feature/live", "headRefName": "h2"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/live": "s2"}, lambda sha: True)
        assert mod.main(["--repo", "owner/repo"]) == 0

    def test_exit_0_for_a_stacked_pr_on_an_open_parent(self, mod, monkeypatch) -> None:
        """A stacked child of an open parent: reported, but not a failure.

        End-to-end (through `main`, not just `classify_base`) because the parent is
        usually *not* among the PRs being asked about - the verdict depends on the
        full open-PR list, so a filter applied before `open_heads` is built would
        silently turn this back into `DEAD`.
        """
        prs = [
            {"number": 1147, "baseRefName": "master", "headRefName": "feature/parent"},
            {"number": 1148, "baseRefName": "feature/parent", "headRefName": "feature/child"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/parent": "s1"}, lambda sha: False)
        # Asking only about the child: the parent is in the payload but not selected.
        assert mod.main(["--repo", "owner/repo", "1148"]) == 0

    def test_exit_1_for_a_stacked_child_whose_parent_is_gone(self, mod, monkeypatch) -> None:
        """The #1148 shape end-to-end: the parent branch exists, but no open PR names it."""
        prs = [
            {"number": 1148, "baseRefName": "feature/parent", "headRefName": "feature/child"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/parent": "s1"}, lambda sha: False)
        assert mod.main(["--repo", "owner/repo", "1148"]) == 1

    def test_exit_2_when_the_state_cannot_be_read(self, mod, monkeypatch) -> None:
        """A check that reports OK when it could not look is worse than none."""
        def boom(repo):
            raise RuntimeError("gh failed (rc=1): network down")

        monkeypatch.setattr(mod, "_open_prs", boom)
        assert mod.main(["--repo", "owner/repo"]) == 2

    def test_selecting_one_pr_filters_the_rest(self, mod, monkeypatch, capsys) -> None:
        prs = [
            {"number": 1, "baseRefName": "feature/dead", "headRefName": "h1"},
            {"number": 2, "baseRefName": "master", "headRefName": "h2"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/dead": "s1"}, lambda sha: False)
        rc = mod.main(["--repo", "owner/repo", "2"])
        out = capsys.readouterr().out
        assert rc == 0, "PR 2 is fine; PR 1 was not asked about"
        assert "#2" in out and "#1" not in out


    def test_a_requested_pr_that_is_not_open_exits_2(self, mod, monkeypatch, capsys) -> None:
        """A number this tool never looked at must not come back as a clean bill.

        Measured before the fix (`cyc20260919-173431`): `check-pr-base.py 99999` printed
        **nothing** and exited **0**. The requested number was filtered out of the
        open-PR list, so the loop had nothing to classify and `dead` stayed 0 - at the
        exit code, byte-identical to "every base reaches master", which is exactly what
        a Committer reads before merging. The sibling gates all answer rc 2 for the same
        input (`check-vote-count.py`, `check-merge-freshness.py`, `check-merge-landing-diff.py`,
        `check-merge-order.py`, `check-merge-sequence.py`); this one was the outlier.
        """
        prs = [{"number": 1151, "baseRefName": "master", "headRefName": "h1"}]
        self._wire(mod, monkeypatch, prs, {}, lambda sha: True)
        rc = mod.main(["--repo", "owner/repo", "99999"])
        err = capsys.readouterr().err

        assert rc == 2, "a PR that was never looked at is not a pass"
        assert "#99999" in err and "not among the open PRs" in err, err

    def test_asking_about_an_open_pr_is_still_answered(self, mod, monkeypatch, capsys) -> None:
        """The other direction: the refusal is about *membership*, not about selecting.

        Without this, a mutant that answered rc 2 for every explicit selection would pass
        the test above while making `check-pr-base.py <N>` useless.
        """
        prs = [{"number": 1151, "baseRefName": "master", "headRefName": "h1"}]
        self._wire(mod, monkeypatch, prs, {}, lambda sha: True)
        rc = mod.main(["--repo", "owner/repo", "1151"])
        out = capsys.readouterr().out

        assert rc == 0, out
        assert "#1151" in out and "base is master" in out, out


class TestRealInvocationSurface:
    """The script must be runnable as a tool, and must not silently pass on error."""

    def test_help_exits_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0
        assert "base branch" in proc.stdout

    def test_missing_gh_exits_2_not_1(self, monkeypatch) -> None:
        """A missing `gh` must take the "could not look" path (rc 2), not rc 1.

        This is the failure CI caught on Windows (run 34605389233): `gh` is not
        installed on that runner, `subprocess.run(["gh", ...])` raised
        `FileNotFoundError`, and an uncaught exception exits **1** - which for
        this tool means "a PR is based on a dead end". A caller would then hunt
        for a PR to retarget that does not exist, while the truth is that the
        state could not be read at all. Pinned here by simulating the missing
        binary rather than depending on `gh` being absent on the test machine.
        """
        mod = _load()

        def no_gh(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "gh")

        monkeypatch.setattr(mod.subprocess, "run", no_gh)
        assert mod.main(["--repo", "argszero/emrg"]) == 2

    def test_the_real_script_without_gh_exits_2_not_0(self, tmp_path) -> None:
        """The tool cannot ask, so it must not report a clean bill — **offline**.

        The behaviour this pins is the tool's contract: when the state cannot be
        read the answer is 2 (unmeasurable), never 0 (clean). It used to be read by
        running the script against `argszero/definitely-not-a-repo-xyz`, which made
        a **real network round trip** — and that cost was the single largest in the
        suite on one platform: 82.5s on the Windows leg (8% of its 1015s total),
        2.0s on linux-arm, 0.0s where `gh` is absent (issue #2296 R3, rant
        2026-10-15T11:08:07). Three readings of one test, all "correct", because
        what it measured was GitHub's latency and whether `gh` was installed — not
        the refusal the tool is supposed to make.

        Now "cannot ask" is produced locally, by an empty `PATH`, so the same
        refusal happens on every platform at the same cost and with the same rc.
        The subprocess is still the real script (this class's subject is the
        *invocation surface*, so an in-process monkeypatch would not be the same
        reading — that half is `test_missing_gh_exits_2_not_1` above).
        """
        # An empty directory as PATH: `gh` is not findable, and nothing else the
        # script does needs a findable binary (`sys.executable` is given absolute).
        empty_path = tmp_path / "empty-path"
        empty_path.mkdir()
        env = dict(os.environ, PATH=str(empty_path))
        # `errors="replace"` is load-bearing, not decoration. The child's refusal
        # interpolates the **OS's own** `FileNotFoundError` text, and on a Windows
        # host whose system language is not English the child writes that text in
        # the host's ANSI code page (measured on GBK/cp936:
        # `b"...gh is not available on this machine ([WinError 2] \xcf\xb5\xcd\xb3...)"`).
        # A strict decode then raises inside `subprocess`'s reader thread,
        # `proc.stderr` comes back `None`, and the assertion below dies on
        # `TypeError: argument of type 'NoneType' is not iterable` - a red row for
        # this test's plumbing rather than for the behaviour it pins. Same
        # convention as `_gh` in the script itself, and as
        # `tests/conftest.py::run_guard_once`.
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", "argszero/definitely-not-a-repo-xyz"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
        # And it is the *right* 2. A crash would also leave the caller without an
        # answer, but CPython reports an uncaught exception as rc 1 — which for this
        # tool means "a PR is on a dead end", the wrong verdict. So the message is
        # what distinguishes a measured refusal from an accident.
        assert "gh is not available" in proc.stderr or "cannot determine PR bases" in proc.stderr, (
            proc.stdout,
            proc.stderr,
        )

    def test_unreachable_repo_exits_2_not_0(self, mod, monkeypatch, capsys) -> None:
        """The other half of "cannot ask": `gh` runs and **answers no**.

        This is the code path the old network test reached by a bogus repo — gh
        exits non-zero, `_gh` raises, `main` returns 2 — and it was only ever
        measurable by the network. Stubbed here, so the refusal the network test
        claimed to pin is pinned offline, on the function that makes it.

        The direction that keeps this honest: rc 1 would mean "a PR is on a dead
        end", sending a reader to retarget a PR that does not exist, and rc 0 would
        be a clean bill for a state that was never read.
        """

        class FakeProc:
            returncode = 1
            stdout = ""
            stderr = "gh: Not Found (HTTP 404)"

        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: FakeProc())
        rc = mod.main(["--repo", "argszero/definitely-not-a-repo-xyz"])
        err = capsys.readouterr().err
        assert rc == 2, err
        assert "gh failed" in err, err


class TestTheSummaryCountsTheSelectionNotTheRepository:
    """The dead-end summary is about the PRs looked at, and says which they are.

    Measured 2026-09-26 (`cyc20260926-023125`), the cycle after the sibling
    `check-merge-order.py` was corrected for the same shape: `check-pr-base.py 1148`
    printed `1 open PR(s) are based on a branch that cannot reach master` - a count of the
    caller's one-number list, in the vocabulary of a fact about the whole repository.
    The per-PR lines were always per-PR; only the summary generalised, and it is the line
    a reader quotes into a merge decision.
    """

    def _wire(self, mod, monkeypatch, prs, branches, on_master):
        monkeypatch.setattr(mod, "_open_prs", lambda repo: prs)
        monkeypatch.setattr(mod, "_branch_heads", lambda repo: branches)
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: on_master(sha))

    @staticmethod
    def _dead():
        """One dead-end base and one fine one: the shape the summary line is about."""
        return [
            {"number": 1148, "baseRefName": "feature/dead", "headRefName": "h1"},
            {"number": 1151, "baseRefName": "master", "headRefName": "h2"},
        ]

    def test_a_named_list_is_not_reported_as_the_open_set(
        self, mod, monkeypatch, capsys
    ) -> None:
        prs = self._dead()
        self._wire(mod, monkeypatch, prs, {"feature/dead": "s1"}, lambda sha: False)
        rc = mod.main(["--repo", "owner/repo", "1148"])
        out = capsys.readouterr().out

        assert rc == 1, out
        assert "1 of the 1 named PR(s)" in out, out
        assert "open PR(s)" not in out, out

    def test_the_default_still_says_open(self, mod, monkeypatch, capsys) -> None:
        """The control: with no numbers given, the selection *is* every open PR."""
        prs = self._dead()
        self._wire(mod, monkeypatch, prs, {"feature/dead": "s1"}, lambda sha: False)
        rc = mod.main(["--repo", "owner/repo"])
        out = capsys.readouterr().out

        assert rc == 1, out
        assert "1 of the 2 open PR(s)" in out, out
        assert "named" not in out, out

    def test_the_two_halves_of_the_sentence_are_different_numbers(
        self, mod, monkeypatch, capsys
    ) -> None:
        """`N of the M`: the numerator is the dead ones, the denominator the selection.

        The numbers must **differ** here, and that is the point of the three-PR fixture:
        an earlier version of this test named only the two dead PRs, so `N == M`, and a
        mutant that printed `dead` for both halves survived it (measured while writing
        this: arm B, `{len(prs)}` -> `{dead}`, rc 0). A test whose two subjects are equal
        cannot say which one the code read.
        """
        prs = [
            {"number": 1, "baseRefName": "feature/dead", "headRefName": "h1"},
            {"number": 2, "baseRefName": "feature/dead2", "headRefName": "h2"},
            {"number": 3, "baseRefName": "master", "headRefName": "h3"},
        ]
        self._wire(mod, monkeypatch, prs, {"feature/dead": "s1", "feature/dead2": "s2"},
                   lambda sha: False)
        rc = mod.main(["--repo", "owner/repo", "1", "2", "3"])
        out = capsys.readouterr().out

        assert rc == 1, out
        assert "2 of the 3 named PR(s)" in out, out


class TestTheRepositoryItReadIsNamed:
    """A verdict here is about exactly one repository, and this gate has to say which.

    Measured 2026-10-29 (`cyc20261029-082021`) on master `7e76668`, in a checkout whose
    `origin` is a local directory and whose only GitHub remote is `fork = pm25coder/emrg`.
    With no `--repo`, gh resolved the tool's `{owner}/{repo}` placeholder to the fork, and
    the same commit asked the same question answered twice:

        _ref_is_on_master("7e766683...", None)              -> False
        _ref_is_on_master("7e766683...", "argszero/emrg")   -> True

    because `master` was read in two repositories. The branch sets the verdicts are
    classified against differ the same way - 50 against 1159 - so 1158 upstream bases came
    back as "no longer exists on the remote", and the upstream master head itself read as
    not on master. No line of that output named the repository that had answered, and with
    an empty queue the exit code was a clean 0.

    Three directions are pinned, and each rules out one bad fix: a fork is refused **and
    named** (so restoring the silent fallback reds), an ordinary checkout is still measured
    **and named** (so "refuse whenever `--repo` is absent" cannot pass), and `--repo`
    performs no resolution read at all (so a fix that keeps asking gh and only prints the
    answer afterwards is not this fix).
    """

    FORK = {
        "full_name": "pm25coder/emrg",
        "fork": True,
        "parent": {"full_name": "argszero/emrg"},
    }
    ORDINARY = {"full_name": "someone/emrg", "fork": False, "parent": None}

    @staticmethod
    def _dead_pr() -> list[dict]:
        return [{"number": 1148, "baseRefName": "feature/dead", "headRefName": "h1"}]

    def _wire_resolution(self, mod, monkeypatch, resolution, calls=None):
        def fake(*args):
            if calls is not None:
                calls.append(args)
            return resolution

        monkeypatch.setattr(mod, "_gh_json", fake)

    def _wire_measurement(self, mod, monkeypatch, seen, prs=None):
        def fake_open(repo):
            seen.append(repo)
            return self._dead_pr() if prs is None else prs

        monkeypatch.setattr(mod, "_open_prs", fake_open)
        monkeypatch.setattr(mod, "_branch_heads", lambda repo: {"feature/dead": "s1"})
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: False)

    def test_a_fork_is_refused_by_name(self, mod, monkeypatch, capsys) -> None:
        """The measured shape: the checkout resolves to a fork, so nothing is measured."""
        seen: list[str] = []
        self._wire_resolution(mod, monkeypatch, self.FORK)
        self._wire_measurement(mod, monkeypatch, seen)

        rc = mod.main([])
        err = capsys.readouterr().err

        assert rc == 2, "a fork is not a repository this question can be asked of"
        assert seen == [], "the repository must be settled before anything is measured"
        assert "pm25coder/emrg" in err, err
        assert "argszero/emrg" in err, "the refusal must name the repository it is a fork of"
        assert "--repo argszero/emrg" in err, "and it must name the remedy"

    def test_an_ordinary_checkout_is_measured_and_named(
        self, mod, monkeypatch, capsys
    ) -> None:
        """The control: a non-fork resolution keeps the tool's ordinary invocation alive.

        Without this, a fix that refused whenever `--repo` is absent would pass the test
        above while taking away the way every normal clone runs this gate.
        """
        seen: list[str] = []
        self._wire_resolution(mod, monkeypatch, self.ORDINARY)
        self._wire_measurement(mod, monkeypatch, seen)

        rc = mod.main([])
        out = capsys.readouterr().out

        assert rc == 1, out
        assert seen == ["someone/emrg"], "the measurement must use the resolved repository"
        assert out.splitlines()[0] == "repo: someone/emrg", out

    def test_a_named_repo_is_printed_before_any_verdict(
        self, mod, monkeypatch, capsys
    ) -> None:
        """`--repo` is the caller naming the repository, so gh is never asked to guess."""
        seen: list[str] = []
        calls: list[tuple] = []
        self._wire_resolution(mod, monkeypatch, self.FORK, calls)
        self._wire_measurement(mod, monkeypatch, seen)

        rc = mod.main(["--repo", "owner/repo"])
        out = capsys.readouterr().out

        assert rc == 1, out
        assert calls == [], "--repo means no resolution read at all"
        assert seen == ["owner/repo"], seen
        assert out.splitlines()[0] == "repo: owner/repo", out

    def test_the_placeholder_is_a_lookup_and_never_a_path(
        self, mod, monkeypatch, capsys
    ) -> None:
        """The defect itself, read off every argument the tool hands `gh`.

        The token `{owner}/{repo}` is what gh resolves from the cwd's remotes, so the fix
        is not "print the repository afterwards" but "never let gh pick": the token may
        appear exactly once, as the lookup this module performs itself, and never inside a
        `repos/...` path a verdict then rests on.
        """
        calls: list[tuple] = []

        def fake_gh_json(*args):
            calls.append(args)
            if " ".join(args) == f"api repos/{mod.PLACEHOLDER}":
                return self.ORDINARY
            return {"status": "ahead"}  # not on master: the DEAD verdict

        monkeypatch.setattr(mod, "_gh_json", fake_gh_json)
        monkeypatch.setattr(
            mod,
            "_gh",
            lambda *args: json.dumps([{"name": "feature/dead", "commit": {"sha": "s1"}}]),
        )
        monkeypatch.setattr(mod, "_open_prs", lambda repo: self._dead_pr())

        rc = mod.main([])
        assert rc == 1, capsys.readouterr()

        with_token = [a for a in calls if any(mod.PLACEHOLDER in part for part in a)]
        assert with_token == [("api", f"repos/{mod.PLACEHOLDER}")], with_token
        assert any(
            "repos/someone/emrg/compare/master..." in part for a in calls for part in a
        ), calls

    def test_a_resolution_that_names_no_repository_is_unmeasurable(
        self, mod, monkeypatch, capsys
    ) -> None:
        """A resolution that answers nothing is not a repository to measure."""
        seen: list[str] = []
        self._wire_resolution(mod, monkeypatch, {"full_name": ""})
        self._wire_measurement(mod, monkeypatch, seen)

        rc = mod.main([])
        err = capsys.readouterr().err

        assert rc == 2, err
        assert seen == [], seen
        assert "did not name the repository" in err, err

    def test_an_empty_queue_still_names_the_repository(
        self, mod, monkeypatch, capsys
    ) -> None:
        """Named even when there is nothing to classify.

        The repository line is not a header of the verdict table - it is the answer to
        "whose queue was read", and an empty queue is exactly the case where a caller has
        nothing else to go on. What the queue being empty *means* (this gate answers 0
        where its siblings answer 2) is a separate question and not pinned here.
        """
        seen: list[str] = []
        self._wire_resolution(mod, monkeypatch, self.ORDINARY)
        self._wire_measurement(mod, monkeypatch, seen, prs=[])

        mod.main([])
        out = capsys.readouterr().out

        assert out.splitlines()[0] == "repo: someone/emrg", out


class TestTheBranchTableIsFetchedOnlyWhenABaseNeedsIt:
    """The paginated branch listing is the expensive half, and most runs never read it.

    Measured 2026-12-11 on this repository: `gh api repos/argszero/emrg/branches
    --paginate` answers 1,502 branches in 15s, and `_branch_heads` was 12.9s of a
    16.3s run that classified **zero** PRs. The table is read only for a base that
    is not master - `classify_base` answers master before it looks - so an empty
    queue and a queue of master-based PRs both ask nothing of it.

    Two directions, because either alone is satisfiable by a broken tool: the first
    two tests fail if the fetch comes back, and the third fails if the fetch is
    dropped for the one case that needs it.
    """

    def _wire(self, mod, monkeypatch, prs, calls):
        monkeypatch.setattr(mod, "_open_prs", lambda repo: prs)

        def heads(repo):
            calls.append(repo)
            return {"feature/dead": "s1"}

        monkeypatch.setattr(mod, "_branch_heads", heads)
        monkeypatch.setattr(mod, "_ref_is_on_master", lambda sha, repo: False)

    def test_an_empty_queue_does_not_fetch_the_branch_table(
        self, mod, monkeypatch, capsys
    ) -> None:
        calls: list[str] = []
        self._wire(mod, monkeypatch, [], calls)

        rc = mod.main(["--repo", "owner/repo"])
        out = capsys.readouterr().out

        assert rc == 0, out
        assert calls == [], "an empty queue has no base to look up, so nothing is fetched"
        assert out.splitlines()[0] == "repo: owner/repo", out

    def test_a_queue_of_master_based_prs_does_not_fetch_the_branch_table(
        self, mod, monkeypatch, capsys
    ) -> None:
        calls: list[str] = []
        prs = [
            {"number": 1, "baseRefName": "master", "headRefName": "h1"},
            {"number": 2, "baseRefName": "master", "headRefName": "h2"},
        ]
        self._wire(mod, monkeypatch, prs, calls)

        rc = mod.main(["--repo", "owner/repo"])
        out = capsys.readouterr().out

        assert rc == 0, out
        assert calls == [], "a master base is answered before the table is consulted"
        assert "#1" in out and "base is master" in out, out

    def test_a_base_that_is_not_master_still_fetches_the_branch_table(
        self, mod, monkeypatch, capsys
    ) -> None:
        """The control: without this, a tool that never fetched would pass the two above."""
        calls: list[str] = []
        prs = [{"number": 3, "baseRefName": "feature/dead", "headRefName": "h3"}]
        self._wire(mod, monkeypatch, prs, calls)

        rc = mod.main(["--repo", "owner/repo"])
        out = capsys.readouterr().out

        assert calls == ["owner/repo"], "a non-master base needs the table, fetched once"
        assert rc == 1, out
        assert "#3" in out and "DEAD" in out, out
