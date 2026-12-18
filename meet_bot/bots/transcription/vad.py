"""Voice activity detection: level frames -> Speech_Regions (design §5.2; Req 7.4).

An energy detector with an adaptive noise floor. It is deterministic, needs no model and no
network, and works well on Meet's already noise-suppressed audio:

    speech[i] = e[i] > max(floor[i] + margin_db, abs_min_dbfs)
    floor[i]  = 10th percentile of e over a 10 s centred window, at least floor_min_dbfs
    enter a region after `enter_frames` speech frames, leave after `hangover_ms` quiet
    then drop regions shorter than `min_speech_ms` and merge gaps under `merge_gap_ms`

Times are on the Recording_Clock of the Levels that went in. Pure numpy: no Django here, so
`transcribe_file` and the tests can use it directly. A `Vad` protocol is deliberately not
needed yet - nothing in the requirements depends on the detector's internals.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .audio import Levels

# How often the adaptive floor is recomputed. The floor tracks room noise, which changes over
# seconds, so one value per second (from a centred 10 s window) is plenty and keeps a 4 h
# recording cheap.
FLOOR_STEP_MS = 1000


@dataclass(frozen=True)
class VadConfig:
    """Tuning knobs; the defaults are the ones in the design (settings override them)."""

    margin_db: float = 10.0
    abs_min_dbfs: float = -55.0
    floor_percentile: float = 10.0
    floor_window_ms: int = 10_000
    floor_min_dbfs: float = -70.0
    enter_frames: int = 3
    hangover_ms: int = 300
    min_speech_ms: int = 150
    merge_gap_ms: int = 200


@dataclass(frozen=True, order=True)
class SpeechRegion:
    """One stretch of speech, in milliseconds on the clock of the levels it came from."""

    start_ms: int
    end_ms: int

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


def noise_floor(dbfs: np.ndarray, levels: Levels, config: VadConfig) -> np.ndarray:
    """Per-frame noise floor: a percentile over a centred window, held for FLOOR_STEP_MS."""
    if dbfs.size == 0:
        return dbfs
    step = max(1, FLOOR_STEP_MS // levels.hop_ms)
    half = max(step, config.floor_window_ms // (2 * levels.hop_ms))
    floor = np.empty(dbfs.size, dtype=np.float32)
    for start in range(0, dbfs.size, step):
        window = dbfs[max(0, start - half):min(dbfs.size, start + step + half)]
        value = float(np.percentile(window, config.floor_percentile))
        floor[start:start + step] = max(value, config.floor_min_dbfs)
    return floor


def detect(levels: Levels, config: VadConfig | None = None) -> list[SpeechRegion]:
    """Speech_Regions in one Recording. Same input and settings -> same output (Req 7.4)."""
    config = config or VadConfig()
    dbfs = levels.dbfs
    if dbfs.size == 0:
        return []
    threshold = np.maximum(noise_floor(dbfs, levels, config) + config.margin_db,
                           config.abs_min_dbfs)
    speech = dbfs > threshold
    regions = _regions_from_frames(speech, levels, config)
    regions = [r for r in regions if r.duration_ms >= config.min_speech_ms]
    return _merge_close(regions, config.merge_gap_ms)


def _regions_from_frames(speech: np.ndarray, levels: Levels,
                         config: VadConfig) -> list[SpeechRegion]:
    """Enter after `enter_frames` speech frames; leave after `hangover_ms` of quiet."""
    hop = levels.hop_ms
    hangover_frames = max(0, config.hangover_ms // hop)
    needed = max(1, config.enter_frames)
    regions: list[SpeechRegion] = []
    run = 0                 # consecutive speech frames while outside a region
    quiet = 0               # consecutive quiet frames while inside a region
    start: int | None = None
    last_speech = 0
    for index, is_speech in enumerate(speech.tolist()):
        if start is None:
            if is_speech:
                run += 1
                if run >= needed:
                    start = index - needed + 1
                    last_speech = index
                    quiet = 0
            else:
                run = 0
            continue
        if is_speech:
            last_speech = index
            quiet = 0
            continue
        quiet += 1
        if quiet > hangover_frames:
            regions.append(SpeechRegion(start * hop, (last_speech + 1) * hop))
            start, run, quiet = None, 0, 0
    if start is not None:
        regions.append(SpeechRegion(start * hop, (last_speech + 1) * hop))
    return regions


def _merge_close(regions: list[SpeechRegion], merge_gap_ms: int) -> list[SpeechRegion]:
    merged: list[SpeechRegion] = []
    for region in sorted(regions):
        if merged and region.start_ms - merged[-1].end_ms < merge_gap_ms:
            merged[-1] = SpeechRegion(merged[-1].start_ms, max(merged[-1].end_ms,
                                                               region.end_ms))
            continue
        merged.append(region)
    return merged


# ---- helpers used by the Turn_Builder and the Unit_Planner -----------------------------
def onsets(regions: list[SpeechRegion]) -> list[int]:
    return [region.start_ms for region in regions]


def offsets(regions: list[SpeechRegion]) -> list[int]:
    return [region.end_ms for region in regions]


def gaps(regions: list[SpeechRegion], start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """Stretches inside [start_ms, end_ms) that no region covers."""
    return subtract([(start_ms, end_ms)],
                    [(region.start_ms, region.end_ms) for region in regions])


def covered_ms(regions: list[SpeechRegion], start_ms: int, end_ms: int) -> int:
    """How much of [start_ms, end_ms) the regions cover."""
    total = 0
    for region in regions:
        total += max(0, min(end_ms, region.end_ms) - max(start_ms, region.start_ms))
    return total


def subtract(spans: list[tuple[int, int]],
             holes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """`spans` minus `holes`, both as [start, end) pairs; the result is sorted and disjoint."""
    ordered = sorted((s, e) for s, e in holes if e > s)
    out: list[tuple[int, int]] = []
    for start, end in sorted(span for span in spans if span[1] > span[0]):
        cursor = start
        for hole_start, hole_end in ordered:
            if hole_end <= cursor or hole_start >= end:
                continue
            if hole_start > cursor:
                out.append((cursor, min(hole_start, end)))
            cursor = max(cursor, hole_end)
            if cursor >= end:
                break
        if cursor < end:
            out.append((cursor, end))
    return out


def union(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Overlapping or touching [start, end) pairs merged into the fewest spans."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(span for span in spans if span[1] > span[0]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
            continue
        out.append((start, end))
    return out


def intersect(spans: list[tuple[int, int]],
              window: tuple[int, int]) -> list[tuple[int, int]]:
    """The parts of `spans` inside `window`."""
    start, end = window
    out = []
    for span_start, span_end in spans:
        low, high = max(start, span_start), min(end, span_end)
        if high > low:
            out.append((low, high))
    return out
