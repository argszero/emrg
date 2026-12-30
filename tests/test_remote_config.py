"""Tests for emrg.server.remote_config — the daemon's configuration-service client.

Every test runs against `httpx.MockTransport`, so none opens a socket and none needs a
service. That is why the client takes an injected `httpx.Client`: reaching a real endpoint
is not a test.

The contract under test (design 2026-12-12): the service holds named profiles, each a whole
TOML document; this machine keeps ``auth.json`` and the parsed configuration in memory. A
write names the keys it changes and **carries no revision** — whoever writes last wins — so
no conditional write and no conflict path appears here. A ``rev`` travels in every reply for
one purpose: the log line that says which revision was applied.
"""

import json
import os
import re
import stat
import time
from pathlib import Path

import httpx
import pytest

from emrg.memory import NotARegularFile
from emrg.server import remote_config as rc

BODY = '[llm]\nmodel = "m"\n'


def client_for(handler) -> httpx.Client:
    """A client whose every request the given handler answers, and nothing else."""
    return httpx.Client(transport=httpx.MockTransport(handler))


def auth(**overrides) -> rc.AuthRecord:
    fields = {"token": "tok-1", "machine_id": "machine-1", "login": "me"}
    fields.update(overrides)
    return rc.AuthRecord(**fields)


def config_reply(body: str = BODY, *, name: str = "work", rev: int = 3, active=True) -> dict:
    """One ``GET /config`` answer: every profile, and this machine's selection."""
    return {
        "profiles": [{"name": name, "body": body, "rev": rev, "updated_at": "2026-12-01T00:00:00Z"}],
        "active": {"name": name, "rev": rev} if active else None,
    }


# --------------------------------------------------------------------------- reading


def test_fetch_asks_the_documented_address_and_answers_every_profile():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=config_reply())

    got = rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert got == rc.ConfigSnapshot(profiles=(rc.Profile(name="work", body=BODY, rev=3),), active="work")
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/config"
    assert seen[0].method == "GET"
    assert seen[0].headers["authorization"] == "Bearer tok-1"
    assert seen[0].headers[rc.MACHINE_HEADER] == "machine-1"


def test_a_machine_that_selected_nothing_answers_none():
    handler = lambda request: httpx.Response(200, json=config_reply(active=False))

    got = rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert got.active is None
    assert got.active_profile is None, "nothing selected is the picker, never an invented default"


def test_a_selected_name_that_is_not_in_the_list_has_no_profile():
    handler = lambda request: httpx.Response(
        200, json={"profiles": [{"name": "other", "body": BODY, "rev": 1}], "active": {"name": "gone"}}
    )

    got = rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert got.active == "gone"
    assert got.active_profile is None


def test_the_read_refuses_a_key_file_that_names_no_machine():
    """The read answers "which profile does *this* machine use", so the id is required."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=config_reply())

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(machine_id=""), client=client_for(handler)).fetch()

    assert caught.value.kind == "bad_token_file"
    assert calls == []


def test_a_refused_token_is_its_own_kind():
    handler = lambda request: httpx.Response(401, json={"error": "invalid token"})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert caught.value.kind == "unauthorized"
    assert caught.value.status == 401


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"profiles": {}},
        {"profiles": [{}]},
        {"profiles": [{"name": "a", "body": "x"}]},
        {"profiles": [{"name": "a", "body": "x", "rev": True}]},
        {"profiles": [{"name": "a", "body": "x", "rev": "3"}]},
        {"profiles": [], "active": "work"},
    ],
)
def test_a_reply_this_side_cannot_use_is_not_a_snapshot(body):
    """Including ``rev: true`` — an ``int`` in Python, and a number no service minted."""
    handler = lambda request: httpx.Response(200, json=body)

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert caught.value.kind == "bad_response"


def test_a_reply_that_is_not_json_is_named_rather_than_crashing():
    handler = lambda request: httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert caught.value.kind == "bad_response"
    assert "GET /config" in caught.value.detail


# --------------------------------------------------------------------------- writing


def test_a_patch_names_the_keys_it_changes_and_carries_no_revision():
    """The everyday write. The property it must keep: nothing unnamed travels, and the
    service refuses nothing — no `if_rev`, so whoever writes last wins."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    rev = rc.RemoteConfig(auth(), client=client_for(handler)).patch_profile(
        "work", set_paths={"llm.max_tokens": 900}, unset=["llm.temperature"]
    )

    assert rev == 5
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/config/profile/work"
    assert seen[0].method == "PATCH"
    payload = json.loads(seen[0].content)
    assert payload == {"set": {"llm.max_tokens": 900}, "unset": ["llm.temperature"]}
    assert "if_rev" not in payload and "rev" not in payload


def test_a_patch_answers_a_revision_produced_by_the_write():
    """A success without an integer revision is a reply this side cannot log."""
    handler = lambda request: httpx.Response(200, json={"rev": "5"})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).patch_profile(
            "work", set_paths={"llm.max_tokens": 900}
        )

    assert caught.value.kind == "bad_response"


@pytest.mark.parametrize(
    "status,kind", [(404, "not_found"), (413, "too_large"), (400, "bad_request")]
)
def test_each_patch_refusal_is_its_own_kind(status, kind):
    handler = lambda request: httpx.Response(status, text="no")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).patch_profile(
            "work", set_paths={"llm.max_tokens": 900}
        )

    assert caught.value.kind == kind
    assert caught.value.status == status


def test_a_whole_document_write_answers_the_new_revision():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 2})

    rev = rc.RemoteConfig(auth(), client=client_for(handler)).put_profile("work", "x = 1\n")

    assert rev == 2
    assert seen[0].method == "PUT"
    assert json.loads(seen[0].content) == {"body": "x = 1\n"}


def test_a_whole_document_the_service_cannot_parse_is_named():
    handler = lambda request: httpx.Response(400, text="bad toml")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).put_profile("work", "x =")

    assert caught.value.kind == "bad_toml"
    assert caught.value.status == 400


def test_an_oversized_document_is_refused_before_it_is_sent():
    """A local refusal, measured by the request never being made."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"rev": 6})

    big = "x = 1\n" * (rc.MAX_CONFIG_BYTES // 6 + 10)
    assert len(big.encode()) > rc.MAX_CONFIG_BYTES

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).put_profile("work", big)

    assert caught.value.kind == "too_large"
    assert calls == [], "an oversized document reached the service — the point is that it cannot"


def test_a_server_side_413_is_the_same_kind_as_the_local_one():
    handler = lambda request: httpx.Response(413, text="too large")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).put_profile("work", "x = 1\n")

    assert caught.value.kind == "too_large"
    assert caught.value.status == 413


def test_selecting_a_profile_moves_this_machines_row_only():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 4})

    rev = rc.RemoteConfig(auth(), client=client_for(handler)).set_active("work")

    assert rev == 4
    assert seen[0].method == "PUT"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/config/active"
    assert json.loads(seen[0].content) == {"name": "work"}
    assert seen[0].headers[rc.MACHINE_HEADER] == "machine-1", "the selection is per machine"


def test_selecting_a_profile_the_account_does_not_have_is_named():
    handler = lambda request: httpx.Response(404, text="no such profile")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).set_active("nope")

    assert caught.value.kind == "not_found"


def test_deleting_a_profile_a_machine_still_uses_is_refused():
    """409, named: deleting it would leave that machine with no configuration at all."""
    handler = lambda request: httpx.Response(409, text="in use")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).delete_profile("work")

    assert caught.value.kind == "in_use"
    assert caught.value.status == 409


def test_deleting_a_profile_asks_the_documented_address():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    rc.RemoteConfig(auth(), client=client_for(handler)).delete_profile("work")

    assert seen[0].method == "DELETE"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/config/profile/work"


def test_logout_posts_to_the_documented_address():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    rc.RemoteConfig(auth(), client=client_for(handler)).logout()

    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/auth/logout"
    assert seen[0].method == "POST"


# --------------------------------------------------------------------------- transport


def test_a_timeout_is_its_own_kind():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer", request=request)

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert caught.value.kind == "timeout"


def test_an_unreachable_service_is_its_own_kind():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert caught.value.kind == "unreachable"


# --------------------------------------------------------------------------- the key file


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not a Windows fact")
def test_the_key_file_is_private_and_round_trips(tmp_path):
    target = tmp_path / "auth.json"
    written = rc.write_auth(auth(), path=target)

    assert written == target
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert rc.read_auth(path=target) == auth()
    # No copy beside it: the key lands in one file or it is one file too many.
    assert [p.name for p in tmp_path.iterdir()] == ["auth.json"]


def test_the_key_file_holds_no_address(tmp_path):
    """The service's address is a constant, so a host cannot point this machine elsewhere."""
    target = tmp_path / "auth.json"
    rc.write_auth(auth(), path=target)

    # `user_id` is the account key the address is built from (host design
    # 2026-12-24); the service's own address is still nowhere in the file.
    assert set(json.loads(target.read_text(encoding="utf-8"))) == {
        "token", "machine_id", "login", "user_id",
    }


def test_a_missing_key_file_is_not_an_error(tmp_path):
    assert rc.read_auth(path=tmp_path / "absent.json") is None


def test_a_corrupt_key_file_is_not_an_empty_login(tmp_path):
    target = tmp_path / "auth.json"
    target.write_text("{not json", encoding="utf-8")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.read_auth(path=target)

    assert caught.value.kind == "bad_token_file"


def test_a_key_file_that_is_not_an_object_is_still_named(tmp_path):
    target = tmp_path / "auth.json"
    target.write_text(json.dumps(["tok-1"]), encoding="utf-8")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.read_auth(path=target)

    assert caught.value.kind == "bad_token_file"


@pytest.mark.parametrize(
    "body",
    [{}, {"machine_id": "machine-1"}, {"token": "   ", "login": "me"}],
)
def test_a_key_file_with_no_token_is_a_logout_not_a_fault(tmp_path, body):
    """What a logout leaves: the id may stay, the token is empty, nobody is logged in."""
    target = tmp_path / "auth.json"
    target.write_text(json.dumps(body), encoding="utf-8")

    assert rc.read_auth(path=target) is None
    assert target.exists(), "a token-less key file is a logout, not litter"


def test_a_key_file_without_a_machine_id_still_answers_who_logged_in(tmp_path):
    """The screen's greeting must keep working while the id is missing; the endpoints that
    need the id say so themselves."""
    target = tmp_path / "auth.json"
    target.write_text(json.dumps({"token": "t", "login": "me"}), encoding="utf-8")

    got = rc.read_auth(path=target)

    assert got == rc.AuthRecord(token="t", machine_id="", login="me")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFO on this platform")
def test_a_key_file_that_is_not_a_regular_file_is_refused(tmp_path):
    """A FIFO is refused at the stat, so the reader never reaches the blocking open."""
    target = tmp_path / "auth.json"
    os.mkfifo(target)

    with pytest.raises(NotARegularFile):
        rc.read_auth(path=target)


def test_clear_auth_answers_whether_there_was_a_key(tmp_path):
    target = tmp_path / "auth.json"
    assert rc.clear_auth(path=target) is False
    rc.write_auth(auth(), path=target)
    assert rc.clear_auth(path=target) is True
    assert not target.exists()


def test_kept_machine_id_reads_through_a_logout_and_nothing_else(tmp_path):
    target = tmp_path / "auth.json"
    assert rc.kept_machine_id(path=target) == ""
    target.write_text("{not json", encoding="utf-8")
    assert rc.kept_machine_id(path=target) == ""
    rc.write_auth(rc.AuthRecord(token="", machine_id="machine-1"), path=target)
    assert rc.kept_machine_id(path=target) == "machine-1"


# --------------------------------------------------------------------------- the login


def test_the_device_code_names_a_service_with_no_client_id():
    handler = lambda request: httpx.Response(503, text="not configured")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code(client=client_for(handler))

    assert caught.value.kind == "not_enabled"


def test_the_device_code_is_returned_with_its_defaults():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "device_code": "dc",
                "user_code": "ABCD-1234",
                "verification_uri": "https://github.com/login/device",
            },
        )

    got = rc.request_device_code(client=client_for(handler))

    assert got["device_code"] == "dc" and got["user_code"] == "ABCD-1234"
    assert got["expires_in"] == 900 and got["interval"] == 5
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/auth/device/code"


def test_a_service_that_could_not_reach_github_is_asked_again():
    """Measured 2026-12-13 against app 0.1.126: three 502s at 10.1 s, then 540 ms.

    The service's own words in that answer are "github did not answer usefully — try
    again". A client that takes it as a dead login reports a wait that healed itself.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(502, text="github did not answer usefully — try again")
        return httpx.Response(
            200,
            json={
                "device_code": "dc",
                "user_code": "ABCD-1234",
                "verification_uri": "https://github.com/login/device",
            },
        )

    got = rc.request_device_code(client=client_for(handler))

    assert got["device_code"] == "dc"
    assert len(seen) == 2


def test_a_service_that_keeps_failing_is_upstream_and_asks_until_the_budget_is_gone(
    monkeypatch,
):
    """No count caps the tries; the budget does.

    2026-12-13 a cap of three sat on top of a 25 s budget and answered the host's click
    with two tries: 12 s + 12 s left 1 s, under the floor, so the third never started and
    the screen said the login had failed. A service failing about four attempts in five
    therefore succeeded under half the time. Retrying until the budget is spent costs the
    same 25 s and uses all of it.
    """
    monkeypatch.setattr(rc, "LOGIN_RETRY_MIN_GAP_SECONDS", 0.05)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(502, text="nope")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code(
            client=client_for(handler), timeout=rc.LOGIN_RETRY_FLOOR_SECONDS + 1.0
        )

    # `upstream`, not `bad_response`: the request was right, the service's own GitHub call
    # was not, and the screen has a different sentence for each.
    assert caught.value.kind == "upstream"
    assert caught.value.status == 502
    # More than the old cap of three: the loop stops because the budget is spent, not
    # because a count ran out.
    assert len(calls) > 3
    # And not a tight loop either: every retry reaches the service's own GitHub call,
    # which answered 429 on 2026-12-13 when they arrived too fast.
    assert len(calls) < 200


def test_a_failure_that_already_took_longer_than_the_gap_waits_for_nothing():
    """A 502 that cost 10 s has already spaced itself; waiting again only burns budget."""
    started = time.monotonic()
    rc._gap_before_retry(time.monotonic() - rc.LOGIN_RETRY_MIN_GAP_SECONDS - 1.0, 12.0)

    assert time.monotonic() - started < 0.05


def test_the_retry_gap_does_not_spend_the_room_a_retry_needs():
    """The pause is capped near the floor: spending it would end the login it exists for."""
    left = rc.LOGIN_RETRY_FLOOR_SECONDS + 0.1
    started = time.monotonic()
    rc._gap_before_retry(started, left)

    waited = time.monotonic() - started
    assert waited > 0.0
    assert waited < rc.LOGIN_RETRY_FLOOR_SECONDS


def test_an_answer_is_never_asked_again():
    """404 is the service saying it has no login half — a second ask says it twice."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(404, text="no such page")

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code(client=client_for(handler))

    assert caught.value.kind == "not_offered"
    assert len(calls) == 1


def test_a_poll_whose_request_timed_out_is_asked_again():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.TimeoutException("no answer")
        return httpx.Response(200, json={"token": "tok-9"})

    assert rc.poll_device_token("dc", client=client_for(handler)).token == "tok-9"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "body",
    [{}, {"device_code": "dc"}, {"device_code": "", "user_code": "u", "verification_uri": "v"}],
)
def test_a_device_code_reply_with_nothing_to_show_is_not_a_success(body):
    handler = lambda request: httpx.Response(200, json=body)

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code(client=client_for(handler))

    assert caught.value.kind == "bad_response"


def test_the_poll_answers_the_token_and_nothing_else():
    """One question, one answer: the timer belongs to the caller, which can cancel it."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"token": "tok-9"})

    assert rc.poll_device_token("dc", client=client_for(handler)).token == "tok-9"
    assert json.loads(seen[0].content) == {"device_code": "dc"}


def test_a_granted_token_carries_the_account_the_service_named():
    """The service answers the key and the login together: ``{"token", "login", "user_id"}``.

    Dropped here, the key file's ``login`` became a literal ``""``, so the settings screen
    and the login log could not say which account the machine was on — and the log line for
    a login that had just succeeded read as if nothing had been read.
    """
    handler = lambda request: httpx.Response(200, json={"token": "tok-9", "login": "argszero"})

    got = rc.poll_device_token("dc", client=client_for(handler))

    assert got.token == "tok-9"
    assert got.login == "argszero"


def test_a_grant_with_no_account_name_answers_none_rather_than_inventing_one():
    """An older service may answer a bare token; the frame then says nothing was given."""
    handler = lambda request: httpx.Response(200, json={"token": "tok-9"})

    assert rc.poll_device_token("dc", client=client_for(handler)).login == ""


@pytest.mark.parametrize(
    "status,kind", [(202, "pending"), (429, "slow_down"), (410, "expired"), (403, "denied")]
)
def test_each_login_answer_is_a_named_step(status, kind):
    handler = lambda request: httpx.Response(status, json={"interval": 7})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.kind == kind


def test_a_200_that_says_pending_is_a_step_of_the_login_not_a_failure():
    """The service answers ``200 {"pending": true}`` while the host has not confirmed yet.

    Read as a failure it closed the dialog about five seconds into a login that was going
    fine, so this asserts the step: ``pending``, and the interval the service gave.
    """
    handler = lambda request: httpx.Response(200, json={"pending": True, "interval": 6})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.kind == "pending"
    assert caught.value.retry_after == 6.0


def test_a_200_that_answers_slow_down_is_not_a_plain_pending():
    """The service passing on GitHub's ``slow_down`` says this client is asking too fast.

    Folded into ``pending`` the frame read exactly like a healthy wait, so a client on a fixed
    interval kept colliding: measured 2026-12-13, five ``slow_down`` answers in twenty seconds
    while the host had already approved the code in the browser.
    """
    handler = lambda request: httpx.Response(
        200, json={"pending": True, "slow_down": True, "interval": 5}
    )

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.kind == "slow_down"
    assert caught.value.retry_after == 5.0


def test_a_200_carrying_neither_a_token_nor_pending_is_still_a_bad_response():
    handler = lambda request: httpx.Response(200, json={})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.kind == "bad_response"


@pytest.mark.parametrize("call", ["code", "poll"])
def test_a_404_is_named_as_a_service_without_the_login_endpoint(call):
    """404 is not "login failed": the endpoint is absent, which no retry changes."""
    handler = lambda request: httpx.Response(404, json={"error": "no such page"})

    with pytest.raises(rc.RemoteConfigError) as caught:
        if call == "code":
            rc.request_device_code(client=client_for(handler))
        else:
            rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.kind == "not_offered"


def test_slow_down_carries_the_interval_the_service_gave():
    handler = lambda request: httpx.Response(429, json={"interval": 12})

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("dc", client=client_for(handler))

    assert caught.value.retry_after == 12.0


def test_the_login_bound_outlives_the_wait_the_service_owes_github():
    """A client bound equal to the service's own would report ``timeout`` for a slow login.

    Measured 2026-12-13: the service gives its GitHub call ten seconds and then answers, so
    a ten-second client bound gave up first and named a merely slow login a timeout.
    """
    assert rc.LOGIN_TIMEOUT_SECONDS > rc.REQUEST_TIMEOUT_SECONDS


# --------------------------------------------------------------------------- health


def test_the_gui_bound_outlives_the_daemons_login_wait():
    """The window's bound must outlast the daemon's, or a slow login reads as unreachable.

    Measured 2026-12-13: the daemon waits up to ``LOGIN_TIMEOUT_SECONDS`` for the service
    (25 s), and ``main.js`` gave the same two channels 20 s. The window therefore gave up
    first and reported ``unreachable`` for a login that was still in flight — the same race
    #3369 removed between this client and the service, one layer up.
    """
    main_js = Path(__file__).resolve().parents[1] / "emrg" / "gui" / "main.js"
    source = main_js.read_text(encoding="utf-8")
    bounds: dict[str, float] = {}
    for name in ("login_start", "login_poll"):
        match = re.search(rf'configCommand\("{name}", \{{[^}}]*\}}, (\d+)\)', source)
        assert match, f"main.js must send {name} through configCommand with an explicit bound"
        bounds[name] = int(match.group(1)) / 1000.0
    assert bounds, "no login bound was read out of main.js"
    for name, seconds in bounds.items():
        assert seconds > rc.LOGIN_TIMEOUT_SECONDS, (
            f"the GUI gives {name} {seconds}s but the daemon's own wait is "
            f"{rc.LOGIN_TIMEOUT_SECONDS}s, so the window gives up on a live login"
        )


def test_health_asks_the_documented_address_without_a_token():
    """The one endpoint that answers before anybody has logged in.

    It sends no ``Authorization`` header on purpose: an answer that depended on who asked
    would be silent for a fresh install, which is the state the call exists for.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ready": True, "version": "0.1.20"})

    got = rc.service_health(client=client_for(handler))

    assert got == rc.ServiceHealth(ready=True, missing=(), version="0.1.20")
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/health"
    assert "authorization" not in seen[0].headers


def test_not_ready_is_an_answer_rather_than_a_refusal():
    """``ready: false`` arrives as 200, so it is rendered and never caught."""
    handler = lambda request: httpx.Response(
        200, json={"ready": False, "missing": ["github_client_id"]}
    )

    got = rc.service_health(client=client_for(handler))

    assert got.ready is False
    assert got.missing == ("github_client_id",)


@pytest.mark.parametrize(
    "body", [{}, {"version": "1"}, {"ready": "true"}, {"ready": 1}, {"ready": True, "missing": "x"}]
)
def test_a_health_answer_that_does_not_say_ready_is_not_ready(body):
    handler = lambda request: httpx.Response(200, json=body)

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.service_health(client=client_for(handler))

    assert caught.value.kind == "bad_response"


# ---------------------------------------------------------- the protocol commands
#
# Each command is a plain function returning a frame body and never raising, so the daemon's
# side is a `to_thread` and a `_send`. The token never travels in a frame.


def key_file() -> Path:
    """Write a key file where the commands read one, and answer where it landed."""
    return rc.write_auth(auth())


def test_get_config_with_no_key_file_answers_the_login_and_nothing_else():
    got = rc.command_get_config(client=client_for(lambda request: httpx.Response(500)))

    assert got["ok"] is True and got["logged_in"] is False
    assert got["profiles"] == [] and got["active"] is None
    assert got["toml"] == "" and got["rev"] == 0


def test_get_config_answers_the_active_profile_and_the_profile_names():
    """It ships one body — the active one — and names the rest. Sending every profile's text
    on every settings page open is what `profiles` avoids."""
    key_file()
    handler = lambda request: httpx.Response(200, json=config_reply())

    got = rc.command_get_config(client=client_for(handler))

    assert got["ok"] is True and got["logged_in"] is True
    assert got["login"] == "me"
    assert got["active"] == "work" and got["rev"] == 3
    assert got["toml"] == BODY
    assert got["profiles"] == [{"name": "work", "rev": 3}]
    assert "token" not in got, "a frame goes to whichever client asked"


def test_get_config_names_a_token_the_service_refuses():
    key_file()
    handler = lambda request: httpx.Response(401, text="revoked")

    got = rc.command_get_config(client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "unauthorized"


def test_get_config_answers_a_frame_when_the_key_file_is_a_directory():
    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()

    got = rc.command_get_config(client=client_for(lambda request: httpx.Response(200)))

    assert got["ok"] is False and got["kind"] == "bad_token_file"


def test_set_config_sends_the_keys_the_form_named():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    got = rc.command_set_config(
        {"set": {"llm.max_tokens": 900}, "unset": ["llm.temperature"], "profile": "work"},
        client=client_for(handler),
    )

    assert got == {"ok": True, "profile": "work", "rev": 5}
    assert json.loads(seen[0].content) == {"set": {"llm.max_tokens": 900}, "unset": ["llm.temperature"]}


def test_set_config_defaults_to_the_profile_this_machine_runs():
    """The settings page sends the name it read a moment earlier; a caller that names none
    gets the active one, which is the profile the daemon is applying."""
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=config_reply())
        return httpx.Response(200, json={"rev": 6})

    got = rc.command_set_config({"set": {"llm.max_tokens": 1}}, client=client_for(handler))

    assert got["profile"] == "work"
    assert str(seen[-1].url).endswith("/config/profile/work")


@pytest.mark.parametrize(
    "payload,why",
    [
        ("a = 1\n", "not an object"),
        ({"set": "llm.model"}, "set is not an object"),
        ({"unset": "llm.model"}, "unset is not a list"),
        ({"set": {"": 1}}, "an empty key path"),
        ({"set": {"llm..model": "x"}}, "an empty segment"),
        ({"set": {"llm": {"model": "x"}}}, "a nested value, not a leaf"),
        ({"set": {"llm.models": [{"name": "x"}, "y"]}}, "a mixed array is not one shape"),
        ({"set": {}}, "no key named"),
        ({"profile": 4, "set": {"llm.model": "x"}}, "profile is not a name"),
    ],
)
def test_set_config_refuses_a_payload_it_cannot_carry(payload, why):
    """Every refusal happens before the request, so a malformed save writes nothing."""
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    got = rc.command_set_config(payload, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "bad_request", why
    assert seen == [], f"a payload naming {why} was sent anyway"


def test_set_config_accepts_an_array_of_leaves():
    """`[[llm.models]]` is one field from the form's side, so editing a row re-sends it."""
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 7})

    got = rc.command_set_config(
        {"set": {"llm.models": ["a", "b"]}, "profile": "work"}, client=client_for(handler)
    )

    assert got["ok"] is True
    assert json.loads(seen[0].content)["set"] == {"llm.models": ["a", "b"]}


def test_set_config_without_a_key_file_names_the_login():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 2})

    got = rc.command_set_config({"set": {"llm.model": "x"}}, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "not_logged_in"
    assert seen == []


def test_set_config_sends_nothing_when_the_key_file_is_not_utf8():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe not utf-8")

    got = rc.command_set_config({"set": {"llm.model": "x"}}, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "bad_token_file"
    assert seen == [], "a save was sent with a key file the command could not read"


def test_switch_profile_moves_this_machines_selection():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 8})

    got = rc.command_switch_profile("work", client=client_for(handler))

    assert got == {"ok": True, "active": "work"}
    assert str(seen[0].url).endswith("/config/active")


@pytest.mark.parametrize("name", ["", "   ", None, 4])
def test_switch_profile_needs_a_name(name):
    got = rc.command_switch_profile(name, client=client_for(lambda request: httpx.Response(200)))

    assert got["ok"] is False and got["kind"] == "bad_request"


def test_put_profile_writes_a_whole_document():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 2})

    got = rc.command_put_profile("home", "x = 1\n", client=client_for(handler))

    assert got == {"ok": True, "name": "home", "rev": 2}
    assert json.loads(seen[0].content) == {"body": "x = 1\n"}


@pytest.mark.parametrize("name,body", [("", "x = 1\n"), ("home", 4), (None, "x")])
def test_put_profile_needs_a_name_and_text(name, body):
    got = rc.command_put_profile(name, body, client=client_for(lambda request: httpx.Response(200)))

    assert got["ok"] is False and got["kind"] == "bad_request"


def test_delete_profile_answers_what_it_deleted():
    key_file()
    handler = lambda request: httpx.Response(200, json={})

    got = rc.command_delete_profile("home", client=client_for(handler))

    assert got == {"ok": True, "deleted": "home"}


def test_delete_profile_refuses_one_a_machine_still_uses():
    key_file()
    handler = lambda request: httpx.Response(409, text="in use")

    got = rc.command_delete_profile("work", client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "in_use"


def test_login_start_answers_the_code_to_show():
    handler = lambda request: httpx.Response(
        200,
        json={
            "device_code": "dc",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 900,
            "interval": 5,
        },
    )

    got = rc.command_login_start(client=client_for(handler))

    assert got["ok"] is True
    assert got["user_code"] == "ABCD-1234"
    assert got["verification_uri"] == "https://github.com/login/device"
    assert got["interval"] == 5


def test_login_start_names_a_service_with_no_client_id():
    got = rc.command_login_start(
        client=client_for(lambda request: httpx.Response(503, text="no client id"))
    )

    assert got["ok"] is False and got["kind"] == "not_enabled"


def test_login_poll_writes_the_key_file_and_answers_who_logged_in():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device/token"):
            return httpx.Response(200, json={"token": "tok-9", "login": "argszero"})
        return httpx.Response(200, json=config_reply())

    got = rc.command_login_poll("dc", client=client_for(handler))

    assert got["ok"] is True
    assert got["login"] == "argszero", "the frame names the account the service named"
    assert "token" not in got, "the key travelled in a frame any client may ask for"
    written = rc.read_auth()
    assert written is not None and written.token == "tok-9"
    assert written.login == "argszero", "the key file carries the account, not an empty string"
    assert written.machine_id, "a login gives this machine the id its selection is keyed by"


def test_a_first_login_gives_this_machine_an_id_of_the_m_rule():
    """``m_YYMMDD_HHMM_xxxxxxxx`` — the shape a session id and an agent id share."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device/token"):
            return httpx.Response(200, json={"token": "tok-9", "login": "argszero"})
        return httpx.Response(200, json=config_reply())

    rc.command_login_poll("dc", client=client_for(handler))

    machine_id = rc.read_auth().machine_id
    assert re.match(r"^m_\d{6}_\d{4}_[0-9a-f]{8}$", machine_id), (
        f"not a machine id: {machine_id!r}"
    )


def test_a_second_login_keeps_this_machines_id():
    """Reusing it is what makes a logout a logout rather than a new machine."""
    rc.write_auth(auth(machine_id="machine-1"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device/token"):
            return httpx.Response(200, json={"token": "tok-2"})
        return httpx.Response(200, json=config_reply())

    rc.command_login_poll("dc", client=client_for(handler))

    assert rc.read_auth().machine_id == "machine-1"


def test_a_login_after_a_logout_is_the_same_machine():
    """Each half was tested and the join was not: a logout took the id with it."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device/token"):
            return httpx.Response(
                200, json={"token": "tok-1", "login": "me", "user_id": "u-1"}
            )
        return httpx.Response(200, json=config_reply())

    rc.command_login_poll("dc", client=client_for(handler))
    first = rc.read_auth().machine_id
    assert first, "the first login wrote no id to keep"

    rc.command_logout(client=client_for(lambda request: httpx.Response(200, json={})))
    assert rc.read_auth() is None, "the logout left a token behind"

    rc.command_login_poll("dc", client=client_for(handler))

    assert rc.read_auth().machine_id == first, "the account gained a second machine"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not a Windows fact")
def test_the_key_file_a_login_poll_writes_is_private():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device/token"):
            return httpx.Response(200, json={"token": "tok-9"})
        return httpx.Response(200, json=config_reply())

    rc.command_login_poll("dc", client=client_for(handler))

    assert stat.S_IMODE(os.stat(rc.auth_file()).st_mode) == 0o600


def test_login_poll_pending_carries_the_interval_and_writes_nothing():
    handler = lambda request: httpx.Response(202, json={"interval": 7})

    got = rc.command_login_poll("dc", client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "pending"
    assert got["retry_after"] == 7.0
    assert rc.read_auth() is None, "a pending poll wrote a key file"


def test_login_poll_needs_the_code_it_started_with():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"token": "t"})

    got = rc.command_login_poll("", client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "bad_request"
    assert seen == []


def test_logout_revokes_the_token_and_keeps_the_id():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    got = rc.command_logout(client=client_for(handler))

    assert got == {"ok": True, "was_logged_in": True, "cleared_unreadable_key": False}
    assert seen[0].method == "POST"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/auth/logout"
    assert rc.read_auth() is None, "the token stayed spendable after a logout"
    assert rc.kept_machine_id() == "machine-1", "the logout took this machine's id with it"
    assert json.loads(rc.auth_file().read_text(encoding="utf-8")) == {
        "token": "", "machine_id": "machine-1", "login": "", "user_id": "",
    }


def test_logout_with_no_key_file_is_not_an_error():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    got = rc.command_logout(client=client_for(handler))

    assert got == {"ok": True, "was_logged_in": False, "cleared_unreadable_key": False}
    assert seen == []


def test_logout_clears_a_key_the_service_already_rejects():
    """A dead token is what logout was trying to reach, so it does not stay on disk."""
    key_file()

    got = rc.command_logout(client=client_for(lambda request: httpx.Response(401, text="revoked")))

    assert got == {"ok": True, "was_logged_in": True, "cleared_unreadable_key": False}
    assert rc.read_auth() is None, "a token the service refuses is still spendable"
    assert rc.kept_machine_id() == "machine-1"


def test_logout_clears_an_unreadable_key_so_the_host_can_log_in_again():
    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{not json", encoding="utf-8")

    got = rc.command_logout(client=client_for(lambda request: httpx.Response(200)))

    assert got == {"ok": True, "was_logged_in": False, "cleared_unreadable_key": True}
    assert not target.exists()


def test_logout_reports_a_key_path_it_can_neither_read_nor_remove():
    """A directory is not a key file: logout answers, and leaves it where it is."""
    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()

    got = rc.command_logout(client=client_for(lambda request: httpx.Response(200)))

    assert got["ok"] is False and got["kind"] == "unreadable"
    assert target.is_dir(), "logout removed a path that was not a key file"


def test_logout_keeps_the_key_when_the_service_cannot_be_reached():
    """A token that may still be live is not forgotten before it is revoked."""
    key_file()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to the service")

    got = rc.command_logout(client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "unreachable"
    assert rc.read_auth() is not None, "a live token was forgotten without being revoked"


# ---------------------------------------------------------------- the one-time migration


def test_a_pre_service_file_is_carried_up_once_and_then_removed(tmp_path):
    """The design's four steps: write it as `default`, read back, compare, delete only if the
    two are equal. A mismatch keeps the file — guessing which side is right is the one thing
    this cannot do."""
    local = tmp_path / "config.toml"
    local.write_text("x = 1\n", encoding="utf-8")
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "PUT":
            return httpx.Response(200, json={"rev": 1})
        return httpx.Response(
            200,
            json={
                "profiles": [{"name": rc.DEFAULT_PROFILE, "body": "x = 1\n", "rev": 1}],
                "active": {"name": rc.DEFAULT_PROFILE, "rev": 1},
            },
        )

    got = rc.migrate_local_config(path=local, client=client_for(handler))

    assert got == {"ok": True, "migrated": True, "profile": rc.DEFAULT_PROFILE}
    assert not local.exists(), "the file survived a migration that round-tripped"
    assert json.loads(seen[0].content) == {"body": "x = 1\n"}


def test_a_migration_that_does_not_round_trip_keeps_the_file(tmp_path):
    local = tmp_path / "config.toml"
    local.write_text("mine = 1\n", encoding="utf-8")
    key_file()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, json={"rev": 1})
        return httpx.Response(
            200,
            json={"profiles": [{"name": rc.DEFAULT_PROFILE, "body": "theirs = 1\n", "rev": 1}]},
        )

    got = rc.migrate_local_config(path=local, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "migration_mismatch"
    assert local.exists(), "the local file is all this machine has left of its configuration"


def test_there_is_nothing_to_migrate_on_a_fresh_install(tmp_path):
    got = rc.migrate_local_config(path=tmp_path / "absent.toml", client=client_for(lambda r: None))

    assert got is None


def test_an_empty_template_is_removed_rather_than_uploaded(tmp_path):
    """An empty file carries no configuration, so deleting it is the whole migration."""
    local = tmp_path / "config.toml"
    local.write_text("   \n", encoding="utf-8")
    asked: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=config_reply())

    got = rc.migrate_local_config(path=local, client=client_for(handler))

    assert got == {"ok": True, "migrated": False, "removed_empty_file": True}
    assert not local.exists()
    assert asked == [], "an empty template was uploaded as a profile"


def test_a_machine_that_has_not_logged_in_keeps_its_file_for_the_next_login(tmp_path):
    local = tmp_path / "config.toml"
    local.write_text("x = 1\n", encoding="utf-8")

    got = rc.migrate_local_config(path=local, client=client_for(lambda r: None))

    assert got is None
    assert local.exists(), "not being logged in is not a reason to lose the file"


def test_a_table_array_is_a_leaf_the_service_can_write():
    """``[[llm.models]]`` is one field on the settings page, so it travels as one path.

    2026-12-13: the daemon answered `bad_request` for exactly this shape — its own leaf check
    admitted arrays of scalars only — while the service builds an array of tables out of the
    same JSON (`array_item` takes objects and refuses a mixed array). The settings page showed
    that refusal as "the configuration service refused one of these keys", named the wrong
    side, and the model list was not stored.
    """
    assert rc._is_leaf([{"name": "a", "vision": True}, {"name": "b"}]) is True
    assert rc._is_leaf(["a", "b"]) is True
    assert rc._is_leaf([]) is True, "an empty array is how every model is removed"
    assert rc._is_leaf([{"name": "a"}, "x"]) is False, "a mixed array is neither shape"
    assert rc._is_leaf({"name": "a"}) is False, "an object is not a value at a path"


def test_set_config_sends_a_table_array_instead_of_refusing_it(monkeypatch):
    """The key the check admits has to reach the request, or the check proves nothing."""
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"rev": 8})

    monkeypatch.setattr(rc, "_logged_in", lambda *, client=None: (auth(), None))

    got = rc.command_set_config(
        {
            "profile": "p",
            "set": {"llm.models": [{"name": "a", "vision": True}, {"name": "b"}]},
            "unset": [],
        },
        client=client_for(handler),
    )

    assert got == {"ok": True, "profile": "p", "rev": 8}
    assert json.loads(asked[0].content)["set"]["llm.models"] == [
        {"name": "a", "vision": True},
        {"name": "b"},
    ]


# --------------------------------------------------------------- machines (host, 2026-12-16)
#
# The settings page lists the account's machines, renames one, or deletes one (which
# revokes that machine's token). These three commands are the daemon's end of it; the
# daemon's `list_machines` handler calls `command_list_machines`, so the names here are
# the contract that handler relies on.


def test_list_machines_asks_the_documented_address_and_reads_the_rows():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"machines": [
            {"machine_id": "m-1", "name": "mbp", "online": True},
            {"machine_id": "m-2", "name": "", "online": False},
        ]})

    got = rc.RemoteConfig(auth(), client=client_for(handler)).machines()

    assert seen[0].method == "GET"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/machines"
    assert got == [
        {"machine_id": "m-1", "name": "mbp", "online": True},
        {"machine_id": "m-2", "name": "", "online": False},
    ]


def test_rename_machine_patches_the_named_machine_with_its_new_name():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    rc.RemoteConfig(auth(), client=client_for(handler)).rename_machine("m-1", "mbp")

    assert seen[0].method == "PATCH"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/machines/m-1"
    assert json.loads(seen[0].content) == {"name": "mbp"}


def test_delete_machine_deletes_the_named_machine():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    rc.RemoteConfig(auth(), client=client_for(handler)).delete_machine("m-1")

    assert seen[0].method == "DELETE"
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/machines/m-1"


def test_the_three_machine_commands_exist_and_refuse_what_they_cannot_name():
    # The daemon's list_machines / rename_machine / delete_machine handlers call these by
    # name; a missing one was an AttributeError at runtime (measured 2026-12-16, the
    # machines section showed nothing).
    for name in ("command_list_machines", "command_rename_machine", "command_delete_machine"):
        assert hasattr(rc, name), f"remote_config must define {name}"
    assert rc.command_rename_machine("", "x")["kind"] == "bad_request"
    assert rc.command_delete_machine("")["kind"] == "bad_request"
