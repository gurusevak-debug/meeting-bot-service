# Cygnus LiveKit voice: entry points and integration contract

How the existing LiveKit voice feature in `ca-core-backend` works, written for an external LiveKit participant (a Google Meet bot) that wants to use an existing graph workflow as its "brain".

Every claim cites a file and symbol. Statements marked **[SDK default, not in repo]** describe LiveKit Agents SDK behavior that the code relies on implicitly. They have not been verified against the installed SDK version. Statements marked **[UNKNOWN]** could not be determined from the repository.

Related prior note: `chat/demo/voice_assistant/MEETBOT_LIVEKIT_INTEGRATION.md` (an implementation proposal for the meetbot bridge). This document only describes what exists today.

---

## 0. Components at a glance

| Component | Where | Role |
|---|---|---|
| Agent worker (workflow-backed) | `chat/demo/voice_assistant/live_kit_agent.py` (`entrypoint`, `prewarm`, `SELPIAssistant`) | Joins rooms, runs VAD/STT/turn detection/TTS, forwards each user turn to a ca-core workflow over HTTP |
| Agent worker (direct LLM, no workflow) | `chat/demo/voice_assistant/live_kit_agent_direct.py` | Alternative worker that calls an LLM directly with an `Agent` prompt (`AGENT_UUID`). **Not** workflow-backed, so out of scope here except where noted |
| Token endpoint (admin console) | `livekit_agent/views.py::LiveKitTokenAPIView` | Staff-session-only token minting for the browser console |
| Token endpoint (API key) | `chat/api/views.py::VoiceAssistantManager.generate_livekit_web_token` | API-key-authenticated token minting tied to a `VoiceIntegration` |
| Outbound PSTN call | `chat/api/views.py::VoiceAssistantManager.initiate_livekit_outbound_call` / `_create_livekit_call_room` | Creates a SIP participant plus egress recording in a new room |
| Workflow "brain" endpoint | `api_controller/api/views.py::APIRouterManager.execute_workflow_over_route` (`POST /api/v1/api-controller/invoke-service/<api_route>/`) | Runs the graph workflow and streams the reply |
| Voice workflow runner | `chat/clients/workflows/VoiceStreamingWorkflowRunner.py::VoiceStreamingWorkflowRunner` | Streaming runner picked when the graph has `VOICE` nodes |
| Preemptive-run cancel | `chat/api/views.py::VoiceAssistantManager.cancel_workflow_run` (`POST /api/v1/chat/voice-assistant/cancel-workflow-run`) | Marks a run cancelled in the Redis cache |
| Reference web client | `livekit_agent/templates/livekit_agent/index.html` (and `em_tes.html`) | Browser console using `livekit-client@2.22.0` |

---

## 1. Entry points

### 1.1 HTTP endpoints that create rooms or mint tokens

No endpoint calls `CreateRoom` for web/SDK participants. Rooms are created implicitly by LiveKit when the first participant joins with a token for a new room name.

**A. `POST /admin/livekit-agent/api/token/`**
- Routing: `backend/urls.py` → `path("admin/livekit-agent/", include("livekit_agent.urls"))`. Then `livekit_agent/urls.py` → `path('api/token/', LiveKitTokenAPIView.as_view(), name='token')`.
- Handler: `livekit_agent/views.py::LiveKitTokenAPIView.post`.
- Request body: `{"ca_core_backend_token": "<required>", "room_prefix": "<optional>"}`. Returns 400 if the token is empty.
- Room name: `f"{room_prefix or 'selpi-console'}-{uuid4().hex[:12]}"`. Identity: `f"console-{username or 'guest'}-{6 hex}"`.
- Response: `{url, token, room, identity}`.
- LiveKit creds come from env `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` (module-level `config(...)` in `livekit_agent/views.py`; also declared in `backend/settings/base.py`).

**B. `POST /api/v1/chat/voice-assistant/livekit-web-token`**
- Routing: `backend/urls.py` → `api/v1/` → `backend/api_urls.py` → `chat/` → `chat/api/urls.py` → `VoiceAssistantManager.as_view({"post": "generate_livekit_web_token"})`.
- Handler: `chat/api/views.py::VoiceAssistantManager.generate_livekit_web_token`.
- Request body: `{"voice_integration_id": <id>}` (required).
- Validation: the `VoiceIntegration` must exist (`VoiceIntegration.without_company_objects`), and `voice_framework` must be `'livekit'` (`VoiceIntegration.VOICE_FRAMEWORK_LIVEKIT`). `livekit_credentials.livekit_credentials.{livekit_url, livekit_api_key, livekit_api_secret}` must be set.
- Room name `web-<12 hex>`, identity `web-<12 hex>`.
- Response: `{success: true, url, token, room, identity}`.
- LiveKit creds come from the **`VoiceIntegration` row**, not env.

**C. `POST /api/v1/chat/voice-assistant/initiate-livekit-outbound-call`** (PSTN, for reference only)
- Handler: `chat/api/views.py::VoiceAssistantManager.initiate_livekit_outbound_call` → `_create_livekit_call_room`.
- Room `call-<8 hex>`. Calls `lk.sip.create_sip_participant` with `participant_metadata={"voice_integration_id": ...}` and `wait_until_answered=True`, then `lk.egress.start_room_composite_egress` (audio-only MP3 to GCS bucket `ca-dev-customerdata`, webhook to `livekit-egress-webhook`).

### 1.2 Agent dispatch

There is **no explicit dispatch** anywhere in the repo.
- `live_kit_agent.py` `__main__`: `agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))` with no `agent_name`. The worker therefore registers for **automatic dispatch**: LiveKit assigns every new room in the project to a registered unnamed worker **[SDK default, not in repo]**.
- Corroborated by the comments in `scripts/livekit_plivo_inbound_setup.py` (dispatch-rule section) and `livekit_agent/views.py::EmTesConsoleView` docstring ("Only run one worker at a time").
- `live_kit_agent_direct.py` also registers unnamed unless `LIVEKIT_AGENT_NAME` is set (its module docstring). Running both workers against one LiveKit project means rooms land on either one.

### 1.3 Worker entry file

- File: `chat/demo/voice_assistant/live_kit_agent.py`.
- `prewarm(proc)` loads the Silero VAD and a default Cartesia TTS into `proc.userdata`, and sets up the Langfuse tracer via `setup_voice_tracing()`.
- `entrypoint(ctx: agents.JobContext)` runs once per room/job.
- At import time the module calls `django.setup()` with `DJANGO_SETTINGS_MODULE=backend.settings` after inserting the repo root into `sys.path` (`Path(__file__).resolve().parents[3]`). It is used only for `VoiceIntegration`/`Company` lookups (`_DJANGO_READY` flag).

### 1.4 Running locally

Commands (from the repo root, because `load_dotenv(".env")` is relative and the Django path insert assumes that layout):

```bash
# 1. Backend that hosts invoke-service + cancel-workflow-run (default URLs point at localhost:8000)
python manage.py runserver 8000            # standard Django; not specific to this feature

# 2. Agent worker
python chat/demo/voice_assistant/live_kit_agent.py start   # used in scripts/livekit_plivo_inbound_setup.py docstring
# 'dev' / 'console' subcommands are LiveKit Agents CLI modes [SDK default, not in repo]
```

Services needed:
- A LiveKit server/project (Cloud is assumed, see `.env.example` `wss://your-project.livekit.cloud`).
- ca-core Django backend (`CA_CORE_BACKEND_URL`, `CA_CORE_CANCEL_RUN_URL`, `CA_CORE_HELPDESK_URL`).
- PostgreSQL, for the `VoiceIntegration` lookup in `_fetch_voice_integration_raw`. It tries the ORM first, then falls back to raw `psycopg2` using `DB_NAME`/`DB_USER`/`DB_PASSWORD`/`DB_HOST`/`DB_PORT`.
- Redis, the Django `CACHES` backend in `backend/settings/base.py`. It holds the cancel flags (`chat/constants.py::voice_run_cancel_key`, TTL `VOICE_RUN_CANCEL_TTL_SECONDS = 120`).
- Deepgram (STT), plus Cartesia, ElevenLabs, or Deepgram (TTS).
- Langfuse (optional, `LANGFUSE_HOST`).

Env vars read by `live_kit_agent.py` (defaults in parentheses):

| Var | Default | Used for |
|---|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | – | Worker registration **[SDK default]**; also `_remove_human_agent` |
| `CA_CORE_BACKEND_URL` | `http://localhost:8000/api/v1/api-controller/invoke-service/et/` | Per-turn workflow call (**workflow selected by this URL**, see §3) |
| `CA_CORE_HELPDESK_URL` | `.../invoke-service/crm-helpdesk/` | End-of-call transcript POST |
| `CA_CORE_CANCEL_RUN_URL` | `http://localhost:8000/api/v1/chat/voice-assistant/cancel-workflow-run` | Preemptive-run cancel |
| `CA_CORE_BACKEND_TOKEN` | `""` | `Authorization: Bearer` for workflow calls |
| `CA_CORE_COMPANY_ID` | `4` | `X-Company-ID` header; Langfuse key lookup |
| `CA_CORE_ROUTE_ID` | `89610` | Sent as `message.metadata.context.route_id` |
| `VOICE_INTEGRATION_ID` | `1` | Fallback when participant metadata has none |
| `DEEPGRAM_BASE_URL` | `https://api.in.deepgram.com/v1/listen` | STT endpoint (India region) |
| `VAD_MIN_SILENCE_DURATION` | `0.65` | Silero VAD |
| `TURN_DETECTOR_UNLIKELY_THRESHOLD` | unset (SDK default) | Turn detector |
| `THINKING_FILLER_ENABLED` / `THINKING_FILLER_SKIP_TURNS` | `false` / `5` | Filler phrases |
| `VOICE_BOT_BACKGROUND_TASKS_ENABLED` | `true` | Tracing on a background thread |
| `LANGFUSE_HOST` | `http://localhost:3000` | Tracing |
| `LLM_CHOICE` | `gpt-4.1-mini` | Placeholder `openai.LLM` (never called; see §4) |
| `DB_*` | – | Raw DB fallback |
| Provider keys (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, ElevenLabs key, `OPENAI_API_KEY`) | – | Read by the LiveKit plugins **[SDK default, not in repo]**. `DEEPGRAM_API_KEY`/`CARTESIA_API_KEY` names are confirmed in `live_kit_agent_direct.py` docstring |

Dependencies: `requirements.txt` pins `livekit==1.1.14` and `livekit-api==1.2.0`. The line for `livekit-agents` is **commented out** (`# livekit-agents==1.7.0`). A comment in `live_kit_agent.py` says "pinned livekit-agents==1.8.0". The plugins (`livekit-plugins-deepgram/cartesia/elevenlabs/silero/openai`) are **not listed**. There is no Dockerfile or CI workflow for the worker (no LiveKit references in `Dockerfile` or `.github/workflows/*`).

---

## 2. Auth

### 2.1 Client → token endpoint

- **`LiveKitTokenAPIView`**: `authentication_classes = [SessionAuthentication]` and `if not request.user.is_staff: raise PermissionDenied`. It requires a Django admin login session plus a CSRF token (the template sends `X-CSRFToken`). It is not usable by a headless service without a staff session.
- **`generate_livekit_web_token`**: `VoiceAssistantManager.get_authenticators` returns `[ApiKeyAuthentication()]` for actions in `_FRONTEND_ACTIONS` (which includes `generate_livekit_web_token`). `ApiKeyAuthentication.authenticate` (`chat/auth.py`) accepts, in order:
  1. `X-User-Access-Token` (simplejwt with `user_id` + `company_id` claims),
  2. Keycloak RS256 JWT in `Authorization: Bearer` (company from `X-Company-ID`, falling back to `user.current_company`),
  3. Company API key in `Authorization: Bearer <uuid>` (`ApiKey` lookup → `key.company`).

  `permission_classes = []` on `VoiceAssistantManager`.

### 2.2 Token contents

Both endpoints hand-roll an HS256 JWT with `jwt.encode(payload, <api_secret>, 'HS256')`:

| Claim | `LiveKitTokenAPIView` | `generate_livekit_web_token` |
|---|---|---|
| `iss` | env `LIVEKIT_API_KEY` | VI `livekit_api_key` |
| `sub` (identity) | `console-<user>-<6hex>` | `web-<12hex>` |
| `exp` | now + 3600 (`TOKEN_TTL_SECONDS`) | now + 3600 |
| `metadata` | `{"ca_core_backend_token": "<value>"}` | `{"voice_integration_id": "<id>"}` |
| `video` grants | `room`, `roomJoin`, `canPublish`, `canSubscribe`, `canPublishData` | same |

Neither token includes `canUpdateOwnMetadata` or a `name`.

### 2.3 What the worker actually uses

- The worker reads **only `voice_integration_id`** from `caller_participant.metadata` (`entrypoint`, both the SIP and non-SIP branches).
- `ca_core_backend_token` from console tokens is **not read** by `live_kit_agent.py`. The workflow calls always use env `CA_CORE_BACKEND_TOKEN` (`stream_ca_core_reply` headers). The comments in `livekit_agent/views.py` and `index.html` refer to `emiritus_base_agent.py`/`em_tes.py`, which **do not exist in this repo**.
- Worker → backend: `Authorization: Bearer {CA_CORE_BACKEND_TOKEN}` and `X-Company-ID: {CA_CORE_COMPANY_ID}` (`stream_ca_core_reply`). `APIRouterManager.authentication_classes = [KeycloakWorkflowAuthentication, ApiKeyAuthentication]`.
- `cancel-workflow-run` is **unauthenticated**: `get_authenticators` returns `[]` for actions outside the three sets, and the docstring of `cancel_ca_core_run` says so.

### 2.4 Tenant/user model

- Tenant = `company.models.Company`. `VoiceIntegration(CompanyBaseModel, ...)` (`api_controller/models.py`) has an FK to `ApiController` (the workflow, `related_name='voice_integrations'`). Its docstring says "scoped per user. One VoiceIntegration per ApiController per user".
- The worker is effectively **single-tenant per process**. Company comes from env `CA_CORE_COMPANY_ID`, and the workflow from env `CA_CORE_BACKEND_URL`, both fixed at startup.
- End-user identity on the workflow side: `mobile_number` = `client_identifier` = `"web-sdk_<uuid4>"` for any non-SIP participant (`entrypoint`). For SIP it is `sip.phoneNumber`. It is a new random value per call, so there is no cross-call user identity for SDK participants.

---

## 3. Workflow binding

How the workflow is chosen for a LiveKit voice session today:

1. **Workflow = URL path segment `api_route`** in `CA_CORE_BACKEND_URL` (default `.../invoke-service/et/`). `execute_workflow_over_route` does `ApiController.objects...filter(api_route=api_route).first()` (`api_controller/api/views.py`). The value is fixed per worker process via env. **No per-room or per-participant workflow selection exists.**
2. **Runner type**: `api_controller/services/workflow_service.py` picks `VoiceStreamingWorkflowRunner` when `WorkflowFactory.has_voice_nodes(graph_json)` (any node with `"type": "VOICE"`; `chat/clients/workflows/workflow_factory.py`). Otherwise it falls back to `TestStreamingWorkflowRunner` / `EventStreamingWorkflowRunner` / `WorkflowRunner`, based on `ApiController` flags.
3. **Conversation state**: `session_id` = `client_session_id` = `f"session-{room_name}-{uuid4()}"` (`entrypoint` → `call_session_id`). `VoiceStreamingWorkflowRunner.stream_response` uses it as the LangGraph `thread_id` (`config = {"configurable": {"thread_id": session_id}}`).
4. **`voice_integration_id`** is sent top-level in the payload. `APIRouterManager.refactor_payload` copies it to `_payload["voice_integration_id"]` and `message_provider.extra_data.voice_integration_id`. In the worker it only drives TTS selection (§4). Tools may read it (e.g. `escalate_call_to_live_agent_voice_livekit` in `chat/clients/workflows/common_tools.py` resolves LiveKit/Plivo creds from it).
5. **`route_id`**: sent as `message.metadata.context = {"type": "graph_workflow", "route_id": CA_CORE_ROUTE_ID}`. `workflow_service.py` carries `context` into `message_metadata` (`_CARRIED_METADATA_KEYS`). **[UNKNOWN]** which code, if any, consumes `context.route_id`. It does not select the workflow. The `SELPIAssistant` docstring says `route_id=79` while the env default is `89610`.
6. **Room metadata / dispatch metadata**: not used. The only per-call input is **participant metadata** (`voice_integration_id`).
7. **Prompt**: lives in the graph workflow (`ApiController.graph_json`), not in the worker. `SELPIAssistant.__init__` sets the placeholder `instructions="Speak only the text streamed back from ca-core-backend."`

Request payload sent per turn (`stream_ca_core_reply`):

```json
{
  "mobile_number": "<web-sdk_uuid | sip phone>",
  "client_identifier": "<same>",
  "session_id": "session-<room>-<uuid>",
  "client_session_id": "<same>",
  "voice_integration_id": "<from participant metadata or env>",
  "message": {
    "text": "<committed user transcript>",
    "media": [], "media_url": [],
    "metadata": {
      "language": "en", "timezone": "Asia/Calcutta",
      "device_type": "voice_call", "browser": "livekit-agent", "location": null,
      "context": {"type": "graph_workflow", "route_id": 89610},
      "extra_data": {"room_name": "<room>"}
    }
  }
}
```

Response stream (`VoiceStreamingWorkflowRunner.stream_response`, `content_type='text/plain'`), as `\n\n`-separated JSON frames:
- the first frame is `{"event": "workflow_started", "run_id": "..."}`,
- text frames are `{"text_response": "<token>"}` (`_frame`),
- tool frames are `{"tool_call_start": {name, message, id}}` and `{"tool_call_end": {name, id}}`.

The worker strips `workflow_started` (`_pop_run_started_event`), extracts `text_response` (`_extract_text`), and silently drops tool frames (`_extract_text` returns `""` for dicts without `text_response`/`text`).

---

## 4. Voice pipeline

All of this is in `live_kit_agent.py::entrypoint` unless noted.

| Stage | Implementation |
|---|---|
| VAD | `silero.VAD.load(min_silence_duration=VAD_MIN_SILENCE_DURATION (0.65), prefix_padding_duration=0.2)` in `prewarm` |
| STT | `deepgram.STT(model="nova-3", interim_results=True, base_url=DEEPGRAM_BASE_URL)`. No `language` argument. `VoiceIntegration.stt_provider` is **ignored** |
| Turn detection | `livekit.agents.inference.TurnDetector(version="v1-mini", [unlikely_threshold])`; `endpointing: {min_delay: 0.5, max_delay: 1.2}` |
| Interruption | `interruption: {mode: "adaptive", false_interruption_timeout: 0.5}`. `VoiceIntegration.voice_assistant_interruption` is **ignored** |
| Preemptive generation | `preemptive_generation: {enabled: True}`. Discarded attempts call `cancel_ca_core_run(run_id, "full")` (`SELPIAssistant.llm_node` `CancelledError` branch). Generated-but-interrupted replies call `cancel_ca_core_run(run_id, "ai_only")` (`_watch_speech_delivery`) |
| "LLM" | `SELPIAssistant.llm_node` overrides the LLM. It takes the last user message from `chat_ctx` and yields chunks from `stream_ca_core_reply`. `openai.LLM(model=LLM_CHOICE)` is passed to `AgentSession` only because one is required and is never called (comment above `AgentSession(...)`) |
| TTS | `_build_tts_from_voice_integration(_fetch_voice_integration_raw(id))`: `cartesia` → `cartesia.TTS(model='sonic-turbo', voice=tts_voice or 'db6b0ed5-…')` (default); `deepgram` → `deepgram.TTS(model=tts_voice or 'aura-2-asteria-en')`; `elevenlabs` → `elevenlabs.TTS(model='eleven_turbo_v2_5', voice_id=tts_voice)` |
| Greeting | `session.generate_reply(user_input="hello")`, so the workflow receives the text "hello" as the first user turn |
| Filler (optional) | `SELPIAssistant.speak_filler_on_end_of_speech` uses `THINKING_FILLER_PHRASES` on its own track. It starts after `THINKING_FILLER_SKIP_TURNS` turns |
| Tracing | `VoiceInsightsTracer` → Langfuse OTLP. Keys come from `Company.langfuse_public_key/secret_key` for `CA_CORE_COMPANY_ID` (`setup_voice_tracing`) |

Language:
- The payload hardcodes `"language": "en"` and `"timezone": "Asia/Calcutta"` (`stream_ca_core_reply`).
- `VoiceIntegration.language` (`english` | `hindi`, `api_controller/models.py`) is **not read** by the worker.
- The Deepgram STT language is the plugin default **[SDK default, not in repo]**.
- Effectively, only English is configured.

---

## 5. Audio details

| Track | Publisher | Format | Source |
|---|---|---|---|
| User mic | Client (`setMicrophoneEnabled(true)` in `index.html`) | Browser default (Opus/WebRTC) | `TrackSource.Microphone` |
| Agent main TTS | Agent, via `AgentSession` room output | Track name and sample rate are SDK/plugin defaults **[SDK default, not in repo]** | – |
| `hold-music` | Agent (`play_hold_music`) | `hold_music.wav`: **8000 Hz, mono, 16-bit, 3.6 s loop** (measured from the file) | `SOURCE_MICROPHONE` |
| `thinking-filler` | Agent (`_ensure_filler_audio_track_published`) | `filler_tts.sample_rate` / `num_channels` (TTS plugin default) | `SOURCE_MICROPHONE` |

Subscription and listening:
- The client auto-subscribes and attaches every remote audio track (`onTrackSubscribed` in `index.html`). It does not filter by track name.
- The agent's `AgentSession` listens to one linked participant, which is the first remote participant **[SDK default, not in repo]**. The worker's own `ctx.wait_for_participant()` also takes the first remote participant.
- The only extra-participant handling is for identity **`human_agent`** (`on_track_subscribed` → `transcribe_secondary_participant` with a separate `deepgram.STT`, plus delayed hold music). Its transcripts are POSTed as `"Human Agent: <text>"`.
- The agent sets no explicit sample rate or channel count for STT input. Resampling is left to the SDK **[SDK default]**.

---

## 6. Data channel / non-audio events

| Direction | Mechanism | Content | Where |
|---|---|---|---|
| Agent → room | Text stream topic `lk.transcription`, attributes `lk.segment_id`, `lk.transcription_final` | User and agent transcripts (interim and final) | Produced by `AgentSession` **[SDK default]**; consumed in `index.html::onTranscription` |
| Agent → room | `publish_data(topic="agent-metrics")` `{"type":"latency_ms","value":…}` | Latency | `SELPIAssistant._publish_latency`. **Defined but never called** (no call sites in repo) |
| Room → agent | Participant attribute `sip.callStatus` / `sip.call_status` ∈ {`active`,`answered`,`connected`} | Sets `call_answered_event`, calls `session.interrupt()`, stops hold music (outbound only) | `on_attributes_changed` |
| Room → agent | Participant metadata JSON `voice_integration_id` | TTS config | `entrypoint` |
| Room → agent | Text input on `lk.chat` | Not configured in code. Possibly enabled by default **[SDK default, not in repo; not verified]** | – |

No custom RPC methods are registered.

---

## 7. Session end

- **Client**: `room.disconnect()` (`index.html::endCall`).
- **Agent job end**: when the linked participant leaves, the session/job closes **[SDK default, not in repo]**. `ctx.add_shutdown_callback(_on_call_ended)` then:
  - ends the Langfuse span (`insights_tracer.end_call()`),
  - POSTs the whole transcript (`session.history.messages()`) to `CA_CORE_HELPDESK_URL` (crm-helpdesk workflow) under session `helpdesk-<call_session_id>`. **This runs for every call, including web/SDK ones.**
- **SIP-specific**: `on_track_unsubscribed` for a `PARTICIPANT_KIND_SIP` participant calls `_remove_human_agent()` (`lk.room.remove_participant(identity="human_agent")`).
- **Rooms**: the worker never calls `delete_room`. Empty-room cleanup is left to LiveKit server defaults **[UNKNOWN for this project's settings]**.
- **Timeouts in code**:
  - Token TTL is 3600 s, enforced only at join time **[SDK/server behavior]**.
  - Outbound "pickup" wait is `asyncio.wait_for(call_answered_event.wait(), timeout=30)`, then it proceeds anyway.
  - Transfer hold music: `HOLD_MUSIC_TRANSFER_DELAY_SECONDS = 4`, `HOLD_MUSIC_MAX_SPEECH_WAIT_SECONDS = 10`.
  - The cancel-flag TTL is 120 s.
  - There is **no max call duration** and **no idle/silence hang-up** in the worker.

---

## 8. Reference client: `livekit_agent/templates/livekit_agent/index.html`

Served by `LiveKitAgentConsoleView` at `GET /admin/livekit-agent/` (staff only). `em_tes.html` (`/admin/livekit-agent/em-tes/`) is identical except it sends `room_prefix: 'em-tes-console'`.

Exact sequence in `startCall()`:

1. Read the `ca_core_backend_token` input. Abort if it is empty.
2. `fetch(TOKEN_URL /* {% url 'livekit_agent:token' %} */, {method:'POST', headers:{'X-CSRFToken', 'Content-Type':'application/json'}, body: {ca_core_backend_token}})` → `{url, token, room, identity}`.
3. `room = new LivekitClient.Room({ publishDefaults: { preConnectBuffer: true } })`.
4. `room.registerTextStreamHandler('lk.transcription', onTranscription)`.
5. Register `RoomEvent.Disconnected`, `ParticipantConnected` (treated as "agent connected"), `TrackSubscribed` (`track.attach()` plus play), and `TrackUnsubscribed`.
6. `const micReady = room.localParticipant.setMicrophoneEnabled(true)` (started before connecting, buffered).
7. `await room.connect(url, token)`, then `await micReady`.
8. Wait for the agent. It joins via auto-dispatch, plays hold music, and then the greeting arrives.
9. End: `room.disconnect()`.

No frontend that calls `/api/v1/chat/voice-assistant/livekit-web-token` exists in this repo **[UNKNOWN which client uses it]**.

---

## 9. Gaps and open questions for an external participant (Meet bot)

Each item is either verified in code (cited) or marked as an open question.

1. **Workflow selection is per worker process, not per session.** `CA_CORE_BACKEND_URL` (api_route) and `CA_CORE_COMPANY_ID` are env-only (`live_kit_agent.py` module constants). Open: how should a Meet bot choose a different workflow? There is no metadata key for it today. `VoiceIntegration.api_controller` exists but the worker does not use it to derive the route.
2. **Non-SIP participants are treated as outbound calls.** `is_inbound_call` is only `True` for SIP with `sip.ruleID` (`entrypoint`). An SDK participant therefore waits up to **30 s** before the greeting, unless it sets attribute `sip.callStatus=active`. That requires the `canUpdateOwnMetadata` grant, which **neither token endpoint grants** (§2.2). Open: does the browser console also suffer this 30 s delay today? Code says yes; not verified at runtime.
3. **No headless-friendly token endpoint with a matching LiveKit project.** `LiveKitTokenAPIView` is staff-session only. `generate_livekit_web_token` uses API-key auth but takes creds from `VoiceIntegration.livekit_credentials`, while the worker registers with env `LIVEKIT_*`. They must point at the same project. Open: is that guaranteed in each environment?
4. **Tenant check missing in `generate_livekit_web_token`.** It looks up `VoiceIntegration.without_company_objects.filter(id=...)` without comparing against the authenticated company (`chat/api/views.py`). Any valid API key can mint a token for any company's VI. Flagged as a security gap; not exploited or tested.
5. **`cancel-workflow-run` is unauthenticated** (`VoiceAssistantManager.get_authenticators` returns `[]`). It relies on internal-network trust (comment above `agent_config`). Open: will the Meet bot's network path expose it?
6. **Automatic dispatch with no `agent_name`.** Any room in the project goes to any unnamed worker (`live_kit_agent.py` or `live_kit_agent_direct.py`). Open: which workers run in each environment? No deployment config for the worker exists in the repo.
7. **Multi-speaker meetings.** Only the first participant is linked to `AgentSession` **[SDK default]**. The Meet bot would publish one mixed track, so there is no speaker attribution, and STT runs on mixed audio. Open: is that acceptable?
8. **Identity `human_agent` is reserved** (`on_track_subscribed` / `on_track_unsubscribed` / `_remove_human_agent`).
9. **Every call creates a crm-helpdesk run** (`_on_call_ended`). There is no opt-out flag.
10. **Language hardcoded to English.** `"language": "en"`, `"timezone": "Asia/Calcutta"` (`stream_ca_core_reply`); `VoiceIntegration.language` and `stt_provider` are unused. Open: is Hindi needed for meetings?
11. **Greeting is a synthetic "hello" user turn** (`session.generate_reply(user_input="hello")`) and is always spoken, preceded by hold music. Open: should a meeting bot greet unprompted?
12. **Tool events are dropped.** `tool_call_start`/`tool_call_end` frames are discarded by `_extract_text`. Only `text_response` text is spoken.
13. **Main agent TTS track name and sample rate are not set in code** **[SDK default]**. A bridge that filters tracks by name (e.g. to drop `hold-music`/`thinking-filler`) must discover the main track's name at runtime.
14. **`agent-metrics` data messages are never sent** (`_publish_latency` has no callers).
15. **Dependency pinning.** `livekit-agents` and its plugins are not in `requirements.txt`; the code comments say 1.8.0 (`_SpeechHandleContextVar` private-API import). Open: what version is deployed?
16. **`TurnDetector` from `livekit.agents.inference`.** **[UNKNOWN]** whether it needs LiveKit Cloud inference (i.e. whether it works against self-hosted LiveKit).
17. **`context.route_id` purpose is unknown** (§3 item 5). Docstring (`79`) and default (`89610`) disagree.
18. **Stale references.** `livekit_agent/views.py` and `index.html` reference `emiritus_base_agent.py` / `em_tes.py`, which are not in the repo. The `ca_core_backend_token` they require is unused by `live_kit_agent.py`.
19. **No call-duration cap or silence timeout** in the worker (§7). Open: what should end a meeting session besides the bot leaving?
20. **Recording.** Only the PSTN outbound path starts egress (`_create_livekit_call_room`). Web/SDK rooms are not recorded by the workflow-backed worker.

---

## 10. Sequence: external client joins, speaks, hears reply

```mermaid
sequenceDiagram
    autonumber
    participant C as External client (Meet bot)
    participant API as ca-core Django
    participant LK as LiveKit server
    participant W as live_kit_agent.py worker
    participant WF as invoke-service/<api_route> (VoiceStreamingWorkflowRunner)

    C->>API: POST /api/v1/chat/voice-assistant/livekit-web-token {voice_integration_id}<br/>(Authorization: Bearer <company API key>)
    API-->>C: {url, token (metadata.voice_integration_id), room "web-…", identity}
    C->>LK: connect(url, token); publish mic track
    LK->>W: auto-dispatch job for new room
    W->>LK: join; wait_for_participant() → C
    W->>W: read voice_integration_id → build TTS
    Note over W: non-SIP ⇒ treated as outbound:<br/>waits ≤30 s for sip.callStatus
    W->>LK: publish "hold-music"
    W->>WF: POST text="hello" (Bearer CA_CORE_BACKEND_TOKEN, X-Company-ID)
    WF-->>W: {"event":"workflow_started","run_id"} + {"text_response":…} stream
    W->>LK: stop hold music; TTS audio + lk.transcription
    LK-->>C: agent audio + transcripts
    C->>LK: user speech (mic)
    LK->>W: audio → VAD → Deepgram STT → TurnDetector commit
    W->>WF: POST committed transcript (same session_id)
    WF-->>W: streamed text_response tokens
    W->>LK: TTS audio (interruptible, adaptive)
    LK-->>C: reply audio
    opt preemptive/interrupted reply
        W->>API: POST /api/v1/chat/voice-assistant/cancel-workflow-run {run_id, scope}
    end
    C->>LK: disconnect
    LK->>W: participant left → job shutdown
    W->>API: POST invoke-service/crm-helpdesk/ (full transcript)
```
