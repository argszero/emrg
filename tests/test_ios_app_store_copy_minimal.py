"""The ios-app template must ask for the least store-page copy, written to survive a reviewer's reading.

Why this file exists
--------------------
`emrg/server/ios_app_prompt.md` §5.2 settles what each field the store page publishes is for — the
description says what the thing is for, the promotional text why install it now, the subtitle
compresses that into the line a search result shows — and that a change to the shape of the build
moves every field that describes it. It said nothing about how much copy to write, so a round could
fill every field and still have written its keywords in a sentence, a subtitle that repeats the
title, and release notes that describe the build at length. Each of those is text a reviewer reads,
and the words a rejection turns on are exactly the ones a long field invites.

What is asserted
----------------
Four properties of §5.2, each a verbatim substring of the shipped wording:

1. **the rule** — write the least copy the page can carry, and read it as a reviewer would;
2. **the four field limits** — keywords of two or three words, a subtitle dropped when it says
   nothing the title does not, promotional text left empty when it would repeat the description,
   release notes of one sentence;
3. **the sensitive word** — a word a reviewer could read as sensitive is not written at all;
4. **the released version** — the store page of a version already `READY_FOR_SALE` is never edited.

The last leg is the control: the same extractor over a section without the rule must read as missing
it, so the instrument is known to be reading the text it was given.

Named limit
-----------
This pins that the template states the rule. It cannot read a store page and judge whether a given
word was worth writing; what it keeps true is that the round was told how little to write and which
text is never touched.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "emrg" / "server" / "ios_app_prompt.md"

#: The subsection that owns the store page and the fields it publishes.
STORE_HEADING = "#### 5.2 The store page is where a small app is found"

#: The sentences the rule depends on, each a verbatim substring of the shipped wording.
REQUIRED = (
    "Write the least copy the page can carry",                       # the rule itself
    "two or three words",                                            # keywords
    "the subtitle is dropped when it says nothing the title does not",  # subtitle
    "stays empty when it would repeat the description",              # promotional text
    "the release notes are one sentence",                            # release notes
    "A word a reviewer could read as sensitive is not written",      # the risk
    "`READY_FOR_SALE`",                                              # never edit a released version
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


def test_the_store_section_carries_the_minimal_copy_rule() -> None:
    section = _section(TEMPLATE.read_text(encoding="utf-8"), STORE_HEADING)
    assert section, (
        f"the template must carry {STORE_HEADING!r}; it is the subsection that owns the store page, "
        "and the rule about how little to write there has nowhere else to live"
    )
    missing = _missing(section, REQUIRED)
    assert not missing, (
        "§5.2 must state the least-copy rule, the four field limits, the sensitive word and the "
        f"released version; missing: {missing}"
    )


def test_the_rule_is_stated_once() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert text.count("Write the least copy the page can carry") == 1, (
        "the rule must be stated once; a second copy is free to drift from this one"
    )


def test_the_rule_sits_beside_the_field_rule_it_governs() -> None:
    """The least-copy rule limits the fields §5.2 assigns a job to, so it lives beside them."""
    section = _section(TEMPLATE.read_text(encoding="utf-8"), STORE_HEADING)
    assert "Each field the page publishes has one job" in section, (
        "§5.2 must keep the paragraph that gives each field its job — the limits are about the "
        "same fields, and without it they are an orphan instruction"
    )


def test_the_instrument_reports_absence() -> None:
    """The control: a section without the rule must read as missing, not as healthy."""
    sample = f"{STORE_HEADING}\n\n- Each field the page publishes has one job.\n"
    section = _section(sample, STORE_HEADING)
    assert section, "the extractor must find a section that is present"
    assert _missing(section, REQUIRED) == list(REQUIRED), (
        "a section carrying none of the sentences must report every one of them missing"
    )
    assert _section("#### 5.3 Another section\n\n- text\n", STORE_HEADING) == ""
