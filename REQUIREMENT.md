# Meet Bot — Requirements & Implementation Plan

A simplified Django prototype where a bot joins a **Google Meet** on the user's
behalf, auto-enables closed captions, captures the live transcript per speaker,
and stores it in **SQLite**. The transcript is exposed via a JSON API, and each
bot offers a live view of its screen plus two-way audio so the user can watch
the meeting and talk into it.

This project is intentionally kept **simple and self-explanatory**. It is
inspired by the reference project at `/home/auriga/side_projects/attendee/attendee`
(read-only reference), but strips away everything not needed for a Google Meet
closed-caption prototype.

---

## 1. Goals

- Join a Google Meet anonymously (as a guest) with a display name.
- Auto-enable Google Meet closed captions, with a retry window that handles the
  CC button appearing late (e.g. a few seconds after join).
- Capture the closed-caption transcript, attributed per speaker, and store it in
  SQLite.
- Expose the stored transcript via a read-only JSON API.
- Support **multiple bots in the same meeting**, where **only one bot transcribes**
  and all bots share that single transcript.
- Provide a **live screen view** of any bot over a websocket, with a dedicated UI
  page, and the ability to **talk into the meeting from the user's mic**.

## 2. Non-Goals (explicitly out of scope for the prototype)

- No PostgreSQL, Redis, or Celery. SQLite + synchronous execution only.
- No cloud storage (S3 / Azure), no GStreamer audio/video recording.
- No Zoom or Microsoft Teams support — Google Meet only.
- No projects / organizations / billing / webhooks / Kubernetes.
- **No STT (speech-to-text) yet.** Captions only. STT is a documented future
  extension (see Section 9).

## 3. Key Decisions (agreed)

| # | Decision |
|---|----------|
| Transcript source | Google Meet **closed captions** only. Bot auto-enables CC with a robust retry loop. |
| STT | **Skipped for now.** Schema/persistence designed so Deepgram **or** Whisper (user's choice) can be added later without reworking the schema. |
| Bot auth | **Anonymous guest join** with a display name. |
| Trigger | Django **management command** (`launch_bot`). |
| Read side | **JSON API only** (Django REST Framework). |
| Live view | **noVNC** (`x11vnc` + `websockify`) to watch the bot's Xvfb screen live. |
| Talk-in | **PulseAudio virtual mic** fed by a websocket audio-in endpoint from the browser mic. |
| Multi-bot | Transcript is owned by the **Meeting**, not the Bot. One bot per meeting is the `TRANSCRIBER`; the rest are `LISTENER`s that just sit in the meeting (usable for talk-in). All bots share the single transcript. |
| Environment | Linux host, **Xvfb already installed**. |

## 4. Reference Project Notes (what we reuse)

From `/home/auriga/side_projects/attendee/attendee`:

- **Joining**: Selenium + Chrome on an Xvfb virtual display, joining as `--guest`,
  with an injected JS payload (`google_meet_chromedriver_payload.js`) that drives
  the DOM.
- **CC auto-enable**: clicks `button[aria-label="Turn on captions"]` and confirms
  via `button[aria-label="Turn off captions"]`, retrying over a window. (See
  `bots/google_meet_bot_adapter/google_meet_ui_methods.py`, `click_captions_button`.)
- **Caption capture**: injected JS scrapes caption DOM nodes and streams them over
  a local WebSocket to Python; a `ClosedCaptionManager` / `GroupedClosedCaptionManager`
  debounces and finalizes captions, then persists them as `Utterance` rows tied to
  a `Participant`.
- **Reference data chain**: `Bot -> Recording -> Utterance` + `Participant`,
  orchestrated by a `BotController`. **We simplify** to
  `Meeting -> Bot` / `Meeting -> Participant` / `Meeting -> Utterance` (dropping
  `Recording`) with a lightweight `state` field.

## 5. Architecture

```mermaid
flowchart TD
    CLI["manage.py launch_bot --url --name"] --> ELECT[Find/create Meeting + elect role]
    ELECT --> BC[BotController]
    BC --> ADP[GoogleMeetBotAdapter -- Selenium + Xvfb]
    ADP -->|inject JS payload| CHROME[Chrome on Xvfb display]
    CHROME -->|caption DOM events over local WS| WS[Caption WebSocket server]
    WS --> CCM[ClosedCaptionManager]
    CCM -->|save_utterance| DB[(SQLite: Meeting-level Participants + Utterances)]
    DB --> API[DRF JSON API -- shared transcript]

    XVFB[Xvfb display] --> X11VNC[x11vnc] --> WSFY[websockify] --> NOVNC[noVNC viewer page]
    NOVNC -->|mic audio over WS| AINJ[Audio-inject endpoint] --> PA[PulseAudio virtual mic] --> CHROME
```

Multi-bot / shared transcript:

```mermaid
flowchart TD
    subgraph M["Meeting (per meeting_url)"]
      T[Bot: TRANSCRIBER -- enables CC, captures]
      L1[Bot: LISTENER -- idle / talk only]
      L2[Bot: LISTENER -- idle / talk only]
    end
    T -->|captions| CCM[ClosedCaptionManager] --> DB[(Meeting-level Participants + Utterances)]
    DB --> API[Shared transcript API]
    L1 -.->|live view + mic| LIVE[noVNC + PulseAudio]
    L2 -.->|live view + mic| LIVE
    T -.->|live view + mic| LIVE
```

## 6. Proposed Project Layout

```
meet-bot/
  REQUIREMENT.md          # this file
  requirements.txt
  meet_bot/               # Django project
    manage.py
    db.sqlite3
    meet_bot/             # settings package
      settings.py
      urls.py
    bots/                 # single app
      models.py           # Meeting, Bot, Participant, Utterance
      admin.py
      serializers.py      # DRF
      views.py            # read API
      urls.py
      management/commands/launch_bot.py
      bot_controller/
        bot_controller.py
        closed_caption_manager.py
      google_meet/
        web_bot_adapter.py            # trimmed Selenium/WS base
        google_meet_bot_adapter.py
        google_meet_ui_methods.py     # join + CC auto-enable
        google_meet_chromedriver_payload.js  # trimmed caption scraper
      live/
        screen_stream.py  # x11vnc + websockify orchestration
        audio_inject.py   # PulseAudio virtual mic + WS audio-in
        static/viewer.html # noVNC + mic capture UI
```

## 7. Data Model

Transcript is owned by the **Meeting** so it can be shared by every bot in that
meeting.

**Meeting**
- `object_id` (unique, auto-generated, prefix e.g. `mtg_`)
- `meeting_url`
- `state` — `ACTIVE` / `ENDED`
- `created_at`, `updated_at`, `ended_at` (nullable)

**Bot**
- `object_id` (unique, auto-generated, prefix e.g. `bot_`)
- `meeting` (FK -> Meeting)
- `name` (display name in the meeting)
- `role` — `TRANSCRIBER` / `LISTENER`
- `state` — `READY` / `JOINING` / `JOINED` / `ENDED` / `FAILED`
- `settings` (JSON)
- `created_at`, `updated_at`
- Invariant: at most one **active** `TRANSCRIBER` per meeting.

**Participant** (a human/bot seen in the meeting)
- `meeting` (FK -> Meeting)
- `uuid` (platform/device id)
- `full_name` (nullable)
- `is_host`, `is_bot` (booleans)
- `created_at`, `updated_at`
- Unique per `(meeting, uuid)`.

**Utterance** (one finalized caption line)
- `meeting` (FK -> Meeting)
- `participant` (FK -> Participant)
- `text`
- `timestamp_ms` (start, ms)
- `duration_ms`
- `is_final` (bool)
- `source` — `CLOSED_CAPTION` (future: `DEEPGRAM`, `WHISPER`)
- `source_uuid` (unique — used for dedup/upsert)
- `created_at`, `updated_at`

## 8. Task Breakdown

Tasks are incremental and each ends in a demoable state. We proceed one at a time.

### Task 1 — Project setup, dependencies, app wiring
- Add DRF to `INSTALLED_APPS`; keep SQLite; include `bots.urls` from the root urls.
- Pin deps in `requirements.txt`: `djangorestframework`, `selenium`, `websockets`,
  `pyvirtualdisplay` (plus existing Django).
- **Tests**: `python manage.py check` passes; migrations run on a fresh test DB.
- **Demo**: `runserver` boots and `/admin/` loads.

### Task 2 — Core data models + admin
- Implement `Meeting`, `Bot`, `Participant`, `Utterance` per Section 7. Register in
  admin.
- **Tests (TDD)**: creation, FK relationships, unique constraints, auto `object_id`,
  and the "at most one active TRANSCRIBER per meeting" invariant/helper.
- **Demo**: create a meeting with two bots (one TRANSCRIBER, one LISTENER) and shared
  utterances via admin/shell.

### Task 3 — Read JSON API (meeting-centric)
- Endpoints:
  - `GET /api/meetings/`
  - `GET /api/meetings/<object_id>/`
  - `GET /api/meetings/<object_id>/transcript/`
  - `GET /api/bots/`
  - `GET /api/bots/<object_id>/` (includes meeting + role)
  - `GET /api/bots/<object_id>/transcript/` (resolves to the bot's meeting transcript)
- Transcript ordered by `timestamp_ms`, attributed per speaker.
- **Tests (TDD)**: two bots on one meeting return the **same** shared transcript;
  ordering and speaker attribution correct.
- **Demo**: `curl` the transcript via either bot id and get the shared transcript.

### Task 4 — ClosedCaptionManager + persistence callback (pure Python)
- Port a trimmed caption manager that debounces/finalizes captions and, on finalize,
  upserts a `Participant` and creates/updates an `Utterance` scoped to the `Meeting`
  via a `save_utterance` callback. Persist final captions.
- **Tests (TDD)**: partial->final captions, multiple speakers, dedup by `source_uuid`,
  rows attached to the correct meeting.
- **Demo**: feed sample caption dicts and see the meeting transcript via the API.

### Task 5 — Selenium web base + Google Meet adapter (guest join + CC auto-enable)
- Port a trimmed `web_bot_adapter` (Xvfb display, Chrome launch, local caption
  WebSocket server) and `google_meet` adapter/ui-methods for guest join, "Join now",
  and the CC auto-enable retry loop. Include a trimmed JS payload that scrapes caption
  DOM nodes and posts them to the local WebSocket.
- **Tests**: unit-test UI-method helpers with a mocked driver; guard live-browser
  paths behind an env flag.
- **Demo**: bot joins a real Meet on Xvfb and captions get enabled (verified via
  logs/screenshot).

### Task 6 — BotController + `launch_bot` command with role election
- `launch_bot --url --name` finds/creates the active `Meeting` for the URL and elects
  the role: `TRANSCRIBER` if none active, else `LISTENER`.
- `BotController` runs the adapter; only a `TRANSCRIBER` enables CC and pipes captions
  -> `ClosedCaptionManager` -> meeting-level DB. `LISTENER`s join and idle.
- Handle state transitions, meeting-end/removal detection, and flush on exit.
- Note: if the transcriber leaves while listeners remain, the session's transcript
  ends (transcriber **re-election** is a future nicety — see Section 9).
- **Tests**: integration test — launch two bots on one URL, assert exactly one
  `TRANSCRIBER`, both share the transcript produced by the transcriber's caption events.
- **Demo**: launch two bots against the same meeting; both appear, one transcribes,
  and the shared transcript is readable via either bot.

### Task 7 — Live screen view (noVNC over websocket + viewer page)
- Attach `x11vnc` to the bot's Xvfb display and expose via `websockify` + a minimal
  `viewer.html` (noVNC). Add a route to serve the viewer page and surface the
  connection URL. Manage `x11vnc`/`websockify` lifecycle with the bot session.
- Security: **localhost-bound by default; no auth in the prototype** (documented).
- **Tests**: process-lifecycle unit tests (mocked subprocess) for start/stop; manual
  visual verification.
- **Demo**: open the viewer page and watch any bot's live Meet screen.

### Task 8 — Two-way audio (talk into the meeting from your mic)
- Create a PulseAudio virtual microphone that Chrome uses as its input; add a websocket
  audio-in endpoint that receives the browser mic audio and pipes it into the virtual
  mic. Extend `viewer.html` to capture and stream mic audio.
- Security: localhost-bound; no auth in the prototype (documented).
- **Tests**: unit-test the audio-inject wiring (mocked audio device/subprocess);
  manual end-to-end voice check.
- **Demo**: speak through any bot (including a LISTENER) and participants hear you.

### Task 9 — Join API (run bots as a service)
- Let other applications start a bot over HTTP instead of the CLI, so this project can be
  used as a service.
- **Endpoint**: `POST /api/bots/join/` with body `{"meeting_url", "name", "max_seconds"}`.
  Creates the bot (with role election) and returns immediately (HTTP 201) with the bot's
  `object_id`, `role`, `meeting`, and URLs for `status`, `transcript`, `live`, and `talk`.
- **Non-blocking design without Celery/Redis**: the API elects/creates the bot record, then
  **spawns a detached background process** (`python manage.py run_bot --bot-id <id>`) that runs
  the `BotController`. This keeps the "one OS process per bot" isolation (each bot has its own
  Xvfb/Chrome/PulseAudio/DISPLAY) while the HTTP request returns right away. A new `run_bot`
  command runs the controller for an existing bot id; `launch_bot` stays for blocking CLI use.
  Per-bot logs go to `/tmp/meetbot_<object_id>.log`.
- **Client flow**: `POST /api/bots/join/` -> poll `GET /api/bots/<id>/` for `state`
  (joining -> joined -> ended) and the `live`/`talk` URLs (which appear once running) ->
  read the shared transcript at `GET /api/meetings/<meeting_id>/transcript/`.
- **Security**: the join endpoint is unauthenticated in the prototype (localhost). Add auth
  before exposing it (see §10, §12).
- **Tests**: `POST /api/bots/join/` creates a bot and spawns the process (subprocess mocked);
  rejects non-Google-Meet URLs (400).
- **Demo**: `curl -X POST /api/bots/join/` starts a bot that joins a meeting; polling the
  status URL shows it reach `joined`, and the transcript/live/talk URLs work.

### Task 10 — Dockerize & deploy (make it run anywhere)
- Package the whole system into a Docker image so it can be deployed on any server
  without a physical screen.
- The image installs: Python + our `requirements.txt`, **Google Chrome** (pinned version),
  **Xvfb** (virtual display), plus **x11vnc + websockify/noVNC** (Task 7) and
  **PulseAudio** (Task 8).
- Run **real (non-headless) Chrome inside Xvfb**, never Chrome's `--headless` mode —
  Google Meet blocks headless browsers. Xvfb gives Chrome a fake screen on a server that
  has no monitor.
- Rely on **Selenium Manager** (built into Selenium 4.6+) to fetch the matching
  chromedriver automatically; pin a chromedriver only if the server has no internet.
- An entrypoint script starts Xvfb (and PulseAudio) before launching the bot / Django.
- Docker gotchas to handle: run Chrome with `--no-sandbox` (or a seccomp profile) and give
  the container a larger `/dev/shm` (e.g. `--shm-size=2g`) so Chrome doesn't crash.
- Resource note: each bot is a full Chrome + Xvfb (hundreds of MB to ~1 GB RAM each);
  size the host for the number of concurrent bots.
- **Tests**: `docker build` succeeds; a container can run `manage.py check` and the test
  suite; a manual smoke test joins a real meeting from inside the container.
- **Demo**: `docker run` the image and have a bot join a meeting and store a transcript,
  with the live view reachable from the host.

## 9. Future Extensions (not in this plan)

- **Pluggable STT** (Deepgram **or** Whisper by user choice) that writes meeting-level
  utterances from per-participant audio when captions are unavailable. The schema
  (`Utterance.source`, `source_uuid`) already supports this.
- **Transcriber re-election** if the current transcriber leaves while listeners remain.
- Full custom **WebRTC gateway** (aiortc) as an alternative to noVNC + PulseAudio.

## 10. Security Notes

- The live-view and audio-in endpoints are **unauthenticated** in the prototype and
  bound to localhost. Do not expose them publicly without adding authentication.
- `DEBUG=True` and the dev `SECRET_KEY` are for local prototype use only.

## 11. Environment / Prerequisites

- Linux host with **Xvfb** (already installed).
- Chrome/Chromedriver (verify availability during Task 5 setup).
- `x11vnc`, `websockify`/noVNC (Task 7), and PulseAudio utilities (Task 8) — install
  as those tasks are reached.

## 12. Scaling & Deployment Notes

How the system runs many bots, and what to change for real multi-user scale.

### One process per bot
- Each bot runs as its **own OS process** — one `launch_bot` command per bot. This is what
  makes bots independent, so a different user can drive/repurpose any bot.
- **Do not run two bots inside one Python process.** The X11 `DISPLAY` variable is per-process;
  two bots in one process would share one screen. (Verified: two separate processes each get
  their own Xvfb display, e.g. `:2` and `:3`, even when started simultaneously.)

### Each bot is isolated
- Per bot: its own **Xvfb** virtual screen + **Chrome** + **x11vnc/websockify** on
  **dynamically chosen free ports** (no port collisions).
- Bots on the same meeting URL share ONE transcript (the Meeting owns it); role election makes
  the first bot the TRANSCRIBER and the rest LISTENERs.

### Display / Wayland
- On a **Wayland** desktop, Chrome must be forced onto Xvfb (we set `DISPLAY=:N` and remove
  `WAYLAND_DISPLAY`/`XDG_SESSION_TYPE`), otherwise it renders on the real screen and bots
  collide. On a **headless server** there is no Wayland/X at all — Xvfb is the only display and
  the same code works unchanged.
- Never use Chrome `--headless` (Google Meet blocks it). Xvfb gives the "invisible" behavior.
- `DISPLAY` is a **runtime** X11 variable set per-process by the app (via pyvirtualdisplay).
  It is NOT application configuration and does **not** belong in a `.env` file.

### Database
- Prototype uses **SQLite** with **WAL mode + a 20s busy timeout** (see `bots/apps.py`), which
  lets a handful of bots write concurrently without "database is locked" errors.
- For real multi-user scale, migrate to **PostgreSQL** (removes SQLite's single-writer limit).
- To launch/track many bots as background jobs (instead of blocking terminal processes),
  add **Redis + Celery** later. Both are intentionally out of scope for the prototype.

### Resources
- Each bot ≈ a full Chrome + Xvfb: roughly a few hundred MB to ~1 GB RAM. Concurrency is
  bounded by host RAM/CPU. In Docker, give the container a larger `/dev/shm` (`--shm-size=2g`).

### Security (unchanged from §10)
- Live-view and audio-in endpoints are unauthenticated and localhost-bound in the prototype.
  Add authentication before exposing them beyond localhost.
