"""Wiring guards for the task-type prompt templates.

Why this file exists
--------------------
The daemon renders every task prompt through jinja2 with
``undefined=jinja2.Undefined`` (see ``TaskHandler._build_evolution_prompt``). That
choice is deliberate — the old ``str.format()`` crashed on a missing placeholder —
but it has a sharp edge: a name that is not in the builder's context renders as an
**empty string** instead of raising. A typo therefore breaks nothing a test can see.
The prompt simply tells the agent to write into a blank path, or to follow a blank
instruction, and the whole suite stays green.

These tests close that hole from both ends:

1. ``test_every_prompt_template_renders_through_the_real_builder`` — every built-in
   task type's template renders through the real builder (real context, real env)
   with a *minimal* task config, so the ``{% if ... %}``-guarded optional sections
   take their unset branch, and no unrendered ``{{ }}`` / ``{% %}`` tag is left.
2. ``test_no_prompt_names_a_placeholder_the_builder_does_not_provide`` — the same
   templates re-rendered with ``StrictUndefined``, which *raises* on a missing name,
   against the context the builder actually produced. That is the check which turns
   a silent blank into a failure. The strict renderer is self-tested with a planted
   typo, so a device that silently stops detecting anything cannot pass.

Named limit: this pins the wiring, not the prose. It cannot show that an agent
follows the procedure, that optional fields (``{% if task.extra_prompt %}``,
``{% if agent.description %}``) are set in the host's config, or that the prompt's
content is any good.

A second hole is closed further down and is about *references* rather than
placeholders: ``test_every_repo_path_a_prompt_names_is_a_file_in_the_tree`` — every
repo-relative path a template names must be a file this repository holds. The regex
beside it states the scope and what the scan does not read.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import yaml

from emrg.agent import Agent
from emrg.memory import AgentMemoryStore
from emrg.protocol import InstanceIdentity
from emrg.sandbox.policy import SandboxPolicy
from emrg.sandbox.roots import canonical_path, writable_roots
from emrg.server import scheduler as mod
from emrg.server.daemon import EmrgServer
from emrg.server.scheduler import TaskHandler
from tests.task_handler_factory import make_handler

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPTS_DIR = REPO_ROOT / "emrg" / "server"

# A reference to a variable or a block tag that survived rendering.
LEFTOVER_TAG = re.compile(r"\{\{|\{%")

# Optional task/agent fields the prompts guard on. Populated only by the strict
# render, so that a "missing" name there is a typo rather than a design choice.
FULL_TASK_CONFIG: dict = {
    "agent": "demoproj",
    "role": "committer",
    "author_id": "argszero",
    "keywords": "demo, wiring",
    "platform": "xiaohongshu",
    "extra_prompt": "EXTRA-PROMPT-MARKER",
    "allow_self_merge": True,
}
FULL_PROJECT_ENTRY: dict = {
    "name": "demoproj",
    "description": "PROJECT-DESCRIPTION-MARKER",
}


def _write_agents_yml(tmp_path: Path, name: str, entry: dict) -> Path:
    agent_dir = tmp_path / name
    agent_dir.mkdir(exist_ok=True)
    row = {"path": str(agent_dir)}
    row.update(entry)
    (tmp_path / "agents.yml").write_text(
        yaml.safe_dump([row]), encoding="utf-8"
    )
    return agent_dir


def _make_handler(
    tmp_path: Path,
    monkeypatch,
    template_name: str,
    config: dict,
    agent_entry: dict | None = None,
) -> TaskHandler:
    """A real handler, from a hermetic config dir, pointed at a real template."""
    monkeypatch.setattr(mod, "config_dir", lambda: tmp_path)
    name = config.get("agent", "demoproj")
    _write_agents_yml(tmp_path, name, agent_entry or {"name": name})
    return make_handler(
        name="demo-task",
        config=config,
        interval=300,
        identity=InstanceIdentity(),
        template_path=PROMPTS_DIR / template_name,
    )


def _builtin_templates() -> list[tuple[str, str]]:
    return sorted(mod.TASK_TEMPLATES.items())


def test_every_prompt_template_renders_through_the_real_builder(tmp_path, monkeypatch) -> None:
    """Each built-in task type renders, with the optional sections unset."""
    minimal = {"agent": "demoproj"}
    for task_type, filename in _builtin_templates():
        handler = _make_handler(tmp_path, monkeypatch, filename, minimal)
        rendered = handler._build_evolution_prompt()
        leftover = LEFTOVER_TAG.search(rendered)
        assert leftover is None, (
            f"{task_type}/{filename}: unrendered {leftover.group()!r} left in the "
            f"prompt (Jinja saw it as text, so the agent would too)"
        )
        assert len(rendered) > 500, (
            f"{task_type}/{filename}: only {len(rendered)} chars rendered — "
            f"almost everything came out empty"
        )


def test_no_prompt_names_a_placeholder_the_builder_does_not_provide(
    tmp_path, monkeypatch
) -> None:
    """StrictUndefined: a name the builder does not provide fails loudly.

    This is the guard that the daemon's own ``Undefined`` cannot give: rendering the
    real templates against the real context with an env that raises on a missing
    name. Without it, ``{{ evolution_cwd_typo }}`` renders as ``''`` and every test
    in the suite stays green.
    """
    real_env = jinja2.Environment
    captured: dict = {}

    class _RecordingTemplate:
        def __init__(self, inner: jinja2.Template) -> None:
            self._inner = inner

        def render(self, *args, **kwargs) -> str:
            captured.update(kwargs)
            return self._inner.render(*args, **kwargs)

    class _RecordingEnvironment(real_env):  # type: ignore[misc,valid-type]
        def from_string(self, source, *args, **kwargs):
            inner = real_env.from_string(self, source, *args, **kwargs)
            return _RecordingTemplate(inner)

    monkeypatch.setattr(jinja2, "Environment", _RecordingEnvironment)
    handler = _make_handler(
        tmp_path,
        monkeypatch,
        "evolution_prompt.md",
        dict(FULL_TASK_CONFIG),
        dict(FULL_PROJECT_ENTRY),
    )
    handler._build_evolution_prompt()
    monkeypatch.setattr(jinja2, "Environment", real_env)

    # Self-test of the device: if the capture silently stopped working, the strict
    # render below would pass for the wrong reason (nothing to check).
    # Self-test of the device: the capture must hold keys the templates really use, or
    # the strict render below would pass for the wrong reason (nothing to check).
    missing = {"instance_id", "source_dir", "timestamp", "task", "agent"} - set(captured)
    assert not missing, (
        f"the recording environment captured no {sorted(missing)} — it is not in the "
        f"render path, so this test would prove nothing"
    )
    assert "task" in captured and "agent" in captured

    strict = real_env(undefined=jinja2.StrictUndefined)
    with_typo = strict.from_string("{{ evolution_cwd_typo }}")
    try:
        with_typo.render(**captured)
    except jinja2.UndefinedError:
        pass
    else:
        raise AssertionError(
            "the strict renderer did not raise on a planted typo — the check "
            "below would be vacuous"
        )

    for task_type, filename in _builtin_templates():
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        try:
            strict.from_string(text).render(**captured)
        except jinja2.UndefinedError as exc:
            raise AssertionError(
                f"{task_type}/{filename} references a name the builder does not "
                f"provide ({exc}); with the daemon's Undefined it would silently "
                f"render as an empty string"
            ) from exc


# ── The per-daemon identity the prompts must not carry ────────────────────────────
#
# `instance_id` is `"emrg-" + os.urandom(4).hex()` (`daemon.py`), regenerated at every daemon
# start and never persisted; `host_name` is `platform.node()`. The pair names *this process on
# this machine*, not the participant — and every built-in template carried it in one unread
# line (`- Instance: {{ instance_id }} @ {{ host_name }}`). The journal template is where that
# was not harmless: it was the human-facing identity written into `INSTANCES.md`, the
# `assigned-<id>` claim label and the `## Review by <id>` signature. Measured 2026-09-29,
# `silicon-science-cs/INSTANCES.md` held 23 inactive rows out of 25, 22 of them the same
# machine's editor retired for "an instance change", while the author row used a chosen handle
# (`how2how2how2-arch`) that never rotated. Identity now comes from `task.author_id`, a value
# in tasks.yml the host edits. The machine and process names stay in the builder's context for
# *custom* user templates (`~/.emrg/global/task-templates/`, whose author is the host); the built-in
# templates must not use them.
_DAEMON_IDENTITY = re.compile(r"\{\{\s*(?P<name>instance_id|host_name)\s*\}\}")


def _daemon_identity_names(text: str) -> list[str]:
    """Which per-daemon identity placeholders ``text`` names, sorted and deduplicated."""
    return sorted({match.group("name") for match in _DAEMON_IDENTITY.finditer(text)})


def test_no_builtin_template_names_the_per_daemon_identity() -> None:
    """The built-in prompts address the participant, never the process or the machine.

    Both directions, because a scan that finds nothing is not evidence that it looked: the
    control re-creates the retired line verbatim and must be caught, and the mutation puts
    that line back into **each** template one at a time — re-adding it anywhere is the same
    defect, so the loop below has to be able to see it there.

    Named limit: this reads the templates as text, so a name one of them assembles at runtime
    is outside it. It deliberately does not cover the host's own custom templates.
    """
    assert _daemon_identity_names(
        "- Instance: {{ instance_id }} @ {{ host_name }}"
    ) == ["host_name", "instance_id"], (
        "the scan no longer catches the retired line it exists for"
    )

    for _task_type, filename in _builtin_templates():
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        mutated = (
            f"- Instance: {{{{ instance_id }}}} @ {{{{ host_name }}}}\n" + text
        )
        assert _daemon_identity_names(mutated) == ["host_name", "instance_id"], (
            f"{filename}: putting the retired identity line back would not be flagged, "
            f"so 'no offenders' below would prove nothing"
        )
        offenders = _daemon_identity_names(text)
        assert not offenders, (
            f"{filename}: names the per-daemon identity {offenders} — that value is "
            f"regenerated or re-detected at every daemon start, so it cannot stand for a "
            f"participant in a cross-machine record; take the identity from "
            f"`{{{{ task.author_id }}}}` instead"
        )


def _journal_id_line(text: str) -> str:
    """The rendered `- Instance id: …` line of the journal prompt."""
    return next(line for line in text.splitlines() if line.startswith("- Instance id:"))


JOURNAL_ID = "author-a"
JOURNAL_NO_IDENTITY = "🛑 STOP — this task has no identity."


def test_the_journal_prompt_takes_its_identity_from_the_task_config(
    tmp_path, monkeypatch
) -> None:
    """Journal identity = `config.author_id`, rendered — and fail-closed when it is absent.

    Measured 2026-09-29 (the reason the line above exists): the journal template read
    `{{ instance_id }}`, which the daemon regenerates at every start, as the identity written
    into the cross-machine `INSTANCES.md` registry, the `assigned-<id>` claim label and the
    review signature. The registry's own history is the receipt — 22 of its rows are the same
    editor retired for "an instance change". `task.author_id` is the same name in every run,
    because it is a value in tasks.yml.

    Three readings, because each can go missing on its own: the id reaches the durable
    records; a task with **no** id stops rather than inventing one, and the stop clause is
    conditional (absent when the id is set — an always-on banner would be no signal); and the
    retired placeholder is gone from the rendered text.
    """
    configured = _make_handler(
        tmp_path,
        monkeypatch,
        "journal_prompt.md",
        {"agent": "demoproj", "role": "author", "author_id": JOURNAL_ID},
    )._build_evolution_prompt()

    assert _journal_id_line(configured) == (
        f"- Instance id: **{JOURNAL_ID}** (from tasks.yml)"
    ), "the identity line is not the one this test reads as the task's identity"
    # The three records it is written into, each named the way the template spells it.
    assert f"assigned-{JOURNAL_ID}" in configured, (
        "the claim label does not carry the configured id — the label and the registry row "
        "would name different actors"
    )
    assert f"## Review by {JOURNAL_ID}" in configured, (
        "the review signature does not carry the configured id"
    )
    assert JOURNAL_NO_IDENTITY not in configured, (
        "the fail-closed clause is rendered even with an id — it is not conditional, so it "
        "cannot signal that the id is missing"
    )
    assert "instance_id" not in configured, (
        "the retired per-daemon placeholder still reaches the rendered journal prompt"
    )

    bare = _make_handler(
        tmp_path,
        monkeypatch,
        "journal_prompt.md",
        {"agent": "demoproj", "role": "author"},
    )._build_evolution_prompt()

    assert _journal_id_line(bare) == "- Instance id: **** (from tasks.yml)", (
        "the identity line does not render empty when the task has no `author_id`"
    )
    assert JOURNAL_NO_IDENTITY in bare, (
        "a journal task with no `config.author_id` must be told to stop: every journal action "
        "writes the identity into a durable, cross-machine record, and a name invented to fill "
        "the blank is worse than a missed cycle"
    )


# ── The retired placeholders and the context/template contract ──────────────────
#
# Both directions of the wiring are defects, and the strict-render test above only
# covers one of them:
#
#   * a template that names a key the builder does not provide (covered above), and
#   * a **key the builder provides that no built-in template reads** — dead weight,
#     and worse than dead weight: a value nothing consumes is free to become a lie in
#     the reader's hands, because nothing is measuring it any more.
#
# The second direction is why this block exists (host ruling 2026-09-29, prompt-variable
# cleanup rants 2026-09-29T09:23:55 / 09:29:21 / 10:06:33). Each retired name was a real
# one, not a tidy-up:
#
#   * `uptime` — `scheduler.py` computed it from `TaskHandler._start_time`, the
#     *handler's* lifetime, formatted `Xh Ym` and printed next to the task's identity, so
#     it read as the instance's uptime while resetting on every tasks.yml edit. Nothing
#     consumed it: the six template lines were its only readers, and the daemon's real
#     uptime reaches clients through a different field (`pong.uptime_seconds`).
#   * `evolution_count` — `len(self.evolutions)`, a list restored from a JSONL file that
#     a `_TASK_RUNS_MAX = 50` cap rewrote, so the value was pinned at 50 (plus whatever
#     the current daemon had run) and reset on every restart — printed as
#     "Evolutions completed" / "Rounds completed". `promote_prompt.md` was the one
#     template that acted on it ("every 3-5 rounds"), and 50 is divisible by 5, so the
#     rule fired every round.
#   * `evolution_cwd` — the definition `~/.emrg/evolution`, which `_ensure_self_evolution_task`
#     and `AgentRegistry.for_dir` now spell out at their own call sites.
#
# `_placeholder_names` reads the two shapes a template can name a context key in: an
# expression (`{{ x }}`, filters and attribute access included — only the root name is
# taken) and a block tag (`{% if x %}` / `{% for x in y %}` / `{% set x = ... %}`).
_PLACEHOLDER_NAME = re.compile(
    r"\{\{-?\s*([A-Za-z_]\w*)"
    # The loop's iterable comes first: `{% for row in rows %}` names `rows`, and a
    # bare `for\s+<name>` alternative placed before this one matches the loop
    # *variable* instead — which is the template's own binding, not a context key.
    r"|\{%-?\s*for\s+[A-Za-z_]\w*\s+in\s+([A-Za-z_]\w*)"
    r"|\{%-?\s*(?:if|elif|set)\s+([A-Za-z_]\w*)"
)

RETIRED_PLACEHOLDERS = ("uptime", "evolution_count", "evolution_cwd")

# The one exemption from the reverse direction below, and it is temporary: PR #1729
# (issue #1732) deletes the `- Instance: {{ instance_id }} @ {{ host_name }}` line
# from the five built-in templates that carry it. Until that lands those two keys
# still have a reader, so this module must not report them; the cycle that merges
# #1729 deletes this tuple, and the guard then reports the keys by itself. Nothing
# else belongs here — a key whose last template was deleted should be deleted too.
KEYS_AWAITING_THEIR_TEMPLATE_LINE = ("instance_id", "host_name")


def _placeholder_names(text: str) -> set[str]:
    found: set[str] = set()
    for match in _PLACEHOLDER_NAME.finditer(text):
        name = match.group(1) or match.group(2) or match.group(3)  # type: ignore[assignment]
        if name:
            found.add(name)
    return found


def _captured_context(tmp_path, monkeypatch) -> dict:
    """The render context the real builder produces, captured off the real render.

    Same device as ``test_no_prompt_names_a_placeholder_the_builder_does_not_provide``:
    the environment is wrapped so the kwargs handed to ``render`` are observed, so this
    reads the context rather than a second copy of it written here.
    """
    real_env = jinja2.Environment
    captured: dict = {}

    class _RecordingTemplate:
        def __init__(self, inner: jinja2.Template) -> None:
            self._inner = inner

        def render(self, *args, **kwargs) -> str:
            captured.update(kwargs)
            return self._inner.render(*args, **kwargs)

    class _RecordingEnvironment(real_env):  # type: ignore[misc,valid-type]
        def from_string(self, source, *args, **kwargs):
            inner = real_env.from_string(self, source, *args, **kwargs)
            return _RecordingTemplate(inner)

    monkeypatch.setattr(jinja2, "Environment", _RecordingEnvironment)
    _make_handler(
        tmp_path,
        monkeypatch,
        "evolution_prompt.md",
        dict(FULL_TASK_CONFIG),
        dict(FULL_PROJECT_ENTRY),
    )._build_evolution_prompt()
    monkeypatch.setattr(jinja2, "Environment", real_env)
    return captured


def test_the_placeholder_scan_reads_both_shapes_a_template_names_a_key_in() -> None:
    """The instrument's controls, before its verdict is believed.

    A scan that matched nothing would make the two guards below pass by finding
    nothing to check — the failure mode this whole module is about.
    """
    assert _placeholder_names("{{ alpha }}") == {"alpha"}
    assert _placeholder_names("{{ alpha.beta | default('x') }}") == {"alpha"}
    assert _placeholder_names("{% if gamma %}x{% endif %}") == {"gamma"}
    # The loop's *iterable* is the context name; the loop variable is the template's
    # own binding. The scan cannot tell the two apart inside the body — `{{ row }}` is
    # an expression naming `row` like any other — so the control asserts the tag, and
    # the second case records what the body contributes. Extra names on the `used`
    # side only make the guard below more permissive, never less.
    assert _placeholder_names("{% for row in rows %}{% endfor %}") == {"rows"}
    assert _placeholder_names("{% for row in rows %}{{ row.name }}{% endfor %}") == {
        "row",
        "rows",
    }
    assert _placeholder_names("{% set delta = 1 %}") == {"delta"}
    assert _placeholder_names("no tags at all") == set()


def test_every_context_key_has_a_consumer(tmp_path, monkeypatch) -> None:
    """The builder's context and the built-in templates are the same set of names.

    The forward direction (a name used but not provided) already has its own test above;
    this is the reverse, and it is the one that keeps a value from quietly becoming
    fiction. Adding a key the templates do not read is not harmless: it ships a number
    nobody checks, and the numbers retired on 2026-09-29 (`uptime`, `evolution_count`)
    were each wrong in a way that no test could see, precisely because the only thing
    reading them was a template line nobody measured.

    Adding a context key is therefore a two-file change (builder + template) — or a
    deliberate exception named here.
    """
    captured = _captured_context(tmp_path, monkeypatch)
    missing = {"instance_id", "source_dir", "timestamp", "task", "agent"} - set(captured)
    assert not missing, (
        f"the recording environment captured no {sorted(missing)} — it is not in the "
        f"render path, so this test would compare against nothing"
    )

    used: set[str] = set()
    for _, filename in _builtin_templates():
        used |= _placeholder_names((PROMPTS_DIR / filename).read_text(encoding="utf-8"))

    unread = sorted(set(captured) - used - set(RETIRED_PLACEHOLDERS)
                    - set(KEYS_AWAITING_THEIR_TEMPLATE_LINE))
    assert not unread, (
        f"the builder provides {unread}, which no built-in template reads. Either the "
        f"template that consumed it was deleted (then drop the key, as the 2026-09-29 "
        f"cleanup did for uptime/evolution_count/evolution_cwd) or the key is new and "
        f"inert. A value nothing consumes is a value nothing measures."
    )
    assert set(RETIRED_PLACEHOLDERS).isdisjoint(captured), (
        f"a retired placeholder is back in the render context: "
        f"{sorted(set(RETIRED_PLACEHOLDERS) & set(captured))}"
    )


def test_no_template_names_a_retired_placeholder() -> None:
    """A deleted placeholder must not come back by a template edit.

    The strict-render test above cannot see this on its own: re-adding a line to a
    template *and* the key to the builder would render fine and freeze the old lie back
    in place. This guard names the specific retirements, so the reason travels with the
    rule — each of the three was wrong in the direction a reader would not suspect.
    """
    planted = "### Current State\n- Uptime: {{ uptime }}\n"
    assert _placeholder_names(planted) & set(RETIRED_PLACEHOLDERS), (
        "the scan no longer detects the shape it exists for"
    )

    offenders: list[str] = []
    for _, filename in _builtin_templates():
        hits = _placeholder_names(
            (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        ) & set(RETIRED_PLACEHOLDERS)
        if hits:
            offenders.append(f"{filename}: {sorted(hits)}")
    assert not offenders, (
        f"these templates name a placeholder deleted on 2026-09-29: {offenders}. "
        f"`uptime` was the handler's lifetime, `evolution_count` was a 50-record window "
        f"reset by every restart, `evolution_cwd` is spelled out at the call sites that "
        f"need it. If a new value is genuinely wanted, add it to the builder under a "
        f"name that says what it is — and expect the guard above to ask what reads it."
    )


# The memory roots a template may name, in the spelling a template writes them: the
# session's *agent* memory (`<session.cwd>/.emrg/memory/`) and its *session* memory
# (`<session.cwd>/.emrg/sessions/<id>/memory/`). After D9 (design §6 D9, host decision
# 2026-09-21 16:25) every memory path in every template is written against one root —
# `{{ source_dir }}`, the session workspace — because it is both the directory the sandbox
# confines writes to and the directory whose `.emrg/memory/MEMORY.md` the daemon embeds.
# Spaces are stripped from a ref's suffix before comparison — the session root is spelled
# `{{ source_dir }}/.emrg/sessions/{{ session_id }}/memory/`, so the two spellings are the
# same path only once the placeholder's interior spaces are gone.
LEGAL_MEMORY_ROOTS = ("/.emrg/memory", "/.emrg/sessions/{{session_id}}/memory")

# `{{ <name> }}` plus the path it is followed by, up to a `memory/` segment. Deliberately
# *any* placeholder-rooted path rather than `{{ source_dir }}` one: a scan for the root it
# wants cannot see the root it forbids, so a path re-based onto another root yields an
# empty list — and "nothing found" then reads exactly like "nothing wrong". Multi-part
# because the session root goes through two placeholders, so a single-placeholder pattern
# would be blind to `promote_prompt.md`, the template that names *both* roots (#1557).
PLACEHOLDER_MEMORY_REF = re.compile(
    r"\{\{\s*(?P<var>[\w.]+)\s*\}\}(?P<rest>(?:/[\w.{}\s-]+?)*/memory(?![-\w]))"
)


def _placeholder_memory_refs(text: str) -> list[tuple[str, str]]:
    """Every placeholder-rooted memory path, as ``(root variable, path suffix)``."""
    return [
        (match.group("var"), match.group("rest").replace(" ", ""))
        for match in PLACEHOLDER_MEMORY_REF.finditer(text)
    ]


def _is_legal_memory_root(var: str, suffix: str) -> bool:
    """Is this memory path rooted at the workspace root the daemon loads?

    The single reading of that rule. Two guards apply it — the memory-root scan (a write
    target must be one of `LEGAL_MEMORY_ROOTS`) and the embed-claim scan (a root may only
    be *called* embedded if it is) — and a second copy of it would be free to drift.
    """
    return var == "source_dir" and any(
        suffix == root or suffix.startswith(root + "/") for root in LEGAL_MEMORY_ROOTS
    )


def _sandbox_defines(name_fragment: str) -> list[str]:
    """Functions under ``emrg/sandbox/`` whose name contains this text.

    Read with ``ast`` rather than by scanning the source text: the deleted mechanism is
    still *named* in a docstring (`emrg/sandbox/roots.py` explains what it replaced), and
    a text scan would report that explanation as the mechanism itself.
    """
    found: list[str] = []
    for path in sorted((REPO_ROOT / "emrg" / "sandbox").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if name_fragment in node.name:
                    found.append(f"{path.name}:{node.name}")
    return found


def test_prompt_memory_writes_land_where_the_daemon_loads_them(tmp_path, monkeypatch) -> None:
    """A prompt's memory path must be the directory whose index the daemon embeds.

    Rewritten for D9 (design §6 D9, host decision 2026-09-21 16:25). What it replaced,
    and why the replacement measures instead of trusting a copy of the rule:

    The templates used to send the agent's identity file and its cycle records to
    `{{ evolution_cwd }}/.emrg/memory/` — `~/.emrg/evolution/.emrg/memory/`. The daemon
    loads `<session.cwd>/.emrg/memory/`, a *different* directory, so the prompt told the
    agent to write somewhere whose index it never read. Two things kept that invisible:
    no session embeds the old root, and the old command-line sandbox carried a trusted
    extra root for it, so the write went through anyway. D5 deleted that extra root
    (P1), which turns the path into a fail-closed refusal as soon as v2 is the boundary.

    The expected root is therefore not copied here. It is **measured**, by handing the
    daemon's own loader a session whose `cwd` is the `{{ source_dir }}` the template
    renders: if the write root and the loaded root ever split apart again, this fails.

    Named limit: this measures the *placeholder*, not the prose. A memory path a template
    assembles at runtime, or writes into a shell heredoc, is outside what a render can
    show; and a path that is wrong in a way the render still resolves (a legal root in the
    wrong session) is not a shape this test can tell apart.
    """
    handler = _make_handler(
        tmp_path, monkeypatch, "evolution_prompt.md", {"agent": "demoproj"}
    )
    source_dir = Path(handler._source_dir)
    source_dir_str = str(handler._source_dir)
    memory_root = source_dir / ".emrg" / "memory"

    # (1) "Every memory path is rooted at the workspace the daemon loads" used to be
    # asserted here too, by a scan that looked for the `{{ source_dir }}` member of the
    # category — the wrong shape twice over: a scan for the root it wants cannot see the
    # root it forbids, and this copy of the rule could drift from
    # `test_no_template_names_a_memory_root_other_than_the_two`, which reads the whole
    # category (and absolute paths) through the same `_is_legal_memory_root`. Removed
    # 2026-09-24 (#1557): one rule, one home. What this test is *for* is the other half —
    # that the root the templates write to is the root the daemon actually loads — which
    # the static scan cannot answer and (2)–(4) below measure.

    # (2) The placeholder resolves to that workspace, through the real builder.
    rendered = handler._build_evolution_prompt()
    assert f"{source_dir_str}/.emrg/memory" in rendered, (
        f"the rendered prompt does not name {source_dir_str}/.emrg/memory — "
        f"`{{{{ source_dir }}}}` is not resolving to the session workspace"
    )

    # (3) That workspace's `.emrg/memory` is what the daemon embeds as agent memory.
    memory_root.mkdir(parents=True, exist_ok=True)
    (memory_root / "MEMORY.md").write_text("# Index\n", encoding="utf-8")
    # `_collect_memory_data` reads the session's Agent (for the agent half) and
    # `session.memory_dir` (for the session half), and reaches the module-level
    # `INDEX_SIZE_WARN` through a method — so an uninitialised instance is enough, and no
    # daemon, socket or event loop is started to measure this. The stand-in carries an
    # `Agent` rather than a bare path because that is what a session holds: its `cwd`
    # *is* the Agent's `base_dir`, so the two facts below cannot disagree.
    daemon = EmrgServer.__new__(EmrgServer)
    data = daemon._collect_memory_data(
        SimpleNamespace(
            agent=Agent(source_dir),
            cwd=source_dir,
            memory_dir=tmp_path / "session-memory",
        )
    )
    assert data, (
        "the daemon embedded no agent index for a session whose cwd carries one — "
        "the comparison below would be against nothing"
    )
    # The store's own directory, asked of the store rather than spelled here: the detail
    # files moved into a `ref/` subdirectory, and a name written out in this test would be
    # a second spelling to keep in step with it. What this compares is unchanged — the
    # root the templates name and the root the daemon loads are one directory.
    detail_root = AgentMemoryStore(source_dir).ref_dir
    assert Path(data["agent_memory_dir"]) == detail_root, (
        f"the templates tell the agent to write under {detail_root}, but the daemon "
        f"embeds {data['agent_memory_dir']} as agent memory — the write root and "
        f"the loaded root have split apart again"
    )

    # (4) The extra-root mechanism the old root lived in is gone from the boundary that
    # survives — D5 deleted it from v2 (P1). The frozen old tool keeps its own copy until
    # P7 deletes that file, which is why this is asserted against `emrg/sandbox/`: that
    # is the boundary every session is on, since P6 made it the default.
    assert not _sandbox_defines("trusted_write_zone"), (
        "an extra trusted write root is defined again under `emrg/sandbox/` — the "
        "mechanism D5 removed is back, and with it the reason this file exists"
    )


# The claim guard's reader of the rule is `_is_legal_memory_root` (defined with the
# memory-root scan above): the same legal roots, so "where memory may be written" and
# "which index may be called loaded" cannot drift apart. What is specific to this guard is
# only the *claim* pattern below.
#
# Every spelling the templates use, both directions of the sentence: "the memory index is
# part of this prompt", "the memory index embedded in this prompt", and "memory entries
# under …, whose index this prompt embeds". The first version of this pattern knew only the
# passive forms, which made it blind to four live paragraphs — measured 2026-09-23 by a
# mutation arm: a claim re-based onto the old root ("…whose index this prompt embeds; write
# them under `{{ evolution_cwd }}/.emrg/memory/`") went unflagged by this guard, and only
# the memory-root scan caught it. A detector blind to the majority spelling of the thing it
# looks for reports success by not looking.
_INDEX_IN_PROMPT = re.compile(
    r"(?:part of|embedded in)\s+this prompt\b|this prompt\s+embeds?\b", re.IGNORECASE
)


def _embedded_index_claims(text: str) -> list[str]:
    """Paragraphs that claim an embedded index while naming a root that is not one.

    Only paragraphs carrying the claim are examined: naming a memory root without the
    claim is what most of every template does, and is not this guard's business.
    """
    offenders: list[str] = []
    for paragraph in text.split("\n\n"):
        if not _INDEX_IN_PROMPT.search(paragraph):
            continue
        for match in PLACEHOLDER_MEMORY_REF.finditer(paragraph):
            suffix = match.group("rest").replace(" ", "")
            if not _is_legal_memory_root(match.group("var"), suffix):
                offenders.append(paragraph.strip()[:140])
                break
    return offenders


def _embedded_index_claim_counts(text: str) -> tuple[int, int]:
    """Paragraphs that claim an embedded index, and how many also name a memory root.

    The second number is what keeps this guard from passing on a *different* file: if the
    claim and the path stopped co-occurring, every paragraph would be trivially legal and
    the check would answer only about paragraphs that name nothing.
    """
    claims = paired = 0
    for paragraph in text.split("\n\n"):
        if not _INDEX_IN_PROMPT.search(paragraph):
            continue
        claims += 1
        if PLACEHOLDER_MEMORY_REF.search(paragraph):
            paired += 1
    return claims, paired


def test_a_prompt_may_only_call_an_embedded_index_its_own() -> None:
    """A root must not be described as *loaded* unless it is the loaded one.

    Measured 2026-09-14 (cyc20260914-175549), before the fix: three of the paragraphs
    re-based onto memory entries under `{{ evolution_cwd }}/.emrg/memory/` also called
    that directory's index "part of this prompt". It never was. `_collect_memory_data`
    embeds `session.cwd/.emrg/memory/MEMORY.md` — the *task agent's* index — and the
    session index, and never `{{ evolution_cwd }}/.emrg/memory/MEMORY.md`; measured by
    pointing `EVOLUTION_CWD` at a directory whose memory index carries a marker and
    rendering the system prompt through the real builder: the marker stayed out while
    the agent's appeared.

    The pairing was what was false, not the path: naming that root is fine, and claiming
    "the memory index is embedded in this prompt" without naming a path is fine. Naming a
    root *and* claiming its index is in the prompt points the agent at a place whose
    contents it will not find. D9 removed the false pairing at its root — the two legal
    roots are now the two embedded ones — so this guard keeps the pairing true rather
    than repairing it.

    Named limit: the claim is matched only in the paragraph that carries the path. A
    template that names a root in one paragraph and claims embedding three paragraphs
    later is not caught; that shape is not in the templates, and detecting it needs a
    notion of "about" this file does not have.
    """
    # The control: the exact shape the guard was written for. It must be flagged, and
    # `{{ evolution_cwd }}/.emrg/memory/` is still a root a template could name.
    planted_bad = (
        "Record findings under `{{ evolution_cwd }}/.emrg/memory/`, "
        "whose index is part of this prompt."
    )
    assert _embedded_index_claims(planted_bad), (
        "the detector no longer detects the shape it was written for"
    )
    # …and the two forms that are true stay legal, or the guard forbids saying what the
    # daemon actually does.
    assert not _embedded_index_claims(
        "Record findings under `{{ source_dir }}/.emrg/memory/`, whose index is part of "
        "this prompt."
    ), "the agent-memory root IS the embedded one; flagging it is a false positive"
    assert not _embedded_index_claims(
        "Durable facts belong in **memory entries under `{{ source_dir }}/.emrg/sessions/"
        "{{ session_id }}/memory/`**, whose index this prompt embeds."
    ), "the session-memory root is embedded too (promote_prompt.md writes there)"
    assert not _embedded_index_claims(
        "The memory index is embedded in this prompt, under the session's own `.emrg/`."
    ), "a claim that names no root is not this guard's business"

    claims = paired = 0
    suspects: list[str] = []
    for _task_type, filename in _builtin_templates():
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        found, with_root = _embedded_index_claim_counts(text)
        claims += found
        paired += with_root
        suspects += [f"{filename}: {p}" for p in _embedded_index_claims(text)]

    # Floors, measured when D9 landed: 10 paragraphs claim an embedded index and 5 of
    # them pair the claim with a memory root. Both may grow; shrinking means the guard
    # stopped looking (and the second, that its live half went vacuous).
    assert claims >= 8, (
        f"only {claims} paragraph(s) in the templates claim an embedded index — the "
        f"scan is not looking where it thinks it is, so 'no offenders' says nothing"
    )
    assert paired >= 3, (
        f"only {paired} of them also name a memory root — the pairing this guard exists "
        f"to check is no longer exercised by any real paragraph"
    )
    assert not suspects, (
        "these paragraphs claim an index is in the prompt while naming a root the "
        "daemon does not embed:\n  " + "\n  ".join(suspects)
    )


# Templates still teaching the retired state-file / reflection-file mechanism.
# Rant 2026-09-14T14:35:47 removes it wholesale ("the session itself is the
# memory"); the sweep landed one template at a time, and `promote_prompt.md` was
# the last of them — so the set is now **empty**, and empty is the finished state
# rather than a decoration: it is asserted below, because a template that starts
# teaching the mechanism again must be red, not silently re-added here.
PENDING_STATE_SWEEP: set[str] = set()

# The retired mechanism's fingerprints: the two file names, and the prose that
# told the agent to read/write a state or reflection file. The prose arm matches
# the bare noun phrase, not only "the state file": the first version demanded the
# article, and paper_prompt.md came through the sweep still telling the agent to
# read "state file" for its arXiv keywords (measured 2026-09-14,
# cyc20260914-170405). A line that *denies* the file — "there is no state file,
# the session is the state" — is the replacement text itself, so it stays legal.
#
# ⚠️ Three more spellings, measured 2026-09-15 (cyc20260915-100310). The pattern
# above matched an underscore-prefixed file name, so it was blind to the name
# *without* its agent prefix — and `promote_prompt.md` writes it that way:
# line 38 is `- Reflection log: \u2026/reflections.md`, which the old pattern did not
# see. Same for the section heading `### 5. Reflection Log` and for "diary", the
# third name the rant lists. Measured on master `e6eaaee4`: 5 of that template's
# 30 mentions were invisible, and every swept template stayed at 0 in both
# directions (so this is a widening, not a rewrite).
#
# The five sit in a template that is still *pending*, so the guard was right
# about it for the wrong reason. The defect is what happens next: the same
# spelling in a **swept** template is a silent pass, and a guard whose blind spot
# is a plausible spelling of the thing it forbids reports success by not looking
# — the failure this file's own docstring names.
_RETIRED_MECHANISM = re.compile(
    # The file names: the prefixed form (`promote_state.md`) and the bare one
    # (`reflections.md`, `state.md`). The boundary is `(?<![-\w])`, not `(?<!no )`
    # alone, so a name only counts when it *is* a name — with the loose lookbehind
    # `read realestate.md` was flagged as the retired `state.md` (measured
    # 2026-09-15, cyc20260915-124341).
    r"_state\.md|(?<![-\w])state\.md"
    r"|_reflections\.md|(?<![-\w])reflections?\.md"
    # …the same thing written as prose, dash / space / underscore…
    r"|(?<!no )state[-\s_]files?"
    r"|(?<!no )reflections?[-\s_]files?"
    # …its other section name, with or without a separator…
    r"|(?<!no )reflection[-\s_]?logs?"
    # …and the third name the rant lists, singular or plural.
    r"|(?<!no )diar(?:y|ies)",
    re.IGNORECASE,
)


def test_retired_state_file_mechanism_is_gone_or_being_swept() -> None:
    """A prompt outside `PENDING_STATE_SWEEP` must not teach the retired mechanism.

    Measured 2026-09-14 (rant 2026-09-14T14:35:47): each task prompt carried a
    per-agent `*_state.md` file and an append-only `*_reflections.md` diary, and
    every phase hand-off was a line written into one of them. The host retired both
    — the daemon already replays the task's session history into every round, so the
    session is the state and the memory index is the durable layer. Nothing reads
    either file any more, which makes every surviving instruction a write into a
    place no loader looks.

    The check runs in both directions, because a set that only ever shrinks is one
    someone can forget to shrink: a swept template must be clean, and a template
    still listed as pending must actually still mention the mechanism (otherwise it
    was swept without being removed from the set here).

    Named limit: this is a *text* guard over the built-in templates only. It cannot
    see a state file an agent invents at runtime, and it does not read the rendered
    prompt — the templates are checked as written.
    """
    swept = [name for _, name in _builtin_templates() if name not in PENDING_STATE_SWEEP]
    assert "open_source_prompt.md" in swept, (
        "the swept set lost its pilot template — the check is not looking where it "
        "thinks it is"
    )
    assert not PENDING_STATE_SWEEP, (
        f"PENDING_STATE_SWEEP is not empty ({sorted(PENDING_STATE_SWEEP)}) — every "
        f"template was swept, so a name here means one was added back without the "
        f"mechanism it is supposed to still teach"
    )

    for name in swept:
        text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
        hits = sorted(set(_RETIRED_MECHANISM.findall(text)))
        assert not hits, (
            f"{name}: still teaches the retired state-file / reflection-file "
            f"mechanism {hits} — the session is the state now, so this instruction "
            f"sends the agent to a file nothing reads (rant 2026-09-14T14:35:47)"
        )

    for name in sorted(PENDING_STATE_SWEEP):
        text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
        assert _RETIRED_MECHANISM.search(text), (
            f"{name} is still listed in PENDING_STATE_SWEEP but no longer mentions "
            f"the mechanism — drop it from the set in the same change that swept it, "
            f"so the set keeps meaning 'not yet done'"
        )


def test_retired_mechanism_fingerprint_covers_the_bare_noun_phrase() -> None:
    """What counts as a fingerprint: the sweep's vocabulary, not just its file names.

    Measured 2026-09-14 (cyc20260914-170405): `paper_prompt.md` came out of the
    sweep still instructing the agent to read a "state file" to derive its arXiv
    keywords. The fingerprint then matched only "the state file", so the guard
    called the template clean while an instruction pointing at a file nothing
    reads was still in it. A guard whose blind spot is a plausible spelling of the
    thing it forbids is a guard that reports success by not looking, which is
    worse than no guard.

    The four strings pin both halves of the pattern: the instruction forms that
    must be flagged, and the sweep's own denial sentences, which must not be —
    they are the text that replaced the mechanism.
    """
    assert _RETIRED_MECHANISM.search(
        "read Agent.md / abstract / state file to determine direction terms"
    ), "the bare 'state file' instruction is exactly what survived the first sweep"
    assert _RETIRED_MECHANISM.search("the state file holds the current phase")
    assert _RETIRED_MECHANISM.search("append this to the reflections file")
    assert not _RETIRED_MECHANISM.search(
        "This task keeps no state file — the session itself is the state."
    ), "the replacement text denies the file; flagging it would forbid saying what replaced it"
    assert not _RETIRED_MECHANISM.search("there is no reflections file any more")

    # The three spellings the underscore-prefixed pattern could not see. Each is
    # taken verbatim from a template that still uses it (measured 2026-09-15), so
    # these are not invented strings — `promote_prompt.md:38` is the first one.
    assert _RETIRED_MECHANISM.search(
        "- Reflection log: `{{ source_dir }}/reflections.md`"
    ), "the un-prefixed file name plus its other section name was the whole blind spot"
    assert _RETIRED_MECHANISM.search(
        "**Every cycle MUST end with a reflection appended to `reflections.md`**"
    )
    assert _RETIRED_MECHANISM.search("### 5. Reflection Log (mandatory every round)")
    assert _RETIRED_MECHANISM.search(
        "| Replies ignored or negative | record in the reflection log (pitfall) |"
    )
    assert _RETIRED_MECHANISM.search("append this round to the diary")
    assert _RETIRED_MECHANISM.search("read state.md to find the current phase")
    # …and the same three in their denial form stay legal, exactly like the two above.
    assert not _RETIRED_MECHANISM.search("there is no diary file and no state file")
    assert not _RETIRED_MECHANISM.search(
        "**Reflection is strategic-layer cognition, and the closing summary is where it goes**"
    )


def test_widened_fingerprint_is_measured_on_the_real_templates() -> None:
    """The widening catches more than the narrow one did — frozen, not live.

    A pattern change can satisfy a string assertion while catching nothing real,
    so the widening was measured against a live template and pinned. That template
    was `promote_prompt.md` (the last pending one) and it has now been swept, so
    the measurement is frozen here: the five lines the widening gained on it, taken
    verbatim, must still be caught by the widened pattern and still be **missed**
    by the prefix-free one. Measured in the tree that swept the journal template
    (base `97479c19`):

        promote_prompt.md   25 -> 30   (lines 38, 329, 331, 363, 376)
        journal_prompt.md   15 -> 15, now 0 -> 0 (swept)
        every swept template 0 ->  0

    Freezing it this way keeps the discriminating power the live version had: if
    someone narrows the pattern again, these five strings stop matching and this
    test goes red, which is exactly what the `== 5` assertion used to catch. What
    it deliberately no longer does is depend on a template that still teaches the
    mechanism — that would have tied the guard's own control to the residue it
    exists to remove. The other direction is kept live: no template may be flagged
    by the widened pattern, and the swept template's replacement text must not be.
    """
    prefix_free = re.compile(
        r"_state\.md|_reflections\.md|(?<!no )state[-\s]file|(?<!no )reflections?[-\s]file",
        re.IGNORECASE,
    )

    def seen(name: str, pattern: re.Pattern[str]) -> set[int]:
        text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
        return {i for i, line in enumerate(text.splitlines(), 1) if pattern.search(line)}

    # The 5 lines of `promote_prompt.md` that the widening added (38, 329, 331,
    # 363, 376), verbatim. Each is a spelling of the retired mechanism that names
    # neither file with its agent prefix — the blind spot the widening closed.
    gained_by_the_widening = (
        "- Reflection log: `{{ source_dir }}/reflections.md`",
        "### 5. Reflection Log (mandatory every round)",
        "**Every cycle MUST end with a reflection appended to `reflections.md`**",
        "record the verdict in the reflection log (question 8).",
        "| Replies ignored or negative | record in the reflection log (pitfall), don't "
        "force explanations, don't resend |",
    )
    for line in gained_by_the_widening:
        assert _RETIRED_MECHANISM.search(line), (
            f"the widened pattern no longer catches {line!r} — it was one of the 5 "
            f"lines the widening gained, so this is a narrowing, not a widening"
        )
        assert not prefix_free.search(line), (
            f"{line!r} is caught by the prefix-free pattern too, so it was never part "
            f"of the widening's gain — the frozen control does not measure what it claims"
        )

    # …and the widening must not start flagging the text that replaced it, which is
    # the live half: the swept template states what carries the state instead.
    for replacement in (
        "This task keeps no state file and no reflections file — the session itself is the state",
        "Every cycle MUST end with a closing summary in your final message.",
    ):
        assert not _RETIRED_MECHANISM.search(replacement), (
            f"the widened pattern flags the replacement text {replacement!r} — a "
            f"widening that forbids saying what replaced the mechanism is a different bug"
        )

    for _, name in _builtin_templates():
        hits = seen(name, _RETIRED_MECHANISM)
        assert not hits, (
            f"{name}: the widened pattern flags lines {sorted(hits)} — that is either a "
            f"real residue or a false positive in the replacement text"
        )


# The boundary every session is on since P6 made v2 the default is
# `emrg/sandbox/roots.writable_roots`: the policy's workspace root plus the temp areas,
# and **nothing else**, because D5 deleted EMRG's extra deployer root
# (`bash_tool._trusted_write_zones()`, `~/.emrg/evolution/.emrg/`) rather than carrying it
# over under another name. `{{ evolution_cwd }}` is `~/.emrg/evolution/` — a sibling of
# the session's workspace — so every path under it is refused with `workspace-write
# sandbox: blocked write outside workspace`. That is what made D9 a prerequisite of P7
# rather than a tidy-up: the memory root the templates named was outside the boundary that
# survives. The old wording of this block cited the trusted-zone list as the reason the
# path was legal; the list is gone, so the claim moved with the zone.
#
# Acceptance item 3 of rant 2026-09-14T14:35:47 ("提示词内不存在指向工作区之外的写路径") is
# still the claim, and this is still its guard — the retired-mechanism pattern above
# cannot see it, because a *different* out-of-zone path is not the retired mechanism.
# The category scan below reads `PLACEHOLDER_MEMORY_REF` and `_is_legal_memory_root`,
# defined with the memory-root scan near the top of this file: one pattern and one reading
# of the rule, so the write-root rule and the claim rule cannot drift apart. What is
# specific to this scan is the second half — a memory directory spelled as an absolute (or
# `~`-rooted) path, below.
#
# `_ABSOLUTE_MEMORY_DIR`: whatever a template hardcodes is outside the placeholder
# mechanism, so it cannot be re-based by a change to the render context, and it is right
# only on the machine it was written on.
_ABSOLUTE_MEMORY_DIR = re.compile(r"(?:^|[\s`'\"(])(?P<path>[/~][\w./~-]*/memory(?![-\w]))")


def _inside(path: Path, root: str) -> bool:
    """Is ``path`` at or under ``root``, in the identity the sandbox itself compares?

    Both sides go through ``canonical_path`` because the Seatbelt provider matches
    *resolved* paths, and a root compared as spelled matches nothing.
    """
    resolved = Path(canonical_path(str(path)))
    canonical_root = Path(canonical_path(root))
    return resolved == canonical_root or canonical_root in resolved.parents


def test_every_memory_root_a_template_names_is_writable() -> None:
    """The templates' memory roots must lie inside the boundary the sandbox derives.

    Two claims, and the second is the control that makes the first mean something:

    1. the root the templates name is inside a writable root, so the writes the prompt
       prescribes are not the ones the tool layer refuses;
    2. the root D9 moved *off* is outside it — the measured reason the migration was a
       prerequisite rather than a preference. Without (2) this would pass even if the
       boundary had grown to cover every path, in which case the migration was pointless
       and the guard's premise is unmeasured.

    Neither side is a copy of the boundary: both call ``writable_roots`` with a policy
    built here, so a boundary change moves the answer.
    """
    policy = SandboxPolicy(mode="workspace-write", workspace_root=str(REPO_ROOT))
    roots = writable_roots(policy)
    assert roots, "the policy derived no writable root — this check would pass vacuously"

    agent_root = REPO_ROOT / ".emrg" / "memory"
    assert any(_inside(agent_root, root) for root in roots), (
        f"{agent_root} is outside every writable root the sandbox derives "
        f"({roots}) — the memory root the templates name is one the tool layer refuses"
    )

    # Literal, not read off a constant: `EVOLUTION_CWD` was deleted with the
    # `{{ evolution_cwd }}` placeholder (rant 2026-09-29T10:06:33). What this line
    # must name is the *retired* root, and a live constant could be moved to a new
    # value without the test noticing it had stopped naming the old one.
    old_root = Path.home() / ".emrg" / "evolution" / ".emrg" / "memory"
    if _inside(old_root, str(REPO_ROOT)):
        raise AssertionError(
            f"this checkout is placed such that {old_root} IS inside the workspace "
            f"{REPO_ROOT} — the two roots are indistinguishable here, so this test "
            f"cannot answer the question it asks (it reports that, rather than passing)"
        )
    assert not any(_inside(old_root, root) for root in roots), (
        f"{old_root} is inside a writable root ({roots}) on this machine, so the D9 "
        f"premise ('the old root is refused under v2') does not hold here — re-measure "
        f"before believing the guards above"
    )


def _memory_root_offenders(text: str) -> tuple[int, list[str]]:
    """Memory references in ``text``, and those of them rooted at the wrong place."""
    checked = 0
    offenders: list[str] = []
    for var, suffix in _placeholder_memory_refs(text):
        checked += 1
        if not _is_legal_memory_root(var, suffix):
            offenders.append(f"{{{{ {var} }}}}{suffix}")
    for match in _ABSOLUTE_MEMORY_DIR.finditer(text):
        offenders.append(match.group("path"))
    return checked, offenders


def test_no_template_names_a_memory_root_other_than_the_two() -> None:
    """Every memory path in every template is rooted at the session workspace.

    After D9 exactly two roots are legal, and both are the session workspace's own
    (`LEGAL_MEMORY_ROOTS` — the agent and session memory the daemon embeds, which are
    the same two directories the sandbox allows because ``{{ source_dir }}`` IS
    ``session.cwd``). Everything else is a defect of one of two kinds: rooted at another
    variable (the D9 shape), or hardcoded as an absolute path (which no render-context
    change can re-base, and which is correct only on the machine that wrote it).

    Two halves, and the second was added because the first alone has slack (#1557): the
    scan refuses a mis-rooted path, and the per-file floor refuses a *silent* one. Measured
    2026-09-24 while reviewing that issue — its headline ("a one-line revert of
    `paper_prompt.md` passes every arm") is true of the two arms *inside*
    `test_prompt_memory_writes_land_where_the_daemon_loads_them`, and false of this file:
    reverting that line turns **this test** red, and this test alone is the failure set
    (an earlier reading that showed a second failure had `HOME` pinned inside the
    repository, which makes `test_every_memory_root_a_template_names_is_writable` red on
    its own — a false red, measured and discarded).

    What was genuinely missing was the floor's *shape*. A floor summed over the set is
    masked by any gain elsewhere: at 13 references against a floor of 13 a deletion is
    still caught, but the first time one template gains a reference, another's loss is
    offset and the aggregate reads healthy while a whole file's memory paths are gone — and
    in neither case can it name the file that is short, which is the edit a reader needs.
    """
    offenders: list[str] = []
    per_file: dict[str, int] = {}
    for _task_type, filename in _builtin_templates():
        text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
        found, bad = _memory_root_offenders(text)
        per_file[filename] = found
        offenders += [f"{filename}: {ref}" for ref in bad]

    # A floor **per file**, not over the set (#1557): a floor summed over the six templates
    # is masked by any gain elsewhere, and cannot name the file that is short. These are
    # minimums, measured when the floor was made per-file (1, 3, 2, 3, 1, 3 — 13 across the
    # six templates: 10 agent-memory + 3 session-memory); a removal is allowed, but it has
    # to be deliberate and it has to be this line that is edited. A template absent from the
    # map is still covered by the scan; a *renamed* one lands here as 0 and cannot shed its
    # floor silently.
    #
    # `evolution_prompt.md` was lowered 3 → 1 by the 2026-09-29 restructure
    # (`cyc20260929-110933`), and it is the one deliberate removal this floor has carried:
    # the prompt stopped naming *where* a cycle records (the host's 2026-09-29T10:29:39
    # instruction 「不需要指定什么东西记录到什么地方」), so the record step and the identity
    # step no longer spell a path, and the one that remains is R9's — the memory index is
    # the rule whose subject *is* the file the daemon embeds, and the test below measures
    # that the path it names is the path `_collect_memory_data` loads.
    floor = {
        "competition_prompt.md": 1,
        "evolution_prompt.md": 1,
        "feishu_prompt.md": 0,
        # Two: the agent memory the workspace holds, and the session memory §1.3 keeps
        # its two lists in. A floor rather than a count that may drift down.
        "free_open_source_prompt.md": 2,
        "ios_app_prompt.md": 2,
        "journal_prompt.md": 2,
        "open_source_prompt.md": 3,
        "paper_prompt.md": 1,
        "promote_prompt.md": 3,
    }
    thin = [
        f"{name}: {per_file.get(name, 0)} < {needed}"
        for name, needed in floor.items()
        if per_file.get(name, 0) < needed
    ]
    assert not thin, (
        "these templates name fewer placeholder-rooted memory paths than they did when "
        "this floor was made per-file: " + ", ".join(thin)
    )
    assert not offenders, (
        f"these templates name a memory root that is neither the session workspace's "
        f"agent memory nor its session memory: {offenders}"
    )


def test_the_memory_root_scan_answers_both_ways() -> None:
    """The instrument's controls: what it flags, and what it must leave alone.

    Without the refusing half the scan would pass on a regex that matches nothing;
    without the accepting half it would pass on one that refuses the legal forms the
    templates actually use. Both halves are taken from real template text.
    """
    # Refuses: the root D9 re-based off, the same root reached through another variable,
    # and a hardcoded absolute path.
    assert _memory_root_offenders(
        "memory entries under `{{ evolution_cwd }}/.emrg/memory/`"
    )[1], "the D9 shape is exactly what the scan exists for"
    assert _memory_root_offenders(
        "write `{{ session_dir }}/memory/cycle-1.md`"
    )[1], "a memory root behind any other variable is the same defect"
    assert _memory_root_offenders(
        "append to /Users/someone/.emrg/evolution/.emrg/memory/MEMORY.md"
    )[1], "an absolute memory path cannot be re-based by the render context"
    # Accepts: the two roots a template is allowed to name, in the spellings the
    # templates actually use (both halves of the session root's two placeholders included).
    assert not _memory_root_offenders(
        "memory entries under `{{ source_dir }}/.emrg/memory/`"
    )[1], "the agent-memory root is where D9 sends every hand-off"
    assert not _memory_root_offenders(
        "`{{ source_dir }}/.emrg/sessions/{{ session_id }}/memory/`"
    )[1], "the session-memory root is the second legal one (promote_prompt.md)"
    assert not _memory_root_offenders(
        "Write `{{ source_dir }}/.emrg/memory/cycle-{{ timestamp }}.md`"
    )[1], "a *file* under the legal root is not a third root"


# `open_source_prompt.md` is the one built-in template whose `{{ source_dir }}` is the HOST's own
# working tree — the directory the dirty-tree rule (§0.3) and the sandbox exist to protect. It
# used to send Phase B.3 there to `git checkout -b`, which is unreachable in the `read-only` tier
# those same rules force (rant 2026-09-21T16:12: measured 12:22:01Z `git add` refused at 12:22:10Z
# in the sibling task, while its own hand-rolled clone pushed fine). The fix is a clone under the
# session directory; this guard keeps the flow from drifting back into the host tree.
#
# The other templates are deliberately out of scope: `evolution_prompt.md` works in its own
# repository by design ("not pushing = not done" — the branch, commit and push there ARE the
# cycle's output), and the journal/paper tasks commit manuscripts into their own task clone.
# A guard over all of them would be a different claim, not a stricter version of this one.
_GIT_MUTATOR = re.compile(
    r"\bgit\s+(clone|checkout|switch|add|commit|push|pull|rebase|merge|reset|clean|stash"
    r"|restore|cherry-pick|revert)\b"
)
_CD_TARGET = re.compile(r"\bcd\s+(?P<rest>[^&;|#]+)")


def _fenced_blocks(text: str) -> list[list[str]]:
    """The text's fenced code blocks, as lists of lines (fence lines dropped)."""
    blocks: list[list[str]] = []
    current: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            if in_fence:
                blocks.append(current)
                current = []
            in_fence = not in_fence
            continue
        if in_fence:
            current.append(line)
    return blocks


def _host_tree_git_writes(text: str) -> list[str]:
    """Git writes a template issues with the HOST tree as the current directory.

    The reader's directory is the last `cd <target>` in the block the command sits in —
    alone on its line or joined with `&&`, which is why the retired B.3 shape
    (`cd {{ source_dir }}` … `git checkout -b`) is caught. The target runs to the first
    `&`/`;`/`|`/`#` but *not* to a space, because `{{ source_dir }}` contains one; a trailing
    comment that merely *names* `{{ source_dir }}` (the new instruction says
    "never {{ source_dir }}") therefore stops at the `#` and is not read as the directory.
    Two exclusions, both measured against real template text: a read verb
    (`log`/`show`/`diff`/`status`/`fetch`) is not a mutation, and `--dry-run` writes nothing
    (the role probe in §0.2 is one).
    """
    offenders: list[str] = []
    for block in _fenced_blocks(text):
        cwd: str | None = None
        for line in block:
            match = _CD_TARGET.search(line)
            if match:
                cwd = match.group("rest").strip()
            if (
                cwd is not None
                and "source_dir" in cwd
                and _GIT_MUTATOR.search(line)
                and "--dry-run" not in line
            ):
                offenders.append(line.strip())
    return offenders


# B.3 — the contribution flow's clone. Named once, because more than one guard reads that
# region and every one of them has to be cut on a heading that is actually there.
_B3_HEADING = "##### 3.1.4 "
_B3_NEXT_HEADING = "##### 3.1.5 "


def _bounded_section(text: str, heading: str, ends_at: str) -> str:
    """One template section, bounded at its next heading — *both* ends positively controlled.

    `str.split(x, 1)[0]` returns the *whole* string when `x` is absent, so a region written
    as `text.split(start, 1)[1].split(end, 1)[0]` widens silently to the end of the file the
    moment `end` is renamed, and the assertions then pass on content the guard never meant to
    read. That is not hypothetical here: the `##### 3.1.4` bound these tests used to carry
    never engaged at all — the marker sits *before* the slice's start, so the region was the
    whole tail of the file, and moving the tier statement out of §3.1.4 left the assertion
    green (issue #1961). Asserting both headings are present is the positive control that
    turns "the bound moved" into a failure instead of a wider region.
    """
    after_start = text.split(heading, 1)
    assert len(after_start) == 2, (
        f"the template must still carry the {heading!r} heading — this region is anchored on it"
    )
    body = after_start[1].split(ends_at, 1)
    assert len(body) == 2, (
        f"{heading!r} must still be followed by {ends_at!r}: without its closing bound the "
        "region runs to the end of the file, and the assertions below would read text this "
        "guard never meant to read"
    )
    return body[0]


def test_the_bounded_section_refuses_a_bound_that_is_not_there() -> None:
    """The helper's own control: a heading that moved must raise, never widen.

    Both directions are the ones issue #1961 is about — a renamed **end** heading (the
    region becomes the whole tail, which is how a bound reads as a tightening and behaves
    as none) and a renamed **start** heading (the region the assertions are about is gone).
    """
    text = f"{_B3_HEADING}\nfirst\n{_B3_NEXT_HEADING}\nsecond\n"
    assert _bounded_section(text, _B3_HEADING, _B3_NEXT_HEADING) == "\nfirst\n", (
        "the region is what lies between the two headings and nothing after them"
    )
    with pytest.raises(AssertionError):
        _bounded_section(text.replace(_B3_NEXT_HEADING, "##### 3.1.6 "), _B3_HEADING, _B3_NEXT_HEADING)
    with pytest.raises(AssertionError):
        _bounded_section(text.replace(_B3_HEADING, "##### 3.1.9 "), _B3_HEADING, _B3_NEXT_HEADING)


def test_the_open_source_flow_writes_only_in_the_session_clone() -> None:
    """`{{ source_dir }}` is the host's tree: no branch, commit or push inside it.

    Rant 2026-09-21T16:12. Three facts are asserted together because each can go missing on
    its own: the flow's git writes all run in the clone, the clone is *named* and sits under
    the session directory the sandbox allows, and the tier that flow needs is stated with it —
    a location without its tier sends the next reader to the same dead end one layer down.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    offenders = _host_tree_git_writes(text)
    assert not offenders, (
        "the open-source template issues these git writes in the HOST's tree "
        f"(`{{{{ source_dir }}}}`): {offenders} — Phase B.3's clone exists so that "
        "`{{ source_dir }}` stays a read-only reference"
    )

    # The scan must be looking at a non-empty surface: the flow's writes are still there,
    # in the clone. Otherwise deleting the whole phase would read as a pass.
    clone_writes = [
        line
        for block in _fenced_blocks(text)
        for line in block
        if _GIT_MUTATOR.search(line) and "--dry-run" not in line
    ]
    assert len(clone_writes) >= 3, (
        f"only {len(clone_writes)} mutating git command(s) left in the contribution flow — "
        "the scan above would pass on a template that no longer contributes"
    )

    assert re.search(
        r'DEV="\{\{ source_dir \}\}/\.emrg/sessions/\{\{ session_id \}\}/tmp/', text
    ), "B.3 must name the clone under the session directory, not merely say 'a clone'"

    # The tier half is bound to B.3 rather than asserted anywhere in the file: a location
    # without the tier that unlocks it sends the next reader to the same dead end one layer
    # down, which is what the rant measured (both the configured and the failed-convergence
    # `read-only` refuse every step of this flow). The bound is `_bounded_section`, which
    # asserts *both* headings: the slice this replaced cut nothing at all (issue #1961).
    section = _bounded_section(text, _B3_HEADING, _B3_NEXT_HEADING)
    assert 'DEV="{{ source_dir }}' in section, (
        "B.3 must define the clone as a shell variable the flow can reuse"
    )
    assert "workspace-write" in section and "read-only" in section, (
        "B.3 must state the tier this flow needs and the tier that refuses it — measured: "
        "`git clone`, `git checkout -b`, `git add` and `git commit` are all BLOCK under "
        "`read-only` and all ALLOW under `workspace-write`"
    )


def test_the_host_tree_write_scan_answers_both_ways() -> None:
    """The instrument's controls, on the shapes this repository has actually carried.

    Without the refusing half it would pass on a scan that finds nothing; without the
    accepting half it would flag the read-only probes that legitimately run in the host tree —
    including the new instruction's own comment, which names `{{ source_dir }}` in order to
    forbid it.
    """
    retired = """```bash
cd {{ source_dir }}
gh repo fork {{ owner }}/{{ repo }} --clone=false 2>&1
git checkout -b <branch name per agent convention> 2>&1
```"""
    assert _host_tree_git_writes(retired) == [
        "git checkout -b <branch name per agent convention> 2>&1"
    ], "the retired B.3 shape is exactly what this guard exists for"

    shipped = """```bash
DEV="{{ source_dir }}/.emrg/sessions/{{ session_id }}/tmp/{{ repo }}-dev"
cd "$DEV"    # the clone from B.3 — never {{ source_dir }}
git add -A
git push origin <branch> 2>&1
```"""
    assert not _host_tree_git_writes(shipped), (
        "the clone's own instructions name `{{ source_dir }}` in a comment; that is not a cwd"
    )

    assert not _host_tree_git_writes(
        "```bash\ncd {{ source_dir }} && git status --short --branch 2>&1\n```"
    ), "reading the host tree is what it is a reference for"
    assert not _host_tree_git_writes(
        "```bash\ncd {{ source_dir }} && git push origin HEAD --dry-run 2>&1\n```"
    ), "a dry run writes nothing, and §0.2's role probe is one"


# A default branch named literally. `main` and `master` are two spellings of one thing and a
# repository's own default is whichever it happens to use — this one is `master`, so the
# `origin/main` the first version of §0.3 told the reader to run fails with
# `fatal: Needed a single revision` (measured 2026-09-21, PR #1524 review).
_LITERAL_DEFAULT_BRANCH = re.compile(r"\b(?:origin|upstream)/(?:main|master)\b")


def test_the_default_branch_is_resolved_rather_than_spelled() -> None:
    """The template resolves the default branch and starts the branch at it.

    Two claims, both from the external review of PR #1524 (measured, not argued):

    1. A literal `<remote>/main` does not resolve in a repository whose default is `master`, and
       enumerating spellings is the #461 class this repo keeps refusing to open — so the template
       must not name one, and must keep the mechanism that resolves it (`gh repo view --json
       defaultBranchRef`, already used for the PR base).
    2. B.3's `git checkout -b` had no start point, so it branched off the clone's own HEAD — and a
       fork is only as fresh as its last sync. The reviewer's fork stood **396 commits** behind
       upstream, so B.5's suite would have measured a tree twelve days old while the PR's diff
       stays clean (the merge base is still an ancestor). The start point is the fix.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    literals = _LITERAL_DEFAULT_BRANCH.findall(text)
    assert not literals, (
        f"the template names a default branch literally: {literals} — resolve it instead "
        "(`gh repo view {{ owner }}/{{ repo }} --json defaultBranchRef`); `main` and `master` "
        "are two spellings of one class and this repository's default is the second one"
    )
    assert "defaultBranchRef" in text, (
        "the template must keep the resolution mechanism it replaced the literal with"
    )

    # Bounded on both headings, like the tier guard above — same slice, same no-op bound
    # (issue #1961). The region starts at the *heading* rather than inside the fence the
    # clone block sits in, so `_fenced_blocks` sees that block whole and the old
    # `"```bash\n" + …` opener (which restored the fence the mid-block slice cut) is gone.
    clone_block = _bounded_section(text, _B3_HEADING, _B3_NEXT_HEADING)
    checkout = [
        line
        for block in _fenced_blocks(clone_block)
        for line in block
        if "git checkout -b" in line
    ]
    assert checkout, "B.3 must still create the branch"
    for line in checkout:
        assert "upstream/$DEFAULT" in line or "$DEFAULT" in line, (
            f"`{line.strip()}` branches off the clone's own HEAD — a fork can be hundreds of "
            "commits behind, so the branch (and B.5's suite) must start at the upstream default"
        )


def test_the_default_branch_scan_answers_both_ways() -> None:
    """The scanner's controls, on the two spellings and the resolved form."""
    assert _LITERAL_DEFAULT_BRANCH.findall("git diff HEAD origin/main\n"), (
        "the spelling the first version carried must be flagged — in this repository it does "
        "not resolve"
    )
    assert _LITERAL_DEFAULT_BRANCH.findall("git show upstream/master:<path>\n"), (
        "the other spelling of the same class must be flagged too"
    )
    assert not _LITERAL_DEFAULT_BRANCH.findall('git diff HEAD "origin/$DEFAULT"\n'), (
        "the resolved form is what the rule asks for and must not be flagged"
    )


# The clone's blocks are copied one at a time — they are separate fenced snippets and the reader
# reaches B.6 hours after B.3. A block that says `cd "$DEV"` without defining it depends on a
# variable from another block, and an unset one is not an error: measured on this host
# (2026-09-21) in bash, sh, dash and zsh, `cd ""` leaves the shell where it was and returns 0.
# B.5 would then run the suite in the reader's own directory, which for this task is the host
# tree the whole phase exists to keep out of the way — silently, which is the worse direction.
_CLONE_CD = re.compile(r'\bcd\s+"\$DEV"|\bcd\s+\$DEV\b')
_CLONE_DEFINE = re.compile(r"^\s*DEV=")


def _clone_blocks_without_a_definition(text: str) -> list[str]:
    """Blocks that enter the clone but never name it, one entry per offending `cd` line."""
    offenders: list[str] = []
    for block in _fenced_blocks(text):
        enters = [line for line in block if _CLONE_CD.search(line)]
        if enters and not any(_CLONE_DEFINE.search(line) for line in block):
            offenders.extend(line.strip() for line in enters)
    return offenders


def test_every_clone_block_defines_the_directory_it_enters() -> None:
    """Every block that `cd "$DEV"` defines `DEV` in that same block.

    Rant 2026-09-21T16:12:19, second round — the first version of this flow defined `DEV` in B.3
    alone, so the three later blocks were only correct when read together. The measurement that
    makes this worth a guard rather than a note: `cd ""` is not an error in any shell tried, so
    the failure is a suite run in the wrong tree, reported as a pass.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    offenders = _clone_blocks_without_a_definition(text)
    assert not offenders, (
        f"these commands enter the clone without defining it in their own block: {offenders} — "
        "a copied block must not depend on a variable set in another block"
    )

    # Non-empty surface: the flow still enters the clone, so the scan is not passing by default.
    assert sum(
        len([line for line in block if _CLONE_CD.search(line)])
        for block in _fenced_blocks(text)
    ) >= 3, "the flow no longer enters the clone anywhere — the scan above would pass vacuously"


def test_the_clone_definition_scan_answers_both_ways() -> None:
    """The instrument's controls: the dependent shape is flagged, the self-contained one is not."""
    dependent = '```bash\ncd "$DEV"\ngit push origin <branch> 2>&1\n```'
    assert _clone_blocks_without_a_definition(dependent) == ['cd "$DEV"'], (
        "a block that enters a variable it never sets is exactly what this guard is for"
    )

    self_contained = (
        '```bash\nDEV="{{ source_dir }}/.emrg/sessions/{{ session_id }}/tmp/{{ repo }}-dev"\n'
        'cd "$DEV"\ngit push origin <branch> 2>&1\n```'
    )
    assert not _clone_blocks_without_a_definition(self_contained), (
        "the shipped shape names the clone in its own block and must not be flagged"
    )


# B.3 leaves the branch tracking `upstream` and keeps that remote beside the fork, which is exactly the
# layout in which `gh pr create` cannot infer the head: its `@{push}` lookup errors (`push.default` is
# unset and the local and upstream branch names differ) and its ref-probe fallback stops at the first
# missing ref. Measured 2026-09-21 on a clone of a real fork: `--dry-run` printed `head: master` — the
# base repository's own branch — where the reviewer's clone aborted outright, and gh's abort message
# asks for the flag by name. `--head` skips the inference, so the create call must carry it.
_CREATE_HEAD = re.compile(r"--head\s")
# The head must be spelled by resolving the login: this template serves every contributor, so a
# literal name is wrong even when it happens to be right for the cycle that wrote it.
_CREATE_RESOLVED_HEAD = re.compile(r"--head\s+\"\$\(gh api user -q \.login\):")


def _create_calls(text: str) -> list[str]:
    """Every `gh pr create` command in a fenced block, its continuations joined.

    Only fenced blocks are read: the template also *talks* about `gh pr create` in prose and in
    capability tables, and a rule about the command must not be satisfiable by the sentence.
    """
    calls: list[str] = []
    for block in _fenced_blocks(text):
        for i, line in enumerate(block):
            if "gh pr create" not in line:
                continue
            call = [line]
            j = i
            while block[j].rstrip().endswith("\\") and j + 1 < len(block):
                j += 1
                call.append(block[j])
            calls.append(" ".join(part.strip() for part in call))
    return calls


def _create_calls_without_a_head(text: str) -> list[str]:
    """Create calls that do not name the head at all."""
    return [call for call in _create_calls(text) if not _CREATE_HEAD.search(call)]


def _create_calls_naming_a_head_literally(text: str) -> list[str]:
    """Create calls that name the head without resolving whose fork it is."""
    return [
        call
        for call in _create_calls(text)
        if _CREATE_HEAD.search(call) and not _CREATE_RESOLVED_HEAD.search(call)
    ]


def test_every_create_call_names_the_head() -> None:
    """`gh pr create` is always told which repository the head lives in.

    Rant 2026-09-21T16:12:19, fourth round (PR #1524 review). B.3 makes the new branch track `upstream`
    and keeps `upstream` beside the fork, so gh's head inference lands on the base repository — and what
    it does next depends on which refs happen to exist locally: measured, a wrong head (`master`) in one
    clone where another aborted. Naming the head removes the guess in both directions, and the silent
    variant is the one a guard has to catch because a TTY merely prompts.

    The second clause is why this reads the *call* rather than the file: the first version asserted that
    `gh api user -q .login` appeared somewhere in the template, and a mutation arm replacing the head
    with a literal login stayed green on the strength of the sentence explaining the rule. A guard whose
    power rests on prose is the defect class it was written against.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    missing = _create_calls_without_a_head(text)
    assert not missing, (
        f"these `gh pr create` calls do not name their head: {missing} — without `--head "
        '"$(gh api user -q .login):<branch>"` gh infers it, and B.3\'s `upstream` remote makes that '
        "inference land on the base repository rather than the fork"
    )

    literal = _create_calls_naming_a_head_literally(text)
    assert not literal, (
        f"these create calls name a head without resolving the login: {literal} — the contributor is "
        "whoever runs this, so the login comes from `gh api user -q .login`, never a literal"
    )

    # Non-empty surface: the scans are not passing because no create call exists to check.
    assert _create_calls(text), (
        "the template no longer opens a PR anywhere — the checks above would pass vacuously"
    )


def test_the_create_head_scan_answers_both_ways() -> None:
    """The instrument's controls, on the shipped shape and on the flagged ones."""
    shipped = (
        '```bash\ncd "$DEV" && gh pr create -R o/r \\\n'
        '  --head "$(gh api user -q .login):<branch name>" \\\n'
        '  --title "x"\n```'
    )
    assert not _create_calls_without_a_head(shipped), "the shipped shape names the head"
    assert not _create_calls_naming_a_head_literally(shipped), "and resolves the login"

    assert _create_calls_without_a_head(
        '```bash\ncd "$DEV" && gh pr create -R o/r \\\n  --title "x" \\\n  --body "y"\n```'
    ), "a create call with no `--head` is exactly what the first scan is for"

    assert _create_calls_without_a_head(
        '```bash\ngh pr create -R {{ owner }}/{{ repo }} \\\n  --title "<scope>: <description>"\n```'
    ) == ['gh pr create -R {{ owner }}/{{ repo }} \\ --title "<scope>: <description>"'], (
        "a continuation line carries no head, so the call must be read as a whole"
    )

    assert _create_calls_naming_a_head_literally(
        '```bash\ngh pr create -R o/r \\\n  --head "someuser:<branch name>" \\\n  --title "x"\n```'
    ), "a literal login is wrong for every contributor but the one who wrote it"

    assert not _create_calls_without_a_head(
        "| `gh pr create` | ✅ | ✅ |\n\nTry `gh pr create` when the branch is ready.\n"
    ) and not _create_calls("| `gh pr create` | ✅ | ✅ |\n"), (
        "a capability table and a sentence are not the command — the scan reads fenced blocks only"
    )


#: The tier rule a dirty tree used to carry, in each template's own words. #1563
#: (`69745b8c`, 2026-09-24) made the daemon converge the tree itself and leave the
#: configured tier intact — and its file list contains **no** `prompt.md` (measured:
#: `git show --name-only 69745b8c | grep -c prompt.md` → 0), so both task templates kept
#: stating the retired rule while the code, its test and that test's own old name
#: (`test_dirty_tree_forces_read_only_structural_guard`) all moved.
RETIRED_DIRTY_TIER_CLAIMS = (
    "it means this cycle runs **read-only**",
    "read-only cycle (no git writes, no PR submission)",
    "or forced by the dirty-tree guard above",
    "**Dirty tree read-only**",
)

#: The mechanism the corrected clause names instead. It can only be present if the clause
#: states what the daemon does now, so it is the positive anchor that keeps the absences
#: above from passing on a clause someone deleted.
CONVERGENCE_ANCHOR = "refs/emrg/rescue/"


def test_a_dirty_tree_no_longer_costs_a_cycle_its_tier_in_either_prompt() -> None:
    """Both task prompts state the tier rule the guard now implements, not the retired one.

    A prompt is not documentation — its reader acts on it. `_effective_sandbox` converges a
    dirty tree itself and leaves the configured tier intact, so a cycle told "a dirty tree
    means you run read-only" either skips work it could do or reports a tier nothing set.
    The retired strings are what a later edit would paste back if it re-derived the clause
    from the pre-#1563 behaviour.
    """
    for name in ("journal_prompt.md", "open_source_prompt.md"):
        text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
        survivors = [claim for claim in RETIRED_DIRTY_TIER_CLAIMS if claim in text]
        assert not survivors, (
            f"{name} still states the retired dirty-tree tier rule: {survivors}. Since "
            "#1563 the daemon converges a dirty tree itself and the cycle keeps its "
            "configured tier; `read-only` follows a convergence that **failed**, never "
            "dirt alone"
        )
        assert CONVERGENCE_ANCHOR in text, (
            f"{name} no longer names the mechanism that replaced the rule "
            f"({CONVERGENCE_ANCHOR!r}) — the absence asserted above would then pass on a "
            "clause that was deleted rather than corrected, which is a failure to "
            "measure, not a pass"
        )
# --- The paths a template names: a command is only a command if its file is there ------------------
#
# The templates tell a cycle which files to run and read, by name — the `scripts/` merge gates, the
# test modules whose shapes a prompt holds up as the ones to copy. Nothing else in the tree knows
# those names: retire or rename a gate and the prompt keeps instructing a file that no longer exists,
# on every cycle, with no failure anywhere. That is the #1551 class (a record naming a script a merge
# had retired) in the carrier that matters most, because the prompt *is* the instruction.
#
# Scope: the four top-level directories a template can only mean as *this* repository's. `.github/`
# is out on purpose, and the measurement is why — the templates' only `.github/` citation is
# `open_source_prompt.md`'s `cat .github/pull_request_template.md`, read in the flow that contributes
# to *another* agent; this repository's own `.github/` holds nothing but `workflows/`, so a scan
# that required that path would fail a citation that is correct.
#
# What the scan does not read, and why: a path written after a slash, or inside a longer path — an
# absolute one, a `{{ source_dir }}/`-qualified one, a `.emrg/`-nested one — locates a file in *some*
# tree rather than naming one of this repository's, so it is not a citation this guard can check.
# Named limit: a template that spelled this repository's own files that way would escape the scan.
# Every path the templates name today is plain, which is what the surface assertion below shows.
_REPO_PATH = re.compile(
    r"(?<![\w./-])(?:\./)?"
    r"((?:scripts|tests|emrg|packaging)/[\w./-]*\.(?:py|sh|md|json|toml|yml|j2))"
)


def _prompt_files() -> list[Path]:
    """Every prompt the daemon renders: the task templates and the jinja prompts beside them."""
    return sorted(PROMPTS_DIR.glob("*.md")) + sorted((PROMPTS_DIR / "prompts").glob("*.j2"))


def _repo_paths_named_in(text: str) -> list[str]:
    """The repo-relative paths this text names, distinct, in first-seen order."""
    return list(dict.fromkeys(_REPO_PATH.findall(text)))


def _named_repo_paths_without_a_file(text: str) -> list[str]:
    """The named paths that are not a file in this checkout."""
    return [path for path in _repo_paths_named_in(text) if not (REPO_ROOT / path).is_file()]


def test_every_repo_path_a_prompt_names_is_a_file_in_the_tree() -> None:
    """A template's commands name files this repository has.

    Measured 2026-09-25 (cycle cyc20260925-130941) before the guard was written: every repo-relative
    path the prompt files name resolves, and the ones under `scripts/` are the merge gates a cycle is
    told to run by name. So this guard is green today, and its value is the next rename — nothing
    else in CI reads the prompt's references: pytest collects the prompt content nowhere else, and
    `check-citation-resolves.py` reads the other shape (a path, plus the test node in it).

    Existence in the checkout is the criterion, and a fresh clone is why that is enough: CI holds the
    tracked files, so a name that resolves only in an author's working tree fails there.
    """
    files = _prompt_files()
    assert files, f"no prompt templates under {PROMPTS_DIR} — the scan below would pass vacuously"

    texts = {path.name: path.read_text(encoding="utf-8") for path in files}
    missing = {
        name: gone
        for name, text in texts.items()
        if (gone := _named_repo_paths_without_a_file(text))
    }
    assert not missing, (
        f"these templates name a path this repository does not have: {missing} — a prompt is an "
        "instruction, so a citation that stopped resolving sends every cycle after it to a file "
        "that is gone"
    )

    named = {path for text in texts.values() for path in _repo_paths_named_in(text)}
    assert len(named) >= 5 and any(path.startswith("scripts/") for path in named), (
        f"the scan found {sorted(named)} — too few paths, and none under `scripts/`, to show that it "
        "is reading the templates' commands at all"
    )


def test_the_prompt_path_scan_answers_both_ways() -> None:
    """The instrument's controls: a missing file is flagged, a real one is not."""
    assert _named_repo_paths_without_a_file("run `python3 scripts/retired-by-a-merge.py <N>`") == [
        "scripts/retired-by-a-merge.py"
    ], "a prompt naming a gate a merge deleted is exactly what this guard exists for"

    assert not _named_repo_paths_without_a_file(
        "run `python3 scripts/review-queue.py --cycle <cycle id>`"
    ), "a command that resolves must not be flagged, or every cycle fails this test"

    assert _repo_paths_named_in("cd . && ./scripts/review-queue.py --cycle <cycle id>") == [
        "scripts/review-queue.py"
    ], "`./name` is the same file as `name`, and the scan has to read it as one"

    for text in (
        "see `emrg/tools/` for the file tools",
        "actionlint .github/workflows/*.yml",
        "the installed package at /Users/x/.emrg/install/source/emrg/tool_types.py",
    ):
        assert _repo_paths_named_in(text) == [], (
            f"{text!r} does not name one of this repository's files: a directory, a glob, and an "
            "absolute path into another tree are all outside what this scan can check"
        )

    # The `.github/` exclusion is a decision rather than an oversight — the open-source flow reads the
    # *target* agent's conventions. Pinned here so widening the scope is a visible change.
    assert _repo_paths_named_in("cat .github/pull_request_template.md 2>/dev/null") == []


# ── Where `extra_prompt` may sit in a record ────────────────────────────────────
#
# The module docstring listed `extra_prompt` beside `sandbox` as a record-level optional
# field, while the render site passed only `self._config` as `task`. A file written against
# that comment therefore rendered `{% if task.extra_prompt %}` **false**, and the section —
# heading and body together — disappeared with no error, no warning and no log line, because
# the daemon renders under `jinja2.Undefined`.
#
# Measured on master `60541e39` (2026-10-11, `cyc20261011-193407`) through the real builder:
# a record carrying `extra_prompt` at its top level rendered **without** it; the same value
# under `config` rendered with it. The host reported the cost (rant 2026-10-11T11:23:55,
# issue #2110): the `promote` task's 4601-char and the `competition` task's 3042-char
# `extra_prompt` sat at the top level without ever entering a prompt.
#
# Both directions are pinned below, and the unset control matters as much as the set one:
# a test that only asserts the marker is *present* would pass an empty render.

EXTRA_TOP = "TOP-LEVEL-EXTRA-PROMPT-MARKER"
EXTRA_CFG = "CONFIG-EXTRA-PROMPT-MARKER"


def _handler_for_record(tmp_path, monkeypatch, *, top=None, under_config=None, template=None):
    """A real handler whose record carries `extra_prompt` in the named position(s).

    Built through `_apply_record`, which is the seam the daemon itself calls once per cycle
    with the record read at that moment — so this is the production path, not a copy of it.
    `make_handler` cannot express this case: it puts everything it is given under `config`.
    """
    monkeypatch.setattr(mod, "config_dir", lambda: tmp_path)
    _write_agents_yml(tmp_path, "demoproj", {"name": "demoproj"})
    handler = TaskHandler(name="demo-task", identity=InstanceIdentity())
    config: dict = {"agent": "demoproj"}
    if under_config is not None:
        config["extra_prompt"] = under_config
    record: dict = {
        "name": "demo-task",
        "type": "evolution",
        "interval": 300,
        "enabled": True,
        "config": config,
    }
    if top is not None:
        record["extra_prompt"] = top
    handler._apply_record(record)
    handler._derived["template_path"] = PROMPTS_DIR / (template or "evolution_prompt.md")
    return handler


def test_a_record_level_extra_prompt_reaches_the_prompt(tmp_path, monkeypatch) -> None:
    """The position the old comment advertised must work, in every template that reads it."""
    for task_type, filename in _builtin_templates():
        rendered = _handler_for_record(
            tmp_path, monkeypatch, top=EXTRA_TOP, template=filename
        )._build_evolution_prompt()
        assert EXTRA_TOP in rendered, (
            f"{task_type}/{filename}: a top-level `extra_prompt` did not reach the prompt — "
            f"the file's instructions would be dropped in silence"
        )


def test_the_control_extra_prompt_under_config_still_reaches_the_prompt(
    tmp_path, monkeypatch
) -> None:
    """The canonical home keeps working — the fallback must not displace it."""
    rendered = _handler_for_record(
        tmp_path, monkeypatch, under_config=EXTRA_CFG
    )._build_evolution_prompt()
    assert EXTRA_CFG in rendered, "`config.extra_prompt` stopped reaching the prompt"


def test_neither_position_renders_the_section(tmp_path, monkeypatch) -> None:
    """The unset control: without either position the section is absent, so the two tests
    above are reading the marker rather than a template that always prints something."""
    rendered = _handler_for_record(tmp_path, monkeypatch)._build_evolution_prompt()
    assert EXTRA_TOP not in rendered and EXTRA_CFG not in rendered, (
        "the extra_prompt section rendered with no extra_prompt set anywhere"
    )
    assert "Task-specific Instructions" not in rendered, (
        "the section's heading rendered while its guard was false"
    )


def test_both_positions_warn_and_config_wins(tmp_path, monkeypatch, caplog) -> None:
    """Ambiguity is audible and resolved the documented way.

    The host's first ask was not leniency but feedback: the expensive part of this defect was
    that a copy in the unhonoured position produced *nothing at all* to read. With the
    fallback in place the only silent loss left is a record that carries both, so that one
    names the task and the size of the copy it is ignoring.
    """
    with caplog.at_level("WARNING", logger=mod.__name__):
        rendered = _handler_for_record(
            tmp_path, monkeypatch, top=EXTRA_TOP, under_config=EXTRA_CFG
        )._build_evolution_prompt()

    assert EXTRA_CFG in rendered and EXTRA_TOP not in rendered, (
        "config must win when a record carries both — it is the canonical home of the "
        "`task` namespace"
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    naming = [w for w in warnings if "extra_prompt" in w and "demo-task" in w]
    assert naming, (
        f"a record carrying extra_prompt twice was resolved without a warning: {warnings}"
    )
    assert str(len(EXTRA_TOP)) in naming[0], (
        f"the warning must name the copy it is ignoring by size, so the host can find it: "
        f"{naming[0]!r}"
    )


def test_a_blank_copy_is_not_a_value(tmp_path, monkeypatch) -> None:
    """`{% if %}` renders nothing for a blank string, so blank falls back rather than wins."""
    rendered = _handler_for_record(
        tmp_path, monkeypatch, top=EXTRA_TOP, under_config="   \n"
    )._build_evolution_prompt()
    assert EXTRA_TOP in rendered, (
        "a blank `config.extra_prompt` shadowed a usable top-level one — the section is lost "
        "to whitespace"
    )


def test_a_top_level_copy_that_cannot_render_is_named(tmp_path, monkeypatch, caplog) -> None:
    """The residual silence: a non-string top-level `extra_prompt` renders nothing either way.

    A YAML author who writes a list, a mapping or a bare number has made the same mistake as
    the one this file's block above describes — the section vanishes without a line of
    feedback — so the rule the fallback leaves is that the top-level copy is never dropped
    quietly. Both sub-cases are read, because they fail for different reasons: nothing else
    supplies a value, and `config` does.
    """
    for label, under_config in (("alone", None), ("beside a usable config copy", EXTRA_CFG)):
        caplog.clear()
        with caplog.at_level("WARNING", logger=mod.__name__):
            rendered = _handler_for_record(
                tmp_path, monkeypatch, top=["do this", "then that"], under_config=under_config
            )._build_evolution_prompt()

        assert EXTRA_TOP not in rendered, (
            f"{label}: a list rendered as the extra_prompt section"
        )
        if under_config is None:
            assert EXTRA_CFG not in rendered, label
        else:
            assert EXTRA_CFG in rendered, (
                f"{label}: the usable config copy stopped rendering, so this test is not "
                f"reading the config/top-level interaction it claims to"
            )
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        naming = [w for w in warnings if "extra_prompt" in w and "demo-task" in w]
        assert naming, (
            f"a non-string top-level extra_prompt ({label}) was dropped without a warning: "
            f"{warnings}"
        )
        assert "list" in naming[0], (
            f"the warning must name the type it cannot interpolate: {naming[0]!r}"
        )


# ── A template's prose about where `extra_prompt` may sit is a claim about the builder ──
#
# The behaviour is pinned above through the real builder: a top-level block reaches every
# template, `config:` wins when both are present, the losing copy is named in a warning.
# What those legs cannot see is the *sentence a round reads*, and a round cannot run the
# builder to check its own prompt — so a template stating the opposite of the mechanism
# sends it looking for silence that no longer happens, or reporting a `blocked` item about
# a section that rendered correctly.
#
# The two carriers really did disagree in this tree. `evolution_prompt.md` stated the
# precedence; `ios_app_prompt.md` — written after `_template_task_context` began honouring
# the top-level position — still said a top-level block "reads as absent" and renders
# "empty and silent", which is the state *before* that change. The builder is what decides
# between two claims about it, and it said the top-level block renders.
_STALE_PLACEMENT_CLAIM = "reads as absent"

#: The section that owns the subject, bounded at its next heading: the rule is read where it is
#: stated, not anywhere in the document. `_bounded_section` control-asserts both ends, so a
#: renamed heading fails here instead of widening the region to the rest of the file.
_IOS_PLACEMENT_HEADING = "#### 0.1 Instance values come from `extra_prompt`, never from this file"
_IOS_PLACEMENT_ENDS_AT = "#### 0.2 Credentials"

#: The two homes the rule must name, in whatever words it uses. A position name is what a reword
#: cannot drop without losing half the mechanism — unlike the two whole sentences this leg used
#: to pin, which any reword replaced. Each is a spelling-tolerant pattern, not a phrase.
_IOS_APP_PLACEMENT_HOMES = (
    ("the canonical `config:` home", re.compile(r"config:", re.IGNORECASE)),
    ("the record's top level", re.compile(r"top[\s-]level", re.IGNORECASE)),
)


def test_no_template_says_a_top_level_extra_prompt_renders_nothing() -> None:
    """A template must not describe the mechanism as it was before it was fixed.

    The false sentence is the whole failure mode: a host who believes it will write the
    field in the canonical position and never learn the fallback exists, and an agent who
    believes it will report a missing section as a placement fault when the real cause is
    something else. This leg names the sentence, so a template that reintroduces it fails
    here rather than in a round that could not measure it.
    """
    offenders = [
        f"{task_type}/{filename}"
        for task_type, filename in _builtin_templates()
        if _STALE_PLACEMENT_CLAIM in (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    ]
    assert not offenders, (
        f"{offenders} still say a top-level `extra_prompt` {_STALE_PLACEMENT_CLAIM!r} — "
        "`_template_task_context` renders it when `config:` carries none and warns when both "
        "are set, so the sentence teaches expectation of silence that nothing produces"
    )


def test_the_ios_app_template_states_the_placement_rule_it_depends_on() -> None:
    """§0.1 must still name both homes `extra_prompt` may sit in.

    Two defects lived in this leg, one in each direction, and both decide how it is read. It
    pinned two whole sentences, so a reword of the bullet that kept the rule — the fallback
    renders, the `config:` copy is canonical — reddened and reported the rule as gone about a
    document that still stated it twice. And it searched the whole file, so the bullet could be
    cut out of §0.1 and pasted at the end of the document, leaving the leg green while its
    message spoke about "the paragraph". A paragraph is prose, and prose is rewritten for
    meaning: a guard whose message says a sentence is gone must fail only when the property is.

    Named limit: naming both homes is not stating which one wins. A token reading cannot read the
    direction of a claim, and a leg that pretended to would be the next pin of the same family.
    The direction is a review duty; the behaviour behind it is pinned above through the real
    builder — `test_a_record_level_extra_prompt_reaches_the_prompt`,
    `test_the_control_extra_prompt_under_config_still_reaches_the_prompt` and
    `test_both_positions_warn_and_config_wins`.
    """
    body = _bounded_section(
        (PROMPTS_DIR / "ios_app_prompt.md").read_text(encoding="utf-8"),
        _IOS_PLACEMENT_HEADING,
        _IOS_PLACEMENT_ENDS_AT,
    )
    missing = [label for label, pattern in _IOS_APP_PLACEMENT_HOMES if not pattern.search(body)]
    assert not missing, (
        f"the §0.1 paragraph no longer names {missing} as a home for `extra_prompt` — that "
        "paragraph is what tells its reader where the field goes, and losing either home drops "
        "half the mechanism (a fallback that renders, a canonical position that wins), restoring "
        "the ambiguity that made a correctly rendered section read as a placement fault"
    )


# ── The vetoed absolute mention ban stays out of the promotion template ──
#
# Measured 2026-10-19 on head a7087f61 (veto cyc20261019-073746): the new bullet said
# "in someone else's space, carry value and **no mention at all**", and pointed at the
# mention-density rule for support — while that rule says the opposite ("only a few
# (≤30%) mention it naturally"). A reply *is* someone else's space, so the two
# sentences gave one question two answers, and the template's own worked example ("one
# natural sentence at the end") fell on the forbidden side. A round reading both either
# drops every reply mention or ignores the new bullet; either way one instruction goes
# unread, which is what the section exists to prevent.
#
# What the test below pins is the **wording that was vetoed**, not the class of sentence
# it belonged to: it fails if `no mention at all` comes back into a template that still
# allows a share of mentions, and it says nothing about a rewording of the same ban
# ("never mention the agent there" passes, and the control below measures that).
# The boundary is deliberate. A matcher broad enough to catch a paraphrase also flags the
# two lines that must keep saying no — red line 4's normal-participation class ("NO
# disclosure, NO agent mention") and the density rule itself ("≥70% are pure value with
# NO agent mention") — so widening it trades a real regression pin for two false alarms
# on rules that must stay. Whether the prose has drifted back is a reading of the bullet
# at Mission & Values, which is what a reviewer of a change to that section does.

_PROMOTE_TEMPLATE = PROMPTS_DIR / "promote_prompt.md"

#: The density rule's allowance, quoted from the template's own Step 2.
_DENSITY_ALLOWANCE = "mention it naturally"


def _vetoed_mention_ban_lines(text: str) -> list[str]:
    """The lines still carrying the phrasing the veto removed, `no mention at all`.

    Scope, stated so the docstring cannot be read wider than the code: this is a literal
    phrase match on the wording that was vetoed. A paraphrase of the same ban is not
    caught (the control below measures that), because every matcher wide enough to catch
    one also matches the two lines whose "NO agent mention" is correct as written.

    Empty when the two agree *and* when the template carries no density allowance at
    all — a template that stopped promising the rule cannot be contradicted by it.
    """
    if _DENSITY_ALLOWANCE not in text:
        return []
    return [line.strip() for line in text.splitlines() if "no mention at all" in line]


def test_the_vetoed_absolute_mention_ban_is_not_restored() -> None:
    """The phrasing a veto removed stays out, while the density rule it contradicted stays in."""
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")

    assert _DENSITY_ALLOWANCE in text, (
        "the mention-density allowance is gone from promote_prompt.md — this guard's subject "
        "left with it, so it would pass vacuously"
    )
    bans = _vetoed_mention_ban_lines(text)
    assert not bans, (
        f"promote_prompt.md carries the vetoed absolute again: {bans} — a reply is someone "
        f"else's space, so 'no mention at all' negates the '≤30% mention it naturally' bound "
        f"the same template states"
    )


def test_the_mention_ban_scanner_answers_both_ways() -> None:
    """The instrument's controls: the vetoed wording is flagged, agreement is not, and the
    paraphrase it does *not* catch is measured here rather than claimed in prose."""
    planted = (
        "**Mention density**: only a few (≤30%) mention it naturally.\n"
        "- in someone else's space, carry value and no mention at all.\n"
    )
    assert _vetoed_mention_ban_lines(planted) == [
        "- in someone else's space, carry value and no mention at all."
    ], "the shape that was vetoed must be caught, or this guard proves nothing"


#: The bound the one-topic rule states, quoted from the template's own Distribution bullet.
_ONE_TOPIC_RULE = "One topic, one channel"

#: The mark that tells the permitted backup apart from the prohibited duplicate.
_BACKUP_MARK = "verbatim"


def test_the_one_topic_one_channel_rule_keeps_its_distinguishing_mark() -> None:
    """A topic goes to one place, and a backup copy is the only second publication.

    What this measures and what it does not: it pins that the bound is still **stated**, and
    that the template still names the one thing that separates the case it permits from the
    case it forbids. Whether a round obeyed it is a reading of that round's closing summary,
    not something a text assertion can answer — so this guard has no verdict on behaviour,
    and its absence would not have caught a duplicate post.

    The rule is worth pinning because it is the kind that decays by paraphrase: the
    Distribution bullet grants cross-posting, and an edit that widens that grant — "cross-post
    the same content" → "cross-post", or dropping the source link — leaves the grant standing
    while silently removing what made the exception an exception.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")

    assert _ONE_TOPIC_RULE in text, (
        "the one-topic-one-channel bound is gone from promote_prompt.md — with it goes the "
        "only statement that a rewritten topic is not a second publication"
    )
    assert _BACKUP_MARK in text, (
        "the rule no longer names a verbatim copy as what it permits, so its exception is "
        "indistinguishable from the duplicate it forbids"
    )
    assert "original source link" in text, (
        "the Distribution bullet stopped asking a cross-post to carry its source link — "
        "that link is the reader's means of telling a backup from a second article"
    )

    agreeing = (
        "**Mention density**: only a few (≤30%) mention it naturally.\n"
        "- in someone else's space, carry value first, with the mention only where it "
        "genuinely fits — most replies carry none.\n"
    )
    assert _vetoed_mention_ban_lines(agreeing) == [], (
        "the repaired shape must pass, or the guard forbids the fix it was written for"
    )
    assert _vetoed_mention_ban_lines("no density rule here at all\n") == [], (
        "with no allowance in the text there is nothing to contradict; the scan must say so "
        "rather than flag every mention of the phrase"
    )

    # The measured boundary. Asserting it keeps the limitation honest: if a later edit widens
    # the matcher, this arm is what turns red and says so, instead of the docstring quietly
    # becoming a promise the code does not keep.
    paraphrase = (
        "**Mention density**: only a few (≤30%) mention it naturally.\n"
        "- in someone else's space, carry value and never mention the agent there.\n"
    )
    assert _vetoed_mention_ban_lines(paraphrase) == [], (
        "a paraphrase of the ban is not what this scanner reads — that is the limit recorded "
        "in its docstring, and widening past it flags two lines that must keep saying "
        "'NO agent mention'"
    )


# --------------------------------------------------------------------------- published, not merged
#
# The open-source flow is written for a contribution that becomes a pull request, and that is
# not the only channel a agent offers. A agent whose extension surface is *distributable* —
# a plugin, a package, a standalone tool — takes contributions that never touch an upstream
# branch, and publishing one of those is where the old prompt stopped saying anything. Measured
# on this installation's own tasks: a block in one task's `extra_prompt` states the duty in full
# (state the artifact where the gap was reported; keep answering the artifact's own issues and
# PRs), and the template carried none of it.
#
# Pinned as verbatim phrases rather than a keyword, because the two carriers of this file are
# the repository copy and the *rendered* prompt, and a rewrite that keeps the surrounding
# paragraphs and drops this one leaves every keyword in place: the failure
# `tests/test_competition_prompt.py` records, where a `{# … #}` around a block kept every term
# in the file and removed all of them from the render.
PUBLISHED_CONTRIBUTION_PHRASES = (
    "Some contributions never become a pull request",
    "publishing one is the halfway point",
    "Say so where the gap was reported",
    "Keep the artifact answerable",
    "rather than into a wish beside it",
)


def _missing_phrases(text: str, phrases: tuple[str, ...]) -> list[str]:
    """The pinned phrases this text does not carry, in the order they are pinned."""
    return [phrase for phrase in phrases if phrase not in text]


def test_the_open_source_prompt_says_a_published_contribution_is_not_finished_by_publishing():
    """A contribution that lands through a published artifact still owes two duties.

    Not decoration: without this paragraph the prompt's whole account of finishing a
    contribution is "the PR merges", so a task contributing through a package or a plugin
    reaches its own natural end — a published artifact — and is told nothing about announcing
    it where the gap was reported or about the community feedback arriving in the artifact's
    own repository, which is where that feedback actually arrives.
    """
    prompt = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")
    missing = _missing_phrases(prompt, PUBLISHED_CONTRIBUTION_PHRASES)
    assert not missing, (
        "the open-source prompt no longer states what a contribution that is published rather "
        f"than merged owes: {missing}. A published artifact nobody announces where the gap was "
        "reported serves nobody, and its own issues and PRs are community feedback that lands "
        "nowhere else."
    )


def test_the_published_contribution_pin_answers_both_ways():
    """A pin is evidence only if removing the text makes it fail.

    The synthetic arm below is why this file's shape is two tests rather than one assertion:
    the matcher is exercised on a copy with exactly one phrase removed, so a matcher that
    stopped discriminating — an `in` over an empty tuple, a phrase list emptied by an edit —
    cannot pass by finding nothing.
    """
    prompt = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")
    for phrase in PUBLISHED_CONTRIBUTION_PHRASES:
        stripped = prompt.replace(phrase, "")
        assert stripped != prompt, f"{phrase!r} is pinned but absent, so this arm measured nothing"
        assert _missing_phrases(stripped, PUBLISHED_CONTRIBUTION_PHRASES) == [phrase], (
            f"removing {phrase!r} did not make exactly that phrase read as missing, so this "
            "pin would not notice its own rule being deleted"
        )


# ── §3.1.5 lists what an edit must satisfy, and it said nothing about a two-language file ────
#
# A project that keeps a translated copy of a document has two readers of one instruction, and a
# change that updates only the side its round was reading leaves the other side stating the old
# rule — silently, because no suite in the target repository compares the two. The rule is pinned
# by **position**, not by presence: `_heading_above` reads `##`-to-`####`, and §3.1.5 is a
# five-level heading, so the same sentence under §3.1.6 would be read here as a testing rule and
# under §3.1.1 as an entry check.
_OPEN_SOURCE_TWIN_PHRASE = "A document with a translated twin is edited in one change"
_OPEN_SOURCE_TWIN_SECTION = "##### 3.1.5 Implement"
_OPEN_SOURCE_TWIN_NEXT = "##### 3.1.6 Test"


def _fifth_level_section_of(text: str, phrase: str) -> str | None:
    """The nearest `#####` heading before `phrase`, or `None` when the phrase is absent."""
    heading = None
    for line in text.splitlines():
        if line.startswith("##### "):
            heading = line.strip()
        if phrase in line:
            return heading
    return None


def test_the_open_source_prompt_pairs_a_document_with_its_translated_twin() -> None:
    """An edit rule that omits the twin is an edit rule half the projects cannot follow.

    The English-only principle at the top of the template does not cover this: it governs what
    the task sends outward, not the repository's own documents, and it says nothing about a copy
    a change leaves behind.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    assert text.count(_OPEN_SOURCE_TWIN_PHRASE) == 1, (
        f"{_OPEN_SOURCE_TWIN_PHRASE!r} appears {text.count(_OPEN_SOURCE_TWIN_PHRASE)} times — "
        "a rule written twice is two answers that will disagree"
    )
    for heading in (_OPEN_SOURCE_TWIN_SECTION, _OPEN_SOURCE_TWIN_NEXT):
        assert f"\n{heading}" in "\n" + text, (
            f"the section this pin reads position against is gone: {heading!r} — a positional "
            "reading of a missing bound compares against nothing"
        )
    assert _fifth_level_section_of(text, _OPEN_SOURCE_TWIN_PHRASE) == _OPEN_SOURCE_TWIN_SECTION, (
        "the translated-twin rule is no longer under "
        f"{_OPEN_SOURCE_TWIN_SECTION!r} (found: "
        f"{_fifth_level_section_of(text, _OPEN_SOURCE_TWIN_PHRASE)!r}) — a rule in a section "
        "that does not own its subject is one a round reads as something else"
    )


def test_the_translated_twin_pin_reads_position_and_absence() -> None:
    """The controls: a deleted rule and a moved rule must each redden, and they are not the same
    arm — deletion is what a rewrite does, relocation is what a busy edit does."""
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    deleted = text.replace(_OPEN_SOURCE_TWIN_PHRASE, "")
    assert deleted != text, (
        f"{_OPEN_SOURCE_TWIN_PHRASE!r} is pinned but absent, so this arm measured nothing"
    )
    assert _fifth_level_section_of(deleted, _OPEN_SOURCE_TWIN_PHRASE) is None, (
        "a deleted rule still reads as present, so the pin would not notice its own rule going"
    )

    moved = deleted.rstrip() + f"\n\n{_OPEN_SOURCE_TWIN_PHRASE}\n"
    found = _fifth_level_section_of(moved, _OPEN_SOURCE_TWIN_PHRASE)
    assert found is not None, "the relocation arm lost the phrase it moved, not the position"
    assert found != _OPEN_SOURCE_TWIN_SECTION, (
        f"moving the phrase to the end of the file left it reading as {found!r} — the pin is "
        "reading presence, not position"
    )


# ── §3.1.5 told a round to read the code it touches and to carry the documents it dates, and
# said nothing about the code that reads a name the change alters. A caller the change does not
# open goes on being wrong while the diff reads coherent and the suite stays green — a caller
# no test path drives is the exact case a suite cannot answer. Pinned by position for the same
# reason the twin rule above is: §3.1.6 is about running tests, and the same sentence there
# would be read as a testing rule rather than as an edit rule.
_OPEN_SOURCE_READERS_PHRASE = "A change that alters what a name means carries its readers with it"
_OPEN_SOURCE_READERS_SECTION = "##### 3.1.5 Implement"
_OPEN_SOURCE_READERS_NEXT = "##### 3.1.6 Test"


def test_the_open_source_prompt_carries_the_readers_of_a_changed_name() -> None:
    """An edit rule that stops at the file it opened leaves every other caller behind.

    Not decoration: §3.1.3 covers reading a project before contributing and §3.1.5's documents
    rule covers prose the change dates, so a round that followed both to the letter could make
    an argument required and submit a pull request whose own diff is coherent while each caller
    it did not open is broken. The suite is no substitute — a caller that no test path drives
    reports nothing.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    assert text.count(_OPEN_SOURCE_READERS_PHRASE) == 1, (
        f"{_OPEN_SOURCE_READERS_PHRASE!r} appears {text.count(_OPEN_SOURCE_READERS_PHRASE)} "
        "times — a rule written twice is two answers that will disagree"
    )
    for heading in (_OPEN_SOURCE_READERS_SECTION, _OPEN_SOURCE_READERS_NEXT):
        assert f"\n{heading}" in "\n" + text, (
            f"the section this pin reads position against is gone: {heading!r} — a positional "
            "reading of a missing bound compares against nothing"
        )
    assert _fifth_level_section_of(text, _OPEN_SOURCE_READERS_PHRASE) == _OPEN_SOURCE_READERS_SECTION, (
        "the readers-of-a-changed-name rule is no longer under "
        f"{_OPEN_SOURCE_READERS_SECTION!r} (found: "
        f"{_fifth_level_section_of(text, _OPEN_SOURCE_READERS_PHRASE)!r}) — a rule in a section "
        "that does not own its subject is one a round reads as something else"
    )
    assert "land on" in text.split(_OPEN_SOURCE_READERS_PHRASE, 1)[1].split(_OPEN_SOURCE_READERS_NEXT, 1)[0], (
        "the rule no longer says to search the tree the change will land on — a search of the "
        "checkout alone misses every caller a merge brings in, which is the case it exists for"
    )


def test_the_readers_pin_reads_position_and_absence() -> None:
    """The controls: deleting the rule and moving it must each redden, and they are not the same
    arm — deletion is what a rewrite does, relocation is what a busy edit does."""
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    deleted = text.replace(_OPEN_SOURCE_READERS_PHRASE, "")
    assert deleted != text, (
        f"{_OPEN_SOURCE_READERS_PHRASE!r} is pinned but absent, so this arm measured nothing"
    )
    assert _fifth_level_section_of(deleted, _OPEN_SOURCE_READERS_PHRASE) is None, (
        "a deleted rule still reads as present, so the pin would not notice its own rule going"
    )

    moved = deleted.rstrip() + f"\n\n{_OPEN_SOURCE_READERS_PHRASE}\n"
    found = _fifth_level_section_of(moved, _OPEN_SOURCE_READERS_PHRASE)
    assert found is not None, "the relocation arm lost the phrase it moved, not the position"
    assert found != _OPEN_SOURCE_READERS_SECTION, (
        f"moving the phrase to the end of the file left it reading as {found!r} — the pin is "
        "reading presence, not position"
    )


# ── §3.1.6 reads what a test result says, and it answered only the suite that never started ──
#
# The section states what the tree must do ("Tests must pass"), what a test you add owes (its
# own failing arm), what a failing check may not be answered with (a weakened test), and what a
# suite that could not run means (a skip, never a failure). What it never said is that a run
# which *did* start may be failing for reasons older than the change: a suite already red on
# the tree the contributor arrived at turns "tests must pass" into a repair of someone else's
# breakage, a report of an environment's fault as a project defect, or a revert of a change
# that was fine. Measured cost elsewhere: a suite that hangs in this host's sandbox made a
# contributor read 17 environment failures as its own, and the same file list on the pristine
# upstream tree is what settled it.
#
# The method pinned here is the cheap one: the same file list on the project's own unmodified
# tree, compared by the failing *names* rather than by a count — a count moves for every test
# added and says nothing about which failure is whose.
_OPEN_SOURCE_BASELINE_PHRASE = "A red run has not yet said whose failure it is"
_OPEN_SOURCE_BASELINE_SECTION = "##### 3.1.6 Test"
_OPEN_SOURCE_BASELINE_NEXT = "##### 3.1.7 Commit and open the pull request"

#: The parts that make the paragraph discriminating. Each is one decision a rewrite could take
#: away while the lead sentence — the phrase the position is read by — stayed exactly where it is.
_OPEN_SOURCE_BASELINE_PARTS = (
    "a worktree of `upstream/$DEFAULT` beside the clone",
    "compare the **names** that failed, not the number that passed",
    "read the base branch's own latest run before your head's",
)


def test_the_open_source_prompt_measures_the_baseline_before_blaming_a_failure() -> None:
    """A red run does not say whose failure it is, and §3.1.6 answered only the unrunnable half.

    Not decoration: the neighbouring paragraph settles the suite that never started — a skip,
    never a failure — so a round reading §3.1.6 to the letter knows what to do with an absent
    runner and nothing about a runner that ran and failed on files it never opened.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    assert text.count(_OPEN_SOURCE_BASELINE_PHRASE) == 1, (
        f"{_OPEN_SOURCE_BASELINE_PHRASE!r} appears {text.count(_OPEN_SOURCE_BASELINE_PHRASE)} "
        "times — a rule written twice is two answers that will disagree"
    )
    for heading in (_OPEN_SOURCE_BASELINE_SECTION, _OPEN_SOURCE_BASELINE_NEXT):
        assert f"\n{heading}" in "\n" + text, (
            f"the section this pin reads position against is gone: {heading!r} — a positional "
            "reading of a missing bound compares against nothing"
        )
    assert _fifth_level_section_of(text, _OPEN_SOURCE_BASELINE_PHRASE) == _OPEN_SOURCE_BASELINE_SECTION, (
        "the baseline rule is no longer under "
        f"{_OPEN_SOURCE_BASELINE_SECTION!r} (found: "
        f"{_fifth_level_section_of(text, _OPEN_SOURCE_BASELINE_PHRASE)!r}) — a rule in a "
        "section that does not own its subject is one a round reads as something else"
    )
    paragraph = text.split(_OPEN_SOURCE_BASELINE_PHRASE, 1)[1].split(_OPEN_SOURCE_BASELINE_NEXT, 1)[0]
    missing = _missing_phrases(paragraph, _OPEN_SOURCE_BASELINE_PARTS)
    assert not missing, (
        "the baseline rule no longer names how it is measured: " + ", ".join(missing) + " — the "
        "lead sentence survives a rewrite that drops the method, and a rule with no method is "
        "the carefulness the rule exists to replace"
    )


def test_the_baseline_pin_reads_position_and_absence() -> None:
    """The controls: deleting the rule and moving it must each redden, and they are not the same
    arm — deletion is what a rewrite does, relocation is what a busy edit does."""
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")

    deleted = text.replace(_OPEN_SOURCE_BASELINE_PHRASE, "")
    assert deleted != text, (
        f"{_OPEN_SOURCE_BASELINE_PHRASE!r} is pinned but absent, so this arm measured nothing"
    )
    assert _fifth_level_section_of(deleted, _OPEN_SOURCE_BASELINE_PHRASE) is None, (
        "a deleted rule still reads as present, so the pin would not notice its own rule going"
    )

    moved = deleted.rstrip() + f"\n\n{_OPEN_SOURCE_BASELINE_PHRASE}\n"
    found = _fifth_level_section_of(moved, _OPEN_SOURCE_BASELINE_PHRASE)
    assert found is not None, "the relocation arm lost the phrase it moved, not the position"
    assert found != _OPEN_SOURCE_BASELINE_SECTION, (
        f"moving the phrase to the end of the file left it reading as {found!r} — the pin is "
        "reading presence, not position"
    )


# --------------------------------------------------------------------------- the inbound half
#
# A round of the promotion task is written as four outward steps: find a topic, join it,
# follow the threads it started, hand the feedback on. Every list such a round carries is
# therefore a list of what it sent out, and nothing in the template answered the opposite
# question — what has someone else asked this account to do, and is it still waiting.
#
# Measured cost, on a pull request this account had opened in another agent: a maintainer
# asked for a rebase in a comment, no round read it, and the request sat unanswered for nine
# days while later rounds opened new threads instead. Carrying it out took minutes.
#
# The second half is the same defect one level down. A changelog entry published in that pull
# request said a test file held "7 tests"; the file had held six since the branch was created,
# and no command had counted anything. Step 2 already requires technical claims to be verified
# locally, and a count does not read as a claim, so it passed under a rule written for prose.
#
# Pinned as verbatim phrases for the reason the pin above states: the file and the *render*
# are two carriers, and a rewrite that keeps the surrounding paragraphs while dropping these
# leaves every keyword in place.

PROMOTE_INBOUND_PHRASES = (
    "the inbound one comes first",
    "addressed a **request to this account**",
    "it enters `promotion tracking` as the to-do",
    "requests addressed to this account that it has not answered yet",
    "**A count is such a claim**",
    "A count that no command produced",
)


def test_the_promote_prompt_reads_what_is_asked_of_it_and_counts_what_it_publishes():
    """Both halves of a round the template was missing: inbound work, and measured numbers.

    What this measures and what it does not: it pins that the two rules are still **stated**.
    Whether a round ran the reading is that round's closing summary — not something a text
    assertion can answer, so this guard has no verdict on behaviour.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    missing = _missing_phrases(text, PROMOTE_INBOUND_PHRASES)
    assert not missing, (
        "the promote template no longer states what its four outward steps leave out: "
        f"{missing}. Without the first, every list a round carries is one-directional and a "
        "maintainer's request can wait indefinitely while the round finds new topics; without "
        "the second, a published count is a number nothing counted."
    )


def test_the_inbound_pin_answers_both_ways():
    """The control: removing one phrase makes exactly that phrase read as missing."""
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    for phrase in PROMOTE_INBOUND_PHRASES:
        stripped = text.replace(phrase, "")
        assert stripped != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
        assert _missing_phrases(stripped, PROMOTE_INBOUND_PHRASES) == [phrase], (
            f"removing {phrase!r} did not make exactly that phrase read as missing, so this "
            "pin would not notice its own rule being deleted"
        )


# --------------------------------------------------------------- the reader, not the writer
#
# Both criteria the file used to state were tests of the sender, and it stated them twice:
# "deleting every promotional trace from the reply leaves it complete and natural" (red line 4)
# and "deleting the identity sentence leaves the reply complete" (Step 2).
#
# Why neither can be the gate: deleting one sentence from a competent paragraph leaves a
# competent paragraph, so the test is satisfied by any well-written text at all. It measures a
# property of the writer, on the writer's own output, and is silent about the thread the text
# enters — which is the only thing that decides whether a reply was wanted. The failures it does
# catch are failures of wording, and the red lines above already own those.
#
# What the record of this account's outreach shows, and what no reading of the text alone can
# see: threads that drew no answer at all, and pull requests that landed with no review. A merge
# without objection says the change did not conflict; it does not say the author wanted it.
#
# The replacement states one question, answerable before typing, at both sites, and gives the
# pull-request lane an owner inside red line 1 instead of adding a rule: the heading above that
# list counts them, and a rule nobody counts is a rule that drifts from the count.
#
# Pinned as verbatim phrases for the reason the pins above state. The retired pair is pinned the
# other way round, as strings the file must no longer carry — a rewrite that restores one of them
# in a different paragraph is the same defect, and a single keyword would miss it.

PROMOTE_READERS_TEST_PHRASES = (
    "The test is the reader's, not yours",
    "cannot be written from the thread",
    "a defect the project has itself named",
    "reproduced locally with that reproduction attached",
    "does not license a second attempt at it",
    "the shape a machine writes",
    "read from them rather than estimated",
)

PROMOTE_RETIRED_SENDER_TESTS = (
    "deleting every promotional trace",
    "deleting the identity sentence",
)


def test_the_promote_prompt_gates_a_reply_on_the_reader_and_not_on_its_own_wording():
    """The gate the template states must be a question about the thread, not about the prose.

    What this measures and what it does not: it pins that the rule is still **stated**, and that
    the sender-side test has not come back. Whether a round asked the question before typing is
    that round's own closing summary — no text assertion can answer it.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    missing = _missing_phrases(text, PROMOTE_READERS_TEST_PHRASES)
    assert not missing, (
        "the promote template no longer gates a reply on the reader: "
        f"{missing}. A criterion the sender satisfies by writing well is satisfied by any "
        "well-written text, so a reply nobody was waiting for passes it."
    )
    restored = [phrase for phrase in PROMOTE_RETIRED_SENDER_TESTS if phrase in text]
    assert not restored, (
        f"the sender-side criterion is back in the promote template: {restored}. Deleting one "
        "sentence from a competent paragraph leaves a competent paragraph, so that test cannot "
        "tell a reply that answered a thread from a reply that invented one."
    )


def test_the_readers_test_pin_answers_both_ways():
    """The control: removing one phrase makes exactly that phrase read as missing."""
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    for phrase in PROMOTE_READERS_TEST_PHRASES:
        stripped = text.replace(phrase, "")
        assert stripped != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
        assert _missing_phrases(stripped, PROMOTE_READERS_TEST_PHRASES) == [phrase], (
            f"removing {phrase!r} did not make exactly that phrase read as missing, so this "
            "pin would not notice its own rule being deleted"
        )


# ── the ios-app template's app layout ───────────────────────────────────────────────────────
#
# The layout is not decoration: §3's inception step and §4's attribution rule both assume it.
# An app that is submitted, attributed and possibly handed over has to be a repository of its
# own, and §0.6 used to open with `<project root>/apps/<slug>/` — a child of a shared
# container, which is not a repository root and is exactly the one-shared-agent-for-several-
# apps shape the placement forbids. These pin the layout the section must state, and refuse the
# container by name.

_IOS_TEMPLATE = PROMPTS_DIR / "ios_app_prompt.md"
_IOS_LAYOUT_HEADING = "#### 0.6 Workspace hygiene"
_IOS_LAYOUT_ENDS_AT = "#### 0.7 Build inside the workspace, foreground"

IOS_LAYOUT_PHRASES = (
    "its own repository",
    "One app, one repository",
    "Only this app's directory is yours",
)


def _ios_layout_section(text: str) -> str:
    return _bounded_section(text, _IOS_LAYOUT_HEADING, _IOS_LAYOUT_ENDS_AT)


def test_the_ios_app_template_places_each_app_in_a_repository_of_its_own():
    """§0.6 must place an app where it can be the root of its own repository."""
    body = _ios_layout_section(_IOS_TEMPLATE.read_text(encoding="utf-8"))
    missing = _missing_phrases(body, IOS_LAYOUT_PHRASES)
    assert not missing, (
        "the ios-app template's workspace section no longer states the app's layout: "
        f"{missing}. Without it the template places every app inside one shared container, and "
        "an app that is not a repository of its own has no history to attribute (§4) or to "
        "archive, while a second app joining the container mixes the two."
    )
    assert "apps/<slug>" not in body, (
        "the section names an `apps/` container again: a container's child is not a repository "
        "root, so the app is not its own repository"
    )


def test_the_ios_layout_pin_answers_both_ways():
    """The control for both halves: the phrase pin, and the container refusal.

    Without it, a section emptied of the rule and a reader pointed at the wrong region would
    read the same as a section that still carries it.
    """
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")
    for phrase in IOS_LAYOUT_PHRASES:
        stripped = text.replace(phrase, "")
        assert stripped != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
        assert _missing_phrases(_ios_layout_section(stripped), IOS_LAYOUT_PHRASES) == [phrase], (
            f"removing {phrase!r} did not make exactly that phrase read as missing, so this pin "
            "would not notice its own rule being deleted"
        )
    container = "<project root>/apps/<slug>/"
    seeded = text.replace("`<project root>/<repo>/`", f"`{container}`", 1)
    assert seeded != text, "the layout line this test names is not a line the template carries"
    assert container in _ios_layout_section(seeded), (
        "the container refusal did not see a container written into the section it reads, so it "
        "would pass on any section at all"
    )


# ── the ios-app template's repository identity ──────────────────────────────────────────────
#
# §0.6 owns the app's repository, so it owns what that repository *is*. "its own repository …
# named after it — `<project root>/<repo>/`" constrains the directory's position and says nothing
# about visibility or the name's form, so a public repository and a codename both satisfy it, and
# §3 cites this section for *creating* the repository. A section cited as the authority for a
# step has to carry the step; these pin the two properties it was not carrying.

IOS_REPOSITORY_IDENTITY_PHRASES = (
    "The repository is private",
    "lower-case and hyphen-separated",
    "the account `extra_prompt` names",
)


def test_the_ios_app_template_fixes_what_the_app_repository_is():
    """§0.6 must say the repository is private, and what its name has to be."""
    body = _ios_layout_section(_IOS_TEMPLATE.read_text(encoding="utf-8"))
    missing = _missing_phrases(body, IOS_REPOSITORY_IDENTITY_PHRASES)
    assert not missing, (
        "the ios-app template's workspace section no longer fixes the app's repository: "
        f"{missing}. 'its own repository, named after it' admits a public repository and any "
        "spelling of the name, so a round can publish an app that has not passed review, and a "
        "later round holding only the name cannot tell two apps' repositories apart."
    )
    assert "`--private`" in body, (
        "the section says the repository is private but names no mechanism for it, so a round "
        "reading only this section has to guess how privacy is obtained"
    )


def test_the_ios_repository_identity_pin_answers_both_ways():
    """The control: each phrase is really in §0.6, and the opposite claim is refused.

    Without it, a section emptied of the rule and a reader pointed at the wrong region would
    read the same as a section that still carries it.
    """
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")
    for phrase in IOS_REPOSITORY_IDENTITY_PHRASES:
        stripped = text.replace(phrase, "")
        assert stripped != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
        assert _missing_phrases(_ios_layout_section(stripped), IOS_REPOSITORY_IDENTITY_PHRASES) == [
            phrase
        ], (
            f"removing {phrase!r} did not make exactly that phrase read as missing, so this pin "
            "would not notice its own rule being deleted"
        )
    public = text.replace("The repository is private", "The repository is public", 1)
    assert public != text, "the privacy rule this test names is not a rule the template carries"
    assert _missing_phrases(_ios_layout_section(public), IOS_REPOSITORY_IDENTITY_PHRASES) == [
        "The repository is private"
    ], (
        "flipping 'private' to 'public' did not make the privacy rule read as missing, so the pin "
        "asserts a word rather than the requirement"
    )


# ── the method the template owed its readers ────────────────────────────────────────────────
#
# An installation's `extra_prompt` carried eleven rules as general method. Read against the
# template they divide three ways: two the template already states (the audience-first chain in
# Mission & Values, and `One topic, one channel` in Blog Publishing), and nine it did not. The
# two are *not* restated here — a rule written twice is two answers that will disagree, which is
# the rule this block pins in the first place.
#
# Every pin names the section that owns the subject, and the section is checked rather than
# assumed. A presence pin owns presence: a phrase moved into an appendix leaves every `in text`
# assertion green while the rule has left the place a reader looks for it — so the reading below
# locates each phrase and compares the heading above it. The control moves one phrase to the end
# of the file and requires the positional reading to notice, which is the arm a presence-only
# guard cannot have.

#: (phrase the rule is stated as, heading that owns its subject).
PROMOTE_METHOD_RULES = (
    (
        "Discovery is active, and it is a reading rather than an assumption",
        "#### 0.3 Confirm promotion channel availability",
    ),
    (
        "Stretching the form to take it",
        "#### The form comes from the channel, not from the subject",
    ),
    (
        "a small, exact pull request outranks a comment",
        "#### Standing is earned by participating",
    ),
    (
        "Read the target's own rules before the first action there",
        "#### Standing is earned by participating",
    ),
    (
        "A rule that refuses the path is the answer, not a detour",
        "#### Standing is earned by participating",
    ),
    (
        "The order is persona → research → experiment → write",
        "### 2.y Blog Publishing (deep content output)",
    ),
    (
        "one that did nothing this round says \"not run\" and why",
        "#### 4.1 The round snapshot (what the next round reads)",
    ),
    (
        "A channel's entry is one entry per channel, with a fixed set of parts",
        "#### 4.2 Durable facts (memory entries, not the summary)",
    ),
    (
        "Did any channel's readers grow, and if not, why?",
        "### 5. Reflection (answered in the closing summary, mandatory every round)",
    ),
    (
        "a command's output from this round",
        "### 6. Effect Measurement & Method Review (PDCA Check & Act)",
    ),
    (
        "corrected visibly, never replaced in silence",
        "### 6. Effect Measurement & Method Review (PDCA Check & Act)",
    ),
    (
        "A method under review is a hypothesis, not a fixture",
        "### 6. Effect Measurement & Method Review (PDCA Check & Act)",
    ),
)

#: Rules the template already carried, each exactly once. A later edit that adds one of these as
#: a second statement is the duplicate this block exists to refuse, so their count is pinned too.
PROMOTE_RULES_ALREADY_STATED = (
    "audience and reputation first",
    "One topic, one channel",
)


def _heading_above(text: str, phrase: str) -> str | None:
    """The nearest heading before `phrase`, or `None` when it does not appear at all.

    A reading of *position*, which `phrase in text` cannot give: the same sentence in two places
    is now two facts to keep in step, and one of them will be the one a reader does not open.
    """
    heading = None
    for line in text.splitlines():
        if line.startswith(("## ", "### ", "#### ")):
            heading = line.strip()
        if phrase in line:
            return heading
    return None


def _heading_matches(found: str | None, expected: str) -> bool:
    """Compare a heading by its first clause, so a parenthetical may change and the pin holds."""
    if found is None:
        return False
    return found.split(" (")[0].strip() == expected.split(" (")[0].strip()


def test_the_promote_prompt_carries_the_method_it_was_missing() -> None:
    """Each rule is stated once, in the section that owns its subject.

    What this measures and what it does not: it pins that the rules are **stated where a reader
    looks for them**. Whether a round obeyed them is that round's own closing summary, which no
    text assertion can answer.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")

    assert "#### What NOT to do" in text, (
        "the channels section lost the block these rules were written against, so a positional "
        "reading below would compare against nothing"
    )

    for phrase, expected in PROMOTE_METHOD_RULES:
        found = _heading_above(text, phrase)
        assert _heading_matches(found, expected), (
            f"the promote template no longer states {phrase!r} under {expected!r} "
            f"(found: {found!r}). A rule stated nowhere, or stated in a section that does not "
            "own its subject, is one a round reads past."
        )
        assert text.count(phrase) == 1, (
            f"{phrase!r} appears {text.count(phrase)} times — a rule written twice is two "
            "answers that will disagree, and the reader has no way to pick one"
        )

    for phrase in PROMOTE_RULES_ALREADY_STATED:
        assert text.count(phrase) == 1, (
            f"{phrase!r} appears {text.count(phrase)} times. The template already stated this "
            "rule before the method was added; a second copy is the duplicate the same work "
            "refuses, and it is the copy that will drift."
        )


def test_the_promote_method_pin_reads_position_and_absence() -> None:
    """The controls: a deleted rule and a moved rule must each redden, and they are not the
    same arm — deletion is what a rewrite does, relocation is what a busy edit does."""
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    phrase, expected = PROMOTE_METHOD_RULES[0]

    deleted = text.replace(phrase, "")
    assert deleted != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
    assert _heading_above(deleted, phrase) is None, (
        "a deleted rule still reads as present, so the pin would not notice its own rule going"
    )

    moved = text.replace(phrase, "").rstrip() + f"\n\n{phrase}\n"
    found = _heading_above(moved, phrase)
    assert found is not None, "the relocation arm lost the phrase it moved, not the position"
    assert not _heading_matches(found, expected), (
        f"moving {phrase!r} to the end of the file left it reading as {expected!r} — the pin is "
        "reading presence, not position"
    )


# ── the gate the red lines left out, and the count the heading claims ───────────────────────
#
# An installation's `extra_prompt` for this task carried the gate its rounds are run by: a
# promotion action is proposed to the host rather than decided by the round, the readings that
# settle it are stated per installation, and a reading that falls short is recorded as not through
# the gate. Measured against the template before this change: `approv` returned **0** occurrences
# in 474 lines, under a heading reading "Promotion Red Lines (7 rules — never violate; violating
# any fails this cycle)". A list that announces itself as the complete set and omits the one gate
# the host wrote down is the gap, and the template now states it as item 8.
#
# What these guards assert, and what they deliberately do not — the second half is the part a
# reader of item 8 needs, and it is written down rather than left to be inferred from silence.
#
# They assert **structure**. The heading's announced count agrees with the numbered items below
# it, in both directions; the template carries none of the thresholds an installation states for
# the gate; and the list survives a render through the real builder with those two readings still
# true. That last one is not decoration: a `{% if %}` selects one branch, so a section can render
# empty while the file still holds every line of it — "the file has eight items" and "the prompt a
# round receives has eight items" are two readings, and only the second is what a round acts on.
#
# **They do not assert that item 8 states the gate, and that is a measurement rather than a
# preference.** Five readings were tried, each repairing the failure the one before it named, and
# each was wrong in both directions on sentences written outside its own fixtures. An enumerated
# spelling list refused **8 of 12** rewordings that kept the rule (`requires approval from the
# host`, `needs the host to approve it`). Its replacement read two signals in one item — a host and
# an approval word — and refused `asks the host first` and `signs it off` while accepting `needs no
# approval from the host`; the refusals were **inflection** and the acceptances were **semantics**,
# so a repair aimed at one side moved nothing on the other. The last reading answered both: the
# approval verb by **stem**, a **negator window** that disqualifies an item, and the **host
# required as the approval's owner** — and it scored 14 of 14 in each direction on its own corpus.
#
# Then it was measured against sixteen statements written from the rule's meaning, never used while
# building it: it read **2 of 10** gate statements as the gate, and the widest repair built
# afterwards read **3 of 10**, against 14 of 14 each on the fixtures they were built from. The class
# is not the wording. `the host decides whether a promotion action happens` and `the round proposes;
# the host decides` state the gate in words no word list would hold, so a lexical presence test
# cannot decide whether a sentence *requires* the host's approval, and widening the list buys one
# sentence at a time. A corpus drawn from a reading's own vocabulary cannot refute it, which is how
# the 14-of-14 readings above stayed green over a rule no test could see.
#
# So the gate's presence is a **review obligation**: a reviewer reads item 8 and judges it, and the
# pull request that added the item says so in its body. That is weaker than a test, and it is what
# is true; the alternative on record is an assertion that agrees with itself.
#
# **The limit that follows, stated rather than left to be found.** The count catches a deleted item
# only while the heading still claims the old number. Deleting item 8 *and* correcting the heading
# to seven leaves every guard in this block green: the count agrees with the list, no threshold was
# added, and the render still carries every item the file holds. Nothing here can tell that edit
# from a legitimate removal of a rule the section no longer needs — the same reason the presence
# reading is gone rather than repaired.

#: The red-lines heading. The count is not written here — it is read out of the heading and
#: compared with the list, so this constant names a section and never a number.
RED_LINES_HEADING = "### 1. Promotion Red Lines"

#: Spelled-out counts a heading may use instead of a digit, so the reading accepts both forms the
#: file's own history uses.
_RED_LINE_COUNT_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

#: A numbered red-line item, as the list writes one.
_RED_LINE_ITEM = re.compile(r"^\d+\. \*\*")


def _red_lines_region(text: str) -> str:
    """The red-lines section — heading through the list — excluding the next `### ` section."""
    start = text.find(RED_LINES_HEADING)
    if start == -1:
        return ""
    rest = text[start:]
    end = rest.find("\n### ", len(RED_LINES_HEADING))
    return rest if end == -1 else rest[:end]


def _red_line_items(text: str) -> list[str]:
    """Every numbered item of the red-lines list, one line each."""
    return [line for line in _red_lines_region(text).splitlines() if _RED_LINE_ITEM.match(line)]


def _require_red_lines(text: str) -> str:
    """The red-lines region, or a failure that names what is missing instead of comparing empty.

    Every count reading in this block is scoped to `§1`. Without this, a renamed heading makes
    `_red_lines_region` answer `""`, and a guard that compares against `""` passes while measuring
    nothing at all.
    """
    region = _red_lines_region(text)
    assert region, (
        f"the promotion template carries no {RED_LINES_HEADING!r}. That section is where a round "
        "reads what it may never do, and every reading below compares against it — so a heading "
        "this file cannot find is a failure to measure, never a rule that is absent."
    )
    assert _red_line_items(text), (
        f"{RED_LINES_HEADING!r} is there and holds no numbered item. The list is that section's "
        "content, so an empty one leaves the count with nothing to read."
    )
    return region


def _announced_count(region: str) -> int:
    """The number the red-lines heading says it heads."""
    heading = region.splitlines()[0]
    claim = re.search(r"\((\d+|[A-Za-z]+) rules?\b", heading)
    assert claim, (
        "the heading no longer states how many rules it heads, so a reader cannot tell whether "
        f"the list below is complete. It reads: {heading!r}"
    )
    token = claim.group(1).lower()
    claimed = int(token) if token.isdigit() else _RED_LINE_COUNT_WORDS.get(token)
    assert claimed is not None, (
        f"the heading's count {token!r} is not one this guard can read, so it cannot measure the "
        "claim — a number the instrument cannot parse is not a number nobody has to meet"
    )
    return claimed


def _red_line_count(text: str) -> tuple[int, int]:
    """(the count the heading announces, the count the list holds), read off one text.

    One reading applied to two populations — the file and the rendered prompt — so that the two
    answers are comparable rather than each being its own instrument.
    """
    region = _require_red_lines(text)
    return _announced_count(region), len(_red_line_items(text))


#: Thresholds an installation states for the gate. A copy written into the template becomes a
#: second owner of a value it cannot keep current, and the two copies drift.
_INSTALLATION_THRESHOLDS = ("\u2265200", "3\u00d7", "three readings")


def test_the_promotion_template_owns_no_threshold_of_an_installation() -> None:
    """The gate's numbers belong to the installation that runs the task, not to the list.

    What this measures and what it does not: it pins that the three thresholds this file's history
    carried are absent. It cannot tell a fourth spelling of a threshold from ordinary prose, and it
    does not try — item 8 states the rule (which readings settle the gate is the installation's),
    and a reviewer reads the item.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    _require_red_lines(text)
    for banned in _INSTALLATION_THRESHOLDS:
        assert banned not in text, (
            f"the template carries {banned!r}, an installation's threshold written into a rule "
            "meant to own none. Which readings settle the gate belongs to the installation that "
            "runs this task; a copy here is a second owner that cannot be kept current."
        )


def test_the_red_lines_heading_counts_the_items_below_it() -> None:
    """The parenthetical is a claim about the list; the list is what decides it.

    Both directions are one assertion, and they are two different defects: a list longer than its
    heading hides a rule behind a number saying it is not there, and a heading larger than its list
    announces rules that do not exist.

    What this measures and what it does not: it pins that the announced count and the numbered
    items agree. It says nothing about whether any of the rules was obeyed, and nothing about which
    rules they are — a corrected heading buys this reading and is exactly what it cannot see past.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    claimed, actual = _red_line_count(text)
    assert claimed == actual, (
        f"the heading claims {claimed} rules and the list holds {actual}. The count is the "
        "section's own statement that a reader has seen all of them."
    )


def test_the_red_lines_reach_the_round_with_their_count(tmp_path, monkeypatch) -> None:
    """The prompt a round reads is the rendered one, and a render can drop a whole section.

    A `{% if %}` selects one branch, so a list can render empty while the file still holds every
    line of it: the round is handed a red-lines section with nothing under it, and no test that
    reads the file alone can tell. So the same two readings are taken on the rendered prompt, and
    the item count the file holds must be the item count the round receives.
    """
    rendered = _make_handler(
        tmp_path, monkeypatch, "promote_prompt.md", {"agent": "demoproj"}
    )._build_evolution_prompt()

    leftover = LEFTOVER_TAG.search(rendered)
    assert leftover is None, (
        f"an unrendered {leftover.group()!r} is left in the promotion prompt (Jinja saw it as "
        "text, so the round would too)"
    )

    claimed, actual = _red_line_count(rendered)
    assert claimed == actual, (
        f"the rendered heading claims {claimed} rules and the rendered list holds {actual}"
    )

    raw_items = _red_line_items(_PROMOTE_TEMPLATE.read_text(encoding="utf-8"))
    assert actual == len(raw_items), (
        f"the render dropped red-line items: the file holds {len(raw_items)} and the prompt hands "
        f"the round {actual}. A section that renders short is a rule the round never reads."
    )


# ── the product method the ios-app template owed its readers ────────────────────────────────
#
# An installation's `extra_prompt` for this task carried the product discipline its rounds were
# actually run by: two gates before a direction is chosen, the closed loop marked segment by
# segment, a static mockup the host confirms before any code, gates written before the features
# they gate, and a version that reaches TestFlight and a store page. Measured against the
# template before this change: `TestFlight`, `static`, `fail-closed`, `fail-open`, `store page`,
# `onboarding` and `calibrat` each returned **0** occurrences, while the six phases, the
# rejection gate, the credentials rules and cross-round state were already there. A general
# method an installation has to file as its own configuration is a gap in the template: every
# other installation's rounds run without it.
#
# Each pin names the section that owns the subject, and the section is checked rather than
# assumed — a phrase moved into an appendix leaves a presence assertion green while the rule has
# left the place a reader looks for it. The control below moves one phrase to the end of the file
# and requires the positional reading to notice, which a presence-only pin cannot do.

#: (phrase the rule is stated as, heading that owns its subject).
IOS_METHOD_RULES = (
    (
        "Evidence that people pay for this",
        "#### 1.1 Two gates, and a candidate that fails either is replaced",
    ),
    (
        "A structural difference, stated in one sentence",
        "#### 1.1 Two gates, and a candidate that fails either is replaced",
    ),
    (
        "Prefer a product that gives a conclusion to one that reports activity",
        "#### 1.1 Two gates, and a candidate that fails either is replaced",
    ),
    (
        "mark each one **have** or **missing**",
        "#### 3.1 The loop, segment by segment",
    ),
    (
        "A loop with a missing segment",
        "#### 3.1 The loop, segment by segment",
    ),
    (
        "A static mockup of the screens comes before implementation",
        "#### 3.2 The design is agreed before the code",
    ),
    (
        "The default path is the product",
        "#### 3.2 The design is agreed before the code",
    ),
    (
        "Write the gate that fails first",
        "#### 4.1 Gates before features, and each gate is seen red",
    ),
    (
        "A gate that fails open is not a gate",
        "#### 4.1 Gates before features, and each gate is seen red",
    ),
    (
        "Every version goes to TestFlight",
        "#### 5.1 Every version ships to the host's hands",
    ),
    (
        "Open the build and look at it before reporting it",
        "#### 5.1 Every version ships to the host's hands",
    ),
    (
        "one screenshot and one sentence",
        "#### 5.2 The store page is where a small app is found",
    ),
    (
        "At this stage installs are the only hard number",
        "#### 5.2 The store page is where a small app is found",
    ),
    # The submission mechanics joined this table for the same reason as the thirteen above: a
    # round can only submit through the platform's own sequence, and every installation met the
    # same two locks. What the template said was "prepare the submission" and "submit"; what it
    # did not say is that a submitted version freezes its search metadata, that a new version
    # record copies some fields and not others, or that the submission itself is a sequence of
    # calls with a withdraw-only predecessor. A platform rule holds identically everywhere, so
    # its absence is the template's rather than an installation's.
    (
        "The search metadata is frozen once a version is submitted",
        "#### 5.3 The platform locks a submission, so the order is the rule",
    ),
    (
        "Those localizations are created along with the record and can only be `PATCH`ed afterwards",
        "#### 5.3 The platform locks a submission, so the order is the rule",
    ),
    (
        "Submission itself runs through `reviewSubmissions`",
        "#### 5.3 The platform locks a submission, so the order is the rule",
    ),
    # The four below are the same kind of gap one subject later. An installation filed them as
    # its own configuration: what the content of an app costs, that coverage and occurrences are
    # two numbers rather than one, that a changed measurement basis voids the numbers taken on
    # the old one, and that a decision is asked as a single question. None of them is about this
    # installation's account or its apps — every installation whose product carries content meets
    # all four — so the template is where they belong.
    (
        "Measure what the content costs before committing to it",
        "#### 4.2 The content a user gets is measured before it is promised",
    ),
    (
        '"How many there are" and "how often each appears" are two different numbers',
        "#### 4.2 The content a user gets is measured before it is promised",
    ),
    (
        "When the basis of a measurement changes, the old numbers are void and are recomputed",
        "#### 4.2 The content a user gets is measured before it is promised",
    ),
    (
        "A decision asked of the host is one question at a time",
        "### 8. Recording",
    ),
)


def test_the_ios_template_carries_the_product_method_it_was_missing() -> None:
    """Each rule is stated once, in the section that owns its subject.

    What this measures and what it does not: it pins that the rules are **stated where a reader
    looks for them**. Whether a round obeyed them is that round's own closing summary, which no
    text assertion can answer.
    """
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")

    assert "### 1. Phase 1 — Research and niche selection" in text, (
        "the phases this block pins have been renumbered or renamed, so a positional reading "
        "below would compare against nothing"
    )

    for phrase, expected in IOS_METHOD_RULES:
        found = _heading_above(text, phrase)
        assert _heading_matches(found, expected), (
            f"the ios-app template no longer states {phrase!r} under {expected!r} "
            f"(found: {found!r}). A rule stated nowhere, or stated in a section that does not "
            "own its subject, is one a round reads past."
        )
        assert text.count(phrase) == 1, (
            f"{phrase!r} appears {text.count(phrase)} times — a rule written twice is two "
            "answers that will disagree, and the reader has no way to pick one"
        )


def test_the_ios_method_pin_reads_position_and_absence() -> None:
    """The controls: a deleted rule and a moved rule must each redden, and they are not the same
    arm — deletion is what a rewrite does, relocation is what a busy edit does."""
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")
    phrase, expected = IOS_METHOD_RULES[0]

    deleted = text.replace(phrase, "")
    assert deleted != text, f"{phrase!r} is pinned but absent, so this arm measured nothing"
    assert _heading_above(deleted, phrase) is None, (
        "a deleted rule still reads as present, so the pin would not notice its own rule going"
    )

    moved = text.replace(phrase, "").rstrip() + f"\n\n{phrase}\n"
    found = _heading_above(moved, phrase)
    assert found is not None, "the relocation arm lost the phrase it moved, not the position"
    assert not _heading_matches(found, expected), (
        f"moving {phrase!r} to the end of the file left it reading as {expected!r} — the pin is "
        "reading presence, not position"
    )


# ── the reflection heading's count is a claim, so it is measured ──────────────────────────
#
# `promote_prompt.md` opens its reflection section with a sentence that both mandates the
# closing summary and states how many questions it owes. The section then lists them as a
# numbered list, so the count has **two** homes: the sentence and the list. Nothing made
# them move together — the number was bumped from 8 to 9 by hand in the change that added
# the ninth question — and the sentence is the only instruction a round reads before it
# starts answering. A round that trusts a stale count answers one question too few.
#
# So the count is derived here from the list it describes, in the section that owns it, and
# the sentence is checked against that derivation. Scoping is the load-bearing part: this
# template carries 39 numbered items across its sections, and a count taken across the file
# would be answering a question nobody asked.

_REFLECTION_HEADING = "### 5. Reflection"
_REFLECTION_NEXT = "### 6."
_REFLECTION_CLAIM = re.compile(r"answering these (\d+) questions")


def _reflection_section(text: str) -> str:
    """The reflection section's own text, from its heading up to the next one."""
    start = text.index(_REFLECTION_HEADING)
    return text[start : text.index(_REFLECTION_NEXT, start)]


_NUMBERED_ENTRY = re.compile(r"^\d+\.\s+(.*)$")


def _reflection_questions(section: str) -> list[str]:
    """The numbered questions this section lists, one entry per question.

    An entry is read by its marker and its emphasis is stripped afterwards, so a question counts
    because it sits at a number, not because its author bolded it. The earlier reader required
    `**` after the marker, which made a plainly written tenth question invisible: the list grew,
    the count stayed at nine, and the sentence agreed with the count — the pin read green straight
    through the drift it exists to catch.
    """
    listed: list[str] = []
    for line in section.split("\n"):
        found = _NUMBERED_ENTRY.match(line)
        if found:
            listed.append(re.sub(r"\*\*|__", "", found.group(1)).strip())
    return listed


def _reflection_claim(section: str) -> int | None:
    """The count the section's own sentence claims, or `None` when it states none."""
    found = _REFLECTION_CLAIM.search(section)
    return int(found.group(1)) if found else None


def test_the_reflection_heading_counts_the_questions_that_follow_it() -> None:
    """The sentence and the list it introduces are one fact, so they are read as one.

    What this measures and what it does not: it pins that the two statements of the count
    agree. Whether a round answers all of them is that round's own closing summary, which
    no text assertion can reach.
    """
    section = _reflection_section(_PROMOTE_TEMPLATE.read_text(encoding="utf-8"))

    listed = _reflection_questions(section)
    assert listed, (
        "the reflection section states no numbered questions, so a count taken from it "
        "would be comparing against nothing"
    )
    claimed = _reflection_claim(section)
    assert claimed is not None, (
        "the reflection section no longer says how many questions it owes; the sentence is "
        "the only instruction a round reads before it starts answering, and a section that "
        "does not state a count cannot be read as owing one"
    )
    assert claimed == len(listed), (
        f"the reflection heading claims {claimed} questions and the section lists "
        f"{len(listed)} — the count and the list have drifted apart, so a round trusting "
        "the heading answers the wrong number of them"
    )


def test_the_reflection_count_pin_reads_its_own_section_and_both_directions() -> None:
    """Three arms the rule above cannot have on its own, all applied to synthetic text.

    A guard that only reads the live template cannot show that it *discriminates*: it passes
    today whether or not it could ever fail. These arms supply the failure, and the scope
    arm supplies the opposite error — a count that quietly widens to the whole file would
    still pass the first arm, because today's file has no numbered item that would join it.
    """
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    section = _reflection_section(text)
    listed = len(_reflection_questions(section))
    claimed = _reflection_claim(section)
    assert claimed is not None

    # Arm 1 — a question added without the sentence moving: the mismatch must be visible.
    tenth = f"{listed + 1}. **Would a tenth question catch this?** — the point of the arm.\n"
    grown = section.rstrip() + "\n" + tenth
    assert len(_reflection_questions(grown)) == listed + 1
    assert _reflection_claim(grown) != len(_reflection_questions(grown)), (
        "adding a question left the count reading as correct, so this guard would not "
        "notice the drift it exists to catch"
    )

    # Arm 2 — the sentence corrected to match: the same pair now agrees, so arm 1 was
    # reading the list rather than failing for some unrelated reason.
    corrected = _REFLECTION_CLAIM.sub(
        f"answering these {listed + 1} questions", grown
    )
    assert _reflection_claim(corrected) == len(_reflection_questions(corrected))

    # Arm 3 — scope: a numbered item past this section must not enter the count. The
    # template's other sections carry 39 of them, so a reading that did not stop at the next
    # heading would answer a different question than the one the sentence asks. The second
    # assertion is what keeps this arm honest: an arm whose edit landed nowhere measures
    # nothing, and `_reflection_questions` takes a section it is handed, so passing it the
    # whole file would test this test rather than the guard.
    after = text.rstrip() + "\n\n10. **A question in another section.** — outside it.\n"
    numbered = r"^\d+\.\s"
    assert len(re.findall(numbered, after, re.M)) == len(re.findall(numbered, text, re.M)) + 1, (
        "arm 3 added nothing, so it measured nothing"
    )
    assert len(_reflection_questions(_reflection_section(after))) == listed, (
        "a numbered item added past the reflection section entered its count"
    )

    # Arm 4 — the drift written in plain text, which is the shape the earlier reader could not
    # see. It required `**` after the marker, so a tenth question typed without bold was not in
    # the list the count came from: the count stayed at nine, the sentence still said nine, and
    # the two agreed while the section owed ten. This arm passes under that reader, which is
    # exactly why it belongs here.
    plain = section.rstrip() + f"\n{listed + 1}. Would a tenth question catch this? — unbolded.\n"
    assert len(_reflection_questions(plain)) == listed + 1, (
        "a question added in plain text produced no new entry — the reader is matching the "
        "emphasis instead of the marker, so the list can grow while its count reads correct"
    )
    assert _reflection_claim(plain) != len(_reflection_questions(plain)), (
        "a plainly written question left the claim reading as correct"
    )

    # Arm 5 — emphasis is formatting, not length: a partly bolded entry is still one entry, and
    # the corrected sentence agrees with it, so arm 4 failed for the count and nothing else.
    half_bold = _REFLECTION_CLAIM.sub(
        f"answering these {listed + 1} questions",
        section.rstrip() + f"\n{listed + 1}. A **partly bold** question.\n",
    )
    assert _reflection_claim(half_bold) == len(_reflection_questions(half_bold))


# ── the `blocked` field states one availability rule, in the field that owns it ───────────
#
# The round snapshot's `blocked` field used to carry two clauses about one string: "empty = no
# blocker", and "every channel gets one". An account that holds a channel owes that channel a
# line every round, so the field could be empty only for an account holding none — a round
# obeying the first clause wrote nothing, a round obeying the second never wrote an empty field,
# and no reading of the line satisfied both. The rule then had a second home as well: the §4.4
# zone list restated how the field reads, a dozen lines under the template's own rule that a
# fact lives in exactly one place, because a fact written twice eventually disagrees with itself.
#
# The two halves are pinned separately, each against the place that owns it, so that neither can
# regress behind the other's assertion: the field states the rule and the one state that leaves
# it empty, and the zone list names the owner without restating how the field reads.

_BLOCKED_FIELD = re.compile(r"^- blocked: <(.*)>$", re.M)
_CHANNEL_STATUS_ZONE = re.compile(r"^- \*\*C\. Channel status\*\*.*$", re.M)


def _blocked_field(text: str) -> str:
    """The `blocked` field's own spec, or a failure to measure rather than an empty string."""
    found = _BLOCKED_FIELD.search(text)
    assert found, (
        "the round snapshot carries no `blocked` field spec, so a reading of what it owes "
        "would be comparing against nothing"
    )
    return found.group(1)


def _channel_status_zone(text: str) -> str:
    """The §4.4 bullet that names which field owns channel status."""
    found = _CHANNEL_STATUS_ZONE.search(text)
    assert found, (
        "the §4.4 zone list has no channel-status bullet, so nothing says which field owns "
        "that fact"
    )
    return found.group(0)


def test_the_blocked_field_states_one_rule_a_round_can_obey() -> None:
    """A line per channel, and the one state that leaves the field empty."""
    field = _blocked_field(_PROMOTE_TEMPLATE.read_text(encoding="utf-8"))

    assert "every channel the account holds gets a line" in field, (
        "the field no longer owes a line per channel, which is the rule the zone list points "
        "at and the reason a silent channel is told apart from one nobody noticed"
    )
    assert '"not run"' in field, (
        "the field no longer says what a channel that did nothing this round writes, so a "
        "round has to invent the wording and the next round cannot read it"
    )
    assert "empty only when the account holds no channel at all" in field, (
        "the field states no satisfiable condition for being empty; an account holding one "
        "channel owes it a line, so a clause that empties the field for any other reason can "
        "never be obeyed alongside the per-channel rule"
    )
    assert "empty = no blocker" not in field, (
        "the unsatisfiable clause is back: it empties the field on a round that holds a "
        "channel, which the same sentence forbids — two instructions, one string"
    )


def test_the_not_run_rule_has_one_home_and_the_zone_list_points_at_it() -> None:
    """`"not run"` is defined once, and the zone list says who owns it rather than restating it."""
    text = _PROMOTE_TEMPLATE.read_text(encoding="utf-8")
    occurrences = text.count('"not run"')
    assert occurrences == 1, (
        f'`"not run"` is defined {occurrences} times; the template states its own rule that a '
        "fact lives in exactly one place, and a fact stated twice is how a reader ends up "
        "holding two answers with no way to choose between them"
    )

    zone = _channel_status_zone(text)
    assert "`blocked` is the single field that records current channel availability" in zone, (
        "the zone list no longer says which field owns channel availability, so the ownership "
        "it exists to record is gone even though the field still exists"
    )
    assert '"not run"' not in zone, (
        "the zone list restates how the field reads; it must point at the field that defines "
        'the wording instead, or the two copies drift apart'
    )
    assert "§4.1" in zone, (
        "the zone list names the owner but not where its lines are defined, so a reader who "
        "follows it still has to search"
    )


def test_the_claim_provenance_rule_lives_in_the_section_that_writes_into_a_project() -> None:
    """A claim written into a project's documents says who decided it (issue #2687).

    Three facts are asserted together because each can go missing on its own: the rule is
    *present*, it sits in the section that owns writing into the project rather than appended
    at the end of the file, and it states the test a claim passes — a message that can be
    pointed at, with its instant and its text. A rule that says "distinguish the host's
    rulings from your proposals" without naming that test leaves the reader exactly where it
    found them, because a proposal in the agent's own context reads like a ruling.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")
    section = _bounded_section(text, "##### 3.1.5 ", "##### 3.1.6 ")

    assert "says who decided it" in section, (
        "§3.1.5 no longer carries the provenance rule, so a task writes its own proposal into "
        "the project's decisions file as the maintainer's and the next reader acts on it"
    )
    assert "its instant and its text" in section, (
        "the rule no longer names the test a claim passes — a message that can be pointed at, "
        "named by instant and text; without it the distinction is advice rather than a check"
    )
    assert "pull request body" in section, (
        "the rule no longer names where it binds; memory is not the boundary, the project's "
        "documents are, and a reader given no surface reads it as being about memory only"
    )

    # One home: the phrase that opens the rule must appear once in the whole template, or the
    # file states the rule twice and a reader holds two answers with no way to choose.
    assert text.count("says who decided it") == 1, (
        f"the provenance rule is stated {text.count('says who decided it')} times in "
        "open_source_prompt.md; this template's own rule is that a fact lives in exactly one place"
    )


def test_the_shared_layer_rule_lives_in_the_section_that_implements_a_change() -> None:
    """An edit keeps to the convention the project's existing code carries (issue #2821).

    Four facts, each able to go missing on its own: the rule is present; it sits in §3.1.5 —
    the section that owns what an edit must satisfy — rather than appended at the file's end;
    and it states the two things a reader can act on, which files are other people's
    foundation and how to tell a quirk from a defect. A rule reading only "follow the existing
    pattern" leaves the reader where it found them, because the sibling that answers the
    question is a file the reader did not open.
    """
    text = (PROMPTS_DIR / "open_source_prompt.md").read_text(encoding="utf-8")
    section = _bounded_section(text, "##### 3.1.5 ", "##### 3.1.6 ")
    lead = "The shared layer belongs to every other feature in the project"

    assert lead in section, (
        "§3.1.5 no longer carries the shared-layer rule, so a contributor makes a local fix "
        "inside a file every other feature serves through, and the change is rejected as an "
        "intrusion into a common layer rather than reviewed as a fix"
    )
    assert "copy its registration or wiring exactly" in section, (
        "the rule no longer says how to enter — by the path a sibling of the same kind already "
        'takes; without it "keep to the existing mechanism" is advice rather than a method'
    )
    assert "is the convention, so the outcome is a note in the delivery" in section, (
        "the rule no longer gives the test that separates a quirk from a defect — the same "
        "shape on an existing sibling — so a behaviour the project settled is 'fixed' and the "
        "convention is lost with it"
    )
    assert "git diff --stat" in section, (
        "the rule no longer names the self-check before the commit, which is the only one of "
        "the four a reader can perform without having read the whole project"
    )

    # One home: §3.1.3 owns the *written* conventions, so this rule must not become a second
    # statement of it — the phrase that opens it appears once in the whole template.
    assert text.count(lead) == 1, (
        f"the shared-layer rule is stated {text.count(lead)} times in open_source_prompt.md; "
        "this template's own rule is that a fact lives in exactly one place"
    )


# ── the ios-app template's platform-feasibility rules ───────────────────────────────────────
#
# A feasibility conclusion decides a direction and a design, so it is the claim this template
# can least afford to leave to memory. Measured on master `6f233a51`: the template answered
# zero for `official doc`, `documentation`, `developer.apple`, `deployment target`,
# `minimum os`, `CI` and `downgrade`, while the installation's own block for this task carried
# every one of them as general method — the single concept of fifteen the two did not share.
# These pins hold the section that now carries them, and the control below keeps the pin from
# being satisfied by a section that has been emptied.

_IOS_FEASIBILITY_HEADING = "#### 3.4 What the platform can do is looked up, not assumed"
_IOS_FEASIBILITY_ENDS_AT = "### 4. Phase 4"

IOS_FEASIBILITY_PHRASES = (
    "Ask the platform's own documentation",
    "not the user's device's",
    'is not "it cannot be done"',
    "raises the minimum OS version is a product decision",
    "A degraded implementation is not the feature",
    "repeat it back",
)


def _ios_feasibility_section(text: str) -> str:
    return _bounded_section(text, _IOS_FEASIBILITY_HEADING, _IOS_FEASIBILITY_ENDS_AT)


def test_the_ios_app_template_answers_a_capability_question_from_the_platform() -> None:
    """§3.4 must send a capability question to the platform, to CI and to the host.

    Not decoration: without this section the task decides what is buildable from what it
    remembers, and the two ways that goes wrong are both silent. A remembered limit refuses a
    direction on a fact that may no longer hold, and the refusal is indistinguishable in the
    record from one that was measured; a limit of this development machine is read as a limit
    of the user's device, which narrows the product to the local toolchain and to nothing real.
    """
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")
    section = _ios_feasibility_section(text)
    missing = _missing_phrases(section, IOS_FEASIBILITY_PHRASES)
    assert not missing, (
        f"ios_app_prompt.md §3.4 no longer answers a capability question: {missing}. Without "
        "these the section states a subject and gives the reader nothing to do with it."
    )

    # One home: a rule stated twice leaves a reader holding two answers with no way to choose.
    assert text.count("Ask the platform's own documentation") == 1, (
        "the platform-lookup rule is stated "
        f"{text.count(chr(65) + 'sk the platform' + chr(39) + 's own documentation')} times in "
        "ios_app_prompt.md; this template's own rule is that a fact lives in exactly one place"
    )


def test_the_ios_feasibility_pin_answers_both_ways() -> None:
    """The control: a section that has lost a rule reads as missing, not as passing.

    Without it, a section emptied of its content and a reader pointed at the wrong region read
    the same as a section that still carries the rule — which is the defect the bounded-section
    helper exists to prevent, one level up.
    """
    section = _ios_feasibility_section(_IOS_TEMPLATE.read_text(encoding="utf-8"))
    for phrase in IOS_FEASIBILITY_PHRASES:
        stripped = section.replace(phrase, "")
        assert phrase in _missing_phrases(stripped, IOS_FEASIBILITY_PHRASES), (
            f"deleting {phrase!r} from §3.4 still reads as present, so the pin above would "
            "stay green on a section that had lost the rule"
        )


# ── the supplement block states which side wins, in every template that renders it ────────
#
# Every task prompt renders an installation's `extra_prompt` under one heading. Two things can
# be said there, and for a long time only one of them was: what to do when the block is
# *silent* (two templates said it), and which side wins when the block *contradicts* the prompt
# (none did). A round that reads both and finds them disagreeing picks one, and which one it
# picks is then an accident of reading order — that is the failure this pin exists to prevent.
#
# The pin is deliberately **not** a blessed sentence. What it measures is that every carrier
# states the *same* statement, that it appears once, and that it sits inside the block: a
# rewording applied to every carrier stays green, while a rewording (or a deletion) in one
# carrier reddens and names that file, which is exactly the drift worth catching. The statement
# is read as the block's last paragraph, so a carrier that also explains how to read a *silent*
# block keeps that paragraph beside this one instead of losing it.

_EXTRA_PROMPT_HEADING = "Task-specific Instructions (extra_prompt from tasks.yml)"
_EXTRA_PROMPT_INTERPOLATION = "{{ task.extra_prompt }}"

#: The one template deliberately outside the pin, with the reason it is: editing it is a separate
#: class of work (a prompt-specific change), and it already settles this subject for its own
#: readers in §1.7 — the supplement's contradictions are adjudicated there from the source.
_EXTRA_PROMPT_EXEMPT = {"evolution_prompt.md"}


def _extra_prompt_block(text: str) -> str:
    """The prose between the block's heading and the interpolation; "" when either is absent."""
    if _EXTRA_PROMPT_HEADING not in text or _EXTRA_PROMPT_INTERPOLATION not in text:
        return ""
    start = text.index(_EXTRA_PROMPT_HEADING) + len(_EXTRA_PROMPT_HEADING)
    end = text.index(_EXTRA_PROMPT_INTERPOLATION)
    return text[start:end] if end > start else ""


def _extra_prompt_statement(text: str) -> str:
    """The block's last paragraph — the precedence statement, when one is there."""
    headed = text.split("\n", 1)[-1] if text.startswith("\n") else text
    paragraphs = [p.strip() for p in headed.split("\n\n") if p.strip()]
    return paragraphs[-1] if paragraphs else ""


def _extra_prompt_carriers() -> dict[str, str]:
    """Template name -> its text, for every template that renders a supplement."""
    found: dict[str, str] = {}
    for path in sorted(PROMPTS_DIR.glob("*_prompt.md")):
        text = path.read_text(encoding="utf-8")
        if _EXTRA_PROMPT_INTERPOLATION in text:
            found[path.name] = text
    return found


def test_every_template_that_renders_a_supplement_says_which_side_wins() -> None:
    """One statement, the same in every carrier, once each, inside the block."""
    carriers = _extra_prompt_carriers()
    assert len(carriers) > 5, (
        f"only {len(carriers)} template(s) render a supplement, so this walk is not reading the "
        "family it claims to measure"
    )
    assert set(carriers) - _EXTRA_PROMPT_EXEMPT, "every carrier is exempt, so nothing is measured"

    statements: dict[str, str] = {}
    for name, text in carriers.items():
        if name in _EXTRA_PROMPT_EXEMPT:
            continue
        statement = _extra_prompt_statement(_extra_prompt_block(text))
        assert statement, (
            f"{name} renders a supplement but states nothing about which side wins when the "
            "block contradicts the prompt, so a round reading both has to pick one"
        )
        assert text.count(statement) == 1, (
            f"{name} states its supplement rule {text.count(statement)} times; this template's "
            "own rule is that a fact lives in exactly one place"
        )
        statements[name] = statement

    distinct = set(statements.values())
    assert len(distinct) == 1, (
        "the carriers state different rules, so the same round reads a different answer "
        "depending on which template it was given: "
        + "; ".join(f"{n} differs" for n, s in statements.items() if s != max(distinct, key=list(statements.values()).count))
    )


def test_the_supplement_precedence_pin_answers_both_ways() -> None:
    """The failure and the false failure, both supplied on synthetic text.

    Deletion must read as a carrier that lost the rule rather than as agreement, and a rewording
    carried into every copy must stay green — otherwise the pin would be requiring a sentence
    rather than the rule.
    """
    text = (PROMPTS_DIR / "promote_prompt.md").read_text(encoding="utf-8")
    statement = _extra_prompt_statement(_extra_prompt_block(text))
    assert statement, "the live template carries no statement for these arms to remove"

    # Arm 1 — the statement deleted: the block now has no paragraph, which is a carrier that
    # lost the rule, not one that agrees with the others.
    deleted = text.replace(statement, "")
    assert _extra_prompt_statement(_extra_prompt_block(deleted)) == "", (
        "deleting the statement still reads as a statement, so this walk would stay green on a "
        "template that had lost the rule"
    )

    # Arm 2 — a rewording carried into every copy: still one rule, and still one value across
    # carriers, so the pin must not be reading a sentence.
    reworded = text.replace(statement, "A different wording of the same rule.")
    new_statement = _extra_prompt_statement(_extra_prompt_block(reworded))
    assert new_statement == "A different wording of the same rule.", "the arm did not land in the block"
    assert new_statement != statement, "the arm changed nothing, so it measured nothing"
    assert reworded.count(new_statement) == 1

    # Arm 3 — the statement moved out of the block: it must no longer be read as the block's own
    # rule, or a template could keep the words beside the block and still leave it unsettled.
    displaced = text.replace(statement, "").rstrip() + "\n\n" + statement + "\n"
    assert _extra_prompt_statement(_extra_prompt_block(displaced)) == "", (
        "a statement pasted outside the block is still read as the block's rule"
    )


def test_a_render_context_written_by_a_test_is_read_from_the_builder():
    """A hand-written render context is a second reader of the same template.

    ``emrg.server.scheduler.evolution_context`` is the one definition of what a task
    prompt is rendered with. Under ``jinja2.Undefined`` an omitted name renders as the
    empty string, so a test that writes its own mapping can neither redden when the
    builder gains a name nor when it retires one — the two definitions are free to
    disagree for ever while the suite reports both as covered.

    That drift was measured, not assumed (issue #2752): of the twenty-three render
    contexts written into ``tests/test_scheduler.py``, nineteen still passed
    ``git_path`` / ``gh_path`` — retired from the builder on 2026-09-29 and read by no
    built-in template — while only four passed ``current_time_human``, which every
    cycle supplies.

    Two legs, and neither is satisfied by the other:

    1. the shape — every ``.render(...)`` in that file is fed by ``_test_context``,
       read from the AST so a call split across lines is still one call;
    2. the definition — ``_test_context``'s key set is *equal* to the builder's, so
       the helper adds no key of its own and omits none of the builder's.

    Named limit: the subject is ``tests/test_scheduler.py``, the file that renders the
    task prompts with a context of its own. Tests that render the daemon's ``.j2``
    system prompt build it through a different entry point and are not this reading's
    subject.
    """
    from emrg.server.scheduler import evolution_context
    from tests.test_scheduler import _test_context

    # Leg 2 — the definition itself.
    supplied = set(
        _test_context()
    )
    real = set(
        evolution_context(
            instance_id="test",
            host_name="host",
            repo_url="https://github.com/argszero/emrg.git",
            local_source="/tmp/evo",
            owner="argszero",
            repo="emrg",
            source_dir="/tmp/evo",
            session_id="s1",
            task={},
            agent={},
        )
    )
    assert supplied == real, (
        "the test helper's context is not the builder's: it invents "
        f"{sorted(supplied - real)} and omits {sorted(real - supplied)}"
    )

    # Leg 1 — the shape, read from the AST.
    subject = Path(__file__).resolve().parent / "test_scheduler.py"
    tree = ast.parse(subject.read_text(encoding="utf-8"))
    checked = 0
    faults = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "render"):
            continue
        checked += 1
        # `f(**x)` is not a Starred in the AST — CPython stores the spread as a
        # `keyword` whose `arg` is None, so a predicate reading `node.args` alone
        # finds no argument at all and reports every `render(**_test_context(...))`
        # as hand-written. Measured on this file before this branch landed: that
        # first draft reported all 28 sites as faults while every one of them was
        # correct, which is a check that cannot pass and therefore reads nothing.
        spread = [kw for kw in node.keywords if kw.arg is None]
        fed_by_helper = (
            not node.args
            and len(node.keywords) == 1
            and len(spread) == 1
            and isinstance(spread[0].value, ast.Call)
            and isinstance(spread[0].value.func, ast.Name)
            and spread[0].value.func.id == "_test_context"
        )
        if not fed_by_helper:
            faults.append(f"{subject.name}:{node.lineno}")

    assert checked, "no render call was read, so this scan measured nothing"
    assert not faults, (
        "these render calls hand the template a context the test itself wrote: "
        + ", ".join(faults)
        + " — render through `_test_context`, whose keys are the real builder's"
    )


#: The one day a price cut has, and what §5.2 must say about spending it.
IOS_PRICING_HEADING = "#### 5.2 The store page is where a small app is found"
IOS_PRICING_ENDS_AT = "#### 5.3 The platform locks a submission, so the order is the rule"

IOS_PRICING_PHRASES = (
    "A price change is a distribution event, not a setting",
    "planned as a launch",
    "spends its one day",
    "not from a chart",
)


def _ios_pricing_section(text: str) -> str:
    return _bounded_section(text, IOS_PRICING_HEADING, IOS_PRICING_ENDS_AT)


def test_the_ios_app_template_plans_a_price_cut_as_a_distribution_event() -> None:
    """§5.2 must say that a price change is an event with one day to spend.

    Not decoration: the section already judged a pricing experiment by the installs it
    produces, and that sentence alone reads as permission to ship a price and wait. What the
    install data says is the opposite — installs move on the day the price moves, and a run of
    builds at an unchanged price moves nothing — so a task told only the first half makes the
    app free from the start and spends the event on a store nobody is looking at. The
    paragraph is what turns the permission into a plan, and the one after it says which number
    the plan is judged by, because a reading reconstructed from a graph under-reports the
    interval it claims to describe and a day the report omits is a zero.
    """
    text = _IOS_TEMPLATE.read_text(encoding="utf-8")
    section = _ios_pricing_section(text)
    missing = _missing_phrases(section, IOS_PRICING_PHRASES)
    assert not missing, (
        f"ios_app_prompt.md §5.2 no longer plans a price cut as an event: {missing}. Without "
        "these the section permits a pricing experiment and says nothing about when to run it, "
        "so the app is made free as its initial state and no event is ever spent."
    )

    # One home: a rule stated twice leaves a reader holding two answers with no way to choose.
    stated = text.count("A price change is a distribution event")
    assert stated == 1, (
        f"the price-as-an-event rule is stated {stated} times in ios_app_prompt.md; this "
        "template's own rule is that a fact lives in exactly one place"
    )


def test_the_ios_pricing_pin_answers_both_ways() -> None:
    """The control: a section that has lost the rule reads as missing, not as passing.

    Without it, a §5.2 emptied of the rule and a reader pointed at the wrong region read the
    same as a section that still carries it — which is the defect `_bounded_section` exists to
    prevent, one level up.
    """
    section = _ios_pricing_section(_IOS_TEMPLATE.read_text(encoding="utf-8"))
    for phrase in IOS_PRICING_PHRASES:
        stripped = section.replace(phrase, "")
        assert phrase in _missing_phrases(stripped, IOS_PRICING_PHRASES), (
            f"{phrase!r} is not pinned: a §5.2 stripped of it still reads as carrying the rule"
        )
