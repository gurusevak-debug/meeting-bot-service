"""Audio retention (design §10; Req 26). Rows stay, files go.

`run(now, dry_run)` deletes the WAV files of old Recordings, unless the occurrence is still
ACTIVE, has a job queued or running, is on `evidence_hold`, or (with
`AUDIO_RETENTION_KEEP_UNPROCESSED`) has no `completed` transcript. Every other row - the
fingerprint, the events, the presences, the turns, the checks, the transcripts, the captions
- is kept, and the Recording is simply marked `audio_deleted_at` (Req 26.5).

It also removes `RECORDINGS_DIR/.work/<job id>/` folders older than 24 h whose job is not
running (Req 26.6).
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from bots.models import FinalTranscript, Job, Meeting, Recording
from bots.recordings import resolve_recording_path

logger = logging.getLogger(__name__)

WORK_DIR_NAME = ".work"
WORK_DIR_MAX_AGE_HOURS = 24
DEFAULT_RETENTION_DAYS = 30


@dataclass
class RetentionReport:
    """What one run did (or would do, with `dry_run`)."""

    deleted: list[str] = field(default_factory=list)      # Recording object_ids
    bytes_freed: int = 0
    kept: dict[str, int] = field(default_factory=dict)    # reason -> count
    missing: list[str] = field(default_factory=list)      # file already gone
    work_dirs: list[str] = field(default_factory=list)
    dry_run: bool = False

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    @property
    def summary(self) -> str:
        verb = "would delete" if self.dry_run else "deleted"
        return (f"{verb} {len(self.deleted)} recording file(s), "
                f"{self.bytes_freed} bytes; kept {sum(self.kept.values())} "
                f"({self.kept}); work folders: {len(self.work_dirs)}")


def retention_days() -> int:
    return int(getattr(settings, "AUDIO_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))


def keep_unprocessed() -> bool:
    return bool(getattr(settings, "AUDIO_RETENTION_KEEP_UNPROCESSED", True))


def keep_reason(recording: Recording, meeting: Meeting) -> str | None:
    """Why this recording's audio must stay, or None when it may go (Req 26.2, 26.4)."""
    if meeting.state == Meeting.State.ACTIVE:
        return "active_occurrence"
    if Job.objects.filter(meeting=meeting, status__in=Job.ACTIVE_STATUSES).exists():
        return "active_job"
    if meeting.evidence_hold:
        return "evidence_hold"
    if keep_unprocessed() and not FinalTranscript.objects.filter(
            meeting=meeting, status=FinalTranscript.Status.COMPLETED).exists():
        return "unprocessed"
    return None


def candidates(now: datetime):
    """Recordings whose audio is old enough to consider (Req 26.1)."""
    cutoff = now - timedelta(days=retention_days())
    return (Recording.objects.select_related("meeting")
            .filter(state__in=[Recording.State.COMPLETED, Recording.State.FAILED],
                    audio_deleted_at__isnull=True, ended_at__lt=cutoff)
            .order_by("ended_at", "pk"))


def run(now: datetime | None = None, dry_run: bool = False) -> RetentionReport:
    """Delete what may go, keep what may not, and tidy the work folders."""
    now = now or timezone.now()
    report = RetentionReport(dry_run=dry_run)
    if retention_days() <= 0:
        logger.info("Audio retention is switched off (AUDIO_RETENTION_DAYS=0)")
        return report
    for recording in candidates(now):
        reason = keep_reason(recording, recording.meeting)
        if reason is not None:
            report.keep(reason)
            continue
        _delete_one(recording, now, report, dry_run)
    _clean_work_dirs(now, report, dry_run)
    logger.info("Audio retention: %s", report.summary)
    return report


def _delete_one(recording: Recording, now: datetime, report: RetentionReport,
                dry_run: bool) -> None:
    try:
        path = resolve_recording_path(recording.file_path)
    except ValueError:
        logger.warning("Recording %s has an invalid path; only the row is marked",
                       recording.object_id)
        path = None
    size = 0
    if path is not None and path.is_file():
        size = path.stat().st_size
    elif path is not None:
        report.missing.append(recording.object_id)
    if dry_run:
        report.deleted.append(recording.object_id)
        report.bytes_freed += size
        return
    if path is not None and path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("Recording %s could not be deleted: %s", recording.object_id,
                           exc)
            report.keep("delete_failed")
            return
    # Conditional: a row another worker already marked is left alone.
    changed = Recording.objects.filter(pk=recording.pk,
                                       audio_deleted_at__isnull=True).update(
        audio_deleted_at=now)
    if not changed:
        report.keep("already_deleted")
        return
    report.deleted.append(recording.object_id)
    report.bytes_freed += size


def _clean_work_dirs(now: datetime, report: RetentionReport, dry_run: bool) -> None:
    """Req 26.6: `.work/<job id>/` older than 24 h whose job is not running."""
    root = Path(settings.RECORDINGS_DIR) / WORK_DIR_NAME
    if not root.is_dir():
        return
    cutoff = now.timestamp() - WORK_DIR_MAX_AGE_HOURS * 3600
    running = set(Job.objects.filter(status=Job.Status.RUNNING)
                  .values_list("pk", flat=True))
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        try:
            if folder.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        if folder.name.isdigit() and int(folder.name) in running:
            continue
        report.work_dirs.append(folder.name)
        if not dry_run:
            shutil.rmtree(folder, ignore_errors=True)
