"""Property test: one transcriber (post-meeting-llm-transcript task 3.3).

Property 4: For any interleaving of joins, heartbeats, stalls, claims and demotions, an
ACTIVE occurrence has at most one live TRANSCRIBER with an open Recording.
**Validates: Requirements 2.5, 2.9**

Seeded `random.Random` simulations + `subTest` (no hypothesis). Two to four real
`BotController`s are driven step by step in one thread on a virtual clock: the controller
module's `time` is a FakeClock and `django.utils.timezone.now` follows it, so heartbeats,
`Meeting.live_bots()` and the join/stale windows share one timeline. Each virtual second,
every running bot does what one `_meeting_loop` iteration does for roles: `_heartbeat()` then
`_tick_role(adapter, now)` (takeover check for listeners, role re-read + caption read for
transcribers). Random events in between:

- join:  a new bot via the real Join_Service, admitted like `run()` admits it;
- stall: a bot stops heartbeating/ticking for longer than HEARTBEAT_TIMEOUT_SECONDS (it looks
         dead), then resumes and, if it lost the role, demotes itself on its next tick;
- exit:  `_stop_recording`, `_save_final_captions`, `_finish` (the cleanup steps that touch
         roles and recordings).

Invariant, checked after every single action, per ACTIVE occurrence:
- at most one live TRANSCRIBER (DB role, `Meeting.live_bots()` liveness);
- at most one live TRANSCRIBER with a Recording in state RECORDING.

Only live bots count. A stalled (not live) old transcriber may still hold a RECORDING row
while the new live transcriber records: its process is frozen, so it can not close the row
until it resumes (then it demotes and closes it) or the sweeper recovers it.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from unittest import mock

from bots.bot_controller.bot_controller import BotController
from bots.models import Bot, Meeting, Recording
from bots.recordings import meeting_storage_key
from bots.services.join import JoinRequest, join_meeting
from bots.test_takeover import TakeoverAdapter, TakeoverTestBase

URL = "https://meet.google.com/one-tran-s{:02d}"   # one Meet link per seed
SEEDS = range(24)
STEPS = 420                 # virtual seconds per simulation
MAX_BOTS = 4
STALL_RANGE = (Bot.HEARTBEAT_TIMEOUT_SECONDS + 5, 2 * Bot.HEARTBEAT_TIMEOUT_SECONDS + 30)


@dataclass
class SimBot:
    controller: BotController
    adapter: TakeoverAdapter
    stalled_until: float = float("-inf")
    exited: bool = False


class SingleTranscriberPropertyTests(TakeoverTestBase):
    """Property 4: one transcriber (Req 2.5, 2.9)."""

    def setUp(self):
        super().setUp()
        # Wall time = virtual time, so timezone.now() and the controller clock agree.
        self.clock.now = datetime(2025, 3, 10, 9, 0, tzinfo=dt_timezone.utc).timestamp()
        patcher = mock.patch("django.utils.timezone.now",
                             side_effect=lambda: datetime.fromtimestamp(self.clock.now,
                                                                        tz=dt_timezone.utc))
        patcher.start()
        self.addCleanup(patcher.stop)
        # This property is about roles and recordings. The real ActivityRecorder would add
        # a writer thread (and its own DB connection) per simulated bot, which has its own
        # suites (test_activity_*.py), so it is stubbed out here.
        activity = mock.patch("bots.bot_controller.bot_controller.ActivityRecorder")
        activity.start()
        self.addCleanup(activity.stop)

    # ---- simulation ---------------------------------------------------------------------
    def _join(self, seed: int, label: str) -> SimBot:
        """A new bot through the Join_Service, then the admission steps of run()."""
        bot = join_meeting(JoinRequest(meeting_url=URL.format(seed), name=label)).bot
        adapter = self.adapter_for(bot, leave_after=10 * STEPS)
        ctrl = BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=1.0,
                             max_seconds=10 * STEPS, enable_media=True)
        ctrl._start_virtual_mic()
        ctrl._prepare_capture(adapter)
        adapter.start()
        ctrl._set_state(Bot.State.JOINED)
        ctrl._heartbeat()
        ctrl._on_admitted(adapter)          # starts the recording for a transcriber
        if ctrl.bot.role == Bot.Role.TRANSCRIBER:
            ctrl._captions_on = ctrl._enable_captions(adapter, timeout=None)
            ctrl._start_activity(adapter)
        return SimBot(ctrl, adapter)

    def _exit(self, sim: SimBot) -> None:
        ctrl = sim.controller
        ctrl._end_reason = Bot.EndReason.MEETING_ENDED
        ctrl._run_steps("cleanup", (ctrl._stop_recording, ctrl._save_final_captions,
                                    ctrl._close_activity, ctrl._finish))
        sim.exited = True

    def _tick(self, sim: SimBot) -> None:
        """The role part of one _meeting_loop iteration, in the loop's order."""
        sim.controller._heartbeat()
        sim.controller._tick_role(sim.adapter, self.clock.time())

    def _check(self, seed: int, step: int, action: str) -> None:
        key = meeting_storage_key(URL.format(seed))
        for meeting in Meeting.objects.filter(meeting_key=key, state=Meeting.State.ACTIVE):
            live_tx = meeting.live_bots().filter(role=Bot.Role.TRANSCRIBER)
            ids = sorted(live_tx.values_list("object_id", flat=True))
            self.assertLessEqual(len(ids), 1, f"seed {seed} step {step} after {action}: "
                                              f"live transcribers {ids}")
            recording = live_tx.filter(recordings__state=Recording.State.RECORDING).distinct()
            self.assertLessEqual(recording.count(), 1,
                                 f"seed {seed} step {step} after {action}: several live "
                                 f"transcribers record")

    def _simulate(self, seed: int, stats: dict[str, int]) -> None:
        rng = random.Random(seed)
        bots = [self._join(seed, f"bot{seed}-0"), self._join(seed, f"bot{seed}-1")]
        self._check(seed, 0, "initial joins")
        for step in range(1, STEPS + 1):
            self.clock.sleep(1.0)
            now = self.clock.now
            running = [b for b in bots if not b.exited]
            awake = [b for b in running if b.stalled_until <= now]
            if len(running) < MAX_BOTS and rng.random() < 0.02:
                bots.append(self._join(seed, f"bot{seed}-{len(bots)}"))
                stats["joins"] += 1
                self._check(seed, step, "join")
            if awake and rng.random() < 0.025:
                # Stalls hit the transcriber more often, so takeovers actually happen.
                tx = [b for b in awake if b.controller.bot.role == Bot.Role.TRANSCRIBER]
                victim = rng.choice(tx if tx and rng.random() < 0.7 else awake)
                victim.stalled_until = now + rng.randint(*STALL_RANGE)
                stats["stalls"] += 1
            if len(awake) > 1 and rng.random() < 0.004:
                self._exit(rng.choice(awake))
                stats["exits"] += 1
                self._check(seed, step, "exit")
            order = [b for b in bots if not b.exited and b.stalled_until <= now]
            rng.shuffle(order)
            for sim in order:
                role_before = sim.controller.bot.role
                self._tick(sim)
                role_after = sim.controller.bot.role
                if role_before != role_after:
                    stats["promotions" if role_after == Bot.Role.TRANSCRIBER
                          else "demotions"] += 1
                self._check(seed, step, f"tick of {sim.controller.bot.object_id}")

    def test_at_most_one_live_transcriber_with_an_open_recording(self):
        stats = {"joins": 0, "stalls": 0, "exits": 0, "promotions": 0, "demotions": 0}
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self._simulate(seed, stats)
        # Coverage guard: the interesting interleavings actually happened.
        self.assertGreater(stats["promotions"], 5, stats)
        self.assertGreater(stats["demotions"], 2, stats)
        self.assertGreater(stats["joins"], 5, stats)
        self.assertGreater(stats["stalls"], 10, stats)
