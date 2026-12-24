#!/usr/bin/env python3
"""Bump every EMRG version source in one shot.

Why this exists (rant 2026-09-10T14:07:19, release v0.2.94)
----------------------------------------------------------
Bumping the release version is a mechanical edit across **8 version
declarations in 8 files**. It has gone wrong repeatedly:

* #408 - `emrg/gui/package.json` was forgotten; the release shipped with a
  mismatched GUI version and had to be deleted, retagged and rebuilt.
* #1065 - `emrg/gui/package-lock.json` (root + ``packages[""]``) had no
  guard at all, so a missed bump produced no error.
* v0.2.94 - ``uv run`` silently rewrote every registry URL in ``uv.lock``
  to a local mirror, turning a 1-line version bump into 556 lines of
  environment noise that had to be reverted by hand.

``tests/test_version_sync.py`` catches drift *after* the edit, and
``tests/test_doc_counts.py`` guards the docs - but neither tells you
*what to edit*, and neither can stop ``uv`` from churning ``uv.lock``.
This script is the missing host-side counterpart: it edits all 8 sources
deterministically, refuses to run if any anchor is missing, and never
touches ``uv.lock`` beyond the ``name = "emrg"`` version line. Validation and
writes are two separate passes (see ``bump``), so a failure never leaves the
repo half-bumped.

Usage
-----
    python3 scripts/bump-version.py 0.2.94           # bump every source
    python3 scripts/bump-version.py 0.2.94 --dry-run # preview, write nothing
    python3 scripts/bump-version.py --check          # report drift, no writes
    python3 scripts/bump-version.py --check 0.2.94   # drift against a target
    python3 scripts/bump-version.py --check --root D # read the tree at D, not this one

The positional is validated as semver in *both* modes - ``--check v0.2.94``
(the natural slip, since release tags are ``vX.Y.Z``) is an error rather than
a silently ignored argument (#1119 review).

``--check`` closes the CI/host symmetry loop: the host can self-verify
before pushing, instead of discovering drift after a wasted build round.

``--root`` closes the *reviewer's* half of that loop, and it is read-only on
purpose. A release PR is verified on the tree its merge would land, never on
its head: a stale head is not that tree, so the command that answers "do the
eight sources agree" answers `OK` about the **checkout the reviewer is standing
in** - which, while a release is under review, is still the tree one version
behind. Measured 2026-09-29 (`cyc20260929-081057`), reviewing the v0.3.5 PR:
`--check` printed a green `OK: all 8 version sources agree on 0.3.4` about the
checkout, and only `scripts/check-release-tag.py v0.3.5` failing said anything
was off. The sibling has taken a ``--root`` for exactly this reason; this is
the other half of the pair. ``bump()`` still writes the tree resolved from the
cwd, so the write modes refuse ``--root`` outright: reading a tree you are not
standing in is a review, and writing one is the 2026-09-11 accident reversed.

After bumping, the release flow is (see Agent.md "Releasing"):

    1. ``uv run --no-sync pytest tests/test_version_sync.py -q``  # guard
    2. commit on ``release/vX.Y.Z`` -> PR -> 3 LGTMs -> merge
    3. ``python3 scripts/check-release-tag.py vX.Y.Z``  # the tag must name this tree's version
    4. ``git tag -a vX.Y.Z -m "emrg vX.Y.Z" && git push origin vX.Y.Z``  # triggers Build Release
    5. confirm all 4 platform legs green in ``build-release.yml``

Step 3 is not a formality: the pipeline takes the release's *name* from the tag and
the artifacts' ``version.txt`` from this tree, so a tag cut on the wrong commit
publishes a release whose two halves disagree, and every host that installs it is
told it runs another version than its release names (issue #1652). ``verify-tag`` runs
the same guard before any platform builds.

Note: always run the test suite with ``uv run --no-sync`` after a bump so
``uv`` does not regenerate ``uv.lock`` against a mirror.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# The single source of truth: emrg/__init__.py's __version__.
BASE_FILE = "emrg/__init__.py"
BASE_PATTERN = re.compile(r'__version__\s*=\s*"(\d+\.\d+\.\d+)"')
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")

#: The branch a release bump is committed on, as a name and not as prose: this
#: module used to print ``feature/release-vX.Y.Z`` and no release has been cut
#: on a branch spelled that way since v0.3.0 (measured 2026-09-27 against
#: ``git for-each-ref refs/remotes/origin``: ``release/v0.3.2``, ``release/v0.3.3``
#: and ``release/v0.3.4`` are what the flow creates now, while the older spelling
#: survives only on branches that were created back then). A tool that prints an
#: instruction is a carrier of the agent's rules, so the spelling is named once
#: here and read by both the run's next-steps and the test that pins it.
RELEASE_BRANCH = "release/v{version}"


def _resolve_root() -> Path:
    """The tree to bump: the checkout the caller is *standing in*.

    Derived from the cwd when the cwd is a checkout, not from ``__file__``.
    Measured 2026-09-11, in the situation this tool is most dangerous in: while
    unblocking a PR you work in a git worktree, and running the *main* checkout's
    copy of this script from inside that worktree targeted the main checkout.
    The two disagree, so the run reported

        checking all 8 files against 0.2.94 (emrg/__init__.py) ...
        OK: all 8 version sources agree on 0.2.94

    about the worktree - which was at 9.9.9 and drifted in 7 sources (its own
    copy of this script exits 1 there). A false green on the one command whose
    whole job is to gate a release, and ``bump()`` in that position rewrites the
    *other* checkout's eight version sources, including the one that decides
    what gets built.

    Falls back to the script's own root so the documented invocation keeps
    working from anywhere; ``main`` states which tree answered rather than
    leaving it to be inferred.
    """
    here = Path(__file__).resolve().parent.parent
    cwd = Path.cwd()
    if (cwd / BASE_FILE).is_file() and (cwd / "scripts").is_dir():
        return cwd
    return here


REPO_ROOT = _resolve_root()


# (relative path, anchor regex, expected occurrence count)
#
# Each regex must match *exactly* the version declaration it is meant to
# rewrite - never a dependency's version. ``package-lock.json`` legitimately
# carries the app version twice (root field + ``packages[""]``) while the rest
# of its 300+ ``"version"`` fields belong to dependencies, so the count is
# asserted rather than assumed.
VERSION_SOURCES: list[tuple[str, re.Pattern[str], int]] = [
    (BASE_FILE, BASE_PATTERN, 1),
    ("pyproject.toml", re.compile(r'^version\s*=\s*"\d+\.\d+\.\d+"', re.M), 1),
    ("emrg/gui/package.json", re.compile(r'"version"\s*:\s*"\d+\.\d+\.\d+"'), 1),
    # Anchored on the preceding "name": "emrg-gui" line. package-lock.json
    # holds 334 "version" fields (one per dependency) - a bare version matcher
    # would rewrite all of them, so the app version must be identified by the
    # lockfile's own package name instead of by position or indentation.
    (
        "emrg/gui/package-lock.json",
        re.compile(r'"name": "emrg-gui",\n\s*"version": "\d+\.\d+\.\d+"'),
        2,
    ),
    ("uv.lock", re.compile(r'name = "emrg"\nversion = "\d+\.\d+\.\d+"'), 1),
    ("packaging/build-runtime.sh", re.compile(r'\|\| echo "?\d+\.\d+\.\d+"?'), 1),
    ("packaging/make-installer.sh", re.compile(r'\|\| echo "?\d+\.\d+\.\d+"?'), 1),
    ("packaging/make-run-installer.sh", re.compile(r'\|\| echo "?\d+\.\d+\.\d+"?'), 1),
]

# Distinct files touched (8 sources live in 8 files; package-lock holds two).
FILE_COUNT = len({path for path, _, _ in VERSION_SOURCES})


class BumpError(RuntimeError):
    """Raised when an anchor is missing or ambiguous - fail loud, never guess."""


def read_current_version(root: Path | None = None) -> str:
    """Return the authoritative version from emrg/__init__.py."""
    root = REPO_ROOT if root is None else root
    text = (root / BASE_FILE).read_text(encoding="utf-8")
    m = BASE_PATTERN.search(text)
    if not m:
        raise BumpError(f"no __version__ found in {BASE_FILE}")
    return m.group(1)


def _find_versions(text: str, pattern: re.Pattern[str]) -> list[str]:
    """Extract every semver embedded in each match of ``pattern``."""
    found: list[str] = []
    for m in pattern.finditer(text):
        for ver in re.findall(r"\d+\.\d+\.\d+", m.group(0)):
            found.append(ver)
    return found


def check(expected: str | None = None, root: Path | None = None) -> list[str]:
    """Return a list of drift descriptions (empty when everything agrees).

    ``root`` is resolved at call time (never bound as a default argument), so
    callers - including tests - can redirect the whole module at one point.
    """
    root = REPO_ROOT if root is None else root
    base = expected or read_current_version(root)
    problems: list[str] = []
    for rel, pattern, count in VERSION_SOURCES:
        path = root / rel
        if not path.exists():
            problems.append(f"{rel}: MISSING FILE")
            continue
        text = path.read_text(encoding="utf-8")
        versions = _find_versions(text, pattern)
        if len(versions) != count:
            problems.append(
                f"{rel}: expected {count} version declaration(s) matching the "
                f"anchor, found {len(versions)}"
            )
            continue
        wrong = [v for v in versions if v != base]
        if wrong:
            problems.append(f"{rel}: {', '.join(sorted(set(wrong)))} != {base}")
    return problems


def bump(
    new_version: str, root: Path | None = None, dry_run: bool = False
) -> list[str]:
    """Rewrite every version source to ``new_version``; return changed paths.

    Two passes: every source is validated (anchor present, expected count,
    consistent with ``BASE_FILE``) before *any* file is written, so a
    validation failure leaves the tree byte-for-byte untouched. The
    already-at-target case is also decided *after* that validation, so a
    drifted tree is refused rather than reported as "nothing to do".

    Only the version literal inside each matched anchor is replaced, so the
    surrounding formatting (quote style, trailing ``> "$DIST/version.txt"``,
    lockfile structure) is preserved byte-for-byte.
    """
    root = REPO_ROOT if root is None else root
    if not SEMVER.match(new_version):
        raise BumpError(f"not a semver x.y.z: {new_version!r}")

    old_version = read_current_version(root)

    def _swap(m: re.Match[str]) -> str:
        return m.group(0).replace(old_version, new_version)

    # Pass 1 - validate *every* source before writing any of them.
    #
    # Interleaving validation with writes is not atomic: a source that fails
    # late (a bumped-but-different version, a changed file layout) aborted the
    # loop only *after* the earlier files had already been rewritten, leaving
    # the repo half-bumped. Observed live (#1119 review): `emrg/__init__.py`
    # was left at 0.2.95 while the other seven stayed at 0.2.94, and the tool
    # then refused to continue - turning "refused, no harm" into manual
    # cleanup (`git checkout -- .`). Validate all, then write.
    planned: list[tuple[str, re.Pattern[str], int, str]] = []
    for rel, pattern, count in VERSION_SOURCES:
        path = root / rel
        if not path.exists():
            raise BumpError(
                f"{rel}: MISSING FILE - the file layout changed; update "
                f"VERSION_SOURCES in scripts/bump-version.py"
            )
        text = path.read_text(encoding="utf-8")
        versions = _find_versions(text, pattern)
        if len(versions) != count:
            raise BumpError(
                f"{rel}: expected {count} version declaration(s) matching the "
                f"anchor, found {len(versions)} - the file layout changed; "
                f"update VERSION_SOURCES in scripts/bump-version.py"
            )
        stale = [v for v in versions if v != old_version]
        if stale:
            raise BumpError(
                f"{rel}: contains {sorted(set(stale))} but {BASE_FILE} says "
                f"{old_version} - sources are already inconsistent; run "
                f"`python3 scripts/bump-version.py --check` first"
            )
        planned.append((rel, pattern, count, text))

    # "Nothing to do" - decided only *after* pass 1 proved every source is
    # consistent. Testing it first let a drifted tree report success: with
    # `emrg/__init__.py` already at the target (the natural way this mistake is
    # made - hand-edit the base file, then run the tool), `bump(<target>)`
    # printed "already at <target> - nothing to do" and exited 0 while other
    # sources were left stale, so the *repair* path silently disagreed with
    # `--check`, which names the same drift and exits 1. Never report success
    # for a state that was not verified (#1119 review, pm25coder).
    if old_version == new_version:
        return []

    # Pass 2 - every source is known good, so nothing below can abort on
    # content. Only I/O failures remain, and a partial write there is the
    # filesystem's problem, not a validation surprise.
    changed: list[str] = []
    for rel, pattern, count, text in planned:
        new_text, n = pattern.subn(_swap, text)
        if n != count:  # defensive: subn must agree with finditer
            raise BumpError(f"{rel}: replaced {n} occurrence(s), expected {count}")
        if not dry_run:
            (root / rel).write_text(new_text, encoding="utf-8")
        changed.append(rel)

    return changed


def main(argv: list[str] | None = None) -> int:
    # This tool says which tree answered, so the promise is about the order a
    # reader gets. stdout is block-buffered when it is a pipe (how a cycle reads
    # a report: `2>&1 | tail`) while stderr is not, so without this the verdict
    # overtakes the `tree:` line - measured 2026-10-10: `--check v0.3.9 2>&1 |
    # cat -n` printed the semver error first. Behaviour and pin:
    # tests/test_guard_report.py, which sweeps for this call by shape.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        description="Bump every EMRG version source (8 declarations in 8 files).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Usage\n-----", 1)[-1].strip(),
    )
    parser.add_argument("version", nargs="?", help="new version, x.y.z")
    parser.add_argument(
        "--check",
        action="store_true",
        help="report drift across all sources without writing anything",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would change, write nothing"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help=(
            "the tree to READ, for --check only (default: the checkout the caller "
            "stands in) - e.g. a PR's landing tree, which is not its head"
        ),
    )
    args = parser.parse_args(argv)

    # The tree this run answers about, which is not always the checkout the
    # caller stands in. Resolved *before* the `tree:` line, so the line names
    # the tree that actually answered rather than the one this script lives in.
    if args.root is None:
        root = REPO_ROOT
    else:
        if not args.check:
            print(
                "error: --root is read-only and takes --check - it names a tree "
                "to inspect, while a bump writes the tree it resolves from the cwd "
                f"({REPO_ROOT})",
                file=sys.stderr,
            )
            return 2
        root = args.root.resolve()
        # Fail closed on a path that is not a checkout: reading 8 version sources
        # out of a directory that has none of them would report every source as
        # MISSING rather than saying the argument was wrong.
        if not (root / BASE_FILE).is_file() or not (root / "scripts").is_dir():
            print(
                f"error: not a checkout: {root} (no {BASE_FILE}, or no scripts/) "
                "- --root takes the top of a tree, e.g. the directory "
                "check-merge-plan-suite.py --keep left behind",
                file=sys.stderr,
            )
            return 2

    # Say which tree answered. The whole job of `--check` is to gate a release,
    # and the 2026-09-11 defect was a confident `OK` about a checkout the caller
    # was not in - so "which tree" must be printed, not inferred. This is
    # stdout-safe for every existing caller: the tool is invoked by humans and
    # its exit code is what gates CI (tests/test_version_sync.py has its own
    # independent parser).
    print(f"tree: {root}")

    try:
        current = read_current_version(root)
    except BumpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        # Validate the positional in the --check path too. #1119 review
        # (how2how2how2-arch): `--check v0.2.94` - the natural tag-style slip,
        # since release tags are vX.Y.Z - previously fell through to the
        # "compare against emrg/__init__.py" branch, *silently discarding* the
        # argument and exiting 0 with a green line about a version the caller
        # never asked about. Never silently reinterpret input.
        # `is not None` rather than truthiness: an explicitly passed empty
        # argument must be rejected, not quietly treated as "no argument".
        if args.version is not None and not SEMVER.match(args.version):
            print(
                f"error: not a semver x.y.z: {args.version!r}"
                + (
                    f" (drop the leading 'v': {args.version.lstrip('v')!r})"
                    if args.version.startswith("v")
                    else ""
                ),
                file=sys.stderr,
            )
            return 2
        if args.version is not None:
            base = args.version
            print(f"checking all {FILE_COUNT} files against {base} ...")
        else:
            base = current
            print(f"checking all {FILE_COUNT} files against {base} ({BASE_FILE}) ...")
        problems = check(base, root)
        if problems:
            print(f"\nFAIL: {len(problems)} drift(s) found:")
            for p in problems:
                print(f"  - {p}")
            print("\nFix with: python3 scripts/bump-version.py <version>")
            return 1
        print(f"OK: all {len(VERSION_SOURCES)} version sources agree on {base}")
        return 0

    if not args.version:
        parser.error("a version is required unless --check is used")

    try:
        changed = bump(args.version, dry_run=args.dry_run)
    except BumpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not changed:
        print(f"already at {args.version} - nothing to do")
        return 0

    verb = "would update" if args.dry_run else "updated"
    print(f"{verb} {args.version} (from {current}) - {len(changed)} files:")
    for rel in changed:
        print(f"  - {rel}")

    if args.dry_run:
        print("\n(dry run - no files written)")
        return 0

    print(
        "\nNext:\n"
        "  1. uv run --no-sync pytest tests/test_version_sync.py -q\n"
        f"  2. commit on {RELEASE_BRANCH.format(version=args.version)} -> PR -> 3 LGTMs -> merge\n"
        f"  3. python3 scripts/check-release-tag.py v{args.version}   # the tag must name this tree's version\n"
        f"  4. git tag -a v{args.version} -m \"emrg v{args.version}\" && git push origin v{args.version}\n"
        "  5. confirm all 4 platforms green in build-release.yml\n"
        "\nNote: use `uv run --no-sync` so uv does not regenerate uv.lock."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
