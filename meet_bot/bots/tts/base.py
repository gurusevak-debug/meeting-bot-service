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