"""Queue transcripts for occurrences recorded before this feature (Req 14.6, 14.7).

    manage.py backfill_transcripts --dry-run
    manage.py backfill_transcripts --since 2026-10-01 --limit 20
    manage.py backfill_transcripts --meeting mtg_abc123

Picks ended occurrences that have at least one usable Recording and no Final_Transcript
yet, oldest first. `--dry-run` lists them and queues nothing.
"""

from __future__ import annotations

from datetime import datetime, time as dt_time, timezone as dt_timezone
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from bots.models import FinalTranscript, Job, Meeting
from bots.transcription.jobs import JobQueue
from bots.transcription.pipeline import usable_recordings

DEFAULT_LIMIT = 50


class Command(BaseCommand):
    help = "Queue post-meeting transcripts for older occurrences that have none."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--since", help="only occurrences created on or after this "
                                            "date (YYYY-MM-DD)")
        parser.add_argument("--meeting", help="one occurrence's object_id (mtg_...)")
        parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                            help=f"how many jobs to queue at most (default {DEFAULT_LIMIT})")
        parser.add_argument("--dry-run", action="store_true", dest="dry_run",
                            help="list what would be queued and stop")

    def handle(self, *args: Any, **options: Any) -> None:
        queryset = Meeting.objects.filter(state=Meeting.State.ENDED).order_by("created_at",
                                                                              "pk")
        if options.get("meeting"):
            queryset = Meeting.objects.filter(object_id=options["meeting"])
            if not queryset.exists():
                raise CommandError(f"no meeting with object_id {options['meeting']!r}")
        if options.get("since"):
            queryset = queryset.filter(created_at__gte=self._since(options["since"]))
        limit = max(0, int(options["limit"]))
        queued = 0
        for meeting in queryset.iterator():
            if queued >= limit:
                break
            if FinalTranscript.objects.filter(meeting=meeting).exists():
                continue
            if Job.objects.filter(meeting=meeting, kind=Job.Kind.TRANSCRIBE_MEETING,
                                  status__in=Job.ACTIVE_STATUSES).exists():
                continue
            if not usable_recordings(meeting):
                continue
            queued += 1
            if options["dry_run"]:
                self.stdout.write(f"would queue {meeting.object_id} "
                                  f"({meeting.occurrence_date} #{meeting.occurrence_index})")
                continue
            job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=meeting,
                                     payload={"requested_by": "backfill_transcripts"})
            self.stdout.write(f"queued job {job.pk} for {meeting.object_id}")
        verb = "would queue" if options["dry_run"] else "queued"
        self.stdout.write(f"{verb} {queued} job(s)")

    @staticmethod
    def _since(value: str) -> datetime:
        try:
            day = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise CommandError(f"--since must be YYYY-MM-DD, got {value!r}") from exc
        return datetime.combine(day, dt_time.min, tzinfo=dt_timezone.utc)
