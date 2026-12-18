"""Reprocessing, backfill and two properties (spec tasks 6.11, 6.12; Req 14, 16.2).

**Property 12: Idempotent reprocessing** - running the job twice on unchanged inputs with
`reuse_unit_results` gives equal Transcript_Lines and makes no further provider calls.
**Validates: Requirement 14.4**

**Property 16: No secret leaks** - a sentinel API key never reaches a log line, a job's
`last_error`, a settings snapshot or a job result.
**Validates: Requirement 16.2**
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import timedelta
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from bots.models import Bot, FinalTranscript, Job, Meeting, Recording, TranscriptLine
from bots.services.join import JoinRequest, join_meeting
from bots.test_pipeline import PipelineTestBase
from bots.transcription import pipeline
from bots.transcription.jobs import JobContext, JobQueue
from bots.transcription.providers.base import ProviderError
from bots.transcription.redact import REDACTED

SENTINEL_KEY = "sk-sentinel-never-log-me"


class ReprocessCommandTests(PipelineTestBase):
    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("reprocess_transcript", *args, stdout=out)
        return out.getvalue()

    def test_one_job_is_queued(self):
        output = self.run_command("--meeting", self.meeting.object_id)
        job = Job.objects.get(kind=Job.Kind.TRANSCRIBE_MEETING)
        self.assertIn(str(job.pk), output)
        self.assertEqual(job.payload.get("reuse_unit_results"), False)

    def test_reuse_is_passed_through(self):
        self.run_command("--meeting", self.meeting.object_id, "--reuse-unit-results")
        job = Job.objects.get(kind=Job.Kind.TRANSCRIBE_MEETING)
        self.assertTrue(job.payload["reuse_unit_results"])

    def test_an_active_job_is_reported_and_not_duplicated(self):
        first = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        output = self.run_command("--meeting", self.meeting.object_id)
        self.assertIn(f"job {first.pk} is already queued", output)
        self.assertEqual(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).count(), 1)

    def test_an_unknown_meeting_is_an_error(self):
        with self.assertRaises(CommandError):
            self.run_command("--meeting", "mtg_does_not_exist")

    def test_a_recording_in_progress_is_refused(self):
        self.make_recording(state=Recording.State.RECORDING)
        Bot.objects.filter(pk=self.bot.pk).update(state=Bot.State.JOINED,
                                                  role=Bot.Role.TRANSCRIBER,
                                                  last_heartbeat=timezone.now())
        with self.assertRaises(CommandError) as caught:
            self.run_command("--meeting", self.meeting.object_id)
        self.assertIn("recording_in_progress", str(caught.exception))

    def test_an_open_recording_without_a_live_bot_is_allowed(self):
        self.make_recording(state=Recording.State.RECORDING)
        self.run_command("--meeting", self.meeting.object_id)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).exists())


class BackfillCommandTests(PipelineTestBase):
    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("backfill_transcripts", *args, stdout=out)
        return out.getvalue()

    def end_meeting(self) -> None:
        Meeting.objects.filter(pk=self.meeting.pk).update(state=Meeting.State.ENDED)
        self.meeting.refresh_from_db()

    def test_an_ended_occurrence_with_audio_is_queued(self):
        self.make_recording()
        self.end_meeting()
        output = self.run_command()
        self.assertIn("queued 1 job", output)
        self.assertEqual(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).count(), 1)

    def test_dry_run_queues_nothing(self):
        self.make_recording()
        self.end_meeting()
        output = self.run_command("--dry-run")
        self.assertIn("would queue", output)
        self.assertIn(self.meeting.object_id, output)
        self.assertFalse(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).exists())

    def test_an_occurrence_with_a_transcript_is_skipped(self):
        self.make_recording()
        self.end_meeting()
        FinalTranscript.objects.create(meeting=self.meeting, version=1,
                                        status=FinalTranscript.Status.COMPLETED)
        self.assertIn("queued 0 job", self.run_command())

    def test_an_occurrence_without_usable_audio_is_skipped(self):
        self.end_meeting()
        self.assertIn("queued 0 job", self.run_command())

    def test_an_active_occurrence_is_skipped(self):
        self.make_recording()
        self.assertIn("queued 0 job", self.run_command())

    def test_the_limit_is_respected(self):
        self.make_recording()
        self.end_meeting()
        other = join_meeting(JoinRequest(meeting_url="https://meet.google.com/bac-kfill-two",
                                         name="Bot")).bot
        Meeting.objects.filter(pk=other.meeting_id).update(state=Meeting.State.ENDED)
        Recording.objects.create(meeting=other.meeting, bot=other, meeting_key="bac-kfill-two",
                                 file_path="x.wav", state=Recording.State.COMPLETED,
                                 sample_rate=16000, channels=1,
                                 started_at=timezone.now() - timedelta(minutes=5),
                                 duration_ms=5000, size_bytes=100,
                                 integrity=Recording.Integrity.OK,
                                 usable=Recording.Usable.YES)
        output = self.run_command("--limit", "1")
        self.assertIn("queued 1 job", output)

    def test_since_filters_by_date(self):
        self.make_recording()
        self.end_meeting()
        tomorrow = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        self.assertIn("queued 0 job", self.run_command("--since", tomorrow))

    def test_one_meeting_can_be_named(self):
        self.make_recording()
        self.end_meeting()
        self.assertIn("queued 1 job", self.run_command("--meeting",
                                                       self.meeting.object_id))

    def test_a_bad_since_is_an_error(self):
        with self.assertRaises(CommandError):
            self.run_command("--since", "01-10-2026")


class IdempotentReprocessingPropertyTests(PipelineTestBase):
    """Property 12: reprocessing with reuse gives the same lines and calls nothing."""

    SEEDS = range(8)

    def lines_of(self, version: FinalTranscript) -> list[tuple]:
        return list(TranscriptLine.objects.filter(final_transcript=version)
                    .order_by("seq").values_list("seq", "start_ms", "end_ms",
                                                 "speaker_name", "text", "language",
                                                 "attribution", "suspect"))

    def run_once(self, reuse: bool) -> FinalTranscript:
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting,
                                 payload={"reuse_unit_results": reuse})
        pipeline.handle_transcribe_meeting(job, JobContext(job, JobQueue(),
                                                            threading.Event()))
        Job.objects.filter(pk=job.pk).update(status=Job.Status.DONE)
        return FinalTranscript.objects.filter(meeting=self.meeting).latest("version")

    def test_property_12_idempotent_reprocessing(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                self.fresh_occurrence(f"idem{seed:02d}")
                recording = self.make_recording()
                self.add_events(recording, self.asha, rng.randrange(600, 1200),
                                rng.randrange(2200, 2600), block="b1")
                self.add_events(recording, self.bikram, rng.randrange(5000, 5600),
                                rng.randrange(6200, 6700), block="b2")
                self.speech.script = [f"asha text {seed}", f"bikram text {seed}"]
                first = self.run_once(reuse=False)
                calls_after_first = len(self.speech.calls)
                second = self.run_once(reuse=True)
                self.assertEqual(self.lines_of(second), self.lines_of(first))
                self.assertEqual(len(self.speech.calls), calls_after_first,
                                 "reprocessing with reuse called the provider again")
                self.assertEqual(second.status, first.status)
                self.assertEqual(second.languages, first.languages)


class SecretLeakPropertyTests(PipelineTestBase):
    """Property 16: a sentinel key never appears in a log, a job or a stored snapshot."""

    SEEDS = range(6)

    def failing_provider(self, rng: random.Random):
        message = f"HTTP 500 from provider using {SENTINEL_KEY}"
        options = [ProviderError(message, status=rng.choice([400, 500]),
                                 retryable=False),
                   ProviderError(message, status=401, auth=True),
                   RuntimeError(message)]
        return rng.choice(options)

    @override_settings(TRANSCRIPT_LLM_API_KEY=SENTINEL_KEY,
                       WEBHOOK_SIGNING_SECRET=SENTINEL_KEY)
    def test_property_16_no_secret_leaks(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                self.fresh_occurrence(f"leak{seed:02d}")
                recording = self.make_recording()
                self.add_events(recording, self.asha, 900, 2400)
                self.speech.script = []
                self.speech.default = self.failing_provider(rng)
                with self.assertLogs("bots", logging.DEBUG) as logs:
                    job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING,
                                             meeting=self.meeting)
                    pipeline.handle_transcribe_meeting(
                        job, JobContext(job, JobQueue(), threading.Event()))
                job.refresh_from_db()
                version = FinalTranscript.objects.filter(meeting=self.meeting).latest(
                    "version")
                haystacks = [record.getMessage() for record in logs.records]
                haystacks += [job.last_error, str(job.result), str(job.progress),
                              str(version.settings_snapshot), str(version.stats),
                              version.reason]
                for text in haystacks:
                    self.assertNotIn(SENTINEL_KEY, text, text[:200])
                self.assertNotIn("TRANSCRIPT_LLM_API_KEY", version.settings_snapshot)

    @override_settings(TRANSCRIPT_LLM_API_KEY=SENTINEL_KEY)
    def test_a_job_error_is_redacted(self):
        from bots.transcription.jobs import error_text

        self.assertEqual(error_text(RuntimeError(f"bad key {SENTINEL_KEY}")),
                         f"bad key {REDACTED}")
