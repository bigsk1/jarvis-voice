"""Evaluate named decisions using Ollama System One or OpenAI Decisions."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager, closing, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from queue import Empty, SimpleQueue
from threading import Thread
from typing import Literal, TypeVar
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
from http_observation import SocketBudget
from llm_logger import get_logger
from model_catalog import DECISION_MODEL_CATALOG, get_default_decision_model
from ollama_utils import get_ollama_base_urls, is_ollama_cloud_direct_url, is_ollama_cloud_model
from requests import RequestException, Response

_OLLAMA_UNAVAILABLE_STATUS_CODES = {404, 500, 502, 503, 504}
_ZERO_DURATION = re.compile(r"[+-]?(?:(?:0+(?:\.0*)?|\.0+)(?:ns|us|µs|μs|ms|s|m|h))+")
_KeepAlive = str | int | float
_T = TypeVar("_T")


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


@dataclass(frozen=True)
class DecisionWarmupResult:
    host_index: int
    success: bool
    duration_ms: float
    error: str | None


_WARMUP_QUESTION = DecisionQuestion(
    name="warmup",
    instructions="Is an apple a fruit?",
    kind="choice",
    choices=(DecisionOption("yes", "It is a fruit."), DecisionOption("no", "It is not a fruit.")),
)


def _selected_config(mode: str | None) -> AbstractContextManager[object]:
    if mode is None or (get_scoped_config() is not None and mode == get_active_config_mode()):
        return nullcontext()
    return config_scope(mode)


def decisions_enabled(*, mode: str | None = None) -> bool:
    """Report whether the selected configuration opts in to decisions."""
    with _selected_config(mode):
        return get_bool("JARVIS_DECISIONS_ENABLED", False)


def decisions_warmup_enabled(*, mode: str | None = None) -> bool:
    """Report whether startup should prewarm local Ollama decision models."""
    with _selected_config(mode):
        setting = (get_config_value("JARVIS_DECISIONS_WARMUP_ENABLED", "") or "").strip().lower()
        return setting in {"", "true", "1", "yes", "on"} and _ollama_warmup_config() is not None


def warm_ollama_decisions(*, mode: str | None = None) -> tuple[DecisionWarmupResult, ...]:
    """Send one synthetic request to each eligible daemon, in parallel.

    The startup-only switch does not apply to this entry point. Results are
    ordered by configured host priority and use 1-based indices. Disabled
    Decisions, cloud providers and zero keep-alive return no results.
    """
    with _selected_config(mode):
        settings = _ollama_warmup_config()
        if settings is None:
            return ()
        model, keep_alive, hosts = settings
        timeout = _positive_timeout("JARVIS_DECISIONS_WARMUP_TIMEOUT_SECONDS", 45)
        payload = _ollama_payload(model, keep_alive, "An apple is a fruit.", (_WARMUP_QUESTION,))
        jobs = [
            _start_worker(
                partial(_warm_ollama_host, index, url, payload, model, timeout),
                name="decisions-warmup",
            )
            for index, url in hosts
        ]
        return tuple(job.result() for job in jobs)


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


def _configured_provider() -> str:
    provider = (get_config_value("JARVIS_DECISIONS_PROVIDER", "") or "").strip().lower() or "ollama"
    if provider not in DECISION_MODEL_CATALOG:
        raise DecisionError("JARVIS_DECISIONS_PROVIDER must be ollama or openai.")
    return provider


def _configured_model(provider: str) -> str:
    model = (get_config_value("JARVIS_DECISIONS_MODEL", "") or "").strip()
    return model or get_default_decision_model(provider)


def _positive_timeout(key: str, default: int) -> int:
    timeout = get_int(key, default)
    if timeout <= 0:
        raise DecisionError(f"{key} must be positive.")
    return timeout


def _ollama_keep_alive() -> _KeepAlive:
    value = (get_config_value("JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE", "") or "").strip() or "30m"
    try:
        seconds = float(value)
    except ValueError:
        # Pass native Ollama duration strings through unchanged, except for
        # zero durations, which are equivalent to the numeric unload value.
        return 0 if _ZERO_DURATION.fullmatch(value) else value
    if not math.isfinite(seconds):
        raise DecisionError("JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE must be a finite number or duration.")
    return int(seconds) if seconds.is_integer() else seconds


def _ollama_urls() -> list[str]:
    override = (get_config_value("JARVIS_DECISIONS_OLLAMA_URL", "") or "").strip()
    bases = [override] if override else get_ollama_base_urls()
    return [_ollama_endpoint(base, DECISION_MODEL_CATALOG["ollama"]["endpoint"]) for base in bases]


def _ollama_warmup_config() -> tuple[str, _KeepAlive, list[tuple[int, str]]] | None:
    if not decisions_enabled() or _configured_provider() != "ollama":
        return None
    model = _configured_model("ollama")
    if is_ollama_cloud_model(model):
        return None
    keep_alive = _ollama_keep_alive()
    if keep_alive == 0:
        return None
    hosts = [
        (index, url) for index, url in enumerate(_ollama_urls(), 1)
        if not is_ollama_cloud_direct_url(f"https://{(urlsplit(url).hostname or '').rstrip('.')}")
    ]
    return (model, keep_alive, hosts) if hosts else None


def _ollama_payload(
    model: str, keep_alive: _KeepAlive, text: str, questions: Sequence[DecisionQuestion],
) -> dict[str, object]:
    return {
        "model": model,
        "state": text,
        "questions": {q.name: _encode_question(q, "ollama") for q in questions},
        "keep_alive": keep_alive,
    }


def _decide(text: str, questions: Sequence[DecisionQuestion]) -> dict[str, DecisionAnswer]:
    provider = _configured_provider()
    model = _configured_model(provider)
    timeout = _positive_timeout("JARVIS_DECISIONS_TIMEOUT_SECONDS", 10)
    _validate_request(text, questions, provider)

    endpoint = DECISION_MODEL_CATALOG[provider]["endpoint"]
    headers: dict[str, str] = {}
    urls = [endpoint]
    if provider == "ollama":
        urls = _ollama_urls()
        if not urls:
            raise DecisionError("No Ollama decision hosts are configured.")
        payload = _ollama_payload(model, _ollama_keep_alive(), text, questions)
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
            data, result = _request_ollama(urls, payload, questions, timeout)
            if isinstance(result, DecisionError):
                raise result
        else:
            data = _request(provider, urls[0], payload, timeout, headers=headers)
            result = _parse_response(data, questions, provider)

        error = None
        return result
    except DecisionError as exc:
        # These errors contain local diagnostics only, with provider bodies and
        # transport exception text kept out by _request.
        error = str(exc)
        raise
    finally:
        _log_call(provider, model, data, (time.monotonic() - started) * 1000, error)


def _parse_response(
    data: dict, questions: Sequence[DecisionQuestion], provider: str,
) -> dict[str, DecisionAnswer]:
    answers = data.get("answers")
    if provider == "openai":
        answers = _index_openai_answers(answers)
    if not isinstance(answers, dict) or answers.keys() != {q.name for q in questions}:
        raise DecisionError("Decisions response did not answer every requested question exactly once.")
    return {q.name: _parse_answer(q, answers[q.name], provider) for q in questions}


def _warm_ollama_host(
    index: int, url: str, payload: dict[str, object], model: str, timeout: int,
) -> DecisionWarmupResult:
    started = time.monotonic()
    data: dict = {}
    error = "Decisions warm-up could not be completed."
    try:
        data = _request_ollama_host(url, payload, started + timeout)
        _parse_response(data, (_WARMUP_QUESTION,), "ollama")
        error = None
    except DecisionError as exc:
        error = str(exc)
    finally:
        duration_ms = (time.monotonic() - started) * 1000
        _log_call("ollama", model, data, duration_ms, error, warmup_host_index=index)
    return DecisionWarmupResult(index, error is None, duration_ms, error)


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


def _log_call(
    provider: str, model: str, data: dict, duration_ms: float, error: str | None,
    *, warmup_host_index: int | None = None,
) -> None:
    mode = get_active_config_mode()
    try:
        get_logger(mode).log_llm_call(
            provider=provider,
            model=model,
            prompt_type="decisions" if warmup_host_index is None else "decisions_warmup",
            messages=[],
            response_text="Decision response validated." if error is None else None,
            tool_call=None,
            usage_info=_reported_usage(data, provider),
            thinking=None,
            duration_ms=duration_ms,
            mode=mode,
            error=error,
            call_metadata={"host_index": warmup_host_index} if warmup_host_index is not None else None,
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


def _request_ollama(
    urls: Sequence[str], payload: dict[str, object], questions: Sequence[DecisionQuestion], timeout: int,
) -> tuple[dict, dict[str, DecisionAnswer] | DecisionError]:
    started = time.monotonic()
    deadline = started + timeout
    stagger = timeout / len(urls)
    next_host = 0
    next_launch = started
    completed: SimpleQueue[Future[dict]] = SimpleQueue()
    active: dict[Future[dict], SocketBudget] = {}
    terminal: tuple[dict, DecisionError] | None = None
    retryable: _DecisionHostUnavailable | None = None
    try:
        while active or (terminal is None and next_host < len(urls)):
            now = time.monotonic()
            if now >= deadline:
                break
            can_launch = terminal is None and next_host < len(urls)
            wake_at = next_launch if can_launch else deadline
            try:
                # Drain ready replies before launching a speculative attempt.
                finished = completed.get(timeout=max(0, wake_at - now))
            except Empty:
                if not can_launch or time.monotonic() >= deadline:
                    break
                job, transport = _start_ollama_host(urls[next_host], payload, deadline)
                active[job] = transport
                job.add_done_callback(completed.put)
                next_host += 1
                next_launch = started + stagger * next_host
                continue

            if time.monotonic() >= deadline:
                break
            del active[finished]
            data: dict = {}
            try:
                data = finished.result()
                answers = _parse_response(data, questions, "ollama")
            except _DecisionHostUnavailable as exc:
                retryable = exc
                next_launch = time.monotonic()
            except DecisionError as exc:
                # Halt new attempts, but a terminal error on one host must
                # not discard a usable reply from an already active host.
                if terminal is None:
                    terminal = data, exc
            else:
                return data, answers
        if terminal is not None:
            return terminal
        if not active and retryable is not None:
            raise retryable
        raise _DecisionHostUnavailable("ollama Decisions timed out.")
    finally:
        for transport in active.values():
            transport.cancel()


def _start_worker(run: Callable[[], _T], *, name: str) -> Future[_T]:
    future: Future[_T] = Future()

    def complete():
        try:
            future.set_result(run())
        except Exception as exc:
            future.set_exception(exc)

    Thread(target=copy_context().run, args=(complete,), name=name, daemon=True).start()
    return future


def _start_ollama_host(
    url: str, payload: dict[str, object], deadline: float,
) -> tuple[Future[dict], SocketBudget]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DecisionHostUnavailable("ollama Decisions timed out.")
    transport = SocketBudget(deadline, clock=time.monotonic)

    def send():
        with closing(transport):
            return _request(
                "ollama", url, payload, (min(3, remaining), remaining),
                deadline=deadline, requester=transport.request,
            )

    return _start_worker(send, name="decisions-ollama-http"), transport


def _request_ollama_host(url: str, payload: dict[str, object], deadline: float) -> dict:
    # Owned sockets can be closed on deadline, and the daemon-thread wait
    # also bounds caller latency while the OS is resolving a hostname.
    job, transport = _start_ollama_host(url, payload, deadline)
    try:
        data = job.result(timeout=max(0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            raise TimeoutError
        return data
    except TimeoutError:
        transport.cancel()
        raise _DecisionHostUnavailable("ollama Decisions timed out.") from None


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
    timeout: int | tuple[float, float],
    *,
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
    requester: Callable[..., Response] | None = None,
) -> dict:
    if deadline is None:
        deadline = time.monotonic() + (timeout[1] if isinstance(timeout, tuple) else timeout)
    try:
        with http_request(
            "POST", endpoint, json=payload, headers=headers or {}, timeout=timeout,
            proxy_policy="off" if provider == "ollama" else None,
            fallback_on_proxy_fail=False, allow_redirects=False, deadline=deadline,
            requester=requester,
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
