"""Tools moved to whole-entry follow-up registrations keep their cap, request, and alias policy."""

import importlib
import json
from copy import deepcopy

import pytest
from test_followup_tool_coverage import LOCAL_TOOL_SAMPLES, followup

# The coverage module loads the Web server package under its test alias.
registration = importlib.import_module(f"{followup.__package__}.followup.registration")
EntryProjector = registration.EntryProjector
merge_entry_projectors = registration.merge_entry_projectors

REGISTRY = followup._ENTRY_PROJECTORS
# The tools that had facade branches, with the policy those branches applied:
# (history shortlist, request attached, saved key). A later registration is
# covered by its own tests and the generic checks; it needs no entry here.
MIGRATED = {
    "serpapi_airbnb_search": (10, True, "serpapi_airbnb_search"),
    "serpapi_trader_joes_search": (10, True, "serpapi_trader_joes_search"),
    "serpapi_trader_joes_product": (10, True, "serpapi_trader_joes_product"),
    "serpapi_walmart_search": (10, True, "serpapi_walmart_search"),
    "serpapi_walmart_product": (10, True, "serpapi_walmart_product"),
    "bookmark_search": (5, True, "bookmark_search"),
    "serpapi_amazon_search": (5, False, "serpapi_amazon_search"),
    "serpapi_search": (5, False, "serpapi_amazon_search"),
}
# The pre-rename Amazon alias has no payload sample of its own.
SAMPLED = sorted(name for name in MIGRATED if name in LOCAL_TOOL_SAMPLES)
EVIDENCE_CAP = followup.FOLLOWUP_EVIDENCE_MAX_CANDIDATES
ROWS = 30


def _oversized(tool, label="row"):
    """A sample payload whose result list exceeds every production candidate cap."""
    payload = deepcopy(LOCAL_TOOL_SAMPLES[tool][0])
    template = payload["results"][0]
    payload["results"] = [
        {key: f"{value}-{label}{index}" if isinstance(value, str) else value
         for key, value in template.items()}
        for index in range(ROWS)
    ]
    payload["results_count"] = ROWS
    return payload


def _trace(tool, runs=1):
    return [{"tool": tool, "ok": True, "arguments": {"query": "saved request"}} for _ in range(runs)]


def _strict(value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    assert json.loads(encoded) == value
    return encoded


def test_every_registration_is_exercised_by_an_audited_payload_sample():
    for name, entry in REGISTRY.items():
        assert (entry.output_key or name) in LOCAL_TOOL_SAMPLES, name


def test_a_tool_cannot_be_registered_by_two_families():
    entry = EntryProjector(lambda value, max_candidates, helpers: {})
    with pytest.raises(ValueError, match="example_tool"):
        merge_entry_projectors({"example_tool": entry}, {"other_tool": entry}, {"example_tool": entry})


@pytest.mark.parametrize("tool", sorted(MIGRATED))
def test_migrated_tool_registration_states_the_policy_its_facade_branch_applied(tool):
    history_size, attach_request, saved_key = MIGRATED[tool]
    entry = REGISTRY[tool]

    assert (entry.history_candidates or followup.FOLLOWUP_DEFAULT_MAX_CANDIDATES) == history_size
    assert entry.attach_request is attach_request
    assert (entry.output_key or tool) == saved_key


@pytest.mark.parametrize("tool", SAMPLED)
def test_history_and_evidence_callers_get_the_migrated_shortlist(tool):
    history_size = MIGRATED[tool][0]
    data = {tool: _oversized(tool)}
    before = deepcopy(data)

    history = followup.extract_followup_data(data)[tool]
    evidence = followup.extract_followup_data(data, max_candidates=EVIDENCE_CAP)[tool]
    single = followup.extract_followup_data(data, max_candidates=1)[tool]

    assert len(history["candidates"]) == history_size
    assert len(evidence["candidates"]) == EVIDENCE_CAP
    assert len(single["candidates"]) == 1
    assert history["candidates"] == evidence["candidates"][:history_size]
    assert history_size < EVIDENCE_CAP < ROWS
    assert data == before


@pytest.mark.parametrize("tool", sorted(MIGRATED))
def test_request_context_and_saved_key_match_the_migrated_policy(tool):
    _, attach_request, saved_key = MIGRATED[tool]
    data = {tool: _oversized(saved_key), "_tool_trace": _trace(tool)}

    result = followup.extract_followup_data(data)

    assert set(result) == {saved_key}
    if attach_request:
        assert result[saved_key]["request"] == {"query": "saved request"}
    else:
        assert "request" not in result[saved_key]


@pytest.mark.parametrize("tool", SAMPLED)
@pytest.mark.parametrize("cap", [None, EVIDENCE_CAP])
def test_repeated_oversized_runs_stay_bounded_strict_json(tool, cap):
    runs = [
        _oversized(tool, "first"), {"ok": False, "error": "provider failed " * 80, "data": {}},
        {"ok": True, "data": _oversized(tool, "third")}, _oversized(tool, "fourth"),
    ]
    data = {tool: runs, "_tool_trace": _trace(tool, len(runs))}
    before = deepcopy(data)

    result = followup.extract_followup_data(data, max_candidates=cap)

    encoded = _strict(result[tool])
    assert len(encoded) <= 8000
    # Shopping shortlists start from discovery; the other tools keep recent runs.
    assert any(label in encoded for label in ("first", "third", "fourth"))
    assert data == before
    assert followup.extract_followup_data(data, max_candidates=cap) == result


@pytest.mark.parametrize("tool", sorted(REGISTRY))
@pytest.mark.parametrize("value", [[], {}, [None, "text", 3], "plain text"], ids=["no-runs", "empty", "junk", "text"])
def test_empty_and_malformed_runs_never_raise_or_invent_candidates(tool, value):
    result = followup.extract_followup_data({tool: value, "_tool_trace": _trace(tool)})

    if result is not None:
        _strict(result)
        entry = result[REGISTRY[tool].output_key or tool]
        assert not entry.get("candidates")


@pytest.mark.parametrize("tool", SAMPLED)
def test_saved_workflow_keeps_direct_and_component_results_apart(tool):
    history_size, attach_request, _ = MIGRATED[tool]
    workflow = {"action": "run", "workflow_id": "report", "results": [
        {"step": 1, "tool": tool, "ok": True, "data": _oversized(tool, "component")},
    ]}
    components = followup.workflow_step_tool_results(workflow)
    assert tool in components

    workflow_only = followup.extract_followup_data({"workflow": deepcopy(workflow), **components})
    with_direct = followup.extract_followup_data({
        tool: _oversized(tool, "direct"), "workflow": deepcopy(workflow), "_tool_trace": _trace(tool),
    })

    # Without a direct call, the component result is the tool's saved entry.
    component = workflow_only[tool]
    assert "tool_results" not in workflow_only["workflow"]
    assert len(component["candidates"]) == history_size
    assert "component" in _strict(component)
    # A direct call keeps its own entry and request; the component moves under the workflow.
    assert with_direct["workflow"]["tool_results"][tool] == component
    assert len(with_direct[tool]["candidates"]) == history_size
    assert "direct" in _strict(with_direct[tool]) and "component" not in _strict(with_direct[tool])
    assert ("request" in with_direct[tool]) is attach_request
    assert "request" not in component


def test_maps_search_extender_still_takes_place_candidates_from_the_generic_fallback():
    assert "serpapi_maps_search" not in REGISTRY
    assert "serpapi_maps_search" not in followup._DEDICATED_FOLLOWUP_BRANCHES

    saved = followup.extract_followup_data({"serpapi_maps_search": _oversized("serpapi_maps_search")})

    places = saved["serpapi_maps_search"]["candidates"]
    assert len(places) == followup.FOLLOWUP_DEFAULT_MAX_CANDIDATES
    assert places[0]["place_id"] == "place_7-row0"
