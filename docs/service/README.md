# Jarvis Background Services - Documentation

Background services that run 24/7 to manage alerts, auto-resolve issues, monitor sibling processes, send reminders, and execute scheduled Jarvis tasks.

---

## 📚 Documentation Index

### Architecture & Design
- **[Proactive Assistant System](PROACTIVE_ASSISTANT_SYSTEM.md)** - Complete system architecture
- **[Phase 1 Complete (historical)](../archive/service/PHASE_1_COMPLETE.md)** - Alert system milestone write-up
- **[Service Architecture FAQ](SERVICE_ARCHITECTURE_FAQ.md)** - How services work, concurrency, safety

### Service Details
- **[Service Logging](SERVICE_LOGGING.md)** - Structured logging system
- **[Historical Fixes](../archive/service/FIXES.md)** - November 2025 service fix log
- **[../tools/scheduled-tasks/scheduled-tasks.md](../tools/scheduled-tasks/scheduled-tasks.md)** - Scheduled Tasks architecture, API, runner, and UI

---

## Services Overview

### 1. Follow-Up Daemon
Re-notifies about unacknowledged alerts

**Intervals:**
- Critical/High: 15 min, 30 min, 60 min
- Medium: 30 min, 60 min, 120 min
- Low: 60 min, 180 min, 360 min
- Max: 3 follow-ups

### 2. Self-Healing Daemon
Auto-resolves alerts and monitors systemd services

**Alert Auto-Resolution:**
- Checks URLs every 60 seconds
- Auto-resolves when service responds
- TTS notification on recovery

**Systemd Service Monitoring:**
- Monitors: `unifi-protect-webhook`, `opencode-jarvis` (optional)
- 90 second grace period (avoids reboot false alarms)
- Automatic restart attempts on failure
- Verbal alerts: "Hey Boss, X has stopped. I'm attempting to restart it."
- Recovery notifications when service comes back

**Sibling Daemon Monitoring:**
- Monitors `reminder_scheduler`, `follow_up_daemon`, `scheduled_task_runner`, `ntfy_notifications` and a separately started `jarvis_api`.
- 60 second grace period
- Auto-restart for daemons, notify-only for API
- Verbal alerts when down, recovery notifications when back up
- Single notification per event (not repeated)

### 3. Reminder Scheduler
Triggers time-based reminders

**Features:**
- Checks every 60 seconds
- Supports recurring reminders (daily, weekly, monthly)
- TTS notification when triggered
- Webhook callback support

### 4. Scheduled Task Runner
Executes scheduled Jarvis queries and workflows

**Features:**
- Checks every 60 seconds for due jobs
- Supports one-time and recurring schedules through `lib/schedule_parser.py`
- Runs `query` tasks through normal Jarvis orchestration
- Runs `workflow` tasks through the workflow executor
- Records durable run history in `scheduled_task_runs`
- Updates per-task state like `next_run_at`, `last_run_at`, `last_status`, `last_result_summary`, and `last_error`
- Writes structured logs to `logs/services/scheduled_task_runner-*.jsonl`

---

## Resilience Features

All four daemons include database resilience (added January 2026):

| Feature | Description |
|---------|-------------|
| **Retry on DB Lock** | 5 retries with exponential backoff (1, 2, 4, 8, 16s) |
| **Connection Timeout** | 30 second SQLite timeout for locks |
| **Graceful Degradation** | Continues after transient errors instead of crashing |
| **Consecutive Error Limit** | Only exits after 10 consecutive failures |

This prevents daemons from crashing during database sync operations or heavy API usage.

---

## Watchdog (Cron)

The self-healing daemon monitors the other services, but nothing monitors
self-healing itself. A lightweight cron job fills that gap.

**Script:** `bin/watchdog-services.sh`

**Schedule:** Every 5 minutes via cron

```
*/5 * * * * ~/jarvis-voice/bin/watchdog-services.sh >> ~/jarvis-voice/logs/watchdog.log 2>&1
```

The native launcher owns the first startup after a reboot. Cron verifies the
supervisor's Python script using `/proc/<pid>/cmdline`. If that process is
missing or belongs to another program, cron compares the PID file's timestamp
with Linux boot time in `/proc/stat` to decide whether to recover it.

| Supervisor PID record | Watchdog action |
|---|---|
| Expected Python process, regardless of PID file timestamp | Leave it running |
| Missing, invalid or unmatched record from a previous boot | Leave services stopped |
| Current boot with a dead or reassigned PID | Restart the supervisor in the saved mode and announce recovery |
| Native startup, stop or worker repair holds the lock | Skip this check |

The native scripts and supervisor use an exclusive file lock on
`logs/services.lock`. The lock covers startup sync and PID publication.
The launcher releases it when finished, even though the file remains.
`jarvis-services --stop` removes the PID records so cron respects an intentional
stop. `logs/services_mode` records the active cloud or local mode for recovery.

The five native daemons form one group. UI sessions such as Memory and
Intelligence run independently. Docker uses its own container restart policy
and `logs/docker/` PID files. Leave the host watchdog disabled for Docker.

**Supervision chain:**
```
cron (5 min) → watchdog → self_healing_daemon → reminder_scheduler
                                               → scheduled_task_runner
                                               → follow_up_daemon
                                               → ntfy_notifications
                                               → jarvis_api (notify only)
```

---

## Management

### Start the background group

Run `./bin/start services` for the tmux launcher or use the direct commands
below. A fresh start launches the four workers first and the supervisor last.
Repeating the command in the same mode starts missing daemons only, without
rerunning sync under healthy workers. Stop the group before changing modes.
A tmux pane left at the close prompt does not count as a live daemon.
`./bin/start --stop` closes the services session before waiting for the lock,
so it can cancel a startup sync. If run inside one of the managed tmux
sessions, shutdown continues after that terminal closes.

```bash
./bin/jarvis-services

# Load config/local.env and use the local Memory DB
./bin/jarvis-services --local
```

### Restart Services
```bash
./bin/restart-services
```

### Check Logs
```bash
tail -f logs/services/self_healing_daemon-$(date +%Y-%m-%d).log
tail -f logs/services/follow_up_daemon-$(date +%Y-%m-%d).log
tail -f logs/services/reminder_scheduler-$(date +%Y-%m-%d).log
tail -f logs/services/scheduled_task_runner-$(date +%Y-%m-%d).log
```

### Query Service Status
```
"Hey Jarvis, query service logs"
```

---

## Service & Daemon Monitoring

The self-healing daemon monitors two types of processes:

### 1. Systemd Services (external)

```python
# In services/self_healing_daemon.py
MONITORED_SYSTEMD_SERVICES = {
    "unifi-protect-webhook": {"required": False, "restart": False},
    "opencode-jarvis": {"required": False, "restart": False},  # Optional
}
SERVICE_GRACE_PERIOD = 90  # seconds before alerting
```

**Configuration Options:**
- `required: True` - Service must be installed, warns if missing
- `required: False` - Skip if not installed (for optional services)
- `restart: True` - Attempt automatic `systemctl restart` on failure

### 2. Sibling Daemons (PID-based)

Monitors the other daemons started by `bin/jarvis-services`:

```python
MONITORED_DAEMONS = {
    "reminder_scheduler": {
        "pid_file": "logs/reminder_scheduler.pid",
        "script": "reminder_scheduler.py",
        "restart": True,
    },
    "follow_up_daemon": {
        "pid_file": "logs/follow_up_daemon.pid",
        "script": "follow_up_daemon.py",
        "restart": True,
    },
    "scheduled_task_runner": {
        "pid_file": "logs/scheduled_task_runner.pid",
        "script": "scheduled_task_runner.py",
        "restart": True,
    },
    "ntfy_notifications": {
        "pid_file": "logs/ntfy_notifications.pid",
        "script": "ntfy_notifications.py",
        "restart": True,
    },
    "jarvis_api": {
        "pid_file": "logs/jarvis-api.pid",
        "script": "server.py",
        "restart": False,       # Do NOT auto-restart
        "notify_only": True,    # Just speak notification
    },
    # Note: Don't monitor self_healing_daemon - that's us!
}
DAEMON_GRACE_PERIOD = 60  # seconds before alerting
```

**Configuration Options:**
- `restart: True` - Attempt automatic restart on failure
- `restart: False` - Don't auto-restart (manual intervention required)
- `notify_only: True` - Only speak notification, no restart attempt (e.g., for the API)

**How PID monitoring works**

1. Verify each recorded PID runs the expected Python script. Symlinks to the same checkout work, and clock corrections cannot hide a running process.
2. Ignore missing records and unmatched PIDs from previous boots. An unrelated process that reused a PID stays untouched.
3. After 60 seconds down, recheck a worker under the same lock as the launcher before restarting and announcing it. The API remains notify-only.

The native API launcher uses a separate `logs/jarvis-api.lock` during startup,
stop and restart. A second launch or restart during sync leaves the first one
in progress. The lock is released once the server PID is recorded. The
dashboard's Restart API action and `./bin/jarvis-api --restart` preserve the
running API's mode unless `--local` or `JARVIS_MODE` selects a mode explicitly.
The launcher checks for the selected config before stopping the server.

The launcher checks port 8880 before and after sync. It verifies the script
for any listener found by `lsof` and leaves unrelated processes running.
When available, `ss` also detects listeners whose owners are hidden from
`lsof`. These checks cover sockets visible in the launcher's network namespace.

**Notification Behavior:**
- Notifications are sent **once** when a daemon goes down (after grace period)
- A recovery notification is sent **once** when it comes back up
- No repeated alerts - won't keep notifying every 60 seconds

**To add monitoring**, edit the appropriate dict and restart jarvis-services.

---

## Key Features

✅ **No LLM Calls** - Services don't make expensive API calls
✅ **TTS Only** - Uses say.sh/say-local.sh for notifications (~$0.015/1K chars)
✅ **Safety Limits** - MAX_FOLLOW_UPS, MAX_CHECKS_PER_LOOP built-in
✅ **Database Resilience** - Retry logic prevents crashes on DB locks
✅ **Service Monitoring** - Watches and auto-restarts critical systemd services
✅ **Structured Logging** - JSON + text logs for debugging
✅ **Jarvis Awareness** - Can query logs via `query_service_logs` tool
✅ **Independent** - Runs separately from API and wake word
✅ **Watchdog Cron** - Self-healing daemon auto-restarted if it crashes

---

## Log Management

All logs are stored in `logs/` with date-based filenames. **Default retention is 60 days.**

### Log Directories

| Directory | Contents | Size Range |
|-----------|----------|------------|
| `logs/` | LLM calls, workflows, baseline data | ~3MB/day (heavy use) |
| `logs/api/` | API request logs (external only) | ~50KB/day |
| `logs/services/` | Daemon logs (reminder, scheduled task runner, follow-up, self-healing) | ~500KB/day+ |
| `logs/intelligence/` | Intelligence engine logs | Varies |
| `logs/tools/` | Tool execution logs | Varies |
| `logs/opencode/` | OpenCode session logs | Varies |

### Cleanup Script

```bash
# Preview what would be deleted (dry run)
./bin/cleanup-logs --dry-run

# Delete logs older than 60 days (default)
./bin/cleanup-logs

# Custom retention (e.g., 30 days)
./bin/cleanup-logs --days 30
```

### Quick Commands

```bash
# Check total log size
du -sh logs/

# Check by subdirectory
du -sh logs/*

# Count log files
find logs -type f -name "*.log" -o -name "*.jsonl" | wc -l

# Find large log files (>10MB)
find logs -type f -size +10M

# Oldest log files
find logs -type f -name "*.jsonl" -printf '%T+ %p\n' | sort | head -10
```

### Automated Cleanup

An existing `cleanup-all` cron entry also handles standalone generated speech;
no separate speech-cleanup job is needed. The standard weekly schedule is Sunday
at 3 a.m. in the cron host's timezone:

```bash
# Example crontab entry (check with crontab -l):
0 3 * * 0 ~/jarvis-voice/bin/cleanup-all >> ~/jarvis-voice/logs/cleanup.log 2>&1
```

### Master Cleanup Script

The `cleanup-all` script handles everything with appropriate retention:

```bash
# Run all cleanups
./bin/cleanup-all

# Preview what would be deleted
./bin/cleanup-all --dry-run
```

The master script uses `${JARVIS_VENV:-$HOME/jarvis-venv}/bin/python` for Python
cleanup stages, so cron does not need to activate a virtual environment. Docker
supplies its existing `JARVIS_VENV`. The environment is checked before any cleanup
starts; set `JARVIS_MODE=local` when targeting Local mode.

If a normal run fails, it stops and attempts to create a high-severity Jarvis
alert through the existing local `create_alert` tool, even if the API is down.
The alert identifies the stage and exit code and points to `logs/cleanup.log`;
it does not speak immediately. Repeated pending failures at the same stage are
deduplicated. Alert creation has a 15-second deadline, and failure to deliver
never replaces the original cleanup exit code. If a configured environment is
missing, an existing `~/jarvis-venv` may report the failure but will not run cleanup
as a fallback. If no usable environment exists, only the log can report it.
Dry runs never create alerts, including when the preview fails.

**Retention periods:**

| Directory | Retention | Purpose |
|-----------|-----------|---------|
| `logs/` | 60 days | LLM calls, services, API, tools |
| `audio/` | 30 days | Runtime TTS output, mic recordings, and QA audio/logs |
| `data/generated_audio/` | 60 days | Standalone speech audio, scripts, and metadata |
| `data/generated_images/` | 120 days | Primary AI-generated image files |
| `jarvis-web/data/uploads/` | 60 days if unreferenced | Saved-conversation attachments are preserved |
| `data/stash/` | 7/30/120 days by policy | Temporary/generated-media/source artifacts; pins and saved-conversation references are preserved |

`cleanup-audio` uses separate policies for runtime `audio/` (30 days) and
standalone speech `data/generated_audio/` (60 days). The speech scan includes
only regular MP3, WAV, text-script, and JSON-metadata files directly in that
folder, based on modification time; nested paths and symlinks are skipped.
Files become eligible after 60 days and are removed on the next cleanup run;
a weekly schedule can therefore keep them for almost another week.
This deletion does not depend on whether a conversation references the durable
file. Stash copies retain their separate policy and conversation protections.
It does not scan the Canvas Audio Gallery in `data/generated_music/`.
`cleanup-all` currently has no local
file cleanup for generated music or `data/generated_videos/`. A generated
music stash copy remains subject to its separate stash retention policy.

### Individual Cleanup Scripts

```bash
# Logs only
./bin/cleanup-logs [--days N] [--dry-run]

# Runtime TTS/STT (default 30d) and standalone speech (default 60d); excludes music
./bin/cleanup-audio [--days N] [--generated-days N] [--dry-run]
```

### Stash vs Generated Images

```
generate_image tool
       │
       ├──► data/generated_images/   ← Long-term backup (90 days)
       │
       └──► data/stash/              ← Active workflows (7 days TTL)
                                       Canvas uses stash:// refs
```

- **Stash** = short-term, for active workflows and canvas references
- **Generated Images** = longer-term backup if you need to re-reference
- Memory stores `stash://` refs; if expired, LLM knows artifact is gone

### Files NOT Cleaned

The cleanup script preserves:
- `logs/*.pid` - PID files for running daemons
- `logs/baseline-*.json` - Token baseline reference data
- `logs/burn-test/` - Explicit burn-test harness logs (manually managed)

---

## API Request Logging

See [API Logging Documentation](../api/LOGGING.md) for detailed API request logging:
- Log format and fields
- `jq` analysis commands
- Error investigation
- Configuration options

---

## Quick Links

**Start Here**: [Proactive Assistant System](PROACTIVE_ASSISTANT_SYSTEM.md)

**How It Works**: [Service Architecture FAQ](SERVICE_ARCHITECTURE_FAQ.md)

**API Integration**: [docs/api/](../api/)

---

*Last Updated: March 2026*
