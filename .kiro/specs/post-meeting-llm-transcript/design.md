# Design Document: post-meeting-llm-transcript

## Overview

Every bot request goes through one **Join_Service**. It picks the right **occurrence** (a
`Meeting` row) for the Meet code: join the running one, end a stale one, reopen one that dropped
moments ago, or start a new numbered one for today. In a running occurrence the first live bot is
the transcriber and the rest sit idle. If the transcriber dies, a listener takes over.

The transcriber keeps saving captions into `Utterance` and recording a WAV, exactly as today. It
also logs **Speaker_Events** (caption activity, speaker tile) and **Participant_Presence**. After
the recording stops, a separate **Transcript_Worker** process runs a database job:

```
fingerprint ─► VAD ─► Speaker_Turns ─► Transcription_Units ─► OpenAI gpt-transcribe per unit
            ─► validate ─► (romanize Hindi) ─► assemble lines ─► save version ─► translations
            ─► webhooks
```

Speaker and timing come from our own turns, and only the words come from the model. All new data
lives in new tables. `Utterance` and its API are untouched and stay the fallback.

### Main choices

- **OpenAI turn-by-turn.** One `gpt-transcribe` call per unit (`POST /v1/audio/transcriptions`,
  `response_format=json`, `prompt`, `keywords`, `languages`). No chunk overlaps, no
  model-invented timestamps.
- **No new system tools.** WAV clips are cut with the stdlib `wave` module, and VAD is a numpy
  energy detector (`numpy` is already pinned). No ffmpeg, no torch.
- **One new Python dependency:** `openai`, pinned exactly. The SDK's own retries are disabled
  (`max_retries=0`), so one retry policy owns everything.
- **Database job queue plus a `run_transcript_worker` command**, not Celery (P7 isn't built).
- **Server-rendered dashboard** in the same app, Django session login, about 200 lines of vanilla
  JS that polls HTML fragments.

### What was verified

Verified against the code:

- `bot_controller.py`: `elect_and_create_bot`, `_lock_meeting_url`, `run`, `_cleanup` order,
  `_heartbeat`, `_transcribe`, `_listen`, `_idle_loop`, `_prepare_capture`, `_start_recording`,
  `_stop_recording`, `_finish`
- `google_meet_adapter.py`: selectors, `read_captions` (`speaker_id = speaker_name`),
  `is_in_meeting`, `enable_captions` (60 s loop), Chrome flags (`--mute-audio` when there is no
  sink, no `--lang`)
- `live/meeting_recorder.py`, `livekit_bridge/pulse.py`, `recordings.py`
- `models.py`, `serializers.py` (open `MeetingSerializer` fields, `JoinRequestSerializer`),
  `views.py` (`join`, `RecordingViewSet.audio` via `FileResponse`), `urls.py`
- `settings.py`: `DATABASE_URL`, SQLite `transaction_mode=IMMEDIATE` with no `timeout`,
  REST_FRAMEWORK token-only, auth/sessions/messages/CSRF installed, `TIME_ZONE=UTC`
- `run_bot.py`, `launch_bot.py`, `docker-compose.yml` (app plus a `recordings_data` volume),
  `docker-entrypoint.sh` (runs `migrate` on every start), `requirements.txt`
- tests: stdlib `subTest` grids, no `hypothesis`

Verified externally:

- OpenAI's migration guide (2026-07-28): `gpt-transcribe` returns JSON only (no
  timestamps/segments), takes `prompt`, `keywords` (single-line, no `<`/`>`/CR/LF) and
  `languages`, and returns detected `languages`. Never send `language` together with `languages`.
  The file limit is 25 MB.
- `whisper-1` and the `gpt-4o-*` transcription models are scheduled for removal on 2027-02-26.

Not verified yet, and resolved in the task named next to each item:

- Meet's speaker-tile and people-panel DOM, and the exit-page texts (P23.4 spike)
- the `usage` field in transcription responses (P23.6)
- the current `openai` package version and text model name (P23.6)

### Problems found in the current code, fixed by this design

1. **Heartbeat gap at admission.** `_on_admitted` → `ensure_unmuted` (up to 15 s) →
   `enable_captions` (up to 60 s) runs without heartbeats. A transcriber can look dead for
   75 s and a second bot joining then also becomes TRANSCRIBER. Fix: long adapter waits take a
   `tick` callback that the controller uses to heartbeat (§2.3).
2. **One false `is_in_meeting()` ends the bot.** Opening the People panel or a re-render can hide
   the caption button for one poll. Fix: two consecutive false reads, 1 s apart (§2.3).
3. **Exit texts depend on Chrome's language.** Chrome starts without `--lang`. Fix: add
   `--lang=en-US` and `accept_lang`, so that exit-page classification and selectors are stable.
4. **URL variants create parallel meetings.** Covered by the Meeting_Key lookup (§1).
5. **SQLite locks.** SQLite now gets a third writer (the worker) and batch writers in bots. Fix:
   set SQLite `OPTIONS["timeout"] = 20`. SQLite stays dev-only; Compose uses Postgres.
6. **Migration race.** `docker-entrypoint.sh` runs `migrate` in every container, and a `worker`
   service would race the `app`. Fix: `SKIP_MIGRATIONS=1` and `SKIP_COLLECTSTATIC=1` for the
   worker, which waits until there are no unapplied migrations (§13).

## Architecture

### Processes and data flow

```mermaid
flowchart LR
    subgraph Web["app container: Daphne (API + Dashboard)"]
        JS["Join_Service"]
        API["Transcript_API"]
        DSH["Dashboard"]
    end
    subgraph Bots["bot processes (run_bot), one per bot, spawned by app"]
        T["Transcriber_Bot<br/>captions → Utterance<br/>ActivityRecorder → events/presence<br/>MeetingRecorder → WAV"]
        L["Listener_Bot(s)<br/>idle · heartbeat · alone check<br/>takeover watcher"]
    end
    subgraph Worker["worker container: run_transcript_worker"]
        SW["Sweeper (60 s)<br/>recovery · stale · fingerprint · retention (24 h)"]
        Q["JobQueue claim"]
        P["Pipeline"]
        TR["translate · check_turn · webhook"]
    end
    DB[("Postgres")]
    FS[("recordings_data volume")]
    OAI[["OpenAI API"]]

    JS --> DB
    JS -- spawn --> Bots
    T --> DB
    T --> FS
    L --> DB
    SW --> DB
    SW --> FS
    Q --> P --> OAI
    P --> FS
    P --> DB
    TR --> OAI
    API --> DB
    DSH --> DB
    API -- clips/audio --> FS
```

The bot processes live in the `app` container (spawned as today). The worker container mounts
the same `recordings_data` volume at the same path, so `Recording.file_path` resolves in both.

### Occurrence and role lifecycle

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: Join_Service creates (index n for today)
    ACTIVE --> ACTIVE: more joins → LISTENER<br/>takeover → new Recording
    ACTIVE --> ENDED: last bot ends (meeting_ended / alone / max_duration / stopped)
    ACTIVE --> ENDED: stale (no live bot 300 s)
    ENDED --> ACTIVE: rejoin < 300 s after abnormal end<br/>(error / connection_lost / lost_heartbeat)
    ENDED --> [*]: finish_check → transcribe_meeting → version n
```

### Module layout (bots app)

```
bots/
  models.py                       # + new fields and models (Data Models)
  services/
    join.py                       # Join_Service: occurrence selection, options, election
    occurrences.py                # meeting_key lock, stale/reopen rules, indexing (pure helpers)
  google_meet/
    google_meet_adapter.py        # + read_activity, read_people, exit_kind, tick callbacks, --lang
    activity_js.py                # JS snapshot + selector constants (DOM fixes live here)
  bot_controller/
    bot_controller.py             # unified meeting loop, roles, takeover/demotion, end_reason
    activity_recorder.py          # ActivityTracker (pure) + ActivityRecorder (writer thread)
    alone.py                      # AloneDetector (pure)
  live/
    meeting_recorder.py           # unchanged API; records whichever monitor it is given
    record_mix.py                 # rec_mix_<id> + two loopbacks (speaking transcriber)
  transcription/                  # worker side; no Selenium, no views
    config.py                     # TranscriptSettings + problems() + Django system checks
    audio.py                      # WAV by data size, clip, levels, fingerprint (prefix hash)
    vad.py                        # energy VAD → Speech_Regions (pure numpy)
    turns.py                      # Raw_Spans, recording precedence, snapping → Speaker_Turns
    units.py                      # Unit_Planner (pure)
    providers/
      base.py                     # SpeechProvider / TextProvider protocols, ProviderError
      openai_provider.py          # OpenAI implementation (max_retries=0)
      fake.py                     # scripted fake for tests and transcribe_file --fake
    client.py                     # LLMClient: timeout, retry, semaphore, usage log, redaction
    prompts/                      # transcribe.txt, transliterate.txt, translate.txt
    validate.py                   # response checks, language mapping, suspect rules
    assemble.py                   # Line_Assembler (pure)
    pipeline.py                   # transcribe_meeting job
    translate.py  transliterate.py  turn_check.py  webhooks.py
    jobs.py                       # JobQueue
    worker.py  sweeper.py  retention.py  exports.py  redact.py
  transcript_views.py             # Transcript_API (DRF)
  dashboard/  views.py forms.py urls.py queries.py templatetags/display.py
  templates/dashboard/*.html      static/dashboard/{app.css,app.js}
  checks.py                       # system checks (settings ranges, DISPLAY_TIME_ZONE)
  management/commands/
    run_transcript_worker.py reprocess_transcript.py backfill_transcripts.py
    transcribe_file.py purge_audio.py
```

## Components and Interfaces

### 1. Join_Service and occurrences (Req 1, 2.1, 17)

`views.BotViewSet.join`, `launch_bot` and the Dashboard form all call
`services.join.join_meeting(request: JoinRequest) -> JoinResult`. `elect_and_create_bot` stays
as a thin wrapper, so existing tests and imports keep working.

```python
@dataclass(frozen=True)
class JoinRequest:
    meeting_url: str; name: str; max_seconds: int; can_speak: bool
    title: str = ""; post_process: bool | None = None
    translate_to: tuple[str, ...] = (); language_hints: tuple[str, ...] = ()
    callback_url: str = ""

@dataclass(frozen=True)
class JoinResult:
    bot: Bot; meeting: Meeting; outcome: Literal["created", "joined", "reopened"]
    warnings: tuple[str, ...]

@transaction.atomic
def join_meeting(req: JoinRequest, now: datetime | None = None) -> JoinResult:
    key = meeting_storage_key(req.meeting_url)
    lock_meeting_key(key)                         # pg_advisory_xact_lock(hash(key)); SQLite IMMEDIATE
    meeting = Meeting.objects.filter(meeting_key=key, state=ACTIVE).first()
    if meeting and occurrences.is_stale(meeting, now):
        occurrences.end_stale(meeting, now)       # bots → FAILED/lost_heartbeat; enqueue finish_check
        meeting = None
    outcome = "joined"
    if meeting is None:
        last = Meeting.objects.filter(meeting_key=key, state=ENDED).order_by("-ended_at").first()
        if last and occurrences.can_reopen(last, now):
            occurrences.reopen(last, now); meeting, outcome = last, "reopened"
        else:
            meeting = occurrences.create(key, req.meeting_url, now,
                                         title=req.title or (last.title if last else ""))
            outcome = "created"
    warnings = occurrences.merge_options(meeting, req)   # raises ValidationError (→ 400)
    if req.can_speak and (existing := meeting.live_speaking_bot()):
        raise SpeakingBotConflict(existing.object_id)    # rolls back create/reopen too
    role = LISTENER if meeting.has_active_transcriber() else TRANSCRIBER
    bot = Bot.objects.create(meeting=meeting, name=req.name, role=role,
                             can_speak=req.can_speak, last_heartbeat=now)
    return JoinResult(bot, meeting, outcome, warnings)
```

- **Lock key.** `lock_meeting_key` replaces `_lock_meeting_url` and keys on the Meeting_Key, so
  URL variants serialize together. The SQLite path is unchanged (IMMEDIATE transactions).
- **Order of checks.** The voice-config check (503) runs before `join_meeting`, as today. The
  process spawn runs after the transaction commits (`transaction.on_commit`), so a rolled-back
  join never starts a process.
- **Stale rule:** `is_stale(m)` is true when `m.live_bots()` is empty and
  `max(bot.last_heartbeat for bots, default=m.created_at) < now - STALE`.
- **Reopen rule:** `can_reopen(m)` is true when `m.ended_at > now - GRACE`, `m` has bots, and
  every bot's `end_reason` is in `{error, connection_lost, lost_heartbeat}`. Reopen sets ACTIVE,
  clears `ended_at`, increments `reopen_count`, and writes a `MeetingAuditLog`. The occurrence
  index and date stay the same. Any queued `transcribe_meeting` job for it requeues itself on
  start (Req 5.8). A finished version stays current until the new Recordings produce a new one
  (Req 5.9).
- **Index:** `create()` computes `occurrence_date = localdate(now, DISPLAY_TZ)` and
  `occurrence_index = count(meeting_key=key, occurrence_date=date) + 1` under the lock. Two DB
  constraints back it up (Data Models). If an IntegrityError happens anyway (a bug), the request
  fails with 500 and an ERROR log, never a silent duplicate.
- **Option merge (Req 17.2):** languages are validated against `TRANSCRIPT_ALLOWED_LANGUAGES`, and
  `callback_url` through `webhooks.validate_url` (with the missing-secret check, Req 23.6). Lists
  are unions capped at 5 entries. `post_process` is OR'ed. A non-empty `title` fills an empty
  one. The missing-API-key warning is added here (Req 17.3).

`JoinRequestSerializer` gains the new optional fields. The response (Req 17.4) adds `meeting`
(object_id), `title`, `occurrence_date`, `occurrence_index`, `occurrence_outcome`,
`final_transcript_url`, `best_transcript_url`, `processing_url`, `dashboard_url` and `warnings`.
`MeetingSerializer` (the open endpoint) is **not** changed (Req 18.8).

### 2. Bot process changes (Req 1.5–1.9, 2, 4.8–4.10, 5.1, 5.6)

#### 2.1 Capture sink for every bot

`_prepare_capture` creates `meet_out_<id>` whenever `enable_media and RECORDING_ENABLED`,
whatever the role (Req 2.3). Chrome then always plays into a null sink instead of using
`--mute-audio`, which is still used when the sink can't be created. That costs one PulseAudio
module per bot.

#### 2.2 Recording mix for speaking transcribers (Req 4.8, 4.9)

`live/record_mix.py`:

```python
class RecordMix:
    """rec_mix_<id> null sink fed by two loopbacks; recorder reads rec_mix_<id>.monitor."""
    def create(self, capture_monitor: str, vmic_monitor: str) -> str   # returns monitor to record
    def remove(self) -> None                                           # never raises; idempotent
```

```
pactl load-module module-null-sink sink_name=rec_mix_<id>
pactl load-module module-loopback source=meet_out_<id>.monitor sink=rec_mix_<id> latency_msec=30
pactl load-module module-loopback source=vmic_<id>.monitor    sink=rec_mix_<id> latency_msec=30
```

`vmic_<id>` is the null sink the bridge's pacat and Talk_In play into, so its monitor is exactly
what the bot says. `RecordMix` is used only when the bot is TRANSCRIBER and `can_speak`. On any
failure, whatever was loaded is unloaded and `meet_out_<id>.monitor` is recorded with
`includes_bot_audio=false`. Cleanup inserts `_remove_record_mix` right after `_stop_recording`
(before `_remove_capture_sink`), keeping the "recorder stops before its source goes away" rule.
**[unverified]** loopback drift over long meetings. Both sources share one latency setting, and
turns are aligned per region, so drift of a few ms is harmless.

#### 2.3 Unified meeting loop

`_transcribe`, `_listen` and `_idle_loop` are replaced by one loop with a role variable, so that
promotion and demotion are plain state changes inside one process.

```python
def _meeting_loop(self, adapter, deadline) -> EndReason:
    alone = AloneDetector(LEAVE_WHEN_ALONE_SECONDS, LEAVE_WHEN_ALONE_INITIAL_SECONDS, now())
    misses = 0
    while True:
        t = time.time()
        if t >= deadline: return MAX_DURATION
        if not adapter.is_in_meeting():
            misses += 1
            if misses >= 2: return classify_exit(adapter.exit_kind())   # meeting_ended | connection_lost
            time.sleep(1.0); continue
        misses = 0
        self._tick_heartbeat(t)                 # every 1 s; every 5 s also reads role from DB
        if self.role == TRANSCRIBER:
            if self._db_role == LISTENER: self._demote(adapter)          # Req 2.7
            else: self._tick_captions(adapter, t); self._tick_activity(adapter, t)
        else:
            self._tick_takeover(adapter, t)      # Req 2.4–2.6
        if self._due_people(t):                  # transcriber 15 s, listener 30 s
            reading = safe(adapter.read_people)
            if self.role == TRANSCRIBER: self.activity.observe_people(reading, t)
            alone.observe(humans(reading, self._bot_names()), t)
            if alone.should_leave(t): return ALONE
        time.sleep(ACTIVITY_TICK_SECONDS if self.role == TRANSCRIBER else self.poll_seconds)
```

- **`_tick_captions`** runs the existing `read_captions → tracker.observe → manager.upsert/process`
  once per `poll_seconds`, unchanged, then feeds `activity.observe_captions`. Caption dedup timing
  is exactly as today.
- **`humans(reading, bot_names)`** returns `None` when the reading is unknown (Req 1.9). Otherwise
  it counts the names minus this occurrence's bot names (`Bot.name` of all its bots) and minus
  `Participant.is_bot` names, compared case-insensitively. Third-party note-taker bots count as
  humans; that is a documented limitation.
- **`AloneDetector`** (pure): before the first human is seen, it leaves after `INITIAL` seconds;
  after that, it leaves after `ALONE` seconds with zero humans; `ALONE == 0` disables it.
- **Exit classification:** `adapter.exit_kind()` reads `document.body.innerText` (English UI
  forced by `--lang=en-US`) and matches phrase lists in `activity_js.py`:
  - "call ended", "meeting has ended", "removed from the meeting", "you left the meeting" →
    `meeting_ended`
  - "lost your network connection", "trying to reconnect", "can't connect", or no match →
    `connection_lost`

  The unknown case maps to `connection_lost` on purpose: wrongly allowing a reopen is safe,
  because a reopen only happens within 5 minutes and every audio part is still processed.
- **Heartbeats during long waits (fix 1):** `ensure_unmuted` and `enable_captions` take
  `tick: Callable[[], None]`, called on every retry iteration. `enable_captions` at promotion uses
  a 30 s timeout.

#### 2.4 Takeover and demotion (Req 2.4–2.9)

```python
def _tick_takeover(self, adapter, t):
    if t < self._next_takeover_check: return
    self._next_takeover_check = t + 5
    if self.meeting_has_live_transcriber(): self._no_transcriber_since = None; return
    self._no_transcriber_since = self._no_transcriber_since or t
    if t - self._no_transcriber_since >= TRANSCRIBER_TAKEOVER_SECONDS and claim_transcriber(self.bot):
        self._promote(adapter)

@transaction.atomic
def claim_transcriber(bot) -> bool:
    lock_meeting_key(bot.meeting.meeting_key)
    m = Meeting.objects.get(pk=bot.meeting_id)
    if m.state != ACTIVE or m.has_active_transcriber(): return False
    # Old (stalled or dead) transcribers lose the role, so a resumed one demotes itself.
    m.bots.filter(role=TRANSCRIBER).exclude(pk=bot.pk).update(role=LISTENER, demoted_at=now())
    return Bot.objects.filter(pk=bot.pk, role=LISTENER).update(role=TRANSCRIBER, promoted_at=now()) == 1
```

- **`_promote`:** `enable_captions(tick=…)`, start the `ActivityRecorder` (presence snapshot with
  `joined_before_bot`, Req 3.8), then `_start_recording()` (and `RecordMix` if speaking). The
  capture sink already exists (§2.1).
- **`_demote`:** flush captions, stop the `ActivityRecorder` (close presences, Req 3.9), stop the
  recording (conditional close), set the role to LISTENER. Captions stay switched on in the UI,
  which is harmless.
- Exactly one listener wins because the claim runs under the Meeting_Key lock and re-checks for a
  live transcriber inside it (Property 4).

#### 2.5 Recording start and close

- **Low disk (Req 4.10):** `_start_recording` checks `shutil.disk_usage(RECORDINGS_DIR).free`.
  Below the minimum it sets `Meeting.flags["recording_skipped"]="low_disk"` and returns.
- **Each new Recording gets** `host=socket.gethostname()`, `timing_version=2` and
  `includes_bot_audio`.
- **Conditional close (Req 5.11):**
  `Recording.objects.filter(pk=…, state=RECORDING).update(state=…, duration_ms=…, size_bytes=…,
  ended_at=…)`. `Recording.mark_finished` is rewritten this way. If 0 rows change (already
  recovered), the bot logs a WARNING and leaves the row alone.

#### 2.6 End reason and finish hook (Req 5.1, 5.6, 5.10)

`run()` keeps the return value of `_meeting_loop` (or `never_admitted`, `stopped` on
`KeyboardInterrupt`/SIGTERM, `error` on exception). `run_bot` installs a SIGTERM handler that
raises `KeyboardInterrupt`, so SIGTERM gets the same clean cleanup. New cleanup order:

```
_stop_livekit_bridge → _stop_recording → _remove_record_mix → _remove_capture_sink →
_stop_audio_server → _stop_screen_stream → _save_final_captions → _close_activity →
adapter.leave → _close_voice_status → _finish (state + end_reason, ends empty occurrence) →
_enqueue_finish_check
```

`_enqueue_finish_check` is one `INSERT` (deduped by the Job_Queue), wrapped in
`try/except Exception: logger.exception(...)` like every other step.

### 3. Live capture (Req 3)

#### 3.1 Adapter

```python
@dataclass(frozen=True)
class ActivitySnapshot:
    speaking: tuple[str, ...]        # names whose tile shows "speaking"
    tile_signal_found: bool
@dataclass(frozen=True)
class PeopleReading:
    names: tuple[str, ...]           # display names, bot itself removed
    source: Literal["panel", "tiles"]

def read_activity(self) -> ActivitySnapshot      # ONE execute_script round trip
def read_people(self) -> PeopleReading | None    # open panel (button or Ctrl+Alt+P), read, close
def exit_kind(self) -> str
```

The JS and selectors (tile `[data-participant-id]` + speaking attribute, `More options for
<name>` labels, `[role="list"][aria-label="Participants"] [role="listitem"]`) live in
`activity_js.py`, taken from the reference project and marked unverified there as well.

**DOM spike (first step of P23.4):** in a real Meet, record which selectors match, whether opening
the panel hides the caption region or the caption button, the CPU cost of 0.3 s ticks, and the
exit-page texts.

- If the panel hides captions, `read_people` for transcribers drops to tiles-only and the panel
  is read every 60 s.
- If there is no tile signal, set `MEET_TILE_SIGNAL=false` (the code path stays, flagged
  unavailable, Req 3.11).

#### 3.2 ActivityTracker and ActivityRecorder

- **Pure tracker:**
  - caption block state per speaker name, emitting `caption_start`, `caption_update` (≥500 ms
    apart) and `caption_end` (1.5 s unchanged, row gone, or speaker replaced)
  - tile debounce: 2 consecutive ticks
  - presence diff: leave after 2 misses; rejoin creates a new row
  - duplicate names: the same name appearing twice in one panel read
- **Writer:** a bounded queue (10 000 items; when full, the oldest are dropped with one WARNING)
  and a daemon thread doing `bulk_create` every 2 s after `close_old_connections()`. Participant
  rows come from `get_or_create(meeting, uuid=name)`, the same key `TranscriptStore` uses. Signal
  flags go to `Meeting.flags[...]` once.
- **`close()`** flushes, closes open presences (`left_at_estimated=true`), and joins the thread
  with a 5 s timeout.
- Event time is `int(time.time()*1000)` on the bot host, the same clock as
  `Recording.started_at` (Req 3.13).

### 4. Job queue, worker and sweeper (Req 5, 6)

```python
class JobQueue:
    def enqueue(self, kind, meeting=None, ref="", run_after=None, payload=None,
                max_attempts=3) -> Job        # dedup on partial unique index; IntegrityError → existing
    def claim(self, worker_id, kinds) -> Job | None
    def heartbeat(self, job_ids) -> None
    def progress(self, job, **fields) -> None
    def succeed(self, job, result=None) -> None
    def fail(self, job, exc, retryable) -> None   # backoff min(600, 30·2^(n-1))·U(0.75,1.25)
    def requeue(self, job, delay_s, count_attempt) -> None
    def release_stale(self, now) -> int
```

- **Claim:** select up to 10 due ids (`status=queued, run_after<=now`, ordered by `run_after, id`),
  then for each `UPDATE … SET status='running', worker_id, started_at, heartbeat_at WHERE id=%s
  AND status='queued'`; the first `rowcount==1` wins. This is portable (SQLite and Postgres)
  without `SKIP LOCKED`.
- **Worker:**
  - validates `TranscriptSettings` and exits with code 2 on problems (Req 16.4)
  - waits for migrations (§13)
  - runs the sweeper at start and every 60 s
  - claims while running < concurrency into a `ThreadPoolExecutor`
  - a heartbeat thread stamps running jobs every 15 s
  - SIGTERM/SIGINT stops claiming and sets a cancel event the pipeline checks between units;
    running jobs are requeued (`count_attempt=False`), and the worker exits within 10 s. A call
    in flight is abandoned, and its result is not saved.
- **Sweeper** (each step in its own try/except):
  1. **Recording_Recovery** (Req 5.2): RECORDING rows whose bot has not been live for 300 s and
     whose file mtime is older than 120 s get a conditional close from the file's data size; the
     bot's end reason is set to `lost_heartbeat` (Req 5.3).
  2. **Stale occurrences** (Req 5.5), via `occurrences.end_stale` under the key lock.
  3. **Fingerprints:** COMPLETED recordings without `sha256` whose mtime is ≥60 s old →
     `fingerprint` job.
  4. `release_stale()`.
  5. **Retention**, once per 24 h when `AUDIO_RETENTION_DAYS > 0` (Req 26).
- **`finish_check`** (Req 5.7–5.9): if a live transcriber or a RECORDING row with a live bot
  exists, it's done (that bot will enqueue again later). Otherwise, if
  `meeting.post_process and TRANSCRIPT_ENABLED` and
  `usable_recording_ids != current_version.recording_ids`, it enqueues `transcribe_meeting`
  (`run_after = now + START_DELAY`). With `post_process` false, it stores a `skipped` version with
  reason `disabled_by_request` once.
- **Fingerprint with prefix (Req 4.5–4.7):** `sha256` covers the first `hashed_bytes` of the file.
  The Audio_Reader reads only up to `hashed_bytes`, so a stalled recorder that appends after
  recovery doesn't break verification. That appended audio was recorded by the replacement
  transcriber anyway. A mismatch in the hashed prefix sets `integrity=failed`.

### 5. Pipeline: `transcribe_meeting` (Req 7–14)

```python
def run_transcribe_meeting(job, ctx) -> None:
    m = Meeting.objects.get(pk=job.meeting_id)
    if live_transcriber_or_open_recording(m):
        return ctx.requeue(60, count_attempt=False)                      # Req 5.8
    ft = FinalTranscript.start(m, settings_snapshot(), PROMPT_VERSION)  # status=processing
    recs = usable_recordings(m)                                          # integrity ok, ≥1 s, not deleted
    if not recs:
        return ft.finish(skipped_or_failed(m))                           # Req 13.4, 13.5
    clock = MeetingClock(recs)                                           # origin = min(started_at)
    owner = clock.ownership()                                            # Req 8.12: earlier rec wins
    ctx.progress(phase="preparing")
    levels = {r.id: audio.levels(r) for r in recs}                       # 10 ms dBFS frames, one read
    regions = {r.id: vad.detect(levels[r.id], cfg.vad) for r in recs}
    spans = turns.raw_spans(events_or_legacy(m), clock)
    turn_list, unattributed = turns.build(spans, regions, owner, flags(m), cfg.turns)
    units = units_mod.plan(turn_list, unattributed, regions, levels, owner, cfg.units)
    units = apply_audio_cap(units, cfg.max_audio_minutes)                # Req 11.8
    ctx.progress(phase="transcribing", units_total=len(units), audio_total_s=…)
    results = transcribe_units(units, m, ft, ctx)                        # §5.4; stores Unit_Results
    if cfg.hindi_script == "roman":
        ctx.progress(phase="normalizing"); results = transliterate.apply(results, ctx)
    lines = assemble.lines(results, turn_list, cfg.assemble)
    ctx.progress(phase="saving")
    with transaction.atomic():
        ft.save_turns(turn_list); ft.save_lines(lines)
        ft.finish(status_for(results, caps_hit), stats(lines, results))
        make_current_if_better(m, ft)                                    # Req 13.7, 13.8
    enqueue_followups(m, ft)                                             # translations, webhooks
```

The work folder `RECORDINGS_DIR/.work/<job id>/` is created lazily and removed in `finally`
(Req 8.10).

#### 5.1 Audio reader (Req 4.3, 4.4, 4.5)

- **Parsing:** walk the RIFF chunks to the `data` chunk. Usable bytes =
  `min(file_size - data_offset, hashed_bytes or ∞)`, rounded down to whole samples. Header
  counts are ignored.
- **Reading:** blocks of 10 s with `numpy.frombuffer('<i2')`, so a 4 h file (~460 MB) never sits
  in memory at once.
- **`levels(rec)`:** 20 ms frames with a 10 ms hop of RMS dBFS (`float32`, ~360k frames for 1 h,
  1.4 MB). Used by both the VAD and the unit silence check, so the audio is read once.
- **`clip(rec, start_ms, end_ms) -> bytes`:** a fresh 44-byte WAV header plus the PCM slice. The
  maximum unit length of 600 s at 16 kHz is 19.2 MB, under 24 MiB. `check` rejects
  `RECORDING_SAMPLE_RATE × TRANSCRIPT_UNIT_MAX_SECONDS × 2 > TRANSCRIPT_MAX_UPLOAD_BYTES`.
- **`fingerprint(rec)`:** SHA-256 streamed in 1 MiB blocks; stores `sha256`, `hashed_bytes` and
  `fingerprinted_at`.

#### 5.2 VAD (Req 7.4)

Energy detector with an adaptive noise floor. It is deterministic, needs no model and works on
Meet's already noise-suppressed audio.

```
speech[i] = e[i] > max(floor[i] + VAD_MARGIN_DB (10), VAD_ABS_MIN_DBFS (-55))
floor[i]  = 10th percentile of e over a 10 s centered window (min -70 dBFS)
enter after 3 speech frames (30 ms); leave after VAD_HANGOVER_MS (300) non-speech
drop regions < VAD_MIN_SPEECH_MS (150); merge gaps < VAD_MERGE_GAP_MS (200)
```

The output is `SpeechRegion(start_ms, end_ms)` on the Recording_Clock. A `Vad` protocol leaves
room for `webrtcvad` later; no requirement depends on it. Tuning is done with `transcribe_file`
on real recordings (Req 27.5).

#### 5.3 Turn builder (Req 7)

```python
@dataclass(frozen=True)
class RawSpan:  participant_id: int; label: str; is_bot: bool; ambiguous: bool
                source: Literal["caption", "tile"]; start_ms: int; end_ms: int; event_ids: tuple[int, ...]
@dataclass(frozen=True)
class TurnDraft: participant_id: int; label: str; recording_id: int; start_ms: int; end_ms: int
                 sources: frozenset[str]; confidence: float; start_kind: str; end_kind: str
                 event_ids: tuple[int, ...]; ambiguous_name: bool; is_bot: bool; overlapping: bool
```

All times are on the Meeting_Clock. The steps run in this fixed order:

1. **Raw spans.** Caption spans come from events per block. Tile spans run from on to off; an
   open "on" at the end of the data closes at the last tick time. For legacy occurrences, one
   span per Utterance (Req 7.2).
2. **Caption over tile.** Where a caption span of A overlaps a tile span of B≠A, cut the tile
   span out (Req 7.3). Same-participant caption and tile spans are unioned, and their sources
   recorded.
3. **Recording ownership** (Req 8.12). `clock.ownership()` returns non-overlapping
   `(recording_id, start, end)` intervals; an earlier-started Recording owns its whole span and
   later ones fill the gaps. Spans are split by ownership; parts in no interval are dropped
   (Req 7.12).
4. **Snap starts**, in start order (Req 7.5, 7.7). Candidates are the onsets in
   `[s-LOOKBACK, s+500]` within the owning Recording that are ≥ the snapped end of the latest
   earlier turn of a *different* participant that doesn't overlap this span. Pick the latest;
   if there is none, the start is `raw`.
5. **Snap ends** (Req 7.6). Candidates are the offsets in `[e-500, e+LOOKAHEAD]` that are ≥ the
   start of the last region the span covers and ≤ the next different-participant snapped start.
   Pick the earliest; if there is none, the end is `raw`.
6. **Split and merge** (Req 7.8). Split at region gaps ≥ SPLIT_SILENCE inside a turn; then merge
   same-participant turns < 1000 ms apart (only within one Recording).
7. **Overlap flag** (Req 7.10). Mark turns of different participants that intersect.
8. **Confidence** (Req 7.9). 0.9 if caption and tile each cover ≥50% of the turn, 0.75 caption,
   0.6 tile; −0.2 if any boundary is `raw`; −0.2 if ambiguous; clamp to [0, 1].
9. **Unattributed regions** (Req 7.11, 7.14). Region parts > 1000 ms not covered by any turn.
10. **Sort** by `(start_ms, participant_id)`.

Why "latest onset" works for any speaking pace: the caption appears 0.5–2 s after the sentence
that triggered it began. Slow speech makes the region longer but doesn't move its onset, so the
latest onset inside the lookback window is that sentence's start.

#### 5.4 Units and transcription (Req 8, 9)

```python
@dataclass(frozen=True)
class Unit: key: str               # sha1(recording_id, send_start, send_end) — reuse key
            recording_id: int; turn_id: str | None; part: int
            start_ms: int; end_ms: int            # unpadded, Meeting_Clock (line times)
            send_start_ms: int; send_end_ms: int  # padded, Recording_Clock (clip)
            participant_id: int | None; label: str; is_bot: bool; silent: bool
```

The planner implements Req 8.1–8.7 in that order: create, merge short units, split long ones,
pad last (padding is clipped at the neighbouring turn's boundary). `silent` means the peak of
the levels over the unit is below `TRANSCRIPT_SILENCE_DBFS`.

`transcribe_units`:

- Group units by Recording in time order.
- With context enabled (`TRANSCRIPT_PROMPT_CONTEXT_CHARS > 0`), each group runs sequentially and
  groups run in parallel up to `TRANSCRIPT_LLM_MAX_CONCURRENCY`. With context disabled, all units
  run in parallel up to the limit.
- Before each unit, check: the cancel event, the cost cap (Req 11.9), and reuse — a
  `UnitResult(key, model, prompt_version)` that exists with status in (ok, empty, suspect) when
  `reuse_unit_results` is set.

The request:

```python
SpeechRequest(
    audio=audio.clip(rec, u.send_start_ms, u.send_end_ms), filename=f"{u.key}.wav",
    model=cfg.model,                                       # default "gpt-transcribe"
    prompt=render("transcribe.txt", title=m.title, speaker=u.label or "unknown speaker",
                  previous=prev_text[-cfg.context_chars:]),
    keywords=keywords.clean(participant_names(m) + cfg.keywords),   # ≤50, ≤100 chars, no <>\r\n
    languages=m.options.language_hints or cfg.language_hints,       # omitted when empty
)
```

`prompts/transcribe.txt` is a `string.Template`, for example: *"Part of a recorded meeting
"${title}". Speaker: ${speaker}. Transcribe exactly as spoken, in the language spoken; do not
translate. Previous words: ${previous}"*. Per OpenAI's guidance, the prompt describes context
and never contains instructions to invent. Caption text is never included (Req 9.6). Bot units
are skipped when `INCLUDE_BOT_SPEECH=false`.

#### 5.5 Validation (Req 10.1–10.7)

`validate.check(resp, clip_seconds, request) -> (UnitResultDraft, problems)` applies these rules
in order:

1. Require JSON with a string `text`.
2. NFC-normalize, strip `Cc` characters except `\n`/`\t`, collapse whitespace, cap at 10 000
   characters.
3. Empty text → status `empty`.
4. Language from `languages[*].code`: exactly one valid ISO 639-1 code → that code; several →
   `mixed`; none or invalid → `und`.
5. Suspect when any of these hold:
   - `words / max(clip_seconds, 1) > MAX_WORDS_PER_SECOND`
   - a regex finds a repeated n-gram (n ≥ 3) 4 or more times in a row
   - the normalized text equals the normalized prompt, the previous text or the joined keywords

   A suspect result is retried once with `prompt=None, keywords=()`. If it is still suspect, it
   is stored as `suspect`.

Provider or validation errors after the client's retries → `failed` with the reason
(Req 10.7). A failed unit never stops the job.

#### 5.6 Hindi script (Req 10.8–10.10)

Lines containing `[\u0900-\u097F]` are sent to the Text_Provider in batches of 100:
`{"lines":[{"id":…,"text":…}]}` → the same shape, using structured JSON output with temperature
0. The prompt is `transliterate.txt`: *"Write the same words in Roman (Latin) script as commonly
typed in Hinglish. Do not translate or change words."* The returned id set must equal the sent
set, or the batch is retried once and then the originals are kept, with
`script_normalized=false`. `text_original` is always stored. With `TRANSCRIPT_TEXT_MODEL` empty,
this step is skipped (Req 16.7).

#### 5.7 Line assembly (Req 12)

`assemble.lines(results, turns, cfg) -> list[LineDraft]`:

1. One line per `ok`/`suspect` result with unpadded times, the turn's participant, label, flags
   and turn id; unattributed results get "Unknown speaker".
2. Sort by `(start_ms, participant_id or MAX, unit.part)`.
3. Merge per Req 12.4: same non-null participant, both lines not overlapping, gap < 1500 ms,
   merged span ≤ 60 s. Join text with a space, set the language per Req 12.5, union
   `turn_ids`, keep the first turn id and OR the `suspect` flags.
4. Compute stats: per-attribution and per-source shares of spoken time, languages by spoken time
   (Req 13.9), and the failed ranges.

Pure and deterministic (Properties 10, 12).

### 6. Providers and LLMClient (Req 9.9, 11)

```python
class SpeechProvider(Protocol):
    name: str
    def transcribe(self, req: SpeechRequest, timeout_s: float) -> SpeechResponse: ...
class TextProvider(Protocol):
    name: str
    def complete_json(self, *, model: str, system: str, user: str, schema: dict,
                      timeout_s: float) -> TextResponse: ...

@dataclass(frozen=True)
class SpeechResponse: text: str | None; languages: tuple[str, ...]; raw: dict
@dataclass(frozen=True)
class TextResponse:   data: dict | None; raw_text: str; input_tokens: int; output_tokens: int
class ProviderError(Exception):
    status: int | None; retryable: bool; retry_after_s: float | None; auth: bool
```

**`OpenAIProvider`** wraps `openai.OpenAI(api_key=…, max_retries=0, timeout=…)`:

- **Speech:** `client.audio.transcriptions.create(model, file=(name, bytes, "audio/wav"),
  response_format="json", prompt=…, extra_body={"keywords": […], "languages": […]})`, with empty
  fields omitted and `language` never sent. Text and languages are read from `resp.model_dump()`
  (`languages` may be an extra field). **[unverified]** whether `usage` is returned; cost is
  computed from the clip seconds we send, so nothing depends on it.
- **Text:** the Responses API (or Chat Completions) with a JSON-schema response format, model
  `TRANSCRIPT_TEXT_MODEL`.
- **Error mapping:** `APIStatusError.status_code` and the `retry-after` header;
  `APITimeoutError` and `APIConnectionError` are retryable; 401/403 → `auth=True`.

**`LLMClient.call(fn, *, kind, meeting, unit_id)`:**

- a `BoundedSemaphore(MAX_CONCURRENCY)`
- up to 5 attempts for statuses {408, 409, 429, 500, 502, 503, 504}, timeouts and connection
  errors
- backoff `random.uniform(0, min(60, 2·2^n))`, or the retry-after hint capped at 300 s
- other 4xx fail at once; `auth` raises `JobAuthError`, which fails the whole job
  (`auth_failed`, Req 11.4)
- one log line per call, with the error text passed through `redact()`

**Costs:** audio = clip seconds / 60 × `AUDIO_PRICE_PER_MINUTE`; text = tokens × prices.

**Pins:** `openai==<latest at P23.6>` (GitHub listed 3.35.1 on 2026-10-18; confirm on PyPI and
run the live test before pinning).

### 7. Translation, turn check, webhooks (Req 15, 23, 24)

- **`translate` job:** the Text_Provider with `translate.txt` and schema
  `{"lines":[{"id","text"}]}`, in batches of ≤`TRANSLATION_BATCH_LINES`. Lines already in the
  target language are copied. The id-set check is done per batch, with one retry. Only a fully
  successful run is stored (`Translation` + `TranslationLine` in one transaction).
  - Transcript text may contain instruction-like words (prompt injection). The schema plus the
    id check bound the damage to wrong text in that Translation; nothing executes, and the
    original is untouched.
- **`check_turn` job:** clip = turn ± 250 ms → `SpeechProvider.transcribe` with no prompt or
  keywords (language hints kept). Similarity = `difflib.SequenceMatcher` ratio over normalized
  word lists against the joined text of the lines linked to the turn; `< 0.6` → `differs`.
  Rate limit: count of `TurnCheck` rows for the occurrence created in the last hour (Req 24.7).
- **Webhooks:**
  - `validate_url(url)`: https only; resolve with `getaddrinfo`; reject any address that is
    private, loopback, link-local, multicast, reserved or unspecified (IPv4 and IPv6, including
    IPv4-mapped IPv6), unless the host is in `WEBHOOK_ALLOWED_HOSTS`.
  - Delivery: re-resolve and connect to the validated IP with the original Host header and SNI
    (an httpx transport bound to the address), `follow_redirects=False`, 10 s timeout, 2xx =
    success.
  - Signature headers: `X-MeetBot-Event`, `X-MeetBot-Delivery` (uuid4), `X-MeetBot-Timestamp`,
    `X-MeetBot-Signature: v1=hex(hmac_sha256(secret, f"{ts}.{body}"))`.
  - Each attempt is a `WebhookDelivery` row.

### 8. Transcript_API (Req 18, 21.7, 22, 24)

New views live in `transcript_views.py` with
`authentication_classes = [TokenAuthentication, SessionAuthentication]` and
`permission_classes = [IsAuthenticated]`. Session access also requires `is_staff`, through a
small permission class. Session auth is added **per view** (not globally), so existing endpoints
keep exactly their current auth. DRF's `SessionAuthentication` enforces CSRF on unsafe methods.
`RecordingViewSet.audio` gets the same two classes so the dashboard can play audio.

| Method + path | Returns | Req |
|---|---|---|
| `GET /api/occurrences/?meeting_url=&date=&from=&to=&page=` | occurrences, newest first | 18.2 |
| `GET /api/meetings/<id>/final-transcript/?version=&lang=` | version + lines / 404 with status | 18.3 |
| `GET /api/meetings/<id>/best-transcript/?lang=` | final or captions, `source`, `final_expected` | 18.4 |
| `GET /api/meetings/<id>/processing/` | jobs, progress, unit counts | 18.5, 21.7 |
| `POST /api/meetings/<id>/reprocess/` `{reuse_unit_results}` | 202 / 409 | 14 |
| `POST /api/meetings/<id>/translations/` `{language}` | 202 / existing 200 / 400 / 503 | 15 |
| `GET /api/meetings/<id>/export/?format=txt\|md\|srt\|json&lang=&version=` | file | 22 |
| `GET /api/meetings/<id>/people/` | roster + talk stats | 24.1, 24.9 |
| `GET /api/meetings/<id>/people/<participant_pk>/turns/` | turns + checks | 24.2 |
| `GET /api/turns/<trn_id>/clip/` | WAV stream / 410 | 24.3, 24.4 |
| `POST /api/turns/<trn_id>/check/` | 202 / existing 200 / 429 | 24.5–24.7 |
| `GET /api/meetings/<id>/evidence/` | evidence JSON | 24.9 |

- **Clips** are streamed (`StreamingHttpResponse`): a generated 44-byte header, then the PCM
  range read in 64 KiB blocks. The range comes only from the stored turn, never from query
  parameters (Req 24.4).
- **Range requests:** a `RangeFileResponse` helper returns 206/416 for `RecordingViewSet.audio`,
  so `<audio>` can seek. It parses a single byte range and refuses multi-range requests.
- **Line shape everywhere:** `{seq, start_ms, end_ms, speaker, participant, is_bot, text,
  language, attribution, turn, overlapping, suspect}` plus `clock_origin` (UTC) at the top
  (Req 18.7).
- **Exports** (`exports.py`, pure):
  - TXT and MD use `[HH:MM:SS] Speaker: text`; MD escapes `*_[]<>`.
  - SRT has one cue per line with `HH:MM:SS,mmm`.
  - JSON is the API line shape plus the header.
  - File names look like `{meetcode}_{YYYY-MM-DD}_{n}_{v}_{lang}.{ext}`, run through
    `[^A-Za-z0-9._-] → _`.
  - Captions fallback names end in `_captions-draft`.
- **Pagination:** the occurrences list uses DRF `PageNumberPagination` with page size 50.
  `MeetingSerializer` is untouched.

### 9. Dashboard (Req 19–22, 24)

URLs live under `/dashboard/`, and `/` redirects there. Every view is
`login_required` + `staff_required`. `LoginView` and `LogoutView` (POST) are at
`/dashboard/login|logout/`. Templates use autoescape, never `|safe` on transcript text.

| Page | Content |
|---|---|
| `/dashboard/` | range tabs, count cards, occurrence table (title/code, date, #n, time, duration, status, bots, languages, counts), Join button |
| `/dashboard/series/<meeting_key>/` | all occurrences of one Meet code, date filter (Req 19.5) |
| `/dashboard/join/` | form → `join_meeting` (Req 20) |
| `/dashboard/meetings/<id>/` | tabs: Transcript · Captions · People · Processing · Audio; prev/next occurrence |
| `/dashboard/meetings/<id>/people/<pk>/` | turns with play, check, linked lines (Req 24.2) |
| `/dashboard/partials/{counts,running,meeting-state/<id>,progress/<id>}` | fragments for polling |

- **Counts and status** come from `dashboard/queries.py`: `annotate(...)` with `Exists` subqueries
  for a live bot, an active job, the current version's status and any utterances, and
  `Count(distinct)` for participants and speakers. One query per page, no N+1 (Req 19.2–19.4).
  "Today" and date ranges are computed in Display_Time_Zone and turned into UTC bounds.
- **`app.js`** (no framework):
  - `[data-poll="url"][data-interval]` regions fetch and swap `innerHTML`; pause on
    `document.hidden`; back off to 30 s after 3 errors.
  - The meeting page's `meeting-state` fragment carries `data-state`
    (`live|processing|final|failed`). On a change to `final`, the transcript panel is swapped and
    "Final transcript ready" is written into an `aria-live="polite"` region (Req 21.4).
  - If a newer version appears while a version is shown, a notice is displayed instead
    (Req 21.6).
- **Audio:** one `<audio controls preload="none">` per usable Recording. Line times are
  `<button data-seek-rec data-seek-ms>` elements: keyboard-focusable, they set `currentTime` and
  play (Req 19.8, 24.11).
- **Forms and actions** (Reprocess, Translate to, Evidence hold, Turn check) are POSTs with CSRF
  that redirect back with a `messages` notice. The JSON endpoints serve integrations; the
  Dashboard uses its own form views calling the same service functions.
- **Accessibility:** semantic tables with `<caption>` and `scope`, visible `:focus-visible`,
  labels on all inputs, status shown as text plus an icon, colours checked to ≥4.5:1, and a
  single column below 600 px. Full WCAG conformance needs a manual check with assistive
  technology.
- **Times:** the `|local_dt` filter renders in Display_Time_Zone with the zone abbreviation;
  `|clock` renders `start_ms` as `HH:MM:SS` (Req 25.2, 25.4).

### 10. Retention (Req 26)

`retention.run(now, dry_run) -> RetentionReport` runs from the sweeper every 24 h and from
`purge_audio [--dry-run]`.

- **Candidates:** Recordings COMPLETED/FAILED with a file present and
  `ended_at < now - AUDIO_RETENTION_DAYS`.
- **Skip** when the occurrence is ACTIVE, has a queued or running job, has `evidence_hold`, or
  (with `KEEP_UNPROCESSED`) has no `completed` version.
- **Delete:** `unlink` → `audio_deleted_at=now` (a conditional update). Rows are never deleted.
- **Clean up** `.work/<job id>/` folders older than 24 h whose job isn't running.
- **Log** one INFO summary per run (counts and bytes freed).

### 11. Configuration (Req 16)

`transcription/config.py` builds a frozen `TranscriptSettings` from Django settings, and
`problems()` returns `ConfigProblem(setting, reason)` items, the same shape as
`voice_config_problems`.

- `checks.py` registers a Django system check for ranges and `DISPLAY_TIME_ZONE` (`zoneinfo`).
  A missing API key is **not** a check error (Req 16.5); only the worker refuses to start.
- SQLite gets `OPTIONS["timeout"]=20` (fix 5).

New `.env.example` keys and defaults:

```
# Post-meeting transcription (OpenAI)
TRANSCRIPT_ENABLED=true
TRANSCRIPT_LLM_PROVIDER=openai          TRANSCRIPT_LLM_MODEL=gpt-transcribe
TRANSCRIPT_LLM_API_KEY=                 TRANSCRIPT_LLM_TIMEOUT_SECONDS=120
TRANSCRIPT_LLM_MAX_CONCURRENCY=4        TRANSCRIPT_AUDIO_PRICE_PER_MINUTE=0
TRANSCRIPT_TEXT_PROVIDER=openai         TRANSCRIPT_TEXT_MODEL=
TRANSCRIPT_TEXT_API_KEY=                TRANSCRIPT_TEXT_PRICE_IN_PER_MTOK=0  TRANSCRIPT_TEXT_PRICE_OUT_PER_MTOK=0
TRANSCRIPT_LANGUAGE_HINTS=              TRANSCRIPT_KEYWORDS=
TRANSCRIPT_HINDI_SCRIPT=roman           TRANSCRIPT_PROMPT_CONTEXT_CHARS=500
TRANSCRIPT_MAX_WORDS_PER_SECOND=6       TRANSCRIPT_SILENCE_DBFS=-50
TRANSCRIPT_UNIT_PAD_MS=200              TRANSCRIPT_UNIT_MIN_MS=700
TRANSCRIPT_UNIT_MAX_SECONDS=120         TRANSCRIPT_MAX_UPLOAD_BYTES=25165824
TRANSCRIPT_TURN_LOOKBACK_MS=3000        TRANSCRIPT_TURN_LOOKAHEAD_MS=2000  TRANSCRIPT_TURN_SPLIT_SILENCE_MS=2000
TRANSCRIPT_VAD_MARGIN_DB=10             TRANSCRIPT_VAD_HANGOVER_MS=300
TRANSCRIPT_INCLUDE_BOT_SPEECH=true      TRANSCRIPT_MAX_AUDIO_MINUTES=240  TRANSCRIPT_MAX_COST_PER_MEETING=
TRANSCRIPT_ALLOWED_LANGUAGES=en,hi,bn,ta,te,mr,gu,kn,ml,pa,ur,es,fr,de,pt,ar,ja,zh
TRANSCRIPT_DEFAULT_TRANSLATIONS=        TRANSCRIPT_TRANSLATION_BATCH_LINES=200
TRANSCRIPT_START_DELAY_SECONDS=30       TRANSCRIPT_STALE_MEETING_SECONDS=300
TRANSCRIPT_RECOVERY_INTERVAL_SECONDS=60 RECORDING_RECOVERY_GRACE_SECONDS=300
TRANSCRIPT_JOB_STALE_SECONDS=600        TRANSCRIPT_WORKER_CONCURRENCY=1
TURN_CHECK_MAX_PER_HOUR=60
# Occurrences and bots
LEAVE_WHEN_ALONE_SECONDS=120            LEAVE_WHEN_ALONE_INITIAL_SECONDS=900
MEETING_REJOIN_GRACE_SECONDS=300        TRANSCRIBER_TAKEOVER_SECONDS=60
ACTIVITY_TICK_SECONDS=0.3               MEET_TILE_SIGNAL=true
RECORDING_MIN_FREE_MB=1024              DISPLAY_TIME_ZONE=UTC
# Webhooks and retention
WEBHOOK_SIGNING_SECRET=                 WEBHOOK_ALLOWED_HOSTS=
AUDIO_RETENTION_DAYS=30                 AUDIO_RETENTION_KEEP_UNPROCESSED=true  AUDIO_EVIDENCE_HOLD_DEFAULT=true
```

Prices default to 0 (unknown) on purpose. The operator copies the current values from OpenAI's
pricing page; `gpt-transcribe` was $0.0045/min when this was written.

### 12. Security and privacy posture

- **New endpoints:** token or staff session; CSRF on session writes; no anonymous access to
  occurrences, titles, transcripts, audio, clips or evidence (Req 18.1, 18.8).
- **Secrets:** API keys and the webhook secret are never logged, returned or snapshotted
  (`redact()` runs on errors and logs; the settings snapshot uses an allow-list), checked by
  Property 16.
- **Data leaving the host:** meeting audio clips go to OpenAI, and transcript text goes to the
  text model when transliteration or translation is on. This is the intended design and is
  stated in the README so operators can decide; `TRANSCRIPT_ENABLED=false` or
  `post_process=false` keeps everything local.
- **Outbound webhooks:** the SSRF guard with pinned addresses; no transcript text in the body.
- **Rendering:** transcript and names are rendered with autoescape; downloads use safe file
  names and `Content-Disposition: attachment`.

### 13. Deployment and migrations

- **`docker-compose.yml` gains `worker`:**
  - same image, `command: ["python3", "/app/meet_bot/manage.py", "run_transcript_worker"]`
  - same `env_file`, same `DATABASE_URL`
  - the `recordings_data` volume at the **same path** `/app/meet_bot/recordings`
  - `environment: {SKIP_MIGRATIONS: "1", SKIP_COLLECTSTATIC: "1"}`
  - `depends_on: db (healthy), app (started)`
- **`docker-entrypoint.sh`** wraps `collectstatic` and `migrate` in `if [ -z "$SKIP_…" ]`.
  PulseAudio startup is harmless in the worker and stays.
- **Worker readiness:** before claiming, it loops `MigrationExecutor.migration_plan(targets)`
  until empty (5 s sleep, giving up after 10 min with exit code 3, so Compose restarts it).
- **Migrations:**
  1. `0009_occurrence_schema`: the occurrence fields on Meeting, Bot and Recording (all nullable or
     defaulted) and `MeetingAuditLog`.
  2. `0010_backfill_occurrences` (data, reversible as a no-op):
     - fill `meeting_key`
     - `occurrence_date` and `occurrence_index` from `created_at` in `DISPLAY_TIME_ZONE`
     - `started_at` from the earliest Recording, else null
     - `timing_version=1` for existing Recordings
     - where one key has several ACTIVE Meetings, keep the newest and end the others with
       `flags.merged_on_migration=true`
  3. `0011_occurrence_constraints`: a unique ACTIVE per key, and unique
     `(meeting_key, occurrence_date, occurrence_index)`.

  Models for later parts (Job, Recording fingerprint fields, FinalTranscript, SpeakerEvent,
  ParticipantPresence, UnitResult, SpeakerTurn, TranscriptLine, Translation, WebhookDelivery,
  TurnCheck) get their own numbered migrations in the task that introduces them (see
  `tasks.md`).
- **Deploy note (README):** migrate while no bots are running, because 0010 may end duplicate
  ACTIVE rows.

## Data Models

All datetimes are tz-aware UTC. Public ids use `generate_object_id`. Enum fields use
`TextChoices`.

```python
# ---- changed models -------------------------------------------------------------------
class Meeting:                                   # = one occurrence
    meeting_key        CharField(128, db_index=True)
    occurrence_date    DateField(null=True)      # Display_Time_Zone date of created_at
    occurrence_index   PositiveIntegerField(null=True)
    title              CharField(200, blank=True)
    started_at         DateTimeField(null=True)  # first admission
    reopen_count       PositiveSmallIntegerField(default=0)
    post_process       BooleanField(default=True)
    options            JSONField(default=dict)   # translate_to, language_hints, callback_urls
    flags              JSONField(default=dict)   # *_unavailable, duplicate_names, recording_skipped, merged_on_migration
    evidence_hold      BooleanField(default=True)
    current_transcript ForeignKey("FinalTranscript", null=True, on_delete=SET_NULL, related_name="+")
    Meta.constraints = [
      UniqueConstraint(fields=["meeting_key"], condition=Q(state="active"), name="one_active_occurrence_per_key"),
      UniqueConstraint(fields=["meeting_key", "occurrence_date", "occurrence_index"], name="unique_occurrence_index"),
    ]
    Meta.indexes = [Index(fields=["meeting_key", "-created_at"])]

class Bot:
    end_reason  CharField(24, choices=EndReason, blank=True)
                # never_admitted meeting_ended connection_lost alone max_duration stopped error lost_heartbeat
    promoted_at DateTimeField(null=True);  demoted_at DateTimeField(null=True)

class Recording:
    host              CharField(255, blank=True)
    sha256            CharField(64, blank=True);  hashed_bytes BigIntegerField(null=True)
    fingerprinted_at  DateTimeField(null=True)
    integrity         CharField(choices=[unknown, ok, failed], default=unknown)
    usable            CharField(choices=[unknown, yes, no], default=unknown); unusable_reason CharField(64, blank=True)
    timing_version    PositiveSmallIntegerField(default=2)
    includes_bot_audio BooleanField(default=False)
    audio_deleted_at  DateTimeField(null=True)

# ---- live evidence (append-only) -------------------------------------------------------
class SpeakerEvent:
    meeting FK(CASCADE); participant FK(SET_NULL, null); kind CharField(choices 5)
    at_ms BigIntegerField; name_seen CharField(255); block_key CharField(64, blank=True)
    bot FK(SET_NULL, null)                       # which transcriber saw it
    Meta.indexes = [Index(fields=["meeting", "at_ms"])]

class ParticipantPresence:
    meeting FK; participant FK; joined_at; left_at null; joined_before_bot Bool
    left_at_estimated Bool; source CharField(choices: panel tiles caption); bot FK(SET_NULL, null)

# ---- processing ------------------------------------------------------------------------
class Job:
    kind CharField(choices: finish_check fingerprint transcribe_meeting translate check_turn webhook)
    meeting FK(CASCADE, null); ref CharField(64, blank=True)
    status CharField(choices: queued running done failed); attempts; max_attempts
    run_after; heartbeat_at null; worker_id CharField(64, blank); progress JSON; payload JSON
    result JSON; last_error TextField(blank); created_at; started_at null; finished_at null
    Meta.constraints = [UniqueConstraint(fields=["kind", "meeting", "ref"],
                         condition=Q(status__in=["queued", "running"]), name="one_active_job")]
    Meta.indexes = [Index(fields=["status", "run_after"])]
    # NB: meeting NULL rows (global jobs) are not deduped by the unique index (NULLs are distinct);
    #     enqueue() dedups those with an explicit query inside the same transaction.

class FinalTranscript:
    object_id "ftr_"; meeting FK; version PositiveIntegerField; status; reason CharField(64)
    provider; model; prompt_version; settings_snapshot JSON; recording_ids JSON; clock_origin
    languages JSON; speaker_source (events|legacy_captions|none); speaker_timeline_available
    script_normalized; timing_legacy; failed_ranges JSON; stats JSON
    audio_seconds_sent; text_input_tokens; text_output_tokens; cost_estimate Decimal(10,4)
    created_at; completed_at null
    Meta.constraints = [UniqueConstraint(fields=["meeting", "version"], name="unique_ft_version")]

class SpeakerTurn:                               # immutable, per version
    object_id "trn_"; final_transcript FK(CASCADE); participant FK(SET_NULL, null); label
    recording FK(PROTECT); start_ms; end_ms; sources JSON; confidence Float
    start_kind; end_kind; event_ids JSON; ambiguous_name; is_bot; overlapping

class UnitResult:                                # reusable across versions
    key CharField(40); recording FK; send_start_ms; send_end_ms; model; prompt_version
    status (ok|empty|suspect|failed|silent); text; language CharField(8); reason
    audio_seconds Float; created_at
    Meta.constraints = [UniqueConstraint(fields=["key", "model", "prompt_version"], name="unique_unit_result")]

class TranscriptLine:
    final_transcript FK(CASCADE); seq; start_ms; end_ms; participant FK(SET_NULL, null)
    speaker_name; is_bot; text; text_original (blank); language CharField(8)
    attribution (turn|unknown); speaker_turn FK(SET_NULL, null); turn_ids JSON
    overlapping Bool; suspect Bool
    Meta.ordering = ["final_transcript", "seq"]; unique (final_transcript, seq)

class Translation:     final_transcript FK; language; status; reason; model; created_at; completed_at
                       unique (final_transcript, language)
class TranslationLine: translation FK(CASCADE); line FK(TranscriptLine, CASCADE); text
                       unique (translation, line)
class TurnCheck:       speaker_turn FK(CASCADE); model; text; language; similarity; differs
                       requested_by FK(User, SET_NULL, null); created_at; unique (speaker_turn, model)
class WebhookDelivery: meeting FK; job FK(SET_NULL, null); url; event; delivery_id; attempt
                       status_code null; error; created_at
class MeetingAuditLog: meeting FK; user FK(SET_NULL, null); action; detail JSON; created_at
```

`Recording` is `PROTECT`ed from turns so audio rows can't vanish under a transcript; deleting a
Meeting still cascades as today (Recording → Meeting is CASCADE, and turns go with their
transcript first).

## Correctness Properties

All properties are tested with seeded `random.Random` input grids and `subTest` (the
established pattern; no `hypothesis`).

### Property 1: Meeting key is variant-proof
For every generated URL variant of one Meet code (case, scheme, slash, query, fragment),
`meeting_storage_key` is equal; codes that differ give different keys.
**Validates: Requirements 1.13**

### Property 2: Occurrence numbering
For any sequence of creates, reopens and ends on random keys and times, indexes per (key, date)
are 1..N in creation order with no gap or duplicate, and reopen never changes an index.
**Validates: Requirements 1.14, 25.3**

### Property 3: One active occurrence
For any interleaving of join, stale-end, reopen and finish operations, at most one ACTIVE
Meeting exists per Meeting_Key.
**Validates: Requirements 1.15**

### Property 4: One transcriber
For any interleaving of joins, heartbeats, stalls, claims and demotions, an ACTIVE occurrence
has at most one live TRANSCRIBER with an open Recording.
**Validates: Requirements 2.5, 2.9**

### Property 5: Turn invariants
Speaker_Turns have `start < end`, lie in one owning Recording, are sorted, never overlap for the
same participant, and are identical for identical input.
**Validates: Requirements 7.12, 7.15**

### Property 6: Bounded snapping
No snapped boundary leaves its lookback or lookahead window, and none crosses another
participant's snapped turn.
**Validates: Requirements 7.5, 7.6, 7.7, 7.16**

### Property 7: No double coverage across recordings
For overlapping Recordings, the ownership intervals are disjoint and their union equals the
union of the Recording spans.
**Validates: Requirements 8.12**

### Property 8: Unit partition
The unpadded parts of each turn cover the turn exactly with no gap or overlap, and padding never
enters another participant's non-overlapping turn.
**Validates: Requirements 8.2, 8.11**

### Property 9: Unit_Result round trip
For every valid Unit_Result, serializing to JSON and parsing back gives an equal value.
**Validates: Requirements 10.11**

### Property 10: No loss, no mixing
Every `ok`/`suspect` result's text appears in exactly one line, and no line combines two
participants.
**Validates: Requirements 12.9**

### Property 11: Stored line order
Lines are sorted by start, `start ≤ end`, and lie within the Meeting_Clock span of the
Recordings used.
**Validates: Requirements 13.11**

### Property 12: Idempotent reprocessing
Re-running with reused Unit_Results gives equal lines.
**Validates: Requirements 14.4**

### Property 13: Translation alignment
A completed Translation has exactly the line ids of its version.
**Validates: Requirements 15.9**

### Property 14: Export round trip
The JSON export parses back to the same lines; SRT has one cue per line with non-decreasing
times; every file name matches `[A-Za-z0-9._-]+`.
**Validates: Requirements 22.4, 22.5**

### Property 15: Exclusive job claim
Two workers never both claim one job; enqueueing an active job's key returns that job.
**Validates: Requirements 6.2, 6.3**

### Property 16: No secret leaks
With sentinel secret values, no log record, `last_error`, settings snapshot, API body or
Dashboard page contains them.
**Validates: Requirements 16.2**

### Property 17: Capture failures are isolated
Any exception raised by the ActivityRecorder, RecordMix, AloneDetector or the people/activity
reads leaves captions saved, the Recording intact and the bot's cleanup complete.
**Validates: Requirements 3.12, 4.9, 4.11**

## Error Handling

| Situation | Behaviour |
|---|---|
| URL variant / second bot | same occurrence; LISTENER |
| Ghost bot keeps occurrence ACTIVE | stale after 300 s with no live bot; next join ends it and starts a new occurrence |
| Network drop, rejoin within 5 min | occurrence reopened; new Recording; new version later |
| Room empty | bots leave after 120 s (900 s before the first human); unknown count → never leave for that reason |
| Transcriber process killed | listener takes over after 60 s; old Recording recovered after 300 s + 120 s of no growth |
| Transcriber stalled, then resumes | demoted on next role check; conditional close; prefix fingerprint ignores appended bytes; overlap resolved by ownership |
| One-poll `is_in_meeting` glitch | needs 2 misses 1 s apart |
| DOM signal missing | flag on occurrence; other signals continue |
| Activity writer DB error | batch logged and dropped; captions unaffected |
| Mix sink fails | records `meet_out` only, `includes_bot_audio=false` |
| Low disk | no recording, captions continue, version `skipped low_disk` |
| WAV missing / short / fingerprint mismatch | that Recording unusable; others continue; none → `failed no_recording` |
| OpenAI 429/5xx/timeout | client retries (5) honoring retry-after; then unit `failed`; transcript `partial` |
| OpenAI 401/403 | job `failed auth_failed` at once (no wasted calls) |
| Bad keyword | dropped before the request, logged |
| Hallucinated text | retried without context; stored `suspect`, shown flagged |
| Devanagari when roman wanted, text model missing or failing | original kept, `script_normalized=false` |
| Cost or audio cap | stop sending; `partial` with reason |
| Worker crash / SIGTERM | jobs requeued; stored Unit_Results reused |
| Webhook target down / unsafe | retries then `failed`; unsafe URL refused at join and delivery |
| Two containers migrating | worker skips migrations and waits for them |

## Testing Strategy

- **Pure unit tests:** `meeting_storage_key`, occurrence indexing, the stale/reopen rules,
  `AloneDetector`, `ActivityTracker`, exit-text classification, `vad` (synthetic WAVs: tone
  bursts plus noise at known times), `turns` (ownership, snapping, split/merge, confidence),
  `units`, `validate` (each suspect rule, language mapping, keyword cleaning), `assemble`,
  `exports`, backoff math, `redact`, `validate_url` (fake resolver, IPv6 and mapped addresses).
- **Django integration tests:**
  - `join_meeting`: create, join, stale, reopen, option merge, title copy, 409/400 paths
  - takeover and demotion with two fake controllers on one DB
  - the `BotController` meeting loop with a fake adapter (scripted
    captions/activity/people/exit pages)
  - the sweeper, the job queue, and the pipeline end to end with `FakeSpeechProvider` and
    `FakeTextProvider` (scripted ok, empty, suspect then ok, 429 then ok, 401, invalid JSON)
  - translation; webhooks (fake transport); the Transcript_API (auth matrix, status codes, line
    shape, Range); Dashboard views (login redirect, staff only, CSRF, partials, status
    derivation)
  - migrations 0010/0011 on a fixture DB with duplicate ACTIVE rows
- **Property grids:** Properties 1–17.
- **Live and manual:**
  - `TRANSCRIPT_LIVE_LLM_TESTS=1` runs one real `gpt-transcribe` call on a 20 s fixture.
  - The DOM spike (P23.4) and one real recurring-meeting run (two occurrences the same day, one
    takeover) are the closing checks of their tasks.
- **Tuning tool:** `transcribe_file <wav> [--events events.json | --captions captions.json]
  [--fake] [--json]` prints regions, spans, turns and units, and the lines when a key is set.
- **Default tests stay offline:** OpenAI, `pactl`, `parec`, DNS and HTTP are faked; the suite
  never touches `db.sqlite3`.

## Rollout and Task Split

Proposed `ALL_TASKS.md` entries (P23 = this spec), each demoable and verified before the next:

1. **P23.1 Occurrences:** migrations 0009–0011, Meeting_Key lookup, `Join_Service` (stale,
   reopen, index, title, options skeleton), end reasons, exit classification, `--lang`, 2-miss
   exit, heartbeat ticks in long waits, leave-when-alone. *Demo:* two runs on one link the same
   day give occurrences #1 and #2; a killed bot's occurrence is ended by the next join.
2. **P23.2 Worker foundation:** Job_Queue, worker command, Compose `worker` with
   skip-migrations, sweeper (recovery with growth check, stale, fingerprint prefix,
   finish_check). *Demo:* kill a bot; the recording is recovered and fingerprinted; a
   `transcribe_meeting` job is queued.
3. **P23.3 Roles:** capture sink for all bots, unified loop, takeover and demotion, RecordMix,
   low-disk guard. *Demo:* kill the transcriber; a listener takes over and records.
4. **P23.4 Live capture:** DOM spike, `read_activity`/`read_people`, ActivityTracker/Recorder,
   presence. *Demo:* a real Meet produces events and presence.
5. **P23.5 Turns without a model:** audio reader, VAD, turn builder, unit planner,
   `transcribe_file --fake`. *Demo:* turns and units printed for a real recording.
6. **P23.6 OpenAI transcription:** providers, LLMClient, validation, transliteration, assembly,
   save and versions, reprocess, backfill, live test, `openai` pin. *Demo:* a final transcript
   for a real Hinglish meeting.
7. **P23.7 API:** occurrences, final/best/processing, reprocess, translations, webhooks, join
   options and response, exports.
8. **P23.8 Dashboard:** home, series, join form, meeting page, progress and live→final, audio
   with Range, downloads.
9. **P23.9 Evidence and retention:** People and person pages, clips, turn checks, evidence
   export, evidence hold, retention.

Docs (README, AGENTS.md, `.env.example`, Compose) are updated inside the task that adds each
piece.

## Open Questions

1. **Text model** for transliteration and translation: chosen at P23.6 from OpenAI's model page.
   There is no default on purpose (Req 16.7).
2. **Dashboard roles:** staff only. A read-only viewer group can be added later.
3. **Hinglish quality of `gpt-transcribe`:** measured at P23.6 on real recordings with
   `transcribe_file`. If it's weak, a Gemini/`gpt-audio` chunk mode is the documented fallback
   (backlog).
