"""ActivityRecorder: the Django side of live activity capture (spec task 4.2).

Covers Req 3.4 (events linked to the caption Participant), 3.5 (duplicate_names flag),
3.9 (open presences closed on exit), 3.10 (other bots flagged), 3.11 (signal flags) and
3.12 (batched writes, bounded queue, errors never escape).

The writer thread is driven on purpose: `flush_seconds` is tiny, or the recorder is used
without `start()` so `close()` writes inline. No clock, browser or network is involved.
"""

from __future__ import annotations

import logging
import time
from unittest import mock

from django.test import TestCase, TransactionTestCase

from bots.bot_controller.activity_recorder import QUEUE_LIMIT, ActivityRecorder
from bots.bot_controller.activity_tracker import SIGNAL_GRACE_MS
from bots.models import Bot, Meeting, Participant, ParticipantPresence, SpeakerEvent
from bots.services.join import JoinRequest, join_meeting
from bots.test_activity_tracker import Reading, Snapshot, caption_row

T0 = 1_700_000_000_000


class FakeClock:
    def __init__(self, at_ms: int = T0) -> None:
        self.at_ms = at_ms

    def __call__(self) -> int:
        return self.at_ms

    def advance(self, ms: int) -> None:
        self.at_ms += ms


class RecorderMixin:
    """Shared set-up: one occurrence with one bot, and a fake epoch-ms clock."""

    def setUp(self):
        self.bot = join_meeting(JoinRequest(
            meeting_url="https://meet.google.com/act-ivit-yyy", name="Meet Bot")).bot
        self.meeting = self.bot.meeting
        self.clock = FakeClock()

    def recorder(self, **kwargs) -> ActivityRecorder:
        kwargs.setdefault("tile_signal", True)
        return ActivityRecorder(self.meeting, self.bot, clock=self.clock, **kwargs)

    def kinds(self) -> list[str]:
        return list(SpeakerEvent.objects.filter(meeting=self.meeting)
                    .order_by("at_ms", "id").values_list("kind", flat=True))


class RecorderTestBase(RecorderMixin, TestCase):
    pass


class EventWritingTests(RecorderTestBase):
    def test_caption_events_are_stored_with_the_caption_participant(self):
        recorder = self.recorder()
        recorder.observe_captions([caption_row("Asha", "hello")])
        self.clock.advance(2000)
        recorder.observe_captions([caption_row("Asha", "hello")])
        recorder.close()

        self.assertEqual(self.kinds(), ["caption_start", "caption_end"])
        event = SpeakerEvent.objects.filter(kind="caption_start").get()
        self.assertEqual(event.at_ms, T0)
        self.assertEqual(event.name_seen, "Asha")
        self.assertEqual(event.bot_id, self.bot.pk)
        self.assertTrue(event.block_key)
        # Req 3.4: the same Participant row captions would use (keyed by name).
        participant = Participant.objects.get(meeting=self.meeting, uuid="Asha")
        self.assertEqual(event.participant_id, participant.pk)
        self.assertFalse(participant.is_bot)

    def test_tile_events_are_stored(self):
        recorder = self.recorder()
        recorder.observe_tiles(Snapshot(["Asha"]))
        self.clock.advance(400)
        recorder.observe_tiles(Snapshot(["Asha"]))
        self.clock.advance(1000)
        recorder.observe_tiles(Snapshot([]))
        self.clock.advance(400)
        recorder.observe_tiles(Snapshot([]))
        recorder.close()
        self.assertEqual(self.kinds(), ["tile_speaking_on", "tile_speaking_off"])

    def test_another_bot_in_the_occurrence_is_flagged(self):
        other = join_meeting(JoinRequest(meeting_url=self.meeting.meeting_url,
                                         name="Note Taker")).bot
        self.assertEqual(other.meeting_id, self.meeting.pk)     # same occurrence
        recorder = self.recorder()
        recorder.observe_captions([caption_row("Note Taker", "summary")])
        recorder.close()
        self.assertTrue(Participant.objects.get(meeting=self.meeting,
                                                uuid="Note Taker").is_bot)


class WriterThreadTests(RecorderMixin, TransactionTestCase):
    """The writer thread runs on its own connection, so it needs real commits."""

    def test_the_thread_flushes_every_flush_seconds_without_close(self):
        recorder = self.recorder(flush_seconds=0.02)
        recorder.start()
        try:
            recorder.observe_captions([caption_row("Asha", "hello")])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not SpeakerEvent.objects.filter(
                    meeting=self.meeting).exists():
                time.sleep(0.02)
            self.assertEqual(self.kinds(), ["caption_start"])
        finally:
            recorder.close()


class PresenceTests(RecorderTestBase):
    def test_the_admission_snapshot_marks_joined_before_bot(self):
        recorder = self.recorder()
        recorder.observe_people(Reading(["Asha", "Bikram"]), admission=True)
        recorder.close()
        rows = ParticipantPresence.objects.filter(meeting=self.meeting).order_by("id")
        self.assertEqual([(r.participant.uuid, r.joined_before_bot, r.source) for r in rows],
                         [("Asha", True, "panel"), ("Bikram", True, "panel")])

    def test_a_person_missing_twice_gets_a_real_left_at(self):
        recorder = self.recorder()
        recorder.observe_people(Reading(["Asha", "Bikram"]), admission=True)
        self.clock.advance(15_000)
        recorder.observe_people(Reading(["Bikram"]))
        self.clock.advance(15_000)
        recorder.observe_people(Reading(["Bikram"]))
        recorder.close()
        asha = ParticipantPresence.objects.get(participant__uuid="Asha")
        self.assertIsNotNone(asha.left_at)
        self.assertFalse(asha.left_at_estimated)
        self.assertEqual(int(asha.left_at.timestamp() * 1000), T0 + 15_000)

    def test_close_closes_open_rows_as_estimated(self):
        recorder = self.recorder()
        recorder.observe_people(Reading(["Asha"]), admission=True)
        self.clock.advance(60_000)
        recorder.close()
        row = ParticipantPresence.objects.get(participant__uuid="Asha")
        self.assertTrue(row.left_at_estimated)
        self.assertEqual(int(row.left_at.timestamp() * 1000), T0 + 60_000)

    def test_a_person_coming_back_gets_a_second_row(self):
        recorder = self.recorder()
        recorder.observe_people(Reading(["Asha"]), admission=True)
        for _ in range(2):
            self.clock.advance(15_000)
            recorder.observe_people(Reading([]))
        self.clock.advance(15_000)
        recorder.observe_people(Reading(["Asha"]))
        recorder.close()
        rows = ParticipantPresence.objects.filter(participant__uuid="Asha").order_by("id")
        self.assertEqual(rows.count(), 2)
        self.assertIsNotNone(rows[0].left_at)
        self.assertTrue(rows[1].left_at_estimated)

    def test_a_caption_only_speaker_gets_a_caption_presence(self):
        recorder = self.recorder()
        recorder.observe_captions([caption_row("Asha", "hello")])
        recorder.close()
        self.assertEqual(ParticipantPresence.objects.get(
            participant__uuid="Asha").source, "caption")


class FlagTests(RecorderTestBase):
    def test_duplicate_names_are_flagged_on_the_meeting(self):
        recorder = self.recorder()
        recorder.observe_people(Reading(["Asha", "Asha", "Bikram"]), admission=True)
        recorder.close()
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.flags.get("duplicate_names"), ["Asha"])

    def test_missing_signals_are_flagged_once(self):
        recorder = self.recorder()
        self.clock.advance(SIGNAL_GRACE_MS)
        recorder.observe_people(Reading(["Asha"]))    # people works, the others do not
        recorder.close()
        self.meeting.refresh_from_db()
        self.assertTrue(self.meeting.flags.get("caption_unavailable"))
        self.assertTrue(self.meeting.flags.get("tile_unavailable"))
        self.assertIsNone(self.meeting.flags.get("people_unavailable"))

    def test_other_flags_are_kept(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(flags={"recording_skipped": "low_disk"})
        self.meeting.refresh_from_db()
        recorder = self.recorder()
        self.clock.advance(SIGNAL_GRACE_MS)
        recorder.observe_captions([])
        recorder.close()
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.flags.get("recording_skipped"), "low_disk")
        self.assertTrue(self.meeting.flags.get("caption_unavailable"))


class IsolationTests(RecorderTestBase):
    """Req 3.12: capture errors are logged, never raised at the caption loop."""

    def test_a_tracker_error_does_not_escape(self):
        recorder = self.recorder()
        with mock.patch.object(recorder.tracker, "observe_captions",
                               side_effect=RuntimeError("boom")):
            with self.assertLogs("bots.bot_controller.activity_recorder", logging.ERROR):
                recorder.observe_captions([caption_row("Asha", "hello")])
        recorder.close()

    def test_a_database_error_does_not_escape(self):
        recorder = self.recorder()
        recorder.observe_captions([caption_row("Asha", "hello")])
        with mock.patch.object(ActivityRecorder, "_write", side_effect=RuntimeError("db gone")):
            with self.assertLogs("bots.bot_controller.activity_recorder", logging.ERROR):
                recorder.close()

    def test_a_failed_start_leaves_the_recorder_usable(self):
        recorder = self.recorder()
        with mock.patch("threading.Thread", side_effect=RuntimeError("no threads")):
            with self.assertLogs("bots.bot_controller.activity_recorder", logging.ERROR):
                recorder.start()
        recorder.observe_captions([caption_row("Asha", "hello")])
        recorder.close()
        self.assertEqual(self.kinds(), ["caption_start", "caption_end"])

    def test_the_queue_is_bounded_and_drops_the_oldest(self):
        recorder = self.recorder()
        with self.assertLogs("bots.bot_controller.activity_recorder", logging.WARNING):
            for i in range(QUEUE_LIMIT + 50):
                self.clock.advance(2000)
                recorder.observe_captions([caption_row(f"P{i}", "hi")])
        with recorder._lock:
            self.assertEqual(len(recorder._queue), QUEUE_LIMIT)
        self.assertGreater(recorder._dropped, 0)
