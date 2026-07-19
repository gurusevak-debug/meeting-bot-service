# Task Tracker — Task 10 (very detailed, step by step)

Same structure as before: **What** / **Why** / **Do this** / **You should see**.
Go slowly, tick `[ ]` → `[x]` when a step works.

> Tasks 1–9 are DONE. The bot joins, transcribes, streams its screen, takes your voice, and
> can be started over HTTP.  This is the LAST task: put it all in a Docker image.
> Run everything from the repo root: `/home/auriga/wehaguru/meet-bot`

---

# TASK 10 — Dockerize & deploy (run it anywhere)

## The story (read this once, slowly)

Right now the project runs on *your* machine, which happens to have Chrome, Xvfb, x11vnc,
PulseAudio, etc. To run it on any server (which has none of that, and no monitor), we bundle
**the app + all those tools** into one **Docker image**. A server can then run that image with
one command — no manual setup.

A few ideas:
- **Docker image** = a frozen box containing the OS packages, Chrome, Python, our code — a
  ready-to-run snapshot.
- **Dockerfile** = the recipe that builds the image (a list of install/copy steps).
- **Container** = a running instance of the image.
- **Entrypoint** = a small script that runs first every time the container starts (we use it to
  start PulseAudio and apply DB migrations before launching the web server).

Two things we learned earlier that matter here:
- **No `--headless` Chrome** — Google Meet blocks it. We run real Chrome on **Xvfb** (an
  invisible screen). A server has no monitor, so Xvfb is exactly what we need. Each bot still
  starts its own Xvfb on demand (from Task 5), so the container doesn't need a global one.
- **Each bot is its own process** — the join API already spawns one process per bot; that works
  the same inside the container.

**Ports note:** the live-view and talk websockets use *random free ports* chosen at runtime, so
we can't pre-map them with `-p`. The simplest fix for the prototype is `--network host` (Linux),
which lets the container share the host's network so every port is reachable. (Production would
use fixed ports + a reverse proxy — noted at the end.)

What Task 10 delivers: `docker build` + `docker run`, and the whole service works in a container.

---

## Subtasks

### [x] 10.1 — Check Docker is installed
**Do this:**
```bash
docker --version
```
**You should see:** a version. If "command not found", install Docker Engine
(`https://docs.docker.com/engine/install/`) and make sure your user can run it
(`sudo usermod -aG docker $USER`, then re-login), or prefix commands with `sudo`.

---

### [x] 10.2 — Tell Docker what NOT to copy
**What:** create `.dockerignore` so the build doesn't copy the big/unneeded stuff.

**Why:** copying `venv/` or the local DB into the image is slow and wrong (the image builds its
own environment).

**Do this:** create `.dockerignore` in the repo root with:
```
venv/
**/__pycache__/
*.pyc
**/db.sqlite3
.git/
.kiro/
*.md
/tmp/
```

**You should see:** the file exists.

---

### [x] 10.3 — Write the Dockerfile
**What:** the recipe that installs everything and copies our code.

**Why:** this is the heart of Task 10. Each block has a comment saying what it does.

**Do this:** create `Dockerfile` in the repo root with EXACTLY this:

```dockerfile
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
WORKDIR /app

# 1) System packages: Python, Chrome's runtime libs, the virtual screen (Xvfb),
#    the live-view stack (x11vnc + websockify + noVNC), and audio (PulseAudio).
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip \
    wget ca-certificates gnupg unzip \
    xvfb x11-xkb-utils xfonts-base fonts-liberation libvulkan1 xdg-utils \
    x11vnc novnc websockify \
    pulseaudio pulseaudio-utils \
    libnss3 libgbm1 libasound2 \
    && rm -rf /var/lib/apt/lists/*

# 2) Google Chrome (stable). Selenium Manager will fetch the matching chromedriver at runtime.
RUN wget -q -O /tmp/chrome.deb \
      https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get update && apt-get install -y /tmp/chrome.deb \
    && rm -f /tmp/chrome.deb && rm -rf /var/lib/apt/lists/*

# 3) Python dependencies (copied first so this layer is cached when only code changes).
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt

# 4) The app code and the entrypoint script.
COPY meet_bot /app/meet_bot
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 5) Run as a non-root user (PulseAudio and Chrome behave better; safer too).
RUN useradd -m -u 1000 app && chown -R app:app /app
USER app

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# Default command: the web server (the join API). Override to run a single CLI bot.
CMD ["python3", "/app/meet_bot/manage.py", "runserver", "0.0.0.0:8000"]
```

**You should see:** the file exists (build happens in 10.5).

---

### [x] 10.4 — Write the entrypoint script
**What:** the script that runs first inside the container.

**Why:** before serving requests we must (a) start a PulseAudio server so audio injection
works, and (b) apply database migrations.

**Do this:** create `docker-entrypoint.sh` in the repo root with EXACTLY this:

```bash
#!/usr/bin/env bash
set -e

# 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/pulse-$(id -u)}"
mkdir -p "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"

# 2) Apply database migrations (safe to run every start).
python3 /app/meet_bot/manage.py migrate --noinput

# 3) Run whatever command was given (default: the web server; see CMD in the Dockerfile).
exec "$@"
```

**You should see:** the file exists. (Line endings must be LF, not CRLF — if you edited on
Windows, ensure Unix line endings or the script won't run.)

---

### [x] 10.5 — Build the image
**Do this** (from the repo root):
```bash
docker build -t meet-bot .
```
**You should see:** the build runs through all steps and ends with something like
`naming to docker.io/library/meet-bot`. First build is slow (downloads Ubuntu + Chrome).

---

### [x] 10.6 — Sanity-check inside the container
**What:** confirm Django is healthy inside the image (no meeting needed).

**Do this:**
```bash
docker run --rm meet-bot python3 /app/meet_bot/manage.py check
docker run --rm meet-bot python3 /app/meet_bot/manage.py test bots
```
**You should see:** "System check identified no issues", and the test suite ends with `OK`.
(These override the default CMD, so they just run the check/tests and exit.)

---

### [x] 10.7 — Run the service
**What:** start the web server (join API) in a container.

**Why the flags:**
- `--network host` → the web server AND the random live/talk ports are reachable (Linux).
- `--shm-size=2g` → Chrome crashes with the tiny default shared memory; this fixes it.

**Do this:**
```bash
docker run --rm --network host --shm-size=2g --name meetbot meet-bot
```
**You should see:** `Starting development server at http://0.0.0.0:8000/`. In another terminal:
```bash
curl -s http://127.0.0.1:8000/api/meetings/ | python3 -m json.tool   # -> [] (empty, but works)
```

---

### [x] 10.8 — Live demo: join a real meeting from the container
**Do this:**
1. With the container running (10.7), start a Google Meet and copy its URL.
2. Start a bot via the API:
```bash
curl -s -X POST http://127.0.0.1:8000/api/bots/join/ \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/your-code","name":"Docker Bot","max_seconds":300}' \
  | python3 -m json.tool
```
3. Admit the bot in your meeting. Poll its status and open the returned URLs:
```bash
curl -s http://127.0.0.1:8000/api/bots/<object_id>/ | python3 -m json.tool
# open live_url / talk_url in a browser; read transcript_url
```
4. To see a bot's log inside the container:
```bash
docker exec meetbot sh -c "cat /tmp/meetbot_<object_id>.log"
```

**You should see:** the bot joins from inside the container, records the transcript, and the
live/talk URLs work — the whole thing running in Docker. 🎉

---

## Task 10 completion checklist
- [x] Docker installed.
- [x] `.dockerignore`, `Dockerfile`, `docker-entrypoint.sh` created.
- [x] `docker build -t meet-bot .` succeeds.
- [x] `manage.py check` and `manage.py test bots` pass inside the container.
- [x] `docker run ... meet-bot` serves the API.
- [x] (Live) a bot started via the API joins a real meeting from the container.

When these are checked, Task 10 is DONE — and so is the whole project. 🎉

---

### Production notes (beyond the prototype)
- **Auth**: the API and live/talk endpoints are unauthenticated. Add token auth before exposing.
- **Ports**: `--network host` is a prototype shortcut. In production, pin the live/talk port
  range and publish them, or put a reverse proxy (nginx) in front.
- **Database**: SWITCH from SQLite to **PostgreSQL** for real multi-user load (SQLite is the
  single-writer bottleneck we noted in REQUIREMENT.md §12).
- **Web server**: use **gunicorn** instead of `runserver` for production (`runserver` is
  dev-only). The `Dockerfile` CMD would become a gunicorn command.
- **Scale**: each bot ≈ a full Chrome + Xvfb (hundreds of MB–1 GB RAM). Size the host/container
  limits for the number of concurrent bots.
- **Chromedriver offline**: Selenium Manager downloads the driver at first run (needs internet).
  On an air-gapped server, bake a matching `chromedriver` into the image instead.

### If you get stuck
- Build fails downloading Chrome → check internet/proxy; or pin a specific Chrome `.deb` URL.
- Chrome crashes ("DevToolsActivePort"/"session not created") → make sure you used
  `--shm-size=2g` and that `--no-sandbox` is in the adapter (it is, from Task 5).
- `docker-entrypoint.sh: not found` or `exec format error` → the script has Windows line
  endings; convert to LF.
- API works but live/talk URLs unreachable → you didn't use `--network host` (the random ports
  aren't published otherwise).
- `pulseaudio did not start` warning → audio injection won't work; ensure the container runs as
  the non-root `app` user (the Dockerfile does this).
- Totally stuck? Hand this file to a small model: "Do subtask 10.X exactly as written," or paste
  me the error.
