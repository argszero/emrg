"""The TUI's side of the configuration login — the words, and when to ask again.

The daemon answers four frames on this flow (`login_start_result`, `login_poll_result`,
`get_config_result`, `switch_profile_result`) and this module turns each into the lines a
terminal can print and, for the poll, into how long to wait before asking again. It holds
no clock, no socket and no state, so the behaviour is testable without a daemon: the TUI's
receive loop owns the timer and calls :func:`poll_delay` on every answer.

Why it is a module rather than a few lines inside ``app.py``: a machine that has not logged
in cannot run a task at all (the daemon refuses with ``unconfigured: …``), so this text is
the only thing between a fresh install and a dead terminal. `app.py`'s handlers are nested
inside one 3,000-line function and no test reaches them.
"""

from __future__ import annotations

from typing import Any, Optional

__all__ = [
    "device_lines",
    "gate_hint",
    "poll_delay",
    "poll_lines",
    "profile_lines",
    "switched_line",
]

#: The service's own default for the poll interval, used when a frame carries none
#: (`remote_config.request_device_code` answers the service's value, defaulting to 5).
DEFAULT_INTERVAL = 5.0

#: How much longer to wait when the service answers ``slow_down`` (RFC 8628 §3.5: +5 s).
SLOW_DOWN_STEP = 5.0

#: Codes that end the wait: the host has to start a new login.
STOPPING_KINDS = frozenset(
    {"expired", "not_enabled", "not_offered", "unauthorized", "bad_token_file"}
)


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _seconds(value: Any, fallback: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    return float(value) if value > 0 else fallback


def device_lines(frame: dict[str, Any]) -> list[str]:
    """What ``login_start_result`` puts on screen: the code, and where to type it.

    A refusal is a line of its own rather than an empty screen — ``not_enabled`` means the
    service has no GitHub client configured, which is the operator's problem and not
    something "login failed" would tell the host.
    """
    if not frame or frame.get("ok") is False:
        kind = _str(frame.get("kind")) or "unknown"
        if kind == "not_enabled":
            return ["Login is not enabled on this service (no GitHub client configured there)."]
        if kind == "not_offered":
            return [
                "This service has no login endpoint — the address is wrong, or it runs a "
                "build without the login half."
            ]
        return [f"Could not start the login ({kind})."]
    code = _str(frame.get("user_code"))
    uri = _str(frame.get("verification_uri"))
    if not code or not uri:
        return ["The service answered a login without a code — try again."]
    minutes = max(1, int(_seconds(frame.get("expires_in"), 900) // 60))
    return [
        f"Open {uri} and enter the code {code}",
        f"The code expires in {minutes} minute(s). This terminal polls until you approve.",
    ]


def poll_delay(frame: dict[str, Any]) -> Optional[float]:
    """Seconds until the next ``login_poll``, or ``None`` when asking again is pointless.

    ``pending`` keeps the interval, ``slow_down`` adds the step the protocol names, and a
    code that expired or a service that will not serve this machine stops the timer — the
    host then reads a line saying so and starts again, rather than a terminal that polls a
    dead code for fifteen minutes.
    """
    if not frame:
        return None
    if frame.get("ok") is True:
        return None
    kind = _str(frame.get("kind"))
    if kind == "pending":
        return _seconds(frame.get("retry_after"), DEFAULT_INTERVAL)
    if kind == "slow_down":
        return _seconds(frame.get("retry_after"), DEFAULT_INTERVAL) + SLOW_DOWN_STEP
    return None


def poll_lines(frame: dict[str, Any]) -> list[str]:
    """What one poll answer prints. Silence while pending: the tick is not news."""
    if not frame:
        return ["The daemon did not answer the login poll."]
    if frame.get("ok") is True:
        login = _str(frame.get("login"))
        who = f" as {login}" if login else ""
        return [f"Logged in{who}."]
    kind = _str(frame.get("kind"))
    if kind in ("pending", "slow_down"):
        return []
    if kind == "expired":
        return ["The login code expired — run /login for a new one."]
    if kind == "unauthorized":
        return ["The service refused this machine's key — run /login again."]
    return [f"Login failed ({kind or 'unknown'})."]


def profile_lines(frame: dict[str, Any]) -> list[str]:
    """What ``get_config_result`` says about where this machine stands.

    Three states, three sentences: not logged in (``/login``), logged in with no profile
    picked (pick one), and a profile in use. The daemon refuses a task in the first two, so
    each line names the command that fixes it.
    """
    if not frame or frame.get("ok") is False:
        kind = _str((frame or {}).get("kind")) or "unknown"
        return [f"Could not read the configuration ({kind})."]
    if frame.get("logged_in") is not True:
        return ["Not logged in to the configuration service — /login to start."]
    profiles = [p for p in (frame.get("profiles") or []) if isinstance(p, dict) and p.get("name")]
    active = _str(frame.get("active"))
    lines: list[str] = []
    if not profiles:
        lines.append("This account holds no configuration yet — /profile <name> creates and selects one.")
        return lines
    for entry in profiles:
        mark = "*" if entry.get("name") == active else " "
        lines.append(f" {mark} {entry['name']}")
    if not active:
        lines.append("No profile selected on this machine — /profile <name> to pick one.")
    return lines


def switched_line(frame: dict[str, Any]) -> str:
    """The one line a ``switch_profile_result`` earns."""
    if not frame:
        return "The daemon did not answer the profile switch."
    if frame.get("ok") is True:
        name = _str(frame.get("active")) or "the named profile"
        return f"This machine now runs on `{name}`."
    return f"Could not switch the profile ({(_str(frame.get('kind')) or 'unknown')})."


def gate_hint(frame: dict[str, Any]) -> str:
    """The line to print once at startup when this machine cannot run a task.

    Empty when there is nothing to say — a configured machine's opening screen stays as it
    was, which is what keeps this from becoming a banner every host reads every time.
    """
    if not frame or frame.get("ok") is False:
        return ""
    if frame.get("logged_in") is not True:
        return "Not logged in — the daemon will refuse tasks until /login."
    if not _str(frame.get("active")):
        return "No configuration profile selected — /profile to pick one."
    return ""
