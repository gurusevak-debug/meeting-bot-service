"""Provider interfaces for the post-meeting pipeline (design §6; Req 9.9).

The pipeline only ever talks to these protocols, so another speech or text provider can be
added without touching the pipeline. Nothing here imports Django or any SDK.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class SpeechRequest:
    """One audio clip to transcribe. `audio` is a complete WAV file in memory."""

    audio: bytes = field(repr=False)
    filename: str
    model: str
    prompt: str = ""
    keywords: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    clip_seconds: float = 0.0

    @property
    def audio_bytes(self) -> int:
        return len(self.audio)


@dataclass(frozen=True)
class SpeechResponse:
    text: str | None
    languages: tuple[str, ...] = ()
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TextResponse:
    data: dict | None
    raw_text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderError(Exception):
    """A provider call failed. The LLM_Client decides what to do from these flags.

    `retryable` covers 408/409/429/5xx, timeouts and connection errors (Req 11.2);
    `auth` (401/403) fails the whole job (Req 11.4). `retry_after_s` is the provider's own
    hint, which the client honours capped at 300 s (Req 11.3).
    """

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False,
                 retry_after_s: float | None = None, auth: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.auth = auth


class SpeechProvider(Protocol):
    name: str

    def transcribe(self, request: SpeechRequest, timeout_s: float) -> SpeechResponse:
        ...


class TextProvider(Protocol):
    name: str

    def complete_json(self, *, model: str, system: str, user: str, schema: dict,
                      timeout_s: float) -> TextResponse:
        ...
