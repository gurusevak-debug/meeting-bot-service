# meet_bot/bots/ai/base.py
from abc import ABC, abstractmethod
from typing import Iterable


class AIResponseProvider(ABC):
    """Turns recent meeting utterances into ONE reply string.

    Backends implement `_stream_reply` (they stream internally); callers only use
    `generate_reply`, which collects the stream into a single string.
    `context` is a list of {"speaker": str, "text": str} dicts.
    """

    @abstractmethod
    def _stream_reply(self, context: list[dict], session_id: str | None = None) -> Iterable[str]:
        ...

    def generate_reply(self, context: list[dict], session_id: str | None = None) -> str:
        return "".join(chunk for chunk in self._stream_reply(context, session_id=session_id))