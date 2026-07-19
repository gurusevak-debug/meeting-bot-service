---
inclusion: always
---

# Meet Bot — Architecture Rules

Authoritative plan: `REQUIREMENT.md` at the repo root. Read it before implementing.
Reference project (READ-ONLY, never modify): `/home/auriga/side_projects/attendee/attendee`.

## Scope discipline (prototype)
- Google Meet only. No Zoom/Teams.
- SQLite only. No Postgres, Redis, Celery, S3/Azure, GStreamer, or Kubernetes.
- Transcript source = Google Meet **closed captions** only. STT (Deepgram/Whisper)
  is a future extension — design for it, do not build it yet.
- Run synchronously (management command), not via a task queue.

## Ownership of data
- The **Meeting** owns the transcript, not the Bot. `Participant` and `Utterance`
  hang off `Meeting` so every bot in a meeting shares one transcript.
- Multiple bots per meeting: exactly one active `TRANSCRIBER` (enables CC + captures);
  all others are `LISTENER`s (join, idle, available for live-view/talk only).
- Role election happens on launch: first bot for an active meeting URL becomes
  `TRANSCRIBER`; the rest become `LISTENER`.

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
Follow the task breakdown in REQUIREMENT.md §8. One task at a time; each ends demoable and
verified before moving on. Do not start a later task's code inside an earlier task.
