"""LiveKit-only voice wiring in BotController and GoogleMeetAdapter (all media mocked).

Speaking bots (can_speak=True) bridge to the Cygnus agent; every other bot is
transcript-only with Chrome muted. No real Chrome, PulseAudio or LiveKit is used.

Shared fakes (ScriptedAdapter, FakeBridge, FakeTokenSource, FakeVoiceStatusWriter,
VoiceFakesMixin) are reused by test_cleanup_paths.py and test_talk_permission.py.
"""

from __future__ import annotations

import inspect
import os
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.google_meet.google_meet_adapter import GoogleMeetAdapter
from bots.models import Bot
from bots.test_bot_controller import FakeAdapter, skip_exit_recheck_pause

CTRL = "bots.bot_controller.bot_controller."
CTRL_LOGGER = "bots.bot_controller.bot_controller"
# A valid self-mode voice config (placeholders only). Recording is off here so these tests
# see only the voice path's sink; test_recordings.py covers the recording path.
VOICE_SETTINGS = dict(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.test",
                      LIVEKIT_API_KEY="k", LIVEKIT_API_SECRET="s" * 40,
                      RECORDING_ENABLED=False)
TERMINAL_VOICE_STATES = {"stopped", "gave_up", "unavailable"}


class ScriptedAdapter(FakeAdapter):
    """FakeAdapter with a scripted is_in_meeting() sequence and lifecycle hooks.

    `in_meeting` is consumed one value per call; once exhausted `after` is returned.
    `on_poll(result)` runs on every is_in_meeting() call (tests use it to observe or drive
    state while the bot is "in the meeting").
    """

    def __init__(self, events=None, in_meeting=(), after=False, caption_script=(),
                 captions_ok=True, join_error=None, read_error_after=None, on_poll=None):
        super().__init__(caption_script=list(caption_script))
        self.events = events if events is not None else []
        self._in_meeting_script = list(in_meeting)
        self._after = after
        self._captions_ok = captions_ok
        self._join_error = join_error
        self._read_error_after = read_error_after
        self._reads = 0
        self.on_poll = on_poll
        self.in_meeting_calls = 0
        self.enable_captions_calls = 0
        self.output_sink = None
        self.output_sink_at_start = "unset"

    def start(self):
        self.output_sink_at_start = self.output_sink
        self.events.append("chrome_start")
        super().start()

    def join(self, timeout=30):
        if self._join_error is not None:
            raise self._join_error
        super().join(timeout)

    def enable_captions(self, timeout=60, tick=None):
        self.enable_captions_calls += 1
        self.captions_enabled = True
        return self._captions_ok

    def is_in_meeting(self):
        self.in_meeting_calls += 1
        result = self._in_meeting_script.pop(0) if self._in_meeting_script else self._after
        self.events.append(f"in_meeting={result}")
        if self.on_poll is not None:
            self.on_poll(result)
        return result

    def read_captions(self):
        self._reads += 1
        if self._read_error_after is not None and self._reads > self._read_error_after:
            raise RuntimeError("caption DOM vanished")
        return super().read_captions()

    def leave(self):
        self.events.append("leave")
        super().leave()


class FakeTokenSource:
    """Counts credential fetches (one per bridge connect attempt)."""

    def __init__(self):
        self.fetches = 0

    async def fetch(self):
        self.fetches += 1
        return mock.Mock(url="wss://lk.test", token="tok", room="meet-x", identity="meetbot-x")


class FakeBridge:
    """Stands in for LiveKitBridge: records lifecycle into `events`, emits states via on_state."""

    def __init__(self, events, config, *, bot_object_id, capture_monitor, playback_sink,
                 token_source, on_state=None, start_error=None, stop_error=None,
                 stop_publishes=True):
        self.events = events
        self.config = config
        self.bot_object_id = bot_object_id
        self.capture_monitor = capture_monitor
        self.playback_sink = playback_sink
        self.token_source = token_source
        self.on_state = on_state
        self.start_error = start_error
        self.stop_error = stop_error
        self.stop_publishes = stop_publishes
        self.start_calls = 0
        self.stop_calls = 0

    def emit(self, state, error=""):
        if self.on_state is not None:
            self.on_state(state, error)

    def start(self):
        import asyncio

        self.start_calls += 1
        self.events.append("bridge_start")
        if self.start_error is not None:
            raise self.start_error
        self.emit("connecting")
        asyncio.run(self.token_source.fetch())
        self.emit("connected")

    def stop(self, timeout=15.0):
        self.stop_calls += 1
        self.events.append("bridge_stop")
        if self.stop_error is not None:
            raise self.stop_error
        if self.stop_publishes:
            self.emit("stopped")


class FakeVoiceStatusWriter:
    """Records Voice_Status publishes in memory (no DB thread). Same API as VoiceStatusWriter."""

    def __init__(self, bot_pk, bot_object_id):
        self.bot_pk = bot_pk
        self.bot_object_id = bot_object_id
        self.last_state = None
        self.published: list[tuple[str, str]] = []
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def publish(self, state, last_error=""):
        self.last_state = state
        self.published.append((state, last_error))

    def close(self, timeout=2.0):
        self.closed = True

    @property
    def states(self):
        return [state for state, _ in self.published]


class VoiceFakesMixin:
    """Patches the controller's bridge, token source and Voice_Status writer with fakes.

    Expects `self.events` (shared ordering ledger). Bridge behaviour is set through
    `self.bridge_options` before running the bot.
    """

    def install_voice_fakes(self):
        self.bridges: list[FakeBridge] = []
        self.writers: list[FakeVoiceStatusWriter] = []
        self.token_source = FakeTokenSource()
        self.bridge_options: dict = {}

        def make_bridge(config, **kwargs):
            bridge = FakeBridge(self.events, config, **kwargs, **self.bridge_options)
            self.bridges.append(bridge)
            return bridge

        def make_writer(bot_pk, bot_object_id):
            writer = FakeVoiceStatusWriter(bot_pk, bot_object_id)
            self.writers.append(writer)
            return writer

        self.token_source_for = mock.MagicMock(return_value=self.token_source)
        for name, target in (("LiveKitBridge", mock.MagicMock(side_effect=make_bridge)),
                             ("token_source_for", self.token_source_for),
                             ("VoiceStatusWriter", mock.MagicMock(side_effect=make_writer))):
            # create=True: VoiceStatusWriter is only imported by the rewritten controller
            # (task 6.3); until then the tests fail on behavior instead of erroring here.
            patcher = mock.patch(CTRL + name, target, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def writer(self) -> FakeVoiceStatusWriter | None:
        return self.writers[-1] if self.writers else None

    def voice_states(self) -> list[str]:
        return self.writer.states if self.writer else []

    def unavailable_reasons(self) -> list[str]:
        if self.writer is None:
            return []
        return [error for state, error in self.writer.published if state == "unavailable"]


@override_settings(**VOICE_SETTINGS)
class ControllerWiringBase(VoiceFakesMixin, TestCase):
    URL = "https://meet.google.com/lk"

    def setUp(self):
        self.events: list[str] = []
        skip_exit_recheck_pause(self)
        env = mock.patch.dict(os.environ, {})          # _start_virtual_mic sets PULSE_SOURCE
        env.start()
        self.addCleanup(env.stop)

        self.audio = mock.MagicMock()
        self.audio.create_mic.side_effect = lambda: self.events.append("vmic_create")
        self.audio.stop.side_effect = lambda: self.events.append("audio_stop")
        self.sink = mock.MagicMock()
        self.sink.create.side_effect = lambda: self.events.append("sink_create")
        self.sink.remove.side_effect = lambda: self.events.append("sink_remove")

        def make_audio(sink_name, ws_port, **_kwargs):
            self.audio.sink_name = sink_name
            self.audio.mic_source = f"{sink_name}_mic"
            self.audio.ws_port = ws_port
            return self.audio

        def make_sink(name):
            self.sink.name = name
            self.sink.monitor = f"{name}.monitor"
            return self.sink

        # RecordMix (speaking transcribers only): a fake that never touches pactl.
        self.mix = mock.MagicMock()
        self.mix.includes_bot_audio = False

        def make_mix(bot_object_id):
            self.mix.monitor = f"rec_mix_{bot_object_id}.monitor"
            self.mix.includes_bot_audio = False
            return self.mix

        def mix_create(capture_monitor, vmic_monitor):
            self.events.append("mix_create")
            self.mix.includes_bot_audio = True
            return self.mix.monitor

        self.mix.create.side_effect = mix_create
        self.mix.remove.side_effect = lambda: self.events.append("mix_remove")

        self.mocks = {}
        for name, target in (("AudioInjector", mock.MagicMock(side_effect=make_audio)),
                             ("find_free_ports", mock.MagicMock(return_value=[12345])),
                             ("NullSink", mock.MagicMock(side_effect=make_sink)),
                             ("RecordMix", mock.MagicMock(side_effect=make_mix))):
            patcher = mock.patch(CTRL + name, target)
            self.mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.install_voice_fakes()

    def make_bot(self, can_speak=True, name="Speaker") -> Bot:
        return elect_and_create_bot(self.URL, name, can_speak=can_speak)

    def run_bot(self, bot=None, can_speak=True, captions=("Hello", "Hello everyone"),
                in_meeting=None, **adapter_kwargs):
        bot = bot or self.make_bot(can_speak=can_speak)
        if in_meeting is None:
            in_meeting = [True] * (1 + len(captions))
        adapter = ScriptedAdapter(self.events, in_meeting=in_meeting,
                                  caption_script=list(captions), **adapter_kwargs)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=5, enable_media=True).run()
        bot.refresh_from_db()
        return bot, adapter

    def assert_captions_saved(self, bot):
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(list(bot.meeting.utterances.values_list("text", flat=True)),
                         ["Hello everyone"])


class SpeakingBotWiringTests(ControllerWiringBase):
    def test_vmic_and_capture_sink_exist_before_chrome_and_chrome_plays_into_sink(self):
        bot, adapter = self.run_bot()

        self.assert_captions_saved(bot)
        self.mocks["AudioInjector"].assert_called_once()
        self.assertEqual(self.mocks["AudioInjector"].call_args.kwargs["sink_name"],
                         f"vmic_{bot.object_id}")
        self.mocks["NullSink"].assert_called_once_with(f"meet_out_{bot.object_id}")
        self.assertEqual(adapter.output_sink_at_start, f"meet_out_{bot.object_id}")
        ev = self.events
        self.assertLess(ev.index("vmic_create"), ev.index("chrome_start"))
        self.assertLess(ev.index("sink_create"), ev.index("chrome_start"))

    def test_bridge_wired_to_capture_monitor_vmic_token_source_and_voice_status(self):
        bot, _ = self.run_bot()

        self.assertEqual(len(self.bridges), 1)
        bridge = self.bridges[0]
        self.assertEqual(bridge.bot_object_id, bot.object_id)
        self.assertEqual(bridge.capture_monitor, f"meet_out_{bot.object_id}.monitor")
        self.assertEqual(bridge.playback_sink, f"vmic_{bot.object_id}")
        self.assertIs(bridge.token_source, self.token_source)
        self.assertEqual(self.token_source_for.call_args.args[1], bot.object_id)
        self.assertEqual(bridge.on_state, self.writer.publish)
        self.assertEqual(self.voice_states(), ["connecting", "connected", "stopped"])

    def test_bridge_starts_once_after_first_admission(self):
        # Lobby for 3 polls, then admitted for 5 polls.
        bot, _ = self.run_bot(captions=["Hello", "Hello everyone"],
                              in_meeting=[False, False, False] + [True] * 5)

        self.assert_captions_saved(bot)
        self.assertEqual(len(self.bridges), 1)
        self.assertEqual(self.bridges[0].start_calls, 1)
        ev = self.events
        self.assertEqual(ev.count("bridge_start"), 1)
        self.assertLess(ev.index("in_meeting=True"), ev.index("bridge_start"))
        lobby_polls = [i for i, e in enumerate(ev) if e == "in_meeting=False"][:3]
        self.assertTrue(all(i < ev.index("bridge_start") for i in lobby_polls))
        self.assertEqual(self.token_source.fetches, 1)

    def test_speaking_listener_also_bridges(self):
        elect_and_create_bot(self.URL, "Recorder")                    # the transcriber
        speaker = _speaking_listener(self.make_bot(can_speak=True))
        self.assertEqual(speaker.role, Bot.Role.LISTENER)
        bot, _ = self.run_bot(bot=speaker, captions=(), in_meeting=[True, True])

        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(len(self.bridges), 1)
        self.assertEqual(bot.meeting.utterances.count(), 0)

    def test_never_admitted_makes_no_token_fetch_and_no_connecting(self):
        bot = self.make_bot()
        adapter = ScriptedAdapter(self.events, after=False)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.01,
                      max_seconds=0.2, enable_media=True).run()

        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.token_source_for.assert_not_called()
        self.assertEqual(self.token_source.fetches, 0)
        self.assertEqual(self.bridges, [])
        self.assertNotIn("connecting", self.voice_states())
        self.assertNotIn("connected", self.voice_states())


class NonSpeakingBotWiringTests(ControllerWiringBase):
    def test_no_capture_sink_no_bridge_and_chrome_stays_muted(self):
        bot, adapter = self.run_bot(can_speak=False)

        self.assert_captions_saved(bot)
        self.mocks["AudioInjector"].assert_called_once()   # Talk_In still has a vmic
        self.mocks["NullSink"].assert_not_called()
        self.assertEqual(self.bridges, [])
        self.token_source_for.assert_not_called()
        self.assertIsNone(adapter.output_sink_at_start)
        self.assertEqual(self.voice_states(), [])


class VoiceUnavailableTests(ControllerWiringBase):
    def assert_transcript_only(self, bot, adapter, reason_part):
        self.assert_captions_saved(bot)
        self.assertEqual(self.bridges, [])
        self.token_source_for.assert_not_called()
        self.assertIsNone(adapter.output_sink_at_start)
        reasons = self.unavailable_reasons()
        self.assertTrue(reasons, self.writer.published if self.writer else "no writer")
        self.assertTrue(any(reason_part in r for r in reasons), reasons)
        self.assertIn(self.writer.last_state, TERMINAL_VOICE_STATES)

    def test_capture_sink_failure_publishes_unavailable_naming_sink(self):
        self.sink.create.side_effect = RuntimeError("pactl failed")
        bot = self.make_bot()
        bot, adapter = self.run_bot(bot=bot)
        self.assert_transcript_only(bot, adapter, f"meet_out_{bot.object_id}")

    def test_vmic_failure_publishes_unavailable_naming_vmic(self):
        self.audio.create_mic.side_effect = RuntimeError("pactl failed")
        bot = self.make_bot()
        bot, adapter = self.run_bot(bot=bot)
        self.assert_transcript_only(bot, adapter, f"vmic_{bot.object_id}")
        self.mocks["NullSink"].assert_not_called()

    def test_config_drift_publishes_unavailable_naming_settings(self):
        bot = self.make_bot()          # created while the config was valid
        with override_settings(LIVEKIT_URL="", LIVEKIT_API_SECRET=""):
            bot, adapter = self.run_bot(bot=bot)
        self.assert_transcript_only(bot, adapter, "LIVEKIT_URL")
        self.assertTrue(any("LIVEKIT_API_SECRET" in r for r in self.unavailable_reasons()))
        self.assertFalse(any("s" * 40 in r for r in self.unavailable_reasons()))
        self.mocks["NullSink"].assert_not_called()


class BridgeFailureTests(ControllerWiringBase):
    def test_bridge_start_exception_logs_error_keeps_joined_and_saves_captions(self):
        self.bridge_options = {"start_error": RuntimeError("boom")}
        bot = self.make_bot()
        states_seen: list[str] = []

        def observe(result):
            if result and self.bridges:
                states_seen.append(Bot.objects.get(pk=bot.pk).state)

        with self.assertLogs(CTRL_LOGGER, level="ERROR") as logs:
            bot, _ = self.run_bot(bot=bot, on_poll=observe)

        self.assert_captions_saved(bot)
        self.assertTrue(states_seen)
        self.assertEqual(set(states_seen), {Bot.State.JOINED})
        errors = [r for r in logs.records if r.levelname == "ERROR"]
        self.assertTrue(any(
            bot.object_id in r.getMessage()
            and ("RuntimeError" in r.getMessage()
                 or (r.exc_info and r.exc_info[0] is RuntimeError))
            for r in errors), [r.getMessage() for r in errors])
        self.assertIn(self.writer.last_state, TERMINAL_VOICE_STATES)


class CaptionsUnavailableTests(ControllerWiringBase):
    def test_enable_captions_false_logs_one_error_saves_nothing_and_keeps_heartbeat(self):
        bot = self.make_bot(can_speak=False)
        heartbeats = []

        def observe(result):
            heartbeats.append(Bot.objects.get(pk=bot.pk).last_heartbeat)

        polls = [True] * 6
        adapter = ScriptedAdapter(self.events, in_meeting=polls, captions_ok=False,
                                  caption_script=["Hello", "Hello everyone"], on_poll=observe)
        with self.assertLogs(CTRL_LOGGER, level="ERROR") as logs:
            BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.005,
                          max_seconds=5, enable_media=True).run()

        bot.refresh_from_db()
        errors = [r.getMessage() for r in logs.records if r.levelname == "ERROR"]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(bot.object_id, errors[0])
        self.assertEqual(adapter.enable_captions_calls, 1)
        self.assertEqual(bot.meeting.utterances.count(), 0)
        # Stayed until is_in_meeting() went False twice in a row (2-miss exit rule),
        # refreshing the heartbeat every poll.
        self.assertEqual(adapter.in_meeting_calls, len(polls) + 2)
        self.assertTrue(adapter.left)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(heartbeats, sorted(heartbeats))
        self.assertGreaterEqual(len(set(heartbeats)), len(polls) - 1)


class AdapterAudioOutputTests(SimpleTestCase):
    def _start(self, output_sink):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot", use_virtual_display=False)
        adapter.output_sink = output_sink
        with mock.patch("bots.google_meet.google_meet_adapter.webdriver.Chrome") as chrome, \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PULSE_SINK", None)
            adapter.start()
            args = chrome.call_args.kwargs["options"].arguments
            return args, os.environ.get("PULSE_SINK")

    def test_output_sink_unmutes_chrome_and_sets_pulse_sink(self):
        args, pulse_sink = self._start("meet_out_bot_1")
        self.assertNotIn("--mute-audio", args)
        self.assertEqual(pulse_sink, "meet_out_bot_1")

    def test_without_output_sink_chrome_stays_muted(self):
        args, pulse_sink = self._start(None)
        self.assertIn("--mute-audio", args)
        self.assertIsNone(pulse_sink)

    def test_start_has_only_the_two_audio_branches(self):
        # Req 2.10 / 5.2 / 5.3: no STT branch routing Chrome into a meeting_audio_* sink.
        source = inspect.getsource(GoogleMeetAdapter.start)
        self.assertNotIn("STT_PROVIDER", source)
        self.assertNotIn("meeting_audio_", source)


def _speaking_listener(bot: Bot) -> Bot:
    """A later join is always silent, so a speaking listener (a speaker that lost the
    transcriber role) is made by setting the flag on the row directly."""
    Bot.objects.filter(pk=bot.pk).update(can_speak=True)
    bot.refresh_from_db()
    return bot
