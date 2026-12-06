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
* the suite runs in a real worktree, not an extracted archive (an archive has no
  `.git`, and this repo's tests resolve paths through git, so the harness would
  report failures on every input - a device measuring itself).

Hermetic: real local git repos, a local bare remote exposing `refs/pull/<N>/head`,
no network, no GitHub.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import time
import sys
from pathlib import Path, PureWindowsPath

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

GIT_METADATA_TEST = '''"""A check that only a checked-out tree can satisfy."""

import pathlib
import subprocess
import time


def test_the_tree_has_git_metadata():
    root = pathlib.Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, "the tree was extracted rather than checked out"
'''


KEPT_MARKER_SENTINEL = "KEPT-TREE-ONLY-MARKER-6b53c0d"

# Placed in a *kept* tree only, so a collection can be attributed rather than assumed.
# Deliberately failing: `-q` reports a failing test by name and a passing one as a dot,
# and the name is the evidence - the whole defect is a command that looks pinned to one
# tree while answering about another, where the count difference alone is easy to explain
# away.
KEPT_MARKER_TEST = f'''"""Exists only in the kept tree, so what collected it can be named."""


def test_the_kept_tree_only_marker():
    assert False, "{KEPT_MARKER_SENTINEL}"
'''


def _load_module():
    spec = importlib.util.spec_from_file_location("check_merge_plan_suite", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod():
    return _load_module()


def _fallback_unmeasurable(mod, root: Path, own: str) -> str | None:
    """Why the pytest-less fallback arm cannot measure in this tree, or `None`.

    The arm measures the gate's interpreter fallback, and that fallback is a search
    over `root/.venv` - so *whether the search has anything to find* is a property of
    the tree the arm is running in, not of the code it measures. Asserting it made
    every landing-tree measurement of a tree carrying this file report one red row the
    base does not fail: the gate runs the suite in a freshly added worktree, and a
    fresh worktree has no populated `.venv` - the gate's own header says so, and it is
    where the gate does its measuring (measured 2026-09-28 on #1688's own landing tree,
    reported by `cyc20260928-171322`, reproduced in a worktree of the head: the
    checkout carries `.venv/Scripts/python.exe`, the worktree carries neither
    spelling).

    So the premise is asked as a question, of the gate's own search
    (`_suite_interpreter(own=..., repo_root=...)`) rather than of `REPO_ROOT/.venv` -
    one implementation of "which interpreter runs the suite", which is also what the
    arm's assertions are about. A tree where the search finds nothing is reported
    *unmeasurable* (a skip that names the reason), never as a pass and never as a
    failure the tree does not own.

    `own` is the interpreter the shim would enter the gate through; the reason checks
    it in the order the arm depends on them.
    """
    if not own or not os.path.isfile(own):
        return (
            "this environment names no base interpreter to enter the gate through "
            f"(sys._base_executable={own!r}), so there is no pytest-less binary here "
            "and this arm would measure nothing"
        )
    if mod._can_import_pytest(own):
        return (
            f"the interpreter the shim would enter ({own}) can import pytest, so the "
            "fallback would never be asked and this arm would measure nothing"
        )
    found = mod._suite_interpreter(own=own, repo_root=root)
    if not mod._can_import_pytest(found):
        candidates = [(root / relative).as_posix() for relative in mod._VENV_INTERPRETERS]
        return (
            "this tree carries no environment the gate's fallback could use (none of "
            f"{candidates} imports pytest), so the fallback has nothing to find and "
            "this arm would measure the refusal - it runs where an environment exists, "
            "which is what CI's `uv sync` provides"
        )
    return None


def _load_sibling(name: str):
    """A sibling gate, loaded from its own file so its constant is the one it runs.

    Registered in `sys.modules` before `exec_module`, the loader rule the family's scripts
    follow for each other: these modules resolve annotations through
    `sys.modules[cls.__module__]`, so a sibling that grows a dataclass would otherwise fail
    to load here for a reason unrelated to what is being asserted.
    """
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None, f"could not load {name}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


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


def test_a_reordered_plan_is_reported_in_the_order_it_was_given(
    queue: tuple[Path, Path],
) -> None:
    """Order is the caller's decision and is echoed, never silently sorted."""
    repo, origin = queue
    _branch_with(repo, "first", {"notes.md": "first\n"})
    _branch_with(repo, "second", {"other.md": "second\n"})
    _publish(repo, origin, 7, "first")
    _publish(repo, origin, 3, "second")

    proc = _run_tool(repo, "7", "3")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "plan: #7 -> #3" in proc.stdout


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


def test_the_suite_runs_in_a_real_worktree_not_an_extracted_archive(
    queue: tuple[Path, Path],
) -> None:
    """Pins the materialisation: an archive has no `.git`, and this repo's tests
    resolve paths through git, so an archive harness fails on every input - a
    device measuring itself rather than the plan."""
    repo, origin = queue
    _branch_with(repo, "gitmeta", {"tests/test_the_tree_has_git_metadata.py": GIT_METADATA_TEST})
    _publish(repo, origin, 1, "gitmeta")

    proc = _run_tool(repo, "1")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_scratch_root_is_one_canonical_spelling(mod, tmp_path: Path) -> None:
    """A non-canonical spelling goes in, the one directory comes out.

    `tempfile` builds the harness's scratch out of the environment's `TEMP`, so the
    worktree's spelling is whatever that carries - on the host this was measured on, an
    8.3 short name. `Path.resolve()` is the form Python's own path arithmetic produces,
    so a scratch handed to the child unchanged gives one directory two names, and every
    row that compares them fails on a healthy tree (measured 2026-09-28,
    `cyc20260928-153422`: 26 rows, all green once the path was resolved).

    The stand-in for the short name here is `..` - portable, and carrying the property
    that matters (a spelling that is not the canonical one) - with a control asserting
    the stand-in really is non-canonical, so a pathlib that collapsed it could not leave
    this arm passing vacuously.
    """
    (tmp_path / "sub").mkdir()
    rough = str(tmp_path / "sub" / "..")
    assert str(Path(rough)) != str(Path(rough).resolve()), (
        "the stand-in is not non-canonical on this host, so this arm proves nothing"
    )
    assert mod._scratch_root(rough) == tmp_path.resolve()


def test_a_refused_scratch_removal_keeps_the_measurement(
    mod, monkeypatch, capsys
) -> None:
    """A host that cannot delete the scratch tree loses the tree, never the answer.

    The failure this pins was measured 2026-12-05 on a Windows host under a
    `workspace-write` sandbox: `tempfile.TemporaryDirectory` performs a `chmod` before
    removing an entry, the sandbox refused it, and the `PermissionError` escaped the
    `with` that wrapped the run - so the gate printed its plan line and exited 2,
    "could not measure", having already run the suite. The same two runs each left a
    checkout-sized directory behind. Both directions are asserted here: the block's
    body still runs and returns through the `with`, and the path it could not remove is
    named on stderr, because a leftover nobody names is one nobody clears.
    """
    real_rmtree = shutil.rmtree

    def refuse(path, *args, **kwargs):
        raise PermissionError(5, "Access is denied", str(path))

    monkeypatch.setattr(mod.shutil, "rmtree", refuse)
    reached = False
    with mod._scratch_dir("emrg-scratch-test-") as scratch:
        assert Path(scratch).is_dir(), "the body was handed a tree that does not exist"
        reached = True
    assert reached, "the refusal escaped the context manager instead of being noted"
    err = capsys.readouterr().err
    assert "scratch tree left in place" in err
    assert scratch in err, "the note must name the tree, or nobody can delete it"
    monkeypatch.undo()
    real_rmtree(scratch, ignore_errors=True)


def test_every_scratch_path_the_child_is_handed_is_canonical() -> None:
    """The wiring, not the helper: a resolved scratch the call sites ignore is the defect.

    Read with `ast`, not by scanning lines. The arguments are what matter and they wrap
    across lines, and `_no_suite_verdict(` has `_suite_verdict(` inside it - a reader
    that went by lines would miss a fixed call and blame an unrelated one. Three call
    sites decide which tree a child is handed (the plan's own run, the base re-run, and
    step mode's per-step run); the count is asserted as well as the shape, so a scan that
    finds nothing cannot pass.
    """
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"_suite_verdict", "_still_red_on"}
    ]
    assert len(calls) >= 3, [ast.unparse(call) for call in calls]
    offenders = [
        ast.unparse(call)
        for call in calls
        if not any(
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id == "_scratch_root"
            for arg in call.args
        )
    ]
    assert not offenders, offenders


def _worktree_listing(repo: Path) -> str:
    """`git worktree list --porcelain` - one `worktree <path>` line per worktree.

    Porcelain rather than the decorative form, because the decorative line separates
    its fields with spaces and a path may contain one (a pytest temp directory under
    `C:/Users/<name with a space>/...` is an ordinary case).
    """
    return _git(repo, "worktree", "list", "--porcelain")


#: The GUI's dependencies live here, not in the repository root's `node_modules`.
_GUI_NODE_MODULES = "emrg/gui/node_modules"


#: Where the note's `ln -sfn <source> <destination>` line joins its two operands. The note
#: interpolates them unquoted, so a path may itself contain a space and whitespace is not a
#: splitter for it — but the source always ends with `node_modules`, so the space that
#: separates it from the destination is the line's one unambiguous seam.
_OPERAND_SEAM = "node_modules "


def _node_remedy(note: str) -> tuple[str, str]:
    """The `(source, destination)` of the node remedy the note prints.

    Read at the seam, never on whitespace. Measured 2026-09-19 (`cyc20260919-065231`),
    the previous `line.split()` reader required exactly five fields, so a path carrying a
    space made it raise `the note prints no node remedy` while the note printed the remedy
    on that very line — a wrong cause, the same class as the `_worktree_listing` backslash
    defect one function up (paths must not be compared by splitting them). Both halves are
    still read: a line whose source is the repository root's `node_modules` answers False.

    A line the seam cannot be found in is reported as *unmeasurable*, with the line: a
    reshaped note (quoted operands, or a source that is not a `node_modules` at all) needs
    this reader taught, and must not read as "no remedy printed".
    """
    for line in note.splitlines():
        stripped = line.strip()
        if not stripped.startswith("node:"):
            continue
        command = stripped[len("node:") :].strip()
        if not command.startswith("ln -sfn "):
            continue
        operands = command[len("ln -sfn ") :].rstrip()
        cut = operands.find(_OPERAND_SEAM)
        if cut == -1:
            raise AssertionError(
                "the note's node line is not `ln -sfn <source>/node_modules <destination>`"
                f", so its two paths cannot be read apart: {stripped!r}"
            )
        source = operands[: cut + len("node_modules")]
        return source, operands[cut + len(_OPERAND_SEAM) :].strip()
    raise AssertionError(f"the note prints no node remedy:\n{note}")


def _node_remedy_links_the_guis_own_deps(note: str) -> bool:
    """True when the node remedy links the *GUI's* `node_modules`, not the root's.

    The source is the load-bearing half, and the destination cannot discriminate it:
    the root form (`ln -sfn <main>/node_modules <kept>/emrg/gui/node_modules`) contains
    the string `emrg/gui/node_modules` too, which is why the assertion that stood here
    passed for a link that fixed nothing. Measured 2026-09-19 (`cyc20260919-060712`) on
    landing tree `f96d6515c734`: the repository root has no `node_modules` at all — there
    is no root `package.json` either, so `ln -sfn` there leaves a *dangling symlink* —
    and linking it is indistinguishable from linking nothing: the GUI suite reports 126
    passed / 1 failed (`test/integration.test.js`, `Cannot find module 'ws'`) either way,
    and 126 / 0 / 8 skipped once the GUI's own directory is linked.
    """
    source, destination = _node_remedy(note)
    return source.endswith(_GUI_NODE_MODULES) and destination.endswith(_GUI_NODE_MODULES)


def test_the_node_remedy_reader_rejects_the_root_form() -> None:
    """The instrument's control: the wrong link source must read as wrong.

    Without this, `_node_remedy_links_the_guis_own_deps` could return True for anything
    (the shape the previous assertion effectively had) and the arm it now backs would
    still pass. Three shapes, because the two halves fail independently: the right
    source with the right destination, the root source, and a destination that is not
    the GUI's directory at all.
    """
    def note(source: str, destination: str = "/kept/emrg/gui/node_modules") -> str:
        return f"    node:   ln -sfn {source} {destination}\n"

    assert _node_remedy_links_the_guis_own_deps(note("/main/emrg/gui/node_modules"))
    assert not _node_remedy_links_the_guis_own_deps(note("/main/node_modules"))
    assert not _node_remedy_links_the_guis_own_deps(
        note("/main/emrg/gui/node_modules", "/kept/node_modules")
    )


def test_the_node_remedy_reader_reads_paths_that_carry_a_space() -> None:
    """The note's paths are unquoted, so a space in one is ordinary, not malformed.

    Measured 2026-09-19 (`cyc20260919-065231`) against the `line.split()` reader this one
    replaced, on the two paths a host really has: `<main>` = `/Users/John Smith/main`, and
    a kept directory named `kept dir`. Both made it raise `the note prints no node remedy`
    — the remedy was printed on that line, so the message named the wrong cause and the
    arm guarding the remedy would have redded on such a host while passing here (pytest's
    `tmp_path` carries no space). It answers `True` for a spacey source, a spacey
    destination, and for both at once, and still `False` for the root form spelled with a
    spacey main checkout.
    """
    def note(source: str, destination: str) -> str:
        return f"    node:   ln -sfn {source} {destination}\n"

    spacey_main = "/Users/John Smith/main"
    spacey_kept = "/Users/John Smith/tmp/kept dir"
    assert _node_remedy_links_the_guis_own_deps(
        note(f"{spacey_main}/emrg/gui/node_modules", f"{spacey_kept}/emrg/gui/node_modules")
    )
    assert _node_remedy_links_the_guis_own_deps(
        note("/main/emrg/gui/node_modules", f"{spacey_kept}/emrg/gui/node_modules")
    )
    assert not _node_remedy_links_the_guis_own_deps(
        note(f"{spacey_main}/node_modules", "/kept/emrg/gui/node_modules")
    )


def test_the_node_remedy_reader_reports_a_reshaped_line_as_unmeasurable() -> None:
    """Two different failures must not share one message (`cyc20260919-065231`).

    A line this reader cannot take apart — quoted operands are the shape an outside review
    measured, where the old reader answered a silent `False` (the quote landing in the
    `endswith` comparison) — is a *failure to measure*, so it raises with the line. "The
    note prints no node remedy" is reserved for a note that prints none, which is the
    distinction that keeps a format change from being read as a missing remedy.
    """
    quoted = (
        '    node:   ln -sfn "/main/emrg/gui/node_modules" "/kept/emrg/gui/node_modules"\n'
    )
    with pytest.raises(AssertionError, match="cannot be read apart"):
        _node_remedy(quoted)

    no_remedy = "kept /tmp/kept (tree abc)\n  git worktree remove --force /tmp/kept\n"
    with pytest.raises(AssertionError, match="prints no node remedy"):
        _node_remedy(no_remedy)


def _worktree_listing_names(listing: str, path: Path) -> bool:
    """Does this listing name `path` as one of its worktrees?

    Compared as forward-slash spellings, because the two sides disagree about the
    separator on Windows: git prints `C:/Users/.../kept` while `str(Path.resolve())`
    is `C:\\Users\\...\\kept`. Measured on the `windows-2025` leg (2026-09-17) - the
    first version asserted `str(path.resolve()) in listing` and failed with the kept
    worktree plainly present in the listing, and in the same test its negative twin
    (`not in`) *passed* for the same wrong reason, so that arm was vacuous there.

    The same two-entry-point class as `tests/test_conflict_markers.py` (git's own
    spelling, and `str(Path)`); the fix is the same shape: normalise, never compare
    raw spellings. Pinned in both directions by
    `test_the_worktree_listing_is_matched_across_separators`, which replays the
    Windows shape with `PureWindowsPath` so the instrument is discriminating on POSIX.
    """

    def normalise(text: str) -> str:
        return text.replace("\\", "/")

    wanted = normalise(path.as_posix())
    named = (
        line[len("worktree ") :]
        for line in listing.splitlines()
        if line.startswith("worktree ")
    )
    return any(normalise(name) == wanted for name in named)


def test_a_kept_worktree_is_the_tree_the_run_measured(
    queue: tuple[Path, Path], tmp_path: Path
) -> None:
    """`--keep DIR` leaves behind the tree this run answered *for*, not a rebuild of it.

    Reviewing a PR means running your own probe on the tree whose sha was published;
    rebuilding that tree by hand is how a verdict about a different tree gets written
    (measured this cycle: two hand-built landing-tree worktrees, each needing its
    `git write-tree` checked against the printed sha before the arms meant anything).
    So the kept worktree must hash to the printed sha, must contain both PRs, and the
    run that keeps it must reach the same verdict as the run that deletes it - keeping
    is a side effect of the measurement, never a second measurement.
    """
    repo, origin = queue
    _branch_with(repo, "guard", {"tests/test_no_token_under_data_or_src.py": GUARD_TEST})
    _branch_with(repo, "violator", {"data/payload.txt": f"contains {TOKEN}\n"})
    _publish(repo, origin, 1, "guard")
    _publish(repo, origin, 2, "violator")

    plain = _run_tool(repo, "1", "2")
    kept_dir = tmp_path / "kept"
    kept = _run_tool(repo, "1", "2", "--keep", str(kept_dir))

    # Same verdict and same tree with and without --keep.
    assert plain.returncode == 1, plain.stdout + plain.stderr
    assert kept.returncode == 1, kept.stdout + kept.stderr
    assert "test_no_token_under_data_or_src" in kept.stdout
    match = re.search(r"final tree [0-9a-f]{12} \(([0-9a-f]{40})\)", kept.stdout)
    assert match, kept.stdout
    assert match.group(1) in plain.stdout

    # The directory left behind *is* that tree, checked out, with both PRs in it.
    assert kept_dir.is_dir()
    assert _git(kept_dir, "write-tree") == match.group(1)
    assert (kept_dir / "tests" / "test_no_token_under_data_or_src.py").is_file()
    assert (kept_dir / "data" / "payload.txt").is_file()
    assert _worktree_listing_names(_worktree_listing(repo), kept_dir)

    # The note names the path, the tree, and the two traps every fresh worktree has -
    # no `.venv` (so `uv run pytest` there reports that no suite ran) and no
    # `node_modules` (so the GUI suite reds `test/integration.test.js`, which cannot
    # resolve `ws`). Both were reported as defects before, which is why the tool says them
    # out loud - and it prints the remedy for each, because a warning without one costs
    # the next reader the same discovery. Shape-matched, not path-matched: the note prints
    # git's spelling of the main checkout, which is a forward-slash path on Windows too.
    assert "kept " in kept.stdout and kept_dir.name in kept.stdout
    assert ".venv" in kept.stdout and "node_modules" in kept.stdout
    assert f"PYTHONPATH={kept_dir}" in kept.stdout
    assert "-m pytest tests/ -q" in kept.stdout
    assert _node_remedy_links_the_guis_own_deps(kept.stdout), kept.stdout

    # The file list the note blames is a fact about the *node tests' content*, not about
    # the worktree, so it goes stale the moment one of those tests is fixed - and it did:
    # the note said the suite "fails two files" (the spawn-args test and
    # `test/integration.test.js`) long after #1501 made the first of those pass in a
    # worktree with no `.venv`, and a reader who saw one failure instead of two had no way
    # to tell a fixed defect from a regression. Pinned in both directions, because the
    # counts the note also prints stay true either way: the `ws` failure must be named,
    # and the retired claim must not come back. Measured 2026-09-21, one fresh worktree
    # per side, each node suite run in full: **two** failing files on `05df2638`, **one**
    # on `14f6aacb`.
    assert "test/integration.test.js" in kept.stdout
    assert "fails two files" not in kept.stdout, (
        "the note blames a file that no longer fails in a fresh worktree"
    )

    # ...and the note was only one of that sentence's two carriers: the module docstring
    # carried it too, and nothing in this file reads the script's own text, so correcting
    # the printed line alone left the docstring free to drift back — the same defect class
    # this PR repairs, one carrier over. Asserted over the file rather than the printed
    # line, so both carriers are one row (read without a checkout: 2 occurrences at
    # `05df2638`, 0 at this head).
    #
    # Pinned on the *retired form*, not on its subject. The corrected sentence legitimately
    # reads "a tree from before it shows two failing files", so an assertion on that
    # near-synonym would red a true statement about the boundary; the phrasing that must
    # not come back is the one blaming two files in the present tense.
    assert "fails two files" not in SCRIPT.read_text(encoding="utf-8"), (
        "the docstring carried the same retired claim as the note, and no assertion reads it"
    )

    # The removal line it prints is the one that works.
    _git(repo, "worktree", "remove", "--force", str(kept_dir))
    assert not kept_dir.exists()
    assert not _worktree_listing_names(_worktree_listing(repo), kept_dir)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "the note's remedies are POSIX-shaped (`<main>/.venv/bin/python`, `ln -sfn`), so the "
        "line it prints cannot be executed on the windows leg; the shape assertions in "
        "test_a_kept_worktree_is_the_tree_the_run_measured still run there"
    ),
)
def test_the_printed_python_remedy_measures_the_kept_tree(
    queue: tuple[Path, Path], tmp_path: Path
) -> None:
    """The remedy the note prints has to answer about the tree the note is about.

    The line is printed in the main checkout and carries `PYTHONPATH=<kept>`, which looks
    pinned and is not: for `-m pytest`, `sys.path[0]` is the process CWD and the
    positional `tests/` resolves against it, so copied verbatim from where it is printed
    the line measures the *main* checkout - the injury this tool exists to prevent, printed
    by the tool. Measured 2026-09-17 (`cyc20260917-142057`) in both directions: as printed,
    `2797 deselected` of the main suite, the kept tree's marker test not collected, `import
    emrg` from `<main>/emrg/__init__.py`; with `cd <kept> &&` in front, the marker
    collected and `import emrg` from the kept tree. `_suite_verdict` pins both (its
    `cwd=str(worktree)`, `_suite_env`'s `PYTHONPATH`), so the printed remedy keeping only
    the weaker of the two is the whole defect.

    Attribution, not spelling: a sentinel test file that exists *only* in the kept tree,
    the printed line run verbatim from the checkout it is printed in (the harness's own
    cwd, which `_main_worktree` also names), and the sentinel required to be named in the
    output. The shape of the line is asserted too, because the failing behaviour is not a
    wrong string but a missing `cd` - and a regression would otherwise be caught only by a
    slow arm (the main suite) that happens to red.

    The fixture's `repo` is the main checkout here, so it gets the `.venv/bin/python` the
    note names: every other arm of this file asserts the note's *text*, and this is the one
    that runs it. Created *after* the harness run, deliberately - the fixtures commit with
    `git add -A`, and whether a `.venv` directory is committed depends on the machine's
    gitignore configuration. Measured on the `ubuntu-latest` leg (run for head `0d28ff9e`):
    with the symlink in place first, `_branch_with`'s `git add -A` committed it on the
    branch, the fixture's `git checkout master` then removed it, and the printed line failed
    with `/bin/sh: .../repo/.venv/bin/python: not found`. The same arm passed on the
    development machine, which has a global `.venv/` ignore (this repo ignores `.venv/`
    too) - so the difference was scaffolding, not the line under test. Hence the explicit
    `exists()` assertion as well: if the scaffold is what breaks, it has to say so itself.

    The scaffold is an *exec wrapper*, not a symlink to this suite's interpreter. Measured
    on the `ubuntu-latest` leg (run for head `631944fd`): with `<repo>/.venv/bin/python` a
    symlink to `sys.executable`, the line ran and answered `No module named pytest`.
    CPython locates a venv through the directory of the path it was invoked *as*
    (measured here both ways: `<repo>/.venv/bin/python -c "import sys; print(sys.prefix)"`
    through a symlink prints the base interpreter's prefix, because the invoked directory
    carries no `pyvenv.cfg`, while an `exec` of that same target prints the venv's) - and
    on the runner the base interpreter has no pytest. The arm stayed green on the
    development machine only because *this host's* uv base python happens to have pytest
    in its own site-packages (`.../uv/python/cpython-3.13.3-.../site-packages/pytest/`),
    which is an accident of the host and not a property of the line. Executing the same
    interpreter by its own path reproduces the environment it was launched with, venv or
    not, so the arm measures the remedy and not the runner's interpreter layout.
    """
    repo, origin = queue
    _branch_with(repo, "guard", {"tests/test_no_token_under_data_or_src.py": GUARD_TEST})
    _publish(repo, origin, 1, "guard")

    kept_dir = tmp_path / "kept"
    kept = _run_tool(repo, "1", "--keep", str(kept_dir))
    assert kept.returncode == 0, kept.stdout + kept.stderr

    remedy = next(
        line.strip().removeprefix("python: ")
        for line in kept.stdout.splitlines()
        if line.strip().startswith("python: ")
    )

    # A wrapper, not a symlink: see the docstring (head `631944fd`, `ubuntu-latest`, where
    # the symlink ran as the base interpreter and reported `No module named pytest`).
    interpreter = repo / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True, exist_ok=True)
    interpreter.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8"
    )
    interpreter.chmod(0o755)
    can_run = subprocess.run(
        [str(interpreter), "-m", "pytest", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert can_run.returncode == 0, (
        "the scaffolding interpreter cannot run pytest, so this arm measures nothing: "
        + (can_run.stdout or "")
        + (can_run.stderr or "")
    )

    _write(kept_dir, "tests/test_kept_tree_only_marker.py", KEPT_MARKER_TEST)

    proc = subprocess.run(
        remedy,
        shell=True,
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert KEPT_MARKER_SENTINEL in out, out[-2000:]
    # The count, because `-q` names failing tests only: the kept tree collects its own
    # `tests/test_seed.py` *and* the PR's `test_no_token_under_data_or_src.py` *and* the
    # marker, so 3 collected / 1 failed. The main checkout would collect `test_seed.py` and
    # the marker (2 collected) - which is what a missing `cd` measures.
    assert "1 failed, 2 passed" in out, out[-2000:]

    # The shape is asserted *after* the run, deliberately: this is the secondary pin, and a
    # test whose first assertion is the spelling would red on a missing `cd` without ever
    # exercising the behaviour it exists to measure (measured on the mutation arm: with the
    # `cd` deleted, the behavioural assertions above fail on their own - the sentinel is not
    # collected and the count is the main checkout's).
    assert remedy.startswith(f"cd {kept_dir} && PYTHONPATH={kept_dir} "), remedy


def test_the_worktree_listing_is_matched_across_separators() -> None:
    """The kept-tree assertions must not depend on the platform's separator.

    `git worktree list` prints forward slashes on every platform (measured on the
    `windows-2025` runner: `C:/Users/runneradmin/.../kept 1541ddc (detached HEAD)`),
    while `str(Path.resolve())` prints backslashes on Windows. The Windows leg caught
    the naive `str(path) in listing`, and - the part that made it a real defect rather
    than a portability nit - the *negative* assertion in the same test passed there for
    the same wrong reason, so the arm proved nothing on that platform.

    Driving the matcher with a Windows-shaped listing and a `PureWindowsPath` is what
    makes the instrument discriminating **here**, on POSIX, where no real `git` run can
    produce the failing shape.
    """
    windows_listing = (
        "worktree C:/Users/a b/Temp/pytest-0/repo\n"
        "HEAD 6b53c0d0000000000000000000000000000000000\n"
        "branch refs/heads/master\n"
        "\n"
        "worktree C:/Users/a b/Temp/pytest-0/kept\n"
        "HEAD 1541ddc0000000000000000000000000000000000\n"
        "detached\n"
        "\n"
    )
    kept = PureWindowsPath("C:/Users/a b/Temp/pytest-0/kept")
    absent = PureWindowsPath("C:/Users/a b/Temp/pytest-0/other")

    assert _worktree_listing_names(windows_listing, kept)
    assert not _worktree_listing_names(windows_listing, absent)

    # The path contains a space, which is why the matcher reads whole `worktree <path>`
    # lines instead of splitting the decorative listing on whitespace.
    assert " " in kept.as_posix() and "worktree " in windows_listing

    # And the spelling this replaced: on Windows `str(...)` is the backslashed form, so
    # the old assertion was false there for a worktree that was really listed. Pinned as
    # a fact so the next reader cannot "simplify" the matcher back into the defect.
    assert str(kept) not in windows_listing


def test_the_note_names_a_main_checkout_that_exists(mod) -> None:
    """The remedy lines are commands only if the path in them is real.

    `_main_worktree` reads the first `worktree` line of `git worktree list --porcelain`,
    which is the main worktree on every invocation (measured: the same first line from
    the main tree and from a linked one). Asserted against this repository - the tests
    run in it - so the pinned fact is "the lookup answers with a checkout that has this
    agent in it", not a spelling.
    """
    found = mod._main_worktree()
    assert found is not None, "git could not name the main worktree"
    main = Path(found)
    assert main.is_dir()
    assert (main / "pyproject.toml").is_file(), f"{main} is not the main checkout"


def test_keep_refuses_the_two_ways_it_could_mislead(
    queue: tuple[Path, Path], tmp_path: Path
) -> None:
    """A combined `--steps --keep` and a stale directory are refusals, not surprises.

    `--steps` measures a different tree per step, so "the tree to keep" has no single
    answer; and a directory that already exists is not the tree this run measured, so
    leaving a kept worktree there would attach the caller's later checks to the wrong
    tree - the defect class this family of tools exists to remove.
    """
    repo, _origin = queue

    combined = tmp_path / "combined"
    proc = _run_tool(repo, "1", "--steps", "--keep", str(combined))
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "cannot be combined" in proc.stderr
    assert not combined.exists()

    stale = tmp_path / "stale"
    stale.mkdir()
    proc = _run_tool(repo, "1", "--keep", str(stale))
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "already exists" in proc.stderr
    # Both sides are `str(Path.resolve())` on the platform under test - the tool prints
    # the `--keep` argument it resolved, this line resolves the same directory - so this
    # one agreement does not cross separators and needs no normalising (unlike the
    # worktree listing above, where one side is git's own spelling). It passed on the
    # `windows-2025` leg, which is the evidence for that claim.
    assert proc.stderr.count(str(stale.resolve()))


def _plan_refs(repo: Path) -> list[str]:
    """The temp refs the harness parks fetched PR heads in, if any are left."""
    listed = _git(repo, "for-each-ref", "--format=%(refname)", "refs/emrg-plan-suite/")
    return [line for line in listed.splitlines() if line.strip()]


def test_a_successful_run_leaves_no_fetched_pr_ref_behind(
    queue: tuple[Path, Path],
) -> None:
    """The temp ref a fetched PR needs must not outlive the run.

    Measured 2026-09-17 (`cyc20260917-142057`): `_fetch_head` left one ref per
    planned PR behind, so `refs/emrg-plan-suite/` had reached 88 refs pinning 283
    commits unreachable from master - unreachable, so `git gc` could never prune
    them, and every re-pushed PR head added another. A ref nobody reads is state,
    and this run's verdict is the only thing it was ever for.
    """
    repo, origin = queue
    _branch_with(repo, "one", {"a.md": "a\n"})
    _branch_with(repo, "two", {"b.md": "b\n"})
    _publish(repo, origin, 1, "one")
    _publish(repo, origin, 2, "two")

    assert _plan_refs(repo) == [], "the fixture started with refs the run did not make"

    proc = _run_tool(repo, "1", "2")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _plan_refs(repo) == []
    # …and the cleanup did not cost the run its answer.
    assert re.search(r"final tree [0-9a-f]{12} \([0-9a-f]{40}\)", proc.stdout)


def test_the_ref_is_released_by_the_fetch_that_made_it_not_by_the_run(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """The release is scoped to the read, which no end-of-run cleanup can promise.

    The three tests around this one say "no ref outlives the *run*"; this one says the
    stronger thing the code does now, and it is the one that tells them apart: a
    cleanup in `main`'s `finally` satisfies all three and fails here, because the run
    this test observes has no `main` - `_fetch_head` is called on its own, the way
    `build_plan_steps` callers and the sibling gates call it. Measured 2026-09-21
    (`cyc20260921-172459`): the gate parked in `_fetch_head` and released a run later,
    which `tests/test_pr_head_refs_are_released.py` reads as a parking site that never
    releases - not a false positive of that guard's rule but the rule itself, since
    `merge_tree.drop_ref`'s docstring argues for exactly this scoping ("an early
    `return`, a raise or a killed process cannot skip it").
    """
    repo, origin = queue
    _branch_with(repo, "one", {"a.md": "a\n"})
    head = _publish(repo, origin, 1, "one")
    monkeypatch.chdir(repo)

    assert mod._fetch_head(1) == head
    assert _plan_refs(repo) == [], "the fetch left its own ref resident"


def test_a_head_the_clone_already_holds_is_read_without_a_fetch(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """A gate must be measurable on a host whose git transport is down.

    Measured 2026-11-12 (`cyc20261112-115744`): `check-merge-plan-suite.py 2853`
    answered rc 2, "could not measure", because `_fetch_head` fetches
    `refs/pull/<N>/head` over a transport this host cannot reach — while the very
    commit that PR heads at was resident in the clone, as the local branch the cycle
    had pushed. Every merge gate in this family fetches, so on that host none of them
    could judge anything.

    The cheap path is the same measurement: the sha comes from the API (so it is the
    PR's head by definition and the forced refspec's stale-ref protection is not
    weakened), and the object store is asked whether this clone already has it. This
    test stubs the API's answer and asserts no `git fetch` is attempted — which is the
    discriminator, because the fetch here would *succeed* against the local origin and
    return the same commit.
    """
    repo, origin = queue
    _branch_with(repo, "one", {"a.md": "a\n"})
    head = _publish(repo, origin, 1, "one")
    monkeypatch.chdir(repo)

    real_run = mod._run
    calls: list[list[str]] = []

    class _Done:
        def __init__(self, argv: list[str], **kw) -> None:
            self.returncode = 0
            self.stdout = head + "\n"
            self.stderr = ""

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if argv and argv[0] == "gh":
            return _Done(argv, **kw)
        return real_run(argv, **kw)

    monkeypatch.setattr(mod, "_run", fake_run)

    assert mod._fetch_head(1) == head
    assert not [c for c in calls if c[:2] == ["git", "fetch"]], (
        "a head the clone already holds was fetched over the network anyway"
    )
    assert [c for c in calls if c and c[0] == "gh"], "the API was never asked for the head"
    assert _plan_refs(repo) == [], "the network-free path parked a ref it never released"


def test_the_run_does_not_hand_the_suite_the_callers_dirty_tree_override(
    queue: tuple[Path, Path],
) -> None:
    """The run's verdict must not depend on the caller's working tree.

    `EMRG_TASK_DIRTY_OVERRIDE` is the evolution cycle's own escape hatch: a cycle
    whose tree is dirty exports it to keep working, and `scheduler.py` reads it from
    the environment. The suite observes it through the *real* agent, not through
    the worktree, so four `tests/test_scheduler.py` dirty-tree tests assert the
    unoverridden verdict and fail when the variable is present. Measured 2026-09-17
    (`cyc20260917-142057`): a plan run from a dirty caller tree with the override
    exported reported `suite FAILED` for a tree that is green, while the same run
    with the override unset reported it green.

    The fixture's own test is the instrument: it fails if the variable reaches it,
    so this asserts the behaviour rather than the shape of an environment dict.
    """
    repo, origin = queue
    _branch_with(
        repo,
        "reports-env",
        {
            "tests/test_zz_env_seen_by_the_suite.py": (
                "import os\n"
                "\n"
                "OVERRIDE = 'EMRG_TASK_DIRTY_OVERRIDE'\n"
                "\n"
                "\n"
                "def test_the_suite_was_not_handed_the_override():\n"
                "    seen = os.environ.get(OVERRIDE)\n"
                "    assert seen is None, OVERRIDE + ' reached the suite: ' + repr(seen)\n"
            )
        },
    )
    _publish(repo, origin, 1, "reports-env")

    proc = _run_tool(repo, "1", env={"EMRG_TASK_DIRTY_OVERRIDE": "emrg-task"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "suite OK" in proc.stdout


def test_a_plan_that_conflicts_leaves_no_fetched_pr_ref_behind_either(
    queue: tuple[Path, Path],
) -> None:
    """The release covers the paths that never reach a suite.

    A plan that conflicts (rc 3) fetched its heads exactly as a successful run did,
    so a release wired into the success path - or into `_suite_verdict`'s `finally` -
    leaks on precisely the runs a reader is most likely to repeat while resolving the
    conflict. That is what this test holds: it was written when the gate released its
    refs from `main`'s `finally` (2026-09-21 moved the release into the fetch itself),
    so it is the assertion that survived the change of shape.
    """
    repo, origin = queue
    _branch_with(repo, "left", {"README.md": "left\n"})
    _branch_with(repo, "right", {"README.md": "right\n"})
    _publish(repo, origin, 1, "left")
    _publish(repo, origin, 2, "right")

    proc = _run_tool(repo, "1", "2")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert _plan_refs(repo) == []
    # The conflict is still reported by name, so the cleanup ran after the verdict
    # was reached rather than instead of reaching it.
    assert "step 2 (#2)" in proc.stderr


def test_a_fetch_that_fails_partway_still_leaves_no_ref_behind(
    queue: tuple[Path, Path],
) -> None:
    """The refs already parked before the failing fetch are the ones a leak keeps.

    A run that fetches PR 1 and then dies on PR 2 exits 2 without ever reaching a
    suite, a plan or a conflict - so a release wired to any of those paths misses
    exactly the run that created a ref and asked for nothing else. Measured
    2026-09-17 by @how2how2how2-arch on an earlier revision of that release, where
    the fetch sat in a `try` whose `except` returned before the cleanup's `finally`:
    `check-merge-plan-suite.py 1323 999999` reported rc 2 and left
    `refs/emrg-plan-suite/pr1323` behind. The shape changed on 2026-09-21 (the release
    now sits in `_fetch_head`, so PR 1's ref is gone before PR 2 is even asked for);
    what the run must never do is leave it behind.
    """
    repo, origin = queue
    _branch_with(repo, "one", {"a.md": "a\n"})
    _publish(repo, origin, 1, "one")

    assert _plan_refs(repo) == [], "the fixture started with refs the run did not make"

    # #999999 does not exist, so the fetch raises after #1's ref is already there.
    proc = _run_tool(repo, "1", "999999")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "could not measure" in proc.stderr
    assert _plan_refs(repo) == [], "the ref fetched before the failure outlived the run"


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

REAL_CONFLICT_STDOUT = "\n".join(
    [
        "a99bc22e7c9f58ab0d501ebf64d1e9e0b440f21c",
        "100644 df967b96a579e45a18b8251732d16804b2e56a55 1\tREADME.md",
        "100644 45cf141ba67d59203f02a54f03162f3fcef57830 2\tREADME.md",
        "100644 c376d892e8b105bd712d06ec5162b5f31ce949c3 3\tREADME.md",
        "",
        "Auto-merging README.md",
        "CONFLICT (content): Merge conflict in README.md",
    ]
)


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


def test_a_real_conflict_shape_still_parses_into_paths(mod, monkeypatch) -> None:
    """The fix must not stop reading actual conflicts (pinned in both directions)."""
    _fake_run(monkeypatch, mod, REAL_CONFLICT_STDOUT, "", 1)
    tree, paths = mod._merge_tree("a" * 40, "b" * 40)
    assert tree is None
    assert set(paths) == {"README.md"}


def test_a_clean_merge_without_a_tree_is_a_measurement_error_not_a_crash(
    mod, monkeypatch
) -> None:
    """An empty stdout with rc 0 used to raise IndexError, i.e. it exited 1.

    Exit 1 is this tool's "the plan's tree FAILED the suite" - the finding - so an
    unmeasured merge reported as a verdict is exactly the confusion this family of
    tools exists to remove.
    """
    _fake_run(monkeypatch, mod, "", "", 0)
    with pytest.raises(mod.MeasurementError):
        mod._merge_tree("a" * 40, "b" * 40)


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
_TAB_NAME_STDOUT = "\n".join(
    [
        "a99bc22e7c9f58ab0d501ebf64d1e9e0b440f21c",
        '100644 df967b96a579e45a18b8251732d16804b2e56a55 1\t"f\\ttab.txt"',
        '100644 45cf141ba67d59203f02a54f03162f3fcef57830 2\t"f\\ttab.txt"',
        '100644 c376d892e8b105bd712d06ec5162b5f31ce949c3 3\t"f\\ttab.txt"',
        "",
        "Auto-merging f\ttab.txt",
        "CONFLICT (content): Merge conflict in f\ttab.txt",
    ]
)

# The same conflict for a non-ASCII name, as the default `core.quotePath=true`
# spells it: the UTF-8 bytes escaped to octal.
_QUOTED_NAME_STDOUT = "\n".join(
    [
        "a99bc22e7c9f58ab0d501ebf64d1e9e0b440f21c",
        '100644 df967b96a579e45a18b8251732d16804b2e56a55 1\t"\\344\\270\\255\\346\\226\\207.txt"',
        '100644 45cf141ba67d59203f02a54f03162f3fcef57830 2\t"\\344\\270\\255\\346\\226\\207.txt"',
        '100644 c376d892e8b105bd712d06ec5162b5f31ce949c3 3\t"\\344\\270\\255\\346\\226\\207.txt"',
        "",
        "Auto-merging 中文.txt",
        "CONFLICT (content): Merge conflict in 中文.txt",
    ]
)


class TestTheConflictedPathsAreTheRealFiles:
    """Every name in "conflicts on ..." must be a file that really collides."""

    def test_the_prose_after_the_block_is_not_a_path(self, mod, monkeypatch) -> None:
        """`tab.txt` came out of "Auto-merging f<TAB>tab.txt" - it is not a file.

        The name containing the tab is the conflicted one; the prose that reports it
        is tab-separated for the same reason, so a reader that treats the tab as the
        path separator invents a second, non-existent path.
        """
        _fake_run(monkeypatch, mod, _TAB_NAME_STDOUT, "", 1)
        _, paths = mod._merge_tree("a" * 40, "b" * 40)
        assert set(paths) == {"f\ttab.txt"}
        assert "tab.txt" not in paths

    def test_a_quoted_name_is_decoded_to_the_file_it_names(
        self, mod, monkeypatch
    ) -> None:
        """`"\\344\\270\\255...txt"` is `中文.txt`: the caller cannot open the escapes."""
        _fake_run(monkeypatch, mod, _QUOTED_NAME_STDOUT, "", 1)
        _, paths = mod._merge_tree("a" * 40, "b" * 40)
        assert set(paths) == {"中文.txt"}
        assert not any(path.startswith('"') for path in paths)

    def test_an_ordinary_conflict_still_parses(self, mod, monkeypatch) -> None:
        """The rule must not stop reading the common shape (pinned both ways)."""
        _fake_run(monkeypatch, mod, REAL_CONFLICT_STDOUT, "", 1)
        _, paths = mod._merge_tree("a" * 40, "b" * 40)
        assert set(paths) == {"README.md"}

    def test_a_clashing_path_is_named_once_per_stage_line(
        self, mod, monkeypatch
    ) -> None:
        """A rename conflict names all three sides - the block is read as written."""
        out = "\n".join(
            [
                "a99bc22e7c9f58ab0d501ebf64d1e9e0b440f21c",
                "100644 df967b96a579e45a18b8251732d16804b2e56a55 1\tf.txt",
                "100644 df967b96a579e45a18b8251732d16804b2e56a55 2\trenamed-ours.txt",
                "100644 df967b96a579e45a18b8251732d16804b2e56a55 3\trenamed-theirs.txt",
                "",
                "CONFLICT (rename/rename): f.txt renamed to renamed-ours.txt in ours "
                "and to renamed-theirs.txt in theirs.",
            ]
        )
        _fake_run(monkeypatch, mod, out, "", 1)
        _, paths = mod._merge_tree("a" * 40, "b" * 40)
        assert set(paths) == {"f.txt", "renamed-ours.txt", "renamed-theirs.txt"}

    def test_a_conflict_that_names_no_path_is_not_a_named_conflict(
        self, mod, monkeypatch
    ) -> None:
        """A tree and no paths: "conflicts on " names nothing.

        The report would read `step 1 (#12) conflicts on ` - a refusal that tells the
        caller to resolve a conflict it cannot locate. Unanswered, like every other
        refusal this family emits when the evidence is missing.
        """
        out = "a99bc22e7c9f58ab0d501ebf64d1e9e0b440f21c\n\nsome prose\n"
        _fake_run(monkeypatch, mod, out, "", 1)
        with pytest.raises(mod.MeasurementError):
            mod._merge_tree("a" * 40, "b" * 40)

    def test_a_non_ascii_name_comes_back_as_the_file_on_disk(
        self, tmp_path, mod, monkeypatch
    ) -> None:
        """Measure the decode against a real report, not only a fixture.

        A fixture is free to be a shape git never writes. Here git is asked for a
        conflict on `中文.txt` and the path the tool returns is checked against the
        file on disk. This arm runs on every platform: a non-ASCII filename is legal
        everywhere (`test_the_shapes_git_really_prints` covers the tab-named file,
        which Windows cannot create — see its reason).
        """
        repo = tmp_path / "cjk-conflict"
        cjk_name = "中文.txt"
        _two_branch_conflict_on(repo, cjk_name)
        monkeypatch.chdir(repo)

        raw = subprocess.run(
            ["git", "merge-tree", "--write-tree", "ours", "theirs"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert raw.returncode == 1, raw.stdout + raw.stderr
        escaped = "".join(f"\\{byte:03o}" for byte in cjk_name.encode("utf-8"))
        # The stage block names the path; whether git spells its bytes escaped
        # (`core.quotePath=true`, the default) or raw is git's choice of spelling, and
        # the tool must return the real name either way.
        assert f'"{escaped}"' in raw.stdout or cjk_name in raw.stdout, raw.stdout

        tree, paths = mod._merge_tree("ours", "theirs")
        assert tree is None
        assert set(paths) == {cjk_name}
        assert (repo / cjk_name).exists()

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


def test_a_failing_merge_tree_makes_the_run_unanswerable_not_conflicted(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """The caller reads exit codes: 2 is "could not measure", 3 is "no final tree"."""
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    real_run = mod._run

    def failing_merge_tree(argv, cwd=None, env=None):
        if "merge-tree" in argv:
            return subprocess.CompletedProcess(
                argv, 1, "", "merge-tree: deadbeef - not something we can merge\n"
            )
        return real_run(argv, cwd=cwd, env=env)

    monkeypatch.setattr(mod, "_run", failing_merge_tree)
    # 3 would tell the caller to resolve a conflict / reorder the plan. Nothing was
    # conflicted; the question could not be answered.
    assert mod.main(["1", "--base", "master"]) == 2


def test_a_suite_that_cannot_run_is_not_reported_healthy(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """`I could not check` must never surface as `healthy`."""
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(mod, "SUITE", ["-m", "pytest", "--definitely-not-an-option"])
    assert mod.main(["1", "--base", "master"]) == 2

    # The same plan with a runnable suite is healthy, so the arm above fails for
    # the reason claimed (the suite could not run) and not for a broken fixture.
    monkeypatch.setattr(mod, "SUITE", ["-m", "pytest", "tests/", "-q", "--no-header"])
    assert mod.main(["1", "--base", "master"]) == 0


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


def test_a_pytest_missing_from_the_interpreter_names_both_causes(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """A bare host `python3` and an unsynced `.venv` fail identically.

    Measured in `check-doc-count.py` (cyc20260913-122923): a fresh worktree's `.venv`
    is empty, so the documented invocation fails with this same text. Advising only
    "use the agent interpreter" there sends the reader in a circle, so the message
    has to carry the second cause as well.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    # The exact text an interpreter without pytest prints, from a real subprocess.
    monkeypatch.setattr(
        mod,
        "SUITE",
        ["-c", "import sys; sys.stderr.write('No module named pytest\\n'); sys.exit(1)"],
    )
    assert mod.main(["1", "--base", "master"]) == 2
    err = capsys.readouterr().err
    assert "pytest is not installed" in err
    assert "uv run --no-sync" in err  # cause 1: the wrong interpreter
    assert "uv sync" in err  # cause 2: a worktree whose `.venv` is empty


def test_the_interpreter_is_probed_rather_than_read_off_its_name() -> None:
    """A path says nothing about what an interpreter can import.

    Both answers are measured: the interpreter running this suite has pytest, and a
    name that does not exist answers `False` - which is the shape the documented
    invocation meets on a machine whose `python3` is a host shim.
    """
    mod = _load_module()
    assert mod._can_import_pytest(sys.executable) is True
    missing = Path(sys.executable).with_name("emrg-no-such-interpreter")
    assert mod._can_import_pytest(str(missing)) is False


def test_a_caller_without_pytest_is_answered_from_the_checkouts_environment(
    tmp_path: Path, monkeypatch
) -> None:
    """The fallback measured 2026-09-28: the environment the gate needs is next door.

    Both `.venv` spellings are created, so what this arm says is which candidate the
    *probe* chose and not which spelling this machine happens to have - Windows first,
    and the same answer on POSIX, because a candidate that is not there is skipped by
    `is_file()` rather than by a platform branch.
    """
    mod = _load_module()
    windows = tmp_path / ".venv" / "Scripts" / "python.exe"
    posix = tmp_path / ".venv" / "bin" / "python"
    for candidate in (windows, posix):
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("", encoding="utf-8")

    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: python == str(windows))
    assert mod._suite_interpreter(own="bare-python3", repo_root=tmp_path) == str(windows)

    # The probe decides, not the file list: with only the POSIX spelling usable - an
    # unsynced `Scripts/` directory on this side - the answer moves with it.
    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: python == str(posix))
    assert mod._suite_interpreter(own="bare-python3", repo_root=tmp_path) == str(posix)


def test_a_caller_that_can_run_the_suite_is_left_alone(
    tmp_path: Path, monkeypatch
) -> None:
    """No candidate is probed when the invocation itself can import pytest."""
    mod = _load_module()
    asked: list[str] = []

    def has_pytest(python: str) -> bool:
        asked.append(python)
        return True

    monkeypatch.setattr(mod, "_can_import_pytest", has_pytest)
    assert (
        mod._suite_interpreter(own="the-callers-own", repo_root=tmp_path)
        == "the-callers-own"
    )
    assert asked == ["the-callers-own"]


def test_neither_interpreter_working_is_still_a_refusal(
    tmp_path: Path, monkeypatch
) -> None:
    """Nothing to run the suite with is exit 2, and the text names what was tried."""
    mod = _load_module()
    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: False)
    assert mod._suite_interpreter(own="bare-python3", repo_root=tmp_path) == "bare-python3"

    message = mod._no_suite_verdict("No module named pytest\n")
    assert sys.executable in message
    for relative in mod._VENV_INTERPRETERS:
        assert str(mod._checkout_root() / relative) in message
    assert f"uv run --no-sync python scripts/{SCRIPT.name}" in message


def test_a_tree_without_an_environment_is_reported_unmeasurable(
    tmp_path: Path, monkeypatch
) -> None:
    """The fallback arm's premise is the tree's, so it is asked, not asserted.

    A tree with no `.venv` cannot answer "does the fallback find an interpreter" - the
    gate's own suite run is a fresh worktree and that is one (measured 2026-09-28 on
    #1688's landing tree, where the arm failed as a row the base does not fail). The
    reason travels back so the arm can report it; the assertions that remain in the arm
    are about the gate's behaviour, which no tree's layout can make untrue.

    The interpreter probe is **pinned** for the same reason, because leaving it real
    makes the arm ask about `sys._base_executable` - the host's interpreter - rather
    than about the tree: where that one already imports pytest the helper answers
    "the interpreter the shim would enter ... can import pytest" and returns before it
    ever asks the search, so the arm's assertion about the tree's candidates fails on a
    host whose layout differs from CI's (measured on this file's own landing tree,
    reported by the veto of `cyc20260928-183205`). The sibling arm below pins the same
    probe in the opposite direction, and neither pin reaches the gate: it probes the
    interpreter it hands its own child, in its own process.
    """
    mod = _load_module()
    bare = getattr(sys, "_base_executable", "") or sys.executable
    empty = tmp_path / "no-environment"
    empty.mkdir()

    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: False)

    reason = _fallback_unmeasurable(mod, empty, bare)

    assert reason is not None
    assert "no environment the gate's fallback could use" in reason
    for relative in mod._VENV_INTERPRETERS:
        assert (empty / relative).as_posix() in reason  # the candidates it looked at


def test_an_environment_in_the_tree_makes_the_fallback_measurable(
    tmp_path: Path, monkeypatch
) -> None:
    """…and the same layout with a pytest-capable interpreter is measurable.

    The search itself is the gate's (`_suite_interpreter`), so this pins the helper
    against the same rule the gate runs: the candidate is found under the tree being
    measured, and the probe decides it rather than the file's name.
    """
    mod = _load_module()
    env_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    env_python.parent.mkdir(parents=True)
    env_python.write_text("", encoding="utf-8")
    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: Path(python) == env_python)

    bare = getattr(sys, "_base_executable", "") or sys.executable
    assert _fallback_unmeasurable(mod, tmp_path, bare) is None

    # The two other reasons the arm cannot measure, each said instead of asserted:
    # nothing to enter through, and an interpreter that already has pytest.
    assert "no base interpreter" in _fallback_unmeasurable(mod, tmp_path, "")
    monkeypatch.setattr(mod, "_can_import_pytest", lambda python: True)
    assert "can import pytest" in _fallback_unmeasurable(mod, tmp_path, bare)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "the shim that reaches an interpreter without pytest is a POSIX shell script - "
        "and on Windows this host's `uv run --no-sync python3` is the bare one already "
        "(measured 2026-09-28); the search is covered by the unit arms above"
    ),
)
def test_a_caller_without_pytest_still_gets_a_verdict(
    queue: tuple[Path, Path], tmp_path: Path
) -> None:
    """The live arm: a pytest-less invocation of the gate measures instead of refusing.

    Pytest-less has to mean a *different binary*, not the entering interpreter started
    with flags: the gate re-probes `sys.executable` by starting it, so a shim that
    re-execs the interpreter it was entered through hands the gate a pytest-capable path
    however that shim was started - measured 2026-09-28, where a `-S -E` shim of this
    very test's interpreter left the gate resolving to itself, printing no `suite
    interpreter:` line and passing `suite OK`: the arm then failed on the note, not on
    the reading. `sys._base_executable` is what a bare host `python3` amounts to here -
    the interpreter this checkout's `.venv` was built from, carrying no agent packages
    (measured 2026-09-28: rc 1, `No module named pytest`). Entered through it, the gate
    must find this checkout's own `.venv` - and say so, because which interpreter judged
    a tree is part of the reading.

    Where the tree carries no such environment the arm reports *that* and skips, because
    the gate runs its suites in freshly added worktrees and a fresh worktree has none: the
    fallback would have nothing to find. Whether it has something to find is asked of the
    gate's own search (`_fallback_unmeasurable`), not asserted from this file's location -
    a premise the harness does not provide is unmeasurable, and it belongs to neither the
    pass nor the fail side of the verdict.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    mod = _load_module()

    # Deliberately not `Path(bare).resolve() != Path(sys.executable).resolve()`: on Linux
    # `.venv/bin/python` *is* the managed interpreter, reached through a symlink, so the
    # two resolve to one file while naming different environments - and it is the path
    # that carries the environment (the `.venv` beside it is what puts pytest on the
    # search path). Measured 2026-09-28 in CI: that comparison failed here and proved
    # nothing about the search, which is the probe's job, not a path comparison's.
    #
    # The agent environment reaches this interpreter through the `.venv` beside its
    # path or not at all: whatever `PYTHONPATH` the harness was launched with is an
    # artifact of the harness, and a host `python3` is not launched with it. Stripped
    # for both runs so the premise is a property of the interpreter, not of how this
    # suite happens to be started - the probe below is what decides it either way.
    bare = getattr(sys, "_base_executable", "")
    reason = _fallback_unmeasurable(mod, REPO_ROOT, bare)
    if reason:
        # Unmeasurable *here* is not a verdict about the code: the gate's own suite run
        # is a fresh worktree, which carries no `.venv`, so this arm is measured where
        # an environment exists - CI's `uv sync` - and reports the reason everywhere
        # else instead of failing a tree that cannot answer (measured 2026-09-28 on this
        # file's own landing tree; see `_fallback_unmeasurable`).
        pytest.skip(reason)

    bare_env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}

    shim = tmp_path / "python3-without-pytest"
    shim.write_text(f'#!/bin/sh\nexec "{bare}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)

    proc = subprocess.run(
        [str(shim), str(SCRIPT), "1", "--base", "master"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=bare_env,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, out
    assert "suite OK" in (proc.stdout or ""), out
    assert "No module named pytest" not in out
    assert "suite interpreter: " in out


@pytest.mark.parametrize(
    "report,quoted",
    [
        # A failing test: short-summary line plus the count summary. The node id is
        # what the caller needs, so that is what is quoted.
        (
            "FAILED tests/test_fine.py::test_fine - assert True is False\n1 failed in 0.01s\n",
            "tests/test_fine.py::test_fine",
        ),
        # An error in a fixture teardown, measured: no line starts with FAILED or
        # ERROR but the summary names it, so the summary form is matched anywhere in
        # the line. Anchoring it to the first word would have called this a missing
        # report - and a missing report is now exit 2, i.e. a real failure silently
        # downgraded to "could not measure".
        ("3 passed, 1 error in 0.01s\n", "1 error in 0.01s"),
    ],
)
def test_a_failure_the_report_names_is_still_the_finding(
    queue: tuple[Path, Path], mod, monkeypatch, capsys, report: str, quoted: str
) -> None:
    """The guard must not swallow the failures it exists to deliver.

    Both shapes a red run can arrive in, and in both the tool quotes the report
    rather than replacing it with a placeholder: the caller has to be able to read
    which test failed off this tool's own output.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    src = "import sys; sys.stdout.write(%r); sys.exit(1)" % report
    monkeypatch.setattr(mod, "SUITE", ["-c", src])
    assert mod.main(["1", "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "suite FAILED" in out
    assert quoted in out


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


def test_every_step_publishes_a_tree_sha_a_later_reader_can_verify(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """A step's tree identity is printed complete, because a prefix cannot be checked.

    The `--steps` line is the only reading a cycle gets of an intermediate tree, and
    that tree is what its verdict is about. Abbreviated to 12 characters the reading
    cannot be reused: `git rev-parse <40-hex>` echoes any 40-hex string it is handed -
    a control of `deadbeef` came back unchanged, rc 0 - so the way to ask git whether a
    published sha names an object is `git cat-file -t`, which needs all 40 characters.
    Measured (cyc20260918-000146): a cycle holding step 2's `4e0d146538fc` from an
    earlier run could not verify it, and re-ran the whole plan (~116s) to recover the
    sha it had already been shown. The fold's date is pinned for exactly this reason -
    so a step tree sha is comparable between runs, "which is the point of printing one".
    """
    repo, origin = queue
    _branch_with(repo, "one", {"notes.md": "one\n"})
    _branch_with(repo, "two", {"other.md": "two\n"})
    _publish(repo, origin, 1, "one")
    _publish(repo, origin, 2, "two")

    proc = _run_tool(repo, "1", "2", "--steps")
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # The parenthesis is the assertion: a 12-character prefix alone fails to match.
    printed = re.findall(
        r"step (\d+) \(#(\d+)\) tree ([0-9a-f]{12}) \(([0-9a-f]{40})\)", proc.stdout
    )
    assert [step for step, _, _, _ in printed] == ["1", "2"], proc.stdout

    monkeypatch.chdir(repo)
    base = _git(repo, "rev-parse", "master")
    heads = [(n, mod._fetch_head(n)) for n in (1, 2)]
    steps = mod.build_plan_steps(base, heads)
    for (_, _, short, full), (_, _, commit) in zip(printed, steps):
        assert full.startswith(short)
        # The published identity is the step's own tree ...
        assert _git(repo, "rev-parse", f"{commit}^{{tree}}").strip() == full
        # ... and a tree git will name, which the prefix alone could not establish.
        assert _git(repo, "cat-file", "-t", full).strip() == "tree"


def test_steps_still_refuses_to_call_a_conflict_unhealthy(
    queue: tuple[Path, Path],
) -> None:
    """A conflicting step is exit 3 under `--steps` too, not "a red step"."""
    repo, origin = queue
    _branch_with(repo, "left", {"README.md": "left\n"})
    _branch_with(repo, "right", {"README.md": "right\n"})
    _publish(repo, origin, 1, "left")
    _publish(repo, origin, 2, "right")

    proc = _run_tool(repo, "1", "2", "--steps")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "no final tree" in proc.stderr


def test_the_step_commit_is_the_tree_the_steps_would_leave(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """The step commits are merge commits of the accumulated tree, in order.

    Asserted against real git rather than against the shape of a return value:
    the point of `--steps` is *which tree* is judged, so a change that returned the
    right number of commits describing the wrong trees would be the defect this
    family keeps finding (a verdict about a tree the caller was not looking at).
    """
    repo, origin = queue
    _branch_with(repo, "one", {"notes.md": "one\n"})
    _branch_with(repo, "two", {"other.md": "two\n"})
    _publish(repo, origin, 1, "one")
    _publish(repo, origin, 2, "two")

    monkeypatch.chdir(repo)
    base = _git(repo, "rev-parse", "master")
    # Heads are fetched by the tool itself; go through it rather than guessing refs.
    heads = [(n, mod._fetch_head(n)) for n in (1, 2)]
    steps = mod.build_plan_steps(base, heads)
    assert [step for step, _, _ in steps] == [1, 2]
    assert [number for _, number, _ in steps] == [1, 2]

    # Step 1's commit holds the first PR's file and the second's does too, and
    # step 2's commit is the plan tip the other path computes.
    assert _git(repo, "cat-file", "-p", f"{steps[0][2]}:notes.md").strip() == "one"
    assert _git(repo, "cat-file", "-p", f"{steps[1][2]}:other.md").strip() == "two"
    assert _git(repo, "merge-base", "--is-ancestor", steps[0][2], steps[1][2]) == ""
    assert mod.build_plan_tip(base, heads) == steps[-1][2]


def test_the_same_plan_folds_to_the_same_commits_even_when_a_second_passes(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """A fold must be a function of its inputs, not of the clock.

    Measured defect (cyc20260913-194108, Windows CI run 34754517824 on this PR):
    the synthetic commits carried the wall clock, and a commit's sha contains its
    committer date, so two folds of *one* plan produced different shas whenever
    they straddled a second boundary. The test above asserts
    `build_plan_tip(...) == steps[-1][2]` - two independent folds - so it failed on
    a slow runner with nothing wrong with either tree, and it is the same reason a
    reader could not compare a `--steps` tree sha between two runs.

    Pinned in both directions: the date the fold carries is the constant (so a
    removed pin is caught even on a fast machine), and a fold deliberately delayed
    past a second boundary is the *same commit* (so the property, not just the
    mechanism, is asserted).
    """
    repo, origin = queue
    _branch_with(repo, "one", {"notes.md": "one\n"})
    _publish(repo, origin, 1, "one")

    monkeypatch.chdir(repo)
    base = _git(repo, "rev-parse", "master")
    heads = [(1, mod._fetch_head(1))]

    first = mod.build_plan_tip(base, heads)
    # %at/%ct are epoch seconds: 946684800 is the constant's 2000-01-01T00:00:00Z,
    # asserted this way so the test does not depend on how git spells a date.
    assert _git(repo, "log", "-1", "--format=%at %ct", first) == "946684800 946684800"

    time.sleep(1.1)  # the boundary the unpinned fold used to trip over
    assert mod.build_plan_tip(base, heads) == first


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


def test_a_local_branch_shadowing_the_base_name_does_not_replace_it(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")

    # A stray local branch spelled like the remote-tracking ref, at another commit.
    _write(repo, "stray.txt", "stray\n")
    stray = _commit(repo, "stray")
    _git(repo, "branch", "origin/master", stray)
    remote_tip = _git(repo, "rev-parse", "refs/remotes/origin/master")
    # Precondition: a bare-name resolution really does reach the shadow, so the run
    # below is a measurement of precedence rather than of nothing.
    assert _git(repo, "rev-parse", "origin/master") == stray != remote_tip

    monkeypatch.chdir(repo)
    assert mod.main(["1", "--base", "origin/master"]) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines()[0].startswith(
        f"base {remote_tip[:8]} (refs/remotes/origin/master)"
    )
    # The shadow is a local misconfiguration, not a reason to refuse: it is named so
    # the reader can delete it, and it cannot change the answer either way.
    assert "warning: origin/master is ambiguous" in captured.err


def test_a_base_that_cannot_be_fetched_is_a_measurement_error(
    queue: tuple[Path, Path], tmp_path: Path, mod, monkeypatch, capsys
) -> None:
    """A base the tool could not verify is exit 2, never a base it kept anyway.

    Two arms, because they fail at different places and only the second one is
    about the refresh: a name with no ref at all (`origin/nope`), and - the
    dangerous one - an *existing* remote-tracking ref whose remote cannot be
    reached. A tool that swallowed the fetch failure would answer about the ref it
    could not verify, which is the defect the refresh exists to remove. The head
    fetch is stubbed in that arm so the base's fetch is the only thing left that can
    fail: otherwise the run exits 2 on the head instead, and a swallowed base
    failure would pass this test by accident (it did, until the stub was added).
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    head = _git(origin, "rev-parse", "refs/pull/1/head")
    monkeypatch.chdir(repo)

    assert mod.main(["1", "--base", "origin/nope"]) == 2
    captured = capsys.readouterr()
    assert "base " not in captured.out
    assert "could not measure" in captured.err

    # Precondition of the second arm: the ref to be read is there, so what fails is
    # the fetch and not the lookup - without this the arm below could pass for the
    # first arm's reason.
    assert _git(repo, "rev-parse", "--verify", "refs/remotes/origin/master")
    monkeypatch.setattr(mod, "_fetch_head", lambda number: head)
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    assert mod.main(["1", "--base", "origin/master"]) == 2
    captured = capsys.readouterr()
    assert "base " not in captured.out
    assert "could not measure" in captured.err


def test_a_sha_base_is_taken_literally_and_never_fetched(
    queue: tuple[Path, Path], tmp_path: Path, mod, monkeypatch, capsys
) -> None:
    """Only a remote-tracking name is refreshed; a SHA is immutable by construction.

    Discriminating in both directions: the same unreachable remote that makes the
    `origin/master` arm exit 2 leaves the SHA arm at exit 0, so the arm above is
    measuring the fetch rather than an unrelated failure.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    sha = _git(repo, "rev-parse", "master")
    # the PR ref lives on the remote, not in this checkout
    head = _git(origin, "rev-parse", "refs/pull/1/head")
    # The heads are stubbed so the *only* network operation left is the base's.
    monkeypatch.setattr(mod, "_fetch_head", lambda number: head)
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    monkeypatch.chdir(repo)

    assert mod.main(["1", "--base", sha]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith(f"base {sha[:8]} ({sha})")

    assert mod.main(["1", "--base", "origin/master"]) == 2
    assert "could not measure" in capsys.readouterr().err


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


def test_the_suite_env_puts_the_tree_first_and_writes_no_bytecode(
    mod, monkeypatch, tmp_path: Path
) -> None:
    """Both halves of "the tree answers": it wins the name, the run leaves no copy."""
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else/install/source")
    # This machine's own environment already exports 1 (the daemon's heredity); the
    # pin has to be the run's, not the caller's, or a machine that exports nothing
    # silently stops being covered.
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    env = mod._suite_env(tmp_path)
    entries = env["PYTHONPATH"].split(os.pathsep)
    assert entries[0] == str(tmp_path), "the tree under test must be reached first"
    assert "/somewhere/else/install/source" in entries, (
        "the caller's environment is prepended to, not discarded"
    )
    assert env["PYTHONDONTWRITEBYTECODE"] == "1", (
        "a run that writes bytecode leaves a cache the next run could read"
    )

    # Without an inherited PYTHONPATH there is nothing to append, and no empty entry
    # is left behind pointing at the process's cwd.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert mod._suite_env(tmp_path)["PYTHONPATH"] == str(tmp_path)


def test_the_purge_removes_the_trees_caches_and_not_the_harnesss(
    mod, tmp_path: Path
) -> None:
    """The purge's two directions: the tree's own caches go, a populated `.venv` stays."""
    cache = tmp_path / "emrg" / "server" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "daemon.cpython-313.pyc").write_bytes(b"stale")
    source = tmp_path / "emrg" / "server" / "daemon.py"
    source.write_text("X = 1\n", encoding="utf-8")
    stray = tmp_path / "stray.pyc"
    stray.write_bytes(b"stale")

    keeper = tmp_path / ".venv" / "lib" / "__pycache__"
    keeper.mkdir(parents=True)
    (keeper / "y.pyc").write_bytes(b"x")

    removed = mod._purge_bytecode(tmp_path)

    assert not cache.exists()
    assert not stray.exists()
    assert source.exists(), "sources are what is measured and are never touched"
    assert keeper.exists(), "the harness's own environment is not the tree under test"
    # Caches are reported, not the files inside them: the list is a count of caches.
    assert sorted(removed) == ["emrg/server/__pycache__", "stray.pyc"]
    # …and spelled the same way on every platform. The assertion above is what the
    # Windows job of #1214 answered `emrg\\server\\__pycache__` to: the *source* was
    # wrong there (it returned the native spelling) while this test was right, so the
    # arm that discriminates it is `test-windows` - locally the mutant that restores
    # `str(...)` is equivalent, and saying so is cheaper than pretending otherwise.
    # This line catches that mutant wherever the native separator is not `/`.
    assert not any("\\" in name for name in removed)


def test_a_cache_in_the_tree_cannot_answer_for_it(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """The discriminating arm: a cache in the tree is gone before the suite runs.

    `git worktree add` produces a fresh tree, so the cache is planted at the one
    moment it could exist - as the worktree is materialised. The suite is then asked
    the question the cache would otherwise answer: does this tree still carry one?
    Exit 0 is only reachable if the purge ran first, so a run that skips the purge
    reports a red tree here - which is what a stale cache does to a real suite.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    real_run = mod._run
    planted: list[Path] = []

    def run_and_plant(argv, cwd=None, env=None):
        proc = real_run(argv, cwd=cwd, env=env)
        if list(argv[:3]) == ["git", "worktree", "add"]:
            cache = Path(argv[-2]) / "emrg" / "__pycache__"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "daemon.cpython-313.pyc").write_bytes(b"stale")
            planted.append(cache)
        return proc

    monkeypatch.setattr(mod, "_run", run_and_plant)
    monkeypatch.setattr(
        mod,
        "SUITE",
        [
            "-c",
            "import pathlib, sys;"
            "sys.exit(1 if list(pathlib.Path('.').rglob('__pycache__')) else 0)",
        ],
    )

    assert mod.main(["1", "--base", "master"]) == 0, capsys.readouterr().err
    assert planted, "the cache was never planted, so this arm measures nothing"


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


def test_the_verdict_line_carries_the_ownership_a_stdout_reader_needs(
    queue: tuple[Path, Path],
) -> None:
    """The split must reach stdout, where the verdict is, not only stderr.

    Measured on a real merge gate run (cycle cyc20261019-123519): #2375's landing tree
    failed four pty rows on this host and the base tree failed the same four, and the
    only line saying so went to stderr. A caller that keeps stdout alone - a log
    capture, a pipe, this repo's own habit of reading a gate's last line - therefore
    reads `suite FAILED` and nothing else, which is the same string an owned failure
    prints. R3's next move differs between the two states (a refresh voids the standing
    votes), so a verdict that cannot be told apart is a verdict that can spend them.

    Exit code stays 1 in both: the tree does fail. What changes is that the line says
    whose failure it is.
    """
    repo, origin = queue
    _base_with_a_red_row(repo, origin)
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 4, "unrelated")

    proc = _run_tool(repo, "4")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "suite FAILED" in proc.stdout
    assert "the base tree too" in proc.stdout, (
        "a reader that keeps only stdout must be able to tell an inherited failure "
        "from the plan's own: " + proc.stdout
    )


def test_the_verdict_line_does_not_call_an_owned_failure_inherited(
    queue: tuple[Path, Path],
) -> None:
    """The other arm: a plan that really owns the row must not read as inherited.

    Without this, "say the base owns it" could be satisfied by printing the phrase
    unconditionally, which would send a caller to fix master for a failure its own PR
    introduced.
    """
    repo, origin = queue
    _branch_with(repo, "guard", {"tests/test_no_token_under_data_or_src.py": GUARD_TEST})
    _branch_with(repo, "violator", {"data/payload.txt": f"contains {TOKEN}\n"})
    _publish(repo, origin, 1, "guard")
    _publish(repo, origin, 2, "violator")

    proc = _run_tool(repo, "1", "2")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "suite FAILED" in proc.stdout
    assert "the base tree too" not in proc.stdout, (
        "this plan owns the failure, so the verdict must not hand it to the base: "
        + proc.stdout
    )
    assert "this plan's tree owns" in proc.stdout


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


def test_a_base_that_cannot_be_measured_is_not_a_verdict(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """Fail closed: the question could not be answered, so no owner is named.

    The plan's tree *is* red, but "whose failure is it" is the question this run has to
    answer before it can say what to do, and an unanswerable question is rc 2 in this
    family - never a verdict that names the wrong owner.
    """
    repo, origin = queue
    _base_with_a_red_row(repo, origin)
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 4, "unrelated")
    monkeypatch.chdir(repo)

    def unmeasurable(*args, **kwargs):
        raise mod.MeasurementError("the base tree could not be measured (rc=1): boom")

    monkeypatch.setattr(mod, "_still_red_on", unmeasurable)
    assert mod.main(["4", "--base", "master"]) == 2
    err = capsys.readouterr().err
    assert "could not measure the base" in err
    assert "re-push the PR that owns the failure" not in err


# --- a row that fails only sometimes is owned by no PR -----------------------------
#
# The ownership split asked each tree *once*, and one answer cannot tell a row that fails
# every run from one that fails some of them. Measured on this host (cycle
# `cyc20261114-010704`, base `011a1730`, tree `0c63251ca221`): the row
# `tests/test_session.py::TestInputHistory::test_the_file_is_capped_oldest_first` read
# PASS 3 / FAIL 5 across eight consecutive runs on one unchanged tree, failing as
# `PermissionError: [WinError 5]` on the `os.replace` of `input_history.jsonl.tmp`. The
# run that landed on "passes" laid that row at a PR's door and printed the re-push
# sentence, which voids the PR's standing votes for a failure no diff can fix.
#
# So each tree is asked `BASE_REPEATS` / `PLAN_REPEATS` times, and the split has three
# buckets instead of two: owned (fails every plan run, no base run), inherited (some base
# run failed it - the safe side wins), and flaky (neither, so no PR is named at all).
#
# Every arm below either stubs the tree materialisation and the pytest calls, or drives a
# throwaway fixture repo the `queue` fixture built. None runs this repository's suite,
# starts a daemon, or reaches the auto-upgrade chain: the arms that use a real interpreter
# run three one-line test files in a temporary git repo.


FLAKY_ROW = '''import pathlib

MARKER = pathlib.Path(__file__).with_name(".runs")


def test_a_row_that_fails_only_some_of_the_time():
    n = int(MARKER.read_text()) if MARKER.exists() else 0
    MARKER.write_text(str(n + 1))
    assert n % 2 == 1, "this row fails on alternate runs, so it is nobody's row"
'''


def test_the_base_is_asked_until_one_answer_can_speak(mod, monkeypatch, tmp_path: Path) -> None:
    """Arm 1 and arm 4: one answer is not a reading, and any failure among them counts.

    Both directions are pinned on the same stub, because a loop that returned "inherited"
    unconditionally would satisfy the interesting direction alone - and would then hand
    every red plan's rows to the base, which is the opposite defect to the one this
    replaces.
    """

    class Done:
        def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
            self.returncode, self.stdout, self.stderr = rc, out, err

    row = "tests/test_session.py::TestInputHistory::test_the_file_is_capped_oldest_first"
    (tmp_path / "base").mkdir()
    monkeypatch.setattr(mod, "_run", lambda *a, **k: Done())

    def ask(answers: list[tuple[int, str]]) -> tuple[set[str], list[int]]:
        asked: list[int] = []

        def fake_rows(worktree, rows, junit):
            asked.append(len(rows))
            return answers[len(asked) - 1]

        monkeypatch.setattr(mod, "_pytest_rows", fake_rows)
        return mod._still_red_on("deadbeef", [row], tmp_path), asked

    assert mod.BASE_REPEATS >= 3, (
        "three is the smallest number of answers that can tell a flake from a verdict"
    )

    failed = (1, f"FAILED {row} - PermissionError\n")
    passed = (0, "")

    # The measured shape: passes, then fails, then passes. The second answer wins.
    inherited, asked = ask([passed, failed, passed])
    assert len(asked) >= mod.BASE_REPEATS, (
        f"the base was asked {len(asked)} time(s) - a single answer is the defect: {asked}"
    )
    assert inherited == {row}, "a base that failed the row even once has not freed it"

    # Control: a base that passes it every time owns nothing there.
    inherited, _ = ask([passed] * mod.BASE_REPEATS)
    assert inherited == set()

    # And the other end: failing every time is the same answer, not a different one.
    inherited, _ = ask([failed] * mod.BASE_REPEATS)
    assert inherited == {row}


def test_a_row_that_does_not_fail_every_time_is_owned_by_neither_tree(
    queue: tuple[Path, Path],
) -> None:
    """Arm 2 and arm 3, end to end: the flaky row reaches the verdict and names no PR.

    The row is planted on the feature branch only, so the base tree does not contain it -
    which is how a plan's own row looks - and it fails on alternate runs. The suite run
    catches it failing, the isolated re-runs do not all fail, and the verdict must say so
    instead of printing the re-push sentence.
    """
    repo, origin = queue
    _branch_with(repo, "flaky", {"tests/test_flaky_row.py": FLAKY_ROW})
    _publish(repo, origin, 6, "flaky")

    proc = _run_tool(repo, "6")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "test_a_row_that_fails_only_some_of_the_time" in proc.stdout, (
        "the flaky row is still the finding: a row that failed in the suite run is not "
        "made green by not reproducing: " + proc.stdout
    )
    assert "do not fail on every re-run of either tree" in proc.stdout, (
        "a reader that keeps only stdout must be able to tell this state from an owned "
        "failure and from an inherited one: " + proc.stdout
    )
    # The sentence this state exists to withhold. A push voids the PR's standing votes,
    # and a row that reproduces only sometimes cannot be fixed by one.
    assert "re-push the PR that owns the failure" not in proc.stderr, proc.stderr
    assert "rows this plan's tree owns" not in proc.stderr, proc.stderr
    assert "Re-run the full suite" in proc.stderr, (
        "the state must still say what to do next: " + proc.stderr
    )


def test_a_base_that_failed_the_row_once_keeps_it_off_the_pr(
    queue: tuple[Path, Path],
) -> None:
    """Arm 4, end to end: the safe side wins when a row is both inherited and flaky.

    The base holds the alternating row, so its own suite run catches one failure and its
    re-runs see the other parity. Whatever the plan's re-runs say about the same row, the
    base failed it, so no PR is named for it and the base paragraph is the one printed.
    """
    repo, origin = queue
    _write(repo, "tests/test_flaky_in_the_base.py", FLAKY_ROW)
    _commit(repo, "a base row that fails on alternate runs")
    _git(repo, "push", "-q", "origin", "master")
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 7, "unrelated")

    proc = _run_tool(repo, "7")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "fail on the base tree" in proc.stderr, proc.stderr
    assert "re-push the PR that owns the failure" not in proc.stderr, (
        "the base failed this row, so the plan's PR is not its owner: " + proc.stderr
    )


def test_the_split_puts_every_failing_row_in_exactly_one_bucket(mod) -> None:
    """Arm 5: the shipped discriminator still discriminates.

    A deterministic red row on the plan's tree and a clean base is still *owned*, with its
    remedy intact - the fix adds a third state, it does not turn the tool into one that
    owns nothing. Pinned as a property of the split rather than of a sentence, so the
    wording may change without the rule going quiet.
    """
    inherited = {"base_row"}
    unstable = {"flaky_row"}
    failing = ["owned_row", "base_row", "flaky_row"]
    empty: frozenset[str] = frozenset()

    assert mod._owned_rows(failing, inherited, unstable) == ["owned_row"]
    assert mod._flaky_rows(failing, inherited, unstable) == ["flaky_row"]
    assert mod._owned_rows(failing, inherited, empty) == ["owned_row", "flaky_row"]

    owned_line = mod._verdict_line("2 failed", failing, inherited, unstable)
    assert "owns 1 of 3" in owned_line, owned_line

    plan_text, other_text = mod._ownership_lines("ab" * 20, failing, inherited, unstable)
    assert "rows this plan's tree owns: owned_row" in plan_text, plan_text
    assert "owned_row" not in other_text.split("did not fail in every")[0], (
        "an owned row must not reach the base paragraph: " + other_text
    )
    assert "flaky_row" in other_text and "base_row" in other_text
    # The two halves are a split, not two lists: no row in both, and the union is the
    # whole of `failing`.
    assert set(plan_text.split("owns: ")[1].split("\n")[0].split(", ")).isdisjoint(
        {"base_row", "flaky_row"}
    )


def test_the_paragraph_withholds_the_remedy_it_cannot_justify(mod) -> None:
    """Arm 3's wording half: the flaky paragraph names no PR and asks for no push."""

    plan_text, other_text = mod._ownership_lines(
        "cd" * 20, ["flaky_row"], set(), {"flaky_row"}
    )
    assert plan_text == "", (
        "a row no tree fails consistently has no owner, so no PR may be named: "
        + plan_text
    )
    assert "re-push" not in other_text, other_text
    assert "No PR in this plan owns those rows either" in other_text, other_text
    assert "flaky_row" in other_text
    # A row that was never unstable still gets the base paragraph alone: the new bucket
    # must not take over the state the old code already answered.
    _, inherited_text = mod._ownership_lines("cd" * 20, ["base_row"], {"base_row"})
    assert "did not fail in every" not in inherited_text, inherited_text


def test_the_rows_are_read_from_the_report_and_not_invented(mod) -> None:
    """The rows are the run's own, because they are what the base is asked to re-run."""
    out = (
        "FAILED tests/test_a.py::test_b - assert 1 == 2\n"
        "FAILED tests/test_c.py::test_d[a b] - assert x\n"
        "ERROR tests/test_e.py::test_f - teardown blew up\n"
        "ERROR: not found: /tmp/base/tests/test_g.py::test_h\n"
        "1 failed, 2 passed in 0.01s\n"
    )
    assert mod._failing_rows(out) == [
        "tests/test_a.py::test_b",
        "tests/test_c.py::test_d[a b]",
        "tests/test_e.py::test_f",
    ]
    # `ERROR: not found:` is a collection error, not a blamed row, and it is matched by
    # the absolute path pytest prints rather than by the id the caller passed.
    assert mod._unfound_ids(
        out, ["tests/test_g.py::test_h", "tests/test_a.py::test_b"]
    ) == {"tests/test_g.py::test_h"}
    # On Windows the argument is named with the platform's separator while the node id
    # keeps `/`. Measured while writing this: an early revision matched the POSIX
    # spelling and nothing else, which on that platform would have read every row the
    # base does not contain as "the base could not be measured" (rc 2).
    assert mod._unfound_ids(
        "ERROR: not found: C:\\Temp\\emrg-plan-suite-a\\base\\tests\\test_g.py::test_h\n",
        ["tests/test_g.py::test_h"],
    ) == {"tests/test_g.py::test_h"}
    # The argument runs to the end of its line, because a node id contains spaces. Measured
    # against a real missing row (`cyc20260918-212523`, pytest 9.1.1 prints the second
    # spelling): read up to the first whitespace, this came back `set()`, and an empty
    # answer here is "could not measure" for a row the run had just named.
    spaced = "tests/test_d.py::test_e[git commit -q -F - <<EOF]"
    for line in (
        f"ERROR: file or directory not found: {spaced}\n",
        f"ERROR: not found: /tmp/emrg-plan-suite-a/base/{spaced}\n",
    ):
        assert mod._unfound_ids(line + "no tests ran in 0.00s\n", [spaced]) == {spaced}


def test_the_two_paragraphs_split_the_rows_and_no_row_is_in_both(mod) -> None:
    """The split is the whole fix: a shared row must not reach the re-push sentence."""
    tree = "ab" * 20
    plan, base = mod._ownership_lines(tree, ["a", "b", "c"], {"b"})
    assert plan.split("owns: ")[1] == "a, c"
    assert "1 of the 3 failing row(s)" in base
    assert tree in base
    # The base paragraph lists the base's rows and only those: a row the plan's tree owns
    # must not reach the sentence that tells the reader to fix the base.
    assert base.split("purged): ")[1].split("\n")[0] == "b"

    # Everything inherited: nothing is asked of a PR at all.
    assert mod._ownership_lines(tree, ["a", "b"], {"a", "b"})[0] == ""
    # Nothing inherited: nothing is said about the base.
    assert mod._ownership_lines(tree, ["a", "b"], set())[1] == ""


def test_the_remedy_paragraph_claims_only_what_this_tool_reads(mod) -> None:
    """The paragraph's reason has to be one of this tool's measurements.

    The sentence that asks for a re-push opened by saying "the plan's steps are
    individually clean and **the per-PR signals are green**" - and this tool has no code
    path to a per-PR CI verdict: its one `gh` call is `gh pr list --json number`
    (`_open_pr_numbers`), and the module header says that verdict is exactly what is
    *invisible* here ("each side is green, and the tree that reaches master is red").
    Read on a one-PR plan (measured 2026-09-25, cycle `cyc20260925-213230`, #1618's red
    landing tree) it printed a green-signals claim about a plan whose single step was
    red. A report that states a fact it never read is the class this family keeps
    closing: the reader cannot tell an unmeasured clause from a measured one.

    The two clauses that replaced it are inputs of this function, so they are asserted
    here against the arguments rather than against a remembered sentence.
    """
    plan, _ = mod._ownership_lines("cd" * 20, ["row_a", "row_b"], set())

    # Measured: the fold applied (a conflicting step stops earlier, rc 3).
    assert "fold onto the base without a conflict" in plan, plan
    # Measured: `_still_red_on` asked the base tree for each owned row, so "the base tree
    # does not fail it" is a reading - and the owned rows are named right below.
    assert "the base tree does not fail" in plan, plan
    assert "row_a, row_b" in plan

    # The claim itself: no per-PR signal may be reported from here. This is the half that
    # kills the old sentence - a paragraph wording that asserts a verdict this tool cannot
    # obtain fails here, whatever else it says.
    lowered = plan.lower()
    for word in ("signal", "ci ", "green", "check"):
        assert word not in lowered, (
            f"the re-push paragraph reports {word!r}: {plan!r} - this tool reads the "
            "plan's tree, the base tree and PR numbers; a per-PR CI verdict has no code "
            "path here, so the paragraph cannot be quoting one"
        )


def test_this_tool_cannot_read_a_per_pr_signal() -> None:
    """The reason the pin above is not arbitrary, measured on the tool's own source.

    `test_the_remedy_paragraph_claims_only_what_this_tool_reads` forbids the paragraph
    from reporting a per-PR verdict. That is only the right rule while the tool cannot
    read one - and this is where the two are kept in step: add a mergeability or
    check-rollup read to `scripts/check-merge-plan-suite.py` and this test says so, so
    the paragraph may be widened deliberately rather than quietly.
    """
    source = SCRIPT.read_text(encoding="utf-8")
    for field in ("statusCheckRollup", "mergeStateStatus", "mergeable"):
        assert field not in source, (
            f"the tool now reads {field!r} - the re-push paragraph's rule (it may claim "
            "no per-PR signal) was written while no code path here could obtain one, so "
            "widen the paragraph and this test together"
        )
    # The one `gh` call it does make is the open-PR list, which carries no verdict.
    assert '"gh",' in source and '"--json",' in source, (
        "the gh call this test reasons about is gone - re-read the paragraph's rule"
    )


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
NEWLINE_ID_TEST = '''import pytest


@pytest.mark.parametrize("argv", ["git commit\\n-q -F"])
def test_newline_id(argv):
    assert False, "red with a newline inside the id"
'''

NEWLINE_ID_ROW = "tests/test_newline_id.py::test_newline_id[git commit\n-q -F]"

ESCAPING_OFF = (
    "[tool.pytest.ini_options]\n"
    "disable_test_id_escaping_and_forfeit_all_rights_to_community_support = true\n"
)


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


def test_a_base_row_whose_id_holds_a_newline_is_read_the_same_way(
    queue: tuple[Path, Path],
) -> None:
    """The second shape: no line-anchored parser can carry this id at all.

    With the escaping off, `pytest` prints the id across two lines, so the text report
    cannot even hold the row; junit escapes the newline as `&#10;` and the id survives
    whole. Everything else is the arm above, because the requirement is the same: the base
    owns the row, so no PR may be told to re-push.
    """
    repo, origin = queue
    _base_with(
        repo,
        origin,
        {"pyproject.toml": ESCAPING_OFF, "tests/test_newline_id.py": NEWLINE_ID_TEST},
        "a row with a newline in its id",
    )
    _branch_with(repo, "unrelated", {"notes.md": "unrelated\n"})
    _publish(repo, origin, 4, "unrelated")

    proc = _run_tool(repo, "4")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert NEWLINE_ID_ROW in proc.stderr
    assert "No PR in this plan owns those rows" in proc.stderr
    assert "re-push the PR that owns the failure" not in proc.stderr


def test_a_plan_owns_a_row_whose_id_holds_the_separator(queue: tuple[Path, Path]) -> None:
    """The other half: the row is the plan's, and it is named whole when it is.

    Truncated, the row was attributed to the plan for the wrong reason - it was one the
    base does not contain. The sentence is the same; the row that reaches it has to be the
    one that failed, or the reader cannot find the test they are told to fix.
    """
    repo, origin = queue
    _branch_with(repo, "dashed", {"tests/test_dashed_id.py": DASHED_ID_TEST})
    _publish(repo, origin, 7, "dashed")

    proc = _run_tool(repo, "7")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"rows this plan's tree owns: {DASHED_ID_ROW}" in proc.stderr
    assert "fail on the base tree" not in proc.stderr


def test_a_run_without_a_report_says_the_rows_are_unverified(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """The one path left where the text parse is the source - and it is named, not silent.

    `SUITE` replaced by something that is not pytest writes no junit report, and this is
    the fallback the tool documents for that case. A row list nobody verified is what
    issue #1386 is about, so it is reported on stderr rather than left implicit.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        mod,
        "SUITE",
        [
            "-c",
            "import sys; sys.stdout.write('FAILED tests/test_fine.py::test_fine - boom\\n"
            "1 failed in 0.01s\\n'); sys.exit(1)",
        ],
    )

    assert mod.main(["1", "--base", "master"]) == 1
    captured = capsys.readouterr()
    assert "no junit report" in captured.err
    assert "tests/test_fine.py::test_fine" in captured.out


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


def test_the_run_asks_for_the_family_that_writes_the_file_attribute(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """`-o junit_family=xunit1`, and the report outside the tree it measures.

    Both halves are load-bearing. Without the family the report has no `file` and the rows
    cannot be rebuilt at all; and a report written *inside* the worktree is a file the
    measured suite could itself see - this repository's own suite asserts things about its
    tree's contents.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    seen: list[list[str]] = []
    real_run = mod._run

    def spy(argv, cwd=None, env=None):
        seen.append(list(argv))
        return real_run(argv, cwd=cwd, env=env)

    monkeypatch.setattr(mod, "_run", spy)
    assert mod.main(["1", "--base", "master"]) == 0

    runs = [argv for argv in seen if "pytest" in argv]
    assert len(runs) == 1, runs
    suite = runs[0]
    assert "junit_family=xunit1" in suite
    report = Path(suite[suite.index("--junitxml") + 1])
    worktrees = [Path(argv[-2]) for argv in seen if list(argv[:3]) == ["git", "worktree", "add"]]
    assert worktrees, "no worktree was materialised, so this arm measures nothing"
    for worktree in worktrees:
        assert report.parent == worktree.parent
        assert worktree not in report.parents


PLAN_NAMESPACE = "refs/emrg-plan-suite/"


def test_the_tree_under_test_is_named_by_this_process_s_own_commit(
    queue: tuple[Path, Path], mod, monkeypatch
) -> None:
    """The plan's tree must not be reachable through a name another run can rewrite.

    Measured 2026-09-21 (`cyc20260921-172459`): three plans were measured concurrently in
    one repository - `for n in 1512 1515 1517; do (... &); done; wait` - and each parked
    its tip in the one fixed `refs/emrg-plan-suite/tip`, so the run for #1512 printed **its
    own** tree `6b7bfaf6a3f9` with `suite OK: 4731 passed`, a count that belongs to the
    tree carrying `tests/test_exec_prefix_wrappers.py` (4753 collected node ids), while
    the tree it named collects 4729 (4707 passed). The hash was right and the number was
    about another plan: a verdict about a tree nobody was looking at, inside the gate this
    family exists to keep that from happening.

    Two readings, because the argv shape alone would not answer the question. First, every
    worktree the run materialises is added from a **commit**, and the plan's is the tip
    this same computation produces (built here with the same pinned identity and message,
    so it is the same object). Second, the only refs the gate writes in its own namespace
    are the fetched PR heads - named per PR, so two runs fetching the same PR write the
    same name for the same object, which is why those are left alone.
    """
    repo, origin = queue
    _branch_with(repo, "fine", {"tests/test_fine.py": "def test_fine():\n    assert True\n"})
    head = _publish(repo, origin, 1, "fine")
    monkeypatch.chdir(repo)

    seen: list[list[str]] = []
    real_run = mod._run

    def spy(argv, cwd=None, env=None):
        seen.append(list(argv))
        return real_run(argv, cwd=cwd, env=env)

    monkeypatch.setattr(mod, "_run", spy)
    assert mod.main(["1", "--base", "master"]) == 0

    added = [argv for argv in seen if list(argv[:3]) == ["git", "worktree", "add"]]
    assert added, "no worktree was materialised, so this arm measures nothing"
    for argv in added:
        assert re.fullmatch(r"[0-9a-f]{40}", argv[-1]), (
            f"a worktree was materialised from {argv[-1]!r}, a name another run can "
            f"rewrite while this one reads it: {argv}"
        )
    plan_tip = mod.build_plan_tip("refs/remotes/origin/master", [(1, head)])
    assert plan_tip in [argv[-1] for argv in added], (plan_tip, added)

    parked = [
        argv
        for argv in seen
        if "update-ref" in argv and any(PLAN_NAMESPACE in part for part in argv)
    ]
    for argv in parked:
        named = [part for part in argv if part.startswith(PLAN_NAMESPACE)]
        assert all(
            re.fullmatch(r"refs/emrg-plan-suite/pr\d+", name) for name in named
        ), f"the gate wrote a ref of its own that is not a fetched PR head: {argv}"


def test_the_roll_call_names_the_guard_the_gate_it_maps_actually_runs(mod) -> None:
    """This file's opening roll-call is a *map of a sibling*, and it said "the guards".

    `check-merge-tree-health.py` judges every merge by exactly one guard (`GUARD`), and the
    family's gates were corrected for naming a family they never ran, one member at a time,
    on 2026-09-25. This file was not among them, and could not be reached by those fixes: the
    offending carrier is not a claim about *this* tool at all — it is the one-line description
    of the sibling, in a third file, which is exactly why a fix to the sibling's own file
    leaves it standing (`#1626` records the same shape for `Agent.md` and
    `check-merge-landing-diff.py`). It is worth pinning because the roll-call is read at the
    moment a reader is deciding which gate to run, and it is the sentence that decides how far
    to trust the answer.

    Asserted against the **fact** rather than a remembered string: the guard named here must be
    the one the mapped gate's own `GUARD` constant holds, read by loading that gate — so an
    edit that moves the constant reddens here instead of leaving two answers in the tree.

    Asserted in both directions, because "no family claim here" passes vacuously on silence —
    an absent or renamed roll-call contains none of the words it forbids. So the map must still
    be present and still name the gate, and only then is the singular claim made about it.
    """
    doc = mod.__doc__ or ""
    assert "check-merge-tree-health.py" in doc, (
        "the roll-call no longer names the tree-health gate, so the assertions below would "
        "pass on silence rather than on the map being fixed"
    )
    assert "does merging this PR alone produce a tree" in doc, "the roll-call itself moved"

    sibling = _load_sibling("check-merge-tree-health")
    assert sibling.GUARD in doc, (
        f"the map does not name {sibling.GUARD}, the one guard the gate it describes runs - "
        "the guard named in the map must be the guard that answers there, or a reader picks a "
        "gate from a sentence that is wrong about it"
    )
    assert "guards" not in doc, (
        "this file's roll-call maps gates whose verdicts come from one guard each; a plural "
        "claims a family that does not run. A marked quotation of retired wording would be "
        "the one legitimate exception, and there is none here"
    )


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


def test_a_base_that_moves_while_the_suite_runs_is_named_at_the_verdict(
    queue: tuple[Path, Path], mod, monkeypatch, capsys
) -> None:
    """The measured defect (`cyc20261010-232808`), reproduced through `main`.

    A plan run is minutes long (`--steps` is one suite per step), and a parallel cycle
    can land one of the *planned* PRs inside it - which is what happened when a
    three-PR plan on `2673769b` printed three healthy steps and master became
    `029a9dd3` while it ran. The trees a `_steps` run printed were no longer what a
    merge would produce, and nothing in the output said so.

    The suite is stubbed: its own cost is not the subject here, the *interval* it
    occupies is, and a real suite would spend minutes establishing nothing this test is
    about. That the call reaches the re-check is what the assertion below is for - the
    helper's own three answers are pinned by the test above.
    """
    repo, origin = queue
    _branch_with(
        repo, "feature", {"tests/test_feature.py": "def test_feature():\n    assert True\n"}
    )
    _publish(repo, origin, 1, "feature")
    monkeypatch.chdir(repo)

    def _stub(move: bool):
        def fake(commit, root, keep=None):
            if move:
                # another cycle lands a commit on the base while the suite runs
                _git(repo, "commit", "-q", "--allow-empty", "-m", "a sibling landed")
            return True, "1 passed", _git(repo, "rev-parse", f"{commit}^{{tree}}"), []

        return fake

    # Control: the base does not move, so the verdict stands alone.
    monkeypatch.setattr(mod, "_suite_verdict", _stub(move=False))
    rc = mod.main(["--base", "master", "1"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "suite OK: 1 passed" in out.out
    assert "base moved" not in out.err and "could not measure" not in out.err

    # The direction that matters: moved during the run, and the suite's rc still stands.
    monkeypatch.setattr(mod, "_suite_verdict", _stub(move=True))
    rc = mod.main(["--base", "master", "1"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "base moved during the run" in out.err
    assert "re-measure" in out.err

    # And the `--steps` path, which is the shape the defect was measured on: the notice
    # has to reach the exit of *that* path too, or the longer run is the unguarded one.
    _git(repo, "checkout", "-q", "master")
    monkeypatch.setattr(mod, "_suite_verdict", _stub(move=True))
    rc = mod.main(["--base", "master", "1", "--steps"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "every step healthy" in out.out
    assert "base moved during the run" in out.err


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
