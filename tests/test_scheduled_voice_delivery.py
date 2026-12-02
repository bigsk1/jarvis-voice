"""Voice destination resolution, task persistence, and deferred delivery."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import config_loader
import decisions
import pytest
import voice_delivery

from api.managers.scheduled_task_manager import ScheduledTaskManager
from services import scheduled_task_runner as runner
from skills import schedule_task


@pytest.fixture
def task_store(tmp_path, monkeypatch):
    manager = object.__new__(ScheduledTaskManager)
    manager.db = SimpleNamespace(db_path=str(tmp_path / "tasks.db"))
    manager.mode = "cloud"
    manager._ensure_tables()
    monkeypatch.setattr(schedule_task, "ScheduledTaskManager", lambda mode=None: manager)
    return manager


@pytest.fixture
def configured_echo(tmp_path, monkeypatch):
    key_file = tmp_path / "test.key"
    key_file.write_text("test-key")
    settings = {
        "JARVIS_ECHO_SPEAKERS": json.dumps({
            "living_room": {"name": "Living room", "address": "192.0.2.7", "key_file": str(key_file)},
        }),
        "JARVIS_SATELLITE_HOST": "192.0.2.1",
    }
    monkeypatch.setattr(voice_delivery, "get_config_value", settings.get)
    return key_file


@pytest.mark.parametrize(
    ("origin", "utterance", "intent", "speaker"),
    [
        ("native", "Give me the weather in ten minutes.", "origin", "native"),
        ("living_room", "In an hour check Bitcoin.", "origin", "living_room"),
        ("living_room", "In an hour check Bitcoin and tell me in the office.", "native", "native"),
        ("living_room", "Call Boss Test in an hour. I'll read the result on Canvas.", "silent", "silent"),
    ],
)
def test_schedule_saves_the_decision_and_does_not_execute_it_now(
    task_store, configured_echo, capsys, monkeypatch, origin, utterance, intent, speaker,
):
    provider = Mock(return_value={
        "delivery": decisions.DecisionAnswer(choice=intent, probabilities={intent: 0.95}),
    })
    monkeypatch.setattr(decisions, "decide", provider)
    monkeypatch.setattr(decisions, "decisions_enabled", lambda: True)
    with voice_delivery.voice_delivery_context(origin, utterance):
        value = voice_delivery.export_voice_delivery_context()
    monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, value)
    params = {"action": "create", "task_type": "query", "when": "in one hour",
              "name": "Voice check", "query": "Run the requested action."}
    monkeypatch.setattr(sys, "argv", ["schedule_task.py", json.dumps(params)])

    schedule_task.main()

    receipt = json.loads(capsys.readouterr().out)
    task = task_store.get_task(receipt["data"]["task_id"])
    assert receipt["data"]["voice_delivery"] == speaker
    assert json.loads(task["metadata"])["voice_delivery"] == speaker
    assert json.loads(task["task_payload"])["query"] == params["query"]
    assert task_store.list_runs(task["id"]) == []
    evidence, (question,) = provider.call_args.args
    assert json.loads(evidence)["request"] == utterance
    assert {item.value for item in question.choices} == {"origin", "native", "living_room", "silent", "clarify"}
    assert str(configured_echo) not in evidence


@pytest.mark.parametrize("voice_request", [True, False])
def test_scheduled_location_comes_from_voice_context_and_survives_metadata_edits(
    task_store, monkeypatch, capsys, voice_request,
):
    location = {"location": "Eugene, Oregon", "postal_code": "97401"}
    if voice_request:
        monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, json.dumps({
            "origin": "living_room", "request": "Check the weather later. No speech.",
            "recent": [], "location_defaults": location,
        }))
    else:
        monkeypatch.delenv(voice_delivery.VOICE_DELIVERY_ENV, raising=False)
    forged_location = {"location": "Portland, Oregon", "postal_code": "97201"}
    params = {
        "action": "create", "task_type": "query", "when": "in one hour",
        "name": "Weather check", "query": "Check the weather",
        "delivery": {"mode": "silent"}, "metadata": {"voice_location": forged_location},
    }
    monkeypatch.setattr(sys, "argv", ["schedule_task.py", json.dumps(params)])
    schedule_task.main()
    task_id = json.loads(capsys.readouterr().out)["data"]["task_id"]
    task = task_store.get_task(task_id)
    assert task is not None
    metadata = json.loads(task["metadata"])
    assert metadata["voice_delivery"] == "silent"
    assert metadata.get("voice_location") == (location if voice_request else None)

    assert task_store.update_task(
        task_id, metadata={"voice_delivery": "native", "voice_location": forged_location},
    )
    task = task_store.get_task(task_id)
    assert task is not None
    metadata = json.loads(task["metadata"])
    assert metadata["voice_delivery"] == "native"
    assert metadata.get("voice_location") == (location if voice_request else None)


def test_unknown_explicit_room_is_clarified_before_saving(task_store, configured_echo, capsys, monkeypatch):
    params = {"action": "create", "task_type": "query", "when": "in ten minutes",
              "name": "Weather", "query": "Check the weather",
              "delivery": {"mode": "speaker", "speaker": "garage"}}
    monkeypatch.setattr(sys, "argv", ["schedule_task.py", json.dumps(params)])
    with pytest.raises(SystemExit):
        schedule_task.main()
    reply = json.loads(capsys.readouterr().out)
    assert reply["error_code"] == "invalid_voice_delivery"
    assert reply["retry_safe"] is False
    assert "office" in reply["speech"] and "Living room" in reply["speech"]
    assert reply["speech"].endswith("?")
    assert task_store.list_tasks() == []


def test_delivery_override_and_legacy_default(configured_echo, monkeypatch):
    model = Mock(side_effect=AssertionError("no classification should run"))
    monkeypatch.setattr(decisions, "decide", model)
    assert voice_delivery.speaker_for_echo("::ffff:192.0.2.7") == "living_room"
    assert voice_delivery.resolve_voice_delivery() is None
    assert voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "Office"}) == "native"
    assert voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "the living room speaker"}) == "living_room"
    assert voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "Living room Echo"}) == "living_room"
    with pytest.raises(voice_delivery.VoiceDeliveryError):
        voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "office Echo"})
    assert voice_delivery.resolve_voice_delivery({"mode": "silent"}) == "silent"
    assert model.call_count == 0


def test_disabled_decisions_uses_origin_without_network(configured_echo, monkeypatch, capsys):
    model = Mock(side_effect=AssertionError("no classification should run"))
    monkeypatch.setattr(decisions, "decide", model)
    monkeypatch.setattr(decisions, "decisions_enabled", lambda: False)
    with voice_delivery.voice_delivery_context("living_room", "Check the weather in one hour."):
        value = voice_delivery.export_voice_delivery_context()
    monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, value)
    assert voice_delivery.resolve_voice_delivery() == "living_room"
    assert voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "Office"}) == "native"
    assert voice_delivery.resolve_voice_delivery({"mode": "silent"}) == "silent"
    model.assert_not_called()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("answer", [
    decisions.DecisionError("private provider detail"),
    decisions.DecisionDisabled("decisions disabled"),
    decisions.DecisionAnswer(choice="silent", probabilities={"silent": 0.79}, confidence=0.95),
    decisions.DecisionAnswer(choice="silent", confidence=0.95),
])
def test_enabled_decisions_preserves_default_on_failure_or_weak_override(configured_echo, monkeypatch, capsys, answer):
    monkeypatch.setattr(decisions, "decisions_enabled", lambda: True)
    if isinstance(answer, decisions.DecisionError):
        model = Mock(side_effect=answer)
    else:
        model = Mock(return_value={"delivery": answer})
    monkeypatch.setattr(decisions, "decide", model)
    with voice_delivery.voice_delivery_context("living_room", "Check the weather in one hour."):
        monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, voice_delivery.export_voice_delivery_context())
    assert voice_delivery.resolve_voice_delivery() == "living_room"
    model.assert_called_once()
    output = capsys.readouterr()
    assert output.out == ""
    if type(answer) is decisions.DecisionError:
        assert output.err == "Voice delivery decision failed. Using the default speaker.\n"
    else:
        assert output.err == ""


def test_unregistered_echo_defaults_to_native_and_allows_overrides(configured_echo, monkeypatch):
    monkeypatch.setattr(decisions, "decisions_enabled", lambda: False)
    origin = voice_delivery.speaker_for_echo("192.0.2.8")
    assert origin == voice_delivery.UNCONFIGURED_ECHO
    with voice_delivery.voice_delivery_context(origin, "Remind me in one hour."):
        monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, voice_delivery.export_voice_delivery_context())
    assert voice_delivery.resolve_voice_delivery() == "native"
    assert voice_delivery.resolve_voice_delivery({"mode": "origin"}) == "native"
    assert voice_delivery.resolve_voice_delivery({"mode": "speaker", "speaker": "Living room"}) == "living_room"
    assert voice_delivery.resolve_voice_delivery({"mode": "silent"}) == "silent"


def test_unclear_speaker_requests_clarification_when_decision_is_confident(configured_echo, monkeypatch):
    monkeypatch.setattr(decisions, "decisions_enabled", lambda: True)
    monkeypatch.setattr(decisions, "decide", lambda *_: {
        "delivery": decisions.DecisionAnswer(choice="clarify", probabilities={"clarify": 0.95}),
    })
    with voice_delivery.voice_delivery_context("living_room", "Tell me in the garage in ten minutes."):
        monkeypatch.setenv(voice_delivery.VOICE_DELIVERY_ENV, voice_delivery.export_voice_delivery_context())
    with pytest.raises(voice_delivery.VoiceDeliveryError, match="office, Living room.*speaker should I use"):
        voice_delivery.resolve_voice_delivery()


@pytest.mark.parametrize("destination", ["native", "living_room", "silent"])
def test_targeted_run_quiets_progress_and_delivers_only_its_final_result(
    monkeypatch, destination,
):
    import orchestrator_v2

    class FixtureOrchestrator:
        def __init__(self, mode):
            assert mode == "cloud"
            assert config_loader.get_config_value("STATUS_UPDATES_ENABLED") == "false"
            assert config_loader.get_config_value("JARVIS_DEFAULT_LOCATION") == "Eugene, Oregon"
            assert config_loader.get_config_value("JARVIS_DEFAULT_POSTAL_CODE") == ""

        def process(self, query, **options):
            assert query == "Check weather"
            assert options["request_source"] == "scheduled"
            return {"ok": True, "speech": "It's clear."}

    monkeypatch.setattr(orchestrator_v2, "Orchestrator", FixtureOrchestrator)
    monkeypatch.setenv("STATUS_UPDATES_ENABLED", "true")
    monkeypatch.setenv("JARVIS_OVERRIDE_JARVIS_DEFAULT_POSTAL_CODE", "97201")
    speak = Mock()
    monkeypatch.setattr(runner, "speak_delivered_result", speak)
    monkeypatch.setattr(runner, "_notification_allowed", lambda _identifier: True)
    task = {"id": 29, "name": "Weather", "mode": "cloud", "task_type": "query",
            "metadata": json.dumps({
                "voice_delivery": destination, "voice_location": {"location": "Eugene, Oregon"},
            })}
    result = runner._execute_scheduled_task(task, {"query": "Check weather"})
    assert config_loader.get_config_value("JARVIS_DEFAULT_POSTAL_CODE") == "97201"
    notice = runner._deliver_scheduled_speech(task, "success", result["speech"], "2026-11-29T13:28:00")
    assert notice["result"]["ok"]
    if destination == "silent":
        speak.assert_not_called()
        assert notice["result"]["status"] == "silent"
    else:
        speak.assert_called_once_with(destination, "It's clear.", "cloud")


@pytest.mark.parametrize(("callback_host", "expected_host"), [
    (None, "192.0.2.1"),
    ("100.64.0.1", "100.64.0.1"),
    ("2001:db8:0::1", "2001:db8::1"),
])
def test_echo_tts_only_serves_the_configured_destination(
    configured_echo, monkeypatch, callback_host, expected_host,
):
    import echo_announcements
    import speech_output

    if callback_host is not None:
        settings = {
            "JARVIS_ECHO_SPEAKERS": json.dumps({
                "living_room": {
                    "name": "Living room",
                    "address": "192.0.2.7",
                    "key_file": str(configured_echo),
                    "callback_host": callback_host,
                },
            }),
            "JARVIS_SATELLITE_HOST": "192.0.2.1",
        }
        monkeypatch.setattr(voice_delivery, "get_config_value", settings.get)

    native = Mock()
    monkeypatch.setattr(speech_output, "speak_native", native)
    monkeypatch.setattr(speech_output, "synthesize_wav", lambda _text, _mode, path: path.write_bytes(b"audio"))
    transport = Mock()
    monkeypatch.setattr(echo_announcements, "play_echo_announcement", transport)
    voice_delivery.speak_delivered_result("living_room", "It's clear.", "cloud")
    native.assert_not_called()
    _, settings = transport.call_args
    assert settings["address"] == "192.0.2.7"
    assert settings["noise_psk"] == "test-key"
    assert settings["host"] == expected_host
    assert not settings["audio_path"].exists()
