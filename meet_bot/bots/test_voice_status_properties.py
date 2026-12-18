"""Property 9: Voice_Status stays bounded and ends terminal (Req 6.8, 6.14).

Seeded with stdlib ``random.Random(seed)`` and ``subTest`` (no hypothesis):

1. Error strings of 0-5000 chars (with secrets/token sprinkled in) through the REAL
   ``LiveKitBridge._emit``: the emitted ``last_error`` is at most 500 chars and is a
   prefix of the redacted input.
2. The same through the REAL ``VoiceStatusWriter`` into ``Bot.settings["voice"]`` and the
   bot API ``voice`` field.
3. Every BotController exit path ends with a terminal Voice_Status (stopped / gave_up /
   unavailable), in the writer, in the DB and in the API, including a bridge that never
   publishes ``stopped``.

Chrome, PulseAudio and LiveKit are fakes (shared with test_livekit_wiring.py); the
Voice_Status writer is the real one, so these are TransactionTestCases (its thread needs
committed rows).
"""

from __future__ import annotations

import os
import random
import string
from unittest import mock

from django.test import SimpleTestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.bot_controller.voice_status import VoiceStatusWriter
from bots.livekit_bridge import bridge as bridge_module
from bots.livekit_bridge.bridge import MAX_ERROR_CHARS, redact
from bots.livekit_bridge.config import BridgeConfig
from bots.models import Bot
from bots.test_auth_helpers import authenticate
from bots.test_bot_controller import skip_exit_recheck_pause
from bots.test_livekit_wiring import (
    CTRL, TERMINAL_VOICE_STATES, VOICE_SETTINGS, FakeBridge, FakeTokenSource, ScriptedAdapter,
)

BRIDGE_STATES = ("connecting", "connected", "reconnecting", "gave_up", "stopped")
# Mixed alphabet: ASCII, whitespace/newlines and multi-byte characters.
ALPHABET = string.ascii_letters + string.digits + string.punctuation + " \n\té漢😀"
# Boundary lengths are always covered; the rest are random in 0..5000.
BOUNDARY_LENGTHS = (0, 1, MAX_ERROR_CHARS - 1, MAX_ERROR_CHARS, MAX_ERROR_CHARS + 1, 5000)


def random_secret(rng: random.Random) -> str:
    return "".join(rng.choices(string.ascii_letters + string.digits, k=rng.randint(16, 60)))


def random_error(rng: random.Random, length: int, secrets: tuple[str, ...]) -> str:
    """A string of about `length` chars with 0-4 secrets inserted at random positions."""
    chars = rng.choices(ALPHABET, k=length)
    for _ in range(rng.randint(0, 4)):
        if not secrets:
            break
        chars.insert(rng.randint(0, len(chars)), rng.choice(secrets))
    return "".join(chars)


def error_lengths(rng: random.Random, seed: int) -> int:
    return BOUNDARY_LENGTHS[seed] if seed < len(BOUNDARY_LENGTHS) else rng.randint(0, 5000)


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, str]] = []

    def __call__(self, state: str, error: str) -> None:
        self.events.append((state, error))


def make_bridge(rng: random.Random, on_state) -> tuple[bridge_module.LiveKitBridge, tuple[str, ...]]:
    """A real LiveKitBridge (never started) with random secrets and a current token."""
    api_secret, cygnus_key, token = (random_secret(rng) for _ in range(3))
    config = BridgeConfig(token_mode="self", url="wss://lk.test", api_key="k",
                          api_secret=api_secret, cygnus_api_key=cygnus_key)
    bridge = bridge_module.LiveKitBridge(config, bot_object_id="bot_prop9",
                                         capture_monitor="meet_out_bot_prop9.monitor",
                                         playback_sink="vmic_bot_prop9",
                                         token_source=None, on_state=on_state)
    bridge._current_token = token
    return bridge, (api_secret, cygnus_key, token)


class EmitBoundsPropertyTests(SimpleTestCase):
    """**Validates: Requirements 6.8**"""

    SEEDS = range(200)

    def test_emitted_last_error_is_bounded_redacted_prefix(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                recorder = Recorder()
                bridge, secrets = make_bridge(rng, recorder)
                raw = random_error(rng, error_lengths(rng, seed), secrets)
                state = rng.choice(BRIDGE_STATES)

                bridge._emit(state, raw)

                self.assertEqual(len(recorder.events), 1)
                emitted_state, emitted = recorder.events[0]
                redacted = redact(raw, secrets)
                self.assertEqual(emitted_state, state)
                self.assertLessEqual(len(emitted), MAX_ERROR_CHARS)
                self.assertTrue(redacted.startswith(emitted))
                self.assertEqual(len(emitted), min(len(redacted), MAX_ERROR_CHARS))


class WriterBoundsPropertyTests(TransactionTestCase):
    """_emit -> real VoiceStatusWriter -> Bot.settings['voice'] -> API (Req 6.8)."""

    SEEDS = range(40)

    def setUp(self):
        self.api = APIClient()
        authenticate(self.api)

    def test_stored_and_api_last_error_stay_bounded(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                bot = elect_and_create_bot(f"https://meet.google.com/p9-w{seed}", "Speaker",
                                           can_speak=True)
                writer = VoiceStatusWriter(bot.pk, bot.object_id)
                writer.start()
                bridge, secrets = make_bridge(rng, writer.publish)
                expected = None
                for _ in range(rng.randint(1, 4)):
                    raw = random_error(rng, error_lengths(rng, seed), secrets)
                    state = rng.choice(BRIDGE_STATES)
                    bridge._emit(state, raw)
                    expected = (state, redact(raw, secrets)[:MAX_ERROR_CHARS])
                writer.close(timeout=5.0)

                voice = Bot.objects.get(pk=bot.pk).settings["voice"]
                self.assertEqual((voice["state"], voice["last_error"]), expected)
                self.assertLessEqual(len(voice["last_error"]), MAX_ERROR_CHARS)

                body = self.api.get(f"/api/bots/{bot.object_id}/").json()
                self.assertEqual(body["voice"]["state"], expected[0])
                self.assertEqual(body["voice"]["last_error"], expected[1])
                self.assertLessEqual(len(body["voice"]["last_error"]), MAX_ERROR_CHARS)


# ---- controller exit paths ------------------------------------------------------------
EXIT_PATHS = (
    "normal", "never_admitted", "join_exception", "caption_loop_exception", "max_seconds",
    "bridge_start_failure", "bridge_gave_up", "bridge_never_stops", "sink_failure",
)


class RecordingVoiceStatusWriter(VoiceStatusWriter):
    """The real writer, also remembering every publish (state, last_error) in order.

    Its thread is started only in close(), so the real DB writes happen after the
    controller's own writes instead of concurrently. The shared-cache in-memory SQLite
    test DB raises "table is locked" at once on concurrent writers (no busy timeout),
    which would be a test-DB artifact, not the behaviour under test.
    """

    instances: list["RecordingVoiceStatusWriter"] = []

    def __init__(self, bot_pk: int, bot_object_id: str) -> None:
        super().__init__(bot_pk, bot_object_id)
        self.published: list[tuple[str, str]] = []
        self.started = False
        self.closed = False
        RecordingVoiceStatusWriter.instances.append(self)

    def start(self) -> None:
        self.started = True                 # thread deferred to close(), see docstring

    def publish(self, state: str, last_error: str = "") -> None:
        self.published.append((state, last_error))
        super().publish(state, last_error)

    def close(self, timeout: float = 2.0) -> None:
        self.closed = True
        if self.started:
            super().start()
        super().close(timeout=5.0)


@override_settings(**VOICE_SETTINGS)
class ExitPathTerminalPropertyTests(TransactionTestCase):
    """**Validates: Requirements 6.14**"""

    SEEDS = range(45)          # 5 runs per exit path

    def setUp(self):
        self.api = APIClient()
        authenticate(self.api)
        env = mock.patch.dict(os.environ, {})            # _start_virtual_mic sets PULSE_SOURCE
        env.start()
        self.addCleanup(env.stop)
        skip_exit_recheck_pause(self)

        self.events: list[str] = []
        self.bridges: list[FakeBridge] = []
        self.bridge_options: dict = {}
        self.audio = mock.MagicMock()
        self.sink = mock.MagicMock()

        def make_audio(sink_name, ws_port, **_kwargs):
            self.audio.sink_name = sink_name
            self.audio.mic_source = f"{sink_name}_mic"
            self.audio.ws_port = ws_port
            return self.audio

        def make_sink(name):
            self.sink.name = name
            self.sink.monitor = f"{name}.monitor"
            return self.sink

        def make_bridge(config, **kwargs):
            bridge = FakeBridge(self.events, config, **kwargs, **self.bridge_options)
            self.bridges.append(bridge)
            return bridge

        RecordingVoiceStatusWriter.instances = []
        for name, target in (
                ("AudioInjector", mock.MagicMock(side_effect=make_audio)),
                ("find_free_ports", mock.MagicMock(return_value=[12345])),
                ("NullSink", mock.MagicMock(side_effect=make_sink)),
                ("LiveKitBridge", mock.MagicMock(side_effect=make_bridge)),
                ("token_source_for", mock.MagicMock(return_value=FakeTokenSource())),
                ("VoiceStatusWriter", RecordingVoiceStatusWriter)):
            patcher = mock.patch(CTRL + name, target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _scenario(self, path: str, rng: random.Random) -> tuple[dict, dict, str]:
        """Returns (adapter kwargs, controller kwargs, expected final voice state)."""
        self.events.clear()
        self.bridges.clear()
        self.sink.create.side_effect = None
        stop_publishes = rng.random() < 0.5
        self.bridge_options = {"stop_publishes": stop_publishes}
        polls = rng.randint(1, 5)
        captions = rng.choice([(), ("Hello",), ("Hello", "Hello everyone")])
        adapter = {"in_meeting": [True] * polls, "caption_script": captions}
        controller = {"max_seconds": 5.0, "poll_seconds": 0.0}
        # A bridge that started but never published stopped -> controller writes stopped.
        expected = "stopped"
        if path == "never_admitted":
            adapter = {"after": False}
            controller = {"max_seconds": 0.05, "poll_seconds": 0.01}
        elif path == "join_exception":
            adapter = {"join_error": RuntimeError("join button missing")}
        elif path == "caption_loop_exception":
            adapter = {"after": True, "caption_script": ("Hello there",),
                       "read_error_after": rng.randint(0, 2)}
        elif path == "max_seconds":
            adapter = {"after": True, "caption_script": captions}
            controller = {"max_seconds": 0.05, "poll_seconds": 0.01}
        elif path == "bridge_start_failure":
            self.bridge_options = {"start_error": RuntimeError("boom"),
                                   "stop_publishes": stop_publishes}
        elif path == "bridge_gave_up":
            def give_up(in_meeting):
                if in_meeting and self.bridges:
                    self.bridges[-1].emit("gave_up", "gave up after 5 reconnect attempts")
            # >= 2 admitted polls: the bridge starts after the first one.
            adapter["in_meeting"] = [True] * max(polls, 2)
            adapter["on_poll"] = give_up
            expected = "stopped" if stop_publishes else "gave_up"
        elif path == "bridge_never_stops":
            self.bridge_options = {"stop_publishes": False}
        elif path == "sink_failure":
            self.sink.create.side_effect = RuntimeError("pactl failed")
            expected = "unavailable"
        return adapter, controller, expected

    def test_every_exit_path_ends_with_terminal_voice_status(self):
        for seed in self.SEEDS:
            path = EXIT_PATHS[seed % len(EXIT_PATHS)]
            with self.subTest(seed=seed, path=path):
                rng = random.Random(seed)
                adapter_kwargs, controller_kwargs, expected = self._scenario(path, rng)
                bot = elect_and_create_bot(f"https://meet.google.com/p9-x{seed}", "Speaker",
                                           can_speak=True)
                adapter = ScriptedAdapter(self.events, **adapter_kwargs)
                controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                           enable_media=True, **controller_kwargs)
                # assertLogs only captures the expected tracebacks/warnings (keeps output quiet).
                with self.assertLogs("bots", level="INFO"):
                    if path in ("join_exception", "caption_loop_exception"):
                        with self.assertRaises(RuntimeError):
                            controller.run()
                    else:
                        controller.run()

                writer = RecordingVoiceStatusWriter.instances[-1]
                self.assertEqual(writer.bot_pk, bot.pk)
                self.assertTrue(writer.closed)
                self.assertIn(writer.last_state, TERMINAL_VOICE_STATES, writer.published)
                self.assertEqual(writer.last_state, expected, writer.published)
                self.assertTrue(all(len(e) <= MAX_ERROR_CHARS for _, e in writer.published))

                bot.refresh_from_db()
                self.assertIn(bot.state, (Bot.State.ENDED, Bot.State.FAILED))
                voice = bot.settings["voice"]
                self.assertEqual((voice["state"], voice["last_error"]), writer.published[-1])
                body = self.api.get(f"/api/bots/{bot.object_id}/").json()
                self.assertEqual(body["voice"]["state"], expected)
