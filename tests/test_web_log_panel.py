"""Exercise panel history and live delivery without using operator logs or providers."""

import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from server_package_utils import load_server_package

ROOT = Path(__file__).resolve().parents[1]
load_server_package("jarvis_log_panel_test", ROOT / "jarvis-web/server")


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 2, 12, tzinfo=tz)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "lib"))
    from jarvis_log_panel_test import config, socket_auth
    from jarvis_log_panel_test.services import log_streamer, tool_discovery
    from jarvis_log_panel_test.sockets.chat import ChatHandler

    monkeypatch.setattr(log_streamer, "JARVIS_ROOT", tmp_path)
    monkeypatch.setattr(log_streamer, "datetime", Clock)
    monkeypatch.setattr(config, "get_sound_effects_default", lambda mode: False)
    monkeypatch.setitem(sys.modules, "jarvis_log_panel_test.app",
                        SimpleNamespace(get_startup_mode=lambda: "local"))
    monkeypatch.setattr(tool_discovery, "get_tool_service",
                        lambda mode: SimpleNamespace(get_tool_count=lambda: 0))
    monkeypatch.setattr(socket_auth, "is_auth_enabled", lambda: False)
    app = Flask(__name__)
    socket = socket_auth.AuthenticatedSocketIO(app, async_mode="threading")
    streamer = ChatHandler(socket)._log_streamer
    # Advance the actual reader explicitly instead of relying on poll timing.
    monkeypatch.setattr(streamer, "_tail_files", lambda: None)
    clients = []

    def connect():
        client = socket.test_client(app)
        clients.append(client)
        client.get_received()
        return client

    def append(source, item, day="2026-12-02"):
        path = streamer._get_log_path(source, day)
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("ab") as log:
            log.write(item if isinstance(item, bytes) else (json.dumps(item) + "\n").encode())

    def poll(source, day="2026-12-02"):
        streamer._poll(source, day)

    yield SimpleNamespace(connect=connect, append=append, poll=poll, streamer=streamer)
    streamer.stop()
    for client in clients:
        if client.is_connected():
            client.disconnect()


def receive(client, event):
    events = client.get_received()
    assert [e["name"] for e in events] == [event]
    return events[0]["args"][0]


def subscribe(client, sources, after=None, event="logs:subscribe"):
    client.emit(event, {"sources": sources, "after": after or {}})
    return receive(client, "logs:subscribed")


def test_first_open_then_live_and_catchup_without_duplicates(panel):
    client = panel.connect()
    panel.append("tool", {"timestamp": "2026-12-01T23:59:59", "tool": "before_midnight"},
                 day="2026-12-01")
    panel.append("llm", {"timestamp": "2026-12-02T00:00:01", "model": "test", "extra": "raw-only"})
    panel.append("tool", b'invalid\nnull\n{"tool":"unfinished"')
    panel.append("feedback", {"rating": 4, "query": "unselected"})
    assert not client.get_received()

    snapshot = subscribe(client, ["llm", "tool", "not-a-source"])
    history = snapshot["history"]
    assert [row["source"] for row in history] == ["tool", "llm"]
    assert history[0]["details"]["tool"] == "before_midnight"
    assert "raw-only" not in json.dumps(history)
    panel.poll("tool")
    panel.poll("llm")
    assert not client.get_received()

    panel.append("tool", b'}\n')
    panel.poll("tool")
    live = receive(client, "logs:entry")
    assert live["details"]["tool"] == "unfinished"
    assert "raw" not in live
    client.emit("logs:unsubscribe")
    receive(client, "logs:unsubscribed")
    panel.append("tool", {"tool": "while_closed"})
    panel.poll("tool")
    assert not client.get_received()

    after = {**snapshot["cursors"], "tool": live["cursor"]}
    missed = subscribe(client, ["tool", "llm"], after)
    assert [row["details"]["tool"] for row in missed["history"]] == ["while_closed"]
    client.disconnect()
    assert subscribe(panel.connect(), ["llm", "tool"], missed["cursors"])["history"] == []


def test_history_is_bounded_and_filters_are_socket_local(panel):
    first, second = panel.connect(), panel.connect()
    panel.streamer.HISTORY_LIMIT = 2
    panel.append("tool", {"tool": "oldest"})
    panel.append("tool", {"tool": "repeated"})
    panel.append("tool", {"tool": "repeated"})
    history = subscribe(first, ["tool"])["history"]
    assert [r["details"]["tool"] for r in history] == ["repeated", "repeated"]
    panel.append("tool", {"tool": "in_flight"})
    assert subscribe(second, ["tool"])["history"] == history
    assert not first.get_received()
    panel.poll("tool")
    for client in (first, second):
        assert receive(client, "logs:entry")["details"]["tool"] == "in_flight"

    panel.append("opencode", {"event": "starting", "session_id": None})
    history = subscribe(second, ["opencode"], event="logs:set_sources")["history"]
    assert history[0]["source"] == "opencode"
    panel.append("tool", {"tool": "first_only"})
    panel.poll("tool")
    assert receive(first, "logs:entry")["details"]["tool"] == "first_only"
    panel.append("opencode", {"event": "ready"})
    panel.poll("opencode")
    assert receive(second, "logs:entry")["details"]["event"] == "ready"
    assert not first.get_received()


def test_byte_bound_missing_file_and_new_day(panel):
    client = panel.connect()
    panel.streamer.HISTORY_BYTES = 64
    panel.append("llm", {"model": "large", "body": "x" * 4000})
    panel.append("llm", {"model": "small"})
    history = subscribe(client, ["llm", "workflow"])["history"]
    assert [row["details"]["model"] for row in history] == ["small"]
    panel.append("workflow", {"workflow_id": "first"})
    panel.poll("workflow")
    assert receive(client, "logs:entry")["details"]["workflow_id"] == "first"
    panel.append("workflow", {"workflow_id": "tomorrow"}, day="2026-12-03")
    panel.poll("workflow", "2026-12-03")
    assert receive(client, "logs:entry")["details"]["workflow_id"] == "tomorrow"


def test_reopen_does_not_backfill_older_rows_from_a_quieter_source(panel):
    client = panel.connect()
    panel.streamer.HISTORY_LIMIT = 1
    panel.append("llm", {"model": "quiet", "timestamp": "2026-12-02T10:00:00"})
    panel.append("tool", {"tool": "latest", "timestamp": "2026-12-02T10:00:01"})
    snapshot = subscribe(client, ["llm", "tool"])
    assert [row["source"] for row in snapshot["history"]] == ["tool"]
    client.emit("logs:unsubscribe")
    receive(client, "logs:unsubscribed")
    assert subscribe(client, ["llm", "tool"], snapshot["cursors"])["history"] == []


def test_filter_change_does_not_replay_rows_delivered_while_request_was_in_flight(panel):
    client = panel.connect()
    initial = subscribe(client, ["tool"])
    panel.append("tool", {"tool": "live", "result": {"ok": False, "error": {"code": 42}}})
    panel.poll("tool")
    assert "42" in receive(client, "logs:entry")["title"]
    panel.append("feedback", {"query": {}, "rating": 4})
    panel.append("feedback", {"query": "test", "rating": None})
    updated = subscribe(client, ["tool", "feedback"], initial["cursors"], "logs:set_sources")
    assert [row["source"] for row in updated["history"]] == ["feedback"]
    assert list(updated["cursors"]) == ["feedback"]
