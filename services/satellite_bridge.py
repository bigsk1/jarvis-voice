"""Serve a TECHO5 voice satellite from the wake listener's own speech path.

The satellite detects the wake word and owns its microphone and speaker. This
process gives it the three servers its standalone voice mode needs, each one
backed by what the native wake listener already runs in the same mode:

- Wyoming speech to text  -> ``bin/stt.py``
- Wyoming text to speech  -> ``bin/say.sh`` / ``bin/say-local.sh`` (file output)
- OpenAI-style chat       -> ``orchestrator/orchestrator_v2.py`` as a voice turn
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import wave
from concurrent.futures import Future
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from secrets import compare_digest
from socket import AF_INET, AF_INET6, create_server, socket

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import ClientDisconnect

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "lib"))

from config_loader import get_bool, get_config_value, get_int, load_config  # noqa: E402
from jarvis_cli import MAX_VOICE_HISTORY_CHARS, MAX_VOICE_HISTORY_MESSAGES  # noqa: E402
from speech_output import SPEECH_RATE, synthesize_pcm  # noqa: E402
from voice_delivery import speaker_for_echo  # noqa: E402
from voice_dismissal import is_voice_dismissal  # noqa: E402

MAX_REQUEST_BYTES = 64 * 1024
MAX_EVENT_HEADER_BYTES = 64 * 1024
MAX_EVENT_PAYLOAD_BYTES = 1024 * 1024
# 90 seconds of the satellite's 16 kHz 16-bit mono microphone.
MAX_UTTERANCE_BYTES = 16000 * 2 * 90
MIN_UTTERANCE_SECONDS = 0.3
SPEECH_CHUNK_BYTES = 8192
STT_TIMEOUT_SECONDS = 90
SPEECH_WRITE_TIMEOUT_SECONDS = 10
# The satellite gives up on a chat reply after 60 seconds.
CHAT_REPLY_SECONDS = 55
CHAT_REAP_SECONDS = 900
IDLE_SECONDS = 60
UNCONFIRMED_REPLY = "Jarvis did not confirm that request. Check whether it finished before trying again."
PENDING_QUESTION = "I'm still waiting for the result. Would you like me to check again?"
PENDING_REPLY = "The result is still pending. Say 'check my last request' in a moment."
CHECK_LAST_REQUEST = {
    "check my last request",
    "check the last request",
    "what happened to my last request",
    "what happened with my last request",
}
YES_TO_CHECK = {"yes", "yes please", "yes, please", "yeah", "sure", "please do"}
NO_TO_CHECK = {"no", "no thanks", "no, thanks", "no thank you", "no, thank you"}
VOICE_NAME = "jarvis"
CHAT_PATH = "/v1/chat/completions"
REQUEST_LOG = logging.getLogger("jarvis.satellite.requests")
REQUEST_LOG_PATH = PROJECT_ROOT / "logs" / "satellite-requests.jsonl"


@dataclass(frozen=True)
class SatelliteConfig:
    mode: str
    key: str
    host: str = "127.0.0.1"
    chat_port: int = 8879
    speech_port: int = 10300
    allowed_ips: frozenset[str] = frozenset()
    extra_hosts: tuple[str, ...] = ()

    def allows(self, peer: str | None) -> bool:
        """Accept this host and the listed satellites; refuse every other peer."""
        try:
            address = ipaddress.ip_address(peer or "")
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return address.is_loopback or str(address) in self.allowed_ips


def load_satellite_config(mode: str) -> SatelliteConfig:
    """Read the selected mode's satellite settings."""
    load_config(mode)
    key = (get_config_value("JARVIS_SATELLITE_KEY", "") or "").strip()
    if not key:
        raise ValueError(f"Set JARVIS_SATELLITE_KEY in config/{mode}.env")
    allowed = set()
    for item in (get_config_value("JARVIS_SATELLITE_ALLOWED_IPS", "") or "").split(","):
        if item.strip():
            allowed.add(str(ipaddress.ip_address(item.strip())))
    host = (get_config_value("JARVIS_SATELLITE_HOST", "") or "127.0.0.1").strip()
    extra_hosts = tuple(dict.fromkeys(
        str(ipaddress.ip_address(item.strip()))
        for item in (get_config_value("JARVIS_SATELLITE_EXTRA_HOSTS", "") or "").split(",")
        if item.strip()
    ))
    if extra_hosts:
        host = str(ipaddress.ip_address(host))
        if any(ipaddress.ip_address(address).is_unspecified for address in (host, *extra_hosts)):
            raise ValueError("Satellite listeners must use explicit IP addresses with extra hosts")
        extra_hosts = tuple(address for address in extra_hosts if address != host)
    return SatelliteConfig(
        mode=mode,
        key=key,
        host=host,
        chat_port=get_int("JARVIS_SATELLITE_CHAT_PORT", 8879),
        speech_port=get_int("JARVIS_SATELLITE_SPEECH_PORT", 10300),
        allowed_ips=frozenset(allowed),
        extra_hosts=extra_hosts,
    )


def _configure_request_logging() -> None:
    REQUEST_LOG.setLevel(logging.INFO)
    REQUEST_LOG.propagate = False
    REQUEST_LOG.addHandler(logging.StreamHandler())
    try:
        REQUEST_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        REQUEST_LOG.addHandler(RotatingFileHandler(
            REQUEST_LOG_PATH, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8",
        ))
    except OSError:
        print("[satellite] Request log file unavailable. Logging to the terminal.", file=sys.stderr, flush=True)


def _log_request(
    mode: str, operation: str, peer: tuple[str, int] | None, listener: tuple[str, int] | None,
    started: float, outcome: str, *, status: int | None = None,
) -> None:
    # Log only socket metadata and fixed labels. Exception messages can include speech or credentials.
    event = {
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "mode": mode,
        "operation": operation,
        "source_ip": peer[0] if peer else None,
        "source_port": peer[1] if peer else None,
        "destination_ip": listener[0] if listener else None,
        "destination_port": listener[1] if listener else None,
        "outcome": outcome,
        "duration_ms": round((time.monotonic() - started) * 1000),
    }
    if status is not None:
        event["status"] = status
    REQUEST_LOG.info("%s", json.dumps(event, separators=(",", ":")))


# ---- The wake listener's speech path, one step at a time ----

def transcribe_wav(wav_path: str, mode: str) -> str:
    """Transcribe one utterance with the mode's configured STT provider."""
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "bin" / "stt.py"), "--mode", mode, wav_path],
        capture_output=True,
        text=True,
        timeout=STT_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Speech to text failed")
    return result.stdout.strip()


def _wake_turn_environment() -> dict[str, str]:
    """Apply the wake listener's response style, as question-orchestrator.sh does."""
    environment = dict(os.environ)
    style = (get_config_value("JARVIS_WAKE_RESPONSE_STYLE", "auto") or "auto").strip().lower()
    environment["JARVIS_OVERRIDE_JARVIS_RESPONSE_STYLE"] = style if style in {"auto", "casual"} else "auto"
    for wake_key, override in (
        ("JARVIS_WAKE_QA_WORD_LIMIT", "JARVIS_OVERRIDE_JARVIS_QA_WORD_LIMIT"),
        ("JARVIS_WAKE_MULTI_TURN_WORD_LIMIT", "JARVIS_OVERRIDE_JARVIS_MULTI_TURN_WORD_LIMIT"),
    ):
        value = (get_config_value(wake_key, "") or "").strip()
        if value:
            environment[override] = value
    return environment


@dataclass(frozen=True)
class TurnReply:
    speech: str = UNCONFIRMED_REPLY
    outcome: str = "ok"
    pending: Future[TurnReply] | None = None


def _read_turn_reply(process: subprocess.Popen[bytes], deadline: float, output: bytearray) -> bytes:
    """Read the CLI's one JSON line without waiting for the process to exit."""
    assert process.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                return bytes(output)
            line, newline, _ = chunk.partition(b"\n")
            output.extend(line)
            if newline:
                return bytes(output)


def ask_jarvis(
    query: str, mode: str, *, origin: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> TurnReply:
    """Run one voice turn and return the speech Jarvis prepared for it.

    Spoken progress stays off: it would play on this host's speaker, not the
    satellite's. A turn that outlasts the satellite's wait keeps running and
    hands its eventual reply to the bridge for a status check.
    """
    deadline = time.monotonic() + CHAT_REPLY_SECONDS
    voice_options = ["--voice-origin", origin] if origin is not None else []
    with ExitStack() as inputs:
        stdin = subprocess.DEVNULL
        if history:
            history_input = inputs.enter_context(tempfile.TemporaryFile())
            history_input.write(json.dumps(history, ensure_ascii=False).encode("utf-8"))
            history_input.seek(0)
            stdin = history_input.fileno()
            voice_options.append("--voice-history-stdin")
        process = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "orchestrator" / "orchestrator_v2.py"),
             "--json", "--request-source", "voice", "--reply-before-cleanup", *voice_options,
             mode, "--", query],
            env=_wake_turn_environment(),
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    output = bytearray()
    try:
        reply = _parse_turn_reply(_read_turn_reply(process, deadline, output))
    except TimeoutError:
        pending: Future[TurnReply] = Future()
        threading.Thread(target=_finish_delayed_turn, args=(process, output, pending), daemon=True).start()
        return TurnReply(PENDING_QUESTION, "timeout", pending)
    except OSError:
        reply = TurnReply(outcome="worker_error")
    threading.Thread(target=_reap, args=(process, CHAT_REAP_SECONDS), daemon=True).start()
    return reply


def _parse_turn_reply(output: bytes) -> TurnReply:
    if not output:
        return TurnReply(outcome="worker_error")
    try:
        result = json.loads(output)
    except ValueError:
        return TurnReply(outcome="invalid_reply")
    if not isinstance(result, dict):
        return TurnReply(outcome="invalid_reply")
    if result.get("completion") == "unknown":
        return TurnReply(outcome="worker_error")
    speech = result.get("speech")
    outcome = "ok" if result.get("ok") is True else "worker_error"
    if isinstance(speech, str) and speech.strip():
        return TurnReply(speech.strip(), outcome)
    return TurnReply(outcome="worker_error" if outcome == "worker_error" else "invalid_reply")


def _finish_delayed_turn(
    process: subprocess.Popen[bytes], output: bytearray, pending: Future[TurnReply],
) -> None:
    deadline = time.monotonic() + CHAT_REAP_SECONDS
    try:
        reply = _parse_turn_reply(_read_turn_reply(process, deadline, output))
    except TimeoutError:
        reply = TurnReply(outcome="timeout")
    except OSError:
        reply = TurnReply(outcome="worker_error")
    pending.set_result(reply)
    _reap(process, max(0, deadline - time.monotonic()))


def _reap(process: subprocess.Popen[bytes], timeout: float) -> None:
    if process.poll() is not None:
        assert process.stdout is not None
        process.stdout.close()
        return
    try:
        process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()


# ---- Chat endpoint ----

class ChatMessage(BaseModel):
    role: str
    content: str | None = Field(default=None, max_length=6000)


class ChatRequest(BaseModel):
    messages: list[object] = Field(min_length=1, max_length=64)
    stream: bool = False


def _voice_history(messages: list[object]) -> list[dict[str, str]]:
    """Keep complete text exchanges and leave device instructions and tool data out."""
    history: list[dict[str, str]] = []
    user_text = ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if role == "user":
            user_text = content.strip() if isinstance(content, str) else ""
        elif role == "assistant" and user_text and not message.get("tool_calls"):
            if isinstance(content, str) and content.strip():
                history.extend((
                    {"role": "user", "content": user_text[:MAX_VOICE_HISTORY_CHARS]},
                    {"role": "assistant", "content": content.strip()[-MAX_VOICE_HISTORY_CHARS:]},
                ))
                user_text = ""
    return history[-MAX_VOICE_HISTORY_MESSAGES:]


def create_app(config: SatelliteConfig) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    delayed_turns: dict[str, tuple[float, Future[TurnReply]]] = {}

    @app.middleware("http")
    async def log_chat(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method != "POST" or request.scope["path"] != CHAT_PATH:
            return await call_next(request)

        started = time.monotonic()
        try:
            response = await call_next(request)
        except ClientDisconnect:
            response = Response(status_code=400)
            outcome = "disconnected"
        except Exception:
            response = JSONResponse({"detail": "Satellite chat failed"}, status_code=500)
            outcome = "error"
        else:
            if response.status_code >= 500:
                outcome = "error"
            elif response.status_code >= 400:
                outcome = "rejected"
            else:
                outcome = getattr(request.state, "turn_outcome", "ok")
        _log_request(
            config.mode, "chat", request.client, request.scope.get("server"), started, outcome,
            status=response.status_code,
        )
        return response

    @app.post(CHAT_PATH)
    async def chat(request: Request) -> JSONResponse:
        started = time.monotonic()
        peer = request.client.host if request.client else None
        if peer is None or not config.allows(peer):
            raise HTTPException(403, "This address is not a configured satellite")
        scheme, _, supplied_key = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not compare_digest(supplied_key.encode(), config.key.encode()):
            raise HTTPException(401, "Invalid satellite key", headers={"WWW-Authenticate": "Bearer"})

        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "Satellite request is too large")
            payload.extend(chunk)
        try:
            body = ChatRequest.model_validate_json(payload)
            current = ChatMessage.model_validate(body.messages[-1])
        except ValidationError:
            raise HTTPException(400, "Invalid satellite chat request") from None

        query = (current.content or "").strip()
        if body.stream or current.role != "user" or not query:
            raise HTTPException(400, "Expected a non-streaming request ending in user text")

        # A bare yes/no only answers our question if the Echo sent it back
        # as the immediately preceding reply. The result is scoped to this peer.
        words = " ".join(query.lower().rstrip(".?!").split())
        delayed = delayed_turns.get(peer)
        previous = body.messages[-2] if len(body.messages) > 1 else None
        answering_check = (
            delayed is not None and isinstance(previous, dict)
            and previous.get("role") == "assistant" and previous.get("content") == PENDING_QUESTION
        )
        if is_voice_dismissal(query):
            reply = TurnReply("Okay.", "voice_dismissed")
        elif answering_check and words in NO_TO_CHECK:
            reply = TurnReply("Okay. You can say 'check my last request' later.")
        elif words in CHECK_LAST_REQUEST or (answering_check and words in YES_TO_CHECK):
            if delayed is None:
                reply = TurnReply("There's no delayed reply saved for this Echo.")
            elif delayed[1].done():
                reply = delayed[1].result()
            else:
                reply = TurnReply(PENDING_REPLY, "pending")
        else:
            reply = await run_in_threadpool(
                ask_jarvis, query, config.mode,
                origin=speaker_for_echo(peer), history=_voice_history(body.messages[:-1]),
            )
            delayed = delayed_turns.get(peer)
            if reply.pending is not None and (delayed is None or started >= delayed[0]):
                delayed_turns[peer] = started, reply.pending
        request.state.turn_outcome = reply.outcome
        return JSONResponse(
            {"choices": [{"message": {"role": "assistant", "content": reply.speech}}]},
            headers={"Cache-Control": "no-store"},
        )

    return app


# ---- Wyoming speech server ----

async def read_event(reader: asyncio.StreamReader) -> tuple[str, dict, bytes] | None:
    """Read one Wyoming event: a JSON header line, then optional data and payload."""
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError:
        return None
    header = json.loads(line)
    if not isinstance(header, dict):
        raise ValueError("Wyoming header must be an object")
    data_length = int(header.get("data_length") or 0)
    payload_length = int(header.get("payload_length") or 0)
    if not 0 <= data_length <= MAX_EVENT_HEADER_BYTES or not 0 <= payload_length <= MAX_EVENT_PAYLOAD_BYTES:
        raise ValueError("Wyoming event is too large")
    data = header.get("data") if isinstance(header.get("data"), dict) else {}
    if data_length:
        extra = json.loads(await reader.readexactly(data_length))
        if isinstance(extra, dict):
            data = {**data, **extra}
    payload = await reader.readexactly(payload_length) if payload_length else b""
    return str(header.get("type") or ""), data, payload


async def write_event(
    writer: asyncio.StreamWriter, event_type: str, data: dict | None = None, payload: bytes = b""
) -> None:
    body = json.dumps(data).encode() if data else b""
    header = {"type": event_type, "data_length": len(body), "payload_length": len(payload)}
    writer.write(json.dumps(header).encode() + b"\n" + body + payload)
    async with asyncio.timeout(SPEECH_WRITE_TIMEOUT_SECONDS):
        await writer.drain()


def _service_info() -> dict:
    attribution = {"name": "Jarvis", "url": ""}
    entry = {
        "name": VOICE_NAME,
        "description": "Jarvis's configured speech provider",
        "attribution": attribution,
        "installed": True,
        "version": None,
    }
    voice = {**entry, "languages": ["en"]}
    return {
        "asr": [{**entry, "models": [voice]}],
        "tts": [{**entry, "voices": [voice]}],
    }


def _write_wav(path: str, pcm: bytes, audio_format: dict) -> float:
    rate = int(audio_format.get("rate") or 16000)
    width = int(audio_format.get("width") or 2)
    channels = int(audio_format.get("channels") or 1)
    if rate <= 0 or width not in (1, 2, 4) or channels not in (1, 2):
        raise ValueError("Unsupported satellite audio format")
    with wave.open(path, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return len(pcm) / (rate * width * channels)


async def _transcribe(pcm: bytes, audio_format: dict, mode: str) -> str:
    with tempfile.TemporaryDirectory(prefix="jarvis-satellite-") as scratch:
        wav_path = os.path.join(scratch, "utterance.wav")
        if _write_wav(wav_path, pcm, audio_format) < MIN_UTTERANCE_SECONDS:
            return ""
        return await asyncio.to_thread(transcribe_wav, wav_path, mode)


async def handle_speech_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, config: SatelliteConfig
) -> None:
    """Serve one satellite connection: describe, transcribe, or synthesize."""
    peer = writer.get_extra_info("peername")
    listener = writer.get_extra_info("sockname")
    started = time.monotonic()
    operation = "speech"
    outcome = "cancelled"
    try:
        if not config.allows(peer[0] if peer else None):
            outcome = "rejected"
            return
        utterance = bytearray()
        audio_format: dict = {}
        while True:
            event = await asyncio.wait_for(read_event(reader), IDLE_SECONDS)
            if event is None:
                outcome = "disconnected"
                return
            event_type, data, payload = event
            if event_type == "describe":
                operation, started = "describe", time.monotonic()
                await write_event(writer, "info", _service_info())
            elif event_type == "audio-start":
                operation, started = "stt", time.monotonic()
                utterance.clear()
                audio_format = data
                continue
            elif event_type == "audio-chunk":
                if operation != "stt":
                    operation, started = "stt", time.monotonic()
                audio_format = audio_format or data
                if len(utterance) + len(payload) > MAX_UTTERANCE_BYTES:
                    outcome = "too_large"
                    await write_event(writer, "error", {"text": "The recording is too long"})
                    return
                utterance.extend(payload)
                continue
            elif event_type == "audio-stop":
                if operation != "stt":
                    operation, started = "stt", time.monotonic()
                try:
                    text = await _transcribe(bytes(utterance), audio_format, config.mode)
                except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as error:
                    outcome = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
                    await write_event(writer, "error", {"text": "Speech to text failed"})
                    return
                await write_event(writer, "transcript", {"text": text})
                utterance.clear()
            elif event_type == "synthesize":
                operation, started = "tts", time.monotonic()
                try:
                    pcm = await asyncio.to_thread(synthesize_pcm, str(data.get("text") or ""), config.mode)
                except (RuntimeError, subprocess.SubprocessError, OSError) as error:
                    outcome = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
                    await write_event(writer, "error", {"text": "Text to speech failed"})
                    return
                speech_format = {"rate": SPEECH_RATE, "width": 2, "channels": 1}
                await write_event(writer, "audio-start", speech_format)
                for start in range(0, len(pcm), SPEECH_CHUNK_BYTES):
                    await write_event(writer, "audio-chunk", speech_format, pcm[start:start + SPEECH_CHUNK_BYTES])
                await write_event(writer, "audio-stop")
            else:
                continue
            _log_request(config.mode, operation, peer, listener, started, "ok")
            operation = "speech"
            started = time.monotonic()
    except TimeoutError:
        outcome = "timeout"
    except (ConnectionError, asyncio.IncompleteReadError):
        outcome = "disconnected"
    except (ValueError, TypeError, asyncio.LimitOverrunError):
        outcome = "invalid_request"
    except Exception:
        outcome = "error"
    finally:
        if operation != "speech" or outcome in {"rejected", "invalid_request", "error"}:
            _log_request(config.mode, operation, peer, listener, started, outcome)
        writer.close()
        try:
            async with asyncio.timeout(SPEECH_WRITE_TIMEOUT_SECONDS):
                await writer.wait_closed()
        except TimeoutError:
            writer.transport.abort()
        except (ConnectionError, OSError):
            pass


# ---- Process ----

def _exit_with_parent(parent_pid: int) -> None:
    """Stop when the wake listener that started this process is gone."""
    while os.getppid() == parent_pid:
        time.sleep(2)
    os._exit(0)


class _ChatServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, ready_message: str):
        super().__init__(config)
        self.ready_message = ready_message

    async def startup(self, sockets: list[socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            print(self.ready_message, flush=True)


def _bind_chat_socket(host: str, port: int) -> socket:
    return create_server((host, port), family=AF_INET6 if ":" in host else AF_INET)


async def serve(config: SatelliteConfig) -> None:
    async def start_speech(host: str) -> asyncio.Server:
        return await asyncio.start_server(
            lambda reader, writer: handle_speech_client(reader, writer, config),
            host, config.speech_port, limit=MAX_EVENT_HEADER_BYTES,
        )

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(await start_speech(config.host))
        hosts = [config.host]
        chat_sockets = []
        for host in config.extra_hosts:
            with ExitStack() as pending:
                try:
                    chat_socket = pending.enter_context(_bind_chat_socket(host, config.chat_port))
                    speech_server = await start_speech(host)
                except OSError as error:
                    print(f"[satellite] Skipping extra listener {host}: {error}", file=sys.stderr)
                    continue
                await stack.enter_async_context(speech_server)
                stack.enter_context(pending.pop_all())
                chat_sockets.append(chat_socket)
                hosts.append(host)
        if chat_sockets:
            chat_sockets.insert(0, stack.enter_context(_bind_chat_socket(config.host, config.chat_port)))

        url_hosts = [f"[{host}]" if ":" in host else host for host in hosts]
        speech = ", ".join(f"{host}:{config.speech_port}" for host in url_hosts)
        chat = ", ".join(f"http://{host}:{config.chat_port}/v1" for host in url_hosts)
        chat_server = _ChatServer(
            uvicorn.Config(create_app(config), host=config.host, port=config.chat_port, log_level="warning",
                           access_log=False, proxy_headers=False),
            f"🛰️  Satellite ready ({config.mode}): speech {speech}, chat {chat}, "
            f"{len(config.allowed_ips)} allowed satellite address(es)",
        )
        await chat_server.serve(sockets=chat_sockets or None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("cloud", "local"), required=True)
    parser.add_argument("--parent-pid", type=int, help="Exit when this process is gone")
    args = parser.parse_args()
    load_config(args.mode)
    if not get_bool("JARVIS_SATELLITE_ENABLED", False):
        parser.error(f"Set JARVIS_SATELLITE_ENABLED=true in config/{args.mode}.env to use a satellite")
    try:
        config = load_satellite_config(args.mode)
    except ValueError as error:
        parser.error(str(error))
    _configure_request_logging()
    if args.parent_pid:
        threading.Thread(target=_exit_with_parent, args=(args.parent_pid,), daemon=True).start()
    asyncio.run(serve(config))


if __name__ == "__main__":
    main()
