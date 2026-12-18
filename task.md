# task.md — P23.1: Occurrences, join service, reliable bot endings

Working file for `ALL_TASKS.md` **P23.1**. The full plan lives in the spec:
`.kiro/specs/post-meeting-llm-transcript/` (`requirements.md`, `design.md`, `tasks.md`, group 1).
Each subtask below is one task from that group; the detailed steps, requirement links and
property tests are listed there, so they are not copied here.

Goal: every sitting of a Meet link is its own `Meeting` occurrence (keyed by the Meet code,
numbered per display date), every join goes through one Join_Service, and every bot records
why it left.

Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.

Verify from the repo root:
```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
venv/bin/python meet_bot/manage.py test bots
```

## Subtasks (spec group 1)
- [x] 1.1 Failing tests for the occurrence helpers (`test_occurrences.py`).
- [x] 1.2 Occurrence fields, `Bot.end_reason`, `MeetingAuditLog`; migrations 0009–0011
  (`test_migration_0010.py`).
- [x] 1.3 `bots/services/occurrences.py` + `bots/services/join.py::join_meeting`; join API and
  `launch_bot` use it (`test_join_service.py`).
- [x] 1.4 Properties 1–3 (`test_occurrence_properties.py`).
- [x] 1.5 / 1.6 Exit handling: 2-miss rule, `exit_kind()`, end reasons, `--lang=en-US`, `tick`
  heartbeats, SIGTERM → `stopped`.
- [x] 1.7 Leave-when-alone (`bot_controller/alone.py`, `test_alone.py`).
- [x] 1.8 Settings, `checks.py` ranges, `.env.example`, README, AGENTS.md.
- [~] 1.9 Checkpoint: automated checks green and the offline rehearsal done (incl. the `_finish`
  fix: it now ends the occurrence under the key lock with a conditional update, so a late bot
  no longer rewrites a stale end time or ends an occurrence a new bot just joined;
  `FinishMeetingStateTests`). Open: the manual real-Meet demo, then user sign-off.

## Manual demo (real Meet)
1. Two bots on one link (2nd URL variant) → one occurrence, 2nd is `listener`.
2. End both normally, join again → occurrence #2, same date.
3. `kill -9` a bot, wait 5 min, join → old occurrence ended, bot `lost_heartbeat`, new one created.
4. Disconnect the network ~30 s (bot ends `connection_lost`), join within 5 min → reopened.

## Spec group 2 (ALL_TASKS.md P23.2, worker foundation) — status
- [x] 2.1–2.8 Job queue, worker command, sweeper/fingerprint/finish_check, bot finish hook,
  Compose `worker` service (see the spec's `tasks.md`).
- [~] 2.9 Checkpoint: `check`, `test bots` (534 tests, 3 skipped), `makemigrations --check`
  green. Offline rehearsal: `test_group2_flow.py` runs a real `TranscriptWorker` against a
  killed transcriber → Recording COMPLETED (duration from data size) and fingerprinted, bot
  `lost_heartbeat`, occurrence ENDED, one `transcribe_meeting` job left `queued`.
  The "database table is locked: bots_job" traceback was a test artefact (SQLite shared-cache
  in-memory test DB fails table locks at once; a file DB waits for `timeout=20`); the SIGTERM
  test now writes under `GatedQueue.gate`. Open: the manual real-Meet demo, then user sign-off.

## Spec group 3 (ALL_TASKS.md P23.3, idle listeners, takeover, recording content) — status
- [x] 3.1–3.4 Unified meeting loop, `claim_transcriber`, promote/demote, Property 4
  (`test_single_transcriber_properties.py`), RecordMix + low-disk guard (`test_record_mix.py`).
- [x] 3.5 Checkpoint: `check`, `test bots`, `makemigrations --check` green. Open: the manual
  real-Meet demo (kill -9 the transcriber, the listener takes over within ~60 s).

## Spec group 4 (ALL_TASKS.md P23.4, live speaker activity and attendance) — status
- [x] 4.1 `test_activity_tracker.py` (36 pure tests: caption blocks, 500 ms updates, 1.5 s
  end, tile debounce, presence misses, duplicate names, signal grace).
- [x] 4.2 `SpeakerEvent` + `ParticipantPresence` (migration `0014_activity_capture`),
  `bot_controller/activity_tracker.py` (pure) and `bot_controller/activity_recorder.py`
  (bounded queue of 10 000, writer thread, `bulk_create`, `Meeting.flags`);
  `test_activity_recorder.py`.
- [x] 4.3 Wiring: `adapter.read_activity()` (one `execute_script`, `activity_js.py`),
  `ACTIVITY_TICK_SECONDS` + `MEET_TILE_SIGNAL` (settings, `.env.example`, `checks.py` float
  range), the loop's `_idle` tile ticks, caption rows feeding both pipelines, one people read
  serving attendance and leave-when-alone, `_close_activity` between the caption flush and
  `adapter.leave`; `test_activity_wiring.py`.
- [x] 4.4 Property 17 (`test_capture_isolation_properties.py`): breaking ActivityRecorder
  (each method), RecordMix, AloneDetector, `read_people` or `read_activity` at a seeded call
  still saves the transcript, closes the Recording, runs every cleanup step and leaves zero
  PulseAudio modules.
- [x] 4.5 Checkpoint: `check` clean, `makemigrations --check` clean, `test bots` 638 tests
  green (3 skipped). Open: the manual real-Meet demo (two humans, one speaking Hindi).

## Spec group 8 (ALL_TASKS.md P23.8, Dashboard) — status
- [x] 8.1/8.2 `bots/dashboard/` (queries, views, forms, urls), `bots/templatetags/display.py`,
  templates under `bots/templates/dashboard/` and statics in `bots/static/dashboard/`;
  `test_dashboard.py` (55 tests: auth matrix, counts per range, status order, a 5-query
  budget for the occurrence table, series page, meeting tabs, partials with `data-state`,
  CSRF on every POST, transcript text escaped).
- [x] 8.3 Join form → `join_meeting` (only `https://meet.google.com/`, 409/503/400 shown as
  messages, redirect says transcriber or idle listener).
- [x] 8.4 Polling and seeking: `static/dashboard/app.js` (`[data-poll]`, pause while hidden,
  back off after 3 errors, live-to-final swap with an `aria-live` announcement, newer-version
  notice, seek buttons) and `bots/ranges.py` (`range_response`: 200/206/416, one range,
  multi-range ignored) on `RecordingViewSet.audio`, which now also accepts a staff session.
- [x] 8.5 Accessibility pass (keyboard-only walkthrough of every page, by hand):
  - skip link first in the DOM; `:focus-visible` outline on every interactive element;
  - every input has a `<label for=...>`; tables have `<caption>` and `scope="col"`;
  - status is text (`Completed`, `Running`, ...) plus a colour class, never colour alone;
  - the palette in `app.css` is documented with its contrast ratio against white
    (5.3:1 to 15.9:1, all ≥ 4.5:1);
  - line times are `<button>`s, so seeking works from the keyboard;
  - one-column layout below 600 px (`@media` block), checked at 360 px in the browser's
    responsive mode;
  - logout is a POST form, so no link can sign a reader out.
  Full WCAG conformance still needs a manual pass with a screen reader - noted, not claimed.
- [x] 8.6 Checkpoint: `check` clean, `makemigrations --check` clean, `test bots` green.
  Open: the real-Meet demo (join from the form, watch live captions turn into a final
  transcript, download TXT/SRT, see #1 and #2 on the series page).

## Spec group 9 (ALL_TASKS.md P23.9, evidence pages and retention) — status
- [x] 9.1/9.2 `bots/evidence.py` (roster, person turns, turn clip, turn check, evidence
  JSON) + `transcription/turn_check.py` (`TurnCheck` model, migration `0017_turn_check`,
  clip = turn ±250 ms after the integrity check, `difflib` word similarity, `differs` below
  0.6, hourly cap) + the Dashboard People tab and person page (keyboard-usable `<audio>` per
  turn); `test_evidence.py` (25 tests incl. the auth matrix, 410 after deletion and "stored
  evidence is never updated").
- [x] 9.3 `transcription/retention.py` + `purge_audio` + the sweeper's 24 h schedule;
  `test_retention.py` (19 tests: age rule, keep rules, rows kept, `.work` cleanup, dry run,
  command, sweeper integration).
- [x] 9.4 README (Dashboard, evidence and retention sections, new API rows, new env rows),
  AGENTS.md key concepts, `ALL_TASKS.md` P23.0-P23.9 marked done with dates.
- [x] 9.5 Checkpoint: `check` clean, `makemigrations --check` clean, `test bots` 1069 tests
  OK (4 skipped). Offline rehearsal: a fresh database migrates cleanly (0001..0017) and
  `purge_audio --dry-run` / `backfill_transcripts --dry-run` both run against it.
  Open: the real-Meet demo (People tab of a real meeting, play a turn, run a turn check).

## Whole feature (P23) — automated state
- `venv/bin/python meet_bot/manage.py check` - clean.
- `venv/bin/python meet_bot/manage.py makemigrations --check --dry-run` - no changes.
- `venv/bin/python meet_bot/manage.py test bots` - 1069 tests, OK (4 skipped: 3 pre-existing,
  1 the live OpenAI check that needs `TRANSCRIPT_LIVE_LLM_TESTS=1`).
- Every group's manual real-Meet demo is still open; everything else in the spec's `tasks.md`
  is implemented and marked `[x]`.

## Manual demo, group 4 (real Meet)
1. Join a real meeting with two humans; have one speak Hindi.
2. Expect `SpeakerEvent` rows for both (caption kinds always; tile kinds only if Meet really
   exposes a speaking marker - see `docs/livekit-integration/meet-dom-notes.md`), one
   `ParticipantPresence` per person with join/leave times, and unchanged `Utterance` rows.

## Manual demo, group 2 (real Meet)
1. In `.env` (or exported): `RECORDING_ENABLED=true`, `TRANSCRIPT_ENABLED=true`,
   `TRANSCRIPT_LLM_API_KEY=sk-dummy`; for a shorter wait `RECORDING_RECOVERY_GRACE_SECONDS=60`,
   `TRANSCRIPT_RECOVERY_INTERVAL_SECONDS=10`.
2. `venv/bin/python meet_bot/manage.py launch_bot --url "<meet-url>" --name Bot --max-seconds 900`;
   admit it, talk ~30 s.
3. `pgrep -f "launch_bot.*<meet-code>"` then `kill -9 <pid>` (also kill the bot's leftover
   Chrome/Xvfb if any; the WAV stops growing).
4. `venv/bin/python meet_bot/manage.py run_transcript_worker`; wait until both the grace
   (300 s, or 60 s) and the 120 s file quiet time have passed, plus one sweep interval. The log
   shows "Recovered recording …", then finish_check and fingerprint jobs done.
5. Inspect in `venv/bin/python meet_bot/manage.py shell`:
   ```python
   from bots.models import Bot, Job, Recording
   r = Recording.objects.latest("started_at"); print(r.state, r.duration_ms, r.sha256[:12], r.usable)
   print(Bot.objects.filter(pk=r.bot_id).values("state", "end_reason"))
   print(list(Job.objects.filter(meeting=r.meeting).values_list("kind", "status", "attempts")))
   ```
   Expect `completed`, a duration close to the talk time, a sha256, bot `failed`/`lost_heartbeat`,
   `finish_check` + `fingerprint` `done`, and one `transcribe_meeting` `queued` that stays queued.
