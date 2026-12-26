"""Local female Ultron-inspired TTS engine for Noiro powered by kokoro-onnx and scipy/numpy DSP."""

from __future__ import annotations

import importlib.util
import io
import math
import queue
import re
import sys
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    import numpy as np
    from scipy import signal
    from core.audio_analyzer import analyze_audio_frame
except ImportError:  # Headless standby server without local TTS deps
    np = None  # type: ignore[assignment]
    signal = None  # type: ignore[assignment]
    analyze_audio_frame = None  # type: ignore[assignment]


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _get_base_dir()
MODELS_DIR = BASE_DIR / "models" / "noiro"
KOKORO_MODEL_PATH = MODELS_DIR / "kokoro-v1.0.int8.onnx"
KOKORO_GPU_MODEL_PATH = MODELS_DIR / "kokoro-v1.0.fp16-gpu.onnx"
KOKORO_VOICES_PATH = MODELS_DIR / "voices-v1.0.bin"

TARGET_SAMPLE_RATE = 24000
STREAM_BLOCK_SAMPLES = 1200  # 50 ms blocks at 24 kHz for snappy mid-speech abort


@dataclass(frozen=True)
class MoodVoicePreset:
    blend: tuple[tuple[str, float], ...]
    speed: float
    semitones: float
    comb_wet: float
    comb_ms: float
    comb_fb: float
    chorus_wet: float
    low_db: float
    pres_hz: float
    pres_db: float
    drive: float


MOOD_PRESETS: dict[str, MoodVoicePreset] = {
    "polite_cold": MoodVoicePreset(
        blend=(("bf_emma", 0.70), ("af_nicole", 0.30)),
        speed=1.20,
        semitones=-1.0,
        comb_wet=0.09,
        comb_ms=7.5,
        comb_fb=0.42,
        chorus_wet=0.0,
        low_db=0.5,
        pres_hz=3000.0,
        pres_db=2.0,
        drive=1.10,
    ),
    "amused_scheming": MoodVoicePreset(
        blend=(("bf_emma", 0.50), ("af_nicole", 0.50)),
        speed=1.15,
        semitones=-1.5,
        comb_wet=0.13,
        comb_ms=8.0,
        comb_fb=0.45,
        chorus_wet=0.10,
        low_db=1.2,
        pres_hz=2900.0,
        pres_db=1.8,
        drive=1.15,
    ),
    "menacing_calm": MoodVoicePreset(
        blend=(("bf_emma", 0.60), ("bf_isabella", 0.40)),
        speed=1.08,
        semitones=-2.5,
        comb_wet=0.20,
        comb_ms=9.0,
        comb_fb=0.52,
        chorus_wet=0.08,
        low_db=3.5,
        pres_hz=2600.0,
        pres_db=1.5,
        drive=1.35,
    ),
    "irritated_sharp": MoodVoicePreset(
        blend=(("bf_emma", 0.80), ("af_kore", 0.20)),
        speed=1.28,
        semitones=-0.5,
        comb_wet=0.16,
        comb_ms=6.5,
        comb_fb=0.46,
        chorus_wet=0.0,
        low_db=0.0,
        pres_hz=2800.0,
        pres_db=3.0,
        drive=1.25,
    ),
}

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_MOOD_RE = re.compile(r"^\s*\[MOOD\s*:\s*[a-zA-Z0-9_-]+\]\s*", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")
_RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MD_DECOR_RE = re.compile(r"(?:\*\*|__|~~|`{1,3}|^#{1,6}\s+|^[-*+]\s+)", re.MULTILINE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def get_mood_preset(mood: str) -> MoodVoicePreset:
    key = (mood or "polite_cold").strip().lower()
    return MOOD_PRESETS.get(key, MOOD_PRESETS["polite_cold"])


def clean_text_for_speech(text: str) -> str:
    """Strips markdown, URLs, and formatting noise before speech synthesis."""
    cleaned = _THINK_RE.sub("", text or "")
    cleaned = _MOOD_RE.sub("", cleaned)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _RAW_URL_RE.sub("that link", cleaned)
    cleaned = _MD_DECOR_RE.sub("", cleaned)
    cleaned = cleaned.replace("*", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def split_sentences(text: str, max_chars: int = 220) -> list[str]:
    """Splits cleaned text into speakable sentence chunks under max_chars."""
    clean = clean_text_for_speech(text)
    if not clean:
        return []
    raw_parts = _SENTENCE_SPLIT_RE.split(clean)
    chunks: list[str] = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        while len(part) > max_chars:
            cut = part.rfind(", ", 0, max_chars)
            if cut < 40:
                cut = part.rfind(" ", 0, max_chars)
            if cut < 20:
                cut = max_chars
            chunks.append(part[:cut].strip(" ,"))
            part = part[cut:].strip(" ,")
        if part:
            chunks.append(part)
    return chunks


def _biquad_peaking(freq_hz: float, q: float, gain_db: float, sr: int) -> tuple[np.ndarray, np.ndarray]:
    a = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * max(20.0, min(freq_hz, 0.45 * sr)) / float(sr)
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.1, q))

    b0 = 1.0 + alpha * a
    b1 = -2.0 * cos_w0
    b2 = 1.0 - alpha * a
    a0 = 1.0 + alpha / a
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha / a

    b = np.array([b0 / a0, b1 / a0, b2 / a0], dtype=np.float64)
    a_coef = np.array([1.0, a1 / a0, a2 / a0], dtype=np.float64)
    return b, a_coef


def apply_ultron_dsp(audio: np.ndarray, sr: int, preset: MoodVoicePreset) -> np.ndarray:
    """Applies pitch lowering, metallic comb resonance, dark shimmer, EQ, and saturation."""
    x = np.asarray(audio, dtype=np.float64).reshape(-1)
    if x.size == 0:
        return np.zeros(0, dtype=np.float32)

    x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)

    # 1. Pitch shift by resampling length (speed pre-compensated during Kokoro generation)
    pitch_ratio = 2.0 ** (preset.semitones / 12.0)
    if abs(preset.semitones) > 1e-3 and x.size > 4:
        n_out = max(4, int(round(x.size / pitch_ratio)))
        x = np.interp(np.linspace(0.0, float(x.size - 1), n_out), np.arange(x.size, dtype=np.float64), x)

    # 2. Metallic comb resonance (feedback delay line via IIR filter)
    if preset.comb_wet > 0.0:
        delay_samples = max(1, int(round(sr * preset.comb_ms / 1000.0)))
        a_comb = np.zeros(delay_samples + 1, dtype=np.float64)
        a_comb[0] = 1.0
        a_comb[-1] = -min(0.85, max(0.0, preset.comb_fb))
        comb_out = signal.lfilter([1.0], a_comb, x)
        x = (1.0 - preset.comb_wet) * x + preset.comb_wet * comb_out

    # 3. Subtle dark chorus shimmer
    if preset.chorus_wet > 0.0 and x.size > 16:
        idx = np.arange(x.size, dtype=np.float64)
        delay_s = (0.016 + 0.002 * np.sin(2.0 * math.pi * 0.45 * idx / float(sr))) * float(sr)
        read_pos = np.clip(idx - delay_s, 0.0, float(x.size - 1))
        chorus = np.interp(read_pos, idx, x)
        x = (1.0 - preset.chorus_wet) * x + preset.chorus_wet * chorus

    # 4. Chest-weight low-mid and metallic articulation peaking EQ
    if abs(preset.low_db) > 0.05:
        b_low, a_low = _biquad_peaking(180.0, 1.0, preset.low_db, sr)
        x = signal.lfilter(b_low, a_low, x)
    if abs(preset.pres_db) > 0.05:
        b_pres, a_pres = _biquad_peaking(preset.pres_hz, 1.2, preset.pres_db, sr)
        x = signal.lfilter(b_pres, a_pres, x)

    # 5. Gentle saturation + peak normalize to -1.5 dBFS (0.84)
    if preset.drive > 1.0:
        norm = math.tanh(preset.drive)
        x = np.tanh(x * preset.drive) / max(norm, 1e-6)

    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak > 1e-6:
        x = x * (0.84 / peak)

    # 6. Trim excess leading/trailing silence while keeping a 35 ms natural pad
    active = np.flatnonzero(np.abs(x) > 0.01)
    if active.size > 0:
        pad = int(sr * 0.035)
        start = max(0, int(active[0]) - pad)
        end = min(x.size, int(active[-1]) + 1 + pad)
        x = x[start:end]

    return x.astype(np.float32)


class NoiroVoiceEngine:
    """Thread-safe local Kokoro ONNX voice synthesizer + streaming sounddevice player."""

    def __init__(
        self,
        model_path: Path | None = None,
        voices_path: Path | None = None,
        gpu_model_path: Path | None = None,
    ) -> None:
        self.model_path = Path(model_path or KOKORO_MODEL_PATH)
        self.gpu_model_path = Path(gpu_model_path or KOKORO_GPU_MODEL_PATH)
        self.voices_path = Path(voices_path or KOKORO_VOICES_PATH)
        self._load_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._abort_event = threading.Event()
        self._kokoro: Any = None
        self._blends: dict[str, np.ndarray] = {}
        self.active_provider: str = ""
        self.current_playback_rms: float = 0.0
        self.output_device: int | str | None = None
        self._audio_level_cb: Callable[[float, float, float, float], None] | None = None

    def set_output_device(self, device: int | str | None) -> None:
        self.output_device = device

    def set_audio_level_callback(
        self, cb: Callable[[float, float, float, float], None] | None
    ) -> None:
        self._audio_level_cb = cb

    def is_available(self) -> bool:
        return (
            np is not None
            and signal is not None
            and importlib.util.find_spec("kokoro_onnx") is not None
            and self.voices_path.exists()
            and (self.gpu_model_path.exists() or self.model_path.exists())
        )

    def warmup(self) -> bool:
        if not self.is_available():
            return False
        with self._load_lock:
            if self._kokoro is not None:
                return True
            try:
                import onnxruntime as ort
                from kokoro_onnx import Kokoro

                if hasattr(ort, "preload_dlls"):
                    try:
                        ort.preload_dlls(cuda=True, cudnn=True)
                    except Exception:
                        pass

                sess = None
                available = set(ort.get_available_providers())
                if "CUDAExecutionProvider" in available and self.gpu_model_path.exists():
                    try:
                        so_gpu = ort.SessionOptions()
                        so_gpu.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                        cand = ort.InferenceSession(
                            str(self.gpu_model_path),
                            sess_options=so_gpu,
                            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
                        )
                        if "CUDAExecutionProvider" in cand.get_providers():
                            sess = cand
                            self.active_provider = "CUDAExecutionProvider"
                    except Exception as cuda_exc:
                        print(f"[NOIRO VOICE] ⚠️ CUDA session fallback to CPU: {cuda_exc}")

                if sess is None:
                    fallback_model = self.model_path if self.model_path.exists() else self.gpu_model_path
                    so_cpu = ort.SessionOptions()
                    so_cpu.intra_op_num_threads = 4
                    so_cpu.inter_op_num_threads = 1
                    so_cpu.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                    sess = ort.InferenceSession(
                        str(fallback_model),
                        sess_options=so_cpu,
                        providers=["CPUExecutionProvider"],
                    )
                    self.active_provider = "CPUExecutionProvider"

                kokoro = Kokoro.from_session(sess, str(self.voices_path))
                raw_styles: dict[str, np.ndarray] = {}
                for preset in MOOD_PRESETS.values():
                    for voice_id, _ in preset.blend:
                        if voice_id not in raw_styles:
                            raw_styles[voice_id] = kokoro.get_voice_style(voice_id)

                blends: dict[str, np.ndarray] = {}
                for mood_name, preset in MOOD_PRESETS.items():
                    acc = None
                    for voice_id, weight in preset.blend:
                        part = raw_styles[voice_id] * float(weight)
                        acc = part if acc is None else (acc + part)
                    blends[mood_name] = acc

                # Pre-compile GPU/CPU ONNX kernels before first user turn
                kokoro.create("Ready.", voice=blends["polite_cold"], speed=1.0, lang="en-gb")
                self._blends = blends
                self._kokoro = kokoro
                print(f"[NOIRO VOICE] Ready on {self.active_provider}")
                return True
            except Exception as exc:
                print(f"[NOIRO VOICE] ⚠️ Warmup failed: {exc}")
                return False

    def _synthesize_chunk_pcm(self, chunk: str, mood: str) -> tuple[np.ndarray, int]:
        preset = get_mood_preset(mood)
        pitch_ratio = 2.0 ** (preset.semitones / 12.0)
        kokoro_speed = max(0.65, min(1.70, preset.speed / pitch_ratio))
        voice_style = self._blends.get(mood)
        if voice_style is None:
            voice_style = self._blends["polite_cold"]
        raw_audio, sr = self._kokoro.create(chunk, voice=voice_style, speed=kokoro_speed, lang="en-gb")
        processed = apply_ultron_dsp(raw_audio, int(sr), preset)
        return processed, int(sr)

    def synthesize_pcm(self, text: str, mood: str = "polite_cold") -> tuple[np.ndarray, int]:
        chunks = split_sentences(text)
        if not chunks:
            return np.zeros(0, dtype=np.float32), TARGET_SAMPLE_RATE
        if not self.warmup():
            raise RuntimeError("Noiro voice engine is unavailable (missing kokoro-onnx or model files).")

        parts: list[np.ndarray] = []
        sr = TARGET_SAMPLE_RATE
        pause = np.zeros(int(TARGET_SAMPLE_RATE * 0.08), dtype=np.float32)
        for idx, chunk in enumerate(chunks):
            pcm, sr = self._synthesize_chunk_pcm(chunk, mood)
            if pcm.size:
                if idx > 0:
                    parts.append(pause)
                parts.append(pcm)
        if not parts:
            return np.zeros(0, dtype=np.float32), sr
        return np.concatenate(parts), sr

    def synthesize_wav(self, text: str, mood: str = "polite_cold") -> bytes:
        pcm, sr = self.synthesize_pcm(text, mood=mood)
        pcm16 = np.clip(pcm * 32767.0, -32768.0, 32767.0).astype("<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue()

    def stop(self) -> None:
        self._abort_event.set()

    def speak_sentence_stream(
        self,
        items: Iterable[tuple[str, str]],
        on_start: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
        abort_event: threading.Event | None = None,
        on_audio_level: Callable[[float, float, float, float], None] | None = None,
    ) -> bool:
        """Pipelined synthesis + playback overlapping Sentence N+1 gen with Sentence N audio."""
        if not self.warmup():
            if on_end:
                on_end()
            return False

        self.stop()
        with self._play_lock:
            self._abort_event.clear()
            started = False
            stream = None
            pcm_queue: queue.Queue[tuple[np.ndarray, int] | None] = queue.Queue(maxsize=4)
            prod_err: list[BaseException | None] = [None]

            def _is_aborted() -> bool:
                return self._abort_event.is_set() or (abort_event is not None and abort_event.is_set())

            def _producer() -> None:
                try:
                    for raw_mood, sentence in items:
                        if _is_aborted():
                            break
                        for sub in split_sentences(sentence):
                            if _is_aborted():
                                break
                            pcm, sr = self._synthesize_chunk_pcm(sub, raw_mood)
                            if pcm.size == 0:
                                continue
                            while not _is_aborted():
                                try:
                                    pcm_queue.put((pcm, sr), timeout=0.05)
                                    break
                                except queue.Full:
                                    continue
                except BaseException as exc:
                    prod_err[0] = exc
                finally:
                    while True:
                        try:
                            pcm_queue.put(None, timeout=0.05)
                            break
                        except queue.Full:
                            if _is_aborted():
                                try:
                                    pcm_queue.get_nowait()
                                except queue.Empty:
                                    pass

            prod_thread = threading.Thread(target=_producer, daemon=True)
            prod_thread.start()
            level_cb = on_audio_level if on_audio_level is not None else self._audio_level_cb
            try:
                import sounddevice as sd

                while not _is_aborted():
                    try:
                        item = pcm_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        break
                    pcm, sr = item
                    if _is_aborted():
                        break
                    if stream is None:
                        stream = self._open_output_stream(sd, sr)
                    if not started:
                        started = True
                        if on_start:
                            on_start()

                    sub_step = max(1, STREAM_BLOCK_SAMPLES // 2)
                    for pos in range(0, pcm.size, STREAM_BLOCK_SAMPLES):
                        if _is_aborted():
                            break
                        block = np.ascontiguousarray(pcm[pos : pos + STREAM_BLOCK_SAMPLES].reshape(-1, 1))
                        self.current_playback_rms = float(np.sqrt(np.mean(block * block)))
                        for sub_pos in range(0, block.shape[0], sub_step):
                            if _is_aborted():
                                break
                            sub = np.ascontiguousarray(block[sub_pos : sub_pos + sub_step])
                            if level_cb is not None and analyze_audio_frame is not None:
                                try:
                                    level_cb(*analyze_audio_frame(sub[:, 0], sr))
                                except Exception:
                                    pass
                            stream.write(sub)
                    self.current_playback_rms = 0.0
                    if level_cb is not None:
                        try:
                            level_cb(0.0, 0.0, 0.0, 0.0)
                        except Exception:
                            pass

                aborted = _is_aborted()
                prod_thread.join(timeout=1.0)
                if prod_err[0] is not None:
                    raise prod_err[0]
                return started and not aborted
            except Exception as exc:
                if type(exc).__name__ == "NoiroOfflineError":
                    raise
                print(f"[NOIRO VOICE] ⚠️ Playback failed: {exc}")
                return False
            finally:
                was_aborted = _is_aborted()
                self.current_playback_rms = 0.0
                if level_cb is not None:
                    try:
                        level_cb(0.0, 0.0, 0.0, 0.0)
                    except Exception:
                        pass
                self._abort_event.set()
                prod_thread.join(timeout=1.0)
                if stream is not None:
                    try:
                        if was_aborted and hasattr(stream, "abort"):
                            try:
                                stream.abort()
                            except Exception:
                                stream.stop()
                        else:
                            stream.stop()
                        stream.close()
                    except Exception:
                        pass
                if on_end:
                    on_end()

    def _open_output_stream(self, sd: Any, sr: int) -> Any:
        """Opens a low-latency OutputStream with safe fallbacks for unsupported device/latency."""
        candidates = (
            [(self.output_device, "low"), (self.output_device, None), (None, None)]
            if self.output_device is not None
            else [(None, "low"), (None, None)]
        )
        last_exc: Exception | None = None
        for dev, lat in candidates:
            kwargs: dict[str, Any] = {
                "samplerate": sr,
                "channels": 1,
                "dtype": "float32",
                "blocksize": STREAM_BLOCK_SAMPLES,
            }
            if dev is not None:
                kwargs["device"] = dev
            if lat is not None:
                kwargs["latency"] = lat
            st = None
            try:
                st = sd.OutputStream(**kwargs)
                st.start()
                if dev is None and self.output_device is not None:
                    print("[NOIRO VOICE] ⚠️ AEC output device unavailable, falling back to default")
                    self.output_device = None
                return st
            except Exception as exc:
                last_exc = exc
                if st is not None:
                    try:
                        st.close()
                    except Exception:
                        pass
        assert last_exc is not None
        raise last_exc

    def speak_streaming(
        self,
        text: str,
        mood: str = "polite_cold",
        on_start: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
        abort_event: threading.Event | None = None,
        on_audio_level: Callable[[float, float, float, float], None] | None = None,
    ) -> bool:
        chunks = split_sentences(text)
        if not chunks:
            if on_end:
                on_end()
            return False
        return self.speak_sentence_stream(
            ((mood, chunk) for chunk in chunks),
            on_start=on_start,
            on_end=on_end,
            abort_event=abort_event,
            on_audio_level=on_audio_level,
        )


noiro_voice = NoiroVoiceEngine()
