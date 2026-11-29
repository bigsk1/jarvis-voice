"""Exercise warm-up entrypoints without contacting Ollama."""

import runpy
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import jarvis_mode
import pytest

ROOT = Path(__file__).resolve().parents[1]


class FakeDecisionError(RuntimeError):
    pass


@pytest.fixture
def load_launcher(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(jarvis_mode, "require_local_config", Mock())
    monkeypatch.delenv("JARVIS_MODE", raising=False)

    def load(name, *, eligible, probe):
        monkeypatch.setitem(sys.modules, "decisions", SimpleNamespace(
            DecisionError=FakeDecisionError, decisions_warmup_enabled=eligible, warm_ollama_decisions=probe,
        ))
        return runpy.run_path(str(ROOT / "bin" / name))["main"]

    return load


@pytest.mark.parametrize("mode", ["cloud", "local"])
def test_web_warmup_runs_with_selected_mode_in_daemon_thread(monkeypatch, load_launcher, mode):
    started, allow_finish, finished = (threading.Event() for _ in range(3))
    observed = {}

    def warmup(*, mode):
        observed.update(mode=mode, daemon=threading.current_thread().daemon)
        started.set()
        allow_finish.wait(timeout=3)
        finished.set()
        return ()

    def run_server(**options):
        assert options["mode"] == mode
        assert started.wait(timeout=3)
        assert not finished.is_set()

    monkeypatch.setitem(sys.modules, "server.app", SimpleNamespace(run_server=run_server))
    monkeypatch.setattr(sys, "argv", ["jarvis-web", mode])
    eligible = Mock(return_value=True)
    main = load_launcher("jarvis-web", eligible=eligible, probe=warmup)
    try:
        main()
        assert observed == {"mode": mode, "daemon": True}
        eligible.assert_called_once_with(mode=mode)
    finally:
        allow_finish.set()
        assert finished.wait(timeout=3)


@pytest.mark.parametrize("gate_result", [False, RuntimeError("private endpoint")])
def test_web_starts_when_warmup_is_disabled_or_gate_errors(monkeypatch, load_launcher, caplog, gate_result):
    warmup = Mock()
    eligible = Mock()
    if isinstance(gate_result, Exception):
        eligible.side_effect = gate_result
    else:
        eligible.return_value = gate_result
    run_server = Mock()
    monkeypatch.setitem(sys.modules, "server.app", SimpleNamespace(run_server=run_server))
    monkeypatch.setattr(sys, "argv", ["jarvis-web", "cloud"])

    load_launcher("jarvis-web", eligible=eligible, probe=warmup)()

    run_server.assert_called_once()
    warmup.assert_not_called()
    assert "private endpoint" not in caplog.text


def test_web_keeps_serving_when_background_warmup_fails(monkeypatch, load_launcher, caplog):
    logged = threading.Event()
    original_emit = caplog.handler.emit

    def emit(record):
        original_emit(record)
        logged.set()

    monkeypatch.setattr(caplog.handler, "emit", emit)
    run_server = Mock()
    monkeypatch.setitem(sys.modules, "server.app", SimpleNamespace(run_server=run_server))
    monkeypatch.setattr(sys, "argv", ["jarvis-web", "cloud"])
    failure = Mock(side_effect=RuntimeError("private response body"))

    load_launcher("jarvis-web", eligible=lambda **_: True, probe=failure)()

    run_server.assert_called_once()
    assert logged.wait(timeout=3)
    assert "Ollama Decisions warm-up failed in cloud mode (RuntimeError)" in caplog.text
    assert "private response body" not in caplog.text


def test_manual_warmup_reports_partial_failure_in_host_order(monkeypatch, load_launcher, capsys):
    monkeypatch.setenv("JARVIS_MODE", "cloud")
    probe = Mock(return_value=(
        SimpleNamespace(host_index=1, success=False, duration_ms=2.5, error="Model unavailable"),
        SimpleNamespace(host_index=2, success=True, duration_ms=138.6, error=None),
    ))
    startup_gate = Mock(return_value=False)
    main = load_launcher("warm-decisions", eligible=startup_gate, probe=probe)

    assert main(["--mode", "local"]) == 1
    probe.assert_called_once_with(mode="local")
    startup_gate.assert_not_called()
    output = capsys.readouterr()
    assert "local mode on host #1: Model unavailable" in output.err
    assert "local mode on host #2 (139 ms)" in output.out


@pytest.mark.parametrize(("results", "expected"), [
    ((), "Skipped Ollama Decisions warm-up in local mode"),
    ((SimpleNamespace(host_index=1, success=True, duration_ms=25, error=None),), "Warmed Ollama Decisions in local mode"),
])
def test_manual_warmup_honors_default_mode(monkeypatch, load_launcher, capsys, results, expected):
    monkeypatch.setenv("JARVIS_MODE", "local")
    probe = Mock(return_value=results)
    main = load_launcher("warm-decisions", eligible=Mock(), probe=probe)

    assert main([]) == 0
    probe.assert_called_once_with(mode="local")
    assert expected in capsys.readouterr().out


def test_manual_warmup_reports_invalid_config(load_launcher, capsys):
    probe = Mock(side_effect=FakeDecisionError("Provide a valid Ollama daemon URL"))
    main = load_launcher("warm-decisions", eligible=Mock(), probe=probe)

    assert main([]) == 2
    assert "Provide a valid Ollama daemon URL" in capsys.readouterr().err
