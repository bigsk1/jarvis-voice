import asyncio
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import wave
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from services import satellite_bridge

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "lib"))

import satellite_launcher  # noqa: E402

CHAT = "/v1/chat/completions"
HEADERS = {"Authorization": "Bearer satellite-test-key"}
FIRST_TURN = {"messages": [{"role": "user", "content": "What time is it?"}]}
CONFIG = satellite_bridge.SatelliteConfig(mode="local", key="satellite-test-key", allowed_ips=frozenset({"192.0.2.7"}))
MIC = {"rate": 16000, "width": 2, "channels": 1}


@pytest.fixture
def chat(monkeypatch):
    turns = []

    def ask(query, mode, *, origin, history):
        turns.append((query, mode, history))
        return satellite_bridge.TurnReply("A spoken reply")

    monkeypatch.setattr(satellite_bridge, "ask_jarvis", ask)
    with TestClient(satellite_bridge.create_app(CONFIG), client=("192.0.2.7", 50000)) as client:
        yield client, turns


def test_chat_turn_passes_complete_text_exchanges_in_the_service_mode(chat):
    client, turns = chat
    result = client.post(CHAT, headers=HEADERS, json={
        "model": "jarvis",
        "tools": [{"type": "function", "function": {"name": "start_timer"}}],
        "messages": [
            {"role": "system", "content": "p" * 8000},
            {"role": "user", "content": "Find Amazon memory prices using SerpApi."},
            {"role": "assistant", "content": "a" * 8000, "tool_calls": [{"id": "call-1"}]},
            {"role": "tool", "content": "Device tool output"},
            {"role": "assistant", "content": "Which memory type?"},
            {"role": "user", "content": " DDR5 "},
        ],
    })

    assert result.status_code == 200
    assert result.json()["choices"][0]["message"] == {"role": "assistant", "content": "A spoken reply"}
    assert turns == [("DDR5", "local", [
        {"role": "user", "content": "Find Amazon memory prices using SerpApi."},
        {"role": "assistant", "content": "Which memory type?"},
    ])]


def test_chat_keeps_the_latest_four_exchanges_and_trims_long_text(chat):
    client, turns = chat
    older = [
        {"role": role, "content": f"{role} {index}"}
        for index in range(5) for role in ("user", "assistant")
    ]
    result = client.post(CHAT, headers=HEADERS, json={"messages": [
        {"role": "assistant", "content": "Orphaned reply"},
        *older,
        {"role": "user", "content": "a" * 8000},
        {"role": "assistant", "content": "b" * 8000 + "Which type?"},
        {"role": "user", "content": ["Ignored non-text message"]},
        {"role": "assistant", "content": "Incomplete exchange"},
        {"role": "user", "content": "DDR5"},
    ]})
    assert result.status_code == 200
    assert turns == [("DDR5", "local", [
        *older[-6:],
        {"role": "user", "content": "a" * 2048},
        {"role": "assistant", "content": "b" * (2048 - len("Which type?")) + "Which type?"},
    ])]


def test_chat_still_limits_the_current_user_message(chat):
    client, turns = chat
    assert client.post(CHAT, headers=HEADERS, json={"messages": [
        {"role": "user", "content": "x" * 6001},
    ]}).status_code == 400
    assert turns == []


@pytest.mark.parametrize("phrase", [
    "I didn't call you.",
    "Hey, I didn’t call you!",
    "HEY I DID NOT CALL YOU",
    "I didnt call you",
    "Never mind.",
    "Nevermind!",
    "never mind…",
    "Jarvis, never mind",
    "Hey Jarvis, never mind",
    "hey,never mind",
    "Hey, I wasn't talking to you.",
    "I wasn’t talking to you.",
    "I wasnt talking to you",
    "I was not talking to you.",
])
def test_echo_dismissal_acknowledges_without_running_a_turn(chat, phrase, caplog):
    client, turns = chat
    payload = {"messages": [{"role": "user", "content": phrase}]}

    with caplog.at_level("INFO", logger=satellite_bridge.REQUEST_LOG.name):
        result = client.post(CHAT, headers=HEADERS, json=payload)

    assert result.status_code == 200
    assert result.json()["choices"][0]["message"] == {"role": "assistant", "content": "Okay."}
    assert turns == []
    assert '"outcome":"voice_dismissed"' in caplog.text
    assert phrase not in caplog.text


@pytest.mark.parametrize("phrase", [
    "Translate 'I didn't call you' to Spanish.",
    "Never mind, cancel my reminder.",
    "Hey Jarvis, never mind… set a timer instead.",
])
def test_chat_does_not_dismiss_a_request_with_the_phrase_inside_it(chat, phrase):
    client, turns = chat
    result = client.post(CHAT, headers=HEADERS, json={"messages": [{"role": "user", "content": phrase}]})

    assert result.status_code == 200
    assert turns == [(phrase, "local", [])]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_chat_rejects_a_missing_or_wrong_key_before_running_a_turn(chat, headers):
    client, turns = chat
    assert client.post(CHAT, headers=headers, json=FIRST_TURN).status_code == 401
    assert turns == []


def test_chat_rejects_an_address_that_is_not_a_configured_satellite(monkeypatch):
    monkeypatch.setattr(satellite_bridge, "ask_jarvis", lambda query, mode: pytest.fail("turn ran"))
    with TestClient(satellite_bridge.create_app(CONFIG), client=("192.0.2.8", 50000)) as client:
        assert client.post(CHAT, headers=HEADERS, json=FIRST_TURN).status_code == 403


def test_chat_limits_body_size_before_running_a_turn(chat):
    client, turns = chat
    oversized = b"x" * (satellite_bridge.MAX_REQUEST_BYTES + 1)
    assert client.post(CHAT, headers=HEADERS, content=oversized).status_code == 413
    assert turns == []


def test_chat_logs_only_request_metadata(chat, caplog):
    client, _ = chat
    logger = satellite_bridge.REQUEST_LOG.name
    with caplog.at_level("INFO", logger=logger):
        result = client.post(CHAT, headers=HEADERS, params={"private": "query-marker"}, json=FIRST_TURN)
        denied = client.post(CHAT, headers={"Authorization": "Bearer rejected-key"}, json=FIRST_TURN)

    assert (result.status_code, denied.status_code) == (200, 401)
    events = [json.loads(record.message) for record in caplog.records if record.name == logger]
    assert [(event["status"], event["outcome"]) for event in events] == [(200, "ok"), (401, "rejected")]
    for event in events:
        assert event.pop("timestamp").endswith("+00:00")
        assert event.pop("duration_ms") >= 0
        assert event.pop("status") in {200, 401}
        assert event.pop("outcome") in {"ok", "rejected"}
        assert event == {
            "mode": "local", "operation": "chat", "source_ip": "192.0.2.7", "source_port": 50000,
            "destination_ip": "testserver", "destination_port": 80,
        }
    for private in (CONFIG.key, "rejected-key", "query-marker", "What time is it?", "A spoken reply"):
        assert private not in caplog.text


def test_chat_failure_keeps_exception_details_out_of_logs_and_response(chat, monkeypatch, caplog):
    client, _ = chat

    def fail(query, mode, *, origin, history):
        raise RuntimeError(query)

    monkeypatch.setattr(satellite_bridge, "ask_jarvis", fail)
    with caplog.at_level("INFO", logger=satellite_bridge.REQUEST_LOG.name):
        result = client.post(CHAT, headers=HEADERS, json=FIRST_TURN)

    assert result.status_code == 500
    assert result.json() == {"detail": "Satellite chat failed"}
    assert '"outcome":"error"' in caplog.text
    assert "What time is it?" not in caplog.text


class _FakeTurn:
    def __init__(self):
        self.stdout = io.BytesIO()
        self.killed = False

    def poll(self):
        return 0

    def kill(self):
        self.killed = True


def test_voice_turn_runs_the_wake_path_without_spoken_progress(monkeypatch):
    launched = {}

    def popen(command, **options):
        launched.update(command=command, **options)
        return _FakeTurn()

    settings = {"JARVIS_WAKE_RESPONSE_STYLE": "casual", "JARVIS_WAKE_QA_WORD_LIMIT": "40"}
    monkeypatch.setattr(satellite_bridge.subprocess, "Popen", popen)
    monkeypatch.setattr(satellite_bridge, "get_config_value", lambda key, default=None: settings.get(key, default))
    monkeypatch.setattr(satellite_bridge, "_read_turn_reply", lambda *_: b'{"ok":true,"speech":" It is noon. "}')

    assert satellite_bridge.ask_jarvis("What time is it?", "cloud", origin="living_room") == satellite_bridge.TurnReply("It is noon.")
    assert launched["command"][1:] == [
        str(PROJECT_ROOT / "orchestrator" / "orchestrator_v2.py"),
        "--json", "--request-source", "voice", "--reply-before-cleanup", "--voice-origin", "living_room",
        "cloud", "--", "What time is it?",
    ]
    assert launched["start_new_session"] is True
    assert launched["stdin"] == subprocess.DEVNULL
    assert launched["env"]["JARVIS_OVERRIDE_JARVIS_RESPONSE_STYLE"] == "casual"
    assert launched["env"]["JARVIS_OVERRIDE_JARVIS_QA_WORD_LIMIT"] == "40"
    assert "JARVIS_OVERRIDE_JARVIS_MULTI_TURN_WORD_LIMIT" not in launched["env"]


def test_satellite_voice_origin_comes_from_the_authenticated_peer(monkeypatch):
    calls = []

    def ask(query, mode, *, origin, history):
        calls.append(origin)
        return satellite_bridge.TurnReply("Ready.")

    monkeypatch.setattr(satellite_bridge, "ask_jarvis", ask)
    monkeypatch.setattr(
        satellite_bridge, "speaker_for_echo",
        lambda peer: {"192.0.2.7": "living_room"}[peer],
    )
    with TestClient(satellite_bridge.create_app(CONFIG), client=("192.0.2.7", 50000)) as client:
        response = client.post(CHAT, headers=HEADERS, json={**FIRST_TURN, "voice_origin": "native"})
    assert response.status_code == 200
    assert calls == ["living_room"]


@pytest.mark.parametrize(("output", "outcome"), [
    (b"not json", "invalid_reply"),
    (b'{"ok":false,"error":"private detail"}', "worker_error"),
    (b'{"ok":false,"completion":"unknown","speech":"private exception detail"}', "worker_error"),
    (b"", "worker_error"),
])
def test_unconfirmed_turn_gets_a_safe_reply_and_is_not_retried(monkeypatch, output, outcome):
    launches = []
    turn = _FakeTurn()

    monkeypatch.setattr(satellite_bridge.subprocess, "Popen", lambda *a, **k: launches.append(a) or turn)
    monkeypatch.setattr(satellite_bridge, "_read_turn_reply", lambda *_: output)

    reply = satellite_bridge.ask_jarvis("Set a reminder", "cloud")
    assert reply == satellite_bridge.TurnReply(satellite_bridge.UNCONFIRMED_REPLY, outcome)
    assert len(launches) == 1
    assert turn.killed is False


def test_echo_can_check_a_delayed_reply_without_running_the_request_again(tmp_path, monkeypatch):
    release = tmp_path / "release-reply"
    sent_prefix = tmp_path / "sent-prefix"
    release_cleanup = tmp_path / "release-cleanup"
    script = """
import sys
import time
from pathlib import Path

release, sent, cleanup = map(Path, sys.argv[1:])
print('{"ok":true,"speech":', end='', flush=True)
sent.touch()
while not release.exists():
    time.sleep(0.01)
print('"The call completed and the result was saved."}', flush=True)
while not cleanup.exists():
    time.sleep(0.01)
"""
    processes = []
    popen = subprocess.Popen

    def launch(_command, **options):
        child = popen([sys.executable, "-c", script, str(release), str(sent_prefix), str(release_cleanup)],
                      **options)
        processes.append(child)
        return child

    monkeypatch.setattr(satellite_bridge.subprocess, "Popen", launch)
    monkeypatch.setattr(satellite_bridge, "CHAT_REPLY_SECONDS", 0.5)
    config = replace(CONFIG, allowed_ips=frozenset({"192.0.2.7", "192.0.2.8"}))
    app = satellite_bridge.create_app(config)

    def post(client, *messages):
        result = client.post(CHAT, headers=HEADERS, json={"messages": [
            {"role": role, "content": text} for role, text in messages
        ]})
        assert result.status_code == 200
        return result.json()["choices"][0]["message"]["content"]

    def user(text):
        return "user", text

    try:
        with TestClient(app, client=("192.0.2.7", 50000)) as echo:
            original = user("Place the fixture call.")
            question = post(echo, original)
            assert sent_prefix.exists()
            assert question == satellite_bridge.PENDING_QUESTION
            assert question.endswith("?")
            followup = (original, ("assistant", question))
            assert post(echo, *followup, user("Never mind.")) == "Okay."
            assert post(echo, *followup, user("Yes, please.")) == satellite_bridge.PENDING_REPLY
            assert post(echo, *followup, user("No, thanks.")) == "Okay. You can say 'check my last request' later."
            with TestClient(app, client=("192.0.2.8", 50400)) as other_echo:
                assert post(other_echo, user("Check my last request.")) == "There's no delayed reply saved for this Echo."

            release.touch()
            deadline = time.monotonic() + 4
            reply = satellite_bridge.PENDING_REPLY
            while reply == satellite_bridge.PENDING_REPLY and time.monotonic() < deadline:
                reply = post(echo, *followup, user("Yes."))
                if reply == satellite_bridge.PENDING_REPLY:
                    time.sleep(0.01)
            assert reply == "The call completed and the result was saved."
            assert post(echo, user("Check my last request.")) == reply
            assert len(processes) == 1
            assert processes[0].poll() is None
    finally:
        release.touch()
        release_cleanup.touch()
        for child in processes:
            assert child.wait(timeout=5) == 0


def test_yes_without_the_bridge_question_is_a_normal_jarvis_turn(chat):
    client, turns = chat
    result = client.post(CHAT, headers=HEADERS, json={"messages": [
        {"role": "assistant", "content": "Should I use the second option?"},
        {"role": "user", "content": "Yes."},
    ]})
    assert result.status_code == 200
    assert turns == [("Yes.", "local", [])]


def test_satellite_receives_cli_reply_while_child_finishes_cleanup(tmp_path, monkeypatch):
    release = tmp_path / "release"
    cleanup_started = tmp_path / "cleanup-started"
    script = """
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, 'lib')
from jarvis_cli import main

release, started = map(Path, sys.argv[1:3])

class Orchestrator:
    def __init__(self, mode):
        self.registry = self

    def process(self, request, *, conversation_history, original_query, request_source, **kwargs):
        assert request == original_query == 'DDR5'
        assert request_source == 'voice'
        assert conversation_history == [
            {'role': 'user', 'content': 'Find Amazon memory prices using SerpApi.'},
            {'role': 'assistant', 'content': 'Which memory type?'},
        ]
        assert os.environ['JARVIS_OVERRIDE_AUTO_CONTEXT_ENABLED'] == 'false'
        return {'ok': True, 'speech': 'Ready now'}

    def cleanup(self):
        started.touch()
        print('cleanup diagnostics')
        os.write(1, b'native cleanup diagnostics\\n')
        for _ in range(500):
            if release.exists():
                return
            time.sleep(0.01)
        raise SystemExit(2)

raise SystemExit(main(sys.argv[3:], legacy=True, orchestrator_factory=Orchestrator,
                      load_config_fn=lambda mode: None))
"""
    processes = []
    popen = subprocess.Popen

    def launch(command, **options):
        child = popen([sys.executable, "-c", script, str(release), str(cleanup_started), *command[2:]],
                      cwd=PROJECT_ROOT, **options)
        processes.append(child)
        return child

    monkeypatch.setattr(satellite_bridge.subprocess, "Popen", launch)
    monkeypatch.setattr(satellite_bridge, "CHAT_REPLY_SECONDS", 3)
    monkeypatch.setenv("FEEDBACK_RANDOM_ENABLED", "false")
    monkeypatch.setenv("JARVIS_OVERRIDE_AUTO_CONTEXT_ENABLED", "false")
    try:
        with TestClient(satellite_bridge.create_app(CONFIG), client=("192.0.2.7", 50000)) as client:
            response = client.post(CHAT, headers=HEADERS, json={"messages": [
                {"role": "system", "content": "Device prompt"},
                {"role": "user", "content": "Find Amazon memory prices using SerpApi."},
                {"role": "assistant", "content": "Which memory type?"},
                {"role": "user", "content": "DDR5"},
            ]})
            assert response.status_code == 200
            assert response.json()["choices"][0]["message"]["content"] == "Ready now"
            assert processes[0].poll() is None
    finally:
        release.touch()
        for child in processes:
            assert child.wait(timeout=5) == 0
    assert cleanup_started.exists()


def test_satellite_does_not_announce_ready_if_chat_port_is_taken(capsys):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        config = replace(CONFIG, chat_port=occupied.getsockname()[1], speech_port=0)
        with pytest.raises(SystemExit, match="1"):
            asyncio.run(satellite_bridge.serve(config))
    assert "Satellite ready" not in capsys.readouterr().out


def test_satellite_serves_speech_and_chat_on_both_addresses(monkeypatch):
    addresses = {"127.0.0.1", "127.0.0.2"}
    speech_endpoints = []
    start_server = asyncio.start_server

    async def record_speech_sockets(*args, **kwargs):
        server = await start_server(*args, **kwargs)
        speech_endpoints.extend(sock.getsockname() for sock in server.sockets)
        return server

    async def check_connections(server):
        chat_endpoints = [sock.getsockname() for listener in server.servers for sock in listener.sockets]
        assert {host for host, _ in chat_endpoints} == addresses
        assert {host for host, _ in speech_endpoints} == addresses
        async with httpx.AsyncClient(trust_env=False) as client:
            for host, port in chat_endpoints:
                reply = await client.post(f"http://{host}:{port}{CHAT}", json=FIRST_TURN)
                assert reply.status_code == 401
        for host, port in speech_endpoints:
            reader, writer = await asyncio.open_connection(host, port)
            try:
                await satellite_bridge.write_event(writer, "describe", {})
                reply = await asyncio.wait_for(satellite_bridge.read_event(reader), 2)
                assert reply is not None and reply[0] == "info"
            finally:
                writer.close()
                await writer.wait_closed()

    monkeypatch.setattr(satellite_bridge.asyncio, "start_server", record_speech_sockets)
    monkeypatch.setattr(satellite_bridge._ChatServer, "main_loop", check_connections)
    asyncio.run(satellite_bridge.serve(replace(CONFIG, extra_hosts=("127.0.0.2",), chat_port=0, speech_port=0)))


def test_satellite_keeps_primary_listener_when_extra_address_is_busy(monkeypatch, capsys):
    async def check_primary(server):
        listening = [sock.getsockname()[0] for listener in server.servers for sock in listener.sockets]
        assert listening == ["127.0.0.1"]

    monkeypatch.setattr(satellite_bridge._ChatServer, "main_loop", check_primary)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.2", 0))
        occupied.listen()
        config = replace(CONFIG, extra_hosts=("127.0.0.2",), chat_port=occupied.getsockname()[1], speech_port=0)
        asyncio.run(satellite_bridge.serve(config))
    output = capsys.readouterr()
    assert "Satellite ready" in output.out
    assert "Skipping extra listener 127.0.0.2" in output.err


async def _speech_session(config, events):
    """Send events to a real speech server socket and collect every reply."""
    server = await asyncio.start_server(
        lambda reader, writer: satellite_bridge.handle_speech_client(reader, writer, config),
        "127.0.0.1", 0, limit=satellite_bridge.MAX_EVENT_HEADER_BYTES,
    )
    replies = []
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        try:
            for event_type, data, payload in events:
                await satellite_bridge.write_event(writer, event_type, data, payload)
            writer.write_eof()
            while (event := await asyncio.wait_for(satellite_bridge.read_event(reader), 5)) is not None:
                replies.append(event)
        except ConnectionError:
            pass  # A refused satellite is disconnected without a reply.
        writer.close()
    return replies


def test_speech_to_text_transcribes_the_streamed_utterance(monkeypatch):
    heard = {}

    def transcribe(wav_path, mode):
        with wave.open(wav_path, "rb") as wav:
            heard.update(mode=mode, rate=wav.getframerate(), channels=wav.getnchannels(), frames=wav.getnframes())
        return "turn on the lights"

    monkeypatch.setattr(satellite_bridge, "transcribe_wav", transcribe)
    half_second = b"\x01\x00" * 8000
    replies = asyncio.run(_speech_session(CONFIG, [
        ("transcribe", {"language": "en"}, b""),
        ("audio-start", MIC, b""),
        ("audio-chunk", MIC, half_second),
        ("audio-chunk", MIC, half_second),
        ("audio-stop", None, b""),
    ]))

    assert replies == [("transcript", {"text": "turn on the lights"}, b"")]
    assert heard == {"mode": "local", "rate": 16000, "channels": 1, "frames": 16000}


def test_speech_to_text_skips_the_provider_for_a_blip_and_reports_failures(monkeypatch):
    monkeypatch.setattr(satellite_bridge, "transcribe_wav", lambda path, mode: pytest.fail("provider called"))
    blip = [("audio-start", MIC, b""), ("audio-chunk", MIC, b"\x01\x00" * 800), ("audio-stop", None, b"")]
    assert asyncio.run(_speech_session(CONFIG, blip)) == [("transcript", {"text": ""}, b"")]

    def fail(path, mode):
        raise RuntimeError("private detail")

    monkeypatch.setattr(satellite_bridge, "transcribe_wav", fail)
    spoken = [("audio-start", MIC, b""), ("audio-chunk", MIC, b"\x01\x00" * 16000), ("audio-stop", None, b"")]
    assert asyncio.run(_speech_session(CONFIG, spoken)) == [("error", {"text": "Speech to text failed"}, b"")]


def test_text_to_speech_streams_sixteen_bit_mono_audio(monkeypatch):
    pcm = bytes(range(256)) * 80
    monkeypatch.setattr(satellite_bridge, "synthesize_pcm", lambda text, mode: pcm if text == "Hello there" else b"")
    replies = asyncio.run(_speech_session(CONFIG, [("synthesize", {"text": "Hello there", "voice": {"name": "jarvis"}}, b"")]))

    speech_format = {"rate": satellite_bridge.SPEECH_RATE, "width": 2, "channels": 1}
    assert replies[0] == ("audio-start", speech_format, b"")
    assert replies[-1] == ("audio-stop", {}, b"")
    assert all(event_type == "audio-chunk" and data == speech_format for event_type, data, _ in replies[1:-1])
    assert b"".join(payload for _, _, payload in replies[1:-1]) == pcm


def test_speech_timeout_does_not_log_spoken_text(monkeypatch, caplog, capsys):
    def timeout(text, mode):
        raise subprocess.TimeoutExpired(["say-local.sh", text], timeout=5)

    monkeypatch.setattr(satellite_bridge, "synthesize_pcm", timeout)
    logger = satellite_bridge.REQUEST_LOG.name
    with caplog.at_level("INFO", logger=logger):
        replies = asyncio.run(_speech_session(CONFIG, [("synthesize", {"text": "private speech"}, b"")]))

    assert replies == [("error", {"text": "Text to speech failed"}, b"")]
    (event,) = (json.loads(record.message) for record in caplog.records if record.name == logger)
    assert (event["operation"], event["outcome"], event["source_ip"]) == ("tts", "timeout", "127.0.0.1")
    assert event["source_port"] > 0 and event["destination_port"] > 0
    assert "private speech" not in caplog.text + capsys.readouterr().err


def test_describe_lists_one_installed_english_voice():
    (event_type, info, _), = asyncio.run(_speech_session(CONFIG, [("describe", None, b"")]))
    assert event_type == "info"
    assert [voice["name"] for voice in info["tts"][0]["voices"] if voice["installed"]] == ["jarvis"]
    assert info["tts"][0]["voices"][0]["languages"] == ["en"]
    assert info["asr"][0]["models"][0]["installed"] is True


def test_speech_server_closes_on_an_address_that_is_not_allowed(monkeypatch):
    monkeypatch.setattr(satellite_bridge, "synthesize_pcm", lambda text, mode: pytest.fail("provider called"))
    nobody = satellite_bridge.SatelliteConfig(mode="local", key="k")
    monkeypatch.setattr(satellite_bridge.SatelliteConfig, "allows", lambda self, peer: False)
    assert asyncio.run(_speech_session(nobody, [("synthesize", {"text": "Hello"}, b"")])) == []


def test_only_this_host_and_listed_satellites_are_allowed():
    assert CONFIG.allows("192.0.2.7") and CONFIG.allows("127.0.0.1") and CONFIG.allows("::ffff:192.0.2.7")
    assert not CONFIG.allows("192.0.2.8") and not CONFIG.allows("") and not CONFIG.allows(None)


@pytest.mark.parametrize("entrypoint", ["say.sh", "say-local.sh"])
def test_say_scripts_hand_over_the_file_without_playing_it(tmp_path, entrypoint):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_lib = tmp_path / "lib"
    fake_lib.mkdir()
    for name in (entrypoint, "tts-common.sh"):
        shutil.copy(PROJECT_ROOT / "bin" / name, fake_bin)
    (fake_lib / "config_loader.sh").write_text('''load_config() {
    AUDIO_DIR="$TEST_AUDIO_DIR"
    TTS_PROVIDER_OVERRIDE=qwen3-tts
    RATE=22050
    OUT_DEV=default
}
''')
    for name, body in {
        "aplay": 'touch "$PLAYED"',
        "curl": 'while [ "$1" != -o ]; do shift; done\nprintf speech > "$2"\nprintf 200',
        "ffmpeg": 'printf speech > "${@: -1}"',
        "jq": "printf '{}'",
        "sox": 'cp "$1" "$4"',
    }.items():
        script = fake_bin / name
        script.write_text(f"#!/bin/bash\nset -eu\n{body}\n")
        script.chmod(0o755)

    audio_dir = tmp_path / "audio"
    output = tmp_path / "satellite.wav"
    environment = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}", "PLAYED": str(tmp_path / "played"),
        "TEST_AUDIO_DIR": str(audio_dir), "JARVIS_TTS_OUTPUT_FILE": str(output),
        "TTS_PLAYBACK_LOCK_FILE": str(tmp_path / "tts.lock"),
    }
    command = ["bash", str(fake_bin / entrypoint), "Test speech"]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=5)

    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == b"speech" and not list(audio_dir.rglob("*.wav"))
    assert not (tmp_path / "played").exists()

    del environment["JARVIS_TTS_OUTPUT_FILE"]
    assert subprocess.run(command, env=environment, capture_output=True, timeout=5).returncode == 0
    assert (tmp_path / "played").exists() and list(audio_dir.rglob("*.wav"))


def test_wake_listener_starts_a_satellite_only_when_enabled(monkeypatch):
    launches = []
    process = _FakeTurn()
    monkeypatch.setattr(process, "wait", lambda: 0, raising=False)
    monkeypatch.setattr(satellite_launcher.subprocess, "Popen", lambda command, **options: launches.append(command) or process)
    monkeypatch.setattr(satellite_launcher, "get_bool", lambda key, default=False: default)
    assert satellite_launcher.start_satellite("cloud") is None and launches == []

    monkeypatch.setattr(satellite_launcher, "get_bool", lambda key, default=False: key == "JARVIS_SATELLITE_ENABLED")
    assert satellite_launcher.start_satellite("local") is process
    assert launches[0][1:] == ["-m", "services.satellite_bridge", "--mode", "local", "--parent-pid", str(os.getpid())]
