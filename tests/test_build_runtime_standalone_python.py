"""The runtime build must not copy a standalone python that does not run.

Host machine, 2026-12-24: the source-based upgrade died with `exit 1`, its log ending
at

    .../runtime/bin/python: .../bin/python-dist/bin/python3.13:
        .../seek/backend/.venv/bin/python3: bad interpreter: No such file or directory

`uv python install 3.13.9` keeps one shared copy per version under `uv python dir`,
and its `bin/python3.13` had been overwritten by a console-script entry point naming a
venv that no longer exists — so the whole-directory copy carried a file that is a
Python script, not the interpreter. Nothing in the build asked the interpreter to run
before shipping it into the runtime.

The contract: probe the located interpreter first, and when it does not run,
reinstall that version before copying.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "packaging" / "build-runtime.sh"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_the_interpreter_is_probed_before_it_is_copied() -> None:
    script = _text()
    probe = script.find("-c 'import sys'")
    assert probe != -1, "build-runtime.sh no longer asks the standalone python to run"
    copy = script.find('cp -R "$PY_ROOT/."')
    assert copy != -1, "build-runtime.sh no longer copies the located standalone python"
    assert probe < copy, (
        "the probe runs after the copy — a python that cannot run is already in the "
        "runtime by then"
    )


def test_a_dead_interpreter_is_reinstalled_before_copying() -> None:
    script = _text()
    assert 'uv python install --reinstall "$PY_VER"' in script, (
        "build-runtime.sh does not reinstall a standalone python that does not run"
    )
    probe = script.find("-c 'import sys'")
    reinstall = script.find('uv python install --reinstall "$PY_VER"')
    assert reinstall > probe, "the reinstall is not on the probe's failure branch"
