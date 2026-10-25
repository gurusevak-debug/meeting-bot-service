# Implementation Plan: livekit-only-voice

## Overview

Make the LiveKit bridge to the Cygnus agent the only voice path, keep caption-based transcript saving unchanged, and remove the caption → LLM → TTS code. Work is test-first and incremental: each group writes its failing tests, then the code, and leaves the suite green. Removals come late so nothing breaks while the new path is wired in.

Commands used throughout (run from the repo root):

```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py test bots
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
```

Property tests use stdlib `random.Random(seed)` with fixed seeds and `subTest` (no `hypothesis`, per the design). All tests use the fake `rtc`, fake `pactl`/`parec`/`pacat` and `httpx.MockTransport`; none touch the network or PulseAudio (Req 10.5).

## Tasks

- [x] 1. Bridge config and token source
  - [x] 1.1 Write failing tests for the voice config check
    - New `bots/test_voice_config.py`: `TOKEN_MODE=self` passes with valid URL/key/secret and fails per missing/blank/invalid setting; `TOKEN_MODE=cygnus` passes with `CYGNUS_API_URL`/`CYGNUS_API_KEY`/`VOICE_INTEGRATION_ID` and ignores `LIVEKIT_*`; unsupported or empty `TOKEN_MODE` returns only the `TOKEN_MODE` problem; unset `TOKEN_MODE` behaves as `self`; all problems returned in one list; empty list when valid; no setting value appears in any `ConfigProblem`
    - Exhaustive `reconnect_delay(n)` for n = 1..10 equals `min(2**(n-1), 30)`
    - Use `override_settings`
    - _Requirements: 4.2, 4.3, 4.4, 4.7, 4.9, 6.5, 10.2_

  - [x] 1.2 Implement the config changes
    - `bots/livekit_bridge/config.py`: `TOKEN_MODES`, `ConfigProblem`, new `BridgeConfig` fields (`token_mode`, `cygnus_api_url`, `cygnus_api_key`, `set_call_active`, secrets with `repr=False`), `problems()`, `secret_values()`, `voice_config_problems()`, pure `reconnect_delay()`
    - Keep `voice_mode()` for now (still imported by the controller); it is deleted in 9.3
    - `meet_bot/settings.py`: add `CYGNUS_API_URL` and `CYGNUS_API_KEY` (default `""`), update the `TOKEN_MODE` comment to `self | cygnus`
    - Make 1.1 pass; run `check` and `test bots`
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.7, 4.9, 1.3_

  - [x] 1.3 Write property test for the config check
    - **Property 8: Config check is exact**
    - Seeded combinations of the eight voice settings (empty / whitespace / valid) × modes (`self`, `cygnus`, unsupported)
    - **Validates: Requirements 4.2, 4.3, 4.4, 4.7, 4.9**

  - [x] 1.4 Write failing tests for the token sources
    - New `bots/test_token_source.py`
    - Self mode: room `meet-<id>`, identity `meetbot-<id>`, URL = `LIVEKIT_URL`, grants (join, publish, subscribe, publish-data) limited to the room, 3600 s TTL, metadata set only when `VOICE_INTEGRATION_ID` is non-blank
    - Cygnus mode with `httpx.MockTransport`: one POST to `/api/v1/chat/voice-assistant/livekit-web-token` with bearer header and JSON body; success returns fields unchanged; non-2xx → `http_status` with code; non-JSON and JSON non-object → `invalid_body`; each of `url`/`token`/`room`/`identity` missing or empty → `missing_field` naming it; `httpx.ReadTimeout` → `timeout`; `httpx.ConnectError` → `unreachable`
    - `human_agent` identity → `reserved_identity` in both modes
    - Two `fetch()` calls produce two mints / two requests (no caching)
    - Every error test asserts the `CYGNUS_API_KEY` value, token and body are absent from `str(error)`
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.6, 7.7, 10.3_

  - [x] 1.5 Implement `bots/livekit_bridge/token_source.py`
    - `LiveKitCredentials` (token `repr=False`), `TokenError(kind, status, detail)`, `TokenSource` protocol, `SelfMintedTokenSource` (wraps `tokens.mint_token`, maps its `ValueError` to `reserved_identity`), `CygnusTokenSource` (20 s `httpx.Timeout`, `transport` seam, digit IDs sent as int), `token_source_for(config, bot_object_id)`
    - No Django imports
    - Make 1.4 pass; run `check` and `test bots`
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.6, 7.7_

- [x] 2. Bridge state, backoff and track handling
  - [x] 2.1 Write failing bridge tests
    - Update `bots/test_livekit_bridge.py`: inject a counting fake token source; extend the fake `rtc` with `track_unsubscribed` and connect-attempt counting
    - Assert the `on_state` sequence: connecting → connected; disconnect → reconnecting → connecting; 6 consecutive failures → exactly one `gave_up` and one ERROR line with the attempt count; stop → `stopped`; `asyncio.run` crash → `stopped` with `crashed: <ExcType>`
    - `TokenError` counts as a failed attempt and its kind lands in `last_error`
    - A pending backoff wait is abandoned immediately on `stop()`; 60 s connected resets the failure count
    - Exactly one `meet-audio` track (48 kHz mono) per session, including after reconnect; capture only from `meet_out_<id>.monitor`
    - Non-excluded tracks from other participants played concurrently; excluded names (trimmed, case-sensitive) skipped with one log line; own identity ignored; unsubscribe stops that track's `pacat` within 2 s and leaves others playing
    - No agent within 30 s → one WARNING per session naming the room
    - `set_call_active`: self mode sets `sip.callStatus=active` once per session, failure → one WARNING, not counted; cygnus mode → no attempt, one WARNING per bridge instance
    - Failing `on_state` callback is logged and does not break the bridge
    - _Requirements: 5.4, 5.5, 5.6, 5.7, 5.11, 6.4, 6.5, 6.6, 6.7, 6.11, 6.12, 7.5, 7.8, 7.9_

  - [x] 2.2 Implement the bridge changes in `bots/livekit_bridge/bridge.py`
    - New constructor (`token_source`, `on_state`); `_session()` fetches credentials per attempt; per-session `room_name`/`identity`
    - `_emit(state, error)` redacts `secret_values()` + current token, truncates to 500 chars, calls `on_state` in `try/except`
    - Backoff via `reconnect_delay`; `set_call_active` only in self mode; `track_unsubscribed` handler cancelling tasks keyed by `publication.sid`
    - `stop(timeout=15.0)` logs a WARNING naming the bot if the thread is still alive
    - Make 2.1 pass; run `check` and `test bots`
    - _Requirements: 5.4, 5.5, 5.6, 5.7, 5.11, 6.4, 6.5, 6.6, 6.7, 6.10, 6.11, 6.12, 7.5, 7.8, 7.9_

  - [x] 2.3 Write property test for reconnect backoff
    - **Property 6: Reconnect backoff is bounded**
    - Seeded runs of fake-room failure/success scripts: at most 6 failing attempts per run, `gave_up` emitted exactly once, delays follow `min(2^(n−1), 30)`, a ≥ 60 s session resets the count
    - **Validates: Requirements 6.5, 6.6, 6.12**

- [x] 3. Voice status writer
  - [x] 3.1 Write failing voice status tests
    - New `bots/test_voice_status.py`
    - `VoiceStatusWriter` records each of `connecting`, `connected`, `reconnecting`, `gave_up`, `stopped`, `unavailable` with its `last_error` and `updated_at` in `Bot.settings["voice"]`, in publish order
    - `publish()` returns without touching the ORM (call it from a non-DB thread); DB failure → WARNING naming the bot and state, writer keeps running; `close()` drains the queue
    - `merge_bot_setting` from two threads keeps `live` and `talk` while writing `voice`
    - _Requirements: 6.8, 6.9, 6.13, 10.4_

  - [x] 3.2 Implement `bots/bot_controller/voice_status.py`
    - `_SETTINGS_LOCK`, `merge_bot_setting(bot_pk, key, value)`, `VoiceStatusWriter` (queue + daemon thread, `close_old_connections()` before each write, `last_state` attribute for the terminal check)
    - Make 3.1 pass; run `check` and `test bots`
    - _Requirements: 6.8, 6.13_

- [x] 4. One speaking bot per meeting
  - [x] 4.1 Write failing speaking-claim tests
    - New `bots/test_speaking_claim.py`
    - Speaking bot created with `last_heartbeat` set; second speaking request raises `SpeakingBotConflict` containing the existing `object_id`, creates no row and leaves the existing bot unchanged
    - Ended, failed, heartbeat-empty and heartbeat > 60 s speaking bots don't block; speaking bots in other URLs or non-ACTIVE meetings don't block; `can_speak=False` never conflicts
    - Role follows the transcriber rule only; a speaking bot can be a LISTENER
    - `_lock_meeting_url`: issues `pg_advisory_xact_lock` on Postgres (mock cursor), no-op on SQLite with `OPTIONS["transaction_mode"] == "IMMEDIATE"` set, `NotImplementedError` for other vendors
    - Threaded 2–10 concurrent creators test, skipped unless `connection.vendor == "postgresql"`
    - _Requirements: 3.1, 3.2, 3.5, 3.6, 3.7, 3.8, 10.2_

  - [x] 4.2 Implement the claim
    - `models.py`: `Meeting.live_bots()`, `live_speaking_bot()`, `has_active_transcriber()` rewritten on `live_bots()`
    - `bot_controller.py`: `SpeakingBotConflict`, `_lock_meeting_url`, new `elect_and_create_bot(..., can_speak)` inside `transaction.atomic`; keep an optional `system_prompt` kwarg for now so `views.join` still works (removed in 9.3)
    - `settings.py`: SQLite `OPTIONS["transaction_mode"] = "IMMEDIATE"`
    - Make 4.1 pass; run `check` and `test bots`
    - _Requirements: 3.1, 3.2, 3.5, 3.6, 3.7, 3.8_

  - [x] 4.3 Write property test for the speaking claim
    - **Property 1: At most one live speaking bot per meeting**
    - 200 seeded sequences of 1–15 create / end / heartbeat-expiry operations on one URL against the real ORM
    - **Validates: Requirements 3.1, 3.2, 3.5, 3.6, 3.8**

  - [x] 4.4 Write property test for role assignment
    - **Property 2: Role is independent of can_speak**
    - Seeded meeting states; compare the role picked for `can_speak=True` vs `False` (roll back between the two)
    - **Validates: Requirements 3.7**

- [x] 5. Join API and launch_bot
  - [x] 5.1 Write failing join API tests
    - Update `bots/test_join_api.py`
    - `can_speak=true` with bad config → 503 with `problems` list (`setting`, `reason`), no `Meeting`/`Bot` row, no spawn, existing rows unchanged, exactly one ERROR log
    - `can_speak=false` with bad config → 201 (check skipped)
    - Conflict → 409 with `speaking_bot`, no row, no spawn
    - `system_prompt` key present (string, `""`, `null`) → 400 with the Cygnus workflow message
    - Field validation 400s name each invalid field (missing/invalid URL, over-length, `max_seconds` bounds and type, non-bool `can_speak`)
    - Bot responses include `can_speak` and `voice`, exclude `system_prompt`; `voice` is `{}` for non-speaking bots and before the bridge starts; only `state`/`last_error`/`updated_at` copied
    - Unauthenticated request unchanged, no row, no spawn
    - _Requirements: 3.3, 4.5, 4.8, 4.10, 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.8, 10.2_

  - [x] 5.2 Implement serializer and view changes
    - `serializers.py`: `JoinRequestSerializer` (drop `system_prompt` field, reject the key in `validate`), `BotSerializer` with `voice` method field and without `system_prompt`
    - `views.py`: `BotViewSet.join` flow (validate → config check → elect → spawn), 503 and 409 bodies
    - Make 5.1 pass; run `check` and `test bots`
    - _Requirements: 3.3, 4.1, 4.5, 4.8, 4.10, 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.8_

  - [x] 5.3 Write failing launch_bot tests
    - New `bots/test_launch_bot.py` using `call_command` with a patched adapter factory
    - `--can-speak` creates `can_speak=True`; absent creates `False`
    - Bad config with `--can-speak` → `CommandError` listing `SETTING: reason`, no rows, adapter never constructed, one ERROR log
    - Conflict → `CommandError` containing the existing `object_id`, no new row, no browser
    - _Requirements: 3.4, 4.6, 4.10, 8.7, 10.2_

  - [x] 5.4 Implement `--can-speak` in `management/commands/launch_bot.py`
    - Config check, then `elect_and_create_bot`, mapping both failures to `CommandError` before any row or Chrome
    - Make 5.3 pass; run `check` and `test bots`
    - _Requirements: 3.4, 4.1, 4.6, 8.7_

  - [x] 5.5 Write property test for secret redaction
    - **Property 5: Secrets never leak**
    - Seeded random secret values for `LIVEKIT_API_SECRET`, `CYGNUS_API_KEY` and tokens, injected into config problems, token errors, bridge `_emit` errors, the 503/409/bot responses and captured logs (`assertLogs`); assert none of the values appear
    - **Validates: Requirements 4.7, 6.10, 7.4, 8.6**

- [x] 6. Adapter and controller rewrite
  - [x] 6.1 Write failing wiring and cleanup tests
    - Update `bots/test_livekit_wiring.py`: drop `CaptionsModeTests` and all `VOICE_MODE`/`STT_PROVIDER` overrides; speaking bot creates vmic and `meet_out_<id>` before `adapter.start()` and Chrome runs without `--mute-audio` with `PULSE_SINK`; non-speaking bot gets `--mute-audio`, no capture sink, no bridge; bridge started once after first `is_in_meeting()` True; lobby and never-admitted → zero token fetches and no `connecting`; sink creation failure or in-process config drift → `voice=unavailable` naming the sink/settings, no bridge, captions still saved; bridge start exception → ERROR, bot stays JOINED, captions saved; `enable_captions()` False → one ERROR naming the bot, no utterances, heartbeats continue
    - New `bots/test_cleanup_paths.py` with a `FakePactl` ledger: normal leave, never admitted, exception, `max_seconds` each end with zero modules for the bot; order is bridge stop → `meet_out` unload → vmic unload; unload failure → WARNING with module id and sink, remaining modules still unloaded, final state unchanged; captions flushed before ENDED/FAILED; final voice state terminal
    - Update `bots/test_talk_permission.py` and `bots/test_bot_controller.py`: replace `AIResponder` assertions with bridge-start assertions; Talk_In still writes to vmic during every bridge state
    - _Requirements: 1.5, 1.6, 2.1, 2.2, 2.5, 2.10, 2.11, 5.1, 5.2, 5.3, 5.8, 5.9, 5.10, 5.12, 6.1, 6.2, 6.3, 6.4, 6.9, 6.14, 10.4_

  - [x] 6.2 Simplify `GoogleMeetAdapter.start()`
    - Two branches only: `output_sink` → `PULSE_SINK`, unmuted; otherwise `--mute-audio`; remove the STT branch and the `django.conf.settings` import
    - _Requirements: 5.2, 5.3_

  - [x] 6.3 Rewrite `BotController`
    - New `run()`, `_cleanup()` (every step in its own `try/except`), `_on_admitted()`, `_prepare_voice()`, `_start_livekit_bridge()`, `_stop_livekit_bridge()`, `_remove_capture_sink()`, `_close_voice_status()`, `_transcribe()` without the STT branch
    - `_start_screen_stream` and `_start_audio_server` use `merge_bot_setting`
    - Remove the `AIResponder` usage, `voice_mode`, `_voice_mode`, `_livekit_mode()`, `_run_stt_loop()` and the `bots.stt` imports
    - Keep calling the existing `register_self_participant` in `_on_admitted` for now; 8.2 swaps it for `flag_bot_participant`
    - Make 6.1 pass; run `check` and `test bots`
    - _Requirements: 1.5, 1.6, 2.1, 2.2, 2.5, 2.10, 2.11, 5.1, 5.8, 5.9, 5.10, 5.12, 6.1, 6.2, 6.3, 6.4, 6.7, 6.9, 6.14_

  - [x] 6.4 Write property test for cleanup paths
    - **Property 4: Every exit path leaves no PulseAudio modules**
    - Parametrize exit paths (normal, never admitted, exception in join, exception in loop, `max_seconds`, bridge start failure, bridge gave up) × each cleanup step raising; assert zero ledger modules, final state ENDED/FAILED written after the flush
    - **Validates: Requirements 5.9, 5.10, 5.12, 2.5**

  - [x] 6.5 Write property test for credential fetches
    - **Property 7: One credential fetch per connect attempt, none before admission**
    - Seeded lobby/admission/disconnect scripts with a counting token source
    - **Validates: Requirements 6.2, 6.3, 7.6**

  - [x] 6.6 Write property test for Voice_Status bounds
    - **Property 9: Voice_Status stays bounded and ends terminal**
    - Seeded long error strings (0–5000 chars) through `_emit` → `last_error` ≤ 500; every exit path ends with `stopped`, `gave_up` or `unavailable`, including a bridge that doesn't stop in time
    - **Validates: Requirements 6.8, 6.14**

- [x] 7. Checkpoint - Ensure all tests pass
  - Run `check` and `test bots`. Ensure all tests pass, ask the user if questions arise.

- [x] 8. Bot participant flagging and flush robustness
  - [x] 8.1 Write failing transcript tests
    - New `bots/test_transcript_parity.py`
    - `flag_bot_participant` creates one participant (`uuid`=`full_name`=display name, `is_bot=True`) when none exists; flags existing rows matched by `full_name` or `uuid` without creating another; repeat calls leave the row count unchanged
    - `TranscriptStore.save_utterance` creates a new participant with `is_bot=True` when its name matches a speaking bot in the meeting (LISTENER speaking bot case)
    - Flush: one `_save` raising → ERROR naming the bot and `source_uuid`, remaining captions saved, saved rows unchanged, final state still written; during `process()` the failed entry is retried next poll
    - _Requirements: 2.6, 2.7, 2.8, 2.9_

  - [x] 8.2 Implement flagging and flush handling
    - `transcript_store.py`: `flag_bot_participant()`, `is_bot` lookup on participant creation
    - `closed_caption_manager.py`: per-entry `try/except` in `_save_ready` (no change to finalize/dedup rules)
    - `bot_controller.py`: `_on_admitted` calls `flag_bot_participant`; drop the `register_self_participant` import
    - Make 8.1 pass; run `check` and `test bots`
    - _Requirements: 1.2, 2.3, 2.6, 2.7, 2.8, 2.9_

  - [x] 8.3 Write property test for flagging idempotence
    - **Property 10: Bot participant flagging is idempotent**
    - Seeded pre-existing participant sets × k = 1..5 calls
    - **Validates: Requirements 2.7, 2.8**

  - [x] 8.4 Write property test for transcript parity
    - **Property 3: Speaking does not change the transcript**
    - Seeded caption event sequences with the fake clock, replayed through a speaking and a non-speaking Transcriber × fake bridge behaviours (not started, connected, reconnecting, gave_up, crashed); compare `source_uuid`, participant `uuid`, `text`, `is_final`, `source`, `timestamp_ms`, `duration_ms`
    - **Validates: Requirements 2.4**

- [x] 9. Remove the legacy voice path and add migration 0007
  - [x] 9.1 Write the failing migration test
    - New `bots/test_migration_0007.py` (`TransactionTestCase` + `MigrationExecutor`): migrate to 0006, insert `Meeting`/`Bot`/`Participant`/`Utterance` rows with non-null removed fields, migrate to 0007, assert row counts, primary keys and kept values unchanged
    - _Requirements: 1.7, 1.8, 1.9_

  - [x] 9.2 Write the failing removal guard test
    - New `bots/test_removals.py`: `bots.ai`, `bots.tts`, `bots.stt`, `bots.bot_controller.ai_responder`, `bots.bot_controller.turn_taking` are not importable; no `.py` under `meet_bot/` references them or `AIResponder`; `settings.py` defines none of the Req 1.3 settings; `requirements.txt` has every line pinned with `==` and contains `livekit==1.1.14`, `livekit-api==1.2.0`, `numpy==2.2.6`, and no `google-genai`
    - _Requirements: 1.1, 1.3, 1.4, 1.10, 2.10_

  - [x] 9.3 Delete the legacy code and settings
    - Delete `bots/ai/`, `bots/tts/`, `bots/stt/`, `bots/bot_controller/ai_responder.py`, `bots/bot_controller/turn_taking.py` and the tests `test_ai_provider`, `test_ai_responder`, `test_tts_provider`, `test_tts_fallback`, `test_turn_taking`, `test_system_prompt`, `test_cygnus`, `test_stt`
    - Remove `voice_mode()` and the `VOICE_MODE_*` constants from `config.py`; drop the `system_prompt` kwarg from `elect_and_create_bot`
    - Remove the settings listed in the design's removal inventory from `settings.py`
    - `requirements.txt`: remove `google-genai`; grep remaining imports to confirm no other package became unused and none still needed is dropped
    - Make 9.2 pass; run `check` and `test bots`
    - _Requirements: 1.1, 1.3, 1.4, 1.10, 2.10_

  - [x] 9.4 Drop the model fields and generate migration 0007
    - `models.py`: remove `Meeting.active_responder_turn`, `Meeting.active_responder`, `Meeting.opening_done`, `Bot.system_prompt`; update `admin.py` if it lists them
    - `venv/bin/python meet_bot/manage.py makemigrations bots --name remove_voice_loop_fields`; confirm it depends on 0006 and has four `RemoveField` ops
    - `git diff --stat -- meet_bot/bots/migrations/000[1-6]*` shows no changes; `makemigrations --check --dry-run` reports nothing
    - Make 9.1 pass; run `check` and `test bots`
    - _Requirements: 1.7, 1.8, 1.9_

- [x] 10. Checkpoint - Ensure all tests pass
  - Run `check`, `makemigrations --check --dry-run` and `test bots`. Ensure all tests pass, ask the user if questions arise.

- [x] 11. Documentation and configuration
  - [x] 11.1 Rewrite `.env.example`
    - Remove the P13/P14/P19/P20 and Cygnus HTTP provider sections and every Req 1.3 key
    - One `# ---- LiveKit voice (Cygnus agent) ----` section with `TOKEN_MODE` (`self` | `cygnus`), `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `CYGNUS_API_URL`, `CYGNUS_API_KEY`, `VOICE_INTEGRATION_ID`, `LIVEKIT_EXCLUDED_TRACKS`, `LIVEKIT_PLAYBACK_LATENCY_MS`, `LIVEKIT_SET_CALL_ACTIVE`, each marked with the mode(s) that need it; placeholders only
    - Move the smoke-test comment block to `scripts/livekit_smoketest/README.md`
    - _Requirements: 1.3, 10.8, 10.9_

  - [x] 11.2 Update README
    - Replace the AI/TTS sections with "Speaking through the Cygnus LiveKit agent" (audio diagram, token modes, Voice_Status, 409/503)
    - Add "Cygnus agent limits (out of scope for this repo)" with the six entries (a)–(f), each with the observable effect and "change only in the Cygnus agent or its deployment"; the 30 s entry explains `LIVEKIT_SET_CALL_ACTIVE` works only in self mode
    - Reconnect note (new session, new greeting, new helpdesk run, no memory, at most 5 extra greetings per retry run); Talk_In is heard by the meeting, not the agent
    - Manual end-to-end checklist from the design, each step with action and pass/fail result
    - Remove every mention of `VOICE_MODE`, the `captions` mode and `AIResponder`
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 10.7, 10.8_

  - [x] 11.3 Update AGENTS.md
    - Replace "Voice modes (VOICE_MODE)" with "Voice (LiveKit only)" linking to the README limits section and `docs/livekit-integration/cygnus-livekit-entrypoint.md`
    - Project tree: drop `ai/`, `tts/`, `stt/`; add `token_source.py` and `voice_status.py`
    - _Requirements: 9.6, 10.8_

  - [x] 11.4 Update planning and integration docs
    - `ALL_TASKS.md`: add P21 (LiveKit-only voice) in Phase D linking to `.kiro/specs/livekit-only-voice/`; mark P13, P14, P15, P16, P18, P19 superseded by P21; P17 note on the new `can_speak` meaning; P20 stays `[ ]` with "rebuild on `meet_out_<id>`"
    - `MEETBOT-LIVEKIT-INTEGRATION.md`: superseded notice as the first content, naming `docs/livekit-integration/` and `.kiro/specs/livekit-only-voice/`
    - `docs/livekit-integration/meetbot-audio-pipeline.md`: status banner; file list uses `token_source.py` and `pulse.py`
    - _Requirements: 10.10, 10.11_

  - [x] 11.5 Write doc guard tests
    - Extend `bots/test_removals.py`: `README.md`, `AGENTS.md`, `.env.example` contain no `VOICE_MODE`, `AIResponder` or Req 1.3 keys; `.env.example` has exactly one LiveKit voice section with the ten keys; `MEETBOT-LIVEKIT-INTEGRATION.md` starts with the superseded notice
    - _Requirements: 10.8, 10.9, 10.11_

- [x] 12. Final verification
  - [x] 12.1 Run the full verification suite
    - With live-browser/real-meeting flags unset: `venv/bin/python meet_bot/manage.py check`, `venv/bin/python meet_bot/manage.py makemigrations --check --dry-run`, `venv/bin/python meet_bot/manage.py test bots`; all exit 0 with zero failures and errors; fix anything red
    - Confirm the suite used the throwaway test DB and made no network or PulseAudio calls
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5_

  - [x] 12.2 Verify the Docker image
    - `docker compose build --no-cache app`, then `docker compose run --rm app python3 -c "import livekit.rtc, livekit.api"` and `pip freeze` showing `livekit==1.1.14`, `livekit-api==1.2.0`, `numpy==2.2.6`; both exit 0
    - If Docker isn't available on the host, report that and leave the task open
    - _Requirements: 10.6_

- [~] 13. Manual end-to-end checkpoint
  - Ensure all tests pass, ask the user if questions arise.
  - Ask the user to run the README manual end-to-end checklist against a real Google Meet with the Cygnus backend and worker on the same LiveKit project, and report each step's pass/fail. Fix any failures before closing (Req 10.7).

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP. Example tests required by Req 10.2–10.4 are not marked optional.
- Open decision before 1.5/2.2 (design Risk 1): self mode reuses room `meet-<id>` on reconnect, which may not trigger a new Cygnus dispatch. Changing to a per-session room `meet-<id>-s<n>` would alter Req 7.1, so confirm with the user first.
- `voice_mode()`, the `system_prompt` kwarg and `register_self_participant` stay temporarily so every step leaves a working, green tree; they go in 6.3, 8.2 and 9.3.
- Per the project workflow, mirror the task in progress into `task.md` and add the P21 entry to `ALL_TASKS.md` when work starts.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.4", "3.1", "4.1"] },
    { "id": 1, "tasks": ["1.2", "3.2"] },
    { "id": 2, "tasks": ["1.3", "1.5", "4.2", "2.1"] },
    { "id": 3, "tasks": ["2.2", "4.3", "4.4", "5.1", "5.3"] },
    { "id": 4, "tasks": ["2.3", "5.2", "5.4", "6.1"] },
    { "id": 5, "tasks": ["5.5", "6.2", "6.3"] },
    { "id": 6, "tasks": ["6.4", "6.5", "6.6", "8.1"] },
    { "id": 7, "tasks": ["8.2"] },
    { "id": 8, "tasks": ["8.3", "8.4", "9.1", "9.2"] },
    { "id": 9, "tasks": ["9.3"] },
    { "id": 10, "tasks": ["9.4"] },
    { "id": 11, "tasks": ["11.1", "11.2", "11.3", "11.4"] },
    { "id": 12, "tasks": ["11.5"] },
    { "id": 13, "tasks": ["12.1"] },
    { "id": 14, "tasks": ["12.2"] }
  ]
}
```
