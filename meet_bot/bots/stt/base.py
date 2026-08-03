from abc import ABC, abstractmethod


class STTProvider(ABC):
    """Transcribe a chunk of WAV audio into transcript segments.

    Returns a list of {"speaker": str|None, "text": str, "start_ms": int, "duration_ms": int},
    with times RELATIVE to the start of this chunk. May return [] for silence.
    """

    @abstractmethod
    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        ...