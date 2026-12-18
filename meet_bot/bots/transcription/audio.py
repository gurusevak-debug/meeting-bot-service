"""Audio_Reader basics: WAV layout, usable PCM length and the prefix fingerprint (design §5.1).

A recorder that was killed never rewrites its RIFF/`data` sizes, so header counts are
ignored: the `data` chunk is found by walking the chunks, and the PCM length is whatever
follows it in the file, cut to `hashed_bytes` once a fingerprint exists and rounded down to
whole sample frames (Req 4.3).

The fingerprint hashes PCM bytes only (from the `data` payload offset), never the RIFF
header: a stalled recorder that resumes after recovery rewrites the header and appends audio,
and neither may break verification of the prefix that was fingerprinted (Req 4.5-4.7).
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

HASH_BLOCK_BYTES = 1024 * 1024
MAX_CHUNKS = 64             # a real WAV has 2-4 chunks before `data`
FMT_MIN_BYTES = 16
WAV_HEADER_BYTES = 44

# Level frames: 20 ms of audio every 10 ms, shared by the VAD and the unit silence check.
LEVEL_WINDOW_MS = 20
LEVEL_HOP_MS = 10
# PCM is read in blocks of this many seconds, so a 4 h file never sits in memory at once.
BLOCK_SECONDS = 10
# dBFS reported for digital silence (log(0) has no value).
SILENCE_DBFS = -120.0


class UnreadableAudio(ValueError):
    """The file is not a WAV we can read (bad RIFF header, no fmt/data chunk)."""


@dataclass(frozen=True)
class WavLayout:
    data_offset: int        # file offset of the first PCM byte
    sample_rate: int
    channels: int
    bits_per_sample: int

    @property
    def block_align(self) -> int:
        """Bytes per sample frame (all channels)."""
        return max(1, self.channels * self.bits_per_sample // 8)


@dataclass(frozen=True)
class AudioProbe:
    size_bytes: int         # whole file
    data_bytes: int         # usable PCM bytes (whole frames)
    duration_ms: int
    layout: WavLayout


def read_layout(path: Path) -> WavLayout:
    """Walk the RIFF chunks up to `data`. Raises UnreadableAudio / OSError."""
    fmt: tuple[int, int, int] | None = None
    with open(path, "rb") as fh:
        head = fh.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise UnreadableAudio("not a RIFF/WAVE file")
        pos = 12
        for _ in range(MAX_CHUNKS):
            fh.seek(pos)
            header = fh.read(8)
            if len(header) < 8:
                break
            chunk_id, size = header[:4], struct.unpack("<I", header[4:])[0]
            if chunk_id == b"data":
                if fmt is None:
                    raise UnreadableAudio("data chunk before fmt chunk")
                channels, rate, bits = fmt
                return WavLayout(pos + 8, rate, channels, bits)
            if chunk_id == b"fmt ":
                body = fh.read(size)
                if len(body) < FMT_MIN_BYTES:
                    raise UnreadableAudio("short fmt chunk")
                _, channels, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
                if channels < 1 or rate < 1 or bits < 8:
                    raise UnreadableAudio("invalid fmt chunk")
                fmt = (channels, rate, bits)
            pos += 8 + size + (size & 1)      # chunks are padded to an even size
    raise UnreadableAudio("no data chunk")


def usable_data_bytes(file_size: int, layout: WavLayout, hashed_bytes: int | None = None) -> int:
    """min(file_size - data_offset, hashed_bytes or ∞), rounded down to whole frames."""
    available = max(0, file_size - layout.data_offset)
    if hashed_bytes is not None:
        available = min(available, hashed_bytes)
    return available - available % layout.block_align


def duration_ms(data_bytes: int, layout: WavLayout) -> int:
    frames = data_bytes // layout.block_align
    return frames * 1000 // layout.sample_rate


def probe(path: Path, hashed_bytes: int | None = None) -> AudioProbe:
    """File size, usable PCM bytes and duration from the file itself (header counts ignored)."""
    layout = read_layout(path)
    size = path.stat().st_size
    data = usable_data_bytes(size, layout, hashed_bytes)
    return AudioProbe(size_bytes=size, data_bytes=data, duration_ms=duration_ms(data, layout),
                      layout=layout)


def prefix_sha256(path: Path, offset: int, length: int) -> str:
    """SHA-256 of `length` bytes from `offset`, streamed in 1 MiB blocks.

    Raises UnreadableAudio if the file is shorter than that (it was truncated)."""
    digest = hashlib.sha256()
    remaining = length
    with open(path, "rb") as fh:
        fh.seek(offset)
        while remaining > 0:
            block = fh.read(min(HASH_BLOCK_BYTES, remaining))
            if not block:
                raise UnreadableAudio(f"file ended {remaining} bytes before the hashed prefix")
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


# ---- levels (Req 4.3) ------------------------------------------------------------------
@dataclass(frozen=True)
class Levels:
    """RMS dBFS of every `hop_ms` frame of one Recording, on the Recording_Clock.

    One pass over the audio serves both the VAD (Req 7.4) and the unit silence check
    (Req 8.6), so the file is read once. Frame `i` covers `[i*hop_ms, i*hop_ms+window_ms)`.
    """

    dbfs: np.ndarray            # float32, one value per frame
    hop_ms: int
    window_ms: int
    sample_rate: int
    channels: int
    data_bytes: int

    @property
    def frame_count(self) -> int:
        return int(self.dbfs.size)

    @property
    def duration_ms(self) -> int:
        block_align = max(1, self.channels * 2)
        return (self.data_bytes // block_align) * 1000 // self.sample_rate

    def frame_slice(self, start_ms: int, end_ms: int) -> slice:
        """Frames whose start lies in [start_ms, end_ms)."""
        first = max(0, start_ms // self.hop_ms)
        last = min(self.frame_count, -(-max(0, end_ms) // self.hop_ms))
        return slice(first, max(first, last))

    def peak_dbfs(self, start_ms: int, end_ms: int) -> float:
        """Loudest frame in the window; SILENCE_DBFS when the window holds no frame."""
        window = self.dbfs[self.frame_slice(start_ms, end_ms)]
        return float(window.max()) if window.size else SILENCE_DBFS


def read_pcm_block(handle, frames: int, layout: WavLayout) -> np.ndarray:
    """Read up to `frames` sample frames as mono float32 in [-1, 1] (seam for tests)."""
    raw = handle.read(frames * layout.block_align)
    if not raw:
        return np.zeros(0, dtype=np.float32)
    usable = len(raw) - len(raw) % layout.block_align
    samples = np.frombuffer(raw[:usable], dtype="<i2").astype(np.float32) / 32768.0
    if layout.channels > 1:
        samples = samples.reshape(-1, layout.channels).mean(axis=1)
    return samples


def _dbfs(rms: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore"):
        values = 20.0 * np.log10(np.maximum(rms, 0.0))
    return np.maximum(np.nan_to_num(values, neginf=SILENCE_DBFS), SILENCE_DBFS).astype(
        np.float32)


def levels(path: Path, hashed_bytes: int | None = None, window_ms: int = LEVEL_WINDOW_MS,
           hop_ms: int = LEVEL_HOP_MS, block_seconds: int = BLOCK_SECONDS) -> Levels:
    """RMS dBFS frames for the whole usable part of a WAV, read in blocks (Req 4.3)."""
    layout = read_layout(path)
    data_bytes = usable_data_bytes(path.stat().st_size, layout, hashed_bytes)
    hop = max(1, layout.sample_rate * hop_ms // 1000)
    window = max(hop, layout.sample_rate * window_ms // 1000)
    total_samples = data_bytes // layout.block_align
    count = total_samples // hop
    out = np.empty(count, dtype=np.float32)
    written = 0
    pending = np.zeros(0, dtype=np.float32)
    block_frames = max(window, layout.sample_rate * max(1, block_seconds))
    with open(path, "rb") as handle:
        handle.seek(layout.data_offset)
        remaining = data_bytes // layout.block_align
        while remaining > 0 and written < count:
            chunk = read_pcm_block(handle, min(block_frames, remaining), layout)
            if chunk.size == 0:
                break
            remaining -= chunk.size
            pending = chunk if pending.size == 0 else np.concatenate((pending, chunk))
            written, pending = _emit_frames(out, written, count, pending, hop, window)
    # The last frames see a window truncated by the end of the audio.
    while written < count:
        segment = pending[:window]
        out[written] = _dbfs(np.sqrt(np.mean(segment ** 2, dtype=np.float64))
                             if segment.size else np.float64(0.0))
        pending = pending[hop:]
        written += 1
    return Levels(dbfs=out, hop_ms=hop_ms, window_ms=window_ms,
                  sample_rate=layout.sample_rate, channels=layout.channels,
                  data_bytes=data_bytes)


def _emit_frames(out: np.ndarray, written: int, count: int, pending: np.ndarray, hop: int,
                 window: int) -> tuple[int, np.ndarray]:
    """Fill every frame whose full window fits in `pending`; return the new state."""
    if pending.size < window:
        return written, pending
    available = (pending.size - window) // hop + 1
    n = min(available, count - written)
    if n <= 0:
        return written, pending
    windows = np.lib.stride_tricks.sliding_window_view(pending, window)[::hop][:n]
    rms = np.sqrt(np.mean(windows.astype(np.float64) ** 2, axis=1))
    out[written:written + n] = _dbfs(rms)
    return written + n, pending[n * hop:]


# ---- clips (Req 8.5) ------------------------------------------------------------------
def wav_header(data_bytes: int, sample_rate: int, channels: int = 1,
               bits_per_sample: int = 16) -> bytes:
    """A fresh 44-byte canonical WAV header (never reuse the recorder's)."""
    byte_rate = sample_rate * channels * bits_per_sample // 8
    block_align = channels * bits_per_sample // 8
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, channels, sample_rate, byte_rate, block_align,
                          bits_per_sample)
            + b"data" + struct.pack("<I", data_bytes))


def clip(path: Path, start_ms: int, end_ms: int, hashed_bytes: int | None = None) -> bytes:
    """One WAV in memory: header + the PCM between the two times (Recording_Clock).

    The window is clamped to the usable audio, so a padded unit near the end of a file
    simply gets less audio instead of failing (Req 8.2).
    """
    layout = read_layout(path)
    data_bytes = usable_data_bytes(path.stat().st_size, layout, hashed_bytes)
    total_samples = data_bytes // layout.block_align
    first = min(max(0, int(start_ms) * layout.sample_rate // 1000), total_samples)
    last = min(max(first, int(end_ms) * layout.sample_rate // 1000), total_samples)
    length = (last - first) * layout.block_align
    with open(path, "rb") as handle:
        handle.seek(layout.data_offset + first * layout.block_align)
        pcm = handle.read(length) if length else b""
    return wav_header(len(pcm), layout.sample_rate, layout.channels,
                      layout.bits_per_sample) + pcm
