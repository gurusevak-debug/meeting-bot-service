from django.test import SimpleTestCase, TestCase, override_settings
from bots.ai.base import AIResponseProvider
from bots.models import Meeting, Participant, Utterance
from bots.ai.context import build_context
from bots.ai import get_response_provider
from bots.ai.gemini import GeminiResponseProvider
from unittest import mock

class _FakeProvider(AIResponseProvider):
    def _stream_reply(self, context, session_id=None):
        yield "Hello"
        yield ", "
        yield "world"

class GenerateReplyTests(SimpleTestCase):
    def test_generate_reply_joins_streamed_chunks(self):
        provider = _FakeProvider()
        self.assertEqual(provider.generate_reply([]), "Hello, world")

class BuildContextTests(TestCase):
    def test_build_context_returns_ordered_speaker_text(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        alice = Participant.objects.create(meeting=m, uuid="Alice", full_name="Alice")
        bob = Participant.objects.create(meeting=m, uuid="Bob", full_name="Bob")
        Utterance.objects.create(meeting=m, participant=bob, text="Second",
                                 timestamp_ms=2000, source_uuid="Bob-1")
        Utterance.objects.create(meeting=m, participant=alice, text="First",
                                 timestamp_ms=1000, source_uuid="Alice-1")
        self.assertEqual(
            build_context(m),
            [{"speaker": "Alice", "text": "First"}, {"speaker": "Bob", "text": "Second"}],
        )

class GeminiBackendTests(SimpleTestCase):
    def test_stream_is_collected_into_one_string(self):
        chunk1 = mock.Mock(text="Hi ")
        chunk2 = mock.Mock(text="there")
        fake_client = mock.Mock()
        fake_client.models.generate_content_stream.return_value = [chunk1, chunk2]
        with mock.patch("bots.ai.gemini.genai.Client", return_value=fake_client):
            provider = GeminiResponseProvider()
            reply = provider.generate_reply([{"speaker": "Alice", "text": "Hello"}])
        self.assertEqual(reply, "Hi there")

class ProviderSelectionTests(SimpleTestCase):
    @override_settings(AI_RESPONSE_PROVIDER="gemini")
    def test_returns_gemini_when_configured(self):
        self.assertIsInstance(get_response_provider(), GeminiResponseProvider)

    @override_settings(AI_RESPONSE_PROVIDER="nope")
    def test_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            get_response_provider()