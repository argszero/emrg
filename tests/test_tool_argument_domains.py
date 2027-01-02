"""A count parameter has a domain, and a value outside it is refused (issue #1935).

The JSON Schema of every tool in `emrg/tools/` declares ``{"type": "integer"}`` and
stops there, so a parameter's lower bound existed only in the code consuming the
number — and each consumer read an out-of-domain value as a **different number**
rather than as a caller error. Measured 2026-10-08 (`cyc20261008-175325`):

* ``read`` with ``line_limit=-3``: a 10-line file came back as lines 1-7 (a slice
  from the *end*) and the continuation hint named ``start_line=-2``;
* ``read`` with ``line_limit=0``: falsy, so an ``or`` chain read it as *absent* and
  returned the default 1000 lines;
* ``read`` with ``start_line_byte_offset=-5``: clamped to 0, which returns the line
  whole — byte-identical to asking for no offset at all;
* ``grep`` with ``context_before=-2``: the block printed its ``file:3:`` header and
  no line at all, and the same value collapsed the stop budget so the summary blamed
  ``max_results=200``, a cause that was not the cause;
* ``bash``/``pwsh`` with ``timeout=0``: ``echo HELLO`` came back as
  ``(no output) / [timed out after 0ms] / [killed by signal: 9]`` — the command was
  killed with the value the caller sent, and the reading called it a timeout;
* ``edit`` with ``replace_all="false"``: the string is truthy, so **both**
  occurrences of a two-occurrence ``old_string`` were replaced and the call answered
  ``Made 2 replacements`` — a write in a place the caller had excluded.

This file pins the rule at its one implementation (`count_argument`,
`boolean_argument`) and at each carrier the tools expose, plus the schema sentence
that tells a caller the domain *before* it errs. The per-tool behaviour is pinned
beside each tool (`tests/test_read_tool.py`, `tests/test_grep_tool.py`,
`tests/test_edit_tool.py`); this is the shared rule.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import sys
from pathlib import Path

import pytest

from emrg.server import scheduler
from emrg.tools import (
    bash_tool_v2,
    edit_tool,
    glob_tool,
    grep_tool,
    group_tool,
    life_tools,
    mail_tool,
    pwsh_tool_v2,
    read_tool,
    scheduled_tool,
    session_model_tool,
    subagent_tool,
    submit_rant_tool,
    write_tool,
)
from emrg.tools.base import boolean_argument, count_argument

#: (label, kwargs, expected value) for the helper's three answers.
ACCEPTED = [
    ("absent, with a default", dict(minimum=1, default=7), 7),
    ("absent, no default", dict(minimum=0, default=None), None),
    ("zero where the domain admits it", dict(minimum=0, default=5), 0),
    ("an integer", dict(minimum=1, default=5), 3),
    ("a numeric string", dict(minimum=1, default=5), "3"),
    ("a padded numeric string", dict(minimum=1, default=5), " 3 "),
    ("an integral float", dict(minimum=1, default=5), 3.0),
    ("the minimum itself", dict(minimum=2, default=5), 2),
]

REFUSED = [
    ("below the minimum", dict(minimum=1, default=5), 0),
    ("negative", dict(minimum=0, default=5), -3),
    ("fractional", dict(minimum=1, default=5), 2.5),
    ("not a number", dict(minimum=1, default=5), "abc"),
    ("a boolean", dict(minimum=1, default=5), True),
    ("NaN", dict(minimum=1, default=5), float("nan")),
    ("infinity", dict(minimum=1, default=5), float("inf")),
    ("a list", dict(minimum=1, default=5), [1]),
]


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("label,kwargs,value", ACCEPTED, ids=[c[0] for c in ACCEPTED])
def test_count_argument_reads_the_values_its_domain_admits(label, kwargs, value):
    got, refusal = count_argument({"n": value}, "n", **kwargs)
    assert refusal is None, f"{label}: refused a value its domain admits: {refusal!r}"
    assert got == kwargs["default"] if value is None else got == int(value)


@pytest.mark.parametrize("label,kwargs,value", REFUSED, ids=[c[0] for c in REFUSED])
def test_count_argument_refuses_a_value_outside_the_domain(label, kwargs, value):
    got, refusal = count_argument({"n": value}, "n", **kwargs)
    assert got is None, f"{label}: a value outside the domain was answered with {got!r}"
    assert refusal, f"{label}: refused silently"
    assert "n" in refusal and repr(value) in refusal, (
        f"the refusal must name the parameter and the value it saw: {refusal!r}"
    )


def test_count_argument_names_the_spelling_the_caller_used():
    """An alias in the refusal, so a caller can find the parameter it sent.

    `read` accepts `offset` for `start_line`; a refusal that named the other one
    would send a reader to a key that is not in their call.
    """
    _, refusal = count_argument({"offset": 0}, "start_line", "offset", minimum=1)
    assert refusal is not None
    assert "offset" in refusal and "start_line" not in refusal


def test_count_argument_reads_presence_not_truthiness():
    """`0` is a value, not an absence — the half that made `line_limit=0` a default.

    An `or` chain cannot tell "the caller sent 0" from "the caller sent nothing",
    and that is exactly how the default window was returned for `line_limit=0`.
    """
    got, refusal = count_argument({"n": 0, "m": 4}, "n", "m", minimum=0)
    assert (got, refusal) == (0, None), "0 fell through to the alias"


def test_the_shell_tools_read_one_field_the_same_way():
    """`bash` and `pwsh` carry the same coercion; a divergence is the defect.

    They are separate modules with separate copies (the file's own convention), so
    the agreement is asserted rather than assumed.
    """
    for value in (None, 5, 0.5, "2", 0, -5, "abc", True, float("nan"), float("inf")):
        bash_answer = bash_tool_v2._as_timeout(value)
        pwsh_answer = pwsh_tool_v2._as_timeout(value)
        assert (bash_answer[1] is None) == (pwsh_answer[1] is None), (
            f"timeout={value!r}: bash {bash_answer!r} vs pwsh {pwsh_answer!r}"
        )
        assert bash_answer[0] == pwsh_answer[0]


def test_the_shell_default_is_the_one_the_watchdog_bounds_by():
    """One datum, two readers, and they must agree on what 'absent' means.

    `scheduler._tool_silence_seconds` bounds a silent call by
    `_TOOL_SILENCE_DEFAULT_SECONDS`, whose comment says it is `_as_timeout`'s own
    default "so the watchdog and the tool agree". This is that agreement, measured.
    """
    assert bash_tool_v2._as_timeout(None)[0] == scheduler._TOOL_SILENCE_DEFAULT_SECONDS
    assert pwsh_tool_v2._as_timeout(None)[0] == scheduler._TOOL_SILENCE_DEFAULT_SECONDS


@pytest.mark.parametrize("value", [0, -5, "abc", True, float("nan")])
def test_a_shell_call_with_an_out_of_domain_timeout_never_runs(tmp_path, value):
    """The measurement, driven end to end: no command runs, and no timeout is claimed.

    Before the fix `timeout=0` answered ``(no output) / [timed out after 0ms] /
    [killed by signal: 9]`` — a killed command reported as a timeout, which is what
    a reader would act on. Both tools are driven because the refusal must precede
    the spawn in each.
    """
    for tool, name in ((bash_tool_v2.BashToolV2(), "bash"), (pwsh_tool_v2.PwshToolV2(), "pwsh")):
        result = _run(tool.execute({
            "command": "echo HELLO", "workdir": str(tmp_path), "timeout": value,
            "intent": "print a word",
        }))
        assert result.error, f"{name} accepted timeout={value!r}"
        assert "timeout" in result.content and repr(value) in result.content
        assert "HELLO" not in result.content, f"{name} ran the command anyway"
        assert "timed out after" not in result.content, (
            f"{name} reported a timeout for a command it refused to run"
        )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash on the Windows runner is WSL's, not the shell this control runs under in "
    "CI: `bash.exe` there is the WSL launcher, which with no installed distribution "
    "prints 'Windows Subsystem for Linux has no installed distributions.' and never runs "
    "the command (measured 2026-10-08, run 37761817997 on PR #1936). The control asserts "
    "a command really ran, which no shell on that runner can establish",
)
def test_a_positive_shell_timeout_still_runs(tmp_path):
    """The control: an in-domain timeout still executes, so the refusal is not a wall.

    The refusal half above stays armed on Windows (both tools refuse before the spawn);
    only this half needs a shell that runs, and the Windows runner has none.
    """
    result = _run(bash_tool_v2.BashToolV2().execute({
        "command": "echo HELLO", "workdir": str(tmp_path), "timeout": 5,
        "intent": "print a word",
    }))
    assert not result.error
    assert "HELLO" in result.content


#: (tool, parameter, phrases any correct description carries) — the schema is the
#: only place a caller is told the domain *before* the call, so a description that
#: states no bound is the declaration half of the same defect.
#:
#: `read.start_line_byte_offset` was the last missing row, and its absence was **stated**
#: rather than silent: its description was being rewritten by the then-open PR #1929, so
#: editing the same lines here would have conflicted. #1929 merged (`2893bfad`) with a
#: description that named no bound, and the row was added on top of that rewrite — the
#: three carriers of `read` now declare their domains in the same table.
DOMAINS = [
    (read_tool.ReadTool(), "start_line", ("1 or more", "at least 1", ">= 1")),
    (read_tool.ReadTool(), "line_limit", ("at least 1", "1 or more", ">= 1")),
    (read_tool.ReadTool(), "start_line_byte_offset", ("0 or more", "at least 0", ">= 0")),
    (grep_tool.GrepTool(), "context_before", ("0 or more", "at least 0", ">= 0")),
    (grep_tool.GrepTool(), "context_after", ("0 or more", "at least 0", ">= 0")),
    (grep_tool.GrepTool(), "max_results", ("at least 1", "1 or more", ">= 1")),
    (edit_tool.EditTool(), "replace_all", ("true or false",)),
    (grep_tool.GrepTool(), "ignore_case", ("true or false",)),
    (bash_tool_v2.BashToolV2(), "timeout", ("positive",)),
    (pwsh_tool_v2.PwshToolV2(), "timeout", ("positive",)),
    (subagent_tool.SubagentTool(lambda **kwargs: None), "timeout_s", ("at least 1",)),
]


@pytest.mark.parametrize(
    "tool,parameter,phrases",
    DOMAINS,
    ids=[f"{t.definition().name}.{p}" for t, p, _ in DOMAINS],
)
def test_the_schema_states_the_domain(tool, parameter, phrases):
    description = tool.definition().parameters["properties"][parameter]["description"]
    lowered = description.lower()
    assert any(phrase in lowered for phrase in phrases), (
        f"{parameter}'s description states no domain: {description!r}"
    )
    assert "refus" in lowered, (
        f"{parameter}'s description does not say an out-of-domain value is refused: "
        f"{description!r}"
    )


# ── the boolean half: the carrier where getting it wrong writes ───────────────


def test_boolean_argument_reads_the_spellings_that_name_a_value():
    assert boolean_argument({"b": True}, "b") == (True, None)
    assert boolean_argument({"b": False}, "b") == (False, None)
    assert boolean_argument({}, "b", default=True) == (True, None)
    for spelling, expected in (("false", False), ("TRUE", True), (" true ", True)):
        assert boolean_argument({"b": spelling}, "b") == (expected, None), spelling


@pytest.mark.parametrize("value", [0, 1, "yes", "", "0", 2.0, []])
def test_boolean_argument_refuses_everything_else(value):
    got, refusal = boolean_argument({"b": value}, "b")
    assert got is None, f"{value!r} was coerced to {got!r}"
    assert refusal and "b" in refusal and repr(value) in refusal


def test_edit_does_not_read_replace_all_by_truthiness(tmp_path):
    """`replace_all="false"` used to replace **both** occurrences — a write the caller excluded.

    Measured before the fix: the string is truthy, so `content.replace(old, new)`
    ran without the count and the call answered ``Made 2 replacements``.
    """
    f = tmp_path / "two.txt"
    f.write_text("dup\ndup\n")
    result = _run(edit_tool.EditTool().execute({
        "file_path": str(f), "old_string": "dup", "new_string": "X",
        "replace_all": "false", "intent": "replace one",
    }))
    assert result.error, "a two-occurrence edit without replace_all must be refused"
    assert f.read_text() == "dup\ndup\n", "the file was written anyway"
    assert "2 replacements" not in result.content


@pytest.mark.parametrize("value", [0, 1, "yes", ""])
def test_edit_refuses_a_replace_all_that_is_not_a_boolean(tmp_path, value):
    f = tmp_path / "two.txt"
    f.write_text("dup\ndup\n")
    result = _run(edit_tool.EditTool().execute({
        "file_path": str(f), "old_string": "dup", "new_string": "X",
        "replace_all": value, "intent": "replace all",
    }))
    assert result.error
    assert "replace_all" in result.content and repr(value) in result.content
    assert f.read_text() == "dup\ndup\n", "a refused call still wrote"


def test_edit_still_replaces_all_when_asked(tmp_path):
    """The control: the flag still does its job, in both spellings of "true"."""
    for value in (True, "true"):
        f = tmp_path / f"two_{value}.txt"
        f.write_text("dup\ndup\n")
        result = _run(edit_tool.EditTool().execute({
            "file_path": str(f), "old_string": "dup", "new_string": "X",
            "replace_all": value, "intent": "replace all",
        }))
        assert not result.error, result.content
        assert f.read_text() == "X\nX\n"


# ── the description that states this domain, held against the reader ──────────
#
# The `DOMAINS` table above reads every one of these descriptions — but it asks one
# narrow question, "does the description *state* a domain?", and a description can state
# a domain correctly and contradict its reader in the next clause. `edit.replace_all`'s
# did: `ce1f053c` wrote the description and `boolean_argument` in the same commit, the
# text promised the strings 'true'/'false' were **refused** while the reader honours them,
# and the row requiring the phrase "true or false" passed the whole time. The behaviour is
# pinned by three tests; the *claim about the reader* was pinned by none.


def _replace_all_description() -> str:
    """The `replace_all` parameter's description, read out of the schema.

    From the schema rather than from a literal in this file: the description is the
    string the model receives, so a `ToolDefinition` that stops emitting it has to red
    this reading rather than leave it comparing two copies of the same sentence.
    """
    param = edit_tool.EditTool().definition().parameters["properties"]["replace_all"]
    return param["description"]


def test_the_replace_all_description_states_the_domain_the_reader_enforces():
    """The description and the reader must say the same thing, in both directions.

    The false half is the sharp one: a caller told that `"false"` is *refused* cannot
    tell from the text that it is the spelling that works, and the flag it would then
    reach for (`1`, `0`, `"no"`) is the one that really is refused.
    """
    desc = _replace_all_description()

    # The reader's two answers, taken at its one implementation rather than restated:
    # if `boolean_argument`'s domain moves, these move with it and the assertions below
    # are re-judged against the new one.
    assert boolean_argument({"replace_all": "false"}, "replace_all") == (False, None)
    assert boolean_argument({"replace_all": "true"}, "replace_all") == (True, None)
    refused, refusal = boolean_argument({"replace_all": "no"}, "replace_all")
    assert refused is None and refusal, "the refusal half moved; re-read this test"

    # The claim the reader contradicts must be gone...
    assert "included) is refused" not in desc, (
        "the description says the two string spellings are refused, and the reader "
        f"honours them (measured: 'false' -> False): {desc}"
    )
    # ...the spellings it does honour must be named, or a caller cannot know the string
    # form is legal...
    assert "'true'/'false'" in desc, f"the honoured spellings are not named: {desc}"
    # ...what the reader *does* with them must be stated in that same breath, which is
    # the load-bearing half: the phrase assertion above only catches the defect coming
    # back in its canonical wording, while this one fails for any description that names
    # the spellings and leaves their status unsaid...
    assert "read as the value they name" in desc, (
        "the description names the spellings but not what the reader does with them, so "
        f"a caller still cannot tell the string form is legal: {desc}"
    )
    # ...and the refusal it does give must be stated, or the other half is unpinned.
    assert "refused" in desc, f"the description no longer states the refusal: {desc}"


def test_a_description_claim_nothing_reads_is_the_class_this_file_closes():
    """The negative control: the reader really does contradict the *old* sentence.

    Stated as a test so the fix above cannot be read as cosmetic. The old text and the
    reader disagree, and this is the disagreement, measured rather than asserted from the
    commit message -- it is what makes the description, not the reader, the wrong half.
    """
    old = (
        "A value that is not true or false (the strings 'true'/'false' included) is "
        "refused rather than read as its opposite."
    )
    value, _ = boolean_argument({"replace_all": "false"}, "replace_all")
    assert value is False, "the old sentence claims this call is refused; it is not"
    assert "included) is refused" in old, "the fixture must carry the claim it names"


# ── the table above names the carriers someone remembered ─────────────────────
#
# `DOMAINS` is a hand-written list: it holds the parameters a person added to it, so the
# rule it states holds exactly where someone thought to write a row. That is how
# `grep.ignore_case` stayed out of the family the file exists to close: it is declared
# `{"type": "boolean"}`, read by truthiness, and answered the **wider** search for
# `"false"`, `"no"` and `"maybe"` while every test here, every per-tool test and the
# description test above stayed green. Measured 2026-10-15 (`cyc20261015-144218`) on
# master `14bf8085`, on a file holding `NEEDLE` / `needle` / `NotNEEDLEatall`: `Found 1
# matches` for the absent, `False`, `0` and `""` spellings, `Found 3 matches` for `True`,
# `"true"`, `"false"`, `"False"` and `"maybe"`.
#
# So the subjects of this reading are **derived from the schemas** rather than listed:
# the tool set the daemon registers, asked which of its parameters it declares as a
# boolean. A rule that can be mechanised is mechanised, because a name list is a rule
# about the past.
#
# The rule the sweep enforces: a parameter declared `boolean` is read through
# `boolean_argument`, in the module that declares the tool. That is where every carrier
# reads it today, and the constraint is stated here rather than assumed — a boolean read
# by a helper elsewhere would fail this sweep, and the remedy is to read it beside the
# declaration or to widen this reading deliberately.

#: The tools the sweep is asked about, instantiated the way the `DOMAINS` table
#: instantiates them. A **list this file pins**, not a derivation: nothing here reads the
#: daemon's roster, so `test_the_sweeps_subject_is_the_registered_tool_set` asserts the
#: roster is a **subset** of it — without that, a newly registered tool would carry a
#: boolean straight into the sweep's blind spot and pass in silence. The subset rather than
#: equality is what lets the list carry both shell dialects while any one host registers
#: only the one it mounts, so the rule is read for both spellings wherever the suite runs.
#: Neither dialect has a boolean parameter today.
TOOL_SET = [
    read_tool.ReadTool(),
    write_tool.WriteTool(),
    edit_tool.EditTool(),
    glob_tool.GlobTool(),
    grep_tool.GrepTool(),
    submit_rant_tool.SubmitRantTool(),
    bash_tool_v2.BashToolV2(),
    pwsh_tool_v2.PwshToolV2(),
    # The runner is never called: this sweep reads `definition()` only, and the tool
    # is here so its declared parameters are asked about like every other tool's.
    subagent_tool.SubagentTool(lambda **kwargs: None),
    # The three mailbox tools and the model tool: the same no-op runner, for the same
    # reason — only `definition()` is read, and the roster has to be the daemon's.
    mail_tool.SendMessageTool(lambda **kwargs: None),
    mail_tool.TouchSessionTool(lambda **kwargs: None),
    mail_tool.RecallMessageTool(lambda **kwargs: None),
    session_model_tool.SessionModelTool(lambda **kwargs: None),
    # The three scheduled-message tools: the same no-op runner, for the same
    # reason — only `definition()` is read, and the roster has to be the daemon's.
    scheduled_tool.ScheduleMessageTool(lambda **kwargs: None),
    scheduled_tool.ListScheduledTool(lambda **kwargs: None),
    scheduled_tool.CancelScheduledTool(lambda **kwargs: None),
    # The two group tools: the same no-op runner, for the same reason — only
    # `definition()` is read, and the roster has to be the daemon's.
    group_tool.GroupTool(lambda **kwargs: None),
    group_tool.GroupItemTool(lambda **kwargs: None),
    life_tools.GetAgentLifeTool(),
    life_tools.SetAgentLifeTool(),
]


def test_the_sweeps_subject_is_the_registered_tool_set(tmp_path):
    """The sweep's *parameters* are derived from the schemas; its *roster* is a typed list.

    Deriving the parameters from `definition().parameters` closed one direction of the
    defect and left the other open. `TOOL_SET` was eight names a person wrote, its comment
    claimed it *was* "the tools the daemon registers (`emrg/server/daemon.py`)", and nothing
    measured that claim — measured on the head this pin joins, with a probe tool registered
    in `emrg/server/daemon.py`, every test in this file stayed green while the roster read
    ``['bash', 'edit', 'glob', 'grep', 'probe', 'read', 'submit_rant', 'write']``. A boolean
    arriving on a new tool is therefore invisible in silence: the same defect #2294 was
    filed for, one level up — the subjects were mechanised and the subject *list* stayed
    prose, which is the shape "a rule that can be mechanised is mechanised, because a name
    list is a rule about the past" exists to prevent.

    A **subset**, not equality, and that half is load-bearing: the daemon registers the shell
    dialect this platform mounts, while a rule read in CI must cover both spellings, so
    equality would make the sweep's reach depend on the host running it.

    The second half is the assertion's own control. A roster entry the list omits must red
    *this* check; without it, a green here would be indistinguishable from a matcher that
    cannot fail, which is exactly how the `DOMAINS` table it replaced reported a green while
    `grep.ignore_case` was read by truthiness.
    """
    from emrg.config import LlmConfig
    from emrg.server.daemon import EmrgServer
    from emrg.tools.base import ToolDefinition
    from emrg.tools.shell_dialects import SHELL_TOOL_NAMES

    # Built the way the daemon builds one, with the same one redirection
    # `tests/test_shell_tool_mount.py::_instantiate` makes so construction writes nothing
    # of the host's. No daemon is started and nothing is torn down — this is an object.
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._agents_log = tmp_path / "agents.yml"

    listed = {t.definition().name for t in TOOL_SET}
    registered = set(server.tools.names)
    assert registered <= listed, (
        "the daemon registers a tool this list does not name, so the sweep is never asked "
        "about any boolean it declares and reads one by truthiness in silence — add it to "
        f"TOOL_SET: {sorted(registered - listed)}"
    )
    assert listed - registered <= set(SHELL_TOOL_NAMES), (
        "the only name the list may carry beyond the roster is the shell dialect this host "
        "does not mount, which is there so both spellings are read wherever the suite runs: "
        f"got {sorted(listed - registered)}"
    )

    class _Probe:
        """A registry entry `TOOL_SET` does not name — the control, not a subject."""

        def definition(self) -> ToolDefinition:
            return ToolDefinition(
                name="probe", description="control", parameters={"type": "object"}
            )

    server.tools.register(_Probe())
    assert not set(server.tools.names) <= listed, (
        "a registered tool the list omits must red the subset check; it did not, so the "
        "green above is a matcher that cannot fail"
    )


def _boolean_parameters() -> list[tuple[object, str]]:
    """`(tool, parameter)` for every parameter the tool set declares as a boolean.

    Read out of `definition().parameters`, the schema the model receives — not out of
    the readers, which is the whole point: a new parameter arrives in the schema first.
    """
    declared: list[tuple[object, str]] = []
    for tool in TOOL_SET:
        properties = tool.definition().parameters.get("properties", {})
        for name, spec in properties.items():
            if isinstance(spec, dict) and spec.get("type") == "boolean":
                declared.append((tool, name))
    return declared


def _parameters_read_through_the_helper(source: str) -> set[str]:
    """Every parameter name `source` hands to `boolean_argument`, as a literal.

    The first positional argument is the arguments dict (a name, not a string), so the
    parameter names are the string constants in the call — which is also what makes an
    alias readable: `boolean_argument(arguments, "limit", "max_results")` names both.
    """
    read: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "boolean_argument"):
            continue
        for argument in node.args:
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                read.add(argument.value)
    return read


def test_the_sweep_reads_both_directions():
    """The detector's own control: it must name a read call and stay silent without one.

    A sweep whose matcher stopped matching would pass by reporting nothing, which is the
    failure this file's own subject has already produced once (`DOMAINS` reporting green
    while `grep.ignore_case` was read by truthiness). So the matcher is driven on all
    three shapes, including the one that must **not** count: a name that appears beside
    the call but is never handed to it.
    """
    assert _parameters_read_through_the_helper(
        "ignore_case, refusal = boolean_argument(arguments, 'ignore_case', default=False)"
    ) == {"ignore_case"}
    assert _parameters_read_through_the_helper(
        "v, r = boolean_argument(arguments, 'limit', 'line_limit')"
    ) == {"limit", "line_limit"}
    assert _parameters_read_through_the_helper(
        "ignore_case = arguments.get('ignore_case', False)"
    ) == set()
    assert _parameters_read_through_the_helper(
        "x = len('ignore_case')  # a string, not a call"
    ) == set()


def test_the_sweep_sees_the_carriers_this_file_already_pins():
    """The derivation's own baseline: it must find the two carriers the behaviour tests name.

    A sweep whose *derivation* stopped matching would report no subject and pass, which is
    the empty-subject defect this repository has already paid for twice (a guard that reads
    nothing is not a clean reading). The assertions are a **subset**, not an equality: a new
    boolean parameter must never turn this red — it is `edit.replace_all` and
    `grep.ignore_case`, the two this file pins behaviourally, that have to stay in view.
    """
    seen = {(tool.definition().name, parameter) for tool, parameter in _boolean_parameters()}
    assert {("edit", "replace_all"), ("grep", "ignore_case")} <= seen, seen


def test_every_declared_boolean_is_read_through_the_shared_reader():
    """The reading `DOMAINS` cannot give: its subjects come from the schemas.

    Fails on a parameter that is declared `boolean` anywhere in the tool set and read by
    truthiness, by a hand-rolled spelling list, or by anything else that coerces a value
    the domain does not admit — which is the defect `edit.replace_all="false"` paid for
    (issue #1935) and `grep.ignore_case="false"` then reproduced at the next carrier.
    """
    unread = []
    for tool, parameter in _boolean_parameters():
        module = importlib.import_module(type(tool).__module__)
        source = Path(module.__file__).read_text(encoding="utf-8")
        if parameter not in _parameters_read_through_the_helper(source):
            unread.append(f"{tool.definition().name}.{parameter} ({module.__name__})")
    assert unread == [], (
        "a parameter the schema declares `\"type\": \"boolean\"` must be read through "
        "`emrg.tools.base.boolean_argument`, in the module that declares the tool: it "
        "reads the two spellings that name a value and refuses every other one, where "
        "truthiness reads `\"false\"`, `\"no\"` and `\"maybe\"` as `True` and gives the "
        "caller the opposite of what they asked for. Route it through the reader (or "
        "widen this reading deliberately, in this file):\n  " + "\n  ".join(unread)
    )
