"""The plan is agreed before a long run starts, not reconstructed after it.

Why this file exists
--------------------
`emrg/server/prompts/system.j2` is the one prompt **every** session is rendered under — a host
conversation and a scheduled task alike (`daemon._build_system_prompt`). Work whose output takes
minutes to capture, render or upload used to be started, and the plan arrived afterwards as a
description of work already under way; the stop then had to come from the host. Everything a review
needs — is this the artifact I want? — is available from a text plan before anything is spent, which
is why the ordering is a rule rather than a preference.

Why the rule is two bullets and not a section
---------------------------------------------
The host rewrote `system.zh.j2` on 2026-12-29 and dropped the `## Before work that costs the host
time` section whole, restating its ordering as two bullets of `## How you work`: write the plan
first, and let the host decide before the plan runs. This file pinned the deleted section, so it
follows the rule to where the host put it rather than keeping a section the template no longer has.

What is asserted
----------------
1. Both bullets are in `system.j2` **and in the render**, once each, inside `## How you work`: a
   bullet in the file that no render contains is not a rule any session runs under, and a second
   copy is two copies free to drift.
2. The deleted section is gone from template and render — a section the host removed coming back
   would be a second carrier of the same rule.
3. It restates no number: `tests/test_system_prompt_structure.py` pins the template to zero digits,
   and a duration copied into the prefix would be a measurement living away from its record.

Named limits
------------
This pins the *presence* and *placement* of the rule in the artifact a session receives, not
obedience to it — no test can watch a model decide to produce a plan.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_PROMPT = REPO_ROOT / "emrg" / "server" / "prompts" / "system.j2"

#: The section the rule is a bullet of now, as its whole heading line.
HABITS_SECTION = "## How you work"

#: The `## ` section the host deleted on 2026-12-29. It must stay absent from template and render.
DELETED_SECTION = "## Before work that costs the host time"

#: The two bullets, verbatim, in the order the template carries them: the ordering itself, then the
#: licence the host's answer grants.
RULE_TERMS = (
    "- **Write the plan first**: for work with many steps and a long run, write the plan first. If "
    "the way to do it changes, change the plan first. The plan is what makes a long run "
    "controllable.",
    "- **The host decides before the plan runs**: show the plan first, and start once the host "
    "agrees.",
)


def _section_of(text: str, heading: str) -> str:
    """The region ``heading`` owns: from that line to the next `## ` heading at a line start."""
    match = re.search(rf"^{re.escape(heading)}$", text, re.MULTILINE)
    if match is None:
        return ""
    rest = text[match.end():]
    end = re.search(r"^## ", rest, re.MULTILINE)
    return rest if end is None else rest[: end.start()]


def _missing_terms(text: str, terms: tuple[str, ...]) -> list[str]:
    """The terms this text does not carry. Empty means the rule is stated."""
    return [term for term in terms if term not in text]


def _h2_headings(text: str) -> list[str]:
    """Every `## ` heading line in the text, in order."""
    return re.findall(r"^## .*$", text, re.MULTILINE)


def _render_system_prompt() -> str:
    """The prompt a session receives, rendered by the daemon's own environment.

    `_get_jinja_env` is what `_build_system_prompt` uses — a fresh `jinja2.Environment` could differ
    in `trim_blocks` / `lstrip_blocks` or in the loader path, and the prompt under test would then
    be a prompt nobody receives. The context is deliberately minimal: the bullets sit outside every
    conditional, so no context key can remove them.
    """
    from emrg.server.daemon import _get_jinja_env  # noqa: PLC0415

    return _get_jinja_env().get_template("system.j2").render(
        os_name="test", config_dir="/nonexistent"
    )


def test_the_shared_prompt_states_the_ordering() -> None:
    """The source leg: does the artifact that ships state it?"""
    text = SYSTEM_PROMPT.read_text(encoding="utf-8")
    block = _section_of(text, HABITS_SECTION)
    assert block, f"`system.j2` must carry the {HABITS_SECTION!r} section"
    missing = _missing_terms(block, RULE_TERMS)
    assert not missing, (
        "the plan rule must live as its two bullets of `## How you work` — write the plan first, "
        f"and let the host decide before it runs; missing: {missing}"
    )
    for term in RULE_TERMS:
        assert text.count(term) == 1, (
            f"the rule must be stated once; found {text.count(term)} copies of {term[:40]!r} — a "
            "duplication costs prompt and leaves two copies free to drift apart"
        )
    assert DELETED_SECTION not in text, (
        f"{DELETED_SECTION!r} is back: the host deleted that section and restated the rule as two "
        "bullets, so a returning section is a second carrier of one rule"
    )


def test_the_rendered_prompt_carries_the_ordering_verbatim() -> None:
    """The artifact the reader gets, measured where `system.j2` is a *template*.

    Reading the file answers "is the rule in `system.j2`?" — one level short of this file's
    question, "is it in the prompt a session runs under?". The comparison is each bullet verbatim: a
    Jinja construct that wrapped or reflowed it would leave every word in the file while changing
    what the reader is told.
    """
    rendered = _render_system_prompt()
    missing = _missing_terms(_section_of(rendered, HABITS_SECTION), RULE_TERMS)
    assert not missing, f"the rendered section is missing terms: {missing}"
    assert DELETED_SECTION not in rendered, "the render carries a section the template no longer has"


def test_the_rule_names_no_number() -> None:
    """A duration is a measurement, and the prefix carries none."""
    block = _section_of(SYSTEM_PROMPT.read_text(encoding="utf-8"), HABITS_SECTION)
    assert block, "no section to read"
    assert not re.search(r"[0-9]", block), (
        "`## How you work` carries a literal number: a duration in the prefix is a measurement "
        "living away from the record that made it "
        "(`tests/test_system_prompt_structure.py` pins the count at zero)"
    )


def test_the_scan_reports_absence() -> None:
    """The instrument's control: text without the rule must read as missing.

    A check that reports the healthy answer whatever it is given is not a check. This feeds the
    extractors a prompt with no such section and requires the absence to be visible, then a partial
    section and requires exactly the missing bullet to be named.
    """
    sample = "# A prompt with no plan rule\n\n- Must push\n"
    assert _section_of(sample, HABITS_SECTION) == ""
    assert _missing_terms(sample, RULE_TERMS) == list(RULE_TERMS)
    partial = f"{HABITS_SECTION}\n\n{RULE_TERMS[0]}\n"
    assert RULE_TERMS[0] not in _missing_terms(partial, RULE_TERMS)
    assert _missing_terms(partial, RULE_TERMS) == [RULE_TERMS[1]]
    assert HABITS_SECTION not in _h2_headings(sample)
