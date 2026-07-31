from unittest import mock
from django.test import SimpleTestCase, override_settings
from bots.tts.gemini import GeminiTTSProvider
from bots.tts import get_tts_provider
from bots.live.audio_inject import AudioInjector
from bots.tts.playback import play_wav_into_meeting


class GeminiTTSBackendTests(SimpleTestCase):
    def test_returns_wav_wrapping_the_pcm_from_the_api(self):
        raw_pcm = b"\x10\x20" * 50
        # Build the nested response shape the SDK returns: response.candidates[0]
        # .content.parts[0].inline_data.data == raw PCM bytes.
        part = mock.Mock(); part.inline_data.data = raw_pcm
        response = mock.Mock()
        response.candidates = [mock.Mock(content=mock.Mock(parts=[part]))]
        fake_client = mock.Mock()
        fake_client.models.generate_content.return_value = response
        with mock.patch("bots.tts.gemini.genai.Client", return_value=fake_client):
            wav = GeminiTTSProvider().synthesize("Hello")
        self.assertEqual(wav[:4], b"RIFF")   # PCM was wrapped into WAV

class TTSProviderSelectionTests(SimpleTestCase):
    @override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=[])
    def test_returns_gemini_when_configured(self):
        self.assertIsInstance(get_tts_provider(), GeminiTTSProvider)

    @override_settings(TTS_PROVIDER="nope", TTS_FALLBACK_PROVIDERS=[])
    def test_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            get_tts_provider()

class PlaybackTests(SimpleTestCase):
    def test_plays_wav_into_the_injectors_sink(self):
        injector = AudioInjector(sink_name="vmic_test", ws_port=7000)  # object only; no PulseAudio
        wav = b"RIFF....fake wav...."
        with mock.patch("bots.tts.playback.subprocess.run") as run:
            play_wav_into_meeting(injector, wav)
        args, kwargs = run.call_args
        self.assertIn("paplay", args[0])
        self.assertIn("--device=vmic_test", args[0])   # the SAME talk-in sink
        self.assertEqual(kwargs.get("input"), wav)     # WAV bytes fed via stdin
