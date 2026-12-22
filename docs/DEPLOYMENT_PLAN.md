# meet-bot: dev deployment plan

meet-bot joins a Google Meet as a guest with a real Chrome running on a virtual screen. If the bot may speak, it bridges the meeting's audio to the Cygnus voice agent over LiveKit. It saves live captions and, optionally, a post-meeting transcript.

It runs on **its own server**, separate from ca-core-backend. The backend's plan is in ca-core-backend's `docs/meet-agent-deployment-plan.md`.

Deploying meet-bot is simple: push the code, pull it on the server, then `docker compose up -d --build`. The app container applies migrations on start.

Status: plan only. Nothing here has been deployed yet.

---

## 1. Before pushing

- [ ] **Secrets.** `.env.bak.1793273756` (real keys) was removed from the unpushed commit, which is now `6e29165`, and `.env.bak*` is in `.gitignore`. Before every push, run `git show --stat HEAD` and confirm that no `.env*` file except `.env.example` is in it.
- [ ] **Review the untracked files before committing them.**
  - `postman/`: check it holds no real tokens or keys.
  - `meet_bot/bots/management/commands/meetbot_login.py`: signed-in mode. It is not used, because anonymous guest join is the default. Commit it or delete it.
- [ ] **Commit the work on `feat/livekit-bridge`.** Suggested commits:
  1. Human-like guest join. It moves the mouse and types like a person on the bot's own virtual screen (`google_meet/human_input.py`). It reloads the page when Google refuses it and retries the whole join. The camera is turned off before joining. Adds `python-xlib` to `requirements.txt` and `MEETBOT_UI_MODE` to `.env.example`.
  2. Only the first bot in a meeting speaks. Later bots join as silent listeners and are never refused (`services/join.py`).
  3. The first bot **admitted** transcribes. Adds `Bot.admitted_at` (migration `0018_bot_admitted_at`). A bot still waiting in the lobby no longer keeps the transcriber role.
  4. Waiting room and captions (2026-12-20). Meet's waiting room already shows "Leave call", so the bot now treats "Please wait until a meeting host brings you into the call" as not admitted. Captions retry every 30 s if they do not come on, and the captions-dialog button is matched after Meet's icon text (`google_meet_adapter.py`, `bot_controller.py`).
  5. Caption speaker names (2026-12-20). A caption row without a name belongs to the named row above it, Meet's "You" becomes the bot's own name, and a finished caption still on screen no longer counts as new speech (`google_meet_adapter.py`, `activity_tracker.py`).
  6. `scripts/meet_agent.sh`, a local start-everything helper. It is for laptops only and is not used on the server.
- [ ] **Run the tests.** All 1,146 should pass:
  ```bash
  cd meet_bot && ../venv/bin/python manage.py test bots
  ```
- [ ] **Decide where the code lives.** `origin` is currently a personal GitHub repo (`gurusevak-debug/meeting-bot-service`). Decide whether dev deploys from it or from a company repo, and give the server read access (a deploy key).
- [x] **Tested in real meetings on a laptop (2026-12-20).** Two bots in one meeting: the first spoke and transcribed, the second joined as a silent listener and was not refused. Waiting-room detection, captions and speaker names worked, and the post-meeting transcript was produced.
- [ ] **Not yet tried in a real meeting:** keep the first bot in the lobby and admit the second. The second must transcribe straight away; when the first is admitted later, it must only listen.
- Known transcript limit: where the bot's reply and a person overlap, some lines are still credited to the wrong speaker or appear twice, because Meet's captions arrive a second or two after the audio.

## 2. Server

- **Machine:** Linux x86-64 with Docker Engine and the Compose plugin. Each live bot runs its own Chrome, virtual screen and PulseAudio streams. A rough estimate, not yet measured: about **1 CPU and 1–1.5 GB of RAM per simultaneous bot**, plus about 1 GB for the app, database and worker. Measure it with one bot on dev and size the server from that.
- **Network:**
  - Inbound 443 (and 80, which only redirects to HTTPS) for the API.
  - Outbound internet for Google Meet, LiveKit Cloud (including UDP for WebRTC), and Selenium Manager's chromedriver download.
- **Google may refuse bots from server IP ranges** more often than from office networks. Test a join on dev early (section 6) before relying on it.
- **TLS:** put the certificate and key in `proxy/certs/` and point `proxy/dynamic.yml` at them. Traefik serves HTTPS on 443 and redirects port 80 to it.

## 3. Containers (`docker-compose.yml`)

| Service | What it does | Notes |
|---|---|---|
| `db` | Postgres 16 | Data in the `postgres_data` volume. The user and password are `meetbot`/`meetbot` in the compose file. **Change them for dev** in `db.environment` and in the `DATABASE_URL` lines of `app` and `worker`, which override `.env`. Remove the `5440` port mapping, or firewall it. |
| `app` | Daphne on port 8000: the API, dashboard and WebSockets. It starts PulseAudio and spawns one process per bot | Runs `migrate` and `collectstatic` on start. Meeting audio goes to the `recordings_data` volume. |
| `worker` | Post-meeting transcript worker (`run_transcript_worker`) | Never migrates. It waits for the app's migrations. Can be scaled with `--scale worker=N`. |
| `proxy` | Traefik v3.6: TLS and routing to `app` | Needs `/var/run/docker.sock` (read-only). |

If Chrome crashes under load, add `shm_size: "1gb"` to `app`.

## 4. `.env` on the server

Copy `.env.example` to `.env` and fill it in. Take the values from the secret store, never from a laptop `.env`.

**Django:**
- `DEBUG=False`
- `SECRET_KEY`: new and random.
- `ALLOWED_HOSTS`: the meet-bot hostname.
- `CSRF_TRUSTED_ORIGINS`: `https://<meet-bot hostname>`.

**Voice (LiveKit):**
- `TOKEN_MODE=self`
- `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`: **the same LiveKit project as the backend's voice worker.**
- `VOICE_INTEGRATION_ID`: **the same dev id the backend uses.**
- Keep the defaults for `LIVEKIT_EXCLUDED_TRACKS` and `LIVEKIT_PLAYBACK_LATENCY_MS`.

**Join behaviour (the slow, quiet guest join, TASK-003):**
- `MEETBOT_UI_MODE=humanized` (the default) and `MEETBOT_JOIN_PACE=slow` (the default).
- `MEETBOT_CHROME_TIMEZONE=Asia/Kolkata`: Chrome's time zone matches the server's Mumbai IP. Only Chrome gets it; logs stay in UTC.
- `MEETBOT_PATCH_CHROMEDRIVER=true` (the default): the bot removes ChromeDriver's automation marker before Chrome starts. It writes a patched copy of the driver to `/home/app/.cache/meetbot` inside the container. No image change is needed, and every new driver version is patched automatically.
- **Leave empty:** `MEETBOT_CHROME_PROFILE_DIR` (guest only, no Google login) and `CHROMEDRIVER_PATH`. On a laptop `CHROMEDRIVER_PATH` points to a local file that does not exist in the container. Empty means Selenium Manager fetches the matching driver, and the bot patches it.
- **Backend:** set `MEETBOT_JOIN_LEAD_SECONDS=60` in the backend, so the bot is sent about a minute before the start. The slow join takes about 35–45 s to ask, so the request arrives just before the start time. Don't send it more than a few minutes early: after about 10 minutes on one screen, Meet asks "Are you still there?" and sends the guest home.

**Optional:**
- `MEETBOT_JOIN_ATTEMPTS` (default 3) and `MEETBOT_JOIN_RETRY_PAUSE_SECONDS` (default 45). Each retry runs in a fresh browser. `MEETBOT_BLOCKED_RELOADS` is gone.
- `LEAVE_WHEN_ALONE_SECONDS`, `LEAVE_WHEN_ALONE_INITIAL_SECONDS` and `TRANSCRIBER_TAKEOVER_SECONDS` (default 60).
- `DISPLAY_TIME_ZONE`, for example `Asia/Kolkata`.

**Transcripts:**
- Live captions are always saved.
- For the post-meeting transcript, set `TRANSCRIPT_ENABLED=true` and `TRANSCRIPT_LLM_API_KEY` to **a company OpenAI key with credits**. It must not be a personal key, and it must not be the backend's key.
- Without such a key, set `TRANSCRIPT_ENABLED=false`, so the worker does not keep failing on jobs.

**Webhooks:** set `WEBHOOK_SIGNING_SECRET` and `WEBHOOK_ALLOWED_HOSTS` only if a caller passes a `callback_url`. The backend does not today.

**Recordings:** `RECORDING_ENABLED`, `AUDIO_RETENTION_DAYS` and `RECORDING_MIN_FREE_MB`. Size the `recordings_data` volume to match.

## 5. Deploy steps (first time)

```bash
git clone <repo> meet-bot && cd meet-bot && git checkout feat/livekit-bridge
cp .env.example .env            # fill it in (section 4)
# put the TLS certificate in proxy/certs/ and check proxy/dynamic.yml
docker compose up -d --build    # app migrates (including 0018_bot_admitted_at) on start
docker compose logs -f app      # wait for "PulseAudio is running" and Daphne listening
```

Create the account the backend calls meet-bot with, and its token:

```bash
docker compose exec app python3 /app/meet_bot/manage.py createsuperuser   # or a plain service user
docker compose exec app python3 /app/meet_bot/manage.py drf_create_token <username>
```

Give that token to the backend as `MEET_BOT_TOKEN`, together with `MEET_BOT_SERVICE_JOIN_API=https://<meet-bot hostname>/api/bots/join/`. This must be a **new** token: the old one was exposed in a pushed backend commit.

**Later deploys:** `git pull && docker compose up -d --build`.

## 6. Checks after deploy

- [ ] `docker compose ps`: `db`, `app`, `worker` and `proxy` are all up.
- [ ] `https://<meet-bot hostname>/dashboard/` shows the dashboard login page with a valid certificate. Log in with the staff user.
- [ ] The API needs the token. Without it you get 401. With it, a join returns 201:
  ```bash
  curl -s -X POST https://<host>/api/bots/join/ \
    -H "Authorization: Token <token>" -H "Content-Type: application/json" \
    -d '{"meeting_url":"https://meet.google.com/<test>","name":"Guru Bot","can_speak":true,"max_seconds":600}'
  ```
- [ ] **Join from the server's IP.** Create a test Meet, send a bot, and check that:
  - it asks to join within about 40 seconds
  - it can be admitted
  - its camera is off
  - with the backend's voice worker running, it answers when spoken to
  - If Google shows "You can't join this video call" on every attempt, the server's IP range is being refused. Stop and decide how to handle that before going further.
- [ ] Captions are saved for the meeting (dashboard → meeting). The bot leaves at `max_seconds`, or when it is left alone.

## 7. Rollback

- **Code:** `git checkout <previous commit> && docker compose up -d --build`.
- **Database:** migration `0018_bot_admitted_at` only adds a nullable column, so older code runs with it in place.
- **Stop meet-bot:** `docker compose down`. The backend's join calls then fail, and no bot joins.
