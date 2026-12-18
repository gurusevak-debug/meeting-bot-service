"""Sweeper, finish_check and fingerprint handlers (Req 4.3-4.7, 5.2-5.11, 17.5; design §4).

The worker calls `sweep(now)` at start and every `TRANSCRIPT_RECOVERY_INTERVAL_SECONDS`
(its own `default_sweep` releases stale jobs first). Every step runs in its own
try/except so one broken step can't skip the others.

Importing this module registers the `finish_check` and `fingerprint` job handlers.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from bots.models import Bot, FinalTranscript, Job, Meeting, Recording
from bots.recordings import resolve_recording_path
from bots.services import occurrences
from bots.transcription import audio, jobs
from bots.transcription.jobs import JobContext, JobQueue, PermanentJobError

logger = logging.getLogger(__name__)

# A file that changed more recently than this may still be written by a stalled recorder.
RECOVERY_FILE_QUIET_SECONDS = 120
# Fingerprint only files that have been quiet this long (a just-closed WAV is final).
FINGERPRINT_FILE_QUIET_SECONDS = 60
MIN_USABLE_MS = 1000                          # Req 4.4
MTIME_TOLERANCE_SECONDS = 0.001               # float round trip of os.utime/stat
SKIPPED_DISABLED_REASON = "disabled_by_request"


# ---- helpers -----------------------------------------------------------------------------
def _recovery_grace(now: datetime) -> datetime:
    return now - timedelta(seconds=settings.RECORDING_RECOVERY_GRACE_SECONDS)


def _bot_is_gone(bot: Bot | None, now: datetime) -> bool:
    """Recovery rule: no bot, or no heartbeat within RECORDING_RECOVERY_GRACE_SECONDS."""
    return bot is None or bot.last_heartbeat is None or bot.last_heartbeat < _recovery_grace(now)


def _file_age_seconds(path: Path, now: datetime) -> float:
    return now.timestamp() - path.stat().st_mtime


def _mtime_utc(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=dt_timezone.utc)


def _recording_path(rec: Recording) -> Path | None:
    try:
        return resolve_recording_path(rec.file_path)
    except ValueError:
        logger.warning("Recording %s has an invalid path %r", rec.object_id, rec.file_path)
        return None


def _live_bots(meeting: Meeting, now: datetime):
    cutoff = now - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS)
    return meeting.bots.filter(state__in=occurrences.LIVE_BOT_STATES,
                               last_heartbeat__gte=cutoff)


def _enqueue_finish_check(meeting: Meeting) -> None:
    try:
        JobQueue().enqueue(Job.Kind.FINISH_CHECK, meeting=meeting)
    except Exception:  # noqa: BLE001 - one meeting's enqueue must not stop the sweep
        logger.exception("Could not enqueue finish_check for meeting %s", meeting.object_id)


# ---- 1. Recording_Recovery (Req 5.2, 5.3) ------------------------------------------------
def _close_from_file(rec: Recording, path: Path | None, now: datetime) -> bool | None:
    """Close one abandoned row from its file. None = file still growing, leave it alone."""
    extra: dict[str, str] = {}
    if path is None or not path.exists():
        closed = rec.mark_finished(duration_ms=0, size_bytes=0, ended_at=now)
        extra = {"usable": Recording.Usable.NO, "unusable_reason": "missing"}
    else:
        if _file_age_seconds(path, now) < RECOVERY_FILE_QUIET_SECONDS:
            return None
        try:
            found = audio.probe(path)
            duration, size = found.duration_ms, found.size_bytes
        except (audio.UnreadableAudio, OSError) as exc:
            logger.warning("Recording %s is unreadable during recovery: %s", rec.object_id, exc)
            duration, size = 0, path.stat().st_size
            extra = {"usable": Recording.Usable.NO, "unusable_reason": "unreadable"}
        closed = rec.mark_finished(duration_ms=duration, size_bytes=size,
                                   ended_at=_mtime_utc(path))
    if closed and extra:
        Recording.objects.filter(pk=rec.pk).update(**extra)
    return closed


def recover_recordings(now: datetime) -> int:
    """Close RECORDING rows whose bot is gone and whose file stopped growing. Returns count."""
    closed_count = 0
    open_rows = Recording.objects.filter(state=Recording.State.RECORDING) \
        .select_related("bot", "meeting")
    for rec in open_rows:
        if not _bot_is_gone(rec.bot, now):
            continue
        with transaction.atomic():
            closed = _close_from_file(rec, _recording_path(rec), now)
            if not closed:
                continue
            if rec.bot_id is not None:
                Bot.objects.filter(pk=rec.bot_id, end_reason="").update(
                    state=Bot.State.FAILED, end_reason=Bot.EndReason.LOST_HEARTBEAT,
                    updated_at=now)
        closed_count += 1
        logger.warning("Recovered recording %s of meeting %s: %s, %s ms", rec.object_id,
                       rec.meeting.object_id, rec.state, rec.duration_ms)
        # Its bot is gone, so nobody else will ask whether the meeting is finished.
        _enqueue_finish_check(rec.meeting)
    return closed_count


# ---- 2. Stale occurrences (Req 5.5) ------------------------------------------------------
def end_stale_occurrences(now: datetime) -> int:
    """End ACTIVE occurrences with no live bot for TRANSCRIPT_STALE_MEETING_SECONDS."""
    ended = 0
    for meeting in Meeting.objects.filter(state=Meeting.State.ACTIVE):
        if not occurrences.meeting_is_stale(meeting, now):   # cheap pre-check, no lock
            continue
        with transaction.atomic():
            occurrences.lock_meeting_key(meeting.meeting_key)
            fresh = Meeting.objects.filter(pk=meeting.pk, state=Meeting.State.ACTIVE).first()
            if fresh is None or not occurrences.meeting_is_stale(fresh, now):
                continue                        # a join got there first
            occurrences.end_stale(fresh, now)   # also enqueues finish_check
        ended += 1
    return ended


# ---- 3. Fingerprint jobs (Req 4.5) -------------------------------------------------------
def enqueue_fingerprints(now: datetime) -> int:
    """Queue a `fingerprint` job per settled, COMPLETED, not yet hashed recording."""
    due = 0
    queue = JobQueue()
    candidates = Recording.objects.filter(state=Recording.State.COMPLETED, sha256="",
                                          audio_deleted_at__isnull=True) \
        .select_related("meeting")
    for rec in candidates:
        path = _recording_path(rec)
        try:
            age = _file_age_seconds(path, now) if path is not None else None
        except OSError:
            age = None           # missing file: the handler marks it unusable
        if age is not None and age < FINGERPRINT_FILE_QUIET_SECONDS - MTIME_TOLERANCE_SECONDS:
            continue
        queue.enqueue(Job.Kind.FINGERPRINT, meeting=rec.meeting, ref=rec.object_id)
        due += 1
    return due


# Retention runs at most once per this many hours, whichever worker gets there first.
RETENTION_INTERVAL_HOURS = 24
_last_retention: datetime | None = None


def run_retention_if_due(now: datetime) -> bool:
    """Req 26: delete old audio once per 24 h per worker process."""
    global _last_retention

    if (_last_retention is not None
            and now - _last_retention < timedelta(hours=RETENTION_INTERVAL_HOURS)):
        return False
    from bots.transcription import retention

    _last_retention = now
    retention.run(now)
    return True


def sweep(now: datetime) -> None:
    """One sweeper pass (called by the worker)."""
    for step in (recover_recordings, end_stale_occurrences, enqueue_fingerprints,
                 run_retention_if_due):
        try:
            step(now)
        except Exception:  # noqa: BLE001 - each step is independent (design §4)
            logger.exception("Sweep step %s failed", step.__name__)


# ---- finish_check (Req 5.3, 5.7, 5.9, 17.5) ----------------------------------------------
def usable_recording_ids(meeting: Meeting) -> list[int]:
    """Sorted pks of the recordings a transcript would use (unknown usability counts)."""
    return sorted(meeting.recordings.filter(state=Recording.State.COMPLETED,
                                            audio_deleted_at__isnull=True)
                  .exclude(integrity=Recording.Integrity.FAILED)
                  .exclude(usable=Recording.Usable.NO)
                  .values_list("pk", flat=True))


def _mark_lost_bots(meeting: Meeting, now: datetime) -> None:
    """Bots silent past the recovery grace without an end reason get `lost_heartbeat`."""
    cutoff = _recovery_grace(now)
    silent = Q(last_heartbeat__lt=cutoff) | Q(last_heartbeat__isnull=True, created_at__lt=cutoff)
    lost = meeting.bots.filter(silent, end_reason="").update(
        state=Bot.State.FAILED, end_reason=Bot.EndReason.LOST_HEARTBEAT, updated_at=now)
    if lost:
        logger.info("Meeting %s: %d bot(s) marked lost_heartbeat", meeting.object_id, lost)


def _store_skipped_disabled(meeting: Meeting, now: datetime) -> None:
    """One `skipped / disabled_by_request` version, the first time only (Req 17.5)."""
    with transaction.atomic():
        versions = FinalTranscript.objects.select_for_update().filter(meeting=meeting)
        if versions.filter(status=FinalTranscript.Status.SKIPPED,
                           reason=SKIPPED_DISABLED_REASON).exists():
            return
        latest = versions.order_by("-version").values_list("version", flat=True).first()
        FinalTranscript.objects.create(
            meeting=meeting, version=(latest or 0) + 1, status=FinalTranscript.Status.SKIPPED,
            reason=SKIPPED_DISABLED_REASON, recording_ids=usable_recording_ids(meeting),
            completed_at=now)
    logger.info("Meeting %s: post-processing disabled by request; skipped", meeting.object_id)


def run_finish_check(meeting: Meeting, now: datetime) -> Job | None:
    """Decide whether the occurrence needs a (new) transcript; returns the queued job."""
    if _live_bots(meeting, now).filter(role=Bot.Role.TRANSCRIBER).exists():
        return None                       # that bot enqueues finish_check again when done
    # Any open recording: its bot closes it, or recovery does and re-enqueues this check.
    if meeting.recordings.filter(state=Recording.State.RECORDING).exists():
        return None
    _mark_lost_bots(meeting, now)
    if not meeting.post_process:
        _store_skipped_disabled(meeting, now)
        return None
    if not settings.TRANSCRIPT_ENABLED:
        return None
    latest = FinalTranscript.objects.filter(meeting=meeting).order_by("-version").first()
    if latest is not None and sorted(latest.recording_ids or []) == usable_recording_ids(meeting):
        return None
    run_after = now + timedelta(seconds=settings.TRANSCRIPT_START_DELAY_SECONDS)
    job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=meeting, run_after=run_after)
    logger.info("Meeting %s: transcribe_meeting job %s queued", meeting.object_id, job.pk)
    return job


def handle_finish_check(job: Job, ctx: JobContext) -> dict[str, Any]:
    if job.meeting_id is None:
        raise PermanentJobError("finish_check job without a meeting")
    meeting = Meeting.objects.get(pk=job.meeting_id)
    queued = run_finish_check(meeting, timezone.now())
    return {"transcribe_job": queued.pk if queued is not None else None}


# ---- fingerprint (Req 4.4, 4.5) ----------------------------------------------------------
def _set_unusable(rec: Recording, reason: str) -> dict[str, Any]:
    Recording.objects.filter(pk=rec.pk).update(usable=Recording.Usable.NO,
                                               unusable_reason=reason)
    logger.warning("Recording %s is unusable: %s", rec.object_id, reason)
    return {"recording": rec.object_id, "usable": "no", "reason": reason}


def fingerprint_recording(rec: Recording, now: datetime) -> dict[str, Any]:
    """Hash the PCM prefix once and decide usability. A later read verifies it (task 5.x)."""
    path = _recording_path(rec)
    if path is None or not path.exists():
        return _set_unusable(rec, "missing")
    try:
        found = audio.probe(path)
        digest = audio.prefix_sha256(path, found.layout.data_offset, found.data_bytes)
    except (audio.UnreadableAudio, OSError) as exc:
        logger.warning("Recording %s could not be read: %s", rec.object_id, exc)
        return _set_unusable(rec, "unreadable")
    usable = found.duration_ms >= MIN_USABLE_MS
    fields = {"sha256": digest, "hashed_bytes": found.data_bytes, "fingerprinted_at": now,
              "integrity": Recording.Integrity.OK,
              "usable": Recording.Usable.YES if usable else Recording.Usable.NO,
              "unusable_reason": "" if usable else "too_short"}
    # Only once: a row that already has a fingerprint keeps it.
    if not Recording.objects.filter(pk=rec.pk, sha256="").update(**fields):
        return {"recording": rec.object_id, "skipped": "already_fingerprinted"}
    return {"recording": rec.object_id, "hashed_bytes": found.data_bytes,
            "usable": fields["usable"]}


def handle_fingerprint(job: Job, ctx: JobContext) -> dict[str, Any]:
    rec = Recording.objects.filter(object_id=job.ref).first()
    if rec is None:
        return {"skipped": "recording_deleted"}
    if rec.sha256 or rec.audio_deleted_at is not None:
        return {"recording": rec.object_id, "skipped": "nothing_to_do"}
    if rec.state != Recording.State.COMPLETED:
        raise PermanentJobError(f"recording {rec.object_id} is {rec.state}, not completed")
    return fingerprint_recording(rec, timezone.now())


jobs.register(Job.Kind.FINISH_CHECK, handle_finish_check)
jobs.register(Job.Kind.FINGERPRINT, handle_fingerprint)
