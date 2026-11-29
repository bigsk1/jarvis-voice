"""Evaluate named decisions using Ollama System One or OpenAI Decisions."""

from __future__ import annotations

import time
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from config_loader import (
    config_scope,
    get_active_config_mode,
    get_bool,
    get_config_value,
    get_int,
    get_scoped_config,
)
from http_client import http_request
from llm_logger import get_logger
from model_catalog import DECISION_MODEL_CATALOG, get_default_decision_model
from ollama_utils import get_ollama_base_urls
from requests import RequestException

_OLLAMA_UNAVAILABLE_STATUS_CODES = {404, 500, 502, 503, 504}


class DecisionError(RuntimeError):
    """A decision could not be evaluated or safely interpreted."""


class DecisionDisabled(DecisionError):
    """The selected configuration has not enabled decisions."""


class _DecisionHostUnavailable(DecisionError):
    """A daemon is unreachable or unable to serve this decision."""


@dataclass(frozen=True)
class DecisionOption:
    value: str
    description: str


@dataclass(frozen=True)
class DecisionQuestion:
    name: str
    instructions: str
    kind: Literal["choice", "predicate", "score"]
    choices: tuple[DecisionOption, ...] = ()
    levels: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionAnswer:
    choice: str | None = None
    probability: float | None = None
    score: float | None = None
    probabilities: dict[str, float] | None = None
    confidence: float | None = None


def _selected_config(mode: str | None) -> AbstractContextManager[object]:
    if mode is None or (get_scoped_config() is not None and mode == get_active_config_mode()):
        return nullcontext()
    return config_scope(mode)


def decisions_enabled(*, mode: str | None = None) -> bool:
    """Report whether the selected configuration opts in to decisions."""
    with _selected_config(mode):
        return get_bool("JARVIS_DECISIONS_ENABLED", False)


def decide(
    text: str,
    questions: Sequence[DecisionQuestion],
    *,
    mode: str | None = None,
) -> dict[str, DecisionAnswer]:
    """Answer named questions in the active configuration or an explicit mode.

    Choice probabilities are keyed by option, and scores by zero-based level
    index as text. Confidence is provider-reported distribution concentration.
    Callers decide which answers justify an action and handle DecisionError.
    DecisionDisabled is raised before any provider call when disabled.
    """
    with _selected_config(mode):
        if not decisions_enabled():
            raise DecisionDisabled("Decisions require JARVIS_DECISIONS_ENABLED=true.")
        return _decide(text, questions)


def _decide(text: str, questions: Sequence[DecisionQuestion]) -> dict[str, DecisionAnswer]:
    provider = (get_config_value("JARVIS_DECISIONS_PROVIDER", "") or "").strip().lower() or "ollama"
    settings = DECISION_MODEL_CATALOG.get(provider)
    if settings is None:
        raise DecisionError("JARVIS_DECISIONS_PROVIDER must be ollama or openai.")
    model = (get_config_value("JARVIS_DECISIONS_MODEL", "") or "").strip()
    model = model or get_default_decision_model(provider)
    timeout = get_int("JARVIS_DECISIONS_TIMEOUT_SECONDS", 10)
    if timeout <= 0:
        raise DecisionError("JARVIS_DECISIONS_TIMEOUT_SECONDS must be positive.")
    _validate_request(text, questions, provider)

    endpoint = settings["endpoint"]
    headers: dict[str, str] = {}
    urls = [endpoint]
    if provider == "ollama":
        override = (get_config_value("JARVIS_DECISIONS_OLLAMA_URL", "") or "").strip()
        bases = [override] if override else get_ollama_base_urls()
        urls = [_ollama_endpoint(base, endpoint) for base in bases]
        if not urls:
            raise DecisionError("No Ollama decision hosts are configured.")
        payload = {
            "model": model,
            "state": text,
            "questions": {q.name: _encode_question(q, provider) for q in questions},
        }
    else:
        key = (get_config_value("OPENAI_API_KEY", "") or "").strip()
        if not key:
            raise DecisionError("OpenAI Decisions requires OPENAI_API_KEY in the selected mode.")
        headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": model,
            "input": text,
            "questions": [_encode_question(q, provider) for q in questions],
        }

    started = time.monotonic()
    data: dict = {}
    error = "Decisions request could not be completed."
    try:
        if provider == "ollama":
            data = _request_ollama(urls, payload, timeout)
            answers = data.get("answers")
        else:
            data = _request(provider, urls[0], payload, timeout, headers=headers)
            answers = _index_openai_answers(data.get("answers"))

        if not isinstance(answers, dict) or answers.keys() != {q.name for q in questions}:
            raise DecisionError("Decisions response did not answer every requested question exactly once.")
        result = {q.name: _parse_answer(q, answers[q.name], provider) for q in questions}
        error = None
        return result
    except DecisionError as exc:
        # These errors contain local diagnostics only, with provider bodies and
        # transport exception text kept out by _request.
        error = str(exc)
        raise
    finally:
        _log_call(provider, model, data, (time.monotonic() - started) * 1000, error)


def _reported_usage(data: dict, provider: str) -> dict[str, int] | None:
    raw = data.get("usage")
    if not isinstance(raw, dict):
        return None
    counts = {key: raw.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")}
    if provider == "openai":
        input_details = raw.get("input_tokens_details")
        if isinstance(input_details, dict):
            counts["cached_input_tokens"] = input_details.get("cached_tokens")
            counts["cache_creation_tokens"] = input_details.get("cache_write_tokens")
        output_details = raw.get("output_tokens_details")
        if isinstance(output_details, dict):
            counts["reasoning_tokens"] = output_details.get("reasoning_tokens")

    usage = {key: value for key, value in counts.items() if type(value) is int and value >= 0}
    if provider == "ollama" and "total_tokens" not in usage and {"input_tokens", "output_tokens"} <= usage.keys():
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return usage or None


def _log_call(provider: str, model: str, data: dict, duration_ms: float, error: str | None) -> None:
    mode = get_active_config_mode()
    try:
        get_logger(mode).log_llm_call(
            provider=provider,
            model=model,
            prompt_type="decisions",
            messages=[],
            response_text="Decision response validated." if error is None else None,
            tool_call=None,
            usage_info=_reported_usage(data, provider),
            thinking=None,
            duration_ms=duration_ms,
            mode=mode,
            error=error,
        )
    except OSError:
        # An unavailable log file must not change the caller's outcome.
        pass


def _validate_request(text: str, questions: Sequence[DecisionQuestion], provider: str) -> None:
    if not isinstance(text, str) or not text.strip():
        raise DecisionError("Decision input must be nonempty text.")
    question_limit = 64 if provider == "ollama" else 400
    if not 1 <= len(questions) <= question_limit:
        raise DecisionError(f"{provider} Decisions requires between 1 and {question_limit} questions.")
    if any(
        not isinstance(q, DecisionQuestion) or not isinstance(q.name, str) or not q.name.strip()
        or not isinstance(q.instructions, str) or not q.instructions.strip()
        for q in questions
    ):
        raise DecisionError("Decision questions require a nonempty name and instructions.")
    if len({q.name for q in questions}) != len(questions):
        raise DecisionError("Decision question names must be unique.")

    choice_limit = 26 if provider == "ollama" else 255
    for q in questions:
        if q.kind == "choice":
            if (
                not 2 <= len(q.choices) <= choice_limit
                or any(
                    not isinstance(option, DecisionOption)
                    or not isinstance(option.value, str) or not option.value.strip()
                    or not isinstance(option.description, str)
                    for option in q.choices
                )
                or len({option.value for option in q.choices}) != len(q.choices)
                or q.levels
            ):
                raise DecisionError(f"A choice question requires 2–{choice_limit} distinct options.")
        elif q.kind == "score":
            if (
                not 2 <= len(q.levels) <= 10
                or any(not isinstance(level, str) or not level.strip() for level in q.levels)
                or q.choices
            ):
                raise DecisionError("A score question requires 2–10 ordered level descriptions.")
        elif q.kind != "predicate" or q.choices or q.levels:
            raise DecisionError("A predicate question uses instructions alone.")


def _encode_question(q: DecisionQuestion, provider: str) -> dict[str, object]:
    question: dict[str, object] = {"type": q.kind, "instructions": q.instructions}
    if provider == "openai":
        question["name"] = q.name
        if q.kind == "choice":
            question["choices"] = [{"value": c.value, "description": c.description} for c in q.choices]
        elif q.kind == "score":
            question["levels"] = [{"label": level} for level in q.levels]
    elif q.kind == "predicate":
        question["type"] = "noul"
    elif q.kind == "choice":
        question["criteria"] = {c.value: c.description for c in q.choices}
    else:
        question["criteria"] = list(q.levels)
    return question


def _request_ollama(urls: Sequence[str], payload: dict[str, object], timeout: int) -> dict:
    deadline = time.monotonic() + timeout
    # A silent host should leave time for another daemon to answer.
    socket_timeout = (min(3, timeout), timeout) if len(urls) > 1 else timeout
    for index, url in enumerate(urls):
        try:
            return _request("ollama", url, payload, socket_timeout, deadline=deadline)
        except _DecisionHostUnavailable:
            if index == len(urls) - 1 or time.monotonic() >= deadline:
                raise
    raise DecisionError("No Ollama decision hosts are configured.")


def _ollama_endpoint(base: str, endpoint: str) -> str:
    base = base.rstrip("/").removesuffix("/v1")
    try:
        url = urlsplit(base)
        if (
            url.scheme not in {"http", "https"} or not url.hostname
            or url.username is not None or url.query or url.fragment or "," in url.netloc
        ):
            raise ValueError
        _ = url.port  # Validate malformed explicit ports before sending the request.
    except ValueError:
        raise DecisionError("Ollama Decisions requires a valid daemon base URL.") from None
    return base + endpoint


def _request(
    provider: str,
    endpoint: str,
    payload: dict[str, object],
    timeout: int | tuple[int, int],
    *,
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
) -> dict:
    if deadline is None:
        deadline = time.monotonic() + (timeout[1] if isinstance(timeout, tuple) else timeout)
    try:
        with http_request(
            "POST", endpoint, json=payload, headers=headers or {}, timeout=timeout,
            proxy_policy="off" if provider == "ollama" else None,
            fallback_on_proxy_fail=False, allow_redirects=False, deadline=deadline,
        ) as response:
            if provider == "ollama" and response.status_code in _OLLAMA_UNAVAILABLE_STATUS_CODES:
                raise _DecisionHostUnavailable(f"{provider} Decisions returned HTTP {response.status_code}.")
            if not 200 <= response.status_code < 300:
                raise DecisionError(f"{provider} Decisions returned HTTP {response.status_code}.")
            try:
                data = response.json()
            except ValueError:
                raise DecisionError(f"{provider} Decisions returned invalid JSON.") from None
    except RequestException:
        raise _DecisionHostUnavailable(f"{provider} Decisions request failed.") from None
    if not isinstance(data, dict):
        raise DecisionError(f"{provider} Decisions returned an invalid response.")
    return data


def _index_openai_answers(raw: object) -> dict[str, dict]:
    if not isinstance(raw, list):
        raise DecisionError("OpenAI Decisions returned an invalid answer list.")
    indexed = {}
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in indexed:
            raise DecisionError("OpenAI Decisions returned an invalid or duplicate answer name.")
        indexed[item["name"]] = item
    return indexed


def _decision_number(raw: object, upper: int = 1) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not (0 <= raw <= upper):
        raise DecisionError("Decisions returned an invalid probability, confidence, or score.")
    return float(raw)


def _probabilities(raw: object, expected: set[str], provider: str) -> dict[str, float] | None:
    if raw is None:
        return None
    if provider == "openai" and isinstance(raw, list):
        mapped: dict[str, object] = {}
        for item in raw:
            if (
                not isinstance(item, dict)
                or type(item.get("value")) not in (str, int)
                or str(item["value"]) in mapped
            ):
                raise DecisionError("Decisions returned invalid probability labels.")
            mapped[str(item["value"])] = item.get("probability")
        raw = mapped
    if not isinstance(raw, dict) or raw.keys() != expected:
        raise DecisionError("Decisions returned invalid probability labels.")
    return {key: _decision_number(value) for key, value in raw.items()}


def _parse_answer(q: DecisionQuestion, item: object, provider: str) -> DecisionAnswer:
    kind = "noul" if provider == "ollama" and q.kind == "predicate" else q.kind
    if isinstance(item, dict) and item.get("type") == "refusal":
        raise DecisionError(f"{provider} declined to answer a decision question.")
    if not isinstance(item, dict) or item.get("type") != kind:
        raise DecisionError("Decisions returned an answer of the wrong type.")
    if q.kind == "predicate":
        key = "noul" if provider == "ollama" else "probability"
        return DecisionAnswer(probability=_decision_number(item.get(key)))

    raw_confidence = item.get("confidence")
    confidence = _decision_number(raw_confidence) if raw_confidence is not None else None
    if q.kind == "choice":
        values = {option.value for option in q.choices}
        choice = item.get("choice")
        if not isinstance(choice, str) or choice not in values:
            raise DecisionError("Decisions returned a choice outside the supplied options.")
        return DecisionAnswer(
            choice=choice, probabilities=_probabilities(item.get("probabilities"), values, provider),
            confidence=confidence,
        )

    values = {str(index) for index in range(len(q.levels))}
    return DecisionAnswer(
        score=_decision_number(item.get("score"), len(q.levels) - 1),
        probabilities=_probabilities(item.get("probabilities"), values, provider),
        confidence=confidence,
    )
