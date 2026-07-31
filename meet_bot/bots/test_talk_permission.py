from django.test import TestCase
from bots.models import Bot, Meeting
from bots.serializers import JoinRequestSerializer
from unittest import mock
from rest_framework.test import APITestCase
from bots.bot_controller.bot_controller import elect_and_create_bot, BotController
from bots.test_bot_controller import FakeAdapter
from bots.test_auth_helpers import authenticate


class CanSpeakFieldTests(TestCase):
    def test_can_speak_defaults_to_false(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        bot = Bot.objects.create(meeting=m, role=Bot.Role.TRANSCRIBER)
        self.assertFalse(bot.can_speak)

class JoinSerializerCanSpeakTests(TestCase):
    def test_defaults_to_false_when_omitted(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertFalse(s.validated_data["can_speak"])

    def test_accepts_true_when_sent(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc",
                                        "can_speak": True})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertTrue(s.validated_data["can_speak"])

class ElectStoresCanSpeakTests(TestCase):
    def test_elect_defaults_false_and_can_set_true(self):
        default_bot = elect_and_create_bot("https://meet.google.com/aaa", "B1")
        self.assertFalse(default_bot.can_speak)
        speaking_bot = elect_and_create_bot("https://meet.google.com/bbb", "B2", can_speak=True)
        self.assertTrue(speaking_bot.can_speak)


class JoinViewCanSpeakTests(APITestCase):
    def setUp(self):
        authenticate(self.client)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_persists_can_speak_true(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ccc", "can_speak": True},
                             format="json")
        self.assertEqual(r.status_code, 201)
        self.assertTrue(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_defaults_can_speak_false(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ddd"}, format="json")
        self.assertFalse(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)

class VoiceLoopGateTests(TestCase):
    @mock.patch("bots.bot_controller.bot_controller.register_self_participant")
    @mock.patch("bots.bot_controller.bot_controller.AIResponder")
    def test_transcript_only_bot_never_starts_voice_loop(self, MockResponder, mock_register):
        bot = elect_and_create_bot("https://meet.google.com/e1", "Quiet", can_speak=False)
        BotController(bot.id, adapter_factory=lambda: FakeAdapter(in_meeting_polls=1),
                      poll_seconds=0.0, max_seconds=5).run()
        MockResponder.assert_not_called()
        mock_register.assert_not_called()

    @mock.patch("bots.bot_controller.bot_controller.register_self_participant")
    @mock.patch("bots.bot_controller.bot_controller.AIResponder")
    def test_speaking_bot_starts_voice_loop(self, MockResponder, mock_register):
        bot = elect_and_create_bot("https://meet.google.com/e2", "Talker", can_speak=True)
        # enable_media=True is the default, but the real virtual mic can't start in tests, so
        # force self._audio to exist by patching _start_virtual_mic to set it to a stub.
        controller = BotController(bot.id, adapter_factory=lambda: FakeAdapter(in_meeting_polls=1),
                                   poll_seconds=0.0, max_seconds=5)
        controller._start_virtual_mic = lambda: setattr(controller, "_audio", mock.Mock())
        # _start_audio_server() runs before the gate and would try to JSON-save the Mock's
        # ws_port (not serializable), poisoning the transaction. We only test the gate here.
        controller._start_audio_server = lambda: None
        controller.run()
        MockResponder.assert_called_once()
        mock_register.assert_called_once()