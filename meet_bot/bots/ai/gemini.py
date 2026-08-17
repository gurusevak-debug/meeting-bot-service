from typing import Iterable
from django.conf import settings
from google import genai
from bots.ai.base import AIResponseProvider


class GeminiResponseProvider(AIResponseProvider):
    def __init__(self) -> None:
        self._model = settings.GEMINI_MODEL
        # Key is read here but only USED when a call is made, so tests that mock the
        # client don't need a real key.
        self._api_key = settings.GEMINI_API_KEY

    def _stream_reply(self, context: list[dict], session_id: str | None = None) -> Iterable[str]:
        client = genai.Client(api_key=self._api_key)
        prompt = self._format_prompt(context)
        for chunk in client.models.generate_content_stream(
            model=self._model, contents=prompt
        ):
            if getattr(chunk, "text", None):
                yield chunk.text

    def _format_prompt(self, context: list[dict]) -> str:
        transcript = "\n".join(f"{c['speaker']}: {c['text']}" for c in context)
        return (
            "You are a participant in a meeting. Here is the recent transcript:\n"
            f"{transcript}\n\nReply with a short, natural response."
        )