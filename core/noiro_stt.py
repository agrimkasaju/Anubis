"""Local VAD and faster-whisper speech-to-text engine for hands-free Noiro conversations."""

from __future__ import annotations

import ctypes
import importlib.util
import os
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
    "bye",
    "bye.",
    "hmm",
    "hmm.",
    "uh",
    "um",
    "...",
})


class NoiroVoiceVAD:
    """Streaming Silero VAD v6 endpoint detector (with RMS fallback) for 16 kHz int16 frames."""

    def __init__(
        self,
        sample_rate: int = 16000,
        pre_roll_frames: int = 5,
        hangover_frames: int | None = None,
        min_speech_rms: float = 180.0,
        noise_multiplier: float = 2.5,
        min_utterance_samples: int = 8000,
        max_utterance_samples: int = 16000 * 15,
        use_silero: bool = True,
        start_threshold: float = 0.60,
        end_threshold: float = 0.35,
        min_voiced_frames: int = 4,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.pre_roll_frames = max(1, int(pre_roll_frames))
        if hangover_frames is None:
            try:
                hangover_ms = float(os.getenv("NOIRO_VAD_HANGOVER_MS", "900"))
            except Exception:
                hangover_ms = 900.0
            self.hangover_frames = max(8, min(40, round(hangover_ms / 64.0)))
        else:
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
        self._peak_voiced_rms = 0.0
        self._noise_rms = 35.0
        self._in_speech = False
        self._hangover = 0
        self._trailing_silent_frames = 0

        self._barge_preroll: deque[np.ndarray] = deque(maxlen=5)
        self._barge_recent_hits: deque[bool] = deque(maxlen=3)
        self._barge_frames = 0
        self._active_bleed_frames = 0
        self._barge_hits = 0
        self._bleed_rms = 0.0

        self._state_lock = threading.Lock()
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
        with self._state_lock:
            self._reset_locked()

    @property
    def is_in_speech(self) -> bool:
        with self._state_lock:
            return self._in_speech

    def _reset_locked(self) -> None:
        self._pre_roll.clear()
        self._utterance_chunks.clear()
        self._utterance_samples = 0
        self._voiced_frames = 0
        self._peak_voiced_rms = 0.0
        self._in_speech = False
        self._hangover = 0
        self._trailing_silent_frames = 0
        self._barge_preroll.clear()
        self._barge_recent_hits.clear()
        self._barge_frames = 0
        self._active_bleed_frames = 0
        self._barge_hits = 0
        self._bleed_rms = 0.0
        self._silero_h.fill(0.0)
        self._silero_c.fill(0.0)
        self._silero_ctx.fill(0.0)

    def begin_playback_barge_in(self) -> None:
        """Resets adaptive bleed calibration and Silero RNN state when Noiro starts speaking."""
        with self._state_lock:
            self._barge_preroll.clear()
            self._barge_recent_hits.clear()
            self._trailing_silent_frames = 0
            self._barge_frames = 0
            self._active_bleed_frames = 0
            self._barge_hits = 0
            self._bleed_rms = 0.0
            self._peak_voiced_rms = 0.0
            self._silero_h.fill(0.0)
            self._silero_c.fill(0.0)
            self._silero_ctx.fill(0.0)

    def process_playback_frame(
        self,
        frame_int16: np.ndarray,
        playback_rms: float = 0.0,
        aec_active: bool = False,
    ) -> bool:
        """Adaptive echo-aware barge-in detector; returns True and preserves speech pre-roll on user interrupt."""
        frame = np.asarray(frame_int16, dtype=np.int16).reshape(-1)
        if frame.size == 0:
            return False

        with self._state_lock:
            self._barge_preroll.append(frame.copy())
            self._barge_frames += 1

            mic_rms = self.compute_ac_rms(frame)
            prob = self._score_silero(frame)
            speaker_active = float(playback_rms) > 0.015

            # Calibrate speaker bleed baseline without letting AEC/USB startup transients latch
            if aec_active:
                conv_step = self._barge_frames
                if speaker_active:
                    self._active_bleed_frames += 1
                    conv_step = self._active_bleed_frames
                if (speaker_active and self._active_bleed_frames <= 8) or (
                    not speaker_active and self._barge_frames <= 4
                ):
                    if conv_step >= 3:
                        if self._bleed_rms <= 0.0:
                            self._bleed_rms = min(600.0, mic_rms)
                        else:
                            self._bleed_rms = min(600.0, 0.70 * self._bleed_rms + 0.30 * mic_rms)
                    return False

                rms_thresh = max(420.0, self._bleed_rms * 2.0)
                prob_thresh = 0.72
                fast_interrupt = (
                    prob is not None
                    and prob >= 0.88
                    and mic_rms >= max(950.0, self._bleed_rms * 2.8)
                )
                is_user_interrupt = (
                    (prob >= prob_thresh and mic_rms >= rms_thresh)
                    if prob is not None
                    else (mic_rms >= rms_thresh)
                )
                if not is_user_interrupt and not fast_interrupt:
                    self._bleed_rms = min(600.0, 0.85 * self._bleed_rms + 0.15 * mic_rms)
                self._barge_recent_hits.append(bool(is_user_interrupt))
                triggered = fast_interrupt or (sum(self._barge_recent_hits) >= 2)
                if triggered:
                    self._utterance_chunks = list(self._barge_preroll)
                    self._utterance_samples = sum(c.size for c in self._utterance_chunks)
                    self._voiced_frames = max(2, self.min_voiced_frames)
                    self._peak_voiced_rms = max(
                        self._peak_voiced_rms, mic_rms, self.min_speech_rms * 1.2
                    )
                    self._in_speech = True
                    self._hangover = self.hangover_frames
                    self._trailing_silent_frames = 0
                    self._pre_roll.clear()
                    self._barge_preroll.clear()
                    self._barge_hits = 0
                    self._barge_recent_hits.clear()
                    return True
                return False
            else:
                if speaker_active:
                    self._active_bleed_frames += 1
                    if self._active_bleed_frames <= 5:
                        self._bleed_rms = max(self._bleed_rms, mic_rms)
                        return False
                elif self._barge_frames <= 5:
                    self._bleed_rms = max(self._bleed_rms, mic_rms)
                    return False

                if prob is None or prob < 0.72 or mic_rms <= self._bleed_rms * 1.45:
                    if mic_rms > self._bleed_rms:
                        self._bleed_rms = 0.65 * self._bleed_rms + 0.35 * mic_rms
                    else:
                        self._bleed_rms = 0.95 * self._bleed_rms + 0.05 * mic_rms

                rms_thresh = max(1200.0, self._bleed_rms * 2.5)
                prob_thresh = 0.82
                needed_hits = 4

            if prob is not None:
                is_user_interrupt = (prob >= prob_thresh) and (mic_rms >= rms_thresh)
            else:
                is_user_interrupt = mic_rms >= rms_thresh

            if is_user_interrupt:
                self._barge_hits += 1
            else:
                self._barge_hits = max(0, self._barge_hits - 1)

            if self._barge_hits >= needed_hits:
                self._utterance_chunks = list(self._barge_preroll)
                self._utterance_samples = sum(c.size for c in self._utterance_chunks)
                self._voiced_frames = max(self._barge_hits, self.min_voiced_frames)
                self._peak_voiced_rms = max(self._peak_voiced_rms, mic_rms)
                self._in_speech = True
                self._hangover = self.hangover_frames
                self._trailing_silent_frames = 0
                self._pre_roll.clear()
                self._barge_preroll.clear()
                self._barge_hits = 0
                return True
            return False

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

    def pop_active_chunks(self) -> list[np.ndarray]:
        """Returns any buffered pre-roll/speech chunks from a triggered barge-in and resets VAD state."""
        with self._state_lock:
            chunks = list(self._utterance_chunks)
            self._reset_locked()
            return chunks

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
            or self._peak_voiced_rms < (self.min_speech_rms * 1.15)
        ):
            self._reset_locked()
            return None
        trim = max(0, int(self._trailing_silent_frames) - 4)
        chunks = list(self._utterance_chunks)
        samples = self._utterance_samples
        while trim > 0 and len(chunks) > 1 and (samples - chunks[-1].size) >= self.min_utterance_samples:
            samples -= chunks[-1].size
            chunks.pop()
            trim -= 1
        combined = np.concatenate(chunks).astype(np.float32) / 32768.0
        self._reset_locked()
        return np.clip(combined, -1.0, 1.0)

    def process_frame(self, frame_int16: np.ndarray) -> np.ndarray | None:
        frame = np.asarray(frame_int16, dtype=np.int16).reshape(-1)
        if frame.size == 0:
            return None

        with self._state_lock:
            rms = self.compute_ac_rms(frame)
            prob = self._score_silero(frame)
            if prob is not None:
                if self._in_speech:
                    cont_rms_floor = max(90.0, self.min_speech_rms * 0.55)
                    is_voiced = (prob >= self.end_threshold) and (rms >= cont_rms_floor)
                else:
                    is_voiced = (prob >= self.start_threshold) and (rms >= self.min_speech_rms)
            else:
                speech_thresh = max(self.min_speech_rms, self._noise_rms * self.noise_multiplier)
                is_voiced = rms >= speech_thresh

            if not self._in_speech:
                self._pre_roll.append(frame.copy())
                if is_voiced:
                    self._in_speech = True
                    self._voiced_frames = 1
                    self._peak_voiced_rms = rms
                    self._hangover = self.hangover_frames
                    self._trailing_silent_frames = 0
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
                if rms > self._peak_voiced_rms:
                    self._peak_voiced_rms = rms
                self._hangover = self.hangover_frames
                self._trailing_silent_frames = 0
            else:
                self._hangover -= 1
                self._trailing_silent_frames += 1

            if self._hangover <= 0 or self._utterance_samples >= self.max_utterance_samples:
                return self._finalize_utterance()
            return None


def _preload_cuda_libs() -> None:
    """Preloads venv NVIDIA cuBLAS 12 / cuDNN 9 shared libraries into global symbol space."""
    candidates: list[Path] = []
    for entry in sys.path:
        if not entry:
            continue
        p = Path(entry)
        if p.name == "site-packages":
            candidates.append(p / "nvidia" / "cublas" / "lib" / "libcublasLt.so.12")
            candidates.append(p / "nvidia" / "cublas" / "lib" / "libcublas.so.12")
            candidates.append(p / "nvidia" / "cudnn" / "lib" / "libcudnn.so.9")
    for lib_path in candidates:
        if lib_path.is_file():
            try:
                ctypes.CDLL(str(lib_path), mode=ctypes.RTLD_GLOBAL)
            except OSError:
                pass


class NoiroSTTEngine:
    """Thread-safe local faster-whisper recognizer for Noiro (CUDA with CPU fallback)."""

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = Path(model_dir or WHISPER_MODEL_DIR)
        self._lock = threading.Lock()
        self._model: Any = None
        self._active_device: str = "cpu"
        self._model_name: str = "small.en"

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
            except Exception as exc:
                print(f"[NOIRO STT] ⚠️ Warmup import failed: {exc}")
                return False

            model_name = (os.getenv("NOIRO_WHISPER_MODEL", "small.en") or "small.en").strip()
            pref_device = (os.getenv("NOIRO_WHISPER_DEVICE", "auto") or "auto").strip().lower()
            pref_compute = (os.getenv("NOIRO_WHISPER_COMPUTE_TYPE") or "").strip()

            attempts: list[tuple[str, str]] = []
            if pref_device == "auto":
                cuda_ok = False
                try:
                    import ctranslate2

                    cuda_ok = ctranslate2.get_cuda_device_count() > 0
                except Exception:
                    cuda_ok = False
                if cuda_ok:
                    attempts.append(("cuda", pref_compute or "int8_float16"))
                attempts.append(("cpu", pref_compute or "int8"))
            elif pref_device == "cuda":
                attempts.append(("cuda", pref_compute or "int8_float16"))
                attempts.append(("cpu", "int8"))
            else:
                attempts.append(("cpu", pref_compute or "int8"))

            self.model_dir.mkdir(parents=True, exist_ok=True)
            has_cached_snapshot = any(
                self.model_dir.glob(f"models--*{model_name.replace('/', '--')}*/snapshots/*")
            )
            last_exc: Exception | None = None
            for dev, compute_type in attempts:
                try:
                    if dev == "cuda":
                        _preload_cuda_libs()
                    kwargs: dict[str, Any] = {
                        "device": dev,
                        "compute_type": compute_type,
                        "download_root": str(self.model_dir),
                    }
                    if has_cached_snapshot:
                        kwargs["local_files_only"] = True
                    if dev == "cpu":
                        kwargs["cpu_threads"] = 4
                    try:
                        model = WhisperModel(model_name, **kwargs)
                    except Exception:
                        if kwargs.pop("local_files_only", False):
                            model = WhisperModel(model_name, **kwargs)
                        else:
                            raise
                    if dev == "cuda" and hasattr(model, "transcribe"):
                        segs, _ = model.transcribe(
                            np.zeros(4000, dtype=np.float32),
                            language="en",
                            beam_size=1,
                            vad_filter=False,
                        )
                        list(segs)
                    self._model = model
                    self._active_device = dev
                    self._model_name = model_name
                    print(f"[NOIRO STT] Ready: {model_name} on {dev} ({compute_type})")
                    return True
                except Exception as exc:
                    last_exc = exc
                    print(f"[NOIRO STT] ⚠️ Warmup {model_name} on {dev} ({compute_type}) failed: {exc}")

            print(f"[NOIRO STT] ⚠️ Warmup failed: {last_exc}")
            return False

    def _fallback_to_cpu_model(self) -> bool:
        try:
            from faster_whisper import WhisperModel
        except Exception:
            return False
        with self._lock:
            if self._active_device == "cpu" and self._model is not None:
                return True
            try:
                model_name = (os.getenv("NOIRO_WHISPER_MODEL", self._model_name or "small.en") or "small.en").strip()
                self.model_dir.mkdir(parents=True, exist_ok=True)
                self._model = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    download_root=str(self.model_dir),
                )
                self._active_device = "cpu"
                self._model_name = model_name
                print(f"[NOIRO STT] Ready: {model_name} on cpu (int8 fallback)")
                return True
            except Exception as exc:
                print(f"[NOIRO STT] ⚠️ CPU fallback warmup failed: {exc}")
                return False

    def transcribe(self, audio_f32: np.ndarray) -> str:
        audio = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if audio.size < 1600:
            return ""
        if not self.warmup():
            return ""

        clip_rms = float(np.sqrt(np.mean((audio - float(np.mean(audio))) ** 2)))
        prompt = "Noiro, NVDA, TSLA, stock analyzer, stop."

        def _run_once() -> list[Any]:
            beam = 2 if self._active_device == "cuda" else 2
            try:
                segments, _ = self._model.transcribe(
                    audio,
                    language="en",
                    beam_size=beam,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 400, "speech_pad_ms": 250},
                    condition_on_previous_text=False,
                    initial_prompt=prompt,
                )
            except TypeError:
                segments, _ = self._model.transcribe(
                    audio,
                    language="en",
                    beam_size=beam,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    initial_prompt=prompt,
                )
            return list(segments)

        try:
            raw_segments = _run_once()
        except RuntimeError as exc:
            if self._active_device != "cuda":
                raise
            print(f"[NOIRO STT] ⚠️ CUDA inference failed ({exc}), falling back to CPU int8")
            if not self._fallback_to_cpu_model():
                return ""
            raw_segments = _run_once()

        kept: list[str] = []
        max_no_speech = 0.0
        for seg in raw_segments:
            text = (getattr(seg, "text", "") or "").strip()
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            comp_ratio = float(getattr(seg, "compression_ratio", 1.0) or 1.0)
            if not text:
                continue
            if no_speech > 0.60:
                continue
            if avg_logprob < -1.00 and no_speech > 0.30:
                continue
            if comp_ratio > 2.2:
                continue
            max_no_speech = max(max_no_speech, no_speech)
            kept.append(text)

        transcript = " ".join(kept).strip()
        if not transcript:
            return ""
        if transcript.lower() in _HALLUCINATION_EXACT and (clip_rms < 0.03 or max_no_speech > 0.40):
            return ""
        return transcript


noiro_stt = NoiroSTTEngine()
