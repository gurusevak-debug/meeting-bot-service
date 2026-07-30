from django.conf import settings
from google import genai
from google.genai import types
from bots.tts.base import TTSProvider, pcm_to_wav


class GeminiTTSProvider(TTSProvider):
    def __init__(self) -> None:
        self._model = settings.GEMINI_TTS_MODEL
        self._voice = settings.GEMINI_TTS_VOICE
        self._api_key = settings.GEMINI_API_KEY   # used only at call time

    def synthesize(self, text: str) -> bytes:
        client = genai.Client(api_key=self._api_key)
        response = client.models.generate_content(
            model=self._model,
            contents=text,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(
                            voice_name=self._voice
                        )
                    )
                ),
            ),
        )
        pcm = response.candidates[0].content.parts[0].inline_data.data
        # Gemini TTS returns raw 16-bit mono 24kHz PCM -> must become WAV.
        return pcm_to_wav(pcm, rate=24000, channels=1, sample_width=2)