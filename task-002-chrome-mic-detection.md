# Task 002: Fix Chrome/Selenium not detecting the container's virtual microphone

**STATUS: fix identified, implemented, and verified live. This file is now a record of
what was done — Steps 1-3 already happened.** If you're reading this to reproduce or
understand the fix, Step 4 (end-to-end Meet UI check) is the only step you still need
to run yourself.

## What changed since the first version of this file

The first attempt (a Chrome policy file, `AudioCaptureAllowed: true`) was applied and
did **not** fix the problem — `pactl list source-outputs short` was still empty after
that fix, meaning Chrome still never opened a capture stream. That approach has been
fully reverted (see "What was tried and reverted" below). This document now describes
the REAL, confirmed cause and fix, found by directly inspecting Chrome's own device
list via the Chrome DevTools Protocol during a live bot session.

## Assumptions (stated up front)

1. The OS-level PulseAudio/ALSA setup from the previous round (Task 001) is untouched
   and still correct — `Dockerfile`'s `ENV XDG_RUNTIME_DIR`/`PULSE_SERVER`,
   `docker-entrypoint.sh`'s `pulseaudio --daemonize=yes`, and `/etc/asound.conf` are
   all unchanged by this task.
2. **This task's fix touches only two Python files**: `meet_bot/bots/live/audio_inject.py`
   and `meet_bot/bots/bot_controller/bot_controller.py`. It does NOT touch
   `Dockerfile`, `docker-compose.yml`, or `google_meet_adapter.py`. No
   `privileged: true`, no host device mappings, no Chrome policy files — none of
   those were needed for the real cause.
3. This has ALREADY been applied to the repo and verified against a real, freshly
   rebuilt container and a real bot launched through the normal `/api/bots/join/`
   API — not a manually-patched running container. See "Live verification evidence"
   below.

---

## Confirmed root cause (found via direct evidence, not guessed)

**Chromium on Linux deliberately refuses to list or open PulseAudio sources whose
name ends in `.monitor` as microphones.** This is intentional, documented upstream
Chromium behavior, not a bug in this project's setup or in PulseAudio:
- Chromium bug tracker: https://bugs.chromium.org/p/chromium/issues/detail?id=931749
  ("DOMException: could not start audio source when trying to access audioinput")
- The commit that introduced the filter:
  https://chromium.googlesource.com/chromium/src/+/4519c32f528e079f25cb2afc594ecf625f943782

Our virtual mic (`AudioInjector.create_mic()`, from Task 001 / the original P8
feature) creates a `module-null-sink`, whose ONLY source is automatically named
`<sink_name>.monitor` — exactly the pattern Chromium filters out. So:
- PulseAudio itself was always completely healthy (confirmed: `pactl info` connects,
  `aplay -L` lists `pulse`, the sink and its monitor both exist and are correctly
  named per-bot).
- Chrome DOES successfully connect to PulseAudio (confirmed via `pactl list clients`:
  a client literally named `"Google Chrome input"` was connected).
- But Chrome's OWN `navigator.mediaDevices.enumerateDevices()` returned `[]` for
  audio inputs, and `getUserMedia({audio:true})` failed with
  `NotFoundError: Requested device not found` — NOT because no device existed, but
  because Chrome intentionally excludes anything named `*.monitor` from that list.

**Both hypotheses from the original bug report were checked directly and disproven**
(env inheritance was fine; the auto-accept flag was already present) — see the first
version of this investigation for that evidence, still valid. **The first attempted
fix (`AudioCaptureAllowed: true` Chrome policy) was also disproven** — it changed
nothing (`pactl list source-outputs short` stayed empty after applying it), because
the problem was never about a permission POLICY; Chrome never even offered the device
as an option to grant permission for.

## The fix: `module-remap-source`

PulseAudio's `module-remap-source` clones an existing source into a NEW source with a
different name. By cloning our sink's `.monitor` into a source named `<sink>_mic`
(no `.monitor` suffix), Chrome's filter no longer excludes it, and Chrome enumerates
and opens it normally — while the audio flowing through it is identical (it's the
same underlying audio, just exposed under a second, Chrome-visible name).

### Live verification evidence (gathered BEFORE writing the code fix)

Using the Chrome DevTools Protocol against a real, running bot's actual Chrome
process (found via its `DevToolsActivePort` file), evaluating JS directly in the
Google Meet page:

- **Before the fix:** `navigator.mediaDevices.enumerateDevices()` → audioinput list
  was `[]`. `getUserMedia({audio:true})` → `NotFoundError: Requested device not
  found`. `pactl list source-outputs short` → empty.
- **After manually loading `module-remap-source` on the running container (no Chrome
  restart)**: `enumerateDevices()` → `[{"label":"Default","deviceId":"default"},
  {"label":"Virtual_Microphone","deviceId":"..."}]`. `getUserMedia({audio:true})` →
  `SUCCESS: Default`. `pactl list source-outputs short` → showed an active stream.

This proved the fix BEFORE any code was changed. The code changes below simply make
this happen automatically for every bot, instead of it being a manual `pactl` step.

---

## Step 1 — `AudioInjector.create_mic()` also creates a Chrome-visible mic source

**File:** `meet_bot/bots/live/audio_inject.py`

**What changed:** after creating the null-sink (unchanged), `create_mic()` now ALSO
loads `module-remap-source`, cloning the sink's `.monitor` into a new source named
`<sink_name>_mic` (stored as `self.mic_source`). `stop()` now unloads both modules
(remap-source first, then the null-sink).

**Why:** this is the actual fix — see "Confirmed root cause" above. Without this,
Chrome never has a non-monitor-named source to pick, no matter what else is
configured.

**Already applied.** Current relevant code:
```python
    def __init__(self, sink_name: str, ws_port: int, host: str = "127.0.0.1",
                 rate: int = 16000, channels: int = 1) -> None:
        self.sink_name = sink_name                 # our virtual mic (a null sink)
        self.monitor = f"{sink_name}.monitor"      # the sink's raw monitor (Chrome won't use this)
        self.mic_source = f"{sink_name}_mic"       # non-monitor clone -- THIS is what Chrome uses
        ...
        self._module_id: str | None = None         # null-sink module id (to unload later)
        self._remap_module_id: str | None = None   # remap-source module id (to unload later)
        ...

    def create_mic(self) -> None:
        _require("pactl")
        result = subprocess.run(
            ["pactl", "load-module", "module-null-sink",
             f"sink_name={self.sink_name}",
             f"sink_properties=device.description={self.sink_name}"],
            capture_output=True, text=True, check=True,
        )
        self._module_id = result.stdout.strip()
        logger.info("Virtual mic created: %s (module %s)", self.sink_name, self._module_id)

        # Clone the monitor into a non-monitor-named source so Chrome will list/open it.
        remap_result = subprocess.run(
            ["pactl", "load-module", "module-remap-source",
             f"master={self.monitor}",
             f"source_name={self.mic_source}",
             "source_properties=device.description=Virtual_Microphone"],
            capture_output=True, text=True, check=True,
        )
        self._remap_module_id = remap_result.stdout.strip()
        logger.info("Chrome-visible mic source ready: %s (module %s)",
                    self.mic_source, self._remap_module_id)
```
`stop()` unloads `self._remap_module_id` before `self._module_id`.

**How to verify this is applied:**
```bash
grep -n "mic_source\|module-remap-source" meet_bot/bots/live/audio_inject.py
```
Should show the lines above.

---

## Step 2 — `BotController` points Chrome's `PULSE_SOURCE` at the new mic source

**File:** `meet_bot/bots/bot_controller/bot_controller.py`

**What changed:** `_start_virtual_mic()` now sets
`os.environ["PULSE_SOURCE"] = self._audio.mic_source` (the new non-monitor source),
instead of `self._audio.monitor` (the old `.monitor` name).

**Why:** for consistency with the fix in Step 1 — Chrome (and any other tool reading
`PULSE_SOURCE`) should be pointed at the source that's actually usable, not the
monitor Chrome refuses to use.

**Already applied.** Current relevant code:
```python
            os.environ["PULSE_SOURCE"] = self._audio.mic_source
            logger.info("Virtual mic ready: %s", self._audio.mic_source)
```

**How to verify this is applied:**
```bash
grep -n "PULSE_SOURCE" meet_bot/bots/bot_controller/bot_controller.py
```
Should show `os.environ["PULSE_SOURCE"] = self._audio.mic_source`.

---

## Step 3 — Tests updated and passing

**File:** `meet_bot/bots/test_audio_inject.py`

Two new tests were added (`test_create_mic_also_loads_remap_source_for_chrome`,
`test_stop_unloads_remap_module_and_null_sink_module`) and the existing
`test_create_mic_loads_null_sink` was adjusted to check the FIRST `subprocess.run`
call specifically (since `create_mic()` now makes two calls, not one).

**Already applied and passing.** Verify yourself:
```bash
cd ~/wehaguru/meet-bot
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py test bots
```
**Expected:** `System check identified no issues` and `OK` with all tests (71 total)
passing.

---

## Step 4 — Full end-to-end verification (already done once — repeat to confirm on your machine)

**Do this:**
```bash
cd ~/wehaguru/meet-bot
docker compose up -d --build app       # rebuild with the fix baked in
```
Wait for `docker compose ps app` to show `Up`, then start a real bot:
```bash
curl -X POST https://localhost/api/bots/join/ -k \
  -H "Authorization: Token YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/your-code","name":"Mic Test Bot","max_seconds":300}' \
  | python3 -m json.tool
```
Wait ~20 seconds for Chrome to fully launch, then check (NO manual `pactl` setup
needed this time — the fix does it automatically):
```bash
docker compose exec app pactl list sources short
docker compose exec app pactl list source-outputs short
```

**How to verify this worked:**
- `pactl list sources short` must show TWO sources for your bot: one ending in
  `.monitor` (from the null-sink) and one ending in `_mic` (the new remap, driven by
  `module-remap-source.c`) — both already confirmed present on a real rebuilt
  container in this investigation.
- `pactl list source-outputs short` must show an ACTIVE stream (any non-empty output,
  e.g. a line like `0	1	-	module-remap-source.c	s16le 2ch 44100Hz`) — this line was
  EMPTY before the fix and is now populated automatically, with no manual
  intervention, confirmed on a freshly rebuilt image.

Then, in the actual Google Meet UI (open the bot's `session_url` to watch its live
screen): the "Microphone not found" warning should no longer appear. Most convincing
check — open the bot's `talk_url` / the session page's "Start talking" button, speak
into YOUR OWN microphone, and confirm a real participant hears you.

**If Meet still shows "no microphone" despite `source-outputs` showing an active
stream:** that would mean audio reaches Chrome's WebRTC layer but something further
downstream (e.g. Meet's own device picker UI, or audio format/rate mismatch) is the
new, separate blocker — capture a fresh screenshot and `pactl` output and treat it as
a new investigation, don't guess.

---

## What was tried and reverted (for the record)

An earlier version of this task proposed adding a Chrome managed-policy file
(`/etc/opt/chrome/policies/managed/audio_capture.json` with `AudioCaptureAllowed:
true`) via the `Dockerfile`. This was applied, rebuilt, and tested — **it did not
fix the problem** (`pactl list source-outputs short` remained empty after applying
it and launching a real bot). It has been fully reverted: the `Dockerfile` has no
Chrome policy file in it. The real cause (Chromium's `.monitor` source filter) was
found afterward via direct DevTools Protocol inspection of Chrome's own device list,
described above.

## Rollback (if this fix needs to be undone)

```bash
git diff meet_bot/bots/live/audio_inject.py meet_bot/bots/bot_controller/bot_controller.py meet_bot/bots/test_audio_inject.py
git checkout -- meet_bot/bots/live/audio_inject.py meet_bot/bots/bot_controller/bot_controller.py meet_bot/bots/test_audio_inject.py
docker compose up -d --build app
```

## Known, separate, pre-existing gap noticed during this investigation (not fixed here)

The per-bot log file (`/tmp/meetbot_<object_id>.log`) only captures raw subprocess
stdout (Xlib/websockify text) — Python `logging` calls from `bot_controller.py` /
`audio_inject.py` (e.g. "Virtual mic created: ...") do NOT appear in it, because
`settings.py` has no `LOGGING` configuration wiring the `bots` logger to a handler
that writes there. This predates this task and is not something this fix changed or
introduced. Worth a future, separate task if per-bot logs need to include app-level
log lines, not just subprocess output.
