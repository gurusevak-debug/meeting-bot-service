"""Property 4: every exit path leaves no PulseAudio modules (Req 5.9, 5.10, 5.12, 2.5).

Exhaustive grid (stdlib subTest, no hypothesis):
  exit path (7) x cleanup step that raises (7 + none) x when it raises (before / after its
  own work).

Same fakes as test_cleanup_paths.py: the REAL AudioInjector (vmic_<id> + remap source) and
REAL NullSink (meet_out_<id>) on FakePactl's module ledger; fake Chrome, bridge, token
source and Voice_Status writer. Nothing touches PulseAudio or the network.

What is assertable when a step raises:
- "after": the step did its work, then raised. Every exit path must end with ZERO ledger
  modules for the bot; a failure in one step never skips the later ones.
- "before": the step raised without doing anything (e.g. `_remove_capture_sink` blew up
  before calling `pactl unload-module`). The modules that step alone owns cannot have been
  unloaded, so the assertion is: the only modules left are exactly the ones owned by the
  raising step (meet_out_<id> for `_remove_capture_sink`, vmic_<id> null sink + remap
  source for `_stop_audio_server`), and every other module is gone (Req 5.12: remaining
  modules are still unloaded). Steps that own no modules must still leave zero.
- The final state (ENDED, or FAILED for exception paths) is always written, and it is
  written after the caption flush: no utterance is saved after it, and when the flush ran
  the expected captions are already stored at the moment the state is written. If the
  flush step itself raises "before", only "final state still written, nothing saved after
  it" is assertable.
- Voice_Status ends terminal, except when `_close_voice_status` (the step that guarantees
  it) is the one raising "before".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from unittest import mock

from django.db.models.signals import post_save
from django.test import TestCase, override_settings

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.models import Bot
from bots.test_cleanup_paths import FakePopen, PulseLedgerMixin
from bots.test_livekit_wiring import (CTRL, TERMINAL_VOICE_STATES, VOICE_SETTINGS,
                                     ScriptedAdapter)
from bots.test_recordings import FakeRecorder, TempRecordingsDirMixin

CAPTIONS = ["Hello", "Hello everyone"]
CONTROLLER_STEPS = ("_stop_livekit_bridge", "_stop_recording", "_remove_record_mix",
                    "_remove_capture_sink", "_stop_audio_server", "_stop_screen_stream",
                    "_save_final_captions", "_close_voice_status")
RAISING_STEPS = (None, *CONTROLLER_STEPS, "adapter.leave")


class CleanupBoom(Exception):
    """Injected cleanup-step failure (distinct from the exit-path exceptions)."""


@dataclass
class ExitPath:
    name: str
    final_state: str
    utterances: int                       # stored when the final state is written
    adapter_kwargs: dict = field(default_factory=dict)
    max_seconds: float = 5.0
    poll_seconds: float = 0.0
    raises: type[BaseException] | None = None
    bridge_options: dict = field(default_factory=dict)
    bridge_gives_up: bool = False


EXIT_PATHS = (
    ExitPath("normal", Bot.State.ENDED, 1,
             dict(in_meeting=[True] * 3, caption_script=CAPTIONS)),
    ExitPath("never_admitted", Bot.State.ENDED, 0, dict(after=False),
             max_seconds=0.2, poll_seconds=0.01),
    ExitPath("exception_in_join", Bot.State.FAILED, 0,
             dict(join_error=RuntimeError("join button missing")), raises=RuntimeError),
    ExitPath("exception_in_caption_loop", Bot.State.FAILED, 1,
             dict(after=True, caption_script=["Hello there"], read_error_after=1),
             raises=RuntimeError),
    ExitPath("max_seconds", Bot.State.ENDED, 1,
             dict(after=True, caption_script=CAPTIONS), max_seconds=0.3, poll_seconds=0.01),
    ExitPath("bridge_start_failure", Bot.State.ENDED, 1,
             dict(in_meeting=[True] * 3, caption_script=CAPTIONS),
             bridge_options={"start_error": RuntimeError("boom")}),
    # The bridge's thread has exited after giving up, so stop() publishes nothing more.
    ExitPath("bridge_gave_up", Bot.State.ENDED, 1,
             dict(in_meeting=[True] * 3, caption_script=CAPTIONS),
             bridge_options={"stop_publishes": False}, bridge_gives_up=True),
)


def raising(original, name: str, mode: str):
    """Wrap a cleanup step so it raises CleanupBoom before or after doing its real work."""
    def step(*args, **kwargs):
        if mode == "after":
            original(*args, **kwargs)
        raise CleanupBoom(name)
    step.__name__ = name
    return step


@override_settings(**VOICE_SETTINGS)
class CleanupPathProperties(PulseLedgerMixin, TestCase):
    def setUp(self):
        self.install_pulse_fakes()
        self.final_states: list[tuple[str, int]] = []   # (state, utterances at that moment)

        def record_final_state(sender, instance, update_fields=None, **_kwargs):
            if instance.state in (Bot.State.ENDED, Bot.State.FAILED) and (
                    update_fields is None or "state" in update_fields):
                self.final_states.append((instance.state, instance.meeting.utterances.count()))

        post_save.connect(record_final_state, sender=Bot, weak=False,
                          dispatch_uid="cleanup-properties-final-state")
        self.addCleanup(post_save.disconnect, sender=Bot,
                        dispatch_uid="cleanup-properties-final-state")
        self.case = 0

    def reset_fakes(self, path: ExitPath) -> None:
        # Clear in place: FakePactl and the bridge factory hold references to these lists.
        self.events.clear()
        self.bridges.clear()
        self.writers.clear()
        self.final_states.clear()
        FakePopen.instances = []
        self.bridge_options = dict(path.bridge_options)

    def run_case(self, path: ExitPath, raising_step: str | None, mode: str):
        self.reset_fakes(path)
        self.case += 1
        bot = elect_and_create_bot(f"https://meet.google.com/prop-{self.case}", "Speaker",
                                   can_speak=True)
        adapter_kwargs = dict(path.adapter_kwargs)
        if path.bridge_gives_up:
            def give_up_once(in_meeting):
                if in_meeting and self.bridges and "gave_up" not in self.voice_states():
                    self.bridges[0].emit("gave_up", "6 connect attempts failed")
            adapter_kwargs["on_poll"] = give_up_once
        adapter = ScriptedAdapter(self.events, **adapter_kwargs)
        if raising_step == "adapter.leave":
            adapter.leave = raising(adapter.leave, "leave", mode)
        controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                   poll_seconds=path.poll_seconds,
                                   max_seconds=path.max_seconds, enable_media=True)
        if raising_step in CONTROLLER_STEPS:
            original = getattr(controller, raising_step)
            setattr(controller, raising_step, raising(original, raising_step, mode))

        with self.assertLogs("bots", level="DEBUG") as logs:
            if path.raises is not None:
                # The exit-path exception propagates; the injected one is swallowed.
                with self.assertRaises(path.raises):
                    controller.run()
            else:
                controller.run()
        bot.refresh_from_db()
        return bot, logs

    # ---- assertions -------------------------------------------------------------------
    def owned_modules(self, raising_step: str | None, bot_object_id: str) -> str | None:
        """Ledger fragment for modules only `raising_step` unloads (None: owns nothing)."""
        return {"_remove_record_mix": f"rec_mix_{bot_object_id}",
                "_remove_capture_sink": f"meet_out_{bot_object_id}",
                "_stop_audio_server": f"vmic_{bot_object_id}"}.get(raising_step)

    def assert_modules(self, bot, raising_step, mode):
        left = self.pactl.modules_for(bot.object_id)
        owned = self.owned_modules(raising_step, bot.object_id)
        loaded = owned is not None and any(
            e.startswith("load:") and f"sink_name={owned}" in e for e in self.events)
        if mode == "after" or not loaded:
            self.assertEqual(left, {}, self.events)
            return
        # Raised before unloading: exactly its own modules remain, everything else is gone.
        # (The mix is removed before the capture sink and vmic, so its loopbacks, which
        # also name meet_out_/vmic_ monitors, are already gone when those steps raise.)
        self.assertTrue(left, self.events)
        self.assertTrue(all(owned in args for args in left.values()), left)
        expected = {"meet_out_": 1, "vmic_": 2, "rec_mix_": 3}   # vmic: sink + remap;
        prefix = next(p for p in expected if owned.startswith(p))   # mix: sink + 2 loopbacks
        self.assertEqual(len(left), expected[prefix], left)

    def assert_final_state(self, bot, path, raising_step, mode):
        self.assertEqual(bot.state, path.final_state)
        self.assertTrue(self.final_states, "final state was never written")
        state, count_at_final = self.final_states[-1]
        self.assertEqual(state, path.final_state)
        # Nothing saved after the final state, i.e. the flush came first.
        self.assertEqual(count_at_final, bot.meeting.utterances.count())
        if not (raising_step == "_save_final_captions" and mode == "before"):
            self.assertEqual(count_at_final, path.utterances)

    def test_every_exit_path_leaves_no_pulse_modules(self):
        self.run_grid()

    def run_grid(self):
        for path in EXIT_PATHS:
            for raising_step in RAISING_STEPS:
                for mode in (("before", "after") if raising_step else ("none",)):
                    with self.subTest(path=path.name, raising=raising_step, mode=mode):
                        bot, logs = self.run_case(path, raising_step, mode)
                        self.assert_modules(bot, raising_step, mode)
                        self.assert_final_state(bot, path, raising_step, mode)
                        if raising_step is not None:
                            self.assertTrue(any(
                                r.levelno >= logging.ERROR and "cleanup step" in r.getMessage()
                                for r in logs.records), [r.getMessage() for r in logs.records])
                        if not (raising_step == "_close_voice_status" and mode == "before"):
                            self.assertIn(self.writer.last_state, TERMINAL_VOICE_STATES,
                                          self.writer.published)


@override_settings(**{**VOICE_SETTINGS, "RECORDING_ENABLED": True,
                      "RECORDING_SAMPLE_RATE": 16000})
class RecordingCleanupPathProperties(TempRecordingsDirMixin, CleanupPathProperties):
    """The same grid with recording on: the speaking transcriber records rec_mix_<id>
    (sink + 2 loopbacks) and cleanup stops the recorder, then the mix, then meet_out_<id>
    (Req 4.8, design §2.6). Zero modules are left on every exit path."""

    def setUp(self):
        super().setUp()
        self.make_recordings_dir()
        self.recorders: list[FakeRecorder] = []

        def make_recorder(monitor, path, sample_rate=16000):
            recorder = FakeRecorder(self.events, monitor, path, sample_rate)
            self.recorders.append(recorder)
            return recorder

        patcher = mock.patch(CTRL + "MeetingRecorder", side_effect=make_recorder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_exit_path_leaves_no_pulse_modules(self):
        self.run_grid()
        # The grid really exercised the mix (not only the paths that never record).
        self.assertTrue(any(r.monitor.startswith("rec_mix_") for r in self.recorders))

    def test_recorder_stops_before_the_mix_and_the_mix_before_the_capture_sink(self):
        path = EXIT_PATHS[0]
        bot, _ = self.run_case(path, None, "none")
        mix = [i for i, e in enumerate(self.events)
               if e.startswith("unload:") and f"rec_mix_{bot.object_id}" in e]
        capture = next(i for i, e in enumerate(self.events) if e.startswith("unload:")
                       and f"sink_name=meet_out_{bot.object_id}" in e)
        self.assertEqual(len(mix), 3)
        self.assertLess(self.events.index("recorder_stop"), min(mix))
        self.assertLess(max(mix), capture)
