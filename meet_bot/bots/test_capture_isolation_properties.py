"""Property 17: capture failures are isolated (spec task 4.4).

**Validates: Requirements 3.12, 4.9, 4.11**

Everything the bot captures *besides* the transcript - speaker activity, the recording mix,
the people list, leave-when-alone - is evidence. A bug or DOM change in any of it may cost
that evidence, but it may never cost the transcript, leak a PulseAudio module, leave a
Recording open or skip a cleanup step.

The grid breaks one component per case, at a seeded call number, and then checks the four
invariants. Seeded `random.Random` (no hypothesis) picks which call raises and which
exception type, so every run of the suite covers the same cases.

Offline like the rest: FakePactl, FakePopen, a fake recorder, a fake LiveKit bridge and a
scripted adapter. TransactionTestCase because the activity recorder writes from its own
thread, hence its own database connection.
"""

from __future__ import annotations

import random
import threading
from unittest import mock

from django.test import TransactionTestCase, override_settings

from bots.bot_controller.activity_recorder import ActivityRecorder
from bots.bot_controller.alone import AloneDetector
from bots.bot_controller.bot_controller import BotController
from bots.live.record_mix import RecordMix
from bots.models import Bot, Job, Recording, SpeakerEvent
from bots.services.join import JoinRequest, join_meeting
from bots.test_cleanup_paths import FakePopen, PulseLedgerMixin
from bots.test_livekit_wiring import CTRL, VOICE_SETTINGS, ScriptedAdapter
from bots.test_recordings import FakeRecorder, TempRecordingsDirMixin

CAPTIONS = ["Hello", "Hello everyone"]          # -> exactly one saved Utterance
SEEDS = range(6)
ERRORS = (RuntimeError, ValueError, AttributeError, KeyError, OSError)


class CaptureBoom(Exception):
    """Injected capture failure."""


class ActivityScriptedAdapter(ScriptedAdapter):
    """ScriptedAdapter that also answers read_people() and read_activity()."""

    def __init__(self, events=None, **kwargs):
        super().__init__(events=events, **kwargs)
        self.people_reads = 0
        self.activity_reads = 0

    def read_people(self):
        from bots.google_meet.google_meet_adapter import PeopleReading
        self.people_reads += 1
        return PeopleReading(("Asha", "Bikram"), "panel")

    def read_activity(self):
        from bots.google_meet.google_meet_adapter import ActivitySnapshot
        self.activity_reads += 1
        return ActivitySnapshot(("Asha",), True)


# (label, target class, method, raise before or after the real work)
TARGETS: tuple[tuple[str, type, str, str], ...] = (
    ("activity.start", ActivityRecorder, "start", "before"),
    ("activity.observe_captions", ActivityRecorder, "observe_captions", "before"),
    ("activity.observe_tiles", ActivityRecorder, "observe_tiles", "before"),
    ("activity.observe_people", ActivityRecorder, "observe_people", "before"),
    ("activity.close", ActivityRecorder, "close", "before"),
    ("activity.write", ActivityRecorder, "_write", "before"),
    ("record_mix.create", RecordMix, "create", "before"),
    # `remove` raises *after* unloading: a remove that never unloads would leak modules by
    # definition, which is the cleanup-step grid's case (test_cleanup_properties.py).
    ("record_mix.remove", RecordMix, "remove", "after"),
    ("alone.observe", AloneDetector, "observe", "before"),
    ("alone.should_leave", AloneDetector, "should_leave", "before"),
    ("adapter.read_people", ActivityScriptedAdapter, "read_people", "before"),
    ("adapter.read_activity", ActivityScriptedAdapter, "read_activity", "before"),
)


def breaking(original, label: str, mode: str, nth: int, error: type[BaseException]):
    """Wrap `original` so its `nth` call raises (before or after doing its work)."""
    state = {"calls": 0}

    def wrapper(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] != nth:
            return original(*args, **kwargs)
        if mode == "after":
            result = original(*args, **kwargs)
            raise error(f"{label} failed after call {nth}") from CaptureBoom(label)
        raise error(f"{label} failed on call {nth}")

    wrapper.__name__ = getattr(original, "__name__", label)
    wrapper.breaker_state = state
    return wrapper


@override_settings(**{**VOICE_SETTINGS, "RECORDING_ENABLED": True,
                      "RECORDING_SAMPLE_RATE": 16000, "ACTIVITY_TICK_SECONDS": 0.2,
                      "MEET_TILE_SIGNAL": True, "LEAVE_WHEN_ALONE_SECONDS": 120})
class CaptureIsolationProperties(TempRecordingsDirMixin, PulseLedgerMixin,
                                 TransactionTestCase):
    """Property 17: breaking any capture component keeps the transcript and the cleanup."""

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
        # Real runs read the people list every 15 s; these runs last well under a second,
        # so shorten the cadence to exercise leave-when-alone and attendance capture.
        cadence = mock.patch(CTRL + "PEOPLE_READ_SECONDS_TRANSCRIBER", 0.05)
        cadence.start()
        self.addCleanup(cadence.stop)
        self.case = 0

    # ---- one run ----------------------------------------------------------------------
    def run_bot(self, label: str) -> tuple[Bot, ActivityScriptedAdapter]:
        self.case += 1
        self.events.clear()
        self.recorders.clear()
        FakePopen.instances = []
        # A speaking transcriber: it uses the recording mix as well (Req 4.8).
        bot = join_meeting(JoinRequest(
            meeting_url=f"https://meet.google.com/cap-iso{self.case:03d}-xyz",
            name=f"Speaker {self.case}", can_speak=True)).bot
        adapter = ActivityScriptedAdapter(self.events, in_meeting=[True] * 6,
                                          caption_script=CAPTIONS)
        controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                   poll_seconds=0.05, max_seconds=5, enable_media=True)
        controller.run()
        bot.refresh_from_db()
        return bot, adapter

    # ---- the four invariants ----------------------------------------------------------
    def assert_transcript_kept(self, bot: Bot, label: str) -> None:
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"], f"{label}: the transcript was lost")

    def assert_recording_closed(self, bot: Bot, label: str) -> None:
        recordings = Recording.objects.filter(bot=bot)
        self.assertEqual(recordings.count(), 1, f"{label}: expected one Recording")
        recording = recordings.get()
        self.assertEqual(recording.state, Recording.State.COMPLETED,
                         f"{label}: the Recording was left open")
        self.assertGreater(recording.duration_ms, 0, label)

    def assert_cleanup_ran(self, bot: Bot, adapter, label: str) -> None:
        self.assertEqual(bot.state, Bot.State.ENDED, f"{label}: the bot did not end cleanly")
        self.assertTrue(bot.end_reason, f"{label}: no end reason was stored")
        self.assertTrue(adapter.left, f"{label}: adapter.leave() never ran")
        self.assertTrue(Job.objects.filter(meeting=bot.meeting,
                                           kind=Job.Kind.FINISH_CHECK).exists(),
                        f"{label}: the finish hook (last cleanup step) never ran")

    def assert_no_modules_left(self, bot: Bot, label: str) -> None:
        self.assertEqual(self.pactl.modules_for(bot.object_id), {},
                         f"{label}: PulseAudio modules were left loaded: {self.events}")

    def assert_no_capture_thread_left(self, bot: Bot, label: str) -> None:
        """A capture thread that outlives the cleanup would keep writing after the bot
        ended (and, in these tests, fight the next case for the database)."""
        alive = [thread.name for thread in threading.enumerate()
                 if thread.name == f"activity-{bot.object_id}" and thread.is_alive()]
        self.assertEqual(alive, [], f"{label}: the activity writer thread is still running")

    def check_all(self, bot: Bot, adapter, label: str) -> None:
        self.assert_transcript_kept(bot, label)
        self.assert_recording_closed(bot, label)
        self.assert_cleanup_ran(bot, adapter, label)
        self.assert_no_modules_left(bot, label)
        self.assert_no_capture_thread_left(bot, label)

    # ---- the grid ---------------------------------------------------------------------
    def test_a_healthy_run_captures_activity(self):
        """Baseline: with nothing broken, the capture really does produce evidence."""
        bot, adapter = self.run_bot("baseline")
        self.check_all(bot, adapter, "baseline")
        self.assertTrue(SpeakerEvent.objects.filter(meeting=bot.meeting).exists(),
                        "the baseline case captured no Speaker_Events, so the grid below "
                        "would prove nothing")
        self.assertGreater(adapter.activity_reads, 0)
        self.assertGreater(adapter.people_reads, 0)

    def test_breaking_any_capture_component_keeps_transcript_and_cleanup(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            for label, target, method, mode in TARGETS:
                nth = rng.randint(1, 3)
                error = rng.choice(ERRORS)
                with self.subTest(seed=seed, target=label, call=nth, error=error.__name__):
                    original = getattr(target, method)
                    wrapper = breaking(original, label, mode, nth, error)
                    with mock.patch.object(target, method, wrapper):
                        bot, adapter = self.run_bot(label)
                    self.check_all(bot, adapter, f"seed {seed} {label} call {nth}")
                    self.assertGreaterEqual(wrapper.breaker_state["calls"], 1,
                                            f"{label} was never called, so this case "
                                            f"proved nothing")
