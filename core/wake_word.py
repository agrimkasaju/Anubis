from collections import deque
import os
import time
import threading
import numpy as np
import pyaudio
import openwakeword
from openwakeword.model import Model

class WakeWordListener:
    def __init__(
        self,
        callback,
        model_path="orion.onnx",
        threshold=0.28,
        min_speech_rms=18.0,
        pre_roll_frames=25,
        hangover_frames=35,
    ):
        self.callback = callback
        self.threshold = threshold
        self.min_speech_rms = float(min_speech_rms)
        self.hangover_frames = int(hangover_frames)
        self.running = False
        self.active = True
        self.cooldown_until = 0.0
        self.thread = None

        self._pre_roll = deque(maxlen=max(5, int(pre_roll_frames)))
        self._noise_rms = 5.0
        self._hangover = 0
        self._idle_skipped = False

        if not os.path.isabs(model_path):
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            candidate = os.path.join(base_dir, model_path)
            if os.path.exists(candidate):
                model_path = candidate

        # Check if custom ONNX model exists; otherwise load default models
        if os.path.exists(model_path):
            print(f"🐺 [ANUBIS]: Loaded custom wake-word model from '{model_path}' (threshold: {self.threshold})")
            framework = "onnx" if model_path.endswith(".onnx") else "tflite"
            self.oww_model = openwakeword.model.Model(
                wakeword_models=[os.path.abspath(model_path)],
                inference_framework=framework
            )
        else:
            print(f"🐺 [ANUBIS]: Custom model '{model_path}' not found. Loading default built-in models...")
            self.oww_model = openwakeword.model.Model()

    def start(self):
        self.running = True
        self.active = True
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._listen_loop, daemon=True)
            self.thread.start()

    def stop(self):
        self.running = False
        self.active = False

    def pause_listening(self):
        """Pauses predictions without destroying the audio stream/buffer."""
        self.active = False

    def resume_listening(self):
        """Resumes predictions with cleared buffers to prevent pop-up bounces."""
        self.reset()
        self.cooldown_until = max(self.cooldown_until, time.time() + 0.8)
        self.active = True

    def reset(self):
        """Reset internal model and pre-roll gate buffers to purge previous wake phrase."""
        self._pre_roll.clear()
        self._hangover = 0
        self._idle_skipped = False
        if hasattr(self, 'oww_model'):
            try:
                self.oww_model.reset()
            except Exception:
                pass

    @staticmethod
    def _compute_ac_rms(audio_data: np.ndarray) -> float:
        """Compute AC RMS after removing DC offset (handles biased mic hardware)."""
        if audio_data.size == 0:
            return 0.0
        f32 = audio_data.astype(np.float32)
        ac = f32 - float(np.mean(f32))
        return float(np.sqrt(np.mean(ac * ac)))

    def _check_prediction(self, prediction: dict) -> bool:
        for model_name, score in prediction.items():
            if score > self.threshold:
                print(f"🐺 [ANUBIS]: Wake-word detected! ({model_name}: {score:.2f})")
                return True
        return False

    def process_frame(self, audio_data: np.ndarray) -> bool:
        """Gate silent frames via pre-roll ring buffer while preserving full context on speech."""
        self._pre_roll.append(audio_data)
        rms = self._compute_ac_rms(audio_data)
        speech_thresh = max(self.min_speech_rms, self._noise_rms * 2.0)

        if rms >= speech_thresh:
            self._hangover = self.hangover_frames
        elif self._hangover > 0:
            self._hangover -= 1
        else:
            self._noise_rms = min(120.0, max(2.0, 0.98 * self._noise_rms + 0.02 * rms))
            self._idle_skipped = True
            return False

        if self._idle_skipped:
            frames = list(self._pre_roll)
            self._idle_skipped = False
            if len(frames) > 5:
                prefix_pred = self.oww_model.predict(np.concatenate(frames[:-5]))
                if self._check_prediction(prefix_pred):
                    return True
                tail = frames[-5:]
            else:
                tail = frames
            for frame in tail:
                if self._check_prediction(self.oww_model.predict(frame)):
                    return True
            return False

        return self._check_prediction(self.oww_model.predict(audio_data))

    def _listen_loop(self):
        CHUNK = 1280
        FORMAT = pyaudio.paInt16
        CHANNELS = 1
        RATE = 16000

        audio = pyaudio.PyAudio()
        stream = audio.open(
            format=FORMAT,
            channels=CHANNELS,
            rate=RATE,
            input=True,
            frames_per_buffer=CHUNK
        )

        print("🐺 [ANUBIS]: Listening for wake-word...")

        while self.running:
            if not self.active:
                try:
                    if hasattr(stream, "is_active") and stream.is_active():
                        stream.stop_stream()
                except Exception:
                    pass
                time.sleep(0.08)
                continue

            try:
                if hasattr(stream, "is_active") and not stream.is_active():
                    stream.start_stream()
            except Exception:
                pass

            # Flush any stale backlogged frames so processing is strictly real-time
            try:
                avail = stream.get_read_available()
                if avail > CHUNK:
                    stream.read(avail, exception_on_overflow=False)
            except Exception:
                pass

            try:
                data = stream.read(CHUNK, exception_on_overflow=False)
            except Exception:
                continue

            if time.time() < self.cooldown_until:
                continue

            audio_data = np.frombuffer(data, dtype=np.int16)
            if self.process_frame(audio_data):
                self.cooldown_until = time.time() + 1.5
                self.reset()
                self.callback()

        try:
            stream.stop_stream()
            stream.close()
            audio.terminate()
        except Exception:
            pass
            pass
