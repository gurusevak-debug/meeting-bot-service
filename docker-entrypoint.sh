#!/usr/bin/env bash
set -e

# # 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
# #
# # XDG_RUNTIME_DIR and PULSE_SERVER are set to FIXED paths (not left to autodiscovery)
# # because the bot itself, and Chrome inside it, run in SEPARATE processes started later
# # (see bots/views.py's spawn_bot_process) — they must be able to find this exact
# # PulseAudio daemon, not guess at one.
# export XDG_RUNTIME_DIR="/tmp/pulse-runtime"
# export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/native"
# mkdir -p "$XDG_RUNTIME_DIR"
# pulseaudio --daemonize=yes --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"

# 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
# XDG_RUNTIME_DIR / PULSE_SERVER are set image-wide via Dockerfile ENV, so every
# process — entrypoint, bot processes spawned later, and `docker compose exec`
# sessions — sees the same values without depending on shell export.
mkdir -p "$XDG_RUNTIME_DIR"
# --exit-idle-time=-1: never stop when no client is connected (bots start much later).
# --disallow-exit=yes: a client cannot ask the daemon to quit.
# A dead daemon costs the bot its mic, its capture sink, its recording and - because
# Chrome's media stack wedges without PulseAudio - its admission to the meeting, so the
# start is verified here and the bots re-check it themselves (bots/livekit_bridge/pulse.py).
pulseaudio --daemonize=yes --exit-idle-time=-1 --disallow-exit=yes >/dev/null 2>&1 || true
if pactl info >/dev/null 2>&1; then
  echo "PulseAudio is running at ${PULSE_SERVER}"
else
  echo "warning: PulseAudio did not start; bots will try to start it themselves"
fi

# SKIP_COLLECTSTATIC / SKIP_MIGRATIONS=1|true skip those steps. The transcript worker sets
# both: only the app container migrates, so two containers never race on `migrate`; the
# worker waits for the migrations itself (exit code 3 after a timeout, Compose restarts it).
is_true() {
  case "${1:-}" in
    1|true|TRUE|True|yes|YES) return 0 ;;
    *) return 1 ;;
  esac
}

# Gather CSS/JS from Django admin, DRF, and our own apps into STATIC_ROOT so WhiteNoise
# can serve them (Daphne itself doesn't serve static files, unlike manage.py runserver).
if is_true "${SKIP_COLLECTSTATIC:-}"; then
  echo "SKIP_COLLECTSTATIC set: skipping collectstatic"
else
  # The manifest backend needs the files gathered first, so collect them with the plain
  # backend and only then let the app use hashed names (STATIC_MANIFEST).
  STATIC_MANIFEST=false python3 /app/meet_bot/manage.py collectstatic --noinput
  export STATIC_MANIFEST="${STATIC_MANIFEST:-true}"
fi

# 2) Apply database migrations (safe to run every start).
if is_true "${SKIP_MIGRATIONS:-}"; then
  echo "SKIP_MIGRATIONS set: skipping migrate"
else
  python3 /app/meet_bot/manage.py migrate --noinput
fi

# 3) Run whatever command was given (default: the web server; see CMD in the Dockerfile).
exec "$@"
