# task.md — P17: Talk-permission gate (opt-in speaking; transcript-only by default)

Expands **P17** in `ALL_TASKS.md`. Make speaking an explicit per-bot opt-in decided at creation
time, with transcript-only as the secure default. Follow steps top-to-bottom. Legend: `[ ]`
todo, `[~]` doing, `[x]` verified done. Run from repo root with
`venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: a `Bot.can_speak` boolean field (+ migration), accepting/validating `can_speak` in
  the join request, threading it onto the created Bot, and adding `can_speak` to the ONE
  existing guard that starts the voice loop.
- OUT of scope: `system_prompt` / proactive-opening behaviour (that is P18 — do NOT add it here);
  modifying P13/P14/P15/P16 internals beyond adding `self.bot.can_speak` to the existing guard;
  any auth-tier/permission restriction on WHO may set `can_speak` (any authenticated caller may;
  restricting that is not in P17's acceptance).

## What already exists (quoted from the real files)
- `meet_bot/bots/models.py` — `Bot` currently has these fields (no `can_speak` yet):
  `object_id, meeting, name, role, state, settings, last_heartbeat, created_at, updated_at`.
  `role` was added as `role = models.CharField(max_length=16, choices=Role.choices)` — the new
  field follows this same "add a field + migration" pattern.
- `meet_bot/bots/bot_controller/bot_controller.py`:
  - `def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot") -> Bot:` — creates the
    bot with `Bot.objects.create(meeting=meeting, name=name, role=role, last_heartbeat=timezone.now())`.
  - `BotController.__init__(self, bot_id, ...)` does `self.bot = Bot.objects.select_related("meeting").get(id=bot_id)`,
    so `self.bot.can_speak` is available at runtime with no new CLI argument.
  - The voice loop is started in `run()` behind THIS exact guard (added in P16):
    ```python
                self._start_audio_server()

                if self.enable_media and self._audio is not None:
                    register_self_participant(self.meeting, self.bot.name)
                    self._ai_responder = AIResponder(
                        meeting=self.meeting, bot_identity=self.bot.object_id,
                        bot_display_name=self.bot.name, audio_injector=self._audio,
                        poll_seconds=self.poll_seconds,
                    )
                    self._ai_responder.start()
    ```
- `meet_bot/bots/serializers.py` — `JoinRequestSerializer` currently has `meeting_url`, `name`
  (default `"Meet Bot"`), `max_seconds`. No `can_speak`.
- `meet_bot/bots/views.py` — `BotViewSet.join` does
  `bot = elect_and_create_bot(data["meeting_url"], data["name"])` then
  `spawn_bot_process(bot, data["max_seconds"])`.
- `meet_bot/bots/test_join_api.py` — join tests use `APITestCase` + `authenticate(self.client)`
  (from `bots.test_auth_helpers`) because `/join/` requires auth (P4).

## Design (already decided — implement as-is)
- Add `Bot.can_speak = BooleanField(default=False)`. Default `False` = secure-by-default: a bot
  is transcript-only unless the create request explicitly opts in.
- `JoinRequestSerializer` accepts optional `can_speak` (default `False`); the `join` view passes
  it through `elect_and_create_bot(..., can_speak=...)` which stores it on the Bot.
- `BotController.run()` extends the existing guard to also require `self.bot.can_speak`. A
  transcript-only bot never starts `AIResponder` and never calls `register_self_participant`;
  it still records the transcript (captions → `Utterance`) exactly as before.

---

## Phase A — `Bot.can_speak` field + migration (test-first)

- [x] A1. Write the failing test that a new Bot defaults to NOT being able to speak:
  file: `meet_bot/bots/test_talk_permission.py` (new)
```python
from django.test import TestCase
from bots.models import Bot, Meeting


class CanSpeakFieldTests(TestCase):
    def test_can_speak_defaults_to_false(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        bot = Bot.objects.create(meeting=m, role=Bot.Role.TRANSCRIBER)
        self.assertFalse(bot.can_speak)
```
  Verify (must FAIL — field doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.CanSpeakFieldTests`

- [x] A2. Add the field, then make the migration:
  file: `meet_bot/bots/models.py` (inside `class Bot`, next to `role`/`state`)
```python
    # P17: speaking is opt-in. False = transcript-only (the AI voice loop never starts).
    can_speak = models.BooleanField(default=False)
```
  Commands:
  `venv/bin/python meet_bot/manage.py makemigrations bots`
  `venv/bin/python meet_bot/manage.py migrate`
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.CanSpeakFieldTests`

## Phase B — Serializer accepts `can_speak` (test-first)

- [x] B1. Write the failing tests: `can_speak` defaults to `False` when omitted, and is accepted
  when sent:
  file: `meet_bot/bots/test_talk_permission.py` (add a class)
```python
from bots.serializers import JoinRequestSerializer


class JoinSerializerCanSpeakTests(TestCase):
    def test_defaults_to_false_when_omitted(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertFalse(s.validated_data["can_speak"])

    def test_accepts_true_when_sent(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/abc",
                                        "can_speak": True})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertTrue(s.validated_data["can_speak"])
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.JoinSerializerCanSpeakTests`

- [x] B2. Add the field to the serializer:
  file: `meet_bot/bots/serializers.py` (inside `JoinRequestSerializer`, next to `max_seconds`)
```python
    can_speak = serializers.BooleanField(required=False, default=False)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.JoinSerializerCanSpeakTests`

## Phase C — Thread `can_speak` onto the created Bot (test-first)

- [x] C1. Write the failing tests: `elect_and_create_bot` stores `can_speak`, and the `join`
  view passes it through:
  file: `meet_bot/bots/test_talk_permission.py` (add a class)
```python
from unittest import mock
from rest_framework.test import APITestCase
from bots.bot_controller.bot_controller import elect_and_create_bot
from bots.test_auth_helpers import authenticate


class ElectStoresCanSpeakTests(TestCase):
    def test_elect_defaults_false_and_can_set_true(self):
        default_bot = elect_and_create_bot("https://meet.google.com/aaa", "B1")
        self.assertFalse(default_bot.can_speak)
        speaking_bot = elect_and_create_bot("https://meet.google.com/bbb", "B2", can_speak=True)
        self.assertTrue(speaking_bot.can_speak)


class JoinViewCanSpeakTests(APITestCase):
    def setUp(self):
        authenticate(self.client)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_persists_can_speak_true(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ccc", "can_speak": True},
                             format="json")
        self.assertEqual(r.status_code, 201)
        self.assertTrue(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_defaults_can_speak_false(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/",
                             {"meeting_url": "https://meet.google.com/ddd"}, format="json")
        self.assertFalse(Bot.objects.get(object_id=r.json()["object_id"]).can_speak)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.ElectStoresCanSpeakTests bots.test_talk_permission.JoinViewCanSpeakTests`

- [x] C2. Add the parameter to `elect_and_create_bot`:
  file: `meet_bot/bots/bot_controller/bot_controller.py`
```python
def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot",
                         can_speak: bool = False) -> Bot:
    # ... unchanged lines (get_or_create meeting, compute role) ...
    bot = Bot.objects.create(
        meeting=meeting, name=name, role=role, can_speak=can_speak,
        last_heartbeat=timezone.now(),
    )
    # ... unchanged (logger, return bot) ...
```
- [ ] C3. Pass it from the join view:
  file: `meet_bot/bots/views.py` (in `BotViewSet.join`, the `elect_and_create_bot` call)
```python
        bot = elect_and_create_bot(data["meeting_url"], data["name"], can_speak=data["can_speak"])
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.ElectStoresCanSpeakTests bots.test_talk_permission.JoinViewCanSpeakTests`

## Phase D — Gate the voice loop on `can_speak` (test-first)

- [x] D1. Write the failing tests: a `can_speak=False` bot never starts the responder / never
  registers itself; a `can_speak=True` bot does. Use the `FakeAdapter` already in
  `test_bot_controller.py` and mock the two start points so no real thread/DB work happens:
  file: `meet_bot/bots/test_talk_permission.py` (add a class)
```python
from unittest import mock
from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.test_bot_controller import FakeAdapter


class VoiceLoopGateTests(TestCase):
    @mock.patch("bots.bot_controller.bot_controller.register_self_participant")
    @mock.patch("bots.bot_controller.bot_controller.AIResponder")
    def test_transcript_only_bot_never_starts_voice_loop(self, MockResponder, mock_register):
        bot = elect_and_create_bot("https://meet.google.com/e1", "Quiet", can_speak=False)
        BotController(bot.id, adapter_factory=lambda: FakeAdapter(in_meeting_polls=1),
                      poll_seconds=0.0, max_seconds=5).run()
        MockResponder.assert_not_called()
        mock_register.assert_not_called()

    @mock.patch("bots.bot_controller.bot_controller.register_self_participant")
    @mock.patch("bots.bot_controller.bot_controller.AIResponder")
    def test_speaking_bot_starts_voice_loop(self, MockResponder, mock_register):
        bot = elect_and_create_bot("https://meet.google.com/e2", "Talker", can_speak=True)
        # enable_media=True is the default, but the real virtual mic can't start in tests, so
        # force self._audio to exist by patching _start_virtual_mic to set it to a stub.
        controller = BotController(bot.id, adapter_factory=lambda: FakeAdapter(in_meeting_polls=1),
                                   poll_seconds=0.0, max_seconds=5)
        controller._start_virtual_mic = lambda: setattr(controller, "_audio", mock.Mock())
        controller.run()
        MockResponder.assert_called_once()
        mock_register.assert_called_once()
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.VoiceLoopGateTests`

- [x] D2. Add `self.bot.can_speak` to the existing guard in `run()`:
  file: `meet_bot/bots/bot_controller/bot_controller.py`
```python
                if self.bot.can_speak and self.enable_media and self._audio is not None:
                    register_self_participant(self.meeting, self.bot.name)
                    self._ai_responder = AIResponder(
                        meeting=self.meeting, bot_identity=self.bot.object_id,
                        bot_display_name=self.bot.name, audio_injector=self._audio,
                        poll_seconds=self.poll_seconds,
                    )
                    self._ai_responder.start()
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_talk_permission.VoiceLoopGateTests`

- [x] D3. (Optional) expose the mode in API responses:
  file: `meet_bot/bots/serializers.py` (`BotSerializer.Meta.fields`) — add `"can_speak"` to the
  list. Verify: `venv/bin/python meet_bot/manage.py test bots.test_join_api`

## Phase E — Full offline verification (no API keys, no meeting)

- [x] E1. Whole suite + system check green:
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase F — LIVE milestone: opt-in actually gates speaking

- [x] F1. Rebuild if using Docker: `docker compose up -d --build app`.
- [x] F2. Create a TRANSCRIPT-ONLY bot (omit `can_speak`) via a real join, admit it, and speak
  to it:
  `curl -X POST https://localhost/api/bots/join/ -k -H "Authorization: Token YOUR_TOKEN" -H "Content-Type: application/json" -d '{"meeting_url":"https://meet.google.com/your-code","name":"Quiet Bot","max_seconds":300}'`
  Verify (BY EAR/observation): it NEVER speaks, but the transcript still fills — check
  `GET /api/meetings/<id>/transcript/` shows your words as `Utterance` rows.
- [x] F3. Create a SPEAKING bot with `"can_speak": true` in the same way, admit it, speak, pause.
  Verify: it speaks an AI reply back exactly as under P16. So speaking is now strictly opt-in.
- [x] F4. When E1 is green and F2/F3 behave, P17's acceptance is met — leave the P17 `[x]` mark
  to your normal workflow.md close-out.

---

## One deviation you should know about
In D1's "speaking bot" test I patch `controller._start_virtual_mic` to stub `self._audio`,
because the real virtual mic (`pactl`/PulseAudio) can't start in the test environment, so
`self._audio` would be `None` and the guard would (correctly) skip the responder — which would
make the "speaking bot starts the loop" assertion impossible to test without that stub. This
touches only the TEST, not `BotController`; the production guard is unchanged. (The transcript-
only test needs no such stub — it asserts the loop does NOT start, which holds regardless.)
