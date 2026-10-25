> **SUPERSEDED.** This is an early proposal, kept only for history. It does not describe the
> code. See `docs/livekit-integration/` for the real audio pipeline and the fixed Cygnus agent,
> and `.kiro/specs/livekit-only-voice/` for the implemented LiveKit-only voice design. Device
> names used below (`agent_out`, `agent_mic`) do not exist. The real sinks are `meet_out_<id>`
> and `vmic_<id>`.

# Meetbot ↔ LiveKit Voice Agent Integration

Implementation guide for connecting the Selenium Google Meet bot (Chrome in Docker, Xvfb display, PulseAudio virtual devices) to the existing ca-core-backend LiveKit voice worker (`chat/demo/voice_assistant/live_kit_agent.py`), replacing the bot's own "CC captions → workflow → TTS" pipeline.

## 1. Goal

Current meetbot pipeline:

```
Meet CC captions (DOM scrape) → POST to workflow → streamed text → TTS → play into Chrome mic
```

Target pipeline:

```
Meet audio (Chrome speaker output) ──► LiveKit room ──► live_kit_agent.py worker
                                                         (Deepgram STT → turn detection →
                                                          ca-core-backend graph workflow →
                                                          Cartesia/ElevenLabs/Deepgram TTS)
Chrome mic (Meet hears this)       ◄── LiveKit room ◄── agent audio tracks
```

The meetbot becomes a thin audio bridge. It joins a LiveKit room as an ordinary participant, publishes the meeting's audio as its "microphone", and plays the agent's audio into the virtual mic Chrome uses for Meet. STT, turn-taking, interruption handling, the workflow call, and TTS all stay in the existing worker.

## 2. How the existing `/admin/livekit-agent/` console works (reference)

Files in ca-core-backend:

- `backend/urls.py` → `path("admin/livekit-agent/", include("livekit_agent.urls"))`
- `livekit_agent/urls.py`
  - `GET  /admin/livekit-agent/` → `LiveKitAgentConsoleView` (HTML console, staff only)
  - `GET  /admin/livekit-agent/em-tes/` → same console, different template
  - `POST /admin/livekit-agent/api/token/` → `LiveKitTokenAPIView`
- `livekit_agent/templates/livekit_agent/index.html` → browser client (`livekit-client@2.22.0`)

Flow:

1. The browser POSTs `{"ca_core_backend_token": "..."}` (optionally `room_prefix`) to `/admin/livekit-agent/api/token/`.
2. The view requires a **Django admin session + `is_staff`** (`SessionAuthentication`, CSRF). It cannot be called with an API key from another app.
3. It creates a room name `"{room_prefix or 'selpi-console'}-{12 hex}"` and signs a LiveKit JWT (HS256 with `LIVEKIT_API_SECRET`) with grants `roomJoin, canPublish, canSubscribe, canPublishData` and a `metadata` claim of `{"ca_core_backend_token": ...}`. TTL is 1 hour.
4. It returns `{url, token, room, identity}`.
5. The browser connects to the room and publishes its mic. LiveKit creates the room on first join.
6. The worker (`agents.cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, ...))`, with no `agent_name`) uses **automatic dispatch**, so LiveKit sends a job for every new room in the project to whichever worker is registered.
7. The worker's `entrypoint()` runs:
   - `ctx.wait_for_participant()` takes the first remote participant.
   - For a non-SIP participant, `phone_number = "web-sdk_<uuid>"` and `voice_integration_id` is read from `participant.metadata` (falling back to the `VOICE_INTEGRATION_ID` env var).
   - TTS provider and voice are loaded from `VoiceIntegration` (DB).
   - `AgentSession` uses Deepgram nova-3 STT, Silero VAD, the `v1-mini` turn detector, adaptive interruption, and preemptive generation.
   - `SELPIAssistant.llm_node` replaces the LLM. It POSTs each committed user transcript to `CA_CORE_BACKEND_URL` (headers `Authorization: Bearer CA_CORE_BACKEND_TOKEN` and `X-Company-ID`, plus `route_id = CA_CORE_ROUTE_ID`) and streams the plain-text reply into TTS.
   - It plays hold music, then calls `session.generate_reply(user_input="hello")` for the greeting.
8. The worker publishes:
   - its main TTS audio track,
   - a `hold-music` audio track (until the first workflow chunk arrives),
   - a `thinking-filler` audio track (only if `THINKING_FILLER_ENABLED`),
   - transcriptions as text streams on topic `lk.transcription` (attributes `lk.segment_id`, `lk.transcription_final`) for both the user and the agent.
9. When the participant leaves, the job shuts down and `_on_call_ended` POSTs the full transcript to `CA_CORE_HELPDESK_URL` (crm-helpdesk workflow).

### Quirks that matter for the meetbot

| # | Behavior in `live_kit_agent.py` | Impact | Fix |
|---|---|---|---|
| Q1 | `is_inbound_call` is only `True` for SIP participants with `sip.ruleID`. A plain SDK participant is treated as **outbound**, so the worker waits up to **30 s** for `sip.callStatus` before greeting. | The bot sits silent for about 30 s after joining. | Meetbot sets its own attribute `sip.callStatus = "active"` right after connecting (see §6). The worker's `participant_attributes_changed` handler then sets `call_answered_event`. A backend-side alternative is in §9. |
| Q2 | The token's `ca_core_backend_token` metadata is **ignored** by `live_kit_agent.py`. It always uses its own env `CA_CORE_BACKEND_TOKEN`. Only `voice_integration_id` is read from metadata. | The meetbot does not need a ca-core token for this worker. | Pass `voice_integration_id` in metadata to choose the TTS voice. |
| Q3 | Hold music plays from greeting start until the first workflow chunk. | Meeting attendees hear it briefly. | Accept it, or drop `hold-music` tracks in the meetbot (by track name). |
| Q4 | Every call end POSTs the transcript to the crm-helpdesk workflow. | Each meeting creates a helpdesk ticket. | Accept it, or gate it in the worker (§9). |
| Q5 | Any participant with identity `human_agent` triggers the transfer logic. | Unexpected behavior. | Never use identity `human_agent`. |
| Q6 | Automatic dispatch sends **any** room to **any** registered worker in the LiveKit project. | Meetbot rooms could land on `em_tes.py` or another worker. | Run only `live_kit_agent.py` against this LiveKit project, or switch to explicit dispatch (§9). |

## 3. Meetbot configuration (`.env`)

```dotenv
# LiveKit project used by live_kit_agent.py (same values as ca-core-backend's LIVEKIT_*)
LIVEKIT_URL=wss://<your-project>.livekit.cloud
LIVEKIT_API_KEY=<livekit api key>
LIVEKIT_API_SECRET=<livekit api secret>

# Which VoiceIntegration row the worker uses for TTS (falls back to the worker's env default)
VOICE_INTEGRATION_ID=1

# Room naming, so meetbot rooms are easy to spot in the LiveKit dashboard
LIVEKIT_ROOM_PREFIX=meetbot

# PulseAudio devices (names must match §5)
PULSE_MEET_OUTPUT_MONITOR=meet_out.monitor   # what Meet participants say (Chrome's speaker)
PULSE_AGENT_SINK=agent_out                   # where agent audio is played; Chrome's mic reads its monitor

# Audio format used on both sides
AUDIO_SAMPLE_RATE=48000
AUDIO_CHANNELS=1
```

`LIVEKIT_API_SECRET` can mint tokens for any room in the project. Keep it out of the image and out of git, and inject it at container runtime.

## 4. Dependencies (pin to match ca-core-backend)

```
livekit==1.1.14
livekit-api==1.2.0
python-dotenv
```

System packages in the Docker image: `pulseaudio` and `pulseaudio-utils` (provides `pactl`, `parec`, `pacat`).

## 5. PulseAudio routing

Two null sinks give a clean, loop-free path:

```
Chrome (Meet) speaker ──► sink "meet_out" ──► meet_out.monitor ──parec──► bridge ──► LiveKit (publish as mic)
LiveKit agent tracks ──► bridge ──pacat──► sink "agent_out" ──► agent_out.monitor ──remap──► source "agent_mic" ──► Chrome (Meet) mic
```

Run this at container start, before Chrome launches. If the meetbot already has a virtual mic driver, reuse its sink and source names instead.

```bash
pulseaudio -D --exit-idle-time=-1 --system=false

pactl load-module module-null-sink sink_name=meet_out  sink_properties=device.description=meet_out
pactl load-module module-null-sink sink_name=agent_out sink_properties=device.description=agent_out
pactl load-module module-remap-source master=agent_out.monitor source_name=agent_mic \
      source_properties=device.description=agent_mic

pactl set-default-sink   meet_out
pactl set-default-source agent_mic
```

Notes:

- Chrome must use the defaults. Do not pass `--use-fake-device-for-media-stream` or `--use-file-for-fake-audio-capture`. Keep `--use-fake-ui-for-media-stream` to auto-accept the permission prompt.
- The agent's own voice never reaches `meet_out`, because Meet does not play your own mic back to you. This means no echo loop.
- In Meet, keep the mic **unmuted** and the camera optional. Consider turning off Meet's "noise cancellation" in audio settings if TTS sounds choppy.

## 6. Bridge implementation (Python, runs inside the meetbot container)

Single module `livekit_bridge.py`. The meetbot starts it after Selenium has joined the Meet call and unmuted, and stops it when leaving.

```python
"""
LiveKit audio bridge for the Google Meet bot.

Meet audio (PulseAudio monitor) -> LiveKit room (published as microphone)
LiveKit agent audio tracks      -> PulseAudio sink that feeds Chrome's mic

The ca-core-backend worker (live_kit_agent.py) is auto-dispatched into the
room and handles STT, turn detection, the workflow call and TTS.
"""

import asyncio
import json
import logging
import os
import signal
import uuid

from dotenv import load_dotenv
from livekit import api, rtc

load_dotenv()
log = logging.getLogger("livekit_bridge")

LIVEKIT_URL = os.environ["LIVEKIT_URL"]
LIVEKIT_API_KEY = os.environ["LIVEKIT_API_KEY"]
LIVEKIT_API_SECRET = os.environ["LIVEKIT_API_SECRET"]
VOICE_INTEGRATION_ID = os.getenv("VOICE_INTEGRATION_ID", "")
ROOM_PREFIX = os.getenv("LIVEKIT_ROOM_PREFIX", "meetbot")
MEET_MONITOR = os.getenv("PULSE_MEET_OUTPUT_MONITOR", "meet_out.monitor")
AGENT_SINK = os.getenv("PULSE_AGENT_SINK", "agent_out")
SAMPLE_RATE = int(os.getenv("AUDIO_SAMPLE_RATE", "48000"))
CHANNELS = int(os.getenv("AUDIO_CHANNELS", "1"))

FRAME_MS = 10
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000
BYTES_PER_FRAME = SAMPLES_PER_FRAME * CHANNELS * 2  # s16le

# Track names the worker publishes that should NOT be played into the meeting.
# Empty = play everything (main TTS, hold music, thinking filler).
SKIP_TRACK_NAMES = {n for n in os.getenv("SKIP_AGENT_TRACK_NAMES", "").split(",") if n}


def mint_token(room_name: str, identity: str, meeting_id: str | None) -> str:
    """Sign a LiveKit join token locally (equivalent of /admin/livekit-agent/api/token/)."""
    metadata = {"source": "meetbot"}
    if VOICE_INTEGRATION_ID:
        metadata["voice_integration_id"] = VOICE_INTEGRATION_ID  # read by live_kit_agent.py
    if meeting_id:
        metadata["meeting_id"] = meeting_id
    return (
        api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)  # never "human_agent" (see quirk Q5)
        .with_name("Meet Bot")
        .with_metadata(json.dumps(metadata))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
                can_update_own_metadata=True,  # needed for set_attributes (quirk Q1)
            )
        )
        .to_jwt()
    )


class LiveKitMeetBridge:
    def __init__(self, meeting_id: str | None = None, on_transcript=None):
        self.meeting_id = meeting_id
        self.room_name = f"{ROOM_PREFIX}-{uuid.uuid4().hex[:12]}"
        self.identity = f"meetbot-{uuid.uuid4().hex[:6]}"
        self.on_transcript = on_transcript  # optional callback(role, text, is_final)
        self.room = rtc.Room()
        self._tasks: set[asyncio.Task] = set()
        self._playback_procs: dict[str, asyncio.subprocess.Process] = {}
        self._capture_proc: asyncio.subprocess.Process | None = None
        self._stopped = asyncio.Event()

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # ---------- lifecycle ----------

    async def start(self) -> None:
        self.room.on("track_subscribed", self._on_track_subscribed)
        self.room.on("track_unsubscribed", self._on_track_unsubscribed)
        self.room.on("disconnected", lambda *_: self._stopped.set())
        self.room.register_text_stream_handler("lk.transcription", self._on_transcription)

        token = mint_token(self.room_name, self.identity, self.meeting_id)
        await self.room.connect(LIVEKIT_URL, token, rtc.RoomOptions(auto_subscribe=True))
        log.info("connected room=%s identity=%s", self.room_name, self.identity)

        await self._publish_meeting_audio()

        # Quirk Q1: the worker treats non-SIP participants as outbound calls
        # and waits up to 30s for sip.callStatus before greeting.
        await self.room.local_participant.set_attributes({"sip.callStatus": "active"})

    async def stop(self) -> None:
        if self._capture_proc and self._capture_proc.returncode is None:
            self._capture_proc.kill()
        for proc in self._playback_procs.values():
            if proc.returncode is None:
                proc.kill()
        for t in list(self._tasks):
            t.cancel()
        await self.room.disconnect()  # ends the worker job -> transcript sent to crm-helpdesk
        self._stopped.set()

    async def wait_until_closed(self) -> None:
        await self._stopped.wait()

    # ---------- Meet -> LiveKit ----------

    async def _publish_meeting_audio(self) -> None:
        source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
        track = rtc.LocalAudioTrack.create_audio_track("meet-audio", source)
        await self.room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        self._capture_proc = await asyncio.create_subprocess_exec(
            "parec", f"--device={MEET_MONITOR}", "--format=s16le",
            f"--rate={SAMPLE_RATE}", f"--channels={CHANNELS}", "--latency-msec=20",
            "--raw",
            stdout=asyncio.subprocess.PIPE,
        )
        self._spawn(self._pump_capture(source))

    async def _pump_capture(self, source: rtc.AudioSource) -> None:
        reader = self._capture_proc.stdout
        try:
            while True:
                data = await reader.readexactly(BYTES_PER_FRAME)
                frame = rtc.AudioFrame(
                    data=data,
                    sample_rate=SAMPLE_RATE,
                    num_channels=CHANNELS,
                    samples_per_channel=SAMPLES_PER_FRAME,
                )
                # parec is real-time paced, so no extra sleep is needed here.
                await source.capture_frame(frame)
        except asyncio.IncompleteReadError:
            log.warning("parec ended")
        except asyncio.CancelledError:
            raise

    # ---------- LiveKit -> Meet ----------

    def _on_track_subscribed(self, track, publication, participant) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        if publication.name in SKIP_TRACK_NAMES:
            log.info("skipping agent track %s", publication.name)
            return
        log.info("playing track %s from %s", publication.name, participant.identity)
        self._spawn(self._play_track(track, publication.sid))

    def _on_track_unsubscribed(self, track, publication, participant) -> None:
        proc = self._playback_procs.pop(publication.sid, None)
        if proc and proc.returncode is None:
            proc.kill()

    async def _play_track(self, track: rtc.Track, sid: str) -> None:
        # One pacat per agent track; PulseAudio mixes them inside AGENT_SINK.
        proc = await asyncio.create_subprocess_exec(
            "pacat", f"--device={AGENT_SINK}", "--format=s16le",
            f"--rate={SAMPLE_RATE}", f"--channels={CHANNELS}", "--latency-msec=20",
            "--raw",
            stdin=asyncio.subprocess.PIPE,
        )
        self._playback_procs[sid] = proc
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=CHANNELS)
        try:
            async for ev in stream:
                proc.stdin.write(bytes(ev.frame.data))
                await proc.stdin.drain()
        except (asyncio.CancelledError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            await stream.aclose()
            if proc.returncode is None:
                proc.kill()

    # ---------- transcripts (optional, for logging/UI) ----------

    def _on_transcription(self, reader, participant_identity: str) -> None:
        async def _read():
            text = await reader.read_all()
            attrs = reader.info.attributes or {}
            is_final = attrs.get("lk.transcription_final") == "true"
            role = "meeting" if participant_identity == self.identity else "agent"
            if self.on_transcript:
                self.on_transcript(role, text, is_final)
            else:
                log.info("[%s%s] %s", role, "" if is_final else " (interim)", text)
        self._spawn(_read())


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    bridge = LiveKitMeetBridge(meeting_id=os.getenv("MEETING_ID"))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(bridge.stop()))
    await bridge.start()
    await bridge.wait_until_closed()


if __name__ == "__main__":
    asyncio.run(main())
```

### Wiring into the Selenium flow

1. Start PulseAudio and load the modules (§5). Then start Xvfb and Chrome.
2. Selenium joins the Meet, dismisses dialogs, and makes sure the mic is **on**. Turning CC on is no longer required.
3. Start the bridge: `asyncio.run(...)` in a thread, or a separate process (`python livekit_bridge.py`). A separate process is simpler and isolates crashes.
4. Remove or disable the old caption-scrape → workflow → TTS loop. If both run, the bot answers twice.
5. When the meeting ends (Selenium detects "You left the meeting" or a kick), send SIGTERM to the bridge so it disconnects cleanly.

## 7. Alternative: keep CC captions as input, use LiveKit only for voice

Use this if the meeting has many speakers and STT on mixed audio is unreliable, or if speaker names from captions are needed.

`AgentSession` accepts text input on the `lk.chat` text-stream topic by default, and replies with audio as usual. Do not publish `meet-audio` (skip `_publish_meeting_audio`) and send each finalized caption instead:

```python
await bridge.room.local_participant.send_text(f"{speaker}: {caption_text}", topic="lk.chat")
```

Trade-offs: you lose VAD, the turn detector, and adaptive barge-in, so the bot cannot be interrupted by voice. Caption finalization in Meet also adds 1–2 s of delay. Audio input (§6) is the recommended default.

## 8. Testing checklist

- [ ] `pactl list short sinks` shows `meet_out` and `agent_out`, and `pactl list short sources` shows `agent_mic`. The defaults are set.
- [ ] `parec --device=meet_out.monitor ... | pacat --device=agent_out` lets you hear yourself echoed in Meet from a second laptop (routing sanity check, then remove it).
- [ ] The bridge logs `connected room=meetbot-...`. The LiveKit dashboard shows the room with two participants: the bridge and the agent.
- [ ] The worker logs `[voice integration] loaded voice_integration_id=... for websocket`, and `sip.callStatus=active` follows **within about 1 s** (not a 30 s timeout).
- [ ] The greeting is audible to another Meet participant. Their reply shows in worker logs as `user_text=...`.
- [ ] Interrupting the bot mid-sentence stops its speech (adaptive interruption).
- [ ] Leaving the meeting logs `[call ended]` in the worker.

## 9. Optional backend-side changes (ca-core-backend, not the meetbot)

None are required for the bridge to work. These remove the workarounds above.

1. **Skip the outbound "pickup" wait for non-SIP participants** (replaces the `sip.callStatus` hack in `live_kit_agent.py` → `entrypoint()`):
   ```python
   if caller_participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
       ...
   else:
       is_inbound_call = True  # SDK/web/meetbot participants are already live
   ```
2. **Skip the helpdesk transcript** for meetbot calls: read `source` from the participant metadata and return early in `_on_call_ended` when it is `"meetbot"`.
3. **Explicit dispatch**: set `WorkerOptions(agent_name="selpi-voice")` in the worker. The bridge then creates a dispatch with `api.LiveKitAPI(...).agent_dispatch.create_dispatch(api.CreateAgentDispatchRequest(agent_name="selpi-voice", room=room_name, metadata=...))` before connecting. This stops rooms from landing on the wrong worker. Note that it disables auto-dispatch for the existing `/admin/livekit-agent/` console too, which would need the same change.
4. **Token minting without sharing the LiveKit secret**: add an API-key-authenticated endpoint next to `LiveKitTokenAPIView` (the current one is staff-session only) so the meetbot only holds a ca-core API key instead of `LIVEKIT_API_SECRET`.
