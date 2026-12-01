"""The daemon's client for the configuration service (issue #3277).

The configuration file has four readers and three writers, and when two of them disagree
nothing on screen says which copy counts. `docs/config-service.html` moves that
configuration to `https://app.args.fun/emrg` and makes the daemon the only reader and
writer, so both clients ask the daemon. This module is the daemon's half of that
conversation: it holds the token, speaks the design's six endpoints, and gives every
refusal a name its caller can act on. Three of the six carry the token; the device
login's two and the health check run before one exists, which is why they take a
``base_url`` rather than an :class:`AuthRecord`.

**Sync, not async, and the choice is load-bearing.** The two callers are a startup that
runs before an event loop exists (`emrg/server/__main__.py`) and daemon commands that run
on one; a single sync client serves both, and a command wraps a call in
`asyncio.to_thread`. An async client would force the startup path to build a loop of its
own and force every test through `asyncio.run` — this suite has no `pytest-asyncio`.

**Every refusal has a name.** One `except` answering "the request failed" would erase the
difference between a dead token (401), another machine's newer copy (409), text that will
not parse (422), a body over the service's limit (413), and a network that is not there.
Those decide what the screen says and whether a save is retried, so the difference is
carried in :attr:`RemoteConfigError.kind` rather than flattened into a message.

**A 409 is a refusal, never a retry.** The service hands back its own current copy along
with the conflict; that copy is what the caller shows. Re-sending with the server's rev
would silently discard whatever the other machine wrote, which is the one outcome the
`if_rev` exists to prevent.

**Text, not a schema.** The wire body of a configuration is TOML text, so the daemon's
:func:`emrg.config.parse_config` and the GUI's own TOML reader both keep working unchanged.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx

from emrg.config import CONFIG_FILE_MODE, auth_file, read_config_text
from emrg.memory import NotARegularFile
from emrg.server.atomic import atomic_write_bytes
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

#: Where the service lives. One default so the host never has to type an address, and
#: :attr:`AuthRecord.base_url` records whichever address the login actually used, so a
#: host pointed somewhere else keeps that address.
DEFAULT_BASE_URL = "https://app.args.fun"

#: The prefix every endpoint sits under (`docs/config-service.html` §05).
API_PREFIX = "/emrg/api"

#: How often the service is asked whether the configuration moved (§09).
#:
#: It is a poll rather than a long-poll because an idle instance must not hold a
#: connection open for hours, and the number is the design's own.
POLL_INTERVAL_SECONDS = 30.0

#: One request's bound. A save that has not answered in ten seconds is a network that is
#: not answering; the caller says so instead of blocking the thread on it.
REQUEST_TIMEOUT_SECONDS = 10.0

#: The service refuses a configuration over 200 KB (§05). Stated on this side too, so a
#: save that would certainly be refused can say so before it is sent — the host learns
#: the answer in the same second they asked, not after a round trip.
MAX_CONFIG_BYTES = 200 * 1024


@dataclass(frozen=True)
class AuthRecord:
    """The key file's content: which service, and who is logged in.

    ``user_id`` is a string because the service's JSON number is not this side's to
    interpret: it is an identifier, never arithmetic, and comparing it as text is what
    keeps ``7`` and ``"7"`` from being two different people.
    """

    base_url: str
    token: str
    login: str = ""
    user_id: str = ""


@dataclass(frozen=True)
class ConfigRevision:
    """One revision of the configuration as the service holds it.

    ``rev`` is the whole of the concurrency control: a save names the revision it read,
    and the service refuses a save whose revision is no longer current. ``updated_at`` is
    the service's clock, carried for the screen rather than for any decision here.
    """

    rev: int
    toml: str
    updated_at: str = ""


@dataclass(frozen=True)
class ServiceHealth:
    """The service's answer about whether it can serve (§05).

    ``ready: false`` is a ``200``, not a refusal: a service with no GitHub client id still
    boots and names the fields it lacks here, so a caller shows this rather than catching
    it. ``missing`` is a tuple so the record stays comparable by value, which is what the
    readings of it rest on.
    """

    ready: bool
    missing: tuple[str, ...] = ()
    version: str = ""


class RemoteConfigError(Exception):
    """One named refusal, with what the caller needs to act on it.

    ``kind`` is one of:

    ``not_logged_in``
        No key file, so there is nothing to send. The answer is a login, not a retry.
    ``bad_token_file``
        The key file exists and cannot be read as a record. Also a login, but worth
        naming differently — a corrupt file is a defect, not a fresh install.
    ``unauthorized``
        The service refused the token (401). The token was revoked or has expired.
    ``conflict``
        Someone else wrote first (409). :attr:`current` carries the service's copy.
    ``too_large``
        Over :data:`MAX_CONFIG_BYTES`, refused locally (413 from the service is the same
        kind, because the caller's answer does not differ).
    ``bad_toml``
        The service could not parse the text (422).
    ``timeout`` / ``unreachable``
        The request did not answer, or no connection could be made. Different kinds
        because a timeout may be worth retrying and a refusal to connect usually is not.
    ``bad_response``
        A reply this side cannot use: not JSON, or a success missing a field.
    ``pending`` / ``slow_down`` / ``expired`` / ``denied`` / ``not_enabled``
        The device login's answers (§05), which are steps of one flow rather than
        failures. ``retry_after`` carries the service's interval where it gave one.
    ``bad_request``
        A command's own message was unusable — ``set_config`` with no integer ``if_rev``,
        ``login_poll`` with no ``device_code``. Not the service's answer: nothing was sent.
    ``unreadable``
        The local configuration file exists and cannot be read (a directory or a FIFO in
        its place). Named rather than raised, because the command still has to answer.
    ``unwritable``
        The key file could not be written after the service accepted the login.
    """

    def __init__(
        self,
        kind: str,
        *,
        status: Optional[int] = None,
        detail: str = "",
        current: Optional[ConfigRevision] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        self.kind = kind
        self.status = status
        self.detail = detail
        self.current = current
        self.retry_after = retry_after
        parts = [kind]
        if status is not None:
            parts.append(f"HTTP {status}")
        if detail:
            parts.append(detail)
        super().__init__(": ".join(parts))

    def as_dict(self) -> dict[str, Any]:
        """The shape a protocol command can send without leaking the traceback.

        A client needs the kind to choose its words, the status to show, and — on a
        conflict — the revision it should now be showing. It never needs ``detail``,
        which quotes response text and is for the daemon's log.
        """
        out: dict[str, Any] = {"ok": False, "kind": self.kind, "status": self.status}
        if self.retry_after is not None:
            # The login flow's ``pending`` and ``slow_down`` answers carry a length of
            # time, and it is the service's, not a constant on this side. A client showing
            # a countdown has nowhere else to get it.
            out["retry_after"] = self.retry_after
        if self.current is not None:
            out["rev"] = self.current.rev
            out["toml"] = self.current.toml
            out["updated_at"] = self.current.updated_at
        return out


def _refuse_non_regular(path: Path) -> None:
    """Refuse a key file that is not a regular file, naming its kind.

    The same rule the config readers follow (`emrg.config._refuse_non_regular`), stated
    with this file's own message rather than called, because the sentence a caller reads
    should name the subject they can open: a FIFO here blocks at the open until a peer
    appears, and the login would wait for ever instead of answering.
    """
    kind = non_regular_kind(path)
    if kind:
        raise NotARegularFile(
            f"{path} is {kind}, not a regular file. This reader opens the service key "
            f"directly, and opening it blocks until a peer appears."
        )


def read_auth(path: Optional[Path] = None) -> Optional[AuthRecord]:
    """Read the key file; ``None`` means no login has happened yet.

    A missing file is the ordinary fresh-install answer and is not an error. A file that
    exists and will not parse raises ``bad_token_file`` instead of also answering
    ``None``: the two states call for the same next step but for different words, and the
    one that hides a corrupt file behind "not logged in" is the one nobody investigates.
    """
    target = auth_file() if path is None else Path(path)
    try:
        _refuse_non_regular(target)
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RemoteConfigError(
            "bad_token_file", detail=f"{target} is not JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise RemoteConfigError(
            "bad_token_file", detail=f"{target} holds {type(data).__name__}, not an object"
        )
    base_url = data.get("base_url")
    token = data.get("token")
    if not isinstance(base_url, str) or not base_url.strip():
        raise RemoteConfigError("bad_token_file", detail=f"{target} names no service address")
    if not isinstance(token, str) or not token.strip():
        raise RemoteConfigError("bad_token_file", detail=f"{target} holds no token")
    return AuthRecord(
        base_url=base_url.strip(),
        token=token,
        login=str(data.get("login") or ""),
        user_id=str(data.get("user_id") or ""),
    )


def write_auth(record: AuthRecord, path: Optional[Path] = None) -> Path:
    """Write the key file at :data:`emrg.config.CONFIG_FILE_MODE`, atomically.

    The mode is the config file's constant rather than a second ``0o600``: both files hold
    a secret on this machine, and two spellings of one rule drift into two answers the day
    one of them moves.

    The write goes through :func:`emrg.server.atomic.atomic_write_bytes` — the tree's one
    atomic text writer, whose ``os.chmod`` happens on the temporary file before the
    ``os.replace``, so the key is never on disk at a wider mode and a reader never sees a
    half-written record.
    """
    target = auth_file() if path is None else Path(path)
    payload = json.dumps(
        {
            "base_url": record.base_url,
            "token": record.token,
            "login": record.login,
            "user_id": record.user_id,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write_bytes(payload, target, mode=CONFIG_FILE_MODE)
    return target


def clear_auth(path: Optional[Path] = None) -> bool:
    """Remove the key file; ``False`` when there was none to remove.

    Logout is this call and nothing more on this side: the service's own session is
    revoked first by :meth:`RemoteConfig.logout`, and a machine that still holds a token
    it cannot use is a worse answer than one that holds none.
    """
    target = auth_file() if path is None else Path(path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def _url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + API_PREFIX + path


def _json_object(response: httpx.Response, *, what: str) -> dict:
    """The reply's JSON object, or ``bad_response`` naming what failed."""
    try:
        body = response.json()
    except ValueError as exc:
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=f"{what}: {exc}"
        ) from exc
    if not isinstance(body, dict):
        raise RemoteConfigError(
            "bad_response",
            status=response.status_code,
            detail=f"{what}: body is {type(body).__name__}, not an object",
        )
    return body


def _revision_of(body: dict, *, status: int, what: str) -> ConfigRevision:
    """Read ``{rev, toml, updated_at}``, or refuse rather than half-use it."""
    rev = body.get("rev")
    toml_text = body.get("toml")
    # `True` is an `int` in Python, and a service answering `"rev": true` would otherwise
    # pass as revision 1 — a conflict check built on a boolean is a check that never fires.
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise RemoteConfigError("bad_response", status=status, detail=f"{what}: no integer rev")
    if not isinstance(toml_text, str):
        raise RemoteConfigError("bad_response", status=status, detail=f"{what}: no toml text")
    return ConfigRevision(rev=rev, toml=toml_text, updated_at=str(body.get("updated_at") or ""))


def _send(
    method: str,
    url: str,
    *,
    client: Optional[httpx.Client],
    timeout: float,
    headers: Optional[dict[str, str]] = None,
    json_body: Optional[dict] = None,
) -> httpx.Response:
    """One request, with the two network failures given their own names."""
    owns = client is None
    http = client if client is not None else httpx.Client(timeout=timeout)
    try:
        return http.request(method, url, headers=headers, json=json_body, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise RemoteConfigError("timeout", detail=f"{method} {url}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise RemoteConfigError("unreachable", detail=f"{method} {url}: {exc}") from exc
    finally:
        if owns:
            http.close()


class RemoteConfig:
    """The daemon's conversation with the service, as one logged-in identity.

    Holds no state the service owns: the revision it last saw belongs to the caller that
    applies configuration, so this object can be constructed per request without losing
    anything. The token is what it carries, and the token is read once by
    :func:`read_auth` and passed in.
    """

    def __init__(
        self,
        auth: AuthRecord,
        *,
        client: Optional[httpx.Client] = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.auth = auth
        self._client = client
        self._timeout = timeout

    def fetch(self) -> ConfigRevision:
        """``GET /emrg/api/config`` — the configuration as the service holds it."""
        response = _send(
            "GET",
            _url(self.auth.base_url, "/config"),
            client=self._client,
            timeout=self._timeout,
            headers={"authorization": f"Bearer {self.auth.token}"},
        )
        if response.status_code == 401:
            raise RemoteConfigError(
                "unauthorized",
                status=401,
                detail="the service refused this token — log in again",
            )
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )
        return _revision_of(
            _json_object(response, what="GET /config"), status=200, what="GET /config"
        )

    def save(self, toml_text: str, *, if_rev: int) -> int:
        """``PUT /emrg/api/config`` — write one revision, and answer the new ``rev``.

        ``if_rev`` is the revision the caller read. A service that answers 409 is telling
        the caller that another machine wrote first, and its current copy travels back on
        the error rather than being applied here.
        """
        size = len(toml_text.encode("utf-8"))
        if size > MAX_CONFIG_BYTES:
            raise RemoteConfigError(
                "too_large", detail=f"{size} bytes > {MAX_CONFIG_BYTES} — refused before sending"
            )
        response = _send(
            "PUT",
            _url(self.auth.base_url, "/config"),
            client=self._client,
            timeout=self._timeout,
            headers={"authorization": f"Bearer {self.auth.token}"},
            json_body={"toml": toml_text, "if_rev": if_rev},
        )
        if response.status_code == 200:
            body = _json_object(response, what="PUT /config")
            rev = body.get("rev")
            if not isinstance(rev, int) or isinstance(rev, bool):
                raise RemoteConfigError(
                    "bad_response", status=200, detail="PUT /config: no integer rev"
                )
            return rev
        if response.status_code == 401:
            raise RemoteConfigError(
                "unauthorized",
                status=401,
                detail="the service refused this token — log in again",
            )
        if response.status_code == 409:
            current: Optional[ConfigRevision] = None
            try:
                current = _revision_of(
                    _json_object(response, what="PUT /config (409)"),
                    status=409,
                    what="PUT /config (409)",
                )
            except RemoteConfigError:
                # A 409 whose body this side cannot read is still a refusal. Losing the
                # server's copy costs the caller a re-read; treating the reply as a
                # success would cost it the other machine's write.
                current = None
            raise RemoteConfigError("conflict", status=409, current=current)
        if response.status_code == 413:
            raise RemoteConfigError("too_large", status=413, detail=response.text[:200])
        if response.status_code == 422:
            raise RemoteConfigError("bad_toml", status=422, detail=response.text[:200])
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )

    def logout(self) -> None:
        """``POST /emrg/api/auth/logout`` — revoke this token on the service."""
        response = _send(
            "POST",
            _url(self.auth.base_url, "/auth/logout"),
            client=self._client,
            timeout=self._timeout,
            headers={"authorization": f"Bearer {self.auth.token}"},
            json_body=None,
        )
        if response.status_code == 401:
            raise RemoteConfigError("unauthorized", status=401, detail="already logged out")
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )


def request_device_code(
    base_url: str = DEFAULT_BASE_URL,
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """``POST /emrg/api/auth/github/device/code`` — the code to show the host.

    Answers the four fields the screen needs. ``503`` is the service saying it has no
    GitHub client id configured, which is the server operator's problem and is named
    ``not_enabled`` so the screen can say that rather than "login failed".
    """
    response = _send(
        "POST",
        _url(base_url, "/auth/github/device/code"),
        client=client,
        timeout=timeout,
        json_body={},
    )
    if response.status_code == 503:
        raise RemoteConfigError("not_enabled", status=503, detail=response.text[:200])
    if response.status_code != 200:
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )
    body = _json_object(response, what="POST device/code")
    device_code = body.get("device_code")
    user_code = body.get("user_code")
    verification_uri = body.get("verification_uri")
    if not all(isinstance(v, str) and v.strip() for v in (device_code, user_code, verification_uri)):
        # A 200 with nothing to show is not a success: with no code displayed there is no
        # next step, and a screen waiting on one would wait for ever.
        raise RemoteConfigError(
            "bad_response", status=200, detail="device/code answered without a usable code"
        )
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": verification_uri,
        "expires_in": _positive(body.get("expires_in"), 900),
        "interval": _positive(body.get("interval"), 5),
    }


def poll_device_token(
    base_url: str,
    device_code: str,
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> AuthRecord:
    """``POST /emrg/api/auth/github/device/token`` — one step of the login.

    One question and one answer, never a loop: the interval belongs to the service and
    the timer to the caller (a command answers one poll, so the screen can cancel it).

    Answers an :class:`AuthRecord` on success — the very object :func:`write_auth` takes,
    so there is no intermediate shape to keep in step. Every other answer is a
    :class:`RemoteConfigError` whose kind is the flow's next step.
    """
    response = _send(
        "POST",
        _url(base_url, "/auth/github/device/token"),
        client=client,
        timeout=timeout,
        json_body={"device_code": device_code},
    )
    if response.status_code == 200:
        body = _json_object(response, what="POST device/token")
        token = body.get("token")
        if not isinstance(token, str) or not token.strip():
            raise RemoteConfigError(
                "bad_response", status=200, detail="device/token answered without a token"
            )
        return AuthRecord(
            base_url=base_url,
            token=token,
            login=str(body.get("login") or ""),
            user_id=str(body.get("user_id") or ""),
        )
    if response.status_code == 202:
        raise RemoteConfigError(
            "pending",
            status=202,
            retry_after=_optional_positive(_json_or_empty(response).get("interval")),
        )
    if response.status_code == 429:
        raise RemoteConfigError(
            "slow_down",
            status=429,
            retry_after=_optional_positive(_json_or_empty(response).get("interval")),
        )
    if response.status_code == 410:
        raise RemoteConfigError("expired", status=410, detail="the code expired — ask for a new one")
    if response.status_code == 403:
        raise RemoteConfigError("denied", status=403, detail="the authorization was refused")
    raise RemoteConfigError(
        "bad_response", status=response.status_code, detail=response.text[:200]
    )


def service_health(
    base_url: str = DEFAULT_BASE_URL,
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> ServiceHealth:
    """``GET /emrg/api/health`` — whether the service can serve, before anyone logs in.

    The design answers ``200`` either way: global configuration is missing, and a missing
    GitHub client id reports itself as ``ready: false`` with the fields it lacks instead of
    stopping the process (§05). So this is rendered, never caught.

    No token is sent, and that is the point. The state the call exists for — a fresh
    install with no key file, a host asking whether the address is even right — has none
    to send, and an answer that depended on who asked would be silent exactly then.
    """
    response = _send(
        "GET",
        _url(base_url, "/health"),
        client=client,
        timeout=timeout,
    )
    if response.status_code != 200:
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )
    body = _json_object(response, what="GET /health")
    ready = body.get("ready")
    # A missing ``ready`` read as ready is the check answering nothing: only a real
    # boolean says the service looked at itself. ``ready: 1`` belongs here for the same
    # reason ``rev: true`` does elsewhere — an ``int`` that passes ``isinstance`` and
    # means the opposite of what the reader takes from it.
    if not isinstance(ready, bool):
        raise RemoteConfigError(
            "bad_response", status=200, detail="GET /health: no boolean ready"
        )
    missing = body.get("missing")
    if missing is None:
        lacked: tuple[str, ...] = ()
    elif isinstance(missing, list):
        lacked = tuple(str(item) for item in missing)
    else:
        raise RemoteConfigError(
            "bad_response",
            status=200,
            detail=f"GET /health: missing is {type(missing).__name__}, not a list",
        )
    return ServiceHealth(ready=ready, missing=lacked, version=str(body.get("version") or ""))


def _json_or_empty(response: httpx.Response) -> dict:
    """The reply's JSON object, or ``{}`` — for a body read only for an optional field."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _positive(raw: Any, default: int) -> int:
    """A positive integer out of the reply, or the documented default."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return default


def _optional_positive(raw: Any) -> Optional[float]:
    """A positive interval out of the reply, or ``None`` when it gave none."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return None


# ------------------------------------------------------------------ the protocol commands
#
# Issue #3277 item 2: five commands on the daemon, shaped like `github_status` and
# `github_connect` in `daemon.py` — one message in, one `*_result` frame out.
#
# Each is a plain function that **returns the frame's body** and never raises, so the
# daemon's side is a `to_thread` and a `_send`, and this whole layer is testable against
# `httpx.MockTransport` with no daemon, no socket and no service. The thread is not
# decoration: every one of these is a socket read with a ten-second bound, and this
# daemon's event loop serves every session on the machine.
#
# **The token never travels.** A frame says who is logged in, never the key itself. The key
# file is the one place the token lives; a frame goes to whichever client asked, and the
# words "which client" have no answer here.
#
# Every refusal is a :class:`RemoteConfigError` rendered through
# :meth:`RemoteConfigError.as_dict` — the shape a client can act on. The response text and
# the traceback stay in the daemon's log.


def command_get_config(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``get_config`` — the configuration as the daemon would read it, and its source.

    Two sources and one answer, and ``source`` says which the host is looking at:
    ``service`` when a key file exists (the service is then authoritative, and ``rev`` is
    the revision a save must name), and ``file`` otherwise — the self-hosted instance,
    which is why the local file stays a source at all.

    A ``file`` answer carries **no** ``rev``. Zero would be a revision no save could ever
    match, and a screen rendering it would offer a save that cannot work.
    """
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        # A key file that exists and cannot be read: a directory or a FIFO at that path
        # (`NotARegularFile` is an `OSError`), one this user may not open, or bytes that
        # are not UTF-8 (`UnicodeDecodeError` is a `ValueError`). The reader raises the
        # class the failure has; this layer promises a frame, so it answers one.
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        try:
            text = read_config_text()
        except (NotARegularFile, OSError) as exc:
            return RemoteConfigError("unreadable", detail=str(exc)).as_dict()
        return {"ok": True, "source": "file", "toml": text, "updated_at": ""}
    try:
        revision = RemoteConfig(auth, client=client).fetch()
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {
        "ok": True,
        "source": "service",
        "rev": revision.rev,
        "toml": revision.toml,
        "updated_at": revision.updated_at,
    }


def command_set_config(
    toml_text: Any, *, if_rev: Any, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``set_config`` — write one revision to the service, and answer the new ``rev``.

    ``if_rev`` is required and must be an ``int``. A save naming no revision is an
    unconditional overwrite, which is the one outcome the service's concurrency control
    exists to prevent — so a missing or non-integer value is refused as ``bad_request``
    rather than defaulted. The caller's next step differs, and it is "send one".

    Without a key file this refuses as ``not_logged_in``. The file is still a *source*
    (:func:`command_get_config`), but writing it from here needs a TOML serializer this
    tree does not have; the settings page's save path and what a self-hosted instance saves
    to are one decision, and they arrive with that page.
    """
    if not isinstance(toml_text, str):
        return RemoteConfigError(
            "bad_request",
            detail=f"set_config needs toml text, not {type(toml_text).__name__}",
        ).as_dict()
    if not isinstance(if_rev, int) or isinstance(if_rev, bool):
        return RemoteConfigError(
            "bad_request", detail=f"set_config needs an integer if_rev, got {if_rev!r}"
        ).as_dict()
    try:
        auth = read_auth()
        if auth is None:
            raise RemoteConfigError(
                "not_logged_in", detail="no key file — this machine has not logged in"
            )
        rev = RemoteConfig(auth, client=client).save(toml_text, if_rev=if_rev)
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        # The same family `get_config` absorbs, for the same reason: this function's
        # contract is a frame body, and a key file a host can create by accident must not
        # turn a save into a traceback in the daemon's log.
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return {"ok": True, "rev": rev}


def command_login_start(
    *, base_url: str = DEFAULT_BASE_URL, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``login_start`` — the code to show the host, and how long it lives (design §05)."""
    try:
        code = request_device_code(base_url, client=client)
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, **code}


def command_login_poll(
    device_code: Any,
    *,
    base_url: str = DEFAULT_BASE_URL,
    client: Optional[httpx.Client] = None,
) -> dict[str, Any]:
    """``login_poll`` — one step of the login, and the key file when it completes.

    One poll, never a loop. The timer belongs to the client, which is also the only side
    that can cancel it, so ``pending`` is an answer here rather than something to wait on —
    and it carries the service's own interval, in seconds, for the client's countdown.

    The frame answers *who* logged in. The token goes to the key file and stays there.
    """
    if not isinstance(device_code, str) or not device_code.strip():
        return RemoteConfigError(
            "bad_request", detail="login_poll needs the device_code login_start answered"
        ).as_dict()
    try:
        record = poll_device_token(base_url, device_code.strip(), client=client)
    except RemoteConfigError as exc:
        return exc.as_dict()
    try:
        write_auth(record)
    except (NotARegularFile, OSError) as exc:
        return RemoteConfigError("unwritable", detail=str(exc)).as_dict()
    return {
        "ok": True,
        "login": record.login,
        "user_id": record.user_id,
        "base_url": record.base_url,
    }


def command_logout(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``logout`` — revoke the token on the service, then forget it here.

    That order is the command. A service this machine cannot reach leaves the key file
    where it is and the refusal in the frame, so the host can retry; forgetting first would
    strand a live token on the service that nothing here can revoke.

    Two answers clear the local key even though the service said no:

    * ``unauthorized`` — the token is already dead there, which is the state logout was
      trying to reach. Keeping it would make every later ``get_config`` fail the same way.
    * ``bad_token_file`` — the key file cannot be read. Logout is the way out of a broken
      login too; a corrupt file that blocked it would leave the host with no path back to
      ``login_start`` except the filesystem.
    """
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        if exc.kind != "bad_token_file":
            return exc.as_dict()
        clear_auth()
        return {"ok": True, "was_logged_in": False, "cleared_unreadable_key": True}
    except (OSError, ValueError) as exc:
        # Unreadable rather than merely unparsable, and logout is still the way out of a
        # broken login: remove what can be removed. A directory is not a key file, so a
        # path this call cannot remove is answered instead of reported as cleared.
        try:
            clear_auth()
        except OSError:
            return RemoteConfigError(
                "unreadable",
                detail=f"{auth_file()} cannot be read or removed: {exc}",
            ).as_dict()
        return {"ok": True, "was_logged_in": False, "cleared_unreadable_key": True}
    if auth is None:
        return {"ok": True, "was_logged_in": False, "cleared_unreadable_key": False}
    try:
        RemoteConfig(auth, client=client).logout()
    except RemoteConfigError as exc:
        if exc.kind != "unauthorized":
            return exc.as_dict()
    return {"ok": True, "was_logged_in": clear_auth(), "cleared_unreadable_key": False}
