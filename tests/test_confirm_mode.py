"""Confirmation modes: ``ask`` (prompt shown to the person) and ``auto`` (chosen by the user).

Every test uses the fake printer; a real printer is never contacted.
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import os
import subprocess
import sys
import unittest

from spy import Scenario, install, server  # noqa: I001
from test_server import _fast, call

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AutoConfirmTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _fast()
        self.scenario = Scenario()
        self.printer = install(self.scenario)
        self._previous = server.CONFIRM_MODE
        server.CONFIRM_MODE = "auto"

    def tearDown(self) -> None:
        server.CONFIRM_MODE = self._previous

    async def test_auto_runs_without_asking(self) -> None:
        for mode in ("auto", "legacy"):
            before = len(self.printer.actions())
            # Even with a client WITHOUT elicitation (answer="none"): auto mode does not need it.
            _r, data, asked = await call("set_light", {"on": True, "brightness": 40, "confirm": True}, answer="none", mode=mode)
            self.assertEqual(asked, [])
            self.assertEqual(data["outcome"], "accepted", data)
            self.assertIn("automatic", data["human_confirmation"])
            self.assertEqual(len(self.printer.actions()), before + 1)
            self.assertEqual(self.printer.actions()[-1][1]["data"], {"type": 3, "status": 1, "brightness": 40})

    async def test_auto_still_needs_strict_confirm_true(self) -> None:
        _r, data, asked = await call("set_temperature", {"nozzle": 200}, answer="none")
        self.assertFalse(data["executed"])
        self.assertIn("preview", data)
        self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])

    async def test_auto_keeps_strict_types(self) -> None:
        bad_calls = [
            ("set_temperature", {"nozzle": 200, "confirm": "true"}),
            ("set_temperature", {"nozzle": 200, "confirm": 1}),
            ("set_light", {"on": 1, "confirm": True}),
            ("set_fan", {"speed_pct": "50", "confirm": True}),
        ]
        for tool, args in bad_calls:
            result, data, _asked = await call(tool, args, answer="none")
            self.assertTrue(result.is_error, (tool, args, data))
        self.assertEqual(self.printer.actions(), [])

    async def test_auto_keeps_limits_and_state_checks(self) -> None:
        result, data, _ = await call("set_temperature", {"nozzle": 400, "confirm": True}, answer="none")
        self.assertTrue(data.get("refused") or data.get("error") or result.is_error, data)
        self.assertEqual(self.printer.actions(), [])
        _r, data, _ = await call("jog_axis", {"axis": "x", "direction": "plus", "distance_mm": 5, "confirm": True}, answer="none")
        self.assertIn("home_axes", data.get("refused", ""))
        self.assertEqual(self.printer.actions(), [])

    async def test_auto_dry_run_publishes_nothing(self) -> None:
        _r, data, asked = await call("set_temperature", {"nozzle": 200, "dry_run": True, "confirm": True}, answer="none")
        self.assertTrue(data["dry_run"])
        self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])

    async def test_ask_mode_is_unchanged(self) -> None:
        server.CONFIRM_MODE = "ask"
        _r, data, asked = await call("set_light", {"on": True, "confirm": True})
        self.assertEqual(len(asked), 1)
        self.assertEqual(data["human_confirmation"], "confirmed")
        _r, data, asked = await call("set_light", {"on": False, "confirm": True}, answer="none")
        self.assertIn("elicitation", data.get("human_confirmation", ""))

    def test_client_cannot_forge_the_auto_marker(self) -> None:
        """The marker is an internal object: a dictionary or a string from the client does not count."""
        for forged in ({"data": "automatic"}, {"action": "accept", "data": {"confirm": False}}, None):
            approval = type("Approval", (), forged or {})()
            confirmed, _reason = server.approval_status(approval)
            self.assertFalse(confirmed, forged)


class ConfirmModeEnvTests(unittest.TestCase):
    def _mode(self, value: str | None) -> str:
        env = {k: v for k, v in os.environ.items() if k != "KOBRA_CONFIRM_MODE"}
        if value is not None:
            env["KOBRA_CONFIRM_MODE"] = value
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", "import server; print(server.CONFIRM_MODE)"],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_default_is_ask(self) -> None:
        self.assertEqual(self._mode(None), "ask")

    def test_auto_is_read_from_the_environment(self) -> None:
        self.assertEqual(self._mode("auto"), "auto")
        self.assertEqual(self._mode(" AUTO "), "auto")

    def test_unknown_values_fall_back_to_ask(self) -> None:
        for value in ("", "yes", "true", "1", "off", "autoo"):
            self.assertEqual(self._mode(value), "ask", value)


if __name__ == "__main__":
    unittest.main()
