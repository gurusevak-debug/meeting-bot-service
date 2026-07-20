from unittest import mock

from rest_framework.test import APITestCase

from bots.models import Bot
from bots.signing import verify_access_token
from bots.test_auth_helpers import authenticate


class JoinApiTests(APITestCase):
    def setUp(self):
        # Every test in this class calls join(), which is protected since P4 — log in first.
        authenticate(self.client)

    @mock.patch("bots.views.spawn_bot_process")   # don't actually start a bot
    def test_join_creates_bot_and_returns_urls(self, mock_spawn):
        r = self.client.post(
            "/api/bots/join/",
            {"meeting_url": "https://meet.google.com/abc-defg-hij", "name": "API Bot"},
            format="json",
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Bot.objects.count(), 1)
        self.assertTrue(mock_spawn.called)         # the background process was started
        body = r.json()
        self.assertEqual(body["role"], "transcriber")   # first bot for the meeting
        self.assertIn("transcript_url", body)
        self.assertIn("live_url", body)
        self.assertIn("talk_url", body)

    @mock.patch("bots.views.spawn_bot_process")
    def test_second_bot_same_url_becomes_listener(self, _mock_spawn):
        url = "https://meet.google.com/abc-defg-hij"
        self.client.post("/api/bots/join/", {"meeting_url": url}, format="json")
        r = self.client.post("/api/bots/join/", {"meeting_url": url}, format="json")
        self.assertEqual(r.json()["role"], "listener")

    def test_rejects_non_google_meet_url(self):
        r = self.client.post(
            "/api/bots/join/", {"meeting_url": "https://zoom.us/j/123"}, format="json"
        )
        self.assertEqual(r.status_code, 400)
    
    def test_join_without_a_token_is_rejected(self):
        from rest_framework.test import APIClient
        ananymous_client = APIClient()
        r = ananymous_client.post(
            "/api/bots/join/", {"meeting_url": "https://meet.google.com/abc-defg-hij"},
            format="json"
        )
        self.assertEqual(r.status_code, 401)