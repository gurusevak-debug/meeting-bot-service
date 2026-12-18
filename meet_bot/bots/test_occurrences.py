"""
Tests for the occurrence helpers (post-meeting-llm-transcript, task 1.1).

Test-first: everything except `meeting_storage_key` targets `bots/services/occurrences.py`,
which task 1.3 implements. Until then those tests error with ModuleNotFoundError.

Expected pure API of `bots.services.occurrences` (no DB, no settings reads; the model-level
wrappers used by `join_meeting` are built on top of these in task 1.3):

    REOPENABLE_END_REASONS: frozenset[str]
        == {"error", "connection_lost", "lost_heartbeat"}

    @dataclass(frozen=True)
    class BotSnapshot:
        state: str                       # Bot.State value
        last_heartbeat: datetime | None  # tz-aware UTC
        end_reason: str = ""             # Bot.EndReason value, "" for legacy bots

    is_stale(bots: Sequence[BotSnapshot], created_at: datetime, now: datetime,
             stale_seconds: int, heartbeat_timeout_seconds: int = 60) -> bool
        True when no bot is live (state READY/JOINING/JOINED and heartbeat within
        heartbeat_timeout_seconds) and max(heartbeats, default=created_at) < now - stale_seconds.

    can_reopen(ended_at: datetime | None, bots: Sequence[BotSnapshot], now: datetime,
               grace_seconds: int) -> bool
        True only when ended_at > now - grace_seconds, there is at least one bot, and every
        bot's end_reason is in REOPENABLE_END_REASONS.

    occurrence_date(created_at: datetime, tz_name: str) -> date
        Calendar date of created_at in the IANA zone tz_name (DISPLAY_TIME_ZONE).
        Naive datetimes raise ValueError.

    next_occurrence_index(existing: Iterable[tuple[str, date, int]], meeting_key: str,
                          day: date) -> int
        existing = (meeting_key, occurrence_date, occurrence_index) of stored occurrences;
        returns 1 + the number of occurrences with the same (meeting_key, day).

    @dataclass(frozen=True)
    class OccurrenceOptions:
        title: str = ""
        post_process: bool = True
        translate_to: tuple[str, ...] = ()
        language_hints: tuple[str, ...] = ()
        callback_urls: tuple[str, ...] = ()

    MAX_OPTION_ENTRIES = 5

    merge_options(current: OccurrenceOptions, *, title: str = "",
                  post_process: bool | None = None, translate_to: Sequence[str] = (),
                  language_hints: Sequence[str] = (), callback_url: str = "")
                  -> OccurrenceOptions
        Lists become order-preserving unions (existing entries first, no duplicates); a union
        longer than MAX_OPTION_ENTRIES raises django.core.exceptions.ValidationError (the
        view maps it to HTTP 400). post_process is OR'ed (None = not given). A non-empty title
        fills an empty one and never replaces a non-empty one. An empty callback_url adds
        nothing. Language validation against TRANSCRIPT_ALLOWED_LANGUAGES is done by the
        serializer / join service, not here.

**Validates: Requirements 1.4, 1.6, 1.7, 1.10, 1.11, 1.13, 17.2, 25.3**

Offline and stdlib only: seeded `random.Random` grids with `subTest`.
"""

from __future__ import annotations

import importlib
import random
import string
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from bots.recordings import meeting_storage_key

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=dt_timezone.utc)
STALE = 300
GRACE = 300
HEARTBEAT_TIMEOUT = 60
NUM_SEEDS = 100

LIVE_STATES = ("ready", "joining", "joined")
DONE_STATES = ("ended", "failed")
REOPENABLE = ("error", "connection_lost", "lost_heartbeat")
NORMAL_ENDS = ("never_admitted", "meeting_ended", "alone", "max_duration", "stopped")


def _occurrences():
    """Import lazily so the meeting-key tests run even before task 1.3 exists."""
    return importlib.import_module("bots.services.occurrences")


class OccurrenceModuleMixin:
    def setUp(self):
        super().setUp()
        self.occ = _occurrences()

    def bot(self, state="ended", heartbeat_ago=None, end_reason=""):
        heartbeat = None if heartbeat_ago is None else NOW - timedelta(seconds=heartbeat_ago)
        return self.occ.BotSnapshot(state=state, last_heartbeat=heartbeat, end_reason=end_reason)


# ---- meeting key (Req 1.13) -------------------------------------------------------------
def _random_code(rng: random.Random) -> str:
    part = lambda n: "".join(rng.choice(string.ascii_lowercase) for _ in range(n))  # noqa: E731
    return f"{part(3)}-{part(4)}-{part(3)}"


def _random_variant(rng: random.Random, code: str) -> str:
    cased = "".join(c.upper() if rng.random() < 0.5 else c for c in code)
    host = rng.choice(["meet.google.com", "MEET.GOOGLE.COM", "Meet.Google.com"])
    scheme = rng.choice(["https://", "http://", "HTTPS://", ""])
    url = f"{scheme}{host}/{cased}"
    if rng.random() < 0.5:
        url += "/"
    if rng.random() < 0.5:
        url += f"?authuser={rng.randint(0, 9)}"
    if rng.random() < 0.3:
        url += "#" + rng.choice(["x", "top", "chat"])
    if rng.random() < 0.3:
        url = f"  {url}  "
    return url


class MeetingKeyTests(SimpleTestCase):
    def test_url_variants_of_one_code_share_the_key(self):
        rng = random.Random(1301)
        for seed in range(NUM_SEEDS):
            code = _random_code(rng)
            variants = [_random_variant(rng, code) for _ in range(6)]
            with self.subTest(seed=seed, variants=variants):
                self.assertEqual({meeting_storage_key(url) for url in variants}, {code})

    def test_different_codes_give_different_keys(self):
        rng = random.Random(1302)
        for seed in range(NUM_SEEDS):
            first, second = _random_code(rng), _random_code(rng)
            if first == second:
                continue
            with self.subTest(seed=seed, first=first, second=second):
                self.assertNotEqual(
                    meeting_storage_key(_random_variant(rng, first)),
                    meeting_storage_key(_random_variant(rng, second)),
                )


# ---- stale rule (Req 1.4) ---------------------------------------------------------------
class IsStaleTests(OccurrenceModuleMixin, SimpleTestCase):
    def is_stale(self, bots, created_ago=3600):
        return self.occ.is_stale(bots, created_at=NOW - timedelta(seconds=created_ago), now=NOW,
                                 stale_seconds=STALE, heartbeat_timeout_seconds=HEARTBEAT_TIMEOUT)

    def test_live_bot_is_never_stale(self):
        for state in LIVE_STATES:
            with self.subTest(state=state):
                self.assertFalse(self.is_stale([self.bot(state, heartbeat_ago=10)]))

    def test_old_last_heartbeat_without_live_bot_is_stale(self):
        bots = [self.bot("joined", heartbeat_ago=STALE + 1), self.bot("failed", heartbeat_ago=900)]
        self.assertTrue(self.is_stale(bots))

    def test_recent_heartbeat_of_dead_bot_is_not_stale_yet(self):
        # Heartbeat older than the live timeout (not live) but newer than the stale time.
        self.assertFalse(self.is_stale([self.bot("joined", heartbeat_ago=HEARTBEAT_TIMEOUT + 30)]))

    def test_latest_heartbeat_counts(self):
        bots = [self.bot("ended", heartbeat_ago=3000), self.bot("ended", heartbeat_ago=120)]
        self.assertFalse(self.is_stale(bots))

    def test_boundary_exactly_at_stale_time_is_not_stale(self):
        self.assertFalse(self.is_stale([self.bot("ended", heartbeat_ago=STALE)]))

    def test_no_bots_uses_created_at(self):
        self.assertTrue(self.is_stale([], created_ago=STALE + 1))
        self.assertFalse(self.is_stale([], created_ago=STALE - 1))

    def test_bots_without_heartbeat_fall_back_to_created_at(self):
        self.assertTrue(self.is_stale([self.bot("ready")], created_ago=STALE + 1))
        self.assertFalse(self.is_stale([self.bot("ready")], created_ago=10))

    def test_seeded_grid_matches_the_rule(self):
        rng = random.Random(1401)
        for seed in range(NUM_SEEDS):
            created_ago = rng.choice([10, 200, 400, 3600])
            bots = [self.bot(rng.choice(LIVE_STATES + DONE_STATES),
                             heartbeat_ago=rng.choice([None, 0, 30, 90, 299, 301, 3600]))
                    for _ in range(rng.randint(0, 4))]
            live = any(b.state in LIVE_STATES and b.last_heartbeat is not None
                       and b.last_heartbeat >= NOW - timedelta(seconds=HEARTBEAT_TIMEOUT)
                       for b in bots)
            beats = [b.last_heartbeat for b in bots if b.last_heartbeat is not None]
            latest = max(beats, default=NOW - timedelta(seconds=created_ago))
            expected = not live and latest < NOW - timedelta(seconds=STALE)
            with self.subTest(seed=seed, bots=bots, created_ago=created_ago):
                self.assertEqual(self.is_stale(bots, created_ago=created_ago), expected)


# ---- reopen rule (Req 1.6, 1.7) ---------------------------------------------------------
class CanReopenTests(OccurrenceModuleMixin, SimpleTestCase):
    def can_reopen(self, bots, ended_ago=60):
        ended_at = None if ended_ago is None else NOW - timedelta(seconds=ended_ago)
        return self.occ.can_reopen(ended_at, bots, now=NOW, grace_seconds=GRACE)

    def test_reopenable_end_reasons_constant(self):
        self.assertEqual(set(self.occ.REOPENABLE_END_REASONS), set(REOPENABLE))

    def test_every_bot_abnormal_within_grace_reopens(self):
        for reason in REOPENABLE:
            with self.subTest(reason=reason):
                self.assertTrue(self.can_reopen([self.bot("failed", end_reason=reason)]))
        mixed = [self.bot("failed", end_reason=r) for r in REOPENABLE]
        self.assertTrue(self.can_reopen(mixed))

    def test_outside_grace_does_not_reopen(self):
        bots = [self.bot("failed", end_reason="connection_lost")]
        self.assertFalse(self.can_reopen(bots, ended_ago=GRACE))
        self.assertFalse(self.can_reopen(bots, ended_ago=GRACE + 1))
        self.assertTrue(self.can_reopen(bots, ended_ago=GRACE - 1))

    def test_no_bots_does_not_reopen(self):
        self.assertFalse(self.can_reopen([]))

    def test_any_normal_end_reason_blocks_reopen(self):
        for reason in NORMAL_ENDS:
            with self.subTest(reason=reason):
                bots = [self.bot("failed", end_reason="error"), self.bot("ended", end_reason=reason)]
                self.assertFalse(self.can_reopen(bots))

    def test_legacy_bot_without_end_reason_blocks_reopen(self):
        self.assertFalse(self.can_reopen([self.bot("ended", end_reason="")]))
        bots = [self.bot("failed", end_reason="lost_heartbeat"), self.bot("ended", end_reason="")]
        self.assertFalse(self.can_reopen(bots))

    def test_not_ended_does_not_reopen(self):
        self.assertFalse(self.can_reopen([self.bot("failed", end_reason="error")], ended_ago=None))

    def test_seeded_grid_matches_the_rule(self):
        rng = random.Random(1601)
        reasons = REOPENABLE + NORMAL_ENDS + ("",)
        for seed in range(NUM_SEEDS):
            ended_ago = rng.choice([0, 30, 299, 300, 301, 3600])
            bots = [self.bot("failed", end_reason=rng.choice(reasons))
                    for _ in range(rng.randint(0, 3))]
            expected = (ended_ago < GRACE and bool(bots)
                        and all(b.end_reason in REOPENABLE for b in bots))
            with self.subTest(seed=seed, ended_ago=ended_ago, bots=bots):
                self.assertEqual(self.can_reopen(bots, ended_ago=ended_ago), expected)


# ---- occurrence date and index (Req 1.10, 1.14, 25.3) -----------------------------------
class OccurrenceDateTests(OccurrenceModuleMixin, SimpleTestCase):
    def test_2359_ist_is_the_same_ist_day(self):
        created = datetime(2026, 3, 1, 18, 29, tzinfo=dt_timezone.utc)  # 23:59 IST
        self.assertEqual(self.occ.occurrence_date(created, "Asia/Kolkata"), date(2026, 3, 1))
        self.assertEqual(self.occ.occurrence_date(created, "UTC"), date(2026, 3, 1))

    def test_after_midnight_ist_is_the_next_ist_day_but_same_utc_day(self):
        created = datetime(2026, 3, 1, 18, 30, tzinfo=dt_timezone.utc)  # 00:00 IST, 2 Mar
        self.assertEqual(self.occ.occurrence_date(created, "Asia/Kolkata"), date(2026, 3, 2))
        self.assertEqual(self.occ.occurrence_date(created, "UTC"), date(2026, 3, 1))

    def test_zone_behind_utc(self):
        created = datetime(2026, 3, 2, 3, 0, tzinfo=dt_timezone.utc)  # 22:00 EST, 1 Mar
        self.assertEqual(self.occ.occurrence_date(created, "America/New_York"), date(2026, 3, 1))

    def test_naive_datetime_is_rejected(self):
        with self.assertRaises(ValueError):
            self.occ.occurrence_date(datetime(2026, 3, 1, 18, 30), "UTC")


class NextOccurrenceIndexTests(OccurrenceModuleMixin, SimpleTestCase):
    KEY = "abc-defg-hij"
    DAY = date(2026, 3, 1)

    def test_first_occurrence_is_1(self):
        self.assertEqual(self.occ.next_occurrence_index([], self.KEY, self.DAY), 1)

    def test_counts_only_the_same_key_and_date(self):
        existing = [
            (self.KEY, self.DAY, 1), (self.KEY, self.DAY, 2),
            (self.KEY, date(2026, 2, 28), 1),          # other day
            ("xyz-abcd-efg", self.DAY, 1),             # other key
        ]
        self.assertEqual(self.occ.next_occurrence_index(existing, self.KEY, self.DAY), 3)
        self.assertEqual(self.occ.next_occurrence_index(existing, self.KEY, date(2026, 2, 28)), 2)
        self.assertEqual(self.occ.next_occurrence_index(existing, "xyz-abcd-efg", self.DAY), 2)
        self.assertEqual(self.occ.next_occurrence_index(existing, self.KEY, date(2026, 3, 2)), 1)

    def test_sequential_creates_number_1_to_n_per_key_and_ist_day(self):
        """Creates at random times near IST midnight give gapless 1..N per (key, IST date)."""
        rng = random.Random(1701)
        keys = ["abc-defg-hij", "xyz-abcd-efg"]
        midnight_ist = datetime(2026, 3, 1, 18, 30, tzinfo=dt_timezone.utc)
        for seed in range(NUM_SEEDS // 4):
            times = sorted(midnight_ist + timedelta(minutes=rng.randint(-90, 90))
                           for _ in range(rng.randint(1, 12)))
            stored: list[tuple[str, date, int]] = []
            for created in times:
                key = rng.choice(keys)
                day = self.occ.occurrence_date(created, "Asia/Kolkata")
                stored.append((key, day, self.occ.next_occurrence_index(stored, key, day)))
            with self.subTest(seed=seed, stored=stored):
                groups: dict[tuple[str, date], list[int]] = {}
                for key, day, index in stored:
                    groups.setdefault((key, day), []).append(index)
                for indexes in groups.values():
                    self.assertEqual(indexes, list(range(1, len(indexes) + 1)))


# ---- option merge (Req 1.11, 17.2) ------------------------------------------------------
class MergeOptionsTests(OccurrenceModuleMixin, SimpleTestCase):
    def options(self, **kwargs):
        return self.occ.OccurrenceOptions(**kwargs)

    def test_lists_become_order_preserving_unions(self):
        current = self.options(translate_to=("en", "hi"), language_hints=("hi",),
                               callback_urls=("https://a.example/hook",))
        merged = self.occ.merge_options(current, translate_to=["hi", "fr"],
                                        language_hints=["en", "hi"],
                                        callback_url="https://b.example/hook")
        self.assertEqual(merged.translate_to, ("en", "hi", "fr"))
        self.assertEqual(merged.language_hints, ("hi", "en"))
        self.assertEqual(merged.callback_urls,
                         ("https://a.example/hook", "https://b.example/hook"))

    def test_same_callback_url_is_not_duplicated_and_empty_adds_nothing(self):
        current = self.options(callback_urls=("https://a.example/hook",))
        self.assertEqual(self.occ.merge_options(current, callback_url="https://a.example/hook")
                         .callback_urls, ("https://a.example/hook",))
        self.assertEqual(self.occ.merge_options(current, callback_url="").callback_urls,
                         ("https://a.example/hook",))

    def test_cap_of_five_entries(self):
        self.assertEqual(self.occ.MAX_OPTION_ENTRIES, 5)
        current = self.options(translate_to=("en", "hi", "fr"))
        merged = self.occ.merge_options(current, translate_to=["de", "es", "en"])
        self.assertEqual(len(merged.translate_to), 5)  # exactly 5 is allowed
        cases = {
            "translate_to": dict(translate_to=["de", "es", "it"]),
            "language_hints": dict(language_hints=["a1", "a2", "a3", "a4", "a5", "a6"]),
        }
        for field, kwargs in cases.items():
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.occ.merge_options(current, **kwargs)
        full = self.options(callback_urls=tuple(f"https://h{i}.example/x" for i in range(5)))
        with self.assertRaises(ValidationError):
            self.occ.merge_options(full, callback_url="https://h9.example/x")

    def test_post_process_is_ored(self):
        for current, incoming, expected in [
            (False, True, True), (True, False, True), (False, False, False),
            (True, None, True), (False, None, False),
        ]:
            with self.subTest(current=current, incoming=incoming):
                merged = self.occ.merge_options(self.options(post_process=current),
                                                post_process=incoming)
                self.assertEqual(merged.post_process, expected)

    def test_title_fills_only_an_empty_title(self):
        self.assertEqual(self.occ.merge_options(self.options(title=""), title="Standup").title,
                         "Standup")
        self.assertEqual(self.occ.merge_options(self.options(title="Daily"), title="Other").title,
                         "Daily")
        self.assertEqual(self.occ.merge_options(self.options(title="Daily"), title="").title,
                         "Daily")

    def test_merge_does_not_mutate_current(self):
        current = self.options(translate_to=("en",))
        self.occ.merge_options(current, translate_to=["hi"])
        self.assertEqual(current.translate_to, ("en",))

    def test_seeded_merge_is_a_capped_union(self):
        rng = random.Random(1801)
        langs = ["en", "hi", "fr", "de", "es", "it", "ta"]
        for seed in range(NUM_SEEDS):
            have = tuple(rng.sample(langs, rng.randint(0, 3)))
            add = rng.sample(langs, rng.randint(0, 4))
            union = list(have) + [code for code in add if code not in have]
            with self.subTest(seed=seed, have=have, add=add):
                current = self.options(language_hints=have)
                if len(union) > 5:
                    with self.assertRaises(ValidationError):
                        self.occ.merge_options(current, language_hints=add)
                else:
                    merged = self.occ.merge_options(current, language_hints=add)
                    self.assertEqual(merged.language_hints, tuple(union))
