"""RecordMix and the low-disk guard (Req 4.1, 4.8, 4.9, 4.10, 4.11, 25.5; design §2.2, §2.5).

RecordMix runs on FakePactl (the module ledger from test_cleanup_paths.py). Controller tests
use the REAL AudioInjector, NullSink and RecordMix on that ledger with a fake recorder,
Chrome and bridge, so nothing touches PulseAudio, parec or the network.
"""

from __future__ import annotations

import socket
from collections import namedtuple
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.live.record_mix import RecordMix
from bots.models import Bot, Meeting, Recording
from bots.test_cleanup_paths import FakePactl, PulseLedgerMixin
from bots.test_livekit_wiring import CTRL, VOICE_SETTINGS, ScriptedAdapter
from bots.test_recordings import FakeRecorder, TempRecordingsDirMixin

BOT = "bot_abc"
CAPTURE = f"meet_out_{BOT}.monitor"
VMIC = f"vmic_{BOT}.monitor"
CAPTIONS = ["Hello", "Hello everyone"]
DiskUsage = namedtuple("DiskUsage", "total used free")


class RecordMixTests(SimpleTestCase):
    def setUp(self):
        self.events: list[str] = []
        self.pactl = FakePactl(self.events)
        for patcher in (mock.patch("subprocess.run", side_effect=self.pactl.run),
                        mock.patch("shutil.which", side_effect=lambda t: f"/usr/bin/{t}")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_create_loads_a_sink_and_two_loopbacks_and_returns_its_monitor(self):
        mix = RecordMix(BOT)

        monitor = mix.create(CAPTURE, VMIC)

        self.assertEqual(monitor, f"rec_mix_{BOT}.monitor")
        self.assertTrue(mix.includes_bot_audio)
        self.assertEqual(sorted(self.pactl.modules.values()), sorted([
            f"module-null-sink sink_name=rec_mix_{BOT} "
            f"sink_properties=device.description=rec_mix_{BOT}",
            f"module-loopback source={CAPTURE} sink=rec_mix_{BOT} latency_msec=30",
            f"module-loopback source={VMIC} sink=rec_mix_{BOT} latency_msec=30",
        ]))

    def test_remove_unloads_everything_and_is_idempotent(self):
        mix = RecordMix(BOT)
        mix.create(CAPTURE, VMIC)

        mix.remove()
        mix.remove()

        self.assertEqual(self.pactl.modules, {})
        self.assertFalse(mix.includes_bot_audio)
        unloads = [e for e in self.events if e.startswith("unload:")]
        self.assertEqual(len(unloads), 3)
        self.assertIn("module-null-sink", unloads[-1])      # loopbacks before their sink

    def test_any_load_failure_unloads_the_partial_mix_and_returns_the_capture_monitor(self):
        for failing in ("module-null-sink", f"source={CAPTURE}", f"source={VMIC}"):
            with self.subTest(failing=failing):
                self.pactl.fail_load_matching = failing
                mix = RecordMix(BOT)
                with self.assertLogs("bots.live.record_mix", level="WARNING") as logs:
                    monitor = mix.create(CAPTURE, VMIC)
                self.assertEqual(monitor, CAPTURE)
                self.assertFalse(mix.includes_bot_audio)
                self.assertEqual(self.pactl.modules, {})
                self.assertIn("Module initialization failed", "\n".join(logs.output))

    def test_missing_pactl_records_the_capture_monitor(self):
        with mock.patch("shutil.which", return_value=None), \
                self.assertLogs("bots.live.record_mix", level="WARNING"):
            self.assertEqual(RecordMix(BOT).create(CAPTURE, VMIC), CAPTURE)
        self.assertEqual(self.events, [])

    def test_remove_never_raises(self):
        mix = RecordMix(BOT)
        mix.create(CAPTURE, VMIC)
        self.pactl.fail_unload_matching = "rec_mix_"
        with self.assertLogs("bots.live.record_mix", level="WARNING"):
            mix.remove()
        with mock.patch("subprocess.run", side_effect=OSError("pactl gone")):
            mix.create(CAPTURE, VMIC)   # fails (OSError), still never raises
            mix.remove()


@override_settings(**{**VOICE_SETTINGS, "RECORDING_ENABLED": True,
                      "RECORDING_SAMPLE_RATE": 16000, "RECORDING_MIN_FREE_MB": 1024})
class RecordMixControllerTests(TempRecordingsDirMixin, PulseLedgerMixin, TestCase):
    URL = "https://meet.google.com/rec-mixx-abc"

    def setUp(self):
        self.install_pulse_fakes()
        self.make_recordings_dir()
        self.recorders: list[FakeRecorder] = []

        def make_recorder(monitor, path, sample_rate=16000):
            recorder = FakeRecorder(self.events, monitor, path, sample_rate)
            self.recorders.append(recorder)
            return recorder

        patcher = mock.patch(CTRL + "MeetingRecorder", side_effect=make_recorder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def controller(self, bot: Bot, **adapter_kwargs) -> tuple[BotController, ScriptedAdapter]:
        adapter_kwargs.setdefault("in_meeting", [True] * 3)
        adapter_kwargs.setdefault("caption_script", CAPTIONS)
        adapter = ScriptedAdapter(self.events, **adapter_kwargs)
        return BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                             max_seconds=5, enable_media=True), adapter

    def run_bot(self, can_speak=True, **adapter_kwargs) -> Bot:
        bot = elect_and_create_bot(self.URL, "Speaker", can_speak=can_speak)
        controller, _ = self.controller(bot, **adapter_kwargs)
        controller.run()
        bot.refresh_from_db()
        return bot

    def index_of(self, prefix: str, fragment: str) -> int:
        return next(i for i, e in enumerate(self.events)
                    if e.startswith(prefix) and fragment in e)

    def assert_captions_saved(self, bot: Bot) -> None:
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])

    # ---- Req 4.8 ---------------------------------------------------------------------
    def test_speaking_transcriber_records_the_mix_of_meeting_and_bot_audio(self):
        bot = self.run_bot()

        loads = [e for e in self.events if e.startswith("load:") and "rec_mix_" in e]
        self.assertEqual(len(loads), 3)
        self.assertTrue(any(f"source=meet_out_{bot.object_id}.monitor "
                            f"sink=rec_mix_{bot.object_id} latency_msec=30" in e for e in loads))
        self.assertTrue(any(f"source=vmic_{bot.object_id}.monitor "
                            f"sink=rec_mix_{bot.object_id} latency_msec=30" in e for e in loads))
        self.assertEqual(self.recorders[0].monitor, f"rec_mix_{bot.object_id}.monitor")
        self.assertEqual(self.bridges[0].capture_monitor, f"meet_out_{bot.object_id}.monitor")
        recording = Recording.objects.get()
        self.assertTrue(recording.includes_bot_audio)
        self.assertEqual(recording.host, socket.gethostname())
        self.assertEqual(recording.timing_version, 2)
        self.assert_captions_saved(bot)
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    def test_cleanup_order_is_recorder_then_mix_then_capture_sink(self):
        bot = self.run_bot()

        recorder_stop = self.events.index("recorder_stop")
        mix_unloads = [i for i, e in enumerate(self.events)
                       if e.startswith("unload:") and f"rec_mix_{bot.object_id}" in e]
        capture_unload = self.index_of("unload:", f"sink_name=meet_out_{bot.object_id}")
        self.assertEqual(len(mix_unloads), 3)
        self.assertLess(recorder_stop, min(mix_unloads))
        self.assertLess(max(mix_unloads), capture_unload)

    def test_non_speaking_transcriber_records_meet_out_without_a_mix(self):
        bot = self.run_bot(can_speak=False)

        self.assertFalse(any("rec_mix_" in e for e in self.events))
        self.assertEqual(self.recorders[0].monitor, f"meet_out_{bot.object_id}.monitor")
        self.assertFalse(Recording.objects.get().includes_bot_audio)
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    # ---- Req 4.9 ---------------------------------------------------------------------
    def test_mix_failure_records_meeting_audio_only_and_keeps_captions_and_voice(self):
        self.pactl.fail_load_matching = "source=vmic_"     # the second loopback fails
        with self.assertLogs("bots", level="WARNING") as logs:
            bot = self.run_bot()

        self.assertEqual(self.recorders[0].monitor, f"meet_out_{bot.object_id}.monitor")
        self.assertFalse(Recording.objects.get().includes_bot_audio)
        self.assertTrue(any("Recording mix" in m for m in logs.output), logs.output)
        self.assert_captions_saved(bot)
        self.assertEqual(len(self.bridges), 1)                # the bridge still started
        # The sink and first loopback were loaded, then unloaded right away.
        self.assertEqual(len([e for e in self.events
                              if e.startswith("unload:") and "rec_mix_" in e]), 2)
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    # ---- demotion / promotion ---------------------------------------------------------
    def test_demotion_removes_the_mix_and_keeps_the_capture_sink(self):
        bot = elect_and_create_bot(self.URL, "Speaker", can_speak=True)
        controller, adapter = self.controller(bot)
        controller._start_virtual_mic()
        controller._prepare_capture(adapter)
        controller._start_recording()
        self.assertTrue(any(e.startswith("load:") and "rec_mix_" in e for e in self.events))

        controller._demote(adapter)

        left = self.pactl.modules_for(bot.object_id)
        self.assertFalse(any("rec_mix_" in a for a in left.values()), left)
        self.assertTrue(any(f"sink_name=meet_out_{bot.object_id}" in a for a in left.values()))
        self.assertLess(self.events.index("recorder_stop"),
                        self.index_of("unload:", "rec_mix_"))
        controller._cleanup(adapter)
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    def test_promoted_speaking_listener_records_the_mix(self):
        elect_and_create_bot(self.URL, "Transcriber")
        speaker = _speaking_listener(elect_and_create_bot(self.URL, "Speaker"))
        self.assertEqual(speaker.role, Bot.Role.LISTENER)
        controller, adapter = self.controller(speaker)
        controller._start_virtual_mic()
        controller._prepare_capture(adapter)
        controller._start_recording()
        self.assertEqual(self.recorders, [])                  # a listener records nothing

        controller._promote(adapter)

        self.assertEqual(self.recorders[0].monitor, f"rec_mix_{speaker.object_id}.monitor")
        self.assertTrue(Recording.objects.get(bot=speaker).includes_bot_audio)
        controller._cleanup(adapter)
        self.assertEqual(self.pactl.modules_for(speaker.object_id), {})

    # ---- Req 4.10 --------------------------------------------------------------------
    def test_low_disk_skips_the_recording_flags_the_meeting_and_keeps_captions(self):
        low = DiskUsage(total=10 * 2**30, used=10 * 2**30 - 1023 * 2**20, free=1023 * 2**20)
        with mock.patch("shutil.disk_usage", return_value=low) as usage, \
                self.assertLogs(CTRL.rstrip("."), level="ERROR") as logs:
            bot = self.run_bot()

        usage.assert_called()
        self.assertFalse(Recording.objects.exists())
        self.assertEqual(self.recorders, [])
        self.assertFalse(any("rec_mix_" in e for e in self.events))
        meeting = Meeting.objects.get(pk=bot.meeting_id)
        self.assertEqual(meeting.flags.get("recording_skipped"), "low_disk")
        self.assertTrue(any("RECORDING_MIN_FREE_MB" in m or "free" in m for m in logs.output))
        self.assert_captions_saved(bot)
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    def test_enough_disk_records(self):
        enough = DiskUsage(total=10 * 2**30, used=0, free=1024 * 2**20)
        with mock.patch("shutil.disk_usage", return_value=enough):
            bot = self.run_bot(can_speak=False)
        self.assertEqual(Recording.objects.count(), 1)
        self.assertNotIn("recording_skipped", Meeting.objects.get(pk=bot.meeting_id).flags)

    def test_low_disk_flag_keeps_other_meeting_flags(self):
        bot = elect_and_create_bot(self.URL, "Transcriber")
        Meeting.objects.filter(pk=bot.meeting_id).update(flags={"merged_on_migration": True})
        low = DiskUsage(total=1, used=1, free=0)
        with mock.patch("shutil.disk_usage", return_value=low), \
                self.assertLogs(CTRL.rstrip("."), level="ERROR"):
            controller, adapter = self.controller(bot)
            controller.run()
        self.assertEqual(Meeting.objects.get(pk=bot.meeting_id).flags,
                         {"merged_on_migration": True, "recording_skipped": "low_disk"})


def _speaking_listener(bot: Bot) -> Bot:
    """A later join is always silent, so a speaking listener (a speaker that lost the
    transcriber role) is made by setting the flag on the row directly."""
    Bot.objects.filter(pk=bot.pk).update(can_speak=True)
    bot.refresh_from_db()
    return bot
