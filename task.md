# task.md — P21: LiveKit-only voice (Cygnus agent)

Working file for `ALL_TASKS.md` **P21**. The full plan lives in the spec:
`.kiro/specs/livekit-only-voice/` (`requirements.md`, `design.md`, `tasks.md`). Each subtask
below is one task group from the spec's `tasks.md`. The detailed *What / Do this / You should
see* steps, the requirement links and the property tests are listed there, so they are not
copied here.

Goal: a `can_speak` bot bridges the meeting audio to the Cygnus LiveKit agent and plays the
agent's replies into the meeting. The caption → LLM → TTS loop is removed. Caption transcript
saving is unchanged. One speaking bot per meeting.

Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.

Verify from the repo root:
```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
venv/bin/python meet_bot/manage.py test bots
```

## Subtasks (spec task groups)
- [x] 1. Bridge config and token source: `config.py` (`voice_config_problems`,
  `reconnect_delay`) and `token_source.py` (`TOKEN_MODE=self|cygnus`).
- [x] 2. Bridge state, backoff and track handling in `bridge.py`: `on_state`, bounded
  reconnect, one `meet-audio` track, excluded tracks, unsubscribe handling.
- [x] 3. Voice status writer: `bot_controller/voice_status.py` writes `Bot.settings["voice"]`.
- [x] 4. One speaking bot per meeting: `elect_and_create_bot(..., can_speak)` with a URL lock,
  and `SpeakingBotConflict`.
- [x] 5. Join API and `launch_bot --can-speak`: 503 on bad config, 409 on conflict,
  `system_prompt` rejected, and `voice` in responses.
- [x] 6. Adapter and controller rewrite: `meet_out_<id>` capture sink, bridge starts after
  admission, and cleanup on every exit path.
- [x] 7. Checkpoint: all tests pass.
- [x] 8. Bot participant flagging (`flag_bot_participant`) and per-entry flush robustness.
- [x] 9. Remove the legacy voice path (`bots/ai`, `bots/tts`, `bots/stt`, `AIResponder`,
  `turn_taking`) and add migration 0007.
- [x] 10. Checkpoint: `check`, `makemigrations --check` and `test bots` are green.
- [~] 11. Documentation and configuration: `.env.example` (11.1), README (11.2), AGENTS.md
  (11.3), the planning and integration docs `ALL_TASKS.md`, `MEETBOT-LIVEKIT-INTEGRATION.md`,
  `docs/livekit-integration/meetbot-audio-pipeline.md` and this file (11.4), and doc guard
  tests (11.5).
- [ ] 12. Final verification: full suite (12.1), and the Docker image build plus
  `import livekit.rtc, livekit.api` and pinned versions (12.2).
- [ ] 13. Manual end-to-end checkpoint: the README checklist against a real Google Meet with
  the Cygnus backend and worker. The user runs it and reports pass/fail for each step.

## Close-out
When 11–13 are done, mark P21 `[x]` in `ALL_TASKS.md` with a one-line note (what shipped + date).

---

# P22 — Meeting audio recording (user-requested, runs alongside P21's open doc steps)

Goal: the transcriber bot records the meeting audio to a WAV file, findable by meeting URL.
Full scope and acceptance criteria: `ALL_TASKS.md` P22.

- [x] 1. Settings `RECORDING_ENABLED`, `RECORDINGS_DIR`, `RECORDING_SAMPLE_RATE`;
  `.env.example` section; `.gitignore` the recordings folder; Docker volume.
- [x] 2. Storage helpers `bots/recordings.py`: `meeting_storage_key(url)` (meet code, or a
  slug + hash fallback), `recording_relative_path(...)`, `resolve_recording_path(...)`
  (refuses paths outside `RECORDINGS_DIR`). Tests: `test_recordings.py`.
- [x] 3. `Recording` model + migration 0008 + admin.
- [x] 4. `bots/live/meeting_recorder.py`: `MeetingRecorder` (parec → `wave`, header kept
  valid after every chunk). Tests with a fake `parec`.
- [x] 5. `BotController`: capture sink for transcribers, start recording on admission, stop
  before the sink is removed, never break captions. Tests in `test_recordings.py`.
- [x] 6. API: `RecordingViewSet` (token auth) + `meetings/<id>/recordings/`. Tests.
- [x] 7. Docs: README (config + API rows), AGENTS.md.
- [x] 8. Verify: `check`, `makemigrations --check --dry-run`, `test bots`.
- [ ] 9. Manual: join a real Meet with one bot, talk for ~30 s, leave. Then
  `GET /api/recordings/?meeting_url=<url>` (token) shows one `completed` row, and its
  `audio_url` downloads a WAV that plays the meeting audio. User runs this and reports back.
