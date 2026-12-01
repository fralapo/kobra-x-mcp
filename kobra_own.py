"""Minimal, independent LAN client for the Kobra X, READ ONLY (second phase, next to the library).

Signed HTTP handshake on port 18910, then MQTT over TLS with paho-mqtt.
It publishes only the queries of the ``READ_ACTIONS`` allowlist: any other
command raises ``PermissionError`` before leaving. Credentials, token and
deviceId stay in memory and appear neither in ``repr`` nor in the logs.

Handshake steps (taken from the protocol documents, rewritten here):
1. ``GET http://<ip>:18910/info`` -> ``token`` (32 characters), ``ctrlInfoUrl``, ``modelId``;
2. ``POST <ctrlInfoUrl>?ts=<ms>&nonce=<6>&sign=<md5(md5(token[:16]) + ts + nonce)>&did=<32>``;
3. ``data.info`` (base64) decrypted with AES-128-CBC: key ``token[16:32]``, IV ``data.token``
   brought to 16 bytes, PKCS#7 padding -> ``{broker, username, password, deviceId}``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import ssl
import string
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import paho.mqtt.client as mqtt
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from paho.mqtt.enums import CallbackAPIVersion

HTTP_PORT = 18910
DEFAULT_BROKER_PORT = 9883
PREFIX = "anycubic/anycubicCloud/v1"

#: The only actions this client can publish.
READ_ACTIONS = frozenset({
    ("info", "query"), ("tempature", "query"), ("fan", "query"), ("light", "query"),
    ("multiColorBox", "getInfo"), ("print", "query"), ("peripherie", "query"), ("axis", "query"),
    ("file", "listLocal"),
})


@dataclass(frozen=True)
class OwnCredentials:
    host: str
    model_id: int
    broker_host: str
    broker_port: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    device_id: str = field(repr=False)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("ascii"), usedforsecurity=False).hexdigest()


def _decrypt(info_b64: str, iv_text: str, key: bytes) -> bytes:
    iv = iv_text.encode("utf-8")[:16].ljust(16, b"\x00")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(base64.b64decode(info_b64, validate=True)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _json_body(status: int, body: bytes, what: str) -> Any:
    if status != 200:
        raise RuntimeError(f"The printer answered HTTP {status} to {what}.")
    try:
        return json.loads(body)
    except ValueError:
        raise RuntimeError(f"Unreadable reply to {what}.") from None


def parse_model_id(value: object) -> int:
    """``modelId`` from ``/info``: a positive integer, also when written as a string of digits."""
    if isinstance(value, bool):
        raise RuntimeError("Unexpected /info document: invalid modelId.")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdecimal() and int(value) > 0:
        return int(value)
    raise RuntimeError("Unexpected /info document: modelId missing or invalid.")


def broker_port(broker_url: object) -> int:
    """Only the port of the broker address; the host is never taken from the reply."""
    if not isinstance(broker_url, str) or not broker_url:
        raise RuntimeError("Unexpected control reply: broker address missing.")
    try:
        port = urlsplit(broker_url).port
    except ValueError:
        raise RuntimeError("Unexpected control reply: invalid broker port.") from None
    return port or DEFAULT_BROKER_PORT


async def own_handshake(host: str, timeout: float = 10.0, http_port: int = HTTP_PORT) -> OwnCredentials:
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        # No redirects: talk only to the configured host.
        async with session.get(f"http://{host}:{http_port}/info", allow_redirects=False) as response:
            document = _json_body(response.status, await response.read(), "/info")
        if not isinstance(document, dict):
            raise RuntimeError("Unexpected /info document.")
        token = document.get("token")
        ctrl = document.get("ctrlInfoUrl")
        if not isinstance(token, str) or len(token) != 32 or document.get("ctrlType") != "lan":
            raise RuntimeError("LAN mode not active or unexpected /info document.")
        model_id = parse_model_id(document.get("modelId"))
        # The control request always goes to the same host that was queried, never to an address chosen by the printer.
        ctrl_path = (urlsplit(ctrl).path if isinstance(ctrl, str) else "") or "/ctrl"
        ts = str(int(time.time() * 1000))
        nonce = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(6))
        did = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(32))
        sign = _md5(_md5(token[:16]) + ts + nonce)
        url = f"http://{host}:{http_port}{ctrl_path}?ts={ts}&nonce={nonce}&sign={sign}&did={did}"
        async with session.post(url, allow_redirects=False) as response:
            answer = _json_body(response.status, await response.read(), "the control request")
    if not isinstance(answer, dict) or answer.get("code") != 200 or not isinstance(answer.get("data"), dict):
        code = answer.get("code") if isinstance(answer, dict) else None
        raise RuntimeError(f"Control request refused (code {code!r}).")
    data = answer["data"]
    if not isinstance(data.get("info"), str) or not isinstance(data.get("token"), str):
        raise RuntimeError("Unexpected control reply: encrypted data missing.")
    try:
        plain = json.loads(_decrypt(data["info"], data["token"], token[16:32].encode("ascii")))
    except ValueError:
        # Fixed message: the error text might contain pieces of the decrypted content.
        raise RuntimeError("Control reply cannot be decrypted.") from None
    if not isinstance(plain, dict) or not all(plain.get(key) for key in ("username", "password", "deviceId")):
        raise RuntimeError("Unexpected control reply: incomplete credentials.")
    return OwnCredentials(
        host=host,
        model_id=model_id,
        # The broker is the printer itself: use the configured host, not the one written in the
        # reply (which might point to another address to send the credentials to).
        broker_host=host,
        broker_port=broker_port(plain.get("broker")),
        username=str(plain["username"]),
        password=str(plain["password"]),
        device_id=str(plain["deviceId"]),
    )


class OwnReader:
    """Read-only MQTT session. Keeps the latest message for each (type, action)."""

    def __init__(self, creds: OwnCredentials) -> None:
        self.creds = creds
        self.latest: dict[tuple[str, str], dict[str, Any]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected: asyncio.Future[None] | None = None
        self._mqtt = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=f"kobra-own-{secrets.token_hex(4)}",
            protocol=mqtt.MQTTv311,
        )
        self._mqtt.username_pw_set(creds.username, creds.password)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # the printer's self-signed certificate
        self._mqtt.tls_set_context(context)
        self._mqtt.on_connect = self._on_connect
        self._mqtt.on_message = self._on_message
        self._waiters: list[tuple[str, str, asyncio.Future[dict[str, Any]]]] = []

    def _on_connect(self, client, _userdata, _flags, reason, _props) -> None:  # noqa: ANN001
        if not reason.is_failure:
            client.subscribe(f"{PREFIX}/printer/public/{self.creds.model_id}/{self.creds.device_id}/#")
        if self._loop and self._connected and not self._connected.done():
            self._loop.call_soon_threadsafe(
                self._connected.set_exception if reason.is_failure else self._connected.set_result,
                RuntimeError("MQTT connection refused") if reason.is_failure else None,
            )

    def _on_message(self, _client, _userdata, message) -> None:  # noqa: ANN001
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._handle, message.topic, bytes(message.payload))

    def _handle(self, topic: str, payload: bytes) -> None:
        if topic.endswith("/response"):
            return
        try:
            body = json.loads(payload)
        except ValueError:
            return
        if not isinstance(body, dict) or not body.get("type"):
            return
        key = (str(body.get("type")), str(body.get("action")))
        self.latest[key] = body
        for kind, action, future in list(self._waiters):
            if kind == key[0] and action == key[1] and not future.done():
                future.set_result(body)

    async def connect(self, timeout: float = 15.0) -> None:
        self._loop = asyncio.get_running_loop()
        self._connected = self._loop.create_future()
        self._mqtt.connect_timeout = timeout
        try:
            async with asyncio.timeout(timeout):
                await self._loop.run_in_executor(
                    None, self._mqtt.connect, self.creds.broker_host, self.creds.broker_port, 60
                )
                self._mqtt.loop_start()
                await self._connected
            await asyncio.sleep(0.3)  # subscription
        except BaseException:
            # Timeout, refusal or cancellation: paho's thread must not keep retrying.
            await self.close()
            raise

    async def close(self) -> None:
        self._mqtt.disconnect()
        if self._loop is not None:
            await self._loop.run_in_executor(None, self._mqtt.loop_stop)
        if self._connected is not None and not self._connected.done():
            self._connected.cancel()

    async def read(
        self, kind: str, action: str, data: Any = None, *, reply_action: str | None = None, timeout: float = 5.0
    ) -> dict[str, Any] | None:
        if (kind, action) not in READ_ACTIONS:
            raise PermissionError(f"{kind}/{action} is not a read: this client does not send it.")
        if self._loop is None:
            raise ConnectionError("Not connected: call connect() before reading.")
        future: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        entry = (kind, reply_action or action, future)
        self._waiters.append(entry)
        body = {"type": kind, "action": action, "msgid": str(uuid.uuid4()), "timestamp": int(time.time() * 1000),
                "data": {} if data is None else data}
        topic = f"{PREFIX}/web/printer/{self.creds.model_id}/{self.creds.device_id}/{kind}"
        try:
            info = self._mqtt.publish(topic, json.dumps(body, separators=(",", ":")))
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                raise ConnectionError(f"Read not sent (rc={info.rc}).")
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return None
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)
