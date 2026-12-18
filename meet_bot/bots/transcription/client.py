"""LLM_Client: the only place that retries, limits and logs model calls (design §6; Req 11).

Every provider call goes through `LLMClient.call`, which

- holds at most `max_concurrency` calls in flight per worker process (Req 11.5);
- retries 408/409/429/5xx, timeouts and connection errors up to 5 attempts in total, with
  full-jitter backoff `uniform(0, min(60, 2 * 2**n))`, or the provider's own retry hint
  capped at 300 s (Req 11.2, 11.3);
- fails at once on any other 4xx, and raises `AuthFailed` for 401/403 so the job can stop
  with reason `auth_failed` (Req 11.4);
- writes exactly one log line per call, with every secret redacted (Req 11.6, 16.2);
- estimates the cost from what we sent, so nothing depends on provider usage fields
  (Req 11.7).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .providers.base import ProviderError
from .redact import redact

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 60.0
RETRY_AFTER_CAP_SECONDS = 300.0

T = TypeVar("T")


class AuthFailed(Exception):
    """401/403 from the provider: the whole job stops with reason `auth_failed`."""


@dataclass
class Usage:
    """Running totals for one job, used for the cost cap and the Final_Transcript."""

    audio_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    audio_price_per_minute: float = 0.0
    text_price_in_per_mtok: float = 0.0
    text_price_out_per_mtok: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_audio(self, seconds: float) -> None:
        with self._lock:
            self.audio_seconds += max(0.0, float(seconds))
            self.calls += 1

    def add_tokens(self, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.input_tokens += max(0, int(input_tokens))
            self.output_tokens += max(0, int(output_tokens))
            self.calls += 1

    @property
    def cost(self) -> float:
        """Estimated cost in the provider's currency; 0 prices mean "unknown" (Req 11.7)."""
        audio = self.audio_seconds / 60.0 * self.audio_price_per_minute
        text = (self.input_tokens / 1_000_000 * self.text_price_in_per_mtok
                + self.output_tokens / 1_000_000 * self.text_price_out_per_mtok)
        return round(audio + text, 6)


class LLMClient:
    """Retries, concurrency limit, usage accounting and one log line per call."""

    def __init__(self, timeout_s: float = 120.0, max_concurrency: int = 4,
                 usage: Usage | None = None, secrets: tuple[str, ...] = (),
                 sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None) -> None:
        self.timeout_s = float(timeout_s)
        self._semaphore = threading.BoundedSemaphore(max(1, int(max_concurrency)))
        self.usage = usage or Usage()
        self._secrets = tuple(secret for secret in secrets if secret)
        self._sleep = sleep
        self._rng = rng or random.Random()

    def call(self, work: Callable[[float], T], *, kind: str, model: str,
             meeting: str = "", unit_id: str = "", audio_seconds: float = 0.0) -> T:
        """Run one provider call with retries; `work` gets the per-attempt timeout."""
        started = time.monotonic()
        attempt = 0
        with self._semaphore:
            while True:
                attempt += 1
                try:
                    result = work(self.timeout_s)
                except ProviderError as exc:
                    if exc.auth:
                        self._log(kind, model, meeting, unit_id, audio_seconds, attempt,
                                  started, f"auth: {exc}")
                        raise AuthFailed(redact(str(exc), self._secrets)) from exc
                    if exc.retryable and attempt < MAX_ATTEMPTS:
                        delay = self._delay(attempt, exc.retry_after_s)
                        logger.warning(
                            "llm %s %s attempt %d/%d failed (%s); retrying in %.1fs",
                            kind, model, attempt, MAX_ATTEMPTS,
                            redact(str(exc), self._secrets), delay)
                        self._sleep(delay)
                        continue
                    self._log(kind, model, meeting, unit_id, audio_seconds, attempt,
                              started, str(exc))
                    raise
                self._record(kind, result, audio_seconds)
                self._log(kind, model, meeting, unit_id, audio_seconds, attempt, started,
                          None)
                return result

    def _delay(self, attempt: int, retry_after_s: float | None) -> float:
        if retry_after_s is not None and retry_after_s >= 0:
            return min(float(retry_after_s), RETRY_AFTER_CAP_SECONDS)
        window = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * (2 ** attempt))
        return self._rng.uniform(0, window)

    def _record(self, kind: str, result: Any, audio_seconds: float) -> None:
        if kind == "speech":
            self.usage.add_audio(audio_seconds)
            return
        self.usage.add_tokens(getattr(result, "input_tokens", 0),
                              getattr(result, "output_tokens", 0))

    def _log(self, kind: str, model: str, meeting: str, unit_id: str, audio_seconds: float,
             attempts: int, started: float, error: str | None) -> None:
        """One line per call (Req 11.6). Never logs audio, text or a secret."""
        latency_ms = int((time.monotonic() - started) * 1000)
        message = (f"llm {kind} provider_model={model} meeting={meeting or '-'} "
                   f"unit={unit_id or '-'} audio_s={audio_seconds:.1f} "
                   f"tokens_in={self.usage.input_tokens} tokens_out={self.usage.output_tokens} "
                   f"latency_ms={latency_ms} attempts={attempts} "
                   f"cost_estimate={self.usage.cost:.6f}")
        if error is None:
            logger.info(message)
            return
        logger.warning("%s error=%s", message, redact(error, self._secrets))
