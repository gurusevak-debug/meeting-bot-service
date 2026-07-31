from django.test import TestCase, SimpleTestCase
from bots.models import Bot, Meeting
from bots.serializers import JoinRequestSerializer
from unittest import mock
from rest_framework.test import APITestCase
from bots.bot_controller.bot_controller import elect_and_create_bot
from bots.test_auth_helpers import authenticate
from bots.bot_controller import ai_responder
from bots.bot_controller.ai_responder import AIResponder


class NewFieldDefaultsTests(TestCase):
    def test_bot_system_prompt_defaults_empty(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        self.assertEqual(Bot.objects.create(meeting=m, role=Bot.Role.TRANSCRIBER).system_prompt, "")

    def test_meeting_opening_done_defaults_false(self):
        self.assertFalse(Meeting.objects.create(meeting_url="https://meet.google.com/y").opening_done)

class JoinSerializerSystemPromptTests(TestCase):
    def test_defaults_to_empty_when_omitted(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data["system_prompt"], "")

    def test_accepted_with_can_speak_true(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "can_speak": True, "system_prompt": "Host the standup."})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data["system_prompt"], "Host the standup.")

    def test_rejected_when_can_speak_false(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "system_prompt": "hi"})   # can_speak defaults False
        self.assertFalse(s.is_valid())

    def test_rejected_when_too_long(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "can_speak": True, "system_prompt": "x" * 2001})
        self.assertFalse(s.is_valid())

class ElectStoresSystemPromptTests(TestCase):
    def test_elect_stores_prompt(self):
        bot = elect_and_create_bot("https://meet.google.com/c1", "B", can_speak=True,
                                   system_prompt="Be helpful.")
        self.assertEqual(bot.system_prompt, "Be helpful.")


class JoinViewSystemPromptTests(APITestCase):
    def setUp(self):
        authenticate(self.client)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_persists_prompt(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/", {
            "meeting_url": "https://meet.google.com/c2", "can_speak": True,
            "system_prompt": "Kick off the retro.",
        }, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Bot.objects.get(object_id=r.json()["object_id"]).system_prompt,
                         "Kick off the retro.")

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_rejects_prompt_without_can_speak(self, _mock_spawn):
        r = self.client.post("/api/bots/join/", {
            "meeting_url": "https://meet.google.com/c3", "system_prompt": "hi",
        }, format="json")
        self.assertEqual(r.status_code, 400)


P = "bots.bot_controller.ai_responder."

class ContextSystemEntryTests(SimpleTestCase):
    def _run_with(self, system_prompt):
        with mock.patch(P + "turn_boundary_reached", return_value=True), \
             mock.patch(P + "claim_turn", return_value=True), \
             mock.patch(P + "build_context", return_value=[{"speaker": "Alice", "text": "hi"}]), \
             mock.patch(P + "get_response_provider") as get_ai, \
             mock.patch(P + "get_tts_provider") as get_tts, \
             mock.patch(P + "play_wav_into_meeting"):
            get_ai.return_value.generate_reply.return_value = "ok"
            get_tts.return_value.synthesize.return_value = b"WAV"
            r = ai_responder.AIResponder(meeting=mock.Mock(), bot_identity="A",
                                         bot_display_name="A", audio_injector=mock.Mock(),
                                         system_prompt=system_prompt)
            r.run_once()
            return get_ai.return_value.generate_reply.call_args.args[0]

    def test_system_prompt_is_prepended(self):
        ctx = self._run_with("Be brief.")
        self.assertEqual(ctx[0], {"speaker": "system", "text": "Be brief."})
        self.assertEqual(ctx[1], {"speaker": "Alice", "text": "hi"})

    def test_no_prompt_means_no_system_entry(self):
        ctx = self._run_with("")
        self.assertEqual(ctx[0], {"speaker": "Alice", "text": "hi"})

class OpeningClaimTests(TestCase):
    def _responder(self, meeting, ident):
        return AIResponder(meeting=meeting, bot_identity=ident, bot_display_name=ident,
                           audio_injector=mock.Mock(), system_prompt="open")

    def test_only_first_claim_wins(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e1")
        self.assertTrue(self._responder(m, "A")._claim_opening())
        self.assertFalse(self._responder(m, "B")._claim_opening())
        m.refresh_from_db()
        self.assertTrue(m.opening_done)

class ProactiveOpeningTests(TestCase):
    def _responder(self, meeting, system_prompt):
        return AIResponder(meeting=meeting, bot_identity="A", bot_display_name="A",
                           audio_injector=mock.Mock(), system_prompt=system_prompt)

    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_tts_provider")
    @mock.patch(P + "get_response_provider")
    @mock.patch(P + "turn_boundary_reached")
    def test_opening_speaks_once_from_prompt_only(self, boundary, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.return_value = "Hello, I'll host today."
        get_tts.return_value.synthesize.return_value = b"WAV"
        m = Meeting.objects.create(meeting_url="https://meet.google.com/f1")
        self._responder(m, "Host the meeting.")._open_if_configured()
        ctx = get_ai.return_value.generate_reply.call_args.args[0]
        self.assertEqual(ctx, [{"speaker": "system", "text": "Host the meeting."}])  # prompt only
        play.assert_called_once()
        boundary.assert_not_called()                     # opening BYPASSES turn-taking

    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_response_provider")
    def test_no_prompt_means_no_opening(self, get_ai, play):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/f2")
        self._responder(m, "")._open_if_configured()
        get_ai.assert_not_called()
        play.assert_not_called()

class TwoBotsOpeningTests(TestCase):
    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_tts_provider")
    @mock.patch(P + "get_response_provider")
    def test_only_one_of_two_opens(self, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.return_value = "Hi"
        get_tts.return_value.synthesize.return_value = b"WAV"
        m = Meeting.objects.create(meeting_url="https://meet.google.com/g1")

        def bot(ident):
            return AIResponder(meeting=m, bot_identity=ident, bot_display_name=ident,
                               audio_injector=mock.Mock(), system_prompt="open")
        bot("A")._open_if_configured()
        bot("B")._open_if_configured()
        self.assertEqual(play.call_count, 1)   # exactly one bot actually spoke the opening