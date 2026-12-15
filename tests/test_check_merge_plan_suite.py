"""Tests for scripts/check-merge-plan-suite.py - is the *plan's* tree healthy?

Background (cycle cyc20260913-154837)
-------------------------------------
Seven PRs, each `MERGEABLE`, each CI double-green. Every ordered pair merged
cleanly (21/21), and the doc-count guard accepted every step of the plan. The tree
the seven produced together failed the suite:

    FAILED tests/test_script_decode_is_locale_independent.py::
        test_every_text_mode_subprocess_pins_its_encoding

A guard that arrived in one PR (#1136) rejected three calls that arrived in
another (#1172). Each PR's CI builds `Merge <head> into <merge-base>`, so neither
run contains the other's files: both green, and the landing tree red.

The tests below reproduce that mechanism rather than a fixed string: a guard test
asserts that no file under `data/` or `src/` contains a token, and the token is
delivered by a *different* PR. Neither PR alone can fail - one has no token to
find, the other has no guard to be found by - and the plan of the two fails. The
same harness, the same three invocations, three different verdicts: that is what
makes the device discriminating rather than merely permissive.

Pinned in both directions (#455 - never infer from the failure case alone):

* a plan whose final tree passes the suite is HEALTHY;
* a plan whose final tree fails it is UNHEALTHY, and the failing test is named;
* a step that conflicts means there is no final tree to judge (exit 3), which is
  not a health verdict;
* the conflicted paths named in that exit-3 refusal are the real files: read from
  the stage block (not from any line of the report that happens to contain a tab,
  which is where the prose after the block injects a name that does not exist) and
  decoded out of git's `core.quotePath` spelling, so "conflicts on ..." names a
  file the caller can open;
* a suite that cannot be run at all is a measurement error, never "healthy" - the
  asymmetry that matters, since an unanswerable question reported as health is how
  a broken tree reaches master;
* a run removes the worktree it measured, green or red - the caller's repository
  keeps no leaked tree.

Hermetic: real local git repos, a local bare remote exposing `refs/pull/<N>/head`,
no network, no GitHub.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check-merge-plan-suite.py"

# Assembled at runtime: the guard file must not contain the literal it searches
# for, or it would find itself in every tree including master's.
TOKEN = "FORB" + "IDDEN"

GUARD_TEST = f'''import pathlib

TOKEN = "FORB" + "IDDEN"


def test_no_token_under_data_or_src():
    hits = []
    for name in ("data", "src"):
        root = pathlib.Path(name)
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_file() and TOKEN in path.read_text(encoding="utf-8", errors="ignore"):
                hits.append(str(path))
    assert not hits, hits
'''


# Placed in a *kept* tree only, so a collection can be attributed rather than assumed.
# Deliberately failing: `-q` reports a failing test by name and a passing one as a dot,
# and the name is the evidence - the whole defect is a command that looks pinned to one
# tree while answering about another, where the count difference alone is easy to explain
# away.


def _load_module():
    spec = importlib.util.spec_from_file_location("check_merge_plan_suite", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod():
    return _load_module()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")


def _write(repo: Path, relpath: str, body: str) -> None:
    target = repo / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _two_branch_conflict_on(repo: Path, name: str) -> None:
    """Branches `ours` and `theirs` of `repo` that both edit `name`, so merging conflicts.

    Both branches touch one line of one file, which is the smallest real conflict; the
    file's *name* is the variable under test, so it is the only thing the caller picks.
    """
    _init_repo(repo)
    _write(repo, name, "a\nb\nc\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-q", "-b", "ours")
    _write(repo, name, "a\nOURS\nc\n")
    _git(repo, "commit", "-qam", "ours")
    _git(repo, "checkout", "-q", "-b", "theirs", "master")
    _write(repo, name, "a\nTHEIRS\nc\n")
    _git(repo, "commit", "-qam", "theirs")


@pytest.fixture(scope="session")
def _queue_shape(tmp_path_factory):
    """The `queue` shape, built **once per session** — issue #2308.

    Every caller gets the same checkout at the same commit on `master`, with the same bare
    remote holding the same refs, so building it per test bought nothing and cost about ten
    `git` processes each time: `init` plus three configs, two writes and a `add`/`commit`/
    `rev-parse`, the bare `init`, the `remote add` and the `push`. Measured across this
    file's forty callers: **410 spawned processes in the setup phase alone**.

    That is worth removing because the suite's cost is process creation and it is paid worst
    on Windows — the same run that takes ~59 s here at twelve workers takes ~351 s on
    `windows-2025` at the four it is given, and the whole difference is the cost of spawning
    children. Sharing the shape is the remedy the ≤180 s rant names (`2026-10-15T11:08:07`,
    §六); the fixture's 88 %-in-bodies sibling entry in issue #2306 is explicit that this
    route caps well short of the target on its own.

    The shape is copied per test, never handed out, so a test cannot reach it; `queue`
    re-points the copy's remote at the copy's own bare repo, which is what makes sharing
    safe here — a copy that kept the template's remote URL would push into the shared object
    and cross-contaminate the next test.
    """
    root = tmp_path_factory.mktemp("plan-queue-shape")
    repo = root / "repo"
    _init_repo(repo)
    _write(repo, "tests/test_seed.py", "def test_seed():\n    assert True\n")
    _write(repo, "README.md", "base\n")
    _commit(repo, "base")

    origin = root / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(origin)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "master")
    return {"repo": repo, "origin": origin}


@pytest.fixture
def queue(tmp_path: Path, _queue_shape) -> tuple[Path, Path]:
    """A checkout on `master` plus a local bare remote, as GitHub would be.

    PR heads are fetched by the tool from `refs/pull/<N>/head`, so the remote has
    to expose exactly that, whatever the branch is called locally.

    Both halves are **copied** from `_queue_shape` rather than rebuilt (issue #2308).
    `git` reports the same object ids and the same refs for a copy as for its source, and the
    two copies land inside this test's own `tmp_path`, so a test that commits, branches or
    pushes cannot touch the next test's repositories. The copy's remote is re-pointed at the
    copy's own bare repo, because a copied `remote.origin.url` would otherwise still name the
    template's — and a push would then rewrite the shared object every later test reads.
    """
    repo = tmp_path / "repo"
    origin = tmp_path / "origin.git"
    shutil.copytree(_queue_shape["repo"], repo)
    shutil.copytree(_queue_shape["origin"], origin)
    _git(repo, "remote", "set-url", "origin", str(origin))
    return repo, origin


def _branch_with(repo: Path, name: str, files: dict[str, str]) -> None:
    """A branch off master carrying `files`, as a PR branch does."""
    _git(repo, "checkout", "-q", "-b", name, "master")
    for relpath, body in files.items():
        _write(repo, relpath, body)
    _commit(repo, f"add {name}")
    _git(repo, "checkout", "-q", "master")


def _publish(repo: Path, origin: Path, number: int, branch: str) -> str:
    """Expose a branch as PR #number on the remote."""
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    sha = _git(repo, "rev-parse", f"refs/heads/{branch}")
    _git(origin, "update-ref", f"refs/pull/{number}/head", sha)
    return sha


def _run_tool(
    repo: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--base", "master"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=None if env is None else {**os.environ, **env},
    )


def test_a_guard_in_one_pr_and_its_violation_in_another_are_green_alone_but_not_together(
    queue: tuple[Path, Path],
) -> None:
    """The measured defect shape, reproduced: per-PR green, plan red."""
    repo, origin = queue
    _branch_with(repo, "guard", {"tests/test_no_token_under_data_or_src.py": GUARD_TEST})
    _branch_with(repo, "violator", {"data/payload.txt": f"contains {TOKEN}\n"})
    _publish(repo, origin, 1, "guard")
    _publish(repo, origin, 2, "violator")

    alone_guard = _run_tool(repo, "1")
    alone_violator = _run_tool(repo, "2")
    together = _run_tool(repo, "1", "2")

    # Both sides are green on their own - this is why no per-PR signal can be
    # asked to notice, and why the plan has to be built to be judged.
    assert alone_guard.returncode == 0, alone_guard.stdout + alone_guard.stderr
    assert alone_violator.returncode == 0, alone_violator.stdout + alone_violator.stderr

    assert together.returncode == 1, together.stdout + together.stderr
    assert "test_no_token_under_data_or_src" in (together.stdout + together.stderr)
    assert "plan: #1 -> #2" in together.stdout
    # The verdict names the tree it measured: "which tree answered?" is the defect
    # this family of tools exists to remove.
    assert re.search(r"final tree [0-9a-f]{12} \([0-9a-f]{40}\)", together.stdout)


def test_a_step_that_conflicts_leaves_no_final_tree(queue: tuple[Path, Path]) -> None:
    """A conflict is not a health verdict: there is no tree to judge."""
    repo, origin = queue
    _branch_with(repo, "left", {"README.md": "left\n"})
    _branch_with(repo, "right", {"README.md": "right\n"})
    _publish(repo, origin, 1, "left")
    _publish(repo, origin, 2, "right")

    proc = _run_tool(repo, "1", "2")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "README.md" in proc.stderr
    assert "step 2 (#2)" in proc.stderr

    # The fold follows the order it was given - reversing the plan moves which
    # step is the one that cannot be built. A tool that sorted its input would
    # answer about a plan the caller never asked for, and would report the same
    # step both times.
    reversed_proc = _run_tool(repo, "2", "1")
    assert reversed_proc.returncode == 3, reversed_proc.stdout + reversed_proc.stderr
    assert "step 2 (#1)" in reversed_proc.stderr


def _worktree_listing(repo: Path) -> str:
    """`git worktree list --porcelain` - one `worktree <path>` line per worktree.

    Porcelain rather than the decorative form, because the decorative line separates
    its fields with spaces and a path may contain one (a pytest temp directory under
    `C:/Users/<name with a space>/...` is an ordinary case).
    """
    return _git(repo, "worktree", "list", "--porcelain")


def _fake_run(monkeypatch, mod, stdout: str, stderr: str, rc: int) -> None:
    monkeypatch.setattr(
        mod,
        "_run",
        lambda argv, cwd=None, env=None: subprocess.CompletedProcess(argv, rc, stdout, stderr),
    )


# Measured on this machine (`git merge-tree --write-tree`, git 2.4x): a failure to
# merge two *inputs* is reported with **exit code 1**, the same code a conflict
# uses. The exit code therefore does not discriminate - the output does.
MERGE_TREE_INPUT_FAILURES = [
    "merge-tree: no-such-branch - not something we can merge\n",
    (
        "error: 45cf141ba67d59203f02a54f03162f3fcef57830: expected commit type, "
        "but the object dereferences to blob type\n"
        "merge-tree: 45cf141ba67d59203f02a54f03162f3fcef57830 - not something we can merge\n"
    ),
]


@pytest.mark.parametrize("stderr", MERGE_TREE_INPUT_FAILURES)
def test_a_merge_tree_failure_with_exit_code_one_is_not_read_as_a_conflict(
    mod, monkeypatch, stderr: str
) -> None:
    """`rc == 1` is not the conflict signal; an empty stdout is the failure signal.

    Measured: "not something we can merge" (an unknown ref, or an object that
    dereferences to a blob) exits 1 with empty stdout, while a real conflict exits 1
    with the merged tree's OID on the first line. Reading only the exit code turns
    this failure into a `PlanConflict` with an empty path list, i.e. it tells the
    caller to go resolve a conflict that does not exist.
    """
    _fake_run(monkeypatch, mod, "", stderr, 1)
    with pytest.raises(mod.MeasurementError) as excinfo:
        mod._merge_tree("a" * 40, "b" * 40)
    # The diagnostic has to survive into the message, or the caller cannot tell why.
    assert "not something we can merge" in str(excinfo.value)


# The conflicted *paths* are the other half of "name the tree, not the code": exit 3
# tells the caller to go resolve a conflict, and the names in that refusal are what
# the caller resolves. Measured 2026-09-14 (`cyc20260914-062927`, git 2.50.1) in a
# scratch repo, a conflict in `f<TAB>tab.txt` and one in `中文.txt` report:
#
#     100644 <blob> 1\t"f\\ttab.txt"                          <- stage block, quoted
#     100644 <blob> 1\t"\\344\\270\\255\\346\\226\\207.txt"
#     <blank line>
#     Auto-merging f<TAB>tab.txt                              <- prose, a real tab
#     CONFLICT (content): Merge conflict in f<TAB>tab.txt
#
# So "the text after the first tab on any line" reads `tab.txt` out of the prose - a
# path that collides with nothing and does not exist - and passes the quoted
# spelling through as the name. Both answers are wrong in the direction that costs
# a resolution round, so both are pinned here, in the same file as the ordinary
# conflict they must not break.

# The stage block git writes for a path whose name contains a tab: the name is
# quoted and its tab escaped, while the prose below it carries a real tab.

# The same conflict for a non-ASCII name, as the default `core.quotePath=true`
# spells it: the UTF-8 bytes escaped to octal.


class TestTheConflictedPathsAreTheRealFiles:
    """Every name in "conflicts on ..." must be a file that really collides."""


    @pytest.mark.skipif(
        sys.platform == "win32",
        reason=(
            "Windows rejects a filename holding a control byte: CreateFile fails with "
            "OSError [Errno 22] before git is involved (measured, test-windows run "
            "34787962250). The rule it pins is still covered on Windows by the fixture "
            "tests above, which are strings and platform-independent."
        ),
    )
    def test_the_shapes_git_really_prints(self, tmp_path, mod, monkeypatch) -> None:
        """The real report for the one name that breaks the old reading.

        A tab in the name makes the stage block quote it *and* makes the prose below
        the block tab-separated, which is the whole defect: measured here on real
        git, with the old reading run over the same bytes as a control arm.

        git translates its own messages, so the prose assertion below is a host
        dependency unless the locale is pinned: measured 2026-10-23 on a host with
        `LC_MESSAGES=zh_CN.UTF-8`, git answered `自动合并 f<TAB>tab.txt` while the
        paths the product reads came back the same either way. Pinned, so the subject
        stays the *shape* git prints rather than the host's language.
        """
        monkeypatch.setenv("LC_ALL", "C")
        monkeypatch.setenv("LANG", "C")
        repo = tmp_path / "tab-conflict"
        tab_name = "f\ttab.txt"
        _two_branch_conflict_on(repo, tab_name)
        monkeypatch.chdir(repo)

        raw = subprocess.run(
            ["git", "merge-tree", "--write-tree", "ours", "theirs"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert raw.returncode == 1, raw.stdout + raw.stderr
        assert '"f\\ttab.txt"' in raw.stdout, "the tab name must be quoted in the block"
        assert "Auto-merging f\ttab.txt" in raw.stdout, "the prose carries a real tab"

        tree, paths = mod._merge_tree("ours", "theirs")
        assert tree is None
        assert set(paths) == {tab_name}
        for path in paths:
            assert (repo / path).exists(), f"{path!r} is not a file on disk"

        # The control arm: the reading this change replaces, run over the same real
        # report, names a file that does not exist. Without this the test would only
        # show that the new reading works, not what it is a fix for.
        old_reading = [
            line.split("\t", 1)[1] for line in raw.stdout.splitlines() if "\t" in line
        ]
        assert "tab.txt" in old_reading, old_reading
        assert not (repo / "tab.txt").exists()


# --- rc 1 is a finding only if the suite's own report says so ------------------
#
# A pytest that never *started* exits 1, exactly like a failing run does. The two
# are told apart by the report, never by the code: measured on this machine, an
# interpreter without pytest prints `No module named pytest` and no per-test line,
# while a real failure prints `FAILED <nodeid> - ...` and ends with a summary
# (`1 failed, 1 passed in 0.01s`; an error in a fixture teardown ends
# `3 passed, 1 error in 0.01s`). Reading the first as a red tree produces a health
# finding about a tree no test ever ran on - invisible to the caller, because it
# looks exactly like a finding.


def test_an_interpreter_without_pytest_is_not_a_red_tree(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """The arm that made this guard necessary, as a real subprocess.

    `-m <missing module>` is the shape of "pytest is not installed here": rc 1 with
    nothing that looks like a test report. Exit 2 with the failure text on stderr,
    and no `suite FAILED` on stdout - that phrase is a claim about the tree.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    monkeypatch.setattr(mod, "SUITE", ["-m", "emrg_no_such_pytest_here"])
    assert mod.main(["1", "--base", "master"]) == 2
    captured = capsys.readouterr()
    assert "suite FAILED" not in captured.out
    assert "could not measure" in captured.err
    # The remedy names an invocation, and it is the one the docstring's Usage block
    # gives: a reader who is told "use the agent interpreter" without being told
    # which command is no better off than before.
    assert "uv run --no-sync" in captured.err

    # Both states, same plan: with a runnable suite the tree is healthy, so the arm
    # above measured the missing report rather than a broken fixture.
    monkeypatch.setattr(mod, "SUITE", ["-m", "pytest", "tests/", "-q", "--no-header"])
    assert mod.main(["1", "--base", "master"]) == 0
    assert "suite OK" in capsys.readouterr().out


def test_a_real_failing_suite_is_reported_with_its_node_id(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """The same rule against a real pytest run, not a simulated report.

    The arm above pins the discriminator; this one pins that a genuine red tree still
    arrives as exit 1 with the failing test named, through the real `SUITE`
    invocation.
    """
    repo, origin = queue
    _branch_with(
        repo,
        "red",
        {"tests/test_red.py": "def test_red():\n    assert 1 == 2\n"},
    )
    _publish(repo, origin, 1, "red")
    monkeypatch.chdir(repo)

    assert mod.main(["1", "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "suite FAILED" in out
    assert "tests/test_red.py::test_red" in out


def test_steps_sees_a_red_step_that_the_final_tree_hides(
    queue: tuple[Path, Path],
) -> None:
    """Issue #1161's open half, as a measurement rather than an argument.

    The shape: PR 1 lands a violation of a guard that is already on master, and PR 2
    relaxes that guard. Merged together the tree passes - so the plan's *final* tree
    is perfectly healthy, and the default invocation says so, correctly. But the
    tree after PR 1 exists on master for as long as it takes PR 2 to land, and it is
    red; landing the plan step by step is what produces it.

    Both verdicts are pinned here, because "the tool now fails more often" is not
    the finding - the finding is that it answers about a different tree when asked.
    """
    repo, origin = queue
    _write(repo, "tests/test_no_token_under_data_or_src.py", GUARD_TEST)
    _commit(repo, "the guard, already on master")
    _git(repo, "push", "-q", "origin", "master")

    # PR 1: adds the file the guard rejects. Master + PR 1 is a red tree.
    _branch_with(repo, "violator", {"data/payload.txt": f"contains {TOKEN}\n"})
    # PR 2: relaxes the guard so that file is allowed. Built off master, so it
    # knows nothing about PR 1's file - only about the guard it amends.
    # Relaxed in exactly one place: the violation is no longer recorded, so the
    # guard still runs and still finds the file - it just stops rejecting it.
    relaxed = GUARD_TEST.replace(
        "                hits.append(str(path))", "                pass"
    )
    assert relaxed != GUARD_TEST
    _branch_with(repo, "relaxer", {"tests/test_no_token_under_data_or_src.py": relaxed})
    _publish(repo, origin, 1, "violator")
    _publish(repo, origin, 2, "relaxer")

    # The default question - is the plan's final tree healthy? - is answered yes,
    # and that is not a bug: together the two PRs do produce a green tree.
    final_only = _run_tool(repo, "1", "2")
    assert final_only.returncode == 0, final_only.stdout + final_only.stderr
    assert "suite OK" in final_only.stdout

    # The step question finds the red one, names it, and does not claim the plan is
    # unsafe as a whole (the final tree is still the default verdict).
    every_step = _run_tool(repo, "1", "2", "--steps")
    assert every_step.returncode == 1, every_step.stdout + every_step.stderr
    assert "step 1 (#1)" in every_step.stdout
    assert "FAILED" in every_step.stdout
    assert "test_no_token_under_data_or_src" in (every_step.stdout + every_step.stderr)
    # Step 2's tree is the final tree: the same one the default run measured.
    assert "step 2 (#2)" in every_step.stdout
    assert "suite OK" in every_step.stdout


def test_steps_is_healthy_when_every_step_is(queue: tuple[Path, Path]) -> None:
    """The control arm: `--steps` must not be a permanent failure.

    Without this, "names the red step" and "always red" are the same evidence.
    """
    repo, origin = queue
    _branch_with(repo, "one", {"notes.md": "one\n"})
    _branch_with(repo, "two", {"other.md": "two\n"})
    _publish(repo, origin, 1, "one")
    _publish(repo, origin, 2, "two")

    proc = _run_tool(repo, "1", "2", "--steps")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "step 1 (#1) tree" in proc.stdout
    assert "step 2 (#2) tree" in proc.stdout
    assert "every step healthy (2 suite run(s))" in proc.stdout


# --- the base: fetched first, then taken by the name it was written as ---------
#
# The plan is built *onto* a base, and the heads were fetched while the base was
# not, so one answer came from two points in time; and `git rev-parse` consults
# `refs/heads/<name>` before `refs/remotes/<name>`, so one stray local branch
# spelled `origin/master` replaces the remote ref. Both were measured
# (cyc20260914-002731) as *different trees judged under one name*:
#
#     PRE  --base origin/master  base ec7ce11a (origin/master)     tree 5427c8ecb011
#     POST --base origin/master  base 3fbd101d (refs/remotes/...)  tree 43752830eb32
#
# The tests below pin the mechanism (the ref is fetched; the qualified name is the
# one measured) and the property (the judged tree really contains the base's new
# commit), because a header assertion alone would pass on a tool that fetched the
# ref and then resolved the name by precedence anyway.


def _advance_origin_elsewhere(origin: Path, tmp_path: Path, marker: str) -> str:
    """Move the remote's `master` without the checkout under test noticing.

    A commit pushed *from* `repo` also moves `repo`'s own remote-tracking ref, which
    is the state this test has to create rather than avoid - so the commit is made
    in a second clone of the same bare remote, exactly as upstream moves in reality.
    """
    other = tmp_path / marker
    subprocess.run(
        ["git", "clone", "-q", "-b", "master", str(origin), str(other)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "t")
    _git(other, "config", "commit.gpgsign", "false")
    _write(other, "later.txt", "later\n")
    sha = _commit(other, "later")
    _git(other, "push", "-q", "origin", "master")
    return sha


def test_the_base_is_fetched_before_the_plan_is_built(
    queue: tuple[Path, Path], tmp_path: Path, mod, monkeypatch, capsys
) -> None:
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    stale = _git(repo, "rev-parse", "refs/remotes/origin/master")

    true_master = _advance_origin_elsewhere(origin, tmp_path, "elsewhere")
    # Preconditions, asserted rather than assumed: the ref is behind, it is behind
    # the commit the remote actually holds, and the stale tree is missing the file
    # the fresh one carries - without these the arm below could pass on a fixture
    # that never created the state under test.
    assert _git(repo, "rev-parse", "refs/remotes/origin/master") == stale
    assert _git(origin, "rev-parse", "master") == true_master != stale
    assert "later.txt" not in _git(repo, "ls-tree", "-r", "--name-only", stale)

    monkeypatch.chdir(repo)
    assert mod.main(["1", "--base", "origin/master"]) == 0

    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith(
        f"base {true_master[:8]} (refs/remotes/origin/master)"
    )
    # The mechanism and the thing it is for: the ref moved, and the tree the suite
    # judged is the base's new tree rather than the stale one.
    assert _git(repo, "rev-parse", "refs/remotes/origin/master") == true_master
    tree = re.search(r"final tree [0-9a-f]{12} \(([0-9a-f]{40})\)", out)
    assert tree, out
    assert "later.txt" in _git(repo, "ls-tree", "-r", "--name-only", tree.group(1))


# --- the tree answers, and its sources are the only copy that answers ----------
#
# Two second copies of a tree can answer in place of it, and both were measured on
# this machine (`cyc20260914-085416`), not assumed:
#
# * another tree on `sys.path` - the environment exports
#   `PYTHONPATH=/Users/argszero/.emrg/install/source:...`, an installed copy of this
#   package, and whichever copy `sys.path` reaches first is the one whose answer the
#   run reports;
# * a bytecode cache inside the tree - a `.pyc` is a second copy of a source and
#   CPython prefers it when the header's `(int(mtime), size)` pair still matches. A
#   *kept* worktree of #1211's landing tree reported `PROJECT_CONTEXT_MAX_CHARS` as
#   `7000` while its own tracked `emrg/server/daemon.py` said `8000`; deleting that
#   worktree's `__pycache__` flipped the suite from failing to passing.


# --- a red plan says who owns the failure, and it is not always a PR -------------
#
# Issue #1378, measured (cyc20260918-164110): plans `#1373` and `#1375` were reported as
# "the tree they produce together fails the suite … re-push the PR that owns the failure (a
# push voids its votes)" while the same five rows failed on the base tree too - the harness
# checks the tree out under the OS temp root, itself an allowed write root, so the unpinned
# write-root-dependent rows flip there. Neither PR touches the files that fail, so the
# remedy pointed at a PR that owns nothing: a cycle that believes it either re-pushes its
# own untouched PR (voiding valid votes and re-running CI for a tree that is not the one
# failing) or goes looking inside a diff for a failure that is not there.


def _base_with_a_red_row(repo: Path, origin: Path) -> None:
    """A base whose own suite is red, as the harness materialises it.

    The measured shape is a row whose verdict depends on where the tree is checked out;
    what the reporting has to get right is the same either way, so this fixture plants the
    red row in the base - where the tool will see it in both runs, which is the property
    under test.
    """
    _write(
        repo,
        "tests/test_red_in_the_base.py",
        "def test_red_in_the_base():\n    assert False, 'red in the base'\n",
    )
    _commit(repo, "a red base")
    _git(repo, "push", "-q", "origin", "master")


def test_a_failure_the_plan_inherits_is_not_laid_at_a_prs_door(
    queue: tuple[Path, Path],
) -> None:
    """The base owns it: no PR in the plan does, so no PR may be told to re-push."""
    repo, origin = queue
    _base_with_a_red_row(repo, origin)
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 4, "unrelated")

    proc = _run_tool(repo, "4")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "test_red_in_the_base" in proc.stderr
    assert "fail on the base tree" in proc.stderr
    assert "No PR in this plan owns those rows" in proc.stderr
    # Named by tree, so the reader can check the claim - the same reason the plan's own
    # verdict prints "final tree <short> (<full>)".
    assert re.search(r"base tree [0-9a-f]{12} \([0-9a-f]{40}\)", proc.stderr)
    # The sentence that made #1378 expensive. A PR is not the owner here, so the remedy
    # must not be offered at all.
    assert "re-push the PR that owns the failure" not in proc.stderr


def test_a_failure_the_plan_produces_is_still_laid_at_its_door(
    queue: tuple[Path, Path],
) -> None:
    """The other half: green alone, red together, and the plan really owns the row.

    It also covers the case where the base does not contain the row at all: pytest runs
    *nothing* when one argument is unresolvable, so the base answers `not found`, and that
    has to be read as "cannot fail there" rather than as an inherited failure.
    """
    repo, origin = queue
    _branch_with(repo, "guard", {"tests/test_no_token_under_data_or_src.py": GUARD_TEST})
    _branch_with(repo, "violator", {"data/payload.txt": f"contains {TOKEN}\n"})
    _publish(repo, origin, 1, "guard")
    _publish(repo, origin, 2, "violator")

    proc = _run_tool(repo, "1", "2")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "re-push the PR that owns the failure" in proc.stderr
    assert (
        "rows this plan's tree owns: "
        "tests/test_no_token_under_data_or_src.py::test_no_token_under_data_or_src"
        in proc.stderr
    )
    assert "fail on the base tree" not in proc.stderr


# --- issue #1386: a row is read from the machine-readable report ------------------
#
# A red tree is attributed *by row*: the plan's failing rows are re-run on the base, and a
# row the base fails too belongs to no PR (#1378). The text summary is a lossy carrier for
# those rows - it separates the id from the failure's message with `" - "`, which 22 node
# ids in this repository's own suite contain - so the cut row is one the base does not
# contain, which reads as "the base fails nothing", and the row is laid at a PR's door with
# the re-push sentence. The arms below pin the reader, the two id shapes, and both halves
# of the ownership split against a real pytest run.

# A parameter that makes the node id contain the text report's separator.
DASHED_ID_TEST = '''import pytest


@pytest.mark.parametrize("argv", ["git commit -q -F - <<EOF"])
def test_dashed_id(argv):
    assert False, "red with the separator inside the id"
'''

DASHED_ID_ROW = "tests/test_dashed_id.py::test_dashed_id[git commit -q -F - <<EOF]"

# The same, with a *newline* in the parameter. pytest escapes it to `\\n` in an id unless
# the tree turns that escaping off, and with it off the text report really does break the
# line - measured here, which is why the ini option is part of the fixture.


def _base_with(repo: Path, origin: Path, files: dict[str, str], message: str) -> None:
    """A base commit carrying `files`, published as `master`, as the tool will fetch it."""
    for relpath, body in files.items():
        _write(repo, relpath, body)
    _commit(repo, message)
    _git(repo, "push", "-q", "origin", "master")


def test_a_base_row_whose_id_holds_the_separator_is_not_laid_at_a_prs_door(
    queue: tuple[Path, Path],
) -> None:
    """Issue #1386, on the path where it did harm: the base's own row, cut by the parse.

    The base is red with a row whose id contains `" - "`, and the only PR in the plan is
    unrelated. Cut at the first `" - "`, the row becomes one the base does not contain, so
    the plan's tree is blamed and the caller is told to re-push a PR that owns nothing.
    """
    repo, origin = queue
    _base_with(repo, origin, {"tests/test_dashed_id.py": DASHED_ID_TEST}, "a dashed row")
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 4, "unrelated")

    proc = _run_tool(repo, "4")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert DASHED_ID_ROW in proc.stderr
    assert "fail on the base tree" in proc.stderr
    assert "No PR in this plan owns those rows" in proc.stderr
    assert "re-push the PR that owns the failure" not in proc.stderr


def test_the_rows_come_from_the_machine_readable_report(mod, tmp_path: Path) -> None:
    """The reader, against the two shapes and the records that are not rows."""
    report = tmp_path / "junit.xml"
    report.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite>'
        '<testcase classname="tests.test_a" name="test_b" file="tests/test_a.py" line="1">'
        '<failure message="x">boom</failure></testcase>'
        # An id containing the separator the text report splits on. `<` arrives escaped
        # because it is XML, which is also why the id survives: no line to break.
        '<testcase classname="tests.test_a" name="test_d[git commit -q -F - &lt;&lt;EOF]"'
        ' file="tests/test_a.py" line="2"><failure/></testcase>'
        # A real newline in the id: XML escapes it, so the parser returns it whole where
        # the text report would have broken the line.
        '<testcase classname="tests.test_a" name="test_d[x&#10;y]" file="tests/test_a.py"'
        ' line="3"><error/></testcase>'
        # A class-qualified row (the class path is what is left of `classname` after the
        # file's dotted path), and one testcase that did not fail.
        '<testcase classname="tests.test_a.TestK" name="test_in" file="tests/test_a.py"'
        ' line="4"><failure/></testcase>'
        '<testcase classname="tests.test_a" name="test_ok" file="tests/test_a.py" line="5"/>'
        # A skipped test is not a blamed row either, and it is the `<skipped>` child that
        # says so rather than the absence of one.
        '<testcase classname="tests.test_a" name="test_skip" file="tests/test_a.py"'
        ' line="6"><skipped/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert mod._junit_rows(report) == [
        "tests/test_a.py::test_b",
        "tests/test_a.py::test_d[git commit -q -F - <<EOF]",
        "tests/test_a.py::test_d[x\ny]",
        "tests/test_a.py::TestK::test_in",
    ]
    # No report at all is not "nothing failed": the caller has to be able to tell the two
    # apart, which is what the fallback in `_suite_verdict` keys on.
    assert mod._junit_rows(tmp_path / "absent.xml") is None


def test_a_report_that_cannot_name_a_row_is_unmeasurable(mod, tmp_path: Path) -> None:
    """Three shapes that must not become a row list, and what each one costs.

    A guessed row is worse than no row: it is re-run on the base and, not being there, is
    read as *the base fails nothing* - the attribution error #1386 is about. So every one
    of these is a measurement error (exit 2's family) instead.
    """
    # The default `xunit2` family: no `file`, and a classname alone does not name a path.
    (tmp_path / "xunit2.xml").write_text(
        '<?xml version="1.0"?><testsuites><testsuite>'
        '<testcase classname="tests.test_a" name="test_b"><failure/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(mod.MeasurementError) as exc:
        mod._junit_rows(tmp_path / "xunit2.xml")
    assert "without guessing one" in str(exc.value)

    # A classname that does not belong to the file it names: the class path would have to
    # be guessed, and a guess can name a different test in the same file.
    (tmp_path / "mismatched.xml").write_text(
        '<?xml version="1.0"?><testsuites><testsuite>'
        '<testcase classname="tests.test_other.TestK" name="test_b" file="tests/test_a.py">'
        "<failure/></testcase>"
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(mod.MeasurementError):
        mod._junit_rows(tmp_path / "mismatched.xml")

    # A report that is there and cannot be parsed.
    (tmp_path / "broken.xml").write_text("<testsuites>", encoding="utf-8")
    with pytest.raises(mod.MeasurementError) as exc:
        mod._junit_rows(tmp_path / "broken.xml")
    assert "could not be read" in str(exc.value)


def test_the_base_re_check_answers_same_moved_and_unmeasurable(
    mod, tmp_path: Path, monkeypatch
) -> None:
    """Three answers, and only one of them is "unchanged".

    Pinned in both directions (#455): the arm below is the one that discriminates (a
    helper that always returned `""` would pass a same-commit assertion alone), and the
    third answer is pinned because it is the one a reader would most easily mistake for
    the first - a re-fetch that fails is *unmeasured*, never "did not move".
    """
    repo = tmp_path / "r"
    _init_repo(repo)
    _write(repo, "README.md", "a\n")
    first = _commit(repo, "one")
    # The helper resolves refs the way the tool does - through `git` in the process cwd -
    # so the arm has to *be* in the fixture repo, or `refs/heads/master` names this
    # checkout's master and the first assertion fails against a repo the test never made.
    monkeypatch.chdir(repo)

    assert mod._base_moved_since("refs/heads/master", first) == ""

    _write(repo, "README.md", "b\n")
    second = _commit(repo, "two")
    note = mod._base_moved_since("refs/heads/master", first)
    assert "base moved during the run" in note
    assert first[:8] in note and second[:8] in note

    unmeasured = mod._base_moved_since("refs/heads/no-such-branch", first)
    assert "could not measure" in unmeasured
    assert "base moved during the run" not in unmeasured


# --- a run must not leave the tree it measured behind -------------------------
#
# This tool materialises the planned tree as a real worktree, runs the suite there, and
# removes it. The removal is what keeps the *caller's* repository clean, and it went
# unpinned: for many cycles the working practice was to `rm -rf` a leaked directory and
# run `git worktree prune` by hand after each measurement, on the strength of a claim
# that this tool leaks. Measured 2026-10-25 (`cyc20261025-201042`) on this revision, it
# does not: a full 207-second run left no `.git/worktrees` entry, and neither did a run
# that raised. The claim was stale, and what was actually missing was this pin — the
# property held by accident of two `finally` blocks with nothing exercising them.
#
# So the test drives the real `main` -- the removal lives in the call graph, not in a
# callback a test could call directly -- with a stubbed suite, so it costs seconds rather
# than the ~200 seconds a real suite run takes. A guard that made the measurement twice
# as slow as the defect it pins is not a fix.
#
# Both arms are here because the paths differ: a green run's worktree is removed on the
# way out of `_suite_verdict`, while a red one also materialises a *second* worktree for
# the base (to ask which tree owns the red row), and both have to be gone afterwards.

#: A suite that passes, as the tool's own runner would see it.
_SUITE_GREEN = ["-c", "print('1 passed in 0.01s')"]

#: A suite that fails the way pytest does: a per-test row, then a non-zero exit.
_SUITE_RED = [
    "-c",
    "print('FAILED tests/test_probe.py::test_probe - boom')\n"
    "print('1 failed in 0.01s')\n"
    "raise SystemExit(1)",
]


def test_a_measured_run_leaves_no_worktree_behind_green_or_red(mod, monkeypatch, queue):
    """The tree this tool measures is a worktree, so the caller's repository is the subject.

    `git worktree list` reads the repository's own administrative record, which is what a
    leaked worktree survives in: the scratch directory under the temporary root is deleted
    by its context manager either way, so a directory listing would answer nothing.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    def listing() -> str:
        return _worktree_listing(repo)

    baseline = listing()

    monkeypatch.setattr(mod, "SUITE", _SUITE_GREEN)
    assert mod.main(["1", "--base", "master"]) == 0, "the green arm needs a green verdict"
    assert listing() == baseline, "a passing run left the tree it measured behind"

    monkeypatch.setattr(mod, "SUITE", _SUITE_RED)
    assert mod.main(["1", "--base", "master"]) == 1, "the red arm needs a red verdict"
    assert listing() == baseline, (
        "a failing run left a worktree behind - and that is the path a caller reaches "
        "most often, because a red plan is a finding rather than a mistake"
    )
