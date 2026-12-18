"""Property tests for meeting occurrences (post-meeting-llm-transcript task 1.4).

Property 1: Meeting key is variant-proof                       (Req 1.13)
Property 2: Occurrence numbering 1..N per (key, display date)   (Req 1.14, 25.3)
Property 3: At most one ACTIVE occurrence per Meeting_Key       (Req 1.15)

Seeded `random.Random` grids + `subTest` (no hypothesis). Properties 2 and 3 drive the real
Join_Service and the real `BotController._finish` on a virtual clock: `join_meeting(now=...)`
gets the clock directly and `django.utils.timezone.now` is patched to it, so `created_at`,
`_finish`'s `ended_at` and the stale/reopen windows all live on the same timeline. The clock
starts shortly before midnight in Asia/Kolkata (UTC+5:30) so occurrence dates roll over.
"""

from __future__ import annotations

import random
import string
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from bots.bot_controller.bot_controller import BotController
from bots.models import Bot, Meeting
from bots.recordings import meeting_storage_key
from bots.services import occurrences
from bots.services.join import JoinRequest, join_meeting

DISPLAY_TZ = "Asia/Kolkata"
# 18:30 UTC is midnight in Asia/Kolkata.
IST_MIDNIGHT_UTC = datetime(2025, 3, 10, 18, 30, tzinfo=dt_timezone.utc)
TERMINAL = (Bot.State.ENDED, Bot.State.FAILED)
FINISH_REASONS = (Bot.EndReason.MEETING_ENDED, Bot.EndReason.ALONE, Bot.EndReason.STOPPED,
                  Bot.EndReason.MAX_DURATION, Bot.EndReason.ERROR,
                  Bot.EndReason.CONNECTION_LOST)
# (stale seconds, rejoin grace seconds): equal, grace > stale (stale-end then reopen), grace < stale.
TIMING_GRID = ((300, 300), (300, 900), (120, 60))


def random_code(rng: random.Random) -> str:
    def letters(n: int) -> str:
        return "".join(rng.choice(string.ascii_lowercase) for _ in range(n))
    return f"{letters(3)}-{letters(4)}-{letters(3)}"


def random_case(rng: random.Random, text: str) -> str:
    return "".join(c.upper() if rng.random() < 0.5 else c for c in text)


def url_variant(rng: random.Random, code: str) -> str:
    """One random spelling of the Meet URL for `code`."""
    scheme = rng.choice(["https://", "http://", "", "HTTPS://", "Https://"])
    host = random_case(rng, "meet.google.com") if rng.random() < 0.3 else "meet.google.com"
    path = random_case(rng, code) if rng.random() < 0.5 else code
    slash = "/" if rng.random() < 0.4 else ""
    query = ""
    if rng.random() < 0.5:
        params = [f"authuser={rng.randint(0, 9)}"]
        if rng.random() < 0.3:
            params.append(rng.choice(["hs=122", "pli=1", f"ijlm={rng.randint(1, 10**9)}"]))
        rng.shuffle(params)
        query = "?" + "&".join(params)
    fragment = rng.choice(["", "", "#", "#chat", f"#{rng.randint(0, 99)}"])
    pad = rng.choice(["", " ", "\t", "  "])
    return f"{pad}{scheme}{host}/{path}{slash}{query}{fragment}{pad[::-1]}"


class MeetingKeyVariantProperty(SimpleTestCase):
    """Property 1: every spelling of one Meet code gives the same key; different codes differ.

    **Validates: Requirements 1.13**
    """

    def test_url_variants_share_one_key(self):
        for seed in range(60):
            rng = random.Random(seed)
            code = random_code(rng)
            variants = [url_variant(rng, code) for _ in range(15)]
            with self.subTest(seed=seed, code=code):
                keys = {meeting_storage_key(url) for url in variants}
                self.assertEqual(keys, {code}, variants)

    def test_different_codes_give_different_keys(self):
        for seed in range(30):
            rng = random.Random(1000 + seed)
            codes = {random_code(rng) for _ in range(20)}
            with self.subTest(seed=seed):
                keys = {code: meeting_storage_key(url_variant(rng, code)) for code in codes}
                self.assertEqual(len(set(keys.values())), len(codes), keys)


class OccurrenceSimulation:
    """Random interleaving of joins, heartbeats, crashes, `_finish` calls and clock jumps.

    Each join constructs a real BotController (not run) for its bot, as `run_bot` would; a
    later `finish` op calls the real `_finish` on it. Its `meeting` is cached from join time,
    exactly like a long-running bot process. Stale-ends and reopens happen inside
    `join_meeting` when the clock and the bots' history call for them.
    """

    def __init__(self, rng: random.Random, codes: list[str], start: datetime) -> None:
        self.rng = rng
        self.codes = codes
        self.now = start
        self.open: list[BotController] = []   # bot processes that have not exited
        self.outcomes: Counter[str] = Counter()

    def clock(self) -> datetime:
        return self.now

    def step(self) -> str:
        op = self.rng.choices(["join", "heartbeat", "finish", "crash", "advance"],
                              weights=[5, 4, 4, 1, 3])[0]
        if op == "finish" and not self.open:
            op = "join"
        getattr(self, f"_{op}")()
        self.now += timedelta(seconds=self.rng.randint(1, 20))
        return op

    def _join(self) -> None:
        code = self.rng.choice(self.codes)
        result = join_meeting(JoinRequest(meeting_url=url_variant(self.rng, code),
                                          name=f"bot-{len(self.open)}"), now=self.now)
        self.outcomes[result.outcome] += 1
        self.open.append(BotController(result.bot.id, adapter_factory=lambda: None,
                                       enable_media=False))

    def _heartbeat(self) -> None:
        alive = [c.bot.pk for c in self.open if self.rng.random() < 0.7]
        Bot.objects.filter(pk__in=alive).exclude(state__in=TERMINAL).update(
            state=Bot.State.JOINED, last_heartbeat=self.now)

    def _finish(self) -> None:
        controller = self.open.pop(self.rng.randrange(len(self.open)))
        reason = self.rng.choice(FINISH_REASONS)
        current = Bot.objects.get(pk=controller.bot.pk)
        if not current.end_reason:  # stale-end may already have written lost_heartbeat
            controller.bot.end_reason = reason
            Bot.objects.filter(pk=current.pk).update(end_reason=reason)
        controller._failed = reason in (Bot.EndReason.ERROR, Bot.EndReason.CONNECTION_LOST)
        controller._finish()

    def _crash(self) -> None:
        if self.open:  # process killed: no _finish, heartbeats stop
            self.open.pop(self.rng.randrange(len(self.open)))

    def _advance(self) -> None:
        self.now += timedelta(seconds=self.rng.choice([30, 90, 200, 400, 1000, 3600]))


class OccurrenceSimulationBase(TestCase):
    SEEDS = range(24)
    STEPS = 45

    def run_simulations(self, check) -> Counter[str]:
        """Run every seed, calling `check(sim)` after each step; returns pooled stats."""
        stats: Counter[str] = Counter()
        for seed in self.SEEDS:
            rng = random.Random(seed)
            stale, grace = TIMING_GRID[seed % len(TIMING_GRID)]
            start = IST_MIDNIGHT_UTC - timedelta(minutes=rng.randint(5, 40))
            codes = [random_code(rng) for _ in range(rng.randint(1, 3))]
            sim = OccurrenceSimulation(rng, codes, start)
            with self.subTest(seed=seed, stale=stale, grace=grace), \
                    override_settings(TRANSCRIPT_STALE_MEETING_SECONDS=stale,
                                      MEETING_REJOIN_GRACE_SECONDS=grace,
                                      DISPLAY_TIME_ZONE=DISPLAY_TZ, TRANSCRIPT_ENABLED=True), \
                    mock.patch("django.utils.timezone.now", sim.clock), \
                    mock.patch.object(occurrences, "_enqueue_finish_check"):
                history: list[str] = []
                for _ in range(self.STEPS):
                    history.append(sim.step())
                    check(sim, history)
                stats.update(sim.outcomes)
                stats["dates"] += Meeting.objects.filter(meeting_key__in=codes) \
                    .values("meeting_key", "occurrence_date").distinct().count()
                stats["stale_ended"] += Bot.objects.filter(
                    meeting__meeting_key__in=codes,
                    end_reason=Bot.EndReason.LOST_HEARTBEAT).count()
            Meeting.objects.filter(meeting_key__in=codes).delete()
        return stats

    def assert_interesting(self, stats: Counter[str]) -> None:
        """Guard against a vacuous run: the grid must hit every path at least once."""
        for name in ("created", "joined", "reopened", "stale_ended"):
            self.assertGreater(stats[name], 0, f"no '{name}' in {dict(stats)}")


class OccurrenceNumberingProperty(OccurrenceSimulationBase):
    """Property 2: per (key, date) indexes are 1..N in creation order; reopen keeps them.

    **Validates: Requirements 1.14, 25.3**
    """

    def test_indexes_are_gap_free_per_key_and_display_date(self):
        first_seen: dict[int, tuple] = {}
        max_index = Counter()

        def check(sim: OccurrenceSimulation, history: list[str]) -> None:
            groups: dict[tuple, list[int]] = defaultdict(list)
            rows = Meeting.objects.filter(meeting_key__in=sim.codes) \
                .order_by("created_at", "id") \
                .values_list("pk", "meeting_key", "occurrence_date", "occurrence_index",
                             "created_at")
            for pk, key, day, index, created_at in rows:
                # Req 25.3: the date is the creation instant's date in Display_Time_Zone.
                self.assertEqual(day, occurrences.occurrence_date(created_at, DISPLAY_TZ),
                                 history)
                # Reopening (or anything else) never renumbers an occurrence.
                self.assertEqual(first_seen.setdefault(pk, (day, index)), (day, index),
                                 history)
                groups[(key, day)].append(index)
            for group, indexes in groups.items():
                self.assertEqual(indexes, list(range(1, len(indexes) + 1)),
                                 f"{group}: {history}")
                max_index["max"] = max(max_index["max"], len(indexes))

        stats = self.run_simulations(check)
        self.assert_interesting(stats)
        self.assertGreater(stats["dates"], sum(1 for _ in self.SEEDS),
                           "no seed crossed midnight in the display zone")
        self.assertGreater(max_index["max"], 1, "no key got a second occurrence on one date")

    def test_changing_display_zone_keeps_stored_dates_and_indexes(self):
        rng = random.Random(7)
        code = random_code(rng)
        sim = OccurrenceSimulation(rng, [code], IST_MIDNIGHT_UTC - timedelta(minutes=10))
        with override_settings(DISPLAY_TIME_ZONE=DISPLAY_TZ), \
                mock.patch("django.utils.timezone.now", sim.clock):
            for _ in range(40):
                sim.step()
            before = list(Meeting.objects.order_by("pk").values_list(
                "pk", "occurrence_date", "occurrence_index"))
            with override_settings(DISPLAY_TIME_ZONE="America/Los_Angeles"):
                for _ in range(20):
                    sim.step()
        after = dict((pk, (d, i)) for pk, d, i in Meeting.objects.values_list(
            "pk", "occurrence_date", "occurrence_index"))
        self.assertTrue(before)
        for pk, day, index in before:
            self.assertEqual(after[pk], (day, index))


class OneActiveOccurrenceProperty(OccurrenceSimulationBase):
    """Property 3: never more than one ACTIVE occurrence per Meeting_Key.

    **Validates: Requirements 1.15**
    """

    def test_at_most_one_active_occurrence_per_key(self):
        def check(sim: OccurrenceSimulation, history: list[str]) -> None:
            for code in sim.codes:
                active = Meeting.objects.filter(meeting_key=code,
                                                state=Meeting.State.ACTIVE).count()
                self.assertLessEqual(active, 1, f"{code}: {history}")

        self.assert_interesting(self.run_simulations(check))
