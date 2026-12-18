"""launch_bot --can-speak: voice config check and speaking-claim conflict (Req 3.4, 4.6, 4.8,
4.10, 8.7).

No browser ever runs: `BotController.run` is patched to a no-op, and `GoogleMeetAdapter` (the
controller's default adapter factory) is patched so we can assert it is never constructed on the
rejection paths.
"""

import logging
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from bots.bot_controller import bot_controller as controller_module
from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.test_join_service import allow_callback_urls
from bots.models import Bot, Meeting

URL = "https://meet.google.com/abc-defg-hij"
SECRET = "s" * 40

VALID_VOICE = dict(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.test", LIVEKIT_API_KEY="k",
                   LIVEKIT_API_SECRET=SECRET, LIVEKIT_PLAYBACK_LATENCY_MS=100)
# Self mode with an empty secret and an empty key: two problems, reported together.
BAD_VOICE = dict(VALID_VOICE, LIVEKIT_API_KEY="", LIVEKIT_API_SECRET="")


def _launch(*extra: str) -> None:
    call_command("launch_bot", "--url", URL, "--name", "Speaker", "--max-seconds", "5", *extra,
                 stdout=StringIO(), stderr=StringIO())


class LaunchBotTestBase(TestCase):
    def setUp(self) -> None:
        run_patch = mock.patch.object(BotController, "run", autospec=True)
        adapter_patch = mock.patch.object(controller_module, "GoogleMeetAdapter")
        self.run_mock = run_patch.start()
        self.adapter_cls = adapter_patch.start()
        self.addCleanup(run_patch.stop)
        self.addCleanup(adapter_patch.stop)


@override_settings(**VALID_VOICE)
class CanSpeakFlagTests(LaunchBotTestBase):
    def test_can_speak_flag_creates_speaking_bot(self) -> None:
        _launch("--can-speak")
        bot = Bot.objects.get()
        self.assertTrue(bot.can_speak)
        self.run_mock.assert_called_once()

    def test_without_flag_creates_non_speaking_bot(self) -> None:
        _launch()
        bot = Bot.objects.get()
        self.assertFalse(bot.can_speak)
        self.run_mock.assert_called_once()


@override_settings(**BAD_VOICE)
class BadVoiceConfigTests(LaunchBotTestBase):
    def test_bad_config_with_can_speak_raises_listing_every_problem(self) -> None:
        with self.assertLogs(level=logging.ERROR) as logs:
            with self.assertRaises(CommandError) as ctx:
                _launch("--can-speak")
        message = str(ctx.exception)
        self.assertIn("LIVEKIT_API_KEY: is empty", message)
        self.assertIn("LIVEKIT_API_SECRET: is empty", message)
        errors = [r for r in logs.records if r.levelno >= logging.ERROR]
        self.assertEqual(len(errors), 1, [r.getMessage() for r in errors])
        self.assertIn("LIVEKIT_API_SECRET", errors[0].getMessage())

    def test_bad_config_creates_no_rows_and_no_browser(self) -> None:
        with self.assertLogs(level=logging.ERROR):
            with self.assertRaises(CommandError):
                _launch("--can-speak")
        self.assertEqual(Meeting.objects.count(), 0)
        self.assertEqual(Bot.objects.count(), 0)
        self.adapter_cls.assert_not_called()
        self.run_mock.assert_not_called()

    @override_settings(LIVEKIT_API_KEY="k", LIVEKIT_API_SECRET=" ",
                       LIVEKIT_URL="ftp://not-livekit")
    def test_problem_text_never_contains_setting_values(self) -> None:
        with self.assertLogs(level=logging.ERROR) as logs:
            with self.assertRaises(CommandError) as ctx:
                _launch("--can-speak")
        text = str(ctx.exception) + "\n".join(r.getMessage() for r in logs.records)
        self.assertIn("LIVEKIT_URL", text)
        self.assertNotIn("ftp://not-livekit", text)

    def test_bad_config_without_can_speak_skips_check(self) -> None:
        _launch()
        bot = Bot.objects.get()
        self.assertFalse(bot.can_speak)
        self.run_mock.assert_called_once()


@override_settings(**VALID_VOICE, TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi", "fr"])
class OccurrenceOptionTests(LaunchBotTestBase):
    """launch_bot goes through the Join_Service (post-meeting-llm-transcript Req 17.1)."""

    def _launch_out(self, *extra: str) -> str:
        out = StringIO()
        call_command("launch_bot", "--url", URL, "--max-seconds", "5", *extra,
                     stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_options_are_stored_on_the_occurrence(self) -> None:
        # A callback URL needs the signing secret and a public host since task 7.4.
        with allow_callback_urls():
            out = self._launch_out("--title", "Standup", "--no-post-process",
                                   "--translate-to", "hi, FR", "--language-hints", "en",
                                   "--callback-url", "https://hooks.example.test/done")
        meeting = Meeting.objects.get()
        self.assertIn("created", out)
        self.assertEqual(meeting.title, "Standup")
        self.assertFalse(meeting.post_process)
        self.assertEqual(meeting.options, {"translate_to": ["hi", "fr"], "language_hints": ["en"],
                                           "callback_urls": ["https://hooks.example.test/done"]})
        self.assertEqual(meeting.occurrence_index, 1)

    def test_second_launch_joins_the_same_occurrence(self) -> None:
        self._launch_out()
        out = self._launch_out()
        self.assertIn("joined", out)
        self.assertEqual(Meeting.objects.count(), 1)
        self.assertEqual(Bot.objects.filter(role=Bot.Role.LISTENER).count(), 1)

    def test_unknown_language_is_rejected_before_anything_is_created(self) -> None:
        with self.assertRaises(CommandError) as ctx:
            self._launch_out("--translate-to", "en,xx")
        self.assertIn("xx", str(ctx.exception))
        self.assertEqual((Meeting.objects.count(), Bot.objects.count()), (0, 0))
        self.run_mock.assert_not_called()

    def test_title_over_200_characters_is_rejected(self) -> None:
        with self.assertRaises(CommandError):
            self._launch_out("--title", "t" * 201)
        self.assertEqual(Meeting.objects.count(), 0)


@override_settings(**VALID_VOICE)
class SpeakingConflictTests(LaunchBotTestBase):
    def test_conflict_raises_with_existing_object_id_and_creates_nothing(self) -> None:
        existing = elect_and_create_bot(URL, "First", can_speak=True)
        bots_before = Bot.objects.count()
        with self.assertRaises(CommandError) as ctx:
            _launch("--can-speak")
        self.assertIn(existing.object_id, str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertEqual(Bot.objects.count(), bots_before)
        self.adapter_cls.assert_not_called()
        self.run_mock.assert_not_called()

    def test_non_speaking_bot_joins_despite_live_speaking_bot(self) -> None:
        elect_and_create_bot(URL, "First", can_speak=True)
        _launch()
        self.assertEqual(Bot.objects.filter(can_speak=False).count(), 1)
        self.run_mock.assert_called_once()
