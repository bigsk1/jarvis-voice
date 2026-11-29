"""Send one synthesized WAV to a single provisioned TECHO5 speaker over the LAN.

Success means the expected device fetched the one-shot audio response. The
ESPHome API does not provide a playback receipt, so this cannot confirm that
the audio was audible. This transport never retries an uncertain delivery.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import ipaddress
import math
import wave
from contextlib import suppress
from pathlib import Path
from secrets import compare_digest, token_urlsafe

ESP_HOME_PORT = 6053
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 4096
_NOT_FOUND = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class EchoAnnouncementError(RuntimeError):
    """A safe, user-facing transport failure without request or credential details."""


def _wav_bytes(path: Path) -> bytes:
    try:
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            audio = stream.read(MAX_AUDIO_BYTES + 1)
        if len(audio) > MAX_AUDIO_BYTES:
            raise EchoAnnouncementError("Echo announcement audio is too large")
        with wave.open(io.BytesIO(audio), "rb") as wav:
            if wav.getsampwidth() != 2 or not wav.getnframes():
                raise ValueError
    except (OSError, ValueError, EOFError, wave.Error):
        raise EchoAnnouncementError("Echo announcement needs a readable 16-bit PCM WAV") from None
    return audio


def _client_and_player(address: str, noise_psk: str):
    # Imported only when this optional native satellite output is used.
    try:
        from aioesphomeapi import APIClient, MediaPlayerInfo
    except ImportError:
        raise EchoAnnouncementError("The ESPHome client dependency is unavailable") from None
    client = APIClient(address, ESP_HOME_PORT, None, noise_psk=noise_psk, provide_time=False)
    # The client's debug wire trace would include the one-shot URL.
    client.set_debug(False)
    return client, MediaPlayerInfo


async def _play(address: str, noise_psk: str, host: str, port: int, audio: bytes) -> None:
    path = "/" + token_urlsafe(24)
    path_bytes = path.encode("ascii")
    peer_address = ipaddress.ip_address(address)
    fetched = asyncio.Event()
    claimed = False
    writers: set[asyncio.StreamWriter] = set()

    async def serve_audio(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal claimed
        try:
            peer = writer.get_extra_info("peername")
            if not peer or ipaddress.ip_address(peer[0]) != peer_address:
                return
            async with asyncio.timeout(5):
                header = await reader.readuntil(b"\r\n\r\n")
            request = header.split(b"\r\n", 1)[0].split()
            if (claimed or len(request) != 3 or request[0] != b"GET"
                    or not compare_digest(request[1], path_bytes)):
                writer.write(_NOT_FOUND)
                await writer.drain()
                return

            claimed = True
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: audio/wav\r\nCache-Control: no-store\r\n"
                + f"Content-Length: {len(audio)}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            writer.write(audio)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            fetched.set()
        except (OSError, TimeoutError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()
            writers.discard(writer)

    def accept_audio(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.add(writer)
        # Register synchronously so shutdown can abort a connection whose read has not started.
        asyncio.create_task(serve_audio(reader, writer))

    client, player_type = _client_and_player(address, noise_psk)
    server = await asyncio.start_server(accept_audio, host, port, limit=MAX_HEADER_BYTES, backlog=8)
    try:
        await client.connect(login=True)
        entities, _ = await client.list_entities_services()
        speaker = next(
            (item for item in entities if isinstance(item, player_type) and item.object_id == "speaker"),
            None,
        )
        if speaker is None:
            raise EchoAnnouncementError("The Echo speaker was not found")
        url_host = f"[{host}]" if ":" in host else host
        url = f"http://{url_host}:{server.sockets[0].getsockname()[1]}{path}"
        client.media_player_command(
            speaker.key, device_id=speaker.device_id, media_url=url, announcement=True,
        )
        await fetched.wait()
    finally:
        server.close()
        for writer in writers:
            writer.transport.abort()
        await server.wait_closed()
        with suppress(Exception):
            async with asyncio.timeout(1):
                await client.disconnect(force=True)


def play_echo_announcement(
    *, address: str, noise_psk: str, host: str, port: int, audio_path: Path, timeout: float,
) -> None:
    """Send one announcement and wait for the configured device's audio fetch."""
    try:
        address = str(ipaddress.ip_address(address))
        bind = ipaddress.ip_address(host)
        key = base64.b64decode(noise_psk, validate=True)
        if bind.is_unspecified or len(key) != 32 or not any(key):
            raise ValueError
        if not 0 <= port <= 65535 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except (ValueError, TypeError, binascii.Error):
        raise EchoAnnouncementError("Echo announcement network settings are invalid") from None
    audio = _wav_bytes(audio_path)

    async def run() -> None:
        async with asyncio.timeout(timeout):
            await _play(address, noise_psk, str(bind), port, audio)

    try:
        asyncio.run(run())
    except EchoAnnouncementError:
        raise
    except TimeoutError:
        raise EchoAnnouncementError("The Echo audio fetch was not confirmed before the deadline") from None
    except Exception:
        raise EchoAnnouncementError("Could not deliver the Echo announcement") from None
