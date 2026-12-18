"""Speech/text providers and the LLM_Client (spec tasks 6.1, 6.2; Req 9, 11, 16.2).

The OpenAI provider is driven through the real SDK on an `httpx.MockTransport`, so the
request shape (multipart fields, `response_format`, `keywords`, `languages`, never
`language`) and the error mapping are checked against the SDK we ship, with no network.

The LLM_Client is driven with a scripted fake provider, a patched sleep and a seeded
`random.Random`, so retries, backoff, the concurrency limit, the cost estimate and the one
log line per call are all deterministic.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from email.parser import BytesParser

import httpx
from django.test import SimpleTestCase

from bots.transcription.client import (
    BACKOFF_CAP_SECONDS,
    MAX_ATTEMPTS,
    RETRY_AFTER_CAP_SECONDS,
    AuthFailed,
    LLMClient,
    Usage,
)
from bots.transcription.providers.base import ProviderError, SpeechRequest, SpeechResponse
from bots.transcription.providers.fake import FakeSpeechProvider, FakeTextProvider
from bots.transcription.providers.openai_provider import (
    OpenAISpeechProvider,
    OpenAITextProvider,
)

SENTINEL_KEY = "sk-sentinel-must-never-be-logged"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 20 + b"data" + b"\x00" * 16


def speech_request(**kwargs) -> SpeechRequest:
    defaults = dict(audio=WAV, filename="unit.wav", model="gpt-transcribe",
                    prompt="Part of a meeting", keywords=("Asha", "Bikram"),
                    languages=("hi", "en"), clip_seconds=12.0)
    defaults.update(kwargs)
    return SpeechRequest(**defaults)


class RecordingTransport:
    """httpx.MockTransport wrapper that keeps every request and replies from a script."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        request.read()
        index = min(len(self.requests) - 1, len(self.responses) - 1)
        entry = self.responses[index]
        if isinstance(entry, Exception):
            raise entry
        return entry

    # ---- helpers on the last request --------------------------------------------------
    def multipart_fields(self) -> dict[str, list[str]]:
        request = self.requests[-1]
        content_type = request.headers["content-type"]
        raw = b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + request.content
        message = BytesParser().parsebytes(raw)
        fields: dict[str, list[str]] = {}
        for part in message.get_payload():
            name = part.get_param("name", header="content-disposition")
            if part.get_filename():
                fields.setdefault(name, []).append("<file>")
                continue
            fields.setdefault(name, []).append(
                part.get_payload(decode=True).decode("utf-8", "replace"))
        return fields


def ok_json(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def sdk_client(transport: RecordingTransport, timeout_s: float = 30.0):
    from openai import OpenAI

    return OpenAI(api_key=SENTINEL_KEY, max_retries=0, timeout=timeout_s,
                  http_client=httpx.Client(transport=transport.transport))


class OpenAISpeechRequestTests(SimpleTestCase):
    """Req 9.1-9.5: what exactly goes out on the wire."""

    def provider(self, responses) -> tuple[OpenAISpeechProvider, RecordingTransport]:
        transport = RecordingTransport(responses)
        return (OpenAISpeechProvider(SENTINEL_KEY, client=sdk_client(transport)), transport)

    def test_the_request_is_multipart_with_the_documented_fields(self):
        provider, transport = self.provider([ok_json({"text": "hello", "languages": ["en"]})])
        response = provider.transcribe(speech_request(), timeout_s=30.0)
        self.assertEqual(response.text, "hello")
        self.assertEqual(response.languages, ("en",))
        fields = transport.multipart_fields()
        self.assertEqual(fields["model"], ["gpt-transcribe"])
        self.assertEqual(fields["response_format"], ["json"])
        self.assertEqual(fields["prompt"], ["Part of a meeting"])
        self.assertEqual(fields["keywords[]"], ["Asha", "Bikram"])
        self.assertEqual(fields["languages[]"], ["hi", "en"])
        self.assertEqual(fields["file"], ["<file>"])
        self.assertNotIn("language", fields)          # Req 9.5: never the legacy field
        self.assertNotIn("language[]", fields)
        self.assertIn("multipart/form-data", transport.requests[-1].headers["content-type"])

    def test_empty_prompt_keywords_and_languages_are_omitted(self):
        provider, transport = self.provider([ok_json({"text": "hi"})])
        provider.transcribe(speech_request(prompt="", keywords=(), languages=()),
                            timeout_s=30.0)
        fields = transport.multipart_fields()
        for name in ("prompt", "keywords[]", "languages[]", "language"):
            self.assertNotIn(name, fields, fields)

    def test_a_string_languages_field_is_accepted(self):
        provider, _ = self.provider([ok_json({"text": "namaste", "languages": "hi"})])
        self.assertEqual(provider.transcribe(speech_request(), 30.0).languages, ("hi",))

    def test_language_objects_are_read_from_their_code(self):
        provider, _ = self.provider([ok_json({"text": "hi", "languages": [
            {"code": "hi"}, {"code": "en"}]})])
        self.assertEqual(provider.transcribe(speech_request(), 30.0).languages, ("hi", "en"))

    def test_a_response_without_text_gives_none(self):
        provider, _ = self.provider([ok_json({"duration": 1.0})])
        response = provider.transcribe(speech_request(), 30.0)
        self.assertIsNone(response.text)

    def test_the_sdk_does_not_retry_itself(self):
        provider, transport = self.provider([httpx.Response(500, json={"error": "boom"})])
        with self.assertRaises(ProviderError):
            provider.transcribe(speech_request(), 30.0)
        self.assertEqual(len(transport.requests), 1)


class OpenAIErrorMappingTests(SimpleTestCase):
    """Req 11.2-11.4: statuses become retryable / auth / final."""

    def provider(self, response):
        transport = RecordingTransport([response])
        return OpenAISpeechProvider(SENTINEL_KEY, client=sdk_client(transport)), transport

    def error_for(self, response) -> ProviderError:
        provider, _ = self.provider(response)
        with self.assertRaises(ProviderError) as caught:
            provider.transcribe(speech_request(), 30.0)
        return caught.exception

    def test_retryable_statuses(self):
        for status in (408, 409, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                error = self.error_for(httpx.Response(status, json={"error": "x"}))
                self.assertTrue(error.retryable)
                self.assertEqual(error.status, status)

    def test_other_4xx_is_not_retryable(self):
        for status in (400, 404, 422):
            with self.subTest(status=status):
                error = self.error_for(httpx.Response(status, json={"error": "x"}))
                self.assertFalse(error.retryable)
                self.assertFalse(error.auth)

    def test_401_and_403_are_auth_failures(self):
        for status in (401, 403):
            with self.subTest(status=status):
                error = self.error_for(httpx.Response(status, json={"error": "x"}))
                self.assertTrue(error.auth)

    def test_a_retry_after_header_is_passed_through(self):
        error = self.error_for(httpx.Response(429, json={"error": "slow down"},
                                              headers={"retry-after": "7"}))
        self.assertEqual(error.retry_after_s, 7.0)

    def test_timeouts_and_connection_errors_are_retryable(self):
        for exc in (httpx.ConnectTimeout("too slow"), httpx.ConnectError("no route")):
            with self.subTest(exc=type(exc).__name__):
                provider, _ = self.provider(exc)
                with self.assertRaises(ProviderError) as caught:
                    provider.transcribe(speech_request(), 30.0)
                self.assertTrue(caught.exception.retryable)


class OpenAITextProviderTests(SimpleTestCase):
    def test_json_schema_output_is_parsed_with_its_token_usage(self):
        payload = {"choices": [{"message": {"content": json.dumps({"lines": [
            {"id": 1, "text": "kaise ho"}]})}}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 7}}
        transport = RecordingTransport([ok_json(payload)])
        provider = OpenAITextProvider(SENTINEL_KEY, client=sdk_client(transport))
        response = provider.complete_json(model="gpt-text", system="s", user="u",
                                          schema={"type": "object"}, timeout_s=30.0)
        self.assertEqual(response.data, {"lines": [{"id": 1, "text": "kaise ho"}]})
        self.assertEqual((response.input_tokens, response.output_tokens), (42, 7))
        sent = json.loads(transport.requests[-1].content)
        self.assertEqual(sent["temperature"], 0)
        self.assertEqual(sent["response_format"]["type"], "json_schema")

    def test_unparseable_content_gives_no_data(self):
        payload = {"choices": [{"message": {"content": "not json"}}], "usage": {}}
        transport = RecordingTransport([ok_json(payload)])
        provider = OpenAITextProvider(SENTINEL_KEY, client=sdk_client(transport))
        response = provider.complete_json(model="m", system="s", user="u", schema={},
                                          timeout_s=5.0)
        self.assertIsNone(response.data)
        self.assertEqual(response.raw_text, "not json")


class LLMClientRetryTests(SimpleTestCase):
    """Req 11.1-11.5: timeout, retries, backoff, the retry hint and the limit."""

    def setUp(self):
        self.slept: list[float] = []

    def make_client(self, **kwargs) -> LLMClient:
        defaults = dict(timeout_s=120.0, max_concurrency=4, secrets=(SENTINEL_KEY,),
                        sleep=self.slept.append, rng=random.Random(7))
        defaults.update(kwargs)
        return LLMClient(**defaults)

    def run_provider(self, provider: FakeSpeechProvider, client: LLMClient | None = None,
                     **call_kwargs):
        client = client or self.make_client()
        return client.call(lambda timeout: provider.transcribe(speech_request(), timeout),
                           kind="speech", model="gpt-transcribe", meeting="mtg_1",
                           unit_id="u1", audio_seconds=12.0, **call_kwargs)

    def test_the_per_attempt_timeout_comes_from_the_settings(self):
        provider = FakeSpeechProvider(["done"])
        self.run_provider(provider, self.make_client(timeout_s=33.0))
        self.assertEqual(provider.timeouts, [33.0])

    def test_a_retryable_error_is_retried_up_to_five_attempts(self):
        error = ProviderError("429", status=429, retryable=True)
        provider = FakeSpeechProvider([error] * 10)
        with self.assertRaises(ProviderError):
            self.run_provider(provider)
        self.assertEqual(len(provider.calls), MAX_ATTEMPTS)
        self.assertEqual(len(self.slept), MAX_ATTEMPTS - 1)

    def test_backoff_uses_full_jitter_under_the_cap(self):
        provider = FakeSpeechProvider([ProviderError("500", status=500, retryable=True)] * 10)
        with self.assertRaises(ProviderError):
            self.run_provider(provider)
        for index, delay in enumerate(self.slept, start=1):
            window = min(BACKOFF_CAP_SECONDS, 2.0 * (2 ** index))
            self.assertGreaterEqual(delay, 0.0)
            self.assertLessEqual(delay, window)

    def test_a_retry_hint_is_honoured_and_capped(self):
        provider = FakeSpeechProvider([
            ProviderError("429", status=429, retryable=True, retry_after_s=9.0),
            ProviderError("429", status=429, retryable=True, retry_after_s=9000.0),
            "finally"])
        self.assertEqual(self.run_provider(provider).text, "finally")
        self.assertEqual(self.slept, [9.0, RETRY_AFTER_CAP_SECONDS])

    def test_a_non_retryable_error_is_raised_at_once(self):
        provider = FakeSpeechProvider([ProviderError("400", status=400)])
        with self.assertRaises(ProviderError):
            self.run_provider(provider)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(self.slept, [])

    def test_an_auth_error_raises_auth_failed(self):
        provider = FakeSpeechProvider([ProviderError("401", status=401, auth=True)])
        with self.assertRaises(AuthFailed):
            self.run_provider(provider)
        self.assertEqual(len(provider.calls), 1)

    def test_the_concurrency_limit_is_respected(self):
        gate = threading.Event()

        def slow(request):
            gate.wait(2.0)
            return "ok"

        provider = FakeSpeechProvider([slow] * 8)
        client = self.make_client(max_concurrency=2)
        threads = [threading.Thread(target=self.run_provider, args=(provider, client))
                   for _ in range(6)]
        for thread in threads:
            thread.start()
        time.sleep(0.2)
        in_flight = provider.max_in_flight
        gate.set()
        for thread in threads:
            thread.join(5)
        self.assertLessEqual(in_flight, 2, provider.max_in_flight)
        self.assertEqual(len(provider.calls), 6)


class LLMClientLogAndCostTests(SimpleTestCase):
    """Req 11.6, 11.7, 16.2: one redacted log line per call, cost from what we sent."""

    def make_client(self, **kwargs) -> LLMClient:
        defaults = dict(secrets=(SENTINEL_KEY,), sleep=lambda _s: None,
                        rng=random.Random(1))
        defaults.update(kwargs)
        return LLMClient(**defaults)

    def test_one_log_line_per_call(self):
        provider = FakeSpeechProvider(["one", "two"])
        client = self.make_client()
        with self.assertLogs("bots.transcription.client", logging.INFO) as logs:
            for index in range(2):
                client.call(lambda timeout: provider.transcribe(speech_request(), timeout),
                            kind="speech", model="gpt-transcribe", meeting="mtg_1",
                            unit_id=f"u{index}", audio_seconds=10.0)
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("provider_model=gpt-transcribe", lines[0])
        self.assertIn("meeting=mtg_1", lines[0])
        self.assertIn("unit=u0", lines[0])
        self.assertIn("audio_s=10.0", lines[0])
        self.assertIn("attempts=1", lines[0])
        self.assertIn("cost_estimate=", lines[0])

    def test_a_secret_in_an_error_is_redacted(self):
        provider = FakeSpeechProvider([
            ProviderError(f"HTTP 400: bad key {SENTINEL_KEY}", status=400)])
        client = self.make_client()
        with self.assertLogs("bots.transcription.client", logging.WARNING) as logs:
            with self.assertRaises(ProviderError):
                client.call(lambda timeout: provider.transcribe(speech_request(), timeout),
                            kind="speech", model="m", meeting="mtg_1", unit_id="u1")
        for record in logs.records:
            self.assertNotIn(SENTINEL_KEY, record.getMessage())
            self.assertIn("[REDACTED]", record.getMessage())

    def test_an_auth_failure_message_is_redacted(self):
        provider = FakeSpeechProvider([
            ProviderError(f"HTTP 401: {SENTINEL_KEY}", status=401, auth=True)])
        client = self.make_client()
        with self.assertLogs("bots.transcription.client", logging.WARNING):
            with self.assertRaises(AuthFailed) as caught:
                client.call(lambda timeout: provider.transcribe(speech_request(), timeout),
                            kind="speech", model="m")
        self.assertNotIn(SENTINEL_KEY, str(caught.exception))

    def test_audio_cost_comes_from_the_clip_seconds(self):
        usage = Usage(audio_price_per_minute=0.6)
        client = self.make_client(usage=usage)
        provider = FakeSpeechProvider(["a", "b"])
        for _ in range(2):
            client.call(lambda timeout: provider.transcribe(speech_request(), timeout),
                        kind="speech", model="m", audio_seconds=30.0)
        self.assertEqual(usage.audio_seconds, 60.0)
        self.assertAlmostEqual(usage.cost, 0.6, places=6)

    def test_text_cost_comes_from_the_tokens(self):
        usage = Usage(text_price_in_per_mtok=2.0, text_price_out_per_mtok=8.0)
        client = self.make_client(usage=usage)
        provider = FakeTextProvider([{"lines": []}])
        client.call(lambda timeout: provider.complete_json(
            model="m", system="s", user="u", schema={}, timeout_s=timeout),
            kind="text", model="m")
        self.assertEqual((usage.input_tokens, usage.output_tokens), (10, 10))
        self.assertAlmostEqual(usage.cost, 10 / 1e6 * 2.0 + 10 / 1e6 * 8.0, places=9)

    def test_unknown_prices_give_a_zero_estimate(self):
        usage = Usage()
        usage.add_audio(120.0)
        self.assertEqual(usage.cost, 0.0)


class FakeProviderTests(SimpleTestCase):
    """The fake itself: a scripted answer, an exception, a callable and the default."""

    def test_script_entries(self):
        provider = FakeSpeechProvider(["first", SpeechResponse("second", ("hi",)),
                                       lambda request: f"len={request.clip_seconds:.0f}"])
        self.assertEqual(provider.transcribe(speech_request(), 1.0).text, "first")
        self.assertEqual(provider.transcribe(speech_request(), 1.0).languages, ("hi",))
        self.assertEqual(provider.transcribe(speech_request(), 1.0).text, "len=12")
        self.assertEqual(provider.transcribe(speech_request(), 1.0).text,
                         "hello from the fake")
