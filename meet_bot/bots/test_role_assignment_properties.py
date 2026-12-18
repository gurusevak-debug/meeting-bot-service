"""
Property test for role assignment (livekit-only-voice spec, Property 2).

Property 2: Role is independent of can_speak.
For any meeting state, a request with can_speak=True and a request with can_speak=False
are assigned the same role.

**Validates: Requirements 3.7**

Seeded meeting states are generated with stdlib random (no hypothesis). Each state is
built against the real ORM, then both requests run inside their own savepoint that is
forced to roll back, so the second trial sees exactly the same state as the first.
"""

import random
from datetime import timedelta

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from bots.bot_controller.bot_controller import elect_and_create_bot
from bots.models import Bot, Meeting
from bots.recordings import meeting_storage_key
from bots.services.join import JoinRequest, join_meeting

NUM_SEEDS = 200
MEETING_URL = "https://meet.google.com/abc-defg-hij"

# Heartbeat offsets (seconds in the past). 0 and 30 are live; 120 / 3600 are stale
# (beyond Bot.HEARTBEAT_TIMEOUT_SECONDS); None means "never sent a heartbeat".
LIVE_OFFSETS = [0, 30]
STALE_OFFSETS = [120, 3600, None]


class _Rollback(Exception):
    """Sentinel raised to undo one trial's writes."""


def _heartbeat(offset: int | None):
    return None if offset is None else timezone.now() - timedelta(seconds=offset)


def _is_live(state: str, offset: int | None) -> bool:
    return state in (Bot.State.READY, Bot.State.JOINING, Bot.State.JOINED) and offset in LIVE_OFFSETS


def _build_state(rng: random.Random) -> None:
    """
    Build a random meeting state for MEETING_URL with NO live speaking bot.

    A live speaking bot would make the can_speak=True request raise SpeakingBotConflict
    (Req 3.1), leaving no role to compare, so can_speak bots are only ever non-live.
    """
    # Optionally some ended meetings for the same URL (must not influence the role).
    for _ in range(rng.randint(0, 2)):
        ended = Meeting.objects.create(meeting_url=MEETING_URL, state=Meeting.State.ENDED)
        _add_bots(rng, ended)
    # Optionally an active meeting (otherwise elect_and_create_bot creates one).
    if rng.random() < 0.8:
        active = Meeting.objects.create(meeting_url=MEETING_URL, state=Meeting.State.ACTIVE)
        _add_bots(rng, active)
    # Optionally a different URL's active meeting with a live transcriber (must not leak).
    if rng.random() < 0.3:
        other = Meeting.objects.create(
            meeting_url="https://meet.google.com/zzz-zzzz-zzz", state=Meeting.State.ACTIVE
        )
        Bot.objects.create(meeting=other, role=Bot.Role.TRANSCRIBER, last_heartbeat=_heartbeat(0))


def _add_bots(rng: random.Random, meeting: Meeting) -> None:
    for _ in range(rng.randint(0, 5)):
        state = rng.choice(list(Bot.State.values))
        offset = rng.choice(LIVE_OFFSETS + STALE_OFFSETS)
        can_speak = rng.random() < 0.4
        if can_speak and _is_live(state, offset):
            offset = rng.choice(STALE_OFFSETS)  # keep the speaking claim free
        Bot.objects.create(
            meeting=meeting,
            role=rng.choice(list(Bot.Role.values)),
            state=state,
            can_speak=can_speak,
            last_heartbeat=_heartbeat(offset),
        )


def _role_for(can_speak: bool) -> tuple[str | None, str | None]:
    """Run one request in a savepoint, capture (role, occurrence outcome), then roll back.

    The wrapper and the Join_Service must agree, so both are exercised: the role comes from
    `elect_and_create_bot`, the outcome from `join_meeting` on the same state.
    """
    role = outcome = None
    try:
        with transaction.atomic():
            role = elect_and_create_bot(MEETING_URL, name="Probe", can_speak=can_speak).role
            raise _Rollback
    except _Rollback:
        pass
    try:
        with transaction.atomic():
            result = join_meeting(JoinRequest(MEETING_URL, name="Probe", can_speak=can_speak))
            if result.bot.role != role:
                raise AssertionError(f"join_meeting gave {result.bot.role}, wrapper gave {role}")
            outcome = result.outcome
            raise _Rollback
    except _Rollback:
        pass
    return role, outcome


class RoleIndependentOfCanSpeakPropertyTest(TestCase):
    """Property 2: Role is independent of can_speak (Req 3.7)."""

    def test_role_same_for_can_speak_true_and_false(self) -> None:
        for seed in range(NUM_SEEDS):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                with transaction.atomic():
                    _build_state(rng)
                    bots_before = Bot.objects.count()
                    meetings_before = Meeting.objects.count()
                    active = Meeting.objects.filter(
                        meeting_key=meeting_storage_key(MEETING_URL), state=Meeting.State.ACTIVE
                    ).first()
                    # Precondition: no live speaking bot, so the speaking request can't conflict.
                    self.assertTrue(active is None or active.live_speaking_bot() is None)

                    role_speaking = _role_for(can_speak=True)
                    # Rollback really restored the state before the second trial.
                    self.assertEqual(Bot.objects.count(), bots_before)
                    self.assertEqual(Meeting.objects.count(), meetings_before)
                    role_silent = _role_for(can_speak=False)

                    self.assertIn(role_speaking[0], Bot.Role.values)
                    self.assertIn(role_speaking[1], ("created", "joined", "reopened"))
                    # Same role AND same occurrence outcome, whatever can_speak says.
                    self.assertEqual(role_speaking, role_silent)
                    transaction.set_rollback(True)  # clean slate for the next seed
