"""Audio_Reader layout/length/prefix hash and the `fingerprint` job handler (task 2.6)."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from bots.models import Job, Meeting, Recording
from bots.recordings import resolve_recording_path
from bots.test_sweeper import wav_bytes
from bots.transcription import audio, sweeper


class AudioLayoutTests(SimpleTestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="meetbot-audio-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, data: bytes) -> Path:
        path = self.dir / "a.wav"
        path.write_bytes(data)
        return path

    def test_data_offset_is_found_past_a_list_chunk(self) -> None:
        path = self.write(wav_bytes(b"\x01\x00" * 10))
        layout = audio.read_layout(path)
        # RIFF(12) + fmt(8+16) + LIST(8+4) + data header(8)
        self.assertEqual(layout.data_offset, 56)
        self.assertEqual((layout.sample_rate, layout.channels, layout.block_align),
                         (16000, 1, 2))

    def test_length_ignores_header_and_odd_trailing_byte(self) -> None:
        path = self.write(wav_bytes(b"\x01\x00" * 16000, header_data_size=0) + b"\x07")
        found = audio.probe(path)
        self.assertEqual((found.data_bytes, found.duration_ms), (32000, 1000))

    def test_hashed_bytes_caps_the_usable_length(self) -> None:
        path = self.write(wav_bytes(b"\x01\x00" * 16000))
        self.assertEqual(audio.probe(path, hashed_bytes=16000).duration_ms, 500)

    def test_prefix_hash_covers_pcm_only(self) -> None:
        pcm = bytes(range(256)) * 10
        path = self.write(wav_bytes(pcm))
        layout = audio.read_layout(path)
        self.assertEqual(audio.prefix_sha256(path, layout.data_offset, 100),
                         hashlib.sha256(pcm[:100]).hexdigest())

    def test_garbage_is_unreadable(self) -> None:
        with self.assertRaises(audio.UnreadableAudio):
            audio.read_layout(self.write(b"not a wav file at all"))


class FingerprintHandlerTests(TestCase):
    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="meetbot-fp-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=root)
        override.enable()
        self.addCleanup(override.disable)
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/fpr-abcd-efg")

    def recording(self, data: bytes | None) -> Recording:
        rel = f"{self.meeting.meeting_key}/{self.meeting.object_id}/x.wav"
        if data is not None:
            path = resolve_recording_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return Recording.objects.create(
            meeting=self.meeting, meeting_key=self.meeting.meeting_key, file_path=rel,
            state=Recording.State.COMPLETED, sample_rate=16000, started_at=timezone.now())

    def run_job(self, rec: Recording) -> Recording:
        job = Job(kind=Job.Kind.FINGERPRINT, meeting=self.meeting, ref=rec.object_id)
        sweeper.handle_fingerprint(job, ctx=None)
        rec.refresh_from_db()
        return rec

    def test_fingerprint_is_stored_once_and_marks_usable(self) -> None:
        pcm = b"\x02\x00" * 32000                     # 2 s
        rec = self.run_job(self.recording(wav_bytes(pcm)))
        self.assertEqual(rec.sha256, hashlib.sha256(pcm).hexdigest())
        self.assertEqual((rec.hashed_bytes, rec.integrity, rec.usable),
                         (len(pcm), Recording.Integrity.OK, Recording.Usable.YES))
        first = rec.fingerprinted_at
        path = resolve_recording_path(rec.file_path)
        path.write_bytes(path.read_bytes() + b"\x03\x00" * 100)   # appended later
        rec = self.run_job(rec)
        self.assertEqual((rec.hashed_bytes, rec.fingerprinted_at), (len(pcm), first))

    def test_short_recording_is_unusable(self) -> None:
        rec = self.run_job(self.recording(wav_bytes(b"\x02\x00" * 8000)))   # 0.5 s
        self.assertEqual((rec.usable, rec.unusable_reason), (Recording.Usable.NO, "too_short"))

    def test_missing_file_is_unusable_and_succeeds(self) -> None:
        rec = self.run_job(self.recording(None))
        self.assertEqual((rec.usable, rec.unusable_reason), (Recording.Usable.NO, "missing"))
        self.assertEqual(rec.sha256, "")

    def test_unreadable_file_is_unusable(self) -> None:
        rec = self.run_job(self.recording(b"garbage"))
        self.assertEqual((rec.usable, rec.unusable_reason), (Recording.Usable.NO, "unreadable"))
