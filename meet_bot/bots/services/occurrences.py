"""Meeting occurrences: the per-key lock, stale/reopen rules, numbering and option merging.

The top half is pure (no DB, no settings) so the rules are unit-testable on their own
(`bots/test_occurrences.py`). The bottom half wraps them for `Meeting`/`Bot` rows and is used
by `bots.services.join.join_meeting`, always inside its transaction and under
`lock_meeting_key`.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection

from bots.models import Bot, Job, Meeting, MeetingAuditLog
from bots.transcription.jobs import JobQueue

logger = logging.getLogger(__name__)

# Plain `.value` strings: Enum members hash by name, so they must not go into sets.
REOPENABLE_END_REASONS: frozenset[str] = frozenset({
    Bot.EndReason.ERROR.value, Bot.EndReason.CONNECTION_LOST.value,
    Bot.EndReason.LOST_HEARTBEAT.value,
})
LIVE_BOT_STATES: frozenset[str] = frozenset({Bot.State.READY.value, Bot.State.JOINING.value,
                                             Bot.State.JOINED.value})
MAX_OPTION_ENTRIES = 5


# ---- pure helpers -----------------------------------------------------------------------
@dataclass(frozen=True)
class BotSnapshot:
    """The bot fields the stale and reopen rules look at."""

    state: str
    last_heartbeat: datetime | None
    end_reason: str = ""


def _is_live(bot: BotSnapshot, now: datetime, heartbeat_timeout_seconds: int) -> bool:
    return (bot.state in LIVE_BOT_STATES and bot.last_heartbeat is not None
            and bot.last_heartbeat >= now - timedelta(seconds=heartbeat_timeout_seconds))


def latest_heartbeat(bots: Sequence[BotSnapshot], created_at: datetime) -> datetime:
    """Last sign of life of an occurrence: newest bot heartbeat, else its creation time."""
    beats = [b.last_heartbeat for b in bots if b.last_heartbeat is not None]
    return max(beats, default=created_at)


def is_stale(bots: Sequence[BotSnapshot], created_at: datetime, now: datetime,
             stale_seconds: int, heartbeat_timeout_seconds: int = 60) -> bool:
    """True when no bot is live and nothing has happened for longer than `stale_seconds`."""
    if any(_is_live(b, now, heartbeat_timeout_seconds) for b in bots):
        return False
    return latest_heartbeat(bots, created_at) < now - timedelta(seconds=stale_seconds)


def can_reopen(ended_at: datetime | None, bots: Sequence[BotSnapshot], now: datetime,
               grace_seconds: int) -> bool:
    """Reopen only a recent, abnormal ending, so two sittings on one link stay separate."""
    if ended_at is None or ended_at <= now - timedelta(seconds=grace_seconds):
        return False
    return bool(bots) and all(b.end_reason in REOPENABLE_END_REASONS for b in bots)


def occurrence_date(created_at: datetime, tz_name: str) -> date:
    """Calendar date of `created_at` in the display zone (a naive datetime is ambiguous)."""
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("occurrence_date needs a timezone-aware datetime")
    return created_at.astimezone(ZoneInfo(tz_name)).date()


def next_occurrence_index(existing: Iterable[tuple[str, date, int]], meeting_key: str,
                          day: date) -> int:
    """1 + the number of stored occurrences of this key on this day."""
    return 1 + sum(1 for key, d, _ in existing if key == meeting_key and d == day)


@dataclass(frozen=True)
class OccurrenceOptions:
    """Join options stored on an occurrence (Req 17.2)."""

    title: str = ""
    post_process: bool = True
    translate_to: tuple[str, ...] = ()
    language_hints: tuple[str, ...] = ()
    callback_urls: tuple[str, ...] = ()


def _capped_union(field: str, current: Sequence[str], incoming: Iterable[str]) -> tuple[str, ...]:
    merged = list(current)
    for value in incoming:
        if value and value not in merged:
            merged.append(value)
    if len(merged) > MAX_OPTION_ENTRIES:
        raise ValidationError({field: f"At most {MAX_OPTION_ENTRIES} entries per meeting "
                                      f"occurrence (would be {len(merged)})."})
    return tuple(merged)


def merge_options(current: OccurrenceOptions, *, title: str = "",
                  post_process: bool | None = None, translate_to: Sequence[str] = (),
                  language_hints: Sequence[str] = (), callback_url: str = "",
                  ) -> OccurrenceOptions:
    """Merge a later join's options into an occurrence's; raises ValidationError past the cap."""
    return replace(
        current,
        title=current.title or title,
        post_process=current.post_process or bool(post_process),
        translate_to=_capped_union("translate_to", current.translate_to, translate_to),
        language_hints=_capped_union("language_hints", current.language_hints, language_hints),
        callback_urls=_capped_union("callback_url", current.callback_urls,
                                    [callback_url] if callback_url else []),
    )


def invalid_languages(codes: Iterable[str], allowed: Iterable[str]) -> list[str]:
    """Codes not in the allowed list (kept in request order, for the 400 message)."""
    allowed_set = set(allowed)
    return [code for code in codes if code not in allowed_set]


# ---- lock -------------------------------------------------------------------------------
def meeting_key_lock_id(meeting_key: str) -> int:
    """Stable signed 64-bit id for pg_advisory_xact_lock, derived from the meeting key."""
    return int.from_bytes(hashlib.sha256(meeting_key.encode()).digest()[:8], "big", signed=True)


def lock_meeting_key(meeting_key: str) -> None:
    """Serialize joins for one meeting key until the surrounding transaction ends.

    A row lock on Meeting isn't enough: the first joins for a new key have no row to lock.
    - PostgreSQL: transaction-scoped advisory lock on a hash of the key.
    - SQLite: no-op; settings use transaction_mode=IMMEDIATE, so atomic() already holds the
      single writer lock before the existence checks run.
    - Anything else: refuse rather than run without race protection.
    """
    vendor = connection.vendor
    if vendor == "sqlite":
        return
    if vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [meeting_key_lock_id(meeting_key)])
        return
    raise NotImplementedError(f"Meeting key locking is not implemented for database '{vendor}'")


# ---- model-level wrappers (call under lock_meeting_key, inside a transaction) -----------
def snapshots(meeting: Meeting) -> list[BotSnapshot]:
    return [BotSnapshot(state, beat, reason) for state, beat, reason in
            meeting.bots.values_list("state", "last_heartbeat", "end_reason")]


def meeting_is_stale(meeting: Meeting, now: datetime) -> bool:
    return is_stale(snapshots(meeting), meeting.created_at, now,
                    stale_seconds=settings.TRANSCRIPT_STALE_MEETING_SECONDS,
                    heartbeat_timeout_seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS)


def meeting_can_reopen(meeting: Meeting, now: datetime) -> bool:
    return (meeting.state == Meeting.State.ENDED
            and can_reopen(meeting.ended_at, snapshots(meeting), now,
                           grace_seconds=settings.MEETING_REJOIN_GRACE_SECONDS))


def _enqueue_finish_check(meeting: Meeting) -> None:
    """Hook: queue the meeting's finish_check job (one deduped insert).

    Never breaks a join: errors are logged. The finish_check handler arrives in task 2.6;
    until it is registered the job simply waits in the queue.
    """
    try:
        JobQueue().enqueue(Job.Kind.FINISH_CHECK, meeting=meeting)
    except Exception:  # noqa: BLE001 - post-processing must never fail a join
        logger.exception("Could not enqueue finish_check for meeting %s", meeting.object_id)


def end_stale(meeting: Meeting, now: datetime) -> None:
    """End an ACTIVE occurrence nobody is in any more (Req 1.4).

    `ended_at` is the last sign of life, not `now`. Bots that never wrote an end reason
    (killed processes) become FAILED with `lost_heartbeat`.
    """
    meeting.ended_at = latest_heartbeat(snapshots(meeting), meeting.created_at)
    meeting.state = Meeting.State.ENDED
    meeting.save(update_fields=["state", "ended_at", "updated_at"])
    lost = meeting.bots.filter(end_reason="").update(
        state=Bot.State.FAILED, end_reason=Bot.EndReason.LOST_HEARTBEAT, updated_at=now)
    logger.info("Ended stale meeting %s (last activity %s, %d bot(s) lost_heartbeat)",
                meeting.object_id, meeting.ended_at.isoformat(), lost)
    _enqueue_finish_check(meeting)


def reopen(meeting: Meeting, now: datetime) -> None:
    """Reopen an abnormally ended occurrence (Req 1.6). Its date and index stay the same."""
    previous_ended_at = meeting.ended_at
    meeting.state = Meeting.State.ACTIVE
    meeting.ended_at = None
    meeting.reopen_count += 1
    meeting.save(update_fields=["state", "ended_at", "reopen_count", "updated_at"])
    MeetingAuditLog.objects.create(meeting=meeting, action="reopened", detail={
        "reopen_count": meeting.reopen_count,
        "previous_ended_at": previous_ended_at.isoformat() if previous_ended_at else None,
        "reopened_at": now.isoformat(),
    })
    logger.info("Reopened meeting %s (reopen #%d)", meeting.object_id, meeting.reopen_count)


def create(meeting_key: str, meeting_url: str, now: datetime, *, title: str = "",
           post_process: bool = True) -> Meeting:
    """New ACTIVE occurrence, numbered 1..N per (key, display date)."""
    day = occurrence_date(now, settings.DISPLAY_TIME_ZONE)
    existing = Meeting.objects.filter(meeting_key=meeting_key, occurrence_date=day) \
        .values_list("meeting_key", "occurrence_date", "occurrence_index")
    index = next_occurrence_index(existing, meeting_key, day)
    meeting = Meeting.objects.create(
        meeting_url=meeting_url, meeting_key=meeting_key, state=Meeting.State.ACTIVE,
        occurrence_date=day, occurrence_index=index, title=title, post_process=post_process,
        # Req 26.3: new occurrences keep their audio until an operator says otherwise.
        evidence_hold=bool(getattr(settings, "AUDIO_EVIDENCE_HOLD_DEFAULT", True)),
    )
    logger.info("Created meeting %s (%s #%d on %s)", meeting.object_id, meeting_key, index, day)
    return meeting


def options_of(meeting: Meeting) -> OccurrenceOptions:
    stored = meeting.options or {}
    return OccurrenceOptions(
        title=meeting.title, post_process=meeting.post_process,
        translate_to=tuple(stored.get("translate_to", ())),
        language_hints=tuple(stored.get("language_hints", ())),
        callback_urls=tuple(stored.get("callback_urls", ())),
    )


def store_options(meeting: Meeting, options: OccurrenceOptions) -> None:
    """Write merged options back, only if something changed."""
    if options == options_of(meeting):
        return
    meeting.title = options.title
    meeting.post_process = options.post_process
    meeting.options = {**(meeting.options or {}),
                       "translate_to": list(options.translate_to),
                       "language_hints": list(options.language_hints),
                       "callback_urls": list(options.callback_urls)}
    meeting.save(update_fields=["title", "post_process", "options", "updated_at"])
