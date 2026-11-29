"""Render or play Jarvis speech using the selected mode's native TTS scripts."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import wave
from pathlib import Path

from config_loader import export_config_environment, get_config_value
from security_utils import sanitize_for_speech
from speech_child_environment import speech_child_environment
from tts_normalizer import normalize_tts_text
from tts_style_tags import speech_tag_options

_ROOT = Path(__file__).resolve().parents[1]
SPEECH_RATE = 22050
MAX_SPEECH_BYTES = 7 * 1024 * 1024
MAX_SPEECH_TEXT_CHARS = 6000
TTS_TIMEOUT_SECONDS = 200


def _say(text: str, mode: str, *, output_file: Path | None = None) -> None:
    script = _ROOT / "bin" / ("say.sh" if mode == "cloud" else "say-local.sh")
    environment = export_config_environment(mode)
    environment.pop("JARVIS_TTS_OUTPUT_FILE", None)
    if output_file is not None:
        environment["JARVIS_TTS_OUTPUT_FILE"] = str(output_file)
    with subprocess.Popen(
        [str(script), text], env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    ) as process:
        try:
            status = process.wait(timeout=TTS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            process.wait()
            raise
    if status != 0:
        raise RuntimeError("Text to speech failed")


def speak_native(text: str, mode: str) -> None:
    """Send a completed answer to the host's speaker."""
    spoken = sanitize_for_speech(
        text,
        **speech_tag_options(
            get_config_value("TTS_PROVIDER", ""), get_config_value("ELEVENLABS_TTS_MODEL", ""),
        ),
    ).strip()
    if not spoken:
        raise RuntimeError("No text to speak")
    _say(spoken, mode)


def synthesize_pcm(text: str, mode: str) -> bytes:
    """Render 16-bit mono PCM without playing it on the host."""
    if not text.strip():
        return b""
    default_provider = "openai" if mode == "cloud" else "kokoro"
    provider = (
        get_config_value("TTS_PROVIDER_OVERRIDE", "")
        or get_config_value("TTS_PROVIDER", "")
        or default_provider
    )
    if mode == "local" and provider != "qwen3-tts":
        provider = "kokoro"
    spoken = normalize_tts_text(
        text[:MAX_SPEECH_TEXT_CHARS],
        **speech_tag_options(provider, get_config_value("ELEVENLABS_TTS_MODEL", "") or ""),
    ).strip() or "Done. I shared the details in chat."
    with tempfile.TemporaryDirectory(prefix="jarvis-speech-output-") as scratch:
        source = Path(scratch) / "speech.wav"
        _say(spoken, mode, output_file=source)
        with speech_child_environment(dict(os.environ)) as child_environment:
            converted = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source),
                 "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(SPEECH_RATE), "-"],
                capture_output=True, timeout=60, check=False, env=child_environment,
            )
    if converted.returncode != 0 or not converted.stdout:
        raise RuntimeError("Text to speech conversion failed")
    return converted.stdout[: MAX_SPEECH_BYTES - MAX_SPEECH_BYTES % 2]


def synthesize_wav(text: str, mode: str, output: Path) -> None:
    """Render a file accepted by the Echo's announcement player."""
    pcm = synthesize_pcm(text, mode)
    if not pcm:
        raise RuntimeError("No text to speak")
    with wave.open(str(output), "wb") as wav:
        wav.setparams((1, 2, SPEECH_RATE, 0, "NONE", ""))
        wav.writeframes(pcm)
