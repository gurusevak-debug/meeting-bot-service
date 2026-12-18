"""Join options and the join response, completed (spec task 7.7; Req 17.3-17.5, 18.8).

Checks the pieces that only became testable once the Transcript_API existed: the warning
when the API key is missing, `post_process=false` storing one `skipped` version, and that
every URL in the join response resolves to a real endpoint (the Dashboard URL arrives with
group 8, so it is checked as a path shape only).
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import Resolver404, resolve
from django.utils import timezone
from rest_framework.authtoken.models import Token

from bots.models import Bot, FinalTranscript, Job, Meeting
from bots.services.join import JoinRequest, join_meeting, join_response_urls
from bots.transcription import sweeper

URL = "https://meet.google.com/joi-nopts-abc"


class JoinWarningTests(TestCase):
    @override_settings(TRANSCRIPT_LLM_API_KEY="", TRANSCRIPT_ENABLED=True)
    def test_a_missing_api_key_is_a_warning_not_a_refusal(self):
        result = join_meeting(JoinRequest(meeting_url=URL, name="Bot"))
        self.assertTrue(result.bot.pk)
        self.assertTrue(any("post_processing" in warning for warning in result.warnings))
        self.assertTrue(any("TRANSCRIPT_LLM_API_KEY" in warning
                            for warning in result.warnings))

    @override_settings(TRANSCRIPT_LLM_API_KEY="sk-set", TRANSCRIPT_ENABLED=True)
    def test_no_warning_when_the_key_is_set(self):
        self.assertEqual(join_meeting(JoinRequest(meeting_url=URL, name="Bot")).warnings,
                         ())

    @override_settings(TRANSCRIPT_LLM_API_KEY="")
    def test_no_warning_when_post_processing_is_off(self):
        result = join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                           post_process=False))
        self.assertEqual(result.warnings, ())


class PostProcessOffTests(TestCase):
    @override_settings(TRANSCRIPT_ENABLED=True)
    def test_the_finish_check_stores_one_skipped_version_and_no_job(self):
        bot = join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                        post_process=False)).bot
        meeting = bot.meeting
        self.assertFalse(meeting.post_process)
        # The finish check only decides once no bot of the occurrence is live any more.
        Bot.objects.filter(pk=bot.pk).update(state=Bot.State.ENDED,
                                             end_reason=Bot.EndReason.MEETING_ENDED)
        self.assertIsNone(sweeper.run_finish_check(meeting, timezone.now()))
        version = FinalTranscript.objects.get(meeting=meeting)
        self.assertEqual((version.status, version.reason),
                         (FinalTranscript.Status.SKIPPED, sweeper.SKIPPED_DISABLED_REASON))
        self.assertFalse(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).exists())

    @override_settings(TRANSCRIPT_ENABLED=True)
    def test_a_manual_reprocess_is_still_allowed(self):
        meeting = join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                            post_process=False)).bot.meeting
        User = get_user_model()
        token = Token.objects.create(user=User.objects.create_user("api2"))
        client = Client(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = client.post(f"/api/meetings/{meeting.object_id}/reprocess/", data="{}",
                               content_type="application/json")
        self.assertEqual(response.status_code, 202)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).exists())


class JoinResponseUrlTests(TestCase):
    def setUp(self):
        self.meeting = join_meeting(JoinRequest(meeting_url=URL, name="Bot")).bot.meeting

    def test_every_api_url_in_the_response_resolves(self):
        urls = join_response_urls(self.meeting)
        for name, path in urls.items():
            with self.subTest(name=name):
                if path.startswith("/api/"):
                    self.assertIsNotNone(resolve(path))
                    continue
                # The Dashboard arrives with group 8; its path shape is fixed here.
                self.assertTrue(path.startswith("/dashboard/"), path)

    def test_the_join_api_returns_the_occurrence_fields(self):
        User = get_user_model()
        token = Token.objects.create(user=User.objects.create_user("api3"))
        client = Client(HTTP_AUTHORIZATION=f"Token {token.key}")
        with mock.patch("bots.views.spawn_bot_process"):
            response = client.post("/api/bots/join/", data={
                "meeting_url": URL, "name": "Bot", "title": "Standup",
                "translate_to": ["hi"], "language_hints": ["hi", "en"]},
                content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        for field in ("meeting", "title", "occurrence_date", "occurrence_index",
                      "occurrence_outcome", "warnings", "final_transcript_url",
                      "best_transcript_url", "processing_url", "dashboard_url"):
            self.assertIn(field, payload)
        self.assertEqual(payload["title"], "Standup")
        for key in ("final_transcript_url", "best_transcript_url", "processing_url"):
            self.assertIsNotNone(resolve(payload[key]))

    def test_an_invalid_language_is_rejected_with_400(self):
        User = get_user_model()
        token = Token.objects.create(user=User.objects.create_user("api4"))
        client = Client(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = client.post("/api/bots/join/", data={
            "meeting_url": URL, "translate_to": ["xx"]},
            content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("translate_to", response.json())
