"""The ``[mcp]`` section: which MCP servers this instance connects to.

One entry per server, in an array-of-tables so that a server's settings stay
together in the file the host edits::

    [mcp]
    enabled = true

    [[mcp.servers]]
    name = "cua-driver"
    command = "cua-driver"
    args = ["mcp"]

    [[mcp.servers]]
    name = "remote"
    transport = "http"
    url = "https://example.com/mcp"

An absent section means no servers, which is what every install that has never
configured one gets — the feature is present and idle rather than absent.

A server that fails to start does not fail the daemon unless it says so: a host
whose MCP server is misconfigured should still have an agent, and the failure is
visible in the log and in the tool catalogue rather than as a daemon that will
not start. ``fail_on_startup_error`` is for the install whose whole point is the
server.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from typing import Optional

from emrg.config import (
    CONFIG_FILE_MODE,
    _UNREADABLE_CONFIG,
    _read_config_text,
    config_path,
)
from emrg.mcp.naming import valid_server_name
from emrg.server.atomic import atomic_write_bytes

#: Default per-call ceiling. Long enough for a desktop action or a slow API,
#: short enough that a wedged server does not hold a round open indefinitely.
DEFAULT_CALL_TIMEOUT_MS = 60_000

#: Default ceiling on the bytes of a server's own instructions carried into a
#: prompt. A server that publishes a manual should not spend the turn's budget.
DEFAULT_MAX_INSTRUCTION_BYTES = 32_768

#: Reconnect defaults, matching the shape a client of this kind is usually given:
#: start at half a second, double, cap at half a minute, and give up after ten
#: consecutive failures so a permanently dead server stops costing attempts.
DEFAULT_RECONNECT_INITIAL_MS = 500
DEFAULT_RECONNECT_MAX_MS = 30_000
DEFAULT_RECONNECT_MAX_ATTEMPTS = 10


@dataclass
class McpServerConfig:
    """One MCP server: how to reach it and how patient to be with it."""

    name: str = ""
    #: ``stdio`` spawns ``command``; ``http`` opens a streamable-HTTP endpoint.
    transport: str = "stdio"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    call_timeout_ms: int = DEFAULT_CALL_TIMEOUT_MS
    fail_on_startup_error: bool = False
    max_instruction_bytes: int = DEFAULT_MAX_INSTRUCTION_BYTES
    reconnect_enabled: bool = True
    reconnect_initial_ms: int = DEFAULT_RECONNECT_INITIAL_MS
    reconnect_max_ms: int = DEFAULT_RECONNECT_MAX_MS
    reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS
    #: Whether this server is enabled by default. A session can override the
    #: set it starts (see ``Session.mcp_servers``); this is the global default
    #: the GUI's MCP settings page edits.
    enabled: bool = True

    def problem(self) -> Optional[str]:
        """Why this entry cannot be used, or ``None`` when it can.

        A misconfigured entry is reported rather than raised: the daemon keeps
        the other servers, and the host learns which entry is wrong and how.
        """
        if not valid_server_name(self.name):
            return (
                f"name {self.name!r} must match [A-Za-z0-9_-]{{1,32}} — it is "
                f"interpolated into every tool name this server publishes"
            )
        if self.transport == "stdio":
            if not self.command:
                return "transport 'stdio' needs a command"
        elif self.transport == "http":
            if not self.url:
                return "transport 'http' needs a url"
        else:
            return f"transport {self.transport!r} is not 'stdio' or 'http'"
        return None


@dataclass
class McpConfig:
    """The whole section: a flag and the server list."""

    enabled: bool = True
    servers: list[McpServerConfig] = field(default_factory=list)


def _str_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def _str_map(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _int(raw: object, default: int, minimum: int = 0) -> int:
    """A whole number at or above ``minimum``, or the default.

    A config file is written by hand, so a string where a number belongs is a
    real possibility; the section falls back rather than refusing the whole file.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw if raw >= minimum else default


def _server_from(raw: dict) -> McpServerConfig:
    name = raw.get("name", "")
    transport = raw.get("transport", "stdio")
    return McpServerConfig(
        name=name if isinstance(name, str) else "",
        transport=transport if isinstance(transport, str) else "stdio",
        command=raw.get("command", "") if isinstance(raw.get("command", ""), str) else "",
        args=_str_list(raw.get("args")),
        env=_str_map(raw.get("env")),
        cwd=raw.get("cwd", "") if isinstance(raw.get("cwd", ""), str) else "",
        url=raw.get("url", "") if isinstance(raw.get("url", ""), str) else "",
        headers=_str_map(raw.get("headers")),
        call_timeout_ms=_int(raw.get("call_timeout_ms"), DEFAULT_CALL_TIMEOUT_MS, 1),
        fail_on_startup_error=bool(raw.get("fail_on_startup_error", False)),
        max_instruction_bytes=_int(
            raw.get("max_instruction_bytes"), DEFAULT_MAX_INSTRUCTION_BYTES, 0,
        ),
        reconnect_enabled=bool(raw.get("reconnect_enabled", True)),
        reconnect_initial_ms=_int(
            raw.get("reconnect_initial_ms"), DEFAULT_RECONNECT_INITIAL_MS, 1,
        ),
        reconnect_max_ms=_int(
            raw.get("reconnect_max_ms"), DEFAULT_RECONNECT_MAX_MS, 1,
        ),
        reconnect_max_attempts=_int(
            raw.get("reconnect_max_attempts"), DEFAULT_RECONNECT_MAX_ATTEMPTS, 1,
        ),
        enabled=bool(raw.get("enabled", True)),
    )


def _mcp_from(data: dict) -> McpConfig:
    """Read the ``[mcp]`` section out of a parsed TOML document.

    :param data: the parsed document.
    :returns: the section's value, or the idle default when it is absent.
    """
    section = data.get("mcp", {})
    if not isinstance(section, dict):
        return McpConfig()
    raw_servers = section.get("servers", [])
    servers: list[McpServerConfig] = []
    if isinstance(raw_servers, list):
        for entry in raw_servers:
            if isinstance(entry, dict):
                servers.append(_server_from(entry))
    return McpConfig(
        enabled=bool(section.get("enabled", True)),
        servers=servers,
    )


def load_mcp_config() -> McpConfig:
    """Load only the ``[mcp]`` section.

    A missing file, a missing section and an unreadable file all answer the
    idle default, for the reason the sibling loaders share: a config problem
    costs the feature, never the daemon.
    """
    cfg_path = config_path()
    if not cfg_path.exists():
        return McpConfig()
    try:
        data = tomllib.loads(_read_config_text(cfg_path))
    except _UNREADABLE_CONFIG:
        return McpConfig()
    return _mcp_from(data)


def _toml_key(key: str) -> str:
    return key if key and all(c.isalnum() or c in "_-" for c in key) else _toml_string(key)


def _toml_string(value: str) -> str:
    import json as _json
    return _json.dumps(value, ensure_ascii=False)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(
            f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items()
        ) + " }"
    return _toml_string(str(value))


def render_mcp_section(config: McpConfig) -> str:
    """The ``[mcp]`` section as TOML text (the local config file's own shape)."""
    lines = ["[mcp]", f"enabled = {_toml_value(config.enabled)}"]
    for server in config.servers:
        lines.append("")
        lines.append("[[mcp.servers]]")
        lines.append(f"name = {_toml_value(server.name)}")
        lines.append(f"transport = {_toml_value(server.transport)}")
        lines.append(f"enabled = {_toml_value(server.enabled)}")
        if server.command:
            lines.append(f"command = {_toml_value(server.command)}")
        if server.args:
            lines.append(f"args = {_toml_value(server.args)}")
        if server.env:
            lines.append(f"env = {_toml_value(server.env)}")
        if server.cwd:
            lines.append(f"cwd = {_toml_value(server.cwd)}")
        if server.url:
            lines.append(f"url = {_toml_value(server.url)}")
        if server.headers:
            lines.append(f"headers = {_toml_value(server.headers)}")
        lines.append(f"call_timeout_ms = {_toml_value(server.call_timeout_ms)}")
        if server.fail_on_startup_error:
            lines.append("fail_on_startup_error = true")
        if server.max_instruction_bytes != DEFAULT_MAX_INSTRUCTION_BYTES:
            lines.append(f"max_instruction_bytes = {_toml_value(server.max_instruction_bytes)}")
        if not server.reconnect_enabled:
            lines.append("reconnect_enabled = false")
        if server.reconnect_initial_ms != DEFAULT_RECONNECT_INITIAL_MS:
            lines.append(f"reconnect_initial_ms = {_toml_value(server.reconnect_initial_ms)}")
        if server.reconnect_max_ms != DEFAULT_RECONNECT_MAX_MS:
            lines.append(f"reconnect_max_ms = {_toml_value(server.reconnect_max_ms)}")
        if server.reconnect_max_attempts != DEFAULT_RECONNECT_MAX_ATTEMPTS:
            lines.append(
                f"reconnect_max_attempts = {_toml_value(server.reconnect_max_attempts)}"
            )
    return "\n".join(lines) + "\n"


def _strip_mcp_section(text: str) -> str:
    """Remove any top-level ``[mcp]`` / ``[[mcp.servers]]`` blocks from ``text``."""
    import re
    out: list[str] = []
    skipping = False
    mcp_header = re.compile(r"^\s*\[\[?\s*mcp(\s*\.|\s*\])")
    any_header = re.compile(r"^\s*\[")
    for line in text.splitlines(keepends=False):
        if any_header.match(line):
            skipping = bool(mcp_header.match(line))
            if skipping:
                continue
        if skipping:
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def save_mcp_config(config: McpConfig) -> None:
    """Write the ``[mcp]`` section to this machine's local ``config.toml``.

    Only the ``[mcp]`` section is replaced; every other section and comment in
    the file survives. The write is atomic (temp file + replace) at
    :data:`emrg.config.CONFIG_FILE_MODE` — the file holds the host's api_key in
    plaintext — so a crash mid-write never leaves a half config the daemon
    would read on next start.
    """
    target = config_path()
    existing = ""
    if target.exists():
        try:
            existing = _read_config_text(target)
        except Exception:
            existing = ""
    rest = _strip_mcp_section(existing)
    text = (rest + "\n\n" if rest else "") + render_mcp_section(config)
    atomic_write_bytes(text, target, mode=CONFIG_FILE_MODE)


def ensure_local_mcp_config(legacy: McpConfig | None = None) -> McpConfig:
    """Read the local ``[mcp]`` section, migrating a legacy remote one once.

    MCP configuration belongs to this machine, not the configuration service.
    An install whose ``config.toml`` has no ``[mcp]`` section yet but whose
    legacy (remote profile) section carries servers gets those servers written
    locally once; a legacy master switch that was off is carried as every
    server disabled, so the effective behaviour does not change.
    """
    target = config_path()
    has_section = False
    if target.exists():
        try:
            data = tomllib.loads(_read_config_text(target))
            has_section = "mcp" in data
        except Exception:
            has_section = False
    if has_section:
        return load_mcp_config()
    if legacy is not None and legacy.servers:
        servers = [
            McpServerConfig(**{**server.__dict__,
                               "enabled": bool(server.enabled and legacy.enabled)})
            for server in legacy.servers
        ]
        migrated = McpConfig(enabled=True, servers=servers)
        save_mcp_config(migrated)
        return migrated
    return load_mcp_config()
