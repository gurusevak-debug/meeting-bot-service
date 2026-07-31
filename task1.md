# task.md — P18: System prompt + proactive opening (why the bot is there / how it behaves)

Expands **P18** in `ALL_TASKS.md`. Give a conversational bot a `system_prompt` that reaches the
AI provider on EVERY turn, and — when a prompt is set — have it open the meeting once, unprompted,
without racing the normal turn loop. Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing,
`[x]` verified done. Run from repo root with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: `Bot.system_prompt` + `Meeting.opening_done` fields (+ migration); serializer
  `system_prompt` field + cross-field validation; threading `system_prompt` through
  `elect_and_create_bot`/the join view (same pattern P17 used for `can_speak`); prepending a
  system entry into every turn's context in `AIResponder.run_once`; the atomic one-time
  `opening_done` claim and the proactive opening step that bypasses normal turn-taking.
- OUT of scope: the optional filler/backchannel layer (part of P16, unrelated); fallback STT
  (P19); any UI for entering a prompt (API/JSON only); changing WHO may set `can_speak`
  (still out of scope, per P17); modifying P13/P14/P15 internals.

## What already exists (quoted from the real, post-P17 files)
- `meet_bot/bots/models.py`:
  - `Meeting` has `active_responder_turn = models.BigIntegerField(default=0)` and
    `active_responder = models.CharField(max_length=32, blank=True, default="")` — no
    `opening_done` yet.
  - `Bot` has `can_speak = models.BooleanField(default=False)` (added in P17) — no
    `system_prompt` yet.
- `meet_bot/bots/serializers.py` — `JoinRequestSerializer` has `meeting_url`, `name`,
  `max_seconds`, `can_speak = serializers.BooleanField(required=False, default=False)`, and a
  `validate_meeting_url`. There is no `validate()` (cross-field) method yet.
- `meet_bot/bots/bot_controller/bot_controller.py`:
  - `def elect_and_create_bot(meeting_url, name="Meet Bot", can_speak=False) -> Bot:` creates the
    bot with `Bot.objects.create(meeting=meeting, name=name, role=role, can_speak=can_speak, last_heartbeat=timezone.now())`.
  - The join view calls
    `elect_and_create_bot(data["meeting_url"], data["name"], can_speak=data["can_speak"])`
    (`meet_bot/bots/views.py`).
  - The voice-loop guard in `run()` (post-P17) is exactly:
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
- `meet_bot/bots/bot_controller/turn_taking.py` — `claim_turn` uses the atomic idiom we mirror:
  `Meeting.objects.filter(pk=meeting.pk).exclude(active_responder_turn=marker).update(...)` and
  returns `claimed == 1`. For the opening we use the simpler one-shot form
  `Meeting.objects.filter(pk=meeting.pk, opening_done=False).update(opening_done=True)`.
- `meet_bot/bots/bot_controller/ai_responder.py` — current `AIResponder`:
  - `__init__(self, meeting, bot_identity, bot_display_name, audio_injector, poll_seconds=2.0)`
    (no `system_prompt` param yet).
  - `run_once` does: `if not turn_boundary_reached(self.meeting): return` →
    `if not claim_turn(self.meeting, self.bot_identity): return` → `context = build_context(self.meeting)`
    → `reply = get_response_provider().generate_reply(context)` → `synthesize` → `play_wav_into_meeting`.
  - `_loop` calls `run_once` repeatedly until `stop()`.
  - Module already imports `turn_boundary_reached, claim_turn, get_response_provider,
    build_context, get_tts_provider, play_wav_into_meeting` and `Participant` from `bots.models`.
- `meet_bot/bots/ai/context.py` — `build_context(meeting, limit=20) -> list[dict]` returns
  `{"speaker": ..., "text": ...}` dicts. The provider only sees a `list[dict]`, so prepending a
  `{"speaker": "system", "text": ...}` entry needs NO change to P13's abstraction.
- Test helpers to reuse (name them, don't assume): `FakeAdapter` lives in
  `meet_bot/bots/test_bot_controller.py`; `authenticate(client)` lives in
  `meet_bot/bots/test_auth_helpers.py`.

## Design (already decided — implement as-is)
- Add `Bot.system_prompt` (free text, default `""`) and `Meeting.opening_done` (bool, default
  `False`, the one-time atomic opening claim).
- Serializer accepts optional `system_prompt` (max 2000 chars, default `""`) and rejects it with
  400 if `can_speak` is False. Thread it onto the Bot exactly like `can_speak`.
- `AIResponder` gains a `system_prompt`; `run_once` prepends `{"speaker":"system","text":prompt}`
  to the freshly built context every turn (only when set). A one-time opening step runs once when
  the thread starts: if a prompt is set AND this bot wins the atomic `opening_done` claim, it
  speaks an opening built from just the prompt, bypassing `turn_boundary_reached`/`claim_turn`.

---

## Phase A — `Bot.system_prompt` + `Meeting.opening_done` fields + migration (test-first)

- [x] A1. Write the failing test for the new defaults:
  file: `meet_bot/bots/test_system_prompt.py` (new)
```python
from django.test import TestCase
from bots.models import Bot, Meeting


class NewFieldDefaultsTests(TestCase):
    def test_bot_system_prompt_defaults_empty(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        self.assertEqual(Bot.objects.create(meeting=m, role=Bot.Role.TRANSCRIBER).system_prompt, "")

    def test_meeting_opening_done_defaults_false(self):
        self.assertFalse(Meeting.objects.create(meeting_url="https://meet.google.com/y").opening_done)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.NewFieldDefaultsTests`

- [x] A2. Add the fields, then migrate:
  file: `meet_bot/bots/models.py` (inside `class Bot`, next to `can_speak`)
```python
    # P18: what the bot is there for / how to behave. Sent to the AI provider every turn.
    system_prompt = models.TextField(blank=True, default="")
```
  file: `meet_bot/bots/models.py` (inside `class Meeting`, next to `active_responder`)
```python
    # P18: one-time atomic claim for the proactive opening (only one bot opens the meeting).
    opening_done = models.BooleanField(default=False)
```
  Commands:
  `venv/bin/python meet_bot/manage.py makemigrations bots`
  `venv/bin/python meet_bot/manage.py migrate`
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.NewFieldDefaultsTests`

## Phase B — Serializer field + cross-field validation (test-first)

- [x] B1. Write the failing tests:
  file: `meet_bot/bots/test_system_prompt.py` (add a class)
```python
from bots.serializers import JoinRequestSerializer


class JoinSerializerSystemPromptTests(TestCase):
    def test_defaults_to_empty_when_omitted(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data["system_prompt"], "")

    def test_accepted_with_can_speak_true(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "can_speak": True, "system_prompt": "Host the standup."})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data["system_prompt"], "Host the standup.")

    def test_rejected_when_can_speak_false(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "system_prompt": "hi"})   # can_speak defaults False
        self.assertFalse(s.is_valid())

    def test_rejected_when_too_long(self):
        s = JoinRequestSerializer(data={"meeting_url": "https://meet.google.com/a",
                                        "can_speak": True, "system_prompt": "x" * 2001})
        self.assertFalse(s.is_valid())
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.JoinSerializerSystemPromptTests`

- [x] B2. Add the field + cross-field `validate`:
  file: `meet_bot/bots/serializers.py` (in `JoinRequestSerializer`, after `can_speak`)
```python
    system_prompt = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=2000
    )

    def validate(self, data):
        if data.get("system_prompt") and not data.get("can_speak"):
            raise serializers.ValidationError(
                "system_prompt is only allowed when can_speak is true."
            )
        return data
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.JoinSerializerSystemPromptTests`

## Phase C — Thread `system_prompt` onto the created Bot (test-first)

- [x] C1. Write the failing tests (mirror P17's `can_speak` threading):
  file: `meet_bot/bots/test_system_prompt.py` (add classes)
```python
from unittest import mock
from rest_framework.test import APITestCase
from bots.bot_controller.bot_controller import elect_and_create_bot
from bots.test_auth_helpers import authenticate


class ElectStoresSystemPromptTests(TestCase):
    def test_elect_stores_prompt(self):
        bot = elect_and_create_bot("https://meet.google.com/c1", "B", can_speak=True,
                                   system_prompt="Be helpful.")
        self.assertEqual(bot.system_prompt, "Be helpful.")


class JoinViewSystemPromptTests(APITestCase):
    def setUp(self):
        authenticate(self.client)

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_persists_prompt(self, _mock_spawn):
        from bots.models import Bot
        r = self.client.post("/api/bots/join/", {
            "meeting_url": "https://meet.google.com/c2", "can_speak": True,
            "system_prompt": "Kick off the retro.",
        }, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Bot.objects.get(object_id=r.json()["object_id"]).system_prompt,
                         "Kick off the retro.")

    @mock.patch("bots.views.spawn_bot_process")
    def test_join_rejects_prompt_without_can_speak(self, _mock_spawn):
        r = self.client.post("/api/bots/join/", {
            "meeting_url": "https://meet.google.com/c3", "system_prompt": "hi",
        }, format="json")
        self.assertEqual(r.status_code, 400)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ElectStoresSystemPromptTests bots.test_system_prompt.JoinViewSystemPromptTests`

- [x] C2. Add the parameter to `elect_and_create_bot`:
  file: `meet_bot/bots/bot_controller/bot_controller.py`
```python
def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot",
                         can_speak: bool = False, system_prompt: str = "") -> Bot:
    # ... unchanged (get_or_create meeting, compute role) ...
    bot = Bot.objects.create(
        meeting=meeting, name=name, role=role, can_speak=can_speak,
        system_prompt=system_prompt, last_heartbeat=timezone.now(),
    )
    # ... unchanged (logger, return bot) ...
```
- [x] C3. Pass it from the join view:
  file: `meet_bot/bots/views.py` (in `BotViewSet.join`, the `elect_and_create_bot` call)
```python
        bot = elect_and_create_bot(
            data["meeting_url"], data["name"],
            can_speak=data["can_speak"], system_prompt=data["system_prompt"],
        )
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ElectStoresSystemPromptTests bots.test_system_prompt.JoinViewSystemPromptTests`

## Phase D — Prepend the system entry to EVERY turn's context (test-first)

- [x] D1. Write the failing tests (no DB needed — every DB call is mocked; `meeting` is a Mock):
  file: `meet_bot/bots/test_system_prompt.py` (add a class)
```python
from django.test import SimpleTestCase
from bots.bot_controller import ai_responder

P = "bots.bot_controller.ai_responder."


class ContextSystemEntryTests(SimpleTestCase):
    def _run_with(self, system_prompt):
        with mock.patch(P + "turn_boundary_reached", return_value=True), \
             mock.patch(P + "claim_turn", return_value=True), \
             mock.patch(P + "build_context", return_value=[{"speaker": "Alice", "text": "hi"}]), \
             mock.patch(P + "get_response_provider") as get_ai, \
             mock.patch(P + "get_tts_provider") as get_tts, \
             mock.patch(P + "play_wav_into_meeting"):
            get_ai.return_value.generate_reply.return_value = "ok"
            get_tts.return_value.synthesize.return_value = b"WAV"
            r = ai_responder.AIResponder(meeting=mock.Mock(), bot_identity="A",
                                         bot_display_name="A", audio_injector=mock.Mock(),
                                         system_prompt=system_prompt)
            r.run_once()
            return get_ai.return_value.generate_reply.call_args.args[0]

    def test_system_prompt_is_prepended(self):
        ctx = self._run_with("Be brief.")
        self.assertEqual(ctx[0], {"speaker": "system", "text": "Be brief."})
        self.assertEqual(ctx[1], {"speaker": "Alice", "text": "hi"})

    def test_no_prompt_means_no_system_entry(self):
        ctx = self._run_with("")
        self.assertEqual(ctx[0], {"speaker": "Alice", "text": "hi"})
```
  Verify (must FAIL — `AIResponder` has no `system_prompt` param yet):
  `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ContextSystemEntryTests`

- [x] D2. Add `system_prompt` to `AIResponder.__init__`, prepend it in `run_once`, and pass it
  from `BotController`:
  file: `meet_bot/bots/bot_controller/ai_responder.py` (`__init__` signature + body)
```python
    def __init__(self, meeting, bot_identity, bot_display_name, audio_injector,
                 poll_seconds: float = 2.0, system_prompt: str = "") -> None:
        self.meeting = meeting
        self.bot_identity = bot_identity
        self.bot_display_name = bot_display_name
        self.audio_injector = audio_injector
        self.poll_seconds = poll_seconds
        self.system_prompt = system_prompt
        self._stop = threading.Event()
        self._thread = None
```
  file: `meet_bot/bots/bot_controller/ai_responder.py` (inside `run_once`, replace the
  `context = build_context(...)` line)
```python
            context = build_context(self.meeting)
            if self.system_prompt:
                context = [{"speaker": "system", "text": self.system_prompt}] + context
```
  file: `meet_bot/bots/bot_controller/bot_controller.py` (the P17 guard — add one kwarg)
```python
                if self.bot.can_speak and self.enable_media and self._audio is not None:
                    register_self_participant(self.meeting, self.bot.name)
                    self._ai_responder = AIResponder(
                        meeting=self.meeting, bot_identity=self.bot.object_id,
                        bot_display_name=self.bot.name, audio_injector=self._audio,
                        poll_seconds=self.poll_seconds, system_prompt=self.bot.system_prompt,
                    )
                    self._ai_responder.start()
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ContextSystemEntryTests`

## Phase E — The atomic `opening_done` claim, in isolation (test-first)

- [x] E1. Write the failing test: two sequential claims on the same meeting — first wins, second
  does not (a DB-row test, no threads):
  file: `meet_bot/bots/test_system_prompt.py` (add a class)
```python
from bots.models import Meeting
from bots.bot_controller.ai_responder import AIResponder


class OpeningClaimTests(TestCase):
    def _responder(self, meeting, ident):
        return AIResponder(meeting=meeting, bot_identity=ident, bot_display_name=ident,
                           audio_injector=mock.Mock(), system_prompt="open")

    def test_only_first_claim_wins(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e1")
        self.assertTrue(self._responder(m, "A")._claim_opening())
        self.assertFalse(self._responder(m, "B")._claim_opening())
        m.refresh_from_db()
        self.assertTrue(m.opening_done)
```
  Verify (must FAIL — `_claim_opening` doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.OpeningClaimTests`

- [x] E2. Implement the atomic claim method (mirrors `turn_taking.claim_turn`'s idiom):
  file: `meet_bot/bots/bot_controller/ai_responder.py` (add a method to `AIResponder`; ensure
  `from bots.models import Meeting` is imported at the top — the module already imports
  `Participant`, so extend that import to `from bots.models import Participant, Meeting`)
```python
    def _claim_opening(self) -> bool:
        """Atomically claim the one-time proactive opening. True for exactly one bot."""
        claimed = Meeting.objects.filter(
            pk=self.meeting.pk, opening_done=False
        ).update(opening_done=True)
        return claimed == 1
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.OpeningClaimTests`

## Phase F — The proactive opening step (test-first)

- [x] F1. Write the failing tests: with a prompt + claim available, the opening speaks once and
  does NOT consult `turn_boundary_reached`; with no prompt, nothing happens (P16 regression):
  file: `meet_bot/bots/test_system_prompt.py` (add a class)
```python
class ProactiveOpeningTests(TestCase):
    def _responder(self, meeting, system_prompt):
        return AIResponder(meeting=meeting, bot_identity="A", bot_display_name="A",
                           audio_injector=mock.Mock(), system_prompt=system_prompt)

    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_tts_provider")
    @mock.patch(P + "get_response_provider")
    @mock.patch(P + "turn_boundary_reached")
    def test_opening_speaks_once_from_prompt_only(self, boundary, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.return_value = "Hello, I'll host today."
        get_tts.return_value.synthesize.return_value = b"WAV"
        m = Meeting.objects.create(meeting_url="https://meet.google.com/f1")
        self._responder(m, "Host the meeting.")._open_if_configured()
        ctx = get_ai.return_value.generate_reply.call_args.args[0]
        self.assertEqual(ctx, [{"speaker": "system", "text": "Host the meeting."}])  # prompt only
        play.assert_called_once()
        boundary.assert_not_called()                     # opening BYPASSES turn-taking

    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_response_provider")
    def test_no_prompt_means_no_opening(self, get_ai, play):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/f2")
        self._responder(m, "")._open_if_configured()
        get_ai.assert_not_called()
        play.assert_not_called()
```
  Verify (must FAIL — `_open_if_configured` doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ProactiveOpeningTests`

- [x] F2. Implement the opening step and call it ONCE when the thread starts:
  file: `meet_bot/bots/bot_controller/ai_responder.py` (add a method to `AIResponder`)
```python
    def _open_if_configured(self) -> None:
        """Speak a one-time opening built from the system prompt, if set and we win the claim.

        Bypasses turn_boundary_reached/claim_turn (there is no human turn yet). The separate
        opening_done claim means only one conversational bot opens, and it can't double-fire
        with the normal per-turn loop.
        """
        if not self.system_prompt:
            return
        if not self._claim_opening():
            return
        try:
            context = [{"speaker": "system", "text": self.system_prompt}]
            reply = get_response_provider().generate_reply(context)
            if not (reply or "").strip():
                return
            wav = get_tts_provider().synthesize(reply)
            play_wav_into_meeting(self.audio_injector, wav)
        except Exception:
            logger.exception("AI opening failed for %s; staying silent", self.bot_identity)
```
  file: `meet_bot/bots/bot_controller/ai_responder.py` (in `_loop`, run the opening once BEFORE
  the while loop)
```python
    def _loop(self) -> None:
        self._open_if_configured()          # one-time proactive opening (P18)
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                logger.exception("AI responder cycle crashed for %s", self.bot_identity)
            self._stop.wait(self.poll_seconds)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.ProactiveOpeningTests`

## Phase G — Two conversational bots → only one opens (through the real opening path)

- [x] G1. Write the test that exercises the atomic claim through `_open_if_configured` (not the
  raw DB update): two responders on the same meeting both try to open; exactly one speaks:
  file: `meet_bot/bots/test_system_prompt.py` (add a class)
```python
class TwoBotsOpeningTests(TestCase):
    @mock.patch(P + "play_wav_into_meeting")
    @mock.patch(P + "get_tts_provider")
    @mock.patch(P + "get_response_provider")
    def test_only_one_of_two_opens(self, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.return_value = "Hi"
        get_tts.return_value.synthesize.return_value = b"WAV"
        m = Meeting.objects.create(meeting_url="https://meet.google.com/g1")

        def bot(ident):
            return AIResponder(meeting=m, bot_identity=ident, bot_display_name=ident,
                               audio_injector=mock.Mock(), system_prompt="open")
        bot("A")._open_if_configured()
        bot("B")._open_if_configured()
        self.assertEqual(play.call_count, 1)   # exactly one bot actually spoke the opening
```
  Verify (must PASS after F2): `venv/bin/python meet_bot/manage.py test bots.test_system_prompt.TwoBotsOpeningTests`

## Phase H — Full offline verification (no API keys, no meeting)

- [x] H1. Whole suite + system check green (confirm existing P16 `test_ai_responder` tests still
  pass — the new `system_prompt` param defaults to `""`, so they are unaffected):
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase I — LIVE milestone

- [ ] I1. Rebuild if using Docker: `docker compose up -d --build app`.
- [ ] I2. (a) Create a speaking bot WITH a prompt and admit it — do NOT speak first:
  `curl -X POST https://localhost/api/bots/join/ -k -H "Authorization: Token YOUR_TOKEN" -H "Content-Type: application/json" -d '{"meeting_url":"https://meet.google.com/your-code","name":"Host Bot","can_speak":true,"system_prompt":"You are hosting a standup. Greet everyone and ask for the first update.","max_seconds":300}'`
  Verify (BY EAR): right after joining, the bot introduces itself / opens the meeting once,
  unprompted.
- [ ] I3. (b) Create a speaking bot with NO `system_prompt` (`"can_speak":true` only), admit it.
  Verify: it stays silent until YOU speak, then replies — identical to P16.
- [ ] I4. (c) Try to create a bot with a prompt but no speech permission:
  `curl -X POST https://localhost/api/bots/join/ -k -H "Authorization: Token YOUR_TOKEN" -H "Content-Type: application/json" -d '{"meeting_url":"https://meet.google.com/your-code","system_prompt":"hi"}'`
  Verify: HTTP 400 (rejected).
- [ ] I5. The "only ONE of two conversational bots opens" behaviour is impractical to confirm
  cleanly by ear (timing/overlap), so it is covered by the automated test in **Phase G**
  (`TwoBotsOpeningTests`) rather than a live check — that is the proof for that acceptance point.
- [ ] I6. When H1 is green and I2–I4 behave, P18's acceptance is met — leave the `[x]` mark to
  your normal workflow.md close-out.

---

## One deviation you should know about
None from the backlog plan itself. Just a small clarification the plan left implicit: the
proactive opening is triggered by calling `self._open_if_configured()` once at the top of the
responder's `_loop` (i.e. as soon as `AIResponder.start()` spawns the thread) — that is the
"right after start()" hook. The opening uses the SEPARATE `opening_done` claim, never
`claim_turn`, so it cannot double-fire with the normal turn loop even though both live in the
same thread.
