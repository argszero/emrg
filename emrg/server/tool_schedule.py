"""Tool-call batching — ``batch_num``, the one scheduling parameter every tool carries.

The model numbers the calls it wants to run together; the daemon runs the
lowest number first, waits for that batch, and then the next. A call with no
number runs after every numbered batch, one at a time, in the order the model
wrote it.

Nothing here judges whether two calls are *safe* to run side by side: a tool
carries no such flag, so the model's number is the whole decision (the host
asked for exactly that on 2026-12-15).
"""

from __future__ import annotations

from typing import Any, Iterable

BATCH_NUM_PARAM = "batch_num"

BATCH_NUM_SCHEMA: dict[str, Any] = {
    "type": "integer",
    "description": (
        "Which parallel batch this call belongs to. Calls with the same number "
        "run together; number the batches 1, 2, 3 … with no gaps, and a batch "
        "waits for every lower one. Omit it to run this call after all numbered "
        "batches, one at a time, in the order written."
    ),
}


def batch_number(args: Any) -> int | None:
    """The call's batch number, or ``None`` when it named none this can read.

    An integer, or a string spelling one, counts; anything else — absent, null,
    a word, a boolean — is "no number", and the call joins the un-numbered tail
    rather than failing the round. A number below 1 is no number either: the
    prompt tells the model to start at 1, and the runtime does not invent a
    batch -1.
    """
    if not isinstance(args, dict):
        return None
    raw = args.get(BATCH_NUM_PARAM)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        number = raw
    elif isinstance(raw, str) and raw.strip().lstrip("+").isdigit():
        number = int(raw.strip())
    else:
        return None
    return number if number >= 1 else None


def plan_batches(calls: Iterable[tuple[int, Any]]) -> list[list[int]]:
    """Group call indexes into the batches they run in, lowest number first.

    :param calls: ``(index, args)`` pairs — the index is what comes back, so a
        caller can put results back where the model wrote them.
    :returns: one list of indexes per batch, ascending by batch number. Gaps in
        the numbering are fine (1, 3, 7 runs as three batches). Un-numbered
        calls keep their written order and come last, each alone: nothing but
        the model's own number makes two calls concurrent.
    """
    numbered: dict[int, list[int]] = {}
    unnumbered: list[list[int]] = []
    for index, args in calls:
        number = batch_number(args)
        if number is None:
            unnumbered.append([index])
        else:
            numbered.setdefault(number, []).append(index)
    return [numbered[n] for n in sorted(numbered)] + unnumbered
