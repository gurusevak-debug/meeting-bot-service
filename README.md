# Meet Bot

A service that sends a bot into a **Google Meet**, records the meeting's **closed-caption
transcript**, lets you **watch the bot's screen live** in a browser, lets you **talk into the
meeting** from your microphone, and can let the **Cygnus LiveKit voice agent** listen and speak
in the meeting. All of it is drivable by a CLI command or an HTTP API.

Google Meet only, for now. The transcript comes from Meet's own closed captions (speech-to-text
is a planned addition, see [Roadmap](#roadmap)).

## Table of contents
- [How it works](#how-it-works)
- [Features](#features)
- [Tech stack](#tech-stack)
- [Project structure](#project-structure)
- [Quick start — local development](#quick-start--local-development)
- [Quick start — Docker Compose](#quick-start--docker-compose)
- [Configuration (environment variables)](#configuration-environment-variables)
- [Speaking through the Cygnus LiveKit agent](#speaking-through-the-cygnus-livekit-agent)
- [Cygnus agent limits (out of scope for this repo)](#cygnus-agent-limits-out-of-scope-for-this-repo)
- [Manual end-to-end checklist](#manual-end-to-end-checklist)
- [API reference](#api-reference)
- [How multiple bots share one transcript](#how-multiple-bots-share-one-transcript)
- [Testing](#testing)
- [Extending this project](#extending-this-project)
- [Security notes](#security-notes)
- [Roadmap](#roadmap)

## How it works

```mermaid
flowchart TD
    CLI["manage.py launch_bot"] --> ELECT[Elect role: transcriber or listener]
    API["POST /api/bots/join/"] --> ELECT
    ELECT --> BC[BotController]
    BC --> ADP[GoogleMeetAdapter -- Selenium + Xvfb + Chrome]
    ADP -->|caption text on screen| CT[CaptionTracker] --> CCM[ClosedCaptionManager]
    CCM -->|save_utterance| DB[(Meeting-level Participants + Utterances)]
    DB --> READAPI[Read JSON API]

    ADP --> XVFB[Xvfb virtual display]
    XVFB --> X11VNC[x11vnc] --> WSFY[websockify] --> NOVNC[noVNC viewer page]
    NOVNC -->|mic audio over websocket| AINJ[AudioInjector] --> PA[PulseAudio virtual mic] --> ADP
    BC -.->|can_speak bots only| LKB[LiveKitBridge] -.-> CYG[Cygnus LiveKit agent]
```

1. A bot is created either by running `launch_bot` on the command line, or by calling
   `POST /api/bots/join/`. Either way, it's assigned a **role**: the first live bot for a
   meeting URL becomes the **transcriber**; any others become **listeners**.
2. `BotController` runs the bot: it starts an invisible virtual screen (**Xvfb**), launches
   real Chrome on it (never Chrome's `--headless` mode — Google Meet blocks that), and joins
   the meeting as a guest.
3. If the bot is the **transcriber**, it turns on Google Meet's closed captions and reads the
   caption text off the screen. A `CaptionTracker` decides when a caption line is "finished"
   (text stopped changing), and a `ClosedCaptionManager` saves finished lines to the database
   as `Utterance` rows, attributed to a `Participant`.
4. The transcript belongs to the **Meeting**, not to any one bot — so every bot in the same
   meeting (transcriber or listener) shares the exact same transcript.
5. Each bot also streams its screen live (`x11vnc` + `websockify` + noVNC) and accepts your
   microphone audio (a PulseAudio virtual microphone fed over a websocket), so you can watch
   and talk through any bot in the meeting.
6. A bot started with `can_speak` also bridges the meeting audio to the Cygnus LiveKit agent,
   which answers by voice in the meeting (see
   [Speaking through the Cygnus LiveKit agent](#speaking-through-the-cygnus-livekit-agent)).
7. Everything is exposed as JSON over `/api/...`, so any external app can start a bot, poll its
   status, read the shared transcript, and get links to watch/talk.

## Features
- Joins Google Meet as an anonymous guest (no Google account needed).
- Auto-enables closed captions with a retry loop (handles the button appearing late).
- Records a per-speaker transcript, shared by every bot in the same meeting.
- Multiple bots per meeting: one transcriber, the rest listeners — all independent processes.
- Optional voice: one bot per meeting can bridge the meeting to the Cygnus LiveKit agent.
- Live view of any bot's screen in a browser (noVNC over a websocket).
- Talk into the meeting from your browser microphone, through any bot.
- Start bots via CLI (`launch_bot`) or HTTP (`POST /api/bots/join/`, non-blocking).
- JSON API for meetings, bots, and transcripts.
- Runs from a single Dockerfile / Docker Compose stack (Chrome + Xvfb + x11vnc + PulseAudio,
  PostgreSQL, Traefik for TLS).

## Tech stack
- **Django 5** + **Django REST Framework** + **Channels** — web app, JSON API, websocket relays.
- **Selenium** + **Google Chrome** — drives the meeting in a real browser.
- **Xvfb** (`pyvirtualdisplay`) — invisible virtual screen per bot.
- **x11vnc** + **websockify** + **noVNC** — live screen view in a browser.
- **PulseAudio** — virtual microphone, and the capture sink for speaking bots.
- **LiveKit** (`livekit`, `livekit-api`) — the room shared with the Cygnus voice agent.
- **SQLite** (local dev default) or **PostgreSQL** (via Docker Compose) — database.
- **Docker** / **Docker Compose** + **Traefik** — packaging, deployment and TLS.

## Project structure
```
meet-bot/
  REQUIREMENT.md          # prototype spec (Tasks 1-10, done) - history + still-true design
  ALL_TASKS.md            # production backlog - what to build next, one task at a time
  task.md                 # the current task's subtasks (working file, changes per task)
  AGENTS.md               # orientation for contributors/AI agents
  README.md               # this file
  requirements.txt
  .env / .env.example      # local config (never commit .env)
  Dockerfile
  docker-entrypoint.sh     # starts PulseAudio + runs migrations, then execs the given command
  docker-compose.yml       # app + PostgreSQL + Traefik proxy, for local/prod-like runs
  docs/livekit-integration/  # how the Cygnus LiveKit agent works (treated as a black box)
  scripts/livekit_smoketest/ # prove the LiveKit/Cygnus path without Google Meet
  .kiro/
    steering/              # always-on rules: workflow, architecture, coding standards, testing
    skills/                # deep how-tos: adapter, transcript pipeline, live/audio, Django setup
    specs/livekit-only-voice/  # spec for the LiveKit-only voice path
  meet_bot/                # the Django project
    manage.py
    meet_bot/               # settings package (settings.py, urls.py, asgi.py, wsgi.py)
    bots/                    # the single Django app
      models.py               # Meeting, Bot, Participant, Utterance
      serializers.py           # DRF serializers (explicit fields, no PK leakage)
      views.py                 # read API + the /join/, /live/, /talk/, /session/ actions
      consumers.py / routing.py  # websocket relays for live view and talk-in
      signing.py               # signed, expiring access tokens for live/talk links
      urls.py                  # DRF router registration
      admin.py
      apps.py                  # SQLite WAL tuning lives here
      tests.py / test_*.py     # test suite (run with: manage.py test bots)
      management/commands/
        launch_bot.py            # CLI: create + run a bot (blocking)
        run_bot.py               # run an EXISTING bot by id (used by the join API)
      bot_controller/           # orchestration - no Selenium details leak out of here
        bot_controller.py         # runs one bot end to end; role election; state machine
        caption_tracker.py         # raw on-screen caption text -> finalized caption events
        closed_caption_manager.py  # debounce/finalize captions in memory
        transcript_store.py        # persist finalized captions -> Participant/Utterance
        voice_status.py            # writes the bridge state to Bot.settings["voice"]
      google_meet/               # all Selenium/Chrome/DOM code, isolated behind one adapter
        google_meet_adapter.py
      live/                      # live view + talk-in, isolated from transcript logic
        screen_streamer.py         # x11vnc + websockify lifecycle (noVNC)
        audio_inject.py            # PulseAudio virtual mic + audio-in websocket server
      livekit_bridge/            # speak through the Cygnus LiveKit agent (can_speak bots)
        bridge.py                  # LiveKitBridge: asyncio thread, capture/playback, reconnect
        config.py                  # BridgeConfig from settings + voice config check
        token_source.py            # credentials per connect attempt: self or cygnus mode
        tokens.py / pulse.py / levels.py  # Django-free; shared with scripts/livekit_smoketest
```

## Quick start — local development

Prerequisites: Python 3.10+, Google Chrome, Xvfb. (`x11vnc`, `websockify`, `novnc`, and
PulseAudio tools are only needed if you want the live-view/talk/voice features — see
`.kiro/skills/live-view-and-audio-injection/SKILL.md`.)

```bash
# 1) Set up the virtual environment and dependencies
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# 2) Configure environment variables
cp .env.example .env
# Edit .env if needed. By default DEBUG=True and the database is local SQLite.

# 3) Set up the database
venv/bin/python meet_bot/manage.py migrate

# 4) Run checks and tests
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py test bots

# 5) Create an API user and token (POST /api/bots/join/ requires one)
venv/bin/python meet_bot/manage.py createsuperuser
venv/bin/python meet_bot/manage.py drf_create_token <username>

# 6) Run the API server
venv/bin/python meet_bot/manage.py runserver 127.0.0.1:8000
```

Start a bot from the CLI (blocking — runs until the meeting ends or `--max-seconds` elapses):
```bash
venv/bin/python meet_bot/manage.py launch_bot \
  --url "https://meet.google.com/xxx-xxxx-xxx" --name "Meet Bot" --max-seconds 300
```

Or start one over HTTP (returns immediately; the bot runs in the background and logs to
`/tmp/meetbot_<bot object_id>.log`):
```bash
curl -X POST http://127.0.0.1:8000/api/bots/join/ \
  -H "Authorization: Token <drf token>" \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/xxx-xxxx-xxx","name":"Meet Bot","max_seconds":300}'
```

## Quick start — Docker Compose

Runs the app together with a PostgreSQL database and a Traefik reverse proxy (TLS).

```bash
cp .env.example .env   # if you haven't already
docker compose up --build
```

This starts `db` (PostgreSQL), `app` and `proxy` (Traefik) services. The entrypoint script
waits for the database, runs migrations, then starts the server on port 8000 inside the
container. The app port is not published to the host: requests go through the proxy on
ports 80/443 (80 redirects to HTTPS).

```bash
# -k: accept the local development certificate
curl -sk https://localhost/api/meetings/ | python3 -m json.tool
```

Live view and talk-in reach the bot through the app's websocket relays
(`/ws/bots/<object_id>/live/` and `/ws/bots/<object_id>/talk/`), so they work on the same domain.

## Configuration (environment variables)

All configuration lives in `.env` (git-ignored). `.env.example` is the committed template —
copy it to `.env` and adjust. It is the authoritative list; summary:

| Variable | Default | Meaning |
|---|---|---|
| `DEBUG` | `False` (code default) | Django debug mode. Only `True` for local development. |
| `SECRET_KEY` | dev-only placeholder | Django's signing key (also signs live/talk links). Set a real random value in production. |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated hostnames allowed to serve the app. |
| `CSRF_TRUSTED_ORIGINS` | `https://localhost` | Origins allowed to send POSTs through the proxy. |
| `DATABASE_URL` | unset (→ local SQLite) | e.g. `postgres://<user>:<password>@localhost:5432/<db>`. Unset = SQLite; set = PostgreSQL. |
| `TOKEN_MODE` | `self` | How a speaking bot gets LiveKit credentials: `self` or `cygnus` (see below). |
| `LIVEKIT_URL` / `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | empty | `self` mode: the Cygnus worker's LiveKit project. The secret grants full control of that project. |
| `CYGNUS_API_URL` / `CYGNUS_API_KEY` | empty | `cygnus` mode: the Cygnus backend and its API key. |
| `VOICE_INTEGRATION_ID` | empty | Cygnus voice integration (TTS config). Required in `cygnus` mode, optional in `self` mode. |
| `LIVEKIT_EXCLUDED_TRACKS` | `hold-music,thinking-filler` | Agent tracks not played into the meeting. |
| `LIVEKIT_PLAYBACK_LATENCY_MS` | `100` | `pacat` latency for agent audio. |
| `LIVEKIT_SET_CALL_ACTIVE` | `false` | `self` mode only: set `sip.callStatus=active` to skip the agent's 30 s wait. |
| `RECORDING_ENABLED` | `true` | The transcriber bot records the meeting audio (see [Meeting audio recordings](#meeting-audio-recordings)). |
| `RECORDINGS_DIR` | `meet_bot/recordings` | Folder for the WAV files. Docker: the `recordings_data` volume. |
| `RECORDING_SAMPLE_RATE` | `16000` | WAV sample rate in Hz (mono, 16-bit; ~115 MB/hour at 16 kHz). |

Rule of thumb: never hardcode secrets/config in code — add a new variable to both `.env.example`
(documented) and `settings.py` (read via `env(...)`).

## Meeting audio recordings

When the transcriber bot gets into the meeting, it records the meeting audio into a WAV file.
There is one transcriber per meeting, so the audio is recorded once however many bots join.
Chrome plays the meeting into the bot's null sink `meet_out_<id>`, and `parec` records that
sink's monitor (`bots/live/meeting_recorder.py`). The WAV header is rewritten after every
100 ms chunk, so the file still plays if the bot is killed.

Files are grouped by the Meet code from the URL, then by meeting session:

```
RECORDINGS_DIR/abc-defg-hij/<meeting object_id>/<UTC start>_<bot object_id>.wav
```

Each file has a `Recording` row (`state`, `duration_ms`, `size_bytes`, `file_path`). Find them
by URL; any variant of the URL (`?authuser=0`, upper case, trailing slash) matches:

```bash
curl -H "Authorization: Token <token>" \
  "http://127.0.0.1:8000/api/recordings/?meeting_url=https://meet.google.com/abc-defg-hij"
curl -H "Authorization: Token <token>" -o meeting.wav \
  http://127.0.0.1:8000/api/recordings/<recording object_id>/audio/
```

Limits: the speaking bot's own (agent) voice is not in the file, because Chrome does not play
back its own microphone. The first ~1 s after admission is missed while `parec` connects.
There is no retention policy yet, so delete old files yourself. Recording people may require
their consent; set `RECORDING_ENABLED=false` to turn it off.

## Speaking through the Cygnus LiveKit agent

A bot started with `can_speak` bridges the meeting to the Cygnus LiveKit voice agent. The agent
does speech-to-text, turn detection, the workflow call and text-to-speech; the bot only moves
audio. This is the only way the bot speaks. Caption saving is the same as for any other bot,
and nothing in the voice path can stop it. Cygnus is treated as a fixed black box: see
`docs/livekit-integration/cygnus-livekit-entrypoint.md`.

```
Chrome (Meet audio out)
  --PULSE_SINK--> meet_out_<id>  (null sink)
  --parec 48 kHz mono s16--> LiveKitBridge  --track "meet-audio"--> LiveKit room
                                                                     | Cygnus worker auto-joins
                                                                     v
                                                             Cygnus worker (STT -> workflow -> TTS)
                                                                     |
  agent tracks (minus LIVEKIT_EXCLUDED_TRACKS) <---------------------+
  --pacat--> vmic_<id> (null sink) --> vmic_<id>_mic (remap source) --> Chrome mic --> meeting
```

`<id>` is the bot's `object_id`. The bridge only reads `meet_out_<id>.monitor`, never anything
under `vmic_<id>`, so the agent does not hear itself.

### Starting a speaking bot

- API: add `"can_speak": true` to the `POST /api/bots/join/` body (default `false`).
- CLI: add `--can-speak` to `launch_bot`. Without the flag the bot is transcript-only.

A speaking bot can be either the transcriber or a listener; the role rule ignores `can_speak`.
Bots without `can_speak` run Chrome muted and never connect to LiveKit.

What happens:
1. Before Chrome starts, the bot creates `vmic_<id>` and `meet_out_<id>` and points Chrome's
   output at `meet_out_<id>` (Chrome is not muted for speaking bots).
2. In the lobby nothing touches LiveKit: no token request, no room connection.
3. Once admitted, the bridge starts on its own thread: it fetches credentials, connects,
   publishes the meeting audio as track `meet-audio` and plays every agent track into
   `vmic_<id>`.
4. On a disconnect or failed attempt it retries after 1, 2, 4, 8 and 16 s (5 retries). The 6th
   consecutive failure ends in `gave_up`; the bot stays in the meeting, transcript-only. A
   session that stays connected for 60 s resets the count.
5. When the bot leaves, the bridge is stopped (up to 15 s), then `meet_out_<id>` and `vmic_<id>`
   are unloaded.

Every 10 s the bot log (`/tmp/meetbot_<id>.log` for API-started bots) gets a line
`LiveKit bridge <id> [10s]: connected=… agent=… | capture rms=… peak=… frames=… | published=… | agent audio received=… played=… | tracks peak: … | skipped: …`.
Agent `lk.transcription` text is logged only; Meet captions stay the only stored transcript.

### Token modes

| `TOKEN_MODE` | Needs | Credentials |
|---|---|---|
| `self` (default) | `LIVEKIT_URL` (`ws`/`wss`/`http`/`https`), `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`. Optional: `VOICE_INTEGRATION_ID`, `LIVEKIT_SET_CALL_ACTIVE`. | The bot mints its own token: room `meet-<id>`, identity `meetbot-<id>`, 1 h TTL, `{"voice_integration_id": ...}` metadata only when the ID is set. |
| `cygnus` | `CYGNUS_API_URL` (`http`/`https`), `CYGNUS_API_KEY`, `VOICE_INTEGRATION_ID`. The `LIVEKIT_*` values are not read. | The bot calls `POST {CYGNUS_API_URL}/api/v1/chat/voice-assistant/livekit-web-token` with `Authorization: Bearer <CYGNUS_API_KEY>` and uses the returned `url`, `token`, `room` and `identity`. No LiveKit secret on the bot host. |

In both modes new credentials are fetched for every connect attempt. In `self` mode the
LiveKit project must be the one the Cygnus worker is registered with. `LIVEKIT_API_SECRET`,
`CYGNUS_API_KEY` and tokens never appear in logs, API responses or Voice_Status.

Example `.env` voice section (placeholders):

```dotenv
TOKEN_MODE=self
LIVEKIT_URL=wss://<the Cygnus worker's LiveKit project>
LIVEKIT_API_KEY=<same key as the worker>
LIVEKIT_API_SECRET=<same secret as the worker>
VOICE_INTEGRATION_ID=
# TOKEN_MODE=cygnus instead needs:
# CYGNUS_API_URL=https://<cygnus backend host>
# CYGNUS_API_KEY=<cygnus api key>
# VOICE_INTEGRATION_ID=<voice integration id>
LIVEKIT_EXCLUDED_TRACKS=hold-music,thinking-filler
LIVEKIT_PLAYBACK_LATENCY_MS=100
LIVEKIT_SET_CALL_ACTIVE=false
```

### Voice status

`GET /api/bots/<object_id>/` (and the join response) includes `can_speak` and a `voice` field:

```json
{"state": "connected", "last_error": "", "updated_at": "2026-01-01T10:00:00+00:00"}
```

| `voice.state` | Meaning |
|---|---|
| `connecting` | The bridge is fetching credentials and joining the room. |
| `connected` | In the room, publishing meeting audio, playing agent audio. |
| `reconnecting` | The last attempt failed or the room dropped; a retry is scheduled. `last_error` says why (e.g. a token error kind and HTTP status). |
| `gave_up` | 6 consecutive failures. No more attempts; the bot continues transcript-only. |
| `stopped` | The bridge stopped (bot left, or the bridge thread crashed: `last_error` starts with `crashed:`). |
| `unavailable` | The bridge never started: a sink could not be created or the settings were invalid inside the bot process. The bot runs transcript-only. |

`voice` is `{}` for bots without `can_speak`, and for a speaking bot before the bridge has
started (e.g. still in the lobby). An ended speaking bot is left in `stopped`, `gave_up` or
`unavailable`. `last_error` is at most 500 characters.

### Rejected requests

Both checks run before any `Meeting` or `Bot` row is created and before any process starts.

**503 — voice not configured.** A `can_speak` request is checked against the settings for the
selected token mode. Every problem is listed by setting name and reason, never by value:

```json
{
  "detail": "Voice is not configured.",
  "problems": [
    {"setting": "LIVEKIT_API_KEY", "reason": "is empty"},
    {"setting": "LIVEKIT_API_SECRET", "reason": "is empty"}
  ]
}
```

An unsupported `TOKEN_MODE` gives one problem only:
`{"setting": "TOKEN_MODE", "reason": "must be 'self' or 'cygnus'"}`. `launch_bot --can-speak`
prints the same `SETTING: reason` lines to stderr and exits with status 1. Requests without
`can_speak` skip this check.

**409 — one speaking bot per meeting.** If the meeting already has a live speaking bot (state
READY/JOINING/JOINED with a heartbeat in the last 60 s), a second `can_speak` request is refused:

```json
{"detail": "Meeting already has a speaking bot.", "speaking_bot": "bot_<object_id>"}
```

`launch_bot --can-speak` prints `Meeting already has a live speaking bot: bot_<object_id>` and
exits with status 1. Once the first bot has ended, failed, or stopped sending heartbeats, a new
speaking bot is accepted. Non-speaking bots are never refused this way.

A `system_prompt` key in the join body is rejected with 400: the prompt lives in the Cygnus
workflow.

### Reconnects and talk-in

- Each successful reconnect is a new Cygnus session: a new greeting (after the wait of up to
  30 s described below), a new crm-helpdesk run, and a new conversation with no memory of
  earlier turns. A run of consecutive retries can therefore give at most 5 extra greetings.
- The person using talk-in (`/talk/`) is heard by the meeting but not by the agent. The agent
  hears only Chrome's output from `meet_out_<id>`, and talk-in audio is written to `vmic_<id>`.
  Talk-in keeps working in every voice state.
- In `self` mode the room name `meet-<id>` stays the same across reconnects. Whether Cygnus
  dispatches a new agent into a reused room has not been verified; if no agent joins within 30 s
  the bot logs a warning naming the room.

### Try the LiveKit path without Meet

`scripts/livekit_smoketest/` proves the LiveKit and Cygnus side on its own, before you involve
a meeting. Setup and usage are in [scripts/livekit_smoketest/README.md](scripts/livekit_smoketest/README.md).

## Cygnus agent limits (out of scope for this repo)

These come from the Cygnus worker (`docs/livekit-integration/cygnus-livekit-entrypoint.md`).
None of them can be fixed in Meet Bot code.

- **(a) Wait of up to 30 s before the greeting.** The worker treats a non-SIP participant as an
  outbound call and waits up to 30 s for `sip.callStatus=active` before it greets. Participants
  hear nothing from the agent (hold music is excluded from the meeting) for up to 30 s after
  admission, and again after each reconnect. `LIVEKIT_SET_CALL_ACTIVE=true` removes the wait
  only when the token allows the bot to update its own attributes. The bot's self-minted
  token (`TOKEN_MODE=self`) allows it; the Cygnus token endpoint used by `TOKEN_MODE=cygnus`
  does not, so in `cygnus` mode the setting is ignored with a warning. Change only in the Cygnus
  agent or its deployment.
- **(b) Synthetic "hello" first turn.** The worker sends "hello" to the workflow as the first
  user turn. Participants hear the agent greet unprompted as soon as the session starts, before
  anyone speaks. Change only in the Cygnus agent or its deployment.
- **(c) One crm-helpdesk run per session.** At the end of every LiveKit session the worker posts
  the transcript to the crm-helpdesk workflow, with no opt-out. Every bot run (and every
  reconnect) creates a helpdesk run/ticket on the Cygnus side. Change only in the Cygnus agent
  or its deployment.
- **(d) English only.** The worker hardcodes `"language": "en"` and ignores the voice
  integration's language. Participants speaking another language get poor recognition or
  English replies. Change only in the Cygnus agent or its deployment.
- **(e) One mixed track, no speaker attribution.** The agent hears the whole meeting as one
  mixed track. It cannot tell who asked a question, and people talking over each other confuse
  it. (Meet captions still attribute speakers in our transcript.) Change only in the Cygnus
  agent or its deployment.
- **(f) Workflow fixed per worker process.** The workflow is chosen by the worker's
  `CA_CORE_BACKEND_URL`, with no per-room or per-bot selection. Every speaking bot served by a
  worker gets the same workflow; a different workflow needs a separately configured worker.
  Change only in the Cygnus agent or its deployment.

## Manual end-to-end checklist

Run this against a real Google Meet. Each step has an action and a pass condition; any other
result is a fail.

| # | Action | Pass |
|---|---|---|
| 1 | Start the Cygnus backend and its worker on the same LiveKit project. Fill in the `.env` voice section. `POST /api/bots/join/` with `"can_speak": true`. | HTTP 201 (not 503). |
| 2 | Admit the bot in Meet. Poll `GET /api/bots/<object_id>/`. | Within 30 s of admission, `voice.state` is `"connected"`. |
| 3 | Wait without speaking. | The agent's greeting is heard in Meet within 60 s of admission. |
| 4 | Ask a question aloud from a second device in the meeting. | A spoken agent reply is heard in Meet. |
| 5 | Interrupt the agent mid-reply. | It stops talking. (Cygnus behavior: observed, not enforced by this repo.) |
| 6 | Send a second `POST /api/bots/join/` with `"can_speak": true` for the same URL. | HTTP 409 whose `speaking_bot` is the first bot's `object_id`. |
| 7 | Leave or end the meeting. Poll `GET /api/bots/<object_id>/`. | `state` is `ended` and `voice.state` is `"stopped"`. |
| 8 | `GET /api/meetings/<meeting object_id>/transcript/`, then check the participant in the Django admin or shell. | The agent's captioned line is listed under the bot's name, and that `Participant` has `is_bot=True`. |
| 9 | Run `pactl list short modules` on the bot host (or in the container). | No line contains `meet_out_<object_id>` or `vmic_<object_id>`. |

## API reference

All endpoints are under `/api/` (websocket relays under `/ws/`). See
[Security notes](#security-notes) for who can call what.

| Method & path | Auth | Purpose |
|---|---|---|
| `GET /api/meetings/` | none | List meetings. |
| `GET /api/meetings/<object_id>/` | none | One meeting's details. |
| `GET /api/meetings/<object_id>/transcript/` | none | The meeting's shared transcript, ordered by time. |
| `GET /api/meetings/<object_id>/recordings/` | DRF token | That meeting session's audio recordings. |
| `GET /api/recordings/?meeting_url=…` / `?meeting=<object_id>` | DRF token | Recordings for every session of a meeting URL (or one session). Each row has `audio_url`. |
| `GET /api/recordings/<object_id>/` | DRF token | One recording: `meeting`, `meeting_url`, `meeting_key`, `bot`, `state`, `file_path`, `duration_ms`, `size_bytes`, ... |
| `GET /api/recordings/<object_id>/audio/` | DRF token | Download the WAV (404 if the file is gone). |
| `GET /api/bots/` | none | List bots. |
| `GET /api/bots/<object_id>/` | none | One bot: `object_id`, `meeting`, `name`, `role`, `state`, `created_at`, `updated_at`, `can_speak`, `voice`. |
| `GET /api/bots/<object_id>/transcript/` | none | Resolves to that bot's meeting's transcript (same data as above). |
| `POST /api/bots/join/` | DRF token | Start a bot: `{"meeting_url", "name"?, "max_seconds"?, "can_speak"?}`. Returns 201 immediately with the bot plus `status_url`, `transcript_url`, `recordings_url`, `live_url`, `talk_url`, `live_ws_url`, `talk_ws_url` and `session_url`. 400 on invalid fields or `system_prompt`, 409/503 as described [above](#rejected-requests). |
| `GET /api/bots/<object_id>/live/?token=…` | signed link | The live screen-view details, once the bot is running (404 otherwise). |
| `GET /api/bots/<object_id>/talk/?token=…` | signed link | A page that captures your microphone and streams it into the meeting through that bot. |
| `GET /api/bots/<object_id>/session/?token=…` | signed link | A page with the live view and talk-in together. |
| `WS /ws/bots/<object_id>/live/?token=…` | signed link | Websocket relay to the bot's noVNC server. |
| `WS /ws/bots/<object_id>/talk/?token=…` | signed link | Websocket relay to the bot's audio-in server. |

`join` body limits: `meeting_url` up to 2048 characters and must contain `meet.google.com`;
`name` 1–255 characters (default `Meet Bot`); `max_seconds` 10–86400 (default 3600);
`can_speak` boolean (default `false`).

All ids in the API are opaque public identifiers (`mtg_...`, `bot_...`) — never the internal
numeric primary key.

## How multiple bots share one transcript

The **Meeting** owns the transcript, not the bot. `Participant` and `Utterance` rows point at
`Meeting`, so every bot joining the same meeting URL sees and contributes to the same
transcript. On launch, a bot is elected:
- If no *live* transcriber exists for that meeting, the new bot becomes the **transcriber**
  (it turns on captions and records).
- Otherwise it becomes a **listener** (it just joins — still usable for live-view/talk-in).

"Live" is judged by a recent heartbeat, not just a stored status — so a transcriber whose
process was killed doesn't permanently block a new one from taking over. The same liveness
rule decides whether a meeting already has a speaking bot (at most one per meeting).

When a speaking bot is admitted, every participant under the bot's display name is marked
`is_bot=True`, so the agent's voice, captioned by Meet under the bot's name, is flagged as a
bot in the transcript.

## Testing

```bash
venv/bin/python meet_bot/manage.py test bots
```

Tests are offline by default: Selenium's `driver`, subprocess calls (`x11vnc`, `websockify`,
`pactl`, `parec`, `pacat`), the LiveKit `rtc` module, the Cygnus token HTTP calls and
background-process spawning are all faked, so the suite runs fast without a real browser,
real audio devices, network access or a real meeting. The real-meeting check is the
[manual end-to-end checklist](#manual-end-to-end-checklist).

## Extending this project

- Read `AGENTS.md` first — it orients any contributor (human or AI agent) to the whole project
  and the workflow used to build it.
- Pick the next task from `ALL_TASKS.md` (respecting its listed dependencies); don't start work
  that isn't the current task.
- Deep, load-on-demand how-tos live in `.kiro/skills/`:
  - `django-prototype-foundation` — models, serializers, the read API.
  - `google-meet-selenium-adapter` — joining, caption auto-enable, DOM selectors.
  - `transcript-pipeline-and-controller` — caption manager, `BotController`, role election.
  - `live-view-and-audio-injection` — noVNC screen streaming, PulseAudio talk-in.
- Before changing the voice bridge, read `docs/livekit-integration/` and the
  [Cygnus agent limits](#cygnus-agent-limits-out-of-scope-for-this-repo).
- Coding/testing conventions are in `.kiro/steering/coding-standards.md` and
  `.kiro/steering/testing-workflow.md` — follow them for any change.
- The reference project this was distilled from (`attendee`) is **read-only** — never modify it;
  only port ideas from it into this codebase.

## Security notes

Before exposing this beyond your own machine:
- `POST /api/bots/join/` requires a DRF token (`Authorization: Token <token>`).
- The read endpoints (meetings, bots, transcripts) are **unauthenticated** by design in this
  version. Anyone who can reach the API can read every transcript. Restrict network access or
  add auth before exposing them.
- `/live/`, `/talk/`, `/session/` and the `/ws/` relays need a signed link token issued by
  `join`. It is tied to one bot and expires after 1 hour. Anyone holding the link can watch and
  talk through that bot until it expires.
- The bot's own x11vnc and audio-in servers bind to `127.0.0.1` with **no password**; they are
  reachable from outside only through the token-checked relays.
- `LIVEKIT_API_SECRET` grants full control of the LiveKit project. Prefer `TOKEN_MODE=cygnus`
  when the bot host should not hold it. Neither it nor `CYGNUS_API_KEY` is ever logged.
- `DEBUG` must be `False` and `SECRET_KEY` must be a real random value in any shared/production
  environment — never reuse the development defaults.
- Never commit `.env`, `db.sqlite3`, or any real credentials. `.gitignore` already covers these.

## Roadmap

See `ALL_TASKS.md` for the full, prioritized production backlog. Highlights of what's next:
- **P7-P9**: Redis + Celery workers for scaling bots across multiple machines, a stale-bot
  reaper, and scheduled joins.
- **P10-P12**: CI, observability, transcript export and retention.
- **P20**: a fallback speech-to-text source for meetings where captions are unavailable,
  rebuilt on the per-bot `meet_out_<id>` capture sink.
