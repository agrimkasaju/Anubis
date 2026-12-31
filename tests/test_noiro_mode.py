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
    monkeypatch.setattr(da.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"})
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
    monkeypatch.setattr(orion_dashboard.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m", "error": None})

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

    monkeypatch.setattr(anubis_main.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"})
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
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m", "error": None},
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
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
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
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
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
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: True)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: True)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: True)
    monkeypatch.setattr(
        anubis_main.noiro_voice,
        "speak_sentence_stream",
        lambda items, on_start=None, on_end=None, abort_event=None: (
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
    assert payload["repeat_penalty"] == 1.08
    assert payload["repeat_last_n"] == 256
    assert payload["top_p"] == 0.85
    assert payload["min_p"] == 0.05
    assert "presence_penalty" not in payload
    assert "frequency_penalty" not in payload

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


def test_noiro_client_stream_abort_event_cancels_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    abort = threading.Event()
    sse_tokens = [
        "[MOOD: polite_cold] First direct sentence. ",
        "Second sentence should be aborted before arriving. ",
    ]

    class FakeStreamResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            for idx, tok in enumerate(sse_tokens):
                yield "data: " + json.dumps({"choices": [{"delta": {"content": tok}}]})
                if idx == 0:
                    abort.set()
            yield "data: [DONE]"

    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: FakeStreamResp())
    client = nc.NoiroClient()
    out = list(client.chat_multi_turn_stream([{"role": "user", "content": "Hi"}], abort_event=abort))
    assert out == [("polite_cold", "First direct sentence.")]

    # Even if aborted before sentence 1 completes, returns cleanly without raising empty error
    abort2 = threading.Event()
    abort2.set()
    assert list(client.chat_multi_turn_stream([{"role": "user", "content": "Hi"}], abort_event=abort2)) == []


def test_noiro_vad_adaptive_barge_in_ignores_bleed_and_triggers_on_user_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    vad = NoiroVoiceVAD(use_silero=True, hangover_frames=5)
    vad.begin_playback_barge_in()

    # Speaker bleed (~250 RMS) with ambiguous prob 0.45 must NOT self-trigger
    t = np.arange(1024, dtype=np.float32) / 16000.0
    bleed_frame = (350.0 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.int16)
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.45)
    for _ in range(10):
        assert vad.process_playback_frame(bleed_frame, playback_rms=0.25) is False
    assert vad._in_speech is False

    # Clear user voice overriding bleed (~2500 RMS, prob 0.90) triggers after 3 consecutive hits
    user_frame = (3500.0 * np.sin(2.0 * np.pi * 320.0 * t)).astype(np.int16)
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.90)
    triggered = False
    for _ in range(4):
        if vad.process_playback_frame(user_frame, playback_rms=0.25):
            triggered = True
            break
    assert triggered is True
    assert vad._in_speech is True
    assert len(vad._utterance_chunks) >= 3


def test_jarvis_live_interrupt_noiro_and_ui_escape_interrupt(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    assert qapp is not None

    win = anubis_ui.MainWindow()
    win._apply_persona("noiro")
    win.hud.speaking = True
    win._hud_expanded = True

    esc_calls: list[str] = []
    win.on_interrupt = lambda: esc_calls.append("interrupted")
    win._handle_escape()
    assert esc_calls == ["interrupted"]
    assert win._hud_expanded is True  # Escape interrupted Noiro speech without collapsing HUD
    win.close()

    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: None,
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(anubis_main.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"})
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    jl.set_persona("noiro")

    # preserve_vad=True retains interrupting chunks across matching _on_noiro_speech_end
    jl._noiro_vad._utterance_chunks = [np.ones(1024, dtype=np.int16)]
    jl._noiro_vad._in_speech = True
    prev_abort = jl._noiro_active_abort
    jl.interrupt_noiro(preserve_vad=True)
    assert prev_abort.is_set()
    assert jl._noiro_active_abort.is_set()
    jl._on_noiro_speech_end(turn_gen=jl._noiro_turn_gen)
    assert jl._noiro_vad._in_speech is True
    assert len(jl._noiro_vad._utterance_chunks) == 1

    # preserve_vad=False clears VAD buffer immediately
    jl.interrupt_noiro(preserve_vad=False)
    assert jl._noiro_vad._in_speech is False
    assert len(jl._noiro_vad._utterance_chunks) == 0


def test_noiro_stop_command_and_generation_semaphore_serialization(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import numpy as np

    assert nc.is_noiro_stop_command("Okay, stop.") is True
    assert nc.is_noiro_stop_command("stop talking") is True
    assert nc.is_noiro_stop_command("Let's go and stop.") is True
    assert nc.is_noiro_stop_command("Hey Noiro, stop.") is True
    assert nc.is_noiro_stop_command("Wait, hold on.") is True
    assert nc.is_noiro_stop_command("Please stop talking") is True
    assert nc.is_noiro_stop_command("Okay, wait.") is True
    assert nc.is_noiro_stop_command("No, wait.") is True
    assert nc.is_noiro_stop_command("Wait.") is True
    assert nc.is_noiro_stop_command("Hold up") is True
    assert nc.is_noiro_stop_command("No, stop.") is True
    assert nc.is_noiro_stop_command("Tell me how stop signs work") is False
    assert nc.is_noiro_stop_command("Don't stop yet") is False
    assert nc.is_noiro_stop_command("What does stop mean?") is False
    assert nc.is_noiro_stop_command("How long do I wait?") is False
    assert nc.is_noiro_stop_command("Don't wait") is False
    assert nc.is_noiro_stop_command("What are we waiting for?") is False

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(anubis_main.noiro_client, "check_health", lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"})
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    # Stop command must NOT hit noiro_client
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Stop command must not query LLM")),
    )
    assert jl._handle_noiro_desktop_text("Okay, stop.") == ""

    # Generation counter + Semaphore(1) serialization under concurrent overlapping turns
    t1_entered = threading.Event()
    t1_release = threading.Event()
    ran_prompts: list[str] = []

    def fake_turn_chat(msgs, **kw):
        text = msgs[-1]["content"]
        ran_prompts.append(text)
        if text == "Turn 1":
            t1_entered.set()
            t1_release.wait(timeout=2.0)
        return ("polite_cold", f"Reply to {text}")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", fake_turn_chat)

    th1 = threading.Thread(target=jl._handle_noiro_desktop_text, args=("Turn 1", False), daemon=True)
    th1.start()
    assert t1_entered.wait(timeout=2.0)
    gen1_abort = jl._noiro_active_abort

    # While Turn 1 is still inside _noiro_exec_sem, interrupt and spawn Turn 2 + Turn 3 back-to-back
    th2 = threading.Thread(target=jl._handle_noiro_desktop_text, args=("Turn 2", False), daemon=True)
    th2.start()
    time.sleep(0.02)
    th3 = threading.Thread(target=jl._handle_noiro_desktop_text, args=("Turn 3", False), daemon=True)
    th3.start()
    time.sleep(0.02)

    # Turn 1's abort event must stay permanently set even though Turn 2 & Turn 3 started
    assert gen1_abort.is_set() is True

    # Stale Turn 1 callback must NOT wipe active VAD buffer
    jl._noiro_vad._in_speech = True
    jl._noiro_vad._utterance_chunks = [np.ones(512, dtype=np.int16)]
    jl._on_noiro_speech_end(turn_gen=jl._noiro_turn_gen - 2)
    assert jl._noiro_vad._in_speech is True

    # Release Turn 1 -> Turn 2 should skip as superseded (latest-wins), Turn 3 runs cleanly
    t1_release.set()
    th1.join(timeout=2.0)
    th2.join(timeout=2.0)
    th3.join(timeout=2.0)

    assert "Turn 1" in ran_prompts
    assert "Turn 3" in ran_prompts
    assert "Turn 2" not in ran_prompts


def test_is_noiro_self_echo_filters_echo_but_allows_stop_and_new_queries() -> None:
    spoken = "The atomic bomb is a nuclear weapon derived from the fission of heavy isotopes that did not stop easily."
    assert nc.is_noiro_self_echo("Derived.", spoken) is True
    assert nc.is_noiro_self_echo("derive", spoken) is True
    assert nc.is_noiro_self_echo("nuclear weapon derived", spoken) is True
    # Explicit stop and persona-switch commands must never be suppressed even if words match spoken text
    assert nc.is_noiro_self_echo("Stop.", spoken) is False
    assert nc.is_noiro_self_echo("Okay stop", spoken) is False
    assert nc.is_noiro_self_echo("back to Orion", "Switch back to Orion when you want.") is False
    assert nc.is_noiro_self_echo("How do I build a fusion reactor?", spoken) is False


def test_resolve_noiro_voice_barge_in_auto_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOIRO_VOICE_BARGE_IN", raising=False)
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=False) is False
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=True) is True

    monkeypatch.setenv("NOIRO_VOICE_BARGE_IN", "auto")
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=False) is False
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=True) is True

    monkeypatch.setenv("NOIRO_VOICE_BARGE_IN", "1")
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=False) is True

    monkeypatch.setenv("NOIRO_VOICE_BARGE_IN", "0")
    assert anubis_main._resolve_noiro_voice_barge_in(aec_active=True) is False


def test_jarvis_live_suppresses_self_echo_voice_utterance(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np

    logged: list[str] = []
    states: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: states.append(s),
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    jl.set_persona("noiro")

    jl._record_noiro_spoken("The atomic bomb is a nuclear weapon derived from fission.", reset=True)
    jl._noiro_barge_utterance = True

    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "Derived.")
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Self-echo must not query chat_multi_turn")),
    )
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn_stream",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Self-echo must not query chat_multi_turn_stream")),
    )

    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert not any("You: Derived." in entry for entry in logged)
    assert states[-1] == "LISTENING"


def test_noiro_aec_provisioning_and_default_preservation(monkeypatch: pytest.MonkeyPatch) -> None:
    import sounddevice as sd
    from core import noiro_aec

    monkeypatch.setattr(noiro_aec.sys, "platform", "linux")
    monkeypatch.setenv("ANUBIS_PIPEWIRE_AEC", "0")
    disabled = noiro_aec.ensure_anubis_aec()
    assert disabled.active is False

    monkeypatch.setenv("ANUBIS_PIPEWIRE_AEC", "1")
    monkeypatch.setattr(noiro_aec, "_pactl_run", lambda args, timeout=3.0: None)
    no_pactl = noiro_aec.ensure_anubis_aec()
    assert no_pactl.active is False

    state = {
        "loaded": False,
        "stale_mod": False,
        "default_sink": "orig_sink",
        "default_source": "orig_source",
        "calls": [],
    }

    def fake_pactl(args: list[str], timeout: float = 3.0) -> SimpleNamespace:
        state["calls"].append(list(args))
        if args == ["info"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"Default Sink: {state['default_sink']}\nDefault Source: {state['default_source']}\n",
                stderr="",
            )
        if args[:3] == ["list", "short", "modules"]:
            if state["stale_mod"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"99\tmodule-echo-cancel\tsink_name={noiro_aec.AEC_SINK_NAME} aec_args=noise_suppression=0\n",
                    stderr="",
                )
            if state["loaded"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"42\tmodule-echo-cancel\tsink_name={noiro_aec.AEC_SINK_NAME} aec_args={noiro_aec.AEC_ARGS}\n",
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:1] == ["unload-module"] and args[1] == "99":
            state["stale_mod"] = False
            state["loaded"] = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:3] == ["list", "short", "sinks"]:
            lines = "64\torig_sink\tPipeWire\ts16le 2ch 48000Hz\tRUNNING\n"
            if state["loaded"] or state["stale_mod"]:
                lines += f"70\t{noiro_aec.AEC_SINK_NAME}\tPipeWire\tfloat32le 1ch 48000Hz\tIDLE\n"
            return SimpleNamespace(returncode=0, stdout=lines, stderr="")
        if args[:3] == ["list", "short", "sources"]:
            lines = "67\torig_source\tPipeWire\ts16le 2ch 48000Hz\tRUNNING\n"
            if state["loaded"] or state["stale_mod"]:
                lines += f"71\t{noiro_aec.AEC_SOURCE_NAME}\tPipeWire\tfloat32le 1ch 48000Hz\tIDLE\n"
            return SimpleNamespace(returncode=0, stdout=lines, stderr="")
        if args[:2] == ["load-module", "module-echo-cancel"]:
            state["loaded"] = True
            state["default_sink"] = noiro_aec.AEC_SINK_NAME
            state["default_source"] = noiro_aec.AEC_SOURCE_NAME
            return SimpleNamespace(returncode=0, stdout="42\n", stderr="")
        if args[:1] == ["set-default-sink"]:
            state["default_sink"] = args[1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:1] == ["set-default-source"]:
            state["default_source"] = args[1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unsupported")

    pa_refreshed = {"count": 0}

    def fake_query_devices():
        if pa_refreshed["count"] == 0:
            return [{"name": "default", "max_input_channels": 2, "max_output_channels": 2}]
        return [
            {"name": "default", "max_input_channels": 2, "max_output_channels": 2},
            {"name": noiro_aec.AEC_SINK_NAME, "max_input_channels": 0, "max_output_channels": 1},
            {"name": noiro_aec.AEC_SOURCE_NAME, "max_input_channels": 1, "max_output_channels": 0},
        ]

    monkeypatch.setattr(noiro_aec, "_pactl_run", fake_pactl)
    monkeypatch.setattr(sd, "query_devices", fake_query_devices)
    monkeypatch.setattr(sd, "_terminate", lambda: None, raising=False)
    monkeypatch.setattr(sd, "_initialize", lambda: pa_refreshed.__setitem__("count", pa_refreshed["count"] + 1), raising=False)

    res = noiro_aec.ensure_anubis_aec()
    assert res.active is True
    assert res.output_device == 1
    assert res.input_device == 2
    assert state["default_sink"] == "orig_sink"
    assert state["default_source"] == "orig_source"
    assert ["set-default-sink", "orig_sink"] in state["calls"]
    assert ["set-default-source", "orig_source"] in state["calls"]

    # Stale module args (e.g. noise_suppression=0) must be unloaded and reloaded with current AEC_ARGS
    state["stale_mod"] = True
    state["loaded"] = False
    state["calls"].clear()
    res2 = noiro_aec.ensure_anubis_aec()
    assert res2.active is True
    assert ["unload-module", "99"] in state["calls"]
    assert any(
        c[:2] == ["load-module", "module-echo-cancel"] and f"aec_args={noiro_aec.AEC_ARGS}" in c
        for c in state["calls"]
    )
    assert state["default_sink"] == "orig_sink"
    assert state["default_source"] == "orig_source"


def test_noiro_vad_default_hangover_preserves_mid_sentence_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    monkeypatch.delenv("NOIRO_VAD_HANGOVER_MS", raising=False)
    vad = NoiroVoiceVAD(pre_roll_frames=2, min_utterance_samples=4096, use_silero=False)
    assert vad.hangover_frames == 14

    t = np.arange(1024, dtype=np.float32) / 16000.0
    speech = (1500.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.int16)
    quiet = np.full(1024, 10, dtype=np.int16)

    for _ in range(4):
        assert vad.process_frame(speech) is None
    # Mid-sentence ~640ms pause (10 frames) must keep accumulating
    for _ in range(10):
        assert vad.process_frame(quiet) is None
    assert vad._in_speech is True

    # Resume talking, then complete full 14-frame silence hangover
    for _ in range(3):
        assert vad.process_frame(speech) is None

    emitted = None
    for _ in range(15):
        res = vad.process_frame(quiet)
        if res is not None:
            emitted = res
            break
    assert emitted is not None
    assert len(emitted) >= 18 * 1024


def test_noiro_stt_filters_low_confidence_or_non_speech_even_when_boosted(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from core.noiro_stt import NoiroSTTEngine

    engine = NoiroSTTEngine()
    monkeypatch.setattr(engine, "warmup", lambda: True)

    fake_segments = [
        SimpleNamespace(text="Into weeks.", no_speech_prob=0.72, avg_logprob=-0.4, compression_ratio=1.1),
        SimpleNamespace(text="Hmm", no_speech_prob=0.45, avg_logprob=-1.35, compression_ratio=1.1),
        SimpleNamespace(text="Actual clear sentence.", no_speech_prob=0.10, avg_logprob=-0.25, compression_ratio=1.2),
    ]
    engine._model = SimpleNamespace(transcribe=lambda *a, **kw: (iter(fake_segments), None))

    # Boosted audio peak >= 0.25 must still drop high no_speech / low avg_logprob segments
    loud_audio = np.full(8000, 0.25, dtype=np.float32)
    assert engine.transcribe(loud_audio) == "Actual clear sentence."

    # Exact hallucination on low AC RMS noise drops cleanly even when DC/peak is high
    engine._model = SimpleNamespace(
        transcribe=lambda *a, **kw: (
            iter([SimpleNamespace(text="Bye.", no_speech_prob=0.20, avg_logprob=-0.5, compression_ratio=1.0)]),
            None,
        )
    )
    assert engine.transcribe(loud_audio) == ""


def test_jarvis_live_drops_in_flight_utterance_when_hidden_before_transcribe_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    jl.set_persona("noiro")
    jl._capture_desired = True

    def fake_transcribe(_audio):
        jl._set_audio_capture_enabled(False)
        return "Phantom words after hide."

    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", fake_transcribe)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Post-hide utterance must not query LLM")),
    )
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn_stream",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Post-hide utterance must not query LLM")),
    )

    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert not any("Phantom words" in entry for entry in logged)


def test_noiro_vad_aec_barge_in_ignores_startup_spike_and_interrupts_soft_user_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    vad = NoiroVoiceVAD(use_silero=True, min_utterance_samples=4096, min_voiced_frames=4, hangover_frames=3)
    vad.begin_playback_barge_in()

    t = np.arange(1024, dtype=np.float32) / 16000.0
    # Startup spike ~880 AC RMS must NOT latch max bleed
    spike_frame = (1250.0 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.int16)
    echo_frame = (170.0 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.int16)
    residual_bleed = (500.0 * np.sin(2.0 * np.pi * 260.0 * t)).astype(np.int16)  # ~354 RMS
    user_frame = (965.0 * np.sin(2.0 * np.pi * 320.0 * t)).astype(np.int16)  # ~682 RMS

    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.25)
    assert vad.process_playback_frame(spike_frame, playback_rms=0.12, aec_active=True) is False
    assert vad.process_playback_frame(spike_frame, playback_rms=0.12, aec_active=True) is False

    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.15)
    for _ in range(6):
        assert vad.process_playback_frame(echo_frame, playback_rms=0.18, aec_active=True) is False
    assert vad._bleed_rms <= 600.0

    # Residual speaker bleed (~350 RMS) even with high Silero speech prob must NOT self-trigger
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.85)
    for _ in range(3):
        assert vad.process_playback_frame(residual_bleed, playback_rms=0.18, aec_active=True) is False
    assert vad.is_in_speech is False

    # Normal user speech ~680 RMS with prob=0.78 must trigger on hit #2 with min_voiced_frames satisfied
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.78)
    assert vad.process_playback_frame(user_frame, playback_rms=0.18, aec_active=True) is False
    assert vad.process_playback_frame(user_frame, playback_rms=0.18, aec_active=True) is True
    assert vad.is_in_speech is True
    assert vad._voiced_frames >= vad.min_voiced_frames

    # Silence after short barge-in must finalize cleanly rather than discarding
    quiet = np.full(1024, 5, dtype=np.int16)
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.05)
    emitted = None
    for _ in range(4):
        res = vad.process_frame(quiet)
        if res is not None:
            emitted = res
            break
    assert emitted is not None


def test_jarvis_live_thinking_reiteration_merges_pending_user_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")
    jl._capture_desired = True

    seen_prompts: list[str] = []
    call_idx = {"n": 0}

    def fake_chat(msgs, **kw):
        call_idx["n"] += 1
        prompt = msgs[-1]["content"]
        seen_prompts.append(prompt)
        if call_idx["n"] == 1:
            # Simulate user starting to reiterate during THINKING before Noiro replies
            jl.interrupt_noiro(preserve_vad=True)
            return ("polite_cold", "")
        return ("polite_cold", f"Answered: {prompt}")

    transcripts = iter(["Tell me about batteries.", "I mean lithium ion."])
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: next(transcripts))
    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", fake_chat)

    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert jl._noiro_pending_user_prefix == "Tell me about batteries."

    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert seen_prompts[-1] == "Tell me about batteries. I mean lithium ion."
    assert jl._noiro_pending_user_prefix == ""

    # Stop command also clears pending prefix cleanly
    jl._noiro_pending_user_prefix = "Leftover prefix"
    jl._noiro_pending_user_ts = time.monotonic()
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "Stop.")
    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert jl._noiro_pending_user_prefix == ""


def test_noiro_tools_natural_extraction_and_persona_switch() -> None:
    from core import noiro_tools as nt

    assert nt.extract_noiro_stock_symbol("Could you analyze Nvidia stocks?") == "NVDA"
    assert nt.extract_noiro_stock_symbol("I mean, Nvidia stocks.") == "NVDA"
    assert nt.extract_noiro_stock_symbol("Check Apple stock") == "AAPL"
    assert nt.extract_noiro_stock_symbol("$TSLA stock") == "TSLA"
    assert nt.extract_noiro_stock_symbol("Don't you have access to my stock analyzer?") is None

    sq = nt.extract_noiro_search_query("What do you think about the recent NVIDIA security headlines?")
    assert sq is not None and "NVIDIA security headlines" in sq

    assert nt.extract_noiro_search_query("find flights from Ottawa to Dubai") is None
    assert nt.needs_llm_tool_decision("find flights from Ottawa to Dubai") is False
    assert nc.detect_persona_switch("Okay, you may switch over to Orion now.") == "orion"


def test_noiro_scrape_webpage_ssrf_guard_and_html_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import noiro_tools as nt

    for blocked_url in (
        "http://127.0.0.1:8080/",
        "http://localhost:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ):
        res = nt.scrape_webpage(blocked_url)
        assert res.startswith(("Scrape blocked", "Scrape error")), f"Expected SSRF block for {blocked_url}: {res}"

    import socket

    monkeypatch.setattr(
        nt.socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    sample_html = (
        b"<html><head><title>Example Article</title>"
        b"<script>window.secret='bad';</script><style>body{color:red;}</style>"
        b"</head><body><nav>Menu</nav><main><p>Clean readable body content here.</p></main></body></html>"
    )

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return SimpleNamespace(
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=sample_html,
                encoding="utf-8",
            )

    monkeypatch.setattr(nt.httpx, "Client", FakeClient)
    out = nt.scrape_webpage("https://example.com/news")
    assert "Title: Example Article" in out
    assert "Clean readable body content here." in out
    assert "window.secret" not in out
    assert "color:red" not in out
    assert "Menu" not in out


def test_noiro_plan_tool_calls_and_step_b_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import noiro_tools as nt

    def fake_post(url, json=None, headers=None, timeout=None):
        assert json and json.get("tools")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "get_stock_analysis",
                                        "arguments": '{"symbol": "INTU"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(nc.httpx, "post", fake_post)
    calls = nc.noiro_client.plan_tool_calls([{"role": "user", "content": "Analyze Intuit stock"}], nt.NOIRO_TOOL_SCHEMAS)
    assert calls == [{"name": "get_stock_analysis", "arguments": {"symbol": "INTU"}}]

    stock_calls: list[tuple[str, bool]] = []

    def fake_stock(sym: str, launch_browser: bool = False) -> str:
        stock_calls.append((sym, launch_browser))
        return "INTU: BULLISH | Current Price: $610.00"

    payload, label = nt.resolve_noiro_tool_context(
        "Analyze Intuit earnings and valuation",
        [],
        noiro_client_obj=nc.noiro_client,
        stock_fn=fake_stock,
        ddg_search_fn=lambda q, max_results=5: [],
        format_ddg_fn=lambda q, r: "",
        launch_browser=False,
    )
    assert stock_calls == [("INTU", False)]
    assert label == "stock:INTU"
    assert "INTU: BULLISH | Current Price: $610.00" in payload


def test_desktop_noiro_natural_nvidia_stock_and_scrape_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    import actions.stock_actions as sa
    import actions.web_search as ws

    logged: list[str] = []
    seen_prompts: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    stock_calls: list[tuple[str, bool]] = []

    def fake_stock(sym: str, launch_browser: bool = True) -> str:
        stock_calls.append((sym, launch_browser))
        return "=== Stock Analysis for NVDA ===\nCurrent Price: $138.00\nFINAL OPERATIONAL VERDICT: BULLISH"

    def fake_chat(msgs, **kw):
        seen_prompts.append(msgs[-1]["content"])
        return ("polite_cold", "NVDA sits at $138.00 with a BULLISH verdict.")

    monkeypatch.setattr(sa, "get_stock_analysis", fake_stock)
    monkeypatch.setattr(ws, "_ddg_search", lambda q, max_results=5: [])
    monkeypatch.setattr(ws, "_format_ddg", lambda q, r: "")
    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", fake_chat)

    reply = jl._handle_noiro_desktop_text("Could you analyze Nvidia stocks?", speak_reply=False)
    assert stock_calls == [("NVDA", False)]
    assert "Current Price: $138.00" in seen_prompts[-1]
    assert "NVDA sits at $138.00" in reply


def test_stock_actions_timeout_levels_and_catalysts(monkeypatch: pytest.MonkeyPatch) -> None:
    import actions.stock_actions as sa

    captured_calls: list[dict] = []

    def fake_get(url, timeout=None, **kw):
        captured_calls.append({"url": url, "timeout": timeout})
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {
                "ticker": "NVDA",
                "current_price": 138.81,
                "two_week_low": 124.30,
                "two_week_high": 171.23,
                "macro_regime": "Death Cross (50 < 200)",
                "rsi_14": 34.6,
                "drawdown_2w_pct": -18.9,
                "trailing_stop_level": 134.20,
                "hard_invalidation_level": 122.68,
                "profit_target_t1": 171.23,
                "profit_target_t2": 184.41,
                "news_source": "LOCAL QWEN 9B",
                "news_summary": "3. News-Based Directional Stance: UP (HIGH)",
                "qwen_synthesis": {
                    "key_catalysts": [
                        "[TODAY] IBD: Nvidia accounting adds to stock market concerns.",
                        "[TODAY] GuruFocus: Hidden AI concentration risk vs Anthropic.",
                    ]
                },
                "analysis": "**Final Operational Stance:** BULLISH\nMean reversion setup.",
            },
        )

    monkeypatch.setattr(sa, "ensure_llm_connected", lambda: True)
    monkeypatch.setattr(sa.requests, "get", fake_get)

    report = sa.get_stock_analysis("NVDA", launch_browser=False)
    assert captured_calls[0]["timeout"] == 120
    assert "KEY LEVELS:" in report
    assert "RSI(14): 34.6" in report
    assert "Trailing Stop: $134.20" in report
    assert "Hard Invalidation: $122.68" in report
    assert "KEY NEWS CATALYSTS:" in report
    assert "Nvidia accounting adds to stock market concerns" in report
    assert "Hidden AI concentration risk" in report


def test_noiro_tools_error_guard_and_followup_history_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    import actions.stock_actions as sa
    import actions.web_search as ws
    from core import noiro_tools as nt

    err_prompt = nt._format_stock_payload(
        "Analyze Nvidia stock",
        "NVDA",
        "Sir, the quantitative reasoning model timed out while evaluating the chart.",
    )
    assert "Do NOT invent prices, ranges, or financial advice." in err_prompt

    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: None,
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    monkeypatch.setattr(
        sa,
        "get_stock_analysis",
        lambda sym, launch_browser=False: (
            "=== Stock Analysis for NVDA ===\n"
            "Current Price: $138.81 (2-Week Range: $124.30 - $171.23)\n"
            "KEY LEVELS: RSI(14): 34.6 | Trailing Stop: $134.20 | Hard Invalidation: $122.68\n"
            "FINAL OPERATIONAL VERDICT: BULLISH\n"
            "KEY NEWS CATALYSTS:\n"
            "  - IBD: Nvidia accounting scrutiny headline.\n"
        ),
    )
    monkeypatch.setattr(ws, "_ddg_search", lambda q, max_results=5: [])
    monkeypatch.setattr(ws, "_format_ddg", lambda q, r: "")

    captured_msgs: list[list[dict[str, str]]] = []

    def fake_chat(msgs, **kw):
        captured_msgs.append(list(msgs))
        if len(captured_msgs) == 1:
            return ("polite_cold", "NVDA sits at $138.81 with accounting scrutiny risk.")
        return ("polite_cold", "Trailing stop is $134.20 and IBD noted accounting scrutiny.")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", fake_chat)

    jl._handle_noiro_desktop_text("Analyze Nvidia stocks", speak_reply=False)
    jl._handle_noiro_desktop_text("What specific risk did it flag?", speak_reply=False)

    assert len(captured_msgs) == 2
    followup_history_user = captured_msgs[1][0]["content"]
    assert "$138.81" in followup_history_user
    assert "Trailing Stop: $134.20" in followup_history_user
    assert "Nvidia accounting scrutiny" in followup_history_user


def test_noiro_vad_silero_rejects_low_rms_noise_even_with_high_prob(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    vad = NoiroVoiceVAD(pre_roll_frames=2, hangover_frames=3, min_utterance_samples=4096, use_silero=True)
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.85)

    t = np.arange(1024, dtype=np.float32) / 16000.0
    # Quiet room noise (~75 RMS int16) must NOT enter speech even when Silero fires high prob
    quiet_noise = (106.0 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.int16)
    for _ in range(10):
        assert vad.process_frame(quiet_noise) is None
    assert vad.is_in_speech is False

    # Normal speech (~450 RMS int16) starts, accumulates, and finalizes cleanly on trailing silence
    speech = (640.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.int16)
    for _ in range(5):
        assert vad.process_frame(speech) is None
    assert vad.is_in_speech is True

    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.05)
    quiet = np.full(1024, 5, dtype=np.int16)
    emitted = None
    for _ in range(5):
        res = vad.process_frame(quiet)
        if res is not None:
            emitted = res
            break
    assert emitted is not None
    assert len(emitted) >= 4096


def test_jarvis_live_noise_during_active_tool_does_not_abort_stock_pull(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    jl.set_persona("noiro")
    jl._capture_desired = True

    jl._noiro_tool_active = True
    orig_gen = jl._noiro_turn_gen
    orig_abort = jl._noiro_active_abort

    # Filtered noise returning empty transcript during tool pull must NOT abort or bump generation
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "")
    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert jl._noiro_turn_gen == orig_gen
    assert orig_abort.is_set() is False

    # Explicit "Stop." during active tool pull MUST cancel the running tool
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "Stop.")
    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert orig_abort.is_set() is True


def test_noiro_followup_catalysts_triggers_subject_grounded_web_search_and_scrape() -> None:
    from core import noiro_tools as nt

    history = [
        {
            "role": "user",
            "content": "Analyze NVIDIA stock\n[Tool Context (stock:NVDA)]\nCurrent Price: $138.81",
        },
        {"role": "assistant", "content": "NVDA closed at $138.81."},
    ]

    ddg_queries: list[str] = []
    scraped_urls: list[str] = []

    def fake_ddg(q: str, max_results: int = 5):
        ddg_queries.append(q)
        return [
            {"title": "Ad Link", "snippet": "Ad tracker", "url": "https://www.bing.com/aclick?ld=adtracker"},
            {"title": "NVDA Catalyst 1", "snippet": "Blackwell Ultra ramp", "url": "https://example.com/nvda-1"},
            {"title": "NVDA Catalyst 2", "snippet": "Export rules update", "url": "https://example.com/nvda-2"},
            {"title": "NVDA Catalyst 3", "snippet": "Skipped third scrape", "url": "https://example.com/nvda-3"},
        ]

    def fake_scrape(url: str, **kw) -> str:
        scraped_urls.append(url)
        return f"Full article text from {url}: key NVIDIA catalyst details."

    # Follow-up "What are the new catalysts?" must enrich search query, skip ad URLs, scrape top 2 articles, and never call stock_fn
    payload, label = nt.resolve_noiro_tool_context(
        "What are the new catalysts?",
        history,
        noiro_client_obj=nc.noiro_client,
        stock_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("stock_fn must not re-run on catalysts")),
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, res: "\n".join(r["snippet"] for r in res),
        scrape_fn=fake_scrape,
        scrape_top_search=True,
    )
    assert ddg_queries and ("NVIDIA" in ddg_queries[-1] or "NVDA" in ddg_queries[-1])
    assert "catalysts" in ddg_queries[-1].lower()
    assert ddg_queries[-1] != "What are the new catalysts?"
    assert scraped_urls == ["https://example.com/nvda-1", "https://example.com/nvda-2"]
    assert "Scraped Article Excerpts:" in payload
    assert "Do NOT repeat your previous stock-analyzer overview" in payload
    assert label and label.startswith("search:")

    # Step A3b: "What are the risks and concerns with this?" triggers grounded search + scrape when DDG succeeds
    ddg_queries.clear()
    scraped_urls.clear()
    payload2, label2 = nt.resolve_noiro_tool_context(
        "What are the risks and concerns with this?",
        history,
        noiro_client_obj=nc.noiro_client,
        stock_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("stock_fn must not re-run on risks")),
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, res: "\n".join(r["snippet"] for r in res),
        scrape_fn=fake_scrape,
        scrape_top_search=True,
    )
    assert ddg_queries and ("NVIDIA" in ddg_queries[-1] or "NVDA" in ddg_queries[-1]) and "risks" in ddg_queries[-1].lower()
    assert scraped_urls == ["https://example.com/nvda-1", "https://example.com/nvda-2"]
    assert label2 and label2.startswith("search:")

    # Unrelated follow-up naming another company must NOT inherit NVDA
    ddg_queries.clear()
    nt.resolve_noiro_tool_context(
        "What do you think about the recent AMD security news?",
        history,
        noiro_client_obj=nc.noiro_client,
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, res: "ok",
        scrape_fn=fake_scrape,
        scrape_top_search=False,
    )
    assert ddg_queries and "AMD" in ddg_queries[-1] and "NVDA" not in ddg_queries[-1]

    # Empty DDG results in A3b fall back gracefully to stored history rather than returning empty search
    fallback_payload, fallback_label = nt.resolve_noiro_tool_context(
        "What are the risks and concerns with this?",
        history,
        noiro_client_obj=nc.noiro_client,
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=lambda q, max_results=5: [],
        format_ddg_fn=lambda q, res: "",
        scrape_fn=fake_scrape,
        scrape_top_search=True,
    )
    assert fallback_label is None
    assert fallback_payload == "What are the risks and concerns with this?"

    # Broadened follow-up news regex catches Whisper mishearings like "What other news can list is there?"
    ddg_queries.clear()
    payload3, label3 = nt.resolve_noiro_tool_context(
        "What other news can list is there?",
        history,
        noiro_client_obj=nc.noiro_client,
        stock_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("stock_fn must not re-run")),
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, res: "\n".join(r["snippet"] for r in res),
        scrape_fn=fake_scrape,
        scrape_top_search=False,
    )
    assert ddg_queries and "NVIDIA" in ddg_queries[-1]
    assert label3 and label3.startswith("search:")


def test_noiro_vad_aec_fast_single_frame_stop_and_consonant_dip_barge_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np
    from core.noiro_stt import NoiroVoiceVAD

    t = np.arange(1024, dtype=np.float32) / 16000.0
    echo_frame = (150.0 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.int16)
    residual_bleed = (500.0 * np.sin(2.0 * np.pi * 260.0 * t)).astype(np.int16)  # ~354 RMS
    stop_frame = (1560.0 * np.sin(2.0 * np.pi * 320.0 * t)).astype(np.int16)  # ~1103 RMS
    soft_voice = (965.0 * np.sin(2.0 * np.pi * 320.0 * t)).astype(np.int16)  # ~682 RMS
    consonant_dip = np.full(1024, 5, dtype=np.int16)

    # 1. Residual bleed (~354 RMS, prob=0.85) stays ignored after 8-frame warmup, while crisp "Stop!" (~1100 RMS) triggers on frame 1
    vad = NoiroVoiceVAD(use_silero=True, min_utterance_samples=4096, min_voiced_frames=4, hangover_frames=3)
    vad.begin_playback_barge_in()
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.15)
    for _ in range(8):
        assert vad.process_playback_frame(echo_frame, playback_rms=0.18, aec_active=True) is False
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.85)
    assert vad.process_playback_frame(residual_bleed, playback_rms=0.18, aec_active=True) is False
    monkeypatch.setattr(vad, "_score_silero", lambda f: 0.90)
    assert vad.process_playback_frame(stop_frame, playback_rms=0.18, aec_active=True) is True
    assert vad.is_in_speech is True

    # 2. 2-of-3 window survives a 1-frame voiceless consonant dip (hit -> dip -> hit)
    vad2 = NoiroVoiceVAD(use_silero=True, min_utterance_samples=4096, min_voiced_frames=4, hangover_frames=3)
    vad2.begin_playback_barge_in()
    monkeypatch.setattr(vad2, "_score_silero", lambda f: 0.15)
    for _ in range(8):
        assert vad2.process_playback_frame(echo_frame, playback_rms=0.18, aec_active=True) is False
    monkeypatch.setattr(vad2, "_score_silero", lambda f: 0.75)
    assert vad2.process_playback_frame(soft_voice, playback_rms=0.18, aec_active=True) is False
    monkeypatch.setattr(vad2, "_score_silero", lambda f: 0.12)
    assert vad2.process_playback_frame(consonant_dip, playback_rms=0.18, aec_active=True) is False
    monkeypatch.setattr(vad2, "_score_silero", lambda f: 0.75)
    assert vad2.process_playback_frame(soft_voice, playback_rms=0.18, aec_active=True) is True


def test_noiro_client_stream_breaks_cross_turn_verbatim_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    prior_reply = "NVDA sits at $138.81 with a Death Cross and RSI at 34.6."
    messages = [
        {"role": "user", "content": "Analyze NVDA"},
        {"role": "assistant", "content": prior_reply},
        {"role": "user", "content": "What are the new catalysts?"},
    ]
    sse_tokens = [f"[MOOD: polite_cold] {prior_reply} "]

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

    retry_calls: list[dict] = []
    client = nc.NoiroClient()
    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: FakeStreamResp())

    def fake_retry(msgs, **kw):
        retry_calls.append({"msgs": msgs, "kw": kw})
        return ("polite_cold", "Blackwell Ultra volume ramping is the primary near-term catalyst.")

    monkeypatch.setattr(client, "chat_multi_turn", fake_retry)

    out = list(client.chat_multi_turn_stream(messages))
    assert len(retry_calls) == 1
    assert out == [("polite_cold", "Blackwell Ultra volume ramping is the primary near-term catalyst.")]


def test_noiro_open_public_url_in_browser_ssrf_and_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from core import noiro_tools as nt

    popen_calls: list[list[str]] = []
    monkeypatch.setattr(nt.subprocess, "Popen", lambda argv, **kw: popen_calls.append(list(argv)))

    for bad_url in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://127.0.0.1:8080/secret",
        "http://localhost:8000/",
    ):
        ok, _reason = nt.open_public_url_in_browser(bad_url)
        assert ok is False
    assert popen_calls == []

    monkeypatch.setattr(
        nt.socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    monkeypatch.setattr(nt.shutil, "which", lambda cmd: "/usr/bin/vivaldi" if cmd == "vivaldi" else None)
    monkeypatch.setattr(nt.os.path, "exists", lambda p: p == "/usr/bin/vivaldi")

    ok, launcher = nt.open_public_url_in_browser("https://www.reuters.com/technology/nvidia-update")
    assert ok is True
    assert launcher == "vivaldi"
    assert popen_calls == [["/usr/bin/vivaldi", "https://www.reuters.com/technology/nvidia-update"]]


def test_noiro_desktop_link_opening_and_followup_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import noiro_tools as nt

    opened: list[str] = []
    scraped: list[str] = []
    recent: list[dict[str, str]] = []

    def fake_opener(url: str) -> tuple[bool, str]:
        opened.append(url)
        return True, "vivaldi"

    def fake_scrape(url: str, **kw) -> str:
        scraped.append(url)
        return f"URL: {url}\nTitle: NVIDIA Earnings Release\n\nRecord revenue reported."

    def fake_ddg(q: str, max_results: int = 5):
        return [
            {
                "title": "Reuters — NVIDIA Earnings",
                "href": "https://www.reuters.com/tech/nvda-earnings",
                "body": "Reuters breakdown of NVIDIA data center growth.",
            },
            {
                "title": "CNBC — Chip Outlook",
                "href": "https://www.cnbc.com/tech/nvda-outlook",
                "body": "Analyst commentary on Blackwell margins.",
            },
        ]

    # 1. Explicit URL + browser request scrapes AND opens in browser
    links_1: list[dict[str, str]] = []
    opened_1: list[str] = []
    payload1, label1 = nt.resolve_noiro_tool_context(
        "Go to https://nvidianews.nvidia.com/earnings and show me in my browser",
        [],
        noiro_client_obj=None,
        stock_fn=lambda s, **kw: "",
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, r: "",
        scrape_fn=fake_scrape,
        allow_open_browser=True,
        links_out=links_1,
        opened_urls_out=opened_1,
        open_browser_fn=fake_opener,
    )
    assert label1 == "scrape:https://nvidianews.nvidia.com/earnings"
    assert scraped == ["https://nvidianews.nvidia.com/earnings"]
    assert opened_1 == ["https://nvidianews.nvidia.com/earnings"]
    assert "Opened in the user's browser".lower() in payload1.lower()
    assert links_1[0]["url"] == "https://nvidianews.nvidia.com/earnings"

    # 2. Topic + "in my browser" searches and opens top verified result
    links_2: list[dict[str, str]] = []
    opened_2: list[str] = []
    payload2, label2 = nt.resolve_noiro_tool_context(
        "open the NVIDIA earnings page in my browser",
        [],
        noiro_client_obj=None,
        stock_fn=lambda s, **kw: "",
        ddg_search_fn=fake_ddg,
        format_ddg_fn=lambda q, r: "1. Reuters\nhttps://www.reuters.com/tech/nvda-earnings",
        scrape_fn=fake_scrape,
        allow_open_browser=True,
        links_out=links_2,
        opened_urls_out=opened_2,
        open_browser_fn=fake_opener,
    )
    assert label2 and label2.startswith("search:")
    assert opened_2 == ["https://www.reuters.com/tech/nvda-earnings"]
    assert len(links_2) == 2
    assert "https://www.reuters.com/tech/nvda-earnings" in payload2
    recent = list(links_2)

    # 3. Follow-up "open that link" and "open the CNBC link" resolve from recent_links without re-searching
    def fail_ddg(*a, **kw):
        raise AssertionError("Follow-up on recent_links should not trigger DDG search")

    links_3: list[dict[str, str]] = []
    opened_3: list[str] = []
    _p3, l3 = nt.resolve_noiro_tool_context(
        "open that link",
        [],
        noiro_client_obj=None,
        stock_fn=lambda s, **kw: "",
        ddg_search_fn=fail_ddg,
        format_ddg_fn=lambda q, r: "",
        scrape_fn=fake_scrape,
        allow_open_browser=True,
        recent_links=recent,
        links_out=links_3,
        opened_urls_out=opened_3,
        open_browser_fn=fake_opener,
    )
    assert l3 == "link:https://www.reuters.com/tech/nvda-earnings"
    assert opened_3 == ["https://www.reuters.com/tech/nvda-earnings"]

    links_4: list[dict[str, str]] = []
    opened_4: list[str] = []
    _p4, l4 = nt.resolve_noiro_tool_context(
        "open the CNBC link",
        [],
        noiro_client_obj=None,
        stock_fn=lambda s, **kw: "",
        ddg_search_fn=fail_ddg,
        format_ddg_fn=lambda q, r: "",
        scrape_fn=fake_scrape,
        allow_open_browser=True,
        recent_links=recent,
        links_out=links_4,
        opened_urls_out=opened_4,
        open_browser_fn=fake_opener,
    )
    assert l4 == "link:https://www.cnbc.com/tech/nvda-outlook"
    assert opened_4 == ["https://www.cnbc.com/tech/nvda-outlook"]


def test_dashboard_noiro_returns_web_links_cards_without_host_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_noiro_links")
    da.handle_chat("s_noiro_links", action={"type": "set_persona", "payload": {"persona": "noiro"}}, today=FIXED_TODAY)

    from core import noiro_tools as nt

    monkeypatch.setattr(
        nt,
        "open_public_url_in_browser",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Dashboard must not launch host browser")),
    )
    monkeypatch.setattr(
        da,
        "_ddg_search",
        lambda q, max_results=5: [
            {
                "title": "Reuters — AI Chips",
                "href": "https://www.reuters.com/tech/ai-chips",
                "body": "Latest semiconductor supply notes.",
            }
        ],
    )
    monkeypatch.setattr(da, "_format_ddg", lambda q, r: "Reuters — AI Chips\nhttps://www.reuters.com/tech/ai-chips")
    monkeypatch.setattr(da.noiro_client, "chat_multi_turn", lambda msgs, **kw: ("polite_cold", "Reviewed."))

    # 1. /search produces web_links card
    r_search = da.handle_chat("s_noiro_links", message="/search AI chips", today=FIXED_TODAY)
    assert r_search["card"]["type"] == "web_links"
    assert r_search["card"]["links"][0]["url"] == "https://www.reuters.com/tech/ai-chips"

    # 2. Follow-up "give me that link" returns matching web_links card
    r_follow = da.handle_chat("s_noiro_links", message="give me that link", today=FIXED_TODAY)
    assert r_follow["card"]["type"] == "web_links"
    assert r_follow["card"]["primary_label"] == "Direct Link"
    assert r_follow["card"]["links"][0]["url"] == "https://www.reuters.com/tech/ai-chips"

    # 3. /scrape produces web_links card with scraped URL
    monkeypatch.setattr(da, "scrape_webpage", lambda u, **kw: f"URL: {u}\nTitle: Custom Article\n\nBody text.")
    r_scrape = da.handle_chat("s_noiro_links", message="/scrape https://example.com/post", today=FIXED_TODAY)
    assert r_scrape["status"] == "running"
    t_scrape = _wait_for_task(r_scrape["task_id"])
    assert t_scrape["result"]["card"]["type"] == "web_links"
    assert t_scrape["result"]["card"]["links"][0]["url"] == "https://example.com/post"

    # 4. /stock produces TradingView + Yahoo Finance links
    monkeypatch.setattr(da, "get_stock_analysis", lambda sym, launch_browser=False: "=== STOCK ANALYSIS ===\nNVDA: BULLISH")
    r_stock = da.handle_chat("s_noiro_links", message="/stock NVDA", today=FIXED_TODAY)
    assert r_stock["status"] == "running"
    t_stock = _wait_for_task(r_stock["task_id"])
    urls = [item["url"] for item in t_stock["result"]["card"]["links"]]
    assert "https://www.tradingview.com/symbols/NVDA/" in urls
    assert "https://finance.yahoo.com/quote/NVDA/" in urls


def test_noiro_natural_link_phrasings_extraction() -> None:
    from core import noiro_tools as nt

    cases = [
        ("link me to NVIDIA earnings", "NVIDIA earnings"),
        ("can you link me a page about Blackwell GPUs", "Blackwell GPUs"),
        ("point me to the PyTorch install page", "PyTorch install page"),
        ("find me an article about AI chips", "AI chips"),
        ("share a link to FastAPI docs", "FastAPI docs"),
    ]
    for msg, expected in cases:
        assert nt.wants_direct_link(msg) is True, msg
        assert nt.extract_noiro_search_query(msg) == expected, msg
    assert nt.needs_llm_tool_decision("Listen to the input link.") is False


def test_ddg_search_retries_backend_on_empty_results(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types
    from actions import web_search as ws

    calls: list[str | None] = []

    class FakeDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, q: str, max_results: int = 6, backend: str | None = None):
            calls.append(backend)
            if backend is None:
                return []
            if backend == "html":
                return [
                    {
                        "title": "NVIDIA Newsroom",
                        "href": "https://nvidianews.nvidia.com/",
                        "body": "Official press releases.",
                    }
                ]
            return []

    fake_mod = types.ModuleType("ddgs")
    fake_mod.DDGS = FakeDDGS  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ddgs", fake_mod)

    res = ws._ddg_search("NVIDIA official newsroom", max_results=3)
    assert calls == [None, "html"]
    assert len(res) == 1
    assert res[0]["url"] == "https://nvidianews.nvidia.com/"


def test_ensure_anubis_aec_retries_portaudio_until_visible_and_respects_allow_reinit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import types
    from core import noiro_aec as na

    monkeypatch.setattr(na.sys, "platform", "linux")
    monkeypatch.setenv("ANUBIS_PIPEWIRE_AEC", "1")
    monkeypatch.setattr(
        na,
        "_pactl_run",
        lambda args, timeout=3.0: SimpleNamespace(
            returncode=0,
            stdout=(
                "Default Sink: desk_sink\nDefault Source: mic_src\n"
                if args == ["info"]
                else (
                    f"10\t{na.AEC_SINK_NAME}\n11\t{na.AEC_SOURCE_NAME}\n"
                    if args[:2] == ["list", "short"]
                    else f"5\tmodule-echo-cancel\tsink_name={na.AEC_SINK_NAME} aec_args={na.AEC_ARGS}\n"
                )
            ),
            stderr="",
        ),
    )

    state = {"reinit_count": 0}

    def fake_terminate():
        pass

    def fake_initialize():
        state["reinit_count"] += 1

    def fake_query_devices():
        if state["reinit_count"] < 2:
            return [{"name": "default", "max_input_channels": 2, "max_output_channels": 2}]
        return [
            {"name": na.AEC_SINK_NAME, "max_input_channels": 0, "max_output_channels": 1},
            {"name": na.AEC_SOURCE_NAME, "max_input_channels": 1, "max_output_channels": 0},
        ]

    fake_sd = types.ModuleType("sounddevice")
    fake_sd._terminate = fake_terminate  # type: ignore[attr-defined]
    fake_sd._initialize = fake_initialize  # type: ignore[attr-defined]
    fake_sd.query_devices = fake_query_devices  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    # 1. allow_reinit=False skips reinit and returns active=False cleanly
    res_no_reinit = na.ensure_anubis_aec(enable=True, allow_reinit=False)
    assert res_no_reinit.active is False
    assert state["reinit_count"] == 0

    # 2. allow_reinit=True retries until PortAudio exposes AEC nodes
    res_ok = na.ensure_anubis_aec(
        enable=True, allow_reinit=True, portaudio_retries=4, retry_delay=0.0
    )
    assert res_ok.active is True
    assert state["reinit_count"] == 2
    assert res_ok.input_device == 1
    assert res_ok.output_device == 0


def test_noiro_set_persona_requests_aec_rebind_when_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main as anubis_main
    from core.noiro_aec import AecDevices

    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: None,
    )
    jl = anubis_main.JarvisLive(fake_ui)
    assert jl._aec_active is False
    assert jl._noiro_voice_barge_in is False

    wake_calls: list[str] = []
    jl._loop = SimpleNamespace(call_soon_threadsafe=lambda fn: wake_calls.append("wake") or fn())
    jl._capture_wakeup = SimpleNamespace(set=lambda: wake_calls.append("set"))

    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)

    jl.set_persona("noiro")
    assert jl._aec_rebind_needed is True
    assert "wake" in wake_calls and "set" in wake_calls

    monkeypatch.setattr(
        anubis_main,
        "ensure_anubis_aec",
        lambda allow_reinit=True: AecDevices(
            active=True,
            input_device=22,
            output_device=13,
            sink_name="anubis_aec_sink",
            source_name="anubis_aec_source",
            reason="ok",
        ),
    )
    assert jl._init_audio_aec(allow_reinit=True) is True
    assert jl._aec_active is True
    assert jl._aec_input_device == 22
    assert jl._aec_output_device == 13
    assert jl._noiro_voice_barge_in is True


def test_desktop_tool_chatter_ignored_and_hallucinated_example_scrape_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np
    from core import noiro_tools as nt

    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: None,
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    jl.set_persona("noiro")
    jl._capture_desired = True

    jl._noiro_tool_active = True
    orig_gen = jl._noiro_turn_gen
    orig_abort = jl._noiro_active_abort

    # Casual chatter during an active tool pull must NOT abort the tool or bump generation
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "Just gonna get some shit.")
    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert jl._noiro_turn_gen == orig_gen
    assert orig_abort.is_set() is False

    # Persona switch during active tool pull MUST cancel and switch back to Orion
    switch_calls: list[str] = []
    monkeypatch.setattr(jl, "set_persona", lambda p: switch_calls.append(p) or "")
    monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda audio: "Back to Orion.")
    jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
    assert orig_abort.is_set() is True
    assert switch_calls == ["orion"]

    # Step B blocks LLM-hallucinated placeholder scrape_webpage("https://www.example.com")
    scraped_urls: list[str] = []

    class FakeToolPlanner:
        def plan_tool_calls(self, msgs, schemas):
            return [{"name": "scrape_webpage", "arguments": {"url": "https://www.example.com"}}]

    payload, label = nt.resolve_noiro_tool_context(
        "Tell me about the latest Tesla articles.",
        [],
        noiro_client_obj=FakeToolPlanner(),
        stock_fn=lambda s, **kw: "",
        ddg_search_fn=lambda q, max_results=5: [],
        format_ddg_fn=lambda q, r: "",
        scrape_fn=lambda u, **kw: scraped_urls.append(u) or "bad",
    )
    assert scraped_urls == []
    assert label is None
    assert payload == "Tell me about the latest Tesla articles."


def test_desktop_noiro_and_orion_suppress_raw_urls_and_open_browser_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from actions import stock_actions as sa
    from actions import web_search as ws
    from core import noiro_tools as nt

    # 1. Desktop Noiro suppresses URLs in HUD logs/prompts and opens browser on "pull up the web result"
    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    monkeypatch.setattr(
        sa,
        "get_stock_analysis",
        lambda sym, launch_browser=False: "=== Stock Analysis for TSLA ===\nCurrent Price: $350.00",
    )
    monkeypatch.setattr(
        ws,
        "_ddg_search",
        lambda q, max_results=5: [
            {
                "title": "Reuters — Tesla Update",
                "url": "https://www.reuters.com/business/autos-transportation/tesla-update",
                "snippet": "Latest delivery numbers.",
            }
        ],
    )
    monkeypatch.setattr(
        ws,
        "_format_ddg",
        lambda q, r: "Reuters — Tesla Update\nhttps://www.reuters.com/business/autos-transportation/tesla-update",
    )
    monkeypatch.setattr(
        nt,
        "scrape_webpage",
        lambda u, **kw: f"URL: {u}\nTitle: Reuters — Tesla Update\n\nDelivery numbers.",
    )

    seen_prompts: list[str] = []
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda msgs, **kw: seen_prompts.append(msgs[-1]["content"]) or ("polite_cold", "Done."),
    )
    noiro_opened: list[str] = []
    monkeypatch.setattr(
        nt,
        "open_public_url_in_browser",
        lambda url: noiro_opened.append(url) or (True, "vivaldi"),
    )

    jl._handle_noiro_desktop_text("Could you analyze Tesla stocks?", speak_reply=False)
    assert noiro_opened == []
    assert not any("http://" in line or "https://" in line or "Direct link:" in line for line in logged)

    jl._handle_noiro_desktop_text("What is the latest Tesla news?", speak_reply=False)
    assert "Do NOT output, print, or read raw URLs" in seen_prompts[-1]
    assert noiro_opened == []

    logged.clear()
    jl._handle_noiro_desktop_text("Pull up the web result", speak_reply=False)
    assert noiro_opened == ["https://www.reuters.com/business/autos-transportation/tesla-update"]
    assert not any("http://" in line or "https://" in line for line in logged)

    # 2. Desktop Orion web_search does not auto-open or log [Link] URLs by default, opens on open_browser/mode
    ws._LAST_WEB_RESULTS = []
    orion_logs: list[str] = []
    orion_opened: list[str] = []
    monkeypatch.setattr(
        nt,
        "open_public_url_in_browser",
        lambda url: orion_opened.append(url) or (True, "vivaldi"),
    )
    from or_client import client as or_client

    monkeypatch.setattr(or_client, "chat", lambda prompt, system="", **kw: "Tesla deliveries topped estimates.")

    player = SimpleNamespace(write_log=lambda txt: orion_logs.append(txt))
    ans1 = ws.web_search({"query": "latest Tesla deliveries"}, player=player)
    assert ans1 == "Tesla deliveries topped estimates."
    assert orion_opened == []
    assert not any(line.startswith("[Link]") or "http://" in line or "https://" in line for line in orion_logs)

    ans2 = ws.web_search({"mode": "open_browser"}, player=player)
    assert orion_opened == ["https://www.reuters.com/business/autos-transportation/tesla-update"]
    assert "Opened Reuters" in ans2
    assert "https://" not in ans2


def test_post_tool_synthesis_ignores_background_chatter_and_allows_explicit_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np
    from actions import stock_actions as sa

    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: True)
    jl.set_persona("noiro")
    jl._capture_desired = True

    monkeypatch.setattr(
        sa,
        "get_stock_analysis",
        lambda sym, launch_browser=False: "=== Stock Analysis for TSLA ===\nCurrent Price: $350.00",
    )

    synth_state: dict[str, object] = {}

    def fake_stream(msgs, abort_event=None):
        # During tool synthesis, _noiro_tool_active MUST still be True
        assert jl._noiro_tool_active is True
        synth_state["gen"] = jl._noiro_turn_gen
        synth_state["abort"] = abort_event

        # 1. Empty transcript never bumps turn generation or aborts
        monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda _a: "")
        jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
        assert jl._noiro_turn_gen == synth_state["gen"]
        assert abort_event is not None and abort_event.is_set() is False

        # 2. Background chatter during post-tool Qwen synthesis must NOT abort
        monkeypatch.setattr(
            anubis_main.noiro_stt,
            "transcribe",
            lambda _a: "One single bite, one tiny iOS setting.",
        )
        jl._handle_noiro_voice_utterance(np.zeros(4800, dtype=np.float32))
        assert jl._noiro_turn_gen == synth_state["gen"]
        assert abort_event.is_set() is False
        yield ("polite_cold", "TSLA closed at $350.00.")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn_stream", fake_stream)
    monkeypatch.setattr(
        anubis_main.noiro_voice,
        "speak_sentence_stream",
        lambda stream, on_start=None, on_end=None, abort_event=None: (
            list(stream),
            on_start() if on_start else None,
            on_end() if on_end else None,
            True,
        )[-1],
    )

    reply = jl._handle_noiro_desktop_text("Analyze Tesla stocks", speak_reply=True)
    assert reply == "TSLA closed at $350.00."
    assert jl._noiro_tool_active is False
    assert any("Noiro: TSLA closed at $350.00." in x for x in logged)

    # 3. Explicit "Stop." during tool synthesis MUST still cancel cleanly
    logged.clear()
    stop_abort_seen: list[bool] = []

    def fake_stream_stop(msgs, abort_event=None):
        import threading

        assert jl._noiro_tool_active is True
        monkeypatch.setattr(anubis_main.noiro_stt, "transcribe", lambda _a: "Stop.")
        t = threading.Thread(
            target=jl._handle_noiro_voice_utterance,
            args=(np.zeros(4800, dtype=np.float32),),
            daemon=True,
        )
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive()
        stop_abort_seen.append(bool(abort_event and abort_event.is_set()))
        yield ("polite_cold", "On")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn_stream", fake_stream_stop)
    monkeypatch.setattr(
        anubis_main.noiro_voice,
        "speak_sentence_stream",
        lambda stream, on_start=None, on_end=None, abort_event=None: (list(stream), False)[-1],
    )
    cancelled_reply = jl._handle_noiro_desktop_text("Analyze Tesla stocks", speak_reply=True)
    assert stop_abort_seen == [True]
    assert cancelled_reply == ""
    assert jl._noiro_tool_active is False
    assert not any(entry.startswith("Noiro:") for entry in logged)


def test_noiro_go_to_web_result_negation_guard_prefix_reset_and_barge_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from core import noiro_tools as nt

    # 1. "go to that web result" and "Then go to that." match wants_browser_open & resolve recent_links[0]
    recent = [
        {
            "title": "Alphabet 90-day catalyst watch",
            "url": "https://www.reuters.com/markets/googl-catalyst",
            "domain": "reuters.com",
            "snippet": "Citi put Alphabet on a 90-day catalyst watch.",
        }
    ]
    assert nt.wants_browser_open("Noiro, could you go to that web result?") is True
    assert nt.wants_browser_open("Then go to that.") is True
    assert nt.wants_browser_open("You didn't go to that web result.") is False

    opened: list[str] = []
    for phrase in ("Noiro, could you go to that web result?", "Then go to that."):
        opened_turn: list[str] = []
        payload, label = nt.resolve_noiro_tool_context(
            phrase,
            [],
            noiro_client_obj=None,
            stock_fn=lambda s, **kw: "",
            ddg_search_fn=lambda q, max_results=5: [],
            format_ddg_fn=lambda q, r: "",
            scrape_fn=lambda u, **kw: "",
            allow_open_browser=True,
            desktop_mode=True,
            recent_links=recent,
            opened_urls_out=opened_turn,
            open_browser_fn=lambda u: opened.append(u) or (True, "vivaldi"),
        )
        assert label == "link:https://www.reuters.com/markets/googl-catalyst"
        assert opened_turn == ["https://www.reuters.com/markets/googl-catalyst"]
        assert "Desktop voice mode" in payload
    assert opened == [
        "https://www.reuters.com/markets/googl-catalyst",
        "https://www.reuters.com/markets/googl-catalyst",
    ]

    # 2. Fresh self-contained command does not inherit stale misheard prefix, and barge-in mid-speech still logs reply
    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: True)
    jl.set_persona("noiro")
    jl._capture_desired = True
    jl._noiro_recent_links = list(recent)
    jl._noiro_pending_user_prefix = "Could you go to that word?"
    jl._noiro_pending_user_ts = time.monotonic()

    seen_user_prompts: list[str] = []
    monkeypatch.setattr(
        nt,
        "open_public_url_in_browser",
        lambda u: (True, "vivaldi"),
    )

    def fake_stream_barged(msgs, abort_event=None):
        seen_user_prompts.append(msgs[-1]["content"])
        yield ("polite_cold", "Alphabet article pulled up cleanly.")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn_stream", fake_stream_barged)

    def fake_speak_barged(stream, on_start=None, on_end=None, abort_event=None):
        list(stream)
        if on_start:
            on_start()
        if abort_event is not None:
            abort_event.set()  # simulate user interrupting mid-sentence
        if on_end:
            on_end()
        return False  # speak_sentence_stream returns False when aborted after starting

    monkeypatch.setattr(anubis_main.noiro_voice, "speak_sentence_stream", fake_speak_barged)

    my_gen, my_abort = jl._begin_noiro_turn()
    jl._dispatch_noiro_transcript_locked("Noiro, could you go to that web result?", my_gen, my_abort)
    assert seen_user_prompts and "Could you go to that word?" not in seen_user_prompts[-1]
    assert "User request: Noiro, could you go to that web result?" in seen_user_prompts[-1]
    assert any(entry == "Noiro: Alphabet article pulled up cleanly." for entry in logged)


def test_noiro_news_query_cleanup_forum_demotion_and_reply_ranked_followup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from actions import web_search as ws
    from core import noiro_tools as nt

    # 1. Conversational news query cleanup strips spoken filler & preserves stock-news intent
    q_clean = nt.extract_noiro_search_query(
        "Could you tell me the catalyst for an NVIDIA, like any new catalyst"
    )
    assert q_clean is not None
    low_q = q_clean.lower()
    assert "could you tell me" not in low_q
    assert "like any" not in low_q
    assert low_q.count("catalyst") == 1
    assert "nvidia" in low_q
    assert "stock news" in low_q

    q_sec = nt.extract_noiro_search_query(
        "What do you think about the recent NVIDIA security headlines?"
    )
    assert q_sec is not None and "NVIDIA security headlines" in q_sec

    # 2. run_web_search filters ad click links and demotes forums/drivers below real news articles
    mixed_results = [
        {
            "title": "What's Happening with NVIDIA? Ad",
            "url": "https://www.bing.com/aclick?ld=xyz&u=aHR0cHM6Ly9leGFtcGxlLmNvbQ==",
            "snippet": "Sponsored ad.",
        },
        {
            "title": "Catylist Control Center | NVIDIA GeForce Forums",
            "url": "https://www.nvidia.com/en-us/geforce/forums/geforce-graphics-cards/5/124583/catylist-control-center/",
            "snippet": "Legacy driver catalyst control center forum discussion.",
        },
        {
            "title": "Download The Official NVIDIA Drivers | NVIDIA",
            "url": "https://www.nvidia.com/en-us/drivers/",
            "snippet": "Official GPU drivers.",
        },
        {
            "title": "Massive Catalyst: Nvidia Could Surge 75 Percent in 2026",
            "url": "https://www.fool.com/investing/2025/12/20/massive-catalyst-nvidia/",
            "snippet": "AI chip demand could accelerate earnings growth.",
        },
        {
            "title": "This could be the next catalyst for Nvidia stock, according to BofA",
            "url": "https://www.investing.com/news/stock-market-news/nvidia-catalyst-bofa-4637723",
            "snippet": "Bank of America analyst Vivek Arya highlights cash returns as Nvidia's next catalyst.",
        },
    ]
    news_links: list[dict[str, str]] = []
    nt.run_web_search(
        q_clean,
        ddg_search_fn=lambda q, max_results=5: list(mixed_results),
        format_ddg_fn=ws._format_ddg,
        scrape_top=False,
        links_out=news_links,
    )
    news_urls = [item["url"] for item in news_links]
    assert not any("bing.com/aclick" in u for u in news_urls)
    assert news_urls[:2] == [
        "https://www.fool.com/investing/2025/12/20/massive-catalyst-nvidia/",
        "https://www.investing.com/news/stock-market-news/nvidia-catalyst-bofa-4637723",
    ]

    # Explicit driver queries keep official driver link first
    driver_links: list[dict[str, str]] = []
    nt.run_web_search(
        "NVIDIA GeForce driver download",
        ddg_search_fn=lambda q, max_results=5: [mixed_results[2], mixed_results[3]],
        format_ddg_fn=ws._format_ddg,
        scrape_top=False,
        links_out=driver_links,
    )
    assert driver_links[0]["url"] == "https://www.nvidia.com/en-us/drivers/"

    # 3. Reply-aware ranking elevates the exact article Noiro summarized
    reply_text = (
        "Ramping up cash returns to shareholders could be the next re-rating catalyst for Nvidia, "
        "Bank of America analysts led by Vivek Arya said Monday."
    )
    ranked = nt.rank_links_for_reply(news_links, reply_text)
    assert ranked[0]["url"] == "https://www.investing.com/news/stock-market-news/nvidia-catalyst-bofa-4637723"
    assert nt.wants_browser_open("Go to that news in the web.") is True

    # 4. End-to-end desktop Noiro flow: Turn 1 interrupted mid-speech -> Turn 2 opens summarized article
    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: True)
    jl.set_persona("noiro")
    jl._capture_desired = True

    monkeypatch.setattr(
        ws,
        "_ddg_search",
        lambda q, max_results=5: [mixed_results[1], mixed_results[3], mixed_results[4]],
    )
    monkeypatch.setattr(
        nt,
        "scrape_webpage",
        lambda u, **kw: f"URL: {u}\nTitle: Mocked\n\nMocked body",
    )
    opened_urls: list[str] = []
    monkeypatch.setattr(
        nt,
        "open_public_url_in_browser",
        lambda u: opened_urls.append(u) or (True, "vivaldi"),
    )

    turn_num = {"i": 0}

    def fake_stream_news(msgs, abort_event=None):
        turn_num["i"] += 1
        if turn_num["i"] == 1:
            yield ("polite_cold", reply_text)
        else:
            yield ("polite_cold", "Pulled up the Bank of America article in your browser.")

    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn_stream", fake_stream_news)

    def fake_speak_news(stream, on_start=None, on_end=None, abort_event=None):
        list(stream)
        if on_start:
            on_start()
        if turn_num["i"] == 1 and abort_event is not None:
            abort_event.set()
            if on_end:
                on_end()
            return False
        if on_end:
            on_end()
        return True

    monkeypatch.setattr(anubis_main.noiro_voice, "speak_sentence_stream", fake_speak_news)

    gen1, abort1 = jl._begin_noiro_turn()
    jl._dispatch_noiro_transcript_locked(
        "Could you tell me the catalyst for an NVIDIA, like any new catalyst",
        gen1,
        abort1,
    )
    assert jl._noiro_recent_links[0]["url"] == (
        "https://www.investing.com/news/stock-market-news/nvidia-catalyst-bofa-4637723"
    )

    gen2, abort2 = jl._begin_noiro_turn()
    jl._dispatch_noiro_transcript_locked("Go to that news in the web.", gen2, abort2)
    assert opened_urls == [
        "https://www.investing.com/news/stock-market-news/nvidia-catalyst-bofa-4637723"
    ]
    assert any(entry == "SYS: Opened investing.com in browser." for entry in logged)
    assert not any("nvidia.com" in u for u in opened_urls)


def test_noiro_no_unsolicited_browser_open_and_followup_website_after_normal_inquiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from actions import web_search as ws
    from core import noiro_tools as nt

    # 1. User rule: "tell me..." / "look up..." speak only; "pull up..." / "show them to me" open browser
    q_tell = "Tell me any news catalyst on Nvidia"
    q_lookup = "Could you look up recent catalysts for news on Nvidia stocks?"
    q_sourdough = "What are the recent ways of baking sourdough bread?"
    for q in (q_tell, q_lookup, q_sourdough):
        assert nt.wants_browser_open(q) is False, q
        assert nt.extract_noiro_stock_symbol(q) is None, q

    for open_phrase in (
        "Could you pull up these news data?",
        "Pull up Nvidia news catalysts",
        "Okay, yeah, show them to me.",
        "Okay, yeah, show them to me in my browser.",
        "Show it to me",
        "Could you go to that exact website where you got this information from?",
        "Pull up the web result",
        "Pull it up",
    ):
        assert nt.wants_browser_open(open_phrase) is True, open_phrase

    assert nt.extract_noiro_stock_symbol("Could you analyze Nvidia stocks?") == "NVDA"
    extracted_sd = nt.extract_noiro_search_query(q_sourdough)
    assert extracted_sd is not None and "sourdough" in extracted_sd.lower()

    # 2. Corporate newsroom homepages (nvidianews.nvidia.com) are demoted behind financial news articles
    mixed_nv_links: list[dict[str, str]] = []
    nt.run_web_search(
        "NVIDIA stock news",
        ddg_search_fn=lambda q, max_results=5: [
            {
                "title": "Latest News | NVIDIA Newsroom",
                "url": "https://nvidianews.nvidia.com/news/latest",
                "snippet": "Wildfire crop satellite data press releases.",
            },
            {
                "title": "Shares slip in Asia, Nvidia saga keeps focus on AI risk",
                "url": "https://finance.yahoo.com/markets/stocks/articles/asia-shares-nvda-123.html",
                "snippet": "Taiwan stocks tumble 5% amid shipment reviews.",
            },
        ],
        format_ddg_fn=ws._format_ddg,
        scrape_top=False,
        links_out=mixed_nv_links,
    )
    assert mixed_nv_links[0]["url"] == "https://finance.yahoo.com/markets/stocks/articles/asia-shares-nvda-123.html"

    # 3. End-to-end desktop flow
    logged: list[str] = []
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: logged.append(txt),
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    search_queries: list[str] = []

    def fake_ddg(q: str, max_results: int = 5):
        search_queries.append(q)
        ql = q.lower()
        if "slips in asia" in ql or "financing angst" in ql:
            return [
                {
                    "title": "Shares slip in Asia, Nvidia saga keeps focus on AI risk",
                    "url": "https://finance.yahoo.com/markets/stocks/articles/asia-shares-nvda-123.html",
                    "snippet": "Taiwan stocks tumble 5% amid shipment reviews.",
                }
            ]
        if "sourdough" in ql:
            return [
                {
                    "title": "Modern Sourdough Baking Methods",
                    "url": "https://www.seriouseats.com/sourdough-methods",
                    "snippet": "Autolyse and cold retard techniques.",
                }
            ]
        if "rust" in ql or "borrow" in ql:
            return [
                {
                    "title": "References and Borrowing - The Rust Programming Language",
                    "url": "https://doc.rust-lang.org/book/ch04-02-references-and-borrowing.html",
                    "snippet": "How Rust's borrow checker enforces ownership rules.",
                }
            ]
        return [
            {
                "title": "Latest News | NVIDIA Newsroom",
                "url": "https://nvidianews.nvidia.com/news/latest",
                "snippet": "Wildfire crop satellite data press releases.",
            },
            {
                "title": "Nvidia Stock Catalysts This Week",
                "url": "https://www.reuters.com/technology/nvda-week-catalysts",
                "snippet": "Quarterly datacenter catalysts for NVIDIA.",
            },
        ]

    monkeypatch.setattr(ws, "_ddg_search", fake_ddg)
    monkeypatch.setattr(
        anubis_main,
        "get_stock_analysis",
        lambda sym, launch_browser=False: "=== STOCK ANALYSIS: NVDA ===",
        raising=False,
    )
    import actions.stock_actions as sa
    monkeypatch.setattr(sa, "get_stock_analysis", lambda sym, launch_browser=False: "=== STOCK ANALYSIS: NVDA ===")
    monkeypatch.setattr(nt, "scrape_webpage", lambda u, **kw: f"URL: {u}\nTitle: Mocked\n\nBody")
    opened: list[str] = []
    monkeypatch.setattr(nt, "open_public_url_in_browser", lambda u: opened.append(u) or (True, "vivaldi"))

    reply_box = {"text": "Reviewed and answered."}
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "chat_multi_turn",
        lambda msgs: ("polite_cold", reply_box["text"]),
    )

    # Turn A: "look up recent catalysts for news on Nvidia stocks" -> web search only, NO browser launch
    jl._handle_noiro_desktop_text(q_lookup, speak_reply=False)
    assert opened == []
    assert jl._noiro_recent_links[0]["url"] == "https://www.reuters.com/technology/nvda-week-catalysts"

    # Follow-ups "Okay, yeah, show them to me." & "... in my browser." open recent_links[0] WITHOUT re-searching DDG
    ddg_count_before = len(search_queries)
    for followup in (
        "Okay, yeah, show them to me.",
        "Okay, yeah, show them to me in my browser.",
        "Could you go to that exact website where you got this information from?",
    ):
        opened.clear()
        jl._handle_noiro_desktop_text(followup, speak_reply=False)
        assert opened == ["https://www.reuters.com/technology/nvda-week-catalysts"], followup
    assert len(search_queries) == ddg_count_before

    # Turn B: "Tell me any news catalyst on Nvidia" -> speak only, NO browser launch
    opened.clear()
    jl._handle_noiro_desktop_text(q_tell, speak_reply=False)
    assert opened == []

    # Turn C: After stock:NVDA turn with headline reply, "Could you pull up these news data?"
    # searches the headline (NOT "NVIDIA Could you pull up these news data") and opens financial news (NOT TradingView)
    with jl._noiro_lock:
        jl._noiro_history.clear()
    reply_box["text"] = "Nvidia slips in Asia as AI financing angst persists. Taiwan stocks tumble 5% amid shipment reviews."
    jl._handle_noiro_desktop_text("Could you analyze NVDA stock?", speak_reply=False)
    assert opened == []
    search_queries.clear()
    reply_box["text"] = "Opened the Yahoo Finance report."
    jl._handle_noiro_desktop_text("Could you pull up these news data?", speak_reply=False)
    assert search_queries and "pull up" not in search_queries[-1].lower()
    assert "slips in asia" in search_queries[-1].lower()
    assert opened == ["https://finance.yahoo.com/markets/stocks/articles/asia-shares-nvda-123.html"]

    # Turn D: Sourdough recent ways -> no browser open; follow-up opens sourdough
    opened.clear()
    jl._handle_noiro_desktop_text(q_sourdough, speak_reply=False)
    assert opened == []
    jl._handle_noiro_desktop_text("Could you go to a website for that?", speak_reply=False)
    assert opened == ["https://www.seriouseats.com/sourdough-methods"]

    # Turn E: Non-tool inquiry clears stale links, then bare follow-up + explicit topic follow-up open Rust docs
    opened.clear()
    jl._handle_noiro_desktop_text("How does Rust borrow checking work?", speak_reply=False)
    assert jl._noiro_recent_links == []
    assert opened == []
    jl._handle_noiro_desktop_text("Could you go to a website for that?", speak_reply=False)
    assert opened == ["https://doc.rust-lang.org/book/ch04-02-references-and-borrowing.html"]

    opened.clear()
    jl._noiro_recent_links = [
        {
            "title": "Nvidia Stock Catalysts This Week",
            "url": "https://www.reuters.com/technology/nvda-week-catalysts",
            "domain": "reuters.com",
            "snippet": "Quarterly datacenter catalysts for NVIDIA.",
        }
    ]
    jl._handle_noiro_desktop_text(
        "Could you go where you got this information about Rust borrow checking?",
        speak_reply=False,
    )
    assert opened == ["https://doc.rust-lang.org/book/ch04-02-references-and-borrowing.html"]


def test_noiro_self_echo_fuzzy_rejection_and_news_catalyst_self_correction() -> None:
    from core import noiro_tools as nt

    # Fuzzy self-echoes observed from residual USB-dock AEC bleed must be suppressed
    assert nc.is_noiro_self_echo(
        "Cattle mock.",
        "Cattle markets show similar volatility patterns, with key resistance around $0.78.",
    ) is True
    assert nc.is_noiro_self_echo(
        "Cattle mop.",
        "[CATTLE MOCK] The volatility in cattle futures mirrors the erratic swings seen in tech sectors.",
    ) is True
    assert nc.is_noiro_self_echo(
        "Cattle mop.",
        "The cattle market shows signs of instability, with volatility clustering around $0.65.",
    ) is True
    assert nc.is_noiro_self_echo(
        "And you scale it.",
        "The new scalar list on Nvidia shows volatility clustering around $0.65.",
    ) is True

    # Real user commands & inquiries must NOT be suppressed
    spoken = "News catalysts for Nvidia include regulatory scrutiny, supply chain disruptions, and shifts in AI demand."
    assert nc.is_noiro_self_echo("Stop.", spoken) is False
    assert nc.is_noiro_self_echo("Back to Orion", spoken) is False
    assert nc.is_noiro_self_echo("Tell me more about it.", spoken) is False
    assert nc.is_noiro_self_echo("What about Apple?", spoken) is False
    assert nc.is_noiro_self_echo("Go to that news in the web.", spoken) is False
    assert nc.is_noiro_self_echo("Check Tesla stock.", spoken) is False

    # Spoken self-correction: "Scaling. No, I mean news catalysts in Nvidia."
    q = nt.extract_noiro_search_query("Scaling. No, I mean news catalysts in Nvidia.")
    assert q is not None
    assert "news catalysts" in q.lower()
    assert "nvidia" in q.lower()
    assert "scaling" not in q.lower()



def test_noiro_google_images_direct_url_and_wrong_url_rejection_breaks_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from actions import web_search as ws
    from core import noiro_tools as nt

    cat_url = "https://www.google.com/search?tbm=isch&q=cat"

    # 1-3. Direct results URLs for image / on-Google asks; normal page asks are untouched
    assert nt._build_direct_browser_search_url("Pull up cat images in Google.")["url"] == cat_url
    assert nt._build_direct_browser_search_url("Pull up cat images in the browser.")["url"] == cat_url
    assert (
        nt._build_direct_browser_search_url("Pull up Python dataclasses on Google.")["url"]
        == "https://www.google.com/search?q=Python+dataclasses"
    )
    assert nt._build_direct_browser_search_url("open the NVIDIA earnings page in my browser") is None
    assert nt._build_direct_browser_search_url("Could you pull up these news data?") is None
    assert nt._build_direct_browser_search_url("Tell me about cat images") is None

    # 4. Bare search-engine homepages are demoted
    assert nt._is_low_signal_news_url("https://images.google.com/") is True
    assert nt._is_low_signal_news_url("https://www.google.com/") is True
    assert nt._is_low_signal_news_url(cat_url) is False

    # 5. Rejecting a bad link evicts it
    bad = [{"url": "https://images.google.com/", "domain": "images.google.com", "title": "Google Images", "snippet": ""}]
    assert nt.should_clear_recent_links("No, you just pulled up a google.com.", bad) is True

    # End-to-end desktop flow: no DDG needed, no homepage loop
    fake_ui = SimpleNamespace(
        muted=False,
        on_text_command=None,
        on_persona_toggle=None,
        on_interrupt=None,
        set_persona=lambda p: None,
        set_state=lambda s: None,
        write_log=lambda txt: None,
    )
    jl = anubis_main.JarvisLive(fake_ui)
    monkeypatch.setattr(
        anubis_main.noiro_client,
        "check_health",
        lambda timeout=1.5: {"online": True, "url": "http://127.0.0.1:8080/v1", "model": "m"},
    )
    monkeypatch.setattr(anubis_main.noiro_stt, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "warmup", lambda: False)
    monkeypatch.setattr(anubis_main.noiro_voice, "is_available", lambda: False)
    jl.set_persona("noiro")

    def fail_ddg(*a, **kw):
        raise AssertionError("Image/on-Google asks must not hit DDG")

    monkeypatch.setattr(ws, "_ddg_search", fail_ddg)
    opened: list[str] = []
    monkeypatch.setattr(nt, "open_public_url_in_browser", lambda u: opened.append(u) or (True, "vivaldi"))
    monkeypatch.setattr(anubis_main.noiro_client, "chat_multi_turn", lambda msgs: ("polite_cold", "Done."))

    jl._handle_noiro_desktop_text("Pull up cat images in Google.", speak_reply=False)
    assert opened == [cat_url]

    # Simulate the old bad state, then the user rejects it
    jl._noiro_recent_links = list(bad)
    jl._handle_noiro_desktop_text("No, you just pulled up a google.com.", speak_reply=False)
    assert jl._noiro_recent_links == []

    opened.clear()
    jl._handle_noiro_desktop_text("Okay, can you pull that up?", speak_reply=False)
    assert opened == [cat_url]
    assert "https://images.google.com/" not in opened


def test_noiro_aec_preimport_node_provisioning_before_portaudio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import noiro_aec as na
    from core import noiro_tools as nt

    monkeypatch.setattr(na.sys, "platform", "linux")
    monkeypatch.setenv("ANUBIS_PIPEWIRE_AEC", "1")
    monkeypatch.setattr(na.time, "sleep", lambda _s: None)

    state = {
        "info_attempts": 0,
        "loaded": False,
        "default_sink": "desk_sink",
        "default_source": "mic_src",
        "calls": [],
    }

    def fake_pactl(args: list[str], timeout: float = 3.0) -> SimpleNamespace | None:
        state["calls"].append(list(args))
        if args == ["info"]:
            state["info_attempts"] += 1
            if state["info_attempts"] < 2:
                return None  # simulate PipeWire still waking up on initial boot attempt
            return SimpleNamespace(
                returncode=0,
                stdout=f"Default Sink: {state['default_sink']}\nDefault Source: {state['default_source']}\n",
                stderr="",
            )
        if args == ["list", "short", "sinks"]:
            out = (
                f"67\t{na.AEC_SINK_NAME}\tPipeWire\n"
                if state["loaded"]
                else "67\tdesk_sink\tPipeWire\n"
            )
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if args == ["list", "short", "sources"]:
            out = (
                f"62\t{na.AEC_SOURCE_NAME}\tPipeWire\n"
                if state["loaded"]
                else "62\tmic_src\tPipeWire\n"
            )
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if args[:2] == ["load-module", "module-echo-cancel"]:
            state["loaded"] = True
            state["default_sink"] = na.AEC_SINK_NAME
            state["default_source"] = na.AEC_SOURCE_NAME
            return SimpleNamespace(returncode=0, stdout="123\n", stderr="")
        if args[0] == "set-default-sink":
            state["default_sink"] = args[1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "set-default-source":
            state["default_source"] = args[1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(na, "_pactl_run", fake_pactl)

    ok, reason = na.ensure_anubis_aec_nodes(pactl_wait_sec=0.5)
    assert ok is True
    assert reason == "ok"
    assert state["info_attempts"] >= 2
    assert state["loaded"] is True
    assert state["default_sink"] == "desk_sink"
    assert state["default_source"] == "mic_src"

    main_src = (ANUBIS_DIR / "main.py").read_text(encoding="utf-8")
    assert main_src.index("ensure_anubis_aec_nodes") < main_src.index("import sounddevice as sd")

    cleaned_q = nt._clean_live_search_query("So what are the news catalysts?")
    assert cleaned_q == "news catalysts"


def test_noiro_stt_small_en_cuda_fallback_soft_limit_trim_and_barge_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types
    import numpy as np
    from core.noiro_stt import NoiroSTTEngine, NoiroVoiceVAD

    # 1. NoiroSTTEngine defaults to small.en on CUDA (int8_float16) and falls back cleanly to CPU (int8)
    #    both when WhisperModel constructor fails and when CUDA inference probe raises RuntimeError.
    monkeypatch.delenv("NOIRO_WHISPER_MODEL", raising=False)
    monkeypatch.delenv("NOIRO_WHISPER_DEVICE", raising=False)
    monkeypatch.delenv("NOIRO_WHISPER_COMPUTE_TYPE", raising=False)

    calls: list[tuple[str, str, str]] = []
    mode = {"behavior": "cuda_ok"}

    class FakeModel:
        def __init__(self, name: str, **kw):
            dev = kw.get("device", "")
            comp = kw.get("compute_type", "")
            calls.append((name, dev, comp))
            if dev == "cuda" and mode["behavior"] == "ctor_fail":
                raise RuntimeError("CUDA out of memory")
            self.dev = dev

        def transcribe(self, audio, **kw):
            if self.dev == "cuda" and mode["behavior"] == "probe_fail":
                raise RuntimeError("Library libcublas.so.12 is not found")
            return ([SimpleNamespace(text="hello", no_speech_prob=0.05, avg_logprob=-0.2, compression_ratio=1.0)], None)

    fake_fw = types.ModuleType("faster_whisper")
    fake_fw.WhisperModel = FakeModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)

    fake_ct2 = types.ModuleType("ctranslate2")
    fake_ct2.get_cuda_device_count = lambda: 1  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)

    eng1 = NoiroSTTEngine(model_dir=tmp_path / "w1")
    monkeypatch.setattr(eng1, "is_available", lambda: True)
    assert eng1.warmup() is True
    assert eng1._active_device == "cuda"
    assert calls[-1] == ("small.en", "cuda", "int8_float16")

    calls.clear()
    mode["behavior"] = "ctor_fail"
    eng2 = NoiroSTTEngine(model_dir=tmp_path / "w2")
    monkeypatch.setattr(eng2, "is_available", lambda: True)
    assert eng2.warmup() is True
    assert eng2._active_device == "cpu"
    assert calls == [("small.en", "cuda", "int8_float16"), ("small.en", "cpu", "int8")]

    calls.clear()
    mode["behavior"] = "probe_fail"
    eng3 = NoiroSTTEngine(model_dir=tmp_path / "w3")
    monkeypatch.setattr(eng3, "is_available", lambda: True)
    assert eng3.warmup() is True
    assert eng3._active_device == "cpu"
    assert calls == [("small.en", "cuda", "int8_float16"), ("small.en", "cpu", "int8")]

    # 2. _boost_and_soft_limit_mic keeps quiet signals linear (2.5x) and soft-limits peaks < 31500
    raw = np.array([1000.0, -1000.0, 25000.0, -25000.0], dtype=np.float32)
    out = anubis_main._boost_and_soft_limit_mic(raw)
    assert out[0] == 2500 and out[1] == -2500
    assert 30000 < out[2] < 31500
    assert -31500 < out[3] < -30000

    # 3. Trailing hangover silence is trimmed to <= 4 silent frames while keeping >= min_utterance_samples
    vad = NoiroVoiceVAD(pre_roll_frames=2, hangover_frames=12, min_utterance_samples=4096, use_silero=False)
    t = np.arange(1024, dtype=np.float32) / 16000.0
    speech = (1500.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.int16)
    quiet = np.full(1024, 10, dtype=np.int16)
    for _ in range(5):
        assert vad.process_frame(speech) is None
    emitted = None
    for _ in range(13):
        res = vad.process_frame(quiet)
        if res is not None:
            emitted = res
            break
    assert emitted is not None
    # 2 pre-roll + 5 speech + <= 4 trailing silence = 11 frames max (<< 19 untrimmed)
    assert 4096 <= len(emitted) <= 11 * 1024

    # 4. Garbled "<word>, stop" pauses only during barge-in while compound nouns stay guarded
    assert nc.is_noiro_stop_command("News, stop.", from_barge_in=True) is True
    assert nc.is_noiro_stop_command("News, stop.", from_barge_in=False) is False
    assert nc.is_noiro_stop_command("bus stop", from_barge_in=True) is False


def test_noiro_extract_stock_symbol_slash_and_company_names() -> None:
    from core import noiro_tools as nt

    assert nt.extract_noiro_stock_symbol("/stock NVDA") == "NVDA"
    assert nt.extract_noiro_stock_symbol("/stock aapl") == "AAPL"
    assert nt.extract_noiro_stock_symbol("/stock $TSLA") == "TSLA"
    assert nt.extract_noiro_stock_symbol("/stock BRK.B") == "BRK.B"
    assert nt.extract_noiro_stock_symbol("/stock BTC-USD") == "BTC-USD"
    assert nt.extract_noiro_stock_symbol("/stock nvidia") == "NVDA"
    assert nt.extract_noiro_stock_symbol("/stock") is None
    assert nt.extract_noiro_stock_symbol("/stock invalid!") is None
    assert nt.extract_noiro_stock_symbol("/stock BAD!") is None


def test_desktop_orion_text_command_stock_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    from actions import stock_actions as sa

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
    assert jl._active_persona == "orion"
    jl._send_text_reliable = lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("Gemini Live must not receive raw /stock command")
    )

    stock_calls: list[tuple[str, bool]] = []

    def fake_stock(sym: str, launch_browser: bool = True) -> str:
        stock_calls.append((sym, launch_browser))
        return f"=== Stock Analysis for {sym} ===\nFINAL OPERATIONAL VERDICT: ACCUMULATE"

    monkeypatch.setattr(sa, "get_stock_analysis", fake_stock)

    jl._on_text_command("/stock aapl")
    deadline = time.time() + 2.0
    while not stock_calls and time.time() < deadline:
        time.sleep(0.02)
    assert stock_calls == [("AAPL", True)]
    assert any("Stock Analysis for AAPL" in line for line in logged)

    logged.clear()
    jl._handle_orion_desktop_stock("/stock")
    assert any("Usage: /stock <TICKER>" in line for line in logged)

    logged.clear()
    jl._handle_orion_desktop_stock("/stock invalid!")
    assert any("Invalid ticker" in line for line in logged)


def test_load_noiro_config_precedence_and_normalization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for var in ("NOIRO_LLM_URL", "LOCAL_LLM_URL", "NOIRO_LLM_MODEL", "LOCAL_LLM_MODEL", "NOIRO_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    cfg_path = tmp_path / "api_keys.json"
    monkeypatch.setattr(nc, "API_KEY_PATH", cfg_path)

    # Defaults when neither env vars nor api_keys.json exist
    assert nc.load_noiro_config() == {
        "url": "http://127.0.0.1:8080/v1",
        "model": "local-model",
        "api_key": "none",
    }

    # remote_llm_host normalization (bare host:port, trailing slash, existing scheme / /v1)
    cfg_path.write_text(json.dumps({"remote_llm_host": "host:8080/"}), encoding="utf-8")
    assert nc.load_noiro_config()["url"] == "http://host:8080/v1"

    cfg_path.write_text(json.dumps({"remote_llm_host": "https://host:8080/v1/"}), encoding="utf-8")
    assert nc.load_noiro_config()["url"] == "https://host:8080/v1"

    # local_llm_* < noiro_llm_* < LOCAL_LLM_* < NOIRO_LLM_*
    cfg_path.write_text(
        json.dumps({
            "remote_llm_host": "host:8080",
            "local_llm_url": "http://local-cfg:8080/v1/",
            "local_llm_model": "cfg-local-model",
            "local_llm_api_key": "cfg-key",
        }),
        encoding="utf-8",
    )
    assert nc.load_noiro_config() == {
        "url": "http://local-cfg:8080/v1",
        "model": "cfg-local-model",
        "api_key": "cfg-key",
    }

    cfg_path.write_text(
        json.dumps({
            "remote_llm_host": "host:8080",
            "local_llm_url": "http://local-cfg:8080/v1",
            "noiro_llm_url": "http://noiro-cfg:8080/v1/",
            "local_llm_model": "cfg-local-model",
            "noiro_llm_model": "cfg-noiro-model",
        }),
        encoding="utf-8",
    )
    cfg = nc.load_noiro_config()
    assert cfg["url"] == "http://noiro-cfg:8080/v1"
    assert cfg["model"] == "cfg-noiro-model"

    monkeypatch.setenv("LOCAL_LLM_URL", "http://env-local:8080/v1/")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "env-local-model")
    cfg = nc.load_noiro_config()
    assert cfg["url"] == "http://env-local:8080/v1"
    assert cfg["model"] == "env-local-model"

    monkeypatch.setenv("NOIRO_LLM_URL", "http://env-noiro:8080/v1/")
    monkeypatch.setenv("NOIRO_LLM_MODEL", "env-noiro-model")
    monkeypatch.setenv("NOIRO_API_KEY", "env-key")
    assert nc.load_noiro_config() == {
        "url": "http://env-noiro:8080/v1",
        "model": "env-noiro-model",
        "api_key": "env-key",
    }
