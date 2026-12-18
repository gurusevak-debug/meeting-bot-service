from unittest import mock

from django.contrib.auth.models import User
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from bots.models import Bot, Meeting
from bots.signing import make_access_token, verify_access_token


class SigningTests(APITestCase):
    def test_valid_token_verifies(self):
        token = make_access_token("bot_abc123")
        self.assertTrue(verify_access_token(token, "bot_abc123"))

    def test_token_for_different_bot_is_rejected(self):
        token = make_access_token("bot_abc123")
        self.assertFalse(verify_access_token(token, "bot_other"))

    def test_garbage_token_is_rejected(self):
        self.assertFalse(verify_access_token("not-a-real-token", "bot_abc123"))

    def test_expired_token_is_rejected(self):
        token = make_access_token("bot_abc123")
        # max_age=0 means "must be brand new"; any real elapsed time fails it.
        self.assertFalse(verify_access_token(token, "bot_abc123", max_age=0))


class JoinAuthTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="x")
        self.token = Token.objects.create(user=self.user)
        # Never start a real bot: the detached run_bot child would use the dev DB, not the
        # test DB, and launch Chrome/PulseAudio.
        patcher = mock.patch("bots.views.spawn_bot_process")
        self.mock_spawn = patcher.start()
        self.addCleanup(patcher.stop)

    def test_join_without_token_is_rejected(self):
        r = self.client.post(
            "/api/bots/join/", {"meeting_url": "https://meet.google.com/abc-defg-hij"},
            format="json",
        )
        self.assertEqual(r.status_code, 401)

    def test_join_with_token_succeeds_and_signs_urls(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        # The bot process is spawned on transaction commit.
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(
                "/api/bots/join/", {"meeting_url": "https://meet.google.com/abc-defg-hij"},
                format="json",
            )
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertIn("token=", body["live_url"])
        self.assertIn("token=", body["talk_url"])
        self.mock_spawn.assert_called_once()


class LiveTalkAccessTests(APITestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/xyz")
        self.bot = Bot.objects.create(
            meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
            settings={"live": {"viewer_url": "http://127.0.0.1:6081/vnc.html"},
                     "talk": {"ws_port": 7123}},
        )

    def test_live_without_token_is_forbidden(self):
        r = self.client.get(f"/api/bots/{self.bot.object_id}/live/")
        self.assertEqual(r.status_code, 403)

    def test_live_with_valid_token_succeeds(self):
        token = make_access_token(self.bot.object_id)
        r = self.client.get(f"/api/bots/{self.bot.object_id}/live/?token={token}")
        self.assertEqual(r.status_code, 200)

    def test_talk_without_token_is_forbidden(self):
        r = self.client.get(f"/api/bots/{self.bot.object_id}/talk/")
        self.assertEqual(r.status_code, 403)

    def test_talk_with_valid_token_succeeds(self):
        token = make_access_token(self.bot.object_id)
        r = self.client.get(f"/api/bots/{self.bot.object_id}/talk/?token={token}")
        self.assertEqual(r.status_code, 200)

    def test_talk_with_wrong_bots_token_is_forbidden(self):
        other_bot_token = make_access_token("bot_someone_else")
        r = self.client.get(f"/api/bots/{self.bot.object_id}/talk/?token={other_bot_token}")
        self.assertEqual(r.status_code, 403)