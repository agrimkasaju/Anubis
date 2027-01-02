"""Tests for AEC noise suppression, hardened VAD/STT, expanded Noiro stop commands, and Orion full-duplex interrupts."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

ANUBIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ANUBIS_DIR not in sys.path:
    sys.path.insert(0, ANUBIS_DIR)


def test_aec_enables_noise_suppression():
    from core.noiro_aec import AEC_ARGS

    assert "noise_suppression=1" in AEC_ARGS
    assert "high_pass_filter=1" in AEC_ARGS


def test_vad_continuation_enforces_rms_floor_against_hum():
    from core.noiro_stt import NoiroVoiceVAD

    vad = NoiroVoiceVAD(
        pre_roll_frames=2,
        hangover_frames=4,
        min_speech_rms=180.0,
        min_utterance_samples=2048,
        use_silero=True,
    )
    # Stub Silero to return 0.75 on loud speech and 0.42 (>= end_threshold 0.35) on quiet hum
    vad._silero_sess = object()
    vad._score_silero = lambda f: 0.75 if vad.compute_ac_rms(f) >= 200.0 else 0.42

    t = np.arange(1024, dtype=np.float32) / 16000.0
    speech = (1200.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.int16)
    hum = (30.0 * np.sin(2.0 * np.pi * 120.0 * t)).astype(np.int16)  # RMS ~21 < cont_rms_floor

    for _ in range(4):
        assert vad.process_frame(speech) is None
    assert vad._in_speech is True

    emitted = None
    for _ in range(6):
        res = vad.process_frame(hum)
        if res is not None:
            emitted = res
            break
    assert emitted is not None


def test_stt_uses_local_files_only_when_cached_and_enables_vad_filter(tmp_path, monkeypatch):
    from core.noiro_stt import NoiroSTTEngine

    snap_dir = tmp_path / "models--Systran--faster-whisper-small.en" / "snapshots" / "abc123"
    snap_dir.mkdir(parents=True)

    captured_init: list[dict] = []
    captured_transcribe: list[dict] = []

    class _FakeWhisperModel:
        def __init__(self, model_name, **kwargs):
            captured_init.append({"model_name": model_name, **kwargs})

        def transcribe(self, audio, **kwargs):
            captured_transcribe.append(kwargs)
            segs = [
                SimpleNamespace(text="Ghost hum.", no_speech_prob=0.62, avg_logprob=-0.4, compression_ratio=1.1),
                SimpleNamespace(text="Repeat loop", no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=2.3),
                SimpleNamespace(text="Clean speech.", no_speech_prob=0.1, avg_logprob=-0.25, compression_ratio=1.1),
            ]
            return segs, None

    import types
    fake_fw = types.ModuleType("faster_whisper")
    fake_fw.WhisperModel = _FakeWhisperModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)
    monkeypatch.setenv("NOIRO_WHISPER_DEVICE", "cpu")

    engine = NoiroSTTEngine(model_dir=tmp_path)
    monkeypatch.setattr(engine, "is_available", lambda: True)
    assert engine.warmup() is True
    assert captured_init[0].get("local_files_only") is True

    audio = np.full(4000, 0.2, dtype=np.float32)
    text = engine.transcribe(audio)
    assert text == "Clean speech."
    assert captured_transcribe[0]["vad_filter"] is True
    assert captured_transcribe[0]["beam_size"] == 2
    assert captured_transcribe[0]["condition_on_previous_text"] is False


def test_expanded_noiro_stop_commands():
    from noiro_client import is_noiro_stop_command

    for phrase in (
        "No, no, no, no, no, no.",
        "Mute yourself.",
        "Okay, I'll let it go, I'll let it go. Okay, stop.",
        "stop",
        "be quiet",
    ):
        assert is_noiro_stop_command(phrase) is True, f"Expected True for {phrase!r}"

    for non_stop in ("don't stop", "bus stop", "how do I stop a router?"):
        assert is_noiro_stop_command(non_stop) is False, f"Expected False for {non_stop!r}"


def test_orion_interrupt_aborts_playback_mid_chunk_and_clears_cooldown():
    import main as anubis_main

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = True
    live._is_thinking = False
    live._mic_unmute_after = time.monotonic() + 10.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.4
    live._active_persona = "orion"
    live.out_queue = None
    live.audio_in_queue = asyncio.Queue()
    live.audio_in_queue.put_nowait(b"\x01\x02" * 100)

    aborted_streams: list[str] = []
    written_chunks: list[int] = []

    class _FakeStream:
        def write(self, data):
            written_chunks.append(len(data))
            # Abort after first 25 ms sub-chunk
            live.interrupt_orion()

        def abort(self):
            aborted_streams.append("abort")

    live._out_stream = _FakeStream()
    levels: list[tuple] = []
    live.ui = SimpleNamespace(
        muted=False,
        set_state=lambda s: None,
        set_audio_level=lambda lv, lo, mi, hi: levels.append((lv, lo, mi, hi)),
    )

    pcm = b"\x10\x00" * 3000  # 6000 bytes = 5 x 1200-byte sub-chunks
    live._write_pcm_with_metering(live._out_stream, pcm)

    assert len(written_chunks) == 1
    assert live._orion_playback_abort.is_set()
    assert aborted_streams == ["abort"]
    assert live.audio_in_queue.empty()
    assert live._mic_unmute_after == 0.0
    assert live._is_speaking is False
    assert levels[-1] == (0.0, 0.0, 0.0, 0.0)


def test_orion_config_enables_start_of_activity_interrupts(monkeypatch):
    import main as anubis_main

    live = object.__new__(anubis_main.JarvisLive)
    live._active_persona = "orion"
    live._affective_dialog_override = None
    monkeypatch.setattr(anubis_main, "load_memory", lambda: {})
    monkeypatch.setattr(anubis_main, "format_memory_for_prompt", lambda m: "")
    monkeypatch.setattr(anubis_main, "get_orion_voice", lambda: "Orion")
    monkeypatch.setattr(anubis_main, "get_orion_language_code", lambda: "")
    monkeypatch.setattr(anubis_main, "get_orion_accent_style", lambda: "")
    monkeypatch.setattr(anubis_main, "get_orion_live_temperature", lambda: 0.7)
    monkeypatch.setattr(anubis_main, "get_orion_affective_dialog", lambda: False)

    cfg = live._build_config()
    ri = getattr(cfg, "realtime_input_config", None)
    assert ri is not None
    assert ri.activity_handling == anubis_main.types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    assert ri.automatic_activity_detection.disabled is False


def test_ui_escape_and_visage_click_interrupt_orion_when_speaking():
    from PyQt6.QtWidgets import QApplication
    from ui import MainWindow

    app = QApplication.instance() or QApplication([])
    win = MainWindow("")
    win._apply_persona("orion")
    win._apply_state("SPEAKING")

    calls: list[str] = []
    win.on_interrupt = lambda: calls.append("interrupted")

    win._handle_escape()
    win._on_visage_clicked()
    assert calls == ["interrupted", "interrupted"]
    win.close()


@pytest.mark.asyncio
async def test_play_audio_survives_stream_abort_and_plays_next_turn(monkeypatch):
    import main as anubis_main

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = False
    live._is_thinking = False
    live._is_playing_chunk = False
    live._turn_complete = False
    live._mic_unmute_after = 0.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.0
    live._aec_active = True
    live._aec_output_device = None
    live._active_persona = "orion"
    live.out_queue = None
    live.audio_in_queue = asyncio.Queue()
    live.ui = SimpleNamespace(muted=False, set_state=lambda s: None, set_audio_level=lambda *a: None)

    played_turn2: list[bytes] = []

    class _FakeStream:
        def __init__(self):
            self.active = True
            self.turn = 1

        def start(self):
            self.active = True

        def abort(self):
            self.active = False

        def stop(self):
            self.active = False

        def close(self):
            self.active = False

        def write(self, data):
            if self.turn == 1:
                live.interrupt_orion()
                raise RuntimeError("Stream is stopped [PaErrorCode -9983]")
            played_turn2.append(bytes(data))

    fake_stream = _FakeStream()
    live._out_stream = fake_stream

    task = asyncio.create_task(live._play_audio())
    try:
        # Turn 1: aborted mid-write with PaErrorCode -9983
        await live.audio_in_queue.put(b"\x01\x00" * 600)
        await asyncio.sleep(0.05)
        assert live._orion_playback_abort.is_set()
        assert not task.done(), "_play_audio() must stay alive after stream abort"

        # Turn 2: abort cleared, stream restarts and plays next turn cleanly
        fake_stream.turn = 2
        live._orion_playback_abort.clear()
        await live.audio_in_queue.put(b"\x02\x00" * 600)
        await asyncio.sleep(0.05)
        assert played_turn2 == [b"\x02\x00" * 600]
        assert fake_stream.active is True
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_shutdown_orion_blocked_on_stop_interrupt_but_allowed_on_explicit_exit(monkeypatch):
    import main as anubis_main

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = True
    live._is_thinking = False
    live._mic_unmute_after = 0.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.0
    live._last_orion_interrupt_ts = 0.0
    live._last_orion_user_transcript = "Stop."
    live._active_persona = "orion"
    live._is_shutting_down = False
    live.out_queue = None
    live.audio_in_queue = asyncio.Queue()
    live._out_stream = None
    live.ui = SimpleNamespace(
        muted=False,
        set_state=lambda s: None,
        set_audio_level=lambda *a: None,
        write_log=lambda *a: None,
    )

    fc = SimpleNamespace(id="fc-1", name="shutdown_orion", args={})

    # 1. Blocked when user said "Stop."
    resp1 = await live._execute_tool(fc)
    assert live._is_shutting_down is False
    assert "staying online" in resp1.response["result"].lower()

    # 2. Blocked right after barge-in interrupt without explicit exit phrasing
    live._last_orion_user_transcript = "Hold on a second"
    live.interrupt_orion()
    resp2 = await live._execute_tool(fc)
    assert live._is_shutting_down is False
    assert "staying online" in resp2.response["result"].lower()

    # 3. Allowed on explicit exit request (stub os._exit and speak)
    live._last_orion_user_transcript = "Shut down Orion."
    live._last_orion_interrupt_ts = 0.0
    monkeypatch.setattr(live, "speak", lambda *a, **kw: None)
    monkeypatch.setattr(os, "_exit", lambda code: None)
    resp3 = await live._execute_tool(fc)
    assert live._is_shutting_down is True
    assert resp3.response["result"] == "Shutting down..."


@pytest.mark.asyncio
async def test_local_barge_in_suppresses_stale_audio_and_preserves_out_queue(monkeypatch):
    import main as anubis_main
    import core.live_response_guard as lrg

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = True
    live._is_thinking = False
    live._is_playing_chunk = False
    live._turn_complete = False
    live._spoke_before_tool_call = True
    live._memory_tool_used_this_turn = False
    live._mic_unmute_after = 0.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.4
    live._last_orion_interrupt_ts = 0.0
    live._orion_suppress_stale_audio = False
    live._orion_suppress_last_ts = 0.0
    live._last_orion_user_transcript = ""
    live._active_persona = "orion"
    live._out_stream = None
    live.audio_in_queue = asyncio.Queue()
    live.out_queue = asyncio.Queue()
    live._noiro_vad = SimpleNamespace(begin_playback_barge_in=lambda: None)
    live.ui = SimpleNamespace(
        muted=False,
        set_state=lambda s: None,
        set_audio_level=lambda *a: None,
        write_log=lambda *a: None,
    )
    live.session = object()

    # Simulate local VAD barge-in mid-turn: aborts playback, arms suppression, queues user "yes" audio
    live.interrupt_orion(cancel_dangerous=False, suppress_stale_audio=True)
    live.out_queue.put_nowait({"data": b"yes-audio", "mime_type": "audio/pcm;rate=16000"})
    assert live._orion_suppress_stale_audio is True
    assert live._orion_playback_abort.is_set()

    def _msg(data=None, interrupted=False, out_text=None, in_text=None, turn_complete=False):
        sc = SimpleNamespace(
            interrupted=interrupted,
            model_turn=None,
            output_transcription=SimpleNamespace(text=out_text) if out_text else None,
            input_transcription=SimpleNamespace(text=in_text) if in_text else None,
            turn_complete=turn_complete,
        )
        return SimpleNamespace(data=data, server_content=sc, tool_call=None)

    # Batch 1: stale in-flight audio & output_transcription arrive before server sc.interrupted;
    # input_transcription ("yes") must still be recorded, and out_queue must NOT be flushed.
    batch1 = [
        _msg(data=b"stale-tail-1"),
        _msg(out_text="to shut down the computer?"),
        _msg(in_text="yes"),
        _msg(interrupted=True),
    ]
    batch2 = [
        _msg(data=b"new-turn-audio"),
        _msg(turn_complete=True),
    ]
    calls = 0

    async def _fake_guard(session):
        nonlocal calls
        calls += 1
        if calls == 1:
            for item in batch1:
                yield item
        elif calls == 2:
            # Verify before new-turn audio starts that stale packets did NOT flush user's "yes"
            assert not live.out_queue.empty()
            assert live.out_queue.get_nowait()["data"] == b"yes-audio"
            assert live.audio_in_queue.empty()
            for item in batch2:
                yield item
        else:
            raise asyncio.CancelledError()

    monkeypatch.setattr(lrg, "live_response_guard", _fake_guard)

    with pytest.raises(asyncio.CancelledError):
        await live._receive_audio()

    # Stale tail was dropped, and new-turn audio after sc.interrupted was played
    queued_in = []
    while not live.audio_in_queue.empty():
        queued_in.append(live.audio_in_queue.get_nowait())
    assert queued_in == [b"new-turn-audio"]
    assert live._last_orion_user_transcript == "yes"
    assert live._orion_suppress_stale_audio is False


def test_interrupt_orion_when_turn_already_complete_does_not_arm_suppression():
    import main as anubis_main

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = True
    live._is_thinking = False
    live._turn_complete = True
    live._mic_unmute_after = 0.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.2
    live._last_orion_interrupt_ts = 0.0
    live._orion_suppress_stale_audio = False
    live._orion_suppress_last_ts = 0.0
    live._out_stream = None
    live.audio_in_queue = asyncio.Queue()
    live.ui = SimpleNamespace(muted=False, set_state=lambda s: None, set_audio_level=lambda *a: None)

    live.interrupt_orion(cancel_dangerous=False, suppress_stale_audio=True)
    assert live._orion_suppress_stale_audio is False


def test_voice_barge_in_preserves_pending_dangerous_action_but_ui_interrupt_cancels():
    import main as anubis_main
    from actions import computer_settings as cs

    cs._PENDING_CONFIRMATION.clear()
    cs._PENDING_CONFIRMATION["shutdown"] = 100.0

    live = object.__new__(anubis_main.JarvisLive)
    live._speaking_lock = threading.Lock()
    live._is_speaking = True
    live._is_thinking = False
    live._turn_complete = False
    live._mic_unmute_after = 0.0
    live._orion_playback_abort = threading.Event()
    live._orion_playback_rms = 0.0
    live._last_orion_interrupt_ts = 0.0
    live._orion_suppress_stale_audio = False
    live._orion_suppress_last_ts = 0.0
    live._out_stream = None
    live._active_persona = "orion"
    live.audio_in_queue = asyncio.Queue()
    live.ui = SimpleNamespace(muted=False, set_state=lambda s: None, set_audio_level=lambda *a: None)

    try:
        # Voice barge-in preserves pending confirmation
        live.interrupt_orion(cancel_dangerous=False, suppress_stale_audio=True)
        assert "shutdown" in cs._PENDING_CONFIRMATION

        # Explicit UI / stop interrupt cancels pending confirmation
        live.interrupt_active()
        assert cs._PENDING_CONFIRMATION == {}
    finally:
        cs._PENDING_CONFIRMATION.clear()
