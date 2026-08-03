import httpx
from django.conf import settings
from bots.stt.base import STTProvider


class DeepgramSTTProvider(STTProvider):
    def __init__(self) -> None:
        self._key = settings.DEEPGRAM_API_KEY
        self._model = settings.DEEPGRAM_STT_MODEL

    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        url = f"https://api.deepgram.com/v1/listen?model={self._model}&punctuate=true"
        resp = httpx.post(
            url,
            headers={"Authorization": f"Token {self._key}", "Content-Type": "audio/wav"},
            content=wav_bytes,
            timeout=30,
        )
        resp.raise_for_status()
        alt = resp.json()["results"]["channels"][0]["alternatives"][0]
        text = (alt.get("transcript") or "").strip()
        if not text:
            return []
        return [{"speaker": None, "text": text, "start_ms": 0, "duration_ms": 0}]
    