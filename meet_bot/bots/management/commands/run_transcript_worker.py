"""Run the post-meeting transcript worker (Req 6.10; design §4).

    python manage.py run_transcript_worker

Exit codes: 0 after SIGTERM/SIGINT, 2 for invalid settings (each one is logged by name;
queued jobs are left alone), 3 when migrations were still unapplied after
TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS. Several workers may share one database.
The worker opens no network port.
"""

from __future__ import annotations

import signal
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from bots.transcription.config import TranscriptSettings
from bots.transcription.worker import EXIT_OK, TranscriptWorker

EXIT_MESSAGES = {
    2: "invalid transcript settings (see the log for each setting)",
    3: "migrations still unapplied after TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS",
}


class Command(BaseCommand):
    help = "Run the post-meeting transcript worker (DB job queue)."

    def handle(self, *args: Any, **options: Any) -> None:
        worker = TranscriptWorker(TranscriptSettings.from_settings())
        signals = (signal.SIGTERM, signal.SIGINT)
        previous = {sig: signal.signal(sig, worker.handle_signal) for sig in signals}
        try:
            code = worker.run()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if code != EXIT_OK:
            raise CommandError(f"Transcript worker exited: {EXIT_MESSAGES.get(code, code)}",
                               returncode=code)
