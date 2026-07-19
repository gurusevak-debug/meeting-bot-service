from unittest import mock

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from bots.live.screen_streamer import ScreenStreamer
from bots.models import Bot, Meeting


class ScreenStreamerTests(SimpleTestCase):
    # No database and no real processes — we mock subprocess.Popen and shutil.which.

    @mock.patch("bots.live.screen_streamer.shutil.which", return_value="/usr/bin/tool")
    @mock.patch("bots.live.screen_streamer.subprocess.Popen")
    def test_start_launches_both_tools(self, mock_popen, _mock_which):
        mock_popen.return_value.poll.return_value = None
        streamer = ScreenStreamer(display_number=3, vnc_port=5901, ws_port=6081)
        streamer.start()

        self.assertEqual(mock_popen.call_count, 2)          # x11vnc + websockify
        x11vnc_cmd = mock_popen.call_args_list[0].args[0]
        websockify_cmd = mock_popen.call_args_list[1].args[0]
        self.assertEqual(x11vnc_cmd[0], "x11vnc")
        self.assertIn(":3", x11vnc_cmd)                     # shares display :3
        self.assertEqual(websockify_cmd[0], "websockify")

    @mock.patch("bots.live.screen_streamer.shutil.which", return_value=None)
    def test_start_raises_if_tool_missing(self, _mock_which):
        streamer = ScreenStreamer(3, 5901, 6081)
        with self.assertRaises(RuntimeError):
            streamer.start()

    @mock.patch("bots.live.screen_streamer.shutil.which", return_value="/usr/bin/tool")
    @mock.patch("bots.live.screen_streamer.subprocess.Popen")
    def test_stop_terminates_processes(self, mock_popen, _mock_which):
        proc = mock.Mock()
        proc.poll.return_value = None                       # pretend it's running
        mock_popen.return_value = proc
        streamer = ScreenStreamer(3, 5901, 6081)
        streamer.start()
        streamer.stop()
        self.assertTrue(proc.terminate.called)

    def test_viewer_url_includes_port(self):
        streamer = ScreenStreamer(3, 5901, 6081)
        self.assertIn("6081", streamer.viewer_url)


class LiveEndpointTests(APITestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/live-test")

    def test_live_endpoint_returns_url_when_present(self):
        bot = Bot.objects.create(
            meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
            settings={"live": {"viewer_url": "http://127.0.0.1:6081/vnc.html"}},
        )
        response = self.client.get(f"/api/bots/{bot.object_id}/live/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["viewer_url"], "http://127.0.0.1:6081/vnc.html")

    def test_live_endpoint_404_when_no_live_view(self):
        bot = Bot.objects.create(meeting=self.meeting, name="Bot", role=Bot.Role.LISTENER)
        response = self.client.get(f"/api/bots/{bot.object_id}/live/")
        self.assertEqual(response.status_code, 404)