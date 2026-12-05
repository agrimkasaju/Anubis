"""Tests for expressive voice config, accent locale switching, and 1007 affective fallback."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import config
from main import JarvisLive, TOOL_DECLARATIONS


class _FakeUI:
    def __init__(self):
        self.muted = False
        self._win = MagicMock()
        self._win.isVisible.return_value = False
        self.on_text_command = None
        self.logs: list[str] = []

    def set_state(self, state: str):
        pass

    def write_log(self, text: str):
        self.logs.append(text)


def test_resolve_voice_and_accent_and_save_prefs_isolated(tmp_path, monkeypatch):
    prefs_file = tmp_path / "orion_voice_prefs.json"
    api_keys_file = tmp_path / "api_keys.json"
    api_keys_file.write_text('{"gemini_api_key": "dummy"}', encoding="utf-8")

    monkeypatch.setattr(config, "_VOICE_PREFS_PATH", prefs_file)
    monkeypatch.setattr(config, "_CONFIG_PATH", api_keys_file)
    monkeypatch.delenv("ORION_VOICE", raising=False)
    monkeypatch.delenv("ORION_LANGUAGE_CODE", raising=False)
    monkeypatch.delenv("ORION_ACCENT_STYLE", raising=False)

    # Default voice is expressive Fenrir
    assert config.get_orion_voice() == "Fenrir"

    # Case-insensitive voice + accent alias mapping
    res = config.resolve_voice_and_accent(voice="charon", accent="British")
    assert res["ok"] is True
    assert res["voice"] == "Charon"
    assert res["language_code"] == "en-GB"
    assert "British" in res["accent_style"]

    saved = config.save_orion_voice_prefs(
        voice=res["voice"],
        language_code=res["language_code"],
        accent_style=res["accent_style"],
    )
    assert saved["voice"] == "Charon"
    assert config.get_orion_voice() == "Charon"
    assert config.get_orion_language_code() == "en-GB"
    # api_keys.json was never modified
    assert api_keys_file.read_text(encoding="utf-8") == '{"gemini_api_key": "dummy"}'

    # Unknown voice returns clean error
    bad = config.resolve_voice_and_accent(voice="NonExistentVoice")
    assert bad["ok"] is False
    assert "Supported voices" in bad["error"]

    # Style reset clears accent/locale
    rst = config.resolve_voice_and_accent(style="clear")
    assert rst["ok"] is True
    assert rst["language_code"] == ""
    assert rst["accent_style"] == ""

    # Accent + style="clear" must NOT store literal "clear"
    combo = config.resolve_voice_and_accent(voice="Fenrir", accent="indian", style="clear")
    assert combo["ok"] is True
    assert combo["voice"] == "Fenrir"
    assert combo["language_code"] == "en-IN"
    assert combo["accent_style"] == ""


def test_build_config_includes_temperature_locale_and_affective_toggle(tmp_path, monkeypatch):
    prefs_file = tmp_path / "orion_voice_prefs.json"
    monkeypatch.setattr(config, "_VOICE_PREFS_PATH", prefs_file)
    monkeypatch.delenv("ORION_VOICE", raising=False)
    monkeypatch.delenv("ORION_LANGUAGE_CODE", raising=False)
    monkeypatch.delenv("ORION_ACCENT_STYLE", raising=False)
    monkeypatch.delenv("ORION_LIVE_TEMPERATURE", raising=False)
    monkeypatch.delenv("ORION_AFFECTIVE_DIALOG", raising=False)

    config.save_orion_voice_prefs(
        voice="Fenrir",
        language_code="en-GB",
        accent_style="Dry British wit",
        temperature=0.92,
        enable_affective_dialog=False,
    )

    live = JarvisLive(_FakeUI())
    cfg = live._build_config()
    assert cfg.temperature == pytest.approx(0.92)
    assert cfg.speech_config.language_code == "en-GB"
    assert cfg.speech_config.voice_config.prebuilt_voice_config.voice_name == "Fenrir"
    assert getattr(cfg, "enable_affective_dialog", None) is None
    assert "[ACTIVE VOICE & ACCENT]" in cfg.system_instruction
    assert "Dry British wit" in cfg.system_instruction

    # When enabled and not overridden, enable_affective_dialog=True is sent
    config.save_orion_voice_prefs(enable_affective_dialog=True)
    cfg2 = live._build_config()
    assert cfg2.enable_affective_dialog is True

    # Simulate 1007 fallback override
    live._affective_dialog_override = False
    cfg3 = live._build_config()
    assert getattr(cfg3, "enable_affective_dialog", None) is None


@pytest.mark.asyncio
async def test_change_voice_tool_persists_and_triggers_reconnect(tmp_path, monkeypatch):
    prefs_file = tmp_path / "orion_voice_prefs.json"
    monkeypatch.setattr(config, "_VOICE_PREFS_PATH", prefs_file)
    monkeypatch.delenv("ORION_VOICE", raising=False)
    monkeypatch.delenv("ORION_LANGUAGE_CODE", raising=False)

    assert any(t["name"] == "change_voice" for t in TOOL_DECLARATIONS)

    ui = _FakeUI()
    live = JarvisLive(ui)
    live.out_queue = asyncio.Queue()
    live.session = MagicMock()
    live.session.close = AsyncMock()
    live.session._ws = MagicMock()

    fc = MagicMock()
    fc.id = "fc_voice_1"
    fc.name = "change_voice"
    fc.args = {"voice": "Puck", "accent": "australian"}

    resp = await live._execute_tool(fc)
    assert "Puck" in resp.response["result"]
    assert "en-AU" in resp.response["result"]
    assert live._pending_voice_greeting is not None

    # Allow _trigger_voice_reconnect task (0.25s) to close session cleanly
    await asyncio.sleep(0.32)
    assert live._intentional_refresh is True
    live.session.close.assert_awaited_once()

    # Cooldown guard: calling change_voice again within 5s does NOT trigger another reconnect
    live._intentional_refresh = False
    live.session.close.reset_mock()
    fc_cool = MagicMock()
    fc_cool.id = "fc_voice_2"
    fc_cool.name = "change_voice"
    fc_cool.args = {"voice": "Charon", "accent": "british"}
    r_cool = await live._execute_tool(fc_cool)
    assert "Do NOT call change_voice again" in r_cool.response["result"]
    await asyncio.sleep(0.3)
    live.session.close.assert_not_awaited()

    # Idempotency guard: calling change_voice with already-active config is a no-op even after cooldown
    live._last_voice_switch_ts = 0.0
    live._build_config()  # sets _active_voice="Puck", _active_lang="en-AU"
    fc_same = MagicMock()
    fc_same.id = "fc_voice_3"
    fc_same.name = "change_voice"
    fc_same.args = {"voice": "Puck", "accent": "australian"}
    r_same = await live._execute_tool(fc_same)
    assert "Already active" in r_same.response["result"]
    await asyncio.sleep(0.3)
    live.session.close.assert_not_awaited()
