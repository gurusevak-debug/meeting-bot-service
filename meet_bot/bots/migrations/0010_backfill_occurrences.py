# Backfill occurrence data (post-meeting-llm-transcript task 1.2, Req 1.13-1.15, 14.7).
#
# - meeting_key from meeting_url (logic COPIED from bots.recordings.meeting_storage_key so
#   this migration never changes when live code does)
# - occurrence_date / occurrence_index from created_at in DISPLAY_TIME_ZONE (UTC if unset)
# - started_at from the earliest Recording
# - timing_version=1 on every existing Recording (legacy timing)
# - several ACTIVE rows for one key: keep the newest, end the others with
#   flags.merged_on_migration=true (so 0011's one-ACTIVE-per-key constraint can be added)
#
# Reverse is a no-op: 0009's columns are dropped when unapplying past it.

import hashlib
import logging
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import migrations
from django.db.models import Min
from django.utils import timezone

logger = logging.getLogger(__name__)

_MEET_CODE_RE = re.compile(r"\b([a-z]{3}-[a-z]{4}-[a-z]{3})\b")
_UNSAFE_CHARS_RE = re.compile(r"[^a-z0-9]+")
_FALLBACK_SLUG_MAX = 60


def _meeting_key(meeting_url: str) -> str:
    """Frozen copy of bots.recordings.meeting_storage_key as of 0010."""
    parsed = urlparse(meeting_url.strip().lower())
    match = _MEET_CODE_RE.search(parsed.path)
    if match:
        return match.group(1)
    base = f"{parsed.netloc}{parsed.path}".rstrip("/")
    slug = _UNSAFE_CHARS_RE.sub("-", base).strip("-")[:_FALLBACK_SLUG_MAX] or "meeting"
    digest = hashlib.sha256(base.encode()).hexdigest()[:10]
    return f"{slug}-{digest}"


def _display_zone() -> ZoneInfo:
    name = getattr(settings, "DISPLAY_TIME_ZONE", "UTC") or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("DISPLAY_TIME_ZONE %r is not a valid zone; backfilling with UTC", name)
        return ZoneInfo("UTC")


def backfill(apps, schema_editor) -> None:
    Meeting = apps.get_model("bots", "Meeting")
    Recording = apps.get_model("bots", "Recording")
    zone = _display_zone()

    first_recording = dict(
        Recording.objects.values("meeting_id").annotate(first=Min("started_at"))
        .values_list("meeting_id", "first")
    )
    next_index: dict[tuple[str, object], int] = {}
    newest_active: dict[str, object] = {}
    for meeting in Meeting.objects.order_by("created_at", "id").iterator():
        key = _meeting_key(meeting.meeting_url)
        day = meeting.created_at.astimezone(zone).date()
        index = next_index.get((key, day), 0) + 1
        next_index[(key, day)] = index
        meeting.meeting_key = key
        meeting.occurrence_date = day
        meeting.occurrence_index = index
        if meeting.started_at is None:
            meeting.started_at = first_recording.get(meeting.id)
        meeting.save(update_fields=["meeting_key", "occurrence_date", "occurrence_index",
                                    "started_at"])
        if meeting.state == "active":
            newest_active[key] = meeting.id  # ordered by created_at, so the last one wins

    Recording.objects.update(timing_version=1)

    now = timezone.now()
    for meeting in Meeting.objects.filter(state="active").exclude(id__in=newest_active.values()):
        meeting.state = "ended"
        meeting.ended_at = meeting.ended_at or now
        meeting.flags = {**(meeting.flags or {}), "merged_on_migration": True}
        meeting.save(update_fields=["state", "ended_at", "flags"])
        logger.info("Ended duplicate ACTIVE meeting %s (key %s) on migration",
                    meeting.object_id, meeting.meeting_key)


class Migration(migrations.Migration):

    dependencies = [
        ('bots', '0009_occurrence_schema'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
