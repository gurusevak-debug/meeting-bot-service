"""Scripted providers for tests and `transcribe_file --fake` (design §6; Req 27.1).

Nothing here reaches the network. A script decides what each call returns, so the pipeline,
the validation rules and the error paths can all be exercised offline.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable, Iterable

from .base import ProviderError, SpeechRequest, SpeechResponse, TextResponse


class FakeSpeechProvider:
    """Answers `transcribe` from a script.

    A script entry may be:
    - a string            -> that text
    - a `SpeechResponse`  -> returned as is
    - an exception        -> raised (use `ProviderError` to exercise the retry paths)
    - a callable          -> called with the request, and its result used as above
    """

    name = "fake"

    def __init__(self, script: Iterable | None = None, default: str = "hello from the fake",
                 languages: tuple[str, ...] = ("en",)) -> None:
        self.script = list(script or [])
        self.default = default
        self.languages = languages
        self.calls: list[SpeechRequest] = []
        self.timeouts: list[float] = []
        self._lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0

    def transcribe(self, request: SpeechRequest, timeout_s: float) -> SpeechResponse:
        with self._lock:
            index = len(self.calls)
            self.calls.append(request)
            self.timeouts.append(timeout_s)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            return self._answer(index, request)
        finally:
            with self._lock:
                self.in_flight -= 1

    def _answer(self, index: int, request: SpeechRequest) -> SpeechResponse:
        entry = self.script[index] if index < len(self.script) else self.default
        if isinstance(entry, Callable) and not isinstance(entry, type):
            entry = entry(request)
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, type) and issubclass(entry, BaseException):
            raise entry("fake failure")
        if isinstance(entry, SpeechResponse):
            return entry
        return SpeechResponse(text=str(entry), languages=self.languages,
                              raw={"text": str(entry)})


class FakeTextProvider:
    """Answers `complete_json` from a script of dicts, callables or exceptions."""

    name = "fake"

    def __init__(self, script: Iterable | None = None,
                 handler: Callable[[str], dict] | None = None) -> None:
        self.script = list(script or [])
        self.handler = handler
        self.calls: list[dict] = []
        self._ids = itertools.count(1)

    def complete_json(self, *, model: str, system: str, user: str, schema: dict,
                      timeout_s: float) -> TextResponse:
        index = len(self.calls)
        self.calls.append({"model": model, "system": system, "user": user,
                           "schema": schema, "timeout_s": timeout_s})
        entry = self.script[index] if index < len(self.script) else None
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, Callable) and not isinstance(entry, type):
            entry = entry(user)
        if entry is None and self.handler is not None:
            entry = self.handler(user)
        if entry is None:
            raise ProviderError("the fake text provider has no answer scripted",
                                status=500, retryable=False)
        if isinstance(entry, TextResponse):
            return entry
        return TextResponse(data=entry, raw_text="", input_tokens=10, output_tokens=10)
