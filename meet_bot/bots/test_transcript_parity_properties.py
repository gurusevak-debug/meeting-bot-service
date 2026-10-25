"""Property 3: Speaking does not change the transcript (Req 2.4).

Seeded caption-row sequences are replayed with a fake clock through a non-speaking
Transcriber and through speaking Transcribers under every fake bridge behaviour. The
saved Utterances must be identical. stdlib `random.Random(seed)` + `subTest`, no hypothesis.

**Validates: Requirements 2.4**
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.db import transaction

from bots.bot_controller import closed_caption_manager
from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.bot_controller.caption_tracker import CaptionTracker
from bots.models import Utterance
from bots.test_livekit_wiring import CTRL, ControllerWiringBase, ScriptedAdapter

SEEDS = range(12)
BOT_NAME = "Speaker"          # Meet captions the agent's voice under the bot's name
WORDS = ["hello", "team", "the", "agent", "said", "ok", "next", "item", "ship", "it"]
FRAME_GAPS = [0.4, 1.0, 1.5, 2.9, 3.0, 3.6, 6.0]   # seconds; straddles the 3 s stability
BEHAVIOURS = ("not_started", "connected", "reconnecting", "gave_up", "crashed",
              "start_raises")
EPOCH = datetime(2024, 1, 1, tzinfo=timezone.utc)


class FakeClock:
    """One clock behind both CaptionTracker (monotonic) and the caption manager (_now)."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def now(self) -> datetime:
        return EPOCH + timedelta(seconds=self.t)


def generate_frames(rng: random.Random) -> list[tuple[float, list[dict]]]:
    """Seeded on-screen caption frames: (seconds since previous frame, rows)."""
    speakers = [(f"dev-{i}", rng.choice([f"Person {i}", BOT_NAME, None]))
                for i in range(rng.randint(1, 3))]
    texts = {sid: "" for sid, _ in speakers}
    last_shown = {sid: "" for sid, _ in speakers}
    frames = []
    for _ in range(rng.randint(3, 25)):
        rows = []
        for sid, name in speakers:
            action = rng.random()
            if action < 0.2:
                continue                                    # row disappears
            if action < 0.45:
                text = last_shown[sid]                      # unchanged (may stabilise)
            elif action < 0.55:
                text = rng.choice(["", "   "])              # blank row
            elif action < 0.65:
                texts[sid] = " ".join(rng.choices(WORDS, k=rng.randint(1, 3)))
                text = texts[sid]                           # brand-new line
            else:
                extra = " ".join(rng.choices(WORDS, k=rng.randint(1, 2)))
                texts[sid] = f"{texts[sid]} {extra}".strip()
                text = texts[sid]                           # growing / prefix update
            if text.strip():
                last_shown[sid] = text
            rows.append({"speaker_id": sid, "speaker_name": name, "text": text})
        frames.append((rng.choice(FRAME_GAPS), rows))
    return frames


class FrameAdapter(ScriptedAdapter):
    """Plays fixed caption frames, advancing the fake clock before each read."""

    def __init__(self, events, clock: FakeClock, frames, **kwargs):
        super().__init__(events, **kwargs)
        self._clock = clock
        self._frames = list(frames)

    def read_captions(self):
        if not self._frames:
            return []
        gap, rows = self._frames.pop(0)
        self._clock.t += gap
        return [dict(row) for row in rows]


class TranscriptParityPropertyTests(ControllerWiringBase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        real_entry = closed_caption_manager.CaptionEntry

        def make_entry(caption_data):
            # CaptionEntry's default_factory captured the real _now at class definition.
            return real_entry(caption_data, created_at=self.clock.now(),
                              modified_at=self.clock.now())

        for target, new in (
                ("bots.bot_controller.closed_caption_manager._now", self.clock.now),
                ("bots.bot_controller.closed_caption_manager.CaptionEntry", make_entry),
                (CTRL + "CaptionTracker",
                 lambda: CaptionTracker(time_func=self.clock.monotonic))):
            patcher = mock.patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _on_poll_for(self, behaviour: str, n_polls: int):
        """Drive the fake bridge's states while the bot is in the meeting."""
        rng = random.Random(f"{behaviour}-{n_polls}")
        trigger = rng.randint(1, max(1, n_polls))
        count = {"polls": 0}

        def on_poll(result):
            if not (result and self.bridges):
                return
            count["polls"] += 1
            bridge = self.bridges[-1]
            if behaviour == "reconnecting":
                bridge.emit(rng.choice(["reconnecting", "connecting", "connected"]))
            elif behaviour == "gave_up" and count["polls"] == trigger:
                for _ in range(6):
                    bridge.emit("reconnecting", "ConnectError")
                    bridge.emit("connecting")
                bridge.emit("gave_up", "6 attempts")
            elif behaviour == "crashed" and count["polls"] == trigger:
                bridge.emit("stopped", "crashed: RuntimeError")
        return on_poll

    def _run(self, frames, url: str, can_speak: bool, behaviour: str = "") -> list[tuple]:
        """Run one Transcriber, return its utterances, then roll the DB back."""
        self.clock.t = 0.0
        self.sink.create.side_effect = (RuntimeError("pactl failed")
                                        if behaviour == "not_started" else
                                        lambda: self.events.append("sink_create"))
        self.bridge_options = ({"start_error": RuntimeError("boom")}
                               if behaviour == "start_raises" else {})
        in_meeting = [False, True] + [True] * len(frames)
        with transaction.atomic():
            bot = elect_and_create_bot(url, BOT_NAME, can_speak=can_speak)
            adapter = FrameAdapter(self.events, self.clock, frames, in_meeting=in_meeting,
                                   on_poll=self._on_poll_for(behaviour, len(frames)))
            BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                          max_seconds=30, enable_media=True).run()
            rows = sorted(Utterance.objects.filter(meeting=bot.meeting).values_list(
                "source_uuid", "participant__uuid", "text", "is_final", "source",
                "timestamp_ms", "duration_ms"))
            transaction.set_rollback(True)   # source_uuid is globally unique
        return rows

    def test_speaking_does_not_change_the_transcript(self):
        non_empty = 0
        with self.assertLogs(level="DEBUG"):    # keep expected ERROR lines out of output
            for seed in SEEDS:
                frames = generate_frames(random.Random(seed))
                baseline = self._run(frames, f"https://meet.google.com/p{seed}-quiet",
                                     can_speak=False)
                non_empty += bool(baseline)
                epoch_ms = int(EPOCH.timestamp() * 1000)
                # The fake clock really drives the saved timings (otherwise parity is luck).
                self.assertTrue(all(epoch_ms <= row[5] < epoch_ms + 3_600_000
                                    for row in baseline), baseline)
                for behaviour in BEHAVIOURS:
                    with self.subTest(seed=seed, behaviour=behaviour):
                        speaking = self._run(
                            frames, f"https://meet.google.com/p{seed}-{behaviour}",
                            can_speak=True, behaviour=behaviour)
                        self.assertEqual(speaking, baseline)
                        self.assertTrue(self.bridges or behaviour == "not_started")
                        self.bridges.clear()
        self.assertGreater(non_empty, len(SEEDS) // 2)
