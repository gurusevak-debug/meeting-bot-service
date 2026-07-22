# Task: Fix "no microphone found" for the Selenium bot inside Docker

## Assumptions (stated up front — confirm before proceeding)

1. **PulseAudio is the audio backend** (already true in this repo — `pulseaudio` and
   `pulseaudio-utils` are already installed in the `Dockerfile`, and `AudioInjector`
   already creates a virtual mic with `pactl load-module module-null-sink`). This task
   does **not** switch backends; it fixes why Chrome can't see the sink that already
   gets created.
2. Root cause (verified by reading the real files, not guessed): Chrome uses ALSA to
   enumerate audio devices, but this container never installs `libasound2-plugins`
   (the package that lets ALSA talk to PulseAudio) and never points ALSA at PulseAudio
   via config. Chrome's ALSA layer sees **zero devices**, so it reports "no microphone
   found" regardless of whether PulseAudio itself is running or has a sink loaded.
   A second contributing factor: PulseAudio is started once by `docker-entrypoint.sh`
   (the main process), but Chrome runs later in a **separate detached process**
   (spawned by `bots/views.py`'s `spawn_bot_process`, per bot). Without a fixed,
   predictable Pulse socket path, a second process can fail to find the first
   process's Pulse daemon. Pinning `XDG_RUNTIME_DIR`/`PULSE_SERVER` makes this
   reliable.
3. **No host audio device or `privileged: true` is needed.** The mic is a pure
   software "null sink" (a fake device that exists only in memory) — it has no
   dependency on host hardware, so no device mapping or extra container privileges
   are required. This task does not add `privileged: true` anywhere.
4. This task changes **only**: `Dockerfile`, `docker-entrypoint.sh`. It does **not**
   change `docker-compose.yml` (no new permissions/devices are needed — see #3), and
   it does **not** touch any Python/Selenium code (`google_meet_adapter.py`,
   `audio_inject.py`, `bot_controller.py` are already correct and stay untouched).

---

## Step 1 — Add the missing ALSA-to-PulseAudio bridge package

**What:** Install `libasound2-plugins`, the package that lets ALSA (which Chrome uses
to list audio devices) forward to PulseAudio.

**Why:** Without this package, Chrome's audio device list is always empty, no matter
how PulseAudio is configured. This is the primary cause of "no microphone found."

**Do this:** open `Dockerfile`. Find this block:
```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip \
    wget ca-certificates gnupg unzip \
    xvfb x11-xkb-utils xfonts-base fonts-liberation libvulkan1 xdg-utils \
    x11vnc novnc websockify \
    pulseaudio pulseaudio-utils \
    libnss3 libgbm1 libasound2 \
    && rm -rf /var/lib/apt/lists/*
```
Replace it with (only one line added: `libasound2-plugins`):
```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip \
    wget ca-certificates gnupg unzip \
    xvfb x11-xkb-utils xfonts-base fonts-liberation libvulkan1 xdg-utils \
    x11vnc novnc websockify \
    pulseaudio pulseaudio-utils libasound2-plugins \
    libnss3 libgbm1 libasound2 \
    && rm -rf /var/lib/apt/lists/*
```

**How to verify this worked:** you can't verify this in isolation yet — it's checked
together with Step 2 in the "How to verify" line below Step 2. (Installing the package
alone does nothing until ALSA is told to use it, which is Step 2.)

---

## Step 2 — Tell ALSA to use PulseAudio by default

**What:** Add a system-wide ALSA config file inside the image that routes ALSA's
default device to PulseAudio.

**Why:** `libasound2-plugins` (Step 1) provides the *capability* to bridge to
PulseAudio, but ALSA still needs to be told to actually use it as the default
device. Without this file, ALSA keeps looking for real hardware (which doesn't exist
in the container) and still reports no devices.

**Do this:** open `Dockerfile`. Find this block (it comes right after the Chrome
install step):
```dockerfile
# 3) Python dependencies (copied first so this layer is cached when only code changes).
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt
```
Add a NEW block immediately BEFORE it (so the file numbering below shifts by one, but
you don't need to renumber anything — just add this new block above the one shown):
```dockerfile
# 2.5) Point ALSA at PulseAudio system-wide, so Chrome's ALSA device list includes
#      our PulseAudio virtual microphone instead of finding zero devices.
RUN printf 'pcm.!default {\n  type pulse\n}\nctl.!default {\n  type pulse\n}\n' \
      > /etc/asound.conf

# 3) Python dependencies (copied first so this layer is cached when only code changes).
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt
```

**How to verify this worked:** after Step 4's rebuild, run:
```bash
docker compose run --rm app cat /etc/asound.conf
```
You should see:
```
pcm.!default {
  type pulse
}
ctl.!default {
  type pulse
}
```

---

## Step 3 — Give PulseAudio a fixed, predictable address

**What:** Pin `XDG_RUNTIME_DIR` and `PULSE_SERVER` to a fixed path/value, and export
them so every later process (Chrome, `pactl`, `pacat` — all started by different,
separate Python processes) reliably finds the SAME PulseAudio daemon.

**Why:** `docker-entrypoint.sh` already sets `XDG_RUNTIME_DIR` — but only inside its
own shell. The bot itself runs in a **separate, detached process** started later (see
`bots/views.py`, `spawn_bot_process`), and Chrome runs in a process spawned by that.
Without `PULSE_SERVER` pointing at an explicit, fixed socket path, a later process can
fail to auto-discover the same PulseAudio daemon the entrypoint started — this is the
second half of "Chrome finds no microphone," and it's intermittent/environment-
dependent, which matches "works on host, fails in Docker."

**Do this:** open `docker-entrypoint.sh`. Find this block:
```bash
# 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/pulse-$(id -u)}"
mkdir -p "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"
```
Replace it with:
```bash
# 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
#
# XDG_RUNTIME_DIR and PULSE_SERVER are set to FIXED paths (not left to autodiscovery)
# because the bot itself, and Chrome inside it, run in SEPARATE processes started later
# (see bots/views.py's spawn_bot_process) — they must be able to find this exact
# PulseAudio daemon, not guess at one.
export XDG_RUNTIME_DIR="/tmp/pulse-runtime"
export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/native"
mkdir -p "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"
```

**How to verify this worked:** after Step 4's rebuild, run:
```bash
docker compose exec app sh -c 'echo $PULSE_SERVER; pactl info | head -5'
```
You should see `unix:/tmp/pulse-runtime/native` printed, followed by `pactl info`
output that includes a line starting with `Server String:` and no connection error.

---

## Step 4 — Rebuild the image so Steps 1–3 take effect

**What:** Rebuild the `app` image (it bakes in Dockerfile changes) and restart the
stack.

**Why:** Docker Compose's `app` service builds from the `Dockerfile` at image-build
time — editing `Dockerfile`/`docker-entrypoint.sh` has no effect until you rebuild.

**Do this:**
```bash
cd ~/wehaguru/meet-bot
docker compose up -d --build app
```

**How to verify this worked:**
```bash
docker compose ps app
```
`app` should show `Up`. If it shows `Restarting` or exits immediately, run
`docker compose logs app` and check for a Python traceback or a PulseAudio startup
error before continuing.

---

## Step 5 — Confirm PulseAudio and the ALSA bridge both work, BEFORE testing with a real bot

**What:** Manually load a test null-sink and confirm ALSA can see it, without
involving Selenium/Chrome yet. This isolates "is the audio plumbing fixed" from
"does the bot logic work" (the bot logic is already confirmed working, so we're only
re-checking the container's audio layer here).

**Do this:**
```bash
docker compose exec app pactl load-module module-null-sink sink_name=test_mic
docker compose exec app pactl list short sinks
docker compose exec app sh -c "aplay -L | grep -A2 '^pulse'"
```

**How to verify this worked:**
- The second command's output must include a line containing `test_mic`.
- The third command's output must include a block starting with `pulse` (confirms
  ALSA now lists PulseAudio as a usable device, which is exactly what Chrome needs to
  see). Example of what you should see:
  ```
  pulse
      PulseAudio Sound Server
  ```
- Clean up the test sink so it doesn't linger:
  ```bash
  docker compose exec app pactl unload-module module-null-sink
  ```

**If this step fails:** stop here — do not proceed to Step 6. Paste the output of
all three commands; the fix needs to be revisited before testing with a real bot.

---

## Step 6 — Full end-to-end verification with a real bot

**What:** Start an actual bot through the normal API, exactly as before, and confirm
Chrome/Meet now detects a microphone.

**Do this:**
```bash
curl -X POST https://localhost/api/bots/join/ \
  -k \
  -H "Authorization: Token YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/your-code","name":"Audio Test Bot","max_seconds":300}' \
  | python3 -m json.tool
```
Wait for the bot to join (poll `GET /api/bots/<object_id>/` until `"state"` is
`"joined"`), then check its per-bot log for the microphone creation line:
```bash
docker compose exec app sh -c 'cat /tmp/meetbot_<object_id>.log' | grep -i "virtual mic"
```

**How to verify this worked (log check):** you should see a line like:
```
Virtual mic created: mic_bot_xxx (module 42)
```
with NO error/traceback immediately after it.

**How to verify this worked (in the Meet UI itself):**
1. Open the bot's `session_url` (from the join response) in your browser to watch its
   live screen.
2. In Meet's own UI (visible through the live view), click the microphone/settings
   icon the bot would use, or check Meet's participant panel — the bot should show as
   **unmuted and not displaying a "no microphone" warning banner**. Previously this
   is exactly where Meet reported no device found; now it should show an active
   (even if silent) audio input.
3. Optional, most convincing test: open the bot's `talk_url` (or use the session
   page's "Start talking" button — this already existed and is unrelated to this
   fix), speak into your OWN microphone, and confirm other real participants in the
   meeting hear you. This proves audio successfully flows: your mic → the bot's
   container → the virtual mic → Chrome → Google Meet.

**If Meet still reports no microphone after all of the above:** re-run Step 5's
commands again (inside the now-running bot's container context is the same image, so
results should match) and capture `docker compose logs app` from the moment the bot
joined — paste both before making further changes.

---

## Rollback (if something breaks)

All changes are confined to `Dockerfile` and `docker-entrypoint.sh`. To roll back:
```bash
git diff Dockerfile docker-entrypoint.sh   # review exactly what changed
git checkout -- Dockerfile docker-entrypoint.sh
docker compose up -d --build app
```
