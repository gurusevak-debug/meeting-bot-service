"""Where the LiveKit bridge gets its room credentials (no Django).

Two sources, chosen by TOKEN_MODE:
- `self`: mint a participant token locally with LIVEKIT_API_KEY/SECRET for room
  `meet-<bot id>` (the same room for every session of that bot).
- `cygnus`: ask the Cygnus backend's web-token endpoint, so the bot host needs no LiveKit
  secret. Ported from scripts/livekit_smoketest/tokens.py::fetch_cygnus_token, raising
  TokenError instead of SystemExit.

Both sources produce fresh credentials on every fetch() and cache nothing (Req 7.6).

SECURITY: TokenError text names only the failure kind, an HTTP status and (for
missing_field) a field name. It never contains the API key, a token or a response body.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from . import tokens

if TYPE_CHECKING:  # config.py imports Django settings; keep this module Django-free.
    from .config import BridgeConfig

TOKEN_ERROR_KINDS = ("http_status", "invalid_body", "missing_field", "unreachable",
                     "timeout", "reserved_identity")
CREDENTIAL_FIELDS = ("url", "token", "room", "identity")


@dataclass(frozen=True)
class LiveKitCredentials:
    url: str
    token: str = field(repr=False)        # never printed
    room: str
    identity: str


class TokenError(Exception):
    """Credential failure. The message names the failure kind and never contains secrets or bodies."""

    def __init__(self, kind: str, status: int | None = None, detail: str = "") -> None:
        self.kind = kind
        self.status = status
        self.detail = detail
        super().__init__(_describe(kind, status, detail))


def _describe(kind: str, status: int | None, detail: str) -> str:
    """Log-safe message: only the kind, status code and a field name ever appear."""
    if kind == "http_status":
        return f"token endpoint returned HTTP {status}"
    if kind == "invalid_body":
        return f"token endpoint returned a body that is not a JSON object (HTTP {status})"
    if kind == "missing_field":
        return f"token response field {detail!r} is missing or not a non-empty string"
    if kind == "unreachable":
        return "token endpoint is unreachable"
    if kind == "timeout":
        return "token endpoint did not respond in time"
    if kind == "reserved_identity":
        return (f"identity {tokens.RESERVED_IDENTITY!r} is reserved by the Cygnus agent; "
                "refusing to connect with it")
    return f"token error: {kind}"


class TokenSource(Protocol):
    async def fetch(self) -> LiveKitCredentials: ...


class SelfMintedTokenSource:
    """Mints a 1 h token for room meet-<id> / identity meetbot-<id> on every fetch."""

    def __init__(self, *, url: str, api_key: str, api_secret: str,
                 bot_object_id: str, voice_integration_id: str = "") -> None:
        self._url = url
        self._api_key = api_key
        self._api_secret = api_secret
        self._room = f"meet-{bot_object_id}"
        self._identity = f"meetbot-{bot_object_id}"
        self._voice_integration_id = voice_integration_id.strip()

    async def fetch(self) -> LiveKitCredentials:
        try:
            token = tokens.mint_token(api_key=self._api_key, api_secret=self._api_secret,
                                      room=self._room, identity=self._identity,
                                      voice_integration_id=self._voice_integration_id)
        except ValueError:
            # mint_token's only ValueError is the reserved-identity guard.
            raise TokenError("reserved_identity") from None
        return LiveKitCredentials(url=self._url, token=token, room=self._room,
                                  identity=self._identity)


class CygnusTokenSource:
    """Asks the Cygnus backend for a web token; one POST per fetch."""

    PATH = "/api/v1/chat/voice-assistant/livekit-web-token"
    TIMEOUT_SECONDS = 20.0

    def __init__(self, *, api_url: str, api_key: str, voice_integration_id: str,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._endpoint = api_url.rstrip("/") + self.PATH
        self._api_key = api_key
        vi = voice_integration_id.strip()
        # Cygnus expects an int id; the smoke test sends all-digit ids as int too.
        self._voice_integration_id: int | str = int(vi) if vi.isdigit() else vi
        self._transport = transport   # test seam (httpx.MockTransport)

    async def fetch(self) -> LiveKitCredentials:
        response = await self._post()
        if not 200 <= response.status_code < 300:
            raise TokenError("http_status", status=response.status_code)
        body = _json_object(response)
        for name in CREDENTIAL_FIELDS:
            value = body.get(name)
            if not isinstance(value, str) or not value:
                raise TokenError("missing_field", status=response.status_code, detail=name)
        if body["identity"] == tokens.RESERVED_IDENTITY:
            raise TokenError("reserved_identity", status=response.status_code)
        return LiveKitCredentials(url=body["url"], token=body["token"], room=body["room"],
                                  identity=body["identity"])

    async def _post(self) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.TIMEOUT_SECONDS),
                                         transport=self._transport) as client:
                # wait_for bounds the whole request (Req 7.4: complete response within 20 s);
                # httpx.Timeout alone is per phase.
                return await asyncio.wait_for(
                    client.post(self._endpoint,
                                json={"voice_integration_id": self._voice_integration_id},
                                headers={"Authorization": f"Bearer {self._api_key}"}),
                    timeout=self.TIMEOUT_SECONDS)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise TokenError("timeout") from None
        except httpx.TransportError:
            raise TokenError("unreachable") from None


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:   # JSONDecodeError and UnicodeDecodeError are both ValueErrors
        raise TokenError("invalid_body", status=response.status_code) from None
    if not isinstance(body, dict):
        raise TokenError("invalid_body", status=response.status_code)
    return body


def token_source_for(config: BridgeConfig, bot_object_id: str) -> TokenSource:
    """The token source for config.token_mode (assumes config.problems() is empty)."""
    if config.token_mode == "cygnus":
        return CygnusTokenSource(api_url=config.cygnus_api_url, api_key=config.cygnus_api_key,
                                 voice_integration_id=config.voice_integration_id)
    return SelfMintedTokenSource(url=config.url, api_key=config.api_key,
                                 api_secret=config.api_secret, bot_object_id=bot_object_id,
                                 voice_integration_id=config.voice_integration_id)


__all__ = ["CygnusTokenSource", "LiveKitCredentials", "SelfMintedTokenSource", "TokenError",
           "TokenSource", "token_source_for"]
