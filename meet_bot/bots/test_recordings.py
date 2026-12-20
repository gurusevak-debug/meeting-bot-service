"""Meeting audio recording (P22): storage paths, the parec -> WAV recorder, controller wiring
and the token-protected API. No real PulseAudio, Chrome or parec is used.
"""

from __future__ import annotations

import queue
import shutil
import socket
import tempfile
import wave
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from bots.bot_controller.bot_controller import elect_and_create_bot
from bots.live.meeting_recorder import MeetingRecorder, RecordingResult
from bots.models import Bot, Meeting, Recording
from bots.recordings import (meeting_storage_key, recording_relative_path,
                             resolve_recording_path)
from bots.test_livekit_wiring import CTRL, VOICE_SETTINGS, ControllerWiringBase

RECORDER_MODULE = "bots.live.meeting_recorder."


class TempRecordingsDirMixin:
    def make_recordings_dir(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="meetbot-rec-"))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=path)
        override.enable()
        self.addCleanup(override.disable)
        return path


# ---- storage helpers -------------------------------------------------------------------
class MeetingStorageKeyTests(SimpleTestCase):
    def test_standard_meet_url_uses_the_meet_code(self):
        self.assertEqual(meeting_storage_key("https://meet.google.com/abc-defg-hij"),
                         "abc-defg-hij")

    def test_url_variants_share_one_key(self):
        variants = ["https://meet.google.com/abc-defg-hij?authuser=0",
                    "https://meet.google.com/ABC-DEFG-HIJ/", "  meet.google.com/abc-defg-hij  "]
        self.assertEqual({meeting_storage_key(url) for url in variants}, {"abc-defg-hij"})

    def test_non_standard_url_gets_safe_stable_unique_key(self):
        first = meeting_storage_key("https://meet.google.com/lookup/team-Standup")
        self.assertEqual(first, meeting_storage_key("https://meet.google.com/lookup/team-standup?x=1"))
        self.assertRegex(first, r"^[a-z0-9-]+$")
        self.assertNotEqual(first, meeting_storage_key("https://meet.google.com/lookup/other"))


class RecordingPathTests(TempRecordingsDirMixin, SimpleTestCase):
    def test_relative_path_groups_by_meeting_key_then_session(self):
        started = datetime(2026, 10, 25, 14, 3, 9, tzinfo=dt_timezone.utc)
        self.assertEqual(recording_relative_path("abc-defg-hij", "mtg_1", "bot_2", started),
                         "abc-defg-hij/mtg_1/20261025T140309Z_bot_2.wav")

    def test_resolve_stays_inside_recordings_dir(self):
        root = self.make_recordings_dir()
        self.assertEqual(resolve_recording_path("a/b.wav"), (root / "a/b.wav").resolve())
        for bad in ("../escape.wav", "a/../../escape.wav", "/etc/passwd"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_recording_path(bad)


# ---- recorder --------------------------------------------------------------------------
class FakeParec:
    """parec stand-in: stdout yields queued chunks until terminate() (then EOF)."""

    def __init__(self, chunks=(), exit_on_drain=False):
        self.chunks: queue.Queue[bytes] = queue.Queue()
        for chunk in chunks:
            self.chunks.put(chunk)
        if exit_on_drain:
            self.chunks.put(b"")
        self.returncode = None
        self.terminated = False
        self.stdout = self

    def read(self, _size):
        return self.chunks.get(timeout=5)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0
        self.chunks.put(b"")

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.terminate()


@mock.patch(RECORDER_MODULE + "shutil.which", return_value="/usr/bin/parec")
class MeetingRecorderTests(TempRecordingsDirMixin, SimpleTestCase):
    def make(self, parec, rate=16000):
        self.calls = []

        def popen(cmd, **kwargs):
            self.calls.append(cmd)
            return parec

        path = self.make_recordings_dir() / "abc-defg-hij" / "mtg_1" / "x.wav"
        return MeetingRecorder("meet_out_bot_1.monitor", path, sample_rate=rate, popen=popen)

    def test_writes_every_sample_into_a_valid_wav(self, _which):
        pcm = bytes(range(256)) * 125              # 32000 bytes = 1 s at 16 kHz mono s16
        recorder = self.make(FakeParec([pcm[:16000], pcm[16000:]]))
        recorder.start()
        result = self._stop_after_drain(recorder, len(pcm))

        self.assertEqual(self.calls[0][:2], ["parec", "--device=meet_out_bot_1.monitor"])
        self.assertIn("--rate=16000", self.calls[0])
        with wave.open(str(recorder.path)) as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()),
                             (1, 2, 16000))
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)
        self.assertEqual(result, RecordingResult(duration_ms=1000,
                                                 size_bytes=recorder.path.stat().st_size))

    def test_header_is_valid_while_still_recording(self, _which):
        parec = FakeParec([b"\x01\x00" * 1600])
        recorder = self.make(parec)
        recorder.start()
        self._wait_for(lambda: recorder._pcm_bytes == 3200)
        with wave.open(str(recorder.path)) as wav:   # as if the bot were killed right now
            self.assertEqual(wav.getnframes(), 1600)
        recorder.stop()
        self.assertTrue(parec.terminated)

    def test_parec_dying_keeps_what_was_recorded(self, _which):
        recorder = self.make(FakeParec([b"\x00\x00" * 800], exit_on_drain=True))
        recorder.start()
        self._wait_for(lambda: not recorder._thread.is_alive())
        self.assertEqual(recorder.stop().duration_ms, 50)

    def test_stop_twice_returns_the_same_result(self, _which):
        recorder = self.make(FakeParec())
        recorder.start()
        self.assertEqual(recorder.stop(), recorder.stop())

    def test_missing_parec_raises_before_creating_anything(self, which):
        which.return_value = None
        recorder = self.make(FakeParec())
        with self.assertRaises(RuntimeError):
            recorder.start()
        self.assertFalse(recorder.path.exists())
        self.assertEqual(self.calls, [])

    def _stop_after_drain(self, recorder, expected_bytes):
        self._wait_for(lambda: recorder._pcm_bytes == expected_bytes)
        return recorder.stop()

    def _wait_for(self, condition, timeout=5.0):
        import time
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("condition not reached")
            time.sleep(0.01)


# ---- controller wiring -----------------------------------------------------------------
class FakeRecorder:
    def __init__(self, events, monitor, path, sample_rate=16000, start_error=None):
        self.events = events
        self.monitor = monitor
        self.path = path
        self.sample_rate = sample_rate
        self.start_error = start_error
        self.stop_calls = 0

    def start(self):
        self.events.append("recorder_start")
        if self.start_error is not None:
            raise self.start_error

    def stop(self):
        self.stop_calls += 1
        self.events.append("recorder_stop")
        return RecordingResult(duration_ms=1500, size_bytes=48044)


@override_settings(**{**VOICE_SETTINGS, "RECORDING_ENABLED": True, "RECORDING_SAMPLE_RATE": 16000})
class RecordingWiringTests(TempRecordingsDirMixin, ControllerWiringBase):
    URL = "https://meet.google.com/rec-ordi-ngx?authuser=0"

    def setUp(self):
        super().setUp()
        self.root = self.make_recordings_dir()
        self.recorders: list[FakeRecorder] = []
        self.recorder_start_error = None

        def make_recorder(monitor, path, sample_rate=16000):
            recorder = FakeRecorder(self.events, monitor, path, sample_rate,
                                    start_error=self.recorder_start_error)
            self.recorders.append(recorder)
            return recorder

        patcher = mock.patch(CTRL + "MeetingRecorder", side_effect=make_recorder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_transcriber_records_meet_out_after_admission_and_closes_the_row(self):
        bot, adapter = self.run_bot(can_speak=False)

        self.assert_captions_saved(bot)
        self.mocks["NullSink"].assert_called_once_with(f"meet_out_{bot.object_id}")
        self.assertEqual(adapter.output_sink_at_start, f"meet_out_{bot.object_id}")
        self.assertEqual(len(self.recorders), 1)
        recorder = self.recorders[0]
        self.assertEqual(recorder.monitor, f"meet_out_{bot.object_id}.monitor")
        ev = self.events
        self.assertLess(ev.index("in_meeting=True"), ev.index("recorder_start"))
        self.assertLess(ev.index("recorder_stop"), ev.index("sink_remove"))

        recording = Recording.objects.get()
        self.assertEqual((recording.meeting, recording.bot), (bot.meeting, bot))
        self.assertEqual(recording.meeting_key, "rec-ordi-ngx")
        self.assertTrue(recording.file_path.startswith(f"rec-ordi-ngx/{bot.meeting.object_id}/"))
        self.assertEqual(recorder.path, (self.root / recording.file_path).resolve())
        self.assertEqual(recording.state, Recording.State.COMPLETED)
        self.assertEqual((recording.duration_ms, recording.size_bytes), (1500, 48044))
        self.assertIsNotNone(recording.ended_at)
        # Req 25.5, 4.1, 4.8: host, timing version and no bot voice for a non-speaking bot.
        self.assertEqual(recording.host, socket.gethostname())
        self.assertEqual(recording.timing_version, 2)
        self.assertFalse(recording.includes_bot_audio)
        self.mocks["RecordMix"].assert_not_called()

    def test_listener_records_nothing(self):
        admitted(elect_and_create_bot(self.URL, "Transcriber"))
        listener = self.make_bot(can_speak=False, name="Listener")
        self.assertEqual(listener.role, Bot.Role.LISTENER)
        _, adapter = self.run_bot(bot=listener, captions=(), in_meeting=[True, True])

        # Design §2.1: every media bot gets meet_out_<id> (so a promoted listener can record
        # without restarting Chrome), but a listener starts no recorder and writes no row.
        self.mocks["NullSink"].assert_called_once_with(f"meet_out_{listener.object_id}")
        self.assertEqual(adapter.output_sink_at_start, f"meet_out_{listener.object_id}")
        self.assertEqual(self.recorders, [])
        self.assertNotIn("recorder_start", self.events)
        self.assertFalse(Recording.objects.exists())

    def test_speaking_transcriber_shares_one_sink_with_the_bridge(self):
        bot, _ = self.run_bot(can_speak=True)

        self.mocks["NullSink"].assert_called_once()
        # The bridge publishes meet_out_<id>.monitor; the recorder reads the mix of that and
        # the bot's own voice (Req 4.8, design §2.2).
        self.assertEqual(self.bridges[0].capture_monitor, f"meet_out_{bot.object_id}.monitor")
        self.mix.create.assert_called_once_with(f"meet_out_{bot.object_id}.monitor",
                                                f"vmic_{bot.object_id}.monitor")
        self.assertEqual(self.recorders[0].monitor, f"rec_mix_{bot.object_id}.monitor")
        recording = Recording.objects.get()
        self.assertEqual(recording.bot, bot)
        self.assertTrue(recording.includes_bot_audio)
        ev = self.events
        self.assertLess(ev.index("recorder_stop"), ev.index("mix_remove"))
        self.assertLess(ev.index("mix_remove"), ev.index("sink_remove"))

    def test_recorder_start_failure_still_saves_captions(self):
        self.recorder_start_error = RuntimeError("parec missing")
        with self.assertLogs(CTRL.rstrip("."), level="ERROR"):
            bot, _ = self.run_bot(can_speak=False)

        self.assert_captions_saved(bot)
        self.assertFalse(Recording.objects.exists())
        self.assertEqual(self.recorders[0].stop_calls, 1)
        self.assertIn("sink_remove", self.events)

    def test_never_admitted_records_nothing(self):
        bot = self.make_bot(can_speak=False)
        from bots.bot_controller.bot_controller import BotController
        from bots.test_livekit_wiring import ScriptedAdapter
        adapter = ScriptedAdapter(self.events, after=False)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.01,
                      max_seconds=0.1, enable_media=True).run()

        self.assertEqual(self.recorders, [])
        self.assertFalse(Recording.objects.exists())

    @override_settings(RECORDING_ENABLED=False)
    def test_disabled_recording_keeps_chrome_muted(self):
        _, adapter = self.run_bot(can_speak=False)

        self.assertEqual(self.recorders, [])
        self.mocks["NullSink"].assert_not_called()
        self.assertIsNone(adapter.output_sink_at_start)


# ---- API -------------------------------------------------------------------------------
class RecordingApiTests(TempRecordingsDirMixin, TestCase):
    URL = "https://meet.google.com/abc-defg-hij"

    def setUp(self):
        self.root = self.make_recordings_dir()
        user = User.objects.create_user("api-user", password="unused-test-password")
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")

    def make_recording(self, meeting_url=None, payload=b"RIFFfake") -> Recording:
        url = meeting_url or self.URL
        meeting = Meeting.objects.create(meeting_url=url, state=Meeting.State.ENDED)
        bot = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER)
        key = meeting_storage_key(url)
        relative = recording_relative_path(key, meeting.object_id, bot.object_id, timezone.now())
        path = self.root / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(payload)
        return Recording.objects.create(meeting=meeting, bot=bot, meeting_key=key,
                                        file_path=relative, sample_rate=16000,
                                        started_at=timezone.now(),
                                        state=Recording.State.COMPLETED)

    def test_endpoints_require_a_token(self):
        recording = self.make_recording()
        anonymous = APIClient()
        for url in ("/api/recordings/", f"/api/recordings/{recording.object_id}/",
                    f"/api/recordings/{recording.object_id}/audio/",
                    f"/api/meetings/{recording.meeting.object_id}/recordings/"):
            with self.subTest(url=url):
                self.assertEqual(anonymous.get(url).status_code, 401)

    def test_list_by_meeting_url_returns_every_session_of_that_meeting(self):
        first = self.make_recording()
        second = self.make_recording(self.URL + "?authuser=0")     # a later session
        self.make_recording("https://meet.google.com/zzz-zzzz-zzz")  # another meeting

        response = self.client.get("/api/recordings/",
                                   {"meeting_url": "https://meet.google.com/ABC-DEFG-HIJ/"})
        self.assertEqual(response.status_code, 200)
        ids = [row["object_id"] for row in response.json()]
        self.assertEqual(ids, [first.object_id, second.object_id])
        row = response.json()[0]
        self.assertEqual(row["meeting"], first.meeting.object_id)
        self.assertEqual(row["meeting_key"], "abc-defg-hij")
        self.assertEqual(row["bot"], first.bot.object_id)
        self.assertEqual(row["audio_url"], f"/api/recordings/{first.object_id}/audio/")
        self.assertNotIn("id", row)

    def test_meeting_recordings_lists_only_that_session(self):
        first = self.make_recording()
        self.make_recording()
        response = self.client.get(f"/api/meetings/{first.meeting.object_id}/recordings/")
        self.assertEqual([row["object_id"] for row in response.json()], [first.object_id])

    def test_audio_downloads_the_wav(self):
        recording = self.make_recording(payload=b"RIFF....WAVEdata")
        response = self.client.get(f"/api/recordings/{recording.object_id}/audio/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "audio/wav")
        self.assertIn(Path(recording.file_path).name, response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"RIFF....WAVEdata")

    def test_audio_missing_file_or_bad_path_is_404(self):
        recording = self.make_recording()
        resolve_recording_path(recording.file_path).unlink()
        self.assertEqual(
            self.client.get(f"/api/recordings/{recording.object_id}/audio/").status_code, 404)
        Recording.objects.filter(pk=recording.pk).update(file_path="../../etc/passwd")
        self.assertEqual(
            self.client.get(f"/api/recordings/{recording.object_id}/audio/").status_code, 404)

    def test_bot_deletion_keeps_the_recording(self):
        recording = self.make_recording()
        recording.bot.delete()
        response = self.client.get(f"/api/recordings/{recording.object_id}/")
        self.assertEqual(response.json()["bot"], None)


def admitted(bot: Bot) -> Bot:
    """Mark a bot as inside the meeting: only an admitted transcriber keeps listeners idle."""
    from django.utils import timezone
    Bot.objects.filter(pk=bot.pk).update(admitted_at=timezone.now())
    bot.refresh_from_db()
    return bot
