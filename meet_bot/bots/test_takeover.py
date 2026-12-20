"""Idle listeners, transcriber takeover and demotion (spec post-meeting-llm-transcript,
task 3.1; Req 2.2, 2.4-2.8; design §2.1, §2.3, §2.4).

Written test-first: these tests describe task 3.2 and fail until it lands.

Expected API (implemented in task 3.2)
--------------------------------------
``bots.bot_controller.bot_controller.claim_transcriber(bot: Bot) -> bool``
    One ``transaction.atomic`` block under ``lock_meeting_key(bot.meeting.meeting_key)``
    (called through the controller module's ``lock_meeting_key`` name). Re-reads the
    Meeting; returns False when it is not ACTIVE or already has a live transcriber.
    Otherwise every other TRANSCRIBER of the occurrence becomes LISTENER with
    ``demoted_at`` set, and ``bot`` goes LISTENER -> TRANSCRIBER with ``promoted_at`` by a
    conditional update; returns True only when that update changed one row.

``settings.TRANSCRIBER_TAKEOVER_SECONDS`` (default 60, >= Bot.HEARTBEAT_TIMEOUT_SECONDS)
    Read at loop time. A listener claims once the occurrence has had no live transcriber
    for this long (checked every 5 s on the controller module's ``time.time()`` clock).

``BotController._meeting_loop(adapter, deadline) -> str``
    The unified loop (design §2.3) used by ``run()`` for both roles. A listener never
    enables captions, never calls ``adapter.read_captions()`` and records nothing. On a won
    claim ``_promote(adapter)`` runs, in this order:
    ``adapter.enable_captions(tick=<heartbeat callable>)`` -> ``self._start_activity(adapter)``
    -> ``self._start_recording()`` (a new Recording in the same occurrence). A transcriber
    re-reads its role from the DB at least every 5 s; when it finds LISTENER it runs
    ``_demote(adapter)``: flush captions (``_save_final_captions``) -> ``self._stop_activity()``
    -> ``_stop_recording()`` (conditional close via ``Recording.mark_finished``) -> continue
    as a listener (no more caption reads).

Activity recorder seam: ``BotController._start_activity(adapter) -> None`` and
``BotController._stop_activity() -> None``. In task 3.2 they are no-ops (never raise);
group 4 makes them start/stop the real ActivityRecorder. These tests patch both methods to
observe the calls (``create=True`` so the patch works before 3.2).

Capture sink (design §2.1): with ``enable_media`` and ``RECORDING_ENABLED``, every bot
creates ``meet_out_<id>`` before Chrome starts, listeners included, so a promoted listener
records without restarting Chrome.

How the two bots are driven: single-threaded and deterministic. The controller module's
``time`` is a FakeClock (sleep advances it instantly); bot liveness (``last_heartbeat`` vs
``timezone.now()``) is driven by writing stale heartbeats straight into the test DB. The
old transcriber's "stall" happens inside its adapter's ``is_in_meeting()`` hook: its
heartbeat is made stale, the other bot claims, and the clock jumps forward. PulseAudio and
parec are faked with ControllerWiringBase mocks and FakeRecorder.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from bots.bot_controller.bot_controller import (BotController, SpeakingBotConflict,
                                                elect_and_create_bot)
from bots.models import Bot, Meeting, Recording
from bots.test_bot_controller import FakeAdapter, FakeClock
from bots.test_livekit_wiring import CTRL, VOICE_SETTINGS, ControllerWiringBase
from bots.test_recordings import FakeRecorder, TempRecordingsDirMixin

URL = "https://meet.google.com/tak-eove-rxx"
TAKEOVER_SECONDS = 60


def claim_transcriber(bot: Bot) -> bool:
    """Resolved at call time so a missing function fails each test, not the module import."""
    from bots.bot_controller import bot_controller
    return bot_controller.claim_transcriber(bot)


def make_stale(bot: Bot) -> None:
    """Make a bot look dead (its process stalled or was killed)."""
    Bot.objects.filter(pk=bot.pk).update(
        last_heartbeat=timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 30))


class TakeoverAdapter(FakeAdapter):
    """Fake Meet on a virtual clock: in the meeting for `leave_after` s after the first poll.

    Logs caption reads and enable_captions calls with their virtual times. Captions are only
    returned once enabled. `growing_captions` makes the caption text change on every read,
    so it stays live (unsaved) until the controller flushes it.
    """

    def __init__(self, clock, events, label, *, leave_after, caption_script=(),
                 growing_captions=False, on_poll=None):
        super().__init__(caption_script=list(caption_script))
        self.clock, self.events, self.label = clock, events, label
        self.leave_after = leave_after
        self.growing_captions = growing_captions
        self.on_poll = on_poll
        self.admitted_at: float | None = None
        self.read_times: list[float] = []
        self.enable_calls: list[tuple[float, object]] = []
        self.output_sink = None
        self.output_sink_at_start = "unset"

    def start(self):
        self.output_sink_at_start = self.output_sink
        self.events.append(f"{self.label}:chrome_start")
        super().start()

    def is_in_meeting(self):
        if self.admitted_at is None:
            self.admitted_at = self.clock.now
        result = self.clock.now < self.admitted_at + self.leave_after
        if self.on_poll is not None:
            self.on_poll(self, result)
        return result

    def enable_captions(self, timeout=60, tick=None, **kwargs):
        self.enable_calls.append((self.clock.now, tick))
        self.events.append(f"{self.label}:enable_captions")
        if tick is not None:
            tick()
        self.captions_enabled = True
        return True

    def read_captions(self):
        self.read_times.append(self.clock.now)
        if not self.captions_enabled:
            return []
        if self.growing_captions:
            text = "Hello" + " again" * len(self.read_times)
            return [{"speaker_id": "p1", "speaker_name": "Asha", "text": text}]
        return super().read_captions()

    def leave(self):
        self.events.append(f"{self.label}:leave")
        super().leave()


@override_settings(**{**VOICE_SETTINGS, "RECORDING_ENABLED": True, "RECORDING_SAMPLE_RATE": 16000,
                      "TRANSCRIBER_TAKEOVER_SECONDS": TAKEOVER_SECONDS,
                      "LEAVE_WHEN_ALONE_SECONDS": 0})
class TakeoverTestBase(TempRecordingsDirMixin, ControllerWiringBase):
    URL = URL

    def setUp(self):
        super().setUp()
        self.make_recordings_dir()
        self.clock = FakeClock()
        for patcher in (mock.patch(CTRL + "time", self.clock),
                        mock.patch(CTRL + "MeetingRecorder", side_effect=self._make_recorder)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.recorders: list[FakeRecorder] = []
        self.activity: list[tuple[str, str, float]] = []   # (bot object_id, start|stop, time)
        clock, activity = self.clock, self.activity

        def start_activity(controller, adapter=None):
            activity.append((controller.bot.object_id, "start", clock.now))
            self.events.append(f"{controller.bot.object_id}:activity_start")

        def stop_activity(controller):
            activity.append((controller.bot.object_id, "stop", clock.now))
            self.events.append(f"{controller.bot.object_id}:activity_stop")

        for name, fake in (("_start_activity", start_activity), ("_stop_activity", stop_activity)):
            patcher = mock.patch.object(BotController, name, fake, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _make_recorder(self, monitor, path, sample_rate=16000):
        recorder = FakeRecorder(self.events, monitor, path, sample_rate)
        self.recorders.append(recorder)
        return recorder

    def adapter_for(self, bot: Bot, **kwargs) -> TakeoverAdapter:
        return TakeoverAdapter(self.clock, self.events, bot.object_id, **kwargs)

    def run_controller(self, bot: Bot, adapter: TakeoverAdapter) -> Bot:
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=1.0,
                      max_seconds=600, enable_media=True).run()
        bot.refresh_from_db()
        return bot

    def activity_of(self, bot: Bot, kind: str) -> list[float]:
        return [t for object_id, k, t in self.activity if object_id == bot.object_id and k == kind]


class IdleListenerTests(TakeoverTestBase):
    """Req 2.2 (and design §2.1): a listener with a live transcriber stays idle."""

    def test_listener_records_nothing_and_reads_no_captions(self):
        admitted(elect_and_create_bot(URL, "Transcriber"))   # live for the whole test
        listener = elect_and_create_bot(URL, "Listener")
        adapter = self.adapter_for(listener, leave_after=3 * TAKEOVER_SECONDS)

        listener = self.run_controller(listener, adapter)

        self.assertEqual(listener.role, Bot.Role.LISTENER)
        self.assertIsNone(listener.promoted_at)
        self.assertEqual(adapter.enable_calls, [])
        self.assertEqual(adapter.read_times, [])
        self.assertEqual(self.recorders, [])
        self.assertFalse(Recording.objects.filter(bot=listener).exists())
        self.assertEqual(self.activity_of(listener, "start"), [])
        self.assertFalse(listener.meeting.utterances.exists())

    def test_listener_gets_a_capture_sink_before_chrome(self):
        admitted(elect_and_create_bot(URL, "Transcriber"))
        listener = elect_and_create_bot(URL, "Listener")
        adapter = self.adapter_for(listener, leave_after=5)

        self.run_controller(listener, adapter)

        self.mocks["NullSink"].assert_called_once_with(f"meet_out_{listener.object_id}")
        self.assertEqual(adapter.output_sink_at_start, f"meet_out_{listener.object_id}")
        self.assertEqual(self.recorders, [])


class ClaimTranscriberTests(TakeoverTestBase):
    """Req 2.4, 2.5, 2.8: the claim itself, on the test DB."""

    def setUp(self):
        super().setUp()
        self.old = admitted(elect_and_create_bot(URL, "Old transcriber"))
        # Listeners only ever claim from inside the meeting, so they are admitted too.
        self.first = admitted(elect_and_create_bot(URL, "Listener 1"))
        self.second = admitted(elect_and_create_bot(URL, "Listener 2"))

    def test_no_claim_while_a_live_transcriber_exists(self):
        self.assertFalse(claim_transcriber(self.first))
        self.assertEqual(Bot.objects.get(pk=self.old.pk).role, Bot.Role.TRANSCRIBER)
        self.assertEqual(Bot.objects.get(pk=self.first.pk).role, Bot.Role.LISTENER)

    def test_only_one_of_two_listeners_wins(self):
        make_stale(self.old)

        results = [claim_transcriber(self.first), claim_transcriber(self.second)]

        self.assertEqual(results, [True, False])
        roles = dict(Bot.objects.filter(meeting=self.old.meeting).values_list("pk", "role"))
        self.assertEqual(roles, {self.old.pk: Bot.Role.LISTENER,
                                 self.first.pk: Bot.Role.TRANSCRIBER,
                                 self.second.pk: Bot.Role.LISTENER})
        self.assertIsNotNone(Bot.objects.get(pk=self.first.pk).promoted_at)
        self.assertIsNone(Bot.objects.get(pk=self.second.pk).promoted_at)

    def test_claim_demotes_the_old_transcriber_at_claim_time(self):
        make_stale(self.old)

        self.assertTrue(claim_transcriber(self.first))

        old = Bot.objects.get(pk=self.old.pk)
        self.assertEqual(old.role, Bot.Role.LISTENER)
        self.assertIsNotNone(old.demoted_at)

    def test_join_electing_a_new_transcriber_demotes_the_stalled_one(self):
        # Found by Property 4: otherwise the stalled one resumes as a second transcriber.
        make_stale(self.old)
        make_stale(self.first)
        make_stale(self.second)

        new = elect_and_create_bot(URL, "New transcriber")

        self.assertEqual(new.role, Bot.Role.TRANSCRIBER)
        old = Bot.objects.get(pk=self.old.pk)
        self.assertEqual(old.role, Bot.Role.LISTENER)
        self.assertIsNotNone(old.demoted_at)

    def test_claim_runs_under_the_meeting_key_lock(self):
        make_stale(self.old)
        from bots.services.occurrences import lock_meeting_key as real_lock
        with mock.patch(CTRL + "lock_meeting_key", side_effect=real_lock) as lock:
            self.assertTrue(claim_transcriber(self.first))
        lock.assert_any_call("tak-eove-rxx")

    def test_no_claim_on_an_ended_occurrence(self):
        make_stale(self.old)
        Meeting.objects.filter(pk=self.old.meeting_id).update(state=Meeting.State.ENDED)

        self.assertFalse(claim_transcriber(self.first))
        self.assertEqual(Bot.objects.get(pk=self.first.pk).role, Bot.Role.LISTENER)

    def test_speaking_claim_is_unchanged_by_a_takeover(self):
        # A speaking listener (later joins are silent, so set the flag on the row directly).
        speaker = elect_and_create_bot(URL, "Speaker")
        Bot.objects.filter(pk=speaker.pk).update(can_speak=True)
        self.assertEqual(speaker.role, Bot.Role.LISTENER)
        make_stale(self.old)

        self.assertTrue(claim_transcriber(self.first))       # a non-speaking bot takes over

        meeting = Meeting.objects.get(pk=self.old.meeting_id)
        self.assertEqual(dict(meeting.bots.values_list("pk", "can_speak")),
                         {self.old.pk: False, self.first.pk: False, self.second.pk: False,
                          speaker.pk: True})
        self.assertEqual(meeting.live_speaking_bot().pk, speaker.pk)
        later = elect_and_create_bot(URL, "Second speaker", can_speak=True)
        self.assertFalse(later.can_speak)


class ListenerTakeoverTests(TakeoverTestBase):
    """Req 2.4, 2.6: a listener takes over after TRANSCRIBER_TAKEOVER_SECONDS."""

    def setUp(self):
        super().setUp()
        self.old = admitted(elect_and_create_bot(URL, "Old transcriber"))
        self.listener = elect_and_create_bot(URL, "Listener")

    def run_listener(self):
        # The transcriber is alive and inside when the listener is admitted (so the listener
        # stays a listener), then its process dies on the listener's next poll.
        polls = []

        def transcriber_dies_after_admission(adapter, in_meeting):
            polls.append(in_meeting)
            if len(polls) == 2:
                make_stale(self.old)

        adapter = self.adapter_for(self.listener, leave_after=TAKEOVER_SECONDS + 60,
                                   caption_script=["Hello", "Hello everyone"],
                                   on_poll=transcriber_dies_after_admission)
        return self.run_controller(self.listener, adapter), adapter

    def test_listener_claims_after_the_takeover_time(self):
        bot, adapter = self.run_listener()

        self.assertEqual(len(adapter.enable_calls), 1, "the listener never took over")
        waited = adapter.enable_calls[0][0] - adapter.admitted_at
        self.assertGreaterEqual(waited, TAKEOVER_SECONDS)
        self.assertLessEqual(waited, TAKEOVER_SECONDS + 10)
        self.assertEqual(bot.role, Bot.Role.TRANSCRIBER)
        self.assertIsNotNone(bot.promoted_at)
        old = Bot.objects.get(pk=self.old.pk)
        self.assertEqual(old.role, Bot.Role.LISTENER)
        self.assertIsNotNone(old.demoted_at)

    def test_no_caption_reads_before_the_claim(self):
        _, adapter = self.run_listener()

        self.assertTrue(adapter.enable_calls, "the listener never took over")
        claimed_at = adapter.enable_calls[0][0]
        self.assertEqual([t for t in adapter.read_times if t < claimed_at], [])

    def test_winner_enables_captions_with_tick_then_activity_then_a_new_recording(self):
        bot, adapter = self.run_listener()

        self.assertTrue(adapter.enable_calls, "the listener never took over")
        self.assertTrue(callable(adapter.enable_calls[0][1]), "enable_captions needs tick=")
        ev, label = self.events, bot.object_id
        self.assertLess(ev.index(f"{label}:enable_captions"), ev.index(f"{label}:activity_start"))
        self.assertLess(ev.index(f"{label}:activity_start"), ev.index("recorder_start"))
        self.assertEqual(len(self.recorders), 1)
        self.assertEqual(self.recorders[0].monitor, f"meet_out_{label}.monitor")

        recording = Recording.objects.get()
        self.assertEqual((recording.meeting_id, recording.bot_id), (bot.meeting_id, bot.pk))
        self.assertEqual(recording.state, Recording.State.COMPLETED)   # closed at cleanup
        self.assertGreaterEqual(recording.started_at, bot.promoted_at - timedelta(seconds=5))
        # Captions are saved by the new transcriber, exactly as before.
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])


class FirstAdmittedTranscribesTests(TakeoverTestBase):
    """The first bot INSIDE the meeting transcribes, speaking or not.

    The first bot to ask is made the transcriber, but the host may keep it in the lobby (or
    never let it in) while admitting a later bot. That later bot must transcribe at once,
    and the first one, if admitted later, must only listen: exactly one transcriber.
    """

    def test_listener_admitted_while_the_transcriber_waits_claims_at_once(self):
        waiting = elect_and_create_bot(URL, "Speaker", can_speak=True)   # still in the lobby
        listener = elect_and_create_bot(URL, "Listener")
        self.assertEqual(listener.role, Bot.Role.LISTENER)
        adapter = self.adapter_for(listener, leave_after=10,
                                   caption_script=["Hello", "Hello everyone"])

        listener = self.run_controller(listener, adapter)

        self.assertEqual(listener.role, Bot.Role.TRANSCRIBER)
        self.assertIsNotNone(listener.promoted_at)
        self.assertIsNotNone(listener.admitted_at)
        self.assertEqual(len(adapter.enable_calls), 1)
        self.assertEqual(adapter.enable_calls[0][0], adapter.admitted_at)   # no 60 s wait
        self.assertEqual(len(self.recorders), 1)
        self.assertEqual(list(listener.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])
        waiting.refresh_from_db()
        self.assertEqual(waiting.role, Bot.Role.LISTENER)
        self.assertIsNotNone(waiting.demoted_at)
        self.assertTrue(waiting.can_speak)          # the speaking flag is untouched

    def test_transcriber_admitted_after_losing_the_role_only_listens(self):
        late = elect_and_create_bot(URL, "Late")
        inside = admitted(elect_and_create_bot(URL, "Inside"))
        self.assertTrue(claim_transcriber(inside))
        adapter = self.adapter_for(late, leave_after=5)

        late = self.run_controller(late, adapter)

        self.assertEqual(late.role, Bot.Role.LISTENER)
        self.assertIsNotNone(late.admitted_at)
        self.assertEqual(adapter.enable_calls, [])
        self.assertEqual(self.recorders, [])
        self.assertEqual(Bot.objects.get(pk=inside.pk).role, Bot.Role.TRANSCRIBER)

    def test_admitted_transcriber_keeps_the_role(self):
        bot = elect_and_create_bot(URL, "Only")
        adapter = self.adapter_for(bot, leave_after=5)

        bot = self.run_controller(bot, adapter)

        self.assertEqual(bot.role, Bot.Role.TRANSCRIBER)
        self.assertIsNone(bot.promoted_at)
        self.assertIsNotNone(bot.admitted_at)
        self.assertEqual(len(adapter.enable_calls), 1)

    def test_a_waiting_transcriber_does_not_block_a_claim(self):
        elect_and_create_bot(URL, "Waiting")
        listener = elect_and_create_bot(URL, "Listener")
        self.assertTrue(listener.meeting.has_active_transcriber())
        self.assertFalse(listener.meeting.has_admitted_transcriber())
        self.assertTrue(claim_transcriber(listener))


class DemotionTests(TakeoverTestBase):
    """Req 2.7: a stalled transcriber that resumes as LISTENER demotes itself."""

    STALL_AFTER = 10       # virtual seconds in the meeting before the stall
    STALL_SECONDS = 70     # longer than the heartbeat timeout

    def setUp(self):
        super().setUp()
        self.old = elect_and_create_bot(URL, "Old transcriber")
        self.winner = elect_and_create_bot(URL, "Listener")
        self.resumed_at: float | None = None
        self.polls: list[tuple[float, str, int]] = []   # (time, recording state, utterances)
        self.close_before_resume = False

    def _on_poll(self, adapter: TakeoverAdapter, in_meeting: bool) -> None:
        recording = Recording.objects.filter(bot=self.old).first()
        self.polls.append((self.clock.now, recording.state if recording else "",
                           self.old.meeting.utterances.count()))
        if self.resumed_at is not None or self.clock.now < adapter.admitted_at + self.STALL_AFTER:
            return
        # The stall: the old transcriber stops heartbeating, the listener claims, time passes.
        make_stale(self.old)
        self.assertTrue(claim_transcriber(self.winner))
        if self.close_before_resume:   # Recording_Recovery closed the row meanwhile
            Recording.objects.filter(bot=self.old, state=Recording.State.RECORDING).update(
                state=Recording.State.COMPLETED, duration_ms=777, size_bytes=24_044,
                ended_at=timezone.now())
        self.clock.sleep(self.STALL_SECONDS)
        self.resumed_at = self.clock.now

    def run_old_transcriber(self):
        adapter = self.adapter_for(self.old, leave_after=self.STALL_AFTER + self.STALL_SECONDS + 30,
                                   growing_captions=True, on_poll=self._on_poll)
        return self.run_controller(self.old, adapter), adapter

    def test_role_is_listener_from_claim_time(self):
        self.run_old_transcriber()
        old = Bot.objects.get(pk=self.old.pk)
        self.assertEqual(old.role, Bot.Role.LISTENER)
        self.assertIsNotNone(old.demoted_at)

    def test_resumed_transcriber_stops_capture_while_still_in_the_meeting(self):
        bot, adapter = self.run_old_transcriber()

        self.assertIsNotNone(self.resumed_at)
        stops = self.activity_of(bot, "stop")
        self.assertTrue(stops, "the resumed transcriber never demoted itself")
        self.assertLessEqual(stops[0] - self.resumed_at, 6.0)    # within one role check
        self.assertEqual([t for t in adapter.read_times if t > stops[0]], [])
        ev, label = self.events, bot.object_id
        self.assertLess(ev.index(f"{label}:activity_stop"), ev.index("recorder_stop"))
        self.assertLess(ev.index("recorder_stop"), ev.index(f"{label}:leave"))
        # Closed at demotion, while still polling the meeting (not at cleanup).
        closed = [(t, n) for t, state, n in self.polls
                  if t >= self.resumed_at and state == Recording.State.COMPLETED]
        self.assertTrue(closed, "the recording stayed open until the bot left")
        # The live caption was flushed at demotion, and nothing was saved twice.
        self.assertEqual(closed[0][1], 1)
        self.assertEqual(bot.meeting.utterances.count(), 1)
        self.assertTrue(bot.meeting.utterances.get().text.startswith("Hello"))

    def test_demotion_keeps_the_saved_data(self):
        bot, _ = self.run_old_transcriber()

        recording = Recording.objects.get(bot=bot)
        self.assertEqual(recording.state, Recording.State.COMPLETED)
        self.assertEqual((recording.duration_ms, recording.size_bytes), (1500, 48044))
        self.assertEqual(self.recorders[0].stop_calls, 1)
        self.assertEqual(bot.state, Bot.State.ENDED)

    def test_demotion_closes_the_recording_conditionally(self):
        self.close_before_resume = True
        with self.assertLogs("bots.models", level="WARNING") as logs:
            bot, _ = self.run_old_transcriber()

        self.assertTrue(any("already closed" in line for line in logs.output))
        recording = Recording.objects.get(bot=bot)
        self.assertEqual((recording.state, recording.duration_ms),
                         (Recording.State.COMPLETED, 777))      # the recovery's values stay
        self.assertTrue(self.activity_of(bot, "stop"), "the resumed transcriber never demoted")


def admitted(bot: Bot) -> Bot:
    """Mark a bot as inside the meeting: only an admitted transcriber keeps listeners idle."""
    from django.utils import timezone
    Bot.objects.filter(pk=bot.pk).update(admitted_at=timezone.now())
    bot.refresh_from_db()
    return bot
