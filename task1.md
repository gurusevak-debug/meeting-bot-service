# task.md — P6.6: Fix duplicate/overlapping Utterance storage

Why/what: see **P6.6** in `ALL_TASKS.md` (the "why"). This file is only the ordered "how".
Follow subtasks strictly top-to-bottom. Legend (same as ALL_TASKS.md): `[ ]` todo,
`[~]` in progress, `[x]` verified done.

> **STATUS UPDATE (post-Group-H field testing):** Groups A–F shipped the per-speaker fix, but
> live testing surfaced TWO further problems that Groups A–H do not cover. Do NOT re-run or
> re-decide Groups A–H — they are done. New work starts at **Group I**.
>
> 1. **Bug:** the `Utterance` table still contains many duplicate rows for the same spoken line.
>    Only the row where `is_final=True` has the right (final, deduped) text — every other row is
>    a leftover from an earlier, non-final version of the same caption. This means something in
>    the write path is `INSERT`-ing a new row per event instead of updating the same row.
>    → Fixed in **Group I** (root cause, no Redis involved).
> 2. **Design change:** non-final (still-growing) captions should never reach Postgres at all.
>    They should live in Redis only, as a working cache, and get promoted to a single Postgres
>    `Utterance` row only once `CaptionTracker` finalizes them. If the bot process ends (clean
>    shutdown OR crash), whatever is still sitting in Redis must get finalized and written to
>    Postgres in the correct per-speaker order, then cleared from Redis.
>    → Fixed in **Groups J–K**.
>
> Do Group I first and confirm it alone fixes the duplicate-rows symptom before touching Redis —
> otherwise you can't tell which change fixed what.

## Locked design decision (do NOT re-decide while executing)
The fix keeps the current Selenium-polling architecture (no injected-JS/websocket rewrite).
Concretely:
- `read_captions()` returns ONE dict per on-screen caption **row** (per speaker), not the
  whole caption region as one text block. Row dict shape:
  `{"speaker_id": str, "speaker_name": str | None, "text": str}`.
- `CaptionTracker.observe()` takes that **list of rows** (not a string) and tracks each speaker
  independently, keyed by `speaker_id`. It emits the SAME event shape it already emits
  (`device_id`, `caption_id`, `speaker_name`, `text`, `is_final`), but with `device_id` =
  the speaker's id and a `caption_id` counter kept PER speaker.
- `ClosedCaptionManager` and `TranscriptStore` are NOT changed (they already dedupe by
  `device_id:caption_id` / `source_uuid` and attribute by `device_id`/`full_name`).
- `BotController._transcribe` passes the row list straight to `observe()`.
- Per-speaker rows already isolate speakers, so cross-speaker overlap is gone. A prefix-dedup
  safety net (Group F) handles the rarer within-speaker append case.

Run everything from the repo root with `venv/bin/python meet_bot/manage.py ...`.

## Locked design decision for Groups I–L (do NOT re-decide while executing)

- **Root cause first, cache second.** Group I fixes why duplicate rows exist at all (an upsert
  bug). Groups J–K then change WHEN we write to Postgres (only on `is_final=True`), using Redis
  purely as a durability buffer for the non-final in-progress text — Redis is NOT a new source of
  truth and nothing downstream (API, AI pipeline) ever reads from it.
- **Write path after this task:** `CaptionTracker.observe()/flush()` emit events exactly as today
  (unchanged). `ClosedCaptionManager.upsert_caption(event)` branches on `event["is_final"]`:
  - `False` → write/overwrite ONE Redis key for that `(device_id, caption_id)` pair with the
    current text + a timestamp. **Do not touch Postgres.**
  - `True` → write the Utterance row to Postgres via the existing `TranscriptStore` path (same as
    today), then delete that Redis key.
- **Redis key schema:** `interim:{meeting_object_id}:{device_id}:{caption_id}` → JSON value
  `{"speaker_name": str|None, "text": str, "last_change": float epoch, "meeting_object_id": str}`.
  TTL: 6 hours (safety net only — a real flush/recovery should always delete the key first).
- **Clean shutdown:** when `BotController` stops normally, call `tracker.flush()` (already forces
  every still-open speaker line to `is_final=True`), run each returned event through
  `manager.upsert_caption()` + `manager.process()` exactly like the normal poll loop, THEN close
  the meeting. This guarantees Redis is empty and Postgres has every utterance before exit.
- **Crash recovery (process killed, flush never ran):** a standalone management command scans
  Redis for leftover `interim:{meeting_object_id}:*` keys, groups by `device_id`, sorts each
  speaker's leftover keys by `caption_id` (numeric, ascending) so multi-utterance recovery writes
  in the right order, force-writes each as a final Utterance (apply the SAME prefix-dedup logic
  `CaptionTracker` already uses, against that speaker's last stored Utterance text if any), then
  deletes the keys. This command is the "figure out if it needs to go to the DB" logic — anything
  still in Redis needs to go to the DB, full stop, because Redis is only ever supposed to hold
  non-final text; if a key is still there, the bot died before finalizing it.
- **Config:** reuse the `REDIS_URL` env var already reserved for P7 in `ALL_TASKS.md` — do not
  invent a second Redis setting. Default to `redis://localhost:6379/0` for local dev.

---

## Group A — Read & confirm (no code changes)

- [x] A1. Open `meet_bot/bots/google_meet/google_meet_adapter.py` and confirm `read_captions()`
  currently returns `[{"speaker": None, "text": <whole region text>}]` from `region.text`.
  Verify: `grep -n "def read_captions" meet_bot/bots/google_meet/google_meet_adapter.py`
- [x] A2. Open `meet_bot/bots/bot_controller/caption_tracker.py` and confirm `observe(self, text)`
  takes a single string and tracks one global line.
  Verify: `grep -n "def observe" meet_bot/bots/bot_controller/caption_tracker.py`
- [x] A3. Open `meet_bot/bots/bot_controller/bot_controller.py` and confirm `_transcribe` does
  `text = lines[0]["text"] if lines else ""` then `self.tracker.observe(text)`.
  Verify: `grep -n "read_captions\|tracker.observe" meet_bot/bots/bot_controller/bot_controller.py`

## Group B — Write failing tests (test-first; these must FAIL before the fix)

- [x] B1. In `meet_bot/bots/test_transcript_store.py`, add a new `TestCase` class
  `MultiSpeakerNoOverlapTests` that builds a `Meeting`, a `TranscriptStore`, a
  `ClosedCaptionManager(store.save_utterance)`, and a `CaptionTracker(stable_seconds=3.0,
  time_func=FakeClock())` (define/copy a `FakeClock` like the one in `test_caption_tracker.py`).
  Reproduce the bug with staggered timing, driving `tracker.observe(rows)` (LIST of row dicts):
  (1) User1 row `[{"speaker_id":"User1","speaker_name":"User1","text":"Hello"}]`, advance clock
  3s, observe the same row again to finalize; `manager.process()`.
  (2) advance 5s; now BOTH rows are on screen (User1's finalized line is still visible), so
  observe `[{"speaker_id":"User1",...,"text":"Hello"},
  {"speaker_id":"User2","speaker_name":"User2","text":"Hi"}]`; advance 3s; observe the same two
  rows again; `manager.process()`.
  Assert: exactly 2 `Utterance` rows; ordered texts `["Hello","Hi"]`; speakers `User1`/`User2`;
  and NO single utterance contains both "Hello" and "Hi".
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_transcript_store.MultiSpeakerNoOverlapTests`
- [x] B2. In `meet_bot/bots/test_caption_tracker.py`, add `test_two_speakers_tracked_independently`:
  observe one list containing two speakers' rows growing, assert two events with DIFFERENT
  `device_id` values and both `is_final` False.
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_two_speakers_tracked_independently`
- [x] B3. In `test_caption_tracker.py`, add `test_two_speakers_finalize_same_cycle`: two speakers'
  rows, advance clock past `stable_seconds`, observe the same two rows once; assert the single
  `observe()` call returns TWO `is_final=True` events (one per speaker).
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_two_speakers_finalize_same_cycle`
- [x] B4. In `test_caption_tracker.py`, add `test_speaker_row_vanishes_is_finalized`: observe a
  speaker's row (non-final), then observe an EMPTY list (row gone); assert the second call
  returns one `is_final=True` event for that speaker.
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_speaker_row_vanishes_is_finalized`
- [x] B5. In `test_caption_tracker.py`, add `test_same_speaker_second_utterance_new_caption_id`:
  observe speaker row "Hello", advance 3s, observe "Hello" (finalize), then observe a row from
  the SAME speaker with text "Bye"; assert the "Bye" event has a DIFFERENT `caption_id` than the
  "Hello" event.
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_same_speaker_second_utterance_new_caption_id`
- [x] B6. In `test_caption_tracker.py`, add `test_blank_rows_are_ignored`: observe a list with a
  row whose `text` is `"   "`; assert `observe()` returns `[]`.
  Verify (must FAIL now — signature change): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_blank_rows_are_ignored`
- [x] B7. In `test_caption_tracker.py`, add `test_within_speaker_append_is_deduped`: observe
  speaker row "Hello", advance 3s, observe "Hello" (finalize → event text "Hello"); then observe
  the SAME speaker with text "Hello Bye" (Meet appended), advance 3s, observe "Hello Bye" again
  to finalize; assert the SECOND final event's `text` is `"Bye"` (prefix "Hello " stripped), not
  "Hello Bye".
  Verify (must FAIL now): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker.CaptionTrackerTests.test_within_speaker_append_is_deduped`

## Group C — Per-line tracking & finalization (`CaptionTracker`)

- [x] C1. In `meet_bot/bots/test_caption_tracker.py`, migrate the FIVE existing tests
  (`test_growing_text_stays_non_final_same_caption`, `test_stable_text_becomes_final`,
  `test_new_sentence_gets_new_caption_id`, `test_flush_finalizes_current`,
  `test_empty_text_is_ignored`) from `observe("some text")` to the new list API by wrapping each
  string as one row: `observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "some text"}])`.
  Leave their assertions otherwise unchanged.
  Verify (they will FAIL until C2): `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker`
- [x] C2. Rewrite `CaptionTracker` in `meet_bot/bots/bot_controller/caption_tracker.py` to track
  per-speaker state. Replace the single-line fields with a `dict[str, _SpeakerState]` keyed by
  `speaker_id`, where each `_SpeakerState` holds: `caption_id: int`, `text: str`,
  `last_change: float`, `finalized: bool`, `last_final_text: str`, `name: str | None`.
  `observe(self, rows: list[dict]) -> list[dict]` does, using `now = self._now()`:
  for each row with non-empty stripped `text` (skip blanks): let `sid = row["speaker_id"]`,
  `name = row.get("speaker_name")`; if the speaker is untracked OR its state is `finalized`,
  start a new line (`caption_id = prev.caption_id + 1 if prev else 1`, `finalized=False`,
  `text=text`, `last_change=now`, carry `last_final_text` from prev if any) and emit an
  `is_final=False` event; elif `text != state.text`, update text + `last_change=now` and emit
  `is_final=False`; elif not finalized and `now - state.last_change >= stable_seconds`, set
  `finalized=True` and emit a FINAL event. After the loop, for every tracked speaker whose
  `speaker_id` was NOT in this call's rows and is not finalized, set `finalized=True` and emit a
  FINAL event. Track the set of present ids to do this.
  `flush(self)` emits a FINAL event for every tracked speaker that is not finalized.
  The FINAL-event builder must apply prefix-dedup: `out = state.text`; if `state.last_final_text`
  and `state.text.startswith(state.last_final_text)`, `out = state.text[len(state.last_final_text):].strip()`;
  then set `state.last_final_text = state.text`; the event's `text` is `out`.
  Every emitted event keeps the existing shape:
  `{"device_id": sid, "caption_id": str(state.caption_id), "speaker_name": name, "text": <full text for non-final / deduped text for final>, "is_final": <bool>}`.
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_tracker`
  (all migrated tests from C1 and all new tests B2–B7 must now pass).

## Group D — Per-line caption capture (`read_captions`)

- [x] D1. In `meet_bot/bots/test_google_meet_adapter.py`, update `ReadCaptionsTests`:
  keep `test_returns_empty_list_when_no_caption_region` as-is. Replace
  `test_returns_caption_text_when_present` with `test_returns_one_dict_per_caption_row`: mock the
  region so `region.find_elements(...)` returns two fake row elements; make each row element's
  `find_elements(...)` return a fake speaker element (`.text` = "Alice"/"Bob") and a fake text
  element (`.text` = "Hello"/"Hi"); assert `read_captions()` returns
  `[{"speaker_id":"Alice","speaker_name":"Alice","text":"Hello"},
  {"speaker_id":"Bob","speaker_name":"Bob","text":"Hi"}]`.
  Verify (must FAIL until D2): `venv/bin/python meet_bot/manage.py test bots.test_google_meet_adapter.ReadCaptionsTests`
- [x] D2. In `meet_bot/bots/google_meet/google_meet_adapter.py`, add three module-level selector
  constants near the other selectors (these are STARTING values; Group G confirms them against a
  real DOM):
  `CAPTION_ROW_SELECTOR = ":scope > div"`,
  `CAPTION_SPEAKER_SELECTOR = "[data-self-name], .zs7s8d, span:first-child"`,
  `CAPTION_TEXT_SELECTOR = "div[jsname], .bh44bd, span:last-child"`.
  Add a private helper `_first_text(self, element, css) -> str` that returns
  `element.find_elements(By.CSS_SELECTOR, css)[0].text.strip()` if any match else `""`.
- [x] D3. In the same file, rewrite `read_captions()` to: find the region via
  `CAPTION_REGION_SELECTOR` (return `[]` if None); iterate
  `region.find_elements(By.CSS_SELECTOR, CAPTION_ROW_SELECTOR)`; for each row build
  `speaker_name = self._first_text(row, CAPTION_SPEAKER_SELECTOR) or None` and
  `text = self._first_text(row, CAPTION_TEXT_SELECTOR)`; skip rows whose `text` is empty; append
  `{"speaker_id": speaker_name or "unknown", "speaker_name": speaker_name, "text": text}`; return
  the list.
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_google_meet_adapter.ReadCaptionsTests`

## Group E — Wire the controller

- [x] E1. In `meet_bot/bots/bot_controller/bot_controller.py`, in `_transcribe`, replace the two
  lines `lines = adapter.read_captions()` / `text = lines[0]["text"] if lines else ""` and the
  `for event in self.tracker.observe(text):` header with:
  `for event in self.tracker.observe(adapter.read_captions()):` (keep the existing
  `self.manager.upsert_caption(event)` body and the following `self.manager.process()`).
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_bot_controller`

## Group F — Storage & speaker attribution (verify unchanged path works end-to-end)

- [x] F1. Confirm `ClosedCaptionManager` and `TranscriptStore` still pass unchanged with the new
  per-speaker events (they key on `device_id:caption_id` / `source_uuid = device_id-caption_id`
  and set `Participant` from `device_id`/`full_name`).
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_manager bots.test_transcript_store`
- [x] F2. Confirm the Group B reproduction test now PASSES (one clean row per utterance, correct
  speakers, no overlap).
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_transcript_store.MultiSpeakerNoOverlapTests`

## Group G — Live DOM selector confirmation (the one non-unit step)

- [ ] G1. Confirm/fix the real caption selectors from D2 against a live meeting (unit tests use
  mocked elements and do NOT prove the selectors match Google Meet's actual DOM). Procedure:
  join a real meeting with a bot, turn captions on, have two people speak; then in the bot's
  Chrome (via the live-view/session page or DevTools on the Xvfb display) inspect the element
  matched by `div[role="region"][aria-label="Captions"]`; verify each speaker's caption is a
  separate element matched by `CAPTION_ROW_SELECTOR`, and that `CAPTION_SPEAKER_SELECTOR` and
  `CAPTION_TEXT_SELECTOR` select the name and text within a row. If any is wrong, update the
  constant in `google_meet_adapter.py` to the correct selector and re-run D3's test.
  Verify: with a real meeting, `GET /api/meetings/<id>/transcript/` shows one row per spoken
  utterance, attributed to the right speaker, with no repeated text. (Unit fallback if no live
  meeting is available right now: `venv/bin/python meet_bot/manage.py test bots.test_google_meet_adapter.ReadCaptionsTests` — but leave G1 `[ ]` until the live check is actually done.)

## Group H — Verify & close (Groups A–F only)

- [ ] H1. Run the whole suite and the system check; confirm the Group B reproduction test passes
  and nothing else broke.
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`
- [ ] H2. Do NOT flip P6.6 to `[x]` yet — Groups I–L below are also part of P6.6's scope (the
  duplicate-row bug was found before P6.6 was fully closed out). Flip it in **Group L** instead.

---

## Group I — Root-cause the duplicate-row bug (no Redis yet)

- [ ] I1. Write a failing reproduction test in `meet_bot/bots/test_caption_manager.py`
  (`DuplicateWriteTests`): build a `Meeting`, `TranscriptStore`, `ClosedCaptionManager`; call
  `manager.upsert_caption({"device_id":"User1","caption_id":"1","speaker_name":"User1","text":"Hel","is_final":False})`,
  then `manager.process()`, then `upsert_caption({...same device_id/caption_id...,"text":"Hello","is_final":False})`,
  `manager.process()`, then `upsert_caption({...same ids...,"text":"Hello","is_final":True})`,
  `manager.process()`. Assert `Utterance.objects.filter(source_uuid="User1-1").count() == 1` and
  that row's `text == "Hello"`.
  Verify (must FAIL now, showing the actual duplicate count): `venv/bin/python meet_bot/manage.py test bots.test_caption_manager.DuplicateWriteTests`
- [ ] I2. Open `meet_bot/bots/bot_controller/closed_caption_manager.py` (or wherever
  `ClosedCaptionManager`/`upsert_caption`/`process` live — grep first:
  `grep -rn "class ClosedCaptionManager" meet_bot/bots/`) and read `upsert_caption` +
  `process` + `TranscriptStore.save_utterance`. Identify whichever of these creates a NEW row
  per call instead of updating by `source_uuid`. Common causes to check for specifically:
  - `save_utterance` calls `Utterance.objects.create(...)` instead of
    `Utterance.objects.update_or_create(source_uuid=..., defaults={...})`.
  - `process()` iterates a pending-events list but never clears/replaces the entry for a
    `device_id:caption_id` key that already has a queued event, so both the old (non-final) and
    new (final) event get flushed separately.
  Fix whichever is true using `update_or_create(source_uuid=f"{device_id}-{caption_id}", defaults={...})`
  so repeated calls for the same key update one row.
- [ ] I3. Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_manager bots.test_transcript_store bots.test_caption_manager.DuplicateWriteTests`
  — I1's test now passes, and F1/F2's existing tests still pass (no regression).

## Group J — Redis interim cache (non-final captions never touch Postgres)

- [ ] J1. Add Redis client dependency and setting. Add to `meet_bot/requirements.txt` (or
  `pyproject.toml`): `redis>=5.0`. In `meet_bot/meet_bot/settings.py` add, next to the other
  `env()` reads from P1:
  ```python
  REDIS_URL = env("REDIS_URL", default="redis://localhost:6379/0")
  ```
- [ ] J2. Create `meet_bot/bots/bot_controller/interim_cache.py`:
  ```python
  import json
  import time
  from django.conf import settings
  import redis

  _client = None

  def get_client():
      global _client
      if _client is None:
          _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
      return _client

  def _key(meeting_object_id: str, device_id: str, caption_id: str) -> str:
      return f"interim:{meeting_object_id}:{device_id}:{caption_id}"

  def set_interim(meeting_object_id: str, device_id: str, caption_id: str,
                   speaker_name: str | None, text: str) -> None:
      payload = {
          "speaker_name": speaker_name,
          "text": text,
          "last_change": time.time(),
          "meeting_object_id": meeting_object_id,
      }
      get_client().set(_key(meeting_object_id, device_id, caption_id),
                        json.dumps(payload), ex=6 * 60 * 60)

  def clear_interim(meeting_object_id: str, device_id: str, caption_id: str) -> None:
      get_client().delete(_key(meeting_object_id, device_id, caption_id))

  def scan_interim(meeting_object_id: str) -> list[dict]:
      client = get_client()
      out = []
      for key in client.scan_iter(match=f"interim:{meeting_object_id}:*"):
          raw = client.get(key)
          if not raw:
              continue
          data = json.loads(raw)
          _, mid, device_id, caption_id = key.split(":", 3)
          data.update({"device_id": device_id, "caption_id": caption_id, "_key": key})
          out.append(data)
      return out
  ```
- [ ] J3. In `ClosedCaptionManager.upsert_caption` (same file fixed in I2), branch on `is_final`:
  ```python
  from bots.bot_controller.interim_cache import set_interim, clear_interim

  def upsert_caption(self, event: dict) -> None:
      meeting_object_id = self.meeting.object_id  # adjust attribute name to match your class
      if not event["is_final"]:
          set_interim(meeting_object_id, event["device_id"], event["caption_id"],
                      event.get("speaker_name"), event["text"])
          return  # do NOT touch Postgres for non-final events
      clear_interim(meeting_object_id, event["device_id"], event["caption_id"])
      # ...existing code that queues/writes the final event to TranscriptStore stays here...
  ```
  Adjust attribute/method names to match the actual class found in I2 — this snippet shows the
  branch, not a verbatim drop-in.
- [ ] J4. Add tests in `test_caption_manager.py`:
  `test_non_final_event_does_not_write_utterance` (call `upsert_caption` with `is_final=False`,
  `manager.process()`, assert `Utterance.objects.count() == 0`, assert
  `interim_cache.scan_interim(meeting.object_id)` returns one entry with the right text — use
  `fakeredis` or monkeypatch `interim_cache.get_client` in tests, don't require a real Redis).
  `test_final_event_writes_utterance_and_clears_cache` (same, then `is_final=True`, assert one
  `Utterance` row and `scan_interim(...) == []`).
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_caption_manager`

## Group K — Flush on shutdown + crash-recovery management command

- [ ] K1. In `meet_bot/bots/bot_controller/bot_controller.py`, find the method that stops the bot
  cleanly (grep: `grep -n "def stop\|def cleanup\|def shutdown" meet_bot/bots/bot_controller/bot_controller.py`).
  Before it closes/ends the meeting, add:
  ```python
  for event in self.tracker.flush():
      self.manager.upsert_caption(event)
  self.manager.process()
  ```
  This forces every still-open per-speaker line to `is_final=True`, which (per Group J) writes it
  to Postgres and clears its Redis key — so a clean shutdown always leaves Redis empty for that
  meeting.
- [ ] K2. Create `meet_bot/bots/management/commands/recover_interim_captions.py`:
  ```python
  from collections import defaultdict
  from django.core.management.base import BaseCommand
  from bots.models import Meeting  # adjust import path to match actual app layout
  from bots.bot_controller.interim_cache import scan_interim, get_client
  from bots.bot_controller.caption_manager import ClosedCaptionManager  # adjust import
  from bots.bot_controller.transcript_store import TranscriptStore  # adjust import

  class Command(BaseCommand):
      help = "Force-writes any leftover Redis interim captions to Postgres (crash recovery)."

      def add_arguments(self, parser):
          parser.add_argument("--meeting", required=True, help="Meeting object_id")

      def handle(self, *args, **options):
          meeting_object_id = options["meeting"]
          meeting = Meeting.objects.get(object_id=meeting_object_id)
          store = TranscriptStore(meeting)
          manager = ClosedCaptionManager(store.save_utterance)

          leftovers = scan_interim(meeting_object_id)
          by_speaker = defaultdict(list)
          for row in leftovers:
              by_speaker[row["device_id"]].append(row)

          recovered = 0
          for device_id, rows in by_speaker.items():
              rows.sort(key=lambda r: int(r["caption_id"]))
              for row in rows:
                  manager.upsert_caption({
                      "device_id": device_id,
                      "caption_id": row["caption_id"],
                      "speaker_name": row["speaker_name"],
                      "text": row["text"],
                      "is_final": True,
                  })
                  recovered += 1
          manager.process()

          client = get_client()
          for row in leftovers:
              client.delete(row["_key"])

          self.stdout.write(self.style.SUCCESS(
              f"Recovered {recovered} leftover caption(s) for meeting {meeting_object_id}."))
  ```
  Adjust the three import paths at the top to whatever I2 found the real classes to be.
- [ ] K3. Add a test for K2 in a new `meet_bot/bots/test_recover_interim_captions.py`: seed two
  fake interim Redis entries for the same `device_id` with `caption_id` "1" and "2" out of order,
  run the command via Django's `call_command`, assert two `Utterance` rows exist in caption_id
  order and Redis is empty afterward (mock/monkeypatch the redis client the same way as J4).
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_recover_interim_captions`

## Group L — Verify & close (all of P6.6, including I–K)

- [ ] L1. Run the whole suite and the system check.
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`
- [ ] L2. Manual smoke test with a real Redis running (`redis-server` or
  `docker run -p 6379:6379 redis` locally): run a real/staged meeting, speak, confirm via
  `redis-cli keys "interim:*"` that a key appears while talking and disappears once the line goes
  final; confirm `Utterance` table only ever gains ONE row per spoken line.
- [ ] L3. Kill the bot process mid-sentence (no clean shutdown), confirm the Redis key for that
  in-progress line is still present, then run
  `venv/bin/python meet_bot/manage.py recover_interim_captions --meeting <object_id>` and confirm
  the missing Utterance row appears and the Redis key is gone.
- [ ] L4. Flip P6.6 from `[~]` to `[x]` in `ALL_TASKS.md` (change only the P6.6 checkbox).
  Verify: `grep -n "P6.6" ALL_TASKS.md` shows `### [x] P6.6`.