from django.conf import settings
from bots.stt.base import STTProvider
from bots.stt.deepgram import DeepgramSTTProvider
from bots.stt.whisper import WhisperSTTProvider

_PROVIDERS: dict[str, type[STTProvider]] = {
    "deepgram": DeepgramSTTProvider,
    "whisper": WhisperSTTProvider,
}


def get_stt_provider() -> STTProvider:
    name = settings.STT_PROVIDER
    try:
        return _PROVIDERS[name]()
    except KeyError:
        raise ValueError(f"Unknown/empty STT_PROVIDER: {name!r}. Known: {sorted(_PROVIDERS)}")