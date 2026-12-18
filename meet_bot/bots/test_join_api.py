"""Join API contract (livekit-only-voice spec, Req 3.3, 4.5, 4.8, 4.10, 8.1-8.6, 8.8)."""

from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from bots.test_join_service import allow_callback_urls
from bots.models import Bot, Meeting
from bots.test_auth_helpers import authenticate

JOIN_URL = "/api/bots/join/"
MEET_URL = "https://meet.google.com/abc-defg-hij"

# Every voice setting is pinned so the developer's .env never leaks into these tests.
VALID_VOICE = dict(
    TOKEN_MODE="self",
    LIVEKIT_URL="wss://livekit.example.test",
    LIVEKIT_API_KEY="test-key",
    LIVEKIT_API_SECRET="test-secret-value",
    CYGNUS_API_URL="",
    CYGNUS_API_KEY="",
    VOICE_INTEGRATION_ID="",
    LIVEKIT_PLAYBACK_LATENCY_MS=100,
)
BAD_VOICE = {**VALID_VOICE, "LIVEKIT_API_SECRET": ""}
SYSTEM_PROMPT_MESSAGE_FRAGMENT = "Cygnus workflow"


def error_records(logs) -> list:
    return [r for r in logs.records if r.levelname == "ERROR"]


class AuthenticatedJoinTestCase(APITestCase):
    def setUp(self) -> None:
        # join() is protected since P4 — log in first.
        authenticate(self.client)
        patcher = mock.patch("bots.views.spawn_bot_process")   # never start a real bot
        self.mock_spawn = patcher.start()
        self.addCleanup(patcher.stop)

    def join(self, body: dict):
        # The bot process is spawned on transaction commit; run those callbacks.
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(JOIN_URL, body, format="json")

    def assert_nothing_created(self, meetings: int = 0, bots: int = 0) -> None:
        self.assertEqual(Meeting.objects.count(), meetings)
        self.assertEqual(Bot.objects.count(), bots)
        self.mock_spawn.assert_not_called()


@override_settings(**VALID_VOICE)
class JoinApiTests(AuthenticatedJoinTestCase):
    def test_join_creates_bot_and_returns_urls(self):
        r = self.join({"meeting_url": MEET_URL, "name": "API Bot"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Bot.objects.count(), 1)
        self.mock_spawn.assert_called_once()
        body = r.json()
        self.assertEqual(body["role"], "transcriber")   # first bot for the meeting
        for key in ("transcript_url", "live_url", "talk_url"):
            self.assertIn(key, body)
        meeting = Meeting.objects.get()
        self.assertEqual(body["meeting"], meeting.object_id)
        self.assertEqual(body["occurrence_outcome"], "created")
        self.assertEqual(body["occurrence_index"], 1)
        self.assertEqual(body["occurrence_date"], meeting.occurrence_date.isoformat())
        self.assertEqual(body["title"], "")
        self.assertIsInstance(body["warnings"], list)
        base = f"/api/meetings/{meeting.object_id}"
        self.assertEqual(body["final_transcript_url"], f"{base}/final-transcript/")
        self.assertEqual(body["best_transcript_url"], f"{base}/best-transcript/")
        self.assertEqual(body["processing_url"], f"{base}/processing/")
        self.assertEqual(body["dashboard_url"], f"/dashboard/meetings/{meeting.object_id}/")

    def test_second_bot_same_url_becomes_listener(self):
        first = self.join({"meeting_url": MEET_URL}).json()
        r = self.join({"meeting_url": MEET_URL})
        self.assertEqual(r.json()["role"], "listener")
        self.assertEqual(r.json()["occurrence_outcome"], "joined")
        self.assertEqual(r.json()["meeting"], first["meeting"])

    def test_speaking_bot_with_valid_config_is_created(self):
        r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)
        self.mock_spawn.assert_called_once()


class VoiceConfigCheckTests(AuthenticatedJoinTestCase):
    @override_settings(**BAD_VOICE)
    def test_speaking_bot_with_bad_config_returns_503_with_problems(self):
        with self.assertLogs(level="ERROR") as logs:
            r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 503, r.content)
        body = r.json()
        self.assertEqual(body["detail"], "Voice is not configured.")
        self.assertEqual(body["problems"], [{"setting": "LIVEKIT_API_SECRET", "reason": "is empty"}])
        self.assert_nothing_created()
        errors = error_records(logs)
        self.assertEqual(len(errors), 1)
        self.assertIn("LIVEKIT_API_SECRET", errors[0].getMessage())

    @override_settings(**{**BAD_VOICE, "LIVEKIT_URL": "", "LIVEKIT_API_KEY": " "})
    def test_503_lists_every_problem(self):
        with self.assertLogs(level="ERROR"):
            r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 503)
        settings_named = {p["setting"] for p in r.json()["problems"]}
        self.assertEqual(settings_named, {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"})
        for problem in r.json()["problems"]:
            self.assertEqual(set(problem), {"setting", "reason"})

    @override_settings(**BAD_VOICE)
    def test_503_leaves_existing_rows_unchanged(self):
        meeting = Meeting.objects.create(meeting_url=MEET_URL)
        existing = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                      state=Bot.State.JOINED, last_heartbeat=timezone.now())
        before = Bot.objects.filter(pk=existing.pk).values().get()
        meeting_before = Meeting.objects.filter(pk=meeting.pk).values().get()
        with self.assertLogs(level="ERROR"):
            r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 503)
        self.assert_nothing_created(meetings=1, bots=1)
        self.assertEqual(Bot.objects.filter(pk=existing.pk).values().get(), before)
        self.assertEqual(Meeting.objects.filter(pk=meeting.pk).values().get(), meeting_before)

    @override_settings(**{**VALID_VOICE, "TOKEN_MODE": "cygnus",
                          "CYGNUS_API_URL": "https://cygnus.example.test",
                          "CYGNUS_API_KEY": "cygnus-secret-value", "VOICE_INTEGRATION_ID": ""})
    def test_503_never_echoes_secret_values(self):
        with self.assertLogs(level="ERROR") as logs:
            r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 503)
        self.assertEqual([p["setting"] for p in r.json()["problems"]], ["VOICE_INTEGRATION_ID"])
        for secret in ("cygnus-secret-value", "test-secret-value"):
            self.assertNotIn(secret, r.content.decode())
            self.assertNotIn(secret, "\n".join(logs.output))

    @override_settings(**BAD_VOICE)
    def test_non_speaking_bot_skips_the_config_check(self):
        r = self.join({"meeting_url": MEET_URL, "can_speak": False})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertFalse(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)
        self.mock_spawn.assert_called_once()

    @override_settings(**{**VALID_VOICE, "TOKEN_MODE": "bogus"})
    def test_unsupported_token_mode_is_the_only_problem(self):
        with self.assertLogs(level="ERROR"):
            r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 503)
        self.assertEqual([p["setting"] for p in r.json()["problems"]], ["TOKEN_MODE"])


@override_settings(**VALID_VOICE)
class SpeakingBotConflictTests(AuthenticatedJoinTestCase):
    def _live_speaking_bot(self) -> Bot:
        meeting = Meeting.objects.create(meeting_url=MEET_URL)
        return Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                  state=Bot.State.JOINED, can_speak=True,
                                  last_heartbeat=timezone.now())

    def test_second_speaking_bot_returns_409_naming_the_existing_bot(self):
        existing = self._live_speaking_bot()
        r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json(), {"detail": "Meeting already has a speaking bot.",
                                    "speaking_bot": existing.object_id})
        self.assert_nothing_created(meetings=1, bots=1)

    def test_non_speaking_bot_is_not_blocked_by_a_speaking_bot(self):
        self._live_speaking_bot()
        r = self.join({"meeting_url": MEET_URL, "can_speak": False})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["role"], "listener")


@override_settings(**VALID_VOICE)
class SystemPromptRejectedTests(AuthenticatedJoinTestCase):
    def _assert_rejected(self, body: dict) -> None:
        r = self.join({"meeting_url": MEET_URL, **body})
        self.assertEqual(r.status_code, 400, r.content)
        errors = r.json()
        self.assertIn("system_prompt", errors)
        self.assertIn(SYSTEM_PROMPT_MESSAGE_FRAGMENT, str(errors["system_prompt"]))
        self.assert_nothing_created()

    def test_string_prompt_rejected_with_can_speak_true(self):
        self._assert_rejected({"can_speak": True, "system_prompt": "Host the standup."})

    def test_string_prompt_rejected_with_can_speak_false(self):
        self._assert_rejected({"can_speak": False, "system_prompt": "hi"})

    def test_empty_prompt_rejected(self):
        self._assert_rejected({"can_speak": True, "system_prompt": ""})

    def test_null_prompt_rejected(self):
        self._assert_rejected({"system_prompt": None})


@override_settings(**VALID_VOICE)
class FieldValidationTests(AuthenticatedJoinTestCase):
    def _assert_invalid(self, body: dict, *fields: str) -> None:
        r = self.join(body)
        self.assertEqual(r.status_code, 400, r.content)
        for field in fields:
            self.assertIn(field, r.json())
        self.assert_nothing_created()

    def test_missing_meeting_url(self):
        self._assert_invalid({"name": "Bot"}, "meeting_url")

    def test_rejects_non_google_meet_url(self):
        self._assert_invalid({"meeting_url": "https://zoom.us/j/123"}, "meeting_url")

    def test_meeting_url_too_long(self):
        self._assert_invalid({"meeting_url": MEET_URL + "?x=" + "a" * 2048}, "meeting_url")

    def test_name_too_long(self):
        self._assert_invalid({"meeting_url": MEET_URL, "name": "n" * 256}, "name")

    def test_empty_name(self):
        self._assert_invalid({"meeting_url": MEET_URL, "name": ""}, "name")

    def test_max_seconds_below_minimum(self):
        self._assert_invalid({"meeting_url": MEET_URL, "max_seconds": 9}, "max_seconds")

    def test_max_seconds_above_maximum(self):
        self._assert_invalid({"meeting_url": MEET_URL, "max_seconds": 86401}, "max_seconds")

    def test_max_seconds_not_an_integer(self):
        self._assert_invalid({"meeting_url": MEET_URL, "max_seconds": "abc"}, "max_seconds")
        self._assert_invalid({"meeting_url": MEET_URL, "max_seconds": 12.5}, "max_seconds")

    def test_can_speak_not_a_boolean(self):
        self._assert_invalid({"meeting_url": MEET_URL, "can_speak": "maybe"}, "can_speak")

    def test_every_invalid_field_is_named(self):
        self._assert_invalid(
            {"meeting_url": "https://zoom.us/j/1", "name": "n" * 256,
             "max_seconds": 5, "can_speak": "maybe"},
            "meeting_url", "name", "max_seconds", "can_speak",
        )

    def test_max_seconds_bounds_are_inclusive(self):
        for value in (10, 86400):
            r = self.join({"meeting_url": MEET_URL, "max_seconds": value})
            self.assertEqual(r.status_code, 201, r.content)


@override_settings(**VALID_VOICE)
class BotResponseShapeTests(AuthenticatedJoinTestCase):
    def test_join_response_has_can_speak_and_empty_voice_and_no_prompt(self):
        r = self.join({"meeting_url": MEET_URL, "can_speak": True})
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertIs(body["can_speak"], True)
        self.assertEqual(body["voice"], {})   # bridge has not started yet
        self.assertNotIn("system_prompt", body)

    def test_non_speaking_join_response_has_empty_voice(self):
        body = self.join({"meeting_url": MEET_URL}).json()
        self.assertIs(body["can_speak"], False)
        self.assertEqual(body["voice"], {})
        self.assertNotIn("system_prompt", body)

    def _bot_with_voice(self, can_speak: bool, voice: dict) -> Bot:
        meeting = Meeting.objects.create(meeting_url=MEET_URL)
        return Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                  can_speak=can_speak, settings={"voice": voice})

    def test_read_response_copies_only_known_voice_keys(self):
        voice = {"state": "connected", "last_error": "",
                 "updated_at": "2026-10-19T10:00:00+00:00",
                 "token": "leaky-token", "extra": 1}
        bot = self._bot_with_voice(True, voice)
        body = self.client.get(f"/api/bots/{bot.object_id}/").json()
        self.assertEqual(body["voice"], {"state": "connected", "last_error": "",
                                         "updated_at": "2026-10-19T10:00:00+00:00"})
        self.assertIs(body["can_speak"], True)
        self.assertNotIn("system_prompt", body)
        self.assertNotIn("leaky-token", str(body))

    def test_read_response_voice_is_empty_for_non_speaking_bot(self):
        bot = self._bot_with_voice(False, {"state": "connected", "last_error": ""})
        body = self.client.get(f"/api/bots/{bot.object_id}/").json()
        self.assertEqual(body["voice"], {})

    def test_read_response_voice_is_empty_before_bridge_starts(self):
        meeting = Meeting.objects.create(meeting_url=MEET_URL)
        bot = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER, can_speak=True)
        body = self.client.get(f"/api/bots/{bot.object_id}/").json()
        self.assertEqual(body["voice"], {})

    def test_list_response_includes_voice(self):
        self._bot_with_voice(True, {"state": "gave_up", "last_error": "timeout"})
        body = self.client.get("/api/bots/").json()
        rows = body["results"] if isinstance(body, dict) else body
        self.assertEqual(rows[0]["voice"], {"state": "gave_up", "last_error": "timeout"})


@override_settings(**VALID_VOICE, TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi", "fr", "de", "es", "it"],
                   TRANSCRIPT_ENABLED=True, TRANSCRIPT_LLM_API_KEY="")
class JoinOptionsTests(AuthenticatedJoinTestCase):
    """Occurrence options on the join API (post-meeting-llm-transcript Req 17.1, 17.2, 17.4)."""

    def test_options_are_stored_on_the_occurrence(self):
        # A callback URL needs the signing secret and a public host since task 7.4.
        with allow_callback_urls():
            r = self.join({"meeting_url": MEET_URL, "title": "Standup",
                           "post_process": False, "translate_to": ["HI", "fr"],
                           "language_hints": ["en"],
                           "callback_url": "https://hooks.example.test/done"})
        self.assertEqual(r.status_code, 201, r.content)
        meeting = Meeting.objects.get()
        self.assertEqual(r.json()["title"], "Standup")
        self.assertEqual(meeting.title, "Standup")
        self.assertFalse(meeting.post_process)
        self.assertEqual(meeting.options, {"translate_to": ["hi", "fr"], "language_hints": ["en"],
                                           "callback_urls": ["https://hooks.example.test/done"]})

    def test_later_join_merges_options(self):
        self.join({"meeting_url": MEET_URL, "post_process": False, "translate_to": ["hi"]})
        r = self.join({"meeting_url": MEET_URL, "title": "Late title", "post_process": True,
                       "translate_to": ["fr", "hi"]})
        self.assertEqual(r.status_code, 201, r.content)
        meeting = Meeting.objects.get()
        self.assertTrue(meeting.post_process)
        self.assertEqual(meeting.options["translate_to"], ["hi", "fr"])
        self.assertEqual(meeting.title, "Late title")

    def test_post_process_defaults_to_transcript_enabled(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), override_settings(TRANSCRIPT_ENABLED=enabled):
                url = f"https://meet.google.com/abc-defg-{'xy' if enabled else 'zw'}z"
                r = self.join({"meeting_url": url})
                self.assertEqual(r.status_code, 201, r.content)
                self.assertEqual(Meeting.objects.get(object_id=r.json()["meeting"]).post_process,
                                 enabled)

    def test_unknown_language_is_400_naming_the_code(self):
        r = self.join({"meeting_url": MEET_URL, "translate_to": ["xx"]})
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("xx", str(r.json()["translate_to"]))
        r = self.join({"meeting_url": MEET_URL, "language_hints": ["en", "qq"]})
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("qq", str(r.json()["language_hints"]))
        self.assert_nothing_created()

    def test_title_too_long_is_400(self):
        r = self.join({"meeting_url": MEET_URL, "title": "t" * 201})
        self.assertEqual(r.status_code, 400)
        self.assert_nothing_created()

    def test_merge_past_the_cap_is_400_and_creates_no_bot(self):
        self.join({"meeting_url": MEET_URL, "translate_to": ["en", "hi", "fr"]})
        self.mock_spawn.reset_mock()
        r = self.join({"meeting_url": MEET_URL, "translate_to": ["de", "es", "it"]})
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("translate_to", r.json())
        self.assert_nothing_created(meetings=1, bots=1)
        self.assertEqual(Meeting.objects.get().options["translate_to"], ["en", "hi", "fr"])

    def test_missing_api_key_gives_a_post_processing_warning(self):
        r = self.join({"meeting_url": MEET_URL})
        self.assertEqual(r.status_code, 201)
        warnings = r.json()["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("post_processing", warnings[0])
        self.assertIn("TRANSCRIPT_LLM_API_KEY", warnings[0])

    @override_settings(TRANSCRIPT_LLM_API_KEY="sk-test-not-real")
    def test_no_warning_with_api_key_or_without_post_process(self):
        self.assertEqual(self.join({"meeting_url": MEET_URL}).json()["warnings"], [])
        with override_settings(TRANSCRIPT_LLM_API_KEY=""):
            other = "https://meet.google.com/abc-defg-xyz"
            body = self.join({"meeting_url": other, "post_process": False}).json()
        self.assertEqual(body["warnings"], [])


@override_settings(**VALID_VOICE)
class SpawnOnCommitTests(AuthenticatedJoinTestCase):
    def test_spawn_waits_for_the_commit(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            r = self.client.post(JOIN_URL, {"meeting_url": MEET_URL}, format="json")
        self.assertEqual(r.status_code, 201)
        self.mock_spawn.assert_not_called()       # not before the commit
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        self.mock_spawn.assert_called_once()
        self.assertEqual(self.mock_spawn.call_args.args[0].object_id, r.json()["object_id"])

    def test_rejected_join_registers_no_spawn(self):
        meeting = Meeting.objects.create(meeting_url=MEET_URL)
        Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER, state=Bot.State.JOINED,
                           can_speak=True, last_heartbeat=timezone.now())
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            r = self.client.post(JOIN_URL, {"meeting_url": MEET_URL, "can_speak": True},
                                 format="json")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(callbacks, [])
        self.mock_spawn.assert_not_called()


@override_settings(**VALID_VOICE)
class UnauthenticatedJoinTests(APITestCase):
    @mock.patch("bots.views.spawn_bot_process")
    def test_join_without_a_token_is_rejected(self, mock_spawn):
        r = APIClient().post(JOIN_URL, {"meeting_url": MEET_URL, "can_speak": True},
                             format="json")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(Meeting.objects.count(), 0)
        self.assertEqual(Bot.objects.count(), 0)
        mock_spawn.assert_not_called()
