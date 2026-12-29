"""Session addresses: four fields in base64, a lower-case ``@emrg``, and nothing else.

An address is the one string with which one session names another across accounts and
machines, so every rule here is a rule about what a bad string must be refused for: a
missing field, an unknown key, or a suffix spelled in capitals (the daemon would decode
none of them, and a refusal that does not say which is a refusal the sender has to guess
at).

The host's own address is the one exception to the four keys: it carries ``user_id``
only, because the host has no inbox and is a sender only.
"""

from __future__ import annotations

import base64
import json

import pytest

from emrg.address import (
    HOST_KEYS,
    SESSION_KEYS,
    SUFFIX,
    Address,
    AddressError,
    address_text,
    decode_address,
    host_address,
    session_address,
)

FOUR = {"user_id": "u_1", "mid": "m_1", "aid": "a_1", "sid": "s_1"}


def _blob(payload) -> str:
    """An address-shaped string carrying `payload` as its JSON body."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") + SUFFIX


def _payload(text: str) -> dict:
    """The JSON body an address carries, decoded independently of the code under test."""
    body = text[: -len(SUFFIX)]
    padded = body + "=" * (-len(body) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))


# ── the round trip ────────────────────────────────────────────────────────


def test_a_session_address_round_trips():
    text = session_address(**FOUR)

    addr = decode_address(text)

    assert addr == Address(**FOUR)
    assert addr.is_host is False
    assert addr.encode() == text, "decoding and re-encoding moved the address"
    assert text.endswith(SUFFIX)


def test_the_json_holds_exactly_the_four_keys():
    assert _payload(session_address(**FOUR)) == FOUR
    assert set(_payload(session_address(**FOUR))) <= set(SESSION_KEYS)


def test_the_carrier_can_sit_inside_a_sentence():
    """A model quotes the address in prose; the whitespace around it is not part of it."""
    text = session_address(**FOUR)

    assert decode_address(f"  {text}\n") == Address(**FOUR)


@pytest.mark.parametrize("sid", ["s", "s_1", "s_1234567890", "a much longer session id"])
def test_an_address_survives_any_payload_length(sid):
    """The base64 blob is unpadded, so the padding is restored on the way back in."""
    assert decode_address(session_address("u_1", "m_1", "a_1", sid)).sid == sid


# ── the suffix ────────────────────────────────────────────────────────────


def test_an_uppercase_suffix_is_refused():
    """Only ``@emrg`` is the suffix; a capitalised spelling names no session."""
    text = session_address(**FOUR)
    shouted = text[: -len(SUFFIX)] + "@EMRG"

    with pytest.raises(AddressError) as excinfo:
        decode_address(shouted)

    assert "@emrg" in str(excinfo.value), (
        "the refusal must name the suffix that is accepted, or the sender cannot tell "
        f"which half of the address was wrong: {excinfo.value}"
    )


@pytest.mark.parametrize("text", ["", "not-an-address", "u_1", "eyJ1c2VyX2lkIjoidTEifQ", "@emrg"])
def test_a_string_that_is_not_an_address_is_refused(text):
    with pytest.raises(AddressError):
        decode_address(text)


# ── the keys ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", ["extra", "sid_", "user"])
def test_an_unknown_key_is_refused_and_the_four_are_named(key):
    """The refusal names the four keys, so the sender knows what the payload may hold."""
    with pytest.raises(AddressError) as excinfo:
        decode_address(_blob({**FOUR, key: "x"}))

    message = str(excinfo.value)
    assert key in message, f"the refusal does not name the offending key: {message}"
    for known in SESSION_KEYS:
        assert known in message, (
            f"the refusal does not name {known!r}, so a reader cannot learn the shape "
            f"an address has: {message}"
        )


@pytest.mark.parametrize("missing", list(SESSION_KEYS))
def test_an_address_missing_a_field_is_refused_and_named(missing):
    payload = {key: value for key, value in FOUR.items() if key != missing}

    with pytest.raises(AddressError) as excinfo:
        decode_address(_blob(payload))

    assert missing in str(excinfo.value)


def test_a_payload_that_is_not_an_object_is_refused():
    with pytest.raises(AddressError):
        decode_address(_blob(["u_1", "m_1", "a_1", "s_1"]))


def test_a_body_that_is_not_json_is_refused():
    raw = base64.urlsafe_b64encode(b"hello there").decode("ascii").rstrip("=")

    with pytest.raises(AddressError):
        decode_address(raw + SUFFIX)


# ── the host's own address ────────────────────────────────────────────────


def test_the_host_address_carries_the_user_id_only():
    text = host_address("u_1")

    assert _payload(text) == {"user_id": "u_1"}
    assert set(_payload(text)) <= set(HOST_KEYS)
    addr = decode_address(text)
    assert addr == Address(user_id="u_1")
    assert addr.is_host is True


def test_an_address_with_no_sid_is_the_host_and_not_a_session():
    """One fact, one spelling: ``mid``/``aid``/``sid`` all empty means the host."""
    assert Address(user_id="u_1").encode() == host_address("u_1")
    assert decode_address(host_address("u_1")).encode() == host_address("u_1")


def test_a_session_address_is_never_the_hosts():
    assert decode_address(session_address(**FOUR)).is_host is False


def test_an_empty_user_id_is_refused():
    with pytest.raises(AddressError):
        decode_address(_blob({**FOUR, "user_id": "  "}))


def test_str_of_an_address_is_its_encoding():
    addr = Address(**FOUR)

    assert str(addr) == addr.encode() == session_address(**FOUR)


# ── the payload text an address carries ──────────────────────────────────


def _body(text: str) -> str:
    """The JSON text an address's base64 holds, read independently of the code."""
    payload = text[: -len(SUFFIX)]
    padded = payload + "=" * (-len(payload) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def test_address_text_is_the_payload_verbatim():
    text = session_address(**FOUR)

    assert address_text(text) == _body(text)
    assert json.loads(address_text(text)) == FOUR


def test_a_host_address_decodes_to_its_payload_too():
    assert address_text(host_address("u_1")) == '{"user_id":"u_1"}'


def test_a_string_that_is_no_address_comes_back_unchanged():
    assert address_text("s_source") == "s_source"


def test_the_decoded_text_addresses_the_session_again():
    text = session_address(**FOUR)

    assert decode_address(address_text(text)) == decode_address(text)
