"""Regression coverage for versioned Jarvis router system prompts."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "orchestrator"))

import router_prompts  # noqa: E402
from config_loader import get_config_value  # noqa: E402
from router_prompt_catalog import (  # noqa: E402
    DEFAULT_ROUTER_PROMPT_VERSION,
    available_router_prompt_versions,
)
from router_prompts import _validate_router_prompts, get_router_system_prompt  # noqa: E402
from router_v2 import LLMRouter  # noqa: E402
from tts_style_tags import XAI_INLINE_SPEECH_TAGS, XAI_WRAPPING_SPEECH_TAGS  # noqa: E402

V1_SHA256 = "223f11725bdf1b159f542b90a711052436cd0bc44f26678265e936de373bea49"
V2_SHA256 = "5831a62121f4e20a36f4991074c399aab249cba995e09e6bf82626c82dcffd9b"
V3_SHA256 = "1911835df1c42b4794c6f4b9ba0c3626dc2336996f817aa3c8c1127b3f642d59"
V4_SHA256 = "23cf620c527ea9aa100cad3e2fd72d31614dd68e481d3e1b65aa4d729379cd68"


def test_v1_is_pinned_recovery_router_prompt():
    version, prompt = get_router_system_prompt("v1")

    assert version == "v1"
    assert len(prompt) == 27_189
    assert len(prompt.splitlines()) == 283
    assert hashlib.sha256(prompt.encode()).hexdigest() == V1_SHA256


def test_router_prompt_integrity_validation_fails_closed():
    with pytest.raises(RuntimeError, match="Router prompt v1 failed integrity validation"):
        _validate_router_prompts({"v1": ("changed", V1_SHA256)})


def test_v2_is_compact_standalone_prompt_with_its_own_hash():
    version, v2 = get_router_system_prompt("v2")

    assert version == "v2"
    assert len(v2) == 13_664
    assert len(v2.splitlines()) == 86
    assert len(v2.split()) == 1_950
    assert v2.isascii()
    assert hashlib.sha256(v2.encode()).hexdigest() == V2_SHA256


def test_v3_is_caveman_hybrid_with_normal_output_guard_and_own_hash():
    version, v3 = get_router_system_prompt("v3")

    assert version == "v3"
    assert len(v3) == 10_325
    assert len(v3.splitlines()) == 90
    assert len(v3.split()) == 1_364
    assert v3.isascii()
    assert "NEVER imitate caveman grammar in user-facing answer" in v3
    assert "Speak normal fluent language" in v3
    assert hashlib.sha256(v3.encode()).hexdigest() == V3_SHA256


def test_v4_is_caveman_light_with_normal_output_guard_and_own_hash():
    version, v4 = get_router_system_prompt("v4")

    assert version == "v4"
    assert len(v4) == 10_887
    assert len(v4.splitlines()) == 46
    assert len(v4.split()) == 1_490
    assert "NEVER use caveman grammar in user answers" in v4
    assert "Use normal fluent language and the user's preferred language" in v4
    assert hashlib.sha256(v4.encode()).hexdigest() == V4_SHA256


@pytest.mark.parametrize("version,contracts", [
    ("v1", (
        "confirmed structured receipt", "explicit automatic-save result",
        "confirmed earlier save in context", "happened NOW",
        "Pending/background acceptance is not completion",
        "STOP when all requested outcomes are handled",
    )),
    ("v2", (
        "actual tool evidence", "earlier confirmed work", "automatic saves reported by a tool",
        "pending work", "If a follow-up repairs an omission",
        "Continue any explicitly requested actions or pages still outstanding",
    )),
    ("v3", (
        "actual tool evidence", "earlier confirmed work", "automatic saves reported by tool",
        "pending work", "Follow-up repairs omission",
        "Explicit remaining actions/pages: continue",
    )),
    ("v4", (
        "actual tool evidence", "earlier confirmed work", "automatic saves reported by a tool",
        "pending work", "If a follow-up repairs an omission",
        "continue any explicitly requested actions or pages still outstanding",
    )),
])
def test_versions_keep_save_evidence_timing_and_outstanding_actions_explicit(version, contracts):
    # These are instruction contracts, not proof of live model adherence.
    _, prompt = get_router_system_prompt(version)
    for contract in contracts:
        assert contract in prompt


@pytest.mark.parametrize("version", ["v2", "v3", "v4"])
def test_maintained_prompts_describe_current_opencode_timeout(version):
    _, prompt = get_router_system_prompt(version)

    assert "15-minute default timeout" in prompt or "15 min default timeout" in prompt
    assert "6-minute timeout" not in prompt
    assert "timeout 6 min" not in prompt
    assert "6 min timeout" not in prompt


@pytest.mark.parametrize("version", ["v1", "v2", "v3", "v4"])
def test_maintained_prompts_separate_reminder_schedule_from_appointment_time(version):
    _, prompt = get_router_system_prompt(version)

    assert "requested notification schedule" in prompt
    assert "appointment times" in prompt
    assert "title/description" in prompt
    assert "do not create again to verify or correct it" in prompt


@pytest.mark.parametrize("version", ["v2", "v3", "v4"])
def test_maintained_prompts_resolve_discoverable_required_inputs(version):
    _, prompt = get_router_system_prompt(version)

    if version == "v4":
        for contract in (
            "Required IDs, URLs, and lookup-derived inputs",
            "must come from the user or tool output, never guessed from names",
            "Look up missing inputs and continue",
            "ask only if lookup fails or remains ambiguous",
        ):
            assert contract in prompt
        return
    assert "Required IDs, URLs, and other lookup-derived inputs" in prompt
    assert "never synthesize them from names" in prompt
    assert "use a visible lookup tool or tool_search" in prompt
    assert "Ask only after lookup fails or remains ambiguous" in prompt


@pytest.mark.parametrize(
    "contract",
    [
        "Discovery cannot enable excluded tools",
        "mcp_server_name_tool_name",
        "clarify ambiguous matches before cancelling",
        "manage_intel following its schema",
        "semantic_recall returns no results, try search_memory once",
        "supplied content replaces the complete content field",
        "preference_slot: how_to_address_user",
        "generate_image stash refs",
        "check_opencode_sessions is fallback-only",
        "configured workspace and returned project paths",
        "Tool confirmations: brief (",
    ],
)
def test_v2_preserves_high_risk_behavioral_contracts(contract):
    _, prompt = get_router_system_prompt("v2")
    # The final response-style limit is supplied by the unchanged runtime
    # overlay, while the other contracts live in the compact static prompt.
    if contract == "Tool confirmations: brief (":
        provider = MagicMock(model="test-model")

        def get_config(key, default=None):
            return {
                "JARVIS_ROUTER_PROMPT_VERSION": "v2",
                "JARVIS_TIMEZONE": "UTC",
                "JARVIS_RESPONSE_STYLE": "casual",
                "LLM_PROVIDER": "openai",
            }.get(key, default)

        with (
            patch("router_v2.load_config"),
            patch("router_v2.get_config_value", side_effect=get_config),
            patch.object(LLMRouter, "_create_provider", return_value=provider),
            patch("router_v2.load_model_prompt_override", return_value=None),
            patch("router_v2.append_profile_card_for_router_direct_answer", side_effect=lambda p: p),
        ):
            prompt = LLMRouter(mode="cloud", registry=MagicMock()).system_prompt
    assert contract in prompt


@pytest.mark.parametrize(
    "contract",
    [
        "Asked configured location/ZIP/timezone: answer injected value directly",
        "Asked current time/date: call get_time",
        "Discovery cannot enable excluded tools",
        "Never third recall attempt",
        "save through manage_intel per schema",
        "Ambiguous matches: clarify first",
        "supplied content = full content replacement",
        "preference_slot = how_to_address_user",
        "uploaded_image and generate_image stash refs",
        "check_opencode_sessions only when no usable result",
        "Configured workspace and returned project paths",
        "Injected RESPONSE STYLE/current output limits win",
    ],
)
def test_v3_preserves_high_risk_behavioral_contracts(contract):
    _, prompt = get_router_system_prompt("v3")
    assert contract in prompt


@pytest.mark.parametrize(
    "contract",
    [
        "Configured location/ZIP/timezone questions: answer directly from injection",
        "Current time/date: call get_time",
        "Discovery cannot enable excluded tools",
        "never a third recall attempt",
        "through manage_intel following its schema",
        "clarify ambiguous matches first",
        "supplied content replaces the complete content field",
        "preference_slot set to how_to_address_user",
        "stash_ref from uploaded_image or uploaded_images",
        "check_opencode_sessions only for no usable result",
        "configured workspace and returned project paths",
        "Follow injected RESPONSE STYLE and current output limits",
    ],
)
def test_v4_preserves_high_risk_behavioral_contracts(contract):
    _, prompt = get_router_system_prompt("v4")
    assert contract in prompt


def test_v2_routes_matching_workflows_without_bypassing_availability():
    _, prompt = get_router_system_prompt("v2")

    assert "When the workflow tool is available" in prompt
    assert "Search with the user's actual intent and desired outputs" in prompt
    assert "follow with at most one workflow(run)" in prompt
    assert "do not rerun the recipe or its component tools to repeat finished work" in prompt


def test_v3_preserves_workflow_contract_in_caveman_style():
    _, prompt = get_router_system_prompt("v3")

    assert "workflow available + recipe fully matches real user task" in prompt
    assert "Confirm runnable by workflow search/describe" in prompt
    assert "Suitable recipe: max one run with required query" in prompt
    assert "Do not rerun workflow or component tools for finished work" in prompt


def test_v4_preserves_workflow_contract_in_caveman_light_style():
    _, prompt = get_router_system_prompt("v4")

    assert "When workflow is available" in prompt
    assert "Search using the underlying task and desired output" in prompt
    assert "Run at most one suitable recipe" in prompt
    assert "do not rerun the workflow or its components" in prompt


def test_bad_unselected_experiment_does_not_break_v1(monkeypatch):
    monkeypatch.setitem(router_prompts._ROUTER_PROMPTS, "v2", ("changed", V2_SHA256))

    assert get_router_system_prompt("v1")[0] == "v1"
    with pytest.raises(RuntimeError, match="Router prompt v2 failed integrity validation"):
        get_router_system_prompt("v2")


def test_prompt_selector_defaults_normalizes_and_rejects_unknown_versions():
    assert DEFAULT_ROUTER_PROMPT_VERSION == "v1"
    assert available_router_prompt_versions() == ("v1", "v2", "v3", "v4")
    assert get_router_system_prompt(None)[0] == "v1"
    assert get_router_system_prompt("  V1  ")[0] == "v1"
    assert get_router_system_prompt("  V2  ")[0] == "v2"
    assert get_router_system_prompt("  V3  ")[0] == "v3"
    assert get_router_system_prompt("  V4  ")[0] == "v4"

    with pytest.raises(ValueError, match="Unsupported JARVIS_ROUTER_PROMPT_VERSION 'v9'"):
        get_router_system_prompt("v9")


def test_hash_helper_checks_all_and_refuses_to_rewrite_v1():
    check = subprocess.run(
        [str(ROOT / "bin" / "router-prompt-hash"), "--check-all"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr or check.stdout
    assert "v1: OK" in check.stdout
    assert "v2: OK" in check.stdout
    assert "v3: OK" in check.stdout
    assert "v4: OK" in check.stdout

    rewrite = subprocess.run(
        [str(ROOT / "bin" / "router-prompt-hash"), "v1", "--write"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert rewrite.returncode == 2
    assert "Refusing to rewrite immutable v1" in rewrite.stderr


def test_existing_jarvis_override_namespace_can_select_prompt(monkeypatch):
    monkeypatch.setenv("JARVIS_OVERRIDE_JARVIS_ROUTER_PROMPT_VERSION", "v1")

    assert get_config_value("JARVIS_ROUTER_PROMPT_VERSION", "missing") == "v1"


def test_router_initialization_selects_configured_prompt_version():
    provider = MagicMock(model="test-model")

    def get_config(key, default=None):
        return {
            "JARVIS_ROUTER_PROMPT_VERSION": "v1",
            "JARVIS_TIMEZONE": "UTC",
            "LLM_PROVIDER": "openai",
        }.get(key, default)

    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_config),
        patch.object(LLMRouter, "_create_provider", return_value=provider),
        patch("router_v2.load_model_prompt_override", return_value=None),
    ):
        router = LLMRouter(mode="cloud", registry=MagicMock())

    assert router.system_prompt_version == "v1"
    assert hashlib.sha256(router._system_prompt_base.encode()).hexdigest() == V1_SHA256


def test_router_initialization_can_select_v2():
    provider = MagicMock(model="test-model")

    def get_config(key, default=None):
        return {
            "JARVIS_ROUTER_PROMPT_VERSION": "v2",
            "JARVIS_TIMEZONE": "UTC",
            "LLM_PROVIDER": "openai",
        }.get(key, default)

    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_config),
        patch.object(LLMRouter, "_create_provider", return_value=provider),
        patch("router_v2.load_model_prompt_override", return_value=None),
    ):
        router = LLMRouter(mode="local", registry=MagicMock())

    assert router.system_prompt_version == "v2"
    assert hashlib.sha256(router._system_prompt_base.encode()).hexdigest() == V2_SHA256


def test_router_initialization_can_select_v3():
    provider = MagicMock(model="test-model")

    def get_config(key, default=None):
        return {
            "JARVIS_ROUTER_PROMPT_VERSION": "v3",
            "JARVIS_TIMEZONE": "UTC",
            "LLM_PROVIDER": "ollama",
        }.get(key, default)

    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_config),
        patch.object(LLMRouter, "_create_provider", return_value=provider),
        patch("router_v2.load_model_prompt_override", return_value=None),
    ):
        router = LLMRouter(mode="local", registry=MagicMock())

    assert router.system_prompt_version == "v3"
    assert hashlib.sha256(router._system_prompt_base.encode()).hexdigest() == V3_SHA256


def test_router_initialization_can_select_v4():
    provider = MagicMock(model="test-model")

    def get_config(key, default=None):
        return {
            "JARVIS_ROUTER_PROMPT_VERSION": "v4",
            "JARVIS_TIMEZONE": "UTC",
            "LLM_PROVIDER": "xai",
        }.get(key, default)

    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_config),
        patch.object(LLMRouter, "_create_provider", return_value=provider),
        patch("router_v2.load_model_prompt_override", return_value=None),
    ):
        router = LLMRouter(mode="cloud", registry=MagicMock())

    assert router.system_prompt_version == "v4"
    assert hashlib.sha256(router._system_prompt_base.encode()).hexdigest() == V4_SHA256


@pytest.mark.parametrize("version", available_router_prompt_versions())
def test_runtime_prompt_routes_live_flight_status_through_generic_web_search(version):
    provider = MagicMock(model="test-model")
    registry = MagicMock(tools={"flight_search": MagicMock(permissions={})})

    def get_config(key, default=None):
        return {
            "JARVIS_ROUTER_PROMPT_VERSION": version,
            "JARVIS_TIMEZONE": "UTC",
            "JARVIS_RESPONSE_STYLE": "casual",
            "LLM_PROVIDER": "openai",
        }.get(key, default)

    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_config),
        patch.object(LLMRouter, "_create_provider", return_value=provider),
        patch("router_v2.load_model_prompt_override", return_value=None),
        patch(
            "router_v2.append_profile_card_for_router_direct_answer",
            side_effect=lambda prompt: prompt,
        ),
    ):
        prompt = LLMRouter(mode="cloud", registry=registry).system_prompt

    assert "Use web search for a specific flight's live status" in prompt
    assert "airline, flight number, and today's date" in prompt
    assert "Do not use flight_search" in prompt
    assert "If web search is unavailable, do not guess" in prompt


@pytest.mark.parametrize("language", [None, "en"])
def test_runtime_prompt_uses_configured_media_language_for_recommendations(language):
    with (
        patch("router_v2.load_config"),
        patch.object(LLMRouter, "_create_provider", return_value=MagicMock(model="test-model")),
        patch("router_v2.load_model_prompt_override", return_value=None),
        patch("router_v2.append_profile_card_for_router_direct_answer", side_effect=lambda prompt: prompt),
        patch("router_v2.resolve_media_language", return_value=language),
    ):
        prompt = LLMRouter(mode="cloud", registry=MagicMock()).system_prompt

    assert ("MOVIE AND TV RECOMMENDATIONS" in prompt) is bool(language)
    if language:
        assert "whose original language is en" in prompt
        assert "explicit language request" in prompt


@pytest.mark.parametrize("version", available_router_prompt_versions())
@pytest.mark.parametrize("provider,mode", [
    ("openai", "cloud"), ("anthropic", "cloud"), ("xai", "cloud"),
    ("ollama", "local"), ("ollama", "cloud"),
])
def test_shared_email_recipient_policy_preserves_config_and_provider_boundaries(version, provider, mode):
    values = {
        "JARVIS_ROUTER_PROMPT_VERSION": version,
        "JARVIS_TIMEZONE": "UTC",
        "JARVIS_RESPONSE_STYLE": "casual",
        "LLM_PROVIDER": provider,
    }
    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=lambda key, default=None: values.get(key, default)),
        patch.object(LLMRouter, "_create_provider", return_value=MagicMock(model="test-model")),
        patch("router_v2.load_model_prompt_override", return_value=None),
        patch("router_v2.append_profile_card_for_router_direct_answer", side_effect=lambda prompt: prompt),
    ):
        registry = MagicMock(tools={"email_contacts": MagicMock(permissions={})})
        prompt = LLMRouter(mode=mode, registry=registry).system_prompt

    assert prompt.count("CONFIGURED EMAIL RECIPIENTS:") == 1
    for contract in (
        "requested email provider", "authorized send despite empty memory results",
        "email_contacts reads Jarvis's configured aliases", "Google's address book",
        "neither an empty Google result nor a memory miss", "supplied aliases or direct addresses",
        "known aliases and literal addresses need no preliminary memory search",
        "read-only email_contacts for uncertain recipients", "current tool evidence",
        "existing approval requirements", "lookup-only requests never authorize sending",
    ):
        assert contract in prompt
    assert prompt.index("CONFIGURED EMAIL RECIPIENTS:") < prompt.index("RUNTIME CONTEXT FOR THIS TURN:")


def test_runtime_prompt_exposes_full_xai_tts_vocabulary_only_when_selected():
    provider = MagicMock(model="test-model")

    def build_prompt(tts_provider):
        def get_config(key, default=None):
            return {
                "JARVIS_ROUTER_PROMPT_VERSION": "v4",
                "JARVIS_TIMEZONE": "UTC",
                "JARVIS_RESPONSE_STYLE": "casual",
                "LLM_PROVIDER": "xai",
                "TTS_PROVIDER": tts_provider,
                "XAI_TTS_STYLE_TAGS_ENABLED": "true",
            }.get(key, default)

        with (
            patch("router_v2.load_config"),
            patch("router_v2.get_config_value", side_effect=get_config),
            patch.object(LLMRouter, "_create_provider", return_value=provider),
            patch("router_v2.load_model_prompt_override", return_value=None),
            patch(
                "router_v2.append_profile_card_for_router_direct_answer",
                side_effect=lambda prompt: prompt,
            ),
        ):
            return LLMRouter(mode="cloud", registry=MagicMock()).system_prompt

    xai_prompt = build_prompt("xai")
    for tag in XAI_INLINE_SPEECH_TAGS:
        assert f"[{tag}]" in xai_prompt
    for tag in XAI_WRAPPING_SPEECH_TAGS:
        assert f"<{tag}>...</{tag}>" in xai_prompt
    assert "<shout>" not in xai_prompt

    assert "xAI TTS is active" not in build_prompt("openai")


def test_web_ui_exposes_and_scopes_router_prompt_override():
    index_html = (ROOT / "jarvis-web" / "client" / "index.html").read_text()
    app_js = (ROOT / "jarvis-web" / "client" / "js" / "app.js").read_text()
    chat_py = (ROOT / "jarvis-web" / "server" / "sockets" / "chat.py").read_text()

    assert 'id="setting-router-prompt-version"' in index_html
    assert "router_prompt_version: document.getElementById('setting-router-prompt-version')" in app_js
    assert "option.textContent = label" in app_js
    assert "'router_prompt_version': 'JARVIS_ROUTER_PROMPT_VERSION'" in chat_py


@pytest.mark.parametrize("tts_provider,model,enabled,style,expected", [
    ("elevenlabs", "eleven_v4", "true", "casual", True),
    ("elevenlabs", "eleven_v4_turbo", "true", "casual", True),
    ("elevenlabs", "eleven_v4_turbo", "false", "casual", False),
    ("elevenlabs", "eleven_v4", "false", "casual", False),
    ("elevenlabs", "eleven_v4", "true", "detailed", False),
    ("elevenlabs", "eleven_v3", "true", "casual", False),
    ("elevenlabs", "eleven_multilingual_v2", "true", "casual", False),
    ("openai", "eleven_v4", "true", "casual", False),
])
def test_runtime_prompt_scopes_elevenlabs_v4_audio_tags(tts_provider, model, enabled, style, expected):
    values = {
        "JARVIS_ROUTER_PROMPT_VERSION": "v4", "JARVIS_TIMEZONE": "UTC",
        "JARVIS_RESPONSE_STYLE": style, "LLM_PROVIDER": "openai",
        "TTS_PROVIDER": tts_provider, "ELEVENLABS_TTS_MODEL": model,
        "ELEVENLABS_TTS_STYLE_TAGS_ENABLED": enabled,
    }
    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=lambda k, d=None: values.get(k, d)),
        patch.object(LLMRouter, "_create_provider", return_value=MagicMock(model="test-model")),
        patch("router_v2.load_model_prompt_override", return_value=None),
        patch("router_v2.append_profile_card_for_router_direct_answer", side_effect=lambda p: p),
    ):
        prompt = LLMRouter(mode="cloud", registry=MagicMock()).system_prompt
    assert ("No Markdown or emojis in spoken output" in prompt) is (style != "detailed")
    assert ("ElevenLabs v4" in prompt) is expected
    if expected:
        assert "[clears throat]" in prompt
        assert "FINAL SPOKEN RESPONSE only" in prompt



@pytest.mark.parametrize("provider,model", [
    ("xai", ""), ("elevenlabs", "eleven_v4"), ("elevenlabs", "eleven_v4_turbo"),
    ("kokoro", ""),
])
@pytest.mark.parametrize("prompt_version", ["v1", "v2", "v3", "v4"])
def test_router_and_formatter_share_the_active_provider_instruction(provider, model, prompt_version):
    from response_formatter import ResponseFormatter
    from tts_style_tags import tts_style_tags_instruction

    values = {"JARVIS_ROUTER_PROMPT_VERSION": prompt_version, "JARVIS_TIMEZONE": "UTC",
              "JARVIS_RESPONSE_STYLE": "casual", "LLM_PROVIDER": "openai",
              "TTS_PROVIDER": provider, "ELEVENLABS_TTS_MODEL": model}
    def get_setting(key, default=""):
        return values.get(key, default)
    expected = tts_style_tags_instruction(get_setting)
    with (
        patch("router_v2.load_config"),
        patch("router_v2.get_config_value", side_effect=get_setting),
        patch("response_formatter.get_config_value", side_effect=get_setting),
        patch.object(LLMRouter, "_create_provider", return_value=MagicMock(model="test-model")),
        patch("router_v2.load_model_prompt_override", return_value=None),
        patch("router_v2.append_profile_card_for_router_direct_answer", side_effect=lambda p: p),
    ):
        prompt = LLMRouter(mode="cloud", registry=MagicMock()).system_prompt
        formatter = ResponseFormatter(provider=MagicMock(), prompt_override=None,
                                      extract_useful_data_fn=lambda data: "")
        assert formatter.tts_style_tags_instruction() == expected
        assert prompt.count(expected) == 1
        values["JARVIS_RESPONSE_STYLE"] = "detailed"
        assert expected not in LLMRouter(mode="cloud", registry=MagicMock()).system_prompt
