"""Every main-process module a module requires is declared to be packaged.

`scripts/check-gui-package-refs.py` reads the `from` / `buildResources` / `icon` declarations and
not `build.files`, so an omission there is caught by nothing: `require("./gui-state")` resolves in
this checkout and fails inside the packaged app's asar. The class of files is **discovered**
(`emrg/gui/*.js`), not listed, so the next module is covered without this test being edited.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUI_DIR = REPO_ROOT / "emrg" / "gui"
PACKAGE_JSON = GUI_DIR / "package.json"


def _packaging_files() -> list[str]:
    return json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["build"]["files"]


def _is_covered(rel: str, entry: str) -> bool:
    """Whether a `build.files` entry covers the repo-relative path `rel`.

    One rule, stated here rather than inferred: an entry naming a directory (`<dir>/**`) covers
    everything under it, and any other entry is exact. exclusions (`!…`) never cover anything —
    they take coverage away, which is why they are skipped rather than matched.
    """
    if entry.startswith("!"):
        return False
    if entry.endswith("/**"):
        prefix = entry[: -len("/**")]
        return rel == prefix or rel.startswith(prefix + "/")
    return rel == entry


def test_every_main_process_module_a_module_requires_is_packaged():
    """A new main-process module must be declared, or the product ships without it."""
    files = _packaging_files()
    assert "main.js" in files, "the packaging list was not read as expected"

    modules = sorted(p.name for p in GUI_DIR.glob("*.js"))
    assert len(modules) >= 5, f"discovery found only {modules} — that is not this agent's tree"

    missing: list[str] = []
    for module in modules:
        source = (GUI_DIR / module).read_text(encoding="utf-8")
        for spec in re.findall(r'require\(["\']\./([^"\']+)["\']\)', source):
            target = spec if (GUI_DIR / spec).is_file() else f"{spec}.js"
            if not (GUI_DIR / target).is_file():
                continue  # not a file in this package dir (a package, or a build-time path)
            if not any(_is_covered(target, entry) for entry in files):
                missing.append(f"{module} requires ./{spec}, but no `build.files` entry covers {target}")
    assert missing == [], (
        "the packaged app would be missing a module that main-process code requires:\n  "
        + "\n  ".join(missing)
    )
