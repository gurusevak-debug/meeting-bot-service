# AGENTS.md — Orientation for contributors & AI agents

Read this first. It tells you what the project is, where everything lives, how to run it, and
how work is organized so you can be productive without breaking direction.

## What this project is
**Meet Bot** is a service that sends a bot into a **Google Meet**, records the meeting's
**closed-caption transcript** into a database, lets you **watch the bot's screen live** in a
browser, and lets you **talk into the meeting** from your mic. It can be driven by a CLI command
or an HTTP API. Google Meet only; transcript comes from Meet's own captions (a speech-to-text
fallback is an open backlog item, P20 in `ALL_TASKS.md`). A `can_speak` bot can also let the
Cygnus voice agent speak in the meeting over LiveKit.

## Read these, in this order
1. `AGENTS.md` (this file) — orientation.
2. `.kiro/steering/*` — always-on rules (auto-loaded by the Kiro agent):
   - `workflow.md` — **how we pick and complete tasks** (the process — follow it).
   - `project-architecture.md` — architecture rules, project phase, module boundaries.
   - `coding-standards.md` — Python/Django conventions.
   - `testing-workflow.md` — testing & git rules.
3. `REQUIREMENT.md` — the **prototype** spec (Tasks 1–10). Done; still-true design/history.
4. `ALL_TASKS.md` — the **production backlog**. What to build next. Pick tasks from here.
5. `task.md` — the **current task**, broken into small subtasks with statuses.
6. `.kiro/skills/*/SKILL.md` — deep, load-on-demand how-tos (adapter, transcript pipeline,
   live view/audio, Django foundation).

## The working loop (summary; full version in `.kiro/steering/workflow.md`)
Pick the next `[ ]` task in `ALL_TASKS.md` (respect its dependencies) → expand it into `task.md`
as small *What / Why / Do this / You should see* subtasks → implement test-first → run
`manage.py check` + `manage.py test bots` + the demo → mark subtasks done, then mark the task
`[x]` in `ALL_TASKS.md`. **One task at a time. No scope creep.**

## Project structure
```
meet-bot/
  REQUIREMENT.md         # prototype spec (Tasks 1–10, done)
  ALL_TASKS.md           # production backlog (pick tasks here)
  task.md                # the current task's subtasks
  AGENTS.md              # this file
  requirements.txt
  .env / .env.example    # config (added in production task P1)
  Dockerfile / docker-entrypoint.sh / docker-compose.yml   # deploy (Task 10 / P2, P5)
  .kiro/steering/*       # always-on rules
  .kiro/skills/*         # load-on-demand how-tos
  meet_bot/              # Django project
    manage.py
    meet_bot/            # settings, urls
    bots/                # the one app
      models.py          # Meeting, Bot, Participant, Utterance
      serializers.py views.py urls.py admin.py apps.py
      tests.py test_*.py # tests (run with: manage.py test bots)
      bot_controller/    # orchestration (no Selenium leaks here)
        bot_controller.py      # runs one bot; role election; state machine
        caption_tracker.py     # raw caption text -> finalized caption events
        closed_caption_manager.py  # debounce/finalize captions
        transcript_store.py    # save captions -> Participant/Utterance
        voice_status.py        # Voice_Status writer -> Bot.settings["voice"] (off the bridge thread)
      recordings.py      # meeting audio paths: meet code key, RECORDINGS_DIR layout, path guard
      checks.py          # manage.py check: setting ranges, DISPLAY_TIME_ZONE, languages
      services/          # occurrences.py (key lock, stale/reopen, numbering), join.py (join_meeting)
      google_meet/       # all Selenium/Chrome/DOM code
        google_meet_adapter.py
        slow_join.py quiet_page.py human_input.py chromedriver_patch.py  # the guest join
      live/              # live view + talk
        screen_streamer.py     # x11vnc + websockify (noVNC)
        audio_inject.py        # PulseAudio virtual mic + audio websocket
        meeting_recorder.py    # parec meet_out_<id>.monitor -> WAV (transcriber only)
      livekit_bridge/    # the only voice path: speak via the Cygnus LiveKit agent
        bridge.py              # LiveKitBridge (asyncio daemon thread, reconnect, meters)
        config.py              # BridgeConfig from settings + validation (Django)
        token_source.py        # TOKEN_MODE self (mint locally) | cygnus (Cygnus token endpoint)
        tokens.py pulse.py levels.py  # Django-free helpers (JWT mint, PulseAudio, meters)
      management/commands/
        launch_bot.py    # CLI: create + run a bot (blocking)
        run_bot.py       # run an EXISTING bot (used by the join API)
```

## Key concepts
- **A Meeting is one occurrence.** A `Meeting` row is one sitting of a Meet link, not the link.
  Rows are grouped by `meeting_key` (the Meet code, so URL variants match) and numbered by
  `occurrence_date` (in `DISPLAY_TIME_ZONE`, fixed at creation) and `occurrence_index` (1..N per
  key and date). At most one occurrence per key is ACTIVE (DB constraint). Every join (API,
  `launch_bot`) goes through `bots/services/join.py::join_meeting` under a per-key lock, which
  joins the ACTIVE occurrence, or first ends it if stale (no live bot for
  `TRANSCRIPT_STALE_MEETING_SECONDS`; dead bots get `lost_heartbeat`), reopens the latest one if
  it ended within `MEETING_REJOIN_GRACE_SECONDS` and all its bots ended abnormally (`error`,
  `connection_lost`, `lost_heartbeat`; audit-logged), or creates the next one. Rules live in
  `bots/services/occurrences.py`; tests: `test_occurrences*.py`, `test_migration_0010.py`.
- **The Meeting owns the transcript.** `Participant` and `Utterance` hang off `Meeting`, so all
  bots in one occurrence share one transcript.
- **One transcriber per occurrence.** Inside `join_meeting`, the first *live* bot of the
  occurrence becomes the `TRANSCRIBER` (enables captions, records); the rest are `LISTENER`s.
  Liveness = a recent heartbeat, so a killed bot doesn't block a new transcriber.
  (`elect_and_create_bot` is a thin wrapper kept for old callers.) Both roles run one
  `_meeting_loop`: a listener that sees no live transcriber for `TRANSCRIBER_TAKEOVER_SECONDS`
  calls `claim_transcriber` (under the key lock; one winner) and promotes itself; a stalled
  transcriber that finds itself LISTENER in the DB demotes itself (flush, stop recording).
  Tests: `test_takeover.py`.
- **Bots record why they left.** `Bot.end_reason`: `never_admitted`, `meeting_ended`,
  `connection_lost`, `alone`, `max_duration`, `stopped`, `error`, `lost_heartbeat`, written in
  `_finish` after the caption flush. Exit needs two failed `is_in_meeting()` reads 1 s apart;
  exit pages are classified by `exit_kind()` (Chrome runs with `--lang=en-US`). A bot leaves
  with `alone` when no human is in the call (`bot_controller/alone.py`,
  `LEAVE_WHEN_ALONE_*`). New settings get a range check in `bots/checks.py`.
- **One OS process per bot.** Each bot has its own Xvfb screen, Chrome, PulseAudio virtual mic,
  and `DISPLAY`. Never run two bots in one process. On Wayland hosts, Chrome/x11vnc are forced
  onto Xvfb (Wayland env scrubbed).
- **Meeting audio recording (P22).** Only the transcriber records, so a meeting gets one
  recording per transcriber session. Chrome plays into `meet_out_<id>` for every bot when
  `RECORDING_ENABLED` (listeners too, so a promoted listener can record), `MeetingRecorder` writes `RECORDINGS_DIR/<meet-code>/<meeting>/<start>_<bot>.wav`
  once admitted, and a `Recording` row tracks it. The recorder stops before the capture sink
  is removed. Recording errors never break caption saving. The API is token-only:
  `/api/recordings/?meeting_url=…`. Tests: `test_recordings.py`.
- **Live activity capture (P23.4).** The current transcriber also records *evidence* of who
  spoke and who was there: `bot_controller/activity_tracker.py` (pure: caption blocks, tile
  debounce, presence diffing) plus `bot_controller/activity_recorder.py` (bounded queue +
  writer thread -> `SpeakerEvent` / `ParticipantPresence`, `Meeting.flags` for
  `duplicate_names` and `<signal>_unavailable`). The caption rows the loop already reads feed
  both the transcript and the capture; tiles come from `adapter.read_activity()` every
  `ACTIVITY_TICK_SECONDS` (`MEET_TILE_SIGNAL=false` switches that off); the people list is
  read once per cadence and serves both attendance and leave-when-alone. Invariant: capture
  failures never touch the transcript, the recording or cleanup - tests
  `test_activity_tracker.py`, `test_activity_recorder.py`, `test_activity_wiring.py` and the
  property test `test_capture_isolation_properties.py` (Property 17).
- **Slow, quiet guest join (TASK-003).** Guest only, no Google profile (decided 2026-12-22).
  `google_meet/slow_join.py` runs one attempt (about 1 min, `MEETBOT_JOIN_PACE`) with the real
  X11 mouse and keyboard (`human_input.py`), reading the page ONLY through DevTools DOM commands
  (`quiet_page.py`). Before the bot is admitted, never run a script or a Selenium element search
  in the Meet page; use `QuietPage`. Retries (`MEETBOT_JOIN_ATTEMPTS`) each run in a fresh
  browser. The admission wait re-joins when Google refuses the bot or sends it home, and never
  after a person says no. Outcomes go to `Bot.settings["join"]` (API field `join`).
  `chromedriver_patch.py` removes the driver's `cdc_` marker at start. Tests:
  `test_quiet_page.py`, `test_slow_join.py`, `test_join_outcome.py`, `test_chromedriver_patch.py`.
- **Non-blocking joins.** The API creates the bot row then spawns `run_bot` as a detached
  process; the request returns immediately with status/transcript/live/talk URLs.

- **Post-meeting transcripts (P23.5-P23.7).** The worker (never a bot) turns a Recording into
  a versioned `FinalTranscript`: `transcription/audio.py` (WAV by data size, 10 ms level
  frames, clips) -> `vad.py` (energy VAD -> Speech_Regions) -> `turns.py` (Raw_Spans from
  `SpeakerEvent`s, else legacy `Utterance`s; `MeetingClock` + ownership so overlapping
  Recordings are never transcribed twice; boundaries snapped onto real speech) -> `units.py`
  (one clip per turn, padded, split under the upload limit) -> `transcribe.py` + `client.py`
  + `providers/` (OpenAI, or the scripted fake; retries, concurrency, cost) ->
  `validate.py` (JSON, NFC, language, suspect rules) -> `transliterate.py` (Devanagari ->
  Hinglish) -> `assemble.py` (lines, merges, stats) -> `pipeline.py` (one transaction per
  version). `translate.py`, `webhooks.py` and `exports.py` hang off a finished version.
  Commands: `transcribe_file` (offline, no key), `reprocess_transcript`,
  `backfill_transcripts`, `purge_audio`. Tests: `test_audio_vad.py`, `test_turns.py`,
  `test_units.py`, `test_llm_client.py`, `test_validate.py`, `test_assemble.py`,
  `test_pipeline.py`, `test_translate.py`, `test_webhooks.py`, `test_exports.py`, plus the
  property tests `test_turn_properties.py` and the ones in `test_validate.py`/`test_assemble.py`.
- **Transcript API and Dashboard (P23.7, P23.8).** `transcript_views.py` and `evidence.py`
  add the token-or-staff-session endpoints (`/api/occurrences/`, `final-transcript`,
  `best-transcript`, `processing`, `reprocess`, `translations`, `export`, `people`,
  `evidence`, turn `clip` and `check`); `bots/dashboard/` renders the staff pages from the
  same services. `bots/ranges.py` answers byte ranges so `<audio>` can seek.
  Tests: `test_transcript_api.py`, `test_dashboard.py`, `test_evidence.py`.
- **Evidence and retention (P23.9).** `SpeakerEvent`, `ParticipantPresence`, `SpeakerTurn`,
  `TranscriptLine`, `TurnCheck` are append-only; `transcription/retention.py` (sweeper every
  24 h, or `purge_audio`) deletes only the WAV files and marks `Recording.audio_deleted_at`,
  keeping every row. `evidence_hold` (default `AUDIO_EVIDENCE_HOLD_DEFAULT`) blocks deletion
  and every toggle is written to `MeetingAuditLog`. Tests: `test_retention.py`,
  `test_evidence.py`.

## Voice (LiveKit only)
- There is one voice path. A `can_speak` bot bridges the meeting to the Cygnus LiveKit agent via
  `LiveKitBridge`; there is no in-repo LLM/TTS. Bots without `can_speak` are transcript-only.
- Audio: Chrome plays meeting audio into a per-bot null sink `meet_out_<id>`, created before
  Chrome starts. The bridge publishes that sink's monitor to room `meet-<id>` and plays agent
  tracks into `vmic_<id>`. The bridge starts once the bot is admitted to the meeting and is the
  first thing stopped in cleanup (before the transcript flush and the PulseAudio modules).
- One speaking bot per active meeting: a second `can_speak` join is rejected (API 409, CLI
  error, both naming the existing bot's `object_id`). No row is created, no process started.
- Voice config is checked up front for `can_speak` requests: problems give API 503 (or a
  `CommandError` from `launch_bot --can-speak`) listing setting names and reasons, before any
  row or process is created.
- `TOKEN_MODE`: `self` (default; mint locally with `LIVEKIT_API_KEY`/`LIVEKIT_API_SECRET`) or
  `cygnus` (Cygnus token endpoint with `CYGNUS_API_KEY` + `VOICE_INTEGRATION_ID`; no LiveKit
  secret on the bot host). Fresh credentials per connect/reconnect attempt.
- Voice_Status (bridge state + last error reason) lives in `Bot.settings["voice"]`, written by
  `bot_controller/voice_status.py` and returned by the bot API.
- Invariant: nothing in the bridge may break caption saving. Errors after start are logged and
  recorded in Voice_Status (up to 5 reconnects); the transcript keeps going.
- Never log or return `LIVEKIT_API_SECRET`, `CYGNUS_API_KEY` or tokens.
- Cygnus is a fixed black box. Before changing the bridge read the README
  [Cygnus agent limits (out of scope for this repo)](README.md#cygnus-agent-limits-out-of-scope-for-this-repo)
  and `docs/livekit-integration/cygnus-livekit-entrypoint.md` (source for those limits).
- Tests: `test_livekit_bridge.py` (fake rtc + fake subprocesses), `test_livekit_wiring.py`,
  `test_cleanup_paths.py`, `test_token_source.py`, `test_voice_status.py`, plus the property
  tests `test_*_properties.py` (voice config, speaking claim, cleanup, reconnect backoff,
  secret redaction, transcript parity, voice status, ...).

## How to run
```bash
# setup
python3 -m venv venv && venv/bin/pip install -r requirements.txt
# checks & tests
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py test bots
# run the API
venv/bin/python meet_bot/manage.py runserver 127.0.0.1:8000
# start a bot (CLI)
venv/bin/python meet_bot/manage.py launch_bot --url "<meet-url>" --name "Bot" --max-seconds 300
# start a bot (API)
curl -X POST http://127.0.0.1:8000/api/bots/join/ -H "Content-Type: application/json" \
  -d '{"meeting_url":"<meet-url>","name":"Bot","max_seconds":300}'
```
System tools needed for live view/talk: Xvfb, Chrome, x11vnc, websockify/noVNC, PulseAudio.
The reference project (READ-ONLY, do not modify) lives at
`/home/auriga/side_projects/attendee/attendee`.

## Current status
Prototype (REQUIREMENT.md Tasks 1–10) is complete and working on a single machine. Active work
is the production backlog in `ALL_TASKS.md`, targeting single-server deployment first and
multi-server later.
