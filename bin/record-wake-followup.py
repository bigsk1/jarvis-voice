#!/usr/bin/env python3
"""Capture a native voice follow-up after a question has finished playing."""

from __future__ import annotations

import argparse
import os
import select
import subprocess
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from tts_normalizer import strip_speech_tags_for_display  # noqa: E402

SPEECH_START_SECONDS = 4


def record_pcm(command: list[str], max_speech_seconds: float, start_seconds: float) -> bytes:
    """Start the recording budget after SoX detects speech."""
    # Keep device discovery and user ALSA configuration available to SoX.
    audio_environment = {
        key: value for key, value in os.environ.items()
        if key in {"PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "SOX_OPTS", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"}
        or key.startswith(("ALSA_", "PULSE_", "PIPEWIRE_", "LC_"))
    }
    with subprocess.Popen(command, stdout=subprocess.PIPE, env=audio_environment) as recorder:
        assert recorder.stdout is not None
        try:
            # Raw output has no header. The pipe becomes readable when SoX
            # has passed the leading-silence gate, or when the recorder exits.
            if not select.select([recorder.stdout], [], [], start_seconds)[0]:
                return b""
            pcm, _ = recorder.communicate(timeout=max_speech_seconds + 2)
            if recorder.returncode:
                raise subprocess.CalledProcessError(recorder.returncode, command)
            return pcm
        finally:
            if recorder.poll() is None:
                recorder.kill()
                recorder.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("device")
    parser.add_argument("rate", type=int)
    parser.add_argument("channels", type=int)
    parser.add_argument("max_speech_seconds", type=float)
    parser.add_argument("highpass_hz")
    parser.add_argument("pre_silence")
    parser.add_argument("start_threshold")
    parser.add_argument("post_silence")
    parser.add_argument("stop_threshold")
    parser.add_argument("--start-seconds", type=int, choices=range(1, 11), default=SPEECH_START_SECONDS)
    args = parser.parse_args()

    question = strip_speech_tags_for_display(sys.stdin.read())
    if not question.endswith("?"):
        return 0
    print("🎤 Listening for your reply…", file=sys.stderr, flush=True)
    command = [
        "sox", "-V1", "--buffer", "512", "-t", "alsa", args.device,
        "-t", "raw", "-L", "-r", str(args.rate), "-c", str(args.channels),
        "-b", "16", "-e", "signed-integer", "-",
        "highpass", args.highpass_hz,
        "silence", "1", args.pre_silence, args.start_threshold,
        "1", args.post_silence, args.stop_threshold,
        "trim", "0", str(args.max_speech_seconds),
    ]
    try:
        pcm = record_pcm(command, args.max_speech_seconds, args.start_seconds)
        max_pcm_bytes = int(args.max_speech_seconds * args.rate) * args.channels * 2
        # A recording that hit the hard limit can contain ongoing room audio or
        # a cut-off request. Only transcribe a reply that ended on its own.
        if len(pcm) >= max_pcm_bytes:
            print("Follow-up recording reached the time limit. Returning to wake-word listening.", file=sys.stderr)
            return 0
        if pcm:
            with wave.open(str(args.output), "wb") as recording:
                recording.setparams((args.channels, 2, args.rate, 0, "NONE", ""))
                recording.writeframes(pcm)
            print(question)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"❌ Follow-up recording failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
