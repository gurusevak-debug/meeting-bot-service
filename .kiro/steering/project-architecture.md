---
inclusion: always
---

# Meet Bot — Architecture Rules

Two planning docs, read both before implementing:
- `REQUIREMENT.md` — the **prototype** spec (Tasks 1–10). COMPLETE and working.
- `ALL_TASKS.md` — the **production** backlog. Active work is picked from here.
Reference project (READ-ONLY, never modify): `/home/auriga/side_projects/attendee/attendee`.

## Project phase
- The prototype (Tasks 1–10 in `REQUIREMENT.md`) is **DONE**: a bot joins Google Meet,
  records the closed-caption transcript, streams its screen (noVNC), takes mic audio, and can
  be started via `POST /api/bots/join/`.
- We are now in the **production phase** (`ALL_TASKS.md`): hardening for real, multi-user,
  deployable use.

## Scope that still holds
- Google Meet only. No Zoom/Teams.
- Transcript source = Google Meet **closed captions**. STT (Deepgram/Whisper) is a planned
  production task, not yet built — design for it.
- One OS process per bot (own Xvfb/Chrome/PulseAudio/DISPLAY); never two bots in one process.
- The **Meeting** owns the transcript (see below).

## Scope that CHANGES in production (now allowed / planned — see ALL_TASKS.md)
- **PostgreSQL** replaces SQLite (SQLite stays as the easy local-dev default).
- **Redis + Celery** for queued/scheduled bot launches and real-time fan-out (added when
  scaling beyond one server; single-server may keep the subprocess launcher initially).
- Reverse proxy + TLS + a websocket gateway to serve live-view/talk on one domain.
- Config via **environment variables** (`.env`), `DEBUG=False`-ready, auth on endpoints.
Do not add these ad hoc — implement them as their `ALL_TASKS.md` task with tests.

## Ownership of data
- The **Meeting** owns the transcript, not the Bot. `Participant` and `Utterance` hang off
  `Meeting` so every bot in a meeting shares one transcript.
- Multiple bots per meeting: exactly one active `TRANSCRIBER` (enables CC + captures); all
  others are `LISTENER`s (join, idle, available for live-view/talk only).
- Role election on launch: the first live bot for an active meeting URL becomes the
  `TRANSCRIBER`; the rest become `LISTENER`s. "Live" is decided by a recent heartbeat, so a
  killed/ghost transcriber does not block a new one.

## Module boundaries (bots app)
- `models.py` — Meeting, Bot, Participant, Utterance (see REQUIREMENT.md §7).
- `serializers.py` / `views.py` / `urls.py` — read-only JSON API (meeting-centric).
- `bot_controller/` — orchestration; wires adapter → caption manager → DB. No Selenium
  details leak into models or views.
- `google_meet/` — all Selenium/Chrome/DOM/JS-payload code. Isolated behind the adapter.
- `live/` — noVNC screen streaming + PulseAudio audio injection. Isolated from transcript logic.

## Reuse rules
- Port from the reference project by **understanding then simplifying** — copy only what
  Google Meet + closed captions need. Strip Zoom/Teams, billing, webhooks, k8s, audio/video
  recording, and external transcription paths.
- Keep the caption dedup/finalize logic faithful (it handles Meet's noisy caption stream),
  but persist to our simplified meeting-scoped schema.

## Build order
Prototype build order was `REQUIREMENT.md` §8 (done). Production work follows `ALL_TASKS.md`
and the process in `.kiro/steering/workflow.md`: pick ONE task, expand it into `task.md`
subtasks, implement test-first, verify, then mark it done in both `task.md` and `ALL_TASKS.md`.
One task at a time; each ends demoable and verified. Do not start a later task early.
