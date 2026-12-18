"""Per-person proof: roster, clips, turn checks and the evidence download (spec task 9.1).

Covers Req 24.1-24.11. The provider is a fake, the WAV is generated here, and the auth
matrix is checked on every new endpoint.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from bots.models import (
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    ParticipantPresence,
    Recording,
    SpeakerEvent,
    SpeakerTurn,
    TranscriptLine,
    TurnCheck,
)
from bots.services.join import JoinRequest, join_meeting
from bots.test_audio_vad import build, write_wav
from bots.transcription import pipeline, turn_check as turn_check_mod
from bots.transcription.jobs import JobContext, JobQueue
from bots.transcription.providers.fake import FakeSpeechProvider

URL = "https://meet.google.com/evi-dence-abc"
SEGMENTS = [("quiet", 500), ("tone", 2000), ("quiet", 1000), ("tone", 1500)]


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
                   TRANSCRIPT_LLM_MODEL="m1", TRANSCRIPT_LLM_API_KEY="sk-test",
                   TURN_CHECK_MAX_PER_HOUR=60)
class EvidenceTestBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("boss", password="pw", is_staff=True)
        self.plain = User.objects.create_user("plain", password="pw")
        self.token = Token.objects.create(user=User.objects.create_user("api"))
        self.root = Path(tempfile.mkdtemp(prefix="meetbot-evidence-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=self.root)
        override.enable()
        self.addCleanup(override.disable)
        self.speech = FakeSpeechProvider(default="hello everyone")
        pipeline.set_provider_factories(speech=lambda: self.speech)
        self.addCleanup(pipeline.set_provider_factories, None, None)

        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot",
                                             title="Daily standup")).bot
        self.meeting = self.bot.meeting
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")
        self.quiet = Participant.objects.create(meeting=self.meeting, uuid="Quiet",
                                                full_name="Quiet Person")
        self.started = timezone.now() - timedelta(minutes=20)
        Meeting.objects.filter(pk=self.meeting.pk).update(
            state=Meeting.State.ENDED, started_at=self.started,
            ended_at=self.started + timedelta(minutes=10))
        self.meeting.refresh_from_db()
        self.recording = self._recording()
        self.version = self._version()
        self.turn = self._turn()

    # ---- fixtures ---------------------------------------------------------------------
    def _recording(self) -> Recording:
        relative = f"evi-dence-abc/{self.meeting.object_id}/rec.wav"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        write_wav(path, build(SEGMENTS))
        return Recording.objects.create(
            meeting=self.meeting, bot=self.bot, meeting_key=self.meeting.meeting_key,
            file_path=relative, state=Recording.State.COMPLETED, sample_rate=16000,
            channels=1, started_at=self.started, ended_at=self.started
            + timedelta(seconds=5), duration_ms=5000, size_bytes=path.stat().st_size,
            integrity=Recording.Integrity.OK, usable=Recording.Usable.YES,
            sha256="a" * 64, hashed_bytes=path.stat().st_size - 44)

    def _version(self) -> FinalTranscript:
        return FinalTranscript.objects.create(
            meeting=self.meeting, version=1, status=FinalTranscript.Status.COMPLETED,
            model="m1", prompt_version="p1", clock_origin=self.started,
            completed_at=timezone.now(), recording_ids=[self.recording.pk])

    def _turn(self) -> SpeakerTurn:
        Meeting.objects.filter(pk=self.meeting.pk).update(
            current_transcript=self.version)
        self.meeting.refresh_from_db()
        turn = SpeakerTurn.objects.create(
            final_transcript=self.version, participant=self.asha, label="Asha",
            recording=self.recording, turn_key="t1", start_ms=500, end_ms=2500,
            sources=["caption"], confidence=0.75, start_kind="snapped",
            end_kind="snapped", event_ids=[1, 2])
        TranscriptLine.objects.create(
            final_transcript=self.version, seq=1, start_ms=500, end_ms=2500,
            participant=self.asha, speaker_name="Asha", text="hello everyone",
            language="en", speaker_turn=turn, turn_ids=[turn.object_id])
        SpeakerEvent.objects.create(meeting=self.meeting, participant=self.asha,
                                     bot=self.bot, kind="caption_start",
                                     at_ms=int(self.started.timestamp() * 1000) + 600,
                                     name_seen="Asha", block_key="b1")
        ParticipantPresence.objects.create(
            meeting=self.meeting, participant=self.asha, bot=self.bot,
            joined_at=self.started, left_at=self.started + timedelta(minutes=9),
            joined_before_bot=True, source="panel")
        ParticipantPresence.objects.create(
            meeting=self.meeting, participant=self.quiet, bot=self.bot,
            joined_at=self.started, left_at=self.started + timedelta(minutes=5),
            source="panel")
        return turn

    # ---- helpers ----------------------------------------------------------------------
    def api(self, path: str, method: str = "get", **kwargs):
        client = Client(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        return getattr(client, method)(path, **kwargs)

    def people_path(self) -> str:
        return f"/api/meetings/{self.meeting.object_id}/people/"

    def turns_path(self) -> str:
        return f"/api/meetings/{self.meeting.object_id}/people/{self.asha.pk}/turns/"

    def clip_path(self) -> str:
        return f"/api/turns/{self.turn.object_id}/clip/"

    def check_path(self) -> str:
        return f"/api/turns/{self.turn.object_id}/check/"


class RosterTests(EvidenceTestBase):
    """Req 24.1."""

    def test_the_roster_lists_everyone_with_their_numbers(self):
        payload = self.api(self.people_path()).json()
        people = {row["name"]: row for row in payload["people"]}
        self.assertEqual(set(people), {"Asha", "Quiet Person"})
        asha = people["Asha"]
        self.assertEqual(asha["turns"], 1)
        self.assertEqual(asha["talk_ms"], 2000)
        self.assertEqual(asha["talk_share"], 1.0)
        self.assertEqual(asha["first_spoke_ms"], 500)
        self.assertEqual(asha["last_spoke_ms"], 2500)
        self.assertFalse(asha["never_spoke"])
        self.assertEqual(asha["presence_ms"], 9 * 60 * 1000)
        self.assertEqual(len(asha["presence_intervals"]), 1)
        self.assertTrue(asha["presence_intervals"][0]["joined_before_bot"])

    def test_someone_who_never_spoke_is_listed_as_such(self):
        payload = self.api(self.people_path()).json()
        quiet = [row for row in payload["people"] if row["name"] == "Quiet Person"][0]
        self.assertTrue(quiet["never_spoke"])
        self.assertEqual((quiet["turns"], quiet["talk_ms"]), (0, 0))
        self.assertEqual(quiet["presence_ms"], 5 * 60 * 1000)


class PersonTurnsTests(EvidenceTestBase):
    """Req 24.2, 24.9."""

    def test_turns_carry_their_lines_sources_and_clip_url(self):
        payload = self.api(self.turns_path()).json()
        self.assertEqual(len(payload["turns"]), 1)
        turn = payload["turns"][0]
        self.assertEqual(turn["turn"], self.turn.object_id)
        self.assertEqual(turn["sources"], ["caption"])
        self.assertEqual(turn["confidence"], 0.75)
        self.assertEqual(turn["duration_ms"], 2000)
        self.assertEqual([line["text"] for line in turn["lines"]], ["hello everyone"])
        self.assertEqual(turn["clip_url"], self.clip_path())
        self.assertTrue(turn["audio_available"])
        self.assertEqual(turn["checks"], [])

    def test_a_participant_of_another_meeting_is_404(self):
        other = join_meeting(JoinRequest(meeting_url="https://meet.google.com/oth-ermee-tng",
                                          name="Bot")).bot.meeting
        stranger = Participant.objects.create(meeting=other, uuid="X", full_name="X")
        response = self.api(
            f"/api/meetings/{self.meeting.object_id}/people/{stranger.pk}/turns/")
        self.assertEqual(response.status_code, 404)


class ClipTests(EvidenceTestBase):
    """Req 24.3, 24.4."""

    def test_the_clip_is_the_turn_plus_250_ms_each_side(self):
        response = self.api(self.clip_path())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "audio/wav")
        blob = b"".join(response.streaming_content)
        self.assertEqual(blob[:4], b"RIFF")
        # 500-250 .. 2500+250 = 2500 ms of 16-bit mono at 16 kHz, plus the 44-byte header.
        self.assertEqual(len(blob), 44 + int(2.5 * 16000) * 2)

    def test_the_range_comes_from_the_turn_not_the_query(self):
        response = self.api(self.clip_path() + "?start_ms=0&end_ms=5000")
        blob = b"".join(response.streaming_content)
        self.assertEqual(len(blob), 44 + int(2.5 * 16000) * 2)

    def test_a_deleted_audio_file_is_410(self):
        Recording.objects.filter(pk=self.recording.pk).update(
            audio_deleted_at=timezone.now())
        self.assertEqual(self.api(self.clip_path()).status_code, 410)

    def test_a_failed_integrity_check_refuses_the_clip(self):
        Recording.objects.filter(pk=self.recording.pk).update(
            integrity=Recording.Integrity.FAILED)
        self.assertEqual(self.api(self.clip_path()).status_code, 409)

    def test_a_missing_file_is_410(self):
        (self.root / self.recording.file_path).unlink()
        self.assertEqual(self.api(self.clip_path()).status_code, 410)

    def test_an_unknown_turn_is_404(self):
        self.assertEqual(self.api("/api/turns/trn_nope/clip/").status_code, 404)

    def test_the_auth_matrix(self):
        self.assertIn(Client().get(self.clip_path()).status_code, (401, 403))
        plain = Client()
        plain.force_login(self.plain)
        self.assertEqual(plain.get(self.clip_path()).status_code, 403)
        staff = Client()
        staff.force_login(self.staff)
        self.assertEqual(staff.get(self.clip_path()).status_code, 200)


class TurnCheckTests(EvidenceTestBase):
    """Req 24.5-24.8."""

    def run_job(self, job: Job) -> dict:
        return turn_check_mod.handle_check_turn(job, JobContext(job, JobQueue(),
                                                                 threading.Event()))

    def test_a_check_is_queued_and_run_without_prompt_or_keywords(self):
        response = self.api(self.check_path(), "post", data="{}",
                            content_type="application/json")
        self.assertEqual(response.status_code, 202)
        job = Job.objects.get(kind=Job.Kind.CHECK_TURN)
        self.run_job(job)
        check = TurnCheck.objects.get()
        self.assertEqual(check.text, "hello everyone")
        self.assertEqual(check.similarity, 1.0)
        self.assertFalse(check.differs)
        request = self.speech.calls[0]
        self.assertEqual(request.prompt, "")
        self.assertEqual(request.keywords, ())

    def test_a_different_text_flags_the_check(self):
        self.speech.default = "something entirely different was said here"
        job = turn_check_mod.enqueue(self.turn, "m1")
        self.run_job(job)
        check = TurnCheck.objects.get()
        self.assertTrue(check.differs)
        self.assertLess(check.similarity, turn_check_mod.SIMILARITY_THRESHOLD)

    def test_an_existing_check_is_returned_without_a_new_call(self):
        job = turn_check_mod.enqueue(self.turn, "m1")
        self.run_job(job)
        calls = len(self.speech.calls)
        response = self.api(self.check_path(), "post", data="{}",
                            content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["created"])
        self.assertEqual(len(self.speech.calls), calls)

    @override_settings(TURN_CHECK_MAX_PER_HOUR=1)
    def test_the_hourly_limit_gives_429(self):
        other = SpeakerTurn.objects.create(
            final_transcript=self.version, participant=self.asha, label="Asha",
            recording=self.recording, turn_key="t2", start_ms=3000, end_ms=4000,
            sources=["caption"], confidence=0.75)
        TurnCheck.objects.create(speaker_turn=other, model="m1", text="x",
                                  similarity=1.0)
        response = self.api(self.check_path(), "post", data="{}",
                            content_type="application/json")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["limit"], 1)

    def test_a_deleted_recording_is_recorded_as_such(self):
        Recording.objects.filter(pk=self.recording.pk).update(
            audio_deleted_at=timezone.now())
        job = turn_check_mod.enqueue(self.turn, "m1")
        self.run_job(job)
        check = TurnCheck.objects.get()
        self.assertEqual(check.reason, "audio_deleted")
        self.assertEqual(self.speech.calls, [])

    def test_similarity_is_word_based(self):
        self.assertEqual(turn_check_mod.similarity("Hello everyone!", "hello everyone"),
                         1.0)
        self.assertEqual(turn_check_mod.similarity("", ""), 1.0)
        self.assertEqual(turn_check_mod.similarity("hello", ""), 0.0)

    def test_stored_evidence_is_never_updated(self):
        """Req 24.10: a second check of the same turn and model writes nothing."""
        self.run_job(turn_check_mod.enqueue(self.turn, "m1"))
        check = TurnCheck.objects.get()
        created_at, text = check.created_at, check.text
        self.speech.default = "a completely different answer"
        Job.objects.filter(kind=Job.Kind.CHECK_TURN).update(status=Job.Status.DONE)
        second = turn_check_mod.enqueue(self.turn, "m1")
        with self.assertNumQueries(2):      # SELECT the turn, SELECT the existing check
            result = self.run_job(second)
        self.assertEqual(result["skipped"], "already_checked")
        self.assertEqual(TurnCheck.objects.count(), 1)
        check.refresh_from_db()
        self.assertEqual((check.text, check.created_at), (text, created_at))


class EvidenceDownloadTests(EvidenceTestBase):
    """Req 24.9, 24.10."""

    def test_the_evidence_json_has_every_part(self):
        payload = self.api(f"/api/meetings/{self.meeting.object_id}/evidence/").json()
        self.assertEqual(payload["meeting"], self.meeting.object_id)
        self.assertEqual(payload["title"], "Daily standup")
        self.assertEqual(payload["final_transcript"]["version"], 1)
        self.assertEqual(len(payload["roster"]), 2)
        self.assertEqual(len(payload["speaker_events"]), 1)
        self.assertEqual(len(payload["speaker_turns"]), 1)
        self.assertEqual(payload["speaker_turns"][0]["event_ids"], [1, 2])
        self.assertEqual(len(payload["recordings"]), 1)
        self.assertEqual(payload["recordings"][0]["sha256"], "a" * 64)
        self.assertTrue(payload["evidence_hold"])

    def test_the_auth_matrix(self):
        path = f"/api/meetings/{self.meeting.object_id}/evidence/"
        self.assertIn(Client().get(path).status_code, (401, 403))
        plain = Client()
        plain.force_login(self.plain)
        self.assertEqual(plain.get(path).status_code, 403)
        staff = Client()
        staff.force_login(self.staff)
        self.assertEqual(staff.get(path).status_code, 200)


class DashboardEvidenceTests(EvidenceTestBase):
    """Req 24.1, 24.2, 24.11 and the evidence-hold toggle (Req 26.3)."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.client.force_login(self.staff)

    def test_the_people_tab_shows_the_roster(self):
        body = self.client.get(
            f"/dashboard/meetings/{self.meeting.object_id}/?tab=people").content.decode()
        self.assertIn("Asha", body)
        self.assertIn("Quiet Person", body)
        self.assertIn("never spoke", body)
        self.assertIn("Evidence hold is", body)

    def test_the_person_page_plays_turns_and_offers_a_check(self):
        body = self.client.get(
            f"/dashboard/meetings/{self.meeting.object_id}/people/{self.asha.pk}/"
        ).content.decode()
        self.assertIn("hello everyone", body)
        self.assertIn(self.clip_path(), body)
        self.assertIn("Check against the audio", body)
        self.assertIn("<audio", body)

    def test_a_turn_check_can_be_queued_from_the_person_page(self):
        response = self.client.post(
            f"/dashboard/meetings/{self.meeting.object_id}/check-turn/",
            {"turn": self.turn.object_id, "participant": self.asha.pk}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.CHECK_TURN).exists())
        self.assertIn("Turn check job", response.content.decode())

    def test_a_turn_of_another_meeting_is_refused(self):
        other = join_meeting(JoinRequest(
            meeting_url="https://meet.google.com/oth-ermee-tng", name="Bot")).bot.meeting
        version = FinalTranscript.objects.create(
            meeting=other, version=1, status=FinalTranscript.Status.COMPLETED)
        stranger = SpeakerTurn.objects.create(
            final_transcript=version, recording=self.recording, start_ms=0, end_ms=100,
            label="X", confidence=0.5)
        response = self.client.post(
            f"/dashboard/meetings/{self.meeting.object_id}/check-turn/",
            {"turn": stranger.object_id}, follow=True)
        self.assertIn("does not belong to this occurrence", response.content.decode())
        self.assertFalse(Job.objects.filter(kind=Job.Kind.CHECK_TURN).exists())

    def test_the_evidence_hold_toggle_is_logged(self):
        from bots.models import MeetingAuditLog

        response = self.client.post(
            f"/dashboard/meetings/{self.meeting.object_id}/evidence-hold/",
            {"evidence_hold": "0"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.meeting.refresh_from_db()
        self.assertFalse(self.meeting.evidence_hold)
        log = MeetingAuditLog.objects.get(meeting=self.meeting, action="evidence_hold")
        self.assertEqual(log.user_id, self.staff.pk)
        self.assertEqual(log.detail["evidence_hold"], False)
