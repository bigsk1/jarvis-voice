#!/usr/bin/env bash
# Native Linux lifecycle shared by the launchers and the cron watchdog.
# The supervisor starts last, after its siblings have current PID files.
SERVICE_SCRIPTS=(
    services/follow_up_daemon.py
    services/reminder_scheduler.py
    services/scheduled_task_runner.py
    services/ntfy_notifications.py
    services/self_healing_daemon.py
)
PIDDIR="$PROJECT_ROOT/logs"

lock_services() {
    mkdir -p "$PIDDIR" || return 1
    exec 9>>"$PIDDIR/services.lock" || return 1
    flock "$@" 9
}

# A clock adjustment can make even a live process's PID file look old.
# Only the watchdog needs the file time, when deciding whether to recover.
read_service_pid() {
    local file="$PIDDIR/$1.pid" pid
    [[ -f "$file" ]] || return 1
    pid=$(<"$file")
    [[ "$pid" =~ ^[1-9][0-9]*$ && "$pid" != 1 ]] || return 1
    printf '%s\n' "$pid"
}

service_process_matches() {
    local name=$1 pid=$2 script expected
    local -a argv
    kill -0 "$pid" 2>/dev/null || return 1
    mapfile -d '' -t argv 2>/dev/null < "/proc/$pid/cmdline" || return 1
    # A reused PID (even another checkout's Python process) isn't ours.
    [[ "${argv[0]##*/}" == python* ]] || return 1
    script=${argv[1]}
    if [[ "$script" == -u ]]; then script=${argv[2]}; fi
    [[ -n "$script" && "$script" != -* ]] || return 1
    if [[ "$script" != /* ]]; then script="/proc/$pid/cwd/$script"; fi
    if [[ "$name" == jarvis-api ]]; then
        expected="$PROJECT_ROOT/api/server.py"
    else
        expected="$PROJECT_ROOT/services/$name.py"
    fi
    # A checkout can be reached through a symlink or its physical path.
    [[ "$script" -ef "$expected" ]]
}

running_service_pid() {
    local pid
    pid=$(read_service_pid "$1") && service_process_matches "$1" "$pid" || return 1
    printf '%s\n' "$pid"
}

check_services_pids() {
    local script name running=0
    for script in "${SERVICE_SCRIPTS[@]}"; do
        name=${script##*/}
        if running_service_pid "${name%.py}" >/dev/null; then
            running=$((running + 1))
        fi
    done
    printf '%s\n' "$running"
}

# Caller holds services.lock. Never pass the lock descriptor to a resident child.
launch_service() {
    local name=$1 pid
    nohup python3 -u "$PROJECT_ROOT/services/$name.py" 9>&- </dev/null >>"$PIDDIR/$name.log" 2>&1 &
    pid=$!
    printf '%s\n' "$pid" > "$PIDDIR/$name.pid" || return 1
    wait_for_service_process "$name" "$pid"
}

# Keep the launch lock until the child has exec'd Python.
wait_for_service_process() {
    local name=$1 pid=$2 attempt
    for ((attempt = 0; attempt < 100; attempt++)); do
        if service_process_matches "$name" "$pid"; then
            return 0
        fi
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.05
    done
    echo "Could not verify $name (PID $pid). Check the startup log." >&2
    return 1
}
