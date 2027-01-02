"""EMRG server daemon.

Mirrors the Rust emrg-server. Listens for IPC connections, processes tasks,
runs the tool-calling loop, and drives background evolution tasks via the scheduler.

IPC transport is abstracted by emrg.connect:
  - Unix Domain Socket on macOS/Linux
  - Named Pipe on Windows
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import signal
import socket as _socket
import shutil
import subprocess
import tempfile
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urlparse

import yaml
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from emrg._win import win32_no_window_kwargs
from emrg.config import (
    LlmConfig,
    SandboxConfig,
    config_dir,
    logs_dir,
    find_model_entry,
    load_sandbox_config,
    register_for_reading,
    resolve_model_vision,
    resolve_prompt_language,
)
from emrg.connect import EMRGD_PORT, cleanup_server, is_server_running_sync
from emrg.server.abort_runs import AbortRuns
from emrg.server.agents import AgentRegistry
from emrg.server import terminal as session_terminal
from emrg.server.atomic import atomic_write_bytes
from emrg.server.config_apply import (
    ApplyOutcome,
    ConfigApplier,
    StartupConfigError,
    describe,
)
from emrg.server.llm import (
    CONTENT_FILTER_ERROR,
    CONTENT_FILTER_FINISH,
    CONTENT_RISK,
    CONTEXT_TOO_LONG,
    EMPTY_ANSWER_ERROR,
    LENGTH_LIMIT_ERROR,
    LlmClient,
    carries_provider_reason,
    classify_llm_error,
    is_overlong_error,
    length_continue_note,
    truncated_tool_call_note,
    with_content_risk_hint,
)
from emrg.server.git_utils import (
    _detect_git_remote,
    no_prompt_env,
    parse_gh_auth_user,
    resolve_git_gh,
)
from emrg.sandbox import escalation
from emrg.sandbox.policy import DEFAULT_MODE as DEFAULT_SANDBOX_MODE
from emrg.sandbox.policy import SANDBOX_MODES, resolve_policy
from emrg.sandbox.grants import manifest_targets
from emrg.sandbox.fence import file_refusal
from emrg.sandbox.roots import (
    canonical_path,
    granted_grants,
    judge_extra_root,
    judge_root_removal,
    stored_grants,
)
from emrg.mcp import McpManager, McpConfig, load_mcp_config
from emrg.mcp.config import save_mcp_config
from emrg.server import content_risk_probe
from emrg.server import remote_config as config_service
from emrg.server import scheduled_messages
from emrg.server.tool_schedule import BATCH_NUM_PARAM, plan_batches
from emrg.server.tool_types import ToolResult
from emrg.server.usage_ledger import UsageLedger
from emrg.memory import (
    INDEX_COUNT_WARN,
    INDEX_SIZE_WARN,
    INDEX_TITLE_MAX_CHARS,
    MEMORY_INDEX_NAME,
    MEMORY_REF_DIRNAME,
    AgentMemoryStore,
    SessionMemoryStore,
    is_index_row,
)
from emrg.protocol import (
    EvolutionLog,
    InstanceIdentity,
    ServerPong,
    TaskRequest,
    new_task_id,
)
from emrg.session import (
    DELIVERED_MARKER,
    Session,
    _REWIND_DESCRIPTOR_LIMIT,
    is_safe_session_id,
    last_n_messages,
    records_to_messages,
    session_dir,
    session_id_refusal_reason,
    stamped_user_text,
)


# ── 会话级 sandbox 档位（rant 2026-09-30T09:30:16）─────────────────────
#: The tier a turn that a **client** started runs at when neither the session
#: nor the message declared one — the host's ruling B (2026-09-30T09:29).
#:
#: Deliberately *not* ``policy.DEFAULT_MODE``, and it must never become it: that
#: constant stays ``danger-full-access``, pinned by ``tests/test_bash_v2_policy.py``.
#: For an agent session nobody asked to confine, the host ruled the fail-safe is
#: confinement, so this default is applied only where a client's turn begins and
#: never inside the injection rule that every path shares.
SESSION_DEFAULT_SANDBOX_MODE = "workspace-write"


def resolve_client_tier(session, req_sandbox: str | None = None) -> str:
    """The sandbox tier a turn that a client started in ``session`` runs at.

    The session is the source of truth (rant 2026-09-30T09:30:16): a tier set on
    it wins, the tier the message itself carried is the fallback an older client
    still relies on, and only when neither says anything does the ruling's
    default apply.

    Called where a client's turn *begins* — the one place that knows the turn is
    a client's — rather than inside ``_inject_tool_arguments``, which the
    scheduler's task turns also pass through and whose tiers must stay their own
    (a scheduled task keeps its ``tasks.yml`` tier).
    """
    stored = getattr(session, "sandbox", None)
    if stored:
        return stored
    return req_sandbox or SESSION_DEFAULT_SANDBOX_MODE

# ── 日志脱敏（rant 2026-08-06T10:21:26）────────────────────────────
# 规则本体在 `emrg.server.redaction` —— 一句话，因为两个 shell 工具要记录它们即将 spawn
# 的 argv，而工具无法 import 本模块（本模块 import 工具）。
# 随规则一起删掉了 dict/list 递归形式与按键名脱敏：它们是为「tool call 参数进 emrgd.log」
# 写的，而工具调用日志只记录工具的**名字与 intent**、从不记录参数，全树再无别的字典经过
# 脱敏（2026-10-12 实测：无调用者，只有 pinned 它的 5 个测试）。本模块一律用
# `redact_string` 遮蔽后再输出；要**截断**的行（`task received` / `rant recorded` /
# memory reflection 的 tool result）用 `redact_prefix` —— 先过规则再取窗口，因为
# `redact_string(x[:N])` 看不见跨过截断点的凭据（2026-10-13 实测：60 字符窗口里落在
# 第 48 位的密钥留下 12 个明文字符）。
from emrg.server.redaction import redact_prefix, redact_string

from emrg.tools import ToolRegistry
from emrg.tools.base import non_regular_kind, special_file_refusal
from emrg.tools.bash_tool_v2 import BashToolV2
from emrg.tools.pwsh_tool_v2 import PwshToolV2
from emrg.tools.shell_dialects import (
    SHELL_TOOL_NAME_WINDOWS,
    SHELL_TOOL_NAMES,
    shell_tool_name,
)
from emrg.tools.read_tool import ReadTool
from emrg.tools.write_tool import WriteTool
from emrg.tools.edit_tool import EditTool
from emrg.tools.glob_tool import GlobTool
from emrg.tools.grep_tool import GrepTool
from emrg.tools.submit_rant_tool import SubmitRantTool
from emrg.tools.life_tools import GetAgentLifeTool, SetAgentLifeTool
from emrg.server.life import (
    JUDGE_AGENT_NAME,
    judge_dir,
    life_section,
)
from emrg.address import (
    AddressError,
    decode_address,
    group_address,
    host_address,
    session_address,
)
from emrg.server import inbox as inbox_store
from emrg.server import model_scope
from emrg.server.model_scope import ModelChoice
from emrg.tools.group_tool import GroupItemTool, GroupTool
from emrg.tools.mail_tool import (
    RecallMessageTool,
    SendMessageTool,
    TouchSessionTool,
)
from emrg.tools.scheduled_tool import (
    CancelScheduledTool,
    ListScheduledTool,
    ScheduleMessageTool,
)
from emrg.tools.session_model_tool import SessionModelTool
from emrg.tools.subagent_tool import SubagentTool
from emrg.skills.loader import load_skills, load_skills_with_shadows
from emrg.skills.registry import ensure_catalog_file, load_catalog_skills, skill_is_managed
from emrg.server.rants import append_rant, delete_rant, list_rants
from emrg.server.scheduler import (
    MIN_INTERVAL,
    TaskScheduler,
    read_task_run_records,
    task_run_files,
)
from emrg.server import logcontext
# The account's relay: one outbound connection that says this machine is running, and the
# tunnels another machine's session arrives through (host request, 2026-12-14).
from emrg.server.relay import link_from_auth as _relay_link_from_auth
from emrg.server.relay import split_remote as _relay_split_remote
from emrg.server.relay import remote_session_id as _relay_session_id

logger = logging.getLogger(__name__)


def _log_config_command(name: str, result: dict) -> None:
    """One line per failed configuration command (host 2026-12-13).

    The login flow got its own lines because a host pressed a button and nothing
    happened. The rest of the configuration screen reaches the service through the
    same socket and failed into the same silence, so each of these answers its own
    line: which command, and which ``kind``.

    Not the reason: the frame cannot carry one. `RemoteConfigError.as_dict` withholds
    ``detail`` because it quotes response text, so a ``detail=`` printed here was
    structurally always empty — five refusal lines on a live install named nothing
    (measured 2026-12-13). The exception logs its own sentence as it is dropped; this
    line names the command it belonged to.
    """
    if result.get("ok"):
        return
    logger.warning("%s → failed kind=%s", name, result.get("kind") or "(none)")

#: The rolling 24-hour token ledger's file (rant 2026-11-19T09:31:00). Module level, and
#: read per call by `_usage_ledger` rather than captured in `__init__`: a ledger instance
#: held on the server would put every test that drives a tool loop into the HOST's own
#: file, which is the one file whose contents the host actually reads.
_USAGE_LEDGER_PATH = config_dir() / "usage-ledger.jsonl"

#: The tools a **host-named writable root** reaches (rant 2026-10-09T09:43:39).
#:
#: The same set the tier is injected into, and it must stay that set: a root a
#: spawned command can write but ``write`` cannot (or the reverse) is exactly the
#: asymmetry ``emrg/sandbox/roots.py`` exists to make impossible. Written once
#: here because the injection site reads it twice — for the tier and for the
#: roots — and two hand-written unions would be two chances to drift apart.
_ROOT_CONSUMING_TOOLS = SHELL_TOOL_NAMES | {"write", "edit"}

#: The file tools whose caller has to be nameable, because one of them decides
#: whether another may replace a file's whole content (issue #2652). ``read`` is
#: here and not in ``_ROOT_CONSUMING_TOOLS`` on purpose: it consumes no root, and
#: adding it there would hand a read the write tier's boundary.
_CALLER_IDENTIFIED_TOOLS = {"read", "write", "edit"}

#: The tools a **host conversation** is offered, by name (issue #2465).
#:
#: This is a whitelist, and naming a tool is the only way to offer it: a tool
#: registered in ``build_tool_registry`` but named in neither this list nor
#: ``scheduled_task_tool_names()`` is invisible to every session. That is the
#: point — some tools are meaningful for one kind of turn and not another — but
#: it makes adding a tool a two-part act, and the second part is here.
#:
#: The shell entry is the platform's dialect rather than the word ``"bash"``: on
#: Windows the registered tool is ``pwsh``, so a list spelled ``"bash"`` would be
#: intersected away and the session would lose its shell silently.
#:
#: The platform is a parameter for the same reason it is one in
#: ``shell_tool_name``: the coupling that matters is that this set and the
#: registry it is intersected with were built for **one** platform, and a fact the
#: Windows CI leg alone can reach is a fact no host can check. Stating the platform
#: makes the pair askable about either dialect on any host.
def default_tool_names(platform_name: str | None = None) -> list[str]:
    """The tool names a host conversation may use (issue #2465)."""
    return [
        shell_tool_name(platform_name), "read", "write", "edit", "glob", "grep",
        "submit_rant", "subagent", "send_message", "touch_session",
        "recall_message", "session_model",
        "schedule_message", "list_scheduled", "cancel_scheduled",
        # Reading a life value is not a privilege: the register is a file every
        # session can open, so the tool spares a turn the round trip rather than
        # guarding anything. `set_agent_life` is absent here on purpose and is
        # added to one agent's turn alone — see `judge_tool_names`.
        "get_agent_life",
    ]


def scheduled_task_tool_names(platform_name: str | None = None) -> list[str]:
    """The tool names a scheduled task's round may use (issue #2465).

    The same set a host conversation is offered, stated here separately because it
    is read in a different place — a round that inherited a conversation's list
    would carry whatever that list happened to hold at the time. A tool offered to
    one kind of turn and withheld from the other is a deliberate split rather than
    an accident, so the test comparing the two lists makes the next one be written
    down instead of appearing.
    """
    return default_tool_names(platform_name)


def effective_tool_names(
    registry: ToolRegistry, requested: list[str] | None,
    platform_name: str | None = None, extra: list[str] | None = None,
) -> list[str]:
    """``(requested or the default set) ∩ registered``, in the caller's order.

    Intersection, not validation (issue #2465): a name that is not registered is
    dropped in silence rather than refused, because a message naming a tool this
    build does not carry is a message from a different build, and failing the
    whole turn over it would make one stale name cost the round. Duplicates
    collapse to their first occurrence, so the set cannot be handed the same tool
    twice.

    ``platform_name`` is the platform ``registry`` was built for; it reaches
    ``default_tool_names`` so that this intersection can be asked the question the
    Windows runner asks, on any host.

    ``extra`` names tools discovered at runtime rather than shipped in the build —
    an MCP server's tools, whose names no module can state in advance. They join
    the **default** set only: a caller that named its own list is describing a
    turn, and widening it with whatever a server happened to publish would make
    that list mean less than it says. A name in ``extra`` that this run does not
    hold is dropped by the same intersection as any other.
    """
    names = (
        default_tool_names(platform_name) if requested is None
        else list(requested)
    )
    if requested is None and extra:
        names = names + [name for name in extra if name not in names]
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        if registry.get(name) is not None:
            out.append(name)
    return out

#: The one tool whose reach is decided by *who is asking* rather than by what the
#: build carries. It is registered like every other tool and offered to one agent.
LIFE_JUDGE_TOOL = "set_agent_life"


def judge_tool_names(names: list[str], cwd: str | os.PathLike[str]) -> list[str]:
    """``names``, plus the judge's write tool when this session *is* the judge.

    The write is the judge's alone, and this is the whole of that rule. It is a
    pure function over a list and a directory so that the question can be asked
    without building a turn — and so that "every other agent's tool schema lacks
    it" is a statement some test can hold, rather than a property nobody can see.

    Directory, not name: a session's working directory is what an agent row's
    ``path`` points at, so it is the same fact the register states, read from the
    side that is already here. Matching on a registered name would mean asking the
    register what this session is called, and the register is the thing the tool
    writes.

    Appended last and skipped when already present: the caller's order is what the
    model sees, and a duplicated schema is a payload the provider may reject.
    """
    if LIFE_JUDGE_TOOL in names:
        return list(names)
    if str(cwd) == str(judge_dir()):
        return [*names, LIFE_JUDGE_TOOL]
    return list(names)


#: How much of a child session's final answer a `subagent` call returns, in
#: characters (issue #2451). The answer is the one thing the parent gets back, so it
#: needs a ceiling — a child that dumps a whole file would spend the parent's context
#: on material the parent asked not to carry. Cut, and **said to be cut**, because a
#: silently truncated report reads as a complete one.
_SUBAGENT_ANSWER_CHARS = 6000

# ── Jinja2 template environment for system prompt ──
_jinja_env = None

def _get_jinja_env() -> "jinja2.Environment":
    """Lazy-init the Jinja2 environment pointing at the prompts directory."""
    global _jinja_env
    if _jinja_env is None:
        import jinja2  # type: ignore[import-untyped]
        _jinja_env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(Path(__file__).parent / "prompts"),
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )
    return _jinja_env


# ── Module-level constants ──
# Which files `_collect_agent_context` reads out of a session's cwd into the prompt,
# in precedence order. Named rather than inline for the same reason the cap below is:
# a guard that reads this list — that the files it embeds name paths this repository
# still has (`tests/test_agent_context_paths.py`) — would otherwise carry a second
# spelling of the set, and the two could disagree about what is embedded at all.
PROJECT_CONTEXT_FILES = ("CLAUDE.md", "AGENTS.md", "Agent.md", "MANIFESTO.md")

# How much of each agent-context file (Agent.md and its siblings — see
# `_collect_agent_context`) reaches the prompt. Named rather than inline so the
# guard that keeps this repo's own `Agent.md` inside it reads the same number the
# truncation uses: a second spelling could disagree with the code that cuts.
PROJECT_CONTEXT_MAX_CHARS = 8000

# Lines a memory index may reach before the reflection prompt asks the agent to
# compact it (`_memory_index_compaction_note`). **Lines of the file**
# (`len(text.splitlines())`) — nothing is parsed, so the reading has no format
# assumptions, which is what makes it answer for a hand-maintained table as well as
# for the row-per-entry indexes.
#
# The number is not a taste: `MEMORY_INDEX_ROW_CAP` rows of
# `memory.INDEX_TITLE_MAX_CHARS` (512, the per-row write-time truncation) must fit the
# embed cap's budget, which is the third constant — the three sit together in
# `emrg/memory.py` and `daemon._cap_memory_index` applies the third. **A row owns its
# newline** (the budget is measured on the file, not on the characters alone), so the
# derivation is `100 x (512 + 1) = 51,300`, and it was written as `100 x 512 = 51,200`
# — which was one newline per row short and made this comment's own promise false:
# measured 2026-09-26, 100 maximum-width rows are 51,300 chars, so the cap truncated the
# index (the first 99 rows kept, the newest dropped) while the trigger stayed silent.
# The budget moved to 51 KiB for that arithmetic (`memory.INDEX_SIZE_WARN` carries the
# reading); this comment states the invariant, and
# `tests/test_memory_index_row_cap_fits_the_budget.py` measures it from both sides. So,
# with every line inside the row cap, "lines <= 100" *is* "the whole index fits in the
# prompt", and the rule is conservative in the direction that matters: it can fire on an
# index that would have fit, never miss one that would not.
#
# What it replaces counted a subset: the retired 50-*cycle*-row plus
# `cycle-archive-YYYYMMDD.md` protocol measured its rows out of a file that could
# satisfy it while being 108,491 chars and 195 lines (the reading is quoted at
# `_cap_memory_index` as the incident the cap came from), i.e. the condition held
# at the moment the prompt could not hold the index.
MEMORY_INDEX_ROW_CAP = 100

# What makes a line a **row** of an index, for the one reading that needs the shape.
# The line count and the size reading above are format-free on purpose (a hand-written
# table answers them like a row-per-entry index); the per-row bound cannot be, because
# the rule it enforces is a bound on a *row*, so the predicate is by shape — and it is
# **one function with two readers**: `is_index_row` (`emrg/memory.py`) is called here and
# by `scripts/check-memory-index.py`, so the trigger and the reading count the same lines.
# It was spelled here as `"- "` alone, and a table index fell through both — the two
# shapes, and the incident, are at `memory.is_index_row`.

# How much of an over-budget index `_cap_memory_index` keeps from its **head**, in
# characters. The rest of the budget goes to the **end** of the file, and the middle is
# what is dropped — issue #1676's open decision, taken here and stated at the cap.
#
# Keeping one end always throws away one of the two parts of an index a reader needs,
# and in these files the two parts sit at opposite ends: the durable rows are written
# at the top (the "read this first" rows and the topic memories every session starts
# from), and the newest rows are appended at the bottom. The middle is the oldest
# per-cycle bulk, which is what the compaction rule is aimed at. Measured 2026-09-28 on
# this host's evolution index (46,190 chars, 103 lines): its first twelve lines — the
# header and its standing rows — are 4,352 chars, and its last eight are 7,503. A
# quarter of the budget (12,800) is therefore enough for a head of that shape with room
# to spare, and the tail keeps the remainder because the newest rows are the ones a
# session has not read yet. The rejected alternatives are at `_cap_memory_index`.
MEMORY_INDEX_CAP_HEAD_CHARS = INDEX_SIZE_WARN // 4

# The two memory context keys whose value is the **body** of an index — the whole of
# the memory block that changes when a memory is written. They are deliberately kept
# out of `_build_system_prompt`'s render context (rant 2026-10-15T12:57:39, issue
# #2292): the system prompt is the prefix a provider's prompt cache matches on, and
# rendering the bodies into it meant every written row moved the prefix's bytes from
# the memory section onward. Measured on the session that filed the rant: the two
# indexes occupied 47,351 of that prompt's 81,064 characters, and a further 14,695
# static characters followed them, so one new row re-sent ~61,700 characters that had
# not changed, on every request. The bodies ride in the per-round `[context]` message
# instead (`_memory_context_block`) — the placement `current_time` took on 2026-08-23
# (rant 2026-08-23T13:54:14), which is the precedent this follows.
MEMORY_INDEX_BODY_KEYS = ("agent_memory_index", "session_memory_index")


def _static_memory_context(data: dict[str, Any]) -> dict[str, Any]:
    """The memory keys a byte-stable prefix may carry — every one but the bodies.

    A filter rather than a promise about the template: `system.j2` cannot render a
    value its context does not hold, so this is what makes "writing a memory does not
    move the prefix" structural instead of a convention a later template edit can
    undo. Guarded by `tests/test_memory_block_leaves_the_prefix.py`.
    """
    return {k: v for k, v in data.items() if k not in MEMORY_INDEX_BODY_KEYS}

# The fields a connected client *displays*, so an applied profile that moves one of
# them must be broadcast rather than only logged (issue #1374).
# Measured before this existed: `vision = true` written into the running
# configuration moved the daemon's value while every connected client kept the
# answer from its last frame, because the only two things that report the effective
# vision are a `pong` and a `model_set` — and an apply is neither (the TUI's pings
# are event-driven: startup, reconnect, rewind).
#
# The set is exactly what that sentence says, and `context_window` was not (issue
# #1384). It was here because a `/model` prints the window on a switch line, which is
# a frame a client *asks* for; the reload frame's reader reads `type` / `model` /
# `vision` / `applied`, the persistent segment is `_format_status_left(title, sid,
# model, vision)`, and no GUI surface has a context gauge — so a window-only edit put
# a frame on the wire whose payload nothing read. The other applied fields are
# daemon-local in the same way, and every one of them is evidenced by the
# applied-profile log line below, which is their collector
# (rant 2026-09-17T16:52:57, requirement 3). A
# client surface that starts showing one of them adds it here, and the tests beside
# this frame pin membership in both directions.
BROADCAST_ON_APPLY = frozenset({"vision"})

#: The messages allowed to **move a connection's session subscription**
#: (rant 2026-11-24T14:29:19). Membership is a statement about the message's purpose,
#: not about whether it happens to carry a `session_id`: these four are the ways a
#: client attaches its view to a session — it starts a turn there (`task`), switches
#: to it (`resume_session`), or acts on that session's live turn (`cancel`,
#: `approval_response`). A message *about* another session — list its history, rename
#: it, resolve its cwd, compact it, delete it — is answered on its own reply path and
#: must leave this connection where it was, or it spends the rest of its life
#: receiving a session's stream it is not showing and missing the one it is.
SESSION_ATTACHING_MESSAGE_TYPES = frozenset({
    "task",
    "resume_session",
    "cancel",
    "approval_response",
})

#: The messages whose handler can wait on the config service for the whole login budget.
#:
#: `login_poll` and `login_start` retry against GitHub until the 25-second budget is spent
#: (`remote_config.LOGIN_TIMEOUT_SECONDS`). Awaiting one inside `_handle_client`'s read
#: loop stops that loop reading the next frame, so a heartbeat `ping` sent meanwhile goes
#: unanswered past the GUI's 3-second pong bound: the GUI drops the connection (and the
#: in-flight command's answer with it) and shows the login as `unreachable`, retrying
#: every 18 seconds. Measured 2026-12-15 on the host's Mac: `login_poll` blocked the loop,
#: `client disconnected during send` followed, and the login screen never recovered even
#: though the service's own answer was `upstream`. Each of these runs as its own task, so
#: the loop keeps answering `ping`. The config read/write messages stay on the serial
#: path: they are fast, and `set_config` followed by `get_config` must keep its order.
CONFIG_SERVICE_MESSAGE_TYPES = frozenset({
    "login_start",
    "login_poll",
    "logout",
    "list_machines",
    "rename_machine",
    "delete_machine",
})

# Windows TIME_WAIT retry: SO_EXCLUSIVEADDRUSE (the only anti-hijack option on
# Windows) blocks rebinding while accepted connections linger in TIME_WAIT.
# serve() treats EADDRINUSE-with-no-listener as a TIME_WAIT remnant and retries
# the bind for up to this many attempts at this interval (~10s), so a crashed
# daemon restarts without a 30-120s stall.
_TIME_WAIT_RETRIES = 20
_TIME_WAIT_RETRY_DELAY = 0.5


def _create_fixed_port_socket(port: int) -> _socket.socket:
    """Create + bind the daemon's fixed loopback listening socket.

    This is the daemon's ONLY single-instance admission (host rant
    2026-08-19T08:05:21): the kernel refuses a second bind on the same
    (addr, port) with EADDRINUSE — pure resource exclusivity with no file to
    forge/delete (PID files were the unreliable mechanism), no race window,
    and automatic release when the process dies. Raises OSError(EADDRINUSE)
    when another socket already owns the port; the caller treats a *live*
    listener as "emrgd already running" and exits itself.

    Socket options:
    - Windows: SO_EXCLUSIVEADDRUSE only. It forbids any other socket from
      binding the same port (SO_REUSEADDR alone would allow port hijacking).
      SO_EXCLUSIVEADDRUSE and SO_REUSEADDR are MUTUALLY EXCLUSIVE on Windows
      (the second setsockopt fails with WSAEINVAL 10022 — verified on the
      Windows CI matrix). The cost is that a closed listening socket with
      accepted connections lingering in TIME_WAIT blocks rebinding; serve()
      handles that with a listener-probe + bounded retry so a crashed daemon
      still restarts quickly (rant acceptance: "无 TIME_WAIT 卡死").
    - POSIX: SO_REUSEADDR only. It permits rebinding while TIME_WAIT sockets
      linger but does NOT allow two listeners on the same addr (that would be
      SO_REUSEPORT, which we deliberately never set) — exclusivity is kept.
    """
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.setblocking(False)
        return sock
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _non_regular_kind(path) -> str | None:
    """Name ``path``'s kind when opening it would never return — ``None`` for a regular file.

    The daemon reads files the agent or the client names, and **an open is not a read**:
    on a FIFO it blocks until a writer appears, on a socket until a connection does, and
    a character device has no end of file at all. Every one of these readers wrapped its
    read in ``except (OSError, UnicodeDecodeError)``, which cannot bound this — a FIFO
    raises nothing, it simply never returns. The read is synchronous inside a coroutine
    the daemon awaits on its event loop, so the block is the whole daemon, and the only
    recovery is a restart, which belongs to the host.

    The rule is the tool layer's, stated once there: ``special_file_kind`` is a whitelist
    (`#2062` taught `read`/`write`/`edit` to ask it, `#2076` the memory store). This
    reaches the layer's **path-taking** reader, ``non_regular_kind``, rather than
    restating the ``stat``-then-``special_file_kind`` pair a second time (issue #2081):
    one spelling of the whitelist, so a change to it reaches these readers too. What is
    added on top is one line — ``None`` when the ``stat`` itself fails, because that
    path's unreadability is what the call at hand already reports, and a raise here
    would escape the ``except OSError`` that wraps only the read which follows.

    Measured 2026-10-11 (`cyc20261011-025906`) on master ``63ee3a54``, each call in its
    own process killed by the parent's cap: ``open(<fifo>)`` did not return within 6 s,
    and ``EmrgServer._cap_memory_index(<fifo>)`` did not return within 25 s, while the
    three tools answered the same fixture in milliseconds.

    :param path: the candidate subject, as a ``pathlib.Path``.
    :returns: the noun phrase ``special_file_kind`` names (``"a FIFO (named pipe)"``),
        or ``None`` when the subject is a regular file or its kind could not be measured.
    """
    try:
        return non_regular_kind(path)
    except OSError:
        return None


def _decode_window_line(raw: bytes) -> str:
    """One line of a window, with the `\\r` a CRLF ending carries removed.

    ``Path.read_text`` translates ``\\r\\n`` to ``\\n`` on the whole-file path, so a window
    that kept the ``\\r`` would make the same file show one line ending when it is small
    and another when it is large. This is that translation, stated for one line.
    """
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    return raw.decode("utf-8")


def _decode_prefix(raw: bytes) -> str:
    """Decode a byte prefix that was cut at a page boundary, keeping whole characters.

    A page is cut at a **byte** budget, so the cut can land inside a multi-byte character.
    Dropping up to three trailing bytes repairs that; a `UnicodeDecodeError` earlier than
    the last three bytes is the file's own content, and it is re-raised so the caller
    reports a binary file — a prefix filter must not quietly turn a blob into text.
    """
    for cut in (0, 1, 2, 3):
        body = raw[: len(raw) - cut] if cut else raw
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start < len(body) - 3:
                raise
    raise UnicodeDecodeError(
        "utf-8", raw, max(0, len(raw) - 1), len(raw), "incomplete character at the cut"
    )


def _read_line_window(
    path, start: int, limit: int | None, max_lines: int, max_bytes: int, size: int
) -> tuple[list[str], int, bool]:
    """Read one window of a text file without holding the whole file in memory.

    The reader this replaces did ``path.read_text()`` and then sliced it, which is why a
    size wall had to sit in front of it: a 52 MB file became a 52 MB string and a list of
    a million more. A window is answerable without either — the file is scanned in
    chunks, only the requested lines are kept, and every byte is still counted, so
    ``total_lines`` stays exact and a client can say how much it is not showing.

    A page is bounded **twice** — ``max_lines`` lines and ``max_bytes`` of text,
    whichever fills first — because a line count alone bounds nothing: two thousand lines
    of a minified bundle is tens of megabytes, which is the frame size the old refusal
    existed to avoid.

    A line longer than a page is answered as its own prefix, and the scan **continues past
    it**: the bytes of that line are dropped, not the file. Stopping there would make every
    later page empty for as long as the reader kept its position — and a JSONL file with one
    huge record is exactly the population this reader exists for.

    Line endings are ``\\n``, with one trailing ``\\r`` removed per line by
    :func:`_decode_window_line`. The one reading that differs from ``read_text``'s
    universal newlines is a file whose lines end with a lone ``\\r``: it scans as a single
    line here. No such file exists in this tree, and this function is only reached for a
    file the whole-file path would have refused.

    ``UnicodeDecodeError`` propagates: a file that is not UTF-8 is reported as binary by
    the caller, exactly as the whole-file path reports it.

    :returns: ``(lines, total_lines, truncated)`` — the window, the file's exact line
        count, and whether anything follows the window.
    """
    if limit is None:
        limit = max_lines
    else:
        limit = min(limit, max_lines)
    selected: list[str] = []
    used = 0
    seen = 0
    newlines = 0
    ends_with_newline = False
    collecting = True
    cut = False
    tail = b""
    # The first `max_bytes` of a line too long to keep whole, held while the rest of that
    # line is skipped. Its newline is the only thing that ends it, and until then nothing
    # more is held: a file of one enormous line must not become a buffer of the same size.
    overlong = b""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            # Counted for every chunk, collected only while the window is unfilled: the
            # line count is the part that must stay exact after the page is full.
            newlines += chunk.count(b"\n")
            ends_with_newline = chunk.endswith(b"\n")
            if not collecting:
                continue
            buf = tail + chunk
            pos = 0
            while True:
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    break
                if overlong:
                    # The over-budget line ends here. It is one line, so it counts; a page
                    # that starts at it answers its prefix rather than nothing, and a page
                    # that starts after it goes on to collect the lines that follow.
                    pos = nl + 1
                    seen += 1
                    if seen < start:
                        overlong = b""
                        continue
                    if not selected:
                        selected.append(_decode_prefix(overlong))
                    cut = True
                    collecting = False
                    break
                raw = buf[pos:nl]
                pos = nl + 1
                seen += 1
                if seen < start:
                    continue
                if len(selected) >= limit or used + len(raw) > max_bytes:
                    collecting = False
                    break
                selected.append(_decode_window_line(raw))
                used += len(raw)
            if collecting:
                tail = buf[pos:]
                if overlong:
                    # Still inside that line: its remaining bytes are dropped, not held.
                    tail = b""
                elif len(tail) > max_bytes:
                    overlong = tail[:max_bytes]
                    tail = b""
    if collecting and overlong:
        # The file ends inside the over-budget line, so it is the last line.
        seen += 1
        if seen >= start and not selected:
            selected.append(_decode_prefix(overlong))
            cut = True
    elif collecting and tail:
        seen += 1
        if seen >= start and len(selected) < limit and used + len(tail) <= max_bytes:
            selected.append(_decode_window_line(tail))
    if size == 0:
        total = 0
    elif ends_with_newline:
        total = newlines
    else:
        total = newlines + 1
    return selected, total, cut or start - 1 + len(selected) < total


def _refuse_non_regular_file(path) -> None:
    """Raise, for a subject that cannot be read to an end, the ``OSError`` callers already answer.

    The predicate above answers *what* the subject is; this states *what happens next* at a
    site whose own ``except OSError`` already answers a file it cannot read — the refusal is
    an ``OSError``, so it lands in that handler and the reading the caller gets is the one
    its contract already promised for an unreadable file. Written once because the sites
    that need it are one shape: no new branch at any of them, only the answer that
    currently never arrives (`#2062`: a FIFO blocks at the open and raises nothing).

    A missing subject does **not** raise: :func:`_non_regular_kind` answers ``None`` when
    its ``stat`` fails, because absence is a case every caller here already has a branch
    for, and a writer among them must keep reaching it.

    :param path: the file about to be opened.
    """
    kind = _non_regular_kind(path)
    if kind is not None:
        raise OSError(f"{path} is {kind}, not a regular file")


def _unreadable_index_notice(path, exc: BaseException, *, where: str) -> str:
    """The sentence both carriers of a memory index use when the file cannot be read.

    One condition, one wording, two carriers: the system prompt's memory section
    (`_index_for_prompt`) and the `memories_list` frame's `index` field
    (`_index_for_frame`). `where` names what the missing rows are missing *from*,
    which is the only part the two do not share. The single-memory reader answers the
    same condition with the same facts in a different shape (`MemoryIndex.
    get_with_reason` returns the file name and the exception name as data, for a
    client that asked about one memory rather than about the index).

    It states the file and the exception verbatim: a reader deciding whether to retry
    needs to see that this is a `UnicodeDecodeError` on a path, not a missing memory.
    Nothing is cut here (`_cap_memory_index`'s notice, which means "text was dropped
    here", carries a leading `…` and this must not be confused with it).
    """
    return (
        f"[this memory index could not be read — {type(exc).__name__}: {exc}. "
        f"The file is {path}; its rows are not in {where}, and they come back when "
        "the file can be read again]"
    )


# The compaction instruction, rendered only for an index over a number its rule names
# (a line count past `MEMORY_INDEX_ROW_CAP`, a character count past `INDEX_SIZE_WARN`, or
# a row past `INDEX_TITLE_MAX_CHARS`) and always with the numbers of the reading that
# fired it — it lives in its own
# template, `emrg/server/prompts/memory_compaction.j2`, rendered through the same lazy
# `_get_jinja_env()` the other prompts use, so the wording is the host's to edit without
# touching Python (host 2026-09-25T15:10) and without restarting the daemon.
#
# Two properties of that text are deliberate and were both learned from the mechanism
# it replaces (rant 2026-08-28T22:12:16, PR #1067 — the previous consolidation
# instruction produced **zero** writes across nine real runs):
#
# * it states the target and the done condition as numbers, because "if it looks
#   long, consolidate" gave the agent nothing to reach for;
# * it offers no "skip if fine" exit — the *trigger* decides whether it appears, and
#   an agent asked to compact should not be able to answer that it declined.
#
# The steps themselves are prose on purpose: merging rows, shortening a row and
# dropping a superseded one all require reading the content, which is exactly what a
# script cannot do (it can only move a row, and a moved row leaves the prompt).
COMPACTION_TEMPLATE = "memory_compaction.j2"


def _memory_index_compaction_note(paths) -> str:
    """The compaction instruction for each index over a number its rule names.

    The condition is the *cap's* own, not the line count alone (issue #1676, W): a file
    over ``INDEX_SIZE_WARN`` characters — the budget `_cap_memory_index` cuts at — draws
    the note whatever its line count, as does a file with a row past
    ``INDEX_TITLE_MAX_CHARS`` or more than ``MEMORY_INDEX_ROW_CAP`` lines. The rule names
    three numbers and this fires on any of them, so every index the cap would cut is one
    the agent is asked to compact first.

    One section per index, because the subjects are separate files with separate
    readers, and an instruction naming the wrong one would send the agent to compact a
    file that is not over the cap. The caller's list is the same set as the two indexes
    `_collect_memory_data` embeds: the session's own and the agent's. Until 2026-09-28
    it also carried the instance root's index (issue #1606) for a session running inside
    the root; D9 moved the cycle records onto `{{ source_dir }}`, so that index is a file
    no writer of this session appends to, and the mechanism went with it.

    What remains at the old path is **deliberately not described here**, and the reason is
    the same one `review-queue.py` gives for its own paragraph: this function runs on every
    host and is not told which one it is on, so a directory listing, a file count or a byte
    size that is true of one host and absent on another is a claim the code cannot keep.

    The file is read *here* rather than handed a precomputed size, so the number the
    text prints is the number it counted: a caller passing one reading and the text
    printing another is how an agent comes to distrust both.

    An index that cannot be read is skipped rather than raised on, and it is *not*
    this prompt that reports it: this prompt carries no index text at all, so there
    is nothing here for a notice to replace. Two reasons the skip is still safe, and
    the first is the operative one — the count is per-round and stateless, so a read
    that fails is answered by the next round rather than by the agent (measured on a
    200-KB CJK index, `_index_for_prompt` raised on **37 of 121** reads while the
    file was being rewritten, so a torn read is ordinary rather than an emergency);
    and the condition *is* reported, by the carrier that does embed an index — the
    session's system prompt, rebuilt on every request through `_collect_memory_data`
    and `_index_for_prompt`, so the agent is never left believing the index was
    empty (`tests/test_daemon.py::test_an_unreadable_index_costs_the_section_not_the_turn`).

    :param paths: the index files to judge, one section per file over a number.
    :returns: the concatenated sections, or ``""`` when none is over one.
    """
    sections: list[str] = []
    for path in paths:
        if _non_regular_kind(path) is not None:
            # A different condition from the `except` below: this file was not read
            # because it cannot be read to an end. Skipped for the same reason the
            # torn read is — this note is advisory and per-round, and the section
            # that does embed an index reports what it could not read.
            logger.debug("index %s is not a regular file; not opened", path)
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = len(text.splitlines())
        rows = [len(line) for line in text.splitlines() if is_index_row(line)]
        # The trigger's condition is the cap's own (issue #1676, W): the cap cuts a file
        # whose **character** count is past `INDEX_SIZE_WARN`, so a file that large must
        # draw the note whatever its line count — the two were read against each other
        # for the first time on 2026-09-26, when 100 maximum-width rows (51,300 chars)
        # were truncated while `lines > 100` stayed silent. The per-row bound joins it
        # for the same reason: the rule names two numbers and only one of them had a
        # trigger at all (measured 2026-09-28: a 71-line index over the cap by 57% drew
        # no note, and a row of 4,280 chars drew none either).
        over_lines = max(0, lines - MEMORY_INDEX_ROW_CAP)
        over_chars = max(0, len(text) - INDEX_SIZE_WARN)
        over_rows = [length for length in rows if length > INDEX_TITLE_MAX_CHARS]
        if not (over_lines or over_chars or over_rows):
            continue
        rendered = (
            _get_jinja_env()
            .get_template(COMPACTION_TEMPLATE)
            .render(
                cap=MEMORY_INDEX_ROW_CAP,
                lines=lines,
                chars=len(text),
                size_warn=INDEX_SIZE_WARN,
                over_lines=over_lines,
                over_chars=over_chars,
                over_rows=len(over_rows),
                longest_row=max(rows, default=0),
                path=str(path),
                row_max=INDEX_TITLE_MAX_CHARS,
            )
        )
        # `_get_jinja_env` leaves `keep_trailing_newline` at its default (off), so a
        # template's own final newline is stripped on render. This note is
        # concatenated with the sections around it, so the separator is restored
        # here instead of resting on the template file's last byte.
        sections.append(rendered + "\n")
    return "".join(sections)


def _abort_run_sentence(record: dict, round_num: int) -> str:
    """One abort, said as *which abort of which run* (rant 2026-09-28T15:57:31, L3).

    The measurement behind it: 53 aborted cycles over two days, one cause, and
    every line about them said the same thing as the first — so the run was
    invisible to anyone who was not counting by hand. ``record`` is what
    :meth:`emrg.server.abort_runs.AbortRuns.note` returns (``count``,
    ``first_at``, ``last_at``); the sentence is built here rather than in the
    counter so both sites that report an abort say it the same way.
    """
    return (
        f"round {round_num}: the provider's content filter blocked the answer "
        f"(finish_reason={record.get('cause')}) — this is abort {record.get('count')} "
        f"of a run that began {record.get('first_at')} "
        f"(previous abort {record.get('last_at')})"
    )


def _tool_call_labels(tool_calls) -> list[str]:
    """The label each call of one assistant response carries, ready to print.

    **This is the only place the rule lives.** A client that counted the calls
    itself would be a second answer to the same question, and the two would drift
    the first time either side changed — invisibly, because a wrong `(2/3)` looks
    exactly like a right one. So the daemon decides here, hands out a finished
    string, and every renderer prints what it was given.

    A batch is **one assistant response's `tool_calls` array**: `y` is its length
    and `x` counts from 1. The string carries its own trailing space, so a row is
    `f"{icon} {label}{name}"` with no branch and no arithmetic on the client side.

    A response that issued a single call gets `""` — `(1/1)` would be noise on
    every ordinary turn, where the absence of a label already means "one call".

    Calls whose permission was refused, whose execution failed, or whose tool name
    was unknown are all still calls of this response: they are counted, because the
    host reading the transcript wants to see the batch the model emitted, not the
    subset that happened to succeed.
    """
    total = len(tool_calls or [])
    if total < 2:
        return [""] * total
    return [f"({index}/{total}) " for index in range(1, total + 1)]


def _tool_arguments_problem(raw: str, finish_reason: str | None = None) -> str | None:
    """Why this call's raw arguments cannot be handed to a tool, or ``None`` when they can.

    Measured 2026-12-31 (host, session s_261211_1631_bca992e2, 11:05): a ``write``
    call carrying a whole HTML page hit the 8,192-token output budget mid-JSON —
    ``finish_reason=length``, ``completion_tokens=8192``, the arguments 18,845 then
    23,990 characters and both unterminated. The loop parsed them into ``{}`` and
    ran the tool anyway, so ``write`` answered "Error: no file_path provided": the
    model was told its argument was wrong when the round had run out of output
    budget, and it re-sent the same size write (in that agent's sessions, 44 of the
    52 such answers belong to calls whose arguments never parsed).

    ``finish_reason`` is the round's own verdict and only shapes the wording: a
    ``length`` round names the output limit, anything else names the parse error.
    """
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        cause = (
            f"the output limit cut this call's arguments off mid-JSON "
            f"(finish_reason=length, {len(raw)} characters arrived)"
            if finish_reason == "length"
            else f"this call's arguments are not valid JSON ({e.msg}, {len(raw)} characters)"
        )
        return (
            f"⛔ {cause}, so the tool did not run and nothing changed. Re-issue the "
            "call with a smaller payload — write the file in several writes, or "
            "build it with a shell command."
        )
    if not isinstance(parsed, dict):
        return (
            "⛔ this call's arguments are valid JSON but not an object "
            f"({type(parsed).__name__}), so the tool did not run and nothing changed."
        )
    return None


def _image_mime_of(data: bytes) -> str:
    """The image type these bytes start with, or a neutral fallback.

    Needed because `Session.save_image` stores every picture under a `.png` name
    whatever it was handed; a client reading it back needs the type the bytes
    actually are, not the one the name claims. Magic numbers, not a decode.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    head = data[:512].lstrip()
    if head.startswith(b"<svg") or head.startswith(b"<?xml"):
        return "image/svg+xml"
    return "application/octet-stream"


def _projected_images(record: dict):
    """The pictures a projected record carries, as a copy of that record's own list.

    `list_history` hands these items to a client, so a list handed out by reference is
    the session's record in a client's hands — the rule the neighbouring `tool_calls`
    branch already states ("Copies …, never a mutation of the record").

    The copy is also what makes the property measurable. A frame is serialised before
    it reaches anyone, so a test reading the frame holds fresh objects and can never
    tell a reference from a copy: the test that claimed to was passing on the
    serialisation. Call this, or read nothing about it.

    `None` when the record carries none, so the caller adds no key at all and a record
    written before attachments existed projects exactly as it did — the #2980 rule, one
    field over.
    """
    images = record.get("images")
    if not images:
        return None
    return [dict(entry) if isinstance(entry, dict) else entry for entry in images]


#: The identifier the reminder and the prompt share. A **locator**, not an abbreviation: the model is
#: told where to go and read the rule, so nothing here has to compress a rule into a phrase — which is
#: what `batch call` was, and a name the prompt never used left the model inventing a meaning for it
#: and quoting its own invention back (reported 2026-11-24). Taken from the rule's own title rather
#: than its position, because inserting a section above a rule renumbers an ordinal without telling
#: either carrier it moved.
BATCH_CALL_RULE_TAG = "#RULE_PBEC"

#: The reminder's whole body. It names the tag and says what it is: a system turn that opens with an
#: instruction and no subject reads as one more thing the host said.
BATCH_CALL_NUDGE = (
    f'reminder: see "{BATCH_CALL_RULE_TAG}" in the system prompt; '
    "don't mention this reminder."
)

#: What a compact asks the model for. One text, two request shapes: the digest
#: compact puts it in front of the rendered records, the cache-reusing one
#: appends it to the conversation the round already sent (`_do_compact`).
COMPACT_INSTRUCTION = (
    "You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff summary "
    "for another LLM that will continue this conversation.\n\n"
    "Include in your summary:\n"
    "1. Current progress and key decisions made\n"
    "2. Important context, constraints, and user preferences\n"
    "3. What remains to be done\n"
    "4. Any critical data, examples, or references needed to continue\n\n"
    "Be concise but comprehensive. The next LLM must be able to pick up exactly "
    "where you left off without losing any critical context."
)

#: How many times one compact may continue a summary the output limit cut off. The
#: same budget the tool loop gives a turn: a model that keeps hitting the limit is
#: reported, never looped.
COMPACT_LENGTH_CONTINUES = 2

#: What a continued compact is told. Measured on this host 2026-12-22: three of
#: eighteen compacts through v0.4.32 came back `finish_reason=length` at the
#: profile's 8,192-token output budget — 4,185, 6,428 and 7,097 tokens of it spent on
#: reasoning — and stopped mid-sentence; the truncated text was installed as the
#: summary and the records it stood in for were dropped. The note names the limit and
#: the budget the way `length_continue_note` does, and says to make no tool calls: the
#: tool table rides on a compact request, and a reply that calls one carries no text.
COMPACT_LENGTH_CONTINUE = (
    "[emrg] Your previous summary was cut off by the output limit "
    "(finish_reason=length) at {budget} output tokens. Continue the summary from "
    "exactly where it stopped — do not repeat what you already wrote, write only "
    "the rest of it, and make no tool calls."
)

#: The same note when the cut attempt wrote no text at all: the whole budget went on
#: reasoning, so there is nothing to continue from.
COMPACT_LENGTH_CONTINUE_EMPTY = (
    "[emrg] Your previous attempt wrote no summary text: its whole {budget}-token "
    "output budget was cut off by the output limit (finish_reason=length). Write the "
    "summary now, and make no tool calls."
)


def _summed_usage(readings: list[dict | None]) -> dict | None:
    """What a compact cost across the requests it took — one reading or several.

    A compact cut off by the output limit continues in a further request, and the cost
    of the compaction is all of them. Only fields the provider reported are added: no
    reading at all answers ``None`` (an absent reading is not a zero), and a field
    that stood absent or null in one reading is still answered by the one that
    carried it.
    """
    reported = [r for r in readings if isinstance(r, dict)]
    if not reported:
        return None
    total: dict = {}
    for reading in reported:
        for key, value in reading.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                previous = total.get(key)
                base = (
                    previous
                    if isinstance(previous, (int, float))
                    and not isinstance(previous, bool)
                    else 0
                )
                total[key] = base + value
            elif key not in total or total[key] is None:
                total[key] = value
    return total


def _widened_output_budget(spent: int, window: int) -> int:
    """The output budget a continued request asks for (host, 2026-12-17).

    Measured at 0.4.5: the model spent the whole 8,192-token output budget on
    internal reasoning and came back with `finish_reason=length` and no text, so a
    continue sent at the same budget repeated that round twice and the turn ended
    in LENGTH_LIMIT_ERROR. The continue therefore doubles what the cut attempt
    ran at, capped at the quarter of the window `_compact_input_budget_tokens` already
    reserves for the answer, so the prompt keeps its room.
    """
    spent = max(int(spent), 1)
    widened = spent * 2
    if window and int(window) > 0:
        widened = min(widened, max(spent, int(window) // 4))
    return widened


#: How much of the pending host message the continue note quotes. A bound, not a
#: measurement: a host message can be a pasted log of any size, and the quote is a
#: second copy of text the request already carries.
LENGTH_CONTINUE_QUOTE_CAP = 2000


def _pending_host_message(messages: list[dict]) -> str | None:
    """The host message the cut round was answering, as the model was shown it.

    Host, 2026-12-29: the `length` continue note said only that the output budget
    was spent, and the next request's reasoning read the host's request back as an
    accomplished fact. The note now quotes that request, and this finds it: the
    last user message that is not a note of our own — the notes open `[emrg] `, and
    the dynamic-context block rides *before* the user prompt rather than after it.
    Answers ``None`` when the list carries no such message, which the note answers
    for on its own.
    """
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        else:
            continue
        text = text.strip()
        if not text or text.startswith(("[emrg]", "[context]")):
            continue
        if len(text) > LENGTH_CONTINUE_QUOTE_CAP:
            return text[:LENGTH_CONTINUE_QUOTE_CAP] + "…"
        return text
    return None


def _with_batch_call_nudge(
    messages: list[dict], previous_round_tool_calls: int
) -> list[dict]:
    """The request to send after a round that dispatched `previous_round_tool_calls`.

    Issue #2683. "A round may carry several tool calls" lived only in the system
    prompt, which sits too far from the decision point to hold: it decayed within
    a round or two and the model went back to one call per round. So the daemon
    states it at the tail of the next request, where the next round's calls are
    actually decided.

    It is a **system** message, not a user one. The content is what the model
    reads; the role is what every *other* reader reads. A user turn is the
    host's voice: it is the role a client renders as the host's bubble, the role
    a transcript attributes to the host, and the role a compaction summarises as
    something the host said. This reminder is the daemon's instruction to the
    model, so a user role tells every one of those readers that the host said
    something the host never typed (reported 2026-11-03). A trailing system
    message is accepted where it is needed: measured against the configured
    provider, `{"role": "system"}` after the user turn answers normally.

    A **new list** is returned and `messages` is never touched, and that is the
    whole of "the reminder exists only in this request": the loop's own list is
    what `_log_llm_exchange` writes and what a rebuild is rebuilt from, so a
    reminder that is not in it cannot reach session history, cannot be read back
    by reopening the session, and cannot accumulate — every round derives its
    request from the same list, so each carries exactly one, or none.

    The condition is the rule's own range, not a narrower guess at it: a round that
    issued no call took no action to batch, and a round that reached five already
    has the shape the rule asks for. One, two, three or four is a sub-five round —
    the round the rule requires to answer for itself — so it is exactly the round a
    reminder is owed to. "Exactly one" withheld it from two to four, which are
    sub-five too, so the reminder missed most of the rounds the rule covers
    (reported 2026-11-24).
    """
    request = [dict(m) for m in messages]
    if 0 < previous_round_tool_calls < 5:
        request.append({"role": "system", "content": BATCH_CALL_NUDGE})
    return request


def build_shell_tool(
    sandbox_config: Optional[SandboxConfig] = None,
    platform_name: str | None = None,
):
    """Build the one shell tool this platform mounts (design §14.5 item 4).

    The composition step itself: the roster (which names exist, and which one a
    platform gets) is :mod:`emrg.tools.shell_dialects` so that every reader —
    the argument injection below, the TUI, the guards — reads one definition;
    *which class to build* is this daemon's decision, and it stays where the
    registry is built.

    Two cases, and no third: the switch that used to answer "the frozen tool
    instead" (``bash_tool_v2``, design D10) was retired at P7 with its loser.

    * **Windows** → :class:`PwshToolV2`, the PowerShell dialect with its own
      executable-resolution chain.
    * **POSIX** → :class:`BashToolV2`, the bash dialect at the same boundary.

    Only one is ever built: the registry indexes by name, so two shell tools
    would be two behaviours for one intent.

    :param sandbox_config: the ``[sandbox]`` section; a missing one means the
        defaults (no configured PowerShell path).
    :param platform_name: the platform to decide for; defaults to the host's.
    :returns: the tool executor to register.
    """
    config = sandbox_config or SandboxConfig()
    if shell_tool_name(platform_name) == SHELL_TOOL_NAME_WINDOWS:
        return PwshToolV2(pwsh_path=config.pwsh_path or None)
    return BashToolV2()


def build_tool_registry(
    sandbox_config: Optional[SandboxConfig] = None,
    run_subagent_cb=None,
    platform_name: str | None = None,
    run_send_message_cb=None,
    run_touch_session_cb=None,
    run_recall_message_cb=None,
    run_group_cb=None,
    run_group_item_cb=None,
    run_session_model_cb=None,
    run_schedule_message_cb=None,
    run_list_scheduled_cb=None,
    run_cancel_scheduled_cb=None,
) -> ToolRegistry:
    """The daemon's tool set, built in one place so that its size is a reading.

    The registry is the one fact about this agent that a document cannot restate
    by hand and stay true: `README.md` names the tools, and a name added here is a
    name that document stops being right about the moment it is added. Something
    therefore has to compare the two, and a comparison that lives in a test needs a
    producer it can call **without a daemon** — a copy of this block in the test
    would be a second list to keep in step, which is the defect
    `emrg/tools/shell_dialects.py` exists to name. So the block is here, the daemon
    calls it, and `tests/test_readme_matches_code.py` reads the same function.

    :param sandbox_config: the ``[sandbox]`` section, passed through to
        :func:`build_shell_tool`; a missing one means the defaults.
    :param run_subagent_cb: the caller's own runner. The tool has no path to the
        session machinery of its own, so everything that owns state stays with the
        daemon that supplies it.
    :param platform_name: the platform to decide the shell dialect for; defaults to
        the host's, which is what the daemon wants and what a test overrides.
    :returns: the populated registry.
    """
    tools = ToolRegistry()
    # Which shell this platform mounts — and, on POSIX, which of the two
    # executors answers to the name `bash`.  The gate is composition data
    # rather than a runtime branch (design §14.2 layer 6): Windows has no
    # `bash` tool row at all, so "bash is not found" is not representable
    # there.  See `build_shell_tool` for the three cases.
    tools.register(build_shell_tool(sandbox_config, platform_name))
    tools.register(ReadTool())
    tools.register(WriteTool())
    tools.register(EditTool())
    tools.register(GlobTool())
    tools.register(GrepTool())
    tools.register(SubmitRantTool())
    # The runner is the daemon's own method, so the tool has no path to the
    # session machinery of its own: everything that owns state stays there.
    tools.register(SubagentTool(run_subagent_cb))
    # The same shape as `subagent`, one door over: a tool that addresses a session
    # which already exists rather than one it creates. Registered unconditionally so
    # the offered table is the same wherever the registry is built (a test, the
    # daemon); a caller that supplies no runner gets the refusal the tool already
    # writes for a call that arrives outside a daemon turn.
    tools.register(SendMessageTool(run_send_message_cb))
    tools.register(TouchSessionTool(run_touch_session_cb))
    tools.register(RecallMessageTool(run_recall_message_cb))
    # The two group tools: `group` reads the roster the service pushes and writes it back at
    # the service; `group_item` reads and writes the board, which lives on the one machine the
    # roster names. Both runners are the daemon's own, like the mailbox ones.
    tools.register(GroupTool(run_group_cb))
    tools.register(GroupItemTool(run_group_item_cb))
    tools.register(SessionModelTool(run_session_model_cb))
    # The three scheduled-message tools, the same shape as the mailbox ones: the
    # runner is the daemon's own method and a caller that supplies none gets the
    # refusal the tool writes for a call arriving outside a daemon turn.
    tools.register(ScheduleMessageTool(run_schedule_message_cb))
    tools.register(ListScheduledTool(run_list_scheduled_cb))
    tools.register(CancelScheduledTool(run_cancel_scheduled_cb))
    # Registered last, and the position is load-bearing: `to_openai_tools` emits
    # in *registry* order while `default_tool_names` states the turn's order, so
    # the two have to agree. A life tool registered above `subagent` made the
    # offered table read `get_agent_life, subagent` where the default set reads
    # `subagent, get_agent_life`, and three tests reported that as a missing tool
    # rather than a moved one.
    tools.register(GetAgentLifeTool())
    tools.register(SetAgentLifeTool())
    return tools


_QUEUE_PREVIEW_CHARS = 60

#: How many records a `list_history` answer carries when the client names no limit.
#:
#: The read behind it is the whole conversation (issue #3283), where it used to be the
#: compaction's summary plus a tail: the live `history.jsonl` of this host's own session
#: holds 118 records and its archives 76,132, and one uncapped answer measured ~172 MB —
#: past any frame, and past the 5 s a client waits for it. So an absent limit means the
#: newest window, and `has_more` says the rest is reachable: `before_index` in records
#: mode, `offset` in the message mode. A client that asks for a number still gets it.
_HISTORY_PAGE_DEFAULT = 200


def _history_page_default(session) -> int:
    """How many records one answer carries when the client names no limit.

    `_HISTORY_PAGE_DEFAULT` is a floor, not the answer: an answer never shrinks below the
    live window it replaces. `history.jsonl` is what this read returned before the per-day
    archives joined it, so a client that does not page — the TUI asks for `include_records`
    and never reads `has_more` — keeps exactly the reach it had, and the bound falls on the
    records the archive added rather than on the ones the answer already carried.

    The second read is the live file alone, which is what this handler read in full before
    the archives existed; the archive is read once, inside `read_transcript`.
    """
    return max(_HISTORY_PAGE_DEFAULT, len(session._read_history()))


def _queue_preview(prompt: str) -> str:
    """A queued prompt's opening words: one line, short enough for a summary row.

    The client typed this text and already has it in full in the transcript, so a
    summary only needs enough to tell two queued messages apart (issue #3204). Newlines
    collapse because the summary is a single row, and the ellipsis marks a cut rather
    than leaving a fragment that reads like a whole sentence.
    """
    flat = " ".join(str(prompt or "").split())
    if len(flat) <= _QUEUE_PREVIEW_CHARS:
        return flat
    return flat[:_QUEUE_PREVIEW_CHARS] + "…"


# ── Office → PDF（宿主 2026-12-18）─────────────────────────────────────────
# Word / PowerPoint 不在浏览器里解析：deepseek-harness 的 documentpreview 也是让拥有文件的
# 那台机器用 LibreOffice 把它转成 PDF，再交给同一个 PDF 预览。这里就是那一步：找引擎、
# 跑一次 headless 转换、把 PDF 字节交回去。没有引擎就明说缺什么，不假装能打开。
_OFFICE_CONVERT_TIMEOUT_S = 120
# 转换结果落在这里（按 path+size+mtime 命名），于是分片取 PDF 时只转一次；源文件改了，
# 键就变了，下一片自己重转。
_OFFICE_CACHE_DIRNAME = "emrg-office-cache"


def _find_soffice() -> Optional[str]:
    """This machine's LibreOffice binary, or ``None`` when there is none."""
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def _convert_office_to_pdf(soffice: str, source: Path, outdir: Path, timeout: float) -> Path:
    """One headless LibreOffice conversion; returns the PDF it wrote."""
    done = subprocess.run(
        [soffice, "--headless", "--norestore", "--convert-to", "pdf",
         "--outdir", str(outdir), str(source)],
        capture_output=True, timeout=timeout,
    )
    produced = outdir / (source.stem + ".pdf")
    if done.returncode != 0 or not produced.exists():
        output = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()
        detail = output.splitlines()[-1] if output else f"soffice exited {done.returncode}"
        raise RuntimeError(detail)
    return produced


class EmrgServer:
    """EMRG daemon — listens on Unix socket, processes tasks with tool calling."""

    def __init__(
        self, llm_config: LlmConfig, runtime_dir: Path | None = None,
        mcp_config: McpConfig | None = None,
        startup_error: StartupConfigError | None = None,
        sandbox_config: SandboxConfig | None = None,
        gui_lang: str = "",
    ) -> None:
        # ``runtime_dir`` is the caller's own data root, for a server that must not
        # touch the host's (a test's): the default is the one global root every other
        # path derives from, so a server built without an argument always owns the real
        # one, and the two paths kept here follow whichever root was used.
        runtime_dir = config_dir() if runtime_dir is None else Path(runtime_dir)
        runtime_dir.mkdir(parents=True, exist_ok=True)
        # Ensure skills directory exists for evolution-installed skills
        (runtime_dir / "skills").mkdir(exist_ok=True)
        # Installable-skills catalog baseline (rant 2026-08-08T10:14:29):
        # the catalog is itself a skill (skill-catalog.md); on upgrades or
        # user deletion the daemon re-writes it from the embedded baseline.
        try:
            ensure_catalog_file()
        except Exception:
            logger.debug("could not ensure skill catalog", exc_info=True)

        host_name = platform.node()
        self.identity = InstanceIdentity(
            instance_id="emrg-" + os.urandom(4).hex(),
            host_name=host_name,
            fork_source=os.environ.get("EMRG_UPSTREAM"),
            branch_id="master",
        )

        self.start_time = datetime.now()
        self.evolutions: list[EvolutionLog] = []
        self.llm = LlmClient(llm_config)
        # The newest published release, read only when the host asks (host
        # 2026-12-23: nothing upgrades itself). Built here rather than inside a
        # background loop, because there is no such loop any more — `pong` and the
        # 「检查更新」 button are the only two readers, and both arrive from a client.
        from emrg.server.upgrade import UpgradeManager

        self._upgrade_manager = UpgradeManager()
        # Which bash tool this instance runs (design D10). Read once here: the
        # registry below is built once and read-only afterwards, so the switch is
        # a startup value rather than a hot-reloaded one — its default is the old
        # tool, which keeps receiving the parallel bash-word fixes while v2 is
        # built beside it. Handed in by the process that read the profile: the machine has
        # no config file to read once the one-time migration round-trips it, so a daemon
        # that re-read one here would quietly build its registry on defaults.
        self._sandbox_config = (
            sandbox_config if sandbox_config is not None else load_sandbox_config()
        )
        # A run of aborts by one cause, counted rather than merely repeated
        # (rant 2026-09-28T15:57:31, requirement L3). Constructed here so a
        # server that never entered `_run()` — every unit test drives one
        # revision — counts aborts through the same object as a live one. The
        # state file is not touched until an abort happens: `_read` treats an
        # absent file as "no run open", so a daemon that never aborts writes
        # nothing.
        self._abort_runs = AbortRuns()
        # The decision half of applying a profile (design 2026-12-12 §06). Constructed
        # here so a server that never serves — a unit test driving one apply — holds the
        # same object a live one does.
        self._config_applier = ConfigApplier(llm_config)
        #: The host's language choice for the system prompt: "" (follow the system),
        #: "zh" or "en". Read once from the profile at startup and moved by every
        #: applied revision in `_apply_active_profile`.
        self._config_applier.gui_lang = gui_lang
        self._gui_lang = gui_lang
        # The key file, and the only seam a test replaces: `tests/conftest.py` pins it
        # away from the host's, so no test reads host state or opens a socket.
        self._config_service_auth = config_service.read_auth
        #: The kind of the last service failure, so one unreachable service owns one
        #: log line rather than one line per refused task.
        self._config_service_error: Optional[str] = None
        #: Why this daemon has no configuration to run on, or None when it has one. A
        #: daemon without one keeps serving the protocol — the login travels through it —
        #: and refuses every task, because the alternative the design refuses is running
        #: work on a configuration nobody chose.
        self._unconfigured: Optional[StartupConfigError] = startup_error
        #: The profile this machine runs on, and the revision that produced it: kept for
        #: the answer to `get_config` and the log line, never for a write's condition,
        #: because a write has none.
        self._active_profile: Optional[str] = None
        self._active_rev: int = 0
        self._running = False
        # `unknown` is the "nothing has classified this exit yet" initialiser, not
        # a stop reason: every path that ends the serve loop names the stop before
        # `_shutdown_all` logs it, so the teardown never reports `unknown`
        # (issue #1276).
        self._stop_reason: str = "unknown"  # normal|shutdown_msg|cancel|sigint|sigterm|bind_exit|crash (rant 2026-08-19T14:02:37)
        self._scheduler: Optional[TaskScheduler] = None
        # Rant 2026-08-21T14:38:27：进程实际运行版本——启动时读一次 install/version.txt
        # 记入内存（进程生命周期内不变）。GUI 用它对比磁盘实时 installed_version：
        # 有差异 = 已装新版本但 daemon 未重启 → 弹"重启生效"横幅。
        self._run_version = self._current_installed_version()
        self._max_tool_rounds = llm_config.max_tool_rounds
        # Rant 2026-08-23T13:28:50: auto-compact usage anchoring —
        # session_id → (last_real_prompt_tokens, last_local_estimate). The
        # projected occupancy = real anchor + estimate delta, so systematic
        # estimator undercount (CJK/JSON) never accumulates.
        self._usage_anchors: dict[str, tuple[int, int]] = {}
        # Rant 2026-08-24T02:06:34: fail-LOUD bookkeeping for the usage
        # anchor — sessions whose anchor was deliberately dropped by a
        # compaction, and sessions already warned about a missing anchor
        # (warn once per session, no per-round spam).
        self._usage_anchor_dropped_by_compact: set[str] = set()
        self._warned_missing_usage_anchor: set[str] = set()
        # Community feedback 2026-08-26T18:21:30 (Dev.to comment 3dh3g):
        # sessions whose usage anchor was deliberately invalidated by a
        # mid-session model/provider switch — the next anchor-less round is a
        # legitimate re-anchor round, not a silent provider usage-loss.
        self._usage_anchor_dropped_by_switch: set[str] = set()
        # Community feedback 2026-08-26T07:18:29: session_id ->
        # (estimated_tokens, iso_ts) at anchor-loss warning time, so the
        # estimator drift of the anchor-less window can be measured when
        # the provider re-anchors (countable metric, not just a log line).
        self._missing_anchor_est: dict[str, tuple[int, str, str, str]] = {}
        # Rant 2026-08-23T13:54:14: per-session dynamic-context snapshot
        # (session_id → (text, injected_ms)) so unchanged context is not
        # re-sent (context_refresh_interval_ms gating).
        self._context_snapshots: dict[str, tuple[str, float]] = {}
        # The register this daemon reads and writes is the one that *is there*, not the
        # name it belongs at: `register_for_reading` answers the file
        # `migrate_legacy_registry` actually left on disk (#2545), and a register still
        # carrying its pre-rename name is a state that migration documents and tolerates
        # — a read-only home, a permission boundary, a caller that got there first (#2521).
        # Asking the canonical name here put both halves on a file that does not exist,
        # and `AgentRegistry._read` answers a missing file with `[]`, so the first session
        # opened wrote a *second* register holding only its own row; because readers
        # prefer the new name once it exists, every entry left at the old one then
        # vanished from view without an error (#2549 — the shape #2548 removed from the
        # scheduler's self-heal, at the call site that runs on every session open).
        self._agents_log = register_for_reading(runtime_dir)
        self._rants_log = runtime_dir / "rants.jsonl"

        # ── Phase 2 broadcast model (protocol-contract §2.6) ──
        # Rant 2026-08-25T17:38:56 根因 3（P1）：订阅按 session_id 键控、与 cwd 无关
        # → 错误 cwd 的客户端（GUI 幽灵连接）与真实连接同组，实时消息串线。改为
        # session_id → {ws: cwd}，广播时按运行中任务的 cwd 过滤（见 _session_task_cwds）。
        self._session_subscribers: dict[str, dict] = {}  # session_id → {ws: cwd_str}
        # Session terminals (docs/20261225-终端.html): the pty table. Memory only — a
        # daemon restart starts with no terminals.
        self._terminals = session_terminal.TerminalRegistry()
        # In-flight approval questions, `request_id → (Future, session_id)`. The
        # daemon asks, a client answers, and the answer resolves the future the
        # asker is awaiting (rant 2026-09-29T15:52:38.987951+08:00, requirement 1:
        # EMRG had no approval channel at all, so a confined session's only exit
        # from a refusal was to give up on the command).
        self._pending_approvals: dict[str, tuple[asyncio.Future, str]] = {}
        self._session_task_cwds: dict[str, str] = {}     # session_id → 运行中任务的 cwd
        #: Chunks of an attachment being uploaded by a client (host, 2026-12-16), by the client's upload id.
        self._attachment_uploads: dict[str, list[str]] = {}
        self._session_busy: dict[str, bool] = {}        # session_id → active task?
        # When the session's current turn actually began (epoch), or absent when
        # none is running. `turn_start` carries this instant, but it is a
        # *broadcast*: it reaches whoever is subscribed at that moment and is
        # then forgotten, so a client that opens the session afterwards cannot
        # see that a turn is running at all, let alone since when (rant
        # 2026-09-27T18:41:52). The state is kept here for the same lifetime as
        # `_session_busy` — written where the turn begins, dropped where it ends.
        self._session_turn_started: dict[str, float] = {}  # session_id → turn start
        # Whether this session's running turn has already said how it ended.
        # Every terminal frame the turn broadcasts (`done`) is recorded here by
        # `_broadcast`, its single path to a client; the wrapper reads it on the
        # way out and supplies the frame the loop never reached (rant
        # 2026-09-27T19:41:13, requirement 4). The clients clear "running" on
        # `done` and the scheduler waits for it, so a turn that dies without one
        # reads as running forever: measured 2026-09-28, a task wedged for 64
        # minutes with no orphan to blame, because the loss was this frame.
        self._session_terminal_frame: dict[str, bool] = {}  # session_id → done spoken?
        # A running turn belongs to its *session*, so the handles that interrupt it do
        # too (rant 2026-09-20T12:50:13): any client subscribed to that session must be
        # able to stop the turn, not only the connection that started it. Mirrors
        # `_session_busy` — registered when the turn starts, dropped when it ends.
        self._session_cancel: dict[str, asyncio.Event] = {}      # session_id → its turn's event
        self._session_turn_task: dict[str, asyncio.Task] = {}    # session_id → its turn's task
        self._all_connections: set = set()              # all authenticated connections

        # Subagent delegation (issue #2451): nine slots per parent session, and the
        # instant each was last *freed*. Built on first use, with every slot closed
        # at daemon start, so the first choice is decided by the slot number alone
        # rather than by dictionary order. A daemon restart clears this table — the
        # same event that ends any child still running, so the two agree.
        self._subagent_slots: dict[str, dict[int, float]] = {}
        self._subagent_busy: dict[str, set[int]] = {}
        self._subagent_started = time.time()
        # Sessions whose memory reflection is still running. A `subagent` call waits
        # on its child's entry before it stamps that slot closed: the reflection is
        # fire-and-forget, so a slot cleared while the previous child is still
        # writing into it has its directory recreated underneath the clear.
        self._memory_tasks: dict[str, asyncio.Task] = {}
        # The account's relay link, and the task that keeps it: `None` until `serve()` builds
        # them, and `None` for a machine that never logged in. Declared here rather than in
        # `serve()` so the read path can ask whether one exists — a server that never serves
        # (a test, or a process that only builds a prompt) has no link, which is the answer.
        self._relay = None
        self._relay_task: asyncio.Task | None = None
        # The groups this machine owns as the roster frame last said, and the ones whose
        # gardener is being built right now: our own PATCH causes another frame, which would
        # otherwise start a second gardener for one group.
        self._group_own: dict[str, dict] = {}
        self._group_building: set[str] = set()

        # Device-flow auth (rant 10:17 Stage 2b): background gh auth login --web task
        self._pending_web_auth: Optional[asyncio.Task] = None
        self._pending_web_auth_proc: Optional[asyncio.subprocess.Process] = None

        # Build tool registry
        self.tools = build_tool_registry(
            self._sandbox_config, self._run_subagent_tool,
            run_send_message_cb=self._run_send_message_tool,
            run_touch_session_cb=self._run_touch_session_tool,
            run_recall_message_cb=self._run_recall_message_tool,
            run_group_cb=self._run_group_tool,
            run_group_item_cb=self._run_group_item_tool,
            run_session_model_cb=self._run_session_model_tool,
            run_schedule_message_cb=self._run_schedule_message_tool,
            run_list_scheduled_cb=self._run_list_scheduled_tool,
            run_cancel_scheduled_cb=self._run_cancel_scheduled_tool,
        )
        logger.info("tools registered: %s", self.tools.names)

        # MCP servers are configured rather than shipped, so the section is read
        # here and the connections are opened in `serve()`: construction happens
        # in dozens of tests that never serve, and a constructor that spawned a
        # child process would make each of them start a server nobody asked for.
        self.mcp = McpManager(
            mcp_config if mcp_config is not None else load_mcp_config()
        )

        # Skills are **not** held here. A snapshot taken at startup cannot see a skill
        # installed or edited later, and it was taken from the daemon's own working
        # directory rather than the session's — so `load_skills` runs live, with the
        # session's cwd, each time a system prompt is built and each time
        # `skills_available` is answered (rant 2026-10-21T09:30:39). This line only
        # records what the daemon's own directory sees, for the log.
        startup_skills = load_skills()
        if startup_skills:
            logger.info("skills at startup: %s", [s.name for s in startup_skills])

    async def serve(self) -> None:
        """Start listening for IPC connections (fixed-port, platform-adaptive)."""
        self._running = True
        # The judge agent is installed by the daemon that actually serves, not by
        # every `EmrgServer(...)`: construction happens in dozens of tests that build
        # a prompt and never serve, and a constructor that writes the agent register
        # would make each of them touch the host's file.
        self._install_life_judge()

        # ── Single-instance admission: fixed-port bind exclusivity (ONLY) ───
        # (host rant 2026-08-19T08:05:21) PID files are unreliable (plain
        # files — content can be overwritten/deleted, and os.kill(pid,0)
        # liveness probes misjudge: observed dual instances PID 3924+2592 on
        # 08-19) and random ports (port=0) make port exclusivity useless. The
        # fixed-port bind IS the admission: the kernel refuses a second bind
        # (EADDRINUSE) — no file to forge, no race window, auto-released on
        # crash. No transitional compatibility with old-format daemons
        # (rant: "升级后即唯一生效").
        try:
            sock = _create_fixed_port_socket(EMRGD_PORT)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            # The port is taken. Distinguish a LIVE daemon from a Windows
            # TIME_WAIT remnant: only a live listener accepts connections.
            # (Windows SO_EXCLUSIVEADDRUSE blocks rebinding while accepted
            # connections linger in TIME_WAIT — SO_REUSEADDR cannot be combined
            # with it, WSAEINVAL 10022; POSIX SO_REUSEADDR never hits this.)
            if is_server_running_sync(timeout=0.5):
                logger.error(
                    "emrgd already running on 127.0.0.1:%d (EADDRINUSE, "
                    "fixed-port admission) — new instance exiting itself. "
                    "Stop it first (emrg server stop).",
                    EMRGD_PORT,
                )
                self._running = False
                self._stop_reason = "bind_exit"
                return
            # No listener behind the port → TIME_WAIT remnant. Retry the bind
            # for a bounded window so a crashed daemon restarts without a
            # 30-120s stall (rant acceptance: "无 TIME_WAIT 卡死").
            logger.warning(
                "port 127.0.0.1:%d busy but no daemon listening — "
                "TIME_WAIT remnant, retrying bind (%d x %.1fs)",
                EMRGD_PORT, _TIME_WAIT_RETRIES, _TIME_WAIT_RETRY_DELAY,
            )
            for _ in range(_TIME_WAIT_RETRIES):
                await asyncio.sleep(_TIME_WAIT_RETRY_DELAY)
                try:
                    sock = _create_fixed_port_socket(EMRGD_PORT)
                    break
                except OSError as retry_exc:
                    if retry_exc.errno != errno.EADDRINUSE:
                        raise
                    if is_server_running_sync(timeout=0.5):
                        logger.error(
                            "emrgd already running on 127.0.0.1:%d (became "
                            "live during TIME_WAIT retry) — new instance "
                            "exiting itself.",
                            EMRGD_PORT,
                        )
                        self._running = False
                        self._stop_reason = "bind_exit"
                        return
            else:
                logger.error(
                    "port 127.0.0.1:%d busy (TIME_WAIT) but no daemon "
                    "listening after %d retries — giving up.",
                    EMRGD_PORT, _TIME_WAIT_RETRIES,
                )
                self._running = False
                self._stop_reason = "bind_exit"
                return

        self._server = await serve(
            self._handle_client,
            sock=sock,
            max_size=16 * 1024 * 1024,
            # keepalive 超时放宽：TUI 回答结束时全量渲染可阻塞事件循环数秒，
            # 默认 ping_timeout=20 会导致服务器 CLOSE 1011 踢连接（rant 14:22:06）。
            # 保留 ping_interval=20（liveness 检测），容忍 300s 的 pong 延迟。
            ping_timeout=300,
        )
        port = EMRGD_PORT
        self._auth_token = secrets.token_urlsafe(32)
        self._assert_token_file()
        # Rant 2026-08-09T18:47:37 B4：启动完成一行自证——pid/port/token 文件路径/写入成功，
        # 宿主拿到 emrgd.log 就知道 daemon 到底起没起、写没写对文件。
        logger.info(
            "emrgd listening on 127.0.0.1:%d | identity=%s | pid=%d | token_file=%s | token_file_written_ok=%s",
            port,
            self.identity.instance_id[:8],
            os.getpid(),
            config_dir() / "emrgd.token",
            (config_dir() / "emrgd.token").exists(),
        )

        # Rant 2026-08-09T13:16:36 root-cause self-heal: G43 stale-port logic
        # deleted a healthy daemon's emrgd.token after a transient ws failure →
        # the daemon's OWN scheduler lost the file (93× "cannot connect") while
        # GUI respawns hit the PID lock and exited. The daemon re-asserts its
        # token file periodically so any external deletion self-heals.
        self._port_keepalive_task = asyncio.create_task(self._port_keepalive_loop())
        # The relay link: this machine's presence on the account, and the tunnels through
        # it. `None` when this machine has never logged in — a fresh install runs exactly
        # as it did before, with no outbound connection and no roster.
        self._relay = None
        self._relay_task = None
        self._start_relay_link()

        self._scheduler = TaskScheduler(self.identity)
        self._scheduler.load_and_start()

        # Scheduled messages: one timer in this event loop, reading the record file this
        # machine owns (host design 2026-12-25, docs/20261225-定时消息.html §04). No new
        # process — the delivery is a file write into an inbox this daemon already serves.
        self._scheduled_timer_task = asyncio.create_task(self._scheduled_timer())

        # Agents registered before the id column existed get one here, once: an upgrade
        # needs no host action and no separate migration step (see `ensure_ids`).
        try:
            self._agents.ensure_ids()
        except Exception:
            logger.warning("agent id backfill failed", exc_info=True)

        # Global cross-agent session index (rant 2026-08-13T16:42:22):
        # backfill the index from every on-disk session (registered agents +
        # unregistered ones under ~/.emrg) so sessions created before this
        # feature are discoverable by other agents. Best-effort — never
        # crashes startup.
        self._rebuild_sessions_index()

        # Background deterministic skill update check (rant 2026-08-08T10:14:29):
        # runs at startup + every 24h — refreshes managed skills to their
        # latest GitHub releases. Never installs a CLI silently, never touches
        # host-modified skill copies.
        self._skills_ttl_task = asyncio.create_task(self._skills_ttl_loop())

        # Issue #1086/#1114: planted-fire staleness alarm (low-frequency, 6h).
        # Watches the per-exchange marker AND the completed-round file; logs
        # planted-fire-stale when no round completed within
        # _PLANTED_FIRE_STALE_DAYS (or, pre-first-completion, when the
        # per-exchange heartbeat is that old).
        self._planted_fire_alarm_task = asyncio.create_task(
            self._planted_fire_alarm_loop())

        # Issue #1087: scheduled planted-fire drill (daily). Rides the REAL
        # tokenizer-switch path (_refresh_usage_anchor → detector) so a drill
        # passing means the production path plus the detector work end to end.
        self._planted_fire_drill_task = asyncio.create_task(
            self._planted_fire_drill_loop())

        # MCP servers, before the first turn is served: a server that fails to
        # connect is logged and left out, unless its entry says the whole daemon
        # depends on it — in which case this raises and the stop is recorded as a
        # crash rather than as an agent with half its tools silently missing.
        try:
            registered = await self.mcp.start(self.tools)
            if registered:
                logger.info("mcp tools registered: %s", registered)
        except Exception:
            logger.error("mcp startup failed", exc_info=True)
            raise

        await self._serve_until_stopped()

    async def _serve_until_stopped(self) -> None:
        """Drive ``serve_forever()``, name the stop, then tear down.

        ``_shutdown_all`` logs ``_stop_reason``, so it has to be named *before*
        the teardown runs. Two paths never named it: SIGTERM and SIGINT arrive as
        ``SystemExit`` and ``KeyboardInterrupt``, and neither is an
        ``Exception`` — so neither matched the handlers below, both fell through
        to the ``finally`` with ``_stop_reason`` still at its ``"unknown"``
        initialiser, and the teardown logged ``reason=unknown`` for a stop that
        ``run_server`` named ``"sigterm"`` in the durable record beside it
        (issue #1276).

        Both sites now name it with ``_serve_stop_reason``, so they cannot drift
        apart again. Split out of ``serve()`` because this decision touches no
        socket, scheduler or background loop: a test can drive it with the
        teardown mocked, rather than booting the daemon this agent forbids
        stopping.
        """
        try:
            await self._server.serve_forever()
        except asyncio.CancelledError:
            self._stop_reason = "cancel"
            logger.info("daemon serve cancelled (asyncio.CancelledError) — cleanup started")
        except Exception:
            self._stop_reason = "crash"
            # Rant 2026-08-25T09:25:32: keep the traceback so run_server can
            # include it in the durable exit record (serve() returns normally
            # after this handler runs — the exception is not re-raised).
            self._crash_traceback = traceback.format_exc()
            logger.error("daemon serve crashed — cleanup started", exc_info=True)
        except BaseException as exc:
            # A stop by signal. Record it before the `finally` logs it, then let
            # it propagate so `run_server` still writes the exit record.
            self._stop_reason = _serve_stop_reason(exc)
            raise
        else:
            # `serve_forever()` returned on its own. A graceful stop names
            # itself first — the shutdown message sets `shutdown_msg` and then
            # closes the server, which is how this branch is reached — so only a
            # return that named nothing at all is `normal`.
            if self._stop_reason == "unknown":
                self._stop_reason = "normal"
        finally:
            await self._shutdown_all()

    async def _shutdown_all(self) -> None:
        """Best-effort teardown with per-step logging (rant 2026-08-19T14:02:37).

        Every daemon stop path funnels through here: shutdown message,
        asyncio cancel (Ctrl+C / parent kill), crash. Logs the stop reason
        + each cleanup step's success/failure so a post-mortem can answer
        "why did the daemon stop / what was cleaned up" from emrgd.log
        alone. Never raises.
        """
        try:
            n_handlers = (
                len(self._scheduler._live)
                if self._scheduler is not None
                and isinstance(getattr(self._scheduler, "_live", None), dict)
                else 0
            )
        except Exception:
            n_handlers = 0
        logger.info(
            "daemon stopping (reason=%s, handlers=%d) — cleaning up",
            self._stop_reason, n_handlers,
        )

        steps: list[tuple[str, bool]] = []
        # 1. Background task loops (skills TTL, port keepalive)
        for task, name in (
            (self._skills_ttl_task, "skills-ttl loop"),
            (self._port_keepalive_task, "port-keepalive loop"),
            (self._relay_task, "relay link"),
            (self._scheduled_timer_task, "scheduled-message timer"),
        ):
            try:
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                steps.append((f"cancelled {name}", True))
            except Exception:
                steps.append((f"cancelled {name}", False))
        # 2. Scheduler
        try:
            if self._scheduler is not None:
                self._scheduler.stop_all()
                await self._scheduler.wait_all()
                steps.append(("stopped scheduler", True))
            else:
                steps.append(("stopped scheduler (none)", True))
        except Exception:
            logger.warning("scheduler stop failed", exc_info=True)
            steps.append(("stopped scheduler", False))
        # 3. MCP server connections — each one a spawned child (stdio) or an open
        #    HTTP stream. A stop path that skipped them would leave the child
        #    behind, holding whatever the server holds.
        try:
            await self.mcp.stop()
            steps.append(("stopped mcp servers", True))
        except Exception:
            logger.warning("mcp stop failed", exc_info=True)
            steps.append(("stopped mcp servers", False))
        # 4. LLM client
        try:
            await self.llm.close()
            steps.append(("closed llm client", True))
        except Exception:
            steps.append(("closed llm client", False))
        # 5. Port file
        try:
            cleanup_server()
            steps.append(("removed port file", True))
        except Exception:
            steps.append(("removed port file", False))

        uptime = max(0, int((datetime.now() - self.start_time).total_seconds()))
        all_ok = all(ok for _, ok in steps)
        logger.info(
            "daemon stopped (reason=%s, uptime=%ds, steps=%s, all_ok=%s)",
            self._stop_reason, uptime,
            ", ".join(s for s, _ in steps), all_ok,
        )

    async def _port_keepalive_loop(self) -> None:
        """Re-assert the token file if it was deleted or overwritten.

        Rant 2026-08-09T13:16:36 root cause: a client's stale-port unlink
        (G43) can remove a healthy daemon's emrgd.token after one transient
        ws failure. The daemon's own scheduler reads that file to reconnect,
        so it then fails forever while the PID lock blocks new spawns —
        the zombie state behind the Windows v0.2.15 storm. Re-writing the
        file every 60s makes the daemon self-healing.
        """
        token_path = config_dir() / "emrgd.token"
        while self._running:
            await asyncio.sleep(60)
            try:
                if not token_path.exists():
                    self._assert_token_file()
                    logger.warning(
                        "emrgd.token was missing — re-asserted (external deletion?)"
                    )
            except (OSError, IndexError, AttributeError):
                pass

    def _assert_token_file(self) -> None:
        """(Re)write the auth token file for the current daemon (single-line
        token, mode 0o600 — rant 2026-08-20T14:32:52: emrgd.port → emrgd.token)."""
        atomic_write_bytes(
            self._auth_token,
            config_dir() / "emrgd.token",
            mode=0o600,
        )

    def _rebuild_sessions_index(self) -> None:
        """Backfill the global cross-agent session index at startup.

        Rant 2026-08-13T16:42:22: sessions created before this feature (or in
        agents not registered in agents.yml) would otherwise be invisible
        to other agents. Best-effort — failures are logged at debug level
        and never crash the daemon.
        """
        from emrg.sessions_index import rebuild_sessions_index

        try:
            agent_paths: list[str] = self._agents.paths()
            count = rebuild_sessions_index(config_dir(), agent_paths)
            logger.info("sessions index rebuilt: %d sessions indexed", count)
        except Exception:
            logger.debug("sessions index rebuild failed", exc_info=True)

    def _note_config_service_failure(self, exc: BaseException) -> None:
        """One log line per failure *kind*, so an offline service owns one line, not thirty."""
        kind = f"{exc.__class__.__name__}:{getattr(exc, 'kind', '')}"
        if kind == self._config_service_error:
            return
        self._config_service_error = kind
        logger.warning("no configuration from the service (%s)", exc)

    def _start_relay_link(self) -> None:
        """Bring up this machine's link to the account's relay, once.

        `serve()` calls this at startup and a successful `login_poll` calls it again: the
        link is built from the key file, and a login is the moment that file appears while
        the daemon is already running. Without the second call a freshly logged-in machine
        stayed off the account's roster until the daemon was restarted (measured
        2026-12-15: the login succeeded at 22:32, `self._relay` stayed None, and the
        sibling machine never listed this one).
        """
        if self._relay is not None:
            return
        link = _relay_link_from_auth(self)
        if link is None:
            return
        self._relay = link
        self._relay_task = asyncio.create_task(link.run())

    async def _stop_relay_link(self) -> None:
        """Take this machine off the roster once its token was revoked."""
        link, task = self._relay, self._relay_task
        self._relay = None
        self._relay_task = None
        if link is not None:
            link.close()
        if task is not None and not task.done():
            task.cancel()

    async def _apply_active_profile(self) -> Optional["ApplyOutcome"]:
        """Ask the service which profile this machine runs, and apply it in place.

        This method **is** the timing rule (design §06). There is no timer and no poll: it
        runs after a write that changed something — a settings save, a profile switch, a
        login — because the ``rev`` a write returns only says the service stored it, and
        what this daemon runs on is the text that comes back.

        Never raises. A service that is not there, a machine that has not logged in, or a
        selection that is empty leaves the daemon *unconfigured* rather than falling back
        to anything: the design's line is that a stale copy is worse than none.
        """
        try:
            auth = self._config_service_auth()
        except (config_service.RemoteConfigError, OSError, ValueError) as exc:
            self._note_config_service_failure(exc)
            return None
        if auth is None:
            self._note_config_service_failure(
                config_service.RemoteConfigError(
                    "not_logged_in", detail="this machine has not logged in"
                )
            )
            return None
        try:
            snapshot = await asyncio.to_thread(
                lambda: config_service.RemoteConfig(auth).fetch()
            )
        except (config_service.RemoteConfigError, OSError, ValueError) as exc:
            self._note_config_service_failure(exc)
            return None
        self._config_service_error = None
        active = snapshot.active_profile
        if active is None:
            # Nothing is selected: the answer is the picker, never a profile this side
            # invents (design §05).
            self._unconfigured = StartupConfigError(
                config_service.DEFAULT_BASE_URL,
                "no_active_profile",
                None,
                f"{auth.login or 'this machine'} has selected no profile",
            )
            logger.warning("no profile selected — this daemon runs no task")
            return None
        outcome = self._config_applier.apply_profile(active.rev, active.body)
        if outcome.error is not None:
            logger.warning(
                "profile %s rev %s rejected: %s", active.name, active.rev, describe(outcome)
            )
            return outcome
        self._active_profile = active.name
        self._active_rev = active.rev
        self._unconfigured = None
        self._gui_lang = self._config_applier.gui_lang
        if "max_tool_rounds" in outcome.applied:
            # Snapshotted at construction, so an applied profile has to move it here too.
            self._max_tool_rounds = self.llm.config.max_tool_rounds
        await self._announce_applied(outcome)
        logger.info(
            "profile %s rev %s applied: %s", active.name, active.rev, describe(outcome)
        )
        return outcome

    async def _announce_applied(self, outcome: "ApplyOutcome") -> None:
        """Tell connected clients what the applied profile moved, on the paths that carry it."""
        if outcome.model is not None:
            # A real model change travels the `/model` path (usage-anchor invalidation,
            # `context_window` resolution) and its frame already carries the vision.
            await self._broadcast_all(self._apply_model_switch(outcome.model))
        elif set(outcome.applied) & BROADCAST_ON_APPLY:
            # No model moved, but a value a client *shows* did (issue #1374).
            await self._broadcast_all(self._config_applied_frame(outcome))

    def _config_applied_frame(self, outcome: ApplyOutcome) -> dict:
        """The effective values a revision moved, for the clients that show them.

        Issue #1374: `vision` is applied, so a `[llm] vision` written into the active
        profile reaches the running daemon and changes how it treats an image, while a
        connected client keeps the last value it was told — it only ever learns one from
        the `pong` or a `model_set`, and an apply is neither.

        It carries the fields its reader uses and no others (issue #1384): the client
        branch reads `type` / `model` / `vision` / `applied`, so a key nothing reads
        is payload a future reader would have to be trusted to keep in step. A client
        that starts showing another applied field adds it here *and* to
        `BROADCAST_ON_APPLY`, because the trigger is the same question as the
        payload: what does a client surface show?

        Deliberately **not** `_apply_model_switch`'s frame, and the difference is
        the reason this is a separate type rather than a reused `model_set`:
        `previous` and `vision_source` describe a *resolution* (a switch resolved
        the `[[llm.models]]` entry and can name where the value came from), and an
        apply resolves nothing — `parse_config` already ran the priority rule and the
        applier copies its result in place, so the live value *is* the
        effective one. A source field here would invent a third value for a key
        whose two legal values both describe switches. Reusing `model_set` was also
        unsafe on the client side: a GUI waiting on a `/model` request resolves that
        pending promise from the frame type, so a broadcast it never asked for would
        answer it.
        """
        return {
            "type": "config_applied",
            "model": self.llm.config.model,
            "vision": self.llm.config.vision,
            "applied": list(outcome.applied),
        }

    async def _skills_ttl_loop(self) -> None:
        """Background deterministic skill update check (startup + every 24h).

        Design (rant 2026-08-08T10:14:29 §6): the check is deterministic
        logic, not LLM thinking — on each tick, refresh every managed=true
        skill whose latest GitHub release differs from the recorded version.
        Failures are logged at debug level and never crash the daemon.
        """
        from emrg.skills.installer import _UPDATE_TTL_SECONDS, run_update_check_once

        while True:
            result = await run_update_check_once()
            if result.get("updated"):
                # Nothing to refresh: the prompt reads the skills live, so the files
                # this just rewrote are already what the next round sees.
                logger.info("skills auto-updated: %s", result["updated"])
            elif result.get("errors"):
                logger.warning("skills update errors: %s", result["errors"])
            await asyncio.sleep(_UPDATE_TTL_SECONDS)

    def _current_installed_version(self) -> str:
        """Currently installed EMRG version from ~/.emrg/install/version.txt.

        Rant 2026-08-20T18:30:57 + 2026-08-21T14:38:27: live disk read — the
        upgrade agent may have updated it while this daemon process still
        runs the pre-upgrade code. The GUI compares it with the in-memory
        ``_run_version`` and shows the upgrade banner when they differ.
        Returns "" when the file is missing (dev/standalone runs).
        """
        path = config_dir() / "install" / "version.txt"
        # Asked before it is opened, because the open decides whether this call returns at
        # all: `read_text` on a FIFO waits for a writer and raises nothing, so the
        # `except (OSError, ValueError)` below could never fire and the block would be
        # whatever awaited this — see `_non_regular_kind`. **This reader's first caller is
        # `__init__` (`self._run_version = self._current_installed_version()`), with no
        # handler above it**: a pipe at this path is a daemon that never finishes starting.
        # Its second is the `ping` handler, awaited on the event loop, so it is also every
        # client's pong. Measured 2026-10-12 (`cyc20261012-103602`) on master `aff0d59a`,
        # one child per arm under the probe's cap, `Path.home` redirected to a scratch
        # root: this call **did not return within 5 s** with a pipe at the path, where a
        # directory, a regular file and an absent path all returned in milliseconds.
        #
        # `""` is **kept** rather than refused (issue #2128), and the readings decide it,
        # not a preference: `""` is what the docstring above already promises for a file
        # it cannot read, it is what a *directory* at this path returns today through that
        # same handler, and it is what `__init__` must keep receiving — a raise there is a
        # daemon that cannot start, a worse outcome than the block the guard removes. The
        # warning is what makes the skip visible instead of silent; it is the shape
        # `UpgradeManager._read_local_version` took for the same reason (`#2126`).
        #
        # No branch is added for absence: `_non_regular_kind` answers `None` when its own
        # `stat` fails, so a missing file reaches exactly the `""` it reaches today.
        kind = _non_regular_kind(path)
        if kind is not None:
            logger.warning(
                "installed version: %s is %s, not a regular file — read as no installed "
                "version; opening it would never return", path, kind,
            )
            return ""
        try:
            v = path.read_text(encoding="utf-8").strip()
            return v
        except (OSError, ValueError):
            return ""

    def _evolution_count(self) -> int:
        """Total completed evolution cycles across scheduler handlers + the store.

        The daemon's own ``self.evolutions`` list is a legacy from the
        pre-scheduler BackgroundThread design (#95) and is never appended;
        the scheduler's handlers own the real per-cycle logs. Aggregate from
        the scheduler, falling back to the legacy list only when the
        scheduler is unavailable (e.g. test harnesses mock it away).

        The scheduler's in-memory count covers the handlers that are up, so a task
        that is disabled (or a daemon whose scheduler is not up) is answered from the
        durable store instead, and the reading is the larger of the two.

        That store is ``<logs>/task-runs/<task>.jsonl``
        (:func:`emrg.server.scheduler.read_task_run_records` — the one derivation of it).
        This used to walk ``<logs>/evolution-*.json``, whose writer was removed with the
        store it belonged to (``e401246e``); measured 2026-10-13 (``cyc20261013-080459``),
        that directory answers 27 where the live store holds 699.
        """
        in_memory = 0
        sched = getattr(self, "_scheduler", None)
        if sched is not None:
            try:
                total = sched.total_evolutions()
                if isinstance(total, int):
                    in_memory = total
            except Exception:
                pass
        else:
            in_memory = len(self.evolutions)

        on_disk = 0
        for path in task_run_files(config_dir() / "logs" / "task-runs"):
            on_disk += sum(
                1 for record in read_task_run_records(path) if record.get("timestamp")
            )
        return max(in_memory, on_disk)

    async def _handle_client(self, ws) -> None:
        """Handle a single WebSocket client connection.

        First frame must be an auth message (``{"type": "auth", "token": ...}``);
        the connection is rejected with a 10s timeout otherwise. On success an
        ``auth_ok`` confirmation frame is sent before the normal protocol loop.
        """
        last_session_id: str | None = None
        last_cwd: str | None = None
        _tool_task: asyncio.Task | None = None
        _cancel_event: asyncio.Event | None = None
        _config_tasks: set[asyncio.Task] = set()
        try:
            # ── First-frame auth (local & remote unified) ──
            # Timeout is mandatory: a client that connects and never sends auth
            # would otherwise hang this coroutine forever (socket+coroutine leak).
            try:
                auth_msg = await asyncio.wait_for(ws.recv(), timeout=10)
                auth = json.loads(auth_msg)
            except (ConnectionClosed, json.JSONDecodeError, asyncio.TimeoutError):
                await ws.close()
                return
            # auth must be a dict: json.loads can return list/str, .get() would raise
            if not isinstance(auth, dict) or auth.get("type") != "auth" or not secrets.compare_digest(
                str(auth.get("token", "")), self._auth_token
            ):
                logger.warning("auth failed — rejecting connection")
                await ws.close()
                return
            # Confirm auth so the client can distinguish auth failure from a
            # transient disconnect (prevents infinite reconnect loops).
            await self._send(ws, {"type": "auth_ok"})
            self._all_connections.add(ws)

            while True:
                try:
                    msg = await ws.recv()
                except ConnectionClosed:          # disconnect: exception, not None
                    break
                try:
                    data = json.loads(msg)
                    if not isinstance(data, dict):
                        await self._send(ws, {"error": "message must be a JSON object"})
                        continue
                except json.JSONDecodeError as e:
                    await self._send(ws, {"error": f"invalid json: {e}"})
                    continue

                # A frame naming another machine's conversation is not this machine's to run:
                # the daemon that owns it is one hop away through the account's relay, and this
                # one carries the frame there unread (host request, 2026-12-14). The hook is here,
                # before every handler, so each message type that can name a session is covered by
                # construction — a list of types would be a list to keep in step with the dispatch
                # below, and the one it forgot would fail silently.
                _remote = _relay_split_remote(str(data.get("session_id") or ""))
                if _remote is not None and self._relay is not None:
                    await self._relay.carry(ws, _remote[0], _remote[1], data)
                    continue

                # Track session for disconnect-time consolidation
                # Phase 2 broadcast: maintain subscription on session_id change
                # (protocol-contract §2.6.2 — the read loop is the only place
                # last_session_id is updated; task/cancel/compact all pass here).
                # Only a message that **switches this connection's view** to a session
                # may move its subscription (rant 2026-11-24T14:29:19). Every message
                # naming a session used to move it, so a query about *another* session —
                # list its history, rename it, resolve its cwd — dragged the connection
                # onto that session and left it there: from then on that session's
                # broadcasts arrived at a client displaying a different one, and the
                # original session's own frames stopped arriving. Silent in both
                # directions: the foreign frames were drawn as the open session's, and
                # the missing ones as a turn that never ends.
                #
                # The allowlist is the messages whose *purpose* is to attach: a turn
                # (`task`), a view switch (`resume_session`), and the two that act on a
                # session's live turn from this connection (`cancel`, `approval_response`).
                # Everything else is served and answers on its own reply path
                # (`_send`), which is why it needs no subscription to be answered.
                if data.get("session_id") and data.get("type") in SESSION_ATTACHING_MESSAGE_TYPES:
                    new_sid = data["session_id"]
                    if new_sid != last_session_id:
                        if last_session_id:  # unsubscribe from previous session
                            self._session_subscribers.get(last_session_id, {}).pop(ws, None)
                        # 订阅记录该连接的 cwd——广播按 (session, cwd) 过滤（rant 17:38:56 根因 3）
                        self._session_subscribers.setdefault(new_sid, {})[ws] = data.get("cwd") or last_cwd or ""
                        last_session_id = new_sid
                    elif data.get("cwd"):
                        # A message that names the session **again**, carrying a cwd, is
                        # the client saying where it now stands — and it must be believed.
                        #
                        # The record written above is the *ask's* cwd, which for a resume
                        # is the client's own, not the session's (app.py: the comment on
                        # `resolve_session_cwd` says so). The messages that follow —
                        # `resume_session`, then `task` — carry the canonical cwd and were
                        # ignored, because the session id had not changed. `_broadcast`
                        # filters by `_session_task_cwds[sid]`, written from `session.cwd`
                        # at turn start, so the client stayed a subscriber in the dict and
                        # was not a target on the wire: it received no `turn_start`, no
                        # stream, no `done` (a TUI that never finishes its turn), and
                        # `request_approval` asked its question to nobody while its own
                        # fail-closed guard read a non-empty subscriber set.
                        #
                        # Measured 2026-10-08 (`cyc20261008-170402`): the exact TUI
                        # sequence, A (the ask carries the client's cwd) → frames NONE,
                        # approval frames NONE; B (the ask carries the agent's cwd) →
                        # `turn_start`, stream, `turn_end`, `approval_request` +
                        # `approval_resolved`. Only the ask's cwd differed.
                        #
                        # Guarded on `data.get("cwd")` rather than `last_cwd`: a message
                        # with no cwd of its own must not clobber the record with one it
                        # never claimed. This does not re-open the ghost hole — a ghost's
                        # claimed cwd receives frames only when it equals the running
                        # task's cwd, and that is the sender's own.
                        self._session_subscribers.setdefault(new_sid, {})[ws] = data["cwd"]
                if data.get("cwd"):
                    # Kept for the subscriber record below; registration no longer
                    # happens here — a message that names a directory is not a session
                    # opened in it (`_get_or_create_session` registers).
                    last_cwd = data["cwd"]

                # ── Cancel: interrupt running tool loop ──────────
                if data.get("type") == "approval_response":
                    # The mirror of `approval_request` (rant
                    # 2026-09-29T15:52:38.987951+08:00). Handled before anything
                    # else can consume the frame: the answer resolves the future
                    # the asking turn is blocked on, and a turn blocked on an
                    # approval is not reading its own inbox.
                    self._resolve_approval(data)
                    continue
                if data.get("type") == "cancel":
                    # A cancel names a session, not a connection (rant 2026-09-20T12:50:13).
                    # Resolve the turn from the session's own registration, so a peer
                    # client's Esc interrupts the same turn the originator's would; the
                    # connection's locals are only the fallback for a frame that carries
                    # no session_id (that is what the TUI sends today).
                    cancel_sid = data.get("session_id") or last_session_id or ""
                    event = self._session_cancel.get(cancel_sid) or _cancel_event
                    if event:
                        event.set()
                    cancel_task = self._session_turn_task.get(cancel_sid) or _tool_task
                    # "Is there a turn here to stop?" is read off the task, not off
                    # `event`: the connection's locals outlive their turn — a finished
                    # turn leaves `_cancel_event` set and `_tool_task` assigned until
                    # the next turn replaces it — so a guard written on `event` reports
                    # an interruption that stopped nothing (issue #1470).
                    stopped = bool(cancel_task and not cancel_task.done())
                    if stopped:
                        cancel_task.cancel()
                        # Only await a task this coroutine owns: awaiting a peer's turn
                        # would park this connection's read loop until that turn unwinds.
                        if cancel_task is _tool_task:
                            try:
                                await cancel_task
                            except asyncio.CancelledError:
                                pass
                    # The receipt is a statement about the *session*, so every client
                    # watching it gets the same one. A connection-local ack let a peer
                    # read "cancelled" while the turn it never reached kept running.
                    # It is also a statement that something *stopped*: a turn that had
                    # already finished is not one, and a client that narrates every
                    # receipt (GUI) would print "interrupted" under a completed answer,
                    # reachable whenever Esc lands after the last chunk (issue #1470).
                    # A cancel that reached no live turn has nothing to report.
                    if stopped:
                        await self._broadcast(cancel_sid, {
                            "type": "cancelled",
                            "session_id": cancel_sid,
                        })
                    if cancel_task is _tool_task:
                        _tool_task = None
                        _cancel_event = None
                    continue

                # ── Task: run tool loop in background (non-blocking) ─
                if data.get("type") == "task":
                    session_id = data.get("session_id", "")
                    cwd = data.get("cwd", "")
                    if not session_id or not cwd:
                        await self._send(ws, {
                            "error": "task requires session_id and cwd",
                        })
                        continue
                    # This branch is the one door `_process_message` does not own, and it
                    # is the door that creates the session directory: without this call a
                    # `task` carrying an unsafe id reached `_get_or_create_session` and
                    # wrote outside `<cwd>/.emrg/sessions` (measured on this branch).
                    if await self._refuse_an_unsafe_session_id(ws, "task", session_id):
                        continue
                    # Phase 2 session-level lock (protocol-contract §2.6.5):
                    # one active task per session — concurrent tasks queue.
                    # P1 (rant 21:55:37): construct req + allow_tools FIRST
                    # (the busy branch must append req to the pending queue),
                    # then check busy.
                    try:
                        req = TaskRequest(
                            id=data.get("id", ""),
                            session_id=session_id,
                            cwd=cwd,
                            prompt=data.get("prompt", ""),
                            timestamp=data.get("timestamp", ""),
                            images=data.get("images"),
                            sandbox=data.get("sandbox"),
                            # Issue #2465: which tools this turn may use, as the
                            # producer stated it. Absent (`None`) means the
                            # default set — which is what every client that does
                            # not care sends, and what a host conversation gets.
                            tools=data.get("tools"),
                        )
                    except Exception as e:
                        await self._send(ws, {"error": f"invalid task: {e}"})
                        continue
                    # The prompt becomes recallable input history **here**, where the
                    # daemon accepts it, and not in a client (issue #2349): a list held by
                    # the client is per process, per client and lost on exit, and the two
                    # clients would need two stores that can disagree. Recorded before the
                    # busy check so a prompt queued behind a running turn is recallable
                    # too — the host typed it, whether or not it ran yet.
                    session = self._get_or_create_session(session_id, Path(cwd))
                    # A `task` frame is the host typing: the letter is theirs, it enters
                    # the session's inbox with the account's own sender address, and it
                    # wakes the session. A scheduled task takes the same door and says
                    # `input_history: false` (issue #2369's veto) — its prompt is not
                    # something the host typed and does not belong in the recall list.
                    address = self._inbox_row_addresses(session)
                    try:
                        offer = self._inbox_offer(
                            session,
                            request_id=req.id,
                            prompt=req.prompt,
                            sender=address["sender"],
                            recipient=address["recipient"],
                            images=req.images,
                            sandbox=req.sandbox,
                            tools=req.tools,
                            input_history=bool(data.get("input_history", True)),
                            wake=True,
                        )
                    except (
                        inbox_store.InboxUnwritable,
                        inbox_store.InboxNotRegular,
                        OSError,
                    ) as exc:
                        # No turn: the inbox file is the letter's receipt, and a letter
                        # that could not be written is refused in the open.
                        logger.warning("task refused, inbox write failed: %s", exc)
                        await self._send(ws, {"error": f"invalid task: {exc}"})
                        continue
                    if data.get("input_history", True):
                        session.append_input_history(req.prompt)
                    if offer["queued"]:
                        # Busy: the letter is marked and waits; the whole queue goes out.
                        await self._broadcast_inbox(session)
                        continue
                    # The oldest marked letter starts this turn — usually the one just
                    # written, but a letter that was already waiting goes first.
                    if offer["row"]:
                        req = self._req_from_row(session, offer["row"])
                    _sess_title = getattr(session, "title", None)
                    _title = _sess_title() if callable(_sess_title) else (_sess_title or "")
                    _ctx_token = logcontext.push_session_label(
                        logcontext.session_label_for(session.session_id, _title)
                    )
                    try:
                        logger.info(
                            'task received: session=%s prompt="%s" → routing via LLM',
                            session_id, redact_prefix(req.prompt, 60),
                        )
                        _tool_task = self._start_turn(session, req, ws)
                        _cancel_event = self._session_cancel.get(session_id)
                    finally:
                        logcontext.session_label.reset(_ctx_token)
                    continue

                if data.get("type") in CONFIG_SERVICE_MESSAGE_TYPES:
                    # These handlers wait on the config service (app.args.fun). Awaiting
                    # one here stops this loop reading the next frame, so a heartbeat
                    # `ping` sent meanwhile goes unanswered and the client drops the
                    # connection — the answer it was waiting for becomes `unreachable`
                    # (see the constant's comment for the 2026-12-15 measurement).
                    task = asyncio.create_task(self._process_message(data, ws))
                    _config_tasks.add(task)
                    task.add_done_callback(_config_tasks.discard)
                    continue

                await self._process_message(data, ws)
        except Exception:
            logger.warning("client error", exc_info=True)
        finally:
            # Cancel any config-service command still waiting on the network: this
            # connection is gone, so its answer has nowhere to go.
            for task in list(_config_tasks):
                task.cancel()
            for task in list(_config_tasks):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            # A turn belongs to the session, not to the connection that asked for it
            # (host, 2026-12-31: 「不管是普通客户端，还是远端客户端，断连时都不应该取消
            # 正在运行的任务」). This cleanup used to set the cancel event and cancel the
            # turn; the host lost a remote session's turn that way while upgrading their
            # own machine, because the tunnel is an ordinary client connection on the
            # machine that runs the session (`relay.py` `_open_tunnel` hands it to this
            # same `_handle_client`), so closing it reached this line. Nothing about the
            # loop needs a connection: the scheduler's and the mailbox's turns already
            # start with none (`_start_turn(session, req)`), and a client that comes
            # back reads `meta.turn` from `resume_result` and finds the turn running.
            # Phase 2 broadcast: unsubscribe on disconnect (protocol-contract §2.6.2)
            if last_session_id:
                self._session_subscribers.get(last_session_id, {}).pop(ws, None)
            self._all_connections.discard(ws)
            # A connection that stays in a terminal's watcher list would be sent a frame
            # every 16 ms for the rest of the daemon's life; the pty itself stays running.
            self._terminals.unsubscribe(ws)
            # Its remote conversations go with it: a tunnel left open would keep the other
            # machine streaming into a window that no longer exists.
            if self._relay is not None:
                self._relay.clients.drop_client(ws)
            try:
                await ws.close()
            except Exception:
                pass

            # Rant 2026-08-28T22:12:16 — the on-disconnect consolidation entry
            # (_consolidate_session_memories) is disabled: 9 real runs produced no
            # writes (LLM answered "no consolidation needed" after read-only tool
            # calls). Memory organization now happens through the single reflection
            # entry (_maybe_reflect_memory) with its always-on digest-style
            # self-review instruction.
            #
            # Blueprint: `.emrg/designs/memory-index-compaction-design.md` — what
            # replaces the *scripted* half is a per-round **line count** of each
            # index the prompt embeds, which rides this same reflection entry, so
            # compaction is the agent's own edit under an instruction rather than a
            # row moved out of the file by a tool. The tool that moved the rows —
            # `scripts/archive-memory-index.py`, whose ≤50-cycle-row protocol the
            # evolution prompt used to state — is retired with the protocol
            # (design §4); it shortened nothing, since an archived row left the
            # prompt and stayed in a file the prompt never embeds.

    # ── Session mailbox: the inbox file is the only queue state ────────────
    #
    # One function per fact: `_inbox_offer` appends a letter and — when waking —
    # marks the rows and says which one starts the turn; `_start_turn` starts a
    # turn and registers both stop handles; `_inbox_queue` is the one reader that
    # counts positions, `_broadcast_inbox` the one frame that shows them.

    _INBOX_HISTORY_TAIL_BYTES = 256 * 1024

    def _inbox_queue(self, session: Session) -> list[dict]:
        """The inbox as a client draws it — re-read from the file, never cached."""
        try:
            return inbox_store.queue_view(inbox_store.inbox_path(session._dir))
        except (inbox_store.InboxNotRegular, inbox_store.InboxUnwritable, OSError):
            logger.warning("inbox: could not read %s", session.session_id, exc_info=True)
            return []

    async def _broadcast_inbox(self, session: Session, dropped: Optional[int] = None) -> None:
        """Broadcast the whole queue; `dropped` only when letters left undelivered."""
        frame: dict = {
            "type": "inbox",
            "session_id": session.session_id,
            "queue": self._inbox_queue(session),
        }
        if dropped is not None:
            frame["dropped"] = dropped
        await self._broadcast(session.session_id, frame)

    def _mail_identity(self) -> tuple[str, str, str]:
        """``(user_id, machine_id, refusal)`` read from the key file.

        The refusal names why this machine cannot write an address: no login, a
        login from before ``user_id`` was kept, or no machine id.
        """
        from emrg.server.remote_config import RemoteConfigError, read_auth

        try:
            auth = read_auth()
        except (RemoteConfigError, OSError) as exc:
            return "", "", f"the key file cannot be read ({exc}) — log in again"
        if auth is None:
            return "", "", "this machine is not logged in — log in once so it can address sessions"
        if not auth.user_id:
            return "", "", (
                "this machine's login carries no account id — log in again so it "
                "can address sessions"
            )
        if not auth.machine_id:
            return "", "", "this machine has no machine id — log in again"
        return auth.user_id, auth.machine_id, ""

    def _agent_id_for_cwd(self, cwd: str) -> str:
        """The ``aid`` of the register row whose path is ``cwd``, or ``""``."""
        if not cwd:
            return ""
        try:
            rows = AgentRegistry(register_for_reading()).entries()
        except OSError:
            return ""
        wanted = {str(cwd)}
        try:
            wanted.add(str(Path(cwd).resolve()))
        except OSError:
            pass
        for row in rows:
            path = str(row.get("path") or "")
            if not path:
                continue
            if path in wanted:
                return str(row.get("aid") or "")
            try:
                if str(Path(path).resolve()) in wanted:
                    return str(row.get("aid") or "")
            except OSError:
                continue
        return ""

    def _session_address(self, session: Session) -> str:
        """This session's address, or ``""`` when it has none (no login, no agent row)."""
        user_id, mid, _ = self._mail_identity()
        aid = self._agent_id_for_cwd(str(session.cwd))
        if not (user_id and mid and aid and session.session_id):
            return ""
        return session_address(user_id, mid, aid, session.session_id)

    def _address_for_session_id(self, session_id: str) -> str:
        """A named session's address, located through the global index."""
        if not session_id:
            return ""
        user_id, mid, _ = self._mail_identity()
        if not (user_id and mid):
            return ""
        cwd = self._canonical_session_cwd(session_id)
        if not cwd:
            return ""
        aid = self._agent_id_for_cwd(cwd)
        if not aid:
            return ""
        return session_address(user_id, mid, aid, session_id)

    def _host_sender_address(self) -> str:
        """The account's host address — the sender of every message a person sends."""
        user_id, _, _ = self._mail_identity()
        return host_address(user_id) if user_id else ""

    def _inbox_row_addresses(self, session: Session) -> dict:
        """Sender and recipient for a message the host typed in this session."""
        return {
            "sender": self._host_sender_address(),
            "recipient": self._session_address(session),
        }

    def _inbox_offer(
        self, session: Session, *, request_id: str, prompt: str, sender: str,
        recipient: str, images=None, sandbox=None, tools=None,
        input_history: bool = True, wake: bool = False,
    ) -> dict:
        """The one place a letter enters an inbox — and, when waking, may start a turn.

        Synchronous from start to finish: append (one row per ``request_id``), then —
        when waking — mark every row and pick the oldest marked one. A busy session
        keeps the mark and the caller broadcasts the queue; an idle one gets the row
        back and starts a turn on it with `_start_turn`.
        """
        path = inbox_store.inbox_path(session._dir)
        rid = request_id or new_task_id()
        row = {
            "request_id": rid,
            "prompt": prompt,
            "images": images,
            "sandbox": sandbox,
            "tools": tools,
            "timestamp": datetime.now().isoformat(),
            "sender": sender,
            "recipient": recipient,
            "input_history": bool(input_history),
            "touched": bool(wake),
        }
        appended = inbox_store.append_row(path, row)
        if not wake:
            return {"request_id": rid, "row": None, "queued": True, "appended": appended}
        inbox_store.mark_all_touched(path)
        if self._session_busy.get(session.session_id):
            return {"request_id": rid, "row": None, "queued": True, "appended": appended}
        return {
            "request_id": rid,
            "row": inbox_store.earliest_touched(path),
            "queued": False,
            "appended": appended,
        }

    def _req_from_row(self, session: Session, row: dict) -> TaskRequest:
        """The request a row becomes when delivered: the tier is resolved here."""
        req = TaskRequest(
            id=str(row.get("request_id") or "") or new_task_id(),
            session_id=session.session_id,
            cwd=str(session.cwd),
            prompt=str(row.get("prompt") or ""),
            timestamp=str(row.get("timestamp") or ""),
            images=row.get("images"),
            sandbox=row.get("sandbox"),
            tools=row.get("tools"),
        )
        req.sandbox = resolve_client_tier(session, req.sandbox)
        return req

    def _start_turn(self, session: Session, req: TaskRequest, ws=None) -> asyncio.Task:
        """The one function that starts a turn: it sets busy and registers both handles."""
        session_id = session.session_id
        cancel_event = asyncio.Event()
        self._session_busy[session_id] = True
        task = asyncio.create_task(
            self._run_tool_loop_locked(req, ws, session, cancel_event, allow_tools=True)
        )
        self._session_cancel[session_id] = cancel_event
        self._session_turn_task[session_id] = task
        return task

    def _history_has_request_id(self, session: Session, request_id: str) -> bool:
        """Whether the last 256 KB of the session's history holds that user message."""
        if not request_id:
            return False
        path = session._history_path
        # Ask the kind before opening: a FIFO would block the daemon's loop forever
        # waiting for a peer, and nothing here may hang the loop for a lookup.
        try:
            if non_regular_kind(path):
                return False
            size = path.stat().st_size
            with open(path, "rb") as fh:
                fh.seek(max(0, size - self._INBOX_HISTORY_TAIL_BYTES))
                tail = fh.read().decode("utf-8", "replace")
        except OSError:
            return False
        for line in tail.splitlines():
            if request_id not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(record, dict)
                and record.get("role") == "user"
                and record.get("request_id") == request_id
            ):
                return True
        return False

    def _inbox_remove(self, session: Session, request_id: str, *, sender: Optional[str] = None) -> bool:
        """Delete one letter — re-read the file now, never rewrite from a stale snapshot."""
        try:
            return inbox_store.remove_row(
                inbox_store.inbox_path(session._dir), request_id, sender=sender,
            )
        except (inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError):
            logger.warning("inbox: could not remove %s", request_id, exc_info=True)
            return False

    async def _send(self, ws, data: dict) -> bool:
        """Send a JSON message to the client.

        Returns True on success, False if the client disconnected.
        Callers should check the return value and stop if False.
        """
        try:
            await ws.send(json.dumps(data, ensure_ascii=False))
            return True
        except (ConnectionClosed, OSError):
            logger.debug("client disconnected during send")
            return False

    # ── Phase 2 broadcast (protocol-contract §2.6.3) ────────────

    async def _broadcast(self, session_id: str, data: dict) -> None:
        """Send data to all subscribers of session_id (including the originator).

        Rant 2026-08-25T17:38:56 根因 3（P1）：同一 session_id 可能有不同 cwd 的
        订阅者（GUI 幽灵连接 vs TUI 真实连接）。运行中任务的事件按任务 cwd 过滤，
        只投递给同一 (session, cwd) 的订阅者——幽灵连接不再收到真实会话的实时流。
        无运行中任务（compact_result 等）时广播全部订阅者（内容非会话实时流，
        无串线风险）。

        Best-effort: a single dead subscriber must not affect the others.
        """
        if data.get("done"):
            # Recorded here rather than at each emission site: a `done` frame is
            # the turn's last word to its client, it is emitted from six places
            # inside the tool loop, and this is the one path all six take
            # (rant 2026-09-27T19:41:13, requirement 4: the wrapper must know
            # whether the turn ended, without trusting each branch to say so).
            self._session_terminal_frame[session_id] = True
        subs = self._session_subscribers.get(session_id, {})
        task_cwd = self._session_task_cwds.get(session_id)
        if task_cwd:
            targets = [w for w, wcwd in subs.items() if wcwd == task_cwd]
        else:
            targets = list(subs)
        for w in targets:
            try:
                await self._send(w, data)
            except Exception:
                pass  # individual subscriber failure is non-fatal

    async def request_approval(
        self, session_id: str, question: str, parts: dict | None = None,
    ) -> bool | None:
        """Ask this session's clients a yes/no question and wait for an answer.

        Rant 2026-09-29T15:52:38.987951+08:00, requirement 1: the escalation of
        P5 has no meaning without a channel, and EMRG had none — ``approval`` and
        ``approve`` appeared nowhere in ``emrg/server`` or ``protocol.py``.

        The question goes to the session's subscribers (the same set a turn's
        frames reach), each answer resolves one future, and **the first answer
        wins**: a second client's later reply is dropped rather than racing the
        first, because a command already running at a wider tier cannot be
        un-widened by a contrary answer.

        Every failure resolves to a refusal rather than hanging or guessing:
        nobody subscribed, nobody answered inside `APPROVAL_TIMEOUT_SECONDS`, or
        an answer that is not a boolean/known word — all of them return ``None``
        or ``False`` and the caller keeps the narrower tier. That is the
        blueprint's fail-closed order and the only direction that can be safe: a
        host who walked away has not approved anything.

        **Every exit that a client can observe is announced** (`approval_resolved`,
        rant 2026-09-29T15:52:38.987951+08:00's follow-up): the question is
        broadcast on the way in, so a client keeps it live, and the daemon used to
        drop that state silently when the answer never came — leaving a TUI that
        read the host's next *prompt* as the answer, or a GUI dialog that stayed
        up reporting an answer nobody accepted. The resolution frame is sent
        before this method returns, on every path a subscriber can be waiting on:
        answered (``approved``/``refused``), timed out (``timed_out``), and
        cancelled under it (``cancelled`` — ESC cancels the handle waiting here,
        a `CancelledError` the timeout branch cannot catch, whether it lands in
        the wait or in the broadcast of the question itself). The no-subscriber
        early return stays silent, because there is nobody to tell.

        :returns: ``True`` approved, ``False`` refused, ``None`` nothing readable
            came back (the caller maps all three to "do not widen").
        """
        subs = self._session_subscribers.get(session_id, {})
        if not subs:
            logger.warning(
                "approval requested for session %s with no client subscribed — "
                "refusing (fail closed)", session_id,
            )
            return None

        request_id = f"appr-{secrets.token_hex(8)}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_approvals[request_id] = (future, session_id)
        # Whether a resolution frame has already gone out. It exists because the
        # cancellation handler below covers the *whole* body, including the
        # broadcast of the question itself: an ending that has already been
        # announced must not be announced a second time with a different word.
        announced = False
        try:
            frame = {
                "type": "approval_request",
                "session_id": session_id,
                "request_id": request_id,
                "question": question,
                # The question's own deadline, carried to the clients: a client
                # that never receives the resolution frame must still stop
                # holding the question, and it must do so at *the daemon's*
                # instant rather than at a number of its own. Without this the
                # only home for the value is a copy per client — the TUI can
                # import the constant (same language, same repo), a renderer
                # cannot, and a copied number is one that drifts the moment
                # either side is edited (issue #1757, requirement 2's client
                # bound generalised to the client that cannot read Python).
                "timeout_seconds": escalation.APPROVAL_TIMEOUT_SECONDS,
            }
            # The question's parts ride beside its text, not inside it: a window can
            # weight the command, the tier change and the reason separately without
            # parsing the sentence it must not re-word (rant 2026-11-30T20:44:24).
            # Absent when the caller has no parts, so a channel used by anything
            # else sends exactly the frame it sent before.
            if parts is not None:
                frame["parts"] = parts
            await self._broadcast(session_id, frame)
            try:
                answer = await asyncio.wait_for(
                    future, timeout=escalation.APPROVAL_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "approval %s for session %s timed out after %.0fs — refusing",
                    request_id, session_id, escalation.APPROVAL_TIMEOUT_SECONDS,
                )
                announced = True
                await self._announce_approval_outcome(
                    session_id, request_id, "timed_out",
                )
                return None
            # An unreadable answer is a refusal in effect (`_read_answer` returns
            # None for it), and the frame says so with the same word rather than a
            # fourth outcome no client would know how to render.
            announced = True
            await self._announce_approval_outcome(
                session_id, request_id, "approved" if answer is True else "refused",
            )
            return answer
        except asyncio.CancelledError:
            # The exit with no branch of its own: the turn died under the
            # question. ESC cancels the handle that is waiting here
            # (`_session_turn_task`), and `CancelledError` is a `BaseException`,
            # so widening the timeout branch to `Exception` could never have
            # caught it. Announced, then re-raised — the cancellation is not
            # this method's to swallow.
            #
            # The handler is on the *whole* body rather than on the wait alone,
            # because `_broadcast` awaits a send per subscriber: a cancel landing
            # inside the broadcast of the question leaves the client that already
            # received it holding a question the daemon has dropped, and the two
            # branches that sat below that point could not have seen it
            # (measured: the wire carried only `['approval_request']`).
            if not announced:
                await self._announce_approval_outcome(
                    session_id, request_id, "cancelled",
                )
            raise
        finally:
            self._pending_approvals.pop(request_id, None)

    async def _announce_approval_outcome(
        self, session_id: str, request_id: str, outcome: str,
    ) -> None:
        """Tell the session's clients their approval question is over.

        Best-effort and never raises: the outcome is already decided, and a
        client that misses the frame (a dropped connection) must not turn a
        refusal into an error for the turn that asked. Losing the frame costs
        the client's local state, not the call's verdict — the verdict came from
        the future, and this frame only reports it.
        """
        try:
            await self._broadcast(session_id, {
                "type": "approval_resolved",
                "session_id": session_id,
                "request_id": request_id,
                "outcome": outcome,
            })
        except Exception as exc:  # noqa: BLE001 — reporting must not decide
            logger.warning(
                "approval %s resolved as %s but the frame could not be sent: %s",
                request_id, outcome, exc,
            )

    def _resolve_approval(self, data: dict) -> bool:
        """Route a client's answer to the question that is waiting for it.

        :returns: whether a live question was answered. An answer naming a
            request nobody is waiting for is reported (a client answering the
            wrong session, or a stale window) rather than silently dropped, and
            it changes nothing — the pending future is what decides.
        """
        request_id = str(data.get("request_id") or "")
        pending = self._pending_approvals.get(request_id)
        if pending is None:
            logger.info(
                "approval answer for unknown request %r — ignored", request_id,
            )
            return False
        future, _session_id = pending
        if future.done():
            logger.info(
                "approval answer for %s arrived after the first — ignored", request_id,
            )
            return True
        answer = escalation._read_answer(
            data.get("approved", data.get("answer"))
        )
        future.set_result(answer)
        return True

    async def _approval_channel(self, session_id: str, parts: dict | None = None):
        """The `ask` callable `approve_escalation` takes, bound to a session.

        A factory rather than a method reference because the target session is
        fixed per turn while the channel itself is generic: escalation is the
        first caller, not the only possible one.

        `parts` is the asker's structured account of its own question — for
        escalation, the command, the tier change and the reason. The askable
        contract stays `ask(question) -> answer` (every test and every other
        caller of `request_approval` depends on it), so the parts travel as a
        bound argument rather than as a change to what `ask` receives.
        """

        async def ask(question: str) -> object:
            return await self.request_approval(session_id, question, parts=parts)

        return ask

    async def _broadcast_all(self, data: dict, exclude=None) -> None:
        """Send data to ALL authenticated connections (global state, e.g. model_set)."""
        for w in list(self._all_connections):
            if w is exclude:
                continue
            try:
                await self._send(w, data)
            except Exception:
                pass  # individual connection failure is non-fatal

    # ── Agent register ───────────────────────────────────────
    #
    # The register itself is `emrg/server/agents.py`: pure logic, no daemon import and
    # no server state. What stays here is the one instance and the places that call it.

    @property
    def _agents_log(self) -> Path:
        """Where the agent register (``agents.yml``) lives."""
        return self._agents.path

    @_agents_log.setter
    def _agents_log(self, path: Path | str) -> None:
        # A setter rather than a plain attribute, so that a reassignment cannot leave
        # the daemon holding a registry pointed at the file it used to name. The
        # registry keeps no state of its own — every call reads the file — so replacing
        # the instance costs nothing.
        self._agents = AgentRegistry(Path(path))

    def _register_agent(self, cwd: Path) -> dict:
        """Take the directory a session runs in into the register, and answer its row.

        Called where a session is opened, which is when a directory becomes an Agent.
        `AgentRegistry.for_dir` owns every rule about *whether* — the home directory and
        the directories under an Agent's own `.emrg/` are declined there — so this is
        the daemon's one line of policy: a client's session registers.
        """
        return self._agents.for_dir(str(cwd))

    async def _check_github_auth(self) -> dict:
        """Detect whether GitHub auth is configured (rant 2026-08-07T10:17:27).

        Runs the bundled ``gh auth status`` with a 10s timeout in a
        prompt-free environment. Returns:
            {"authenticated": bool, "user": str|None, "method": "gh"|"none"}
        Never raises; any failure degrades to {"authenticated": False, ...}.
        """
        _, gh = resolve_git_gh()
        if not gh:
            return {"authenticated": False, "user": None, "method": "none"}
        try:
            proc = await asyncio.create_subprocess_exec(
                gh, "auth", "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=no_prompt_env(),
                **win32_no_window_kwargs(),
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            output = stdout.decode("utf-8", errors="replace")
            user = parse_gh_auth_user(output)
            if user:
                return {"authenticated": True, "user": user, "method": "gh"}
            return {"authenticated": False, "user": None, "method": "none"}
        except (asyncio.TimeoutError, OSError, ValueError):
            return {"authenticated": False, "user": None, "method": "none"}

    async def _github_connect(self, token: str) -> dict:
        """Authenticate gh with a PAT (rant 2026-08-07T10:17:27 Stage 2).

        Runs ``gh auth login --with-token`` (token via stdin) followed by
        ``gh auth setup-git`` so git uses gh as its credential helper and
        push/pull/fetch never falls back to a GCM popup on Windows.
        Returns:
            {"ok": bool, "user": str|None, "error": str|None}
        Never raises; any failure degrades to {"ok": False, "error": ...}.
        """
        token = (token or "").strip()
        if not token:
            return {"ok": False, "user": None, "error": "empty token"}
        _, gh = resolve_git_gh()
        if not gh:
            return {"ok": False, "user": None, "error": "gh binary not found"}
        try:
            proc = await asyncio.create_subprocess_exec(
                gh, "auth", "login", "--with-token",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=no_prompt_env(),
                **win32_no_window_kwargs(),
            )
            stdout, _ = await asyncio.wait_for(
                proc.communicate(token.encode("utf-8") + b"\n"), timeout=30
            )
            if proc.returncode != 0:
                output = stdout.decode("utf-8", errors="replace").strip()
                return {
                    "ok": False,
                    "user": None,
                    "error": output or f"gh auth login failed ({proc.returncode})",
                }
            # Re-verify via the same parser used by github_status.
            user = (await self._check_github_auth()).get("user")
            # setup-git: git must use gh as credential helper, otherwise
            # git push/pull/fetch would still trigger GCM (acceptance item).
            setup_ok = await self._gh_setup_git(gh)
            return {
                "ok": True,
                "user": user,
                "error": None if setup_ok else "auth ok but gh auth setup-git failed",
            }
        except (asyncio.TimeoutError, OSError, ValueError):
            return {"ok": False, "user": None, "error": "gh auth login failed"}

    async def _gh_setup_git(self, gh: str) -> bool:
        """Run ``gh auth setup-git`` so git uses gh as credential helper."""
        try:
            proc = await asyncio.create_subprocess_exec(
                gh, "auth", "setup-git",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=no_prompt_env(),
                **win32_no_window_kwargs(),
            )
            await asyncio.wait_for(proc.communicate(), timeout=30)
            return proc.returncode == 0
        except (asyncio.TimeoutError, OSError, ValueError):
            return False

    async def _github_disconnect(self) -> dict:
        """Log out of gh (rant 2026-08-07T10:17:27 Stage 2).

        Returns {"ok": bool, "error": str|None}. Never raises.
        """
        _, gh = resolve_git_gh()
        if not gh:
            return {"ok": False, "error": "gh binary not found"}
        try:
            proc = await asyncio.create_subprocess_exec(
                gh, "auth", "logout", "--hostname", "github.com",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=no_prompt_env(),
                **win32_no_window_kwargs(),
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode != 0:
                output = stdout.decode("utf-8", errors="replace").strip()
                return {
                    "ok": False,
                    "error": output or f"gh auth logout failed ({proc.returncode})",
                }
            return {"ok": True, "error": None}
        except (asyncio.TimeoutError, OSError, ValueError):
            return {"ok": False, "error": "gh auth logout failed"}

    # ── Device-flow auth (rant 2026-08-07T10:17:27 Stage 2b) ────────────
    # gh auth login --web prints a one-time code + device URL even with
    # stdin closed (probe-verified). We return those to the GUI, keep the
    # gh process alive in the background until the host authorizes in the
    # browser (or a timeout kills it), and the GUI discovers completion by
    # polling github_status.
    _GH_DEVICE_CODE_RE = re.compile(r"one-time code:\s*([A-Z0-9]{4}-[A-Z0-9]{4})")
    _GH_DEVICE_URL_RE = re.compile(r"(https://github\.com/login/device)")
    _GH_DEVICE_TIMEOUT = 300

    async def _github_connect_web_start(self) -> dict:
        """Start a device-flow login. Returns {ok, code, url, user?, error?}.

        Cancels any previously pending device flow (only one may run).
        If already authenticated, short-circuits with ok=True + user so the
        GUI can just reflect the connected state.
        """
        status = await self._check_github_auth()
        if status.get("authenticated"):
            return {"ok": True, "code": None, "url": None,
                    "user": status.get("user"), "error": "already_authenticated"}
        _, gh = resolve_git_gh()
        if not gh:
            return {"ok": False, "code": None, "url": None,
                    "user": None, "error": "gh binary not found"}
        await self._github_connect_web_cancel()
        try:
            proc = await asyncio.create_subprocess_exec(
                gh, "auth", "login", "--web",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=no_prompt_env(),
                **win32_no_window_kwargs(),
            )
        except (OSError, ValueError):
            return {"ok": False, "code": None, "url": None,
                    "user": None, "error": "failed to start gh auth login --web"}
        code = None
        url = None
        try:
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace")
                if code is None:
                    m = self._GH_DEVICE_CODE_RE.search(line)
                    if m:
                        code = m.group(1)
                if url is None:
                    m = self._GH_DEVICE_URL_RE.search(line)
                    if m:
                        url = m.group(1)
                if code and url:
                    break
            if not (code and url):
                proc.kill()
                return {"ok": False, "code": None, "url": None,
                        "user": None, "error": "gh auth login --web produced no device code"}
        except (asyncio.CancelledError, OSError, ValueError):
            return {"ok": False, "code": None, "url": None,
                    "user": None, "error": "failed reading device code"}
        # Keep the process alive until the host authorizes; the GUI polls
        # github_status. On success gh writes its config and exits 0; on
        # timeout we kill it so a stale flow never lingers. The proc is also
        # kept on self so a cancel racing the task start still kills it.
        self._pending_web_auth_proc = proc
        self._pending_web_auth = asyncio.create_task(
            self._gh_web_auth_wait(proc)
        )
        return {"ok": True, "code": code, "url": url, "user": None, "error": None}

    async def _gh_web_auth_wait(self, proc) -> None:
        """Background: await gh auth login --web completion, timeout-kill."""
        try:
            await asyncio.wait_for(proc.communicate(), timeout=self._GH_DEVICE_TIMEOUT)
        except (asyncio.TimeoutError, asyncio.CancelledError, OSError, ValueError):
            try:
                proc.kill()
            except (OSError, ValueError):
                pass
        finally:
            if self._pending_web_auth is not None:
                self._pending_web_auth = None
            if getattr(self, "_pending_web_auth_proc", None) is proc:
                self._pending_web_auth_proc = None

    async def _github_connect_web_cancel(self) -> None:
        """Kill any pending device-flow gh process."""
        task = getattr(self, "_pending_web_auth", None)
        proc = getattr(self, "_pending_web_auth_proc", None)
        self._pending_web_auth = None
        self._pending_web_auth_proc = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if proc is not None:
            try:
                proc.kill()
            except (OSError, ValueError):
                pass

    async def _task_vibe_check(self, task_name: str, session_id: str, cwd: str,
                               prompt: str = "", completion_summary: str = "",
                               cycle_started_at: str = "") -> dict:
        """Structured LLM ask (Ask mode, no tools) about a finished task cycle.

        The agent must answer in strict JSON (rant 2026-08-20T10:58:55,
        host design-finalized — fields unified to 3, meaningful deleted):
        ``{"work": str, "recommend_slowdown": bool, "slowdown_reason": str}``.

        ``work`` (rant 2026-08-18T21:32:32 → renamed from ``done``) is a
        natural-language summary of what was done this cycle, for humans to
        read in the GUI task recent-runs table. ``recommend_slowdown`` is now
        the ONLY slowdown switch: true → next run at heartbeat interval,
        false → normal interval. ``slowdown_reason`` is required only when
        recommend_slowdown is true. Old models / old parsing omit fields → "".

        Rant 2026-08-19T07:10:40 (root cause): the done frame used to carry an
        empty ``content``, so ``completion_summary`` here was empty and the
        memoryless LLM could not judge what happened. The done frame now
        carries the agent's full final reply (daemon.py done broadcast), so
        this prompt is evidence-driven: judge from the real final reply, not
        from an empty shell.

        Rant 2026-08-19T10:15:43 (host-finalized architecture): the PRIMARY
        evidence is the task's OWN session history, loaded here by the task's
        fixed ``session_id`` (the task's own name) + working dir —
        the full tool loop / analysis / memory writes are in the session,
        far richer than the transported prompt/completion_summary. Those are
        kept only as auxiliary context. System message lives in
        ``prompts/vibe_check.j2`` (same live-reload mechanism as system.j2).

        Raises on any failure (caller sends ``ok: false``); the scheduler
        conservatively leaves its slowdown state unchanged then.
        """
        template = _get_jinja_env().get_template("vibe_check.j2")
        system = template.render(
            task_name=task_name or "",
            prompt=(prompt or "")[:2000],
            completion_summary=(completion_summary or "")[:3000],
        )
        messages: list[dict] = [{"role": "system", "content": system}]
        # Rant 2026-08-19T10:15:43: load the task's own session history by its
        # fixed session_id (session files are organized by cwd). Recent N
        # messages only — the whole session may be very long.
        #
        # `cycle_started_at` is the boundary this slice was missing: the session
        # is reused by every run of this task, so "the last 100 messages" is
        # mostly *previous* runs whenever this one was light on narrative. The
        # summariser then describes the neighbour — measured 2026-09-30 on two
        # consecutive `emrg-task` records whose `work` strings name the same
        # merge, the second cycle's own findings absent — and `recommend_slowdown`
        # rides the same call, so a mis-read run can also mis-cadence itself.
        # The instant is the `task` frame's own `timestamp`, so no clock is read
        # here; an absent value keeps the old behaviour (`records_since`).
        if session_id and cwd:
            try:
                session = Session.load(session_id, Path(cwd))
                history = session.get_messages_for_llm(since=cycle_started_at)
                if history:
                    # Rant 2026-08-19T19:25:56 (root cause): slicing the
                    # validated list can orphan a leading role:"tool" message
                    # whose matching assistant(tool_calls) lies before the
                    # window → LLM 400 "tool must follow tool_calls". Use
                    # last_n_messages to drop window-boundary orphans.
                    messages.extend(last_n_messages(history, 100))
            except Exception:
                logger.warning(
                    "task_vibe_check: session history load failed (%s/%s)",
                    session_id, cwd, exc_info=True,
                )
        messages.append({
            "role": "user",
            "content": "请基于以上任务信息与完整会话记录，严格按 system 中要求的 JSON 格式回答。",
        })
        msg = await self.llm.chat(
            messages,
            tools=[],
        )
        content = (msg.get("content") or "").strip()
        # Tolerate markdown fences if the model wraps the JSON in ```json ... ```
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content).strip()
        data = json.loads(content)
        if not isinstance(data, dict):
            raise ValueError("vibe check response is not a JSON object")
        return {
            # Rant 2026-08-20T22:45:33: no more [:500] truncation — the
            # prompt guidance (≤200 chars, outputs/results only) keeps work
            # brief; hard-cutting produced exactly-500-char garbage in the
            # saved task-run JSONL. Save the full value.
            "work": str(data.get("work", "")),
            "recommend_slowdown": bool(data.get("recommend_slowdown")),
            "slowdown_reason": str(data.get("slowdown_reason", ""))[:300],
        }

    def _mounted_shell_tool_name(self) -> str:
        """The name of the shell tool this daemon registered.

        Exactly one dialect is ever mounted (the registry indexes by name, so a
        second would silently overwrite the first), which makes this a lookup of
        one and not a choice. The platform gate is the fallback for the window
        before the registry exists — and it is only a fallback: what the prompt
        must name is the tool the model will actually call.
        """
        for name in sorted(SHELL_TOOL_NAMES):
            if self.tools.get(name) is not None:
                return name
        return shell_tool_name()

    def _build_system_prompt(self, session: Session | None = None) -> str:
        """Build the system prompt via Jinja2 template.

        Data collection here; rendering delegated to prompts/system.j2.
        """
        ctx: dict[str, Any] = {}

        # ── Environment ──
        # Rant 2026-08-23T13:54:14: current_time was rendered into the system
        # prefix — it changed every request, invalidating the prompt-cache
        # prefix (each request's round 1 was a full miss). Time is now injected
        # as a trailing user message in the tool loop instead; the prefix stays
        # byte-stable within a session (system prompt = static sections only).
        ctx["os_name"] = platform.system()
        ctx["platform_detail"] = platform.platform()
        # The shell dialect this daemon actually mounted. Rendered into the
        # prompt so it cannot advertise a tool the platform does not have —
        # which is what happened on Windows: the prompt said "use the bash
        # tool" while the tool it meant spawned an executable that is not
        # there (design §14.5 item 6, the accident itself). Read from the
        # registry rather than re-derived from the platform, because the two
        # can legitimately differ — a test mounts the other dialect, and the
        # prompt must say what is mounted, not what the gate would have chosen.
        ctx["shell_tool"] = self._mounted_shell_tool_name()
        # Global config dir (~/.emrg) — injected so system.j2 can reference the
        # cross-agent sessions index and other global data files by path.
        ctx["config_dir"] = str(config_dir())
        # The memory index's per-row bound. It is a bound on a line of a file the
        # *agent* writes, so its carrier has to be one every session reads — and the
        # number was in `evolution_prompt.md` R9 alone, which only an evolution cycle
        # reads. Measured 2026-10-01 on this host: `system.j2` said "one short line per
        # entry" with no number, the promote session's own `system.md` carried exactly
        # that, and `.emrg/memory/MEMORY.md` grew four rows past the bound (600-1,139
        # characters) with each compaction written back within hours — a rule with no
        # number has no edge. Injected from the store's constant rather than written
        # into the template, so `check-memory-index.py` (which measures rows against
        # `INDEX_TITLE_MAX_CHARS`) and the instruction an agent is given cannot drift:
        # one number, one home, two readers.
        ctx["index_title_max_chars"] = INDEX_TITLE_MAX_CHARS
        # The index's *line* bound — the other of the two numbers R9 names ("those two
        # numbers are why 100 lines fit the embed budget"). Same defect shape as the row
        # bound above, one number over: `MEMORY_INDEX_ROW_CAP` lived in
        # `evolution_prompt.md` alone, while the prompt **every** session renders said
        # only "if a memory index has grown long" — a threshold with no number, read as a
        # licence to keep appending. Injected from the same constant the daemon's own
        # compaction trigger measures lines against (`_memory_index_compaction_note`), so
        # the trigger and the instruction an agent is given cannot disagree about where
        # the edge is: one number, one home, two readers.
        ctx["memory_index_row_cap"] = MEMORY_INDEX_ROW_CAP
        # The index's *name*, which is the third thing the prompt and the loader
        # must agree on. Same shape again, and the sharpest instance of it: the
        # sentence that tells a session with no memory to create one named the file
        # nowhere, and the only line that named it sat in the branch that renders
        # after the file exists. Measured 2026-11-21 (issue #3117): an agent reading
        # only the empty-branch sentence created `index.md`, which no reader here
        # looks for, so its memory was invisible on that round and every round
        # after. Injected from the constant `_collect_memory_data` builds its two
        # paths from, so the name an agent is told to create is the name that will
        # be read: one name, one home, two readers.
        ctx["memory_index_name"] = MEMORY_INDEX_NAME

        # ── Working Directory ──
        if session:
            ctx["working_dir"] = str(session.cwd)

        # ── Agent Context Files ──
        if session:
            ctx["agent_context"] = self._collect_agent_context(session)

        # ── Skills ──
        # Read live, from **this session's** working directory: a skill installed,
        # edited or deleted on disk has to reach the next prompt without a daemon
        # restart, and a session's agent skills are the ones under its own root
        # rather than under the directory the daemon was started in.
        skills, skill_shadows = load_skills_with_shadows(session.cwd if session else None)
        if skills:
            ctx["skills"] = [
                {"name": s.name, "source": s.source, "path": s.path,
                 "description": s.description}
                for s in skills
            ]
        # A declaration that loses its name to another is named **here**, where the
        # prompt is built, and not only in the loader's log: this deployment discards
        # the server's stderr (`stderr=DEVNULL`), so a `logger.debug` line reaches no
        # one, and a host who installs a skill and never sees it offered has no reading
        # that says why (issue #2563). Set only when there is something to say, so a
        # tree with no collision renders the byte-identical prefix it rendered before.
        if skill_shadows:
            ctx["skill_shadows"] = [
                {
                    "name": shadow.name,
                    "kept_source": shadow.kept.source,
                    "kept_path": str(shadow.kept.path),
                    "dropped_source": shadow.dropped.source,
                    "dropped_path": str(shadow.dropped.path),
                }
                for shadow in skill_shadows
            ]

        # ── Memory ──
        # Only the static half (the paths and `has_memories`): the index *bodies* are
        # what changes when a memory is written, and this prefix must stay byte-stable
        # for the provider's prompt cache to match on it (rant 2026-10-15T12:57:39,
        # issue #2292 — see `MEMORY_INDEX_BODY_KEYS`). They ride in the per-round
        # `[context]` message instead.
        if session:
            mem = self._collect_memory_data(session)
            if mem:
                ctx.update(_static_memory_context(mem))

        # ── History ──
        if session:
            ctx["session"] = self._collect_history_data(session)

        prompt_language = resolve_prompt_language(getattr(self, "_gui_lang", ""))
        # The template asks the model to use one named language, and names it in that
        # language: system.zh.j2 reads 「语言：中文」, system.j2 reads "Language: English".
        ctx["language"] = "中文" if prompt_language == "zh" else "English"
        if prompt_language == "zh":
            template = _get_jinja_env().get_template("system.zh.j2")
        else:
            template = _get_jinja_env().get_template("system.j2")
        rendered = template.render(**ctx)

        # Debug aid: save rendered system prompt to session dir
        if session:
            path = session.dir_path / "system.md"
            # ── An open is not a read, and this one runs on **every** prompt build ──
            #
            # The subject is `<session dir>/system.md`, inside the agent's own workspace, so
            # a FIFO there is reachable rather than exotic — and `open(..., "w")` on a FIFO
            # waits for a reader and raises nothing, so the `except OSError` below (which
            # this block already has for a dump it cannot write) can never fire: the daemon
            # would stop dead on the next message. Measured 2026-10-12
            # (`cyc20261012-043725`) on master `f4fe92c3`, one child per arm under a 10 s
            # cap: `_build_system_prompt()` **did not return** with a FIFO at this path,
            # while a regular file, a directory and an absent path all returned.
            #
            # Skipped rather than raised, because this is a **debug aid** — the answer the
            # `except OSError` already gives it — and the kind is named rather than the
            # skip being silent. Named limit: a *directory* here is already answered by
            # that handler (measured: the same call returns), so the pipe is the only shape
            # whose answer the surrounding code cannot give, and the arm that pins this is
            # POSIX-gated because of it.
            kind = _non_regular_kind(path)
            if kind is not None:
                logger.debug("system.md is %s, not a regular file — prompt dump skipped", kind)
            else:
                try:
                    path.write_text(rendered, encoding="utf-8")
                except OSError:
                    logger.debug("failed to write system.md", exc_info=True)

        return rendered

    def _collect_agent_context(self, session: Session) -> list[dict[str, str]]:
        """Read agent context files, return structured data for template.

        An over-long file is cut at the last complete line inside the cap, and the
        notice names the file and says the tail is still on disk. Measured
        2026-09-14: the old hard cut injected a half sentence — `MANIFESTO.md`'s
        head ended *inside* a `**bold**` span — and the bare
        `... [truncated N chars]` named neither the file nor a way to get the rest,
        so a reader could not tell that the missing six sections were one `read`
        away. `_cap_memory_index` below has always pointed at where the cut text
        lives; this now does the same.
        """
        candidates = PROJECT_CONTEXT_FILES
        found: list[dict[str, str]] = []

        for name in candidates:
            path = session.cwd / name
            # `exists()` is not enough: this directory is the agent's own workspace, so
            # the context file may be any kind of subject. A FIFO here is skipped rather
            # than opened — the ask is whether this name carries context, and a subject
            # with no end to read carries none (`_non_regular_kind`).
            if path.exists() and _non_regular_kind(path) is None:
                try:
                    content = path.read_text(encoding="utf-8")
                    max_chars = PROJECT_CONTEXT_MAX_CHARS
                    if len(content) > max_chars:
                        # Last complete line within the cap; a file with no newline
                        # there (one huge line) falls back to the hard cut.
                        cut = content.rfind("\n", 0, max_chars)
                        if cut <= 0:
                            cut = max_chars
                        over = len(content) - cut
                        # The count is the runtime measurement, not the cap: stating
                        # the threshold again here buys nothing and drifts
                        # (rant 2026-09-14T13:23:04).
                        content = content[:cut] + (
                            f"\n\n... [truncated {over} chars — {name} exceeds the "
                            "agent-context limit; the rest is on disk, readable "
                            "via the read tool]"
                        )
                    found.append({"name": name, "content": content})
                except (OSError, UnicodeDecodeError):
                    logger.debug("failed to read %s", path, exc_info=True)

        return found

    def _cap_memory_index(self, path) -> str:
        """Cap a MEMORY.md embedded into the system prompt (defense in depth).

        Rant 2026-08-23T11:00:31: #941's write-time guards only fire on
        memory_store API writes, but MEMORY.md rows also get appended
        directly, bypassing them — the per-cycle mandate that used to
        drive that was removed (rant 2026-09-14T20:14:56), the bypass was
        not. The index once reached 787KB/2931 lines = 77% of a
        452,972-char prompt (~250K all-miss tokens per request). Cap what
        gets embedded; the full index and cycle-archive-*.md stay readable
        on disk via the read tool.

        An index over the budget keeps its **head and its tail** and loses its **middle**
        (issue #1676's decision; `MEMORY_INDEX_CAP_HEAD_CHARS` and the comment where the
        slices are taken state it and what it rejects). The notice says so in the text
        the prompt carries, because a reader told only that something was dropped cannot
        tell which rows it may rely on.
        """
        # One knob, two units. This used to spell the cap itself with a comment
        # promising it matched `memory.INDEX_SIZE_WARN` — a promise nothing checked,
        # so tuning the threshold the store warns by (the point of a soft guard)
        # would leave the cap embedding an index the agent is already being warned
        # about. The number is the store's; this reads it — but as a *character*
        # budget, because a prompt is counted in characters, while the advisory
        # readers compare the same constant against a *byte* file size
        # (`MemoryStore._warn_index_thresholds`, and the reflection prompt's
        # hygiene note, which says "N bytes" as it prints it). "One knob, two
        # readings" read as one unit, and was true only while the index was ASCII:
        # measured 2026-09-24, a 30,024-char / 61,160-byte CJK index fires the
        # advisory and leaves this cap silent. So the units stay as they are.
        #
        # This method has **two** callers (`_collect_memory_data`: the agent index
        # and the session index) and, since 2026-09-24, an advisory for both: the
        # check lives on `MemoryStore` — the base of the two stores — and its
        # `_save_index` calls it, which is what makes the ordering above a property of
        # *the cap* rather than of one of its two subjects. It was a
        # `SessionMemoryStore` method until then, and the agent half was measurably
        # unwatched: on one fixture a 56,214-char agent index was truncated here with
        # no advisory having looked at its size, while the same file as a session index
        # fired it first (issue #1581, remedy: wire the agent index to the same
        # advisory). So this can truncate nothing an advisory left unflagged — for an
        # index a **store** wrote. One the agent wrote with `write`/`edit` reaches
        # neither advisory, and the notice below naming the file it cut (#1578) is its
        # only reader. Both scopes are measured in
        # `tests/test_memory_index_thresholds.py`.
        limit = INDEX_SIZE_WARN
        # Raised, not answered: this is a pure function whose one production caller
        # (`_index_for_prompt`) already turns a read it cannot do into the notice
        # the prompt carries, so the condition reaches the agent with its carrier
        # named — the same shape as an index that is not valid UTF-8.
        _refuse_non_regular_file(path)
        text = path.read_text(encoding="utf-8")
        if len(text) <= limit:
            return text
        # Which end survives, decided rather than left to the first implementation
        # (issue #1676; the constant above states the reasoning). Both ends are kept
        # and the **middle** is dropped: the head carries an index's durable rows and
        # its "read this first" guidance, the tail carries its newest rows — the two
        # parts a reader needs — while the middle is the oldest per-cycle bulk the
        # compaction rule exists to remove. The alternatives the decision rejects, with
        # the reason: **keep the head** (what this did until 2026-09-28) drops the rows
        # that exist to stop a session re-doing work, which is the failure the notice
        # had to describe; **keep the tail** drops the standing rows the same reader
        # starts from, and on this host's indexes those are the host's own rules;
        # **order the index newest-first** is a convention change for every writer,
        # including ones this repo does not ship, and a cap cannot read a row's date to
        # apply it — so the positional split is how the third option ("split durable
        # rows from cycle rows") is done without parsing a format the rule never fixed.
        head_cut = text.rfind("\n", 0, MEMORY_INDEX_CAP_HEAD_CHARS)
        if head_cut <= 0:
            # One very long head line: cut it at the budget, as the single-end version
            # did, rather than keeping nothing of the head at all.
            head_cut = min(MEMORY_INDEX_CAP_HEAD_CHARS, limit)
        tail_budget = limit - head_cut
        tail_from = len(text) - tail_budget
        newline = text.find("\n", tail_from)
        if newline >= 0:
            tail_from = newline + 1
        # No newline past the tail's start (a file of one enormous line, or a tail that
        # is one): the tail is cut at the budget rather than dropped. Dropping it would
        # keep the head's share alone — a quarter of what the cap is entitled to keep —
        # and the file would lose text it had room for. The head's own fallback above is
        # the same decision on the other side.
        head = text[:head_cut]
        tail = text[tail_from:]
        over = len(text) - len(head) - len(tail)
        # The notice names what was cut (`over` — a runtime measurement), not the
        # size of the cap it was cut against: stating the threshold again here
        # buys nothing and drifts (rant 2026-09-14T13:23:04). The number is the
        # store's to say, and it says it when it warns.
        #
        # It names where the cut text IS, which is this same file — not
        # `cycle-archive-*.md`, as it used to. That file holds rows *removed* from
        # the index under the 50-row cap; the embed cap cuts rows still *present*
        # in it, so the notice was pointing at a place the text is not. Measured
        # 2026-09-24 on the live evolution index (108,491 chars, cap 51,200): of
        # the 71 non-blank lines the cut dropped, **0** appeared in any of the 19
        # archive files (issue #1551). A notice embedded in the system prompt is
        # read on every request, so it may not point the reader away from the text
        # it just hid.
        #
        # It also names which **parts** of the file it kept, because the two mechanisms
        # above were never read against each other: an index appends newest-last, so a
        # cap keeping the head alone left the reader with the oldest part of the file
        # and hid the newest rows — the rows that exist to stop it re-doing work.
        # Saying where the text is without saying which part of it is gone leaves that
        # to be guessed. Measured 2026-09-25 on an agent index this cap really
        # truncates (73,484 chars, 24 of its 163 rows kept out of the prompt — issue
        # #1554 holds that reading and its numbers). *Which* part should survive was
        # that issue's open decision and is now taken (issue #1676; the constant above
        # states it): the head and the tail are kept and the **middle** is dropped, so
        # the sentence below names the middle as what is missing. The reading above it
        # (`over`) is the dropped middle alone — measured from the two slices, not from
        # the budget — so the notice's number and the slices cannot disagree.
        return head + (
            f"\n… [truncated {over} chars — this index exceeds the embed cap; the head "
            "and the tail are kept and the middle is dropped, so the oldest rows are "
            f"missing from this point on; the whole file, this text included, is {path} "
            "— readable via the read tool]\n"
            + tail
        )

    def _collect_memory_data(self, session: Session) -> dict[str, Any] | None:
        """Read memory indexes, return structured data for template."""
        data: dict[str, Any] = {"has_memories": False}

        agent_dir = session.agent.memory_dir
        pindex_path = agent_dir / MEMORY_INDEX_NAME
        if pindex_path.exists():
            data["agent_memory_index"] = self._index_for_prompt(pindex_path)
            data["agent_memory_dir"] = str(agent_dir / MEMORY_REF_DIRNAME)
            data["agent_memory_index_path"] = str(pindex_path)
            data["has_memories"] = True

        smem_dir = session.memory_dir
        sindex_path = smem_dir / MEMORY_INDEX_NAME
        if sindex_path.exists():
            data["session_memory_index"] = self._index_for_prompt(sindex_path)
            data["session_memory_dir"] = str(smem_dir / MEMORY_REF_DIRNAME)
            data["session_memory_index_path"] = str(sindex_path)
            data["has_memories"] = True

        return data if data["has_memories"] else None

    def _index_for_prompt(self, path) -> str:
        """One index as the prompt carries it, or a notice that it could not be read.

        `_cap_memory_index` reads the file and lets whatever the read raises
        through — right for a pure function, wrong at this call site. The raise
        lands in `_build_system_prompt`, which `_run_tool_loop` calls on the first
        line of a `create_task` nobody awaits: the turn dies before its first LLM
        request, nothing is streamed to the client, and the daemon's stderr is
        discarded. It is also **sticky** — the same file is re-read on every
        request, so the session answers nothing at all until the file is repaired
        by hand.

        Measured 2026-09-24: a `MEMORY.md` that is not valid UTF-8 raises
        `UnicodeDecodeError` out of `_cap_memory_index`, and a file that goes away
        between the caller's `exists()` and the read raises `FileNotFoundError`.
        The first needs no hand-made file: `MemoryIndex.save` writes with
        `path.write_text` (truncate, then write), so a reader in another process —
        a shell child of a second session, an editor, a second instance — can
        observe a partially written index, and a cut inside a multi-byte character
        *is* a decode error. Measured on a 200-KB CJK index, the shape every index
        on this host has: **37 of 121** reads raised while the file was being
        rewritten.

        The two sibling readers in this module already answer this question the
        same way — `_collect_agent_context` catches `(OSError, UnicodeDecodeError)`
        per context file, and the file-preview handler answers `UnicodeDecodeError`
        with a `binary` flag — so this was the one reader of a comparable file with
        no answer, on the path where a raise costs everything.

        A notice rather than dropping the section, because the prompt is the only
        channel that reaches the agent on every request: the section stays present,
        names the file and the reason, and the rows are still readable with the
        `read` tool once the file is repaired. The notice carries no leading `…`,
        which in `_cap_memory_index`'s notice means "text was dropped here": here
        nothing was cut, the whole index was replaced, and the two must not read
        alike.
        """
        try:
            return self._cap_memory_index(path)
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("memory index could not be read: %s", path, exc_info=True)
            return _unreadable_index_notice(path, exc, where="this prompt")

    def _index_for_frame(self, path) -> str:
        """One index as a client frame carries it, or a notice that it could not be read.

        The `memories_list` frame's `index` field is the third carrier of a memory
        index, and it was the last one with no answer to a file it cannot read: it
        read with a bare `read_text`, so `UnicodeDecodeError` left the handler.

        What a raise costs here is not the frame. `_handle_client` awaits
        `_process_message` inside its message loop, and that loop's `except Exception`
        ends the loop — whose `finally` cancels the session's running tool task. So a
        torn read of one `MEMORY.md` did not fail a request; it **dropped the client
        and cancelled the turn it was watching**. Measured 2026-09-24 through this
        dispatch, a 200-KB CJK index under a concurrent rewrite: 29 of 120
        `list_memories` requests raised.

        The frame keeps its rows either way — `store.list()` already tolerates a file
        it cannot parse, per file — so the notice replaces only the index text, which
        is what the field is for. Same sentence as the prompt's: one condition, one
        wording, with the carrier named as the only part that differs.
        """
        try:
            if not path.exists():
                return ""
            # Same condition, same answer as an index that cannot be decoded: the
            # frame keeps its rows and the `index` field carries the notice.
            _refuse_non_regular_file(path)
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("memory index could not be read: %s", path, exc_info=True)
            return _unreadable_index_notice(path, exc, where="this listing")

    def _collect_history_data(self, session: Session) -> dict[str, str]:
        """Return structured session/history data for template."""
        return {
            "id": session.session_id,
            "dir_path": str(session.dir_path),
            "date_str": datetime.now().strftime("%y%m%d"),
        }

    async def _refuse_an_unsafe_session_id(
        self, ws, msg_type: str, session_id: object
    ) -> bool:
        """Refuse a client-supplied session id that is not one path component.

        True means the id was refused and the client has been told, so the caller stops.

        A session id arrives in a client message and lands on a path in half the handlers
        below: `_get_or_create_session` (eleven callers) writes it, the resume reader and
        the two memory readers open it, and `delete_session` hands the resolved path to
        `shutil.rmtree`. Measured 2026-10-21: `Session.delete("../..", cwd)` walked
        `cwd/.emrg/sessions/../..` and left the agent tree empty.

        **Two dispatchers, not one.** `_handle_client` intercepts `{"type": "task"}`
        itself and never reaches `_process_message`, so a check placed only in the latter
        left the one message type that *creates* a session directory unguarded — measured
        on this branch before the fix: a `task` carrying `../../../evil` created a
        directory one level above the agent root and started its turn, telling the
        client nothing. Both call sites ask this method, so the rule has one writer even
        though it has two doors.

        The sentence the client reads is `session_id_refusal_reason`'s, because the rules
        are not all about shape: a reserved device name (`con`, `nul`, `com1`, with or
        without an extension) is one path component and names no directory on Windows,
        and a name ending in a space or a dot names a different directory than it says.
        """
        if not session_id or is_safe_session_id(session_id):
            return False
        # The reason, not a fixed sentence: `a session id is one path component` is true of
        # a path escape and false of a device name, which is exactly one component and
        # still names no directory (issue #2598).
        reason = session_id_refusal_reason(session_id)
        logger.warning(
            "refused a %r message carrying session id %r: %s",
            msg_type, session_id, reason,
        )
        await self._send(ws, {
            "error": f"invalid session id: {session_id!r} ({reason})",
        })
        return True

    async def _process_message(
        self, msg: dict, ws
    ) -> None:
        """Process a single message and send responses."""
        msg_type = msg.get("type", "")

        # Every message type dispatched below takes its session id from this message and
        # most of them paste it onto `<cwd>/.emrg/sessions/`. Checked here, before any
        # handler builds a path; `{"type": "task"}` is checked in `_handle_client`,
        # which never reaches this method.
        if await self._refuse_an_unsafe_session_id(ws, msg_type, msg.get("session_id")):
            return

        if msg_type == "ping":
            elapsed = int(
                (datetime.now() - self.start_time).total_seconds()
            )
            pong = ServerPong(
                identity={
                    "instance_id": self.identity.instance_id,
                    "host_name": self.identity.host_name,
                    "fork_source": self.identity.fork_source,
                    "branch_id": self.identity.branch_id,
                },
                uptime_seconds=max(0, elapsed),
                evolution_count=self._evolution_count(),
            )
            await self._send(ws, {
                "type": "pong",
                "identity": pong.identity,
                "uptime_seconds": pong.uptime_seconds,
                "evolution_count": pong.evolution_count,
                "started_at": self.start_time.isoformat(),
                "pid": os.getpid(),
                "model": self.llm.config.model,
                # The *effective* image capability, not the profile's declaration
                # (rant 2026-09-17T16:53:02). It is the value the daemon acts on
                # — resolved by the entry-key → top-level-default priority and
                # moved by every `/model` switch and every `[llm] vision` reload —
                # so a client can show it instead of the file's static value.
                # `model_set` already carries it; sending it here too is what makes
                # it visible to a client that merely connected and has not switched
                # yet. The *source* stays a property of the switch: it is reported
                # where the resolution happens, not as a running-state fact.
                "vision": self.llm.config.vision,
                # Rant 2026-08-20T18:30:57 + 2026-08-21T14:38:27：current_version =
                # 本进程实际运行版本（启动时读入内存，进程生命周期内不变）；
                # installed_version = 磁盘实时安装版本（升级 agent 可能已更新）。
                # GUI 对比二者：有差异 = 已装新版本但未重启 daemon → 弹横幅。
                # previous-version.txt 不再参与判断（14:38:27 重构）。
                "current_version": self._run_version,
                "installed_version": self._current_installed_version(),
                # The newest published release, as last read on demand (issue #3212).
                # Three versions are in play and they are three different numbers:
                # `current_version` is what this process runs, `installed_version` is what
                # is on disk, and this is what exists upstream. Showing one in place of
                # another is claiming a comparison nobody made. Absent means the question
                # has not been asked in this daemon's life, which is not "current".
                "latest_release": self._latest_release_reading(),
            })
            return

        elif msg_type == "init_auto_evolve":
            cwd = msg.get("cwd", "")
            if cwd:
                # Registering here is deliberate and is not the message hook returning
                # by another door: auto-evolve is a host asking for a directory to be
                # worked in, and the task it creates must name the row's own name —
                # `src` and `src-2` are two directories, and the basename is only the
                # first one's name.
                _row = self._register_agent(Path(cwd))
                # Create a task entry in tasks.yml — through task_create, because the
                # legacy `create_task` was a second, unvalidated path to the same file
                # (rant 2026-09-28T09:54:10, D8). Enabling auto-evolve twice is a
                # no-op rather than an error: the intent is already satisfied.
                name = _row.get("name") or os.path.basename(cwd.rstrip("/"))
                if self._scheduler:
                    ok, res = self._scheduler.task_create(
                        name=name, task_type="evolution",
                        agent=name, interval=600,
                    )
                    if ok:
                        self._scheduler.reconcile()
                    elif "already exists" not in str(res):
                        await self._send(ws, {"ok": False, "error": str(res)})
                        return
                await self._send(ws, {
                    "ok": True,
                    "message": f"auto_evolve enabled for {cwd}",
                })
            else:
                await self._send(ws, {
                    "ok": False,
                    "error": "init_auto_evolve requires cwd",
                })
            return

        elif msg_type == "list_tasks":
            if self._scheduler:
                tasks = self._scheduler.list_tasks()
            else:
                tasks = []
            await self._send(ws, {
                "type": "tasks_list",
                "tasks": tasks,
                # The floor the daemon itself refuses below, reported rather than
                # restated: the renderer used to carry its own copy of this number in
                # two comparisons and two sentences, which drifts silently the moment
                # the daemon's changes (issue #2490). One producer, one value.
                "min_interval": MIN_INTERVAL,
            })

        elif msg_type == "list_scheduled":
            # 宿主 2027-01-01：「定时消息」要有地方查看。面板问的是**整台机器**的记录文件，
            # 而给模型用的 `list_scheduled` 工具按一条会话地址答（那是模型的问题，不是宿主的）。
            await self._send(ws, {
                "type": "scheduled_list",
                "schedules": self._scheduled_rows(),
            })

        elif msg_type == "cancel_scheduled":
            schedule_id = str(msg.get("schedule_id") or "").strip()
            if not schedule_id:
                await self._send(ws, {
                    "type": "scheduled_cancel_result",
                    "ok": False,
                    "error": "cancel_scheduled requires schedule_id",
                })
                return
            try:
                removed = scheduled_messages.cancel_record(schedule_id)
            except (scheduled_messages.ScheduleError, OSError) as exc:
                await self._send(ws, {
                    "type": "scheduled_cancel_result",
                    "ok": False,
                    "error": str(exc),
                })
                return
            if not removed:
                await self._send(ws, {
                    "type": "scheduled_cancel_result",
                    "ok": False,
                    "error": f"no scheduled message has the schedule_id {schedule_id!r}",
                })
                return
            logger.info("scheduled message cancelled from a client: %s", schedule_id)
            await self._send(ws, {
                "type": "scheduled_cancel_result",
                "ok": True,
                "schedule_id": schedule_id,
            })

        elif msg_type == "trigger_task":
            name = msg.get("name", "").strip()
            if not name:
                await self._send(ws, {
                    "type": "trigger_result",
                    "error": "trigger_task requires task name",
                })
                return
            if self._scheduler:
                result = self._scheduler.trigger_task(name)
                if result is None:
                    await self._send(ws, {
                        "type": "trigger_result",
                        "error": f"task '{name}' not found",
                    })
                else:
                    await self._send(ws, {
                        "type": "trigger_result",
                        **result,
                    })
            else:
                await self._send(ws, {
                    "type": "trigger_result",
                    "error": "scheduler not running",
                })

        elif msg_type == "task_create":
            # rant 2026-08-12T18:23:15 P2 — task CRUD with hot reload
            if not self._scheduler:
                await self._send(ws, {"type": "task_result", "error": "scheduler not running"})
                return
            ok, res = self._scheduler.task_create(
                name=msg.get("name", "").strip(),
                task_type=msg.get("task_type", "").strip(),
                agent=msg.get("agent", "").strip(),
                interval=msg.get("interval"),
                enabled=msg.get("enabled", True),
                repo=msg.get("repo"),
                description=msg.get("description"),
                sandbox=msg.get("sandbox"),
                schedule=msg.get("schedule"),
                when=msg.get("when"),
            )
            if not ok:
                await self._send(ws, {"type": "task_result", "error": res})
                return
            # The write is the whole change (rant 2026-09-28T09:54:10): it touched no
            # handler, so there is nothing to undo or rebuild. `reconcile` only starts
            # what is missing — the reconcile loop would get there within
            # TABLE_POLL_SECONDS anyway; this just makes a new task start now.
            started = self._scheduler.reconcile()
            await self._send(ws, {"type": "task_result", "ok": True, "task": res, "started": started})

        elif msg_type == "task_update":
            if not self._scheduler:
                await self._send(ws, {"type": "task_result", "error": "scheduler not running"})
                return
            # This list is the wire's whole vocabulary: a key it omits is a field a
            # client cannot edit, whatever the scheduler supports — which is how
            # `schedule` was once silently dropped (#2490). `when` is here for the same
            # reason `schedule` is (issue #2592), and a key the message omits still
            # leaves that field alone.
            fields = {k: msg[k] for k in ("task_type", "agent", "interval", "enabled", "repo", "description", "sandbox", "schedule", "when") if k in msg}
            if "task_type" in fields:
                fields["type"] = fields.pop("task_type")
            ok, res = self._scheduler.task_update(msg.get("name", "").strip(), **fields)
            if not ok:
                await self._send(ws, {"type": "task_result", "error": res})
                return
            # The write is the whole change (rant 2026-09-28T09:54:10): it touched no
            # handler, so there is nothing to undo or rebuild. `reconcile` only starts
            # what is missing — the reconcile loop would get there within
            # TABLE_POLL_SECONDS anyway; this just makes a new task start now.
            started = self._scheduler.reconcile()
            await self._send(ws, {"type": "task_result", "ok": True, "task": res, "started": started})

        elif msg_type == "task_delete":
            if not self._scheduler:
                await self._send(ws, {"type": "task_result", "error": "scheduler not running"})
                return
            ok, err = self._scheduler.task_delete(msg.get("name", "").strip())
            if not ok:
                await self._send(ws, {"type": "task_result", "error": err})
                return
            started = self._scheduler.reconcile()
            await self._send(ws, {"type": "task_result", "ok": True, "started": started})

        elif msg_type == "task_template_list":
            if not self._scheduler:
                await self._send(ws, {"type": "templates_list", "templates": []})
                return
            await self._send(ws, {
                "type": "templates_list",
                "templates": self._scheduler.list_templates(),
            })

        elif msg_type == "task_template_create":
            if not self._scheduler:
                await self._send(ws, {"type": "template_result", "error": "scheduler not running"})
                return
            ok, err = self._scheduler.template_create(
                msg.get("name", "").strip(), msg.get("prompt", "")
            )
            await self._send(ws, {"type": "template_result", "ok": ok, **({"error": err} if not ok else {})})

        elif msg_type == "task_template_update":
            if not self._scheduler:
                await self._send(ws, {"type": "template_result", "error": "scheduler not running"})
                return
            ok, err = self._scheduler.template_update(
                msg.get("name", "").strip(), msg.get("prompt", "")
            )
            await self._send(ws, {"type": "template_result", "ok": ok, **({"error": err} if not ok else {})})

        elif msg_type == "task_template_delete":
            if not self._scheduler:
                await self._send(ws, {"type": "template_result", "error": "scheduler not running"})
                return
            ok, err = self._scheduler.template_delete(msg.get("name", "").strip())
            await self._send(ws, {"type": "template_result", "ok": ok, **({"error": err} if not ok else {})})

        elif msg_type == "compact":
            cwd = msg.get("cwd", "")
            session_id = msg.get("session_id", "")

            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "compact_result",
                    "error": "compact requires session_id and cwd",
                })
                return

            session = self._get_or_create_session(session_id, Path(cwd))
            await self._handle_compact(session, ws)

        elif msg_type == "list_sessions":
            cwd = msg.get("cwd", "")
            if not cwd:
                await self._send(ws, {
                    "type": "sessions_list",
                    "error": "list_sessions requires cwd",
                })
                return
            await self._handle_list_sessions(Path(cwd), ws)

        elif msg_type == "list_machines":
            # Every machine of this account: who is connected right now (the relay's own
            # roster — being on it is what "online" means), and every machine that has ever
            # logged in (the service's list, where a name lives and where a machine that is
            # off still appears). The service is asked here; an install with no key file
            # answers from the roster and `linked: false` rather than failing.
            roster = {
                str(m.get("machine_id")): m
                for m in (self._relay.machines if self._relay is not None else [])
                if isinstance(m, dict) and m.get("machine_id")
            }
            own = self._relay._machine_id if self._relay is not None else ""
            known = await asyncio.to_thread(config_service.command_list_machines)
            rows: list[dict] = []
            seen: set[str] = set()
            for row in known.get("machines") or []:
                if not isinstance(row, dict):
                    continue
                machine_id = str(row.get("machine_id") or "")
                if not machine_id:
                    continue
                seen.add(machine_id)
                live = roster.get(machine_id) or {}
                listing = live.get("listing") if isinstance(live, dict) else None
                rows.append({
                    "machine_id": machine_id,
                    "name": str(row.get("name") or ""),
                    "online": bool(live) or row.get("online") is True,
                    # `listing` and `seen_seconds_ago` are the relay's own row, carried
                    # through for the CLI printer and for the session count: one shape for
                    # both readers rather than two spellings of "what this machine holds".
                    "listing": listing if isinstance(listing, dict) else None,
                    "seen_seconds_ago": live.get("seen_seconds_ago", 0)
                    if isinstance(live, dict) else None,
                    "sessions": len((listing or {}).get("sessions") or [])
                    if isinstance(listing, dict) else 0,
                    "this_machine": machine_id == own,
                })
            for machine_id, live in roster.items():
                if machine_id in seen:
                    continue
                listing = live.get("listing")
                rows.append({
                    "machine_id": machine_id,
                    "name": "",
                    "online": True,
                    "listing": listing if isinstance(listing, dict) else None,
                    "seen_seconds_ago": live.get("seen_seconds_ago", 0)
                    if isinstance(live, dict) else None,
                    "sessions": len((listing or {}).get("sessions") or [])
                    if isinstance(listing, dict) else 0,
                    "this_machine": machine_id == own,
                })
            await self._send(ws, {
                "type": "machines",
                "machines": rows,
                "linked": self._relay is not None,
                "error": known.get("error"),
            })

        elif msg_type == "rename_machine":
            result = await asyncio.to_thread(
                config_service.command_rename_machine,
                msg.get("machine_id", ""),
                msg.get("name", ""),
            )
            _log_config_command("rename_machine", result)
            await self._send(ws, {"type": "machine_renamed", **result})

        elif msg_type == "delete_machine":
            result = await asyncio.to_thread(
                config_service.command_delete_machine, msg.get("machine_id", "")
            )
            _log_config_command("delete_machine", result)
            await self._send(ws, {"type": "machine_deleted", **result})
            if result.get("ok") and str(msg.get("machine_id") or "") == (
                self._relay._machine_id if self._relay is not None else ""
            ):
                # This machine just revoked its own token: the link has nothing left to
                # carry, and leaving it up would keep the roster naming a dead key.
                await self._stop_relay_link()

        elif msg_type == "list_all_sessions":
            # issue #2978: no `cwd` argument on purpose -- the register is the subject,
            # so there is no directory a caller could name to narrow it, and none it
            # could forget to name.
            await self._handle_list_all_sessions(ws)

        elif msg_type == "check_update":
            # The host asking whether a newer release exists (issue #3212). Answered
            # **independently of `[update] enabled`**: that switch governs whether this
            # daemon installs a release by itself, never whether the host may know one
            # exists — and the host who turned it off is the one with no other way to ask.
            await self._handle_check_update(ws, msg.get("force") is True)

        elif msg_type == "usage_window":
            # Rant 2026-11-19T09:31:00: the host-wide last-24-hours totals. The window is
            # still the subject — no `cwd`, and the machine's three segments answer every
            # caller identically whichever session it happens to have open.
            #
            # Rant 2026-11-20T12:22:49 adds a second reading beside that one, never in
            # place of it: `session_id` asks for the same three segments narrowed to one
            # conversation, and a message that names none gets `None` for those three
            # rather than the machine's figures under a session's name (issue #3072).
            # Rant 2026-11-20T17:30:50 asks for the window ranked by segment, which needs
            # each session's three segments and its call count beside the machine totals.
            # `reading` answers both from one pass of the file; asking `window` twice would
            # read the same 2 MB twice per poll and could straddle an append, leaving a
            # breakdown that does not add up to the total printed next to it.
            await self._send(ws, {
                "type": "usage_window",
                **self._usage_ledger.reading(session_id=msg.get("session_id")),
            })

        elif msg_type == "resolve_session_cwd":
            session_id = msg.get("session_id", "")
            if not session_id:
                await self._send(ws, {
                    "type": "session_cwd_result",
                    "error": "resolve_session_cwd requires session_id",
                })
                return
            await self._handle_resolve_session_cwd(session_id, msg.get("cwd", ""), ws)

        elif msg_type in session_terminal.COMMAND_TYPES:
            # Session terminals (docs/20261225-终端.html). They never move this
            # connection's session subscription: the subscriber table is the terminal's own.
            await session_terminal.handle(self, msg_type, msg, ws)

        elif msg_type == "session_roots":
            session_id = msg.get("session_id", "")
            if not session_id:
                await self._send(ws, {
                    "type": "session_roots",
                    "error": "session_roots requires session_id",
                })
                return
            await self._handle_session_roots(session_id, ws)

        elif msg_type == "resume_session":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "resume_result",
                    "error": "resume_session requires session_id and cwd",
                })
                return
            await self._handle_resume_session(session_id, Path(cwd), ws)

        elif msg_type == "rename_session":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            title = msg.get("title", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "rename_result",
                    "error": "rename requires session_id and cwd",
                })
                return

            session = self._get_or_create_session(session_id, Path(cwd))
            if not title:
                # Auto-generate title via LLM
                title = await self._generate_session_title(session)
            session.rename(title)
            await self._send(ws, {
                "type": "rename_result",
                "session_id": session_id,
                "title": title,
            })

        elif msg_type == "list_memories":
            scope = msg.get("scope", "agent")
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")

            if scope == "session" and (not session_id or not cwd):
                await self._send(ws, {
                    "type": "memories_list",
                    "error": "session scope requires session_id and cwd",
                })
                return

            await self._handle_list_memories(scope, session_id, cwd, ws)

        elif msg_type == "read_memory":
            scope = msg.get("scope", "agent")
            memory_id = msg.get("memory_id", "")
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")

            if not memory_id:
                await self._send(ws, {
                    "type": "memory_content",
                    "error": "read_memory requires memory_id",
                })
                return

            if scope == "session" and (not session_id or not cwd):
                await self._send(ws, {
                    "type": "memory_content",
                    "error": "session scope requires session_id and cwd",
                })
                return

            await self._handle_read_memory(scope, memory_id, session_id, cwd, ws)

        elif msg_type == "list_files":
            # GUI right-panel workspace file browser (rant 2026-08-11T12:20:35 P1.1)
            path_str = msg.get("path", "")
            if not path_str:
                await self._send(ws, {
                    "type": "files_list",
                    "error": "list_files requires path",
                })
                return
            await self._handle_list_files(path_str, ws)

        elif msg_type == "read_file":
            # GUI right-panel file viewer (rant 2026-08-11T12:20:35 P1.1)
            path_str = msg.get("path", "")
            if not path_str:
                await self._send(ws, {
                    "type": "file_content",
                    "error": "read_file requires path",
                })
                return
            await self._handle_read_file(
                path_str,
                msg.get("start_line"),
                msg.get("line_limit"),
                ws,
            )

        elif msg_type == "read_file_bytes":
            # Host, 2026-12-18: the complete bytes of one file for the document preview
            # (PDF, workbook, Word/PowerPoint). `read_file` pages text; a document's own
            # parser needs the whole file, so this is the byte reader beside it.
            path_str = msg.get("path", "")
            if not path_str:
                await self._send(ws, {
                    "type": "file_bytes",
                    "error": "read_file_bytes requires path",
                })
                return
            await self._handle_read_file_bytes(
                path_str, ws, int(msg.get("offset") or 0), msg.get("length")
            )

        elif msg_type == "convert_office":
            # Host, 2026-12-18: Word / PowerPoint are converted to PDF on the machine that
            # owns the file, and the same PDF preview renders the result.
            path_str = msg.get("path", "")
            if not path_str:
                await self._send(ws, {
                    "type": "office_pdf",
                    "error": "convert_office requires path",
                })
                return
            await self._handle_convert_office(
                path_str, ws, int(msg.get("offset") or 0), msg.get("length")
            )

        elif msg_type == "stat_file":
            # The editor's external-change probe (rant 2026-11-20T18:01:52): mtime and
            # size, never the content — a probe runs on focus and on tab activation, and
            # asking "did it move" by reading the whole file would cost the file each time.
            path_str = msg.get("path", "")
            if not path_str:
                await self._send(ws, {
                    "type": "file_stat",
                    "error": "stat_file requires path",
                })
                return
            await self._handle_stat_file(path_str, ws)

        elif msg_type == "write_file":
            # Saving the editor's buffer back to its file (rant 2026-11-20T18:01:52).
            path_str = msg.get("path", "")
            content = msg.get("content")
            if not path_str or not isinstance(content, str):
                await self._send(ws, {
                    "type": "file_written",
                    "error": "write_file requires path and a string content",
                })
                return
            await self._handle_write_file(
                path_str,
                content,
                msg.get("session_id") or "",
                msg.get("cwd") or "",
                ws,
            )

        elif msg_type == "save_image":
            # A pasted image, stored where the session lives (host report, 2026-12-15):
            # the client pastes on its own machine, but the daemon that reads the file
            # for the turn is the one that owns the conversation.
            await self._handle_save_image(msg, ws)

        elif msg_type == "save_attachment":
            # Host, 2026-12-16: a file dropped into a remote session must land on the
            # machine that owns the conversation — the turn reads the path there.
            await self._handle_save_attachment(msg, ws)

        elif msg_type == "read_image":
            # The bytes of an image the session itself holds, for a client that
            # displays a message recorded on another machine (host report, 2026-12-15).
            await self._handle_read_image(msg, ws)

        elif msg_type == "rant":
            # Store user rant/feedback for evolution analysis
            rant_message = msg.get("message", "").strip()
            if not rant_message:
                await self._send(ws, {"error": "rant requires a message"})
                return

            # Optional agent targeting (multi-agent support)
            agent = msg.get("agent", "").strip()

            # Shared write logic (rant 2026-08-17T11:51:59): daemon ``rant``
            # command and the submit_rant tool use the same append_rant, so
            # the file format / sort / daemon-authoritative timestamp stay
            # consistent no matter which path recorded the rant.
            count = append_rant(self._rants_log, rant_message, agent)

            logger.info("rant recorded (%d total)%s: %s",
                count, f" agent={agent}" if agent else "", redact_prefix(rant_message, 100))
            # The type is not decoration (issue #3103): a client that waits for this
            # answer pairs frames *by name* (`sendCommandAndWait` / `RESPONSE_TYPES`), so
            # a typeless frame reaches no waiter and the GUI reported a recorded rant as
            # a 5 s failure. `ok` and `count` are unchanged.
            await self._send(ws, {"type": "rant_recorded", "ok": True, "count": count})

        elif msg_type == "list_rants":
            # Rant panel (rant 2026-08-13T14:10:14 P4): read ~/.emrg/global/rants.jsonl,
            # optional status filter (pending/in_progress/completed/"" = all).
            #
            # The store's own reader, not a second copy of it. This branch used to open
            # the path itself behind `self._rants_log.exists()` — which is true for a
            # FIFO, a socket and a device node, on every one of which the `open` blocks
            # until a peer appears and **raises nothing**, so the `except OSError` below
            # was never reached and the panel could never be answered again
            # (issue #2097, found by sweeping the *predicate* rather than the previous
            # cycle's file list). `_read_rants` refuses a subject of another kind by name
            # — `NotARegularFile` is an `OSError`, so that failure still takes the branch
            # this frame has always had for a read it cannot do.
            #
            # The copy was also a second *behaviour*, not only a second guard: it
            # appended whatever `json.loads` returned, so a legacy array row or a bare
            # scalar reached `r.get(...)` and raised `AttributeError` — the format drift
            # of 2026-08-18 has a live crash path here, which the store's
            # `_normalize_rant` has always converted or skipped.
            try:
                filter_status = str(msg.get("status", "") or "").strip()
                rants = list_rants(self._rants_log, status=filter_status or None)
                # 时间倒序（最新在前，面板列表惯例）
                rants.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
                await self._send(ws, {
                    "type": "rants_list",
                    "rants": rants,
                })
            except OSError as e:
                logger.exception("list_rants: failed to read %s", self._rants_log)
                await self._send(ws, {"type": "rants_list", "rants": [], "error": str(e)})

        elif msg_type == "delete_rant":
            # Removing a row from the ledger (issue #2959 item 7). The GUI's rant panel
            # offers the same in-row confirmation its agent and task rows do, so the
            # operation has to exist here — a client-side filter would hide the row
            # until the next refresh and then show it again.
            #
            # `ok` is the store's own answer, not "the call returned": a timestamp that
            # matched no row comes back as `ok: false` with the notice, so a client can
            # say so instead of pretending the row went away.
            timestamp = str(msg.get("timestamp", "") or "").strip()
            if not timestamp:
                await self._send(ws, {"type": "rant_deleted", "ok": False,
                                      "notice": "missing timestamp"})
            else:
                try:
                    ok, notice = delete_rant(self._rants_log, timestamp)
                except OSError as e:
                    logger.exception("delete_rant: failed to rewrite %s", self._rants_log)
                    ok, notice = False, str(e)
                if ok:
                    logger.info("rant deleted: %s", timestamp)
                await self._send(ws, {"type": "rant_deleted", "ok": ok,
                                      "notice": notice, "timestamp": timestamp})

        elif msg_type == "list_skills":
            # The session's own skills *and* the declarations a name collision displaced
            # (issue #2569, criterion 2). This is the one reader both clients share: the
            # GUI asked its own question in JavaScript until this existed, scanning two
            # hard-coded roots and showing a collision twice.
            #
            # `cwd` is the **session's** directory when the request has one, because the
            # loader resolves it to the nearest ancestor carrying `.git` (`_agent_root`) —
            # the same resolution the prompt path uses. It is absent only for a caller
            # with no session at all, and then the loader's own documented fallback
            # applies; what must not happen at either end is a *default root* standing in
            # for the session's, which is the mismatch #2563 removed from the prompt path.
            await self._handle_list_skills(msg.get("cwd") or "", ws)

        elif msg_type == "skills_available":
            # Installable-skills catalog (rant 2026-08-08T10:14:29): list
            # catalog skills with installed/managed status.
            entries = load_catalog_skills()
            # Live, not a snapshot: the question is whether a skill is on disk *now*,
            # which is the same reason the prompt reads them live. This frame carries
            # no cwd, so the agent half is the daemon's own directory — the catalog
            # installs into the user root, which is read either way.
            installed = {s.name for s in load_skills()}
            result = [
                {
                    "name": e.get("name", ""),
                    "description": e.get("description", ""),
                    "installed": e.get("name", "") in installed,
                    "managed": skill_is_managed(e.get("name", "")),
                }
                for e in entries
            ]
            await self._send(ws, {"type": "skills_available_result", "skills": result})

        elif msg_type == "skills_install":
            # /skills install <name> — host-confirmed CLI install, then
            # self-publish skill files into ~/.emrg/skills/.
            from emrg.skills.installer import install_skill

            name = msg.get("name", "").strip()
            confirmed = bool(msg.get("confirmed", False))
            if not name:
                await self._send(ws, {
                    "type": "skills_install_result",
                    "error": "skills_install requires a skill name",
                })
                return
            result = await install_skill(name, confirmed=confirmed)
            # No reload step: the prompt reads the skills live, so the file this just
            # wrote is what the next system-prompt build sees.
            await self._send(ws, {"type": "skills_install_result", "name": name, **result})

        elif msg_type == "skills_update":
            # /skills update — refresh managed skills to latest releases.
            from emrg.skills.installer import update_managed_skills

            result = await update_managed_skills()
            await self._send(ws, {"type": "skills_update_result", **result})

        elif msg_type == "list_models":
            await self._handle_list_models(
                ws, str(msg.get("session_id") or ""), str(msg.get("cwd") or ""),
            )

        elif msg_type == "get_mcp":
            await self._handle_get_mcp(ws)

        elif msg_type == "set_mcp":
            await self._handle_set_mcp(msg, ws)

        elif msg_type == "set_session_mcp":
            await self._handle_set_session_mcp(
                str(msg.get("session_id") or ""),
                str(msg.get("cwd") or ""),
                msg.get("servers") if "servers" in msg else None,
                ws,
                servers_given=("servers" in msg),
            )

        elif msg_type == "set_model":
            model_name = msg.get("model", "").strip()
            scoped_session = str(msg.get("session_id") or "").strip()
            # An empty name is a refusal for the daemon's model and the whole point
            # of a session's: it means "follow the global model again".
            if not model_name and not scoped_session:
                await self._send(ws, {
                    "type": "model_set",
                    "error": "set_model requires model name",
                })
                return
            await self._handle_set_model(
                model_name, ws, scoped_session, str(msg.get("cwd") or ""),
            )

        elif msg_type == "deliver":
            await self._handle_deliver(msg, ws)

        elif msg_type == "set_sandbox":
            await self._handle_set_sandbox(
                msg.get("session_id", ""),
                msg.get("cwd", ""),
                msg.get("mode", ""),
                ws,
            )

        elif msg_type == "set_sandbox_roots":
            await self._handle_set_sandbox_roots(
                msg.get("session_id", ""),
                msg.get("cwd", ""),
                msg.get("op", ""),
                msg.get("path", ""),
                ws,
                msg.get("kind") or None,
            )

        elif msg_type == "list_agents":
            await self._handle_list_agents(ws)

        elif msg_type == "remove_agent":
            # P1 GUI multi-session (rant 2026-08-10T15:07:19): drop a
            # agents.yml entry by name (disk session data preserved).
            name = msg.get("name", "").strip()
            if not name:
                await self._send(ws, {
                    "type": "agent_removed",
                    "removed": False,
                    "error": "remove_agent requires name",
                })
                return
            await self._handle_remove_agent(name, ws)

        elif msg_type == "evolution_summary":
            # WorkBuddy P3 (rant 21:35): self-evolution visibility.
            # count + the most recent N cycle records, read from the durable store
            # (`<logs>/task-runs/<task>.jsonl`) through the one derivation of it
            # (`emrg.server.scheduler.read_task_run_records`).
            # This walked `<logs>/evolution-*.json` until 2026-10-13
            # (`cyc20261013-080459`), a directory whose writer had been removed with the
            # store it belonged to: the newest record it could show was from 2026-08-23,
            # so every cycle since was missing from the list. Its entries are the store's
            # own fields (`work` / `tool_count` / `recommend_slowdown`) rather than the
            # dead store's `impact` / `operations`, which no live writer produces.
            # No `except` around the read: a store file that is missing, torn or not a
            # regular file is answered by the reader itself, so this frame cannot be
            # lost to one — which is what the handler that used to sit here did.
            limit = msg.get("limit", 5)
            try:
                limit = max(1, min(int(limit), 20))
            except (TypeError, ValueError):
                limit = 5
            records = [
                record
                for path in task_run_files(config_dir() / "logs" / "task-runs")
                for record in read_task_run_records(path)
                if record.get("timestamp")
            ]
            records.sort(key=lambda r: str(r.get("timestamp")), reverse=True)
            recent = [
                {
                    "timestamp": r.get("timestamp", ""),
                    "task": r.get("task", ""),
                    "work": r.get("work", ""),
                    "tool_count": r.get("tool_count", 0),
                    "recommend_slowdown": bool(r.get("recommend_slowdown")),
                }
                for r in records[:limit]
            ]
            await self._send(ws, {
                "type": "evolution_summary",
                "count": self._evolution_count(),
                "recent": recent,
            })

        elif msg_type == "github_status":
            # Windows GCM rant (2026-08-07T10:17:27): GUI queries whether
            # GitHub auth is configured so it can show a connect banner only
            # when evolution actually needs GitHub.
            auth = await self._check_github_auth()
            await self._send(ws, {"type": "github_status", **auth})

        elif msg_type == "github_connect":
            # Windows GCM rant Stage 2: GUI PAT auth — gh auth login
            # --with-token + gh auth setup-git (git no longer touches GCM).
            token = msg.get("token", "")
            result = await self._github_connect(token)
            await self._send(ws, {"type": "github_connect_result", **result})

        elif msg_type == "github_disconnect":
            # Windows GCM rant Stage 2: GUI disconnect — gh auth logout.
            result = await self._github_disconnect()
            await self._send(ws, {"type": "github_disconnect_result", **result})

        elif msg_type == "github_connect_web":
            # Windows GCM rant Stage 2b: device-flow login — gh auth login
            # --web; the GUI shows the one-time code and polls github_status
            # until the host authorizes in the browser.
            result = await self._github_connect_web_start()
            await self._send(ws, {"type": "github_connect_web_result", **result})

        elif msg_type == "get_config":
            # issue #3277 item 2: the configuration the daemon would use, and which source
            # it came from. On a thread because the service call is a socket read with a
            # ten-second bound, and this loop serves every session on the machine.
            result = await asyncio.to_thread(config_service.command_get_config)
            _log_config_command("get_config", result)
            await self._send(ws, {"type": "get_config_result", **result})

        elif msg_type == "set_config":
            # The keys the caller names, and nothing else (design §07): `{set, unset,
            # profile}` travels, with no revision — the service refuses none and whoever
            # writes last wins.
            #
            # Read from the frame's own fields, because that is how a client spells them:
            # `daemon_client.js` `sendCommand` writes `{...params, type}`, so the three keys
            # are siblings of `type`, exactly as `put_profile`'s `name`/`body` and
            # `switch_profile`'s `name` are. Reading a nested `payload` object instead
            # answered every save `bad_request` while the daemon was otherwise healthy
            # (measured 2026-12-13 on a live install, v0.3.106: the settings page and the
            # API-key save both failed, and the test that covered this dispatch built the
            # frame the client never sends).
            result = await asyncio.to_thread(
                config_service.command_set_config,
                {key: msg[key] for key in ("set", "unset", "profile") if key in msg},
            )
            await self._send(ws, {"type": "set_config_result", **result})
            _log_config_command("set_config", result)
            if result.get("ok"):
                # The `rev` in the answer is the service confirming receipt. What this
                # daemon runs on is the text, so it is fetched again and applied now.
                await self._apply_active_profile()

        elif msg_type == "switch_profile":
            # Which profile *this machine* runs on. Only its own row moves, so two
            # machines pointed at different profiles keep them.
            result = await asyncio.to_thread(
                config_service.command_switch_profile, msg.get("name", "")
            )
            await self._send(ws, {"type": "switch_profile_result", **result})
            _log_config_command("switch_profile", result)
            if result.get("ok"):
                await self._apply_active_profile()

        elif msg_type == "put_profile":
            # A whole document: "new profile", and the migration that carries a
            # pre-service file up. The everyday settings save is `set_config`.
            result = await asyncio.to_thread(
                config_service.command_put_profile,
                msg.get("name", ""),
                msg.get("body", ""),
            )
            await self._send(ws, {"type": "put_profile_result", **result})
            _log_config_command("put_profile", result)

        elif msg_type == "delete_profile":
            result = await asyncio.to_thread(
                config_service.command_delete_profile, msg.get("name", "")
            )
            await self._send(ws, {"type": "delete_profile_result", **result})
            _log_config_command("delete_profile", result)

        elif msg_type == "login_start":
            result = await asyncio.to_thread(config_service.command_login_start)
            # 宿主 2026-12-13：一次登录走完全程，emrgd.log 与 emrg-gui.log 里都没有它的
            # 影子，于是「按了没反应」无从查起。设备码本身是凭据，一句都不进日志；进
            # 日志的是这次问到了什么。
            if result.get("ok"):
                logger.info(
                    "login_start → issued user_code=%s expires_in=%s",
                    result.get("user_code"),
                    result.get("expires_in"),
                )
            else:
                logger.warning("login_start → refused kind=%s", result.get("kind"))
            await self._send(ws, {"type": "login_start_result", **result})

        elif msg_type == "login_poll":
            # One poll per message: the client owns the timer, so it also owns cancelling.
            result = await asyncio.to_thread(
                config_service.command_login_poll, msg.get("device_code", "")
            )
            # 每一跳一行：`ok` 是 token 已经写进 key 文件，`pending` 是服务还在等浏览器
            # 里那一次确认。少了这一行，一次「按了没反应」的登录在 emrgd.log 里读不出
            # 任何东西。device_code 是凭据，绝不打印。
            if result.get("ok"):
                logger.info("login_poll → ok login=%s", result.get("login") or "(not given)")
            else:
                logger.info("login_poll → kind=%s", result.get("kind"))
            await self._send(ws, {"type": "login_poll_result", **result})
            if result.get("ok"):
                # A login is the moment a machine stops being unconfigured, so the profile
                # it selected is read and applied here rather than at a restart.
                await self._apply_active_profile()
                # The relay link is built from the key file too: a machine that logged in
                # while the daemon was already running joins the account's roster now
                # rather than at the next restart.
                self._start_relay_link()

        elif msg_type == "logout":
            result = await asyncio.to_thread(config_service.command_logout)
            _log_config_command("logout", result)
            await self._send(ws, {"type": "logout_result", **result})
            if result.get("ok"):
                await self._stop_relay_link()

        elif msg_type == "group_candidates":
            # 群成员从列表里挑，不让宿主手打地址（宿主 2027-01-02「成员应该支持选择才对」）。
            # 地址的四段只有 daemon 手里齐，所以名单与地址一起由它给出。
            await self._send(ws, {
                "type": "group_candidates",
                "candidates": await self._group_candidates(),
            })

        elif msg_type == "group_create":
            # 建群（宿主 2027-01-02「怎么新建 group?」）：与 `group` 工具的 create 同一个写者
            # （`config_service.command_create_group`），只是入口在 GUI。服务端建完把本账号的
            # 名册推给每台机器（apps `announce_groups`），这里等它落到本机的名册上再作答 ——
            # 客户端拿到 group_id 的那一刻，它接着重读的那份名册里已经有这一行。
            name = str(msg.get("name") or "")
            members = msg.get("members")
            out = await asyncio.to_thread(
                config_service.command_create_group,
                name,
                [str(item) for item in members] if isinstance(members, list) else [],
            )
            payload = {"type": "group_created"}
            if out.get("ok"):
                row = out.get("group") if isinstance(out.get("group"), dict) else {}
                group_id = str(row.get("group_id") or "")
                payload["group_id"] = group_id
                await self._group_wait_in_roster(group_id)
                payload["group"] = self._group_row(group_id) or row
            else:
                payload["error"] = str(
                    out.get("detail") or out.get("error") or "refused"
                )
            await self._send(ws, payload)

        elif msg_type == "group_messages":
            # 群里的对话（宿主 2027-01-02「点进去看一个群」）：历史就是 owner 机器板上的
            # `messages.jsonl` —— 本机有板就直接读，板在别的机器上就问那台机器。
            group_id = str(msg.get("group_id") or "")
            payload: dict = {"type": "group_messages", "group_id": group_id, "messages": []}
            row = self._group_row(group_id) if group_id else None
            if row is None:
                payload["error"] = (
                    f"no group {group_id!r} in this account's roster — it may have been deleted"
                )
            else:
                payload.update(await self._group_history(group_id, row))
            await self._send(ws, payload)

        elif msg_type == "list_groups":
            # The group page asks once on open: the roster this machine holds, as the
            # account's link last heard it.
            await self._send(ws, {
                "type": "groups",
                "groups": self._relay_groups(),
                "linked": self._relay is not None,
            })

        elif msg_type == "group_message":
            # A group message a person typed in the GUI. The same fan-out a session's own
            # send_message does, with the host as the sender: a letter to every member, and
            # — when nobody was mentioned — the gardener is woken (design §08).
            group_id = str(msg.get("group_id") or "")
            message = str(msg.get("message") or "")
            mention = msg.get("mention") or []
            user_id, _, refusal = self._mail_identity()
            if refusal:
                await self._send(ws, {
                    "type": "group_message_result", "group_id": group_id, "error": refusal,
                })
                return
            if not group_id or not message.strip():
                await self._send(ws, {
                    "type": "group_message_result", "group_id": group_id,
                    "error": "group_message requires group_id and message",
                })
                return
            out = await self._mail_group_send(
                group_address(user_id, group_id), message,
                sender=self._host_sender_address(),
                mention=mention if isinstance(mention, list) else [],
            )
            payload = {"type": "group_message_result", "group_id": group_id}
            payload["error" if "error" in out else "text"] = (
                out["error"] if "error" in out else out.get("text", "")
            )
            await self._send(ws, payload)

        elif msg_type == "group_edit":
            # The roster edited from the GUI (host, 2027-01-02): rename, pause or resume,
            # add or remove a member — the same command the `group` tool's update makes, so
            # there is one writer for a roster change and one shape of answer.
            group_id = str(msg.get("group_id") or "")
            edit = msg.get("edit") if isinstance(msg.get("edit"), dict) else {}
            if not group_id or not edit:
                await self._send(ws, {
                    "type": "group_updated", "group_id": group_id,
                    "error": "group_edit requires group_id and at least one field",
                })
                return
            out = await asyncio.to_thread(
                config_service.command_patch_group, group_id, edit,
            )
            payload = {"type": "group_updated", "group_id": group_id}
            if out.get("ok"):
                payload["group"] = out.get("group")
            else:
                payload["error"] = str(out.get("detail") or out.get("error") or "refused")
            await self._send(ws, payload)

        elif msg_type == "group_delete":
            # 删组是标一个状态：名册那一行记下 deleted_at，盘上的东西一样都不动；owner
            # 机器看见这个标记就把园丁的定时消息停掉（名册帧一到就做）。
            group_id = str(msg.get("group_id") or "")
            if not group_id:
                await self._send(ws, {
                    "type": "group_deleted", "group_id": group_id,
                    "error": "group_delete requires group_id",
                })
                return
            out = await asyncio.to_thread(
                config_service.command_delete_group, group_id,
            )
            payload = {"type": "group_deleted", "group_id": group_id}
            if out.get("ok"):
                payload["group"] = out.get("group")
            else:
                payload["error"] = str(out.get("detail") or out.get("error") or "refused")
            await self._send(ws, payload)

        elif msg_type == "withdraw_message":
            # Withdraw one letter from a session's inbox (issue #3204, now the inbox
            # file). The ack carries the queue as it now stands, and the withdrawal is
            # broadcast too: an inbox belongs to the session, not to the connection
            # that typed into it. `changed == False` is not an error — the letter may
            # already have been delivered or withdrawn.
            session_id = msg.get("session_id", "")
            request_id = msg.get("request_id", "")
            if not session_id or not request_id:
                await self._send(ws, {
                    "type": "inbox_withdrawn",
                    "error": "withdraw_message requires session_id and request_id",
                })
                return
            cwd = self._canonical_session_cwd(session_id)
            if not cwd:
                await self._send(ws, {
                    "type": "inbox_withdrawn",
                    "session_id": session_id,
                    "request_id": request_id,
                    "error": f"no session {session_id!r} in the session index",
                })
                return
            session = self._get_or_create_session(session_id, Path(cwd))
            path = inbox_store.inbox_path(session._dir)
            try:
                changed = inbox_store.remove_row(path, request_id)
            except (inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError) as exc:
                await self._send(ws, {
                    "type": "inbox_withdrawn",
                    "session_id": session_id,
                    "request_id": request_id,
                    "error": f"could not write the inbox: {exc}",
                })
                return
            queue = self._inbox_queue(session)
            if changed:
                await self._broadcast_inbox(session)
            await self._send(ws, {
                "type": "inbox_withdrawn",
                "session_id": session_id,
                "request_id": request_id,
                "ok": True,
                "changed": bool(changed),
                "queue": queue,
            })

        elif msg_type == "clear_session":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "clear_result",
                    "error": "clear_session requires session_id and cwd",
                })
                return
            session = self._get_or_create_session(session_id, Path(cwd))
            # Clearing makes the old letters void: the inbox file goes with the history.
            dropped = len(self._inbox_queue(session))
            session.clear()
            await self._send(ws, {
                "type": "clear_result",
                "session_id": session_id,
                "ok": True,
            })
            await self._broadcast_inbox(session, dropped=dropped)
            logger.info("session cleared: %s", session_id)

        elif msg_type == "delete_session":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "session_deleted",
                    "error": "delete_session requires session_id and cwd",
                })
                return

            session_path = session_dir(cwd, session_id)
            if not session_path.exists():
                await self._send(ws, {
                    "type": "session_deleted",
                    "error": f"Session {session_id} not found",
                })
                return

            inbox_file = inbox_store.inbox_path(session_dir(cwd, session_id))
            try:
                dropped = len(inbox_store.read_rows(inbox_file))
            except (inbox_store.InboxNotRegular, OSError):
                dropped = 0
            deleted = Session.delete(session_id, Path(cwd))
            if deleted:
                await self._send(ws, {
                    "type": "session_deleted",
                    "session_id": session_id,
                    "ok": True,
                })
                # The directory is gone; subscribers still hold the queue they drew.
                await self._broadcast(session_id, {
                    "type": "inbox",
                    "session_id": session_id,
                    "queue": [],
                    "dropped": dropped,
                })
                # The session is gone: its terminals go with it (docs/20261225-终端.html).
                # A shell left behind has no window left to reach it.
                await self._terminals.close_session(session_id)
                logger.info("session deleted: %s", session_id)
            else:
                await self._send(ws, {
                    "type": "session_deleted",
                    "error": f"Failed to delete session {session_id}",
                })

        elif msg_type == "list_history":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "history_list",
                    "error": "list_history requires session_id and cwd",
                })
                return
            session = self._get_or_create_session(session_id, Path(cwd))
            # The transcript, not the compactor's view of it (issue #3283): a client
            # paging back wants what the conversation said, and `history.jsonl` keeps
            # only the summary plus a short tail once a compaction has run. Both modes
            # below read this list, so both reach past the compaction point, and
            # `record_index` stays an absolute position in the same sequence for each
            # of them.
            records = session.read_transcript()
            # ── records mode (rant 2026-09-20T18:58:44) ──────────────────
            # A client replaying a session must show what the live stream
            # showed, so the answer has to be the same material: every message
            # record (including the tool-call-only assistant records the
            # display path drops), every tool_result record and the two record
            # kinds the file holds that are neither, in record order, each
            # carrying its absolute `record_index`.
            #
            # The last part is #2351. `history.jsonl` also holds a persisted
            # `role: "system"` message (`Session.clear` writes `[Session
            # cleared]`) and one `type: "summary"` record per compaction, and
            # both were dropped here: the live stream announced each of them
            # (a system note, a `compact_result`) and a reopened session showed
            # neither, so the replay was quietly a different transcript. They
            # are projected as their own material, with the fields each client
            # needs to reproduce its live wording — the daemon does not invent
            # the text: a summary record carries the summary body because the
            # TUI's live note shows its first 200 characters.
            #
            # `preview` is deliberately NOT attached here. It is a /rewind
            # affordance — a one-line rewind point — and a replay that prefers
            # it renders 80 characters of a message it claims to be showing
            # (measured: a 5064-char assistant message displayed as 81 chars).
            if msg.get("include_records"):
                # No limit is a page, not everything: see `_history_page_default`.
                limit = msg.get("limit")
                if limit is None:
                    limit = _history_page_default(session)
                offset = msg.get("offset", 0) or 0
                before_index = msg.get("before_index")
                total = len(records)
                if before_index is None:
                    end = max(0, total - offset)
                else:
                    # A cursor is an absolute record index, so an append never
                    # moves it — the offset-from-newest window slides, which is
                    # why paging both repeated and skipped records. A cursor
                    # past the end of a history that a compaction shrank is
                    # clamped rather than empty: a stale page must still reach
                    # the oldest records instead of reporting "no more".
                    end = min(int(before_index), total)
                start = max(0, end - limit) if limit is not None else 0
                # A cut must never land inside a tool pair: the assistant
                # message carrying tool_calls and the tool_result records
                # answering it are one group, and a page that begins with the
                # results but not the call they answer cannot be rendered.
                while start > 0 and records[start].get("type") == "tool_result":
                    start -= 1
                history_messages = []
                for i in range(start, end):
                    r = records[i]
                    rtype = r.get("type")
                    if rtype == "tool_result":
                        projected: dict = {
                            "record_index": i,
                            "kind": "tool_result",
                            "tool_call_id": r.get("tool_call_id", ""),
                            "tool_name": r.get("tool_name", ""),
                            "content": r.get("content", "") or "",
                            "error": bool(r.get("error")),
                        }
                        # Issue #2980: a record written before the daemon started
                        # measuring carries no duration, and must project exactly
                        # as it did — so the key appears only when it was recorded.
                        if isinstance(r.get("elapsed"), (int, float)):
                            projected["elapsed"] = r["elapsed"]
                        history_messages.append(projected)
                    elif rtype == "message" and r.get("role") in ("user", "assistant", "system"):
                        item: dict = {
                            "record_index": i,
                            "kind": "message",
                            "role": r.get("role"),
                            "content": r.get("content", "") or "",
                            "timestamp": r.get("timestamp", ""),
                        }
                        # The record has carried `images` since attachments existed
                        # (`user_record["images"]` on the write side), but this projection
                        # dropped it, so a reopen replayed a message whose picture the
                        # interface had nothing to draw (host 2026-11-25T18:17:18).
                        # Written only when the record has them: a record from before
                        # this projects exactly as it did — the #2980 rule.
                        images = _projected_images(r)
                        if images is not None:
                            item["images"] = images

                        tool_calls = r.get("tool_calls")
                        if tool_calls:
                            # Copies carrying the batch label, never a mutation of the
                            # record: the label is computed here, at read time, so a
                            # session written before this existed replays with it too
                            # (rant 2026-10-20T12:22:21). A disk write would have made
                            # the answer a property of when the session was recorded.
                            labels = _tool_call_labels(tool_calls)
                            item["tool_calls"] = [
                                {**call, "call_label": labels[index]}
                                if isinstance(call, dict) else call
                                for index, call in enumerate(tool_calls)
                            ]
                        history_messages.append(item)
                    elif rtype == "summary":
                        # One per compaction (#2351): the live stream announced it
                        # with `compact_result`, so a replay that omits it loses a
                        # boundary the host watched appear.
                        history_messages.append({
                            "record_index": i,
                            "kind": "summary",
                            "content": r.get("content", "") or "",
                            "timestamp": r.get("timestamp", ""),
                            "compacted_message_count":
                                r.get("compacted_message_count", 0),
                        })
                await self._send(ws, {
                    "type": "history_list",
                    "session_id": session_id,
                    "messages": history_messages,
                    "has_more": start > 0,
                })
                return
            # Collect message records with their record index. Default is
            # user-only (TUI /rewind needs user rewind points; backward
            # compatible). include_assistant=True (GUI history loader, rant
            # 2026-09-02T10:03:29 — GUI showed only user bubbles because
            # list_history was user-only) returns both roles in record order.
            include_assistant = bool(msg.get("include_assistant"))
            history_messages: list[dict] = []
            for i, r in enumerate(records):
                if r.get("type") != "message":
                    continue
                role = r.get("role")
                if role == "user":
                    pass
                elif include_assistant and role == "assistant":
                    # Tool-only turns persist with empty content — skip them
                    # so the GUI does not render empty assistant bubbles.
                    if not str(r.get("content", "") or "").strip():
                        continue
                else:
                    continue
                content = r.get("content", "")
                # Truncate long messages for display
                preview = content[:80] + ("…" if len(content) > 80 else "")
                history_messages.append({
                    "record_index": i,
                    "role": role,
                    "content": content,
                    "preview": preview,
                    "timestamp": r.get("timestamp", ""),
                })
            # Optional pagination (rant 2026-08-13T14:15:12): limit/offset
            # count from the NEWEST message backwards (offset=0 = latest).
            # An absent limit used to mean the full list, and that was safe only
            # while a compaction bounded it; the read now reaches the whole
            # conversation (#3283), so it means the newest page and `has_more`
            # carries the rest — the same rule as the records mode above.
            limit = msg.get("limit")
            if limit is None:
                limit = _history_page_default(session)
            offset = msg.get("offset", 0)
            has_more = False
            if limit is not None:
                total = len(history_messages)
                end = max(0, total - offset)
                start = max(0, end - limit)
                has_more = start > 0
                history_messages = history_messages[start:end]
            await self._send(ws, {
                "type": "history_list",
                "session_id": session_id,
                "messages": history_messages,
                "has_more": has_more,
            })

        elif msg_type == "list_input_history":
            # The prompts the host typed, per session (issue #2349). A reading, not a
            # recording: the daemon files each prompt when it accepts the `task`, so a
            # client that never asked would still find its history here after a restart,
            # in the other client, and after a rewind or a compaction.
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            if not session_id or not cwd:
                await self._send(ws, {
                    "type": "input_history",
                    "error": "list_input_history requires session_id and cwd",
                })
                return
            session = self._get_or_create_session(session_id, Path(cwd))
            records = session.read_input_history()
            try:
                limit = msg.get("limit")
                limit = int(limit) if limit is not None else None
                offset = int(msg.get("offset", 0) or 0)
            except (TypeError, ValueError):
                await self._send(ws, {
                    "type": "input_history",
                    "error": "list_input_history takes an integer limit and offset",
                })
                return
            # Counted back from the **newest**, like `list_history`'s offsets: recall walks
            # backwards from the prompt just typed, so "the most recent N" is the window a
            # client actually asks for. `entries` is still handed over oldest-first within
            # that window, because that is the order the list is walked.
            total = len(records)
            end = max(0, total - max(0, offset))
            start = max(0, end - limit) if limit is not None else 0
            entries = [
                {
                    "index": i,
                    "text": str(records[i].get("text", "")),
                    "timestamp": str(records[i].get("timestamp", "")),
                }
                for i in range(start, end)
            ]
            await self._send(ws, {
                "type": "input_history",
                "session_id": session_id,
                "entries": entries,
                "has_more": start > 0,
            })

        elif msg_type == "rewind_session":
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            record_index = msg.get("record_index")
            if not session_id or not cwd or record_index is None:
                await self._send(ws, {
                    "type": "rewind_result",
                    "error": "rewind_session requires session_id, cwd, and record_index",
                })
                return
            session = self._get_or_create_session(session_id, Path(cwd))
            # The rewind point is a position in the sequence `list_history` handed the
            # client (#3283), so a point picked off the displayed transcript is the one
            # cut here. The cut itself belongs to the session: what `history.jsonl` must
            # hold afterwards is the model's context — the newest surviving summary and
            # the records it does not cover — and writing the display back instead is
            # what handed a compaction a transcript it had already summarized away.
            try:
                truncated, removed = session.rewind_to(record_index)
            except IndexError as exc:
                await self._send(ws, {"type": "rewind_result", "error": str(exc)})
                return
            # What the cut removed, not only how much (#2351, item 2). A count alone
            # let the requesting client drop its last N rows and nothing else: a
            # client that reconnects, or a second client watching this session, had
            # no way to apply the same cut and so drifted from the live view. The
            # descriptors name each removed record by its absolute position and its
            # kind, which is enough for a receiver holding the same history to
            # identify the rows. Past `_REWIND_DESCRIPTOR_LIMIT` they are left out
            # instead: every client that can act on a cut reloads the transcript from
            # the file, and a list of eighty thousand rows is a frame nobody reads.
            frame = {
                "type": "rewind_result",
                "session_id": session_id,
                "ok": True,
                "record_index": record_index,
                # Where the surviving transcript ends on screen: the cut took
                # everything from `record_index` on. The model keeps less — the
                # summary stands in for the rest — so `rewritten_count` says how much
                # `history.jsonl` now holds.
                "kept_count": record_index,
                "removed_count": len(removed),
                "rewritten_count": len(truncated),
            }
            if len(removed) <= _REWIND_DESCRIPTOR_LIMIT:
                frame["removed"] = removed
            # Every connection subscribed to this session, not just the caller: the
            # rewind rewrote the history the other clients on it are displaying.
            # `_broadcast` reaches the caller too when it is a subscriber; when it
            # is not, the frame above is its own answer.
            await self._broadcast(session_id, frame)
            if ws not in self._session_subscribers.get(session_id, {}):
                await self._send(ws, frame)
            logger.info(
                "session rewound: %s at index %d (%d removed, %d kept, %d rewritten)",
                session_id, record_index, len(removed), record_index, len(truncated),
            )

        elif msg_type == "task_vibe_check":
            # Rant 2026-08-17T11:39:19: scheduler asks the agent, after a
            # scheduled task completes, whether the round produced meaningful
            # value — replacing the git-HEAD empty-cycle heuristic (HEAD
            # measures commits, not value: analysis/memory work without a
            # commit was miscounted as empty, and a no-op round over someone
            # else's push counted as work). Ask-mode LLM call (no tools) with
            # a strict JSON contract. Rant 2026-08-19T10:15:43: primary
            # evidence = the task's own session history loaded by its fixed
            # session_id (session files organized by cwd), not the transported
            # summary.
            task_name = msg.get("task_name", "")
            session_id = msg.get("session_id", "")
            cwd = msg.get("cwd", "")
            prompt = msg.get("prompt", "")
            summary = msg.get("completion_summary", "")
            # The instant this run was dispatched (the scheduler's `cycle_time`,
            # which is also the run's id). Absent from an older scheduler, in
            # which case the evidence is the whole session exactly as before.
            cycle_started_at = msg.get("cycle_started_at", "")
            try:
                result = await self._task_vibe_check(
                    task_name, session_id, cwd, prompt, summary, cycle_started_at,
                )
                await self._send(ws, {
                    "type": "vibe_check_result",
                    "ok": True,
                    "result": result,
                })
            except Exception as e:  # noqa: BLE001 — best-effort, never fatal
                logger.warning("task_vibe_check failed: %s", e)
                await self._send(ws, {
                    "type": "vibe_check_result",
                    "ok": False,
                    "error": str(e)[:200],
                })

        elif msg_type == "shutdown":
            # Rant 2026-08-19T13:11:34 — every daemon kill must be attributable:
            # log the requesting peer (loopback client) alongside the action so
            # "谁杀 daemon" can be traced from emrgd.log alone.
            # Rant 2026-08-19T14:02:37 — loopback peers are indistinguishable
            # (all 127.0.0.1:*), so senders tag the message with a `source`
            # (emrg server stop / stop_all) to tell emrg stop / GUI /
            # installer apart; missing source degrades to "unknown".
            peer = ""
            try:
                peer = str(ws.remote_address)
            except Exception:
                peer = "unknown peer"
            source = str(msg.get("source") or "unknown")
            self._stop_reason = "shutdown_msg"
            logger.info("shutdown requested by client (peer=%s, source=%s)", peer, source)
            await self._send(ws, {"type": "shutdown_ack"})
            try:
                await ws.close()
            except Exception:
                pass
            self._server.close()

        else:
            await self._send(ws, {
                "error": "unknown message type",
                "received": msg_type,
            })

    def _get_or_create_session(
        self, session_id: str, cwd: Path, *, register: bool = True
    ) -> Session:
        """Load an existing session or create a new one.

        Registering here — rather than on an inbound message carrying a ``cwd``, which
        is where it used to happen — is what makes "a directory becomes an Agent" true
        of the moment a session is opened in it. The old hook only ever saw a client's
        message, so every session the server creates itself went unregistered, and a
        client that merely mentioned a directory registered one nothing ran in.

        ``register=False`` is for the one session that has no directory a host opened:
        the upgrade session runs in the installation's own work directory. Every other
        server-created directory — the sub-session slot — is declined
        by path instead, in `AgentRegistry.for_dir`.
        """
        if register:
            self._register_agent(cwd)
        session_path = session_dir(cwd, session_id)
        if session_path.exists() and (session_path / "meta.json").exists():
            return Session.load(session_id, cwd)
        return Session.create_with_id(session_id, cwd)

    def _tool_content_for_llm(self, content: str) -> str | list[dict]:
        """Convert a read-tool image reference into an OpenAI vision content block.

        The read tool returns images as a JSON ref ({"type": "image", ...}).
        For vision-capable models this becomes a data-URL image block; for
        non-vision models it degrades to a text placeholder. Non-image tool
        results pass through unchanged (rant 2026-08-24T14:36:01).

        The subject's **kind** is asked before it is opened, like every other reader of a
        path the agent or the client names (`_non_regular_kind`): the `read` tool already
        refuses a non-regular subject (#2062), so the ref cannot normally carry one — but
        the ref travels through a session record and a tool result before it arrives here,
        and this read is synchronous inside `_run_tool_loop` on the event loop, where a
        FIFO would never return.
        """
        if not isinstance(content, str) or not content.startswith("{"):
            return content
        try:
            ref = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return content
        if not isinstance(ref, dict) or ref.get("type") != "image":
            return content
        path = ref.get("path", "")
        mime = ref.get("mime", "image/png")
        # The model in force for the turn doing the reading — a session may name its
        # own, so `self.llm.config.vision` is the global answer and not this turn's.
        if not self._active_choice().vision:
            return f"[Image: {path} — current model does not support image understanding; use the bash tool to inspect it]"
        kind = _non_regular_kind(Path(path))
        if kind is not None:
            logger.warning("refusing to read image %s: it is %s", path, kind)
            return f"[Image unavailable: {path} — it is {kind}, not a regular file]"
        try:
            b64 = base64.b64encode(Path(path).read_bytes()).decode()
        except (OSError, FileNotFoundError) as e:
            logger.warning("failed to read image %s: %s", path, e)
            return f"[Image unavailable: {path}]"
        return [
            {"type": "text", "text": f"[Image: {path}]"},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]

    @staticmethod
    def _build_user_content(text: str, images: list[dict] | None, vision: bool = False) -> list[dict] | str:
        """Build OpenAI vision content array when images are present.
        
        Returns plain str if no images, list[dict] for vision format.
        If vision=False, images are degraded to text placeholders.

        Each image's subject is checked for its **kind** before it is opened, like every
        other reader of a path the client names (`_non_regular_kind`). This one is the
        most exposed of them: the `path` comes straight from `TaskRequest.images`, which a
        client fills in, and the read is synchronous inside the request handler on the
        event loop — so a named pipe named as an image would never return. The refusal
        takes the branch this method already has for an image it cannot read.
        """
        if not images:
            return text
        if not vision:
            # Model doesn't support vision: degrade images to text placeholders
            labels = [img.get("label", "?") for img in images]
            return f"[用户粘贴了 {len(images)} 张图片: {', '.join(labels)}。当前模型不支持图片理解，请回复用户告知此限制。]\n\n{text}"
        content: list[dict] = []
        last_pos = 0
        for img in sorted(images, key=lambda i: i.get("position", -1)):
            pos = img.get("position", -1)
            # Text before this image
            if pos >= 0 and last_pos < pos:
                chunk = text[last_pos:pos]
                if chunk.strip():
                    content.append({"type": "text", "text": chunk})
                last_pos = pos
            # Encode image (rant 2026-09-02T15:23:53: GUI drag-in JPEG was
            # previously hardcoded to image/png → wrong mime; mime metadata now
            # drives the data URL, defaulting to png for TUI/history records)
            src = Path(img.get("path", ""))
            kind = _non_regular_kind(src)
            if kind is not None:
                logger.warning("refusing to read image %s: it is %s", src, kind)
                content.append({
                    "type": "text",
                    "text": (
                        f"[Image unavailable: {img.get('label', '?')} — {src} is {kind}, "
                        f"not a regular file]"
                    ),
                })
                continue
            try:
                mime = img.get("mime") or "image/png"
                b64 = base64.b64encode(src.read_bytes()).decode()
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                })
            except (OSError, FileNotFoundError) as e:
                logger.warning("failed to read image %s: %s", img.get("path"), e)
                content.append({"type": "text", "text": f"[Image unavailable: {img.get('label', '?')}]"})
        # Remaining text after last image
        if last_pos < len(text):
            chunk = text[last_pos:]
            if chunk.strip():
                content.append({"type": "text", "text": chunk})
        # OpenAI requires at least one text element
        if not any(item.get("type") == "text" for item in content):
            content.insert(0, {"type": "text", "text": "请分析这张图片"})
        return content

    # ── Phase 2 session-lock wrappers (protocol-contract §2.6.5) ──
    # The caller fire-and-forgets with asyncio.create_task() and never awaits,
    # so the lock MUST be released inside the task (wrapper finally) — not in
    # the caller. cancel path: _tool_task.cancel() → task cancelled → wrapper
    # finally runs → lock released. This also roots out the multi-connection
    # write race (§5): session writes are serialized by the single active task.

    async def _inject_pending_messages(
        self, session: Session, messages: list[dict],
    ) -> tuple[int, bool]:
        """Take every letter marked "to be read" into the turn.

        Called at the round boundary — after the round's tools, before the next LLM
        request. A row is delivered here: its text becomes a user message in
        `messages`, its record goes into the session's history with the same
        ``request_id``, and the row leaves the inbox file. The history is written
        first and the row removed second, with the id in the history tail guarding
        against writing one message twice.

        Only marked rows go: a letter nobody woke the session for stays in the file.
        Returns ``(injected_count, ask_injected)`` — the second is always False since
        ask mode was removed.
        """
        sid = session.session_id
        path = inbox_store.inbox_path(session._dir)
        try:
            rows = [row for row in inbox_store.read_rows(path) if row.get("touched")]
        except (inbox_store.InboxNotRegular, OSError):
            logger.warning("inbox: could not read %s", path, exc_info=True)
            return 0, False
        for row in rows:
            request_id = str(row.get("request_id") or "")
            content = str(row.get("prompt") or "")
            images = row.get("images")
            # Stamped here, once, and carried on the frame below — the same contract
            # the fresh-turn path keeps (rant 2026-10-09T09:25:00): the record and the
            # frame carry one string, so live and reopened rows agree about the time.
            stamp = datetime.now().isoformat()
            if not self._history_has_request_id(session, request_id):
                record: dict = {
                    "type": "message", "role": "user", "content": content,
                    "timestamp": stamp, "request_id": request_id,
                }
                if images:
                    record["images"] = images
                session.append_message(record)
            body = self._build_user_content(
                content, images, self._active_choice().vision
            )
            if not images:
                # The stamp the rebuild reads off the record goes on the live text too:
                # an injected message whose live text differed from the rebuild's would
                # break the prompt cache at this message (issue #2311).
                body = stamped_user_text(body, stamp)
            messages.append({"role": "user", "content": body})
            # Delivery's second step: re-read the file now, remove this row, write it
            # back — a snapshot read before the broadcast below would drop a letter
            # that arrived meanwhile.
            self._inbox_remove(session, request_id)
            frame: dict = {
                "type": "user_message",
                "request_id": request_id,
                "session_id": sid,
                "timestamp": stamp,
                "content": content,
            }
            if images:
                frame["images"] = images
            await self._broadcast(sid, frame)
            await self._broadcast_inbox(session)
        return len(rows), False

    def _session_turn_state(self, session_id: str) -> dict:
        """The session's current turn, as a snapshot a client can be handed.

        `{"running": bool, "started_at": float | None}` — the daemon's own
        reading of `_session_turn_started`, never a client's guess about
        whether the turn is "its own" (rant 2026-09-27T18:41:52): a turn
        started by another client, or by a scheduled task, is the same fact
        about the session and must read the same everywhere.

        Only the *instant* travels. Elapsed seconds are derived by the reader
        against the same clock, because an hour/min/sec count computed here is
        stale the moment the frame is sent, and two clients that each metered
        the turn locally is exactly the divergence this replaces.
        """
        started_at = self._session_turn_started.get(session_id)
        return {"running": started_at is not None, "started_at": started_at}

    async def _run_tool_loop_locked(
        self, req: TaskRequest, ws, session: Session,
        cancel_event: asyncio.Event | None = None,
        allow_tools: bool = True,
    ) -> None:
        """Run _run_tool_loop and release the session busy lock on exit."""
        session_id = session.session_id
        # The model this turn's requests carry, published beside the work rather than
        # written onto the shared LLM config (host request, 2026-12-14): two sessions
        # run at once, so a field on the client would be one turn overwriting
        # another's answer. Set here — the wrapper every turn passes through, whichever
        # entry started it — and retracted in the `finally` below, so a call made
        # afterwards (a title, a summary) is back on the global model instead of
        # inheriting the last turn's session.
        _model_token = model_scope.enter(self._choice_for_session(session))
        # Rant 2026-08-25T17:38:56 根因 3：广播按任务 cwd 过滤——记录本任务真实 cwd，
        # 幽灵连接（错误 cwd 订阅）在任务期间收不到该会话实时流。
        self._session_task_cwds[session_id] = str(session.cwd)
        # Rant 2026-09-02T10:36:26：权威 turn 生命周期广播——started_at 为任务
        # 实际开始执行时刻（队列等待之后）。TUI/GUI 据此对齐各自计时（排队请求
        # 不再从发送时刻起算）；覆盖所有 turn 来源：TUI/GUI 请求、演化任务
        # （定时任务会话）（都经此 locked 包装执行）。
        started_at = time.time()
        self._session_turn_started[session_id] = started_at
        # A new turn speaks for itself: the previous turn's terminal frame (or
        # the absence of one) must not be credited to this one.
        self._session_terminal_frame.pop(session_id, None)
        await self._broadcast(session_id, {
            "type": "turn_start",
            "session_id": session_id,
            "started_at": started_at,
            # The tier this turn actually runs at (rant 2026-09-30T09:30:16),
            # resolved by the caller that started it: a client's turn from its
            # session, a scheduled task's from its record. It rides this frame so a client can show
            # the truth without asking — and so a session nobody has set a tier on
            # still shows the tier its turns are running at, rather than nothing.
            "sandbox": req.sandbox,
        })
        normal_end = False
        # What ended the turn, when nothing below the wrapper did. A `BaseException`
        # is caught on purpose: the defect this guards (rant 2026-09-27T19:41:13,
        # requirement 4) was a `CancelledError`, which is one, and it reached
        # nobody — the loop's caller is a `create_task` that nobody awaits, so an
        # exception there is not logged, not broadcast and not retrievable. The
        # turn is over either way; what must not be over is the client's ability
        # to hear about it.
        failure: BaseException | None = None
        try:
            await self._run_tool_loop(req, ws, session, cancel_event, allow_tools)
            normal_end = True
        except asyncio.CancelledError as exc:
            # Cancellation still propagates (the task really is being cancelled);
            # the frame is emitted by the `finally` below, which runs first.
            failure = exc
            raise
        except BaseException as exc:  # noqa: BLE001 — see `failure` above
            failure = exc
            logger.exception(
                "turn %s died inside the tool loop (session=%s) — the wrapper "
                "will emit the terminal frame the loop never reached",
                req.id, session_id,
            )
        finally:
            # The turn's model scope ends with the turn. Without this a call made
            # outside any turn would keep sending this session's model, and a
            # cancelled turn would leave it behind for the next thing to run.
            model_scope.leave(_model_token)
            # Requirement 4 (rant 2026-09-27T19:41:13): a turn ends with exactly
            # one terminal frame, whatever ended it — the loop's own `done`, or
            # this fallback. The clients clear "running" on `done` and the
            # scheduler's read loop waits for it, so a turn that says nothing
            # wedges both until the daemon is restarted; the guard is here, at the
            # one exit every turn passes through, rather than in each of the six
            # branches that are supposed to speak (measured 2026-09-28: a
            # recurrence with no pipe-holding process left to blame).
            if not self._session_terminal_frame.pop(session_id, False):
                reason = "cancelled" if (
                    isinstance(failure, asyncio.CancelledError)
                    or (cancel_event is not None and cancel_event.is_set())
                ) else "failed"
                logger.error(
                    "turn %s ended without a terminal frame (%s, session=%s) — "
                    "emitting it from the wrapper so no client waits forever",
                    req.id, reason, session_id,
                )
                if reason == "failed":
                    # The loop's own error exit (the LLM-error path) sends the
                    # reason as its own frame and then the `done`; kept identical
                    # so a client cannot tell this from that, and neither is
                    # silent.
                    await self._broadcast(session_id, {
                        "error": f"Turn ended without reporting: {type(failure).__name__}: "
                                 f"{str(failure)[:200]}",
                    })
                await self._broadcast(session_id, {
                    "request_id": req.id,
                    "content": "",
                    "done": True,
                    "cancelled": reason == "cancelled",
                    "session_id": session_id,
                })
                # The frame above is recorded by `_broadcast` like any other; this
                # turn is over, so the record goes with it.
                self._session_terminal_frame.pop(session_id, None)
            # 1. The ending is settled: the snapshot stops reporting a turn, and this
            # turn's stop handles are retracted by identity — a turn that already
            # replaced them keeps its own.
            self._session_turn_started.pop(session_id, None)
            if self._session_cancel.get(session_id) is cancel_event:
                self._session_cancel.pop(session_id, None)
                self._session_turn_task.pop(session_id, None)
            # 2. The inbox, synchronously and before anything awaits: a clean end takes
            # the oldest marked letter and starts the next turn (the busy flag is never
            # dropped in between); any other ending drops the marked rows and releases
            # the session.
            clean_end = normal_end and not (cancel_event and cancel_event.is_set())
            inbox_dropped = 0
            next_task = None
            inbox_file = inbox_store.inbox_path(session._dir)
            if clean_end:
                try:
                    row = inbox_store.earliest_touched(inbox_file)
                except (inbox_store.InboxNotRegular, OSError):
                    logger.warning("inbox: could not read %s", inbox_file, exc_info=True)
                    row = None
                if row is not None:
                    next_task = self._start_turn(session, self._req_from_row(session, row))
            if next_task is None:
                try:
                    inbox_dropped = inbox_store.drop_touched(inbox_file)
                except (inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError):
                    logger.warning("inbox: could not drop marked rows in %s", inbox_file, exc_info=True)
                    inbox_dropped = 0
                self._session_busy[session_id] = False
            # 3. turn_end first, then the inbox frame for whatever happened to the
            # file. A turn started here only runs after this synchronous part reaches
            # an await, so turn_start follows turn_end on the wire.
            await self._broadcast(session_id, {
                "type": "turn_end",
                "session_id": session_id,
            })
            if next_task is not None:
                await self._broadcast_inbox(session)
            elif inbox_dropped:
                await self._broadcast_inbox(session, dropped=inbox_dropped)
            # 4. The cwd filter belongs to the new turn when one started; otherwise
            # this turn was the last one here.
            if next_task is None:
                self._session_task_cwds.pop(session_id, None)


    @staticmethod
    def _inject_tool_arguments(
        tc_name: str, args: dict, session, req: TaskRequest,
        tool_names: list[str] | None = None,
    ) -> None:
        """Inject the parts of a tool call the model must not choose.

        Five classes, in the order the body writes them. The first two are one
        fact — the session's cwd is where a filesystem tool works — split by what
        the value decides for that tool: a boundary (pinned) or a preference (a
        default). The third is the tier. The last two are the ones a caller would
        get wrong left to itself: the root list, and the parent a delegation is
        born from. Every key this method writes is named below
        (``tests/test_session_sandbox.py`` pins the enumeration to the code), and
        that is the point of the list — it is the only map a reader has for asking
        what the daemon overrides in a call it did not write.

        * **the conversation this turn is running in, for the two session tools.**
          Injected unconditionally as ``_this_session_id`` / ``_this_cwd``: they
          are the default target of a ``session_model`` call and the sender the
          mailbox tools (``send_message``, ``touch_session``,
          ``recall_message``) address a letter from and the scheduled-message
          tools (``schedule_message``, ``list_scheduled``,
          ``cancel_scheduled``) file a schedule against. A model that named its own
          session would sometimes name a neighbour's, so this is one more fact the
          caller does not get to choose.
        * **the session's cwd is where a filesystem tool works — for the tools
          that run a command.** Injected unconditionally into the shell tools,
          exactly as ``write``/``edit`` receive ``workspace``, so the value a
          command runs in and the value it may write under are one identity rather
          than two (host ruling 2026-09-21 16:46). It used to be injected only
          when the model had not supplied ``workdir`` — and with that
          ``and "workdir" not in args`` the model could name the root it was
          trusted in: measured, ``workdir=/Users/<host>`` plus a write to
          ``.zshrc`` was allowed, because the whole home directory became "the
          workspace" (design §2.4). A sandbox that takes its authorization root
          from the agent is not a sandbox, so this is one ``and`` fixing the root
          cause rather than a new concept.
        * **the read-only discovery tools take it as a default.** Neither runs a
          command nor writes a file, so their directory decides a preference
          rather than a boundary — and both schemas say so ("default: agent
          root"). ``grep`` has been written that way from the start; ``glob`` was
          not, and its pinning was never decided: it shared the shell branch by
          adjacency, so when the guard above was dropped from that one shared line
          ``glob`` lost the ``and "workdir" not in args`` it had alongside
          ``bash`` (measured 2026-10-11, ``cyc20261011-023918``: a caller that
          scoped a glob with ``workdir=<dir>`` was answered about the session
          root, in the shape of a real answer — the file names and the "no files
          matched" summary both read as true of the wrong tree).
          **The caller naming the directory is read in either dialect**, because
          the two tools name that one parameter differently — ``glob`` declares
          ``workdir``, ``grep`` declares ``path`` — and a caller who has just used
          one reaches for the other's name. With only the declared spelling
          checked here, this default silently overwrote the sibling's: measured
          the same cycle, ``grep workdir=<dir>`` was answered about the session
          cwd on 12 matches where the caller's two-file directory holds 2, and
          ``glob path=<dir>`` likewise. The tools accept either spelling
          (``_selects``'s sibling, PR #2072), so this rule has to as well, or the
          alias is dead in the daemon path — the shape ``tests/
          test_shell_tool_mount.py`` now pins by driving this method and then the
          tool rather than asserting the argument dict alone.
        * **the sandbox tier is the task's, not the agent's** (rant
          2026-08-20T15:46:50). ``write``/``edit`` also receive it, under the key
          ``sandbox``, together with the workspace boundary, so that under
          read-only they cannot clobber the host's uncommitted tree (community
          issue #979).
        * **the host names the writable roots, and only the host.** The tools
          that write under a root — the shell tools, ``write`` and ``edit``, the
          same set the tier reaches — receive ``writable_roots`` from the
          session's ``sandbox_roots``, and ``writable_grants``, the same grants
          **typed** with their kind and provenance, injected **unconditionally**
          (rant 2026-10-09T09:43:39 §4; the typed key is issue #2492's). The difference from the tier above is
          deliberate on both sides: the tier's injection is guarded by
          ``req.sandbox`` because a call carrying no tier belongs to a host
          session whose unconfined default is silence, and silence cannot widen
          anything. A list of roots has no such neutral value, and an honoured
          model-supplied list would be a sandbox whose boundary the sandboxed
          decided — so whatever the session holds, including nothing, is what the
          call runs with.
        * **the parent of a delegation is a fact, not a field.** ``subagent``
          receives ``_parent_session_id``, ``_parent_cwd``,
          ``_parent_tools`` and ``_parent_sandbox``, all of them unconditional
          (issues #2451, #2465), for one reason in four parts: the child's
          slot is derived from the parent's id and cwd, so a caller naming its own
          would name a wrong one; the child inherits **this turn's** tool set, so
          a round that may not use a tool cannot hand it to a session it spawns;
          and it inherits **this turn's** tier — ``req.sandbox``, the same value
          injected above — so a task's child is as confined as the task. Reading
          that tier from the session object instead was a hole: a scheduled task's
          tier is resolved from ``tasks.yml`` into the request and never written
          onto the session, so every child such a task spawned ran unconfined at
          ``policy.DEFAULT_MODE`` while the task body itself was confined.
        * **who is asking is a fact, not a field.** ``read``, ``write`` and
          ``edit`` are told the session they belong to, under ``_session_id``,
          injected from the session and therefore replacing any value the model
          put in the call (issue #2652). One of the three decides something about
          another: a whole-file ``write`` is answered only when this session has
          been shown every line of the file that is there now, and the reading
          that showed them was filed under this name. The model is the party that
          guard is about, so an identity it chose is the one input the guard
          cannot take from it — and a reading filed under a name nobody injected
          is a reading a write can never find, which is why ``read`` is in this
          class rather than left anonymous.

        ``workspace`` is a new key for the shell tools and the old executor
        ignores it (it reads ``command``/``timeout``/``workdir``/``sandbox``
        only), so the injection reaches v2 without moving the old tool's
        behaviour (design D10). Both shell keys are supplied when a tier is
        configured, and the session cwd is supplied regardless.

        Both dialects are named here because there is one fact, not two: the
        session cwd is the run's cwd and its boundary on Windows exactly as on
        POSIX (design §14.5 item 5; the blueprint resolves the same value from
        ``session.header.cwd``). The list is built from the same constants the
        platform gate reads, so a dialect that gets mounted cannot be missed
        here — the shape that produced this phase's accident.

        :param tc_name: the tool the model called.
        :param args: the call's arguments, updated in place.
        :param session: the session the call belongs to (its ``cwd`` is the value).
        :param req: the request carrying the task's configured tier.
        """
        cwd = str(session.cwd)
        if tc_name in _CALLER_IDENTIFIED_TOOLS:
            # **Who is asking**, for the one guard that has to know: `write`
            # replaces a file's whole content, and it refuses while a read has not
            # shown the caller that content (issue #2652 — measured by writing a
            # 5,000-line file back from a capped read of it: 1,002 lines survived,
            # and the call reported `Updated`). Injected unconditionally, so a
            # value the model put in the call is **replaced**: the model is the
            # party that guard is about, and an identity it chose is the one fact
            # the guard cannot take from it.
            args["_session_id"] = session.session_id
        # Two classes, and what separates them is what the value decides. A shell
        # tool runs in this directory and may write under it, so the model cannot
        # name it; a read-only discovery tool does neither, so its directory is a
        # preference the caller may set and this is only the default.
        #
        # "The caller set it" is read in **either dialect**: `glob` declares
        # `workdir` and `grep` declares `path`, and the tools accept either
        # spelling (PR #2072). Checking only the declared key here re-created the
        # defect the alias exists to fix — the default landed in the key the tool
        # reads first and the caller's sibling-spelled directory was ignored.
        if tc_name in SHELL_TOOL_NAMES:
            args["workdir"] = cwd
        elif tc_name == "glob" and "workdir" not in args and "path" not in args:
            args["workdir"] = cwd
        elif tc_name == "grep" and "path" not in args and "workdir" not in args:
            args["path"] = cwd
        if tc_name in _ROOT_CONSUMING_TOOLS and req.sandbox:
            args["sandbox"] = req.sandbox
            args["workspace"] = cwd
        if tc_name in _ROOT_CONSUMING_TOOLS:
            # The session's host-named writable roots, injected for the same
            # reason the tier is and with one deliberate difference: this write
            # is **unconditional**, so a value the model put in the call is
            # replaced rather than honoured (rant 2026-10-09T09:43:39 §4 — only
            # the host names a root).  The tier's injection is guarded by
            # `req.sandbox` because a call carrying no tier is a host session
            # that keeps its unconfined default; silence there cannot widen
            # anything, since it resolves to `danger-full-access`.  A list of
            # roots has no such neutral value — an honoured model-supplied list
            # would be a sandbox whose boundary the sandboxed decided — so the
            # safe form is the unconditional one: whatever the session holds,
            # including nothing, is what the call runs with.
            args["writable_roots"] = session.sandbox_roots
            # The same fact **typed** (issue #2492), and the one a tool prefers:
            # `writable_roots` is the path projection, so a reader that took only
            # that list would have to re-decide each object's kind from the disk —
            # the defect the typed model exists to remove. Both keys are written
            # from the session's one typed list, so they cannot disagree.
            args["writable_grants"] = [
                grant.as_wire() for grant in session.sandbox_grants
            ]
        if tc_name in (
            "session_model", "send_message", "touch_session", "recall_message",
            "schedule_message", "list_scheduled", "cancel_scheduled",
        ):
            # Which conversation this turn is running in, and where it runs. For
            # `session_model` it is the default target — a model that had to name
            # its own session would sometimes name a neighbour's — and for the
            # mailbox tools and the scheduled-message tools it is the sender's own
            # address (user_id, machine id, agent id, this session id).
            # Injected unconditionally, so a value the caller put in the call is
            # replaced rather than honoured.
            args["_this_session_id"] = session.session_id
            args["_this_cwd"] = str(session.cwd)
        if tc_name == "subagent":
            # The parent's identity and cwd are facts the model must not choose
            # (issue #2451): the slot is derived from both, so a caller that
            # named its own would name a wrong one. Injected unconditionally, so a
            # value the model put in the call is replaced rather than honoured — the
            # same rule the writable roots follow, and for the same reason: the
            # parent of a delegation cannot be the delegated.
            args["_parent_session_id"] = session.session_id
            args["_parent_cwd"] = str(session.cwd)
            # The child inherits **this turn's** set (issue #2465). A delegation
            # is the same authorisation seen one level down, so a round that may
            # not use a tool cannot hand it to a session it spawns — otherwise
            # `subagent` would be a way around the set rather than a use of it.
            args["_parent_tools"] = (
                list(tool_names) if tool_names is not None else None
            )
            # The child inherits **this turn's** tier, which is the tier the
            # parent's own shell calls are running under — `req.sandbox`, the same
            # value injected three lines above. Reading it from the session object
            # instead was a hole: a scheduled task's tier is resolved from
            # `tasks.yml` into the request and never written onto the session, so
            # every child a task spawned inherited nothing and ran at
            # `policy.DEFAULT_MODE` — unconfined — while the task body itself was
            # confined. Injected unconditionally for the reason `_parent_tools` is:
            # a tier the model could name for its own child is not a boundary.
            args["_parent_sandbox"] = req.sandbox

    @staticmethod
    def _escalation_subject(args: dict) -> str:
        """What the widening is for, in one readable line.

        The arguments are the only place this fact exists: a shell call names its
        command, a file call names its path. A call that names neither says so,
        because an empty field reads as "nothing will run" — the one thing this
        line must never suggest. Truncated at a length a dialog can show without
        hiding the fact that there is more.
        """
        for key in ("command", "file_path"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                return text if len(text) <= 400 else text[:399] + "…"
        return "(this call names no command and no path)"

    async def _execute_tool_call(
        self,
        tc: dict,
        args: dict,
        call_label: str,
        session: Session,
        req: TaskRequest,
        turn_tool_names: list[str],
        turn_tool_set: set[str],
        finish_reason: str | None = None,
    ) -> tuple[ToolResult, float]:
        """Run one tool call and hand back its result and elapsed seconds.

        Split out of the tool loop so the calls of one ``batch_num`` run
        concurrently: everything in here belongs to the call alone. The
        bookkeeping that follows the model's order — persisting the result
        and adding the tool message — stays with the caller, which writes
        it back in the order the calls were written.
        """
        tc_id = tc["id"]
        tc_name = tc["function"]["name"]

        # Rant 2026-08-19T10:35:24: log the tool's intent (why this
        # call happened, written by the agent) instead of the
        # static purpose. intent missing (internal/LLM-free calls)
        # → "-", no fallback.
        intent = (args or {}).get("intent") or "-"
        logger.info("tool call: %s — %s", tc_name, redact_string(intent))

        # Issue #2980: the clock behind a tool row's "耗时". It starts
        # here — the instant before the start frame goes out — so the
        # number describes exactly the span the host watches a spinner
        # for, an escalation's approval wait included. `monotonic`
        # because a wall clock can step; seconds, because that is the
        # unit both clients print.
        call_started = time.monotonic()
        # The same instant on the wall clock, so a client can count a running
        # call up from the daemon's own start instead of inventing one. Two
        # clocks because they answer two questions: `monotonic` measures the
        # finished call's `elapsed` (a wall clock can step mid-call), while
        # `time.time()` is the only instant another process can compare
        # against its own `Date.now()`. Both are read here, before the start
        # frame goes out, so they name one instant and the number a client
        # watches cannot drift away from the number the daemon reports at the
        # end (rant 2026-11-19T09:31:00).
        call_started_at = time.time()

        # Notify client (broadcast to all session subscribers)
        await self._broadcast(session.session_id, {
            "type": "tool_start",
            # The frame says which session it belongs to (rant
            # 2026-11-24T14:29:19). `turn_start`, `turn_progress` and the
            # `done` frames all name theirs; the two tool frames were the
            # only ones that could not, so a client had to fill the gap
            # with "the session this connection was opened for" — which
            # paints a foreign frame as the open session's own card and
            # leaves it spinning for ever. Same value as `turn_start`'s,
            # because both are built from the turn's session.
            "session_id": session.session_id,
            "request_id": req.id,
            "tool_name": tc_name,
            "tool_call_id": tc_id,
            "arguments": args,
            "intent": args.get("intent") or "",
            "call_label": call_label,
            # Epoch seconds: the instant this call started, which the client
            # uses to show a running call contributing time to its group's
            # header. Absent from an older frame ⇒ the client shows no time
            # rather than inventing a start of its own.
            "started_at": call_started_at,
        })

        # A call whose arguments did not arrive whole never reaches a tool: the
        # loop's `json.loads` used to fall back to `{}`, which answered
        # "Error: no file_path provided" for a round the output limit had cut
        # mid-JSON, and the model re-sent the same size write. The refusal names
        # which of the two shapes happened (`_tool_arguments_problem`).
        raw_args = tc["function"].get("arguments", "")
        problem = _tool_arguments_problem(raw_args, finish_reason)
        if problem is not None:
            logger.warning(
                "tool call %s refused: its arguments did not arrive whole "
                "(%d characters, finish_reason=%s)",
                tc_name, len(raw_args or ""), finish_reason,
            )
            return ToolResult(
                tool_call_id=tc_id, name=tc_name, content=problem, error=True,
            ), round(time.monotonic() - call_started, 3)

        # The pieces of a call the model must not choose (D1).
        self._inject_tool_arguments(
            tc_name, args, session, req, turn_tool_names,
        )

        # Issue #2465: a name outside this turn's set is answered
        # exactly as a name that was never registered — the refusal
        # below, not a second vocabulary for saying no. Decided
        # **before** the escalation path, because escalation is a
        # question put to the host: a call that cannot run must not
        # ask permission to run first, and an answer of "yes" would
        # then be reported as the call's outcome although the tool it
        # widened for was never dispatched.
        tool = (
            self.tools.get(tc_name) if tc_name in turn_tool_set else None
        )
        # Execute
        refusal = (
            await self._apply_escalation(tc_name, args, session, req)
            if tool is not None else None
        )
        if refusal is not None:
            # A refused escalation is the call's outcome, and the
            # command does not run at all: a hop that was not granted
            # must not be granted by accident.
            result = ToolResult(
                tool_call_id=tc_id,
                name=tc_name,
                content=refusal,
                error=True,
            )
        elif tool:
            try:
                result = await tool.execute(args)
                result.tool_call_id = tc_id
                result.name = tc_name
            except Exception as e:
                logger.warning("tool %s failed: %s", tc_name, e)
                result = ToolResult(
                    tool_call_id=tc_id,
                    name=tc_name,
                    content=f"Tool execution error: {e}",
                    error=True,
                )
        else:
            result = ToolResult(
                tool_call_id=tc_id,
                name=tc_name,
                content=(
                    f"Unknown tool: {tc_name}. Available: {turn_tool_names}"
                ),
                error=True,
            )

        # Issue #2980: one measurement, two carriers. The frame below
        # feeds a live row; this record feeds the replay of a session
        # reopened later. Writing it into only one of them is the
        # defect the issue reports — the field existed and no producer
        # ever filled it, so every row and every group summary read 0.
        elapsed = round(time.monotonic() - call_started, 3)


        return result, elapsed

    async def _apply_escalation(
        self, tc_name: str, args: dict, session, req: TaskRequest,
    ) -> str | None:
        """Widen this one call's tier, if the host approves and the table allows.

        Rant 2026-09-29T15:52:38.987951+08:00, phase P5 (design §D3). The
        decision is taken **here** rather than inside the tool, and that is the
        requirement rather than a placement preference: the tier a call runs
        under is a per-call fact the daemon injects (``_inject_tool_arguments``
        is its one home), while a tool's schema is a registry-global declaration
        — which is exactly why the blueprint validates the hop at execution and
        advertises the target set in the schema.

        What the tier *means* is untouched. The task's configured tier is still
        this session's default, and a granted escalation changes the tier for
        **this call alone**: nothing is written back to the session, to
        ``tasks.yml``, or to the next call. A refused, unanswerable or timed-out
        approval leaves the call at its default tier, and the refusal says which
        of those happened.

        :returns: ``None`` to run the call, or the refusal text to report instead.
        """
        # The set that may ask is the set the tier and the roots reach, not the
        # shell's names: `write` and `edit` consume both, so a refusal that told
        # them apart from a command was an answer about the tool rather than
        # about the boundary (issue #2734). One name for the set, read here and
        # at the injection site, so the two cannot drift.
        if tc_name not in _ROOT_CONSUMING_TOOLS:
            return None
        raw_target = args.get("sandbox_permissions")
        raw_reason = args.get("justification")
        if raw_target is None and raw_reason is None:
            return None
        try:
            target, justification = escalation.validate_pairing(raw_target, raw_reason)
        except escalation.EscalationRefused as e:
            return f"⛔ escalation refused: {e}"
        current = args.get("sandbox") or DEFAULT_SANDBOX_MODE
        try:
            hop = escalation.validate_hop(current, str(target))
        except escalation.EscalationRefused as e:
            return f"⛔ escalation refused: {e}"
        # What the host is being asked to open a boundary *for*. The call's own
        # arguments are the only place that fact exists, and until now nothing
        # carried it into the question (rant 2026-11-30T20:44:24).
        subject = self._escalation_subject(args)
        parts = {
            "subject": subject,
            "from_tier": hop.from_mode,
            "to_tier": hop.to_mode,
            "from_meaning": escalation.tier_meaning(hop.from_mode),
            "to_meaning": escalation.tier_meaning(hop.to_mode),
            "justification": justification or "",
        }
        outcome = await escalation.approve_escalation(
            current_mode=hop.from_mode,
            target=hop.to_mode,
            justification=justification or "",
            subject=subject,
            ask=await self._approval_channel(session.session_id, parts=parts),
            session_id=session.session_id,
        )
        if not outcome.approved:
            # The command does NOT run at the wider tier, and saying so is the
            # whole point: a silent "no" reads as a broken command.
            return (
                f"⛔ escalation refused ({outcome.reason}): this call runs at "
                f"{hop.from_mode!r}. Nothing was widened, and the session's "
                "default tier is unchanged."
            )
        args["sandbox"] = hop.to_mode
        logger.warning(
            "escalation granted for one call: %s (session %s)", hop.describe(),
            session.session_id,
        )
        return None

    async def _run_tool_loop(
        self, req: TaskRequest, ws, session: Session,
        cancel_event: asyncio.Event | None = None,
        allow_tools: bool = True,
    ) -> None:
        """Run the streaming tool-calling loop with session persistence.

        The core loop:
        1. Load history from session, append current user message
        2. Send messages + tools to LLM
        3. Stream deltas to client (text content)
        4. If finish_reason == "tool_calls": execute tools, persist results,
           notify client, loop back to step 2
        5. If finish_reason == "stop": persist final answer, done
        6. Safety: max_tool_rounds prevents infinite loops

        Supports cancellation via cancel_event (checked between rounds) and
        asyncio task cancellation (interrupts streaming mid-round).

        allow_tools=False (Ask mode, WorkBuddy P2) sends an empty tool set —
        the LLM can only reply in plain chat, the loop exits after round 1.
        """
        if self._unconfigured is not None:
            # No configuration, no task (design §06). The login that fixes this travels
            # through this same connection, and the daemon keeps serving it.
            await self._send(ws, {"error": f"unconfigured: {self._unconfigured}"})
            return

        system_prompt = self._build_system_prompt(session)
        history_messages = session.get_messages_for_llm()

        # Build this turn's dynamic context once, persist it, then send those
        # same bytes. It is stored *before* the user record because that is the
        # position `_inject_context_message` puts it in the request, and a
        # rebuilt history reproduces it only if it was written there: the
        # context used to live only in the live request, so every later rebuild
        # filled that slot with a different message and the provider re-processed
        # the whole previous turn as uncached prompt tokens (issue #2311;
        # measured 2026-10-16 on this session — 87,440 of 107,920 tokens
        # uncached at one turn boundary, against 134-261 for an ordinary round).
        context_message = self._build_context_message(session)
        if context_message:
            # No `role` field: the record is a *frame*, and `records_to_messages`
            # is the one place that decides it reads as a user message. Storing a
            # `role` here would make it match every reader that selects history
            # records by `role == "user"` — measured: it broke a guard asking for
            # "the user record" of a turn, which then found two.
            session.append_message({
                "type": "context",
                "content": context_message.get("content", ""),
            })

        # Persist user message (with image references if present). The moment is
        # stamped here, once, and then travels to the clients in the frame below —
        # the *same string* the record holds, so the row a client shows live and
        # the row a reopen replays can never disagree about a message's time
        # (rant 2026-10-09T09:25:00). Stamping in the client instead would make
        # each client's clock the source, which is the divergence this replaces.
        user_stamp = datetime.now().isoformat()
        user_record: dict = {
            "type": "message",
            "role": "user",
            "content": req.prompt,
            "timestamp": user_stamp,
        }
        if req.images:
            user_record["images"] = req.images
        if req.id:
            user_record["request_id"] = req.id
        # One message is written once: the request id in the history tail is the
        # guard against a crash between the two halves of delivery.
        if not (req.id and self._history_has_request_id(session, req.id)):
            session.append_message(user_record)
        # `content` rides along (host, 2026-12-16): the client that sent the message draws
        # its own row before this frame arrives, but another client subscribed to the same
        # session — a second window, or the GUI on the machine that owns a remote
        # conversation — has no such row and showed only the assistant's stream. One frame
        # carries what both need: the stamp for the sender's row and the text for every
        # other subscriber.
        user_frame: dict = {
            "type": "user_message",
            "request_id": req.id,
            "session_id": session.session_id,
            "timestamp": user_stamp,
            "content": req.prompt,
        }
        if req.images:
            user_frame["images"] = req.images
        await self._broadcast(session.session_id, user_frame)
        # Delivery's second step, after the history write: the letter leaves the inbox.
        if req.id and self._inbox_remove(session, req.id):
            await self._broadcast_inbox(session)

        user_content = self._build_user_content(req.prompt, req.images, self._active_choice().vision)
        if not req.images:
            # The same stamp a later rebuild reads off the record goes on the live text
            # here: a request whose user message differs from the one the rebuild makes
            # breaks the prompt cache at exactly this message (issue #2311).
            user_content = stamped_user_text(user_content, user_stamp)
        messages: list[dict] = [
            {"role": "system", "content": system_prompt},
            *history_messages,
            {"role": "user", "content": user_content},
        ]
        # Rant 2026-08-23T13:54:14: dynamic context (current time) is injected
        # as a trailing user message, NOT rendered into the system prefix —
        # the prefix stays byte-stable so the prompt cache hits on round 1.
        # The message was just built and persisted above; the same one goes in,
        # so the stored bytes are the sent bytes (issue #2311).
        self._inject_context_message(session, messages, context_message)
        # Issue #2465: the tools this turn may actually use. Computed once and
        # read by all three enforcement points — the table the model is offered,
        # the lookup that runs a named tool, and the memory-reflection loop —
        # because a filter at only one of them is a gate in name only.
        # The MCP surface this conversation may use: its own explicit choice, or
        # the global enabled set when it has none. A chosen server that is off
        # globally is connected on demand here; others' tools stay registered but
        # are filtered out of this turn's tool table.
        selected_mcp = self._mcp_servers_in_effect(session)
        if selected_mcp:
            await self.mcp.ensure(selected_mcp)
        turn_tool_names = judge_tool_names(
            effective_tool_names(
                self.tools, req.tools,
                extra=self.mcp.tool_names_for(selected_mcp),
            ), session.cwd,
        )
        turn_tool_set = set(turn_tool_names)
        tools_base = (
            self.tools.to_openai_tools(turn_tool_names) if allow_tools else []
        )
        # P1 (rant 21:55:37): injection rounds do NOT consume the round budget;
        # force_ask latches "an Ask message was injected outside the round-top
        # injection (stop / Case 3 / loop-end)" so the next round uses an empty
        # tool set for it.
        force_ask = False
        round_num = 1
        # Bound before the loop, not only at the end of each round: the
        # round-budget guard at the top of the loop reflects on `full_content`
        # and can be reached before any round has run (a `max_tool_rounds`
        # configured below 1), and a name first assigned inside the loop body is
        # a local read before its binding there — UnboundLocalError, not an
        # empty string. Same class as issue #1759 in the TUI.
        full_content = ""
        # Issue #2683: how many tool calls the previous round dispatched, so the
        # next request can carry the batching reminder (`_with_batch_call_nudge`).
        # 0 is "no previous round", which is the same answer as a round that
        # issued none: the first request of a turn never carries it.
        previous_round_tool_calls = 0
        # Issue #1336 (item 2), rant 2026-09-17T18:19:45: a round the provider
        # rejected for *body length* — a proxy 413 the local estimate never
        # predicted — used to surface as `LLM error: ...` and end the turn, so a
        # session whose body had grown past a gateway limit could only grow (the
        # deepseek-harness task: ~179 cycles with no output, request body 7.06
        # MB). One budget for the whole turn: shrink the session and re-send the
        # SAME round once. Bounded deliberately — a retry that also fails has to
        # report, not loop.
        overlong_retries_left = 1
        # Host, 2026-12-16: how many times this turn may continue after the
        # model was cut off by its output limit (`finish_reason=length`). One
        # budget for the turn, like the overlong retry above.
        length_continues_left = 2
        # Host, 2026-12-17: the output budget a continued round asks for, 0 while
        # every round runs at the profile's own `max_tokens`. Raised on each cut by
        # `_widened_output_budget` — continuing at the budget that was just spent
        # was measured to repeat the round that failed.
        length_output_budget = 0
        # Content-risk L2 (rant 2026-09-29T15:55:44.643795+08:00): the L1 ladder
        # inside the LLM client replaces codepoints and spaces the text out — a
        # cure for one *class* of trigger, and the rant that measured it says so
        # in its own words (a word or a phrase is not a codepoint). When the
        # ladder is spent and the refusal survives, the only cure left is to take
        # the offending record out of the history and re-send the round. One
        # budget for the whole turn, like the shrink above, and for the same
        # reason: a retry that also fails has to report, not loop.
        content_risk_scrubs_left = 1
        while True:
            if round_num > self._max_tool_rounds:
                # P1 (rant 21:55:37): round budget exhausted but messages
                # still queued — process them with a fresh round budget
                # instead of stranding them; only fall back to the
                # "Exceeded maximum" error when the queue is empty.
                _n, _ask = await self._inject_pending_messages(session, messages)
                if _n:
                    force_ask = _ask
                    round_num = 1
                    continue

                # Exceeded max tool rounds
                logger.warning("max tool rounds (%d) exceeded for task %s",
                               self._max_tool_rounds, req.id)
                await self._broadcast(session.session_id, {
                    "request_id": req.id,
                    "content": f"Exceeded maximum tool call rounds ({self._max_tool_rounds}).",
                    "done": True,
                    "delta": False,
                    "session_id": session.session_id,
                })

                # Fire-and-forget: reflect on whether to save memories
                self._maybe_reflect_memory(
                    session, req.prompt, full_content, turn_tool_names,
                )
                return

            tools_openai = tools_base
            # Check for cancellation between rounds
            if cancel_event and cancel_event.is_set():
                logger.info("tool loop cancelled by client at round %d", round_num)
                await self._broadcast(session.session_id, {
                    "request_id": req.id,
                    "content": "",
                    "done": True,
                    "cancelled": True,
                    "session_id": session.session_id,
                })
                return

            # P1 queue-injection: drain pending at the round boundary (after
            # this round's tools, before the next LLM request — codex steer).
            _injected, _ask = await self._inject_pending_messages(session, messages)
            if _ask or force_ask:
                tools_openai = []
            force_ask = False

            logger.debug("tool loop round %d: %d messages, %d tools",
                         round_num, len(messages), len(tools_openai))

            # Issue #2959: one frame per round, carrying the round number. It is sent at
            # the round's *start*, so the band's counter moves when a round begins rather
            # than when one ends — a client watching a slow round sees that it is on
            # round 4, not that it is still on round 3.
            #
            # The turn's cumulative tokens used to ride here and do not any more (rant
            # 2026-11-19T09:31:00): that figure answered "what has this turn spent" while
            # the host was asking "what have I spent today", and it restarted with every
            # session switch and GUI restart. The spend is the `usage_window` request's
            # now — one ledger, the last 24 hours, kept by the daemon.
            await self._broadcast(session.session_id, {
                "type": "turn_progress",
                "session_id": session.session_id,
                "request_id": req.id,
                "round": round_num,
            })

            # Auto-compact: if token count exceeds threshold, compact before this round
            if self.llm.config.auto_compact_threshold > 0.0:
                estimated = self._estimate_tokens(messages, tools_openai)
                # Rant 2026-08-23T13:28:50: usage-anchored projection —
                # last real prompt_tokens from the API + only the estimate
                # delta since then. The local estimator systematically
                # undercounts CJK/JSON (148K est vs 222K real observed), so a
                # pure estimate drifts and auto-compact never fires. Anchoring
                # keeps the error in the delta only.
                anchor = self._usage_anchors.get(session.session_id)
                if anchor is not None and estimated >= anchor[1]:
                    projected = anchor[0] + (estimated - anchor[1])
                else:
                    # No anchor yet (first round) or surface shrank below the
                    # anchor baseline (post-compact): fall back to the plain
                    # estimate — the anchor baseline is stale in that case.
                    projected = estimated
                    # Rant 2026-08-24T02:06:34: fail LOUD when the anchor is
                    # missing for an established session — first round and the
                    # post-compact re-anchor round are legitimate; any other
                    # missing anchor means the provider stopped returning
                    # prompt_tokens, silently regressing the gate to
                    # estimator-only (the exact #946 failure mode: 148K est
                    # vs 222K real, gate never fired).
                    self._warn_missing_usage_anchor(session, messages, estimated)
                trigger_at = int(
                    self._active_choice().context_window
                    * self.llm.config.auto_compact_threshold
                )
                if projected > trigger_at:
                    logger.info(
                        "auto-compact triggered: ~%d tokens (est=%d, anchor=%s) > %d (threshold=%.0f%%)",
                        projected, estimated, anchor, trigger_at,
                        self.llm.config.auto_compact_threshold * 100,
                    )
                    # Notify client (broadcast to all session subscribers)
                    await self._broadcast(session.session_id, {
                        "type": "compact_result",
                        "session_id": session.session_id,
                        "messages_compacted": 0,
                        "summary": f"Auto-compacting... (context ~{projected} tokens, threshold {trigger_at})",
                        "auto": True,
                    })
                    try:
                        records = session._read_history()
                        # The list this round was about to send is the prefix the
                        # compact reuses: same system prompt, same history, same
                        # tool table, so the provider serves all of it from its
                        # prompt cache and only the instruction at the tail is
                        # new. `projected` is the reading that triggered this.
                        summary = await self._compact_with_fallback(
                            session, records, source="auto-compact",
                            messages=messages, tools=tools_openai,
                            live_tokens=projected,
                        )
                        count = session.compact(
                            summary,
                            keep_recent=5,
                            max_tail_chars=self._retained_tail_budget_chars(),
                        )
                        logger.info("auto-compact done: %d messages compacted", count)
                        # Surface shrank below the anchor baseline — drop the
                        # stale usage anchor so the next round re-anchors from
                        # a fresh estimate (rant 2026-08-23T13:28:50).
                        self._usage_anchors.pop(session.session_id, None)
                        # Rant 2026-08-24T02:06:34: remember the drop was
                        # intentional — the next round's anchor-less fallback
                        # is then legitimate, not a silent provider-usage loss.
                        self._usage_anchor_dropped_by_compact.add(session.session_id)
                        await self._broadcast(session.session_id, {
                            "type": "compact_result",
                            "session_id": session.session_id,
                            "messages_compacted": count,
                            "summary": summary,
                            "auto": True,
                        })
                        # Rebuild messages from compacted history
                        history_messages = session.get_messages_for_llm()
                        messages = [
                            {"role": "system", "content": system_prompt},
                            *history_messages,
                            {"role": "user", "content": req.prompt},
                        ]
                        self._inject_context_message(session, messages)
                    except Exception:
                        logger.exception("auto-compact failed")

            # Issue #2683: built here, after every rebuild above (pending
            # injection, auto-compact, the overlong and content-risk retries),
            # so the request is derived from the list this round actually starts
            # from — nothing is left over from the previous one.
            request_messages = _with_batch_call_nudge(
                messages, previous_round_tool_calls
            )

            # Streaming call to LLM
            content_parts: list[str] = []
            reasoning_parts: list[str] = []  # think block, llm.jsonl only (rant 2026-08-18T09:43:23)
            tc_by_index: dict[int, dict] = {}
            final_finish = None
            final_usage: dict | None = None

            # One record per round, owned by this call (issue #3225). The client is
            # shared by every session in the server, so reading its state after the
            # round is what wrote another session's request body into llm.jsonl.
            exchange: dict = {}

            try:
                # Host, 2026-12-17: a continued round must not be the request that
                # just hit the limit. The raise rides only when there is one, so a
                # round with no cut sends the profile's own budget unchanged.
                stream_kwargs: dict = {}
                if length_output_budget:
                    stream_kwargs["max_tokens"] = length_output_budget
                async for delta in self.llm.chat_stream(
                    request_messages, tools=tools_openai, exchange=exchange,
                    **stream_kwargs,
                ):
                    # Check for cancellation mid-stream (ESC in client)
                    if cancel_event and cancel_event.is_set():
                        raise asyncio.CancelledError()

                    c = delta.get("content")
                    if c:
                        content_parts.append(c)
                        await self._broadcast(session.session_id, {
                            "request_id": req.id,
                            "content": c,
                            "done": False,
                            "delta": True,
                            "session_id": session.session_id,
                        })

                    # Accumulate reasoning (think) — NOT broadcast, NOT persisted
                    # into session messages; only lands in the llm.jsonl response
                    # record via _log_llm_exchange (rant 2026-08-18T09:43:23).
                    r = delta.get("reasoning")
                    if r:
                        reasoning_parts.append(r)

                    # Track accumulated tool calls for finalization
                    tcs = delta.get("tool_calls")
                    if tcs:
                        for tc in tcs:
                            idx = tc.get("index", 0) if "index" in tc else 0
                            tc_by_index[idx] = tc

                    fr = delta.get("finish_reason")
                    if fr:
                        final_finish = fr

                    usage = delta.get("usage")
                    if usage:
                        final_usage = usage
            except asyncio.CancelledError:
                logger.info("tool loop cancelled mid-stream in round %d", round_num)
                await self._broadcast(session.session_id, {
                    "request_id": req.id,
                    "content": "",
                    "done": True,
                    "cancelled": True,
                    "session_id": session.session_id,
                })
                return
            except Exception as e:
                logger.exception("LLM stream error in round %d", round_num)
                # Request-level shrink-and-retry (issue #1336, item 2). Two
                # conditions, both factual rather than cautious:
                #   * nothing was streamed yet — re-sending a round whose partial
                #     text already reached the client would show that text twice,
                #     and a half-executed tool call is worse than a retry;
                #   * the budget is per turn, so the retry cannot loop.
                # Content-risk L2 (rant 2026-09-29T15:55:44.643795+08:00). The
                # refusal reaches here only after the client's own ladder
                # (`CONTENT_RISK_LADDER`) has spent every rung: escape the astral
                # codepoints, then space the text out. Both are cures for one
                # class of trigger, and the rant that measured them says so — a
                # word or a phrase is neither, so the refused payload comes back
                # unchanged. The one remedy that works for a word is to find the
                # record that carries it and take it out of the history, which is
                # what `content_risk_probe` does: a bisection (log2(n) provider
                # questions, out of band) names the record, the record and its
                # tool round are dropped, and the round is re-sent once against
                # the scrubbed history.
                #
                # The conditions are the same two the shrink above uses, and for
                # the same reasons: a partial answer already reached the client,
                # and the budget is per turn.
                if (
                    content_risk_scrubs_left > 0
                    and not content_parts
                    and not tc_by_index
                    and classify_llm_error(e) == CONTENT_RISK
                ):
                    content_risk_scrubs_left -= 1
                    scrub = await self._scrub_content_risk_record(
                        session, system_prompt,
                    )
                    if scrub is not None:
                        rebuilt, result = scrub
                        logger.warning(
                            "round %d: the provider refused the request's text; "
                            "located record %s (%d probe(s)) and removed %d "
                            "record(s) — re-sending the round",
                            round_num, result.index, result.probes, result.removed,
                        )
                        messages = rebuilt
                        await self._broadcast(session.session_id, {
                            "type": "compact_result",
                            "session_id": session.session_id,
                            "messages_compacted": result.removed,
                            "summary": (
                                "The provider's content filter refused this "
                                "session's history. The offending record was "
                                f"located ({result.probes} probe(s)) and removed "
                                f"({result.removed} record(s)); the round is "
                                "being sent again."
                            ),
                            "auto": True,
                        })
                        continue
                if (
                    overlong_retries_left > 0
                    and not content_parts
                    and not tc_by_index
                    and is_overlong_error(e)
                ):
                    overlong_retries_left -= 1
                    shrunk = await self._shrink_for_overlong_retry(
                        session, system_prompt, source="overlong-retry",
                    )
                    if shrunk is not None:
                        messages, compacted = shrunk
                        logger.warning(
                            "round %d: the provider rejected the request as overlong "
                            "(%s) — compacted %d message(s), re-sending the round once",
                            round_num, type(e).__name__, compacted,
                        )
                        await self._broadcast(session.session_id, {
                            "type": "compact_result",
                            "session_id": session.session_id,
                            "messages_compacted": compacted,
                            "summary": "Context was too long for the provider "
                                       "(request rejected) — compacted and retrying.",
                            "auto": True,
                        })
                        continue
                # A content-filter refusal is not a configuration problem, so the
                # generic frame's "Check the active profile" sends the
                # host after the wrong thing. The refusal travels as its own
                # sentence, which names what happened and which retries were
                # already spent (rant 2026-09-28T16:58:08, requirement D).
                #
                # A refusal that carries the provider's own sentence is the same
                # shape and gets the same treatment: the advice is *one* remedy,
                # and it is the right one only while nobody has said what failed.
                # A balance refusal printed as "check your config" sends the host
                # to edit a file that was never wrong — the account was empty. The
                # question is asked of `llm.py` (`carries_provider_reason`), never
                # re-derived here from the message's spelling.
                error_text = str(e)
                if CONTENT_FILTER_ERROR in error_text:
                    # The ladder being spent is one abort, and *a run* of them is
                    # the fact worth reporting (rant 2026-09-28T15:57:31,
                    # requirement L3): the generic `logger.exception` above names
                    # the sentence, but only a count tells a host whether they are
                    # looking at one unlucky turn or at a trigger that has been
                    # firing for two days. The session is already the logger's
                    # own column, so the run is keyed on it too.
                    logger.error(
                        "round %d: %s — the retry ladder is spent, reporting it",
                        round_num,
                        _abort_run_sentence(
                            self._abort_runs.note(
                                CONTENT_FILTER_FINISH, session.session_id),
                            round_num,
                        ),
                    )
                elif carries_provider_reason(e):
                    # The provider said why: that sentence is the whole remedy.
                    error_text = f"LLM error: {e}"
                else:
                    error_text = f"LLM error: {e}. Check the active profile's [llm] settings"
                await self._broadcast(session.session_id, {
                    "error": error_text,
                })
                # Send done so the client knows the stream is over.
                # Without this, the client stays in its read loop → deadlock.
                await self._broadcast(session.session_id, {
                    "done": True,
                    "request_id": req.id,
                })
                return

            # Rant 2026-08-23T13:28:50 + issue #1078: refresh the usage anchor
            # from the provider's real prompt_tokens + the local estimate of
            # exactly what was sent (`request_messages` is still the sent set
            # here — assistant reply / tool results are appended below, and the
            # issue #2683 reminder is in it because the provider saw it). The
            # next round's auto-compact projection uses this as its base. Every
            # round emits exactly one anchor-bias-heartbeat with an explicit
            # state (anchored=true / anchored=false + reason) so a skipped
            # round is a labeled observation, not an absence.
            # Rant 2026-11-19T09:31:00: this round's real usage goes into the rolling
            # 24-hour ledger before the anchor refresh below reads the same dict, and this
            # is its only writer. A per-turn counter used to sit here; it reset with every
            # session switch and GUI restart, which is why a day's spend could not be read
            # from it.
            self._usage_ledger.record(final_usage, session.session_id)
            self._refresh_usage_anchor(
                session, final_usage, request_messages, tools_openai
            )

            full_content = "".join(content_parts)
            # llm.py yields the ACCUMULATED reasoning snapshot on every chunk
            # (contract: chunk["reasoning"] = full think text so far, see
            # llm.py:366). Appending every snapshot and joining would
            # double-accumulate → O(n²) blowup (29640 chars for 47 real tokens,
            # up to 10MB records in llm.jsonl, rant 2026-08-23T10:15:06). Take the
            # LAST snapshot = complete think text.
            full_reasoning = reasoning_parts[-1] if reasoning_parts else None
            logger.debug("round %d finish: %s, tool_calls=%d, content_len=%d%s",
                         round_num, final_finish, len(tc_by_index), len(full_content),
                         self._format_cache_pct(final_usage))

            # Case 0: the provider's content filter blocked the model's OWN
            # output (rant 2026-09-28T16:58:08). This is not an answer, and it
            # must never be a silent finish. `llm.py` has already walked the
            # retry ladder, so reaching here means either the ladder is spent or
            # the attempt had already streamed text and could not be re-sent —
            # both are things to report. The branch that used to take this case
            # is the "final text answer" one below, which persisted an empty
            # assistant record and called the turn done: the host saw the turn
            # end and not one character of why (34 such responses over two days,
            # every one of them with an empty `content`).
            if final_finish == CONTENT_FILTER_FINISH:
                self._log_llm_exchange(
                    session, [dict(m) for m in messages], tools_openai,
                    full_content, final_finish, final_usage,
                    reasoning=full_reasoning,
                    exchange=exchange,
                )
                logger.error(
                    "%s; %d character(s) had already reached the client and the "
                    "retry ladder is spent — reporting it",
                    _abort_run_sentence(
                        self._abort_runs.note(
                            CONTENT_FILTER_FINISH, session.session_id),
                        round_num,
                    ),
                    len(full_content),
                )
                await self._broadcast(session.session_id, {
                    "request_id": req.id,
                    "error": CONTENT_FILTER_ERROR,
                    "session_id": session.session_id,
                })
                # A terminal frame, for the same reason every other error path
                # sends one: the client's busy flag and the scheduler's recv loop
                # both wait for `done`, and a turn that ends without it wedges
                # them (PR #1669).
                await self._broadcast(session.session_id, {
                    "done": True,
                    "request_id": req.id,
                    "session_id": session.session_id,
                })
                return

            # A round the filter did not block ends any run of aborts by this
            # cause (rant 2026-09-28T15:57:31, requirement L3). The count answers
            # "how many in a row", so a turn that got through makes the next
            # abort the first of a new run rather than the eleventh of an old
            # one. Reached only on the rounds that survive Case 0 above, and
            # `clear` writes nothing when no run is open.
            self._abort_runs.clear(CONTENT_FILTER_FINISH, session.session_id)

            # Case 1: Final text answer — no more tool calls
            if final_finish == "stop" or (final_finish and not tc_by_index):
                # Log LLM response
                self._log_llm_exchange(
                    session, [dict(m) for m in messages], tools_openai,
                    full_content, final_finish, final_usage,
                    reasoning=full_reasoning,
                    exchange=exchange,
                )

                # Host, 2026-12-16: a reply the output limit cut off
                # (`finish_reason=length`) is not a finished answer — the model
                # spent the whole budget on reasoning and wrote nothing (measured
                # 26,719 chars of reasoning, content_len=0), or stopped half-way.
                # Continue the turn instead of reporting: keep what was written,
                # tell the model the previous attempt hit the limit, and let it
                # carry on. Bounded per turn — a model that keeps hitting the
                # limit is reported, never looped.
                if final_finish == "length":
                    if length_continues_left > 0:
                        length_continues_left -= 1
                        partial = full_content or ""
                        # Host, 2026-12-17: the budget this round ran at, and the one
                        # the continue asks for — doubled, capped at the quarter of
                        # the window `_compact_input_budget_tokens` already reserves for the
                        # answer.
                        spent_budget = int(
                            length_output_budget or self.llm.config.max_tokens
                        )
                        length_output_budget = _widened_output_budget(
                            spent_budget, self._active_choice().context_window,
                        )
                        logger.warning(
                            "round %d: the model hit its output limit (finish_reason=length, "
                            "%d character(s) of text, %d of reasoning, %d output tokens) "
                            "— continuing the turn at %d output tokens, %d continue(s) left",
                            round_num, len(partial), len(full_reasoning or ""),
                            spent_budget, length_output_budget, length_continues_left,
                        )
                        if partial:
                            partial_stamp = datetime.now().isoformat()
                            session.append_message({
                                "type": "message",
                                "role": "assistant",
                                "content": partial,
                                "timestamp": partial_stamp,
                            })
                            messages.append({"role": "assistant", "content": partial})
                        note = length_continue_note(
                            spent_budget, bool(partial),
                            _pending_host_message(messages),
                        )
                        session.append_message({
                            "type": "context",
                            "content": note,
                        })
                        messages.append({"role": "user", "content": note})
                        round_num += 1
                        continue
                    if not full_content:
                        logger.error(
                            "round %d: the model produced no text at its output limit "
                            "(finish_reason=length, no tool calls, %d character(s) of "
                            "reasoning) and the continue budget is spent — reporting it",
                            round_num, len(full_reasoning or ""),
                        )
                        await self._broadcast(session.session_id, {
                            "request_id": req.id,
                            "error": LENGTH_LIMIT_ERROR,
                            "session_id": session.session_id,
                        })
                        await self._broadcast(session.session_id, {
                            "done": True,
                            "request_id": req.id,
                            "session_id": session.session_id,
                        })
                        return

                # Case 1a: the round arrived with nothing in it (issue #1723).
                # The branch is entered on the finish reason alone, so an empty
                # `stop` used to be persisted as an assistant record, broadcast as
                # `done` with `content: ""`, and stamped into the completed-round
                # marker — i.e. a round that produced nothing wrote the evidence
                # the #1114 staleness alarm reads as *a round finished*. Report it
                # instead: the same two frames Case 0 sends (the explanation, then
                # the one terminal frame the client's busy flag and the
                # scheduler's recv loop both wait for), and no round-complete
                # stamp, so a silent model can still be told from a working one.
                # `reasoning` may be non-empty here — a model that produced only a
                # think block has still answered with nothing — and its length is
                # named in the log so the two shapes stay distinguishable without
                # ever copying a think block into a log line.
                if not full_content:
                    logger.error(
                        "round %d: the model produced no text "
                        "(finish_reason=%s, no tool calls, %d character(s) of "
                        "reasoning) — reporting it instead of counting the round "
                        "as answered",
                        round_num, final_finish, len(full_reasoning or ""),
                    )
                    await self._broadcast(session.session_id, {
                        "request_id": req.id,
                        "error": EMPTY_ANSWER_ERROR,
                        "session_id": session.session_id,
                    })
                    await self._broadcast(session.session_id, {
                        "done": True,
                        "request_id": req.id,
                        "session_id": session.session_id,
                    })
                    return

                # Persist assistant message. Stamped once here and sent on in the
                # frame below, so the live row's clock is the value a reopen reads
                # out of the record (rant 2026-10-09T09:25:00).
                assistant_stamp = datetime.now().isoformat()
                session.append_message({
                    "type": "message",
                    "role": "assistant",
                    "content": full_content,
                    "timestamp": assistant_stamp,
                })

                # Append the assistant reply to the local messages so the
                # LLM context stays coherent when queued messages are
                # injected after this round (mirrors Case 2's assistant
                # tool_calls message).
                messages.append({"role": "assistant", "content": full_content})

                # P1 (rant 21:55:37): messages queued mid-round (after the
                # round-top drain) must not end the turn — inject and continue.
                # Injection round does not consume the round budget.
                _n, _ask = await self._inject_pending_messages(session, messages)
                if _n:
                    force_ask = _ask
                    continue

                await self._broadcast(session.session_id, {
                    "request_id": req.id,
                    "content": full_content or "",
                    "done": True,
                    "delta": False,
                    "session_id": session.session_id,
                    # The reply's own moment, the same string the record holds
                    # (rant 2026-10-09T09:25:00).
                    "timestamp": assistant_stamp,
                    # rant 21:52:18: authoritative current-context message count.
                    "context_messages": len(messages),
                })

                # Fire-and-forget: reflect on whether to save memories
                self._maybe_reflect_memory(
                    session, req.prompt, full_content, turn_tool_names,
                )
                # Issue #1114: a round GENUINELY completed here (final text
                # answer, no more tool calls) — stamp the completed-round file
                # so the staleness alarm can answer "how long since a
                # completed round". The per-exchange marker was already
                # refreshed by _refresh_usage_anchor, but that only proves
                # this LLM exchange happened, not that the round finished.
                self._touch_planted_fire_round_complete()
                return

            # Case 2: LLM wants to call tools
            if tc_by_index or final_finish == "tool_calls":
                tool_calls = [tc_by_index[i] for i in sorted(tc_by_index.keys())]

                # Log LLM request/response for this tool-call round
                self._log_llm_exchange(
                    session, [dict(m) for m in messages], tools_openai,
                    full_content, final_finish, final_usage,
                    tool_calls=[
                        {"id": tc.get("id", ""), "type": "function",
                         "function": {"name": tc.get("function", {}).get("name", ""),
                                      "arguments": tc.get("function", {}).get("arguments", "")}}
                        for tc in tool_calls
                    ],
                    reasoning=full_reasoning,
                    exchange=exchange,
                )

                # A round the output limit cut mid-call (measured 2026-12-31): the
                # arguments arrived unterminated, so nothing may run — and the
                # continue ladder below Case 1 never saw this shape, because its
                # condition requires the cut round to carry no tool call. Continue
                # the turn instead, at twice the budget, telling the model that the
                # call never ran (`truncated_tool_call_note`).
                cut_call_names = sorted({
                    tc.get("function", {}).get("name", "") or "tool"
                    for tc in tool_calls
                    if _tool_arguments_problem(
                        tc.get("function", {}).get("arguments", ""), final_finish,
                    ) is not None
                })
                if cut_call_names and final_finish == "length" and length_continues_left > 0:
                    length_continues_left -= 1
                    spent_budget = int(
                        length_output_budget or self.llm.config.max_tokens
                    )
                    length_output_budget = _widened_output_budget(
                        spent_budget, self._active_choice().context_window,
                    )
                    logger.warning(
                        "round %d: the model hit its output limit "
                        "(finish_reason=length) while writing the arguments of a "
                        "%s call — nothing ran; continuing the turn at %d output "
                        "tokens, %d continue(s) left",
                        round_num, ", ".join(cut_call_names), length_output_budget,
                        length_continues_left,
                    )
                    if full_content:
                        session.append_message({
                            "type": "message",
                            "role": "assistant",
                            "content": full_content,
                            "timestamp": datetime.now().isoformat(),
                        })
                        messages.append({"role": "assistant", "content": full_content})
                    cut_note = truncated_tool_call_note(spent_budget, cut_call_names)
                    session.append_message({"type": "context", "content": cut_note})
                    messages.append({"role": "user", "content": cut_note})
                    round_num += 1
                    continue

                # Build the assistant message with tool_calls
                assistant_msg: dict = {"role": "assistant", "content": full_content or None}
                openai_tool_calls: list[dict] = []
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    openai_tool_calls.append({
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": fn.get("name", ""),
                            "arguments": fn.get("arguments", ""),
                        },
                    })
                assistant_msg["tool_calls"] = openai_tool_calls
                messages.append(assistant_msg)

                # Persist assistant message WITH embedded tool_calls
                session.append_message({
                    "type": "message",
                    "role": "assistant",
                    "content": full_content,
                    "tool_calls": [
                        {
                            "id": tc.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": tc.get("function", {}).get("name", ""),
                                "arguments": tc.get("function", {}).get("arguments", ""),
                            },
                        }
                        for tc in tool_calls
                    ],
                })

                # Execute each tool.  tool_calls are already embedded in the
                # assistant message above, so we only persist tool_results here.
                # One batch, one computation (rant 2026-10-20T12:22:21): the label for
                # every call of this response is decided before the loop, so the frame
                # carries a finished string and no client has to count anything.
                call_labels = _tool_call_labels(openai_tool_calls)
                # The model numbers the calls it wants to run together
                # (`batch_num`, injected into every tool's schema by
                # `ToolRegistry.to_openai_tools`). The daemon runs the numbered
                # batches lowest number first, waits for each, and runs the
                # un-numbered calls after them one at a time in written order
                # (`plan_batches`). The number is scheduling alone, so it is
                # read from the arguments here and stripped before any tool
                # sees them.
                parsed_args: list[dict] = []
                for tc in openai_tool_calls:
                    raw = tc["function"]["arguments"]
                    try:
                        parsed = json.loads(raw) if raw else {}
                    except json.JSONDecodeError:
                        parsed = {}
                    parsed_args.append(parsed if isinstance(parsed, dict) else {})
                batches = plan_batches(list(enumerate(parsed_args)))
                for parsed in parsed_args:
                    parsed.pop(BATCH_NUM_PARAM, None)

                outcomes: dict[int, tuple[ToolResult, float]] = {}
                for batch in batches:
                    got = await asyncio.gather(*(
                        self._execute_tool_call(
                            tc=openai_tool_calls[i],
                            args=parsed_args[i],
                            call_label=call_labels[i],
                            session=session,
                            req=req,
                            turn_tool_names=turn_tool_names,
                            turn_tool_set=turn_tool_set,
                            finish_reason=final_finish,
                        )
                        for i in batch
                    ))
                    for i, (result, elapsed) in zip(batch, got):
                        outcomes[i] = (result, elapsed)

                for call_index, tc in enumerate(openai_tool_calls):
                    tc_id = tc["id"]
                    tc_name = tc["function"]["name"]
                    result, elapsed = outcomes[call_index]
                    # Persist tool_result (tool_calls are already in the
                    # assistant message, no separate tool_call record needed).
                    session.append_message({
                        "type": "tool_result",
                        "tool_name": tc_name,
                        "tool_call_id": tc_id,
                        "content": result.content,
                        "error": result.error,
                        "elapsed": elapsed,
                    })

                    # Add tool result to conversation
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": self._tool_content_for_llm(result.content),
                    })

                    # Notify client of result (broadcast to all session subscribers)
                    await self._broadcast(session.session_id, {
                        "type": "tool_end",
                        # Names its own session, for the same reason as `tool_start`
                        # above (rant 2026-11-24T14:29:19): a card opened by a frame
                        # addressed to one session and closed by one the client
                        # attributed to another is a card that never closes.
                        "session_id": session.session_id,
                        "request_id": req.id,
                        "tool_name": tc_name,
                        "tool_call_id": tc_id,
                        "content": result.content,
                        "error": result.error,
                        "elapsed": elapsed,
                    })

                # Issue #2683: this response's own count, recorded for the next
                # request only. The reminder is owed to a round below the rule's
                # shape, so five or more clears it as surely as an empty round
                # does.
                previous_round_tool_calls = len(openai_tool_calls)

                # Log LLM request for this round (before continuing).
                # Tool rounds consume the round budget; injection rounds do
                # not (they `continue` from the stop / Case 3 branches
                # without incrementing).
                round_num += 1
                continue

            # Case 3: Max tokens or other stop — done
            self._log_llm_exchange(
                session, [dict(m) for m in messages], tools_openai,
                full_content, final_finish, final_usage,
                reasoning=full_reasoning,
                exchange=exchange,
            )

            # Persisted and framed from one stamp: the live row's time and the
            # time a reopen reads out of the record are the same string, by
            # construction rather than by two clocks agreeing (rant
            # 2026-10-09T09:25:00).
            assistant_stamp = datetime.now().isoformat()
            session.append_message({
                "type": "message",
                "role": "assistant",
                "content": full_content,
                "timestamp": assistant_stamp,
            })

            # Append the assistant reply to the local messages so the LLM
            # context stays coherent when queued messages are injected
            # after this round.
            messages.append({"role": "assistant", "content": full_content})

            # P1 (rant 21:55:37): messages queued mid-round must not end the
            # turn — inject and continue (injection round does not consume
            # the round budget).
            _n, _ask = await self._inject_pending_messages(session, messages)
            if _n:
                force_ask = _ask
                continue

            await self._broadcast(session.session_id, {
                "request_id": req.id,
                "content": full_content or "",
                "done": True,
                "delta": False,
                "session_id": session.session_id,
                # The moment the record was written, not a client's receipt time:
                # a client that reopens the session must show this same value
                # (rant 2026-10-09T09:25:00).
                "timestamp": assistant_stamp,
                # rant 21:52:18: current LLM context size (system + history +
                # user + all tool results + assistant replies) — authoritative
                # for the TUI status bar message count.
                "context_messages": len(messages),
            })

            # Fire-and-forget: reflect on whether to save memories
            self._maybe_reflect_memory(
                session, req.prompt, full_content, turn_tool_names,
            )
            # Issue #1114: max-tokens/other-stop with the final answer
            # persisted + broadcast = a genuinely completed round — stamp the
            # completed-round file (see Case 1; NOT done on the cancellation /
            # stream-error / max-rounds exits above).
            self._touch_planted_fire_round_complete()
            return

    def _log_llm_exchange(
        self, session: Session, messages, tools,
        content: str, finish_reason: str = "stop",
        usage=None, tool_calls=None,
        reasoning: str | None = None,
        exchange: dict | None = None,
    ) -> None:
        """Log a complete LLM request/response exchange to the session.

        Centralizes the identical append_llm patterns from _run_tool_loop,
        ensuring consistent logging format.

        ``exchange`` is the record the caller passed to the very call being
        logged (``chat(..., exchange=…)`` / ``chat_stream(..., exchange=…)``).
        It carries this request's body, HTTP status and response headers, and
        nothing else can: the client is shared by every session, so its own
        state describes whichever request wrote last (issue #3225). A call made
        without one logs an empty payload rather than someone else's.

        ``reasoning`` (rant 2026-08-18T09:43:23) is written ONLY into the
        response record (when the model produced a think block); the request
        record stays untouched so llm.jsonl history/context is not bloated.
        """
        session.append_llm({
            "type": "request",
            "model": self.llm.config.model,
            "messages": messages,
            "tools": tools,
            "payload": (exchange or {}).get("payload", {}),
        })
        response: dict = {
            "type": "response",
            "content": content,
            "finish_reason": finish_reason,
            "http_status": (exchange or {}).get("status", 0),
            "response_headers": (exchange or {}).get("headers", {}),
        }
        if usage is not None:
            response["usage"] = usage
        if tool_calls is not None:
            response["tool_calls"] = tool_calls
        if reasoning is not None:
            response["reasoning"] = reasoning
        session.append_llm(response)

    @staticmethod
    def _format_cache_pct(usage: dict | None) -> str:
        """Return '", cache N%"' when prompt-cache usage is visible, else ''.

        Cache visibility (rant 2026-08-23T09:17:14): hit rate = hit / (hit+miss)
        with miss derived as prompt_tokens - cache_hit_tokens per the provider
        schema (prompt_tokens = hit + miss); shown only when hit+miss > 0.
        Endpoints that do not report caching yield '' so the log line format
        stays unchanged (no new fields, no cache suffix).
        """
        if not usage:
            return ""
        hit = usage.get("cache_hit_tokens")
        prompt = usage.get("prompt_tokens")
        if not isinstance(hit, (int, float)) or not isinstance(prompt, (int, float)):
            return ""
        if hit <= 0 or prompt <= 0 or prompt < hit:
            return ""
        pct = round(hit / prompt * 100)
        return f", cache {pct}%"

    @property
    def _usage_ledger(self) -> UsageLedger:
        """The rolling 24-hour ledger, resolved per call (rant 2026-11-19T09:31:00).

        Resolved rather than held on the server. A ledger built in `__init__` would follow
        every test that drives a tool loop into the HOST's file, and that file is the one
        the host reads to see what a day cost; `_USAGE_LEDGER_PATH` is the seam that keeps
        a test on its own.
        """
        return UsageLedger(_USAGE_LEDGER_PATH)

    # ── Token estimation helpers ──────────────────────────────

    def _build_context_message(self, session: Session) -> dict | None:
        """Return a user-role context message: the clock, the write boundary, memory.

        Rant 2026-08-23T13:54:14: the system prompt prefix must stay
        byte-stable for prompt caching (current_time used to be rendered into
        it — every request invalidated the whole prefix, round 1 always a full
        miss). Dynamic context now lives as a trailing user message injected
        before the user's prompt. The snapshot text is frozen for
        ``context_refresh_interval_ms`` (0 = always fresh), so consecutive
        requests within the window send byte-identical context and the
        prefix stays cached; after the window the time refreshes.

        The memory indexes joined it on 2026-10-15 for the same reason and by the
        same argument (rant 2026-10-15T12:57:39, issue #2292): they are the other
        part of the block that changes while a session works, so rendering them
        into the prefix made every memory write a cache miss. Unlike the clock they
        are appended *outside* the frozen snapshot — see `_memory_context_block`.
        """
        interval_ms = getattr(self.llm.config, "context_refresh_interval_ms", 0)
        now = datetime.now().astimezone()
        text = f"[context] Current time: {now.isoformat(timespec='seconds')}"
        last = self._context_snapshots.get(session.session_id)
        if last is not None and interval_ms > 0:
            last_text, last_ts = last
            if (time.time() * 1000 - last_ts) < interval_ms:
                text = last_text  # within refresh window — keep frozen snapshot
        self._context_snapshots[session.session_id] = (text, time.time() * 1000)
        boundary = self._writable_boundary_line(session)
        if boundary:
            text = f"{text}\n{boundary}"
        # The memory indexes ride here for the reason the clock does, and *after* the
        # freeze for the reason the boundary line is: a memory written inside the
        # refresh window must be visible in the very next round, not at its end.
        # The life section rides here for both of the reasons the two lines above
        # it ride here: it changes while a session works (a judge writes a score at
        # any moment), so rendering it into the system prefix would make every write
        # a cache miss; and it is appended *outside* the freeze, so a value written
        # inside the refresh window is readable in the very next round rather than
        # at the window's end.
        life = self._life_context_block(session)
        if life:
            text = f"{text}\n{life}"
        memory = self._memory_context_block(session)
        if memory:
            text = f"{text}\n\n{memory}"
        return {"role": "user", "content": text}

    def _install_life_judge(self) -> None:
        """Give the judge agent a directory and a row, once.

        The judge is an agent like any other — a directory the register points at —
        so "add a built-in agent" is a directory plus a row, and nothing else. It is
        written here rather than seeded into the register's file because the register
        is a record of directories that exist on *this* host, and an installed copy of
        it would name a path for one installation everywhere.

        Idempotent by the row's name, not by the directory: ``mkdir`` on an existing
        directory is a no-op, while a second ``upsert`` would move an existing judge
        row's path and restamp its ``last_active`` on every boot — which is the one
        field that answers "has this agent been doing anything".

        The register is the one the daemon **reads** — ``register_for_reading`` — and
        not the name it belongs at. Two reasons, and the second is the one CI found:
        a host whose register still carries its pre-rename name would get a second
        file that no reader ever opens, and the suite redirects *that* seam, so a test
        reaching ``serve()`` writes a throwaway register of its own. The name-based
        call resolved past the redirect into the host's ``~/.emrg/global/agents.yml``, where
        the config guard refused the write — killing the serve task before it
        published its token, so fifteen serving tests across three files failed on
        the aftermath instead of on a message naming this line.

        A failure is logged and nothing else: a host whose config directory cannot be
        written loses the judge, not the daemon.
        """
        directory = judge_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            registry = AgentRegistry(register_for_reading())
            if any(r.get("name") == JUDGE_AGENT_NAME for r in registry.entries()):
                return
            registry.upsert(JUDGE_AGENT_NAME, str(directory))
            logger.info("life: registered the judge agent %r at %s",
                        JUDGE_AGENT_NAME, directory)
        except OSError:
            logger.warning("life: could not install the judge agent at %s",
                           directory, exc_info=True)

    def _life_context_block(self, session: Session) -> str:
        """This session's agent's life value as the per-round context carries it.

        The session's own agent is the row whose ``path`` is this session's working
        directory — the same join the register itself states, read from the side
        that is already in hand. A session in a directory no row names (a sub-agent
        runs in its own) answers ``""``: there is no agent there to have a life, and
        inventing a section for it would report a value about nothing.

        Read fresh every round rather than cached with the clock. A cache is what
        the freeze above is, and the whole point of this section is that a score
        written a second ago is visible now.
        """
        try:
            rows = AgentRegistry(register_for_reading()).entries()
        except OSError:  # pragma: no cover - a path that cannot be read is no agent
            return ""
        cwd = str(session.cwd)
        row = next((r for r in rows if str(r.get("path")) == cwd), None)
        if row is None:
            return ""
        return life_section(row)

    def _memory_context_block(self, session: Session) -> str:
        """The memory indexes as the per-round context carries them, or ``""``.

        Rant 2026-10-15T12:57:39 (issue #2292): the indexes used to be rendered into
        the system prefix, so writing a memory moved the bytes a provider's prompt
        cache matches on — and everything behind them. Moving them here is the
        placement `current_time` took on 2026-08-23 (rant 2026-08-23T13:54:14): a
        trailing user message, rebuilt every round, leaving the prefix untouched.

        Both indexes go through `_collect_memory_data`, so an index that cannot be
        read still reaches the session as the same notice it always did — the section
        is not silently dropped (see `_index_for_prompt`).
        """
        data = self._collect_memory_data(session)
        if not data:
            return ""
        parts: list[str] = [
            "## Memory index (re-read every round; it is kept out of the system "
            "prefix so that writing a memory does not invalidate the prompt cache)"
        ]
        for body_key, title, dir_key, path_key in (
            ("agent_memory_index", "Agent Memory (long-term, cross-session)",
             "agent_memory_dir", "agent_memory_index_path"),
            ("session_memory_index", "Session Memory (this session only)",
             "session_memory_dir", "session_memory_index_path"),
        ):
            body = data.get(body_key)
            if not body:
                continue
            parts.append(
                f"### {title}\nDirectory: `{data[dir_key]}/`\n"
                f"Index: `{data[path_key]}`\n\n{body}"
            )
        return "\n\n".join(parts)

    @staticmethod
    def _writable_boundary_line(session: Session) -> str:
        """The session's host-named writable roots as one context line.

        Rant 2026-10-09T09:43:39 §8. Until this existed, the model's only channel
        to the writable boundary was the denial text it read *after* a refused
        write — so a session whose host had named a root learned about it by
        failing. The line closes that.

        Two choices are deliberate. It is appended **outside** the frozen
        snapshot above: the freeze exists so consecutive requests within
        ``context_refresh_interval_ms`` send byte-identical context for the prompt
        cache's sake, and a host who names a root mid-window must not have to wait
        for the window to expire before the boundary moves — the freeze is about
        the clock, not about the boundary. And it is silent when the session
        carries no extra roots: the tier's own boundary is the workspace plus the
        temp areas, which the prompt already places by naming the cwd, so a line
        restating it would be noise in every session that never used this feature.

        :param session: the session whose turn is being built.
        :returns: the context line, or ``""`` when the session names no root.
        """
        policy = resolve_policy(
            mode=resolve_client_tier(session),
            workspace_root=str(session.cwd),
            session_id=session.session_id,
            extra_grants=session.sandbox_grants,
            withheld_roots=session.sandbox_withheld,
        )
        # What actually applies, not what is stored: `granted_grants` is empty at
        # `read-only`, so a line built from the stored list would tell the model
        # it may write where the fence will refuse it. The installation's
        # defaults are included and labelled, because a model that does not know
        # a directory is writable wastes the turn proving it either way.
        granted = {grant.target for grant in granted_grants(policy)}
        grants = [
            grant for grant in stored_grants(policy)
            if grant.target in granted
        ]
        if not grants:
            return ""
        listed = ", ".join(
            f"{grant.target!r} ({grant.kind}, {grant.source})" for grant in grants
        )
        return (
            "[context] This session may also write (equal to the workspace for "
            f"writing): {listed} — you cannot add to or widen these."
        )

    def _inject_context_message(
        self, session: Session, messages: list[dict], ctx: dict | None = None
    ) -> None:
        """Insert the dynamic-context message before the user prompt.

        Keeps the final user turn as the actual instruction while the context
        (time snapshot) rides in the message stream right after history.

        ``ctx`` is the message to insert when the caller already built it. The
        turn's opener builds it once, persists that text as a ``context`` record
        and passes the very same dict here, so what a later turn's rebuild
        reproduces is byte-for-byte what was sent (issue #2311). The other
        callers — the auto-compact rebuild, the overlong retry and the
        content-risk probe — build their own, because their history is not the
        one the turn was opened on.

        Rant 2026-09-20T18:33:52: the frame goes immediately before a *final
        user message*, or at the very end -- never inside an assistant
        ``tool_calls`` / ``tool`` pair. The overlong-retry rebuild
        (:meth:`_shrink_for_overlong_retry`) is ``system + history``, and at
        that moment history's tail is the tool result of the round the provider
        rejected; putting the frame before that last element put a user message
        between the assistant's ``tool_calls`` and its answer, so the provider
        answered 400 "assistant message with 'tool_calls' must be followed by
        tool messages" and the retry that was meant to rescue the turn killed
        it. The two shapes that do end in a user message (round 1, and the
        auto-compact rebuild) are placed exactly as before, so the frame still
        rides right after history and the byte-stable system prefix is left
        alone.
        """
        ctx = ctx if ctx is not None else self._build_context_message(session)
        if ctx is None:
            return
        if messages and messages[-1].get("role") == "user":
            messages.insert(-1, ctx)
        else:
            messages.append(ctx)

    @staticmethod
    def _count_chars_for_tokens(text: str) -> int:
        """Estimate token count for a string, accounting for CJK vs ASCII.

        CJK characters consume ~1.5-2 chars/token (DeepSeek/OpenAI tokenizers).
        ASCII/English/code consumes ~4 chars/token.
        Using a flat 'len // 3' underestimates Chinese by ~2x, which can cause
        auto-compact to miss its trigger window.

        Returns estimated token count.
        """
        cjk = 0
        ascii_chars = 0
        for ch in text:
            cp = ord(ch)
            # CJK Unified Ideographs + Extensions + Compat, CJK Symbols, Kana, Hangul
            if (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or
                0x20000 <= cp <= 0x2A6DF or 0xF900 <= cp <= 0xFAFF or
                0x2F800 <= cp <= 0x2FA1F or 0x3000 <= cp <= 0x303F or
                0x3040 <= cp <= 0x309F or 0x30A0 <= cp <= 0x30FF or
                0xAC00 <= cp <= 0xD7AF or 0xFF00 <= cp <= 0xFFEF):
                cjk += 1
            else:
                ascii_chars += 1
        return (cjk // 2) + (ascii_chars // 4)

    def _invalidate_usage_anchors_on_switch(self) -> None:
        """Drop every usage anchor when the active model/provider changes.

        Community feedback 2026-08-26T18:21:30 (Dev.to comment 3dh3g): the
        anchor is keyed by session_id only, so a mid-session model switch
        would agent the OLD provider's real prompt_tokens + the NEW
        estimate delta — a mixed base that can silently miss the auto-compact
        gate across providers (the #946 failure mode). Invalidate anchors and
        any pending drift window, and mark sessions so the fail-LOUD
        missing-anchor warning treats the switch round as a legitimate
        re-anchor round (the next response re-anchors from the new
        provider's real prompt_tokens).
        """
        switched = set(self._usage_anchors)
        self._usage_anchors.clear()
        self._missing_anchor_est.clear()
        self._usage_anchor_dropped_by_switch.update(switched)

    def _warn_missing_usage_anchor(
        self, session, messages: list[dict], estimated: int
    ) -> None:
        """Warn once per session when auto-compact loses its usage anchor.

        Rant 2026-08-24T02:06:34: the #946 usage-anchored projection must
        fail LOUD about anchor-less fallback. Legitimate anchor-less states:
        the session's first round (no assistant turn yet — nothing anchored)
        and the round immediately after a compaction (anchor deliberately
        dropped; the next LLM response re-anchors it). Any other missing
        anchor means the provider stopped returning prompt_tokens — the gate
        silently reverts to estimator-only gating, the exact #946 failure
        mode (observed 148K est vs 222K real, gate never fired). Log once
        per session so the regression is observable without per-round spam.
        """
        # First round: no assistant turn yet — nothing anchored, normal.
        if not any(m.get("role") == "assistant" for m in messages):
            return
        # Post-compact re-anchor round: anchor deliberately dropped; consume
        # the marker so a SECOND consecutive anchor-less round (provider
        # still silent) warns on the next round.
        if session.session_id in self._usage_anchor_dropped_by_compact:
            self._usage_anchor_dropped_by_compact.discard(session.session_id)
            return
        # Model/provider switch round: anchor deliberately invalidated by
        # _invalidate_usage_anchors_on_switch (Dev.to 3dh3g) — consume the
        # marker so the NEXT anchor-less round warns if the new provider is
        # also silent.
        if session.session_id in self._usage_anchor_dropped_by_switch:
            self._usage_anchor_dropped_by_switch.discard(session.session_id)
            return
        if session.session_id in self._warned_missing_usage_anchor:
            return  # already warned once for this session
        self._warned_missing_usage_anchor.add(session.session_id)
        loss_ts = datetime.now().astimezone().isoformat()
        loss_model = self.llm.config.model
        loss_provider = _provider_slug(self.llm.config.base_url)
        # Issue #1011 (heinrichneb): a loss window without provider identity is
        # half a counter — after a mid-session model switch the drift file must
        # say WHICH provider went silent. Store the loss-time identity so a
        # later anchor_drift can attribute the window.
        self._missing_anchor_est[session.session_id] = (
            estimated, loss_ts, loss_model, loss_provider,
        )
        try:
            _append_usage_anchor_event({
                "type": "anchor_loss",
                "timestamp": loss_ts,
                "session": session.session_id,
                "est": estimated,
                "model": loss_model,
                "provider": loss_provider,
            })
        except OSError as exc:
            logger.warning("usage-anchor stats append failed: %s", exc)
        logger.warning(
            "auto-compact: usage anchor missing for established session %s "
            "(est=%d) — provider not returning prompt_tokens; gate is "
            "estimator-only (rant 2026-08-23T13:28:50 regression risk, "
            "observed 148K est vs 222K real). Check provider usage reporting.",
            session.session_id, estimated,
        )

    def _record_anchor_drift(self, session, real_pt: int) -> None:
        """Measure estimator drift after an anchor-loss window (community
        feedback 2026-08-26T07:18:29 — heinrichneb: the post-compact
        estimator-only round's worst case must be measured, not assumed).

        When a session that lost its usage anchor finally re-anchors on a
        provider-reported prompt_tokens, append an anchor_drift event
        (est_at_loss, real_after, delta) so the estimator's drift — the
        #946 148K-vs-222K failure mode — is countable over time instead
        of anecdotal. One measurement per loss window.
        """
        stored = self._missing_anchor_est.pop(session.session_id, None)
        if not stored:
            return
        est_before, loss_ts, loss_model, loss_provider = stored
        try:
            _append_usage_anchor_event({
                "type": "anchor_drift",
                "session": session.session_id,
                "est_at_loss": est_before,
                "real_after": real_pt,
                "delta": real_pt - est_before,
                "loss_ts": loss_ts,
                # Issue #1011: attribute the window — who went silent
                # (loss identity) vs who re-anchored (current identity).
                "loss_model": loss_model,
                "loss_provider": loss_provider,
                "model": self.llm.config.model,
                "provider": _provider_slug(self.llm.config.base_url),
            })
        except OSError as exc:
            logger.warning("usage-anchor stats append failed: %s", exc)

    def _touch_planted_fire_marker(self) -> None:
        """Issue #1086: persist the last-heartbeat timestamp to the planted-
        fire marker file (single overwritten line, not append-only). Its event
        class is per-LLM-exchange (issue #1114): called from the usage-anchor
        refresh as soon as a provider's usage arrives, BEFORE that exchange's
        tool executions and finalization — so the marker proves "LLM exchanges
        are happening", not "rounds complete". Completed-round liveness is
        tracked separately by _touch_planted_fire_round_complete (#1114).
        Best-effort: an OSError is logged at debug — a stats write must never
        take the daemon down (same contract as _append_usage_anchor_event)."""
        try:
            marker = _PLANTED_FIRE_MARKER_PATH
            marker.parent.mkdir(parents=True, exist_ok=True)
            # A write is an open too: `open(<fifo>, "w")` blocks until a reader
            # appears, so a name that is not a regular file is refused rather than
            # written (the refusal is an OSError, which the handler below already
            # answers — no new branch, and the marker it cannot write is the same
            # case as the marker it cannot write for any other reason).
            kind = _non_regular_kind(marker)
            if kind is not None:
                raise OSError(f"{marker} is {kind}, not a regular file")
            marker.write_text(
                datetime.now().astimezone().isoformat() + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug("planted-fire marker write failed: %s", exc)

    def _touch_planted_fire_round_complete(self) -> None:
        """Issue #1114 (Vinh, Dev.to 3eac0): persist the last COMPLETED-round
        timestamp to a separate planted-fire file (single overwritten line,
        sibling of the per-exchange marker). Event class is "a user round
        finished": written ONLY at tool-loop finalization — a genuine final
        text answer (Case 1) or the max-tokens/other-stop terminal branch
        (Case 3) — never on per-exchange anchor refreshes, cancellation,
        stream errors or the max-rounds error exit. A crash loop that
        refreshes the per-exchange marker and dies before finalization, or a
        round stuck in tool execution, therefore ages THIS file while the
        marker stays fresh — the stale alarm catches it instead of racing the
        marker (issue #1114). The daily drill (#1087) rides
        _refresh_usage_anchor only and does NOT finalize a tool loop, so it
        deliberately never stamps this file. Best-effort: OSError logged at
        debug (same contract as _touch_planted_fire_marker)."""
        try:
            complete = _PLANTED_FIRE_ROUND_COMPLETE_PATH
            complete.parent.mkdir(parents=True, exist_ok=True)
            kind = _non_regular_kind(complete)
            if kind is not None:
                raise OSError(f"{complete} is {kind}, not a regular file")
            complete.write_text(
                datetime.now().astimezone().isoformat() + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug("planted-fire round-complete write failed: %s", exc)

    def _check_planted_fire_stale(self) -> bool:
        """Issue #1086/#1114: stateless age check on the planted-fire files.
        Reads the completed-round timestamp (when one exists — the daemon has
        finished at least one round); when ``now - last_completed`` exceeds
        ``_PLANTED_FIRE_STALE_DAYS`` days, log the greppable
        ``planted-fire-stale`` warning and return True. This answers the
        #1114 question "how long since a COMPLETED round" — a crash loop that
        refreshes the per-exchange marker and dies before finalization, or a
        round stuck in tool execution, ages this file immediately while the
        marker stays fresh. An idle daemon also ages it (the accepted #1086
        idle boundary: no completed rounds for N days is the same actionable
        surface-the-silence signal, #585/#1073; the daily drill keeps proving
        the detector path via its own PASS/FAIL lines but is not a round).

        Fallback: when NO round has ever completed (fresh daemon mid-first-
        round), fall back to the per-exchange marker exactly as #1086 defined
        — missing/unparsable marker is NOT a stale alarm by itself (logs at
        debug, returns False); the alarm only fires once a file exists and
        its age exceeds the threshold. The in-process reader cannot fire
        while the process is down (crash-loop class needs a supervisor-side
        reader — documented limitation, issue #1114).
        """
        def _read_age(path) -> float | None:
            # Both marker paths are read here, and either one may be a FIFO a peer
            # planted at that name — `.exists()` above is true for one, so the flow
            # reaches this read, which would never return. A subject that is not a
            # regular file is answered exactly as an unreadable one is: no age, so no
            # alarm from it (the entry condition above still holds).
            kind = _non_regular_kind(path)
            if kind is not None:
                logger.debug(
                    "planted-fire marker %s is %s; not opened", path.name, kind)
                return None
            try:
                raw = path.read_text(encoding="utf-8").strip()
                return (datetime.now().astimezone()
                        - datetime.fromisoformat(raw)).total_seconds() / 86400.0
            except (OSError, ValueError) as exc:
                logger.debug("planted-fire read failed (%s): %s", path.name, exc)
                return None

        if (not _PLANTED_FIRE_MARKER_PATH.exists()
                and not _PLANTED_FIRE_ROUND_COMPLETE_PATH.exists()):
            logger.debug(
                "planted-fire: no marker yet (fresh daemon / no rounds) — "
                "staleness check skipped")
            return False

        complete_age = _read_age(_PLANTED_FIRE_ROUND_COMPLETE_PATH)
        if complete_age is not None:
            if complete_age > _PLANTED_FIRE_STALE_DAYS:
                logger.warning(
                    "planted-fire-stale: last completed round %.1f days ago "
                    "(> %d days) — no user round has finished since then "
                    "(idle daemon, or rounds starting but never finalizing: "
                    "crash after the per-exchange refresh / stuck tool "
                    "execution); detector liveness cannot be proven "
                    "(issues #1086/#1114)",
                    complete_age, _PLANTED_FIRE_STALE_DAYS,
                )
                return True
            # A round completed within N days proves the full user path was
            # alive recently — no alarm regardless of marker age.
            return False

        # Never completed a round yet → #1086 per-exchange heartbeat semantics.
        marker_age = _read_age(_PLANTED_FIRE_MARKER_PATH)
        if marker_age is None:
            logger.debug("planted-fire marker read failed (fresh daemon?)")
            return False
        if marker_age > _PLANTED_FIRE_STALE_DAYS:
            logger.warning(
                "planted-fire-stale: last_planted heartbeat %.1f days ago "
                "(> %d days) — the anchor-bias-heartbeat planted fire has "
                "stopped firing or the daemon has been idle; detector "
                "liveness cannot be proven (issue #1086)",
                marker_age, _PLANTED_FIRE_STALE_DAYS,
            )
            return True
        return False

    async def _planted_fire_alarm_loop(self) -> None:
        """Issue #1086: low-frequency staleness alarm. Rides a 6h cadence
        (not the per-round heartbeat) — checking a timestamp's age is cheap
        and stateless. Failures are logged at debug and never crash the
        daemon."""
        while True:
            await asyncio.sleep(_PLANTED_FIRE_ALARM_INTERVAL)
            try:
                self._check_planted_fire_stale()
            except Exception:
                logger.debug("planted-fire alarm tick failed", exc_info=True)

    async def _planted_fire_drill_loop(self) -> None:
        """Issue #1087: scheduled planted-fire drill (same-door constraint).
        Daily cadence — the drill rides the REAL tokenizer-switch path, so a
        drill that passes means the production switch path (plus the
        detector) works end to end; a drill that fails means the planted fire
        is dead even though real switches may not have happened recently.
        Failures are logged at debug and never crash the daemon."""
        while True:
            await asyncio.sleep(_PLANTED_FIRE_DRILL_INTERVAL)
            try:
                self._run_planted_fire_drill()
            except Exception:
                logger.debug("planted-fire drill tick failed", exc_info=True)

    def _run_planted_fire_drill(self) -> bool:
        """Issue #1087 (heinrichneb, Dev.to 3doei): ride the REAL
        tokenizer-switch path — same door as a genuine provider/tokenizer
        change. Instead of calling the detector directly (a bypass that
        proves less), fabricate a synthetic round whose real_pt deviates
        beyond _SILENT_DRIFT_THRESHOLD and push it through
        ``_refresh_usage_anchor`` — the exact production entry point the
        detector guards. When the fabricated switch is detected, the drill
        has proven the full path works; return True. A drill that does NOT
        fire is the planted-fire failure mode (the guard is dead while
        looking alive — the #1072/#1075 failure shape).

        The drill is identifiable in logs via the reserved session id
        (``planted-fire-drill``) that flows through every heartbeat/drift
        event, so operators can distinguish drill-triggered switches from
        real ones. It never touches real anchors (dedicated session id) and
        cleans up its synthetic anchor afterwards.
        """
        sid = _PLANTED_FIRE_DRILL_SESSION
        session = SimpleNamespace(session_id=sid)
        messages = [{"role": "user", "content": "planted-fire drill round"}]
        estimate = self._estimate_tokens(messages)
        if estimate <= 0:
            logger.debug("planted-fire-drill: estimate invalid, skipped")
            return False
        # Count existing drift events for the drill session so the drill can
        # assert THIS run emitted a fresh one (not a previous drill's).
        before = self._count_drill_drift_events()
        # Plant a known anchor (bias 1.0) so the detector has a baseline.
        self._usage_anchors[sid] = (estimate, estimate)
        # Fabricate the switch: real_pt deviates beyond the threshold.
        switched_real = estimate + max(1, int(estimate * _SILENT_DRIFT_THRESHOLD * 2))
        try:
            # Ride the REAL path — a genuine provider change would take
            # exactly this entry point.
            self._refresh_usage_anchor(
                session, {"prompt_tokens": switched_real}, messages)
        finally:
            # Never leak the synthetic anchor into real state.
            self._usage_anchors.pop(sid, None)
        after = self._count_drill_drift_events()
        fired = after > before
        if fired:
            logger.warning(
                "planted-fire-drill: PASS — synthetic tokenizer switch "
                "(real %d vs est %d, bias_shift>%.0f%%) detected via the real "
                "path (session=%s)",
                switched_real, estimate, _SILENT_DRIFT_THRESHOLD * 100, sid,
            )
        else:
            logger.warning(
                "planted-fire-drill: FAIL — synthetic tokenizer switch "
                "(real %d vs est %d) NOT detected; the planted fire is dead "
                "or the detector is broken (session=%s)",
                switched_real, estimate, sid,
            )
        return fired

    def _count_drill_drift_events(self) -> int:
        """Issue #1087: count ``anchor_provider_drift`` events attributed to
        the reserved drill session in the usage-anchor stats file. Best-effort:
        an unreadable/missing file counts 0 (the drill must never crash the
        daemon; a stats write failing is itself a signal the #1072
        measurability contract is broken, surfaced as drill FAIL)."""
        n = 0
        # The stats file is opened directly below; a pipe at that name blocks the
        # drill's reader for good, so the kind is asked first. Not-a-regular-file is
        # not "unreadable": the file the drill counts its own events in is not there
        # at all, so 0 is the honest count and the drill reports its FAIL line.
        kind = _non_regular_kind(_USAGE_ANCHOR_STATS_PATH)
        if kind is not None:
            logger.debug(
                "usage-anchor stats %s is %s; not opened",
                _USAGE_ANCHOR_STATS_PATH.name, kind)
            return 0
        try:
            with open(_USAGE_ANCHOR_STATS_PATH, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if (ev.get("type") == "anchor_provider_drift"
                            and ev.get("session") == _PLANTED_FIRE_DRILL_SESSION):
                        n += 1
        except OSError:
            pass
        return n

    def _refresh_usage_anchor(
        self,
        session,
        final_usage,
        messages,
        tools: Optional[list[dict]] = None,
    ) -> None:
        """Round-loop usage processing (rant 2026-08-23T13:28:50 + issue
        #1078): refresh the usage anchor from the provider's real
        prompt_tokens + the local estimate of exactly what was sent. The next
        round's auto-compact projection uses this as its base.

        Issue #1078 (pm25coder, Dev.to 3dn6k — vinhnguyenthanhdn): the
        heartbeat used to live INSIDE ``_detect_silent_anchor_drift``, so a
        round that skipped the detector (no usage, no prompt_tokens, no
        anchor, invalid estimate) produced zero heartbeat lines — byte-
        identical to the detector having stopped. This helper makes every
        round emit exactly one ``anchor-bias-heartbeat`` line with an
        explicit state: ``anchored=true`` (detector ran, logged inside it) or
        ``anchored=false`` with a reason. "Log unconditionally, alert
        conditionally" now holds one level higher.

        Issue #1086 (heinrichneb, Dev.to 3doei): every round ALSO touches the
        planted-fire marker file (a single overwritten timestamp line) so the
        low-frequency staleness alarm has a persisted last_heartbeat to read.
        Written unconditionally at the top — a round that skips the detector
        still proves the round-loop itself is alive.

        Issue #1114 (Vinh, Dev.to 3eac0): this marker's event class is
        per-LLM-exchange (it fires as soon as usage arrives, before the
        exchange's tool executions and finalization) — it does NOT record
        "a round completed". The completed-round timestamp is therefore a
        separate file written ONLY at tool-loop finalization (Cases 1/3 in
        _run_tool_loop), never here.

        Issue #1090 (pm25coder, Dev.to 3dom2 — izgorodin): the local estimate
        must include the request-level ``tools`` schema, or the anchor base
        drifts low as the tool-set grows mid-session. ``tools`` is threaded
        through from the tool loop so the anchor reflects exactly what was
        sent.
        """
        self._touch_planted_fire_marker()
        if not final_usage:
            logger.debug(
                "anchor-bias-heartbeat session=%s anchored=false reason=no_usage",
                session.session_id,
            )
            return
        pt = final_usage.get("prompt_tokens")
        if not pt:
            logger.debug(
                "anchor-bias-heartbeat session=%s anchored=false "
                "reason=no_prompt_tokens",
                session.session_id,
            )
            return
        estimate = self._estimate_tokens(messages, tools)
        # Issue #1027: detect a provider/tokenizer silently changing under an
        # unchanged base_url/model alias (gateway reroute, silent model update)
        # BEFORE the anchor is overwritten — the old anchor is the last known
        # same-provider baseline.
        self._detect_silent_anchor_drift(session, pt, estimate)
        self._usage_anchors[session.session_id] = (pt, estimate)
        self._record_anchor_drift(session, pt)

    def _detect_silent_anchor_drift(self, session, real_pt: int, estimate: int) -> None:
        """Detect a provider/tokenizer silently changing under an unchanged
        base_url/model alias (issue #1027, Dev.to 3dicj — heinrichneb: gateway
        reroute / silent model update keeps the old provider's real
        prompt_tokens as the projection base; the anchor "looks healthy while
        it drifts").

        The local estimate is provider-independent (character-based), so the
        bias ratio real/est is roughly constant for a fixed provider. When a
        fresh real_pt arrives with a bias that deviates from the previous
        anchored round beyond ``_SILENT_DRIFT_THRESHOLD``, the provider's
        tokenizer almost certainly changed underneath us — append a countable
        ``anchor_provider_drift`` event so the shift is observable, and log a
        warning. The anchor itself re-anchors naturally on this round (the new
        real_pt becomes the baseline), so the projection self-corrects — the
        event makes the silent drift falsifiable instead of invisible.

        Called with the OLD anchor still in place (before the overwrite).
        """
        old = self._usage_anchors.get(session.session_id)
        # Issue #1078: every skip path emits a labeled anchored=false heartbeat
        # so a skipped round is a first-class observation, not an absence —
        # "log unconditionally, alert conditionally" one level up.
        if not old or old[1] <= 0:
            logger.debug(
                "anchor-bias-heartbeat session=%s anchored=false reason=no_anchor",
                session.session_id,
            )
            return
        if estimate <= 0:
            logger.debug(
                "anchor-bias-heartbeat session=%s anchored=false "
                "reason=invalid_estimate",
                session.session_id,
            )
            return
        old_real, old_est = old
        old_bias = old_real / old_est
        new_bias = real_pt / estimate
        if old_bias <= 0:
            logger.debug(
                "anchor-bias-heartbeat session=%s anchored=false reason=invalid_bias",
                session.session_id,
            )
            return
        shift = abs(new_bias - old_bias) / old_bias
        # Issue #1072 (heinrichneb, Dev.to 3dlo4): make "never fired"
        # measurable — log EVERY computed shift unconditionally so the
        # detector's heartbeat is visible in emrgd.log (grep
        # "anchor-bias-heartbeat"), distinguishing "detector runs, providers
        # stable" from "detector dead". The warning below stays reserved for
        # actual drift. Issue #1078: this is the anchored=true case — the
        # round produced a real bias measurement.
        logger.debug(
            "anchor-bias-heartbeat session=%s anchored=true bias_shift=%.4f "
            "threshold=%.2f old_bias=%.3f new_bias=%.3f — %s",
            session.session_id, shift, _SILENT_DRIFT_THRESHOLD,
            old_bias, new_bias,
            "within threshold, no drift"
            if shift < _SILENT_DRIFT_THRESHOLD else "DRIFT — emitting event",
        )
        if shift < _SILENT_DRIFT_THRESHOLD:
            # Issue #1075 (reidmarlow, Dev.to 3dn2b): "A guard that has never
            # fired and a guard that stopped running look identical on disk".
            # The sub-threshold distribution IS the calibration data — without
            # it, _SILENT_DRIFT_THRESHOLD stays an a-priori 25% guess and the
            # detector's silence cannot be told apart from its death. Accumulate
            # every within-threshold shift as a countable
            # anchor_bias_observation so
            # scripts/calibrate_silent_drift_threshold.py can tune the
            # threshold from the empirical noise floor (same event shape as the
            # drift event above, minus the type, so the script sees both sides
            # of the boundary).
            try:
                _append_usage_anchor_event({
                    "type": "anchor_bias_observation",
                    "session": session.session_id,
                    "prev_real": old_real,
                    "real_pt": real_pt,
                    "prev_est": old_est,
                    "estimate": estimate,
                    # signed ratio: +0.6 = tokenizer counts ~60% more than before
                    "bias_shift": round((new_bias - old_bias) / old_bias, 4),
                    "model": self.llm.config.model,
                    "provider": _provider_slug(self.llm.config.base_url),
                })
            except OSError as exc:
                logger.warning("usage-anchor stats append failed: %s", exc)
            return
        try:
            _append_usage_anchor_event({
                "type": "anchor_provider_drift",
                "session": session.session_id,
                "prev_real": old_real,
                "real_pt": real_pt,
                "prev_est": old_est,
                "estimate": estimate,
                # signed ratio: +0.6 = tokenizer counts ~60% more than before
                "bias_shift": round((new_bias - old_bias) / old_bias, 4),
                "model": self.llm.config.model,
                "provider": _provider_slug(self.llm.config.base_url),
            })
        except OSError as exc:
            logger.warning("usage-anchor stats append failed: %s", exc)
        logger.warning(
            "usage anchor silent drift session=%s bias_shift=%.2f "
            "(real %d vs %d, est %d vs %d) — provider/tokenizer changed "
            "under unchanged base_url; re-anchored on new real prompt_tokens",
            session.session_id, shift, real_pt, old_real, estimate, old_est,
        )

    # Conservative per-image token allowance for vision content (Codex
    # #41003 class bug): a pasted image in an image_url block costs the API
    # hundreds-to-thousands of tokens, but the char-based estimator counted
    # it as ~0 (content was a list, not a str). Auto-compact then never fired
    # on image-heavy sessions and the context could overflow. The exact bill
    # depends on resolution/detail (OpenAI high-detail ≈ 85 + 170/tile, max
    # ~765); 1000 covers typical pasted screenshots. The usage anchor
    # (self._usage_anchors) self-corrects the residual on the next real
    # API usage, so this only needs to be in the right ballpark.
    _TOKENS_PER_IMAGE = 1000

    def _compact_input_budget_tokens(self) -> int:
        """Tokens one summarization request may carry (2026-12-14).

        The window minus the room its own answer needs: the request is
        `prompt + history`, and the summary comes back billed against the same
        window, so a history allowed to fill the window leaves nowhere for the
        answer to land. `max_tokens` is the configured answer size, capped at a
        quarter of the window so a host who set the answer larger than the
        window still gets a usable budget.

        Measured on session `emrg-task` (2026-12-14): 848 records were handed to
        one call against a 131,072-token window, the request became 811,586
        tokens, and the server refused it on memory — nothing before that call
        had compared the history to `context_window` at all.
        """
        window = int(self._active_choice().context_window)
        if window <= 0:
            return 1
        reserve = min(int(self.llm.config.max_tokens), window // 4)
        return max(window - reserve, 1)

    def _retained_tail_budget_chars(self) -> int | None:
        """Characters a compacted history's retained tail may hold (issue #1992).

        Derived from the gate the tail has to satisfy rather than from a new
        constant: the trigger is the token count at which the surface is judged
        too large, and the estimator needs at least two characters per token, so
        a tail of `trigger` *characters* contributes at most half the trigger in
        tokens — which leaves the system prompt, the tool schemas and the
        summary the room they need instead of re-arming the gate on the very
        next round.

        `None` when auto-compact is off (threshold 0): there is no trigger to
        derive a budget from, and inventing one would trim tails for a host who
        never asked for any of this.
        """
        threshold = self.llm.config.auto_compact_threshold
        if threshold <= 0.0:
            return None
        budget = int(self._active_choice().context_window * threshold)
        return budget if budget > 0 else None

    def _estimate_tokens(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
    ) -> int:
        """Rough token estimation from OpenAI-format messages.

        Character-aware: CJK ≈ 2 chars/token, ASCII ≈ 4 chars/token.
        Adds +3 tokens per message for role/content metadata overhead.

        Vision-aware: content may be a list of parts (OpenAI format:
        {"type": "text" | "image_url", ...}) — text parts are char-counted,
        each image_url block gets a fixed _TOKENS_PER_IMAGE allowance, and
        unknown dict parts fall back to JSON char-counting.

        Tools-aware (issue #1090, pm25coder Dev.to 3dom2 / izgorodin): the
        request-level ``tools`` array is billed by the API as part of
        prompt_tokens, so mid-session tool-set growth (skills/dynamic tools
        loaded between rounds) must be counted or the auto-compact projection
        silently drifts low. Each tool schema is JSON-char-counted plus a
        small per-tool overhead, mirroring how message metadata is counted.
        """
        total = 0
        for m in messages:
            total += 3  # role/name overhead
            content = m.get("content") or ""
            if isinstance(content, str):
                total += self._count_chars_for_tokens(content)
            elif isinstance(content, list):
                total += self._estimate_content_parts(content)
            for tc in (m.get("tool_calls") or []):
                tc_str = json.dumps(tc, ensure_ascii=False)
                total += self._count_chars_for_tokens(tc_str)
        total += self._estimate_tools(tools)
        return total

    @staticmethod
    def _estimate_tools(tools: Optional[list[dict]]) -> int:
        """Estimate token cost of the request-level ``tools`` array.

        Each tool schema is JSON-char-counted (matching the message/tool_calls
        convention) plus a +3 overhead per tool, mirroring the per-message
        metadata allowance. OpenAI bills this array as part of prompt_tokens,
        so ignoring it (the #1090 bug) makes auto-compact projections ignore
        mid-session tool-set growth.
        """
        if not tools:
            return 0
        total = 0
        for tool in tools:
            total += 3  # per-tool overhead
            tool_str = json.dumps(tool, ensure_ascii=False)
            total += EmrgServer._count_chars_for_tokens(tool_str)
        return total

    @staticmethod
    def _estimate_content_parts(parts: list) -> int:
        """Estimate tokens for OpenAI vision-format content parts."""
        total = 0
        for part in parts:
            if isinstance(part, str):
                total += EmrgServer._count_chars_for_tokens(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype == "text" and isinstance(part.get("text"), str):
                    total += EmrgServer._count_chars_for_tokens(part["text"])
                elif ptype == "image_url":
                    total += EmrgServer._TOKENS_PER_IMAGE
                else:
                    total += EmrgServer._count_chars_for_tokens(
                        json.dumps(part, ensure_ascii=False)
                    )
        return total

    @staticmethod
    def _estimate_text(text: str) -> int:
        """Rough token count for a plain text string."""
        return EmrgServer._count_chars_for_tokens(text)

    @staticmethod
    def _estimate_single(record: dict) -> int:
        """Rough token count for a single history record."""
        content = record.get("content", "")
        if isinstance(content, str):
            return EmrgServer._count_chars_for_tokens(content) + 3
        return 3

    @staticmethod
    def _records_to_text(records: list[dict]) -> str:
        """Convert history records to compact text for summarization."""
        parts: list[str] = []
        for r in records:
            ts = r.get("timestamp", "")[:19]
            rtype = r.get("type", "")
            if rtype == "message":
                content = r.get("content", "")
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                parts.append(f"[{ts}] {r['role']}: {content}")
            elif rtype == "tool_call":
                parts.append(
                    f"[{ts}] tool_call: {r.get('tool_name', '')}"
                    f"({json.dumps(r.get('arguments', {}), ensure_ascii=False)})"
                )
            elif rtype == "tool_result":
                c = r.get("content", "")
                parts.append(f"[{ts}] tool_result: {c[:500]}")
            elif rtype == "summary":
                parts.append(f"[{ts}] [PREVIOUS SUMMARY]: {r.get('content', '')}")
        return "\n".join(parts)

    @staticmethod
    def _truncate_record(record: dict, max_tokens: int) -> dict:
        """Truncate an oversized record's content to fit max_tokens.

        Uses conservative char estimate: max_tokens * 2 (CJK worst case ~2 chars/token).
        After truncation, the record is re-estimated by _estimate_single to verify.
        """
        record = dict(record)
        content = record.get("content", "")
        max_chars = max_tokens * 2  # conservative: CJK ~2 chars/token
        if len(content) > max_chars:
            record["content"] = content[:max_chars] + "\n...[truncated for compact]"
        return record

    # ── Compact ──────────────────────────────────────────────

    async def _handle_compact(
        self, session: Session, ws
    ) -> None:
        """Handle a compact request: summarize history via LLM and replace old messages."""
        records = session._read_history()
        if len(records) <= 5:
            await self._broadcast(session.session_id, {
                "type": "compact_result",
                "session_id": session.session_id,
                "messages_compacted": 0,
                "summary": "Not enough messages to compact.",
            })
            return

        # The compact request reuses the prefix the last round sent, so this
        # path rebuilds that prefix the way a turn builds it: the system prompt,
        # the history as a turn renders it, and the same tool table — a provider
        # renders the tools at the head of the prompt, so a different table
        # breaks the match at token 0. A manual compact carries no per-turn
        # `req.tools` filter, so the session's whole tool table goes.
        selected_mcp = self._mcp_servers_in_effect(session)
        if selected_mcp:
            await self.mcp.ensure(selected_mcp)
        compact_tools = self.tools.to_openai_tools(judge_tool_names(
            effective_tool_names(
                self.tools, None,
                extra=self.mcp.tool_names_for(selected_mcp),
            ), session.cwd,
        ))
        compact_prefix: list[dict] = [
            {"role": "system", "content": self._build_system_prompt(session)},
            *session.get_messages_for_llm(),
        ]
        # Try normal compact first; fall back to chunked only for a request the
        # provider rejected as too long (see _compact_with_fallback).
        try:
            summary = await self._compact_with_fallback(
                session, records, source="compact",
                messages=compact_prefix, tools=compact_tools,
            )
        except RuntimeError as e:
            if classify_llm_error(e) == CONTENT_RISK:
                # Rant 2026-09-17T17:55:42: a content-filter refusal is not a
                # length problem — chunking cannot help, and the host must be
                # told what is blocking the session instead of seeing a
                # compact that silently fails.
                logger.error("compact refused by the provider's content filter: %s", e)
            else:
                logger.exception("chunked compact also failed")
            await self._broadcast(session.session_id, {
                "type": "compact_result",
                "session_id": session.session_id,
                "messages_compacted": 0,
                "error": with_content_risk_hint(f"Compact failed: {e}"),
            })
            return

        # Apply compact
        count = session.compact(
            summary,
            keep_recent=5,
            max_tail_chars=self._retained_tail_budget_chars(),
        )
        # Rant 2026-08-24T02:06:34 (review fix on PR #948): mirror the
        # auto-compact handling — a manual compact also deliberately shrinks
        # the surface, so drop the stale usage anchor and mark the drop.
        # Without this, the next round's anchor-less fallback would warn
        # (false positive: a legitimate manual shrink misread as provider
        # usage-loss).
        self._usage_anchors.pop(session.session_id, None)
        self._usage_anchor_dropped_by_compact.add(session.session_id)

        await self._broadcast(session.session_id, {
            "type": "compact_result",
            "session_id": session.session_id,
            "messages_compacted": count,
            "summary": summary,
        })
        logger.info("compact complete: %d messages compacted", count)

    async def _do_compact(
        self, session: Session, records: list[dict], *,
        messages: list[dict] | None = None,
        tools: list[dict] | None = None,
    ) -> str:
        """Normal compact: summarize all records in one LLM call.

        Two request shapes, one summary. Given the conversation a round has
        already sent (`messages`, and the `tools` it offered), the instruction
        is appended to *that* list and nothing in front of it moves: every
        token before the instruction is the prefix the previous round sent, so
        the provider serves it from its prompt cache. Without them there is
        nothing to reuse and the records go as one rendered digest.

        Measured 2026-12-22 on this host: 10 of 11 digest compacts hit 0% of the
        prompt cache while ordinary rounds that day hit 88.3%, because a digest
        shares no token with anything sent before it — its longest common
        prefix with the day's other 120 compacts was the 536-character
        instruction header.

        The instruction rides as a trailing **system** message: it is the
        daemon's instruction to the model, not something the host said, and a
        trailing system message after tool results is what every batched round
        already sends (`_with_batch_call_nudge`).

        A summary the output limit cut off (`finish_reason=length`) is continued
        rather than installed half written: the request goes again with the partial
        text and a note naming the limit, at a widened output budget, up to
        `COMPACT_LENGTH_CONTINUES` times. The record then carries what the attempts
        cost together and how many continuations it took.
        """
        if messages:
            compact_messages: list[dict] = [dict(m) for m in messages]
            compact_messages.append({
                "role": "system",
                "content": COMPACT_INSTRUCTION
                + "\n\nWrite the summary now, as your whole reply.",
            })
            compact_tools = tools or None
            logger.info(
                "compact: appending the instruction to the live conversation "
                "(%d messages, %d tools) — its prefix is the round's, so the "
                "provider serves it from its prompt cache",
                len(messages), len(compact_tools or []),
            )
        else:
            history_text = self._records_to_text(records)
            compact_messages = [{
                "role": "user",
                "content": (
                    COMPACT_INSTRUCTION
                    + "\n\nHere is the conversation to summarize:\n\n"
                    + history_text
                ),
            }]
            compact_tools = None
            logger.info("compact: summarizing %d records (%d chars)",
                        len(records), len(history_text))

        exchange: dict = {}
        # A compact may take more than one request: a summary the output limit cut
        # off (`finish_reason=length`) is continued rather than installed half
        # written. Measured on this host 2026-12-22: three of eighteen compacts
        # through v0.4.32 came back at the profile's 8,192-token budget with the
        # reasoning having spent most of it (4,185 / 6,428 / 7,097 tokens) and
        # stopped mid-sentence — the records the truncated text stood in for were
        # dropped, and what went with the tail was the "what remains to be done"
        # part. `request` is what each attempt sends: the first is `compact_messages`
        # itself, so its prefix is still the round's; a continue appends the partial
        # text and then a note naming the limit and the budget it was spent at.
        request: list[dict] = list(compact_messages)
        readings: list[dict | None] = []
        parts: list[str] = []
        continuations = 0
        budget = 0  # 0: this attempt runs at the profile's own `max_tokens`
        continues_left = COMPACT_LENGTH_CONTINUES
        while True:
            attempted: list[str] = []
            # `max_tokens` only when a continue widened it: the first attempt is the
            # same call it always was, at the profile's own answer size.
            extra: dict = {"max_tokens": budget} if budget else {}
            if messages:
                # Streaming, because a non-streaming request cannot read the cache the
                # streaming rounds wrote. Measured 2026-12-22 against this host's provider
                # (deepseek-flash, a 187k-token prefix): a stream call writes the prefix
                # and a streaming extension of it reads 187,008 of 187,236 tokens back
                # (99.9%), while the same extension sent non-streaming reads 6,272
                # (3.3%) — three seconds later too, so it is the request shape and not a
                # delayed flush. The first compact through v0.4.30 had a prefix
                # byte-identical to the round before it and still hit 16,256 of 184,142
                # (8.8%): the rounds are streamed, the compact was not.
                async for delta in self.llm.chat_stream(
                    request, tools=compact_tools, exchange=exchange,
                    **extra,
                ):
                    piece = delta.get("content")
                    if piece:
                        attempted.append(piece)
            else:
                msg = await self.llm.chat(
                    request, tools=compact_tools, exchange=exchange,
                    **extra,
                )
                attempted.append(msg.get("content") or "")
            parts.extend(attempted)
            readings.append(exchange.get("usage"))
            if exchange.get("finish_reason") != "length":
                break
            if continues_left <= 0:
                logger.warning(
                    "compact: the summary hit the output limit (finish_reason=length, "
                    "%d character(s) written) and the continue budget is spent — "
                    "keeping what was written", len("".join(parts)),
                )
                break
            continues_left -= 1
            continuations += 1
            spent = int(budget or self.llm.config.max_tokens)
            budget = _widened_output_budget(
                spent, int(self._active_choice().context_window),
            )
            partial = "".join(attempted)
            logger.warning(
                "compact: the summary hit the output limit (finish_reason=length, "
                "%d character(s) this attempt) — continuing at %d output tokens, "
                "%d continue(s) left", len(partial), budget, continues_left,
            )
            if partial:
                request.append({"role": "assistant", "content": partial})
            note = (
                COMPACT_LENGTH_CONTINUE if partial else COMPACT_LENGTH_CONTINUE_EMPTY
            )
            request.append({"role": "user", "content": note.format(budget=spent)})
        summary = "".join(parts)
        if messages and not summary.strip():
            # The tool table rides on this request, so a reply can be tool calls
            # with no text at all. A summary record with `content: null` is not a
            # summary — fail, and let the caller keep the history uncompacted.
            raise RuntimeError(
                "compact returned no summary text: the reply carried no content"
            )
        if not summary.strip():
            summary = "Summary unavailable."

        session.append_llm({
            "type": "request",
            "model": self.llm.config.model,
            "messages": compact_messages,
            "tools": compact_tools,
            "compact": True,
            "payload": (exchange or {}).get("payload", {}),
        })
        response_record: dict = {
            "type": "response",
            "content": summary,
            "compact": True,
            "http_status": (exchange or {}).get("status", 0),
            "response_headers": (exchange or {}).get("headers", {}),
        }
        # A compact now records its own usage (host, 2026-12-22: 「先添加日志，记录
        # 完整」). Before this, 32 of 32 compact responses carried neither
        # prompt_tokens nor cache_hit_tokens, so what a compact cost and whether
        # the provider served it from cache could not be read out of llm.jsonl.
        # A continued compact sent more than one request: the record carries what
        # they cost together and how many there were, so a summed prompt_tokens is
        # not read as one 370k-token request.
        usage = _summed_usage(readings)
        if usage is not None:
            response_record["usage"] = usage
        if continuations:
            response_record["compact_continuations"] = continuations
        finish_reason = (exchange or {}).get("finish_reason")
        if finish_reason is not None:
            response_record["finish_reason"] = finish_reason
        session.append_llm(response_record)
        return summary

    async def _compact_chat(
        self, session: Session, messages: list[dict], default_content: str = "",
    ) -> str:
        """Send one request of the chunked fallback, and record it.

        The single-call compact records its own request and response inline
        (:meth:`_do_compact`). Every request the chunker sends — one per segment
        summary and one per merge — comes through here instead, because measured
        2026-12-22 on master 10bfbbea they made 23 requests and appended 0
        records, so the compaction whose bill is largest was the one that left
        no trace. The response carries the usage and finish_reason the provider
        reported; an absent reading leaves the key out rather than writing a
        zero.
        """
        exchange: dict = {}
        msg = await self.llm.chat(messages, tools=None, exchange=exchange)
        content = msg.get("content", default_content)

        session.append_llm({
            "type": "request",
            "model": self.llm.config.model,
            "messages": messages,
            "tools": None,
            "compact": True,
            "payload": (exchange or {}).get("payload", {}),
        })
        response_record: dict = {
            "type": "response",
            "content": content,
            "compact": True,
            "http_status": (exchange or {}).get("status", 0),
            "response_headers": (exchange or {}).get("headers", {}),
        }
        usage = (exchange or {}).get("usage")
        if usage is not None:
            response_record["usage"] = usage
        finish_reason = (exchange or {}).get("finish_reason")
        if finish_reason is not None:
            response_record["finish_reason"] = finish_reason
        session.append_llm(response_record)
        return content

    async def _compact_with_fallback(
        self, session: Session, records: list[dict], *, source: str,
        messages: list[dict] | None = None,
        tools: list[dict] | None = None,
        live_tokens: int | None = None,
    ) -> str:
        """Summarize history, falling back to the chunked compactor only when
        the provider says the request was too long.

        One rule, obeyed by both compact paths (auto and manual). A refusal
        that is *not* about length is re-raised instead of being chunked:
        the chunker re-sends the very same text, so "retrying" it is what made
        a session permanently unusable — every request, `hi` included, came
        back 400 while compact retried forever (rants 2026-09-17T17:55:42 and
        2026-09-17T18:19:45). A 413 body-buffer overflow is the opposite
        mistake and *is* a length problem (see `classify_llm_error`).

        Chunked failures propagate as-is; the caller decides how to report.

        A history already over the budget goes straight to the chunker, without
        the single call being attempted: that call carries the whole session,
        so the attempt is both futile and the expensive way to learn it. On
        2026-12-14 the history was 848 records, the call became 811,586 tokens
        against a 131,072-token window, and finding out cost a 17.96 GB prefill
        on a machine with 8.58 GB to spare.
        """
        budget = self._compact_input_budget_tokens()
        if messages:
            # The cache-reusing request carries the whole conversation, tool
            # table included — that is what makes its prefix the round's, and
            # also what the budget has to bound. The caller's own projection
            # (`live_tokens`) already holds the usage-anchor correction, so it
            # outranks this estimator where it is given.
            estimated = (
                live_tokens if live_tokens is not None
                else self._estimate_tokens(messages, tools)
            ) + self._estimate_text(COMPACT_INSTRUCTION)
        else:
            estimated = self._estimate_text(self._records_to_text(records))
        if estimated > budget:
            logger.warning(
                "%s: %d records estimate %d tokens, over the %d-token budget "
                "(context_window=%d) — splitting before sending",
                source, len(records), estimated, budget,
                self.llm.config.context_window,
            )
            return await self._chunked_compact(session, records)
        try:
            return await self._do_compact(
                session, records, messages=messages, tools=tools,
            )
        except RuntimeError as e:
            kind = classify_llm_error(e)
            if kind != CONTEXT_TOO_LONG:
                logger.error(
                    "%s: compact refused (%s) — not retrying through the chunker: %s",
                    source, kind, e,
                )
                raise
            logger.warning("%s: normal compact too long, trying chunked: %s", source, e)
            return await self._chunked_compact(session, records)

    async def _scrub_content_risk_record(
        self, session: Session, system_prompt: str,
    ) -> tuple[list[dict], object] | None:
        """Take the record a content filter refuses out of a session's history.

        Rant 2026-09-29T15:55:44.643795+08:00, requirement L2. The client's own
        ladder already ruled out the codepoint class (it escapes astral planes,
        then spaces the text out, and the refusal came back each time), so what
        is left is a record whose *text* the provider refuses. Nothing can be
        read off the wire to say which one — the refusal is one sentence and no
        index — so the answer is measured: ask the provider about subsets of the
        history and halve the candidates, which is `ceil(log2(n))` questions for
        an `n`-record session instead of `n` (the measured session this was filed
        on held 131 messages / ~738k prompt tokens, so a linear scan is hundreds
        of requests).

        Two things are deliberately awkward here, and both are the requirement:

        * **The question is the live request's question.** The candidates go
          through `records_to_messages`, the very conversion `get_messages_for_llm`
          uses, so a subset that is refused is refused for the same reason its
          parent was. A probe with its own payload builder would answer a
          question nobody asked.
        * **Nothing about the trigger is ever echoed.** The probe's reports carry
          a position, a byte length, a digest and a record kind — never text.
          That is not politeness: the incident behind this rant was a verification
          probe that printed the trigger into the session history, and every
          session that read it back was killed by the same filter again.

        Returns ``(messages, ScrubResult)`` with the round's message list rebuilt
        from the scrubbed history, or ``None`` when no single record could be
        blamed — in which case **nothing is removed** and the caller reports the
        provider's own error. An unresolved search is an honest answer
        ("I could not find it"), and deleting a record on a guess would cost the
        host their conversation.
        """
        loop = asyncio.get_running_loop()

        def is_refused(candidates: list[dict]) -> bool:
            """Ask the provider about `candidates`, out of band.

            Runs on the worker thread `scrub_session` is given; the request
            itself belongs to the loop, so it is submitted there and waited for.
            """
            payload = [
                {"role": "system", "content": system_prompt},
                *records_to_messages(list(candidates)),
            ]
            future = asyncio.run_coroutine_threadsafe(
                self._content_risk_refused(payload), loop,
            )
            return future.result()

        try:
            result = await asyncio.to_thread(
                content_risk_probe.scrub_session, session, is_refused,
            )
        except content_risk_probe.ProbeBudgetExceeded as e:
            # A search that lost its bound is a search whose answer is not worth
            # acting on; acting on it means editing a host's conversation.
            logger.error("content-risk scrub: %s", e)
            return None
        except Exception:
            logger.exception(
                "content-risk scrub: the probe could not answer — nothing removed",
            )
            return None
        if not result.resolved:
            return None

        messages: list[dict] = [
            {"role": "system", "content": system_prompt},
            *session.get_messages_for_llm(),
        ]
        self._inject_context_message(session, messages)
        return messages, result

    async def _content_risk_refused(self, messages: list[dict]) -> bool:
        """Whether the provider refuses a payload, asked on a side channel.

        `chat()` already walks the refusal ladder internally and raises
        `CONTENT_RISK` once it is spent, so one call answers exactly the question
        the probe needs: refused / not refused. Any *other* failure (a timeout, a
        spent quota, a body the provider rejects for length) is not an answer —
        it is raised, the bisection stops, and nothing is removed, because a
        "not refused" read off a transport error would point the search at the
        wrong half.
        """
        try:
            await self.llm.chat(messages=messages)
        except Exception as e:
            if classify_llm_error(e) == CONTENT_RISK:
                return True
            raise
        return False

    async def _shrink_for_overlong_retry(
        self, session: Session, system_prompt: str, *, source: str
    ) -> tuple[list[dict], int] | None:
        """Compact a session the provider rejected for body length, and rebuild
        the round's message list from the result.

        The remedy for "the request did not fit" is the one the auto-compact gate
        already applies: summarize through :meth:`_compact_with_fallback` — the
        only path that knows how to degrade to the chunker — then re-send the
        round from the compacted history. Issue #1336 (item 2): before this, the
        tool loop had no such remedy at all, so a turn rejected at request level
        was simply over, however published the session's bytes were.

        Returns ``(messages, compacted_count)``, or ``None`` when the session
        could not be shrunk — the caller then reports the provider's own error
        rather than swallowing it, which is the honest outcome of a failed
        remedy.

        The rebuilt list is ``system + history``, taken from the session rather
        than from the round's local list because the loop persists every
        assistant message and tool result as it goes: the history *is* the
        conversation, already compacted, and this keeps the byte-stable system
        prefix first (prompt-cache). The current turn's images are the one thing
        the rebuild does not carry in multimodal form — the record keeps the
        reference, so a re-send is text-only. A stranding 413 costs the whole
        turn; that is the trade taken here.
        """
        try:
            summary = await self._compact_with_fallback(
                session, session._read_history(), source=source,
            )
            compacted = session.compact(
                summary,
                keep_recent=5,
                max_tail_chars=self._retained_tail_budget_chars(),
            )
        except Exception:
            logger.exception("%s: the session could not be shrunk", source)
            return None
        # The surface just shrank below the usage anchor's baseline: drop the
        # stale anchor (the next round re-anchors from a fresh estimate) and
        # remember the drop was intentional, so the next round is not warned
        # about a "missing" anchor it will legitimately not have. Same
        # bookkeeping the auto-compact gate does (rants 2026-08-23T13:28:50,
        # 2026-08-24T02:06:34).
        self._usage_anchors.pop(session.session_id, None)
        self._usage_anchor_dropped_by_compact.add(session.session_id)
        messages: list[dict] = [
            {"role": "system", "content": system_prompt},
            *session.get_messages_for_llm(),
        ]
        self._inject_context_message(session, messages)
        return messages, compacted

    async def _chunked_compact(
        self, session: Session, records: list[dict], keep_recent: int = 5
    ) -> str:
        """Adaptive chunked compact: split on LLM feedback, not estimates.

        Instead of pre-estimating token counts, tries to summarize chunks
        and binary-splits on "maximum context length" errors.  This is
        inherently accurate — if a chunk fits, it fits; if it doesn't,
        we split and retry each half independently.
        """
        to_compact = records[:-keep_recent]
        logger.info(
            "chunked compact: %d records to summarize via adaptive splitting",
            len(to_compact),
        )
        return await self._adaptive_chunk_summarize(session, to_compact, 0)

    @staticmethod
    def _split_records_by_tokens(records: list[dict]) -> int:
        """Index at which to cut `records` so each half carries about half the
        estimated tokens.

        The chunker cut at `len(records) // 2`, which prices every record the
        same. A session holding one enormous tool result among hundreds of
        short messages then split into two halves that were *each* still over
        the window, so every retry was refused and the depth budget was spent
        on halves that could never fit (measured 2026-12-14: 848 records,
        811,586 tokens). Weighting by size puts the huge record in a half of
        its own instead.

        The weight is the rendered text, not the raw record: `_records_to_text`
        truncates a tool result to 500 characters, so a record's stored size
        and its sent size are different numbers and only the second one is what
        the provider bills.

        Never returns 0 or `len(records)`: either would hand the caller a half
        identical to its parent, and the recursion would stop shrinking.
        """
        sizes = [
            EmrgServer._estimate_text(EmrgServer._records_to_text([record]))
            for record in records
        ]
        total = sum(sizes)
        running = 0
        for index, size in enumerate(sizes):
            running += size
            if running * 2 >= total:
                return min(max(index + 1, 1), len(records) - 1)
        return len(records) - 1

    async def _merge_two_summaries(
        self, session: Session, first: str, second: str
    ) -> str:
        """Merge two segment summaries into one.

        A merger that fails falls back to the pair as it stands: a raw
        concatenation is still a usable summary, a lost one is not.
        """
        combined = f"{first}\n---\n{second}"
        try:
            return await self._compact_chat(session, [{
                "role": "user",
                "content": (
                    "Merge these two conversation summaries into one "
                    f"coherent summary:\n\n{combined}"
                ),
            }], combined)
        except RuntimeError:
            return combined  # can't merge — return raw combined

    async def _adaptive_chunk_summarize(
        self, session: Session, records: list[dict], depth: int, max_depth: int = 8
    ) -> str:
        """Summarize records, splitting *before* each request: on the size
        estimate first, then on a context-limit refusal the estimate missed.

        Splitting only after a refusal made the retry ladder the discovery
        mechanism, and discovery ran on the provider's machine: one 811,586
        token attempt, refused on memory, then halving by record count until
        the GPU gave out and the model was evicted (2026-12-14). The estimate
        now cuts first, so a refusal is the rare correction rather than the
        plan.
        """
        if not records:
            return ""

        budget = self._compact_input_budget_tokens()
        text = self._records_to_text(records)
        estimated = self._estimate_text(text)

        # Too big to send and splittable: cut on the estimate, before trying.
        if estimated > budget and len(records) > 1 and depth < max_depth:
            mid = self._split_records_by_tokens(records)
            logger.info(
                "chunked compact: %d records estimate %d tokens, over the "
                "%d-token budget — splitting at %d without sending (depth %d)",
                len(records), estimated, budget, mid, depth,
            )
            return await self._merge_two_summaries(
                session,
                await self._adaptive_chunk_summarize(
                    session, records[:mid], depth + 1, max_depth,
                ),
                await self._adaptive_chunk_summarize(
                    session, records[mid:], depth + 1, max_depth,
                ),
            )

        # One record that still does not fit: shrink it, then send. Half the
        # budget, because the summarization prompt rides along in the same
        # request and the answer needs its own room.
        if estimated > budget and len(records) == 1 and depth < max_depth:
            record = self._truncate_record(records[0], max(budget // 2, 1))
            logger.info(
                "chunked compact: one record estimates %d tokens, over the "
                "%d-token budget — truncating before sending (depth %d)",
                estimated, budget, depth,
            )
            return await self._adaptive_chunk_summarize(
                session, [record], depth + 1, max_depth,
            )

        try:
            return await self._compact_chat(session, [{
                "role": "user",
                "content": f"Summarize this conversation segment:\n\n{text}",
            }], "")
        except RuntimeError as e:
            if is_overlong_error(e) and depth < max_depth and len(records) > 1:
                logger.warning(
                    "chunked compact: the provider refused %d estimated tokens "
                    "as overlong — splitting (depth %d): %s",
                    estimated, depth, e,
                )
                mid = self._split_records_by_tokens(records)
                return await self._merge_two_summaries(
                    session,
                    await self._adaptive_chunk_summarize(
                        session, records[:mid], depth + 1, max_depth,
                    ),
                    await self._adaptive_chunk_summarize(
                        session, records[mid:], depth + 1, max_depth,
                    ),
                )
            raise

    async def _merge_summaries(
        self, summaries: list[str], max_per_chunk: int, merge_batch: int
    ) -> str:
        """Recursively merge summaries until they fit in one LLM call."""
        combined = "\n---\n".join(summaries)
        if self._estimate_text(combined) <= merge_batch:
            msg = await self.llm.chat([{
                "role": "user",
                "content": (
                    "Merge these conversation segment summaries into one "
                    "coherent summary:\n\n" + combined
                ),
            }], tools=None)
            return msg.get("content", "")

        # Group summaries into batches
        batches: list[list[str]] = []
        current: list[str] = []
        current_tokens = 0
        for s in summaries:
            st = self._estimate_text(s)
            if current_tokens + st > merge_batch and current:
                batches.append(current)
                current = []
                current_tokens = 0
            current.append(s)
            current_tokens += st
        if current:
            batches.append(current)

        logger.info(
            "merge_summaries: %d summaries → %d batches",
            len(summaries), len(batches),
        )

        merged: list[str] = []
        for batch in batches:
            m = await self._merge_summaries(batch, max_per_chunk, merge_batch)
            merged.append(m)

        if len(merged) == 1:
            return merged[0]
        return await self._merge_summaries(merged, max_per_chunk, merge_batch)

    async def _handle_list_sessions(
        self, cwd: Path, ws
    ) -> None:
        """List all sessions for the given cwd."""
        sessions = Session.list_sessions(cwd)
        await self._send(ws, {
            "type": "sessions_list",
            "sessions": sessions,
        })

    async def _handle_list_all_sessions(self, ws) -> None:
        """Every session of every registered agent, in one frame (issue #2978).

        The search overlay is the one surface that has to reach a session the left
        column does not show, and `list_sessions` cannot answer it: that command takes
        one `cwd`, so a client wanting the whole machine sends it once per agent and
        merges forty-three answers over one connection. Measured on this host when the
        issue was filed: 43 registered agents holding 80 sessions, of which the overlay
        reached 12 -- the agent with 23 of them contributed none, because nothing ever
        asked about it.

        So the **register** is the subject here, not a directory a caller names.
        `self._agents.entries()` is what `list_agents` answers from, which is what keeps
        the overlay's coverage and the agent panel's coverage one number rather than
        two. Each row is the session's own `meta.json` -- the dict `list_sessions`
        returns -- plus the `agent` it belongs to and that agent's `cwd`, so a client
        can open the row under its own agent instead of inferring a directory after the
        fact.

        Read live, not from a snapshot, for the reason `_handle_list_skills` gives: an
        agent registered while the app is open must be findable the next time the
        overlay opens. The scan leaves the event loop, as `_detect_git_remote` does
        below in `_handle_list_agents`: one agent's slow tree must not stop the daemon
        answering anyone, and one agent's unreadable tree is that agent's silence, never
        the listing's.

        Each row also carries the address of the session it names (host, 2026-12-26) —
        `agent`/`aid` for the agent, `mid` for the machine, and the session's own
        `session_id` and `title`. A session address is
        `base64({"user_id","mid","aid","sid"})@emrg` (`emrg/address.py`), and a client that
        shows an address has to show those parts as fields: a row that named only the
        agent left a host unable to say which session, on which machine, a message was
        for. `aid` is the register row's own; a remote row's comes from the roster's
        listing, so a machine still on an older build answers `""` rather than a guess.
        """
        entries = self._agents.entries()
        own = self._relay._machine_id if self._relay is not None else ""

        async def _sessions_of(entry: dict) -> list[dict]:
            path = entry.get("path", "")
            if not path:
                return []
            try:
                rows = await asyncio.to_thread(Session.list_sessions, Path(path))
            except (OSError, ValueError, json.JSONDecodeError):
                return []
            name = entry.get("name", "")
            aid = str(entry.get("aid") or "")
            return [
                {**row, "agent": name, "cwd": path, "aid": aid, "mid": own}
                for row in rows
                if isinstance(row, dict)
            ]

        batches = await asyncio.gather(*(_sessions_of(e) for e in entries))
        sessions = [row for batch in batches for row in batch]
        # The order `list_sessions` keeps per agent, kept across the whole set: the
        # clients sort their own groups, and a frame that arrives pre-ordered lets a
        # client that only shows the head still show the most recent.
        sessions.sort(
            key=lambda m: m.get("updated_at") or m.get("created_at", ""),
            reverse=True,
        )
        # Another machine's conversations, as the relay last reported them: a host looking at one
        # window should not have to remember which machine a conversation lives on. The id carries
        # the machine, so opening one takes the same path a local one does — the hook in
        # `_handle_client` sends the frame on, and the frames that come back carry this spelling.
        for machine in (self._relay.machines if self._relay is not None else []):
            if not isinstance(machine, dict):
                continue
            machine_id = str(machine.get("machine_id") or "")
            if not machine_id or machine_id == (self._relay._machine_id if self._relay else ""):
                # Its own sessions are already in the list above, read from disk rather than
                # from a report about itself.
                continue
            listing = machine.get("listing")
            rows = listing.get("sessions") if isinstance(listing, dict) else None
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                target = str(row.get("session_id") or "")
                if not target:
                    continue
                sessions.append({
                    "session_id": _relay_session_id(machine_id, target),
                    "agent": row.get("agent", ""),
                    "aid": str(row.get("aid") or ""),
                    "mid": machine_id,
                    "title": row.get("title", ""),
                    "updated_at": row.get("updated_at", ""),
                    "message_count": row.get("message_count", 0),
                    # No local directory: this conversation is not on this machine, and a path
                    # here would be a path a client could try to open.
                    "cwd": "",
                    "machine": machine_id,
                    "remote": True,
                })

        await self._send(ws, {
            "type": "all_sessions",
            "sessions": sessions,
        })

    async def _handle_list_skills(self, cwd: str, ws) -> None:
        """Answer "which skills does this session have, and which lost a name".

        Both halves come from `load_skills_with_shadows`, so root resolution, the
        precedence between them and bundled-skill discovery stay the loader's business
        and no client re-derives them (issue #2569, criterion 2). A tree without a
        collision answers the same list it always did, with `shadows` empty — that is
        criterion 4, and it is a property of the reply rather than of a renderer.

        Read live, not from a snapshot: the same reason the prompt reads them live, so a
        skill installed while the app is open appears on the next open of the dialog.
        """
        # No cwd is "a caller with no session", and the loader already owns what
        # that means (`agent_dir=None` → its own documented fallback). Passing a
        # resolved-here default instead would be the second rule #2563 removed.
        skills, shadows = load_skills_with_shadows(Path(cwd) if cwd else None)
        await self._send(ws, {
            "type": "skills_list",
            "skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "source": skill.source,
                    "path": str(skill.path),
                }
                for skill in skills
            ],
            "shadows": [
                {
                    "name": shadow.name,
                    "kept": {"source": shadow.kept.source, "path": str(shadow.kept.path)},
                    "dropped": {
                        "source": shadow.dropped.source,
                        "path": str(shadow.dropped.path),
                    },
                }
                for shadow in shadows
            ],
        })

    async def _handle_list_agents(
        self, ws
    ) -> None:
        """Return every registered Agent, ordered by its latest session activity.

        The rows come from `AgentRegistry`. What stays here is the part that needs the
        daemon: each directory's latest session ``created_at`` (P6 of the GUI
        multi-session rant, 2026-08-10T15:07:19, so the open/new-session dialogs show
        the most recently active first) and its git remote.

        No evolution-workspace filter (rant 2026-08-07T10:48:00): the register holds the
        directories this installation has opened sessions in, and on packaged installs
        the emrg agent's only path IS ~/.emrg/global/evolution/emrg — filtering it hid emrg
        from /rant entirely.
        """
        entries = self._agents.entries()

        # P6 验收（rant 2026-08-10T15:07:19）：项目按"该项目最新会话活跃"倒序
        # ——并行扫描各项目 sessions 目录取最大 created_at（GUI 单连接无法并发
        # list_sessions：_pending 按 respType 键控会互相覆盖，故 daemon 侧聚合）。
        async def _latest_session_at(entry: dict) -> str:
            p = entry.get("path", "")
            if not p:
                return ""
            try:
                sessions = Session.list_sessions(Path(p))
                return sessions[0].get("created_at", "") if sessions else ""
            except (OSError, ValueError, json.JSONDecodeError):
                return ""

        ats = await asyncio.gather(*(_latest_session_at(e) for e in entries))
        ordered = sorted(zip(entries, ats), key=lambda t: t[1], reverse=True)
        # rant 2026-08-19T01:05:47 — _detect_git_remote runs a sync git subprocess per
        # agent; offload to worker threads so a slow git probe never freezes the
        # event loop (websocket clients would otherwise time out during list_agents).
        repos = await asyncio.gather(*(
            asyncio.to_thread(_detect_git_remote, p.get("path", ""))
            for p, _ in ordered
        ))
        agents: list[dict] = [
            {"name": p.get("name", ""),
             "repo": repo,
             "path": p.get("path", ""),
             "latest_session_at": at}
            for (p, at), repo in zip(ordered, repos)
        ]
        await self._send(ws, {
            "type": "agents_list",
            "agents": agents,
        })

    async def _handle_remove_agent(self, name: str, ws) -> None:
        """Drop one row from the register by name; the directory's data stays.

        Deletes only the ``agents.yml`` row — what is on disk under
        ``<path>/.emrg/sessions/`` is preserved, and opening a session there again
        registers the directory anew (P1 of the GUI multi-session feature,
        rant 2026-08-10T15:07:19). Responses:
          {"type": "agent_removed", "removed": true,  "name": name}
          {"type": "agent_removed", "removed": false, "name": name, ...}
        """
        try:
            removed = self._agents.remove(name)
        except OSError:
            logger.exception("remove: failed to write %s", self._agents_log)
            await self._send(ws, {
                "type": "agent_removed",
                "removed": False,
                "name": name,
                "error": "failed to write agents.yml",
            })
            return
        if removed is None:
            # Not "no such entry": the register could not be opened, so nothing was
            # decided. Answering `removed: false` here would tell the host there is no
            # such row about a file this method never read (`#2062`).
            await self._send(ws, {
                "type": "agent_removed",
                "removed": False,
                "name": name,
                "error": "failed to read agents.yml",
            })
            return
        await self._send(ws, {
            "type": "agent_removed",
            "removed": bool(removed),
            "name": name,
        })

    async def _handle_list_models(
        self, ws, session_id: str = "", cwd: str = "",
    ) -> None:
        """Return available models for /model switching.

        A caller that names a session gets **that conversation's** current model
        highlighted, plus ``inherits_global`` saying whether it chose one at all
        (host request, 2026-12-14). Without the flag a picker could only show a name,
        and "this conversation follows the global model" and "this conversation was
        set to the model the global one happens to be" would look the same until the
        global model moved.

        Builds a merged list: the current default model from [llm] config,
        plus any additional models from [[llm.models]]. The default model
        always appears first.
        """
        default_name = self.llm.config.model
        default_ctx = self.llm.config.context_window
        models_config = self.llm.config.models or []

        seen: set[str] = set()
        merged: list[dict] = []

        # Default model always first
        merged.append({"name": default_name, "context_window": default_ctx})
        seen.add(default_name)

        for m in models_config:
            if m.get("name") and m["name"] not in seen:
                merged.append(dict(m))
                seen.add(m["name"])

        current = default_name
        inherits_global = True
        if session_id and cwd:
            choice = self._choice_for_session(
                self._get_or_create_session(session_id, Path(cwd))
            )
            inherits_global = choice.inherits_global
            if not choice.inherits_global:
                current = choice.name

        await self._send(ws, {
            "type": "models_list",
            "models": merged,
            "current": current,
            "session_id": session_id,
            "inherits_global": inherits_global,
        })

    async def _handle_set_model(
        self, model_name: str, ws, session_id: str = "", cwd: str = "",
    ) -> None:
        """Switch the runtime LLM model — the daemon's, or one conversation's.

        Two scopes behind one command (host request, 2026-12-14):

        * **no `session_id`** — the daemon's model, which every conversation follows
          unless it named its own. Not persisted: on restart it reverts to what the
          active profile names, which has been true since `/model` existed.
        * **with `session_id` and `cwd`** — that conversation's model, stored in its
          `meta.json`. An empty `model_name` hands it back to the global model, which
          is a choice like any other and is stored as the *absence* of one.

        A session-scoped switch names its own frame type instead of reusing
        `model_set`: both clients resolve a pending `/model` on that name, so a
        neighbour's model reported under it would clear a switch the client was
        still waiting on and then display a model the daemon is not using there.
        """
        if not session_id:
            frame = self._apply_model_switch(model_name)
            await self._send(ws, frame)
            # Phase 2 broadcast: the daemon's model is global state — all connected
            # clients must see the same model (protocol-contract §2.6.3).
            # The requester already got model_set above; exclude it from _broadcast_all.
            await self._broadcast_all(frame, exclude=ws)
            return
        if not cwd:
            await self._send(ws, {
                "type": "session_model_set",
                "session_id": session_id,
                "error": "set_model with a session_id requires cwd as well",
            })
            return
        frame = self._set_session_model(session_id, cwd, model_name)
        await self._send(ws, frame)
        # Only that conversation's subscribers: its model is not its neighbour's.
        await self._broadcast(session_id, frame)

    def _set_session_model(self, session_id: str, cwd: str, model_name: str) -> dict:
        """Store one conversation's model choice and answer the frame that says so.

        The one writer of the state: the client's switch and the `session_model`
        tool both come through here, so the two cannot store different things or
        report different frames.
        """
        session = self._get_or_create_session(session_id, Path(cwd))
        session.set_model(model_name)
        choice = self._choice_for_session(session)
        return {
            "type": "session_model_set",
            "session_id": session_id,
            # The name the host chose, or "" when the conversation follows the
            # global model — the same spelling an empty `model` sent.
            "model": "" if choice.inherits_global else choice.name,
            "api_model": choice.api_model,
            "context_window": choice.context_window,
            "vision": choice.vision,
            "vision_source": choice.vision_source,
            "inherits_global": choice.inherits_global,
        }

    # ── MCP configuration and session selection ───────────────

    def _mcp_servers_in_effect(self, session) -> list[str]:
        """The configured MCP server names a turn of ``session`` may use."""
        usable = []
        seen: set[str] = set()
        for cfg in self.mcp.config.servers:
            if cfg.problem() or cfg.name in seen:
                continue
            seen.add(cfg.name)
            usable.append(cfg)
        chosen = session.mcp_servers if session is not None else None
        if chosen is not None:
            wanted = set(chosen)
            return [cfg.name for cfg in usable if cfg.name in wanted]
        if not self.mcp.config.enabled:
            return []
        return [cfg.name for cfg in usable if cfg.enabled]

    def _mcp_status_frame(self) -> dict:
        return {
            "type": "mcp_status",
            "enabled": self.mcp.config.enabled,
            "servers": self.mcp.describe(),
        }

    async def _handle_get_mcp(self, ws) -> None:
        await self._send(ws, self._mcp_status_frame())

    async def _handle_set_mcp(self, msg: dict, ws) -> None:
        """Edit this machine's local ``[mcp]`` config and apply it live."""
        cfg = load_mcp_config()
        if isinstance(msg.get("enabled"), bool):
            cfg.enabled = bool(msg["enabled"])
        if isinstance(msg.get("servers"), dict):
            wanted = msg["servers"]
            for server in cfg.servers:
                if server.name in wanted:
                    server.enabled = bool(wanted[server.name])
        elif isinstance(msg.get("servers"), list):
            wanted_list = {}
            for entry in msg["servers"]:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    wanted_list[entry["name"]] = entry.get("enabled", True)
            for server in cfg.servers:
                if server.name in wanted_list:
                    server.enabled = bool(wanted_list[server.name])
        try:
            save_mcp_config(cfg)
        except Exception as exc:  # noqa: BLE001
            logger.error("mcp config save failed: %s", exc)
            await self._send(ws, {
                "type": "mcp_status",
                "error": f"could not write local MCP config: {exc}",
            })
            return
        try:
            await self.mcp.apply_config(cfg)
        except Exception as exc:  # noqa: BLE001
            logger.error("mcp config apply failed", exc_info=True)
            await self._send(ws, {
                "type": "mcp_status",
                "error": f"could not apply MCP config: {exc}",
            })
            return
        frame = self._mcp_status_frame()
        await self._send(ws, frame)
        await self._broadcast_all(frame, exclude=ws)

    async def _handle_set_session_mcp(
        self, session_id: str, cwd: str, servers,
        ws, servers_given: bool = True,
    ) -> None:
        """Set one conversation's MCP server selection (or restore global)."""
        if not session_id or not cwd:
            await self._send(ws, {
                "type": "session_mcp_set",
                "error": "set_session_mcp requires session_id and cwd",
            })
            return
        if servers is not None and not isinstance(servers, list):
            await self._send(ws, {
                "type": "session_mcp_set",
                "session_id": session_id,
                "error": "set_session_mcp: servers must be a list or null",
            })
            return
        if not servers_given:
            await self._send(ws, {
                "type": "session_mcp_set",
                "session_id": session_id,
                "error": "set_session_mcp: servers is required (list or null)",
            })
            return
        session = self._get_or_create_session(session_id, Path(cwd))
        session.set_mcp_servers(servers)
        selected = self._mcp_servers_in_effect(session)
        if selected:
            try:
                await self.mcp.ensure(selected)
            except Exception:  # noqa: BLE001
                logger.error("mcp ensure failed for session %s", session_id, exc_info=True)
        frame = {
            "type": "session_mcp_set",
            "session_id": session_id,
            "servers": session.mcp_servers,
            "effective": selected,
        }
        await self._send(ws, frame)
        await self._broadcast(session_id, frame)

    async def _handle_set_sandbox(
        self, session_id: str, cwd: str, mode: str, ws
    ) -> None:
        """Set a session's sandbox tier — the daemon is the only writer.

        Rant 2026-09-30T09:30:16: a client is an entry point and a display,
        never a place the tier lives. Both clients send this one command, the
        daemon persists it into the session's ``meta.json`` and broadcasts the
        result, which is the whole mechanism behind "set it on one client and
        every client sees it at once".

        Two refusals, and both are reported rather than silently ignored: a
        request missing the session identity cannot be persisted anywhere, and a
        mode outside ``SANDBOX_MODES`` is refused **before** the write, so a typo
        never becomes a stored tier that every later turn inherits.
        """
        if not session_id or not cwd:
            await self._send(ws, {
                "type": "sandbox_set",
                "error": "set_sandbox requires session_id and cwd",
            })
            return
        if mode not in SANDBOX_MODES:
            await self._send(ws, {
                "type": "sandbox_set",
                "session_id": session_id,
                "error": (
                    f"unknown sandbox mode {mode!r} "
                    f"(expected one of {', '.join(SANDBOX_MODES)})"
                ),
            })
            return
        session = self._get_or_create_session(session_id, Path(cwd))
        session.set_sandbox(mode)
        frame = {"type": "sandbox_set", "session_id": session_id, "mode": mode}
        await self._send(ws, frame)
        # Same shape as the model switch above: the requester got its own reply,
        # every other connection is told here, so one client's change is visible
        # in the other client's status line without a reload.
        await self._broadcast_all(frame, exclude=ws)

    async def _handle_set_sandbox_roots(
        self, session_id: str, cwd: str, op: str, path: str, ws,
        kind: str | None = None,
    ) -> None:
        """Add, remove or list a session's host-named writable grants.

        Rant 2026-10-09T09:43:39. The middle tier the mode table was missing: a
        ``workspace-write`` session could reach a file outside its workspace only
        by lifting *every* boundary (``danger-full-access``), and
        ``escalation.hops_from`` lists exactly that one hop. These roots are the
        host's narrower instrument — named per session, visible, removable.

        Three properties this handler inherits from ``_handle_set_sandbox`` and
        keeps deliberately:

        * **the daemon is the only writer** — the session's ``meta.json`` is
          persisted here and nowhere else, and the frame is broadcast so the
          other client shows the same list without a reload;
        * **refusals happen before the write**, so a path this handler rejects is
          never stored and never inherited by a later turn;
        * **the model has no route to it** — this is a client message, not a tool,
          so the only way a root is named is a person typing the command. The
          model's own route out of the tier stays the approval-gated one-hop
          escalation (requirement 4).

        ``op=list`` is a read: it answers the asking connection and announces
        nothing, because a display refresh is not a state change. The two writing
        ops reply to the requester *and* broadcast, excluded from the echo, so the
        frame's shape is the same on both paths and a client renders one thing.

        **``remove`` is judged by its own rules.** ``add`` answers "may this path
        become writable" and applies six granting rules; a withdrawal is not
        asking that, so it applies only the two that read a path — see
        ``judge_root_removal``. A refusal is a path the handler could not read,
        never a policy verdict, and nothing about a removal depends on the tier.
        """
        if not session_id or not cwd:
            await self._send(ws, {
                "type": "sandbox_roots",
                "error": "set_sandbox_roots requires session_id and cwd",
            })
            return
        if op not in ("add", "remove", "list"):
            await self._send(ws, {
                "type": "sandbox_roots",
                "session_id": session_id,
                "error": f"unknown op {op!r} (expected one of add, remove, list)",
            })
            return
        session = self._get_or_create_session(session_id, Path(cwd))
        if op == "list":
            await self._send(ws, self._sandbox_roots_frame(session, op="list"))
            return
        # The policy the *session* is under, so "already covered" is judged
        # against the tier in force and against the roots already stored — naming
        # the workspace, a temp area, or a root added a moment ago is reported
        # rather than repeated (requirement 5).
        policy = resolve_policy(
            mode=resolve_client_tier(session),
            workspace_root=cwd,
            session_id=session_id,
            extra_grants=session.sandbox_grants,
            withheld_roots=session.sandbox_withheld,
        )
        # The op's own judge. They are two functions because they answer two
        # questions: `add` applies the six granting rules (is this a path the
        # policy may open), `remove` applies only the two that read a path. One
        # judge for both let the existence rule run on removals, which made a
        # root whose path was deleted impossible to withdraw (measured
        # 2026-10-09 on head `4eb69bab`).
        verdict = (
            judge_root_removal(path, policy, kind) if op == "remove"
            else judge_extra_root(path, policy, kind)
        )
        if verdict.refusal:
            await self._send(
                ws, self._sandbox_roots_frame(session, op=op, error=verdict.refusal)
            )
            return
        if op == "remove":
            # Removal is idempotent and never a policy refusal: a path that is not
            # in the list is answered with the list as it stands, which is the
            # state the host asked for. (A path that cannot be *read* is refused
            # above, and that is the judge's rule rather than this one's.) The
            # comparison is on the canonical target, so a path removed with a
            # different spelling than it was added with still comes out, and the
            # **kind is carried through** rather than re-read off the disk: a
            # `set_sandbox_roots` round trip here would have re-decided every
            # remaining grant's kind from the filesystem (issue #2492).
            remaining = [
                grant for grant in session.sandbox_grants
                if grant.target != verdict.canonical
            ]
            removed = len(remaining) != len(session.sandbox_grants)
            if removed:
                session.set_sandbox_grants(remaining)
            # A default takes effect without anyone typing anything, so the only
            # way to withdraw one is to record the withdrawal: it is state, not
            # absence from a list nobody wrote (requirement 3 of issue #2492). A
            # session grant that shadows a default is withdrawn for the same
            # reason — removing it alone would uncover the default underneath.
            withdrew_default = False
            if any(
                canonical_path(target) == verdict.canonical
                for target in manifest_targets()
            ):
                if verdict.canonical not in session.sandbox_withheld:
                    session.set_sandbox_withheld(
                        [*session.sandbox_withheld, verdict.canonical]
                    )
                    withdrew_default = True
            if removed and withdrew_default:
                notice = (
                    f"{verdict.canonical!r} removed, and it was in the installation's "
                    "default manifest — withdrawn for this session as well"
                )
            elif removed:
                notice = None
            elif withdrew_default:
                notice = (
                    f"{verdict.canonical!r} is an installation default, not a root this "
                    "session named — withdrawn for this session"
                )
            elif verdict.canonical in session.sandbox_withheld:
                notice = (
                    f"{verdict.canonical!r} is already withdrawn for this session — "
                    "nothing to remove"
                )
            else:
                notice = (
                    f"{verdict.canonical!r} was not one of this session's grants and is "
                    "no installation default — nothing to remove"
                )
        else:
            # `store` is the judge's decision, not something inferred from a
            # notice: a root already covered is not stored, while one named at
            # `read-only` is stored *and* carries a notice. Reading a notice as
            # "do not store" kept nothing in that second case while the sentence
            # told the host it had (measured 2026-10-09 on head `4eb69bab`).
            notice = verdict.notice
            if verdict.store and verdict.grant is not None:
                session.set_sandbox_grants([*session.sandbox_grants, verdict.grant])
                # Naming a withdrawn default again is a re-grant, so the
                # withdrawal is lifted; leaving it would store a grant the
                # derivation then subtracts, which reads as a command that did
                # nothing.
                if verdict.grant.target in session.sandbox_withheld:
                    session.set_sandbox_withheld([
                        target for target in session.sandbox_withheld
                        if target != verdict.grant.target
                    ])
        frame = self._sandbox_roots_frame(session, op=op, notice=notice)
        await self._send(ws, frame)
        await self._broadcast_all(frame, exclude=ws)

    def _sandbox_roots_frame(
        self, session: Session, op: str, notice: str | None = None,
        error: str | None = None,
    ) -> dict:
        """The one ``sandbox_roots`` frame — list, write and refusal alike.

        Three ops and two failure shapes used to build five dicts in this
        handler, which is five places for one of them to drift. There is one
        producer now, and the frame carries the surface **twice** on purpose:

        * ``roots`` — the session's own grants as paths. Every existing reader
          speaks this (the TUI's confirmation line, ``meta.sandbox_roots`` on a
          resume), and it means exactly what it always did: what the host named,
          not what the manifest supplied.
        * ``grants`` — the whole writable surface typed, with provenance
          (requirement 3 of issue #2492): the session's grants first, then the
          installation defaults this session has not withdrawn. A default that
          no client could display would be the deployment constant host decision
          D5 deleted, under a new name; showing it with ``source`` is what makes
          «withdraw this» a command a person can type.
        * ``withheld`` — the defaults this session withdrew, so a client shows
          why a name is missing rather than leaving it unexplained.

        ``stored_grants`` and not ``granted_grants``: this is the display, and a
        grant named at ``read-only`` is on the session's list even though the
        tier grants nothing — hiding it would tell the host their command did
        nothing (the add path says when it takes effect).

        :param session: the session whose surface is being reported.
        :param op: the op that produced the frame — ``add``, ``remove`` or ``list``.
        :param notice: what to tell the host when the outcome is more than a
            plain acceptance.
        :param error: the refusal, when the op was refused.
        :returns: the frame to send and broadcast.
        """
        policy = resolve_policy(
            mode=resolve_client_tier(session),
            workspace_root=str(session.cwd),
            session_id=session.session_id,
            extra_grants=session.sandbox_grants,
            withheld_roots=session.sandbox_withheld,
        )
        frame = {
            "type": "sandbox_roots",
            "session_id": session.session_id,
            "op": op,
            "roots": session.sandbox_roots,
            "grants": [grant.as_wire() for grant in stored_grants(policy)],
            "withheld": session.sandbox_withheld,
        }
        # A key is **present** when it has something to say, and absent
        # otherwise: both clients read a notice or a refusal by checking whether
        # the key is there, so a `None` value would read as "there is a refusal,
        # and it is nothing" — the shape `tests/test_sandbox_extra_roots.py`
        # caught on the first frame this helper produced.
        if notice is not None:
            frame["notice"] = notice
        if error is not None:
            frame["error"] = error
        return frame

    def _resolve_choice(self, name: str | None, *, inherits_global: bool = False) -> ModelChoice:
        """One model name, resolved into everything a turn needs from it.

        The **one** resolver: `/model`'s global switch, a session's own choice and
        the model a request is actually sent to all call it, so a profile entry's
        display name, API id, context window and image flag cannot be resolved one
        way for the status line and another way for the request.

        An empty name means the global model and answers with the values startup
        already put on `self.llm.config` — not with a fresh lookup, because the
        global model is the profile's own `[llm] model` and may name no entry at
        all. A name that matches no `[[llm.models]]` entry keeps the global context
        window, which is what `/model` has always done for an unknown name.
        """
        cfg = self.llm.config
        if not name:
            return ModelChoice(
                name=cfg.model,
                api_model=cfg.model,
                context_window=int(cfg.context_window),
                vision=bool(cfg.vision),
                vision_source="global",
                inherits_global=True,
            )
        entry = find_model_entry(cfg.models, name)
        api_model = name
        window = int(cfg.context_window)
        if entry is not None:
            # `find_model_entry` matches the display name or the API id, so a switch
            # that names either one reads the same entry's window (the drift
            # `find_model_entry` exists to close).
            api_model = entry.get("model") or name
            declared = entry.get("context_window")
            if isinstance(declared, int) and not isinstance(declared, bool) and declared > 0:
                window = declared
        vision, source = resolve_model_vision(cfg.models, name, cfg.vision_default)
        return ModelChoice(
            name=name,
            api_model=api_model,
            context_window=window,
            vision=vision,
            vision_source=source,
            inherits_global=inherits_global,
        )

    def _choice_for_session(self, session: Session | None) -> ModelChoice:
        """The model this session's turns run with: its own choice, else the global one."""
        name = session.model if session is not None else None
        return self._resolve_choice(name, inherits_global=not name)

    def _active_choice(self) -> ModelChoice:
        """The model now in force: the running turn's, or the global one outside a turn.

        Every reader of a model's *capabilities* inside the loop asks this rather
        than `self.llm.config`, because the two disagree exactly when a session named
        its own model — and the disagreement would be a request sent to one model at
        another model's context budget, or an image handed to a model that cannot
        see (`vision`).
        """
        current = model_scope.current()
        return current if current is not None else self._resolve_choice(None)

    def _apply_model_switch(self, model_name: str) -> dict:
        """The state change behind `/model`, as one reusable step.

        Split out for the config hot-reload path (rant 2026-09-17T16:52:57):
        an edited `[llm] model` must travel *this* path rather than a bare
        `self.llm.config.model = …`, or the change skips the usage-anchor
        invalidation (Dev.to 3dh3g) and the `context_window` / `vision`
        resolution that a switch is supposed to carry. Returns the `model_set`
        frame payload; the caller decides who is told.
        """
        old_model = self.llm.config.model
        old_ctx = self.llm.config.context_window
        old_vision = self.llm.config.vision

        # The entry's window, its API id and its image flag come from `_resolve_choice`
        # — the same resolver a session's own choice goes through, so a switch and a
        # session cannot disagree about what a name means. The history of why that
        # matters is the resolver's own docstring (rant 2026-09-17T16:53:02).
        choice = self._resolve_choice(model_name)

        self.llm.config.model = choice.api_model
        if choice.api_model != old_model:
            # Community feedback 2026-08-26T18:21:30 (Dev.to 3dh3g): a real
            # API model change invalidates every usage anchor — the base held
            # the previous provider's real prompt_tokens, which would mix
            # with the new estimate delta on the next auto-compact projection.
            self._invalidate_usage_anchors_on_switch()
        self.llm.config.context_window = choice.context_window
        self.llm.config.vision = choice.vision

        logger.info(
            "model switched: %s → %s (api=%s, context_window: %d → %d, "
            "vision: %s → %s, source: %s)",
            old_model, model_name, choice.api_model, old_ctx, choice.context_window,
            old_vision, choice.vision, choice.vision_source,
        )

        return {
            "type": "model_set",
            "model": model_name,
            "context_window": choice.context_window,
            # The effective value, not the declaration (rant 2026-09-17T16:53:02):
            # a client that reads the profile's static value reads something else
            # than what the daemon will do with an image.
            "vision": choice.vision,
            "vision_source": choice.vision_source,
            "previous": old_model,
            # This frame is the global switch: it names no session and says so, which
            # is how a client tells "the daemon's model moved" from "one
            # conversation's model moved" when both arrive on the same connection.
            "session_id": "",
            "inherits_global": True,
        }

    @staticmethod
    def _session_cwd_from_meta(session_id: str) -> str:
        """Where a session id was opened, read from the global index and its meta.

        The sender names an id, not a directory: the index exists so any session can
        locate another (`emrg/sessions_index.py`), and asking the sender for a path
        as well would make every message carry a second fact that can disagree with
        the first. Answers ``""`` for an id no index row names — the caller reports
        that rather than inventing a directory to run in.
        """
        from emrg.sessions_index import _load, sessions_index_path

        index = _load(sessions_index_path())
        entry = index.get(session_id) if isinstance(index, dict) else None
        if not isinstance(entry, str) or not entry:
            return ""
        meta_path = Path(entry) / "meta.json"
        try:
            if _non_regular_kind(meta_path) is not None:
                return ""
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        cwd = meta.get("cwd") if isinstance(meta, dict) else None
        return cwd if isinstance(cwd, str) else ""

    @staticmethod
    def _last_assistant_text(session: Session) -> str:
        """The last answer in a session's history — what a waiting sender gets back."""
        for record in reversed(session._read_history()):
            if record.get("type") == "message" and record.get("role") == "assistant":
                return record.get("content") or ""
        return ""

    # ── Session mailbox: addresses, delivery, recall (host request, 2026-12-24) ──

    @staticmethod
    def _delivered_prompt(
        prompt: str, source: str, *,
        sent: Optional[datetime] = None, now: Optional[datetime] = None,
    ) -> str:
        """A delivered message, marked with the address it came from and two times.

        The block opens with the marker and is there because the target's model would
        otherwise read a stranger's text as its own host's words — and answer it in
        a conversation that host is reading. An empty ``source`` is a caller that
        named none, and then nothing is claimed.

        The block names the sender's payload as its address holds it, base64 decoded and
        unmodified — the four fields, not a blob — under a ``sender :`` label, with the
        letter's own text under ``body:``.

        ``sent`` is the moment the message was meant to be sent — the send itself for
        an immediate one, the original slot for a scheduled message delivered late —
        and ``now`` the moment it was written into the inbox. Both are fixed when the
        letter is written, so every later round reads the same line; a late delivery
        carries no other word for it, because the two times say so by themselves.
        """
        if not source:
            return prompt
        arrival = now or datetime.now().astimezone()
        slot = sent or arrival
        return (
            f"{DELIVERED_MARKER}\n"
            f"sender : {source}\n"
            f"sent : {slot.strftime('%Y-%m-%d %H:%M')}, now {arrival.strftime('%Y-%m-%d %H:%M')}\n"
            "body:\n\n"
            f"{prompt}"
        )

    def _mail_locate(self, address_text: str) -> dict:
        """Decode one recipient address and check it against this machine.

        Three answers: ``{"error"}`` — the address is malformed, names the host, is
        another account's, or names no session here; ``{"remote": True, "addr"}`` —
        the same account, another machine (the caller goes through the relay link);
        or ``{"addr", "session", "cwd"}`` — a session on this machine.
        """
        try:
            addr = decode_address(address_text)
        except AddressError as exc:
            return {"error": str(exc)}
        if addr.is_host:
            return {"error": (
                "that address is the host's own — the host has no inbox, he is sitting "
                "in the session window; a letter must name a session (user_id, mid, "
                "aid, sid)"
            )}
        if addr.is_group:
            return {"error": (
                "that address names a group — a letter to a group is copied to every member "
                "by send_message, and touch_session on it wakes the group's gardener; a "
                "schedule or a recall names one session"
            )}
        user_id, mid, refusal = self._mail_identity()
        if refusal:
            return {"error": refusal}
        if addr.user_id != user_id:
            return {"error": (
                f"account {addr.user_id} is not this machine's account — another "
                "account is not connected yet"
            )}
        if addr.mid != mid:
            return {"remote": True, "addr": addr}
        cwd = self._canonical_session_cwd(addr.sid)
        if not cwd:
            return {"error": (
                f"no session {addr.sid!r} on this machine — its id names no row of the "
                "global session index"
            )}
        aid = self._agent_id_for_cwd(cwd)
        if not aid:
            return {"error": (
                f"the directory {cwd} is not in the agent register — no agent row names "
                "it, so the address cannot be confirmed; open a session there to "
                "register the directory"
            )}
        if aid != addr.aid:
            return {"error": (
                f"the address names agent {addr.aid}; session {addr.sid} belongs to "
                f"agent {aid}"
            )}
        session = self._get_or_create_session(addr.sid, Path(cwd))
        return {"addr": addr, "session": session, "cwd": cwd}

    async def _mail_remote(
        self, kind: str, *, recipient: str, sender: str, request_id: str,
        prompt: str = "", wait_s: int = 0, sent: Optional[datetime] = None,
        rules=None, schedule_id: str = "",
    ) -> dict:
        """Send one ``mail`` frame over the account's link and wait for its result."""
        link = self._relay
        if link is None:
            return {"error": (
                "this machine has no connection to the configuration service — "
                "cross-machine mail goes through it, and this machine is not connected"
            )}
        frame: dict = {
            "type": "mail",
            "kind": kind,
            "request_id": request_id,
            "recipient": recipient,
            "sender": sender,
        }
        if kind in ("send", "touch"):
            frame["prompt"] = prompt
            frame["wait_s"] = int(wait_s)
        elif kind == "schedule_create":
            # The record's message rides the existing `prompt` field (design §06).
            frame["prompt"] = prompt
        if rules is not None:
            frame["rules"] = rules
        if schedule_id:
            frame["schedule_id"] = schedule_id
        if sent is not None:
            frame["sent"] = sent.isoformat()
        result = await link.send_mail(frame)
        if result is None:
            return {"error": (
                "the configuration service did not answer within 10s — it does not "
                "handle mail yet"
            )}
        if not result.get("ok"):
            return {"error": str(result.get("error") or "the other machine refused")}
        return {"text": str(result.get("answer") or "ok")}

    async def _mail_send(
        self, recipient_text: str, prompt: str, *, sender: str,
        sent: Optional[datetime] = None,
    ) -> dict:
        """send_message: one raw letter into the inbox, untouched — no wake.

        ``prompt`` is the letter as its writer wrote it. The address line is added here,
        on the machine that writes the row, so a letter that crosses machines is marked
        once and dated by the clock of the machine it arrives at. ``sent`` is the moment
        the letter was meant to be sent (see ``_delivered_prompt``).
        """
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        request_id = new_task_id()
        slot = sent or datetime.now().astimezone()
        if target.get("remote"):
            out = await self._mail_remote(
                "send", recipient=recipient_text, sender=sender,
                request_id=request_id, prompt=prompt, sent=slot,
            )
            if "error" in out:
                return out
            return {"request_id": request_id, "remote": True, "text": out["text"]}
        session = target["session"]
        try:
            self._inbox_offer(
                session, request_id=request_id,
                prompt=self._delivered_prompt(prompt, sender, sent=slot),
                sender=sender, recipient=recipient_text, wake=False,
            )
        except (
            inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError,
        ) as exc:
            return {"error": f"could not write the inbox: {exc}"}
        await self._broadcast_inbox(session)
        logger.info(
            "letter sent: %s → %s (request %s)",
            sender or "an unnamed sender", recipient_text, request_id,
        )
        return {"request_id": request_id, "session_id": session.session_id}

    async def _mail_touch(self, recipient_text: str, *, sender: str, wait_s: int = 0) -> dict:
        """touch_session: mark every row and start the oldest when the target is idle."""
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return await self._mail_remote(
                "touch", recipient=recipient_text, sender=sender,
                request_id=new_task_id(), wait_s=wait_s,
            )
        session = target["session"]
        path = inbox_store.inbox_path(session._dir)
        try:
            touched = inbox_store.mark_all_touched(path)
        except (
            inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError,
        ) as exc:
            return {"error": f"could not write the inbox: {exc}"}
        if not touched:
            return {"text": "nothing unread in that inbox — the session was not woken."}
        if self._session_busy.get(session.session_id):
            await self._broadcast_inbox(session)
            return {"text": (
                f"{touched} letter(s) marked to be read; the session is mid-turn and "
                "reads them at its next round boundary."
            )}
        try:
            row = inbox_store.earliest_touched(path)
        except (inbox_store.InboxNotRegular, OSError) as exc:
            return {"error": f"could not read the inbox: {exc}"}
        if row is None:
            return {"text": "nothing unread in that inbox — the session was not woken."}
        task = self._start_turn(session, self._req_from_row(session, row))
        await self._broadcast_inbox(session)
        head = f"Woke the session; it is reading {row.get('request_id')} now."
        if wait_s <= 0:
            return {"text": head + " Its answer stays in that conversation."}
        done, _ = await asyncio.wait({task}, timeout=wait_s)
        if not done:
            return {"text": head + (
                f" It did not finish within {wait_s}s; its turn is still running and "
                "its answer stays in that conversation."
            )}
        answer = self._last_assistant_text(session)
        return {"text": head + "\n\nIts final answer:\n\n" + (answer or "(it answered with nothing)")}

    async def _mail_recall(self, recipient_text: str, request_id: str, *, sender: str) -> dict:
        """recall_message: withdraw a letter that is still in the target's inbox."""
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return await self._mail_remote(
                "recall", recipient=recipient_text, sender=sender,
                request_id=request_id,
            )
        session = target["session"]
        path = inbox_store.inbox_path(session._dir)
        try:
            rows = inbox_store.read_rows(path)
        except (inbox_store.InboxNotRegular, OSError) as exc:
            return {"error": f"could not read the inbox: {exc}"}
        if any(row.get("request_id") == request_id and row.get("sender") != sender for row in rows):
            return {"error": "only the sender of that letter can recall it"}
        try:
            removed = inbox_store.remove_row(path, request_id, sender=sender)
        except (
            inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError,
        ) as exc:
            return {"error": f"could not write the inbox: {exc}"}
        if removed:
            await self._broadcast_inbox(session)
            return {"text": f"Recalled {request_id} — it was still in the inbox and never read."}
        if self._history_has_request_id(session, request_id):
            return {"text": f"{request_id} was already delivered into the conversation — it cannot be recalled."}
        return {"text": f"no letter {request_id} in that inbox."}

    # ── Scheduled messages: the tick that delivers what came due (design §04) ──

    #: The longest the timer sleeps between two looks at the record file.
    _SCHEDULED_MAX_SLEEP_S = 60.0

    #: The shortest — a record whose moment has passed must not become a hot loop.
    _SCHEDULED_MIN_SLEEP_S = 0.05

    def _scheduled_session(self, session_id: str) -> Optional[Session]:
        """The session a record targets on this machine, or ``None`` when it is gone."""
        if not session_id:
            return None
        cwd = self._canonical_session_cwd(session_id) or self._session_cwd_from_meta(session_id)
        if not cwd:
            return None
        return self._get_or_create_session(session_id, Path(cwd))

    def _scheduled_rows(self) -> list[dict]:
        """Every schedule this machine keeps, soonest first, each row naming its session.

        One row is a record plus two derivations a client cannot make for itself: the
        title of the session it targets, and whether that session is still on this
        machine. Both come from the global index and the session's own ``meta.json``,
        read only — a listing that called ``_get_or_create_session`` would build the
        sessions it is describing.
        """
        from emrg.sessions_index import _load, sessions_index_path

        try:
            records = scheduled_messages.read_records()
        except (scheduled_messages.ScheduleError, OSError) as exc:
            logger.warning("scheduled messages: could not list: %s", exc)
            return []
        try:
            index = _load(sessions_index_path())
        except OSError:
            index = {}
        rows: list[dict] = []
        for record in records:
            row = dict(record)
            session_id = str(record.get("session_id") or "")
            entry = index.get(session_id) if isinstance(index, dict) else None
            title, found = "", False
            if isinstance(entry, str) and entry:
                meta_path = Path(entry) / "meta.json"
                meta = None
                try:
                    # The kind is asked first: a FIFO at this path blocks every reader,
                    # and this listing runs on the daemon's own message loop.
                    if _non_regular_kind(meta_path) is None:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = None
                if isinstance(meta, dict):
                    found = True
                    title = str(meta.get("title") or "")
            row["session_title"] = title
            row["session_found"] = found
            rows.append(row)
        return sorted(rows, key=lambda item: str(item.get("next_at") or ""))

    def _scheduled_sleep_seconds(self, now: Optional[datetime] = None) -> float:
        """How long to sleep: the nearest ``next_at`` ahead, at most 60 seconds."""
        moment = now or datetime.now().astimezone()
        try:
            records = scheduled_messages.read_records()
        except (scheduled_messages.ScheduleError, OSError) as exc:
            logger.warning("scheduled messages: could not read the record file: %s", exc)
            return self._SCHEDULED_MAX_SLEEP_S
        soonest: Optional[datetime] = None
        for record in records:
            try:
                at = scheduled_messages.parse_instant(record.get("next_at"), what="next_at")
            except scheduled_messages.ScheduleError:
                continue
            if soonest is None or at < soonest:
                soonest = at
        if soonest is None:
            return self._SCHEDULED_MAX_SLEEP_S
        delta = (soonest - moment).total_seconds()
        return max(self._SCHEDULED_MIN_SLEEP_S, min(self._SCHEDULED_MAX_SLEEP_S, delta))

    async def _deliver_due_scheduled(self, now: Optional[datetime] = None) -> int:
        """One pass: write a row per due moment, wake each session once, advance the record.

        Three orderings are the whole of it:

        * **rows first, the record after** — ``append_row`` drops a repeat ``request_id``,
          so a pass interrupted halfway repeats with the same ids and writes nothing
          twice; advancing first would lose the letter a crash in between did not write;
        * **one wake per session** — every row of a session is appended before
          ``mark_all_touched``, and only an idle session gets a turn; a busy one reads
          the marked rows at its next round boundary as every queued letter does;
        * **a record advances by what was delivered** — a moment is skipped, with a
          warning, only when the session it names is no longer on this machine, because
          nobody can deliver it and keeping the moment would spin the timer.

        Answers how many rows were written.
        """
        moment = now or datetime.now().astimezone()
        try:
            records = scheduled_messages.read_records()
        except (scheduled_messages.ScheduleError, OSError) as exc:
            logger.warning("scheduled messages: no pass: %s", exc)
            return 0
        due = scheduled_messages.due_records(records, moment)
        if not due:
            return 0
        sessions: dict[str, Session] = {}
        rows_by_session: dict[str, list[dict]] = {}
        advanced: dict[str, Optional[dict]] = {}
        for record in due:
            schedule_id = str(record.get("schedule_id") or "")
            try:
                moments = scheduled_messages.due_moments(record, moment)
            except scheduled_messages.ScheduleError as exc:
                logger.warning("scheduled messages: record %s skipped: %s", schedule_id, exc)
                continue
            session = self._scheduled_session(str(record.get("session_id") or ""))
            if session is None:
                logger.warning(
                    "scheduled messages: record %s names session %s, which is not on "
                    "this machine — its %d due moment(s) are skipped and the schedule "
                    "moves on",
                    schedule_id, record.get("session_id"), len(moments),
                )
            else:
                sessions[session.session_id] = session
                sender = str(record.get("sender") or "")
                recipient = self._session_address(session)
                for instant in moments:
                    rows_by_session.setdefault(session.session_id, []).append({
                        "request_id": scheduled_messages.request_id_for(schedule_id, instant),
                        "prompt": self._delivered_prompt(
                            str(record.get("message") or ""), sender,
                            sent=instant, now=moment,
                        ),
                        "images": None,
                        "sandbox": None,
                        "tools": None,
                        "timestamp": instant.isoformat(),
                        "sender": sender,
                        "recipient": recipient,
                        "input_history": True,
                        "touched": False,
                    })
            advanced[schedule_id] = scheduled_messages.advance_record(record, moment)

        written = 0
        failed: set[str] = set()
        for session_id, rows in rows_by_session.items():
            path = inbox_store.inbox_path(sessions[session_id]._dir)
            try:
                for row in rows:
                    if inbox_store.append_row(path, row):
                        written += 1
                inbox_store.mark_all_touched(path)
            except (
                inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError,
            ) as exc:
                failed.add(session_id)
                logger.warning(
                    "scheduled messages: could not write the inbox of %s: %s",
                    session_id, exc,
                )

        kept: list[dict] = []
        for record in records:
            schedule_id = str(record.get("schedule_id") or "")
            if schedule_id not in advanced:
                kept.append(record)
                continue
            if str(record.get("session_id") or "") in failed:
                kept.append(record)  # its rows are not written; try again next pass
                continue
            moved = advanced[schedule_id]
            if moved is not None:
                kept.append(moved)
        try:
            scheduled_messages.write_records(kept)
        except scheduled_messages.ScheduleError as exc:
            logger.warning("scheduled messages: could not rewrite the record file: %s", exc)

        for session_id, session in sessions.items():
            if session_id in failed:
                continue
            if not self._session_busy.get(session_id):
                try:
                    row = inbox_store.earliest_touched(inbox_store.inbox_path(session._dir))
                except (inbox_store.InboxNotRegular, OSError):
                    row = None
                if row is not None:
                    self._start_turn(session, self._req_from_row(session, row))
            await self._broadcast_inbox(session)
        return written

    async def _scheduled_timer(self) -> None:
        """The one timer: deliver what is due, then sleep to the nearest ``next_at``."""
        while True:
            try:
                written = await self._deliver_due_scheduled()
                if written:
                    logger.info("scheduled messages: delivered %d letter(s)", written)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("scheduled messages: a delivery pass failed", exc_info=True)
            await asyncio.sleep(self._scheduled_sleep_seconds())

    # ── scheduled messages: this machine's record file ───────────────────

    #: How much of a scheduled message `list_scheduled` prints on its line.
    _SCHEDULE_HEAD_CHARS = 60

    def _schedule_session(self, recipient_text: str) -> dict:
        """The session a schedule is filed against on this machine, or why it is not here.

        A schedule lives on the machine that owns its target session (design §01), so an
        address on another machine is refused here — the caller's own dispatch sends it
        over the relay instead; _mail_locate already told the two apart.
        """
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return {"error": (
                f"{recipient_text} is on another machine — a schedule is written on the "
                "machine that owns its target session"
            )}
        return {"session_id": target["addr"].sid, "recipient": recipient_text}

    def _schedule_create_at(
        self, recipient_text: str, *, sender: str, message: str, rules,
        schedule_id: str,
    ) -> dict:
        """Write one schedule into this machine's record file (design §03)."""
        target = self._schedule_session(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if not schedule_id:
            return {"error": "a schedule needs its schedule_id"}
        try:
            record = scheduled_messages.build_record(
                schedule_id=schedule_id, session_id=target["session_id"],
                sender=sender, message=message, rules=rules,
            )
            scheduled_messages.add_record(record)
        except scheduled_messages.ScheduleError as exc:
            return {"error": str(exc)}
        logger.info(
            "scheduled: %s → %s (schedule %s, next %s)",
            sender or "an unnamed sender", recipient_text, schedule_id,
            record.get("next_at", ""),
        )
        return {"text": (
            f"Scheduled {schedule_id} for {recipient_text}; next at "
            f"{record.get('next_at', '')}."
        )}

    def _schedule_list_at(self, recipient_text: str) -> dict:
        """One line per schedule of one session, soonest first, each starting at its id."""
        target = self._schedule_session(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        try:
            records = scheduled_messages.records_for(target["session_id"])
        except scheduled_messages.ScheduleError as exc:
            return {"error": str(exc)}
        if not records:
            return {"text": f"no scheduled messages for {recipient_text}"}
        lines = []
        for record in records:
            body = " ".join(str(record.get("message") or "").split())
            if len(body) > self._SCHEDULE_HEAD_CHARS:
                body = body[: self._SCHEDULE_HEAD_CHARS] + "…"
            rules = json.dumps(record.get("rules") or [], ensure_ascii=False)
            lines.append(
                f"{record.get('schedule_id', '')} next {record.get('next_at', '')} "
                f"rules {rules} — {body}"
            )
        return {"text": "\n".join(lines)}

    def _schedule_cancel_at(self, recipient_text: str, schedule_id: str) -> dict:
        """Delete one schedule of one session; an id with no record there is an error."""
        target = self._schedule_session(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if not schedule_id:
            return {"error": "a cancel needs the schedule_id list_scheduled printed"}
        try:
            removed = scheduled_messages.cancel_record(
                schedule_id, session_id=target["session_id"],
            )
        except scheduled_messages.ScheduleError as exc:
            return {"error": str(exc)}
        if not removed:
            return {"error": (
                f"no scheduled message {schedule_id!r} targets {recipient_text}"
            )}
        logger.info("schedule cancelled: %s (schedule %s)", recipient_text, schedule_id)
        return {"text": f"Cancelled {schedule_id}."}

    async def _schedule_create(
        self, recipient_text: str, *, sender: str, message: str, rules,
        schedule_id: str,
    ) -> dict:
        """schedule_message: this machine's record file, or the relay when the target is not."""
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return await self._mail_remote(
                "schedule_create", recipient=recipient_text, sender=sender,
                request_id=new_task_id(), prompt=message, rules=rules,
                schedule_id=schedule_id,
            )
        return self._schedule_create_at(
            recipient_text, sender=sender, message=message, rules=rules,
            schedule_id=schedule_id,
        )

    async def _schedule_list(self, recipient_text: str, *, sender: str) -> dict:
        """list_scheduled: the record file here, or the relay's answer."""
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return await self._mail_remote(
                "schedule_list", recipient=recipient_text, sender=sender,
                request_id=new_task_id(),
            )
        return self._schedule_list_at(recipient_text)

    async def _schedule_cancel(
        self, recipient_text: str, schedule_id: str, *, sender: str,
    ) -> dict:
        """cancel_scheduled: the record file here, or the relay's answer."""
        target = self._mail_locate(recipient_text)
        if "error" in target:
            return {"error": target["error"]}
        if target.get("remote"):
            return await self._mail_remote(
                "schedule_cancel", recipient=recipient_text, sender=sender,
                request_id=new_task_id(), schedule_id=schedule_id,
            )
        return self._schedule_cancel_at(recipient_text, schedule_id)

    # ── groups: the roster from the service, the board on the owner machine ──
    #
    # A group is a roster of sessions — kept by the service, pushed onto the account's link
    # and held in `self._relay.groups` — and a board: a directory of files on the machine
    # that made the group. The gardener is a session on that machine, in that directory, and
    # it is not a member. A letter only fills an inbox; a mention wakes (design §08).

    #: How often a fresh gardener wakes itself to read its group's board.
    _GARDENER_CRON = "*/30 * * * *"

    #: The longest a board item's key may be, in bytes (design §09).
    _GROUP_KEY_MAX_BYTES = 128

    #: The largest a board item may be, in bytes (design §09).
    _GROUP_ITEM_MAX_BYTES = 256 * 1024

    #: The board item a group's own conversation is written to, one JSON object a line
    #: (host, 2027-01-02: 群点进去是一片会话). The board is where a group's things already
    #: live, so its history is one more board item — the service keeps the roster and
    #: nothing else.
    _GROUP_HISTORY_KEY = "messages.jsonl"

    #: How many of the last messages one read answers with.
    _GROUP_HISTORY_KEEP = 200

    def _relay_groups(self) -> list[dict]:
        """The account's group roster as the service last pushed it.

        A deleted group is not in it — the frame carries only the rows whose ``deleted_at``
        is NULL, so "not in the roster" is what "deleted" looks like from here.
        """
        link = self._relay
        rows = link.groups if link is not None else []
        return [row for row in rows if isinstance(row, dict) and row.get("group_id")]

    #: How long a `group_create` waits for the service's roster push to name the new group.
    _GROUP_ROSTER_WAIT = 3.0

    async def _group_wait_in_roster(self, group_id: str) -> None:
        """Wait, bounded, until the roster this machine holds names ``group_id``.

        The service pushes the account's roster to every machine of it after a write
        (apps `announce_groups`), so the group a client was just told about reaches this
        machine's roster a moment later, over the relay. Answering the create before that
        arrival would send the page back for a roster that does not have the group yet.
        """
        if not group_id:
            return
        deadline = time.monotonic() + self._GROUP_ROSTER_WAIT
        while self._group_row(group_id) is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    def _group_row(self, group_id: str) -> Optional[dict]:
        """One roster row by its id, or ``None`` when this account's roster has no such row."""
        for row in self._relay_groups():
            if str(row.get("group_id") or "") == group_id and not row.get("deleted_at"):
                return row
        return None

    def _group_board_dir(self, group_id: str) -> Path:
        """Where the board of one group lives: ``<config dir>/groups/<group_id>/``."""
        return config_dir() / "groups" / group_id

    def _group_gardener_session_id(self, group_id: str) -> str:
        """The gardener's session id — derived from the group, so it is never stored twice."""
        return f"gardener-{group_id}"

    def _group_member_address(self, user_id: str, member: dict) -> str:
        """One member's session address, out of the three fields the roster keeps."""
        mid = str(member.get("machine_id") or "")
        aid = str(member.get("aid") or "")
        sid = str(member.get("sid") or "")
        if not (user_id and mid and aid and sid):
            return ""
        return session_address(user_id, mid, aid, sid)

    async def _group_candidates(self) -> list[dict]:
        """Every session a group could name, each with the address that names it.

        A member is a session, so a list to pick one from is the account's sessions: this
        machine's register read off disk and every other machine's published listing — the
        same two sources `list_all_sessions` reads. The address is built here because its
        four parts are the daemon's to know; a client holding ids it was never given would
        be spelling a grammar it cannot check. A row whose four parts are not all known is
        left out rather than handed over with a hole in its address.
        """
        user_id, mid, _refusal = self._mail_identity()
        if not user_id:
            return []
        rows: list[dict] = []

        def add(machine_id: str, aid: str, sid: str, *, title: str, agent: str,
                updated_at: str, remote: bool) -> None:
            if not (machine_id and aid and sid):
                return
            rows.append({
                "address": session_address(user_id, machine_id, aid, sid),
                "session_id": sid,
                "aid": aid,
                "machine_id": machine_id,
                "agent": agent,
                "title": title,
                "updated_at": updated_at,
                "remote": remote,
            })

        for entry in self._agents.entries():
            path = str(entry.get("path") or "")
            aid = str(entry.get("aid") or "")
            name = str(entry.get("name") or "")
            if not path or not aid:
                continue
            try:
                found = await asyncio.to_thread(Session.list_sessions, Path(path))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            for row in found:
                if isinstance(row, dict):
                    add(
                        mid, aid, str(row.get("session_id") or ""),
                        title=str(row.get("title") or ""), agent=name,
                        updated_at=str(row.get("updated_at") or ""), remote=False,
                    )
        for machine in (self._relay.machines if self._relay is not None else []):
            if not isinstance(machine, dict):
                continue
            machine_id = str(machine.get("machine_id") or "")
            if not machine_id or machine_id == mid:
                continue
            listing = machine.get("listing")
            rows_of = listing.get("sessions") if isinstance(listing, dict) else None
            for row in rows_of or []:
                if isinstance(row, dict):
                    add(
                        machine_id, str(row.get("aid") or ""),
                        str(row.get("session_id") or ""),
                        title=str(row.get("title") or ""),
                        agent=str(row.get("agent") or ""),
                        updated_at=str(row.get("updated_at") or ""), remote=True,
                    )
        rows.sort(key=lambda item: item["updated_at"], reverse=True)
        return rows

    async def _on_groups(self) -> None:
        """The roster frame arrived: build the gardeners this machine owes, cancel the rest.

        The board is on the owner machine and the gardener is a session there, so this is
        that machine's work and nobody else's. A group of ours with no gardener gets one —
        board directory, register row, session, its own scheduled wake-up — and the address
        goes back to the roster with a PATCH. A group that is paused, and a group that has
        left the roster (deleted), loses the gardener's own scheduled message. Nothing else
        on disk moves: the directory, the register row and the session all stay (§08).
        """
        rows = self._relay_groups()
        _, mid, _ = self._mail_identity()
        mine = {
            str(row["group_id"]): row for row in rows
            if mid and str(row.get("owner_machine") or "") == mid
        }
        previous = self._group_own
        self._group_own = mine
        for group_id in list(mine):
            await self._group_ensure_gardener(group_id, mine[group_id])
            if mine[group_id].get("paused_at"):
                self._group_cancel_gardener_schedule(group_id)
        for group_id in previous:
            if group_id not in mine:
                self._group_cancel_gardener_schedule(group_id)
        await self._broadcast_groups()

    async def _broadcast_groups(self) -> None:
        """Hand the roster to every client connected here — a group page draws from it."""
        await self._broadcast_all({"type": "groups", "groups": self._relay_groups()})

    async def _group_ensure_gardener(self, group_id: str, row: dict) -> None:
        """Give one group of this machine its gardener, once, and report the address back."""
        if row.get("gardener") or group_id in self._group_building:
            return
        self._group_building.add(group_id)
        try:
            board = self._group_board_dir(group_id)
            try:
                board.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("group %s: the board directory cannot be made: %s", group_id, exc)
                return
            # The register row is what makes the session addressable at all: an address is
            # only ever read off a directory through `_agent_id_for_cwd` (design §07).
            self._register_agent(board)
            session = self._get_or_create_session(
                self._group_gardener_session_id(group_id), board,
            )
            self._group_schedule_gardener(group_id, session)
            address = self._session_address(session)
            if not address:
                logger.warning(
                    "group %s: the gardener session has no address — no login, or the board "
                    "directory is not in the agent register", group_id,
                )
                return
            out = await asyncio.to_thread(
                config_service.command_patch_group, group_id, {"gardener": address},
            )
            if not out.get("ok"):
                logger.warning(
                    "group %s: the gardener %s was not reported: %s", group_id, address, out,
                )
                return
            logger.info("group %s: gardener %s", group_id, address)
        finally:
            self._group_building.discard(group_id)

    def _group_schedule_gardener(self, group_id: str, session: Session) -> None:
        """File the gardener's own wake-up, once: a session that already has one keeps it."""
        try:
            if scheduled_messages.records_for(session.session_id):
                return
            record = scheduled_messages.build_record(
                schedule_id=f"sched_{group_id}_gardener",
                session_id=session.session_id,
                sender=self._session_address(session),
                message=(
                    f"Your scheduled wake-up for group {group_id}. Read the board in your own "
                    "directory (`group_item` list, or the file tools) and the roster (`group` "
                    "show), then wake only the session that should act: send_message puts a "
                    "letter in its inbox, touch_session starts its turn. If the group is "
                    "paused, nothing needs waking."
                ),
                rules=[{"cron": self._GARDENER_CRON}],
            )
            scheduled_messages.add_record(record)
        except (scheduled_messages.ScheduleError, OSError) as exc:
            logger.warning("group %s: the gardener's wake-up was not filed: %s", group_id, exc)

    def _group_cancel_gardener_schedule(self, group_id: str) -> None:
        """Take the gardener's own scheduled message away — pause and delete both do this."""
        sid = self._group_gardener_session_id(group_id)
        try:
            records = scheduled_messages.records_for(sid)
            for record in records:
                scheduled_messages.cancel_record(
                    str(record.get("schedule_id") or ""), session_id=sid,
                )
        except (scheduled_messages.ScheduleError, OSError) as exc:
            logger.warning(
                "group %s: could not cancel the gardener's wake-up: %s", group_id, exc,
            )
            return
        if records:
            logger.info("group %s: %d gardener wake-up(s) cancelled", group_id, len(records))

    def _group_from_address(self, address_text: str) -> dict:
        """The roster row a group address names, or why it names none."""
        try:
            addr = decode_address(address_text)
        except AddressError as exc:
            return {"error": str(exc)}
        if not addr.is_group:
            return {"error": f"{address_text} does not name a group"}
        user_id, _, refusal = self._mail_identity()
        if refusal:
            return {"error": refusal}
        if addr.user_id != user_id:
            return {"error": f"account {addr.user_id} is not this machine's account"}
        row = self._group_row(addr.group_id)
        if row is None:
            return {"error": (
                f"no group {addr.group_id!r} in this account's roster — it may have been "
                "deleted; its board is still on the machine that made it"
            )}
        return {"row": row, "user_id": user_id, "group_id": addr.group_id}

    async def _mail_group_send(
        self, address_text: str, prompt: str, *, sender: str, mention=None,
    ) -> dict:
        """A letter to a group address: one copy per member, and a wake per mention.

        The sender gets no copy of its own letter — it said the thing, in its own
        conversation. ``mention`` names session addresses to wake, whether or not they are
        members, and no address is written to twice. A host message that mentions nobody is
        the one other shape: the gardener gets its own copy and is woken, because a person
        speaking into a group is not waiting to be asked (§08).
        """
        found = self._group_from_address(address_text)
        if "error" in found:
            return {"error": found["error"]}
        row, user_id, group_id = found["row"], found["user_id"], found["group_id"]
        mentions = [str(item).strip() for item in (mention or []) if str(item).strip()]
        copy_list: list[str] = []
        for member in row.get("members") or []:
            if not isinstance(member, dict):
                continue
            address = self._group_member_address(user_id, member)
            if not address or address == sender:
                continue
            copy_list.append(address)
        try:
            from_host = decode_address(sender).is_host if sender else False
        except AddressError:
            from_host = False
        gardener = str(row.get("gardener") or "")
        # A host message that mentions nobody wakes the gardener: it is the session that
        # reads the board and decides whom to wake, so it needs the words to decide on.
        host_wake = gardener if (from_host and not mentions) else ""
        targets: list[str] = []
        for target in copy_list + mentions + ([host_wake] if host_wake else []):
            if target and target not in targets:
                targets.append(target)
        woken: list[str] = []
        for target in mentions + ([host_wake] if host_wake else []):
            if target and target not in woken:
                woken.append(target)
        lettered: list[str] = []
        lost: list[str] = []
        for target in targets:
            out = await self._mail_send(target, prompt, sender=sender)
            if "error" in out:
                lost.append(f"{target} — {out['error']}")
            else:
                lettered.append(target)
        woke: list[str] = []
        not_woken: list[str] = []
        for target in woken:
            out = await self._mail_touch(target, sender=sender, wait_s=0)
            if "error" in out:
                not_woken.append(f"{target} — {out['error']}")
            else:
                woke.append(target)
        record = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "from": sender,
            "text": prompt,
            "mention": mentions,
        }
        await self._group_history_append(group_id, row, record)
        lines = [
            f"Sent to group {group_id}"
            + (f" ({row['name']})" if row.get("name") else "")
            + f": a letter for {len(lettered)} of {len(targets)} recipient(s)."
        ]
        if woke:
            lines.append("Woken: " + ", ".join(woke) + ".")
        if not_woken:
            lines.append("Not woken: " + "; ".join(not_woken) + ".")
        if lost:
            lines.append("Not delivered: " + "; ".join(lost) + ".")
        if woken:
            lines.append(
                "A letter only fills an inbox; the addresses woken are the mentioned ones"
                + (
                    " and the gardener, which a host message that mentions nobody wakes."
                    if host_wake else "."
                )
            )
        elif not mentions:
            lines.append("Nothing was woken: no mention, so no member was touched.")
        return {"text": "\n".join(lines)}

    async def _mail_group_touch(self, address_text: str, *, sender: str, wait_s: int = 0) -> dict:
        """touch_session on a group address lands on the gardener (design §07)."""
        found = self._group_from_address(address_text)
        if "error" in found:
            return {"error": found["error"]}
        gardener = str(found["row"].get("gardener") or "")
        if not gardener:
            return {"error": (
                f"group {found['group_id']} has no gardener yet — the machine that made the "
                "group has not reported one, so there is no session to wake"
            )}
        return await self._mail_touch(gardener, sender=sender, wait_s=wait_s)

    async def _handle_group_item_frame(self, frame: dict) -> None:
        """Another machine asked this one for a board item: check, act, answer (§05)."""
        request_id = str(frame.get("request_id") or "")
        group_id = str(frame.get("group_id") or "")

        async def reply(out: dict) -> None:
            link = self._relay
            if link is None:
                return
            await link.send_mail_result({
                "type": "group_item_result",
                "request_id": request_id,
                "ok": "error" not in out,
                "error": str(out.get("error") or ""),
                "answer": str(out.get("text") or ""),
            })

        row = self._group_row(group_id)
        if row is None:
            await reply({"error": (
                f"no group {group_id!r} in this account's roster — it may have been deleted"
            )})
            return
        _, mid, refusal = self._mail_identity()
        if refusal:
            await reply({"error": refusal})
            return
        if str(row.get("owner_machine") or "") != mid:
            await reply({"error": (
                f"the board of {group_id} is on {row.get('owner_machine')}, not on this machine"
            )})
            return
        await reply(self._group_item_at(
            group_id, str(frame.get("action") or ""), str(frame.get("key") or ""),
            frame.get("body"),
        ))

    async def _group_item_remote(
        self, group_id: str, machine: str, action: str, key: str, body,
    ) -> dict:
        """Ask the machine that holds the board for one item, and wait for its answer."""
        link = self._relay
        if link is None:
            return {"error": (
                "this machine has no connection to the configuration service — the board is "
                "on another machine, and the request goes through that connection"
            )}
        frame: dict = {
            "type": "group_item",
            "request_id": new_task_id(),
            "to_machine": machine,
            "group_id": group_id,
            "action": action,
            "key": key,
        }
        if body is not None:
            frame["body"] = body
        result = await link.send_mail(frame)
        if result is None:
            return {"error": (
                f"{machine} did not answer within 10s — its board cannot be reached"
            )}
        if not result.get("ok"):
            return {"error": str(result.get("error") or f"{machine} refused")}
        return {"text": str(result.get("answer") or "ok")}

    def _group_item_path(self, group_id: str, key: str) -> dict:
        """The path of one board item, or why that key names none."""
        text = key.strip()
        if not text:
            return {"error": "`key` is required — a relative path inside the board"}
        if len(text.encode("utf-8")) > self._GROUP_KEY_MAX_BYTES:
            return {"error": (
                f"`key` is longer than {self._GROUP_KEY_MAX_BYTES} bytes: {text[:40]!r}…"
            )}
        if text.startswith(("/", "\\")) or (len(text) > 1 and text[1] == ":"):
            return {"error": f"`key` must be a relative path inside the board, not {text!r}"}
        parts = [part for part in text.replace("\\", "/").split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            return {"error": (
                f"`key` must stay inside the board — {text!r} is empty or climbs out of it"
            )}
        board = self._group_board_dir(group_id)
        target = board.joinpath(*parts)
        try:
            inside = board.resolve()
            resolved = target.resolve()
        except OSError as exc:
            return {"error": f"the board of {group_id} cannot be resolved: {exc}"}
        if resolved != inside and inside not in resolved.parents:
            return {"error": f"`key` must stay inside the board — {text!r} leaves it"}
        return {"path": target, "key": "/".join(parts)}

    def _group_append_line(self, path: Path, line: str) -> dict:
        """Append one line to a board item, and keep the item inside the cap get reads by.

        `get` refuses an item over `_GROUP_ITEM_MAX_BYTES`, so an append that pushes the
        item past it would leave a file the board itself wrote and the board will not
        read. Both writers of a group's conversation come here, so the cap is asked in
        one place; a read of that item answers the newest `_GROUP_HISTORY_KEEP` rows
        only, so when the cap is reached the oldest lines go.
        """
        raw = line.rstrip("\n") + "\n"
        size = len(raw.encode("utf-8"))
        if size > self._GROUP_ITEM_MAX_BYTES:
            return {"error": (
                f"the line is {size} bytes — more than the "
                f"{self._GROUP_ITEM_MAX_BYTES} bytes a board item may be"
            )}
        kind = _non_regular_kind(path)
        if kind is not None:
            return {"error": special_file_refusal(path, kind)}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"error": f"the board could not be made: {exc}"}
        try:
            existing = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        except (OSError, UnicodeDecodeError) as exc:
            return {"error": f"the item could not be read: {exc}"}
        lines = existing.splitlines()
        total = len(existing.encode("utf-8")) + size
        dropped = 0
        while total > self._GROUP_ITEM_MAX_BYTES and lines:
            total -= len((lines.pop(0) + "\n").encode("utf-8"))
            dropped += 1
        try:
            if dropped:
                atomic_write_bytes("\n".join(lines + [raw.rstrip("\n")]) + "\n", path)
            else:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(raw)
        except OSError as exc:
            return {"error": f"the line could not be appended: {exc}"}
        return {"dropped": dropped}

    def _session_sandbox_mode(self, session_id: str) -> str:
        """The tier one session runs at — what its turn's writes are judged by."""
        if not session_id:
            return DEFAULT_SANDBOX_MODE
        cwd = self._canonical_session_cwd(session_id)
        if not cwd:
            return DEFAULT_SANDBOX_MODE
        try:
            session = Session.load(session_id, Path(cwd))
        except (OSError, ValueError):
            return DEFAULT_SANDBOX_MODE
        return str(getattr(session, "sandbox", "") or DEFAULT_SANDBOX_MODE)

    def _group_item_at(self, group_id: str, action: str, key: str, body) -> dict:
        """One board operation on this machine: list, get, put or delete (design §09)."""
        board = self._group_board_dir(group_id)
        if action == "list":
            if not board.is_dir():
                return {"text": f"the board of {group_id} is empty — no directory at {board}"}
            lines: list[str] = []
            for path in sorted(board.rglob("*")):
                try:
                    if not path.is_file():
                        continue
                    size = path.stat().st_size
                    relative = path.relative_to(board).as_posix()
                except OSError:
                    continue
                lines.append(f"{relative} ({size} bytes)")
            if not lines:
                return {"text": f"the board of {group_id} is empty"}
            return {"text": "\n".join(lines)}
        if action not in ("get", "put", "append", "delete"):
            return {"error": (
                f"unknown action {action!r} — group_item does list, get, put or delete"
            )}
        target = self._group_item_path(group_id, key)
        if "error" in target:
            return {"error": target["error"]}
        path = target["path"]
        label = target["key"]
        try:
            kind = non_regular_kind(path)
            exists = True
        except FileNotFoundError:
            kind, exists = None, False
        except OSError as exc:
            return {"error": f"the item {label!r} cannot be read: {exc}"}
        if exists and kind is not None:
            return {"error": special_file_refusal(path, kind)}
        if action == "append":
            # 一个群自己的对话写在板上，一条消息一行（宿主 2027-01-02「点进一个群是一片会话」）。
            # 追加而不是整份重写：两个成员同时说话，谁也盖不掉谁那一行。
            # 上限与 kind 都由 _group_append_line 问：`get` 拒收超限的条目，追加者自己守住它。
            if not isinstance(body, str):
                return {"error": "`body` is required — the line to append"}
            written = self._group_append_line(path, body)
            if "error" in written:
                return {"error": (
                    f"the item {label!r} could not be appended: {written['error']}"
                )}
            tail = (
                f" Dropped the {written['dropped']} oldest line(s) to stay under the "
                f"{self._GROUP_ITEM_MAX_BYTES}-byte cap."
                if written["dropped"] else ""
            )
            return {"text": f"Appended one line to {label} on the board of {group_id}.{tail}"}
        if action == "get":
            if not exists:
                return {"error": f"no item {label!r} on the board of {group_id}"}
            try:
                size = path.stat().st_size
            except OSError as exc:
                return {"error": f"the item {label!r} cannot be read: {exc}"}
            if size > self._GROUP_ITEM_MAX_BYTES:
                return {"error": (
                    f"the item {label!r} is {size} bytes — more than the "
                    f"{self._GROUP_ITEM_MAX_BYTES} bytes a board item may be"
                )}
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return {"error": f"the item {label!r} cannot be read as UTF-8 text: {exc}"}
            return {"text": text}
        if action == "put":
            if not isinstance(body, str):
                return {"error": "`body` is required — the item's whole text, UTF-8"}
            raw = body.encode("utf-8")
            if len(raw) > self._GROUP_ITEM_MAX_BYTES:
                return {"error": (
                    f"the item is {len(raw)} bytes — more than the "
                    f"{self._GROUP_ITEM_MAX_BYTES} bytes a board item may be"
                )}
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(body, path)
            except OSError as exc:
                return {"error": f"the item {label!r} could not be written: {exc}"}
            return {"text": (
                f"Wrote {label} ({len(raw)} bytes) on the board of {group_id}. A later write "
                "replaces it — nothing here checks a version."
            )}
        if not exists:
            return {"error": f"no item {label!r} on the board of {group_id}"}
        try:
            path.unlink()
        except OSError as exc:
            return {"error": f"the item {label!r} could not be deleted: {exc}"}
        return {"text": f"Deleted {label} from the board of {group_id}."}

    @staticmethod
    def _group_history_parse(text: str) -> list[dict]:
        """One message a line: parse what is readable and drop what is not.

        The item is a plain file on a plain board, written both by this daemon and by
        whatever the owner machine keeps, so a line that is not one object is somebody's
        edit — the conversation still readable is worth more than the item refused.
        """
        rows: list[dict] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("text"), str):
                rows.append(row)
        return rows

    def _group_history_local(self, group_id: str) -> list[dict]:
        """The last messages this machine's own board holds for a group."""
        path = self._group_board_dir(group_id) / self._GROUP_HISTORY_KEY
        try:
            if non_regular_kind(path) is not None:
                return []
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        return self._group_history_parse(text)[-self._GROUP_HISTORY_KEEP:]

    async def _group_history_append(self, group_id: str, row: dict, record: dict) -> None:
        """Write one message onto the board of the machine that holds it.

        The letter has already gone out by the time this runs, so a line that could not
        be written is logged and nothing more: a message that reached every inbox must
        not read as unsent because its record was refused.
        """
        line = json.dumps(record, ensure_ascii=False)
        _, mid, refusal = self._mail_identity()
        if refusal:
            logger.warning("group history %s: %s", group_id, refusal)
            return
        owner = str(row.get("owner_machine") or "")
        if not owner or owner == mid:
            board = self._group_board_dir(group_id)
            written = self._group_append_line(board / self._GROUP_HISTORY_KEY, line)
            if "error" in written:
                logger.warning("group history %s: %s", group_id, written["error"])
            return
        out = await self._group_item_remote(
            group_id, owner, "append", self._GROUP_HISTORY_KEY, line,
        )
        if "error" in out:
            logger.warning("group history %s on %s: %s", group_id, owner, out["error"])

    async def _group_history(self, group_id: str, row: dict) -> dict:
        """A group's conversation: read here, or asked of the machine that holds the board."""
        _, mid, refusal = self._mail_identity()
        if refusal:
            return {"messages": [], "error": refusal}
        owner = str(row.get("owner_machine") or "")
        if not owner or owner == mid:
            return {"messages": self._group_history_local(group_id)}
        out = await self._group_item_remote(
            group_id, owner, "get", self._GROUP_HISTORY_KEY, None,
        )
        if "error" in out:
            # 板上还没有这个文件 = 还没有人在这里说过话，不是一次读失败。
            if "no item" in str(out["error"]):
                return {"messages": []}
            return {"messages": [], "error": str(out["error"])}
        text = str(out.get("text") or "")
        return {"messages": self._group_history_parse(text)[-self._GROUP_HISTORY_KEEP:]}

    def _group_line(self, row: dict) -> str:
        """One roster row on one line, for a list."""
        bits = [str(row.get("group_id") or "")]
        if row.get("name"):
            bits.append(f"name {row['name']!r}")
        bits.append(f"{len(row.get('members') or [])} member(s)")
        if row.get("paused_at"):
            bits.append("paused")
        if not row.get("gardener"):
            bits.append("no gardener yet")
        bits.append(f"owner {row.get('owner_machine') or '?'}")
        return " · ".join(bits)

    def _group_show(self, row: dict) -> str:
        """One roster row in full: every field, then its members as session addresses."""
        user_id = str(row.get("user_id") or "") or self._mail_identity()[0]
        group_id = str(row.get("group_id") or "")
        lines = [
            f"group_id : {group_id}",
            f"name : {row.get('name') or '(unnamed)'}",
            f"owner_machine : {row.get('owner_machine', '')}",
            f"board : {self._group_board_dir(group_id)}  (on that machine)",
            f"gardener : {row.get('gardener') or '(none yet)'}",
            f"paused_at : {row.get('paused_at') or '(not paused)'}",
            f"deleted_at : {row.get('deleted_at') or '(not deleted)'}",
            f"rev : {row.get('rev', '')}",
            f"created_at : {row.get('created_at', '')}",
            f"updated_at : {row.get('updated_at', '')}",
            "members:",
        ]
        members = [item for item in (row.get("members") or []) if isinstance(item, dict)]
        if not members:
            lines.append("  (none)")
        for member in members:
            address = self._group_member_address(user_id, member)
            lines.append(f"  {address or '?'} (joined {member.get('joined_at', '')})")
        return "\n".join(lines)

    async def _run_group_tool(
        self, *, action: str = "", group_id: str = "", name: str = "", members=None,
        add=None, remove=None, paused=None, intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `group` tool's runner: the roster here, and every change at the service."""
        if self._unconfigured is not None:
            return {"error": f"group: the daemon is unconfigured ({self._unconfigured})."}
        what = action or ""
        if what == "list":
            rows = self._relay_groups()
            if not rows:
                return {"text": (
                    "no groups in this account's roster"
                    + ("" if self._relay is not None else
                       " — this machine has no connection to the configuration service")
                )}
            return {"text": "\n".join(self._group_line(row) for row in rows)}
        if what == "show":
            row = self._group_row(group_id)
            if row is None:
                return {"error": (
                    f"no group {group_id!r} in this account's roster — it may have been deleted"
                )}
            return {"text": self._group_show(row)}
        if what == "create":
            out = await asyncio.to_thread(
                config_service.command_create_group, name, list(members or []),
            )
        elif what == "update":
            edit: dict = {}
            if name:
                edit["name"] = name
            if paused is not None:
                edit["paused"] = bool(paused)
            if add:
                edit["add"] = list(add)
            if remove:
                edit["remove"] = list(remove)
            if not edit:
                return {"error": (
                    "nothing to change — update takes name, paused, add or remove"
                )}
            out = await asyncio.to_thread(
                config_service.command_patch_group, group_id, edit,
            )
        elif what == "delete":
            out = await asyncio.to_thread(
                config_service.command_delete_group, group_id,
            )
        else:
            return {"error": (
                f"unknown action {action!r} — group does create, list, show, update or delete"
            )}
        if not out.get("ok"):
            return {"error": str(
                out.get("detail") or out.get("error") or "the configuration service refused"
            )}
        row = out.get("group") if isinstance(out.get("group"), dict) else {}
        logger.info("group %s: %s (intent=%r)", what, row.get("group_id", ""), intent)
        return {"text": self._group_show(row)}

    async def _run_group_item_tool(
        self, *, action: str = "", group_id: str = "", key: str = "", body=None,
        intent: str = "", this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `group_item` tool's runner: the board here, or a frame to the machine that has it."""
        if self._unconfigured is not None:
            return {"error": f"group_item: the daemon is unconfigured ({self._unconfigured})."}
        row = self._group_row(group_id)
        if row is None:
            return {"error": (
                f"no group {group_id!r} in this account's roster — it may have been deleted; "
                "its board is still on the machine that made it"
            )}
        _, mid, refusal = self._mail_identity()
        if refusal:
            return {"error": refusal}
        if (
            action in ("put", "delete")
            and self._session_sandbox_mode(this_session_id) == "read-only"
        ):
            # The tier a session already runs at is the one that judges this, as §09 says: a
            # read-only session reads the board and writes nowhere, the board included.
            return {"error": (
                "this session runs read-only: it may list and read the board, not write or "
                "delete an item"
            )}
        owner = str(row.get("owner_machine") or "")
        if owner == mid:
            out = self._group_item_at(group_id, action, key, body)
        else:
            out = await self._group_item_remote(group_id, owner, action, key, body)
        if "error" in out:
            return {"error": f"group_item: {out['error']}"}
        logger.info("group_item %s %s/%s (intent=%r)", action, group_id, key, intent)
        return {"text": out.get("text", "")}

    async def _handle_mail_frame(self, frame: dict) -> None:
        """A `mail` frame routed here by the configuration service: check, act, answer.

        This machine checks the address names itself (its account and its machine id)
        before touching anything; `sender` is a declaration and the account is the
        trust boundary.
        """
        request_id = str(frame.get("request_id") or "")
        kind = str(frame.get("kind") or "")
        recipient = str(frame.get("recipient") or "")
        sender = str(frame.get("sender") or "")

        async def reply(ok: bool, answer: str = "", error: str = "") -> None:
            link = self._relay
            if link is None:
                return
            await link.send_mail_result({
                "type": "mail_result",
                "request_id": request_id,
                "ok": ok,
                "error": error,
                "answer": answer,
            })

        user_id, mid, refusal = self._mail_identity()
        if refusal:
            await reply(False, error=refusal)
            return
        try:
            addr = decode_address(recipient)
        except AddressError as exc:
            await reply(False, error=str(exc))
            return
        if addr.user_id != user_id or addr.mid != mid:
            await reply(False, error="this machine does not own that address")
            return
        if kind == "send":
            raw_sent = frame.get("sent")
            sent: Optional[datetime] = None
            if isinstance(raw_sent, str) and raw_sent:
                try:
                    sent = datetime.fromisoformat(raw_sent)
                except ValueError:
                    sent = None
            out = await self._mail_send(
                recipient, str(frame.get("prompt") or ""), sender=sender, sent=sent,
            )
        elif kind == "touch":
            wait_s = frame.get("wait_s") or 0
            if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s < 0:
                wait_s = 0
            out = await self._mail_touch(recipient, sender=sender, wait_s=wait_s)
        elif kind == "recall":
            out = await self._mail_recall(recipient, request_id, sender=sender)
        elif kind == "schedule_create":
            out = self._schedule_create_at(
                recipient, sender=sender, message=str(frame.get("prompt") or ""),
                rules=frame.get("rules"),
                schedule_id=str(frame.get("schedule_id") or ""),
            )
        elif kind == "schedule_list":
            out = self._schedule_list_at(recipient)
        elif kind == "schedule_cancel":
            out = self._schedule_cancel_at(
                recipient, str(frame.get("schedule_id") or ""),
            )
        else:
            await reply(False, error=f"unknown mail kind {kind!r}")
            return
        if "error" in out:
            await reply(False, error=out["error"])
            return
        answer = out.get("text") if "text" in out else f"request {out.get('request_id', '')}"
        await reply(True, answer=str(answer or ""))

    def _deliver_offer(
        self, target: str, prompt: str, *, source: str = "", cwd: str = "",
    ) -> dict:
        """`emrg send`: one letter with the host's address, written and woken.

        The daemon runs this turn with **no client attached** — the ability a
        scheduled task already uses — so a message reaches a conversation nobody has
        open, and its answer stays in that conversation whichever way the sender
        leaves. The turn is a task rather than an inline await: the sender is owed an
        acknowledgement now, and its own turn must not stand still waiting on a
        conversation it is only writing to.
        """
        resolved = (
            (cwd or "").strip()
            or self._session_cwd_from_meta(target)
            or self._canonical_session_cwd(target)
            or ""
        )
        if not resolved:
            return {"error": (
                f"no session {target!r} on this machine — the id names no row of "
                "~/.emrg/global/sessions_index.json and no cwd was given. Read that "
                "file for the ids that exist here."
            )}
        session = self._get_or_create_session(target, Path(resolved))
        sender = self._address_for_session_id(source) or self._host_sender_address()
        request_id = f"deliver-{new_task_id()}"
        try:
            offer = self._inbox_offer(
                session,
                request_id=request_id,
                prompt=self._delivered_prompt(prompt, sender),
                sender=sender,
                recipient=self._session_address(session),
                wake=True,
            )
        except (
            inbox_store.InboxUnwritable, inbox_store.InboxNotRegular, OSError,
        ) as exc:
            return {"error": f"could not write the inbox: {exc}"}
        position = 0
        for item in self._inbox_queue(session):
            if item.get("request_id") == request_id:
                position = int(item.get("position") or 0)
        if offer["queued"]:
            return {
                "request_id": request_id, "session_id": target, "queued": True,
                "position": position, "session": session, "task": None,
            }
        task = None
        if offer["row"]:
            task = self._start_turn(session, self._req_from_row(session, offer["row"]))
        logger.info(
            "delivered to session %s (from %s): %s",
            target, sender or "a shell", redact_prefix(prompt, 60),
        )
        return {
            "request_id": request_id, "session_id": target, "queued": False,
            "position": 0, "session": session, "task": task,
        }

    # The three mailbox tool runners below share one shape: check the daemon is
    # configured, derive the calling session's own address, and report what the
    # mailbox methods answered.

    async def _self_sender(self, this_session_id: str, this_cwd: str) -> dict:
        """The calling session's own address, or why it has none."""
        if not this_session_id:
            return {"error": "this turn names no session, so the sender's address is unknown"}
        user_id, mid, refusal = self._mail_identity()
        if refusal:
            return {"error": refusal}
        base = this_cwd or self._canonical_session_cwd(this_session_id) or ""
        aid = self._agent_id_for_cwd(base)
        if not aid:
            return {"error": (
                f"the directory {base or '?'} is not in the agent register, so this "
                "session has no address"
            )}
        return {"address": session_address(user_id, mid, aid, this_session_id)}

    async def _run_send_message_tool(
        self, *, address: str = "", message: str = "", mention=None, intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `send_message` tool's runner: one letter, no wake — or a group's fan-out."""
        if self._unconfigured is not None:
            return {"error": f"send_message: the daemon is unconfigured ({self._unconfigured})."}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "send_message: " + sender["error"]}
        try:
            target = decode_address(address)
        except AddressError as exc:
            return {"error": "send_message: " + str(exc)}
        if target.is_group:
            # A group address is a list of inboxes, not one: the fan-out is the one place
            # that knows both the copy list and who gets woken (design §08).
            out = await self._mail_group_send(
                address, message, sender=sender["address"], mention=mention,
            )
            if "error" in out:
                return {"error": "send_message: " + out["error"]}
            logger.info(
                "group message: %s → %s (intent=%r)",
                sender["address"], address, intent,
            )
            return {"text": out.get("text", "")}
        out = await self._mail_send(address, message, sender=sender["address"])
        if "error" in out:
            return {"error": "send_message: " + out["error"]}
        logger.info(
            "session message: %s → %s (request %s, intent=%r)",
            sender["address"], address, out.get("request_id", ""), intent,
        )
        return {"text": (
            f"Sent to {address}. request_id: {out.get('request_id', '')} — "
            "recall_message takes it while the letter is unread; touch_session wakes "
            "the target."
        )}

    async def _run_touch_session_tool(
        self, *, address: str = "", wait_s: int = 0, intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `touch_session` tool's runner: wake a session, optionally wait."""
        if self._unconfigured is not None:
            return {"error": f"touch_session: the daemon is unconfigured ({self._unconfigured})."}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "touch_session: " + sender["error"]}
        try:
            target = decode_address(address)
        except AddressError as exc:
            return {"error": "touch_session: " + str(exc)}
        if target.is_group:
            # On a group address the wake lands on the gardener: it is the session that reads
            # the board and decides whom to wake, and it is not a member (design §07).
            out = await self._mail_group_touch(
                address, sender=sender["address"], wait_s=wait_s,
            )
        else:
            out = await self._mail_touch(address, sender=sender["address"], wait_s=wait_s)
        if "error" in out:
            return {"error": "touch_session: " + out["error"]}
        logger.info(
            "session woken: %s → %s (wait=%ss, intent=%r)",
            sender["address"], address, wait_s, intent,
        )
        return {"text": out.get("text", "")}

    async def _run_recall_message_tool(
        self, *, address: str = "", request_id: str = "", intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `recall_message` tool's runner: withdraw an unread letter."""
        if self._unconfigured is not None:
            return {"error": f"recall_message: the daemon is unconfigured ({self._unconfigured})."}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "recall_message: " + sender["error"]}
        out = await self._mail_recall(address, request_id, sender=sender["address"])
        if "error" in out:
            return {"error": "recall_message: " + out["error"]}
        logger.info(
            "recall attempt: %s → %s (request %s, intent=%r)",
            sender["address"], address, request_id, intent,
        )
        return {"text": out.get("text", "")}

    # The three scheduled-message runners share the mailbox runners' shape: check the
    # daemon is configured, derive the sender's own address, and turn the call's four
    # address parts into one address — all four empty means this conversation.

    async def _tool_address(
        self, *, user_id: str = "", mid: str = "", aid: str = "", sid: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The address a scheduled-message tool names, or why it names none."""
        filled = {
            "user_id": (user_id or "").strip(),
            "mid": (mid or "").strip(),
            "aid": (aid or "").strip(),
            "sid": (sid or "").strip(),
        }
        if not any(filled.values()):
            return await self._self_sender(this_session_id, this_cwd)
        missing = [key for key, value in filled.items() if not value]
        if missing:
            return {"error": (
                f"the address is missing {', '.join(missing)} — give all four parts, or "
                "leave all four empty for this conversation"
            )}
        return {"address": session_address(
            filled["user_id"], filled["mid"], filled["aid"], filled["sid"],
        )}

    async def _run_schedule_message_tool(
        self, *, user_id: str = "", mid: str = "", aid: str = "", sid: str = "",
        message: str = "", rules=None, intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `schedule_message` tool's runner: one record on the target's machine."""
        if self._unconfigured is not None:
            return {"error": (
                f"schedule_message: the daemon is unconfigured ({self._unconfigured})."
            )}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "schedule_message: " + sender["error"]}
        named = await self._tool_address(
            user_id=user_id, mid=mid, aid=aid, sid=sid,
            this_session_id=this_session_id, this_cwd=this_cwd,
        )
        if "error" in named:
            return {"error": "schedule_message: " + named["error"]}
        out = await self._schedule_create(
            named["address"], sender=sender["address"], message=message,
            rules=rules, schedule_id=str(uuid.uuid4()),
        )
        if "error" in out:
            return {"error": "schedule_message: " + out["error"]}
        logger.info(
            "schedule written: %s → %s (intent=%r)",
            sender["address"], named["address"], intent,
        )
        return {"text": out.get("text", "")}

    async def _run_list_scheduled_tool(
        self, *, user_id: str = "", mid: str = "", aid: str = "", sid: str = "",
        intent: str = "", this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `list_scheduled` tool's runner."""
        if self._unconfigured is not None:
            return {"error": (
                f"list_scheduled: the daemon is unconfigured ({self._unconfigured})."
            )}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "list_scheduled: " + sender["error"]}
        named = await self._tool_address(
            user_id=user_id, mid=mid, aid=aid, sid=sid,
            this_session_id=this_session_id, this_cwd=this_cwd,
        )
        if "error" in named:
            return {"error": "list_scheduled: " + named["error"]}
        out = await self._schedule_list(
            named["address"], sender=sender["address"],
        )
        if "error" in out:
            return {"error": "list_scheduled: " + out["error"]}
        logger.info(
            "schedules read: %s → %s (intent=%r)",
            sender["address"], named["address"], intent,
        )
        return {"text": out.get("text", "")}

    async def _run_cancel_scheduled_tool(
        self, *, user_id: str = "", mid: str = "", aid: str = "", sid: str = "",
        schedule_id: str = "", intent: str = "",
        this_session_id: str = "", this_cwd: str = "",
    ) -> dict:
        """The `cancel_scheduled` tool's runner."""
        if self._unconfigured is not None:
            return {"error": (
                f"cancel_scheduled: the daemon is unconfigured ({self._unconfigured})."
            )}
        sender = await self._self_sender(this_session_id, this_cwd)
        if "error" in sender:
            return {"error": "cancel_scheduled: " + sender["error"]}
        named = await self._tool_address(
            user_id=user_id, mid=mid, aid=aid, sid=sid,
            this_session_id=this_session_id, this_cwd=this_cwd,
        )
        if "error" in named:
            return {"error": "cancel_scheduled: " + named["error"]}
        out = await self._schedule_cancel(
            named["address"], schedule_id, sender=sender["address"],
        )
        if "error" in out:
            return {"error": "cancel_scheduled: " + out["error"]}
        logger.info(
            "schedule cancelled by tool: %s → %s (schedule %s, intent=%r)",
            sender["address"], named["address"], schedule_id, intent,
        )
        return {"text": out.get("text", "")}

    async def _handle_deliver(self, msg: dict, ws) -> None:
        """Deliver a message into a session named by id (client message `deliver`).

        Answers `delivered` as soon as the turn is started or queued, and — when the
        caller names `wait_s` — one `deliver_result` carrying the target's final
        answer, or a refusal naming the budget it used up. The target's turn runs on
        in both cases, and so does its answer staying in its own conversation.
        """
        target = str(msg.get("session_id") or "").strip()
        prompt = msg.get("prompt") or ""
        source = str(msg.get("from_session_id") or "").strip()
        if not target or not isinstance(prompt, str) or not prompt.strip():
            await self._send(ws, {
                "type": "delivered",
                "error": "deliver requires session_id and a non-empty prompt",
            })
            return
        if await self._refuse_an_unsafe_session_id(ws, "deliver", target):
            return
        wait_s = msg.get("wait_s", 0)
        if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s < 0:
            wait_s = 0
        started = self._deliver_offer(
            target, prompt, source=source, cwd=str(msg.get("cwd") or ""),
        )
        if "error" in started:
            await self._send(ws, {
                "type": "delivered", "session_id": target, "error": started["error"],
            })
            return
        if started["queued"]:
            # The queue is what every subscriber draws: a letter waiting behind a turn
            # shows up there, not in this reply alone.
            await self._broadcast_inbox(started["session"])
        await self._send(ws, {
            "type": "delivered",
            "session_id": target,
            "request_id": started["request_id"],
            "queued": started["queued"],
            "position": started["position"],
            "from_session_id": source,
        })
        task = started["task"]
        if wait_s <= 0 or task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=wait_s)
        if not done:
            await self._send(ws, {
                "type": "deliver_result",
                "session_id": target,
                "request_id": started["request_id"],
                "error": (
                    f"the target session did not finish within {wait_s}s; its turn is "
                    "still running and its answer stays in its own conversation."
                ),
            })
            return
        await self._send(ws, {
            "type": "deliver_result",
            "session_id": target,
            "request_id": started["request_id"],
            "text": self._last_assistant_text(started["session"]),
        })

    async def _run_session_model_tool(
        self, *, this_session_id: str = "", this_cwd: str = "",
        session_id: str = "", model: str = "",
    ) -> dict:
        """The `session_model` tool's runner: change one conversation's model."""
        target = (session_id or this_session_id).strip()
        cwd = this_cwd if target == this_session_id else self._session_cwd_from_meta(target)
        if not target or not cwd:
            return {"error": (
                "session_model: I cannot tell which conversation to change — this turn "
                "names no session and no `session_id` was given."
            )}
        frame = self._set_session_model(target, cwd, model)
        await self._broadcast(target, frame)
        if frame["inherits_global"]:
            return {"text": (
                f"Session {target} now follows the global model "
                f"({frame['api_model']}, context {frame['context_window']:,})."
            )}
        return {"text": (
            f"Session {target} now uses {frame['model']} ({frame['api_model']}, context "
            f"{frame['context_window']:,}, images: "
            f"{'yes' if frame['vision'] else 'no'}). The global model is unchanged."
        )}

    async def _handle_resume_session(
        self, session_id: str, cwd: Path, ws
    ) -> None:
        """Validate a session exists and return metadata.

        The client reads history.jsonl directly from disk for display.
        We only confirm the session exists — no records over the wire.

        Rant 2026-08-25T17:38:56 (GUI 会话串线/空历史，根因 2)：此前只查
        session_dir.exists() —— 错误 cwd 的客户端（GUI homedir 兜底）会在
        ~/.emrg/sessions/<sid>/ 误建 0-message 幽灵会话，resume 照常返回成功
        （0 messages），真实会话所在项目反而永远打不开。修复：meta.json 缺失
        或 message_count==0 时，按全局 sessions_index.json 校验请求 cwd 是否为
        该会话真实项目路径；不匹配 → not_found + warning（幽灵目录不再掩盖错误）。
        """
        session_path = session_dir(cwd, session_id)
        meta_path = session_path / "meta.json"

        # ── Ask the meta's kind before opening it ──
        #
        # The rule the three file tools (`#2062`), this daemon's other readers
        # (`#2073`), the memory store (`#2076`) and `Session`'s own files (`#2085`) all
        # share, applied to the one open here that does not go through `Session`; the
        # path family is the same one, and it is **inside the agent the agent works
        # in**, so a `mkfifo` there is the agent's own doing.
        #
        # An **open is not a read**: on a FIFO this `read_text` waits at the open until a
        # writer appears and raises nothing, so the `except (OSError, …)` below cannot
        # bound it — and this handler runs on the daemon's event loop, so the block is
        # every client, the scheduler and the evolution loop. Measured 2026-10-11
        # (`cyc20261011-074557`) by driving *this* handler, one child process per arm
        # under the parent's 8 s cap: a `mkfifo` at
        # `<cwd>/.emrg/sessions/s1/meta.json` left `_handle_resume_session` **not
        # returned**, while the same fixture holding a regular file answered at once.
        #
        # The kind one over is a **second site, not a standard already met**, and which
        # one it is depends on the ghost branch below. A *directory* here raises
        # `IsADirectoryError` from the read, which the `except (OSError, …)` swallows to
        # `meta = {}` — so the answer is decided by what follows: with `message_count`
        # at 0 the ghost check runs, and only when it fires (`canonical is None`, or a
        # cwd that does not match the index) does the not-found frame answer. In the
        # **normal** resume — the session is in the global index at exactly this cwd,
        # which `Session._save_meta_with_title` guarantees for every session it creates
        # — `canonical == cwd`, the branch is skipped, and control reaches
        # `Session.load`, which opens this same path a second time with no handler at
        # all and raises out of this method, past the dispatcher's `await
        # self._handle_resume_session(…)` and into the message loop.
        # Measured 2026-10-11 (`cyc20261011-085014`) on master `0b5f502f`, driving this
        # handler: with a directory at `<cwd>/.emrg/sessions/s_dir_meta/meta.json` and
        # the session indexed at that same cwd, `_process_message` raised
        # `IsADirectoryError`; and one host's reading of the other arm is not the
        # general case — the frame that answered there came from the ghost branch
        # firing, which a macOS `tmp_path` (`/var/…` storing `/private/var/…`, or the
        # reverse) causes by **spelling** alone.
        #
        # So the FIFO is not the only kind this check keeps answering: a directory is
        # the second, and it is the one this method would otherwise leave to raise.
        #
        # Answered here rather than falling through to `meta = {}`: `Session.load` below
        # opens this same file again, so a meta that cannot be opened is not a session
        # this cwd can resume. A missing path is unchanged — `_non_regular_kind` answers
        # `None` for a subject whose `stat` fails.
        kind = _non_regular_kind(meta_path)
        if kind or not session_path.exists() or not meta_path.exists():
            if kind:
                logger.warning(
                    "resume rejected: %s is %s, not a regular file (session %s)",
                    meta_path, kind, session_id,
                )
            reason = f": {meta_path} is {kind}, not a regular file" if kind else ""
            await self._send(ws, {
                "type": "resume_result",
                "session_id": session_id,
                "error": f"Session {session_id} not found{reason}",
            })
            return

        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            meta = {}
        if meta.get("message_count", 0) <= 0:
            canonical = self._canonical_session_cwd(session_id)
            if canonical is None or str(Path(canonical).resolve()) != str(Path(cwd).resolve()):
                logger.warning(
                    "resume rejected: ghost session %s (0 messages) at %s — "
                    "real session lives at %s (canonical cwd from sessions index)",
                    session_id, session_path, canonical or "unknown",
                )
                await self._send(ws, {
                    "type": "resume_result",
                    "session_id": session_id,
                    "error": f"Session {session_id} not found (no messages at this cwd; "
                             "real session lives in its agent — open from the agent's session list)",
                })
                return

        session = Session.load(session_id, cwd)

        await self._send(ws, {
            "type": "resume_result",
            "session_id": session_id,
            "meta": {
                "message_count": session.message_count,
                "compact_count": session.compact_count,
                "created_at": session._created_at,
                "updated_at": session._updated_at,
                "title": session.title,
                # The model this conversation chose, or None when it follows the
                # global one (host request, 2026-12-14, GUI half). It rides the
                # snapshot for the same reason `sandbox` does: `session_model_set`
                # is a broadcast and a broadcast is never replayed, so this is the
                # only frame a client opening the session later can learn the
                # choice from. None is a fact ("no choice of its own"), not an
                # absence of reporting — the global name is never substituted
                # here, because the two part company the moment the global model
                # moves.
                "model": session.model,
                # The MCP servers this conversation selected, or None when it
                # follows the global configuration. Always present so a client
                # can tell "follows global" from "daemon did not report it".
                "mcp_servers": session.mcp_servers,
                # The tier a turn started *here* runs at (rant 2026-09-30T09:30:16):
                # the session's own when it has one, else the ruling's default. It
                # travels with the session snapshot for the same reason `turn` does —
                # a client opening a session must be able to show the state another
                # client set, and `sandbox_set` is a broadcast that is never replayed.
                "sandbox": resolve_client_tier(session),
                # The host-named writable roots ride the same snapshot, for the
                # same reason (rant 2026-10-09T09:43:39 §1): they are session
                # state the daemon owns, `sandbox_roots` is a broadcast that is
                # never replayed, so this is the only frame a client opening a
                # session later can learn them from.
                "sandbox_roots": session.sandbox_roots,
                # Typed and with provenance, so a client opening a session later
                # shows the same surface the live frame carries — the defaults
                # included (issue #2492). One producer, two frames.
                "sandbox_grants": [
                    grant.as_wire() for grant in session.sandbox_grants
                ],
                "sandbox_withheld": session.sandbox_withheld,
                # A client opening a session learns the session's live state
                # here, because `turn_start`/`turn_end` are broadcasts — they
                # are addressed to whoever is subscribed at the time and are
                # never replayed (rant 2026-09-27T18:41:52). Without this, a
                # turn started by another client or by a scheduled task is
                # invisible to the opener, and its elapsed time unshowable.
                "turn": self._session_turn_state(session_id),
                # The letters still waiting in the inbox — read from the file now,
                # so an opener learns what is queued before the next `inbox` frame.
                "queue": self._inbox_queue(session),
            },
        })

    def _canonical_session_cwd(self, session_id: str) -> str | None:
        """Resolve a session's canonical agent cwd from the global sessions index.

        Index maps sid → absolute session dir (<cwd>/.emrg/sessions/<sid>);
        the cwd is the dir 3 levels up (covers home-level sessions too:
        ~/.emrg/sessions/<sid> → cwd = ~).
        """
        try:
            from emrg.sessions_index import sessions_index_path, _load

            data = _load(sessions_index_path())
            dir_str = data.get(session_id)
            if not dir_str:
                return None
            p = Path(dir_str)
            return str(p.parent.parent.parent)
        except Exception:
            logger.debug("canonical session cwd lookup failed", exc_info=True)
            return None

    async def _handle_resolve_session_cwd(
        self, session_id: str, requested_cwd: str, ws
    ) -> None:
        """Answer where a session lives, so a client does not have to guess.

        Rant 2026-09-29T15:52:49 (requirement 6, the client half): the TUI sent
        its **own** cwd with `resume_session`, so a session belonging to another
        agent — a scheduled task's cycle above all — could not be opened from
        `/resume <id>`, and the live frames never arrived for one that could,
        because the broadcast filter is keyed by (session, cwd). The daemon has
        held the fact all along (`_canonical_session_cwd`, the same global index
        the ghost-session guard reads); it was simply not exposed, so the client
        had nothing to ask.

        Two states, and they are deliberately not the same value: `index` when
        the global index knows the session's agent, `unknown` when it does
        not. The requested cwd is **echoed only as a candidate** in the unknown
        case — never relabelled as canonical — because the daemon cannot vouch
        for it, and a client that treats a guess as a fact is the defect this
        command exists to remove. A lookup that fails outright answers `unknown`
        rather than an error: the caller's fallback (keep the cwd you have) is
        the same either way, and an error frame would make "no entry yet" read
        like a broken request.
        """
        canonical = self._canonical_session_cwd(session_id)
        if canonical is None:
            await self._send(ws, {
                "type": "session_cwd_result",
                "session_id": session_id,
                "cwd": None,
                "source": "unknown",
                "requested_cwd": requested_cwd or "",
            })
            return
        await self._send(ws, {
            "type": "session_cwd_result",
            "session_id": session_id,
            "cwd": canonical,
            "source": "index",
        })

    async def _handle_session_roots(self, session_id: str, ws) -> None:
        """Where this machine roots a session's two trees (the file browser's groups).

        Host, 2026-12-17: a conversation opened from another machine showed three empty
        groups — the client answered "no roots" for a `remote|…` id, because the
        directories live on the machine that owns the conversation and it could not name
        them. So the machine that owns the session names them, out of the same index entry
        `_canonical_session_cwd` reads for a resume: the agent's directory, and the
        session's own `<cwd>/.emrg/sessions/<id>` — or the home-level one when that is the
        directory that exists (the rule the client applies to a local session).

        Both `null` means the index does not know this session: the caller draws "not
        measured" rather than rooting a tree at a path nobody vouched for.
        """
        canonical = self._canonical_session_cwd(session_id)
        if canonical is None:
            await self._send(ws, {
                "type": "session_roots",
                "session_id": session_id,
                "agentRoot": None,
                "sessionRoot": None,
                "source": "unknown",
            })
            return
        cwd = Path(canonical)
        in_project = session_dir(cwd, session_id)
        in_home = session_dir(Path.home(), session_id)
        session_root = in_project
        if not in_project.exists() and in_home.exists():
            session_root = in_home
        await self._send(ws, {
            "type": "session_roots",
            "session_id": session_id,
            "agentRoot": str(cwd),
            "sessionRoot": str(session_root),
            "source": "index",
        })

    # ── Session images by command (host report, 2026-12-15) ──────────────
    #: The image types a client may hand a session, and the extension each one is
    #: stored under. The GUI keeps the same whitelist (`EXT_BY_SUB` in `emrg/gui/main.js`);
    #: anything else is refused rather than stored under a name that lies about it.
    _IMAGE_MIME_TO_EXT = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/gif": "gif",
        "image/webp": "webp",
        "image/bmp": "bmp",
        "image/svg+xml": "svg",
    }

    def _session_for_image(self, session_id: str, cwd: str) -> Optional[Session]:
        """The session an image command names, or None when this machine has no such session.

        Exists so that neither image command can create a session directory: a
        conversation is opened from its listing, and an image command for an id this
        machine does not hold is an error rather than an empty conversation to be born
        from a paste. The cwd is the index's when the index knows the session, and the
        caller's otherwise — the same order `resolve_session_cwd` answers in.
        """
        if not session_id or session_id_refusal_reason(session_id):
            return None
        base = self._canonical_session_cwd(session_id) or cwd
        if not base:
            return None
        try:
            entry = session_dir(Path(base), session_id)
        except (OSError, ValueError):
            return None
        if not (entry / "meta.json").exists():
            return None
        try:
            return Session.load(session_id, Path(base))
        except (OSError, ValueError):
            return None

    async def _handle_save_attachment(self, msg: dict, ws) -> None:
        """Store one attached file in the named session's own `files/` directory.

        Host, 2026-12-16: dropping a file into a remote session saved it on the calling
        machine under `<cwd>/.emrg/sessions/remote|…/files/…`, so the turn — which the
        daemon that owns the conversation runs — read a path that does not exist there.
        The bytes travel here in chunks (every socket between the machines caps one frame
        at 16 MB), and the path answered is the one the message names.

        Naming matches `attachment-save.js` on the GUI side: `<stem>_<hash8>[.ext]`, so the
        same file attached twice is one file, and the label keeps the name a person knows.
        """
        session_id = msg.get("session_id") or ""
        upload_id = msg.get("upload_id") or ""
        if not isinstance(session_id, str) or not session_id:
            await self._send(ws, {
                "type": "attachment_saved",
                "error": "save_attachment requires session_id",
            })
            return
        if not isinstance(upload_id, str) or not upload_id:
            await self._send(ws, {
                "type": "attachment_saved",
                "session_id": session_id,
                "error": "save_attachment requires upload_id",
            })
            return
        chunk = msg.get("chunk")
        chunks = self._attachment_uploads.setdefault(upload_id, [])
        if isinstance(chunk, str) and chunk:
            chunks.append(chunk)
        if msg.get("last") is not True:
            await self._send(ws, {
                "type": "attachment_saved",
                "session_id": session_id,
                "received": len(chunks),
            })
            return
        data_b64 = "".join(self._attachment_uploads.pop(upload_id, []))
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except ValueError:
            await self._send(ws, {
                "type": "attachment_saved",
                "session_id": session_id,
                "error": "save_attachment: data is not valid base64",
            })
            return
        session = self._session_for_image(session_id, str(msg.get("cwd") or ""))
        if session is None:
            await self._send(ws, {
                "type": "attachment_saved",
                "session_id": session_id,
                "error": f"session {session_id} not found",
            })
            return
        name = msg.get("name")
        path = self._write_attachment(session, raw, name if isinstance(name, str) else "")
        logger.info("attachment saved for %s: %s (%d bytes)", session_id, path, len(raw))
        await self._send(ws, {
            "type": "attachment_saved",
            "session_id": session_id,
            "path": path,
            "bytes": len(raw),
        })

    @staticmethod
    def _write_attachment(session: "Session", raw: bytes, name: str) -> str:
        """Write one attachment into the session's `files/`, deduped by content."""
        files_dir = session.dir_path / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        clean = "".join(c if (c.isalnum() or c in "._-") else "_" for c in (name or "file"))[:80]
        clean = clean.rstrip("._") or "file"
        stem, dot, ext = clean.partition(".")
        digest = hashlib.blake2b(raw, digest_size=4).hexdigest()
        suffix = f".{ext}" if dot and ext else ""
        filename = f"{stem}_{digest}{suffix}"
        target = files_dir / filename
        # Ask the kind before writing (the rule the whole daemon follows): `exists()` is
        # true for a FIFO there too, and a write that fell through to one would block this
        # event loop until a reader appeared. A regular file with the same bytes is the
        # dedup answer; anything else at that name sends the write to the next free name.
        if target.exists() and _non_regular_kind(target) is None:
            return str(target)
        if target.exists():
            counter = 1
            while True:
                target = files_dir / f"{stem}_{digest}_{counter}{suffix}"
                if not target.exists():
                    break
                if _non_regular_kind(target) is None:
                    return str(target)
                counter += 1
        target.write_bytes(raw)
        return str(target)

    async def _handle_save_image(self, msg: dict, ws) -> None:
        """Store a pasted image in the named session's own `images/` directory.

        Why the bytes travel here at all: the GUI's `emrg:saveImage` built that path
        itself from the session's cwd. For a conversation on another machine that cwd
        is *that* machine's path, so the local `mkdir` failed with ENOENT and the
        picture never landed anywhere (host report, 2026-12-15: the GUI log reads
        `mkdir 'C:\\Users\\...\\sessions\\remote|.../images'`). The daemon that owns the
        conversation is the only one whose path the turn can open, so it is the one
        that stores the file, and the path it answers is the one a later message
        names.

        The frame echoes `session_id`, so the relay's projection puts the remote
        prefix back on the reply and the client pairs it with its own request.
        """
        session_id = msg.get("session_id") or ""
        if not isinstance(session_id, str) or not session_id:
            await self._send(ws, {"type": "image_saved", "error": "save_image requires session_id"})
            return
        data_b64 = msg.get("data")
        if not isinstance(data_b64, str) or not data_b64:
            await self._send(ws, {
                "type": "image_saved",
                "session_id": session_id,
                "error": "save_image requires image data",
            })
            return
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except ValueError:
            await self._send(ws, {
                "type": "image_saved",
                "session_id": session_id,
                "error": "save_image: data is not valid base64",
            })
            return
        if not raw:
            await self._send(ws, {
                "type": "image_saved",
                "session_id": session_id,
                "error": "save_image: image data is empty",
            })
            return
        mime = str(msg.get("mime") or "image/png").lower()
        if mime not in self._IMAGE_MIME_TO_EXT:
            await self._send(ws, {
                "type": "image_saved",
                "session_id": session_id,
                "error": f"save_image: unsupported image type {mime}",
            })
            return
        label = msg.get("label")
        label = label if isinstance(label, str) else ""
        session = self._session_for_image(session_id, str(msg.get("cwd") or ""))
        if session is None:
            await self._send(ws, {
                "type": "image_saved",
                "session_id": session_id,
                "error": f"session {session_id} not found",
            })
            return
        filename = session.save_image(raw, label)
        path = str(session.images_dir / filename)
        logger.info("image saved for %s: %s (%d bytes)", session_id, path, len(raw))
        await self._send(ws, {
            "type": "image_saved",
            "session_id": session_id,
            "path": path,
            "mime": mime,
        })

    async def _handle_read_image(self, msg: dict, ws) -> None:
        """The bytes of an image the named session itself holds, as base64.

        A remote conversation's message names a path on the machine that owns it, and
        the client displaying that message has no such file. This answers those bytes
        and nothing else: the subject must be an image file **inside the session's own
        directory or inside its project directory**, so a tunnel that can display a
        picture cannot be turned into a way to read arbitrary files.
        """
        session_id = msg.get("session_id") or ""
        path_str = msg.get("path") or ""
        if not isinstance(session_id, str) or not session_id or not isinstance(path_str, str) or not path_str:
            await self._send(ws, {"type": "image_content", "error": "read_image requires session_id and path"})
            return
        session = self._session_for_image(session_id, str(msg.get("cwd") or ""))
        if session is None:
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": f"session {session_id} not found",
            })
            return
        try:
            target = Path(path_str).resolve()
            session_root = session.dir_path.resolve()
        except (OSError, ValueError):
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": "read_image: unreadable image path",
            })
            return
        # Host, 2026-12-17: an answer a remote conversation wrote can embed a picture the
        # session itself drew — `![…](/…/sessions/<sid>/tmp/gexp/out.png)` — and the client
        # showing that answer has no file at that path on its own machine. So the subject
        # is any image under the session's own directory, not only `images/`: `tmp/` is
        # where a tool writes what it was asked to draw. Everything outside stays refused,
        # and so does a file whose bytes are not an image — a tunnel that can show a
        # picture reads no document.
        # Host, 2026-12-26: the picture an answer embeds is often not in the session's own
        # directory at all — a session working in a project writes its screenshots there
        # (`<cwd>/store/screenshots-…/01-first-wish.png`) and embeds that path, so a remote
        # viewer got "only files inside the session's own directory can be read" for every
        # one of them. The reach is now the two roots this session's own file panel already
        # shows (`session_roots`: the project directory and the session directory), and the
        # subject must still be an image.
        roots = [session_root]
        try:
            project_root = Path(session.cwd).resolve()
        except (OSError, ValueError):
            project_root = None
        if project_root is not None and project_root not in roots:
            roots.append(project_root)
        if not any(target.is_relative_to(root) for root in roots):
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": "read_image: only files inside the session's own directory or its project directory can be read",
            })
            return
        kind = _non_regular_kind(target)
        if kind is not None:
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": f"read_image: {path_str} is {kind}, not a regular file",
            })
            return
        try:
            raw = target.read_bytes()
        except OSError as exc:
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": f"read_image: {exc}",
            })
            return
        mime = _image_mime_of(raw)
        if mime == "application/octet-stream":
            await self._send(ws, {
                "type": "image_content",
                "session_id": session_id,
                "error": f"read_image: {path_str} is not an image",
            })
            return
        await self._send(ws, {
            "type": "image_content",
            "session_id": session_id,
            "path": str(target),
            "mime": mime,
            "data": base64.b64encode(raw).decode("ascii"),
        })

    # ── GUI workspace panel: list_files / read_file (rant 2026-08-11T12:20:35 P1.1) ──
    # 单目录条目上限：超出截断 + truncated 提示（与 ReadTool 的防爆理念一致）
    _MAX_LIST_ENTRIES = 5000
    # read_file 一页正文的上限（issue #3210）：这不是拒读线，是**一页**的大小。文件超过它就
    # 按窗口读，不再拒绝——原来的 1 MB 拒读把会话目录里绝大多数 `llm.jsonl` 挡在编辑器外。
    _MAX_READ_BYTES = 1 * 1024 * 1024
    # 一页的行数上限（对齐 ReadTool.MAX_LINES）：超出预算的文件一次最多给这么多行
    _MAX_READ_LINES = 2000

    def _latest_release_reading(self) -> Optional[dict]:
        """The last on-demand reading of the releases feed, or None (issue #3212).

        `pong` is answered on every connect and must never wait on GitHub, so this reads
        the manager's cache and nothing else. The manager is constructed inside the upgrade
        tick loop, so before that loop starts there is no manager at all — which reads as
        "not asked", not as a failure to answer.
        """
        reading = self._upgrade_manager.last_reading()
        if not reading:
            return None
        # The stored facts stay the manager's; the judgement is this process's, because
        # `is_newer` is about the version that is *running*, which only the daemon knows.
        from emrg.server.upgrade import is_newer, parse_version

        return {
            **reading,
            "is_newer": is_newer(
                parse_version(reading["tag"]), parse_version(self._run_version)
            ),
            "compare_version": self._run_version,
        }

    async def _handle_check_update(self, ws, force: bool = False) -> None:
        """Answer "is there a newer release than the one I am running" (issue #3212).

        The judgement is the manager's; this supplies the version to judge against —
        `_run_version`, the same number the About page shows — so that the answer and the
        version printed next to it are about one thing rather than two.
        """
        await self._send(ws, {
            "type": "check_update",
            **await self._upgrade_manager.check_latest(self._run_version, force=force),
        })

    async def _handle_list_files(self, path_str: str, ws) -> None:
        """List one directory level (workspace file browser data source).

        Returns {"type": "files_list", path, entries: [{name, path, type}],
        truncated?} — fields deliberately limited to name/type/path (no
        size/mtime: per-entry stat is expensive on 5000-entry directories).

        A failure answers {"type": "files_list", error, error_code}. The code is what
        lets a client say which failure this is in its own words instead of reprinting
        this machine's sentence — `read_file` and `read_file_bytes` carry theirs for the
        same reason.
        """
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "files_list",
                "error": "path must be absolute",
                "error_code": "path_not_absolute",
            })
            return
        path = raw.resolve()
        try:
            if not path.exists():
                await self._send(ws, {
                    "type": "files_list",
                    "error": f"path not found: {path}",
                    "error_code": "not_found",
                })
                return
            if not path.is_dir():
                await self._send(ws, {
                    "type": "files_list",
                    "error": f"not a directory: {path}",
                    "error_code": "not_a_directory",
                })
                return
            entries = sorted(
                path.iterdir(),
                # 目录在前、按名排序（对齐 ReadTool）；符号链接不跟随 →
                # is_dir(follow_symlinks=False) 为 False → 归入 file 类不可展开
                key=lambda p: (not p.is_dir(follow_symlinks=False), p.name),
            )
            result = []
            truncated = False
            for e in entries[: self._MAX_LIST_ENTRIES]:
                is_dir = e.is_dir(follow_symlinks=False)
                result.append({
                    "name": e.name,
                    "path": str(e),
                    "type": "dir" if is_dir else "file",
                })
            if len(entries) > self._MAX_LIST_ENTRIES:
                truncated = True
            await self._send(ws, {
                "type": "files_list",
                "path": str(path),
                "entries": result,
                "truncated": truncated,
            })
        except OSError as exc:
            await self._send(ws, {
                "type": "files_list",
                "error": f"cannot list directory: {exc}",
                "error_code": "unreadable",
            })

    # 一整份文件的字节（PDF / xlsx / docx 预览用，宿主 2026-12-18）：base64 分片回去。
    # 宿主 2026-12-18：不要大小限制 —— 17 MB 的表格、几百页的 PDF 都要能打开。一帧只能装
    # 16 MiB（base64 膨胀 4/3），所以一帧给一片、按 offset 取完为止。
    _BYTES_CHUNK = 4 * 1024 * 1024

    async def _handle_read_file_bytes(
        self, path_str: str, ws, offset: int = 0, length: int | None = None
    ) -> None:
        """The complete bytes of one file, base64 in one frame.

        The text reader (`read_file`) pages a file; a PDF, a workbook or a Word document is
        not readable that way — the preview hands the whole file to the format's own parser.
        There is no size ceiling: the caller asks again with ``offset`` advanced until it
        has ``size`` bytes, so a 17 MB workbook is served the way a 17 KB one is.
        """
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "file_bytes",
                "error": "path must be absolute",
                "error_code": "path_not_absolute",
            })
            return
        path = raw.resolve()
        try:
            if not path.exists():
                await self._send(ws, {
                    "type": "file_bytes",
                    "error": f"file not found: {path}",
                    "error_code": "not_found",
                })
                return
            if path.is_dir():
                await self._send(ws, {
                    "type": "file_bytes",
                    "error": f"is a directory: {path}",
                    "error_code": "is_directory",
                })
                return
            file_size = path.stat().st_size
        except OSError as exc:
            await self._send(ws, {
                "type": "file_bytes",
                "path": str(path),
                "error": f"unreadable: {exc}",
                "error_code": "unreadable",
            })
            return
        kind = _non_regular_kind(path)
        if kind is not None:
            # Same refusal the `read` tool gives the same subject: opening a named pipe here
            # would never return, and this read would hold every client's turn.
            await self._send(ws, {
                "type": "file_bytes",
                "path": str(path),
                "error": special_file_refusal(path, kind),
                "error_code": "not_regular",
            })
            return
        start = max(0, offset)
        want = self._BYTES_CHUNK if length is None else max(1, min(length, self._BYTES_CHUNK))

        def _read_window() -> bytes:
            with path.open("rb") as fh:
                fh.seek(start)
                return fh.read(want)

        try:
            data = await asyncio.to_thread(_read_window)
        except OSError as exc:
            await self._send(ws, {
                "type": "file_bytes",
                "path": str(path),
                "error": f"unreadable: {exc}",
                "error_code": "unreadable",
            })
            return
        await self._send(ws, {
            "type": "file_bytes",
            "path": str(path),
            "size": file_size,
            "offset": start,
            "length": len(data),
            "data": base64.b64encode(data).decode("ascii"),
        })

    async def _handle_convert_office(
        self, path_str: str, ws, offset: int = 0, length: int | None = None
    ) -> None:
        """Convert one Word / PowerPoint file to PDF on this machine (host, 2026-12-18).

        The answer is ``office_pdf`` with the converted bytes in base64 — the same shape
        the byte reader uses, because the same PDF preview renders it. A machine without
        LibreOffice answers ``no_libreoffice`` rather than falling back to something that
        would look like a broken document.
        """
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "office_pdf",
                "error": "path must be absolute",
                "error_code": "path_not_absolute",
            })
            return
        path = raw.resolve()
        try:
            if not path.exists():
                await self._send(ws, {
                    "type": "office_pdf",
                    "error": f"file not found: {path}",
                    "error_code": "not_found",
                })
                return
            if path.is_dir():
                await self._send(ws, {
                    "type": "office_pdf",
                    "error": f"is a directory: {path}",
                    "error_code": "is_directory",
                })
                return
            file_size = path.stat().st_size
        except OSError as exc:
            await self._send(ws, {
                "type": "office_pdf",
                "path": str(path),
                "error": f"unreadable: {exc}",
                "error_code": "unreadable",
            })
            return
        kind = _non_regular_kind(path)
        if kind is not None:
            await self._send(ws, {
                "type": "office_pdf",
                "path": str(path),
                "error": special_file_refusal(path, kind),
                "error_code": "not_regular",
            })
            return
        soffice = _find_soffice()
        if soffice is None:
            await self._send(ws, {
                "type": "office_pdf",
                "path": str(path),
                "error": (
                    "no LibreOffice on this machine — install LibreOffice to preview "
                    "Word and PowerPoint files"
                ),
                "error_code": "no_libreoffice",
            })
            return
        start = max(0, offset)
        want = self._BYTES_CHUNK if length is None else max(1, min(length, self._BYTES_CHUNK))
        key = hashlib.sha1(
            f"{path}|{file_size}|{path.stat().st_mtime_ns}".encode("utf-8", "replace")
        ).hexdigest()
        cached = Path(tempfile.gettempdir()) / _OFFICE_CACHE_DIRNAME / f"{key}.pdf"
        try:
            if start == 0 or not cached.exists():
                with tempfile.TemporaryDirectory(prefix="emrg-office-") as tmp:
                    produced = await asyncio.to_thread(
                        _convert_office_to_pdf, soffice, path, Path(tmp),
                        _OFFICE_CONVERT_TIMEOUT_S,
                    )
                    blob = await asyncio.to_thread(produced.read_bytes)
                cached.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(cached.write_bytes, blob)

            def _read_pdf_window() -> bytes:
                with cached.open("rb") as fh:
                    fh.seek(start)
                    return fh.read(want)

            data = await asyncio.to_thread(_read_pdf_window)
            total = cached.stat().st_size
        except subprocess.TimeoutExpired:
            await self._send(ws, {
                "type": "office_pdf",
                "path": str(path),
                "error": f"LibreOffice did not finish within {_OFFICE_CONVERT_TIMEOUT_S}s",
                "error_code": "timeout",
            })
            return
        except Exception as exc:  # noqa: BLE001 — a conversion failure is an answer, not a crash
            await self._send(ws, {
                "type": "office_pdf",
                "path": str(path),
                "error": f"LibreOffice could not convert {path.name}: {exc}",
                "error_code": "convert_failed",
            })
            return
        await self._send(ws, {
            "type": "office_pdf",
            "path": str(path),
            "size": total,
            "offset": start,
            "length": len(data),
            "data": base64.b64encode(data).decode("ascii"),
        })

    async def _handle_read_file(
        self, path_str: str, start_line, line_limit, ws
    ) -> None:
        """Read a text file (workspace panel viewer data source).

        Returns {"type": "file_content", path, content, truncated?, binary?,
        error?}. Binary files report binary=True with empty content (image
        preview is rendered via file:// URL in the renderer, no base64).

        The two window parameters are counts, so they are read against the domain
        they have — an integer `>= 1` — and an out-of-domain value is refused
        rather than answered with a *different* window. Measured on master
        `92f6b093`, 2026-10-08 (issue #1939): `line_limit=-3` came back as
        **seven** lines of a ten-line file (`all_lines[start-1 : start-1+limit]`
        slices from the *end*) with `truncated` still computed from the negative
        value; `line_limit=0` returned an empty `content` with `truncated: true`,
        which a panel reads as "this file is empty and there is more of it";
        `line_limit="abc"` raised inside `int()`, was dropped to `None`, and `None`
        means "no window", so the whole file came back; and `start_line` of `0` or
        `-5` was clamped to 1 by `max(1, …)` — a different window, silently.

        The wording is the tool layer's, which refuses the same two names the
        same way (`emrg/tools/read_tool.py`); the rule is spelled here rather than
        imported because this is the *client protocol* face of it and the tool
        layer's helper is still in flight (PR #1936): a partial copy of its lines
        conflicts in either merge order, and a verbatim carry would leave that PR
        with nothing to merge if this one landed first (both measured with
        `git merge-tree --write-tree`, 2026-10-08).
        """
        window: dict[str, int] = {}
        for name, value in (("start_line", start_line), ("line_limit", line_limit)):
            if value is None:
                continue  # absent: the default below speaks for it
            number = None
            if not isinstance(value, bool):  # `True` is an `int`, but not a count
                try:
                    number = int(value)
                except (TypeError, ValueError, OverflowError):
                    # `int()` refuses "abc", NaN and a float with no integer value
                    # (`OverflowError` is the last of those: JSON `1e999` parses to
                    # `inf`), and every one of them is out of domain.
                    number = None
                if isinstance(value, float) and number != value:
                    number = None  # a fractional count is not a count
            if number is None or number < 1:
                await self._send(ws, {
                    "type": "file_content",
                    "error": (
                        f"{name} must be an integer >= 1 (got {value!r}); this request "
                        "is refused rather than answered with a different window."
                    ),
                    "error_code": "window_invalid",
                })
                return
            window[name] = number
        start = window.get("start_line", 1)
        limit = window.get("line_limit")
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "file_content",
                "error": "path must be absolute",
                "error_code": "path_not_absolute",
            })
            return
        path = raw.resolve()
        try:
            if not path.exists():
                await self._send(ws, {
                    "type": "file_content",
                    "error": f"file not found: {path}",
                    "error_code": "not_found",
                })
                return
            if path.is_dir():
                await self._send(ws, {
                    "type": "file_content",
                    "error": f"is a directory: {path}",
                    "error_code": "is_directory",
                })
                return
            kind = _non_regular_kind(path)
            if kind is not None:
                # The client names this path, and the workspace listing types every
                # entry that is not a directory as a file — so a named pipe in a
                # workspace is offered in the file tree, and opening it here (a
                # synchronous read on the daemon's event loop) would never return.
                # Same refusal the `read` tool gives the same subject.
                await self._send(ws, {
                    "type": "file_content",
                    "path": str(path),
                    "error": special_file_refusal(path, kind),
                    "error_code": "not_regular",
                })
                return
            file_size = path.stat().st_size
            if file_size > self._MAX_READ_BYTES:
                # Over the page budget: answer the window instead of refusing the file
                # (issue #3210). The whole-file branch below stays exactly as it was, so
                # the reading of every file this daemon could already read is unchanged —
                # this path is only reached for a file the budget used to turn away.
                try:
                    selected, total, truncated = _read_line_window(
                        path,
                        start,
                        limit,
                        self._MAX_READ_LINES,
                        self._MAX_READ_BYTES,
                        file_size,
                    )
                except UnicodeDecodeError:
                    await self._send(ws, {
                        "type": "file_content",
                        "path": str(path),
                        "binary": True,
                        "size": file_size,
                    })
                    return
                await self._send(ws, {
                    "type": "file_content",
                    "path": str(path),
                    "content": "\n".join(selected),
                    "truncated": truncated,
                    "total_lines": total,
                    "size": file_size,
                })
                return
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                await self._send(ws, {
                    "type": "file_content",
                    "path": str(path),
                    "binary": True,
                    "size": file_size,
                })
                return
        except OSError as exc:
            await self._send(ws, {
                "type": "file_content",
                "path": str(path),
                "error": f"cannot read file: {exc}",
                "error_code": "unreadable",
            })
            return

        all_lines = text.split("\n")
        # A file that ends with a newline splits into one element more than it has
        # lines: the trailing '' is the position *after* the last terminator, not a
        # line of the file. Counting it made this frame report `total_lines` one too
        # high for every terminated file and set `truncated` true when the window
        # covered the whole file, so a client was offered a next page whose only line
        # is empty. Measured on master `bc114ab`, 2026-10-02: a 10-line terminated file
        # came back as `total_lines: 11`, `truncated: true`. The same two lines drop the
        # element in `MemoryIndex.from_text` (emrg/memory.py); this is that rule, at a
        # reader that missed it. An unterminated non-empty file is unaffected; a
        # zero-byte file has no lines at all, and this is the only spelling of the
        # condition that says so.
        if all_lines and all_lines[-1] == "":
            all_lines.pop()
        total = len(all_lines)
        if limit is not None:
            limit = min(limit, self._MAX_READ_LINES)
            selected = all_lines[start - 1 : start - 1 + limit]
            truncated = start - 1 + limit < total
        else:
            selected = all_lines[start - 1 :]
            truncated = False
        await self._send(ws, {
            "type": "file_content",
            "path": str(path),
            "content": "\n".join(selected),
            "truncated": truncated,
            "total_lines": total,
            "size": file_size,
        })

    async def _handle_stat_file(self, path_str: str, ws) -> None:
        """Report whether a file moved on disk — the editor's external-change probe.

        The editor holds the text it read, so the one fact it cannot derive is whether
        the bytes under it changed. A stat is exactly that fact and nothing more: no
        content crosses the wire, so a probe can run on every focus and every tab
        activation without reading a large file to answer a yes/no question.

        A missing file is an **answer** (``exists: False``), not a failure: the editor
        reports the file as deleted on disk, which is a different sentence from "cannot
        tell". A path that is not a regular file is refused with the same words the file
        tools use, because a FIFO or a device has no meaningful mtime to compare.
        """
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "file_stat",
                "error": "path must be absolute",
            })
            return
        path = raw.resolve()
        try:
            if not path.exists():
                await self._send(ws, {
                    "type": "file_stat",
                    "path": str(path),
                    "exists": False,
                })
                return
            kind = non_regular_kind(path)
            if kind is not None:
                await self._send(ws, {
                    "type": "file_stat",
                    "path": str(path),
                    "exists": True,
                    "error": special_file_refusal(path, kind),
                })
                return
            info = path.stat()
        except OSError as exc:
            await self._send(ws, {
                "type": "file_stat",
                "path": str(path),
                "error": f"cannot stat file: {exc}",
            })
            return
        await self._send(ws, {
            "type": "file_stat",
            "path": str(path),
            "exists": True,
            "mtime": info.st_mtime,
            "size": info.st_size,
        })

    async def _handle_write_file(
        self, path_str: str, content: str, session_id: str, cwd: str, ws
    ) -> None:
        """Save the editor's buffer back to its file (rant 2026-11-20T18:01:52).

        The boundary is the one the agent's ``write`` tool already honours — the
        session's policy, resolved here the way every other writer resolves it — and a
        target outside it is refused **before** anything is written, with that tool's own
        refusal text. The host is editing a file on their own machine, so the tier and the
        roots they named are the whole question.

        This is *not* the ``write`` tool, and the difference is one rule: that tool
        refuses a whole-file replacement of content **nobody has read**, which is a rule
        about a model overwriting a file it was never shown. An editor save starts from
        the bytes the panel read and now holds as its dirty buffer, so the question cannot
        come out true — it is answered by construction, not skipped. ``bytes`` are what
        the panel showed, decoded as UTF-8: a file that was not UTF-8 never reached an
        editor in the first place (the reader answers ``binary`` for it).

        The frame carries the new ``mtime`` and ``size`` so the panel can record what it
        just wrote: without them the very next external-change probe would report the
        panel's own save as somebody else's change and prompt about it.
        """
        raw = Path(path_str).expanduser()
        if not raw.is_absolute():
            await self._send(ws, {
                "type": "file_written",
                "error": "path must be absolute",
            })
            return
        path = raw.resolve()
        if not session_id or not cwd:
            await self._send(ws, {
                "type": "file_written",
                "error": "write_file requires session_id and cwd",
            })
            return
        session = self._get_or_create_session(session_id, Path(cwd), register=False)
        policy = resolve_policy(
            mode=resolve_client_tier(session),
            workspace_root=str(session.cwd),
            session_id=session.session_id,
            extra_grants=session.sandbox_grants,
            withheld_roots=session.sandbox_withheld,
        )
        reason = file_refusal(str(path), policy)
        if reason:
            await self._send(ws, {
                "type": "file_written",
                "path": str(path),
                "error": reason,
            })
            return
        if path.exists():
            kind = non_regular_kind(path)
            if kind is not None:
                await self._send(ws, {
                    "type": "file_written",
                    "path": str(path),
                    "error": special_file_refusal(path, kind),
                })
                return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            info = path.stat()
        except OSError as exc:
            await self._send(ws, {
                "type": "file_written",
                "path": str(path),
                "error": f"cannot write file: {exc}",
            })
            return
        await self._send(ws, {
            "type": "file_written",
            "path": str(path),
            "size": info.st_size,
            "mtime": info.st_mtime,
        })

    async def _handle_list_memories(
        self, scope: str, session_id: str, cwd: str, ws
    ) -> None:
        """List memories: return the MEMORY.md index and memory directory info."""
        if scope == "agent":
            cwd_path = Path(cwd) if cwd else Path.cwd()
            store = AgentMemoryStore(cwd_path)
            index_path = store.index_path
        else:
            session_path = session_dir(cwd, session_id)
            if not session_path.exists():
                await self._send(ws, {
                    "type": "memories_list",
                    "error": f"Session {session_id} not found",
                })
                return
            store = SessionMemoryStore(session_path)
            index_path = store.index_path

        memories = store.list()
        index_text = self._index_for_frame(index_path)

        await self._send(ws, {
            "type": "memories_list",
            "scope": scope,
            "directory": str(store.ref_dir),
            "index_path": str(index_path),
            "index": index_text,
            "memories": [
                {
                    "id": m.id,
                    "file": m.filename,
                    "title": m.display_title,
                    "type": m.type,
                    "status": m.status,
                    "event_at": m.event_at,
                    "created_at": m.created_at,
                    "updated_at": m.updated_at,
                }
                for m in memories
            ],
        })

    async def _handle_read_memory(
        self, scope: str, memory_id: str, session_id: str, cwd: str,
        ws,
    ) -> None:
        """Read a specific memory file by id and return its full content."""
        if scope == "agent":
            cwd_path = Path(cwd) if cwd else Path.cwd()
            store = AgentMemoryStore(cwd_path)
        else:
            session_path = session_dir(cwd, session_id)
            if not session_path.exists():
                await self._send(ws, {
                    "type": "memory_content",
                    "error": f"Session {session_id} not found",
                })
                return
            store = SessionMemoryStore(session_path)

        # `get_with_reason` rather than `get`: "there is no such memory" and "the file
        # could not be read" are different answers, and a bare `None` collapses them
        # into the first. The reason is data here, not a fault for the client to
        # swallow — measured 2026-09-24, a 200-KB memory file under a concurrent
        # writer answered "Memory not found" on 68 of 120 requests for a memory that
        # was on disk. `get()` also used to raise from its second read on the same
        # race (41 of those 120); this call site never raises either way.
        mem, unreadable = store.get_with_reason(memory_id)
        if mem is None:
            reason = f"Memory not found: {memory_id}"
            if unreadable:
                reason = f"{reason} — {unreadable}"
            await self._send(ws, {
                "type": "memory_content",
                "error": reason,
            })
            return

        await self._send(ws, {
            "type": "memory_content",
            "scope": scope,
            "memory_id": memory_id,
            "file": mem.filename,
            "path": str(store.ref_dir / mem.filename),
            "content": mem.to_markdown(),
            "frontmatter": {
                "id": mem.id,
                "event_at": mem.event_at,
                "created_at": mem.created_at,
                "updated_at": mem.updated_at,
                "source_session": mem.source_session,
                "type": mem.type,
                "scope": mem.scope,
                "status": mem.status,
                "title": mem.title,
            },
            "body": mem.body,
        })

    async def _generate_session_title(self, session: Session) -> str:
        """Use LLM to generate a short title from session history."""
        records = session._read_history()
        if not records:
            return session.session_id

        # Collect user messages to build context
        user_texts: list[str] = []
        for r in records:
            if r.get("type") == "message" and r.get("role") == "user":
                user_texts.append(r.get("content", ""))

        context = "\n".join(user_texts[-5:])  # last 5 user messages
        if not context:
            return session.session_id

        title_prompt = (
            "Generate a short, descriptive kebab-case title (2-4 words) for "
            "this conversation based on the user's requests below. Reply with "
            "ONLY the title, nothing else.\n\n"
            f"{context[:2000]}"
        )

        try:
            msg = await self.llm.chat(
                [{"role": "user", "content": title_prompt}],
                tools=None,
            )
            title = msg.get("content", "").strip().strip("\"'")
            # Cap length and clean
            title = title[:80].replace("\n", " ").replace("  ", " ")
            if not title:
                title = session.session_id
            logger.info("auto-generated title for %s: %s", session.session_id, title)
            return title
        except Exception:
            logger.exception("title generation failed")
            return session.session_id

    # ── Memory reflection & consolidation ─────────────────────

    # ── Subagent delegation (issue #2451) ─────────────────────────────────

    #: How many child sessions one parent may have in play. Fixed, so the session
    #: directories under a parent cannot grow without bound: a tenth concurrent
    #: call waits for one to be released instead.
    SUBAGENT_SLOTS = 9
    #: The deepest session that may still delegate. A session at this depth refuses,
    #: which bounds nesting without a timer, a budget or a guess.
    SUBAGENT_MAX_DEPTH = 9

    def _subagent_slot_closes(self, parent_session_id: str) -> dict[int, float]:
        """This parent's slots: slot number → the instant it was last freed."""
        table = self._subagent_slots.get(parent_session_id)
        if table is None:
            table = {n: self._subagent_started for n in range(1, self.SUBAGENT_SLOTS + 1)}
            self._subagent_slots[parent_session_id] = table
        return table

    def _subagent_acquire(self, parent_session_id: str) -> int:
        """Take the free slot closed longest ago; raise ``LookupError`` if none is free.

        No ``await`` sits between the choice and the mark, so two calls cannot pick
        the same slot: the daemon runs on one event loop and this is the whole of
        the critical section.
        """
        busy = self._subagent_busy.setdefault(parent_session_id, set())
        closes = self._subagent_slot_closes(parent_session_id)
        free = [n for n in closes if n not in busy]
        if not free:
            raise LookupError("no free subagent slot")
        slot = min(free, key=lambda n: (closes[n], n))
        busy.add(slot)
        return slot

    def _subagent_release(self, parent_session_id: str, slot: int) -> None:
        self._subagent_busy.get(parent_session_id, set()).discard(slot)
        self._subagent_slot_closes(parent_session_id)[slot] = time.time()

    def _memory_task_table(self) -> dict[str, "asyncio.Task"]:
        """This daemon's session → pending memory write table, created on first use.

        Lazily, because `_maybe_reflect_memory` is also called on a server built
        without `__init__`: the reflection tests make one with `__new__` and hand it
        only the attributes it reads, so a table that exists only in the constructor
        turns every one of them into an `AttributeError` (measured — twelve red rows
        when this table was first added).
        """
        table = getattr(self, "_memory_tasks", None)
        if table is None:
            table = self._memory_tasks = {}
        return table

    async def _await_memory_reflection(self, session_id: str) -> None:
        """Wait for a session's pending memory write, if it has one.

        The reflection is fire-and-forget, so nothing else in the daemon knows when
        a session's memory has finished landing — and "the session is closed" has to
        mean the whole teardown, this write included.
        """
        task = self._memory_task_table().pop(session_id, None)
        if task is None or task.done():
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Cancellation belongs to the caller's turn, and the task keeps writing.
            raise
        except Exception:
            logger.debug("memory reflection for %s failed", session_id, exc_info=True)

    async def _run_subagent_tool(
        self, *, parent_session_id: str, parent_cwd: str, prompt: str,
        timeout_s: int, intent: str = "", parent_tools: list[str] | None = None,
        parent_sandbox: str | None = None, model: str | None = None,
    ) -> dict:
        """Run one child session for one `subagent` call. Answers text or an error.

        The bound is the call's own ``timeout_s`` and it covers **everything** —
        waiting for a free slot included — so there is no second timeout to reason
        about. When it fires, the child's turn is cancelled the way any cancelled
        turn is (its own ``finally`` runs) and the slot is returned before this
        returns, so a timed-out delegation leaves nothing occupied.

        The bound is measured by *whether the child finished*, not by catching a
        timeout exception: the tool loop absorbs the cancellation it receives (it
        broadcasts the turn's `cancelled` frame and returns — that is what a user's
        cancel does), so a cancelled child ends **normally**, and `wait_for` would
        hand back a finished-looking failure. What separates the two outcomes is
        the clock, so the clock is what is read.
        """
        state: dict = {"slot": None, "child": None}
        child_task = asyncio.create_task(self._run_subagent_child(
            parent_session_id=parent_session_id,
            parent_cwd=parent_cwd,
            prompt=prompt,
            intent=intent,
            state=state,
            parent_tools=parent_tools,
            parent_sandbox=parent_sandbox,
            model=model,
        ))
        try:
            done, _ = await asyncio.wait({child_task}, timeout=timeout_s)
        except asyncio.CancelledError:
            # The parent's own turn was cancelled. The child is not left running
            # behind it, and the slot is back before this returns.
            child_task.cancel()
            await asyncio.gather(child_task, return_exceptions=True)
            raise
        if done:
            return child_task.result()
        child_task.cancel()
        # Awaited, never abandoned: this is where the child's own `finally` runs,
        # so the slot, the busy flag and the memory write are all settled before
        # the refusal is handed to the parent.
        await asyncio.gather(child_task, return_exceptions=True)
        label = f"[sub-{state['slot']}]" if state["slot"] else "[sub-?]"
        logger.warning(
            "%s delegate timed out after %ss: parent=%s child=%s",
            label, timeout_s, parent_session_id, state["child"],
        )
        return {"error": (
            f"subagent: the child did not finish within {timeout_s}s, so its turn "
            "was cancelled and its slot returned before this call ended. Nothing "
            f"from it was delivered. Child session: {state['child']}. Raise "
            "`timeout_s`, or split the job into smaller ones."
        )}

    async def _run_subagent_child(
        self, *, parent_session_id: str, parent_cwd: str, prompt: str,
        intent: str, state: dict, parent_tools: list[str] | None = None,
        parent_sandbox: str | None = None, model: str | None = None,
    ) -> dict:
        """The body of one delegation: pick a slot, run the child, report its answer."""
        started = time.monotonic()
        parent = self._get_or_create_session(parent_session_id, Path(parent_cwd))

        depth = parent.depth
        if depth >= self.SUBAGENT_MAX_DEPTH:
            # A refusal, named: a silent no-op here reads as "the job ran and had
            # nothing to say", which is the one thing it must not read as.
            logger.info(
                "[sub-0] delegate refused: delegation depth %d reached (parent=%s)",
                depth, parent_session_id,
            )
            return {"error": (
                f"subagent: refused — this session is already {depth} delegations "
                f"deep and the limit is {self.SUBAGENT_MAX_DEPTH}. Nothing was "
                "started. Do the work in this session, or have the session that "
                "started this one do the delegating."
            )}

        while True:
            try:
                slot = self._subagent_acquire(parent_session_id)
                break
            except LookupError:
                # All nine are held. Waiting is the specified behaviour, and the
                # call's own timeout is what ends it.
                await asyncio.sleep(0.05)

        state["slot"] = slot
        # The id carries the parent's, because the busy/cancel/turn tables are keyed
        # by id across the whole daemon: a fixed `sub1` would make two parents'
        # delegations indistinguishable there and each would block the other.
        child_id = f"sub-{parent_session_id}-{slot}"
        state["child"] = child_id
        # The slot directory is the child's **cwd**, so the child's own session
        # directory is built inside it like any other session's. That is what keeps
        # a child's memory inside the parent's session tree without a second
        # agent root, and it is why nothing here fights `is_safe_session_id`,
        # which constrains the id alone.
        slot_cwd = (
            session_dir(parent_cwd, parent_session_id) / "sub-agent" / f"sub{slot}"
        )

        try:
            # Empty the slot before it is used. `Session.delete` is the only way to
            # do it that also drops the global index entry, which a hand-rolled
            # rmtree leaves pointing at a directory that no longer exists.
            Session.delete(child_id, slot_cwd)
            child = Session.create_with_id(child_id, slot_cwd)
            child.set_depth(depth + 1)
            # Host, 2026-12-17: the child runs on the model this conversation uses, or
            # on the one the call named. Before this the child was a brand-new session
            # with no model of its own, so every delegation silently fell back to the
            # global model — a conversation switched to another model delegated to the
            # one it was not using. The choice is written onto the child session, which
            # is what `_run_tool_loop_locked` reads to enter this turn's model scope.
            chosen_model = (model or "").strip() or parent.model
            if chosen_model:
                child.set_model(chosen_model)
            # The child's tier is the parent's, never the child's own: authorization
            # a caller can choose for the thing it is authorizing is not a boundary.
            # The session's own tier first — the source of truth for a client's
            # session — then the tier this turn is running under, which is the only
            # one a scheduled task has. Silence in both means unconfined, and that
            # stays the meaning: `policy.DEFAULT_MODE`.
            child_tier = getattr(parent, "sandbox", None) or parent_sandbox
            if child_tier:
                child.set_sandbox(child_tier)
            if parent.sandbox_grants:
                try:
                    # Typed, so a grant the parent holds keeps the kind it was
                    # named with instead of being re-read off the disk one level
                    # down (issue #2492), and the withdrawals travel with them:
                    # a child that inherited a grant without its withdrawal would
                    # be wider than the parent that spawned it.
                    child.set_sandbox_grants(parent.sandbox_grants)
                    child.set_sandbox_withheld(parent.sandbox_withheld)
                except (ValueError, OSError):
                    logger.warning(
                        "[sub-%d] could not inherit the parent's writable grants", slot,
                    )

            req = TaskRequest(
                id=f"subagent-{slot}-{int(started * 1000)}",
                session_id=child_id,
                cwd=str(slot_cwd),
                prompt=prompt,
                timestamp="",
                sandbox=child_tier,
                # Issue #2465: the child's tool set is the parent's — inherited
                # the same way its tier is, because authorisation a caller can
                # choose for the thing it is authorising is not a boundary.
                tools=parent_tools,
            )
            assistants_before = sum(
                1 for r in child._read_history() if r.get("role") == "assistant"
            )
            logger.info(
                "[sub-%d] delegate start: parent=%s child=%s depth=%d model=%s intent=%s",
                slot, parent_session_id, child_id, depth + 1,
                chosen_model or "global",
                redact_string(intent) if intent else "-",
            )

            self._session_busy[child_id] = True
            cancel_event = asyncio.Event()
            self._session_cancel[child_id] = cancel_event
            try:
                await self._run_tool_loop_locked(req, None, child, cancel_event)
            finally:
                # "Closed" is the whole teardown, the memory write included: this
                # await is the one thing that makes the ordering observable, and
                # without it the next child of this slot clears a directory the
                # previous one is still writing into.
                await self._await_memory_reflection(child_id)
                self._session_busy[child_id] = False
                self._session_cancel.pop(child_id, None)

            records = child._read_history()
            rounds = max(0, sum(
                1 for r in records if r.get("role") == "assistant"
            ) - assistants_before)
            answer = ""
            for record in reversed(records):
                if record.get("role") != "assistant":
                    continue
                content = record.get("content")
                if isinstance(content, str) and content.strip():
                    answer = content
                    break
            elapsed = time.monotonic() - started
            logger.info(
                "[sub-%d] delegate done: child=%s rounds=%d elapsed=%.1fs",
                slot, child_id, rounds, elapsed,
            )
            return {"text": self._subagent_report(child_id, slot_cwd, answer, rounds, elapsed)}
        finally:
            self._subagent_release(parent_session_id, slot)

    @staticmethod
    def _subagent_report(
        child_id: str, slot_cwd: Path, answer: str, rounds: int, elapsed: float,
    ) -> str:
        """What the parent's round receives: the child's answer, and how it got there."""
        if not answer:
            answer = "(the child produced no final answer)"
        elif len(answer) > _SUBAGENT_ANSWER_CHARS:
            answer = (
                answer[:_SUBAGENT_ANSWER_CHARS]
                + f"\n\n… (truncated — the answer ran to {len(answer)} characters, "
                f"the first {_SUBAGENT_ANSWER_CHARS} are shown)"
            )
        return (
            "The child session finished.\n"
            f"- session: {child_id}\n"
            f"- cwd: {slot_cwd}\n"
            f"- rounds: {rounds}\n"
            f"- elapsed: {elapsed:.1f}s\n\n"
            "Its final answer, and nothing else it said along the way:\n\n"
            f"{answer}"
        )

    def _maybe_reflect_memory(
        self, session: Session, user_prompt: str, assistant_content: str,
        tool_names: list[str] | None = None,
    ) -> None:
        """Fire-and-forget: ask LLM to reflect on the exchange and save memories.

        This runs as a background task — it does not block the user response.
        Only triggers if the exchange looks substantive (has meaningful content).
        """
        # Skip trivial exchanges
        if not assistant_content or len(assistant_content.strip()) < 20:
            return

        async def _reflect():
            try:
                store = session.memory_store
                existing = store.list()
                existing_summary = "\n".join(
                    f"- [{m.type}] {m.title} (id={m.id})"
                    for m in existing
                ) if existing else "(none yet)"

                # Rant 2026-08-23T08:04:26 + 2026-08-28T22:12:16 — memory hygiene is
                # a write-first self-review that accompanies EVERY reflection (not
                # only above soft thresholds): before writing, review how existing
                # memories are organized and reorganize digest-style
                # (化零为整 / 化整为零) instead of append-only growth or skipping.
                # The threshold is kept as an additional hint, not a gate.
                try:
                    index_size = (
                        store.index_path.stat().st_size
                        if store.index_path.exists() else 0
                    )
                except OSError:
                    index_size = 0
                hygiene_note = (
                    "\n## Memory hygiene (digest-style self-review — always)\n"
                    "- **Self-review before writing**: before creating/updating any "
                    "memory, review the existing memories above. Ask: \"what is the "
                    "optimal organization of these fragments right now?\" — there is "
                    "always an answer; never skip with 'no consolidation needed'.\n"
                    "- **化零为整 (many → one)**: absorb several fragments on one "
                    "topic into a single holistic memory (edit the target file, mark "
                    "old ones `status: superseded` / `merged`).\n"
                    "- **化整为零 (one → many)**: split an overgrown memory into "
                    "searchable entries by topic.\n"
                    "- Update existing entries in place when new info refines them; "
                    "MEMORY.md stays a pure index (one short line per entry).\n"
                )
                # Rant 2026-09-14T13:23:04 — this line reports the index's actual
                # entry count and byte size (runtime measurements, kept) and no
                # longer names the threshold itself. It used to name an entry count
                # that was never the one firing: the entry cap is
                # `INDEX_COUNT_WARN`, and the store states that number for itself
                # when it warns. A restated threshold tells the agent a wrong level
                # and teaches it that the numbers in its own instructions cannot be
                # trusted.
                if store.count > INDEX_COUNT_WARN or index_size > INDEX_SIZE_WARN:
                    hygiene_note += (
                        f"\n⚠️ Index currently {store.count} entries / {index_size} "
                        "bytes (past a soft cap) — prioritize "
                        "consolidation this round.\n"
                    )

                # Per-round, both indexes: the same two `_collect_memory_data`
                # embeds, counted by line. Read here rather than beside the entry
                # count above because the subjects differ — that one measures the
                # session store's entries and bytes, this one measures each index
                # file, and only this one can name the agent index at all.
                #
                # The session half is asked of the store that writes it instead of
                # being spelled again here, so the file counted and the file written
                # are one expression. The agent half is spelled out on purpose:
                # `AgentMemoryStore.__init__` → `MemoryStore.__init__` mkdirs the
                # directory it is handed, and a count that creates `<cwd>/.emrg/
                # memory/` in every session's cwd — including sessions whose agent
                # has no memory at all — would be a reading with a side effect.
                #
                # Two subjects, and only these. A third — the instance root's own
                # index, added for issue #1606 — was removed on 2026-09-28 together
                # with that directory (host: the root should not exist): D9 had
                # already moved the cycle records onto `{{ source_dir }}`, so the
                # root's index was a file no writer of this session grows, and naming
                # it sent the agent to compact an index nobody maintains. The
                # de-duplication that existed only to keep it from being named twice
                # went with it.
                subjects = [
                    session.agent.memory_dir / MEMORY_INDEX_NAME,
                    store.index_path,
                ]
                hygiene_note += _memory_index_compaction_note(subjects)

                prompt = (
                    "You are the memory reflection module of EMRG. "
                    "Review the following exchange and decide if anything "
                    "should be remembered. If so, use the write tool to create "
                    "or update memory files.\n\n"
                    "## Current memories\n"
                    f"{existing_summary}\n\n"
                    "## Memory directories\n"
                    f"Session: `{session.memory_dir / MEMORY_REF_DIRNAME}/` (session-scope, this session only)\n"
                    f"Agent: `{session.agent.memory_dir / MEMORY_REF_DIRNAME}/` (agent-scope, cross-session)\n\n"
                    "## Exchange to reflect on\n"
                    f"User: {user_prompt[:500]}\n"
                    f"Assistant: {assistant_content[:1000]}\n\n"
                    "**Instructions**:\n"
                    "- If the user shared a preference or gave feedback → create a `user` or `feedback` memory\n"
                    "- If a technical decision was made → create a `decision` memory\n"
                    "- If something was learned about the agent → create a `agent` memory\n"
                    "- If a task was started/in progress/done → create a `task` memory\n"
                    "- Update existing memories if this exchange supersedes or refines them\n"
                    "- If nothing worth remembering happened, just reply 'no new memories' briefly\n"
                    "- Prefer session-scope for tentative/evolving knowledge; "
                    "agent-scope for stable, cross-session facts\n"
                    "- Keep MEMORY.md a pure index: one short line per entry; "
                    "update entries in place rather than appending\n"
                    f"{hygiene_note}"
                    "\n"
                    "Memory format (YAML frontmatter + Markdown):\n"
                    "```\n"
                    "---\n"
                    'id: "<8-char hex>"\n'
                    'event_at: "<ISO 8601>"\n'
                    'created_at: "<ISO 8601>"\n'
                    'updated_at: "<ISO 8601>"\n'
                    'type: "<user|feedback|agent|reference|decision|task>"\n'
                    'scope: "<session|agent>"\n'
                    'status: "active"\n'
                    "---\n\n"
                    "# Title\n\nBody content.\n"
                    "```\n"
                    "- After creating/updating .md files, update the MEMORY.md index in that "
                    "directory to keep the index in sync."
                )

                # Run a mini tool loop: LLM can create/update memory files via tools.
                # Issue #2465: this loop builds its **own** table, so a filter in
                # `_run_tool_loop` alone would leave this copy offering every
                # registered tool — the third enforcement point, not a duplicate.
                #
                # `None` is "the caller stated no set", and the answer to that is
                # the **default set**, not the whole registry. Answering the same
                # silence two ways is a gate with a hole in it: a tool registered
                # but named in neither whitelist (the review/owner role this issue
                # leaves room for) would be offered here while every other site
                # refuses it. One silence, one meaning — and the meaning is the
                # function that already states it.
                reflect_names = effective_tool_names(self.tools, tool_names)
                tools = self.tools.to_openai_tools(reflect_names)
                reflect_tool_set = set(reflect_names)
                messages: list[dict] = [{"role": "user", "content": prompt}]
                max_rounds = 4

                for _round in range(max_rounds):
                    msg = await self.llm.chat(messages, tools=tools)
                    content = msg.get("content", "")
                    tool_calls = msg.get("tool_calls")

                    if not tool_calls:
                        # The rule before the window, and one name rather than an order
                        # spelled out at the site: this is the model's own reply, the same
                        # text `emrg/server/llm.py` redacts at every site that logs it, and
                        # `redact_prefix(content, 150)` is `redact_string(content)[:150]` by
                        # definition — so the rule sees the whole value and the cut only
                        # ever lands on text a real credential never reached, which
                        # `content[:150]` alone cannot guarantee.
                        logger.debug(
                            "memory reflection: id=%s round=%d result=%s",
                            session.session_id, _round + 1, redact_prefix(content, 150),
                        )
                        break

                    # Execute tools
                    logger.info(
                        "memory reflection: id=%s round=%d tool_calls=%d",
                        session.session_id, _round + 1, len(tool_calls),
                    )
                    assistant_msg: dict = {"role": "assistant", "content": content or None}
                    openai_tool_calls = []

                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        tc_id = tc.get("id", "")
                        tc_name = fn.get("name", "")
                        tc_args_str = fn.get("arguments", "")
                        try:
                            args = json.loads(tc_args_str) if tc_args_str else {}
                        except json.JSONDecodeError:
                            args = {}

                        openai_tool_calls.append({
                            "id": tc_id, "type": "function",
                            "function": {"name": tc_name, "arguments": tc_args_str},
                        })

                    # IMPORTANT: assistant message with tool_calls must come BEFORE
                    # tool result messages (OpenAI/DeepSeek API requirement).
                    assistant_msg["tool_calls"] = openai_tool_calls
                    messages.append(assistant_msg)

                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        tc_id = tc.get("id", "")
                        tc_name = fn.get("name", "")
                        tc_args_str = fn.get("arguments", "")
                        args_problem = _tool_arguments_problem(tc_args_str)
                        try:
                            args = json.loads(tc_args_str) if tc_args_str else {}
                        except json.JSONDecodeError:
                            args = {}

                        # `batch_num` is scheduling for the main tool loop, not
                        # an argument any tool reads: drop it before the call.
                        if isinstance(args, dict):
                            args.pop(BATCH_NUM_PARAM, None)
                        tool = (
                            self.tools.get(tc_name)
                            if tc_name in reflect_tool_set and args_problem is None
                            else None
                        )
                        if args_problem is not None:
                            # The reflection loop parsed arguments the same silent
                            # way the tool loop did, so a cut round ran the tool on
                            # `{}`. Refused here, and said out loud in the log.
                            logger.warning(
                                "memory reflection: id=%s round=%d tool %s refused — %s",
                                session.session_id, _round + 1, tc_name, args_problem,
                            )
                            result_text = args_problem
                        elif tool:
                            try:
                                result = await tool.execute(args)
                                result_text = result.content
                            except Exception as e:
                                result_text = f"Error: {e}"
                        else:
                            result_text = f"Unknown tool: {tc_name}"

                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": self._tool_content_for_llm(result_text),
                        })
                        # Rant 2026-08-19T10:35:24: use the call's intent (why
                        # this tool was invoked) instead of the static purpose.
                        intent = (args or {}).get("intent") or "-"
                        logger.debug(
                            "memory reflection: id=%s round=%d tool %s — %s → %s%s",
                            session.session_id, _round + 1, tc_name, redact_string(intent),
                            redact_prefix(result_text, 100),
                            "…" if len(result_text) > 100 else "",
                        )

            except Exception:
                logger.debug("memory reflection failed", exc_info=True)

        task = asyncio.create_task(_reflect())
        # Kept, so the one caller that must know when this write has landed can ask
        # (issue #2451): a `subagent` call does not close its child's slot until the
        # child's memory is on disk. The entry is dropped by its own completion, and
        # only by that task — a later reflection for the same session replaces it,
        # and the reference check keeps the newcomer from being removed by the older
        # task's callback.
        tasks = self._memory_task_table()
        tasks[session.session_id] = task

        def _forget(done: "asyncio.Task", sid: str = session.session_id) -> None:
            table = self._memory_task_table()
            if table.get(sid) is done:
                table.pop(sid, None)

        task.add_done_callback(_forget)


_EXIT_RECORD_PATH = logs_dir() / "emrgd-exit.log"


class DaemonExit:
    """Exit metadata produced by run_server (rant 2026-08-25T09:25:32).

    The caller (emrg.server.__main__.main) writes the durable exit record
    once, on every stop path — normal or abnormal — so a silent daemon
    death is attributable next time.
    """

    __slots__ = ("reason", "exit_code", "traceback")

    def __init__(self, reason: str, exit_code: int, traceback: str | None) -> None:
        self.reason = reason
        self.exit_code = exit_code
        self.traceback = traceback

    def write_record(self) -> None:
        _write_exit_record(self.reason, self.exit_code, self.traceback)


def _write_exit_record(reason: str, exit_code: int, traceback_text: str | None) -> None:
    """Append a one-line JSON exit record to ~/.emrg/logs/emrgd-exit.log and mirror
    it into emrgd.log (rant 2026-08-25T09:25:32 — daemon silent death).

    The dedicated file is append-only and survives emrgd.log rotation
    (10MB x 3), so every daemon stop — timestamp, reason, exit code,
    traceback — stays queryable long after the fact.
    """
    record = {
        "timestamp": datetime.now().astimezone().isoformat(),
        "pid": os.getpid(),
        "reason": reason,
        "exit_code": exit_code,
        "traceback": traceback_text,
    }
    line = json.dumps(record, ensure_ascii=False)
    logger.info("daemon exit record: %s", line)
    # The append is an open, and opening a FIFO **for writing** waits for a reader — an
    # `except OSError` around it cannot fire, so the last thing a stopped daemon does
    # would be to hang rather than record why it stopped (issue #2115, the site #2108's
    # log-file sweep missed: this is a separate writer from the run markers and
    # `usage-anchor.jsonl`). Refused before the open, and absence is untouched —
    # `_non_regular_kind` answers an unstatable path with `None`, which is this file's
    # normal first-run case.
    kind = _non_regular_kind(_EXIT_RECORD_PATH)
    if kind is not None:
        logger.warning(
            "failed to write exit record to %s: it is %s, not a regular file",
            _EXIT_RECORD_PATH, kind,
        )
        return
    try:
        with open(_EXIT_RECORD_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        logger.warning("failed to write exit record to %s: %s", _EXIT_RECORD_PATH, exc)


_USAGE_ANCHOR_STATS_PATH = config_dir() / "logs" / "usage-anchor.jsonl"

# Issue #1086 (heinrichneb, Dev.to 3doei — reader suggestion): a planted fire
# that stops being scheduled rots as silently as the detector it guards. The
# per-round ``anchor-bias-heartbeat`` log proves the detector ran THIS round,
# but nothing watches for "no heartbeat in N days". Marker file: a single
# overwritten timestamp line (not an append-only log) so the stateless age
# check reads one line. Written by _refresh_usage_anchor on every round;
# read by _planted_fire_alarm_loop at a low-frequency cadence.
_PLANTED_FIRE_MARKER_PATH = config_dir() / "logs" / "planted-fire-heartbeat"

# Issue #1114 (Vinh, Dev.to 3eac0): the marker above records "an LLM exchange
# happened" (event class = per-exchange), so a crash loop that refreshes it
# and dies before finalization never ages it — a race, not a design. Second
# file with event class = "a user round COMPLETED": written only at tool-loop
# finalization (Cases 1/3 in _run_tool_loop), read by _check_planted_fire_stale
# for the "how long since a completed round" question. Same single-line
# overwrite format. Never written by the daily drill (#1087) — the drill
# rides _refresh_usage_anchor only and does not finalize a tool loop.
_PLANTED_FIRE_ROUND_COMPLETE_PATH = (
    config_dir() / "logs" / "planted-fire-round-complete")

# Issue #1086: staleness threshold (days). ``now - last_heartbeat > N`` →
# log the ``planted-fire-stale`` warning. Kept next to _SILENT_DRIFT_THRESHOLD
# per the issue discussion (how2how2how2-arch: "keep it configurable
# alongside _SILENT_DRIFT_THRESHOLD").
_PLANTED_FIRE_STALE_DAYS = 7

# Issue #1086: low-frequency alarm cadence. The daemon's heartbeat fires per
# round, so an idle daemon (no rounds) naturally produces no markers — per
# the accepted idle boundary (pm25coder, option a) "no rounds for N days"
# IS the same actionable signal as "marker stale" (surface-the-silence,
# consistent with #585/#1073). Check every 6 hours: a planted fire that died
# is caught within 6h of the N-day threshold instead of after a full day.
_PLANTED_FIRE_ALARM_INTERVAL = 6 * 3600  # seconds

# Issue #1087 (heinrichneb, Dev.to 3doei — same-door constraint): the
# scheduled planted-fire drill uses a reserved session id so every heartbeat
# / drift event it produces is identifiable as a drill in logs and stats
# (distinguishing drill-triggered switches from real ones).
_PLANTED_FIRE_DRILL_SESSION = "planted-fire-drill"

# Issue #1087: daily drill cadence. The drill rides the real tokenizer-switch
# path and asserts the detector fires; once a day is frequent enough to catch
# a dead planted fire within 24h without flooding the stats file with
# synthetic drift events.
_PLANTED_FIRE_DRILL_INTERVAL = 24 * 3600  # seconds

# Issue #1027: relative bias-ratio shift (real_pt / local_estimate) between
# consecutive anchored rounds that is treated as a silent provider/tokenizer
# change. The local estimate is provider-independent, so a stable provider
# keeps the ratio within a few %; tokenizer differences are typically
# 1.3-2x (#946: 148K est vs 222K real = 1.5x). 25% separates real drift from
# per-round estimate noise without false positives.
_SILENT_DRIFT_THRESHOLD = 0.25


def _provider_slug(base_url: str) -> str:
    """Derive a provider identity from the LLM base_url (issue #1011).

    Deterministic hostname extraction — 'https://api.openai.com/v1' →
    'api.openai.com'; a local endpoint ('http://localhost:11434/v1') →
    'localhost'. Empty/unparsable input falls back to the raw string so the
    event still carries something attributable. No heuristics, no DNS.
    """
    try:
        host = urlparse(base_url).hostname
        return host or base_url
    except Exception:
        return base_url


#: How much of the file's tail is read to find the last recorded event — the size the read
#: **starts** at, not a premise about how long a record may be. The last record is all the
#: append needs, so the read begins at the end of the file and doubles until it holds a
#: complete last line or reaches the start of the file; a record longer than this window is
#: therefore still answered by a bounded read, rather than by the full count this change
#: removes. Measured on this host 2026-10-14: 346,950 records of 123–422 bytes, so the
#: first window already held about ten of them.
_USAGE_ANCHOR_TAIL_BYTES = 4096


def _last_usage_anchor_total(path: Path) -> int | None:
    """The cumulative count the file's **last** line records, or `None` if unanswerable.

    `None` means "the tail does not answer", never "zero": an absent or empty file, a
    last line that is not JSON (a partial write from a killed process, a file whose
    writer stopped mid-line), a record with no numeric `total` (an older writer), an
    unreadable file, a subject that is not a regular file, and a `total` that is not an
    int all return it. The caller counts the lines in exactly those cases, so the ordinary
    file — which is every file this daemon writes — costs a bounded read and the odd one
    stays exact.

    Why the tail rather than the count it replaces (issue #2236): the append runs once
    per anchored LLM round, and counting paid a **full read** of a file that grows
    without bound. Measured on this host 2026-10-14 (`cyc20261014-090801`):
    `~/.emrg/logs/usage-anchor.jsonl` at 101 MiB / 346,195 lines cost **35.8 ms** per
    append, against **0.066 ms** for this read — ~540×, on the round path, and the file
    gained ~2.35 MiB/day (43 days of events, ~10k/day).
    """
    # Asked here, not only in the caller: an open is not a read, and a FIFO as this
    # subject would block the daemon's event loop at the open (see
    # `tests/test_every_opener_asks_its_subject_kind.py`). The caller's refusal is a
    # policy about the *append*; this helper's is what makes it safe for any caller.
    if _non_regular_kind(path) is not None:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            window = _USAGE_ANCHOR_TAIL_BYTES
            while True:
                start = max(0, end - window)
                fh.seek(start)
                tail = fh.read().decode("utf-8", "replace")
                lines = [line for line in tail.splitlines() if line.strip()]
                # The last line is complete when something precedes it inside the window
                # (then it starts after a line break the window holds) or the window
                # already reaches the file's start. Without this the read would silently
                # fall back to the counting this change exists to remove, for a record
                # longer than the window — a regression the answer would hide, because
                # the count returns the same number, only slower.
                if start == 0 or len(lines) >= 2:
                    break
                window *= 2
    except OSError:
        return None  # first event / unreadable file — the caller counts nothing
    if not lines:
        return None  # empty file
    try:
        record = json.loads(lines[-1])
    except ValueError:
        return None  # a fragment, or a line the writer did not finish
    total = record.get("total") if isinstance(record, dict) else None
    # `bool` is an `int` in Python, and `True` here would mean a count of 1.
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    return None


def _count_usage_anchor_events(path: Path) -> int:
    """The number of lines the file holds — the fallback the tail cannot always answer.

    Reached only for a file whose last line carries no usable `total` (see above), which
    is why it may read to EOF: it is the rare path, not the per-round one. It asks the
    kind for the same reason its sibling does — no opener here may sit in a scope that
    never asked — and answers 0, which is the count of a subject it cannot read.
    """
    if _non_regular_kind(path) is not None:
        return 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0  # first event / unreadable file — start the count at 0


def _append_usage_anchor_event(record: dict, path: Path | None = None) -> int:
    """Append a countable usage-anchor event (one JSON line) and return the
    cumulative total (community feedback 2026-08-26T07:18:29 — heinrichneb:
    the fail-LOUD warning must land somewhere countable, not just a log line
    that can go missing; an append-only file survives restarts and log
    rotation, unlike the per-process in-memory dedupe set).

    ``total`` is the cumulative event count, so the metric is readable as a
    plain number without parsing every line. It is read off the last line's own
    ``total`` rather than by counting — same value, a bounded read instead of a full
    one (issue #2236; the measurement is in `_last_usage_anchor_total`). Callers swallow
    OSError — a stats write must never take the daemon down.
    """
    path = path or _USAGE_ANCHOR_STATS_PATH
    # Refused before the count below, and not inside its `except`: this subject is
    # opened twice (the read that counts, then the append), and an OSError swallowed
    # by the first would leave the second to block on the same pipe. The callers
    # already answer an OSError from this function (`a stats write must never take
    # the daemon down`), so the refusal costs no branch anywhere.
    kind = _non_regular_kind(path)
    if kind is not None:
        raise OSError(f"{path} is {kind}, not a regular file")
    total = _last_usage_anchor_total(path)
    if total is None:
        total = _count_usage_anchor_events(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {**record}
        record.setdefault("timestamp", datetime.now().astimezone().isoformat())
        record["total"] = total + 1
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        raise
    return total + 1


def _asyncio_exception_handler(loop, context) -> None:
    """Route background-task crashes into emrgd.log (rant 2026-08-25T09:25:32).

    asyncio's default exception handler writes to stderr — which
    daemon_manager points at DEVNULL — so an unhandled exception in a
    TaskHandler / websockets callback / any background task used to vanish
    without a trace (the daemon "silent death" cases). The loop handler is
    installed by run_server; this one logs through the RotatingFileHandler
    instead, keeping the task identity and the exception itself.
    """
    exc = context.get("exception")
    logger.error(
        "unhandled asyncio exception (message=%r, task=%r, future=%r)",
        context.get("message"), context.get("task"), context.get("future"),
        exc_info=exc,
    )


def _sigterm_handler(signum, frame) -> None:
    """POSIX SIGTERM → SystemExit so main() records a sigterm exit record.

    Windows does not support signal.signal(SIGTERM) (daemon_manager hard-
    kills there via TerminateProcess, which no Python code can survive) —
    this handler is only installed where signal.signal accepts it.
    """
    raise SystemExit(f"SIGTERM ({signum}) received")


def _serve_exit_log_record(reason: str, exc: BaseException) -> tuple[int, str, bool]:
    """The log call for an exception that escaped ``serve()`` — (level, message, exc_info).

    The classification was already computed two lines above this helper's only
    caller, and the log line was not using it: every escaped exception logged
    ``"daemon crashed"`` with a full traceback, including ``SIGTERM`` — which is
    how the *normal* stop path is taken (the client's stale-daemon restart,
    ``emrg server stop``, the installer's ``stop_all``). Host-visible cost
    (issue #1276): the client, unable to start a daemon, printed the previous
    run's ordinary shutdown as the crash that explained *this* failure.

    Worse than mislabelled, that traceback names no cause: ``_sigterm_handler``
    raises ``SystemExit`` from a signal handler, so the frames are whichever
    suspended coroutine the interpreter happened to be in — the capture in
    #1276 ends at the *definition line* of an unrelated function.

    So: a stop is reported as a stop, with no traceback; the word "crashed" and
    the traceback are kept for the branch that means it. ``DaemonExit`` still
    carries the full ``traceback_text`` either way — it is the durable record,
    and the fix is about which *log level and wording* a stop gets.
    """
    if reason == "sigterm":
        return (
            logging.INFO,
            f"daemon stopped on SIGTERM (SystemExit: {exc}) — operator-initiated "
            f"stop, not a crash; no traceback recorded here (see the exit record)",
            False,
        )
    return (
        logging.CRITICAL,
        f"daemon crashed ({type(exc).__name__}: {exc})",
        True,
    )


def _serve_stop_reason(exc: BaseException) -> str:
    """Name the stop an exception escaping ``serve_forever()`` represents.

    ``SystemExit`` is what ``_sigterm_handler`` raises and ``KeyboardInterrupt``
    is SIGINT; neither is an ``Exception``, so ``serve()``'s own handlers cannot
    name them. Both the teardown log and the durable exit record call this, so a
    SIGTERM stop cannot be ``"unknown"`` in one and ``"sigterm"`` in the other
    (issue #1276).
    """
    if isinstance(exc, SystemExit):
        return "sigterm"
    if isinstance(exc, KeyboardInterrupt):
        return "sigint"
    return "crash"


async def run_server(
    llm_config: LlmConfig,
    startup_error: StartupConfigError | None = None,
    *,
    sandbox_config: SandboxConfig | None = None,
    mcp_config: McpConfig | None = None,
    gui_lang: str = "",
) -> DaemonExit:
    """Run the EMRG server until interrupted; return exit metadata.

    Rant 2026-08-25T09:25:32 (daemon silent death): every stop path —
    normal return, serve_forever crash, SIGINT, SIGTERM, cancellation —
    produces a DaemonExit (reason / exit code / traceback) that the caller
    persists as the durable exit record. Also installs the asyncio loop
    exception handler so background task crashes reach emrgd.log instead of
    vanishing into stderr=DEVNULL.
    """
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_asyncio_exception_handler)
    try:
        signal.signal(signal.SIGTERM, _sigterm_handler)
    except (ValueError, OSError, AttributeError):
        pass  # Windows: signal.signal(SIGTERM) unsupported

    server = EmrgServer(
        llm_config,
        startup_error=startup_error,
        sandbox_config=sandbox_config,
        mcp_config=mcp_config,
        gui_lang=gui_lang,
    )
    try:
        await server.serve()
        reason = server._stop_reason or "normal"
        exit_code = 1 if reason == "crash" else 0
        traceback_text = getattr(server, "_crash_traceback", None)
    except asyncio.CancelledError:
        reason = "cancel"
        exit_code = 0
        traceback_text = None
        server._stop_reason = reason
        logger.info("daemon serve cancelled — cleanup started")
    except KeyboardInterrupt:
        # Rant 2026-08-19T14:02:37 — attribute the stop: serve()'s teardown
        # already logged the full cleanup; this line identifies the trigger.
        reason = "sigint"
        exit_code = 130
        traceback_text = None
        server._stop_reason = reason
        logger.info("shutdown signal received (SIGINT), cleanup started")
    except BaseException as exc:
        # Safety net: anything that escapes serve() (a signal SystemExit, a
        # hard crash) is recorded with its traceback, never silently.
        reason = _serve_stop_reason(exc)
        # 128 + signal number, the shell convention (SIGTERM 15 → 143, SIGINT
        # 2 → 130, matching the handler above); a crash gets the generic 1.
        exit_code = {"sigterm": 143, "sigint": 130}.get(reason, 1)
        traceback_text = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
        # `reason` decides the wording *and* the level (issue #1276): a stop is
        # not a crash, and only the crash branch logs a traceback.
        level, message, with_traceback = _serve_exit_log_record(reason, exc)
        logger.log(level, message, exc_info=with_traceback)
    return DaemonExit(reason, exit_code, traceback_text)
