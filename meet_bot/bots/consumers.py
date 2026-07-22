"""
WebSocket "gateway" consumers for live view (VNC) and talk-in (audio).

Each consumer accepts ONE public websocket connection from a browser, verifies a signed
access token (see bots/signing.py, from P4), then opens a SECOND, purely-internal websocket
connection to the bot's own VNC/audio server (still on 127.0.0.1, started by
ScreenStreamer/AudioInjector in Tasks 7-8) and relays bytes between the two connections.

Nothing about the bot's own servers changes — only WHO connects to them changes.
"""

import logging

from channels.generic.websocket import AsyncWebsocketConsumer
from websockets.asyncio.client import connect as ws_connect

from .models import Bot
from .signing import verify_access_token

logger = logging.getLogger(__name__)


class BaseRelayConsumer(AsyncWebsocketConsumer):
    """
    Shared relay logic for both live-view and talk-in.

    Subclasses only need to say WHICH settings key holds the internal port to connect to
    (e.g. bot.settings["live"]["ws_port"] vs bot.settings["talk"]["ws_port"]).
    """

    settings_key: str = ""   # set by subclasses: "live" or "talk"

    async def connect(self):
        self.bot_object_id = self.scope["url_route"]["kwargs"]["object_id"]
        token = self._get_token_from_query_string()

        bot = await self._get_bot(self.bot_object_id)
        if bot is None or not verify_access_token(token, self.bot_object_id):
            # Reject BEFORE accepting the connection — the browser sees a failed handshake,
            # never gets to send/receive anything. This is the websocket equivalent of a 403.
            await self.close(code=4403)
            return

        internal_port = self._get_internal_port(bot)
        if internal_port is None:
            await self.close(code=4404)   # no live/talk session running right now
            return

        # Open the SECOND, internal connection to the bot's own server BEFORE accepting the
        # browser. If it's unreachable (bot ended, not admitted yet, or crashed) we close
        # cleanly with a clear code + log, instead of accepting first and then dropping with a
        # cryptic unhandled ConnectionRefusedError — which looks like "connected then instantly
        # disconnected" in the browser (the exact symptom we were debugging).
        #
        # IMPORTANT: websockify (used by ScreenStreamer for the "live" pipeline) only speaks
        # websocket on the path "/websockify" — connecting to the bare root silently proxies
        # exactly one message and then stalls. AudioInjector's plain `websockets` server for
        # "talk" ignores the path, so using "/websockify" unconditionally here is safe for both.
        try:
            self._upstream = await ws_connect(f"ws://127.0.0.1:{internal_port}/websockify")
        except Exception as exc:
            logger.warning(
                "Bot %s: could not reach its internal '%s' server on port %s (%s). "
                "The bot may have ended, not been admitted yet, or failed to start.",
                self.bot_object_id, self.settings_key, internal_port, exc,
            )
            await self.close(code=4502)   # 'bad gateway' — upstream not reachable
            return

        # Echo noVNC's requested "binary" subprotocol; without this, Chrome fails the
        # handshake ("Sent non-empty 'Sec-WebSocket-Protocol' header but no response was
        # received") and closes with 1006 before any frame. Talk-in requests no subprotocol.
        if "binary" in self.scope.get("subprotocols", []):
            await self.accept(subprotocol="binary")
        else:
            await self.accept()
        self._relay_task = self._start_relay_from_upstream()

    async def disconnect(self, close_code):
        upstream = getattr(self, "_upstream", None)
        if upstream is not None:
            await upstream.close()

    async def receive(self, text_data=None, bytes_data=None):
        # Browser -> us -> bot's internal server.
        upstream = getattr(self, "_upstream", None)
        if upstream is None:
            return
        if bytes_data is not None:
            await upstream.send(bytes_data)
        elif text_data is not None:
            await upstream.send(text_data)

    def _start_relay_from_upstream(self):
        import asyncio
        return asyncio.ensure_future(self._pump_upstream_to_browser())

    async def _pump_upstream_to_browser(self):
        # Bot's internal server -> us -> browser.
        try:
            async for message in self._upstream:
                if isinstance(message, bytes):
                    await self.send(bytes_data=message)
                else:
                    await self.send(text_data=message)
        except Exception as exc:
            logger.info("Upstream relay ended for bot %s: %s", self.bot_object_id, exc)
        finally:
            await self.close()

    def _get_token_from_query_string(self) -> str:
        query_string = self.scope.get("query_string", b"").decode()
        for pair in query_string.split("&"):
            if pair.startswith("token="):
                return pair[len("token="):]
        return ""

    async def _get_bot(self, object_id: str) -> Bot | None:
        from channels.db import database_sync_to_async
        get = database_sync_to_async(self._get_bot_sync)
        return await get(object_id)

    def _get_bot_sync(self, object_id: str) -> Bot | None:
        return Bot.objects.filter(object_id=object_id).select_related("meeting").first()

    def _get_internal_port(self, bot: Bot) -> int | None:
        session = (bot.settings or {}).get(self.settings_key)
        if not session:
            return None
        return session.get("ws_port")


class LiveViewConsumer(BaseRelayConsumer):
    """Relays the noVNC websocket (screen view) for one bot."""

    settings_key = "live"


class TalkConsumer(BaseRelayConsumer):
    """Relays the audio-in websocket (talk-in) for one bot."""

    settings_key = "talk"