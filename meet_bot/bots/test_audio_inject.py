from bots.signing import make_access_token

from unittest import mock

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from bots.live.audio_inject import AudioInjector
from bots.models import Bot, Meeting


# create_mic() now checks that a PulseAudio daemon is running first (the 2026-10-29
# regression: a dead daemon silently cost every bot its mic). That check runs real
# subprocesses, and these tests patch `subprocess.run` module-wide, so the three create_mic
# tests stub it; its own behaviour is covered by bots/test_audio_health.py.
ENSURE_SERVER = mock.patch("bots.live.audio_inject.ensure_server", return_value=True)


class AudioInjectorTests(SimpleTestCase):
    @mock.patch("bots.live.audio_inject.shutil.which", return_value="/usr/bin/pactl")
    @mock.patch("bots.live.audio_inject.subprocess.run")
    def test_create_mic_loads_null_sink(self, mock_run, _which):
        mock_run.return_value = mock.Mock(stdout="42\n")
        inj = AudioInjector("vmic_x", 7000)
        with ENSURE_SERVER:
            inj.create_mic()
        first_cmd = mock_run.call_args_list[0].args[0]
        self.assertIn("load-module", first_cmd)
        self.assertIn("module-null-sink", first_cmd)
        self.assertEqual(inj._module_id, "42")

    @mock.patch("bots.live.audio_inject.shutil.which", return_value="/usr/bin/pactl")
    @mock.patch("bots.live.audio_inject.subprocess.run")
    def test_create_mic_also_loads_remap_source_for_chrome(self, mock_run, _which):
        # Chrome on Linux refuses to enumerate/open PulseAudio sources named "*.monitor"
        # as microphones, so create_mic() must ALSO clone the monitor into a normal
        # (non-monitor) source via module-remap-source -- this is the fix for TASK-002.
        mock_run.return_value = mock.Mock(stdout="42\n")
        inj = AudioInjector("vmic_x", 7000)
        with ENSURE_SERVER:
            inj.create_mic()
        second_cmd = mock_run.call_args_list[1].args[0]
        self.assertIn("load-module", second_cmd)
        self.assertIn("module-remap-source", second_cmd)
        self.assertIn("master=vmic_x.monitor", second_cmd)
        self.assertIn("source_name=vmic_x_mic", second_cmd)
        self.assertEqual(inj.mic_source, "vmic_x_mic")
        self.assertEqual(inj._remap_module_id, "42")

    @mock.patch("bots.live.audio_inject.shutil.which", return_value="/usr/bin/pactl")
    @mock.patch("bots.live.audio_inject.subprocess.run")
    def test_stop_unloads_remap_module_and_null_sink_module(self, mock_run, _which):
        mock_run.return_value = mock.Mock(stdout="42\n")
        inj = AudioInjector("vmic_x", 7000)
        with ENSURE_SERVER:
            inj.create_mic()
        mock_run.reset_mock()
        inj.stop()
        unloaded = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(["pactl", "unload-module", "42"], unloaded)
        # Both modules (null-sink and remap-source) get unloaded; order doesn't matter,
        # but there must be exactly two unload-module calls (not one, not zero).
        unload_calls = [c for c in unloaded if c[:2] == ["pactl", "unload-module"]]
        self.assertEqual(len(unload_calls), 2)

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