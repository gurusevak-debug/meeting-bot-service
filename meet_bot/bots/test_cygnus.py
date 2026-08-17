from django.test import SimpleTestCase
from bots.ai.base import AIResponseProvider
from unittest import mock
from django.test import override_settings
from bots.ai.cygnus import CygnusResponseProvider
from bots.ai import get_response_provider
from bots.ai.cygnus import CygnusResponseProvider


class _Echo(AIResponseProvider):
    def _stream_reply(self, context, session_id=None):
        yield f"session={session_id}"


class SessionIdPlumbingTests(SimpleTestCase):
    def test_generate_reply_forwards_session_id(self):
        self.assertEqual(_Echo().generate_reply([], session_id="mtg_42"), "session=mtg_42")

class _FakeStream:
    """Stands in for httpx's streaming response context manager."""
    def __init__(self, lines): self._lines = lines
    status_code = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_lines(self): return iter(self._lines)


SAMPLE = [
    '{"node_start": {"name": "__start__"}}',
    '',
    '{"node_start": {"name": "guru-sevak-helper-1782454873"}}',
    '{"text_response": "Hello! How can I help you today?"}',
    '{"node_end": {"name": "guru-sevak-helper-1782454873"}}',
    '',
    '{"node_end": {"name": "__end__"}}',
]


@override_settings(CYGNUS_MOBILE_NUMBER="919887221100", CYGNUS_AUTH_TOKEN="tok", CYGNUS_COOKIE="")
class CygnusProviderTests(SimpleTestCase):
    def test_extracts_text_response_from_stream(self):
        with mock.patch("bots.ai.cygnus.httpx.stream", return_value=_FakeStream(SAMPLE)):
            reply = CygnusResponseProvider().generate_reply(
                [{"speaker": "Alice", "text": "old"}, {"speaker": "Bob", "text": "Hi there"}],
                session_id="mtg_1",
            )
        self.assertEqual(reply, "Hello! How can I help you today?")

    def test_sends_only_latest_message_and_session(self):
        with mock.patch("bots.ai.cygnus.httpx.stream", return_value=_FakeStream(SAMPLE)) as m:
            CygnusResponseProvider().generate_reply(
                [{"speaker": "Alice", "text": "old"}, {"speaker": "Bob", "text": "Hi there"}],
                session_id="mtg_1",
            )
        sent = m.call_args.kwargs["json"]
        self.assertEqual(sent["message"]["text"], "Hi there")   # ONLY the latest, not "old"
        self.assertEqual(sent["session_id"], "mtg_1")
        self.assertEqual(sent["client_session_id"], "mtg_1")

class ProviderSelectionTests(SimpleTestCase):
    @override_settings(AI_RESPONSE_PROVIDER="cygnus")
    def test_returns_cygnus_when_configured(self):
        self.assertIsInstance(get_response_provider(), CygnusResponseProvider)