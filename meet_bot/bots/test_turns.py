"""Turn_Builder tests (spec task 5.3; Req 7, 8.12).

Pure: epoch-millisecond events plus hand-written Speech_Regions, no DB and no audio. The
Meeting_Clock origin is `T0`, so a meeting-clock time of 1000 means "1 s into the first
Recording".
"""

from __future__ import annotations

from django.test import SimpleTestCase

from bots.transcription.turns import (
    CAPTION,
    RAW,
    SNAPPED,
    TILE,
    EventRow,
    MeetingClock,
    Ownership,
    ParticipantInfo,
    RecordingSpan,
    TurnConfig,
    UtteranceRow,
    build,
    legacy_spans,
    raw_spans,
)
from bots.transcription.vad import SpeechRegion

T0 = 1_700_000_000_000
ASHA, BIKRAM = 1, 2
PEOPLE = {ASHA: ParticipantInfo("Asha"), BIKRAM: ParticipantInfo("Bikram")}


def clock(*spans: tuple[int, int, int]) -> MeetingClock:
    """clock((recording_id, start offset ms from T0, duration ms), ...)."""
    return MeetingClock([RecordingSpan(rid, T0 + offset, duration)
                         for rid, offset, duration in spans])


ONE_RECORDING = (1, 0, 600_000)


def event(number: int, kind: str, at_ms: int, participant_id: int,
          block: str = "b1", name: str = "") -> EventRow:
    return EventRow(id=number, kind=kind, at_ms=T0 + at_ms, participant_id=participant_id,
                    name_seen=name, block_key=block)


def regions(*pairs: tuple[int, int]) -> list[SpeechRegion]:
    return [SpeechRegion(start, end) for start, end in pairs]


class RawSpanTests(SimpleTestCase):
    """Req 7.1, 7.2: caption blocks and tile on/off become Raw_Spans."""

    def test_a_caption_block_spans_start_to_its_last_event(self):
        events = [event(1, "caption_start", 1000, ASHA),
                  event(2, "caption_update", 1600, ASHA),
                  event(3, "caption_end", 2400, ASHA)]
        spans = raw_spans(events, clock(ONE_RECORDING), PEOPLE)
        self.assertEqual([(s.source, s.start_ms, s.end_ms, s.label) for s in spans],
                         [(CAPTION, 1000, 2400, "Asha")])
        self.assertEqual(spans[0].event_ids, (1, 2, 3))

    def test_each_block_is_its_own_span(self):
        events = [event(1, "caption_start", 1000, ASHA, block="b1"),
                  event(2, "caption_end", 1500, ASHA, block="b1"),
                  event(3, "caption_start", 4000, ASHA, block="b2"),
                  event(4, "caption_end", 4600, ASHA, block="b2")]
        spans = raw_spans(events, clock(ONE_RECORDING), PEOPLE)
        self.assertEqual([(s.start_ms, s.end_ms) for s in spans], [(1000, 1500), (4000, 4600)])

    def test_a_tile_span_runs_from_on_to_off(self):
        events = [event(1, "tile_speaking_on", 2000, BIKRAM),
                  event(2, "tile_speaking_off", 3000, BIKRAM)]
        spans = raw_spans(events, clock(ONE_RECORDING), PEOPLE)
        self.assertEqual([(s.source, s.start_ms, s.end_ms) for s in spans],
                         [(TILE, 2000, 3000)])

    def test_an_open_tile_span_closes_at_the_last_event(self):
        events = [event(1, "tile_speaking_on", 2000, BIKRAM),
                  event(2, "caption_start", 5000, ASHA),
                  event(3, "caption_end", 5400, ASHA)]
        spans = raw_spans(events, clock(ONE_RECORDING), PEOPLE)
        tile = [s for s in spans if s.source == TILE][0]
        self.assertEqual((tile.start_ms, tile.end_ms), (2000, 5400))

    def test_events_without_a_participant_are_ignored(self):
        events = [EventRow(1, "caption_start", T0 + 1000, None, "Ghost", "b1"),
                  EventRow(2, "tile_speaking_on", T0 + 1000, None, "Ghost", "")]
        self.assertEqual(raw_spans(events, clock(ONE_RECORDING), PEOPLE), [])

    def test_the_legacy_fallback_uses_utterance_times(self):
        rows = [UtteranceRow(1, ASHA, T0 + 1000, 2000), UtteranceRow(2, BIKRAM, T0 + 4000, 0)]
        spans = legacy_spans(rows, clock(ONE_RECORDING), PEOPLE)
        self.assertEqual([(s.participant_id, s.start_ms, s.end_ms, s.source) for s in spans],
                         [(ASHA, 1000, 3000, CAPTION), (BIKRAM, 4000, 4000, CAPTION)])


class OwnershipTests(SimpleTestCase):
    """Req 8.12: overlapping Recordings are split so no instant belongs to two."""

    def test_one_recording_owns_everything(self):
        self.assertEqual(clock(ONE_RECORDING).ownership(),
                         [Ownership(1, 0, 600_000)])

    def test_the_earlier_recording_wins_the_overlap(self):
        intervals = clock((1, 0, 10_000), (2, 6_000, 10_000)).ownership()
        self.assertEqual(intervals, [Ownership(1, 0, 10_000),
                                     Ownership(2, 10_000, 16_000)])

    def test_a_recording_inside_another_owns_nothing(self):
        intervals = clock((1, 0, 20_000), (2, 5_000, 5_000)).ownership()
        self.assertEqual(intervals, [Ownership(1, 0, 20_000)])

    def test_a_gap_between_recordings_is_left_uncovered(self):
        intervals = clock((1, 0, 5_000), (2, 9_000, 5_000)).ownership()
        self.assertEqual(intervals, [Ownership(1, 0, 5_000), Ownership(2, 9_000, 14_000)])
        self.assertIsNone(clock((1, 0, 5_000), (2, 9_000, 5_000)).owner_at(7_000))

    def test_recording_offsets_come_from_the_meeting_clock(self):
        meeting_clock = clock((1, 0, 10_000), (2, 6_000, 10_000))
        self.assertEqual(meeting_clock.recording_ms(2, 10_000), 4_000)
        self.assertEqual(meeting_clock.to_meeting_regions(2, regions((0, 500))),
                         regions((6_000, 6_500)))


class SnapTests(SimpleTestCase):
    """Req 7.5-7.7: boundaries move onto Speech_Region edges, inside the windows only."""

    def build_one(self, events, speech, config=None, spans_clock=None):
        meeting_clock = spans_clock or clock(ONE_RECORDING)
        spans = raw_spans(events, meeting_clock, PEOPLE)
        return build(spans, {1: speech}, meeting_clock.ownership(), config or TurnConfig())

    def caption(self, start_ms, end_ms, participant_id=ASHA, block="b1", first_id=1):
        return [event(first_id, "caption_start", start_ms, participant_id, block=block),
                event(first_id + 1, "caption_end", end_ms, participant_id, block=block)]

    def test_the_start_snaps_back_to_the_latest_onset_in_the_window(self):
        # Caption appeared at 5000; speech really started at 4000 (normal caption lag).
        result = self.build_one(self.caption(5000, 7000), regions((1000, 2000), (4000, 7200)))
        turn = result.turns[0]
        self.assertEqual(turn.start_ms, 4000)
        self.assertEqual(turn.start_kind, SNAPPED)

    def test_slow_speech_still_snaps_to_its_own_onset(self):
        # A long, slow sentence: one region from 3500 to 12000, caption at 5200.
        result = self.build_one(self.caption(5200, 11000), regions((3500, 12000)))
        self.assertEqual(result.turns[0].start_ms, 3500)

    def test_fast_speech_snaps_to_the_nearest_onset_not_an_older_one(self):
        result = self.build_one(self.caption(5200, 6000),
                                regions((1000, 1500), (4800, 6400)))
        self.assertEqual(result.turns[0].start_ms, 4800)

    def test_an_onset_outside_the_lookback_is_not_used(self):
        result = self.build_one(self.caption(9000, 9500), regions((1000, 2000)),
                                TurnConfig(lookback_ms=3000))
        turn = result.turns[0]
        self.assertEqual((turn.start_ms, turn.start_kind), (9000, RAW))

    def test_the_end_snaps_to_the_earliest_offset_after_the_last_speech(self):
        result = self.build_one(self.caption(3000, 5000), regions((2800, 5600)))
        turn = result.turns[0]
        self.assertEqual(turn.end_ms, 5600)
        self.assertEqual(turn.end_kind, SNAPPED)

    def test_an_offset_outside_the_lookahead_is_not_used(self):
        result = self.build_one(self.caption(3000, 5000), regions((2800, 9000)),
                                TurnConfig(lookahead_ms=2000))
        turn = result.turns[0]
        self.assertEqual((turn.end_ms, turn.end_kind), (5000, RAW))

    def test_a_start_never_moves_across_an_earlier_turn_of_someone_else(self):
        events = (self.caption(1000, 4000, ASHA, block="a", first_id=1)
                  + self.caption(5000, 7000, BIKRAM, block="b", first_id=3))
        # One long region covering both: Bikram's start must not snap back into Asha's turn.
        result = self.build_one(events, regions((900, 7400)))
        asha = [t for t in result.turns if t.participant_id == ASHA][0]
        bikram = [t for t in result.turns if t.participant_id == BIKRAM][0]
        self.assertGreaterEqual(bikram.start_ms, asha.end_ms)

    def test_snapping_stays_inside_the_window(self):
        config = TurnConfig(lookback_ms=1500, lookahead_ms=1000)
        result = self.build_one(self.caption(6000, 8000),
                                regions((4000, 4500), (5200, 8600)), config)
        turn = result.turns[0]
        self.assertGreaterEqual(turn.start_ms, 6000 - config.lookback_ms)
        self.assertLessEqual(turn.end_ms, 8000 + config.lookahead_ms)


class ShapeTests(SimpleTestCase):
    """Req 7.3, 7.8-7.14: precedence, split/merge, flags, confidence, unattributed."""

    def build_from(self, events, speech, config=None, clock_spans=(ONE_RECORDING,)):
        meeting_clock = clock(*clock_spans)
        spans = raw_spans(events, meeting_clock, PEOPLE)
        by_recording = {rid: speech for rid, _, _ in clock_spans}
        return build(spans, by_recording, meeting_clock.ownership(), config or TurnConfig())

    def test_a_caption_beats_another_participants_tile(self):
        events = [event(1, "caption_start", 2000, ASHA),
                  event(2, "caption_end", 4000, ASHA),
                  event(3, "tile_speaking_on", 1000, BIKRAM),
                  event(4, "tile_speaking_off", 5000, BIKRAM)]
        result = self.build_from(events, regions((900, 5200)))
        bikram = [t for t in result.turns if t.participant_id == BIKRAM]
        # Bikram keeps only the parts no caption of Asha covers.
        for turn in bikram:
            self.assertFalse(2000 < turn.start_ms < 4000, turn)
        self.assertTrue(any(t.participant_id == ASHA for t in result.turns))

    def test_the_same_participants_caption_and_tile_are_one_turn(self):
        events = [event(1, "caption_start", 2000, ASHA),
                  event(2, "caption_end", 4000, ASHA),
                  event(3, "tile_speaking_on", 1800, ASHA),
                  event(4, "tile_speaking_off", 4200, ASHA)]
        result = self.build_from(events, regions((1700, 4300)))
        self.assertEqual(len(result.turns), 1)
        self.assertEqual(result.turns[0].sources, frozenset({CAPTION, TILE}))

    def test_confidence_is_higher_when_caption_and_tile_agree(self):
        agree = [event(1, "caption_start", 2000, ASHA), event(2, "caption_end", 4000, ASHA),
                 event(3, "tile_speaking_on", 2000, ASHA),
                 event(4, "tile_speaking_off", 4000, ASHA)]
        speech = regions((2000, 4000))
        both = self.build_from(agree, speech).turns[0]
        caption_only = self.build_from(agree[:2], speech).turns[0]
        tile_only = self.build_from(agree[2:], speech).turns[0]
        self.assertEqual((both.confidence, caption_only.confidence, tile_only.confidence),
                         (0.9, 0.75, 0.6))

    def test_a_raw_boundary_costs_confidence(self):
        events = [event(1, "caption_start", 20_000, ASHA),
                  event(2, "caption_end", 22_000, ASHA)]
        turn = self.build_from(events, regions((1000, 2000))).turns[0]
        self.assertEqual((turn.start_kind, turn.end_kind), (RAW, RAW))
        self.assertAlmostEqual(turn.confidence, 0.35, places=3)

    def test_an_ambiguous_name_costs_confidence_and_is_flagged(self):
        people = {ASHA: ParticipantInfo("Asha", ambiguous=True)}
        meeting_clock = clock(ONE_RECORDING)
        events = [event(1, "caption_start", 2000, ASHA), event(2, "caption_end", 4000, ASHA)]
        result = build(raw_spans(events, meeting_clock, people), {1: regions((2000, 4000))},
                       meeting_clock.ownership())
        turn = result.turns[0]
        self.assertTrue(turn.ambiguous_name)
        self.assertAlmostEqual(turn.confidence, 0.55, places=3)

    def test_a_long_silence_splits_a_turn(self):
        events = [event(1, "caption_start", 1000, ASHA),
                  event(2, "caption_update", 6000, ASHA),
                  event(3, "caption_end", 7000, ASHA)]
        speech = regions((1000, 2000), (5500, 7200))
        result = self.build_from(events, speech, TurnConfig(split_silence_ms=2000))
        self.assertEqual(len(result.turns), 2, result.turns)
        self.assertTrue(all(t.participant_id == ASHA for t in result.turns))
        self.assertLess(result.turns[0].end_ms, result.turns[1].start_ms)

    def test_turns_close_together_are_merged(self):
        events = [event(1, "caption_start", 1000, ASHA, block="a"),
                  event(2, "caption_end", 2000, ASHA, block="a"),
                  event(3, "caption_start", 2500, ASHA, block="b"),
                  event(4, "caption_end", 3200, ASHA, block="b")]
        result = self.build_from(events, regions((1000, 3400)),
                                 TurnConfig(merge_gap_ms=1000, split_silence_ms=5000))
        self.assertEqual(len(result.turns), 1, result.turns)

    def test_overlapping_turns_are_both_kept_and_flagged(self):
        events = [event(1, "caption_start", 1000, ASHA, block="a"),
                  event(2, "caption_end", 5000, ASHA, block="a"),
                  event(3, "caption_start", 3000, BIKRAM, block="b"),
                  event(4, "caption_end", 6000, BIKRAM, block="b")]
        result = self.build_from(events, regions((1000, 6500)))
        self.assertEqual(len(result.turns), 2)
        self.assertTrue(all(turn.overlapping for turn in result.turns), result.turns)

    def test_turns_are_clipped_to_their_recording_and_never_cross(self):
        spans = ((1, 0, 5_000), (2, 5_000, 5_000))
        events = [event(1, "caption_start", 4000, ASHA), event(2, "caption_end", 7000, ASHA)]
        result = self.build_from(events, regions((4000, 7000)), clock_spans=spans)
        self.assertEqual(sorted(t.recording_id for t in result.turns), [1, 2])
        for turn in result.turns:
            low, high = clock(*spans).span(turn.recording_id)
            self.assertGreaterEqual(turn.start_ms, low)
            self.assertLessEqual(turn.end_ms, high)

    def test_speech_outside_every_recording_is_dropped(self):
        spans = ((1, 0, 2_000),)
        events = [event(1, "caption_start", 9000, ASHA), event(2, "caption_end", 9500, ASHA)]
        result = self.build_from(events, regions((0, 1500)), clock_spans=spans)
        self.assertEqual(result.turns, ())

    def test_unattributed_regions_are_reported(self):
        events = [event(1, "caption_start", 1000, ASHA), event(2, "caption_end", 2000, ASHA)]
        result = self.build_from(events, regions((1000, 2000), (8000, 11_000)))
        self.assertEqual([(r.start_ms, r.end_ms) for r in result.unattributed],
                         [(8000, 11_000)])

    def test_short_uncovered_speech_is_not_unattributed(self):
        events = [event(1, "caption_start", 1000, ASHA), event(2, "caption_end", 2000, ASHA)]
        result = self.build_from(events, regions((1000, 2000), (8000, 8500)))
        self.assertEqual(result.unattributed, ())

    def test_no_events_means_no_turns_and_only_unattributed_regions(self):
        result = self.build_from([], regions((1000, 4000)))
        self.assertEqual(result.turns, ())
        self.assertFalse(result.speaker_timeline_available)
        self.assertEqual([(r.start_ms, r.end_ms) for r in result.unattributed],
                         [(1000, 4000)])

    def test_turns_are_sorted_and_have_positive_length(self):
        events = [event(1, "caption_start", 5000, BIKRAM, block="b"),
                  event(2, "caption_end", 6000, BIKRAM, block="b"),
                  event(3, "caption_start", 1000, ASHA, block="a"),
                  event(4, "caption_end", 2000, ASHA, block="a")]
        result = self.build_from(events, regions((1000, 2200), (5000, 6200)))
        self.assertEqual([t.participant_id for t in result.turns], [ASHA, BIKRAM])
        for turn in result.turns:
            self.assertLess(turn.start_ms, turn.end_ms)

    def test_the_same_input_gives_the_same_turns(self):
        events = [event(1, "caption_start", 1000, ASHA), event(2, "caption_end", 2500, ASHA)]
        speech = regions((900, 2800))
        self.assertEqual(self.build_from(events, speech), self.build_from(events, speech))

    def test_a_bot_participant_keeps_its_flag(self):
        people = {ASHA: ParticipantInfo("Meet Bot", is_bot=True)}
        meeting_clock = clock(ONE_RECORDING)
        events = [event(1, "caption_start", 1000, ASHA), event(2, "caption_end", 2000, ASHA)]
        result = build(raw_spans(events, meeting_clock, people), {1: regions((1000, 2000))},
                       meeting_clock.ownership())
        self.assertTrue(result.turns[0].is_bot)
        self.assertEqual(result.turns[0].label, "Meet Bot")
