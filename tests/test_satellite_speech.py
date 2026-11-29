import asyncio
import os
import signal
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
import speech_output

from services import satellite_bridge


@pytest.mark.parametrize("returncode", [0, 1])
def test_transcription_uses_native_stt_with_selected_mode(monkeypatch, returncode):
    def transcribe(command, **options):
        assert command[1:] == [
            str(satellite_bridge.PROJECT_ROOT / "bin" / "stt.py"), "--mode", "local", "input.wav",
        ]
        assert options["timeout"] == satellite_bridge.STT_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(command, returncode, "  Sample transcription\n", "private diagnostic")

    monkeypatch.setattr(satellite_bridge.subprocess, "run", transcribe)
    if returncode:
        with pytest.raises(RuntimeError, match="^Speech to text failed$"):
            satellite_bridge.transcribe_wav("input.wav", "local")
    else:
        assert satellite_bridge.transcribe_wav("input.wav", "local") == "Sample transcription"


@pytest.mark.parametrize(("mode", "settings", "text", "expected"), [
    ("local", {}, "Hello [pause:0.4s] there.", "Hello [pause:0.4s] there."),
    ("local", {"TTS_PROVIDER": "qwen3-tts"}, "Hello [pause:0.4s] there.", "Hello there."),
    ("cloud", {"TTS_PROVIDER_OVERRIDE": "xai"}, "[laugh] Hello.", "[laugh] Hello."),
    ("cloud", {}, "🔥", "Done. I shared the details in chat."),
])
def test_satellite_normalizes_for_native_playback_and_restricts_conversion(
    monkeypatch, mode, settings, text, expected,
):
    def say(command, *, env, **kwargs):
        script = "say.sh" if mode == "cloud" else "say-local.sh"
        assert command == [str(satellite_bridge.PROJECT_ROOT / "bin" / script), expected]
        Path(env["JARVIS_TTS_OUTPUT_FILE"]).write_bytes(b"fake provider output")
        process = Mock()
        process.wait.return_value = 0
        return nullcontext(process)

    def convert(command, *, env, **kwargs):
        assert command[:2] == ["ffmpeg", "-nostdin"]
        assert Path(command[command.index("-i") + 1]).read_bytes() == b"fake provider output"
        assert env["JARVIS_RESTRICTED_TOOL_ENV"] == "1"
        assert "JARVIS_SATELLITE_KEY" not in env
        assert "OPENAI_API_KEY" not in env
        assert Path(env["HOME"]).is_dir()
        return subprocess.CompletedProcess(command, 0, stdout=b"\x01\x00")

    monkeypatch.setenv("JARVIS_SATELLITE_KEY", "example-satellite-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "example-provider-secret")
    monkeypatch.setattr(speech_output, "get_config_value", lambda key, default=None: settings.get(key, default))
    monkeypatch.setattr(speech_output, "export_config_environment", lambda selected_mode: {})
    monkeypatch.setattr(speech_output.subprocess, "Popen", say)
    monkeypatch.setattr(speech_output.subprocess, "run", convert)

    assert satellite_bridge.synthesize_pcm(text, mode) == b"\x01\x00"


@pytest.mark.skipif(os.name != "posix", reason="The native speech scripts use POSIX process groups")
def test_timed_out_satellite_tts_kills_the_shell_and_its_children(monkeypatch, tmp_path):
    deadline = speech_output.TTS_TIMEOUT_SECONDS
    wav_path = tmp_path / "speech.wav"
    process = Mock(pid=12345)
    process.wait.side_effect = [subprocess.TimeoutExpired("say.sh", deadline), -signal.SIGKILL]
    popen = Mock(return_value=nullcontext(process))
    kill_group = Mock()
    monkeypatch.setattr(speech_output, "export_config_environment", lambda selected_mode: {})
    monkeypatch.setattr(speech_output.subprocess, "Popen", popen)
    monkeypatch.setattr(speech_output.os, "killpg", kill_group)

    with pytest.raises(subprocess.TimeoutExpired):
        speech_output._say("Spoken words", "cloud", output_file=wav_path)

    [command] = popen.call_args.args
    assert command == [str(satellite_bridge.PROJECT_ROOT / "bin" / "say.sh"), "Spoken words"]
    assert popen.call_args.kwargs["env"]["JARVIS_TTS_OUTPUT_FILE"] == str(wav_path)
    assert popen.call_args.kwargs["start_new_session"] is True
    kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
    assert process.wait.call_args_list[0].kwargs == {"timeout": deadline}
    assert process.wait.call_count == 2


def test_stalled_speech_connection_bounds_writes_and_shutdown(monkeypatch):
    class StalledWriter:
        def __init__(self):
            self.transport = Mock()

        def get_extra_info(self, key):
            return ("127.0.0.1", 50000 if key == "peername" else 10300)

        def write(self, data):
            pass

        def close(self):
            pass

        async def drain(self):
            await asyncio.Future()

        async def wait_closed(self):
            await asyncio.Future()

    async def run_session():
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"type":"describe"}\n')
        writer = StalledWriter()
        config = satellite_bridge.SatelliteConfig(mode="local", key="test")
        await asyncio.wait_for(satellite_bridge.handle_speech_client(reader, writer, config), 1)
        writer.transport.abort.assert_called_once_with()

    monkeypatch.setattr(satellite_bridge, "SPEECH_WRITE_TIMEOUT_SECONDS", 0.01)
    asyncio.run(run_session())
