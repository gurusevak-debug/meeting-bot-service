from django.test import SimpleTestCase, override_settings, TestCase
from bots.tts.base import TTSProvider, TTSTransientError, TTSFatalError
from bots.tts.fallback import FallbackTTSProvider
from unittest import mock
from bots.tts.openai import OpenAITTSProvider
from bots.tts.deepgram import DeepgramTTSProvider
from bots.tts import get_tts_provider
from bots.tts.gemini import GeminiTTSProvider

from bots.models import Meeting
from bots.bot_controller.ai_responder import AIResponder

AR = "bots.bot_controller.ai_responder."
_OPENAI_OK = mock.Mock(status_code=200, content=b"RIFFopenai", text="")




class _Ok(TTSProvider):
    def __init__(self, tag): self.tag = tag
    def synthesize(self, text): return b"WAV:" + self.tag.encode()

class _Transient(TTSProvider):
    def synthesize(self, text): raise TTSTransientError("429")

class _Fatal(TTSProvider):
    def synthesize(self, text): raise TTSFatalError("400 bad input")

class _Boom(TTSProvider):
    def synthesize(self, text): raise RuntimeError("unexpected")


class FallbackCoreTests(SimpleTestCase):
    def test_first_success_short_circuits(self):
        second = _Ok("b")
        fb = FallbackTTSProvider([("a", _Ok("a")), ("b", second)])
        self.assertEqual(fb.synthesize("hi"), b"WAV:a")   # second never needed

    def test_transient_falls_through_to_next(self):
        fb = FallbackTTSProvider([("a", _Transient()), ("b", _Ok("b"))])
        self.assertEqual(fb.synthesize("hi"), b"WAV:b")

    def test_unexpected_error_is_treated_as_transient(self):
        fb = FallbackTTSProvider([("a", _Boom()), ("b", _Ok("b"))])
        self.assertEqual(fb.synthesize("hi"), b"WAV:b")

    def test_fatal_raises_immediately_without_trying_next(self):
        second = _Ok("b")
        fb = FallbackTTSProvider([("a", _Fatal()), ("b", second)])
        with self.assertRaises(TTSFatalError):
            fb.synthesize("hi")

    def test_all_transient_raises(self):
        fb = FallbackTTSProvider([("a", _Transient()), ("b", _Transient())])
        with self.assertRaises(Exception):
            fb.synthesize("hi")

class OpenAIBackendTests(SimpleTestCase):
    def _resp(self, status, content=b"", text=""):
        return mock.Mock(status_code=status, content=content, text=text)

    def test_returns_wav_on_200(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(200, b"RIFFwav")):
            self.assertEqual(OpenAITTSProvider().synthesize("hi"), b"RIFFwav")

    def test_429_is_transient(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(429, text="quota")):
            with self.assertRaises(TTSTransientError):
                OpenAITTSProvider().synthesize("hi")

    def test_400_is_fatal(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(400, text="bad")):
            with self.assertRaises(TTSFatalError):
                OpenAITTSProvider().synthesize("hi")


class DeepgramBackendTests(SimpleTestCase):
    def _resp(self, status, content=b"", text=""):
        return mock.Mock(status_code=status, content=content, text=text)

    def test_returns_wav_on_200(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(200, b"RIFFwav")):
            self.assertEqual(DeepgramTTSProvider().synthesize("hi"), b"RIFFwav")

    def test_500_is_transient(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(503, text="down")):
            with self.assertRaises(TTSTransientError):
                DeepgramTTSProvider().synthesize("hi")

    def test_422_is_fatal(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(422, text="bad")):
            with self.assertRaises(TTSFatalError):
                DeepgramTTSProvider().synthesize("hi")


class GetProviderBranchingTests(SimpleTestCase):
    @override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=[])
    def test_no_fallback_returns_single_primary(self):
        self.assertIsInstance(get_tts_provider(), GeminiTTSProvider)

    @override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=["openai", "deepgram"])
    def test_fallback_returns_chain_in_order(self):
        provider = get_tts_provider()
        self.assertIsInstance(provider, FallbackTTSProvider)
        self.assertEqual([name for name, _ in provider._providers], ["gemini", "openai", "deepgram"])

class FallbackLoggingTests(SimpleTestCase):
    def test_logs_hop_and_winner(self):
        fb = FallbackTTSProvider([("gemini", _Transient()), ("openai", _Ok("openai"))])
        with self.assertLogs("bots.tts.fallback", level="INFO") as cm:
            fb.synthesize("hi")
        joined = "\n".join(cm.output)
        self.assertIn("gemini failed", joined)
        self.assertIn("trying next", joined)
        self.assertIn("spoke via openai", joined)


@override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=["openai"])
class EndToEndFallbackTests(TestCase):
    def test_run_once_speaks_via_fallback(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e2e1")
        with mock.patch("bots.tts.gemini.genai.Client", side_effect=RuntimeError("429 quota")), \
             mock.patch("bots.tts.openai.httpx.post", return_value=_OPENAI_OK), \
             mock.patch(AR + "play_wav_into_meeting") as play, \
             mock.patch(AR + "get_response_provider") as get_ai, \
             mock.patch(AR + "turn_boundary_reached", return_value=True), \
             mock.patch(AR + "claim_turn", return_value=True), \
             mock.patch(AR + "build_context", return_value=[{"speaker": "A", "text": "hi"}]):
            get_ai.return_value.generate_reply.return_value = "hello"
            AIResponder(meeting=m, bot_identity="A", bot_display_name="A",
                        audio_injector=mock.Mock()).run_once()
            play.assert_called_once()
            self.assertEqual(play.call_args.args[1], b"RIFFopenai")   # OpenAI's WAV was played

    def test_opening_speaks_via_fallback(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e2e2")
        with mock.patch("bots.tts.gemini.genai.Client", side_effect=RuntimeError("429 quota")), \
             mock.patch("bots.tts.openai.httpx.post", return_value=_OPENAI_OK), \
             mock.patch(AR + "play_wav_into_meeting") as play, \
             mock.patch(AR + "get_response_provider") as get_ai:
            get_ai.return_value.generate_reply.return_value = "Welcome, everyone."
            AIResponder(meeting=m, bot_identity="A", bot_display_name="A",
                        audio_injector=mock.Mock(),
                        system_prompt="Open the meeting.")._open_if_configured()
            play.assert_called_once()
            self.assertEqual(play.call_args.args[1], b"RIFFopenai")