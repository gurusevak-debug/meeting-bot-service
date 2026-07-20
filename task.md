# Task Tracker — P2: PostgreSQL via Docker Compose

From `ALL_TASKS.md` → Phase A → **P2**. Same structure as always:
**What** / **Why** / **Do this** / **You should see**. Tick `[ ]` → `[x]` as you go.

**Timeline column:** each subtask lists an expected time range (e.g. "2 min – 5 min"). It's a
rough guide, not a race — use it to notice if you're speeding up over time, or if one kind of
step (writing code vs. running commands vs. debugging) is taking you longer than expected.

> P1 (env config) is DONE — `settings.py` already reads `DATABASE_URL` if it's set, and falls
> back to SQLite if not. P2 makes `DATABASE_URL` point at a real PostgreSQL container.
> Run everything from the repo root: `/home/auriga/wehaguru/meet-bot`

---

# P2 — PostgreSQL via Docker Compose

## The story (read this once, slowly)

**Timeline: 2 min – 4 min (reading)**

SQLite is a single file — great for one process, bad once several bots + the API write at the
same time (we saw `database is locked` symptoms earlier and patched it with WAL). Production
needs **PostgreSQL**: a real database server that handles many connections and writers safely.

We don't want to force PostgreSQL onto your laptop directly — we run it **in a Docker
container**, and use **Docker Compose** to describe "the app + the database" as one system you
start with one command. Because of the P1 work, switching databases is just: **set
`DATABASE_URL`** — zero code changes.

New words:
- **Docker Compose** = a YAML file listing the containers ("services") your app needs, and how
  they connect. `docker compose up` starts all of them together.
- **Service** = one container definition inside `docker-compose.yml` (e.g. `db`, `app`).
- **Volume** = a place Docker stores data *outside* the container, so your database survives
  even if you rebuild/restart the container.
- **`DATABASE_URL`** = one string describing how to reach a database:
  `postgres://<user>:<password>@<host>:<port>/<database_name>`.

What P2 delivers: `docker compose up` starts Postgres + the app, migrations run against
Postgres, and your existing tests pass unchanged (they still use SQLite by default — Django
uses a throwaway test DB either way, so this is safe).

---

## Subtasks

### [x] P2.1 — Add the PostgreSQL Python driver
**Timeline: 2 min – 3 min**

**Why:** Django needs a driver library to actually talk to PostgreSQL. `psycopg` is the
standard one. (`django-environ`, already installed in P1, already knows how to parse
`DATABASE_URL` into Django's `DATABASES` format via `env.db()` — no new parsing library needed.)

**Do this:** add this line to `requirements.txt`:
```
psycopg[binary]==3.2.3
```
Then install it:
```bash
venv/bin/pip install -r requirements.txt
```
**You should see:** `Successfully installed psycopg-3.2.3 ...` (or "already satisfied").

---

### [x] P2.2 — Write `docker-compose.yml`
**Timeline: 5 min – 10 min**

**Why:** this file describes the two services (database + app) and how they talk to each other.

**Do this:** create `docker-compose.yml` in the repo root with EXACTLY this:

```yaml
services:
  db:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_DB: meetbot
      POSTGRES_USER: meetbot
      POSTGRES_PASSWORD: meetbot   # dev-only password; override via .env in real deployments
    volumes:
      - postgres_data:/var/lib/postgresql/data   # keeps data across restarts
    ports:
      - "5432:5432"        # lets you connect from your host machine too, if useful
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U meetbot"]
      interval: 5s
      timeout: 5s
      retries: 10

  app:
    build: .
    depends_on:
      db:
        condition: service_healthy   # wait for Postgres to be ready, not just "started"
    env_file:
      - .env
    environment:
      # Inside Compose's network, the database's hostname is its SERVICE NAME ("db"),
      # not localhost. This overrides whatever DATABASE_URL is in your .env file.
      DATABASE_URL: postgres://meetbot:meetbot@db:5432/meetbot
    ports:
      - "8000:8000"
    network_mode: "${APP_NETWORK_MODE:-bridge}"   # Task 10 used host networking; see note below

volumes:
  postgres_data:
```

**Note on `network_mode`:** Task 10 used `--network host` so bots' random live/talk ports were
reachable. Compose's default (`bridge`) is safer/more normal but ports must be published
explicitly. For this task we only care about the **database connection**, so the default is
fine; we're not fixing live/talk networking here (that's P6).

**You should see:** the file exists.

---

### [x] P2.3 — Point `.env` at the Compose database (for running the app OUTSIDE Compose)
**Timeline: 2 min – 3 min**

**Why:** you'll often run Django directly on your machine (`venv/bin/python manage.py ...`)
while Postgres runs in Docker. From your machine, Postgres is reachable at `localhost:5432`
(because of the `ports:` mapping in P2.2) — not at `db` (that hostname only works *inside*
Compose's network).

**Do this:** open your local `.env` (not `.env.example`) and add:
```
DATABASE_URL=postgres://meetbot:meetbot@localhost:5432/meetbot
```
Also add the same line (commented differently) to `.env.example` so it's documented — open
`.env.example` and update the database section to:
```
# ---- Database ----
# Leave DATABASE_URL unset to use local SQLite (default).
# PostgreSQL (Task P2) — via `docker compose up db`, reachable at localhost:5432 from your
# machine, or at db:5432 from inside another Compose service:
# DATABASE_URL=postgres://meetbot:meetbot@localhost:5432/meetbot
```
**You should see:** both files updated. (`.env` is git-ignored, so only you have it; `.env.example` documents the option for everyone.)

---

### [x] P2.4 — Start just the database and migrate against it
**Timeline: 3 min – 6 min**

**Why:** prove Postgres works BEFORE wiring the whole app into Compose — smaller step, easier
to debug if something's wrong.

**Do this:**
```bash
docker compose up -d db
# wait a few seconds for the healthcheck, then:
docker compose ps
venv/bin/python meet_bot/manage.py migrate
```
**You should see:** `docker compose ps` shows `db` as `healthy`; `migrate` applies all
migrations (same list as before, just against Postgres this time — e.g.
"Applying bots.0002_bot_last_heartbeat... OK").

---

### [X] P2.5 — Verify the app is really using Postgres
**Timeline: 2 min – 4 min**

**Do this:**
```bash
venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(settings.DATABASES['default']['ENGINE'])"
```
**You should see:** `django.db.backends.postgresql` (not `sqlite3`). If you still see sqlite3,
your `.env` wasn't updated correctly in P2.3, or you're editing `.env.example` by mistake.

---

### [x] P2.6 — Run the test suite (still safe, still fast)
**Timeline: 2 min – 3 min**

**Why:** Django tests always use a **throwaway test database**, separate from your real one —
regardless of engine. So this proves nothing broke, without risking real data.

**Do this:**
```bash
venv/bin/python meet_bot/manage.py test bots
```
**You should see:** all tests pass, same as before (Django will create/destroy a temporary
Postgres test database automatically).

---

### [x] P2.7 — Build and run the WHOLE stack with Compose (app + db together)
**Timeline: 5 min – 10 min**

**Why:** this is the real production shape — one command starts everything.

**Do this:**
```bash
docker compose up --build
```
**You should see:** Postgres starts, then the app container starts, runs migrations (via
`docker-entrypoint.sh` from Task 10), and serves on port 8000. In another terminal:
```bash
curl -s http://127.0.0.1:8000/api/meetings/ | python3 -m json.tool
```
should return `[]` (empty list, but a real response from the containerized app talking to the
containerized database). Stop everything with `Ctrl+C`, then `docker compose down` (add
`-v` only if you intentionally want to delete the database volume/data).

---

### [x] P2.8 — Migrate your existing SQLite data (optional, only if you have data you care about)
**Timeline: 5 min – 15 min (skip if you have no data worth keeping)**

**Why:** switching databases starts Postgres EMPTY. If your local SQLite has bots/transcripts
you want to keep, move them over; otherwise skip this subtask entirely.

**Do this (Django's built-in dump/load approach):**
```bash
# 1) With DATABASE_URL still pointing at SQLite (temporarily comment it out of .env, or
#    unset it), dump your data:
venv/bin/python meet_bot/manage.py dumpdata bots --output=/tmp/bots_backup.json

# 2) Point .env back at Postgres (P2.3), then load it in:
venv/bin/python meet_bot/manage.py loaddata /tmp/bots_backup.json
```
**You should see:** `Installed N object(s) from 1 fixture(s)`. Spot-check with the admin site
or `manage.py shell`.

---

## P2 completion checklist
- [x] `psycopg` added and installed.
- [x] `docker-compose.yml` created (`db` + `app` services, a named volume for Postgres data).
- [x] `.env` and `.env.example` document `DATABASE_URL` for Postgres.
- [x] Migrations applied against Postgres directly (P2.4) AND via full Compose (P2.7).
- [x] `manage.py test bots` passes against Postgres.
- [x] (Optional) existing SQLite data migrated over.

When these are checked, **mark P2 `[x]` in `ALL_TASKS.md`** (one-line note + date) and stop.
Next up: **P3 — README.md** (can be done any time; only depends on P1, which is done) or
continue Phase C planning.

---

### If you get stuck
- `password authentication failed` → check the user/password match in BOTH
  `docker-compose.yml` and your `.env`'s `DATABASE_URL`.
- `could not translate host name "db"` when running OUTSIDE Compose → expected; use
  `localhost` in your local `.env` (P2.3), `db` is only valid *inside* Compose's network.
- `connection refused` on `localhost:5432` → the `db` container isn't up yet or the `ports:`
  mapping is missing; run `docker compose ps` and `docker compose logs db`.
- Tests hang or fail creating the test DB → confirm the `meetbot` Postgres user has permission
  to create databases (the default Compose Postgres user does, by default).
- Totally stuck? Hand this file to a small model: "Do subtask P2.X exactly as written," or
  paste me the error.
