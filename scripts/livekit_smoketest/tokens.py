"""Token sources for the smoke tests: Cygnus's token endpoint, or a self-minted LiveKit token.

TOKEN_MODE=cygnus  POST {CYGNUS_API_URL}/api/v1/chat/voice-assistant/livekit-web-token
                   (needs a VoiceIntegration row + company API key on the Cygnus side).
TOKEN_MODE=self    Mint a token locally with livekit-api, using the SAME LIVEKIT_URL /
                   LIVEKIT_API_KEY / LIVEKIT_API_SECRET as the Cygnus worker. The worker
                   auto-dispatches into every new room of that project (Cygnus doc §1.2).

SECURITY: secrets are read from env only, never from CLI args, and are never logged. The
token itself is never logged. Only room, identity and the LiveKit host are printed.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets

import httpx

import _repo_path  # noqa: F401  (makes bots.livekit_bridge importable)
from bots.livekit_bridge.tokens import (  # shared with the bot (no Django)
    RESERVED_IDENTITY, livekit_host, mint_token, url_problem,
)

logger = logging.getLogger("smoketest")

TOKEN_PATH = "/api/v1/chat/voice-assistant/livekit-web-token"
TOKEN_MODES = ("cygnus", "self")
_REQUIRED = {
    "cygnus": ("CYGNUS_API_URL", "CYGNUS_API_KEY", "VOICE_INTEGRATION_ID"),
    "self": ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
}


def missing_config(args: argparse.Namespace) -> list[str]:
    """Names of required settings that are empty for the selected token mode."""
    values = {
        "CYGNUS_API_URL": args.api_url,
        "VOICE_INTEGRATION_ID": args.voice_integration_id,
    }
    return [name for name in _REQUIRED[args.token_mode]
            if not (values[name] if name in values else os.getenv(name, ""))]


async def fetch_cygnus_token(api_url: str, voice_integration_id: str) -> dict:
    """Ask Cygnus for a web token. Logs status/room/identity/host only."""
    url = api_url.rstrip("/") + TOKEN_PATH
    vi: int | str = int(voice_integration_id) if voice_integration_id.isdigit() else voice_integration_id
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(url, json={"voice_integration_id": vi},
                                 headers={"Authorization": f"Bearer {os.environ['CYGNUS_API_KEY']}"})
    logger.info("Token endpoint %s -> HTTP %s", url, resp.status_code)
    if resp.status_code >= 400:
        raise SystemExit(f"Token request failed: HTTP {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    for key in ("url", "token", "room", "identity"):
        if not body.get(key):
            raise SystemExit(f"Token response missing '{key}' (keys: {sorted(body)})")
    return body


def mint_self_token(voice_integration_id: str) -> dict:
    """Mint a 1 h participant token for a fresh room in the worker's LiveKit project."""
    url = os.environ["LIVEKIT_URL"]
    problem = url_problem(url)
    if problem:
        raise SystemExit(problem)
    identity = f"meetbot-{secrets.token_hex(4)}"
    room = f"meet-smoke-{secrets.token_hex(5)}"
    assert identity != RESERVED_IDENTITY
    token = mint_token(api_key=os.environ["LIVEKIT_API_KEY"],
                       api_secret=os.environ["LIVEKIT_API_SECRET"],
                       room=room, identity=identity, voice_integration_id=voice_integration_id)
    if voice_integration_id:
        logger.info("Participant metadata: voice_integration_id=%s", voice_integration_id)
    else:
        logger.info("Participant metadata: none (worker falls back to its own VOICE_INTEGRATION_ID)")
    return {"url": url, "token": token, "room": room, "identity": identity}


async def get_credentials(args: argparse.Namespace) -> dict:
    """Return {url, token, room, identity} for the selected token mode."""
    if args.token_mode == "cygnus":
        creds = await fetch_cygnus_token(args.api_url, args.voice_integration_id)
    else:
        creds = mint_self_token(args.voice_integration_id)
    logger.info("token_mode=%s room=%s identity=%s livekit_host=%s",
                args.token_mode, creds["room"], creds["identity"], livekit_host(creds["url"]))
    return creds
