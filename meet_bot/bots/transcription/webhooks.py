"""Outbound transcript webhooks (design §7; Req 23). SSRF-guarded, signed, never chatty.

Two guards, at two different times (Req 23.4):

- `validate_url(url)` at **join time** - https only, and the host must resolve to a public
  address (unless it is in `WEBHOOK_ALLOWED_HOSTS`);
- the same check again at **delivery time**, and the request then goes to *that* address
  with the original Host header and SNI, so a DNS rebinding between the two moments cannot
  reach a private service.

The body never contains transcript text (Req 23.2): it carries ids, status and API URLs.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone

from bots.models import FinalTranscript, Job, Meeting, Translation, WebhookDelivery

from . import jobs
from .jobs import JobContext, PermanentJobError, RetryableJobError
from .redact import configured_secrets, redact

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
SIGNATURE_VERSION = "v1"
EVENT_TRANSCRIPT = "transcript.{status}"
EVENT_TRANSLATION = "translation.{status}"


class WebhookUrlError(ValueError):
    """The callback URL may not be used; the message names the reason, never a secret."""


@dataclass(frozen=True)
class Target:
    """A validated callback URL and the address it resolved to."""

    url: str
    host: str
    port: int
    address: str
    family: int


def signing_secret() -> str:
    return str(getattr(settings, "WEBHOOK_SIGNING_SECRET", "") or "")


def allowed_hosts() -> set[str]:
    return {str(host).strip().lower()
            for host in (getattr(settings, "WEBHOOK_ALLOWED_HOSTS", ()) or ()) if host}


def _bad_address(address: str) -> bool:
    """Reject anything that is not a public unicast address (IPv4 and IPv6)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified)


def _resolve(host: str, port: int):
    return socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


def validate_url(url: str) -> Target:
    """https + a public address, or `WebhookUrlError` (Req 23.4)."""
    if not signing_secret():
        raise WebhookUrlError("WEBHOOK_SIGNING_SECRET is not set")
    parts = urlsplit(url or "")
    if parts.scheme != "https":
        raise WebhookUrlError("only https callback URLs are accepted")
    host = (parts.hostname or "").lower()
    if not host:
        raise WebhookUrlError("the callback URL has no host")
    port = parts.port or 443
    if host in allowed_hosts():
        return Target(url=url, host=host, port=port, address=host,
                      family=socket.AF_UNSPEC)
    try:
        infos = _resolve(host, port)
    except OSError as exc:
        raise WebhookUrlError(f"the callback host could not be resolved: "
                              f"{type(exc).__name__}") from exc
    if not infos:
        raise WebhookUrlError("the callback host could not be resolved")
    for family, _type, _proto, _canon, sockaddr in infos:
        address = sockaddr[0]
        if _bad_address(address):
            raise WebhookUrlError("the callback host resolves to a non-public address")
    family, _type, _proto, _canon, sockaddr = infos[0]
    return Target(url=url, host=host, port=port, address=sockaddr[0], family=family)


# ---- events -----------------------------------------------------------------------------
def callback_urls(meeting: Meeting) -> list[str]:
    options = meeting.options or {}
    urls = options.get("callback_urls") or options.get("callback_url") or []
    if isinstance(urls, str):
        urls = [urls]
    return [url for url in urls if url]


def body_for(meeting: Meeting, event: str, version: FinalTranscript | None = None,
             translation: Translation | None = None) -> dict:
    """Req 23.2: ids, status and URLs - never a line of transcript."""
    body = {
        "event": event,
        "meeting": meeting.object_id,
        "meeting_key": meeting.meeting_key,
        "occurrence_date": (meeting.occurrence_date.isoformat()
                            if meeting.occurrence_date else None),
        "occurrence_index": meeting.occurrence_index,
        "title": meeting.title or "",
        "urls": {
            "final_transcript": f"/api/meetings/{meeting.object_id}/final-transcript/",
            "best_transcript": f"/api/meetings/{meeting.object_id}/best-transcript/",
            "processing": f"/api/meetings/{meeting.object_id}/processing/",
        },
    }
    if version is not None:
        body["final_transcript"] = version.object_id
        body["version"] = version.version
        body["status"] = version.status
        body["reason"] = version.reason
    if translation is not None:
        body["language"] = translation.language
        body["status"] = translation.status
        body["reason"] = translation.reason
    return body


def enqueue_event(meeting: Meeting, event: str, body: dict) -> list[Job]:
    """One `webhook` job per callback URL (Req 23.1)."""
    queued = []
    for index, url in enumerate(callback_urls(meeting)):
        delivery_id = uuid.uuid4().hex
        queued.append(jobs.JobQueue().enqueue(
            Job.Kind.WEBHOOK, meeting=meeting, ref=f"{event}:{delivery_id}",
            payload={"url": url, "event": event, "delivery_id": delivery_id,
                     "body": body}))
    return queued


def enqueue_for_version(version: FinalTranscript) -> list[Job]:
    meeting = version.meeting
    event = EVENT_TRANSCRIPT.format(status=version.status)
    return enqueue_event(meeting, event, body_for(meeting, event, version=version))


def enqueue_for_translation(translation: Translation) -> list[Job]:
    meeting = translation.final_transcript.meeting
    event = EVENT_TRANSLATION.format(status=translation.status)
    return enqueue_event(meeting, event,
                         body_for(meeting, event, version=translation.final_transcript,
                                  translation=translation))


# ---- delivery ---------------------------------------------------------------------------
def sign(secret: str, timestamp: str, body: str) -> str:
    digest = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(),
                      hashlib.sha256).hexdigest()
    return f"{SIGNATURE_VERSION}={digest}"


def headers_for(event: str, delivery_id: str, timestamp: str, body: str,
                secret: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-MeetBot-Event": event,
        "X-MeetBot-Delivery": delivery_id,
        "X-MeetBot-Timestamp": timestamp,
        "X-MeetBot-Signature": sign(secret, timestamp, body),
    }


def deliver(target: Target, event: str, delivery_id: str, body: dict) -> int:
    """POST the signed body; returns the HTTP status. Raises for transport errors."""
    import httpx

    payload = json.dumps(body, separators=(",", ":"), sort_keys=True)
    timestamp = str(int(timezone.now().timestamp()))
    headers = headers_for(event, delivery_id, timestamp, payload, signing_secret())
    url = target.url
    if target.address and target.address != target.host:
        # Connect to the validated IP, but keep the original Host/SNI (Req 23.5).
        parts = urlsplit(target.url)
        literal = (f"[{target.address}]" if ":" in target.address else target.address)
        url = parts._replace(netloc=f"{literal}:{target.port}").geturl()
        headers["Host"] = target.host
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False,
                      verify=True) as client:
        extensions = {"sni_hostname": target.host} if url != target.url else {}
        response = client.post(url, content=payload.encode(), headers=headers,
                               extensions=extensions)
    return int(response.status_code)


def handle_webhook(job: Job, ctx: JobContext) -> dict:
    """One delivery attempt; a `WebhookDelivery` row records it either way (Req 23.5)."""
    payload = job.payload or {}
    url = payload.get("url") or ""
    event = payload.get("event") or ""
    delivery_id = payload.get("delivery_id") or uuid.uuid4().hex
    body = payload.get("body") or {}
    if job.meeting_id is None:
        raise PermanentJobError("webhook job without a meeting")
    attempt = job.attempts + 1
    try:
        target = validate_url(url)
    except WebhookUrlError as exc:
        _record(job, url, event, delivery_id, attempt, None, str(exc))
        raise PermanentJobError(f"callback URL refused: {exc}") from exc
    try:
        status = deliver(target, event, delivery_id, body)
    except Exception as exc:
        message = redact(f"{type(exc).__name__}: {exc}", configured_secrets())
        _record(job, url, event, delivery_id, attempt, None, message)
        raise RetryableJobError(f"delivery failed: {message}") from exc
    _record(job, url, event, delivery_id, attempt, status, "")
    if 200 <= status < 300:
        return {"delivery_id": delivery_id, "status_code": status}
    if 400 <= status < 500 and status not in (408, 409, 429):
        raise PermanentJobError(f"the receiver answered HTTP {status}")
    raise RetryableJobError(f"the receiver answered HTTP {status}")


def _record(job: Job, url: str, event: str, delivery_id: str, attempt: int,
            status: int | None, error: str) -> None:
    WebhookDelivery.objects.create(meeting_id=job.meeting_id, job=job, url=url[:2048],
                                   event=event, delivery_id=delivery_id, attempt=attempt,
                                   status_code=status, error=error[:500])


jobs.register(Job.Kind.WEBHOOK, handle_webhook)
