"""Property test for the speaking-bot claim (design Property 1, Requirement 3).

Seeded generated sequences of create / end / heartbeat-expiry operations on one meeting URL run
against the real ORM. A small oracle tracks which bots should be live; `elect_and_create_bot`
never conflicts, and a bot may speak only if it asked to and no other bot was live when it
joined. Uses stdlib `random` with fixed
seeds (no hypothesis), so a failing case is reproducible from its seed.
"""

import random
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from bots.bot_controller.bot_controller import SpeakingBotConflict, elect_and_create_bot
from bots.models import Bot, Meeting

SEQUENCES = 200
MIN_OPS = 1
MAX_OPS = 15
BASE_URL = "https://meet.google.com/prop-spk"

# How a bot can stop being live (Req 3.6): end it, or let its heartbeat lapse.
_END_FIELDS = (
    {"state": Bot.State.ENDED},
    {"state": Bot.State.FAILED},
)


def _expire_fields() -> list[dict]:
    stale = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 1)
    return [{"last_heartbeat": None}, {"last_heartbeat": stale}]


def _snapshot(bot_pk: int) -> tuple:
    bot = Bot.objects.get(pk=bot_pk)
    return (bot.state, bot.role, bot.can_speak, bot.last_heartbeat)


class SpeakingClaimPropertyTests(TestCase):
    """Property 1: at most one live speaking bot per meeting.

    **Validates: Requirements 3.1, 3.2, 3.5, 3.6, 3.8**
    """

    def test_at_most_one_live_speaking_bot_per_meeting(self) -> None:
        for seed in range(SEQUENCES):
            with self.subTest(seed=seed):
                self._run_sequence(seed)

    def _run_sequence(self, seed: int) -> None:
        rng = random.Random(seed)
        url = f"{BASE_URL}-{seed}"  # fresh meeting per sequence: no cross-sequence state
        # Oracle: pk -> can_speak for bots that should currently be live.
        live: dict[int, bool] = {}
        log: list[str] = []

        for step in range(rng.randint(MIN_OPS, MAX_OPS)):
            op = rng.choice(["create", "create", "end", "expire"]) if live else "create"
            if op == "create":
                can_speak = rng.random() < 0.6
                log.append(f"create(can_speak={can_speak})")
                self._check_create(url, can_speak, live, seed, log)
            else:
                pk = rng.choice(sorted(live))
                fields = rng.choice(_END_FIELDS if op == "end" else _expire_fields())
                log.append(f"{op}(bot={pk}, {fields})")
                Bot.objects.filter(pk=pk).update(**fields)
                del live[pk]
            self._check_invariant(url, live, seed, log)

    def _check_create(self, url: str, can_speak: bool, live: dict[int, bool],
                      seed: int, log: list[str]) -> None:
        # Only the first live bot may speak; later bots join silent and are never refused.
        expect_speaks = can_speak and not live
        count_before = Bot.objects.count()
        before = {pk: _snapshot(pk) for pk in live}
        ctx = f"seed={seed} ops={log}"

        try:
            bot = elect_and_create_bot(url, "Bot", can_speak=can_speak)
        except SpeakingBotConflict:
            self.fail(f"a join was refused; {ctx}")

        self.assertEqual(Bot.objects.count(), count_before + 1, ctx)
        bot.refresh_from_db()
        self.assertEqual(bot.can_speak, expect_speaks, ctx)
        self.assertIsNotNone(bot.last_heartbeat, ctx)
        self.assertEqual({pk: _snapshot(pk) for pk in live}, before,
                         f"an existing bot changed; {ctx}")
        live[bot.pk] = expect_speaks

    def _check_invariant(self, url: str, live: dict[int, bool], seed: int,
                         log: list[str]) -> None:
        ctx = f"seed={seed} ops={log}"
        meeting = Meeting.objects.get(meeting_url=url, state=Meeting.State.ACTIVE)
        live_speaking = list(meeting.live_bots().filter(can_speak=True).values_list("pk", flat=True))
        self.assertLessEqual(len(live_speaking), 1, ctx)
        expected = [pk for pk, speaks in live.items() if speaks]
        self.assertEqual(sorted(live_speaking), sorted(expected), ctx)
        self.assertEqual(sorted(meeting.live_bots().values_list("pk", flat=True)),
                         sorted(live), ctx)
