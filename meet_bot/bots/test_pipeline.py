"""The `transcribe_meeting` job end to end (spec task 6.9; Req 4.6, 5.8, 8.8, 11.8-11.9, 13).

Real database rows, real WAV fixtures on disk, real turn/unit/assembly code - only the
providers are fakes, so no network and no model cost. Each test builds an occurrence with
one or two recordings, Speaker_Events (or legacy captions), then runs the handler through a
`JobContext`.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    Recording,
    SpeakerEvent,
    SpeakerTurn,
    TranscriptLine,
    UnitResult,
    Utterance,
)
from bots.services.join import JoinRequest, join_meeting
from bots.test_audio_vad import build, write_wav
from bots.transcription import pipeline
from bots.transcription.jobs import JobContext, JobQueue
from bots.transcription.providers.base import ProviderError
from bots.transcription.providers.fake import FakeSpeechProvider, FakeTextProvider

SEGMENTS = [("quiet", 500), ("tone", 2000), ("quiet", 2500), ("tone", 1800), ("quiet", 500)]
# The two speech regions of SEGMENTS, in milliseconds from the start of the WAV.
FIRST_SPEECH = (500, 2500)
SECOND_SPEECH = (5000, 6800)

PIPELINE_SETTINGS = dict(
    TRANSCRIPT_ENABLED=True, TRANSCRIPT_LLM_API_KEY="sk-test", TRANSCRIPT_LLM_MODEL="m1",
    TRANSCRIPT_LLM_PROVIDER="fake", TRANSCRIPT_TEXT_MODEL="", TRANSCRIPT_HINDI_SCRIPT="roman",
    TRANSCRIPT_PROMPT_CONTEXT_CHARS=500, TRANSCRIPT_MAX_AUDIO_MINUTES=240,
    TRANSCRIPT_MAX_COST_PER_MEETING=0.0, TRANSCRIPT_AUDIO_PRICE_PER_MINUTE=0.0,
    RECORDING_ENABLED=True,
)


class PipelineMixin:
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="meetbot-pipeline-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=self.root, **PIPELINE_SETTINGS)
        override.enable()
        self.addCleanup(override.disable)
        self.speech = FakeSpeechProvider(default="hello everyone")
        self.text = FakeTextProvider()
        pipeline.set_provider_factories(speech=lambda: self.speech,
                                        text=lambda: self.text)
        self.addCleanup(pipeline.set_provider_factories, None, None)
        self.bot = join_meeting(JoinRequest(
            meeting_url="https://meet.google.com/pip-eline-abc", name="Meet Bot")).bot
        self.meeting = self.bot.meeting
        Bot.objects.filter(pk=self.bot.pk).update(state=Bot.State.ENDED,
                                                  end_reason=Bot.EndReason.MEETING_ENDED)
        self.bot.refresh_from_db()
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")
        self.bikram = Participant.objects.create(meeting=self.meeting, uuid="Bikram",
                                                 full_name="Bikram")

    def fresh_occurrence(self, suffix: str) -> None:
        """Swap in another occurrence (its own Meet code), for grid-style tests."""
        self.bot = join_meeting(JoinRequest(
            meeting_url=f"https://meet.google.com/pip-{suffix}-xyz", name="Meet Bot")).bot
        self.meeting = self.bot.meeting
        Bot.objects.filter(pk=self.bot.pk).update(state=Bot.State.ENDED,
                                                  end_reason=Bot.EndReason.MEETING_ENDED)
        self.bot.refresh_from_db()
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")
        self.bikram = Participant.objects.create(meeting=self.meeting, uuid="Bikram",
                                                 full_name="Bikram")

    # ---- fixtures ---------------------------------------------------------------------
    def make_recording(self, offset_ms: int = 0, segments=None, duration_ms: int | None = None,
                       **fields) -> Recording:
        relative = f"{self.meeting.meeting_key}/{self.meeting.object_id}/rec{offset_ms}.wav"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        write_wav(path, build(segments or SEGMENTS))
        started = timezone.now() - timedelta(minutes=10) + timedelta(milliseconds=offset_ms)
        total = duration_ms if duration_ms is not None else sum(
            length for _kind, length in (segments or SEGMENTS))
        defaults = dict(meeting=self.meeting, bot=self.bot,
                        meeting_key=self.meeting.meeting_key,
                        file_path=relative, state=Recording.State.COMPLETED,
                        sample_rate=16000, channels=1, started_at=started,
                        ended_at=started + timedelta(milliseconds=total),
                        duration_ms=total, size_bytes=path.stat().st_size,
                        integrity=Recording.Integrity.OK, usable=Recording.Usable.YES)
        defaults.update(fields)
        return Recording.objects.create(**defaults)

    def add_events(self, recording: Recording, participant: Participant, start_ms: int,
                   end_ms: int, block: str = "b1") -> None:
        origin = int(recording.started_at.timestamp() * 1000)
        for index, (kind, at_ms) in enumerate((("caption_start", start_ms),
                                               ("caption_end", end_ms))):
            SpeakerEvent.objects.create(meeting=self.meeting, participant=participant,
                                        bot=self.bot, kind=kind, at_ms=origin + at_ms,
                                        name_seen=participant.full_name, block_key=block)

    def run_job(self, payload: dict | None = None) -> tuple[Job, dict, JobContext]:
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting,
                                 payload=payload or {})
        ctx = JobContext(job, JobQueue(), threading.Event())
        result = pipeline.handle_transcribe_meeting(job, ctx)
        job.refresh_from_db()
        return job, result, ctx

    def version(self) -> FinalTranscript:
        return FinalTranscript.objects.filter(meeting=self.meeting).latest("version")

    def texts(self) -> list[str]:
        return list(TranscriptLine.objects.filter(final_transcript=self.version())
                    .order_by("seq").values_list("text", flat=True))


class PipelineTestBase(PipelineMixin, TestCase):
    pass


class PipelineTransactionTestBase(PipelineMixin, TransactionTestCase):
    pass


class CompletedTranscriptTests(PipelineTestBase):
    def test_a_normal_meeting_produces_a_completed_transcript(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        _job, result, _ctx = self.run_job()
        version = self.version()
        self.assertEqual(version.status, FinalTranscript.Status.COMPLETED)
        self.assertEqual(result["status"], FinalTranscript.Status.COMPLETED)
        self.assertEqual(version.speaker_source, FinalTranscript.SpeakerSource.EVENTS)
        self.assertTrue(version.speaker_timeline_available)
        self.assertEqual(version.recording_ids, [recording.pk])
        self.assertEqual(version.model, "m1")
        self.assertEqual(version.prompt_version, pipeline.PROMPT_VERSION)
        self.assertIn("TRANSCRIPT_LLM_MODEL", version.settings_snapshot)
        self.assertNotIn("TRANSCRIPT_LLM_API_KEY", version.settings_snapshot)
        lines = TranscriptLine.objects.filter(final_transcript=version).order_by("seq")
        self.assertEqual([line.speaker_name for line in lines], ["Asha", "Bikram"])
        self.assertEqual([line.attribution for line in lines], ["turn", "turn"])
        self.assertEqual(SpeakerTurn.objects.filter(final_transcript=version).count(), 2)
        self.assertEqual(version.languages, ["en"])
        self.assertGreater(version.audio_seconds_sent, 0)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.current_transcript_id, version.pk)

    def test_the_caption_transcript_is_untouched(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption line", timestamp_ms=1, duration_ms=10,
                                 source_uuid="u1")
        before = list(Utterance.objects.values_list("pk", "text", "timestamp_ms"))
        self.run_job()
        self.assertEqual(list(Utterance.objects.values_list("pk", "text", "timestamp_ms")),
                         before)

    def test_legacy_captions_are_used_when_there_are_no_events(self):
        recording = self.make_recording()
        origin = int(recording.started_at.timestamp() * 1000)
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="hello", timestamp_ms=origin + 900, duration_ms=1500,
                                 source_uuid="u1")
        self.run_job()
        version = self.version()
        self.assertEqual(version.speaker_source,
                         FinalTranscript.SpeakerSource.LEGACY_CAPTIONS)
        self.assertEqual(TranscriptLine.objects.filter(final_transcript=version,
                                                       speaker_name="Asha").count(), 1)

    def test_without_any_speaker_input_lines_are_unknown_speaker(self):
        self.make_recording()
        self.run_job()
        version = self.version()
        self.assertEqual(version.speaker_source, FinalTranscript.SpeakerSource.NONE)
        self.assertFalse(version.speaker_timeline_available)
        lines = TranscriptLine.objects.filter(final_transcript=version)
        self.assertTrue(lines.exists())
        self.assertTrue(all(line.attribution == "unknown" for line in lines))
        self.assertTrue(all(line.speaker_name == TranscriptLine.UNKNOWN_SPEAKER
                            for line in lines))

    def test_unit_results_are_stored_for_reuse(self):
        self.make_recording()
        self.run_job()
        self.assertTrue(UnitResult.objects.filter(model="m1").exists())
        for result in UnitResult.objects.all():
            self.assertEqual(result.prompt_version, pipeline.PROMPT_VERSION)

    def test_progress_phases_are_written(self):
        self.make_recording()
        job, _result, _ctx = self.run_job()
        self.assertEqual(job.progress.get("phase"), "saving")
        self.assertIn("units_total", job.progress)

    def test_the_work_folder_is_removed(self):
        self.make_recording()
        job, _result, _ctx = self.run_job()
        self.assertFalse((self.root / ".work" / str(job.pk)).exists())

    def test_the_work_folder_is_removed_after_a_failure(self):
        self.make_recording()
        with mock.patch.object(pipeline, "_prepare", side_effect=RuntimeError("boom")):
            job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
            ctx = JobContext(job, JobQueue(), threading.Event())
            with self.assertRaises(RuntimeError):
                pipeline.handle_transcribe_meeting(job, ctx)
        self.assertFalse((self.root / ".work" / str(job.pk)).exists())


class PartialAndFailedTests(PipelineTestBase):
    def test_some_failed_units_give_a_partial_transcript_with_ranges(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        self.speech.script = ["first unit is fine",
                              ProviderError("500", status=500, retryable=False)]
        self.run_job()
        version = self.version()
        self.assertEqual(version.status, FinalTranscript.Status.PARTIAL)
        self.assertEqual(version.reason, "units_failed")
        self.assertEqual(len(version.failed_ranges), 1)
        self.assertEqual(version.failed_ranges[0]["speaker"], "Bikram")
        self.assertEqual(self.texts(), ["first unit is fine"])

    def test_all_units_failing_gives_a_failed_transcript(self):
        self.make_recording()
        self.speech.default = ProviderError("500", status=500, retryable=False)
        self.speech.script = []
        self.run_job()
        version = self.version()
        self.assertEqual(version.status, FinalTranscript.Status.FAILED)
        self.assertEqual(version.reason, pipeline.ALL_UNITS_FAILED)
        self.meeting.refresh_from_db()
        self.assertIsNone(self.meeting.current_transcript_id)

    def test_no_recording_gives_failed_no_recording(self):
        self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.FAILED, pipeline.NO_RECORDING))

    def test_recording_disabled_gives_skipped(self):
        with override_settings(RECORDING_ENABLED=False):
            self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.SKIPPED, pipeline.RECORDING_DISABLED))

    def test_low_disk_gives_skipped(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(
            flags={"recording_skipped": "low_disk"})
        self.run_job()
        self.assertEqual(self.version().reason, pipeline.LOW_DISK)

    def test_never_admitted_gives_skipped(self):
        Bot.objects.filter(pk=self.bot.pk).update(
            end_reason=Bot.EndReason.NEVER_ADMITTED)
        self.run_job()
        self.assertEqual(self.version().reason, pipeline.NEVER_ADMITTED)

    def test_only_silence_gives_skipped_no_speech_audio(self):
        self.make_recording(segments=[("quiet", 4000)])
        self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.SKIPPED, pipeline.NO_SPEECH_AUDIO))
        self.assertEqual(self.speech.calls, [])

    def test_an_auth_failure_stops_the_job_at_once(self):
        self.make_recording()
        self.speech.default = ProviderError("401", status=401, auth=True)
        self.speech.script = []
        self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.FAILED, pipeline.AUTH_FAILED))
        self.assertEqual(len(self.speech.calls), 1)       # no further calls

    def test_a_failed_integrity_recording_is_skipped(self):
        self.make_recording(integrity=Recording.Integrity.FAILED)
        self.run_job()
        self.assertEqual(self.version().reason, pipeline.NO_RECORDING)

    def test_a_too_short_recording_is_not_used(self):
        self.make_recording(duration_ms=500)
        self.run_job()
        self.assertEqual(self.version().reason, pipeline.NO_RECORDING)

    def test_a_deleted_audio_file_row_is_not_used(self):
        self.make_recording(audio_deleted_at=timezone.now())
        self.run_job()
        self.assertEqual(self.version().reason, pipeline.NO_RECORDING)

    def test_nothing_is_stored_when_saving_fails_midway(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        with mock.patch.object(pipeline, "_save_lines", side_effect=RuntimeError("db")):
            with self.assertRaises(RuntimeError):
                self.run_job()
        self.assertEqual(SpeakerTurn.objects.count(), 0)
        self.assertEqual(TranscriptLine.objects.count(), 0)
        version = FinalTranscript.objects.latest("version")
        self.assertEqual(version.status, FinalTranscript.Status.PROCESSING)


class CapsAndRequeueTests(PipelineTestBase):
    def test_a_live_transcriber_requeues_without_an_attempt(self):
        self.make_recording()
        Bot.objects.filter(pk=self.bot.pk).update(state=Bot.State.JOINED,
                                                  role=Bot.Role.TRANSCRIBER,
                                                  last_heartbeat=timezone.now())
        job, result, ctx = self.run_job()
        self.assertEqual(result, {"requeued": "still_live"})
        self.assertEqual(ctx.requeue_request, (pipeline.REQUEUE_SECONDS, False))
        self.assertFalse(FinalTranscript.objects.exists())

    def test_an_open_recording_requeues(self):
        self.make_recording(state=Recording.State.RECORDING)
        _job, result, _ctx = self.run_job()
        self.assertEqual(result, {"requeued": "still_live"})

    def test_a_generous_audio_cap_changes_nothing(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        # Different texts per unit: the same text twice would (rightly) look like an echo
        # of the previous unit and cost a retry.
        self.speech.script = ["asha speaking", "bikram speaking"]
        with override_settings(TRANSCRIPT_MAX_AUDIO_MINUTES=240):
            self.run_job()
        self.assertEqual(self.version().status, FinalTranscript.Status.COMPLETED)
        self.assertEqual(len(self.speech.calls), 2)
        self.assertEqual(self.texts(), ["asha speaking", "bikram speaking"])

    def test_a_tiny_audio_cap_marks_the_transcript_partial(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        real_options = pipeline._options

        def tiny_cap(meeting, job):
            options, usage = real_options(meeting, job)
            options.max_audio_seconds = 2.5     # only the first unit fits
            return options, usage

        with mock.patch.object(pipeline, "_options", side_effect=tiny_cap):
            self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.PARTIAL, "audio_limit_exceeded"))
        self.assertEqual(len(self.speech.calls), 1)

    def test_the_cost_cap_marks_the_transcript_partial(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        with override_settings(TRANSCRIPT_AUDIO_PRICE_PER_MINUTE=60.0,
                               TRANSCRIPT_MAX_COST_PER_MEETING=1.0):
            self.run_job()
        version = self.version()
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.PARTIAL, "cost_limit_exceeded"))
        self.assertEqual(len(self.speech.calls), 1)

    def test_a_shutdown_between_units_requeues_and_keeps_the_results(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400, block="b1")
        self.add_events(recording, self.bikram, 5400, 6600, block="b2")
        cancel = threading.Event()
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        ctx = JobContext(job, JobQueue(), cancel)

        def cancel_after_first(request):
            cancel.set()
            return "first unit only"

        self.speech.script = [cancel_after_first]
        result = pipeline.handle_transcribe_meeting(job, ctx)
        self.assertEqual(result, {"requeued": "shutdown"})
        self.assertEqual(ctx.requeue_request, (pipeline.REQUEUE_SECONDS, False))
        self.assertFalse(FinalTranscript.objects.exists())
        self.assertEqual(UnitResult.objects.count(), 1)      # kept for the rerun

        # The rerun reuses the stored result and only calls for what is missing.
        # (The first job is still queued, and the queue allows one active job per meeting,
        # so it has to finish before the rerun can be queued.)
        Job.objects.filter(pk=job.pk).update(status=Job.Status.DONE)
        self.speech.script = []
        self.speech.default = "second unit"
        job2 = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting,
                                  payload={"reuse_unit_results": True})
        self.assertNotEqual(job2.pk, job.pk)
        pipeline.handle_transcribe_meeting(job2, JobContext(job2, JobQueue(),
                                                            threading.Event()))
        self.assertEqual(self.version().status, FinalTranscript.Status.COMPLETED)
        self.assertIn("first unit only", " ".join(self.texts()))


class VersionTests(PipelineTestBase):
    def test_a_new_version_becomes_current(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.run_job()
        first = self.version()
        self.run_job()
        second = self.version()
        self.assertEqual(second.version, first.version + 1)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.current_transcript_id, second.pk)

    def test_a_failed_version_keeps_the_previous_one_current(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.run_job()
        good = self.version()
        self.speech.default = ProviderError("500", status=500)
        self.speech.script = []
        self.run_job()
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.current_transcript_id, good.pk)
        self.assertEqual(self.version().status, FinalTranscript.Status.FAILED)

    def test_processing_versions_do_not_become_current(self):
        self.make_recording()
        with mock.patch.object(pipeline, "_prepare", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_job()
        self.meeting.refresh_from_db()
        self.assertIsNone(self.meeting.current_transcript_id)

    def test_legacy_timing_is_recorded(self):
        recording = self.make_recording(timing_version=1)
        self.add_events(recording, self.asha, 900, 2400)
        self.run_job()
        self.assertTrue(self.version().timing_legacy)

    def test_lines_stay_inside_the_recording_span(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.run_job()
        version = self.version()
        for line in TranscriptLine.objects.filter(final_transcript=version):
            self.assertLessEqual(line.start_ms, line.end_ms)
            self.assertGreaterEqual(line.start_ms, 0)
            self.assertLessEqual(line.end_ms, recording.duration_ms)


class OverlappingRecordingTests(PipelineTransactionTestBase):
    """Two Recordings mean two unit groups, so the transcriber uses real threads: the rows
    they write have to be committed, hence TransactionTestCase."""

    def test_two_overlapping_recordings_never_transcribe_the_same_audio_twice(self):
        first = self.make_recording(offset_ms=0)
        second = self.make_recording(offset_ms=4000)
        self.add_events(first, self.asha, 900, 2400)
        self.run_job()
        version = self.version()
        self.assertEqual(version.recording_ids, sorted([first.pk, second.pk]))
        turns = SpeakerTurn.objects.filter(final_transcript=version)
        for turn in turns:
            self.assertIn(turn.recording_id, (first.pk, second.pk))
        # Every stored unit belongs to exactly one recording and no window repeats.
        windows = [(r.recording_id, r.send_start_ms, r.send_end_ms)
                   for r in UnitResult.objects.all()]
        self.assertEqual(len(windows), len(set(windows)))


class TransliterationTests(PipelineTestBase):
    def test_devanagari_text_is_transliterated_when_a_text_model_is_set(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.speech.default = "नमस्ते सब लोग"
        self.text.handler = lambda user: {"lines": [
            {"id": line["id"], "text": "namaste sab log"}
            for line in __import__("json").loads(user)["lines"]]}
        with override_settings(TRANSCRIPT_TEXT_MODEL="gpt-text"):
            self.run_job()
        version = self.version()
        self.assertTrue(version.script_normalized)
        line = TranscriptLine.objects.filter(final_transcript=version).first()
        self.assertEqual(line.text, "namaste sab log")
        self.assertEqual(line.text_original, "नमस्ते सब लोग")

    def test_devanagari_is_kept_when_the_script_setting_says_so(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.speech.default = "नमस्ते सब लोग"
        with override_settings(TRANSCRIPT_HINDI_SCRIPT="devanagari",
                               TRANSCRIPT_TEXT_MODEL="gpt-text"):
            self.run_job()
        self.assertEqual(self.text.calls, [])
        self.assertEqual(TranscriptLine.objects.first().text, "नमस्ते सब लोग")

    def test_without_a_text_model_the_script_is_not_normalised(self):
        recording = self.make_recording()
        self.add_events(recording, self.asha, 900, 2400)
        self.speech.default = "नमस्ते सब लोग"
        self.run_job()
        version = self.version()
        self.assertFalse(version.script_normalized)
        self.assertEqual(TranscriptLine.objects.first().text, "नमस्ते सब लोग")
