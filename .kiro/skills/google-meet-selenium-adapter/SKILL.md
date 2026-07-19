---
name: google-meet-selenium-adapter
description: How to build the Selenium + Chrome + Xvfb Google Meet bot that joins as a guest, auto-enables closed captions with a retry window, and streams caption DOM events over a local websocket. Distilled from the reference attendee project. Use when implementing Task 5 (web bot adapter, Google Meet UI methods, JS caption payload) or debugging join/caption issues.
---

# Google Meet Selenium Adapter

Playbook for Task 5. Reference (READ-ONLY):
`/home/auriga/side_projects/attendee/attendee/bots/`
Study, then port a **trimmed** version into `bots/google_meet/`.

## Key reference files to study
- `web_bot_adapter/web_bot_adapter.py` — Selenium/Chrome lifecycle + local websocket server
  that receives messages from the injected JS. Port a slim base class `WebBotAdapter`.
- `google_meet_bot_adapter/google_meet_bot_adapter.py` — Meet-specific subclass; guest join
  uses Chrome `--guest`, `get_websocket_port()`, chromedriver payload wiring.
- `google_meet_bot_adapter/google_meet_ui_methods.py` — DOM navigation:
  `click_captions_button` (see below), join-now buttons, waiting-room/blocked handling.
- `google_meet_bot_adapter/google_meet_chromedriver_payload.js` — large JS injected into the
  page that scrapes caption nodes and posts them to the websocket. Trim to caption capture
  + participant identification only; drop video/audio-frame streaming.

## What to KEEP (Google Meet + captions)
- Xvfb virtual display via `pyvirtualdisplay` (Xvfb already installed on the host).
- Chrome launch with a fake/real media stack sufficient to join; `--guest` for anonymous join.
- Navigate to the meeting URL, enter the bot display name, click "Join now".
- Local websocket server (reference uses port 8765) receiving caption + participant events
  from the injected JS. Forward caption payloads to the closed-caption manager via a callback.
- The CC auto-enable retry loop (critical to the user's requirement):
  - Poll for `button[aria-label="Turn on captions"]`, click it.
  - Confirm success by waiting for `button[aria-label="Turn off captions"]`.
  - Retry over a window because the CC button can appear seconds after join (and can
    disappear/reappear). Re-handle "join now" / "others may see..." popups between attempts.
- Participant identification: map each caption's `deviceId` to a participant (name), so
  utterances are attributed to a speaker.

## What to DROP (out of scope)
- Zoom/Teams adapters, RTMP, video/audio recording, GStreamer, per-participant audio streaming,
  external transcription providers, chat, webhooks, k8s/pod logic, billing, screenshots-to-S3.
- Any login/Okta flow — we only do anonymous guest join.

## Caption payload shape (from the JS → websocket)
Each caption message carries at least: `captionId`, `deviceId`, `text`, `isFinal`, plus a
participant lookup. The manager keys entries by `f"{deviceId}:{captionId}"` and only persists
final captions. Preserve this contract when trimming the JS.

## Adapter interface (target design)
```python
class GoogleMeetBotAdapter:
    def __init__(self, *, meeting_url, display_name, upsert_caption_callback,
                 get_participant_callback, on_meeting_end_callback): ...
    def join(self): ...                 # start Xvfb+Chrome, navigate, join now
    def enable_closed_captions(self): ...# retry loop; raise if never enabled
    def run(self): ...                   # serve websocket, pump caption events
    def leave(self): ...                 # close driver cleanly
```
Keep all Selenium/DOM specifics inside this module. The `BotController` only sees the
callbacks and lifecycle methods.

## Robustness / anti-flakiness
- Every DOM interaction: explicit `WebDriverWait` with a bounded timeout; log the step name
  on failure and capture a screenshot to `/tmp` for debugging (do not upload anywhere).
- Treat all injected-JS/websocket input as untrusted; validate keys before use.
- Detect meeting end / removed-from-meeting and trigger `on_meeting_end_callback` so the
  controller can flush captions and set final state.

## Testing
- Unit-test UI helper logic with a **mocked** Selenium `driver` (assert selectors, retry
  counts, exception mapping). No real browser in the default test run.
- Put any real-meeting smoke test behind an env flag (e.g. `RUN_LIVE_MEET_TESTS=1`).
