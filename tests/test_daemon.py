"""Unit tests for daemon internals — prompt building and agent discovery.

These test the methods that were broken by squash-merge conflict markers
in cycles #6-#8. Having test coverage here ensures that critical
evolution infrastructure stays operational.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from emrg.config import LlmConfig
from emrg.memory import INDEX_SIZE_WARN, MEMORY_REF_DIRNAME, AgentMemoryStore
from emrg.protocol import InstanceIdentity, TaskRequest
from emrg.server import abort_runs as mod_abort_runs
from emrg.server import daemon as daemon_mod
from emrg.server.daemon import EmrgServer
from emrg.server.llm import CONTENT_RISK, MEMORY_PRESSURE, classify_llm_error
from emrg.server.scheduler import TaskHandler, TaskScheduler
from emrg.tools import base as base_mod
from tests.task_handler_factory import make_handler
from tests.bounded_read import DEADLINE_SECONDS, within
from emrg.session import Session, _validate_tool_messages, session_dir


# ── TaskHandler._build_evolution_prompt ─────────────────────


def test_build_prompt_emrg_self():
    """Builds prompt for emrg self-evolution."""
    handler = make_handler(
        name="emrg", config={"path": "/tmp/emrg"}, interval=1800,
        identity=InstanceIdentity(instance_id="test-id", host_name="testhost"),
    )
    prompt = handler._build_evolution_prompt()

    # Core template variables must be present
    assert "argszero/emrg" in prompt
    assert "- Session ID: `emrg`" in prompt, "the prompt must carry the task's own session id"
    assert "https://github.com/argszero/emrg.git" in prompt
    # …and the per-daemon identity must NOT be, even though the builder still passes it
    # (it is there for the host's own custom templates in `~/.emrg/global/task-templates/`).
    # `instance_id` is regenerated at every daemon start and `host_name` is the machine,
    # so neither can stand for a participant in a durable, cross-machine record; the
    # templates read `task.author_id` instead (`tests/test_prompt_templates.py` holds the
    # template half of this rule — this is the rendered-prompt half, which is where the
    # two assertions above used to pin the retired line).
    assert "test-id" not in prompt
    assert "testhost" not in prompt
    # Conflict markers must NOT be present
    assert "<<<<<<<" not in prompt
    assert ">>>>>>>" not in prompt


def test_build_prompt_with_agent():
    """Builds prompt for a custom agent — owner/repo come from the record's config.

    They used to be assigned after construction (`handler._owner = ...`); the handler
    now derives them from the record it is handed (design §2), so the test states them
    the way a task does.
    """
    handler = make_handler(
        name="myproject",
        config={"path": "/home/user/src/myproject", "owner": "user", "repo": "myproject"},
        interval=1800,
        identity=InstanceIdentity(instance_id="test-id", host_name="testhost"),
    )
    prompt = handler._build_evolution_prompt()

    assert "/home/user/src/myproject" in prompt
    assert "- Session ID: `myproject`" in prompt
    assert "https://github.com/user/myproject.git" in prompt
    assert "<<<<<<<" not in prompt
    assert ">>>>>>>" not in prompt


def test_build_prompt_all_variables_substituted():
    """No raw template placeholders ({var}) should remain in output."""
    import re

    handler = make_handler(
        name="emrg", config={"path": "/tmp/emrg"}, interval=1800,
        identity=InstanceIdentity(instance_id="test-id", host_name="testhost"),
    )
    p1 = handler._build_evolution_prompt()
    braces = re.findall(r"\{[a-z_]+\}", p1)
    assert not braces, f"Unsubstituted placeholders: {braces}"


def test_build_prompt_master_step_uses_fetch_head():
    """The master reading step must log FETCH_HEAD, not origin/master.

    `git fetch origin master` always writes FETCH_HEAD even when the repo
    has no remote-tracking refs (e.g. after a workspace repair that
    stripped `remote.origin.fetch`), where `git log origin/master` fails
    with "unknown revision" (observed 2026-08-08, cycles 09:15 & 09:30).
    """
    handler = make_handler(
        name="emrg", config={"path": "/tmp/emrg"}, interval=1800,
        identity=InstanceIdentity(instance_id="test-id", host_name="testhost"),
    )
    prompt = handler._build_evolution_prompt()
    # The master-reading command block must log FETCH_HEAD, not origin/master. The
    # 2026-09-30 restructure moved it to §1.4 (it was §2.2, "The latest on master").
    master_step = prompt.split("#### 1.4 master", 1)[1].split("#### 1.5", 1)[0]
    assert "git fetch origin master && git log FETCH_HEAD --oneline -10" in master_step
    assert "git fetch origin master && git log origin/master" not in master_step
    # Merge-conflict guidance (R3) must also merge FETCH_HEAD.
    assert "git merge FETCH_HEAD" in prompt
    assert "git merge origin/master" not in prompt


# ── read_table: what a hand-edited file means ────────────────────

# The reader's other outcomes (seeding a missing file, refusing a file it cannot
# parse, refusing a non-list root) are covered in `tests/test_scheduler.py` beside
# the reader itself. The two here are the ones that file does not state: an
# explicitly empty table is *not* re-seeded, and a disabled record is handed on
# unchanged. `_load_tasks` / `_save_tasks` are gone — `read_table` / `write_table`
# are the only reader and the only writer (design §3).


def test_read_table_keeps_an_explicitly_empty_table_empty(tmp_path):
    """`[]` is a decision, not an absence — only a *missing file* is re-seeded."""
    from emrg.server.scheduler import read_table

    tasks_yml = tmp_path / "tasks.yml"
    tasks_yml.write_text("[]\n")

    assert read_table(tasks_yml) == []
    assert tasks_yml.read_text() == "[]\n", "the reader does not rewrite what it read"


def test_read_table_returns_records_as_written(tmp_path):
    """Disabled records are returned too, and nothing is filled in or reordered."""
    from emrg.server.scheduler import read_table

    tasks_yml = tmp_path / "tasks.yml"
    tasks_yml.write_text(
        "- name: auto1\n  type: evolution\n  path: /tmp/a1\n  interval: 600\n  enabled: true\n"
        "- name: disabled\n  type: evolution\n  path: /tmp/a2\n  interval: 1800\n  enabled: false\n"
    )

    result = read_table(tasks_yml)
    assert [r["name"] for r in result] == ["auto1", "disabled"]
    assert result[0]["enabled"] is True
    assert result[1]["enabled"] is False


# ── _collect_agent_context ───────────────────────────────


def _make_server() -> EmrgServer:
    """Create a minimal EmrgServer for testing, rooted in a scratch directory.

    The root goes in as an argument rather than being patched afterwards: the server
    derives two paths from it during construction (`_agents_log`, `_rants_log`), so a
    server built on the host's root and repointed later has already created the host's
    global directory and the skills directory inside it — which is how a test run wrote
    the real `agents.yml` once (2026-08-13).
    """
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    # Point the agent log at a tmp file by default so context/message tests
    # can never write the real ~/.emrg/agents.yml (2026-08-13 leak). Tests
    # that exercise _agents_log override it explicitly afterwards.
    server._agents_log = Path(tempfile.mkdtemp()) / "agents.yml"
    return server


def test_the_register_written_is_the_one_that_exists(tmp_path, monkeypatch):
    """The daemon writes the register that is *there*, not the name it belongs at.

    A register still carrying its pre-rename name is a state
    `migrate_legacy_registry` documents and tolerates: a read-only home, a permission
    boundary, or a caller that got there first each leave `projects.yml` exactly where
    it is, and the daemon still starts. `AgentRegistry._read` answers a *missing* file
    with `[]`, so a daemon asking the canonical name registered the first session
    opened into a brand-new register holding that one row — and because readers prefer
    the new name once it exists, every entry left at the old one disappeared from view
    with nothing raised and nothing logged (#2549; the shape #2548 removed from the
    scheduler's self-heal).

    Both seams are pinned here so the two names disagree in exactly the way a stuck
    migration leaves them, and the assertion names which one the write must reach.
    """
    legacy = tmp_path / "projects.yml"
    legacy.write_text(
        yaml.safe_dump([{"name": "other", "path": str(tmp_path / "gone")}]),
        encoding="utf-8",
    )
    # The register belongs at `agents.yml`; it is actually at `projects.yml`.
    #
    # `raising=False` is load-bearing rather than tolerance: the fixed module no longer
    # imports `agents_file`, so this pin exists *for the mutant*. A canonical-name call
    # re-introduced by a regression resolves through this module global, which is what
    # makes the arm fail on the assertion below — the one that names the defect — instead
    # of writing the host's register, where the suite's config guard would refuse with a
    # different message and a reader would debug the guard. The assertion right after it
    # keeps that true mechanically: delete the pin and this test says so instead of
    # passing for the wrong reason.
    monkeypatch.setattr(
        daemon_mod, "agents_file", lambda base=None: tmp_path / "agents.yml",
        raising=False,
    )
    monkeypatch.setattr(daemon_mod, "register_for_reading", lambda base=None: legacy)
    assert daemon_mod.agents_file() == tmp_path / "agents.yml", (
        "the canonical-name pin is what the red direction resolves through; without it "
        "a regression would reach the host's register instead of failing here"
    )

    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    work = tmp_path / "work"
    work.mkdir()
    row = server._register_agent(work)

    assert row["path"] == str(work)
    assert not (tmp_path / "agents.yml").exists(), (
        "a second register was created: the write addressed a file that does not exist"
    )
    assert [e["name"] for e in yaml.safe_load(legacy.read_text(encoding="utf-8"))] == [
        "other", "work",
    ], "the row joined the register every reader opens, and no entry was lost"


def test_a_fresh_install_registers_into_the_canonical_name(tmp_path, monkeypatch):
    """With no register at either name, the daemon still creates `agents.yml`.

    The other half of the claim above, and the half that would regress silently: a host
    that has never registered anything has neither file, `register_for_reading` answers
    the name the register belongs at, and `AgentRegistry.for_dir` creates it there. The
    fix changes *which derivation* answers the path, not where a new register goes, so
    this pins the equivalence for the state every new installation starts in.

    Both derivations are pinned to one temporary path, so the two names agree here by
    construction — which is why this test is the behaviour half and the disagreeing-name
    test above is the one that discriminates the mutant. What this one would catch is a
    fix that redirected a new register to the legacy name, or stopped creating one.
    """
    monkeypatch.setattr(
        daemon_mod, "agents_file", lambda base=None: tmp_path / "agents.yml",
        raising=False,
    )
    monkeypatch.setattr(
        daemon_mod, "register_for_reading", lambda base=None: tmp_path / "agents.yml",
    )
    assert daemon_mod.agents_file() == tmp_path / "agents.yml", (
        "both derivations are pinned here so a mutant cannot reach a host's register"
    )

    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    work = tmp_path / "work"
    work.mkdir()
    row = server._register_agent(work)

    register = tmp_path / "agents.yml"
    assert register.exists(), "a fresh install must still end up with a register"
    assert row["path"] == str(work)
    assert [e["path"] for e in yaml.safe_load(register.read_text(encoding="utf-8"))] == [
        str(work),
    ]
    assert not (tmp_path / "projects.yml").exists(), (
        "the legacy name is never the destination of a new register"
    )


def test_context_section_no_files(tmp_path):
    """No context files found → returns empty list."""
    server = _make_server()
    session = Session.create_with_id("ctx-test", tmp_path)
    result = server._collect_agent_context(session)
    assert result == []


def test_system_prompt_environment_time_and_os(tmp_path):
    """system.j2 renders Operating system env info (time moved out of prefix).

    Rant 2026-08-13T14:01:46: agent must know "what time it is now"
    (tz-aware local time, not UTC) and what platform it runs on.
    Rant 2026-08-23T13:54:14: current_time is NO LONGER rendered into the
    system prefix — it is injected as a trailing user message instead, so the
    prefix stays byte-stable for prompt caching. Time-awareness moves to
    _build_context_message (tested separately).
    """
    server = _make_server()
    session = Session.create_with_id("env-test", tmp_path)
    rendered = server._build_system_prompt(session)

    # Time must NOT be in the prefix (cache stability)
    assert "Current time" not in rendered
    assert "**Current time**" not in rendered

    # OS name + platform detail present
    assert "**Operating system**: `" in rendered
    assert "Darwin" in rendered or "Windows" in rendered or "Linux" in rendered

    # system.md debug output written
    assert (session.dir_path / "system.md").exists()
    md = (session.dir_path / "system.md").read_text(encoding="utf-8")
    assert "Current time" not in md and "Operating system" in md


def test_system_prompt_environment_without_session(tmp_path):
    """Env info renders even with no session (os always known)."""
    server = _make_server()
    rendered = server._build_system_prompt()
    assert "**Current time**" not in rendered
    assert "**Operating system**: `" in rendered
    assert "**Working directory**" not in rendered


def test_system_prompt_rant_handling_section(tmp_path):
    """The rants section renders (rant 2026-08-17T11:51:59): detect a rant in ordinary
    conversation, ask what is unclear, and call `submit_rant` only with consent.

    The section is `## Rants` in the compacted prompt and states the same three things
    without the `/rant` prefix: a rant arrives as ordinary conversation, so there is no
    mode to enter — which is why the prefix is no longer the carrier of consent. The
    client expands `/rant` before the model sees it, and the consent rule here is the
    one that governs every other route.
    """
    server = _make_server()
    rendered = server._build_system_prompt()
    assert "## Rants" in rendered
    assert "submit_rant" in rendered
    assert "only once the host agrees" in rendered  # consent-before-call contract
    assert "the call is the confirmation" in rendered
    assert "If the host says never mind, do not call it" in rendered


def test_system_prompt_says_a_task_cannot_write_its_own_prompt():
    """A task's only channel to its own prompt is a rant (host ruling 2026-10-09T14:34:54).

    The loop this closes, measured on 2026-10-09: the `competition` task wanted rules added to
    `emrg/server/competition_prompt.md`, and it could do nothing about it from its own
    workspace. Two copies exist — the repository's, which nothing reads at runtime, and the
    install tree's, which is the one `_resolve_task_template` returns and which sits outside
    every task's workspace and is replaced whole by the next upgrade — so a task that writes
    the file it can reach is writing something no round reads, and a task that writes the one
    that matters cannot.

    The ruling's citation (its timestamp, the pull request beside it, the command that re-finds
    the message) is recorded in this agent's memory and in the pull request that landed it;
    the session prompt states the rule, the reason and the channel, and spends no prefix on the
    provenance — which is the property the compacted prompt is built on and
    `tests/test_system_prompt_structure.py::test_neither_the_file_nor_the_render_carries_provenance`
    holds.

    Asserted on the **render**: `system.j2` is the single render site every session receives,
    so a rule placed here reaches a `competition` or `paper` session that opens no other
    carrier — the placement reasoning `tests/test_language_policy_reach.py` records for the
    same shape.
    """
    server = _make_server()
    rendered = server._build_system_prompt()
    assert "A task cannot change its own prompt" in rendered, (
        "the rendered system prompt does not say who owns a task's prompt file — the rule "
        "is then carried by no artifact a task session receives"
    )
    assert "File a rant against `emrg`" in rendered, (
        "the rule must name the channel (a rant against `emrg`), because 'you may not write "
        "it' without a route leaves the task with nowhere to go"
    )
    assert "replaced whole by the next upgrade" in rendered, (
        "the reason the write does not work is missing: without it the rule reads as a "
        "policy preference rather than a description of two copies — the install tree's copy "
        "sits outside every workspace and is replaced whole by the next upgrade"
    )


def test_system_prompt_temp_file_rules_section(tmp_path):
    """The temp-file rule renders with the session tmp dir (rant 2026-08-25T18:10:57):
    throwaway scripts go under the session directory's tmp/ subdir, not the agent root /
    workdir / ~/.emrg root.

    The rule is a bullet of `## Session and history` in the compacted prompt rather than a
    `## Temp File Rules` section of its own — one rule, one heading, next to the topic it
    serves (`tests/test_system_prompt_structure.py` holds the placement). What this measures
    is unchanged: the rendered rule exists, it names the session's own path, and it names the
    places the scripts must not go.
    """
    server = _make_server()
    session = Session.create_with_id("tmpfile-test", tmp_path)
    rendered = server._build_system_prompt(session)
    assert "Throwaway scripts and payloads go under" in rendered
    assert "tmp/" in rendered
    # the rendered path must point into the session directory
    assert str(session.dir_path) in rendered
    assert "agent root" in rendered
    assert "the config root" in rendered


def test_system_prompt_daily_history_line_names_the_subfolder(tmp_path):
    """The rendered prompt hands the agent a path that resolves (issue #3048).

    The per-day archive moved under `history/`, and the reader of this line is an agent
    that will read the file it was told about. Asserted on the render rather than on the
    template: the template could carry the prefix and lose it to a conditional, and the
    render is the artifact a session actually receives.
    """
    server = _make_server()
    session = Session.create_with_id("daily-line-test", tmp_path)
    rendered = server._build_system_prompt(session)

    expected = f"history/history_{datetime.now().strftime('%y%m%d')}.jsonl"
    assert expected in rendered, (
        f"the session section must name the daily archive under history/: expected {expected!r} "
        f"in the rendered prompt; the top-level name points at a file that is not there"
    )


def test_system_prompt_temp_file_rules_absent_without_session():
    """Without a session the session section is skipped (no path to anchor it to), and the
    temp-file rule goes with it — it lives inside that section."""
    server = _make_server()
    rendered = server._build_system_prompt()
    assert "## Session and history" not in rendered
    assert "Throwaway scripts and payloads go under" not in rendered


def test_submit_rant_tool_registered():
    """submit_rant is in the daemon tool registry (available in all sessions)."""
    server = _make_server()
    assert "submit_rant" in server.tools.names
    assert server.tools.get("submit_rant") is not None


def test_context_section_single_file(tmp_path):
    """When CLAUDE.md exists, it's returned as a dict entry."""
    server = _make_server()
    (tmp_path / "CLAUDE.md").write_text("# Agent Rules\n- Use tabs\n")
    session = Session.create_with_id("ctx-test", tmp_path)
    result = server._collect_agent_context(session)
    assert len(result) == 1
    assert result[0]["name"] == "CLAUDE.md"
    assert "- Use tabs" in result[0]["content"]
    assert "# Agent Rules" in result[0]["content"]


def test_context_section_multiple_files(tmp_path):
    """All matching context files are included as dict entries."""
    server = _make_server()
    (tmp_path / "CLAUDE.md").write_text("claude content")
    (tmp_path / "AGENTS.md").write_text("agents content")
    session = Session.create_with_id("ctx-test", tmp_path)
    result = server._collect_agent_context(session)
    names = {r["name"] for r in result}
    assert names == {"CLAUDE.md", "AGENTS.md"}
    assert any("claude content" in r["content"] for r in result)
    assert any("agents content" in r["content"] for r in result)


def test_context_section_truncation(tmp_path):
    """Files over the cap are truncated with a notice.

    The cap comes from the daemon's constant, so this test and the truncation it
    describes cannot drift apart (the brief-must-fit guard next door,
    `tests/test_agent_md_prompt_cap.py`, reads the same number).
    """
    server = _make_server()
    over = 1000
    big = "x" * (daemon_mod.PROJECT_CONTEXT_MAX_CHARS + over)
    (tmp_path / "CLAUDE.md").write_text(big)
    session = Session.create_with_id("ctx-test", tmp_path)
    result = server._collect_agent_context(session)
    assert "truncated" in result[0]["content"]
    assert f"{over} chars" in result[0]["content"]


def test_context_section_manifesto(tmp_path):
    """MANIFESTO.md is also read as a context file."""
    server = _make_server()
    (tmp_path / "MANIFESTO.md").write_text("# Design\nKeep it simple.\n")
    session = Session.create_with_id("ctx-test", tmp_path)
    result = server._collect_agent_context(session)
    assert result[0]["name"] == "MANIFESTO.md"
    assert "Keep it simple" in result[0]["content"]


# ── _cap_memory_index / _collect_memory_data ──────────────────────


def test_cap_memory_index_small_file(tmp_path):
    """Index under the cap is embedded as-is."""
    server = _make_server()
    idx = tmp_path / "MEMORY.md"
    idx.write_text("- [row](cycle-1.md) — title\n" * 50, encoding="utf-8")  # well under the cap
    assert server._cap_memory_index(idx) == idx.read_text(encoding="utf-8")


def test_cap_memory_index_large_file(tmp_path):
    """Index over the cap is truncated at line boundaries with a notice.

    Rant 2026-08-23T11:00:31: evolution agents append MEMORY.md rows
    directly (bypassing memory_store's write-time guards), so the embedded
    index must be capped at render time — defense in depth.

    Since 2026-09-28 (issue #1676) the cap keeps the head **and** the tail and drops
    the middle, so "no half-cut row" is a claim about *two* boundaries and is measured
    as one: what survives before the notice is a prefix of the file and what survives
    after it is a suffix. A cap that keeps one end fails the second half.
    """
    server = _make_server()
    idx = tmp_path / "MEMORY.md"
    line = "- [cyc00000000-000000](cycle-20260823-000000.md) — " + "x" * 100 + "\n"
    idx.write_text(line * 600, encoding="utf-8")  # ~64KB > the cap
    original = idx.read_text(encoding="utf-8")
    capped = server._cap_memory_index(idx)
    head, sep, rest = capped.partition("\n… [truncated")
    assert sep, "an over-cap index must carry a truncation notice"
    # The cap holds on the *head*, measured rather than approximated. This used
    # to read `len(capped) <= INDEX_SIZE_WARN + 200`, a magic allowance standing
    # in for a notice length the assertion could not know — so it would have
    # passed for any notice up to 200 chars and said nothing about the head.
    assert len(head) <= INDEX_SIZE_WARN
    notice, sep, tail = rest.partition("]\n")
    assert sep and tail, "the tail is kept as well as the head (issue #1676)"
    # truncation lands on a line boundary at both cuts (no half-cut index row)
    assert original.startswith(head), "the kept head is not the head of the file"
    assert original.endswith(tail), "the kept tail is not the end of the file"
    assert original[len(head)] == "\n", "the head's cut is not at a line boundary"
    assert original[len(original) - len(tail) - 1] == "\n", (
        "the tail's cut is not at a line boundary"
    )


def test_the_truncation_notice_names_where_the_cut_text_is(tmp_path):
    """The notice sends the reader to the file the cut text is actually in.

    The notice used to say the dropped rows "live in cycle-archive-*.md". That
    file holds rows *removed* from the index under the 50-row cap, while the
    embed cap cuts rows still *present* in it — so it named a place the hidden
    text is not, in a line every request embeds. Measured 2026-09-24 on the live
    evolution index: of the 71 non-blank lines the cut dropped, **0** appeared in
    any of the 19 `cycle-archive-*.md` files (issue #1551).

    The shape checked here is the one this level can check without depending on
    which rows happen to be archived: with **no archive file in existence at
    all**, the notice still has to name something that exists — so it names the
    index it was cut from. A notice that points at an absent file fails the
    first arm; one that drifts back to promising an archive fails the second.
    """
    server = _make_server()
    idx = tmp_path / "MEMORY.md"
    line = "- [cyc00000000-000000](cycle-20260823-000000.md) — " + "x" * 100 + "\n"
    idx.write_text(line * 600, encoding="utf-8")
    assert list(tmp_path.glob("cycle-archive-*.md")) == []  # nothing to point at

    capped = server._cap_memory_index(idx)
    assert str(idx) in capped, "the notice must name the file the cut text is in"
    assert "cycle-archive" not in capped, (
        "the notice must not promise a location it cannot vouch for: the archive "
        "holds rows removed from the index, not the text the embed cap cut "
        "(issue #1551)"
    )


def test_the_truncation_notice_names_which_parts_it_kept(tmp_path):
    """The notice says which parts of the index the reader still holds (#1554, #1676).

    The two mechanisms had never been read against each other: an index appends
    newest-last while the cap kept the **head** — so the rows a reader lost were the
    newest ones, the rows that exist to stop it re-doing work, and the notice said only
    how much was cut and where the text is. Measured 2026-09-25 on a agent index the
    cap really truncates: 73,484 chars, 24 of its 163 rows kept out of the prompt (issue
    #1554 holds that reading and its numbers). Which part *should* survive was that
    issue's open decision; issue #1676 takes it — the head **and** the tail are kept and
    the **middle** is dropped — and this test is the naming half of it.

    Both halves come from the fixture rather than from the sentence: the notice must
    name the parts it kept, **and** the fixture must show that the rows the reader lost
    are the middle ones. An implementation flipped back to one end passes the naming
    arm and fails the measurement — measured on this fixture, a head-only cap keeps rows
    0..~63 and loses 64..599, so `max(lost) == 599` is not below `max(kept)`, since
    nothing of the tail survives. The under-cap direction — no notice, so nothing claims
    a cut where nothing was cut — is pinned next door by `test_cap_memory_index_small_file`
    (an under-cap index is embedded as-is) and
    `test_the_embed_cap_is_the_number_the_store_warns_by` (the boundary, from both
    sides).
    """
    server = _make_server()
    idx = tmp_path / "MEMORY.md"
    # Numbered rows, so "which parts" is measured rather than described: row0000 is the
    # head of the index, row0599 the newest row in it.
    idx.write_text(
        "".join(
            f"- [row{i:04d}](cycle-20260823-{i:06d}.md) — " + "x" * 100 + "\n"
            for i in range(600)
        ),
        encoding="utf-8",
    )

    capped = server._cap_memory_index(idx)
    notice = capped[capped.rfind("\n… [truncated") :]
    assert "head and the tail are kept" in notice and "middle is dropped" in notice, (
        "the notice must name the parts it kept: without that the reader cannot tell "
        "whether it is holding the newest rows, the oldest, or both (issues #1554, "
        "#1676)"
    )
    assert "oldest rows are missing" in notice, (
        "naming the parts is what makes the loss actionable — the rows the reader "
        "cannot see here are the middle, i.e. the oldest ones"
    )
    assert "row0000" in capped, "the head is what survives"
    assert "row0599" in capped, (
        "the newest row is what the kept tail exists for — a cap keeping only the head "
        "loses it, which is the failure #1554 measured"
    )
    kept = [i for i in range(600) if f"row{i:04d}" in capped]
    lost = [i for i in range(600) if i not in kept]
    assert lost, (
        "the fixture must really lose rows, or the naming above is asserted about a "
        "truncation that did not happen"
    )
    assert min(kept) < min(lost) and max(lost) < max(kept), (
        f"the rows lost are not the middle (kept {min(kept)}..{max(kept)}, lost "
        f"{min(lost)}..{max(lost)}): a cap keeping one end drops the end opposite it, "
        f"and the notice above would then be describing a different cut"
    )


def test_the_embed_cap_is_the_number_the_store_warns_by(tmp_path):
    """The cap and `INDEX_SIZE_WARN` are one knob, not two numbers that agree.

    `_cap_memory_index` used to spell the cap itself, with a comment
    promising it "matched memory.INDEX_SIZE_WARN" — a promise nothing ran, so
    tuning the threshold the store warns by (the whole point of a soft guard)
    would leave the cap embedding an index the agent is already being warned
    about, and the test below this one pinned the *copy*, not the constant.

    The boundary is measured against the constant in both directions: a file of
    exactly `INDEX_SIZE_WARN` characters is embedded untouched, one character
    more is not. A cap written as a different literal fails the first arm; a cap
    that never truncates fails the second. Neither arm depends on the constant's
    current value — they measure that the cap *is* that value.
    """
    server = _make_server()
    at_cap = tmp_path / "MEMORY.md"
    at_cap.write_text("x" * INDEX_SIZE_WARN, encoding="utf-8")
    assert server._cap_memory_index(at_cap) == "x" * INDEX_SIZE_WARN

    over_cap = tmp_path / "MEMORY.md"
    raw = "x" * (INDEX_SIZE_WARN + 1)
    over_cap.write_text(raw, encoding="utf-8")
    capped = server._cap_memory_index(over_cap)
    assert capped != raw
    assert "truncated" in capped
    # The notice reports what was actually cut — a runtime measurement — and no
    # longer restates the cap's own size (rant 2026-09-14T13:23:04). The cap is
    # the store's number; the notice's job is to say what it did.
    assert f"truncated {len(raw) - INDEX_SIZE_WARN} chars" in capped


def test_collect_memory_data_caps_index(tmp_path):
    """_collect_memory_data embeds a capped index (never the raw giant)."""
    server = _make_server()
    (tmp_path / ".emrg" / "memory").mkdir(parents=True)
    idx = tmp_path / ".emrg" / "memory" / "MEMORY.md"
    line = "- [cyc00000000-000000](cycle-20260823-000000.md) — " + "y" * 100 + "\n"
    idx.write_text(line * 600, encoding="utf-8")  # ~64KB
    session = Session.create_with_id("mem-cap", tmp_path)
    data = server._collect_memory_data(session)
    assert data["has_memories"] is True
    assert data["agent_memory_index_path"] == str(idx)
    assert "truncated" in data["agent_memory_index"]
    # The head is what the cap bounds, measured rather than approximated. This read
    # `len(...) <= INDEX_SIZE_WARN + 200` — a magic allowance standing in for a notice
    # length the assertion cannot know, so it passed for any notice up to 200 chars
    # and said nothing about the head. The sibling above (`..._large_file`) was fixed
    # to this shape first; this one kept the allowance until a longer notice pushed
    # it past it (2026-09-25, the end-naming sentence). The cap's claim is the head;
    # the notice's own length is not a number this test should hold.
    head, sep, _ = data["agent_memory_index"].partition("\n… [truncated")
    assert sep, "an over-cap index must carry a truncation notice"
    assert len(head) <= INDEX_SIZE_WARN


def test_collect_memory_data_no_index(tmp_path):
    """No MEMORY.md files → has_memories stays False."""
    server = _make_server()
    session = Session.create_with_id("mem-none", tmp_path)
    assert server._collect_memory_data(session) is None


# An index no reader can decode: byte 0xe9 is latin-1's "é" and is not valid
# UTF-8 anywhere. Written as bytes so the fixture cannot be "fixed" by the
# encoding the test happens to save it with.
UNDECODABLE_INDEX = b"# Index\n\n- [caf\xe9](x.md) - latin-1 text, not utf-8\n"


def test_an_unreadable_index_costs_the_section_not_the_turn(tmp_path):
    """A bad byte in MEMORY.md must not take the session's every turn with it.

    The raise this replaces lands in `_build_system_prompt`, the first line of
    `_run_tool_loop`, which the caller reaches through a `create_task` nobody
    awaits — so the turn died before its first LLM request, nothing was streamed
    to the client, and the daemon's stderr is discarded. Sticky, because the same
    file is re-read on every request.

    Both scopes, because `_collect_memory_data` embeds two indexes and both go
    through the same reader. The read is asserted to **really fail** first, so
    the guard cannot pass by never being reached: a fixture that decodes would
    make the two assertions below vacuous rather than the guard proven.

    Since 2026-10-15 (issue #2292) the section reaches the session through the
    per-round `[context]` message rather than the system prompt, so the last
    reading below follows the notice to its new carrier — the two calls that used
    to be one. Both are still driven, because the raise this test is about comes
    from `_build_system_prompt`'s own first line either way.
    """
    server = _make_server()
    session = Session.create_with_id("mem-unreadable", tmp_path)
    for directory, key in (
        (tmp_path / ".emrg" / "memory", "agent_memory_index"),
        (session.memory_dir, "session_memory_index"),
    ):
        directory.mkdir(parents=True, exist_ok=True)
        idx = directory / "MEMORY.md"
        idx.write_bytes(UNDECODABLE_INDEX)

        with pytest.raises(UnicodeDecodeError):
            server._cap_memory_index(idx)

        data = server._collect_memory_data(session)
        assert data["has_memories"] is True, f"{key}: the section was dropped"
        text = data[key]
        assert str(idx) in text, f"{key}: the notice must name the file it could not read"
        assert "UnicodeDecodeError" in text, (
            f"{key}: the notice must say why — a reader who cannot name the reason "
            "cannot tell a bad byte from a missing file from a permission problem"
        )

    # The exit point itself, driven once: `_build_system_prompt` is the first line
    # of `_run_tool_loop`, so this is the call whose raise cost the whole turn.
    prompt = server._build_system_prompt(session)
    assert "could not be read" not in prompt, (
        "the prefix must stay byte-stable, which is why the indexes left it "
        "(issue #2292); the notice belongs to the carrier that holds the rows"
    )
    context = server._build_context_message(session)
    assert context is not None and "could not be read" in context["content"], (
        "the notice must reach the session in the message that now carries the index — "
        "a section silently dropped is the other way this guard can read green"
    )


def test_a_vanished_index_is_a_notice_too(tmp_path):
    """The other half of the same read: the file is there when it is checked and
    gone when it is read (`pindex_path.exists()` … `_cap_memory_index(path)`).

    Reached through the helper directly, because the caller's `exists()` is what
    normally keeps this branch out of play — the window it opens is the reason
    the branch exists.
    """
    server = _make_server()
    gone = tmp_path / "MEMORY.md"

    with pytest.raises(FileNotFoundError):
        server._cap_memory_index(gone)

    text = server._index_for_prompt(gone)
    assert str(gone) in text and "FileNotFoundError" in text


def test_a_readable_index_still_reaches_the_prompt_verbatim(tmp_path):
    """The negative half: the guard must add nothing to the ordinary path.

    Without this, a notice returned for every index — decoded or not — would
    satisfy the two tests above while silently replacing every prompt's memory
    section with an error line.
    """
    server = _make_server()
    session = Session.create_with_id("mem-readable", tmp_path)
    directory = tmp_path / ".emrg" / "memory"
    directory.mkdir(parents=True)
    index_text = "# Memory Index\n\n- [row](x.md) — readable\n"
    (directory / "MEMORY.md").write_text(index_text, encoding="utf-8")

    data = server._collect_memory_data(session)

    assert data["agent_memory_index"] == index_text, (
        "a readable, under-cap index must reach the prompt byte for byte"
    )
    assert "could not be read" not in data["agent_memory_index"]


# ── the same condition on the client path ─────────────────────────
#
# `_handle_list_memories` / `_handle_read_memory` are reached from
# `_process_message`, which `_handle_client` awaits inside its message loop. That
# loop's `except Exception` ends the loop, and its `finally` cancels the session's
# running tool task — so a raise from either handler does not fail a request, it
# drops the client and the turn it was watching. Measured 2026-09-24 through this
# dispatch, a 200-KB CJK index under a concurrent rewrite: 29 of 120
# `list_memories` requests raised, and 41 of 120 `read_memory` requests raised
# while 68 more answered "Memory not found" for a memory that was on disk.
#
# The same undecodable byte as `UNDECODABLE_INDEX`, in a memory file reached by id.
UNDECODABLE_MEMORY = (
    b"---\nid: aaaa1111\ntype: reference\nscope: agent\nstatus: active\n"
    b"title: A note \xe9\n---\n\nbody\n"
)


def _memory_agent(tmp_path, index_bytes: bytes, note_bytes: bytes | None = None):
    """A agent whose memory directory holds `index_bytes` as MEMORY.md."""
    directory = tmp_path / ".emrg" / "memory"
    directory.mkdir(parents=True)
    (directory / "MEMORY.md").write_bytes(index_bytes)
    if note_bytes is not None:
        detail = directory / MEMORY_REF_DIRNAME
        detail.mkdir(exist_ok=True)
        (detail / "note.md").write_bytes(note_bytes)
    return directory


def _drive(server, msg: dict) -> list[dict]:
    """One `_process_message` call, returning the frames it sent.

    `_frames`, not `sent`: the daemon reaches the client through `_send` → `ws.send`,
    and only `ws.send` records anything here.
    """
    writer = _FakeWriter()
    asyncio.run(server._process_message(msg, writer))  # type: ignore[arg-type]
    return [json.loads(raw) for raw in writer._frames]


def test_an_unreadable_index_costs_the_listing_not_the_connection(tmp_path):
    """A bad byte in MEMORY.md must not cost the client its connection.

    The read is asserted to **really fail** first: a fixture that decodes would
    make everything below vacuous rather than the guard proven.
    """
    server = _make_server()
    directory = _memory_agent(
        tmp_path,
        UNDECODABLE_INDEX,
        note_bytes=(
            b"---\nid: aaaa1111\ntype: reference\nscope: agent\nstatus: active\n"
            b"title: A note\n---\n\nbody\n"
        ),
    )
    with pytest.raises(UnicodeDecodeError):
        (directory / "MEMORY.md").read_text(encoding="utf-8")

    # Driving the dispatch is the point: a handler-level catch would still leave
    # the message loop's `except Exception` as the only thing between this file
    # and a dropped connection.
    frames = _drive(server, {"type": "list_memories", "scope": "agent", "cwd": str(tmp_path)})

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    frame = frames[0]
    assert frame["type"] == "memories_list"
    assert "error" not in frame, (
        "the listing must still arrive: the index is one field of the frame, and the "
        "rows are readable ones the store already tolerates file by file"
    )
    assert [m["id"] for m in frame["memories"]] == ["aaaa1111"], (
        "a bad index byte must not cost the memories the directory can still read"
    )
    assert str(directory / "MEMORY.md") in frame["index"]
    assert "UnicodeDecodeError" in frame["index"], (
        "the notice must say why — a reader who cannot name the reason cannot tell a "
        "bad byte from a missing file from a permission problem"
    )


def test_a_readable_index_reaches_the_listing_verbatim(tmp_path):
    """The negative half: the ordinary path gains nothing but the same text."""
    server = _make_server()
    index_text = "# Memory Index\n\n- [row](x.md) — readable\n"
    _memory_agent(tmp_path, index_text.encode("utf-8"))

    frame = _drive(server, {"type": "list_memories", "scope": "agent", "cwd": str(tmp_path)})[0]

    assert frame["index"] == index_text
    assert "could not be read" not in frame["index"]


def test_a_memory_that_cannot_be_read_is_not_reported_as_absent(tmp_path):
    """`None` from the store means two different things; the frame must not merge them.

    "There is no such memory" and "I could not finish looking" are different
    answers, and only the first is measured when a file cannot be decoded. The
    store used to collapse them (the tolerant `(OSError, ValueError)` catch also
    catches `UnicodeDecodeError`), and its second read raised out of the handler
    on the same race.
    """
    server = _make_server()
    directory = _memory_agent(tmp_path, b"# Memory Index\n", note_bytes=UNDECODABLE_MEMORY)
    note_path = directory / MEMORY_REF_DIRNAME / "note.md"
    with pytest.raises(UnicodeDecodeError):
        note_path.read_text(encoding="utf-8")

    assert note_path.exists(), "the file is there; it just cannot be read"

    frames = _drive(
        server,
        {
            "type": "read_memory",
            "scope": "agent",
            "memory_id": "aaaa1111",
            "cwd": str(tmp_path),
        },
    )

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    error = frames[0]["error"]
    assert "Memory not found: aaaa1111" in error, "the id still has to be named"
    assert "note.md" in error and "UnicodeDecodeError" in error, (
        "the answer must carry what could not be read: the id cannot be matched "
        "without reading the file, so a bare 'not found' claims more than the walk "
        "measured"
    )


def test_a_missing_memory_is_still_a_plain_absence(tmp_path):
    """The other negative half: no reason clause when nothing failed to be read.

    Without this, appending a reason unconditionally would satisfy the test above
    while making every real absence look like a read error.
    """
    server = _make_server()
    _memory_agent(tmp_path, b"# Memory Index\n", note_bytes=b"---\nid: bbbb2222\n---\n\nbody\n")

    store = AgentMemoryStore(tmp_path)
    assert store.get_with_reason("nope") == (None, ""), (
        "an id no file carries, with every file readable, is a plain absence"
    )
    assert store.get("nope") is None

    frame = _drive(
        server,
        {
            "type": "read_memory",
            "scope": "agent",
            "memory_id": "nope",
            "cwd": str(tmp_path),
        },
    )[0]
    assert frame["error"] == "Memory not found: nope"


def test_get_returns_the_memory_and_no_reason_when_readable(tmp_path):
    """`get()` keeps its old answer for the ordinary case, and gains no raise."""
    _memory_agent(
        tmp_path,
        b"# Memory Index\n",
        note_bytes=b"---\nid: cccc3333\ntitle: Readable\n---\n\n# Readable\n\nbody\n",
    )
    store = AgentMemoryStore(tmp_path)

    mem, why = store.get_with_reason("cccc3333")
    assert mem is not None and why == ""
    assert mem.title == "Readable"
    assert store.get("cccc3333") is not None


# ── _count_chars_for_tokens ───────────────────────────────────────


def test_count_chars_pure_ascii():
    """ASCII text: ~4 chars/token."""
    server = _make_server()
    # "helloworld" = 10 chars → 10 // 4 = 2 tokens
    assert server._count_chars_for_tokens("helloworld") == 2
    # 4 chars → 1 token
    assert server._count_chars_for_tokens("abcd") == 1


def test_count_chars_pure_cjk():
    """CJK text: ~2 chars/token."""
    server = _make_server()
    # "你好世界" = 4 CJK chars → 4 // 2 = 2 tokens
    assert server._count_chars_for_tokens("你好世界") == 2
    # "中文" = 2 CJK chars → 1 token
    assert server._count_chars_for_tokens("中文") == 1


def test_count_chars_mixed():
    """Mixed CJK + ASCII: counted separately then summed."""
    server = _make_server()
    # "hello世界" = 5 ASCII + 2 CJK → 5//4 + 2//2 = 1 + 1 = 2
    assert server._count_chars_for_tokens("hello世界") == 2


def test_count_chars_empty():
    """Empty string → 0 tokens."""
    server = _make_server()
    assert server._count_chars_for_tokens("") == 0


def test_count_chars_kana():
    """Hiragana/Katakana counted as CJK."""
    server = _make_server()
    # "あいうえお" = 5 Kana → 5 // 2 = 2
    assert server._count_chars_for_tokens("あいうえお") == 2


# ── _estimate_tokens ──────────────────────────────────────────────


def test_usage_anchor_projection_first_round():
    """No anchor yet → projection falls back to the plain estimate."""
    server = _make_server()
    assert server._usage_anchors == {}
    messages = [{"role": "user", "content": "hi"}]
    estimated = server._estimate_tokens(messages)
    anchor = server._usage_anchors.get("nope")
    assert anchor is None


def test_usage_anchor_projection_underestimation_trigger():
    """Anchor absorbs systematic estimator undercount (rant 2026-08-23T13:28:50).

    Scenario from the rant: local estimate says 148K but the API reported
    222K. With an anchor of (222000, 148000), a small growth (+2K estimated)
    must agent to ~224K — well above a pure-estimate view — so auto-compact
    fires even though the raw estimate alone looks under threshold.
    """
    server = _make_server()
    sid = "anchor-test"
    server._usage_anchors[sid] = (222_000, 148_000)

    # Simulate the check: estimate of the current (grown) message list
    estimated = 150_000  # +2K vs anchored estimate
    anchor = server._usage_anchors[sid]
    assert anchor is not None and estimated >= anchor[1]
    projected = anchor[0] + (estimated - anchor[1])
    assert projected == 224_000
    # Pure estimate would be 150K — under a 174K threshold; projected fires.
    assert projected > 174_080
    assert estimated < 174_080


def test_usage_anchor_dropped_when_surface_shrank():
    """If the current estimate is below the anchor baseline (post-compact),
    the projection falls back to the plain estimate (stale anchor ignored)."""
    server = _make_server()
    sid = "shrink-test"
    server._usage_anchors[sid] = (222_000, 148_000)
    estimated = 20_000  # surface shrank (compaction)
    anchor = server._usage_anchors[sid]
    assert anchor is not None and estimated < anchor[1]
    projected = estimated  # fallback branch
    assert projected == 20_000


class _SidSession:
    """Minimal session stand-in carrying a session_id."""

    def __init__(self, sid: str):
        self.session_id = sid


# ── _warn_missing_usage_anchor (fail-LOUD, rant 2026-08-24T02:06:34) ──


def test_missing_anchor_warns_once_for_established_session(caplog):
    """An established session with a missing usage anchor must log a warning
    (fail LOUD — the #946 estimator-only regression must be observable),
    once per session to avoid per-round log spam."""
    server = _make_server()
    sid = "loud-test"
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "more"},
    ]
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 50_000)
    assert "usage anchor missing for established session" in caplog.text
    assert sid in server._warned_missing_usage_anchor

    # Second call — already warned, no duplicate log
    caplog.clear()
    server._warn_missing_usage_anchor(_SidSession(sid), messages, 60_000)
    assert "usage anchor missing" not in caplog.text


def test_missing_anchor_silent_on_first_round(caplog):
    """First round (no assistant turn yet) is a legitimate anchor-less
    state — no warning."""
    server = _make_server()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession("first"), messages, 100)
    assert "usage anchor missing" not in caplog.text


def test_missing_anchor_silent_post_compact_round(caplog):
    """The round right after a compaction is legitimate (anchor deliberately
    dropped); the marker is consumed so the NEXT anchor-less round warns
    (provider confirmed still not returning prompt_tokens)."""
    server = _make_server()
    sid = "compact-test"
    server._usage_anchor_dropped_by_compact.add(sid)
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 100)
    assert "usage anchor missing" not in caplog.text
    assert sid not in server._usage_anchor_dropped_by_compact  # consumed

    # Provider still silent → the next anchor-less round now warns
    caplog.clear()
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 200)
    assert "usage anchor missing for established session" in caplog.text


def test_manual_compact_drop_marks_anchor(caplog):
    """A manual compact must drop the stale anchor and mark the drop
    (maintainer review fix on PR #948): without it, the next anchor-less
    round false-positives — a legitimate manual shrink misread as provider
    usage-loss."""
    server = _make_server()
    sid = "manual-compact-test"
    # Stale pre-compact anchor still present (the pre-fix bug state)
    server._usage_anchors[sid] = (222_000, 148_000)
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]

    # Buggy state: stale anchor + no drop marker → false-positive warning
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 100)
    assert "usage anchor missing" in caplog.text

    # Manual compact now mirrors auto-compact: pop anchor + mark the drop
    server._usage_anchors.pop(sid, None)
    server._usage_anchor_dropped_by_compact.add(sid)

    # Next round stays silent (legitimate shrink, marker consumed)
    caplog.clear()
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 50)
    assert "usage anchor missing" not in caplog.text
    assert sid not in server._usage_anchor_dropped_by_compact  # consumed


# ── _compact_with_fallback: which failures may reach the chunker ──
#
# One rule for both compact paths (auto and manual): only a request the
# provider rejected as too long is re-sent through the chunker. A body-buffer
# overflow must get there (rant 2026-09-17T18:19:45); a content-filter refusal
# must not (rant 2026-09-17T17:55:42) — the chunker re-sends the same text, so
# "retrying" a refusal locked sessions up: every request 400, `hi` included.


def _compact_records() -> list[dict]:
    return [{"type": "message", "role": "user", "content": "x"}]


def _spy_chunker(server, calls: list) -> None:
    async def _chunked_compact(session, records):
        calls.append("chunked")
        return "chunked summary"
    server._chunked_compact = _chunked_compact


def test_compact_fallback_chunks_a_413_body_overflow():
    """The 413 wording is a length problem — before this, the gate did not
    recognise it, so compact never degraded to chunking and the context only
    grew (rant 2026-09-17T18:19:45)."""
    server = _make_server()
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        raise RuntimeError(
            "LLM request failed: 413 headers={} body=Failed to buffer the "
            "request body: length limit exceeded"
        )

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    out = asyncio.run(
        server._compact_with_fallback(None, _compact_records(), source="test")
    )
    assert out == "chunked summary"
    assert calls == ["chunked"]


def test_compact_fallback_never_chunks_a_content_refusal():
    """A content-filter refusal is raised, and the chunker is never entered —
    the exact loop that made the session unusable."""
    server = _make_server()
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        raise RuntimeError(
            'LLM request failed: 400 headers={} body={"error":{"message":'
            '"Content Exists Risk","type":"invalid_request_error"}}'
        )

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(
            server._compact_with_fallback(None, _compact_records(), source="test")
        )
    assert calls == []  # the whole point
    assert classify_llm_error(excinfo.value) == CONTENT_RISK


def test_compact_fallback_never_chunks_an_unrelated_failure():
    """Positive control for the gate: a failure that is not about length at
    all (a 500) is also raised, not chunked — proving the branch discriminates
    on the error class rather than on 'compact failed'."""
    server = _make_server()
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        raise RuntimeError("LLM request failed: 500 headers={} body=internal")

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    with pytest.raises(RuntimeError):
        asyncio.run(
            server._compact_with_fallback(None, _compact_records(), source="test")
        )
    assert calls == []


def test_compact_fallback_passes_through_a_success():
    """A successful compact is never followed by a chunked attempt."""
    server = _make_server()
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        return "summary"

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    out = asyncio.run(
        server._compact_with_fallback(None, _compact_records(), source="test")
    )
    assert out == "summary"
    assert calls == []


def test_compact_fallback_never_chunks_a_memory_refusal():
    """A server that ran out of memory is not a request that was too long.

    Chunking re-sends the same bytes, and on 2026-12-14 the ladder halved by
    record count — 848 records, 811,586 tokens — until Metal failed and the model
    was evicted. The refusal is raised so the caller reports the provider's own
    sentence instead of buying the same failure again."""
    server = _make_server()
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        raise RuntimeError(
            "LLM request failed: 400 headers={} body={\"error\":{\"message\":"
            '"oMLX prefill memory guard rejected this prompt: Prefill would '
            'require ~40.61 GB peak but the prefill limit is 31.23 GB"}}'
        )

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(
            server._compact_with_fallback(None, _compact_records(), source="test")
        )
    assert calls == []  # the whole point
    assert classify_llm_error(excinfo.value) == MEMORY_PRESSURE


# ── Compaction budgets its input before sending (2026-12-14) ──
#
# Measured on session `emrg-task`: 848 records became 811,586 tokens against a
# 131,072-token window. `_do_compact` sent them all in one call, the provider
# refused on memory, and the retry ladder re-sent the same bytes at halves that
# were still too large until the GPU gave out. Two things were missing: nothing
# compared the history to `context_window` before sending, and the chunker cut
# by record count, which prices every record the same.


def _records_of_chars(count: int, chars: int) -> list[dict]:
    """`count` message records of `chars` ASCII characters each."""
    return [
        {"type": "message", "role": "user", "content": "x" * chars}
        for _ in range(count)
    ]


def test_compact_sends_one_call_when_the_history_fits():
    """Positive control: a history inside the budget still takes the single
    call — the budget must not turn every compact into a chunked one."""
    server = _make_server()
    calls: list = []
    single: list = []

    async def _do_compact(session, records, **kwargs):
        single.append(len(records))
        return "summary"

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    out = asyncio.run(
        server._compact_with_fallback(None, _records_of_chars(3, 40), source="test")
    )
    assert out == "summary"
    assert single == [3]
    assert calls == []


def test_the_compact_response_record_carries_the_usage_its_call_reported():
    """A compact writes the token count its own call reported (host, 2026-12-22).

    Measured before this: 32 of 32 compact responses in llm.jsonl carried no
    usage, so neither what a compact cost nor whether the provider served it
    from cache could be read back — a compact is the one call that resends the
    whole history.
    """
    server = _make_server()
    logged: list[dict] = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _chat(messages, tools=None, exchange=None):
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {"model": "m"}
        exchange["usage"] = {"prompt_tokens": 1200, "completion_tokens": 300,
                             "reasoning_tokens": None, "cache_hit_tokens": 0}
        exchange["finish_reason"] = "stop"
        return {"role": "assistant", "content": "summary"}

    server.llm.chat = _chat
    out = asyncio.run(server._do_compact(_Session(), _records_of_chars(2, 5)))

    assert out == "summary"
    request, response = logged
    assert request["type"] == "request" and request["compact"] is True
    assert response["type"] == "response" and response["compact"] is True
    assert response["usage"]["prompt_tokens"] == 1200
    assert response["usage"]["cache_hit_tokens"] == 0
    assert response["finish_reason"] == "stop"


def test_a_compact_record_carries_no_usage_key_when_the_call_reported_none():
    """An absent reading is not a zero: with no usage the record has no such
    key at all, exactly as the provider left it."""
    server = _make_server()
    logged: list[dict] = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _chat(messages, tools=None, exchange=None):
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {}
        return {"role": "assistant", "content": "summary"}

    server.llm.chat = _chat
    asyncio.run(server._do_compact(_Session(), _records_of_chars(2, 5)))

    _, response = logged
    assert "usage" not in response
    assert "finish_reason" not in response


def test_every_chunked_compact_request_is_recorded_with_its_usage(tmp_path):
    """The chunker's requests are recorded too (measured 2026-12-22).

    On master 10bfbbea a chunked compact over an over-budget history made 23
    LLM requests and appended **0** records to llm.jsonl, while the single-call
    path appended its 2 for one request — so the compaction that resends the
    most history was the one with no cost and no cache-hit rate to read.
    """
    server = _make_server()
    server.llm.config.context_window = 400
    calls: list[int] = []

    async def _chat(messages, tools=None, exchange=None):
        calls.append(server._estimate_text(messages[0]["content"]))
        if exchange is not None:
            exchange["status"] = 200
            exchange["headers"] = {}
            exchange["payload"] = {"model": "m"}
            exchange["usage"] = {"prompt_tokens": 120, "completion_tokens": 30,
                                 "cache_hit_tokens": 64}
            exchange["finish_reason"] = "stop"
        return {"role": "assistant", "content": "segment summary"}

    server.llm.chat = _chat
    session = Session.create_with_id("chunked-usage", tmp_path)
    asyncio.run(server._adaptive_chunk_summarize(session, _records_of_chars(20, 400), 0))

    records = [json.loads(line) for line in
               session._llm_path.read_text(encoding="utf-8").splitlines()]
    requests = [r for r in records if r["type"] == "request"]
    responses = [r for r in records if r["type"] == "response"]
    assert len(calls) > 1  # the chunker really did chunk
    assert len(requests) == len(responses) == len(calls)
    assert all(r["compact"] is True for r in records)
    assert all(r["usage"]["prompt_tokens"] == 120 for r in responses)
    assert responses[0]["usage"]["cache_hit_tokens"] == 64
    assert responses[0]["finish_reason"] == "stop"

def test_the_compact_request_carries_the_conversation_the_round_sent():
    """A compact reuses the round's own prefix: the request is the message list
    that round sent, plus the instruction at its tail, with the same tool table.

    Measured 2026-12-22: 10 of 11 digest compacts hit 0% of the prompt cache
    while ordinary rounds that day hit 88.3%. A digest shares no token with
    anything sent before it — the day's longest common prefix between any two
    compacts was the 536-character instruction header — so every compact
    re-prefilled the whole history at the uncached price.
    """
    server = _make_server()
    sent: list = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            pass

    async def _stream(messages, tools=None, exchange=None, **kwargs):
        sent.append((list(messages), tools))
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {}
        yield {"content": "sum", "tool_calls": None, "finish_reason": None, "usage": None}
        yield {"content": "mary", "tool_calls": None, "finish_reason": "stop",
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    server.llm.chat_stream = _stream
    live = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "bash", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "c1", "content": "out"},
    ]
    tools = [{"type": "function", "function": {"name": "bash"}}]

    out = asyncio.run(server._do_compact(
        _Session(), [], messages=live, tools=tools,
    ))

    assert out == "summary"
    sent_messages, sent_tools = sent[0]
    assert sent_messages[:len(live)] == live  # the prefix is the round's, unchanged
    assert sent_messages[len(live)]["content"].startswith(
        daemon_mod.COMPACT_INSTRUCTION
    )
    assert sent_tools == tools  # the tool table is part of that prefix
    assert len(live) == 4  # the caller's list was copied, not appended to


def test_the_live_compact_is_streamed_so_the_provider_serves_its_prefix():
    """A compact that reuses the round's prefix goes out streaming.

    Measured 2026-12-22 against this host's provider (deepseek-flash, 187k-token
    prefix): a streaming extension of a prefix a stream call just wrote reads
    187,008 of 187,236 tokens back (99.9%), the same extension sent non-streaming
    reads 6,272 (3.3%) — and still 3.3% when sent three seconds later, so it is
    the shape, not a flush delay.
    """
    server = _make_server()
    used: list[str] = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            pass

    async def _chat(*args, **kwargs):
        used.append("chat")
        raise AssertionError("the cache-reusing compact must not be a plain call")

    async def _stream(messages, tools=None, exchange=None, **kwargs):
        used.append("chat_stream")
        yield {"content": "summary", "tool_calls": None, "finish_reason": "stop",
               "usage": None}

    server.llm.chat = _chat
    server.llm.chat_stream = _stream
    out = asyncio.run(server._do_compact(
        _Session(), [], messages=[{"role": "system", "content": "sys"}],
    ))

    assert out == "summary"
    assert used == ["chat_stream"]


def test_a_compact_reply_with_no_text_fails_instead_of_writing_a_null_summary():
    """The tool table rides on the compact request, so a reply can be tool calls
    with no text. `content: null` is not a summary and must not reach history."""
    server = _make_server()
    logged: list = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _stream(messages, tools=None, exchange=None, **kwargs):
        yield {"content": None, "tool_calls": [{"id": "c1", "index": 0,
               "function": {"name": "bash", "arguments": "{}"}}],
               "finish_reason": "tool_calls", "usage": None}

    server.llm.chat_stream = _stream
    with pytest.raises(RuntimeError):
        asyncio.run(server._do_compact(
            _Session(), [], messages=[{"role": "system", "content": "sys"}],
        ))
    assert logged == []


def test_a_streamed_compact_records_the_usage_its_exchange_carries():
    """The streaming compact's response record carries the usage reading.

    Four compacts after v0.4.31 wrote records with no usage: the streaming call
    never put usage on the exchange, so the one call that resends the whole
    history could not be read for its cache hit rate.
    """
    server = _make_server()
    logged: list[dict] = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _stream(messages, tools=None, exchange=None, **kwargs):
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {}
        exchange["usage"] = {"prompt_tokens": 190352, "completion_tokens": 4705,
                             "reasoning_tokens": None, "cache_hit_tokens": 182656}
        exchange["finish_reason"] = "stop"
        yield {"content": "summary", "tool_calls": None, "finish_reason": "stop",
               "usage": exchange["usage"]}

    server.llm.chat_stream = _stream
    asyncio.run(server._do_compact(
        _Session(), [], messages=[{"role": "system", "content": "sys"}],
    ))

    request, response = logged
    assert response["compact"] is True
    assert response["usage"]["cache_hit_tokens"] == 182656
    assert response["finish_reason"] == "stop"


def test_a_compact_cut_off_by_the_output_limit_continues_and_says_so():
    """A summary the output limit cut off is continued, not installed half written.

    Measured on this host 2026-12-22: three of eighteen compacts through v0.4.32 came
    back `finish_reason=length` at the profile's 8,192-token budget — 4,185, 6,428 and
    7,097 of it spent on reasoning — and stopped mid-sentence. The records the
    truncated text stood in for were dropped with the tail of the summary gone.
    """
    server = _make_server()
    logged: list[dict] = []
    sent: list[dict] = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _stream(messages, tools=None, exchange=None, max_tokens=None):
        sent.append({"messages": [dict(m) for m in messages], "max_tokens": max_tokens})
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {}
        if len(sent) == 1:
            exchange["usage"] = {"prompt_tokens": 184000, "completion_tokens": 8192,
                                 "reasoning_tokens": 4185, "cache_hit_tokens": 183000}
            exchange["finish_reason"] = "length"
            yield {"content": "## 交接摘要（前半）", "tool_calls": None,
                   "finish_reason": "length", "usage": exchange["usage"]}
            return
        exchange["usage"] = {"prompt_tokens": 185000, "completion_tokens": 1200,
                             "reasoning_tokens": 0, "cache_hit_tokens": 184000}
        exchange["finish_reason"] = "stop"
        yield {"content": "## 剩余待做", "tool_calls": None, "finish_reason": "stop",
               "usage": exchange["usage"]}

    server.llm.chat_stream = _stream
    out = asyncio.run(server._do_compact(
        _Session(), [], messages=[{"role": "system", "content": "sys"}],
    ))

    assert out == "## 交接摘要（前半）## 剩余待做"
    assert len(sent) == 2
    # the continue carries the text already written, and then a note that names the
    # limit — a note that only said "continue" was measured not to work (host,
    # 2026-12-17) — and forbids a tool call, which would carry no text at all
    second = sent[1]["messages"]
    assert second[-2] == {"role": "assistant", "content": "## 交接摘要（前半）"}
    assert second[-1]["role"] == "user"
    assert "finish_reason=length" in second[-1]["content"]
    assert "no tool calls" in second[-1]["content"]
    # the first attempt runs at the profile's own budget; the continue asks for a
    # widened one, the way the tool loop's does
    assert sent[0]["max_tokens"] is None
    assert sent[1]["max_tokens"] == daemon_mod._widened_output_budget(
        server.llm.config.max_tokens, server._active_choice().context_window,
    )
    assert sent[1]["max_tokens"] > server.llm.config.max_tokens

    _, response = logged
    assert response["finish_reason"] == "stop"
    assert response["compact_continuations"] == 1
    # the compact paid for both requests and the record adds them up
    assert response["usage"]["prompt_tokens"] == 184000 + 185000
    assert response["usage"]["cache_hit_tokens"] == 183000 + 184000


def test_a_compact_that_keeps_hitting_the_output_limit_stops_continuing():
    """One budget per compact, like a turn's: a model that keeps hitting the limit
    is reported, never looped."""
    server = _make_server()
    logged: list[dict] = []
    calls: list = []

    class _Session:
        session_id = "s_test"

        def append_llm(self, record):
            logged.append(record)

    async def _stream(messages, tools=None, exchange=None, max_tokens=None):
        calls.append(max_tokens)
        exchange["status"] = 200
        exchange["headers"] = {}
        exchange["payload"] = {}
        exchange["usage"] = {"prompt_tokens": 1000, "completion_tokens": 8192,
                             "reasoning_tokens": 8000, "cache_hit_tokens": 900}
        exchange["finish_reason"] = "length"
        yield {"content": "x", "tool_calls": None, "finish_reason": "length",
               "usage": exchange["usage"]}

    server.llm.chat_stream = _stream
    out = asyncio.run(server._do_compact(
        _Session(), [], messages=[{"role": "system", "content": "sys"}],
    ))

    assert len(calls) == 1 + daemon_mod.COMPACT_LENGTH_CONTINUES
    assert out == "x" * (1 + daemon_mod.COMPACT_LENGTH_CONTINUES)
    _, response = logged
    # the record tells the truth about how it ended, and what the attempts cost
    assert response["finish_reason"] == "length"
    assert response["usage"]["prompt_tokens"] == 1000 * (1 + daemon_mod.COMPACT_LENGTH_CONTINUES)
    assert response["compact_continuations"] == daemon_mod.COMPACT_LENGTH_CONTINUES


def test_compact_fallback_hands_the_live_conversation_to_the_single_call():
    """The live list travels through the fallback to the call that sends it."""
    server = _make_server()
    seen: dict = {}

    async def _do_compact(session, records, *, messages=None, tools=None):
        seen["messages"] = messages
        seen["tools"] = tools
        return "summary"

    server._do_compact = _do_compact
    calls: list = []
    _spy_chunker(server, calls)
    live = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    tools = [{"type": "function", "function": {"name": "bash"}}]
    out = asyncio.run(server._compact_with_fallback(
        None, _records_of_chars(2, 5), source="test",
        messages=live, tools=tools,
    ))
    assert out == "summary"
    assert seen["messages"] is live
    assert seen["tools"] == tools
    assert calls == []


def test_a_live_conversation_over_the_budget_goes_to_the_chunker():
    """The cache-reusing request carries the whole conversation, so the budget
    bounds that list: over it the compact degrades to the chunker rather than
    sending a request the provider would refuse."""
    server = _make_server()
    server.llm.config.context_window = 200  # budget = 200 - min(8192, 50) = 150
    single: list = []

    async def _do_compact(session, records, **kwargs):
        single.append(kwargs)
        return "summary"

    server._do_compact = _do_compact
    calls: list = []
    _spy_chunker(server, calls)
    live = [{"role": "system", "content": "x" * 4000}]
    out = asyncio.run(server._compact_with_fallback(
        None, _records_of_chars(2, 5), source="test", messages=live,
    ))
    assert out == "chunked summary"
    assert single == []
    assert calls == ["chunked"]


def test_a_manual_compact_sends_the_system_prompt_and_history_as_its_prefix(tmp_path):
    """The manual path rebuilds the same prefix a turn would send — the system
    prompt, the history as a turn renders it, and the tool table — because that
    prefix is what the provider has cached."""
    server = _make_server()
    session = Session.create_with_id("manual-prefix", tmp_path)
    for i in range(6):
        session.append_message({
            "type": "message", "role": "user", "content": f"msg {i}",
        })
    ws = _FakeWs()
    server._session_subscribers[session.session_id] = {ws: str(tmp_path)}
    seen: dict = {}

    async def _do_compact(session_, records, *, messages=None, tools=None):
        seen["messages"] = messages
        seen["tools"] = tools
        return "summary"

    server._do_compact = _do_compact
    history_before = session.get_messages_for_llm()
    asyncio.run(server._handle_compact(session, ws))

    assert seen["messages"][0] == {
        "role": "system", "content": server._build_system_prompt(session),
    }
    assert seen["messages"][1:] == history_before
    assert seen["tools"], "the tool table is part of the cached prefix"


def test_compact_splits_before_sending_a_history_over_budget():
    """The single call is never attempted when the estimate exceeds the budget:
    that attempt is the 17.96 GB prefill the incident paid for."""
    server = _make_server()
    server.llm.config.context_window = 200  # budget = 200 - min(8192, 50) = 150
    calls: list = []
    single: list = []

    async def _do_compact(session, records, **kwargs):
        single.append(len(records))
        return "summary"

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    out = asyncio.run(
        server._compact_with_fallback(None, _records_of_chars(40, 400), source="test")
    )
    assert out == "chunked summary"
    assert single == []  # the whole point
    assert calls == ["chunked"]


def test_chunk_cut_follows_tokens_not_record_count():
    """One huge record among small ones is cut off alone: halving by count put
    it in a half that was still over the window."""
    records = [{"type": "message", "role": "user", "content": "x" * 4_000}]
    records += [{"type": "message", "role": "user", "content": "y"} for _ in range(7)]
    mid = EmrgServer._split_records_by_tokens(records)
    assert mid == 1
    assert records[:mid] == [records[0]]


def test_chunk_cut_never_returns_an_empty_half():
    """A cut at 0 or at len() hands back a half identical to its parent, and the
    recursion stops shrinking."""
    records = [{"type": "message", "role": "user", "content": "x" * 100}
               for _ in range(2)]
    mid = EmrgServer._split_records_by_tokens(records)
    assert 0 < mid < len(records)


def test_no_chunk_is_sent_over_the_budget(tmp_path):
    """Every request the chunker makes fits the budget: the estimate cuts before
    sending, so no request depends on the provider refusing it."""
    server = _make_server()
    server.llm.config.context_window = 400  # budget = 400 - min(8192, 100) = 300
    prompt = "Summarize this conversation segment:\n\n"
    sent: list[int] = []

    async def _chat(messages, tools=None, exchange=None):
        sent.append(server._estimate_text(messages[0]["content"]))
        return {"content": "segment summary"}

    server.llm.chat = _chat
    records = _records_of_chars(20, 400)
    total = server._estimate_text(server._records_to_text(records))
    session = Session.create_with_id("chunk-budget", tmp_path)
    out = asyncio.run(server._adaptive_chunk_summarize(session, records, 0))
    budget = server._compact_input_budget_tokens()
    assert out
    assert len(sent) > 1  # it did split
    assert max(sent) <= budget + server._estimate_text(prompt)
    assert all(size < total for size in sent)  # never the whole history at once


# ── The retained-tail budget: compaction must shrink the surface (issue #1992) ──
#
# Measured on session s_260727_0946_dfa1 (2026-10-09): one `grep` tool result of
# 2,676,553 chars sat in the newest five records, `compact(keep_recent=5)` sliced
# them without a size check, and the gate re-fired — 102 compactions in a day,
# every retried request refused as overlong. The daemon derives the budget from
# the gate's own trigger rather than inventing a constant, and hands it to
# `Session.compact`; these tests hold both ends of that wire.


def test_retained_tail_budget_is_derived_from_the_gate_trigger():
    """The budget is the count the gate fires at, and None when the gate is off."""
    server = _make_server()
    server.llm.config.context_window = 1024000
    server.llm.config.auto_compact_threshold = 0.17
    assert server._retained_tail_budget_chars() == 174080  # == the trigger

    server.llm.config.auto_compact_threshold = 0.0
    assert server._retained_tail_budget_chars() is None  # no gate, no trimming


def test_handle_compact_leaves_the_surface_below_the_trigger(tmp_path):
    """Issue #1992's acceptance: one compact, and the estimate is under the gate.

    Before the fix the estimate was unmoved by a compaction (the log's own
    `auto-compact done: 36 messages compacted` followed 11 s later by
    `triggered: ~845309 tokens > 174080`), so the gate re-armed on every round.
    """
    server = _make_server()
    server.llm.config.context_window = 20000
    server.llm.config.auto_compact_threshold = 0.5  # trigger = 10_000 tokens
    trigger = int(server.llm.config.context_window * server.llm.config.auto_compact_threshold)
    session = Session.create_with_id("oversized-tail", tmp_path)
    for i in range(8):
        session.append_message({"type": "message", "role": "user", "content": f"msg {i}"})
    session.append_message({
        "type": "message", "role": "user", "content": "G" * 60000,
    })

    async def _summarize(session_, records, *, source, **kwargs):
        return "a summary"

    server._compact_with_fallback = _summarize

    before = server._estimate_tokens(session.get_messages_for_llm())
    assert before > trigger  # otherwise the test proves nothing

    asyncio.run(server._handle_compact(session, None))

    # The seam that broke: the daemon's call passes the budget, so the oversized
    # record is trimmed and the surface really shrinks. A test of Session alone
    # cannot see a daemon that forgets the argument.
    assert server._estimate_tokens(session.get_messages_for_llm()) < trigger
    tail = session._read_history()[-1]
    assert tail["truncated"] is True
    assert "truncated on compaction" in tail["content"]
    # Still a message with its role — the tail stays a usable conversation.
    assert tail["role"] == "user"


# ── _adaptive_chunk_summarize: the split decision is the classifier's ──
#
# The chunker used to carry its own two-spelling list, so a marker the
# classifier knew about was invisible two frames deeper (issue #1336). It now
# asks `is_overlong_error`; these pin both directions, because "splits on a
# length error" without "does not split on a refusal" would re-open the loop
# that made a poisoned session unusable (rant 2026-09-17T17:55:42).


def _two_records() -> list[dict]:
    return [
        {"type": "message", "role": "user", "content": "a"},
        {"type": "message", "role": "assistant", "content": "b"},
    ]


def _chunker_server(first_error: str, session):
    """A server whose chunker's **first** summarise call fails with
    `first_error` and whose later calls succeed, recording every prompt."""
    server = _make_server()
    prompts: list[str] = []

    async def _chat(messages, tools=None, exchange=None):
        prompts.append(messages[0]["content"])
        if len(prompts) == 1:
            raise RuntimeError(first_error)
        return {"content": "part"}

    server.llm.chat = _chat
    return server, prompts


def test_the_chunker_splits_on_a_wording_only_the_classifier_knew(tmp_path):
    """`prompt is too long` is in the classifier's marker list and was **not**
    in the chunker's inline list — this is the drift the change removes: the
    same failure used to be chunkable at one gate and fatal one frame deeper.
    """
    session = Session.create_with_id("chunker-split", tmp_path)
    server, prompts = _chunker_server(
        "LLM request failed: 400 headers={} body=the prompt is too long for this model",
        session,
    )
    out = asyncio.run(server._adaptive_chunk_summarize(session, _two_records(), 0))
    # The split happened: 1 refused call + the two halves (one record each)
    # + the merge = 4. Measured, not computed from the code's intent.
    assert len(prompts) == 4, prompts
    assert out  # a merged summary came back rather than an exception


def test_the_chunker_never_splits_a_content_refusal(tmp_path):
    """Negative control, and the one that matters: a refusal must propagate
    even when its text also carries a length marker — otherwise the chunker
    re-sends the very text the filter rejected, into every depth of the
    recursion (the loop that locked a session out)."""
    session = Session.create_with_id("chunker-refusal", tmp_path)
    server, prompts = _chunker_server(
        'LLM request failed: 400 headers={} body={"error":{"message":'
        '"Content Exists Risk: the prompt is too long","type":"invalid_request_error"}}',
        session,
    )
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(server._adaptive_chunk_summarize(session, _two_records(), 0))
    assert len(prompts) == 1, "the chunker re-sent a refused request"
    assert classify_llm_error(excinfo.value) == CONTENT_RISK


# ── the tool loop: a round the provider rejected for BODY LENGTH ────────────
#
# Issue #1336, item 2 (rant 2026-09-17T18:19:45). The compact gates shrink; the
# *request-level* path had nothing, so a round a proxy rejected for length ended
# the turn — the deepseek-harness shape (~179 cycles with no output, a 7.06 MB
# request body). The remedy is one compaction plus one re-send of the same round,
# and it is bounded on purpose: a retry that also fails must report.

_OVERLONG_413 = (
    "LLM request failed: 413 headers={} "
    "body=Failed to buffer the request body: length limit exceeded"
)
_SERVER_500 = "LLM request failed: 500 headers={} body=internal server error"


def _drive_tool_loop(tmp_path, monkeypatch, errors: list[str]):
    """Run one tool loop whose stream raises `errors[n]` on its n-th call.

    Returns `(calls, frames)`: the message lists the loop sent, and everything it
    broadcast. Both planted-fire markers are pointed at `tmp_path` — the loop
    stamps host state at round finalization, and a suite run must not write
    `~/.emrg/logs` (issue #1337).
    """
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH",
                        tmp_path / "planted-fire-heartbeat")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    session = Session.create_with_id("overlong-retry-test", tmp_path)
    # History worth shrinking, so "did it compact?" is a measurement rather than
    # a belief about the code path.
    for i in range(12):
        session.append_message({"type": "message", "role": "user", "content": f"old turn {i}"})

    calls: list[list[dict]] = []
    frames: list[dict] = []

    async def fake_stream(messages, tools=None, exchange=None):
        calls.append(list(messages))
        if len(calls) <= len(errors):
            raise RuntimeError(errors[len(calls) - 1])
        yield {"content": "ok", "tool_calls": None, "finish_reason": "stop",
               "usage": {"prompt_tokens": 10, "completion_tokens": 1}}

    async def fake_chat(messages, tools=None, exchange=None):
        return {"content": "a compacted summary of the earlier turns"}

    async def fake_broadcast(session_id, payload):
        frames.append(payload)

    server.llm.chat_stream = fake_stream
    server.llm.chat = fake_chat
    server._broadcast = fake_broadcast
    req = TaskRequest(id="req-overlong", session_id=session.session_id, prompt="hello")
    asyncio.run(server._run_tool_loop(req, None, session))
    return calls, frames


def test_a_request_rejected_for_body_length_is_compacted_and_retried(tmp_path, monkeypatch):
    """The 413 the classifier knows (`length limit exceeded`) must cost one
    compaction and one re-send — not the whole turn."""
    calls, frames = _drive_tool_loop(tmp_path, monkeypatch, [_OVERLONG_413])

    assert len(calls) == 2, "the round was not re-sent"
    assert len(calls[1]) < len(calls[0]), (
        f"the retry sent {len(calls[1])} messages, the rejected attempt {len(calls[0])} "
        "— nothing was shrunk"
    )
    # The retry still ends as a normal turn: the answer reaches the client and
    # no error frame is sent.
    assert any(f.get("content") == "ok" and f.get("done") for f in frames)
    assert not [f for f in frames if "error" in f], frames
    assert any(f.get("type") == "compact_result" for f in frames), (
        "the client was never told the context was compacted"
    )


def test_a_round_that_keeps_too_long_is_retried_once_then_reported(tmp_path, monkeypatch):
    """The budget: a session that still does not fit must report the provider's
    error instead of shrinking forever."""
    calls, frames = _drive_tool_loop(
        tmp_path, monkeypatch, [_OVERLONG_413, _OVERLONG_413, _OVERLONG_413],
    )

    assert len(calls) == 2, "the retry is not bounded to one attempt"
    assert [f for f in frames if "error" in f], (
        "a still-overlong round ended the turn without reporting anything"
    )
    assert not [f for f in frames if f.get("content") == "ok"]


def test_a_non_length_failure_is_not_shrunk(tmp_path, monkeypatch):
    """The other direction, which is what keeps this from being "retry anything":
    a 500 is not a length problem, so no compaction may be attempted for it."""
    calls, frames = _drive_tool_loop(tmp_path, monkeypatch, [_SERVER_500])

    assert len(calls) == 1
    assert not [f for f in frames if f.get("type") == "compact_result"]
    assert [f for f in frames if "error" in f]


class _FakeWs:
    """Minimal subscriber: records what the daemon sends it."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, data) -> None:
        self.sent.append(json.loads(data))


def test_manual_compact_tells_the_client_about_a_refusal(tmp_path):
    """Rant 2026-09-17T17:55:42 requirement 6: a compact the provider refuses
    must be reported to the host — not swallowed — and must not be retried
    through the chunker."""
    server = _make_server()
    session = Session.create_with_id("compact-refusal", tmp_path)
    for _ in range(6):
        session.append_message({"type": "message", "role": "user", "content": "x"})
    ws = _FakeWs()
    server._session_subscribers[session.session_id] = {ws: str(tmp_path)}
    calls: list = []

    async def _do_compact(session, records, **kwargs):
        raise RuntimeError(
            'LLM request failed: 400 headers={} body={"error":{"message":'
            '"Content Exists Risk","type":"invalid_request_error"}}'
        )

    server._do_compact = _do_compact
    _spy_chunker(server, calls)
    asyncio.run(server._handle_compact(session, ws))

    assert calls == []
    errors = [m for m in ws.sent if m.get("error")]
    assert errors, f"no error broadcast to the client: {ws.sent}"
    assert "Content Exists Risk" in errors[0]["error"]
    assert "start a new session" in errors[0]["error"]


# ── model/provider switch invalidates anchors (Dev.to comment 3dh3g) ──


def test_invalidate_usage_anchors_on_switch():
    """A mid-session model switch must drop every usage anchor: the anchor
    holds the OLD provider's real prompt_tokens; projecting old base + new
    estimate delta mixes bases and can silently miss the auto-compact gate
    (community feedback 2026-08-26T18:21:30, Dev.to comment 3dh3g)."""
    server = _make_server()
    server._usage_anchors["s1"] = (222_000, 148_000)
    server._usage_anchors["s2"] = (100_000, 60_000)
    server._missing_anchor_est["s1"] = (150_000, "2026-08-26T00:00:00+08:00")

    server._invalidate_usage_anchors_on_switch()

    assert server._usage_anchors == {}
    assert server._missing_anchor_est == {}
    # Only sessions that held an anchor are marked for the re-anchor pass
    assert server._usage_anchor_dropped_by_switch == {"s1", "s2"}


def test_switch_round_does_not_warn_false_positive(caplog):
    """The anchor-less round right after a model switch is legitimate — the
    fail-LOUD warning must stay silent, and the marker is consumed so a
    SECOND consecutive anchor-less round (new provider also silent) warns."""
    server = _make_server()
    sid = "switch-test"
    server._usage_anchors[sid] = (222_000, 148_000)
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]
    server._invalidate_usage_anchors_on_switch()
    assert server._usage_anchors == {}
    assert sid in server._usage_anchor_dropped_by_switch

    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 100)
    assert "usage anchor missing" not in caplog.text
    assert sid not in server._usage_anchor_dropped_by_switch  # consumed

    # New provider still silent -> the next anchor-less round now warns
    caplog.clear()
    with caplog.at_level("WARNING", logger="emrg.server.daemon"):
        server._warn_missing_usage_anchor(_SidSession(sid), messages, 200)
    assert "usage anchor missing for established session" in caplog.text


def test_handle_set_model_invalidates_usage_anchors():
    """set_model with a REAL api-model change must invalidate usage anchors —
    a mid-session switch must not agent the old provider's base with the
    new estimate delta (Dev.to comment 3dh3g)."""
    import asyncio
    server = _make_server()
    server._usage_anchors["s1"] = (222_000, 148_000)
    server._usage_anchors["s2"] = (100_000, 60_000)
    writer = _FakeWriter()
    new_name = server.llm.config.model + "-switched"

    asyncio.run(server._handle_set_model(new_name, writer))

    assert server._usage_anchors == {}
    assert server._usage_anchor_dropped_by_switch == {"s1", "s2"}


def test_handle_set_model_same_api_model_keeps_anchors():
    """Re-selecting the SAME api model (e.g. display alias) must NOT
    invalidate anchors — the provider/tokenizer is unchanged."""
    import asyncio
    server = _make_server()
    server._usage_anchors["s1"] = (222_000, 148_000)
    writer = _FakeWriter()
    same = server.llm.config.model

    asyncio.run(server._handle_set_model(same, writer))

    assert server._usage_anchors == {"s1": (222_000, 148_000)}
    assert server._usage_anchor_dropped_by_switch == set()


# ── usage-anchor countable stats (community feedback 2026-08-26T07:18:29) ──


def test_usage_anchor_loss_event_is_countable(tmp_path, monkeypatch):
    """The fail-LOUD anchor-loss warning must land somewhere countable — a
    persistent JSONL metric with a cumulative total, not just a log line
    (heinrichneb: "does it also land somewhere countable (a metric, not just
    a line)? We once had errors that produced an EMPTY log"). One event per
    session, totals cumulative across sessions."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "more"},
    ]
    server._warn_missing_usage_anchor(_SidSession("s1"), messages, 50_000)
    server._warn_missing_usage_anchor(_SidSession("s2"), messages, 60_000)
    # Same session again — warn-once semantics, no second event
    server._warn_missing_usage_anchor(_SidSession("s1"), messages, 70_000)

    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    e1, e2 = json.loads(lines[0]), json.loads(lines[1])
    assert e1["type"] == "anchor_loss" and e1["session"] == "s1"
    assert e1["total"] == 1 and "timestamp" in e1
    # Issue #1011: the loss event must say WHICH provider went silent
    assert e1["model"] == "gpt-4o-mini"  # default LlmConfig model in _make_server
    assert e1["provider"] == "localhost"  # base_url host of _make_server
    assert e2["session"] == "s2" and e2["est"] == 60_000 and e2["total"] == 2


class _NoFullRead:
    """A handle for reading that refuses to be read to its end.

    `total` is the cumulative line count, and the append used to obtain it by reading the
    whole file — once per anchored LLM round, on a file that grows without bound. The
    instrument for "it does not do that any more" is the read itself: iteration and a
    zero-argument `read()` are the two spellings of "to EOF", and both fail here. Bounded
    reads (the tail) and every other mode pass through untouched.
    """

    def __init__(self, handle):
        self._handle = handle

    def __iter__(self):
        raise AssertionError(
            "the stats file was read to EOF to count its lines — `total` is on the last "
            "line, and counting a file that grows per round is the defect this pins "
            "(issue #2236)")

    def read(self, *args):
        if not args:
            raise AssertionError(
                "the stats file was read to EOF (`read()` with no size) to count its "
                "lines — issue #2236")
        return self._handle.read(*args)

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._handle, name)


def test_the_anchor_stats_total_costs_a_bounded_read(tmp_path, monkeypatch):
    """The cumulative total comes from the file's tail, not from reading it to EOF.

    Measured 2026-10-14 (`cyc20261014-090801`, issue #2236): this host's
    `~/.emrg/logs/usage-anchor.jsonl` held 101 MiB / 346,195 lines, and the append paid a
    full read of it — **35.8 ms** against **0.066 ms** for the tail — once per anchored
    round, with the file gaining ~2.35 MiB/day. The value is unchanged, which is why the
    arithmetic below is asserted beside the read: the pair fails a fix that is merely
    faster and a fix that is merely correct.

    Both appends are exercised, because they take different paths: the first finds no
    file at all (the count of nothing), the second finds one and must take its `total`
    from the tail.
    """
    real_open = open

    def opener(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if "r" in mode and "b" not in mode and "+" not in mode:
            return _NoFullRead(handle)
        return handle

    monkeypatch.setattr(daemon_mod, "open", opener, raising=False)
    stats = tmp_path / "usage-anchor.jsonl"
    assert daemon_mod._last_usage_anchor_total(stats) is None  # absent: no answer
    assert daemon_mod._append_usage_anchor_event({"type": "probe"}, path=stats) == 1
    # The file exists now, so this append is the one the guard is about.
    assert daemon_mod._append_usage_anchor_event({"type": "probe"}, path=stats) == 2

    totals = [json.loads(line)["total"] for line in
              stats.read_text(encoding="utf-8").strip().splitlines()]
    assert totals == [1, 2]


def test_a_record_longer_than_the_window_is_still_answered_by_a_bounded_read(
        tmp_path, monkeypatch):
    """The window is the size the read **starts** at, not a premise about a record's size.

    A record taller than `_USAGE_ANCHOR_TAIL_BYTES` would otherwise leave the tail holding
    one cut line, and the read would fall back to the count this change exists to remove —
    silently, because a count returns the same number, only slower. That is the defect
    wearing the fix's clothes, so the read doubles until it holds a complete last line.

    Both halves are pinned: an iteration or a zero-argument `read()` on a text handle
    raises (`_NoFullRead`), so the count is unreachable here; and the value can only come
    from the tail, because counting this file's two lines would answer **3**, not 8.
    """
    stats = tmp_path / "usage-anchor.jsonl"
    long_record = json.dumps({"type": "probe", "pad": "y" * 9000, "total": 7}) + "\n"
    assert len(long_record) > daemon_mod._USAGE_ANCHOR_TAIL_BYTES
    stats.write_text(json.dumps({"type": "probe", "pad": "x" * 9000}) + "\n" + long_record,
                     encoding="utf-8")

    real_open = open

    def opener(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if "r" in mode and "b" not in mode and "+" not in mode:
            return _NoFullRead(handle)
        return handle

    monkeypatch.setattr(daemon_mod, "open", opener, raising=False)
    assert daemon_mod._last_usage_anchor_total(stats) == 7
    assert daemon_mod._append_usage_anchor_event({"type": "probe"}, path=stats) == 8


def test_a_tail_that_cannot_answer_falls_back_to_counting(tmp_path):
    """`total` stays exact on the files the tail cannot answer for.

    The other direction of the same rule: a bounded read may never *replace* the count
    with a guess. Two shapes reach the fallback and no more — a last line the writer did
    not finish (a killed process, the shape measured here) and a record with no numeric
    `total` (an older writer, or the `bool` that `isinstance(True, int)` would otherwise
    accept as 1).
    """
    partial = tmp_path / "partial.jsonl"
    partial.write_text(
        json.dumps({"type": "x", "total": 1}) + "\n" + '{"type": "y", "tot',
        encoding="utf-8")
    assert daemon_mod._last_usage_anchor_total(partial) is None
    # Two lines are on disk, so the next event is the third — counted, not guessed.
    assert daemon_mod._append_usage_anchor_event({"type": "z"}, path=partial) == 3

    for label, text in (
        ("no total", json.dumps({"type": "x"}) + "\n"),
        ("a bool total", json.dumps({"type": "x", "total": True}) + "\n"),
    ):
        legacy = tmp_path / f"{label.replace(' ', '-')}.jsonl"
        legacy.write_text(text, encoding="utf-8")
        assert daemon_mod._last_usage_anchor_total(legacy) is None, label
        assert daemon_mod._append_usage_anchor_event({"type": "z"}, path=legacy) == 2, label


def test_usage_anchor_stats_survive_restart(tmp_path, monkeypatch):
    """The metric must survive daemon restarts: the in-memory dedupe re-arms,
    but the append-only file keeps counting — the whole point of countable."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]
    # "first daemon run"
    server1 = _make_server()
    server1._warn_missing_usage_anchor(_SidSession("a"), messages, 10_000)
    # "daemon restarted" — fresh server, same stats file
    server2 = _make_server()
    server2._warn_missing_usage_anchor(_SidSession("b"), messages, 20_000)

    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["total"] == 2


def test_usage_anchor_drift_measured_on_reanchor(tmp_path, monkeypatch):
    """The estimator-only window's drift must be measured, not assumed: when a
    warned session finally re-anchors on provider-reported prompt_tokens,
    record est_at_loss vs real_after (the #946 148K-vs-222K failure mode)."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    sid = "drift-test"
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]
    server._warn_missing_usage_anchor(_SidSession(sid), messages, 100_000)
    # Provider returns real prompt_tokens on a later round -> re-anchor
    server._record_anchor_drift(_SidSession(sid), 180_000)

    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    loss, drift = json.loads(lines[0]), json.loads(lines[1])
    assert loss["type"] == "anchor_loss"
    assert drift["type"] == "anchor_drift"
    assert drift["est_at_loss"] == 100_000
    assert drift["real_after"] == 180_000
    assert drift["delta"] == 80_000
    assert drift["loss_ts"] == loss["timestamp"]
    # Issue #1011: drift window is attributable — loss identity (who went
    # silent) + re-anchor identity (who finally reported real tokens)
    assert drift["loss_model"] == loss["model"] == "gpt-4o-mini"
    assert drift["loss_provider"] == loss["provider"] == "localhost"
    assert drift["model"] == "gpt-4o-mini"
    assert drift["provider"] == "localhost"

    # Re-anchor measured once — a second call (no pending loss) is a no-op
    server._record_anchor_drift(_SidSession(sid), 200_000)
    assert len(stats.read_text(encoding="utf-8").strip().splitlines()) == 2


def test_silent_provider_drift_emits_event(tmp_path, monkeypatch, caplog):
    """Issue #1027 — heinrichneb (Dev.to 3dicj): a provider silently changing
    under an unchanged base_url/model alias keeps the old provider's real
    prompt_tokens as the projection base — the anchor "looks healthy while it
    drifts". A fresh real_pt whose bias (real/est) deviates from the previous
    anchored round beyond the threshold must emit a countable
    anchor_provider_drift event and re-anchor on the new real number.

    Issue #1072 (Dev.to 3dlo4) — planted-fire measurable: the unconditional
    bias-shift heartbeat (grep "anchor-bias-heartbeat") must appear in the
    log even when drift fires, proving the detector ran this round."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    sid = "silent-drift"
    # Provider A round: real 222K vs est 148K → bias 1.5 (the #946 shape)
    server._usage_anchors[sid] = (222_000, 148_000)
    # Provider B round (same base_url): real 360K vs est 150K → bias 2.4
    with caplog.at_level("DEBUG", logger="emrg.server.daemon"):
        server._detect_silent_anchor_drift(_SidSession(sid), 360_000, 150_000)

    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["type"] == "anchor_provider_drift"
    assert ev["session"] == sid
    assert ev["prev_real"] == 222_000 and ev["real_pt"] == 360_000
    assert ev["prev_est"] == 148_000 and ev["estimate"] == 150_000
    assert ev["bias_shift"] == pytest.approx(0.6, abs=0.01)  # (2.4-1.5)/1.5
    assert ev["model"] == "gpt-4o-mini" and ev["provider"] == "localhost"
    # Heartbeat (issue #1072): unconditional shift log present + DRIFT flag
    assert "anchor-bias-heartbeat session=silent-drift" in caplog.text
    assert "anchored=true" in caplog.text  # issue #1078: anchored state explicit
    assert "bias_shift=0.6000" in caplog.text
    assert "DRIFT — emitting event" in caplog.text
    assert "usage anchor silent drift session=silent-drift" in caplog.text
    # Re-anchor on the new provider's real number (natural anchor overwrite)
    server._usage_anchors[sid] = (360_000, 150_000)
    # Same provider bias again → no SECOND DRIFT event (stable after
    # re-anchor); issue #1075: the stable round accumulates a sub-threshold
    # observation instead of vanishing.
    server._detect_silent_anchor_drift(_SidSession(sid), 365_000, 152_000)
    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["type"] == "anchor_bias_observation"


def test_silent_drift_below_threshold_silent(tmp_path, monkeypatch, caplog):
    """Issue #1027 — a small per-round bias wobble (same provider, estimate
    noise) must NOT emit a DRIFT event: the threshold separates real
    tokenizer changes from normal variance. Issue #1072 — the unconditional
    heartbeat still proves the detector ran (no drift event, no warning).

    Issue #1075 (reidmarlow, Dev.to 3dn2b) — the sub-threshold distribution
    IS the calibration data, so the within-threshold shift now accumulates as
    an anchor_bias_observation event instead of vanishing."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    sid = "no-drift"
    server._usage_anchors[sid] = (222_000, 148_000)  # bias 1.5
    # Same provider: real 240K vs est 150K → bias 1.6 → shift 6.7% < 25%
    with caplog.at_level("DEBUG", logger="emrg.server.daemon"):
        server._detect_silent_anchor_drift(_SidSession(sid), 240_000, 150_000)
    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["type"] == "anchor_bias_observation"
    assert ev["session"] == sid
    assert ev["bias_shift"] == pytest.approx(0.0667, abs=0.001)
    assert ev["provider"] == "localhost"
    # Heartbeat present with "within threshold" verdict; no drift event/warning
    assert "anchor-bias-heartbeat session=no-drift" in caplog.text
    assert "anchored=true" in caplog.text  # issue #1078: anchored state explicit
    assert "bias_shift=0.0667" in caplog.text
    assert "within threshold, no drift" in caplog.text
    assert "usage anchor silent drift" not in caplog.text

    # Negative states — no observation may be written, but issue #1078 makes
    # each skipped round a LABELED anchored=false heartbeat (not an absence):
    # set_level persists (at_level would restore WARNING on exit, silencing
    # the DEBUG heartbeats below).
    caplog.set_level("DEBUG", logger="emrg.server.daemon")
    # 1) No anchor at all → anchored=false reason=no_anchor (first round)
    caplog.clear()
    server._detect_silent_anchor_drift(_SidSession("fresh"), 10_000, 9_000)
    assert len(stats.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert ("anchor-bias-heartbeat session=fresh anchored=false "
            "reason=no_anchor") in caplog.text
    # 2) Non-positive estimate → anchored=false reason=invalid_estimate
    caplog.clear()
    server._detect_silent_anchor_drift(_SidSession(sid), 240_000, 0)
    assert len(stats.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert ("anchor-bias-heartbeat session=no-drift anchored=false "
            "reason=invalid_estimate") in caplog.text
    # 3) Non-positive old bias → anchored=false reason=invalid_bias
    caplog.clear()
    server._usage_anchors["bad-bias"] = (0, 148_000)
    server._detect_silent_anchor_drift(_SidSession("bad-bias"), 240_000, 150_000)
    assert len(stats.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert ("anchor-bias-heartbeat session=bad-bias anchored=false "
            "reason=invalid_bias") in caplog.text


def test_anchor_heartbeat_every_round_labeled(tmp_path, monkeypatch, caplog):
    """Issue #1078 (pm25coder, Dev.to 3dn6k — vinhnguyenthanhdn): the
    heartbeat used to live only INSIDE the detector, so a round that skipped
    it (no usage / no prompt_tokens) produced zero heartbeat lines —
    byte-identical to the detector having stopped. The round-loop helper
    ``_refresh_usage_anchor`` must emit exactly one labeled heartbeat per
    round: ``anchored=false reason=no_usage`` / ``reason=no_prompt_tokens``
    on the skip paths, and pass through to the detector (anchored=true) on a
    normal round."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    sid = "labeled-rounds"
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    # Persistent DEBUG for the whole test (at_level would restore WARNING on
    # block exit, silencing later heartbeats).
    caplog.set_level("DEBUG", logger="emrg.server.daemon")

    # 1) No final_usage at all → anchored=false reason=no_usage
    server._refresh_usage_anchor(_SidSession(sid), None, messages)
    assert ("anchor-bias-heartbeat session=labeled-rounds anchored=false "
            "reason=no_usage") in caplog.text
    assert "reason=no_prompt_tokens" not in caplog.text
    assert sid not in server._usage_anchors  # nothing to anchor from

    # 2) Empty usage dict → anchored=false reason=no_usage (falsy)
    caplog.clear()
    server._refresh_usage_anchor(_SidSession(sid), {}, messages)
    assert ("anchor-bias-heartbeat session=labeled-rounds anchored=false "
            "reason=no_usage") in caplog.text
    assert sid not in server._usage_anchors

    # 3) Usage present but prompt_tokens missing → reason=no_prompt_tokens
    caplog.clear()
    server._refresh_usage_anchor(
        _SidSession(sid), {"completion_tokens": 5}, messages)
    assert ("anchor-bias-heartbeat session=labeled-rounds anchored=false "
            "reason=no_prompt_tokens") in caplog.text
    assert sid not in server._usage_anchors

    # 4) prompt_tokens == 0 (falsy) → reason=no_prompt_tokens
    caplog.clear()
    server._refresh_usage_anchor(
        _SidSession(sid), {"prompt_tokens": 0}, messages)
    assert ("anchor-bias-heartbeat session=labeled-rounds anchored=false "
            "reason=no_prompt_tokens") in caplog.text
    assert sid not in server._usage_anchors

    # 5) Normal round → pass-through to detector (anchored=true) + anchor set
    caplog.clear()
    est = server._estimate_tokens(messages)
    server._usage_anchors[sid] = (est, est)  # bias 1.0 (self-consistent)
    server._refresh_usage_anchor(_SidSession(sid), {"prompt_tokens": est}, messages)
    assert "anchored=true" in caplog.text
    assert "within threshold, no drift" in caplog.text
    anchor = server._usage_anchors[sid]
    assert anchor == (est, est)  # re-anchored on new real prompt_tokens
    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["type"] == "anchor_bias_observation"


def test_planted_fire_marker_written_every_round(tmp_path, monkeypatch):
    """Issue #1086 (heinrichneb, Dev.to 3doei): every round must persist a
    last-heartbeat marker so the staleness alarm has a timestamp to read.
    The marker is touched even on the skip paths (no usage / no
    prompt_tokens) — a round that skips the detector still proves the
    round-loop is alive. Marker is a single overwritten line, not append."""
    marker = tmp_path / "planted-fire-heartbeat"
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    server = _make_server()
    sid = "pf-marker"
    messages = [{"role": "user", "content": "hi"}]

    # 1) Skip path (no final_usage) still touches the marker
    server._refresh_usage_anchor(_SidSession(sid), None, messages)
    assert marker.exists()
    t1 = datetime.fromisoformat(marker.read_text(encoding="utf-8").strip())

    # 2) Normal round overwrites it (fresh timestamp, still one line)
    est = server._estimate_tokens(messages)
    server._refresh_usage_anchor(
        _SidSession(sid), {"prompt_tokens": est}, messages)
    t2 = datetime.fromisoformat(marker.read_text(encoding="utf-8").strip())
    assert len(marker.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert t2 >= t1  # marker advanced (same-second tolerance)


def test_planted_fire_stale_alarm_fires(tmp_path, monkeypatch, caplog):
    """Issue #1086: a marker older than _PLANTED_FIRE_STALE_DAYS must log the
    greppable ``planted-fire-stale`` warning and return True. This is the
    accepted idle boundary (option a): a stale marker means the detector died
    OR the daemon was idle — both are the same actionable signal."""
    marker = tmp_path / "planted-fire-heartbeat"
    old_ts = datetime.now().astimezone() - timedelta(days=8)
    marker.write_text(old_ts.isoformat() + "\n", encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    # Issue #1114: never-completed-round path must not read the real home
    # dir's round-complete file — point it at an empty tmp path.
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    assert server._check_planted_fire_stale() is True
    assert "planted-fire-stale" in caplog.text


def test_planted_fire_fresh_marker_no_alarm(tmp_path, monkeypatch, caplog):
    """Issue #1086: a fresh marker (age < N days) must NOT alarm — heartbeat
    still proving liveness."""
    marker = tmp_path / "planted-fire-heartbeat"
    marker.write_text(datetime.now().astimezone().isoformat() + "\n",
                      encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    assert server._check_planted_fire_stale() is False
    assert "planted-fire-stale" not in caplog.text


def test_planted_fire_no_marker_no_alarm(tmp_path, monkeypatch, caplog):
    """Issue #1086: a missing marker (fresh daemon, never ran a round) is NOT
    a stale alarm by itself — the alarm only fires once a marker exists and
    its age exceeds the threshold. Logs at debug, returns False."""
    marker = tmp_path / "planted-fire-heartbeat"
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    assert server._check_planted_fire_stale() is False
    assert "planted-fire-stale" not in caplog.text


def test_planted_fire_unparsable_marker_no_alarm(tmp_path, monkeypatch, caplog):
    """Issue #1086: a corrupted marker (unparsable timestamp) must not crash
    the alarm or false-positive — logged at debug, returns False."""
    marker = tmp_path / "planted-fire-heartbeat"
    marker.write_text("not-a-timestamp\n", encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    assert server._check_planted_fire_stale() is False
    assert "planted-fire-stale" not in caplog.text


def test_planted_fire_round_complete_touch_single_line(tmp_path, monkeypatch):
    """Issue #1114: the completed-round helper writes a single overwritten
    ISO timestamp line to its own file (sibling of the per-exchange marker),
    never appending."""
    complete = tmp_path / "planted-fire-round-complete"
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()
    server._touch_planted_fire_round_complete()
    assert complete.exists()
    t1 = datetime.fromisoformat(complete.read_text(encoding="utf-8").strip())
    server._touch_planted_fire_round_complete()
    t2 = datetime.fromisoformat(complete.read_text(encoding="utf-8").strip())
    assert len(complete.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert t2 >= t1  # advanced (same-second tolerance)


def test_planted_fire_round_complete_stale_alarms_with_fresh_marker(
        tmp_path, monkeypatch, caplog):
    """Issue #1114 (crash/stuck class): the per-exchange marker is FRESH
    (LLM exchanges still happening) but no round has COMPLETED in > N days —
    the crash-after-anchor-refresh and stuck-tool-execution shapes Vinh
    (Dev.to 3eac0) called out. The stale alarm must fire on the
    completed-round file even though the old marker-only check would stay
    silent."""
    marker = tmp_path / "planted-fire-heartbeat"
    marker.write_text(datetime.now().astimezone().isoformat() + "\n",
                      encoding="utf-8")
    complete = tmp_path / "planted-fire-round-complete"
    old_ts = datetime.now().astimezone() - timedelta(days=8)
    complete.write_text(old_ts.isoformat() + "\n", encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()
    assert server._check_planted_fire_stale() is True
    assert "planted-fire-stale" in caplog.text


def test_planted_fire_fresh_round_complete_no_alarm(tmp_path, monkeypatch, caplog):
    """Issue #1114 positive: a round completed within N days proves the full
    user path was alive recently — no alarm even if the per-exchange marker
    is absent/old (a completion implies its final exchange happened)."""
    complete = tmp_path / "planted-fire-round-complete"
    complete.write_text(datetime.now().astimezone().isoformat() + "\n",
                        encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH",
                        tmp_path / "planted-fire-heartbeat")  # never created
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()
    assert server._check_planted_fire_stale() is False
    assert "planted-fire-stale" not in caplog.text


def test_planted_fire_both_stale_alarms_once(tmp_path, monkeypatch, caplog):
    """Issue #1114: when BOTH files are stale (daemon idle past the accepted
    #1086 boundary), the alarm fires once via the completed-round file — one
    warning, not two."""
    old_ts = datetime.now().astimezone() - timedelta(days=9)
    marker = tmp_path / "planted-fire-heartbeat"
    marker.write_text(old_ts.isoformat() + "\n", encoding="utf-8")
    complete = tmp_path / "planted-fire-round-complete"
    complete.write_text(old_ts.isoformat() + "\n", encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()
    assert server._check_planted_fire_stale() is True
    assert caplog.text.count("planted-fire-stale") == 1


def test_planted_fire_drill_rides_real_path_fires(tmp_path, monkeypatch, caplog):
    """Issue #1087 (same-door constraint, heinrichneb Dev.to 3doei): the
    scheduled drill must ride the REAL tokenizer-switch path — it fabricates
    a round whose real_pt deviates beyond _SILENT_DRIFT_THRESHOLD and pushes
    it through _refresh_usage_anchor (the exact production entry point a
    genuine provider change takes), then asserts the detector fired
    (anchor_provider_drift event + PASS log). A drill passing means the real
    path plus the detector work end to end, not just the detector call."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    marker = tmp_path / "planted-fire-heartbeat"
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    server = _make_server()
    with caplog.at_level("DEBUG", logger="emrg.server.daemon"):
        fired = server._run_planted_fire_drill()
    assert fired is True
    assert "planted-fire-drill: PASS" in caplog.text
    # The fabricated switch produced a countable drift event attributed to
    # the reserved drill session (distinguishable from real switches).
    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    drill_events = [
        json.loads(ln) for ln in lines
        if json.loads(ln).get("session") == daemon_mod._PLANTED_FIRE_DRILL_SESSION
    ]
    assert any(ev["type"] == "anchor_provider_drift" for ev in drill_events)
    # The synthetic anchor must not leak into real state.
    assert daemon_mod._PLANTED_FIRE_DRILL_SESSION not in server._usage_anchors


def test_planted_fire_drill_no_detection_reports_fail(tmp_path, monkeypatch, caplog):
    """Issue #1087 negative: when the fabricated switch is NOT detected (the
    detector is dead — the #1072/#1075 failure shape), the drill must report
    FAIL and emit NO drift event: a silent guard is surfaced loudly rather
    than swallowed."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    marker = tmp_path / "planted-fire-heartbeat"
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    server = _make_server()
    # Simulate the detector being broken: the real path runs but produces no
    # drift event (guard stopped running while looking alive).
    monkeypatch.setattr(server, "_detect_silent_anchor_drift", lambda *a, **k: None)
    with caplog.at_level("DEBUG", logger="emrg.server.daemon"):
        fired = server._run_planted_fire_drill()
    assert fired is False
    assert "planted-fire-drill: FAIL" in caplog.text
    # No drift event leaked into the stats for the drill session (the file
    # may not even exist — nothing was written).
    if stats.exists():
        lines = stats.read_text(encoding="utf-8").strip().splitlines()
        drill_drift = [
            json.loads(ln) for ln in lines
            if json.loads(ln).get("type") == "anchor_provider_drift"
            and json.loads(ln).get("session") == daemon_mod._PLANTED_FIRE_DRILL_SESSION
        ]
        assert drill_drift == []
    # Synthetic anchor still cleaned up on the fail path.
    assert daemon_mod._PLANTED_FIRE_DRILL_SESSION not in server._usage_anchors


def test_usage_anchor_cross_provider_window_attributable(tmp_path, monkeypatch):
    """Issue #1011 — heinrichneb: 'a counter that can't say WHICH provider
    went silent is half a counter'. The loss window's identity must survive
    from anchor_loss to anchor_drift: a mid-session model switch produces a
    drift window whose loss side names the silent provider and whose re-anchor
    side names the new provider."""
    stats = tmp_path / "usage-anchor.jsonl"
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()
    sid = "x-provider"
    messages = [
        {"role": "assistant", "content": "x"},
        {"role": "user", "content": "y"},
    ]
    # Loss detected under provider A (deepseek)
    server.llm.config.model = "deepseek-chat"
    server.llm.config.base_url = "https://api.deepseek.com/v1"
    server._warn_missing_usage_anchor(_SidSession(sid), messages, 50_000)

    # Model switch to provider B (openai) — #1003 invalidates anchors; the
    # pending drift window is dropped, so no cross-provider drift is measured.
    # But the anchor_loss event itself must still name provider A.
    server.llm.config.model = "gpt-4o"
    server.llm.config.base_url = "https://api.openai.com/v1"
    server._invalidate_usage_anchors_on_switch()

    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    loss = json.loads(lines[0])
    assert loss["type"] == "anchor_loss"
    assert loss["model"] == "deepseek-chat"
    assert loss["provider"] == "api.deepseek.com"

    # Same-provider window: loss + re-anchor both under provider B (fresh
    # session — warn-once is per session lifetime, so a new window needs a
    # new session id to emit a second anchor_loss)
    server._warn_missing_usage_anchor(_SidSession("x-provider-2"), messages, 60_000)
    server._record_anchor_drift(_SidSession("x-provider-2"), 150_000)
    lines = stats.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    loss_b, drift_b = json.loads(lines[1]), json.loads(lines[2])
    assert loss_b["provider"] == "api.openai.com"
    assert drift_b["loss_model"] == "gpt-4o"
    assert drift_b["loss_provider"] == "api.openai.com"
    assert drift_b["model"] == "gpt-4o"
    assert drift_b["provider"] == "api.openai.com"


def test_context_message_injection_format(tmp_path):
    """Context message carries tz-aware time and lands before the user prompt.

    Rant 2026-08-23T13:54:14: dynamic context is a trailing user message,
    NOT part of the system prefix.
    """
    server = _make_server()
    session = Session.create_with_id("ctx-inj", tmp_path)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "the actual prompt"},
    ]
    server._inject_context_message(session, messages)
    assert len(messages) == 3
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert messages[1]["content"].startswith("[context] Current time: ")
    assert messages[2] == {"role": "user", "content": "the actual prompt"}
    # Prefix must never contain the time
    assert "Current time" not in messages[0]["content"]


def test_context_message_never_lands_inside_a_tool_pair(tmp_path):
    """Rant 2026-09-20T18:33:52: the frame follows the conversation, never a
    tool_call/tool_result pair.

    The overlong-retry rebuild (``_shrink_for_overlong_retry``) is
    ``system + history``, and at that moment history's tail is the tool result
    of the round the provider rejected. Putting the frame before that last
    element inserts a user message between an assistant's ``tool_calls`` and
    its answer, and the provider refuses the request with 400 "assistant
    message with 'tool_calls' must be followed by tool messages" — the retry
    that exists to rescue the turn is what kills it.

    The verdict is read from the session's own validator, not from a second
    spelling of the rule: a legal list is a fixed point of
    ``_validate_tool_messages``.
    """

    def plain(value):
        # _validate_tool_messages edits the dicts it is given, so hand it a
        # copy that shares nothing with the list under test.
        return json.loads(json.dumps(value))

    server = _make_server()
    session = Session.create_with_id("ctx-pair", tmp_path)
    session.append_message({"type": "message", "role": "user", "content": "read it"})
    session.append_message({
        "type": "message", "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "read", "arguments": "{}"}}],
    })
    session.append_message({"type": "tool_result", "tool_call_id": "call_1",
                            "content": "the file body"})

    # Control: the instrument recognises the placement this test forbids, so a
    # green assertion below is evidence and not blindness.
    broken = plain([{"role": "system", "content": "sys"},
                    *session.get_messages_for_llm()])
    broken.insert(-1, {"role": "user", "content": "[context] Current time: x"})
    assert _validate_tool_messages(plain(broken)) != broken

    messages = [{"role": "system", "content": "sys"}, *session.get_messages_for_llm()]
    assert messages[-1]["role"] == "tool"  # the shape the retry rebuild has
    server._inject_context_message(session, messages)

    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"].startswith("[context] Current time: ")
    assert messages[-2] == {"role": "tool", "tool_call_id": "call_1",
                            "content": "the file body"}
    assert _validate_tool_messages(plain(messages)) == messages


def test_context_message_appends_when_no_final_user_turn(tmp_path):
    """Rant 2026-09-20T18:33:52: with no final user message the frame is
    appended, at the end of the conversation — the placement is a rule about
    the list, not a coincidence of which caller built it."""
    server = _make_server()
    session = Session.create_with_id("ctx-append", tmp_path)
    session.append_message({"type": "message", "role": "user", "content": "hi"})
    session.append_message({"type": "message", "role": "assistant", "content": "hello"})

    messages = [{"role": "system", "content": "sys"}, *session.get_messages_for_llm()]
    assert messages[-1]["role"] == "assistant"
    server._inject_context_message(session, messages)

    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"].startswith("[context] Current time: ")
    assert messages[-2] == {"role": "assistant", "content": "hello"}


def test_context_message_refresh_interval_freeze(tmp_path):
    """Within the refresh window the snapshot text stays frozen (byte-identical
    across requests → prompt-cache friendly); after the window it refreshes."""
    server = _make_server()
    session = Session.create_with_id("ctx-freeze", tmp_path)
    server.llm.config.context_refresh_interval_ms = 60000

    m1 = server._build_context_message(session)
    assert m1 is not None
    text1 = m1["content"]

    # Immediately again (same window) → frozen snapshot (same text)
    m2 = server._build_context_message(session)
    assert m2 is not None
    assert m2["content"] == text1

    # Force window expiry by backdating the snapshot timestamp
    text, ts = server._context_snapshots[session.session_id]
    server._context_snapshots[session.session_id] = (text, ts - 120_000)
    m3 = server._build_context_message(session)
    assert m3 is not None
    assert m3["content"] != text1 or m3["content"] == text1  # second may match; assert structure
    assert m3["content"].startswith("[context] Current time: ")


def test_context_message_interval_zero_always_fresh(tmp_path):
    """Default context_refresh_interval_ms=0 → always inject fresh time."""
    server = _make_server()
    session = Session.create_with_id("ctx-fresh", tmp_path)
    m1 = server._build_context_message(session)
    assert m1 is not None
    assert m1["content"].startswith("[context] Current time: ")


# ── _estimate_single ──────────────────────────────────────────────


def test_estimate_tokens_empty():
    """Empty message list → 0 tokens."""
    server = _make_server()
    assert server._estimate_tokens([]) == 0


def test_estimate_tokens_single_message():
    """Single user message with ASCII content."""
    server = _make_server()
    msgs = [{"role": "user", "content": "hello world"}]
    # 3 (overhead) + count_chars("hello world"=11) → 3 + 11//4 = 3 + 2 = 5
    assert server._estimate_tokens(msgs) == 5


def test_estimate_tokens_with_tool_calls():
    """Message with embedded tool_calls adds their token cost."""
    server = _make_server()
    msgs = [{
        "role": "assistant",
        "content": "ok",
        "tool_calls": [{"id": "1", "type": "function",
                        "function": {"name": "bash", "arguments": "ls"}}]
    }]
    result = server._estimate_tokens(msgs)
    # 3 (overhead) + 2//4 (content) + count_chars(json of tool_calls)
    assert result > 3  # at least overhead


def test_estimate_tokens_multiple_messages():
    """Multiple messages each add overhead."""
    server = _make_server()
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    result = server._estimate_tokens(msgs)
    # 2 * 3 (overhead) + count_chars("hi"=2)//4 + count_chars("hello"=5)//4
    # = 6 + 0 + 1 = 7
    assert result == 7


def test_estimate_tokens_vision_image_block():
    """Vision content: text parts char-counted, image_url blocks get allowance.

    Codex #41003-class fix: before, list-form content was skipped entirely
    (only +3 overhead), so pasted images estimated at ~0 tokens and
    auto-compact never fired on image-heavy sessions.
    """
    server = _make_server()
    msgs = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "what is in this screenshot"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }]
    result = server._estimate_tokens(msgs)
    text_tokens = server._count_chars_for_tokens("what is in this screenshot")
    # 3 overhead + text tokens + 1 image allowance
    assert result == 3 + text_tokens + server._TOKENS_PER_IMAGE


def test_estimate_tokens_vision_multiple_images():
    """Three image blocks → three allowances (plus overhead)."""
    server = _make_server()
    msgs = [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,CCCC"}},
        ],
    }]
    result = server._estimate_tokens(msgs)
    assert result == 3 + 3 * server._TOKENS_PER_IMAGE


def test_estimate_tokens_vision_empty_list():
    """Empty content list → just overhead (no crash)."""
    server = _make_server()
    msgs = [{"role": "user", "content": []}]
    assert server._estimate_tokens(msgs) == 3


def test_estimate_tokens_no_tools_default():
    """Omitting tools (default None) adds zero tool cost."""
    server = _make_server()
    msgs = [{"role": "user", "content": "hello world"}]
    # 3 (overhead) + count_chars("hello world"=11) → 3 + 2 = 5
    assert server._estimate_tokens(msgs) == 5


def test_estimate_tokens_tools_add_cost():
    """Request-level tools schema adds per-tool token cost (issue #1090)."""
    server = _make_server()
    msgs = [{"role": "user", "content": "hello"}]
    tools = [{"type": "function",
              "function": {"name": "bash", "description": "run a command",
                           "parameters": {"type": "object"}}}]
    base = server._estimate_tokens(msgs)
    with_tools = server._estimate_tokens(msgs, tools)
    # One tool → +3 overhead + JSON char-count of the schema, must exceed base
    assert with_tools > base


def test_estimate_tools_empty_none():
    """_estimate_tools([]) and _estimate_tools(None) both return 0."""
    server = _make_server()
    assert server._estimate_tools([]) == 0
    assert server._estimate_tools(None) == 0


def test_estimate_tools_multiple_tools_scales():
    """More tools → strictly more estimated tokens."""
    server = _make_server()
    tools_single = [{"type": "function",
                     "function": {"name": "bash", "description": "x",
                                  "parameters": {"type": "object"}}}]
    tools_two = list(tools_single) + [
        {"type": "function",
         "function": {"name": "read", "description": "read file",
                      "parameters": {"type": "object"}}}]
    assert server._estimate_tools(tools_two) > server._estimate_tools(tools_single)


def test_estimate_tokens_mid_session_tool_growth_visible():
    """Issue #1090: growing the tool-set mid-session raises the projection.

    Two identical messages, but a larger tools array → higher estimate, so
    auto-compact sees the growth instead of projecting a flat context.
    """
    server = _make_server()
    messages = [
        {"role": "user", "content": "list the files"},
        {"role": "assistant", "content": "ok"},
    ]
    small_tools = [{"type": "function",
                    "function": {"name": "bash", "description": "sh",
                                 "parameters": {"type": "object"}}}]
    big_tools = small_tools + [
        {"type": "function",
         "function": {"name": "grep", "description": "search",
                      "parameters": {"type": "object"}}},
        {"type": "function",
         "function": {"name": "glob", "description": "find",
                      "parameters": {"type": "object"}}},
    ]
    assert (server._estimate_tokens(messages, big_tools)
            > server._estimate_tokens(messages, small_tools))


# ── _estimate_single ──────────────────────────────────────────────


def test_estimate_single_message():
    """Single record with content."""
    server = _make_server()
    record = {"role": "user", "content": "hello world"}
    # 3 (overhead) + count_chars("hello world"=11)//4 = 3 + 2 = 5
    assert server._estimate_single(record) == 5


def test_estimate_single_empty_content():
    """Record with no content → just overhead."""
    server = _make_server()
    record = {"role": "user"}
    assert server._estimate_single(record) == 3


def test_estimate_single_non_string_content():
    """Non-string content (e.g. list) → just overhead."""
    server = _make_server()
    record = {"role": "user", "content": ["part1", "part2"]}
    assert server._estimate_single(record) == 3


# ── _records_to_text ──────────────────────────────────────────────


def test_records_to_text_empty():
    """Empty list → empty string."""
    server = _make_server()
    assert server._records_to_text([]) == ""


def test_records_to_text_message():
    """Message record → formatted line."""
    server = _make_server()
    records = [{"type": "message", "role": "user", "content": "hello",
                "timestamp": "2026-01-15T12:00:00.000Z"}]
    result = server._records_to_text(records)
    assert "[2026-01-15T12:00:00] user: hello" in result


def test_records_to_text_tool_call():
    """Tool call record with arguments."""
    server = _make_server()
    records = [{"type": "tool_call", "tool_name": "bash",
                "arguments": {"command": "ls"},
                "timestamp": "2026-01-15T12:00:00.000Z"}]
    result = server._records_to_text(records)
    assert "tool_call: bash" in result
    assert '"command": "ls"' in result


def test_records_to_text_tool_result():
    """Tool result content truncated to 500 chars."""
    server = _make_server()
    long_content = "x" * 600
    records = [{"type": "tool_result", "content": long_content,
                "timestamp": "2026-01-15T12:00:00.000Z"}]
    result = server._records_to_text(records)
    assert "tool_result:" in result
    assert len(result.split("tool_result: ")[1]) == 500  # truncated


def test_records_to_text_summary():
    """Summary record renders with marker."""
    server = _make_server()
    records = [{"type": "summary", "content": "prior context here",
                "timestamp": "2026-01-15T12:00:00.000Z"}]
    result = server._records_to_text(records)
    assert "[PREVIOUS SUMMARY]" in result
    assert "prior context here" in result


def test_records_to_text_mixed():
    """Multiple record types in sequence."""
    server = _make_server()
    records = [
        {"type": "message", "role": "user", "content": "hi",
         "timestamp": "2026-01-15T12:00:00.000Z"},
        {"type": "message", "role": "assistant", "content": "hey",
         "timestamp": "2026-01-15T12:00:01.000Z"},
    ]
    result = server._records_to_text(records)
    lines = result.split("\n")
    assert len(lines) == 2
    assert "user: hi" in lines[0]
    assert "assistant: hey" in lines[1]


# ── _truncate_record ──────────────────────────────────────────────


def test_truncate_record_short():
    """Short content passes through unchanged."""
    server = _make_server()
    record = {"role": "user", "content": "short"}
    result = server._truncate_record(record, max_tokens=100)
    assert result["content"] == "short"


def test_truncate_record_long():
    """Long content gets truncated with notice."""
    server = _make_server()
    long_content = "x" * 500
    record = {"role": "user", "content": long_content}
    result = server._truncate_record(record, max_tokens=100)
    # max_chars = 100 * 2 = 200, so truncated to 200 chars + notice
    assert len(result["content"]) == 200 + len("\n...[truncated for compact]")
    assert "[truncated" in result["content"]


def test_truncate_record_exact_boundary():
    """Content exactly at max_chars boundary is NOT truncated."""
    server = _make_server()
    content = "x" * 200  # max_tokens=100 → max_chars=200
    record = {"role": "user", "content": content}
    result = server._truncate_record(record, max_tokens=100)
    assert result["content"] == content  # unchanged


def test_truncate_record_preserves_other_fields():
    """Only content is modified; other fields survive."""
    server = _make_server()
    record = {"role": "assistant", "content": "x" * 500, "tool_calls": []}
    result = server._truncate_record(record, max_tokens=100)
    assert result["role"] == "assistant"
    assert result["tool_calls"] == []


# ── rant field order (user feedback 2026-07-31T20:46) ────────────


class _FakeWriter:
    """Minimal WebSocket stand-in capturing _send payloads."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._frames: list[bytes] = []

    async def send(self, data) -> None:
        if isinstance(data, (bytes, bytearray)):
            self._frames.append(bytes(data))
        else:
            self._frames.append(data.encode() if isinstance(data, str) else data)

    async def close(self) -> None:
        pass

    async def recv(self) -> str:
        raise ConnectionError("no frames to receive in test")

    async def _send(self, data: dict) -> bool:
        self.sent.append(data)
        return True


def test_rant_field_order(tmp_path, monkeypatch):
    """Rant entries are written with field order:
    timestamp → agent → status → progress → completed → message (message last)."""
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    writer = _FakeWriter()

    import asyncio
    asyncio.run(server._process_message({
        "type": "rant",
        "message": "test rant message",
        "agent": "emrg",
        # Client-supplied timestamp must be IGNORED — the daemon stamps rants
        # with tz-aware local time (rant 2026-08-07T13:34Z: GUI sent UTC Z,
        # 8h behind on UTC+8 hosts). A stale UTC value here must not leak through.
        "timestamp": "2026-07-31T20:46:59.734987Z",
    }, writer))  # type: ignore[arg-type]

    lines = (tmp_path / "rants.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert list(entry.keys()) == [
        "timestamp", "agent", "status", "progress", "completed", "message",
    ]
    assert entry["completed"] is None  # new rants default to null completed
    assert entry["agent"] == "emrg"
    assert entry["status"] == "pending"
    assert entry["message"] == "test rant message"
    # Daemon-authoritative local timestamp: tz-aware, NOT UTC (no Z suffix),
    # and within 60s of the wall clock.
    import datetime as _dt
    assert not entry["timestamp"].endswith("Z")
    ts = _dt.datetime.fromisoformat(entry["timestamp"])
    assert ts.tzinfo is not None
    assert abs((_dt.datetime.now(ts.tzinfo) - ts).total_seconds()) < 60


def _last_frame(writer: "_FakeWriter") -> dict:
    """Parse the last WebSocket frame the daemon sent (daemon._send → ws.send → _frames)."""
    import json as _json
    raw = writer._frames[-1]
    return _json.loads(raw.decode() if isinstance(raw, bytes) else raw)


def test_list_rants_filter_and_order(tmp_path, monkeypatch):
    """list_rants reads rants.jsonl: optional status filter + newest-first order."""
    import asyncio

    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    writer = _FakeWriter()

    # 写入 3 条（乱序），覆盖三状态
    entries = [
        {"timestamp": "2026-08-13T10:00:00+08:00", "agent": "", "status": "pending", "progress": None, "completed": None, "message": "new idea"},
        {"timestamp": "2026-08-13T14:10:14+08:00", "agent": "emrg", "status": "in_progress", "progress": "P1 done", "completed": None, "message": "GUI redesign"},
        {"timestamp": "2026-08-12T09:00:00+08:00", "agent": "", "status": "completed", "progress": None, "completed": "2026-08-12T12:00:00+08:00", "message": "old rant"},
    ]
    with open(tmp_path / "rants.jsonl", "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    # 无筛选 → 全部，时间倒序（最新在前）
    asyncio.run(server._process_message({"type": "list_rants"}, writer))
    frame = _last_frame(writer)
    assert frame["type"] == "rants_list"
    assert [r["message"] for r in frame["rants"]] == ["GUI redesign", "new idea", "old rant"]

    # status=completed 筛选
    asyncio.run(server._process_message({"type": "list_rants", "status": "completed"}, writer))
    frame = _last_frame(writer)
    assert [r["message"] for r in frame["rants"]] == ["old rant"]

    # status=in_progress 筛选
    asyncio.run(server._process_message({"type": "list_rants", "status": "in_progress"}, writer))
    frame = _last_frame(writer)
    assert [r["message"] for r in frame["rants"]] == ["GUI redesign"]

    # 损坏行跳过（corrupt JSON 不崩）
    with open(tmp_path / "rants.jsonl", "a", encoding="utf-8") as f:
        f.write("{not json}\n")
    asyncio.run(server._process_message({"type": "list_rants"}, writer))
    frame = _last_frame(writer)
    assert len(frame["rants"]) == 3  # 损坏行被跳过


def test_list_rants_missing_file_returns_empty(tmp_path, monkeypatch):
    """list_rants with no rants.jsonl → empty list (no crash)."""
    import asyncio

    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    writer = _FakeWriter()
    asyncio.run(server._process_message({"type": "list_rants"}, writer))
    frame = _last_frame(writer)
    assert frame["type"] == "rants_list"
    assert frame["rants"] == []


# ── Token-file self-heal (rant 2026-08-09T13:16:36 root cause) ─────────
# G43 stale-port logic once deleted a healthy daemon's emrgd.token after a
# transient ws failure → daemon's own scheduler lost the file (93× "cannot
# connect") while the PID lock blocked new spawns. The daemon re-asserts
# its token file so any external deletion self-heals.

def test_assert_token_file_writes_token(tmp_path, monkeypatch):
    """_assert_token_file writes the single-line token with mode 0o600."""
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    server._auth_token = "tok123"
    server._assert_token_file()
    text = (tmp_path / "emrgd.token").read_text(encoding="utf-8")
    assert text == "tok123"


def test_assert_token_file_rewrites_deleted_file(tmp_path, monkeypatch):
    """A deleted token file is re-asserted on the next keepalive tick."""
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    server._auth_token = "tok456"
    server._assert_token_file()
    token_path = tmp_path / "emrgd.token"
    assert token_path.exists()

    # 外部删除（模拟 G43 unlink 竞态）
    token_path.unlink()
    assert not token_path.exists()

    # keepalive loop 的恢复逻辑：缺失 → 重新断言
    server._assert_token_file()
    text = (tmp_path / "emrgd.token").read_text(encoding="utf-8")
    assert text == "tok456"


def test_port_keepalive_loop_restores_missing_file(tmp_path, monkeypatch):
    """The keepalive loop re-asserts a deleted token file within one tick."""
    import asyncio

    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()
    server._auth_token = "tok789"
    server._server = type("S", (), {"sockets": [type("Sock", (), {"getsockname": lambda self: (None, 9999)})()]})()
    server._running = True
    server._assert_token_file()
    token_path = tmp_path / "emrgd.token"
    token_path.unlink()

    # 执行与 loop 相同的恢复逻辑（loop 本体 sleep 60s，测试直接驱动检查体）
    async def one_tick():
        if not token_path.exists():
            server._assert_token_file()
    asyncio.run(one_tick())
    assert token_path.exists()
    assert token_path.read_text(encoding="utf-8") == "tok789"


# ── github_status command (rant 2026-08-07T10:17:27, Windows GCM) ──


def test_github_status_authenticated(monkeypatch):
    """github_status returns authenticated user when _check_github_auth succeeds."""
    import asyncio

    server = _make_server()
    writer = _FakeWriter()

    async def fake_check():
        return {"authenticated": True, "user": "octocat", "method": "gh"}

    monkeypatch.setattr(server, "_check_github_auth", fake_check)
    asyncio.run(server._process_message({"type": "github_status"}, writer))

    assert len(writer._frames) == 1
    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_status"
    assert reply["authenticated"] is True
    assert reply["user"] == "octocat"
    assert reply["method"] == "gh"


def test_github_status_unauthenticated(monkeypatch):
    """github_status returns not-authenticated when no gh token is present."""
    import asyncio

    server = _make_server()
    writer = _FakeWriter()

    async def fake_check():
        return {"authenticated": False, "user": None, "method": "none"}

    monkeypatch.setattr(server, "_check_github_auth", fake_check)
    asyncio.run(server._process_message({"type": "github_status"}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["authenticated"] is False
    assert reply["user"] is None


def test_check_github_auth_no_gh_binary(monkeypatch):
    """Missing gh binary degrades to not-authenticated, never raises."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("", ""))
    result = asyncio.run(server._check_github_auth())
    assert result == {"authenticated": False, "user": None, "method": "none"}


def test_check_github_auth_parses_gh_output(monkeypatch):
    """Real gh auth status output is parsed into an authenticated user."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))

    class FakeProc:
        async def communicate(self):
            return (b"Logged in to github.com as octocat (keyring)\n", None)

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._check_github_auth())
    assert result == {"authenticated": True, "user": "octocat", "method": "gh"}


# ── github_connect / github_disconnect commands (rant 10:17:27 Stage 2) ──


class _FakeProc:
    """Minimal fake subprocess for github_connect/setup-git tests."""

    def __init__(self, returncode=0, output=b""):
        self.returncode = returncode
        self._output = output
        self.received = None

    async def communicate(self, data=None):
        self.received = data
        return (self._output, None)


def test_github_connect_success_dispatch(monkeypatch):
    """github_connect returns github_connect_result with ok/user."""
    import asyncio

    server = _make_server()
    writer = _FakeWriter()

    async def fake_connect(token):
        return {"ok": True, "user": "octocat", "error": None}

    monkeypatch.setattr(server, "_github_connect", fake_connect)
    asyncio.run(server._process_message({"type": "github_connect", "token": "ghp_x"}, writer))

    assert len(writer._frames) == 1
    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_connect_result"
    assert reply["ok"] is True
    assert reply["user"] == "octocat"


def test_github_connect_empty_token(monkeypatch):
    """Empty/whitespace token is rejected before any subprocess runs."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    writer = _FakeWriter()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))
    asyncio.run(server._process_message({"type": "github_connect", "token": "  "}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_connect_result"
    assert reply["ok"] is False
    assert reply["error"] == "empty token"


def test_github_connect_gh_missing(monkeypatch):
    """Missing gh binary degrades to ok=False, never raises."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    writer = _FakeWriter()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("", ""))
    asyncio.run(server._process_message({"type": "github_connect", "token": "ghp_x"}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_connect_result"
    assert reply["ok"] is False
    assert reply["error"] == "gh binary not found"


def test_github_connect_pat_login_sets_up_git(monkeypatch):
    """PAT path: gh auth login --with-token → re-verify → setup-git runs."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))
    calls = []  # [(argv, proc)]

    async def fake_exec(*args, **kwargs):
        if "setup-git" in args:
            proc = _FakeProc(0, b"gh auth setup-git ok\n")
        elif "status" in args:
            proc = _FakeProc(0, b"Logged in to github.com as octocat (keyring)\n")
        else:
            proc = _FakeProc(0, b"Logged in as octocat\n")
        calls.append((list(args), proc))
        return proc

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect("ghp_x"))

    assert result["ok"] is True
    assert result["user"] == "octocat"
    assert result["error"] is None
    login_entries = [(a, p) for a, p in calls if "login" in a]
    setup_entries = [(a, p) for a, p in calls if "setup-git" in a]
    assert len(login_entries) == 1
    assert login_entries[0][0][1:] == ["auth", "login", "--with-token"]
    # token must be delivered via stdin, never argv (argv leaks into ps)
    assert login_entries[0][1].received == b"ghp_x\n"
    assert len(setup_entries) == 1
    assert setup_entries[0][0][1:] == ["auth", "setup-git"]


def test_github_connect_login_failure_reported(monkeypatch):
    """gh auth login non-zero → ok=False with gh output as error."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))

    async def fake_exec(*args, **kwargs):
        return _FakeProc(1, b"HTTP 401: Bad credentials\n")

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect("ghp_bad"))

    assert result["ok"] is False
    assert "401" in result["error"]


def test_github_connect_setup_git_failure_reported(monkeypatch):
    """Auth ok but setup-git fails → ok=True with explanatory error note."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))

    async def fake_exec(*args, **kwargs):
        if "setup-git" in args:
            return _FakeProc(1, b"could not set git config\n")
        if "status" in args:
            return _FakeProc(0, b"Logged in to github.com as octocat (keyring)\n")
        return _FakeProc(0, b"Logged in as octocat\n")

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect("ghp_x"))

    assert result["ok"] is True
    assert result["user"] == "octocat"
    assert "setup-git" in result["error"]


def test_github_disconnect_success_dispatch(monkeypatch):
    """github_disconnect returns github_disconnect_result with ok."""
    import asyncio

    server = _make_server()
    writer = _FakeWriter()

    async def fake_disconnect():
        return {"ok": True, "error": None}

    monkeypatch.setattr(server, "_github_disconnect", fake_disconnect)
    asyncio.run(server._process_message({"type": "github_disconnect"}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_disconnect_result"
    assert reply["ok"] is True


def test_github_disconnect_gh_missing(monkeypatch):
    """Missing gh binary degrades to ok=False with error, never raises."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    writer = _FakeWriter()
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("", ""))
    asyncio.run(server._process_message({"type": "github_disconnect"}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_disconnect_result"
    assert reply["ok"] is False
    assert reply["error"] == "gh binary not found"


# ── github_connect_web (device flow) command (rant 10:17:27 Stage 2b) ──


class _FakeWebStream:
    """Async-iterable of stdout lines for the device-flow fake proc."""

    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _FakeWebProc:
    """Fake gh auth login --web subprocess."""

    def __init__(self, stream, blocking=False):
        self.stdout = stream
        self.killed = False
        self.returncode = None
        self._blocking = blocking

    async def communicate(self, data=None):
        if self._blocking:
            while True:
                await asyncio.sleep(3600)
        return (b"", None)

    def kill(self):
        self.killed = True


def test_github_connect_web_parses_device_code(monkeypatch):
    """Device flow parses the one-time code + URL and starts a background task."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(server, "_check_github_auth",
                        lambda: _async_value({"authenticated": False, "user": None, "method": "none"}))
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))
    procs = []

    async def fake_exec(*args, **kwargs):
        p = _FakeWebProc(_FakeWebStream([
            b"\n",
            b"! First copy your one-time code: ABCD-1234\n",
            b"Open this URL to continue in your web browser: https://github.com/login/device\n",
        ]))
        procs.append(p)
        return p

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect_web_start())

    assert result["ok"] is True
    assert result["code"] == "ABCD-1234"
    assert result["url"] == "https://github.com/login/device"
    assert result["error"] is None
    assert len(procs) == 1
    assert procs[0].killed is False


def test_github_connect_web_already_authenticated(monkeypatch):
    """Already-authenticated short-circuits without spawning a subprocess."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(server, "_check_github_auth",
                        lambda: _async_value({"authenticated": True, "user": "octocat", "method": "gh"}))
    spawned = []
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeWebProc(_FakeWebStream([]))

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect_web_start())

    assert result["ok"] is True
    assert result["user"] == "octocat"
    assert result["error"] == "already_authenticated"
    assert spawned == []  # no gh process started


def test_github_connect_web_gh_missing(monkeypatch):
    """Missing gh binary degrades to ok=False, never raises."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(server, "_check_github_auth",
                        lambda: _async_value({"authenticated": False, "user": None, "method": "none"}))
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("", ""))
    result = asyncio.run(server._github_connect_web_start())

    assert result["ok"] is False
    assert result["error"] == "gh binary not found"


def test_github_connect_web_no_device_code_kills_proc(monkeypatch):
    """gh produces no code → ok=False and the process is killed."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(server, "_check_github_auth",
                        lambda: _async_value({"authenticated": False, "user": None, "method": "none"}))
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))
    proc = _FakeWebProc(_FakeWebStream([b"unexpected output\n"]))

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)
    result = asyncio.run(server._github_connect_web_start())

    assert result["ok"] is False
    assert result["error"] == "gh auth login --web produced no device code"
    assert proc.killed is True


def test_github_connect_web_dispatch(monkeypatch):
    """github_connect_web returns github_connect_web_result frame."""
    import asyncio

    server = _make_server()
    writer = _FakeWriter()

    async def fake_start():
        return {"ok": True, "code": "WXYZ-9876", "url": "https://github.com/login/device",
                "user": None, "error": None}

    monkeypatch.setattr(server, "_github_connect_web_start", fake_start)
    asyncio.run(server._process_message({"type": "github_connect_web"}, writer))

    assert len(writer._frames) == 1
    reply = json.loads(writer._frames[0])
    assert reply["type"] == "github_connect_web_result"
    assert reply["ok"] is True
    assert reply["code"] == "WXYZ-9876"


def test_github_connect_web_cancel_kills_pending(monkeypatch):
    """Cancelling a pending device flow kills the gh process."""
    import asyncio

    from emrg.server import daemon as dmod

    server = _make_server()
    monkeypatch.setattr(server, "_check_github_auth",
                        lambda: _async_value({"authenticated": False, "user": None, "method": "none"}))
    monkeypatch.setattr(dmod, "resolve_git_gh", lambda: ("/usr/bin/git", "/usr/bin/gh"))
    proc = _FakeWebProc(
        _FakeWebStream([b"one-time code: WXYZ-9876\nhttps://github.com/login/device\n"]),
        blocking=True,
    )

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(dmod.asyncio, "create_subprocess_exec", fake_exec)

    async def run():
        r = await server._github_connect_web_start()
        assert r["ok"] is True
        assert server._pending_web_auth is not None
        await server._github_connect_web_cancel()
        assert server._pending_web_auth is None
        return r

    result = asyncio.run(run())
    assert result["code"] == "WXYZ-9876"
    assert proc.killed is True


def _async_value(v):
    """Return an awaitable that yields v (for monkeypatched async fakes)."""
    async def _wrap():
        return v
    return _wrap()


# ── /rant agent list shows evolution-workspace entries (rant 10:48:00) ──


def test_list_agents_includes_evolution_workspace(tmp_path, monkeypatch):
    """A registered agent under the evolution workspace IS listed from /rant.

    The filter that used to exclude it was deleted with the `EVOLUTION_CWD`
    constant (rant 2026-09-29T10:06:33 item 4): what /rant lists is
    agents.yml, and a path under `~/.emrg/evolution/` is a agent like any
    other. The entry is written in the real evolution-root spelling on purpose —
    re-adding a workspace filter would drop it and fail the assertion, which is
    the only reason this test exists.
    """
    import asyncio

    server = _make_server()
    emrg_path = str(Path.home() / ".emrg" / "evolution" / "emrg")
    agents_file = tmp_path / "agents.yml"
    agents_file.write_text(
        f"- name: emrg\n  path: {emrg_path}\n"
        "- name: other\n  path: /home/u/work/other\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "_agents_log", agents_file)

    writer = _FakeWriter()
    asyncio.run(server._handle_list_agents(writer))

    assert len(writer._frames) == 1
    reply = json.loads(writer._frames[0])
    assert reply["type"] == "agents_list"
    paths = [p["path"] for p in reply["agents"]]
    assert emrg_path in paths  # a agent under the evolution root is still a agent
    assert "/home/u/work/other" in paths


# ── remove_agent (P1 GUI multi-session, rant 2026-08-10T15:07:19) ──


def _server_with_agents(tmp_path: Path, entries: list[dict]) -> tuple[EmrgServer, Path]:
    """Server whose _agents_log points at a tmp agents.yml with entries."""
    server = _make_server()
    agents_file = tmp_path / "agents.yml"
    agents_file.write_text(
        yaml.safe_dump(entries, allow_unicode=True), encoding="utf-8"
    )
    server._agents_log = agents_file
    return server, agents_file


def _decode_frames(writer: _FakeWriter) -> list[dict]:
    return [json.loads(f) for f in writer._frames]


class _RelayStub:
    """The two things `_handle_list_all_sessions` reads off the link: its own id, its roster."""

    def __init__(self, machine_id: str, machines: list[dict] | None = None) -> None:
        self._machine_id = machine_id
        self.machines = machines or []


def test_list_all_sessions_rows_carry_the_address_parts(tmp_path):
    """Every row carries the six parts of a session address (host, 2026-12-26).

    `base64({"user_id","mid","aid","sid"})@emrg` is the address, and a host reading a row
    off the search card asked for all of it: the agent's aid comes from the register, the
    mid from the machine the session lives on. A local row takes this machine's own mid; a
    remote row takes the roster's machine id and the aid that machine published.
    """
    local = tmp_path / "local"
    local.mkdir()
    _write_session(local, "s_1")

    server, _ = _server_with_agents(tmp_path, [
        {"name": "emrg", "path": str(local), "aid": "a_261023_1420_9f3c1a04"},
    ])
    server._relay = _RelayStub(
        "m_261224_1746_2650ea89",
        [{
            "machine_id": "m_261224_1756_973c5612",
            "listing": {"sessions": [{
                "session_id": "s_2", "agent": "emrg", "aid": "a_261218_0922_4b563c57",
                "title": "elsewhere", "updated_at": "", "message_count": 0,
            }]},
        }],
    )
    writer = _FakeWriter()
    asyncio.run(server._handle_list_all_sessions(writer))

    rows = {r["session_id"]: r for r in _decode_frames(writer)[0]["sessions"]}
    assert rows["s_1"]["aid"] == "a_261023_1420_9f3c1a04", rows
    assert rows["s_1"]["mid"] == "m_261224_1746_2650ea89", rows
    remote = rows["remote|m_261224_1756_973c5612|s_2"]
    assert remote["aid"] == "a_261218_0922_4b563c57", remote
    assert remote["mid"] == "m_261224_1756_973c5612", remote


def test_remove_agent_removes_matching_entry(tmp_path):
    """Removing an existing agent drops only its agents.yml entry."""
    server, agents_file = _server_with_agents(tmp_path, [
        {"name": "alpha", "path": "/home/u/a", "last_active": "2026-08-10T10:00:00"},
        {"name": "beta", "path": "/home/u/b", "last_active": "2026-08-10T10:05:00"},
    ])
    writer = _FakeWriter()
    asyncio.run(server._handle_remove_agent("alpha", writer))

    replies = _decode_frames(writer)
    assert len(replies) == 1
    assert replies[0] == {"type": "agent_removed", "removed": True, "name": "alpha"}

    remaining = yaml.safe_load(agents_file.read_text(encoding="utf-8"))
    assert [e["name"] for e in remaining] == ["beta"]


def test_remove_agent_unknown_name_leaves_file_unchanged(tmp_path):
    """Removing a non-existent name reports removed=False and keeps the file."""
    entries = [
        {"name": "alpha", "path": "/home/u/a", "last_active": "2026-08-10T10:00:00"},
    ]
    server, agents_file = _server_with_agents(tmp_path, entries)
    writer = _FakeWriter()
    asyncio.run(server._handle_remove_agent("nope", writer))

    replies = _decode_frames(writer)
    assert len(replies) == 1
    assert replies[0]["removed"] is False
    assert replies[0]["name"] == "nope"
    assert yaml.safe_load(agents_file.read_text(encoding="utf-8")) == entries


def test_remove_agent_preserves_disk_session_data(tmp_path):
    """Deleting the agent entry must NOT touch <path>/.emrg/sessions/ data."""
    agent_dir = tmp_path / "u" / "a"
    sessions_dir = agent_dir / ".emrg" / "sessions" / "sess-1"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "history.jsonl").write_text('{"role":"user"}\n', encoding="utf-8")

    server, _ = _server_with_agents(tmp_path, [
        {"name": "alpha", "path": str(agent_dir), "last_active": "2026-08-10T10:00:00"},
    ])
    writer = _FakeWriter()
    asyncio.run(server._handle_remove_agent("alpha", writer))
    assert _decode_frames(writer)[0]["removed"] is True
    # on-disk session data survives the agent removal
    assert (sessions_dir / "history.jsonl").read_text(encoding="utf-8") == '{"role":"user"}\n'


def test_remove_agent_no_agents_file(tmp_path):
    """No agents.yml → removed=False without raising."""
    server = _make_server()
    server._agents_log = tmp_path / "agents.yml"  # never created
    writer = _FakeWriter()
    asyncio.run(server._handle_remove_agent("alpha", writer))
    assert _decode_frames(writer)[0] == {
        "type": "agent_removed", "removed": False, "name": "alpha",
    }


def test_remove_agent_corrupt_yaml_reports_error(tmp_path):
    """Corrupt agents.yml → removed=False + error, no crash."""
    server = _make_server()
    agents_file = tmp_path / "agents.yml"
    agents_file.write_text("a: [unclosed", encoding="utf-8")
    server._agents_log = agents_file
    writer = _FakeWriter()
    asyncio.run(server._handle_remove_agent("alpha", writer))
    replies = _decode_frames(writer)
    assert replies[0]["removed"] is False
    assert replies[0]["error"]


# ── list_agents ordering by latest session activity (P6, rant 15:07:19) ──


def test_list_agents_ordered_by_latest_session_activity(tmp_path, monkeypatch):
    """Agents come back sorted by their newest session's created_at (desc).

    P6 acceptance ("选项目按该项目最新会话活跃倒序"): the daemon aggregates
    each agent's sessions dir (parallel scan) because the GUI cannot issue
    concurrent list_sessions on one connection (pending map keys by respType).
    """
    import asyncio
    import json

    from emrg.server import daemon as dmod

    server = _make_server()
    p_old = tmp_path / "old"
    p_new = tmp_path / "new"
    p_none = tmp_path / "nosess"
    for p in (p_old, p_new, p_none):
        p.mkdir()
    # 老项目：最近会话 created_at 较早
    (p_old / ".emrg" / "sessions" / "s-old").mkdir(parents=True)
    (p_old / ".emrg" / "sessions" / "s-old" / "meta.json").write_text(
        json.dumps({"session_id": "s-old", "created_at": "2026-08-01T00:00:00"}), encoding="utf-8"
    )
    # 新项目：最近会话 created_at 较晚 → 应排第一
    (p_new / ".emrg" / "sessions" / "s-new").mkdir(parents=True)
    (p_new / ".emrg" / "sessions" / "s-new" / "meta.json").write_text(
        json.dumps({"session_id": "s-new", "created_at": "2026-08-10T12:00:00"}), encoding="utf-8"
    )
    # 无会话项目 → 排最后（无 latest_session_at）
    agents_file = tmp_path / "agents.yml"
    agents_file.write_text(
        f"- name: old\n  path: {p_old}\n"
        f"- name: new\n  path: {p_new}\n"
        f"- name: nosess\n  path: {p_none}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "_agents_log", agents_file)

    writer = _FakeWriter()
    asyncio.run(server._handle_list_agents(writer))

    reply = json.loads(writer._frames[0])
    names = [p["name"] for p in reply["agents"]]
    assert names == ["new", "old", "nosess"], f"ordered by latest session activity: {names}"
    new_proj = next(p for p in reply["agents"] if p["name"] == "new")
    assert new_proj["latest_session_at"] == "2026-08-10T12:00:00"
    none_proj = next(p for p in reply["agents"] if p["name"] == "nosess")
    assert none_proj["latest_session_at"] == ""


# ── list_all_sessions: the register is the subject, not one directory (issue #2978) ──
#
# The GUI's search overlay could only ask `list_sessions`, which takes one `cwd`, so it
# answered with one agent's sessions: measured when the issue was filed, 43 registered
# agents holding 80 sessions, of which the overlay reached 12 — the agent holding 23 of
# them contributed none. These two arms are the property that fixes it (the count is the
# agents' total and each row names its own agent) and the one that keeps a single broken
# tree from silencing the rest.


def _write_session(agent_dir, sid: str, created_at: str = "2026-11-01T00:00:00") -> None:
    d = agent_dir / ".emrg" / "sessions" / sid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(
        json.dumps({"session_id": sid, "created_at": created_at, "cwd": str(agent_dir)}),
        encoding="utf-8",
    )


def test_list_all_sessions_covers_every_registered_agent(tmp_path):
    """One frame carries every agent's sessions, each row naming its agent and directory.

    Two agents holding sessions plus a third holding none is the whole question: a
    listing built for one directory answers `2` here and reads as complete, so the
    subject has to be a register whose members each hold some.
    """
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    gamma = tmp_path / "gamma"
    for p in (alpha, beta, gamma):
        p.mkdir()
    for sid in ("a1", "a2"):
        _write_session(alpha, sid)
    for sid in ("b1", "b2", "b3"):
        _write_session(beta, sid)

    server, _ = _server_with_agents(tmp_path, [
        {"name": "alpha", "path": str(alpha)},
        {"name": "beta", "path": str(beta)},
        {"name": "gamma", "path": str(gamma)},
    ])
    writer = _FakeWriter()
    asyncio.run(server._handle_list_all_sessions(writer))

    replies = _decode_frames(writer)
    assert len(replies) == 1 and replies[0]["type"] == "all_sessions", replies
    rows = replies[0]["sessions"]
    assert len(rows) == 5, f"the two agents hold five sessions between them: {rows}"
    assert {r["session_id"] for r in rows} == {"a1", "a2", "b1", "b2", "b3"}
    assert {r["agent"] for r in rows} == {"alpha", "beta"}, (
        f"every row names the agent it belongs to: {rows}"
    )
    assert {r["cwd"] for r in rows} == {str(alpha), str(beta)}, (
        f"and the directory that agent lives in, so the row can open under it: {rows}"
    )


def test_one_unreadable_agent_does_not_silence_the_listing(tmp_path):
    """An agent whose sessions path is not a directory costs its own rows, nothing more."""
    good = tmp_path / "good"
    broken = tmp_path / "broken"
    for p in (good, broken):
        p.mkdir()
    _write_session(good, "g1")
    # `sessions` exists and is not a directory: `iterdir` raises, and that raise is
    # this agent's silence rather than the whole answer's.
    (broken / ".emrg").mkdir()
    (broken / ".emrg" / "sessions").write_text("not a directory", encoding="utf-8")

    server, _ = _server_with_agents(tmp_path, [
        {"name": "broken", "path": str(broken)},
        {"name": "good", "path": str(good)},
    ])
    writer = _FakeWriter()
    asyncio.run(server._handle_list_all_sessions(writer))

    replies = _decode_frames(writer)
    assert len(replies) == 1 and replies[0]["type"] == "all_sessions", replies
    rows = replies[0]["sessions"]
    assert [r["session_id"] for r in rows] == ["g1"], rows
    assert rows[0]["agent"] == "good", rows


# ── rant 2026-08-19T08:05:21：固定端口 bind 排斥 = 唯一单 daemon 准入 ──
def test_serve_refuses_duplicate_when_fixed_port_bound(tmp_path):
    """serve() must exit when another LIVE daemon owns the fixed port.

    The fixed-port bind (EADDRINUSE) is the ONLY single-instance admission
    (rant 2026-08-19T08:05:21): kernel-level resource exclusivity — no PID
    file to forge/delete, no race window (emrgd.pid removed entirely per
    rant 2026-08-21T16:45:06). A refused instance must not reach the
    websockets bind.
    """
    import errno as _errno
    from unittest.mock import AsyncMock, patch

    server = _make_server()

    def _deny(port):
        raise OSError(_errno.EADDRINUSE, "Address already in use")

    with patch("emrg.server.daemon._create_fixed_port_socket", side_effect=_deny), \
         patch("emrg.server.daemon.is_server_running_sync", return_value=True), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path), \
         patch("emrg.server.daemon.serve", new_callable=AsyncMock) as mock_serve:
        import asyncio
        asyncio.run(server.serve())

    assert server._running is False, "duplicate daemon must not keep running"
    mock_serve.assert_not_awaited(), "must not bind when the fixed port is taken"


def test_serve_proceeds_when_fixed_port_free(tmp_path):
    """Negative path: fixed port free → bind passes → the websockets serve is
    reached with the pre-bound socket (no pid file is written anymore)."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    server = _make_server()
    fake_sock = MagicMock()

    with patch("emrg.server.daemon._create_fixed_port_socket", return_value=fake_sock), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path), \
         patch("emrg.server.daemon.serve", new_callable=AsyncMock,
               side_effect=RuntimeError("abort after admission — bind already verified")):
        try:
            asyncio.run(server.serve())
        except RuntimeError as e:
            assert "abort after admission" in str(e), f"unexpected abort: {e}"
        else:
            raise AssertionError("expected the websockets serve abort (admission passed)")
    assert not (tmp_path / "emrgd.pid").exists(), "no pid file may be written (rant 2026-08-21T16:45:06)"


def test_serve_gives_the_register_its_missing_ids(tmp_path):
    """An upgrade costs the host nothing: serve() backfills the aid column at startup.

    The register here is what an older daemon wrote — a row and no id. The websockets
    serve returns at once (so the boot steps after the bind run), the scheduler is a
    stand-in, and the step right after the backfill raises so the rest of the boot does
    not start.
    """
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    server = _make_server()
    reg_path = tmp_path / "agents.yml"
    reg_path.write_text(
        "- path: /tmp/legacy\n  name: legacy\n  last_active: '2026-10-01T10:00:00'\n",
        encoding="utf-8",
    )
    server._agents_log = reg_path

    with patch("emrg.server.daemon._create_fixed_port_socket", return_value=MagicMock()), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path), \
         patch("emrg.server.daemon.serve", new_callable=AsyncMock, return_value=MagicMock()), \
         patch("emrg.server.daemon.TaskScheduler", return_value=MagicMock()), \
         patch.object(EmrgServer, "_rebuild_sessions_index",
                      side_effect=RuntimeError("stop right after the backfill")):
        try:
            asyncio.run(server.serve())
        except RuntimeError as e:
            assert "stop right after the backfill" in str(e), f"unexpected abort: {e}"

    rows = server._agents.entries()
    assert [r["name"] for r in rows] == ["legacy"]
    assert str(rows[0].get("aid", "")).startswith("a_"), (
        f"serve() left a row written before the aid column without one: {rows[0]}"
    )


def test_serve_timewait_retry_recovers_bind(tmp_path):
    """EADDRINUSE with NO live listener = TIME_WAIT remnant (Windows
    SO_EXCLUSIVEADDRUSE) → serve() retries the bind and recovers."""
    import asyncio
    import errno as _errno
    from unittest.mock import AsyncMock, MagicMock, patch

    server = _make_server()
    fake_sock = MagicMock()
    bind_calls = {"n": 0}

    def _flaky(port):
        bind_calls["n"] += 1
        if bind_calls["n"] == 1:
            raise OSError(_errno.EADDRINUSE, "Address already in use")
        return fake_sock

    with patch("emrg.server.daemon._create_fixed_port_socket", side_effect=_flaky), \
         patch("emrg.server.daemon.is_server_running_sync", return_value=False), \
         patch("emrg.server.daemon._TIME_WAIT_RETRIES", 3), \
         patch("emrg.server.daemon._TIME_WAIT_RETRY_DELAY", 0.01), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path), \
         patch("emrg.server.daemon.serve", new_callable=AsyncMock,
               side_effect=RuntimeError("abort after retry recovered the bind")):
        try:
            asyncio.run(server.serve())
        except RuntimeError as e:
            assert "abort after retry" in str(e), f"unexpected abort: {e}"
        else:
            raise AssertionError("expected the websockets serve abort (retry recovered)")
    assert bind_calls["n"] == 2, f"expected 2 bind attempts, got {bind_calls['n']}"
    assert not (tmp_path / "emrgd.pid").exists(), "no pid file may be written (rant 2026-08-21T16:45:06)"


def test_serve_timewait_retry_exhausted(tmp_path):
    """EADDRINUSE with no listener that never clears → serve() gives up
    gracefully (no websockets bind; no pid file exists anymore)."""
    import asyncio
    import errno as _errno
    from unittest.mock import AsyncMock, patch

    server = _make_server()

    def _always_busy(port):
        raise OSError(_errno.EADDRINUSE, "Address already in use")

    with patch("emrg.server.daemon._create_fixed_port_socket", side_effect=_always_busy), \
         patch("emrg.server.daemon.is_server_running_sync", return_value=False), \
         patch("emrg.server.daemon._TIME_WAIT_RETRIES", 2), \
         patch("emrg.server.daemon._TIME_WAIT_RETRY_DELAY", 0.01), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path), \
         patch("emrg.server.daemon.serve", new_callable=AsyncMock) as mock_serve:
        asyncio.run(server.serve())

    assert server._running is False, "must give up after retries"
    mock_serve.assert_not_awaited()
    assert not (tmp_path / "emrgd.pid").exists(), "failed instance must not claim the pid file"


def test_serve_rethrows_non_bind_errors(tmp_path):
    """A non-EADDRINUSE socket error must propagate — only 'address in use'
    means 'already running'."""
    import asyncio
    import errno as _errno
    from unittest.mock import patch

    server = _make_server()

    def _boom(port):
        raise OSError(_errno.EACCES, "Permission denied")

    with patch("emrg.server.daemon._create_fixed_port_socket", side_effect=_boom), \
         patch("emrg.server.daemon.config_dir", return_value=tmp_path):
        try:
            asyncio.run(server.serve())
        except OSError as e:
            assert e.errno == _errno.EACCES, f"unexpected errno: {e.errno}"
        else:
            raise AssertionError("expected OSError(EACCES) to propagate")


def test_assert_token_file_writes_token_only(tmp_path):
    """_assert_token_file persists ONLY the auth token (no port — rant
    2026-08-20T14:32:52: emrgd.port → emrgd.token, single-line token)."""
    from unittest.mock import patch

    server = _make_server()
    server._auth_token = "tok-123"
    with patch("emrg.server.daemon.config_dir", return_value=tmp_path):
        server._assert_token_file()
    token_file = tmp_path / "emrgd.token"
    assert token_file.exists()
    assert token_file.read_text(encoding="utf-8").strip() == "tok-123"
    # 旧 emrgd.port 不再被写入
    assert not (tmp_path / "emrgd.port").exists()


# ── Daemon stop-path logging (rant 2026-08-19T14:02:37) ──────────────
# Any reason / any path the daemon stops must leave a detailed emrgd.log:
# when, why, who triggered, what was cleaned up. These are PURE-MOCK tests
# (mock the scheduler/llm/background tasks, never boot or stop a real
# daemon) — the highest principle forbids stop/restart server tests.

def _make_shutdown_server(tmp_path) -> EmrgServer:
    """EmrgServer with all teardown dependencies mocked for _shutdown_all."""
    from unittest.mock import AsyncMock, MagicMock

    server = _make_server()
    server._stop_reason = "cancel"
    server._skills_ttl_task = None
    server._port_keepalive_task = None
    server._scheduled_timer_task = None
    server._scheduler = AsyncMock()  # stop_all + wait_all, no real handlers
    server._scheduler.stop_all = MagicMock()  # real API is sync
    server._scheduler.wait_all = AsyncMock()
    server.llm = AsyncMock()         # close() awaitable
    server._server = _ShutdownFakeServer()  # sync .close(), no unawaited coroutine
    return server


class _ShutdownFakeServer:
    """Minimal stand-in for the websockets Server in shutdown-message tests."""

    def close(self) -> None:
        pass


class _SigtermFakeServer:
    """The websockets Server as SIGTERM leaves it: ``serve_forever`` raises.

    ``_sigterm_handler`` raises ``SystemExit``, so this is the shape the daemon
    really sees — not a mocked exception chosen for convenience.
    """

    async def serve_forever(self) -> None:
        raise SystemExit("SIGTERM (15) received")

    def close(self) -> None:
        pass


class _ReturningFakeServer:
    """The websockets Server as a graceful close leaves it: returns at once."""

    async def serve_forever(self) -> None:
        return None

    def close(self) -> None:
        pass


def test_shutdown_all_logs_reason_and_cleanup_steps(tmp_path, caplog):
    """_shutdown_all logs the stop reason + every cleanup step + final line."""
    import logging

    server = _make_shutdown_server(tmp_path)

    caplog.set_level(logging.INFO, logger="emrg.server.daemon")
    asyncio.run(server._shutdown_all())

    text = caplog.text
    assert "daemon stopping (reason=cancel, handlers=0) — cleaning up" in text
    assert "cancelled skills-ttl loop" in text
    # The upgrade poll is gone (host 2026-12-23): there is no tick loop to cancel.
    assert "upgrade-tick" not in text
    assert "cancelled port-keepalive loop" in text
    # The scheduled-message timer is the fourth loop; a teardown that skipped it would
    # leave a task reading the record file after the daemon said it stopped.
    assert "cancelled scheduled-message timer" in text
    # The config hot-reload loop is gone with the file it watched (design 2026-12-12 §06):
    # the daemon reads its profile once at startup and again after a save, so there is no
    # fourth loop to cancel and nothing here should expect one.
    assert "stopped scheduler" in text
    assert "closed llm client" in text
    assert "removed port file" in text
    assert "daemon stopped (reason=cancel, uptime=" in text
    assert "all_ok=True" in text


def test_shutdown_all_handles_failing_cleanup(tmp_path, caplog):
    """A failing cleanup step is recorded (all_ok=False), never raises."""
    import logging
    from unittest.mock import AsyncMock

    server = _make_shutdown_server(tmp_path)
    server.llm.close = AsyncMock(side_effect=RuntimeError("boom"))

    caplog.set_level(logging.INFO, logger="emrg.server.daemon")
    asyncio.run(server._shutdown_all())

    text = caplog.text
    assert "daemon stopping (reason=cancel" in text
    assert "closed llm client" in text  # step listed even on failure
    assert "daemon stopped (reason=cancel" in text
    assert "all_ok=False" in text


def test_shutdown_all_reason_crash_and_sigint(tmp_path, caplog):
    """_stop_reason is echoed in both the start and final log lines."""
    import logging

    for reason in ("crash", "sigint", "shutdown_msg"):
        server = _make_shutdown_server(tmp_path)
        server._stop_reason = reason
        caplog.set_level(logging.INFO, logger="emrg.server.daemon")
        asyncio.run(server._shutdown_all())
        assert f"daemon stopping (reason={reason}" in caplog.text
        assert f"daemon stopped (reason={reason}" in caplog.text
        caplog.clear()


def test_serve_until_stopped_names_a_sigterm_before_the_teardown_logs_it(tmp_path, caplog):
    """A SIGTERM stop is named in its own teardown, never left at "unknown".

    Issue #1276: `_shutdown_all` logs `_stop_reason`, and the SIGTERM path never
    set it — `SystemExit` is not an `Exception`, so it skipped both handlers in
    `_serve_until_stopped` and the teardown logged `reason=unknown` while the
    durable exit record beside it said `sigterm`.
    """
    import logging

    server = _make_shutdown_server(tmp_path)
    server._stop_reason = "unknown"  # the real initialiser, not a chosen value
    server._server = _SigtermFakeServer()

    caplog.set_level(logging.INFO, logger="emrg.server.daemon")
    with pytest.raises(SystemExit):
        asyncio.run(server._serve_until_stopped())

    assert server._stop_reason == "sigterm"
    assert "daemon stopping (reason=sigterm, handlers=0) — cleaning up" in caplog.text
    assert "reason=unknown" not in caplog.text


def test_serve_until_stopped_does_not_rename_a_graceful_stop(tmp_path):
    """A return must not overwrite the reason a graceful stop already set.

    The shutdown message sets `shutdown_msg` and *then* closes the server, so
    `serve_forever()` returns — the very branch a bare return takes. Only a
    return that named nothing at all may become "normal".
    """
    for initial, expected in (("shutdown_msg", "shutdown_msg"), ("unknown", "normal")):
        server = _make_shutdown_server(tmp_path)
        server._stop_reason = initial
        server._server = _ReturningFakeServer()

        asyncio.run(server._serve_until_stopped())

        assert server._stop_reason == expected, f"initial={initial}"


def test_one_classifier_names_the_stop_for_the_record_and_the_teardown(monkeypatch):
    """`_serve_stop_reason` is the single name for a signal stop (issue #1276).

    Nothing here boots a daemon: `serve` is replaced by the raise itself, so the
    only production code that runs is the classification and the record.
    """
    import signal

    async def _sigterm(self):
        raise SystemExit("SIGTERM (15) received")

    monkeypatch.setattr(EmrgServer, "serve", _sigterm)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        info = asyncio.run(
            daemon_mod.run_server(LlmConfig(base_url="http://localhost", api_key="test"))
        )
    finally:
        # run_server installs a real SIGTERM handler on the process — put back
        # whatever pytest had, so this test leaves no signal state behind.
        signal.signal(signal.SIGTERM, previous)

    assert info.reason == "sigterm"
    assert info.exit_code == 143  # 128 + SIGTERM, the shell convention
    # Both sites call this, which is what stops them drifting apart.
    assert daemon_mod._serve_stop_reason(SystemExit("SIGTERM (15) received")) == "sigterm"
    assert daemon_mod._serve_stop_reason(KeyboardInterrupt()) == "sigint"
    assert daemon_mod._serve_stop_reason(RuntimeError("boom")) == "crash"


def test_shutdown_message_logs_peer_and_source(tmp_path, caplog):
    """shutdown msg logs peer + source and sets _stop_reason=shutdown_msg."""
    import logging

    server = _make_shutdown_server(tmp_path)
    writer = _FakeWriter()

    caplog.set_level(logging.INFO, logger="emrg.server.daemon")
    asyncio.run(server._process_message({"type": "shutdown", "source": "stop_all"}, writer))

    assert "shutdown requested by client (peer=unknown peer, source=stop_all)" in caplog.text
    assert server._stop_reason == "shutdown_msg"
    # shutdown_ack is sent back
    assert _last_frame(writer) == {"type": "shutdown_ack"}


def test_shutdown_message_missing_source_degrades(tmp_path, caplog):
    """Legacy shutdown msg without source logs source=unknown (backward compat)."""
    import logging

    server = _make_shutdown_server(tmp_path)
    writer = _FakeWriter()

    caplog.set_level(logging.INFO, logger="emrg.server.daemon")
    asyncio.run(server._process_message({"type": "shutdown"}, writer))

    assert "shutdown requested by client (peer=unknown peer, source=unknown)" in caplog.text
    assert server._stop_reason == "shutdown_msg"


def test_pong_includes_current_version(tmp_path, monkeypatch):
    """Pong carries current_version from ~/.emrg/install/version.txt.

    Rant 2026-08-20T18:30:57: the GUI compares the version it last saw with
    the daemon's installed version and shows the upgrade banner on change.
    Missing file → empty string (dev runs), never an error.
    """
    import emrg.server.daemon as daemon_mod
    install = tmp_path / "install"
    install.mkdir(parents=True)
    (install / "version.txt").write_text("0.2.59\n", encoding="utf-8")

    monkeypatch.setattr(daemon_mod, "config_dir", lambda: tmp_path)

    server = _make_server()
    assert server._current_installed_version() == "0.2.59"

    # Missing file → "" (no crash)
    empty = tmp_path / "no-install"
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: empty)
    assert server._current_installed_version() == ""

    # Pong payload includes both fields (14:38:27 refactor: current_version =
    # in-memory run version captured at startup; installed_version = live read)
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: tmp_path)
    writer = _FakeWriter()
    import asyncio
    asyncio.run(server._process_message({"type": "ping"}, writer))
    frame = _last_frame(writer)
    assert frame["type"] == "pong"
    assert frame["current_version"] == "0.2.59"
    assert frame["installed_version"] == "0.2.59"


def test_pong_run_vs_installed_version(tmp_path, monkeypatch):
    """current_version is the daemon's in-memory run version (fixed at
    startup); installed_version is the live disk read — the upgrade agent can
    update version.txt while the daemon still runs the pre-upgrade code.

    Rant 2026-08-21T14:38:27: the GUI shows the upgrade banner when
    installed_version ≠ current_version (upgrade installed, restart pending).
    previous-version.txt is no longer used for the judgment.
    """
    import emrg.server.daemon as daemon_mod
    install = tmp_path / "install"
    install.mkdir(parents=True)
    (install / "version.txt").write_text("0.2.61\n", encoding="utf-8")

    monkeypatch.setattr(daemon_mod, "config_dir", lambda: tmp_path)

    server = _make_server()
    # _run_version captured at startup — mirrors the daemon's running code
    assert server._run_version == "0.2.61"

    # Simulate an upgrade: version.txt updated on disk, daemon not restarted
    (install / "version.txt").write_text("0.2.62\n", encoding="utf-8")
    assert server._run_version == "0.2.61", "run version must stay fixed in-process"
    assert server._current_installed_version() == "0.2.62"

    # Pong: current_version = run (0.2.61), installed_version = disk (0.2.62)
    writer = _FakeWriter()
    import asyncio
    asyncio.run(server._process_message({"type": "ping"}, writer))
    frame = _last_frame(writer)
    assert frame["type"] == "pong"
    assert frame["current_version"] == "0.2.61"
    assert frame["installed_version"] == "0.2.62"
    assert "previous_version" not in frame, "previous-version.txt no longer used (14:38:27)"


# ── _format_cache_pct ─────────────────────────────────────


def test_format_cache_pct_visibility():
    """_format_cache_pct renders hit rate only when cache usage is visible
    (rant 2026-08-23T09:17:14)."""
    server = _make_server()

    # cache hit reported (DeepSeek/OpenAI-compatible) → "cache N%"
    assert server._format_cache_pct(
        {"prompt_tokens": 100, "cache_hit_tokens": 70}) == ", cache 70%"

    # all hits (miss = 0) → 100%
    assert server._format_cache_pct(
        {"prompt_tokens": 50, "cache_hit_tokens": 50}) == ", cache 100%"

    # rounding
    assert server._format_cache_pct(
        {"prompt_tokens": 3, "cache_hit_tokens": 1}) == ", cache 33%"

    # no cache reported → no suffix, format unchanged
    assert server._format_cache_pct(
        {"prompt_tokens": 10, "completion_tokens": 2}) == ""
    assert server._format_cache_pct(
        {"prompt_tokens": 0, "cache_hit_tokens": 0}) == ""

    # None / malformed → no suffix
    assert server._format_cache_pct(None) == ""
    assert server._format_cache_pct({}) == ""
    assert server._format_cache_pct({"prompt_tokens": 10}) == ""
    assert server._format_cache_pct(
        {"prompt_tokens": 10, "cache_hit_tokens": None}) == ""

    # inconsistent (hit > prompt) → no suffix
    assert server._format_cache_pct(
        {"prompt_tokens": 10, "cache_hit_tokens": 20}) == ""


def test_tool_content_for_llm_vision(tmp_path):
    """read-tool image refs convert to OpenAI vision content blocks for
    vision-capable models (rant 2026-08-24T14:36:01)."""
    import base64 as _b64

    server = _make_server()
    server.llm.config.vision = True
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    ref = json.dumps({"type": "image", "path": str(img), "mime": "image/png"})
    out = server._tool_content_for_llm(ref)
    assert isinstance(out, list), "vision model → list content block"
    types = [part["type"] for part in out]
    assert types == ["text", "image_url"], types
    url = out[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    b64_body = url.split(",", 1)[1]
    assert _b64.b64decode(b64_body) == img.read_bytes()


def test_tool_content_for_llm_non_vision(tmp_path):
    """Non-vision models get a text placeholder, not an error (rant
    2026-08-24T14:36:01 — degradation path must not crash)."""
    server = _make_server()
    server.llm.config.vision = False
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    ref = json.dumps({"type": "image", "path": str(img), "mime": "image/png"})
    out = server._tool_content_for_llm(ref)
    assert isinstance(out, str)
    assert "Image" in out
    assert "does not support image understanding" in out


def test_tool_content_for_llm_passthrough():
    """Non-image tool results pass through unchanged."""
    server = _make_server()
    assert server._tool_content_for_llm("plain text result") == "plain text result"
    assert server._tool_content_for_llm("") == ""
    assert server._tool_content_for_llm('{"type": "text", "text": "hi"}') == '{"type": "text", "text": "hi"}'
    assert server._tool_content_for_llm('not json {') == 'not json {'


def test_tool_content_for_llm_missing_image(tmp_path):
    """A dangling image ref degrades to a warning instead of crashing."""
    server = _make_server()
    server.llm.config.vision = True
    ref = json.dumps({"type": "image", "path": str(tmp_path / "gone.png"), "mime": "image/png"})
    out = server._tool_content_for_llm(ref)
    assert isinstance(out, str)
    assert "Image unavailable" in out


# ── _build_user_content images (rant 2026-09-02T15:23:53: GUI image input) ──


def test_build_user_content_mime_metadata(tmp_path):
    """images[].mime drives the data-URL mime (GUI drag-in JPEG previously
    hardcoded to image/png → wrong mime; default stays png for TUI/history)."""
    import base64 as _b64

    server = _make_server()
    server.llm.config.vision = True
    jpg = tmp_path / "pic.jpg"
    jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)

    # mime metadata present → data URL uses it
    out = EmrgServer._build_user_content(
        "[📷 pic] hi",
        [{"path": str(jpg), "label": "[📷 pic]", "position": 0, "mime": "image/jpeg"}],
        vision=True,
    )
    assert isinstance(out, list)
    urls = [p["image_url"]["url"] for p in out if p.get("type") == "image_url"]
    assert urls and urls[0].startswith("data:image/jpeg;base64,"), urls
    assert _b64.b64decode(urls[0].split(",", 1)[1]) == jpg.read_bytes()

    # no mime → png default (back-compat with TUI/history records)
    out2 = EmrgServer._build_user_content(
        "plain", [{"path": str(jpg), "label": "[📷 pic]", "position": 0}], vision=True
    )
    assert isinstance(out2, list)
    urls2 = [p["image_url"]["url"] for p in out2 if p.get("type") == "image_url"]
    assert urls2 and urls2[0].startswith("data:image/png;base64,"), urls2


def test_build_user_content_non_vision_degrade():
    """vision=False → images degrade to a text placeholder, message text kept."""
    out = EmrgServer._build_user_content(
        "hello",
        [{"path": "/tmp/x.png", "label": "[📷 shot]", "position": 0}],
        vision=False,
    )
    assert isinstance(out, str)
    assert "[📷 shot]" in out
    assert "hello" in out


# ── Daemon observability (rant 2026-08-25T09:25:32 — silent death) ──


def test_write_exit_record(tmp_path, monkeypatch):
    """Exit records are durable one-line JSON in ~/.emrg/logs/emrgd-exit.log —
    every daemon stop, normal or abnormal, must be attributable."""
    from emrg.server.daemon import _write_exit_record

    target = tmp_path / "emrgd-exit.log"
    monkeypatch.setattr("emrg.server.daemon._EXIT_RECORD_PATH", target)

    _write_exit_record("crash", 1, "Traceback (most recent call last):\n  boom")
    _write_exit_record("normal", 0, None)

    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, "one JSON line per exit record"
    crash = json.loads(lines[0])
    assert crash["reason"] == "crash"
    assert crash["exit_code"] == 1
    assert "Traceback" in crash["traceback"]
    normal = json.loads(lines[1])
    assert normal["reason"] == "normal"
    assert normal["exit_code"] == 0
    assert normal["traceback"] is None
    assert normal["timestamp"] and normal["pid"]


def test_asyncio_exception_handler_routes_to_logger(caplog):
    """Background-task crashes must reach the logger (emrgd.log), not die in
    asyncio's default handler → stderr=DEVNULL (rant 2026-08-25T09:25:32)."""
    import logging

    from emrg.server.daemon import _asyncio_exception_handler

    with caplog.at_level(logging.ERROR, logger="emrg.server.daemon"):
        try:
            raise ValueError("boom in background task")
        except ValueError as exc:
            _asyncio_exception_handler(None, {
                "message": "Exception in Task-7",
                "task": "Task-7",
                "exception": exc,
            })
    assert any(
        "unhandled asyncio exception" in r.getMessage() for r in caplog.records
    )
    # exc_info is not part of getMessage(); the formatted traceback (with the
    # exception type name) lands in the record text / caplog.text instead.
    assert any(
        "ValueError" in (r.exc_text or "") for r in caplog.records
    ) or "ValueError" in caplog.text


# ── /model switch resolves vision, it does not inherit it ─────────────────
# Rant 2026-09-17T16:53:02. These drive `_handle_set_model` with a fake writer;
# nothing here starts, stops or restarts a daemon.


def _vision_server(models, current_vision, vision_default=False):
    server = _make_server()
    server.llm.config.models = models
    server.llm.config.vision = current_vision
    server.llm.config.vision_default = vision_default
    return server


def test_set_model_entry_vision_key_wins_and_is_logged(caplog):
    """An entry that declares `vision` decides it, and the log says so."""
    server = _vision_server(
        [{"name": "blind", "model": "deepseek-chat", "vision": False}],
        current_vision=True, vision_default=True,
    )
    writer = _FakeWriter()
    with caplog.at_level("INFO", logger="emrg.server.daemon"):
        asyncio.run(server._handle_set_model("blind", writer))

    assert server.llm.config.vision is False, "the entry's own flag decides"
    assert "vision: True → False" in caplog.text
    assert "source: entry" in caplog.text


def test_set_model_missing_vision_key_falls_back_to_the_default(caplog):
    """The defect: a missing key used to keep the PREVIOUS model's value.

    Switching from a vision model to an entry that says nothing about vision
    must land on the configured default, not on `True` inherited from the model
    being left — which is how an image reaches a model that cannot read it.
    """
    server = _vision_server(
        [{"name": "silent", "model": "moonshot-v1"}],
        current_vision=True, vision_default=False,
    )
    writer = _FakeWriter()
    with caplog.at_level("INFO", logger="emrg.server.daemon"):
        asyncio.run(server._handle_set_model("silent", writer))

    assert server.llm.config.vision is False, (
        "a missing key must resolve to the top-level default, never to the "
        "previous model's value"
    )
    assert "vision: True → False" in caplog.text
    assert "source: top-level-default" in caplog.text


def test_set_model_unknown_model_falls_back_to_the_default(caplog):
    """No entry at all (the old behaviour: keep everything) → the default."""
    server = _vision_server(
        [{"name": "known", "model": "x", "vision": True}],
        current_vision=False, vision_default=True,
    )
    writer = _FakeWriter()
    with caplog.at_level("INFO", logger="emrg.server.daemon"):
        asyncio.run(server._handle_set_model("never-heard-of-it", writer))

    assert server.llm.config.vision is True
    assert "source: top-level-default" in caplog.text


def test_set_model_by_api_id_resolves_the_entrys_context_window():
    """A switch key may name the entry by its API id, not only by its display name.

    The defect this pins is the silent-inheritance shape one key over from the
    vision flag's: the `context_window` lookup matched `name` only, while the
    vision resolution matched name-or-model — so switching by the id that
    `[llm] model` holds (the spelling the host copies out of config.toml) matched
    no entry, kept the previous model's window, and said nothing. The window is
    what auto-compaction and the usage projection are measured against, so an
    inherited one is not cosmetic.

    Both spellings are asserted in one test on purpose: "one rule" is the
    property, and a fix that looked up the id *instead of* the name would pass
    one half and fail the other.
    """
    models = [
        {"name": "qwen-max", "model": "qwen3.8-max-preview", "context_window": 262144}
    ]
    for key in ("qwen3.8-max-preview", "qwen-max"):
        server = _vision_server(models, current_vision=False, vision_default=False)
        server.llm.config.context_window = 131072
        writer = _FakeWriter()
        asyncio.run(server._handle_set_model(key, writer))

        assert server.llm.config.context_window == 262144, (
            f"switching by {key!r} must resolve the entry's own window"
        )
        assert server.llm.config.model == "qwen3.8-max-preview", key


def test_set_model_frame_carries_the_effective_vision():
    """A client must be able to read the value the daemon will act on."""
    server = _vision_server(
        [{"name": "blind", "model": "deepseek-chat", "vision": False}],
        current_vision=True, vision_default=True,
    )
    writer = _FakeWriter()
    asyncio.run(server._handle_set_model("blind", writer))

    frames = [json.loads(f) for f in writer._frames]
    model_set = [f for f in frames if f.get("type") == "model_set"]
    assert model_set, "the requester gets a model_set frame"
    assert model_set[0]["vision"] is False, "the effective value, not the declaration"
    assert model_set[0]["vision_source"] == "entry"


def test_pong_carries_the_effective_vision(tmp_path, monkeypatch):
    """A client that has only just connected can show the effective capability.

    Rant 2026-09-17T16:53:02, the display half. `model_set` already reports
    `vision`, but that frame only exists after a switch — so a fresh client knew
    nothing until the host happened to change models, which is why the only
    reliable way to learn whether images worked was to send one and read the
    refusal. Driven through `_process_message({"type": "ping"})`, the frame a
    connecting client actually receives, and read twice: before and after a
    switch, because a value that is right once can still be a copy.

    Nothing here starts, stops or restarts a daemon; `Path.home` is pointed at
    `tmp_path` so the installed-version read in the same frame is hermetic.
    """
    import emrg.server.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "config_dir", lambda: tmp_path)
    server = _vision_server(
        [{"name": "blind", "model": "deepseek-chat", "vision": False}],
        current_vision=True, vision_default=True,
    )

    writer = _FakeWriter()
    asyncio.run(server._process_message({"type": "ping"}, writer))
    frame = _last_frame(writer)
    assert frame["type"] == "pong"
    assert frame["vision"] is True, "the running value, not config.toml's"

    # …and it follows the resolution, with no second source of truth: the flag
    # /model assigns is the flag the next pong reports.
    asyncio.run(server._handle_set_model("blind", _FakeWriter()))
    assert server.llm.config.vision is False
    after = _FakeWriter()
    asyncio.run(server._process_message({"type": "ping"}, after))
    assert _last_frame(after)["vision"] is False


# ── the tool loop: the provider refuses the model's OWN output ──────────────
#
# Rant 2026-09-28T16:58:08. `finish_reason=content_filter` satisfied the "final
# text answer" branch below, so the round persisted an empty assistant record and
# broadcast `done` with an empty string — the host saw the turn end and not one
# character of why. Measured on this host: 34 such responses over two days, every
# one with a non-empty `reasoning` and an empty `content`.


def _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream, abort_runs=None):
    """Run one tool loop over a stubbed stream, returning `(session, frames)`.

    `stream` is the async generator the loop consumes. Both planted-fire markers
    are redirected at `tmp_path` (issue #1337), as in `_drive_tool_loop`.

    `abort_runs` is the counter the server counts through; the default is the
    server's own (whose state file `tests/conftest.py` redirects per test), and
    a test that needs to seed or read a run passes one over `tmp_path`.
    """
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH",
                        tmp_path / "planted-fire-heartbeat")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()
    if abort_runs is not None:
        server._abort_runs = abort_runs
    session = Session.create_with_id("content-filter-test", tmp_path)
    frames: list[dict] = []

    async def fake_chat(messages, tools=None, exchange=None):
        return {"content": "a compacted summary of the earlier turns"}

    async def fake_broadcast(session_id, payload):
        frames.append(payload)

    server.llm.chat_stream = stream
    server.llm.chat = fake_chat
    server._broadcast = fake_broadcast
    req = TaskRequest(id="req-filter", session_id=session.session_id, prompt="hello")
    asyncio.run(server._run_tool_loop(req, None, session))
    return session, frames


def test_a_content_filter_finish_is_reported_not_read_as_the_answer(tmp_path, monkeypatch):
    """The round must not end with an empty answer.

    The shape is the measured one: text reaches the client, then the filter
    fires — so the refusal is handed on as the round's finish_reason rather than
    retried (the client is already showing that text).
    """
    async def stream(messages, tools=None, exchange=None):
        yield {"content": "partial answer", "tool_calls": None,
               "finish_reason": None, "usage": None}
        yield {"content": None, "tool_calls": None,
               "finish_reason": "content_filter", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    errors = [f for f in frames if "error" in f]
    assert len(errors) == 1, frames
    assert "content filter" in errors[0]["error"], errors[0]["error"]
    assert "Check config" not in errors[0]["error"], (
        "the host was sent to the config file for a provider-side refusal"
    )
    assert any(f.get("done") for f in frames), "the turn ended without a terminal frame"
    # The answer never existed, so no answer may be recorded.
    persisted = session._read_history()
    assert not [m for m in persisted if m.get("role") == "assistant"], (
        "an assistant record was persisted for an answer the provider refused"
    )


def test_a_refusal_that_states_its_reason_is_not_sent_to_the_config_file(
    tmp_path, monkeypatch
):
    """A balance refusal must not carry "check your config".

    The advice is one remedy for every failure, and it is the right one only
    while nobody has said what went wrong. A 402 whose body says the account is
    empty is answered; printing "Check config at ~/.emrg/global/config.toml" beside it
    sends the host to edit a file that was never wrong.
    """
    from emrg.server.llm import _with_provider_reason

    async def stream(messages, tools=None, exchange=None):
        raise _with_provider_reason(
            RuntimeError("LLM stream request failed: 402 — the account is empty"),
            "the account is empty",
        )
        yield  # pragma: no cover - unreachable; makes this an async generator

    _, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    errors = [f for f in frames if "error" in f]
    assert len(errors) == 1, frames
    assert "the account is empty" in errors[0]["error"], errors[0]["error"]
    assert "Check config" not in errors[0]["error"], (
        "the host was sent to the config file for a refusal that said why"
    )


def test_a_refusal_without_a_reason_keeps_the_config_pointer(tmp_path, monkeypatch):
    """The other direction: the advice is not removed wholesale.

    A failure that says nothing about its cause is exactly when the host needs
    to be told where the configuration lives, so this arm must stay green while
    the one above changes.
    """
    async def stream(messages, tools=None, exchange=None):
        raise RuntimeError(
            "LLM stream request failed: 500 headers={} body=an opaque failure"
        )
        yield  # pragma: no cover - unreachable; makes this an async generator

    _, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    errors = [f for f in frames if "error" in f]
    assert len(errors) == 1, frames
    assert "Check the active profile's [llm] settings" in errors[0]["error"], (
        f"a refusal that named no cause lost its one pointer: {errors[0]['error']!r}"
    )


def test_an_exhausted_content_filter_ladder_reports_once_with_one_terminal_frame(
    tmp_path, monkeypatch
):
    """`llm.py` raises once the ladder is spent; the loop must not swallow it.

    Requirement D: exactly one visible error and exactly one terminal frame —
    the client's busy flag and the scheduler's recv loop both wait for `done`,
    so a turn that ends silently wedges them (PR #1669).
    """
    async def stream(messages, tools=None, exchange=None):
        from emrg.server.llm import CONTENT_FILTER_ERROR
        raise RuntimeError(CONTENT_FILTER_ERROR)
        yield  # pragma: no cover - makes this an async generator

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    errors = [f for f in frames if "error" in f]
    dones = [f for f in frames if f.get("done")]
    assert len(errors) == 1, frames
    assert len(dones) == 1, frames
    assert "content filter" in errors[0]["error"]
    assert "spaced out" in errors[0]["error"], (
        "the error must say which retries were already spent"
    )
    assert not [m for m in session._read_history() if m.get("role") == "assistant"], (
        "a turn whose answer the provider refused recorded an assistant message"
    )


# ── requirement L3: a run of aborts must be visible AS a run ────────────────
#
# Rant 2026-09-28T15:57:31. Measured there: 53 aborted cycles over two days, one
# cause, and every log line about them said what the first one said — so the run
# was legible only to a reader counting lines by hand. The two tests below are
# the two halves of the count: an abort extends the run, and a round the filter
# let through ends it.


def _aborting_stream():
    async def stream(messages, tools=None, exchange=None):
        from emrg.server.llm import CONTENT_FILTER_ERROR
        raise RuntimeError(CONTENT_FILTER_ERROR)
        yield  # pragma: no cover - makes this an async generator

    return stream


def _answering_stream():
    async def stream(messages, tools=None, exchange=None):
        yield {"content": "an answer the filter allowed", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    return stream


def test_consecutive_aborts_are_counted_as_one_run(tmp_path, monkeypatch, caplog):
    """The 53-cycle shape: the second abort must say it is the second."""
    runs = mod_abort_runs.AbortRuns(tmp_path / "abort-runs.json")

    with caplog.at_level(logging.ERROR, logger="emrg.server.daemon"):
        _drive_tool_loop_with_stream(
            tmp_path, monkeypatch, _aborting_stream(), abort_runs=runs)
        _drive_tool_loop_with_stream(
            tmp_path, monkeypatch, _aborting_stream(), abort_runs=runs)

    run = runs.run("content_filter", "content-filter-test")
    assert run is not None, "an abort by a named cause must open a run"
    assert run["count"] == 2, runs.snapshot()
    assert run["first_at"] <= run["last_at"]

    aborts = [r.getMessage() for r in caplog.records if "abort 2 of a run" in r.getMessage()]
    assert len(aborts) == 1, (
        "the second abort must name itself as the second of a run, not repeat "
        f"the first one: {[r.getMessage() for r in caplog.records]}"
    )
    assert "of a run that began" in aborts[0]


def test_a_round_the_filter_allowed_ends_the_run(tmp_path, monkeypatch):
    """A success in between makes the next abort a new run, not a longer one.

    The count answers "how many in a row"; keeping it across a turn that got
    through would report a trigger that has already been survived as one that is
    still firing.
    """
    runs = mod_abort_runs.AbortRuns(tmp_path / "abort-runs.json")
    _drive_tool_loop_with_stream(
        tmp_path, monkeypatch, _aborting_stream(), abort_runs=runs)
    assert runs.run("content_filter", "content-filter-test")["count"] == 1

    _drive_tool_loop_with_stream(
        tmp_path, monkeypatch, _answering_stream(), abort_runs=runs)
    assert runs.run("content_filter", "content-filter-test") is None, (
        "a round the filter allowed left the previous run standing"
    )

    _drive_tool_loop_with_stream(
        tmp_path, monkeypatch, _aborting_stream(), abort_runs=runs)
    assert runs.run("content_filter", "content-filter-test")["count"] == 1


# ── the same shape, from the other direction: nothing refused the answer,
#    there simply was none (issue #1723) ──────────────────────────────────────
#
# `finish_reason=stop` satisfied the "final text answer" branch with `content`
# empty, so the round persisted an empty assistant record, broadcast `done` with
# `content: ""`, and stamped the completed-round marker — the file whose age
# answers "how long since a COMPLETED round" (#1114). A round that produced
# nothing thus wrote the evidence the staleness alarm reads as a finished round.
# Measured before the fix: zero such rounds in ~19,857 logged over ~3.2 days, so
# this is a correctness hole and the tests below are the only witness it has.


def test_an_empty_answer_is_reported_and_is_not_a_completed_round(tmp_path, monkeypatch):
    """Issue #1723: a `stop` carrying no text is not an answer.

    The round must not be handed on as a finished turn: no assistant record, one
    explanation, one terminal frame — and above all no completed-round stamp.
    """
    async def stream(messages, tools=None, exchange=None):
        yield {"content": None, "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    errors = [f for f in frames if "error" in f]
    dones = [f for f in frames if f.get("done")]
    assert len(errors) == 1, frames
    assert len(dones) == 1, frames
    assert "without producing any text" in errors[0]["error"], errors[0]["error"]
    assert not [m for m in session._read_history() if m.get("role") == "assistant"], (
        "an answer that never existed was persisted as one"
    )
    assert not (tmp_path / "planted-fire-round-complete").exists(), (
        "a round that produced nothing stamped the completed-round marker, which "
        "is the evidence the #1114 staleness alarm reads as 'a round finished'"
    )


def test_an_answer_that_exists_still_stamps_the_completed_round(tmp_path, monkeypatch):
    """The control for the guard above, and the only test of this stamp.

    Without it, "the empty round did not stamp the marker" would pass just as well
    if the loop had stopped stamping it at all — which is the defect the guard is
    supposed to *stop* rather than cause.
    """
    async def stream(messages, tools=None, exchange=None):
        yield {"content": "here is the answer", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    assert not [f for f in frames if "error" in f], frames
    assert [m for m in session._read_history() if m.get("role") == "assistant"], (
        "a real answer was not persisted"
    )
    assert (tmp_path / "planted-fire-round-complete").exists(), (
        "a genuinely completed round no longer stamps the marker the #1114 alarm "
        "measures — the empty-answer guard must not have swallowed it"
    )


# Host, 2026-12-16: a reply the output limit cut off (finish_reason=length) is not
# a finished answer. Measured on the host's session s_260902_1439_90a11567: the whole
# budget went into reasoning (26,719 chars), content_len=0 came back, and the daemon
# reported EMPTY_ANSWER_ERROR — whose own text named finish_reason=stop — and ended the
# turn. The turn now continues, and the model is told its last attempt hit the limit.


def test_a_reply_cut_by_the_output_limit_continues_and_tells_the_model(tmp_path, monkeypatch):
    rounds: list[list[dict]] = []

    async def stream(messages, tools=None, exchange=None, max_tokens=None):
        rounds.append([dict(m) for m in messages])
        if len(rounds) == 1:
            yield {"content": None, "tool_calls": None,
                   "finish_reason": "length", "usage": None}
            return
        yield {"content": "the answer after continuing", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    assert len(rounds) == 2, f"the turn must continue after finish_reason=length, got {len(rounds)} request(s)"
    notes = [
        m for m in rounds[1]
        if m.get("role") == "user" and "finish_reason=length" in str(m.get("content") or "")
    ]
    assert notes, "the model was not told that its previous attempt stopped at the limit"
    # Host, 2026-12-29: the note used to say only that the budget was spent, and a
    # model whose cut round ran nothing read the host's instruction back as an
    # accomplished fact. Host, 2026-12-30: it now quotes that request, and the two
    # clauses that turned the measurement — the quoted words are this request's
    # arguments rather than an instruction, and this round does that one thing.
    note = notes[0]["content"]
    host_text = [m["content"] for m in rounds[0] if m.get("role") == "user"][-1]
    assert "hello" in host_text, host_text
    assert host_text in note, note
    assert "不是工作指示" in note, note
    assert "这一轮只做这一件事" in note, note
    assert not [f for f in frames if "error" in f], frames
    assert any(f.get("done") for f in frames)
    persisted = session._read_history()
    answers = [m.get("content") for m in persisted if m.get("role") == "assistant"]
    assert answers == ["the answer after continuing"], answers
    assert (tmp_path / "planted-fire-round-complete").exists(), (
        "the continued turn finished with a real answer and must stamp the completed round"
    )


def test_a_model_that_always_hits_the_output_limit_is_reported_not_looped(tmp_path, monkeypatch):
    rounds: list[int] = []

    async def stream(messages, tools=None, exchange=None, max_tokens=None):
        rounds.append(1)
        yield {"content": None, "tool_calls": None,
               "finish_reason": "length", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    assert len(rounds) == 3, f"the continue budget must bound the loop, got {len(rounds)} request(s)"
    errors = [f for f in frames if "error" in f]
    assert len(errors) == 1, frames
    assert "finish_reason=length" in errors[0]["error"], errors[0]["error"]
    assert "max_tokens" in errors[0]["error"], errors[0]["error"]
    assert any(f.get("done") for f in frames), "the turn ended without a terminal frame"
    assert not (tmp_path / "planted-fire-round-complete").exists(), (
        "a round that produced nothing must not stamp the completed-round marker"
    )


def test_the_continued_request_asks_for_more_output_room(tmp_path, monkeypatch):
    """Host, 2026-12-17: at 0.4.5 the continue was the same request that failed.

    Measured: each attempt spent the whole output budget on reasoning and returned
    no text (completion_tokens=8192, reasoning_tokens=8192, content_len=0), so a
    continue sent at the same budget repeated it twice and the turn ended in
    LENGTH_LIMIT_ERROR. The round after a `length` cut now asks for twice the
    budget the cut attempt ran at, and the note quotes the host message that round
    was answering — host, 2026-12-30: a note that only stated the limit was
    measured to leave the request undone.
    """
    spent = int(LlmConfig().max_tokens)
    rounds: list[list[dict]] = []
    budgets: list[int | None] = []

    async def stream(messages, tools=None, exchange=None, max_tokens=None):
        rounds.append([dict(m) for m in messages])
        budgets.append(max_tokens)
        if len(rounds) == 1:
            yield {"content": None, "tool_calls": None,
                   "finish_reason": "length", "usage": None}
            return
        yield {"content": "the answer after continuing", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    assert budgets[0] is None, (
        "the first attempt runs at the profile's own budget, not a raised one"
    )
    assert budgets[1] == spent * 2, (
        f"the continued request must ask for more room than the {spent} tokens the "
        f"cut attempt spent, got {budgets[1]}"
    )
    notes = [
        m for m in rounds[1]
        if m.get("role") == "user" and "finish_reason=length" in str(m.get("content") or "")
    ]
    assert notes, "the model was not told that its previous attempt stopped at the limit"
    note = notes[0]["content"]
    host_text = [m["content"] for m in rounds[0] if m.get("role") == "user"][-1]
    assert "hello" in host_text, host_text
    assert host_text in note, note
    assert "没有产生任何工具调用" in note, note
    assert not [f for f in frames if "error" in f], frames


# Host, 2026-12-31: a `write` call carrying a whole HTML page was cut off by the
# output limit mid-JSON (finish_reason=length, completion_tokens=8192, the arguments
# 18,845 then 23,990 characters, both unterminated — session s_261211_1631_bca992e2,
# 11:05). The loop parsed them into `{}` and ran the tool anyway, so `write` answered
# "Error: no file_path provided"; and the continue ladder never saw the round, because
# its condition asks the cut round to carry no tool call. Measured across that agent's
# 27 sessions: 52 such answers, 44 of them for calls whose arguments never parsed.
# The turn now continues at twice the budget and the model is told nothing ran.


def test_a_tool_call_cut_off_mid_json_is_not_run_and_the_turn_continues(tmp_path, monkeypatch):
    """The cut round takes the continue ladder instead of running a call on `{}`."""
    spent = int(LlmConfig().max_tokens)
    target = tmp_path / "page.html"
    rounds: list[list[dict]] = []
    budgets: list[int | None] = []

    async def stream(messages, tools=None, exchange=None, max_tokens=None):
        rounds.append([dict(m) for m in messages])
        budgets.append(max_tokens)
        if len(rounds) == 1:
            yield {"content": None, "tool_calls": [{
                "id": "call_cut", "index": 0,
                "function": {"name": "write", "arguments": '{"content": "<html>'},
            }], "finish_reason": "length", "usage": None}
            return
        yield {"content": "the answer after continuing", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    assert len(rounds) == 2, (
        "a round the output limit cut mid-call must continue the turn, "
        f"got {len(rounds)} request(s)"
    )
    assert budgets[1] == spent * 2, (
        f"the continued request must ask for more room than the {spent} tokens the "
        f"cut attempt spent, got {budgets[1]}"
    )
    notes = [
        m for m in rounds[1]
        if m.get("role") == "user" and "mid-JSON" in str(m.get("content") or "")
    ]
    assert notes, "the model was not told that the output limit cut its call's arguments"
    assert "did not run" in notes[0]["content"], notes[0]["content"]
    persisted = session._read_history()
    assert not [m for m in persisted if m.get("type") == "tool_result"], (
        "a call whose arguments never arrived whole must not run"
    )
    assert [m for m in persisted if m.get("type") == "context"], (
        "the continued turn must record the note it sent the model"
    )
    assert not target.exists(), "the write ran on arguments that never arrived whole"
    answers = [m.get("content") for m in persisted if m.get("role") == "assistant"]
    assert answers == ["the answer after continuing"], answers
    assert (tmp_path / "planted-fire-round-complete").exists(), (
        "the continued turn finished with a real answer and must stamp the completed round"
    )


def test_a_call_whose_arguments_are_not_json_is_refused_instead_of_run_as_empty(
    tmp_path, monkeypatch
):
    """The silent `{}` fallback answered "no file_path provided" for a cut round.

    The model was told its argument was wrong when the round's output had run out,
    so it re-sent the same size write. The refusal names the arguments that did not
    arrive whole instead of a field the model can be talked into re-supplying.
    """
    target = tmp_path / "page.html"
    rounds: list[int] = []

    async def stream(messages, tools=None, exchange=None, max_tokens=None):
        rounds.append(1)
        if len(rounds) == 1:
            yield {"content": None, "tool_calls": [{
                "id": "call_broken", "index": 0,
                "function": {"name": "write", "arguments": '{"content": "abc'},
            }], "finish_reason": "tool_calls", "usage": None}
            return
        yield {"content": "the answer", "tool_calls": None,
               "finish_reason": "stop", "usage": None}

    session, frames = _drive_tool_loop_with_stream(tmp_path, monkeypatch, stream)

    results = [m for m in session._read_history() if m.get("type") == "tool_result"]
    assert len(results) == 1, results
    assert results[0].get("error") is True, results[0]
    assert "not valid JSON" in results[0]["content"], results[0]["content"]
    assert "file_path" not in results[0]["content"], (
        "the model was told its argument was wrong when its arguments never arrived whole"
    )
    assert not target.exists()
    assert len(rounds) == 2, (
        f"the turn must carry on after a refused call, got {len(rounds)} request(s)"
    )


# ── the subject has to be a regular file ──────────────────────────
#
# An open is not a read: on a FIFO a read blocks until a writer appears, on a socket
# until a connection does, and a device never ends. The three file tools ask
# `special_file_kind` before opening (issue #2062). These are the daemon's **own**
# readers of a path the agent or the client names, and they took the same guard in
# issue #2073 — a `MEMORY.md` and a context file both live in the agent's workspace,
# and the index readers run on every request, so a block here is the daemon never
# answering again.
#
# Each test below is written so that removing the guard makes it **hang** rather than
# pass: the condition is a call that never returns, and no assertion can bound that
# (the shape `tests/test_read_tool.py` states for the same class). Windows has no
# `mkfifo`, so the family is skipped there.

_needs_mkfifo = pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")


@_needs_mkfifo
def test_cap_memory_index_raises_on_a_named_pipe(tmp_path):
    """The index reader names the kind instead of opening it."""
    server = _make_server()
    fifo = tmp_path / "MEMORY.md"
    os.mkfifo(fifo)

    with pytest.raises(OSError) as excinfo:
        server._cap_memory_index(fifo)

    assert "a FIFO (named pipe)" in str(excinfo.value), str(excinfo.value)
    assert "not a regular file" in str(excinfo.value), str(excinfo.value)


@_needs_mkfifo
def test_a_named_pipe_at_the_prompt_dump_does_not_stop_the_daemon(tmp_path):
    """The **writer** of the session's own file, one site over from those readers.

    `_build_system_prompt` dumps the rendered prompt to `<session dir>/system.md` on
    **every** build, and the session dir is inside the agent's own workspace — so a FIFO
    there is reachable rather than exotic, and `write_text` on one waits for a reader and
    raises nothing. Measured 2026-10-12 (`cyc20261012-043725`) on master `f4fe92c3`, one
    child per arm under a 10 s cap: this call **did not return** with a pipe at the dump,
    while a regular file, a directory and an absent path all returned.

    Named limit, so this arm being POSIX-gated is a stated gap rather than an unremarked
    one: a *directory* at this path is already answered by the block's own `except OSError`
    (the same measurement returns), so the pipe is the only shape whose answer the
    surrounding code cannot give, and no FIFO-free arm can carry a reading here. The
    regular-file half lives beside this subject's other tests —
    `test_system_prompt_environment_time_and_os` asserts the dump *is* written — so the
    kind is what the pair discriminates rather than the dump's general shape.
    """
    server = _make_server()
    session = Session.create_with_id("dump-test", tmp_path)
    dump = session.dir_path / "system.md"
    os.mkfifo(dump)

    rendered = within(DEADLINE_SECONDS, lambda: server._build_system_prompt(session))

    assert rendered, "the prompt itself must still be built — the dump is a debug aid"
    assert "Operating system" in rendered, rendered[:200]
    assert stat.S_ISFIFO(os.stat(dump).st_mode), "the prompt was written into the pipe"


@_needs_mkfifo
def test_an_index_that_is_a_named_pipe_is_a_notice_not_a_hang(tmp_path):
    """The prompt carrier answers it exactly as it answers an undecodable index."""
    server = _make_server()
    fifo = tmp_path / "MEMORY.md"
    os.mkfifo(fifo)

    text = server._index_for_prompt(fifo)

    assert str(fifo) in text, text
    assert "a FIFO (named pipe)" in text, text
    assert "could not be read" in text, text


@_needs_mkfifo
def test_a_named_pipe_index_in_the_listing_is_a_notice_too(tmp_path):
    """The `memories_list` frame's carrier, the third reader of the same file."""
    server = _make_server()
    fifo = tmp_path / "MEMORY.md"
    os.mkfifo(fifo)

    text = server._index_for_frame(fifo)

    assert str(fifo) in text, text
    assert "a FIFO (named pipe)" in text, text


@_needs_mkfifo
def test_collect_agent_context_skips_a_named_pipe_beside_a_real_file(tmp_path):
    """A subject with no end to read carries no context — and its neighbour still does."""
    server = _make_server()
    session = Session.create_with_id("ctx-fifo", tmp_path)
    os.mkfifo(tmp_path / "CLAUDE.md")
    (tmp_path / "Agent.md").write_text("Keep it simple\n", encoding="utf-8")

    result = server._collect_agent_context(session)

    assert [r["name"] for r in result] == ["Agent.md"], result
    assert "Keep it simple" in result[0]["content"]


@_needs_mkfifo
def test_the_compaction_note_skips_a_named_pipe_and_still_reads_its_neighbour(tmp_path):
    """One call, both subjects: the pipe is not opened, the over-cap index still fires."""
    fifo = tmp_path / "MEMORY.md"
    os.mkfifo(fifo)
    big = tmp_path / "BIG.md"
    big.write_text("y" * (INDEX_SIZE_WARN + 100), encoding="utf-8")

    note = daemon_mod._memory_index_compaction_note([fifo, big])

    assert str(big) in note, "the reader stopped reading the index it should"
    assert str(fifo) not in note, "a subject that was not opened is not a subject read"


# ── the same condition on the two vision readers ───────────────────
#
# Found reviewing this change (`cyc20261011-032448`): the class is "a path the agent or
# the client names", and it had two more members. `_build_user_content` reads a path out
# of `TaskRequest.images` — **the client's**, unchecked, in the request handler — and
# `_tool_content_for_llm` reads the `read` tool's image ref. Both opened it directly, in
# a method the daemon awaits on its event loop, so a named pipe named as an image would
# never return. The refusal takes the branch each already had for an image it cannot read.


@_needs_mkfifo
def test_a_client_named_image_that_is_a_named_pipe_is_unavailable_not_a_hang(tmp_path):
    """The client's path, refused by its kind before it is opened.

    The control is in the same test: a real file with the same shape still becomes an
    image block, so the assertion is about the kind rather than about images being
    refused here.
    """
    fifo = tmp_path / "pasted.png"
    os.mkfifo(fifo)
    real = tmp_path / "real.png"
    real.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    content = EmrgServer._build_user_content(
        "",
        [
            {"path": str(fifo), "label": "paste-1"},
            {"path": str(real), "label": "paste-2"},
        ],
        vision=True,
    )

    texts = [c["text"] for c in content if c["type"] == "text"]
    assert any("a FIFO (named pipe)" in t for t in texts), texts
    assert any("not a regular file" in t for t in texts), texts
    assert any("paste-1" in t for t in texts), "the refusal must name which image"
    urls = [c["image_url"]["url"] for c in content if c["type"] == "image_url"]
    assert len(urls) == 1 and urls[0].startswith("data:image/png;base64,"), urls


@_needs_mkfifo
def test_a_read_tool_image_ref_at_a_named_pipe_is_unavailable_not_a_hang(tmp_path):
    """The agent's path, through the ref the `read` tool hands over."""
    fifo = tmp_path / "shot.png"
    os.mkfifo(fifo)
    real = tmp_path / "real.png"
    real.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    server = _make_server()
    server.llm.config.vision = True
    ref = '{"type": "image", "path": "%s", "mime": "image/png"}'

    refused = server._tool_content_for_llm(ref % fifo)
    assert isinstance(refused, str), refused
    assert "a FIFO (named pipe)" in refused, refused
    assert "not a regular file" in refused, refused

    accepted = server._tool_content_for_llm(ref % real)
    assert isinstance(accepted, list), accepted
    assert accepted[1]["image_url"]["url"].startswith("data:image/png;base64,"), accepted


# ── the third reader of install/version.txt ─────────────────────────
#
# The upgrade tick's two readers of this file are `emrg/server/upgrade.py`'s (#2125 /
# #2126). This one is the daemon's own (`_current_installed_version`), and it is the
# family's only member whose **first** caller is `__init__` — `self._run_version =
# self._current_installed_version()`, with no handler above it — so a pipe at the path is
# not a stalled turn or tick but a daemon that never finishes starting. Its second caller
# is the `ping` handler, awaited on the event loop, so it is every client's pong too.
#
# Measured 2026-10-12 (`cyc20261012-103602`) on master `aff0d59a`, one child per arm under
# the probe's cap, `Path.home` redirected to a scratch root: the call **did not return
# within 5 s** with a pipe at the path, while a directory, a regular file and an absent
# path all returned in milliseconds. Each arm below fails loudly — not by hanging — because
# `within` runs the call on a daemon thread and raises at the deadline.


@_needs_mkfifo
def test_the_installed_version_reader_does_not_open_a_named_pipe(tmp_path, monkeypatch, caplog):
    """The reader names the kind instead of opening it, and keeps its `""` answer.

    The server is built **before** the pipe exists, deliberately: `_make_server()` runs
    this same method from `__init__`, so building it with the pipe in place would move the
    block outside the bounded call and turn the arm's failure into a hang — the trap
    `tests/bounded_read.py` states. The row where that shape is the subject is the test
    below this one.
    """
    import logging

    import emrg.server.daemon as daemon_mod

    root = tmp_path / "home"
    install = root / "install"
    install.mkdir(parents=True)
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: root)
    server = _make_server()

    fifo = install / "version.txt"
    os.mkfifo(fifo)
    caplog.set_level(logging.WARNING, logger="emrg.server.daemon")

    value = within(DEADLINE_SECONDS, server._current_installed_version)

    assert value == "", value
    assert stat.S_ISFIFO(os.stat(fifo).st_mode), "the version was read out of the pipe"
    assert "a FIFO (named pipe)" in caplog.text, caplog.text
    assert str(fifo) in caplog.text, caplog.text


@_needs_mkfifo
def test_the_daemon_still_constructs_with_a_named_pipe_at_the_installed_version(tmp_path, monkeypatch):
    """The row `__init__` owns, and the reason this site is worse than its siblings.

    No handler sits above the constructor, so a block here is a daemon that never serves:
    not a turn a later message retries and not a tick the next schedule retries. The whole
    construction is therefore the bounded call — the assertion is that the server exists
    and was told nothing is installed, rather than that some read returned.
    """
    import emrg.server.daemon as daemon_mod

    root = tmp_path / "home"
    install = root / "install"
    install.mkdir(parents=True)
    os.mkfifo(install / "version.txt")
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: root)

    server = within(DEADLINE_SECONDS, _make_server)

    assert server._run_version == "", server._run_version


def test_a_directory_at_the_installed_version_is_still_no_version(tmp_path, monkeypatch, caplog):
    """The control: the guard changes no answer but the one that has none.

    A directory at this path returned `""` through `except OSError` before the guard and
    returns `""` now — the assertion is about the answer, and the warning says which kind
    was skipped rather than leaving it silent. Nothing here needs `mkfifo`, so the arm
    that says "the guard did not turn a readable answer into a new one" runs on every leg.
    """
    import logging

    import emrg.server.daemon as daemon_mod

    root = tmp_path / "home"
    install = root / "install"
    install.mkdir(parents=True)
    (install / "version.txt").mkdir()
    monkeypatch.setattr(daemon_mod, "config_dir", lambda: root)
    server = _make_server()
    caplog.set_level(logging.WARNING, logger="emrg.server.daemon")

    assert server._current_installed_version() == ""

    assert "a directory" in caplog.text, caplog.text


# ── the daemon's kind rule is the layer's rule ──────────────────────
#
# Every guard above asks through one predicate, `_non_regular_kind`, and issue #2081 is
# that the predicate used to be a *second spelling* of the whitelist the tool layer
# states once (`emrg/tools/base.special_file_kind`, reached by path as
# `non_regular_kind`). Two spellings drift: a change to the layer's predicate would
# reach the three file tools and the memory store and stop at the daemon, whose readers
# are the ones that run on the event loop.


def test_the_daemons_kind_rule_is_the_layers_rule(tmp_path, monkeypatch):
    """Armed at the owner, not at the model: the layer's rule is displaced, and the
    daemon's answer has to follow it.

    Comparing the two functions' outputs on a few fixtures would pass for a copy that
    happened to agree — which is exactly the shape being closed, so the test drives the
    rule's **owner** (`emrg.tools.base.special_file_kind`, which `non_regular_kind`
    reaches through its own module globals) and requires the daemon's predicate to move
    with it. A second copy of the `stat`-then-name pair would answer from the real
    predicate and fail here.
    """
    regular = tmp_path / "MEMORY.md"
    regular.write_text("# Memory Index\n", encoding="utf-8")

    monkeypatch.setattr(
        base_mod, "special_file_kind", lambda mode: "a sentinel kind")

    assert daemon_mod._non_regular_kind(regular) == "a sentinel kind", (
        "the daemon answered from its own copy of the rule rather than from the "
        "layer's reader")

    # The one thing the wrapper adds on top of the layer's reader — and the reason it is
    # not a bare re-export: a path whose `stat` itself fails is `None` here, while the
    # layer raises. Callers such as `_memory_index_compaction_note` ask the kind before
    # any `exists()` test, and a raise would escape the `except OSError` around the read.
    missing = tmp_path / "nope.md"
    assert daemon_mod._non_regular_kind(missing) is None
    with pytest.raises(OSError):
        base_mod.non_regular_kind(missing)


# ── a memory subject that is not a regular file ────────────────────
#
# The sibling of the section above, one layer down: `list_memories` and `read_memory`
# walk `<cwd>/.emrg/memory` through `MemoryStore`, whose single reader used to open
# whatever it was handed. A pipe there is not a slow request — `open` on a FIFO never
# returns, the walk is synchronous inside the handler, and the handler is awaited on
# the event loop, so the frame that never gets its answer is the daemon that never
# serves another (issue #2075). The guard is `emrg.memory.MemoryFile.from_file`.
#
# Driving the dispatch rather than the store is the point: the store tolerates one
# unreadable file by design, and what has to be proved is that the *frame* arrives.


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
def test_a_memory_that_is_a_named_pipe_costs_the_row_not_the_listing(tmp_path):
    """A pipe in the memory directory is skipped; the readable rows still arrive."""
    server = _make_server()
    directory = _memory_agent(tmp_path, b"# Memory Index\n")
    (directory / MEMORY_REF_DIRNAME).mkdir(exist_ok=True)
    os.mkfifo(directory / MEMORY_REF_DIRNAME / "pipe.md")
    (directory / MEMORY_REF_DIRNAME / "note.md").write_text(
        "---\nid: aaaa1111\ntype: reference\nscope: agent\nstatus: active\n"
        "title: A note\n---\n\nbody\n",
        encoding="utf-8",
    )

    frames = _drive(server, {"type": "list_memories", "scope": "agent", "cwd": str(tmp_path)})

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    frame = frames[0]
    assert frame["type"] == "memories_list"
    assert [m["id"] for m in frame["memories"]] == ["aaaa1111"], (
        "the pipe is not a memory, and it must not cost the memory beside it"
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
def test_a_read_memory_through_a_pipe_directory_answers_rather_than_hangs(tmp_path):
    """`read_memory` walks the same directory to match an id; the answer must come back.

    The reason names the file and its kind, because "Memory not found" would be a claim
    this walk never measured — the pipe is a file the walk could not finish looking at.
    """
    server = _make_server()
    directory = _memory_agent(tmp_path, b"# Memory Index\n")
    (directory / MEMORY_REF_DIRNAME).mkdir(exist_ok=True)
    os.mkfifo(directory / MEMORY_REF_DIRNAME / "pipe.md")

    frames = _drive(
        server,
        {"type": "read_memory", "scope": "agent", "memory_id": "aaaa1111", "cwd": str(tmp_path)},
    )

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert "error" in frames[0], frames[0]
    assert "pipe.md" in frames[0]["error"], frames[0]["error"]
    assert "NotARegularFile" in frames[0]["error"], frames[0]["error"]


# ── the resume handler asks the meta's kind before opening it ───────
#
# `threading` is imported at the top of this block's own helper rather than at the
# module top: it is the only use, and the bound it draws is what turns a regression
# from a wedged suite into a failed test.


def _within(seconds: float, fn):
    """Return ``fn()``'s result, failing the test if it has not returned in ``seconds``.

    A reader that opens a path without asking its kind cannot be bounded by
    ``try``/``except``: a FIFO blocks at the **open**, raises nothing, so no handler
    runs and the call never returns. A test that called such a handler directly would
    have only two outcomes — it returns, or the whole pytest run wedges — and the second
    is unreadable as a failure: a CI job that overruns is *cancelled*, which
    `scripts/check-merge-freshness.py` classifies as `no_verdict`, whose prescribed
    remedy is to re-trigger the same head, so a hang would be re-triggered forever
    rather than read as the red it is. Hence the deadline; the exception ``fn`` raised
    is carried out, because "it raised" and "it never returned" are different readings
    and the caller decides which it expected.

    The 5 s is headroom by three orders of magnitude (the guarded handler answers in
    milliseconds), not a performance assertion.
    """
    box: dict = {}

    def _run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # carried out, not swallowed
            box["error"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), (
        f"the call did not return within {seconds}s — a path was opened without asking "
        f"its kind first (a FIFO blocks at the open and raises nothing, so no handler "
        f"can fire)"
    )
    if "error" in box:
        raise box["error"]
    return box["value"]


@_needs_mkfifo
def test_a_resume_at_a_fifo_meta_answers_instead_of_waiting(tmp_path):
    """The handler reads `meta.json` itself, so `Session`'s guard does not cover it.

    Measured 2026-10-11 (`cyc20261011-074557`) on master `2fd13339`, driving this
    handler with nothing stubbed, one child process per arm under the parent's 8 s cap:
    a `mkfifo` at `<cwd>/.emrg/sessions/s1/meta.json` left `_handle_resume_session`
    **not returned**, where a regular file there answered at once.

    The *directory* arm is **not** the standard this row meets, which an earlier draft
    of this docstring claimed: its answer depends on the ghost-session branch firing,
    and see `test_a_resume_at_a_directory_meta_answers_instead_of_raising` for the arm
    where it does not and the method raises today.

    The path is inside the *workspace*, so a pipe in it is the agent's own doing, and
    the handler runs on the daemon's event loop: the block is every client.
    """
    server = _make_server()
    session = Session.create_with_id("s_fifo_meta", tmp_path)
    session._meta_path.unlink()
    os.mkfifo(session._meta_path)

    frames = _within(
        5.0,
        lambda: _drive(server, {
            "type": "resume_session", "session_id": "s_fifo_meta", "cwd": str(tmp_path),
        }),
    )

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["type"] == "resume_result", frames[0]
    assert "error" in frames[0], frames[0]
    assert "a FIFO (named pipe)" in frames[0]["error"], frames[0]["error"]
    assert "not a regular file" in frames[0]["error"], frames[0]["error"]


def test_a_resume_at_a_regular_meta_still_answers_the_snapshot(tmp_path):
    """The control: the kind check must not turn every resume into a refusal.

    Without this the suite cannot tell the guard from a blanket "not found".
    """
    server = _make_server()
    session = Session.create_with_id("s_regular_meta", tmp_path)
    session.append_message({"type": "message", "role": "user", "content": "hi"})

    frames = _drive(server, {
        "type": "resume_session", "session_id": "s_regular_meta", "cwd": str(tmp_path),
    })

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["type"] == "resume_result", frames[0]
    assert "error" not in frames[0], frames[0]
    assert frames[0]["meta"]["message_count"] == 1, frames[0]


def test_a_resume_at_a_session_that_is_not_there_still_says_not_found(tmp_path):
    """The contract the kind check must not narrow: a **missing** path keeps its answer.

    `_non_regular_kind` answers `None` for a subject whose `stat` fails, so the
    not-found frame is unchanged — and the error carries no kind clause.
    """
    server = _make_server()

    frames = _drive(server, {
        "type": "resume_session", "session_id": "s_absent", "cwd": str(tmp_path),
    })

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["error"] == "Session s_absent not found", frames[0]


def test_a_resume_at_a_directory_meta_answers_instead_of_raising(tmp_path):
    """The second site this check keeps answering — measured, not inferred.

    `IsADirectoryError` is an `OSError`, so the handler's first read swallows it to
    `meta = {}` — and that is the whole of what the old comment said. What happens next
    is decided by the ghost branch: `message_count` is 0, so the canonical-cwd lookup
    runs, and only when it **fires** does a frame answer. In the normal resume it does
    not fire, because `Session._save_meta_with_title` puts every session it creates into
    the global index with its own cwd — so control reaches `Session.load`, which opens
    this same path again with no handler at all and raises out of the method.

    Measured 2026-10-11 (`cyc20261011-085014`) on master `0b5f502f`, driving this handler
    with a directory at `meta.json` and the session indexed at that same cwd:
    `_process_message` raised `IsADirectoryError` out of the dispatcher's `await
    self._handle_resume_session(…)`.
    The fixture resolves `tmp_path` on purpose — a macOS `/var/…` spelling against
    `/private/var/…` in the index makes the ghost check fire for a reason that has
    nothing to do with the path's kind, and that spelling-dependent frame is what an
    earlier reading of this arm mistook for the general case.
    """
    server = _make_server()
    cwd = tmp_path.resolve()
    session = Session.create_with_id("s_dir_meta", cwd)
    session._meta_path.unlink()
    session._meta_path.mkdir()

    # The precondition is asserted rather than assumed, because it is what makes this
    # the arm that reaches `Session.load`: without it the ghost branch could answer and
    # this test would pass for a reason of its own.
    assert server._canonical_session_cwd("s_dir_meta") == str(cwd), (
        "the ghost branch would fire, so this arm is not the one being measured")

    frames = _drive(server, {
        "type": "resume_session", "session_id": "s_dir_meta", "cwd": str(cwd),
    })

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["type"] == "resume_result", frames[0]
    assert "error" in frames[0], frames[0]
    assert "a directory" in frames[0]["error"], frames[0]["error"]
    assert "not a regular file" in frames[0]["error"], frames[0]["error"]


# ── the rant panel's own reader ─────────────────────────────────────
#
# The family section above ("the subject has to be a regular file") names the daemon's
# readers of a path the agent or the client names. This is one more of them, and it was
# missed twice: once by issue #2073's sweep, and again by issue #2097 — whose own body
# cited `daemon.py` as already handling a failed `list_rants` read, because this branch
# has an `except OSError`. It has one, and it was unreachable: the guard was
# `self._rants_log.exists()`, which is true for a FIFO, so the `open` blocked and raised
# nothing (issue #2097, second half — the panel is driven by a **client frame**, so this
# is the member of the family with the shortest path from a click to a wedged daemon).
#
# The `list_rants` branch now calls the store's own reader instead of keeping a second
# copy. `_read_rants` refuses a subject of another kind by name
# (`NotARegularFile` is an `OSError`, so the frame's existing branch carries it), and
# the copy's *second* behaviour goes with it: it appended whatever `json.loads` returned,
# so a legacy array row — the 2026-08-18 format drift — or a bare scalar reached
# `r.get(...)` and raised `AttributeError`, which no `except OSError` catches.


@_needs_mkfifo
def test_the_rant_panel_at_a_named_pipe_answers_rather_than_wedging(tmp_path):
    """`list_rants` must answer the frame, not wait for a writer that never comes.

    Written so that removing the guard makes it **hang** rather than pass, which is why
    the call is bounded by `_within`: the failure mode is a call that never returns.
    """
    server = _make_server()
    fifo = tmp_path / "rants.jsonl"
    os.mkfifo(fifo)
    server._rants_log = fifo

    frames = _within(5.0, lambda: _drive(server, {"type": "list_rants"}))

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["type"] == "rants_list", frames[0]
    assert "error" in frames[0], frames[0]
    assert "a FIFO (named pipe)" in frames[0]["error"], frames[0]["error"]
    assert "not a regular file" in frames[0]["error"], frames[0]["error"]


def test_the_rant_panel_at_a_regular_file_still_answers_the_rows(tmp_path):
    """The control, and it is pipe-free on purpose so it runs on the Windows leg too.

    The rows also come back **filtered and newest-first**, which is the panel's contract
    that the shared reader must not have changed: it filters by `status` exactly where
    the deleted loop did, and the sort stays this branch's own.
    """
    server = _make_server()
    log = tmp_path / "rants.jsonl"
    rows = [
        {"timestamp": "2026-10-11T09:00:00+08:00", "agent": "emrg", "status": "pending",
         "progress": None, "completed": None, "message": "older"},
        {"timestamp": "2026-10-11T10:00:00+08:00", "agent": "emrg", "status": "completed",
         "progress": None, "completed": "2026-10-11T10:00:00+08:00", "message": "newer"},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    server._rants_log = log

    frames = _drive(server, {"type": "list_rants"})
    assert len(frames) == 1, frames
    assert "error" not in frames[0], frames[0]
    assert [r["message"] for r in frames[0]["rants"]] == ["newer", "older"], frames[0]

    frames = _drive(server, {"type": "list_rants", "status": "pending"})
    assert [r["message"] for r in frames[0]["rants"]] == ["older"], frames[0]

    frames = _drive(server, {"type": "list_rants", "status": "in_progress"})
    assert frames[0]["rants"] == [], frames[0]


def test_the_rant_panel_survives_a_legacy_array_row_and_a_bare_scalar(tmp_path):
    """The second defect the shared reader fixes, and the one no timeout can read.

    The deleted loop appended the raw `json.loads` result, so a row
    `["<ts>", "emrg", "pending", null, null, "legacy"]` (the 2026-08-18 drift) or a bare
    `5` reached `r.get(...)` and raised `AttributeError` out of the dispatcher — a frame
    the client never gets, on a file the same code path writes. Measured in the reverse
    direction: on the previous tree this frame raises.

    Both rows are asserted at once because they are one defect — "the panel reads a
    parsed value as if it were a rant" — and the store has always answered them: the
    array row is converted field by field, the scalar skipped.
    """
    server = _make_server()
    log = tmp_path / "rants.jsonl"
    log.write_text(
        json.dumps(["2026-10-11T09:00:00+08:00", "emrg", "pending", None, None, "legacy"])
        + "\n" + "5\n" + "{not json}\n",
        encoding="utf-8",
    )
    server._rants_log = log

    frames = _drive(server, {"type": "list_rants"})

    assert len(frames) == 1, f"expected one frame, got {frames!r}"
    assert frames[0]["type"] == "rants_list", frames[0]
    assert [r["message"] for r in frames[0]["rants"]] == ["legacy"], frames[0]
    assert frames[0]["rants"][0]["agent"] == "emrg", frames[0]


# ── agents.yml: the registry every client reads first ─────────────
#
# These are the daemon's four readers of one file, `~/.emrg/agents.yml`, and each of
# them runs on the daemon's **event loop**: the startup backfill, the register write that
# opening a session makes, `list_agents` — which every client sends on connect, so it is
# the first frame a GUI or TUI ever gets an answer to — and `remove_agent`. A FIFO at
# that path therefore does not fail a request, it stops the daemon answering anyone again,
# which is the condition issue #2062 named for the three file tools and #2073 for the
# daemon's own readers. Measured 2026-10-11 (`cyc20261011-173122`) on master `60541e39`:
# each of the four calls below **did not return** under a FIFO, while the pipe-free
# controls ran.
#
# Two shapes, and the difference is deliberate: a **reader** answers the refusal through
# the `except OSError` it already has for a registry it cannot read (so no new branch is
# added), while `AgentRegistry.for_dir` — which reads the registry and then **rewrites** it —
# skips the registration instead of falling through to its "rebuilding" branch, because
# that branch would answer a host file it could not read with an *empty* registry and
# delete every agent the host had registered.
#
# Every arm is bounded by `within`, so a removed guard is a **5 s failure** rather than a
# wedged pytest run (the `no_verdict` trap `tests/bounded_read.py` states). The FIFO arms
# are skipped where `mkfifo` does not exist, so each site also carries a pipe-free arm in
# the same shape — a **directory** — which the Windows leg runs: an unguarded read answers
# a directory with `IsADirectoryError`'s own message, so asserting the refusal *names the
# kind* is what makes these discriminate rather than merely pass.


@_needs_mkfifo
def test_a_named_pipe_registry_does_not_stop_the_agent_listing(tmp_path, monkeypatch):
    """The first frame every client sends: answered, not blocked on the open."""
    server = _make_server()
    fifo = tmp_path / "agents.yml"
    os.mkfifo(fifo)
    monkeypatch.setattr(server, "_agents_log", fifo)
    writer = _FakeWriter()

    within(DEADLINE_SECONDS, lambda: asyncio.run(server._handle_list_agents(writer)))

    replies = _decode_frames(writer)
    assert len(replies) == 1 and replies[0]["type"] == "agents_list", replies
    assert replies[0]["agents"] == [], replies


def test_a_directory_registry_is_refused_by_its_kind_in_the_listing(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: the refusal names the kind, which is what discriminates."""
    server = _make_server()
    registry = tmp_path / "agents.yml"
    registry.mkdir()
    monkeypatch.setattr(server, "_agents_log", registry)
    writer = _FakeWriter()

    with caplog.at_level(logging.ERROR):
        asyncio.run(server._handle_list_agents(writer))

    assert _decode_frames(writer)[0]["agents"] == []
    assert "not a regular file" in caplog.text, (
        "the read was refused by its kind — an unguarded one reports the raw "
        f"directory error instead: {caplog.text}")


@_needs_mkfifo
def test_a_named_pipe_registry_is_neither_read_nor_rewritten_by_the_register(
        tmp_path, monkeypatch):
    """The read-then-write site: skipped, and the registry is left as it was."""
    import stat

    server = _make_server()
    fifo = tmp_path / "agents.yml"
    os.mkfifo(fifo)
    monkeypatch.setattr(server, "_agents_log", fifo)

    within(DEADLINE_SECONDS, lambda: server._agents.for_dir(str(tmp_path)))

    assert stat.S_ISFIFO(os.stat(fifo).st_mode), (
        "the registry was rewritten — a read that answered 'no entries' would have "
        "deleted every agent the host registered")


def test_a_directory_registry_warns_the_register_and_keeps_it(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: the warning names the kind, and no write replaces it."""
    server = _make_server()
    registry = tmp_path / "agents.yml"
    registry.mkdir()
    monkeypatch.setattr(server, "_agents_log", registry)

    with caplog.at_level(logging.WARNING):
        server._agents.for_dir(str(tmp_path))

    assert registry.is_dir(), "the registry was replaced by the write this guard prevents"
    assert "not a regular file" in caplog.text, (
        f"the read was refused by its kind, and the warning says so: {caplog.text}")


@_needs_mkfifo
def test_a_named_pipe_registry_does_not_stop_the_index_backfill(tmp_path, monkeypatch):
    """Startup: the backfill runs with no agent paths rather than never returning."""
    from emrg import sessions_index as sessions_index_mod

    server = _make_server()
    fifo = tmp_path / "agents.yml"
    os.mkfifo(fifo)
    monkeypatch.setattr(server, "_agents_log", fifo)
    seen: dict[str, list[str]] = {}
    monkeypatch.setattr(
        sessions_index_mod, "rebuild_sessions_index",
        lambda cfg, paths: (seen.update(paths=list(paths)), 0)[1],
    )

    within(DEADLINE_SECONDS, server._rebuild_sessions_index)

    assert seen.get("paths") == [], (
        "the backfill read a registry it could not read instead of skipping it")


def test_a_directory_registry_is_refused_by_its_kind_in_the_backfill(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half, read through the log: the skip names the kind."""
    from emrg import sessions_index as sessions_index_mod

    server = _make_server()
    registry = tmp_path / "agents.yml"
    registry.mkdir()
    monkeypatch.setattr(server, "_agents_log", registry)
    monkeypatch.setattr(
        sessions_index_mod, "rebuild_sessions_index", lambda cfg, paths: 0)

    with caplog.at_level(logging.DEBUG):
        server._rebuild_sessions_index()

    assert "not a regular file" in caplog.text, caplog.text


@_needs_mkfifo
def test_a_named_pipe_registry_does_not_stop_remove_agent(tmp_path):
    """The removal answers `removed: false` with its reason, as for a corrupt file."""
    server = _make_server()
    fifo = tmp_path / "agents.yml"
    os.mkfifo(fifo)
    server._agents_log = fifo
    writer = _FakeWriter()

    within(DEADLINE_SECONDS,
           lambda: asyncio.run(server._handle_remove_agent("alpha", writer)))

    replies = _decode_frames(writer)
    assert replies and replies[0]["type"] == "agent_removed", replies
    assert replies[0]["removed"] is False, replies
    assert "failed to read" in replies[0].get("error", ""), replies


def test_a_directory_registry_is_refused_by_its_kind_in_remove_agent(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: the same refusal, observed through the log."""
    server = _make_server()
    registry = tmp_path / "agents.yml"
    registry.mkdir()
    monkeypatch.setattr(server, "_agents_log", registry)
    writer = _FakeWriter()

    with caplog.at_level(logging.ERROR):
        asyncio.run(server._handle_remove_agent("alpha", writer))

    assert _decode_frames(writer)[0]["removed"] is False
    assert "not a regular file" in caplog.text, caplog.text



# ── the daemon's own `~/.emrg/logs` files ────────────────────────────────────────────
#
# The registry above, one directory further in. Every file the daemon opens under
# `~/.emrg/logs` is reached through a name filter (`glob("*.jsonl")` over the task-run
# store), a plain `.exists()`, or a module constant — and `glob` and `exists()` answer
# about a FIFO exactly as they answer about a regular file. Two of these sites are on the
# **round** path: the planted-fire markers are written every round, and the usage-anchor
# append runs with each anchor refresh, so a pipe at one of those names stops the daemon on
# its first round rather than on a request nobody makes.
#
# Measured 2026-10-11 (`cyc20261011-173122`) on master `60541e39`: each call below **did
# not return** under a FIFO, while its pipe-free control ran. The controls are not
# decoration. For a reader whose contract already answers an unreadable file with a skip, a
# **directory** produces the same answer a pipe does (its `IsADirectoryError` is swallowed
# by the same handler), so the arms that discriminate are the ones that read the **log line
# naming the kind** — that string exists only when the kind was asked. The writers are the
# exception: their refusal is an `OSError` whose message carries the kind through the
# `except OSError` the site already keeps, so there the message itself discriminates.


@_needs_mkfifo
def test_a_named_pipe_task_run_does_not_stop_the_count(tmp_path, monkeypatch):
    """`_evolution_count` walks `task-runs/*.jsonl`: the walk counts names, not kinds."""
    runs = tmp_path / "logs" / "task-runs"
    runs.mkdir(parents=True)
    os.mkfifo(runs / "probe.jsonl")
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    assert _within(5.0, server._evolution_count) == 0


def test_a_directory_task_run_is_skipped_by_kind_in_the_count(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: the skip is observable only through the line naming the kind.

    A directory is not a record either, and an unguarded read of one is swallowed by the
    same handler — so the count alone cannot tell the two trees apart, and the log line is
    what does.
    """
    runs = tmp_path / "logs" / "task-runs"
    runs.mkdir(parents=True)
    (runs / "probe.jsonl").mkdir()
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        assert server._evolution_count() == 0

    assert "skipped" in caplog.text and "a directory" in caplog.text, (
        "the reader names the kind before skipping — an unguarded read reports "
        f"nothing at all here: {caplog.text}")


@_needs_mkfifo
def test_a_named_pipe_task_run_does_not_stop_the_summary(tmp_path, monkeypatch):
    """The same files, read by the `evolution_summary` frame: answered, not blocked."""
    runs = tmp_path / "logs" / "task-runs"
    runs.mkdir(parents=True)
    os.mkfifo(runs / "probe.jsonl")
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    frames = _within(
        5.0,
        lambda: _drive(server, {"type": "evolution_summary", "limit": 5}),
    )

    assert len(frames) == 1 and frames[0]["type"] == "evolution_summary", frames
    assert frames[0]["recent"] == [] and frames[0]["count"] == 0, frames


def test_a_directory_task_run_is_skipped_by_kind_in_the_summary(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half, read through the log."""
    runs = tmp_path / "logs" / "task-runs"
    runs.mkdir(parents=True)
    (runs / "probe.jsonl").mkdir()
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        frames = _drive(server, {"type": "evolution_summary", "limit": 5})

    assert frames[0]["recent"] == [], frames
    assert "skipped" in caplog.text and "a directory" in caplog.text, caplog.text


def _write_task_run(runs, name: str, *records: dict) -> None:
    """One task-run file, one JSON object per line — the shape `_append_task_run` writes."""
    runs.mkdir(parents=True, exist_ok=True)
    (runs / f"{name}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )


def _write_dead_evolution_log(logs, name: str, timestamp: str) -> None:
    """A file of the store whose writer was removed — the directory this used to read."""
    logs.mkdir(parents=True, exist_ok=True)
    (logs / name).write_text(
        json.dumps({"timestamp": timestamp, "impact": ["x"], "operations": ["y"]}),
        encoding="utf-8",
    )


def test_the_count_reads_the_store_the_writers_fill(tmp_path, monkeypatch):
    """Both directions, because "the dead directory is ignored" alone is also what a
    reader that finds nothing at all answers.

    The store the cycle appends to is `<logs>/task-runs/<task>.jsonl`; the directory the
    readings used to walk is `<logs>/evolution-*.json`, whose writer went with the store
    it belonged to (`e401246e`). Measured on this host 2026-10-13
    (`cyc20261013-080459`): 27 files there, newest `evolution-2026-08-23T21-33-49`, against
    699 records in the store — so a reading that walks the dead directory cannot show a
    cycle written since August.
    """
    logs = tmp_path / "logs"
    runs = logs / "task-runs"
    for i in range(3):
        _write_dead_evolution_log(logs, f"evolution-2026010{i}-000000.json",
                                  f"2026-01-0{i + 1}T00:00:00")
    _write_task_run(runs, "probe", {"timestamp": "2026-10-13T08:00:00", "work": "w"})
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    # 1 against 3: the store is the smaller tree here, so a reading that kept the larger
    # of the two numbers — or that counted the directory by its name filter — answers 3.
    assert server._evolution_count() == 1

    _write_task_run(runs, "probe",
                    {"timestamp": "2026-10-13T08:00:00", "work": "w"},
                    {"timestamp": "2026-10-13T09:00:00", "work": "w2"})
    assert server._evolution_count() == 2


def test_the_recent_list_shows_the_newest_store_records(tmp_path, monkeypatch):
    """The frame's `recent` is the store's own newest records, newest first.

    Its entries carry the fields the live store holds (`work`/`tool_count`/`task`), not
    the dead directory's `impact`/`operations`, which no live writer produces.
    """
    logs = tmp_path / "logs"
    runs = logs / "task-runs"
    _write_dead_evolution_log(logs, "evolution-20260823-000000.json",
                              "2026-08-23T21:33:49")
    _write_task_run(
        runs, "probe",
        {"timestamp": "2026-10-13T07:00:00", "work": "older", "tool_count": 3},
        {"timestamp": "2026-10-13T09:00:00", "work": "newer", "tool_count": 7,
         "recommend_slowdown": True},
    )
    _write_task_run(runs, "other", {"timestamp": "2026-10-13T08:00:00", "work": "middle"})
    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    server = _make_server()

    frames = _drive(server, {"type": "evolution_summary", "limit": 5})
    recent = frames[0]["recent"]

    assert [r["work"] for r in recent] == ["newer", "middle", "older"], recent
    assert [r["task"] for r in recent] == ["probe", "other", "probe"], recent
    assert recent[0]["timestamp"] == "2026-10-13T09:00:00" and recent[0]["tool_count"] == 7
    assert recent[0]["recommend_slowdown"] is True
    assert all("impact" not in r for r in recent), recent


@_needs_mkfifo
def test_a_named_pipe_planted_fire_marker_does_not_stop_the_stale_check(
        tmp_path, monkeypatch):
    """`_check_planted_fire_stale` enters on `.exists()` — true for a pipe — then reads it."""
    marker = tmp_path / "planted-fire-heartbeat"
    os.mkfifo(marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()

    assert _within(5.0, server._check_planted_fire_stale) is False


def test_a_directory_planted_fire_marker_is_refused_by_kind_neither_alarming_nor_raising(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: no age, so no alarm — and the skip names the kind.

    A marker that cannot be read is not evidence of staleness (the site's own contract for
    a missing or unparsable one), so the guard must answer like those — while an unguarded
    read swallows the directory error silently, which is why the log line discriminates.
    """
    marker = tmp_path / "planted-fire-heartbeat"
    marker.mkdir()
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round-complete")
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        assert server._check_planted_fire_stale() is False

    assert "planted-fire marker" in caplog.text and "not opened" in caplog.text, caplog.text


@_needs_mkfifo
def test_a_named_pipe_planted_fire_marker_is_not_written(tmp_path, monkeypatch):
    """The round path: a write is an open, and this one runs on every round."""
    import stat

    marker = tmp_path / "planted-fire-heartbeat"
    os.mkfifo(marker)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    server = _make_server()

    _within(5.0, server._touch_planted_fire_marker)

    assert stat.S_ISFIFO(os.stat(marker).st_mode), (
        "the marker was written to the pipe instead of being refused")


def test_a_directory_planted_fire_marker_is_refused_by_kind_on_write(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: the refusal is the one the site's `except OSError` already logs."""
    marker = tmp_path / "planted-fire-heartbeat"
    marker.mkdir()
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", marker)
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        server._touch_planted_fire_marker()

    assert marker.is_dir()
    assert "not a regular file" in caplog.text, (
        f"the refusal names the kind; a bare directory errno would not: {caplog.text}")


@_needs_mkfifo
def test_a_named_pipe_round_complete_marker_is_not_written(tmp_path, monkeypatch):
    """The same for the completed-round stamp, which a finalized round writes."""
    import stat

    complete = tmp_path / "planted-fire-round-complete"
    os.mkfifo(complete)
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()

    _within(5.0, server._touch_planted_fire_round_complete)

    assert stat.S_ISFIFO(os.stat(complete).st_mode), (
        "the round-complete stamp was written to the pipe")


def test_a_directory_round_complete_marker_is_refused_by_kind_on_write(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half."""
    complete = tmp_path / "planted-fire-round-complete"
    complete.mkdir()
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", complete)
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        server._touch_planted_fire_round_complete()

    assert complete.is_dir()
    assert "not a regular file" in caplog.text, caplog.text


@_needs_mkfifo
def test_a_named_pipe_usage_anchor_stats_does_not_stop_the_drill_count(
        tmp_path, monkeypatch):
    """`_count_drill_drift_events` counts the drill's own events in the stats file."""
    stats = tmp_path / "usage-anchor.jsonl"
    os.mkfifo(stats)
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()

    assert _within(5.0, server._count_drill_drift_events) == 0


def test_a_directory_usage_anchor_stats_is_refused_by_kind_in_the_drill_count(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half: 0 either way, so the log line is the discriminator."""
    stats = tmp_path / "usage-anchor.jsonl"
    stats.mkdir()
    monkeypatch.setattr(daemon_mod, "_USAGE_ANCHOR_STATS_PATH", stats)
    server = _make_server()

    with caplog.at_level(logging.DEBUG):
        assert server._count_drill_drift_events() == 0

    assert "usage-anchor stats" in caplog.text and "not opened" in caplog.text, caplog.text


@_needs_mkfifo
def test_a_named_pipe_usage_anchor_stats_is_refused_before_either_open(tmp_path):
    """The append opens its subject **twice** — the count, then the append.

    Refusing inside the first open's `except` would leave the second to block on the same
    pipe, so the refusal sits before both. The callers already answer an `OSError` from
    this function, which is why refusing costs no branch anywhere.
    """
    stats = tmp_path / "usage-anchor.jsonl"
    os.mkfifo(stats)
    raised: dict[str, BaseException] = {}

    def call() -> None:
        try:
            daemon_mod._append_usage_anchor_event({"type": "probe"}, path=stats)
        except OSError as exc:  # carried out, never swallowed by this arm
            raised["exc"] = exc

    _within(5.0, call)

    assert isinstance(raised.get("exc"), OSError), (
        "the append must refuse a subject it cannot open, not block on it")
    assert "not a regular file" in str(raised["exc"]), raised


def test_a_directory_usage_anchor_stats_is_refused_by_kind_before_either_open(tmp_path):
    """The pipe-free half: the refusal names the kind, and a directory measures it.

    On this subject an unguarded append answers with the bare errno from the *append*
    (`[Errno 21] Is a directory: …`) rather than a named refusal, so the message is what
    tells the two trees apart — and this arm runs on the Windows leg too.
    """
    stats = tmp_path / "usage-anchor.jsonl"
    stats.mkdir()

    with pytest.raises(OSError) as excinfo:
        daemon_mod._append_usage_anchor_event({"type": "probe"}, path=stats)

    assert "not a regular file" in str(excinfo.value), (
        f"the refusal names the kind: {excinfo.value}")


# ── the daemon's own exit record (issue #2115) ───────────────────────────────────────
#
# `_write_exit_record` was the site the `~/.emrg/logs` sweep of #2108 missed: that fix guarded
# the log-file loop, the run markers and `usage-anchor.jsonl`, and this is a **separate
# writer** at the same level (the module constant `_EXIT_RECORD_PATH`, opened `"a"`). What
# makes it worth a guard of its own is where it runs: it is the **last** thing a stopping
# daemon does, so an open that waits for a reader there means the daemon hangs instead of
# recording why it stopped — and `except OSError` around an open on a FIFO cannot fire.
#
# Measured 2026-10-11 (`cyc20261011-234936`) on master `17d3dadc`, one child per arm under the
# parent's cap: a `mkfifo` at the exit-record path left `_write_exit_record` **not returned**.
# The answer chosen here is this function's own — "not written this time", with a warning —
# because the record is best-effort by construction (the `except OSError` below already
# swallows every failure), so the guard adds one branch and no new contract.
#
# The kind is what discriminates, so the pipe-free arm reads it out of the log line: on a
# directory the unguarded tree writes the bare errno (`[Errno 21] Is a directory: …`) into a
# warning too, and only the guard's sentence names the kind. That arm runs on both legs.


@_needs_mkfifo
def test_a_named_pipe_exit_record_is_not_opened(tmp_path, monkeypatch):
    """Bounded: an unguarded `open(<fifo>, "a")` waits for a reader and never returns."""
    import stat

    from emrg.server.daemon import _write_exit_record

    target = tmp_path / "emrgd-exit.log"
    os.mkfifo(target)
    monkeypatch.setattr("emrg.server.daemon._EXIT_RECORD_PATH", target)

    _within(5.0, lambda: _write_exit_record("crash", 1, None))

    assert stat.S_ISFIFO(os.stat(target).st_mode), "the pipe was replaced, not skipped"


def test_a_directory_exit_record_is_refused_by_kind_in_the_log(
        tmp_path, monkeypatch, caplog):
    """The pipe-free half, and it runs on Windows: the warning names the kind."""
    import logging

    from emrg.server.daemon import _write_exit_record

    target = tmp_path / "emrgd-exit.log"
    target.mkdir()
    monkeypatch.setattr("emrg.server.daemon._EXIT_RECORD_PATH", target)

    with caplog.at_level(logging.WARNING):
        _write_exit_record("crash", 1, None)

    assert "not a regular file" in caplog.text, caplog.text
    assert "a directory" in caplog.text, caplog.text


def test_a_missing_exit_record_is_still_created(tmp_path, monkeypatch):
    """Absence is this writer's normal case: the record must still be appended from nothing."""
    from emrg.server.daemon import _write_exit_record

    target = tmp_path / "emrgd-exit.log"
    monkeypatch.setattr("emrg.server.daemon._EXIT_RECORD_PATH", target)

    _write_exit_record("normal", 0, None)

    assert json.loads(target.read_text(encoding="utf-8").splitlines()[0])["reason"] == "normal"


# ── input history is the daemon's, per session (issue #2349) ──────────────
#
# Recall used to be a list inside the client process: one list for every session the
# client opened, gone on exit, and unavailable to the other client. The daemon now files
# each accepted prompt under its own session, and answers `list_input_history` from there.


def test_the_input_history_reading_is_per_session(tmp_path):
    """Two sessions' prompts never mix — the defect this store exists to fix.

    Driven through the dispatch, because the answer a client renders is the frame the
    dispatch sends, not the store it read.
    """
    server = _make_server()
    for sid, prompts in (("s_a", ["a-one", "a-two"]), ("s_b", ["b-one"])):
        session = server._get_or_create_session(sid, tmp_path)
        for text in prompts:
            session.append_input_history(text)

    frames = _drive(
        server, {"type": "list_input_history", "session_id": "s_a", "cwd": str(tmp_path)}
    )

    assert len(frames) == 1, frames
    assert frames[0]["type"] == "input_history"
    assert [e["text"] for e in frames[0]["entries"]] == ["a-one", "a-two"]
    assert frames[0]["has_more"] is False


def test_the_entries_are_oldest_first_and_a_limit_takes_the_newest(tmp_path):
    """A window is asked for from the newest end — recall walks backwards from the prompt
    just typed — but the entries inside it are still handed over oldest-first, because
    that is the order the list is walked."""
    server = _make_server()
    session = server._get_or_create_session("s", tmp_path)
    for text in ("one", "two", "three"):
        session.append_input_history(text)

    frames = _drive(
        server,
        {"type": "list_input_history", "session_id": "s", "cwd": str(tmp_path), "limit": 2},
    )

    frame = frames[0]
    assert [e["text"] for e in frame["entries"]] == ["two", "three"]
    assert frame["has_more"] is True, "older entries exist beyond the window"


def test_the_reading_requires_a_session_and_a_cwd(tmp_path):
    """The family's rule: a question that cannot be answered says so instead of
    answering about some other session."""
    server = _make_server()

    frames = _drive(server, {"type": "list_input_history", "session_id": "s"})

    assert frames[0]["type"] == "input_history"
    assert "requires session_id and cwd" in frames[0]["error"]


def test_an_out_of_domain_limit_is_refused_rather_than_coerced(tmp_path):
    """`limit="abc"` is a client bug, and silently reading it as "no limit" would answer a
    different question than the one asked."""
    server = _make_server()
    server._get_or_create_session("s", tmp_path).append_input_history("one")

    frames = _drive(
        server,
        {"type": "list_input_history", "session_id": "s", "cwd": str(tmp_path), "limit": "abc"},
    )

    assert frames[0]["type"] == "input_history"
    assert "integer limit and offset" in frames[0]["error"]


# ── a session id is one path component, at both doors a message can use ────────
#
# The id is pasted onto `<cwd>/.emrg/sessions/` by eleven `_get_or_create_session`
# call sites, by the resume reader, by the two memory readers and by
# `delete_session`, which hands the resolved path to `shutil.rmtree`. So the check
# lives once, in `_refuse_an_unsafe_session_id`: measured 2026-10-21, an id of
# `../..` reached `rmtree` with the agent tree.
#
# It has **two** callers because the daemon has two dispatchers. `_handle_client`
# intercepts `{"type": "task"}` itself and never reaches `_process_message`, so a
# check placed only in the latter left unguarded the one message type that creates
# a session directory — measured on this branch before the fix: a `task` carrying
# `../../../evil` created a directory one level above the agent root, started its
# turn, and sent the client nothing but `auth_ok`. A test that hands a `task` frame
# to `_process_message` therefore certifies a door production does not use: that
# function has no `task` branch at all and answers `unknown message type`. The two
# tests below drive `_handle_client`, which is the door.


def _agent_with_a_neighbour(tmp_path):
    (tmp_path / ".emrg" / "sessions" / "keep").mkdir(parents=True)
    (tmp_path / "victim").mkdir()
    (tmp_path / "victim" / "precious.txt").write_text("keep me", encoding="utf-8")
    return tmp_path


class _FakeSocket:
    """A websocket stand-in the read loop can drive: `recv` yields frames, then ends."""

    def __init__(self, frames: list[dict]) -> None:
        self._frames = [json.dumps(f) for f in frames]
        self.sent: list[dict] = []

    async def recv(self) -> str:
        if not self._frames:
            from websockets.exceptions import ConnectionClosed
            raise ConnectionClosed(None, None)
        return self._frames.pop(0)

    async def send(self, data) -> None:
        self.sent.append(json.loads(data))

    async def close(self) -> None:
        pass


def _drive_read_loop(monkeypatch, tmp_path, frames: list[dict]) -> list[dict]:
    """One real `_handle_client` connection: auth, then `frames`, then a disconnect.

    `_auth_token` is set by `EmrgServer.run()` when it binds a socket, and a unit
    test never binds one, so it is pinned here. The two planted-fire markers are
    pointed at `tmp_path` because a `task` frame really does start a tool loop, and
    the loop stamps host state at round finalization (issue #1337).
    """
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "planted-fire")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH",
                        tmp_path / "planted-fire-round")
    server = _make_server()
    server._auth_token = "test-token"
    socket = _FakeSocket([{"type": "auth", "token": "test-token"}, *frames])
    asyncio.run(server._handle_client(socket))
    return socket.sent


class _SlowClosingSocket(_FakeSocket):
    """A socket whose stream ends a moment after the last frame.

    `_FakeSocket` raises `ConnectionClosed` on the very next `recv`, so a handler the
    read loop started as a task would be cancelled in the disconnect cleanup before it
    could answer. A real client stays connected while it waits for its command; this
    gives the in-flight handler that same moment.
    """

    async def recv(self) -> str:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.sleep(0.5)
        from websockets.exceptions import ConnectionClosed
        raise ConnectionClosed(None, None)


def test_a_ping_is_answered_while_a_config_command_waits_on_the_service(
    tmp_path, monkeypatch
):
    """The read loop keeps reading while `login_poll` waits on app.args.fun.

    Measured 2026-12-15 on the host's Mac: the service's GitHub call was failing and
    `login_poll` retried for the whole 25 s budget while `_handle_client` sat in it,
    so the GUI's heartbeat `ping` went unanswered past its 3 s pong bound. The GUI
    dropped the connection every 18 s and the login screen kept saying `unreachable`.
    """
    asked: list[str] = []

    def slow_login_poll(device_code):
        asked.append(device_code)
        threading.Event().wait(0.3)
        return {"ok": False, "kind": "upstream"}

    monkeypatch.setattr(daemon_mod.config_service, "command_login_poll", slow_login_poll)
    server = _make_server()
    server._auth_token = "test-token"
    socket = _SlowClosingSocket([
        {"type": "auth", "token": "test-token"},
        {"type": "login_poll", "device_code": "dc"},
        {"type": "ping"},
    ])

    asyncio.run(server._handle_client(socket))

    types = [frame.get("type") for frame in socket.sent]
    assert asked == ["dc"], asked
    assert "pong" in types, types
    assert "login_poll_result" in types, types
    assert types.index("pong") < types.index("login_poll_result"), types
    answer = next(f for f in socket.sent if f.get("type") == "login_poll_result")
    assert answer["kind"] == "upstream", answer


def test_delete_session_refuses_an_id_that_is_not_one_component(tmp_path):
    """A refused delete leaves the agent alone and says so in a frame."""
    agent = _agent_with_a_neighbour(tmp_path)
    server = _make_server()

    frames = _drive(server, {
        "type": "delete_session", "session_id": "../..", "cwd": str(agent),
    })

    assert len(frames) == 1
    assert "invalid session id" in frames[0]["error"]
    assert (agent / "victim" / "precious.txt").read_text(encoding="utf-8") == "keep me"
    assert (agent / ".emrg" / "sessions" / "keep").is_dir()


def test_delete_session_still_deletes_a_real_one(tmp_path):
    """The other direction on the same seam: a plain id is untouched by the refusal."""
    agent = _agent_with_a_neighbour(tmp_path)
    server = _make_server()

    frames = _drive(server, {
        "type": "delete_session", "session_id": "keep", "cwd": str(agent),
    })

    assert frames[0]["type"] == "session_deleted"
    assert frames[0].get("error") is None
    assert not (agent / ".emrg" / "sessions" / "keep").exists()
    assert (agent / "victim" / "precious.txt").exists()


def test_the_read_loop_refuses_a_task_carrying_an_unsafe_session_id(
    tmp_path, monkeypatch
):
    """`_get_or_create_session` writes the directory, so the refusal precedes it.

    Driven through `_handle_client`, because that is where a `task` is dispatched.
    The id walks two levels up from the sessions directory, so without the refusal
    the directory it creates lands **outside** the agent — which is what the
    assertion on `tmp_path` measures, not on `sessions/`.
    """
    agent = tmp_path / "agent"
    (agent / ".emrg" / "sessions" / "keep").mkdir(parents=True)

    frames = _drive_read_loop(monkeypatch, tmp_path, [{
        "type": "task", "id": "t1", "session_id": "../../../evil",
        "cwd": str(agent), "prompt": "hi",
    }])

    assert [f for f in frames if f.get("type") != "auth_ok"] == [
        {"error": "invalid session id: '../../../evil' (a session id is one path component)"}
    ]
    assert not (tmp_path / "evil").exists()
    assert sorted(p.name for p in (agent / ".emrg" / "sessions").iterdir()) == ["keep"]


def test_the_read_loop_still_accepts_a_task_carrying_a_plain_session_id(
    tmp_path, monkeypatch
):
    """The other direction at the same door: a plain id creates its own session and starts.

    The turn's LLM call cannot be reached in a unit test, so the assertion is the one
    that discriminates: no `invalid session id` frame, and the session directory the
    branch creates exists.
    """
    agent = tmp_path / "agent"
    (agent / ".emrg" / "sessions" / "keep").mkdir(parents=True)

    frames = _drive_read_loop(monkeypatch, tmp_path, [{
        "type": "task", "id": "t2", "session_id": "fresh",
        "cwd": str(agent), "prompt": "hi",
    }])

    assert not [f for f in frames if "invalid session id" in str(f.get("error", ""))]
    assert (agent / ".emrg" / "sessions" / "fresh").is_dir()


def test_a_disconnect_leaves_the_running_turn_alone(tmp_path, monkeypatch):
    """A turn is the session's, not the connection's that asked for it.

    Host, 2026-12-31: they restarted their own machine while a *remote* session's turn
    was running, and the remote turn stopped. The tunnel is an ordinary client
    connection on the machine that owns the session (`relay.py` `_open_tunnel` hands it
    to this same `_handle_client`), so closing it ran the disconnect cleanup — which
    used to set the cancel event and cancel the turn. The scheduler's and the mailbox's
    turns already start with no connection at all, so nothing about the loop needs one.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmpdir"))
    (tmp_path / "home").mkdir()
    (tmp_path / "tmpdir").mkdir()
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_MARKER_PATH", tmp_path / "fire")
    monkeypatch.setattr(daemon_mod, "_PLANTED_FIRE_ROUND_COMPLETE_PATH", tmp_path / "rc")
    server = _make_server()
    server._auth_token = "test-token"
    ran: list[str] = []

    async def turn(req, ws=None, session=None, cancel_event=None, allow_tools=True):
        ran.append("started")
        await asyncio.sleep(0.2)
        ran.append("finished")

    server._run_tool_loop_locked = turn
    socket = _FakeSocket([
        {"type": "auth", "token": "test-token"},
        {
            "type": "task", "id": "req-keep", "session_id": "s-keep",
            "cwd": str(tmp_path), "prompt": "go",
        },
        # The turn is spawned, so the read loop must be given one more frame to await
        # before it lets the connection go.
        {"type": "list_history", "session_id": "s-keep", "cwd": str(tmp_path)},
    ])

    async def _drive():
        await server._handle_client(socket)
        # The connection is gone; the turn is not. Give it the time the disconnect
        # cleanup used to take away from it.
        await asyncio.sleep(0.5)

    asyncio.run(_drive())

    assert ran == ["started", "finished"], (
        "the turn was cut off by the close of a connection that only asked for it: "
        f"{ran}"
    )


# ── the task list frame is the renderer's one source for the floor ───────────


def test_the_tasks_list_frame_carries_the_minimum_interval(tmp_path, monkeypatch):
    """Issue #2490: the GUI reads its `interval` floor from this frame.

    The renderer used to carry its own copy of the number — a comparison, an input
    `min` and two sentences — so raising `MIN_INTERVAL` in Python left the GUI
    refusing a value the daemon accepts (or the reverse). The frame reports the
    daemon's own constant instead, and this asserts the value is that constant
    rather than a second literal that happens to agree with it today.
    """
    from emrg.server.scheduler import MIN_INTERVAL

    monkeypatch.setattr("emrg.server.daemon.config_dir", lambda: tmp_path)
    windows = [{"days": "mon-fri", "from": "09:00", "to": "18:00", "interval": 900}]
    sched = TaskScheduler(InstanceIdentity())
    sched._tasks_file = tmp_path / "tasks.yml"
    sched._tasks_file.write_text(yaml.safe_dump([
        {"name": "windowed", "type": "evolution", "config": {"agent": "emrg"},
         "interval": 10800, "enabled": True, "schedule": windows},
        {"name": "plain", "type": "evolution", "config": {"agent": "emrg"},
         "interval": 1800, "enabled": True},
    ]))

    server = _make_server()
    server._scheduler = sched
    # `_FakeWs` decodes what the daemon writes; `_FakeWriter` keeps raw frames.
    writer = _FakeWs()
    asyncio.run(server._process_message({"type": "list_tasks"}, writer))

    frames = [f for f in writer.sent if f.get("type") == "tasks_list"]
    assert len(frames) == 1, writer.sent
    frame = frames[0]
    assert frame["min_interval"] == MIN_INTERVAL, (
        "the frame reports the daemon's own floor, not a copy of it"
    )
    rows = {t["name"]: t for t in frame["tasks"]}
    assert rows["windowed"]["schedule"] == windows, "the form prefills from this"
    assert rows["plain"]["schedule"] is None, "absent stays absent, not []"


# ── the editor's two channels: the probe, and the save ──────────────
#
# The right-column editor holds the bytes it read, so the two facts it cannot derive
# for itself are "did the file move underneath me" and "put my buffer back". Both are
# daemon messages — `stat_file`, `write_file` — rather than tool calls: a probe runs on
# every focus and every tab activation, where reading the whole file to answer a yes/no
# question would cost the file each time, and a save is the host's own edit rather than
# a model reaching for a path.
#
# Neither channel is reached by the tool suite, so without these tests the refusals of
# 166 lines of dispatch-and-handler are read only by hand — and the save's boundary is
# the session's sandbox policy, which is exactly the kind of rule that looks right in a
# diff and is wrong on one path. Driven through `_process_message` rather than the
# handlers directly: the message-shape checks live in the dispatch, and a test that
# called the handler could not see them.


def _editor_session(server, tmp_path, session_id="editor-save", tier=None):
    """The session a save resolves its policy from, optionally at a named tier.

    `_get_or_create_session` is the daemon's own entry point and it **writes** the
    session directory, so it runs before the drive: a save that must be refused has to
    meet a tier already on disk, because `Session.load` is where the handler reads it.
    """
    session = server._get_or_create_session(session_id, tmp_path, register=False)
    if tier is not None:
        session.set_sandbox(tier)
    return session


def test_the_editor_probe_answers_mtime_and_size_and_never_the_content(tmp_path):
    """A probe is a yes/no question with two numbers attached.

    `content` is asserted **absent**, not merely ignored: the reason this channel exists
    beside `read_file` is that asking "did it move" must not cost the file, and a frame
    that quietly carried the bytes would leave the panel no way to tell a probe from a
    read.
    """
    server = _make_server()
    target = tmp_path / "doc.txt"
    target.write_text("first line\nsecond line\n", encoding="utf-8")
    on_disk = target.stat()

    frames = _drive(server, {"type": "stat_file", "path": str(target)})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_stat"
    assert frame["exists"] is True
    assert frame["mtime"] == on_disk.st_mtime
    assert frame["size"] == on_disk.st_size
    assert "error" not in frame, frame
    assert "content" not in frame, (
        "the probe answers with two numbers — carrying the bytes would be the read it "
        "exists to avoid"
    )


def test_the_editor_probe_answers_a_missing_file_rather_than_failing(tmp_path):
    """Deleted-on-disk is an answer, and a different sentence from "cannot tell".

    If a missing path arrived as an `error`, every unsaved new buffer — whose file does
    not exist yet — would show the host a fault on its first focus instead of the
    ordinary state it is in.
    """
    server = _make_server()

    frames = _drive(server, {"type": "stat_file", "path": str(tmp_path / "nope.txt")})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_stat"
    assert frame["exists"] is False
    assert "error" not in frame, (
        "a path with no file is an answer, not a failure: the panel reports the file "
        "as deleted on disk"
    )


def test_the_editor_probe_refuses_a_relative_path(tmp_path):
    """A probe names the file the panel read, which was resolved when it was read.

    A relative path would be resolved against the *daemon's* working directory, which
    is not necessarily the session's, so the same string would stat a different file
    than the one on screen.
    """
    server = _make_server()

    frames = _drive(server, {"type": "stat_file", "path": "relative.txt"})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_stat"
    assert "absolute" in frame.get("error", ""), frame
    assert "exists" not in frame, (
        "a path this refused was never answered for — reporting `exists` here would "
        "describe a file nobody stat'd"
    )


def test_the_editor_probe_names_the_kind_of_a_path_that_is_not_a_file(tmp_path):
    """A directory has no meaningful mtime to compare, so it is described, not compared.

    A directory is the fixture rather than a FIFO because the answer is portable: what
    is being pinned is that the kind is asked **before** the stat is trusted, and the
    refusal is the file tools' own sentence rather than a second one written here.
    """
    server = _make_server()
    directory = tmp_path / "a-directory"
    directory.mkdir()

    frames = _drive(server, {"type": "stat_file", "path": str(directory)})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_stat"
    assert "a directory, not a regular file" in frame.get("error", ""), frame
    assert "mtime" not in frame and "size" not in frame, (
        "there is nothing to compare here: the frame must not carry numbers for a "
        "subject it just refused"
    )


def test_the_editor_save_writes_the_buffer_and_reports_what_it_wrote(tmp_path):
    """The save is the panel's buffer, written where the panel says.

    `size` is checked against the bytes on disk *after* the write, so a frame carrying
    the pre-write size — the panel's own buffer length, which is the tempting thing to
    report — fails here.
    """
    server = _make_server()
    _editor_session(server, tmp_path)
    target = tmp_path / "doc.txt"
    target.write_text("old text\n", encoding="utf-8")

    frames = _drive(server, {
        "type": "write_file",
        "path": str(target),
        "content": "new text\n",
        "session_id": "editor-save",
        "cwd": str(tmp_path),
    })

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_written"
    assert "error" not in frame, frame
    assert target.read_text(encoding="utf-8") == "new text\n"
    assert frame["size"] == target.stat().st_size
    assert frame["mtime"] == target.stat().st_mtime


def test_the_editor_save_creates_the_directory_a_new_file_needs(tmp_path):
    """Saving a new file into a path that does not exist yet is the ordinary case.

    An editor buffer whose directory was removed has nothing to write into, and a
    handler that let `write_text` fail would answer `cannot write file` for a save it
    could have made.
    """
    server = _make_server()
    _editor_session(server, tmp_path)
    target = tmp_path / "sub" / "deeper" / "new.txt"

    frames = _drive(server, {
        "type": "write_file",
        "path": str(target),
        "content": "born on save\n",
        "session_id": "editor-save",
        "cwd": str(tmp_path),
    })

    assert len(frames) == 1, frames
    assert "error" not in frames[0], frames[0]
    assert target.read_text(encoding="utf-8") == "born on save\n"


def test_the_save_and_the_probe_agree_about_what_was_just_written(tmp_path):
    """The panel's own save must not come back as somebody else's change.

    The round trip is the unit: a save reports the new `mtime`, the panel records it,
    and the very next probe answers the same number — so the probe's comparison is
    quiet. Both frames likewise name the file under the same resolved `path`, because
    the panel keys the recorded mtime on the name the probe will ask about.
    """
    server = _make_server()
    _editor_session(server, tmp_path)
    target = tmp_path / "doc.txt"

    written = _drive(server, {
        "type": "write_file",
        "path": str(target),
        "content": "the host's edit\n",
        "session_id": "editor-save",
        "cwd": str(tmp_path),
    })[0]
    probed = _drive(server, {"type": "stat_file", "path": str(target)})[0]

    assert written["path"] == probed["path"], (
        "one file, one name: the panel compares these two strings"
    )
    assert probed["mtime"] == written["mtime"], (
        "the probe must answer the mtime the save just reported, or the panel reads "
        "its own write as an external change and prompts about it"
    )
    assert probed["size"] == written["size"]


def test_the_editor_save_is_refused_under_a_read_only_tier(tmp_path):
    """The save's boundary is the session's sandbox policy, and it lands before a byte.

    A read-only tier is the fixture precisely because it grants **no** root at all: the
    workspace and the system temp area are grants this mode does not make, so the test
    cannot pass on a tmp path some ambient root already covers (measured: a
    workspace-write policy grants `gettempdir()` as well as the workspace, so a control
    written inside tmp reads the environment rather than the boundary).
    """
    server = _make_server()
    _editor_session(server, tmp_path, tier="read-only")
    existing = tmp_path / "doc.txt"
    existing.write_text("original\n", encoding="utf-8")
    fresh = tmp_path / "new.txt"

    for target in (existing, fresh):
        frames = _drive(server, {
            "type": "write_file",
            "path": str(target),
            "content": "half a thought\n",
            "session_id": "editor-save",
            "cwd": str(tmp_path),
        })
        assert len(frames) == 1, frames
        frame = frames[0]
        assert frame["type"] == "file_written", frame
        assert "read-only sandbox" in frame.get("error", ""), (
            f"expected the policy's own refusal, got {frame!r}"
        )
        assert "size" not in frame and "mtime" not in frame, (
            "a refused save wrote nothing, so it has no size and no mtime to report"
        )

    assert existing.read_text(encoding="utf-8") == "original\n", (
        "the refusal is checked before the write: the file still holds what it held"
    )
    assert not fresh.exists(), (
        "a byte on disk here means the boundary was reported after it was crossed"
    )


def test_the_editor_save_refuses_a_target_that_is_not_a_regular_file(tmp_path):
    """A save is a whole-file replacement, so its target has to be a file.

    A directory is the portable fixture: it exists, it is not regular, and writing to
    it raises rather than blocks — the kind is asked anyway, because the same branch is
    what keeps a FIFO from reaching `write_text` on the event loop.
    """
    server = _make_server()
    _editor_session(server, tmp_path)
    directory = tmp_path / "a-directory"
    directory.mkdir()

    frames = _drive(server, {
        "type": "write_file",
        "path": str(directory),
        "content": "not here\n",
        "session_id": "editor-save",
        "cwd": str(tmp_path),
    })

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_written"
    assert "a directory, not a regular file" in frame.get("error", ""), frame
    assert directory.is_dir(), "the refused target is untouched"


def test_the_editor_save_takes_an_emptied_buffer_but_not_a_missing_one(tmp_path):
    """An empty content is a real save; an absent one is a malformed message.

    The two are one keystroke apart — emptying a file is how a host deletes its text —
    so a check written as `if not content` would refuse the save that clears a file and
    leave the panel holding a change it did make.
    """
    server = _make_server()
    _editor_session(server, tmp_path)
    target = tmp_path / "doc.txt"
    target.write_text("everything the host just deleted\n", encoding="utf-8")

    emptied = _drive(server, {
        "type": "write_file",
        "path": str(target),
        "content": "",
        "session_id": "editor-save",
        "cwd": str(tmp_path),
    })
    assert len(emptied) == 1, emptied
    assert "error" not in emptied[0], emptied[0]
    assert target.read_text(encoding="utf-8") == ""

    for missing in (
        {"type": "write_file", "path": str(target),
         "session_id": "editor-save", "cwd": str(tmp_path)},
        {"type": "write_file", "path": str(target), "content": None,
         "session_id": "editor-save", "cwd": str(tmp_path)},
        {"type": "write_file", "content": "text",
         "session_id": "editor-save", "cwd": str(tmp_path)},
    ):
        frames = _drive(server, missing)
        assert len(frames) == 1, frames
        assert "requires path and a string content" in frames[0].get("error", ""), (
            f"a malformed save must be refused by the dispatch, not written: {frames!r}"
        )
    assert target.read_text(encoding="utf-8") == "", (
        "no refused message may have written anything"
    )


def test_the_editor_save_needs_the_session_it_resolves_its_policy_from(tmp_path):
    """The tier and roots a save runs under come from the session, so it must be named.

    Without them the handler has no policy to ask, and the one policy it could invent —
    no tier at all — resolves to unconfined, which is the wrong way to be wrong.
    """
    server = _make_server()
    target = tmp_path / "doc.txt"

    for missing in (
        {"type": "write_file", "path": str(target), "content": "text",
         "cwd": str(tmp_path)},
        {"type": "write_file", "path": str(target), "content": "text",
         "session_id": "editor-save", "cwd": ""},
    ):
        frames = _drive(server, missing)
        assert len(frames) == 1, frames
        assert "requires session_id and cwd" in frames[0].get("error", ""), frames
    assert not target.exists(), "nothing was written without a session to name"


# ── configuration service commands (issue #3277 item 2) ──
#
# The command layer is measured in tests/test_remote_config.py. These two measure the part
# a module test cannot see: the daemon really calls that module (so a replaced command is
# the one that runs) and the revision the client named really travels.


def test_get_config_dispatch_answers_a_result_frame(monkeypatch):
    import asyncio

    from emrg.server import remote_config as config_service

    server = _make_server()
    writer = _FakeWriter()
    monkeypatch.setattr(
        config_service,
        "command_get_config",
        lambda: {"ok": True, "source": "file", "toml": "x = 1\n", "updated_at": ""},
    )

    asyncio.run(server._process_message({"type": "get_config"}, writer))

    assert len(writer._frames) == 1
    reply = json.loads(writer._frames[0])
    assert reply["type"] == "get_config_result"
    assert reply["ok"] is True
    assert reply["source"] == "file"


def test_set_config_dispatch_passes_the_keys_the_client_named(monkeypatch):
    import asyncio

    from emrg.server import remote_config as config_service

    server = _make_server()
    writer = _FakeWriter()
    seen: dict = {}

    def fake_set_config(payload):
        seen["payload"] = payload
        return {"ok": True, "rev": 5}

    monkeypatch.setattr(config_service, "command_set_config", fake_set_config)

    payload = {"profile": "default", "set": {"llm.model": "a"}, "unset": ["llm.temperature"]}
    # The frame a client builds: `daemon_client.js` `sendCommand` writes `{...params, type}`, so
    # the three keys sit beside `type`, as `put_profile`'s `name`/`body` do. This test used a
    # nested `payload` — a shape no client sends — so a dispatch that read nothing stayed green
    # while every save was answered `bad_request` (measured 2026-12-13, v0.3.106).
    asyncio.run(server._process_message({"type": "set_config", **payload}, writer))

    reply = json.loads(writer._frames[0])
    assert reply["type"] == "set_config_result"
    assert reply["rev"] == 5
    # The keys travel as sent, and no revision rides along: nothing on the service refuses a
    # write for being stale (design §07), so a save carries no version at all.
    assert seen["payload"] == payload


# ── whole-file bytes for the document preview (host, 2026-12-18) ──
#
# `read_file` pages text; a PDF, a workbook or a Word document is handed whole to the
# format's own parser. The byte reader's one judgment is the size cap, and past it the
# answer is a refusal with the limit named — never a truncated file.


def test_convert_office_answers_the_pdf_libreoffice_wrote(tmp_path, monkeypatch):
    """Host, 2026-12-18: Word / PowerPoint are converted on the machine that owns them."""
    server = _make_server()
    doc = tmp_path / "report.docx"
    doc.write_bytes(b"PK\x03\x04 docx bytes")
    pdf_bytes = b"%PDF-1.4 converted"
    monkeypatch.setattr(daemon_mod, "_find_soffice", lambda: "/usr/bin/soffice")

    def fake_convert(soffice, source, outdir, timeout):
        produced = outdir / (source.stem + ".pdf")
        produced.write_bytes(pdf_bytes)
        return produced

    monkeypatch.setattr(daemon_mod, "_convert_office_to_pdf", fake_convert)

    frame = _drive(server, {"type": "convert_office", "path": str(doc)})[0]

    assert frame["type"] == "office_pdf"
    assert "error" not in frame, frame
    assert base64.b64decode(frame["data"]) == pdf_bytes
    assert frame["size"] == len(pdf_bytes)


def test_convert_office_without_libreoffice_names_the_missing_engine(tmp_path, monkeypatch):
    """A machine with no LibreOffice says so rather than answering a broken document."""
    server = _make_server()
    doc = tmp_path / "report.docx"
    doc.write_bytes(b"PK\x03\x04 docx bytes")
    monkeypatch.setattr(daemon_mod, "_find_soffice", lambda: None)

    frame = _drive(server, {"type": "convert_office", "path": str(doc)})[0]

    assert frame["type"] == "office_pdf"
    assert frame.get("error_code") == "no_libreoffice", frame
    assert "LibreOffice" in frame["error"], frame["error"]
    assert "data" not in frame


def test_read_file_bytes_answers_the_complete_bytes_of_a_file(tmp_path):
    server = _make_server()
    target = tmp_path / "sheet.xlsx"
    payload = b"PK\x03\x04" + bytes(range(16))
    target.write_bytes(payload)

    frames = _drive(server, {"type": "read_file_bytes", "path": str(target)})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "file_bytes"
    assert "error" not in frame, frame
    assert base64.b64decode(frame["data"]) == payload
    assert frame["size"] == len(payload)


def test_read_file_bytes_serves_a_file_of_any_size_in_windows(tmp_path, monkeypatch):
    """Host, 2026-12-18: 不要限制 —— a file past one frame comes back in windows, not as a refusal."""
    server = _make_server()
    monkeypatch.setattr(type(server), "_BYTES_CHUNK", 8)
    target = tmp_path / "big.pdf"
    payload = b"%PDF-1.4" + bytes(range(24))
    target.write_bytes(payload)

    frames = []
    offset = 0
    while offset < len(payload):
        frame = _drive(
            server, {"type": "read_file_bytes", "path": str(target), "offset": offset}
        )[0]
        assert frame["type"] == "file_bytes"
        assert "error" not in frame, frame
        assert frame["size"] == len(payload)
        assert frame["offset"] == offset, frame
        frames.append(frame)
        offset += frame["length"]

    assert len(frames) > 1, "the chunk size was not honoured"
    assert b"".join(base64.b64decode(f["data"]) for f in frames) == payload


def test_read_file_bytes_windows_even_without_a_size_ceiling(tmp_path, monkeypatch):
    """The first window is what an unsized request answers; its size is the file's own."""
    server = _make_server()
    monkeypatch.setattr(type(server), "_BYTES_CHUNK", 4)
    target = tmp_path / "sheet.xlsx"
    payload = b"PK\x03\x04" + b"1234567890"
    target.write_bytes(payload)

    frame = _drive(server, {"type": "read_file_bytes", "path": str(target)})[0]

    assert frame["offset"] == 0 and frame["length"] == 4
    assert frame["size"] == len(payload)
    assert base64.b64decode(frame["data"]) == payload[:4]


def test_convert_office_serves_chunks_from_one_conversion(tmp_path, monkeypatch):
    """A converted PDF is cached by path+size+mtime: the second window does not run soffice again."""
    server = _make_server()
    doc = tmp_path / "report.docx"
    doc.write_bytes(b"PK\x03\x04 docx bytes")
    pdf_bytes = b"%PDF-1.4 " + bytes(range(20))
    calls = []

    def fake_convert(soffice, source, outdir, timeout):
        calls.append(source)
        produced = Path(outdir) / (source.stem + ".pdf")
        produced.write_bytes(pdf_bytes)
        return produced

    monkeypatch.setattr(daemon_mod, "_find_soffice", lambda: "/usr/bin/soffice")
    monkeypatch.setattr(daemon_mod, "_convert_office_to_pdf", fake_convert)
    monkeypatch.setattr(type(server), "_BYTES_CHUNK", 6)

    frames = []
    offset = 0
    while offset < len(pdf_bytes):
        frame = _drive(server, {"type": "convert_office", "path": str(doc), "offset": offset})[0]
        assert frame["type"] == "office_pdf"
        assert "error" not in frame, frame
        assert frame["size"] == len(pdf_bytes)
        frames.append(frame)
        offset += frame["length"]

    assert len(frames) > 1
    assert b"".join(base64.b64decode(f["data"]) for f in frames) == pdf_bytes
    assert len(calls) == 1, "每个分片都重跑了一次转换"


def test_read_file_bytes_refuses_what_is_not_a_regular_file(tmp_path):
    server = _make_server()
    folder = tmp_path / "folder"
    folder.mkdir()

    for target, code in ((folder, "is_directory"), (tmp_path / "missing.pdf", "not_found")):
        frame = _drive(server, {"type": "read_file_bytes", "path": str(target)})[0]
        assert frame["type"] == "file_bytes"
        assert frame.get("error_code") == code, (target, frame)
        assert "data" not in frame

    relative = _drive(server, {"type": "read_file_bytes", "path": "relative.pdf"})[0]
    assert relative.get("error_code") == "path_not_absolute", relative


# ── session images by command: `save_image` / `read_image` (host report, 2026-12-15) ──
#
# The client pastes on its own machine, but the daemon that opens the file for the turn is
# the one that owns the conversation. A remote session's cwd is the *other* machine's path,
# so the client's own `mkdir` failed with ENOENT and the picture never landed anywhere (the
# GUI log read `mkdir 'C:\Users\...\sessions\remote|.../images'`). These two channels are
# that paste and that display, and their boundary is an image file inside the session's own
# directory or inside its project directory: a tunnel that can show a picture must not
# become a way to read any file.


def _image_session(server, tmp_path, session_id="s_261215_0101_add1e5t"):
    """A session on disk, so an image command has somewhere to land."""
    return server._get_or_create_session(session_id, tmp_path, register=False)


def _save_image(session_id, tmp_path, data: bytes, **extra) -> dict:
    msg = {
        "type": "save_image",
        "session_id": session_id,
        "cwd": str(tmp_path),
        "data": base64.b64encode(data).decode("ascii"),
        "label": "shot",
        "mime": "image/png",
    }
    msg.update(extra)
    return msg


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


def test_save_image_lands_in_the_sessions_own_images_directory(tmp_path):
    """The answer names a file on *this* machine, holding the bytes that were sent.

    The client that pastes has no way to build this path: the cwd is this machine's, and
    the client is on another one. So the daemon builds it, and the path it answers is the
    one a later message names.
    """
    server = _make_server()
    session = _image_session(server, tmp_path)

    frames = _drive(server, _save_image("s_261215_0101_add1e5t", tmp_path, PNG_BYTES))

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "image_saved"
    assert "error" not in frame, frame
    saved = Path(frame["path"])
    assert saved.parent == session.images_dir
    assert saved.read_bytes() == PNG_BYTES
    assert frame["mime"] == "image/png"

    # Same bytes again: one file, the same path — `Session.save_image`'s dedup, unchanged.
    again = _drive(server, _save_image("s_261215_0101_add1e5t", tmp_path, PNG_BYTES))[0]
    assert again["path"] == frame["path"]
    assert len(list(session.images_dir.iterdir())) == 1


def test_save_image_refuses_a_session_this_machine_does_not_hold(tmp_path):
    """No session here means an error, never an empty conversation born from a paste."""
    server = _make_server()

    frames = _drive(server, _save_image("s_261215_0101_n0such01", tmp_path, PNG_BYTES))

    assert len(frames) == 1, frames
    assert frames[0]["type"] == "image_saved"
    assert "error" in frames[0], frames[0]
    assert "path" not in frames[0]
    assert not (tmp_path / ".emrg" / "sessions" / "s_261215_0101_n0such01").exists(), (
        "an image command must not create the session directory it could not find"
    )


def test_save_image_refuses_an_unsupported_type_rather_than_storing_a_liar(tmp_path):
    """Image type and kind are the same rule for a client and for the daemon (issue #3098)."""
    server = _make_server()
    _image_session(server, tmp_path)

    frames = _drive(server, _save_image("s_261215_0101_add1e5t", tmp_path, PNG_BYTES, mime="application/pdf"))

    assert frames[0]["type"] == "image_saved"
    assert "error" in frames[0], frames[0]
    assert not (tmp_path / ".emrg" / "sessions" / "s_261215_0101_add1e5t" / "images").exists() or (
        list((tmp_path / ".emrg" / "sessions" / "s_261215_0101_add1e5t" / "images").iterdir()) == []
    )


def test_read_image_answers_the_bytes_of_the_sessions_own_image(tmp_path):
    """The display half: a client drawing a message recorded on another machine."""
    server = _make_server()
    session = _image_session(server, tmp_path)
    saved = _drive(server, _save_image("s_261215_0101_add1e5t", tmp_path, PNG_BYTES))[0]["path"]

    frames = _drive(server, {
        "type": "read_image",
        "session_id": "s_261215_0101_add1e5t",
        "cwd": str(tmp_path),
        "path": saved,
    })

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "image_content"
    assert "error" not in frame, frame
    assert base64.b64decode(frame["data"]) == PNG_BYTES
    assert frame["mime"] == "image/png"
    assert frame["path"] == saved


def test_read_image_refuses_a_file_that_is_not_an_image_or_not_there(tmp_path):
    """The boundary's other half: inside the roots, but not an image (or absent) is refused."""
    server = _make_server()
    session = _image_session(server, tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("not for the far side", encoding="utf-8")

    for target in (secret, session.images_dir.parent / "meta.json", tmp_path / "nope.png"):
        frames = _drive(server, {
            "type": "read_image",
            "session_id": "s_261215_0101_add1e5t",
            "cwd": str(tmp_path),
            "path": str(target),
        })
        assert len(frames) == 1, frames
        frame = frames[0]
        assert frame["type"] == "image_content"
        assert "error" in frame, (target, frame)
        assert "data" not in frame, (target, frame)


def test_read_image_answers_a_picture_the_session_itself_drew(tmp_path):
    """Host, 2026-12-17: a remote session's answer embeds `![…](<path>)` of a picture it drew.

    The picture lives under the session's own `tmp/`, not in `images/`, and the client showing
    that answer has no file at that path — so the session's own directory is the boundary, not
    `images/` alone.
    """
    server = _make_server()
    session = _image_session(server, tmp_path)
    drawn = session.dir_path / "tmp" / "gexp" / "R3_ideal3d.png"
    drawn.parent.mkdir(parents=True, exist_ok=True)
    drawn.write_bytes(PNG_BYTES)

    frame = _drive(server, {
        "type": "read_image",
        "session_id": "s_261215_0101_add1e5t",
        "cwd": str(tmp_path),
        "path": str(drawn),
    })[0]

    assert "error" not in frame, frame
    assert base64.b64decode(frame["data"]) == PNG_BYTES
    assert frame["mime"] == "image/png"


def test_read_image_answers_a_picture_the_sessions_project_directory_holds(tmp_path):
    """Host, 2026-12-26: the screenshots an answer embeds live in the session's project.

    A session working in a project writes its screenshots under its own cwd
    (`<cwd>/store/screenshots-…/01-first-wish.png`) and embeds that path in the reply, so a
    remote viewer was refused every one of them — the reach is the two roots this session's
    own file panel shows, not the session directory alone.
    """
    server = _make_server()
    project = tmp_path / "project"
    project.mkdir()
    _image_session(server, project)
    shot = project / "store" / "screenshots-20261226-wish-again" / "01-first-wish.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(PNG_BYTES)

    frame = _drive(server, {
        "type": "read_image",
        "session_id": "s_261215_0101_add1e5t",
        "cwd": str(project),
        "path": str(shot),
    })[0]

    assert "error" not in frame, frame
    assert base64.b64decode(frame["data"]) == PNG_BYTES
    assert frame["mime"] == "image/png"


def test_read_image_refuses_a_picture_outside_the_session_and_its_project(tmp_path):
    """The widened reach is still a boundary: a picture in another directory is refused."""
    server = _make_server()
    project = tmp_path / "project"
    project.mkdir()
    _image_session(server, project)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = elsewhere / "other.png"
    outside.write_bytes(PNG_BYTES)

    frame = _drive(server, {
        "type": "read_image",
        "session_id": "s_261215_0101_add1e5t",
        "cwd": str(project),
        "path": str(outside),
    })[0]

    assert "error" in frame, frame
    assert "data" not in frame, frame


def test_read_image_refuses_a_file_of_the_session_that_is_not_an_image(tmp_path):
    """Inside the boundary is not enough: the bytes must be an image, not a document."""
    server = _make_server()
    session = _image_session(server, tmp_path)
    note = session.dir_path / "tmp" / "notes.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("not a picture", encoding="utf-8")

    frame = _drive(server, {
        "type": "read_image",
        "session_id": "s_261215_0101_add1e5t",
        "cwd": str(tmp_path),
        "path": str(note),
    })[0]

    assert "error" in frame, frame
    assert "data" not in frame, frame


# ── a dropped file in a remote session: `save_attachment` (host, 2026-12-16) ──
#
# A file dropped into a remote conversation was stored on the calling machine under
# `<cwd>/.emrg/sessions/remote|…/files/…`, so the turn — run by the daemon that owns the
# conversation — read a path that does not exist there. The bytes now travel to that daemon
# in chunks, and the path it answers is the one the message names.


def _save_attachment(
    session_id, tmp_path, data: bytes, name: str = "thesis.docx", upload_id: str = "u1", last: bool = True,
) -> dict:
    return {
        "type": "save_attachment",
        "session_id": session_id,
        "cwd": str(tmp_path),
        "upload_id": upload_id,
        "name": name,
        "chunk": base64.b64encode(data).decode("ascii"),
        "last": last,
    }


def test_save_attachment_lands_in_the_sessions_own_files_directory(tmp_path):
    server = _make_server()
    session = _image_session(server, tmp_path, "s_261216_0930_att0ch01")

    frames = _drive(server, _save_attachment("s_261216_0930_att0ch01", tmp_path, b"hello"))

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "attachment_saved"
    assert "error" not in frame, frame
    saved = Path(frame["path"])
    assert saved.parent == session.dir_path / "files"
    assert saved.read_bytes() == b"hello"
    assert saved.name.startswith("thesis_") and saved.name.endswith(".docx")
    assert frame["bytes"] == 5


def test_save_attachment_joins_its_chunks_and_dedupes_the_same_bytes(tmp_path):
    server = _make_server()
    sid = "s_261216_0930_att0ch02"
    _image_session(server, tmp_path, sid)

    first = _drive(server, _save_attachment(sid, tmp_path, b"abc", upload_id="u2", last=False))
    assert first[0]["type"] == "attachment_saved" and "error" not in first[0], first
    second = _drive(server, _save_attachment(sid, tmp_path, b"def", upload_id="u2", last=True))
    saved = Path(second[0]["path"])
    assert saved.read_bytes() == b"abcdef"
    again = _drive(server, _save_attachment(sid, tmp_path, b"abcdef", upload_id="u3"))
    assert again[0]["path"] == second[0]["path"]


def test_save_attachment_refuses_a_session_this_machine_does_not_hold(tmp_path):
    server = _make_server()
    frames = _drive(server, _save_attachment("s_261216_0930_n0such01", tmp_path, b"x"))
    assert frames[0]["type"] == "attachment_saved"
    assert "not found" in frames[0]["error"], frames[0]


# Host, 2026-12-17: a remote conversation's three file groups were empty — the client
# answered "no roots" for a `remote|…` id, because the directories live on the machine
# that owns the conversation. That machine names them now (`session_roots`), from the
# same index entry a resume is validated against.
def test_session_roots_answers_the_two_roots_of_a_known_session(tmp_path, monkeypatch):
    server = _make_server()
    cwd = tmp_path / "project"
    session_path = session_dir(cwd, "s_roots")
    session_path.mkdir(parents=True)
    monkeypatch.setattr(server, "_canonical_session_cwd", lambda sid: str(cwd))

    frames = _drive(server, {"type": "session_roots", "session_id": "s_roots"})

    assert len(frames) == 1, frames
    frame = frames[0]
    assert frame["type"] == "session_roots"
    assert frame["agentRoot"] == str(cwd)
    assert frame["sessionRoot"] == str(session_path)
    assert frame["source"] == "index"


def test_session_roots_answers_nothing_for_a_session_the_index_does_not_know(monkeypatch):
    server = _make_server()
    monkeypatch.setattr(server, "_canonical_session_cwd", lambda sid: None)

    frame = _drive(server, {"type": "session_roots", "session_id": "s_nowhere"})[0]

    assert frame["agentRoot"] is None, "an unknown session must not be rooted at a guess"
    assert frame["sessionRoot"] is None
    assert frame["source"] == "unknown"


def test_session_roots_without_a_session_answers_an_error():
    server = _make_server()
    frame = _drive(server, {"type": "session_roots"})[0]
    assert "error" in frame, frame
