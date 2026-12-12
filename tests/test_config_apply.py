"""One profile, applied to a running daemon (design 2026-12-12 §06).

Configuration lives in the service. This machine keeps the key file and the parsed
configuration the daemon holds in memory, so there is **no** file to watch, no fingerprint
to compare and no timer: the daemon reads its profile at startup and again after this
machine writes. A change another machine makes is invisible here until the next start.

Two halves, tested apart because they fail apart:

* **The decision half** — :class:`emrg.server.config_apply.ConfigApplier` answers, for one
  profile body, which live fields move. No socket, no daemon, no sleep.
* **The act half** — :meth:`emrg.server.daemon.EmrgServer._apply_active_profile` fetches
  the active profile, applies it, and tells the clients what moved. Driven by hand here;
  the daemon's own service object is replaced, so no test opens a connection.

Everything the daemon would fetch is faked through `remote_config.RemoteConfig`, and the
key file it would read is replaced through its own `_config_service_auth` seam — the same
seam `tests/conftest.py` pins away from the host. Nothing here starts, stops or restarts a
daemon.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from pathlib import Path

import httpx
import pytest

from emrg.config import LlmConfig, UpdateConfig, parse_config
from emrg.server import config_apply as ca
from emrg.server import remote_config as rc
from emrg.server.config_apply import ConfigApplier, describe
from emrg.server.daemon import EmrgServer

BASE = """[llm]
base_url = "http://localhost:1/v1"
api_key = "sk-test"
model = "model-a"
max_tokens = 100
temperature = 0.5
context_window = 1000
"""

SERVICE_ONLY = """[llm]
base_url = "http://service.invalid/v1"
api_key = "sk-service"
model = "service-model"
max_tokens = 321
context_window = 2000
"""


def _live(text: str = BASE) -> LlmConfig:
    """The live config as the daemon would hold it: parsed from that text.

    Building one by hand instead is how a fixture drifts from its subject — a first draft
    left `temperature` at its default while the text said 0.5, so every apply reported a
    `temperature` change the test was not expecting. The daemon's meaning is "this text was
    what the service answered", so the fixture parses it too.
    """
    return parse_config(text).llm


def _live_update(text: str = BASE) -> UpdateConfig:
    return parse_config(text).update


# ── the decision half ────────────────────────────────────────────────


def test_the_type_table_covers_every_reloadable_field():
    """The table is written by hand, so something has to hold it to the dataclass.

    A field added to `LlmConfig` lands in `reloadable_fields()` for free and would then be
    applied with **no** type check — an `auto_compact_threshold = "half"` reaching the live
    object is exactly the defect the whole-revision check exists to prevent.
    """
    assert set(ca._TYPES) == set(ca.reloadable_fields())


def test_the_update_type_table_covers_every_field():
    assert set(ca._UPDATE_TYPES) == set(ca.update_reloadable_fields())


def test_every_live_field_is_reloadable_by_default():
    """Pinned by name, not by count: `model` is the one exclusion, and the rest follow.

    The property that must hold is "a new field is applied without anyone remembering to
    add it", which a count cannot state.
    """
    names = tuple(f.name for f in dataclasses.fields(LlmConfig))
    assert ca.reloadable_fields() == tuple(n for n in names if n != "model")
    assert set(ca.reloadable_fields()) | {"model"} == set(names)


def test_a_valid_edit_is_applied_in_place():
    live = _live()
    held = id(live)

    outcome = ConfigApplier(live).apply_profile(
        7, BASE.replace("max_tokens = 100", "max_tokens = 777")
    )

    assert outcome.error is None
    assert outcome.applied == ["max_tokens"]
    assert live.max_tokens == 777
    assert id(live) == held, "the applier assigns onto the live object, never replaces it"


def test_a_profile_that_changed_nothing_reports_no_effective_field():
    """A `rev` alone is not a change: the criterion is the text, field by field."""
    applier = ConfigApplier(_live())

    outcome = applier.apply_profile(8, BASE)

    assert outcome.error is None
    assert outcome.changed is False
    assert describe(outcome) == "no effective field differs"


def test_the_revision_number_decides_nothing():
    """Two directions, because a number both over- and under-triggers.

    A revision whose text did not move applies nothing even though `rev` grew; a text that
    moved under the same `rev` is applied, because the text is what the daemon runs on.
    """
    applier = ConfigApplier(_live())

    assert applier.apply_profile(4, BASE).changed is False
    moved = applier.apply_profile(4, BASE.replace("max_tokens = 100", "max_tokens = 4242"))
    assert moved.applied == ["max_tokens"]
    assert applier.live.max_tokens == 4242


def test_a_broken_body_keeps_the_previous_config():
    applier = ConfigApplier(_live())
    before = dataclasses.replace(applier.live)

    outcome = applier.apply_profile(9, "max_tokens = = 4")

    assert outcome.error is not None
    assert outcome.applied == [] and outcome.model is None
    assert applier.live == before, "a refused profile leaves nothing half-applied"
    assert applier.rejected_revisions == 1


def test_a_wrongly_typed_field_rejects_the_whole_profile():
    """The check runs over every field *before* the first assignment.

    Otherwise `base_url` would already be new while `temperature` never arrives — a state
    that reads exactly like a successful apply, and the reason this is a whole-revision
    check rather than a per-field one.
    """
    applier = ConfigApplier(_live())
    before = dataclasses.replace(applier.live)

    body = BASE.replace(
        'base_url = "http://localhost:1/v1"', 'base_url = "http://elsewhere/v1"'
    ).replace("temperature = 0.5", 'temperature = "warm"')
    outcome = applier.apply_profile(10, body)

    assert outcome.error == "temperature is str, expected int/float"
    assert applier.live == before


def test_boolean_fields_are_checked_strictly():
    """`bool` is an `int` subclass, so a lenient check turns `max_tokens = true` into 1."""
    applier = ConfigApplier(_live())

    outcome = applier.apply_profile(11, BASE.replace("max_tokens = 100", "max_tokens = true"))

    assert outcome.error == "max_tokens is bool, expected int"
    assert applier.live.max_tokens == 100


def test_a_model_change_is_reported_not_assigned():
    """`model` must travel the `/model` path, so the applier only names it."""
    applier = ConfigApplier(_live())

    outcome = applier.apply_profile(12, BASE.replace('model = "model-a"', 'model = "model-b"'))

    assert outcome.model == "model-b"
    assert "model" not in outcome.applied
    assert applier.live.model == "model-a", "the daemon assigns the model, on its own path"


def test_an_update_section_edit_is_applied_in_place():
    applier = ConfigApplier(_live(), live_update=_live_update())

    outcome = applier.apply_profile(
        13, BASE + "\n[update]\nenabled = false\ndelay_minutes = 30\n"
    )

    assert outcome.error is None
    assert outcome.update_applied == ["enabled", "delay_minutes"]
    assert outcome.applied == []
    assert applier.live_update.enabled is False
    assert applier.live_update.delay_minutes == 30


def test_a_wrongly_typed_update_field_names_its_section():
    applier = ConfigApplier(_live(), live_update=_live_update())

    outcome = applier.apply_profile(14, BASE + '\n[update]\ndelay_minutes = "a day"\n')

    assert outcome.error == "[update] delay_minutes is str, expected int"
    assert applier.live_update.delay_minutes == 1440


def test_an_applier_without_the_update_object_does_not_own_that_section():
    """No `live_update` means the section is neither checked nor applied — stated, not implied."""
    applier = ConfigApplier(_live())

    outcome = applier.apply_profile(15, BASE + '\n[update]\ndelay_minutes = "a day"\n')

    assert outcome.error is None
    assert outcome.update_applied == []


def test_describe_names_what_moved():
    applier = ConfigApplier(_live(), live_update=_live_update())

    outcome = applier.apply_profile(
        16, BASE.replace("max_tokens = 100", "max_tokens = 900") + "\n[update]\ndelay_minutes = 60\n"
    )

    line = describe(outcome)
    assert "changed=max_tokens" in line
    assert "[update] changed=delay_minutes" in line


def test_a_rejected_profile_is_described_as_a_rejection():
    line = describe(ConfigApplier(_live()).apply_profile(17, "nonsense = = 1"))

    assert line.startswith("rejected (previous config kept): ")


def test_a_model_change_is_described_as_traveling_the_switch_path():
    outcome = ConfigApplier(_live()).apply_profile(
        18, BASE.replace('model = "model-a"', 'model = "model-b"')
    )

    assert "model→model-b (via the /model path)" in describe(outcome)


# ── the act half: the daemon ─────────────────────────────────────────


def _server(text: str = BASE) -> EmrgServer:
    """A real server, with the one seam a test replaces: where its key comes from."""
    server = EmrgServer(_live(text))
    server._config_service_auth = lambda: rc.AuthRecord(
        token="tok", machine_id="machine-1", login="me"
    )
    return server


def _snapshot(
    body: str = BASE, *, name: str = "work", rev: int = 3, select: bool = True
) -> rc.ConfigSnapshot:
    return rc.ConfigSnapshot(
        profiles=(rc.Profile(name=name, body=body, rev=rev),),
        active=name if select else None,
    )


def _service(monkeypatch, *, snapshot=None, error=None) -> dict:
    """Replace the daemon's service object; answer one snapshot, or raise one refusal."""
    seen = {"asks": 0}

    class Fake:
        def __init__(self, auth, *, client=None, timeout=None):
            self.auth = auth

        def fetch(self):
            seen["asks"] += 1
            if error is not None:
                raise error
            return snapshot

    monkeypatch.setattr(rc, "RemoteConfig", Fake)
    return seen


def _frames(server: EmrgServer) -> list:
    """Collect what the daemon broadcasts, instead of crossing a socket."""
    sent: list = []

    async def broadcast(data, exclude=None):
        sent.append(data)

    server._broadcast_all = broadcast
    return sent


def test_the_daemon_applies_the_active_profile(monkeypatch):
    server = _server()
    _service(monkeypatch, snapshot=_snapshot(BASE.replace("max_tokens = 100", "max_tokens = 777")))

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome is not None and outcome.error is None
    assert outcome.applied == ["max_tokens"]
    assert server.llm.config.max_tokens == 777


def test_the_daemon_remembers_which_profile_it_runs_on(monkeypatch):
    server = _server()
    _service(monkeypatch, snapshot=_snapshot(name="work", rev=5))

    asyncio.run(server._apply_active_profile())

    assert server._active_profile == "work"
    assert server._active_rev == 5
    assert server._unconfigured is None


def test_a_profile_that_moves_max_tool_rounds_mirrors_it(monkeypatch):
    """The daemon snapshots this at construction, so an apply has to move it here too — or
    the tool loop keeps the old limit while the configuration says otherwise."""
    server = _server()
    _service(monkeypatch, snapshot=_snapshot(BASE + "max_tool_rounds = 42\n"))

    outcome = asyncio.run(server._apply_active_profile())

    assert "max_tool_rounds" in outcome.applied
    assert server._max_tool_rounds == 42
    assert server.llm.config.max_tool_rounds == 42


def test_a_rejected_profile_leaves_the_daemon_where_it_was(monkeypatch):
    server = _server()
    _service(
        monkeypatch, snapshot=_snapshot(BASE.replace("max_tokens = 100", 'max_tokens = "lots"'))
    )

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome is not None and outcome.error is not None
    assert server.llm.config.max_tokens == 100
    assert server._active_profile is None, "a refused profile is not the one this machine runs on"


def test_a_model_change_travels_the_switch_path(monkeypatch):
    """The frame is `model_set`, not `config_applied`: a real model change must invalidate
    the usage anchors and re-resolve `context_window`, and only that path does it."""
    server = _server()
    server._usage_anchors["s1"] = (1000, 900)
    sent = _frames(server)
    _service(
        monkeypatch, snapshot=_snapshot(BASE.replace('model = "model-a"', 'model = "model-b"'))
    )

    asyncio.run(server._apply_active_profile())

    assert [frame["type"] for frame in sent] == ["model_set"]
    assert server.llm.config.model == "model-b"
    assert server._usage_anchors == {}, "anchors must be invalidated by a model change"


def test_a_vision_profile_reaches_the_clients_that_display_it(monkeypatch):
    """A client holds the last vision value it was told, and an apply is neither a `pong`
    nor a `model_set`, so the frame has to be sent on the daemon's own initiative."""
    server = _server()
    sent = _frames(server)
    _service(monkeypatch, snapshot=_snapshot(BASE + "vision = true\n"))

    asyncio.run(server._apply_active_profile())

    assert [frame["type"] for frame in sent] == ["config_applied"]
    assert sent[0]["vision"] is True
    assert sent[0]["applied"] == ["vision", "vision_default"]
    assert "context_window" not in sent[0], "the payload carries what a client reads, and no more"
    assert "vision_source" not in sent[0], "an apply resolves nothing, so it names no source"


def test_a_profile_no_client_displays_is_not_broadcast(monkeypatch):
    """`BROADCAST_ON_APPLY` is the trigger and the payload in one place: something a client
    shows moved, or nothing is sent."""
    server = _server()
    sent = _frames(server)
    _service(
        monkeypatch,
        snapshot=_snapshot(BASE.replace("context_window = 1000", "context_window = 2048")),
    )

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome.applied == ["context_window"]
    assert server.llm.config.context_window == 2048, "the value still lands — only the frame is absent"
    assert sent == []


def test_no_active_profile_leaves_the_daemon_unconfigured(monkeypatch):
    server = _server()
    _service(monkeypatch, snapshot=_snapshot(select=False))

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome is None
    assert server._unconfigured is not None
    assert server._unconfigured.kind == "no_active_profile"
    assert server.llm.config.max_tokens == 100


def test_not_logged_in_asks_nobody(monkeypatch):
    server = _server()
    server._config_service_auth = lambda: None
    seen = _service(monkeypatch, snapshot=_snapshot())

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome is None
    assert seen["asks"] == 0, "a machine with no key file has nothing to ask the service"
    assert "not_logged_in" in (server._config_service_error or "")


def test_an_unreachable_service_is_logged_once(monkeypatch, caplog):
    """One unreachable service owns one log line, not one per refused task."""
    server = _server()
    _service(monkeypatch, error=rc.RemoteConfigError("unreachable", detail="no route"))

    with caplog.at_level(logging.WARNING, logger="emrg.server"):
        asyncio.run(server._apply_active_profile())
        asyncio.run(server._apply_active_profile())

    lines = [r for r in caplog.records if "no configuration from the service" in r.getMessage()]
    assert len(lines) == 1
    assert "unreachable" in (server._config_service_error or "")


def test_the_daemons_own_applier_owns_both_sections():
    """The construction that ships, not one a fixture built: dropping `live_update=` here
    would leave the `[update]` section applied in appearance only."""
    server = _server()

    assert server._config_applier.live is server.llm.config
    assert server._config_applier.live_update is server._update_config


def test_a_healthy_apply_clears_the_recorded_failure(monkeypatch):
    server = _server()
    _service(monkeypatch, error=rc.RemoteConfigError("timeout", detail="no answer"))
    asyncio.run(server._apply_active_profile())
    assert "timeout" in (server._config_service_error or "")

    _service(monkeypatch, snapshot=_snapshot(BASE.replace("max_tokens = 100", "max_tokens = 555")))
    asyncio.run(server._apply_active_profile())

    assert server._config_service_error is None
    assert server.llm.config.max_tokens == 555


def test_a_service_answer_this_side_cannot_use_is_a_state_not_an_exception(monkeypatch):
    """This runs between a write and its reply, so a refusal is recorded and never raised."""
    server = _server()
    _service(monkeypatch, error=ValueError("the service object itself broke"))

    outcome = asyncio.run(server._apply_active_profile())

    assert outcome is None
    assert server._config_service_error is not None


# ── startup: the one read that decides what this process runs on ─────


def _client_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _key_file(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "auth.json"
    fields = {"token": "tok-1", "machine_id": "machine-1", "login": "me"}
    fields.update(overrides)
    rc.write_auth(rc.AuthRecord(**fields), path)
    return path


def _config_reply(body: str = SERVICE_ONLY, *, name: str = "work", rev: int = 4, active=True):
    return {
        "profiles": [{"name": name, "body": body, "rev": rev}],
        "active": {"name": name, "rev": rev} if active else None,
    }


def test_startup_takes_the_active_profile_from_the_service(tmp_path):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_config_reply())

    cfg = ca.load_config_for_startup(
        auth_path=_key_file(tmp_path), client=_client_for(handler)
    )

    assert cfg.llm.model == "service-model"
    assert cfg.llm.max_tokens == 321
    assert str(seen[0].url) == f"{rc.DEFAULT_BASE_URL}{rc.API_PREFIX}/config"
    assert seen[0].method == "GET"
    assert seen[0].headers["authorization"] == "Bearer tok-1"
    assert seen[0].headers[rc.MACHINE_HEADER] == "machine-1"


def test_startup_without_a_key_file_asks_nobody(tmp_path):
    asked: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=_config_reply())

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(
            auth_path=tmp_path / "no-auth.json", client=_client_for(handler)
        )

    assert caught.value.kind == "not_logged_in"
    assert caught.value.base_url == rc.DEFAULT_BASE_URL
    assert asked == []


def test_startup_names_the_status_the_service_refused_with(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="nope")

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(auth_path=_key_file(tmp_path), client=_client_for(handler))

    assert caught.value.kind == "unauthorized"
    assert caught.value.status == 401
    assert rc.DEFAULT_BASE_URL in str(caught.value)
    assert "401" in str(caught.value)


def test_startup_reports_a_timeout_as_a_timeout(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no answer")

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(auth_path=_key_file(tmp_path), client=_client_for(handler))

    assert caught.value.kind == "timeout"
    assert caught.value.status is None


def test_startup_refuses_a_key_file_it_cannot_read(tmp_path):
    """A directory where the key belongs is `bad_token_file`, and it asks nobody."""
    target = tmp_path / "auth.json"
    target.mkdir()

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(
            auth_path=target, client=_client_for(lambda request: httpx.Response(200))
        )

    assert caught.value.kind == "bad_token_file"


def test_startup_with_no_selected_profile_says_so(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_config_reply(active=False))

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(auth_path=_key_file(tmp_path), client=_client_for(handler))

    assert caught.value.kind == "no_active_profile"


def test_startup_refuses_profile_text_it_cannot_parse(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_config_reply(body="this is not toml"))

    with pytest.raises(ca.StartupConfigError) as caught:
        ca.load_config_for_startup(auth_path=_key_file(tmp_path), client=_client_for(handler))

    assert caught.value.kind == "unparseable"
    assert "work" in caught.value.detail


def test_startup_parses_the_text_with_the_config_modules_own_parser(tmp_path):
    """One parser, or a new `[llm]` field reaches a started daemon and not a running one."""
    text = BASE + '\n[[llm.models]]\nname = "m2"\nmodel = "m2"\nvision = true\n'

    cfg = ca.load_config_for_startup(
        auth_path=_key_file(tmp_path),
        client=_client_for(lambda request: httpx.Response(200, json=_config_reply(body=text))),
    )

    assert cfg == parse_config(text)


def test_the_daemon_startup_path_uses_this_loader():
    """The caller that matters: the daemon must not resolve a configuration any other way."""
    source = Path(ca.__file__).with_name("__main__.py").read_text(encoding="utf-8")

    assert "load_config_for_startup()" in source
    assert "from emrg.config import load_config" not in source
