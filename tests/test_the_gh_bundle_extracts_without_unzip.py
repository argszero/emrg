"""The gh-bundling step's extract decision, driven in every arm it has.

Why this file exists
--------------------
`packaging/bundle-git-gh.sh` fetches the official `gh` release and unpacks it into
`dist/runtime/bin/gh`. Since gh 2.58.0 the macOS and Windows assets are `.zip` while Linux
stays `.tar.gz`, so the script has a decision: `tar` on linux, otherwise `unzip`, otherwise
`python3 -m zipfile`, otherwise refuse.

On the v0.3.96 release that decision was covered by nothing. The `windows-2025` runner
image had stopped shipping `unzip`, and the build died at that line with
``unzip: command not found`` (exit 127) on the one leg that does not use `tar` — the other
three legs built, `release` was skipped, and the tag published nothing. The script had not
changed: v0.3.95 ran the same line two days earlier and passed. A runner image is not a
constant, and an assumption the step never stated went away with it.

The repair added the `python3` fallback. This file is the guard the repair needs: the arms
existed for one afternoon and were exercised by hand on a macOS host, which is not a test,
and the release build is the only other place the windows leg runs.

Why the script is executed instead of read
------------------------------------------
A test that greps the script for `unzip` answers whether the words survived an edit. The
defect is which command the step *runs*, so every case here runs the step's own bytes — a
copy under `tmp_path`, so `ROOT` resolves inside the fixture tree and no product is written
into this checkout — with a `PATH` built from symlinks to a fixed list of core utilities
plus whatever this test puts there. Nothing else is on `PATH`, which is what makes "unzip is
gone" a real absence rather than a claim: the host's own `/usr/bin` would hand it back.

The download is stubbed. The `curl` shim records the URL it was asked for (so a leg that
stops asking for the right asset fails here) and copies a fixture archive into the `-o`
target. No network call is made.

Named limits
------------
Nothing here runs on a Windows host: `bash` there is WSL's, which is not the shell these
steps run under in CI — the same statement `tests/test_a_step_without_its_product_refuses.py`
makes, with the same measured reason (2026-10-02, PR #1812).

Nothing here measures the real `windows-2025` runner. What it proves is that the step's
fallback branch is reachable and correct; the runner image's own contents are the release
build's subject, and this file says so rather than implying it covers them.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "packaging" / "bundle-git-gh.sh"

#: Every external command the step may call, beyond the three extraction tools this file is
#: about. Symlinking a fixed list is what lets the extraction tools be genuinely absent
#: while the rest of the step still runs: a `PATH` that kept `/usr/bin` would answer
#: `python3` and `unzip` back from the host and every arm below would measure the host.
#:
#: `gzip` belongs here because `tar -xzf` is not one program. GNU tar spawns `gzip` as a
#: child and dies with `tar (child): gzip: Cannot exec: No such file or directory` when the
#: allowlist omits it, while bsdtar links zlib and unpacks the same archive with no child at
#: all — so the omission is invisible on a macOS host and fatal on the ubuntu runner, which
#: is how the linux arm below first failed. The linux arm asserts this one is on the
#: fixture `PATH`, so removing it from this list reddens the test on every host.
_COREUTILS = (
    "sh", "bash", "mkdir", "mktemp", "cp", "chmod", "rm", "grep", "wc", "tr", "head",
    "basename", "uname", "dirname", "sed", "cat", "find", "tar", "git", "printf", "gzip",
)

#: The bytes the fixture `gh` executable carries. Any content distinguishes "the archive's
#: file was copied here" from "an empty target exists", which is all this file asserts.
GH_BYTES = b"#!/bin/sh\necho gh 2.58.0 (fixture)\n"

_CURL_STUB = """#!/bin/sh
# Record the URL this step asked for, then hand it the fixture archive. The step calls
# `curl -sL <url> -o <path>`; every other argument is irrelevant here.
printf 'curl %s\\n' "$*" >> "$STUB_LOG"
out=''
prev=''
for a in "$@"; do
  if [ "$prev" = '-o' ]; then out="$a"; fi
  prev="$a"
done
[ -n "$out" ] || { echo 'curl stub: no -o target' >&2; exit 1; }
cp "$FIXTURE_ARCHIVE" "$out"
"""

#: Stands in for `unzip`. It records that it ran, then extracts for real through the
#: interpreter this test was started with — so the case is about *which tool the step
#: chose*, and its extraction cannot be blamed on a host `unzip` that may not exist.
_UNZIP_STUB = """#!/bin/sh
printf 'unzip\\n' >> "$STUB_LOG"
src=''
dest=''
while [ $# -gt 0 ]; do
  case "$1" in
    -d) shift; dest="$1" ;;
    -*) ;;
    *) src="$1" ;;
  esac
  shift
done
exec "$REAL_PYTHON" -m zipfile -e "$src" "$dest"
"""

#: Stands in for `python3`. Same shape, and it is the fallback branch's own subject: the
#: step calls `python3 -m zipfile -e <src> <dest>`, so the arguments pass straight through.
_PYTHON_STUB = """#!/bin/sh
printf 'python3\\n' >> "$STUB_LOG"
exec "$REAL_PYTHON" "$@"
"""


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _stub_bin(
    tmp_path: Path, *, extraction: tuple[str, ...], log: Path
) -> Path:
    """The step's entire `PATH`: core utilities by symlink, extraction tools by stub."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in _COREUTILS:
        real = shutil.which(name)
        if real is not None:
            (bin_dir / name).symlink_to(real)
    _write_exe(bin_dir / "curl", _CURL_STUB)
    if "unzip" in extraction:
        _write_exe(bin_dir / "unzip", _UNZIP_STUB)
    if "python3" in extraction:
        _write_exe(bin_dir / "python3", _PYTHON_STUB)
    return bin_dir


def _fixture_archive(tmp_path: Path, *, kind: str, member: str) -> Path:
    """An archive shaped like the real gh asset: one executable nested in a directory."""
    import tarfile
    import zipfile

    payload = tmp_path / "payload" / "gh_2.58.0_x" / "bin" / member
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_bytes(GH_BYTES)
    payload.chmod(0o755)

    archive = tmp_path / ("gh.tar.gz" if kind == "tar.gz" else "gh.zip")
    if kind == "tar.gz":
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(payload, arcname=f"gh_2.58.0_x/bin/{member}")
    else:
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(payload, arcname=f"gh_2.58.0_x/bin/{member}")
    return archive


def _run_bundle(
    tmp_path: Path,
    *,
    platform: str,
    kind: str,
    extraction: tuple[str, ...],
    member: str = "gh",
    already_present_git: bool = False,
) -> tuple[subprocess.CompletedProcess, Path, str]:
    """Run the step's own bytes on a copy, and answer (result, runtime dir, stub log)."""
    if shutil.which("bash") is None:  # pragma: no cover - a POSIX-less host
        pytest.skip("no bash on PATH: this guard drives the step's own bytes, which it cannot run")

    tree = tmp_path / "tree"
    (tree / "packaging").mkdir(parents=True, exist_ok=True)
    script = tree / "packaging" / SCRIPT.name
    script.write_bytes(SCRIPT.read_bytes())
    runtime = tree / "dist" / "runtime"
    (runtime / "bin").mkdir(parents=True, exist_ok=True)
    if already_present_git:
        # The git half of the step is a different subject; an executable here makes it
        # take its own "already present" exit and keeps this file off a second download.
        _write_exe(runtime / "bin" / "git", "#!/bin/sh\nexit 0\n")

    archive = _fixture_archive(tmp_path, kind=kind, member=member)
    log = tmp_path / "stub.log"
    log.write_text("", encoding="utf-8")
    bin_dir = _stub_bin(tmp_path, extraction=extraction, log=log)

    env = {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "STUB_LOG": str(log),
        "FIXTURE_ARCHIVE": str(archive),
        # The interpreter this test runs under, not the host's `python3` name: on this
        # host that name resolves to a wrapper that needs `readlink`, and a `PATH` cut
        # down to stubs is exactly what breaks it.
        "REAL_PYTHON": sys.executable,
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", str(script), platform],
        cwd=str(tree), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    return result, runtime, log.read_text(encoding="utf-8")


def _output(result: subprocess.CompletedProcess) -> str:
    return result.stdout + result.stderr


def test_the_script_this_file_drives_still_decides_how_to_extract():
    """The subject, stated: an empty or renamed script must fail here, not pass quietly."""
    text = SCRIPT.read_text(encoding="utf-8")
    for fragment in ("tar -xzf", "unzip -q", "python3 -m zipfile"):
        assert fragment in text, (
            f"{SCRIPT.name} no longer contains {fragment!r} — the extract decision this "
            f"file drives has moved or changed shape, so every case below is measuring "
            f"something else (rewrite them against the new shape rather than deleting them)"
        )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_linux_leg_unpacks_the_tarball(tmp_path):
    """The linux leg asks for `.tar.gz` and unpacks it with `tar`."""
    result, runtime, log = _run_bundle(
        tmp_path, platform="linux", kind="tar.gz", extraction=(),
        already_present_git=True,
    )
    # `tar -xzf` runs a decompressor as a child on GNU tar and needs none on bsdtar, so a
    # host whose tar is self-contained hides a missing `gzip` from this arm. This assertion
    # is about the allowlist rather than about the host's tar: it fails wherever `gzip` left
    # `_COREUTILS`, which is the reading the ubuntu runner had to give us instead.
    decompressor = tmp_path / "bin" / "gzip"
    assert decompressor.is_symlink() or decompressor.is_file(), (
        f"the fixture PATH has no `gzip` at {decompressor}: GNU tar spawns it for "
        f"`tar -xzf`, so either `_COREUTILS` lost it or this host has none — and a host "
        f"whose tar links zlib would have passed this arm anyway"
    )
    assert result.returncode == 0, (
        f"the linux leg failed: {_output(result)[:400]!r}"
    )
    assert ".tar.gz" in log, (
        f"the linux leg did not ask for the tarball asset; it asked for: {log.strip()!r} — "
        f"gh's linux assets are .tar.gz, and the step's own header says so"
    )
    target = runtime / "bin" / "gh"
    assert target.is_file(), f"no gh landed at {target}: {_output(result)[:400]!r}"
    assert target.read_bytes() == GH_BYTES
    assert target.stat().st_mode & 0o111, "the bundled gh is not executable"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_zip_leg_prefers_unzip_when_it_is_installed(tmp_path):
    """Direction one of the decision: with `unzip` present it is the tool that runs."""
    result, runtime, log = _run_bundle(
        tmp_path, platform="darwin", kind="zip", extraction=("unzip",),
    )
    assert result.returncode == 0, f"the zip leg failed: {_output(result)[:400]!r}"
    assert ".zip" in log, (
        f"the zip leg did not ask for the zip asset; it asked for: {log.strip()!r}"
    )
    assert "unzip" in log, (
        "unzip is on PATH but the step did not run it — the fallback is not a fallback if "
        "the primary tool is skipped"
    )
    assert "python3" not in log, (
        "the step ran the python3 fallback while unzip was installed"
    )
    target = runtime / "bin" / "gh"
    assert target.is_file(), f"no gh landed at {target}: {_output(result)[:400]!r}"
    assert target.read_bytes() == GH_BYTES


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_zip_leg_prefers_unzip_over_python_when_both_are_installed(tmp_path):
    """The order itself, which only an arm carrying both tools can measure.

    Without this case, transposing the two branches stays green: the "unzip present" arm
    has no `python3` on `PATH` and the "unzip gone" arm has no `unzip`, so neither can see
    which one the step reaches for first.
    """
    result, runtime, log = _run_bundle(
        tmp_path, platform="darwin", kind="zip", extraction=("unzip", "python3"),
    )
    assert result.returncode == 0, f"the zip leg failed: {_output(result)[:400]!r}"
    assert "unzip" in log, (
        f"both tools were installed and the step did not run unzip: {log.strip()!r}"
    )
    assert "python3" not in log, (
        f"the step ran the interpreter while unzip was installed: {log.strip()!r} — the "
        f"fallback is for the tool's absence, not a preference"
    )
    assert (runtime / "bin" / "gh").read_bytes() == GH_BYTES


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_zip_leg_falls_back_to_python_when_unzip_is_gone(tmp_path):
    """Direction two: the arm the v0.3.96 release needed, and the reason this file exists.

    `unzip` is absent from the whole `PATH`, so the only way this case can pass is the
    fallback running for real.
    """
    result, runtime, log = _run_bundle(
        tmp_path, platform="darwin", kind="zip", extraction=("python3",),
    )
    assert "unzip" not in log, (
        "the stub log names unzip, but unzip was not on PATH — this case is measuring "
        "something other than the absence it claims"
    )
    assert result.returncode == 0, (
        f"with unzip gone the zip leg failed instead of falling back: "
        f"{_output(result)[:400]!r} — this is the v0.3.96 failure (exit 127, "
        f"`unzip: command not found`) returning as a test"
    )
    assert "python3" in log, (
        f"the step succeeded without recording the fallback: {log.strip()!r}. Some other "
        f"path extracted the archive, so the fallback is still unproven"
    )
    target = runtime / "bin" / "gh"
    assert target.is_file(), f"no gh landed at {target}: {_output(result)[:400]!r}"
    assert target.read_bytes() == GH_BYTES
    assert target.stat().st_mode & 0o111, "the bundled gh is not executable"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_zip_leg_names_both_tools_and_leaves_no_product(tmp_path):
    """Neither tool is a failure that says which ones, and writes nothing.

    A step that exits 0 here would build an installer without the `gh` that `bin/emrg`
    expects, and the release job's completeness assertion derives its expected assets from
    the same build — so nothing downstream would see the gap.
    """
    result, runtime, log = _run_bundle(
        tmp_path, platform="darwin", kind="zip", extraction=(),
    )
    assert result.returncode != 0, (
        f"with neither unzip nor python3 on PATH the step exited 0: "
        f"{_output(result)[:400]!r}"
    )
    combined = _output(result)
    assert "unzip" in combined and "python3" in combined, (
        f"the refusal does not name both missing tools, so a reader cannot tell which to "
        f"install: {combined[:400]!r}"
    )
    assert not (runtime / "bin" / "gh").exists(), (
        "a product was written by a run that could not extract the archive"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell these steps run under in "
    "CI (measured 2026-10-02, PR #1812)",
)
def test_the_windows_leg_writes_the_extension_the_launcher_expects(tmp_path):
    """The windows asset carries `gh.exe`, which the step's `find` must look for by name."""
    result, runtime, log = _run_bundle(
        tmp_path, platform="windows", kind="zip", extraction=("python3",),
        member="gh.exe", already_present_git=True,
    )
    assert result.returncode == 0, f"the windows leg failed: {_output(result)[:400]!r}"
    assert ".zip" in log, f"the windows leg did not ask for the zip asset: {log.strip()!r}"
    target = runtime / "bin" / "gh.exe"
    assert target.is_file(), (
        f"no gh.exe landed at {target} — the step copies the archive's member to "
        f"`bin/gh.exe` on windows: {_output(result)[:400]!r}"
    )
    assert target.read_bytes() == GH_BYTES
