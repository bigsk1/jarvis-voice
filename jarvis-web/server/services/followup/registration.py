"""Registration contract for tools that own their complete follow-up entry.

A family module lists such tools in ``ENTRY_PROJECTORS`` beside their
handlers. ``services.followup_extractor`` looks the tool up after capturing
its request context and applies the policy declared here, so a new
whole-entry tool needs no branch in the facade.

Tools that only add fields to the common extraction keep their ``extend_*``
calls in the facade. Whether such a tool also takes the generic candidate
fallback is a separate, per-tool decision recorded there.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FollowupHelpers:
    """Shared truncation and bounding policy supplied by the facade."""

    truncate_text: Callable[[str, int], str]
    bound_structured_value: Callable[..., Any]
    compact_scalar: Callable[[str, Any], Any]


@dataclass(frozen=True)
class EntryProjector:
    """Build one tool's whole follow-up entry from its accumulated runs.

    The projector replaces common metadata extraction and the generic
    candidate fallback for its tool. An empty projection saves no entry.
    """

    project: Callable[[Any, int, FollowupHelpers], dict]
    # Shortlist size for ordinary history context, replacing the shared
    # default. A caller's own cap, such as Completion Guard evidence, is
    # passed through unchanged.
    history_candidates: int | None = None
    # Add the tool call's compact arguments to a non-empty entry.
    attach_request: bool = True
    # Save under another tool name, for read-only aliases of renamed tools.
    output_key: str | None = None


def merge_entry_projectors(*tables: Mapping[str, EntryProjector]) -> dict[str, EntryProjector]:
    """Combine family tables, rejecting a tool registered by two families."""
    merged: dict[str, EntryProjector] = {}
    for table in tables:
        for name, entry in table.items():
            if name in merged:
                raise ValueError(f"Duplicate follow-up entry projector for {name!r}")
            merged[name] = entry
    return merged
