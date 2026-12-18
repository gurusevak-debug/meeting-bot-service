"""Secret redaction for anything stored or logged from job errors (Req 6.7, 16.2)."""

from __future__ import annotations

from collections.abc import Iterable

from django.conf import settings

REDACTED = "[REDACTED]"

# Settings whose values must never reach `Job.last_error` or logs.
SECRET_SETTING_NAMES: tuple[str, ...] = (
    "TRANSCRIPT_LLM_API_KEY",
    "WEBHOOK_SIGNING_SECRET",
    "LIVEKIT_API_SECRET",
    "CYGNUS_API_KEY",
)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret in `text`; longest first so overlaps can't leak."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def configured_secrets() -> list[str]:
    """Non-empty values of the secret settings (missing settings count as empty)."""
    values = (getattr(settings, name, "") for name in SECRET_SETTING_NAMES)
    return [value for value in values if isinstance(value, str) and value]
