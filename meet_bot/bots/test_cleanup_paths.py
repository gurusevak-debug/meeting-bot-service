"""Every bot exit path unloads its PulseAudio modules, in order, and flushes captions first.

Uses the REAL AudioInjector (vmic_<id> + remap source) and the REAL NullSink
(meet_out_<id>) on top of FakePactl, a fake `pactl` that keeps a ledger of loaded modules.
Chrome, the LiveKit bridge and Voice_Status are fakes; nothing touches PulseAudio.
"""

from __future__ import annotations

import itertools
import os
import subprocess
from unittest import mock

from django.db import DatabaseError
from django.db.models.signals import post_save
from django.test import TestCase, override_settings

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.models import Bot, Job, Meeting
from bots.test_livekit_wiring import (
    CTRL, TERMINAL_VOICE_STATES, VOICE_SETTINGS, ScriptedAdapter, VoiceFakesMixin,
)


class FakePactl:
    """Fake `subprocess.run` for pactl: load-module / unload-module against a ledger.

    `modules` maps module id -> argument string. `events` is a shared ordering ledger
    ("load:<id>:<args>", "unload:<id>:<args>"); other fakes append to it too.
    Any non-pactl subprocess.run call is recorded in `unexpected` (e.g. paplay).
    """

    def __init__(self, events: list[str]):
        self.events = events
        self.modules: dict[str, str] = {}
        self._ids = itertools.count(100)
        self.fail_load_matching: str | None = None
        self.fail_unload_matching: str | None = None
        self.unexpected: list[list[str]] = []

    def run(self, args, *_, check=False, **__):
        args = list(args)
        if not args or args[0] != "pactl":
            self.unexpected.append(args)
            return subprocess.CompletedProcess(args, 1, "", "unexpected command")
        if args[1:2] == ["load-module"]:
            return self._load(args, check)
        if args[1:2] == ["unload-module"]:
            return self._unload(args, check)
        return subprocess.CompletedProcess(args, 0, "", "")      # list short ... etc.

    def _fail(self, args, check, message):
        if check:
            raise subprocess.CalledProcessError(1, args, "", message)
        return subprocess.CompletedProcess(args, 1, "", message)

    def _load(self, args, check):
        module_args = " ".join(args[2:])
        if self.fail_load_matching and self.fail_load_matching in module_args:
            return self._fail(args, check, "Failure: Module initialization failed")
        module_id = str(next(self._ids))
        self.modules[module_id] = module_args
        self.events.append(f"load:{module_id}:{module_args}")
        return subprocess.CompletedProcess(args, 0, f"{module_id}\n", "")

    def _unload(self, args, check):
        module_id = args[2]
        module_args = self.modules.get(module_id, "")
        if self.fail_unload_matching and self.fail_unload_matching in module_args:
            return self._fail(args, check, "Failure: No such entity")
        if module_id not in self.modules:
            return self._fail(args, check, "Failure: No such entity")
        del self.modules[module_id]
        self.events.append(f"unload:{module_id}:{module_args}")
        return subprocess.CompletedProcess(args, 0, "", "")

    def modules_for(self, bot_object_id: str) -> dict[str, str]:
        """Modules whose arguments reference meet_out_<id>, vmic_<id> or rec_mix_<id>
        (Req 5.10, 4.8)."""
        names = (f"meet_out_{bot_object_id}", f"vmic_{bot_object_id}",
                 f"rec_mix_{bot_object_id}")
        return {mid: a for mid, a in self.modules.items() if any(n in a for n in names)}

    def module_id_for(self, fragment: str) -> str:
        for mid, module_args in self.modules.items():
            if fragment in module_args:
                return mid
        raise AssertionError(f"no loaded module matches {fragment!r}; ledger: {self.events}")


class FakePopen:
    """Fake pacat: records argv and every byte written to stdin."""

    instances: list["FakePopen"] = []

    def __init__(self, argv, stdin=None, **_kwargs):
        self.argv = list(argv)
        self.written = bytearray()
        self.chunks: list[bytes] = []
        self.terminated = False
        self.stdin = self
        FakePopen.instances.append(self)

    # stdin protocol
    def write(self, data):
        self.written.extend(data)
        self.chunks.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass

    # process protocol
    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


class FakeServer:
    def serve_forever(self):
        pass

    def shutdown(self):
        pass


class PulseLedgerMixin(VoiceFakesMixin):
    """Real AudioInjector + NullSink on FakePactl; fake pacat, bridge, token source, writer."""

    fake_websocket_server = True

    def install_pulse_fakes(self):
        self.events: list[str] = []
        self.pactl = FakePactl(self.events)
        FakePopen.instances = []
        patches = [
            mock.patch("subprocess.run", side_effect=self.pactl.run),
            mock.patch("subprocess.Popen", FakePopen),
            mock.patch("shutil.which", side_effect=lambda tool: f"/usr/bin/{tool}"),
            mock.patch.dict(os.environ, {}),
        ]
        if self.fake_websocket_server:
            patches.append(mock.patch("bots.live.audio_inject.serve",
                                      return_value=FakeServer()))
            patches.append(mock.patch(CTRL + "find_free_ports", return_value=[12345]))
        # Real-time runs: skip the 2-miss rule's 1 s recheck (see skip_exit_recheck_pause).
        patches.append(mock.patch(CTRL + "EXIT_RECHECK_SECONDS", 0.0))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.install_voice_fakes()
        self.bridge_options = {}

    def pacats_for(self, sink_name: str) -> list[FakePopen]:
        return [p for p in FakePopen.instances if f"--device={sink_name}" in p.argv]


@override_settings(**VOICE_SETTINGS)
class CleanupPathTests(PulseLedgerMixin, TestCase):
    URL = "https://meet.google.com/cleanup"

    def setUp(self):
        self.install_pulse_fakes()
        self.final_states: list[tuple[str, int]] = []   # (state, utterances at that moment)

        def record_final_state(sender, instance, update_fields=None, **_kwargs):
            if instance.state in (Bot.State.ENDED, Bot.State.FAILED) and (
                    update_fields is None or "state" in update_fields):
                self.final_states.append((instance.state, instance.meeting.utterances.count()))

        post_save.connect(record_final_state, sender=Bot, weak=False,
                          dispatch_uid="cleanup-final-state")
        self.addCleanup(post_save.disconnect, sender=Bot, dispatch_uid="cleanup-final-state")

        # (bot state in the DB, meeting state, voice writer closed) at each Job insert.
        self.job_inserts: list[tuple[str, str, str, bool]] = []

        def record_job_insert(sender, instance, created=False, **_kwargs):
            if not created:
                return
            self.events.append(f"job:{instance.kind}")
            bot = Bot.objects.get(object_id=self.bot_object_id)
            self.job_inserts.append((instance.kind, bot.state, instance.meeting.state,
                                     bool(self.writer and self.writer.closed)))

        post_save.connect(record_job_insert, sender=Job, weak=False,
                          dispatch_uid="cleanup-job-insert")
        self.addCleanup(post_save.disconnect, sender=Job, dispatch_uid="cleanup-job-insert")

    # ---- helpers -------------------------------------------------------------------
    def run_bot(self, *, can_speak=True, max_seconds=5.0, poll_seconds=0.0, expect_raise=None,
                **adapter_kwargs):
        bot = elect_and_create_bot(self.URL, "Speaker", can_speak=can_speak)
        self.bot_object_id = bot.object_id
        adapter = ScriptedAdapter(self.events, **adapter_kwargs)
        controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                   poll_seconds=poll_seconds, max_seconds=max_seconds,
                                   enable_media=True)
        if expect_raise is not None:
            with self.assertRaises(expect_raise):
                controller.run()
        else:
            controller.run()
        bot.refresh_from_db()
        return bot, adapter

    def assert_no_modules_left(self, bot):
        self.assertEqual(self.pactl.modules_for(bot.object_id), {})

    def assert_final_state_after_flush(self, state, utterances):
        self.assertTrue(self.final_states, "final state was never written")
        self.assertEqual(self.final_states[-1], (state, utterances))
        # Never written before the flush with fewer captions saved.
        self.assertTrue(all(count == utterances for _, count in self.final_states),
                        self.final_states)

    def assert_voice_terminal(self):
        self.assertIsNotNone(self.writer)
        self.assertIn(self.writer.last_state, TERMINAL_VOICE_STATES, self.writer.published)

    def assert_finish_check_enqueued_last(self, bot):
        """One finish_check insert, after the final state, the leave and the voice drain."""
        jobs = Job.objects.filter(kind=Job.Kind.FINISH_CHECK, meeting=bot.meeting)
        self.assertEqual(jobs.count(), 1)
        self.assertEqual([k for k, *_ in self.job_inserts], [Job.Kind.FINISH_CHECK])
        _, bot_state, meeting_state, voice_closed = self.job_inserts[0]
        self.assertEqual(bot_state, bot.state)                # _finish already ran
        self.assertIn(bot_state, (Bot.State.ENDED, Bot.State.FAILED))
        self.assertEqual(meeting_state, Meeting.State.ENDED)  # last bot ended the occurrence
        if self.writer is not None:
            self.assertTrue(voice_closed)
        self.assertEqual(self.events[-1], "job:finish_check")
        self.assertLess(self.events.index("leave"), self.events.index("job:finish_check"))

    def index_of(self, prefix: str, fragment: str) -> int:
        return next(i for i, e in enumerate(self.events)
                    if e.startswith(prefix) and fragment in e)

    # ---- exit paths ----------------------------------------------------------------
    def test_normal_leave(self):
        bot, _ = self.run_bot(in_meeting=[True] * 3, caption_script=["Hello", "Hello everyone"])
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(len(self.bridges), 1)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 1)
        self.assert_voice_terminal()
        self.assertEqual(self.pactl.unexpected, [])        # no paplay / other playback
        self.assert_finish_check_enqueued_last(bot)

    def test_never_admitted(self):
        bot, _ = self.run_bot(after=False, max_seconds=0.2, poll_seconds=0.01)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(self.bridges, [])
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 0)
        self.assert_voice_terminal()
        self.assertNotIn("connecting", self.voice_states())
        self.assert_finish_check_enqueued_last(bot)

    def test_exception_during_join(self):
        bot, _ = self.run_bot(join_error=RuntimeError("join button missing"),
                              expect_raise=RuntimeError)
        self.assertEqual(bot.state, Bot.State.FAILED)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.FAILED, 0)
        self.assert_voice_terminal()
        self.assert_finish_check_enqueued_last(bot)

    def test_exception_in_caption_loop_flushes_before_failed(self):
        bot, _ = self.run_bot(after=True, caption_script=["Hello there"], read_error_after=1,
                              expect_raise=RuntimeError)
        self.assertEqual(bot.state, Bot.State.FAILED)
        self.assert_no_modules_left(bot)
        # The caption read before the crash is saved, and FAILED is written only after that.
        self.assert_final_state_after_flush(Bot.State.FAILED, 1)
        self.assert_voice_terminal()
        self.assert_finish_check_enqueued_last(bot)

    def test_max_seconds_elapsed(self):
        bot, _ = self.run_bot(after=True, caption_script=["Hello", "Hello everyone"],
                              max_seconds=0.3, poll_seconds=0.01)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 1)
        self.assert_voice_terminal()
        self.assert_finish_check_enqueued_last(bot)

    def test_non_speaking_bot_unloads_vmic(self):
        bot, _ = self.run_bot(can_speak=False, in_meeting=[True] * 2)
        self.assertFalse(any(f"meet_out_{bot.object_id}" in e for e in self.events))
        self.assertTrue(any(e.startswith("load:") and f"vmic_{bot.object_id}" in e for e in self.events))
        self.assert_no_modules_left(bot)
        self.assert_finish_check_enqueued_last(bot)

    # ---- order -------------------------------------------------------------------
    def test_order_is_bridge_stop_then_capture_sink_then_vmic(self):
        bot, _ = self.run_bot(in_meeting=[True] * 2)
        meet_out = f"meet_out_{bot.object_id}"
        vmic = f"vmic_{bot.object_id}"
        self.assertIn("bridge_stop", self.events)
        bridge_stop = self.events.index("bridge_stop")
        meet_out_unload = self.index_of("unload:", meet_out)
        vmic_unloads = [i for i, e in enumerate(self.events)
                        if e.startswith("unload:") and vmic in e]
        self.assertEqual(len(vmic_unloads), 2)                 # null sink + remap source
        self.assertLess(bridge_stop, meet_out_unload)
        self.assertLess(meet_out_unload, min(vmic_unloads))

    # ---- failures during cleanup -------------------------------------------------
    def test_capture_sink_unload_failure_warns_and_still_unloads_vmic(self):
        self.pactl.fail_unload_matching = "meet_out_"
        with self.assertLogs("bots", level="WARNING") as logs:
            bot, _ = self.run_bot(in_meeting=[True] * 2)
        meet_out = f"meet_out_{bot.object_id}"
        module_id = self.pactl.module_id_for(meet_out)
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertTrue(any(module_id in m and meet_out in m for m in warnings), warnings)
        self.assertEqual(list(self.pactl.modules_for(bot.object_id)), [module_id])
        self.assertEqual(bot.state, Bot.State.ENDED)

    def test_vmic_unload_failure_warns_and_still_unloads_the_rest(self):
        self.pactl.fail_unload_matching = "module-null-sink sink_name=vmic_"
        with self.assertLogs("bots", level="WARNING") as logs:
            bot, _ = self.run_bot(in_meeting=[True] * 2)
        vmic = f"vmic_{bot.object_id}"
        module_id = self.pactl.module_id_for(f"sink_name={vmic}")
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertTrue(any(module_id in m and vmic in m for m in warnings), warnings)
        # Only the failing module is left; the capture sink and remap source are gone.
        self.assertEqual(list(self.pactl.modules_for(bot.object_id)), [module_id])
        self.assertEqual(bot.state, Bot.State.ENDED)

    def test_bridge_stop_raising_does_not_skip_sink_cleanup(self):
        self.bridge_options = {"stop_error": RuntimeError("stop blew up")}
        with self.assertLogs("bots", level="ERROR"):
            bot, _ = self.run_bot(in_meeting=[True] * 3,
                                  caption_script=["Hello", "Hello everyone"])
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 1)
        self.assert_voice_terminal()

    def test_bridge_that_never_reports_stopped_ends_with_terminal_voice_state(self):
        self.bridge_options = {"stop_publishes": False}
        bot, _ = self.run_bot(in_meeting=[True] * 2)
        self.assert_no_modules_left(bot)
        self.assertIsNotNone(self.writer, "no VoiceStatusWriter was created")
        self.assertEqual(self.writer.last_state, "stopped")
        self.assertTrue(self.writer.closed)

    def test_bridge_start_failure_still_cleans_up(self):
        self.bridge_options = {"start_error": RuntimeError("boom")}
        with self.assertLogs("bots", level="ERROR"):
            bot, _ = self.run_bot(in_meeting=[True] * 3,
                                  caption_script=["Hello", "Hello everyone"])
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 1)
        self.assert_voice_terminal()

    # ---- finish hook (Req 5.6, 5.10) ---------------------------------------------
    def test_finish_check_db_error_is_logged_and_earlier_steps_still_ran(self):
        with mock.patch("bots.transcription.jobs.JobQueue.enqueue",
                        side_effect=DatabaseError("db down")) as enqueue, \
                self.assertLogs("bots", level="ERROR") as logs:
            bot, _ = self.run_bot(in_meeting=[True] * 3,
                                  caption_script=["Hello", "Hello everyone"])
        enqueue.assert_called_once_with(Job.Kind.FINISH_CHECK, meeting=mock.ANY)
        self.assertEqual(enqueue.call_args.kwargs["meeting"].pk, bot.meeting_id)
        self.assertTrue(any("_enqueue_finish_check" in r.getMessage() and r.exc_info
                            for r in logs.records), [r.getMessage() for r in logs.records])
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assert_no_modules_left(bot)
        self.assert_final_state_after_flush(Bot.State.ENDED, 1)
        self.assert_voice_terminal()
        bot.meeting.refresh_from_db()
        self.assertEqual(bot.meeting.state, Meeting.State.ENDED)
        self.assertFalse(Job.objects.exists())

    def test_finish_check_is_deduped_across_bots_of_one_occurrence(self):
        first, _ = self.run_bot(can_speak=False, in_meeting=[True] * 2)
        Meeting.objects.filter(pk=first.meeting_id).update(state=Meeting.State.ACTIVE)
        listener = elect_and_create_bot(self.URL, "Listener")
        self.assertEqual(listener.meeting_id, first.meeting_id)
        self.bot_object_id = listener.object_id
        adapter = ScriptedAdapter(self.events, in_meeting=[True] * 2)
        BotController(listener.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=5.0, enable_media=True).run()
        self.assertEqual(Job.objects.filter(kind=Job.Kind.FINISH_CHECK,
                                            meeting_id=first.meeting_id).count(), 1)
