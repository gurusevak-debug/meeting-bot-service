# Meet bot audio pipeline: current state and LiveKit bridge touch points

> **Status: implemented as LiveKit-only voice.** See the spec in `.kiro/specs/livekit-only-voice/` (requirements, design, tasks) and the README section "Speaking through the Cygnus LiveKit agent". There is no voice-mode switch. A `can_speak` bot always bridges to the Cygnus agent, and only one speaking bot per meeting is allowed. The caption → LLM → TTS path (`AIResponder`, `bots/ai/`, `bots/tts/`, `bots/stt/`, `turn_taking.py`) was deleted, along with `Bot.system_prompt`, `Meeting.opening_done` and `Meeting.active_responder*` (migration 0007). §1–§10 below are the **pre-implementation snapshot** this design was based on. Where they describe that removed code they are historical. The file list at the end shows what was actually built.

This document describes how the meet-bot repo handles audio, captions, and AI replies today. It also identifies where a `livekit_bridge` module would connect to the fixed Cygnus LiveKit worker described in `docs/livekit-integration/cygnus-livekit-entrypoint.md` (referred to as "the Cygnus doc").

All paths are relative to the repo root. Django code lives under `meet_bot/` (`meet_bot/manage.py`, project package `meet_bot/meet_bot/`, single app `meet_bot/bots/`). Tags:

- **[verified]**: checked by running a command during this investigation.
- **[not verified]**: inferred from code, not run.
- **[UNKNOWN]**: could not be determined from the repo.

> **What changed since the snapshot:** a speaking bot now gets a per-bot capture sink `meet_out_<id>`. It is created before Chrome starts, Chrome plays into it (`PULSE_SINK`, no `--mute-audio`), and it is removed on every exit path. Non-speaking bots still run Chrome with `--mute-audio`. The bridge starts only after `is_in_meeting()` is True. The §2/§6 notes about `--mute-audio` and the missing capture sink, and §5's `AIResponder` gate, no longer describe speaking bots.

`MEETBOT-LIVEKIT-INTEGRATION.md` (repo root) is an earlier **proposal** and is marked superseded. Where it disagrees with the code, the code wins. Its device names `agent_out` / `agent_mic` do not exist in `meet_bot/`. The real sinks are `meet_out_<id>` (meeting audio to the agent) and `vmic_<id>` (agent audio to the meeting).

---

## 1. Process layout

### Django project and app
- Settings: `meet_bot/meet_bot/settings.py`. `INSTALLED_APPS` holds `rest_framework`, `rest_framework.authtoken`, `channels`, and `bots`. There is only one app.
- ASGI: `meet_bot/meet_bot/asgi.py::application`, a `ProtocolTypeRouter` that serves HTTP through Django and websockets through `bots/routing.py::websocket_urlpatterns`.
  - `ws/bots/<id>/live/` → `LiveViewConsumer`
  - `ws/bots/<id>/talk/` → `TalkConsumer`
  - Both are in `bots/consumers.py`. They relay to the bot's internal `127.0.0.1` ports.
- HTTP: `meet_bot/meet_bot/urls.py` → `api/` → `bots/urls.py` (DRF router with `MeetingViewSet` and `BotViewSet` in `bots/views.py`).

### Management commands (`meet_bot/bots/management/commands/`)
- `launch_bot.py::Command.handle` (CLI): calls `elect_and_create_bot(url, name)`, then `BotController(bot.id, max_seconds).run()`. It blocks until the bot finishes.
- `run_bot.py::Command.handle` runs `BotController(bot_id, max_seconds).run()` for a bot row that already exists. The join API uses it.

### Workers
- **No Celery, no Redis.** A grep for `celery`/`redis` in `meet_bot/` and `requirements.txt` finds nothing. They are planned as `ALL_TASKS.md` P7, which is `[ ]`.
- Threads inside each bot process:
  - `AIResponder._loop` (`bots/bot_controller/ai_responder.py`) is a daemon thread, started only when the bot can speak (§5).
  - `AudioInjector` runs a `websockets.sync.server.serve(...).serve_forever` daemon thread (`bots/live/audio_inject.py::AudioInjector.start_server`).
- Child processes per bot:
  - Xvfb (via `pyvirtualdisplay.Display` in `GoogleMeetAdapter.start`)
  - Chrome plus chromedriver (Selenium)
  - `x11vnc` and `websockify` (`bots/live/screen_streamer.py::ScreenStreamer.start`)
  - one long-lived `pacat` (`AudioInjector.start_server`)
  - a short-lived `paplay` for each spoken reply (`bots/tts/playback.py`)

### Docker container (`Dockerfile`, `docker-entrypoint.sh`, `docker-compose.yml`)
- Base image `ubuntu:22.04`. apt packages: `python3`, `xvfb`, `x11vnc`, `novnc`, `websockify`, `pulseaudio`, `pulseaudio-utils`, `alsa-utils`, `libasound2-plugins`. Google Chrome stable comes from a `.deb`.
- `/etc/asound.conf` routes ALSA to PulseAudio. The Chrome policy `/etc/opt/chrome/policies/managed/audio_capture.json` sets `{"AudioCaptureAllowed": true}`.
- Env: `XDG_RUNTIME_DIR=/tmp/pulse-runtime`, `PULSE_SERVER=unix:/tmp/pulse-runtime/pulse/native` (Dockerfile `ENV`).
- `docker-entrypoint.sh`:
  1. Starts **one shared PulseAudio daemon** for the container: `pulseaudio --daemonize=yes --exit-idle-time=-1`. No custom `default.pa` and no modules are loaded at startup.
  2. Runs `collectstatic`.
  3. Runs `migrate`.
  4. Runs `exec "$@"`.
- `CMD`: `daphne -b 0.0.0.0 -p 8000 meet_bot.asgi:application`. The container runs as user `app` (uid 1000).
- Compose services: `db` (postgres:16), `app` (this image, `env_file: .env`, `DATABASE_URL` overridden to `db`), and `proxy` (traefik v3.6 with TLS).

### How a bot starts and stops
1. `POST /api/bots/join/` is handled by `bots/views.py::BotViewSet.join` and requires `IsAuthenticated` (DRF `TokenAuthentication`). The body is validated by `JoinRequestSerializer` (`meeting_url`, `name`, `max_seconds`, `can_speak`, `system_prompt`).
2. `bots/bot_controller/bot_controller.py::elect_and_create_bot` runs under `@transaction.atomic`. It does `get_or_create` on an ACTIVE `Meeting` for the URL. The role is `TRANSCRIBER` unless `Meeting.has_active_transcriber()`, which checks for a transcriber with a heartbeat in the last `Bot.HEARTBEAT_TIMEOUT_SECONDS = 60`.
3. `bots/views.py::spawn_bot_process` runs `subprocess.Popen([sys.executable, manage.py, "run_bot", "--bot-id", id, "--max-seconds", n], start_new_session=True)` and logs to `/tmp/meetbot_<object_id>.log`. This gives one OS process per bot, inside the same container as daphne.
4. `BotController.run` (sequence in §6) ends when one of these happens:
   - the meeting is left (`is_in_meeting()` becomes False),
   - `max_seconds` elapses (default 3600),
   - an exception occurs.

   Its `finally` block stops the AI thread, the audio server, and the screen stream, flushes captions, calls `adapter.leave()` (`driver.quit()` plus Xvfb stop), and calls `_finish()`. `_finish` marks the bot ENDED and marks the meeting ENDED when no bots remain active.
5. There is no stop API and no reaper (P8 is `[ ]`). A killed process leaves its row in a non-final state. Only the heartbeat makes it non-blocking.

---

## 2. PulseAudio setup

There is one daemon per container (started in `docker-entrypoint.sh`). Every bot process creates its **own** devices at runtime with `pactl`. Bot ids are unique, so the names never collide.

| Device | Type / module | Exact args | Created in | Purpose |
|---|---|---|---|---|
| `vmic_<bot.object_id>` | sink, `module-null-sink` | `sink_name=vmic_<id> sink_properties=device.description=vmic_<id>` | `AudioInjector.create_mic` (`bots/live/audio_inject.py`) | Everything the bot "says" is played here (talk-in `pacat` and TTS `paplay`) |
| `vmic_<id>.monitor` | source (implicit monitor of the sink above) | – | automatic | Raw monitor. Chrome refuses `*.monitor` sources (docstring of `AudioInjector`) |
| `vmic_<id>_mic` | source, `module-remap-source` | `master=vmic_<id>.monitor source_name=vmic_<id>_mic source_properties=device.description=Virtual_Microphone` | `AudioInjector.create_mic` | **Chrome's microphone** |
| `meeting_audio_<bot.name>` | sink | **never created** (see below) | – | Intended to be Chrome's speaker output when STT is on |

**Chrome microphone.** `BotController._start_virtual_mic` sets `os.environ["PULSE_SOURCE"] = self._audio.mic_source`, which is `vmic_<id>_mic`. This happens before `adapter.start()` launches Chrome. The module ids are kept in `AudioInjector._module_id` / `_remap_module_id` and unloaded in `AudioInjector.stop`.

**Chrome output (speaker).** This is set in `GoogleMeetAdapter.start` (`bots/google_meet/google_meet_adapter.py`):
- If `settings.STT_PROVIDER` is empty, Chrome gets `--mute-audio`. **No meeting audio reaches PulseAudio at all.**
- Otherwise, `os.environ["PULSE_SINK"] = f"meeting_audio_{self.display_name}"`, with the comment "created in H2".
  - Nothing in the repo loads that sink. Only `google_meet_adapter.py` and `bot_controller.py::_run_stt_loop` mention it.
  - The name uses the display name (e.g. `Meet Bot`, which contains a space), not the object id. Two bots with the same name would share it.
  - What Chrome or PulseAudio does when `PULSE_SINK` names a missing sink **[not verified]**. It probably falls back to the default sink or fails the stream.
  - `.env.example` sets `STT_PROVIDER=deepgram`, so a stock copy of `.env` takes this branch.
- What is in the default sink depends on the stock `default.pa` (likely `module-always-sink` → `auto_null`) **[not verified]**.

**Consequence for LiveKit.** Capturing meeting audio needs three changes, which the bridge task would make:
1. Create a per-bot output sink, e.g. `meet_out_<id>` (null sink).
2. Point `PULSE_SINK` at it before Chrome starts.
3. Stop passing `--mute-audio` for bots that bridge to the agent.

*(Implemented: speaking bots get `meet_out_<id>`, `PULSE_SINK` and no `--mute-audio`.)*

Agent audio would keep using `vmic_<id>`. Using different sinks for meeting output and agent input prevents echo (the agent hearing itself).

---

## 3. Current speaking path (TTS → meeting)

1. `AIResponder.run_once` gets reply text from `get_response_provider().generate_reply(...)`.
2. It calls `get_tts_provider().synthesize(reply)`, which returns **complete WAV bytes**. There is no streaming.
   - Factory: `bots/tts/__init__.py::get_tts_provider`, optionally wrapped in `FallbackTTSProvider` (`bots/tts/fallback.py`).
   - Formats:
     - `GeminiTTSProvider`: raw PCM wrapped by `bots/tts/base.py::pcm_to_wav(rate=24000, channels=1, sample_width=2)`, so **24 kHz mono s16**.
     - `DeepgramTTSProvider`: `encoding=linear16&container=wav&sample_rate=24000`, so **24 kHz s16 WAV**.
     - `OpenAITTSProvider`: `response_format: "wav"`. Rate is the provider default **[not verified]**.
3. `bots/tts/playback.py::play_wav_into_meeting` runs `subprocess.run(["paplay", f"--device={audio_injector.sink_name}"], input=wav_bytes, check=True)`.
   - The call is **blocking**. The whole WAV is written to stdin in one go, and `paplay` reads the WAV header for rate and channels. PulseAudio resamples to the sink.
4. Chrome captures `vmic_<id>_mic`, so meeting participants hear the reply.

**Talk-in (human mic) path.** It shares the same sink:
- Browser (`bots/templates/bots/session.html`, or `TALK_PAGE_HTML` in `bots/views.py`) sends `AudioContext({sampleRate:16000})` Int16 frames. They go through `TalkConsumer` to `AudioInjector._handle_connection`, which writes them to a long-lived `pacat --playback --device=vmic_<id> --format=s16le --rate=16000 --channels=1 --latency-msec=100`.
- One `stdin.write` + `flush` is made per websocket message. With `ScriptProcessor(4096)` that is 4096 samples, about 256 ms per chunk.
- PulseAudio mixes `pacat` and `paplay` inside the sink.

**Interrupt / flush today.**
- `paplay` is not interruptible. `subprocess.run` keeps no handle. The only way out is killing it externally (e.g. `pkill paplay`, which would hit every bot in the container).
- `AIResponder.stop` sets an event and joins with `timeout=5`. It does not stop playback in progress.
- There is no barge-in. If a human talks over the bot, nothing stops the bot.
- For LiveKit playback, the bridge would hold a `Popen`/`asyncio` subprocess handle for its own `pacat`. To flush:
  - Terminate it. At most about `--latency-msec` of audio stays buffered.
  - Or use `pactl` `suspend-sink`/`unload` on a dedicated sink.

  Cygnus already handles interruption on its side (`interruption: adaptive`, Cygnus doc §4). The bridge only needs to stop its own buffering promptly.

---

## 4. Caption path

| Step | Where |
|---|---|
| Enable captions | `GoogleMeetAdapter.enable_captions(timeout=60)`. It clicks `TURN_ON_CAPTIONS_SELECTOR = 'button[aria-label="Turn on captions"]'` and confirms with `TURN_OFF_CAPTIONS_SELECTOR`, retrying for 60 s. It is called **only by the transcriber**, in `BotController._transcribe` |
| Poll DOM | `GoogleMeetAdapter.read_captions` searches the region `CAPTION_REGION_SELECTOR = 'div[role="region"][aria-label="Captions"]'` for rows `.nMcdL`, speaker `.NWpY1d`, and text `.ygicle`. It keeps the last row per speaker and returns `[{speaker_id, speaker_name, text}]` |
| Controller loop | `BotController._transcribe`: `while adapter.is_in_meeting() and time.time() < deadline:` → `_heartbeat()` → `self.tracker.observe(adapter.read_captions())` → `self.manager.upsert_caption(event)` → `self.manager.process()` → `time.sleep(self.poll_seconds)` (default 1.0 s) |
| Finalize | `bots/bot_controller/caption_tracker.py::CaptionTracker`. A line is final when its text is unchanged for 3 s (`stable_seconds`), the row disappears, or `flush()` is called. Prefix dedup happens in `_finalize` |
| Persist | `ClosedCaptionManager._save` (`closed_caption_manager.py`) saves only `is_final` rows and sets `source_uuid = f"{device_id}-{caption_id}"`. It then calls `TranscriptStore.save_utterance` (`transcript_store.py`) |
| Fallback | If captions fail and `STT_PROVIDER` is set, `BotController._run_stt_loop` runs `parec` on `meeting_audio_<name>.monitor` and saves via `bots/stt/save.py::save_stt_segments`. P20 is `[ ]`. That sink is never created (§2), and `parec` runs without a duration limit inside `subprocess.run(timeout=secs+5)`, so this path is not functional |
| Final flush | `BotController._save_final_captions` in the `finally` block |

Models (`bots/models.py`):
- `Meeting`: `object_id` (`mtg_…`), `meeting_url`, `state` (active/ended), `ended_at`, `active_responder_turn` (BigInt), `active_responder`, `opening_done`.
- `Bot`: `object_id` (`bot_…`), `meeting` FK, `name`, `role` (transcriber/listener), `state` (ready/joining/joined/ended/failed), `settings` JSON (`live`/`talk` ports), `last_heartbeat`, `can_speak`, `system_prompt`.
- `Participant`: `meeting` FK, `uuid` (here the speaker display name, from `speaker_id`), `full_name`, `is_host`, `is_bot`. Unique per (`meeting`, `uuid`).
- `Utterance`: `meeting` FK, `participant` FK (PROTECT), `text`, `timestamp_ms`, `duration_ms`, `is_final`, `source` (`closed_caption`/`deepgram`/`whisper`), `source_uuid` (unique).

---

## 5. Where the caption → LLM call happens, and the feature flag

The LLM is not called from the caption loop directly. The two are decoupled through the DB:

1. **Gate**: `BotController.run`, the block `if self.bot.can_speak and self.enable_media and self._audio is not None:`. It calls `register_self_participant(...)` and then starts `AIResponder(...)`. This runs for **every** speaking bot, whatever its role.
2. **Loop**: `AIResponder._loop` first calls `_open_if_configured()`, then runs `run_once()` every `poll_seconds`.
3. **Turn detection**: `bots/bot_controller/turn_taking.py::turn_boundary_reached`. The last non-bot `Utterance` must have ended `TURN_SILENCE_SECONDS` ago (default 2.0).
4. **Single responder**: `claim_turn` does an atomic `UPDATE` on `Meeting.active_responder_turn`.
5. **LLM call**: `bots/ai/context.py::build_context` (last 20 utterances), then `bots/ai/__init__.py::get_response_provider()` (selected by `settings.AI_RESPONSE_PROVIDER`: `gemini` | `cygnus`), then `.generate_reply(context, session_id=meeting.object_id)`.
   - `bots/ai/cygnus.py::CygnusResponseProvider` is today's direct HTTP integration with Cygnus. It POSTs `invoke-service/{CYGNUS_WORKFLOW}/` and sends only the last utterance text.

**What was built (no flag).** `AIResponder` and the gate above were removed. For a `can_speak` bot, `BotController` starts the `LiveKitBridge` once admitted, with `vmic_<id>` as the playback sink and `meet_out_<id>.monitor` as the capture source. The caption transcriber loop (`_transcribe`) is unchanged, so the shared transcript keeps working.
- `GoogleMeetAdapter` has an `output_sink` attribute, which `BotController` sets before `start()`. When it is set, `start()` sets `PULSE_SINK` and leaves Chrome unmuted. Otherwise it passes `--mute-audio`.
- Settings and `.env.example` have one LiveKit voice section (§8).
- Only one bot per meeting runs the bridge. `can_speak` is the opt-in, and a second live speaking bot for the same meeting is rejected (409 / `CommandError`). The bot's role still follows the transcriber rule.

---

## 6. Lifecycle hooks

Sequence in `BotController.run`:

1. `_set_state(JOINING)` → `_heartbeat()`
2. `_start_virtual_mic()` creates the PulseAudio devices and sets `PULSE_SOURCE`.
3. `adapter.start()`
4. `adapter.join()`
5. `_set_state(JOINED)`
6. `_start_screen_stream()` → `_start_audio_server()` → optional `AIResponder.start()`
7. `_transcribe()` or `_listen()`

**"Joined" is detected late and imprecisely.**
- `GoogleMeetAdapter.join`:
  - `driver.get(url)`
  - `time.sleep(10)`
  - types the name into `NAME_INPUT_SELECTOR = 'input[aria-label="Your name"]'` and presses **ENTER**
  - logs "Clicked a join button"

  It never clicks a button. `JOIN_BUTTON_TEXTS` and `_click_button_with_text` are defined but unused.
- `Bot.State.JOINED` is set right after `join()` returns, while the bot is still in the lobby.
- **Actually in the meeting**: `BotController._wait_until_in_meeting` polls `GoogleMeetAdapter.is_in_meeting()` until it returns True. That method checks for the caption toggle buttons ("Turn on/off captions"). Both `_transcribe` and `_listen` call `_wait_until_in_meeting` first. This is the right hook for "start bridge / connect to LiveKit".
- **Note**: `AIResponder` is started **before** admission (in `run`, ahead of `_transcribe`/`_listen`). Its `_open_if_configured` can therefore speak the opening while the bot waits in the lobby **[not verified at runtime]**.

**"Left meeting".**
- The `while adapter.is_in_meeting() and time.time() < deadline` loops in `_transcribe` / `_listen` exit when the caption buttons disappear: removed by the host, meeting ended, or a page change.
- They also exit when the deadline passes, on `KeyboardInterrupt`, or on any exception.
- Every path reaches the `finally` block in `run`. That is the stop hook for the bridge (stop it before `_stop_audio_server()` unloads `vmic_<id>`).
- There is no explicit "Leave call" click. Chrome is just quit (`GoogleMeetAdapter.leave`).

**Mute state at join.**
- Before the join, the code does nothing about the mic or camera on the pre-join screen. `--use-fake-ui-for-media-stream` auto-grants permission.
- After admission, **both** `_transcribe` and `_listen` call `GoogleMeetAdapter.ensure_unmuted()` **unconditionally**, even when `can_speak=False`. It returns immediately if `button[aria-label*="Turn off microphone"]` exists. Otherwise it clicks `TURN_ON_MIC_SELECTOR = 'button[aria-label*="Turn on microphone"]'`, retrying for 15 s.
- So every bot ends up **unmuted** (best effort). Its mic only carries what is played into `vmic_<id>`.
- The camera is never handled. There is no fake video device.

---

## 7. asyncio, Python version, livekit package

- **Python**:
  - Local venv: 3.10.12 **[verified: `venv/bin/python3.10`, `python3 --version`]**.
  - Docker: `ubuntu:22.04` apt `python3`, which is 3.10.x **[not verified by building the image]**. The image uses system `pip3`, not a venv.
- **Current concurrency model**:
  - The bot process is synchronous. Selenium runs on the main thread.
  - The helpers are plain threads (`AIResponder`, the `websockets.sync` server).
  - There is no running event loop in the bot process.
  - Daphne's process does run asyncio (Channels consumers), but bots never run inside daphne.
- **Can asyncio run in the bot process?** Yes, by running `asyncio.run(bridge.main())` on a **dedicated daemon thread**, the same way the other helpers run. Constraints:
  - `loop.add_signal_handler` only works on the main thread. Stop the bridge through `asyncio.run_coroutine_threadsafe(bridge.stop(), loop)` from `BotController.run`'s `finally`. Do not use signals.
  - Django ORM calls from the loop must be wrapped (`asgiref.sync.sync_to_async`, which Channels already installs). Otherwise Django raises `SynchronousOnlyOperation`.
  - `close_old_connections()` is used in the existing threads (`AIResponder._loop`, `_set_state`). Do the same here.
  - Real-time audio pumping on a thread competes with the main thread for the GIL. Selenium polling is mostly I/O wait, so this should be fine **[not verified]**.
- **Alternative**: a separate child process per bot, e.g. `manage.py run_livekit_bridge --bot-id N`, spawned by the controller. It isolates crashes and the GIL, but adds a process to supervise. The thread approach is the smaller change and keeps "one OS process per bot".
- **livekit package**:
  - `livekit==1.1.14` publishes `livekit-1.1.14-py3-none-manylinux_2_28_x86_64.whl`, and pip downloaded it for Python 3.10 **[verified via `pip download`]**.
  - `manylinux_2_28` needs glibc ≥ 2.28. Ubuntu 22.04 ships 2.35.
  - Resolving `requirements.txt` + `livekit==1.1.14` + `livekit-api==1.2.0` together, as binaries only, succeeded **[verified]**. It pulls in `livekit-protocol 1.1.27`, `protobuf 7.36.2`, `aiohttp 3.14.5`, `numpy 2.2.6`, `types-protobuf`.
  - No full `docker build` was run. The image is x86_64-only (Chrome amd64 `.deb`).

---

## 8. Settings and env vars

- Mechanism: `django-environ`. `env = environ.Env(DEBUG=(bool, False))` and `environ.Env.read_env(REPO_ROOT / ".env")` in `meet_bot/meet_bot/settings.py`. Each setting is a module-level constant, e.g. `CYGNUS_BASE_URL = env("CYGNUS_BASE_URL", default=...)`. Code reads `django.conf.settings.X`.
- In Docker, compose `env_file: .env` injects the same variables. `DATABASE_URL` is overridden in `docker-compose.yml`.
- Documented defaults live in `.env.example`, which has one section per feature (P13, P14, P19, P20, and "Cygnus workflow AI provider").
- Existing Cygnus settings: `CYGNUS_BASE_URL`, `CYGNUS_WORKFLOW`, `CYGNUS_MOBILE_NUMBER`, `CYGNUS_AUTH_TOKEN`, `CYGNUS_COOKIE`.
- *(Implemented: the old Cygnus HTTP-provider settings above were removed with `bots/ai/`. The voice settings are `TOKEN_MODE` (`self` | `cygnus`), `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `CYGNUS_API_URL`, `CYGNUS_API_KEY`, `VOICE_INTEGRATION_ID`, `LIVEKIT_EXCLUDED_TRACKS`, `LIVEKIT_PLAYBACK_LATENCY_MS` and `LIVEKIT_SET_CALL_ACTIVE`. There is no voice-mode setting.)*
- Where the new ones were planned to go: a LiveKit voice block in `settings.py` and a matching section in `.env.example`.
  - `CYGNUS_API_URL`: base for `POST /api/v1/chat/voice-assistant/livekit-web-token` (Cygnus doc §1.1 B). Open question: should this reuse `CYGNUS_BASE_URL`?
  - `CYGNUS_API_KEY`: company API key, sent as `Authorization: Bearer <uuid>` (Cygnus doc §2.1). It is distinct from `CYGNUS_AUTH_TOKEN`.
  - `VOICE_INTEGRATION_ID`: sent as `{"voice_integration_id": ...}`.
- In `TOKEN_MODE=cygnus` the LiveKit URL and token come back from the token endpoint, so no `LIVEKIT_*` secrets are needed. `TOKEN_MODE=self` mints the token locally from `LIVEKIT_*`.

---

## 9. Speaker / participant names in the DOM

- **What exists**: the caption rows carry the speaker name. `CAPTION_SPEAKER_SELECTOR = ".NWpY1d"` inside `CAPTION_ROW_SELECTOR = ".nMcdL"` (`google_meet_adapter.py`). `read_captions` uses that name as both `speaker_id` and `speaker_name`, falling back to `"unknown"`, and it ends up as `Participant.uuid` / `full_name`. There is no stable per-device id. Two people with the same display name merge.
- These selectors are obfuscated Meet class names and are likely to break when Meet changes.
- They are only available when captions are on, which is only in the transcriber bot.
- **What does not exist**:
  - no active-speaker / speaking-indicator reading
  - no participant-list scraping
  - no host detection (`Participant.is_host` is never set)
  - no per-participant audio
- Meet's audio output is one mixed stream, and Cygnus links only the first remote participant (Cygnus doc §5, §9.7). So Cygnus hears mixed audio with no attribution.
- Speaker attribution in the DB can still come from captions running in parallel.
- The bot's own captions are tagged `is_bot` by `register_self_participant` / `mark_bot_participant`. This relies on Meet showing the bot under exactly `Bot.name`.

---

## 10. Open questions and hard-coded values

### Open questions
1. **Which bot bridges?** `can_speak`, the transcriber, or a new flag? Exactly one Cygnus session per meeting is needed.
2. **Transcript of the agent and users when bridging.**
   - Cygnus publishes `lk.transcription` text streams (Cygnus doc §6). Do we store them?
   - Storing them needs a new `Utterance.Source` choice (e.g. `livekit`) plus a migration, or we keep captions as the only source.
   - Will the agent's own voice also show up in Meet captions under the bot's name? It is ignored by `is_bot`, but duplicated in the transcript.
3. **Greeting and latency.**
   - Cygnus treats any non-SIP participant as outbound and waits up to 30 s before its synthetic "hello" greeting, with hold music (Cygnus doc §9.2, §9.11).
   - It also POSTs a crm-helpdesk run at the end of every call (§9.9).
   - Is that acceptable in a meeting? None of it can be changed from this repo.
4. **Hold music / filler tracks.** Play every remote audio track into `vmic_<id>`, or filter by track name? The main TTS track name is an SDK default (Cygnus doc §9.13).
5. **Sample rate.** LiveKit frames are typically 48 kHz. Use `pacat --rate=48000`, or resample? Talk-in uses 16 kHz and Gemini/Deepgram TTS use 24 kHz. PulseAudio mixes differing rates fine **[not verified for latency]**.
6. **Room naming and identity.** These are decided by the token endpoint (`web-<hex>`). The bot cannot choose them. One room per bot session is assumed.
7. **Behavior when the bot is never admitted.** The bridge should start only after `_wait_until_in_meeting` returns True.
8. **Echo.** The bridge must not capture `vmic_<id>.monitor`, only the new Chrome output sink.
9. **Running alongside talk-in.** A human can still talk into `vmic_<id>` while the agent speaks. Should that be allowed while bridging?

*(Decided in `.kiro/specs/livekit-only-voice/`: Q1 is `can_speak` with one speaking bot per meeting. Q2: captions stay the only transcript source, with no new `Utterance.Source`. Q7: the bridge starts after admission. Q8: capture only from `meet_out_<id>.monitor`. Q9: Talk_In stays allowed, and the meeting hears it but the agent does not.)*

### Hard-coded values
- Timing: `time.sleep(10)` in `GoogleMeetAdapter.join`. Xvfb and window size `1280x720`. Timeouts: `enable_captions` 60 s, `ensure_unmuted` 15 s, `set_page_load_timeout(30)`.
- Meet selectors: all module constants at the top of `google_meet_adapter.py`, including the English aria-labels "Turn on captions" and "Your name".
- Join handling: `JOIN_BUTTON_TEXTS` is unused, and the join depends on ENTER.
- Caption and turn tuning:
  - `CaptionTracker(stable_seconds=3.0)`
  - `ClosedCaptionManager.EVICT_AFTER = 60s`
  - `build_context(limit=20)`
  - `Bot.HEARTBEAT_TIMEOUT_SECONDS = 60`
  - `BotController(poll_seconds=1.0)`, `max_seconds=3600`
- Audio formats:
  - talk-in `pacat` `16000 Hz / 1 ch / s16le / 100 ms latency` (`AudioInjector.__init__` defaults)
  - TTS 24 kHz (`pcm_to_wav`, Deepgram URL)
- Paths: logs at `/tmp/meetbot_<id>.log`, screenshots at `/tmp/meetbot_<id>_<label>.png`, `NOVNC_WEB_DIR = "/usr/share/novnc"`.
- Cygnus HTTP provider: `"language": "en"`, `"timezone": "Asia/Calcutta"`, `timeout=60`, and the URL template `/api/v1/api-controller/invoke-service/{workflow}/` (`bots/ai/cygnus.py`).
- Sink names:
  - `meeting_audio_{display_name}` (uses the name, not the id, and is never created)
  - `vmic_{object_id}`
- Bindings: internal ports are bound to `127.0.0.1` (`ScreenStreamer`, `AudioInjector`, both unauthenticated). Public access goes only through the token-checked consumers.

---

## Files of the `livekit_bridge` module (as built)

**`meet_bot/bots/livekit_bridge/`**
- `__init__.py`
- `config.py`: `BridgeConfig.from_settings()`, `voice_config_problems()` (the one config check used by the join API and `launch_bot`), `reconnect_delay()`, and the name helpers `room_name` (`meet-<id>`), `participant_identity` (`meetbot-<id>`) and `capture_sink_name` (`meet_out_<id>`).
- `token_source.py`: `SelfMintedTokenSource` (`TOKEN_MODE=self`) and `CygnusTokenSource` (`TOKEN_MODE=cygnus`, which POSTs `/api/v1/chat/voice-assistant/livekit-web-token` with `CYGNUS_API_URL`, `CYGNUS_API_KEY` and `VOICE_INTEGRATION_ID`), plus `token_source_for()`, `LiveKitCredentials` and `TokenError`. Credentials are fetched once per connect attempt.
- `tokens.py`: `mint_token()` (used by self mode) and LiveKit URL helpers. It has no Django imports.
- `bridge.py`: `LiveKitBridge`. It covers:
  - asyncio on its own daemon thread, plus `start()`/`stop()`
  - `rtc.Room` connect, bounded reconnect (at most 5 retries), and `on_state` for Voice_Status
  - publishing `meet_out_<id>.monitor` through `parec` as track `meet-audio` (48 kHz mono)
  - playing agent tracks through `pacat` into `vmic_<id>`, skipping `LIVEKIT_EXCLUDED_TRACKS`
- `pulse.py`: `NullSink` (creates and removes `meet_out_<id>`), `ManagedProcesses`, and the `pactl` helpers. It has no Django imports.
- `levels.py`: audio level meters for the periodic INFO line.

**Also added**
- `meet_bot/bots/bot_controller/voice_status.py`: `VoiceStatusWriter` (writes `Bot.settings["voice"]`) and `merge_bot_setting`.
- `meet_bot/bots/migrations/0007_remove_voice_loop_fields.py`: drops `Bot.system_prompt`, `Meeting.opening_done`, `Meeting.active_responder` and `Meeting.active_responder_turn`. No `Utterance.Source` was added, so captions stay the only transcript source.
- Tests, all using a fake `rtc`, fake PulseAudio tools and `httpx.MockTransport`: `test_livekit_bridge.py`, `test_livekit_wiring.py`, `test_token_source.py`, `test_voice_config.py`, `test_voice_status.py`, `test_speaking_claim.py`, `test_cleanup_paths.py`, `test_transcript_parity.py`, `test_launch_bot.py`, `test_migration_0007.py`, `test_removals.py`, and the `*_properties.py` property tests.

**Touched**
- `bot_controller/bot_controller.py`: creates `meet_out_<id>` before Chrome for speaking bots, starts the bridge after admission, and stops the bridge, then `meet_out`, then vmic in cleanup. `elect_and_create_bot` enforces one speaking bot per meeting.
- `google_meet/google_meet_adapter.py`: `output_sink` sets `PULSE_SINK` and Chrome is unmuted. Otherwise it runs with `--mute-audio`.
- `views.py` / `serializers.py` / `launch_bot.py`: the config check (503 / `CommandError`), speaking conflicts (409), `system_prompt` rejected, and `voice` in bot responses.
- `meet_bot/settings.py`, `.env.example`, `requirements.txt` (`livekit==1.1.14`, `livekit-api==1.2.0`, `numpy==2.2.6`; `google-genai` removed).
- Docs: `README.md`, `AGENTS.md`, `ALL_TASKS.md` (P21), `task.md`.
- `Dockerfile`: no change expected. Docker image verification is still pending (spec task 12.2).
