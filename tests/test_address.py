"""Addresses: one grammar, three kinds, and a refusal that names the place it went wrong.

An address is the one string with which one session names another, or names a group, or
names the host. The grammar is ``<kind>:<user_id>[/<segment>…]@emrg`` and the kind fixes
how many segments follow it, so every refusal here is about which field of the string is
wrong — a sender that has to guess at its own mistake has to guess at the fix too.
"""

from __future__ import annotations

import base64
import json

import pytest

from emrg.address import (
    SUFFIX,
    Address,
    AddressError,
    decode_address,
    group_address,
    host_address,
    session_address,
)

HOST = "52026"
GROUP_ID = "g_270102_1003_a1b2c3d4"
MID = "m_261228_2242_e01e006a"
AID = "a_261224_1003_9e27b730"
SID = "emrg-task"


def test_the_three_kinds_are_the_three_shapes_the_design_prints():
    assert host_address(HOST) == f"host:{HOST}@emrg"
    assert group_address(HOST, GROUP_ID) == f"group:{HOST}/{GROUP_ID}@emrg"
    assert session_address(HOST, MID, AID, SID) == f"session:{HOST}/{MID}/{AID}/{SID}@emrg"


def test_each_kind_round_trips_and_says_which_kind_it_is():
    host = decode_address(host_address(HOST))
    assert (host.kind, host.user_id) == ("host", HOST)
    assert host.is_host and not host.is_group and not host.is_session

    group = decode_address(group_address(HOST, GROUP_ID))
    assert (group.kind, group.user_id, group.group_id) == ("group", HOST, GROUP_ID)
    assert group.is_group and not group.is_host

    session = decode_address(session_address(HOST, MID, AID, SID))
    assert (session.kind, session.user_id, session.mid, session.aid, session.sid) == (
        "session", HOST, MID, AID, SID,
    )
    assert session.is_session and not session.is_group
    # An address decoded and encoded again is the same string: nothing is lost on the way.
    for text in (
        host_address(HOST),
        group_address(HOST, GROUP_ID),
        session_address(HOST, MID, AID, SID),
    ):
        assert decode_address(text).encode() == text


def test_whitespace_around_an_address_is_not_part_of_it():
    text = session_address(HOST, MID, AID, SID)
    assert decode_address(f"  {text}\n") == decode_address(text)


def test_a_string_without_the_suffix_is_refused():
    with pytest.raises(AddressError) as excinfo:
        decode_address(f"host:{HOST}")
    assert SUFFIX in str(excinfo.value)
    # The suffix is lower case and nothing else: a shouted one names no address.
    with pytest.raises(AddressError):
        decode_address(f"host:{HOST}@EMRG")


def test_a_kind_this_build_does_not_know_is_refused():
    with pytest.raises(AddressError) as excinfo:
        decode_address(f"robot:{HOST}@emrg")
    message = str(excinfo.value)
    assert "robot" in message
    # The refusal names the kinds that would have worked.
    assert "host" in message and "group" in message and "session" in message


def test_the_segment_count_is_fixed_by_the_kind():
    for text in (
        f"host:{HOST}/m_1@emrg",          # a host carries one segment
        f"group:{HOST}@emrg",             # a group carries two
        f"group:{HOST}/g_1/extra@emrg",
        f"session:{HOST}/{MID}/{AID}@emrg",
        f"session:{HOST}/{MID}/{AID}/{SID}/extra@emrg",
    ):
        with pytest.raises(AddressError) as excinfo:
            decode_address(text)
        assert "segment" in str(excinfo.value), f"{text} → {excinfo.value}"


def test_a_segment_never_holds_a_separator_or_a_space():
    for text in (
        f"host:{HOST}x y@emrg",
        f"group:{HOST}/g_1:2@emrg",
        f"host:a@b@emrg",
    ):
        with pytest.raises(AddressError):
            decode_address(text)
    # An empty segment is a segment with nothing in it, and says so at its own position.
    with pytest.raises(AddressError) as excinfo:
        decode_address(f"group:{HOST}//g_1@emrg")
    assert "3" in str(excinfo.value) or "empty" in str(excinfo.value)


def test_the_base64_form_is_no_longer_an_address():
    blob = base64.urlsafe_b64encode(
        json.dumps({"user_id": HOST, "mid": MID, "aid": AID, "sid": SID},
                   separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    with pytest.raises(AddressError):
        decode_address(blob + SUFFIX)
    # A JSON payload is not one either: only the three kinds are addresses.
    with pytest.raises(AddressError):
        decode_address('{"user_id":"%s"}' % HOST)


def test_an_address_is_a_value_and_compares_by_its_fields():
    assert decode_address(host_address(HOST)) == Address(kind="host", user_id=HOST)
    assert decode_address(host_address(HOST)) != decode_address(host_address("7"))
