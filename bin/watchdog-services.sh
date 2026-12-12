#!/bin/bash
# Watchdog for Jarvis self-healing daemon
# Cron recovers a supervisor lost during this boot. Leave the first start
# after a reboot to jarvis-start, which starts the workers before the supervisor.
#
# Cron entry (add with: crontab -e; user crontab expands $HOME — adjust if repo is not ~/jarvis-voice):
#   */5 * * * * $HOME/jarvis-voice/bin/watchdog-services.sh >> $HOME/jarvis-voice/logs/watchdog.log 2>&1

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/services-common.sh
source "$PROJECT_ROOT/bin/services-common.sh" || exit 1
API_URL="http://localhost:8880/api/voice/announce"
TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')

# Background services run in Docker — shared logs/*.pid would false-trigger restarts.
if docker ps \
    --filter 'label=com.docker.compose.service=jarvis-services' \
    --format '{{.ID}}' 2>/dev/null | grep -q .; then
    exit 0
fi

# Skip this tick if the launcher or supervisor is working on the group.
lock_services -n || exit 0
pid=$(read_service_pid self_healing_daemon) || exit 0
if service_process_matches self_healing_daemon "$pid"; then
    exit 0
fi

# Only a lost supervisor from this boot warrants a restart.
boot_time=$(awk '$1 == "btime" {print $2}' /proc/stat)
modified=$(stat -c %Y "$PIDDIR/self_healing_daemon.pid") || exit 1
[[ "$boot_time" =~ ^[0-9]+$ ]] && (( modified >= boot_time )) || exit 0

MODE=$(cat "$PIDDIR/services_mode" 2>/dev/null) || exit 1
[[ "$MODE" == cloud || "$MODE" == local ]] || exit 1
ENV_FILE="$PROJECT_ROOT/config/$MODE.env"
[[ -f "$ENV_FILE" ]] || exit 1
set -a
# shellcheck disable=SC1090
source "$ENV_FILE" 2>/dev/null
set +a
export JARVIS_MODE="$MODE"

venv="${JARVIS_VENV:-$HOME/jarvis-venv}"
if [ -f "$venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$venv/bin/activate" || exit 1
fi

echo "[$TIMESTAMP] self_healing_daemon crashed (stale PID $pid) - restarting..."
launch_service self_healing_daemon || exit 1
new_pid=$(<"$PIDDIR/self_healing_daemon.pid")
echo "[$TIMESTAMP] self_healing_daemon restarted (PID $new_pid) [mode=$MODE]"
exec 9>&-

# Announce via TTS if API is up
curl -s -X POST "$API_URL" \
    -H "Content-Type: application/json" \
    -d '{"message": "Warning: self healing daemon crashed and has been restarted by watchdog."}' \
    --connect-timeout 5 --max-time 10 > /dev/null 2>&1
