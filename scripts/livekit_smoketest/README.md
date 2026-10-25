# LiveKit smoke test (Cygnus voice worker as a black box)

These scripts prove, outside Django, Chrome and Meet, that this repo can join a Cygnus LiveKit room as an external client. They also measure how the worker behaves. Background reading:

- `docs/livekit-integration/cygnus-livekit-entrypoint.md` (Cygnus doc)
- `docs/livekit-integration/meetbot-audio-pipeline.md`

| File | What it does |
|---|---|
| `smoke_file.py` | Streams a WAV directly into a LiveKit mic track. No PulseAudio needed. |
| `smoke_pulse.py` | Same conversation, routed through PulseAudio devices that mirror the bot's layout, with audio-path diagnostics and a verdict. For `docker exec`. |
| `common.py` | Shared code: room events, track recording, transcripts, the `--set-call-active` experiment, timeline and summary. |
| `tokens.py` | Token sources: `--token-mode self` (mint locally) or `--token-mode cygnus` (Cygnus endpoint). |
| `diagnostics.py` | Level meters (RMS/peak in dBFS) and the verdict block. |
| `pulse.py` | `pactl` snapshots, the smoke-test PulseAudio devices, and child processes with stderr and exit-code logging. |
| `_repo_path.py` | Puts `meet_bot/` on `sys.path`. |

`tokens.py`, `pulse.py` and `diagnostics.py` are thin layers over the bot's own Django-free modules in `meet_bot/bots/livekit_bridge/` (`tokens.py`, `pulse.py`, `levels.py`). The smoke test and the real bot therefore mint tokens, drive `parec`/`pacat` and meter audio with the same code. Django is not needed. `_repo_path.py` finds that code in this order: `$MEETBOT_DJANGO_DIR`, the repo checkout, then `/app/meet_bot` inside the bot image.

## Before you start

Checklist (see `docs/livekit-integration/cygnus-livekit-entrypoint.md`):

- [ ] Cygnus (ca-core-backend) is running, and so is its LiveKit worker (`chat/demo/voice_assistant/live_kit_agent.py`).
- [ ] `--token-mode cygnus` only: a TEST VoiceIntegration exists with `voice_framework=livekit`, and its LiveKit credentials belong to the SAME LiveKit project the worker is registered on.
- [ ] `--token-mode cygnus` only: a company API key exists for the company that owns that VoiceIntegration. How to create one is not documented here; ask the Cygnus owners.
- [ ] `--token-mode self` only: you have the worker's own `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`, so it auto-dispatches into our room. Where they are kept is not documented here; ask the Cygnus owners.
- [ ] A recorded English question WAV is ready (16-bit PCM, any sample rate or channel count).
- [ ] You accept that each run is a REAL call: Cygnus speaks a synthetic "hello" greeting first and posts a crm-helpdesk run at the end.

The settings are the same ones the bot uses; they are listed, with the mode each one needs, in the `# ---- LiveKit voice (Cygnus agent) ----` section of `.env.example`.

### Loading `.env` for the scripts

The scripts do NOT read `.env` themselves; they only use `os.getenv`.

- Host: `set -a; . ./.env; set +a`
- Docker: `docker exec --env-file .env <container> python3 smoke_pulse.py ...`

Values must be UNQUOTED and contain NO spaces: `docker --env-file` keeps quotes literally, and `source` breaks on spaces.

`CYGNUS_API_URL=http://localhost:8000` (Cygnus local dev) only reaches Cygnus from inside a container when that container runs with `--network host`; otherwise `localhost` is the container itself. The same applies to a self-hosted `LIVEKIT_URL` such as `ws://localhost:7880`.

## What the scripts do

Both scripts do the same steps:

1. Get a LiveKit token (see "Token modes" below). Only room, identity and the LiveKit host are printed. Keys, the secret and the token are never logged.
2. Connect with `livekit==1.1.14`. With `--set-call-active`, set the attribute `sip.callStatus=active` (see below). Publish a mic track, wait until the agent joins and subscribes to it (or `--agent-timeout`, default 30 s), then wait `--publish-delay` and speak.
3. Log every remote track as it is published and subscribed. Record every remote audio track to `<out-dir>/<track-name>-<n>.wav`. Log `lk.transcription` segments and attribute/metadata changes (ours and the agent's).
4. Disconnect after `--listen-seconds` (counted from connect) or on Ctrl-C. Print a timeline and a summary, ending with the line `agent joined: yes (...)` or `agent joined: no`.

## Token modes

| | `--token-mode self` (default) | `--token-mode cygnus` |
|---|---|---|
| How | Mints a token locally with `livekit-api==1.2.0` | `POST {CYGNUS_API_URL}/api/v1/chat/voice-assistant/livekit-web-token` with `Authorization: Bearer $CYGNUS_API_KEY` and body `{"voice_integration_id": ...}` (Cygnus doc §1.1 B) |
| Needs | `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`: the same values the Cygnus worker runs with | `CYGNUS_API_URL`, `CYGNUS_API_KEY`, `VOICE_INTEGRATION_ID`, and a matching VoiceIntegration row in Cygnus |
| Room / identity | `meet-smoke-<10 hex>` / `meetbot-<8 hex>` (never `human_agent`, which the worker reserves, §9.8) | `web-<12 hex>` / `web-<12 hex>` |
| Grants | `room_join`, `can_publish`, `can_subscribe`, `can_publish_data`, `can_update_own_metadata`. TTL 1 h | Cygnus's grants. These do **not** include `canUpdateOwnMetadata` (§2.2), so `--set-call-active` should be rejected |
| Metadata | `{"voice_integration_id": "<id>"}` only if `VOICE_INTEGRATION_ID` is set. Otherwise no metadata, and the worker falls back to its own env `VOICE_INTEGRATION_ID` (default 1, §1.4) | `{"voice_integration_id": "<id>"}` |

Self mode relies on automatic dispatch. The worker registers without an `agent_name`, so it joins every new room in its project (§1.2). If `live_kit_agent_direct.py` also runs on that project, a room can land on that worker instead (§9.6).

> **`LIVEKIT_API_SECRET` grants full control of that LiveKit project.** Anyone holding it can join, record or delete any room. Keep it in your shell or an untracked `.env` only. Never commit it, never bake it into a Docker image (no `ENV` or `COPY .env`), and never paste it into logs or tickets.

## `--set-call-active` (experiment)

The Cygnus worker treats every non-SIP participant as an outbound call. It waits up to 30 s for `sip.callStatus` to become `active`, `answered` or `connected` before greeting, and plays hold music meanwhile (Cygnus doc §9.2, `on_attributes_changed`). This flag sets `sip.callStatus=active` on our participant right after connecting.

- **Accepted?** `set_attributes()` in the SDK does not raise when the token lacks `canUpdateOwnMetadata`. So the script reports `accepted (server echoed …)` only when the server sends the change back to us. If it does not arrive within 5 s, the script reports `NOT confirmed`. The result appears in the timeline (`call_active_result`) and in the summary.
- **Effect on the greeting.** Compare the summary's `greeting delay` (time from agent join to the first audio on a track that is not `hold-music`/`thinking-filler`) with and without the flag.
- **Timing caveat.** The attribute is set as soon as we connect, usually *before* the agent joins. The doc only cites the worker's attribute-*change* handler. It is unknown whether the worker also checks attributes already present when it joins. If the flag is accepted but the delay stays about 30 s, that is the likely reason.

> **Before you run it against Cygnus.** Each run is a real call. Per the Cygnus doc §7 / §9.9, every call ends with a POST of the transcript to the crm-helpdesk workflow, and the worker greets with a synthetic "hello" turn (§9.11). Use a test `VOICE_INTEGRATION_ID`.

## Config

| Setting | Source |
|---|---|
| `--token-mode` | `self` or `cygnus`. Default: env `TOKEN_MODE`, else `self` |
| `LIVEKIT_URL` | **env only**. Self mode. `wss://…` (or `ws://` for a self-hosted dev server) |
| `LIVEKIT_API_KEY` | **env only, secret**. Self mode |
| `LIVEKIT_API_SECRET` | **env only, secret**. Self mode |
| `CYGNUS_API_URL` | env or `--api-url` (base URL, no path). Cygnus mode only |
| `CYGNUS_API_KEY` | **env only, secret**, so it never lands in shell history or `ps`. Cygnus mode only |
| `VOICE_INTEGRATION_ID` | env or `--voice-integration-id`. Required in cygnus mode; optional metadata in self mode |
| `--set-call-active` | off by default. See above |
| `--wav` | your recorded English question. Must be 16-bit PCM WAV; any rate or channel count is downmixed/resampled to 48 kHz mono |
| `--listen-seconds` | default 90 |
| `--out-dir` | default `./smoke_out` |
| `--publish-delay` | default 0. Seconds after the agent subscribes before speaking |
| `--agent-timeout` | default 30 |
| `--trailing-silence` | `smoke_file.py` only, default 8. Zeros after the question so VAD and turn detection can close the turn. In `smoke_pulse.py` the null-sink monitor yields silence on its own |
| `-v` | debug logging, including the SDK's |

To convert a recording, if needed:

```bash
ffmpeg -i question.m4a -ac 1 -ar 48000 -sample_fmt s16 question.wav
```

## Run locally (`smoke_file.py`)

From the repo root:

```bash
python3 -m venv /tmp/lk-smoke-venv
/tmp/lk-smoke-venv/bin/pip install -r scripts/livekit_smoketest/requirements.txt

# Self mode (default): the worker's own LiveKit project values
export LIVEKIT_URL="wss://<project>.livekit.cloud"
read -rs LIVEKIT_API_KEY && export LIVEKIT_API_KEY         # paste; not echoed
read -rs LIVEKIT_API_SECRET && export LIVEKIT_API_SECRET   # paste; not echoed
# optional: export VOICE_INTEGRATION_ID=<id>

# Or load an untracked .env (the scripts do NOT read .env themselves):
# set -a; . ./.env; set +a

cd scripts/livekit_smoketest
/tmp/lk-smoke-venv/bin/python smoke_file.py --wav ~/question.wav --out-dir ./smoke_out
# Same, with the greeting experiment:
/tmp/lk-smoke-venv/bin/python smoke_file.py --wav ~/question.wav --set-call-active --out-dir ./smoke_out_active
# Speak only after the greeting has had time to finish:
/tmp/lk-smoke-venv/bin/python smoke_file.py --wav ~/question.wav --publish-delay 35 --listen-seconds 120

# Cygnus mode (needs the VoiceIntegration row):
export CYGNUS_API_URL="https://<cygnus-host>"
read -rs CYGNUS_API_KEY && export CYGNUS_API_KEY
export VOICE_INTEGRATION_ID=<id>
/tmp/lk-smoke-venv/bin/python smoke_file.py --token-mode cygnus --wav ~/question.wav
```

`smoke_pulse.py` also runs on a Linux desktop with PulseAudio or PipeWire-pulse (`pactl info` must work). It creates and removes its own modules.

```bash
/tmp/lk-smoke-venv/bin/python smoke_pulse.py --wav ~/question.wav --out-dir ./smoke_out_pulse
```

## Run inside the bot container (`docker exec`)

The image only contains `meet_bot/`, so copy the scripts and the WAV in first. The scripts import `/app/meet_bot/bots/livekit_bridge/`, so the image must be built from a checkout that includes it (`docker compose build app`). That build also installs `livekit`, `livekit-api` and `numpy` from the main `requirements.txt`, which makes the `pip3 install` step below a no-op. The container already has PulseAudio running (`docker-entrypoint.sh`) with `PULSE_SERVER` set, plus `pactl`, `paplay`, `parec` and `pacat`.

```bash
docker compose cp scripts/livekit_smoketest app:/tmp/livekit_smoketest
docker compose cp ~/question.wav app:/tmp/question.wav
docker compose exec app pip3 install --user -r /tmp/livekit_smoketest/requirements.txt

# Self mode. -e NAME without a value passes the variable from your host shell (not shown in the command)
docker compose exec -e LIVEKIT_URL -e LIVEKIT_API_KEY -e LIVEKIT_API_SECRET -e VOICE_INTEGRATION_ID \
  -w /tmp/livekit_smoketest app \
  python3 smoke_pulse.py --wav /tmp/question.wav --set-call-active --out-dir /tmp/smoke_out

# Or pass a whole env file (values must be unquoted, no spaces; docker keeps quotes literally):
docker exec --env-file .env -w /tmp/livekit_smoketest "$(docker compose ps -q app)" \
  python3 smoke_pulse.py --wav /tmp/question.wav --out-dir /tmp/smoke_out

# Cygnus mode:
docker compose exec -e TOKEN_MODE=cygnus -e CYGNUS_API_URL -e CYGNUS_API_KEY -e VOICE_INTEGRATION_ID \
  -w /tmp/livekit_smoketest app \
  python3 smoke_file.py --wav /tmp/question.wav --out-dir /tmp/smoke_out_file

docker compose cp app:/tmp/smoke_out ./smoke_out     # bring the WAVs back
```

**Secrets in the container.** The `app` service loads `.env` through `env_file:` (`docker-compose.yml`). So if your `.env` contains `LIVEKIT_API_SECRET`, it becomes part of the running container's environment, where `docker inspect` can read it. It is not baked into the image. Prefer passing it per command with `-e LIVEKIT_API_SECRET` as shown. `localhost` inside the container is the container itself, so a Cygnus or LiveKit URL on `localhost` only works with `--network host`.

**Ctrl-C and cleanup.** Ctrl-C (SIGINT) or SIGTERM disconnects, stops every `parec`/`pacat`/`paplay` and unloads the three modules. If the process was killed with SIGKILL, the next run removes any leftover modules named `meet_out_smoke`, `vmic_smoke` or `vmic_smoke_mic` at startup. To check by hand:

```bash
pactl list short modules | grep smoke
```

## PulseAudio layout in `smoke_pulse.py`

The module args match `bots/live/audio_inject.py`.

```
question.wav --paplay--> meet_out_smoke (null sink; stands in for Chrome's speaker)
meet_out_smoke.monitor --parec s16le 48k mono 20ms--> LiveKit track "meet-audio"
                                                  \-> <out-dir>/published_to_livekit.wav (exactly what was sent)
agent tracks (except hold-music, thinking-filler) --pacat 48k mono --latency-msec=100--> vmic_smoke
vmic_smoke.monitor --remap--> vmic_smoke_mic (the source Chrome would open as mic)
vmic_smoke.monitor --parec--> <out-dir>/vmic_smoke_recording.wav (what Meet would hear)
```

## Diagnostics in `smoke_pulse.py`

One run answers two questions: did our question reach the agent, and did the agent's reply come back? Everything appears in the log and the timeline, and ends in a `==== VERDICT ====` block.

**PulseAudio state**
- At start, the script logs `pactl info` and `pactl list short sinks / sources / modules`. After creating its devices, it logs sinks and sources again.
- While paplay runs, it logs `sink-inputs` (paplay should be playing into `meet_out_smoke`) and `source-outputs` (the parec on `meet_out_smoke.monitor` should be listed).

**Ordering**
- The timeline shows `capture_started` (parec spawned), `first_frame_published` (first 10 ms frame accepted by the LiveKit `AudioSource`), `capture_signal` (first non-zero sample), `mic_subscribed` (agent subscribed to our track), `paplay_started` and `question_end` (paplay finished, with its rc).
- paplay starts only after the first frame is published. The script waits up to 5 s for that, then warns and continues.

**Capture meters**
- Every second, the log shows RMS, peak and frame count for the frames read from parec (`capture: parec read`) and for the frames accepted by the `AudioSource` (`capture: published to LiveKit`).
- A separate meter covers only the paplay window. It warns `CAPTURE SILENT` when the peak is 0 for that whole window, or when no frames arrived. It warns `CAPTURE QUIET` when there was signal but it never reached speech level.
- **Published copy.** `<out-dir>/published_to_livekit.wav` (48 kHz mono) holds exactly the frames sent to LiveKit. Listen to it to hear what the agent was given.

**Remote tracks**
- Every 5 s, the log shows RMS and peak per track. At the end, it shows a final peak per track file, also listed in the `peak` column of the TRACKS table.
- It warns `TRACK SILENT` when a track's peak is exactly 0 for the whole run.
- It warns `TRACK NEAR-SILENT` when the peak stays below -60 dBFS. A track carrying only silence still decodes to codec noise around -84 dBFS, so the exact-zero check alone would miss it. The run you reported (`roomio_audio-1.wav`, about 88 s and silent) is probably this case.
- `vmic_smoke.monitor` is metered too, and warns `VMIC SILENT`.

**Child processes**
- Every stderr line from parec, pacat and paplay is logged as a warning.
- Every exit code is logged. An exit before shutdown is flagged `UNEXPECTEDLY`; one during shutdown is marked `(stopped by us)`. For example, a WAV that paplay cannot read shows `paplay stderr: Failed to open audio file.` and `rc=1`.

**Verdict**

| Line | `yes` means |
|---|---|
| capture heard speech (during paplay) | At least 200 ms of audible frames were read and published while paplay ran |
| user transcript received for my question | An `lk.transcription` segment for *our* audio arrived after the question started. Ours means the sender identity is ours, or `lk.transcribed_track_id` is our track |
| agent reply text received | An agent transcript segment arrived after the question started |
| agent reply audio non-silent | A main track (not hold-music/filler) became audible after the question ended |
| vmic_smoke_recording.wav non-silent | Audible audio was played into `vmic_smoke` |
| hold music excluded from vmic playback | Every hold-music/filler track was skipped. `n/a` if none appeared |

**How to read the verdict**

| Verdict | Where it broke |
|---|---|
| capture **NO** | Our side, before LiveKit. Check paplay's rc and stderr, the sink-inputs snapshot (did paplay land on `meet_out_smoke`?), the source-outputs snapshot (is parec on `meet_out_smoke.monitor`?), and whether the WAV itself is quiet (`published_to_livekit.wav`). |
| capture yes, user transcript **NO** | The audio left us, but the agent did not transcribe it. `mic_subscribed` missing means the agent never listened to our track. If it is present, the problem is the agent's STT or VAD (check the Cygnus worker logs, Deepgram key and region). Try a louder or longer question. |
| user transcript yes, agent text **NO** | The agent heard us, but the workflow produced no reply. Check `CA_CORE_BACKEND_URL`, the route, `CA_CORE_BACKEND_TOKEN`, and the Cygnus logs (doc §3). |
| agent text yes, reply audio **NO** | The workflow replied, but TTS produced no audio. Check the worker's TTS provider and key (VoiceIntegration `tts_provider` / `tts_voice`, or the default Cartesia, doc §4). |
| reply audio yes, vmic **NO** | Our playback side. Look for `pacat[...] stderr` lines and its exit code. |
| hold music excluded **NO** | The skip list doesn't match the track names. Compare them with the `track_published` lines. |

## How this was checked (without Cygnus)

Both scripts were run against a local `livekit-server --dev` with a throwaway mock token endpoint and a fake agent. In the second round, the fake agent auto-joined every new room, the way the worker does. It waited 10 s for `sip.callStatus` (standing in for Cygnus's 30 s) and played hold music in the meantime. The fakes were not committed.

The fake agent did four things:
- published the tracks `assistant` and `hold-music`,
- set `lk.agent.state`,
- sent `lk.transcription` streams,
- replied with a tone once our audio went quiet.

Results:
- Stereo 16 kHz input was resampled correctly.
- Per-track WAVs were written.
- `hold-music` was skipped for playback.
- `vmic_smoke_recording.wav` contained only the reply tone.
- Ctrl-C left no modules or processes behind.
- A 401 from the token endpoint and missing config both exit with a clear message.
- Self mode without `VOICE_INTEGRATION_ID`: the agent saw empty metadata. With `VOICE_INTEGRATION_ID=42` it saw `{"voice_integration_id": "42"}`.
- Self mode with `--set-call-active`: accepted (echoed in about 30 ms), and the fake's greeting delay dropped from 10.5 s to about 0.1 s. Note that the fake also checks attributes already present when it joins; Cygnus may not (see the timing caveat).
- Cygnus mode with `--set-call-active` and a token without `canUpdateOwnMetadata`: `NOT confirmed`, and the greeting delay stayed at about 10.5 s.
- Diagnostics, against a fake agent that publishes `roomio_audio` (silence until it replies) and `hold-music`:
  - Audible question: all six verdict lines were `yes`. The sink-inputs and source-outputs snapshots listed paplay and both parecs.
  - Silent question WAV (reproducing your symptom): `CAPTURE SILENT`, `TRACK NEAR-SILENT 'roomio_audio' peak -84.3 dBFS` and `VMIC SILENT`. The verdict was NO for the first five lines and yes for hold music.
  - Unreadable WAV: `paplay stderr: Failed to open audio file.`, `exited UNEXPECTEDLY rc=1` and `CAPTURE SILENT`.
- Missing config is reported per mode. A `LIVEKIT_URL` without a scheme is rejected. No key, secret or JWT appeared in any log.

Behavior specific to Cygnus (greeting, VAD, track names) is only known once you run it for real.

Harmless output you may see:
- `VAAPI is supported.` (printed by the SDK)
- `InsecureKeyLengthWarning` from PyJWT, only when `LIVEKIT_API_SECRET` is short (for example a `--dev` server's `secret`). Real project secrets are long enough.
- `[AUDIO_CAPTURE] Failed to send callback ... the server is not configured`, logged at shutdown when a pending audio frame is cancelled.

## What to observe, and what it means

| Observation (timeline / summary) | Meaning |
|---|---|
| Self mode: `token_mode=self room=meet-smoke-… livekit_host=…` and `connected` | The LiveKit URL, key and secret are valid for that project. A connect error here means a wrong URL, or a key/secret pair that doesn't match. |
| Self mode: `agent joined: no` | The worker is not registered on this LiveKit project (the values differ from the worker's), the worker is not running, or it uses a named `agent_name` and needs explicit dispatch. |
| Self mode without `VOICE_INTEGRATION_ID`: the agent joins but never speaks | The worker's fallback id (env default `1`, §1.4) points at no usable VoiceIntegration for TTS. Set `VOICE_INTEGRATION_ID` to a row that exists, or check the worker's logs. |
| `--set-call-active`: `accepted` and a `greeting delay` well below 30 s | The worker honours `sip.callStatus` from a non-SIP participant. The bridge can skip the 30 s wait by setting it. |
| `--set-call-active`: `accepted`, but `greeting delay` still about 30 s | The worker only reacts to a *change* that happens after it joins. Setting the attribute after `agent_joined` would be the next experiment. |
| `--set-call-active`: `NOT confirmed` | The token lacks `canUpdateOwnMetadata` (expected in cygnus mode, §2.2). In self mode this would be unexpected; check the server logs. |
| `track_published` lines and the `remote audio tracks:` line | The exact track names the worker publishes (main TTS, `hold-music`, `thinking-filler`). This is the input for the bridge's skip list. |
| Token HTTP 200 with `room=web-…` | API-key auth and the VoiceIntegration lookup work (Cygnus doc §1.1 B, §2.1). |
| Token 401/403 | Bad or expired `CYGNUS_API_KEY`. |
| Token 4xx/5xx with a message about framework or credentials | The VoiceIntegration is not `voice_framework=livekit`, or its `livekit_credentials` are missing. |
| `agent_joined` appears within a few seconds | Automatic dispatch works for `web-*` rooms, and the VI's LiveKit project matches the worker's (§1.2, §9.3). |
| No `agent_joined`, then `agent_timeout` | No unnamed worker is registered on that project, or the token's project differs from the worker's (§9.3, §9.6). The bridge cannot work until this is fixed on the Cygnus side. |
| `participant_joined` shows `kind=PARTICIPANT_KIND_AGENT` | Lets the bridge identify the agent by kind instead of by identity. |
| `mic_subscribed` appears | The agent is listening to our track (we are its linked participant). |
| Agent joined, but no `mic_subscribed` | The worker linked another participant, so our audio is not heard. |
| A `hold-music` track with audio right after join, then the first audio on another track about 30 s later | Confirms the non-SIP "outbound" wait (§9.2) and the synthetic greeting (§9.11). The gap from `agent_joined` to the first main-track audio is the greeting delay a Meet user would experience. |
| Name of the non-hold-music track that carries the greeting and replies | The main TTS track name, which the code does not set (§9.13). The bridge needs it if it filters by name. `thinking-filler` usually only appears after 5 turns (`THINKING_FILLER_SKIP_TURNS`). |
| `first_frame` format (`48000Hz 1ch`) | What the bridge will get from `AudioStream`. Note the SDK resamples to the rate and channel count we request (48 kHz mono here), so this confirms the delivered format, not the codec's native one. `mime=` shows the codec (`audio/opus` or `audio/red`). |
| `transcript speaker=<agent identity>` whose text matches your question | Deepgram STT heard and understood our audio. If the text is wrong, the audio quality or level is the problem, not the plumbing. |
| Further `transcript` segments carrying the reply text | Agent transcripts are available as text, which we could store as `Utterance` rows. |
| No `transcript` lines at all | Transcription text streams are off or use another topic. Rely on audio only. |
| `reply_audio … Xs after question end` | End-to-end latency. It includes the VAD (0.65 s) and endpointing (0.5–1.2 s) delays plus the workflow and TTS time. Compare it with `silence_end`. |
| The reply only arrives after `silence_end`, or not at all | The turn may not close without enough trailing silence. Retry with `--trailing-silence 12`. |
| You spoke during the greeting wait (`--publish-delay 0`) and the reply ignored or cut your question | You must wait for the greeting before speaking (use `--publish-delay`), or accept barge-in behavior. |
| `attributes … lk.agent.state` going `listening` → `thinking` → `speaking` | The bridge can use these states to gate talk-in or show status. If they never appear, the bridge must rely on audio energy instead. |
| `participant_left` for the agent after you disconnect | We cannot see this, because we leave first. Check the Cygnus logs. Each run also creates a crm-helpdesk run there (§9.9). |
| `smoke_pulse.py`: the reply latency is close to the `smoke_file.py` number | The PulseAudio hops (`parec` 20 ms, `pacat` 100 ms) add little. |
| `vmic_smoke_recording.wav` contains the agent's speech and **no** hold music | The playback path and the skip filter work. This is exactly what Meet participants would hear. |
| `vmic_smoke_recording.wav` contains your question | A routing or echo bug: the capture side and the playback side are crossed. |
| `vmic_smoke_recording.wav` is silent while `assistant-1.wav` (or the main track's WAV) has audio | `pacat` into `vmic_smoke` failed. Check the log lines starting with `started pacat[...]`. |
