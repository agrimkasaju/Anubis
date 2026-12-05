"""Local VAD and faster-whisper speech-to-text engine for hands-free Noiro conversations."""

from __future__ import annotations

import importlib.util
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _get_base_dir()
WHISPER_MODEL_DIR = BASE_DIR / "models" / "noiro" / "whisper"

_HALLUCINATION_EXACT = frozenset({
    "",
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "thanks",
    "you",
    "you.",
})


class NoiroVoiceVAD:
    """Streaming Silero VAD v6 endpoint detector (with RMS fallback) for 16 kHz int16 frames."""

    def __init__(
        self,
        sample_rate: int = 16000,
        pre_roll_frames: int = 5,
        hangover_frames: int = 7,
        min_speech_rms: float = 160.0,
        noise_multiplier: float = 2.5,
        min_utterance_samples: int = 4800,
        max_utterance_samples: int = 16000 * 15,
        use_silero: bool = True,
        start_threshold: float = 0.60,
        end_threshold: float = 0.35,
        min_voiced_frames: int = 4,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.pre_roll_frames = max(1, int(pre_roll_frames))
        self.hangover_frames = max(1, int(hangover_frames))
        self.min_speech_rms = float(min_speech_rms)
        self.noise_multiplier = float(noise_multiplier)
        self.min_utterance_samples = int(min_utterance_samples)
        self.max_utterance_samples = int(max_utterance_samples)
        self.use_silero = bool(use_silero)
        self.start_threshold = float(start_threshold)
        self.end_threshold = float(end_threshold)
        self.min_voiced_frames = max(1, int(min_voiced_frames))

        self._pre_roll: deque[np.ndarray] = deque(maxlen=self.pre_roll_frames)
        self._utterance_chunks: list[np.ndarray] = []
        self._utterance_samples = 0
        self._voiced_frames = 0
        self._noise_rms = 35.0
        self._in_speech = False
        self._hangover = 0

        self._silero_lock = threading.Lock()
        self._silero_sess: Any = None
        self._silero_failed = False
        self._silero_h = np.zeros((1, 1, 128), dtype=np.float32)
        self._silero_c = np.zeros((1, 1, 128), dtype=np.float32)
        self._silero_ctx = np.zeros(64, dtype=np.float32)

    def warmup(self) -> bool:
        if not self.use_silero or self._silero_failed:
            return False
        if self._silero_sess is not None:
            return True
        with self._silero_lock:
            if self._silero_sess is not None:
                return True
            try:
                from faster_whisper.vad import get_vad_model

                self._silero_sess = get_vad_model().session
                return True
            except Exception as exc:
                self._silero_failed = True
                print(f"[NOIRO VAD] ⚠️ Silero unavailable, falling back to RMS: {exc}")
                return False

    def reset(self) -> None:
        self._pre_roll.clear()
        self._utterance_chunks.clear()
        self._utterance_samples = 0
        self._voiced_frames = 0
        self._in_speech = False
        self._hangover = 0
        self._silero_h.fill(0.0)
        self._silero_c.fill(0.0)
        self._silero_ctx.fill(0.0)

    def _score_silero(self, frame_int16: np.ndarray) -> float | None:
        if not self.use_silero or not self.warmup():
            return None
        f32 = frame_int16.astype(np.float32) / 32768.0
        n_chunks = f32.size // 512
        if n_chunks <= 0:
            return None
        max_prob = 0.0
        for pos in range(0, n_chunks * 512, 512):
            chunk = f32[pos : pos + 512]
            inp = np.concatenate([self._silero_ctx, chunk]).reshape(1, 576)
            self._silero_ctx = chunk[-64:].copy()
            out, self._silero_h, self._silero_c = self._silero_sess.run(
                None,
                {"input": inp, "h": self._silero_h, "c": self._silero_c},
            )
            prob = float(out.reshape(-1)[0])
            if prob > max_prob:
                max_prob = prob
        return max_prob

    @staticmethod
    def compute_ac_rms(frame_int16: np.ndarray) -> float:
        if frame_int16.size == 0:
            return 0.0
        f32 = frame_int16.astype(np.float32)
        ac = f32 - float(np.mean(f32))
        return float(np.sqrt(np.mean(ac * ac)))

    def _finalize_utterance(self) -> np.ndarray | None:
        if (
            not self._utterance_chunks
            or self._utterance_samples < self.min_utterance_samples
            or self._voiced_frames < self.min_voiced_frames
        ):
            self.reset()
            return None
        combined = np.concatenate(self._utterance_chunks).astype(np.float32) / 32768.0
        self.reset()
        return np.clip(combined, -1.0, 1.0)

    def process_frame(self, frame_int16: np.ndarray) -> np.ndarray | None:
        frame = np.asarray(frame_int16, dtype=np.int16).reshape(-1)
        if frame.size == 0:
            return None

        prob = self._score_silero(frame)
        if prob is not None:
            thresh = self.end_threshold if self._in_speech else self.start_threshold
            is_voiced = prob >= thresh
            rms = 0.0
        else:
            rms = self.compute_ac_rms(frame)
            speech_thresh = max(self.min_speech_rms, self._noise_rms * self.noise_multiplier)
            is_voiced = rms >= speech_thresh

        if not self._in_speech:
            self._pre_roll.append(frame.copy())
            if is_voiced:
                self._in_speech = True
                self._voiced_frames = 1
                self._hangover = self.hangover_frames
                self._utterance_chunks = list(self._pre_roll)
                self._utterance_samples = sum(c.size for c in self._utterance_chunks)
                self._pre_roll.clear()
            elif prob is None:
                self._noise_rms = min(1500.0, max(15.0, 0.96 * self._noise_rms + 0.04 * rms))
            return None

        self._utterance_chunks.append(frame.copy())
        self._utterance_samples += frame.size
        if is_voiced:
            self._voiced_frames += 1
            self._hangover = self.hangover_frames
        else:
            self._hangover -= 1

        if self._hangover <= 0 or self._utterance_samples >= self.max_utterance_samples:
            return self._finalize_utterance()
        return None


class NoiroSTTEngine:
    """Thread-safe local faster-whisper INT8 recognizer for Noiro."""

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = Path(model_dir or WHISPER_MODEL_DIR)
        self._lock = threading.Lock()
        self._model: Any = None

    def is_available(self) -> bool:
        return importlib.util.find_spec("faster_whisper") is not None

    def warmup(self) -> bool:
        if not self.is_available():
            return False
        with self._lock:
            if self._model is not None:
                return True
            try:
                from faster_whisper import WhisperModel

                self.model_dir.mkdir(parents=True, exist_ok=True)
                self._model = WhisperModel(
                    "base.en",
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    download_root=str(self.model_dir),
                )
                return True
            except Exception as exc:
                print(f"[NOIRO STT] ⚠️ Warmup failed: {exc}")
                return False

    def transcribe(self, audio_f32: np.ndarray) -> str:
        audio = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if audio.size < 1600:
            return ""
        if not self.warmup():
            return ""

        peak = float(np.max(np.abs(audio)))
        segments, _ = self._model.transcribe(
            audio,
            language="en",
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt="Noiro, Orion, abliterated mode, unfiltered mode, stock analysis.",
        )
        kept: list[str] = []
        for seg in segments:
            text = (getattr(seg, "text", "") or "").strip()
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            if not text:
                continue
            if no_speech > 0.78 and peak < 0.06:
                continue
            kept.append(text)

        transcript = " ".join(kept).strip()
        if not transcript:
            return ""
        if transcript.lower() in _HALLUCINATION_EXACT and peak < 0.08:
            return ""
        return transcript


noiro_stt = NoiroSTTEngine()
