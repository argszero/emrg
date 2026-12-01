"""Tests for emrg.server.remote_config — the daemon's configuration-service client.

Every test runs against `httpx.MockTransport`, so none opens a socket and none needs a
service. That is why the client takes an injected `httpx.Client`: reaching a real endpoint
is not a test.
"""

import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from emrg.memory import NotARegularFile
from emrg.server import remote_config as rc


def client_for(handler) -> httpx.Client:
    """A client whose every request the given handler answers, and nothing else."""
    return httpx.Client(transport=httpx.MockTransport(handler))


def auth(**overrides) -> rc.AuthRecord:
    fields = {
        "base_url": "https://svc.test",
        "token": "tok-1",
        "login": "me",
        "user_id": "7",
    }
    fields.update(overrides)
    return rc.AuthRecord(**fields)


def revision(rev: int = 3, toml_text: str = '[llm]\nmodel = "m"\n') -> dict:
    return {"rev": rev, "toml": toml_text, "updated_at": "2026-11-30T12:00:00Z"}


# --------------------------------------------------------------------------- reading


def test_fetch_asks_the_documented_address_and_returns_the_revision():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=revision())

    got = rc.RemoteConfig(auth(), client=client_for(handler)).fetch()

    assert got == rc.ConfigRevision(
        rev=3, toml='[llm]\nmodel = "m"\n', updated_at="2026-11-30T12:00:00Z"
    )
    assert str(seen[0].url) == "https://svc.test/emrg/api/config"
    assert seen[0].method == "GET"
    assert seen[0].headers["authorization"] == "Bearer tok-1"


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
        {"rev": 3},
        {"toml": "x = 1"},
        {"rev": "3", "toml": "x"},
        {"rev": True, "toml": "x"},
    ],
)
def test_a_reply_this_side_cannot_use_is_not_a_revision(body):
    """Including ``rev: true`` — an ``int`` in Python, and a boolean conflict check."""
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


def test_save_sends_the_revision_it_read_and_answers_the_new_one():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"rev": 5})

    new_rev = rc.RemoteConfig(auth(), client=client_for(handler)).save("x = 1\n", if_rev=4)

    assert new_rev == 5
    assert seen == [{"toml": "x = 1\n", "if_rev": 4}]


def test_a_conflict_carries_the_services_copy_and_applies_nothing(monkeypatch):
    """A 409 is shown, never applied — and the write count is the measurement.

    Counting rather than reading the file back: a save that "did not change the file"
    because it happened to write the same bytes is the defect this distinction catches.
    """
    writes: list[Path] = []
    original = rc.atomic_write_bytes

    def counting(data, target, **kwargs):
        writes.append(Path(target))
        return original(data, target, **kwargs)

    monkeypatch.setattr(rc, "atomic_write_bytes", counting)
    handler = lambda request: httpx.Response(409, json=revision(rev=9, toml_text="theirs = 1\n"))

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).save("mine = 1\n", if_rev=4)

    assert caught.value.kind == "conflict"
    assert caught.value.status == 409
    assert caught.value.current == rc.ConfigRevision(
        rev=9, toml="theirs = 1\n", updated_at="2026-11-30T12:00:00Z"
    )
    assert writes == [], f"a conflict wrote {writes} — a refusal must not apply itself"

    sent = caught.value.as_dict()
    assert sent["ok"] is False and sent["kind"] == "conflict"
    assert sent["rev"] == 9 and sent["toml"] == "theirs = 1\n"


def test_unparseable_toml_is_refused_by_name():
    handler = lambda request: httpx.Response(422, text="bad toml")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).save("x =", if_rev=4)
    assert caught.value.kind == "bad_toml"
    assert caught.value.status == 422


def test_an_oversized_config_is_refused_before_it_is_sent():
    """A local refusal, measured by the request never being made."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"rev": 6})

    big = "x = 1\n" * (rc.MAX_CONFIG_BYTES // 6 + 10)
    assert len(big.encode()) > rc.MAX_CONFIG_BYTES

    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).save(big, if_rev=4)

    assert caught.value.kind == "too_large"
    assert calls == [], "an oversized save reached the service — the point is that it cannot"


def test_a_server_side_413_is_the_same_kind_as_the_local_one():
    handler = lambda request: httpx.Response(413, text="too large")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.RemoteConfig(auth(), client=client_for(handler)).save("x = 1\n", if_rev=4)
    assert caught.value.kind == "too_large"
    assert caught.value.status == 413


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


def test_a_missing_key_file_is_not_an_error(tmp_path):
    assert rc.read_auth(path=tmp_path / "absent.json") is None


def test_a_corrupt_key_file_is_not_an_empty_login(tmp_path):
    target = tmp_path / "auth.json"
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.read_auth(path=target)
    assert caught.value.kind == "bad_token_file"


@pytest.mark.parametrize(
    "body",
    [
        {"token": "t"},
        {"base_url": "https://x"},
        {"base_url": " ", "token": "t"},
        {"base_url": "https://x", "token": "   "},
    ],
)
def test_a_key_file_missing_what_it_needs_is_named(tmp_path, body):
    target = tmp_path / "auth.json"
    target.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.read_auth(path=target)
    assert caught.value.kind == "bad_token_file"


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


# --------------------------------------------------------------------------- the login


def test_the_device_code_names_a_service_with_no_client_id():
    handler = lambda request: httpx.Response(503, text="not configured")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code("https://svc.test", client=client_for(handler))
    assert caught.value.kind == "not_enabled"


def test_the_device_code_is_returned_with_its_defaults():
    handler = lambda request: httpx.Response(
        200,
        json={
            "device_code": "dc",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
        },
    )
    got = rc.request_device_code("https://svc.test", client=client_for(handler))
    assert got["device_code"] == "dc" and got["user_code"] == "ABCD-1234"
    assert got["expires_in"] == 900 and got["interval"] == 5


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"device_code": "dc"},
        {"device_code": "", "user_code": "u", "verification_uri": "v"},
    ],
)
def test_a_device_code_reply_with_nothing_to_show_is_not_a_success(body):
    handler = lambda request: httpx.Response(200, json=body)
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.request_device_code("https://svc.test", client=client_for(handler))
    assert caught.value.kind == "bad_response"


def test_the_poll_answers_a_record_the_writer_takes_directly(tmp_path):
    """One type end to end: the login's product is what `write_auth` consumes."""
    handler = lambda request: httpx.Response(
        200, json={"token": "tok-9", "login": "someone", "user_id": 42}
    )
    record = rc.poll_device_token("https://svc.test", "dc", client=client_for(handler))

    assert record == rc.AuthRecord(
        base_url="https://svc.test", token="tok-9", login="someone", user_id="42"
    )
    rc.write_auth(record, path=tmp_path / "auth.json")
    assert rc.read_auth(path=tmp_path / "auth.json") == record


@pytest.mark.parametrize(
    "status,kind", [(202, "pending"), (429, "slow_down"), (410, "expired"), (403, "denied")]
)
def test_each_login_answer_is_a_named_step(status, kind):
    handler = lambda request: httpx.Response(status, json={"interval": 7})
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("https://svc.test", "dc", client=client_for(handler))
    assert caught.value.kind == kind


def test_slow_down_carries_the_interval_the_service_gave():
    handler = lambda request: httpx.Response(429, json={"interval": 12})
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.poll_device_token("https://svc.test", "dc", client=client_for(handler))
    assert caught.value.retry_after == 12.0


def test_logout_posts_to_the_documented_address():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    rc.RemoteConfig(auth(), client=client_for(handler)).logout()
    assert str(seen[0].url) == "https://svc.test/emrg/api/auth/logout"
    assert seen[0].method == "POST"


# --------------------------------------------------------------------------- health


def test_health_asks_the_documented_address_without_a_token():
    """The one endpoint that answers before anybody has logged in (issue #3277).

    It sends no ``Authorization`` header on purpose: an answer that depended on who asked
    would be silent for a fresh install, which is the state the call exists for.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ready": True, "version": "0.1.20"})

    got = rc.service_health("https://svc.test", client=client_for(handler))

    assert got == rc.ServiceHealth(ready=True, missing=(), version="0.1.20")
    assert str(seen[0].url) == "https://svc.test/emrg/api/health"
    assert seen[0].method == "GET"
    assert "authorization" not in seen[0].headers


def test_not_ready_is_an_answer_rather_than_a_refusal():
    """``ready: false`` arrives as 200, so it is rendered and never caught.

    It names what the service lacks — a missing GitHub client id does not stop the
    process, it shows up here.
    """
    handler = lambda request: httpx.Response(
        200, json={"ready": False, "missing": ["github_client_id"]}
    )

    got = rc.service_health("https://svc.test", client=client_for(handler))

    assert got.ready is False
    assert got.missing == ("github_client_id",)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"version": "1"},
        {"ready": "true"},
        {"ready": 1},
        {"ready": True, "missing": "github_client_id"},
    ],
)
def test_a_health_answer_that_does_not_say_ready_is_not_ready(body):
    """Reading an absent ``ready`` as true would turn the check into a no-op.

    ``ready: 1`` is in the list for the reason ``rev: true`` is: an ``int`` that passes
    ``isinstance`` and means the opposite of what the reader takes from it.
    """
    handler = lambda request: httpx.Response(200, json=body)
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.service_health("https://svc.test", client=client_for(handler))
    assert caught.value.kind == "bad_response"


def test_a_health_endpoint_that_is_not_there_is_named_with_its_status():
    handler = lambda request: httpx.Response(404, text="not found")
    with pytest.raises(rc.RemoteConfigError) as caught:
        rc.service_health("https://svc.test", client=client_for(handler))
    assert caught.value.kind == "bad_response"
    assert caught.value.status == 404


# ------------------------------------------------------------------- the protocol commands
#
# issue #3277 item 2. Each command is a plain function returning a frame body, so these
# need no daemon: the daemon's own wiring is measured in tests/test_daemon.py.


def key_file() -> Path:
    """Write a key file where the commands read one, and answer where it landed."""
    return rc.write_auth(auth())


def test_get_config_reads_the_service_when_a_key_file_exists():
    key_file()
    handler = lambda request: httpx.Response(200, json=revision(rev=3))

    got = rc.command_get_config(client=client_for(handler))

    assert got["ok"] is True
    assert got["source"] == "service"
    assert got["rev"] == 3
    assert got["toml"] == '[llm]\nmodel = "m"\n'
    assert got["updated_at"] == "2026-11-30T12:00:00Z"
    # A frame goes to whichever client asked, so the key itself never travels in one.
    assert "token" not in got


def test_get_config_with_no_key_file_answers_the_local_file_and_no_revision():
    import emrg.config as cfg_mod

    target = cfg_mod.config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('file = "source"\n', encoding="utf-8")

    got = rc.command_get_config(client=client_for(lambda request: httpx.Response(500)))

    assert got["ok"] is True
    assert got["source"] == "file"
    assert got["toml"] == 'file = "source"\n'
    # No revision at all: zero would be a number no save could name, and a screen that
    # rendered it would offer a save button that cannot work.
    assert "rev" not in got


def test_set_config_sends_the_revision_it_was_given_and_answers_the_new_one():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    got = rc.command_set_config("a = 1\n", if_rev=4, client=client_for(handler))

    assert got == {"ok": True, "rev": 5}
    assert json.loads(seen[0].content) == {"toml": "a = 1\n", "if_rev": 4}


@pytest.mark.parametrize("if_rev", [None, "4", True, 4.0])
def test_set_config_refuses_a_save_that_names_no_revision(if_rev):
    """A save without a revision is an unconditional overwrite, so it is never sent."""
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 5})

    got = rc.command_set_config("a = 1\n", if_rev=if_rev, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "bad_request"
    assert seen == [], f"a save naming no revision was sent anyway: {seen}"


def test_set_config_without_a_key_file_names_the_login():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rev": 2})

    got = rc.command_set_config("a = 1\n", if_rev=1, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "not_logged_in"
    assert seen == []


def test_set_config_conflict_answers_the_services_copy_rather_than_writing():
    key_file()
    handler = lambda request: httpx.Response(
        409, json=revision(rev=9, toml_text="theirs = 1\n")
    )

    got = rc.command_set_config("mine = 1\n", if_rev=4, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "conflict"
    assert got["rev"] == 9 and got["toml"] == "theirs = 1\n"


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
    handler = lambda request: httpx.Response(
        200, json={"token": "tok-9", "login": "octocat", "user_id": 42}
    )

    got = rc.command_login_poll("dc", client=client_for(handler))

    assert got["ok"] is True
    assert got["login"] == "octocat"
    assert got["user_id"] == "42"
    assert "token" not in got, "the key travelled in a frame any client may ask for"

    written = rc.read_auth()
    assert written is not None and written.token == "tok-9"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not a Windows fact")
def test_the_key_file_a_login_poll_writes_is_private():
    """The poll path reaches the mode through `write_auth`, and this holds that it still does.

    Split from the assertions above so the Windows leg keeps reading the answer and the
    stored record: only the mode is a POSIX fact, and where it is one it is measured.
    """
    handler = lambda request: httpx.Response(
        200, json={"token": "tok-9", "login": "octocat", "user_id": 42}
    )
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


def test_logout_revokes_then_forgets():
    key_file()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    got = rc.command_logout(client=client_for(handler))

    assert got == {"ok": True, "was_logged_in": True, "cleared_unreadable_key": False}
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://svc.test/emrg/api/auth/logout"
    assert rc.read_auth() is None, "logout left a key file behind"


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

    got = rc.command_logout(
        client=client_for(lambda request: httpx.Response(401, text="revoked"))
    )

    assert got == {"ok": True, "was_logged_in": True, "cleared_unreadable_key": False}
    assert rc.read_auth() is None, "a token the service refuses stayed on disk"


def test_logout_clears_an_unreadable_key_so_the_host_can_log_in_again():
    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{not json", encoding="utf-8")

    got = rc.command_logout(client=client_for(lambda request: httpx.Response(200)))

    assert got == {"ok": True, "was_logged_in": False, "cleared_unreadable_key": True}
    assert not target.exists()


# ------------------------------------------------ a key file the reader cannot parse or open
#
# `read_auth` raises the class the failure has — `NotARegularFile` (an `OSError`) for a
# directory or FIFO, `PermissionError` for a file this user may not open, and
# `UnicodeDecodeError` (a `ValueError`) for bytes that are not UTF-8. Every command above
# promises a frame body and never a raise, so each of the three that read the key file is
# measured here against the same two shapes. A directory carries the first and works on
# every platform, which is why the arm is not skipped on the Windows leg.


def test_get_config_answers_a_frame_when_the_key_file_is_a_directory():
    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()

    got = rc.command_get_config(client=client_for(lambda request: httpx.Response(200)))

    assert got["ok"] is False and got["kind"] == "bad_token_file"


def test_set_config_sends_nothing_when_the_key_file_is_not_utf8():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=revision())

    target = rc.auth_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe not utf-8")

    got = rc.command_set_config("a = 1\n", if_rev=1, client=client_for(handler))

    assert got["ok"] is False and got["kind"] == "bad_token_file"
    assert seen == [], "a save was sent with a key file the command could not read"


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
