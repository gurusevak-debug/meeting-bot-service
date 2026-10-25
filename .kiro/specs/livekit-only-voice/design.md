# Design Document: livekit-only-voice

## Overview

The bot gets exactly one way to speak: the LiveKit bridge to the Cygnus voice agent. The caption → LLM → TTS path (`bots/ai/`, `bots/tts/`, `AIResponder`, turn-taking, the proactive opening) is deleted. Caption scraping stays, and its only job is to save the meeting transcript.

Most of the audio path already exists, uncommitted, in `bots/livekit_bridge/`. This design reshapes that code rather than replacing it. The main changes:

- **Token sources.** `self` mode mints locally, as today. A new `cygnus` mode calls the Cygnus token endpoint, so the bot host doesn't need the LiveKit secret.
- **Up-front checks.** The voice config is validated before any database row exists (HTTP 503 or a CLI error). Only one live speaking bot is allowed per meeting URL (HTTP 409 or a CLI error).
- **Voice status.** The bridge reports its state to `Bot.settings["voice"]` through a thread-safe writer.
- **Cleanup.** A simpler `BotController.run()` whose cleanup steps all run even when one of them fails.
- **One migration (0007)** that drops the four fields only the old path used.

Port 8000 is not on the audio path. The Cygnus Django backend there only issues tokens in `cygnus` mode. Audio moves between the bot and the Cygnus worker through a LiveKit room.

Verified against: `bot_controller.py`, `livekit_bridge/{bridge,config,tokens,pulse}.py`, `ai_responder.py`, `turn_taking.py`, `transcript_store.py`, `closed_caption_manager.py`, `models.py`, `serializers.py`, `views.py`, `launch_bot.py`, `run_bot.py`, `google_meet_adapter.py`, `settings.py`, `requirements.txt`, migrations 0003/0006, `scripts/livekit_smoketest/{common,tokens}.py`. Anything not verified is marked **[unverified]**.

## Architecture

### Audio and transcript paths

```mermaid
flowchart LR
    subgraph BotProcess["One bot process (run_bot / launch_bot)"]
        Chrome["Chrome on Xvfb<br/>(Google Meet)"]
        CS["meet_out_&lt;id&gt;<br/>null sink (Capture_Sink)"]
        VM["vmic_&lt;id&gt; null sink<br/>→ vmic_&lt;id&gt;_mic remap source"]
        Parec["parec 48 kHz mono s16"]
        Pacat["pacat per agent track"]
        Bridge["LiveKitBridge<br/>(asyncio daemon thread)"]
        TS["TokenSource<br/>self | cygnus"]
        Talk["Talk_In websocket<br/>(AudioInjector pacat 16 kHz)"]
        Captions["read_captions → CaptionTracker →<br/>ClosedCaptionManager → TranscriptStore"]
        VSW["VoiceStatusWriter<br/>(queue + DB thread)"]
    end
    LK[("LiveKit room")]
    Cygnus["Cygnus worker<br/>STT → workflow → TTS"]
    CygAPI["Cygnus backend :8000<br/>livekit-web-token"]
    DB[("Postgres / SQLite<br/>Participant, Utterance, Bot.settings")]

    Chrome -- "PULSE_SINK" --> CS --> Parec --> Bridge -- "track 'meet-audio'" --> LK --> Cygnus
    Cygnus -- "agent tracks (minus hold-music, thinking-filler)" --> LK --> Bridge --> Pacat --> VM
    Talk --> VM
    VM -- "PULSE_SOURCE (mic)" --> Chrome
    TS -. "cygnus mode only" .-> CygAPI
    Bridge --> TS
    Bridge -- "on_state" --> VSW --> DB
    Chrome -- "caption DOM (Transcriber only)" --> Captions --> DB
```

The bridge only ever reads `meet_out_<id>.monitor`, never anything under `vmic_<id>`, so the agent can't hear itself (Req 5.7). Meet does not play a participant's own mic back to them, so the agent's voice never reaches `meet_out_<id>` either.

### Bot lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (API / CLI)
    participant V as join view / launch_bot
    participant E as elect_and_create_bot
    participant P as run_bot process (BotController)
    participant A as GoogleMeetAdapter
    participant B as LiveKitBridge
    participant S as VoiceStatusWriter
    participant LK as LiveKit + Cygnus

    C->>V: join(can_speak=true)
    V->>V: voice_config_problems()  (503 / CommandError if any)
    V->>E: elect_and_create_bot(url, name, can_speak)
    E->>E: atomic + per-URL lock; live speaking bot? → SpeakingBotConflict (409)
    E-->>V: Bot row (role by transcriber rule)
    V->>P: spawn run_bot (API) / run in-process (CLI)
    P->>P: create vmic_<id>; create meet_out_<id> (fail → voice=unavailable)
    P->>A: start(output_sink=meet_out_<id>) → Chrome unmuted
    P->>A: join(); wait until is_in_meeting()
    Note over P: lobby: no token request, no LiveKit connection
    P->>P: on admitted: ensure_unmuted, flag_bot_participant
    P->>B: start(token_source, on_state=S.publish)
    B->>S: connecting
    B->>LK: fetch credentials, connect, publish meet-audio
    B->>S: connected
    LK-->>B: agent tracks → pacat → vmic
    loop until left / max_seconds
        P->>A: read_captions (Transcriber) + heartbeat
    end
    P->>B: stop() (≤15 s)
    B->>S: stopped
    P->>P: unload meet_out, stop audio server (unload vmic), stop screen
    P->>P: flush captions; adapter.leave(); S.close(); finish (ENDED/FAILED)
```

## Components and Interfaces

### 1. Token source (`bots/livekit_bridge/token_source.py`, new, no Django)

```python
@dataclass(frozen=True)
class LiveKitCredentials:
    url: str
    token: str = field(repr=False)        # never printed
    room: str
    identity: str

class TokenError(Exception):
    """Credential failure. The message names the failure kind and never contains secrets or bodies."""
    def __init__(self, kind: str, status: int | None = None, detail: str = "") -> None: ...
    # kind ∈ {"http_status", "invalid_body", "missing_field", "unreachable", "timeout", "reserved_identity"}

class TokenSource(Protocol):
    async def fetch(self) -> LiveKitCredentials: ...

class SelfMintedTokenSource:
    def __init__(self, *, url: str, api_key: str, api_secret: str,
                 bot_object_id: str, voice_integration_id: str = "") -> None: ...
    async def fetch(self) -> LiveKitCredentials:
        # room = f"meet-{bot_object_id}", identity = f"meetbot-{bot_object_id}"
        # wraps the existing tokens.mint_token() (1 h TTL, join/publish/subscribe/data,
        # can_update_own_metadata=True, metadata only when voice_integration_id is set)

class CygnusTokenSource:
    PATH = "/api/v1/chat/voice-assistant/livekit-web-token"
    TIMEOUT_SECONDS = 20.0
    def __init__(self, *, api_url: str, api_key: str, voice_integration_id: str,
                 transport: httpx.AsyncBaseTransport | None = None) -> None: ...
    async def fetch(self) -> LiveKitCredentials: ...

def token_source_for(config: "BridgeConfig", bot_object_id: str) -> TokenSource: ...
```

`CygnusTokenSource.fetch` ports `scripts/livekit_smoketest/tokens.py::fetch_cygnus_token`, but raises `TokenError` where that script calls `SystemExit`:

- It uses `httpx.AsyncClient(timeout=httpx.Timeout(20.0), transport=transport)`. The `transport` parameter is the test seam for `httpx.MockTransport`.
- `voice_integration_id` is sent as an int when it is all digits, as the smoke test already does.
- Failures map to `TokenError` kinds as follows (Req 7.4):

| Failure | Kind |
|---|---|
| `httpx.TimeoutException` | `timeout` |
| `httpx.ConnectError` and other `httpx.TransportError` (DNS, TLS) | `unreachable` |
| non-2xx response | `http_status` (status code included) |
| body isn't JSON, or isn't a JSON object | `invalid_body` |
| `url`, `token`, `room` or `identity` missing, or not a non-empty string | `missing_field` (field name included) |

- `identity == "human_agent"` raises `reserved_identity` (Req 7.7).
- The error text never includes the response body, the API key or the token.

`SelfMintedTokenSource` checks the reserved identity too, through the existing `mint_token` `ValueError`, which it converts to `TokenError("reserved_identity")`.

Both sources are called once per connect attempt and cache nothing (Req 7.6).

### 2. Bridge configuration (`bots/livekit_bridge/config.py`, changed)

Removed: `VOICE_MODE_*`, `VOICE_MODES` and `voice_mode()`.

Added:

```python
TOKEN_MODES = ("self", "cygnus")

@dataclass(frozen=True)
class ConfigProblem:
    setting: str          # e.g. "LIVEKIT_API_SECRET"
    reason: str           # e.g. "is empty"; never contains a value

@dataclass(frozen=True)
class BridgeConfig:
    token_mode: str
    url: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    cygnus_api_url: str = ""
    cygnus_api_key: str = field(default="", repr=False)
    voice_integration_id: str = ""
    excluded_tracks: frozenset[str] = frozenset(DEFAULT_EXCLUDED_TRACKS)
    playback_latency_ms: int = 100
    set_call_active: bool = False
    # fixed tuning, unchanged: max_reconnects=5, backoff 1 s..30 s, stable_seconds=60,
    # stats_interval_seconds=10, agent_join_warn_seconds=30

    @classmethod
    def from_settings(cls) -> "BridgeConfig": ...
    def problems(self) -> list[ConfigProblem]: ...
    def secret_values(self) -> tuple[str, ...]:   # for redaction (api_secret, cygnus_api_key)

def voice_config_problems() -> list[ConfigProblem]:
    """Req 4: the single entry point used by the join view and launch_bot."""
    return BridgeConfig.from_settings().problems()

def reconnect_delay(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """min(base * 2**(attempt-1), cap). Pure, so Req 6.5 can be tested exhaustively."""
```

`problems()` rules (Req 4.2–4.4, 4.9):
- `token_mode` is trimmed and lowercased. If it isn't `self` or `cygnus` (this includes an empty string), the result is `[ConfigProblem("TOKEN_MODE", "must be 'self' or 'cygnus'")]` and nothing else is checked. If `TOKEN_MODE` is unset, the settings default `"self"` applies.
- In `self` mode:
  - `LIVEKIT_URL` goes through the existing `url_problem()`.
  - `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` must be non-empty after `.strip()`.
- In `cygnus` mode:
  - `CYGNUS_API_URL` must be `http` or `https` with a host.
  - `CYGNUS_API_KEY` and `VOICE_INTEGRATION_ID` must be non-empty after `.strip()`.
  - The `LIVEKIT_*` settings are not checked.
- In either mode, `LIVEKIT_PLAYBACK_LATENCY_MS` must be greater than 0.
- Every problem found is returned, not only the first.

### 3. LiveKit bridge (`bots/livekit_bridge/bridge.py`, changed)

```python
BridgeState = Literal["connecting", "connected", "reconnecting", "gave_up", "stopped"]
StateCallback = Callable[[BridgeState, str], None]   # (state, last_error); must be non-blocking

class LiveKitBridge:
    def __init__(self, config: BridgeConfig, *, bot_object_id: str, capture_monitor: str,
                 playback_sink: str, token_source: TokenSource,
                 on_state: StateCallback | None = None) -> None: ...
    def start(self) -> None: ...
    def stop(self, timeout: float = 15.0) -> None: ...
```

Changes to the existing code:

- **Credentials.** `_session()` calls `creds = await self._token_source.fetch()` in place of `mint_token(...)`. It connects with `creds.url` and `creds.token`, and keeps `creds.room` and `creds.identity` for logs. `self.room_name` and `self.identity` become per-session values. A `TokenError` is logged and counted as a failed attempt, which the existing reconnect loop already does for any `Exception`. Its kind goes into `last_error` (Req 7.5).
- **State changes** go through `_emit(state, error="")`:
  - `connecting` before each fetch.
  - `connected` after the track is published.
  - `reconnecting` before each backoff wait.
  - `gave_up` when the reconnect budget is used up.
  - `stopped` in `_main`'s exit path.
  - `stopped`, with error `crashed: <ExcType>`, from `_thread_main` if `asyncio.run` raises (Req 6.4).

  `_emit` sanitizes the error with `redact(text, config.secret_values() + (current token,))` and cuts it to 500 characters. It then calls `on_state` inside `try/except Exception` and logs any failure. A broken callback never breaks the bridge.
- **Backoff.** It uses `reconnect_delay(failures, cfg.backoff_base_seconds, cfg.backoff_max_seconds)`. The rest of the loop is unchanged: at most 5 attempts, a reset after 60 s connected, and the wait is abandoned on stop.
- **`set_call_active`.** It only runs when `config.token_mode == "self"`. In `cygnus` mode with the flag on, the bridge logs one WARNING per bridge instance (one bridge per process) and makes no attempt (Req 7.8, 7.9).
- **Unsubscribe.** A new `track_unsubscribed` handler cancels the matching `_play_track` task. Tasks are kept in `dict[str, asyncio.Task]` keyed by `publication.sid`. Cancelling closes the `AudioStream` and drops that track's `pacat` through `ManagedProcesses`. The stream is expected to end on unsubscribe without this change **[unverified for livekit 1.1.14]**. The handler makes the 2 s bound in Req 5.11 explicit either way.
- **No ORM access.** The bridge never touches Django. `on_state` is the only way out of the bridge thread.

### 4. Voice status writer (`bots/bot_controller/voice_status.py`, new)

Two threads in the same process write `Bot.settings`: the controller (the `live` and `talk` keys, in `_start_screen_stream` and `_start_audio_server`) and the bridge (`voice`). Today the controller does `self.bot.settings = {...}; save(update_fields=["settings"])` from an in-memory copy. A bridge write in between would be lost, or would overwrite the controller's.

Nothing else writes `Bot.settings`. The API is read-only for it: `views.live` and `views.talk` only read. So a lock inside the process is enough to rule out lost updates, on both SQLite and Postgres.

```python
_SETTINGS_LOCK = threading.Lock()

def merge_bot_setting(bot_pk: int, key: str, value: dict) -> dict:
    """Read-modify-write one top-level key of Bot.settings, serialized per process.

    Reads the current JSON from the DB under the lock, so it never clobbers keys written
    by another thread. Returns the merged dict.
    """
    with _SETTINGS_LOCK:
        current = Bot.objects.filter(pk=bot_pk).values_list("settings", flat=True).first() or {}
        merged = {**current, key: value}
        Bot.objects.filter(pk=bot_pk).update(settings=merged, updated_at=timezone.now())
        return merged

class VoiceStatusWriter:
    """Queues bridge state changes and writes them to Bot.settings['voice'] on its own thread.

    publish() is non-blocking, safe from the asyncio thread, and ORM-free
    (avoids SynchronousOnlyOperation). The writer thread calls close_old_connections()
    before each write and logs, without re-raising, any DB failure (Req 6.13).
    """
    def __init__(self, bot_pk: int, bot_object_id: str) -> None: ...
    def start(self) -> None: ...
    def publish(self, state: str, last_error: str = "") -> None: ...
    def close(self, timeout: float = 2.0) -> None:   # drain queue, then stop the thread
```

The controller's `_start_screen_stream` and `_start_audio_server` switch to `merge_bot_setting(...)` and then refresh `self.bot.settings` from the returned value. `unavailable` is published by the controller itself.

Voice_Status shape (Req 6.8, 8.5):

```json
{"state": "connected", "last_error": "", "updated_at": "2026-10-19T10:00:00+00:00"}
```

Writes go through a queue drained by one thread, so the latency is a single DB write, well under the 2 s budget.

### 5. Speaking-bot claim (`bot_controller.py::elect_and_create_bot`, plus `models.py`)

```python
class SpeakingBotConflict(Exception):
    def __init__(self, existing_object_id: str) -> None: ...

# models.py
class Meeting:
    def live_bots(self) -> QuerySet["Bot"]:
        """READY/JOINING/JOINED with a heartbeat within HEARTBEAT_TIMEOUT_SECONDS."""
    def has_active_transcriber(self) -> bool:   # rewritten on top of live_bots(); same behavior
    def live_speaking_bot(self) -> "Bot | None":
        return self.live_bots().filter(can_speak=True).order_by("created_at").first()

@transaction.atomic
def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot",
                         can_speak: bool = False) -> Bot:
    _lock_meeting_url(meeting_url)               # serializes all creators for this URL
    meeting, _ = Meeting.objects.get_or_create(meeting_url=meeting_url, state=Meeting.State.ACTIVE)
    if can_speak and (existing := meeting.live_speaking_bot()) is not None:
        raise SpeakingBotConflict(existing.object_id)
    role = Bot.Role.LISTENER if meeting.has_active_transcriber() else Bot.Role.TRANSCRIBER
    return Bot.objects.create(meeting=meeting, name=name, role=role,
                              can_speak=can_speak, last_heartbeat=timezone.now())
```

Race safety (Req 3.5). A `select_for_update()` on the Meeting row isn't enough by itself, because the first two requests for a new URL have no row to lock yet: both would `get_or_create` and could create two ACTIVE meetings. `_lock_meeting_url` takes a lock on the URL itself:

- **PostgreSQL:** `SELECT pg_advisory_xact_lock(%s)` with a stable signed 64-bit key, `int.from_bytes(sha256(url).digest()[:8], "big", signed=True)`. The lock is held until the surrounding `atomic()` commits or rolls back.
- **SQLite:** a no-op inside the function. Instead, `settings.py` sets `DATABASES["default"]["OPTIONS"]["transaction_mode"] = "IMMEDIATE"` when the engine is SQLite (Django ≥ 5.1; the project pins 5.1.14). Every `atomic()` block then starts with `BEGIN IMMEDIATE`, which takes the single writer lock before the existence checks run. Concurrent creators run one at a time, and the waiting ones block for up to the SQLite `timeout` (Django default 5 s).
- **Other vendors:** not supported. The function raises `NotImplementedError` so a new backend can't run without this protection.

`can_speak=False` requests skip the conflict check (Req 3.8). The role rule is unchanged and doesn't depend on `can_speak` (Req 3.7).

### 6. Join API and serializers (`serializers.py`, `views.py`)

```python
class JoinRequestSerializer(serializers.Serializer):
    meeting_url = serializers.CharField(max_length=2048)              # validate_meeting_url unchanged
    name = serializers.CharField(max_length=255, required=False, default="Meet Bot")
    max_seconds = serializers.IntegerField(required=False, default=3600, min_value=10, max_value=86400)
    can_speak = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict) -> dict:
        if "system_prompt" in self.initial_data:      # key presence, any value incl. null/""
            raise serializers.ValidationError(
                {"system_prompt": "Not supported: the prompt is configured in the Cygnus workflow."})
        return attrs

class BotSerializer(serializers.ModelSerializer):
    meeting = serializers.CharField(source="meeting.object_id", read_only=True)
    voice = serializers.SerializerMethodField()
    class Meta:
        fields = ["object_id", "meeting", "name", "role", "state",
                  "created_at", "updated_at", "can_speak", "voice"]
    def get_voice(self, bot: Bot) -> dict:
        if not bot.can_speak:
            return {}
        voice = (bot.settings or {}).get("voice") or {}
        return {k: voice[k] for k in ("state", "last_error", "updated_at") if k in voice}
```

Other unknown keys are ignored, as DRF does by default. Only `system_prompt` is rejected explicitly, because older clients may still send it (Req 8.3). An empty `name` already fails, since `CharField` has `allow_blank=False` by default (Req 8.1). `get_voice` copies only the three known keys, so nothing else stored under `voice` can leak (Req 8.6).

`BotViewSet.join` flow:
1. `serializer.is_valid(raise_exception=True)`. A failure returns 400.
2. If `data["can_speak"]`:
   - Run `problems = voice_config_problems()`.
   - If there are problems, log one ERROR naming the settings and return 503 with `{"detail": "Voice is not configured.", "problems": [{"setting", "reason"}, ...]}` (Req 4.5, 4.10).
3. Call `elect_and_create_bot(url, name, can_speak=...)`. On `SpeakingBotConflict` return 409 with `{"detail": "Meeting already has a speaking bot.", "speaking_bot": "<object_id>"}`.
4. `spawn_bot_process`, then the 201 response, unchanged.

Authentication is unchanged: `IsAuthenticated` plus `TokenAuthentication` (Req 8.8).

### 7. `launch_bot` command

- Adds `parser.add_argument("--can-speak", action="store_true")`.
- `handle` runs the same `voice_config_problems()` check first when `--can-speak` is set. On failure it logs one ERROR and raises `CommandError` listing `SETTING: reason` lines. Django prints `CommandError` to stderr and exits with status 1 (Req 4.6).
- It then calls `elect_and_create_bot(..., can_speak=options["can_speak"])` and maps `SpeakingBotConflict` to `CommandError`.
- Both checks run before any row is created and before Chrome starts.
- `run_bot` is unchanged: it reads `can_speak` from the row.

### 8. Google Meet adapter

`start()` keeps only two branches, and the `from django.conf import settings` import goes away:

```python
if self.output_sink:
    os.environ["PULSE_SINK"] = self.output_sink      # speaking bot: Chrome unmuted (Req 5.2)
else:
    options.add_argument("--mute-audio")            # non-speaking bot (Req 5.3)
```

### 9. Bot controller (`bot_controller.py`)

Removed: the `AIResponder` and `register_self_participant` imports, `voice_mode`, `_ai_responder`, `_voice_mode`, `_livekit_mode()` and `_run_stt_loop()`.

```python
def run(self) -> None:
    adapter = self._adapter_factory()
    try:
        self._set_state(Bot.State.JOINING); self._heartbeat()
        self._start_virtual_mic()                 # vmic for every media bot (Talk_In needs it)
        self._prepare_voice(adapter)              # speaking bots: meet_out_<id> or voice=unavailable
        adapter.start(); adapter.join()
        self._set_state(Bot.State.JOINED)
        self._start_screen_stream(adapter); self._start_audio_server()
        if self.bot.role == Bot.Role.TRANSCRIBER: self._transcribe(adapter)
        else: self._listen(adapter)
    except Exception:
        logger.exception(...); self._debug_screenshot(adapter, "failed")
        self._set_state(Bot.State.FAILED); raise
    finally:
        self._cleanup(adapter)

def _cleanup(self, adapter) -> None:
    """Every step runs even if an earlier one raises (Req 5.10, 5.12, 2.5)."""
    for step in (self._stop_livekit_bridge,      # ≤15 s, before its sinks go away (Req 5.9)
                 self._remove_capture_sink,      # meet_out_<id>
                 self._stop_audio_server,        # AudioInjector.stop() unloads vmic + remap
                 self._stop_screen_stream,
                 self._save_final_captions,      # before the final state (Req 2.5)
                 adapter.leave,
                 self._close_voice_status,       # drain; ensure a terminal voice state (Req 6.14)
                 self._finish):                  # ENDED unless FAILED
        try:
            step()
        except Exception:
            logger.exception("Bot %s: cleanup step %s failed", self.bot.object_id, step.__name__)

def _on_admitted(self, adapter) -> None:
    """Shared by _transcribe and _listen; runs once, the first time is_in_meeting() is True."""
    self._debug_screenshot(adapter, "in_meeting")
    adapter.ensure_unmuted()
    if self.bot.can_speak:
        flag_bot_participant(self.meeting, self.bot.name)     # Req 2.7, 2.8
        self._start_livekit_bridge()                          # exactly once (Req 6.1)
```

- **`_prepare_voice`** runs only when `can_speak` and `enable_media` are both true:
  1. Start a `VoiceStatusWriter`.
  2. Rebuild `BridgeConfig.from_settings()`. If `problems()` isn't empty (the env changed after the API check), publish `unavailable` with the problem setting names.
  3. If there's no vmic, publish `unavailable` with "virtual mic vmic_<id> could not be created".
  4. Otherwise create the `NullSink`. On failure, publish `unavailable` with "capture sink meet_out_<id> could not be created" (Req 6.9).
  5. On success set `adapter.output_sink`.
- **`_start_livekit_bridge`** builds `token_source_for(config, object_id)` and starts the bridge with `on_state=self._voice_status.publish`. Any exception is logged and the bot carries on transcript-only.
- **`_close_voice_status`:**
  - If the last state published isn't one of `stopped`, `gave_up` or `unavailable` (for example, the bridge thread didn't finish within 15 s), it publishes `stopped` with "bridge did not stop in time".
  - It then calls `close()`.
- **`_transcribe`** after admission:
  - It calls `captions_on = adapter.enable_captions()`.
  - If that is `False`, it logs one ERROR (`"Bot %s: captions could not be enabled; no transcript will be saved"`) and runs the same heartbeat-only loop as `_listen` (Req 2.11).
  - There is no STT branch (Req 2.10).
- Lobby behavior is unchanged: `_wait_until_in_meeting` loops until the bot is admitted or the deadline passes. The bridge and token source aren't touched before admission, so a bot that is never admitted makes zero connect attempts (Req 6.2, 6.3).

### 10. Transcript participant flagging (`transcript_store.py`)

The flagging logic moves out of the deleted modules (`ai_responder.register_self_participant`, `turn_taking.mark_bot_participant`):

```python
def flag_bot_participant(meeting: Meeting, display_name: str) -> Participant:
    """Idempotent: mark every participant named like the bot as is_bot; create one if none."""
    with transaction.atomic():
        matches = Participant.objects.filter(meeting=meeting).filter(
            Q(full_name=display_name) | Q(uuid=display_name))
        if matches.exists():
            matches.update(is_bot=True)
            return matches.first()
        participant, _ = Participant.objects.get_or_create(
            meeting=meeting, uuid=display_name,
            defaults={"full_name": display_name, "is_bot": True})
        return participant
```

Req 2.9 covers a speaking bot that is a LISTENER while another process transcribes. In that case the Transcriber's `TranscriptStore` can't know the speaking bot's name from memory. So `TranscriptStore.save_utterance` sets `is_bot=True` whenever it creates a new `Participant` whose `full_name` matches a speaking bot in the meeting:

```python
is_bot = Bot.objects.filter(meeting=self.meeting, can_speak=True, name=full_name).exists()
```

That is one cheap query per new participant, never per utterance. Existing rows are already covered by `flag_bot_participant` at admission.

`ClosedCaptionManager._save_ready` wraps each `_save(entry)` in `try/except Exception`:
- During `flush=True` it logs `source_uuid` and the bot, then carries on with the next entry (Req 2.6).
- During `process()` it logs and leaves the entry unsaved, so it is retried on the next poll.

No other finalize or dedup rule changes (Req 2.3).

## Data Models

### Migration `0007_remove_voice_loop_fields.py`

Created with `makemigrations bots` after the model edits. It contains four `RemoveField` operations:
- `meeting.active_responder_turn` (added in 0003)
- `meeting.active_responder` (added in 0003)
- `meeting.opening_done` (added in 0006)
- `bot.system_prompt` (added in 0005)

It depends on `('bots', '0006_remove_bot_opening_done_meeting_opening_done')`. Migrations 0001–0006 are not touched.

A column drop keeps every row and its other values on both SQLite (Django rebuilds the table and copies the data) and Postgres (`ALTER TABLE DROP COLUMN`). That covers Req 1.8 and 1.9. A migration test checks it (see Testing strategy).

### Kept as-is

- `Bot.can_speak`: same field, new meaning ("bridges to the Cygnus agent").
- `Bot.settings` JSON: now holds `live`, `talk` and `voice`.
- `Utterance.Source`: `closed_caption`, `deepgram`, `whisper`. The STT choices stay so rebuilding P20 later needs no schema change, and removing a choice would only mean an extra no-op migration.
- `Participant` and `Utterance`: unchanged.

## Removal inventory

| Kind | Remove | Notes |
|---|---|---|
| Packages | `bots/ai/` (all), `bots/tts/` (all), `bots/stt/` (all) | `bots/stt/` is deleted rather than left unused (see note below) |
| Modules | `bots/bot_controller/ai_responder.py`, `bots/bot_controller/turn_taking.py` | flagging moved to `transcript_store.flag_bot_participant` |
| Tests | `test_ai_provider.py`, `test_ai_responder.py`, `test_tts_provider.py`, `test_tts_fallback.py`, `test_turn_taking.py`, `test_system_prompt.py`, `test_cygnus.py`, `test_stt.py` | `test_stt.py` goes with `bots/stt/` |
| Test edits | `test_livekit_wiring.py`: drop `CaptionsModeTests` and every `VOICE_MODE` / `STT_PROVIDER` override. `test_talk_permission.py` and `test_bot_controller.py`: replace `AIResponder` assertions with bridge assertions. `test_join_api.py`: `system_prompt` → 400 | exact edits are decided when the files are read during implementation |
| Settings | `AI_RESPONSE_PROVIDER`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `TTS_PROVIDER`, `GEMINI_TTS_MODEL`, `GEMINI_TTS_VOICE`, `TURN_SILENCE_SECONDS`, `TTS_FALLBACK_PROVIDERS`, `OPENAI_API_KEY`, `OPENAI_TTS_MODEL`, `OPENAI_TTS_VOICE`, `DEEPGRAM_API_KEY`, `DEEPGRAM_TTS_MODEL`, `STT_PROVIDER`, `DEEPGRAM_STT_MODEL`, `WHISPER_MODEL`, `STT_CHUNK_SECONDS`, `CYGNUS_BASE_URL`, `CYGNUS_WORKFLOW`, `CYGNUS_MOBILE_NUMBER`, `CYGNUS_AUTH_TOKEN`, `CYGNUS_COOKIE`, `VOICE_MODE` | all verified in `settings.py`. The STT ones go with `bots/stt/` |
| Settings added | `CYGNUS_API_URL` (default `""`), `CYGNUS_API_KEY` (default `""`); SQLite `OPTIONS.transaction_mode="IMMEDIATE"` | `TOKEN_MODE` comment updated to "self or cygnus" |
| `.env.example` | the same keys as the Settings row, plus the Cygnus HTTP provider and P13/P14/P19/P20 sections | replaced by one LiveKit voice section (see Docs) |
| `requirements.txt` | `google-genai==2.14.0` | only imported by `bots/ai/gemini.py` and `bots/tts/gemini.py` (verified by grep). `httpx` stays for `CygnusTokenSource`. `websockets` stays for `AudioInjector` |
| Code paths | `BotController._run_stt_loop`; the STT branch in `GoogleMeetAdapter.start`; the `system_prompt` serializer field and its `validate()`; the `system_prompt=` arg to `elect_and_create_bot` in `views.join` | |

Why `bots/stt/` is deleted rather than kept unused: Req 2.10 already bans it at runtime, and the code doesn't work (it records from `meeting_audio_<name>.monitor`, a sink nothing creates). Leaving it would keep its settings, `.env` entries and `test_stt.py` alive for no runtime use. Git history keeps it for P20, which has to be rebuilt on `meet_out_<id>` anyway (Decision 6).

## Correctness Properties

*A property is a statement that should hold for every valid execution of the system. Each one below links to the requirements it checks and says how it is tested.*

### Property 1: At most one live speaking bot per meeting

*For any* sequence of create, end and heartbeat-expiry operations on one meeting URL, at most one Live_Bot with `can_speak=True` exists afterwards. Requests with `can_speak=False` never fail with a conflict.

**Validates: Requirements 3.1, 3.2, 3.5, 3.6, 3.8**

Test: seeded generated sequences (200 sequences of 1–15 operations) against the real ORM, plus a threaded concurrency test that runs only on Postgres.

### Property 2: Role is independent of can_speak

*For any* meeting state, a request with `can_speak=True` and a request with `can_speak=False` are assigned the same role.

**Validates: Requirements 3.7**

Test: generated meeting states.

### Property 3: Speaking does not change the transcript

*For any* caption event sequence replayed with the same clock, the `Utterance` rows saved by a speaking Transcriber equal those saved by a non-speaking one. This holds whatever the bridge state: not started, connected, gave_up or crashed.

**Validates: Requirements 2.4**

Test: generated caption sequences with a fake clock, crossed with fake bridge behaviours.

### Property 4: Every exit path leaves no PulseAudio modules

*For any* exit path (normal leave, never admitted, exception during join or in the loop, `max_seconds`, bridge failing to start, bridge giving up), combined with any single cleanup step raising, the fake `pactl` ledger shows zero loaded modules for the bot. The final bot state is ENDED or FAILED, written after the captions are flushed.

**Validates: Requirements 5.9, 5.10, 5.12, 2.5**

Test: parametrized over exit paths × the failing cleanup step.

### Property 5: Secrets never leak

*For any* generated secret values (`LIVEKIT_API_SECRET`, `CYGNUS_API_KEY`, minted or issued tokens) and any failure path, none of the values appear in captured logs, Voice_Status, `TokenError` text, `ConfigProblem` text or API responses.

**Validates: Requirements 4.7, 6.10, 7.4, 8.6**

Test: random secrets injected into every failure path, with assertions on all captured output.

### Property 6: Reconnect backoff is bounded

*For any* attempt number n ≥ 1, `reconnect_delay(n)` equals `min(2^(n−1), 30)`. *For any* run of consecutive failures, the bridge makes at most 6 failing attempts (1 + 5 retries), then emits `gave_up` exactly once. A session that stays connected for 60 s or more resets the count.

**Validates: Requirements 6.5, 6.6, 6.12**

Test: exhaustive for n from 1 to 10, plus fake-room reconnect runs.

### Property 7: One credential fetch per connect attempt, none before admission

*For any* scripted lobby/admission/disconnect sequence, the token source is called exactly once per connect attempt and never while the bot is in the lobby.

**Validates: Requirements 6.2, 6.3, 7.6**

Test: a fake token source that counts calls.

### Property 8: Config check is exact

*For any* combination of the eight voice settings (each empty, whitespace or valid), `voice_config_problems()` returns `[TOKEN_MODE]` alone for an unsupported mode. For a supported mode it returns exactly the set of that mode's missing or invalid settings, and no setting values.

**Validates: Requirements 4.2, 4.3, 4.4, 4.7, 4.9**

Test: generated setting combinations × modes.

### Property 9: Voice_Status stays bounded and ends terminal

*For any* emitted error text, `Voice_Status.last_error` is at most 500 characters. *For any* exit path, the last Voice_Status of an ended speaking bot is `stopped`, `gave_up` or `unavailable`.

**Validates: Requirements 6.8, 6.14**

Test: generated long error strings, plus exit-path runs.

### Property 10: Bot participant flagging is idempotent

*For any* set of pre-existing participants and any k ≥ 1, calling `flag_bot_participant` k times leaves the same participant rows, with every row whose `full_name` or `uuid` equals the display name flagged `is_bot=True`.

**Validates: Requirements 2.7, 2.8**

Test: generated pre-existing participant sets.

**Property-test tooling.** `hypothesis` is not installed, and adding a dependency for this feature isn't needed. The generated properties use stdlib `random.Random(seed)` with fixed seeds and `subTest`, so a failing case can be reproduced from its seed. The rest are ordinary example tests. If the team later adds `hypothesis`, pin it with `==` and port these loops to it.

**Concurrency test (Property 1).** Django's in-memory SQLite test database doesn't handle real concurrent connections well, so the threaded test runs only when the test database is Postgres (`connection.vendor == "postgresql"`). Otherwise it is skipped with a reason. The default suite still covers the claim through sequential generated sequences, plus a unit test that `_lock_meeting_url` issues `pg_advisory_xact_lock` on Postgres and that the SQLite `transaction_mode` option is set.

## Error Handling

| Failure | Behavior | Signal |
|---|---|---|
| Voice config invalid at request time | No `Meeting` or `Bot` row, no process | HTTP 503 + `problems` list / `CommandError` (exit 1) + one ERROR log |
| Live speaking bot already in meeting | No row, no process | HTTP 409 with existing `object_id` / `CommandError` |
| `system_prompt` in request | No row, no process | HTTP 400 on `system_prompt` |
| Config invalid inside the bot process (env drift) | Transcript-only | `voice.state=unavailable` with the setting names; ERROR log |
| vmic or `meet_out_<id>` creation fails | Transcript-only, Chrome muted (no `output_sink`) | `voice.state=unavailable` naming the sink; ERROR log |
| Bot never admitted | Ends without any LiveKit contact | WARNING "never admitted"; voice stays empty or `unavailable` → then `stopped` at close |
| Token endpoint error (`cygnus`) | Counted as a failed attempt; backoff | `voice.state=reconnecting`, `last_error="<kind> [status]"`; ERROR log without body or key |
| LiveKit connect timeout / disconnect | Backoff 1, 2, 4, 8, 16 s | `voice.state=reconnecting` |
| 6th consecutive failure | Bridge stops; bot stays in meeting | `voice.state=gave_up`; one ERROR log |
| Bridge thread crash | Captions continue | `voice.state=stopped`, `last_error="crashed: <Type>"`; ERROR log |
| No agent joins within 30 s | Stays connected | one WARNING per session naming the room |
| `set_call_active` fails (self mode) | Stays connected; not counted as a failure | one WARNING |
| `set_call_active` requested in `cygnus` mode | Not attempted | one WARNING per process |
| Captions can't be enabled | No utterances; heartbeat continues | one ERROR log |
| One caption fails to save at flush | Others still saved; final state still written | ERROR log with `source_uuid` |
| Voice_Status DB write fails | Ignored; bridge and captions unaffected | WARNING log |
| Bridge doesn't stop in 15 s | Cleanup continues | WARNING; `voice.state=stopped`, "did not stop in time" |
| Module unload fails | Remaining modules still unloaded; final state unchanged | WARNING naming the module id and sink |

## Testing Strategy

The whole suite runs with `venv/bin/python meet_bot/manage.py test bots`. It needs no network and no PulseAudio, and it uses a throwaway test database.

### Fakes
- **`rtc`:** reuse the fake room, track, `AudioStream` and `AudioSource` in `test_livekit_bridge.py`. Add support for `track_unsubscribed` and for counting connect attempts.
- **HTTP:** `httpx.MockTransport`, injected through `CygnusTokenSource(transport=...)`. A timeout is simulated by a handler that raises `httpx.ReadTimeout`, so no real waiting happens.
- **PulseAudio:** a `FakePactl` ledger that patches `livekit_bridge.pulse.pactl`, `subprocess.run(["pactl", "unload-module", ...])` and `AudioInjector`'s pactl calls. It records loaded and unloaded modules so Property 4 can assert that the bot ends with zero modules.
- **`parec` / `pacat`:** the existing fake subprocesses in `test_livekit_bridge.py`.
- **Adapter:** the existing fake adapter in `test_bot_controller.py` and `test_livekit_wiring.py`. It is extended with scripted `is_in_meeting()` sequences (lobby → admitted → left) and with failure injection.
- **Clock:** caption tests already fake the time used by `CaptionTracker` and `ClosedCaptionManager`. Property 3 reuses that.

### New test modules
| Module | Covers |
|---|---|
| `test_token_source.py` | self mint (claims, room, identity, TTL, metadata on/off); cygnus success; HTTP 4xx/5xx; non-JSON; JSON non-object; each missing field; timeout; unreachable; reserved identity in both modes; secrets never in the error text (Properties 5, 7) |
| `test_voice_config.py` | Property 8; `voice_config_problems` for self, cygnus and unknown/empty mode; no values in the output |
| `test_speaking_claim.py` | Properties 1, 2; conflict error content; stale, ended and failed speaking bots don't block; `can_speak=False` never conflicts; Postgres-only threaded test; `_lock_meeting_url` per vendor |
| `test_voice_status.py` | `VoiceStatusWriter` ordering, non-blocking `publish`, DB failure logged (Req 6.13), terminal state on close (Property 9); `merge_bot_setting` keeps `live` and `talk` while writing `voice` from another thread |
| `test_cleanup_paths.py` | Property 4 over every exit path × a failing cleanup step; cleanup order (bridge → `meet_out` → vmic) |
| `test_transcript_parity.py` | Property 3; `flag_bot_participant` idempotence (Property 10); a new participant matching the speaking bot's name is created with `is_bot=True` (Req 2.9); flush keeps going after one save error (Req 2.6) |
| `test_migration_0007.py` | migrate to 0006, insert rows with non-default removed fields, migrate to 0007, assert row counts, primary keys and kept values (Req 1.8, 1.9); uses `django.db.migrations.executor.MigrationExecutor` in a `TransactionTestCase` |

### Updated modules
- **`test_livekit_bridge.py`:**
  - The token source is injected.
  - The `on_state` sequence is asserted (connecting → connected → reconnecting → … → gave_up/stopped).
  - `reconnect_delay` is tested exhaustively (Property 6).
  - `set_call_active` is skipped in `cygnus` mode with a warning.
  - Unsubscribe stops playback.
- **`test_livekit_wiring.py`:**
  - Drops `VOICE_MODE`.
  - Speaking bot → bridge started after admission, exactly once.
  - Non-speaking bot → no `meet_out` sink, Chrome muted, no bridge.
  - Lobby → zero connect attempts.
- **`test_join_api.py`:** 503 with the problems list (no rows created); 409 with `speaking_bot`; 400 on `system_prompt`, including `null` and `""`; `voice` included in the response; secrets absent.
- **`test_talk_permission.py`:** gating now checks bridge start, not `AIResponder`.
- **launch_bot tests** (new class in `test_join_api.py` or its own module): `--can-speak` sets the field; bad config raises `CommandError` before any row exists; a conflict raises `CommandError`.

### Required verification commands (Req 10.1)
```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
venv/bin/python meet_bot/manage.py test bots
```

### Docker check (Req 10.6)
```bash
docker compose build --no-cache app
docker compose run --rm app python3 -c "import livekit.rtc, livekit.api"
```

### Manual end-to-end checklist (goes into README, Req 10.7)
Every step has an action and a pass condition:
1. Start the Cygnus backend and its worker on the same LiveKit project. Set the `.env` voice section. **Pass:** `POST /api/bots/join/` with `can_speak=true` returns 201, not 503.
2. Admit the bot in Meet. **Pass:** within 30 s `GET /api/bots/<id>/` shows `voice.state == "connected"`.
3. Wait. **Pass:** the agent's greeting is heard in Meet within 60 s of admission.
4. Ask a question aloud from a second device. **Pass:** a spoken reply is heard in Meet.
5. Interrupt the agent mid-reply. **Pass:** it stops talking. This is Cygnus behavior, observed and not enforced.
6. A second `POST /join/` with `can_speak=true` for the same URL. **Pass:** HTTP 409 naming the first bot.
7. Leave or end the meeting. **Pass:** the bot reaches `ended` and `voice.state` is `stopped`.
8. **Pass:** `GET /api/meetings/<mtg>/transcript/` contains the agent's captioned line under the bot's name, and that `Participant` has `is_bot=True` (check with the Django shell or admin).
9. Run `pactl list short modules` in the container. **Pass:** no line contains `meet_out_<id>` or `vmic_<id>`.

## Documentation and Configuration Changes

- **`.env.example`:**
  - Remove the P13/P14/P19/P20 sections and the Cygnus HTTP provider section.
  - Keep one `# ---- LiveKit voice (Cygnus agent) ----` section listing `TOKEN_MODE` (`self` | `cygnus`), `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (self), `CYGNUS_API_URL`, `CYGNUS_API_KEY` (cygnus), `VOICE_INTEGRATION_ID` (required in cygnus, optional in self), `LIVEKIT_EXCLUDED_TRACKS`, `LIVEKIT_PLAYBACK_LATENCY_MS` and `LIVEKIT_SET_CALL_ACTIVE` (self only).
  - Placeholders only.
  - The current long smoke-test comment block moves to `scripts/livekit_smoketest/README.md`.
- **README:**
  - Replace the AI/TTS sections with "Speaking through the Cygnus LiveKit agent": the audio diagram, the token modes, the voice status, and the 409/503 behaviors.
  - Add "Cygnus agent limits (out of scope for this repo)" with the six entries from Req 9.1. Each states what participants observe and that it can only be changed in the worker.
  - Add notes on reconnect (each one is a new session: new greeting, new helpdesk run, no memory; at most 5 extra greetings per run of retries), Talk_In not being heard by the agent, and `LIVEKIT_SET_CALL_ACTIVE` only working in self mode.
  - Add the manual end-to-end checklist above.
- **AGENTS.md:** replace "Voice modes (VOICE_MODE)" with "Voice (LiveKit only)", linking to the README limits section and to `docs/livekit-integration/cygnus-livekit-entrypoint.md`. Update the project-structure tree: drop `ai/`, `tts/` and `stt/`, add `token_source.py` and `voice_status.py`.
- **ALL_TASKS.md:**
  - Add `P21 — LiveKit-only voice (Cygnus agent)` in Phase D, depending on P17, linking to `.kiro/specs/livekit-only-voice/`.
  - Mark P15, P16 and P18 "superseded by P21" (Req 10.10).
  - Also mark P13, P14 and P19 superseded, because their code is deleted. This goes beyond Req 10.10 and keeps the doc truthful.
  - P17 stays `[x]`, with a note that `can_speak` now means "bridges to Cygnus".
  - P20 stays `[ ]`, with a note that it must be rebuilt on `meet_out_<id>`.
- **MEETBOT-LIVEKIT-INTEGRATION.md:** a superseded notice at the very top pointing to `docs/livekit-integration/` and `.kiro/specs/livekit-only-voice/`.
- **`docs/livekit-integration/meetbot-audio-pipeline.md`:** update its status banner and its "Files to add" list. It names `token_client.py` and `pulse_devices.py`, which were never created; the real files are `token_source.py` and `pulse.py`.

## Risks and Open Questions

1. **Reconnect in self mode may get no agent [unverified, needs a decision].**
   - Today's flow: the self-mode room name `meet-<object_id>` is fixed (Req 7.1). Cygnus auto-dispatch fires when a room is created (Cygnus doc §1.2). When the bridge disconnects, the worker's job ends (its linked participant left), but the room may stay alive for LiveKit's empty-room timeout.
   - The risk: rejoining that same room may not trigger a new dispatch, so the reconnected bridge would sit in a room with no agent. The 30 s watchdog would warn, but voice would be lost.
   - In `cygnus` mode the endpoint issues a new `web-<hex>` room every time, so a reconnect is a guaranteed new dispatch.
   - Recommendation: change Req 7.1 to use a per-session room `meet-<object_id>-s<n>` (n = session counter). This is not applied in this design, because it changes an approved criterion. Confirm before implementation.
2. **Each reconnect is a new Cygnus session.** That means a new greeting after up to 30 s, a new crm-helpdesk ticket, and no memory of the conversation. It is documented (Req 9.3). It can't be fixed in this repo.
3. **The 30 s greeting delay in `cygnus` mode.** The endpoint's token lacks `canUpdateOwnMetadata`, so `sip.callStatus` can't be set. The fixes live in the backend (Cygnus doc §9.1, §9.4).
4. **Mixed audio and speaker attribution.** Cygnus hears one mixed track, so the agent can't tell speakers apart. Captions still attribute speakers in our database.
5. **Real-time audio on a thread.** `parec`/`pacat` pumping runs on the bridge's asyncio thread alongside Selenium polling on the main thread. The GIL contention is expected to be small, since both are mostly I/O wait **[unverified under load]**. The 10 s stats log line (frames published/played) is the place to spot drops in the manual test.
6. **Docker image.** The `livekit` 1.1.14 manylinux_2_28 wheel resolved for Python 3.10 (verified earlier with `pip download`), but no clean image build has been run yet. That is the Req 10.6 check.
7. **SQLite `transaction_mode="IMMEDIATE"`** applies to every `atomic()` block in the dev and test database, not only bot creation. It serializes writers earlier, which can increase lock waits during local multi-bot runs **[unverified impact]**. Production uses Postgres, where only the advisory lock applies.
8. **The meaning of `can_speak` changes.** A client that sends `can_speak=true` expecting the old Gemini/TTS bot now gets a Cygnus-bridged bot, or a 503 when LiveKit isn't configured. This is called out in the README and the ALL_TASKS P21 entry.
9. **Meet captioning the agent under the bot's name** is assumed from the existing `register_self_participant` comment and was not re-verified. If Meet shows a different name, `is_bot` flagging misses it. Manual checklist step 8 checks this.
