"""Transcript_API endpoints (spec tasks 7.1, 7.2, 7.7; Req 14, 18, 22).

Covers the auth matrix (anonymous, token, staff session, non-staff session, CSRF), the
occurrences list with its filters and pagination, final/best transcript, processing,
reprocess, translations, export, and that the old caption endpoints are untouched.
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    SpeakerTurn,
    TranscriptLine,
    Translation,
    TranslationLine,
    Utterance,
)
from bots.services.join import JoinRequest, join_meeting

URL = "https://meet.google.com/api-trans-abc"


# Fast hashing: these suites create users in every setUp, and the hash is not what
# they test.
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TranscriptApiTestBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("boss", password="x", is_staff=True)
        self.plain = User.objects.create_user("plain", password="x")
        self.token = Token.objects.create(user=User.objects.create_user("api"))
        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot")).bot
        self.meeting = self.bot.meeting
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")
        Meeting.objects.filter(pk=self.meeting.pk).update(
            title="Daily standup", state=Meeting.State.ENDED,
            started_at=timezone.now() - timedelta(minutes=30),
            ended_at=timezone.now() - timedelta(minutes=5))
        self.meeting.refresh_from_db()

    # ---- helpers ----------------------------------------------------------------------
    def api(self, path: str, method: str = "get", **kwargs):
        client = Client(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        return getattr(client, method)(path, **kwargs)

    def path(self, name: str) -> str:
        return f"/api/meetings/{self.meeting.object_id}/{name}/"

    def make_version(self, status=FinalTranscript.Status.COMPLETED, version=1,
                     current=True, lines=(("Asha", "hello everyone", "en"),)):
        final = FinalTranscript.objects.create(
            meeting=self.meeting, version=version, status=status,
            provider="fake", model="m1", languages=["en"],
            speaker_source=FinalTranscript.SpeakerSource.EVENTS,
            speaker_timeline_available=True, clock_origin=self.meeting.started_at,
            completed_at=timezone.now())
        for index, (speaker, text, language) in enumerate(lines, start=1):
            TranscriptLine.objects.create(
                final_transcript=final, seq=index, start_ms=index * 1000,
                end_ms=index * 1000 + 800, participant=self.asha, speaker_name=speaker,
                text=text, language=language)
        if current:
            Meeting.objects.filter(pk=self.meeting.pk).update(current_transcript=final)
            self.meeting.refresh_from_db()
        return final


class AuthMatrixTests(TranscriptApiTestBase):
    def test_anonymous_is_refused(self):
        for path in ("/api/occurrences/", self.path("final-transcript"),
                     self.path("best-transcript"), self.path("processing")):
            with self.subTest(path=path):
                self.assertIn(Client().get(path).status_code, (401, 403))

    def test_a_token_is_accepted(self):
        self.assertEqual(self.api("/api/occurrences/").status_code, 200)

    def test_a_staff_session_is_accepted(self):
        client = Client()
        client.force_login(self.staff)
        self.assertEqual(client.get("/api/occurrences/").status_code, 200)

    def test_a_non_staff_session_is_refused(self):
        client = Client()
        client.force_login(self.plain)
        self.assertEqual(client.get("/api/occurrences/").status_code, 403)

    def test_a_session_post_without_csrf_is_refused(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        response = client.post(self.path("reprocess"), data="{}",
                               content_type="application/json")
        self.assertEqual(response.status_code, 403)

    def test_the_caption_endpoints_stay_open(self):
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption", timestamp_ms=10, duration_ms=5,
                                 source_uuid="u1")
        response = Client().get(f"/api/meetings/{self.meeting.object_id}/transcript/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["text"], "caption")
        meeting_response = Client().get(f"/api/meetings/{self.meeting.object_id}/")
        self.assertEqual(meeting_response.status_code, 200)
        self.assertNotIn("title", meeting_response.json())      # Req 18.8


class OccurrencesListTests(TranscriptApiTestBase):
    def test_occurrences_of_one_link_newest_first(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(state=Meeting.State.ENDED)
        second = join_meeting(JoinRequest(meeting_url=URL + "?authuser=0",
                                          name="Bot 2")).bot.meeting
        response = self.api(f"/api/occurrences/?meeting_url={URL}")
        self.assertEqual(response.status_code, 200)
        ids = [row["object_id"] for row in response.json()["results"]]
        self.assertEqual(ids, [second.object_id, self.meeting.object_id])
        row = response.json()["results"][1]
        self.assertEqual(row["title"], "Daily standup")
        self.assertEqual(row["occurrence_index"], 1)
        self.assertIn("final_transcript", row["urls"])

    def test_filters_by_date(self):
        date = self.meeting.occurrence_date.isoformat()
        self.assertEqual(len(self.api(f"/api/occurrences/?date={date}").json()["results"]),
                         1)
        other = (self.meeting.occurrence_date + timedelta(days=1)).isoformat()
        self.assertEqual(self.api(f"/api/occurrences/?date={other}").json()["count"], 0)

    def test_filters_by_from_and_to(self):
        date = self.meeting.occurrence_date
        response = self.api(f"/api/occurrences/?from={date.isoformat()}"
                            f"&to={date.isoformat()}")
        self.assertEqual(response.json()["count"], 1)

    def test_a_bad_date_is_rejected(self):
        self.assertEqual(self.api("/api/occurrences/?date=01-02-2026").status_code, 400)

    def test_the_list_is_paginated(self):
        payload = self.api("/api/occurrences/?page_size=1").json()
        self.assertIn("count", payload)
        self.assertIn("results", payload)

    def test_the_status_reflects_the_transcript(self):
        self.make_version()
        row = self.api(f"/api/occurrences/?meeting_url={URL}").json()["results"][0]
        self.assertEqual(row["status"], "completed")

    def test_a_queued_job_shows_processing(self):
        from bots.transcription.jobs import JobQueue

        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        row = self.api(f"/api/occurrences/?meeting_url={URL}").json()["results"][0]
        self.assertEqual(row["status"], "processing")


class FinalTranscriptEndpointTests(TranscriptApiTestBase):
    def test_the_current_version_and_its_lines(self):
        self.make_version()
        payload = self.api(self.path("final-transcript")).json()
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(len(payload["lines"]), 1)
        line = payload["lines"][0]
        self.assertEqual(set(line), {"seq", "start_ms", "end_ms", "speaker", "participant",
                                     "is_bot", "text", "language", "attribution", "turn",
                                     "overlapping", "suspect"})
        self.assertIsNotNone(payload["clock_origin"])

    def test_a_version_can_be_chosen(self):
        self.make_version(version=1, current=False, lines=(("Asha", "old text", "en"),))
        self.make_version(version=2, lines=(("Asha", "new text", "en"),))
        payload = self.api(self.path("final-transcript") + "?version=1").json()
        self.assertEqual(payload["lines"][0]["text"], "old text")

    def test_404_carries_the_status_and_reason(self):
        FinalTranscript.objects.create(meeting=self.meeting, version=1,
                                        status=FinalTranscript.Status.FAILED,
                                        reason="no_recording")
        response = self.api(self.path("final-transcript"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["status"], "failed")
        self.assertEqual(response.json()["reason"], "no_recording")

    def test_a_translation_can_be_requested(self):
        version = self.make_version()
        translation = Translation.objects.create(
            final_transcript=version, language="hi",
            status=Translation.Status.COMPLETED, model="t1",
            completed_at=timezone.now())
        line = TranscriptLine.objects.get(final_transcript=version)
        TranslationLine.objects.create(translation=translation, line=line,
                                        text="सब लोग नमस्ते")
        payload = self.api(self.path("final-transcript") + "?lang=hi").json()
        self.assertEqual(payload["lines"][0]["text"], "सब लोग नमस्ते")
        self.assertEqual(payload["lines"][0]["speaker"], "Asha")
        self.assertEqual(payload["available_translations"], ["hi"])

    def test_a_missing_translation_is_404(self):
        self.make_version()
        self.assertEqual(self.api(self.path("final-transcript") + "?lang=hi").status_code,
                         404)


class BestTranscriptTests(TranscriptApiTestBase):
    def test_the_final_transcript_wins(self):
        self.make_version()
        payload = self.api(self.path("best-transcript")).json()
        self.assertEqual(payload["source"], "final")
        self.assertEqual(payload["lines"][0]["text"], "hello everyone")
        self.assertFalse(payload["final_expected"])

    def test_captions_are_the_fallback(self):
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption line", timestamp_ms=1000, duration_ms=500,
                                 source_uuid="u1")
        payload = self.api(self.path("best-transcript")).json()
        self.assertEqual(payload["source"], "captions")
        self.assertEqual(payload["lines"][0]["text"], "caption line")
        self.assertEqual(payload["lines"][0]["speaker"], "Asha")

    def test_final_expected_while_a_job_waits(self):
        from bots.transcription.jobs import JobQueue

        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        self.assertTrue(self.api(self.path("best-transcript")).json()["final_expected"])


class ProcessingEndpointTests(TranscriptApiTestBase):
    def test_jobs_progress_and_versions(self):
        from bots.transcription.jobs import JobQueue

        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        JobQueue().progress(job, phase="transcribing", units_total=4)
        self.make_version()
        payload = self.api(self.path("processing")).json()
        self.assertTrue(payload["final_expected"])
        self.assertEqual(payload["current_version"], 1)
        kinds = [row["kind"] for row in payload["jobs"]]
        self.assertIn(Job.Kind.TRANSCRIBE_MEETING, kinds)
        transcribe = [row for row in payload["jobs"]
                      if row["kind"] == Job.Kind.TRANSCRIBE_MEETING][0]
        self.assertEqual(transcribe["progress"]["phase"], "transcribing")
        self.assertIn("unit_counts", payload)


class ReprocessEndpointTests(TranscriptApiTestBase):
    def test_202_queues_one_job(self):
        response = self.api(self.path("reprocess"), "post",
                            data=json.dumps({"reuse_unit_results": True}),
                            content_type="application/json")
        self.assertEqual(response.status_code, 202)
        job = Job.objects.get(kind=Job.Kind.TRANSCRIBE_MEETING)
        self.assertTrue(job.payload["reuse_unit_results"])
        self.assertEqual(response.json()["job"], job.pk)

    def test_409_when_a_job_is_active(self):
        from bots.transcription.jobs import JobQueue

        existing = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        response = self.api(self.path("reprocess"), "post", data="{}",
                            content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["job"], existing.pk)

    def test_409_while_recording(self):
        from bots.models import Recording

        Recording.objects.create(meeting=self.meeting, bot=self.bot,
                                 meeting_key=self.meeting.meeting_key, file_path="a.wav",
                                 state=Recording.State.RECORDING, sample_rate=16000,
                                 channels=1, started_at=timezone.now())
        Bot.objects.filter(pk=self.bot.pk).update(state=Bot.State.JOINED,
                                                  role=Bot.Role.TRANSCRIBER,
                                                  last_heartbeat=timezone.now())
        response = self.api(self.path("reprocess"), "post", data="{}",
                            content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "recording_in_progress")


class ExportEndpointTests(TranscriptApiTestBase):
    def test_txt_download_has_a_file_name_and_header(self):
        self.make_version()
        response = self.api(self.path("export") + "?format=txt")
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment; filename=", response["Content-Disposition"])
        body = response.content.decode()
        self.assertIn("Title: Daily standup", body)
        self.assertIn("hello everyone", body)

    def test_every_format_is_served(self):
        self.make_version()
        for fmt, needle in (("txt", "hello everyone"), ("md", "# Daily standup"),
                            ("srt", "-->"), ("json", '"lines"')):
            with self.subTest(fmt=fmt):
                response = self.api(self.path("export") + f"?format={fmt}")
                self.assertEqual(response.status_code, 200)
                self.assertIn(needle, response.content.decode())

    def test_an_unknown_format_is_rejected(self):
        self.assertEqual(self.api(self.path("export") + "?format=pdf").status_code, 400)

    def test_captions_are_exported_as_a_draft(self):
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption line", timestamp_ms=0, duration_ms=100,
                                 source_uuid="u1")
        response = self.api(self.path("export") + "?format=txt")
        self.assertIn("captions-draft", response["Content-Disposition"])
        self.assertIn("captions (draft)", response.content.decode())


@override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"])
class TranslationEndpointTests(TranscriptApiTestBase):
    def test_a_job_is_queued(self):
        self.make_version()
        with override_settings(TRANSCRIPT_TEXT_MODEL="gpt-text"):
            response = self.api(self.path("translations"), "post",
                                data=json.dumps({"language": "hi"}),
                                content_type="application/json")
        self.assertEqual(response.status_code, 202)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.TRANSLATE).exists())

    def test_an_existing_translation_is_returned_without_a_job(self):
        version = self.make_version()
        Translation.objects.create(final_transcript=version, language="hi",
                                    status=Translation.Status.COMPLETED,
                                    completed_at=timezone.now())
        with override_settings(TRANSCRIPT_TEXT_MODEL="gpt-text"):
            response = self.api(self.path("translations"), "post",
                                data=json.dumps({"language": "hi"}),
                                content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["created"])
        self.assertFalse(Job.objects.filter(kind=Job.Kind.TRANSLATE).exists())

    def test_an_invalid_language_is_400(self):
        self.make_version()
        response = self.api(self.path("translations"), "post",
                            data=json.dumps({"language": "xx"}),
                            content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("xx", response.json()["detail"])

    def test_a_missing_text_model_is_503(self):
        self.make_version()
        with override_settings(TRANSCRIPT_TEXT_MODEL=""):
            response = self.api(self.path("translations"), "post",
                                data=json.dumps({"language": "hi"}),
                                content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["setting"], "TRANSCRIPT_TEXT_MODEL")

    def test_no_transcript_yet_is_404(self):
        with override_settings(TRANSCRIPT_TEXT_MODEL="gpt-text"):
            response = self.api(self.path("translations"), "post",
                                data=json.dumps({"language": "hi"}),
                                content_type="application/json")
        self.assertEqual(response.status_code, 404)


class UnknownMeetingTests(TranscriptApiTestBase):
    def test_every_endpoint_404s_for_an_unknown_meeting(self):
        for name in ("final-transcript", "best-transcript", "processing", "export"):
            with self.subTest(name=name):
                self.assertEqual(self.api(f"/api/meetings/mtg_nope/{name}/").status_code,
                                 404)
        for name in ("reprocess", "translations"):
            with self.subTest(name=name):
                response = self.api(f"/api/meetings/mtg_nope/{name}/", "post", data="{}",
                                    content_type="application/json")
                self.assertEqual(response.status_code, 404)
