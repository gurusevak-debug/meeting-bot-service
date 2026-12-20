"""Property 5: Secrets never leak (livekit-only-voice spec).

For seeded random values of LIVEKIT_API_SECRET, CYGNUS_API_KEY and LiveKit tokens, pushed
through every failure path we own (config problems, token errors, bridge state errors, the
join/bot API responses), none of the values appear in any captured output: log lines
(including tracebacks), TokenError/ConfigProblem text, Voice_Status errors or response bodies.

Stdlib `random.Random(seed)` with fixed seeds and `subTest` (no hypothesis). No network:
the Cygnus endpoint is an `httpx.MockTransport`, LiveKit is the fake rtc from
test_livekit_bridge, subprocesses are fakes.

**Validates: Requirements 4.7, 6.10, 7.4, 8.6**
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import string
from unittest import mock

import httpx
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from bots.bot_controller.voice_status import merge_bot_setting
from bots.livekit_bridge import bridge as bridge_module
from bots.livekit_bridge.config import BridgeConfig, voice_config_problems
from bots.livekit_bridge.token_source import (CygnusTokenSource, LiveKitCredentials,
                                              SelfMintedTokenSource, TokenError)
from bots.models import Bot, Meeting
from bots.test_auth_helpers import authenticate
from bots.test_livekit_bridge import (BOT_ID, CAPTURE_MONITOR, PLAYBACK_SINK, BridgeTestBase,
                                      FakeRoom, StateRecorder, _wait_until, fake_rtc)

SEEDS = range(20)
BRIDGE_SEEDS = range(8)          # each bridge run spins a thread; keep the suite fast
ALPHABET = string.ascii_letters + string.digits + "-_"
CYGNUS_URL = "https://cygnus.example.test"
JOIN_URL = "/api/bots/join/"


def random_secret(rng: random.Random, tag: str) -> str:
    """A 32-64 char value; the tag only helps reading a failure, the random tail makes it unique."""
    return tag + "".join(rng.choice(ALPHABET) for _ in range(rng.randint(32, 64)))


def secrets_for(rng: random.Random) -> dict[str, str]:
    return {"LIVEKIT_API_SECRET": random_secret(rng, "lks"),
            "CYGNUS_API_KEY": random_secret(rng, "cyk"),
            "TOKEN": random_secret(rng, "tok")}


def full_log_text(logs) -> str:
    """Every captured record fully formatted, tracebacks included."""
    formatter = logging.Formatter("%(levelname)s:%(name)s:%(message)s")
    return "\n".join(logs.output + [formatter.format(r) for r in logs.records])


class SecretAssertions:
    def assert_no_secret(self, text: str, secrets, where: str) -> None:
        for value in secrets:
            if value:
                self.assertNotIn(value, text, f"secret leaked into {where}")


def error_texts(exc: BaseException) -> str:
    return " | ".join([str(exc), repr(exc), repr(exc.args), repr(vars(exc))])


# ---- config problems ---------------------------------------------------------------------

def bad_voice_settings(rng: random.Random, s: dict[str, str]) -> dict:
    """Voice settings that fail the check in a random way while both secrets are set."""
    base = dict(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.example.test", LIVEKIT_API_KEY="key",
                LIVEKIT_API_SECRET=s["LIVEKIT_API_SECRET"], CYGNUS_API_URL=CYGNUS_URL,
                CYGNUS_API_KEY=s["CYGNUS_API_KEY"], VOICE_INTEGRATION_ID="7",
                LIVEKIT_PLAYBACK_LATENCY_MS=100)
    variant = rng.choice(["self_url", "self_key", "cygnus_vi", "cygnus_url", "bogus", "latency"])
    if variant == "self_url":
        base["LIVEKIT_URL"] = rng.choice(["", "not-a-url", "ftp://x"])
    elif variant == "self_key":
        base["LIVEKIT_API_KEY"] = " "
    elif variant == "cygnus_vi":
        base.update(TOKEN_MODE="cygnus", VOICE_INTEGRATION_ID="")
    elif variant == "cygnus_url":
        base.update(TOKEN_MODE="cygnus", CYGNUS_API_URL=rng.choice(["", "cygnus.test"]))
    elif variant == "bogus":
        base["TOKEN_MODE"] = rng.choice(["", "bogus", "SELFIE"])
    else:
        base["LIVEKIT_PLAYBACK_LATENCY_MS"] = rng.choice([0, -5])
    return base


class ConfigProblemRedactionTests(SecretAssertions, SimpleTestCase):
    def test_config_problems_never_contain_secret_values(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                with override_settings(**bad_voice_settings(rng, s)):
                    problems = voice_config_problems()
                    config = BridgeConfig.from_settings()
                self.assertTrue(problems)
                text = " | ".join([str(p) for p in problems] + [repr(p) for p in problems]
                                  + [repr(config), str(config)])
                self.assert_no_secret(text, s.values(), "config problems")


# ---- token sources -----------------------------------------------------------------------

def cygnus_failure_handler(rng: random.Random, s: dict[str, str]):
    """A MockTransport handler failing in a random way, echoing the key and a token."""
    echo = {"token": s["TOKEN"], "echo": s["CYGNUS_API_KEY"], "url": "wss://lk.test"}
    kind = rng.choice(["status", "not_json", "not_object", "missing", "reserved",
                       "unreachable", "timeout"])

    def handler(request: httpx.Request) -> httpx.Response:
        if kind == "status":
            return httpx.Response(rng.choice([400, 401, 403, 500, 502]), json=echo)
        if kind == "not_json":
            return httpx.Response(200, content=f"<html>{s['CYGNUS_API_KEY']} {s['TOKEN']}")
        if kind == "not_object":
            return httpx.Response(200, json=[s["TOKEN"], s["CYGNUS_API_KEY"]])
        if kind == "missing":
            body = {"url": "wss://lk.test", "token": s["TOKEN"], "room": "r", "identity": "i"}
            body[rng.choice(["url", "room", "identity"])] = rng.choice(["", None, 3])
            return httpx.Response(200, json=body)
        if kind == "reserved":
            return httpx.Response(200, json={"url": "wss://lk.test", "token": s["TOKEN"],
                                             "room": "r", "identity": "human_agent"})
        if kind == "unreachable":
            raise httpx.ConnectError(f"refused {s['CYGNUS_API_KEY']} {s['TOKEN']}",
                                     request=request)
        raise httpx.ReadTimeout(f"slow {s['CYGNUS_API_KEY']} {s['TOKEN']}", request=request)

    return handler


class TokenErrorRedactionTests(SecretAssertions, SimpleTestCase):
    def test_cygnus_token_errors_never_contain_key_token_or_body(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                source = CygnusTokenSource(
                    api_url=CYGNUS_URL, api_key=s["CYGNUS_API_KEY"], voice_integration_id="7",
                    transport=httpx.MockTransport(cygnus_failure_handler(rng, s)))
                with self.assertRaises(TokenError) as caught:
                    asyncio.run(source.fetch())
                err = caught.exception
                self.assertIsNone(err.__cause__)
                self.assert_no_secret(error_texts(err), s.values(), "TokenError")

    def test_self_minted_reserved_identity_error_never_contains_secret(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                bot_id = f"bot_{seed}"
                source = SelfMintedTokenSource(url="wss://lk.test", api_key="key",
                                               api_secret=s["LIVEKIT_API_SECRET"],
                                               bot_object_id=bot_id)
                # Force the reserved-identity guard for this bot's derived identity.
                with mock.patch("bots.livekit_bridge.tokens.RESERVED_IDENTITY",
                                f"meetbot-{bot_id}"):
                    with self.assertRaises(TokenError) as caught:
                        asyncio.run(source.fetch())
                self.assert_no_secret(error_texts(caught.exception), s.values(), "TokenError")

    def test_credentials_repr_never_contains_the_token(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                source = SelfMintedTokenSource(url="wss://lk.test", api_key="key",
                                               api_secret=s["LIVEKIT_API_SECRET"],
                                               bot_object_id=f"bot_{seed}")
                creds = asyncio.run(source.fetch())
                self.assert_no_secret(repr(creds), [creds.token, s["LIVEKIT_API_SECRET"]],
                                      "LiveKitCredentials repr")


# ---- bridge state errors and logs --------------------------------------------------------

class RecordingSource:
    """Wraps a real token source and remembers every token it handed out."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.tokens: list[str] = []

    async def fetch(self) -> LiveKitCredentials:
        creds = await self.inner.fetch()
        self.tokens.append(creds.token)
        return creds


class LeakyRoom(FakeRoom):
    """connect() always fails with an exception whose message carries the token and secrets."""

    error_factory = staticmethod(lambda token: ConnectionError(token))

    async def connect(self, url, token):
        FakeRoom.connect_attempts += 1
        raise LeakyRoom.error_factory(token)


def leaky_error_factory(rng: random.Random, s: dict[str, str]):
    exc_type = rng.choice([ConnectionError, OSError, RuntimeError, ValueError, KeyError])
    return lambda token: exc_type(
        f"server said: bad token {token} (secret {s['LIVEKIT_API_SECRET']}, "
        f"key {s['CYGNUS_API_KEY']})")


class BridgeRedactionTests(SecretAssertions, BridgeTestBase):
    def bridge_config(self, s: dict[str, str], token_mode: str) -> BridgeConfig:
        return BridgeConfig(token_mode=token_mode, url="wss://lk.test", api_key="key",
                            api_secret=s["LIVEKIT_API_SECRET"], cygnus_api_url=CYGNUS_URL,
                            cygnus_api_key=s["CYGNUS_API_KEY"], voice_integration_id="7",
                            max_reconnects=1, backoff_base_seconds=0.001,
                            stats_interval_seconds=3600.0, agent_join_warn_seconds=3600.0)

    def run_bridge(self, config: BridgeConfig, source, *, until_dead: bool) -> tuple[str, StateRecorder]:
        recorder = StateRecorder()
        bridge = bridge_module.LiveKitBridge(config, bot_object_id=BOT_ID,
                                             capture_monitor=CAPTURE_MONITOR,
                                             playback_sink=PLAYBACK_SINK,
                                             token_source=source, on_state=recorder)
        self.addCleanup(bridge.stop, 2)
        with self.assertLogs("bots", level="DEBUG") as logs:
            bridge.start()
            if until_dead:
                _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
            else:
                _wait_until(lambda: recorder.count("connected") >= 1, what="connected")
                bridge.stop()
        emitted = " | ".join(error for _, error in recorder.events)
        return full_log_text(logs) + "\n" + emitted, recorder

    def test_connect_errors_carrying_secrets_are_redacted_everywhere(self):
        for seed in BRIDGE_SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                rtc = fake_rtc()
                rtc.Room = LeakyRoom
                LeakyRoom.error_factory = staticmethod(leaky_error_factory(rng, s))
                source = RecordingSource(SelfMintedTokenSource(
                    url="wss://lk.test", api_key="key", api_secret=s["LIVEKIT_API_SECRET"],
                    bot_object_id=BOT_ID))
                with mock.patch.object(bridge_module, "rtc", rtc):
                    text, recorder = self.run_bridge(self.bridge_config(s, "self"), source,
                                                     until_dead=True)
                self.assertIn("gave_up", recorder.states)
                self.assertTrue(source.tokens)
                self.assert_no_secret(text, [s["LIVEKIT_API_SECRET"], s["CYGNUS_API_KEY"],
                                             *source.tokens], "bridge logs/state")

    def test_cygnus_token_failures_are_redacted_in_bridge_output(self):
        for seed in BRIDGE_SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                source = CygnusTokenSource(
                    api_url=CYGNUS_URL, api_key=s["CYGNUS_API_KEY"], voice_integration_id="7",
                    transport=httpx.MockTransport(cygnus_failure_handler(rng, s)))
                text, recorder = self.run_bridge(self.bridge_config(s, "cygnus"), source,
                                                 until_dead=True)
                self.assertIn("gave_up", recorder.states)
                self.assert_no_secret(text, s.values(), "bridge logs/state")

    def test_successful_sessions_never_log_secrets_or_tokens(self):
        for seed in BRIDGE_SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                FakeRoom.instances = []
                if rng.random() < 0.5:
                    mode = "self"
                    inner = SelfMintedTokenSource(url="wss://lk.test", api_key="key",
                                                  api_secret=s["LIVEKIT_API_SECRET"],
                                                  bot_object_id=BOT_ID)
                else:
                    mode = "cygnus"
                    body = {"url": "wss://lk.test", "token": s["TOKEN"], "room": "meet-x",
                            "identity": "meetbot-x"}
                    inner = CygnusTokenSource(
                        api_url=CYGNUS_URL, api_key=s["CYGNUS_API_KEY"],
                        voice_integration_id="7",
                        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
                source = RecordingSource(inner)
                text, _ = self.run_bridge(self.bridge_config(s, mode), source, until_dead=False)
                self.assert_no_secret(text, [*s.values(), *source.tokens], "bridge logs/state")


# ---- API responses -----------------------------------------------------------------------

def valid_voice_settings(s: dict[str, str]) -> dict:
    return dict(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.example.test", LIVEKIT_API_KEY="key",
                LIVEKIT_API_SECRET=s["LIVEKIT_API_SECRET"], CYGNUS_API_URL=CYGNUS_URL,
                CYGNUS_API_KEY=s["CYGNUS_API_KEY"], VOICE_INTEGRATION_ID="7",
                LIVEKIT_PLAYBACK_LATENCY_MS=100)


class ApiRedactionTests(SecretAssertions, APITestCase):
    def setUp(self) -> None:
        authenticate(self.client)
        patcher = mock.patch("bots.views.spawn_bot_process")   # never start a real bot
        self.mock_spawn = patcher.start()
        self.addCleanup(patcher.stop)

    def join(self, url: str, can_speak: bool = True):
        return self.client.post(JOIN_URL, {"meeting_url": url, "can_speak": can_speak},
                                format="json")

    def test_503_body_and_log_never_contain_secrets(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                with override_settings(**bad_voice_settings(rng, s)):
                    with self.assertLogs(level="DEBUG") as logs:
                        r = self.join(f"https://meet.google.com/aaa-{seed}")
                self.assertEqual(r.status_code, 503, r.content)
                self.assert_no_secret(r.content.decode() + full_log_text(logs), s.values(),
                                      "503 response/logs")

    def test_join_bodies_never_contain_secrets(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                url = f"https://meet.google.com/bbb-{seed}"
                with override_settings(**valid_voice_settings(s)):
                    with self.assertLogs(level="DEBUG") as logs:
                        logging.getLogger("bots").debug("capture start")   # never empty
                        created = self.join(url)
                        Bot.objects.filter(object_id=created.json()["object_id"]).update(
                            state=Bot.State.JOINED, last_heartbeat=timezone.now())
                        later = self.join(url)   # a later bot joins as a silent listener
                self.assertEqual(created.status_code, 201, created.content)
                self.assertEqual(later.status_code, 201, later.content)
                text = created.content.decode() + later.content.decode() + full_log_text(logs)
                self.assert_no_secret(text, s.values(), "201 responses/logs")

    def test_bot_detail_voice_status_never_contains_secrets(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                s = secrets_for(rng)
                meeting = Meeting.objects.create(meeting_url=f"https://meet.google.com/ccc-{seed}")
                bot = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                         can_speak=rng.random() < 0.7)
                # Voice_Status as the bridge emits it (redacted), plus stray keys that must not
                # be copied into the API: the serializer only exposes known keys.
                config = BridgeConfig(token_mode="self", url="wss://x", api_key="k",
                                      api_secret=s["LIVEKIT_API_SECRET"],
                                      cygnus_api_key=s["CYGNUS_API_KEY"])
                recorder = StateRecorder()
                bridge = bridge_module.LiveKitBridge(
                    config, bot_object_id=bot.object_id, capture_monitor="m",
                    playback_sink="p", token_source=None, on_state=recorder)
                bridge._current_token = s["TOKEN"]
                bridge._emit(rng.choice(["reconnecting", "gave_up", "stopped"]),
                             f"RuntimeError: {s['TOKEN']} {s['LIVEKIT_API_SECRET']} "
                             f"{s['CYGNUS_API_KEY']}")
                state, last_error = recorder.events[-1]
                merge_bot_setting(bot.pk, "voice", {
                    "state": state, "last_error": last_error, "updated_at": "now",
                    "token": s["TOKEN"], "api_secret": s["LIVEKIT_API_SECRET"]})
                merge_bot_setting(bot.pk, "debug", {"cygnus_api_key": s["CYGNUS_API_KEY"]})
                detail = self.client.get(f"/api/bots/{bot.object_id}/")
                listing = self.client.get("/api/bots/")
                self.assertEqual(detail.status_code, 200)
                text = detail.content.decode() + listing.content.decode()
                self.assert_no_secret(text, s.values(), "bot API")
                if bot.can_speak:
                    self.assertEqual(json.loads(detail.content)["voice"]["state"], state)
