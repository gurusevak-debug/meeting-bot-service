from django.test import TestCase, SimpleTestCase, override_settings
from bots.models import Utterance, Meeting
from bots.bot_controller.transcript_store import TranscriptStore
from bots.stt.base import STTProvider
from bots.stt import get_stt_provider

from bots.stt.deepgram import DeepgramSTTProvider
from bots.stt.whisper import WhisperSTTProvider

from bots.stt.save import save_stt_segments

from unittest import mock

class UtteranceSourceTests(TestCase):
    def test_deepgram_and_whisper_sources_exist(self):
        self.assertEqual(Utterance.Source.DEEPGRAM, "deepgram")
        self.assertEqual(Utterance.Source.WHISPER, "whisper")

class TranscriptStoreSourceTests(TestCase):
    def setUp(self):
        self.store = TranscriptStore(Meeting.objects.create(meeting_url="https://meet.google.com/s"))

    def _payload(self, **over):
        p = {"device_id": "spk", "full_name": None, "text": "hi", "timestamp_ms": 1000,
             "duration_ms": 500, "is_final": True, "source_uuid": "u-1"}
        p.update(over); return p

    def test_defaults_to_closed_caption_when_source_omitted(self):
        u = self.store.save_utterance(self._payload())
        self.assertEqual(u.source, Utterance.Source.CLOSED_CAPTION)

    def test_uses_passed_in_source(self):
        u = self.store.save_utterance(self._payload(source_uuid="u-2",
                                                    source=Utterance.Source.DEEPGRAM))
        self.assertEqual(u.source, Utterance.Source.DEEPGRAM)

class _FakeSTT(STTProvider):
    def transcribe(self, wav_bytes): return [{"speaker": None, "text": "hello",
                                              "start_ms": 0, "duration_ms": 500}]


class STTFactoryTests(SimpleTestCase):
    @override_settings(STT_PROVIDER="deepgram")
    def test_returns_deepgram_when_configured(self):
        from bots.stt.deepgram import DeepgramSTTProvider
        self.assertIsInstance(get_stt_provider(), DeepgramSTTProvider)

    @override_settings(STT_PROVIDER="")
    def test_empty_provider_raises(self):
        with self.assertRaises(ValueError):
            get_stt_provider()


class DeepgramSTTTests(SimpleTestCase):
    def test_parses_transcript_from_response(self):
        fake_json = {"results": {"channels": [{"alternatives": [{"transcript": "hello world"}]}]}}
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value=fake_json))
        with mock.patch("bots.stt.deepgram.httpx.post", return_value=resp):
            segs = DeepgramSTTProvider().transcribe(b"RIFF....wav")
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "hello world")

    def test_empty_transcript_returns_no_segments(self):
        fake_json = {"results": {"channels": [{"alternatives": [{"transcript": ""}]}]}}
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value=fake_json))
        with mock.patch("bots.stt.deepgram.httpx.post", return_value=resp):
            self.assertEqual(DeepgramSTTProvider().transcribe(b"x"), [])

class WhisperSTTTests(SimpleTestCase):
    def test_parses_text_from_response(self):
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value={"text": "good morning"}))
        with mock.patch("bots.stt.whisper.httpx.post", return_value=resp):
            segs = WhisperSTTProvider().transcribe(b"RIFF....wav")
        self.assertEqual(segs, [{"speaker": None, "text": "good morning", "start_ms": 0, "duration_ms": 0}])

class SaveSttSegmentsTests(TestCase):
    def test_segments_become_utterances(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/g")
        segs = [{"speaker": None, "text": "hello", "start_ms": 0, "duration_ms": 500}]
        save_stt_segments(m, segs, provider="deepgram", chunk_start_ms=10_000)
        u = Utterance.objects.get(meeting=m)
        self.assertEqual(u.text, "hello")
        self.assertEqual(u.source, Utterance.Source.DEEPGRAM)
        self.assertEqual(u.timestamp_ms, 10_000)         # chunk_start_ms + seg start_ms
        # calling again for the SAME chunk must not create duplicates:
        save_stt_segments(m, segs, provider="deepgram", chunk_start_ms=10_000)
        self.assertEqual(Utterance.objects.filter(meeting=m).count(), 1)