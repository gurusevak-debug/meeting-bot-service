# task.md — P16: End-to-end AI voice-loop orchestration

Expands **P16** in `ALL_TASKS.md`. Wire the three finished, already-tested pieces (P13 reply,
P14 TTS+playback, P15 turn-taking) into one loop so a real spoken turn produces a real spoken
AI reply. Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.
Run from repo root with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: ONE new orchestrator that CALLS the existing public functions in order, the tiny
  glue needed to run it safely on a timer across many turns, one-time self-registration, and
  wiring it into the existing BotController lifecycle.
- Do NOT modify internals of P13/P14/P15. Only CALL:
  `turn_boundary_reached(meeting)`, `claim_turn(meeting, id)`, `build_context(meeting)`,
  `get_response_provider().generate_reply(ctx)`, `get_tts_provider().synthesize(text)`,
  `play_wav_into_meeting(injector, wav)`.
- Do NOT build the filler/backchannel layer or the semantic-completeness classifier (both
  explicitly future in ALL_TASKS.md). Baseline silence-timer only, exactly as P15 shipped.

## What already exists (found by inspecting the repo — hook into it, don't invent a new loop)
- `meet_bot/bots/bot_controller/bot_controller.py`:
  - `BotController.run()` — one-time lifecycle: JOINING → start browser → join →
    `_set_state(JOINED)` → `_start_screen_stream()` → `_start_audio_server()` → then branches to
    `_transcribe()` (transcriber) or `_listen()` (listener). It has a `finally:` block that
    already tears things down (`_stop_audio_server`, `_stop_screen_stream`, ...). **This is the
    one-time "bot has joined" hook** and the teardown hook.
  - `_transcribe()` / `_listen()` — the recurring per-meeting loops (`while ...:
    self._heartbeat(); ...; time.sleep(self.poll_seconds)`). `self.poll_seconds` is the existing
    poll interval to reuse.
  - `self._audio` (an `AudioInjector`) exists for EVERY bot after `_start_audio_server()`.
- Self-identification reality (important): `Participant.is_bot` is only useful once set, and it
  is NOT set anywhere today. The bot's own captioned speech is attributed to a Participant whose
  `uuid`/`full_name` == the bot's display name (`Bot.name`). See the self-registration note in
  Phase C for why we must `update_or_create` (not just `mark_bot_participant`) at join.

## Design (already decided — implement as-is)
- The elected bot's per-turn sequence, in this exact order:
  1. `turn_boundary_reached(meeting)` → if False, stop this cycle.
  2. `claim_turn(meeting, this_bot_identity)` → if False, stop this cycle (another bot won).
  3. `build_context(meeting)` → recent utterances.
  4. `get_response_provider().generate_reply(context)` → reply text.
  5. `get_tts_provider().synthesize(reply_text)` → WAV bytes.
  6. `play_wav_into_meeting(self._audio, wav_bytes)`.
- Runs on its OWN daemon thread (NOT inside the caption poll loop): an LLM+TTS round trip takes
  seconds and must not block caption reading. Reuse `self.poll_seconds` as its interval.
- No per-meeting memory growth: context is always freshly built via `build_context` each turn;
  the orchestrator holds no growing list.
- Error handling: if step 4 or 5 raises, log and skip the turn — no retry, never crash the
  thread. (Note: the turn was already claimed in step 2, so a failed turn is simply silent; the
  next HUMAN turn is a fresh claim. This is the intended safe behavior — no retry storm.)

New module: `meet_bot/bots/bot_controller/ai_responder.py`.

---

## Phase A — The per-turn sequence `run_once` (test-first)

- [x] A1. Write the failing tests (all mocked — no real API/audio, no DB needed since every DB
  access is via a mocked function). This covers the three REQUIRED behaviors + error handling:
  file: `meet_bot/bots/test_ai_responder.py` (new)
```python
from unittest import mock
from django.test import SimpleTestCase
from bots.bot_controller import ai_responder


def _make(**over):
    return ai_responder.AIResponder(
        meeting=mock.Mock(), bot_identity="bot_A", bot_display_name="MyBot",
        audio_injector=mock.Mock(), poll_seconds=1,
    )

PATCH = "bots.bot_controller.ai_responder."


class RunOnceTests(SimpleTestCase):
    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "claim_turn", return_value=True)
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_full_turn_runs_all_steps_in_order(self, boundary, claim, build, get_ai, get_tts, play):
        build.return_value = [{"speaker": "Alice", "text": "hi"}]
        get_ai.return_value.generate_reply.return_value = "hello there"
        get_tts.return_value.synthesize.return_value = b"WAVDATA"
        # record call order across the mocked functions:
        mgr = mock.Mock()
        for name, m in [("boundary", boundary), ("claim", claim), ("build", build), ("play", play)]:
            mgr.attach_mock(m, name)
        r = _make()
        r.run_once()
        self.assertEqual([c[0] for c in mgr.mock_calls], ["boundary", "claim", "build", "play"])
        get_ai.return_value.generate_reply.assert_called_once_with(build.return_value)
        get_tts.return_value.synthesize.assert_called_once_with("hello there")
        play.assert_called_once_with(r.audio_injector, b"WAVDATA")

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "claim_turn", return_value=False)      # this bot LOST the claim
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_loser_does_nothing_after_claim(self, boundary, claim, build, get_ai, get_tts, play):
        _make().run_once()
        build.assert_not_called()
        get_ai.assert_not_called()
        get_tts.assert_not_called()
        play.assert_not_called()

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "claim_turn")
    @mock.patch(PATCH + "build_context")
    @mock.patch(PATCH + "turn_boundary_reached", return_value=False)  # no finished turn
    def test_no_boundary_does_nothing(self, boundary, build, claim, play):
        _make().run_once()
        claim.assert_not_called()
        build.assert_not_called()
        play.assert_not_called()

    @mock.patch(PATCH + "play_wav_into_meeting")
    @mock.patch(PATCH + "get_tts_provider")
    @mock.patch(PATCH + "get_response_provider")
    @mock.patch(PATCH + "build_context", return_value=[])
    @mock.patch(PATCH + "claim_turn", return_value=True)
    @mock.patch(PATCH + "turn_boundary_reached", return_value=True)
    def test_api_error_is_swallowed_no_crash(self, boundary, claim, build, get_ai, get_tts, play):
        get_ai.return_value.generate_reply.side_effect = RuntimeError("api down")
        _make().run_once()          # must NOT raise
        play.assert_not_called()
```
  Verify (must FAIL — module doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.RunOnceTests`

- [x] A2. Implement the orchestrator's core. Import the six functions at MODULE level (so the
  tests above can patch them by name):
  file: `meet_bot/bots/bot_controller/ai_responder.py`
```python
import logging
import threading

from bots.bot_controller.turn_taking import turn_boundary_reached, claim_turn
from bots.ai import get_response_provider
from bots.ai.context import build_context
from bots.tts import get_tts_provider
from bots.tts.playback import play_wav_into_meeting

logger = logging.getLogger(__name__)


class AIResponder:
    """Runs the per-turn AI voice sequence for ONE bot, on its own thread."""

    def __init__(self, meeting, bot_identity, bot_display_name, audio_injector,
                 poll_seconds: float = 2.0) -> None:
        self.meeting = meeting
        self.bot_identity = bot_identity
        self.bot_display_name = bot_display_name
        self.audio_injector = audio_injector
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        if not turn_boundary_reached(self.meeting):
            return
        if not claim_turn(self.meeting, self.bot_identity):
            return
        try:
            context = build_context(self.meeting)
            reply = get_response_provider().generate_reply(context)
            if not (reply or "").strip():
                return
            wav = get_tts_provider().synthesize(reply)
            play_wav_into_meeting(self.audio_injector, wav)
        except Exception:
            # Turn already claimed; just stay silent this turn. Do NOT retry, do NOT crash.
            logger.exception("AI turn failed for %s; staying silent this turn", self.bot_identity)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.RunOnceTests`

## Phase B — The background thread wrapper (test-first)

- [x] B1. Write a smoke test that the loop calls `run_once` and that one bad cycle never kills
  the thread:
  file: `meet_bot/bots/test_ai_responder.py` (add a class)
```python
import time
from unittest import mock
from django.test import SimpleTestCase
from bots.bot_controller import ai_responder


class ResponderThreadTests(SimpleTestCase):
    def test_loop_keeps_running_after_an_exception_and_stops_cleanly(self):
        r = ai_responder.AIResponder(meeting=mock.Mock(), bot_identity="b", bot_display_name="B",
                                     audio_injector=mock.Mock(), poll_seconds=0.01)
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")   # first cycle explodes...
        r.run_once = flaky
        r.start()
        time.sleep(0.1)                      # ...loop must survive and keep calling
        r.stop()
        self.assertGreaterEqual(len(calls), 2)
        self.assertFalse(r._thread.is_alive())
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.ResponderThreadTests`

- [x] B2. Implement `start` / `stop` / the guarded loop on `AIResponder`:
  file: `meet_bot/bots/bot_controller/ai_responder.py` (add methods to the class)
```python
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:                # defensive: the thread must never die
                logger.exception("AI responder cycle crashed for %s", self.bot_identity)
            self._stop.wait(self.poll_seconds)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.ResponderThreadTests`

## Phase C — One-time self-registration (test-first)

- [x] C1. Write the failing test that the bot's own Participant is created AND flagged
  `is_bot=True` in one call (so its later speech is excluded from turn detection from the start):
  file: `meet_bot/bots/test_ai_responder.py` (add a class)
```python
from django.test import TestCase
from bots.models import Meeting, Participant
from bots.bot_controller.ai_responder import register_self_participant


class RegisterSelfTests(TestCase):
    def test_creates_and_flags_bot_participant(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        register_self_participant(m, "MyBot")
        p = Participant.objects.get(meeting=m, uuid="MyBot")
        self.assertTrue(p.is_bot)

    def test_flags_an_already_existing_participant(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        Participant.objects.create(meeting=m, uuid="MyBot", full_name="MyBot")  # is_bot False
        register_self_participant(m, "MyBot")
        self.assertTrue(Participant.objects.get(meeting=m, uuid="MyBot").is_bot)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.RegisterSelfTests`

- [x] C2. Implement it. It uses `update_or_create` because at join time the bot's Participant
  usually does NOT exist yet (it only appears once the bot's speech is first captioned) — so a
  plain `mark_bot_participant` UPDATE would flag nothing. `uuid` matches the caption pipeline's
  convention (`uuid == speaker_name == Bot.name`):
  file: `meet_bot/bots/bot_controller/ai_responder.py` (add a module-level function)
```python
from bots.models import Participant


def register_self_participant(meeting, bot_display_name: str) -> None:
    """Ensure the bot's OWN Participant exists and is flagged is_bot=True, once, at join.

    This is what makes turn_boundary_reached ignore the bot's own captioned speech from the
    very first reply (prevents the bot answering itself). Relies on Google Meet attributing the
    bot's captions to `bot_display_name`; if Meet renames it, adjust here.
    """
    Participant.objects.update_or_create(
        meeting=meeting, uuid=bot_display_name,
        defaults={"full_name": bot_display_name, "is_bot": True},
    )
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_ai_responder.RegisterSelfTests`

## Phase D — Wire it into BotController lifecycle

- [x] D1. In `BotController.run()`, right AFTER `self._start_audio_server()` (so `self._audio`
  exists) and BEFORE the `if self.bot.role == ...` branch, register self once and start the
  responder thread:
  file: `meet_bot/bots/bot_controller/bot_controller.py`
```python
from bots.bot_controller.ai_responder import AIResponder, register_self_participant
# ...
            self._start_audio_server()
            # --- P16: start the AI voice loop (its own thread; every bot competes, claim_turn
            # picks the single responder each turn). Register self so we ignore our own speech.
            register_self_participant(self.meeting, self.bot.name)
            self._ai_responder = AIResponder(
                meeting=self.meeting, bot_identity=self.bot.object_id,
                bot_display_name=self.bot.name, audio_injector=self._audio,
                poll_seconds=self.poll_seconds,
            )
            self._ai_responder.start()
```
  Also initialise `self._ai_responder = None` in `__init__` (next to `self._audio`).
- [x] D2. In `BotController.run()`'s existing `finally:` block, stop the responder first:
  file: `meet_bot/bots/bot_controller/bot_controller.py`
```python
        finally:
            if getattr(self, "_ai_responder", None) is not None:
                self._ai_responder.stop()
            self._stop_audio_server()
            self._stop_screen_stream()
            # ... (leave the rest of the finally block unchanged)
```
  Verify (existing controller tests still pass; nothing regressed):
  `venv/bin/python meet_bot/manage.py test bots.test_bot_controller && venv/bin/python meet_bot/manage.py check`

## Phase E — Full offline verification (all mocked, CI-safe)

- [x] E1. Whole suite + system check green — no real API, no real audio, no real meeting:
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase F — LIVE milestone: one bot, one meeting, a real spoken conversation

This is the Phase-D milestone: the full loop working on its own, with NO manual shell commands.

- [x] F1. Make sure real keys are set in `.env` (`GEMINI_API_KEY`), providers/voice as desired,
  and a sane `TURN_SILENCE_SECONDS` (P15). Rebuild if running in Docker:
  `docker compose up -d --build app`
- [x] F2. Start ONE bot in a real test meeting via `POST /api/bots/join/` (as usual) and admit
  it. Speak one full sentence to it, then stop talking.
  Verify (BY EAR, unprompted, no shell): after ~`TURN_SILENCE_SECONDS` of silence, you HEAR an
  AI-generated spoken reply in the meeting. Speak again → you get another reply. This proves the
  whole chain (turn detection → single-bot claim → reply text → TTS → playback) runs on its own.
- [x] F3. Confirm the bot does NOT answer its own reply (no runaway self-conversation): after it
  speaks, it should stay quiet until a HUMAN speaks again. If it DOES answer itself, the
  self-registration (Phase C) or the `is_bot` exclusion is the place to look — check
  `Participant` rows for the meeting: the bot's own name row must have `is_bot=1`
  (`sqlite3 meet_bot/db.sqlite3 "SELECT uuid, is_bot FROM bots_participant WHERE meeting_id=<id>;"`).
- [x] F4. When E1 is green and F2/F3 behave, P16's acceptance is met — the voice loop is closed.
  Leave marking P16 done to your normal workflow.md close-out.

---

## One deviation you should know about (flagged, not hidden)
The design said "call `mark_bot_participant(meeting, bot_display_name)` once at join." I used
`register_self_participant` (an `update_or_create`) INSTEAD at that hook, because
`mark_bot_participant` only UPDATEs existing rows and the bot's Participant does not exist yet at
join — so calling it there would flag nothing and the bot would answer its own first reply. This
still calls it exactly once at join and uses only ORM glue (no change to P15's code). If you'd
rather literally call `mark_bot_participant`, you'd instead have to call it every cycle until it
succeeds (worse), so the one-time `update_or_create` is the correct minimal fix.
