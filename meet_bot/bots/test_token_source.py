"""Token sources for the LiveKit bridge (Req 7.1-7.4, 7.6, 7.7, 10.3).

Self mode mints locally (tokens are verified with the real secret). Cygnus mode talks to an
httpx.MockTransport, so no network is used and timeouts are simulated, not waited for.
"""

import asyncio
import json
from unittest import mock

import httpx
import jwt
from django.test import SimpleTestCase
from livekit import api as livekit_api

from bots.livekit_bridge import tokens as tokens_module
from bots.livekit_bridge.token_source import (
    CygnusTokenSource,
    LiveKitCredentials,
    SelfMintedTokenSource,
    TokenError,
)

BOT_ID = "bot_abc123"
LIVEKIT_URL = "wss://lk.example.test"
LIVEKIT_KEY = "lk-key"
LIVEKIT_SECRET = "S" * 40           # long enough that PyJWT doesn't warn
CYGNUS_URL = "https://cygnus.example.test"
CYGNUS_KEY = "cygnus-api-key-DO-NOT-LEAK"
ISSUED_TOKEN = "issued-token-DO-NOT-LEAK"
BODY_MARKER = "BODY-MARKER-DO-NOT-LEAK"
TOKEN_PATH = "/api/v1/chat/voice-assistant/livekit-web-token"


def _run(coro):
    return asyncio.run(coro)


def _verified_claims(token: str) -> dict:
    """Decode AND verify the signature with the LiveKit secret (proves who signed it)."""
    return jwt.decode(token, LIVEKIT_SECRET, algorithms=["HS256"],
                      options={"verify_aud": False})


def _self_source(voice_integration_id: str = "") -> SelfMintedTokenSource:
    return SelfMintedTokenSource(url=LIVEKIT_URL, api_key=LIVEKIT_KEY, api_secret=LIVEKIT_SECRET,
                                 bot_object_id=BOT_ID, voice_integration_id=voice_integration_id)


def _good_body(**overrides) -> dict:
    body = {"url": "wss://cygnus-lk.example.test", "token": ISSUED_TOKEN,
            "room": "cygnus-room-1", "identity": "web-user-9", "debug": BODY_MARKER}
    body.update(overrides)
    return body


class _Recorder:
    """MockTransport handler that records every request and replies with a canned response."""

    def __init__(self, respond):
        self.respond = respond
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)


def _cygnus_source(respond, voice_integration_id: str = "42"):
    recorder = _Recorder(respond)
    source = CygnusTokenSource(api_url=CYGNUS_URL, api_key=CYGNUS_KEY,
                               voice_integration_id=voice_integration_id,
                               transport=httpx.MockTransport(recorder))
    return source, recorder


def _json_response(body, status: int = 200):
    return lambda request: httpx.Response(status, json=body)


class SecretFreeErrorMixin:
    def assert_secret_free(self, error: TokenError) -> None:
        text = str(error)
        for secret in (CYGNUS_KEY, ISSUED_TOKEN, BODY_MARKER, LIVEKIT_SECRET):
            self.assertNotIn(secret, text)


class SelfMintedTokenSourceTests(SecretFreeErrorMixin, SimpleTestCase):
    def test_returns_livekit_url_room_and_identity_for_the_bot(self):
        creds = _run(_self_source().fetch())
        self.assertIsInstance(creds, LiveKitCredentials)
        self.assertEqual(creds.url, LIVEKIT_URL)
        self.assertEqual(creds.room, f"meet-{BOT_ID}")
        self.assertEqual(creds.identity, f"meetbot-{BOT_ID}")

    def test_token_is_signed_and_limited_to_the_room_with_grants_and_one_hour_ttl(self):
        claims = _verified_claims(_run(_self_source().fetch()).token)
        self.assertEqual(claims["iss"], LIVEKIT_KEY)
        self.assertEqual(claims["sub"], f"meetbot-{BOT_ID}")
        video = claims["video"]
        self.assertEqual(video["room"], f"meet-{BOT_ID}")
        for grant in ("roomJoin", "canPublish", "canSubscribe", "canPublishData"):
            self.assertTrue(video.get(grant), grant)
        self.assertEqual(claims["exp"] - claims["nbf"], 3600)

    def test_metadata_carries_voice_integration_id_when_set(self):
        claims = _verified_claims(_run(_self_source(voice_integration_id="42").fetch()).token)
        self.assertEqual(json.loads(claims["metadata"]), {"voice_integration_id": "42"})

    def test_no_metadata_when_voice_integration_id_is_blank(self):
        for blank in ("", "   "):
            with self.subTest(voice_integration_id=repr(blank)):
                claims = _verified_claims(_run(_self_source(blank).fetch()).token)
                self.assertFalse(claims.get("metadata"))

    def test_token_is_hidden_from_credentials_repr(self):
        creds = _run(_self_source().fetch())
        self.assertNotIn(creds.token, repr(creds))

    def test_each_fetch_mints_a_new_token(self):
        real_to_jwt = livekit_api.AccessToken.to_jwt
        with mock.patch.object(livekit_api.AccessToken, "to_jwt", autospec=True,
                               side_effect=real_to_jwt) as spy:
            source = _self_source()
            _run(source.fetch())
            _run(source.fetch())
        self.assertEqual(spy.call_count, 2)

    def test_reserved_identity_raises_token_error(self):
        # meetbot-<id> can only collide with the reserved name if the name changes, so make
        # the bot's derived identity the reserved one to exercise the guard.
        with mock.patch.object(tokens_module, "RESERVED_IDENTITY", f"meetbot-{BOT_ID}"):
            with self.assertRaises(TokenError) as ctx:
                _run(_self_source().fetch())
        self.assertEqual(ctx.exception.kind, "reserved_identity")
        self.assert_secret_free(ctx.exception)


class CygnusTokenSourceTests(SecretFreeErrorMixin, SimpleTestCase):
    def test_sends_one_authorized_post_with_voice_integration_id(self):
        source, recorder = _cygnus_source(_json_response(_good_body()))
        _run(source.fetch())
        self.assertEqual(len(recorder.requests), 1)
        request = recorder.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), CYGNUS_URL + TOKEN_PATH)
        self.assertEqual(request.headers["Authorization"], f"Bearer {CYGNUS_KEY}")
        # All-digit ids are sent as an int, like the smoke test does.
        self.assertEqual(json.loads(request.content), {"voice_integration_id": 42})

    def test_non_numeric_voice_integration_id_is_sent_as_string(self):
        source, recorder = _cygnus_source(_json_response(_good_body()), voice_integration_id="vi-x")
        _run(source.fetch())
        self.assertEqual(json.loads(recorder.requests[0].content), {"voice_integration_id": "vi-x"})

    def test_success_returns_response_fields_unchanged(self):
        body = _good_body()
        source, _ = _cygnus_source(_json_response(body))
        creds = _run(source.fetch())
        self.assertEqual((creds.url, creds.token, creds.room, creds.identity),
                         (body["url"], body["token"], body["room"], body["identity"]))

    def test_each_fetch_sends_a_new_request(self):
        source, recorder = _cygnus_source(_json_response(_good_body()))
        _run(source.fetch())
        _run(source.fetch())
        self.assertEqual(len(recorder.requests), 2)

    def _fetch_error(self, respond) -> TokenError:
        source, _ = _cygnus_source(respond)
        with self.assertRaises(TokenError) as ctx:
            _run(source.fetch())
        self.assert_secret_free(ctx.exception)
        return ctx.exception

    def test_non_2xx_status_is_http_status_with_code(self):
        for status in (401, 404, 500, 503):
            with self.subTest(status=status):
                error = self._fetch_error(
                    lambda request, s=status: httpx.Response(s, text=f"oops {BODY_MARKER}"))
                self.assertEqual(error.kind, "http_status")
                self.assertEqual(error.status, status)
                self.assertIn(str(status), str(error))

    def test_non_json_body_is_invalid_body(self):
        error = self._fetch_error(
            lambda request: httpx.Response(200, text=f"<html>{BODY_MARKER} {ISSUED_TOKEN}</html>"))
        self.assertEqual(error.kind, "invalid_body")
        self.assertEqual(error.status, 200)

    def test_json_that_is_not_an_object_is_invalid_body(self):
        for body in ([BODY_MARKER, ISSUED_TOKEN], f"{BODY_MARKER}", 42, None):
            with self.subTest(body=body):
                error = self._fetch_error(_json_response(body))
                self.assertEqual(error.kind, "invalid_body")
                self.assertEqual(error.status, 200)

    def test_missing_or_empty_field_is_missing_field_naming_it(self):
        for name in ("url", "token", "room", "identity"):
            for case, body in (("missing", {k: v for k, v in _good_body().items() if k != name}),
                               ("empty", _good_body(**{name: ""})),
                               ("not a string", _good_body(**{name: 123}))):
                with self.subTest(field=name, case=case):
                    error = self._fetch_error(_json_response(body))
                    self.assertEqual(error.kind, "missing_field")
                    self.assertEqual(error.detail, name)
                    self.assertIn(name, str(error))
                    self.assertEqual(error.status, 200)

    def test_read_timeout_is_timeout(self):
        def respond(request):
            raise httpx.ReadTimeout("no response", request=request)
        error = self._fetch_error(respond)
        self.assertEqual(error.kind, "timeout")
        self.assertIsNone(error.status)

    def test_connect_error_is_unreachable(self):
        def respond(request):
            raise httpx.ConnectError("connection refused", request=request)
        error = self._fetch_error(respond)
        self.assertEqual(error.kind, "unreachable")
        self.assertIsNone(error.status)

    def test_reserved_identity_from_endpoint_raises_token_error(self):
        error = self._fetch_error(_json_response(_good_body(identity="human_agent")))
        self.assertEqual(error.kind, "reserved_identity")
