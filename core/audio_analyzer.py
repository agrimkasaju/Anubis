"""Pure-NumPy 3-band speech audio analyzer for driving Orion/Noiro visage choreography."""

from __future__ import annotations

import math
import numpy as np


def _clamp01(val: float) -> float:
    if not math.isfinite(val):
        return 0.0
    if val <= 0.0:
        return 0.0
    if val >= 1.0:
        return 1.0
    return float(val)


def analyze_audio_frame(
    samples: np.ndarray,
    sample_rate: int = 24000,
) -> tuple[float, float, float, float]:
    """Compute perceptual overall level and 3 speech frequency bands from PCM audio.

    Args:
        samples: 1D or 2D (e.g. ``(N, 1)``) PCM array in ``int16`` or floating-point format.
        sample_rate: Audio sample rate in Hz (defaults to 24000).

    Returns:
        Tuple ``(level, low, mid, high)`` with each element clamped to ``[0.0, 1.0]``:
        - ``level``: perceptual overall speech RMS envelope
        - ``low``: 80–350 Hz fundamental / chest resonance
        - ``mid``: 350–2000 Hz vocal formants
        - ``high``: 2000–6500 Hz sibilants / consonants
    """
    if samples is None:
        return (0.0, 0.0, 0.0, 0.0)

    arr = np.asarray(samples)
    if arr.size == 0:
        return (0.0, 0.0, 0.0, 0.0)

    if np.issubdtype(arr.dtype, np.integer):
        x = arr.reshape(-1).astype(np.float32) / 32768.0
    else:
        x = arr.reshape(-1).astype(np.float32, copy=False)

    n = x.size
    if n == 0:
        return (0.0, 0.0, 0.0, 0.0)

    # Remove DC offset so silence/bias never drives false motion
    x = x - float(np.mean(x))
    rms = float(np.sqrt(np.mean(x * x)))
    if not math.isfinite(rms) or rms < 0.006:
        return (0.0, 0.0, 0.0, 0.0)

    level = _clamp01((rms * 5.2) ** 0.72)
    if n < 8 or sample_rate <= 0:
        return (level, level, level, level)

    window = np.hanning(n).astype(np.float32)
    spec = np.fft.rfft(x * window)
    # Normalize by N * 0.5 (Hann coherent gain) so Parseval band RMS matches time-domain amplitude
    mag = np.abs(spec) / (float(n) * 0.5)
    freqs = np.fft.rfftfreq(n, d=1.0 / float(sample_rate))

    def _band_energy(f_lo: float, f_hi: float, inclusive_hi: bool = False) -> float:
        if inclusive_hi:
            mask = (freqs >= f_lo) & (freqs <= f_hi)
        else:
            mask = (freqs >= f_lo) & (freqs < f_hi)
        if not np.any(mask):
            return 0.0
        band_rms = float(np.sqrt(np.sum(mag[mask] ** 2)))
        return _clamp01((band_rms * 5.2) ** 0.72)

    low = _band_energy(80.0, 350.0, inclusive_hi=False)
    mid = _band_energy(350.0, 2000.0, inclusive_hi=False)
    high = _band_energy(2000.0, 6500.0, inclusive_hi=True)

    return (level, low, mid, high)
