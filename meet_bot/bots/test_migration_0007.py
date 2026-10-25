"""Migration 0007 keeps every row and every kept value (livekit-only-voice Req 1.7-1.9).

Rows are written through the 0006 historical models with non-default values in the four
fields 0007 drops, then the schema is migrated forward and the data is compared.
"""

from django.core.exceptions import FieldDoesNotExist
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

MIGRATE_FROM = ("bots", "0006_remove_bot_opening_done_meeting_opening_done")
MIGRATE_TO = ("bots", "0007_remove_voice_loop_fields")

REMOVED_FIELDS = {
    "Meeting": ["active_responder_turn", "active_responder", "opening_done"],
    "Bot": ["system_prompt"],
}
MODEL_NAMES = ["Meeting", "Bot", "Participant", "Utterance"]


def _snapshot(apps, removed: dict[str, list[str]]) -> dict[str, list[dict]]:
    """All rows per model as dicts, ordered by pk, without the to-be-removed columns."""
    snapshot: dict[str, list[dict]] = {}
    for name in MODEL_NAMES:
        model = apps.get_model("bots", name)
        rows = list(model.objects.order_by("pk").values())
        for row in rows:
            for field in removed.get(name, []):
                row.pop(field, None)
        snapshot[name] = rows
    return snapshot


class Migration0007DataPreservationTests(TransactionTestCase):
    """Run 0006 -> 0007 on a populated DB, then restore the latest schema."""

    def tearDown(self) -> None:
        # Always leave the test DB at the latest leaf so other tests see the real schema.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def _populate(self, apps) -> None:
        Meeting = apps.get_model("bots", "Meeting")
        Bot = apps.get_model("bots", "Bot")
        Participant = apps.get_model("bots", "Participant")
        Utterance = apps.get_model("bots", "Utterance")
        # Historical models have no custom save(), so object_id is set explicitly.
        meeting = Meeting.objects.create(
            object_id="mtg_migrationtest0001",
            meeting_url="https://meet.google.com/abc-defg-hij",
            state="ended",
            ended_at=timezone.now(),
            active_responder_turn=1_700_000_000_123,
            active_responder="bot_migrationtest0001",
            opening_done=True,
        )
        Bot.objects.create(
            object_id="bot_migrationtest0001",
            meeting=meeting,
            name="Speaker",
            role="transcriber",
            state="ended",
            settings={"voice": "x"},
            last_heartbeat=timezone.now(),
            can_speak=True,
            system_prompt="You are a helpful meeting assistant.",
        )
        Bot.objects.create(
            object_id="bot_migrationtest0002",
            meeting=meeting,
            name="Listener",
            role="listener",
            system_prompt="another prompt",
        )
        participant = Participant.objects.create(
            meeting=meeting, uuid="dev-1", full_name="Alice", is_host=True
        )
        Utterance.objects.create(
            meeting=meeting,
            participant=participant,
            text="hello there",
            timestamp_ms=1_700_000_000_000,
            duration_ms=1500,
            source="closed_caption",
            source_uuid="cc-1",
        )

    def test_0007_keeps_rows_and_values_and_drops_fields(self) -> None:
        executor = MigrationExecutor(connection)
        if MIGRATE_TO not in executor.loader.graph.nodes:
            self.fail("migration 0007 missing: bots/migrations/0007_remove_voice_loop_fields.py")

        executor.migrate([MIGRATE_FROM])
        old_apps = executor.loader.project_state([MIGRATE_FROM]).apps
        self._populate(old_apps)
        before = _snapshot(old_apps, REMOVED_FIELDS)

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate([MIGRATE_TO])  # must finish without error (Req 1.9)
        new_apps = executor.loader.project_state([MIGRATE_TO]).apps
        after = _snapshot(new_apps, {})

        for name in MODEL_NAMES:
            with self.subTest(model=name):
                self.assertEqual(len(after[name]), len(before[name]))
                self.assertEqual(
                    [r["id"] for r in after[name]], [r["id"] for r in before[name]]
                )
                self.assertEqual(after[name], before[name])

        for name, fields in REMOVED_FIELDS.items():
            model = new_apps.get_model("bots", name)
            for field in fields:
                with self.subTest(model=name, field=field):
                    with self.assertRaises(FieldDoesNotExist):
                        model._meta.get_field(field)
