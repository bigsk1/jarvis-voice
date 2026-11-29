import asyncio
import base64
import socket
import wave
from urllib.parse import urlsplit

import pytest

from lib import echo_announcements

PSK = base64.b64encode(b"x" * 32).decode("ascii")


class Speaker:
    object_id = "speaker"
    key = 71
    device_id = 0


async def _get_audio(url, *, method="GET", path=None, source="127.0.0.1"):
    target = urlsplit(url)
    reader, writer = await asyncio.open_connection(
        target.hostname, target.port, local_addr=(source, 0),
    )
    try:
        request_path = path or target.path
        writer.write(f"{method} {request_path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        await writer.drain()
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


class Client:
    def __init__(self, script=None):
        self.script = script
        self.connected = self.disconnected = 0
        self.url = None
        self.fetch = None

    async def connect(self, *, login):
        assert login
        self.connected += 1

    async def list_entities_services(self):
        return [object(), Speaker()], []

    def media_player_command(self, key, *, device_id, media_url, announcement):
        assert self.url is None
        assert (key, device_id, announcement) == (Speaker.key, Speaker.device_id, True)
        self.url = media_url
        if self.script:
            self.fetch = asyncio.create_task(self.script(media_url))

    async def disconnect(self, *, force):
        assert force
        self.disconnected += 1
        if self.fetch:
            await self.fetch


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "private-announcement.wav"
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(22050)
        file.writeframes(bytes(200))
    return path


def _play(audio, *, timeout=2, address="127.0.0.1", port=0):
    echo_announcements.play_echo_announcement(
        address=address, noise_psk=PSK, host="127.0.0.1", port=port,
        audio_path=audio, timeout=timeout,
    )


def test_only_the_configured_device_can_fetch_the_opaque_wav_once(monkeypatch, audio):
    received = {}

    async def fetch(url):
        try:
            received["unauthorized"] = await _get_audio(url, source="127.0.0.2")
        except ConnectionError:
            received["unauthorized"] = b""
        received["wrong_path"] = await _get_audio(url, path="/guess")
        received["wrong_method"] = await _get_audio(url, method="HEAD")
        received["wav"] = await _get_audio(url)

    client = Client(fetch)

    def new_client(address, noise_psk):
        assert (address, noise_psk) == ("127.0.0.1", PSK)
        return client, Speaker

    monkeypatch.setattr(echo_announcements, "_client_and_player", new_client)
    _play(audio)

    assert client.connected == client.disconnected == 1
    assert not received["unauthorized"]
    assert received["wrong_path"].startswith(b"HTTP/1.1 404")
    assert received["wrong_method"].startswith(b"HTTP/1.1 404")
    headers, data = received["wav"].split(b"\r\n\r\n", 1)
    assert headers.startswith(b"HTTP/1.1 200 OK")
    assert b"Cache-Control: no-store" in headers
    assert data == audio.read_bytes()
    assert audio.name not in client.url
    endpoint = urlsplit(client.url)
    with pytest.raises(OSError):
        socket.create_connection((endpoint.hostname, endpoint.port), timeout=0.2)


def test_unfetched_audio_expires_and_configured_port_is_released(monkeypatch, audio):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = Client()
    monkeypatch.setattr(echo_announcements, "_client_and_player", lambda *_: (client, Speaker))

    with pytest.raises(echo_announcements.EchoAnnouncementError, match="not confirmed"):
        _play(audio, timeout=0.05, port=port)

    assert client.connected == client.disconnected == 1
    assert urlsplit(client.url).port == port
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.2)


def test_provider_exception_is_redacted(monkeypatch, audio):
    client = Client()

    async def failing_connect(**_):
        raise RuntimeError(f"private detail {audio} {PSK}")

    client.connect = failing_connect
    monkeypatch.setattr(echo_announcements, "_client_and_player", lambda *_: (client, Speaker))

    with pytest.raises(echo_announcements.EchoAnnouncementError, match="Could not deliver") as exc:
        _play(audio)

    assert str(audio) not in str(exc.value)
    assert PSK not in str(exc.value)
    assert exc.value.__suppress_context__
    assert client.disconnected == 1


def test_audio_over_the_bound_is_rejected_before_creating_a_client(monkeypatch, audio):
    monkeypatch.setattr(echo_announcements, "MAX_AUDIO_BYTES", audio.stat().st_size - 1)
    monkeypatch.setattr(echo_announcements, "_client_and_player", lambda *_: pytest.fail("sent command"))

    with pytest.raises(echo_announcements.EchoAnnouncementError, match="too large"):
        _play(audio)
