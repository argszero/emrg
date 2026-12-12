"""Apply the configuration service's active profile to a **running** daemon (#3277).

Configuration lives in the service; this machine keeps only which profile it selected
(`emrg/server/remote_config.py`). So there is no file to watch, no fingerprint to compare
and no timer: the daemon reads its profile once at startup, and again after this machine
writes. A change another machine makes is invisible here until the next start, which is
the price of not polling and is what the design chose.

This module owns the decision half of applying a profile; the daemon owns the act half —
it fetches, calls :meth:`ConfigApplier.apply_profile`, logs the changed keys, and routes a
`model` change through the same path `/model` uses (usage-anchor invalidation,
`context_window` resolution, `model_set` broadcast).

**Both sections are covered** — `[llm]` and `[update]` (issue #1356). Each is applied onto
the live object its reader already holds: the `LlmConfig` the `LlmClient` reads per
request, and the `UpdateConfig` the `UpgradeManager` reads once per tick.

Three properties the design is built around:

* **In place, for the next request.** Every field is assigned onto the *live*
  `LlmConfig` object the `LlmClient` already holds and reads per request, so a change
  applies to subsequent requests and can never rewrite a stream that is already in
  flight.
* **Atomic, and only when the whole revision is good.** The text is parsed and every
  field of every covered section type-checked *before* the first assignment: a profile
  edited into a bad state keeps the previous good configuration and leaves no
  half-applied state (a partially applied revision would be worse than the bug — it looks
  like it worked).
* **`model` is not assigned here.** It travels the `/model` path, because a real API-model
  change must invalidate the usage anchors (Dev.to 3dh3g) and re-resolve
  `context_window`. This module only *reports* the model the profile asks for.

**The criterion is the parsed text, not the revision.** A `rev` comes back with every read
and is used for the log line; what decides whether anything moved is the field-by-field
comparison in :meth:`ConfigApplier._apply`, which answers "no effective field differs"
for a revision that changed only a comment.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx

from emrg.server import remote_config as config_service

from emrg.config import (
    EmrgConfig,
    LlmConfig,
    UpdateConfig,
    parse_config,
)

logger = logging.getLogger("emrg.server")

#: Fields applied onto the live config, taken from the dataclass rather than listed by
#: hand so a new field cannot be silently unreloadable. `model` is excluded by
#: construction: it is the one field whose change runs a path (see the module docstring),
#: and it is reported in `ApplyOutcome.model` instead.
EXCLUDED_FIELDS = ("model",)

#: The type each reloadable field must have. `bool` is checked explicitly because it is a
#: subclass of `int` — `max_tokens = true` would otherwise pass an `isinstance(v, int)`
#: test and become `1`.
_TYPES: dict[str, tuple[type, ...]] = {
    "base_url": (str,),
    "api_key": (str,),
    "max_tokens": (int,),
    "temperature": (int, float),
    "max_tool_rounds": (int,),
    "context_window": (int,),
    "auto_compact_threshold": (int, float),
    "models": (list,),
    # `vision` is derived at load time from `vision_default` + the matching
    # `[[llm.models]]` entry (`resolve_model_vision`, rant 2026-09-17T16:53:02), so it is
    # always a real bool and the profile's `[llm] vision` key lands on `vision_default` —
    # the field that must be type-checked to catch a `vision = "yes"`.
    "vision": (bool,),
    "vision_default": (bool,),
    "stream_options": (dict, type(None)),
    "context_refresh_interval_ms": (int,),
}

#: The `[update]` section (issue #1356), type-checked the same way. Derived from the
#: dataclass like `reloadable_fields()` is, so a new field cannot be silently unreloadable.
_UPDATE_TYPES: dict[str, tuple[type, ...]] = {
    "enabled": (bool,),
    "delay_minutes": (int,),
}


def reloadable_fields() -> tuple[str, ...]:
    """Every `LlmConfig` field this module applies, in declaration order."""
    names = tuple(f.name for f in dataclasses.fields(LlmConfig))
    return tuple(n for n in names if n not in EXCLUDED_FIELDS)


def update_reloadable_fields() -> tuple[str, ...]:
    """Every `UpdateConfig` field this module applies, in declaration order.

    Not the upgrade *interval*: `upgrade.TICK_INTERVAL` is hard-coded at 5 minutes by host
    decision (rant 2026-08-20T12:33:59) and is not a field of this dataclass, so it cannot
    be mistaken for one here.
    """
    return tuple(f.name for f in dataclasses.fields(UpdateConfig))


@dataclass
class ApplyOutcome:
    """What one applied profile decided. `applied`/`model` and `error` are exclusive."""

    applied: list[str] = field(default_factory=list)
    update_applied: list[str] = field(default_factory=list)
    model: Optional[str] = None
    error: Optional[str] = None

    @property
    def changed(self) -> bool:
        return bool(self.applied) or bool(self.update_applied) or self.model is not None


def _first_type_error(
    obj: object, names: tuple[str, ...], table: dict[str, tuple[type, ...]], prefix: str = ""
) -> Optional[str]:
    """The first field in `names` whose value is not the type the profile must give.

    `bool` is checked strictly because it is a subclass of `int` — a `max_tokens = true`
    would otherwise pass an `isinstance(v, int)` test and become `1`. `prefix` names the
    section for a field that is not under `[llm]`, so a rejected revision says where to
    look.
    """
    for name in names:
        expected = table.get(name)
        if expected is None:
            continue  # untyped field (e.g. a future addition) — nothing to check
        value = getattr(obj, name)
        strict_bool = expected == (bool,)
        if strict_bool:
            ok = isinstance(value, bool)
        else:
            ok = isinstance(value, expected) and not isinstance(value, bool)
        if not ok:
            return (
                f"{prefix}{name} is {type(value).__name__}, expected "
                f"{'/'.join(t.__name__ for t in expected)}"
            )
    return None


def validate(cfg: LlmConfig, update: Optional[UpdateConfig] = None) -> Optional[str]:
    """Why this text may not be applied, or None when every field is well typed.

    Run over the **whole** revision — every section this module owns — before any
    assignment: the alternative (assign until something breaks) leaves a configuration
    that is half the old profile and half the new one, which reads exactly like a
    successful reload. The section boundary is the object boundary: `update` is None for a
    applier that was not given an `UpdateConfig`, and that section is then neither
    checked nor applied.
    """
    reason = _first_type_error(cfg, reloadable_fields(), _TYPES)
    if reason is not None or update is None:
        return reason
    return _first_type_error(update, update_reloadable_fields(), _UPDATE_TYPES, "[update] ")


class StartupConfigError(Exception):
    """Why this process cannot serve configuration, in the terms a client's screen can show.

    The daemon still starts — a host with no configuration has to be able to log in, and
    the login travels through the same daemon — but it says ``not configured`` and refuses
    to run a task. The fields are kept apart from the sentence because a caller may want
    the kind without parsing it back out of the text.
    """

    def __init__(
        self, base_url: str, kind: str, status: Optional[int], detail: str
    ) -> None:
        self.base_url = base_url
        self.kind = kind
        self.status = status
        self.detail = detail
        answered = kind if status is None else f"{kind} (HTTP {status})"
        super().__init__(
            f"no configuration to start on — {base_url or '(no address)'} "
            f"answered {answered}: {detail}"
        )


def load_config_for_startup(
    *,
    auth_path: Optional[Path] = None,
    client: Optional[httpx.Client] = None,
) -> EmrgConfig:
    """The configuration this process starts on: this machine's active profile.

    One source and no fallback. A machine with no key file, a machine whose selection is
    empty, and a machine whose service does not answer are all *unconfigured* — the design
    refuses a local copy because a configuration the service is about to overwrite is
    worse than none: it runs a task on values nobody chose any more.

    Each of the three answers its own kind, because the screen's next step differs: a
    login, a picker, or a network.
    """
    try:
        auth = config_service.read_auth(auth_path)
    except (config_service.RemoteConfigError, OSError, ValueError) as exc:
        raise StartupConfigError(
            config_service.DEFAULT_BASE_URL,
            getattr(exc, "kind", "bad_token_file"),
            getattr(exc, "status", None),
            str(exc),
        ) from exc
    if auth is None:
        raise StartupConfigError(
            config_service.DEFAULT_BASE_URL,
            "not_logged_in",
            None,
            "this machine has not logged in",
        )
    try:
        snapshot = config_service.RemoteConfig(auth, client=client).fetch()
    except (config_service.RemoteConfigError, OSError, ValueError) as exc:
        raise StartupConfigError(
            config_service.DEFAULT_BASE_URL,
            getattr(exc, "kind", "unreachable"),
            getattr(exc, "status", None),
            str(exc),
        ) from exc
    active = snapshot.active_profile
    if active is None:
        raise StartupConfigError(
            config_service.DEFAULT_BASE_URL,
            "no_active_profile",
            None,
            "this machine has selected no profile",
        )
    try:
        return parse_config(active.body)
    except (ValueError, TypeError) as exc:
        # The service answers 400 for text it cannot read back, so this is a body edited
        # by something else. Named, because "the service returned a profile" and "that
        # profile means nothing" are different reports to the host.
        raise StartupConfigError(
            config_service.DEFAULT_BASE_URL,
            "unparseable",
            None,
            f"{active.name} rev {active.rev}: {exc}",
        ) from exc


class ConfigApplier:
    """Decides what one profile's body changes about the live configuration.

    Not a daemon: it never sleeps, never fetches and never logs a policy.
    :meth:`apply_profile` answers one question per call — "given this text, which live
    fields move?" — so the fetch, the decision and the broadcast stay three things a test
    can drive apart.
    """

    def __init__(
        self,
        live: LlmConfig,
        live_update: Optional[UpdateConfig] = None,
    ) -> None:
        self.live = live
        #: The `[update]` object the daemon's `UpgradeManager` holds (issue #1356).
        #: Mutated **in place** for the same reason `live` is: the manager captured this
        #: object at construction and reads it once per 5-minute tick. None means this
        #: applier was not given the section and does not own it.
        self.live_update = live_update
        #: Kept for the log line: a revision that changes nothing effective is still worth
        #: one line, because "I saved and nothing happened" is exactly what the host could
        #: not distinguish before.
        self.rejected_revisions = 0

    def apply_profile(self, rev: int, toml_text: str) -> ApplyOutcome:
        """What one profile body changes about the live configuration.

        Everything downstream is one path: `parse_config` for the meaning of the bytes,
        `validate` for the whole-revision check, `_apply` for the in-place assignment.
        ``rev`` is carried for the caller's log line and decides nothing — a revision that
        changed only a comment comes back as "no effective field differs" from the
        comparison below, and a revision whose number did not move but whose text did is
        applied, because the text is what the daemon runs on.
        """
        try:
            cfg = parse_config(toml_text)
        except Exception as exc:  # TOMLDecodeError, and whatever else the parser raises
            self.rejected_revisions += 1
            logger.warning("profile rev %s rejected: %s", rev, exc)
            return ApplyOutcome(error=f"{exc.__class__.__name__}: {exc}")
        reason = validate(cfg.llm, cfg.update if self.live_update is not None else None)
        if reason is not None:
            self.rejected_revisions += 1
            logger.warning("profile rev %s rejected: %s", rev, reason)
            return ApplyOutcome(error=reason)
        return self._apply(cfg)

    def _apply(self, cfg: EmrgConfig) -> ApplyOutcome:
        """Assign the new revision onto the live config and report what moved."""
        outcome = ApplyOutcome()
        for name in reloadable_fields():
            new = getattr(cfg.llm, name)
            if getattr(self.live, name) != new:
                setattr(self.live, name, new)
                outcome.applied.append(name)
        if self.live_update is not None:
            # In place, so the `UpgradeManager` that holds this object reads the new values
            # on its next tick without being reconstructed — the same property the `[llm]`
            # half has, and the reason an apply needs no restart of anything.
            for name in update_reloadable_fields():
                new = getattr(cfg.update, name)
                if getattr(self.live_update, name) != new:
                    setattr(self.live_update, name, new)
                    outcome.update_applied.append(name)
        if cfg.llm.model != self.live.model:
            # Reported, never assigned: the daemon runs the /model path (anchor
            # invalidation + context_window resolution + broadcast) and only then does
            # `live.model` move.
            outcome.model = cfg.llm.model
        return outcome


def describe(outcome: ApplyOutcome) -> str:
    """One log line a host can read to self-verify the apply.

    Names the keys that moved (in declaration order) so "did my edit take effect?" is
    answerable from `emrgd.log` alone.
    """
    if outcome.error is not None:
        return f"rejected (previous config kept): {outcome.error}"
    parts = []
    if outcome.applied:
        parts.append("changed=" + ",".join(outcome.applied))
    if outcome.update_applied:
        parts.append("[update] changed=" + ",".join(outcome.update_applied))
    if outcome.model is not None:
        parts.append(f"model→{outcome.model} (via the /model path)")
    return "; ".join(parts) if parts else "no effective field differs"
