#!/usr/bin/env bash
# Local "Meet agent" stack: start what is missing, then send meet-bot into a meeting.
#
#   scripts/meet_agent.sh up            start anything that is not running (idempotent)
#   scripts/meet_agent.sh status        show what is running
#   scripts/meet_agent.sh join <url> [max_seconds]
#                                       run `up`, then send "Guru Bot" (can_speak) into <url>
#
# Order matters: the voice agent asks the CA Core Backend (:8000) for every answer, so
# a bot whose backend is down joins fine but stays silent.
set -uo pipefail

BACKEND_DIR=/home/auriga/WorkingArea/cygnus/ca-core-backend-new
MEETBOT_DIR=/home/auriga/working_area/meet-bot
LK_VENV=/home/auriga/lk-worker-venv
LOG_DIR=/home/auriga/.cache/meet-agent/logs
CONTAINERS=(postgres_vector meet-bot-db-1 temporal temporal-ui local_redis)
ATTENDEE_CONTAINERS=(attendee-attendee-worker-local-1 attendee-attendee-app-local-1)
mkdir -p "$LOG_DIR"

listening() { ss -ltn | grep -q ":$1 "; }
wait_port() {  # port seconds
  for _ in $(seq 1 "$2"); do listening "$1" && return 0; sleep 1; done; return 1
}
worker_running() { pgrep -f "voice_assistant/live_kit_agent.py" >/dev/null; }

up() {
  # 1) Containers (databases, Temporal, Redis).
  for c in "${CONTAINERS[@]}"; do
    if docker ps -a --format '{{.Names}}' | grep -qx "$c" &&
       ! docker ps --format '{{.Names}}' | grep -qx "$c"; then
      echo "starting container $c"; docker start "$c" >/dev/null
    fi
  done
  # Attendee's own bot must not join our test meetings.
  for c in "${ATTENDEE_CONTAINERS[@]}"; do
    if docker ps --format '{{.Names}}' | grep -qx "$c"; then
      echo "stopping Attendee container $c"; docker stop "$c" >/dev/null
    fi
  done
  wait_port 5432 30 || echo "WARN: Postgres (:5432) not listening"
  wait_port 5440 30 || echo "WARN: meet-bot DB (:5440) not listening"

  # 2) CA Core Backend :8000 (first: the voice agent depends on it).
  if ! listening 8000; then
    echo "starting CA Core Backend on :8000 (takes about a minute)"
    (cd "$BACKEND_DIR" && nohup venv/bin/python manage.py runserver 0.0.0.0:8000 \
       > "$LOG_DIR/backend.log" 2>&1 &)
    wait_port 8000 150 || { echo "ERROR: backend did not start, see $LOG_DIR/backend.log"; return 1; }
  fi

  # 3) meet-bot :8002.
  if ! listening 8002; then
    echo "starting meet-bot on :8002"
    (cd "$MEETBOT_DIR/meet_bot" && nohup ../venv/bin/python manage.py runserver 0.0.0.0:8002 \
       > "$LOG_DIR/meetbot.log" 2>&1 &)
    wait_port 8002 60 || { echo "ERROR: meet-bot did not start, see $LOG_DIR/meetbot.log"; return 1; }
  fi

  # 4) LiveKit voice worker.
  if ! worker_running; then
    echo "starting LiveKit voice worker"
    (cd "$BACKEND_DIR" && PYTHONPATH="$BACKEND_DIR" nohup "$LK_VENV/bin/python" \
       chat/demo/voice_assistant/live_kit_agent.py dev > "$LOG_DIR/lk_worker.log" 2>&1 &)
    for _ in $(seq 1 60); do
      grep -q "registered worker" "$LOG_DIR/lk_worker.log" 2>/dev/null && break; sleep 1
    done
    grep -q "registered worker" "$LOG_DIR/lk_worker.log" ||
      { echo "ERROR: voice worker did not register, see $LOG_DIR/lk_worker.log"; return 1; }
  fi
  # 5) Temporal workers: calendar sync (every 15 min) schedules a bot for each Meet
  #    in the connected Google Calendar; the scheduler worker launches it at start time.
  for w in temporal_calendar_sync temporal_meetbot_scheduler; do
    if ! pgrep -f "manage.py $w" >/dev/null; then
      echo "starting Temporal worker $w"
      (cd "$BACKEND_DIR" && nohup venv/bin/python manage.py "$w" > "$LOG_DIR/$w.log" 2>&1 &)
    fi
  done
  # 6) Cygnus Alpha frontend (Forge) on :5173, pointed at the backend on :8000.
  if ! listening 5173; then
    echo "starting Cygnus Alpha frontend (Forge) on :5173"
    (cd /home/auriga/WorkingArea/cygnus/cygnusalpha-frontend/apps/Forge &&
       nohup pnpm dev > "$LOG_DIR/frontend_forge.log" 2>&1 &)
    wait_port 5173 60 || echo "WARN: frontend did not start, see $LOG_DIR/frontend_forge.log"
  fi
  status
}

status() {
  for c in "${CONTAINERS[@]}"; do
    printf '%-22s %s\n' "$c" "$(docker ps --filter "name=^${c}$" --format '{{.Status}}' | head -1)"
  done
  printf '%-22s %s\n' "backend :8000" "$(listening 8000 && curl -s -o /dev/null -w 'up (HTTP %{http_code})' http://127.0.0.1:8000/ || echo DOWN)"
  printf '%-22s %s\n' "meet-bot :8002" "$(listening 8002 && echo up || echo DOWN)"
  printf '%-22s %s\n' "voice worker" "$(worker_running && echo up || echo DOWN)"
  printf '%-22s %s\n' "frontend :5173" "$(listening 5173 && echo up || echo DOWN)"
  for w in temporal_calendar_sync temporal_meetbot_scheduler; do
    printf '%-22s %s\n' "$w" "$(pgrep -f "manage.py $w" >/dev/null && echo up || echo DOWN)"
  done
}

join() {
  local url="${1:?usage: meet_agent.sh join <meet-url> [max_seconds]}" max="${2:-600}"
  up || return 1
  local token
  token=$(grep '^MEET_BOT_TOKEN=' "$BACKEND_DIR/.env" | cut -d= -f2)
  # A bot left "active" by a killed server would be returned instead of a new one.
  (cd "$MEETBOT_DIR/meet_bot" && ../venv/bin/python manage.py shell -c "
from bots.models import Bot
import subprocess
for b in Bot.objects.filter(state__in=['ready','joining','joined','in_meeting']):
    if subprocess.run(['pgrep','-f','vmic_'+b.object_id],capture_output=True).returncode:
        b.state='ended'; b.save(update_fields=['state']); print('closed stale bot', b.object_id)
" 2>/dev/null | grep -v '^$')
  local resp bot
  resp=$(curl -s -X POST http://127.0.0.1:8002/api/bots/join/ \
    -H "Authorization: Token $token" -H "Content-Type: application/json" \
    -d "{\"meeting_url\": \"$url\", \"name\": \"Guru Bot\", \"can_speak\": true, \"max_seconds\": $max}")
  bot=$(echo "$resp" | grep -o 'bot_[A-Za-z0-9]*' | head -1)
  [ -n "$bot" ] || { echo "ERROR: join failed: $resp"; return 1; }
  echo "launched $bot; log /tmp/meetbot_$bot.log"
  for _ in $(seq 1 90); do
    sleep 2
    grep -qE "was admitted|waiting to be admitted|still refuses" "/tmp/meetbot_$bot.log" 2>/dev/null && break
  done
  grep -E "refused|reloading|Clicked|Typed|camera off|admitted|waiting to be admitted|agent joined" \
    "/tmp/meetbot_$bot.log" | sed -E 's/^[0-9-]+ //' | cut -c1-150
}

case "${1:-status}" in
  up) up ;;
  status) status ;;
  join) shift; join "$@" ;;
  *) echo "usage: $0 {up|status|join <meet-url> [max_seconds]}"; exit 2 ;;
esac
