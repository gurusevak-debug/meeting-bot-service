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
pulseaudio --daemonize=yes --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"

# Gather CSS/JS from Django admin, DRF, and our own apps into STATIC_ROOT so WhiteNoise
# can serve them (Daphne itself doesn't serve static files, unlike manage.py runserver).
python3 /app/meet_bot/manage.py collectstatic --noinput

# 2) Apply database migrations (safe to run every start).
python3 /app/meet_bot/manage.py migrate --noinput

# 3) Run whatever command was given (default: the web server; see CMD in the Dockerfile).
exec "$@"
