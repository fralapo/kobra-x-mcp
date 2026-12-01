"""In-memory fake printer for the tests: no access to any real network.

``SpyClient`` replaces the only MQTT exit (``publish_wire``), through which commands, the
file listing and the read queries go; ``SpyPrinter`` replaces the opening of the connection.
Commands and file listings are recorded in ``published``, queries in ``queries``.
``WireClient`` instead uses the real ``publish_wire`` on top of a fake paho client.
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any

# The server reads KOBRA_HOST at import time: it must be fake before importing it.
os.environ["KOBRA_HOST"] = "spy.invalid"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402
from anycubic_lan.handshake import BrokerCredentials, DiscoveryInfo, PrinterConnectionInfo  # noqa: E402

#: Clearly synthetic identifiers (not taken from any real device).
DEVICE_ID = "SPYDEVICE0001"
MODEL_ID = 99001
SECRET_TOKEN = "FAKEUPLOADTOKEN42"
SPY_HOST = "spy.invalid"


async def _no_handshake(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("Handshake towards a real printer during the tests: forbidden.")


# Any attempt at a real handshake fails.
server.handshake = _no_handshake  # type: ignore[assignment]


def report_topic(kind: str) -> str:
    return f"anycubic/anycubicCloud/v1/printer/public/{MODEL_ID}/{DEVICE_ID}/{kind}/report"


def rack_slot(index: int, color: tuple[int, int, int], material: str = "PLA", status: int = 5) -> dict[str, Any]:
    """One slot of a ``multiColorBox`` report, in the shape seen on a Kobra X (firmware 2.0.2.8)."""
    return {
        "brand_name": "anycubic", "color": list(color), "color_group": [[*color, 255]], "consumables_percent": 100,
        "edit_status": 1, "icon_type": 0, "index": index, "material_name": "", "sku": "", "status": status,
        "type": material, "weight": 1000,
    }


def rack_box(slots: list[dict[str, Any]] | None = None, box_id: int = -1) -> dict[str, Any]:
    """The 4-slot rack on the print head (box id -1) with synthetic colours; ``box_id`` >= 0 is an ACE unit."""
    if slots is None:
        slots = [
            rack_slot(0, (250, 250, 250)), rack_slot(1, (10, 10, 10)),
            rack_slot(2, (0, 0, 200)), rack_slot(3, (200, 0, 0)),
        ]
    return {
        "auto_feed": 0, "drying_status": {"duration": 0, "remain_time": 0, "status": 0, "target_temp": 0},
        "humidity": 0, "id": box_id, "loaded_slot": -1, "model_id": 40002, "slots": slots, "status": 1, "temp": 0,
    }


@dataclass
class Scenario:
    """Simulated printer state and rules for answering the commands."""

    info_state: str = "free"
    project: dict[str, Any] | None = None
    answer_info: bool = True
    nozzle: float = 25.0
    nozzle_target: float = 0.0
    bed: float = 24.0
    bed_target: float = 0.0
    light_on: bool = False
    light_brightness: int = 0
    #: False: as observed once on the real Kobra X, the light always turns on at 100%.
    light_keeps_brightness: bool = True
    fan_pct: int = 0
    speed_mode: int = 2
    #: False: the printer ignores ``print/update`` (the mode read back does not change).
    speed_mode_applies: bool = True
    speed_mode_delay: float = 0.0
    position: dict[str, float] = field(default_factory=lambda: {"x": 10.0, "y": 20.0, "z": 30.0})
    printer_homed: bool = False
    files: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"filename": "cube.gcode", "is_dir": False, "size": 12345, "timestamp": 1764000000000},
            {"filename": "test_model", "is_dir": True, "size": 0, "timestamp": 1764000000000},
        ]
    )
    #: True: firmware that ignores ``page_num`` and always repeats the first page.
    ignore_paging: bool = False
    upload_url: str | None = f"http://127.0.0.1:1/gcode_upload?s={SECRET_TOKEN}"
    reply_temperature: bool = False
    home_delay: float = 0.05
    start_outcome: str = "heating"  # heating | abort10111 | silent
    stop_code: int = 10601
    #: Boxes of the ``multiColorBox`` report (see ``rack_box``). Empty: no rack reported.
    boxes: list[dict[str, Any]] = field(default_factory=list)
    answer_boxes: bool = True

    def reports(self) -> list[dict[str, Any]]:
        out = []
        if self.answer_info:
            out.append({
                "type": "info", "action": "report", "state": "done", "code": 200,
                "data": {
                    "state": self.info_state,
                    "project": self.project,
                    "print_speed_mode": self.speed_mode,
                    "printerName": "Spy",
                    "version": "2.0.2.8",
                    "urls": {"fileUploadurl": self.upload_url} if self.upload_url else {},
                },
            })
        out += [
            {"type": "tempature", "action": "query", "state": "done", "code": 200, "data": {
                "curr_nozzle_temp": self.nozzle, "target_nozzle_temp": self.nozzle_target,
                "curr_hotbed_temp": self.bed, "target_hotbed_temp": self.bed_target}},
            {"type": "light", "action": "query", "state": "done", "code": 200, "data": {
                "lights": [{"type": 3, "status": 1 if self.light_on else 0,
                            "brightness": self.light_brightness if self.light_on else 0}]}},
            {"type": "fan", "action": "query", "state": "done", "code": 200, "data": {"fan_speed_pct": self.fan_pct}},
            {"type": "peripherie", "action": "query", "state": "done", "code": 200, "data": {"camera": 1, "multiColorBox": 1, "udisk": 0}},
            {"type": "axis", "action": "query", "state": "done", "code": 200, "data": dict(self.position)},
        ]
        if self.answer_boxes:
            out.append({"type": "multiColorBox", "action": "getInfo", "state": "success", "code": 200,
                        "data": {"head_tools_model": 1, "multi_color_box": json.loads(json.dumps(self.boxes))}})
        return out

    def respond(self, payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
        kind, action, data = payload.get("type"), payload.get("action"), payload.get("data")

        def rep(state: str = "done", code: int = 200, d: Any = None, act: str | None = None) -> dict[str, Any]:
            return {"type": kind, "action": act or action, "state": state, "code": code, "msg": state, "data": d,
                    "msgid": "printer-made"}

        if (kind, action) == ("file", "listLocal"):
            path = data.get("path") if isinstance(data, dict) else None
            records = self.files if path == "/" else []
            size = data.get("page_size") or len(records)
            start = 0 if self.ignore_paging else (max(1, data.get("page_num") or 1) - 1) * size
            return [(0.0, rep(d={"list_mode": 0, "records": records[start:start + size]}))]
        if (kind, action) == ("light", "control"):
            self.light_on = bool(data["status"])
            self.light_brightness = data["brightness"] if self.light_keeps_brightness else 100
            return [(0.0, rep())]
        if (kind, action) == ("tempature", "set"):
            if data["type"] in (0, 2):
                self.nozzle_target = data["target_nozzle_temp"]
            if data["type"] in (1, 2):
                self.bed_target = data["target_hotbed_temp"]
            return [(0.0, rep())] if self.reply_temperature else []
        if (kind, action) == ("fan", "setSpeed"):
            self.fan_pct = data["fan_speed_pct"]
            return []
        if (kind, action) == ("axis", "move"):
            if data["move_type"] == 2:
                self.printer_homed = True
                self.info_state = "busy"
                asyncio.get_running_loop().call_later(self.home_delay, setattr, self, "info_state", "free")
                return [(self.home_delay, rep())]
            if not self.printer_homed:
                return [(0.0, rep(state="failed", code=10001))]
            axis = {1: "x", 2: "y", 3: "z"}[data["axis"]]
            self.position[axis] += data["distance"] if data["move_type"] == 1 else -data["distance"]
            return [(0.0, rep())]
        if (kind, action) == ("axis", "turnOff"):
            self.printer_homed = False
            return []
        if (kind, action) == ("print", "start"):
            if self.start_outcome == "silent":
                return []
            first = (0.0, rep(state="checking", act="start"))
            if self.start_outcome == "abort10111":
                return [first, (0.05, {"type": "print", "action": "stop", "state": "stoped", "code": 10111,
                                       "msg": "abnormal end of task", "data": {"taskid": "-1"}})]
            return [first, (0.05, rep(state="hotbed_heating", act="start"))]
        if (kind, action) == ("print", "stop"):
            self.project = None
            self.info_state = "free"
            return [(0.0, rep(state="stoped", code=self.stop_code))]
        if (kind, action) == ("print", "update"):
            if self.speed_mode_applies:
                # Like the real Kobra X: it answers "updated" 200 at once, the value in ``info`` changes later.
                asyncio.get_running_loop().call_later(
                    self.speed_mode_delay, setattr, self, "speed_mode", data["settings"]["print_speed_mode"])
            return [(0.0, rep(state="updated"))]
        if (kind, action) in (("print", "pause"), ("print", "resume")):
            return [(0.0, rep())]
        return []


def is_query(payload: dict[str, Any]) -> bool:
    """A library read query: only ``type``, ``action`` and an empty ``data``, no msgid."""
    return set(payload) == {"type", "action", "data"} and payload["data"] == {}


class SpyClient(server._Client):  # noqa: SLF001
    """Replaces ``publish_wire``: records every message and lets the scenario answer.

    Read queries go into ``queries``, everything else into ``published``.
    """

    def __init__(
        self,
        scenario: Scenario,
        published: list[tuple[str, dict[str, Any]]],
        queries: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> None:
        info = PrinterConnectionInfo(
            host=SPY_HOST,
            discovery=DiscoveryInfo(token="t" * 32, ctrl_info_url=f"http://{SPY_HOST}/ctrl", model_id=MODEL_ID),
            credentials=BrokerCredentials(host=SPY_HOST, port=9883, username="u", password="p", device_id=DEVICE_ID),
        )
        super().__init__(info)
        self.scenario = scenario
        self.published = published
        self.queries = queries if queries is not None else []

    async def connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    def _deliver(self, delay: float, message: dict[str, Any]) -> None:
        topic = report_topic(str(message.get("type")))
        body = json.dumps(message).encode()
        asyncio.get_running_loop().call_later(delay, self._handle_message, topic, body)

    def record_and_answer(self, topic: str, payload: dict[str, Any]) -> None:
        """What the fake printer does when it receives a message."""
        payload = json.loads(json.dumps(payload))
        if is_query(payload):
            self.queries.append((topic, payload))
            for message in self.scenario.reports():
                if message["type"] == payload["type"]:
                    self._deliver(0.01, message)
            return
        self.published.append((topic, payload))
        for delay, message in self.scenario.respond(payload):
            self._deliver(delay, message)

    def publish_wire(self, topic: str, payload: dict[str, Any]) -> None:
        if not self.is_connected:
            raise server.AnycubicLanError("Not connected to the printer.")
        self.record_and_answer(topic, payload)


class FakePaho:
    """Fake paho client: receives what the REAL ``publish_wire`` puts on the wire.

    ``fail`` maps (type, action) to a return code other than 0: that message does
    not "leave" (like a failed publish) and the fake printer does not see it.
    """

    def __init__(self, client: SpyClient) -> None:
        self.client = client
        self.wire: list[tuple[str, str]] = []
        self.fail: dict[tuple[Any, Any], int] = {}

    def publish(self, topic: str, payload: str) -> Any:
        body = json.loads(payload)
        rc = self.fail.get((body.get("type"), body.get("action")), 0)
        self.wire.append((topic, payload))
        if rc == 0:
            self.client.record_and_answer(topic, body)
        return type("Info", (), {"rc": rc})()

    def disconnect(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass


class WireClient(SpyClient):
    """Like ``SpyClient`` but with the server's real ``publish_wire`` on top of a fake paho."""

    publish_wire = server._Client.publish_wire  # noqa: SLF001

    async def connect(self) -> None:
        await super().connect()
        self._mqtt = FakePaho(self)  # type: ignore[assignment]

    async def disconnect(self) -> None:
        await super().disconnect()
        self._mqtt = None


class SpyPrinter(server.Printer):
    def __init__(self, scenario: Scenario, host: str = SPY_HOST, http_port: int = 1, wire: bool = False) -> None:
        super().__init__(host, http_port)
        self.scenario = scenario
        self.wire = wire
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def _open(self) -> server._Client:  # noqa: SLF001
        client = (WireClient if self.wire else SpyClient)(self.scenario, self.published, self.queries)
        await client.connect()
        return client

    def actions(self) -> list[tuple[str, dict[str, Any]]]:
        """Publications other than reads (file listing)."""
        return [(t, m) for t, m in self.published if (m.get("type"), m.get("action")) != ("file", "listLocal")]


def install(scenario: Scenario | None = None, **kwargs: Any) -> SpyPrinter:
    printer = SpyPrinter(scenario or Scenario(), **kwargs)
    # Only the fake host or a loopback address (the local fake HTTP server of the upload tests).
    assert printer.host == SPY_HOST or loopback_guard.is_loopback_host(printer.host), printer.host
    server.PRINTER = printer
    return printer
