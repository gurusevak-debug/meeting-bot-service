from unittest import mock

from django.test import TestCase

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.models import Bot, Meeting

CTRL = "bots.bot_controller.bot_controller."


class FakeAdapter:
    """
    A stand-in for GoogleMeetAdapter. It plays a scripted list of caption texts and
    pretends to be 'in the meeting' for a fixed number of checks. No real browser.
    """

    def __init__(self, caption_script=None, in_meeting_polls=1):
        self._script = list(caption_script or [])
        self._read_index = 0
        self._in_meeting_calls = 0
        self._in_meeting_polls = in_meeting_polls
        self.started = self.joined = self.left = self.captions_enabled = False

    def start(self):
        self.started = True

    def join(self, timeout=30):
        self.joined = True

    def enable_captions(self, timeout=60):
        self.captions_enabled = True
        return True

    def is_in_meeting(self):
        self._in_meeting_calls += 1
        return self._in_meeting_calls <= self._in_meeting_polls
    
    def get_display_number(self):
        return None

    def read_captions(self):
        if self._read_index < len(self._script):
            text = self._script[self._read_index]
            self._read_index += 1
            return [{"speaker_id": "unknown", "speaker_name": None, "text": text}] if text else []
        return []
    
    def ensure_unmuted(self):
        pass

    def leave(self):
        self.left = True


class RoleElectionTests(TestCase):
    def test_first_bot_is_transcriber_second_is_listener(self):
        b1 = elect_and_create_bot("https://meet.google.com/abc", "Bot 1")
        b2 = elect_and_create_bot("https://meet.google.com/abc", "Bot 2")
        self.assertEqual(b1.role, Bot.Role.TRANSCRIBER)
        self.assertEqual(b2.role, Bot.Role.LISTENER)
        self.assertEqual(b1.meeting, b2.meeting)  # same meeting is reused

    def test_stale_transcriber_does_not_block_new_transcriber(self):
        # Simulate a "ghost": a transcriber whose process was killed, so its heartbeat is old.
        from datetime import timedelta
        from django.utils import timezone
        from bots.models import Meeting

        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/ghost")
        stale_time = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 10)
        Bot.objects.create(
            meeting=meeting, name="Ghost", role=Bot.Role.TRANSCRIBER,
            state=Bot.State.JOINED, last_heartbeat=stale_time,
        )
        # A new bot for the same URL should become the transcriber (the ghost is ignored).
        new_bot = elect_and_create_bot("https://meet.google.com/ghost", "Fresh")
        self.assertEqual(new_bot.role, Bot.Role.TRANSCRIBER)


class BotControllerTests(TestCase):
    def test_transcriber_records_transcript_and_ends(self):
        bot = elect_and_create_bot("https://meet.google.com/xyz", "Recorder")
        # in_meeting_polls: 1 for the admission wait + 2 for the two caption reads.
        fake = FakeAdapter(caption_script=["Hello", "Hello everyone"], in_meeting_polls=3)
        controller = BotController(
            bot.id, adapter_factory=lambda: fake, poll_seconds=0.0, max_seconds=5, enable_media=False
        )
        controller.run()

        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(fake.started and fake.joined and fake.captions_enabled and fake.left)

        # The caption was finalized (on flush) and saved once, with the latest text.
        texts = list(bot.meeting.utterances.values_list("text", flat=True))
        self.assertEqual(texts, ["Hello everyone"])

        bot.meeting.refresh_from_db()
        self.assertEqual(bot.meeting.state, Meeting.State.ENDED)

    def test_listener_does_not_record_and_keeps_meeting_active(self):
        elect_and_create_bot("https://meet.google.com/xyz", "Recorder")   # the transcriber
        listener = elect_and_create_bot("https://meet.google.com/xyz", "Listener")
        fake = FakeAdapter(in_meeting_polls=1)
        controller = BotController(
            listener.id, adapter_factory=lambda: fake, poll_seconds=0.0, max_seconds=5,
            enable_media=False,
        )
        controller.run()

        self.assertFalse(fake.captions_enabled)      # listener never turns on captions
        listener.refresh_from_db()
        self.assertEqual(listener.state, Bot.State.ENDED)
        # Transcriber is still active, so the meeting must NOT be ended.
        listener.meeting.refresh_from_db()
        self.assertEqual(listener.meeting.state, Meeting.State.ACTIVE)

    def test_speaking_bot_without_media_never_starts_bridge_and_still_records(self):
        # The voice path needs PulseAudio (vmic + meet_out); with media off the speaking
        # bot is transcript-only and must not construct a bridge or a token source.
        bot = elect_and_create_bot("https://meet.google.com/nomedia", "Talker", can_speak=True)
        fake = FakeAdapter(caption_script=["Hello", "Hello everyone"], in_meeting_polls=3)
        with mock.patch(CTRL + "LiveKitBridge") as bridge, \
                mock.patch(CTRL + "token_source_for") as token_source_for:
            BotController(bot.id, adapter_factory=lambda: fake, poll_seconds=0.0,
                          max_seconds=5, enable_media=False).run()

        bridge.assert_not_called()
        token_source_for.assert_not_called()
        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])