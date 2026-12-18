"""PulseAudio health: a dead daemon must not cost a bot its audio (regression 2026-10-29).

What happened: the container's PulseAudio daemon died hours after start. Every bot that
joined afterwards failed to create its virtual mic and its capture sink, so it had no voice,
no talk-in and no recording - and Chrome's media stack wedged on the dead daemon, rendered a
blank page, and the bot was never admitted (so no captions either). One dead daemon, four
broken features, and nothing in the UI said why.

These tests pin the fix: every path that loads a PulseAudio module first makes sure a daemon
is running, and starting one is attempted exactly once per call with a bounded wait.
"""

from __future__ import annotations

import logging
import subprocess
from unittest import mock

from django.test import SimpleTestCase

from bots.live.audio_inject import AudioInjector
from bots.livekit_bridge import pulse

PULSE = "bots.livekit_bridge.pulse."


def completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(["pactl"], returncode, stdout, stderr)


class ServerReadyTests(SimpleTestCase):
    def test_ready_when_pactl_info_succeeds(self):
        with mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pactl"), \
             mock.patch(PULSE + "subprocess.run", return_value=completed(0)) as run:
            self.assertTrue(pulse.server_ready())
        self.assertEqual(run.call_args.args[0], ["pactl", "info"])

    def test_not_ready_when_pactl_info_fails(self):
        with mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pactl"), \
             mock.patch(PULSE + "subprocess.run",
                        return_value=completed(1, stderr="Connection refused")):
            self.assertFalse(pulse.server_ready())

    def test_not_ready_without_pactl(self):
        with mock.patch(PULSE + "shutil.which", return_value=None):
            self.assertFalse(pulse.server_ready())

    def test_an_os_error_is_not_ready(self):
        with mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pactl"), \
             mock.patch(PULSE + "subprocess.run", side_effect=OSError("boom")):
            self.assertFalse(pulse.server_ready())


class EnsureServerTests(SimpleTestCase):
    def test_a_running_daemon_is_left_alone(self):
        with mock.patch(PULSE + "server_ready", return_value=True), \
             mock.patch(PULSE + "subprocess.run") as run:
            self.assertTrue(pulse.ensure_server())
        run.assert_not_called()

    def test_a_dead_daemon_is_started_with_no_idle_exit(self):
        ready = iter([False, True])
        with mock.patch(PULSE + "server_ready", side_effect=lambda: next(ready)), \
             mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pulseaudio"), \
             mock.patch(PULSE + "subprocess.run", return_value=completed(0)) as run, \
             mock.patch(PULSE + "time.sleep"):
            with self.assertLogs(PULSE.rstrip("."), logging.WARNING):
                self.assertTrue(pulse.ensure_server())
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "pulseaudio")
        self.assertIn("--exit-idle-time=-1", argv)      # never idle out again
        self.assertIn("--disallow-exit=yes", argv)      # a client cannot end it
        self.assertIn("--daemonize=yes", argv)

    def test_a_daemon_that_never_answers_is_reported_not_raised(self):
        with mock.patch(PULSE + "server_ready", return_value=False), \
             mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pulseaudio"), \
             mock.patch(PULSE + "subprocess.run",
                        return_value=completed(1, stderr="no")), \
             mock.patch(PULSE + "time.sleep"), \
             mock.patch(PULSE + "time.monotonic", side_effect=[0, 0, 9]):
            with self.assertLogs(PULSE.rstrip("."), logging.ERROR):
                self.assertFalse(pulse.ensure_server(timeout_s=1))

    def test_a_missing_binary_is_reported_not_raised(self):
        with mock.patch(PULSE + "server_ready", return_value=False), \
             mock.patch(PULSE + "shutil.which", return_value=None):
            with self.assertLogs(PULSE.rstrip("."), logging.ERROR):
                self.assertFalse(pulse.ensure_server())

    def test_a_broken_binary_is_reported_not_raised(self):
        with mock.patch(PULSE + "server_ready", return_value=False), \
             mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pulseaudio"), \
             mock.patch(PULSE + "subprocess.run", side_effect=OSError("exec failed")):
            with self.assertLogs(PULSE.rstrip("."), logging.ERROR):
                self.assertFalse(pulse.ensure_server())


class CallersEnsureTheServerTests(SimpleTestCase):
    """Both module-loading paths must check the daemon first."""

    def test_null_sink_create_ensures_the_server(self):
        with mock.patch(PULSE + "require_tool"), \
             mock.patch(PULSE + "ensure_server", return_value=True) as ensure, \
             mock.patch(PULSE + "pactl", return_value="42"):
            pulse.NullSink("meet_out_test").create()
        ensure.assert_called_once_with()

    def test_create_mic_ensures_the_server(self):
        injector = AudioInjector(sink_name="vmic_test", ws_port=1234)
        with mock.patch("bots.live.audio_inject._require"), \
             mock.patch("bots.live.audio_inject.ensure_server",
                        return_value=True) as ensure, \
             mock.patch("bots.live.audio_inject.subprocess.run",
                        return_value=completed(0, stdout="7")):
            injector.create_mic()
        ensure.assert_called_once_with()

    def test_create_mic_still_reports_a_real_pactl_failure(self):
        """A failure after the daemon check is the caller's to handle, as before."""
        injector = AudioInjector(sink_name="vmic_test", ws_port=1234)
        error = subprocess.CalledProcessError(1, ["pactl"], "", "Module load failed")
        with mock.patch("bots.live.audio_inject._require"), \
             mock.patch("bots.live.audio_inject.ensure_server", return_value=True), \
             mock.patch("bots.live.audio_inject.subprocess.run", side_effect=error):
            with self.assertRaises(subprocess.CalledProcessError):
                injector.create_mic()


class LobbyDiagnosticsTests(SimpleTestCase):
    """A lobby that never ends must say whether Chrome is wedged or the host is slow."""

    def controller(self):
        from bots.bot_controller.bot_controller import BotController

        controller = BotController.__new__(BotController)       # no database needed
        controller.bot = mock.Mock(object_id="bot_x")
        controller._lobby_evidence_taken = False
        controller._debug_screenshot = mock.Mock()
        return controller

    def test_a_blank_page_is_called_out_and_screenshotted_once(self):
        controller = self.controller()
        adapter = mock.Mock()
        adapter.dump_dom.return_value = "/tmp/dom.json"
        adapter.page_state.return_value = {"driver": True, "url": "https://meet...",
                                           "title": "", "text_len": 0, "text": "",
                                           "captions_button": False}
        with self.assertLogs("bots.bot_controller.bot_controller",
                             logging.ERROR) as logs:
            controller._report_lobby(adapter)
            controller._report_lobby(adapter)
        messages = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("blank page", messages)
        self.assertIn("PulseAudio", messages)
        controller._debug_screenshot.assert_called_once()      # once, not every 30 s
        adapter.dump_dom.assert_called_once()

    def test_a_rendered_lobby_is_only_reported(self):
        controller = self.controller()
        adapter = mock.Mock()
        adapter.dump_dom.return_value = "/tmp/dom.json"
        adapter.page_state.return_value = {"driver": True, "title": "Meet",
                                           "text_len": 120, "text": "Asking to join...",
                                           "captions_button": False}
        with self.assertLogs("bots.bot_controller.bot_controller",
                             logging.WARNING) as logs:
            controller._report_lobby(adapter)
        messages = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("waiting to be admitted", messages)
        # A rendered lobby still leaves evidence once (which control did we miss?).
        controller._debug_screenshot.assert_called_once()
        adapter.dump_dom.assert_called_once()

    def test_an_adapter_without_page_state_is_handled(self):
        controller = self.controller()
        adapter = mock.Mock(spec=["is_in_meeting"])
        with self.assertLogs("bots.bot_controller.bot_controller", logging.INFO):
            controller._report_lobby(adapter)

    def test_a_failing_page_state_is_handled(self):
        controller = self.controller()
        adapter = mock.Mock()
        adapter.page_state.side_effect = RuntimeError("renderer gone")
        with self.assertLogs("bots.bot_controller.bot_controller", logging.WARNING):
            controller._report_lobby(adapter)


class StaleStateTests(SimpleTestCase):
    """The trap that made one dead daemon break the container for good."""

    def runtime(self, tmp):
        from pathlib import Path

        directory = Path(tmp) / "pulse"
        directory.mkdir(parents=True)
        return directory

    def test_a_zombie_pid_is_treated_as_dead_and_its_files_are_removed(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            directory = self.runtime(tmp)
            (directory / "pid").write_text("4242\n")
            (directory / "native").write_text("")
            with mock.patch(PULSE + "runtime_dir", return_value=directory), \
                 mock.patch(PULSE + "_pid_is_alive", return_value=False):
                with self.assertLogs(PULSE.rstrip("."), logging.WARNING):
                    removed = pulse.clear_stale_state()
            self.assertEqual(len(removed), 2)
            self.assertFalse((directory / "pid").exists())
            self.assertFalse((directory / "native").exists())

    def test_a_live_daemons_state_is_never_removed(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            directory = self.runtime(tmp)
            (directory / "pid").write_text("4242\n")
            with mock.patch(PULSE + "runtime_dir", return_value=directory), \
                 mock.patch(PULSE + "_pid_is_alive", return_value=True):
                with self.assertLogs(PULSE.rstrip("."), logging.WARNING):
                    removed = pulse.clear_stale_state()
            self.assertEqual(removed, [])
            self.assertTrue((directory / "pid").exists())

    def test_no_pid_file_is_not_an_error(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            directory = self.runtime(tmp)
            with mock.patch(PULSE + "runtime_dir", return_value=directory):
                self.assertEqual(pulse.clear_stale_state(), [])

    def test_ensure_server_kills_and_clears_before_starting(self):
        calls: list[list[str]] = []

        def run(argv, **kwargs):
            calls.append(list(argv))
            return completed(0)

        ready = iter([False, True])
        with mock.patch(PULSE + "server_ready", side_effect=lambda: next(ready)), \
             mock.patch(PULSE + "shutil.which", return_value="/usr/bin/pulseaudio"), \
             mock.patch(PULSE + "clear_stale_state", return_value=["pid"]) as clear, \
             mock.patch(PULSE + "subprocess.run", side_effect=run), \
             mock.patch(PULSE + "time.sleep"):
            with self.assertLogs(PULSE.rstrip("."), logging.WARNING):
                self.assertTrue(pulse.ensure_server())
        self.assertEqual(calls[0], ["pulseaudio", "--kill"])
        clear.assert_called_once_with()
        self.assertEqual(calls[1][0], "pulseaudio")
        self.assertIn("--daemonize=yes", calls[1])

    def test_runtime_dir_follows_the_environment(self):
        with mock.patch.dict("os.environ", {"PULSE_RUNTIME_PATH": "/tmp/p"}, clear=False):
            self.assertEqual(str(pulse.runtime_dir()), "/tmp/p")
        env = {"XDG_RUNTIME_DIR": "/tmp/xdg"}
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(str(pulse.runtime_dir()), "/tmp/xdg/pulse")
