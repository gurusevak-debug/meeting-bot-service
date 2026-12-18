"""Group 2 end to end: a `kill -9`'d transcriber is cleaned up by the worker (task 2.9 demo).

A real `TranscriptWorker` (default sweep, real `finish_check` / `fingerprint` handlers) runs
in a thread against the test DB. Starting point: an ACTIVE occurrence whose transcriber's
heartbeat is 15 min old and whose Recording is still RECORDING with a WAV that stopped
growing 10 min ago (header never rewritten, as after SIGKILL).

Expected end state: Recording COMPLETED with the duration from the data size and a
fingerprint, the bot FAILED/`lost_heartbeat`, the occurrence ENDED, and one
`transcribe_meeting` job that runs and stores a `skipped / no_speech_audio` version - the
fixture WAV is near-silence, so the pipeline never calls a provider (group 6; before it the
job stayed queued because no handler was registered).

Concurrency 1 keeps the main loop off the DB while a handler runs (the in-memory test DB's
shared cache fails table locks at once instead of waiting); the test thread only reads after
the worker stopped.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from bots.models import Bot, FinalTranscript, Job, Meeting, Recording
from bots.recordings import resolve_recording_path
from bots.test_sweeper import SAMPLE_RATE, wav_bytes
# importing both registers every handler the worker needs
from bots.transcription import jobs, pipeline, sweeper  # noqa: F401
from bots.transcription.config import TranscriptSettings
from bots.transcription.worker import EXIT_OK, TranscriptWorker


@override_settings(TRANSCRIPT_ENABLED=True, TRANSCRIPT_LLM_API_KEY="sk-dummy-demo",
                   TRANSCRIPT_WORKER_CONCURRENCY=1, RECORDING_RECOVERY_GRACE_SECONDS=300,
                   TRANSCRIPT_STALE_MEETING_SECONDS=300, TRANSCRIPT_START_DELAY_SECONDS=0,
                   TRANSCRIPT_RECOVERY_INTERVAL_SECONDS=60)
class KilledBotRecoveryFlowTests(TransactionTestCase):
    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="meetbot-flow-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=root)
        override.enable()
        self.addCleanup(override.disable)

    def killed_transcriber(self) -> tuple[Meeting, Bot, Recording]:
        now = timezone.now()
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/flw-demo-two")
        Meeting.objects.filter(pk=meeting.pk).update(created_at=now - timedelta(minutes=30))
        bot = Bot.objects.create(meeting=meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
                                 state=Bot.State.JOINED,
                                 last_heartbeat=now - timedelta(minutes=15))
        rel = f"{meeting.meeting_key}/{meeting.object_id}/001.wav"
        path = resolve_recording_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(wav_bytes(b"\x01\x00" * (3 * SAMPLE_RATE), header_data_size=0))
        stamp = (now - timedelta(minutes=10)).timestamp()
        os.utime(path, (stamp, stamp))
        rec = Recording.objects.create(meeting=meeting, bot=bot, meeting_key=meeting.meeting_key,
                                       file_path=rel, state=Recording.State.RECORDING,
                                       sample_rate=SAMPLE_RATE,
                                       started_at=now - timedelta(minutes=20))
        return meeting, bot, rec

    def run_worker_until(self, done: int, timeout: float = 10.0) -> TranscriptWorker:
        worker = TranscriptWorker(TranscriptSettings.from_settings(),
                                  migration_check=lambda: [], poll_seconds=0.02)
        exit_codes: list[int] = []
        thread = threading.Thread(target=lambda: exit_codes.append(worker.run()))
        thread.start()
        deadline = time.monotonic() + timeout
        while worker.finished_count < done and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)                       # a few more polls: nothing else gets claimed
        worker.request_stop()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "worker did not stop")
        self.assertEqual(exit_codes, [EXIT_OK])
        return worker

    def test_sweep_fingerprint_finish_check_and_the_transcript_job_all_run(self) -> None:
        self.assertIsNotNone(jobs.handler_for(Job.Kind.TRANSCRIBE_MEETING))
        meeting, bot, rec = self.killed_transcriber()

        # finish_check + fingerprint + transcribe_meeting
        worker = self.run_worker_until(done=3)

        self.assertEqual(worker.finished_count, 3)
        rec.refresh_from_db()
        self.assertEqual((rec.state, rec.duration_ms), (Recording.State.COMPLETED, 3000))
        self.assertEqual(len(rec.sha256), 64)
        self.assertEqual(rec.hashed_bytes, 3 * SAMPLE_RATE * 2)
        self.assertEqual((rec.integrity, rec.usable),
                         (Recording.Integrity.OK, Recording.Usable.YES))
        bot.refresh_from_db()
        self.assertEqual((bot.state, bot.end_reason),
                         (Bot.State.FAILED, Bot.EndReason.LOST_HEARTBEAT))
        meeting.refresh_from_db()
        self.assertEqual(meeting.state, Meeting.State.ENDED)

        by_kind = {kind: list(Job.objects.filter(meeting=meeting, kind=kind))
                   for kind in Job.Kind.values}
        self.assertEqual([j.status for j in by_kind[Job.Kind.FINISH_CHECK]], [Job.Status.DONE])
        self.assertEqual([(j.status, j.ref) for j in by_kind[Job.Kind.FINGERPRINT]],
                         [(Job.Status.DONE, rec.object_id)])
        transcribe = by_kind[Job.Kind.TRANSCRIBE_MEETING]
        self.assertEqual([(j.status, j.attempts) for j in transcribe], [(Job.Status.DONE, 0)])
        # The fixture WAV is near-silence, so the pipeline stores a skipped version and
        # never calls a provider (no API key is needed for that path).
        version = FinalTranscript.objects.get(meeting=meeting)
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.SKIPPED, "no_speech_audio"))
        self.assertEqual(transcribe[0].result.get("status"), FinalTranscript.Status.SKIPPED)
