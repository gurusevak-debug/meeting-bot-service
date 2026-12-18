"""OpenAI implementations of the provider protocols (design §6; Req 9.1-9.5, 11.1-11.4).

The SDK is created with `max_retries=0`: retries, backoff and the concurrency limit all live
in `LLMClient`, so there is exactly one place that decides how often we call out.

What is sent for speech (Req 9.1-9.5):

- `model` from the settings (never hard-coded), `response_format="json"`;
- `prompt` and `keywords` only when they are non-empty;
- `languages` (the modern field) and **never** the legacy `language` field.

The response is read from `model_dump()`, so a `languages` field the SDK does not model yet
is still picked up.
"""

from __future__ import annotations

import logging
from typing import Any

from .base import ProviderError, SpeechRequest, SpeechResponse, TextResponse

logger = logging.getLogger(__name__)

# Statuses worth another attempt (Req 11.2).
RETRYABLE_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
AUTH_STATUSES = frozenset({401, 403})


def build_client(api_key: str, timeout_s: float):
    """One SDK client with retries disabled (the LLM_Client owns them)."""
    from openai import OpenAI          # imported here so the app runs without the SDK

    return OpenAI(api_key=api_key, max_retries=0, timeout=timeout_s)


def _retry_after(exc: Any) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name in ("retry-after", "Retry-After", "x-ratelimit-reset-requests"):
        value = headers.get(name) if hasattr(headers, "get") else None
        if value is None:
            continue
        try:
            return float(str(value).strip().rstrip("s"))
        except ValueError:
            continue
    return None


def wrap_error(exc: BaseException) -> ProviderError:
    """Map an SDK exception onto our ProviderError flags."""
    import openai

    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return ProviderError(f"{type(exc).__name__}: {exc}", retryable=True)
    status = getattr(exc, "status_code", None)
    if isinstance(exc, openai.APIStatusError) or status is not None:
        status = int(status) if status is not None else None
        return ProviderError(f"HTTP {status}: {exc}", status=status,
                             retryable=status in RETRYABLE_STATUSES,
                             retry_after_s=_retry_after(exc),
                             auth=status in AUTH_STATUSES)
    if isinstance(exc, openai.OpenAIError):
        return ProviderError(f"{type(exc).__name__}: {exc}")
    return ProviderError(f"{type(exc).__name__}: {exc}")


class OpenAISpeechProvider:
    """`client.audio.transcriptions.create` behind the SpeechProvider protocol."""

    name = "openai"

    def __init__(self, api_key: str, timeout_s: float = 120.0, client: Any = None) -> None:
        self._api_key = api_key
        self._timeout_s = timeout_s
        self._client = client            # tests inject a stub or an SDK on a mock transport

    @property
    def client(self):
        if self._client is None:
            self._client = build_client(self._api_key, self._timeout_s)
        return self._client

    def transcribe(self, request: SpeechRequest, timeout_s: float) -> SpeechResponse:
        payload: dict[str, Any] = {
            "model": request.model,
            "file": (request.filename, request.audio, "audio/wav"),
            "response_format": "json",
            "timeout": timeout_s,
        }
        if request.prompt:
            payload["prompt"] = request.prompt
        if request.keywords:
            payload["keywords"] = list(request.keywords)
        if request.languages:
            payload["languages"] = list(request.languages)
        try:
            response = self.client.audio.transcriptions.create(**payload)
        except Exception as exc:        # mapped, never leaked raw (Req 11.2-11.4)
            raise wrap_error(exc) from exc
        return _speech_response(response)


def _speech_response(response: Any) -> SpeechResponse:
    raw = response
    if hasattr(response, "model_dump"):
        raw = response.model_dump()
    if not isinstance(raw, dict):
        raw = {"text": getattr(response, "text", None)}
    text = raw.get("text")
    return SpeechResponse(text=text if isinstance(text, str) else None,
                          languages=language_codes(raw.get("languages")), raw=raw)


def language_codes(languages: Any) -> tuple[str, ...]:
    """`languages` may be `["en"]` or the SDK's `[{"code": "en"}]` (design §5.5)."""
    if languages is None:
        return ()
    if isinstance(languages, str):
        languages = [languages]
    codes = []
    for item in languages:
        if isinstance(item, dict):
            item = item.get("code")
        elif hasattr(item, "code"):
            item = item.code
        text = str(item).strip() if item is not None else ""
        if text:
            codes.append(text)
    return tuple(codes)


class OpenAITextProvider:
    """Chat Completions with a JSON-schema response format, for the text-only steps."""

    name = "openai"

    def __init__(self, api_key: str, timeout_s: float = 120.0, client: Any = None) -> None:
        self._api_key = api_key
        self._timeout_s = timeout_s
        self._client = client

    @property
    def client(self):
        if self._client is None:
            self._client = build_client(self._api_key, self._timeout_s)
        return self._client

    def complete_json(self, *, model: str, system: str, user: str, schema: dict,
                      timeout_s: float) -> TextResponse:
        try:
            response = self.client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
                response_format={"type": "json_schema",
                                 "json_schema": {"name": "lines", "strict": True,
                                                 "schema": schema}},
                temperature=0,
                timeout=timeout_s,
            )
        except Exception as exc:
            raise wrap_error(exc) from exc
        return _text_response(response)


def _text_response(response: Any) -> TextResponse:
    import json

    raw = response.model_dump() if hasattr(response, "model_dump") else response
    content = ""
    if isinstance(raw, dict):
        choices = raw.get("choices") or []
        if choices:
            content = ((choices[0].get("message") or {}).get("content") or "")
        usage = raw.get("usage") or {}
    else:
        usage = {}
    data: dict | None
    try:
        parsed = json.loads(content) if content else None
        data = parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        data = None
    return TextResponse(data=data, raw_text=content,
                        input_tokens=int(usage.get("prompt_tokens") or 0),
                        output_tokens=int(usage.get("completion_tokens") or 0))
