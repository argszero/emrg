"""Session addresses: ``base64({"user_id","mid","aid","sid"})@emrg``.

A session's address names the account, the machine, the agent and the session. All four
must match for the address to point at a session. A host's own address carries only
``user_id``: the host has no inbox, and is a sender only.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass

#: The suffix every address carries, lower case and nothing else.
SUFFIX = "@emrg"

#: The four keys a session address holds, in the order they are documented.
SESSION_KEYS = ("user_id", "mid", "aid", "sid")

#: The one key a host address holds.
HOST_KEYS = ("user_id",)


class AddressError(ValueError):
    """A string that is not a session address, and why."""


@dataclass(frozen=True)
class Address:
    """One decoded address. ``mid``/``aid``/``sid`` empty means the host itself."""

    user_id: str
    mid: str = ""
    aid: str = ""
    sid: str = ""

    @property
    def is_host(self) -> bool:
        """True for ``base64({"user_id":…})@emrg`` — the host's own sender address."""
        return not (self.mid or self.aid or self.sid)

    def encode(self) -> str:
        data = {"user_id": self.user_id}
        if not self.is_host:
            data["mid"], data["aid"], data["sid"] = self.mid, self.aid, self.sid
        blob = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=") + SUFFIX

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.encode()


def _from_payload(data, text: str) -> Address:
    """One decoded payload, checked: the four keys, or the host's one."""
    if not isinstance(data, dict):
        raise AddressError(f"{text!r} is not an address: it holds {type(data).__name__}, not an object")
    known = ", ".join(SESSION_KEYS)
    extra = [key for key in data if key not in SESSION_KEYS]
    if extra:
        raise AddressError(
            f"{text!r} is not an address: unknown key(s) {', '.join(map(str, extra))}; "
            f"the four keys are {known}"
        )
    user_id = data.get("user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise AddressError(f"{text!r} is not an address: it names no user_id")
    if set(data) == set(HOST_KEYS):
        return Address(user_id=user_id)
    missing = [key for key in SESSION_KEYS if not isinstance(data.get(key), str) or not data.get(key).strip()]
    if missing:
        raise AddressError(
            f"{text!r} is not an address: missing {', '.join(missing)}; "
            f"a session address has the four keys {known}"
        )
    return Address(
        user_id=user_id, mid=data["mid"], aid=data["aid"], sid=data["sid"],
    )


def decode_address(text: str) -> Address:
    """Parse one address, or raise :class:`AddressError` saying what is wrong.

    The payload text an address carries — what ``address_text`` answers — is an
    address too, so a reader can hand the decoded form straight back.
    """
    raw = str(text or "").strip()
    if raw.startswith("{"):
        try:
            return _from_payload(json.loads(raw), text)
        except ValueError as exc:
            raise AddressError(f"{text!r} is not an address: {exc}") from exc
    if not isinstance(text, str) or not raw.endswith(SUFFIX):
        raise AddressError(f"{text!r} is not an address: it does not end with {SUFFIX}")
    body = raw[: -len(SUFFIX)]
    if not body:
        raise AddressError(f"{text!r} is not an address: nothing before {SUFFIX}")
    padded = body + "=" * (-len(body) % 4)
    try:
        blob = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise AddressError(f"{text!r} is not an address: {exc}") from exc
    try:
        data = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AddressError(f"{text!r} is not an address: {exc}") from exc
    return _from_payload(data, text)


def address_text(text: str) -> str:
    """The payload an address carries, decoded to text — or ``text`` unchanged.

    A reader sees ``{"user_id":…,"mid":…,"aid":…,"sid":…}`` instead of the base64 blob.
    The payload comes back exactly as the address holds it, never re-serialised, so no
    field is dropped or reordered; :func:`decode_address` takes that text back.
    """
    raw = str(text or "").strip()
    try:
        decode_address(raw)
    except AddressError:
        return str(text or "")
    if not raw.endswith(SUFFIX):
        return raw
    body = raw[: -len(SUFFIX)]
    padded = body + "=" * (-len(body) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def session_address(user_id: str, mid: str, aid: str, sid: str) -> str:
    """The address of one session."""
    return Address(user_id=user_id, mid=mid, aid=aid, sid=sid).encode()


def host_address(user_id: str) -> str:
    """The address of the host of one account — a sender address only."""
    return Address(user_id=user_id).encode()
