"""The daemon's client for the configuration service (issue #3277, design 2026-12-12).

Configuration lives in one row of the service's database and nowhere else. This machine
keeps two things: ``~/.emrg/global/auth.json`` — the token, the machine's own id, and the
login to show on screen (a logout empties the token and leaves the id) — and the
parsed configuration the daemon holds in memory. There
is no configuration file, no local copy to fall back on, and no second address to
configure: :data:`DEFAULT_BASE_URL` is the one address and :data:`API_PREFIX` the one
prefix.

**One document, several profiles.** The service holds a set of named profiles per
account; each profile's body is a whole TOML document, and a separate row records which
profile a given machine selected. A read therefore answers *all* the profiles plus the
active name, not one revision of one document.

**Sync, not async, and the choice is load-bearing.** The two callers are a startup that
runs before an event loop exists (`emrg/server/__main__.py`) and daemon commands that run
on one; a single sync client serves both, and a command wraps a call in
`asyncio.to_thread`.

**Every refusal has a name.** One `except` answering "the request failed" would erase the
difference between a dead token (401), a path the service cannot apply (400), a profile
that is not there (404), a body over the service's limit (413), a profile still selected
by a machine (409), and a network that is not there. Those decide what the screen says,
so the difference is carried in :attr:`RemoteConfigError.kind` rather than flattened into
a message.

**No conditional write.** A write names no revision and the service refuses none: whoever
writes last wins. Two machines editing one profile at the same moment is a loss the
design accepts, because a machine that does not poll cannot see the other write anyway.
A ``rev`` travels in every reply and is used for one thing only — the log line that says
which revision was applied.

**Text, not a schema.** A profile's body is TOML text, so the daemon's
:func:`emrg.config.parse_config` remains the only parser and a new configuration key
reaches the service without a migration.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote

import httpx

from emrg.config import CONFIG_FILE_MODE, auth_file, config_path, read_config_text
from emrg.memory import NotARegularFile
from emrg.server.atomic import atomic_write_bytes
from emrg.tools.base import non_regular_kind

logger = logging.getLogger(__name__)

#: Where the service lives. One address, spelled here and nowhere else: the design keeps
#: no ``base_url`` in ``auth.json``, so a host cannot point this machine at a second one.
DEFAULT_BASE_URL = "https://app.args.fun"

#: The prefix every endpoint sits under, before the service's own ``/emrg`` mount.
API_PREFIX = "/emrg/api"

#: One request's bound. A save that has not answered in ten seconds is a network that is
#: not answering; the caller says so instead of blocking the thread on it.
REQUEST_TIMEOUT_SECONDS = 10.0
#: The login endpoints wait on GitHub on this side of the wire, and the service gives that
#: wait ten seconds of its own before it answers. A client bound of the same ten seconds
#: therefore races the service and reports ``timeout`` for a login that is merely slow —
#: measured 2026-12-13 against app version 0.1.126, where a slow GitHub made the device
#: code request take 10.08 s and answer 502 while the client had already given up.
LOGIN_TIMEOUT_SECONDS = 25.0

#: One attempt's bound inside that budget. Measured 2026-12-13 against app 0.1.126: the
#: service's own call to GitHub answered 502 after 10.1 s three times in a row, then 200
#: with a code in 540 ms six times in a row. A failure of that shape is a moment, not a
#: state, and the service asks for exactly one thing in it — "try again". Without this the
#: host's click is reported as a dead login for a wait that healed itself in seconds.
LOGIN_ATTEMPT_TIMEOUT = 12.0
#: Below this much of the budget, a second attempt would only race the caller's own bound
#: (the screen allows 30 s, the daemon 25 s), so the refusal is the answer instead. Racing
#: it is the defect #3369 fixed one layer down.
LOGIN_RETRY_FLOOR_SECONDS = 3.0
#: No attempt cap: the budget is the only bound. A cap on top of it answered the host's
#: click with two tries (12 s + 12 s of a 25 s budget, the third leaving 1 s under the
#: floor) and then said the login had failed — measured 2026-12-13, where a degraded
#: service failed about four attempts in five and two tries therefore succeeded under half
#: the time. Retrying until the budget is spent costs the same 25 s and uses all of it.
#:
#: The least time between two attempts. A refusal that comes back at once costs no time,
#: so without this one click could send dozens of requests — and what they reach is the
#: service's own call to GitHub, which answers them with 429 (measured 2026-12-13). A
#: failure that already took longer than this waits for nothing.
LOGIN_RETRY_MIN_GAP_SECONDS = 1.0

#: The service refuses a profile over 200 KB. Stated on this side too, so a whole-document
#: write that would certainly be refused says so before it is sent.
MAX_CONFIG_BYTES = 200 * 1024

#: Which machine is asking. Sent only by the endpoints that answer "which profile does
#: *this* machine use" — the read, the switch, and the delete that must refuse while some
#: machine still selects the profile.
MACHINE_HEADER = "X-Emrg-Machine"

#: The profile an account gets when it has none — the service creates it on first login.
DEFAULT_PROFILE = "default"


@dataclass(frozen=True)
class AuthRecord:
    """The key file's content: who is logged in, and which machine this is.

    ``machine_id`` is generated once, at the first login on this machine
    (``m_YYMMDD_HHMM_xxxxxxxx``) and then kept — across logins and across a logout, which
    empties the token and leaves the id where it is (:func:`forget_token`). The account
    keys its machine rows by this id, so a logout that took it away would come back as a
    second machine with none of the selection this one had made. ``login`` is carried for
    the screen only: it is what the interface can say before the service has answered.
    """

    token: str
    machine_id: str = ""
    login: str = ""
    #: The account's key. ``login`` is a name GitHub lets its owner change; an
    #: address names the account by this one.
    user_id: str = ""


@dataclass(frozen=True)
class LoginGrant:
    """What a granted device-token poll answers: the key, and whose it is.

    The service names the account in the same reply (``{"token", "login", "user_id"}``).
    Dropping it made the key file's ``login`` a literal ``""`` and the login log line read
    ``(unread)`` for a login that had just succeeded, so nothing on this side could say
    which account the machine was on. Reading it back with a second request is not a
    substitute: the answer was already in hand when the token arrived.
    """

    token: str
    #: Empty only when the service did not name an account. Never invented here.
    login: str = ""
    #: The account's key, from the same reply. Empty when the service named none.
    user_id: str = ""


@dataclass(frozen=True)
class Profile:
    """One named configuration as the service holds it: a whole TOML document plus its ``rev``."""

    name: str
    body: str = ""
    rev: int = 0


@dataclass(frozen=True)
class ConfigSnapshot:
    """One read of the account: every profile, and the name this machine selected.

    ``active`` is a *name*, not a profile: the service answers it as ``{name, rev}`` and
    the body travels in :attr:`profiles`. :meth:`active_profile` is the join, and it
    answers ``None`` both when nothing is selected and when the selected name is not in
    the list — two states the caller handles the same way (ask the host to pick one) and
    cannot act on differently.
    """

    profiles: tuple[Profile, ...] = ()
    active: Optional[str] = None

    def profile(self, name: str) -> Optional[Profile]:
        """The profile called ``name``, or ``None``."""
        for entry in self.profiles:
            if entry.name == name:
                return entry
        return None

    @property
    def active_profile(self) -> Optional[Profile]:
        """The profile this machine selected, or ``None`` when it selected none."""
        if self.active is None:
            return None
        return self.profile(self.active)


@dataclass(frozen=True)
class ServiceHealth:
    """The service's answer about whether it can serve.

    ``ready: false`` is a ``200``, not a refusal: a service with no GitHub client id still
    boots and names the fields it lacks here, so a caller shows this rather than catching
    it. ``missing`` is a tuple so the record stays comparable by value.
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
        The service refused the token (401). It was revoked or has expired.
    ``bad_request``
        The service refused the change itself (400): a path the profile has not, or a
        value of the wrong TOML type.
    ``not_found``
        No such profile (404).
    ``in_use``
        The profile is some machine's active one, so deleting it would leave that machine
        with no configuration (409).
    ``no_active_profile``
        This machine has selected none. The answer is the picker, not a default.
    ``too_large``
        Over :data:`MAX_CONFIG_BYTES`, refused locally (413 from the service is the same
        kind, because the caller's answer does not differ).
    ``bad_toml``
        The service could not parse a whole-document write (400).
    ``timeout`` / ``unreachable``
        The request did not answer, or no connection could be made. Different kinds
        because a timeout may be worth retrying and a refusal to connect usually is not.
    ``bad_response``
        A reply this side cannot use: not JSON, or a success missing a field.
    ``upstream``
        The service answered 502/504: its own call to GitHub failed, after this side had
        already asked again. Nothing about the host's click was wrong, which is why this
        is not ``bad_response``.
    ``pending`` / ``slow_down`` / ``expired`` / ``denied`` / ``not_enabled``
        The device login's answers, which are steps of one flow rather than failures.
        ``retry_after`` carries the service's interval where it gave one.
    ``not_offered``
        The service answered 404 where the login endpoint belongs: it was deployed without
        its login half, or the address is not this service. ``not_enabled`` is the other
        refusal of the same shape — that one has the endpoint and lacks the GitHub app id.
    ``unreadable``
        A local file this call had to read exists and cannot be read (a directory or a
        FIFO in its place). Named rather than raised, because the command still answers.
    ``unwritable``
        The key file could not be written after the service accepted the login.
    """

    def __init__(
        self,
        kind: str,
        *,
        status: Optional[int] = None,
        detail: str = "",
        retry_after: Optional[float] = None,
    ) -> None:
        self.kind = kind
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
        parts = [kind]
        if status is not None:
            parts.append(f"HTTP {status}")
        if detail:
            parts.append(detail)
        super().__init__(": ".join(parts))

    def as_dict(self) -> dict[str, Any]:
        """The shape a protocol command can send without leaking the traceback.

        A client needs the kind to choose its words, the status to show, and — for the
        login flow — the interval to wait. It never needs ``detail``, which quotes
        response text and is for the daemon's log.

        So the log is written here, at the one point where ``detail`` stops existing: a
        line per failed configuration command printed ``detail=`` empty because the only
        copy had already been withheld (measured 2026-12-13 on a live v0.3.106 install,
        where every settings save was answered ``bad_request`` and nothing in the log
        named the reason). A step of the login flow carries no detail and logs nothing.
        """
        if self.detail:
            logger.warning("config refusal: %s", self)
        out: dict[str, Any] = {"ok": False, "kind": self.kind, "status": self.status}
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after
        return out


def _refuse_non_regular(path: Path) -> None:
    """Refuse a key file that is not a regular file, naming its kind.

    A FIFO here blocks at the open until a peer appears, and the login would wait for
    ever instead of answering.
    """
    kind = non_regular_kind(path)
    if kind:
        raise NotARegularFile(
            f"{path} is {kind}, not a regular file. This reader opens the service key "
            f"directly, and opening it blocks until a peer appears."
        )


def _read_key_file(target: Path) -> Optional[dict]:
    """The key file's object, or ``None`` when there is no file there.

    A file that will not parse, or that holds something other than an object, raises
    ``bad_token_file`` naming the path rather than answering ``None``: the two states call
    for the same next step but for different words, and the one that hides a corrupt file
    behind "not logged in" is the one nobody investigates.
    """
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
    return data


def read_auth(path: Optional[Path] = None) -> Optional[AuthRecord]:
    """Read the key file; ``None`` means this machine holds no token to spend.

    A missing file is the ordinary fresh-install answer and is not an error. Neither is a
    file whose token is empty: that is what a logout leaves, the machine's id kept in
    place with no key beside it (:func:`forget_token`), and calling it a fault would make
    every logout read like a broken login. A file that will not parse, or that holds no
    object, still raises ``bad_token_file``.

    ``machine_id`` is *not* required here. A reader that only wants to know who is logged
    in — the settings page's greeting — must keep working while the id is missing; the
    endpoints that need it say so themselves (:meth:`RemoteConfig._machine_headers`).
    """
    target = auth_file() if path is None else Path(path)
    data = _read_key_file(target)
    if data is None:
        return None
    token = data.get("token")
    if not isinstance(token, str) or not token.strip():
        return None
    return AuthRecord(
        token=token.strip(),
        machine_id=str(data.get("machine_id") or ""),
        login=str(data.get("login") or ""),
        user_id=str(data.get("user_id") or ""),
    )


def kept_machine_id(path: Optional[Path] = None) -> str:
    """The id this machine knows itself by, or ``""`` when the file names none.

    It answers while the file holds no token, which is exactly the state a logout leaves:
    the id outlives the login it arrived with. An unreadable file answers ``""`` as well —
    a caller that mints a fresh id loses a selection, never a secret.
    """
    target = auth_file() if path is None else Path(path)
    try:
        data = _read_key_file(target)
    except (RemoteConfigError, OSError, ValueError):
        return ""
    if data is None:
        return ""
    machine_id = data.get("machine_id")
    return (machine_id if isinstance(machine_id, str) else "").strip()


def write_auth(record: AuthRecord, path: Optional[Path] = None) -> Path:
    """Write the key file at :data:`emrg.config.CONFIG_FILE_MODE`, atomically.

    The mode is the configuration file's constant rather than a second ``0o600``: the key
    is a secret on this machine, and two spellings of one rule drift into two answers the
    day one of them moves. The write goes through
    :func:`emrg.server.atomic.atomic_write_bytes`, whose ``os.chmod`` happens on the
    temporary file before the ``os.replace``.
    """
    target = auth_file() if path is None else Path(path)
    payload = json.dumps(
        {
            "token": record.token,
            "machine_id": record.machine_id,
            "login": record.login,
            "user_id": record.user_id,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write_bytes(payload, target, mode=CONFIG_FILE_MODE)
    return target


def clear_auth(path: Optional[Path] = None) -> bool:
    """Remove the key file; ``False`` when there was none to remove."""
    target = auth_file() if path is None else Path(path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def forget_token(auth: AuthRecord, path: Optional[Path] = None) -> bool:
    """Drop the token, keep the machine's id; ``True`` when there was a key to drop.

    Unlinking the whole file took the id with it, and the account keys its machine rows by
    that id: the next login arrived as a second machine on a fresh row, with none of the
    selection this one had made. The revoked secret is the token, so the token is what
    goes — the file is rewritten with it empty and the id it already carried. Without an
    id there is nothing worth keeping and the file goes whole.
    """
    target = auth_file() if path is None else Path(path)
    if not auth.machine_id:
        return clear_auth(target)
    write_auth(AuthRecord(token="", machine_id=auth.machine_id), path=target)
    return True


def _url(path: str) -> str:
    return DEFAULT_BASE_URL.rstrip("/") + API_PREFIX + path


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


def _integer(body: Mapping[str, Any], key: str, *, status: int, what: str) -> int:
    """One required integer out of a reply.

    ``True`` is an ``int`` in Python, so ``isinstance(rev, int)`` alone would let a
    service answering ``"rev": true`` through as revision 1.
    """
    raw = body.get(key)
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise RemoteConfigError(
            "bad_response", status=status, detail=f"{what}: no integer {key}"
        )
    return raw


def _profile_of(entry: Any, *, status: int, what: str) -> Profile:
    """Read one ``{name, body, rev}`` row, or refuse rather than half-use it."""
    if not isinstance(entry, dict):
        raise RemoteConfigError(
            "bad_response",
            status=status,
            detail=f"{what}: a profile is {type(entry).__name__}, not an object",
        )
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RemoteConfigError(
            "bad_response", status=status, detail=f"{what}: a profile names nothing"
        )
    body = entry.get("body")
    if not isinstance(body, str):
        raise RemoteConfigError(
            "bad_response", status=status, detail=f"{what}: {name} carries no body"
        )
    return Profile(
        name=name.strip(), body=body, rev=_integer(entry, "rev", status=status, what=what)
    )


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


def _gap_before_retry(attempt_started: float, left: float) -> None:
    """Space two attempts apart, without spending budget on a wait that cannot fit.

    A refusal that came back at once is the case this exists for: without it one click
    sends as many requests as the budget allows and every one of them lands on the
    service's own GitHub call. A failure that already took longer than the gap waits for
    nothing.

    The wait is capped so it never eats :data:`LOGIN_RETRY_FLOOR_SECONDS`: a pause that
    spent the rest of the budget would end the login with the retry that pause existed to
    make worth having.
    """
    room = left - LOGIN_RETRY_FLOOR_SECONDS
    pause = min(LOGIN_RETRY_MIN_GAP_SECONDS - (time.monotonic() - attempt_started), room)
    if pause > 0:
        time.sleep(pause)


def _send_login(
    method: str,
    url: str,
    *,
    client: Optional[httpx.Client],
    timeout: float,
    json_body: Optional[dict] = None,
    what: str = "",
    headers: Optional[dict[str, str]] = None,
) -> httpx.Response:
    """One login request, obeying the service's own "try again" until the budget is spent.

    The bound it must respect is the *caller's*: the screen allows 30 s, the daemon 25 s
    (:data:`LOGIN_TIMEOUT_SECONDS`). So ``timeout`` is the whole budget here, not one
    attempt's bound: each attempt takes what is left, capped at
    :data:`LOGIN_ATTEMPT_TIMEOUT`, and a retry that would leave less than
    :data:`LOGIN_RETRY_FLOOR_SECONDS` is not started. Racing the caller's bound is exactly
    the defect #3369 closed, one layer up.

    Nothing caps the number of attempts: the budget does. A count on top of it threw the
    rest of the budget away — see :data:`LOGIN_RETRY_MIN_GAP_SECONDS`.

    Only two shapes are retried, and both mean "the request did not get through": a
    network error this side (:data:`RemoteConfigError` kinds ``timeout``/``unreachable``)
    and the service saying its own GitHub call failed (502/504). Everything else — 401,
    404, 410, 429, 503 for a missing client id — is an answer, and asking it again would
    only make the host wait longer for the same words.
    """
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        attempt_started = time.monotonic()
        response: Optional[httpx.Response] = None
        try:
            response = _send(
                method,
                url,
                client=client,
                timeout=min(LOGIN_ATTEMPT_TIMEOUT, max(deadline - time.monotonic(), 1.0)),
                headers=headers,
                json_body=json_body,
            )
        except RemoteConfigError as exc:
            left = deadline - time.monotonic()
            if exc.kind not in ("timeout", "unreachable") or left <= LOGIN_RETRY_FLOOR_SECONDS:
                raise
            logger.warning(
                "%s: %s on attempt %d, asking again (%.1fs of the budget left)",
                what or url,
                exc.kind,
                attempt,
                left,
            )
            _gap_before_retry(attempt_started, left)
            continue
        if response.status_code in (502, 504):
            left = deadline - time.monotonic()
            if left > LOGIN_RETRY_FLOOR_SECONDS:
                logger.warning(
                    "%s: HTTP %d on attempt %d, asking again (%.1fs of the budget left)",
                    what or url,
                    response.status_code,
                    attempt,
                    left,
                )
                _gap_before_retry(attempt_started, left)
                continue
            # Its body says "github did not answer usefully — try again". Named `upstream`
            # and not `bad_response`: the request was right, GitHub was not answering the
            # service, and the screen's sentence for that is a different one.
            raise RemoteConfigError(
                "upstream", status=response.status_code, detail=response.text[:200]
            )
        return response


#: A value a profile may carry at one path: a TOML leaf, or an array of leaves.
_TOML_LEAVES = (str, int, float, bool)


def _row_ok(row: Any) -> bool:
    """Whether ``row`` is one ``[[table]]`` row the service can write.

    A row is named leaves — ``{name = "a", vision = true}`` — and the service builds the array
    of tables out of exactly that shape. A value that is itself a table is refused there
    ("an object is not a value at a path"), so it is refused here too: one rule, answered
    before the request leaves the daemon.
    """
    if not isinstance(row, dict):
        return False
    return all(
        isinstance(value, _TOML_LEAVES)
        or (
            isinstance(value, (list, tuple))
            and all(isinstance(item, _TOML_LEAVES) for item in value)
        )
        for value in row.values()
    )


def _is_leaf(value: Any) -> bool:
    """Whether ``value`` is something the service can write at one path.

    An array is a leaf here on purpose, in **both** shapes the service takes: a list of
    scalars, and a list of tables. ``[[llm.models]]`` is one field from the form's side (the
    model list), so editing one row re-sends the whole array.

    2026-12-13: only the first shape was admitted, so every save that moved the model list
    was answered ``bad_request`` by this daemon while the service was ready to take it. The
    settings page turned that into "the configuration service refused one of these keys" and
    the value was not stored — the refusal named the wrong side, and the key it refused
    (``llm.models``) is the one the page is for.

    A mixed array is neither shape, and a bare object is not a value at a path: both stay
    refused.
    """
    if isinstance(value, _TOML_LEAVES):
        return True
    if isinstance(value, (list, tuple)):
        return all(isinstance(item, _TOML_LEAVES) for item in value) or all(
            _row_ok(item) for item in value
        )
    return False


def _path_ok(path: Any) -> bool:
    """Whether ``path`` reads as a dotted TOML key path."""
    if not isinstance(path, str) or not path:
        return False
    return all(segment and not segment.strip() != segment for segment in path.split("."))


class RemoteConfig:
    """The daemon's conversation with the service, as one logged-in identity.

    Holds no state the service owns: a ``rev`` it reads belongs to the caller that applies
    configuration, so this object can be constructed per request.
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

    def _token_headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.auth.token}"}

    def _machine_headers(self) -> dict[str, str]:
        """The token, plus which machine is asking.

        The id is required here rather than in :func:`read_auth` because it is exactly the
        endpoints that cannot answer without it which refuse: a key file written before
        the field existed is a login to redo, and the message says so.
        """
        if not self.auth.machine_id:
            raise RemoteConfigError(
                "bad_token_file",
                detail=(
                    "the key file names no machine_id — log in again so this machine can "
                    "be given one"
                ),
            )
        return {**self._token_headers(), MACHINE_HEADER: self.auth.machine_id}

    def _request(
        self,
        method: str,
        path: str,
        *,
        machine: bool,
        json_body: Optional[dict] = None,
    ) -> httpx.Response:
        return _send(
            method,
            _url(path),
            client=self._client,
            timeout=self._timeout,
            headers=self._machine_headers() if machine else self._token_headers(),
            json_body=json_body,
        )

    def _refuse_auth(self, response: httpx.Response) -> None:
        """Turn the two answers every endpoint shares into named refusals."""
        if response.status_code == 401:
            raise RemoteConfigError(
                "unauthorized",
                status=401,
                detail="the service refused this token — log in again",
            )

    def fetch(self) -> ConfigSnapshot:
        """``GET /emrg/api/config`` — every profile, and the one this machine selected."""
        response = self._request("GET", "/config", machine=True)
        self._refuse_auth(response)
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )
        what = "GET /config"
        body = _json_object(response, what=what)
        raw = body.get("profiles")
        if not isinstance(raw, list):
            raise RemoteConfigError(
                "bad_response",
                status=200,
                detail=f"{what}: profiles is {type(raw).__name__}, not a list",
            )
        profiles = tuple(_profile_of(item, status=200, what=what) for item in raw)
        active = body.get("active")
        if active is None:
            active_name: Optional[str] = None
        elif isinstance(active, dict):
            name = active.get("name")
            if not isinstance(name, str) or not name.strip():
                raise RemoteConfigError(
                    "bad_response", status=200, detail=f"{what}: active names no profile"
                )
            active_name = name.strip()
        else:
            raise RemoteConfigError(
                "bad_response",
                status=200,
                detail=f"{what}: active is {type(active).__name__}, not an object",
            )
        return ConfigSnapshot(profiles=profiles, active=active_name)

    def patch_profile(
        self,
        name: str,
        *,
        set_paths: Optional[Mapping[str, Any]] = None,
        unset: Optional[list[str]] = None,
    ) -> int:
        """``PATCH /emrg/api/config/profile/{name}`` — change the keys named, and no others.

        This is the everyday write, and the one property it must keep is that a key the
        caller did not name does not travel: not the service's comments, not its key
        order, not a key another machine just wrote.
        """
        payload = {"set": dict(set_paths or {}), "unset": list(unset or [])}
        response = self._request(
            "PATCH", f"/config/profile/{name}", machine=False, json_body=payload
        )
        self._refuse_auth(response)
        if response.status_code == 200:
            return _integer(
                _json_object(response, what="PATCH profile"),
                "rev",
                status=200,
                what="PATCH profile",
            )
        if response.status_code == 404:
            raise RemoteConfigError("not_found", status=404, detail=f"no profile {name!r}")
        if response.status_code == 413:
            raise RemoteConfigError("too_large", status=413, detail=response.text[:200])
        if response.status_code == 400:
            raise RemoteConfigError("bad_request", status=400, detail=response.text[:200])
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )

    def put_profile(self, name: str, body: str) -> int:
        """``PUT /emrg/api/config/profile/{name}`` — write the whole document.

        Two uses and no third: creating a profile, and the one-time migration that carries
        a pre-service ``config.toml`` up. Everyday edits go through
        :meth:`patch_profile` so that nothing untouched is rewritten.
        """
        size = len(body.encode("utf-8"))
        if size > MAX_CONFIG_BYTES:
            raise RemoteConfigError(
                "too_large",
                detail=f"{size} bytes > {MAX_CONFIG_BYTES} — refused before sending",
            )
        response = self._request(
            "PUT", f"/config/profile/{name}", machine=False, json_body={"body": body}
        )
        self._refuse_auth(response)
        if response.status_code == 200:
            return _integer(
                _json_object(response, what="PUT profile"),
                "rev",
                status=200,
                what="PUT profile",
            )
        if response.status_code == 413:
            raise RemoteConfigError("too_large", status=413, detail=response.text[:200])
        if response.status_code == 400:
            raise RemoteConfigError("bad_toml", status=400, detail=response.text[:200])
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )

    def set_active(self, name: str) -> int:
        """``PUT /emrg/api/config/active`` — this machine selects ``name``.

        The selection is per machine, not per account: two machines may point at one
        profile, or at two, and changing one changes nothing for the other.
        """
        response = self._request(
            "PUT", "/config/active", machine=True, json_body={"name": name}
        )
        self._refuse_auth(response)
        if response.status_code == 200:
            return _integer(
                _json_object(response, what="PUT active"),
                "rev",
                status=200,
                what="PUT active",
            )
        if response.status_code == 404:
            raise RemoteConfigError("not_found", status=404, detail=f"no profile {name!r}")
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )

    def delete_profile(self, name: str) -> None:
        """``DELETE /emrg/api/config/profile/{name}`` — drop one profile.

        A profile some machine selects is refused by the service (409) rather than
        deleted: that machine would be left with no configuration at all, and the design's
        answer to "which profile does this machine use" has no way to say "a deleted one".
        """
        response = self._request("DELETE", f"/config/profile/{name}", machine=True)
        self._refuse_auth(response)
        if response.status_code == 200:
            return
        if response.status_code == 404:
            raise RemoteConfigError("not_found", status=404, detail=f"no profile {name!r}")
        if response.status_code == 409:
            raise RemoteConfigError(
                "in_use", status=409, detail=response.text[:200]
            )
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )

    def logout(self) -> None:
        """``POST /emrg/api/auth/logout`` — revoke this token on the service."""
        response = self._request("POST", "/auth/logout", machine=False)
        if response.status_code == 401:
            raise RemoteConfigError("unauthorized", status=401, detail="already logged out")
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )

    def machines(self) -> list[dict[str, Any]]:
        """``GET /emrg/api/machines`` — every machine of this account, running or not.

        One row per machine: `machine_id`, the `name` the account gave it, and whether it
        is `online` right now. Answers the whole account rather than only what is
        connected, because the settings page lists machines a person may rename or remove
        whether or not they are running.
        """
        response = self._request("GET", "/machines", machine=True)
        self._refuse_auth(response)
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )
        body = _json_object(response, what="GET /machines")
        rows = body.get("machines")
        if not isinstance(rows, list):
            raise RemoteConfigError(
                "bad_response",
                status=200,
                detail=f"GET /machines: machines is {type(rows).__name__}, not a list",
            )
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            machine_id = row.get("machine_id")
            if not isinstance(machine_id, str) or not machine_id:
                continue
            name = row.get("name")
            out.append({
                "machine_id": machine_id,
                "name": name if isinstance(name, str) else "",
                "online": row.get("online") is True,
            })
        return out

    def rename_machine(self, machine_id: str, name: str) -> None:
        """``PATCH /emrg/api/machines/{id}`` — the name this account calls the machine."""
        response = self._request(
            "PATCH",
            f"/machines/{quote(machine_id, safe='')}",
            machine=True,
            json_body={"name": name},
        )
        self._refuse_auth(response)
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )

    def delete_machine(self, machine_id: str) -> None:
        """``DELETE /emrg/api/machines/{id}`` — revoke the machine's token.

        The service ends every session bound to that machine, so its key file stops
        working there; a fresh login on that machine brings it back under the same id.
        """
        response = self._request(
            "DELETE", f"/machines/{quote(machine_id, safe='')}", machine=True
        )
        self._refuse_auth(response)
        if response.status_code not in (200, 204, 404):
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )

    def groups(self) -> list[dict[str, Any]]:
        """``GET /groups`` — every group of this account that has not been deleted."""
        response = self._request("GET", "/groups", machine=True)
        self._refuse_auth(response)
        if response.status_code != 200:
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )
        body = _json_object(response, what="GET /groups")
        rows = body.get("groups")
        if not isinstance(rows, list):
            raise RemoteConfigError(
                "bad_response",
                status=200,
                detail=f"GET /groups: groups is {type(rows).__name__}, not a list",
            )
        return [row for row in rows if isinstance(row, dict)]

    def create_group(self, name: Optional[str], members: list[str]) -> dict[str, Any]:
        """``POST /groups`` — make a group on this machine, with the members it names."""
        payload: dict[str, Any] = {"members": list(members)}
        if name:
            payload["name"] = name
        return self._group_write("POST", "/groups", payload=payload, what="POST /groups")

    def patch_group(self, group_id: str, edit: dict[str, Any]) -> dict[str, Any]:
        """``PATCH /groups/{group_id}`` — members, name, pause, or the gardener's address."""
        return self._group_write(
            "PATCH",
            f"/groups/{quote(group_id, safe='')}",
            payload=dict(edit),
            what="PATCH /groups/{group_id}",
        )

    def delete_group(self, group_id: str) -> dict[str, Any]:
        """``DELETE /groups/{group_id}`` — mark the group deleted; the row and board stay."""
        return self._group_write(
            "DELETE",
            f"/groups/{quote(group_id, safe='')}",
            payload=None,
            what="DELETE /groups/{group_id}",
        )

    def _group_write(
        self, method: str, path: str, *, payload: Optional[dict[str, Any]], what: str,
    ) -> dict[str, Any]:
        """One group write, answering the snapshot the service sends back.

        No ``rev`` is sent and none is read back: the service compares no counter, so the
        last write wins and the row's ``rev`` simply goes up.
        """
        response = self._request(method, path, machine=True, json_body=payload)
        self._refuse_auth(response)
        if response.status_code not in (200, 201):
            raise RemoteConfigError(
                "bad_response", status=response.status_code, detail=response.text[:200]
            )
        return _json_object(response, what=what)


def request_device_code(
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = LOGIN_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """``POST /emrg/api/auth/device/code`` — the code to show the host.

    ``503`` is the service saying it has no GitHub client id configured, which is the
    server operator's problem and is named ``not_enabled`` so the screen can say that
    rather than "login failed".
    """
    response = _send_login(
        "POST",
        _url("/auth/device/code"),
        client=client,
        timeout=timeout,
        json_body={},
        what="device/code",
        headers={MACHINE_HEADER: _machine_id_for_login()},
    )
    if response.status_code == 503:
        raise RemoteConfigError("not_enabled", status=503, detail=response.text[:200])
    if response.status_code == 404:
        raise RemoteConfigError(
            "not_offered",
            status=404,
            detail="the service at this address has no login endpoint",
        )
    if response.status_code != 200:
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )
    body = _json_object(response, what="POST device/code")
    device_code = body.get("device_code")
    user_code = body.get("user_code")
    verification_uri = body.get("verification_uri")
    if not all(
        isinstance(v, str) and v.strip() for v in (device_code, user_code, verification_uri)
    ):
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
    device_code: str,
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = LOGIN_TIMEOUT_SECONDS,
) -> LoginGrant:
    """``POST /emrg/api/auth/device/token`` — one step of the login, answering the grant.

    One question and one answer, never a loop: the interval belongs to the service and the
    timer to the caller (a command answers one poll, so the screen can cancel it). The
    answer carries the key *and* the account the service says it belongs to, because both
    arrive in the same reply and whoever writes the key file needs both.
    """
    response = _send_login(
        "POST",
        _url("/auth/device/token"),
        client=client,
        timeout=timeout,
        json_body={"device_code": device_code},
        what="device/token",
        headers={MACHINE_HEADER: _machine_id_for_login()},
    )
    if response.status_code == 200:
        body = _json_object(response, what="POST device/token")
        token = body.get("token")
        if isinstance(token, str) and token.strip():
            login = body.get("login")
            user_id = body.get("user_id")
            return LoginGrant(
                token=token.strip(),
                login=login.strip() if isinstance(login, str) else "",
                user_id=user_id.strip() if isinstance(user_id, str) else "",
            )
        # ``200 {"pending": true}`` is the service saying it is still waiting for the host
        # to confirm in the browser. Read as a failure, it closes the dialog about five
        # seconds into a login that was going fine.
        if body.get("pending") is True:
            # ``slow_down`` is the service passing on GitHub's own complaint: this client is asking
            # too fast, and RFC 8628 §3.5 adds five seconds to the interval for every such answer.
            # Measured 2026-12-13: the login card asked every five seconds while GitHub answered
            # ``slow_down`` five times in a row — folded into a plain ``pending``, that frame was
            # identical to a healthy wait, so nothing told the client its rate was the problem.
            raise RemoteConfigError(
                "slow_down" if body.get("slow_down") is True else "pending",
                status=200,
                retry_after=_optional_positive(body.get("interval")),
            )
        raise RemoteConfigError(
            "bad_response", status=200, detail="device/token answered without a token"
        )
    if response.status_code == 202:
        raise RemoteConfigError(
            "pending",
            status=202,
            retry_after=_optional_positive(_json_or_empty(response).get("interval")),
        )
    if response.status_code == 404:
        # No such endpoint at this address: the service was never deployed with the login
        # half, or the address is not this service. Folding it into ``bad_response`` sent
        # the host chasing a login that could not exist.
        raise RemoteConfigError(
            "not_offered",
            status=404,
            detail="the service at this address has no login endpoint",
        )
    if response.status_code == 429:
        raise RemoteConfigError(
            "slow_down",
            status=429,
            retry_after=_optional_positive(_json_or_empty(response).get("interval")),
        )
    if response.status_code == 410:
        raise RemoteConfigError(
            "expired", status=410, detail="the code expired — ask for a new one"
        )
    if response.status_code == 403:
        raise RemoteConfigError("denied", status=403, detail="the authorization was refused")
    raise RemoteConfigError(
        "bad_response", status=response.status_code, detail=response.text[:200]
    )


def service_health(
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> ServiceHealth:
    """``GET /emrg/api/health`` — whether the service can serve, before anyone logs in.

    The design answers ``200`` either way: a missing GitHub client id reports itself as
    ``ready: false`` with the fields it lacks instead of stopping the process. So this is
    rendered, never caught.

    No token is sent, and that is the point: the state the call exists for — a fresh
    install with no key file, a host asking whether the address is even right — has none
    to send.
    """
    response = _send("GET", _url("/health"), client=client, timeout=timeout)
    if response.status_code != 200:
        raise RemoteConfigError(
            "bad_response", status=response.status_code, detail=response.text[:200]
        )
    body = _json_object(response, what="GET /health")
    ready = body.get("ready")
    # A missing ``ready`` read as ready is the check answering nothing: only a real
    # boolean says the service looked at itself.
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
    return ServiceHealth(
        ready=ready, missing=lacked, version=str(body.get("version") or "")
    )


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
# Five commands on the daemon, shaped like `github_status` and `github_connect` in
# `daemon.py` — one message in, one `*_result` frame out.
#
# Each is a plain function that **returns the frame's body** and never raises, so the
# daemon's side is a `to_thread` and a `_send`, and this whole layer is testable against
# `httpx.MockTransport` with no daemon, no socket and no service.
#
# **The token never travels.** A frame says who is logged in, never the key itself.


def _snapshot_frame(snapshot: ConfigSnapshot, *, login: str, applied: Any = None) -> dict:
    """One read, in the shape a client renders.

    ``toml`` and ``rev`` describe the **active** profile, because that is the document the
    settings page edits and the daemon runs on. ``profiles`` carries names and revisions
    only: shipping every profile's body would send every configuration the account owns on
    every settings page open.
    """
    active = snapshot.active_profile
    frame: dict[str, Any] = {
        "ok": True,
        "logged_in": True,
        "login": login,
        "profiles": [{"name": p.name, "rev": p.rev} for p in snapshot.profiles],
        "active": snapshot.active,
        "rev": active.rev if active is not None else 0,
        "toml": active.body if active is not None else "",
    }
    if applied is not None:
        frame["applied"] = applied
    return frame


def command_get_config(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``get_config`` — every profile this account owns, and the one this machine runs on.

    A machine with no key file is not a failure: the answer says ``logged_in: False``, and
    the settings page shows the login. A key file the service will not accept *is* a
    failure, and it is named, because "log in" and "your token is dead" are different
    instructions.
    """
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        # A key file that exists and cannot be read: a directory or a FIFO at that path
        # (`NotARegularFile` is an `OSError`), one this user may not open, or bytes that
        # are not UTF-8 (`UnicodeDecodeError` is a `ValueError`).
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return {
            "ok": True,
            "logged_in": False,
            "login": "",
            "profiles": [],
            "active": None,
            "rev": 0,
            "toml": "",
        }
    try:
        snapshot = _with_client(RemoteConfig(auth, client=client)).fetch()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return _snapshot_frame(snapshot, login=auth.login)


def _with_client(service: RemoteConfig) -> RemoteConfig:
    """The service object as constructed — a seam tests read, not a transformation."""
    return service


def _logged_in(*, client: Optional[httpx.Client]) -> tuple[Optional[AuthRecord], Optional[dict]]:
    """The key file, or the refusal frame that says why there is none."""
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return None, exc.as_dict()
    except (OSError, ValueError) as exc:
        return None, RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return None, RemoteConfigError(
            "not_logged_in", detail="no key file — this machine has not logged in"
        ).as_dict()
    return auth, None


def command_set_config(
    payload: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``set_config`` — change the keys the form names, and nothing else.

    ``payload`` is ``{set: {path: leaf}, unset: [path], profile?: name}``. A path that
    appears in neither map is a key this call knows nothing about, and that is the whole
    point of the shape: the service's comments, its key order, the keys this client's
    version does not recognise, and the keys another machine just wrote all survive.

    ``profile`` defaults to this machine's active profile. Naming it is what the settings
    page does, because it read the name from :func:`command_get_config` a moment earlier.
    """
    if not isinstance(payload, dict):
        return RemoteConfigError(
            "bad_request", detail=f"set_config needs an object, not {type(payload).__name__}"
        ).as_dict()
    set_paths = payload.get("set") or {}
    unset = payload.get("unset") or []
    profile = payload.get("profile") or ""
    if not isinstance(set_paths, dict):
        return RemoteConfigError(
            "bad_request", detail="set_config: `set` must be an object of path → value"
        ).as_dict()
    if not isinstance(unset, list):
        return RemoteConfigError(
            "bad_request", detail="set_config: `unset` must be a list of paths"
        ).as_dict()
    if not isinstance(profile, str):
        return RemoteConfigError(
            "bad_request", detail="set_config: `profile` must be a name"
        ).as_dict()
    for path, value in set_paths.items():
        if not _path_ok(path):
            return RemoteConfigError(
                "bad_request", detail=f"set_config: {path!r} is not a TOML key path"
            ).as_dict()
        if not _is_leaf(value):
            return RemoteConfigError(
                "bad_request",
                detail=(
                    f"set_config: {path} is {type(value).__name__}; a write carries a TOML "
                    f"leaf (string, number, boolean) or an array of them"
                ),
            ).as_dict()
    for path in unset:
        if not _path_ok(path):
            return RemoteConfigError(
                "bad_request", detail=f"set_config: {path!r} is not a TOML key path"
            ).as_dict()
    if not set_paths and not unset:
        return RemoteConfigError(
            "bad_request", detail="set_config names no key to change"
        ).as_dict()
    auth, refusal = _logged_in(client=client)
    if refusal is not None:
        return refusal
    try:
        service = RemoteConfig(auth, client=client)
        target = profile.strip()
        if not target:
            snapshot = service.fetch()
            if snapshot.active is None:
                raise RemoteConfigError(
                    "no_active_profile",
                    detail="this machine has selected no profile to edit",
                )
            target = snapshot.active
        rev = service.patch_profile(
            target, set_paths=set_paths, unset=[str(p) for p in unset]
        )
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return {"ok": True, "profile": target, "rev": rev}


def command_switch_profile(name: Any, *, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``switch_profile`` — this machine runs on ``name`` from now on.

    Only this machine's row moves. Another machine pointed at the profile it already had
    keeps it, which is what makes "A uses work, B uses home" hold.
    """
    if not isinstance(name, str) or not name.strip():
        return RemoteConfigError(
            "bad_request", detail="switch_profile needs a profile name"
        ).as_dict()
    auth, refusal = _logged_in(client=client)
    if refusal is not None:
        return refusal
    try:
        RemoteConfig(auth, client=client).set_active(name.strip())
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return {"ok": True, "active": name.strip()}


def command_put_profile(
    name: Any, body: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``put_profile`` — write a whole document, creating the profile if it is new.

    The everyday settings save does not come here (:func:`command_set_config` does); this
    is "new profile", and the migration that carries a pre-service file up.
    """
    if not isinstance(name, str) or not name.strip():
        return RemoteConfigError("bad_request", detail="put_profile needs a name").as_dict()
    if not isinstance(body, str):
        return RemoteConfigError(
            "bad_request", detail=f"put_profile needs TOML text, not {type(body).__name__}"
        ).as_dict()
    auth, refusal = _logged_in(client=client)
    if refusal is not None:
        return refusal
    try:
        rev = RemoteConfig(auth, client=client).put_profile(name.strip(), body)
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return {"ok": True, "name": name.strip(), "rev": rev}


def command_delete_profile(
    name: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``delete_profile`` — drop one profile, unless a machine still selects it."""
    if not isinstance(name, str) or not name.strip():
        return RemoteConfigError("bad_request", detail="delete_profile needs a name").as_dict()
    auth, refusal = _logged_in(client=client)
    if refusal is not None:
        return refusal
    try:
        RemoteConfig(auth, client=client).delete_profile(name.strip())
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    return {"ok": True, "deleted": name.strip()}


def command_login_start(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``login_start`` — the code to show the host, and how long it lives."""
    try:
        code = request_device_code(client=client)
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, **code}


def generate_machine_id() -> str:
    """A fresh ``m_YYMMDD_HHMM_xxxxxxxx``.

    The same shape a session id (``emrg/session.py:111``) and an agent id
    (``emrg/server/agents.py:113``) have, under this kind's own prefix so the three never
    read as one kind of name. Four random bytes behind the minute it was minted.
    """
    prefix = f"m_{datetime.now().strftime('%y%m%d_%H%M')}_"
    return prefix + secrets.token_hex(4)


def _machine_id_for_login() -> str:
    """The id this machine keeps, or a fresh one.

    Reusing it is what makes a logout a *logout* rather than a new machine: the account's
    other machines are untouched either way, but this one comes back to the profile it
    selected instead of being asked to choose again. The id is read with the token gone
    (:func:`kept_machine_id`), so a login after a logout answers the same one.
    """
    kept = kept_machine_id()
    if kept:
        return kept
    return generate_machine_id()


def command_login_poll(
    device_code: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``login_poll`` — one step of the login, then the migration a first login owes.

    One poll, never a loop. The timer belongs to the client, which is also the only side
    that can cancel it, so ``pending`` is an answer here rather than something to wait on.

    The frame answers *who* logged in. The token goes to the key file and stays there.
    """
    if not isinstance(device_code, str) or not device_code.strip():
        return RemoteConfigError(
            "bad_request", detail="login_poll needs the device_code login_start answered"
        ).as_dict()
    try:
        grant = poll_device_token(device_code.strip(), client=client)
    except RemoteConfigError as exc:
        return exc.as_dict()
    # The account name travels from the service straight into the key file, so the settings
    # screen and the login log can name who logged in without asking the service again.
    record = AuthRecord(
        token=grant.token, machine_id=_machine_id_for_login(), login=grant.login,
        user_id=grant.user_id,
    )
    try:
        write_auth(record)
    except (NotARegularFile, OSError) as exc:
        return RemoteConfigError("unwritable", detail=str(exc)).as_dict()
    migration = migrate_local_config(client=client)
    return {
        "ok": True,
        "login": record.login,
        "machine_id": record.machine_id,
        "migration": migration,
    }


def command_logout(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``logout`` — revoke the token on the service, then forget it here.

    That order is the command. A service this machine cannot reach leaves the key file
    where it is and the refusal in the frame, so the host can retry; forgetting first
    would strand a live token on the service that nothing here can revoke.

    What goes is the token. The machine's id stays (:func:`forget_token`), so the next
    login is this machine again rather than a second one on the account.

    Two answers clear the local key even though the service said no:

    * ``unauthorized`` — the token is already dead there, which is the state logout was
      trying to reach. Keeping it would make every later read fail the same way.
    * ``bad_token_file`` — the key file cannot be read. Logout is the way out of a broken
      login too.
    """
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        if exc.kind != "bad_token_file":
            return exc.as_dict()
        clear_auth()
        return {"ok": True, "was_logged_in": False, "cleared_unreadable_key": True}
    except (OSError, ValueError) as exc:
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
    try:
        was_logged_in = forget_token(auth)
    except (NotARegularFile, OSError, ValueError) as exc:
        return RemoteConfigError(
            "unwritable", detail=f"{auth_file()} cannot be rewritten: {exc}"
        ).as_dict()
    return {"ok": True, "was_logged_in": was_logged_in, "cleared_unreadable_key": False}


def _group_auth() -> tuple[Any, Optional[dict[str, Any]]]:
    """The key file's auth, or the refusal dict a group command answers with instead."""
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return None, exc.as_dict()
    except (OSError, ValueError) as exc:
        return None, RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return None, RemoteConfigError(
            "not_logged_in", detail="no key file — this machine has not logged in"
        ).as_dict()
    return auth, None


def command_create_group(
    name: Any, members: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``create`` on the `group` tool: the service makes the group and answers its snapshot."""
    auth, refusal = _group_auth()
    if refusal is not None:
        return refusal
    addresses = [] if members is None else members
    if not isinstance(addresses, list) or any(
        not isinstance(item, str) or not item.strip() for item in addresses
    ):
        return RemoteConfigError(
            "bad_request",
            detail="members must be a list of session addresses (session:…@emrg)",
        ).as_dict()
    label = name.strip() if isinstance(name, str) and name.strip() else None
    try:
        group = RemoteConfig(auth, client=client).create_group(label, addresses)
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, "group": group}


def command_patch_group(
    group_id: Any, edit: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``PATCH /groups/{group_id}`` — one group's name, members, pause mark or gardener."""
    auth, refusal = _group_auth()
    if refusal is not None:
        return refusal
    if not isinstance(group_id, str) or not group_id.strip():
        return RemoteConfigError("bad_request", detail="a PATCH needs a group_id").as_dict()
    if not isinstance(edit, dict) or not edit:
        return RemoteConfigError(
            "bad_request", detail="a PATCH needs at least one of name, paused, add, remove"
        ).as_dict()
    try:
        group = RemoteConfig(auth, client=client).patch_group(group_id.strip(), edit)
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, "group": group}


def command_delete_group(
    group_id: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``DELETE /groups/{group_id}`` — mark one group deleted; the board stays on disk."""
    auth, refusal = _group_auth()
    if refusal is not None:
        return refusal
    if not isinstance(group_id, str) or not group_id.strip():
        return RemoteConfigError("bad_request", detail="a DELETE needs a group_id").as_dict()
    try:
        group = RemoteConfig(auth, client=client).delete_group(group_id.strip())
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, "group": group}


def command_list_machines(*, client: Optional[httpx.Client] = None) -> dict[str, Any]:
    """``list_machines`` — every machine of this account, with its name and whether it runs."""
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return RemoteConfigError(
            "not_logged_in", detail="no key file — this machine has not logged in"
        ).as_dict()
    try:
        return {"ok": True, "machines": RemoteConfig(auth, client=client).machines()}
    except RemoteConfigError as exc:
        return exc.as_dict()


def command_rename_machine(
    machine_id: Any, name: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``rename_machine`` — the name this account shows for one of its machines."""
    if not isinstance(machine_id, str) or not machine_id.strip():
        return RemoteConfigError("bad_request", detail="rename_machine needs machine_id").as_dict()
    if not isinstance(name, str):
        return RemoteConfigError("bad_request", detail="rename_machine needs a name").as_dict()
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return RemoteConfigError(
            "not_logged_in", detail="no key file — this machine has not logged in"
        ).as_dict()
    try:
        RemoteConfig(auth, client=client).rename_machine(machine_id.strip(), name.strip())
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, "machine_id": machine_id.strip(), "name": name.strip()}


def command_delete_machine(
    machine_id: Any, *, client: Optional[httpx.Client] = None
) -> dict[str, Any]:
    """``delete_machine`` — revoke that machine's token on the service."""
    if not isinstance(machine_id, str) or not machine_id.strip():
        return RemoteConfigError("bad_request", detail="delete_machine needs machine_id").as_dict()
    try:
        auth = read_auth()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    if auth is None:
        return RemoteConfigError(
            "not_logged_in", detail="no key file — this machine has not logged in"
        ).as_dict()
    try:
        RemoteConfig(auth, client=client).delete_machine(machine_id.strip())
    except RemoteConfigError as exc:
        return exc.as_dict()
    return {"ok": True, "machine_id": machine_id.strip()}


# ------------------------------------------------------------------------ the migration


def migrate_local_config(
    *, client: Optional[httpx.Client] = None, path: Optional[Path] = None
) -> Optional[dict[str, Any]]:
    """Carry a pre-service ``config.toml`` up, once, and only when it round-trips.

    The design's four steps (§08): read the local text, write it as the ``default``
    profile, read the account back, compare the two byte for byte, and delete the local
    file **only** if they are equal. A mismatch keeps the file and says so — guessing
    which side is right is the one thing this cannot do, because the local file is all
    this machine has left of the configuration it used to run on.

    Answers ``None`` when there is nothing to migrate, so a caller can call it on every
    login and on every startup without a flag of its own.
    """
    target = config_path() if path is None else Path(path)
    try:
        if not target.exists():
            return None
        text = read_config_text(target)
    except (NotARegularFile, OSError, ValueError) as exc:
        return RemoteConfigError("unreadable", detail=str(exc)).as_dict()
    if not text.strip():
        # An empty template carries no configuration to keep: deleting it is the whole
        # migration, and uploading it would give the account an empty `default` profile.
        try:
            target.unlink()
        except OSError as exc:
            return RemoteConfigError("unreadable", detail=str(exc)).as_dict()
        return {"ok": True, "migrated": False, "removed_empty_file": True}
    auth, refusal = _logged_in(client=client)
    if refusal is not None:
        # Not logged in yet: the file stays, and the next login tries again.
        return None
    try:
        service = RemoteConfig(auth, client=client)
        service.put_profile(DEFAULT_PROFILE, text)
        snapshot = service.fetch()
    except RemoteConfigError as exc:
        return exc.as_dict()
    except (OSError, ValueError) as exc:
        return RemoteConfigError("bad_token_file", detail=str(exc)).as_dict()
    stored = snapshot.profile(DEFAULT_PROFILE)
    if stored is None or stored.body != text:
        return RemoteConfigError(
            "migration_mismatch",
            detail=(
                f"{target} and the service's {DEFAULT_PROFILE} profile differ — the local "
                f"file is kept"
            ),
        ).as_dict()
    try:
        target.unlink()
    except OSError as exc:
        return RemoteConfigError("unreadable", detail=str(exc)).as_dict()
    return {"ok": True, "migrated": True, "profile": DEFAULT_PROFILE}
