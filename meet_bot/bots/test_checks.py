"""System checks for group-1 settings (Req 16.6, 25.1): ranges, time zone, languages."""

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from bots.checks import (
    check_allowed_languages,
    check_display_time_zone,
    check_setting_ranges,
    check_takeover_seconds,
)


def _ids_naming(errors, name):
    return [e.id for e in errors if name in e.msg]


class DefaultSettingsTests(SimpleTestCase):
    def test_defaults_match_requirements(self):
        self.assertEqual(settings.TRANSCRIPT_STALE_MEETING_SECONDS, 300)
        self.assertEqual(settings.MEETING_REJOIN_GRACE_SECONDS, 300)
        self.assertEqual(settings.DISPLAY_TIME_ZONE, "UTC")

    def test_storage_stays_utc(self):
        self.assertEqual(settings.TIME_ZONE, "UTC")
        self.assertTrue(settings.USE_TZ)

    def test_defaults_pass_every_check(self):
        self.assertEqual(check_setting_ranges(), [])
        self.assertEqual(check_display_time_zone(), [])
        self.assertEqual(check_allowed_languages(), [])


class RangeCheckTests(SimpleTestCase):
    def test_out_of_range_names_the_setting(self):
        cases = [
            ("TRANSCRIPT_STALE_MEETING_SECONDS", 29),
            ("TRANSCRIPT_STALE_MEETING_SECONDS", 86401),
            ("MEETING_REJOIN_GRACE_SECONDS", -1),
            ("MEETING_REJOIN_GRACE_SECONDS", 86401),
        ]
        for name, value in cases:
            with self.subTest(name=name, value=value), override_settings(**{name: value}):
                self.assertEqual(_ids_naming(check_setting_ranges(), name), ["bots.E002"])

    def test_bounds_are_inclusive(self):
        cases = [
            ("TRANSCRIPT_STALE_MEETING_SECONDS", 30),
            ("MEETING_REJOIN_GRACE_SECONDS", 0),
            ("MEETING_REJOIN_GRACE_SECONDS", 86400),
        ]
        for name, value in cases:
            with self.subTest(name=name, value=value), override_settings(**{name: value}):
                self.assertEqual(_ids_naming(check_setting_ranges(), name), [])

    @override_settings(MEETING_REJOIN_GRACE_SECONDS="300")
    def test_non_integer_is_rejected(self):
        errors = check_setting_ranges()
        self.assertEqual(_ids_naming(errors, "MEETING_REJOIN_GRACE_SECONDS"), ["bots.E001"])


class TakeoverSecondsCheckTests(SimpleTestCase):
    """TRANSCRIBER_TAKEOVER_SECONDS >= Bot.HEARTBEAT_TIMEOUT_SECONDS (Req 2.4)."""

    def test_default_is_60_and_passes(self):
        self.assertEqual(settings.TRANSCRIBER_TAKEOVER_SECONDS, 60)
        self.assertEqual(check_takeover_seconds(), [])

    def test_below_the_heartbeat_timeout_is_rejected(self):
        from bots.models import Bot
        low = Bot.HEARTBEAT_TIMEOUT_SECONDS
        for value, expected in ((low - 1, ["bots.E002"]), (low, []), (86401, ["bots.E002"])):
            with self.subTest(value=value), override_settings(TRANSCRIBER_TAKEOVER_SECONDS=value):
                self.assertEqual(_ids_naming(check_takeover_seconds(),
                                             "TRANSCRIBER_TAKEOVER_SECONDS"), expected)


class DisplayTimeZoneCheckTests(SimpleTestCase):
    def test_valid_iana_zones_pass(self):
        for zone in ("UTC", "Asia/Kolkata", "America/New_York", "Europe/Berlin"):
            with self.subTest(zone=zone), override_settings(DISPLAY_TIME_ZONE=zone):
                self.assertEqual(check_display_time_zone(), [])

    def test_invalid_zones_fail_naming_the_setting(self):
        for zone in ("Mars/Olympus", "IST+5:30", "", "/etc/passwd", "../UTC"):
            with self.subTest(zone=zone), override_settings(DISPLAY_TIME_ZONE=zone):
                errors = check_display_time_zone()
                self.assertEqual([e.id for e in errors], ["bots.E003"])
                self.assertIn("DISPLAY_TIME_ZONE", errors[0].msg)


class AllowedLanguagesCheckTests(SimpleTestCase):
    def test_valid_lists_pass(self):
        for value in (["en"], ["en", "hi", "zh"]):
            with self.subTest(value=value), \
                    override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=value):
                self.assertEqual(check_allowed_languages(), [])

    def test_invalid_lists_fail_naming_the_setting(self):
        for value in ([], ["EN"], ["en", " hi"], ["eng"], ["en-US"], ["e"], "en,hi"):
            with self.subTest(value=value), \
                    override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=value):
                errors = check_allowed_languages()
                self.assertEqual([e.id for e in errors], ["bots.E004"])
                self.assertIn("TRANSCRIPT_ALLOWED_LANGUAGES", errors[0].msg)


class SqliteOptionsTests(SimpleTestCase):
    def test_sqlite_keeps_immediate_and_gets_timeout(self):
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3":
            self.skipTest("SQLite-only options")
        self.assertEqual(db["OPTIONS"]["transaction_mode"], "IMMEDIATE")
        self.assertEqual(db["OPTIONS"]["timeout"], 20)
