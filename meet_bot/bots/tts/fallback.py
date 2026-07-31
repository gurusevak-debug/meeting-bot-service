import logging
from bots.tts.base import TTSProvider, TTSFatalError

logger = logging.getLogger(__name__)


class FallbackTTSProvider(TTSProvider):
    """Try each (name, provider) in order; first success wins; raise if all fail."""

    def __init__(self, providers: list[tuple[str, TTSProvider]]) -> None:
        self._providers = providers

    def synthesize(self, text: str) -> bytes:
        last_error: Exception | None = None
        for name, provider in self._providers:
            try:
                wav = provider.synthesize(text)
                logger.info("TTS: spoke via %s", name)
                return wav
            except TTSFatalError:
                raise                                   # every provider would reject identically
            except Exception as exc:                    # transient OR unexpected -> try next
                logger.warning("TTS: %s failed (%s) -> trying next", name, exc)
                last_error = exc
        raise last_error if last_error else RuntimeError("No TTS providers configured")