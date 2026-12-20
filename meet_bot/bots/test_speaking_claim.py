"""Speaking-bot claim: at most one live `can_speak` bot per active meeting (Requirement 3).

Covers `elect_and_create_bot(..., can_speak=...)` (a thin wrapper over
`bots.services.join.join_meeting`), `SpeakingBotConflict`, `lock_meeting_key` and
`Meeting.live_speaking_bot()`. The threaded race test only runs on PostgreSQL; on SQLite the
serialization comes from `transaction_mode = "IMMEDIATE"`, which is asserted instead.
"""

import hashlib
import threading
import unittest
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from bots.bot_controller.bot_controller import (
    SpeakingBotConflict,
    elect_and_create_bot,
)
from bots.models import Bot, Meeting
from bots.recordings import meeting_storage_key
from bots.services.occurrences import lock_meeting_key

URL = "https://meet.google.com/spk-test-abc"
OTHER_URL = "https://meet.google.com/spk-test-xyz"


def _snapshot(bot: Bot) -> tuple:
    bot.refresh_from_db()
    return (bot.state, bot.role, bot.can_speak, bot.last_heartbeat)


class SpeakingClaimTests(TestCase):
    def test_speaking_bot_created_with_heartbeat(self) -> None:
        before = timezone.now()
        bot = elect_and_create_bot(URL, "Speaker", can_speak=True)
        bot.refresh_from_db()
        self.assertTrue(bot.can_speak)
        self.assertIsNotNone(bot.last_heartbeat)
        self.assertGreaterEqual(bot.last_heartbeat, before)
        self.assertEqual(bot.meeting.live_speaking_bot(), bot)

    def test_second_speaking_bot_joins_silent_and_leaves_existing_unchanged(self) -> None:
        first = elect_and_create_bot(URL, "Speaker 1", can_speak=True)
        before = _snapshot(first)
        count = Bot.objects.count()

        second = elect_and_create_bot(URL, "Speaker 2", can_speak=True)

        second.refresh_from_db()
        self.assertFalse(second.can_speak)
        self.assertEqual(second.role, Bot.Role.LISTENER)
        self.assertEqual(Bot.objects.count(), count + 1)
        self.assertEqual(_snapshot(first), before)
        self.assertEqual(first.meeting.live_speaking_bot(), first)

    def test_non_live_speaking_bots_do_not_block(self) -> None:
        stale = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 1)
        cases = {
            "ended": {"state": Bot.State.ENDED},
            "failed": {"state": Bot.State.FAILED},
            "no_heartbeat": {"last_heartbeat": None},
            "stale_heartbeat": {"last_heartbeat": stale},
        }
        for n, (label, fields) in enumerate(cases.items()):
            with self.subTest(label):
                # A distinct Meet code per case: URL variants of one code share a meeting.
                url = f"https://meet.google.com/spk-cas{'abcd'[n]}-abc"
                old = elect_and_create_bot(url, "Old", can_speak=True)
                Bot.objects.filter(pk=old.pk).update(**fields)

                new = elect_and_create_bot(url, "New", can_speak=True)

                self.assertTrue(new.can_speak)
                self.assertEqual(new.meeting.live_speaking_bot(), new)

    def test_speaking_bot_in_other_url_does_not_block(self) -> None:
        elect_and_create_bot(OTHER_URL, "Elsewhere", can_speak=True)
        bot = elect_and_create_bot(URL, "Here", can_speak=True)
        self.assertTrue(bot.can_speak)

    def test_speaking_bot_in_ended_meeting_does_not_block(self) -> None:
        old = elect_and_create_bot(URL, "Old", can_speak=True)
        Meeting.objects.filter(pk=old.meeting_id).update(state=Meeting.State.ENDED)

        new = elect_and_create_bot(URL, "New", can_speak=True)

        self.assertNotEqual(new.meeting_id, old.meeting_id)
        self.assertEqual(new.meeting.state, Meeting.State.ACTIVE)

    def test_non_speaking_bot_never_conflicts(self) -> None:
        elect_and_create_bot(URL, "Speaker", can_speak=True)
        for i in range(3):
            bot = elect_and_create_bot(URL, f"Listener {i}", can_speak=False)
            self.assertFalse(bot.can_speak)
        self.assertEqual(Bot.objects.filter(meeting__meeting_url=URL).count(), 4)


class SpeakingRoleTests(TestCase):
    def test_first_speaking_bot_becomes_transcriber(self) -> None:
        bot = elect_and_create_bot(URL, "Speaker", can_speak=True)
        self.assertEqual(bot.role, Bot.Role.TRANSCRIBER)

    def test_speaking_bot_is_listener_when_transcriber_is_live(self) -> None:
        transcriber = elect_and_create_bot(URL, "Recorder", can_speak=False)
        self.assertEqual(transcriber.role, Bot.Role.TRANSCRIBER)

        speaker = elect_and_create_bot(URL, "Speaker", can_speak=True)

        # A later bot never speaks, even if the first one does not speak either.
        self.assertEqual(speaker.role, Bot.Role.LISTENER)
        self.assertFalse(speaker.can_speak)

    def test_role_is_same_for_speaking_and_non_speaking_requests(self) -> None:
        elect_and_create_bot(URL, "Recorder", can_speak=False)
        speaker = elect_and_create_bot(URL, "Speaker", can_speak=True)
        listener = elect_and_create_bot(URL, "Listener", can_speak=False)
        self.assertEqual(speaker.role, listener.role)


class LockMeetingKeyTests(TestCase):
    def _postgres_lock_ids(self, key: str) -> list:
        wrapper = connections["default"]
        cursor = mock.MagicMock()
        cursor.__enter__.return_value = cursor
        with mock.patch.object(wrapper, "vendor", "postgresql"), \
                mock.patch.object(wrapper, "cursor", return_value=cursor):
            lock_meeting_key(key)
        lock_calls = [c for c in cursor.execute.call_args_list
                      if "pg_advisory_xact_lock" in c.args[0]]
        self.assertEqual(len(lock_calls), 1)
        return list(lock_calls[0].args[1])

    def test_postgres_takes_advisory_xact_lock_with_stable_key(self) -> None:
        key = meeting_storage_key(URL)
        expected_key = int.from_bytes(
            hashlib.sha256(key.encode()).digest()[:8], "big", signed=True
        )
        self.assertEqual(self._postgres_lock_ids(key), [expected_key])

    def test_join_locks_on_the_meeting_key_so_url_variants_share_the_lock(self) -> None:
        variants = [URL, URL.upper() + "/", URL + "?authuser=1"]
        with mock.patch("bots.services.occurrences.lock_meeting_key") as lock:
            for i, url in enumerate(variants):
                elect_and_create_bot(url, f"Bot {i}")
        self.assertEqual({c.args[0] for c in lock.call_args_list}, {meeting_storage_key(URL)})
        self.assertEqual(Meeting.objects.count(), 1)

    @unittest.skipUnless(connection.vendor == "sqlite", "SQLite-only check")
    def test_sqlite_is_noop_with_immediate_transactions(self) -> None:
        self.assertEqual(
            settings.DATABASES["default"].get("OPTIONS", {}).get("transaction_mode"),
            "IMMEDIATE",
        )
        with CaptureQueriesContext(connection) as queries:
            lock_meeting_key(meeting_storage_key(URL))
        self.assertEqual(len(queries), 0)

    def test_other_vendor_raises_not_implemented(self) -> None:
        with mock.patch.object(connections["default"], "vendor", "oracle"):
            with self.assertRaises(NotImplementedError):
                lock_meeting_key(meeting_storage_key(URL))


@unittest.skipUnless(connection.vendor == "postgresql", "needs real row locking (PostgreSQL)")
class ConcurrentSpeakingClaimTests(TransactionTestCase):
    def _race(self, url: str, workers: int) -> tuple[list[Bot], list[SpeakingBotConflict]]:
        barrier = threading.Barrier(workers)
        created: list[Bot] = []
        conflicts: list[SpeakingBotConflict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            try:
                barrier.wait()
                bot = elect_and_create_bot(url, f"Speaker {i}", can_speak=True)
                with lock:
                    created.append(bot)
            except SpeakingBotConflict as exc:
                with lock:
                    conflicts.append(exc)
            except BaseException as exc:  # surfaced in the main thread below
                with lock:
                    errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        return created, conflicts

    def test_exactly_one_of_n_concurrent_creators_speaks(self) -> None:
        for workers in range(2, 11):
            with self.subTest(workers=workers):
                url = f"{URL}-race-{workers}"
                created, conflicts = self._race(url, workers)

                # Nobody is refused; exactly one bot (the first to get the lock) speaks.
                self.assertEqual(len(created), workers)
                self.assertEqual(conflicts, [])
                self.assertEqual(
                    Meeting.objects.filter(meeting_url=url, state=Meeting.State.ACTIVE).count(), 1
                )
                meeting = Meeting.objects.get(meeting_url=url)
                self.assertEqual(meeting.live_bots().filter(can_speak=True).count(), 1)
