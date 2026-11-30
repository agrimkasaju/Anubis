from types import SimpleNamespace
from unittest.mock import MagicMock

import config
from actions import screen_processor


def test_fallback_models_deduplicated_and_includes_flash(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-4-neon")
    monkeypatch.delenv("GEMINI_LITE_MODEL", raising=False)

    models = config.get_gemini_fallback_models()

    assert models[0] == "gemini-4-neon"
    assert "gemini-3.5-flash" in models
    assert "gemini-3.5-flash-lite" in models
    assert len(models) == len(set(models))


def test_screen_process_falls_back_on_model_error(monkeypatch):
    monkeypatch.setattr(screen_processor, "_capture_screenshot", lambda: b"fake-jpeg-bytes")
    monkeypatch.setattr(screen_processor, "_get_api_key", lambda: "fake-key")
    monkeypatch.setattr(
        screen_processor,
        "get_gemini_fallback_models",
        lambda: ["gemini-4-neon", "gemini-3.5-flash"],
    )

    attempted = []

    def fake_generate_content(*, model, contents, config):
        attempted.append(model)
        if model == "gemini-4-neon":
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return SimpleNamespace(text="  Desktop shows a terminal window.  ")

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = fake_generate_content
    monkeypatch.setattr(screen_processor.genai, "Client", lambda api_key: fake_client)

    player = MagicMock()
    result = screen_processor.screen_process({"text": "What is on screen?"}, player=player)

    assert attempted == ["gemini-4-neon", "gemini-3.5-flash"]
    assert result == "Desktop shows a terminal window."
    player.write_log.assert_called_once_with("Vision: Desktop shows a terminal window.")
