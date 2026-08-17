# test_ai_responder.py
from unittest import mock
from django.test import SimpleTestCase, TestCase
from bots.models import Meeting, Participant
from bots.bot_controller import ai_responder
from bots.bot_controller.ai_responder import register_self_participant
import time


def _make(**over):
    return ai_responder.AIResponder(
        meeting=mock.Mock(), bot_identity="bot_A", bot_display_name="MyBot",
        audio_injector=mock.Mock(), poll_seconds=1,
    )

PATCH = "bots.bot_controller.ai_responder."


class RunOnceTests(SimpleTestCase):
    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "claim_turn", return_value=True)
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_full_turn_runs_all_steps_in_order(self, boundary, claim, build, get_ai, get_tts, play):
        build.return_value = [{"speaker": "Alice", "text": "hi"}]
        get_ai.return_value.generate_reply.return_value = "hello there"
        get_tts.return_value.synthesize.return_value = b"WAVDATA"
        # record call order across the mocked functions:
        mgr = mock.Mock()
        for name, m in [("boundary", boundary), ("claim", claim), ("build", build), ("play", play)]:
            mgr.attach_mock(m, name)
        r = _make()
        r.run_once()
        self.assertEqual([c[0] for c in mgr.mock_calls], ["boundary", "claim", "build", "play"])
        get_ai.return_value.generate_reply.assert_called_once_with(build.return_value, session_id=mock.ANY)
        get_tts.return_value.synthesize.assert_called_once_with("hello there")
        play.assert_called_once_with(r.audio_injector, b"WAVDATA")

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "claim_turn", return_value=False)      # this bot LOST the claim
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_loser_does_nothing_after_claim(self, boundary, claim, build, get_ai, get_tts, play):
        _make().run_once()
        build.assert_not_called()
        get_ai.assert_not_called()
        get_tts.assert_not_called()
        play.assert_not_called()

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "claim_turn")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "turn_boundary_reached", return_value=False)  # no finished turn
    def test_no_boundary_does_nothing(self, boundary, build, claim, play):
        _make().run_once()
        claim.assert_not_called()
        build.assert_not_called()
        play.assert_not_called()

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context", return_value=[])
    @mock.patch(PATCH + "claim_turn", return_value=True)
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_api_error_is_swallowed_no_crash(self, boundary, claim, build, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.side_effect = RuntimeError("api down")
        with self.assertLogs(PATCH.rstrip("."), level="ERROR"):
            _make().run_once()
        play.assert_not_called()

class ResponderThreadTests(SimpleTestCase):
    def test_loop_keeps_running_after_an_exception_and_stops_cleanly(self):
        r = ai_responder.AIResponder(meeting=mock.Mock(), bot_identity="b", bot_display_name="B",
                                    audio_injector=mock.Mock(), poll_seconds=0.01)
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
        r.run_once = flaky
        with self.assertLogs("bots.bot_controller.ai_responder", level="ERROR"):
            r.start()
            time.sleep(0.1)
            r.stop()
        self.assertGreaterEqual(len(calls), 2)
        self.assertFalse(r._thread.is_alive())

class RegisterSelfTests(TestCase):
    def test_creates_and_flags_bot_participant(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        register_self_participant(m, "MyBot")
        p = Participant.objects.get(meeting=m, uuid="MyBot")
        self.assertTrue(p.is_bot)

    def test_flags_an_already_existing_participant(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        Participant.objects.create(meeting=m, uuid="MyBot", full_name="MyBot")  # is_bot False
        register_self_participant(m, "MyBot")
        self.assertTrue(Participant.objects.get(meeting=m, uuid="MyBot").is_bot)