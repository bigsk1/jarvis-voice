"""Bounded weather evidence for the model answering a tool call."""

from __future__ import annotations

import json
import math
from typing import Any

WEATHER_CONTEXT_MAX_CHARS = 2500

_SUMMARY_FIELDS = (
    "location", "forecast_days", "daily_forecast_error",
)
_CURRENT_FIELDS = (
    "temperature", "condition", "wind_unit",
    "current_weather_provider", "daily_forecast_provider", "forecast_provider",
)
_DETAIL_FIELDS = ("feels_like", "humidity", "wind_speed", "provider", "fallback_used")
_LOCATION_FIELDS = (
    "fallback_reason", "requested_location", "resolved_location", "daily_forecast_location",
    "provider_location_used", "provider_requested", "location_region", "location_country",
    "location_country_code", "location_geocoder", "latitude", "longitude",
)
_DAILY_FIELDS = ("date", "day", "high", "low", "condition", "precip_probability", "wind_max")
_PERIOD_FIELDS = ("time", "date", "temp", "high", "low", "condition", "humidity")


def _weather_fields(data: dict, fields: tuple[str, ...]) -> dict:
    selected = {}
    for field in fields:
        if field not in data:
            continue
        value = data[field]
        if isinstance(value, str):
            if value:
                selected[field] = value if len(value) <= 160 else value[:159] + "…"
        elif value is None or isinstance(value, (bool, int, float)):
            selected[field] = None if isinstance(value, float) and not math.isfinite(value) else value
    return selected


def project_weather_data(data: Any, *, max_chars: int) -> dict:
    """Keep dated forecast rows whole and preserve true provider failures."""
    if not isinstance(data, dict):
        return {}
    max_chars = min(max_chars, WEATHER_CONTEXT_MAX_CHARS)
    projected = _weather_fields(data, _SUMMARY_FIELDS + _CURRENT_FIELDS + _DETAIL_FIELDS + _LOCATION_FIELDS)
    forecasts = {}
    for key, fields, limit in (
        ("forecast", _PERIOD_FIELDS, 8),
        ("daily_forecast", _DAILY_FIELDS, 10),
    ):
        source = data.get(key)
        if not isinstance(source, list) or not source:
            continue
        rows = [_weather_fields(row, fields) for row in source[:limit] if isinstance(row, dict)]
        rows = [row for row in rows if row.get("date") or row.get("time")]
        forecasts[key] = (rows, len(source))
        if rows:
            projected[key] = rows
        if len(rows) < len(source):
            projected[key + "_omitted"] = len(source) - len(rows)
            projected["context_truncated"] = True

    def fits() -> bool:
        return len(json.dumps(projected, ensure_ascii=False, separators=(",", ":"))) <= max_chars

    def trim_rows(key: str, keep: int = 0) -> bool:
        rows, count = forecasts.get(key, ([], 0))
        while len(rows) > keep:
            rows.pop()
            projected[key + "_omitted"] = count - len(rows)
            if not rows:
                del projected[key]
            if fits():
                return True
        return False

    if fits():
        return projected
    for key in reversed(_LOCATION_FIELDS):
        projected.pop(key, None)
        if fits():
            return projected

    projected["context_truncated"] = True
    for key in reversed(_DETAIL_FIELDS):
        projected.pop(key, None)
        if fits():
            return projected
    # Keep current conditions and provenance ahead of duplicate intraday detail.
    primary = "daily_forecast" if projected.get("daily_forecast") else "forecast"
    if primary == "daily_forecast" and trim_rows("forecast"):
        return projected
    if trim_rows(primary, keep=1):
        return projected
    # At the smallest budgets, keep one whole forecast row when possible.
    for key in reversed(_CURRENT_FIELDS):
        projected.pop(key, None)
        if fits():
            return projected
    if trim_rows(primary):
        return projected
    for key in _SUMMARY_FIELDS:
        projected.pop(key, None)
        if fits():
            return projected

    marker = {"context_truncated": True}
    return marker if max_chars >= len('{"context_truncated":true}') else {}
