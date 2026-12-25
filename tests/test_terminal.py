"""Session terminals — the daemon owns the pty, a window only watches it.

Design: `docs/20261225-终端.html`. Everything here is driven through the real dispatch
(`_process_message`), on one event loop for the whole scenario: a terminal's sender
coroutine and its reader thread live on that loop, so a scenario has to stay inside one
`asyncio.run`.

No daemon is started, stopped or restarted: the server object is built in-process and the
client is a stand-in that records the frames it is sent.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from pathlib import Path

import pytest

from emrg.config import LlmConfig
from emrg.server import terminal as terminal_mod
from emrg.server.daemon import EmrgServer

#: The POSIX pty path is what these tests exercise. The Windows backend (pywinpty/ConPTY)
#: is written but cannot be measured on this machine, so the spawning tests skip there
#: rather than pretend; the buffer and title rules are pure and run everywhere.
requires_posix_pty = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the PTY backend on win32 is pywinpty, not measured here; the POSIX pty path is",
)


class _Sock:
    """A client connection: `send` is all the daemon touches on a subscriber."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send(self, data) -> None:
        text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
        self.frames.append(json.loads(text))

    async def close(self) -> None:
        return None

    def of(self, kind: str) -> list[dict]:
        return [f for f in self.frames if f.get("type") == kind]

    def output(self, terminal_id: str | None = None) -> bytes:
        chunks = [
            base64.b64decode(f["data"])
            for f in self.of("terminal_output")
            if terminal_id is None or f.get("terminal_id") == terminal_id
        ]
        return b"".join(chunks)


_SERVERS: list[EmrgServer] = []


@pytest.fixture(autouse=True)
def _no_leftover_shells():
    """Every pty a test opened is killed here — after the loop closed, by process group."""
    yield
    for server in _SERVERS:
        try:
            server._terminals.shutdown()
        except Exception:  # noqa: BLE001 — cleanup must not hide the test's own failure
            pass
    _SERVERS.clear()


def _make_server(tmp_path: Path, monkeypatch, cwd: str | None = None) -> EmrgServer:
    """A server whose agent log is in `tmp_path` and whose session cwd is `tmp_path`.

    `_canonical_session_cwd` reads the host's own sessions index; pinning it keeps every
    test's directory inside the tmp tree and lets a test say "the index cannot place this
    session" by passing None.
    """
    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    _SERVERS.append(server)
    server._agents_log = tmp_path / "agents.yml"
    monkeypatch.setattr(
        server, "_canonical_session_cwd", lambda sid: cwd if cwd is not None else str(tmp_path)
    )
    return server


async def _say(server: EmrgServer, sock: _Sock, msg: dict) -> list[dict]:
    """One message through the real dispatch; the frames it produced from here on."""
    before = len(sock.frames)
    await server._process_message(msg, sock)
    return sock.frames[before:]


async def _wait_for(predicate, timeout: float = 8.0) -> None:
    """Poll until the predicate holds — output arrives from a thread, not on a schedule."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for the terminal to answer")


async def _open(server, sock, session_id: str, **extra) -> dict:
    frames = await _say(
        server,
        sock,
        {"type": "terminal_open", "session_id": session_id, "cols": 80, "rows": 24, **extra},
    )
    assert frames, "terminal_open produced no frame at all"
    return frames[-1]


async def _feed(server, sock, session_id: str, terminal_id: str, text: str) -> None:
    await _say(
        server,
        sock,
        {
            "type": "terminal_input",
            "session_id": session_id,
            "terminal_id": terminal_id,
            "data": base64.b64encode(text.encode()).decode(),
        },
    )


# ── listing ───────────────────────────────────────────────────────────────


def test_terminal_list_starts_empty_and_answers_under_the_reply_name(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        frames = await _say(server, sock, {"type": "terminal_list", "session_id": "s1"})
        return frames

    frames = asyncio.run(_go())
    assert len(frames) == 1, frames
    assert frames[0] == {"type": "terminal_list_result", "session_id": "s1", "terminals": []}


def test_an_error_frame_carries_the_reply_name_and_not_the_command_name(tmp_path, monkeypatch):
    """`_resolvePending` pairs by reply name; a command name would never be claimed."""

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        out = await _say(server, sock, {"type": "terminal_list"})
        opened = await _say(
            server,
            sock,
            {
                "type": "terminal_open",
                "session_id": "s1",
                "cols": 80,
                "rows": 24,
                "cwd": str(tmp_path / "nowhere"),
            },
        )
        return out[0], opened

    listed, opened = asyncio.run(_go())
    assert listed["type"] == "terminal_list_result" and "error" in listed, listed
    assert [f["type"] for f in opened] == ["terminal_opened"], opened
    assert "error" in opened[0], opened[0]


def test_the_daemon_names_every_terminal_reply_in_one_table():
    """The other end of this table is `RESPONSE_TYPES` in `emrg/gui/daemon_client.js`."""
    assert terminal_mod.REPLY_TYPES == {
        "terminal_list": "terminal_list_result",
        "terminal_open": "terminal_opened",
        "terminal_attach": "terminal_attached",
        "terminal_rename": "terminal_renamed",
        "terminal_close": "terminal_closed",
    }
    assert terminal_mod.COMMAND_TYPES == frozenset(terminal_mod.REPLY_TYPES) | {
        "terminal_input",
        "terminal_resize",
    }


# ── where a terminal starts, and with which shell ─────────────────────────


@requires_posix_pty
def test_open_refuses_a_session_the_index_cannot_place(tmp_path, monkeypatch):
    """No directory known ⇒ no terminal, never one in a guessed directory."""

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        monkeypatch.setattr(server, "_canonical_session_cwd", lambda sid: None)
        sock = _Sock()
        frames = await _say(
            server, sock, {"type": "terminal_open", "session_id": "s1", "cols": 80, "rows": 24}
        )
        return frames, server._terminals.count("s1")

    frames, count = asyncio.run(_go())
    assert "error" in frames[-1], frames
    assert count == 0, "a refused open must not leave a terminal behind"


@requires_posix_pty
def test_open_takes_a_directory_a_files_parent_and_refuses_the_rest(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        directory = tmp_path / "work"
        directory.mkdir()
        a_file = directory / "notes.txt"
        a_file.write_text("x", encoding="utf-8")

        on_dir = await _open(server, sock, "s1", cwd=str(directory))
        on_file = await _open(server, sock, "s1", cwd=str(a_file))
        missing = await _open(server, sock, "s1", cwd=str(tmp_path / "nope"))
        relative = await _open(server, sock, "s1", cwd="work")
        return on_dir, on_file, missing, relative

    on_dir, on_file, missing, relative = asyncio.run(_go())
    assert on_dir.get("cwd") == str(tmp_path / "work"), on_dir
    assert on_file.get("cwd") == str(tmp_path / "work"), (
        f"a file's terminal starts in its parent directory — {on_file}"
    )
    assert "error" in missing, missing
    assert "error" in relative, relative


@requires_posix_pty
def test_a_terminal_starts_a_login_shell_with_the_two_colour_variables(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opened = await _open(server, sock, "s1")
        await _feed(
            server,
            sock,
            "s1",
            opened["terminal_id"],
            'printf "TERM=%s COLORTERM=%s\\n" "$TERM" "$COLORTERM"\n',
        )
        await _wait_for(lambda: b"COLORTERM=truecolor" in sock.output(opened["terminal_id"]))
        return opened, sock.output(opened["terminal_id"])

    opened, out = asyncio.run(_go())
    assert os.path.isabs(opened["shell"]), opened
    assert b"TERM=xterm-256color" in out, out[-400:]
    assert b"COLORTERM=truecolor" in out, out[-400:]


# ── opening, naming, the cap ──────────────────────────────────────────────


@requires_posix_pty
def test_the_title_is_the_smallest_number_this_session_is_not_using(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        first = await _open(server, sock, "s1")
        second = await _open(server, sock, "s1")
        await _say(
            server,
            sock,
            {"type": "terminal_rename", "session_id": "s1", "terminal_id": first["terminal_id"], "title": "build"},
        )
        third = await _open(server, sock, "s1")
        return first, second, third

    first, second, third = asyncio.run(_go())
    assert (first["title"], second["title"]) == ("1", "2"), (first, second)
    assert third["title"] == "1", (
        f"1 was renamed away, so the smallest free number is 1 again — {third}"
    )


@requires_posix_pty
def test_the_ninth_terminal_in_one_session_is_refused(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        for _ in range(terminal_mod.MAX_TERMINALS_PER_SESSION):
            opened = await _open(server, sock, "s1")
            assert "error" not in opened, opened
        ninth = await _open(server, sock, "s1")
        return ninth, server._terminals.count("s1")

    ninth, count = asyncio.run(_go())
    assert "error" in ninth and "close one" in ninth["error"], ninth
    assert count == terminal_mod.MAX_TERMINALS_PER_SESSION


@requires_posix_pty
def test_an_exited_terminal_stays_listed_and_still_takes_a_slot(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opened = await _open(server, sock, "s1")
        await _feed(server, sock, "s1", opened["terminal_id"], "exit 7\n")
        await _wait_for(lambda: bool(sock.of("terminal_exit")))
        listed = await _say(server, sock, {"type": "terminal_list", "session_id": "s1"})
        return opened, sock.of("terminal_exit")[0], listed[-1]

    opened, exited, listed = asyncio.run(_go())
    assert exited["code"] == 7, exited
    row = listed["terminals"][0]
    assert row["terminal_id"] == opened["terminal_id"]
    assert row["alive"] is False and row["exit_code"] == 7, row


# ── output, attach, replay ────────────────────────────────────────────────


@requires_posix_pty
def test_what_the_shell_prints_reaches_the_opener_as_base64_chunks(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opened = await _open(server, sock, "s1")
        await _feed(server, sock, "s1", opened["terminal_id"], "echo terminal-says-hello\n")
        await _wait_for(lambda: b"terminal-says-hello" in sock.output(opened["terminal_id"]))
        return opened, sock.of("terminal_output")

    opened, frames = asyncio.run(_go())
    assert frames, "no output frame arrived"
    for frame in frames:
        assert frame["session_id"] == "s1" and frame["terminal_id"] == opened["terminal_id"]
        assert isinstance(base64.b64decode(frame["data"]), bytes)


@requires_posix_pty
def test_attach_replays_the_buffer_to_a_window_that_was_not_there(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        first = _Sock()
        opened = await _open(server, first, "s1")
        await _feed(server, first, "s1", opened["terminal_id"], "echo before-you-came\n")
        await _wait_for(lambda: b"before-you-came" in first.output(opened["terminal_id"]))
        second = _Sock()
        frames = await _say(
            server,
            second,
            {"type": "terminal_attach", "session_id": "s1", "terminal_id": opened["terminal_id"]},
        )
        # And the newcomer watches from here on, too.
        await _feed(server, first, "s1", opened["terminal_id"], "echo after-you-came\n")
        await _wait_for(lambda: b"after-you-came" in second.output(opened["terminal_id"]))
        return frames[-1]

    attached = asyncio.run(_go())
    assert attached["type"] == "terminal_attached", attached
    assert attached["alive"] is True and attached["exit_code"] is None, attached
    replay = base64.b64decode(attached["replay"])
    assert b"before-you-came" in replay, replay[-400:]
    assert attached["title"] == "1" and attached["cols"] == 80 and attached["rows"] == 24


@requires_posix_pty
def test_attach_to_a_terminal_that_is_not_there_is_an_error_frame(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        return await _say(
            server,
            sock,
            {"type": "terminal_attach", "session_id": "s1", "terminal_id": "t999"},
        )

    frames = asyncio.run(_go())
    assert frames[0]["type"] == "terminal_attached" and "error" in frames[0], frames


@requires_posix_pty
def test_input_and_resize_for_an_unknown_terminal_send_nothing(tmp_path, monkeypatch):
    """These two have no reply, so a refusal is silence rather than a frame nobody awaits."""

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        out = await _say(
            server,
            sock,
            {
                "type": "terminal_input",
                "session_id": "s1",
                "terminal_id": "t404",
                "data": base64.b64encode(b"ls\n").decode(),
            },
        )
        resized = await _say(
            server,
            sock,
            {"type": "terminal_resize", "session_id": "s1", "terminal_id": "t404", "cols": 100, "rows": 40},
        )
        return out, resized

    out, resized = asyncio.run(_go())
    assert out == [] and resized == [], (out, resized)


@requires_posix_pty
def test_resize_updates_the_size_the_list_reports(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opened = await _open(server, sock, "s1")
        await _say(
            server,
            sock,
            {
                "type": "terminal_resize",
                "session_id": "s1",
                "terminal_id": opened["terminal_id"],
                "cols": 132,
                "rows": 43,
            },
        )
        listed = await _say(server, sock, {"type": "terminal_list", "session_id": "s1"})
        return listed[-1]["terminals"][0]

    row = asyncio.run(_go())
    assert (row["cols"], row["rows"]) == (132, 43), row


# ── rename and close reach every watcher ──────────────────────────────────


@requires_posix_pty
def test_rename_reaches_every_watcher_and_is_capped_at_sixty_four_chars(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        one, two = _Sock(), _Sock()
        opened = await _open(server, one, "s1")
        await _say(server, two, {"type": "terminal_attach", "session_id": "s1", "terminal_id": opened["terminal_id"]})
        await _say(
            server,
            one,
            {"type": "terminal_rename", "session_id": "s1", "terminal_id": opened["terminal_id"], "title": "build " + "x" * 100},
        )
        renamed_one = one.of("terminal_renamed")
        renamed_two = two.of("terminal_renamed")
        empty = await _say(
            server,
            one,
            {"type": "terminal_rename", "session_id": "s1", "terminal_id": opened["terminal_id"], "title": "   "},
        )
        return renamed_one, renamed_two, empty

    one, two, empty = asyncio.run(_go())
    assert one and two, (one, two)
    assert len(one[-1]["title"]) == terminal_mod.TITLE_MAX, one[-1]
    assert two[-1] == one[-1], "the other window sees the same rename"
    assert empty and "error" in empty[-1], empty


@requires_posix_pty
def test_closing_a_live_terminal_tells_every_watcher_and_removes_it(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        one, two = _Sock(), _Sock()
        opened = await _open(server, one, "s1")
        await _say(server, two, {"type": "terminal_attach", "session_id": "s1", "terminal_id": opened["terminal_id"]})
        await _say(server, one, {"type": "terminal_close", "session_id": "s1", "terminal_id": opened["terminal_id"]})
        listed = await _say(server, one, {"type": "terminal_list", "session_id": "s1"})
        return one, two, listed[-1]

    one, two, listed = asyncio.run(_go())
    for sock in (one, two):
        kinds = [f["type"] for f in sock.frames]
        assert "terminal_exit" in kinds and "terminal_closed" in kinds, (kinds, sock.frames)
    assert listed["terminals"] == [], listed


@requires_posix_pty
def test_closing_a_terminal_that_already_exited_sends_no_second_exit(tmp_path, monkeypatch):
    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opened = await _open(server, sock, "s1")
        await _feed(server, sock, "s1", opened["terminal_id"], "exit 4\n")
        await _wait_for(lambda: bool(sock.of("terminal_exit")))
        await _say(server, sock, {"type": "terminal_close", "session_id": "s1", "terminal_id": opened["terminal_id"]})
        return sock

    sock = asyncio.run(_go())
    assert len(sock.of("terminal_exit")) == 1, sock.of("terminal_exit")
    assert len(sock.of("terminal_closed")) == 1, sock.of("terminal_closed")


@requires_posix_pty
def test_a_connection_that_went_away_stops_receiving_output(tmp_path, monkeypatch):
    """The daemon's disconnect tail calls this; without it every terminal sends forever."""

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        one = _Sock()
        opened = await _open(server, one, "s1")
        server._terminals.unsubscribe(one)
        before = len(one.frames)
        await _feed(server, one, "s1", opened["terminal_id"], "echo after-the-hangup\n")
        await asyncio.sleep(0.6)
        listed = await _say(server, one, {"type": "terminal_list", "session_id": "s1"})
        # The pty itself is untouched: the terminal is still listed and still running.
        return one.frames[before:], listed[-1]

    late, listed = asyncio.run(_go())
    assert not [f for f in late if f["type"] == "terminal_output"], late
    assert listed["terminals"] and listed["terminals"][0]["alive"] is True, listed


# ── the session going away takes its terminals ────────────────────────────


@requires_posix_pty
def test_deleting_a_session_closes_every_terminal_it_had(tmp_path, monkeypatch):
    from emrg.session import Session

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sid = "sess-about-to-go"
        Session.create_with_id(sid, tmp_path)
        sock = _Sock()
        opened = await _open(server, sock, sid)
        await _say(server, sock, {"type": "delete_session", "session_id": sid, "cwd": str(tmp_path)})
        return opened, sock, server._terminals.count(sid)

    opened, sock, count = asyncio.run(_go())
    kinds = [f["type"] for f in sock.frames if f.get("terminal_id") == opened["terminal_id"]]
    assert "terminal_exit" in kinds and "terminal_closed" in kinds, sock.frames
    assert count == 0, "a deleted session's terminals leave the table with it"


# ── pure rules ────────────────────────────────────────────────────────────


def test_the_buffer_keeps_the_last_page_and_starts_at_a_line():
    """Over 128 KiB the head goes up to the next newline, never mid-line."""
    buffer = bytearray()
    line = b"x" * 99 + b"\n"
    for _ in range(2000):
        buffer.extend(line)
        terminal_mod._trim_buffer(buffer)
    assert len(buffer) <= terminal_mod.BUFFER_LIMIT
    assert buffer[:100] == line, "the surviving page starts at a complete line"


def test_the_buffer_cuts_a_page_with_no_newline_in_it_at_the_limit():
    buffer = bytearray(b"y" * (terminal_mod.BUFFER_LIMIT + 500))
    terminal_mod._trim_buffer(buffer)
    assert len(buffer) == terminal_mod.BUFFER_LIMIT


@requires_posix_pty
def test_the_windows_shell_names_are_refused_on_this_platform(tmp_path, monkeypatch):
    """On POSIX the shell comes from $SHELL; a client's `shell` is not what starts it."""

    async def _go():
        server = _make_server(tmp_path, monkeypatch)
        sock = _Sock()
        opener = await _open(server, sock, "s1", shell="cmd")
        return opener

    opened = asyncio.run(_go())
    assert "error" not in opened, opened
    assert opened["shell"] == terminal_mod.default_shell()
