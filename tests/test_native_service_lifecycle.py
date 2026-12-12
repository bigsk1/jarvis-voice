"""Exercise the native launcher and cron watchdog against disposable Linux processes."""

import fcntl
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_mode_plumbing_scripts import _copy_mode_resolver, _write_executable

ROOT = Path(__file__).resolve().parents[1]
SERVICES = "jarvis-services"
WATCHDOG = "watchdog-services.sh"
SUPERVISOR = "self_healing_daemon"
DAEMONS = (SUPERVISOR, "reminder_scheduler", "follow_up_daemon", "scheduled_task_runner",
           "ntfy_notifications")


def wait_for_lines(path: Path, count: int) -> list[str]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists():
            lines = path.read_text().splitlines()
            if len(lines) >= count:
                return lines
        time.sleep(0.01)
    pytest.fail(f"Timed out waiting for {count} lines in {path}")


@pytest.fixture
def native(tmp_path):
    _copy_mode_resolver(tmp_path)
    for name in (SERVICES, WATCHDOG, "services-common.sh", "start", "restart-services",
                 "jarvis-api", "restart-api"):
        shutil.copy2(ROOT / "bin" / name, tmp_path / "bin")
    for directory in ("logs", "config", "data", "services"):
        (tmp_path / directory).mkdir()
    for mode in ("cloud", "local"):
        (tmp_path / "config" / f"{mode}.env").write_text("")
    (tmp_path / "logs/services_mode").write_text("local\n")
    venv = tmp_path / "jarvis-venv"
    env = {"PATH": f"{venv}/bin:/usr/bin:/bin", "HOME": str(tmp_path),
           "VIRTUAL_ENV": str(venv), "JARVIS_VENV": str(venv)}
    _write_executable(venv / "bin/python3", f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (venv / "bin/activate").write_text("")
    _write_executable(venv / "bin/docker", '#!/bin/sh\ncat "$HOME/docker" 2>/dev/null\n')
    _write_executable(venv / "bin/curl", '#!/bin/sh\necho announce >> "$HOME/announcements"\n')
    _write_executable(venv / "bin/lsof", '#!/bin/sh\ncat "$HOME/listeners" 2>/dev/null\n')
    _write_executable(venv / "bin/ss", '#!/bin/sh\ntest -f "$HOME/port_busy" && echo LISTEN\n')
    _write_executable(venv / "bin/sqlite3", "#!/bin/sh\necho alerts\n")
    _write_executable(venv / "bin/sleep", "#!/bin/sh\nexec /bin/sleep 0.04\n")
    (tmp_path / "lib/memory_db.py").write_text(
        "class MemoryDB:\n    def __init__(self, path): pass\n    def close(self): pass\n"
    )
    (tmp_path / "bin/check-embeddings-health.py").write_text("")
    (tmp_path / "bin/sync-tools.py").write_text("""
from pathlib import Path
import time
root = Path(__file__).resolve().parents[1]
with (root / 'sync_started').open('a') as output:
    print('ready', file=output)
deadline = time.monotonic() + 15
while (root / 'pause_sync').exists():
    if time.monotonic() > deadline:
        raise TimeoutError('Sync was never released')
    time.sleep(0.01)
""")
    # The stand-ins record each launch, even if another launcher overwrites its PID file.
    # Removing one test-owned marker also cleans up untracked duplicate processes on failure.
    live = tmp_path / "live"
    live.touch()
    for daemon in DAEMONS:
        (tmp_path / "services" / f"{daemon}.py").write_text("""
import os, signal, time
from pathlib import Path
script = Path(__file__)
root = script.parents[1]
def stopped(*args):
    with (root / 'stops').open('a') as output:
        print(os.getpid(), file=output)
    raise SystemExit
signal.signal(signal.SIGTERM, stopped)
with (root / 'starts').open('a') as output:
    print(script.stem, os.getpid(), os.environ.get('JARVIS_MODE'), file=output)
deadline = time.monotonic() + 30
while (root / 'live').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
""")

    def run(script, *args, check=True):
        return subprocess.run([tmp_path / "bin" / script, *args], cwd=tmp_path, env=env,
                              capture_output=True, text=True, check=check, timeout=6)

    try:
        yield run, env
    finally:
        live.unlink(missing_ok=True)


def dead_supervisor(root: Path) -> Path:
    pidfile = root / "logs" / f"{SUPERVISOR}.pid"
    with subprocess.Popen([sys.executable, "-c", "pass"]) as proc:
        proc.wait(timeout=5)
    pidfile.write_text(str(proc.pid))
    return pidfile


def assert_group(root: Path, mode: str) -> None:
    launches = wait_for_lines(root / "starts", len(DAEMONS))
    expected = [f"{name} {(root / 'logs' / (name + '.pid')).read_text().strip()} {mode}"
                for name in DAEMONS]
    assert sorted(launches) == sorted(expected)
    # nohup children must not inherit the launcher's exclusive lock.
    with (root / "logs/services.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_previous_boot_does_not_trigger_watchdog_before_manual_start(native, tmp_path):
    run, _ = native
    old = dead_supervisor(tmp_path)
    os.utime(old, (1, 1))
    run(WATCHDOG)
    assert not (tmp_path / "starts").exists()
    assert not (tmp_path / "announcements").exists()
    run(SERVICES)
    assert (tmp_path / "sync_started").exists()
    assert_group(tmp_path, "cloud")


def test_supervisor_crash_restores_local_mode_once_and_stop_stays_stopped(native, tmp_path):
    run, _ = native
    pidfile = dead_supervisor(tmp_path)
    run(WATCHDOG)
    assert wait_for_lines(tmp_path / "starts", 1) == [
        f"{SUPERVISOR} {pidfile.read_text().strip()} local"
    ]
    run(WATCHDOG)
    run(SERVICES, "--stop")
    assert not pidfile.exists()
    run(WATCHDOG)
    assert (tmp_path / "announcements").read_text().splitlines() == ["announce"]
    assert len((tmp_path / "starts").read_text().splitlines()) == 1


def test_partial_start_preserves_healthy_supervisor_and_refuses_mode_mix(native, tmp_path):
    run, _ = native
    pidfile = dead_supervisor(tmp_path)
    run(WATCHDOG)
    wait_for_lines(tmp_path / "starts", 1)
    healthy_pid = pidfile.read_text()
    assert run(SERVICES, check=False).returncode != 0
    assert not (tmp_path / "sync_started").exists()
    run(SERVICES, "--local")
    assert pidfile.read_text() == healthy_pid
    assert not (tmp_path / "sync_started").exists()
    assert_group(tmp_path, "local")
    run(SERVICES, "--local")
    assert not (tmp_path / "sync_started").exists()
    assert_group(tmp_path, "local")


def test_stop_does_not_signal_an_unrelated_process_with_a_reused_pid(native, tmp_path):
    run, _ = native
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"]) as other:
        try:
            pidfile = tmp_path / "logs/reminder_scheduler.pid"
            pidfile.write_text(str(other.pid))
            run(SERVICES, "--stop")
            assert other.poll() is None
            assert not pidfile.exists()
        finally:
            other.terminate()
            other.wait(timeout=5)


@pytest.mark.parametrize("ours", [True, False])
def test_api_identifies_relative_server_script_by_checkout(native, tmp_path, ours):
    from services import self_healing_daemon as supervisor

    run, _ = native
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    launcher = alias / "bin/jarvis-api"
    pidfile = alias / "logs/jarvis-api.pid"
    for directory in ("api", "other/api"):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "server.py").write_text("import time; time.sleep(20)\n")
    cwd = tmp_path / ("api" if ours else "other/api")
    with subprocess.Popen([sys.executable, "server.py"], cwd=cwd) as server:
        try:
            pidfile.write_text(str(server.pid))
            os.utime(pidfile, (1, 1))
            assert supervisor.check_daemon_running(pidfile, "server.py") is (True if ours else None)
            expected = 0 if ours else 1
            assert run(launcher, "--status", check=False).returncode == expected
            # A listener with no PID record needs the same identity check.
            pidfile.unlink()
            (tmp_path / "listeners").write_text(f"{server.pid}\n")
            assert run(launcher, "--status", check=False).returncode == expected
            pidfile.write_text(str(server.pid))
            run(launcher, "--stop")
            assert not pidfile.exists()
            if ours:
                assert server.wait(timeout=3) < 0
            else:
                assert server.poll() is None
                result = run(launcher, "--local", check=False)
                assert result.returncode != 0 and "Port 8880 is in use" in result.stderr
                assert not (tmp_path / "sync_started").exists()
        finally:
            server.terminate()
            server.wait(timeout=5)


@pytest.fixture
def api_launcher(native, tmp_path):
    """Run the real launcher and sync against an API stand-in with no network."""
    _, env = native
    (tmp_path / "api").mkdir()
    (tmp_path / "uvicorn.py").touch()
    (tmp_path / "api/server.py").write_text("""
import os, time
from pathlib import Path
with Path('../api_starts').open('a') as output:
    print(os.getpid(), os.environ['JARVIS_MODE'], file=output)
deadline = time.monotonic() + 20
while Path('../live').exists() and time.monotonic() < deadline:
    time.sleep(0.02)
""")
    _write_executable(tmp_path / "jarvis-venv/bin/pkill", '#!/bin/sh\ntouch "$HOME/broad_kill"\n')
    processes = []

    def launch(*args):
        proc = subprocess.Popen([tmp_path / "bin/jarvis-api", *args], cwd=tmp_path, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        processes.append(proc)
        return proc

    try:
        yield launch
    finally:
        (tmp_path / "pause_sync").unlink(missing_ok=True)
        (tmp_path / "live").unlink(missing_ok=True)
        for proc in processes:
            proc.wait(timeout=5)


def api_pid(root: Path, count: int, mode: str) -> int:
    lines = wait_for_lines(root / "api_starts", count)
    subprocess.run(["flock", "-w", "3", root / "logs/jarvis-api.lock", "true"],
                   check=True, timeout=5)
    pid = int((root / "logs/jarvis-api.pid").read_text())
    assert len(lines) == count and lines[-1] == f"{pid} {mode}"
    return pid


def test_api_restart_during_sync_keeps_one_launcher_and_pid(native, tmp_path, api_launcher):
    run, _ = native
    pause = tmp_path / "pause_sync"
    pause.touch()
    api_launcher("--local")
    wait_for_lines(tmp_path / "sync_started", 1)
    assert run("jarvis-api", "--restart", check=False).returncode == 75
    restart = run("restart-api", check=False)
    assert "restarted successfully" not in restart.stdout
    pause.unlink()
    api_pid(tmp_path, 1, "local")
    assert run("jarvis-api", "--status").returncode == 0
    assert (tmp_path / "sync_started").read_text().splitlines() == ["ready"]


@pytest.mark.parametrize("local_only", [True, False])
def test_dashboard_restart_keeps_api_mode(native, tmp_path, api_launcher, local_only):
    run, _ = native
    if local_only:
        (tmp_path / "config/cloud.env").unlink()
    old = api_launcher("--local")
    previous = api_pid(tmp_path, 1, "local")
    run("restart-api")
    old.wait(timeout=5)
    assert api_pid(tmp_path, 2, "local") != previous
    assert not (tmp_path / "broad_kill").exists()
    run("jarvis-api", "--stop")


def test_api_restart_checks_config_before_stopping_and_honors_override(native, tmp_path, api_launcher):
    run, env = native
    previous = api_launcher("--local")
    pid = api_pid(tmp_path, 1, "local")
    (tmp_path / "config/local.env").unlink()
    assert run("jarvis-api", "--restart", check=False).returncode != 0
    assert previous.poll() is None and api_pid(tmp_path, 1, "local") == pid
    env["JARVIS_MODE"] = "cloud"
    api_launcher("--restart")
    assert api_pid(tmp_path, 2, "cloud") != pid
    previous.wait(timeout=5)


def test_api_launcher_exit_does_not_remove_another_pid(tmp_path, api_launcher):
    proc = api_launcher()
    api_pid(tmp_path, 1, "cloud")
    record = tmp_path / "logs/jarvis-api.pid"
    record.write_text(str(os.getpid()))
    (tmp_path / "live").unlink()
    proc.wait(timeout=5)
    assert record.read_text() == str(os.getpid())


def test_api_detects_listener_without_owner_before_and_after_sync(native, tmp_path, api_launcher):
    run, _ = native
    busy = tmp_path / "port_busy"
    busy.touch()
    assert run("jarvis-api", check=False).returncode != 0
    assert not (tmp_path / "sync_started").exists()
    busy.unlink()
    pause = tmp_path / "pause_sync"
    pause.touch()
    launcher = api_launcher()
    wait_for_lines(tmp_path / "sync_started", 1)
    busy.touch()
    pause.unlink()
    assert launcher.wait(timeout=5) != 0
    assert not (tmp_path / "api_starts").exists()
    assert not (tmp_path / "logs/jarvis-api.pid").exists()


@pytest.mark.parametrize("case", ["symlink", "backdated"])
def test_live_workers_are_recognized_reused_and_stopped(native, tmp_path, tmp_path_factory, case):
    from services import self_healing_daemon as supervisor

    run, _ = native
    run(SERVICES, "--local")
    assert_group(tmp_path, "local")
    root = tmp_path
    if case == "symlink":
        root = tmp_path_factory.mktemp("alias") / "checkout"
        root.symlink_to(tmp_path, target_is_directory=True)
    else:
        for name in DAEMONS:
            os.utime(root / "logs" / f"{name}.pid", (1, 1))

    launcher = root / "bin" / SERVICES
    assert run(launcher, "--status").stdout.count("RUNNING") == len(DAEMONS)
    pids = []
    for name in DAEMONS:
        pidfile = root / "logs" / f"{name}.pid"
        assert supervisor.check_daemon_running(pidfile, f"{name}.py") is True
        pids.append(pidfile.read_text().strip())
    run(launcher, "--local")
    assert_group(tmp_path, "local")
    run(launcher, "--stop")
    assert sorted(wait_for_lines(tmp_path / "stops", len(DAEMONS))) == sorted(pids)
    assert not list((root / "logs").glob("*.pid"))


@pytest.fixture
def isolated_tmux(native, tmp_path):
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("Real tmux required to exercise session shutdown")
    run, env = native
    env["SHELL"] = "/bin/bash"
    commands = tmp_path / "jarvis-venv/bin"
    _write_executable(commands / "python", "#!/bin/sh\nexit 0\n")  # Optional worker CLIs.
    # Keep even long pytest paths out of the Unix socket name. Every tmux invocation,
    # including those from bin/start, uses this one private server and no user config.
    with TemporaryDirectory(dir="/tmp") as directory:
        isolated = commands / "tmux"
        _write_executable(isolated, f'#!/bin/sh\nexec {shlex.quote(tmux)} '
                          f'-S {shlex.quote(directory)}/socket -f /dev/null "$@"\n')
        try:
            sibling = "jarvis-services-unrelated"
            run(isolated, "new-session", "-d", "-s", sibling, "/bin/sleep 30")
            yield isolated, sibling
        finally:
            run(isolated, "kill-server", check=False)
            (tmp_path / "pause_sync").unlink(missing_ok=True)


def test_full_stop_cancels_services_sync_without_waiting_for_its_lock(native, tmp_path, isolated_tmux):
    run, _ = native
    tmux, sibling = isolated_tmux
    (tmp_path / "pause_sync").touch()
    run("start", "services", "--local")
    wait_for_lines(tmp_path / "sync_started", 1)
    # The caller's six-second timeout expires before the sync's 15-second guard.
    run("start", "--stop")
    assert run(tmux, "list-sessions", "-F", "#S").stdout.splitlines() == [sibling]
    assert not (tmp_path / "starts").exists()
    with (tmp_path / "logs/services.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("caller", [SERVICES, "jarvis-web"])
def test_full_stop_from_a_managed_session_finishes_shutdown(native, tmp_path, isolated_tmux, caller):
    run, _ = native
    tmux, sibling = isolated_tmux
    for session in ("jarvis-web", "jarvis-canvas"):
        run(tmux, "new-session", "-d", "-s", session, "/bin/sleep 30")
    run("start", "services", "--local")
    launches = wait_for_lines(tmp_path / "starts", len(DAEMONS))

    # The stop command has to survive closing its own terminal.
    run(tmux, "new-window", "-d", "-t", f"={caller}:", "-n", "stop", "./bin/start --stop")
    deadline = time.monotonic() + 5
    while True:
        sessions = run(tmux, "list-sessions", "-F", "#S").stdout.splitlines()
        if sessions == [sibling] or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    assert sessions == [sibling]
    stopped = wait_for_lines(tmp_path / "stops", len(DAEMONS))
    assert sorted(stopped) == sorted(line.split()[1] for line in launches)
    assert not list((tmp_path / "logs").glob("*.pid"))


def test_watchdog_defers_during_sync_then_launcher_owns_all_five(native, tmp_path):
    run, env = native
    dead_supervisor(tmp_path)
    pause = tmp_path / "pause_sync"
    pause.touch()
    with subprocess.Popen([tmp_path / "bin" / SERVICES, "--local"], cwd=tmp_path, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as launch:
        try:
            wait_for_lines(tmp_path / "sync_started", 1)
            run(WATCHDOG)
            assert not (tmp_path / "announcements").exists()
            assert not (tmp_path / "starts").exists()
        finally:
            pause.unlink()
        output, _ = launch.communicate(timeout=6)
        assert launch.returncode == 0, output
    assert_group(tmp_path, "local")


def test_docker_guard_prevents_native_recovery(native, tmp_path):
    run, _ = native
    dead_supervisor(tmp_path)
    (tmp_path / "docker").write_text("test-docker-service\n")
    run(WATCHDOG)
    assert not (tmp_path / "announcements").exists()
    assert not (tmp_path / "starts").exists()


@pytest.mark.parametrize("session_exists", [False, True])
def test_start_repairs_a_supervisor_only_group_even_with_a_tmux_window(
    native, tmp_path, session_exists,
):
    run, env = native
    env["SESSION_EXISTS"] = "0" if session_exists else "1"
    _write_executable(tmp_path / "jarvis-venv/bin/tmux", """#!/bin/bash
printf '%s\n' "$*" >> "$HOME/tmux_calls"
case "$1" in
    has-session) exit "$SESSION_EXISTS" ;;
    new-window|new-session) bash -c "${!#}" <<< "" ;;
    *) exit 2 ;;
esac
""")
    dead_supervisor(tmp_path)
    run(WATCHDOG)
    wait_for_lines(tmp_path / "starts", 1)
    assert run("start", "services", check=False).returncode != 0
    run("start", "services", "--local")
    assert_group(tmp_path, "local")
    run("start", "services", "--local")
    calls = (tmp_path / "tmux_calls").read_text().splitlines()
    launches = [line for line in calls if line.startswith("new-")]
    assert len(launches) == 1
    assert launches[0].startswith("new-window" if session_exists else "new-session")
    assert "has-session -t =jarvis-services" in calls
    if session_exists:
        assert "-t =jarvis-services:" in launches[0]
    assert all("jarvis-services" in line for line in calls)
    assert not (tmp_path / "sync_started").exists()


def test_sibling_recovery_waits_for_launcher_and_rechecks_identity(native, tmp_path):
    from services import self_healing_daemon as supervisor

    name = "reminder_scheduler"
    script = tmp_path / "services" / f"{name}.py"
    pidfile = tmp_path / "logs" / f"{name}.pid"
    pidfile.write_text(str(os.getpid()))  # This pytest process is not the scheduler.
    assert supervisor.check_daemon_running(pidfile, script.name) is False
    with (tmp_path / "logs/services.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert supervisor.restart_daemon(name, script, pidfile, tmp_path) is None
        assert not (tmp_path / "starts").exists()

    assert supervisor.restart_daemon(name, script, pidfile, tmp_path) is True
    wait_for_lines(tmp_path / "starts", 1)
    assert supervisor.check_daemon_running(pidfile, script.name) is True
    assert supervisor.restart_daemon(name, script, pidfile, tmp_path) is None
    assert len((tmp_path / "starts").read_text().splitlines()) == 1
    assert native[0](SERVICES, "--status").stdout.count("RUNNING") == 1
    pidfile.unlink()
    assert supervisor.restart_daemon(name, script, pidfile, tmp_path) is None


@pytest.mark.parametrize("deployment", ["native", "docker"])
def test_supervisor_only_announces_current_boot_failure_after_grace(
    tmp_path, monkeypatch, deployment,
):
    from services import self_healing_daemon as supervisor

    logs = tmp_path / "logs"
    logs.mkdir()
    # A service-only start must not complain about a previous boot's API.
    api = logs / "jarvis-api.pid"
    api.write_text(str(os.getpid()))
    os.utime(api, (1, 1))
    assert supervisor.check_daemon_running(api, "server.py") is None
    (logs / "follow_up_daemon.pid").write_text(str(os.getpid()))
    (tmp_path / "services").mkdir()
    (tmp_path / "services/follow_up_daemon.py").touch()
    (tmp_path / "services/reminder_scheduler.py").touch()  # Never started.
    monkeypatch.setattr(supervisor, "__file__", str(tmp_path / "services/self_healing_daemon.py"))
    monkeypatch.setattr(supervisor, "MONITORED_DAEMONS", supervisor.MONITORED_DAEMONS.copy())
    monkeypatch.setattr(supervisor, "MONITORED_SYSTEMD_SERVICES", {})
    monkeypatch.setattr(supervisor, "load_config", lambda: None)
    monkeypatch.setattr(supervisor, "get_active_config_mode", lambda: "local")
    monkeypatch.setattr(supervisor, "get_config_value", lambda *args: deployment)
    monkeypatch.setattr(supervisor, "get_alerts_to_check", lambda db: [])
    monkeypatch.setattr(supervisor, "MemoryDB", lambda: SimpleNamespace(db_path="unused"))
    logger = Mock()
    monkeypatch.setattr(supervisor, "ServiceLogger", lambda name: logger)
    spoken = Mock()
    restart = Mock(return_value=True)
    monkeypatch.setattr(supervisor, "speak_daemon_down", spoken)
    monkeypatch.setattr(supervisor, "restart_daemon", restart)
    start = datetime(2026, 1, 1)
    clock = [start]
    monkeypatch.setattr(supervisor, "datetime", SimpleNamespace(now=lambda: clock[0]))

    def sleep(seconds):
        assert seconds == 60
        if clock[0] == start:
            spoken.assert_not_called()
            restart.assert_not_called()
            clock[0] += timedelta(seconds=seconds)
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(supervisor, "time", SimpleNamespace(sleep=sleep))
    supervisor.main()
    logger.log_error.assert_not_called()
    assert logger.log_check.call_count == 2
    if deployment == "docker":
        spoken.assert_not_called()
        restart.assert_not_called()
    else:
        spoken.assert_called_once_with("follow_up_daemon", tmp_path, "local", will_restart=True)
        restart.assert_called_once_with(
            "follow_up_daemon", tmp_path / "services/follow_up_daemon.py",
            logs / "follow_up_daemon.pid", tmp_path,
        )


def test_restart_preserves_live_local_mode_without_a_cloud_config(native, tmp_path):
    run, _ = native
    (tmp_path / "config/cloud.env").unlink()
    run(SERVICES, "--local")
    assert_group(tmp_path, "local")
    (tmp_path / "starts").unlink()
    run("restart-services")
    assert_group(tmp_path, "local")
