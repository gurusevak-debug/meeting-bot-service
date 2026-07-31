import httpx
from django.conf import settings
from bots.tts.base import TTSProvider, TTSTransientError, raise_tts_http_error


class OpenAITTSProvider(TTSProvider):
    URL = "https://api.openai.com/v1/audio/speech"

    def __init__(self) -> None:
        self._key = settings.OPENAI_API_KEY
        self._model = settings.OPENAI_TTS_MODEL
        self._voice = settings.OPENAI_TTS_VOICE

    def synthesize(self, text: str) -> bytes:
        try:
            resp = httpx.post(
                self.URL,
                headers={"Authorization": f"Bearer {self._key}"},
                json={"model": self._model, "voice": self._voice,
                      "input": text, "response_format": "wav"},
                timeout=30,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TTSTransientError(f"openai network error: {exc}")
        if resp.status_code == 200:
            return resp.content
        raise_tts_http_error("openai", resp.status_code, resp.text)