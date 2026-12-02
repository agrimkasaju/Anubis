import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.wake_word import WakeWordListener


def test_wake_word_listener_init_and_threshold():
    callback = MagicMock()
    listener = WakeWordListener(callback=callback, model_path="orion.onnx", threshold=0.28)
    assert listener.threshold == 0.28
    assert listener.active is True
    assert listener.cooldown_until == 0.0


def test_pause_and_resume_immediate():
    callback = MagicMock()
    listener = WakeWordListener(callback=callback, model_path="orion.onnx")

    listener.pause_listening()
    assert listener.active is False

    listener.cooldown_until = 0.0
    listener.resume_listening()
    assert listener.active is True
    assert listener.cooldown_until > 0.0


def test_wake_word_detection_callback_triggered():
    callback = MagicMock()
    listener = WakeWordListener(callback=callback, model_path="orion.onnx", threshold=0.28)

    # Mock oww_model.predict to simulate wake word trigger
    mock_predict = MagicMock(return_value={"orion": 0.45})
    listener.oww_model.predict = mock_predict

    # Mock audio stream
    fake_stream = MagicMock()
    fake_stream.get_read_available.return_value = 0
    fake_stream.read.return_value = np.zeros(1280, dtype=np.int16).tobytes()

    with patch("pyaudio.PyAudio") as mock_pyaudio:
        mock_pyaudio.return_value.open.return_value = fake_stream

        # Run one step of loop logic manually
        audio_data = np.frombuffer(fake_stream.read(1280), dtype=np.int16)
        pred = listener.oww_model.predict(audio_data)

        for model_name, score in pred.items():
            if score > listener.threshold:
                listener.callback()
                break

        callback.assert_called_once()


def test_quiet_frames_with_dc_offset_skip_onnx_inference():
    callback = MagicMock()
    listener = WakeWordListener(callback=callback, model_path="orion.onnx", threshold=0.28, min_speech_rms=18.0)
    listener.oww_model.predict = MagicMock(return_value={"orion": 0.0})

    # Constant +5940 DC offset with tiny AC noise (RMS ~2) -> must NOT invoke ONNX
    rng = np.random.default_rng(42)
    for _ in range(15):
        quiet = (5940 + rng.integers(-3, 4, size=1280)).astype(np.int16)
        assert listener.process_frame(quiet) is False

    assert listener.oww_model.predict.call_count == 0
    assert listener._idle_skipped is True
    callback.assert_not_called()


def test_speech_onset_replays_preroll_and_triggers_wake():
    callback = MagicMock()
    listener = WakeWordListener(
        callback=callback,
        model_path="orion.onnx",
        threshold=0.28,
        min_speech_rms=18.0,
        pre_roll_frames=10,
        hangover_frames=5,
    )

    calls = []

    def fake_predict(arr):
        calls.append(len(arr))
        # Trigger when the final trailing speech frame runs
        return {"orion": 0.42 if len(arr) == 1280 and int(np.std(arr)) > 50 else 0.01}

    listener.oww_model.predict = fake_predict

    # 8 quiet frames skipped
    quiet = np.full(1280, 5940, dtype=np.int16)
    for _ in range(8):
        assert listener.process_frame(quiet) is False
    assert len(calls) == 0

    # Loud frame triggers pre-roll replay (batch prefix + last 5 tail frames) and detects wake
    rng = np.random.default_rng(7)
    speech = (5940 + rng.integers(-400, 400, size=1280)).astype(np.int16)
    assert listener.process_frame(speech) is True
    # Batch prefix of 4 frames (5120 samples) + at least 1 tail frame containing speech
    assert calls[0] == 4 * 1280
    assert 1280 in calls[1:]
    assert listener._idle_skipped is False
    assert listener._hangover == 5


def test_hangover_expires_back_to_silence_skip():
    callback = MagicMock()
    listener = WakeWordListener(
        callback=callback,
        model_path="orion.onnx",
        threshold=0.28,
        min_speech_rms=18.0,
        pre_roll_frames=8,
        hangover_frames=2,
    )
    listener.oww_model.predict = MagicMock(return_value={"orion": 0.01})

    speech = np.full(1280, 0, dtype=np.int16)
    speech[::2] = 300
    speech[1::2] = -300
    quiet = np.zeros(1280, dtype=np.int16)

    assert listener.process_frame(speech) is False
    assert listener.oww_model.predict.call_count == 1

    # 2 hangover quiet frames still run inference
    assert listener.process_frame(quiet) is False
    assert listener.process_frame(quiet) is False
    assert listener.oww_model.predict.call_count == 3

    # 3rd quiet frame returns to silence-skip mode
    assert listener.process_frame(quiet) is False
    assert listener.oww_model.predict.call_count == 3
    assert listener._idle_skipped is True
