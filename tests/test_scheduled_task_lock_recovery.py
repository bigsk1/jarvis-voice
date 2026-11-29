"""Regression coverage for scheduled-task runner crash recovery."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import config_loader
import pytest

from api.managers.scheduled_task_manager import ScheduledTaskManager
from services import scheduled_task_runner as runner


def _manager(tmp_path) -> ScheduledTaskManager:
    manager = object.__new__(ScheduledTaskManager)
    manager.mode = "cloud"
    manager.db = SimpleNamespace(db_path=str(tmp_path / "scheduled.db"))
    manager._ensure_tables()
    return manager


def _insert_locked_task(manager: ScheduledTaskManager, owner: str) -> tuple[int, int]:
    conn = sqlite3.connect(manager.db.db_path)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO scheduled_tasks (
            name, enabled, task_type, schedule_type, schedule_expr, mode,
            next_run_at, lock_owner, lock_acquired_at, last_status
        ) VALUES (?, 1, 'query', 'once', '{}', 'cloud', ?, ?, ?, 'running')
    """, ("Crash recovery", "2000-01-01 00:00:00", owner, "2000-01-01T00:00:00"))
    task_id = cursor.lastrowid
    cursor.execute("""
        INSERT INTO scheduled_task_runs (task_id, started_at, status)
        VALUES (?, ?, 'running')
    """, (task_id, "2000-01-01T00:00:00"))
    run_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return task_id, run_id


def test_recovery_releases_dead_owner_and_finishes_interrupted_run(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    task_id, run_id = _insert_locked_task(manager, "cloud:999999:oldsession")
    monkeypatch.setattr(
        runner.os,
        "kill",
        lambda _pid, _signal: (_ for _ in ()).throw(ProcessLookupError()),
    )
    assert manager.get_due_tasks() == []

    recovered = runner._recover_abandoned_locks(
        manager,
        "cloud",
        "cloud:12345:newsession",
    )

    assert recovered == [task_id]
    task = manager.get_task(task_id)
    assert task["lock_owner"] is None
    assert task["lock_acquired_at"] is None
    assert task["last_status"] == "failure"
    assert "cloud:999999:oldsession" in task["last_error"]
    assert [item["id"] for item in manager.get_due_tasks()] == [task_id]
    run = manager.list_runs(task_id)[0]
    assert run["id"] == run_id
    assert run["status"] == "failure"
    assert run["finished_at"] is not None


def test_recovery_keeps_lock_owned_by_live_runner(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    task_id, _run_id = _insert_locked_task(manager, "cloud:4242:activesession")
    checked = []

    def process_exists(pid, signal):
        checked.append((pid, signal))

    monkeypatch.setattr(runner.os, "kill", process_exists)

    recovered = runner._recover_abandoned_locks(
        manager,
        "cloud",
        "cloud:12345:newsession",
    )

    assert recovered == []
    assert checked == [(4242, 0)]
    assert manager.get_task(task_id)["lock_owner"] == "cloud:4242:activesession"


def test_recovery_handles_reused_current_pid_after_container_restart(tmp_path):
    manager = _manager(tmp_path)
    owner = f"cloud:{os.getpid()}:previous-session"
    task_id, _run_id = _insert_locked_task(manager, owner)

    recovered = runner._recover_abandoned_locks(
        manager,
        "cloud",
        f"cloud:{os.getpid()}:current-session",
    )

    assert recovered == [task_id]
    assert manager.get_task(task_id)["lock_owner"] is None


def test_cleanup_failure_marks_run_failed_and_releases_owned_lock(tmp_path):
    manager = _manager(tmp_path)
    owner = "cloud:4242:current-session"
    task_id, run_id = _insert_locked_task(manager, owner)
    next_run_at = "2026-08-21 12:00:00"

    recovered = manager.fail_run_and_release_lock(
        task_id,
        run_id,
        owner,
        reason="Scheduled task cleanup failed: database is locked",
        duration_ms=125.5,
        summary="Cleanup failed after execution",
        next_run_at=next_run_at,
    )

    assert recovered is True
    task = manager.get_task(task_id)
    assert task["lock_owner"] is None
    assert task["lock_acquired_at"] is None
    assert task["last_status"] == "failure"
    assert task["last_error"] == "Scheduled task cleanup failed: database is locked"
    assert task["last_duration_ms"] == 125.5
    assert task["last_result_summary"] == "Cleanup failed after execution"
    assert task["next_run_at"] == next_run_at

    run = manager.list_runs(task_id)[0]
    assert run["id"] == run_id
    assert run["status"] == "failure"
    assert run["finished_at"] is not None
    assert run["error"] == "Scheduled task cleanup failed: database is locked"


def test_cleanup_failure_does_not_release_another_runners_lock(tmp_path):
    manager = _manager(tmp_path)
    owner = "cloud:4242:current-session"
    task_id, run_id = _insert_locked_task(manager, owner)

    recovered = manager.fail_run_and_release_lock(
        task_id,
        run_id,
        "cloud:9999:different-session",
        reason="stale cleanup attempt",
    )

    assert recovered is False
    task = manager.get_task(task_id)
    assert task["lock_owner"] == owner
    run = manager.list_runs(task_id)[0]
    assert run["status"] == "running"
    assert run["finished_at"] is None


def test_runner_recovers_cleanup_failure_and_continues_batch(monkeypatch):
    first_task = {
        "id": 41,
        "name": "Cleanup failure",
        "mode": "cloud",
        "task_type": "query",
        "task_payload": "{}",
        "timeout_seconds": 30,
        "next_run_at": "2026-08-20 03:00:00",
        "task_target": None,
    }
    second_task = {
        **first_task,
        "id": 42,
        "name": "Later task",
        "next_run_at": "2026-08-20 03:01:00",
    }

    manager = MagicMock()
    manager.db = SimpleNamespace(db_path=":memory:")
    manager.skip_missed_tasks.return_value = []
    manager.get_due_tasks.return_value = [first_task, second_task]
    manager.is_manual_run_once.return_value = False
    manager.acquire_lock.return_value = True
    manager.create_run.side_effect = [101, 102]
    manager.resolve_followup_next_run.side_effect = [
        "2026-08-21 03:00:00",
        None,
    ]

    def finish_run(_task_id, run_id, _owner, **_kwargs):
        if run_id == 101:
            raise sqlite3.OperationalError("database is locked")
        return True

    manager.finish_run.side_effect = finish_run
    manager.fail_run_and_release_lock.return_value = True

    logger = MagicMock()
    monkeypatch.setattr(runner, "_load_mode", lambda: "cloud")
    monkeypatch.setattr(runner, "ScheduledTaskManager", lambda mode: manager)
    monkeypatch.setattr(runner, "ServiceLogger", lambda _name: logger)
    monkeypatch.setattr(runner, "get_int", lambda *_args, **_kwargs: 300)
    monkeypatch.setattr(runner, "_recover_abandoned_locks", lambda *_args: [])
    notifications = MagicMock(return_value=[])
    monkeypatch.setattr(runner, "_maybe_send_notifications", notifications)
    monkeypatch.setattr(
        runner,
        "_run_with_timeout",
        lambda *_args, **_kwargs: {"ok": True, "speech": "done"},
    )
    monkeypatch.setattr(
        runner,
        "_execution_identity",
        lambda _mode: ("test-provider", "test-model"),
    )
    monkeypatch.setattr(
        runner.time,
        "sleep",
        lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    runner.main()

    recovery_call = manager.fail_run_and_release_lock.call_args
    assert recovery_call.args[:2] == (41, 101)
    assert str(recovery_call.args[2]).startswith("cloud:")
    assert recovery_call.kwargs["next_run_at"] == "2026-08-21 03:00:00"
    assert "database is locked" in recovery_call.kwargs["reason"]
    assert manager.finish_run.call_count == 2
    assert manager.finish_run.call_args_list[0].args[:2] == (41, 101)
    assert manager.finish_run.call_args_list[1].args[:2] == (42, 102)
    assert notifications.call_args.args == (second_task,)
    notifications.assert_called_once()


def test_finish_run_atomically_rolls_back_when_the_run_write_fails(tmp_path):
    manager = _manager(tmp_path)
    owner = "cloud:4242:session"
    task_id, run_id = _insert_locked_task(manager, owner)

    with sqlite3.connect(manager.db.db_path) as conn:
        conn.execute("""
            CREATE TRIGGER fail_run_write BEFORE UPDATE ON scheduled_task_runs
            BEGIN SELECT RAISE(ABORT, 'run write failed'); END
        """)

    slot = manager.get_task(task_id)["next_run_at"]
    assert not manager.finish_run(
        task_id, run_id, "different-owner", status="success", scheduled_for=slot, next_run_at=None,
    )
    with pytest.raises(sqlite3.IntegrityError, match="run write failed"):
        manager.finish_run(task_id, run_id, owner, status="success", scheduled_for=slot, next_run_at=None)

    task = manager.get_task(task_id)
    assert task["lock_owner"] == owner
    assert task["next_run_at"] == "2000-01-01 00:00:00"
    assert task["last_status"] == "running"
    run = manager.list_runs(task_id)[0]
    assert run["finished_at"] is None
    assert run["status"] == "running"


def test_finish_run_preserves_concurrent_interval_edit(tmp_path):
    manager = _manager(tmp_path)
    owner = "cloud:4242:session"
    task_id, run_id = _insert_locked_task(manager, owner)
    old_slot = manager.get_task(task_id)["next_run_at"]
    assert manager.update_task(task_id, when="every 2 hours")
    edited = manager.get_task(task_id)

    assert manager.finish_run(
        task_id, run_id, owner, status="success",
        scheduled_for=old_slot, next_run_at=None,
    )

    task = manager.get_task(task_id)
    assert task["lock_owner"] is None
    assert task["last_status"] == "success"
    assert task["next_run_at"] == edited["next_run_at"] != old_slot
    assert task["schedule_expr"] == edited["schedule_expr"]
    assert not manager.acquire_lock(task_id, "cloud:1234:stale", scheduled_for=old_slot)


def test_runner_commits_completion_before_delivering_and_records_outcomes(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    task_id = manager.create_task(
        name="Announcement", task_type="query", query="test", when="in 1 hour",
        metadata={"voice_delivery": "native"},
    )
    manager.run_now(task_id)
    scheduled_for = manager.get_task(task_id)["next_run_at"]
    logger = MagicMock()
    monkeypatch.setattr(runner, "_load_mode", lambda: "cloud")
    monkeypatch.setattr(runner, "ScheduledTaskManager", lambda mode: manager)
    monkeypatch.setattr(runner, "ServiceLogger", lambda _name: logger)
    monkeypatch.setattr(runner, "_execution_identity", lambda _mode: ("test-provider", "test-model"))
    monkeypatch.setattr(runner, "_run_with_timeout", lambda *_: {
        "ok": True, "speech": "The full answer", "delivery_speech": "A shorter answer",
    })
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt()))
    order = []

    def notify(task, **kwargs):
        order.append("email")
        assert kwargs["summary"] == "The full answer"
        assert kwargs["scheduled_for"] == scheduled_for
        run = manager.list_runs(task_id)[0]
        assert run["status"] == "success"
        assert run["finished_at"] is not None
        assert run["speech"] == "The full answer"
        assert manager.list_locked_tasks() == []
        assert manager.get_due_tasks() == []
        assert manager.get_task(task_id)["next_run_at"] is None
        assert not manager.acquire_lock(task_id, "cloud:1234:other", scheduled_for=scheduled_for)
        return [{"channel": "email", "outcome": "success", "result": {"ok": True}}]

    def deliver(task, status, reply, slot):
        order.append("voice")
        assert (task["id"], status, reply, slot) == (task_id, "success", "A shorter answer", scheduled_for)
        return {"channel": "voice", "outcome": status, "result": {"ok": False, "error": "offline"}}

    monkeypatch.setattr(runner, "_maybe_send_notifications", notify)
    monkeypatch.setattr(runner, "_deliver_scheduled_speech", deliver)
    runner.main()

    assert order == ["email", "voice"]
    run = manager.list_runs(task_id)[0]
    assert run["status"] == "success"
    metadata = json.loads(run["metadata"])
    assert metadata["task_name"] == "Announcement"
    assert [result["channel"] for result in metadata["notifications"]] == order
    assert metadata["notifications"][-1]["result"] == {"ok": False, "error": "offline"}


@pytest.mark.parametrize(("destination", "tools", "expected"), [
    (None, [], None),
    ("silent", [], None),
    ("native", [], "One two three four… The rest is in Scheduled Tasks."),
    ("living_room", ["weather"], "One two three four five"),
])
def test_scheduled_query_uses_wake_style_and_limits_only_for_speakers(tmp_path, monkeypatch, destination, tools, expected):
    config = tmp_path / "config"
    config.mkdir()
    (config / "cloud.env").write_text(
        "JARVIS_RESPONSE_STYLE=detailed\nJARVIS_WAKE_RESPONSE_STYLE=CASUAL\n"
        "JARVIS_QA_WORD_LIMIT=75\nJARVIS_MULTI_TURN_WORD_LIMIT=75\n"
        "JARVIS_WAKE_QA_WORD_LIMIT=2\nJARVIS_WAKE_MULTI_TURN_WORD_LIMIT=3\nSTATUS_UPDATES_ENABLED=true\n"
    )
    monkeypatch.setattr(config_loader, "get_project_root", lambda: tmp_path)
    full_speech = "The substantive result remains in run history."

    class FixtureOrchestrator:
        def __init__(self, mode):
            assert mode == "cloud"

        def process(self, query, **options):
            assert options == {"original_query": query, "request_source": "scheduled"}
            assert config_loader.get_config_value("STATUS_UPDATES_ENABLED") == ("false" if destination else "true")
            assert config_loader.get_config_value("JARVIS_RESPONSE_STYLE") == ("casual" if expected else "detailed")
            assert config_loader.get_int("JARVIS_QA_WORD_LIMIT") == (2 if expected else 75)
            assert config_loader.get_int("JARVIS_MULTI_TURN_WORD_LIMIT") == (3 if expected else 75)
            return {
                "ok": True, "speech": "One two three four five" if expected else full_speech,
                "raw_llm_response": full_speech, "tools_used": tools, "data": {"details": True},
            }

    monkeypatch.setitem(sys.modules, "orchestrator_v2", SimpleNamespace(Orchestrator=FixtureOrchestrator))
    result = runner._execute_scheduled_task(
        {"mode": "cloud", "task_type": "query", "metadata": {"voice_delivery": destination}},
        {"query": "Check the weather"},
    )

    assert result.get("delivery_speech") == expected
    assert result["speech"] == ("One two three four five" if expected else full_speech)
    assert result["raw_llm_response"] == full_speech
    assert result["data"] == {"details": True}


@pytest.mark.parametrize(("reply", "limit", "excerpt"), [
    ("Sunny today. Bring a jacket! Rain arrives after dinner.", 7, "Sunny today. Bring a jacket!"),
    ("Forecast: Dr. Jones expects rain by noon.", 3, "Forecast: Dr. Jones…"),
    ("The U.S. forecast predicts snow soon.", 3, "The U.S. forecast…"),
    ("It is 2.5 degrees. “Stay warm.” And bring a coat.", 7, "It is 2.5 degrees. “Stay warm.”"),
    ("**Report ready.** Open it for all the details.", 4, "**Report ready.**"),
    ("1. Take a coat.\n2. Pack hiking boots before noon.", 5, "1. Take a coat."),
    ("You have three events: 1. Dentist at 9. 2. Lunch with Dr. Lee.", 12,
     "You have three events: 1. Dentist at 9."),
    ("Three events: 1. Dentist at nine.", 3, "Three events…"),
])
def test_scheduled_speech_cap_ends_at_a_sentence_and_advertises_the_saved_result(reply, limit, excerpt):
    assert runner._cap_delivery_speech(reply, limit) == f"{excerpt} The rest is in Scheduled Tasks."
