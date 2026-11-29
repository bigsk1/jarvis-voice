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
except ModuleNotFoundError as exc:
    if exc.name != "config_loader":
        raise
    from lib.config_loader import config_scope, get_config_value, get_int

VOICE_DELIVERY_ENV = "JARVIS_INTERNAL_VOICE_DELIVERY"
NATIVE_SPEAKER = "native"
UNCONFIGURED_ECHO = "unconfigured_echo"
SILENT = "silent"
_MIN_OVERRIDE_PROBABILITY = 0.80
_SPEAKER_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_RESERVED_IDS = {NATIVE_SPEAKER, UNCONFIGURED_ECHO, SILENT, "origin", "clarify"}
_VOICE_CONTEXT: ContextVar[str | None] = ContextVar("voice_delivery_context", default=None)


class VoiceDeliveryError(ValueError):
    """A user-safe error about the selection or use of a voice destination."""


@dataclass(frozen=True)
class Speaker:
    id: str
    name: str
    address: str | None = None
    key_file: Path | None = None


def _ip_address(address: str) -> str:
    ip = ipaddress.ip_address(address)
    return str(ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else str(ip)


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
            speakers[identifier] = Speaker(identifier, name.strip(), address, Path(key_file).expanduser())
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
) -> Iterator[None]:
    """Keep the authenticated origin and relevant utterances for this CLI turn."""
    recent = [{"role": message["role"], "content": message["content"][:600]} for message in history[-2:]]
    value = json.dumps({"origin": origin, "request": transcript[:6000], "recent": recent})
    token = _VOICE_CONTEXT.set(value)
    try:
        yield
    finally:
        _VOICE_CONTEXT.reset(token)


def export_voice_delivery_context() -> str | None:
    """Serialize turn context for the two tools that can save a voice destination."""
    return _VOICE_CONTEXT.get()


def stored_voice_delivery(metadata: object) -> str | None:
    """Read the destination from new records and tolerate older metadata."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    value = metadata.get("voice_delivery") if isinstance(metadata, dict) else None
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

            host = (get_config_value("JARVIS_SATELLITE_HOST", "") or "").strip()
            port = get_int("JARVIS_VOICE_ANNOUNCEMENT_PORT", 10401)
            if not host or speaker.address is None or speaker.key_file is None:
                raise VoiceDeliveryError("The Echo announcement address or key file is missing.")
            key = speaker.key_file.read_text(encoding="utf-8").strip()
            with tempfile.TemporaryDirectory(prefix="jarvis-voice-delivery-") as directory:
                path = Path(directory) / "announcement.wav"
                synthesize_wav(text, mode, path)
                try:
                    # Reminders and scheduled tasks use separate processes but
                    # serve audio on the same LAN port.
                    lock = Path(tempfile.gettempdir()) / f"jarvis-echo-announcement-{port}.lock"
                    with FileLock(lock, timeout=35):
                        play_echo_announcement(address=speaker.address, noise_psk=key, host=host, port=port,
                                               audio_path=path, timeout=30)
                except EchoAnnouncementError as exc:
                    raise VoiceDeliveryError(str(exc)) from None
        except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
            raise VoiceDeliveryError("I couldn't deliver the result to the saved speaker.") from None
