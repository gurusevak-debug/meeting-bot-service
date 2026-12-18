"""Properties 5-7 of the Turn_Builder (spec task 5.5).

**Property 5: Turn invariants** - `start_ms < end_ms`, inside one Recording, sorted by
(start_ms, participant id), never overlapping for the same participant, and deterministic.
**Validates: Requirements 7.5, 7.12, 7.15**

**Property 6: Bounded snapping** - a boundary never leaves its lookback/lookahead window.
**Validates: Requirement 7.16**

**Property 7: No double coverage across recordings** - ownership intervals are disjoint and
cover the union of the Recording spans; no turn or unit crosses two Recordings.
**Validates: Requirements 7.12, 8.12**

Seeded `random.Random` with `subTest`, no hypothesis. The generator makes the awkward cases
on purpose: overlapping speakers, missing tile offs, speech far from any caption, 1-3
Recordings that overlap or leave gaps, and zero-length caption blocks.
"""

from __future__ import annotations

import random

from django.test import SimpleTestCase

from bots.transcription.turns import (
    RAW,
    EventRow,
    MeetingClock,
    ParticipantInfo,
    RecordingSpan,
    TurnConfig,
    build,
    raw_spans,
)
from bots.transcription.vad import SpeechRegion

T0 = 1_700_000_000_000
SEEDS = range(40)
PEOPLE = {1: ParticipantInfo("Asha"), 2: ParticipantInfo("Bikram"),
          3: ParticipantInfo("Chen", ambiguous=True)}


def random_recordings(rng: random.Random) -> MeetingClock:
    """1-3 Recordings that may overlap (a takeover) or leave a gap (a lost minute)."""
    spans, offset = [], 0
    for index in range(rng.randint(1, 3)):
        duration = rng.randrange(20_000, 120_000, 1000)
        spans.append(RecordingSpan(index + 1, T0 + offset, duration))
        # The next recording may start inside this one (overlap) or after a gap.
        offset += rng.choice([duration // 2, duration - 2000, duration, duration + 5000])
    return MeetingClock(spans)


def random_events(rng: random.Random, clock: MeetingClock) -> list[EventRow]:
    total = clock.ownership()[-1].end_ms if clock.ownership() else 60_000
    events: list[EventRow] = []
    next_id = 1
    for block in range(rng.randint(0, 14)):
        participant = rng.choice(list(PEOPLE))
        start = rng.randrange(0, max(1000, total), 100)
        length = rng.choice([0, 300, 1200, 2500, 6000])
        kind = rng.random()
        if kind < 0.65:
            events.append(EventRow(next_id, "caption_start", T0 + start, participant,
                                   PEOPLE[participant].label, f"b{block}"))
            next_id += 1
            if length:
                events.append(EventRow(next_id, "caption_update", T0 + start + length // 2,
                                       participant, PEOPLE[participant].label, f"b{block}"))
                next_id += 1
            events.append(EventRow(next_id, "caption_end", T0 + start + length, participant,
                                   PEOPLE[participant].label, f"b{block}"))
            next_id += 1
            continue
        events.append(EventRow(next_id, "tile_speaking_on", T0 + start, participant,
                               PEOPLE[participant].label, ""))
        next_id += 1
        if rng.random() < 0.8:          # 20% of tile spans never get their "off"
            events.append(EventRow(next_id, "tile_speaking_off", T0 + start + max(200, length),
                                   participant, PEOPLE[participant].label, ""))
            next_id += 1
    return events


def random_regions(rng: random.Random, clock: MeetingClock) -> dict[int, list[SpeechRegion]]:
    """Speech_Regions per Recording, on the Meeting_Clock (as build() expects)."""
    by_recording: dict[int, list[SpeechRegion]] = {}
    for span in clock.spans:
        regions, cursor = [], 0
        while cursor < span.duration_ms:
            cursor += rng.randrange(0, 4000, 100)
            length = rng.randrange(200, 8000, 100)
            end = min(span.duration_ms, cursor + length)
            if end <= cursor:
                break
            regions.append(SpeechRegion(cursor, end))
            cursor = end
        by_recording[span.recording_id] = clock.to_meeting_regions(span.recording_id, regions)
    return by_recording


def random_config(rng: random.Random) -> TurnConfig:
    return TurnConfig(lookback_ms=rng.choice([0, 1000, 3000, 5000]),
                      lookahead_ms=rng.choice([0, 500, 2000, 5000]),
                      split_silence_ms=rng.choice([1000, 2000, 4000]),
                      merge_gap_ms=rng.choice([0, 1000, 2000]))


class TurnPropertyTests(SimpleTestCase):
    def setUp(self):
        self.stats = {"turns": 0, "overlapping": 0, "unattributed": 0, "raw": 0,
                      "multi_recording": 0}

    def case(self, seed: int):
        rng = random.Random(seed)
        clock = random_recordings(rng)
        events = random_events(rng, clock)
        regions = random_regions(rng, clock)
        config = random_config(rng)
        spans = raw_spans(events, clock, PEOPLE)
        result = build(spans, regions, clock.ownership(), config)
        return clock, spans, regions, config, result

    # ---- Property 5 -------------------------------------------------------------------
    def test_property_5_turn_invariants(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                clock, _spans, regions, config, result = self.case(seed)
                turns = result.turns
                self.stats["turns"] += len(turns)
                self.stats["overlapping"] += sum(1 for t in turns if t.overlapping)
                self.stats["unattributed"] += len(result.unattributed)
                self.stats["raw"] += sum(1 for t in turns
                                         if RAW in (t.start_kind, t.end_kind))
                if len(clock.spans) > 1:
                    self.stats["multi_recording"] += 1
                for turn in turns:
                    self.assertLess(turn.start_ms, turn.end_ms, turn)
                    low, high = clock.span(turn.recording_id)
                    self.assertGreaterEqual(turn.start_ms, low, turn)
                    self.assertLessEqual(turn.end_ms, high, turn)
                    self.assertGreaterEqual(turn.confidence, 0.0)
                    self.assertLessEqual(turn.confidence, 1.0)
                keys = [(t.start_ms, t.participant_id) for t in turns]
                self.assertEqual(keys, sorted(keys))
                for participant in {t.participant_id for t in turns}:
                    own = [t for t in turns if t.participant_id == participant]
                    for earlier, later in zip(own, own[1:]):
                        self.assertLessEqual(earlier.end_ms, later.start_ms,
                                             (earlier, later))
                # Determinism: the same input gives the same result.
                again = build(_spans, regions, clock.ownership(), config)
                self.assertEqual(again, result)
        self.assertGreater(self.stats["turns"], 50, self.stats)
        self.assertGreater(self.stats["overlapping"], 0, self.stats)
        self.assertGreater(self.stats["unattributed"], 0, self.stats)
        self.assertGreater(self.stats["raw"], 0, self.stats)
        self.assertGreater(self.stats["multi_recording"], 5, self.stats)

    # ---- Property 6 -------------------------------------------------------------------
    def test_property_6_snapping_stays_inside_its_window(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                clock, spans, regions, config, result = self.case(seed)
                # The widest window any raw span of this participant could have produced.
                for turn in result.turns:
                    raw = [s for s in spans if s.participant_id == turn.participant_id]
                    self.assertTrue(raw, turn)
                    earliest = min(s.start_ms for s in raw) - config.lookback_ms
                    latest = max(s.end_ms for s in raw) + config.lookahead_ms
                    self.assertGreaterEqual(turn.start_ms, earliest, turn)
                    self.assertLessEqual(turn.end_ms, latest, turn)

    # ---- Property 7 -------------------------------------------------------------------
    def test_property_7_ownership_is_disjoint_and_complete(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                clock, _spans, _regions, _config, result = self.case(seed)
                intervals = clock.ownership()
                for earlier, later in zip(intervals, intervals[1:]):
                    self.assertLessEqual(earlier.end_ms, later.start_ms, intervals)
                covered = sum(i.end_ms - i.start_ms for i in intervals)
                self.assertEqual(covered, self.union_length(clock))
                for turn in result.turns:
                    owners = {i.recording_id for i in intervals
                              if i.start_ms < turn.end_ms and turn.start_ms < i.end_ms}
                    self.assertEqual(owners, {turn.recording_id}, turn)
                for region in result.unattributed:
                    owners = {i.recording_id for i in intervals
                              if i.start_ms < region.end_ms and region.start_ms < i.end_ms}
                    self.assertEqual(owners, {region.recording_id}, region)

    @staticmethod
    def union_length(clock: MeetingClock) -> int:
        spans = sorted(clock.span(span.recording_id) for span in clock.spans)
        total, cursor = 0, None
        for start, end in spans:
            start = start if cursor is None else max(start, cursor)
            if end > start:
                total += end - start
                cursor = end if cursor is None else max(cursor, end)
        return total
