#!/usr/bin/env bash
set -e

# 1) Start a PulseAudio server (for Task 8 audio injection). Runs as the non-root user.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/pulse-$(id -u)}"
mkdir -p "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1 >/dev/null 2>&1 || echo "warning: PulseAudio did not start"

# Gather CSS/JS from Django admin, DRF, and our own apps into STATIC_ROOT so WhiteNoise
# can serve them (Daphne itself doesn't serve static files, unlike manage.py runserver).
python3 /app/meet_bot/manage.py collectstatic --noinput

# 2) Apply database migrations (safe to run every start).
python3 /app/meet_bot/manage.py migrate --noinput

# 3) Run whatever command was given (default: the web server; see CMD in the Dockerfile).
exec "$@"
