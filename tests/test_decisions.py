"""Wire, configuration, and output contracts for the shared decisions client."""

import json
import time
from concurrent.futures import Future
from queue import SimpleQueue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import decisions
import pytest
import requests
from config_loader import config_scope, get_active_config_mode
from decisions import (
    DecisionAnswer,
    DecisionDisabled,
    DecisionError,
    DecisionOption,
    DecisionQuestion,
    decide,
    decisions_enabled,
    decisions_warmup_enabled,
    warm_ollama_decisions,
)
from llm_logger import LLMLogger
from model_catalog import DECISION_MODEL_CATALOG, get_default_decision_model

QUESTIONS = (
    DecisionQuestion(
        name="delivery",
        instructions="Which delivery did the request choose?",
        kind="choice",
        choices=(DecisionOption("origin", "Original speaker"), DecisionOption("silent", "No speech")),
    ),
    DecisionQuestion(name="complete", instructions="Has this request completed?", kind="predicate"),
    DecisionQuestion(
        name="urgency", instructions="How urgent is the request?", kind="score",
        levels=("Routine", "Soon", "Urgent"),
    ),
)
OLLAMA_REPLIES = {
    "delivery": {
        "type": "choice",
        "choice": "silent",
        "probabilities": {"origin": 0.01, "silent": 0.99},
        "confidence": 0.92,
    },
    "complete": {"type": "noul", "noul": 0.2},
    "urgency": {
        "type": "score",
        "score": 1.3,
        "legend": {"0": "Routine", "1": "Soon", "2": "Urgent"},
        "probabilities": {"0": 0.1, "1": 0.5, "2": 0.4},
        "confidence": 0.25,
    },
}
OPENAI_REPLIES = [
    {
        "type": "score",
        "name": "urgency",
        "score": 1.3,
        "probabilities": [
            {"value": 0, "label": "Routine", "probability": 0.1},
            {"value": 1, "label": "Soon", "probability": 0.5},
            {"value": 2, "label": "Urgent", "probability": 0.4},
        ],
        "confidence": 0.25,
    },
    {
        "type": "choice",
        "name": "delivery",
        "choice": "silent",
        "probabilities": [{"value": "origin", "probability": 0.01}, {"value": "silent", "probability": 0.99}],
        "confidence": 0.92,
    },
    {"type": "predicate", "name": "complete", "probability": 0.2},
]
EXPECTED = {
    "delivery": DecisionAnswer(choice="silent", probabilities={"origin": 0.01, "silent": 0.99}, confidence=0.92),
    "complete": DecisionAnswer(probability=0.2),
    "urgency": DecisionAnswer(score=1.3, probabilities={"0": 0.1, "1": 0.5, "2": 0.4}, confidence=0.25),
}


def _response(data=None, *, status=200, raw=None):
    response = requests.Response()
    response.status_code = status
    response._content = raw if raw is not None else json.dumps(data).encode()
    response._content_consumed = True
    return response


@pytest.fixture(autouse=True)
def call_log(monkeypatch, tmp_path):
    logger = LLMLogger(str(tmp_path / "llm-logs"))
    monkeypatch.setattr(decisions, "get_logger", lambda _mode: logger)
    return logger


@pytest.fixture
def record_post(monkeypatch):
    calls = []

    def install(data=None, *, status=200, raw=None):
        def send(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return _response(data, status=status, raw=raw)

        monkeypatch.setattr(decisions, "http_request", send)
        return calls

    return install


@pytest.mark.parametrize("mode", ["cloud", "local"])
def test_ollama_native_wire_contract_and_output(mode, record_post):
    calls = record_post({"answers": OLLAMA_REPLIES})
    with config_scope(mode, overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_MODEL": "",
        "JARVIS_DECISIONS_OLLAMA_URL": "",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "",
        "JARVIS_DECISIONS_TIMEOUT_SECONDS": "10",
        "OLLAMA_BASE_URL": "http://primary.example:11434,http://secondary.example:11434",
        "OLLAMA_API_KEY": "unrelated-cloud-key",
        "OLLAMA_CLOUD_MODEL": "unrelated-chat-model",
    }):
        assert decide("Check the result silently", QUESTIONS, mode=mode) == EXPECTED

    [(method, url, options)] = calls
    assert method == "POST"
    assert url == "http://primary.example:11434/v1/systemone"
    assert options["proxy_policy"] == "off"
    assert options["headers"] == {}
    assert options["allow_redirects"] is False
    assert options["timeout"][0] == 3
    assert options["timeout"][1] == pytest.approx(10, abs=0.1)
    assert options["json"] == {
        "model": "tev1:0.8b",
        "state": "Check the result silently",
        "keep_alive": "30m",
        "questions": {
            "delivery": {
                "type": "choice",
                "instructions": QUESTIONS[0].instructions,
                "criteria": {"origin": "Original speaker", "silent": "No speech"},
            },
            "complete": {"type": "noul", "instructions": QUESTIONS[1].instructions},
            "urgency": {
                "type": "score", "instructions": QUESTIONS[2].instructions,
                "criteria": ["Routine", "Soon", "Urgent"],
            },
        },
    }


@pytest.mark.parametrize("mode", ["cloud", "local"])
def test_openai_decisions_wire_contract_and_output(mode, record_post, call_log):
    calls = record_post({
        "answers": OPENAI_REPLIES,
        "usage": {
            "input_tokens": 42,
            "output_tokens": 0,
            "total_tokens": 42,
            "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 8},
            "output_tokens_details": {"reasoning_tokens": 0},
            "unknown": "private provider payload",
        },
    })
    with config_scope(mode, overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "openai",
        "JARVIS_DECISIONS_MODEL": "",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "0",
        "OPENAI_API_KEY": "fixture-key",
        "OPENAI_MODEL": "unrelated-chat-model",
    }):
        answers = decide("Check the result silently", QUESTIONS)
        assert answers == EXPECTED
        assert tuple(answers) == ("delivery", "complete", "urgency")

    [(method, url, options)] = calls
    assert method == "POST"
    assert url == "https://api.openai.com/v1/decisions"
    assert options["headers"] == {"Authorization": "Bearer fixture-key"}
    assert options["json"] == {
        "model": "gpt-6-luna",
        "input": "Check the result silently",
        "questions": [
            {
                "name": "delivery", "type": "choice", "instructions": QUESTIONS[0].instructions,
                "choices": [
                    {"value": "origin", "description": "Original speaker"},
                    {"value": "silent", "description": "No speech"},
                ],
            },
            {"name": "complete", "type": "predicate", "instructions": QUESTIONS[1].instructions},
            {
                "name": "urgency", "type": "score", "instructions": QUESTIONS[2].instructions,
                "levels": [{"label": "Routine"}, {"label": "Soon"}, {"label": "Urgent"}],
            },
        ],
    }
    [entry] = call_log.get_recent_logs()
    assert entry["provider"] == "openai"
    assert entry["model"] == "gpt-6-luna"
    assert entry["mode"] == mode
    assert entry["prompt_type"] == "decisions"
    assert entry["success"] is True
    assert entry["duration_ms"] >= 0
    assert entry["user_query"] is None
    assert entry["messages_count"] == 0
    assert entry["input_tokens"] == entry["total_tokens"] == 42
    assert entry["output_tokens"] == entry["reasoning_tokens"] == 0
    assert entry["cached_input_tokens"] == 5
    assert entry["cache_creation_tokens"] == 8
    assert entry["cost_usd"] is None
    serialized = json.dumps(entry)
    for value in ("Check the result silently", "fixture-key", "private provider payload", "No speech"):
        assert value not in serialized


def test_explicit_mode_selects_its_own_provider_without_leaking_scope(record_post, monkeypatch, tmp_path):
    import config_loader

    config = tmp_path / "config"
    config.mkdir()
    (config / "cloud.env").write_text("JARVIS_DECISIONS_ENABLED=false\nJARVIS_DECISIONS_PROVIDER=ollama\n")
    (config / "local.env").write_text(
        "JARVIS_DECISIONS_ENABLED=true\nJARVIS_DECISIONS_PROVIDER=openai\nOPENAI_API_KEY=fixture-local-key\n"
    )
    monkeypatch.setattr(config_loader, "get_project_root", lambda: tmp_path)
    calls = record_post({"answers": [OPENAI_REPLIES[1]]})

    with config_scope("cloud"):
        assert get_active_config_mode() == "cloud"
        assert not decisions_enabled()
        assert decisions_enabled(mode="local")
        assert decide("Keep this silent", QUESTIONS[:1], mode="local")["delivery"].choice == "silent"
        assert get_active_config_mode() == "cloud"

    assert calls[0][1] == "https://api.openai.com/v1/decisions"
    assert calls[0][2]["headers"] == {"Authorization": "Bearer fixture-local-key"}


def test_ollama_decision_overrides_and_catalog(record_post):
    calls = record_post({"answers": {"delivery": OLLAMA_REPLIES["delivery"]}})
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "",
        "JARVIS_DECISIONS_MODEL": "clef-flash:9b",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://decisions.example:11434/proxy/v1/",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "1h30m",
        "JARVIS_DECISIONS_TIMEOUT_SECONDS": "12",
        "OLLAMA_BASE_URL": "http://unused.example:11434",
    }):
        assert decide("Keep this silent", QUESTIONS[:1])["delivery"].choice == "silent"

    assert calls[0][1] == "http://decisions.example:11434/proxy/v1/systemone"
    assert calls[0][2]["json"]["model"] == "clef-flash:9b"
    assert calls[0][2]["json"]["keep_alive"] == "1h30m"
    assert calls[0][2]["timeout"][1] == pytest.approx(12, abs=0.1)
    assert get_default_decision_model("ollama") == "tev1:0.8b"
    assert "tev1:latest" in DECISION_MODEL_CATALOG["ollama"]["models"]
    assert get_default_decision_model("openai") == "gpt-6-luna"


@pytest.mark.parametrize(
    ("provider", "raw_answers", "questions", "error"),
    [
        ("ollama", {}, QUESTIONS[:1], "every requested question"),
        ("ollama", {"complete": {"type": "noul", "noul": True}}, QUESTIONS[1:2], "invalid probability"),
        ("ollama", {"complete": {"type": "noul", "noul": float("nan")}}, QUESTIONS[1:2], "invalid probability"),
        ("ollama", {"urgency": {"type": "score", "score": 3}}, QUESTIONS[2:], "invalid probability"),
        ("ollama", {"delivery": {"type": "choice", "choice": "invented"}}, QUESTIONS[:1], "outside"),
        ("openai", [{"name": "delivery", "type": "refusal"}], QUESTIONS[:1], "declined"),
        ("openai", [OPENAI_REPLIES[1]] * 2, QUESTIONS[:1], "duplicate answer"),
        ("openai", [{"name": "delivery", "type": "predicate"}], QUESTIONS[:1], "wrong type"),
    ],
)
def test_malformed_or_refused_responses_are_typed_failures(provider, raw_answers, questions, error, record_post):
    calls = record_post({"answers": raw_answers})
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": provider,
        "JARVIS_DECISIONS_OLLAMA_URL": "http://primary.example:11434",
        "OPENAI_API_KEY": "fixture-key",
    }), pytest.raises(DecisionError, match=error):
        decide("Example request", questions)
    assert len(calls) == 1


@pytest.mark.parametrize(("status", "raw", "message"), [
    (302, b"<redirect>", "returned HTTP 302"),
    (503, b"private provider detail", "returned HTTP 503"),
    (200, b"{broken-json}", "returned invalid JSON"),
])
def test_http_failures_are_sanitized_and_do_not_change_provider(status, raw, message, record_post, call_log):
    calls = record_post(status=status, raw=raw)
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "openai",
        "OPENAI_API_KEY": "fixture-key",
    }), pytest.raises(DecisionError, match=message) as error:
        decide("Private request", QUESTIONS[:1])
    assert len(calls) == 1
    assert "private" not in str(error.value).lower()
    assert "fixture-key" not in str(error.value)
    [entry] = call_log.get_recent_logs()
    assert entry["success"] is False
    assert entry["error"] == str(error.value)
    assert entry["total_tokens"] is None
    assert entry["cost_usd"] is None
    serialized = json.dumps(entry).lower()
    assert "private" not in serialized
    assert "fixture-key" not in serialized


def test_missing_openai_key_prevents_a_provider_call(record_post, call_log):
    calls = record_post({"answers": OPENAI_REPLIES})
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "openai",
        "OPENAI_API_KEY": "",
    }), pytest.raises(DecisionError, match="requires OPENAI_API_KEY"):
        decide("Example request", QUESTIONS[:1])
    assert calls == []
    assert call_log.get_recent_logs() == []


def test_pinned_decision_daemon_failure_does_not_use_chat_hosts_or_expose_error_detail(monkeypatch):
    calls = []

    def send(method, url, **kwargs):
        calls.append((method, url))
        raise requests.Timeout("private transport detail")

    monkeypatch.setattr(decisions, "http_request", send)
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://decisions.example:11434",
        "OLLAMA_BASE_URL": "http://primary.example:11434,http://secondary.example:11434",
    }), pytest.raises(DecisionError, match="request failed") as error:
        decide("Private request", QUESTIONS[:1])

    assert calls == [("POST", "http://decisions.example:11434/v1/systemone")]
    assert "private" not in str(error.value).lower()


@pytest.mark.parametrize(("mode", "successful_host"), [("cloud", "secondary.example"), ("local", "localhost")])
def test_decisions_tries_ollama_daemons_in_active_mode_priority_order(monkeypatch, mode, successful_host, call_log):
    calls = []
    clock = [100.0]
    monkeypatch.setattr(decisions, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def send(_method, url, **kwargs):
        calls.append((url, kwargs["deadline"], kwargs["timeout"][1]))
        if "primary.example" in url:
            clock[0] += 1
            raise requests.ConnectTimeout("host offline")
        if successful_host not in url:
            clock[0] += 1
            return _response(status=404)  # Older daemon or missing decision model.
        return _response({
            "answers": {"delivery": OLLAMA_REPLIES["delivery"]},
            "usage": {"input_tokens": 19, "output_tokens": 1},
        })

    monkeypatch.setattr(decisions, "http_request", send)
    with config_scope(mode, overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "",
        "JARVIS_DECISIONS_TIMEOUT_SECONDS": "10",
        "OLLAMA_BASE_URL": "http://primary.example:11434,http://secondary.example:11434",
    }):
        assert decide("Use the original speaker.", QUESTIONS[:1]) == {"delivery": EXPECTED["delivery"]}

    hosts = ["primary.example", "secondary.example"]
    if mode == "local":
        hosts.append("localhost")
    assert [url for url, _, _ in calls] == [f"http://{host}:11434/v1/systemone" for host in hosts]
    budgets = [budget for _, _, budget in calls]
    assert budgets == pytest.approx([10, 9] if mode == "cloud" else [10, 9, 8])
    assert {deadline for _, deadline, _ in calls} == {110}
    [entry] = call_log.get_recent_logs()
    assert entry["success"] is True
    assert entry["provider"] == "ollama"
    assert entry["mode"] == mode
    assert entry["input_tokens"] == 19
    assert entry["output_tokens"] == 1
    assert entry["total_tokens"] == 20
    assert entry["cost_usd"] is None


def test_decisions_stops_on_a_terminal_request_error(record_post):
    calls = record_post(status=400)
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "",
        "OLLAMA_BASE_URL": "http://primary.example:11434,http://secondary.example:11434",
    }), pytest.raises(DecisionError, match="HTTP 400"):
        decide("Use the original speaker.", QUESTIONS[:1])

    assert len(calls) == 1


def test_duplicate_questions_fail_before_any_provider_call(record_post):
    calls = record_post({"answers": OLLAMA_REPLIES})
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
    }), pytest.raises(DecisionError, match="must be unique"):
        decide("Example request", (QUESTIONS[0], QUESTIONS[0]))
    assert calls == []


@pytest.mark.parametrize("value", [None, "", "false"])
def test_decisions_are_opt_in_and_disabled_before_provider_resolution(
    value, record_post, monkeypatch, tmp_path, call_log,
):
    import config_loader

    config = tmp_path / "config"
    config.mkdir()
    settings = "JARVIS_DECISIONS_PROVIDER=unavailable\n"
    if value is not None:
        settings += f"JARVIS_DECISIONS_ENABLED={value}\n"
    (config / "cloud.env").write_text(settings)
    monkeypatch.setattr(config_loader, "get_project_root", lambda: tmp_path)
    monkeypatch.delenv("JARVIS_DECISIONS_ENABLED", raising=False)
    monkeypatch.delenv("JARVIS_OVERRIDE_JARVIS_DECISIONS_ENABLED", raising=False)
    calls = record_post({"answers": OLLAMA_REPLIES})

    assert not decisions_enabled(mode="cloud")
    with pytest.raises(DecisionDisabled, match="JARVIS_DECISIONS_ENABLED=true"):
        decide("Example request", QUESTIONS, mode="cloud")
    assert calls == []
    assert call_log.get_recent_logs() == []


def test_usage_ignores_unsupported_values_and_keeps_reported_zero(record_post, call_log):
    record_post({
        "answers": {"delivery": OLLAMA_REPLIES["delivery"]},
        "usage": {"input_tokens": True, "output_tokens": 0, "total_tokens": "42"},
    })
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://primary.example:11434",
    }):
        assert decide("Use the original speaker.", QUESTIONS[:1]) == {"delivery": EXPECTED["delivery"]}

    [entry] = call_log.get_recent_logs()
    assert entry["input_tokens"] is None
    assert entry["output_tokens"] == 0
    assert entry["total_tokens"] is None


def test_stalled_host_leaves_time_to_try_fallback(monkeypatch):
    release_stalled_host = Event()
    attempted = []

    def send(_method, url, **kwargs):
        attempted.append((url, kwargs["deadline"], time.monotonic(), kwargs["requester"].__self__))
        if "primary.example" in url:
            # Even if a transport cannot be interrupted while connecting,
            # the interactive caller must retain its time for the fallback.
            release_stalled_host.wait(3)
            raise requests.ConnectTimeout("private transport detail")
        return _response({"answers": {"delivery": OLLAMA_REPLIES["delivery"]}})

    monkeypatch.setattr(decisions, "http_request", send)
    try:
        with config_scope("cloud", overrides={
            "JARVIS_DECISIONS_ENABLED": "true",
            "JARVIS_DECISIONS_PROVIDER": "ollama",
            "JARVIS_DECISIONS_OLLAMA_URL": "",
            "JARVIS_DECISIONS_TIMEOUT_SECONDS": "1",
            "OLLAMA_BASE_URL": "http://primary.example:11434,http://secondary.example:11434",
        }):
            assert decide("Keep this silent", QUESTIONS[:1]) == {"delivery": EXPECTED["delivery"]}
    finally:
        release_stalled_host.set()
    primary, secondary = attempted
    assert "primary.example" in primary[0]
    assert "secondary.example" in secondary[0]
    assert secondary[1] == primary[1]
    assert secondary[2] - primary[2] == pytest.approx(0.5, abs=0.15)
    assert secondary[2] < secondary[1]
    assert primary[3].cancelled.is_set()
    assert not secondary[3].cancelled.is_set()


@pytest.mark.parametrize(("primary_latency", "backup_latency", "backup_outcome", "winner", "expected_ms"), [
    (8.54, 12.49, "valid", "primary", 8540),
    (20, 0.4, "valid", "backup", 5400),
    (8.54, 0.2, "terminal", "primary", 8540),
    (8.54, 0.2, "invalid", "primary", 8540),
    (12, 12, "valid", None, 10000),
])
def test_staggered_failover_replays_cold_and_stalled_hosts(
    monkeypatch, call_log, primary_latency, backup_latency, backup_outcome, winner, expected_ms,
):
    now = 0.0
    timeline = []
    starts = []
    ready = SimpleQueue()

    class ReplayQueue:
        def put(self, future):
            ready.put(future)

        def get(self, *, timeout):
            nonlocal now
            if ready.empty():
                wake_at = now + timeout
                when, future, result = min(timeline, key=lambda entry: entry[0], default=(float("inf"), None, None))
                if when <= wake_at:
                    timeline.remove((when, future, result))
                    now = when
                    if isinstance(result, DecisionError):
                        future.set_exception(result)
                    else:
                        future.set_result(result)
                else:
                    now = wake_at
            return ready.get_nowait()

    def start(url, _payload, deadline):
        future = Future()
        transport = SimpleNamespace(cancel=Mock())
        primary = "primary.example" in url
        starts.append((now, deadline, transport))
        answer = OLLAMA_REPLIES["delivery"] if primary else {"type": "choice", "choice": "origin"}
        result = {
            "answers": {"delivery": answer},
            "usage": {"input_tokens": 13 if primary else 29, "output_tokens": 1},
        }
        if not primary and backup_outcome == "terminal":
            result = DecisionError("ollama Decisions returned HTTP 400.")
        elif not primary and backup_outcome == "invalid":
            result["answers"] = {}
        latency = primary_latency if primary else backup_latency
        timeline.append((now + latency, future, result))
        return future, transport

    monkeypatch.setattr(decisions, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(decisions, "SimpleQueue", ReplayQueue)
    monkeypatch.setattr(decisions, "_start_ollama_host", start)
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "",
        "JARVIS_DECISIONS_TIMEOUT_SECONDS": "10",
        "OLLAMA_BASE_URL": "http://primary.example:11434,http://backup.example:11434",
    }):
        if winner is None:
            with pytest.raises(DecisionError, match="timed out"):
                decide("Keep this silent", QUESTIONS[:1])
        else:
            result = decide("Keep this silent", QUESTIONS[:1])
            assert result["delivery"].choice == ("silent" if winner == "primary" else "origin")

    assert [(started, deadline) for started, deadline, _ in starts] == [(0, 10), (5, 10)]
    assert [transport.cancel.call_count for _, _, transport in starts] == [
        0 if winner == "primary" else 1,
        1 if backup_outcome == "valid" and winner != "backup" else 0,
    ]
    [entry] = call_log.get_recent_logs()
    assert entry["duration_ms"] == expected_ms
    assert entry["success"] is (winner is not None)
    assert entry["input_tokens"] == {"primary": 13, "backup": 29, None: None}[winner]
    assert entry["cost_usd"] is None


@pytest.mark.parametrize(("configured", "wire"), [("0", 0), ("0h0.0m", 0), ("3600", 3600), ("0.5", 0.5), ("-1", -1)])
def test_interactive_ollama_keep_alive(configured, wire, record_post):
    calls = record_post({"answers": {"delivery": OLLAMA_REPLIES["delivery"]}})
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://primary.example:11434",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": configured,
    }):
        decide("Keep this silent", QUESTIONS[:1])
    assert calls[0][2]["json"]["keep_alive"] == wire


@pytest.mark.parametrize("skip_settings", [
    {"JARVIS_DECISIONS_ENABLED": "false"},
    {"JARVIS_DECISIONS_PROVIDER": "openai"},
    {"JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "0"},
    {"JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "0h0m"},
    {"JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "-0.000"},
    {"JARVIS_DECISIONS_MODEL": "clef:cloud"},
    {"JARVIS_DECISIONS_MODEL": "choice:large-cloud"},
    {"JARVIS_DECISIONS_OLLAMA_URL": "https://ollama.com:443/v1/"},
])
def test_ineligible_warmups_are_inert(skip_settings, record_post, call_log):
    calls = record_post()
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_MODEL": "tev1:0.8b",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://primary.example:11434",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "30m",
        "JARVIS_DECISIONS_WARMUP_ENABLED": "true",
        **skip_settings,
    }):
        assert not decisions_warmup_enabled()
        assert warm_ollama_decisions() == ()
    assert calls == []
    assert call_log.get_recent_logs() == []


def test_manual_warmup_respects_pin_and_ignores_startup_toggle(record_post):
    calls = record_post({"answers": {"warmup": {"type": "choice", "choice": "yes"}}})
    with config_scope("local", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_MODEL": "tev1:latest",
        "JARVIS_DECISIONS_OLLAMA_URL": "http://pinned.example:11434",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "30m",
        "JARVIS_DECISIONS_WARMUP_ENABLED": "false",
        "JARVIS_DECISIONS_WARMUP_TIMEOUT_SECONDS": "17",
        "JARVIS_DECISIONS_TIMEOUT_SECONDS": "1",
        "OLLAMA_BASE_URL": "http://ignored.example:11434",
    }):
        assert not decisions_warmup_enabled(mode="local")
        [result] = warm_ollama_decisions(mode="local")
    assert result.host_index == 1
    assert result.success
    assert result.error is None
    [(_, url, options)] = calls
    assert url == "http://pinned.example:11434/v1/systemone"
    assert options["json"] == {
        "model": "tev1:latest",
        "state": "An apple is a fruit.",
        "keep_alive": "30m",
        "questions": {
            "warmup": {
                "type": "choice",
                "instructions": "Is an apple a fruit?",
                "criteria": {"yes": "It is a fruit.", "no": "It is not a fruit."},
            },
        },
    }
    assert options["timeout"][1] == pytest.approx(17, abs=0.1)
    assert options["headers"] == {}


@pytest.mark.parametrize("startup_setting", ["", "true"])
def test_warmup_concurrently_contacts_each_eligible_daemon_and_sanitizes_outcomes(
    monkeypatch, call_log, startup_setting,
):
    secondary_started = Event()
    observed = []

    def send(_method, url, **kwargs):
        observed.append((url, kwargs["timeout"][1], get_active_config_mode()))
        if "primary.example" in url:
            assert secondary_started.wait(timeout=2), "A stalled daemon must not block a later warm-up"
            return _response(status=503, raw=b"private upstream detail")
        secondary_started.set()
        return _response({
            "answers": {"warmup": {"type": "choice", "choice": "yes"}},
            "usage": {"input_tokens": 15, "output_tokens": 1},
        })

    monkeypatch.setattr(decisions, "http_request", send)
    with config_scope("cloud", overrides={
        "JARVIS_DECISIONS_ENABLED": "true",
        "JARVIS_DECISIONS_PROVIDER": "ollama",
        "JARVIS_DECISIONS_OLLAMA_URL": "",
        "JARVIS_DECISIONS_MODEL": "tev1:0.8b",
        "JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE": "30m",
        "JARVIS_DECISIONS_WARMUP_ENABLED": startup_setting,
        "JARVIS_DECISIONS_WARMUP_TIMEOUT_SECONDS": "45",
        "OLLAMA_BASE_URL": "http://primary.example:11434,https://ollama.com/v1,http://secondary.example:11434",
    }):
        assert decisions_warmup_enabled(mode="cloud")
        assert observed == []
        first, later = warm_ollama_decisions(mode="cloud")

    assert first.host_index == 1
    assert not first.success
    assert first.error == "ollama Decisions returned HTTP 503."
    assert later.host_index == 3
    assert later.success
    assert later.error is None
    assert {url for url, _, _ in observed} == {
        "http://primary.example:11434/v1/systemone", "http://secondary.example:11434/v1/systemone",
    }
    assert all(timeout == pytest.approx(45, abs=0.1) and mode == "cloud" for _, timeout, mode in observed)
    entries = {entry["call_metadata"]["host_index"]: entry for entry in call_log.get_recent_logs()}
    assert set(entries) == {1, 3}
    assert all(entry["prompt_type"] == "decisions_warmup" and entry["cost_usd"] is None for entry in entries.values())
    assert entries[1]["error"] == first.error
    assert entries[3]["total_tokens"] == 16
    serialized = json.dumps(entries)
    assert "private upstream detail" not in serialized
    assert "primary.example" not in serialized
    assert "An apple is a fruit." not in serialized
