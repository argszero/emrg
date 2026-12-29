"""The system prompt has a Chinese copy and an English copy, picked by emrg's language setting.

The host asked for the prompt in the language the session runs in, with an instruction that says
which language to think in and which to answer in. These tests pin the two things that claim rests
on: both templates exist and carry the same template variables, and the setting resolves to one of
them (an explicit ``zh`` / ``en``, or the operating system's language when the setting is "follow
the system").
"""

from __future__ import annotations

import re
from pathlib import Path

from emrg.config import parse_config, resolve_prompt_language
from emrg.config import LlmConfig
from emrg.server.config_apply import ConfigApplier

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMPTS = REPO_ROOT / "emrg" / "server" / "prompts"
EN = PROMPTS / "system.j2"
ZH = PROMPTS / "system.zh.j2"

JINJA_VAR = re.compile(r"\{\{\s*([A-Za-z_][\w\.]*(?:\|[A-Za-z_]+)?)")


def _var_names(text: str) -> set[str]:
    return set(JINJA_VAR.findall(text))


def test_the_chinese_template_exists_and_is_written_in_chinese() -> None:
    assert ZH.exists(), "emrg/server/prompts/system.zh.j2 is missing"
    text = ZH.read_text(encoding="utf-8")
    assert re.search(r"[\u4e00-\u9fff]", text), "system.zh.j2 carries no Chinese characters"


def test_both_templates_carry_the_same_template_variables() -> None:
    en = _var_names(EN.read_text(encoding="utf-8"))
    zh = _var_names(ZH.read_text(encoding="utf-8"))
    assert en == zh, (
        "the Chinese template must substitute the same variables as the English one; "
        f"only in English: {sorted(en - zh)}; only in Chinese: {sorted(zh - en)}"
    )


def test_the_english_template_tells_the_model_which_language_to_think_and_answer_in() -> None:
    text = EN.read_text(encoding="utf-8")
    assert "**Language**: {{ language }}" in text
    assert "Always think and answer in this language" in text
    assert "Never translate literally" in text


def test_the_chinese_template_carries_the_same_language_instruction_in_chinese() -> None:
    text = ZH.read_text(encoding="utf-8")
    assert "**语言**：{{ language }}" in text
    assert "思考和回答都务必使用这个语言" in text
    assert "禁止直译" in text


def test_both_templates_render_through_the_daemon_environment() -> None:
    from emrg.server.daemon import _get_jinja_env  # noqa: PLC0415

    env = _get_jinja_env()
    en = env.get_template("system.j2").render(os_name="test", config_dir="/nonexistent")
    zh = env.get_template("system.zh.j2").render(os_name="test", config_dir="/nonexistent")
    assert "## Writing" in en
    assert "## 写作" in zh
    assert "Outward-facing GitHub text is English" in en
    assert "对外发布的 GitHub 文字用英文" in zh


def test_the_daemon_fills_in_the_language_the_template_names(tmp_path) -> None:
    """`{{ language }}` comes from the same setting that picks the template, never empty."""
    from emrg.server.daemon import EmrgServer  # noqa: PLC0415
    from emrg.session import Session  # noqa: PLC0415

    server = EmrgServer(LlmConfig(base_url="http://localhost", api_key="test"))
    server._agents_log = tmp_path / "agents.yml"
    session = Session.create_with_id("lang-name", tmp_path)

    server._gui_lang = "zh"
    zh = server._build_system_prompt(session)
    assert "**语言**：中文。" in zh

    server._gui_lang = "en"
    en = server._build_system_prompt(session)
    assert "**Language**: English." in en


def test_the_explicit_setting_wins_over_the_system_language() -> None:
    assert resolve_prompt_language("zh", env={"LANG": "en_US.UTF-8"}) == "zh"
    assert resolve_prompt_language("en", env={"LANG": "zh_CN.UTF-8"}) == "en"
    assert resolve_prompt_language("ZH", env={}) == "zh"


def test_follow_the_system_reads_the_operating_system_language() -> None:
    assert resolve_prompt_language("", env={"LANG": "zh_CN.UTF-8"}) == "zh"
    assert resolve_prompt_language("", env={"LC_ALL": "zh_TW.UTF-8"}) == "zh"
    assert resolve_prompt_language("", env={"LANG": "en_US.UTF-8"}) == "en"
    assert resolve_prompt_language("", env={"LANG": "fr_FR.UTF-8"}) == "en"


def test_parse_config_reads_the_gui_language_setting() -> None:
    assert parse_config('[gui]\nlang = "zh"\n').gui_lang == "zh"
    assert parse_config('[gui]\nlang = "en"\n').gui_lang == "en"
    assert parse_config("").gui_lang == ""
    assert parse_config('[gui]\nlang = "fr"\n').gui_lang == ""


def test_apply_profile_carries_the_gui_language_setting() -> None:
    live = LlmConfig()
    applier = ConfigApplier(live)
    assert applier.gui_lang == ""
    outcome = applier.apply_profile(1, '[llm]\nbase_url = "https://example.invalid/v1"\n[gui]\nlang = "zh"\n')
    assert outcome.error is None
    assert applier.gui_lang == "zh"
