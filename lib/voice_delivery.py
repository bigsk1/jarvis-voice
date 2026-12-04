"""Resolve and deliver durable voice output for reminders and scheduled tasks."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock

try:
    from config_loader import config_scope, get_config_value, get_int
    from security_utils import redact_sensitive_text
except ModuleNotFoundError as exc:
    if exc.name not in {"config_loader", "security_utils"}:
        raise
    from lib.config_loader import config_scope, get_config_value, get_int
    from lib.security_utils import redact_sensitive_text

VOICE_DELIVERY_ENV = "JARVIS_INTERNAL_VOICE_DELIVERY"
NATIVE_SPEAKER = "native"
UNCONFIGURED_ECHO = "unconfigured_echo"
SILENT = "silent"
_MIN_OVERRIDE_PROBABILITY = 0.80
_SPEAKER_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_RESERVED_IDS = {NATIVE_SPEAKER, UNCONFIGURED_ECHO, SILENT, "origin", "clarify"}
_VOICE_CONTEXT: ContextVar[str | None] = ContextVar("voice_delivery_context", default=None)
_RECENT_SPEECH_LIMIT = 600


class VoiceDeliveryError(ValueError):
    """A user-safe error about the selection or use of a voice destination."""


@dataclass(frozen=True)
class Speaker:
    id: str
    name: str
    address: str | None = None
    key_file: Path | None = None
    callback_host: str | None = None
    location: str = ""
    postal_code: str = ""


def _ip_address(address: str) -> str:
    ip = ipaddress.ip_address(address)
    return str(ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else str(ip)


def _location_defaults(settings: object) -> dict[str, str] | None:
    if not isinstance(settings, dict):
        return None
    location = settings.get("location")
    if not isinstance(location, str) or not (location := " ".join(location.split())) or len(location) > 120:
        return None
    postal_code = settings.get("postal_code", "")
    if not isinstance(postal_code, str) or not re.fullmatch(r"[A-Za-z0-9 -]{0,16}", postal_code):
        return None
    return {"location": location, "postal_code": postal_code.strip()}


def _location_overrides(defaults: dict[str, str] | None) -> dict[str, str]:
    if defaults is None:
        return {}
    return {
        "JARVIS_DEFAULT_LOCATION": defaults["location"],
        "JARVIS_DEFAULT_POSTAL_CODE": defaults["postal_code"],
    }


def _speakers() -> dict[str, Speaker]:
    native = (get_config_value("JARVIS_NATIVE_SPEAKER_NAME", "") or "").strip() or "office"
    speakers = {NATIVE_SPEAKER: Speaker(NATIVE_SPEAKER, native)}
    raw = get_config_value("JARVIS_ECHO_SPEAKERS", "") or "{}"
    try:
        try:
            settings = json.loads(raw)
        except json.JSONDecodeError:
            # envkeys quotes embedded JSON quotes for the shell. Python's
            # mode loader removes the outer quotes without decoding escapes.
            settings = json.loads(json.loads(f'"{raw}"'))
        if not isinstance(settings, dict):
            raise ValueError
        addresses: set[str] = set()
        for identifier, entry in settings.items():
            if (
                not _SPEAKER_ID.fullmatch(identifier) or identifier in _RESERVED_IDS
                or not isinstance(entry, dict)
            ):
                raise ValueError
            name, address, key_file = (entry.get(field) for field in ("name", "address", "key_file"))
            if not (isinstance(name, str) and name.strip() and isinstance(address, str)
                    and isinstance(key_file, str) and key_file.strip()):
                raise ValueError
            address = _ip_address(address)
            if address in addresses:
                raise ValueError
            addresses.add(address)
            callback_host = entry.get("callback_host")
            if callback_host is not None:
                if not isinstance(callback_host, str):
                    raise ValueError
                callback_host = _ip_address(callback_host.strip())
                if ipaddress.ip_address(callback_host).is_unspecified:
                    raise ValueError
            speakers[identifier] = Speaker(
                identifier, name.strip(), address, Path(key_file).expanduser(), callback_host,
                **(_location_defaults(entry) or {}),
            )
    except (ValueError, RuntimeError):
        raise VoiceDeliveryError("The Echo speaker configuration is invalid.") from None
    return speakers


def speaker_for_echo(peer: str) -> str:
    """Look up a peer already authenticated by the satellite bridge."""
    try:
        address = _ip_address(peer)
        for speaker in _speakers().values():
            if speaker.address == address:
                return speaker.id
    except ValueError:
        pass
    return UNCONFIGURED_ECHO


@contextmanager
def voice_delivery_context(
    origin: str, transcript: str, history: Sequence[Mapping[str, str]] = (),
) -> Iterator[dict[str, str]]:
    """Keep the authenticated origin and relevant utterances for this CLI turn."""
    latest_exchange = history[-2:]
    recent = []
    for message in latest_exchange:
        role = message["role"]
        text = redact_sensitive_text(message["content"])
        # The closing question or options usually ground the next spoken reply.
        excerpt = text[-_RECENT_SPEECH_LIMIT:] if role == "assistant" else text[:_RECENT_SPEECH_LIMIT]
        recent.append({"role": role, "content": excerpt})
    context: dict = {"origin": origin, "request": transcript[:6000], "recent": recent}
    if len(history) > 2 or any(len(message["content"]) > _RECENT_SPEECH_LIMIT for message in latest_exchange):
        context["recent_truncated"] = True
    defaults = None
    try:
        speaker = _speakers().get(origin)
    except VoiceDeliveryError:
        speaker = None
    if speaker is not None and speaker.address is not None:
        context["speaker_name"] = " ".join(speaker.name.split())[:120]
        if speaker.location:
            defaults = {"location": speaker.location, "postal_code": speaker.postal_code}
            context["location_defaults"] = defaults
    token = _VOICE_CONTEXT.set(json.dumps(context))
    try:
        yield _location_overrides(defaults)
    finally:
        _VOICE_CONTEXT.reset(token)


def export_voice_delivery_context() -> str | None:
    """Serialize turn context for the two tools that can save a voice destination."""
    return _VOICE_CONTEXT.get()


def current_voice_reflection_context() -> dict:
    """Project the scoped voice input without device identity or delivery settings."""
    context = _metadata_dict(_VOICE_CONTEXT.get())
    origin = context.get("origin")
    evidence = {}
    if origin == NATIVE_SPEAKER:
        evidence["device"] = "native_wake"
    elif origin == UNCONFIGURED_ECHO or context.get("speaker_name"):
        evidence["device"] = "echo_satellite"
    if context.get("recent"):
        evidence["recent_exchange"] = context["recent"]
    if context.get("recent_truncated"):
        evidence["recent_exchange_truncated"] = True
    return evidence


def current_echo_guidance() -> str:
    """Describe the registered device without inferring the user's physical location."""
    context = _metadata_dict(_VOICE_CONTEXT.get())
    name = context.get("speaker_name")
    if not name:
        return ""
    guidance = f"The request originated on the registered Echo speaker {json.dumps(name, ensure_ascii=False)}."
    if context.get("location_defaults"):
        guidance += ' For location-dependent requests, "here" and "nearby" use this speaker’s configured default location.'
    return guidance


def _metadata_dict(metadata: object) -> dict:
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}
    return metadata if isinstance(metadata, dict) else {}


def requested_voice_location() -> dict[str, str] | None:
    """Read the origin-location snapshot supplied by the voice launcher to scheduling tools."""
    context = _metadata_dict(os.environ.get(VOICE_DELIVERY_ENV))
    return _location_defaults(context.get("location_defaults"))


def stored_voice_location_overrides(metadata: object) -> dict[str, str]:
    """Restore a scheduled task's origin-location defaults, if saved."""
    return _location_overrides(_location_defaults(_metadata_dict(metadata).get("voice_location")))


def stored_voice_delivery(metadata: object) -> str | None:
    """Read the destination from new records and tolerate older metadata."""
    value = _metadata_dict(metadata).get("voice_delivery")
    return value if isinstance(value, str) and _SPEAKER_ID.fullmatch(value) else None


def describe_voice_delivery(destination: str) -> str:
    if destination == SILENT:
        return "without spoken updates"
    try:
        speaker = _speakers().get(destination)
    except VoiceDeliveryError:
        speaker = None
    return f"on the {speaker.name} speaker" if speaker else "on the saved speaker"


def _speaker_label(value: str) -> str:
    words = " ".join(value.casefold().replace("_", " ").replace("-", " ").split())
    return words.removeprefix("the ").removesuffix(" speaker")


def _speaker_question(speakers: dict[str, Speaker]) -> str:
    names = ", ".join(speaker.name for speaker in speakers.values())
    return f"You can choose {names}. Which speaker should I use, or would you prefer no speech?"


def _named_speaker(name: object, speakers: dict[str, Speaker]) -> str:
    if isinstance(name, str):
        key = name.strip().casefold()
        exact = [s.id for s in speakers.values() if key in {s.id, s.name.casefold()}]
        if len(exact) == 1:
            return exact[0]
        if not exact:
            label = _speaker_label(name)
            matches = []
            for speaker in speakers.values():
                labels = {_speaker_label(speaker.id), _speaker_label(speaker.name)}
                if speaker.address is not None:
                    labels = {value.removesuffix(" echo") for value in labels}
                    match = label.removesuffix(" echo") in labels
                else:
                    match = label in labels
                if label and match:
                    matches.append(speaker.id)
            if len(matches) == 1:
                return matches[0]
    raise VoiceDeliveryError(_speaker_question(speakers))


def _decision_destination(context: dict, speakers: dict[str, Speaker]) -> str:
    from decisions import DecisionDisabled, DecisionError, DecisionOption, DecisionQuestion, decide

    choices = (
        DecisionOption("origin", "Use the device the user spoke to, including when no output preference was given."),
        DecisionOption(SILENT, "The user explicitly wants no spoken result or reminder. Save any result normally."),
        DecisionOption("clarify", "The user wants a different or unclear speaker that cannot be identified."),
        *(DecisionOption(speaker.id, f"The user explicitly asks to hear it on the {speaker.name} speaker.")
          for speaker in speakers.values()),
    )
    question = DecisionQuestion(
        name="delivery",
        kind="choice",
        instructions=(
            "Choose where to speak the scheduled result or reminder. Read the full current request "
            "and relevant prior conversation. A location in the task itself, such as the city for "
            "weather, a phone contact, a quoted reminder message, or where an action is to happen, "
            "is not a speaker choice. The delivery preference must refer to where or whether to "
            "hear the result. If a requested speaker is unavailable or ambiguous, choose clarify."
        ),
        choices=choices,
    )
    evidence = json.dumps({"request": context["request"], "recent": context["recent"]}, ensure_ascii=False)
    try:
        answer = decide(evidence, (question,))["delivery"]
    except DecisionDisabled:
        return "origin"
    except DecisionError:
        print("Voice delivery decision failed. Using the default speaker.", file=sys.stderr)
        return "origin"
    choice = answer.choice
    if choice is None or (answer.probabilities or {}).get(choice, 0) < _MIN_OVERRIDE_PROBABILITY:
        return "origin"
    if choice == "clarify":
        raise VoiceDeliveryError(_speaker_question(speakers))
    return choice


def resolve_voice_delivery(requested: object = None) -> str | None:
    """Resolve a tool decision to a saved speaker ID or an explicit silent result."""
    raw_context = os.environ.get(VOICE_DELIVERY_ENV)
    try:
        context = json.loads(raw_context) if raw_context else None
        if context is not None and (
            not isinstance(context, dict) or not isinstance(context.get("request"), str)
            or not isinstance(context.get("origin"), str) or not isinstance(context.get("recent"), list)
        ):
            raise ValueError
    except ValueError:
        raise VoiceDeliveryError("I couldn't identify the originating speaker.") from None
    if requested is None and context is None:
        return None
    if isinstance(requested, dict) and requested == {"mode": "silent"}:
        return SILENT

    speakers = _speakers()
    if requested is None and context is not None:
        from decisions import decisions_enabled

        destination = _decision_destination(context, speakers) if decisions_enabled() else "origin"
    elif isinstance(requested, dict) and requested == {"mode": "origin"}:
        destination = "origin"
    elif isinstance(requested, dict) and set(requested) == {"mode", "speaker"} and requested["mode"] == "speaker":
        return _named_speaker(requested["speaker"], speakers)
    else:
        raise VoiceDeliveryError("Please choose this speaker, a named speaker, or no speech.")
    if destination == "origin":
        if context is None:
            raise VoiceDeliveryError(_speaker_question(speakers))
        destination = context["origin"]
        if destination == UNCONFIGURED_ECHO:
            return NATIVE_SPEAKER
    if destination == SILENT or destination in speakers:
        return destination
    raise VoiceDeliveryError(_speaker_question(speakers))


def speak_delivered_result(destination: str, text: str, mode: str) -> None:
    """Speak a saved result on its chosen speaker."""
    if destination == SILENT:
        return
    from speech_output import speak_native, synthesize_wav

    with config_scope(mode):
        if destination == NATIVE_SPEAKER:
            try:
                speak_native(text, mode)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                raise VoiceDeliveryError("I couldn't play the result on the native speaker.") from None
            return
        speaker = _speakers().get(destination)
        if speaker is None:
            raise VoiceDeliveryError("The saved speaker is no longer configured.")
        try:
            from echo_announcements import EchoAnnouncementError, play_echo_announcement

            host = speaker.callback_host or (get_config_value("JARVIS_SATELLITE_HOST", "") or "").strip()
            port = get_int("JARVIS_VOICE_ANNOUNCEMENT_PORT", 10401)
            if not host or speaker.address is None or speaker.key_file is None:
                raise VoiceDeliveryError("The Echo announcement address or key file is missing.")
            key = speaker.key_file.read_text(encoding="utf-8").strip()
            with tempfile.TemporaryDirectory(prefix="jarvis-voice-delivery-") as directory:
                path = Path(directory) / "announcement.wav"
                synthesize_wav(text, mode, path)
                try:
                    # Reminders and scheduled tasks use separate processes but
                    # share the announcement port.
                    lock = Path(tempfile.gettempdir()) / f"jarvis-echo-announcement-{port}.lock"
                    with FileLock(lock, timeout=35):
                        play_echo_announcement(address=speaker.address, noise_psk=key, host=host, port=port,
                                               audio_path=path, timeout=30)
                except EchoAnnouncementError as exc:
                    raise VoiceDeliveryError(str(exc)) from None
        except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
            raise VoiceDeliveryError("I couldn't deliver the result to the saved speaker.") from None
