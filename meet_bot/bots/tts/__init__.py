from django.conf import settings
from bots.tts.base import TTSProvider
from bots.tts.gemini import GeminiTTSProvider

_PROVIDERS: dict[str, type[TTSProvider]] = {
    "gemini": GeminiTTSProvider,   # add "openai" / "cygnus" here later
}


def get_tts_provider() -> TTSProvider:
    name = settings.TTS_PROVIDER
    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        raise ValueError(f"Unknown TTS_PROVIDER: {name!r}. Known: {sorted(_PROVIDERS)}")
    return provider_cls()