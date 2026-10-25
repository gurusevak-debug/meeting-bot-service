# Requirements Document

## Introduction

Meet Bot currently has two voice paths. The default `captions` path turns finalized captions into an LLM prompt (Gemini or the Cygnus HTTP workflow), sends the reply to a TTS provider, and plays the WAV into the bot's virtual microphone. The `livekit` path (uncommitted, in `meet_bot/bots/livekit_bridge/`) bridges the bot's raw meeting audio into a LiveKit room. The Cygnus voice worker is auto-dispatched into that room and does STT, turn detection, the workflow call and TTS itself.

This feature makes the LiveKit bridge the only voice path. The caption → LLM → TTS path and everything that exists only to support it are removed. Caption collection stays, with one job: saving the meeting transcript to the database.

Correction to the original mental model: audio does not go to port 8000. Port 8000 is the Cygnus Django backend (token endpoint and workflow invoke-service). Audio goes into a LiveKit room on the same LiveKit project the Cygnus worker is registered with. The worker joins the room automatically and runs STT → workflow → TTS (see `docs/livekit-integration/cygnus-livekit-entrypoint.md`).

### Decisions taken in this document (review these first)

1. `Bot.can_speak` is kept and now means "this bot bridges the meeting to the Cygnus agent".
2. At most one bot per active meeting may bridge. A second speaking bot for the same meeting is rejected at creation time (Requirement 3).
3. A speaking bot requested while the voice configuration is invalid is rejected before any process starts (API returns 503, CLI exits non-zero). Failures that happen after the bot has started never stop transcript saving (Requirements 4 and 6).
4. The bot supports both token modes: `self` (mint locally with `LIVEKIT_API_KEY`/`LIVEKIT_API_SECRET`) and `cygnus` (Cygnus token endpoint with `CYGNUS_API_KEY` + `VOICE_INTEGRATION_ID`, no LiveKit secret on the bot host).
5. The human talk-in websocket (browser mic → `vmic_<id>`) is kept unchanged.
6. The non-functional STT fallback (`bots/stt/`, P20) is removed from the bot's runtime path. P20 stays in the backlog and has to be rebuilt on the new capture sink.
7. Cygnus `lk.transcription` text streams are logged only and are not stored. Meet captions stay the single transcript source.
8. DB fields used only by the removed path are dropped through a new migration: `Meeting.active_responder_turn`, `Meeting.active_responder`, `Meeting.opening_done`, `Bot.system_prompt`. Applied migrations are not edited.

## Glossary

- **Meet_Bot**: This Django project (`meet_bot/`, app `bots`) as a whole.
- **Bot_Controller**: `bots/bot_controller/bot_controller.py::BotController`. It runs one bot process from start to finish.
- **Bot_Election**: The `elect_and_create_bot` function. It creates a `Bot` row with its role inside one database transaction.
- **Join_API**: `POST /api/bots/join/` (`BotViewSet.join`) together with `JoinRequestSerializer`.
- **Launch_Command**: The `launch_bot` management command.
- **Google_Meet_Adapter**: `bots/google_meet/google_meet_adapter.py::GoogleMeetAdapter`. It owns Chrome, Xvfb and the Meet DOM.
- **Transcript_Pipeline**: `GoogleMeetAdapter.enable_captions`/`read_captions` → `CaptionTracker` → `ClosedCaptionManager` → `TranscriptStore` → `Participant`/`Utterance` rows, run only by the Transcriber.
- **Transcriber**: The bot with role `TRANSCRIBER` for an active meeting.
- **Speaking_Bot**: A bot with `can_speak=True`.
- **Live_Bot**: A bot in state READY, JOINING or JOINED whose `last_heartbeat` is within `Bot.HEARTBEAT_TIMEOUT_SECONDS` (60 s).
- **LiveKit_Bridge**: `bots/livekit_bridge/bridge.py::LiveKitBridge`. It publishes meeting audio to a LiveKit room and plays agent audio into the bot's virtual mic.
- **Bridge_Config**: `bots/livekit_bridge/config.py::BridgeConfig` plus its validation (`problems()`).
- **Voice_Config_Check**: The validation of Bridge_Config that runs before a Speaking_Bot is created.
- **Token_Source**: The component that produces `{url, token, room, identity}` for the bridge, either by minting locally (`TOKEN_MODE=self`) or by calling the Cygnus token endpoint (`TOKEN_MODE=cygnus`).
- **Cygnus_Agent**: The external Cygnus LiveKit worker (`chat/demo/voice_assistant/live_kit_agent.py` in the Cygnus repo). It is outside this repo and its behavior is fixed.
- **Capture_Sink**: The per-bot PulseAudio null sink `meet_out_<bot.object_id>` that Chrome plays meeting audio into.
- **Virtual_Mic**: The per-bot null sink `vmic_<bot.object_id>` and its remap source `vmic_<bot.object_id>_mic`, which Chrome uses as its microphone.
- **Talk_In**: The human browser-mic websocket path (`TalkConsumer` → `AudioInjector`) that writes into the Virtual_Mic.
- **Legacy_Voice_Path**: The code being removed: `bots/ai/`, `bots/tts/`, `bots/bot_controller/ai_responder.py` (except the self-participant flagging), `bots/bot_controller/turn_taking.py`, the `VOICE_MODE` switch, the P18 proactive opening, the P15 responder election, and their settings and tests.
- **Voice_Status**: The `settings["voice"]` entry on a `Bot` row, readable through the bot API. It holds the bridge state and the last error reason.
- **Excluded_Tracks**: Agent track names that are not played into the meeting (`LIVEKIT_EXCLUDED_TRACKS`, default `hold-music,thinking-filler`).

## Requirements

### Requirement 1: Remove the caption → LLM → TTS voice path

**User Story:** As the maintainer, I want the old AI reply and TTS code removed, so that there is exactly one way the bot speaks and no dead provider code to maintain.

#### Acceptance Criteria

1. THE Meet_Bot SHALL contain none of these Legacy_Voice_Path modules: the `bots/ai/` package, the `bots/tts/` package, `bots/bot_controller/turn_taking.py`, `bots/bot_controller/ai_responder.py` and the `AIResponder` class. No remaining Python module under `meet_bot/` SHALL import or reference any of them.
2. THE Meet_Bot SHALL keep the self-participant flagging that `ai_responder.py` used to perform (Requirement 2.7) in a module that stays, so that deleting `AIResponder` removes no transcript behavior.
3. THE Meet_Bot settings module and `.env.example` SHALL contain no entry and no read of `VOICE_MODE`, `AI_RESPONSE_PROVIDER`, any variable prefixed `GEMINI_`, any variable prefixed `OPENAI_`, any Deepgram TTS variable, `TTS_PROVIDER`, `TTS_FALLBACK_PROVIDERS`, `TURN_SILENCE_SECONDS`, `CYGNUS_BASE_URL`, `CYGNUS_WORKFLOW`, `CYGNUS_AUTH_TOKEN`, `CYGNUS_COOKIE` or `CYGNUS_MOBILE_NUMBER`. The LiveKit and token-mode settings used by Requirements 4 and 7 (including `CYGNUS_API_URL` and `CYGNUS_API_KEY`) SHALL stay.
4. THE Meet_Bot SHALL contain none of the test modules `test_ai_provider`, `test_ai_responder`, `test_tts_provider`, `test_tts_fallback`, `test_turn_taking`, `test_system_prompt` and `test_cygnus`. No remaining test SHALL import a removed module.
5. WHEN the Bot_Controller runs a Speaking_Bot, THE Bot_Controller SHALL start the LiveKit_Bridge as the only producer of bot speech, and SHALL generate no reply text, call no LLM or TTS provider and play no generated audio file into the Virtual_Mic. Human audio from Talk_In is not bot speech and stays allowed.
6. WHEN the Bot_Controller runs a bot with `can_speak=False`, THE Bot_Controller SHALL start no LiveKit_Bridge and produce no bot speech.
7. THE Meet_Bot SHALL provide exactly one new migration, numbered 0007 and depending on 0006, that removes `Meeting.active_responder_turn`, `Meeting.active_responder`, `Meeting.opening_done` and `Bot.system_prompt`. Migrations 0001–0006 SHALL stay byte-for-byte unchanged, and after the migration `manage.py makemigrations --check` SHALL report no pending changes.
8. WHEN the migrations are applied to a database at migration 0006 that already contains `Meeting`, `Bot`, `Participant` and `Utterance` rows, THE Meet_Bot SHALL keep every row: the row count per model, every primary key and every value in a field that was not removed SHALL be identical before and after.
9. IF a removed field holds a non-null value in an existing row when the migration is applied, THEN THE Meet_Bot SHALL drop only that column value, keep the row, and finish the migration without error.
10. THE Meet_Bot `requirements.txt` SHALL list no package that is imported only by the removed modules in criterion 1, SHALL keep every package that a remaining module imports, and SHALL pin exactly `livekit==1.1.14`, `livekit-api==1.2.0` and `numpy==2.2.6`, with every entry pinned using `==`.

### Requirement 2: Keep transcript collection unchanged

**User Story:** As a meeting owner, I want captions saved to the database exactly as today, so that removing the AI path does not cost me the transcript.

#### Acceptance Criteria

1. WHILE a Transcriber is in the meeting (from the first time `is_in_meeting()` returns True until it returns False or `max_seconds` elapses), THE Transcript_Pipeline SHALL enable captions once, read caption rows on every poll cycle, refresh the bot's `last_heartbeat` on every poll cycle, and save each finalized caption as one `Utterance` of that meeting with `source=closed_caption`, linked to the `Participant` of that meeting whose `uuid` equals the caption's speaker device id.
2. THE Transcript_Pipeline SHALL run only in the Transcriber; a bot with any role other than `TRANSCRIBER` (including `LISTENER` and any future role) SHALL enable no captions and SHALL save no `Utterance` rows, whatever its `can_speak` value.
3. THE Transcript_Pipeline SHALL keep the finalize and dedup rules of `CaptionTracker` and `ClosedCaptionManager` as they are at the start of this feature: a caption row is final when its text has stayed the same for 3 s, or when the row disappears from the screen, or at the final flush; a caption whose text is a prefix of the speaker's newer caption is not saved as a separate row; a finalized caption with empty or whitespace-only text is not saved; and saving a caption whose `source_uuid` (`<device_id>-<caption_id>`) already exists SHALL update that `Utterance` instead of creating a second row.
4. FOR ALL caption event sequences replayed with the same clock, the `Utterance` rows saved by a Speaking_Bot Transcriber SHALL equal the rows saved for the same sequence by a Transcriber with `can_speak=False`, compared on `source_uuid`, participant `uuid`, `text`, `is_final`, `source`, `timestamp_ms` and `duration_ms`, whatever the LiveKit_Bridge state (not started, connected, reconnecting, gave_up or crashed).
5. WHEN a bot leaves the meeting by any path (meeting ended, removed by host, `max_seconds` elapsed, never admitted, or an exception), THE Bot_Controller SHALL force-finish every live caption, save every pending finalized caption, and only then write the final state ENDED or FAILED to the `Bot` row.
6. IF saving one caption fails during the final flush, THEN THE Bot_Controller SHALL log an error naming the bot and the caption's `source_uuid`, continue saving the remaining pending captions, and still write the final state ENDED or FAILED to the `Bot` row; already-saved `Utterance` rows SHALL stay unchanged.
7. WHEN a Speaking_Bot is admitted to the meeting (the first time `is_in_meeting()` returns True), THE Bot_Controller SHALL set `is_bot=True` on every `Participant` of that meeting whose `full_name` equals the bot's display name, and SHALL create one `Participant` with `uuid` and `full_name` equal to the display name and `is_bot=True` if no such participant exists, so that the agent's voice captioned by Meet under the bot's name is flagged as a bot in the transcript.
8. WHERE a `Participant` whose `full_name` or `uuid` equals the bot's display name already exists in the meeting before the bot joins, THE Bot_Controller SHALL set `is_bot=True` on that existing row and SHALL create no additional `Participant` for the display name; a second admission of the same bot SHALL leave the number of `Participant` rows unchanged.
9. WHILE a Speaking_Bot is in the meeting, IF the Transcript_Pipeline saves a caption whose speaker name equals the bot's display name, THEN THE Transcript_Pipeline SHALL store that caption's `Participant` with `is_bot=True`.
10. THE Bot_Controller SHALL contain no STT fallback loop and SHALL import nothing from `bots/stt/` at runtime.
11. IF enabling captions fails for a Transcriber, THEN THE Bot_Controller SHALL log one ERROR line that names the bot's `object_id`, save no `Utterance` rows for that run, keep refreshing `last_heartbeat` on every poll cycle, and keep the bot in the meeting until one of the leave paths in criterion 5 occurs.

### Requirement 3: Exactly one bridge per meeting

**User Story:** As a meeting participant, I want at most one Cygnus agent speaking in a meeting, so that two agents never answer at once.

#### Acceptance Criteria

1. WHEN the Bot_Election is asked to create a Speaking_Bot for a meeting URL whose `ACTIVE` `Meeting` has no Live_Bot with `can_speak=True`, THE Bot_Election SHALL create exactly one `Bot` row with `can_speak=True` and a `last_heartbeat` set to the creation time, so that the new bot counts as a Live_Bot immediately. Live_Bots with `can_speak=True` in other meetings (different meeting URL, or a `Meeting` not in state `ACTIVE`) SHALL not block creation.
2. IF the Bot_Election is asked to create a Speaking_Bot for a meeting URL whose `ACTIVE` `Meeting` already has a Live_Bot with `can_speak=True`, THEN THE Bot_Election SHALL create no `Bot` row, SHALL leave the existing speaking bot's state, role, `can_speak` and `last_heartbeat` unchanged, and SHALL raise a conflict error whose message contains the existing speaking bot's `object_id`.
3. IF the Join_API receives the conflict error from the Bot_Election, THEN THE Join_API SHALL return HTTP 409 with a response message that contains the existing speaking bot's `object_id`, SHALL create no `Bot` row, and SHALL start no `run_bot` process.
4. IF the Launch_Command receives the conflict error from the Bot_Election, THEN THE Launch_Command SHALL print an error message containing the existing speaking bot's `object_id`, SHALL start no browser and create no `Bot` row, and SHALL exit with a non-zero status.
5. FOR ALL interleavings of 2 to 10 concurrent Speaking_Bot creation requests for the same meeting URL, THE Bot_Election SHALL complete exactly one request with a created Speaking_Bot (when no Live_Bot with `can_speak=True` existed beforehand) and SHALL fail every other request with the conflict error, leaving at most one Live_Bot with `can_speak=True` in that meeting.
6. WHEN the existing Speaking_Bot stops being a Live_Bot (its state is ENDED or FAILED, its `last_heartbeat` is empty, or its `last_heartbeat` is more than `Bot.HEARTBEAT_TIMEOUT_SECONDS` (60 s) before the request time), THE Bot_Election SHALL create a new Speaking_Bot for that meeting on the next request without raising the conflict error.
7. THE Bot_Election SHALL assign the role by the existing Transcriber rule only (`TRANSCRIBER` if the meeting has no Live_Bot with role `TRANSCRIBER`, otherwise `LISTENER`), so that for the same meeting state a request with `can_speak=True` and a request with `can_speak=False` receive the same role, and a Speaking_Bot can be either role.
8. WHEN the Bot_Election is asked to create a bot with `can_speak=False`, THE Bot_Election SHALL create the bot without raising the conflict error, regardless of how many Live_Bots with `can_speak=True` the meeting has.

### Requirement 4: Fail fast on invalid voice configuration

**User Story:** As an operator, I want a speaking-bot request to fail with a clear message when LiveKit is not configured, so that I don't get a silent bot in the meeting.

#### Acceptance Criteria

1. WHEN a Speaking_Bot is requested (a Join_API request with `can_speak=true` that has passed request-body validation, or a Launch_Command run with `--can-speak`), THE Voice_Config_Check SHALL validate Bridge_Config built from the settings in effect at that request, before the Bot_Election runs and before any `Meeting` or `Bot` row is created.
2. WHILE `TOKEN_MODE=self`, THE Voice_Config_Check SHALL require a `LIVEKIT_URL` with scheme `ws`, `wss`, `http` or `https` and a non-empty host, a `LIVEKIT_API_KEY` that is non-empty after trimming whitespace, and a `LIVEKIT_API_SECRET` that is non-empty after trimming whitespace, and SHALL accept an empty `VOICE_INTEGRATION_ID`, `CYGNUS_API_URL` and `CYGNUS_API_KEY`.
3. WHILE `TOKEN_MODE=cygnus`, THE Voice_Config_Check SHALL require a `CYGNUS_API_URL` with scheme `http` or `https` and a non-empty host, a `CYGNUS_API_KEY` that is non-empty after trimming whitespace, and a `VOICE_INTEGRATION_ID` that is non-empty after trimming whitespace, and SHALL accept an empty `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`.
4. IF `TOKEN_MODE`, after trimming whitespace and lowercasing, is a value other than `self` or `cygnus` (including an empty string), THEN THE Voice_Config_Check SHALL report `TOKEN_MODE` as the only problem and skip the mode-specific checks; WHERE `TOKEN_MODE` is not set at all, THE Voice_Config_Check SHALL treat it as `self`.
5. IF the Voice_Config_Check finds one or more problems for a Join_API request, THEN THE Join_API SHALL return HTTP 503 with a response body listing every problem setting name with its reason, create no `Meeting` or `Bot` row, start no bot process, and leave all existing `Meeting` and `Bot` rows unchanged.
6. IF the Voice_Config_Check finds one or more problems for a Launch_Command run, THEN THE Launch_Command SHALL print every problem setting name with its reason to stderr and exit with a non-zero status, without creating a `Meeting` or `Bot` row and without launching Chrome.
7. THE Voice_Config_Check SHALL report setting names and reasons only, and SHALL exclude the values of `LIVEKIT_API_SECRET`, `CYGNUS_API_KEY` and any token from every API response, printed message and log line.
8. WHEN a bot with `can_speak=False` is requested through the Join_API or the Launch_Command, THE Join_API and THE Launch_Command SHALL create the bot without running the Voice_Config_Check, including when Bridge_Config has problems.
9. THE Voice_Config_Check SHALL report all problems found for the selected token mode in one result (not only the first), and SHALL return an empty result when no problems are found.
10. IF the Voice_Config_Check finds one or more problems, THEN THE Join_API or THE Launch_Command SHALL write exactly one ERROR log line per rejected request that names the problem settings.

### Requirement 5: Audio routing between Meet and the Cygnus agent

**User Story:** As a meeting participant, I want the Cygnus agent to hear the meeting and be heard in it, so that I can talk to the agent through Google Meet.

#### Acceptance Criteria

1. WHEN a Speaking_Bot process starts, THE Bot_Controller SHALL create the Capture_Sink (`meet_out_<bot.object_id>`) and the Virtual_Mic (`vmic_<bot.object_id>` and `vmic_<bot.object_id>_mic`) before Chrome launches, so that both appear in `pactl list short sinks` / `sources` before the Chrome process exists.
2. WHEN the Google_Meet_Adapter launches Chrome for a Speaking_Bot, THE Google_Meet_Adapter SHALL launch Chrome without `--mute-audio`, with the Capture_Sink as its audio output and the Virtual_Mic remap source as its microphone, so that every Chrome playback stream (sink-input) is attached to the Capture_Sink and none is attached to any other sink.
3. WHEN the Google_Meet_Adapter launches Chrome for a bot with `can_speak=False`, THE Google_Meet_Adapter SHALL launch Chrome with `--mute-audio`, and THE Bot_Controller SHALL create no Capture_Sink and start no LiveKit_Bridge for that bot.
4. WHEN the LiveKit_Bridge connects to the room (including after each reconnect), THE LiveKit_Bridge SHALL publish the Capture_Sink monitor as exactly one 48 kHz, mono, 16-bit audio track named `meet-audio`, so that at no time does the bot's participant have more than one published audio track.
5. WHEN an audio track is subscribed from any room participant other than the bot's own identity and the track name is not in Excluded_Tracks, THE LiveKit_Bridge SHALL play that track into the Virtual_Mic; IF several such tracks are subscribed at the same time, THEN THE LiveKit_Bridge SHALL play all of them into the Virtual_Mic concurrently.
6. WHEN an audio track whose name exactly matches (case-sensitive, after trimming surrounding whitespace from each comma-separated `LIVEKIT_EXCLUDED_TRACKS` entry) an entry in Excluded_Tracks is subscribed, THE LiveKit_Bridge SHALL write none of that track's audio into the Virtual_Mic and SHALL log one line containing the skipped track name.
7. THE LiveKit_Bridge SHALL capture only from the Capture_Sink monitor (`meet_out_<bot.object_id>.monitor`) and SHALL never capture from the Virtual_Mic sink monitor or the Virtual_Mic remap source, so that the agent does not hear its own voice.
8. WHILE a Speaking_Bot runs, THE Talk_In path SHALL keep writing human browser-mic audio into the same Virtual_Mic regardless of the LiveKit_Bridge state (connecting, connected, reconnecting, gave_up, stopped), so that when Talk_In audio and agent audio arrive at the same time both are audible in the meeting.
9. WHEN a Speaking_Bot ends, THE Bot_Controller SHALL first stop the LiveKit_Bridge (waiting up to the 15 s stop limit of Requirement 6.7), and only after that SHALL unload the Capture_Sink and then the Virtual_Mic modules.
10. FOR ALL bot exit paths (normal leave, never admitted, exception, `max_seconds` elapsed, LiveKit_Bridge gave up or failed to start), THE Bot_Controller SHALL, before the bot process exits, leave no PulseAudio module loaded whose arguments reference `meet_out_<bot.object_id>` or `vmic_<bot.object_id>`, as shown by `pactl list short modules`.
11. WHEN an audio track that the LiveKit_Bridge is playing into the Virtual_Mic is unsubscribed or its participant leaves the room, THE LiveKit_Bridge SHALL stop writing that track's audio into the Virtual_Mic within 2 s and SHALL keep playing the other subscribed tracks.
12. IF unloading the Capture_Sink or the Virtual_Mic module fails, THEN THE Bot_Controller SHALL log a warning that names the module id and sink name, SHALL still attempt to unload the remaining modules for that bot, and SHALL not change the bot's final state (ENDED or FAILED) because of the unload failure.

### Requirement 6: Bridge lifecycle and failure isolation

**User Story:** As a meeting owner, I want voice problems to stay contained, so that a LiveKit or Cygnus outage never stops the transcript.

#### Acceptance Criteria

1. WHEN a Speaking_Bot is admitted to the meeting (the first time `is_in_meeting()` returns True), THE Bot_Controller SHALL start the LiveKit_Bridge exactly once for that bot process, and SHALL not start the bridge again on later `is_in_meeting()` results.
2. WHILE a Speaking_Bot waits in the lobby, THE Bot_Controller SHALL keep the LiveKit_Bridge stopped and SHALL make no Token_Source request and no LiveKit room connection attempt.
3. IF a Speaking_Bot is not admitted before `max_seconds` (measured from the start of the join attempt) elapses, THEN THE Bot_Controller SHALL end the bot with zero Token_Source requests, zero LiveKit room connection attempts, and Voice_Status left without a `connecting` or `connected` state.
4. IF the LiveKit_Bridge raises an error or its thread exits unexpectedly, THEN THE Bot_Controller SHALL log one ERROR line naming the bot's `object_id` and the error type, SHALL keep the bot in its current state (JOINED), and SHALL continue saving finalized captions as `Utterance` rows with no caption event lost or delayed by more than the 3 s finalize rule.
5. IF the LiveKit room disconnects or a connection attempt fails (including a Token_Source error or no connection within 30 s), THEN THE LiveKit_Bridge SHALL retry after a delay of min(1 s × 2^(n−1), 30 s) for attempt n, for at most 5 consecutive attempts (delays 1, 2, 4, 8, 16 s), and SHALL abandon a pending retry delay immediately when the Bot_Controller stops it.
6. IF the LiveKit_Bridge fails a 6th consecutive time after 5 reconnect attempts, THEN THE LiveKit_Bridge SHALL stop all further connection attempts, log exactly one ERROR line naming the bot and the attempt count, and set its state to `gave_up`, while the bot stays in the meeting and the Transcript_Pipeline keeps saving captions.
7. WHEN the Bot_Controller stops the LiveKit_Bridge, THE LiveKit_Bridge SHALL disconnect from the room and terminate its `parec` and `pacat` child processes within 15 s; IF the bridge has not finished within 15 s, THEN THE LiveKit_Bridge SHALL log a warning naming the bot and THE Bot_Controller SHALL continue its shutdown and PulseAudio cleanup without waiting further.
8. WHEN the LiveKit_Bridge changes state (`connecting`, `connected`, `reconnecting`, `gave_up`, `stopped`), THE Bot_Controller SHALL write the new state and the last error reason (empty when no error has occurred, at most 500 characters) to Voice_Status within 2 s of the change.
9. IF the Capture_Sink or the Virtual_Mic cannot be created for a Speaking_Bot, THEN THE Bot_Controller SHALL write state `unavailable` with a reason naming the sink that failed to Voice_Status, SHALL not start the LiveKit_Bridge, and SHALL run the bot transcript-only.
10. THE LiveKit_Bridge and THE Bot_Controller SHALL exclude the values of `LIVEKIT_API_SECRET`, `CYGNUS_API_KEY` and LiveKit tokens from all log lines, error reasons and Voice_Status contents.
11. IF no agent participant joins the room within 30 s of a successful connection, THEN THE LiveKit_Bridge SHALL log exactly one warning per session that names the room and suggests checking that the Cygnus_Agent runs on the same LiveKit project, and SHALL stay connected.
12. WHEN a session has stayed continuously connected for 60 s, THE LiveKit_Bridge SHALL reset its consecutive reconnect attempt count to zero, whether or not an earlier disconnect occurred.
13. IF writing Voice_Status to the `Bot` row fails, THEN THE Bot_Controller SHALL log a warning naming the bot and the state it tried to write, and SHALL continue the Transcript_Pipeline and the LiveKit_Bridge unchanged.
14. WHEN a Speaking_Bot reaches state ENDED or FAILED, THE Bot_Controller SHALL leave Voice_Status in one of the terminal states `stopped`, `gave_up` or `unavailable`.

### Requirement 7: Token sources

**User Story:** As an operator, I want to choose between minting tokens locally and asking Cygnus for them, so that the bot host does not need the LiveKit API secret when Cygnus can issue tokens.

#### Acceptance Criteria

1. WHILE `TOKEN_MODE=self`, WHEN the LiveKit_Bridge requests credentials, THE Token_Source SHALL return `url` equal to `LIVEKIT_URL`, `room` equal to `meet-<bot.object_id>`, `identity` equal to `meetbot-<bot.object_id>`, and a token signed with `LIVEKIT_API_KEY`/`LIVEKIT_API_SECRET` that is limited to that room, grants room join, publish, subscribe and publish-data, and expires 3600 s after minting.
2. WHILE `TOKEN_MODE=self`, THE Token_Source SHALL set the token's participant metadata to `{"voice_integration_id": <VOICE_INTEGRATION_ID>}` when `VOICE_INTEGRATION_ID` is non-empty after trimming whitespace, and SHALL leave the metadata empty when `VOICE_INTEGRATION_ID` is empty.
3. WHILE `TOKEN_MODE=cygnus`, WHEN the LiveKit_Bridge requests credentials, THE Token_Source SHALL send one `POST {CYGNUS_API_URL}/api/v1/chat/voice-assistant/livekit-web-token` with JSON body `{"voice_integration_id": <VOICE_INTEGRATION_ID>}` and header `Authorization: Bearer <CYGNUS_API_KEY>`, and SHALL return the response's `url`, `token`, `room` and `identity` unchanged. The `meet-<bot.object_id>` room and `meetbot-<bot.object_id>` identity naming does not apply in this mode, and `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` are not read.
4. IF, WHILE `TOKEN_MODE=cygnus`, the Cygnus token endpoint returns a non-2xx HTTP status, returns a body that is not a JSON object, returns a body where any of `url`, `token`, `room` or `identity` is missing or not a non-empty string, cannot be reached (connection refused, DNS failure or TLS failure), or sends no complete response within 20 s of the request starting, THEN THE Token_Source SHALL raise a token error. The error SHALL name the failure kind (HTTP status, invalid body, missing field name, unreachable, or timeout), SHALL include the HTTP status code when a response was received, and SHALL exclude `CYGNUS_API_KEY`, any token value and the response body.
5. IF the Token_Source raises a token error during a connect or reconnect attempt, THEN THE LiveKit_Bridge SHALL count that attempt toward the limit of 5 consecutive reconnect attempts (Requirement 6.5), SHALL write the failure kind to Voice_Status as the last error reason, and SHALL leave the Transcript_Pipeline running.
6. WHEN the LiveKit_Bridge starts a connect or reconnect attempt, THE Token_Source SHALL produce new credentials for that attempt (a new local mint in `self` mode, or a new endpoint request in `cygnus` mode) and SHALL not reuse credentials from an earlier attempt.
7. IF the identity to be used for a connection equals `human_agent` (from the `meetbot-<bot.object_id>` derivation in `self` mode or from the endpoint response in `cygnus` mode), THEN THE Token_Source SHALL raise a token error stating that the identity is reserved by the Cygnus_Agent, and THE LiveKit_Bridge SHALL not connect with that identity.
8. WHERE `LIVEKIT_SET_CALL_ACTIVE` is enabled (default: disabled), WHILE `TOKEN_MODE=self`, WHEN the LiveKit_Bridge finishes connecting to the room, THE LiveKit_Bridge SHALL set its own participant attribute `sip.callStatus` to `active` once per connected session; IF the attribute update fails, THEN THE LiveKit_Bridge SHALL log one warning naming the room, stay connected, and not count the failure as a reconnect attempt.
9. WHERE `LIVEKIT_SET_CALL_ACTIVE` is enabled, WHILE `TOKEN_MODE=cygnus`, THE LiveKit_Bridge SHALL not try the `sip.callStatus` attribute update, and SHALL log one warning per bot process stating that the Cygnus-issued token lacks the permission to update its own attributes, so the Cygnus_Agent may wait up to 30 s before greeting.

### Requirement 8: Bot API and request contract

**User Story:** As an API client, I want the join request and bot responses to reflect the new voice model, so that I know what a speaking bot does and why it isn't speaking.

#### Acceptance Criteria

1. WHEN the Join_API receives a join request, THE Join_API SHALL accept exactly these fields: `meeting_url` (required, 1 to 2048 characters, containing `meet.google.com`), `name` (optional, 1 to 255 characters, default `Meet Bot`), `max_seconds` (optional integer from 10 to 86400 inclusive, default 3600) and `can_speak` (optional boolean, default `false`).
2. IF a join request has a missing `meeting_url`, a `meeting_url` without `meet.google.com`, a field longer than its maximum length, a `max_seconds` outside 10 to 86400 or not an integer, or a `can_speak` that is not a boolean, THEN THE Join_API SHALL return HTTP 400 with an error message that names each invalid field, create no `Bot` row and start no bot process.
3. IF a join request includes the key `system_prompt` with any value (including an empty string or null) and any `can_speak` value, THEN THE Join_API SHALL return HTTP 400 with a message stating that the prompt is configured in the Cygnus workflow, create no `Bot` row and start no bot process.
4. WHEN the bot API returns a bot (in the join response and in the bot read responses), THE bot API SHALL include `can_speak` and Voice_Status, and SHALL exclude `system_prompt`.
5. WHEN the bot API returns Voice_Status for a Speaking_Bot, THE bot API SHALL return the latest bridge state written by the Bot_Controller (one of `connecting`, `connected`, `reconnecting`, `gave_up`, `stopped` or `unavailable`) and the last error reason, or an empty reason if no error has occurred. If the bridge has not started yet, Voice_Status SHALL be empty.
6. WHEN the bot API returns Voice_Status for a bot with `can_speak=False`, THE bot API SHALL return an empty Voice_Status, and SHALL exclude the values of `LIVEKIT_API_SECRET`, `CYGNUS_API_KEY` and tokens from Voice_Status for every bot.
7. THE Launch_Command SHALL accept a `--can-speak` flag. When the flag is present, the bot is created with `can_speak=True`. When it is absent, the bot is created with `can_speak=False`. The bot then goes through the same Voice_Config_Check (Requirement 4) and Bot_Election conflict rules (Requirement 3) as a Join_API request with the same `can_speak` value.
8. THE Join_API SHALL keep its current authentication (`IsAuthenticated`, DRF token authentication). IF a join request has no valid token, THEN THE Join_API SHALL reject it with its current unauthenticated response, create no `Bot` row and start no bot process.

### Requirement 9: Documented limits of the Cygnus agent

**User Story:** As the maintainer, I want the Cygnus behaviors this repo cannot change written down, so that nobody tries to fix them in the bot.

#### Acceptance Criteria

1. THE Meet_Bot documentation SHALL contain one README section whose heading names the Cygnus_Agent limits, and that section SHALL list each of the following six Cygnus_Agent behaviors as a separate entry marked out of scope for this repo: (a) the wait of up to 30 s before greeting a non-SIP participant, (b) the synthetic "hello" first user turn that makes the agent greet unprompted, (c) one crm-helpdesk run created at the end of every LiveKit session with no opt-out, (d) English-only language configuration, (e) mixed meeting audio sent as one track with no speaker attribution, and (f) a workflow fixed per worker process by the worker's `CA_CORE_BACKEND_URL`, with no per-room or per-bot workflow selection.
2. THE Meet_Bot documentation SHALL state, in each of the six entries of criterion 1, the effect a meeting participant can observe, and SHALL state that the behavior can only be changed in the Cygnus_Agent or its deployment configuration and not in Meet_Bot code.
3. THE Meet_Bot documentation SHALL state that each successful bridge reconnect starts a new Cygnus session, which produces a new greeting (with the wait of up to 30 s from criterion 1a), a new crm-helpdesk run, and a new conversation with no memory of earlier turns, and SHALL state that a bridge session can therefore produce at most 5 extra greetings per run of consecutive reconnect attempts (Requirement 6.5).
4. THE Meet_Bot documentation SHALL state that the human using Talk_In is heard by the meeting and not by the Cygnus_Agent, because the agent hears only Chrome's output from the Capture_Sink and Talk_In audio is written to the Virtual_Mic.
5. THE Meet_Bot documentation SHALL state, in the 30 s wait entry of criterion 1, that `LIVEKIT_SET_CALL_ACTIVE` (Requirement 7.8) removes the wait only when the token grants permission to update its own attributes, and that the Cygnus token endpoint used by `TOKEN_MODE=cygnus` does not grant that permission.
6. THE AGENTS.md voice section SHALL link to the README Cygnus_Agent limits section of criterion 1 and to `docs/livekit-integration/cygnus-livekit-entrypoint.md` as the source for the listed behaviors.

### Requirement 10: Verification, deployment and documentation

**User Story:** As the maintainer, I want the change verified end to end and the docs truthful, so that the next contributor starts from a correct picture.

#### Acceptance Criteria

1. WHEN the final verification run is executed on the completed change, THE Meet_Bot SHALL exit with status 0 from each of `manage.py check` (zero errors reported), `manage.py makemigrations --check` (no new migration detected) and `manage.py test bots` (zero failures and zero errors), with live-browser/real-meeting test flags unset and against a throwaway test database (never `db.sqlite3`).
2. THE Meet_Bot test suite SHALL contain at least one passing test for each of: a second Speaking_Bot rejected while a Live_Bot with `can_speak=True` exists in the same meeting (Requirement 3.2), a new Speaking_Bot allowed once the earlier one is no longer a Live_Bot (Requirement 3.6), the Join_API 409 response and the Launch_Command non-zero exit on conflict (Requirements 3.3 and 3.4), and the Voice_Config_Check passing and failing for `TOKEN_MODE=self`, for `TOKEN_MODE=cygnus` and for an unsupported `TOKEN_MODE` value (Requirement 4.2 to 4.4).
3. THE Meet_Bot test suite SHALL contain at least one passing test, using a faked HTTP layer, for each Cygnus token client case in Requirement 7: a success response, an HTTP error status, a non-JSON body, a body missing any one of `url`, `token`, `room` or `identity`, and no response within 20 s; and each error-case test SHALL assert that the raised error text does not contain the `CYGNUS_API_KEY` value.
4. THE Meet_Bot test suite SHALL contain at least one passing test asserting that Voice_Status records each bridge state (connecting, connected, reconnecting, gave_up, stopped, unavailable) with its last error reason (Requirement 6.8 and 6.9), and at least one passing test for each of the four exit paths (normal leave, never admitted, exception, `max_seconds`) asserting that no PulseAudio module remains loaded for the bot (Requirement 5.10).
5. WHILE `manage.py test bots` runs, THE Meet_Bot test suite SHALL use a fake `rtc` module and fake subprocesses for `pactl`, `parec` and `pacat`, and SHALL make no network connection, so that the run passes on a host with no network access and no PulseAudio server.
6. WHEN the Docker image is rebuilt from a clean build (no cached layers), THE image build SHALL exit with status 0 and install exactly `livekit==1.1.14`, `livekit-api==1.2.0` and `numpy==2.2.6`, and running `python3 -c "import livekit.rtc, livekit.api"` inside a container from that image SHALL exit with status 0.
7. THE README SHALL include a manual end-to-end checklist for a real Google Meet in which every step states an action and an observable pass/fail result, covering: the Speaking_Bot's Voice_Status reaching `connected` after admission; the Cygnus_Agent speaking a greeting in the meeting within 60 s of the bot being admitted; a spoken human question receiving a spoken agent reply in the meeting; the meeting's saved `Utterance` rows including the agent's captioned line attributed to a `Participant` with `is_bot=True`; and, after the bot reaches ENDED, a PulseAudio module listing containing no `meet_out_<bot.object_id>` or `vmic_<bot.object_id>` module.
8. THE README, AGENTS.md and `.env.example` SHALL contain no reference to `VOICE_MODE`, the `captions` voice mode, `AIResponder`, or any setting removed by Requirement 1.3; AGENTS.md SHALL replace the "Voice modes" section with one section describing the single LiveKit voice path; and the README SHALL contain the Cygnus_Agent limits required by Requirement 9.
9. THE `.env.example` file SHALL contain exactly one LiveKit voice section that lists `TOKEN_MODE` (with `self` and `cygnus` as the allowed values), `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `CYGNUS_API_URL`, `CYGNUS_API_KEY`, `VOICE_INTEGRATION_ID`, `LIVEKIT_EXCLUDED_TRACKS`, `LIVEKIT_PLAYBACK_LATENCY_MS` and `LIVEKIT_SET_CALL_ACTIVE`, marks for each setting which token mode(s) require it, and contains placeholder values only (no real keys, secrets or tokens).
10. THE `ALL_TASKS.md` file SHALL contain an entry for this feature, SHALL mark each of P15, P16 and P18 as superseded with a reference to that entry, and SHALL keep P20 (STT fallback) as an open `[ ]` task with a note that it must be rebuilt on the Capture_Sink.
11. THE `MEETBOT-LIVEKIT-INTEGRATION.md` file SHALL begin, before any other content, with a notice stating that the proposal is superseded and giving the paths `docs/livekit-integration/` and `.kiro/specs/livekit-only-voice/`.
