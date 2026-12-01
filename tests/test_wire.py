"""Single exit towards the printer, required ``KOBRA_HOST``, loopback-only suite, event-driven waits.

The server's real ``publish_wire`` is tested on top of a fake paho client (``FakePaho``):
no network.
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import asyncio
import glob
import ipaddress
import json
import os
import re
import subprocess
import sys
import unittest
from typing import Any

from spy import DEVICE_ID, MODEL_ID, Scenario, WireClient, install, report_topic, server  # noqa: I001
from test_server import MODES, _fast, call

from anycubic_lan.models import QUERY_ACTIONS, ReportKind

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WEB = f"anycubic/anycubicCloud/v1/web/printer/{MODEL_ID}/{DEVICE_ID}"
#: Documentation placeholder used in the README examples (never a real printer).
README_PLACEHOLDER_IP = "192.168.1.50"
#: The firmware version the protocol was observed on: four dotted numbers, but not an address.
FIRMWARE_VERSION = "2.0.2.8"


class PublishWireTests(unittest.IsolatedAsyncioTestCase):
    """The real ``publish_wire``: paho's return code and a missing client."""

    async def asyncSetUp(self) -> None:
        _fast()
        self.printer = install(Scenario(), wire=True)
        self.client = await self.printer.ensure()
        self.assertIsInstance(self.client, WireClient)
        self.paho = self.client._mqtt  # noqa: SLF001

    async def test_success_writes_compact_json_on_the_wire(self) -> None:
        self.client.publish_wire("a/topic", {"type": "fan", "action": "setSpeed", "msgid": "m", "data": {"fan_speed_pct": 5}})
        self.assertEqual(
            self.paho.wire, [("a/topic", '{"type":"fan","action":"setSpeed","msgid":"m","data":{"fan_speed_pct":5}}')]
        )

    async def test_nonzero_rc_is_an_error(self) -> None:
        self.paho.fail[("fan", "setSpeed")] = 4
        with self.assertRaises(server.AnycubicLanError) as caught:
            self.client.publish_wire("a/topic", {"type": "fan", "action": "setSpeed", "msgid": "m", "data": {}})
        self.assertIn("rc=4", str(caught.exception))
        self.assertEqual(self.printer.published, [])

    async def test_missing_mqtt_client_is_an_error(self) -> None:
        self.client._mqtt = None  # noqa: SLF001
        with self.assertRaises(server.AnycubicLanError):
            self.client.publish_wire("a/topic", {"type": "fan", "action": "setSpeed", "msgid": "m", "data": {}})
        self.client._mqtt = self.paho  # noqa: SLF001
        self.client._connected = False  # noqa: SLF001
        with self.assertRaises(server.AnycubicLanError):
            self.client.publish_wire("a/topic", {"type": "fan", "action": "setSpeed", "msgid": "m", "data": {}})
        self.assertEqual(self.paho.wire, [])

    async def test_action_through_the_real_wire(self) -> None:
        for mode in MODES:
            self.printer.scenario.fan_pct = 0
            self.printer.published.clear()
            # Every MCP session closes the connection at the end: take the fake paho of the current one.
            paho = (await self.printer.ensure())._mqtt  # noqa: SLF001
            _r, data, _ = await call("set_fan", {"speed_pct": 60, "confirm": True}, mode=mode)
            self.assertEqual(data["outcome"], "accepted", (mode, data))
            commands = [json.loads(body) for _t, body in paho.wire if "msgid" in json.loads(body)]
            self.assertEqual([(c["type"], c["action"], c["data"]) for c in commands], [("fan", "setSpeed", {"fan_speed_pct": 60})])
            topic = [t for t, body in paho.wire if "setSpeed" in body][0]
            self.assertEqual(topic, f"anycubic/anycubicCloud/v1/slicer/printer/{MODEL_ID}/{DEVICE_ID}/fan")

    async def test_failed_publish_of_an_action_is_not_sent(self) -> None:
        self.paho.fail[("fan", "setSpeed")] = 4  # reads go through, the command does not
        _r, data, asked = await call("set_fan", {"speed_pct": 60, "confirm": True})
        self.assertEqual(len(asked), 1)
        self.assertEqual(data["outcome"], "not_sent", data)
        self.assertIn("rc=4", data["detail"])
        self.assertEqual(self.printer.scenario.fan_pct, 0)
        self.assertEqual(self.printer.actions(), [])
        self.assertEqual(self.client.waiters, [])
        # No retry: a single publication of the command on the wire.
        self.assertEqual(len([1 for _t, body in self.paho.wire if "setSpeed" in body]), 1)

    async def test_failed_read_reconnects_once(self) -> None:
        self.paho.fail[("info", "query")] = 4
        client, fresh = await self.printer.refresh(("info",))
        self.assertTrue(fresh)
        self.assertIsNot(client, self.client)
        self.assertIs(self.printer.client, client)
        self.assertFalse(self.client.is_connected)


class SingleExitTests(unittest.IsolatedAsyncioTestCase):
    """Review 8: reads also leave through ``publish_wire``, and only queries pass there."""

    async def asyncSetUp(self) -> None:
        _fast()
        self.printer = install(Scenario(), wire=True)
        self.client = await self.printer.ensure()
        self.paho = self.client._mqtt  # noqa: SLF001
        self.calls: list[tuple[str, dict[str, Any]]] = []
        real = self.client.publish_wire

        def counting(topic: str, payload: dict[str, Any]) -> None:
            self.calls.append((topic, payload))
            real(topic, payload)

        self.client.publish_wire = counting  # type: ignore[method-assign]

    async def test_query_all_goes_through_publish_wire(self) -> None:
        await self.client.query_all()
        expected = [(f"{WEB}/{kind.value}", {"type": kind.value, "action": QUERY_ACTIONS[kind], "data": {}}) for kind in ReportKind]
        self.assertEqual(self.calls, expected)
        # On the wire there is exactly what went through the single point, in the library's form.
        self.assertEqual(self.paho.wire, [(t, json.dumps(p, separators=(",", ":"))) for t, p in expected])
        self.assertEqual(len(self.printer.queries), len(ReportKind))
        self.assertEqual(self.printer.published, [])

    async def test_automatic_queries_after_reconnection_go_through_publish_wire(self) -> None:
        self.client._send_queries()  # noqa: SLF001  (what the library does after each connection)
        self.assertEqual(len(self.calls), len(ReportKind))
        self.assertEqual(len(self.paho.wire), len(ReportKind))

    async def test_library_commands_cannot_leave(self) -> None:
        """The library's commands would skip confirmation and recheck: they cannot leave from here."""
        await self.printer.refresh(("info",))
        before = len(self.paho.wire)
        for command in (
            lambda: self.client.set_light(True, 100, light_type=3),
            lambda: self.client.send_command(ReportKind.AXIS, "move", {"axis": 5, "move_type": 2, "distance": 0}),
            lambda: self.client.send_command(ReportKind.PRINT, "stop", {"taskid": "-1"}),
            lambda: self.client.send_command(ReportKind.INFO, "query", {"x": 1}),
        ):
            with self.assertRaises(server.AnycubicLanError):
                await command()
        self.assertEqual(len(self.paho.wire), before)
        self.assertEqual(self.printer.published, [])

    async def test_unused_channels_are_gone(self) -> None:
        for kind, action in (("multiColorBox", "setInfo"), ("gcode", "send")):
            with self.assertRaises(server.Refused):
                server.topic_for(kind, action, MODEL_ID, DEVICE_ID)
        used = {(p.kind, p.action) for p in (
            server.Plan("light", "control", {}, "", check=""), server.Plan("tempature", "set", {}, "", check=""),
            server.Plan("axis", "move", {}, "", check=""), server.Plan("axis", "turnOff", {}, "", check=""),
            server.Plan("fan", "setSpeed", {}, "", check=""), server.Plan("print", "start", {}, "", check=""),
            server.Plan("print", "pause", {}, "", check=""), server.Plan("print", "resume", {}, "", check=""),
            server.Plan("print", "stop", {}, "", check=""),
            server.Plan("print", "update", {}, "", check=""),  # speed mode only (set_print_speed)
        )} | {("file", "listLocal")}
        self.assertEqual(server.COMMAND_CHANNEL[("print", "update")], "web")
        # print/update carries only print_speed_mode: no temperature goes through it.
        self.assertEqual(server.speed_mode_data("-1", 3), {"taskid": "-1", "settings": {"print_speed_mode": 3}})
        self.assertEqual(set(server.COMMAND_CHANNEL), used)


class EventWaitTests(unittest.IsolatedAsyncioTestCase):
    """Optimisation 11: waiting for reports is event-driven, not polling."""

    async def asyncSetUp(self) -> None:
        _fast()
        self.printer = install(Scenario())
        self.client = await self.printer.ensure()

    def _report_later(self, delay: float, kind: str) -> None:
        body = json.dumps({"type": kind, "action": "query", "state": "done", "code": 200, "data": {}}).encode()
        asyncio.get_running_loop().call_later(delay, self.client._handle_message, report_topic(kind), body)  # noqa: SLF001

    async def test_returns_when_all_kinds_arrived(self) -> None:
        loop = asyncio.get_running_loop()
        since = server.time.monotonic()
        self._report_later(0.05, "fan")
        self._report_later(0.15, "light")
        started = loop.time()
        self.assertTrue(await self.client.wait_reports(("light", "fan"), since, 5.0))
        elapsed = loop.time() - started
        self.assertGreaterEqual(elapsed, 0.14)
        self.assertLess(elapsed, 2.0)

    async def test_old_reports_do_not_count(self) -> None:
        self._report_later(0.0, "fan")
        await asyncio.sleep(0.05)
        since = server.time.monotonic()
        self.assertFalse(await self.client.wait_reports(("fan",), since, 0.2))
        self.assertTrue(await self.client.wait_reports((), since, 0.0))

    async def test_times_out_when_one_kind_is_missing(self) -> None:
        since = server.time.monotonic()
        self._report_later(0.02, "fan")
        self.assertFalse(await self.client.wait_reports(("fan", "light"), since, 0.2))


def _import_in_child(module: str, host: str | None) -> subprocess.CompletedProcess[str]:
    """Import ``module`` from the tests folder in a fresh interpreter with the given ``KOBRA_HOST``."""
    env = {k: v for k, v in os.environ.items() if k != "KOBRA_HOST"}
    if host is not None:
        env["KOBRA_HOST"] = host
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import {module}"], cwd=HERE, env=env, capture_output=True, text=True,
        timeout=60, check=False,
    )


class HostRequiredTests(unittest.IsolatedAsyncioTestCase):
    """Review 9: no default address; without ``KOBRA_HOST`` a clear error. The suite is loopback-only."""

    def setUp(self) -> None:
        _fast()
        self.addCleanup(install)  # puts a spy back after the test
        server.PRINTER = server.Printer("")

    async def test_every_tool_explains_the_missing_host(self) -> None:
        for tool in ("get_status", "get_temperatures", "get_current_job", "list_files", "get_filaments", "get_printer_info"):
            _r, data, _ = await call(tool, {})
            self.assertIs(data.get("executed"), False, (tool, data))
            self.assertIn("KOBRA_HOST", json.dumps(data), tool)
        _r, data, asked = await call("set_light", {"on": True, "confirm": True})
        self.assertIn("KOBRA_HOST", data.get("refused", ""), data)
        self.assertEqual(asked, [])
        _r, data, asked = await call("home_axes", {"dry_run": True})
        self.assertIn("KOBRA_HOST", json.dumps(data))
        self.assertIsNone(server.PRINTER.client)

    async def test_no_connection_is_attempted(self) -> None:
        with self.assertRaises(server.Refused) as caught:
            await server.PRINTER.ensure()
        self.assertIn("KOBRA_HOST", str(caught.exception))
        self.assertIsNone(server.PRINTER.client)

    def test_no_real_address_in_the_sources(self) -> None:
        """No IPv4 literal in the shipped sources except loopback (and the README's documentation placeholder)."""
        ipv4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
        for name in ("server.py", "kobra_own.py", "pyproject.toml", "README.md"):
            with open(os.path.join(REPO, name), encoding="utf-8") as handle:
                text = handle.read()
            for literal in ipv4.findall(text):
                if literal == FIRMWARE_VERSION:
                    continue  # looks like an IPv4 address but is the firmware version
                try:
                    address = ipaddress.ip_address(literal)
                except ValueError:
                    continue  # not a valid address (e.g. an octet above 255)
                if name == "README.md" and literal == README_PLACEHOLDER_IP:
                    continue
                self.assertTrue(address.is_loopback, (name, literal))

    def test_host_is_empty_without_the_variable(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "KOBRA_HOST"}
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", "import server; print(repr(server.HOST)); print(repr(server.PRINTER.host))"],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["''", "''"])

    def test_suite_refuses_non_loopback_hosts(self) -> None:
        """With ``KOBRA_HOST`` unset, empty or not loopback, the spy stops before importing the server."""
        for host in (None, "", README_PLACEHOLDER_IP, "10.0.0.1", "printer.local", "spy.invalid", "0.0.0.0"):
            for module in ("spy", "loopback_guard"):
                done = _import_in_child(module, host)
                self.assertNotEqual(done.returncode, 0, (module, host))
                self.assertIn("loopback", done.stderr, (module, host))

    def test_suite_accepts_loopback_hosts(self) -> None:
        for host in ("127.0.0.1", "::1", "localhost"):
            done = _import_in_child("spy", host)
            self.assertEqual(done.returncode, 0, (host, done.stderr))

    def test_every_test_module_imports_the_guard_first(self) -> None:
        """Every test module (and the spy) imports the loopback guard before anything that can reach a network."""
        modules = sorted(glob.glob(os.path.join(HERE, "test_*.py"))) + [os.path.join(HERE, "spy.py")]
        self.assertGreaterEqual(len(modules), 6)
        for path in modules:
            with open(path, encoding="utf-8") as handle:
                imports = [line for line in handle if re.match(r"(import |from \S+ import )", line)]
            self.assertTrue(imports, path)
            self.assertTrue(imports[0].startswith("from __future__"), (path, imports[0]))
            self.assertTrue(imports[1].startswith("import loopback_guard"), (path, imports[1]))


if __name__ == "__main__":
    unittest.main()
