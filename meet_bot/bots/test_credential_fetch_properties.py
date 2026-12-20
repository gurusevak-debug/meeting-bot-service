"""Property 7: One credential fetch per connect attempt, none before admission
(Requirements 6.2, 6.3, 7.6).

Two seeded levels (stdlib random.Random(seed), fixed seeds, so every run is reproducible):

- Controller: random lobby lengths, then admission (or never admitted), then leaving. The
  bridge, token source and Voice_Status writer are fakes from test_livekit_wiring. While the
  bot is in the lobby nothing voice-related may happen; after admission a speaking bot starts
  the bridge exactly once.
- Bridge: random connect/disconnect scripts on the real LiveKitBridge with the fake LiveKit SDK
  from test_livekit_bridge. Every connect attempt fetches fresh credentials exactly once, and
  no token is ever reused. Backoff waits are patched to 0 s to keep the run fast.
"""

import random
from unittest import mock

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.livekit_bridge import bridge as bridge_module
from bots.livekit_bridge.token_source import TokenError
from bots.models import Bot
from bots.test_livekit_bridge import BridgeTestBase, CountingTokenSource, FakeRoom, _wait_until
from bots.test_livekit_wiring import CTRL_LOGGER, ControllerWiringBase, ScriptedAdapter

CONTROLLER_SEEDS = range(30)
BRIDGE_SEEDS = range(40)
MAX_RECONNECTS = 5

# Outcomes of one bridge connect attempt.
TOKEN_FAIL = "token_fail"        # the token source raises; no connect happens
CONNECT_FAIL = "connect_fail"    # credentials ok, room.connect raises
DROP = "drop"                    # connects, then the server disconnects it
HOLD = "hold"                    # connects and stays up until the test stops the bridge


class ControllerCredentialFetchPropertyTests(ControllerWiringBase):
    def _reset_fakes(self) -> None:
        self.events.clear()
        self.bridges.clear()
        self.writers.clear()
        self.token_source.fetches = 0
        self.token_source_for.reset_mock()

    def test_no_voice_contact_in_lobby_and_one_bridge_start_after_admission(self):
        """**Validates: Requirements 6.2, 6.3, 7.6**"""
        for seed in CONTROLLER_SEEDS:
            rng = random.Random(seed)
            lobby = rng.randint(0, 12)
            admitted = rng.random() < 0.7
            stay = rng.randint(1, 6) if admitted else 0
            can_speak = rng.random() < 0.8
            listener = rng.random() < 0.4
            with self.subTest(seed=seed, lobby=lobby, admitted=admitted, stay=stay,
                              can_speak=can_speak, listener=listener):
                self._reset_fakes()
                self._run_one(seed, lobby, admitted, stay, can_speak, listener)

    def _run_one(self, seed: int, lobby: int, admitted: bool, stay: int, can_speak: bool,
                 listener: bool) -> None:
        url = f"{self.URL}-{seed}"                 # a fresh meeting per run: clean election
        if listener:
            elect_and_create_bot(url, "Recorder")  # the transcriber; ours becomes a listener
        bot = elect_and_create_bot(url, "Speaker", can_speak=can_speak)
        if listener and can_speak:
            # Later joins are silent; make the speaking listener on the row directly.
            Bot.objects.filter(pk=bot.pk).update(can_speak=True)
            bot.refresh_from_db()
        self.assertEqual(bot.role, Bot.Role.LISTENER if listener else Bot.Role.TRANSCRIBER)

        lobby_violations: list[str] = []
        seen_admission = []

        def on_poll(result: bool) -> None:
            # Checked on every lobby poll and on the admitting poll itself (the bridge
            # starts only after is_in_meeting() has returned True).
            if seen_admission:
                return
            if result:
                seen_admission.append(True)
            if self.token_source_for.called or self.token_source.fetches or self.bridges \
                    or "connecting" in self.voice_states():
                lobby_violations.append(f"poll {len(self.events)}: {self.events[-3:]}")

        script = [False] * lobby + [True] * stay
        adapter = ScriptedAdapter(self.events, in_meeting=script, after=False, on_poll=on_poll)
        # Admitted runs end when is_in_meeting() turns False; never-admitted runs end at the
        # (short) deadline while still in the lobby.
        controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                   poll_seconds=0.0 if admitted else 0.002,
                                   max_seconds=5 if admitted else 0.05, enable_media=True)
        if admitted:
            controller.run()
        else:
            with self.assertLogs(CTRL_LOGGER, level="WARNING") as logs:
                controller.run()
            self.assertTrue(any("never admitted" in m for m in logs.output), logs.output)

        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(lobby_violations, [])
        self.assertGreaterEqual(adapter.in_meeting_calls, lobby + (1 if admitted else 0))
        states = self.voice_states()
        if admitted and can_speak:
            self.assertEqual(len(self.bridges), 1)
            self.assertEqual(self.bridges[0].start_calls, 1)
            self.assertEqual(self.events.count("bridge_start"), 1)
            self.assertLess(self.events.index("in_meeting=True"),
                            self.events.index("bridge_start"))
            self.assertEqual(self.token_source_for.call_count, 1)
            self.assertEqual(self.token_source.fetches, 1)
            self.assertEqual(states.count("connecting"), 1)
        else:
            self.token_source_for.assert_not_called()
            self.assertEqual(self.token_source.fetches, 0)
            self.assertEqual(self.bridges, [])
            self.assertNotIn("connecting", states)
            self.assertNotIn("connected", states)


class RecordingRoom(FakeRoom):
    """FakeRoom that records the token of every connect attempt, failed ones included."""

    tokens: list[str] = []

    async def connect(self, url, token):
        RecordingRoom.tokens.append(token)
        await super().connect(url, token)


def random_bridge_script(rng: random.Random) -> list[str]:
    """Reached attempt outcomes. Every non-HOLD outcome is a failure (no session is stable), so
    either HOLD comes within the retry budget or the run gives up after 1 + 5 attempts."""
    failures = rng.choices([TOKEN_FAIL, CONNECT_FAIL, DROP], k=rng.randint(0, MAX_RECONNECTS))
    if rng.random() < 0.6:
        return failures + [HOLD]
    tail = rng.choices([TOKEN_FAIL, CONNECT_FAIL, DROP], k=MAX_RECONNECTS + 1 - len(failures))
    return failures + tail


class BridgeCredentialFetchPropertyTests(BridgeTestBase):
    def test_one_fresh_credential_fetch_per_connect_attempt(self):
        """**Validates: Requirements 6.2, 6.3, 7.6**"""
        for seed in BRIDGE_SEEDS:
            script = random_bridge_script(random.Random(seed))
            with self.subTest(seed=seed, script=script):
                self._run_one(script)

    def _run_one(self, script: list[str]) -> None:
        FakeRoom.instances = []
        FakeRoom.connect_attempts = 0
        FakeRoom.connect_script = [ConnectionError("down") if o == CONNECT_FAIL else None
                                   for o in script if o != TOKEN_FAIL]
        RecordingRoom.tokens = []
        tokens = CountingTokenSource(
            script=[TokenError("unreachable") if o == TOKEN_FAIL else None for o in script])
        gives_up = script[-1] != HOLD

        # assertLogs only keeps the bridge's (expected) warnings out of the test output.
        with mock.patch.object(bridge_module, "reconnect_delay", lambda *_args: 0.0), \
                mock.patch.object(bridge_module.rtc, "Room", RecordingRoom), \
                self.assertLogs("bots.livekit_bridge", level="DEBUG"):
            bridge = self.make_bridge(token_source=tokens, max_reconnects=MAX_RECONNECTS)
            self.assertEqual(tokens.calls, 0)      # constructing the bridge fetches nothing
            bridge.start()
            sessions = [o for o in script if o != TOKEN_FAIL]
            for index, outcome in enumerate(sessions, start=1):
                if outcome == DROP:
                    room = self.wait_published(index)
                    self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")
                elif outcome == HOLD:
                    self.wait_published(index)
            if gives_up:
                _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
            else:
                bridge.stop()
        self._check(bridge, script, tokens, gives_up)

    def _check(self, bridge, script: list[str], tokens: CountingTokenSource,
               gives_up: bool) -> None:
        self.assertFalse(bridge.is_alive)
        states = self.recorder.states
        attempts = len(script)
        # One fetch per attempt started, and one `connecting` per attempt.
        self.assertEqual(tokens.calls, attempts, states)
        self.assertEqual(states.count("connecting"), attempts, states)
        # Every `connecting` is followed by that attempt's fetch: no fetch without one.
        self.assertEqual(states.count("reconnecting") + 1, attempts, states)
        # A connect happens only with credentials, each from its own fetch, never reused.
        with_creds = [o for o in script if o != TOKEN_FAIL]
        self.assertEqual(FakeRoom.connect_attempts, len(with_creds))
        self.assertEqual(len(tokens.issued), len(with_creds))
        self.assertEqual(RecordingRoom.tokens, tokens.issued)
        self.assertEqual(len(set(RecordingRoom.tokens)), len(RecordingRoom.tokens))
        self.assertEqual(bridge.gave_up, gives_up)
        self.assertEqual(states[-1], "stopped")
