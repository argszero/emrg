"""The TUI's half of the configuration login: what each frame prints, and when to ask again.

A machine that has not logged in cannot run a task at all — the daemon answers
``unconfigured: …`` — so these lines are the whole distance between a fresh install and a
terminal that works. The text lives in ``emrg/client/login_flow.py`` rather than inside
``app.py``'s 3,000-line nested handlers, which is what makes it reachable from a test at all
(the same reason ``emrg/client/python_tui`` is a package).

What is pinned here is the contract the four daemon frames carry, not the wording:
a refusal names what went wrong instead of "failed", a ``pending`` answer prints nothing
(one silence per poll is not news), a ``slow_down`` answer waits longer by the step the
protocol names, and an answer that ends the wait returns ``None`` so the client's loop stops
asking a dead code. A wording change that keeps those properties should not redden this file.
"""

from __future__ import annotations

import pytest

from emrg.client import login_flow


def test_device_lines_show_the_code_and_where_to_type_it():
    lines = login_flow.device_lines(
        {
            "ok": True,
            "device_code": "dev-123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://example.test/device",
            "expires_in": 900,
            "interval": 5,
        }
    )
    joined = "\n".join(lines)
    assert "ABCD-1234" in joined
    assert "https://example.test/device" in joined
    # 有效期要按分钟说出来，否则那串 900 只有读源码的人懂。
    assert "15" in joined


def test_device_lines_name_a_service_with_no_github_client_instead_of_failing_flatly():
    lines = login_flow.device_lines({"ok": False, "kind": "not_enabled"})
    joined = "\n".join(lines).lower()
    assert "github" in joined
    # 这一种是运维的问题，不是宿主操作错了，所以它不能读成"登录失败，再试一次"。
    assert "not enabled" in joined


def test_device_lines_separate_a_missing_endpoint_from_a_disabled_login():
    """404 与「没配 GitHub 应用」是两句不同的话：一个地址错或无此半，一个运营方没开。

    合成一句会让宿主对着一个不可能成功的按钮反复点。
    """
    lines = login_flow.device_lines({"ok": False, "kind": "not_offered"})
    joined = "\n".join(lines).lower()
    assert "no login endpoint" in joined
    assert login_flow.device_lines({"ok": False, "kind": "not_offered"}) != (
        login_flow.device_lines({"ok": False, "kind": "not_enabled"})
    )


def test_device_lines_refuse_a_login_the_service_answered_without_a_code():
    lines = login_flow.device_lines({"ok": True})
    assert any("try again" in line.lower() for line in lines)


@pytest.mark.parametrize(
    "frame,expected",
    [
        ({"ok": False, "kind": "pending", "retry_after": 7}, 7.0),
        ({"ok": False, "kind": "pending"}, login_flow.DEFAULT_INTERVAL),
        (
            {"ok": False, "kind": "slow_down", "retry_after": 7},
            7.0 + login_flow.SLOW_DOWN_STEP,
        ),
        ({"ok": True, "login": "argszero"}, None),
        ({"ok": False, "kind": "expired"}, None),
        ({"ok": False, "kind": "unauthorized"}, None),
        ({}, None),
    ],
)
def test_poll_delay_says_how_long_to_wait_or_that_asking_again_is_pointless(frame, expected):
    assert login_flow.poll_delay(frame) == expected


def test_poll_delay_ignores_a_retry_after_that_is_not_a_number():
    assert login_flow.poll_delay({"ok": False, "kind": "pending", "retry_after": "soon"}) == (
        login_flow.DEFAULT_INTERVAL
    )
    # 一个非正数不是一个间隔：按它排就是立刻再问一次，等于把服务端打满。
    assert login_flow.poll_delay({"ok": False, "kind": "pending", "retry_after": 0}) == (
        login_flow.DEFAULT_INTERVAL
    )


def test_poll_lines_stay_silent_while_the_host_has_not_approved_yet():
    assert login_flow.poll_lines({"ok": False, "kind": "pending"}) == []
    assert (
        login_flow.poll_lines({"ok": False, "kind": "slow_down", "retry_after": 10}) == []
    )


def test_poll_lines_name_the_account_that_just_logged_in():
    lines = login_flow.poll_lines({"ok": True, "login": "argszero"})
    assert len(lines) == 1
    assert "argszero" in lines[0]


def test_poll_lines_point_at_login_again_when_the_code_died():
    expired = " ".join(login_flow.poll_lines({"ok": False, "kind": "expired"}))
    assert "/login" in expired
    unauthorized = " ".join(login_flow.poll_lines({"ok": False, "kind": "unauthorized"}))
    assert "/login" in unauthorized


def test_profile_lines_say_which_command_fixes_the_state_this_machine_is_in():
    not_logged_in = " ".join(login_flow.profile_lines({"ok": True, "logged_in": False}))
    assert "/login" in not_logged_in

    empty_account = " ".join(
        login_flow.profile_lines({"ok": True, "logged_in": True, "profiles": []})
    )
    assert "/profile" in empty_account

    listed = login_flow.profile_lines(
        {
            "ok": True,
            "logged_in": True,
            "active": "work",
            "profiles": [{"name": "work", "rev": 3}, {"name": "home", "rev": 1}],
        }
    )
    # 选中那一个要有记号，否则一列名字看不出这台机器在用哪一份。
    assert " * work" in listed
    assert "   home" in listed

    unpicked = " ".join(
        login_flow.profile_lines(
            {
                "ok": True,
                "logged_in": True,
                "profiles": [{"name": "work", "rev": 3}],
            }
        )
    )
    assert "/profile" in unpicked


def test_switched_line_names_the_profile_or_the_reason():
    assert "work" in login_flow.switched_line({"ok": True, "active": "work"})
    assert "not_found" in login_flow.switched_line({"ok": False, "kind": "not_found"})
    assert login_flow.switched_line({})  # 没有回帧也是一句话，不是空行


@pytest.mark.parametrize(
    "frame,quiet",
    [
        ({"ok": True, "logged_in": True, "active": "work"}, True),
        ({"ok": True, "logged_in": False}, False),
        ({"ok": True, "logged_in": True}, False),
        ({}, True),
        ({"ok": False, "kind": "unreachable"}, True),
    ],
)
def test_gate_hint_speaks_only_when_this_machine_cannot_run_a_task(frame, quiet):
    hint = login_flow.gate_hint(frame)
    if quiet:
        # 配置好的机器开局不该多读一句横幅——那正是这句话只在出事时才说的理由。
        assert hint == ""
    else:
        assert hint
