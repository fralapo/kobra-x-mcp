"""Offline tests of the own read-only client: no network beyond 127.0.0.1 (fake printer)."""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import asyncio
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fake_lan  # noqa: E402
import kobra_own  # noqa: E402
from cryptography.hazmat.primitives import padding  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402


class OwnTests(unittest.TestCase):
    def test_decrypt_roundtrip(self) -> None:
        key = b"0123456789abcdef"
        iv_text = "ivtext"
        plain = json.dumps({"broker": "mqtts://192.0.2.4:9883", "username": "u", "password": "p", "deviceId": "d"}).encode()
        padder = padding.PKCS7(128).padder()
        data = padder.update(plain) + padder.finalize()
        iv = iv_text.encode()[:16].ljust(16, b"\x00")
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        blob = base64.b64encode(enc.update(data) + enc.finalize()).decode()
        self.assertEqual(kobra_own._decrypt(blob, iv_text, key), plain)  # noqa: SLF001

    def test_only_reads(self) -> None:
        creds = kobra_own.OwnCredentials("spy.invalid", fake_lan.MODEL_ID, "spy.invalid", 9883, "u", "p", "d")
        self.assertNotIn("p", repr(creds).split("broker_port")[1])
        reader = kobra_own.OwnReader(creds)
        for kind, action in (("light", "control"), ("axis", "move"), ("print", "stop"), ("tempature", "set")):
            with self.assertRaises(PermissionError):
                asyncio.run(reader.read(kind, action))
        self.assertTrue(all(a in ("query", "getInfo", "listLocal") for _k, a in kobra_own.READ_ACTIONS))

    def test_read_before_connect_is_a_clear_error(self) -> None:
        reader = kobra_own.OwnReader(
            kobra_own.OwnCredentials("spy.invalid", fake_lan.MODEL_ID, "spy.invalid", 9883, "u", "p", "d")
        )
        with self.assertRaises(ConnectionError):
            asyncio.run(reader.read("info", "query"))

    def test_model_id_is_validated(self) -> None:
        self.assertEqual(kobra_own.parse_model_id(fake_lan.MODEL_ID), fake_lan.MODEL_ID)
        self.assertEqual(kobra_own.parse_model_id(str(fake_lan.MODEL_ID)), fake_lan.MODEL_ID)
        for bad in (None, "", "abc", "99001x", True, 0, -3, 1.5, [fake_lan.MODEL_ID], {"id": 1}):
            with self.assertRaises(RuntimeError, msg=repr(bad)) as caught:
                kobra_own.parse_model_id(bad)
            self.assertIn("modelId", str(caught.exception))

    def test_only_the_port_is_taken_from_the_broker_address(self) -> None:
        other = fake_lan.OTHER_HOST
        self.assertEqual(kobra_own.broker_port(f"mqtts://{other}:1234"), 1234)
        self.assertEqual(kobra_own.broker_port(f"mqtts://{other}"), kobra_own.DEFAULT_BROKER_PORT)
        for bad in (None, "", 9883, f"mqtts://{other}:99999", f"mqtts://{other}:abc"):
            with self.assertRaises(RuntimeError, msg=repr(bad)):
                kobra_own.broker_port(bad)


def _report_topic(kind: str) -> str:
    return f"{kobra_own.PREFIX}/printer/public/{fake_lan.MODEL_ID}/{fake_lan.DEVICE_ID}/{kind}/report"


def _answer_queries(topic: str, body: dict) -> list[tuple[str, dict]]:
    if (body.get("type"), body.get("action")) == ("info", "query"):
        return [(_report_topic("info"), {"type": "info", "action": "report", "state": "done", "code": 200,
                                         "msgid": "printer-made", "data": {"state": "free", "printerName": "Fake"}})]
    return []


class OwnHandshakeTests(unittest.IsolatedAsyncioTestCase):
    """Complete handshake and MQTT session against a fake printer on 127.0.0.1."""

    async def asyncSetUp(self) -> None:
        self.broker = fake_lan.FakeBroker(_answer_queries)
        await self.broker.start()
        self.addAsyncCleanup(self.broker.stop)
        # The address written in the reply belongs to another host: only the port must be used.
        self.http = fake_lan.FakeHttp(f"mqtts://{fake_lan.OTHER_HOST}:{self.broker.port}")
        await self.http.start()
        self.addAsyncCleanup(self.http.stop)

    async def _handshake(self) -> kobra_own.OwnCredentials:
        return await kobra_own.own_handshake("127.0.0.1", timeout=5.0, http_port=self.http.port)

    async def test_handshake_connect_and_read(self) -> None:
        creds = await self._handshake()
        self.assertEqual(self.http.ctrl_calls, [{"signature_valid": True, "host": f"127.0.0.1:{self.http.port}"}])
        self.assertEqual(creds.model_id, fake_lan.MODEL_ID)
        self.assertEqual((creds.broker_host, creds.broker_port), ("127.0.0.1", self.broker.port))
        self.assertEqual((creds.username, creds.password, creds.device_id),
                         (fake_lan.USERNAME, fake_lan.PASSWORD, fake_lan.DEVICE_ID))
        for hidden in (fake_lan.USERNAME, fake_lan.PASSWORD, fake_lan.DEVICE_ID):
            self.assertNotIn(hidden, repr(creds))

        reader = kobra_own.OwnReader(creds)
        await reader.connect(timeout=5.0)
        try:
            self.assertEqual(self.broker.connects[-1]["accepted"], True)
            self.assertEqual(
                self.broker.subscriptions,
                [f"{kobra_own.PREFIX}/printer/public/{fake_lan.MODEL_ID}/{fake_lan.DEVICE_ID}/#"],
            )
            reply = await reader.read("info", "query", reply_action="report", timeout=3.0)
            self.assertIsNotNone(reply)
            self.assertEqual(reply["data"]["printerName"], "Fake")
            self.assertIs(reader.latest[("info", "report")], reply)
            # A read without a reply is not an error: None.
            self.assertIsNone(await reader.read("print", "query", timeout=0.3))
            with self.assertRaises(PermissionError):
                await reader.read("print", "stop", {"taskid": "-1"})
        finally:
            await reader.close()
        sent = [(t.rsplit("/", 1)[-1], m["type"], m["action"]) for t, m in self.broker.published]
        self.assertEqual(sent, [("info", "info", "query"), ("print", "print", "query")])
        self.assertTrue(all("/web/printer/" in t for t, _m in self.broker.published))
        self.assertIsNone(reader._mqtt._thread)  # noqa: SLF001

        # After closing, publishing fails with a clear error, not silently.
        with self.assertRaises(ConnectionError):
            await reader.read("info", "query", timeout=0.3)
        self.assertEqual(len(self.broker.published), 2)

    async def test_bad_model_id_is_a_clear_error(self) -> None:
        for bad in (None, "abc", [1]):
            self.http.info = {**self.http.info, "modelId": bad}
            with self.assertRaises(RuntimeError) as caught:
                await self._handshake()
            self.assertIn("modelId", str(caught.exception))
        self.assertEqual(self.http.ctrl_calls, [])  # no control request with a wrong /info

    async def test_unexpected_documents_are_clear_errors(self) -> None:
        self.http.info = ["not", "an", "object"]
        with self.assertRaises(RuntimeError):
            await self._handshake()
        self.http.info = {"token": fake_lan.LAN_TOKEN, "ctrlType": "cloud", "modelId": fake_lan.MODEL_ID}
        with self.assertRaises(RuntimeError):
            await self._handshake()
        self.http.info = {"token": fake_lan.LAN_TOKEN, "ctrlType": "lan", "modelId": fake_lan.MODEL_ID, "ctrlInfoUrl": None}
        self.http.plain = {"broker": "mqtts://h:1", "username": "u"}  # incomplete credentials
        with self.assertRaises(RuntimeError) as caught:
            await self._handshake()
        self.assertIn("incomplete", str(caught.exception))

    async def test_redirect_is_not_followed(self) -> None:
        self.http.redirect_info = True
        with self.assertRaises(RuntimeError) as caught:
            await self._handshake()
        self.assertIn("302", str(caught.exception))
        self.assertEqual(self.http.elsewhere, [])

    async def test_refused_credentials_stop_the_mqtt_thread(self) -> None:
        creds = await self._handshake()
        wrong = kobra_own.OwnCredentials(creds.host, creds.model_id, creds.broker_host, creds.broker_port,
                                         creds.username, "wrong-password", creds.device_id)
        reader = kobra_own.OwnReader(wrong)
        with self.assertRaises(RuntimeError):
            await reader.connect(timeout=5.0)
        self.assertIsNone(reader._mqtt._thread)  # noqa: SLF001
        attempts = len(self.broker.connects)
        await asyncio.sleep(1.5)  # paho would retry after 1 s if its thread were still alive
        self.assertEqual(len(self.broker.connects), attempts)


class OwnTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_timeout_stops_the_mqtt_thread(self) -> None:
        broker = fake_lan.FakeBroker(silent=True)
        await broker.start()
        self.addAsyncCleanup(broker.stop)
        creds = kobra_own.OwnCredentials("127.0.0.1", fake_lan.MODEL_ID, "127.0.0.1", broker.port,
                                         fake_lan.USERNAME, fake_lan.PASSWORD, fake_lan.DEVICE_ID)
        reader = kobra_own.OwnReader(creds)
        with self.assertRaises(TimeoutError):
            await reader.connect(timeout=0.6)
        self.assertEqual(len(broker.connects), 1)
        self.assertIsNone(reader._mqtt._thread, "paho's thread stayed alive after the timeout")  # noqa: SLF001
        await asyncio.sleep(1.5)
        self.assertEqual(len(broker.connects), 1)


if __name__ == "__main__":
    unittest.main()
