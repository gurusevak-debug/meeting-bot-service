"""Audio reader and VAD (spec tasks 5.1, 5.2; Req 4.3, 4.4, 7.4).

Synthetic WAVs are generated in the test itself: tone bursts at known millisecond
positions over quiet noise, so the expected Speech_Regions are known exactly. Nothing here
touches a real recording, the network or the database.
"""

from __future__ import annotations

import math
import shutil
import struct
import tempfile
from pathlib import Path

import numpy as np
from django.test import SimpleTestCase

from bots.transcription import audio, vad

RATE = 16000


def write_wav(path: Path, samples: np.ndarray, rate: int = RATE, channels: int = 1,
              declared_data_bytes: int | None = None, extra_chunk: bool = False) -> Path:
    """Write a 16-bit PCM WAV. `declared_data_bytes` writes a deliberately wrong header."""
    pcm = np.clip(samples, -1.0, 1.0)
    raw = (pcm * 32767).astype("<i2").tobytes()
    data_size = len(raw) if declared_data_bytes is None else declared_data_bytes
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * 2, channels * 2, 16)
    chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt
    if extra_chunk:                       # a LIST chunk before `data`, as some writers add
        body = b"INFOISFT" + struct.pack("<I", 4) + b"test"
        chunks += b"LIST" + struct.pack("<I", len(body)) + body
    chunks += b"data" + struct.pack("<I", data_size)
    riff = b"RIFF" + struct.pack("<I", 4 + len(chunks) + len(raw)) + b"WAVE" + chunks + raw
    path.write_bytes(riff)
    return path


def tone(duration_ms: int, freq: float = 220.0, amplitude: float = 0.4,
         rate: int = RATE) -> np.ndarray:
    n = int(rate * duration_ms / 1000)
    t = np.arange(n) / rate
    return amplitude * np.sin(2 * math.pi * freq * t)


def quiet(duration_ms: int, amplitude: float = 0.0008, rate: int = RATE,
          seed: int = 7) -> np.ndarray:
    n = int(rate * duration_ms / 1000)
    rng = np.random.default_rng(seed)
    return amplitude * rng.standard_normal(n)


def build(segments: list[tuple[str, int]], seed: int = 7) -> np.ndarray:
    """Concatenate ("tone"|"quiet", duration_ms) segments into one signal."""
    parts = []
    for index, (kind, duration_ms) in enumerate(segments):
        parts.append(tone(duration_ms) if kind == "tone"
                     else quiet(duration_ms, seed=seed + index))
    return np.concatenate(parts) if parts else np.zeros(0)


class WavMixin:
    def tmp_path(self, name: str = "a.wav") -> Path:
        directory = Path(tempfile.mkdtemp(prefix="meetbot-audio-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        return directory / name

    def wav(self, samples: np.ndarray, **kwargs) -> Path:
        return write_wav(self.tmp_path(), samples, **kwargs)


class AudioProbeTests(WavMixin, SimpleTestCase):
    """Req 4.3: length comes from the data size, never from the header count."""

    def test_length_from_the_data_size_with_a_wrong_header_count(self):
        path = self.wav(quiet(1000), declared_data_bytes=0)   # a killed recorder's header
        probe = audio.probe(path)
        self.assertEqual(probe.data_bytes, RATE * 2)
        self.assertEqual(probe.duration_ms, 1000)

    def test_chunks_before_data_are_skipped(self):
        path = self.wav(quiet(500), extra_chunk=True)
        self.assertEqual(audio.probe(path).duration_ms, 500)

    def test_the_hashed_bytes_limit_is_respected(self):
        path = self.wav(quiet(2000))
        probe = audio.probe(path, hashed_bytes=RATE * 2)      # only the first second
        self.assertEqual(probe.duration_ms, 1000)

    def test_an_odd_tail_is_rounded_down_to_whole_frames(self):
        path = self.wav(quiet(100))
        with open(path, "ab") as handle:
            handle.write(b"\x01")                             # half a sample frame
        self.assertEqual(audio.probe(path).duration_ms, 100)

    def test_a_non_wav_file_is_unreadable(self):
        path = self.tmp_path()
        path.write_bytes(b"not a wav at all")
        with self.assertRaises(audio.UnreadableAudio):
            audio.probe(path)


class LevelsTests(WavMixin, SimpleTestCase):
    """Req 4.3: 20 ms frames, 10 ms hop, RMS dBFS, read in blocks."""

    def test_frame_count_follows_the_hop(self):
        levels = audio.levels(self.wav(quiet(1000)))
        self.assertEqual(levels.hop_ms, 10)
        self.assertEqual(levels.window_ms, 20)
        self.assertEqual(levels.frame_count, 100)
        self.assertEqual(levels.duration_ms, 1000)
        self.assertEqual(levels.dbfs.dtype, np.float32)

    def test_loud_and_quiet_frames_differ(self):
        levels = audio.levels(self.wav(build([("quiet", 500), ("tone", 500)])))
        first_half = levels.dbfs[:40]
        second_half = levels.dbfs[60:]
        self.assertLess(float(first_half.max()), -40.0)
        self.assertGreater(float(second_half.min()), -20.0)

    def test_full_scale_is_about_zero_dbfs(self):
        samples = np.ones(RATE // 2)
        self.assertAlmostEqual(float(audio.levels(self.wav(samples)).dbfs.max()), 0.0,
                               delta=0.1)
    def test_digital_silence_is_floored(self):
        levels = audio.levels(self.wav(np.zeros(RATE // 2)))
        self.assertEqual(float(levels.dbfs.max()), audio.SILENCE_DBFS)

    def test_peak_over_a_window(self):
        levels = audio.levels(self.wav(build([("quiet", 400), ("tone", 200),
                                              ("quiet", 400)])))
        self.assertGreater(levels.peak_dbfs(400, 600), -20.0)
        self.assertLess(levels.peak_dbfs(0, 350), -40.0)
        self.assertEqual(levels.peak_dbfs(5000, 6000), audio.SILENCE_DBFS)  # past the end

    def test_levels_are_the_same_every_time(self):
        path = self.wav(build([("quiet", 200), ("tone", 300), ("quiet", 200)]))
        first, second = audio.levels(path), audio.levels(path)
        self.assertTrue(np.array_equal(first.dbfs, second.dbfs))

    def test_a_long_file_is_read_in_blocks(self):
        path = self.wav(quiet(3000))
        sizes: list[int] = []
        original = audio.read_pcm_block

        def spy(handle, frames, layout):
            sizes.append(frames)
            return original(handle, frames, layout)

        with self.settings():                       # no settings needed; keep the patch local
            audio.read_pcm_block = spy
            try:
                levels = audio.levels(path, block_seconds=1)
            finally:
                audio.read_pcm_block = original
        self.assertEqual(levels.frame_count, 300)
        self.assertTrue(sizes)
        self.assertTrue(all(size <= RATE for size in sizes), sizes)

    def test_stereo_is_mixed_down(self):
        mono = build([("quiet", 200), ("tone", 200)])
        stereo = np.repeat(mono, 2)
        path = self.wav(stereo, channels=2)
        levels = audio.levels(path)
        self.assertEqual(levels.duration_ms, 400)
        self.assertGreater(levels.peak_dbfs(200, 400), -20.0)


class ClipTests(WavMixin, SimpleTestCase):
    """Req 4.3 / 8.5: a clip is a fresh 44-byte header plus the PCM slice."""

    def test_a_clip_has_a_valid_header_and_the_right_length(self):
        path = self.wav(build([("quiet", 500), ("tone", 500)]))
        blob = audio.clip(path, 500, 1000)
        self.assertEqual(blob[:4], b"RIFF")
        self.assertEqual(blob[8:12], b"WAVE")
        self.assertEqual(len(blob), 44 + RATE * 2 // 2)
        self.assertEqual(struct.unpack("<I", blob[40:44])[0], len(blob) - 44)
        self.assertEqual(struct.unpack("<I", blob[4:8])[0], len(blob) - 8)

    def test_a_clip_holds_the_requested_audio(self):
        path = self.wav(build([("quiet", 500), ("tone", 500)]))
        loud = np.frombuffer(audio.clip(path, 500, 1000)[44:], dtype="<i2")
        hush = np.frombuffer(audio.clip(path, 0, 500)[44:], dtype="<i2")
        self.assertGreater(np.abs(loud).mean(), 10 * np.abs(hush).mean())

    def test_a_clip_is_clamped_to_the_file(self):
        path = self.wav(quiet(500))
        self.assertEqual(len(audio.clip(path, 400, 9000)), 44 + RATE * 2 // 10)
        self.assertEqual(len(audio.clip(path, 9000, 9500)), 44)

    def test_a_clip_respects_the_hashed_prefix(self):
        path = self.wav(quiet(2000))
        blob = audio.clip(path, 0, 2000, hashed_bytes=RATE * 2)
        self.assertEqual(len(blob), 44 + RATE * 2)


class VadTests(WavMixin, SimpleTestCase):
    """Req 7.4: deterministic energy VAD with the documented post-processing."""

    def regions(self, segments, config: vad.VadConfig | None = None):
        path = self.wav(build(segments))
        return vad.detect(audio.levels(path), config or vad.VadConfig())

    def assert_close(self, regions, expected, tolerance=30):
        self.assertEqual(len(regions), len(expected), regions)
        for region, (start, end) in zip(regions, expected):
            self.assertAlmostEqual(region.start_ms, start, delta=tolerance)
            self.assertAlmostEqual(region.end_ms, end, delta=tolerance)

    def test_one_burst_is_found_within_30_ms(self):
        regions = self.regions([("quiet", 1000), ("tone", 800), ("quiet", 1000)])
        self.assert_close(regions, [(1000, 1800)])

    def test_two_bursts_separated_by_a_long_gap(self):
        regions = self.regions([("quiet", 500), ("tone", 600), ("quiet", 900),
                                ("tone", 700), ("quiet", 500)])
        self.assert_close(regions, [(500, 1100), (2000, 2700)])

    def test_a_dip_shorter_than_the_hangover_keeps_one_region(self):
        regions = self.regions([("quiet", 500), ("tone", 400), ("quiet", 150),
                                ("tone", 400), ("quiet", 500)])
        self.assert_close(regions, [(500, 1450)])

    def test_a_gap_longer_than_the_hangover_splits(self):
        regions = self.regions([("quiet", 500), ("tone", 400), ("quiet", 600),
                                ("tone", 400), ("quiet", 500)])
        self.assertEqual(len(regions), 2, regions)

    def test_a_burst_shorter_than_the_minimum_is_dropped(self):
        regions = self.regions([("quiet", 800), ("tone", 60), ("quiet", 800)])
        self.assertEqual(regions, [])

    def test_the_merge_gap_joins_near_regions(self):
        config = vad.VadConfig(hangover_ms=0, merge_gap_ms=400)
        regions = self.regions([("quiet", 500), ("tone", 300), ("quiet", 300),
                                ("tone", 300), ("quiet", 500)], config)
        self.assertEqual(len(regions), 1, regions)

    def test_silence_only_gives_no_regions(self):
        self.assertEqual(self.regions([("quiet", 2000)]), [])

    def test_speech_over_loud_noise_still_stands_out(self):
        """The adaptive floor follows the noise level, so the margin still applies."""
        noisy = np.concatenate([quiet(800, amplitude=0.02),
                                tone(600, amplitude=0.4) + quiet(600, amplitude=0.02),
                                quiet(800, amplitude=0.02)])
        regions = vad.detect(audio.levels(self.wav(noisy)), vad.VadConfig())
        self.assert_close(regions, [(800, 1400)], tolerance=60)

    def test_detection_is_deterministic(self):
        segments = [("quiet", 300), ("tone", 400), ("quiet", 500), ("tone", 300)]
        path = self.wav(build(segments))
        levels = audio.levels(path)
        self.assertEqual(vad.detect(levels, vad.VadConfig()),
                         vad.detect(levels, vad.VadConfig()))

    def test_regions_are_ordered_and_disjoint(self):
        regions = self.regions([("quiet", 300), ("tone", 300), ("quiet", 600),
                                ("tone", 300), ("quiet", 600), ("tone", 300)])
        for earlier, later in zip(regions, regions[1:]):
            self.assertLess(earlier.end_ms, later.start_ms)
            self.assertLess(earlier.start_ms, earlier.end_ms)


class RegionHelperTests(SimpleTestCase):
    """Helpers the Turn_Builder and Unit_Planner use."""

    REGIONS = [vad.SpeechRegion(100, 400), vad.SpeechRegion(1000, 1500)]

    def test_onsets_and_offsets(self):
        self.assertEqual(vad.onsets(self.REGIONS), [100, 1000])
        self.assertEqual(vad.offsets(self.REGIONS), [400, 1500])

    def test_gaps_between_regions_inside_a_window(self):
        self.assertEqual(vad.gaps(self.REGIONS, 100, 1500), [(400, 1000)])
        self.assertEqual(vad.gaps(self.REGIONS, 0, 2000),
                         [(0, 100), (400, 1000), (1500, 2000)])

    def test_covered_ms(self):
        self.assertEqual(vad.covered_ms(self.REGIONS, 0, 2000), 800)
        self.assertEqual(vad.covered_ms(self.REGIONS, 200, 1200), 400)

    def test_subtract_keeps_the_uncovered_parts(self):
        self.assertEqual(vad.subtract([(0, 2000)], [(100, 400), (1000, 1500)]),
                         [(0, 100), (400, 1000), (1500, 2000)])
