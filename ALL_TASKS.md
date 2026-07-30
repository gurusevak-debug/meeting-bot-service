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
  path (Phases A–C) comes first; scale-out (Phase E) comes when needed.
- Note on IDs: task IDs (`Pxx`) are stable labels, not an ordering — after the Phase D "AI
  Response & Voice Loop" phase was inserted, ID numbers no longer run strictly top-to-bottom
  (e.g. Phase D holds P13–P17 while Phase E holds P7–P9). Follow **phase order + `Depends on`**,
  not the numeric ID.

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

### [x] P6.5 — Client UI for live/talk + working static files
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

### [x] P6.6 — Fix duplicate/overlapping Utterance storage (one row per spoken utterance)
- Why: transcripts currently contain duplicated/overlapping text instead of one row per spoken
  utterance (e.g. row 1 = "Hello", row 2 = "Hello \n Hi"), making transcript export (P12) and
  the new AI voice loop (Phase D) unreliable — the AI phase depends entirely on this table being
  clean, since `Utterance` becomes the AI's only view of what was said.
- Root cause (confirmed against the code, not assumed): `GoogleMeetAdapter.read_captions()`
  (`bots/google_meet/google_meet_adapter.py`) returns the ENTIRE caption region
  (`div[role="region"][aria-label="Captions"]`) as a single text block on every poll, with no
  speaker split (`speaker: None`). `CaptionTracker` (`bots/bot_controller/caption_tracker.py`)
  then treats that whole block as ONE evolving line: when the block changes after a caption was
  finalized, it mints a NEW `caption_id` whose text is the whole current block. Because Meet
  keeps previously-spoken lines visible in the pane, every new block still contains earlier
  text, so later rows re-include prior utterances — and all rows collapse onto one synthetic
  `device_id="meet"` participant. (Unrelated to TASK-002, which was audio capture; this is
  transcript persistence.)
- Do: read captions per caption LINE/NODE with a stable identity + speaker, instead of the whole
  region as one block. Google Meet's caption DOM exposes per-speaker line nodes; the reference
  `attendee` project scrapes these via an injected JS payload and streams one event per node
  (see the google-meet-selenium-adapter skill). Track each line independently through
  `CaptionTracker` / `ClosedCaptionManager` keyed on that stable per-line id, finalize per line
  (speaker/line change, line stable, or debounce), and key `TranscriptStore`'s
  `update_or_create(source_uuid=...)` on that per-line identity so re-reads UPDATE the same row
  rather than creating overlapping new ones. Attribute each row to the correct `Participant`
  (real speaker), not one synthetic "meet" participant. Optionally diff/dedupe against the last
  stored text per line as a safety net.
- Acceptance: each spoken utterance is stored exactly once, attributed to the correct speaker,
  in correct chronological order, with no repeated text carried over from prior utterances;
  add/adjust tests that reproduce the old bug (multi-speaker, staggered timing — e.g. User1
  "Hello" then ~5–10s later User2 "Hi") and assert one clean row per utterance.
- Depends on: — (bug fix on the already-shipped prototype caption pipeline; not blocked on any
  backlog task. Note: P6 is unrelated — it is the live-view/talk websocket gateway, not the
  transcript pipeline.)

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

## Phase D — AI Response & Voice Loop
Goal: close the loop — the AI reads the meeting's live transcript (the same `Utterance` table
already populated by the existing Google Meet closed-caption pipeline, once P6.6 fixes it) and
speaks a reply back into the meeting when it is actually THIS bot's turn to talk. Every stage
(AI provider, TTS, turn-taking) must be pluggable/swappable via config, since provider choices
may change over time. Design decision (read before implementing): do NOT put a mandatory
separate speech-to-text step on the primary AI-response path — the transcript is already
available for free from Meet's own captions in `Utterance`, and multiple bots may run
concurrently (one per meeting, or several in one meeting), so per-bot STT would multiply
compute cost/latency for no benefit. The AI pipeline reads directly from `Utterance`; the
Deepgram/Whisper STT task (P17) is only an OPTIONAL fallback transcript source, off the
critical path.

### [x] P13 — AI response provider abstraction
- Why: generating the bot's reply must not be hard-wired to one vendor; the provider will change
  over time, and the rest of the pipeline should not care which one is used.
- Do: a pluggable interface that takes recent `Utterance` context for a meeting and returns a
  reply as a STREAM of text. Backends: Google Gemini API, OpenAI API, or an internal "Cygnus"
  workflow app (org-internal; has its own knowledge base + tools; invoked as an app, not a raw
  model API). All backends return a streaming response; the abstraction collects the streamed
  chunks into one complete reply string before handing off to TTS. Keep the interface minimal
  (in: recent Utterance context; out: streamed text) so switching providers later needs no
  changes elsewhere in the pipeline.
- Acceptance: at least one provider wired end-to-end behind the abstraction; switching providers
  is a config change (no pipeline code changes); tests cover the streaming-collection logic with
  a mocked provider.
- Depends on: P6.6

### [x] P14 — TTS provider abstraction + playback into the meeting
- Why: the collected reply text must become audible speech in the meeting, and the TTS vendor
  must be swappable like the AI provider.
- Do: convert the AI's collected reply text into audio and play it through the bot's existing
  talk-in audio path (the PulseAudio virtual-mic route already used for manual talk-in), so the
  bot speaks in the meeting. Keep the TTS backend swappable via config, same pattern as P13.
- Acceptance: a text string reliably results in audible bot speech in the meeting via the
  existing talk-in path; provider swappable via config; tested with a mocked TTS backend.
- Depends on: —

### [x] P15 — Speak / turn-taking decision logic
- Why: deciding WHEN, and whether THIS bot specifically, should respond is not "reply after any
  silence" — it needs a real turn boundary, must ignore the bot's own speech, and must arbitrate
  when multiple bots share a meeting.
- Do: investigate and reuse/extend the existing `BotController` role-election mechanism (already
  shipped in the prototype) rather than inventing a new coordination mechanism, if it fits for
  deciding which bot "has the floor". Cover:
  - a configurable minimum silence/pause after the last human utterance before treating it as a
    turn boundary (short natural pauses are not turn-ends);
  - the bot must NOT react to its own TTS output being re-captioned as a new `Utterance` — verify
    whether Meet captions the bot's own talk-in speech (the bot is a participant on the talk-in
    mic path) and, if so, exclude the bot's own speaker identity (using P6.6's per-speaker
    attribution) from triggering a response;
  - when multiple bot instances are in the same meeting, only ONE responds (use/extend role
    election for arbitration, not independent per-bot decisions);
  - keep thresholds/config simple to start and easy to change later.
- Acceptance: bot does not respond to its own speech; bot waits for a genuine configurable pause
  before responding; with two bots in one test meeting only the elected bot responds; all
  thresholds are configurable; tested.
- Depends on: P6.6

### [~] P16 — End-to-end AI voice-loop orchestration
- Why: the pieces above are only useful wired together, per active bot/meeting, with
  conversation state maintained across turns.
- Do: wire it together — P15 decides a response window is open, P13 is invoked with recent
  `Utterance` context, its streamed output is collected, handed to P14 (TTS), and played into
  the meeting. Maintain per-meeting conversation context/state across turns.
- Acceptance: a spoken sentence in the meeting results in an audible AI reply spoken back,
  end-to-end, on a single dev/staging setup, with correct turn-taking behavior (no
  self-triggering, no multi-bot overlap); tested with mocked AI/TTS and a scripted turn-taking
  scenario.
- Depends on: P13, P14, P15

### [ ] P17 — Fallback STT provider (Deepgram/Whisper) — optional, off the critical path
- Why: capture speech when Google Meet's own live captions are disabled/unavailable for a
  meeting. Explicitly OPTIONAL and NON-blocking for P13–P16, which read from `Utterance`
  regardless of what produced the rows.
- Do: a pluggable alternate transcript source that writes into the same `Utterance` table/schema
  so nothing downstream knows or cares which source produced a given row; provider chosen by
  config (Deepgram API or local Whisper). Schema already supports it (`Utterance.source`,
  `source_uuid`). (Was previously P13 under the hardening phase; moved here because it is a
  fallback data source for the same table, not a scaling/hardening concern.)
- Acceptance: with captions off, audio is transcribed via the configured provider and stored
  correctly (no duplication regressions from P6.6); provider is swappable via config; tested.
- Depends on: P6.6 (writes the same `Utterance` table; must not reintroduce the duplication that
  P6.6 fixes); benefits from P7 (async processing)

## Phase E — Scale-out (multi-server, when needed)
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

## Phase F — Hardening & product polish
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

---

## Notes / parking lot (not scheduled yet)
- Kubernetes/Helm for autoscaling workers (after P7, if scale demands).
- Multi-tenancy: accounts, per-user quotas/rate limits.
- Real-time transcript push to clients (Redis pub/sub → websocket/SSE).
- Zoom/Teams adapters (currently out of scope).
- Visual avatar for the bot in meetings (possible future model/integration, referred to
  internally as "Yollo") — future idea only, not scheduled.
