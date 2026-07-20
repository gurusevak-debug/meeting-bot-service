from bots.signing import make_access_token

from unittest import mock

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from bots.live.audio_inject import AudioInjector
from bots.models import Bot, Meeting


class AudioInjectorTests(SimpleTestCase):
    @mock.patch("bots.live.audio_inject.shutil.which", return_value="/usr/bin/pactl")
    @mock.patch("bots.live.audio_inject.subprocess.run")
    def test_create_mic_loads_null_sink(self, mock_run, _which):
        mock_run.return_value = mock.Mock(stdout="42\n")
        inj = AudioInjector("vmic_x", 7000)
        inj.create_mic()
        cmd = mock_run.call_args.args[0]
        self.assertIn("load-module", cmd)
        self.assertIn("module-null-sink", cmd)
        self.assertEqual(inj._module_id, "42")

    def test_handle_connection_writes_audio_to_pacat(self):
        inj = AudioInjector("vmic_x", 7000)
        inj._pacat = mock.Mock()
        inj._pacat.stdin = mock.Mock()
        inj._handle_connection([b"\x01\x02", b"\x03\x04"])  # a fake connection = list of msgs
        self.assertEqual(inj._pacat.stdin.write.call_count, 2)

    def test_monitor_name(self):
        self.assertEqual(AudioInjector("vmic_x", 7000).monitor, "vmic_x.monitor")


class TalkEndpointTests(APITestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/talk-test")

    def test_talk_returns_html_when_present(self):
        bot = Bot.objects.create(
            meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER,
            settings={"talk": {"ws_port": 7123}},
        )
        token = make_access_token(bot.object_id)
        r = self.client.get(f"/api/bots/{bot.object_id}/talk/?token={token}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"7123", r.content)         # the port got injected into the page

    def test_talk_404_when_no_session(self):
        bot = Bot.objects.create(meeting=self.meeting, name="Bot", role=Bot.Role.LISTENER)
        token = make_access_token(bot.object_id)
        r = self.client.get(f"/api/bots/{bot.object_id}/talk/?token={token}")
        self.assertEqual(r.status_code, 404)

    def test_talk_403_without_token(self):
        bot = Bot.objects.create(meeting=self.meeting, name="Bot", role=Bot.Role.TRANSCRIBER, settings={"talk": {"ws_port": 7123}})
        r = self.client.get(f"/api/bots/{bot.object_id}/talk/")
        self.assertEqual(r.status_code, 403)