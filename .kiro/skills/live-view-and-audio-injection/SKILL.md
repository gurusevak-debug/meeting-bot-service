---
name: live-view-and-audio-injection
description: How to expose a live view of the bot's screen (x11vnc + websockify + noVNC over websocket) and let the user talk into the meeting from their browser mic (PulseAudio virtual microphone fed by a websocket audio-in endpoint). Use when implementing Tasks 7 and 8, or debugging the viewer page, screen streaming, or mic injection.
---

# Live Screen View & Two-Way Audio

Playbook for Tasks 7 and 8. These features let the user watch any bot's live Google Meet
screen and speak into the meeting through that bot. This is the pragmatic
noVNC + PulseAudio path (not a full custom WebRTC gateway).

## Design principles
- Keep all of this in `bots/live/`, fully isolated from transcript logic.
- Per bot: its own Xvfb display, its own `x11vnc` + `websockify` ports, and its own
  PulseAudio virtual mic. Allocate ports deterministically from the bot (e.g. base + offset)
  and record them on the `Bot.settings` JSON so the API can surface the viewer URL.
- SECURITY: bind everything to `127.0.0.1` and treat it as unauthenticated prototype
  tooling. Document this in code. Do not widen the bind address without adding auth.

## Task 7 — Live screen view (read + optional control)

Pipeline: `Xvfb display (:N)` → `x11vnc` (attaches to that display) → `websockify`
(TCP-VNC → websocket) → `noVNC` static client in `bots/live/static/viewer.html`.

- `bots/live/screen_stream.py`: a small manager that starts/stops `x11vnc` and `websockify`
  as subprocesses tied to the bot session (start on join, stop on leave/exit).
  - `x11vnc -display :N -localhost -nopw -forever -shared -rfbport <vnc_port>`
    (prototype: `-nopw`; note the missing auth explicitly).
  - `websockify --web <novnc_dir> <ws_port> localhost:<vnc_port>`
- Serve `viewer.html` (bundling/pointing at noVNC) via a Django view/route, and expose the
  websocket URL. The user opens the page and sees the live Meet screen.
- Lifecycle: use `subprocess.Popen`, keep handles, terminate cleanly in a finally block.
  Never leak zombie processes.

Tests: mock `subprocess` and assert correct commands/ports on start and proper teardown on
stop. Visual confirmation is manual.

## Task 8 — Talk into the meeting (browser mic → meeting)

Goal: audio captured from the user's browser mic is played into a PulseAudio virtual source
that Chrome uses as its microphone, so meeting participants hear the user.

- Create a virtual mic before launching Chrome:
  `pactl load-module module-null-sink sink_name=vmic` and expose its monitor as a source
  (or `module-virtual-source`). Launch Chrome for that bot with this source as the default
  input device (PulseAudio env / device selection).
- `bots/live/audio_inject.py`: a websocket endpoint that receives audio frames from
  `viewer.html` (Web Audio / MediaRecorder → PCM/opus) and writes them into the virtual
  source (e.g. pipe into `pacat --playback` / `paplay`, or a gstreamer pipeline). Normalize
  to the sample rate/format PulseAudio expects.
- Extend `viewer.html`: request mic permission, capture audio, stream frames over the
  audio-in websocket. Provide a mute/unmute control.

Tests: unit-test the audio-inject wiring with mocked audio device/subprocess (assert frames
are written, format conversion invoked). End-to-end voice is verified manually.

## Prerequisites to install when reaching these tasks
- `x11vnc`, `websockify` + noVNC assets (Task 7).
- PulseAudio + `pactl`/`pacat`/`paplay` (Task 8).
Xvfb is already installed on the host. Verify each tool exists at task start and fail with a
clear message if missing.
