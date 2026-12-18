# Requirements Document

## Introduction

Meet Bot already joins Google Meet, saves the closed-caption transcript as `Participant` /
`Utterance` rows, and (P22) records the meeting audio the TRANSCRIBER bot hears into one WAV
file per transcriber session (`Recording` rows under `RECORDINGS_DIR`).

Google Meet captions are a weak transcript. They run in one language at a time, so Hindi or
Hinglish speech comes out as wrong English words, and the text is rewritten as it scrolls. They
are, however, a good signal of who is speaking. The reference project (MeetScribe,
`/home/auriga/tympass/meetbot-main`, read-only) uses that split: Meet tells who spoke, and the
words come from the recorded audio after the meeting.

This feature brings that approach into Meet Bot:

1. **One transcript per occurrence.** The same URL used again (a daily standup, or twice in one
   day) gives a separate Meeting occurrence with its own recordings and transcript. While an
   occurrence runs, extra bots sit idle as listeners, and one of them takes over recording if
   the transcriber dies.
2. **Live evidence.** While the meeting runs, the transcriber logs Speaker_Events from caption
   activity and Meet's speaker tile, plus participant attendance (including people who never
   speak).
3. **Exact turns from the audio.** After the meeting, Speaker_Turns are built from those events,
   and each turn's start and end is fixed from the audio with voice activity detection, so that
   caption lag and speaking pace don't matter.
4. **Turn-by-turn transcription.** Each turn's audio clip is sent to OpenAI `gpt-transcribe` with
   language hints, participant names as keywords and the previous text as context. Speaker and
   timing come from the turn, and only the words come from the model.
5. **Languages.** Each line stores its spoken language, and translations into other languages
   are made on request.
6. **Proof per person.** A roster with presence and talk time, every turn playable from the
   hashed original audio, and an on-demand re-check of any turn.
7. **A dashboard and API to get the transcript at the end of the meeting.** Attempt and
   occurrence counts, running meetings, a join form, progress, a page that switches from live
   captions to the final transcript by itself, downloads and a webhook.

### Architecture decisions

- **New tables, not `Utterance`.** The final transcript (Final_Transcript, Transcript_Line,
  Translation, Unit_Result, Post_Processing_Job) and the speaker evidence (Speaker_Event,
  Participant_Presence, Speaker_Turn, Turn_Check) live in new tables. `Utterance` stays the raw
  caption log, read only as a fallback for meetings recorded before this feature. P6.6, the
  existing caption API and every existing test stay unchanged.
- **Caption text is never trusted.** Captions say *who*, VAD says *exactly when*, and the
  transcription model says *what*. Caption text is never sent to a model.
- **Turn-by-turn transcription with OpenAI.** `gpt-transcribe` returns no timestamps or
  speakers, and doesn't need to, because our turns supply both. This removes chunk overlaps,
  overlap dedupe, model-invented timestamps and speaker guessing. It is the current OpenAI model
  for recorded files ($0.0045/min at the time of writing). `whisper-1` and the `gpt-4o-*`
  transcription models are scheduled for removal on 2027-02-26 and are not used. The model is
  set by `TRANSCRIPT_LLM_MODEL`, behind a provider interface, so that other providers (for
  example Gemini chunk mode) can be added later as a backlog item.
- **A Meeting is one occurrence.** A Meeting row is one occurrence of a call on a Meet code, not
  the URL. Occurrences end reliably: the bot leaves an empty room, ghost bots time out, and a
  short network drop does not split an occurrence.
- **Every join path gets it.** The CLI (`launch_bot`), the join API and the Dashboard all go
  through one join service and one BotController, so every occurrence with a usable Recording is
  post-processed automatically. Meetings recorded before this feature can be backfilled.
- **Nothing breaks captions.** Recording, caption saving and the voice bridge keep their existing
  invariants. Nothing in this feature may break caption saving or block the bot process; all
  post-processing runs in a separate worker process.

### Fit with the backlog

- This feature reuses P22 (recording) and realizes P20's "transcribe the WAV after the meeting"
  idea, writing to new tables instead of `Utterance`.
- Celery/Redis (P7) is not built. Jobs run on a database-backed queue served by a separate
  worker process, designed so that P7 can replace the queue later without changing job logic.
- The stale-meeting handling here is the minimum needed for occurrences and post-processing. The
  full reaper stays P8. Scheduled and recurring auto-join stays P9.
- Audio retention (Requirement 26) is the audio part of P12. Transcript export is delivered here
  (Requirement 22), so P12 keeps only data retention for rows.
- Out of scope, added to `ALL_TASKS.md` as future tasks: Gemini/`gpt-audio` chunk mode; search
  across transcripts; reading aids (copy, filter by speaker, colors, side-by-side translation);
  email notification; per-participant audio tracks; minutes of meeting, action items, people
  directory and calendar auto-join (present in the reference project).

### Known limitations

- **Duplicate display names.** The caption DOM exposes no per-person id, so `Participant` is
  keyed by display name. Two people with the same name cannot be told apart; their turns are
  flagged `ambiguous_name` with lower confidence.
- **Overlapping speech.** The Recording is one mixed track, so when two people talk at once,
  each turn's clip contains both voices. Both turns are transcribed and kept, marked
  `overlapping`.
- **Speech Meet doesn't recognize.** Meet may show no caption for speech it cannot recognize
  (common for Hindi with English captions). The speaker tile then supplies the speaker. When
  neither signal fires, the speech is transcribed as "Unknown Speaker N".
- **Meet's DOM changes without notice.** Each live signal degrades on its own; losing one never
  stops the others, captions or the recording.
- **Hindi script.** `gpt-transcribe` has no script setting. Romanized Hindi, when configured, is
  produced by a separate text-model step (Requirement 10).

## Glossary

- **Meet_Bot**: the whole Django service in this repository (the `bots` app and its processes).
- **Bot_Controller**: `bots/bot_controller/bot_controller.py`; runs one bot in its own OS process.
- **Join_Service**: the single code path used by the join API, `launch_bot` and the Dashboard
  join form to validate a request, elect a role, apply options and start a bot.
- **Meeting**: the existing `Meeting` model. In this feature, one **occurrence** of a call on one
  Meet code; it owns that occurrence's transcript.
- **Meeting_Key**: the canonical key of a Meet URL, computed like `meeting_storage_key` (the Meet
  code when present). All occurrences of one Meet code share it.
- **Occurrence_Date**: the date, in Display_Time_Zone, on which the occurrence was created (the
  first bot request for it). Occurrences of one Meeting_Key never overlap, so creation order is
  also start order.
- **Occurrence_Index**: 1-based number of an occurrence among those of the same Meeting_Key and
  Occurrence_Date, in creation order; kept when the occurrence is reopened.
- **Live_Bot**: a Bot in state READY, JOINING or JOINED whose `last_heartbeat` is within
  `Bot.HEARTBEAT_TIMEOUT_SECONDS` (60 s).
- **Transcriber_Bot**: the one Live_Bot per ACTIVE Meeting with role `TRANSCRIBER`; the only bot
  that enables captions, captures activity and records audio.
- **Listener_Bot**: a bot with role `LISTENER`; joins and stays idle (heartbeat, live view, talk,
  voice bridge if speaking). It records nothing, unless it takes over (Requirement 2).
- **Human_Participant**: a participant in the call who is not a bot of this Meet_Bot and is not
  flagged `is_bot`.
- **Recording**: the existing `Recording` model plus its WAV file (16-bit mono PCM, default
  16 kHz), made by one Transcriber_Bot session.
- **Recording_Clock**: milliseconds since a Recording's `started_at` (UTC).
- **Meeting_Clock**: milliseconds since the `started_at` of the earliest Recording of the
  Meeting. All Final_Transcript times are stored on the Meeting_Clock.
- **Caption_Transcript**: the existing `Utterance` rows of a Meeting.
- **Speaker_Event**: one row recorded live by the Transcriber_Bot: kind (`caption_start`,
  `caption_update`, `caption_end`, `tile_speaking_on`, `tile_speaking_off`), Participant, display
  name seen, and time (UTC ms on the bot host clock, the same clock as `Recording.started_at`).
- **Participant_Presence**: one row per continuous stay of a participant: Participant,
  `joined_at`, `left_at`, `joined_before_bot`, `left_at_estimated` and source (`panel`, `tiles`,
  `caption`).
- **Activity_Recorder**: the Bot_Controller component that writes Speaker_Events and
  Participant_Presence rows during the meeting.
- **Raw_Span**: a rough "this participant was speaking" span from Speaker_Events (caption or
  tile), before audio refinement.
- **VAD**: the offline voice activity detector run on a Recording after the meeting.
- **Speech_Region**: a span of a Recording where the VAD found speech.
- **Speaker_Turn**: one refined span of one participant speaking: Participant, label, Recording,
  start_ms/end_ms on the Meeting_Clock, `sources` (`caption`, `tile`), `confidence` (0–1),
  boundary kinds (`vad` or `raw`), supporting Speaker_Event ids, `ambiguous_name`, `is_bot`,
  `overlapping`. Immutable and tied to one Final_Transcript version.
- **Unattributed_Region**: a Speech_Region longer than 1000 ms that no Speaker_Turn covers.
- **Turn_Builder**: the pure component that turns Raw_Spans plus Speech_Regions into
  Speaker_Turns and Unattributed_Regions.
- **Transcription_Unit**: the audio sent in one transcription call: one Speaker_Turn, a part of a
  long Speaker_Turn, or an Unattributed_Region, with Recording, start_ms and end_ms.
- **Unit_Planner**: the pure component that turns Speaker_Turns and Unattributed_Regions into
  Transcription_Units.
- **Audio_Reader**: the component that reads WAV files by data size, cuts clips and computes
  levels and fingerprints.
- **Speech_Provider**: the configured speech-to-text API behind the LLM_Client (default OpenAI,
  model `gpt-transcribe`), selected by `TRANSCRIPT_LLM_PROVIDER`.
- **Text_Provider**: the configured text model used for translation and script normalization,
  selected by `TRANSCRIPT_TEXT_PROVIDER` and `TRANSCRIPT_TEXT_MODEL`.
- **LLM_Client**: the single wrapper through which every Speech_Provider and Text_Provider call
  is made (timeouts, retries, concurrency limit, usage logging, secret redaction).
- **Unit_Transcriber**: the component that sends one Transcription_Unit with its context to the
  LLM_Client and returns a validated Unit_Result.
- **Unit_Result**: the stored, validated output for one Transcription_Unit: text, detected
  language, status (`ok`, `empty`, `suspect`, `failed`), model, prompt version and usage.
- **Line_Assembler**: the pure component that turns Unit_Results into Transcript_Lines.
- **Attribution**: how a line's speaker was chosen: `turn` (from a Speaker_Turn) or `unknown`
  (Unattributed_Region).
- **Final_Transcript**: the stored, versioned, model-produced transcript of one Meeting, with a
  Transcript_Status.
- **Transcript_Line**: one line of a Final_Transcript: start_ms, end_ms, speaker participant
  (nullable), speaker name snapshot, `is_bot`, text, language code, Attribution, Speaker_Turn,
  `overlapping`.
- **Transcript_Status**: one of `pending`, `processing`, `completed`, `partial`, `failed`,
  `skipped`.
- **Translation**: a stored, line-aligned rendering of one Final_Transcript version into one
  Target_Language.
- **Target_Language**: an ISO 639-1 code in `TRANSCRIPT_ALLOWED_LANGUAGES`.
- **Post_Processing_Job**: one database row describing a unit of work (`finish_check`,
  `fingerprint`, `transcribe_meeting`, `translate`, `check_turn`, `webhook`) with status
  `queued`, `running`, `done` or `failed`, attempts, `run_after`, progress and `last_error`.
- **Job_Queue**: the database-backed store and claim logic for Post_Processing_Jobs.
- **Transcript_Worker**: a long-running management command process (`run_transcript_worker`)
  that claims and runs Post_Processing_Jobs; never the bot process.
- **Recording_Recovery**: the component that finalizes Recordings left in state RECORDING by a
  bot that is no longer a Live_Bot.
- **Meeting_Finish_Detector**: the component that decides an occurrence is ready for
  post-processing.
- **Audio_Fingerprint**: the SHA-256 of a Recording's WAV file.
- **Turn_Check**: an on-demand re-transcription of one Speaker_Turn's clip without context,
  stored next to the turn so a reader can verify what that person said.
- **Transcript_API**: the new DRF endpoints of this feature.
- **Dashboard**: the new server-rendered HTML pages for operators.
- **Dashboard_User**: a Django user with `is_staff=True`, logged in with a Django session.
- **Retention_Job**: the scheduled cleanup of old audio and temporary files.
- **Display_Time_Zone**: the IANA time zone in `DISPLAY_TIME_ZONE` (default `UTC`), used for
  rendering times and for Occurrence_Date.

## Requirements

### Requirement 1: Meeting occurrences for a reused URL

**User Story:** As an operator of a recurring meeting (such as a daily standup on one fixed
link), I want every occurrence stored as its own Meeting with its own transcript, so that each
day's or each session's transcript is separate and easy to find.

#### Acceptance Criteria

1. THE Meet_Bot SHALL store the Meeting_Key on every new Meeting and SHALL fill it for existing
   Meetings in a data migration.
2. WHEN a bot is requested, THE Join_Service SHALL look up the ACTIVE Meeting by Meeting_Key (not
   by the raw URL), under a database lock keyed on the Meeting_Key, so that URL variants of one
   Meet code share one occurrence.
3. WHEN no ACTIVE Meeting exists for the Meeting_Key and Requirement 1.6 does not apply, THE
   Join_Service SHALL create a new Meeting occurrence.
4. WHEN a bot is requested for a Meeting_Key whose ACTIVE Meeting has had no Live_Bot for more
   than `TRANSCRIPT_STALE_MEETING_SECONDS` (default 300), THE Join_Service SHALL end that stale
   occurrence (`ended_at` = latest bot heartbeat, bots without end reason set to FAILED with end
   reason `lost_heartbeat`), enqueue its `finish_check` job, and create a new occurrence.
5. WHILE a bot is admitted and no Human_Participant has been present for
   `LEAVE_WHEN_ALONE_SECONDS` (default 120; 0 disables), THE Bot_Controller SHALL leave the
   meeting with end reason `alone`.
6. WHEN a bot is requested for a Meeting_Key whose latest occurrence ended less than
   `MEETING_REJOIN_GRACE_SECONDS` ago (default 300) and every bot of that occurrence ended with
   end reason `error`, `connection_lost` or `lost_heartbeat`, THE Join_Service SHALL reopen that
   occurrence (state
   ACTIVE, `ended_at` cleared, `reopen_count` incremented, audit-logged) instead of creating a new
   one.
7. THE Join_Service SHALL NOT reopen an occurrence that ended with any other end reason, so that
   two meetings on one link a short time apart stay separate.
8. WHILE a bot is admitted and no Human_Participant has joined yet, THE Bot_Controller SHALL wait
   up to `LEAVE_WHEN_ALONE_INITIAL_SECONDS` (default 900) for the first one before applying
   Requirement 1.5.
9. IF the participant count cannot be read, THEN THE Bot_Controller SHALL NOT leave for being
   alone, and SHALL rely on `max_seconds` and the meeting-end detection as today.
10. THE Meet_Bot SHALL store on every occurrence `started_at` (first bot admission time, null if
    no bot was ever admitted), `ended_at`, Occurrence_Date and Occurrence_Index, and an optional
    `title`.
11. WHEN a join request has no `title`, THE Join_Service SHALL copy the `title` of the latest
    occurrence with the same Meeting_Key, if one exists.
12. THE Meet_Bot SHALL keep each occurrence's Recordings, Speaker_Events, Participant_Presence,
    Caption_Transcript and Final_Transcripts separate from every other occurrence.
13. FOR ALL URL variants of one Meet code (case, scheme, trailing slash, query string, fragment),
    the computed Meeting_Key SHALL be equal (property).
14. FOR ALL sets of occurrences, Occurrence_Index values per (Meeting_Key, Occurrence_Date) SHALL
    be 1..N without gaps or duplicates, in `created_at` order (invariant).
15. THE Meet_Bot SHALL never have more than one ACTIVE occurrence per Meeting_Key (invariant).

### Requirement 2: Idle listeners and transcriber takeover

**User Story:** As an operator, I want extra bots in a running occurrence to sit idle, and one of
them to take over recording if the transcriber dies, so that one occurrence never has two
recorders and never loses its recording.

#### Acceptance Criteria

1. WHEN a bot joins an ACTIVE occurrence that has a live Transcriber_Bot, THE Join_Service SHALL
   create it as a Listener_Bot (existing election rule).
2. WHILE a Listener_Bot is admitted, THE Bot_Controller SHALL enable no captions, capture no
   Speaker_Events, record no audio, make no model call, and only keep its heartbeat, live view,
   talk and (if speaking) voice bridge running.
3. THE Bot_Controller SHALL play Chrome's audio into the bot's own `meet_out_<id>` sink for every
   bot, listeners included, so that any bot can start recording without restarting Chrome.
4. WHILE a Listener_Bot is admitted and the occurrence has had no live Transcriber_Bot for
   `TRANSCRIBER_TAKEOVER_SECONDS` (default 60, at least `Bot.HEARTBEAT_TIMEOUT_SECONDS`), THE
   Bot_Controller SHALL try to claim the transcriber role with one conditional update under the
   Meeting_Key lock.
5. WHEN several Listener_Bots try to claim at the same time, THE Meet_Bot SHALL let exactly one
   succeed.
6. WHEN a Listener_Bot wins the claim, THE Bot_Controller SHALL set its role to TRANSCRIBER, store
   `promoted_at`, enable captions, start the Activity_Recorder and start a new Recording in the
   same occurrence.
7. WHEN a Transcriber_Bot's heartbeat finds that its role in the database is no longer
   TRANSCRIBER (another bot took over during a stall), THE Bot_Controller SHALL stop its
   recording and caption capture, keep the saved data, and continue as a Listener_Bot.
8. THE speaking-bot claim (one live speaking bot per occurrence) SHALL be unchanged by a takeover.
9. FOR ALL interleavings of claims and heartbeats, an ACTIVE occurrence SHALL have at most one
   live Transcriber_Bot with an open Recording (invariant).

### Requirement 3: Live speaker activity and attendance capture

**User Story:** As an operator, I want the transcriber to log who is speaking and who is present
while the meeting runs, so that every person's speech and attendance can be proven later, even
when captions fail on their language.

#### Acceptance Criteria

1. WHILE the Transcriber_Bot is admitted, THE Activity_Recorder SHALL write a `caption_start`
   Speaker_Event when a new caption block appears for a speaker, a `caption_update` event when its
   text changes (at most one per block per 500 ms), and a `caption_end` event when the block stops
   changing for 1500 ms or is replaced by another speaker's block.
2. WHILE the Transcriber_Bot is admitted and `MEET_TILE_SIGNAL` is true (default true), THE
   Activity_Recorder SHALL poll Meet's active-speaker tile indicator every `ACTIVITY_TICK_SECONDS`
   (default 0.3, allowed 0.2 to 1.0) and write `tile_speaking_on` / `tile_speaking_off` events only
   when a participant's speaking state changes.
3. THE Activity_Recorder SHALL ignore a tile speaking state that lasts less than 300 ms.
4. THE Activity_Recorder SHALL link each Speaker_Event to the Participant row captions use (keyed
   by display name) and SHALL store the display name as seen at that moment.
5. WHEN the people panel shows the same display name more than once at the same time, THE
   Activity_Recorder SHALL add that name to the Meeting's `duplicate_names` flag.
6. THE Activity_Recorder SHALL read the participant list from the people panel every 15 s and write
   Participant_Presence rows: a new row when a person appears, `left_at` when a person is missing
   in 2 consecutive reads, and a new row when that person appears again.
7. WHEN the people panel cannot be read, THE Activity_Recorder SHALL use the visible tiles as the
   source, and SHALL create a Participant_Presence with source `caption` for a speaker seen only in
   captions.
8. WHEN the Transcriber_Bot is admitted (or promoted), THE Activity_Recorder SHALL record every
   person already present with `joined_at` equal to that time and `joined_before_bot=true`.
9. WHEN the Transcriber_Bot leaves or is demoted, THE Activity_Recorder SHALL close every open
   Participant_Presence with `left_at` equal to that time and `left_at_estimated=true`.
10. THE Activity_Recorder SHALL exclude the bot itself from Participant_Presence and SHALL keep
    other bots with `is_bot=true`.
11. IF a signal (caption DOM, speaker tile, people panel) is not found for 60 s after admission,
    THEN THE Activity_Recorder SHALL log `<signal>_unavailable` once, store the flag on the
    Meeting, and keep recording the other signals.
12. THE Activity_Recorder SHALL write events in batches at most every 2 s, SHALL never block the
    caption loop, and SHALL never break caption saving or recording when it raises an error.
13. THE Activity_Recorder SHALL take every event time from the same clock as
    `Recording.started_at`.
14. THE existing caption saving into `Utterance` SHALL stay unchanged.

### Requirement 4: Recording timing, integrity and content

**User Story:** As an operator, I want each recording's start time, length and content to be
trustworthy and complete, so that speaker turns line up with the audio and nothing said is
missing.

#### Acceptance Criteria

1. THE Bot_Controller SHALL set `Recording.started_at` to the timezone-aware UTC time taken
   immediately before the recorder process starts.
2. THE Meet_Bot SHALL store every new datetime in this feature as timezone-aware UTC.
3. WHEN a job reads a Recording, THE Audio_Reader SHALL take the audio length from the WAV file's
   PCM data size and SHALL ignore a header frame count that disagrees with it.
4. IF a Recording's WAV file is missing, unreadable, or contains less than 1000 ms of audio, THEN
   THE Audio_Reader SHALL mark that Recording unusable with a reason, and the job SHALL continue
   with the occurrence's other Recordings.
5. WHEN a Recording becomes COMPLETED (normally or through Recording_Recovery), THE
   Transcript_Worker SHALL compute and store its Audio_Fingerprint, outside the bot process, before
   any other job reads the audio.
6. WHEN a job reads a Recording or a clip is served, THE Meet_Bot SHALL verify the
   Audio_Fingerprint first (a clip MAY reuse a verification from the last 24 h for an unchanged
   file size and modification time).
7. IF the Audio_Fingerprint does not match, THEN THE Meet_Bot SHALL mark the Recording
   `integrity_failed`, refuse to process or serve it, and show the problem in the Dashboard and the
   Transcript_API.
8. WHEN the Transcriber_Bot is a speaking bot, THE Recording SHALL contain both the meeting audio
   and the audio the bot sends into `vmic_<id>`, mixed into the same mono WAV, and the Recording
   SHALL be marked `includes_bot_audio=true`.
9. IF mixing the bot audio fails, THEN THE Bot_Controller SHALL record the meeting audio only, log
   the reason, and keep captions and the voice bridge working.
10. IF free space in `RECORDINGS_DIR` is below `RECORDING_MIN_FREE_MB` (default 1024) when
    recording would start, THEN THE Bot_Controller SHALL skip recording, store the reason
    `low_disk` on the Meeting, log it, and keep saving captions.
11. THE Meet_Bot SHALL keep caption saving working when any part of this feature raises an error.

### Requirement 5: Abnormal endings, end reasons and finish detection

**User Story:** As an operator, I want an occurrence whose bot crashed or was killed to still get
a final transcript, and to know why each bot ended, so that no occurrence is silently left
unprocessed or unexplained.

#### Acceptance Criteria

1. WHEN a bot's run ends, THE Bot_Controller SHALL store an end reason: `never_admitted`,
   `meeting_ended` (the call ended or the bot was removed), `connection_lost` (Meet shows a
   network/connection error page, or the exit page cannot be classified), `alone`,
   `max_duration`, `stopped` (SIGTERM/SIGINT) or `error`.
2. WHEN a Recording is in state RECORDING, its bot has not been a Live_Bot for
   `RECORDING_RECOVERY_GRACE_SECONDS` (default 300), and the WAV file has not grown for 120 s, THE
   Recording_Recovery SHALL compute duration and size from the file, set `ended_at` to the file's
   modification time, and mark the Recording COMPLETED when the duration is greater than 0, FAILED
   otherwise. A file that is still growing SHALL be left alone (its process is stalled, not dead).
3. WHEN Recording_Recovery or the Meeting_Finish_Detector finds a bot that stopped heartbeating
   without an end reason, THE Meet_Bot SHALL set its state to FAILED with end reason
   `lost_heartbeat`.
4. THE Transcript_Worker SHALL run Recording_Recovery and the stale-occurrence check at start and
   then every `TRANSCRIPT_RECOVERY_INTERVAL_SECONDS` (default 60).
5. WHILE an occurrence is ACTIVE and has had no Live_Bot for more than
   `TRANSCRIPT_STALE_MEETING_SECONDS`, THE Meeting_Finish_Detector SHALL end it as in
   Requirement 1.4.
6. WHEN a Bot_Controller closes a Recording, THE Bot_Controller SHALL enqueue one `finish_check`
   job with a single database insert whose errors are logged and never raised into cleanup; the
   Bot_Controller SHALL make no model call and read no audio for post-processing.
7. WHEN a `finish_check` job runs and the occurrence has no live Transcriber_Bot and no Recording
   still RECORDING, THE Meeting_Finish_Detector SHALL enqueue one `transcribe_meeting` job with
   `run_after` set `TRANSCRIPT_START_DELAY_SECONDS` (default 30) later, without waiting for
   Listener_Bots to leave.
8. WHEN `TRANSCRIPT_START_DELAY_SECONDS` passes and a Listener_Bot has taken over in the meantime,
   THE `transcribe_meeting` job SHALL be requeued with `run_after` 60 s later without counting an
   attempt.
9. WHEN an occurrence's set of usable Recordings differs from the set used by its latest
   Final_Transcript (a takeover or reopen added a Recording), THE Meeting_Finish_Detector SHALL
   enqueue a new `transcribe_meeting` job that produces a new version covering every Recording.
10. WHEN an occurrence's last bot ends, THE Bot_Controller SHALL set the occurrence ENDED (existing
    behaviour) and enqueue a `finish_check` job.
11. THE Meet_Bot SHALL close a Recording only with a conditional update from state RECORDING, so
    that the bot and Recording_Recovery never both close it.

### Requirement 6: Job queue and worker (no Celery)

**User Story:** As an operator, I want post-processing to run in its own process with retries, so
that the bot is never blocked and transient failures heal themselves.

#### Acceptance Criteria

1. THE Job_Queue SHALL store Post_Processing_Jobs in the Meet_Bot database with kind, Meeting,
   optional reference, status, attempts, `max_attempts`, `run_after`, heartbeat, progress,
   `last_error`, `created_at`, `started_at` and `finished_at`.
2. WHEN a job is enqueued and a job with the same kind, Meeting and reference is already `queued`
   or `running`, THE Job_Queue SHALL return the existing job instead of creating a second one.
3. WHEN a Transcript_Worker claims a job, THE Job_Queue SHALL change its status from `queued` to
   `running` with a single conditional update, so that two workers never run the same job.
4. THE Transcript_Worker SHALL update each running job's heartbeat at least every 30 s.
5. WHEN a `running` job's heartbeat is older than `TRANSCRIPT_JOB_STALE_SECONDS` (default 600), THE
   Job_Queue SHALL return it to `queued`, keeping its attempt count.
6. WHEN a job fails with a retryable error and attempts are below `max_attempts` (default 3), THE
   Job_Queue SHALL requeue it with exponential backoff starting at 30 s, capped at 600 s, with ±25%
   jitter.
7. WHEN a job fails with a non-retryable error or reaches `max_attempts`, THE Job_Queue SHALL set it
   to `failed` and store `last_error`, truncated to 1000 characters and with secrets redacted.
8. THE Transcript_Worker SHALL run at most `TRANSCRIPT_WORKER_CONCURRENCY` (default 1) jobs at a
   time per process, and several worker processes SHALL be able to share one database.
9. WHEN the Transcript_Worker receives SIGTERM or SIGINT, THE Transcript_Worker SHALL stop claiming,
   return its running jobs to `queued` without counting an attempt within 10 s, and exit.
10. THE Meet_Bot SHALL provide the Transcript_Worker as a management command and as a `worker`
    service in `docker-compose.yml`.

### Requirement 7: Speaker turns refined from the audio

**User Story:** As a reader, I want each person's speaking time measured from the real audio, so
that slow or fast speakers and pauses are timed correctly, not shifted by caption lag.

#### Acceptance Criteria

1. WHEN a `transcribe_meeting` job starts, THE Turn_Builder SHALL build Raw_Spans per Participant:
   caption spans from `caption_start` to the last `caption_update`/`caption_end` of each block,
   and tile spans from `tile_speaking_on` to `tile_speaking_off`.
2. WHERE an occurrence has no Speaker_Events (recorded before this feature), THE Turn_Builder SHALL
   build caption Raw_Spans from Caption_Transcript rows (`timestamp_ms` to
   `timestamp_ms + duration_ms`, any `is_final`) and the Final_Transcript SHALL record
   `speaker_source=legacy_captions`.
3. WHEN caption and tile Raw_Spans of different Participants overlap, THE Turn_Builder SHALL keep
   the caption Raw_Span for the overlap and use the tile Raw_Span only where no caption covers.
4. THE VAD SHALL find Speech_Regions in each Recording offline, deterministically for the same file
   and settings, with no network call, at 30 ms resolution or finer.
5. WHEN a Speech_Region onset lies within `[raw_start - TRANSCRIPT_TURN_LOOKBACK_MS,
   raw_start + 500 ms]` (lookback default 3000, allowed 0 to 5000), THE Turn_Builder SHALL move the
   turn start to the latest such onset.
6. WHEN a Speech_Region offset lies within `[raw_end - 500 ms, raw_end +
   TRANSCRIPT_TURN_LOOKAHEAD_MS]` (lookahead default 2000, allowed 0 to 5000), THE Turn_Builder
   SHALL move the turn end to the earliest offset after the last speech the Raw_Span covers.
7. THE Turn_Builder SHALL never move a boundary across another Participant's already snapped turn,
   and SHALL mark a boundary `raw` when no Speech_Region qualifies.
8. WHEN silence of at least `TRANSCRIPT_TURN_SPLIT_SILENCE_MS` (default 2000) lies inside a turn,
   THE Turn_Builder SHALL split it into two turns of the same Participant; WHEN two turns of the
   same Participant are less than 1000 ms apart, it SHALL merge them.
9. THE Turn_Builder SHALL give each Speaker_Turn a confidence of 0.9 when caption and tile agree,
   0.75 caption only, 0.6 tile only, minus 0.2 for each `raw` boundary kind present and minus 0.2
   when `ambiguous_name`, clamped to [0, 1], and SHALL list the supporting Speaker_Event ids.
10. WHEN two different Participants' turns overlap in time, THE Turn_Builder SHALL keep both and
    mark both `overlapping=true`.
11. THE Turn_Builder SHALL report Unattributed_Regions (Speech_Regions longer than 1000 ms that no
    turn covers).
12. THE Turn_Builder SHALL clip turns to the Recording they fall in, drop turns outside every
    Recording, and never create a turn that crosses two Recordings.
13. THE Turn_Builder SHALL key turns by Participant row, mark turns for a name in
    `duplicate_names` with `ambiguous_name=true`, use the Participant's latest name as label, and
    keep `is_bot=true` for bot Participants.
14. IF an occurrence has neither Speaker_Events nor Caption_Transcript rows, THEN THE Turn_Builder
    SHALL return no turns, every Speech_Region longer than 1000 ms SHALL become an
    Unattributed_Region, and the Final_Transcript SHALL record `speaker_timeline_available=false`.
15. FOR ALL inputs, Speaker_Turns SHALL have `start_ms < end_ms`, lie inside one Recording, be
    sorted by start_ms then Participant id, never overlap for the same Participant, and be the
    same for the same input (invariant and determinism).
16. FOR ALL inputs, snapping SHALL never move a boundary outside its lookback/lookahead window
    (property).

### Requirement 8: Transcription units

**User Story:** As an operator, I want the audio split along speaker turns into small clips, so
that every clip has one known speaker and exact times, and any meeting length fits the model's
limits.

#### Acceptance Criteria

1. THE Unit_Planner SHALL create one Transcription_Unit per Speaker_Turn and one per
   Unattributed_Region.
2. THE Unit_Planner SHALL pad each unit by `TRANSCRIPT_UNIT_PAD_MS` (default 200) on each side,
   clipped to the Recording and to the nearest boundary of another Participant's non-overlapping
   turn, so that padding never pulls in a neighbour's words.
3. WHEN a unit is shorter than `TRANSCRIPT_UNIT_MIN_MS` (default 700) and a turn of the same
   Participant starts or ends within 3000 ms of it, THE Unit_Planner SHALL merge them into one unit.
4. WHEN a unit is longer than `TRANSCRIPT_UNIT_MAX_SECONDS` (default 120, allowed 30 to 600), THE
   Unit_Planner SHALL split it into parts at the longest Speech_Region gap closest before the
   limit (a hard cut when no gap exists), and each part SHALL keep the turn and a part index.
5. THE Unit_Planner SHALL keep every unit's WAV clip under `TRANSCRIPT_MAX_UPLOAD_BYTES` (default
   24 MiB, below OpenAI's 25 MB file limit).
6. WHEN a unit's peak level is below `TRANSCRIPT_SILENCE_DBFS` (default -50 dBFS), THE Unit_Planner
   SHALL mark it `silent` and THE Unit_Transcriber SHALL make no call for it.
7. WHERE `TRANSCRIPT_INCLUDE_BOT_SPEECH` is false (default true), THE Unit_Planner SHALL create no
   units for bot turns.
8. IF an occurrence has no non-silent unit, THEN THE Final_Transcript SHALL be stored as `skipped`
   with reason `no_speech_audio`.
9. THE Unit_Planner SHALL never create a unit that crosses two Recordings.
10. THE Meet_Bot SHALL write temporary clip files only under `RECORDINGS_DIR/.work/<job id>/` and
    SHALL delete that folder when the job ends, whether it succeeded or failed.
11. FOR ALL Speaker_Turns, the parts of the turn (before padding) SHALL cover the turn exactly,
    with no gap and no overlap between parts (partition property).
12. WHEN Recordings of one occurrence overlap in time (an old transcriber stalled while a new one
    took over), THE Turn_Builder and Unit_Planner SHALL take each instant from exactly one
    Recording (the one that started earlier, until it ends), so that no speech is transcribed
    twice; FOR ALL such Recordings, the ownership intervals SHALL be disjoint and cover the union
    of the Recording spans (property).

### Requirement 9: Transcribing a unit

**User Story:** As a reader, I want each turn's words transcribed accurately in the language they
were spoken, so that Hindi, English and Hinglish speech all come out right.

#### Acceptance Criteria

1. WHEN a non-silent unit is processed, THE Unit_Transcriber SHALL send the unit's WAV clip to the
   Speech_Provider with the model from `TRANSCRIPT_LLM_MODEL` (default `gpt-transcribe`) and
   `response_format` `json`.
2. THE Unit_Transcriber SHALL send a `prompt` rendered from a template file in the `bots` app,
   containing the occurrence title (if any), the speaker label (or "unknown speaker"), and the last
   `TRANSCRIPT_PROMPT_CONTEXT_CHARS` (default 500, 0 disables) characters of text of the previous
   unit in the same Recording.
3. THE Unit_Transcriber SHALL send `keywords` made of the occurrence's participant display names
   and `TRANSCRIPT_KEYWORDS`, at most 50 keywords of at most 100 characters each.
4. THE Unit_Transcriber SHALL drop (and log) any keyword that is not a single line or that contains
   `<`, `>`, a carriage return or a line feed, because one invalid keyword rejects the whole request.
5. WHERE the occurrence has `language_hints`, or `TRANSCRIPT_LANGUAGE_HINTS` is set, THE
   Unit_Transcriber SHALL send them as the `languages` list (occurrence hints first), and SHALL
   never send the legacy `language` field.
6. THE Unit_Transcriber SHALL NOT send Caption_Transcript text or Speaker_Event names other than
   the participant keywords and the speaker label.
7. WHERE `TRANSCRIPT_PROMPT_CONTEXT_CHARS` is greater than 0, THE Unit_Transcriber SHALL process
   the units of one Recording in time order; different Recordings MAY run in parallel. WHERE it is
   0, units MAY run in parallel up to the concurrency limit.
8. WHEN a unit is transcribed, THE Unit_Transcriber SHALL store its Unit_Result at once, so that a
   crash loses at most the units in flight and reprocessing can reuse stored results.
9. THE Unit_Transcriber SHALL contain no hard-coded model name and SHALL go through the
   Speech_Provider interface, so that another provider can be added without changing the pipeline.

### Requirement 10: Output validation and script

**User Story:** As an operator, I want bad or invented model output caught, and Hindi shown in the
script I chose, so that the stored transcript is trustworthy and readable.

#### Acceptance Criteria

1. WHEN the Speech_Provider returns a response, THE Unit_Transcriber SHALL accept it only if it
   parses as JSON with a string `text`.
2. THE Unit_Transcriber SHALL normalize text to Unicode NFC, remove control characters, and cap it
   at 10 000 characters.
3. WHEN the text is empty after normalization, THE Unit_Transcriber SHALL store the Unit_Result
   with status `empty`, and no line SHALL be created for it.
4. THE Unit_Transcriber SHALL set the unit language from the response's `languages`: the code when
   exactly one valid ISO 639-1 code is returned, `mixed` when several are returned, `und` when none
   or an invalid code is returned.
5. WHEN the text has more than `TRANSCRIPT_MAX_WORDS_PER_SECOND` (default 6) words per second of
   clip (minimum 1 s), repeats a phrase of 3 or more words 4 or more times in a row, or equals the
   prompt or keyword list, THE Unit_Transcriber SHALL retry once without prompt and keywords.
6. IF the retried text still matches a rule of Requirement 10.5, THEN THE Unit_Transcriber SHALL
   keep it with status `suspect`, and the line SHALL be shown flagged.
7. IF a unit still has no valid response after the LLM_Client retries, THEN THE Unit_Transcriber
   SHALL mark it `failed` with the reason and continue with the next unit.
8. WHERE `TRANSCRIPT_HINDI_SCRIPT` is `roman` (default), THE Transcript_Worker SHALL transliterate
   lines containing Devanagari into Roman script with the Text_Provider, in batches with line ids,
   keeping the words (no translation) and storing the original text alongside.
9. IF transliteration of a batch fails or returns different line ids, THEN THE Transcript_Worker
   SHALL keep the original text for those lines and record `script_normalized=false` on the
   Final_Transcript.
10. WHERE `TRANSCRIPT_HINDI_SCRIPT` is `devanagari`, THE Transcript_Worker SHALL not change the
    script.
11. FOR ALL valid Unit_Results, serializing to JSON and parsing back SHALL give an equal result
    (round-trip property).

### Requirement 11: Call reliability, limits and cost

**User Story:** As an operator, I want model calls to survive rate limits and outages and to stay
within cost limits, so that processing is reliable and predictable.

#### Acceptance Criteria

1. THE LLM_Client SHALL apply a per-attempt timeout of `TRANSCRIPT_LLM_TIMEOUT_SECONDS`
   (default 120).
2. WHEN a call fails with HTTP 408, 409, 429, 500, 502, 503, 504, a timeout or a connection error,
   THE LLM_Client SHALL retry up to 5 attempts in total with exponential backoff (base 2 s, cap
   60 s, full jitter).
3. WHEN the provider returns a retry delay hint, THE LLM_Client SHALL wait that delay, capped at
   300 s, before the next attempt.
4. WHEN a call fails with any other 4xx status, THE LLM_Client SHALL fail at once without retry
   and classify the failure as non-retryable; a 401 or 403 SHALL fail the whole job with reason
   `auth_failed`.
5. THE LLM_Client SHALL hold at most `TRANSCRIPT_LLM_MAX_CONCURRENCY` (default 4) calls in flight
   per worker process.
6. THE LLM_Client SHALL log one line per call with provider, model, Meeting object_id, unit id,
   audio seconds or tokens, latency, attempts and estimated cost.
7. THE LLM_Client SHALL estimate audio cost as audio minutes × `TRANSCRIPT_AUDIO_PRICE_PER_MINUTE`
   and text cost from `TRANSCRIPT_TEXT_PRICE_IN_PER_MTOK` and `TRANSCRIPT_TEXT_PRICE_OUT_PER_MTOK`
   (all default 0, meaning unknown), and THE Final_Transcript SHALL store audio seconds sent, text
   tokens and the estimated cost.
8. IF an occurrence's total non-silent unit audio exceeds `TRANSCRIPT_MAX_AUDIO_MINUTES` (default
   240), THEN THE Transcript_Worker SHALL transcribe units in time order up to that limit and store
   the Final_Transcript as `partial` with reason `audio_limit_exceeded`.
9. IF a job's estimated cost reaches `TRANSCRIPT_MAX_COST_PER_MEETING` (when set), THEN THE
   Transcript_Worker SHALL send no further units and store the Final_Transcript as `partial` with
   reason `cost_limit_exceeded`.

### Requirement 12: Assembling transcript lines

**User Story:** As a reader, I want one clean, ordered transcript with the right person on every
line, so that I know who said what and when.

#### Acceptance Criteria

1. THE Line_Assembler SHALL create one Transcript_Line per Unit_Result with status `ok` or
   `suspect`, with start and end equal to the unit's unpadded span on the Meeting_Clock.
2. WHEN a unit comes from a Speaker_Turn, THE Line_Assembler SHALL set the line's Participant,
   name snapshot, `is_bot`, `overlapping` and Speaker_Turn from that turn, with Attribution `turn`.
3. WHEN a unit comes from an Unattributed_Region, THE Line_Assembler SHALL set the speaker name to
   "Unknown speaker", Participant null, Attribution `unknown`.
4. WHEN consecutive lines have the same non-null Participant, neither is `overlapping`, the gap is
   below 1500 ms and the merged span is at most 60 s, THE Line_Assembler SHALL merge them into one
   line, joining text with a space, keeping the earliest Speaker_Turn link and storing all linked
   turn ids.
5. THE Line_Assembler SHALL set a merged line's language to the common language of its parts, or
   `mixed` when they differ.
6. THE Line_Assembler SHALL order lines by start_ms, then Participant id, with a stable order.
7. THE Line_Assembler SHALL store the name snapshot on each line, so that later Participant renames
   do not change a stored transcript.
8. THE Final_Transcript SHALL store the share of spoken time per Attribution and per Speaker_Turn
   source, so that attribution quality is visible.
9. FOR ALL inputs, every `ok` or `suspect` Unit_Result's text SHALL appear in exactly one line, and
   no line SHALL contain text from two different Participants (no-loss and no-mixing property).

### Requirement 13: Final transcript storage and versions

**User Story:** As a reader, I want a stored, versioned final transcript next to the caption
transcript, so that I can trust and compare them.

#### Acceptance Criteria

1. THE Meet_Bot SHALL store each Final_Transcript with a public `object_id` (prefix `ftr_`),
   Meeting, version number, Transcript_Status, reason, provider and model, prompt version, settings
   used (without secrets), Recording ids used, Meeting_Clock origin, detected languages,
   `speaker_source`, `speaker_timeline_available`, `script_normalized`, usage totals, `created_at`
   and `completed_at`.
2. WHEN a `transcribe_meeting` job finishes with every non-silent unit `ok`, `empty` or `suspect`,
   THE Transcript_Worker SHALL store the Final_Transcript as `completed`.
3. WHEN some but not all non-silent units failed, THE Transcript_Worker SHALL store it as
   `partial`, listing the failed time ranges.
4. IF all non-silent units failed, or the occurrence has no usable Recording, THEN THE
   Transcript_Worker SHALL store it as `failed` (reason `no_recording` when no usable Recording
   exists, `auth_failed` for Requirement 11.4).
5. IF the occurrence has no Recording because `RECORDING_ENABLED` was false, recording was skipped
   for low disk space, or no bot was ever admitted, THEN THE Transcript_Worker SHALL store it as
   `skipped` with reason `recording_disabled`, `low_disk` or `never_admitted`.
6. THE Transcript_Worker SHALL write a Final_Transcript, its Speaker_Turns and its Transcript_Lines
   in one database transaction.
7. WHEN a newer version is stored as `completed` or `partial`, THE Meet_Bot SHALL make it the
   occurrence's current version and keep earlier versions readable.
8. WHILE a new version is processing, or after it fails, THE Meet_Bot SHALL keep the previous
   current version current.
9. THE Final_Transcript SHALL list the occurrence's line languages ordered by total spoken time.
10. THE Meet_Bot SHALL keep Caption_Transcript rows unchanged by every step of this feature.
11. FOR ALL stored Final_Transcripts, lines SHALL be ordered by start_ms, have `start_ms <= end_ms`,
    and lie within the Meeting_Clock span of the Recordings used (invariant).

### Requirement 14: Idempotent reprocessing and backfill

**User Story:** As an operator, I want to re-run transcription safely and to process meetings
recorded before this feature, so that I can recover from failures or try new settings without
duplicates.

#### Acceptance Criteria

1. WHEN an operator requests reprocessing through the Transcript_API, the Dashboard or the
   `reprocess_transcript` command, THE Job_Queue SHALL enqueue one `transcribe_meeting` job for
   that occurrence.
2. WHEN a reprocessing request arrives while a `transcribe_meeting` job for the occurrence is
   queued or running, THE Transcript_API SHALL return the existing job with HTTP 409.
3. WHERE reprocessing is requested with `reuse_unit_results=true`, THE Transcript_Worker SHALL
   reuse stored Unit_Results with the same Recording, span, model and prompt version, and call the
   provider only for the remaining units.
4. WHEN a job runs twice for unchanged inputs with reused Unit_Results, THE Transcript_Worker SHALL
   produce equal Transcript_Lines (idempotence property).
5. IF a Recording of the occurrence is still RECORDING with a Live_Bot, THEN THE Transcript_API
   SHALL reject reprocessing with HTTP 409 and reason `recording_in_progress`.
6. THE Meet_Bot SHALL provide `backfill_transcripts`, which enqueues `transcribe_meeting` jobs for
   ended occurrences with at least one usable Recording and no Final_Transcript, with `--since`,
   `--meeting`, `--dry-run` and `--limit` (default 50) options.
7. WHEN a backfilled Recording was made before Requirement 4.1 applied, THE Final_Transcript SHALL
   record `timing_legacy=true`.

### Requirement 15: Languages and translations

**User Story:** As a reader, I want the transcript in the spoken language and in other languages
I choose, so that everyone can read the meeting.

#### Acceptance Criteria

1. THE Meet_Bot SHALL store each line's spoken language as set in Requirements 10.4 and 12.5.
2. WHEN an occurrence has `translate_to` (from the join request) or
   `TRANSCRIPT_DEFAULT_TRANSLATIONS` is set, THE Transcript_Worker SHALL enqueue one `translate` job
   per language after the Final_Transcript is `completed` or `partial`.
3. WHEN a Translation is requested for a version and Target_Language that already has a
   `completed` Translation, THE Transcript_API SHALL return it without a new model call.
4. IF a requested language is not in `TRANSCRIPT_ALLOWED_LANGUAGES`, THEN THE Transcript_API and
   the Join_Service SHALL reject the request with HTTP 400 naming the invalid code.
5. THE Transcript_Worker SHALL translate with the Text_Provider (`TRANSCRIPT_TEXT_MODEL`), in
   batches of at most `TRANSCRIPT_TRANSLATION_BATCH_LINES` (default 200) lines, sending line ids and
   receiving text per line id as JSON.
6. IF a batch response is missing a line id, has an unknown line id or is not valid JSON, THEN THE
   Transcript_Worker SHALL retry that batch once with the errors and then mark the Translation
   `failed`; a partial Translation SHALL never be shown.
7. WHEN a line's language equals the Target_Language, THE Transcript_Worker SHALL copy the text
   without a model call.
8. THE Translation SHALL keep each line's speaker and timing and change only the text.
9. FOR ALL completed Translations, the set of line ids SHALL equal the set of line ids of the
   translated version (line alignment invariant).

### Requirement 16: Secrets and configuration

**User Story:** As an operator, I want the OpenAI key handled like the other secrets, so that it
never leaks.

#### Acceptance Criteria

1. THE Meet_Bot SHALL read `TRANSCRIPT_LLM_API_KEY` (the OpenAI key; `TRANSCRIPT_TEXT_API_KEY`
   defaults to it) and every `TRANSCRIPT_*`, `WEBHOOK_*`, `AUDIO_*`, `LEAVE_WHEN_ALONE_*`,
   `MEETING_REJOIN_GRACE_SECONDS`, `TRANSCRIBER_TAKEOVER_SECONDS`, `ACTIVITY_TICK_SECONDS`,
   `MEET_TILE_SIGNAL`, `RECORDING_MIN_FREE_MB` and `DISPLAY_TIME_ZONE` setting from the
   environment, and SHALL list each one with its default in `.env.example`.
2. THE Meet_Bot SHALL exclude the API keys and `WEBHOOK_SIGNING_SECRET` from every log line, API
   response, Dashboard page, stored `last_error` and stored settings snapshot.
3. WHERE `TRANSCRIPT_ENABLED` is false (default true), THE Meeting_Finish_Detector SHALL enqueue no
   `transcribe_meeting` jobs automatically.
4. IF the Transcript_Worker starts with a missing API key or invalid settings, THEN it SHALL log
   each problem by setting name, leave queued jobs `queued`, and exit with a non-zero code.
5. THE bot process, the join API and the Dashboard SHALL keep working when the API key is missing.
6. IF a numeric setting is outside its allowed range or `DISPLAY_TIME_ZONE` is not a valid IANA
   zone, THEN `manage.py check` SHALL fail with an error naming the setting.
7. THE Meet_Bot SHALL ship no default for `TRANSCRIPT_TEXT_MODEL` (model names change often). WHILE
   it is empty, THE Transcript_Worker SHALL skip transliteration (recording `script_normalized=false`),
   SHALL mark `translate` jobs `failed` with reason `text_model_not_configured`, and THE
   Transcript_API SHALL reject new translation requests with HTTP 503 naming the setting.

### Requirement 17: Join options and join response

**User Story:** As an integrator who starts bots through the API, I want to set post-processing
options when I join and get the links to the final transcript, so that I get the new transcript
with no extra steps.

#### Acceptance Criteria

1. THE join API, `launch_bot` and the Dashboard join form SHALL accept optional `title` (at most
   200 characters), `post_process` (boolean, default `TRANSCRIPT_ENABLED`), `translate_to` (list of
   Target_Languages), `language_hints` (list of ISO 639-1 codes) and `callback_url`
   (Requirement 23).
2. THE Join_Service SHALL store these options on the occurrence. WHEN a later bot joins the same
   ACTIVE occurrence with options, THE Join_Service SHALL merge them: `post_process` becomes true if
   any request asked for it; `translate_to`, `language_hints` and callback URLs become unions,
   capped at 5 entries each (HTTP 400 past the cap); a non-empty `title` replaces an empty one.
3. WHEN `post_process` is true and the API key is missing, THE Join_Service SHALL still create the
   bot, and the response SHALL include a `post_processing` warning naming the missing setting.
4. THE join API response SHALL add the occurrence `object_id`, `title`, Occurrence_Date,
   Occurrence_Index, whether it was newly created, joined or reopened, and the
   `final_transcript_url`, `best_transcript_url`, `processing_url` and `dashboard_url`.
5. WHEN `post_process` is false for an occurrence, THE Meeting_Finish_Detector SHALL enqueue no
   job, and the status SHALL read `skipped` with reason `disabled_by_request`; a manual reprocess
   SHALL still be allowed.

### Requirement 18: Transcript API

**User Story:** As an integrator, I want JSON endpoints to find any occurrence of a meeting link
and get its best transcript, translations and processing status, so that other systems can use
them.

#### Acceptance Criteria

1. THE Transcript_API SHALL require a DRF token or a Dashboard_User session for every endpoint
   added by this feature, and SHALL require a CSRF token for session-authenticated writes.
2. WHEN `GET /api/occurrences/?meeting_url=<url>` is called, THE Transcript_API SHALL list every
   occurrence of that Meeting_Key (any URL variant), newest first, with `object_id`, `title`,
   Occurrence_Date, Occurrence_Index, `started_at`, `ended_at`, duration, overall status and
   transcript links, filterable by `date`, `from` and `to` (dates in Display_Time_Zone) and
   paginated.
3. WHEN `GET /api/meetings/<object_id>/final-transcript/` is called, THE Transcript_API SHALL
   return the current Final_Transcript with its lines, or HTTP 404 with the Transcript_Status and
   reason when none is current; `version` selects a version and `lang` a completed Translation.
4. WHEN `GET /api/meetings/<object_id>/best-transcript/` is called, THE Transcript_API SHALL
   return the current Final_Transcript when one exists, otherwise the Caption_Transcript, in one
   line shape (`start_ms`, `end_ms`, `speaker`, `text`, `language`), with `source` (`final` or
   `captions`), the Transcript_Status and reason, and `final_expected` (true while a
   `transcribe_meeting` job is queued or running).
5. WHEN `GET /api/meetings/<object_id>/processing/` is called, THE Transcript_API SHALL return the
   occurrence's jobs with kind, status, attempts, timestamps, `last_error`, progress, and unit
   counts per status.
6. WHEN `POST /api/meetings/<object_id>/reprocess/` or `POST /api/meetings/<object_id>/translations/`
   is called with valid input, THE Transcript_API SHALL return HTTP 202 with the job.
7. THE Transcript_API SHALL return wall times as ISO 8601 UTC and line times as integer ms on the
   Meeting_Clock plus the Meeting_Clock origin in UTC.
8. THE existing unauthenticated Caption_Transcript and meeting read endpoints SHALL keep their
   current fields and behaviour; titles, occurrences and Final_Transcripts SHALL be available only
   through the token-protected endpoints, and the README SHALL state this.

### Requirement 19: Dashboard overview and meeting series

**User Story:** As an operator, I want one place that shows all meeting attempts, what is running,
and every occurrence of a recurring link with its transcript, so that I can see the service at a
glance and find any day's transcript.

#### Acceptance Criteria

1. THE Dashboard SHALL require a logged-in Dashboard_User, redirect anonymous users to a login page,
   and require a valid CSRF token on every POST.
2. THE Dashboard home SHALL show counts for: occurrences attempted, running now (with a Live_Bot),
   processing, completed, partial, failed, skipped, and bots never admitted, for a selectable range
   (today, last 7 days, last 30 days, all) in Display_Time_Zone.
3. THE Dashboard home SHALL list occurrences newest first, each with title (or Meet code),
   Occurrence_Date, Occurrence_Index, start time and duration, bots with role, state and end
   reason, recording state and length, overall status, detected languages, line count, participant
   count and speaker count.
4. THE Dashboard SHALL derive one overall status per occurrence in this order: `running` (any
   Live_Bot), `processing` (a `transcribe_meeting` job queued or running), the current
   Final_Transcript's Transcript_Status, `never_admitted` (no bot was admitted), `captions_only`
   (Caption_Transcript rows but no Final_Transcript), `no_data`.
5. THE Dashboard SHALL offer a series page per Meeting_Key listing every occurrence with date,
   index, time, duration, status and links, filterable by date range, so that each day's standup is
   one row.
6. WHILE the Dashboard home or a series page is open, THE Dashboard SHALL refresh counts and the
   running list every 10 s without a full page reload, pause while the browser tab is hidden, and
   still work with a manual reload when JavaScript is off.
7. THE Dashboard meeting page SHALL show the current Final_Transcript (speaker, time, text, flags
   for `suspect` and `overlapping` lines), a language selector for the original and each completed
   Translation, the Caption_Transcript in a separate tab, and links to the previous and next
   occurrence of the same Meeting_Key.
8. WHERE a usable Recording exists, THE Dashboard meeting page SHALL play the audio and seek to a
   line's start when the line's time is activated (HTTP Range supported for seeking).
9. THE Dashboard meeting page SHALL show the processing jobs, failed unit ranges, attribution
   shares, audio minutes, cost estimate and Recording integrity, and SHALL offer "Reprocess" and
   "Translate to" actions.
10. WHILE an occurrence has a Live_Bot, THE Dashboard meeting page SHALL link to the existing
    session page (live view and talk) for each Live_Bot and show which bot is the Transcriber_Bot.
11. THE Dashboard SHALL use server-rendered Django templates and static files served by the
    existing WhiteNoise setup, with no CDN and no JavaScript build step.
12. THE Dashboard SHALL be usable at 360 px width and by keyboard, show status as text (not colour
    alone), and keep text contrast of at least 4.5:1.

### Requirement 20: Start a bot from the Dashboard

**User Story:** As an operator, I want to send a bot into a meeting from the Dashboard, so that I
don't need curl.

#### Acceptance Criteria

1. THE Dashboard SHALL offer a join form with meeting URL, title, bot name, maximum minutes, speak
   option, translate-to languages and language hints.
2. WHEN the form is submitted, THE Dashboard SHALL call the Join_Service, so that validation,
   occurrence selection, role election, speaking claim and voice-config checks match the join API,
   and SHALL show its errors (invalid URL, 409 speaking conflict, 503 voice not configured) as form
   messages.
3. THE Dashboard SHALL accept only `https://meet.google.com/` URLs in the form.
4. WHEN the bot is created, THE Dashboard SHALL redirect to the occurrence's meeting page and say
   whether the bot is the transcriber or an idle listener.

### Requirement 21: Progress and live-to-final page

**User Story:** As a reader, I want the meeting page to go from live captions to "processing" to
the clean transcript by itself, so that I know when the transcript is ready.

#### Acceptance Criteria

1. THE Transcript_Worker SHALL store job progress: phase (`preparing`, `transcribing`,
   `normalizing`, `saving`, `translating`), units done and total, audio seconds done and total, and
   an estimated time left from the running job's average rate.
2. WHILE an occurrence has a Live_Bot, THE Dashboard meeting page SHALL show the Caption_Transcript
   updating every 5 s, labelled "live captions (draft)".
3. WHILE a `transcribe_meeting` job is queued or running, THE Dashboard meeting page SHALL show the
   phase, a progress bar and the estimated time left, refreshed every 5 s.
4. WHEN the job finishes, THE Dashboard meeting page SHALL replace the caption view with the
   Final_Transcript without a full reload and announce the change to screen readers.
5. IF the job fails, THEN THE Dashboard meeting page SHALL keep the caption view, show the reason
   and offer "Reprocess".
6. WHEN a new version is produced while a reader is viewing an older one, THE Dashboard SHALL show a
   "newer version available" notice instead of changing the text under the reader.
7. THE processing endpoint (Requirement 18.5) SHALL return the same progress fields.

### Requirement 22: Download

**User Story:** As a reader, I want to download the transcript, so that I can share and archive it.

#### Acceptance Criteria

1. THE Dashboard and Transcript_API SHALL offer download of a Final_Transcript version as TXT,
   Markdown, SRT and JSON, in the original language or any completed Translation.
2. EACH download SHALL include a header with title, Meet code, Occurrence_Date, Occurrence_Index,
   start time in Display_Time_Zone, duration, participants, Transcript_Status and version.
3. WHEN no Final_Transcript exists, THE download SHALL offer the Caption_Transcript, labelled
   "captions (draft)" in the file header and file name.
4. THE download file name SHALL contain the Meet code, Occurrence_Date and Occurrence_Index, and
   only `[A-Za-z0-9._-]` characters.
5. FOR ALL Final_Transcripts, parsing the JSON download SHALL give back the same lines, and the SRT
   download SHALL contain one cue per line with non-decreasing times (property).

### Requirement 23: Transcript-ready webhook

**User Story:** As an integrator, I want a callback when the final transcript is ready, so that I
don't need to poll.

#### Acceptance Criteria

1. WHEN a Final_Transcript version is stored as `completed`, `partial`, `failed` or `skipped`, or a
   Translation becomes `completed` or `failed`, THE Meet_Bot SHALL enqueue a `webhook` job for each
   callback URL of the occurrence.
2. THE webhook body SHALL contain the event name, occurrence and Final_Transcript `object_id`s,
   Meeting_Key, Occurrence_Date, Occurrence_Index, status, reason and the API URLs, and SHALL NOT
   contain transcript text.
3. THE Meet_Bot SHALL sign each webhook with HMAC-SHA256 over the timestamp and body using
   `WEBHOOK_SIGNING_SECRET`, sent in headers with the timestamp and a unique delivery id.
4. THE Meet_Bot SHALL accept only `https` callback URLs, and SHALL refuse at join time and again at
   delivery time any URL whose host resolves to a loopback, private, link-local, multicast,
   reserved or unspecified address, unless the host is in `WEBHOOK_ALLOWED_HOSTS`.
5. THE webhook job SHALL connect only to the validated address, use a 10 s timeout, follow no
   redirects, treat 2xx as success, and retry with the Job_Queue backoff up to 5 attempts.
6. IF `WEBHOOK_SIGNING_SECRET` is missing, THEN THE Join_Service SHALL reject a `callback_url` with
   HTTP 400 naming the setting.

### Requirement 24: Per-person proof

**User Story:** As an operator, I want proof of every participant's attendance and speech, with the
original audio of each turn, so that I can verify who said what.

#### Acceptance Criteria

1. THE Dashboard meeting page SHALL show a People tab listing every Participant (including those who
   never spoke) with presence intervals in Display_Time_Zone, total presence, talk time, number of
   turns, share of talk time, first and last spoke, and a "never spoke" badge where it applies.
2. THE Dashboard person page SHALL list that Participant's Speaker_Turns with time, duration,
   sources, confidence, flags, a play button and the linked Transcript_Lines.
3. WHEN a turn's play button is used, THE Meet_Bot SHALL serve exactly that range of the original
   Recording (plus 250 ms padding each side, clipped to the file) as a WAV clip, after the
   integrity check of Requirement 4.6.
4. THE clip endpoint SHALL require a Dashboard_User session or a DRF token, accept only turn ids of
   that occurrence, and return HTTP 410 when the audio was deleted.
5. WHEN a Turn_Check is requested, THE Job_Queue SHALL enqueue a `check_turn` job that sends only
   that clip to the Speech_Provider without prompt and keywords, and stores the text, language,
   model and time.
6. WHEN a Turn_Check exists for the same turn and model, THE Meet_Bot SHALL return it without a new
   call.
7. THE Meet_Bot SHALL limit Turn_Checks to `TURN_CHECK_MAX_PER_HOUR` (default 60) per occurrence
   and reject further requests with HTTP 429.
8. THE Dashboard SHALL show a Turn_Check next to the final text with a word similarity score, and
   flag the line "differs from audio check" when the score is below 0.6.
9. THE Transcript_API SHALL provide the roster, a Participant's turns and Turn_Checks, and an
   evidence download per occurrence (JSON with roster, presence, Speaker_Events, Speaker_Turns,
   Turn_Checks, Audio_Fingerprints and Final_Transcript version).
10. THE Meet_Bot SHALL never edit a stored Speaker_Event, Speaker_Turn or Turn_Check; reprocessing
    creates new Speaker_Turns tied to the new version.
11. THE People tab and person pages SHALL meet Requirement 19.12, and clip playback SHALL work by
    keyboard.

### Requirement 25: Time zones and display

**User Story:** As a reader, I want consistent times everywhere, so that occurrence dates,
transcript times and meeting times agree.

#### Acceptance Criteria

1. THE Meet_Bot SHALL keep `TIME_ZONE='UTC'` and `USE_TZ=True` for storage.
2. THE Dashboard SHALL render wall-clock times in Display_Time_Zone with the zone name shown.
3. THE Meet_Bot SHALL compute Occurrence_Date in Display_Time_Zone when the occurrence is created,
   and SHALL not change stored Occurrence_Dates or Indexes when `DISPLAY_TIME_ZONE` is changed
   later.
4. THE Dashboard and Transcript_API SHALL render line times as offsets from the Meeting_Clock origin
   (HH:MM:SS), so that they match audio playback.
5. THE Meet_Bot SHALL record the bot host name on each Recording and SHALL document that bot hosts
   need a synchronized clock (NTP), because Recordings made on different hosts are aligned by
   their `started_at`.

### Requirement 26: Audio retention and disk use

**User Story:** As an operator, I want old audio removed on a schedule unless it is kept as
evidence, so that the disk does not fill up.

#### Acceptance Criteria

1. WHERE `AUDIO_RETENTION_DAYS` is greater than 0 (default 30), THE Retention_Job SHALL delete the
   WAV files of Recordings whose `ended_at` is older than that many days and mark them
   `audio_deleted`.
2. THE Retention_Job SHALL keep the audio of any occurrence that is ACTIVE, has a queued or running
   job, or has `evidence_hold=true`.
3. THE Meet_Bot SHALL set `evidence_hold` on every new occurrence from `AUDIO_EVIDENCE_HOLD_DEFAULT`
   (default true), and a Dashboard_User SHALL be able to change it per occurrence, each change
   logged with user and time.
4. WHERE `AUDIO_RETENTION_KEEP_UNPROCESSED` is true (default true), THE Retention_Job SHALL keep the
   audio of occurrences without a `completed` Final_Transcript.
5. WHEN audio is deleted, THE Meet_Bot SHALL keep the Audio_Fingerprint, Speaker_Events,
   Participant_Presence, Speaker_Turns, Turn_Checks, Final_Transcripts, Translations and
   Caption_Transcript rows, and SHALL show the Recording as `audio_deleted` with no playback or
   audio-based reprocessing offered.
6. THE Retention_Job SHALL delete `RECORDINGS_DIR/.work/` folders older than 24 h that belong to no
   running job.
7. THE Meet_Bot SHALL provide the Retention_Job as a management command with a `--dry-run` option.

### Requirement 27: Testing and verification

**User Story:** As a maintainer, I want the pipeline testable offline, so that the default test run
stays fast and free.

#### Acceptance Criteria

1. THE test suite SHALL fake the Speech_Provider, Text_Provider, `pactl`, `parec`, DNS and HTTP in
   every default test, making no network call.
2. THE test suite SHALL cover the pure components (Meeting_Key, occurrence indexing, Turn_Builder,
   VAD, Unit_Planner, validation rules, Line_Assembler, exports, Job_Queue claim and backoff,
   webhook URL guard) with seeded generated-input grids for the properties in Requirements 1, 2, 7,
   8, 10, 12, 13, 14, 15 and 22.
3. THE test suite SHALL test the Activity_Recorder, leave-when-alone and transcriber takeover with a
   fake adapter.
4. WHERE `TRANSCRIPT_LIVE_LLM_TESTS=1` is set, THE test suite SHALL run one real `gpt-transcribe`
   call on a short fixture WAV file.
5. THE Meet_Bot SHALL provide a `transcribe_file` command that runs the pipeline on a WAV file with
   an optional events or captions fixture, without a Meet, and prints the Speech_Regions, Raw_Spans,
   Speaker_Turns, units and (with a key) the final lines, so that VAD, turn and prompt settings can
   be tuned on real recordings.
