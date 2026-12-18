"""Queue one `transcribe_meeting` job for an occurrence (Req 14.1-14.3, 14.5).

    manage.py reprocess_transcript --meeting mtg_abc123
    manage.py reprocess_transcript --meeting mtg_abc123 --reuse-unit-results

Refuses while the occurrence is still being recorded, and reports (instead of duplicating)
a job that is already queued or running.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from bots.models import Bot, Job, Meeting, Recording
from bots.transcription.jobs import JobQueue


class Command(BaseCommand):
    help = "Queue a post-meeting transcript job for one occurrence."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--meeting", required=True,
                            help="the occurrence's object_id (mtg_...)")
        parser.add_argument("--reuse-unit-results", action="store_true",
                            dest="reuse",
                            help="reuse stored clip results with the same model and prompt")

    def handle(self, *args: Any, **options: Any) -> None:
        meeting = Meeting.objects.filter(object_id=options["meeting"]).first()
        if meeting is None:
            raise CommandError(f"no meeting with object_id {options['meeting']!r}")
        if recording_in_progress(meeting):
            raise CommandError("the occurrence is still being recorded; try again when it "
                               "has finished (recording_in_progress)")
        existing = active_job(meeting)
        if existing is not None:
            self.stdout.write(f"job {existing.pk} is already {existing.status}; "
                              f"nothing queued")
            return
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=meeting,
                                 payload={"reuse_unit_results": bool(options["reuse"]),
                                          "requested_by": "reprocess_transcript"})
        self.stdout.write(f"queued job {job.pk} for {meeting.object_id}")


def recording_in_progress(meeting: Meeting) -> bool:
    """Req 14.5: a Recording still open with a live bot blocks reprocessing."""
    if not meeting.recordings.filter(state=Recording.State.RECORDING).exists():
        return False
    return meeting.live_bots().filter(role=Bot.Role.TRANSCRIBER).exists()


def active_job(meeting: Meeting) -> Job | None:
    """The queued or running transcript job of this occurrence, if any (Req 14.2)."""
    return Job.objects.filter(meeting=meeting, kind=Job.Kind.TRANSCRIBE_MEETING,
                              status__in=Job.ACTIVE_STATUSES).order_by("pk").first()
