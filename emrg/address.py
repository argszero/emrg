"""Addresses: ``<kind>:<user_id>[/<segment>…]@emrg``, one grammar for three kinds.

An address is the one string with which one session names another, or names a group, or
names the host. It used to be ``base64({"user_id","mid","aid","sid"})@emrg``: nobody could
read it and nobody could type it. Now the same fields are simply joined with slashes.

    host:52026@emrg
    group:52026/g_270102_1003_a1b2c3d4@emrg
    session:52026/m_261228_2242_e01e006a/a_261224_1003_9e27b730/emrg-task@emrg

The kind fixes how many segments follow it, so a string either names one thing exactly or
is refused naming the place it went wrong. Every segment is an id that already has this
shape — none of them was renamed to fit an address.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The suffix every address carries, lower case and nothing else.
SUFFIX = "@emrg"

#: The three kinds, and how many segments each one carries after the kind.
HOST = "host"
GROUP = "group"
SESSION = "session"
SEGMENTS = {HOST: 1, GROUP: 2, SESSION: 4}

#: Same, as the sentence an error prints.
SHAPE = {
    HOST: "host:<user_id>@emrg",
    GROUP: "group:<user_id>/<group_id>@emrg",
    SESSION: "session:<user_id>/<mid>/<aid>/<sid>@emrg",
}


class AddressError(ValueError):
    """A string that is not an address, and why."""


@dataclass(frozen=True)
class Address:
    """One decoded address.

    ``kind`` says which of the three it is; the segments it does not carry stay empty.
    """

    kind: str
    user_id: str
    group_id: str = ""
    mid: str = ""
    aid: str = ""
    sid: str = ""

    @property
    def is_host(self) -> bool:
        """True for ``host:<user_id>@emrg`` — the host has no inbox, it is a sender only."""
        return self.kind == HOST

    @property
    def is_group(self) -> bool:
        """True for ``group:<user_id>/<group_id>@emrg``."""
        return self.kind == GROUP

    @property
    def is_session(self) -> bool:
        """True for the four-segment session address."""
        return self.kind == SESSION

    def segments(self) -> tuple[str, ...]:
        """The segments this address carries, in address order, without the kind."""
        if self.kind == HOST:
            return (self.user_id,)
        if self.kind == GROUP:
            return (self.user_id, self.group_id)
        return (self.user_id, self.mid, self.aid, self.sid)

    def encode(self) -> str:
        return f"{self.kind}:{'/'.join(self.segments())}{SUFFIX}"

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.encode()


def _check_segment(segment: str, index: int, text: str) -> None:
    """One segment, checked: never empty, and never carrying a character that would join
    it to something else."""
    if not segment:
        raise AddressError(f"{text!r} is not an address: segment {index + 1} is empty")
    for char in segment:
        if char in "/:@":
            raise AddressError(
                f"{text!r} is not an address: segment {index + 1} holds {char!r}"
            )
        if char.isspace():
            raise AddressError(
                f"{text!r} is not an address: segment {index + 1} holds a space"
            )


def decode_address(text: str) -> Address:
    """Parse one address, or raise :class:`AddressError` saying what is wrong."""
    if not isinstance(text, str):
        raise AddressError(f"{text!r} is not an address: it is not a string")
    raw = text.strip()
    if not raw.endswith(SUFFIX):
        raise AddressError(f"{text!r} is not an address: it does not end with {SUFFIX}")
    body = raw[: -len(SUFFIX)]
    if not body:
        raise AddressError(f"{text!r} is not an address: nothing before {SUFFIX}")
    if ":" not in body:
        raise AddressError(
            f"{text!r} is not an address: it names no kind; the kinds are "
            + ", ".join(SHAPE)
        )
    kind, rest = body.split(":", 1)
    if kind not in SEGMENTS:
        raise AddressError(
            f"{text!r} is not an address: {kind!r} is not a kind; the kinds are "
            + ", ".join(SHAPE)
        )
    parts = rest.split("/")
    wanted = SEGMENTS[kind]
    if len(parts) != wanted:
        raise AddressError(
            f"{text!r} is not an address: a {kind} address has {wanted} segment(s) — "
            f"{SHAPE[kind]} — and this one has {len(parts)}"
        )
    for index, part in enumerate(parts):
        _check_segment(part, index, text)
    if kind == HOST:
        return Address(kind=kind, user_id=parts[0])
    if kind == GROUP:
        return Address(kind=kind, user_id=parts[0], group_id=parts[1])
    return Address(
        kind=kind, user_id=parts[0], mid=parts[1], aid=parts[2], sid=parts[3],
    )


def host_address(user_id: str) -> str:
    """The address of the host of one account — a sender address only."""
    return Address(kind=HOST, user_id=user_id).encode()


def group_address(user_id: str, group_id: str) -> str:
    """The address of one group: the account it belongs to, and its id."""
    return Address(kind=GROUP, user_id=user_id, group_id=group_id).encode()


def session_address(user_id: str, mid: str, aid: str, sid: str) -> str:
    """The address of one session."""
    return Address(kind=SESSION, user_id=user_id, mid=mid, aid=aid, sid=sid).encode()
