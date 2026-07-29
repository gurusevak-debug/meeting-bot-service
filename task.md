# task.md — P6.6 follow-up: stop duplicate & non-final Utterance rows

Continues **P6.6** in `ALL_TASKS.md`. The per-speaker tracker shipped, but the DB now has many
duplicate rows (same text, new `source_uuid` each poll) and lots of `is_final=0` rows.

## What is actually wrong (confirmed from the code + the live db.sqlite3)
1. `CaptionTracker.observe()` starts a NEW caption line every poll while a *finished* caption is
   still on screen (Google Meet keeps it visible). Each new line = new `caption_id` = new
   `source_uuid` = a new DB row with the same text. (DB showed `You-43..You-54`, all identical.)
2. At meeting end, `manager.flush()` persists EVERY pending entry, including the leftover
   `is_final=False` ones. (DB showed 108 `is_final=0` rows vs 5 `is_final=1`.)

Fix = two small code changes (no Redis, no new services). Legend: `[ ]` todo, `[~]` doing,
`[x]` done. Run from repo root with `venv/bin/python meet_bot/manage.py ...`.

> Note on Redis: not needed for this bug. The `ClosedCaptionManager` is already the in-memory
> buffer that "only stores finalized text". Redis-backed durability (surviving a hard crash) is
> a separate, optional future task — see the last section. Do NOT add it to fix these duplicates.

---

## Task 1 — Write the failing tests first

- [x] 1a. In `meet_bot/bots/test_caption_tracker.py`, add this test to the `CaptionTrackerTests`
  class. It reproduces bug #1 (a finished caption that stays on screen must NOT create new rows):
```python
    def test_finished_caption_still_on_screen_makes_no_new_lines(self):
        row = [{"speaker_id": "You", "speaker_name": "You", "text": "Test book."}]
        self.tracker.observe(row)          # line appears
        self.clock.advance(3.0)
        finals = self.tracker.observe(row) # unchanged 3s -> finalize once
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0]["is_final"])
        first_caption_id = finals[0]["caption_id"]
        # Meet keeps showing the SAME finished caption for many more polls:
        extra = []
        for _ in range(10):
            self.clock.advance(1.0)
            extra += self.tracker.observe(row)
        self.assertEqual(extra, [])        # <-- no new events at all
        # and if the same person says something NEW, it's a new caption id:
        self.clock.advance(1.0)
        nxt = self.tracker.observe([{"speaker_id": "You", "speaker_name": "You", "text": "Bye."}])
        self.assertEqual(len(nxt), 1)
        self.assertNotEqual(nxt[0]["caption_id"], first_caption_id)
```
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_finished_caption_still_on_screen_makes_no_new_lines`

- [x] 1b. In `meet_bot/bots/test_caption_manager.py`, add this self-contained class. It
  reproduces bug #2 (flush must not persist non-final captions):
```python
class FlushOnlyPersistsFinalTests(SimpleTestCase):
    def test_flush_does_not_save_nonfinal_captions(self):
        from bots.bot_controller.closed_caption_manager import ClosedCaptionManager
        saved = []
        mgr = ClosedCaptionManager(save_utterance_callback=saved.append)
        mgr.upsert_caption({
            "device_id": "You", "caption_id": "7", "speaker_name": "You",
            "text": "half a sentence", "is_final": False,
        })
        mgr.flush()
        self.assertEqual(saved, [])  # nothing non-final should be written
```
  (If `SimpleTestCase` isn't already imported at the top of the file, add
  `from django.test import SimpleTestCase`.)
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_manager.FlushOnlyPersistsFinalTests`

## Task 2 — Fix the tracker (bug #1)

- [x] 2a. In `meet_bot/bots/bot_controller/caption_tracker.py`, replace the WHOLE `observe`
  method with this version (only the "new line" branching changed — a finished line that shows
  the same text is now ignored instead of starting a new caption):
```python
    def observe(self, rows: list[dict]) -> list[dict]:
        """Feed the latest on-screen caption rows. Returns events for the manager."""
        now = self._now()
        events: list[dict] = []
        present_ids: set[str] = set()

        for row in rows:
            text = (row.get("text") or "").strip()
            if not text:
                continue

            sid = row["speaker_id"]
            name = row.get("speaker_name")
            present_ids.add(sid)

            state = self._speakers.get(sid)

            # First time we've seen this speaker: start their first line.
            if state is None:
                state = _SpeakerState(
                    caption_id=1, text=text, last_change=now,
                    finalized=False, last_final_text="", name=name,
                )
                self._speakers[sid] = state
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Their previous line already finished.
            if state.finalized:
                # Google Meet leaves a finished caption on screen. If it's the SAME text we
                # already finalized, it is NOT a new utterance -> ignore it. (This is the line
                # that used to mint a fresh caption_id every poll and flood the table.)
                if text == state.last_final_text:
                    continue
                # Genuinely new words from this speaker -> start a new line.
                state.caption_id += 1
                state.text = text
                state.last_change = now
                state.finalized = False
                state.name = name
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Line is still live and the text grew/changed -> keep it live.
            if text != state.text:
                state.text = text
                state.last_change = now
                state.name = name
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Text hasn't changed for long enough -> finish it.
            if (now - state.last_change) >= self._stable_seconds:
                event = self._finalize(sid, state)
                if event is not None:
                    events.append(event)

        # Any tracked speaker who wasn't on screen this round is done talking.
        for sid, state in self._speakers.items():
            if sid in present_ids or state.finalized:
                continue
            event = self._finalize(sid, state)
            if event is not None:
                events.append(event)

        return events
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker`
  (Task 1a's test and all existing tracker tests must pass.)

## Task 3 — Fix the flush (bug #2)

- [x] 3a. In `meet_bot/bots/bot_controller/closed_caption_manager.py`, replace the WHOLE
  `_save_ready` method with this version (non-final captions are never persisted, even on
  flush — by meeting end the controller's `tracker.flush()` has already turned every live line
  into a FINAL event):
```python
    def _save_ready(self, flush: bool) -> None:
        for key, entry in list(self._entries.items()):
            if entry.saved:
                # Already saved once. Drop it from memory if it's gone quiet.
                if _now() - entry.modified_at > self.EVICT_AFTER:
                    del self._entries[key]
                continue

            is_final = bool(entry.caption_data.get("is_final"))
            if not is_final:
                # Never store a non-final caption. `flush` no longer forces these to save:
                # anything still non-final here is just an interim snapshot, not a finished
                # utterance, so we skip it (prevents the is_final=0 duplicate rows).
                continue
            if not entry.caption_data.get("text", "").strip():
                entry.saved = True  # nothing new was said — mark done, don't save a blank row
                continue

            self._save(entry)
            entry.saved = True
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_manager`
  (Task 1b's test and all existing manager tests must pass.)

## Task 4 — Full verification

- [x] 4a. Run the whole suite and the system check; everything must pass.
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Task 5 — Clean the existing bad rows out of db.sqlite3

- [x] 5a. Back up the DB first (so this is reversible):
```bash
cp meet_bot/db.sqlite3 meet_bot/db.sqlite3.bak
```
  Verify: `ls -la meet_bot/db.sqlite3.bak`
- [x] 5b. Delete the non-final rows (the 108 `is_final=0` duplicates). The correct
  `is_final=1` rows are kept:
```bash
sqlite3 meet_bot/db.sqlite3 "DELETE FROM bots_utterance WHERE is_final = 0;"
```
  Verify (should print only `1|<count>`, i.e. no `is_final=0` rows remain):
  `sqlite3 meet_bot/db.sqlite3 "SELECT is_final, COUNT(*) FROM bots_utterance GROUP BY is_final;"`

## Task 6 — Live re-check, then close

- [x] 6a. Run a real bot in a meeting with two people talking; afterwards confirm the transcript
  has one clean row per spoken utterance and NO repeated/overlapping text:
  `sqlite3 -separator ' | ' meet_bot/db.sqlite3 "SELECT id, is_final, source_uuid, substr(text,1,60) FROM bots_utterance ORDER BY id DESC LIMIT 20;"`
  (Expect: distinct utterances, all `is_final=1`, one `source_uuid` per utterance.)
- [x] 6b. When 4a passes and 6a looks clean, flip P6.6 in `ALL_TASKS.md` to `[x]`.
  Verify: `grep -n "P6.6" ALL_TASKS.md` shows `### [x] P6.6`.

---

## Optional / later (NOT part of this fix) — crash-durable transcript cache
Only if you later want the transcript to survive a HARD crash (SIGKILL/OOM) mid-meeting, where
the `finally: _save_final_captions()` flush can't run. That is a durability feature, separate
from this duplicate-rows bug, and overlaps with the planned Redis work in **P7 (Redis + Celery)**.
If pursued, the shape would be: mirror each finalized caption into Redis keyed by
`source_uuid`, and on bot startup replay any un-persisted Redis entries into the DB. Track it as
its own backlog task; do not build it to fix the duplicates above.
