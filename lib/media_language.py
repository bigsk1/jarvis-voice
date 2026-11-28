"""Resolve the shared language default for media recommendations."""

import re

from config_loader import get_config_value


def resolve_media_language(override: str | None = None) -> str | None:
    """An explicit language or 'any' overrides the selected mode's default."""
    value = get_config_value("JARVIS_MEDIA_ORIGINAL_LANGUAGE", "") if override is None else override
    if not isinstance(value, str):
        raise ValueError("Original media language must be a two-letter code or 'any'.")
    language = value.strip().lower()
    if language in {"", "any"}:
        return None
    if not re.fullmatch(r"[a-z]{2}", language):
        raise ValueError("Original media language must be a two-letter code or 'any'.")
    return language


def matches_media_language(value: object, language: str | None) -> bool:
    """Require a known matching original language when a filter is active."""
    return language is None or isinstance(value, str) and value.strip().lower() == language
