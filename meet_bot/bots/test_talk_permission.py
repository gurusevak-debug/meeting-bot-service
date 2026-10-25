import time

from django.test import TestCase, override_settings
from websockets.sync.client import connect as ws_connect
from bots.models import Bot, Meeting
from bots.serializers import JoinRequestSerializer
from unittest import mock
from rest_framework.test import APITestCase
from bots.bot_controller.bot_controller import elect_and_create_bot, BotController
from bots.test_cleanup_paths import PulseLedgerMixin
from bots.test_livekit_wiring import VOICE_SETTINGS, ScriptedAdapter
from bots.test_auth_helpers import authenticate


class CanSpeakFieldTests(TestCase):
    def test_can_speak_defaults_to_false(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        bot = Bot.objects.create(meeting=m, role=Bot.Role.TRANSCRIBER)
        self.assertFalse(bot.can_speak)

class JoinSerializerCanSpeakTests(TestCase):
    def test_defaults_to_false_when_omitted(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertFalse(s.validated_data["can_speak"])

    def test_accepts_true_when_sent(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc",
                                        "can_speak": True})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertTrue(s.validated_data["can_speak"])

class ElectStoresCanSpeakTests(TestCase):
    def test_elect_defaults_false_and_can_set_true(self):
        default_bot = elect_and_create_bot("https://meet.google.com/aaa", "B1")
        self.assertFalse(default_bot.can_speak)
        speaking_bot = elect_and_create_bot("https://meet.google.com/bbb", "B2", can_speak=True)
        self.assertTrue(speaking_bot.can_speak)


class JoinViewCanSpeakTests(APITestCase):
    def setUp(self):
        authenticate(self.client)

    # A speaking bot needs valid voice config (Req 4.5); pin it so .env never leaks in.
    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="wss://livekit.example.test",
                       LIVEKIT_API_KEY="test-key", LIVEKIT_API_SECRET="test-secret-value",
                       LIVEKIT_PLAYBACK_LATENCY_MS=100)
    @mock.patch("bots.views.spawn_bot_process")
    def test_join_persists_can_speak_true(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ccc", "can_speak": True},
                             format="json")
        self.assertEqual(r.status_code, 201)
        self.assertTrue(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_defaults_can_speak_false(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ddd"}, format="json")
        self.assertFalse(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)

@override_settings(**VOICE_SETTINGS)
class VoiceBridgeGateTests(PulseLedgerMixin, TestCase):
    """can_speak decides whether the LiveKit bridge runs (Req 1.5, 1.6, 5.3, 6.1)."""

    def setUp(self):
        self.install_pulse_fakes()

    def _run(self, bot, **adapter_kwargs):
        adapter = ScriptedAdapter(self.events, **adapter_kwargs)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=5).run()
        bot.refresh_from_db()
        return adapter

    def test_transcript_only_bot_never_starts_bridge(self):
        bot = elect_and_create_bot("https://meet.google.com/e1", "Quiet", can_speak=False)
        adapter = self._run(bot, in_meeting=[True, True])
        self.assertEqual(self.bridges, [])
        self.token_source_for.assert_not_called()
        self.assertIsNone(adapter.output_sink_at_start)
        self.assertEqual(bot.state, Bot.State.ENDED)

    def test_speaking_bot_starts_bridge_once_into_its_vmic(self):
        bot = elect_and_create_bot("https://meet.google.com/e2", "Talker", can_speak=True)
        self._run(bot, in_meeting=[True] * 4)
        self.assertEqual(len(self.bridges), 1)
        self.assertEqual(self.bridges[0].start_calls, 1)
        self.assertEqual(self.bridges[0].playback_sink, f"vmic_{bot.object_id}")
        self.assertEqual(self.pactl.unexpected, [])        # no generated audio played
        self.assertEqual(bot.state, Bot.State.ENDED)


@override_settings(**VOICE_SETTINGS)
class TalkInDuringBridgeStatesTests(PulseLedgerMixin, TestCase):
    """Talk_In keeps writing browser-mic audio into vmic_<id> whatever the bridge does (Req 5.8).

    Uses the real AudioInjector websocket server on localhost; only pacat is faked.
    """

    fake_websocket_server = False
    BRIDGE_STATES = ["connecting", "connected", "reconnecting", "gave_up", "stopped"]

    def setUp(self):
        self.install_pulse_fakes()

    def _wait_for_bytes(self, pacat, expected: bytes, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if bytes(pacat.written).endswith(expected):
                return True
            time.sleep(0.01)
        return False

    def test_talk_in_reaches_vmic_in_every_bridge_state(self):
        bot = elect_and_create_bot("https://meet.google.com/e3", "Talker", can_speak=True)
        delivered: dict[str, bool] = {}

        def drive(result):
            if not result or not self.bridges or delivered:
                return
            ws_port = Bot.objects.get(pk=bot.pk).settings["talk"]["ws_port"]
            (pacat,) = self.pacats_for(f"vmic_{bot.object_id}")
            for n, state in enumerate(self.BRIDGE_STATES):
                self.bridges[0].emit(state)
                chunk = bytes([n + 1]) * 320
                with ws_connect(f"ws://127.0.0.1:{ws_port}") as ws:
                    ws.send(chunk)
                    delivered[state] = self._wait_for_bytes(pacat, chunk)

        adapter = ScriptedAdapter(self.events, in_meeting=[True] * 3, on_poll=drive)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=5).run()

        self.assertEqual(delivered, {state: True for state in self.BRIDGE_STATES})
        # The driven states reach Voice_Status in order (stop() may append one more "stopped").
        states, n = self.voice_states(), len(self.BRIDGE_STATES)
        self.assertTrue(any(states[i:i + n] == self.BRIDGE_STATES
                            for i in range(len(states) - n + 1)), states)
