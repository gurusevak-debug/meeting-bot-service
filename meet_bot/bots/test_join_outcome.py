"""The guest join's attempts and outcome (TASK-003): adapter, controller, API and checks.

- the adapter tries up to MEETBOT_JOIN_ATTEMPTS times, each retry in a fresh browser,
  never again after a person said no, and records every attempt;
- the controller gives up at once when no attempt got through, re-joins when the bot
  loses its place in the waiting room, and writes it all to Bot.settings["join"];
- the bot API shows that record; `manage.py check` validates the new settings.
"""
from __future__ import annotations

import logging
import os
import time
from unittest import mock

from django.test import SimpleTestCase, TestCase

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.checks import check_join_settings
from bots.google_meet import google_meet_adapter as gma
from bots.google_meet import quiet_page as qp
from bots.google_meet import slow_join as sj
from bots.models import Bot
from bots.serializers import BotSerializer
from bots.test_bot_controller import FakeAdapter, skip_exit_recheck_pause

ADAPTER = "bots.google_meet.google_meet_adapter."
CTRL = "bots.bot_controller.bot_controller."
URL = "https://meet.google.com/abc-defg-hij"


def humanized_adapter(attempts: int = 3) -> gma.GoogleMeetAdapter:
    adapter = gma.GoogleMeetAdapter(URL, "Guru Bot", use_virtual_display=False)
    adapter.use_virtual_display = True          # as after start() on Xvfb (never started)
    adapter.driver = mock.Mock()
    adapter._join_config = sj.JoinConfig(pace=sj.SLOW, attempts=attempts, retry_pause=10.0)
    return adapter


def scripted_attempts(adapter, outcomes):
    """Replace _one_attempt: each call records and returns the next outcome."""
    outcomes = list(outcomes)

    def one(number, config):
        outcome = outcomes.pop(0)
        adapter.join_attempts.append({"attempt": number, "outcome": outcome,
                                      "pace": config.pace.name})
        return outcome
    return mock.patch.object(adapter, "_one_attempt", side_effect=one)


@mock.patch.dict(os.environ, {gma.UI_MODE_ENV: "humanized"})
class AdapterAttemptTests(SimpleTestCase):
    def setUp(self):
        self.adapter = humanized_adapter()
        for name in ("_restart_browser", "_sleep_with_tick", "_open_meeting"):
            patcher = mock.patch.object(self.adapter, name)
            setattr(self, name.strip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def test_the_first_attempt_that_gets_through_ends_the_join(self):
        with scripted_attempts(self.adapter, [sj.REFUSED_ON_LOAD, sj.ASKED]):
            self.assertTrue(self.adapter.join())
        self.assertEqual(self.restart_browser.call_count, 1)
        pause = self.sleep_with_tick.call_args.args[0]
        self.assertTrue(5.0 <= pause <= 15.0, pause)             # 10 s +-50 %

    def test_every_attempt_refused(self):
        with scripted_attempts(self.adapter, [sj.REFUSED_ON_LOAD, sj.REFUSED_AFTER_ASK,
                                              sj.PAGE_NOT_READY]):
            self.assertFalse(self.adapter.join())
        self.assertEqual(self.restart_browser.call_count, 2)    # a fresh browser each retry
        self.assertEqual([a["outcome"] for a in self.adapter.join_attempts],
                         [sj.REFUSED_ON_LOAD, sj.REFUSED_AFTER_ASK, sj.PAGE_NOT_READY])

    def test_a_person_saying_no_is_never_retried(self):
        with scripted_attempts(self.adapter, [sj.DENIED]):
            self.assertFalse(self.adapter.join())
        self.restart_browser.assert_not_called()

    def test_an_attempt_is_recorded(self):
        hand = mock.Mock()
        flow = mock.Mock(asked_after=61.4)
        flow.run.return_value = sj.ASKED
        with mock.patch.object(self.adapter, "_human_input", return_value=hand), \
                mock.patch(ADAPTER + "slow_join.GuestJoin", return_value=flow) as guest, \
                mock.patch(ADAPTER + "quiet_page.QuietPage"):
            self.assertTrue(self.adapter.join())
        record = self.adapter.join_attempts[0]
        self.assertEqual((record["attempt"], record["outcome"], record["pace"],
                          record["asked_after_seconds"]), (1, sj.ASKED, "slow", 61))
        self.assertIn("started_at", record)
        self.assertEqual(guest.call_args.args[2], "Guru Bot")
        hand.close.assert_called_once()
        self.open_meeting.assert_called_once()

    def test_a_crashing_attempt_is_recorded_and_retried(self):
        hand = mock.Mock()
        flow = mock.Mock(asked_after=None)
        flow.run.side_effect = [RuntimeError("chrome crashed"), sj.ASKED]
        with mock.patch.object(self.adapter, "_human_input", return_value=hand), \
                mock.patch(ADAPTER + "slow_join.GuestJoin", return_value=flow), \
                mock.patch(ADAPTER + "quiet_page.QuietPage"), \
                self.assertLogs(ADAPTER.rstrip("."), logging.ERROR):
            self.assertTrue(self.adapter.join())
        self.assertEqual([a["outcome"] for a in self.adapter.join_attempts], ["error", "asked"])
        self.assertEqual(hand.close.call_count, 2)

    def test_without_x_input_the_keyboard_join_runs(self):
        with mock.patch.object(self.adapter, "_human_input",
                               side_effect=gma._HumanInputUnavailable("no XTEST")), \
                mock.patch.object(self.adapter, "_join_with_keyboard") as keyboard:
            self.assertIsNone(self.adapter.join())
        keyboard.assert_called_once()

    def test_keyboard_mode_cannot_tell(self):
        with mock.patch.dict(os.environ, {gma.UI_MODE_ENV: "keyboard"}), \
                mock.patch.object(self.adapter, "_join_with_keyboard") as keyboard:
            self.assertIsNone(self.adapter.join())
        keyboard.assert_called_once()

    def test_retry_join_uses_the_attempts_left(self):
        with scripted_attempts(self.adapter, [sj.ASKED, sj.ASKED]):
            self.assertTrue(self.adapter.join())
            self.assertTrue(self.adapter.retry_join("refused"))
        self.assertEqual(self.adapter.join_attempts[0]["then"], "refused")
        self.assertEqual(len(self.adapter.join_attempts), 2)

    def test_retry_join_with_no_attempt_left(self):
        with scripted_attempts(self.adapter, [sj.REFUSED_ON_LOAD, sj.REFUSED_ON_LOAD,
                                              sj.ASKED]):
            self.assertTrue(self.adapter.join())
        with self.assertLogs(ADAPTER.rstrip("."), logging.WARNING):
            self.assertFalse(self.adapter.retry_join("still_there"))
        self.assertEqual(self.adapter.join_attempts[-1]["then"], "still_there")

    def test_the_summary(self):
        with scripted_attempts(self.adapter, [sj.ASKED]):
            self.adapter.join()
        summary = self.adapter.join_summary()
        self.assertEqual(summary["pace"], "slow")
        self.assertEqual(summary["attempts"][0]["outcome"], sj.ASKED)
        summary["attempts"][0]["outcome"] = "changed"            # a copy
        self.assertEqual(self.adapter.join_attempts[0]["outcome"], sj.ASKED)


class LobbyStateTests(SimpleTestCase):
    def read_as(self, state):
        adapter = humanized_adapter()
        with mock.patch(ADAPTER + "quiet_page.QuietPage") as page:
            page.return_value.snapshot.return_value = qp.PageView(state=state)
            return adapter.lobby_state()

    def test_the_quiet_states(self):
        expected = {qp.IN_MEETING: "in_meeting", qp.WAITING: "waiting",
                    qp.DENIED: "denied", qp.UNANSWERED: "unanswered",
                    qp.BLOCKED: "refused", qp.LEFT: "refused",
                    qp.STILL_THERE: "still_there", qp.CHOOSER: "pre_join",
                    qp.NAME_BOX: "pre_join", qp.JOIN_READY: "pre_join",
                    qp.LOADING: "unknown", qp.UNKNOWN: "unknown"}
        for state, lobby in expected.items():
            with self.subTest(state=state):
                self.assertEqual(self.read_as(state), lobby)

    def test_a_failed_read_is_unknown(self):
        adapter = humanized_adapter()
        with mock.patch(ADAPTER + "quiet_page.QuietPage") as page:
            page.return_value.snapshot.side_effect = RuntimeError("renderer gone")
            self.assertEqual(adapter.lobby_state(), "unknown")
        adapter.driver = None
        self.assertEqual(adapter.lobby_state(), "unknown")


class ChromeLaunchTests(SimpleTestCase):
    def launch(self, env):
        adapter = gma.GoogleMeetAdapter(URL, "Guru Bot", use_virtual_display=False)
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("CHROMEDRIVER_PATH", "MEETBOT_CHROME_PROFILE_DIR",
                              gma.CHROME_TIMEZONE_ENV, "MEETBOT_PATCH_CHROMEDRIVER")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                mock.patch(ADAPTER + "driver_without_marker",
                           return_value="/cache/chromedriver-nomarker") as patch_driver, \
                mock.patch(ADAPTER + "webdriver.Chrome") as chrome:
            adapter._launch_chrome()
        return chrome.call_args.kwargs["service"], patch_driver

    def test_chrome_starts_with_the_patched_driver_and_its_time_zone(self):
        service, patch_driver = self.launch({"CHROMEDRIVER_PATH": "/d/chromedriver",
                                             gma.CHROME_TIMEZONE_ENV: "Asia/Kolkata"})
        patch_driver.assert_called_once()
        self.assertEqual(patch_driver.call_args.args[0], "/d/chromedriver")
        self.assertEqual(service.path, "/cache/chromedriver-nomarker")
        self.assertEqual(service.env["TZ"], "Asia/Kolkata")

    def test_the_patch_can_be_switched_off(self):
        service, patch_driver = self.launch({"CHROMEDRIVER_PATH": "/d/chromedriver",
                                             "MEETBOT_PATCH_CHROMEDRIVER": "false"})
        patch_driver.assert_not_called()
        self.assertEqual(service.path, "/d/chromedriver")

    def test_no_time_zone_keeps_the_process_one(self):
        with mock.patch.dict(os.environ, {gma.CHROME_TIMEZONE_ENV: ""}):
            self.assertIsNone(gma.GoogleMeetAdapter._chrome_environment())


class SlowJoinAdapter(FakeAdapter):
    """FakeAdapter with the slow join's extras: join result, quiet lobby, retries."""

    def __init__(self, join_result=True, lobby=(), retry_results=(), last_outcome="asked",
                 **kwargs):
        kwargs.setdefault("in_meeting_polls", 1)
        super().__init__(**kwargs)
        self.join_result = join_result
        self.lobby = list(lobby)
        self.retry_results = list(retry_results)
        self.retries: list[str] = []
        self.events: list[str] = []
        self.tick = None
        self.join_attempts = [{"attempt": 1, "outcome": last_outcome, "pace": "slow"}]

    def set_tick(self, tick):
        self.tick = tick

    def get_display_number(self):
        self.events.append("live_view")
        return None

    def join(self, timeout=30):
        self.events.append("join")
        self.joined = True
        return self.join_result

    def lobby_state(self):
        return self.lobby.pop(0) if self.lobby else "in_meeting"

    def retry_join(self, reason="refused"):
        self.retries.append(reason)
        result = self.retry_results.pop(0) if self.retry_results else False
        self.join_attempts.append({"attempt": len(self.join_attempts) + 1,
                                   "outcome": "asked" if result else "refused_on_load"})
        return result

    def join_summary(self):
        return {"pace": "slow", "attempts": [dict(a) for a in self.join_attempts]}


class ControllerJoinOutcomeTests(TestCase):
    def setUp(self):
        skip_exit_recheck_pause(self)
        patcher = mock.patch(CTRL + "LOBBY_POLL_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_bot(self, adapter, max_seconds=30.0):
        bot = elect_and_create_bot(URL, "Guru Bot")
        started = time.monotonic()
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=max_seconds, enable_media=False).run()
        bot.refresh_from_db()
        return bot, time.monotonic() - started

    def test_no_attempt_got_through(self):
        adapter = SlowJoinAdapter(join_result=False, last_outcome=sj.REFUSED_AFTER_ASK)
        bot, seconds = self.run_bot(adapter, max_seconds=300)
        self.assertEqual(bot.end_reason, Bot.EndReason.NEVER_ADMITTED)
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertEqual(bot.settings["join"]["outcome"], "refused_by_google")
        self.assertEqual(bot.settings["join"]["attempts"][0]["outcome"],
                         sj.REFUSED_AFTER_ASK)
        self.assertFalse(adapter.captions_enabled)
        self.assertLess(seconds, 10)                       # not the whole max time

    def test_turned_down_in_the_call(self):
        bot, _ = self.run_bot(SlowJoinAdapter(join_result=False, last_outcome=sj.DENIED))
        self.assertEqual(bot.settings["join"]["outcome"], "denied")

    def test_the_live_view_starts_before_the_join(self):
        adapter = SlowJoinAdapter()
        self.run_bot(adapter)
        self.assertEqual(adapter.events[:2], ["live_view", "join"])

    def test_the_join_keeps_the_heartbeat_going(self):
        adapter = SlowJoinAdapter()
        self.run_bot(adapter)
        self.assertEqual(adapter.tick.__func__, BotController._tick_heartbeat)

    def test_admitted_after_waiting(self):
        adapter = SlowJoinAdapter(lobby=["waiting", "waiting", "in_meeting"])
        bot, _ = self.run_bot(adapter)
        self.assertEqual(bot.settings["join"]["outcome"], "admitted")
        self.assertIsNotNone(bot.admitted_at)
        self.assertEqual(adapter.retries, [])

    def test_refused_while_waiting_then_let_in_on_a_new_attempt(self):
        adapter = SlowJoinAdapter(lobby=["waiting", "refused", "refused", "waiting",
                                         "in_meeting"], retry_results=[True])
        bot, _ = self.run_bot(adapter)
        self.assertEqual(adapter.retries, ["refused"])
        self.assertEqual(bot.settings["join"]["outcome"], "admitted")
        self.assertEqual(len(bot.settings["join"]["attempts"]), 2)

    def test_refused_while_waiting_with_no_attempt_left(self):
        adapter = SlowJoinAdapter(lobby=["refused", "refused"], retry_results=[False])
        bot, seconds = self.run_bot(adapter, max_seconds=300)
        self.assertEqual(bot.end_reason, Bot.EndReason.NEVER_ADMITTED)
        self.assertEqual(bot.settings["join"]["outcome"], "refused_by_google")
        self.assertLess(seconds, 10)

    def test_one_odd_read_is_not_acted_on(self):
        adapter = SlowJoinAdapter(lobby=["refused", "waiting", "pre_join", "waiting",
                                         "still_there", "in_meeting"])
        bot, _ = self.run_bot(adapter)
        self.assertEqual(adapter.retries, [])
        self.assertEqual(bot.settings["join"]["outcome"], "admitted")

    def test_still_there_while_waiting_asks_again(self):
        adapter = SlowJoinAdapter(lobby=["still_there", "still_there", "in_meeting"],
                                  retry_results=[True])
        self.run_bot(adapter)
        self.assertEqual(adapter.retries, ["still_there"])

    def test_a_request_nobody_answered_is_asked_again(self):
        """Meet expires a request after ~10 min: a late host should still get one."""
        adapter = SlowJoinAdapter(lobby=["waiting", "unanswered", "unanswered", "in_meeting"],
                                  retry_results=[True])
        bot, _ = self.run_bot(adapter)
        self.assertEqual(adapter.retries, ["unanswered"])
        self.assertEqual(bot.settings["join"]["outcome"], "admitted")

    def test_turned_down_while_waiting_is_never_retried(self):
        adapter = SlowJoinAdapter(lobby=["waiting", "denied"])
        bot, _ = self.run_bot(adapter, max_seconds=300)
        self.assertEqual(adapter.retries, [])
        self.assertEqual(bot.end_reason, Bot.EndReason.NEVER_ADMITTED)
        self.assertEqual(bot.settings["join"]["outcome"], "denied")

    def test_a_broken_join_summary_does_not_stop_the_bot(self):
        adapter = SlowJoinAdapter()
        adapter.join_summary = mock.Mock(side_effect=RuntimeError("bad"))
        with self.assertLogs(CTRL.rstrip("."), logging.ERROR):
            bot, _ = self.run_bot(adapter)
        self.assertIsNotNone(bot.admitted_at)
        self.assertNotIn("join", bot.settings)

    def test_an_adapter_without_the_slow_join_records_nothing(self):
        bot, _ = self.run_bot(FakeAdapter(in_meeting_polls=1))
        self.assertNotIn("join", bot.settings or {})


class JoinFieldTests(TestCase):
    def test_the_api_shows_known_join_keys_only(self):
        bot = elect_and_create_bot(URL, "Guru Bot")
        bot.settings = {"join": {"outcome": "admitted", "pace": "slow", "debug": "x",
                                 "attempts": [{"attempt": 1, "outcome": "asked",
                                               "seconds": 64, "cookie": "no"}]}}
        data = BotSerializer(bot).data["join"]
        self.assertEqual(data, {"outcome": "admitted", "pace": "slow",
                                "attempts": [{"attempt": 1, "outcome": "asked",
                                              "seconds": 64}]})

    def test_no_join_record(self):
        bot = elect_and_create_bot(URL, "Guru Bot")
        self.assertEqual(BotSerializer(bot).data["join"], {})


class JoinSettingsCheckTests(SimpleTestCase):
    def test_bad_values_fail_the_check(self):
        with mock.patch.dict(os.environ, {sj.PACE_ENV: "turbo",
                                          gma.CHROME_TIMEZONE_ENV: "Mars/Olympus"}):
            ids = sorted(error.id for error in check_join_settings())
        self.assertEqual(ids, ["bots.E007", "bots.E008"])

    def test_good_values_pass(self):
        with mock.patch.dict(os.environ, {sj.PACE_ENV: "slow", sj.ATTEMPTS_ENV: "3",
                                          gma.CHROME_TIMEZONE_ENV: "Asia/Kolkata"}):
            self.assertEqual(check_join_settings(), [])
