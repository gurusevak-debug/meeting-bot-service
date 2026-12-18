"""Dashboard queries: one annotated query per page, no N+1 (design §9; Req 19.2-19.4).

Everything here returns querysets or plain dicts, so the views stay thin and the whole page
can be rendered from one database round trip per table.

Ranges ("today", "7d", "30d", "all") are computed in `DISPLAY_TIME_ZONE` and turned into UTC
bounds, so a day on the Dashboard is the operator's day (Req 19.2, 25.3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    Recording,
    TranscriptLine,
    Utterance,
)
from bots.services import occurrences as occurrences_mod

# A queued job still unclaimed this long after it was due means no worker is running.
WORKER_MISSING_SECONDS = 120

RANGES = {"today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "all": "All"}
DEFAULT_RANGE = "7d"

# Req 19.4, in this order.
STATUS_RUNNING = "running"
STATUS_PROCESSING = "processing"
STATUS_NEVER_ADMITTED = "never_admitted"
STATUS_CAPTIONS_ONLY = "captions_only"
STATUS_NO_DATA = "no_data"

STATUS_LABELS = {
    STATUS_RUNNING: "Running",
    STATUS_PROCESSING: "Processing",
    FinalTranscript.Status.COMPLETED: "Completed",
    FinalTranscript.Status.PARTIAL: "Partial",
    FinalTranscript.Status.FAILED: "Failed",
    FinalTranscript.Status.SKIPPED: "Skipped",
    FinalTranscript.Status.PROCESSING: "Processing",
    STATUS_NEVER_ADMITTED: "Never admitted",
    STATUS_CAPTIONS_ONLY: "Captions only",
    STATUS_NO_DATA: "No data",
}
COUNT_KEYS = ("attempted", STATUS_RUNNING, STATUS_PROCESSING,
              FinalTranscript.Status.COMPLETED, FinalTranscript.Status.PARTIAL,
              FinalTranscript.Status.FAILED, FinalTranscript.Status.SKIPPED,
              STATUS_NEVER_ADMITTED)


def display_zone() -> ZoneInfo:
    return ZoneInfo(getattr(settings, "DISPLAY_TIME_ZONE", "UTC") or "UTC")


@dataclass(frozen=True)
class Range:
    key: str
    label: str
    start: datetime | None        # UTC, inclusive
    end: datetime | None          # UTC, exclusive


def range_for(key: str, now: datetime | None = None) -> Range:
    """The UTC bounds of a named range, computed in the display zone (Req 19.2)."""
    key = key if key in RANGES else DEFAULT_RANGE
    now = now or timezone.now()
    zone = display_zone()
    today = now.astimezone(zone).date()
    if key == "all":
        return Range(key, RANGES[key], None, None)
    days = {"today": 0, "7d": 6, "30d": 29}[key]
    start_day = today - timedelta(days=days)
    start = datetime.combine(start_day, dt_time.min, tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), dt_time.min, tzinfo=zone)
    return Range(key, RANGES[key], start.astimezone(dt_timezone.utc),
                 end.astimezone(dt_timezone.utc))


def in_range(queryset: QuerySet, window: Range) -> QuerySet:
    if window.start is not None:
        queryset = queryset.filter(created_at__gte=window.start)
    if window.end is not None:
        queryset = queryset.filter(created_at__lt=window.end)
    return queryset


def occurrence_queryset() -> QuerySet:
    """Occurrences with everything the table shows, annotated in one query (Req 19.3)."""
    live_bot = Bot.objects.filter(
        meeting_id=OuterRef("pk"), state__in=occurrences_mod.LIVE_BOT_STATES,
        last_heartbeat__gte=timezone.now() - timedelta(
            seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS))
    active_job = Job.objects.filter(meeting_id=OuterRef("pk"),
                                     kind=Job.Kind.TRANSCRIBE_MEETING,
                                     status__in=Job.ACTIVE_STATUSES)
    captions = Utterance.objects.filter(meeting_id=OuterRef("pk"))
    admitted = Bot.objects.filter(meeting_id=OuterRef("pk")).exclude(
        end_reason=Bot.EndReason.NEVER_ADMITTED)
    return (Meeting.objects
            .select_related("current_transcript")
            .annotate(
                has_live_bot=Exists(live_bot),
                has_active_job=Exists(active_job),
                has_captions=Exists(captions),
                has_admitted_bot=Exists(admitted),
                bot_count=Count("bots", distinct=True),
                participant_count=Count("participants", distinct=True),
                recording_count=Count("recordings", distinct=True))
            .order_by("-created_at", "-pk"))


def overall_status(meeting: Meeting) -> str:
    """Req 19.4, in the required order. Uses the annotations when they are present."""
    live = getattr(meeting, "has_live_bot", None)
    if live is None:
        live = meeting.live_bots().exists()
    if live:
        return STATUS_RUNNING
    active = getattr(meeting, "has_active_job", None)
    if active is None:
        active = Job.objects.filter(meeting=meeting, kind=Job.Kind.TRANSCRIBE_MEETING,
                                     status__in=Job.ACTIVE_STATUSES).exists()
    if active:
        return STATUS_PROCESSING
    if meeting.current_transcript_id:
        return meeting.current_transcript.status
    latest = FinalTranscript.objects.filter(meeting=meeting).order_by("-version").first()
    if latest is not None:
        return latest.status
    admitted = getattr(meeting, "has_admitted_bot", None)
    if admitted is None:
        admitted = meeting.bots.exclude(
            end_reason=Bot.EndReason.NEVER_ADMITTED).exists()
    if meeting.bots.exists() and not admitted:
        return STATUS_NEVER_ADMITTED
    captions = getattr(meeting, "has_captions", None)
    if captions is None:
        captions = Utterance.objects.filter(meeting=meeting).exists()
    if captions:
        return STATUS_CAPTIONS_ONLY
    return STATUS_NO_DATA


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status.replace("_", " ").title())


def counts_for(window: Range) -> dict[str, int]:
    """The home page's cards. One pass over the annotated occurrences of the range."""
    counts = {key: 0 for key in COUNT_KEYS}
    for meeting in in_range(occurrence_queryset(), window):
        counts["attempted"] += 1
        status = overall_status(meeting)
        if status in counts:
            counts[status] += 1
    return counts


def occurrence_rows(window: Range, limit: int = 100,
                    meeting_key: str | None = None) -> list[dict]:
    """The occurrence table, with the per-row numbers the design lists (Req 19.3)."""
    queryset = occurrence_queryset()
    if meeting_key:
        queryset = queryset.filter(meeting_key=meeting_key)
    queryset = in_range(queryset, window)[:limit]
    meetings = list(queryset)
    ids = [meeting.pk for meeting in meetings]
    # Lines of each occurrence's *current* version, in one grouped query.
    current = {meeting.current_transcript_id: meeting.pk for meeting in meetings
               if meeting.current_transcript_id}
    line_counts = {current[version_id]: total for version_id, total in
                   dict(TranscriptLine.objects.filter(final_transcript_id__in=current)
                        .values_list("final_transcript_id")
                        .annotate(total=Count("pk"))).items()} if current else {}
    speakers = dict(Participant.objects.filter(meeting_id__in=ids, utterances__isnull=False)
                    .values_list("meeting_id").annotate(total=Count("pk", distinct=True))
                    ) if ids else {}
    recordings = {}
    for row in (Recording.objects.filter(meeting_id__in=ids)
                .values("meeting_id", "state", "duration_ms")) if ids else []:
        entry = recordings.setdefault(row["meeting_id"], {"states": set(), "ms": 0})
        entry["states"].add(row["state"])
        entry["ms"] += row["duration_ms"] or 0
    bots = {}
    for bot in Bot.objects.filter(meeting_id__in=ids).order_by("pk") if ids else []:
        bots.setdefault(bot.meeting_id, []).append(bot)
    rows = []
    for meeting in meetings:
        status = overall_status(meeting)
        version = meeting.current_transcript
        recording = recordings.get(meeting.pk, {"states": set(), "ms": 0})
        rows.append({
            "meeting": meeting,
            "status": status,
            "status_label": status_label(status),
            "title": meeting.title or meeting.meeting_key,
            "languages": (version.languages if version else []),
            "line_count": line_counts.get(meeting.pk, 0),
            "participant_count": meeting.participant_count,
            "speaker_count": speakers.get(meeting.pk, 0),
            "bots": bots.get(meeting.pk, []),
            "recording_states": sorted(recording["states"]),
            "recording_ms": recording["ms"],
            "duration_ms": duration_ms(meeting),
        })
    return rows


def duration_ms(meeting: Meeting) -> int:
    if meeting.started_at and meeting.ended_at:
        return int((meeting.ended_at - meeting.started_at).total_seconds() * 1000)
    if meeting.started_at and meeting.state == Meeting.State.ACTIVE:
        return int((timezone.now() - meeting.started_at).total_seconds() * 1000)
    return 0


def running_rows() -> list[dict]:
    """Occurrences with a live bot, for the home page's "running now" panel."""
    window = Range("all", "All", None, None)
    return [row for row in occurrence_rows(window, limit=50)
            if row["status"] == STATUS_RUNNING]


def series_rows(meeting_key: str, start: date | None = None,
                end: date | None = None) -> list[dict]:
    """Every occurrence of one Meet code, newest first, with an optional date filter."""
    queryset = occurrence_queryset().filter(meeting_key=meeting_key)
    if start is not None:
        queryset = queryset.filter(occurrence_date__gte=start)
    if end is not None:
        queryset = queryset.filter(occurrence_date__lte=end)
    rows = []
    for meeting in queryset[:500]:
        status = overall_status(meeting)
        rows.append({"meeting": meeting, "status": status,
                     "status_label": status_label(status),
                     "duration_ms": duration_ms(meeting),
                     "title": meeting.title or meeting.meeting_key})
    return rows


def neighbours(meeting: Meeting) -> tuple[Meeting | None, Meeting | None]:
    """The previous and next occurrence of the same Meet code (Req 19.7)."""
    previous = (Meeting.objects.filter(meeting_key=meeting.meeting_key,
                                        created_at__lt=meeting.created_at)
                .order_by("-created_at").first())
    following = (Meeting.objects.filter(meeting_key=meeting.meeting_key,
                                         created_at__gt=meeting.created_at)
                 .order_by("created_at").first())
    return previous, following


def progress_for(meeting: Meeting) -> dict:
    """Phase, counts and an estimate for the progress panel (Req 21.1, 21.3)."""
    job = (Job.objects.filter(meeting=meeting, kind=Job.Kind.TRANSCRIBE_MEETING,
                              status__in=Job.ACTIVE_STATUSES)
           .order_by("-pk").first())
    if job is None:
        return {"active": False}
    progress = job.progress or {}
    # A job nobody has claimed long after it was due means no worker is running (the
    # usual cause: the worker container cannot start, e.g. a missing API key). Without
    # this, the page says "processing" for ever and gives the reader no way to know.
    stale = (job.status == Job.Status.QUEUED and job.started_at is None
             and job.heartbeat_at is None
             and job.run_after < timezone.now() - timedelta(
                 seconds=WORKER_MISSING_SECONDS))
    done = int(progress.get("units_done") or 0)
    total = int(progress.get("units_total") or 0)
    percent = int(done * 100 / total) if total else 0
    eta_seconds = None
    if job.started_at and done:
        elapsed = (timezone.now() - job.started_at).total_seconds()
        rate = elapsed / done
        eta_seconds = int(max(0, (total - done) * rate))
    return {"active": True, "job": job, "stale": stale,
            "phase": progress.get("phase") or job.status,
            "units_done": done, "units_total": total, "percent": percent,
            "audio_total_s": progress.get("audio_total_s"),
            "eta_seconds": eta_seconds, "attempts": job.attempts,
            "last_error": job.last_error}


def meeting_state(meeting: Meeting) -> str:
    """The `data-state` the page polls for: live | processing | final | failed | none."""
    status = overall_status(meeting)
    if status == STATUS_RUNNING:
        return "live"
    if status in (STATUS_PROCESSING, FinalTranscript.Status.PROCESSING):
        return "processing"
    if status in (FinalTranscript.Status.COMPLETED, FinalTranscript.Status.PARTIAL):
        return "final"
    if status in (FinalTranscript.Status.FAILED,):
        return "failed"
    return "none"


def transcript_lines(version: FinalTranscript,
                     language: str = "") -> list[dict]:
    """The lines of one version, optionally with a completed translation's text."""
    from bots.transcript_views import translated_texts

    texts = translated_texts(version, language) if language else None
    lines = (TranscriptLine.objects.filter(final_transcript=version)
             .select_related("speaker_turn").order_by("seq"))
    return [{"line": line, "text": (texts.get(line.pk) if texts else line.text)}
            for line in lines]


def caption_lines(meeting: Meeting, limit: int = 2000) -> list[Utterance]:
    return list(Utterance.objects.filter(meeting=meeting)
                .select_related("participant").order_by("timestamp_ms", "pk")[:limit])


def jobs_for(meeting: Meeting, limit: int = 20) -> list[Job]:
    return list(Job.objects.filter(meeting=meeting).order_by("-created_at", "-pk")[:limit])


def usable_recordings(meeting: Meeting) -> list[Recording]:
    return list(meeting.recordings.filter(audio_deleted_at__isnull=True)
                .exclude(state=Recording.State.FAILED).order_by("started_at", "pk"))


def live_bots(meeting: Meeting) -> list[Bot]:
    return list(meeting.live_bots().order_by("pk"))
