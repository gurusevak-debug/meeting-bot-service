"""Delete old recording audio by the retention rules (Req 26).

    manage.py purge_audio --dry-run
    manage.py purge_audio

The same code the worker's sweeper runs once per 24 h, so a manual run and the automatic one
behave identically. Rows are never deleted: only the WAV files go, and each Recording is
marked `audio_deleted_at`.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from bots.transcription import retention


class Command(BaseCommand):
    help = "Delete the audio of recordings past AUDIO_RETENTION_DAYS (rows are kept)."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--dry-run", action="store_true", dest="dry_run",
                            help="list what would be deleted and change nothing")

    def handle(self, *args: Any, **options: Any) -> None:
        report = retention.run(dry_run=bool(options["dry_run"]))
        for object_id in report.deleted:
            verb = "would delete" if report.dry_run else "deleted"
            self.stdout.write(f"{verb} {object_id}")
        for reason, count in sorted(report.kept.items()):
            self.stdout.write(f"kept {count} ({reason})")
        for name in report.work_dirs:
            self.stdout.write(f"work folder {name}")
        self.stdout.write(report.summary)
