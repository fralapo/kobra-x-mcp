"""Fake LAN printer on 127.0.0.1 to test the complete ``kobra_own`` handshake.

- ``FakeHttp``: ``GET /info`` and ``POST /ctrl`` with the signature checked and the credentials
  encrypted as the printer does (AES-128-CBC, PKCS#7);
- ``FakeBroker``: minimal MQTT 3.1.1 broker over TLS with a self-signed certificate created in a
  temporary folder (CONNECT, SUBSCRIBE, PUBLISH QoS 0, PINGREQ, DISCONNECT).

No real network: everything stays on 127.0.0.1 and on ports chosen by the system.
All identifiers and credentials below are synthetic.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import json
import os
import ssl
import tempfile
from collections.abc import Callable
from typing import Any

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.x509.oid import NameOID

LAN_TOKEN = "fake-lan-token-fake-lan-token-00"  # 32 characters, like the one from /info
assert len(LAN_TOKEN) == 32
IV_TEXT = "ivtoken"
USERNAME = "fake-user"
PASSWORD = "fake-password"
DEVICE_ID = "FAKEDEVICE0002"
MODEL_ID = 99001
#: Documentation address (RFC 5737): stands for "some other host" that must never be used.
OTHER_HOST = "192.0.2.9"


def encrypt_info(plain: dict[str, Any], lan_token: str = LAN_TOKEN, iv_text: str = IV_TEXT) -> str:
    padder = padding.PKCS7(128).padder()
    data = padder.update(json.dumps(plain).encode()) + padder.finalize()
    iv = iv_text.encode()[:16].ljust(16, b"\x00")
    encryptor = Cipher(algorithms.AES(lan_token[16:32].encode()), modes.CBC(iv)).encryptor()
    return base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode()


def _md5(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


class FakeHttp:
    """The printer's ``/info`` and ``/ctrl``. ``info`` and ``plain`` can be changed by the test."""

    def __init__(self, broker_url: str) -> None:
        self.info: Any = {
            "token": LAN_TOKEN,
            "ctrlType": "lan",
            # Deliberately a different host: the client must use only the path.
            "ctrlInfoUrl": f"http://{OTHER_HOST}:18910/ctrl",
            "modelId": str(MODEL_ID),
        }
        self.plain: Any = {"broker": broker_url, "username": USERNAME, "password": PASSWORD, "deviceId": DEVICE_ID}
        self.redirect_info = False
        self.ctrl_calls: list[dict[str, Any]] = []
        self.elsewhere: list[str] = []
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/info", self._info)
        app.router.add_post("/ctrl", self._ctrl)
        app.router.add_route("*", "/elsewhere", self._elsewhere)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _elsewhere(self, request: web.Request) -> web.Response:
        self.elsewhere.append(request.method)
        return web.json_response(self.info)

    async def _info(self, _request: web.Request) -> web.Response:
        if self.redirect_info:
            return web.Response(status=302, headers={"Location": f"http://127.0.0.1:{self.port}/elsewhere"})
        return web.json_response(self.info)

    async def _ctrl(self, request: web.Request) -> web.Response:
        query = request.query
        expected = _md5(_md5(LAN_TOKEN[:16]) + query.get("ts", "") + query.get("nonce", ""))
        valid = query.get("sign") == expected and len(query.get("did", "")) == 32 and len(query.get("nonce", "")) == 6
        self.ctrl_calls.append({"signature_valid": valid, "host": request.host})
        if not valid:
            return web.json_response({"code": 401, "data": None})
        return web.json_response({"code": 200, "data": {"info": encrypt_info(self.plain), "token": IV_TEXT}})


def _self_signed(directory: str) -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake-printer")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
    )
    cert_path, key_path = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
    with open(cert_path, "wb") as handle:
        handle.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as handle:
        handle.write(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def _string(data: bytes, at: int) -> tuple[bytes, int]:
    length = int.from_bytes(data[at:at + 2], "big")
    return data[at + 2:at + 2 + length], at + 2 + length


def _length(value: int) -> bytes:
    out = bytearray()
    while True:
        digit, value = value % 128, value // 128
        out.append(digit | (0x80 if value else 0))
        if not value:
            return bytes(out)


def publish_packet(topic: str, payload: bytes) -> bytes:
    body = len(topic.encode()).to_bytes(2, "big") + topic.encode() + payload
    return bytes([0x30]) + _length(len(body)) + body


Responder = Callable[[str, dict[str, Any]], list[tuple[str, dict[str, Any]]]]


class FakeBroker:
    """Fake MQTT broker. ``silent=True``: accepts the TLS connection but never answers the CONNECT."""

    def __init__(self, responder: Responder | None = None, *, silent: bool = False) -> None:
        self.responder = responder or (lambda _topic, _body: [])
        self.silent = silent
        self.port = 0
        self.connects: list[dict[str, Any]] = []
        self.subscriptions: list[str] = []
        self.published: list[tuple[str, dict[str, Any]]] = []
        self._tmp = tempfile.TemporaryDirectory()
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        cert_path, key_path = _self_signed(self._tmp.name)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0, ssl=context)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tmp.cleanup()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _packet(self, reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
        first = (await reader.readexactly(1))[0]
        length, shift = 0, 0
        while True:
            digit = (await reader.readexactly(1))[0]
            length |= (digit & 0x7F) << shift
            shift += 7
            if not digit & 0x80:
                break
        return first >> 4, first & 0x0F, await reader.readexactly(length)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            kind, _flags, body = await self._packet(reader)
            if kind == 1:  # CONNECT
                _name, at = _string(body, 0)
                flags = body[at + 1]
                at += 4  # level, flags, keepalive
                client_id, at = _string(body, at)
                username = password = b""
                if flags & 0x80:
                    username, at = _string(body, at)
                if flags & 0x40:
                    password, at = _string(body, at)
                accepted = (username.decode(), password.decode()) == (USERNAME, PASSWORD)
                self.connects.append({"client_id": client_id.decode(), "accepted": accepted})
                if self.silent:
                    await asyncio.sleep(3600)
                writer.write(bytes([0x20, 0x02, 0x00, 0x00 if accepted else 0x05]))
                await writer.drain()
                if not accepted:
                    return
            elif kind == 8:  # SUBSCRIBE
                packet_id, at, count = body[:2], 2, 0
                while at < len(body):
                    topic, at = _string(body, at)
                    at += 1  # requested QoS
                    count += 1
                    self.subscriptions.append(topic.decode())
                writer.write(bytes([0x90, 2 + count]) + packet_id + bytes(count))
                await writer.drain()
            elif kind == 3:  # PUBLISH (QoS 0)
                topic, at = _string(body, 0)
                message = json.loads(body[at:])
                self.published.append((topic.decode(), message))
                for reply_topic, reply in self.responder(topic.decode(), message):
                    writer.write(publish_packet(reply_topic, json.dumps(reply).encode()))
                await writer.drain()
            elif kind == 12:  # PINGREQ
                writer.write(bytes([0xD0, 0x00]))
                await writer.drain()
            elif kind == 14:  # DISCONNECT
                return
