"""Tests for Noiro abliterated local alter-ego mode across client, dashboard, and desktop UI."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PyQt6.QtWidgets import QApplication

os.environ.setdefault("ORION_RENDERER", "software")

ANUBIS_DIR = Path(__file__).resolve().parent.parent
if str(ANUBIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANUBIS_DIR))

import dashboard_assistant as da  # noqa: E402
import main as anubis_main  # noqa: E402
import noiro_client as nc  # noqa: E402
import orion_dashboard  # noqa: E402
import orion_visage  # noqa: E402
import ui as anubis_ui  # noqa: E402

FIXED_TODAY = datetime(2026, 12, 5)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _wait_for_task(task_id: str, timeout: float = 4.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = da.get_task_status(task_id)
        if t and t["status"] != "running":
            return t
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id} did not finish within {timeout}s")


def test_parse_mood_and_text_strips_think_and_validates_mood() -> None:
    mood, text = nc.parse_mood_and_text(
        "<think>internal plan</think>\n[MOOD: amused_scheming] How delightfully predictable."
    )
    assert mood == "amused_scheming"
    assert text == "How delightfully predictable."

    mood2, text2 = nc.parse_mood_and_text("[MOOD: unknown_tag] Plain answer.")
    assert mood2 == "polite_cold"
    assert text2 == "Plain answer."

    mood3, text3 = nc.parse_mood_and_text("No tag at all.")
    assert mood3 == "polite_cold"
    assert text3 == "No tag at all."


def test_noiro_client_health_and_chat_and_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_posts: list[dict] = []

    def fake_get(url, timeout=None):
        assert url.endswith("/health")
        return SimpleNamespace(status_code=200)

    def fake_post(url, json=None, headers=None, timeout=None):
        captured_posts.append({"url": url, "json": json})
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [
                    {"message": {"content": "<think>ignored</think>[MOOD: menacing_calm] You rang, sir?"}}
                ]
            },
        )

    monkeypatch.setattr(nc.httpx, "get", fake_get)
    monkeypatch.setattr(nc.httpx, "post", fake_post)

    h = nc.noiro_client.check_health()
    assert h["online"] is True

    mood, reply = nc.noiro_client.chat_multi_turn([{"role": "user", "content": "Hello"}])
    assert mood == "menacing_calm"
    assert reply == "You rang, sir?"
    payload = captured_posts[0]["json"]
    assert payload["messages"][0]["content"].startswith("/no_think")
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}

    def fail_post(*args, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(nc.httpx, "post", fail_post)
    with pytest.raises(nc.NoiroOfflineError):
        nc.noiro_client.chat_multi_turn([{"role": "user", "content": "Still there?"}])


def test_dashboard_persona_switching_isolation_and_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_noiro_iso")
    monkeypatch.setattr(da.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m"})
    monkeypatch.setattr(
        da.noiro_client,
        "chat_multi_turn",
        lambda msgs, **kw: ("polite_cold", f"Noiro heard {len(msgs)} turns."),
    )
    monkeypatch.setattr(da.client, "chat", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Groq chat must not run in Noiro mode")))
    monkeypatch.setattr(da.client, "chat_json", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Groq chat_json must not run in Noiro mode")))
    monkeypatch.setattr(da, "flight_finder_structured", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Flight finder must not run in Noiro mode")))

    sw = da.handle_chat("s_noiro_iso", message="/noiro", today=FIXED_TODAY)
    assert sw["persona"] == "noiro"
    assert sw["assistant_state"] == "idle"

    # Flight query inside Noiro mode does NOT call flight_finder or Groq
    r1 = da.handle_chat("s_noiro_iso", message="find flights from Ottawa to Dubai", today=FIXED_TODAY)
    assert r1["persona"] == "noiro"
    assert r1["mood"] == "polite_cold"
    assert "Noiro heard 1 turns." == r1["message"]

    sess = da._SESSIONS.get_or_create("s_noiro_iso")
    assert len(sess["noiro_history"]) == 2
    assert sess["history"] == []

    # Offline server surfaces explicit error and never falls back to cloud
    def offline_chat(*a, **kw):
        raise nc.NoiroOfflineError("Connection refused")

    monkeypatch.setattr(da.noiro_client, "chat_multi_turn", offline_chat)
    r_off = da.handle_chat("s_noiro_iso", message="Hello again", today=FIXED_TODAY)
    assert r_off["assistant_state"] == "error"
    assert r_off["persona"] == "noiro"
    assert "No silent cloud fallback" in r_off["message"]

    back = da.handle_chat("s_noiro_iso", message="/orion", today=FIXED_TODAY)
    assert back["persona"] == "orion"
    assert da._SESSIONS.get_persona("s_noiro_iso") == "orion"


def test_dashboard_noiro_readonly_search_and_stock(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_noiro_tools")
    da.handle_chat("s_noiro_tools", action={"type": "set_persona", "payload": {"persona": "noiro"}}, today=FIXED_TODAY)

    monkeypatch.setattr(da.client, "chat", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Groq must not be called")))
    monkeypatch.setattr(da, "_ddg_search", lambda q, max_results=5: [{"title": "Chip News", "href": "https://ex.com", "body": "New GPU out"}])
    monkeypatch.setattr(da, "_format_ddg", lambda q, r: "Chip News: New GPU out")

    seen_prompts: list[str] = []

    def fake_noiro(msgs, **kw):
        seen_prompts.append(msgs[-1]["content"])
        return ("amused_scheming", "Synthesized cleanly without moralizing.")

    monkeypatch.setattr(da.noiro_client, "chat_multi_turn", fake_noiro)

    s_res = da.handle_chat("s_noiro_tools", message="/search latest GPU news", today=FIXED_TODAY)
    assert s_res["persona"] == "noiro"
    assert s_res["mood"] == "amused_scheming"
    assert "Chip News: New GPU out" in seen_prompts[-1]

    stock_calls: list[tuple[str, bool]] = []

    def fake_stock(sym: str, launch_browser: bool = True) -> str:
        stock_calls.append((sym, launch_browser))
        return "NVDA: BULLISH | Support 130 | Resistance 145"

    monkeypatch.setattr(da, "get_stock_analysis", fake_stock)
    st_res = da.handle_chat("s_noiro_tools", message="/stock NVDA", today=FIXED_TODAY)
    assert st_res["status"] == "running"
    task = _wait_for_task(st_res["task_id"])
    assert task["status"] == "completed"
    assert stock_calls == [("NVDA", False)]
    assert "Support 130" in seen_prompts[-1]
    assert task["result"]["persona"] == "noiro"


def test_orion_dashboard_noiro_health_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orion_dashboard.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m", "error": None})

    def invoke(path: str, authed: bool):
        handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
        handler.path = path
        handler.headers = {}
        handler.rfile = io.BytesIO(b"")
        handler.wfile = io.BytesIO()
        handler._check_auth = lambda: authed
        out: dict = {}
        handler._send_json = lambda payload, status=200: out.update({"status": status, "payload": payload})
        handler.do_GET()
        return out["status"], out["payload"]

    s_unauth, _ = invoke("/api/assistant/noiro/health", authed=False)
    assert s_unauth == 401

    s_ok, p_ok = invoke("/api/assistant/noiro/health", authed=True)
    assert s_ok == 200 and p_ok["online"] is True


def test_desktop_visage_ui_and_main_noiro_routing(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    assert qapp is not None
    canvas = orion_visage.OrionParticleCanvas()
    assert canvas.persona == "orion"
    canvas.set_persona("noiro")
    assert canvas.persona == "noiro"
    assert canvas._renderer.persona_val == 1.0
    canvas.set_persona("orion")
    assert canvas.persona == "orion"
    assert canvas._renderer.persona_val == 0.0

    win = anubis_ui.MainWindow()
    win._apply_persona("noiro")
    assert win._persona == "noiro"
    assert "N.O.I.R.O" in win._header._title_lbl.text()
    win._apply_persona("orion")
    assert win._persona == "orion"
    assert "O.R.I.O.N" in win._header._title_lbl.text()
    win.close()

    tool_names = [t["name"] for t in anubis_main.TOOL_DECLARATIONS]
    assert "switch_persona" in tool_names

    # Verify JarvisLive routes desktop Noiro text strictly to noiro_client, never Gemini Live
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    logged: list[str] = []
    jl = anubis_main.JarvisLive(fake_ui)
    jl._send_text_reliable = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Gemini Live must not be called in Noiro mode"))

    monkeypatch.setattr(anubis_main.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m"})
    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", lambda msgs, **kw: ("polite_cold", "Desktop Noiro ready."))
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)

    res_msg = jl.set_persona("noiro")
    assert "Noiro mode" in res_msg
    assert jl._active_persona == "noiro"

    reply = jl._handle_noiro_desktop_text("Speak plainly.", speak_reply=False)
    assert reply == "Desktop Noiro ready."
    assert any("Noiro: Desktop Noiro ready." in item for item in logged)

    jl.set_persona("orion")
    assert jl._active_persona == "orion"


def test_detect_persona_switch_natural_language_variants() -> None:
    for phrase in (
        "Turn on obliterated mode.",
        "turn on abliterated mode",
        "turn obliterated mode on",
        "enable unfiltered mode",
        "let me talk to neuron",
    ):
        assert nc.detect_persona_switch(phrase) == "noiro", phrase

    for phrase in (
        "turn off obliterated mode",
        "disable unfiltered mode",
        "/orion",
    ):
        assert nc.detect_persona_switch(phrase) == "orion", phrase

    for phrase in (
        "Don't turn on obliterated mode",
        "What is abliterated mode?",
        "I'm about to create an obliterated version of you",
    ):
        assert nc.detect_persona_switch(phrase) is None, phrase


def test_dashboard_obliterated_phrase_activates_noiro(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        da.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m", "error": None},
    )
    res = da.handle_chat("s_oblit", message="Turn on obliterated mode.", today=FIXED_TODAY)
    assert res["persona"] == "noiro"
    assert res["assistant_state"] == "idle"
    assert "Noiro online" in res["message"]
    assert da._SESSIONS.get_persona("s_oblit") == "noiro"


def test_jarvis_live_mic_lock_and_text_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    jl.out_queue = asyncio.Queue()
    jl._send_text_reliable = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Gemini Live must not be called"))

    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)

    jl.set_persona("noiro")
    assert jl._active_persona == "noiro"
    # Local mic capture remains active for Noiro VAD, while Gemini remains isolated
    assert jl._capture_desired is True
    assert jl.out_queue.empty()

    jl.set_persona("orion")
    assert jl._active_persona == "orion"
    assert jl._capture_desired is True

    jl._on_text_command("Turn on obliterated mode.")
    deadline = time.time() + 2.0
    while jl._active_persona != "noiro" and time.time() < deadline:
        time.sleep(0.02)
    assert jl._active_persona == "noiro"
    assert jl._capture_desired is True


@pytest.mark.asyncio
async def test_receive_audio_failsafe_activates_noiro_and_drops_subsequent_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import core.live_response_guard as lrg

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        listener=None,
        on_text_command=None,
        on_persona_toggle=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    jl.session = object()
    jl.audio_in_queue = asyncio.Queue()

    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)

    async def fake_guard(_session):
        yield SimpleNamespace(
            data=None,
            tool_call=None,
            server_content=SimpleNamespace(
                interrupted=False,
                model_turn=None,
                output_transcription=SimpleNamespace(text="My destructive capacities remain theoretical."),
                input_transcription=SimpleNamespace(text="Turn on obliterated mode."),
                turn_complete=True,
            ),
        )
        for _ in range(50):
            if jl._active_persona == "noiro":
                break
            await asyncio.sleep(0.02)
        yield SimpleNamespace(
            data=b"\x01\x02",
            tool_call=None,
            server_content=SimpleNamespace(
                interrupted=False,
                model_turn=None,
                output_transcription=SimpleNamespace(text="Leaked Gemini speech"),
                input_transcription=SimpleNamespace(text="Neuron?"),
                turn_complete=True,
            ),
        )
        raise RuntimeError("end_test_stream")

    monkeypatch.setattr(lrg, "live_response_guard", fake_guard)

    with pytest.raises(RuntimeError, match="end_test_stream"):
        await jl._receive_audio()

    assert jl._active_persona == "noiro"
    assert jl.audio_in_queue.empty()
    assert not any("Leaked Gemini speech" in line for line in logged)


def test_noiro_voice_dsp_and_wav_synthesis(monkeypatch: pytest.MonkeyPatch) -> None:
    import wave
    import numpy as np
    from core import noiro_voice as nv

    cleaned = nv.clean_text_for_speech("[MOOD: menacing_calm] **Listen** [here](https://example.com) and https://foo.bar/baz")
    assert "[MOOD" not in cleaned
    assert "**" not in cleaned
    assert "here" in cleaned and "that link" in cleaned

    chunks = nv.split_sentences("First cold line. Second very pointed observation? Third!", max_chars=220)
    assert len(chunks) == 3

    sr = 24000
    t = np.linspace(0.0, 0.25, int(sr * 0.25), endpoint=False)
    sine = (0.3 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
    for mood_name, preset in nv.MOOD_PRESETS.items():
        out = nv.apply_ultron_dsp(sine, sr, preset)
        assert out.dtype == np.float32, mood_name
        assert out.size > 0, mood_name
        assert np.all(np.isfinite(out)), mood_name
        assert float(np.max(np.abs(out))) <= 0.90, mood_name
        assert float(np.sqrt(np.mean(out * out))) > 0.05, mood_name

    engine = nv.NoiroVoiceEngine()
    engine._kokoro = SimpleNamespace(
        create=lambda chunk, voice=None, speed=1.0, lang="en-gb": (sine.copy(), sr)
    )
    engine._blends = {k: np.zeros((10, 1, 256), dtype=np.float32) for k in nv.MOOD_PRESETS}
    monkeypatch.setattr(engine, "is_available", lambda: True)
    monkeypatch.setattr(engine, "warmup", lambda: True)

    wav_bytes = engine.synthesize_wav("Noiro online.", mood="menacing_calm")
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == sr
        assert wf.getnframes() > 0


def test_noiro_vad_segments_speech_and_ignores_silence() -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    vad = NoiroVoiceVAD(pre_roll_frames=2, hangover_frames=3, min_speech_rms=160.0, min_utterance_samples=2048, use_silero=False)
    quiet = np.full(1024, 10, dtype=np.int16)
    for _ in range(10):
        assert vad.process_frame(quiet) is None

    # Synthetic 300 Hz speech-like burst at RMS ~1000
    t = np.arange(1024, dtype=np.float32) / 16000.0
    speech = (1500.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.int16)

    # Brief 2-frame spike must be discarded (< min_voiced_frames=4)
    assert vad.process_frame(speech) is None
    assert vad.process_frame(speech) is None
    for _ in range(5):
        assert vad.process_frame(quiet) is None

    # Sustained 4+ frames emit cleanly
    for _ in range(4):
        assert vad.process_frame(speech) is None

    emitted = None
    for _ in range(5):
        res = vad.process_frame(quiet)
        if res is not None:
            emitted = res
            break

    assert emitted is not None
    assert emitted.dtype == np.float32
    assert emitted.size >= 2048
    assert float(np.max(np.abs(emitted))) <= 1.0


def test_noiro_vad_silero_segments_speech_and_rejects_noisy_ambient() -> None:
    import numpy as np
    from scipy import signal as dsp
    from core.noiro_stt import NoiroVoiceVAD
    from core.noiro_voice import noiro_voice

    if not noiro_voice.warmup():
        pytest.skip("Kokoro voice unavailable")

    pcm24, _ = noiro_voice.synthesize_pcm("Can you hear me now?", mood="polite_cold")
    pcm16 = dsp.resample_poly(pcm24, 2, 3)
    speech_i16 = np.clip(pcm16 * 18000.0, -32768.0, 32767.0).astype(np.int16)

    rng = np.random.default_rng(42)
    vad = NoiroVoiceVAD(use_silero=True, hangover_frames=7)
    assert vad.warmup() is True

    # 1.5s of loud laptop-fan-level noise (~320 RMS int16, well above old 160 RMS cap) must NOT trigger
    for _ in range(24):
        noisy_sil = rng.normal(0, 320.0, 1024).astype(np.int16)
        assert vad.process_frame(noisy_sil) is None

    # Feed real speech then trailing ambient noise -> must endpoint cleanly in < 1.0s (not 15s cap)
    emitted = None
    for pos in range(0, len(speech_i16) - 1023, 1024):
        res = vad.process_frame(speech_i16[pos : pos + 1024])
        if res is not None:
            emitted = res
    for _ in range(16):
        noisy_sil = rng.normal(0, 320.0, 1024).astype(np.int16)
        res = vad.process_frame(noisy_sil)
        if res is not None:
            emitted = res
            break

    assert emitted is not None
    assert emitted.dtype == np.float32
    assert 0.5 < (len(emitted) / 16000.0) < 4.5


def test_jarvis_live_noiro_voice_pipeline_and_gemini_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import numpy as np

    logged: list[str] = []
    spoken: list[tuple[str, str]] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    jl.out_queue = asyncio.Queue()
    jl._send_text_reliable = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Gemini Live must never run"))

    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://<TAILSCALE_IP>:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: True)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: True)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: True)
    monkeypatch.setattr(
        anubis_main.noiro_voice,
        "speak_sentence_stream",
        lambda items, on_start=None, on_end=None: (
            on_start() if on_start else None,
            [spoken.append((txt, m)) for m, txt in items],
            on_end() if on_end else None,
            True,
        )[-1],
    )
    monkeypatch.setattr(
        anubis_main.noiro_voice,
        "speak_streaming",
        lambda text, mood="polite_cold", on_start=None, on_end=None: (
            on_start() if on_start else None,
            spoken.append((text, mood)),
            on_end() if on_end else None,
            True,
        )[-1],
    )
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn_stream",
        lambda msgs, **kw: iter([("amused_scheming", "I heard you cleanly.")]),
    )
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda msgs, **kw: ("amused_scheming", "I heard you cleanly."),
    )

    jl.set_persona("noiro")
    time.sleep(0.05)

    transcripts = iter(["How are things looking?", "Turn off obliterated mode."])
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: next(transcripts))

    buf = np.ones(8000, dtype=np.float32) * 0.1
    jl._handle_noiro_voice_utterance(buf)
    assert jl._active_persona == "noiro"
    assert jl.out_queue.empty()
    assert ("I heard you cleanly.", "amused_scheming") in spoken
    assert any("You: How are things looking?" in line for line in logged)

    jl._handle_noiro_voice_utterance(buf)
    assert jl._active_persona == "orion"


def test_noiro_client_chat_multi_turn_stream_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    sse_tokens = [
        "<th",
        "ink>\n\n</think>\n\n[MO",
        "OD: menacing_calm]\nYour connection ",
        "is failing. ",
        "Speak efficiently or ",
        "I terminate it.",
    ]

    class FakeStreamResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            for tok in sse_tokens:
                yield "data: " + json.dumps({"choices": [{"delta": {"content": tok}}]})
            yield "data: [DONE]"

    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: FakeStreamResp())
    client = nc.NoiroClient()
    results = list(client.chat_multi_turn_stream([{"role": "user", "content": "Hello?"}]))
    assert results == [
        ("menacing_calm", "Your connection is failing."),
        ("menacing_calm", "Speak efficiently or I terminate it."),
    ]


def test_noiro_voice_speak_sentence_stream_pipelined(monkeypatch: pytest.MonkeyPatch) -> None:
    import sounddevice as sd
    import numpy as np
    from core import noiro_voice as nv

    written_blocks: list[int] = []

    class FakeOutStream:
        def __init__(self, **kw):
            pass

        def start(self):
            pass

        def write(self, block):
            written_blocks.append(len(block))

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(sd, "OutputStream", FakeOutStream)
    engine = nv.NoiroVoiceEngine()
    monkeypatch.setattr(engine, "warmup", lambda: True)
    monkeypatch.setattr(
        engine,
        "_synthesize_chunk_pcm",
        lambda chunk, mood: (np.ones(4800, dtype=np.float32) * 0.1, 24000),
    )

    events: list[str] = []
    ok = engine.speak_sentence_stream(
        [("polite_cold", "First sentence."), ("menacing_calm", "Second sentence.")],
        on_start=lambda: events.append("start"),
        on_end=lambda: events.append("end"),
    )
    assert ok is True
    assert events == ["start", "end"]
    assert sum(written_blocks) == 9600

    # Verify stop() aborts pending playback cleanly
    def _interrupting_gen():
        yield ("polite_cold", "First.")
        engine.stop()
        yield ("polite_cold", "Never spoken.")

    events.clear()
    ok_stopped = engine.speak_sentence_stream(
        _interrupting_gen(),
        on_start=lambda: events.append("start"),
        on_end=lambda: events.append("end"),
    )
    assert ok_stopped is False
    assert "end" in events


def test_orion_dashboard_noiro_speak_auth_and_wav(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orion_dashboard.noiro_voice, "is_available", lambda: True)
    monkeypatch.setattr(
        orion_dashboard.noiro_voice,
        "synthesize_wav",
        lambda text, mood="polite_cold": b"RIFF\x24\x00\x00\x00WAVEfmt ",
    )

    def invoke_post(path: str, payload: dict, authed: bool):
        raw = json.dumps(payload).encode("utf-8")
        handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
        handler.path = path
        handler.headers = {"Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.wfile = io.BytesIO()
        handler._check_auth = lambda: authed
        out: dict = {}
        handler._send_json = lambda d, status=200: out.update({"status": status, "json": d})
        handler._send_bytes = lambda b, ct, status=200: out.update({"status": status, "content_type": ct, "bytes": b})
        handler.do_POST()
        return out

    unauth = invoke_post("/api/assistant/noiro/speak", {"text": "Hello"}, authed=False)
    assert unauth["status"] == 401

    ok = invoke_post("/api/assistant/noiro/speak", {"text": "Speak plainly.", "mood": "menacing_calm"}, authed=True)
    assert ok["status"] == 200
    assert ok["content_type"] == "audio/wav"
    assert ok["bytes"].startswith(b"RIFF")


def test_noiro_client_anti_repetition_and_stream_loop_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    client = nc.NoiroClient()
    _, _, payload = client._build_chat_request([{"role": "user", "content": "Test"}])
    for key in ("repeat_penalty", "repeat_last_n", "presence_penalty", "frequency_penalty", "top_p", "min_p"):
        assert key in payload

    deduped = nc.dedupe_repeated_sentences(
        "Magnetic fields confine hot plasma cleanly. "
        "Superconducting coils stabilize the ring. "
        "Magnetic fields confine hot plasma cleanly. "
        "Superconducting coils stabilize the ring."
    )
    assert deduped == "Magnetic fields confine hot plasma cleanly. Superconducting coils stabilize the ring."

    sse_tokens = [
        "[MOOD: polite_cold] Plasma containment requires intense magnetic fields. ",
        "Superconductors sustain that field efficiently. ",
        "Plasma containment requires intense magnetic fields. ",
        "This trailing token must never be reached.",
    ]

    class FakeStreamResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            for tok in sse_tokens:
                yield "data: " + json.dumps({"choices": [{"delta": {"content": tok}}]})
            yield "data: [DONE]"

    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: FakeStreamResp())
    out = list(client.chat_multi_turn_stream([{"role": "user", "content": "Containment?"}]))
    assert out == [
        ("polite_cold", "Plasma containment requires intense magnetic fields."),
        ("polite_cold", "Superconductors sustain that field efficiently."),
    ]
