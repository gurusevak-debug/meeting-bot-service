# task.md — P15: Speak / turn-taking decision logic

Expands **P15** in `ALL_TASKS.md`. Produce TWO yes/no answers, nothing more:
1. `turn_boundary_reached(meeting) -> bool` — has enough silence passed since the last HUMAN
   utterance to call it a finished turn?
2. `claim_turn(meeting, bot_identity) -> bool` — is THIS bot instance the one allowed to respond?
Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.
Run from repo root with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: the two functions above, a per-meeting atomic "claim" that extends the existing
  election mechanism, a small helper to mark the bot's own Participant, config, and tests.
- OUT of scope (do NOT touch): generating reply text (P13, done), synth/play audio (P14, done),
  wiring P13+P14+P15 into the live loop (P16, next), and the optional semantic-completeness
  classifier noted under P15 (explicitly a future enhancement). P15 only produces two booleans.

## What already exists (found by inspecting the repo — reuse/extend, don't reinvent)
- Election lives in `meet_bot/bots/bot_controller/bot_controller.py` → `elect_and_create_bot()`
  + `Meeting.has_active_transcriber()` (heartbeat-based, in `models.py`). It elects a
  TRANSCRIBER once per meeting; it has NO per-turn "active responder" concept. P15 adds that.
- **Self-identification does NOT exist yet.** `Participant.is_bot` (models.py) is defined but
  NOTHING sets it — `TranscriptStore.save_utterance()` always creates participants with the
  default `is_bot=False`, including the bot's own captioned speech. The bot's own utterances are
  attributed to a Participant whose `full_name` == the bot's display name (`Bot.name`), because
  the caption pipeline sets `speaker_id = speaker_name`. So P15 must MARK that participant
  `is_bot=True` (by display-name match) and then exclude `is_bot=True` rows. That is the
  "don't react to your own speech" mechanism.
- `Utterance` fields used here: `timestamp_ms` (epoch ms start), `duration_ms`, `participant`
  (FK, has `is_bot`), ordered by `timestamp_ms`.

## Design (already decided — implement as-is)
- Bots are interchangeable and re-elected FRESH EVERY TURN (no sticky leader, no name-matching).
- The turn "marker" is the `timestamp_ms` of the most recent HUMAN utterance — every bot polling
  the same meeting sees the same value, so they compete for the same marker.
- `claim_turn` wins via ONE atomic DB statement (`UPDATE ... WHERE active_responder_turn != marker`)
  on a per-meeting field — NO Python check-then-write, NO in-memory lock. First writer wins;
  everyone else gets 0 rows updated → `False`. Works on SQLite (dev) and Postgres (prod).
- New module: `meet_bot/bots/bot_controller/turn_taking.py` (turn-taking is controller-domain
  logic, next to election).

---

## Phase A — Config

- [~] A1. Document the silence threshold:
  file: `.env.example`
```
# ---- Turn-taking (P15) ----
# Seconds of silence after the last HUMAN utterance before it counts as a finished turn.
TURN_SILENCE_SECONDS=2.0
```
  Verify: `grep -n "TURN_SILENCE_SECONDS" .env.example`

- [ ] A2. Read it in Django (next to the P13/P14 settings):
  file: `meet_bot/meet_bot/settings.py`
```python
# ---- Turn-taking (P15) ----
TURN_SILENCE_SECONDS = env.float("TURN_SILENCE_SECONDS", default=2.0)
```
  Verify: `venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(settings.TURN_SILENCE_SECONDS)"` → prints `2.0`

## Phase B — Add the per-meeting "active responder" fields (extends election)

- [ ] B1. Add two fields to the `Meeting` model:
  file: `meet_bot/bots/models.py` (inside `class Meeting`)
```python
    # Per-turn responder election (P15). The "turn marker" is the timestamp_ms of the last
    # human utterance that has been claimed; `active_responder` is the bot object_id that won.
    active_responder_turn = models.BigIntegerField(default=0)
    active_responder = models.CharField(max_length=32, blank=True, default="")
```
  Then make the migration:
  `venv/bin/python meet_bot/manage.py makemigrations bots`
  Verify: `venv/bin/python meet_bot/manage.py migrate && venv/bin/python meet_bot/manage.py check`
  (a new migration file appears under `bots/migrations/` and applies cleanly)

## Phase C — `turn_boundary_reached` (test-first)

- [ ] C1. Write the failing tests, INCLUDING the required "ignores the bot's own speech" case:
  file: `meet_bot/bots/test_turn_taking.py` (new)
```python
from django.test import TestCase
from django.test import override_settings
from bots.models import Meeting, Participant, Utterance
from bots.bot_controller.turn_taking import turn_boundary_reached


@override_settings(TURN_SILENCE_SECONDS=2.0)
class TurnBoundaryTests(TestCase):
    def setUp(self):
        self.m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        self.human = Participant.objects.create(meeting=self.m, uuid="Alice", full_name="Alice")
        self.bot = Participant.objects.create(meeting=self.m, uuid="MyBot",
                                              full_name="MyBot", is_bot=True)

    def _utt(self, participant, ts_ms, dur_ms, suid):
        return Utterance.objects.create(meeting=self.m, participant=participant, text="hi",
                                        timestamp_ms=ts_ms, duration_ms=dur_ms, source_uuid=suid)

    def test_no_human_utterance_is_not_a_boundary(self):
        self.assertFalse(turn_boundary_reached(self.m, now_ms=1_000_000))

    def test_recent_human_utterance_is_not_a_boundary(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")  # ended at 1_000_000
        self.assertFalse(turn_boundary_reached(self.m, now_ms=1_001_000))  # only 1s of silence

    def test_long_silence_is_a_boundary(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")
        self.assertTrue(turn_boundary_reached(self.m, now_ms=1_005_000))   # 5s of silence

    def test_ignores_the_bots_own_recent_speech(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")      # human, long ago
        self._utt(self.bot, ts_ms=1_004_900, dur_ms=0, suid="b-1")        # BOT spoke 0.1s ago
        # The bot's own speech must NOT reset the silence clock:
        self.assertTrue(turn_boundary_reached(self.m, now_ms=1_005_000))
```
  Verify (must FAIL — module doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.TurnBoundaryTests`

- [ ] C2. Implement the read-only helper + boundary check:
  file: `meet_bot/bots/bot_controller/turn_taking.py`
```python
import time
from django.conf import settings
from bots.models import Meeting, Utterance


def _last_human_utterance(meeting: Meeting) -> Utterance | None:
    """Most recent utterance NOT produced by a bot (is_bot=False)."""
    return (
        meeting.utterances.filter(participant__is_bot=False)
        .order_by("-timestamp_ms")
        .first()
    )


def turn_boundary_reached(meeting: Meeting, now_ms: int | None = None) -> bool:
    """True if TURN_SILENCE_SECONDS has passed since the last HUMAN utterance ended."""
    last = _last_human_utterance(meeting)
    if last is None:
        return False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    ended_ms = last.timestamp_ms + (last.duration_ms or 0)
    return (now_ms - ended_ms) >= settings.TURN_SILENCE_SECONDS * 1000
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.TurnBoundaryTests`

## Phase D — `claim_turn` (test-first) — the atomicity guard (most important)

- [ ] D1. Write the failing tests. The FIRST is the critical one (two bots, same turn, only one
  wins). It proves atomicity by exercising the REAL conditional UPDATE against a real DB row —
  there is no Python check-then-write to mock, so first=True/second=False on the SAME marker can
  only come from the `WHERE active_responder_turn != marker` clause itself:
  file: `meet_bot/bots/test_turn_taking.py` (add a class)
```python
from bots.bot_controller.turn_taking import claim_turn


class ClaimTurnTests(TestCase):
    def setUp(self):
        self.m = Meeting.objects.create(meeting_url="https://meet.google.com/y")
        self.human = Participant.objects.create(meeting=self.m, uuid="Alice", full_name="Alice")

    def _human_spoke_at(self, ts_ms, suid):
        Utterance.objects.create(meeting=self.m, participant=self.human, text="hi",
                                 timestamp_ms=ts_ms, duration_ms=0, source_uuid=suid)

    def test_only_one_bot_wins_the_same_turn(self):
        self._human_spoke_at(1_000_000, "a-1")
        self.assertTrue(claim_turn(self.m, "bot_AAA"))    # first caller wins
        self.assertFalse(claim_turn(self.m, "bot_BBB"))   # same turn -> everyone else loses
        self.m.refresh_from_db()
        self.assertEqual(self.m.active_responder, "bot_AAA")

    def test_a_new_human_turn_allows_a_new_claim(self):
        self._human_spoke_at(1_000_000, "a-1")
        self.assertTrue(claim_turn(self.m, "bot_AAA"))
        self._human_spoke_at(1_009_000, "a-2")            # a NEW human utterance = new turn
        self.assertTrue(claim_turn(self.m, "bot_BBB"))    # fresh election every turn

    def test_cannot_claim_when_no_human_has_spoken(self):
        self.assertFalse(claim_turn(self.m, "bot_AAA"))
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.ClaimTurnTests`

- [ ] D2. Implement the atomic claim (one UPDATE statement; no in-memory logic):
  file: `meet_bot/bots/bot_controller/turn_taking.py` (add to the same module)
```python
def claim_turn(meeting: Meeting, bot_identity: str) -> bool:
    """Atomically claim the right to respond to the CURRENT turn. True only for the winner.

    The current turn is identified by the last human utterance's timestamp_ms. The claim is a
    single `UPDATE meeting SET active_responder_turn=marker WHERE active_responder_turn != marker`
    — the database, not Python, decides the single winner, so this is safe under concurrent
    calls from many bot processes.
    """
    last = _last_human_utterance(meeting)
    if last is None:
        return False                      # no human turn to respond to yet
    turn_marker = last.timestamp_ms
    claimed = (
        Meeting.objects.filter(pk=meeting.pk)
        .exclude(active_responder_turn=turn_marker)
        .update(active_responder_turn=turn_marker, active_responder=bot_identity)
    )
    return claimed == 1
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.ClaimTurnTests`

- [ ] D3. (Stronger, optional) Add a real-concurrency test with threads. On SQLite this may
  serialize (WAL + busy-timeout are set in `bots/apps.py`); it is most meaningful against
  Postgres, but even serialized it must never produce two winners:
  file: `meet_bot/bots/test_turn_taking.py` (add a class)
```python
import threading
from django.test import TransactionTestCase
from bots.models import Meeting, Participant, Utterance
from bots.bot_controller.turn_taking import claim_turn


class ClaimTurnConcurrencyTests(TransactionTestCase):
    def test_five_bots_one_winner(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/z")
        p = Participant.objects.create(meeting=m, uuid="Alice", full_name="Alice")
        Utterance.objects.create(meeting=m, participant=p, text="hi",
                                 timestamp_ms=1_000_000, duration_ms=0, source_uuid="a-1")
        results, lock = [], threading.Lock()

        def worker(name):
            from django.db import connection
            won = claim_turn(m, name)
            connection.close()
            with lock:
                results.append(won)

        threads = [threading.Thread(target=worker, args=(f"bot_{i}",)) for i in range(5)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(results.count(True), 1)   # exactly ONE winner
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.ClaimTurnConcurrencyTests`
  (If SQLite raises "database is locked", note it and rely on D1 as the correctness proof; the
  single-statement UPDATE is the actual guarantee. Re-run against Postgres if available.)

## Phase E — Mark the bot's own Participant (the self-identification the repo lacks)

- [ ] E1. Write the failing test that a bot's participant can be flagged, and is then excluded
  from the silence calc:
  file: `meet_bot/bots/test_turn_taking.py` (add a class)
```python
from bots.bot_controller.turn_taking import mark_bot_participant, turn_boundary_reached


class MarkBotParticipantTests(TestCase):
    def test_marks_participant_matching_the_bot_display_name(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/w")
        Participant.objects.create(meeting=m, uuid="MyBot", full_name="MyBot")  # is_bot False
        count = mark_bot_participant(m, "MyBot")
        self.assertEqual(count, 1)
        self.assertTrue(Participant.objects.get(meeting=m, uuid="MyBot").is_bot)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.MarkBotParticipantTests`

- [ ] E2. Implement it (display-name match — this is how the bot's own speech is recognised):
  file: `meet_bot/bots/bot_controller/turn_taking.py` (add to the same module)
```python
from bots.models import Participant


def mark_bot_participant(meeting: Meeting, display_name: str) -> int:
    """Flag the Participant(s) whose name matches the bot's display name as is_bot=True.

    Google Meet attributes the bot's own captions to a participant named exactly `display_name`
    (the bot's `Bot.name`). Marking it lets turn_boundary_reached ignore the bot's own speech.
    NOTE: relies on Meet showing the bot under that exact name; if Meet renames it, adjust here.
    """
    return Participant.objects.filter(
        meeting=meeting, full_name=display_name, is_bot=False
    ).update(is_bot=True)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_turn_taking.MarkBotParticipantTests`
  (Calling this during the live transcription loop is P16's job — P15 only provides it.)

## Phase F — Full offline verification (all real DB, no meeting)

- [ ] F1. Whole suite + system check green:
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase G — LIVE check: two real bots, one real meeting

This proves the two acceptance behaviours against reality. Nothing here generates replies or
audio (that is P16) — you are only observing the two booleans / the DB.

- [ ] G1. Start TWO bots in the SAME test meeting (`POST /api/bots/join/` twice) and admit both.
  Have a human speak one full sentence, then STOP talking. In a shell, watch the claim outcome:
  `venv/bin/python meet_bot/manage.py shell`
```python
from bots.models import Meeting
from bots.bot_controller.turn_taking import turn_boundary_reached, claim_turn
m = Meeting.objects.filter(meeting_url__contains="<your-code>").latest("created_at")
print("boundary?", turn_boundary_reached(m))
print("botA claim:", claim_turn(m, "bot_A"))
print("botB claim:", claim_turn(m, "bot_B"))   # same turn -> must be False
```
  Verify: after the human stops for > `TURN_SILENCE_SECONDS`, `boundary?` is True, and exactly
  ONE of the two claims is True (the other False). Check `m.refresh_from_db(); m.active_responder`
  shows the winner. Repeat after a new human sentence → a fresh single winner.
- [ ] G2. Confirm a natural MID-sentence pause does NOT prematurely return True: while the human
  is still speaking (short pauses between words/clauses, each shorter than
  `TURN_SILENCE_SECONDS`), `turn_boundary_reached(m)` should stay False; it flips True only after
  a real full stop. (If short pauses trip it, raise `TURN_SILENCE_SECONDS` in `.env`; the
  smarter semantic-completeness classifier is explicitly out of scope for P15.)
- [ ] G3. When F1 is green and G1/G2 behave as above, P15's acceptance is met. Leave marking
  P15 done to your normal workflow.md close-out.
