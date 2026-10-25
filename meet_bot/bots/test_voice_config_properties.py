"""Property 8: the voice config check is exact.

For seeded random combinations of the eight voice settings (each empty, whitespace, valid,
or for URLs/latency also invalid) across `self`, `cygnus` and unsupported token modes,
`voice_config_problems()` must return exactly the problems an independent oracle predicts,
and no problem may contain any setting value.

**Validates: Requirements 4.2, 4.3, 4.4, 4.7, 4.9**

Uses stdlib `random.Random(seed)` with fixed seeds so failures are reproducible.
"""

from __future__ import annotations

import random
import re
import string
from urllib.parse import urlparse

from django.test import SimpleTestCase, override_settings

from bots.livekit_bridge.config import voice_config_problems

SEEDS = (8, 2024, 424242)
CASES_PER_SEED = 150

SUPPORTED_MODES = ("self", "cygnus")
LIVEKIT_SCHEMES = ("ws", "wss", "http", "https")
CYGNUS_SCHEMES = ("http", "https")
BAD_SCHEMES = ("ftp", "file", "smtp")
WHITESPACE = ("   ", "\t", " \n ")
_TOKEN_RE = re.compile(r"[a-z]+-[a-z0-9]{12}")


def _token(rng: random.Random, prefix: str) -> str:
    """A distinctive value so a leak into a problem's text is unambiguous."""
    body = "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(12))
    return f"{prefix}-{body}"


def _text_value(rng: random.Random, prefix: str) -> tuple[str, bool]:
    """(value, is_valid) for a plain required setting: empty, whitespace or non-blank."""
    kind = rng.choice(("empty", "whitespace", "valid", "valid_padded"))
    if kind == "empty":
        return "", False
    if kind == "whitespace":
        return rng.choice(WHITESPACE), False
    value = _token(rng, prefix)
    return (f"  {value} " if kind == "valid_padded" else value), True


def _url_value(rng: random.Random, prefix: str, good_schemes: tuple[str, ...]) -> str:
    kind = rng.choice(("empty", "whitespace", "valid", "bad_scheme", "no_scheme", "no_host",
                       "other_mode_scheme"))
    host = f"{_token(rng, prefix)}.example.com"
    if kind == "empty":
        return ""
    if kind == "whitespace":
        return rng.choice(WHITESPACE)
    if kind == "valid":
        return f"{rng.choice(good_schemes)}://{host}"
    if kind == "bad_scheme":
        return f"{rng.choice(BAD_SCHEMES)}://{host}"
    if kind == "no_scheme":
        return host
    if kind == "no_host":
        return f"{rng.choice(good_schemes)}://"
    # A scheme valid for LiveKit but maybe not for Cygnus (ws/wss), or vice versa.
    return f"{rng.choice(LIVEKIT_SCHEMES)}://{host}"


def _mode_value(rng: random.Random) -> str:
    kind = rng.choice(("self", "cygnus", "unsupported"))
    if kind == "unsupported":
        return rng.choice(("", "   ", "livekit", "captions", _token(rng, "mode")))
    variants = (kind, kind.upper(), f"  {kind.capitalize()} ")
    return rng.choice(variants)


def _generate(rng: random.Random) -> dict[str, object]:
    return {
        "TOKEN_MODE": _mode_value(rng),
        "LIVEKIT_URL": _url_value(rng, "lkhost", LIVEKIT_SCHEMES),
        "LIVEKIT_API_KEY": _text_value(rng, "lkkey")[0],
        "LIVEKIT_API_SECRET": _text_value(rng, "lksecret")[0],
        "CYGNUS_API_URL": _url_value(rng, "cyhost", CYGNUS_SCHEMES),
        "CYGNUS_API_KEY": _text_value(rng, "cykey")[0],
        "VOICE_INTEGRATION_ID": _text_value(rng, "vid")[0],
        "LIVEKIT_PLAYBACK_LATENCY_MS": rng.choice((100, 1, rng.randint(2, 5000), 0,
                                                   -rng.randint(1, 500))),
    }


def _url_ok(raw: str, schemes: tuple[str, ...]) -> bool:
    url = raw.strip()
    parsed = urlparse(url)
    return parsed.scheme in schemes and bool(parsed.hostname)


def _expected(case: dict[str, object]) -> list[str]:
    """Independent oracle: the sorted setting names Req 4.2-4.4/4.9 say must be reported."""
    mode = str(case["TOKEN_MODE"]).strip().lower()
    if mode not in SUPPORTED_MODES:
        return ["TOKEN_MODE"]
    expected: list[str] = []
    if mode == "self":
        if not _url_ok(str(case["LIVEKIT_URL"]), LIVEKIT_SCHEMES):
            expected.append("LIVEKIT_URL")
        required = ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    else:
        if not _url_ok(str(case["CYGNUS_API_URL"]), CYGNUS_SCHEMES):
            expected.append("CYGNUS_API_URL")
        required = ("CYGNUS_API_KEY", "VOICE_INTEGRATION_ID")
    expected.extend(name for name in required if not str(case[name]).strip())
    if int(case["LIVEKIT_PLAYBACK_LATENCY_MS"]) <= 0:
        expected.append("LIVEKIT_PLAYBACK_LATENCY_MS")
    return sorted(expected)


def _leakable_values(case: dict[str, object]) -> list[str]:
    """Every generated distinctive token in the settings (keys, secrets, ids, hosts, modes).

    Fixed fragments such as "https://" legitimately appear in reasons, so only the random
    tokens are checked; they are present in every non-blank value except fixed mode words.
    """
    values: list[str] = []
    for value in case.values():
        if isinstance(value, str):
            values.extend(_TOKEN_RE.findall(value))
    return values


class ConfigCheckIsExactPropertyTests(SimpleTestCase):
    """Property 8: Config check is exact."""

    def test_problems_match_oracle_and_hold_no_values(self) -> None:
        seen_outcomes: set[str] = set()
        for seed in SEEDS:
            rng = random.Random(seed)
            for index in range(CASES_PER_SEED):
                case = _generate(rng)
                expected = _expected(case)
                mode = str(case["TOKEN_MODE"]).strip().lower()
                seen_outcomes.add(f"{mode if mode in SUPPORTED_MODES else 'unsupported'}:"
                                  f"{'ok' if not expected else 'problems'}")
                with self.subTest(seed=seed, index=index, case=case):
                    with override_settings(**case):
                        problems = voice_config_problems()
                    self.assertEqual(sorted(p.setting for p in problems), expected)
                    for problem in problems:
                        text = f"{problem} {problem!r}"
                        for value in _leakable_values(case):
                            self.assertNotIn(value, text)
        # The generator must actually reach every branch, or the property proves little.
        self.assertEqual(seen_outcomes, {"self:ok", "self:problems", "cygnus:ok",
                                         "cygnus:problems", "unsupported:problems"})
