"""Migrations 0009-0011 backfill occurrences (post-meeting-llm-transcript Req 1.13-1.15, 14.7).

Rows are written through the 0009 historical models (new columns empty, as on a real
pre-upgrade DB), then the schema is migrated to 0011 and the backfilled data is checked.
"""

from datetime import date, datetime, timezone as dt_timezone

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

MIGRATE_FROM = ("bots", "0009_occurrence_schema")
MIGRATE_TO = ("bots", "0011_occurrence_constraints")

CODE = "abc-defg-hij"
OTHER_CODE = "xyz-abcd-efg"


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=dt_timezone.utc)


class Migration0010BackfillTests(TransactionTestCase):
    """Run 0009 -> 0011 on a populated DB, then restore the latest schema."""

    def tearDown(self) -> None:
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def _meeting(self, Meeting, n: int, url: str, state: str, created_at: datetime):
        meeting = Meeting.objects.create(object_id=f"mtg_mig0010_{n:04d}", meeting_url=url,
                                         state=state)
        # created_at is auto_now_add, so set it with an update.
        Meeting.objects.filter(pk=meeting.pk).update(created_at=created_at)
        return meeting

    def _populate(self, apps) -> dict[str, int]:
        Meeting = apps.get_model("bots", "Meeting")
        Recording = apps.get_model("bots", "Recording")
        # Two ACTIVE rows for one code via URL variants; the second is newer.
        old_active = self._meeting(Meeting, 1, f"https://meet.google.com/{CODE}", "active",
                                   _utc(2026, 3, 1, 10, 0))
        new_active = self._meeting(Meeting, 2, f"https://MEET.google.com/{CODE.upper()}/?authuser=1",
                                   "active", _utc(2026, 3, 1, 11, 0))
        # Rows across IST midnight (18:30 UTC) for another code: 23:59 IST and 00:01 IST.
        before_midnight = self._meeting(Meeting, 3, f"https://meet.google.com/{OTHER_CODE}",
                                        "ended", _utc(2026, 3, 1, 18, 29))
        after_midnight = self._meeting(Meeting, 4, f"https://meet.google.com/{OTHER_CODE}",
                                       "ended", _utc(2026, 3, 1, 18, 31))
        # Legacy recordings on the old ACTIVE meeting; the earliest gives started_at.
        for n, started in enumerate([_utc(2026, 3, 1, 10, 5), _utc(2026, 3, 1, 10, 2)]):
            Recording.objects.create(
                object_id=f"rec_mig0010_{n:04d}", meeting=old_active, meeting_key=CODE,
                file_path=f"{CODE}/{old_active.object_id}/{n}.wav", sample_rate=16000,
                started_at=started, state="completed",
            )
        return {"old_active": old_active.pk, "new_active": new_active.pk,
                "before_midnight": before_midnight.pk, "after_midnight": after_midnight.pk}

    @override_settings(DISPLAY_TIME_ZONE="Asia/Kolkata")
    def test_backfill_keys_dates_indexes_recordings_and_merges_actives(self) -> None:
        executor = MigrationExecutor(connection)
        executor.migrate([MIGRATE_FROM])
        ids = self._populate(executor.loader.project_state([MIGRATE_FROM]).apps)

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate([MIGRATE_TO])
        apps = executor.loader.project_state([MIGRATE_TO]).apps
        Meeting = apps.get_model("bots", "Meeting")
        Recording = apps.get_model("bots", "Recording")
        rows = {name: Meeting.objects.get(pk=pk) for name, pk in ids.items()}

        with self.subTest("meeting_key is variant-proof"):
            self.assertEqual(rows["old_active"].meeting_key, CODE)
            self.assertEqual(rows["new_active"].meeting_key, CODE)
            self.assertEqual(rows["before_midnight"].meeting_key, OTHER_CODE)

        with self.subTest("newest ACTIVE kept, older ended and flagged"):
            self.assertEqual(rows["new_active"].state, "active")
            self.assertNotIn("merged_on_migration", rows["new_active"].flags)
            self.assertEqual(rows["old_active"].state, "ended")
            self.assertIsNotNone(rows["old_active"].ended_at)
            self.assertIs(rows["old_active"].flags.get("merged_on_migration"), True)
            self.assertEqual(Meeting.objects.filter(meeting_key=CODE, state="active").count(), 1)

        with self.subTest("occurrence date/index in DISPLAY_TIME_ZONE"):
            self.assertEqual((rows["old_active"].occurrence_date,
                              rows["old_active"].occurrence_index), (date(2026, 3, 1), 1))
            self.assertEqual((rows["new_active"].occurrence_date,
                              rows["new_active"].occurrence_index), (date(2026, 3, 1), 2))
            self.assertEqual((rows["before_midnight"].occurrence_date,
                              rows["before_midnight"].occurrence_index), (date(2026, 3, 1), 1))
            self.assertEqual((rows["after_midnight"].occurrence_date,
                              rows["after_midnight"].occurrence_index), (date(2026, 3, 2), 1))

        with self.subTest("started_at from the earliest recording, else null"):
            self.assertEqual(rows["old_active"].started_at, _utc(2026, 3, 1, 10, 2))
            self.assertIsNone(rows["new_active"].started_at)

        with self.subTest("legacy recordings get timing_version=1"):
            self.assertEqual(set(Recording.objects.values_list("timing_version", flat=True)), {1})

    def test_unset_display_time_zone_falls_back_to_utc(self) -> None:
        executor = MigrationExecutor(connection)
        executor.migrate([MIGRATE_FROM])
        ids = self._populate(executor.loader.project_state([MIGRATE_FROM]).apps)

        with override_settings():
            from django.conf import settings
            if hasattr(settings, "DISPLAY_TIME_ZONE"):
                del settings.DISPLAY_TIME_ZONE
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate([MIGRATE_TO])
        Meeting = executor.loader.project_state([MIGRATE_TO]).apps.get_model("bots", "Meeting")
        after = Meeting.objects.get(pk=ids["after_midnight"])
        before = Meeting.objects.get(pk=ids["before_midnight"])
        # Both are 1 March in UTC, so they number 1 and 2 on the same day.
        self.assertEqual((before.occurrence_date, before.occurrence_index), (date(2026, 3, 1), 1))
        self.assertEqual((after.occurrence_date, after.occurrence_index), (date(2026, 3, 1), 2))
