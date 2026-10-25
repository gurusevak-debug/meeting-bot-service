"""Voice config check (`voice_config_problems`) and the pure reconnect backoff.

Covers Req 4.2, 4.3, 4.4, 4.7, 4.9 and 6.5. Settings are driven with `override_settings`;
nothing here touches the network, PulseAudio or the DB.
"""

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from bots.livekit_bridge.config import ConfigProblem, reconnect_delay, voice_config_problems

# Distinctive values so a leak into any ConfigProblem is easy to spot.
LK_URL = "wss://lk-host-7f3a.example.com"
LK_KEY = "APIkey-9c1d2e3f"
LK_SECRET = "lk-secret-value-4b8a" * 2
CY_URL = "https://cygnus-host-2d6e.example.com"
CY_KEY = "cygnus-api-key-value-5e7f"
VOICE_ID = "8421"

SELF_VALID = {
    "TOKEN_MODE": "self",
    "LIVEKIT_URL": LK_URL,
    "LIVEKIT_API_KEY": LK_KEY,
    "LIVEKIT_API_SECRET": LK_SECRET,
    "CYGNUS_API_URL": "",
    "CYGNUS_API_KEY": "",
    "VOICE_INTEGRATION_ID": "",
    "LIVEKIT_PLAYBACK_LATENCY_MS": 100,
}

CYGNUS_VALID = {
    "TOKEN_MODE": "cygnus",
    "LIVEKIT_URL": "",
    "LIVEKIT_API_KEY": "",
    "LIVEKIT_API_SECRET": "",
    "CYGNUS_API_URL": CY_URL,
    "CYGNUS_API_KEY": CY_KEY,
    "VOICE_INTEGRATION_ID": VOICE_ID,
    "LIVEKIT_PLAYBACK_LATENCY_MS": 100,
}


def _problems(**overrides: object) -> list[ConfigProblem]:
    with override_settings(**overrides):
        return voice_config_problems()


def _names(problems: list[ConfigProblem]) -> list[str]:
    return [p.setting for p in problems]


class SelfModeTests(SimpleTestCase):
    def test_valid_self_config_has_no_problems(self) -> None:
        self.assertEqual(_problems(**SELF_VALID), [])

    def test_mode_is_trimmed_and_lowercased(self) -> None:
        self.assertEqual(_problems(**{**SELF_VALID, "TOKEN_MODE": "  SeLf "}), [])

    def test_each_missing_or_blank_setting_is_reported(self) -> None:
        for setting in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
            for value in ("", "   "):
                with self.subTest(setting=setting, value=repr(value)):
                    problems = _problems(**{**SELF_VALID, setting: value})
                    self.assertEqual(_names(problems), [setting])

    def test_invalid_livekit_url_is_reported(self) -> None:
        for url in ("ftp://lk-host-7f3a.example.com", "lk-host-7f3a.example.com", "wss://"):
            with self.subTest(url=url):
                self.assertEqual(_names(_problems(**{**SELF_VALID, "LIVEKIT_URL": url})),
                                 ["LIVEKIT_URL"])

    def test_every_accepted_livekit_url_scheme(self) -> None:
        for scheme in ("ws", "wss", "http", "https"):
            with self.subTest(scheme=scheme):
                url = f"{scheme}://lk-host-7f3a.example.com"
                self.assertEqual(_problems(**{**SELF_VALID, "LIVEKIT_URL": url}), [])

    def test_non_positive_playback_latency_is_reported(self) -> None:
        for latency in (0, -5):
            with self.subTest(latency=latency):
                problems = _problems(**{**SELF_VALID, "LIVEKIT_PLAYBACK_LATENCY_MS": latency})
                self.assertEqual(_names(problems), ["LIVEKIT_PLAYBACK_LATENCY_MS"])

    def test_all_problems_returned_in_one_list(self) -> None:
        problems = _problems(**{**SELF_VALID, "LIVEKIT_URL": "", "LIVEKIT_API_KEY": " ",
                                "LIVEKIT_API_SECRET": "", "LIVEKIT_PLAYBACK_LATENCY_MS": 0})
        self.assertEqual(set(_names(problems)), {"LIVEKIT_URL", "LIVEKIT_API_KEY",
                                                 "LIVEKIT_API_SECRET",
                                                 "LIVEKIT_PLAYBACK_LATENCY_MS"})
        self.assertEqual(len(problems), 4)

    def test_unset_token_mode_behaves_as_self(self) -> None:
        with override_settings(**SELF_VALID):
            del settings.TOKEN_MODE
            self.assertEqual(voice_config_problems(), [])
        with override_settings(**{**SELF_VALID, "LIVEKIT_API_SECRET": ""}):
            del settings.TOKEN_MODE
            self.assertEqual(_names(voice_config_problems()), ["LIVEKIT_API_SECRET"])


class CygnusModeTests(SimpleTestCase):
    def test_valid_cygnus_config_has_no_problems(self) -> None:
        self.assertEqual(_problems(**CYGNUS_VALID), [])

    def test_livekit_settings_are_ignored(self) -> None:
        problems = _problems(**{**CYGNUS_VALID, "LIVEKIT_URL": "not a url",
                                "LIVEKIT_API_KEY": " ", "LIVEKIT_API_SECRET": ""})
        self.assertEqual(problems, [])

    def test_each_missing_or_blank_setting_is_reported(self) -> None:
        for setting in ("CYGNUS_API_URL", "CYGNUS_API_KEY", "VOICE_INTEGRATION_ID"):
            for value in ("", "   "):
                with self.subTest(setting=setting, value=repr(value)):
                    problems = _problems(**{**CYGNUS_VALID, setting: value})
                    self.assertEqual(_names(problems), [setting])

    def test_invalid_cygnus_url_is_reported(self) -> None:
        for url in ("wss://cygnus-host-2d6e.example.com", "ftp://cygnus-host-2d6e.example.com",
                    "cygnus-host-2d6e.example.com", "https://"):
            with self.subTest(url=url):
                self.assertEqual(_names(_problems(**{**CYGNUS_VALID, "CYGNUS_API_URL": url})),
                                 ["CYGNUS_API_URL"])

    def test_all_problems_returned_in_one_list(self) -> None:
        problems = _problems(**{**CYGNUS_VALID, "CYGNUS_API_URL": "", "CYGNUS_API_KEY": "",
                                "VOICE_INTEGRATION_ID": " "})
        self.assertEqual(set(_names(problems)), {"CYGNUS_API_URL", "CYGNUS_API_KEY",
                                                 "VOICE_INTEGRATION_ID"})
        self.assertEqual(len(problems), 3)


class UnsupportedModeTests(SimpleTestCase):
    def test_unsupported_or_empty_mode_reports_only_token_mode(self) -> None:
        broken = {"LIVEKIT_URL": "", "LIVEKIT_API_KEY": "", "LIVEKIT_API_SECRET": "",
                  "CYGNUS_API_URL": "", "CYGNUS_API_KEY": "", "VOICE_INTEGRATION_ID": "",
                  "LIVEKIT_PLAYBACK_LATENCY_MS": 0}
        for mode in ("", "   ", "livekit", "selff", "cygnus-http"):
            with self.subTest(mode=repr(mode)):
                problems = _problems(**broken, TOKEN_MODE=mode)
                self.assertEqual(_names(problems), ["TOKEN_MODE"])


class NoValuesInProblemsTests(SimpleTestCase):
    def test_no_setting_value_appears_in_any_problem(self) -> None:
        bad_lk_url = "ftp://leaky-lk-host-1a2b.example.com"
        bad_cy_url = "wss://leaky-cy-host-3c4d.example.com"
        cases = [
            {**SELF_VALID, "LIVEKIT_URL": bad_lk_url, "LIVEKIT_PLAYBACK_LATENCY_MS": -7},
            {**SELF_VALID, "LIVEKIT_API_KEY": ""},
            {**SELF_VALID, "LIVEKIT_API_SECRET": ""},
            {**CYGNUS_VALID, "CYGNUS_API_URL": bad_cy_url, "LIVEKIT_API_SECRET": LK_SECRET},
            {**CYGNUS_VALID, "VOICE_INTEGRATION_ID": ""},
            {**CYGNUS_VALID, "CYGNUS_API_KEY": "", "LIVEKIT_API_SECRET": LK_SECRET},
            {**SELF_VALID, "TOKEN_MODE": "weird-mode-value-9z", "CYGNUS_API_KEY": CY_KEY},
        ]
        values = (LK_URL, LK_KEY, LK_SECRET, CY_URL, CY_KEY, bad_lk_url, bad_cy_url,
                  "leaky-lk-host-1a2b", "leaky-cy-host-3c4d", "weird-mode-value-9z")
        for index, case in enumerate(cases):
            problems = _problems(**case)
            with self.subTest(case=index):
                self.assertTrue(problems)
            for problem in problems:
                text = f"{problem.setting} {problem.reason} {problem!r}"
                for value in values:
                    with self.subTest(case=index, setting=problem.setting, value=value):
                        self.assertNotIn(value, text)


class ReconnectDelayTests(SimpleTestCase):
    def test_delay_doubles_from_one_second_and_caps_at_thirty(self) -> None:
        for attempt in range(1, 11):
            with self.subTest(attempt=attempt):
                self.assertEqual(reconnect_delay(attempt), min(2 ** (attempt - 1), 30))
