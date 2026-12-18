"""Unit_Planner tests and Property 8 (spec tasks 5.6, 5.7; Req 8).

**Property 8: Unit partition** - the parts of one turn (before padding) cover the turn
exactly, with no gap and no overlap.
**Validates: Requirements 8.2, 8.11**

Pure: hand-written turns, regions and fake Levels. No audio file is read; `FakeLevels`
answers `peak_dbfs` from a list of loud windows, which is all the planner asks for.
"""

from __future__ import annotations

import random

from django.test import SimpleTestCase

from bots.transcription.turns import (
    MeetingClock,
    RecordingSpan,
    TurnDraft,
    UnattributedRegion,
)
from bots.transcription.units import UnitConfig, plan, unit_key
from bots.transcription.vad import SpeechRegion

T0 = 1_700_000_000_000
ASHA, BIKRAM = 1, 2
RATE = 16000


class FakeLevels:
    """Stands in for audio.Levels: loud inside `loud` windows (Recording_Clock), else quiet."""

    def __init__(self, loud=((0, 10 ** 9),), quiet_dbfs=-80.0, loud_dbfs=-20.0):
        self.loud = tuple(loud)
        self.quiet_dbfs = quiet_dbfs
        self.loud_dbfs = loud_dbfs

    def peak_dbfs(self, start_ms: int, end_ms: int) -> float:
        for low, high in self.loud:
            if start_ms < high and low < end_ms:
                return self.loud_dbfs
        return self.quiet_dbfs


def clock(*spans) -> MeetingClock:
    return MeetingClock([RecordingSpan(rid, T0 + offset, duration, RATE, 1)
                         for rid, offset, duration in spans] or
                        [RecordingSpan(1, T0, 600_000, RATE, 1)])


ONE = clock((1, 0, 600_000))


def turn(start_ms, end_ms, participant_id=ASHA, recording_id=1, is_bot=False,
         label="Asha") -> TurnDraft:
    return TurnDraft(participant_id=participant_id, label=label, recording_id=recording_id,
                     start_ms=start_ms, end_ms=end_ms, sources=frozenset({"caption"}),
                     confidence=0.75, start_kind="snapped", end_kind="snapped",
                     event_ids=(), ambiguous_name=False, is_bot=is_bot, overlapping=False)


def regions(*pairs) -> list[SpeechRegion]:
    return [SpeechRegion(start, end) for start, end in pairs]


class UnitCreationTests(SimpleTestCase):
    def test_one_unit_per_turn_and_per_unattributed_region(self):
        units = plan([turn(1000, 3000), turn(5000, 7000, BIKRAM, label="Bikram")],
                     [UnattributedRegion(1, 20_000, 24_000)], {1: regions((0, 600_000))},
                     {}, ONE)
        self.assertEqual([(u.start_ms, u.end_ms, u.participant_id) for u in units],
                         [(1000, 3000, ASHA), (5000, 7000, BIKRAM), (20_000, 24_000, None)])
        self.assertIsNone(units[2].turn_id)
        self.assertTrue(all(u.turn_id for u in units[:2]))

    def test_units_carry_the_turn_label_and_bot_flag(self):
        units = plan([turn(1000, 3000, label="Asha", is_bot=True)], [], {}, {}, ONE)
        self.assertEqual((units[0].label, units[0].is_bot), ("Asha", True))

    def test_bot_turns_are_skipped_when_asked(self):
        units = plan([turn(1000, 3000, is_bot=True), turn(5000, 6000, BIKRAM)], [], {}, {},
                     ONE, UnitConfig(include_bot_speech=False))
        self.assertEqual([u.participant_id for u in units], [BIKRAM])

    def test_the_key_is_stable_and_follows_the_send_window(self):
        units = plan([turn(1000, 3000)], [], {}, {}, ONE)
        unit = units[0]
        self.assertEqual(unit.key, unit_key(1, unit.send_start_ms, unit.send_end_ms))
        again = plan([turn(1000, 3000)], [], {}, {}, ONE)
        self.assertEqual(unit.key, again[0].key)

    def test_no_unit_crosses_two_recordings(self):
        two = clock((1, 0, 10_000), (2, 10_000, 10_000))
        units = plan([turn(5000, 9000, recording_id=1),
                      turn(12_000, 15_000, recording_id=2)], [], {}, {}, two)
        for unit in units:
            low, high = two.span(unit.recording_id)
            self.assertGreaterEqual(unit.start_ms, low)
            self.assertLessEqual(unit.end_ms, high)
            self.assertGreaterEqual(unit.send_start_ms, 0)


class PaddingTests(SimpleTestCase):
    def test_padding_is_added_on_both_sides(self):
        units = plan([turn(5000, 7000)], [], {}, {}, ONE, UnitConfig(pad_ms=200))
        self.assertEqual((units[0].send_start_ms, units[0].send_end_ms), (4800, 7200))
        self.assertEqual((units[0].start_ms, units[0].end_ms), (5000, 7000))

    def test_padding_is_clipped_at_the_recording_edges(self):
        short = clock((1, 0, 7_100))
        units = plan([turn(100, 7000)], [], {}, {}, short, UnitConfig(pad_ms=200))
        self.assertEqual((units[0].send_start_ms, units[0].send_end_ms), (0, 7100))

    def test_padding_never_reaches_into_another_speakers_turn(self):
        turns = [turn(1000, 3000, ASHA), turn(3100, 5000, BIKRAM, label="Bikram")]
        units = plan(turns, [], {}, {}, ONE, UnitConfig(pad_ms=200))
        first, second = units
        self.assertEqual(first.send_end_ms, 3100)      # not 3200: Bikram starts there
        self.assertEqual(second.send_start_ms, 3000)   # not 2900: Asha ends there

    def test_padding_is_kept_when_the_neighbour_overlaps(self):
        turns = [turn(1000, 4000, ASHA), turn(3000, 6000, BIKRAM, label="Bikram")]
        units = plan(turns, [], {}, {}, ONE, UnitConfig(pad_ms=200))
        self.assertEqual(units[0].send_end_ms, 4200)
        self.assertEqual(units[1].send_start_ms, 2800)


class MergeAndSplitTests(SimpleTestCase):
    def test_a_short_unit_merges_with_a_near_turn_of_the_same_participant(self):
        units = plan([turn(1000, 1300), turn(2000, 4000)], [], {}, {}, ONE,
                     UnitConfig(min_ms=700, merge_window_ms=3000))
        self.assertEqual([(u.start_ms, u.end_ms) for u in units], [(1000, 4000)])

    def test_a_short_unit_far_from_its_neighbour_stays_on_its_own(self):
        units = plan([turn(1000, 1300), turn(9000, 11_000)], [], {}, {}, ONE,
                     UnitConfig(min_ms=700, merge_window_ms=3000))
        self.assertEqual(len(units), 2)

    def test_a_short_unit_never_merges_across_participants(self):
        units = plan([turn(1000, 1300, ASHA), turn(1500, 4000, BIKRAM, label="Bikram")],
                     [], {}, {}, ONE, UnitConfig(min_ms=700))
        self.assertEqual(len(units), 2)

    def test_an_unattributed_region_never_merges(self):
        units = plan([turn(1000, 1300)], [UnattributedRegion(1, 1400, 1600)], {}, {}, ONE,
                     UnitConfig(min_ms=700))
        self.assertEqual(len(units), 2)

    def test_a_long_unit_is_split_at_the_longest_gap_before_the_limit(self):
        speech = regions((0, 4000), (4000, 9000), (11_000, 20_000))
        units = plan([turn(0, 20_000)], [], {1: speech}, {}, ONE,
                     UnitConfig(max_seconds=12))
        self.assertEqual([(u.start_ms, u.end_ms, u.part) for u in units],
                         [(0, 10_000, 0), (10_000, 20_000, 1)])

    def test_a_long_unit_without_a_gap_is_cut_hard(self):
        units = plan([turn(0, 25_000)], [], {1: regions((0, 25_000))}, {}, ONE,
                     UnitConfig(max_seconds=10))
        self.assertEqual([(u.start_ms, u.end_ms, u.part) for u in units],
                         [(0, 10_000, 0), (10_000, 20_000, 1), (20_000, 25_000, 2)])

    def test_every_part_keeps_the_turn(self):
        units = plan([turn(0, 25_000)], [], {}, {}, ONE, UnitConfig(max_seconds=10))
        self.assertEqual(len({u.turn_id for u in units}), 1)
        self.assertEqual([u.part for u in units], [0, 1, 2])

    def test_the_upload_limit_shortens_long_units(self):
        # 24 MiB / (16000 * 2 bytes) is about 786 s, so a smaller cap must bite.
        config = UnitConfig(max_seconds=600, max_upload_bytes=16000 * 2 * 10 + 44)
        units = plan([turn(0, 25_000)], [], {}, {}, ONE, config)
        for unit in units:
            self.assertLessEqual(unit.duration_ms, 10_000)
        self.assertEqual(config.max_unit_ms(RATE), 10_000)

    def test_clips_stay_under_the_upload_limit(self):
        config = UnitConfig(max_seconds=120, max_upload_bytes=24 * 1024 * 1024)
        units = plan([turn(0, 600_000)], [], {}, {}, ONE, config)
        for unit in units:
            size = 44 + unit.send_duration_ms * RATE * 2 // 1000
            self.assertLess(size, config.max_upload_bytes)


class SilenceTests(SimpleTestCase):
    def test_a_quiet_unit_is_marked_silent(self):
        levels = {1: FakeLevels(loud=((5000, 7000),))}
        units = plan([turn(1000, 2000), turn(5000, 6000)], [], {}, levels, ONE,
                     UnitConfig(silence_dbfs=-50.0))
        self.assertEqual([u.silent for u in units], [True, False])

    def test_without_levels_nothing_is_marked_silent(self):
        units = plan([turn(1000, 2000)], [], {}, {}, ONE)
        self.assertFalse(units[0].silent)


class UnitPartitionPropertyTests(SimpleTestCase):
    """Property 8: the parts of a turn cover it exactly."""

    SEEDS = range(40)

    def test_property_8_parts_cover_every_turn_exactly(self):
        split_turns = 0
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                duration = rng.randrange(30_000, 400_000, 1000)
                meeting_clock = clock((1, 0, duration))
                turns, cursor = [], 0
                while cursor < duration - 2000:
                    length = rng.randrange(500, 200_000, 500)
                    end = min(duration, cursor + length)
                    turns.append(turn(cursor, end,
                                      participant_id=rng.choice([ASHA, BIKRAM])))
                    cursor = end + rng.randrange(0, 4000, 500)
                speech = regions(*[(start, min(duration, start + rng.randrange(500, 9000, 500)))
                                   for start in range(0, duration, 7000)])
                config = UnitConfig(max_seconds=rng.choice([30, 60, 120]),
                                    pad_ms=rng.choice([0, 200, 500]),
                                    min_ms=rng.choice([0, 700, 1500]))
                units = plan(turns, [], {1: speech}, {}, meeting_clock, config)
                by_turn: dict[str, list] = {}
                for unit in units:
                    self.assertLess(unit.start_ms, unit.end_ms, unit)
                    self.assertLessEqual(unit.send_start_ms, unit.start_ms
                                         - meeting_clock.span(1)[0] + 0)
                    by_turn.setdefault(unit.turn_id, []).append(unit)
                for turn_id, parts in by_turn.items():
                    parts.sort(key=lambda u: u.start_ms)
                    if len(parts) > 1:
                        split_turns += 1
                    for earlier, later in zip(parts, parts[1:]):
                        self.assertEqual(earlier.end_ms, later.start_ms,
                                         (turn_id, earlier, later))
                    limit = config.max_unit_ms(RATE)
                    for part in parts:
                        self.assertLessEqual(part.duration_ms, limit, part)
                # Every turn that produced units is covered end to end by its parts.
                merged_spans = {}
                for unit in units:
                    span = merged_spans.setdefault(unit.turn_id,
                                                   [unit.start_ms, unit.end_ms])
                    span[0] = min(span[0], unit.start_ms)
                    span[1] = max(span[1], unit.end_ms)
                for turn_id, (start, end) in merged_spans.items():
                    covered = sum(u.duration_ms for u in units if u.turn_id == turn_id)
                    self.assertEqual(covered, end - start, turn_id)
        self.assertGreater(split_turns, 5, "no long turn was split; the property is weak")
