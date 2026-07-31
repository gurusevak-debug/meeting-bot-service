from django.conf import settings
from bots.tts.base import TTSProvider
from bots.tts.gemini import GeminiTTSProvider
from bots.tts.openai import OpenAITTSProvider
from bots.tts.deepgram import DeepgramTTSProvider
from bots.tts.fallback import FallbackTTSProvider

_PROVIDERS: dict[str, type[TTSProvider]] = {
    "gemini": GeminiTTSProvider,
    "openai": OpenAITTSProvider,
    "deepgram": DeepgramTTSProvider,
}


def _make(name: str) -> TTSProvider:
    try:
        return _PROVIDERS[name]()
    except KeyError:
        raise ValueError(f"Unknown TTS provider: {name!r}. Known: {sorted(_PROVIDERS)}")


def get_tts_provider() -> TTSProvider:
    primary_name = settings.TTS_PROVIDER
    primary = _make(primary_name)
    fallback_names = settings.TTS_FALLBACK_PROVIDERS
    if not fallback_names:
        return primary                     # unchanged single-provider behavior (P14)
    chain = [(primary_name, primary)] + [(n, _make(n)) for n in fallback_names]
    return FallbackTTSProvider(chain)