from bots.signing import make_access_token
from unittest import mock

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from bots.live.screen_streamer import ScreenStreamer
from bots.models import Bot, Meeting


class LiveEndpointTests(APITestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/live-test")

    def test_live_endpoint_returns_url_when_present(self):
        bot = Bot.objects.create(
            meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
            settings={"live": {"viewer_url": "http://127.0.0.1:6081/vnc.html"}},
        )
        token = make_access_token(bot.object_id)
        response = self.client.get(f"/api/bots/{bot.object_id}/live/?token={token}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["viewer_url"], "http://127.0.0.1:6081/vnc.html")

    def test_live_endpoint_404_when_no_live_view(self):
        bot = Bot.objects.create(meeting=self.meeting, name="Bot", role=Bot.Role.LISTENER)
        token = make_access_token(bot.object_id)
        response = self.client.get(f"/api/bots/{bot.object_id}/live/?token={token}")
        self.assertEqual(response.status_code, 404)

    def test_live_endpoint_403_without_token(self):
        bot = Bot.objects.create(
            meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
            settings={"live": {"viewer_url": "http://127.0.0.1:6081/vnc.html"}},
        )
        response = self.client.get(f"/api/bots/{bot.object_id}/live/")
        self.assertEqual(response.status_code, 403)