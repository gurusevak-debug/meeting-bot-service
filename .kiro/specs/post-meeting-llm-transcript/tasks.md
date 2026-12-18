# Implementation Plan: post-meeting-llm-transcript

## Overview

Build the feature in a DOM spike (task 0 = P23.0) plus nine groups, matching backlog items
P23.1–P23.9 in `ALL_TASKS.md`. Each
group writes its failing tests first, then the code, and ends green and demoable. Later groups
only build on earlier ones. Caption saving into `Utterance` must keep working after every task.
`test_transcript_parity*` and `test_cleanup_*` are the guard rails, so run them after any change
to `bot_controller.py`.

Commands used throughout (run from the repo root):

```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py test bots
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
```

Rules for every task:

- **Tests stay offline.** Property tests use stdlib `random.Random(seed)` with fixed seeds and
  `subTest` (no `hypothesis`). Default tests fake OpenAI, `pactl`, `parec`, DNS and HTTP, and
  never touch the network, PulseAudio or `db.sqlite3` (Req 27.1).
- **Migrations ship with the models.** Each group adds the migration for the models it
  introduces. Migrations are never edited once applied.
- **New settings are documented.** Every new setting goes to `settings.py` (via `env`),
  `.env.example` and the range check in `bots/checks.py`, in the task that first uses it.

## Tasks

- [x] 0. Meet DOM spike (manual, before any capture code)
  - [x] 0.1 Record the real Meet DOM facts the design marks unverified
    - Run one real Meet with Chrome started with `--lang=en-US` and two humans. Note in a new
      section of `docs/livekit-integration/` (file `meet-dom-notes.md`):
      - whether `[data-participant-id]` tiles expose a speaking attribute, and its name
      - the `More options for <name>` labels
      - the People button selector and whether Ctrl+Alt+P works
      - the participant list selector
      - whether opening the People panel hides the caption region or the caption button at
        1280×720
      - the exact texts of the exit pages: host ends call, removed, network lost, left
      - CPU use of one `execute_script` snapshot every 0.3 s
    - Put the confirmed selectors and phrases into `bots/google_meet/activity_js.py` as
      constants with a "verified on <date>" comment
    - If no tile speaking signal exists, record it and plan `MEET_TILE_SIGNAL=false` as the
      default
    - _Requirements: 1.5, 3.2, 3.6, 5.1_

- [x] 1. P23.1 Occurrences, join service and reliable bot endings
  - [x] 1.1 Write failing tests for the occurrence helpers
    - New `bots/test_occurrences.py`, pure where possible:
      - `meeting_storage_key` for URL variants
      - `is_stale` (no live bot, last heartbeat or `created_at` older than the stale time)
      - `can_reopen`: true only within the grace window and only when every bot ended with
        `error`, `connection_lost` or `lost_heartbeat`; false with no bots, with any normal end
        reason, or with legacy bots that have no end reason
      - occurrence date in `DISPLAY_TIME_ZONE` around midnight (e.g. 23:59 IST vs UTC)
      - next index per (key, date)
      - option merge: unions, cap of 5 → `ValidationError`, `post_process` OR, title fill-in only
        when empty
    - _Requirements: 1.4, 1.6, 1.7, 1.10, 1.11, 1.13, 17.2, 25.3_

  - [x] 1.2 Add occurrence fields and migrations 0009–0011
    - `Meeting`: `meeting_key`, `occurrence_date`, `occurrence_index`, `title`, `started_at`,
      `reopen_count`, `post_process`, `options`, `flags`, `evidence_hold`
    - `Bot`: `end_reason` (TextChoices incl. `connection_lost`, `alone`, `lost_heartbeat`),
      `promoted_at`, `demoted_at`
    - `Recording`: `host`, `timing_version` (default 2), `includes_bot_audio`
    - `MeetingAuditLog` model
    - `0010` data migration:
      - fill `meeting_key`
      - occurrence date and index from `created_at` in `DISPLAY_TIME_ZONE`
      - `started_at` from the earliest Recording
      - `timing_version=1` on existing Recordings
      - end extra ACTIVE rows per key, keeping the newest, with `flags.merged_on_migration`
    - `0011`: `one_active_occurrence_per_key` and `unique_occurrence_index` constraints
    - New `bots/test_migration_0010.py` with a fixture DB holding two ACTIVE variants of one
      code, legacy recordings, and rows across midnight
    - _Requirements: 1.1, 1.10, 1.14, 1.15, 5.1, 14.7_

  - [x] 1.3 Implement `bots/services/occurrences.py` and `bots/services/join.py`
    - `lock_meeting_key(key)`: Postgres advisory lock on a hash of the key; SQLite unchanged;
      other vendors raise `NotImplementedError`
    - `join_meeting(JoinRequest) -> JoinResult` as in design §1 (stale-end with
      `lost_heartbeat`, reopen with audit log, create with index, title copy, option merge,
      speaking claim, election)
    - `elect_and_create_bot` becomes a thin wrapper so existing callers and tests keep working
    - The join view and `launch_bot` call `join_meeting`; the process spawn moves to
      `transaction.on_commit`
    - `JoinRequestSerializer` gets `title`, `post_process`, `translate_to`, `language_hints`
      (validated against `TRANSCRIPT_ALLOWED_LANGUAGES`) and `callback_url` (accepted and stored
      only; the URL guard comes in 7.4)
    - The join response adds `meeting`, `title`, `occurrence_date`, `occurrence_index`,
      `occurrence_outcome`, `warnings`, `dashboard_url` and the transcript URLs (pointing at
      endpoints that come in group 7)
    - Make 1.1 pass; update `test_join_api.py`, `test_launch_bot.py`,
      `test_role_assignment_properties.py` and `test_speaking_claim*.py` for the new keys
      without weakening them
    - _Requirements: 1.2, 1.3, 1.4, 1.6, 1.7, 1.11, 1.12, 2.1, 17.1, 17.2, 17.4_

  - [x] 1.4 Write property tests for occurrences
    - **Property 1: Meeting key is variant-proof**
      - Seeded variants (case, scheme, trailing slash, `?authuser=n`, fragment) of random codes
    - **Property 2: Occurrence numbering**
      - Random sequences of create/end/reopen across keys and times near midnight; indexes
        1..N per (key, date), reopen keeps the index
    - **Property 3: One active occurrence**
      - Random interleavings of `join_meeting`, stale-end, reopen and `_finish`
    - **Validates: Requirements 1.13, 1.14, 1.15, 25.3**

  - [x] 1.5 Write failing tests for bot exit handling
    - Extend `bots/test_bot_controller.py` with the fake adapter:
      - a single `is_in_meeting()` false does not end the bot; two in a row 1 s apart do
      - `exit_kind()` phrases map to `meeting_ended`, and network or unknown texts to
        `connection_lost`
      - deadline → `max_duration`; `KeyboardInterrupt` → `stopped`; exception → `error`;
        never admitted → `never_admitted`
      - `end_reason` is stored by `_finish` after the caption flush
      - `ensure_unmuted` and `enable_captions` call the `tick` callback, so the heartbeat
        never goes stale for more than 5 s during admission
    - New `bots/test_google_meet_adapter.py` cases: Chrome options include `--lang=en-US`;
      `exit_kind` classification from fixture page texts
    - _Requirements: 5.1, 2.1_

  - [x] 1.6 Implement bot exit handling
    - Adapter: `--lang=en-US` plus the `intl.accept_languages` pref, `exit_kind()`, and a
      `tick` parameter on long waits
    - Controller: 2-miss exit rule, `EndReason` returned from the loop, `end_reason` written in
      `_finish`, `started_at` set on the occurrence at first admission (conditional update
      while it is null)
    - `run_bot`: a SIGTERM handler that raises `KeyboardInterrupt`
    - Make 1.5 pass; run the parity and cleanup tests
    - _Requirements: 1.10, 5.1_

  - [x] 1.7 Write failing tests, then implement leave-when-alone
    - New `bots/bot_controller/alone.py` (`AloneDetector`, pure) and `bots/test_alone.py`:
      - initial wait (900 s) before the first human
      - 120 s alone after humans were seen
      - 0 disables it
      - an unknown reading (`None`) never triggers
      - bot names (all bots of the occurrence, case-insensitive) and `is_bot` participants
        are excluded
    - Adapter `read_people()` using the selectors from 0.1 (panel, else tiles); returns `None`
      when unreadable
    - Controller: listeners read people every 30 s and transcribers every 15 s; leave with
      `alone`
    - Settings: `LEAVE_WHEN_ALONE_SECONDS`, `LEAVE_WHEN_ALONE_INITIAL_SECONDS`
    - _Requirements: 1.5, 1.8, 1.9, 5.1_

  - [x] 1.8 Settings, checks and docs for group 1
    - `settings.py`: `DISPLAY_TIME_ZONE`, `MEETING_REJOIN_GRACE_SECONDS`,
      `TRANSCRIPT_STALE_MEETING_SECONDS`, `TRANSCRIPT_ALLOWED_LANGUAGES`, SQLite
      `OPTIONS["timeout"]=20`
    - `bots/checks.py`: ranges and the IANA zone check
    - `.env.example` entries
    - README: occurrences, the deploy note "migrate with no bots running", NTP note
    - AGENTS.md key concept "A Meeting is one occurrence"
    - _Requirements: 16.1, 16.6, 25.1, 25.5_

  - [x] 1.9 Checkpoint: group 1 green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo:
      - two bots on one link → one occurrence (2nd is listener)
      - end both, join again → occurrence #2 same date
      - kill a bot with `kill -9`, wait 5 min, join → old occurrence ended `lost_heartbeat`,
        new one created
      - disconnect the network for 30 s → occurrence reopened
    - Ask the user before continuing to group 2

- [x] 2. P23.2 Worker foundation
  - [x] 2.1 Write failing Job_Queue tests
    - New `bots/test_jobs.py`:
      - enqueue dedup on (kind, meeting, ref) while queued or running; a new row after done or
        failed; explicit dedup for `meeting=None`
      - claim respects `run_after` and order
      - conditional claim: two claim calls on one job → one winner
      - heartbeat and `release_stale` keep the attempt count
      - backoff values `min(600, 30·2^(n-1))` within ±25%
      - non-retryable → `failed`; `last_error` truncated to 1000 characters and redacted
        (sentinel secrets)
      - `requeue(count_attempt=False)`
    - _Requirements: 6.1, 6.2, 6.3, 6.5, 6.6, 6.7_

  - [x] 2.2 Implement `Job` and `bots/transcription/jobs.py`
    - `Job` model plus migration, with the `one_active_job` partial unique constraint and the
      `(status, run_after)` index
    - `JobQueue` as in design §4; `transcription/redact.py` with `redact(text, secrets)`
    - Job handler registry: `register(kind, fn)`; the worker only claims registered kinds, so
      `transcribe_meeting` jobs queued before group 6 simply wait
    - Make 2.1 pass
    - _Requirements: 6.1, 6.2, 6.3, 6.5, 6.6, 6.7, 16.2_

  - [x] 2.3 Write property test for job claims
    - **Property 15: Exclusive job claim**
      - Seeded interleavings of enqueue/claim/fail/release across 2–4 simulated workers in
        threads on the test DB
    - **Validates: Requirements 6.2, 6.3**

  - [x] 2.4 Write failing tests, then implement the worker command
    - `bots/test_worker.py`:
      - settings problems → exit code 2 with each setting named and jobs left `queued`
      - unapplied migrations → waits, then exit code 3 after the timeout (patched clock)
      - concurrency limit respected
      - heartbeat thread stamps running jobs
      - SIGTERM → no new claims, running jobs requeued without an attempt, exit within 10 s
      - a handler exception is mapped to retryable or non-retryable
    - `transcription/config.py` (`TranscriptSettings`, `problems()`), `transcription/worker.py`,
      `management/commands/run_transcript_worker.py`
    - _Requirements: 6.4, 6.8, 6.9, 6.10, 16.4, 16.5_

  - [x] 2.5 Write failing sweeper tests
    - `bots/test_sweeper.py`:
      - Recording_Recovery closes a RECORDING row only when the bot has not been live for the
        grace time **and** the file mtime is older than 120 s; a growing file is left alone
      - duration comes from the data size
      - the bot without an end reason → FAILED/`lost_heartbeat`
      - conditional close: the bot closing after recovery changes 0 rows and logs a WARNING
      - stale occurrences are ended under the key lock
      - `fingerprint` is enqueued only for COMPLETED recordings whose mtime is ≥60 s old
      - `finish_check`:
        - live transcriber or open recording → done, no job
        - otherwise `transcribe_meeting` with the start delay
        - `post_process=false` → no job
        - unchanged recording set → no job
    - _Requirements: 5.2, 5.3, 5.4, 5.5, 5.7, 5.9, 5.11, 17.5_

  - [x] 2.6 Implement the sweeper, fingerprints and finish_check
    - `Recording` fields: `sha256`, `hashed_bytes`, `fingerprinted_at`, `integrity`, `usable`,
      `unusable_reason`, `audio_deleted_at` (+ migration)
    - `Recording.mark_finished` rewritten as a conditional update
    - `transcription/audio.py`: RIFF `data` offset, usable bytes, prefix SHA-256 streaming
    - `transcription/sweeper.py`; `finish_check` and `fingerprint` handlers
    - `FinalTranscript` model (fields from the design) + migration, needed for
      `recording_ids` comparison and the `skipped disabled_by_request` version; nothing else
      writes it yet
    - Make 2.5 pass
    - _Requirements: 4.3, 4.5, 4.7, 5.2, 5.3, 5.4, 5.5, 5.7, 5.9, 5.11, 13.1, 17.5_

  - [x] 2.7 Bot-side finish hook
    - Failing test first: `_enqueue_finish_check` runs as the last cleanup step on every exit
      path, one insert, and a DB error is logged and does not affect the earlier steps (extend
      the `test_cleanup_paths.py` grid)
    - Implement; run the parity and cleanup suites
    - _Requirements: 5.6, 5.10_

  - [x] 2.8 Compose worker service and entrypoint
    - `docker-entrypoint.sh`: honour `SKIP_MIGRATIONS` and `SKIP_COLLECTSTATIC`
    - `docker-compose.yml` `worker` service with the same image, `env_file`, `DATABASE_URL` and
      `recordings_data` at `/app/meet_bot/recordings`, skip flags, `depends_on`
    - README: running the worker locally and in Compose
    - _Requirements: 6.10_

  - [x] 2.9 Checkpoint: group 2 green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo: run a bot, `kill -9` it, start the worker → Recording recovered and fingerprinted,
      bot `lost_heartbeat`, one `transcribe_meeting` job queued and left waiting
    - Ask the user before continuing

- [x] 3. P23.3 Idle listeners, takeover and recording content
  - [x] 3.1 Write failing tests for the unified loop and takeover
    - `bots/test_takeover.py` with two `BotController`s and fake adapters on one test DB:
      - a listener records nothing and reads no captions
      - when no live transcriber exists for 60 s, the listener claims; only one of two
        listeners wins
      - the winner enables captions with `tick`, starts the activity recorder stub and a new
        Recording
      - the old transcriber's role becomes LISTENER at claim time; when it resumes, it demotes
        itself (flushes captions, closes its recording conditionally)
      - the speaking claim is unchanged
    - _Requirements: 2.2, 2.4, 2.5, 2.6, 2.7, 2.8_

  - [x] 3.2 Implement the unified meeting loop, claim and demotion
    - `_meeting_loop` per design §2.3; `claim_transcriber` under `lock_meeting_key`;
      `_promote` and `_demote`
    - `_prepare_capture` creates `meet_out_<id>` for every media bot when `RECORDING_ENABLED`
    - Setting `TRANSCRIBER_TAKEOVER_SECONDS` (≥ heartbeat timeout, checked)
    - Make 3.1 pass; run the parity, cleanup and LiveKit wiring suites
    - _Requirements: 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8_

  - [x] 3.3 Write property test for the single transcriber
    - **Property 4: One transcriber**
      - Seeded interleavings of joins, heartbeats, stalls (heartbeat paused), claims and
        demotions across 2–4 fake controllers; at every step at most one live TRANSCRIBER with
        an open Recording
    - **Validates: Requirements 2.5, 2.9**

  - [x] 3.4 Write failing tests, then implement RecordMix and the low-disk guard
    - `bots/test_record_mix.py` with FakePactl:
      - speaking transcriber → `rec_mix_<id>` sink plus two loopbacks; the recorder reads its
        monitor; `includes_bot_audio=true`
      - any `pactl` failure → partial modules unloaded, `meet_out_<id>.monitor` recorded,
        `false`
      - cleanup order: recorder → mix → capture sink, and zero modules left on every exit path
        (extend `test_cleanup_properties.py`)
    - Low disk: below `RECORDING_MIN_FREE_MB` → no Recording, `flags.recording_skipped=low_disk`,
      captions still saved
    - New Recordings store `host`
    - Implement `live/record_mix.py` and the controller changes
    - _Requirements: 4.1, 4.8, 4.9, 4.10, 4.11, 25.5_

  - [x] 3.5 Checkpoint: group 3 green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo: transcriber plus listener in a real Meet; `kill -9` the transcriber → within about
      60 s the listener records; then both Recordings exist on one occurrence
    - Ask the user before continuing

- [x] 4. P23.4 Live speaker activity and attendance
  - [x] 4.1 Write failing ActivityTracker tests
    - `bots/test_activity_tracker.py` (pure, fake times):
      - `caption_start` → `caption_update` at most every 500 ms → `caption_end` after 1.5 s
        unchanged, row gone, or speaker change
      - tile on/off only on change, ignoring states shorter than 300 ms (2 ticks)
      - presence: appear → row, 2 misses → `left_at` at the first missing read, reappear → new
        row; admission snapshot `joined_before_bot`; close → `left_at_estimated`
      - duplicate names in one read → flag
      - the bot itself excluded; other bots kept with `is_bot`
    - _Requirements: 3.1, 3.2, 3.3, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10_

  - [x] 4.2 Implement models, tracker and recorder
    - `SpeakerEvent` and `ParticipantPresence` models + migration
    - `bot_controller/activity_recorder.py`: tracker plus a writer thread (bounded queue of
      10 000, drop-oldest with one WARNING, `bulk_create` every 2 s, `close_old_connections`,
      `close()` with a 5 s join)
    - Participant rows via `get_or_create(meeting, uuid=name)`
    - Signal-unavailable flags after 60 s
    - Make 4.1 pass
    - _Requirements: 3.4, 3.11, 3.12, 3.13_

  - [x] 4.3 Wire capture into the bot
    - Failing tests first:
      - the transcriber loop calls `read_activity` every `ACTIVITY_TICK_SECONDS`, and captions
        still once per `poll_seconds`
      - existing caption parity tests unchanged
      - `_close_activity` runs after `_save_final_captions` and before `adapter.leave`
      - promotion and demotion start and stop the recorder
    - Adapter `read_activity()` (one `execute_script`, selectors from 0.1)
    - Settings `ACTIVITY_TICK_SECONDS` and `MEET_TILE_SIGNAL` (default from the spike result)
    - _Requirements: 3.1, 3.2, 3.12, 3.14_

  - [x] 4.4 Write property test for capture isolation
    - **Property 17: Capture failures are isolated**
      - Seeded grid: each of ActivityRecorder (each method), RecordMix, AloneDetector,
        `read_people`, `read_activity` raises at a random point → captions saved, Recording
        closed, all cleanup steps ran, zero PulseAudio modules left
    - **Validates: Requirements 3.12, 4.9, 4.11**

  - [x] 4.5 Checkpoint: group 4 green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo: a real Meet with two humans talking (one in Hindi) → Speaker_Events for both
      (caption and, if available, tile), presence rows with join/leave, unchanged `Utterance`
      rows
    - Ask the user before continuing

- [x] 5. P23.5 Speaker turns and units (no model calls)
  - [x] 5.1 Write failing audio and VAD tests
    - `bots/test_audio_vad.py` with synthetic WAVs generated in the test (tone bursts plus
      noise at known ms):
      - length from the data size with a wrong header count
      - `hashed_bytes` limit respected
      - short / missing / unreadable → unusable with a reason
      - `levels` frame count
      - VAD regions within ±30 ms of the truth
      - hangover, minimum length, merge gap
      - determinism (same input → same output)
      - a 4 h file is read in blocks (patched reader asserts the block size)
    - _Requirements: 4.3, 4.4, 7.4_

  - [x] 5.2 Implement `transcription/audio.py` (levels, clip) and `transcription/vad.py`
    - Make 5.1 pass
    - _Requirements: 4.3, 4.4, 7.4_

  - [x] 5.3 Write failing turn builder tests
    - `bots/test_turns.py`:
      - raw spans from events, and the legacy fallback from `Utterance`
      - caption beats tile for different participants
      - ownership for overlapping Recordings
      - start snap to the latest onset in the window (slow and fast speech fixtures)
      - end snap
      - no crossing into another participant's snapped turn
      - `raw` boundaries
      - split at ≥2 s silence; merge <1 s
      - overlapping flag
      - confidence table
      - `ambiguous_name` from `duplicate_names`
      - unattributed regions
      - no events and no captions → only unattributed regions and
        `speaker_timeline_available=false`
    - _Requirements: 7.1, 7.2, 7.3, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10, 7.11, 7.12, 7.13, 7.14, 8.12_

  - [x] 5.4 Implement `transcription/turns.py`
    - The 10 steps in the fixed order of design §5.3; make 5.3 pass
    - _Requirements: 7.1–7.14, 8.12_

  - [x] 5.5 Write property tests for turns
    - **Property 5: Turn invariants**
    - **Property 6: Bounded snapping**
    - **Property 7: No double coverage across recordings**
    - Seeded random events, regions and 1–3 overlapping Recordings
    - **Validates: Requirements 7.5, 7.6, 7.7, 7.12, 7.15, 7.16, 8.12**

  - [x] 5.6 Write failing tests, then implement the Unit_Planner
    - `bots/test_units.py`:
      - one unit per turn and per unattributed region
      - padding clipped at the recording edge and at a neighbour's non-overlapping turn
      - short unit merge within 3 s of the same participant
      - long unit split at the longest gap before the limit, else a hard cut, with part
        indexes
      - clip size under `TRANSCRIPT_MAX_UPLOAD_BYTES`
      - silent units
      - bot units skipped when `INCLUDE_BOT_SPEECH=false`
      - no unit crosses Recordings
      - all silent → `no_speech_audio`
      - stable `key`
    - `transcription/units.py`; settings `TRANSCRIPT_UNIT_*`, `TRANSCRIPT_SILENCE_DBFS`,
      `TRANSCRIPT_TURN_*`, `TRANSCRIPT_VAD_*`, `TRANSCRIPT_INCLUDE_BOT_SPEECH`, and the
      upload-size check
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9_

  - [x] 5.7 Write property test for unit partition
    - **Property 8: Unit partition**
    - **Validates: Requirements 8.2, 8.11**

  - [x] 5.8 `transcribe_file` command (offline part)
    - `transcribe_file <wav> [--events f.json | --captions f.json] [--fake] [--json]` prints
      Speech_Regions, Raw_Spans, Speaker_Turns and units; `--fake` uses the scripted provider
    - Test with a fixture WAV
    - _Requirements: 27.5_

  - [x] 5.9 Checkpoint: group 5 green and demoed
    - Run `check`, `test bots`
    - Demo: `transcribe_file` on a real P22 recording plus exported events → turns line up with
      the audio when spot-checked in an audio player; tune VAD/turn defaults and record the
      chosen values in `.env.example`
    - Ask the user before continuing

- [x] 6. P23.6 OpenAI transcription and final transcript
  - [x] 6.1 Write failing provider and client tests
    - `bots/test_llm_client.py` with a fake OpenAI transport (`httpx.MockTransport` passed to
      the SDK client):
      - request is multipart with `model`, `response_format=json`, `prompt`, `keywords`,
        `languages` (omitted when empty) and never `language`
      - SDK `max_retries=0`
      - statuses 408/409/429/5xx/timeout/connection retried up to 5 with full jitter (patched
        sleep); `retry-after` honoured, capped at 300 s
      - other 4xx not retried; 401/403 → auth error
      - semaphore limit
      - one log line per call with redaction (sentinel key)
      - cost from clip seconds
    - _Requirements: 9.1, 9.5, 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 16.2_

  - [x] 6.2 Implement providers and the LLMClient
    - Pin `openai==<latest>` in `requirements.txt` after confirming on PyPI
    - `providers/base.py`, `providers/openai_provider.py`, `providers/fake.py`, `client.py`
    - Settings `TRANSCRIPT_LLM_*`, `TRANSCRIPT_TEXT_*`, `TRANSCRIPT_AUDIO_PRICE_PER_MINUTE`
    - Make 6.1 pass
    - _Requirements: 9.9, 11.1–11.7, 16.1_

  - [x] 6.3 Write failing validation and keyword tests
    - `bots/test_validate.py`:
      - JSON with string `text` required
      - NFC normalization and control-character stripping; 10 000-character cap
      - empty text → `empty`
      - language mapping (one code / several / none / invalid)
      - each suspect rule (words per second, repeated n-gram, echo of prompt, previous text or
        keywords), retried without context, then `suspect`
      - keyword cleaning (newline, `<`, `>`, CR, over 100 characters, over 50 keywords)
    - _Requirements: 9.3, 9.4, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7_

  - [x] 6.4 Implement `transcription/validate.py` and the Unit_Transcriber
    - Prompt template `prompts/transcribe.txt`
    - Ordering: sequential per Recording when context is on, parallel otherwise
    - Reuse lookup
    - `UnitResult` model + migration
    - Cancel event and cost-cap checks between units
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 9.8, 11.8, 11.9_

  - [x] 6.5 Write property test for Unit_Result round trip
    - **Property 9: Unit_Result round trip**
    - **Validates: Requirements 10.11**

  - [x] 6.6 Write failing tests, then implement transliteration
    - `bots/test_transliterate.py` with the fake text provider:
      - only lines containing Devanagari are sent, in batches of 100
      - an id-set mismatch → one retry, then the originals kept and
        `script_normalized=false`
      - `text_original` stored
      - `devanagari` setting → untouched
      - empty `TRANSCRIPT_TEXT_MODEL` → skipped with `script_normalized=false`
    - `transcription/transliterate.py`, `prompts/transliterate.txt`
    - _Requirements: 10.8, 10.9, 10.10, 16.7_

  - [x] 6.7 Write failing tests, then implement line assembly
    - `bots/test_assemble.py`:
      - one line per ok/suspect result with unpadded times
      - turn attribution and flags; "Unknown speaker"
      - merge rule (same participant, not overlapping, gap < 1.5 s, span ≤ 60 s)
      - language merge → `mixed`
      - ordering
      - name snapshot
      - stats shares
    - `transcription/assemble.py`
    - _Requirements: 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.8_

  - [x] 6.8 Write property tests for assembly and stored lines
    - **Property 10: No loss, no mixing**
    - **Property 11: Stored line order**
    - **Validates: Requirements 12.9, 13.11**

  - [x] 6.9 Write failing pipeline tests
    - `bots/test_pipeline.py`, end to end on the test DB with the fake providers:
      - completed, partial (some failed units, ranges listed), failed (all failed /
        `no_recording` / `auth_failed` after the first 401 with no further calls), skipped
        (`recording_disabled`, `low_disk`, `never_admitted`, `no_speech_audio`,
        `disabled_by_request`)
      - integrity mismatch → that Recording skipped
      - requeue when a live transcriber reappears
      - FT + turns + lines in one transaction (a failure mid-save leaves nothing)
      - current-version rules (Req 13.7, 13.8)
      - languages by spoken time
      - audio cap and cost cap → partial
      - `.work/<job>` removed on success and failure
      - progress phases written
      - SIGTERM between units → requeued, and the stored results are reused on rerun
    - _Requirements: 4.6, 4.7, 5.8, 8.8, 8.10, 11.8, 11.9, 13.2–13.10, 21.1_

  - [x] 6.10 Implement `transcription/pipeline.py`, `SpeakerTurn` and `TranscriptLine`
    - Models + migration; register the `transcribe_meeting` handler; make 6.9 pass
    - _Requirements: 13.1–13.10, 21.1_

  - [x] 6.11 Reprocess and backfill
    - Failing tests first:
      - `reprocess_transcript` enqueues one job; an active job → reported, no duplicate
      - `reuse_unit_results` calls the provider only for missing units
      - `backfill_transcripts` with `--since/--meeting/--dry-run/--limit`
      - `timing_legacy` set for `timing_version=1`
    - Implement both commands
    - _Requirements: 14.1, 14.2, 14.3, 14.5, 14.6, 14.7_

  - [x] 6.12 Write property tests for reprocessing and secrets
    - **Property 12: Idempotent reprocessing**
    - **Property 16: No secret leaks**
      - Sentinel API key and webhook secret through every log, `last_error`, settings snapshot
        and job result path covered so far
    - **Validates: Requirements 14.4, 16.2**

  - [x] 6.13 Live check and docs
    - `TRANSCRIPT_LIVE_LLM_TESTS=1` test with a 20 s fixture WAV (skipped by default)
    - README: OpenAI setup, privacy note (audio leaves the host), cost estimate, choosing
      `TRANSCRIPT_TEXT_MODEL`
    - `.env.example` complete for groups 5–6
    - _Requirements: 16.1, 27.4_

  - [x] 6.14 Checkpoint: group 6 green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo: a real Hinglish meeting → worker produces a `completed` Final_Transcript; compare
      with the captions; record the quality notes and cost in `ALL_TASKS.md`
    - Ask the user before continuing

- [x] 7. P23.7 Transcript API, translations, webhooks, exports
  - [x] 7.1 Write failing API tests
    - `bots/test_transcript_api.py`:
      - auth matrix (anonymous 401/403, token ok, staff session ok, non-staff session 403,
        session POST without CSRF 403)
      - `occurrences` list by URL variant with `date/from/to` (Display_Time_Zone) and
        pagination
      - `final-transcript` (current, `version`, `lang`, 404 with status)
      - `best-transcript` (final vs captions, `final_expected`)
      - `processing` (jobs, progress, unit counts)
      - `reprocess` 202/409/`recording_in_progress`
      - line shape and `clock_origin`
      - `MeetingSerializer` and the caption endpoints unchanged
    - _Requirements: 14.2, 14.5, 18.1–18.8, 21.7_

  - [x] 7.2 Implement `bots/transcript_views.py` and routes
    - Per-view Token + Session authentication with the staff permission
    - _Requirements: 18.1–18.8_

  - [x] 7.3 Write failing tests, then implement translations
    - `bots/test_translate.py`:
      - auto-enqueue for `translate_to` and defaults after completed/partial
      - existing completed → returned with no call
      - invalid language → 400
      - missing text model → 503 and failed jobs
      - batches with an id check and one retry; partial results never stored
      - same-language lines copied
      - speaker and timing kept
    - `Translation` and `TranslationLine` models + migration, `transcription/translate.py`,
      `POST /translations/`
    - _Requirements: 15.1–15.9, 16.7_

  - [x] 7.4 Write failing tests, then implement webhooks
    - `bots/test_webhooks.py` with a fake resolver and transport:
      - https only
      - private, loopback, link-local, multicast, reserved, unspecified, IPv6 and IPv4-mapped
        addresses rejected at join and at delivery (DNS rebinding case: public at join, private
        at delivery)
      - allow-list
      - connects to the pinned IP with Host/SNI
      - no redirects; 10 s timeout
      - signature over `ts.body`; delivery id; body without transcript text
      - retries up to 5; a `WebhookDelivery` row per attempt
      - missing secret → join 400
    - `transcription/webhooks.py`, `WebhookDelivery` model + migration; events enqueued after a
      version or translation finishes
    - _Requirements: 23.1–23.6_

  - [x] 7.5 Write failing tests, then implement exports
    - `bots/test_exports.py`:
      - TXT/MD/SRT/JSON content and header fields
      - MD escaping
      - SRT timestamps
      - captions-draft fallback naming
      - file-name sanitizing
      - translation language
    - `transcription/exports.py`, the `export/` endpoint with `Content-Disposition: attachment`
    - _Requirements: 22.1, 22.2, 22.3, 22.4_

  - [x] 7.6 Write property tests for translations and exports
    - **Property 13: Translation alignment**
    - **Property 14: Export round trip**
    - **Validates: Requirements 15.9, 22.4, 22.5**

  - [x] 7.7 Join options complete
    - Failing tests first:
      - missing API key → join 201 with a `post_processing` warning
      - `callback_url` validated by 7.4
      - `post_process=false` → `skipped disabled_by_request`, manual reprocess allowed
      - all response URLs resolve
    - Implement; README API section updated (token-only posture of the new endpoints)
    - _Requirements: 17.3, 17.4, 17.5, 18.8_

  - [x] 7.8 Checkpoint: group 7 green
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo with curl: list today's occurrences of a link, fetch the best transcript, request a
      Hindi→English translation, receive a signed webhook on a local https test receiver in the
      allow-list
    - Ask the user before continuing

- [x] 8. P23.8 Dashboard
  - [x] 8.1 Write failing dashboard view tests
    - `bots/test_dashboard.py`:
      - anonymous → login redirect; non-staff → 403
      - logout is POST
      - home counts per range in Display_Time_Zone
      - status derivation order with fixtures for each status
      - a single-query budget for the list (`assertNumQueries`)
      - series page with a date filter
      - meeting page tabs, prev/next occurrence, flags shown
      - partials return `data-state`
      - every POST needs CSRF
      - transcript text is escaped (a `<script>` fixture)
    - _Requirements: 19.1–19.10, 21.2–21.6_

  - [x] 8.2 Implement dashboard views, queries and templates
    - `dashboard/queries.py` (annotations), views, URLs, templates, `|local_dt` and `|clock`
      filters, WhiteNoise static files
    - Make 8.1 pass
    - _Requirements: 19.1–19.11, 25.2, 25.4_

  - [x] 8.3 Join form
    - Failing tests first:
      - form calls `join_meeting`
      - only `https://meet.google.com/` accepted
      - 409 / 503 / 400 errors shown as messages
      - redirect says transcriber or idle listener
    - Implement
    - _Requirements: 20.1, 20.2, 20.3, 20.4_

  - [x] 8.4 Polling, live-to-final and audio seeking
    - `static/dashboard/app.js`:
      - `[data-poll]` regions, pause when the tab is hidden, back off after errors
      - live captions every 5 s
      - progress bar
      - swap to final with an `aria-live` announcement
      - "newer version available" notice
      - seek buttons
    - `RangeFileResponse` for Recording audio (206/416, single range) with tests
    - Session auth on `RecordingViewSet.audio`
    - _Requirements: 19.6, 19.8, 21.2, 21.3, 21.4, 21.5, 21.6_

  - [x] 8.5 Accessibility pass
    - Keyboard-only walkthrough of every page; visible focus; labels; status as text; check
      contrast of the palette to ≥4.5:1; 360 px layout
    - Record the results in `task.md`, noting that full WCAG validation needs manual testing
      with assistive technology
    - _Requirements: 19.12_

  - [x] 8.6 Checkpoint: group 8 green and demoed
    - Run `check`, `test bots`
    - Demo: join a meeting from the form → running row → page shows live captions →
      processing with progress → final transcript appears by itself; download TXT and SRT;
      series page shows #1 and #2 for the same day
    - Ask the user before continuing

- [x] 9. P23.9 Evidence pages and retention
  - [x] 9.1 Write failing evidence tests
    - `bots/test_evidence.py`:
      - roster stats (presence, talk time, turns, share, never spoke)
      - person page turns and linked lines
      - clip endpoint streams exactly turn ± 250 ms with a valid header, integrity checked
        first, 410 after deletion, only turns of that occurrence, auth matrix
      - turn check enqueue, reuse (same turn and model), 429 after the hourly limit,
        similarity and `differs` flag
      - evidence JSON content
      - stored evidence never updated (assert no UPDATE on those tables)
    - _Requirements: 24.1–24.10_

  - [x] 9.2 Implement evidence features
    - `TurnCheck` model + migration, `transcription/turn_check.py`, People tab and person page,
      clip streaming, API endpoints, keyboard-usable play buttons
    - _Requirements: 24.1–24.11_

  - [x] 9.3 Write failing tests, then implement retention
    - `bots/test_retention.py`:
      - deletes only past `AUDIO_RETENTION_DAYS`
      - keeps ACTIVE, active-job, `evidence_hold` and (keep-unprocessed) occurrences
      - rows kept
      - `audio_deleted_at` set conditionally
      - `.work` cleanup after 24 h for non-running jobs
      - `--dry-run` deletes nothing and lists everything
      - the sweeper runs it once per 24 h
      - the evidence-hold toggle is logged in `MeetingAuditLog`
    - `transcription/retention.py`, `purge_audio` command, Dashboard toggle
    - _Requirements: 26.1–26.7_

  - [x] 9.4 Final docs and backlog
    - README and AGENTS.md: final state of the feature, operator guide (worker, retention,
      evidence hold, costs)
    - `ALL_TASKS.md`: mark P23 items done with dates; add the out-of-scope items as future
      tasks
    - _Requirements: 16.1_

  - [x] 9.5 Checkpoint: whole feature green and demoed
    - Run `check`, `test bots`, `makemigrations --check`
    - Demo: People tab for a real meeting; play a turn; run a turn check; run `purge_audio
      --dry-run`
    - Report to the user

## Notes

- **Order of work:** each group depends on the ones before it. Task 0 must finish before 1.7 and
  4.3 (selectors).
- **No early transcription:** jobs of kinds without a registered handler stay `queued` (2.2), so
  `transcribe_meeting` jobs created from group 2 onward wait harmlessly until group 6.
- **Migrations:** the design lists 0009–0011 for the occurrence schema. Later groups add their
  own numbered migrations for the models they introduce (Job, Recording fields,
  FinalTranscript, SpeakerEvent/ParticipantPresence, UnitResult, SpeakerTurn/TranscriptLine,
  Translation, WebhookDelivery, TurnCheck).
- **One task in progress:** per `workflow.md`, each P23.x is expanded into `task.md` when it
  starts, and only one is in progress at a time.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["0.1", "1.1"] },
    { "id": 1, "tasks": ["1.2"] },
    { "id": 2, "tasks": ["1.3", "1.5"] },
    { "id": 3, "tasks": ["1.4", "1.6"] },
    { "id": 4, "tasks": ["1.7"] },
    { "id": 5, "tasks": ["1.8"] },
    { "id": 6, "tasks": ["1.9"] },
    { "id": 7, "tasks": ["2.1"] },
    { "id": 8, "tasks": ["2.2"] },
    { "id": 9, "tasks": ["2.3", "2.4", "2.5"] },
    { "id": 10, "tasks": ["2.6"] },
    { "id": 11, "tasks": ["2.7", "2.8"] },
    { "id": 12, "tasks": ["2.9"] },
    { "id": 13, "tasks": ["3.1"] },
    { "id": 14, "tasks": ["3.2"] },
    { "id": 15, "tasks": ["3.3", "3.4"] },
    { "id": 16, "tasks": ["3.5"] },
    { "id": 17, "tasks": ["4.1"] },
    { "id": 18, "tasks": ["4.2"] },
    { "id": 19, "tasks": ["4.3"] },
    { "id": 20, "tasks": ["4.4"] },
    { "id": 21, "tasks": ["4.5"] },
    { "id": 22, "tasks": ["5.1", "5.3"] },
    { "id": 23, "tasks": ["5.2", "5.4"] },
    { "id": 24, "tasks": ["5.5", "5.6"] },
    { "id": 25, "tasks": ["5.7", "5.8"] },
    { "id": 26, "tasks": ["5.9"] },
    { "id": 27, "tasks": ["6.1", "6.3", "6.7"] },
    { "id": 28, "tasks": ["6.2", "6.8"] },
    { "id": 29, "tasks": ["6.4", "6.6"] },
    { "id": 30, "tasks": ["6.5", "6.9"] },
    { "id": 31, "tasks": ["6.10"] },
    { "id": 32, "tasks": ["6.11"] },
    { "id": 33, "tasks": ["6.12", "6.13"] },
    { "id": 34, "tasks": ["6.14"] },
    { "id": 35, "tasks": ["7.1", "7.4", "7.5"] },
    { "id": 36, "tasks": ["7.2"] },
    { "id": 37, "tasks": ["7.3"] },
    { "id": 38, "tasks": ["7.6", "7.7"] },
    { "id": 39, "tasks": ["7.8"] },
    { "id": 40, "tasks": ["8.1"] },
    { "id": 41, "tasks": ["8.2"] },
    { "id": 42, "tasks": ["8.3", "8.4"] },
    { "id": 43, "tasks": ["8.5"] },
    { "id": 44, "tasks": ["8.6"] },
    { "id": 45, "tasks": ["9.1", "9.3"] },
    { "id": 46, "tasks": ["9.2"] },
    { "id": 47, "tasks": ["9.4"] },
    { "id": 48, "tasks": ["9.5"] }
  ]
}
```
