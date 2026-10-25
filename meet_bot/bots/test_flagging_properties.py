"""Property test: bot participant flagging is idempotent (design Property 10).

Seeded generator (stdlib random, fixed seeds) builds random pre-existing participant sets,
then calls flag_bot_participant k = 1..5 times and checks the outcome after every call.

**Validates: Requirements 2.7, 2.8**
"""

import random

from django.test import TestCase

from bots.bot_controller.transcript_store import flag_bot_participant
from bots.models import Meeting, Participant

SEEDS = range(40)
DISPLAY_NAME = "Meet Bot"
HUMAN_NAMES = ["Alice", "Bob", "Carol", "Dan", "Meet Bot 2", "meet bot", None]
FIELDS = ("id", "meeting_id", "uuid", "full_name", "is_host", "is_bot", "updated_at")


def _snapshot() -> dict[int, tuple]:
    """Every participant row (all meetings), keyed by pk, with the fields we compare."""
    return {row[0]: row for row in Participant.objects.order_by("pk").values_list(*FIELDS)}


def _matches(row: tuple) -> bool:
    return row[2] == DISPLAY_NAME or row[3] == DISPLAY_NAME


def _populate(rng: random.Random, meeting: Meeting, other: Meeting) -> None:
    """Random mix of matching / unrelated rows; (meeting, uuid) stays unique."""
    counter = 0

    def fresh_uuid() -> str:
        nonlocal counter
        counter += 1
        return f"dev-{counter}"

    def add(target: Meeting, uuid: str, full_name: str | None) -> None:
        Participant.objects.create(meeting=target, uuid=uuid, full_name=full_name,
                                   is_bot=rng.random() < 0.4, is_host=rng.random() < 0.2)

    # At most one row per meeting may have uuid == display name (unique constraint).
    uuid_kind = rng.choice(["none", "uuid_only", "both"])
    if uuid_kind == "uuid_only":
        add(meeting, DISPLAY_NAME, rng.choice(HUMAN_NAMES))
    elif uuid_kind == "both":
        add(meeting, DISPLAY_NAME, DISPLAY_NAME)
    for _ in range(rng.randint(0, 3)):  # full_name == display name, device-id uuid
        add(meeting, fresh_uuid(), DISPLAY_NAME)
    for _ in range(rng.randint(0, 4)):  # unrelated humans
        add(meeting, fresh_uuid(), rng.choice(HUMAN_NAMES))
    # Another meeting with matching and unrelated rows: must never be touched.
    if rng.random() < 0.5:
        add(other, DISPLAY_NAME, rng.choice([DISPLAY_NAME, None]))
    for _ in range(rng.randint(0, 3)):
        add(other, fresh_uuid(), rng.choice(HUMAN_NAMES + [DISPLAY_NAME]))


class FlagBotParticipantIdempotenceProperty(TestCase):
    """Property 10: k calls leave the same rows, every match flagged, nothing else changed."""

    def test_flagging_is_idempotent(self) -> None:
        for seed in SEEDS:
            for k in range(1, 6):
                with self.subTest(seed=seed, k=k):
                    self._check(seed, k)

    def _check(self, seed: int, k: int) -> None:
        rng = random.Random(seed * 10 + k)
        meeting = Meeting.objects.create(meeting_url=f"https://meet.google.com/p10-{seed}-{k}")
        other = Meeting.objects.create(meeting_url=f"https://meet.google.com/p10o-{seed}-{k}")
        _populate(rng, meeting, other)
        before = _snapshot()
        had_match = any(r[1] == meeting.id and _matches(r) for r in before.values())

        returned = flag_bot_participant(meeting, DISPLAY_NAME)
        after_first = _snapshot()
        self._assert_first_call(before, after_first, meeting, had_match, returned)

        for _ in range(k - 1):
            flag_bot_participant(meeting, DISPLAY_NAME)
            self.assertEqual(_snapshot(), after_first)

        Participant.objects.filter(meeting__in=[meeting, other]).delete()

    def _assert_first_call(self, before: dict, after: dict, meeting: Meeting,
                           had_match: bool, returned: Participant) -> None:
        new_ids = set(after) - set(before)
        self.assertEqual(set(before) - set(after), set(), "no row may be deleted")
        self.assertEqual(len(new_ids), 0 if had_match else 1)
        for pk, row in after.items():
            in_meeting_match = row[1] == meeting.id and _matches(row)
            if in_meeting_match:
                self.assertTrue(row[5], f"matching row not flagged: {row}")
            if pk in new_ids:
                self.assertEqual((row[1], row[2], row[3], row[5]),
                                 (meeting.id, DISPLAY_NAME, DISPLAY_NAME, True))
                continue
            old = before[pk]
            if in_meeting_match:
                # Only is_bot may change on a matching row (updated_at is untouched by update()).
                self.assertEqual(row[:5] + row[6:], old[:5] + old[6:])
            else:
                self.assertEqual(row, old, "unrelated / other-meeting row changed")
        self.assertEqual(returned.meeting_id, meeting.id)
        self.assertTrue(Participant.objects.get(pk=returned.pk).is_bot)
