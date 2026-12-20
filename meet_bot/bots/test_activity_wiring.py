"""Live activity capture wired into the bot (spec task 4.3).

Checks the controller side only - the tracker and recorder have their own suites:

- the transcriber reads the speaking tiles every ACTIVITY_TICK_SECONDS and the captions
  once per `poll_seconds` (Req 3.1, 3.2);
- the same caption rows feed the transcript and the activity capture (Req 3.14);
- a listener captures nothing;
- `_close_activity` runs after `_save_final_captions` and before `adapter.leave` (Req 3.9);
- promotion starts capture, demotion stops it (Req 2.6, 2.7);
- the adapter's `read_activity()` parses one `execute_script` result defensively.

Everything is offline: fake adapters, a fake clock inside the controller module, and (for
the adapter test) a fake Selenium driver.
"""

from __future__ import annotations

from unittest import mock

from django.test import TestCase, TransactionTestCase, override_settings

from bots.bot_controller.bot_controller import BotController
from bots.google_meet.google_meet_adapter import ActivitySnapshot, GoogleMeetAdapter
from bots.models import Bot, ParticipantPresence, SpeakerEvent
from bots.services.join import JoinRequest, join_meeting
from bots.test_bot_controller import FakeAdapter, skip_exit_recheck_pause

CTRL = "bots.bot_controller.bot_controller."
URL = "https://meet.google.com/wir-ingxx-act"


class ActivityAdapter(FakeAdapter):
    """FakeAdapter that also answers read_activity() and read_people()."""

    def __init__(self, in_meeting_polls=3, speaking=("Asha",), people=("Asha", "Bikram")):
        super().__init__(in_meeting_polls=in_meeting_polls)
        self._speaking = tuple(speaking)
        self._people = tuple(people)
        self.activity_reads = 0
        self.people_reads = 0
        self.caption_reads = 0

    def read_captions(self):
        self.caption_reads += 1
        return [{"speaker_id": "p1", "speaker_name": "Asha", "text": "hello"}]

    def read_activity(self):
        self.activity_reads += 1
        return ActivitySnapshot(self._speaking, True)

    def read_people(self):
        self.people_reads += 1
        from bots.google_meet.google_meet_adapter import PeopleReading
        return PeopleReading(self._people, "panel")


@override_settings(RECORDING_ENABLED=False, ACTIVITY_TICK_SECONDS=0.2, MEET_TILE_SIGNAL=True)
class ActivityWiringTests(TransactionTestCase):
    """TransactionTestCase: the recorder's writer thread uses its own DB connection, so the
    rows it writes have to be really committed to be visible here."""

    def setUp(self):
        skip_exit_recheck_pause(self)

    def controller(self, bot: Bot, adapter: FakeAdapter, poll_seconds=1.0) -> BotController:
        return BotController(bot.id, adapter_factory=lambda: adapter,
                             poll_seconds=poll_seconds, max_seconds=30, enable_media=False)

    def test_the_transcriber_ticks_tiles_faster_than_it_reads_captions(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=4)
        controller = self.controller(bot, adapter, poll_seconds=0.6)
        controller.run()
        # Each 0.6 s loop iteration reads captions once and the tiles about three times.
        self.assertGreaterEqual(adapter.caption_reads, 3)
        self.assertGreater(adapter.activity_reads, adapter.caption_reads)
        self.assertTrue(SpeakerEvent.objects.filter(meeting=bot.meeting,
                                                    kind__in=SpeakerEvent.TILE_KINDS).exists())

    def test_caption_rows_feed_both_the_transcript_and_the_activity(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=2)
        controller = self.controller(bot, adapter, poll_seconds=0.3)
        controller.run()
        self.assertTrue(SpeakerEvent.objects.filter(meeting=bot.meeting,
                                                    kind="caption_start").exists())
        self.assertTrue(bot.meeting.utterances.exists())

    def test_the_admission_snapshot_records_everyone_already_there(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        # 2 polls: one for admission, one loop iteration (which takes the first people read,
        # so it doubles as the admission snapshot - Req 3.8).
        adapter = ActivityAdapter(in_meeting_polls=2)
        self.controller(bot, adapter).run()
        rows = ParticipantPresence.objects.filter(meeting=bot.meeting)
        self.assertEqual(sorted(rows.values_list("participant__uuid", flat=True)),
                         ["Asha", "Bikram"])
        self.assertTrue(all(row.joined_before_bot for row in rows))
        # The bot left while they were still there, so every row is closed as estimated.
        self.assertTrue(all(row.left_at is not None and row.left_at_estimated
                            for row in rows))

    def test_a_listener_captures_nothing(self):
        admitted(join_meeting(JoinRequest(meeting_url=URL, name="First")).bot)  # transcriber
        listener = join_meeting(JoinRequest(meeting_url=URL, name="Second")).bot
        self.assertEqual(listener.role, Bot.Role.LISTENER)
        adapter = ActivityAdapter(in_meeting_polls=2)
        self.controller(listener, adapter).run()
        self.assertEqual(adapter.activity_reads, 0)
        self.assertFalse(SpeakerEvent.objects.filter(meeting=listener.meeting).exists())
        self.assertFalse(ParticipantPresence.objects.filter(meeting=listener.meeting).exists())

    def test_capture_closes_after_the_caption_flush_and_before_leaving(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=1)
        controller = self.controller(bot, adapter)
        order: list[str] = []
        with mock.patch.object(BotController, "_save_final_captions",
                               autospec=True,
                               side_effect=lambda self: order.append("flush")), \
             mock.patch.object(BotController, "_close_activity", autospec=True,
                               side_effect=lambda self: order.append("close_activity")), \
             mock.patch.object(adapter, "leave", side_effect=lambda: order.append("leave")):
            controller.run()
        self.assertEqual(order, ["flush", "close_activity", "leave"])

    def test_tile_reads_stop_when_the_signal_is_switched_off(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=2)
        with override_settings(MEET_TILE_SIGNAL=False):
            self.controller(bot, adapter, poll_seconds=0.3).run()
        self.assertEqual(adapter.activity_reads, 0)
        # Caption-based activity is still recorded (Req 3.11).
        self.assertTrue(SpeakerEvent.objects.filter(meeting=bot.meeting,
                                                    kind__in=SpeakerEvent.CAPTION_KINDS
                                                    ).exists())

    def test_a_failing_read_activity_does_not_stop_the_bot(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=2)
        with mock.patch.object(adapter, "read_activity", side_effect=RuntimeError("dom")):
            self.controller(bot, adapter, poll_seconds=0.3).run()
        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(bot.meeting.utterances.exists())

    def test_people_are_read_even_with_leave_when_alone_off(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        adapter = ActivityAdapter(in_meeting_polls=2)
        with override_settings(LEAVE_WHEN_ALONE_SECONDS=0):
            self.controller(bot, adapter).run()
        self.assertGreaterEqual(adapter.people_reads, 1)
        self.assertTrue(ParticipantPresence.objects.filter(meeting=bot.meeting).exists())


@override_settings(RECORDING_ENABLED=False)
class PromotionCaptureTests(TransactionTestCase):
    """Promotion starts capture, demotion stops it (Req 2.6, 2.7)."""

    def setUp(self):
        skip_exit_recheck_pause(self)
        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        self.adapter = ActivityAdapter(in_meeting_polls=1)
        self.controller = BotController(self.bot.id, adapter_factory=lambda: self.adapter,
                                        poll_seconds=0.1, max_seconds=5, enable_media=False)

    def test_promotion_starts_capture_and_demotion_closes_it(self):
        self.controller._start_activity(self.adapter)
        recorder = self.controller._activity
        self.assertIsNotNone(recorder)
        # Starting twice keeps the same recorder (one writer thread per bot).
        self.controller._start_activity(self.adapter)
        self.assertIs(self.controller._activity, recorder)
        with mock.patch.object(recorder, "close", wraps=recorder.close) as closed:
            self.controller._stop_activity()
        closed.assert_called_once_with()
        self.assertIsNone(self.controller._activity)

    def test_a_recorder_that_cannot_start_leaves_the_bot_transcript_only(self):
        with mock.patch(CTRL + "ActivityRecorder", side_effect=RuntimeError("no")):
            self.controller._start_activity(self.adapter)
        self.assertIsNone(self.controller._activity)
        self.controller._read_captions_once(self.adapter)      # captions keep working
        self.controller._save_final_captions()
        self.assertTrue(self.bot.meeting.utterances.exists())


class FakeDriver:
    def __init__(self, result):
        self.result = result
        self.calls: list[tuple] = []

    def execute_script(self, script, *args):
        self.calls.append((script, args))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class ReadActivityTests(TestCase):
    """The adapter turns one execute_script result into an ActivitySnapshot."""

    def adapter_with(self, result) -> GoogleMeetAdapter:
        adapter = GoogleMeetAdapter(URL, "Meet Bot", use_virtual_display=False)
        adapter.driver = FakeDriver(result)
        return adapter

    def test_no_driver_gives_no_snapshot(self):
        adapter = GoogleMeetAdapter(URL, "Meet Bot", use_virtual_display=False)
        self.assertIsNone(adapter.read_activity())

    def test_one_round_trip_per_snapshot(self):
        adapter = self.adapter_with({"speaking": ["Asha"], "tile_signal_found": True})
        snapshot = adapter.read_activity()
        self.assertEqual(snapshot, ActivitySnapshot(("Asha",), True))
        self.assertEqual(len(adapter.driver.calls), 1)

    def test_names_are_cleaned_and_odd_entries_dropped(self):
        adapter = self.adapter_with({"speaking": ["  Asha  ", "", None, 7, {"x": 1}],
                                     "tile_signal_found": False})
        self.assertEqual(adapter.read_activity(), ActivitySnapshot(("Asha", "7"), False))

    def test_a_script_error_gives_no_snapshot(self):
        self.assertIsNone(self.adapter_with(RuntimeError("stale")).read_activity())

    def test_an_unexpected_result_gives_no_snapshot(self):
        self.assertIsNone(self.adapter_with("nope").read_activity())
        self.assertIsNone(self.adapter_with(None).read_activity())


def admitted(bot: Bot) -> Bot:
    """Mark a bot as inside the meeting: only an admitted transcriber keeps listeners idle."""
    from django.utils import timezone
    Bot.objects.filter(pk=bot.pk).update(admitted_at=timezone.now())
    bot.refresh_from_db()
    return bot
