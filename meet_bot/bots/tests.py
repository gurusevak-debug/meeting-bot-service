from django.db import IntegrityError, transaction
from django.test import TestCase

from bots.models import Bot, Meeting, Participant, Utterance


class MeetingModelTests(TestCase):
    def test_object_id_generated_with_prefix(self):
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij")
        self.assertTrue(meeting.object_id.startswith("mtg_"))

    def test_object_ids_are_unique(self):
        m1 = Meeting.objects.create(meeting_url="https://meet.google.com/a")
        m2 = Meeting.objects.create(meeting_url="https://meet.google.com/b")
        self.assertNotEqual(m1.object_id, m2.object_id)

    def test_default_state_is_active(self):
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/a")
        self.assertEqual(meeting.state, Meeting.State.ACTIVE)


class BotModelTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc")

    def test_bot_object_id_prefix(self):
        bot = Bot.objects.create(meeting=self.meeting, role=Bot.Role.TRANSCRIBER)
        self.assertTrue(bot.object_id.startswith("bot_"))

    def test_default_state_is_ready(self):
        bot = Bot.objects.create(meeting=self.meeting, role=Bot.Role.LISTENER)
        self.assertEqual(bot.state, Bot.State.READY)

    def test_has_active_transcriber_toggles(self):
        from django.utils import timezone
        self.assertFalse(self.meeting.has_active_transcriber())
        # A transcriber only counts as active if it has a RECENT heartbeat.
        Bot.objects.create(
            meeting=self.meeting, role=Bot.Role.TRANSCRIBER, state=Bot.State.JOINED,
            last_heartbeat=timezone.now(),
        )
        self.assertTrue(self.meeting.has_active_transcriber())

    def test_stale_heartbeat_transcriber_is_not_active(self):
        from datetime import timedelta
        from django.utils import timezone
        # A transcriber whose process died (old heartbeat) must NOT count as active.
        Bot.objects.create(
            meeting=self.meeting, role=Bot.Role.TRANSCRIBER, state=Bot.State.JOINED,
            last_heartbeat=timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS + 5),
        )
        self.assertFalse(self.meeting.has_active_transcriber())

    def test_ended_transcriber_is_not_active(self):
        from django.utils import timezone
        Bot.objects.create(
            meeting=self.meeting, role=Bot.Role.TRANSCRIBER, state=Bot.State.ENDED,
            last_heartbeat=timezone.now(),
        )
        self.assertFalse(self.meeting.has_active_transcriber())


class ParticipantModelTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc")

    def test_unique_participant_per_meeting(self):
        Participant.objects.create(meeting=self.meeting, uuid="device-1")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Participant.objects.create(meeting=self.meeting, uuid="device-1")

    def test_same_uuid_allowed_in_different_meetings(self):
        other = Meeting.objects.create(meeting_url="https://meet.google.com/xyz")
        Participant.objects.create(meeting=self.meeting, uuid="device-1")
        Participant.objects.create(meeting=other, uuid="device-1")  # must NOT raise
        self.assertEqual(Participant.objects.filter(uuid="device-1").count(), 2)


class UtteranceModelTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc")
        self.participant = Participant.objects.create(
            meeting=self.meeting, uuid="device-1", full_name="Alice"
        )

    def test_create_utterance_and_relations(self):
        u = Utterance.objects.create(
            meeting=self.meeting,
            participant=self.participant,
            text="hello world",
            timestamp_ms=1000,
            duration_ms=500,
            source_uuid="device-1-1",
        )
        self.assertEqual(u.participant.full_name, "Alice")
        self.assertEqual(self.meeting.utterances.count(), 1)
        self.assertEqual(u.source, Utterance.Source.CLOSED_CAPTION)

    def test_source_uuid_is_unique(self):
        Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="a", timestamp_ms=1, source_uuid="dup",
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Utterance.objects.create(
                    meeting=self.meeting, participant=self.participant,
                    text="b", timestamp_ms=2, source_uuid="dup",
                )

    def test_utterances_ordered_by_timestamp(self):
        Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="second", timestamp_ms=2000, source_uuid="u2",
        )
        Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="first", timestamp_ms=1000, source_uuid="u1",
        )
        texts = list(self.meeting.utterances.values_list("text", flat=True))
        self.assertEqual(texts, ["first", "second"])


# ---------------------------------------------------------------------------
# API tests (Task 3)
#
# Pattern: `APITestCase` from DRF gives you `self.client`, a fake HTTP client
# that calls your views without needing a real running server. We:
#   1. Build some rows in setUp() (a Meeting, two Bots, a Participant, an Utterance)
#   2. Call an endpoint with self.client.get("/api/...")
#   3. Assert on response.status_code and response.json()
# ---------------------------------------------------------------------------
from rest_framework import status
from rest_framework.test import APITestCase


class MeetingApiTests(APITestCase):
    def setUp(self):
        # Every test in this class gets a fresh Meeting + Bots + Participant + Utterance,
        # because Django wraps each test in its own DB transaction and rolls it back after.
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/api-test")
        self.transcriber = Bot.objects.create(
            meeting=self.meeting, name="Transcriber Bot",
            role=Bot.Role.TRANSCRIBER, state=Bot.State.JOINED,
        )
        self.listener = Bot.objects.create(
            meeting=self.meeting, name="Listener Bot",
            role=Bot.Role.LISTENER, state=Bot.State.JOINED,
        )
        self.participant = Participant.objects.create(
            meeting=self.meeting, uuid="device-1", full_name="Alice"
        )
        self.utterance = Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="Hello everyone", timestamp_ms=1000, duration_ms=500,
            source_uuid="device-1-1",
        )

    def test_list_meetings_returns_created_meeting(self):
        response = self.client.get("/api/meetings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        object_ids = [row["object_id"] for row in response.json()]
        self.assertIn(self.meeting.object_id, object_ids)

    def test_retrieve_meeting_by_object_id(self):
        response = self.client.get(f"/api/meetings/{self.meeting.object_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["meeting_url"], "https://meet.google.com/api-test")
        # The numeric primary key must never appear in the response.
        self.assertNotIn("id", response.json())

    def test_meeting_transcript_returns_lines_with_speaker_and_text(self):
        response = self.client.get(f"/api/meetings/{self.meeting.object_id}/transcript/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        lines = response.json()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["speaker"], "Alice")
        self.assertEqual(lines[0]["text"], "Hello everyone")
        self.assertEqual(lines[0]["timestamp_ms"], 1000)

    def test_transcript_lines_are_ordered_by_timestamp(self):
        # Add an earlier utterance; the transcript must return it FIRST regardless
        # of creation order, because the API orders by timestamp_ms, not by id.
        Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="Actually said first", timestamp_ms=100, source_uuid="device-1-0",
        )
        response = self.client.get(f"/api/meetings/{self.meeting.object_id}/transcript/")
        texts = [line["text"] for line in response.json()]
        self.assertEqual(texts, ["Actually said first", "Hello everyone"])

    def test_unknown_meeting_returns_404(self):
        response = self.client.get("/api/meetings/mtg_does_not_exist/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_write_operations_are_not_allowed(self):
        # MeetingViewSet must be read-only: POST should NOT create a new meeting.
        response = self.client.post("/api/meetings/", {"meeting_url": "https://x"})
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)


class BotApiTests(APITestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/api-test-2")
        self.transcriber = Bot.objects.create(
            meeting=self.meeting, name="Transcriber Bot",
            role=Bot.Role.TRANSCRIBER, state=Bot.State.JOINED,
        )
        self.listener = Bot.objects.create(
            meeting=self.meeting, name="Listener Bot",
            role=Bot.Role.LISTENER, state=Bot.State.JOINED,
        )
        self.participant = Participant.objects.create(
            meeting=self.meeting, uuid="device-1", full_name="Bob"
        )
        Utterance.objects.create(
            meeting=self.meeting, participant=self.participant,
            text="Shared line", timestamp_ms=1000, source_uuid="device-1-1",
        )

    def test_retrieve_bot_exposes_meeting_object_id_not_pk(self):
        response = self.client.get(f"/api/bots/{self.transcriber.object_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["meeting"], self.meeting.object_id)
        self.assertEqual(body["role"], "transcriber")

    def test_bot_transcript_matches_meeting_transcript(self):
        # This is THE key rule from REQUIREMENT.md: the transcript belongs to the
        # Meeting. Every bot in that meeting must return the identical transcript.
        meeting_response = self.client.get(f"/api/meetings/{self.meeting.object_id}/transcript/")
        bot_response = self.client.get(f"/api/bots/{self.transcriber.object_id}/transcript/")
        self.assertEqual(meeting_response.json(), bot_response.json())

    def test_transcriber_and_listener_see_the_same_transcript(self):
        transcriber_response = self.client.get(
            f"/api/bots/{self.transcriber.object_id}/transcript/"
        )
        listener_response = self.client.get(
            f"/api/bots/{self.listener.object_id}/transcript/"
        )
        self.assertEqual(transcriber_response.json(), listener_response.json())

    def test_unknown_bot_returns_404(self):
        response = self.client.get("/api/bots/bot_does_not_exist/transcript/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
