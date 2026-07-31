# meet_bot/bots/tts/base.py
import io
import wave
from abc import ABC, abstractmethod


def pcm_to_wav(pcm: bytes, *, rate: int = 24000, channels: int = 1,
               sample_width: int = 2) -> bytes:
    """Wrap raw PCM (what Gemini TTS returns) in a real WAV header so it's playable."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class TTSProvider(ABC):
    """Turns one reply string into complete WAV audio bytes."""

    @abstractmethod
    def synthesize(self, text: str) -> bytes:
        ...

class TTSTransientError(Exception):
    """Provider failed in a way worth trying the NEXT provider (429/5xx/timeout/auth)."""


class TTSFatalError(Exception):
    """The request itself is bad (400/413/422) — every provider rejects it. Don't fall through."""


def raise_tts_http_error(provider: str, status: int, detail: str = "") -> None:
    """Map an HTTP status from a TTS backend to transient vs fatal."""
    if status in (400, 413, 422):
        raise TTSFatalError(f"{provider} bad request {status}: {detail[:200]}")
    raise TTSTransientError(f"{provider} error {status}: {detail[:200]}")