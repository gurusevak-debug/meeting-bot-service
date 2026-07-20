# Meet Bot

A service that sends a bot into a **Google Meet**, records the meeting's **closed-caption
transcript**, lets you **watch the bot's screen live** in a browser, and lets you **talk into
the meeting** from your microphone — all drivable by a CLI command or an HTTP API.

Google Meet only, for now. Transcript comes from Meet's own closed captions (speech-to-text is
a planned addition — see [Roadmap](#roadmap)).

## Table of contents
- [How it works](#how-it-works)
- [Features](#features)
- [Tech stack](#tech-stack)
- [Project structure](#project-structure)
- [Quick start — local development](#quick-start--local-development)
- [Quick start — Docker Compose](#quick-start--docker-compose)
- [Configuration (environment variables)](#configuration-environment-variables)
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
6. Everything is exposed as read JSON over `/api/...`, so any external app can start a bot,
   poll its status, read the shared transcript, and get links to watch/talk.

## Features
- Joins Google Meet as an anonymous guest (no Google account needed).
- Auto-enables closed captions with a retry loop (handles the button appearing late).
- Records a per-speaker transcript, shared by every bot in the same meeting.
- Multiple bots per meeting: one transcriber, the rest listeners — all independent processes.
- Live view of any bot's screen in a browser (noVNC over a websocket).
- Talk into the meeting from your browser microphone, through any bot.
- Start bots via CLI (`launch_bot`) or HTTP (`POST /api/bots/join/`, non-blocking).
- Read-only JSON API for meetings, bots, and transcripts.
- Runs from a single Dockerfile / Docker Compose stack (Chrome + Xvfb + x11vnc + PulseAudio).

## Tech stack
- **Django 5** + **Django REST Framework** — web app and JSON API.
- **Selenium** + **Google Chrome** — drives the meeting in a real browser.
- **Xvfb** (`pyvirtualdisplay`) — invisible virtual screen per bot.
- **x11vnc** + **websockify** + **noVNC** — live screen view in a browser.
- **PulseAudio** — virtual microphone for talking into the meeting.
- **SQLite** (local dev default) or **PostgreSQL** (via Docker Compose) — database.
- **Docker** / **Docker Compose** — packaging and deployment.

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
  docker-compose.yml       # app + PostgreSQL, for local/prod-like runs
  .kiro/
    steering/              # always-on rules: workflow, architecture, coding standards, testing
    skills/                # deep how-tos: adapter, transcript pipeline, live/audio, Django setup
  meet_bot/                # the Django project
    manage.py
    meet_bot/               # settings package (settings.py, urls.py, asgi.py, wsgi.py)
    bots/                    # the single Django app
      models.py               # Meeting, Bot, Participant, Utterance
      serializers.py           # DRF serializers (explicit fields, no PK leakage)
      views.py                 # read-only API + the /join/, /live/, /talk/ actions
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
      google_meet/               # all Selenium/Chrome/DOM code, isolated behind one adapter
        google_meet_adapter.py
      live/                      # live view + talk-in, isolated from transcript logic
        screen_streamer.py         # x11vnc + websockify lifecycle (noVNC)
        audio_inject.py            # PulseAudio virtual mic + audio-in websocket server
```

## Quick start — local development

Prerequisites: Python 3.10+, Google Chrome, Xvfb. (`x11vnc`, `websockify`, `novnc`, and
PulseAudio tools are only needed if you want the live-view/talk features — see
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

# 5) Run the API server
venv/bin/python meet_bot/manage.py runserver 127.0.0.1:8000
```

Start a bot from the CLI (blocking — runs until the meeting ends or `--max-seconds` elapses):
```bash
venv/bin/python meet_bot/manage.py launch_bot \
  --url "https://meet.google.com/xxx-xxxx-xxx" --name "Meet Bot" --max-seconds 300
```

Or start one over HTTP (returns immediately; the bot runs in the background):
```bash
curl -X POST http://127.0.0.1:8000/api/bots/join/ \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/xxx-xxxx-xxx","name":"Meet Bot","max_seconds":300}'
```

## Quick start — Docker Compose

Runs the app together with a PostgreSQL database.

```bash
cp .env.example .env   # if you haven't already
docker compose up --build
```

This starts a `db` (PostgreSQL) service and an `app` service; the entrypoint script waits for
the database, runs migrations, then starts the server on port 8000.

```bash
curl -s http://127.0.0.1:8000/api/meetings/ | python3 -m json.tool
```

> Note: the live-view and talk-in websockets currently bind to ports chosen at runtime inside
> the bot's process. Routing them through one public domain (instead of raw host ports) is
> planned — see `ALL_TASKS.md` task **P6**.

## Configuration (environment variables)

All configuration lives in `.env` (git-ignored). `.env.example` is the committed template —
copy it to `.env` and adjust. See it for the authoritative, up-to-date list; summary:

| Variable | Default | Meaning |
|---|---|---|
| `DEBUG` | `False` (code default) | Django debug mode. Only `True` for local development. |
| `SECRET_KEY` | dev-only placeholder | Django's cryptographic signing key. Set a real random value in production. |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated hostnames allowed to serve the app. |
| `DATABASE_URL` | unset (→ local SQLite) | e.g. `postgres://meetbot:meetbot@localhost:5432/meetbot`. Unset = SQLite fallback; set = PostgreSQL. |

Rule of thumb: never hardcode secrets/config in code — add a new variable to both `.env.example`
(documented) and `settings.py` (read via `env(...)`).

## API reference

All endpoints are under `/api/`. Read endpoints are unauthenticated in this version — see
[Security notes](#security-notes) before exposing this beyond your own machine.

| Method & path | Purpose |
|---|---|
| `GET /api/meetings/` | List meetings. |
| `GET /api/meetings/<object_id>/` | One meeting's details. |
| `GET /api/meetings/<object_id>/transcript/` | The meeting's shared transcript, ordered by time. |
| `GET /api/bots/` | List bots. |
| `GET /api/bots/<object_id>/` | One bot's details (includes its meeting and role). |
| `GET /api/bots/<object_id>/transcript/` | Resolves to that bot's meeting's transcript (same data as above). |
| `POST /api/bots/join/` | Start a bot: `{"meeting_url", "name"?, "max_seconds"?}`. Returns immediately (201) with the bot's id, role, and status/transcript/live/talk URLs. Runs the bot in a separate background process. |
| `GET /api/bots/<object_id>/live/` | The live screen-view URL, once the bot is running. |
| `GET /api/bots/<object_id>/talk/` | A page that captures your microphone and streams it into the meeting through that bot. |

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
process was killed doesn't permanently block a new one from taking over.

## Testing

```bash
venv/bin/python meet_bot/manage.py test bots
```

Tests are offline by default: Selenium's `driver`, subprocess calls (`x11vnc`, `websockify`,
PulseAudio tools), and background-process spawning are all mocked, so the suite runs fast
without a real browser, real audio devices, or a real meeting.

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
- Coding/testing conventions are in `.kiro/steering/coding-standards.md` and
  `.kiro/steering/testing-workflow.md` — follow them for any change.
- The reference project this was distilled from (`attendee`) is **read-only** — never modify it;
  only port ideas from it into this codebase.

## Security notes

This project ships with prototype-level defaults. Before exposing it beyond your own machine:
- The API (including `POST /api/bots/join/`) and the `/live/`/`/talk/` endpoints are
  **unauthenticated**. Add authentication (see `ALL_TASKS.md` task **P4**) before deploying.
- The live-view (`x11vnc`) and talk-in websockets bind to `127.0.0.1` with **no password** by
  design — safe only because nothing external can reach them yet.
- `DEBUG` must be `False` and `SECRET_KEY` must be a real random value in any shared/production
  environment — never reuse the development defaults.
- Never commit `.env`, `db.sqlite3`, or any real credentials. `.gitignore` already covers these.

## Roadmap

See `ALL_TASKS.md` for the full, prioritized production backlog. Highlights of what's next:
- **P3** (this file) → **P4/P5/P6**: authentication, HTTPS reverse proxy, and a single-domain
  websocket gateway for live-view/talk-in.
- **P7-P9**: Redis + Celery workers for scaling bots across multiple machines, a stale-bot
  reaper, and scheduled joins.
- **P10-P13**: CI, observability, transcript export/retention, and a pluggable speech-to-text
  fallback (Deepgram or Whisper) for meetings where captions are unavailable.
