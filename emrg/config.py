"""Configuration loading for EMRG daemon.

The daemon runs on the configuration it read from the configuration service
(:mod:`emrg.server.remote_config`) and holds in memory. :func:`parse_config` is the one
parser, whoever produced the text — the service's profile body, or a file this module is
asked to open.

The file ``~/.emrg/global/config.toml`` survives here as a **development and migration
source** only: a self-test seam, and the pre-service file
:func:`emrg.server.remote_config.migrate_local_config` carries up once and then deletes. No
production path reads it, and nothing falls back to it.
"""

from __future__ import annotations

import locale
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import tomllib  # Python 3.11+ stdlib

from emrg.memory import NotARegularFile
from emrg.tools.base import non_regular_kind


@dataclass
class LlmConfig:
    # DeepSeek's own address, with no trailing /v1 (host, 2026-12-30: the default
    # endpoint should be https://api.deepseek.com).
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    max_tokens: int = 8192
    temperature: float = 0.7
    # 更大的轮数允许 LLM 完成更复杂的多步骤任务（如大规模重构、深度分析）。
    # 30 轮在复杂任务中经常不够用，导致任务被截断。270 轮给予充足空间。
    # 演化系统可能会尝试将此值改小——保留此注释以说明意图。
    max_tool_rounds: int = 270
    context_window: int = 131072
    auto_compact_threshold: float = 0.0
    models: list[dict] = field(default_factory=list)  # [[llm.models]] for /model switching
    # vision: whether the model supports OpenAI vision API (image_url content type).
    # Default false — DeepSeek and most models don't support it.
    vision: bool = False
    # vision_default: the top-level `[llm] vision` — what a model's vision falls
    # back to when its `[[llm.models]]` entry has no `vision` key, or has no entry
    # at all (rant 2026-09-17T16:53:02). Kept separately from `vision` because
    # `vision` is the *effective* value and moves on every `/model` switch: a
    # fallback read from it would inherit the previous model's answer instead of
    # the configured default, which is the defect this field exists to prevent.
    vision_default: bool = False
    # stream_options: None means don't send stream_options at all (for APIs like Kimi).
    # Default is {"include_usage": False} for OpenAI/DeepSeek compatibility.
    stream_options: Optional[dict] = field(default_factory=lambda: {"include_usage": False})
    # context_refresh_interval_ms: minimum interval (ms) between dynamic-context
    # (current time) user-message injections into a tool loop. 0 = inject every
    # request (fresh time, always model-aware). >0 (e.g. 60000) = skip
    # re-injection within the window — the system prompt prefix stays
    # byte-stable for prompt caching (rant 2026-08-23T13:54:14).
    context_refresh_interval_ms: int = 0


def find_model_entry(models: Optional[list[dict]], key: str) -> Optional[dict]:
    """The ``[[llm.models]]`` entry a switch key names, or None.

    One matcher for the whole tree, because two lookups spelling the same rule
    differently drift. ``resolve_model_vision`` matched an entry by ``name``
    **or** ``model``; ``EmrgServer._handle_set_model``'s ``context_window``
    lookup matched ``name`` only — so a host who switched by the API id (which is
    what ``[llm] model`` holds and therefore what is easiest to copy out of
    ``config.toml``) silently kept the **previous** model's context window. Same
    shape as the vision flag had before its own fix (rant 2026-09-17T16:53:02),
    one key over: a value inherited from the model being left, with nothing said.

    ``key`` is what ``/model`` receives: the entry's display ``name`` or its
    ``model`` id. Non-dict entries are skipped rather than raised on — the file is
    user-edited, and one malformed row must not take the switch path down.
    """
    for m in models or []:
        if not isinstance(m, dict):
            continue
        if m.get("name") == key or m.get("model") == key:
            return m
    return None


def resolve_model_vision(
    models: Optional[list[dict]], key: str, default: bool
) -> tuple[bool, str]:
    """Resolve a model's vision flag in one place, with a stated priority.

    Rant 2026-09-17T16:53:02: the flag had two sources and neither held. Startup
    read only the top-level ``[llm] vision`` and never opened the matching
    ``[[llm.models]]`` entry; ``/model`` read only the entry and, on a missing
    key, kept the **previous model's** value rather than falling back to a
    default. So a model that cannot see images could be sent one, and a model
    that can see them could be degraded to text, both silently.

    The resolution is therefore one function, called by both paths:

    * an entry matches by its display ``name`` (what ``/model`` receives) or by
      its ``model`` (what ``[llm] model`` holds in config.toml) — the matching
      itself is ``find_model_entry``, so the switch path's other lookups (the
      entry's ``context_window``, its API id) name the same entry this does;
    * the entry's own ``vision`` wins when the key is present — source
      ``"entry"``;
    * otherwise the top-level ``[llm] vision`` applies — source
      ``"top-level-default"`` — including when no entry matches at all.

    A missing key is an answer, not a silence: the second element names which of
    the two decided, so a caller can log it and the host can read the effective
    value instead of inferring it from a failed attempt to send an image.
    """
    entry = find_model_entry(models, key)
    if entry is not None and "vision" in entry:
        return bool(entry["vision"]), "entry"
    return bool(default), "top-level-default"


@dataclass
class SandboxConfig:
    """The ``[sandbox]`` section — which shell tool this instance mounts.

    It mounted a choice until P7: ``bash_tool_v2`` (design D10) selected between
    a process-boundary executor and a frozen one that scanned the command text,
    defaulting to the boundary.  The programme's destination is the boundary, and
    a switch whose loser is about to be deleted is not a choice — so the key, its
    environment override (``EMRG_BASH_TOOL_V2``) and its rollback are gone, and
    the dialect's executor is what gets built (``emrg/tools/shell_dialects.py``
    decides which dialect).  A ``config.toml`` that still carries the key is read
    as before: unknown keys in the section are ignored.

    ``pwsh_path`` names the PowerShell executable the Windows roster mounts
    (design §14.5 item 3).  Empty means the resolution chain decides
    (``emrg/tools/pwsh_tool_v2.py``: PowerShell 7's install directory, then
    ``PATH``, then Windows PowerShell 5.1 — which every Windows host has, so
    "the executable is missing" is not a reachable state there).  A value set
    here is trusted as-is, exactly as the blueprint trusts its own ``pwshPath``.
    """

    pwsh_path: str = ""


@dataclass
class ClientConfig:
    """The ``[client]`` section — how a client draws itself.

    It exists because the TUI's palette was unreadable in a light terminal (rant
    2026-10-14T14:48:32, issue #2246): the colours were terminal-palette *names*,
    so the terminal decided what they were, and that is only right on a dark one.
    The host chose "detect first, a setting overrides", which makes this key an
    override rather than the mechanism.

    ``theme`` is one of ``auto`` (detect, the default), ``dark`` or ``light``.
    A value that is none of those is read as ``auto`` — a theme is not worth
    refusing to start a client over, and the client must survive a config the
    daemon would also have to.
    """

    theme: str = "auto"


def _default_mcp() -> "McpConfig":
    """The idle ``[mcp]`` section, imported at call time.

    ``emrg.mcp.config`` imports this module, so the name cannot be a module-scope
    import here: the section is answered by whichever module owns its shape, and the
    import happens when a configuration object is built.
    """
    from emrg.mcp.config import McpConfig

    return McpConfig()


@dataclass
class EmrgConfig:
    """Every section one profile body carries.

    ``[mcp]`` is part of it for the same reason the other four are: the profile's text
    is the whole configuration, so a section the daemon needs has to come out of
    :func:`parse_config` or it comes from nowhere. The GUI's field list is a separate
    question — it names the *scalar* keys a form can draw, and a server list is not one.
    """

    llm: LlmConfig = field(default_factory=LlmConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    client: ClientConfig = field(default_factory=ClientConfig)
    mcp: "McpConfig" = field(default_factory=_default_mcp)
    #: The host's ``[gui] lang`` choice: ``""`` (follow the system), ``"zh"`` or
    #: ``"en"``. Read by the daemon to pick the system prompt's language.
    gui_lang: str = ""



def _as_bool(raw: str, default: bool) -> bool:
    """Read a truthy/falsy environment spelling, or fall back.

    :param raw: the variable's text.
    :param default: the value to keep when the text is neither.
    :returns: the parsed flag.
    """
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return default


def config_dir() -> Path:
    """Returns the global data root (``~/.emrg/global``).

    **The one derivation of the root.** Every path EMRG owns hangs off this: the config,
    the register, the task table, the rant log, the usage ledger, the install tree, the
    upgrade work and backup trees, the log directory and the global skill root. The
    home-level ``.emrg`` above it also holds a session's own state when an agent is
    started in the home directory, which is the ``<cwd>/.emrg`` rule and not this one —
    :mod:`emrg.home_layout` owns that split and the migration into it.
    """
    from emrg.home_layout import global_dir

    return global_dir()


def logs_dir() -> Path:
    """Returns the directory holding EMRG's application-level log files.

    **The one derivation of that directory** (rant 2026-10-09T14:20:18): every
    writer, reader and tail-reader of `emrgd.log`, `emrgd-crash.log`,
    `emrgd-exit.log`, `emrgd-start.err` and `emrg-gui.log` takes it from here
    rather than spelling `Path.home() / ".emrg"` again — the root had collected
    nine log files before this, which is what the host asked to stop. The names
    themselves and the migration of the legacy leftovers live in
    `emrg/logfiles.py`.

    The JS side (`emrg/gui/daemon_client.js`, `emrg/gui/main.js`) cannot import
    this, so it carries its own named constant and
    `tests/test_log_dir_pairing.py` pins the two sides to the same path — the
    treatment `EMRGD_PORT` already gets.
    """
    return config_dir() / "logs"


#: The register's name before an Agent became the record of the directory a
#: session runs in (#2521). Spelled here and nowhere else in the package: the
#: move below is what retires it.
_LEGACY_AGENTS_NAME = "projects.yml"


def agents_file(base: Path | None = None) -> Path:
    """Returns the path of the agent registry (`~/.emrg/global/agents.yml`).

    **The one derivation of that path** (#2521): every reader and writer of
    the register asks this rather than spelling `config_dir() / <name>` again —
    the daemon, the scheduler, the rant tool's candidate-name reader, the
    sandbox's protected-files list and `scripts/check-memory-rotation.py` —
    which is the treatment :func:`logs_dir` already gives the log directory.

    A pure path: asking where the register lives opens and moves nothing.
    :func:`migrate_legacy_registry` is the one call that moves it, from the one
    process that owns it.

    ``base`` is the caller's own data directory, for a reader whose directory
    is not the host's (the rant tool's tests point it at a temp directory).
    """
    directory = config_dir() if base is None else base
    return directory / "agents.yml"


def register_for_reading(base: Path | None = None) -> Path:
    """Returns the register a *reader* should open (#2545).

    :func:`agents_file` names where the register belongs; this answers where it
    actually is. :func:`migrate_legacy_registry` moves a register still at the
    pre-rename name, and it is documented to leave the file exactly where it is
    when the move cannot happen — a read-only home, a permission boundary, a
    concurrent caller that got there first. A checkout also runs ahead of the
    daemon that still holds the register at the old name. In both states
    :func:`agents_file` names a file that does not exist, and a reader asking
    only that one answers an **empty register** while the real one sits one
    filename away — silently, because "nothing there" and "it is at the other
    name" print the same.

    The new name governs whenever it exists, so a legacy file that an older
    daemon re-created cannot shadow the current register. When neither name
    exists the new one comes back: the absent file the caller would have opened
    anyway.

    **Why this is not folded into** :func:`agents_file`: the migration takes
    that function's answer as its move *target*, so a fallback inside it would
    hand the migration the legacy path as the target, ``target.exists()`` would
    be true, and the move would answer ``False`` on every host for ever — the
    register would never reach the new name at all.

    Reading never moves anything: this stats the two names and opens neither.
    """
    directory = config_dir() if base is None else base
    current = agents_file(directory)
    if current.exists():
        return current
    legacy = directory / _LEGACY_AGENTS_NAME
    return legacy if legacy.exists() else current


def migrate_legacy_registry(base: Path | None = None) -> bool:
    """Move a register still at the pre-rename name onto the new one.

    Returns whether this call moved it. ``Path.rename`` within one directory is
    a single filesystem operation, so the register is wholly at the old name or
    wholly at the new one and never half of each: the count of entries, every
    field and ``last_active`` travel with the file because nothing is read or
    rewritten to carry them.

    Called from the daemon's startup and nowhere else — the one process that
    owns the register — and not from :func:`agents_file`, so that asking for
    the path never mutates a host's state. A test suite constructs the objects
    that read the register but never runs that startup, which is exactly the
    separation that keeps a run of the suite from renaming the host's file
    under a daemon that is still reading the old name.

    Nothing moves once the new name exists (an older daemon that re-created the
    legacy file leaves both, and the new name governs), a register that never
    existed is not created, and a move that cannot happen — a read-only home, a
    permission boundary, a concurrent caller that got there first — answers
    ``False`` and leaves the legacy file exactly where it is.
    """
    directory = config_dir() if base is None else base
    target = agents_file(directory)
    legacy = directory / _LEGACY_AGENTS_NAME
    try:
        if target.exists() or not legacy.exists():
            return False
        legacy.rename(target)
        return True
    except OSError:
        return False


def config_path() -> Path:
    """Returns the config file path, under the global root like everything else."""
    return config_dir() / "config.toml"


#: The name of the file holding the configuration service's token (issue #3277).
AUTH_FILE_NAME = "auth.json"


def auth_file() -> Path:
    """Returns where the configuration service's key lives, beside the file it replaces.

    ``~/.emrg/global/auth.json``: ``{token, machine_id, login, user_id}``, written at
    :data:`CONFIG_FILE_MODE`; a logout empties ``token`` and leaves ``machine_id`` where it
    was, so the next login is this machine again rather than a second one. It is a **key,
    not configuration** — the design keeps it on the machine for one reason, that the
    alternative is a browser round-trip on every start — and it is deliberately not the
    file the settings page edits.

    The path is derived here rather than in the module that reads it so the two files
    deciding where configuration comes from are one line apart, and so no second spelling
    of the name appears: :func:`emrg.server.remote_config.read_auth` asks this function,
    and nothing else names ``auth.json``.
    """
    return config_dir() / AUTH_FILE_NAME


def _refuse_non_regular(path: Path) -> None:
    """Refuse a config subject that is not a regular file, naming its kind (issue #2103).

    ``kind`` comes from the tool layer's path-taking reader
    (:func:`emrg.tools.base.non_regular_kind` — the one ``#2062``, ``#2076`` and the
    daemon's own readers share), and the refusal is
    :class:`emrg.memory.NotARegularFile`, which is an ``OSError`` naming the kind.

    Being an ``OSError`` is the point rather than an implementation detail: every reader
    in this module already answers a file it cannot read — a missing one (``load_config``
    raises ``FileNotFoundError``), a corrupt one (the two section loaders fall back to
    their defaults) — so routing the refusal through that same class keeps each reader's
    contract exactly as written. The only behaviour that changes is that the answer
    *arrives*.

    Measured 2026-10-11 (``cyc20261011-134612``) on master ``3f18f6a6``, one child process
    per arm under this parent's 8 s cap, the subject built under a ``TemporaryDirectory``
    with ``config_path`` re-pointed at it before any call:

        arm                          regular            directory              FIFO
        load_config(path=…)          returns            IsADirectoryError      no return, 8 s
        load_config()                returns            IsADirectoryError      no return, 8 s
        load_sandbox_config()        returns            returns defaults       no return, 8 s

    The **directory** column is the reading that fixes the design: the kind one over
    already produces each site's answer, so the refusal adds no new answer. Every arm here
    is a **reader**, and that is now the whole population: the configuration is the
    service's (design 2026-12-12 §01), so the one file this module can still open is one a
    host created before the service existed — read by the migration that carries it up and
    deletes it, and by nothing in a production path.

    An **open is not a read**: on a FIFO it waits at the open until a writer appears and
    raises nothing, so no ``except (OSError, …)`` around these call sites can bound the
    consequence. Three of them run before the daemon has an event loop at all — they are
    called from ``EmrgServer.__init__``, which reads the ``[update]`` and ``[sandbox]``
    sections there.
    """
    # A missing path is not a refusal: it raises `FileNotFoundError` from the `stat`,
    # which is the answer callers of a missing config already handle. One syscall,
    # on the path the open is about to follow.
    kind = non_regular_kind(path)
    if kind:
        raise NotARegularFile(
            f"{path} is {kind}, not a regular file. This reader opens the config file "
            f"directly, and opening it blocks until a peer appears — a FIFO waits for a "
            f"writer, a socket for a connection — so the call would never return, and "
            f"neither would the daemon: two of these readers run in "
            f"`EmrgServer.__init__`, before any handler exists to time them out."
        )


def _read_config_text(path: Path) -> str:
    """``path.read_text()`` after asking its kind (``_refuse_non_regular``).

    Every read of the config file in this module goes through here, and
    ``tests/test_config.py::test_no_read_text_reaches_the_config_unasked`` parses this
    file to keep it that way: a reader that reaches its subject through ``Path``'s own
    convenience method is the shape that keeps being missed (``#2095``/``#2096``).
    """
    _refuse_non_regular(path)
    return path.read_text(encoding="utf-8")


def read_config_text(path: Optional[Path] = None) -> str:
    """The configuration file's text, or ``""`` when there is no file at all.

    The one way a reader outside this module may open the file: the migration that carries
    a pre-service file up asks here rather than through ``Path.read_text``, so the kind
    guard above is the only way in — a FIFO in the file's place would otherwise block the
    login that runs the migration instead of answering.

    A missing file is the fresh-install answer and is returned as empty text. Whether empty
    text means "no file" or "an empty file" is not a distinction the caller can act on
    differently: both render as no configuration.
    """
    target = config_path() if path is None else Path(path)
    if not target.exists():
        return ""
    return _read_config_text(target)


def load_config(path: Optional[Path] = None) -> EmrgConfig:
    """Load configuration from a file: a development and migration source only.

    The daemon does not start on this. It starts on
    :func:`emrg.server.config_apply.load_config_for_startup`, which reads the configuration
    service, and nothing falls back to a file. What is left is the ``path`` a test points
    at its own scratch tree, and the pre-service file
    :func:`emrg.server.remote_config.migrate_local_config` reads once before deleting it.
    """
    cfg_path = config_path() if path is None else Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"config not found at {cfg_path} — create it with [llm] section"
        )

    return parse_config(_read_config_text(cfg_path))


def parse_config(text: str) -> EmrgConfig:
    """Build a configuration from TOML text, whoever read it (issue #3277).

    Two sources now produce this text — the file :func:`load_config` reads, and the
    configuration service (:mod:`emrg.server.remote_config`) — and they differ in **where
    the bytes come from**, never in what the bytes mean. So the meaning lives here, once:
    a field added to ``[llm]`` reaches both sources, and neither can resolve a placeholder
    or default a key differently from the other.

    ``tomllib.TOMLDecodeError`` propagates on purpose: a caller that was handed malformed
    text has to say so, and the service answers 422 for exactly this case rather than
    storing text it cannot read back.
    """
    data = tomllib.loads(text)
    llm_data = data.get("llm", {})

    # stream_options: None = no stream_options sent (for Kimi etc.)
    raw_stream_opts = llm_data.get("stream_options")
    if raw_stream_opts is None and "stream_options" not in llm_data:
        stream_opts: Optional[dict] = {"include_usage": False}  # default
    else:
        stream_opts = raw_stream_opts  # explicit None disables it

    llm = LlmConfig(
        base_url=llm_data.get("base_url", "https://api.deepseek.com"),
        api_key=llm_data.get("api_key", ""),
        model=llm_data.get("model", "gpt-4o-mini"),
        max_tokens=llm_data.get("max_tokens", 8192),
        temperature=llm_data.get("temperature", 0.7),
        max_tool_rounds=llm_data.get("max_tool_rounds", 270),
        context_window=llm_data.get("context_window", 131072),
        auto_compact_threshold=llm_data.get("auto_compact_threshold", 0.0),
        models=llm_data.get("models", []),
        vision_default=llm_data.get("vision", False),
        # The startup path goes through the same resolution `/model` uses
        # (rant 2026-09-17T16:53:02): an entry's own `vision` wins over the
        # top-level key, so a declared-per-model flag is no longer dead config.
        vision=resolve_model_vision(
            llm_data.get("models", []),
            llm_data.get("model", "gpt-4o-mini"),
            llm_data.get("vision", False),
        )[0],
        stream_options=stream_opts,
        context_refresh_interval_ms=llm_data.get("context_refresh_interval_ms", 0),
    )

    # Resolve ${ENV_VAR} placeholders in the API key
    if llm.api_key.startswith("${") and llm.api_key.endswith("}"):
        var_name = llm.api_key[2:-1]
        llm.api_key = os.environ.get(var_name, llm.api_key)

    # `[mcp]` is parsed here, by the module that owns its shape, so the daemon reads one
    # object per startup instead of opening a second source for the one section the four
    # above do not cover (design 2026-12-12 §01: the profile body is the configuration).
    from emrg.mcp.config import _mcp_from

    return EmrgConfig(llm=llm, sandbox=_sandbox_from(data),
                      client=_client_from(data), mcp=_mcp_from(data),
                      gui_lang=_gui_lang_from(data))


def _gui_lang_from(data: dict) -> str:
    """Read the host's ``[gui] lang`` choice out of a parsed config file.

    :param data: the parsed TOML document.
    :returns: ``"zh"``, ``"en"``, or ``""`` when the GUI follows the system (or the
        value is missing or not one of the two).
    """
    section = data.get("gui", {})
    if not isinstance(section, dict):
        return ""
    lang = section.get("lang", "")
    if not isinstance(lang, str):
        return ""
    lowered = lang.strip().lower()
    return lowered if lowered in ("zh", "en") else ""


def resolve_prompt_language(ui_lang: str, *, env: Optional[dict] = None) -> str:
    """Which system prompt language to render: ``"zh"`` or ``"en"``.

    ``ui_lang`` is the host's ``[gui] lang`` choice. ``""`` means "follow the
    system", and then the operating system's language decides: the POSIX locale
    variables first, then the platform's own locale call.
    """
    value = (ui_lang or "").strip().lower()
    if value in ("zh", "en"):
        return value
    environ = os.environ if env is None else env
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        raw = environ.get(name, "")
        if raw:
            return "zh" if raw.strip().lower().startswith("zh") else "en"
    tag = _os_language_tag()
    return "zh" if tag.startswith(("zh", "chinese")) else "en"


def _os_language_tag() -> str:
    """The operating system's language tag, lowercased, or ``""`` when unknown."""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(85)
        # Windows: "zh-CN" or "en-US". Non-Windows has no windll and falls through.
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):  # type: ignore[attr-defined]
            return buf.value.strip().lower()
    except Exception:
        pass
    try:
        return (locale.getlocale()[0] or "").strip().lower()
    except Exception:
        return ""


def _client_from(data: dict) -> ClientConfig:
    """Read the ``[client]`` section out of a parsed config file.

    :param data: the parsed TOML document.
    :returns: the section's value, defaulting to ``theme = "auto"``.
    """
    section = data.get("client", {})
    if not isinstance(section, dict):
        return ClientConfig()
    theme = section.get("theme", "auto")
    if not isinstance(theme, str) or theme.strip().lower() not in ("auto", "dark", "light"):
        # Unknown or malformed: `auto` is the documented default and the safe reading. The client
        # cannot fail to start over a colour, and silently forcing the wrong palette would be
        # worse than detecting.
        return ClientConfig()
    return ClientConfig(theme=theme.strip().lower())


def _sandbox_from(data: dict) -> SandboxConfig:
    """Read the ``[sandbox]`` section out of a parsed config file.

    :param data: the parsed TOML document.
    :returns: the section's value, defaulting to the new bash tool.
    """
    section = data.get("sandbox", {})
    if not isinstance(section, dict):
        return SandboxConfig()
    pwsh_path = section.get("pwsh_path", "")
    return SandboxConfig(
        pwsh_path=pwsh_path if isinstance(pwsh_path, str) else "",
    )


#: The three shapes of "this reader could not read the file", in **one home**: the two
#: section loaders below catch the same set, and a second spelling of it drifts.
#:
#: * `OSError` — a missing file, a permission bit, a directory, a FIFO (`NotARegularFile`
#:   is an `OSError` on purpose, so its refusal lands in this handler);
#: * `tomllib.TOMLDecodeError` — the format's own parse error;
#: * `UnicodeDecodeError` — bytes that are not UTF-8. It is a **`ValueError`, not an
#:   `OSError`**, so a tuple spelled `(OSError, TOMLDecodeError)` reads like "every way
#:   reading this file can fail" and lets this one escape: measured 2026-10-14
#:   (`cyc20261014-044441`) on master `6aebd45f`, a config holding one non-UTF-8 byte made
#:   both loaders raise out of `EmrgServer.__init__`, where their docstrings promise the
#:   defaults that the directory and the FIFO beside them already get.
_UNREADABLE_CONFIG = (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError)


def load_sandbox_config() -> SandboxConfig:
    """Load only the ``[sandbox]`` section.

    The daemon constructs its tool registry from this. Missing config file or
    missing section → the defaults (the ``pwsh_path`` chain decides), the way every
    section loader here tolerates both. There is no environment override:
    the one that existed named a rollback P7 retired.
    """
    cfg = SandboxConfig()
    cfg_path = config_path()
    if cfg_path.exists():
        try:
            data = tomllib.loads(_read_config_text(cfg_path))
        except _UNREADABLE_CONFIG:
            data = {}
        cfg = _sandbox_from(data)
    return cfg



#: The mode a file holding a secret must have. The configuration itself no longer lives on
#: this machine (design 2026-12-12 §01), so the file this constant now dresses is
#: ``auth.json`` — the token and machine id that say which account this is and which profile
#: it picked. It is private on the same rule as the daemon's token file
#: (``emrg.server.atomic.atomic_write_bytes``), and ``emrg.server.remote_config.write_auth``
#: is the one writer that passes it.
CONFIG_FILE_MODE = 0o600

#: The ``api_key`` a first-run config once carried, and a profile migrated from a pre-service
#: ``config.toml`` can still hold. It is a **sentinel**, not a key: it means "the host has not
#: set one yet".
#:
#: The path that spends the request, ``emrg.server.llm.LlmClient._headers``, refuses it rather
#: than sending ``Bearer sk-...`` and reporting the provider's 401 as a provider fault (issue
#: #2256); the GUI's reader shows "not configured" for it. Both read this constant, so the
#: value is stated once, here.
PLACEHOLDER_API_KEY = "sk-..."
