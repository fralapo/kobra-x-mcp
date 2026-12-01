"""Regression tests for the defects found in review: ONLY the fake printer (spy).

Each class reproduces a defect and fails if it comes back:
- confirmed actions sent on a stale state after waiting for the lock;
- reconnection during an action, a home that survives a dropped connection;
- print changed between the question and the confirmation.
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import asyncio
import json
import unittest
from typing import Any

from spy import Scenario, install, server  # noqa: I001
from test_server import MODES, Session, _fast, call

from mcp import Client
from mcp_types import ElicitResult


async def yes(_ctx: Any, _params: Any) -> ElicitResult:
    return ElicitResult(action="accept", content={"confirm": True})


JOG = {"axis": "x", "direction": "plus", "distance_mm": 10, "confirm": True}


class BusyOnStart(Scenario):
    """Like the real printer: after ``print/start`` it is busy with a print."""

    def respond(self, payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
        out = super().respond(payload)
        if (payload.get("type"), payload.get("action")) == ("print", "start"):
            self.info_state = "busy"
            self.project = {"task_id": -1, "filename": payload["data"]["filename"], "state": "printing"}
        return out


class RecheckInsideLockTests(unittest.IsolatedAsyncioTestCase):
    """Review 1: rebuild, compare and send inside the action lock."""

    def setUp(self) -> None:
        _fast()

    async def test_two_confirmed_starts_publish_once(self) -> None:
        for mode in MODES:
            scenario = BusyOnStart()
            scenario.files.append({"filename": "two.gcode", "is_dir": False, "size": 999})
            printer = install(scenario)
            async with Client(server.mcp, mode=mode, elicitation_callback=yes) as client:
                results = await asyncio.gather(
                    client.call_tool("start_print", {"filename": "cube.gcode", "confirm": True}),
                    client.call_tool("start_print", {"filename": "two.gcode", "confirm": True}),
                )
            starts = [m["data"]["filename"] for _t, m in printer.actions() if m["action"] == "start"]
            self.assertEqual(len(starts), 1, (mode, starts))
            outcomes = [r.structured_content for r in results]
            sent = [o for o in outcomes if o.get("outcome") == "accepted"]
            blocked = [o for o in outcomes if o.get("executed") is False]
            self.assertEqual(len(sent), 1, (mode, outcomes))
            self.assertEqual(len(blocked), 1, (mode, outcomes))
            self.assertNotIn("outcome", blocked[0])

    async def test_jog_waiting_for_lock_rereads_state(self) -> None:
        for mode in MODES:
            scenario = Scenario()
            printer = install(scenario)
            async with Client(server.mcp, mode=mode, elicitation_callback=yes) as client:
                home = (await client.call_tool("home_axes", {"confirm": True})).structured_content
                self.assertEqual(home["outcome"], "accepted", home)
                # A long action (e.g. an upload) holds the action lock.
                await printer._action_lock.acquire()  # noqa: SLF001
                jog = asyncio.create_task(client.call_tool("jog_axis", JOG))
                await asyncio.sleep(0.8)  # the jog has already been confirmed and waits for the lock
                # Meanwhile someone starts a print from the panel.
                scenario.info_state = "busy"
                scenario.project = {"task_id": -1, "filename": "other.gcode", "state": "printing"}
                printer._action_lock.release()  # noqa: SLF001
                data = (await jog).structured_content
            moves = [m["data"] for _t, m in printer.actions() if m["action"] == "move"]
            self.assertEqual(moves, [server.home_data()], (mode, moves))
            self.assertIs(data.get("executed"), False, (mode, data))
            self.assertNotIn("outcome", data)
            self.assertFalse(printer.homed)

    async def test_motors_off_and_jog_together(self) -> None:
        for mode in MODES:
            printer = install(Scenario())
            async with Client(server.mcp, mode=mode, elicitation_callback=yes) as client:
                home = (await client.call_tool("home_axes", {"confirm": True})).structured_content
                self.assertEqual(home["outcome"], "accepted", home)
                await asyncio.gather(
                    client.call_tool("motors_off", {"confirm": True}),
                    client.call_tool("jog_axis", JOG),
                )
            sent = [(m["action"], m["data"]) for _t, m in printer.actions()]
            # Never a jog after the motors are turned off; the order of the two depends on who takes the lock.
            if ("turnOff", None) in sent:
                after = sent[sent.index(("turnOff", None)) + 1:]
                self.assertEqual(after, [], (mode, sent))

    async def test_stop_is_rechecked_without_the_lock(self) -> None:
        scenario = Scenario(info_state="busy", project={"task_id": 7, "filename": "cube.gcode", "state": "printing"})
        printer = install(scenario)
        await printer._action_lock.acquire()  # noqa: SLF001
        try:
            _r, data, asked = await asyncio.wait_for(call("stop_print", {"confirm": True}), 5)
        finally:
            printer._action_lock.release()  # noqa: SLF001
        self.assertEqual(len(asked), 1)
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertEqual(printer.actions()[0][1]["data"], {"taskid": "7"})


class NoReconnectTests(unittest.IsolatedAsyncioTestCase):
    """Review 4: an action never opens a new connection."""

    def setUp(self) -> None:
        _fast()

    async def test_action_without_client_is_not_sent(self) -> None:
        printer = install(Scenario())
        plan = server.Plan("fan", "setSpeed", {"fan_speed_pct": 10}, "x", check="none", wait=0.2)
        self.assertIsNone(printer.client)
        out = await printer._send_and_check(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "not_sent", out)
        self.assertIsNone(printer.client, "the action opened a connection")
        self.assertEqual(printer.published, [])

    async def test_action_on_dropped_client_is_not_sent(self) -> None:
        printer = install(Scenario())
        client = await printer.ensure()
        client._connected = False  # noqa: SLF001
        plan = server.Plan("fan", "setSpeed", {"fan_speed_pct": 10}, "x", check="none", wait=0.2)
        out = await printer._send_and_check(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "not_sent", out)
        self.assertIs(printer.client, client, "the action reopened the connection")
        self.assertEqual(printer.published, [])
        with self.assertRaises(server.AnycubicLanError):
            await printer.ensure(allow_reconnect=False)

    async def test_reads_reconnect_under_the_connect_lock(self) -> None:
        printer = install(Scenario())
        first = await printer.ensure()
        first._connected = False  # noqa: SLF001
        opened: list[bool] = []
        original = printer._open  # noqa: SLF001

        async def spy_open() -> Any:
            opened.append(printer._connect_lock.locked())  # noqa: SLF001
            return await original()

        printer._open = spy_open  # type: ignore[method-assign]  # noqa: SLF001
        # Several reads at once on a dropped connection: a single reopening, under the lock.
        results = await asyncio.gather(*(printer.refresh(("info",)) for _ in range(4)))
        self.assertEqual(opened, [True])
        self.assertTrue(all(fresh for _client, fresh in results))
        self.assertIsNot(printer.client, first)
        self.assertEqual({id(c) for c, _fresh in results}, {id(printer.client)})


class HomedResetTests(unittest.IsolatedAsyncioTestCase):
    """Review 5: the home is valid only as long as nothing can have invalidated it."""

    def setUp(self) -> None:
        _fast()
        self.scenario = Scenario()
        self.printer = install(self.scenario)

    async def _home(self, session: Session) -> None:
        _r, data, _ = await call("home_axes", {"confirm": True}, session=session)
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertTrue(self.printer.homed)

    async def _jog_refused(self, session: Session) -> None:
        before = len(self.printer.actions())
        _r, data, asked = await call("jog_axis", JOG, session=session)
        self.assertIn("home_axes", data.get("refused", ""), data)
        self.assertEqual(asked, [])
        self.assertEqual(len(self.printer.actions()), before)

    async def test_lost_connection_resets_home(self) -> None:
        async with Session("legacy") as s:
            await self._home(s)
            client = self.printer.client
            client._connected = False  # noqa: SLF001
            client._notify_connection(False)  # noqa: SLF001
            self.assertFalse(self.printer.homed)
            await self._jog_refused(s)

    async def test_automatic_reconnection_resets_home(self) -> None:
        async with Session("legacy") as s:
            await self._home(s)
            client = self.printer.client
            # paho resumes the connection on its own: same client, but the home is no longer guaranteed.
            client._notify_connection(False)  # noqa: SLF001
            self.printer.homed = True  # even if something had set it back to True
            client._notify_connection(True)  # noqa: SLF001
            self.assertFalse(self.printer.homed)
            self.assertIs(self.printer.client, client)
            await self._jog_refused(s)

    async def test_not_idle_state_resets_home(self) -> None:
        async with Session("legacy") as s:
            await self._home(s)
            self.scenario.info_state = "busy"
            _r, status, _ = await call("get_status", {}, session=s)
            self.assertEqual(status["status"], "busy")
            self.assertFalse(self.printer.homed)
            # Idle again, the home still has to be redone.
            self.scenario.info_state = "free"
            await self._jog_refused(s)

    async def test_changed_job_resets_home(self) -> None:
        self.scenario.project = {"task_id": -1, "filename": "old.gcode", "state": "finished"}
        async with Session("legacy") as s:
            await self._home(s)
            _r, data, _ = await call("jog_axis", JOG, session=s)
            self.assertEqual(data["outcome"], "accepted", data)
            # Another print went through the printer (same taskid -1 as all LAN prints).
            self.scenario.project = {"task_id": -1, "filename": "new.gcode", "state": "finished"}
            _r, status, _ = await call("get_status", {}, session=s)
            self.assertEqual(status["status"], "idle", status)
            self.assertFalse(self.printer.homed)
            await self._jog_refused(s)

    async def test_own_home_and_jog_keep_home(self) -> None:
        """The "busy" state caused by this server's own home does not invalidate it."""
        self.scenario.home_delay = 0.4
        async with Session("legacy") as s:
            await self._home(s)
            for _ in range(2):
                _r, data, _ = await call("jog_axis", JOG, session=s)
                self.assertEqual(data["outcome"], "accepted", data)
            self.assertTrue(self.printer.homed)

    async def test_connection_drop_during_home_is_uncertain(self) -> None:
        self.scenario.home_delay = 0.5
        async with Session("legacy") as s:
            s.answer = yes
            home = asyncio.create_task(s.client.call_tool("home_axes", {"confirm": True}))
            await asyncio.sleep(0.25)  # home published, reply not arrived yet
            client = self.printer.client
            self.assertEqual([m["action"] for _t, m in self.printer.actions()], ["move"])
            client._notify_connection(False)  # noqa: SLF001
            client._notify_connection(True)  # noqa: SLF001  (automatic paho reconnection)
            data = (await home).structured_content
            self.assertEqual(data["outcome"], "uncertain", data)
            self.assertIs(data.get("connection_interrupted"), True, data)
            self.assertFalse(self.printer.homed)
            await self._jog_refused(s)
        # No retry: a single home published.
        self.assertEqual([m["action"] for _t, m in self.printer.actions()], ["move"])

    async def test_connection_lost_before_publish_is_not_sent(self) -> None:
        async with Session("legacy") as s:
            def drop() -> None:
                self.printer.client._connected = False  # noqa: SLF001

            # The connection drops while the person confirms: the reread reopens it (it is a read),
            # but the home done before is no longer valid and the jog is not sent.
            await self._home(s)
            _r, data, asked = await call("jog_axis", JOG, session=s, hook=drop)
            self.assertEqual(len(asked), 1)
            self.assertIs(data.get("executed"), False, data)
            self.assertNotIn("outcome", data)
        self.assertEqual([m["action"] for _t, m in self.printer.actions()], ["move"])


class SignatureTests(unittest.IsolatedAsyncioTestCase):
    """Review 6: the signature also covers what the person read (LAN prints: taskid always -1)."""

    def setUp(self) -> None:
        _fast()
        self.scenario = Scenario(
            info_state="busy", project={"task_id": -1, "filename": "first.gcode", "state": "printing"}
        )
        self.printer = install(self.scenario)

    def _swap_job(self) -> None:
        self.scenario.project = {"task_id": -1, "filename": "second.gcode", "state": "printing"}

    def test_signature_includes_description(self) -> None:
        one = server.Plan("print", "pause", {"taskid": "-1"}, "Pause first.gcode", check="job")
        two = server.Plan("print", "pause", {"taskid": "-1"}, "Pause second.gcode", check="job")
        self.assertEqual(one.data, two.data)
        self.assertNotEqual(one.signature(), two.signature())
        self.assertEqual(one.signature(), server.Plan("print", "pause", {"taskid": "-1"}, "Pause first.gcode", check="job").signature())

    async def _changed_during_confirmation(self, tool: str) -> None:
        """The print changes while the person answers: nothing that was not read gets sent.

        Server-initiated request protocol (legacy): a single question, then the recheck blocks.
        New protocol (auto): the plan is rebuilt and the question ASKED AGAIN about the new
        print; the action can go out only if the person confirmed exactly that one.
        """
        for mode in MODES:
            self.printer.published.clear()
            self.scenario.info_state = "busy"
            self.scenario.project = {"task_id": -1, "filename": "first.gcode", "state": "printing"}
            _r, data, asked = await call(tool, {"confirm": True}, hook=self._swap_job, mode=mode)
            self.assertIn("first.gcode", asked[0], mode)
            if mode == "legacy":
                self.assertEqual(len(asked), 1)
            if "outcome" in data:
                self.assertEqual(mode, "auto", data)
                self.assertEqual(len(asked), 2, data)
                self.assertIn("second.gcode", asked[-1])
                self.assertNotIn("first.gcode", asked[-1])
                self.assertIn("second.gcode", data["action"])
            else:
                self.assertIs(data.get("executed"), False, (mode, data))
                self.assertEqual(self.printer.actions(), [], mode)

    async def test_pause_not_sent_if_print_changes_during_confirmation(self) -> None:
        await self._changed_during_confirmation("pause_print")

    async def test_stop_not_sent_if_print_changes_during_confirmation(self) -> None:
        await self._changed_during_confirmation("stop_print")

    async def test_changed_print_blocks_a_confirmed_plan(self) -> None:
        """The recheck in ``perform``: same message (taskid -1), different print, nothing sent."""
        for tool, build in (("pause", lambda: server._build_job("pause")), ("stop", server._build_stop)):  # noqa: SLF001
            self.scenario.project = {"task_id": -1, "filename": "first.gcode", "state": "printing"}
            confirmed = await build()
            self._swap_job()
            again = await build()
            self.assertEqual(confirmed.data, again.data, tool)
            out = await self.printer.perform(confirmed, build)
            self.assertIs(out.get("executed"), False, (tool, out))
            self.assertIn("changed after the confirmation", out.get("refused", ""), (tool, out))
        self.assertEqual(self.printer.actions(), [])

    async def test_stop_still_sent_if_only_the_freshness_note_changes(self) -> None:
        """A missed read between question and confirmation must not block the stop (safe side)."""

        def silence_info() -> None:
            self.scenario.answer_info = False

        _r, data, asked = await call("stop_print", {"confirm": True}, hook=silence_info, mode="legacy")
        self.assertNotIn("not confirmed", asked[0])
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertEqual(self.printer.actions()[0][1]["data"], {"taskid": "-1"})


class LateTemp(Scenario):
    """The reply to the first ``tempature/set`` arrives late, during the second command.

    The second command is ignored by the printer: no effect, no reply of its own.
    ``echo=True``: the late reply carries the msgid of the first command (firmware that
    echoes it); ``echo=False``: it carries a msgid made up by the printer (Kobra X 2.0.2.8).
    """

    echo: bool = True
    count: int = 0
    first_msgid: str = ""

    def respond(self, payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
        if (payload.get("type"), payload.get("action")) != ("tempature", "set"):
            return super().respond(payload)
        self.count += 1
        if self.count == 1:
            self.first_msgid = payload["msgid"]
            self.nozzle_target = payload["data"]["target_nozzle_temp"]
            return []
        return [(0.05, {"type": "tempature", "action": "set", "state": "done", "code": 200, "msg": "done",
                        "data": None, "msgid": self.first_msgid if self.echo else "printer-made"})]


class StaleReplyTests(unittest.IsolatedAsyncioTestCase):
    """Review 2: the old reply does not count for the new command."""

    def setUp(self) -> None:
        _fast()

    async def _two_commands(self, echo: bool) -> tuple[dict[str, Any], dict[str, Any], LateTemp]:
        scenario = LateTemp()
        scenario.echo = echo
        printer = install(scenario)
        async with Client(server.mcp, mode="legacy", elicitation_callback=yes) as client:
            first = (await client.call_tool("set_temperature", {"nozzle": 200, "confirm": True})).structured_content
            second = (await client.call_tool("set_temperature", {"nozzle": 210, "confirm": True})).structured_content
        ids = [m["msgid"] for _t, m in printer.actions()]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(scenario.nozzle_target, 200)  # the second command had no effect
        return first, second, scenario

    async def test_late_reply_with_first_msgid_is_not_attributed(self) -> None:
        first, second, _ = await self._two_commands(echo=True)
        self.assertEqual(first["outcome"], "accepted", first)  # no reply, but the readback shows 200
        self.assertTrue(first["verified_by_readback"])
        self.assertEqual(second["outcome"], "uncertain", second)
        self.assertNotIn("reply", second)  # the reply to the first command was not taken at face value
        self.assertFalse(second["verified_by_readback"])
        self.assertEqual(second["read_back_value"]["nozzle_target_c"], 200)

    async def test_late_reply_with_printer_made_msgid_is_downgraded(self) -> None:
        """With the printer's msgid attribution is impossible: the readback decides."""
        _first, second, _ = await self._two_commands(echo=False)
        self.assertEqual(second["reply"]["code"], 200)
        self.assertEqual(second["outcome"], "uncertain", second)
        self.assertFalse(second["verified_by_readback"])
        self.assertEqual(second["read_back_value"]["nozzle_target_c"], 200)
        self.assertIn("late", second["detail"])

    async def test_waiter_matching_rules(self) -> None:
        printer = install(Scenario())
        client = await printer.ensure()

        def report(msgid: str | None, action: str = "set") -> None:
            body: dict[str, Any] = {"type": "tempature", "action": action, "state": "done", "code": 200, "data": None}
            if msgid is not None:
                body["msgid"] = msgid
            client._handle_message("x/tempature/report", json.dumps(body).encode())  # noqa: SLF001

        old = client.expect("tempature", "set", "id-old")
        client.drop(old)
        new = client.expect("tempature", "set", "id-new")
        report("id-old")  # late reply of the previous command
        self.assertFalse(new.done())
        report("printer-made", action="query")  # another action: does not answer the command
        self.assertFalse(new.done())
        report("id-new", action="anything")  # our msgid always closes the command
        self.assertTrue(new.done())

        for msgid in ("printer-made", "", None):  # printer's msgid or none: the action decides
            waiter = client.expect("tempature", "set", "id-other")
            report(msgid)
            self.assertTrue(waiter.done(), msgid)
        await asyncio.sleep(0)  # finished waits are removed on the next round of the loop
        self.assertEqual(client.waiters, [])


class ReadBackTests(unittest.IsolatedAsyncioTestCase):
    """Reviews 2 and 9: the readback contradicts, confirms, or proves nothing."""

    def setUp(self) -> None:
        _fast()
        self.scenario = Scenario()
        self.printer = install(self.scenario)

    async def test_same_target_proves_nothing(self) -> None:
        self.scenario.nozzle_target = 200.0
        _r, data, _ = await call("set_temperature", {"nozzle": 200, "confirm": True})
        self.assertEqual(len(self.printer.actions()), 1)
        self.assertEqual(data["outcome"], "uncertain", data)  # no reply and no proof from the readback
        self.assertFalse(data["verified_by_readback"])
        self.assertIn("already the requested value", data["verification_note"])

        self.scenario.reply_temperature = True
        _r, data, _ = await call("set_temperature", {"nozzle": 200, "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)  # here there is the direct reply
        self.assertFalse(data["verified_by_readback"])
        self.assertIn("already the requested value", data["verification_note"])

    async def test_both_targets_checked(self) -> None:
        self.scenario.nozzle_target = 200.0  # nozzle already at 200: the bed still counts
        _r, data, _ = await call("set_temperature", {"nozzle": 200, "bed": 60, "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertTrue(data["verified_by_readback"])

    async def test_light_brightness_is_checked(self) -> None:
        self.scenario.light_keeps_brightness = False  # the printer always turns on at 100%
        _r, data, _ = await call("set_light", {"on": True, "brightness": 40, "confirm": True})
        self.assertEqual(data["reply"]["code"], 200)
        self.assertEqual(data["outcome"], "uncertain", data)
        self.assertFalse(data["verified_by_readback"])
        self.assertEqual(data["read_back_value"], {"on": True, "brightness": 100})

        _r, data, _ = await call("set_light", {"on": False, "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertTrue(data["verified_by_readback"])

    async def test_refusal_stays_refused(self) -> None:
        """An explicit refusal from the printer stays "rejected", with our msgid or with its own."""

        class Refusing(Scenario):
            echo = True

            def respond(self, payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
                if (payload.get("type"), payload.get("action")) == ("light", "control"):
                    return [(0.05, {"type": "light", "action": "control", "state": "failed", "code": 10001,
                                    "msg": "failed", "data": None,
                                    "msgid": payload["msgid"] if self.echo else "printer-made"})]
                return super().respond(payload)

        for echo in (True, False):
            scenario = Refusing()
            scenario.echo = echo
            printer = install(scenario)
            _r, data, _ = await call("set_light", {"on": True, "confirm": True})
            self.assertEqual(data["outcome"], "rejected", (echo, data))
            self.assertEqual(data["reply"], {"state": "failed", "code": 10001, "message": "failed"})
            self.assertFalse(data["verified_by_readback"])
            self.assertEqual(data["read_back_value"], {"on": False, "brightness": 0})
            self.assertEqual(len(printer.actions()), 1)  # no retry

    def test_matches(self) -> None:
        from anycubic_lan import PrinterState
        from anycubic_lan.reports import parse_message

        def state(light: dict[str, Any]) -> Any:
            body = {"type": "light", "action": "query", "state": "done", "code": 200, "data": {"lights": [light]}}
            return PrinterState().apply(parse_message(json.dumps(body).encode(), "x/light/report"))

        on40 = {"type": 3, "status": 1, "brightness": 40}
        self.assertTrue(server._matches("light", on40, state(on40)))  # noqa: SLF001
        self.assertFalse(server._matches("light", on40, state({"type": 3, "status": 1, "brightness": 100})))  # noqa: SLF001
        self.assertFalse(server._matches("light", on40, state({"type": 3, "status": 0, "brightness": 40})))  # noqa: SLF001
        off = {"type": 3, "status": 0, "brightness": 0}
        self.assertTrue(server._matches("light", off, state({"type": 3, "status": 0, "brightness": 100})))  # noqa: SLF001
        self.assertFalse(server._matches("light", off, PrinterState()))  # noqa: SLF001


class WaiterCleanupTests(unittest.IsolatedAsyncioTestCase):
    """Review 9: a failed send leaves no hanging waits; the default wait is read at send time."""

    def setUp(self) -> None:
        _fast()
        self.printer = install(Scenario())

    async def test_failed_publish_removes_waiter(self) -> None:
        client = await self.printer.ensure()

        def broken(_topic: str, _payload: dict[str, Any]) -> None:
            raise server.AnycubicLanError("Publish failed (rc=4).")

        client.publish_wire = broken  # type: ignore[method-assign]
        plan = server.Plan("fan", "setSpeed", {"fan_speed_pct": 10}, "x", check="fan", wait=0.2)
        out = await self.printer._send_and_check(plan)  # noqa: SLF001
        self.assertEqual(out, {"outcome": "not_sent", "detail": "Publish failed (rc=4)."})
        self.assertEqual(client.waiters, [])

        with self.assertRaises(server.AnycubicLanError):
            await self.printer.list_files("/")
        self.assertEqual(client.waiters, [])

    async def test_timeout_removes_waiter(self) -> None:
        client = await self.printer.ensure()
        plan = server.Plan("axis", "turnOff", None, "x", check="motors", wait=0.1)
        out = await self.printer._send_and_check(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "uncertain")
        self.assertEqual(client.waiters, [])

    def test_default_wait_is_read_when_sending(self) -> None:
        plan = server.Plan("light", "control", {}, "x", check="light")
        saved = server.DEFAULT_ACTION_WAIT
        try:
            server.DEFAULT_ACTION_WAIT = 0.25
            self.assertEqual(plan.timeout(), 0.25)
            server.DEFAULT_ACTION_WAIT = 7.0
            self.assertEqual(plan.timeout(), 7.0)
        finally:
            server.DEFAULT_ACTION_WAIT = saved
        self.assertEqual(server.Plan("light", "control", {}, "x", check="light", wait=1.5).timeout(), 1.5)


def _start_report(state: str, action: str = "start", code: int = 200) -> dict[str, Any]:
    return {"type": "print", "action": action, "state": state, "code": code, "msg": state, "data": {"taskid": "-1"}}


ABORT = {"type": "print", "action": "stop", "state": "stoped", "code": 10111, "msg": "abnormal end of task",
         "data": {"taskid": "-1"}}


class ScriptedStart(Scenario):
    """Replies to ``print/start`` written by the test: a list of (delay, report)."""

    script: list[tuple[float, dict[str, Any]]] = []  # noqa: RUF012

    def respond(self, payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
        if (payload.get("type"), payload.get("action")) == ("print", "start"):
            return list(self.script)
        return super().respond(payload)


class StartWindowTests(unittest.IsolatedAsyncioTestCase):
    """Review 3: the whole observation window, and a refusal beats everything."""

    def setUp(self) -> None:
        _fast()

    async def _start(self, script: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
        scenario = ScriptedStart()
        scenario.script = script
        printer = install(scenario)
        _r, data, _ = await call("start_print", {"filename": "cube.gcode", "confirm": True}, mode="legacy")
        self.assertEqual(len([m for _t, m in printer.actions() if m["action"] == "start"]), 1)
        return data

    async def test_abort_without_any_direct_reply(self) -> None:
        data = await self._start([(0.05, ABORT)])
        self.assertEqual(data["outcome"], "rejected", data)
        self.assertEqual(data["reply"]["code"], 10111)

    async def test_checking_then_printing_is_a_start(self) -> None:
        data = await self._start([(0.0, _start_report("checking")), (0.05, _start_report("printing"))])
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertEqual(data["reply"]["state"], "printing")

    async def test_updated_then_abort_is_refused(self) -> None:
        data = await self._start([(0.0, _start_report("checking")), (0.05, _start_report("updated")), (0.2, ABORT)])
        self.assertEqual(data["outcome"], "rejected", data)
        self.assertEqual(data["reply"]["code"], 10111)

    async def test_heating_then_abort_inside_the_window_is_refused(self) -> None:
        data = await self._start([(0.0, _start_report("checking")), (0.05, _start_report("hotbed_heating")), (0.3, ABORT)])
        self.assertEqual(data["outcome"], "rejected", data)

    async def test_updated_and_init_alone_are_not_enough(self) -> None:
        data = await self._start([(0.0, _start_report("checking")), (0.05, _start_report("updated")), (0.1, _start_report("init"))])
        self.assertEqual(data["outcome"], "uncertain", data)
        self.assertIn("get_current_job", data["detail"])

    async def test_refused_start_report(self) -> None:
        data = await self._start([(0.0, _start_report("failed", code=10001))])
        self.assertEqual(data["outcome"], "rejected", data)

    async def test_whole_window_is_observed(self) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        data = await self._start([(0.0, _start_report("checking")), (0.05, _start_report("hotbed_heating"))])
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertGreaterEqual(loop.time() - started, server.START_WATCH)


class _Err:
    def __init__(self, kind: str, code: int, message: str = "") -> None:
        self.kind, self.code, self.message = kind, code, message


class OpenErrorsTests(unittest.TestCase):
    """Acceptance test 2026-12-01: after a stop the Kobra X sends print/stop with 10601 ("user
    initiated"); it is not a fault and must not show among the open errors."""

    def test_user_stop_is_not_an_open_error(self) -> None:
        self.assertEqual(server.open_errors([_Err("print", 10601, "user initiated")]), [])

    def test_user_pause_is_not_an_open_error(self) -> None:
        self.assertEqual(server.open_errors([_Err("print", 10401, "user initiated")]), [])

    def test_real_errors_are_kept(self) -> None:
        shown = server.open_errors([_Err("print", 10111, "x"), _Err("print", 10601), _Err("tempature", 10601)])
        self.assertEqual([(e["kind"], e["code"]) for e in shown], [("print", 10111), ("tempature", 10601)])


if __name__ == "__main__":
    unittest.main()
