"""Tests for bots/bot_controller/voice_status.py (VoiceStatusWriter + merge_bot_setting).

The writer runs its own DB thread, so these tests use TransactionTestCase: rows must be
committed for the writer thread (and the helper threads below) to see them.
"""

import asyncio
import threading
import time
from datetime import datetime
from unittest import mock

from django.db import OperationalError, connection
from django.test import TransactionTestCase
from django.utils import timezone

from bots.bot_controller import voice_status
from bots.bot_controller.voice_status import VoiceStatusWriter, merge_bot_setting
from bots.models import Bot, Meeting

# Req 6.8: a state change must reach Voice_Status within 2 s.
WRITE_BUDGET_SECONDS = 2.0

ALL_STATES = [
    ("connecting", ""),
    ("connected", ""),
    ("reconnecting", "connection lost: websocket closed"),
    ("gave_up", "gave up after 5 reconnect attempts"),
    ("stopped", ""),
    ("unavailable", "capture sink meet_out_bot_x could not be created"),
]


def _make_bot(settings: dict | None = None) -> Bot:
    meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij")
    return Bot.objects.create(
        meeting=meeting, name="Speaker", role=Bot.Role.TRANSCRIBER,
        can_speak=True, settings=settings or {},
    )


def _voice(bot: Bot) -> dict | None:
    # Read under the writer's own lock. The shared-cache in-memory SQLite test DB raises
    # "database table is locked" at once (no busy timeout) when this poll overlaps a
    # writer-thread write, on either side. That is a test-DB artifact, and without the lock
    # it made the writer burn retries (and could make this read raise).
    with voice_status._SETTINGS_LOCK:
        return Bot.objects.get(pk=bot.pk).settings.get("voice")


def _wait_for_voice(bot: Bot, state: str, last_error: str) -> dict | None:
    """Poll the DB until Voice_Status shows (state, last_error) or the 2 s budget runs out."""
    deadline = time.monotonic() + WRITE_BUDGET_SECONDS
    while time.monotonic() < deadline:
        voice = _voice(bot)
        if voice and voice.get("state") == state and voice.get("last_error") == last_error:
            return voice
        time.sleep(0.02)
    return _voice(bot)


class VoiceStatusWriterTests(TransactionTestCase):
    def setUp(self) -> None:
        self.bot = _make_bot()
        self.writer = VoiceStatusWriter(self.bot.pk, self.bot.object_id)
        self.writer.start()

    def tearDown(self) -> None:
        self.writer.close()

    def test_each_state_is_recorded_with_error_and_timestamp_in_publish_order(self):
        for state, last_error in ALL_STATES:
            before = timezone.now()
            self.writer.publish(state, last_error)
            voice = _wait_for_voice(self.bot, state, last_error)
            self.assertEqual(voice["state"], state)
            self.assertEqual(voice["last_error"], last_error)
            updated_at = datetime.fromisoformat(voice["updated_at"])
            self.assertIsNotNone(updated_at.tzinfo)
            self.assertGreaterEqual(updated_at, before.replace(microsecond=0))
            self.assertLessEqual(updated_at, timezone.now())

    def test_last_error_defaults_to_empty(self):
        self.writer.publish("connecting")
        voice = _wait_for_voice(self.bot, "connecting", "")
        self.assertEqual(voice["last_error"], "")

    def test_close_drains_queue_and_last_published_state_wins(self):
        for state, last_error in ALL_STATES * 5:
            self.writer.publish(state, last_error)
        self.writer.close()
        last_state, last_error = ALL_STATES[-1]
        voice = _voice(self.bot)
        self.assertEqual(voice["state"], last_state)
        self.assertEqual(voice["last_error"], last_error)
        self.assertEqual(self.writer.last_state, last_state)

    def test_last_state_tracks_latest_publish(self):
        self.writer.publish("connected")
        self.writer.publish("stopped")
        self.assertEqual(self.writer.last_state, "stopped")

    def test_publish_from_non_db_thread_runs_no_query(self):
        queries: list[str] = []

        def record(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)

        def worker() -> None:
            # Only this thread's connection is wrapped; the writer thread is not.
            with connection.execute_wrapper(record):
                self.writer.publish("connecting")
                self.writer.publish("connected")
            connection.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(queries, [])
        self.assertEqual(_wait_for_voice(self.bot, "connected", "")["state"], "connected")

    def test_publish_is_safe_inside_a_running_event_loop(self):
        # The bridge calls on_state from its asyncio thread; any ORM use there would raise
        # SynchronousOnlyOperation.
        async def bridge_callback() -> None:
            self.writer.publish("reconnecting", "connection lost")

        thread = threading.Thread(target=lambda: asyncio.run(bridge_callback()))
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        voice = _wait_for_voice(self.bot, "reconnecting", "connection lost")
        self.assertEqual(voice["state"], "reconnecting")

    def test_db_failure_logs_warning_and_writer_keeps_running(self):
        real_merge = merge_bot_setting
        calls = {"n": 0}

        def flaky_merge(bot_pk: int, key: str, value: dict) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OperationalError("database is locked")
            return real_merge(bot_pk, key, value)

        with mock.patch.object(voice_status, "merge_bot_setting", side_effect=flaky_merge):
            with self.assertLogs("bots", level="WARNING") as logs:
                self.writer.publish("connecting")
                self.writer.publish("connected")
                voice = _wait_for_voice(self.bot, "connected", "")

        self.assertEqual(voice["state"], "connected")
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertTrue(
            any(self.bot.object_id in msg and "connecting" in msg for msg in warnings),
            warnings,
        )


class MergeBotSettingTests(TransactionTestCase):
    def test_returns_merged_settings_and_keeps_other_keys(self):
        bot = _make_bot({"live": {"url": "ws://live"}})
        merged = merge_bot_setting(bot.pk, "voice", {"state": "connecting"})
        self.assertEqual(merged, {"live": {"url": "ws://live"}, "voice": {"state": "connecting"}})
        self.assertEqual(Bot.objects.get(pk=bot.pk).settings, merged)

    def test_concurrent_writers_keep_live_talk_and_voice(self):
        bot = _make_bot()
        errors: list[BaseException] = []
        start = threading.Barrier(2)

        def controller() -> None:
            try:
                start.wait()
                for i in range(25):
                    merge_bot_setting(bot.pk, "live", {"url": f"ws://live/{i}"})
                    merge_bot_setting(bot.pk, "talk", {"url": f"ws://talk/{i}"})
            except BaseException as exc:  # surfaced to the test thread below
                errors.append(exc)
            finally:
                connection.close()

        def bridge() -> None:
            try:
                start.wait()
                for i in range(50):
                    merge_bot_setting(bot.pk, "voice", {"state": "connected", "n": i})
            except BaseException as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=controller), threading.Thread(target=bridge)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        settings = Bot.objects.get(pk=bot.pk).settings
        self.assertEqual(settings["live"], {"url": "ws://live/24"})
        self.assertEqual(settings["talk"], {"url": "ws://talk/24"})
        self.assertEqual(settings["voice"], {"state": "connected", "n": 49})
