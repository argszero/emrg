"""Tests for session module: Session class and _validate_tool_messages."""

import ast
import json
import logging
import os
import re
import warnings
from datetime import datetime
from pathlib import Path

import pytest

from tests.bounded_read import DEADLINE_SECONDS, within
from emrg.memory import NotARegularFile
from emrg.session import (
    DELIVERED_MARKER,
    Session,
    _validate_tool_messages,
    generate_session_id,
    last_n_messages,
    records_to_messages,
    session_dir,
)


def test_session_dir_names_the_directory_a_session_actually_fills(tmp_path):
    """The class and the rule cannot disagree about where a session lives.

    The subject has to be non-empty for this to mean anything: two spellings of the
    same string compare equal however wrong the rule is, so the assertion is about a
    directory `Session` really made, on disk, and then about the rule naming that same
    directory.
    """
    sid = "s_260101_0000_abcd"
    session = Session.create_with_id(sid, tmp_path)

    assert session.dir_path.is_dir(), (
        "the subject is empty — nothing was created, so an equality check below "
        "would pass without saying anything"
    )
    assert session.dir_path == session_dir(tmp_path, sid)
    assert session.dir_path.resolve() == session_dir(tmp_path, sid).resolve()
    assert session.dir_path.parent == tmp_path / ".emrg" / "sessions"


def test_session_dir_keeps_the_workspace_it_was_given(tmp_path):
    """A relative workspace stays relative, so the caller's cwd still decides."""
    assert str(session_dir("agent", "s_260101_0000_abcd")) == str(
        Path("agent") / ".emrg" / "sessions" / "s_260101_0000_abcd"
    )


#: A path component that is not a literal: a workspace handle, an id, a formatted
#: value. It is what separates a leaf from the directory sessions live *in*.
_ANY: None = None

#: The constructors whose positional arguments are path components.
_PATH_CTORS = {"Path", "PurePath", "PosixPath", "WindowsPath"}


def _called_path_components(node: ast.Call) -> list[str | None] | None:
    """Components of `Path(a, b)`, `<x>.joinpath(a, b)` and `os.path.join(a, b)`."""
    func = node.func
    base: list[str | None] = []
    if isinstance(func, ast.Name) and func.id in _PATH_CTORS:
        pass
    elif isinstance(func, ast.Attribute):
        if func.attr in _PATH_CTORS:
            pass
        elif func.attr == "joinpath":
            receiver = _path_components(func.value)
            if receiver is None:
                return None
            base = receiver
        elif (
            func.attr == "join"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
        ):
            pass  # os.path.join
        else:
            return [_ANY]
    else:
        return [_ANY]
    parts = list(base)
    for arg in node.args:
        if isinstance(arg, ast.Starred):
            parts.append(_ANY)
            continue
        components = _path_components(arg)
        if components is None:
            return None
        parts.extend(components)
    return parts


def _path_components(node: ast.AST) -> list[str | None] | None:
    """The ordered path components `node` names, or `None` when it names no path.

    A component is either a literal segment or `_ANY`. The subject is the *sequence*,
    not the spelling: `a / b / c`, `Path(a, b, c)`, `a.joinpath(b, c)`,
    `os.path.join(a, b, c)` and an f-string with literal segments all name the same
    ordered list. A matcher that walks one joining operator therefore matches one
    family of authors and reports the rest as absent, which reads as a clean tree.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [part for part in node.value.split("/") if part]
    if isinstance(node, ast.JoinedStr):
        out: list[str | None] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                out.extend(part for part in value.value.split("/") if part)
            else:
                out.append(_ANY)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _path_components(node.left)
        right = _path_components(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.Call):
        return _called_path_components(node)
    # Any other expression still *occupies a position*: `cwd` is a workspace handle
    # this scan cannot resolve, and reading it as "no component" would shift every
    # segment after it and silence the whole match.
    return [_ANY]


def _spells_a_session_directory(tree: ast.AST) -> list[int]:
    """Line numbers of expressions that build `<cwd>/.emrg/sessions/<id>`.

    Read from the syntax tree rather than the text, because the subject is *who
    builds the path*, not how it is spelled: a scan for one spelling passes a
    second author who writes `sessions / sid`, and a scan of the text counts the
    producer's own docstring as a second producer. The match is on the component
    sequence `.emrg`, `sessions`, then anything, so it is indifferent to the
    operator, the constructor and the grouping that produced it. The component
    after `sessions` is what makes it a leaf — `cwd / ".emrg" / "sessions"`
    without one names the directory sessions live *in*, which several callers may
    legitimately ask for.

    A line is reported once: several nested expressions on one line are one site.
    """
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.BinOp, ast.Call, ast.JoinedStr)):
            continue
        parts = _path_components(node)
        if parts is None:
            continue
        for i in range(len(parts) - 2):
            if parts[i] == ".emrg" and parts[i + 1] == "sessions":
                found.add(node.lineno)
                break
    return sorted(found)


def _spells_a_layout_leaf(tree: ast.AST) -> list[int]:
    """Line numbers of expressions that build `<dir>/.emrg/{sessions,memory}`.

    The same walk as `_spells_a_session_directory`, with the second component widened to
    the whole layout: a module that spells `<some dir>/.emrg/sessions` or
    `<some dir>/.emrg/memory` is holding a copy of the Agent's derivation whether or not
    it goes on to name a leaf inside it.

    A formatted string is not a path builder and is deliberately not walked here: a
    prompt that *tells a reader* where memory lives spells the same two components, and
    flagging it would report a clean tree as dirty. The spelling that hides the
    components in a format string — `cwd / f".emrg/sessions/{sid}"` — is still caught,
    because the division that builds the path is the node that carries them. That
    exemption is measured, not assumed: see
    `test_a_prompt_that_names_the_layout_is_not_a_producer`.
    """
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.BinOp, ast.Call)):
            continue
        parts = _path_components(node)
        if parts is None:
            continue
        for i in range(len(parts) - 1):
            if parts[i] == ".emrg" and parts[i + 1] in ("sessions", "memory"):
                found.add(node.lineno)
                break
    return sorted(found)


def test_the_directory_a_session_lives_in_has_one_producer():
    """The rule is `Agent.sessions_dir`; no module may build the layout itself.

    Dozens of call sites need a session's directory, and each one that spelled it out
    was a copy that a change to the layout would have to find. They agreed, so nothing
    was broken — which is exactly what makes a copy invisible to a behavioural test:
    five of them survived a refactor that claimed to leave one producer, because every
    copy still produced the right answer.

    The producer is an object now, so this guard's subject moved with it and its
    assertion got wider rather than weaker: **no module may spell the layout at all** —
    neither the session leaf nor either half of the derivation — because the one place
    that does is `Agent`. That the Agent's own literals *are* the layout is pinned
    behaviourally in `tests/test_agent.py`, which is the half no source scan can see.
    """
    package_root = Path(__file__).resolve().parents[1] / "emrg"
    spellings: list[str] = []
    for path in sorted(package_root.rglob("*.py")):
        rel = path.relative_to(package_root).as_posix()
        # A module elsewhere in the package carries an invalid escape sequence in a
        # string; parsing it warns, and that warning is about a file this test does
        # not judge. Silenced here rather than fixed there, so the guard reads only
        # what it asserts.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(path.read_bytes())
        for lineno in _spells_a_layout_leaf(tree):
            spellings.append(f"{rel}:{lineno}")

    assert spellings == [], (
        "these build a `<dir>/.emrg/{sessions,memory}` path themselves instead of "
        f"asking the Agent: {spellings} — a second producer is a second rule"
    )


@pytest.mark.parametrize(
    "expression",
    [
        'cwd / ".emrg" / "sessions" / sid',
        'Path(cwd) / ".emrg" / "sessions" / sid / "images"',
        'Path(cwd, ".emrg", "sessions", sid)',
        'cwd.joinpath(".emrg", "sessions", sid)',
        'os.path.join(cwd, ".emrg", "sessions", sid)',
        'cwd / f".emrg/sessions/{sid}"',
        '(cwd / ".emrg") / ("sessions" / sid)',
    ],
)
def test_every_spelling_of_a_session_directory_is_one_copy(expression):
    """Each way of naming the four components is the same copy, and is found.

    The last two are the ones a matcher on the division operator alone cannot see,
    and neither is a different author's taste: an f-string hides `.emrg/sessions`
    inside a single segment, and parenthesising the right-hand pair of the very same
    `/` chain puts `"sessions" / sid` where a literal is expected. A guard that
    covers one joining syntax covers one family of authors and reports the rest as a
    clean tree.
    """
    assert _spells_a_session_directory(ast.parse(expression)) == [1]


@pytest.mark.parametrize(
    "expression",
    [
        'cwd / ".emrg" / "sessions"',
        'Path(cwd, ".emrg", "sessions")',
        'os.path.join(cwd, ".emrg", "sessions")',
        'cwd / ".emrg" / "history.jsonl"',
        'cwd / ".emrg" / "sessions.json"',
        'a_call_that_is_not_a_path(".emrg", "sessions", sid)',
        "sid",
    ],
)
def test_the_sessions_root_is_not_a_session_directory(expression):
    """The directory sessions live *in* is a different value, and stays uncontested.

    Several callers may legitimately ask for the root, so a matcher that flagged it
    would report a clean tree as dirty — the same failure as missing a copy, in the
    other direction, and the one that teaches a reader to ignore the guard.
    """
    assert _spells_a_session_directory(ast.parse(expression)) == []


@pytest.mark.parametrize(
    "expression",
    [
        'cwd / ".emrg" / "sessions"',
        'Path(cwd, ".emrg", "memory")',
        'os.path.join(cwd, ".emrg", "sessions")',
        'cwd / f".emrg/sessions/{sid}"',
        'session.cwd / ".emrg" / "memory" / "MEMORY.md"',
    ],
)
def test_every_builder_of_the_layout_is_found(expression):
    """Both halves of the derivation, in every joining syntax a caller uses."""
    assert _spells_a_layout_leaf(ast.parse(expression)) == [1]


@pytest.mark.parametrize(
    "expression",
    [
        # A prompt that tells a reader where memory lives is prose, not a producer.
        'f"Agent: `{cwd}/.emrg/memory/` (agent-scope, cross-session)"',
        # The host's install root is a different fact from a directory's layout.
        'Path.home() / ".emrg" / "global" / "install"',
        'cwd / ".emrg" / "global" / "config.toml"',
        'agent.memory_dir / "MEMORY.md"',
    ],
)
def test_a_prompt_that_names_the_layout_is_not_a_producer(expression):
    """The exemption above, measured: naming the layout is not building it."""
    assert _spells_a_layout_leaf(ast.parse(expression)) == []


def _javascript_without_comments(source: str) -> str:
    """`source` with every comment blanked to spaces, newlines and strings kept.

    Line numbers survive, so a failure names the line a reader will find. Two
    cheaper spellings are wrong here and both were considered: a regex that strips
    `//` to end of line also eats the `//` inside a URL or a string, and dropping
    comment lines outright shifts every number below them. A scan that silently
    removed a line of code would report a lower count as clean.
    """
    out: list[str] = []
    i, n = 0, len(source)
    while i < n:
        ch = source[i]
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            j = source.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif ch == "/" and i + 1 < n and source[i + 1] == "*":
            j = source.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("".join(c if c == "\n" else " " for c in source[i:j]))
            i = j
        elif ch in "\"'`":
            quote, j = ch, i + 1
            while j < n and source[j] != quote:
                j += 2 if source[j] == "\\" else 1
            out.append(source[i:j + 1])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def test_the_electron_client_builds_the_same_path_in_one_place():
    """The rule's other language: the GUI main process is its own single producer.

    `main.js` writes a pasted image into `<agent>/.emrg/sessions/<id>/images` so
    the daemon can find it, and it cannot call the Python producer — the two
    processes share a filesystem, not a runtime. So delegation is not available on
    this half; what is available is that the copy stays **one** copy, and that is
    what this pins. Measured when written: exactly one code site, in `main.js`.
    The path is also spelled in comments in `preload.js` and `main.js`, which is
    why the comments are blanked rather than counted.
    """
    gui = Path(__file__).resolve().parents[1] / "emrg" / "gui"
    sites: list[str] = []
    for path in sorted(gui.rglob("*.js")):
        if any(part in {"node_modules", "dist"} for part in path.relative_to(gui).parts):
            continue
        if path.name.endswith(".test.js"):
            continue
        code = _javascript_without_comments(
            path.read_text(encoding="utf-8", errors="replace")
        )
        for match in re.finditer(r"""["']\.emrg["']\s*,\s*["']sessions["']""", code):
            line = code[: match.start()].count("\n") + 1
            sites.append(f"{path.relative_to(gui).as_posix()}:{line}")

    assert len(sites) == 1, (
        "expected exactly one place in the Electron client to build "
        f"<agent>/.emrg/sessions/<id>, found {sites} — the Python package gets "
        "this from one producer; this half of the rule has to stay one copy, "
        "because nothing compares them at runtime"
    )


class TestValidateToolMessages:
    """Tests for the _validate_tool_messages safety-net function."""

    def test_empty(self):
        """Empty list returns empty list."""
        assert _validate_tool_messages([]) == []

    def test_plain_messages_pass_through(self):
        """Plain user/assistant messages pass through unchanged."""
        msgs = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        assert _validate_tool_messages(msgs) == msgs

    def test_summary_messages_pass_through(self):
        """Summary-type messages pass through unchanged."""
        msgs = [
            {"role": "user", "content": "[Previous conversation summary]\n..."},
        ]
        assert _validate_tool_messages(msgs) == msgs

    def test_assistant_with_tool_calls_and_matching_tools(self):
        """Assistant with tool_calls + matching tool messages: both preserved."""
        msgs = [
            {"role": "user", "content": "read foo.txt"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "file contents"},
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 3
        assert "tool_calls" in result[1]
        assert result[1]["tool_calls"][0]["id"] == "call_1"
        assert result[2]["role"] == "tool"

    def test_assistant_tool_calls_no_matching_tools(self):
        """Assistant with tool_calls but no matching tool messages: stripped."""
        msgs = [
            {"role": "user", "content": "read foo.txt"},
            {
                "role": "assistant",
                "content": "Let me check that.",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 2
        assert "tool_calls" not in result[1]
        assert result[1]["content"] == "Let me check that."

    def test_assistant_tool_calls_no_matching_tools_null_content(self):
        """Assistant with tool_calls, no match, null content → content becomes ''."""
        msgs = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 1
        assert "tool_calls" not in result[0]
        assert result[0]["content"] == ""

    def test_orphaned_tool_messages_removed(self):
        """Tool messages without preceding assistant tool_calls are stripped."""
        msgs = [
            {"role": "user", "content": "hello"},
            {"role": "tool", "tool_call_id": "orphan_1", "content": "orphan result"},
            {"role": "assistant", "content": "done"},
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 2
        assert result[0]["role"] == "user"
        assert result[1]["role"] == "assistant"

    def test_partial_match_valid_kept_invalid_stripped(self):
        """Multiple tool_calls, only some have matching tool messages."""
        msgs = [
            {"role": "user", "content": "do things"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                    {"id": "call_2", "type": "function", "function": {"name": "write", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "result 1"},
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 3
        assert len(result[1]["tool_calls"]) == 1
        assert result[1]["tool_calls"][0]["id"] == "call_1"
        assert result[2]["tool_call_id"] == "call_1"

    def test_multiple_assistant_tool_blocks(self):
        """Two separate assistant+tool blocks, both preserved."""
        msgs = [
            {"role": "user", "content": "read a and b"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_a", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_a", "content": "content a"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_b", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_b", "content": "content b"},
            {"role": "assistant", "content": "here you go"},
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 6
        assert result[1]["tool_calls"][0]["id"] == "call_a"
        assert result[3]["tool_calls"][0]["id"] == "call_b"

    def test_mixed_block_one_valid_one_orphaned(self):
        """First assistant+tool valid, second assistant has orphaned tools."""
        msgs = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_ok", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_ok", "content": "done"},
            # Orphaned tool message — no preceding assistant tool_calls
            {"role": "tool", "tool_call_id": "bad_call", "content": "stale"},
            {"role": "assistant", "content": "all done"},
        ]
        result = _validate_tool_messages(msgs)
        assert len(result) == 4  # user + assistant+tool + assistant
        assert result[2]["tool_call_id"] == "call_ok"
        assert result[3]["content"] == "all done"


# ── Session core operations ────────────────────────────────────


class TestLastNMessages:
    """Tests for last_n_messages — window slicing that drops boundary
    orphans (rant 2026-08-19T19:25:56: task_vibe_check LLM 400)."""

    def test_plain_window_unchanged(self):
        """Normal window with no leading tool message passes through."""
        msgs = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"},
        ]
        assert last_n_messages(msgs, 2) == [
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"},
        ]

    def test_leading_tool_orphan_dropped(self):
        """A window starting with role:'tool' (its assistant lies before the
        boundary) has the orphan dropped so the API accepts the request."""
        msgs = [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "x", "type": "function",
                             "function": {"name": "bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "x", "content": "out"},
            {"role": "user", "content": "next"},
            {"role": "assistant", "content": "final"},
        ]
        window = last_n_messages(msgs, 3)
        assert window == [
            {"role": "user", "content": "next"},
            {"role": "assistant", "content": "final"},
        ]

    def test_consecutive_leading_tool_orphans_all_dropped(self):
        """Multiple consecutive leading tool orphans are all dropped."""
        msgs = [
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "x", "type": "function",
                             "function": {"name": "bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "x", "content": "1"},
            {"role": "tool", "tool_call_id": "x", "content": "2"},
            {"role": "user", "content": "after"},
        ]
        window = last_n_messages(msgs, 3)
        assert [m["role"] for m in window] == ["user"]

    def test_all_tool_window_empties(self):
        """Window of only tool orphans returns empty list (caller guards)."""
        msgs = [
            {"role": "tool", "tool_call_id": "x", "content": "1"},
            {"role": "tool", "tool_call_id": "y", "content": "2"},
        ]
        assert last_n_messages(msgs, 2) == []

    def test_reproduced_real_session_case(self):
        """Regression: a 172-message valid history whose [-100:] slice starts
        with role:'tool' (real aitokenpool session, 2026-08-19) must no longer
        produce a leading tool message."""
        hist = []
        for i in range(172):
            if i % 2 == 0:
                hist.append({"role": "user", "content": f"u{i}"})
            else:
                hist.append({"role": "assistant", "content": None,
                             "tool_calls": [{"id": f"t{i}", "type": "function",
                                             "function": {"name": "bash", "arguments": "{}"}}]})
                hist.append({"role": "tool", "tool_call_id": f"t{i}", "content": "r"})
        # force the 100-window to start with a tool message: insert a trailing
        # tool cluster right before position len-100 like the real history
        hist = hist[:72] + [{"role": "tool", "tool_call_id": "orphan", "content": "o"}] + hist[72:]
        window = last_n_messages(hist, 100)
        assert len(window) <= 100
        assert window[0]["role"] != "tool"


class TestSessionCreate:
    """Tests for Session.create() and Session.create_with_id()."""

    def test_create_returns_session_with_valid_id(self, tmp_path):
        """create() returns a Session with a generated ID matching the pattern."""
        session = Session.create(tmp_path)
        assert session.session_id.startswith("s_")
        assert len(session.session_id) >= 14
        assert session._dir.exists()
        assert session._meta_path.exists()

    def test_create_sets_timestamps(self, tmp_path):
        """create() sets created_at and updated_at to ISO-format timestamps."""
        session = Session.create(tmp_path)
        assert session._created_at
        assert session._updated_at
        # Verify ISO 8601 format (contains 'T')
        assert "T" in session._created_at
        assert "T" in session._updated_at

    def test_create_initializes_counts(self, tmp_path):
        """create() initializes message_count and compact_count to 0."""
        session = Session.create(tmp_path)
        assert session.message_count == 0
        assert session.compact_count == 0

    def test_create_writes_meta_disk(self, tmp_path):
        """create() persists meta.json with correct fields."""
        session = Session.create(tmp_path)
        meta = json.loads(session._meta_path.read_text())
        assert meta["session_id"] == session.session_id
        assert meta["message_count"] == 0
        assert meta["compact_count"] == 0
        assert meta["cwd"] == str(tmp_path)

    def test_create_with_id_uses_given_id(self, tmp_path):
        """create_with_id() uses the exact ID provided."""
        session = Session.create_with_id("s_test_0001", tmp_path)
        assert session.session_id == "s_test_0001"
        assert session._dir.name == "s_test_0001"

    def test_create_with_id_persists_meta(self, tmp_path):
        """create_with_id() writes meta.json with the given session ID."""
        session = Session.create_with_id("s_custom_42", tmp_path)
        meta = json.loads(session._meta_path.read_text())
        assert meta["session_id"] == "s_custom_42"

    def test_create_unique_ids(self, tmp_path):
        """Multiple create() calls produce unique session IDs."""
        s1 = Session.create(tmp_path)
        s2 = Session.create(tmp_path)
        assert s1.session_id != s2.session_id


class TestSessionLoad:
    """Tests for Session.load()."""

    def test_load_restores_from_disk(self, tmp_path):
        """load() restores a previously created session."""
        created = Session.create(tmp_path)
        sid = created.session_id

        loaded = Session.load(sid, tmp_path)
        assert loaded.session_id == sid
        assert loaded._created_at == created._created_at
        assert loaded.message_count == 0
        assert loaded.compact_count == 0

    def test_load_restores_message_count(self, tmp_path):
        """load() correctly restores message_count after messages were appended."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "hello"})
        session.append_message({"role": "assistant", "content": "hi"})

        loaded = Session.load(session.session_id, tmp_path)
        assert loaded.message_count == 2

    def test_load_restores_compact_count(self, tmp_path):
        """load() correctly restores compact_count after compact()."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})
        session.compact("summary of first 5", keep_recent=5)

        loaded = Session.load(session.session_id, tmp_path)
        assert loaded.compact_count == 1

    def test_load_nonexistent_session_does_not_crash(self, tmp_path):
        """load() on a non-existent session returns a Session (without meta)."""
        session = Session.load("s_nonexistent", tmp_path)
        assert session.session_id == "s_nonexistent"
        assert session.message_count == 0


class TestSessionAppendMessage:
    """Tests for Session.append_message()."""

    def test_append_message_increments_count(self, tmp_path):
        """append_message() increments message_count by 1 each call."""
        session = Session.create(tmp_path)
        assert session.message_count == 0
        session.append_message({"role": "user", "content": "hello"})
        assert session.message_count == 1
        session.append_message({"role": "assistant", "content": "hi"})
        assert session.message_count == 2

    def test_append_message_writes_to_history(self, tmp_path):
        """append_message() writes to history.jsonl."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "hello"})
        session.append_message({"role": "assistant", "content": "world"})

        records = session._read_history()
        assert len(records) == 2
        assert records[0]["role"] == "user"
        assert records[0]["content"] == "hello"
        assert records[1]["role"] == "assistant"
        assert records[1]["content"] == "world"

    def test_append_message_writes_to_daily_history(self, tmp_path):
        """append_message() also writes to daily history file."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "daily test"})

        daily_path = session._daily_history_path()
        assert daily_path.exists()
        lines = daily_path.read_text().strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["role"] == "user"
        assert record["content"] == "daily test"

    def test_daily_history_lives_in_a_history_subfolder(self, tmp_path):
        """The per-day archive lands under `history/`, not at the session's top level.

        A session directory's listing is what a reader is shown, and one file per day the
        session was used pushed `memory/`, `tmp/` and `sub-agent/` out of sight (issue
        #3048). Asserted on the file that a write really created, not on the helper alone:
        a helper can name the subfolder while the writer ignores it.
        """
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "subfolder"})

        daily_path = session._daily_history_path()
        assert daily_path.exists(), "the write did not create the daily archive at all"
        assert daily_path.parent == session.dir_path / "history", (
            f"the daily archive went to {daily_path.parent}, not to the history/ subfolder"
        )
        assert not list(session.dir_path.glob("history_*.jsonl")), (
            "a daily archive is at the session's top level, which is the listing the move "
            "exists to clear"
        )

    def test_opening_a_session_migrates_top_level_archives(self, tmp_path):
        """Archives already written at the top level move into `history/` on open.

        Records are conserved, and a name present in both places is merged rather than
        replaced: the two files are the same day's record, and the one already in the
        subfolder may be the older of them (issue #3048).
        """
        session = Session.create_with_id("migrate-me", tmp_path)
        (session.dir_path / "history_261101.jsonl").write_text(
            '{"timestamp": "1", "role": "user", "content": "old day"}\n', encoding="utf-8")
        (session.dir_path / "history_261102.jsonl").write_text(
            '{"timestamp": "2", "role": "user", "content": "collides"}\n', encoding="utf-8")
        nested = session.dir_path / "history"
        nested.mkdir()
        shared = nested / "history_261102.jsonl"
        shared.write_text(
            '{"timestamp": "3", "role": "user", "content": "kept"}\n', encoding="utf-8")

        reopened = Session.load("migrate-me", tmp_path)

        assert not list(reopened.dir_path.glob("history_*.jsonl")), (
            "the top level still holds a daily archive after the session was opened"
        )
        assert (nested / "history_261101.jsonl").is_file(), "the lone archive was not moved"
        merged = shared.read_text(encoding="utf-8").splitlines()
        assert len(merged) == 2, f"the name collision lost a record: {merged}"
        assert "kept" in shared.read_text(encoding="utf-8")
        assert "collides" in shared.read_text(encoding="utf-8")

    def test_migrating_twice_adds_no_record(self, tmp_path):
        """A second open over the same pair adds nothing, so an interrupted merge is safe.

        The source is removed only after the merged content is on disk, so a death between
        the write and the removal leaves both files; the next open then merges them again
        and must not duplicate what it already carries.
        """
        session = Session.create_with_id("idem", tmp_path)
        nested = session.dir_path / "history"
        nested.mkdir()
        shared = nested / "history_261103.jsonl"
        shared.write_text(
            '{"timestamp": "1", "role": "user", "content": "kept"}\n', encoding="utf-8")
        (session.dir_path / "history_261103.jsonl").write_text(
            '{"timestamp": "2", "role": "user", "content": "appended"}\n', encoding="utf-8")

        Session.load("idem", tmp_path)
        once = shared.read_text(encoding="utf-8")
        Session.load("idem", tmp_path)

        assert shared.read_text(encoding="utf-8") == once, (
            "a repeated migration appended a record the destination already held"
        )

    def test_append_message_adds_timestamp(self, tmp_path):
        """append_message() adds a timestamp if not provided."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "no timestamp"})

        records = session._read_history()
        assert "timestamp" in records[0]
        # timestamp is first key
        first_key = list(records[0].keys())[0]
        assert first_key == "timestamp"

    def test_append_message_preserves_existing_timestamp(self, tmp_path):
        """append_message() preserves an explicitly provided timestamp."""
        session = Session.create(tmp_path)
        ts = "2025-01-15T10:30:00"
        session.append_message({"timestamp": ts, "role": "user", "content": "custom"})

        records = session._read_history()
        assert records[0]["timestamp"] == ts

    def test_append_tool_result_does_not_increment_count(self, tmp_path):
        """tool_result records persist but do not inflate message_count."""
        session = Session.create(tmp_path)
        session.append_message({"type": "message", "role": "user", "content": "hi"})
        session.append_message({"type": "tool_result", "tool_call_id": "c1", "content": "ok"})
        session.append_message({"type": "message", "role": "assistant", "content": "done"})

        assert session.message_count == 2  # user + assistant, tool_result excluded
        assert len(session._read_history()) == 3  # all three persisted

    def test_append_llm_writes_to_llm_file(self, tmp_path):
        """append_llm() writes records to llm.jsonl."""
        session = Session.create(tmp_path)
        session.append_llm({"type": "request", "model": "deepseek-chat"})
        session.append_llm({"type": "response", "tokens": 150})

        assert session._llm_path.exists()
        lines = session._llm_path.read_text().strip().split("\n")
        assert len(lines) == 2
        r1 = json.loads(lines[0])
        assert r1["type"] == "request"
        r2 = json.loads(lines[1])
        assert r2["type"] == "response"


class TestSessionCompact:
    """Tests for Session.compact()."""

    def test_compact_noop_when_few_messages(self, tmp_path):
        """compact() returns 0 when records <= keep_recent."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "only one"})

        result = session.compact("summary", keep_recent=5)
        assert result == 0
        assert session.compact_count == 0

    def test_compact_compresses_older_messages(self, tmp_path):
        """compact() replaces older messages with a summary record."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})

        result = session.compact("summary of first 5", keep_recent=5)
        assert result == 5
        assert session.compact_count == 1

    def test_compact_keeps_recent_messages(self, tmp_path):
        """compact() preserves the keep_recent most recent messages."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})

        session.compact("summary", keep_recent=3)
        records = session._read_history()

        # First record should be the summary
        assert records[0]["type"] == "summary"
        assert records[0]["content"] == "summary"
        assert "compact_id" in records[0]

        # Remaining 3 records should be the most recent messages
        assert len(records) == 4  # summary + 3 recent
        assert records[1]["content"] == "msg 7"
        assert records[2]["content"] == "msg 8"
        assert records[3]["content"] == "msg 9"

    def test_compact_increments_compact_count(self, tmp_path):
        """compact() increments compact_count on each call."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})

        assert session.compact_count == 0
        session.compact("first", keep_recent=5)
        assert session.compact_count == 1

        # Add more and compact again
        for i in range(5):
            session.append_message({"role": "user", "content": f"more {i}"})
        session.compact("second", keep_recent=3)
        assert session.compact_count == 2

    def test_compact_updates_meta(self, tmp_path):
        """compact() updates meta.json with new compact_count."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})

        session.compact("summary", keep_recent=5)
        meta = json.loads(session._meta_path.read_text())
        assert meta["compact_count"] == 1
        assert meta["last_compact_at"] is not None

    def test_compact_recomputes_message_count(self, tmp_path):
        """compact() decrements message_count to match surviving message records.

        Regression for rant 2026-08-31T14:18:14 — the count previously only grew
        (append_message incremented for every record incl. tool_results) and
        compact never decremented it, inflating the TUI/GUI "msgs" display.
        """
        session = Session.create(tmp_path)
        for i in range(8):
            session.append_message({"type": "message", "role": "user", "content": f"msg {i}"})
            session.append_message({"type": "tool_result", "tool_call_id": f"c{i}", "content": "ok"})
        # 8 user messages + 8 tool_results → count is message-only
        assert session.message_count == 8

        session.compact("summary of first 5", keep_recent=3)
        records = session._read_history()
        # new_history = [summary] + 3 recent records ([c6, msg7, c7] — keep_recent
        # slices raw records, not message-only records)
        assert records[0]["type"] == "summary"
        surviving_messages = sum(1 for r in records if r.get("type", "message") == "message")
        assert session.message_count == surviving_messages
        assert session.message_count == 1  # only the last user message survives
        assert len(records) == 4  # summary + 3 recent

    def test_compact_count_persists_after_reload(self, tmp_path):
        """compact() recomputed message_count survives a reload from meta."""
        session = Session.create(tmp_path)
        for i in range(6):
            session.append_message({"type": "message", "role": "user", "content": f"msg {i}"})
            session.append_message({"type": "tool_result", "tool_call_id": f"c{i}", "content": "ok"})

        session.compact("summary", keep_recent=2)
        loaded = Session.load(session.session_id, tmp_path)
        assert loaded.message_count == 1  # only the last user message survives

    def test_compact_keeps_exact_keep_recent(self, tmp_path):
        """compact() with keep_recent=1 replaces all but the last message."""
        session = Session.create(tmp_path)
        for i in range(5):
            session.append_message({"role": "user", "content": f"msg {i}"})

        result = session.compact("all summarized", keep_recent=1)
        assert result == 4
        records = session._read_history()
        assert len(records) == 2  # summary + 1 recent
        assert records[0]["type"] == "summary"
        assert records[1]["content"] == "msg 4"

    # ── max_tail_chars: the retained tail budget (issue #1992) ──
    #
    # `keep_recent` was an unconditional slice, so one oversized tool result
    # stayed in the tail through every compaction: the surface never fell below
    # the auto-compact gate's trigger, the gate re-fired round after round, and
    # every retried request was refused as overlong. Measured on session
    # s_260727_0946_dfa1 (2026-10-09): a single `grep` result of 2,676,553
    # chars, 102 compactions in a day, the log's own
    # `auto-compact done: 36 messages compacted` followed 11 s later by
    # `auto-compact triggered: ~845309 tokens > 174080` — the estimate unchanged.

    def test_compact_tail_budget_trims_a_record_larger_than_the_budget(self, tmp_path):
        """A retained record over its share of the budget is trimmed, not kept whole."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "small"})
        session.append_message(
            {"type": "tool_result", "tool_call_id": "c0", "content": "G" * 20000}
        )

        session.compact("summary", keep_recent=5, max_tail_chars=4000)

        records = session._read_history()
        tail = [r for r in records if r.get("type") != "summary"]
        assert [r["content"] for r in tail if not r.get("truncated")] == ["small"]
        big = tail[-1]
        assert big["truncated"] is True
        # The budget is the property, not the trimming mechanics: the retained
        # tail has to fit it, or the gate re-arms on the very next round.
        assert sum(Session._record_chars(r) for r in tail) <= 4000
        assert "truncated on compaction" in big["content"]
        # The record is still a record — compaction trims the surface, it does
        # not silently drop the turn's tool result from the conversation.
        assert big["type"] == "tool_result" and big["tool_call_id"] == "c0"

    def test_compact_tail_budget_trims_instead_of_dropping_live_records(self, tmp_path):
        """Every retained record keeps its place; only the oversized are cut.

        The `keep_recent` most recent records are the live end of the
        conversation. Dropping the small ones to make room for one giant is the
        loss this test forecloses: the chunked summarizer covers only
        ``records[:-keep_recent]``, so a dropped tail record is not in the
        summary either.
        """
        session = Session.create(tmp_path)
        for i in range(6):
            session.append_message({"role": "user", "content": f"record {i} " + "X" * 2000})

        session.compact("summary", keep_recent=5, max_tail_chars=4000)

        records = session._read_history()
        assert records[0]["type"] == "summary"
        tail = records[1:]
        assert len(tail) == 5  # keep_recent records, none evicted by the budget
        assert sum(Session._record_chars(r) for r in tail) <= 4000
        for i, record in enumerate(tail):
            assert record["content"].startswith(f"record {i + 1} ")  # order kept
            assert record["truncated"] is True
            assert "truncated on compaction" in record["content"]

    def test_compact_tail_budget_returns_what_the_summary_replaced(self, tmp_path):
        """The count is the records the summary replaced; a trim is not one of them."""
        session = Session.create(tmp_path)
        for i in range(3):
            session.append_message({"role": "user", "content": f"msg {i}"})
        session.append_message(
            {"type": "tool_result", "tool_call_id": "c0", "content": "G" * 20000}
        )

        # Nothing to summarize away (history is shorter than keep_recent), but the
        # tail is over budget — the trap of issue #1992 is returning 0 here and
        # leaving the surface unchanged.
        assert session.compact("s1", keep_recent=5, max_tail_chars=4000) == 0
        assert len(session._read_history()) == 5  # summary + the 4 records
        assert session._read_history()[-1]["truncated"] is True

        for i in range(3, 8):
            session.append_message({"role": "user", "content": f"msg {i}"})
        removed = session.compact("s2", keep_recent=5, max_tail_chars=4000)
        assert removed == 5  # everything before the newest 5, summary replaced it
        assert len(session._read_history()) == 6  # summary + 5 retained
        assert sum(Session._record_chars(r) for r in session._read_history()[1:]) <= 4000

    def test_compact_without_a_budget_keeps_the_whole_tail(self, tmp_path):
        """No budget ⇒ the historical behaviour, byte for byte.

        This is what makes the daemon's argument the fix: nothing trims unless
        a caller asks for a budget, so a session whose config disables
        auto-compaction is untouched.
        """
        session = Session.create(tmp_path)
        for i in range(3):
            session.append_message({"role": "user", "content": f"msg {i}"})
        session.append_message(
            {"type": "tool_result", "tool_call_id": "c0", "content": "G" * 20000}
        )

        assert session.compact("summary", keep_recent=5) == 0

        records = session._read_history()
        assert len(records) == 4  # untouched: no summary record, nothing trimmed
        assert not any(r.get("type") == "summary" for r in records)
        assert records[-1]["content"] == "G" * 20000
        assert "truncated" not in records[-1]


class TestReadTranscript:
    """The interface's history reaches past the last compaction (issue #3283)."""

    @staticmethod
    def _say(session, count: int) -> None:
        """Append `count` user messages in the shape the daemon writes them.

        Measured on a day's archive: 672 records, every one carrying a `type`
        (`context` 9, `message` 141, `tool_result` 522). A test record without one is a
        record the daemon's projection drops, so writing them that way would test a
        conversation no client can be shown.
        """
        for i in range(count):
            session.append_message(
                {"type": "message", "role": "user", "content": f"msg {i}"}
            )

    @staticmethod
    def _say_more(session, start: int, count: int) -> None:
        """Append `count` messages numbered from `start`, the way `_say` does."""
        for i in range(start, start + count):
            session.append_message(
                {"type": "message", "role": "user", "content": f"msg {i}"}
            )

    @staticmethod
    def _index_of(session, content: str) -> int:
        """Where a record sits in the displayed transcript — a rewind point."""
        return next(
            i for i, r in enumerate(session.read_transcript())
            if r.get("content") == content
        )

    def _two_compactions_and_a_tail(self, tmp_path):
        """The shape a long session has: a summary behind a summary, then a tail.

        120 messages, compacted at 100 keeping 60 and again keeping 40, so the live
        file is `[summary 40..79] + msg 80..119` and the screen is `msg 0..79`, that
        summary, `msg 80..119` — 121 records, one more than a rewind point can be.
        """
        session = Session.create(tmp_path)
        self._say(session, 100)
        session.compact("summary of 0..39", keep_recent=60)
        self._say_more(session, 100, 20)
        session.compact("summary of 40..79", keep_recent=40)
        return session

    def test_a_session_that_was_never_compacted_reads_as_the_model_does(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 4)

        assert session.read_transcript() == session._read_history()

    def test_the_compacted_away_records_come_back_in_order(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.compact("the last three kept", keep_recent=3)

        transcript = session.read_transcript()
        assert [r["content"] for r in transcript if r.get("type") != "summary"] == [
            f"msg {i}" for i in range(10)
        ]

    def test_the_summary_stays_where_the_compaction_put_it(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.compact("the last three kept", keep_recent=3)

        assert [r.get("type") for r in session.read_transcript()] == (
            ["message"] * 7 + ["summary"] + ["message"] * 3
        )

    def test_the_model_reads_the_compacted_view_and_not_the_transcript(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.compact("the last three kept", keep_recent=3)

        assert len(session._read_history()) == 4
        assert len(session.read_transcript()) == 11

    def test_a_rewind_cut_does_not_come_back(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.compact("the last three kept", keep_recent=3)

        session.rewind_to(5)

        assert [r["content"] for r in session.read_transcript()] == [
            f"msg {i}" for i in range(5)
        ]
        assert [r["content"] for r in session._archive_records()[0]] == [
            f"msg {i}" for i in range(5)
        ]

    def test_a_rewind_keeps_the_summary_and_the_records_after_it(self, tmp_path):
        """The cut leaves the model the newest summary, not the whole transcript.

        2026-12-07: a rewind wrote the displayed transcript back into
        `history.jsonl`, 80,832 records and 26.6 MB of it, and the next compaction
        summarized that — 49 serialized requests, 1,019 s. What the model needs is
        the boundary it was already living behind plus what came after it.
        """
        session = self._two_compactions_and_a_tail(tmp_path)
        assert len(session.read_transcript()) == 121
        point = self._index_of(session, "msg 100")
        assert point == 101

        new_history, removed = session.rewind_to(point)

        assert len(removed) == 20
        assert session._read_history() == new_history
        assert [r.get("type") for r in new_history] == ["summary"] + ["message"] * 20
        assert [r["content"] for r in new_history[1:]] == [
            f"msg {i}" for i in range(80, 100)
        ]
        shown = session.read_transcript()
        assert [r["content"] for r in shown if r.get("type") != "summary"] == [
            f"msg {i}" for i in range(100)
        ]
        assert [r.get("type") for r in shown].count("summary") == 1

    def test_a_rewind_behind_the_live_window_uses_the_archived_summary(self, tmp_path):
        """A cut inside the archive leaves the model a summary, not raw records.

        `_compose_transcript` never puts an archived summary in the display, so a cut
        that lands behind the live window finds none among the records it keeps, and
        searching only those hands the whole raw prefix to the model. Measured
        2026-12-11 on a 90,813-record session: the rewind wrote 90,809 raw records back
        into `history.jsonl` — 11.9M tokens against a 1,048,576-token window, every
        request refused — and the archive cut then deleted every summary, because the
        new file held none.
        """
        session = Session.create(tmp_path)
        self._say(session, 40)
        session.compact("summary of 0..34", keep_recent=5)
        self._say_more(session, 40, 40)
        session.compact("summary of 0..74", keep_recent=5)

        shown = session.read_transcript()
        assert sum(1 for r in shown if r.get("type") == "summary") == 1
        point = self._index_of(session, "msg 60")

        new_history, removed = session.rewind_to(point)

        assert removed, "the cut removed nothing, so nothing here was measured"
        assert [r.get("type") for r in new_history] == ["summary"] + ["message"] * 25
        assert new_history[0]["content"] == "summary of 0..34"
        assert [r["content"] for r in new_history[1:]] == [
            f"msg {i}" for i in range(35, 60)
        ]
        archived, _dropped, _cut, summaries = session._archive_records()
        assert [s["content"] for s in summaries] == ["summary of 0..34"]
        assert [r["content"] for r in session.read_transcript() if r.get("type") != "summary"] == [
            f"msg {i}" for i in range(60)
        ]

    def test_the_cut_takes_the_older_summaries_and_records_out_of_the_archive(
        self, tmp_path,
    ):
        """What `history.jsonl` drops from the model, the archive drops too."""
        session = self._two_compactions_and_a_tail(tmp_path)
        session.rewind_to(self._index_of(session, "msg 100"))

        archived, _dropped, _cut, summaries = session._archive_records()
        assert [r["content"] for r in archived] == [
            f"msg {i}" for i in range(100)
        ]
        assert len(summaries) == 1
        assert "40..79" in summaries[0]["content"]

    def test_a_rewind_that_leaves_only_the_summary_keeps_the_screen_behind_it(
        self, tmp_path,
    ):
        """A cut on the summary row itself: the summary says how far back it reaches.

        `history.jsonl` then holds a summary and nothing else, so the boundary the
        display reads off its first record is gone. `covers_before` is what keeps the
        screen from collapsing to that one line.
        """
        session = self._two_compactions_and_a_tail(tmp_path)
        point = self._index_of(session, "summary of 40..79")
        assert point == 80

        new_history, _removed = session.rewind_to(point + 1)

        assert len(new_history) == 1
        assert new_history[0]["type"] == "summary"
        shown = session.read_transcript()
        assert [r["content"] for r in shown if r.get("type") != "summary"] == [
            f"msg {i}" for i in range(80)
        ]

    def test_a_second_rewind_does_not_stack_summaries(self, tmp_path):
        session = self._two_compactions_and_a_tail(tmp_path)
        session.rewind_to(self._index_of(session, "msg 100"))

        session.rewind_to(self._index_of(session, "msg 90"))

        records = session._read_history()
        assert [r.get("type") for r in records].count("summary") == 1
        assert [r["content"] for r in records[1:]] == [
            f"msg {i}" for i in range(80, 90)
        ]

    def test_a_rewound_away_tail_does_not_return_after_the_next_compaction(
        self, tmp_path,
    ):
        """The archive has to be cut, or the next compaction hands the tail back.

        A rewind on its own hides the removed records: the display joins the archive
        only up to `history.jsonl`'s first record. Put a record after the cut and
        compact again, and that boundary moves past the region the archive still
        holds — the records return as prefix, a cut undoing itself.
        """
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.rewind_to(4)
        self._say_more(session, 10, 4)
        session.compact("the four after the cut", keep_recent=2)

        contents = [
            r["content"] for r in session.read_transcript()
            if r.get("type") != "summary"
        ]
        assert contents == [f"msg {i}" for i in range(4)] + [
            f"msg {i}" for i in range(10, 14)
        ]

    def test_a_rewind_does_not_resurrect_a_record_dropped_for_its_content(
        self, tmp_path,
    ):
        """A drop marker outlives the rewrite, or the record it hides comes back."""
        session = Session.create(tmp_path)
        self._say(session, 10)
        session.compact("the last three kept", keep_recent=3)
        assert session.drop_history_records([1]) == 1

        session.rewind_to(4)

        assert [r["content"] for r in session.read_transcript()] == [
            "msg 0", "msg 2", "msg 3", "msg 4"
        ]
        assert session._archive_records()[1], "the drop marker was rewritten away"

    def test_a_record_removed_for_its_content_does_not_come_back(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 6)
        session.compact("the last three kept", keep_recent=3)
        position = next(
            i for i, r in enumerate(session.read_transcript())
            if r.get("content") == "msg 1"
        )

        assert session.drop_history_records([position]) == 1

        contents = [
            r["content"] for r in session.read_transcript()
            if r.get("type") != "summary"
        ]
        assert contents == ["msg 0", "msg 2", "msg 3", "msg 4", "msg 5"]

    def test_clearing_a_session_does_not_resurrect_the_archive(self, tmp_path):
        session = Session.create(tmp_path)
        self._say(session, 6)
        session.compact("the last three kept", keep_recent=3)

        session.clear()

        assert [r["content"] for r in session.read_transcript()] == [
            "[Session cleared]"
        ]


class TestSessionRename:
    """Tests for Session.rename()."""

    def test_rename_sets_title(self, tmp_path):
        """rename() sets a custom title and persists it."""
        session = Session.create(tmp_path)
        session.rename("My Custom Session")

        assert session.title == "My Custom Session"

    def test_rename_persists_in_meta(self, tmp_path):
        """rename() persists the title in meta.json."""
        session = Session.create(tmp_path)
        session.rename("Persisted Title")

        meta = json.loads(session._meta_path.read_text())
        assert meta["title"] == "Persisted Title"

    def test_title_defaults_to_session_id(self, tmp_path):
        """title property returns session_id when no custom title is set."""
        session = Session.create(tmp_path)
        assert session.title == session.session_id

    def test_rename_survives_reload(self, tmp_path):
        """rename() title is preserved when session is reloaded."""
        session = Session.create(tmp_path)
        sid = session.session_id
        session.rename("Will Survive")

        loaded = Session.load(sid, tmp_path)
        assert loaded.title == "Will Survive"

    def test_rename_updates_updated_at(self, tmp_path):
        """rename() updates the updated_at timestamp."""
        session = Session.create(tmp_path)
        original_updated = session._updated_at
        session.rename("New Title")
        assert session._updated_at != original_updated


class TestSessionClear:
    """Tests for Session.clear()."""

    def test_clear_resets_message_count(self, tmp_path):
        """clear() resets message_count to 0."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "hello"})
        session.append_message({"role": "assistant", "content": "hi"})
        assert session.message_count == 2

        session.clear()
        assert session.message_count == 0

    def test_clear_preserves_session_id(self, tmp_path):
        """clear() does not change the session_id."""
        session = Session.create(tmp_path)
        sid = session.session_id
        session.append_message({"role": "user", "content": "something"})
        session.clear()
        assert session.session_id == sid

    def test_clear_writes_reset_record(self, tmp_path):
        """clear() writes a single system reset record to history."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "hello"})
        session.clear()

        records = session._read_history()
        assert len(records) == 1
        assert records[0]["type"] == "message"
        assert records[0]["role"] == "system"
        assert "[Session cleared]" in records[0]["content"]

    def test_clear_persists_to_disk(self, tmp_path):
        """clear() persists the reset to meta.json."""
        session = Session.create(tmp_path)
        session.append_message({"role": "user", "content": "hello"})
        session.clear()

        meta = json.loads(session._meta_path.read_text())
        assert meta["message_count"] == 0


class TestSessionGetMessagesForLLM:
    """Tests for Session.get_messages_for_llm()."""

    def test_empty_history_returns_empty(self, tmp_path):
        """get_messages_for_llm() returns empty list for new session."""
        session = Session.create(tmp_path)
        result = session.get_messages_for_llm()
        assert result == []

    def test_plain_messages_converted(self, tmp_path):
        """get_messages_for_llm() converts message records to role/content dicts."""
        session = Session.create(tmp_path)
        session.append_message({"type": "message", "role": "user", "content": "hello"})
        session.append_message({"type": "message", "role": "assistant", "content": "hi"})

        result = session.get_messages_for_llm()
        assert len(result) == 2
        stamp = session._read_history()[0]["timestamp"]
        assert result[0] == {
            "role": "user",
            "content": f"[{datetime.fromisoformat(stamp).strftime('%Y-%m-%d %H:%M')}] hello",
        }, result[0]
        assert result[1] == {"role": "assistant", "content": "hi"}

    def test_summary_converted_to_user_message(self, tmp_path):
        """get_messages_for_llm() converts summary records to user messages with prefix."""
        session = Session.create(tmp_path)
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})
        session.compact("summary of earlier conversation", keep_recent=0)

        result = session.get_messages_for_llm()
        assert len(result) == 1
        assert result[0]["role"] == "user"
        assert "[Previous conversation summary]" in result[0]["content"]
        assert "summary of earlier conversation" in result[0]["content"]

    def test_messages_with_embedded_tool_calls(self, tmp_path):
        """get_messages_for_llm() handles embedded tool_calls in assistant messages."""
        session = Session.create(tmp_path)
        session.append_message({"type": "message", "role": "user", "content": "read file"})
        session.append_message({
            "type": "message",
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}},
            ],
        })
        session.append_message({
            "type": "tool_result",
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "file content",
        })

        result = session.get_messages_for_llm()
        assert len(result) == 3
        assert result[0]["role"] == "user"
        assert "tool_calls" in result[1]
        assert result[1]["tool_calls"][0]["id"] == "call_1"
        assert result[2]["role"] == "tool"
        assert result[2]["tool_call_id"] == "call_1"


class TestSessionListSessions:
    """Tests for Session.list_sessions()."""

    def test_list_empty_returns_empty(self, tmp_path):
        """list_sessions() returns empty list when no sessions exist."""
        result = Session.list_sessions(tmp_path)
        assert result == []

    def test_list_returns_created_sessions(self, tmp_path):
        """list_sessions() returns metadata for all sessions in the directory."""
        s1 = Session.create(tmp_path)
        s2 = Session.create_with_id("s_manual_001", tmp_path)

        result = Session.list_sessions(tmp_path)
        assert len(result) >= 2

        ids = [r["session_id"] for r in result]
        assert s1.session_id in ids
        assert "s_manual_001" in ids

    def test_list_sorted_by_updated_at_desc(self, tmp_path):
        """list_sessions() returns sessions sorted by last activity, descending.

        Rant 2026-09-30T10:27:20: the key is `updated_at`, not `created_at` —
        a session that is used daily must not sink below a newer, idle one.
        """
        import time

        older = Session.create(tmp_path)
        newer = Session.create(tmp_path)
        time.sleep(0.01)
        # The *older* session is the one that gets used last, so it must sort first.
        older.append_message({"role": "user", "content": "still in use"})

        result = Session.list_sessions(tmp_path)
        older_idx = next(i for i, r in enumerate(result) if r["session_id"] == older.session_id)
        newer_idx = next(i for i, r in enumerate(result) if r["session_id"] == newer.session_id)
        assert older_idx < newer_idx, "the most recently active session must sort first"
        assert result[older_idx]["updated_at"] > result[newer_idx]["updated_at"]

    def test_list_sorted_by_created_at_when_updated_at_is_missing(self, tmp_path):
        """A meta with no `updated_at` sorts by `created_at` — not dumped at the bottom.

        Rant 2026-09-30T10:27:20 boundary: metas written before the key existed
        must still list and still sort. The two sessions must differ in the key
        the sort *falls back to*, or a stable sort makes this pass either way:
        `recently_created` has no `updated_at` at all, `old_activity` has one
        from long ago and so must rank below it.
        """
        import json

        recent = Session.create(tmp_path)
        old = Session.create(tmp_path)
        metas = tmp_path / ".emrg" / "sessions"
        (metas / recent.session_id / "meta.json").write_text(
            json.dumps({"created_at": "2026-09-30T10:00:00", "session_id": recent.session_id}),
            encoding="utf-8",
        )
        (metas / old.session_id / "meta.json").write_text(
            json.dumps({
                "created_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-02T00:00:00",
                "session_id": old.session_id,
            }),
            encoding="utf-8",
        )

        result = Session.list_sessions(tmp_path)
        ids = [r["session_id"] for r in result]
        assert recent.session_id in ids and old.session_id in ids
        assert ids.index(recent.session_id) < ids.index(old.session_id)

    def test_list_includes_title(self, tmp_path):
        """list_sessions() includes the title field if set."""
        session = Session.create(tmp_path)
        session.rename("My Listed Session")

        result = Session.list_sessions(tmp_path)
        found = next(r for r in result if r["session_id"] == session.session_id)
        assert found["title"] == "My Listed Session"


class TestSessionProperties:
    """Tests for Session properties."""

    def test_dir_path(self, tmp_path):
        """dir_path returns the session directory."""
        session = Session.create(tmp_path)
        assert session.dir_path == session._dir
        assert session.dir_path.exists()

    def test_memory_dir(self, tmp_path):
        """memory_dir exists and is inside the session directory."""
        session = Session.create(tmp_path)
        assert session.memory_dir.exists()
        assert session.memory_dir.is_dir()
        assert session.memory_dir.parent == session._dir

    def test_memory_store_lazy_init(self, tmp_path):
        """memory_store is lazily initialized and returns a SessionMemoryStore."""
        session = Session.create(tmp_path)
        store = session.memory_store
        assert store is not None
        # Second access returns the same instance
        assert session.memory_store is store

    def test_message_count_property(self, tmp_path):
        """message_count property reflects the current count."""
        session = Session.create(tmp_path)
        assert session.message_count == 0
        session.append_message({"role": "user", "content": "hello"})
        assert session.message_count == 1

    def test_compact_count_property(self, tmp_path):
        """compact_count property reflects the current count."""
        session = Session.create(tmp_path)
        assert session.compact_count == 0
        for i in range(10):
            session.append_message({"role": "user", "content": f"msg {i}"})
        session.compact("summary", keep_recent=5)
        assert session.compact_count == 1


class TestGenerateSessionId:
    """Tests for generate_session_id()."""

    def test_generates_valid_format(self, tmp_path):
        """generate_session_id() produces IDs matching s_YYMMDD_HHMM_xxxx."""
        sid = generate_session_id(tmp_path)
        assert sid.startswith("s_")
        assert len(sid) >= 14
        # Format: s_YYMMDD_HhMM_xxxx
        parts = sid.split("_")
        assert len(parts) >= 4
        assert len(parts[1]) == 6  # YYMMDD
        assert len(parts[2]) == 4  # HHMM

    def test_generates_unique_ids(self, tmp_path):
        """generate_session_id() returns unique IDs."""
        ids = {generate_session_id(tmp_path) for _ in range(10)}
        assert len(ids) == 10

    def test_avoids_existing_dirs(self, tmp_path):
        """generate_session_id() does not return an ID that already exists."""
        # Create a session directory manually
        sid = generate_session_id(tmp_path)
        (tmp_path / ".emrg" / "sessions" / sid).mkdir(parents=True, exist_ok=True)

        # Next call should produce a different ID
        new_sid = generate_session_id(tmp_path)
        assert new_sid != sid


# ── A session file that is not a regular file ────────────────────────────
#
# The reads below are bounded by `tests.bounded_read.within`, the one deadline this
# suite keeps (issue #2091): a reader that opens its subject without asking its kind
# cannot be bounded by `try`/`except` — a FIFO blocks at the *open* and raises nothing
# — so the bound is what makes a regression *fail* instead of wedging the run.


class TestSessionFilesAskTheKindBeforeOpening:
    """A session file of a non-regular kind is answered, not opened (issue #2085).

    Every file `Session` opens lives in `<cwd>/.emrg/sessions/<id>/`, which is inside the
    agent the agent works in — the workspace fence grants the agent root — so a
    `mkfifo` there is the agent's own doing. Measured 2026-10-11 (`cyc20261011-071202`) on
    master `3386f239`: `load`, `title`, `_read_history` and `append_message` each **did not
    return** within 15 s against a pipe at `meta.json`/`history.jsonl`, where the same
    four calls against regular files returned immediately.

    Each test asks for the answer its call site already gives the kind *one over* — a
    directory at the same path raises ``IsADirectoryError`` — so the pipe must not answer
    differently.
    """

    @staticmethod
    def _session_dir(root: Path, sid: str = "s1") -> Path:
        d = root / ".emrg" / "sessions" / sid
        d.mkdir(parents=True, exist_ok=True)
        return d

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_a_fifo_meta_does_not_wedge_load(self, tmp_path):
        """`Session.load` refuses the pipe instead of waiting at the open for a writer."""
        os.mkfifo(self._session_dir(tmp_path) / "meta.json")
        with pytest.raises(NotARegularFile) as excinfo:
            within(DEADLINE_SECONDS, lambda: Session.load("s1", tmp_path))
        assert "a FIFO" in str(excinfo.value), str(excinfo.value)

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_a_fifo_history_does_not_wedge_read_history(self, tmp_path):
        """The reader seven daemon sites call through returns by refusing, not by waiting."""
        os.mkfifo(self._session_dir(tmp_path) / "history.jsonl")
        session = Session("s1", tmp_path)
        with pytest.raises(NotARegularFile):
            within(DEADLINE_SECONDS, session._read_history)

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_a_fifo_history_does_not_wedge_append_message(self, tmp_path):
        """The write path too — `append_message` runs on every message the daemon keeps."""
        os.mkfifo(self._session_dir(tmp_path) / "history.jsonl")
        session = Session("s1", tmp_path)
        with pytest.raises(NotARegularFile):
            within(
                DEADLINE_SECONDS,
                lambda: session.append_message({"type": "message", "role": "user", "content": "hi"}),
            )
        # The refusal happened *before* the open, so nothing was half-written.
        assert not (self._session_dir(tmp_path) / "history.jsonl").is_file()

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_a_fifo_meta_still_answers_a_title_with_the_session_id(self, tmp_path):
        """`title` degrades the way it already degrades for a directory: the session id.

        Refusing here would turn one odd file into a failed listing, and this property's
        own `except (OSError, …)` is the statement of what a meta it cannot read means.
        """
        os.mkfifo(self._session_dir(tmp_path) / "meta.json")
        session = Session("s1", tmp_path)
        assert within(DEADLINE_SECONDS, lambda: session.title) == "s1"

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_list_sessions_skips_the_pipe_and_keeps_the_rest(self, tmp_path):
        """Both halves: the listing returns, and the sessions beside the pipe survive.

        A guard that raised out of the walk would pass "returns" while losing every
        session in the directory — the same loss the hang caused one step earlier.
        """
        real = self._session_dir(tmp_path, "s_real")
        (real / "meta.json").write_text(
            json.dumps({"session_id": "s_real", "created_at": "2026-01-01T00:00:00"}),
            encoding="utf-8",
        )
        os.mkfifo(self._session_dir(tmp_path, "s_wedged") / "meta.json")
        rows = within(DEADLINE_SECONDS, lambda: Session.list_sessions(tmp_path))
        assert [r["session_id"] for r in rows] == ["s_real"], rows

    def test_the_control_with_regular_files(self, tmp_path):
        """Same fixture, regular files: every one of those calls answers as it always did.

        Without this the suite would not tell the kind check from a guard that refuses
        everything.
        """
        session = Session.create_with_id("s1", tmp_path)
        session.append_message({"type": "message", "role": "user", "content": "hi"})
        assert session.title == "s1"
        assert [r["content"] for r in session._read_history()] == ["hi"]
        assert Session.load("s1", tmp_path).message_count == 1
        assert [r["session_id"] for r in Session.list_sessions(tmp_path)] == ["s1"]


class TestInputHistory:
    """The prompts the host typed, kept per session by the daemon (issue #2349).

    Recall used to be a list inside the client process: one list for every session the
    client opened, gone when it exited, and unavailable to the other client. A session
    store is what gives it the three properties the client cannot — per session, durable,
    shared — and it is deliberately **not** `history.jsonl`, because that file also holds
    the per-turn `context` record and one `summary` per compaction, both of which reach the
    model as user messages although nobody typed them.
    """

    def _session(self, tmp_path, name="s1"):
        return Session(name, tmp_path)

    def test_a_prompt_is_recorded_and_read_back(self, tmp_path):
        session = self._session(tmp_path)

        session.append_input_history("fix the flaky test")

        records = session.read_input_history()
        assert [r["text"] for r in records] == ["fix the flaky test"]
        assert records[0]["timestamp"], "a record carries when it was typed"

    def test_the_order_is_the_order_they_were_typed_and_recall_walks_it_backwards(self, tmp_path):
        session = self._session(tmp_path)
        for text in ("first", "second", "third"):
            session.append_input_history(text)

        assert [r["text"] for r in session.read_input_history()] == ["first", "second", "third"]

    def test_consecutive_identical_prompts_collapse(self, tmp_path):
        """Pressing up three times should reach the third *distinct* prompt.

        The collapse is consecutive, not global: a prompt repeated after something else is
        two entries, because that is two places in the conversation the host may want to
        return to.
        """
        session = self._session(tmp_path)
        for text in ("run the tests", "run the tests", "run the tests", "and again", "run the tests"):
            session.append_input_history(text)

        assert [r["text"] for r in session.read_input_history()] == [
            "run the tests",
            "and again",
            "run the tests",
        ]

    def test_an_empty_prompt_is_not_an_entry(self, tmp_path):
        """A submit that carried no text is not something the host can recall."""
        session = self._session(tmp_path)

        session.append_input_history("   ")
        session.append_input_history("")

        assert session.read_input_history() == []

    def test_the_file_is_capped_oldest_first(self, tmp_path):
        """A long-lived session's recall cost stays flat: the cap drops from the old end."""
        from emrg.session import _INPUT_HISTORY_MAX

        session = self._session(tmp_path)
        for i in range(_INPUT_HISTORY_MAX + 5):
            session.append_input_history(f"prompt {i}")

        texts = [r["text"] for r in session.read_input_history()]
        assert len(texts) == _INPUT_HISTORY_MAX
        assert texts[-1] == f"prompt {_INPUT_HISTORY_MAX + 4}", "the newest is kept"
        assert texts[0] == "prompt 5", "the oldest five were dropped, and no more"

    def test_it_is_its_own_file_so_a_rewind_or_a_compaction_cannot_take_it(self, tmp_path):
        """The separation from `history.jsonl` is the design, so it is measured.

        `rewind` truncates the conversation and `compact` rewrites it into a summary; the
        text the host typed is exactly what they want back after either. And a `context`
        record — the injected clock, which also reaches the model as a user message — must
        never be recallable, which it cannot be if it never enters this file.
        """
        session = self._session(tmp_path)
        session.append_input_history("the prompt I want back")
        session.append_message({"type": "message", "role": "user", "content": "the prompt I want back"})
        session.append_message({"type": "context", "role": "user", "content": "[context] 2026-10-18T15:00"})
        # what compact does: rewrite history into one summary record
        session._history_path.write_text(
            json.dumps({"type": "summary", "content": "a compacted conversation"}) + "\n",
            encoding="utf-8",
        )

        assert [r["text"] for r in session.read_input_history()] == ["the prompt I want back"]
        assert "[context]" not in session._input_history_path().read_text(encoding="utf-8")

    def test_a_corrupt_line_is_skipped_rather_than_losing_the_rest(self, tmp_path):
        """The ledger is appended to by a running daemon; a half-written tail is not
        evidence that the other entries are absent."""
        session = self._session(tmp_path)
        session.append_input_history("kept")
        path = session._input_history_path()
        path.write_text(path.read_text(encoding="utf-8") + '{not json\n', encoding="utf-8")

        assert [r["text"] for r in session.read_input_history()] == ["kept"]

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this platform has no FIFOs")
    def test_a_fifo_input_history_does_not_wedge_the_write(self, tmp_path):
        """The same rule every other file in this directory keeps: ask the kind first.

        Both ends are guarded — the appender reads the file before it rewrites it, so the
        read is the first open and would block there without the check.
        """
        # The directory has to exist before the pipe can be planted in it, and creating
        # the Session first would be the very call under test: make the tree by hand.
        self._session_dir(tmp_path).mkdir(parents=True)
        os.mkfifo(self._session_dir(tmp_path) / "input_history.jsonl")
        session = Session("s1", tmp_path)
        with pytest.raises(NotARegularFile):
            within(DEADLINE_SECONDS, lambda: session.append_input_history("hi"))

    def test_a_transient_holder_on_the_destination_does_not_lose_the_save(
        self, tmp_path, monkeypatch, caplog
    ):
        """Windows refuses the rename while anything holds the destination open (#2900).

        `os.replace` is atomic and opens nothing, which is why this save uses it — but on
        Windows it also raises `WinError 5` when a second handle is open on the destination
        at that instant, and preventing that is not in the caller's hands. Retried within a
        bound, the write lands; the retry is **reported**, because a silent one would hide
        the day the bound stops being enough.

        Nothing here runs a real Windows failure: the first rename is made to fail in
        process, so the arm measures this code rather than the host it happens to run on.
        """
        session = self._session(tmp_path)
        real_replace = os.replace
        attempts = []

        def held_once_then_released(src, dst, *args, **kwargs):
            attempts.append((str(src), str(dst)))
            if len(attempts) == 1:
                raise PermissionError(13, "The process cannot access the file", str(dst))
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", held_once_then_released)
        with caplog.at_level(logging.WARNING, logger="emrg.session"):
            session.append_input_history("the prompt that would have been lost")

        assert len(attempts) == 2, "the rename was tried again rather than abandoned"
        assert [r["text"] for r in session.read_input_history()] == [
            "the prompt that would have been lost"
        ], "the save landed"
        assert "retried rename" in caplog.text, "a retry is reported, not silent"

    def test_a_holder_that_never_lets_go_fails_on_the_rename_not_on_the_content(
        self, tmp_path, monkeypatch
    ):
        """The bound is real: with the window at zero the same call fails, on the rename.

        Asserting on the error is what keeps this a reverse arm — a test that only read the
        file back would pass for a save that failed for some other reason. What a read then
        returns is still the previous content, which is the lost write the issue reports: the
        cap was not applied and nothing said so.
        """
        from emrg import session as session_module

        session = self._session(tmp_path)
        session.append_input_history("what was there before")

        def never(src, dst, *args, **kwargs):
            raise PermissionError(13, "The process cannot access the file", str(dst))

        monkeypatch.setattr(session_module, "_INPUT_HISTORY_REPLACE_BUDGET_SECONDS", 0.0)
        monkeypatch.setattr(os, "replace", never)

        with pytest.raises(PermissionError) as caught:
            session.append_input_history("never lands")

        message = str(caught.value)
        assert str(session._input_history_path()) in message, "the error names the destination"
        assert "could not replace" in message, "and the operation that failed"
        assert [r["text"] for r in session.read_input_history()] == ["what was there before"]

    def _session_dir(self, tmp_path, name="s1"):
        return tmp_path / ".emrg" / "sessions" / name


# Which generations a session already holds, and which two must remain afterwards.
# The numbering is the one the code writes — `llm.jsonl.1` is the newest backup —
# and the last two rows are the states a count-up sweep read wrongly.
ROTATION_STARTING_STATES = [
    ((), {1: "live"}),
    ((1,), {1: "live", 2: "old-1"}),
    ((1, 2), {1: "live", 2: "old-1"}),
    ((1, 2, 3), {1: "live", 2: "old-1"}),
    ((1, 2, 3, 4, 5), {1: "live", 2: "old-1"}),
    ((1, 2, 4), {1: "live", 2: "old-1"}),
    ((1, 3), {1: "live", 2: "old-1"}),
]


@pytest.mark.parametrize("backups, expected", ROTATION_STARTING_STATES)
def test_the_rotation_keeps_the_newest_backups_whatever_the_starting_state(
    tmp_path, monkeypatch, backups, expected
):
    """The survivors are named, because a count cannot tell "wrong two" from "one too many".

    Each backup's first line names the generation that wrote it, so this asserts which
    generations remain rather than how many files there are — the two readings that come
    apart when a shift keeps the oldest instead of the newest.

    The row carrying a gap past the count (`live .1 .2 .4`, with no `.3`) is the one a
    sweep that stopped at the first absent name read wrongly: `.4` survived and the set
    never came back to the two generations the count declares, so that row fails against
    such a sweep while the other six pass. A gap *below* the count is not the same case —
    `.2` is overwritten by the shift whatever was there — and `live .1 .3` is carried to
    say so, since it passes either way.
    """
    monkeypatch.setattr("emrg.session._LLM_LOG_MAX_BYTES", 64)

    session = Session("s1", tmp_path)
    live = session._llm_path
    live.write_text("live\n" + "x" * 80, encoding="utf-8")
    for generation in backups:
        Path(str(live) + f".{generation}").write_text(
            f"old-{generation}\n" + "x" * 80, encoding="utf-8"
        )

    session._rotate_llm_log()

    survivors = {}
    for entry in sorted(live.parent.iterdir()):
        if not entry.name.startswith(live.name + "."):
            continue
        survivors[entry.name] = entry.read_text(encoding="utf-8").splitlines()[0]

    assert survivors == {
        f"{live.name}.{number}": generation
        for number, generation in expected.items()
    }


class TestAUserMessageCarriesTheTimeItWasTyped:
    """The host's own words reach a model stamped with the moment it typed them.

    A conversation runs for days and the model reads its whole history each round, so
    without the stamp a message typed yesterday reads as if it had just been said. The
    record keeps its own text — the client's bubble is what the host typed.
    """

    def test_the_model_reads_the_instant_before_the_text(self):
        records = [{
            "type": "message", "role": "user", "content": "把那个按钮改成蓝色",
            "timestamp": "2026-12-25T18:04:37.123456",
        }]

        assert records_to_messages(records) == [{
            "role": "user", "content": "[2026-12-25 18:04] 把那个按钮改成蓝色",
        }]

    def test_the_record_keeps_its_own_text(self):
        record = {
            "type": "message", "role": "user", "content": "把那个按钮改成蓝色",
            "timestamp": "2026-12-25T18:04:37.123456",
        }

        records_to_messages([record])

        assert record["content"] == "把那个按钮改成蓝色"

    def test_an_assistant_message_is_not_stamped(self):
        records = [{
            "type": "message", "role": "assistant", "content": "改好了",
            "timestamp": "2026-12-25T18:05:00",
        }]

        assert records_to_messages(records) == [{"role": "assistant", "content": "改好了"}]

    def test_a_delivered_message_keeps_the_line_it_arrived_with(self):
        """Another conversation's letter already names its own two times."""
        delivered = (
            f"{DELIVERED_MARKER} — a different conversation, which cannot see this one\n"
            "sender : s_src\n"
            "sent : 2026-12-25 20:00, now 2026-12-25 20:00\n"
            "body:\n\nhello"
        )
        records = [{
            "type": "message", "role": "user", "content": delivered,
            "timestamp": "2026-12-25T20:00:01",
        }]

        assert records_to_messages(records) == [{"role": "user", "content": delivered}]

    def test_a_record_with_no_readable_timestamp_is_left_alone(self):
        for timestamp in (None, "", "not a time"):
            records = [{"type": "message", "role": "user", "content": "hello"}]
            if timestamp is not None:
                records[0]["timestamp"] = timestamp

            assert records_to_messages(records) == [{"role": "user", "content": "hello"}], (
                f"a stamp was invented from {timestamp!r}"
            )

    def test_an_empty_user_message_is_not_turned_into_a_timestamp(self):
        records = [{
            "type": "message", "role": "user", "content": "",
            "timestamp": "2026-12-25T18:04:37",
        }]

        assert records_to_messages(records) == [{"role": "user", "content": ""}]
