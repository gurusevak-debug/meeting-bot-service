"""LiveKit participant tokens minted locally (no Django).

The bot uses the SAME LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET as the Cygnus
worker; the worker auto-dispatches into every new room of that project (Cygnus doc §1.2).

SECURITY: the secret and the minted token must never be logged. livekit_host() gives a
log-safe host[:port] for a URL.
"""

from __future__ import annotations

import json
from datetime import timedelta
from urllib.parse import urlparse

from livekit import api

TOKEN_TTL = timedelta(hours=1)
# The Cygnus worker treats this identity as a live human agent (Cygnus doc §9.8). Never use it.
RESERVED_IDENTITY = "human_agent"
URL_SCHEMES = ("ws", "wss", "http", "https")


def livekit_host(url: str) -> str:
    """host[:port] only, so a URL with embedded credentials or a path is never echoed."""
    parsed = urlparse(url)
    if not parsed.hostname:
        return "?"
    return parsed.hostname + (f":{parsed.port}" if parsed.port else "")


def url_problem(url: str) -> str | None:
    """Why `url` is not a usable LiveKit URL, or None if it is."""
    if not url:
        return "LIVEKIT_URL is empty"
    if urlparse(url).scheme not in URL_SCHEMES or not urlparse(url).hostname:
        return "LIVEKIT_URL must look like wss://host (ws://, wss://, http:// or https://)"
    return None


def mint_token(*, api_key: str, api_secret: str, room: str, identity: str,
               voice_integration_id: str = "", ttl: timedelta = TOKEN_TTL) -> str:
    """A participant JWT for `room`. Adds voice_integration_id metadata only when set."""
    if identity == RESERVED_IDENTITY:
        raise ValueError(f"identity {RESERVED_IDENTITY!r} is reserved by the Cygnus worker")
    grants = api.VideoGrants(room_join=True, room=room, can_publish=True, can_subscribe=True,
                             can_publish_data=True, can_update_own_metadata=True)
    token = (api.AccessToken(api_key, api_secret)
             .with_identity(identity).with_grants(grants).with_ttl(ttl))
    if voice_integration_id:
        # Same metadata shape Cygnus's own token endpoint uses (Cygnus doc §2.2).
        token = token.with_metadata(json.dumps({"voice_integration_id": voice_integration_id}))
    return token.to_jwt()
