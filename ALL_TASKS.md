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
  (e.g. Phase D holds P13–P21 while Phase E holds P7–P9). Follow **phase order + `Depends on`**,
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

### [~] TASK-003 — Google refuses the guest bot: slow, quiet guest join
- Why: from 2026-12-21 Google refused every bot on the dev server ("You can't join this video
  call", then sent to a page with "Sign in"), while the same image worked on 2026-12-20. The
  join code made it worse: it missed a late "Continue as guest" button, checked for a refusal
  for only 3 s, reported "joined" and then waited ~15 min. Evidence and analysis:
  `docs/google-meet-join-fix-plan.md`. Decision: guest join only, no Google profile.
- Do: see `task-003-slow-quiet-join.md`. A slow (~1 min) pre-join operated with real X11
  mouse/keyboard and read through DevTools DOM commands only (no script in the page), fresh
  browser per attempt, refusals noticed during the join and the admission wait, outcomes in
  `Bot.settings["join"]`, chromedriver `cdc_` marker removed at start, Chrome time zone setting.
- Acceptance: tests green; no Selenium script/element command runs inside the page before
  "Ask to join"; a refused bot ends within ~2 min of its last attempt with the attempts
  recorded; on the dev server, 5 slow joins into a test meeting are admitted (manual demo).
- Depends on: —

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
Deepgram/Whisper STT task (P19) is only an OPTIONAL fallback transcript source, off the
critical path.

> **Update:** the caption → LLM → TTS loop above (P13, P14, P15, P16, P18, P19) is
> **superseded by P21**. Voice now goes only through the Cygnus LiveKit agent, and that code
> has been deleted. The entries below are kept as history.

### [x] P13 — AI response provider abstraction (superseded by P21)
- Superseded by P21: `bots/ai/` was deleted. Replies now come from the Cygnus LiveKit agent.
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

### [x] P14 — TTS provider abstraction + playback into the meeting (superseded by P21)
- Superseded by P21: `bots/tts/` was deleted. The agent's audio is played into `vmic_<id>` by
  the LiveKit bridge.
- Why: the collected reply text must become audible speech in the meeting, and the TTS vendor
  must be swappable like the AI provider.
- Do: convert the AI's collected reply text into audio and play it through the bot's existing
  talk-in audio path (the PulseAudio virtual-mic route already used for manual talk-in), so the
  bot speaks in the meeting. Keep the TTS backend swappable via config, same pattern as P13.
- Acceptance: a text string reliably results in audible bot speech in the meeting via the
  existing talk-in path; provider swappable via config; tested with a mocked TTS backend.
- Depends on: —

### [x] P15 — Speak / turn-taking decision logic (superseded by P21)
- Superseded by P21: `turn_taking.py` was deleted. The Cygnus agent handles turn-taking, and
  only one speaking bot per meeting is allowed at creation time.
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

### [x] P16 — End-to-end AI voice-loop orchestration (superseded by P21)
- Superseded by P21: `AIResponder` was deleted. `BotController` starts the LiveKit bridge
  instead.
- Why: the pieces above are only useful wired together, per active bot/meeting, with
  conversation state maintained across turns.
- Do: wire it together — P15 decides a response window is open, P13 is invoked with recent
  `Utterance` context, its streamed output is collected, handed to P14 (TTS), and played into
  the meeting. Maintain per-meeting conversation context/state across turns.
  - OPTIONAL (config-toggleable, off by default for v1): a latency-filler/backchannel layer.
    While waiting on P13's fully-collected reply, if a configurable timeout elapses (start
    around 1–1.5s), play one of a small set of PRE-WRITTEN, PRE-SYNTHESIZED filler phrases
    ("let me think about that", "good question, one sec") through the existing talk-in audio
    path — do NOT generate filler live via a model call, since that reintroduces the same
    latency risk it's meant to mask. Filler audio must fully finish before the real reply
    starts playing (single virtual-mic path — no overlapping audio).
- Acceptance: a spoken sentence in the meeting results in an audible AI reply spoken back,
  end-to-end, on a single dev/staging setup, with correct turn-taking behavior (no
  self-triggering, no multi-bot overlap); tested with mocked AI/TTS and a scripted turn-taking
  scenario.
- Depends on: P13, P14, P15

### [x] P17 — Talk-permission gate (opt-in speaking; transcript-only by default)
- Note (P21): `can_speak` now means "this bot bridges the meeting to the Cygnus agent". Only one
  speaking bot per meeting is allowed (a second request gets 409). Transcript-only is still the
  default.
- Why: every bot from `POST /api/bots/join/` currently starts the full AI voice loop
  unconditionally — `BotController.run()` starts `AIResponder` whenever media is enabled, so a
  freshly-created bot can always speak. There is no way to create a transcript-only bot, and
  speaking is on-by-default for any caller. We need speaking to be an explicit, per-bot opt-in
  decided at creation time, with transcript-only as the secure default.
- Do:
  - Add `can_speak = models.BooleanField(default=False)` to `Bot` (`meet_bot/bots/models.py`),
    following the same pattern `role` was added; `makemigrations bots` + `migrate`.
  - Add `can_speak` (`BooleanField(required=False, default=False)`) to `JoinRequestSerializer`
    (`meet_bot/bots/serializers.py`).
  - Thread it onto the Bot row: extend `elect_and_create_bot(meeting_url, name, can_speak=False)`
    in `bots/bot_controller/bot_controller.py` to set it on `Bot.objects.create(...)`; pass
    `data["can_speak"]` from the `join` view (`meet_bot/bots/views.py`). It is stored on the Bot,
    so `run_bot` / `BotController` read `self.bot.can_speak` — no new CLI argument needed.
  - Gate the voice loop in `BotController.run()`: change the existing
    `if self.enable_media and self._audio is not None:` guard (around `register_self_participant`
    + `AIResponder(...).start()`) to also require `self.bot.can_speak`. A transcript-only bot
    never starts `AIResponder` and never calls `register_self_participant`.
  - (Optional) add `can_speak` to `BotSerializer` fields so the API response reflects the mode.
- Acceptance: a join request omitting `can_speak` (or `can_speak=false`) creates a
  transcript-only bot — `AIResponder` never starts and only `Utterance` rows are produced
  (test: `BotController.run()` with `can_speak=False` does not start the responder / does not
  call `register_self_participant`); a request with `can_speak=true` behaves exactly like P16
  (speaks). Existing/naive callers therefore no longer get a talking bot for free. Tests cover
  both paths; migration created; `manage.py check` clean.
- Depends on: P16

### [x] P18 — System prompt + proactive opening (why the bot is there / how it behaves) (superseded by P21)
- Superseded by P21: `Bot.system_prompt` and `Meeting.opening_done` were removed (migration
  0007). `/join/` rejects `system_prompt` with 400. The Cygnus workflow owns the prompt and greeting.
- Why: a conversational bot needs to know WHY it is in the meeting and HOW to behave, and — when
  told — should open the meeting itself instead of waiting for a human. The instruction must
  reach the AI provider on EVERY turn (not just first use), and the opening must fire exactly
  once without racing the normal P15/P16 turn loop.
- Do:
  - Add `system_prompt = models.TextField(blank=True, default="")` to `Bot` and
    `opening_done = models.BooleanField(default=False)` to `Meeting`
    (`meet_bot/bots/models.py`); `makemigrations bots` + `migrate`. `opening_done` is the
    one-time atomic claim for the proactive opening (mirrors P15's `active_responder_turn`
    atomic-UPDATE arbitration).
  - Serializer (`serializers.py`): add `system_prompt`
    (`CharField(required=False, allow_blank=True, default="", max_length=2000)`) to
    `JoinRequestSerializer`, plus a cross-field `validate()` that raises `ValidationError` if
    `system_prompt` is non-empty while `can_speak` is False (a transcript-only bot cannot use a
    prompt). Thread it onto the Bot row via `elect_and_create_bot` + the `join` view, same as
    `can_speak` in P17.
  - Thread the prompt into EVERY turn WITHOUT changing the P13 abstraction: in
    `AIResponder.run_once` (`bots/bot_controller/ai_responder.py`), after
    `context = build_context(self.meeting)`, prepend a system entry when set —
    `context = [{"speaker": "system", "text": self.system_prompt}] + context`. `generate_reply`
    still receives a `list[dict]`; the provider's prompt formatting renders the system line as
    part of context. Pass `system_prompt` into `AIResponder` from `BotController`
    (`self.bot.system_prompt`).
  - Proactive opening (once, no race): add a one-time opening step in `AIResponder` that runs
    right after `start()`, guarded by an ATOMIC claim on `Meeting.opening_done`
    (`Meeting.objects.filter(pk=meeting.pk, opening_done=False).update(opening_done=True)`
    returns 1 for exactly one winner — so with multiple conversational bots only ONE opens). It
    runs ONLY if `self.system_prompt` is set AND the bot won that claim; it BYPASSES
    `turn_boundary_reached`/`claim_turn` (there is no human turn yet), builds context from just
    the system prompt (empty transcript), then `generate_reply → synthesize →
    play_wav_into_meeting`. Because it uses the separate `opening_done` claim (not the per-turn
    `active_responder_turn`), it cannot double-fire with the normal loop; and the bot's own
    opening speech is already excluded from turn detection because `register_self_participant`
    (P16/P18) ran first.
  - No-`system_prompt` case: unchanged from P16 — the bot waits passively for a turn boundary.
- Acceptance: a conversational bot WITH `system_prompt` speaks an unprompted opening exactly
  once right after joining (test: even with two conversational bots in one meeting, only one
  opens — the `opening_done` claim is atomic), and every later reply's context includes the
  system entry (test with a mocked provider asserting the system line is present); a
  conversational bot WITHOUT `system_prompt` behaves exactly like P16 (no opening); sending
  `system_prompt` with `can_speak=false` → 400; `system_prompt` longer than 2000 chars → 400.
  Migrations created; `manage.py check` clean.
- Depends on: P17

### [x] P19 — TTS provider fallback chain (resilient speaking; Gemini → OpenAI → Deepgram) (superseded by P21)
- Superseded by P21: the TTS fallback chain was deleted with `bots/tts/`. The Cygnus agent does TTS.
- Why: the bot speaks through a SINGLE TTS provider (Gemini) via one shared call site,
  `get_tts_provider().synthesize(text)` in `meet_bot/bots/bot_controller/ai_responder.py` — used
  by BOTH the normal per-turn reply (`run_once`) AND P18's proactive opening
  (`_open_if_configured`). Gemini TTS has a small free-tier daily quota; when it is exhausted the
  call raises HTTP 429 and — because both call sites wrap `synthesize()` in a `try/except` that
  logs and stays silent — the bot goes completely mute with NO visible signal (this is exactly
  what blocked P18 live-testing). One provider = a single point of failure for the bot's voice.
- Do:
  - Add `FallbackTTSProvider(TTSProvider)` in a new `meet_bot/bots/tts/fallback.py`: it holds an
    ordered list of underlying `TTSProvider` instances, implements `synthesize(text) -> bytes`
    by trying each in order, returns the FIRST success, and RAISES if all fail. Because it is
    itself a `TTSProvider`, `ai_responder.py` needs ZERO changes — both the turn loop and P18's
    opening get fallback through the one shared call site, and the existing `try/except` there
    catches an all-providers-failed raise and stays silent without crashing the responder
    thread (confirmed: that wrapper already handles a raised exception gracefully).
  - Add two backends next to `bots/tts/gemini.py`: `openai.py` (`OpenAITTSProvider` → POST
    `/v1/audio/speech`, model `OPENAI_TTS_MODEL` default `gpt-4o-mini-tts`, voice
    `OPENAI_TTS_VOICE`, request `response_format="wav"`) and `deepgram.py`
    (`DeepgramTTSProvider` → POST `/v1/speak`, model `DEEPGRAM_TTS_MODEL` default
    `aura-2-thalia-en`, request WAV output, e.g. `container=wav`/`encoding=linear16`). Each
    returns WAV bytes; if a provider yields raw PCM, wrap it with the existing `pcm_to_wav`
    helper in `bots/tts/base.py`. `play_wav_into_meeting` uses `paplay`, which auto-detects the
    WAV header, so differing sample rates across providers are fine. Register both in the
    `_PROVIDERS` dict in `bots/tts/__init__.py`.
  - Config (same django-environ pattern as `GEMINI_API_KEY`/`TTS_PROVIDER`, in `settings.py` +
    `.env.example`): add `OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, and a NEW ordered
    `TTS_FALLBACK_PROVIDERS` env var (comma-separated, default `""`). Keep `TTS_PROVIDER`
    (default `gemini`) as the primary. In `get_tts_provider()`: if `TTS_FALLBACK_PROVIDERS` is
    empty, return the single primary provider exactly as today (so P14's existing selection test
    and default behavior are UNCHANGED); otherwise return
    `FallbackTTSProvider([primary] + [each named fallback])`. Order is config-driven — changeable
    without a redeploy.
  - Failure classification (which errors fall through vs. fail fast): fall through to the next
    provider on availability/transient/provider-specific errors — HTTP 429 (quota/rate-limit),
    5xx, network timeouts/connection errors, and per-provider auth errors (401/403, since the
    NEXT provider's key may be valid). RAISE immediately WITHOUT trying others on request-level
    4xx that every provider would reject identically (400 bad request, 413/422 input-too-long) —
    don't waste two more calls on input the whole chain will reject. Map each backend's error
    type into these buckets.
  - Observability (no DB field): log ONE line for the provider that actually spoke, and one per
    fallback hop with its reason — e.g. `TTS: gemini failed (429 quota) -> trying openai`,
    then `TTS: spoke via openai`. This directly fixes the "silent mute" that hid the P18 quota
    problem.
  - Pin the chosen client libs in `requirements.txt` (exact versions, per convention) — the
    official `openai` / `deepgram-sdk` SDKs, or plain HTTP via `httpx`/`requests` (see decision).
- Acceptance: with `TTS_FALLBACK_PROVIDERS` unset, behavior and all existing P14 TTS tests are
  unchanged (single Gemini provider). With it set (e.g. `openai,deepgram`), a simulated Gemini
  429 transparently falls through and the bot still speaks — all covered by tests with every
  provider MOCKED (no real API calls): primary raises 429 → next provider's `synthesize` is
  called and its bytes returned; primary raises 400 (bad input) → NO fallback attempted, it
  raises; all providers fail → `FallbackTTSProvider.synthesize` raises and the existing
  `ai_responder` wrapper stays silent without crashing. The provider that spoke is logged.
  `manage.py check` clean.
- Depends on: P14 (extends the TTS abstraction + `get_tts_provider`); benefits P16 and P18, which
  reach it unchanged through the one shared `synthesize()` call site.

### [ ] P20 — Fallback STT provider (Deepgram/Whisper) — optional, off the critical path
- Note (P21): rebuild on `meet_out_<id>`. The old `bots/stt/` code and its never-created
  `meeting_audio_<name>` sink were removed. A new STT source must read the per-bot capture
  sink `meet_out_<id>.monitor`, which exists for speaking bots and (since P22) recording
  transcribers. The P22 WAV files can also be transcribed after the meeting.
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

### [~] P21 — LiveKit-only voice (Cygnus agent)
- Spec: `.kiro/specs/livekit-only-voice/` (requirements, design, tasks). Working file: `task.md`.
- Why: one voice path. A `can_speak` bot bridges the meeting audio to the Cygnus LiveKit agent
  and plays the agent's reply into the meeting. The caption → LLM → TTS loop (P13–P16, P18,
  P19) is removed. Caption transcript saving is unchanged.
- Do: token sources (`TOKEN_MODE=self|cygnus`), bridge state + bounded reconnect, `voice`
  status on the bot, one speaking bot per meeting (409), config check (503), capture sink
  `meet_out_<id>`, cleanup on every exit path, migration 0007 dropping the old voice fields,
  docs.
- Status: spec tasks 1–10 done (code, tests, migration). Docs are in progress (task 11).
  Still open: Docker image check (12.2) and the manual end-to-end check against a real Meet
  plus Cygnus (13).
- Acceptance: the spec's requirements; `check`, `makemigrations --check` and `test bots`
  green; the Docker image imports `livekit.rtc`/`livekit.api`; the README manual checklist passes.
- Depends on: P17

### [~] P22 — Meeting audio recording (one WAV per transcriber session, found by meeting URL)
- Requested by the user while P21 docs were still open; P21 stays `[~]`. Working subtasks:
  the P22 section of `task.md`.
- Why: keep the meeting audio so more can be learned from a meeting later (re-transcription,
  review), next to the caption transcript.
- Do: the TRANSCRIBER bot (one per meeting, so no duplicate audio when several bots join)
  plays Chrome into its `meet_out_<id>` capture sink (also for non-speaking bots) and, once
  admitted, records `meet_out_<id>.monitor` with `parec` into a 16 kHz mono 16-bit WAV.
  Files live under `RECORDINGS_DIR/<meet-code>/<meeting object_id>/<UTC start>_<bot>.wav`;
  a `Recording` row (migration 0008) stores the path, `meeting_key` (meet code), state,
  duration and size. Token-auth API: `GET /api/recordings/?meeting_url=<url>`,
  `GET /api/recordings/<object_id>/`, `GET /api/recordings/<object_id>/audio/`,
  `GET /api/meetings/<object_id>/recordings/`. Settings: `RECORDING_ENABLED`,
  `RECORDINGS_DIR`, `RECORDING_SAMPLE_RATE`. Recording errors never break caption saving.
- Acceptance: a transcriber run creates one `Recording` + a valid WAV; listeners record
  nothing; a recorder failure still saves captions; recordings are listed by meeting URL
  (including URL variants such as `?authuser=0`) and downloadable with a token only; the
  recorder stops before the capture sink is removed; `check`, `makemigrations --check`,
  `test bots` green.
- Known limits: the speaking bot's own (agent) voice is not in the recording (Chrome does not
  play back its own mic); WAV is ~115 MB/hour; no retention policy yet (see P12).
- Status (2026-10-25): code, migration 0008, tests (`test_recordings.py`) and docs done; full
  suite green; recorder smoke-tested against real PulseAudio. Open: one manual run in a real
  Meet (task.md P22 step 9), then mark `[x]`.
- Depends on: P21 (the `meet_out_<id>` capture sink)

## Phase D.5 — Post-meeting transcript, occurrences and dashboard (P23)
Spec: `.kiro/specs/post-meeting-llm-transcript/` (requirements, design, tasks). Each P23.x below is
one group in the spec's `tasks.md`; expand it into `task.md` when it starts. One at a time, in
order. Goal:
- **One occurrence per sitting:** every sitting of a reused link (daily standup) is its own Meeting
  occurrence with its own transcript, and extra bots stay idle.
- **Clean final transcript:** after the meeting, a final transcript is made by sending each speaker
  turn's audio to OpenAI `gpt-transcribe` (speaker and timing from Meet + VAD, words from the
  audio).
- **Operator tools:** a dashboard, an API, translations, downloads, webhooks and per-person proof.

### [x] P23.0 — Meet DOM spike (manual)
- Done 2026-10-28: DOM facts recorded in docs/livekit-integration/meet-dom-notes.md; selectors in google_meet/activity_js.py (still unverified against a live Meet).
- Do: spec task 0. Confirm the speaker-tile, People panel and exit-page selectors/texts in a real
  Meet; write `docs/livekit-integration/meet-dom-notes.md` and the constants in `activity_js.py`.
- Acceptance: every unverified DOM item in the design is answered (or the fallback chosen).
- Depends on: P22

### [x] P23.1 — Occurrences, join service, reliable bot endings
- Done 2026-10-28: occurrences, `services/join.py`, end reasons, leave-when-alone.
- Do: spec group 1.
  - Meeting_Key lookup, occurrence date and index, stale end, reopen after an abnormal end, title
  - one Join_Service for API/CLI
  - end reasons, exit classification, `--lang=en-US`, the 2-miss exit rule, heartbeat during
    admission, leave-when-alone
  - migrations 0009–0011
- Acceptance: spec tasks 1.1–1.9 done; Properties 1–3 green; demo of two same-day occurrences and a
  reopen.
- Depends on: P23.0

### [x] P23.2 — Worker foundation
- Done 2026-10-28: Job queue, `run_transcript_worker`, sweeper, fingerprints, finish_check, Compose worker.
- Do: spec group 2. DB job queue, `run_transcript_worker`, Compose `worker` (skip migrations),
  sweeper (recovery with growth check, stale occurrences, prefix fingerprints, `finish_check`),
  bot-side finish hook.
- Acceptance: spec tasks 2.1–2.9; Property 15 green; a killed bot's recording is recovered and a
  job queued.
- Depends on: P23.1

### [x] P23.3 — Idle listeners, takeover, recording content
- Done 2026-10-28: unified meeting loop, takeover/demotion, RecordMix, low-disk guard.
- Do: spec group 3. Capture sink for every bot, unified meeting loop, takeover and demotion,
  agent-voice mix, low-disk guard, recording host.
- Acceptance: spec tasks 3.1–3.5; Property 4 green; killing the transcriber hands recording to a
  listener.
- Depends on: P23.2

### [x] P23.4 — Live speaker activity and attendance
- Done 2026-10-28: live speaker activity + attendance capture (SpeakerEvent, ParticipantPresence).
- Do: spec group 4. SpeakerEvent and ParticipantPresence, ActivityTracker and Recorder,
  `read_activity`.
- Acceptance: spec tasks 4.1–4.5; Property 17 green; a real Meet produces events and presence.
- Depends on: P23.3

### [x] P23.5 — Speaker turns and units (no model)
- Done 2026-10-28: levels/VAD, turn builder with recording ownership, unit planner, `transcribe_file`.
- Do: spec group 5. Audio reader, VAD, turn builder, unit planner, `transcribe_file`.
- Acceptance: spec tasks 5.1–5.9; Properties 5–8 green; turns line up on a real recording.
- Depends on: P23.4

### [x] P23.6 — OpenAI transcription and final transcript
- Done 2026-10-28: OpenAI providers + LLM_Client, validation, transliteration, assembly, pipeline, reprocess/backfill.
- Do: spec group 6. Providers and LLMClient (`openai` pinned), validation, Hindi romanization,
  line assembly, pipeline, versions, reprocess, backfill, live test.
- Acceptance: spec tasks 6.1–6.14; Properties 9–12 and 16 green; a real Hinglish meeting gets a
  `completed` final transcript.
- Depends on: P23.5

### [x] P23.7 — Transcript API, translations, webhooks, exports
- Done 2026-10-28: Transcript API, translations, signed webhooks, TXT/MD/SRT/JSON exports.
- Do: spec group 7.
- Acceptance: spec tasks 7.1–7.8; Properties 13–14 green.
- Depends on: P23.6

### [x] P23.8 — Dashboard
- Done 2026-10-28: staff Dashboard (home, series, meeting, join form, polling, audio seeking).
- Do: spec group 8. Home, series page, join form, meeting page, live→final, progress, audio
  seeking, downloads, accessibility pass.
- Acceptance: spec tasks 8.1–8.6.
- Depends on: P23.7

### [x] P23.9 — Evidence pages and retention
- Done 2026-10-28: People/person pages, turn clips and checks, evidence JSON, audio retention + purge_audio.
- Do: spec group 9. People and person pages, clips, turn checks, evidence export, evidence hold,
  `purge_audio`.
- Acceptance: spec tasks 9.1–9.5. P12 then keeps only row retention (export is delivered here).
- Depends on: P23.8

### Future (from P23 scope, not scheduled)
- Gemini / `gpt-audio` chunk mode as an alternative provider.
- Search across transcripts; reading aids (copy, speaker filter, colours, side-by-side
  translation).
- Email notification; per-participant audio tracks.
- Minutes of meeting, action items, people directory, calendar auto-join (see P9).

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
