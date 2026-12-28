"""The ios-app template must say a screen's controls carry its explanation, not a sentence beside them.

Why this file exists
--------------------
`emrg/server/ios_app_prompt.md` §3.2 settles that a static mockup of the screens comes before
implementation and lists what the mockup has to carry — every requirement visible somewhere, the
core effect on a screen of its own, one concept per screen, the user's own vocabulary. It said
nothing about the sentences a screen writes around its controls, so a mockup could satisfy every
requirement it names and still surround each control with a line saying how to use it, what
pressing it will cause, and that nothing is lost.

What is asserted
----------------
Three properties of §3.2, each a verbatim substring of the shipped wording:

1. **a control explains itself** — the label, the count, the distance, the position, the empty state
   and the button's name are what tell a reader what is here, what it does and where pressing it
   leads, and that is what information scent means;
2. **the deletion test** — a line the reader would not need to know whether to open this or press
   that is removed, and a consequence that has to be seen goes into the button's own name rather
   than into a hint below the control;
3. **what stays** — the state as it stands, a button's name, an error, the terms a confirmation
   states and an accessibility label.

The last leg is the control: the same extractor over a section without the rule must read as missing
it, so the instrument is known to be reading the text it was given.

Named limit
-----------
This pins that the template states the rule. It cannot read a future mockup and judge whether a
given sentence was needed; what it keeps true is that the round was told which question to ask.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "emrg" / "server" / "ios_app_prompt.md"

#: The subsection that owns the mockup and its copy.
DESIGN_HEADING = "#### 3.2 The design is agreed before the code"

#: The sentences the rule depends on, each a verbatim substring of the shipped wording.
REQUIRED = (
    "A control explains itself",                                     # the rule itself
    "information scent",                                             # its name
    "does the reader still know whether to open this",               # the deletion test
    "into the button's own name",                                    # where a consequence goes
    "an accessibility label",                                        # what stays
)


def _section(text: str, heading: str) -> str:
    """The region `heading` owns: from that line to the next heading of the same or a higher level.

    Returns ``""`` when the heading is absent, so a missing subsection reads as a failure to measure
    rather than as an empty block that passes.
    """
    match = re.search(rf"^{re.escape(heading)}$", text, re.MULTILINE)
    if match is None:
        return ""
    rest = text[match.end():]
    end = re.search(r"^#{1,4} ", rest, re.MULTILINE)
    return rest if end is None else rest[: end.start()]


def _missing(text: str, terms: tuple[str, ...]) -> list[str]:
    """The terms this text does not carry. Empty means the rule is stated."""
    return [term for term in terms if term not in text]


def test_the_design_section_carries_the_copy_rule() -> None:
    section = _section(TEMPLATE.read_text(encoding="utf-8"), DESIGN_HEADING)
    assert section, (
        f"the template must carry {DESIGN_HEADING!r}; it is the subsection that owns the mockup, "
        "and the rule about the sentences around a control has nowhere else to live"
    )
    missing = _missing(section, REQUIRED)
    assert not missing, (
        "§3.2 must state that a control explains itself, the deletion test, and what stays; "
        f"missing: {missing}"
    )


def test_the_rule_is_stated_once() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert text.count("A control explains itself") == 1, (
        "the rule must be stated once; a second copy is free to drift from this one"
    )


def test_the_rule_sits_beside_the_mockup_it_governs() -> None:
    """The copy rule governs the mockup's sentences, so it lives where the mockup is required."""
    section = _section(TEMPLATE.read_text(encoding="utf-8"), DESIGN_HEADING)
    assert "comes before implementation" in section, (
        "§3.2 must keep the mockup requirement this rule governs — a static mockup of the screens "
        "comes before implementation; without it the copy rule is an orphan instruction"
    )


def test_the_instrument_reports_absence() -> None:
    """The control: a section without the rule must read as missing, not as healthy."""
    sample = f"{DESIGN_HEADING}\n\n- A static mockup of the screens comes before implementation.\n"
    section = _section(sample, DESIGN_HEADING)
    assert section, "the extractor must find a section that is present"
    assert _missing(section, REQUIRED) == list(REQUIRED), (
        "a section carrying none of the sentences must report every one of them missing"
    )
    assert _section("#### 3.3 Another section\n\n- text\n", DESIGN_HEADING) == ""
