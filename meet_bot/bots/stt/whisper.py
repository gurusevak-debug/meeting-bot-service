import httpx
from django.conf import settings
from bots.stt.base import STTProvider


class WhisperSTTProvider(STTProvider):
    URL = "https://api.openai.com/v1/audio/transcriptions"

    def __init__(self) -> None:
        self._key = settings.OPENAI_API_KEY
        self._model = settings.WHISPER_MODEL

    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        resp = httpx.post(
            self.URL,
            headers={"Authorization": f"Bearer {self._key}"},
            files={"file": ("audio.wav", wav_bytes, "audio/wav")},
            data={"model": self._model},
            timeout=60,
        )
        resp.raise_for_status()
        text = (resp.json().get("text") or "").strip()
        if not text:
            return []
        return [{"speaker": None, "text": text, "start_ms": 0, "duration_ms": 0}]