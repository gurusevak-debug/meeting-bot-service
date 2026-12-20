"""Join_Service: every bot request (API, launch_bot, Dashboard) goes through `join_meeting`.

It picks the occurrence for the request's Meeting_Key (join the ACTIVE one, end a stale one,
reopen an abnormally ended one, or create a new one), merges the join options into it, applies
the speaking claim and elects the bot's role, all in one transaction under the key lock.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from bots.models import Bot, Meeting
from bots.recordings import meeting_storage_key

from . import occurrences

logger = logging.getLogger(__name__)

Outcome = Literal["created", "joined", "reopened"]


class SpeakingBotConflict(Exception):
    """A live speaking bot already holds the meeting's speaking claim (Req 3.2).

    No longer raised by join_meeting (a later bot now joins silent); kept so existing
    imports and handlers keep working.
    """

    def __init__(self, existing_object_id: str) -> None:
        self.existing_object_id = existing_object_id
        super().__init__(f"Meeting already has a live speaking bot: {existing_object_id}")


@dataclass(frozen=True)
class JoinRequest:
    meeting_url: str
    name: str = "Meet Bot"
    max_seconds: int = 3600
    can_speak: bool = False
    title: str = ""
    post_process: bool | None = None          # None = not given (default TRANSCRIPT_ENABLED)
    translate_to: tuple[str, ...] = ()
    language_hints: tuple[str, ...] = ()
    callback_url: str = ""                    # https + public address only (Req 23.4, 23.6)


@dataclass(frozen=True)
class JoinResult:
    bot: Bot
    meeting: Meeting
    outcome: Outcome
    warnings: tuple[str, ...]


def validate_languages(field: str, codes: tuple[str, ...] | list[str]) -> None:
    """Reject codes outside TRANSCRIPT_ALLOWED_LANGUAGES, naming them (Req 15.4)."""
    bad = occurrences.invalid_languages(codes, settings.TRANSCRIPT_ALLOWED_LANGUAGES)
    if bad:
        raise ValidationError({field: f"Unsupported language code(s): {', '.join(bad)}. "
                                      "Allowed: TRANSCRIPT_ALLOWED_LANGUAGES."})


def validate_callback_url(url: str) -> None:
    """Reject a callback URL the webhook sender could not use (Req 23.4, 23.6).

    Checked here, before any row is created, so a bad or unreachable receiver is a plain
    400 instead of a surprise at delivery time. The same check runs again per delivery.
    """
    if not url:
        return
    from bots.transcription.webhooks import WebhookUrlError, validate_url

    try:
        validate_url(url)
    except WebhookUrlError as exc:
        raise ValidationError({"callback_url": str(exc)}) from exc


def _live_bots(meeting: Meeting, now: datetime):
    cutoff = now - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS)
    return meeting.bots.filter(state__in=occurrences.LIVE_BOT_STATES, last_heartbeat__gte=cutoff)


def _select_occurrence(key: str, req: JoinRequest, now: datetime) -> tuple[Meeting, Outcome]:
    """The ACTIVE occurrence for `key`, after ending a stale one / reopening / creating."""
    meeting = Meeting.objects.filter(meeting_key=key, state=Meeting.State.ACTIVE).first()
    if meeting is not None and occurrences.meeting_is_stale(meeting, now):
        occurrences.end_stale(meeting, now)
        meeting = None
    if meeting is not None:
        return meeting, "joined"
    latest = Meeting.objects.filter(meeting_key=key).order_by("-created_at", "-id").first()
    if latest is not None and occurrences.meeting_can_reopen(latest, now):
        occurrences.reopen(latest, now)
        return latest, "reopened"
    post_process = settings.TRANSCRIPT_ENABLED if req.post_process is None else req.post_process
    meeting = occurrences.create(key, req.meeting_url, now,
                                 title=req.title or (latest.title if latest else ""),
                                 post_process=post_process)
    return meeting, "created"


def _merge_request_options(meeting: Meeting, req: JoinRequest) -> tuple[str, ...]:
    """Merge the request's options into the occurrence; returns join warnings (Req 17.2, 17.3)."""
    merged = occurrences.merge_options(
        occurrences.options_of(meeting), title=req.title, post_process=req.post_process,
        translate_to=req.translate_to, language_hints=req.language_hints,
        callback_url=req.callback_url,
    )
    occurrences.store_options(meeting, merged)
    warnings: list[str] = []
    if merged.post_process and not getattr(settings, "TRANSCRIPT_LLM_API_KEY", ""):
        warnings.append("post_processing: TRANSCRIPT_LLM_API_KEY is not set; no final "
                        "transcript will be made until it is")
    return tuple(warnings)


@transaction.atomic
def join_meeting(req: JoinRequest, now: datetime | None = None) -> JoinResult:
    """Create a bot for the request in the right occurrence with the right role.

    Raises ValidationError (bad languages, option cap; maps to HTTP 400), which rolls back
    everything, including a newly created, reopened or stale-ended occurrence. A later bot
    is never refused: it joins as a silent listener.
    """
    now = now or timezone.now()
    validate_languages("translate_to", req.translate_to)
    validate_languages("language_hints", req.language_hints)
    validate_callback_url(req.callback_url)
    key = meeting_storage_key(req.meeting_url)
    occurrences.lock_meeting_key(key)
    meeting, outcome = _select_occurrence(key, req, now)
    warnings = _merge_request_options(meeting, req)
    live = _live_bots(meeting, now)
    can_speak = req.can_speak
    if live.exists():
        # Only the first live bot of a meeting may speak. Every later bot joins silent, as a
        # listener, whatever it asked for, so nobody is turned away and the first bot keeps
        # talking undisturbed.
        if can_speak:
            warnings = warnings + ("speaking_off: this meeting already has a bot, so this "
                                   "bot joins as a silent listener",)
        can_speak = False
    # The first live bot transcribes; later ones listen, regardless of can_speak (Req 2.1).
    has_transcriber = live.filter(role=Bot.Role.TRANSCRIBER).exists()
    role = Bot.Role.LISTENER if has_transcriber else Bot.Role.TRANSCRIBER
    if role == Bot.Role.TRANSCRIBER:
        # Like claim_transcriber: a stalled (not live) old transcriber loses the role, so
        # when it resumes it demotes itself instead of transcribing next to us (Req 2.5).
        meeting.bots.filter(role=Bot.Role.TRANSCRIBER).update(
            role=Bot.Role.LISTENER, demoted_at=now, updated_at=now)
    # The initial heartbeat makes the new bot count as alive right away.
    bot = Bot.objects.create(meeting=meeting, name=req.name, role=role,
                             can_speak=can_speak, last_heartbeat=now)
    logger.info("Join %s: %s bot %s in meeting %s", outcome, role, bot.object_id,
                meeting.object_id)
    return JoinResult(bot=bot, meeting=meeting, outcome=outcome, warnings=warnings)


def join_response_urls(meeting: Meeting) -> dict[str, str]:
    """Occurrence links for the join response (endpoints arrive in groups 7 and 8)."""
    base = f"/api/meetings/{meeting.object_id}"
    return {
        "final_transcript_url": f"{base}/final-transcript/",
        "best_transcript_url": f"{base}/best-transcript/",
        "processing_url": f"{base}/processing/",
        "dashboard_url": f"/dashboard/meetings/{meeting.object_id}/",
    }
