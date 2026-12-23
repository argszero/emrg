"""UpgradeManager: the version rules, and the shape the module has left.

The automatic path — the poll, the upgrade session, the `[update]` section — is gone
(host, 2026-12-23). What stays is the release reading the host asks for on demand and the
version comparison that reading rests on.
"""

from __future__ import annotations

from pathlib import Path

from emrg.server.upgrade import is_newer, parse_version

# ── parse_version / is_newer (migrated from update_check.py) ──────────────


def test_parse_version_basic():
    assert parse_version("v0.2.18") == (0, 2, 18)
    assert parse_version("0.2.18") == (0, 2, 18)
    assert parse_version("v0.2.57") == (0, 2, 57)


def test_parse_version_prerelease_suffix_stops_parsing():
    # prerelease/build suffixes must never parse as a full version
    assert parse_version("v0.2.18-beta1") == (0, 2)
    assert parse_version("v0.2.18-rc.2") == (0, 2)
    assert parse_version("") == ()
    assert parse_version("garbage") == ()


def test_is_newer():
    assert is_newer((0, 2, 57), (0, 2, 56))
    assert not is_newer((0, 2, 56), (0, 2, 57))
    assert not is_newer((0, 2, 18), (0, 2, 18))
    assert not is_newer((), (0, 2, 57))  # unparseable never newer


# ── no residual references to the removed mechanism ───────────────────────


def test_no_residual_update_check_references():
    """The old update_check mechanism must be fully removed (host §7/§8):
    emrg/update_check.py gone; no references to the module, its state file,
    or the removed [update] fields outside upgrade.py's own docstring."""
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).parent.parent
    files = [
        "emrg/server/daemon.py",
        "emrg/server/upgrade.py",
        "emrg/config.py",
        "emrg/client/app.py",
        "emrg/gui/main.js",
        "emrg/gui/preload.js",
    ]
    assert not (repo / "emrg/update_check.py").exists(), "update_check.py must be deleted"
    assert not (repo / "tests/test_update_check.py").exists(), "test_update_check.py must be deleted"
    for rel in files:
        text = (repo / rel).read_text(encoding="utf-8")
        # allow the upgrade.py docstring itself + config.py removal note to
        # mention the old names; everything else must be clean
        if rel == "emrg/server/upgrade.py":
            continue
        if rel == "emrg/config.py" and "removed" in text:
            continue
        # daemon.py legitimately keeps the SKILLS updater's run_update_check_once
        # (emrg.skills.installer — a separate skills mechanism, not the removed
        # auto-upgrade module); strip those lines before asserting.
        if rel == "emrg/server/daemon.py":
            text = "\n".join(
                ln for ln in text.split("\n") if "run_update_check_once" not in ln
            )
        assert "update_check" not in text, f"{rel} still references update_check"
        assert "ttl_hours" not in text, f"{rel} still references ttl_hours"
        assert "auto_download" not in text, f"{rel} still references auto_download"
        assert ".last_update_check" not in text, f"{rel} still references the state file"

# ── what the module no longer carries ────────────────────────────────────


def test_the_module_carries_no_automatic_path():
    """The poll, its session id and its version files are gone, not merely unused."""
    import emrg.server.upgrade as up

    for name in (
        "SESSION_ID",
        "TICK_INTERVAL",
        "VERSION_FILE",
        "PREVIOUS_VERSION_FILE",
        "BACKUP_DIR",
        "INSTALL_DIR",
    ):
        assert not hasattr(up, name), f"upgrade.py still carries {name}"
    for name in ("tick", "_find_target_tag", "running_install_dir"):
        assert not hasattr(up.UpgradeManager, name), f"UpgradeManager still carries {name}"
    assert not (Path(__file__).parent.parent / "emrg/server/prompts/upgrade_prompt.j2").exists()
