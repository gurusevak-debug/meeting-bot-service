import json
import logging
import httpx
from django.conf import settings
from bots.ai.base import AIResponseProvider

logger = logging.getLogger(__name__)


class CygnusResponseProvider(AIResponseProvider):
    """AI replies from a Cygnus workflow. Cygnus keeps history server-side per session_id,
    so we send only the LATEST message and stream back the reply's text_response chunks."""

    def _stream_reply(self, context: list[dict], session_id: str | None = None):
        message_text = context[-1]["text"] if context else ""
        session = session_id or "meet-bot"
        url = (f"{settings.CYGNUS_BASE_URL.rstrip('/')}"
               f"/api/v1/api-controller/invoke-service/{settings.CYGNUS_WORKFLOW}/")
        payload = {
            "mobile_number": settings.CYGNUS_MOBILE_NUMBER,
            "session_id": session,
            "client_session_id": session,
            "message": {
                "text": message_text,
                "media": [],
                "media_url": [],
                "metadata": {"language": "en", "timezone": "Asia/Calcutta"},
            },
        }
        headers = {
            "Authorization": f"Bearer {settings.CYGNUS_AUTH_TOKEN}",
            "Content-Type": "application/json",
        }
        if settings.CYGNUS_COOKIE:
            headers["Cookie"] = settings.CYGNUS_COOKIE

        with httpx.stream("POST", url, headers=headers, json=payload, timeout=60) as resp:
            if resp.status_code >= 400:
                resp.read()
                logger.warning("Cygnus %s for session %s (token expired/invalid?): %s",
                               resp.status_code, session, resp.text[:200])
                resp.raise_for_status()
                
            for line in resp.iter_lines():        # Cygnus streams one JSON object per line
                line = (line or "").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue                       # ignore any non-JSON keepalive lines
                if "text_response" in obj:
                    yield obj["text_response"]
