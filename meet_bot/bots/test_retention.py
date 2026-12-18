"""Audio retention (spec task 9.3; Req 26).

Real files in a temporary `RECORDINGS_DIR`, real rows, no network. Every rule gets its own
fixture: too new, kept for a reason, deleted, already deleted, work folders.
"""

from __future__ import annotations

import shutil
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    ParticipantPresence,
    Recording,
    SpeakerEvent,
    Utterance,
)
from bots.services.join import JoinRequest, join_meeting
from bots.transcription import retention, sweeper
from bots.transcription.jobs import JobQueue

URL = "https://meet.google.com/ret-entio-nxx"


@override_settings(AUDIO_RETENTION_DAYS=30, AUDIO_RETENTION_KEEP_UNPROCESSED=True,
                   AUDIO_EVIDENCE_HOLD_DEFAULT=True)
class RetentionTestBase(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="meetbot-retention-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=self.root)
        override.enable()
        self.addCleanup(override.disable)
        self.now = timezone.now()
        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Bot")).bot
        self.meeting = self.bot.meeting
        self.end_meeting()

    def end_meeting(self, evidence_hold: bool = False) -> None:
        Bot.objects.filter(pk=self.bot.pk).update(
            state=Bot.State.ENDED, end_reason=Bot.EndReason.MEETING_ENDED)
        Meeting.objects.filter(pk=self.meeting.pk).update(
            state=Meeting.State.ENDED, evidence_hold=evidence_hold,
            started_at=self.now - timedelta(days=60),
            ended_at=self.now - timedelta(days=60) + timedelta(minutes=5))
        self.meeting.refresh_from_db()

    def make_recording(self, age_days: int = 60, name: str = "old.wav",
                       **fields) -> Recording:
        relative = f"ret-entio-nxx/{self.meeting.object_id}/{name}"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)
        ended = self.now - timedelta(days=age_days)
        defaults = dict(meeting=self.meeting, bot=self.bot,
                        meeting_key=self.meeting.meeting_key, file_path=relative,
                        state=Recording.State.COMPLETED, sample_rate=16000, channels=1,
                        started_at=ended - timedelta(minutes=5), ended_at=ended,
                        duration_ms=300_000, size_bytes=2048, sha256="b" * 64,
                        hashed_bytes=2048, integrity=Recording.Integrity.OK,
                        usable=Recording.Usable.YES)
        defaults.update(fields)
        return Recording.objects.create(**defaults)

    def completed_version(self) -> FinalTranscript:
        return FinalTranscript.objects.create(
            meeting=self.meeting, version=1, status=FinalTranscript.Status.COMPLETED,
            completed_at=self.now)

    def path_of(self, recording: Recording) -> Path:
        return self.root / recording.file_path


class DeletionRuleTests(RetentionTestBase):
    def test_old_audio_of_a_processed_occurrence_is_deleted(self):
        self.completed_version()
        recording = self.make_recording()
        report = retention.run(self.now)
        self.assertEqual(report.deleted, [recording.object_id])
        self.assertEqual(report.bytes_freed, 2048)
        self.assertFalse(self.path_of(recording).exists())
        recording.refresh_from_db()
        self.assertIsNotNone(recording.audio_deleted_at)

    def test_recent_audio_is_kept(self):
        self.completed_version()
        recording = self.make_recording(age_days=5)
        report = retention.run(self.now)
        self.assertEqual(report.deleted, [])
        self.assertTrue(self.path_of(recording).exists())

    def test_retention_can_be_switched_off(self):
        self.completed_version()
        recording = self.make_recording()
        with override_settings(AUDIO_RETENTION_DAYS=0):
            report = retention.run(self.now)
        self.assertEqual(report.deleted, [])
        self.assertTrue(self.path_of(recording).exists())

    def test_an_active_occurrence_is_kept(self):
        self.completed_version()
        recording = self.make_recording()
        Meeting.objects.filter(pk=self.meeting.pk).update(state=Meeting.State.ACTIVE)
        report = retention.run(self.now)
        self.assertEqual(report.kept.get("active_occurrence"), 1)
        self.assertTrue(self.path_of(recording).exists())

    def test_an_active_job_keeps_the_audio(self):
        self.completed_version()
        recording = self.make_recording()
        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        report = retention.run(self.now)
        self.assertEqual(report.kept.get("active_job"), 1)
        self.assertTrue(self.path_of(recording).exists())

    def test_evidence_hold_keeps_the_audio(self):
        self.completed_version()
        recording = self.make_recording()
        Meeting.objects.filter(pk=self.meeting.pk).update(evidence_hold=True)
        report = retention.run(self.now)
        self.assertEqual(report.kept.get("evidence_hold"), 1)
        self.assertTrue(self.path_of(recording).exists())

    def test_an_unprocessed_occurrence_is_kept_by_default(self):
        recording = self.make_recording()
        report = retention.run(self.now)
        self.assertEqual(report.kept.get("unprocessed"), 1)
        self.assertTrue(self.path_of(recording).exists())

    def test_keep_unprocessed_can_be_switched_off(self):
        recording = self.make_recording()
        with override_settings(AUDIO_RETENTION_KEEP_UNPROCESSED=False):
            report = retention.run(self.now)
        self.assertEqual(report.deleted, [recording.object_id])
        self.assertFalse(self.path_of(recording).exists())

    def test_a_row_already_marked_is_not_touched_again(self):
        self.completed_version()
        recording = self.make_recording()
        retention.run(self.now)
        first = Recording.objects.get(pk=recording.pk).audio_deleted_at
        report = retention.run(self.now)
        self.assertEqual(report.deleted, [])
        self.assertEqual(Recording.objects.get(pk=recording.pk).audio_deleted_at, first)

    def test_a_missing_file_still_marks_the_row(self):
        self.completed_version()
        recording = self.make_recording()
        self.path_of(recording).unlink()
        report = retention.run(self.now)
        self.assertEqual(report.deleted, [recording.object_id])
        self.assertEqual(report.missing, [recording.object_id])
        recording.refresh_from_db()
        self.assertIsNotNone(recording.audio_deleted_at)


class RowsKeptTests(RetentionTestBase):
    """Req 26.5: only the file goes."""

    def test_every_other_row_survives(self):
        self.completed_version()
        recording = self.make_recording()
        participant = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                                 full_name="Asha")
        SpeakerEvent.objects.create(meeting=self.meeting, participant=participant,
                                     kind="caption_start", at_ms=1, name_seen="Asha")
        ParticipantPresence.objects.create(meeting=self.meeting, participant=participant,
                                           joined_at=self.now, source="panel")
        Utterance.objects.create(meeting=self.meeting, participant=participant,
                                 text="hello", timestamp_ms=1, duration_ms=1,
                                 source_uuid="u1")
        retention.run(self.now)
        recording.refresh_from_db()
        self.assertEqual(recording.sha256, "b" * 64)
        self.assertEqual(recording.hashed_bytes, 2048)
        self.assertEqual(SpeakerEvent.objects.count(), 1)
        self.assertEqual(ParticipantPresence.objects.count(), 1)
        self.assertEqual(Utterance.objects.count(), 1)
        self.assertEqual(FinalTranscript.objects.count(), 1)
        self.assertEqual(Recording.objects.count(), 1)


class WorkFolderTests(RetentionTestBase):
    """Req 26.6."""

    def work_dir(self, name: str, age_hours: float) -> Path:
        import os

        folder = self.root / retention.WORK_DIR_NAME / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "clip.wav").write_bytes(b"x")
        stamp = (self.now - timedelta(hours=age_hours)).timestamp()
        os.utime(folder, (stamp, stamp))
        return folder

    def test_an_old_folder_of_a_finished_job_is_removed(self):
        folder = self.work_dir("42", 30)
        report = retention.run(self.now)
        self.assertEqual(report.work_dirs, ["42"])
        self.assertFalse(folder.exists())

    def test_a_young_folder_is_kept(self):
        folder = self.work_dir("43", 2)
        retention.run(self.now)
        self.assertTrue(folder.exists())

    def test_a_running_jobs_folder_is_kept(self):
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        Job.objects.filter(pk=job.pk).update(status=Job.Status.RUNNING)
        folder = self.work_dir(str(job.pk), 30)
        retention.run(self.now)
        self.assertTrue(folder.exists())


class DryRunTests(RetentionTestBase):
    def test_dry_run_changes_nothing_but_lists_everything(self):
        self.completed_version()
        recording = self.make_recording()
        folder = self.root / retention.WORK_DIR_NAME / "7"
        folder.mkdir(parents=True)
        import os

        stamp = (self.now - timedelta(hours=48)).timestamp()
        os.utime(folder, (stamp, stamp))
        report = retention.run(self.now, dry_run=True)
        self.assertEqual(report.deleted, [recording.object_id])
        self.assertEqual(report.work_dirs, ["7"])
        self.assertTrue(self.path_of(recording).exists())
        self.assertTrue(folder.exists())
        recording.refresh_from_db()
        self.assertIsNone(recording.audio_deleted_at)


class PurgeCommandTests(RetentionTestBase):
    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("purge_audio", *args, stdout=out)
        return out.getvalue()

    def test_the_command_deletes_and_reports(self):
        self.completed_version()
        recording = self.make_recording()
        output = self.run_command()
        self.assertIn(f"deleted {recording.object_id}", output)
        self.assertFalse(self.path_of(recording).exists())

    def test_dry_run_only_lists(self):
        self.completed_version()
        recording = self.make_recording()
        output = self.run_command("--dry-run")
        self.assertIn("would delete", output)
        self.assertTrue(self.path_of(recording).exists())


class SweeperIntegrationTests(RetentionTestBase):
    """Req 26: the sweeper runs retention once per 24 h."""

    def setUp(self):
        super().setUp()
        sweeper._last_retention = None
        self.addCleanup(setattr, sweeper, "_last_retention", None)

    def test_the_first_sweep_runs_it_and_the_next_one_does_not(self):
        self.assertTrue(sweeper.run_retention_if_due(self.now))
        self.assertFalse(sweeper.run_retention_if_due(self.now + timedelta(hours=1)))
        self.assertTrue(sweeper.run_retention_if_due(self.now + timedelta(hours=25)))

    def test_a_full_sweep_deletes_old_audio(self):
        self.completed_version()
        recording = self.make_recording()
        sweeper.sweep(self.now)
        self.assertFalse(self.path_of(recording).exists())
