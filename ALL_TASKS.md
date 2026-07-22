# ALL_TASKS.md — Production Backlog

The single source of "what to do next" for taking Meet Bot from a working prototype to a
production, multi-user, deployable service. **Pick ONE task from here at a time**, expand it
into `task.md` as small subtasks, implement test-first, verify, then mark it done here.
(See `.kiro/steering/workflow.md` for the full loop.)

## Status legend
- `[ ]` TODO   `[~]` IN PROGRESS   `[x]` DONE

## How to pick
- Do tasks roughly top-to-bottom, but **respect `depends on`**. Don't start a task whose
  dependencies aren't `[x]`.
- Target: **single server now**, **multi-server later**. Tasks are ordered so the single-server
  path (Phases A–C) comes first; scale-out (Phase D) comes when needed.

---

## Prototype (DONE — see REQUIREMENT.md Tasks 1–10)
- [x] Django project + models + read API, closed-caption pipeline, Selenium Google Meet
  adapter, BotController + role election, noVNC live view, PulseAudio talk-in, `launch_bot`
  CLI, `POST /api/bots/join/` API. Working end to end on a single dev machine.

---

## Phase A — Configuration & data foundation
Goal: 12-factor config and a production-grade database, without changing behavior.

### [x] P1 — Environment-based configuration (`.env` + `.env.example`)
- Why: secrets/config must come from the environment, not hardcoded, and be `DEBUG=False`-ready.
- Do: add `django-environ` (or `os.environ`); read `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`,
  `DATABASE_URL`, (later) `REDIS_URL` from env. Create `.env` (git-ignored) and a committed
  `.env.example`. Keep SQLite as the default when `DATABASE_URL` is unset.
- Acceptance: app boots from env values; `.env.example` lists every variable; no secrets in
  code; `manage.py check` clean; tests green.
- Depends on: —

### [x] P2 — PostgreSQL via Docker Compose
- Why: SQLite is single-writer; concurrent bots + API need real concurrency (see §12 of
  REQUIREMENT.md).
- Do: add `psycopg`/`dj-database-url`; a `docker-compose.yml` with `app` + `db` (postgres)
  services; `app` reads `DATABASE_URL`; run migrations against Postgres. SQLite still works
  locally when `DATABASE_URL` is unset.
- Acceptance: `docker compose up` runs the app on Postgres; migrations apply; tests green
  against both SQLite (local) and Postgres (compose).
- Depends on: P1

## Phase B — Documentation
### [x] P3 — README.md (human-facing)
- Why: newcomers must understand what/how/why and be able to build on it.
- Do: overview, features, architecture diagram, "how it works" flows, tech stack, annotated
  project structure, quick start (local + Docker), API reference, configuration (env vars),
  how to extend, security notes, roadmap (link to this file).
- Acceptance: a new dev can set up and run the project using only the README.
- Depends on: P1 (so env/config docs are accurate). Can run in parallel with P2.

## Phase C — Single-domain internet access (the deployable service)
Goal: real users reach the API + live view + talk over HTTPS on one domain, with auth.

### [x] P4 — Authentication & signed access
- Why: an internet-exposed service cannot be open. Live/talk URLs must be access-controlled.
- Do: API auth (DRF Token or JWT) on write endpoints (esp. `/join/`); **signed, expiring
  per-bot URLs** (or token check) for `/live/` and `/talk/`.
- Acceptance: unauthenticated write/live/talk requests are rejected; valid tokens work; tests
  cover allow + deny.
- Depends on: P1

### [x] P5 — Reverse proxy + TLS
- Why: HTTPS is required for `getUserMedia` (mic) on non-localhost, and gives one entry point.
- Do: add a reverse proxy (Traefik or nginx) to `docker-compose.yml`, terminating TLS
  (self-signed for dev, Let's Encrypt for real domains); route `/api` to the app.
- Acceptance: `https://<host>/api/...` works through the proxy; HTTP redirects to HTTPS.
- Depends on: P2

### [x] P6 — WebSocket gateway for live view + talk on one domain
- Why: today live/talk use random localhost ports, unreachable from the internet.
- Do: serve `/live/<bot_object_id>/` and `/talk/<bot_object_id>/` through the app (ASGI +
  Channels) or the proxy, forwarding to the bot's internal VNC/audio websocket (host:port from
  `bot.settings`). Enforce P4 auth. noVNC static assets served by app/proxy.
- Acceptance: a user opens one HTTPS domain and can watch a bot + talk into the meeting; no raw
  ports exposed; access is authenticated.
- Depends on: P4, P5

### [~] P6.5 — Client UI for live/talk + working static files
- Why: P6 made the live-view and talk-in **websockets** reachable on one domain, but there is
  still no page that actually USES them (the noVNC viewer HTML from Task 7 and the mic-capture
  HTML from Task 8 still point at the old raw-port URLs), and the Django admin/DRF browsable
  API render unstyled because static files are never collected/served outside `runserver`
  (`django.contrib.staticfiles` only auto-serves in Django's own dev server; Daphne/production
  do not, and no WhiteNoise/`collectstatic` step exists yet). Without this, P6 isn't actually
  usable by a real person yet, even though the underlying gateway works.
- Do:
  - A simple (no-CSS-required) Django template served at `/bots/<object_id>/session/` (or
    similar) that: shows a live screen view (noVNC canvas) using `live_ws_url`; has a
    "Start talking" / "Pause" button using `talk_ws_url` (adapt Task 8's mic-capture JS to the
    new websocket path from P6 instead of the old raw port).
  - Add `whitenoise` (or serve via Traefik) + a `collectstatic` step in `docker-entrypoint.sh`
    so admin/DRF CSS actually loads in Docker/production, not just under `runserver`.
- Acceptance: opening the session page for a running bot shows its live screen and lets you
  start/stop talking, using ONLY the P6 websocket paths (no raw ports); the Django admin site
  and the DRF browsable API render with their normal CSS when running via Docker Compose (not
  just `runserver`).
- Depends on: P6

## Phase C.5 — Container audio bug fixes (out-of-band, tracked here)

### [x] TASK-002 — Chrome/Selenium not detecting the container's virtual microphone
- Why: the bot's audio (PulseAudio virtual mic, already working at the OS level — see the
  P6.5-era Dockerfile/entrypoint fixes) never actually got captured by Chrome inside Docker;
  Google Meet showed "no microphone" for the bot even though it worked when run directly on the
  host. Confirmed root cause (found via Chrome DevTools Protocol inspection of Chrome's own
  device list, not guessed): Chromium on Linux deliberately refuses to list/open PulseAudio
  sources named "*.monitor" as microphones (documented upstream behavior, chromium bug 931749).
  Our virtual mic's only source was named exactly that way.
- Do: `AudioInjector.create_mic()` (`bots/live/audio_inject.py`) now also loads
  `module-remap-source` to clone the monitor into a non-monitor-named source
  (`<sink>_mic`), which Chrome enumerates normally; `BotController` points Chrome's
  `PULSE_SOURCE` at that new source. See `task-002-chrome-mic-detection.md` for full detail,
  including the disproven first attempt (a Chrome `AudioCaptureAllowed` policy, reverted).
- Acceptance: `pactl list source-outputs short` shows an active stream from the bot's Chrome
  automatically (no manual `pactl` step) — verified on a freshly rebuilt image via a real bot
  launched through `/api/bots/join/`; 71/71 tests pass; `manage.py check` clean.
- Depends on: — (fixes a regression/gap found while testing the already-shipped Docker audio
  setup; not blocked on anything else in this backlog)

## Phase D — Scale-out (multi-server, when needed)
Goal: run bots across many machines with a real job system.

### [ ] P7 — Redis + Celery workers
- Why: replace fragile subprocess spawning with a queue so bots run on separate worker
  containers/hosts, with retries and visibility.
- Do: add Redis + Celery to compose; the join API enqueues a "launch bot" job; worker
  containers run `run_bot`. Keep the subprocess path as a single-server fallback.
- Acceptance: `POST /join/` enqueues; a worker runs the bot; scales by adding workers; tests
  cover enqueue (broker mocked).
- Depends on: P2

### [ ] P8 — Stale-bot reaper
- Why: crashed/killed bots can leave stale DB rows and orphaned containers/processes.
- Do: a periodic job (Celery beat, or a management command on a cron) that marks bots with
  dead heartbeats as `ended`/`failed` and ends orphaned meetings.
- Acceptance: a bot with an old heartbeat is reaped; meeting state is corrected; tests cover it.
- Depends on: P7 (or standalone command sooner if useful)

### [ ] P9 — Scheduled joins
- Why: "join this meeting at 3pm" is a common product need.
- Do: accept a `join_at` timestamp on `/join/`; Celery schedules the launch.
- Acceptance: a future-dated join launches at the right time; tests cover scheduling.
- Depends on: P7

## Phase E — Hardening & product polish
### [ ] P10 — CI pipeline
- Do: GitHub Actions running `ruff` (lint/format check), `manage.py test`, and `docker build`
  on every push/PR.
- Acceptance: CI is green on main; failing tests/lint block merges.
- Depends on: P1

### [ ] P11 — Observability
- Do: structured JSON logging, a `/healthz` endpoint, Sentry for errors, basic metrics.
- Acceptance: health check returns OK; errors reach Sentry; logs are structured.
- Depends on: P1

### [ ] P12 — Transcript export & retention
- Do: export a meeting transcript as JSON/CSV/WebVTT; a retention/cleanup policy for old data.
- Acceptance: export endpoints return correct formats; old data is cleaned per policy; tested.
- Depends on: P2

### [ ] P13 — STT fallback (Deepgram/Whisper)
- Why: capture speech when Google Meet captions are unavailable/disabled.
- Do: pluggable STT provider writing meeting-level `Utterance`s from per-participant audio;
  provider chosen by config (Deepgram API or local Whisper). Schema already supports it
  (`Utterance.source`, `source_uuid`).
- Acceptance: with captions off, audio is transcribed and stored; provider is swappable; tested.
- Depends on: P1 (config); benefits from P7 (async processing)

---

## Notes / parking lot (not scheduled yet)
- Kubernetes/Helm for autoscaling workers (after P7, if scale demands).
- Multi-tenancy: accounts, per-user quotas/rate limits.
- Real-time transcript push to clients (Redis pub/sub → websocket/SSE).
- Zoom/Teams adapters (currently out of scope).
