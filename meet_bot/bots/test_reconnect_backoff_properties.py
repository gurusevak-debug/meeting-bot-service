"""Property 6: Reconnect backoff is bounded (Requirements 6.5, 6.6, 6.12).

Seeded random scripts of attempt outcomes drive LiveKitBridge through the fake LiveKit SDK
from test_livekit_bridge. A small oracle predicts, from the script alone, the failure count
before every backoff wait, whether `gave_up` happens, and how many credential fetches and
connects the bridge makes.

The real policy is used (1 s base, 30 s cap, 60 s stable session). Time is faked instead of
scaled: the bridge's clock (`bridge.time.monotonic`) is advanced by the test to simulate long
sessions, and each backoff wait is recorded at its real value but performed as a 0 s wait.

Uses stdlib random.Random(seed) with fixed seeds, so every run is reproducible.
"""

import random
import threading
import time
import types
from dataclasses import dataclass, field
from unittest import mock

from bots.livekit_bridge import bridge as bridge_module
from bots.livekit_bridge.config import reconnect_delay
from bots.livekit_bridge.token_source import TokenError
from bots.test_livekit_bridge import (
    BridgeTestBase,
    CountingTokenSource,
    FakeRoom,
    _wait_until,
)

SEEDS = range(40)
MAX_RECONNECTS = 5
BACKOFF_BASE = 1.0
BACKOFF_CAP = 30.0
STABLE_SECONDS = 60.0

# Outcomes of one connect attempt.
TOKEN_FAIL = "token_fail"        # the token source raises; no connect happens
CONNECT_FAIL = "connect_fail"    # credentials ok, room.connect raises
SHORT = "short"                  # connects, then disconnects at once
NEAR = "near"                    # connects, stays up 59.9 s (just short of stable), disconnects
LONG = "long"                    # connects, stays up >= 60 s, then disconnects
HOLD = "hold"                    # connects and stays up until the test stops the bridge

SESSION_OUTCOMES = (SHORT, NEAR, LONG, HOLD)
SESSION_SECONDS = {SHORT: 0.0, NEAR: 59.9}   # LONG gets a random duration >= 60 s


class FakeClock:
    """Real monotonic time plus an offset the test advances to simulate long sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offset = 0.0

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._offset += seconds

    def monotonic(self) -> float:
        with self._lock:
            return time.monotonic() + self._offset


@dataclass
class Prediction:
    attempts: list[str] = field(default_factory=list)       # outcomes actually reached
    delay_attempts: list[int] = field(default_factory=list)  # failure count before each wait
    gave_up: bool = False


def predict(script: list[str], tail: str | None) -> Prediction:
    """Oracle: replay the bridge's reconnect rule over the script.

    After every attempt that ends (failure or disconnect): a session that lasted at least
    stable_seconds resets the count; then the count goes up by one; past max_reconnects the
    bridge gives up, otherwise it waits reconnect_delay(count). `tail` (if set) is the outcome
    of every attempt after the script runs out, so the run must end in gave_up.
    """
    result = Prediction()
    failures = 0
    outcomes = iter(script)
    while True:
        outcome = next(outcomes, tail)
        if outcome is None:
            raise AssertionError("script without tail must end in HOLD")
        result.attempts.append(outcome)
        if outcome == HOLD:
            return result
        if outcome == LONG:
            failures = 0
        failures += 1
        if failures > MAX_RECONNECTS:
            result.gave_up = True
            return result
        result.delay_attempts.append(failures)


def random_script(rng: random.Random) -> tuple[list[str], str | None]:
    """A random run: some outcomes, then either HOLD (stopped by the test) or a failing tail."""
    weights = {TOKEN_FAIL: 3, CONNECT_FAIL: 3, SHORT: 2, NEAR: 1, LONG: 1}
    script = rng.choices(list(weights), weights=list(weights.values()), k=rng.randint(0, 14))
    if rng.random() < 0.5:
        return script + [HOLD], None
    return script, rng.choice([TOKEN_FAIL, CONNECT_FAIL])


class ReconnectBackoffPropertyTests(BridgeTestBase):
    def test_reconnect_delay_doubles_from_one_second_up_to_thirty(self):
        """**Validates: Requirements 6.5, 6.6, 6.12**"""
        for n in range(1, 41):
            with self.subTest(n=n):
                self.assertEqual(reconnect_delay(n), min(2 ** (n - 1), 30))
        self.assertEqual([reconnect_delay(n) for n in range(1, 6)], [1, 2, 4, 8, 16])

    def test_seeded_runs_bound_failures_and_reset_after_stable_session(self):
        """**Validates: Requirements 6.5, 6.6, 6.12**"""
        for seed in SEEDS:
            rng = random.Random(seed)
            script, tail = random_script(rng)
            long_seconds = [STABLE_SECONDS + rng.choice([0.0, 0.5, 30.0, 3600.0])
                            for _ in script]
            with self.subTest(seed=seed, script=script, tail=tail):
                self._run_one(script, tail, long_seconds)

    def _reset_fakes(self, attempts: list[str], tail: str | None) -> CountingTokenSource:
        """Turn the reached attempts into the token and connect scripts the fakes pop from."""
        FakeRoom.instances = []
        FakeRoom.connect_attempts = 0
        FakeRoom.connect_script = [ConnectionError("down") if o == CONNECT_FAIL else None
                                   for o in attempts if o != TOKEN_FAIL]
        FakeRoom.connect_error = ConnectionError("down") if tail == CONNECT_FAIL else None
        return CountingTokenSource(
            script=[TokenError("unreachable") if o == TOKEN_FAIL else None for o in attempts],
            always_raise=TokenError("timeout") if tail == TOKEN_FAIL else None)

    def _run_one(self, script: list[str], tail: str | None, long_seconds: list[float]) -> None:
        expected = predict(script, tail)
        tokens = self._reset_fakes(expected.attempts, tail)
        clock = FakeClock()
        recorded: list[tuple[int, float]] = []

        def recording_delay(attempt: int, base: float, cap: float) -> float:
            recorded.append((attempt, reconnect_delay(attempt, base, cap)))
            return 0.0                    # the real value is recorded; the wait itself is 0 s

        fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
        # assertLogs only keeps the bridge's (expected) warnings out of the test output.
        with mock.patch.object(bridge_module, "reconnect_delay", recording_delay), \
                mock.patch.object(bridge_module, "time", fake_time), \
                self.assertLogs("bots.livekit_bridge", level="DEBUG"):
            bridge = self.make_bridge(token_source=tokens, max_reconnects=MAX_RECONNECTS,
                                      backoff_base_seconds=BACKOFF_BASE,
                                      backoff_max_seconds=BACKOFF_CAP,
                                      stable_seconds=STABLE_SECONDS)
            bridge.start()
            self._drive_sessions(bridge, expected.attempts, clock, iter(long_seconds))
            if expected.gave_up:
                _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
            else:
                bridge.stop()
        self._check(bridge, expected, recorded, tokens)

    def _drive_sessions(self, bridge, attempts: list[str], clock: FakeClock,
                        long_seconds) -> None:
        """Play each scripted session: advance the bridge clock by its length, then disconnect."""
        # A FakeRoom is created for every attempt that got credentials, failed connects too,
        # so the n-th room (1-based) is counted over non-token-failure attempts.
        rooms = [o for o in attempts if o != TOKEN_FAIL]
        for index, outcome in enumerate(rooms, start=1):
            if outcome not in SESSION_OUTCOMES:
                continue
            room = self.wait_published(index)   # connected_at was taken before publishing
            if outcome == HOLD:
                return
            clock.advance(next(long_seconds) if outcome == LONG else SESSION_SECONDS[outcome])
            self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")

    def _check(self, bridge, expected: Prediction, recorded, tokens) -> None:
        self.assertFalse(bridge.is_alive)
        states = self.recorder.states

        # Delays: one per backoff wait, following the oracle's failure counts and the formula.
        self.assertEqual([n for n, _ in recorded], expected.delay_attempts, states)
        for n, delay in recorded:
            self.assertEqual(delay, min(2 ** (n - 1), 30))
            self.assertLessEqual(n, MAX_RECONNECTS)
            self.assertLessEqual(delay, 16)     # 5 retries never reach the 30 s cap

        # Attempts: one credential fetch per attempt; connects only when credentials came back.
        self.assertEqual(tokens.calls, len(expected.attempts))
        self.assertEqual(FakeRoom.connect_attempts,
                         sum(o != TOKEN_FAIL for o in expected.attempts))
        self.assertEqual(states.count("connecting"), len(expected.attempts))
        self.assertEqual(states.count("connected"),
                         sum(o in SESSION_OUTCOMES for o in expected.attempts))
        self.assertEqual(states.count("reconnecting"), len(expected.delay_attempts))

        # Bound: never more than 6 attempts ending in failure without a stable session between.
        self.assertLessEqual(self._max_failure_run(expected.attempts), MAX_RECONNECTS + 1)

        # Termination: gave_up exactly once (then only stopped), or never.
        self.assertEqual(states.count("gave_up"), 1 if expected.gave_up else 0, states)
        self.assertEqual(bridge.gave_up, expected.gave_up)
        if expected.gave_up:
            self.assertEqual(states[-2:], ["gave_up", "stopped"])
            self.assertEqual(self._trailing_failures(expected.attempts), MAX_RECONNECTS + 1)
        else:
            self.assertEqual(states[-1], "stopped")

    @staticmethod
    def _trailing_failures(attempts: list[str]) -> int:
        """Attempts counted since the last stable session (inclusive of that session's end)."""
        count = 0
        for outcome in attempts:
            count = 1 if outcome == LONG else count + 1
        return count

    @classmethod
    def _max_failure_run(cls, attempts: list[str]) -> int:
        """Longest run of counted attempts that no stable (>= 60 s) session reset."""
        worst = count = 0
        for outcome in attempts:
            if outcome == HOLD:
                break
            count = 1 if outcome == LONG else count + 1
            worst = max(worst, count)
        return worst
