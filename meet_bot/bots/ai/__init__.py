from django.conf import settings
from bots.ai.base import AIResponseProvider
from bots.ai.gemini import GeminiResponseProvider
from bots.ai.cygnus import CygnusResponseProvider


_PROVIDER: dict[str, type[AIResponseProvider]] = {
    "gemini": GeminiResponseProvider,
    "cygnus": CygnusResponseProvider,
}


def get_response_provider() -> AIResponseProvider:
    name = settings.AI_RESPONSE_PROVIDER
    try:
        provider_cls = _PROVIDER[name]
    except KeyError:
        raise ValueError(f"Unknown AI Response PROVIDER: {name!r}.")
    return provider_cls()