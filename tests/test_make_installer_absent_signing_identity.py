"""A host without a Developer ID Application identity must not abort make-installer.

Host machine, 2026-12-24: the source-based upgrade's last step printed
`==> macOS pkg (user-level, R54/R104/R105/R67)` and stopped with exit 1, nothing else in
the log. `set -euo pipefail` is on, and

    SIGN_ID="$(security find-identity -v -p codesigning | grep 'Developer ID Application' | head -1 | sed …)"

returns 1 when no such identity is installed — the script's own empty-identity branch
(the `!! 未找到 Developer ID Application 身份` warning, then pkgbuild/productbuild
unsigned) was unreachable, so the host never got a package.

Contract: the lookup tolerates an empty result, and the empty branch still exists.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "packaging" / "make-installer.sh"


def test_the_signing_identity_lookup_tolerates_no_match() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    lines = [ln for ln in script.splitlines() if "SIGN_ID=" in ln and "find-identity" in ln]
    assert lines, "make-installer.sh no longer looks up a signing identity"
    assert len(lines) == 1, f"expected one SIGN_ID lookup, got {len(lines)}"
    line = lines[0].strip()
    assert line.endswith('|| true)"'), (
        "the SIGN_ID pipeline aborts the script under `set -eo pipefail` when the host "
        f"has no Developer ID Application identity: {line}"
    )


def test_the_empty_identity_branch_is_still_there() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "未找到 Developer ID Application 身份" in script, (
        "the empty-identity branch (warn and build an unsigned pkg) is gone"
    )
    lookup = script.find("SIGN_ID=")
    warn = script.find("未找到 Developer ID Application 身份")
    assert lookup < warn, "the warning sits before the lookup it reports on"
