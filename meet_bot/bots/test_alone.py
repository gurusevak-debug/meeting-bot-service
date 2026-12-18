"""Leave-when-alone (spec post-meeting-llm-transcript, task 1.7; Req 1.5, 1.8, 1.9, 5.1).

`AloneDetector` and `humans()` are pure: fake times, no database, no browser.
"""

from django.test import SimpleTestCase

from bots.bot_controller.alone import AloneDetector, humans
from bots.google_meet.google_meet_adapter import PeopleReading

START = 1_000.0


def panel(*names: str) -> PeopleReading:
    return PeopleReading(names=tuple(names), source="panel")


class AloneDetectorInitialWaitTests(SimpleTestCase):
    def test_waits_initial_seconds_for_the_first_human(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        detector.observe(0, START + 899)
        self.assertFalse(detector.should_leave(START + 899))
        detector.observe(0, START + 900)
        self.assertTrue(detector.should_leave(START + 900))

    def test_alone_seconds_do_not_apply_before_the_first_human(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        for t in range(0, 600, 15):
            detector.observe(0, START + t)
        self.assertFalse(detector.should_leave(START + 600))


class AloneDetectorAfterHumansTests(SimpleTestCase):
    def test_leaves_after_alone_seconds_once_humans_were_seen(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        detector.observe(2, START + 10)
        detector.observe(0, START + 30)               # everyone left
        self.assertFalse(detector.should_leave(START + 149))
        detector.observe(0, START + 150)
        self.assertTrue(detector.should_leave(START + 150))

    def test_a_returning_human_resets_the_alone_timer(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        detector.observe(1, START)
        detector.observe(0, START + 15)
        detector.observe(1, START + 100)              # back again
        detector.observe(0, START + 115)
        self.assertFalse(detector.should_leave(START + 200))
        detector.observe(0, START + 235)
        self.assertTrue(detector.should_leave(START + 235))

    def test_humans_present_never_leave(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        for t in range(0, 5000, 15):
            detector.observe(1, START + t)
            self.assertFalse(detector.should_leave(START + t))


class AloneDetectorDisabledAndUnknownTests(SimpleTestCase):
    def test_zero_disables_it(self):
        detector = AloneDetector(alone_seconds=0, initial_seconds=900, started_at=START)
        detector.observe(1, START)
        for t in range(15, 10_000, 15):
            detector.observe(0, START + t)
        self.assertFalse(detector.should_leave(START + 10_000))
        self.assertFalse(AloneDetector(0, 900, START).enabled)

    def test_unknown_readings_never_trigger(self):
        for seen_human in (False, True):
            with self.subTest(seen_human=seen_human):
                detector = AloneDetector(alone_seconds=120, initial_seconds=900,
                                         started_at=START)
                if seen_human:
                    detector.observe(1, START)
                for t in range(15, 5000, 15):
                    detector.observe(None, START + t)
                    self.assertFalse(detector.should_leave(START + t))

    def test_an_unknown_reading_interrupts_the_alone_streak(self):
        # Leaving needs alone_seconds of continuous *known* zero readings.
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        detector.observe(1, START)
        detector.observe(0, START + 15)
        detector.observe(None, START + 90)
        detector.observe(0, START + 140)
        self.assertFalse(detector.should_leave(START + 140))
        detector.observe(0, START + 260)
        self.assertTrue(detector.should_leave(START + 260))

    def test_unknown_last_reading_blocks_the_initial_timeout(self):
        detector = AloneDetector(alone_seconds=120, initial_seconds=900, started_at=START)
        detector.observe(None, START + 1000)
        self.assertFalse(detector.should_leave(START + 1000))


class HumansTests(SimpleTestCase):
    def test_unknown_reading_is_none(self):
        self.assertIsNone(humans(None, bot_names=["Meet Bot"]))

    def test_counts_names(self):
        self.assertEqual(humans(panel("Alice", "Bob"), bot_names=[]), 2)
        self.assertEqual(humans(panel(), bot_names=[]), 0)

    def test_bot_names_are_excluded_case_insensitively(self):
        reading = panel("Alice", "meet bot", "NOTES BOT ", "Recorder")
        self.assertEqual(humans(reading, bot_names=["Meet Bot", "Notes Bot", "recorder"]), 1)

    def test_is_bot_participant_names_are_excluded(self):
        reading = panel("Alice", "Cygnus Agent")
        self.assertEqual(humans(reading, bot_names=[], bot_participant_names=["cygnus agent"]),
                         1)

    def test_only_bots_means_alone(self):
        reading = panel("Meet Bot", "Listener Bot")
        self.assertEqual(humans(reading, bot_names=["Meet Bot", "Listener Bot"]), 0)


class LeaveWhenAloneSettingsCheckTests(SimpleTestCase):
    def _errors(self):
        from bots.checks import check_setting_ranges
        return [e for e in check_setting_ranges() if "LEAVE_WHEN_ALONE" in e.msg]

    def test_defaults_pass(self):
        self.assertEqual(self._errors(), [])

    def test_out_of_range_and_non_integer_values_fail(self):
        from django.test import override_settings

        for name in ("LEAVE_WHEN_ALONE_SECONDS", "LEAVE_WHEN_ALONE_INITIAL_SECONDS"):
            for bad in (-1, 10**9, "120"):
                with self.subTest(name=name, bad=bad), override_settings(**{name: bad}):
                    errors = self._errors()
                    self.assertEqual(len(errors), 1)
                    self.assertIn(name, errors[0].msg)

    def test_zero_is_allowed(self):
        from django.test import override_settings

        with override_settings(LEAVE_WHEN_ALONE_SECONDS=0):
            self.assertEqual(self._errors(), [])
