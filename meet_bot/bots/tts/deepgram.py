import httpx
from django.conf import settings
from bots.tts.base import TTSProvider, TTSTransientError, raise_tts_http_error


class DeepgramTTSProvider(TTSProvider):
    def __init__(self) -> None:
        self._key = settings.DEEPGRAM_API_KEY
        self._model = settings.DEEPGRAM_TTS_MODEL

    def synthesize(self, text: str) -> bytes:
        url = (
            "https://api.deepgram.com/v1/speak"
            f"?model={self._model}&encoding=linear16&container=wav&sample_rate=24000"
        )
        try:
            resp = httpx.post(
                url,
                headers={"Authorization": f"Token {self._key}"},
                json={"text": text},
                timeout=30,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TTSTransientError(f"deepgram network error: {exc}")
        if resp.status_code == 200:
            return resp.content
        raise_tts_http_error("deepgram", resp.status_code, resp.text)