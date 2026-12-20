from unittest import mock

from django.test import TestCase

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.models import Bot, Meeting

CTRL = "bots.bot_controller.bot_controller."


def skip_exit_recheck_pause(testcase) -> None:
    """For real-time controller tests: skip the 2-miss rule's 1 s pause between misses.

    The fakes end a run with is_in_meeting() False, which now costs one recheck pause per
    run; the rule itself (and the 1 s spacing) is tested on a virtual clock in
    BotExitHandlingTests, which does not use this.
    """
    patcher = mock.patch(CTRL + "EXIT_RECHECK_SECONDS", 0.0)
    patcher.start()
    testcase.addCleanup(patcher.stop)


class FakeAdapter:
    """
    A stand-in for GoogleMeetAdapter. It plays a scripted list of caption texts and
    pretends to be 'in the meeting' for a fixed number of checks. No real browser.
    """

    def __init__(self, caption_script=None, in_meeting_polls=1):
        self._script = list(caption_script or [])
        self._read_index = 0
        self._in_meeting_calls = 0
        self._in_meeting_polls = in_meeting_polls
        self.started = self.joined = self.left = self.captions_enabled = False
        # What the exit page says once the bot is out (see GoogleMeetAdapter.exit_kind).
        self.exit_kind_value = "meeting_ended"

    def start(self):
        self.started = True

    def join(self, timeout=30):
        self.joined = True

    def enable_captions(self, timeout=60, tick=None):
        self.captions_enabled = True
        return True

    def exit_kind(self):
        return self.exit_kind_value

    def is_in_meeting(self):
        self._in_meeting_calls += 1
        return self._in_meeting_calls <= self._in_meeting_polls
    
    def get_display_number(self):
        return None

    def read_captions(self):
        if self._read_index < len(self._script):
            text = self._script[self._read_index]
            self._read_index += 1
            return [{"speaker_id": "unknown", "speaker_name": None, "text": text}] if text else []
        return []
    
    def ensure_unmuted(self, tick=None):
        pass

    def leave(self):
        self.left = True


class RoleElectionTests(TestCase):
    def test_first_bot_is_transcriber_second_is_listener(self):
        b1 = elect_and_create_bot("https://meet.google.com/abc", "Bot 1")
        b2 = elect_and_create_bot("https://meet.google.com/abc", "Bot 2")
        self.assertEqual(b1.role, Bot.Role.TRANSCRIBER)
        self.assertEqual(b2.role, Bot.Role.LISTENER)
        self.assertEqual(b1.meeting, b2.meeting)  # same meeting is reused

    def test_stale_transcriber_does_not_block_new_transcriber(self):
        # Simulate a "ghost": a transcriber whose process was killed, so its heartbeat is old.
        from datetime import timedelta
        from django.utils import timezone
        from bots.models import Meeting

        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/ghost")
        stale_time = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 10)
        Bot.objects.create(
            meeting=meeting, name="Ghost", role=Bot.Role.TRANSCRIBER,
            state=Bot.State.JOINED, last_heartbeat=stale_time,
        )
        # A new bot for the same URL should become the transcriber (the ghost is ignored).
        new_bot = elect_and_create_bot("https://meet.google.com/ghost", "Fresh")
        self.assertEqual(new_bot.role, Bot.Role.TRANSCRIBER)


class FinishMeetingStateTests(TestCase):
    """`_finish` ends the occurrence from the DB state, not the meeting cached at start-up."""

    URL = "https://meet.google.com/fin-ishx-abc"

    def controller_for(self, bot: Bot) -> BotController:
        return BotController(bot.id, adapter_factory=lambda: None, enable_media=False)

    def test_late_finish_keeps_the_stale_end_time(self):
        from datetime import timedelta
        from django.utils import timezone

        bot = elect_and_create_bot(self.URL, "Late")
        controller = self.controller_for(bot)          # caches meeting as ACTIVE
        stale_end = timezone.now() - timedelta(minutes=6)
        Meeting.objects.filter(pk=bot.meeting_id).update(state=Meeting.State.ENDED,
                                                         ended_at=stale_end)
        controller._end_reason = Bot.EndReason.MEETING_ENDED
        controller._finish()
        meeting = Meeting.objects.get(pk=bot.meeting_id)
        self.assertEqual((meeting.state, meeting.ended_at), (Meeting.State.ENDED, stale_end))

    def test_finish_does_not_end_an_occurrence_with_a_newly_joined_bot(self):
        """A join that lands between the bot-row save and the meeting check must win."""
        bot = elect_and_create_bot(self.URL, "Leaving")
        controller = self.controller_for(bot)
        controller._end_reason = Bot.EndReason.STOPPED
        real_lock = mock.Mock()

        def join_during_lock(key):
            real_lock(key)
            elect_and_create_bot(self.URL, "Arriving")   # what a concurrent join would do

        with mock.patch(CTRL + "lock_meeting_key", side_effect=join_during_lock):
            controller._finish()
        real_lock.assert_called_once_with("fin-ishx-abc")
        meeting = Meeting.objects.get(pk=bot.meeting_id)
        self.assertEqual((meeting.state, meeting.ended_at), (Meeting.State.ACTIVE, None))

    def test_last_bot_finishing_ends_the_occurrence(self):
        bot = elect_and_create_bot(self.URL, "Only")
        controller = self.controller_for(bot)
        controller._end_reason = Bot.EndReason.ALONE
        controller._finish()
        meeting = Meeting.objects.get(pk=bot.meeting_id)
        self.assertEqual(meeting.state, Meeting.State.ENDED)
        self.assertIsNotNone(meeting.ended_at)
        self.assertEqual(controller.meeting.state, Meeting.State.ENDED)


class BotControllerTests(TestCase):
    def setUp(self):
        skip_exit_recheck_pause(self)

    def test_transcriber_records_transcript_and_ends(self):
        bot = elect_and_create_bot("https://meet.google.com/xyz", "Recorder")
        # in_meeting_polls: 1 for the admission wait + 2 for the two caption reads.
        fake = FakeAdapter(caption_script=["Hello", "Hello everyone"], in_meeting_polls=3)
        controller = BotController(
            bot.id, adapter_factory=lambda: fake, poll_seconds=0.0, max_seconds=5, enable_media=False
        )
        controller.run()

        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(fake.started and fake.joined and fake.captions_enabled and fake.left)

        # The caption was finalized (on flush) and saved once, with the latest text.
        texts = list(bot.meeting.utterances.values_list("text", flat=True))
        self.assertEqual(texts, ["Hello everyone"])

        bot.meeting.refresh_from_db()
        self.assertEqual(bot.meeting.state, Meeting.State.ENDED)

    def test_listener_does_not_record_and_keeps_meeting_active(self):
        admitted(elect_and_create_bot("https://meet.google.com/xyz", "Recorder"))  # transcriber
        listener = elect_and_create_bot("https://meet.google.com/xyz", "Listener")
        fake = FakeAdapter(in_meeting_polls=1)
        controller = BotController(
            listener.id, adapter_factory=lambda: fake, poll_seconds=0.0, max_seconds=5,
            enable_media=False,
        )
        controller.run()

        self.assertFalse(fake.captions_enabled)      # listener never turns on captions
        listener.refresh_from_db()
        self.assertEqual(listener.state, Bot.State.ENDED)
        # Transcriber is still active, so the meeting must NOT be ended.
        listener.meeting.refresh_from_db()
        self.assertEqual(listener.meeting.state, Meeting.State.ACTIVE)

    def test_speaking_bot_without_media_never_starts_bridge_and_still_records(self):
        # The voice path needs PulseAudio (vmic + meet_out); with media off the speaking
        # bot is transcript-only and must not construct a bridge or a token source.
        bot = elect_and_create_bot("https://meet.google.com/nomedia", "Talker", can_speak=True)
        fake = FakeAdapter(caption_script=["Hello", "Hello everyone"], in_meeting_polls=3)
        with mock.patch(CTRL + "LiveKitBridge") as bridge, \
                mock.patch(CTRL + "token_source_for") as token_source_for:
            BotController(bot.id, adapter_factory=lambda: fake, poll_seconds=0.0,
                          max_seconds=5, enable_media=False).run()

        bridge.assert_not_called()
        token_source_for.assert_not_called()
        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])


# ---- bot exit handling (spec post-meeting-llm-transcript, task 1.5; Req 5.1, 2.1) ---------
#
# Expected API (implemented in task 1.6, design §2.3 / §2.6):
#   adapter.exit_kind() -> "meeting_ended" | "connection_lost"
#       Reads the exit page text; anything unclassifiable is "connection_lost".
#   adapter.ensure_unmuted(tick=callable)
#   adapter.enable_captions(timeout=..., tick=callable)
#       Both call tick() on every retry iteration so the bot keeps heart-beating.
#   BotController.run()
#       Keeps the loop's EndReason (or never_admitted / stopped on KeyboardInterrupt /
#       error on exception); `_finish` writes Bot.end_reason together with the final state,
#       AFTER `_save_final_captions`.
#   Meeting loop: one is_in_meeting() False is tolerated; two in a row (1 s apart) end the
#       bot with the reason from exit_kind(); the deadline gives max_duration.
#   Heartbeats are written by BotController._heartbeat() (tests count its calls).


class FakeClock:
    """Virtual time for the controller module: sleep() advances it instantly."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


class ExitScriptAdapter(FakeAdapter):
    """FakeAdapter with a scripted is_in_meeting() sequence on a virtual clock.

    `in_meeting` is consumed one value per call (exceptions in it are raised); once it is
    exhausted `after` is returned. `wait_seconds` makes ensure_unmuted/enable_captions behave
    like the real retry loops: one virtual second per iteration, calling tick() each time.
    """

    def __init__(self, clock, in_meeting=(), after=True, caption_script=(), exit_kind="meeting_ended",
                 read_raises=None, wait_seconds=0, heartbeats=None):
        super().__init__(caption_script=list(caption_script))
        self.clock = clock
        self._in_meeting_script = list(in_meeting)
        self._after = after
        self.exit_kind_value = exit_kind
        self._read_raises = read_raises
        self._wait_seconds = wait_seconds
        self._heartbeats = heartbeats if heartbeats is not None else []
        self.in_meeting_log: list[tuple[float, bool]] = []
        self.exit_kind_calls = 0
        self.max_heartbeat_gap_during_waits = 0.0

    def is_in_meeting(self):
        value = self._in_meeting_script.pop(0) if self._in_meeting_script else self._after
        if isinstance(value, BaseException):
            raise value
        self.in_meeting_log.append((self.clock.now, value))
        return value

    def exit_kind(self):
        self.exit_kind_calls += 1
        return self.exit_kind_value

    def read_captions(self):
        if self._read_raises is not None:
            raise self._read_raises
        return super().read_captions()

    def _long_wait(self, tick):
        for _ in range(self._wait_seconds):
            self.clock.sleep(1.0)
            if tick is not None:
                tick()
            last = self._heartbeats[-1] if self._heartbeats else float("-inf")
            self.max_heartbeat_gap_during_waits = max(self.max_heartbeat_gap_during_waits,
                                                      self.clock.now - last)

    def ensure_unmuted(self, tick=None, **kwargs):
        self._long_wait(tick)

    def enable_captions(self, timeout=60, tick=None, **kwargs):
        self._long_wait(tick)
        self.captions_enabled = True
        return True


class BotExitHandlingTests(TestCase):
    """End reasons and the 2-miss exit rule, all on a virtual clock (no real waiting)."""

    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch(CTRL + "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Record the virtual time of every heartbeat write.
        self.heartbeats: list[float] = []
        original = BotController._heartbeat
        clock, heartbeats = self.clock, self.heartbeats

        def recording_heartbeat(controller, *args, **kwargs):
            heartbeats.append(clock.now)
            return original(controller, *args, **kwargs)

        hb_patcher = mock.patch.object(BotController, "_heartbeat", recording_heartbeat)
        hb_patcher.start()
        self.addCleanup(hb_patcher.stop)

    def _adapter(self, **kwargs):
        return ExitScriptAdapter(self.clock, heartbeats=self.heartbeats, **kwargs)

    def _run(self, adapter, *, url="https://meet.google.com/aaa-bbbb-ccc", listener=False,
             max_seconds=30):
        if listener:
            admitted(elect_and_create_bot(url, "Transcriber"))
        bot = elect_and_create_bot(url, "Exit Bot")
        controller = BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=1.0,
                                   max_seconds=max_seconds, enable_media=False)
        controller.run()
        bot.refresh_from_db()
        return bot

    # -- the 2-miss rule ---------------------------------------------------------------
    def test_single_not_in_meeting_reading_does_not_end_the_bot(self):
        # Admitted, one glitch (False), then in the meeting until the deadline.
        adapter = self._adapter(in_meeting=[True, True, True, False, True], after=True)
        bot = self._run(adapter, max_seconds=20)

        readings_after_glitch = [v for _, v in adapter.in_meeting_log[4:]]
        self.assertTrue(readings_after_glitch, "the bot stopped polling after one miss")
        self.assertTrue(all(readings_after_glitch))
        self.assertEqual(adapter.exit_kind_calls, 0)
        self.assertEqual(bot.end_reason, Bot.EndReason.MAX_DURATION)

    def test_two_not_in_meeting_readings_one_second_apart_end_the_bot(self):
        adapter = self._adapter(in_meeting=[True, True, True, False, False], after=True)
        bot = self._run(adapter, max_seconds=60)

        self.assertEqual(bot.end_reason, Bot.EndReason.MEETING_ENDED)
        self.assertEqual(bot.state, Bot.State.ENDED)
        misses = [t for t, v in adapter.in_meeting_log if not v]
        self.assertEqual(len(misses), 2)
        self.assertGreaterEqual(misses[1] - misses[0], 1.0)
        # It stopped right after the second miss, long before the 60 s deadline.
        self.assertEqual(len(adapter.in_meeting_log), 5)

    # -- exit page classification ------------------------------------------------------
    def test_exit_kind_meeting_ended_is_stored(self):
        adapter = self._adapter(in_meeting=[True, True], after=False, exit_kind="meeting_ended")
        bot = self._run(adapter)
        self.assertEqual(bot.end_reason, Bot.EndReason.MEETING_ENDED)
        self.assertEqual(adapter.exit_kind_calls, 1)

    def test_exit_kind_connection_lost_is_stored(self):
        adapter = self._adapter(in_meeting=[True, True], after=False, exit_kind="connection_lost")
        bot = self._run(adapter)
        self.assertEqual(bot.end_reason, Bot.EndReason.CONNECTION_LOST)

    def test_unknown_exit_kind_maps_to_connection_lost(self):
        for kind in ("", "something else", None):
            with self.subTest(kind=kind):
                adapter = self._adapter(in_meeting=[True, True], after=False, exit_kind=kind)
                bot = self._run(adapter, url=f"https://meet.google.com/unk-{kind or 'none'}-x")
                self.assertEqual(bot.end_reason, Bot.EndReason.CONNECTION_LOST)

    def test_listener_exit_uses_the_same_rule(self):
        adapter = self._adapter(in_meeting=[True, True, False, False], after=True,
                                exit_kind="meeting_ended")
        bot = self._run(adapter, listener=True, max_seconds=60)
        self.assertEqual(bot.role, Bot.Role.LISTENER)
        self.assertEqual(bot.end_reason, Bot.EndReason.MEETING_ENDED)

    # -- other end reasons -------------------------------------------------------------
    def test_deadline_gives_max_duration(self):
        adapter = self._adapter(after=True)
        bot = self._run(adapter, max_seconds=10)
        self.assertEqual(bot.end_reason, Bot.EndReason.MAX_DURATION)
        self.assertEqual(bot.state, Bot.State.ENDED)

    def test_never_admitted(self):
        adapter = self._adapter(after=False)
        bot = self._run(adapter, max_seconds=10)
        self.assertEqual(bot.end_reason, Bot.EndReason.NEVER_ADMITTED)
        self.assertEqual(adapter.exit_kind_calls, 0)

    def test_keyboard_interrupt_gives_stopped(self):
        adapter = self._adapter(after=True, read_raises=KeyboardInterrupt())
        try:
            bot = self._run(adapter)
        except KeyboardInterrupt:   # run() may re-raise after cleanup; the row is what counts
            bot = Bot.objects.get(name="Exit Bot")
        self.assertEqual(bot.end_reason, Bot.EndReason.STOPPED)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(adapter.left)

    def test_exception_gives_error(self):
        adapter = self._adapter(after=True, read_raises=RuntimeError("caption DOM vanished"))
        with self.assertRaises(RuntimeError):
            self._run(adapter)
        bot = Bot.objects.get(name="Exit Bot")
        self.assertEqual(bot.end_reason, Bot.EndReason.ERROR)
        self.assertEqual(bot.state, Bot.State.FAILED)

    # -- _finish writes the end reason after the caption flush --------------------------
    def test_end_reason_is_written_by_finish_after_caption_flush(self):
        adapter = self._adapter(in_meeting=[True, True, True, False, False], after=False,
                                caption_script=["Hello", "Hello everyone"])
        seen: dict[str, str] = {}
        original_flush = BotController._save_final_captions
        original_finish = BotController._finish

        def flush(controller):
            seen["at_flush"] = Bot.objects.get(pk=controller.bot.pk).end_reason
            original_flush(controller)

        def finish(controller):
            seen["before_finish"] = Bot.objects.get(pk=controller.bot.pk).end_reason
            original_finish(controller)
            seen["after_finish"] = Bot.objects.get(pk=controller.bot.pk).end_reason

        with mock.patch.object(BotController, "_save_final_captions", flush), \
                mock.patch.object(BotController, "_finish", finish):
            bot = self._run(adapter)

        self.assertEqual(seen["at_flush"], "")
        self.assertEqual(seen["before_finish"], "")
        self.assertEqual(seen["after_finish"], Bot.EndReason.MEETING_ENDED)
        self.assertEqual(bot.end_reason, Bot.EndReason.MEETING_ENDED)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])

    # -- heartbeats during long waits (design §2.3 fix 1) -------------------------------
    def test_long_unmute_and_caption_waits_keep_the_heartbeat_fresh(self):
        # Each wait takes 20 virtual seconds; without tick() the heartbeat would go 20 s stale.
        adapter = self._adapter(in_meeting=[True, True, False, False], after=False,
                                wait_seconds=20)
        bot = self._run(adapter, max_seconds=120)

        self.assertTrue(adapter.captions_enabled)
        self.assertLessEqual(adapter.max_heartbeat_gap_during_waits, 5.0)
        self.assertEqual(bot.end_reason, Bot.EndReason.MEETING_ENDED)


class RunBotSigtermTests(TestCase):
    """run_bot turns SIGTERM into KeyboardInterrupt, so it ends with `stopped` (design §2.6)."""

    def test_sigterm_handler_raises_keyboard_interrupt(self):
        import signal

        from bots.management.commands import run_bot

        original = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, original)
        run_bot.install_sigterm_handler()

        handler = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(KeyboardInterrupt):
            handler(signal.SIGTERM, None)


# ---- leave-when-alone (spec task 1.7; Req 1.5, 1.8, 1.9, 5.1) ------------------------------
#
# Expected API (design §2.3):
#   adapter.read_people() -> PeopleReading | None, read every 15 s by transcribers and every
#       30 s by listeners. A missing method, an exception or None is an unknown reading and
#       never makes the bot leave (Req 1.9).
#   Bot names of the occurrence and is_bot participants are not humans.
#   No human for LEAVE_WHEN_ALONE_SECONDS after humans were seen (or none within
#   LEAVE_WHEN_ALONE_INITIAL_SECONDS) -> end reason `alone`.

from django.test import override_settings  # noqa: E402

from bots.google_meet.google_meet_adapter import PeopleReading  # noqa: E402


class PeopleScriptAdapter(ExitScriptAdapter):
    """ExitScriptAdapter whose read_people() is scripted per call and logs the call times.

    `people` items are a tuple of names (a panel reading), None (unknown) or an exception
    (raised). Once exhausted, `people_after` is used.
    """

    def __init__(self, clock, people=(), people_after=None, **kwargs):
        super().__init__(clock, **kwargs)
        self._people = list(people)
        self._people_after = people_after
        self.people_reads: list[float] = []

    def read_people(self):
        self.people_reads.append(self.clock.now)
        value = self._people.pop(0) if self._people else self._people_after
        if isinstance(value, BaseException):
            raise value
        return None if value is None else PeopleReading(names=tuple(value), source="panel")


@override_settings(LEAVE_WHEN_ALONE_SECONDS=120, LEAVE_WHEN_ALONE_INITIAL_SECONDS=900)
class LeaveWhenAloneTests(TestCase):
    """Run on the same virtual clock as BotExitHandlingTests (no real waiting)."""

    URL = "https://meet.google.com/aln-bbbb-ccc"

    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch(CTRL + "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, adapter, *, listener=False, max_seconds=3000, url=URL):
        if listener:
            admitted(elect_and_create_bot(url, "Transcriber"))
        bot = elect_and_create_bot(url, "Exit Bot")
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=1.0,
                      max_seconds=max_seconds, enable_media=False).run()
        bot.refresh_from_db()
        return bot

    def test_leaves_with_alone_after_the_humans_are_gone(self):
        # Two reads with Alice, then only this occurrence's bots (any case) remain.
        adapter = PeopleScriptAdapter(self.clock, people=[("Alice", "exit bot"),
                                                          ("Alice",)],
                                      people_after=("EXIT BOT", "Transcriber"),
                                      caption_script=["Hello", "Hello everyone"])
        bot = self._run(adapter, listener=True)

        self.assertEqual(bot.end_reason, Bot.EndReason.ALONE)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(adapter.left)
        alone_since = adapter.people_reads[2]
        left_at = adapter.people_reads[-1]
        self.assertGreaterEqual(left_at - alone_since, 120)
        self.assertLess(left_at - alone_since, 120 + 30 + 2)   # one listener read period

    def test_transcriber_leaves_alone_and_keeps_its_captions(self):
        adapter = PeopleScriptAdapter(self.clock, people=[("Alice",)], people_after=(),
                                      caption_script=["Hello", "Hello everyone"])
        bot = self._run(adapter)
        self.assertEqual(bot.end_reason, Bot.EndReason.ALONE)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])

    def test_is_bot_participants_are_not_humans(self):
        from bots.models import Participant

        bot = elect_and_create_bot(self.URL, "Exit Bot")
        Participant.objects.create(meeting=bot.meeting, uuid="Notes Agent",
                                   full_name="Notes Agent", is_bot=True)
        adapter = PeopleScriptAdapter(self.clock, people=[("Alice",)],
                                      people_after=("notes agent",))
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=1.0,
                      max_seconds=3000, enable_media=False).run()
        bot.refresh_from_db()
        self.assertEqual(bot.end_reason, Bot.EndReason.ALONE)

    def test_waits_the_initial_time_for_a_first_human(self):
        adapter = PeopleScriptAdapter(self.clock, people_after=())
        bot = self._run(adapter)
        self.assertEqual(bot.end_reason, Bot.EndReason.ALONE)
        first, last = adapter.people_reads[0], adapter.people_reads[-1]
        self.assertGreaterEqual(last - first, 900)
        self.assertLess(last - first, 900 + 15 + 2)

    def test_unknown_readings_never_leave(self):
        cases = (("unk-none-aaa", None), ("unk-errs-aaa", RuntimeError("panel DOM changed")))
        for code, people_after in cases:
            with self.subTest(people_after=repr(people_after)):
                adapter = PeopleScriptAdapter(self.clock, people=[("Alice",)],
                                              people_after=people_after,
                                              caption_script=["Hello", "Hello everyone"])
                bot = self._run(adapter, max_seconds=1500,
                                url=f"https://meet.google.com/{code}")
                self.assertEqual(bot.end_reason, Bot.EndReason.MAX_DURATION)
                # Failed reads never break caption saving.
                self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                                 ["Hello everyone"])

    def test_adapter_without_read_people_never_leaves(self):
        adapter = ExitScriptAdapter(self.clock)   # no read_people at all
        bot = self._run(adapter, max_seconds=1500)
        self.assertEqual(bot.end_reason, Bot.EndReason.MAX_DURATION)

    @override_settings(LEAVE_WHEN_ALONE_SECONDS=0)
    def test_zero_disables_leaving(self):
        adapter = PeopleScriptAdapter(self.clock, people=[("Alice",)], people_after=())
        bot = self._run(adapter, max_seconds=1500)
        self.assertEqual(bot.end_reason, Bot.EndReason.MAX_DURATION)

    def test_people_read_cadence_transcriber_15s_listener_30s(self):
        for listener, period in ((False, 15), (True, 30)):
            with self.subTest(listener=listener):
                adapter = PeopleScriptAdapter(self.clock, people_after=("Alice",))
                bot = self._run(adapter, listener=listener, max_seconds=300,
                                url=f"https://meet.google.com/cad-{period}-aaa")
                self.assertEqual(bot.role, Bot.Role.LISTENER if listener
                                 else Bot.Role.TRANSCRIBER)
                gaps = [b - a for a, b in zip(adapter.people_reads, adapter.people_reads[1:])]
                self.assertTrue(gaps)
                for gap in gaps:
                    self.assertGreaterEqual(gap, period)
                    self.assertLess(gap, period + 2)


def admitted(bot: Bot) -> Bot:
    """Mark a bot as inside the meeting: only an admitted transcriber keeps listeners idle."""
    from django.utils import timezone
    Bot.objects.filter(pk=bot.pk).update(admitted_at=timezone.now())
    bot.refresh_from_db()
    return bot
