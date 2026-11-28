"""Start the optional voice satellite service beside the wake listener."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from config_loader import get_bool

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _report_unexpected_exit(process: subprocess.Popen) -> None:
    status = process.wait()
    if status not in (0, -signal.SIGINT, -signal.SIGTERM):
        print(f"[satellite] Bridge exited with status {status}. See startup and request logs.",
              file=sys.stderr, flush=True)


def start_satellite(mode: str) -> subprocess.Popen | None:
    """Start the satellite service in the wake listener's mode when it is enabled."""
    if not get_bool("JARVIS_SATELLITE_ENABLED", False):
        return None
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "services.satellite_bridge", "--mode", mode, "--parent-pid", str(os.getpid())],
            cwd=PROJECT_ROOT,
            stdin=subprocess.DEVNULL,
        )
    except OSError as error:
        print(f"[satellite] Could not launch bridge (OS error {error.errno}).", file=sys.stderr, flush=True)
        return None
    threading.Thread(target=_report_unexpected_exit, args=(process,), daemon=True).start()
    return process


def stop_satellite(process: subprocess.Popen | None) -> None:
    """Stop a satellite service this wake listener started."""
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
