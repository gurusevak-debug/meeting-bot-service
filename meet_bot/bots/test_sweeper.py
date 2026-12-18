"""Sweeper, fingerprint enqueueing and finish_check (post-meeting-llm-transcript task 2.5).

Written test-first: everything below is implemented in task 2.6. Until then this module fails
to import (`FinalTranscript`, `bots.transcription.sweeper`).

Expected API (what 2.6 must provide)
------------------------------------
`bots/transcription/sweeper.py` - plain functions, all taking an explicit tz-aware `now`:

- `recover_recordings(now: datetime) -> int`
    Recording_Recovery (Req 5.2, 5.3). For every Recording in state RECORDING whose bot is
    gone (bot is None, or `bot.last_heartbeat` is null/older than
    `now - RECORDING_RECOVERY_GRACE_SECONDS`, default 300) **and** whose WAV mtime is older
    than `now - 120 s`: duration comes from the WAV `data` size (header counts ignored, via
    `transcription/audio.py`), `size_bytes` = file size, `ended_at` = file mtime (UTC), state
    COMPLETED if duration > 0 else FAILED - through the conditional `mark_finished`. A bot of
    a recovered row with a blank `end_reason` becomes FAILED / `lost_heartbeat`; an existing
    end reason is kept. Returns the number of rows closed. A still-growing file is left alone.
- `end_stale_occurrences(now: datetime) -> int`
    For each ACTIVE Meeting, inside `transaction.atomic()`, calls
    `occurrences.lock_meeting_key(meeting.meeting_key)` (looked up on the module, i.e.
    `from bots.services import occurrences`), re-checks `occurrences.meeting_is_stale` and
    calls `occurrences.end_stale`. Returns the number of occurrences ended (Req 5.5).
- `enqueue_fingerprints(now: datetime) -> int`
    Enqueues `Job(kind="fingerprint", meeting=rec.meeting, ref=rec.object_id)` for each
    COMPLETED Recording with an empty `sha256` and `audio_deleted_at` null whose file mtime is
    at least 60 s old. Returns the number of recordings considered due (dedup by JobQueue).
- `run_finish_check(meeting: Meeting, now: datetime) -> Job | None`
    Req 5.7, 5.9, 17.5. Returns the enqueued `transcribe_meeting` job, else None:
      * a live TRANSCRIBER bot, or a RECORDING row whose bot is live -> None, nothing written;
      * `meeting.post_process` false -> store ONE FinalTranscript (next version,
        status="skipped", reason="disabled_by_request") the first time; None;
      * usable recording ids (COMPLETED, integrity != failed, usable != no, audio not
        deleted; sorted list of `Recording.pk`) equal the latest FinalTranscript's
        `recording_ids` -> None;
      * otherwise (and `TRANSCRIPT_ENABLED`) -> `JobQueue().enqueue("transcribe_meeting",
        meeting=meeting, run_after=now + TRANSCRIPT_START_DELAY_SECONDS)` (default 30).
- Importing the module registers handlers for `finish_check` and `fingerprint` with
  `bots.transcription.jobs.register` (handler signature is the worker's, task 2.4).

Settings: `RECORDING_RECOVERY_GRACE_SECONDS` (300), `TRANSCRIPT_START_DELAY_SECONDS` (30),
existing `TRANSCRIPT_STALE_MEETING_SECONDS`, `TRANSCRIPT_ENABLED`.

Models:
- `Recording` gains `sha256`, `hashed_bytes`, `fingerprinted_at`, `integrity`
  (unknown|ok|failed), `usable` (unknown|yes|no), `unusable_reason`, `audio_deleted_at`.
- `Recording.mark_finished(duration_ms, size_bytes, ended_at=None) -> bool` is a conditional
  `UPDATE ... WHERE state='recording'`; it returns False and logs a WARNING when 0 rows
  changed (Req 5.11).
- `FinalTranscript` as in the design's Data Models; every field except `meeting`, `version`,
  `status` has a default.

Real WAV files are written into a temp RECORDINGS_DIR; mtimes are set with `os.utime`.
Offline, stdlib only.
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from bots.models import Bot, FinalTranscript, Job, Meeting, Recording
from bots.recordings import resolve_recording_path
from bots.services import occurrences
from bots.transcription import jobs, sweeper

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # mono, 16-bit


def wav_bytes(pcm: bytes, header_data_size: int | None = None) -> bytes:
    """A mono 16-bit WAV with a LIST chunk before `data` (so parsers must walk the chunks).

    `header_data_size` lets the header lie about the data size, as a killed recorder's does.
    """
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16)
    info = b"LIST" + struct.pack("<I", 4) + b"INFO"
    size = len(pcm) if header_data_size is None else header_data_size
    body = b"WAVE" + fmt + info + b"data" + struct.pack("<I", size) + pcm
    return b"RIFF" + struct.pack("<I", len(body)) + body


@override_settings(RECORDING_RECOVERY_GRACE_SECONDS=300, TRANSCRIPT_START_DELAY_SECONDS=30,
                   TRANSCRIPT_STALE_MEETING_SECONDS=300, TRANSCRIPT_ENABLED=True)
class SweeperTestBase(TestCase):
    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="meetbot-sweep-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=root)
        override.enable()
        self.addCleanup(override.disable)
        self.now = timezone.now()
        self._codes = iter(f"swp-{c * 4}-{c * 3}" for c in "abcdefghijklmnop")

    # ---- fixtures ----------------------------------------------------------------------
    def make_meeting(self, *, state: str = Meeting.State.ACTIVE, post_process: bool = True,
                     age_s: int = 0) -> Meeting:
        meeting = Meeting.objects.create(meeting_url=f"https://meet.google.com/{next(self._codes)}",
                                         state=state, post_process=post_process)
        if age_s:
            Meeting.objects.filter(pk=meeting.pk).update(
                created_at=self.now - timedelta(seconds=age_s))
            meeting.refresh_from_db()
        return meeting

    def make_bot(self, meeting: Meeting, *, heartbeat_age_s: int | None,
                 state: str = Bot.State.JOINED, role: str = Bot.Role.TRANSCRIBER,
                 end_reason: str = "") -> Bot:
        beat = None if heartbeat_age_s is None else self.now - timedelta(seconds=heartbeat_age_s)
        return Bot.objects.create(meeting=meeting, name="Bot", role=role, state=state,
                                  last_heartbeat=beat, end_reason=end_reason)

    def make_recording(self, meeting: Meeting, bot: Bot | None, *, seconds: float = 2.0,
                       mtime_age_s: int = 600, state: str = Recording.State.RECORDING,
                       header_data_size: int | None = None, **fields) -> Recording:
        self._file_no = getattr(self, "_file_no", 0) + 1
        rel = f"{meeting.meeting_key}/{meeting.object_id}/{self._file_no:03d}.wav"
        path = resolve_recording_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        pcm = b"\x01\x00" * int(seconds * SAMPLE_RATE)
        path.write_bytes(wav_bytes(pcm, header_data_size))
        self.set_mtime(path, mtime_age_s)
        return Recording.objects.create(
            meeting=meeting, bot=bot, meeting_key=meeting.meeting_key, file_path=rel,
            state=state, sample_rate=SAMPLE_RATE, started_at=self.now - timedelta(minutes=20),
            **fields)

    def set_mtime(self, path: Path, age_s: int) -> None:
        stamp = (self.now - timedelta(seconds=age_s)).timestamp()
        os.utime(path, (stamp, stamp))

    def path_of(self, recording: Recording) -> Path:
        return resolve_recording_path(recording.file_path)


class RecordingRecoveryTests(SweeperTestBase):
    def test_dead_bot_and_old_file_is_closed_from_the_file(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        rec = self.make_recording(meeting, bot, seconds=2.5, mtime_age_s=600)

        self.assertEqual(sweeper.recover_recordings(self.now), 1)

        rec.refresh_from_db()
        self.assertEqual(rec.state, Recording.State.COMPLETED)
        self.assertEqual(rec.duration_ms, 2500)
        self.assertEqual(rec.size_bytes, self.path_of(rec).stat().st_size)
        mtime = datetime.fromtimestamp(self.path_of(rec).stat().st_mtime, tz=dt_timezone.utc)
        self.assertAlmostEqual(rec.ended_at.timestamp(), mtime.timestamp(), delta=0.001)

    def test_duration_comes_from_data_size_not_header_frame_count(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        # A killed recorder never rewrote the header: it claims 0 bytes of data.
        rec = self.make_recording(meeting, bot, seconds=3.0, header_data_size=0)

        sweeper.recover_recordings(self.now)

        rec.refresh_from_db()
        self.assertEqual(rec.state, Recording.State.COMPLETED)
        self.assertEqual(rec.duration_ms, 3000)

    def test_header_without_audio_is_failed(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        rec = self.make_recording(meeting, bot, seconds=0)

        sweeper.recover_recordings(self.now)

        rec.refresh_from_db()
        self.assertEqual(rec.state, Recording.State.FAILED)
        self.assertEqual(rec.duration_ms, 0)

    def test_growing_file_is_left_alone(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        rec = self.make_recording(meeting, bot, mtime_age_s=30)   # written 30 s ago

        self.assertEqual(sweeper.recover_recordings(self.now), 0)

        rec.refresh_from_db()
        bot.refresh_from_db()
        self.assertEqual(rec.state, Recording.State.RECORDING)
        self.assertEqual((bot.state, bot.end_reason), (Bot.State.JOINED, ""))

    def test_bot_within_grace_time_is_left_alone(self) -> None:
        meeting = self.make_meeting()
        # Past the 60 s liveness timeout but inside the 300 s recovery grace.
        bot = self.make_bot(meeting, heartbeat_age_s=100)
        rec = self.make_recording(meeting, bot, mtime_age_s=600)

        self.assertEqual(sweeper.recover_recordings(self.now), 0)

        rec.refresh_from_db()
        self.assertEqual(rec.state, Recording.State.RECORDING)

    def test_bot_without_end_reason_becomes_lost_heartbeat(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        self.make_recording(meeting, bot)

        sweeper.recover_recordings(self.now)

        bot.refresh_from_db()
        self.assertEqual((bot.state, bot.end_reason),
                         (Bot.State.FAILED, Bot.EndReason.LOST_HEARTBEAT))

    def test_existing_end_reason_is_kept(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900, state=Bot.State.FAILED,
                            end_reason=Bot.EndReason.ERROR)
        self.make_recording(meeting, bot)

        sweeper.recover_recordings(self.now)

        bot.refresh_from_db()
        self.assertEqual(bot.end_reason, Bot.EndReason.ERROR)

    def test_bot_closing_after_recovery_changes_nothing_and_warns(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=900)
        rec = self.make_recording(meeting, bot, seconds=2.0)
        stale_copy = Recording.objects.get(pk=rec.pk)   # the bot's in-memory row
        sweeper.recover_recordings(self.now)

        with self.assertLogs("bots", level="WARNING"):
            closed = stale_copy.mark_finished(duration_ms=9999, size_bytes=1)

        self.assertFalse(closed)
        rec.refresh_from_db()
        self.assertEqual((rec.state, rec.duration_ms), (Recording.State.COMPLETED, 2000))

    def test_mark_finished_closes_an_open_row(self) -> None:
        meeting = self.make_meeting()
        rec = self.make_recording(meeting, self.make_bot(meeting, heartbeat_age_s=0))

        self.assertTrue(rec.mark_finished(duration_ms=1500, size_bytes=48044))

        rec.refresh_from_db()
        self.assertEqual((rec.state, rec.duration_ms, rec.size_bytes),
                         (Recording.State.COMPLETED, 1500, 48044))
        self.assertIsNotNone(rec.ended_at)


class StaleOccurrenceTests(SweeperTestBase):
    def test_stale_occurrence_is_ended_under_the_key_lock(self) -> None:
        stale = self.make_meeting(age_s=1200)
        dead = self.make_bot(stale, heartbeat_age_s=900)
        fresh = self.make_meeting()
        self.make_bot(fresh, heartbeat_age_s=0)
        seen: list[tuple[str, bool]] = []
        real_lock = occurrences.lock_meeting_key

        def spy(key: str) -> None:
            seen.append((key, connection.in_atomic_block))
            real_lock(key)

        with mock.patch.object(occurrences, "lock_meeting_key", side_effect=spy):
            self.assertEqual(sweeper.end_stale_occurrences(self.now), 1)

        self.assertIn((stale.meeting_key, True), seen)
        stale.refresh_from_db()
        fresh.refresh_from_db()
        dead.refresh_from_db()
        self.assertEqual(stale.state, Meeting.State.ENDED)
        self.assertEqual(fresh.state, Meeting.State.ACTIVE)
        self.assertEqual(dead.end_reason, Bot.EndReason.LOST_HEARTBEAT)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.FINISH_CHECK, meeting=stale).exists())


class FingerprintEnqueueTests(SweeperTestBase):
    def fingerprint_refs(self) -> set[str]:
        return set(Job.objects.filter(kind=Job.Kind.FINGERPRINT).values_list("ref", flat=True))

    def test_only_settled_completed_unhashed_recordings_get_a_job(self) -> None:
        meeting = self.make_meeting()
        bot = self.make_bot(meeting, heartbeat_age_s=0)
        due = self.make_recording(meeting, bot, state=Recording.State.COMPLETED, mtime_age_s=60)
        self.make_recording(meeting, bot, state=Recording.State.COMPLETED, mtime_age_s=30)
        self.make_recording(meeting, bot, state=Recording.State.RECORDING, mtime_age_s=600)
        self.make_recording(meeting, bot, state=Recording.State.COMPLETED, mtime_age_s=600,
                            sha256="0" * 64, hashed_bytes=100)

        sweeper.enqueue_fingerprints(self.now)

        self.assertEqual(self.fingerprint_refs(), {due.object_id})
        job = Job.objects.get(kind=Job.Kind.FINGERPRINT)
        self.assertEqual(job.meeting_id, meeting.pk)

    def test_second_sweep_does_not_duplicate_the_job(self) -> None:
        meeting = self.make_meeting()
        self.make_recording(meeting, None, state=Recording.State.COMPLETED, mtime_age_s=600)

        sweeper.enqueue_fingerprints(self.now)
        sweeper.enqueue_fingerprints(self.now)

        self.assertEqual(Job.objects.filter(kind=Job.Kind.FINGERPRINT).count(), 1)


class FinishCheckTests(SweeperTestBase):
    def ended_meeting_with_recording(self, **meeting_kwargs) -> tuple[Meeting, Recording]:
        meeting = self.make_meeting(state=Meeting.State.ENDED, **meeting_kwargs)
        bot = self.make_bot(meeting, heartbeat_age_s=900, state=Bot.State.ENDED,
                            end_reason=Bot.EndReason.MEETING_ENDED)
        rec = self.make_recording(meeting, bot, state=Recording.State.COMPLETED,
                                  integrity="ok", usable="yes")
        return meeting, rec

    def transcribe_jobs(self, meeting: Meeting):
        return Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING, meeting=meeting)

    def test_live_transcriber_means_no_job(self) -> None:
        meeting, _ = self.ended_meeting_with_recording()
        self.make_bot(meeting, heartbeat_age_s=0, role=Bot.Role.TRANSCRIBER)

        self.assertIsNone(sweeper.run_finish_check(meeting, self.now))
        self.assertFalse(self.transcribe_jobs(meeting).exists())
        self.assertFalse(FinalTranscript.objects.filter(meeting=meeting).exists())

    def test_open_recording_with_live_bot_means_no_job(self) -> None:
        meeting, _ = self.ended_meeting_with_recording()
        listener = self.make_bot(meeting, heartbeat_age_s=0, role=Bot.Role.LISTENER)
        self.make_recording(meeting, listener, state=Recording.State.RECORDING, mtime_age_s=1)

        self.assertIsNone(sweeper.run_finish_check(meeting, self.now))
        self.assertFalse(self.transcribe_jobs(meeting).exists())

    @override_settings(TRANSCRIPT_START_DELAY_SECONDS=45)
    def test_finished_meeting_gets_transcribe_job_after_start_delay(self) -> None:
        meeting, _ = self.ended_meeting_with_recording()

        job = sweeper.run_finish_check(meeting, self.now)

        self.assertIsNotNone(job)
        self.assertEqual(list(self.transcribe_jobs(meeting)), [job])
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.run_after, self.now + timedelta(seconds=45))

    def test_post_process_false_stores_one_skipped_version_and_no_job(self) -> None:
        meeting, _ = self.ended_meeting_with_recording(post_process=False)

        self.assertIsNone(sweeper.run_finish_check(meeting, self.now))
        self.assertIsNone(sweeper.run_finish_check(meeting, self.now))

        self.assertFalse(self.transcribe_jobs(meeting).exists())
        versions = list(FinalTranscript.objects.filter(meeting=meeting))
        self.assertEqual(len(versions), 1)
        self.assertEqual((versions[0].version, versions[0].status, versions[0].reason),
                         (1, "skipped", "disabled_by_request"))

    def test_unchanged_recording_set_means_no_job(self) -> None:
        meeting, rec = self.ended_meeting_with_recording()
        FinalTranscript.objects.create(meeting=meeting, version=1, status="completed",
                                       recording_ids=[rec.pk])

        self.assertIsNone(sweeper.run_finish_check(meeting, self.now))
        self.assertFalse(self.transcribe_jobs(meeting).exists())

    def test_added_recording_means_new_job(self) -> None:
        meeting, rec = self.ended_meeting_with_recording()
        FinalTranscript.objects.create(meeting=meeting, version=1, status="completed",
                                       recording_ids=[rec.pk])
        self.make_recording(meeting, None, state=Recording.State.COMPLETED,
                            integrity="ok", usable="yes")   # a takeover's recording

        self.assertIsNotNone(sweeper.run_finish_check(meeting, self.now))
        self.assertEqual(self.transcribe_jobs(meeting).count(), 1)


class HandlerRegistrationTests(SweeperTestBase):
    def test_finish_check_and_fingerprint_handlers_are_registered(self) -> None:
        self.assertIsNotNone(jobs.handler_for(Job.Kind.FINISH_CHECK))
        self.assertIsNotNone(jobs.handler_for(Job.Kind.FINGERPRINT))
