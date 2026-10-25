"""Audio level meters for int16 PCM (numpy only; no LiveKit/Django).

Levels are reported in dBFS (0 dBFS = full scale, -inf = digital silence: every sample 0).
"Audible" means a chunk's RMS is at least AUDIBLE_RMS (about -44 dBFS).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)

FULL_SCALE = 32768.0
# int16 RMS above this counts as "audible" (decoded WebRTC tracks emit silent frames too).
AUDIBLE_RMS = 200.0
# Chunks (10 ms frames, or 100 ms recorder chunks) needed before we call it "speech".
SPEECH_MIN_AUDIBLE_CHUNKS = 20
# Peak below this (-60 dBFS) is codec noise, not sound: an Opus track carrying digital
# silence decodes to a peak around -84 dBFS, so "peak == 0" alone would miss it.
NEAR_SILENT_PEAK = 33


def dbfs(level: float) -> str:
    return "-inf dBFS" if level <= 0 else f"{20 * math.log10(level / FULL_SCALE):.1f} dBFS"


class LevelMeter:
    """Running RMS/peak meter with run totals and a resettable window.

    With `interval` set, observe() logs (and resets) the window every `interval` seconds.
    With `interval=None`, the caller reads the window itself via take_window().
    """

    def __init__(self, label: str, interval: float | None,
                 clock: Callable[[], float] = time.monotonic,
                 log: logging.Logger | None = None) -> None:
        self.label = label
        self.interval = interval
        self._clock = clock
        self._log = log or logger
        self.chunks = 0             # total chunks observed
        self.audible_chunks = 0
        self.peak = 0               # whole-run peak (int16 magnitude)
        self._win_sq = 0.0
        self._win_samples = 0
        self._win_peak = 0
        self._win_chunks = 0
        self._next_log: float | None = None

    @property
    def silent(self) -> bool:
        """True if nothing but exact zeros was seen (or nothing at all)."""
        return self.peak == 0

    @property
    def near_silent(self) -> bool:
        """Not exact zeros, but nothing above the codec noise floor either."""
        return 0 < self.peak < NEAR_SILENT_PEAK

    @property
    def heard_speech(self) -> bool:
        return self.audible_chunks >= SPEECH_MIN_AUDIBLE_CHUNKS

    def observe(self, pcm: bytes | memoryview) -> float:
        """Add one chunk of int16 PCM. Returns the chunk's RMS."""
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.int32)
        if samples.size == 0:
            return 0.0
        sq = float(np.square(samples, dtype=np.float64).sum())
        peak = int(np.abs(samples).max())
        rms = math.sqrt(sq / samples.size)
        self.chunks += 1
        self.audible_chunks += rms >= AUDIBLE_RMS
        self.peak = max(self.peak, peak)
        self._win_sq += sq
        self._win_samples += samples.size
        self._win_peak = max(self._win_peak, peak)
        self._win_chunks += 1
        if self.interval is not None:
            now = self._clock()
            if self._next_log is None:
                self._next_log = now + self.interval
            elif now >= self._next_log:
                self.flush()
                self._next_log = now + self.interval
        return rms

    def take_window(self) -> tuple[float, int, int]:
        """Return (rms, peak, chunks) for the current window and start a new one."""
        rms = math.sqrt(self._win_sq / self._win_samples) if self._win_samples else 0.0
        result = (rms, self._win_peak, self._win_chunks)
        self._win_sq, self._win_samples, self._win_peak, self._win_chunks = 0.0, 0, 0, 0
        return result

    def flush(self) -> None:
        """Log the current window (if any) and start a new one."""
        if not self._win_samples:
            return
        rms, peak, chunks = self.take_window()
        self._log.info("[meter] %-28s rms=%-10s peak=%-10s frames=%-5d total=%d",
                       self.label, dbfs(rms), dbfs(peak), chunks, self.chunks)

    def describe(self) -> str:
        return f"peak {dbfs(self.peak)}, {self.audible_chunks}/{self.chunks} audible chunks"
