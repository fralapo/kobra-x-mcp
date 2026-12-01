"""Local MCP server (stdio) for an Anycubic Kobra X in LAN mode.

Reads: status, temperatures, current job, files, filaments/ACE, device info.
Physical actions: light, temperatures while idle, axis homing and jogging,
motors off, fan, file upload, start (with an optional filament mapping), pause,
resume and stop.

Every physical action goes through three barriers, all inside the server:
1. ``confirm=true`` (strict boolean);
2. human confirmation requested by the server through MCP elicitation (the SDK's
   ``Resolve``/``Elicit``, which works both with the server-initiated request protocol and
   with ``InputRequiredResult``). If the client does not support it, or the person declines,
   cancels or does not tick the confirmation box, the action is not sent. With
   ``KOBRA_CONFIRM_MODE=auto`` (opt-in, set only in the server configuration) this prompt is
   skipped and the server approves internally, logging a warning for every action;
3. after the confirmation, inside the action lock and right before sending, the state is
   read again and the plan rebuilt: if the message, or what the person read (for example
   the file being printed), has changed, the action is not sent.

``dry_run=true`` returns the exact message without publishing anything.
No action is ever retried. An action never opens a new connection.

Outputs towards the printer: a single MQTT one (``_Client.publish_wire``, for commands,
file listing and read queries) and a single HTTP one for files (``Printer._perform_upload``);
on top of these, the library's HTTP handshake when the connection is opened.

``KOBRA_HOST`` is required: without it, every tool answers with a clear error.

Credentials: the LAN handshake yields rotating MQTT credentials; they stay in memory
only and are never saved, logged or returned. The same applies to the ``s`` token of
the upload URL and to the deviceId.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import stat
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit

import aiohttp
from anycubic_lan import (
    AceSlot,
    AnycubicLanClient,
    AnycubicLanError,
    PrinterState,
    PrinterStatus,
    handshake,
)
from anycubic_lan.client import command_topic as library_command_topic
from anycubic_lan.client import light_command_data
from anycubic_lan.exceptions import NotConnectedError
from anycubic_lan.models import QUERY_ACTIONS, ReportKind
from mcp.server import MCPServer
from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from pydantic import BaseModel, Field

#: Printer address: REQUIRED, from ``KOBRA_HOST``. No default value: a server started
#: without configuration must not talk to an arbitrary printer.
HOST = os.environ.get("KOBRA_HOST", "").strip()
MISSING_HOST = (
    "KOBRA_HOST is not set: give the printer's IP address in the MCP server configuration "
    "(for example 'claude mcp add kobra -e KOBRA_HOST=<printer-ip> -- ...') and restart it."
)
HTTP_PORT = 18910
TOPIC_PREFIX = "anycubic/anycubicCloud/v1"

#: Maximum wait for the reply to a query (seconds).
QUERY_WAIT = 4.0
FILE_PAGE_SIZE = 50
FILE_MAX_PAGES = 20

# -- safety limits (enforced in code, covered by the tests) ----------------
NOZZLE_MAX_C = 260
BED_MAX_C = 100
MAX_JOG_MM = 10
FAN_MAX_PCT = 100
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
UPLOAD_EXTENSIONS = (".gcode", ".3mf")  # also covers .gcode.3mf
_UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+\-]{0,127}$")

# -- waits for each action (seconds) -----------------------------------------
#: XYZ home: the Kobra X only replies when the motion ends, after 23-41 s.
HOME_WAIT = 75.0
#: After the home: wait for ``info`` to go back from ``busy`` to ``free``.
SETTLE_WAIT = 15.0
JOG_WAIT = 20.0
DEFAULT_ACTION_WAIT = 10.0
#: Commands that the sources send without waiting for a reply: the outcome is checked by reading back.
SHORT_WAIT = 5.0
START_WAIT = 15.0
#: After the start: how long to watch ``print/report`` (a wrong filepath ends with 10111 in ~1 s).
START_WATCH = 6.0
#: Readbacks after light, fan and temperatures before saying that the value does not match.
READBACK_TRIES = 3
READBACK_PAUSE = 0.5
#: The speed mode is read back for longer: the real Kobra X updates it a few seconds after the reply.
SPEED_READBACK_TRIES = 7
SPEED_READBACK_PAUSE = 2.0
#: Minimum time allowed for an upload; above it, it grows with the size (see ``upload_timeout``).
UPLOAD_TIMEOUT = 300.0
#: Minimum tolerated speed: a 300 MB file gets about 21 minutes.
UPLOAD_MIN_BYTES_PER_S = 250_000
#: Cap on the printer's HTTP reply (it is a small JSON document).
UPLOAD_REPLY_MAX = 64 * 1024

#: Code of a successful stop on the Kobra X ("user initiated"): NOT an error.
STOP_OK_CODE = 10601
PAUSE_OK_CODE = 10401
#: "User initiated" codes with which the Kobra X confirms a stop and a pause (seen on 2026-12-01).
#: A resume answers ``resuming``/200 (``done``), already accepted as a normal code.
USER_ACTION_CODES = {"stop": STOP_OK_CODE, "pause": PAUSE_OK_CODE}
OK_CODES = (None, 0, 200)

#: Channel (``slicer`` or ``web``) of the topic of each command. Sources tested on the Kobra X
#: (kobracontrol, Kobralink) send axes, fan, print, file and ACE on ``slicer``; ``tempature/set``
#: on ``web``, and ``print/update`` (speed mode only) on ``web`` too. ``multiColorBox/setInfo`` is
#: not used and therefore cannot be sent: a command missing from this table is refused.
#: The light stays on ``web``: that is where it was observed accepted on this printer.
#: The read queries stay those of the library (``web``).
COMMAND_CHANNEL: dict[tuple[str, str], str] = {
    ("light", "control"): "web",
    ("tempature", "set"): "web",
    ("axis", "move"): "slicer",
    ("axis", "turnOff"): "slicer",
    ("fan", "setSpeed"): "slicer",
    ("print", "start"): "slicer",
    ("print", "pause"): "slicer",
    ("print", "resume"): "slicer",
    ("print", "stop"): "slicer",
    # Speed mode while printing: ``web`` channel in kobracontrol and Kobralink.
    ("print", "update"): "web",
    ("file", "listLocal"): "web",
}

#: Axis codes of ``axis/move``. ONE source (an Orca plugin) swaps X and Y; this map was
#: confirmed on a real Kobra X (fw 2.0.2.8) by reading the position after jogs on X, Y and Z.
AXIS_CODES: dict[str, int] = {"x": 1, "y": 2, "z": 3}
#: Home of all axes (X, Y and Z). Code 4 is ambiguous across the sources: not used.
HOME_ALL_AXIS = 5
MOVE_MINUS, MOVE_PLUS, MOVE_HOME = 0, 1, 2

logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("kobra-x-mcp")

# Strict types at the MCP boundary: without strict, pydantic turns "true" or 1 into
# True and a confirm that is not a boolean would run the action (found in the tests).
StrictConfirm = Annotated[bool, Field(strict=True, description="Must be the boolean true to proceed.")]
StrictDryRun = Annotated[
    bool, Field(strict=True, description="true: return the exact message without sending it or asking for confirmation.")
]
StrictOn = Annotated[bool, Field(strict=True, description="true turns the light on, false turns it off.")]
StrictBrightness = Annotated[int | None, Field(strict=True, description="Brightness 0-100 (only with on=true).")]
StrictNozzle = Annotated[
    int | None, Field(strict=True, description=f"Nozzle °C, 0-{NOZZLE_MAX_C} (0 turns it off). Omit to leave it unchanged.")
]
StrictBed = Annotated[
    int | None, Field(strict=True, description=f"Bed °C, 0-{BED_MAX_C} (0 turns it off). Omit to leave it unchanged.")
]
StrictJogMm = Annotated[int, Field(strict=True, description=f"Whole millimetres, 1-{MAX_JOG_MM}.")]
StrictFanPct = Annotated[int, Field(strict=True, description="Part cooling fan, 0-100 %.")]
StrictSpeedMode = Annotated[int, Field(strict=True, description="Speed mode: 1 quiet, 2 standard, 3 sport.")]
StrictLeveling = Annotated[bool, Field(strict=True, description="Automatic bed leveling before printing.")]
FilamentMapping = Annotated[
    list[dict[str, Any]] | None,
    Field(
        description=(
            "Optional. Which rack slot feeds each filament of the file: one entry for each filament, "
            '{"filament": 0, "slot": 3}, where filament is the tool number in the G-code (T0 = 0) and slot is the '
            'rack slot 0-3 from get_filaments. Optional checks in each entry: "material" ("PLA") and "color" '
            '("#rrggbb"); the start is refused if the slot holds something else. Omit to start without mapping '
            "(the printer then loads slot 0 by itself)."
        )
    ),
]
JogAxis = Literal["x", "y", "z"]
JogDirection = Literal["plus", "minus"]

_REPORTS_FOR_STATUS = ("info", "tempature", "light", "multiColorBox", "peripherie", "axis")


# --------------------------------------------------------------------------
# Validation and message building (pure, testable)
# --------------------------------------------------------------------------


class Refused(Exception):
    """Request refused before sending anything to the printer."""


def is_true(value: object) -> bool:
    """Only the boolean ``True`` confirms: no strings, no 1."""
    return value is True


def validate_int_range(name: str, value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Refused(f"{name} must be a number, got {value!r}.")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise Refused(f"{name} must be a whole number, got {value!r}.")
        value = int(value)
    if value < low or value > high:
        raise Refused(f"{name} out of range: {value} (allowed {low}-{high}).")
    return value


def validate_temperature(target: str, value: object) -> int:
    """Refuse negative values, values that are not numbers, and values over the limit (nozzle 260, bed 100)."""
    limit = NOZZLE_MAX_C if target == "nozzle" else BED_MAX_C
    return validate_int_range(f"{'nozzle' if target == 'nozzle' else 'bed'} temperature", value, 0, limit)


def validate_path(path: object) -> str:
    if not isinstance(path, str) or not path.strip():
        raise Refused("The path must be a string that is not empty, for example \"/\".")
    path = path.strip()
    if len(path) > 255 or ".." in path.split("/") or "\x00" in path:
        raise Refused("Invalid path.")
    return path if path.startswith("/") else "/" + path


def build_message(
    kind: str, action: str, data: Any, *, msgid: str | None = None, timestamp: int | None = None
) -> dict[str, Any]:
    """MQTT envelope ``{type, action, msgid, timestamp, data}``."""
    return {
        "type": kind,
        "action": action,
        "msgid": msgid if msgid is not None else str(uuid.uuid4()),
        "timestamp": timestamp if timestamp is not None else int(time.time() * 1000),
        "data": data,
    }


def topic_for(kind: str, action: str, model_id: int | str, device_id: str) -> str:
    channel = COMMAND_CHANNEL.get((kind, action))
    if channel is None:
        raise Refused(f"Command {kind}/{action} is not supported.")
    return f"{TOPIC_PREFIX}/{channel}/printer/{model_id}/{device_id}/{kind}"


def temperature_data(nozzle: object, bed: object) -> dict[str, int]:
    """``tempature/set``: type 0 nozzle only, 1 bed only, 2 both; the unused value is 0."""
    if nozzle is None and bed is None:
        raise Refused("Give at least one temperature (nozzle or bed).")
    n = validate_temperature("nozzle", nozzle) if nozzle is not None else None
    b = validate_temperature("bed", bed) if bed is not None else None
    kind = 2 if n is not None and b is not None else (0 if n is not None else 1)
    return {"type": kind, "target_nozzle_temp": n or 0, "target_hotbed_temp": b or 0}


def home_data() -> dict[str, int]:
    return {"axis": HOME_ALL_AXIS, "move_type": MOVE_HOME, "distance": 0}


def jog_data(axis: object, direction: object, distance: object) -> dict[str, int]:
    if axis not in AXIS_CODES:
        raise Refused(f"Invalid axis: {axis!r} (allowed x, y, z).")
    if direction not in ("plus", "minus"):
        raise Refused(f"Invalid direction: {direction!r} (allowed plus, minus).")
    mm = validate_int_range("distance", distance, 1, MAX_JOG_MM)
    if axis == "z" and direction != "plus":
        raise Refused("For safety the Z axis only moves up (direction=plus): no moves down towards the bed.")
    return {"axis": AXIS_CODES[str(axis)], "move_type": MOVE_PLUS if direction == "plus" else MOVE_MINUS, "distance": mm}


def fan_data(pct: object) -> dict[str, int]:
    """``fan/setSpeed``: a single field in each message; only ``fan_speed_pct`` (reported working on the Kobra X)."""
    return {"fan_speed_pct": validate_int_range("fan", pct, 0, FAN_MAX_PCT)}


def job_data(task_id: int | str) -> dict[str, str]:
    return {"taskid": str(task_id)}


#: Speed modes (``print_speed_mode``): 1 quiet, 2 standard, 3 sport (Kobralink, kobracontrol).
SPEED_MODES: dict[int, str] = {1: "quiet", 2: "standard", 3: "sport"}


def speed_mode_data(task_id: int | str, mode: object) -> dict[str, Any]:
    """``print/update`` with the speed mode only; only 1, 2 and 3 are allowed (real integers)."""
    if isinstance(mode, bool) or not isinstance(mode, int) or mode not in SPEED_MODES:
        raise Refused("Invalid speed mode: only 1 (quiet), 2 (standard) and 3 (sport) are allowed.")
    return {"taskid": str(task_id), "settings": {"print_speed_mode": mode}}


#: Box id of the spool rack on the print head in ``multiColorBox`` reports (ids 0-3 are ACE units).
RACK_BOX_ID = -1
#: Slots of the rack when no ACE is connected. With an ACE the numbering changes: not supported.
RACK_SLOTS = 4
#: ``status`` of a slot whose filament is loaded and ready.
SLOT_READY = 5
#: Materials that may be mapped. PLA only, for now.
MAPPING_MATERIALS = ("PLA",)
_MAPPING_KEYS = {"filament", "slot", "material", "color"}
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def _strict_int(name: str, value: object, low: int, high: int) -> int:
    """A real integer in range: no booleans, floats or strings."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise Refused(f"{name} must be a whole number, got {value!r}.")
    if value < low or value > high:
        raise Refused(f"{name} out of range: {value} (allowed {low}-{high}).")
    return value


def validate_filament_mapping(mapping: object) -> list[dict[str, Any]]:
    """Check the shape of ``filament_mapping`` (pure: the rack is checked by ``filament_mapping_data``).

    A list of ``{"filament": n, "slot": s}`` with optional ``"material"`` and ``"color"`` (what the
    caller expects to find in that slot). The filaments must be exactly 0..n-1, each once (one entry
    for each filament of the file, ``T0``, ``T1``, ...), and a slot may feed only one filament.
    """
    if not isinstance(mapping, list) or not mapping:
        raise Refused("filament_mapping must be a list with at least one entry (omit it to start without mapping).")
    if len(mapping) > RACK_SLOTS:
        raise Refused(f"filament_mapping has {len(mapping)} entries: the rack has {RACK_SLOTS} slots.")
    entries: list[dict[str, Any]] = []
    for position, raw in enumerate(mapping):
        if not isinstance(raw, dict):
            raise Refused(f"filament_mapping entry {position} must be an object, got {raw!r}.")
        unknown = sorted(str(k) for k in raw if k not in _MAPPING_KEYS)
        if unknown:
            raise Refused(f"filament_mapping entry {position} has unknown fields: {', '.join(unknown)}.")
        if "filament" not in raw or "slot" not in raw:
            raise Refused(f"filament_mapping entry {position} needs both 'filament' and 'slot'.")
        entry: dict[str, Any] = {
            "filament": _strict_int(f"filament (entry {position})", raw["filament"], 0, RACK_SLOTS - 1),
            "slot": _strict_int(f"slot (entry {position})", raw["slot"], 0, RACK_SLOTS - 1),
        }
        material = raw.get("material")
        if material is not None:
            if not isinstance(material, str) or material.strip().upper() not in MAPPING_MATERIALS:
                raise Refused(
                    f"material (entry {position}) must be one of {', '.join(MAPPING_MATERIALS)}, got {material!r}."
                )
            entry["material"] = material.strip().upper()
        color = raw.get("color")
        if color is not None:
            if not isinstance(color, str) or _HEX_COLOR.fullmatch(color) is None:
                raise Refused(f"color (entry {position}) must look like \"#rrggbb\", got {color!r}.")
            entry["color"] = color.lower()
        entries.append(entry)
    filaments = [e["filament"] for e in entries]
    if len(set(filaments)) != len(filaments):
        raise Refused("filament_mapping names the same filament twice.")
    if sorted(filaments) != list(range(len(entries))):
        raise Refused(
            f"filament_mapping must name the filaments 0 to {len(entries) - 1}, each once (got {sorted(filaments)})."
        )
    slots = [e["slot"] for e in entries]
    if len(set(slots)) != len(slots):
        raise Refused("filament_mapping uses the same slot for two filaments.")
    return sorted(entries, key=lambda e: e["filament"])


def rack_slots(boxes: object) -> dict[int, AceSlot]:
    """Slots of the head rack by index, from the boxes of a fresh ``multiColorBox`` report.

    Only the layout verified on the Kobra X is accepted: the rack alone (one box, id -1). With an
    ACE unit the ``ams_index`` numbering is different and not verified, so that is refused.
    """
    found = list(boxes) if isinstance(boxes, (list, tuple)) else []
    if not found:
        raise Refused("The printer reports no filament rack: filament mapping refused.")
    if any(box.id != RACK_BOX_ID for box in found):
        raise Refused(
            "The printer reports an ACE unit: the slot numbering with an ACE is not verified, "
            "filament mapping refused."
        )
    if len(found) != 1:
        raise Refused("The printer reports more than one rack: filament mapping refused.")
    slots: dict[int, AceSlot] = {}
    for slot in found[0].slots:
        if slot.index is None or slot.index in slots:
            raise Refused("The printer's rack report is not readable: filament mapping refused.")
        slots[slot.index] = slot
    if not slots:
        raise Refused("The printer's rack reports no slots: filament mapping refused.")
    return slots


def filament_mapping_data(mapping: object, slots: dict[int, AceSlot]) -> tuple[list[dict[str, Any]], list[str]]:
    """``ams_box_mapping`` entries and the table lines shown to the person.

    Every slot named must exist in the rack just read, be loaded, hold an allowed material and
    have a known colour; a material or colour given by the caller must match the slot.
    ``ams_index`` is the slot index of the rack (0-3 with no ACE); colours are ``[r, g, b, 255]``.
    """
    entries = validate_filament_mapping(mapping)
    out: list[dict[str, Any]] = []
    lines: list[str] = []
    for entry in entries:
        index = entry["slot"]
        slot = slots.get(index)
        if slot is None:
            raise Refused(f"Slot {index} does not exist in the rack (slots reported: {sorted(slots)}).")
        if slot.status != SLOT_READY:
            raise Refused(f"Slot {index} is empty or not ready (status {slot.status!r}).")
        material = (slot.material or "").strip().upper()
        if material not in MAPPING_MATERIALS:
            raise Refused(
                f"Slot {index} holds {slot.material!r}: only {', '.join(MAPPING_MATERIALS)} may be mapped for now."
            )
        if slot.color is None:
            raise Refused(f"Slot {index} has no readable colour.")
        color_hex = "#{:02x}{:02x}{:02x}".format(*slot.color)
        if entry.get("material", material) != material:
            raise Refused(f"Slot {index} holds {material}, not the requested {entry['material']}.")
        if entry.get("color", color_hex) != color_hex:
            raise Refused(f"Slot {index} holds colour {color_hex}, not the requested {entry['color']}.")
        rgba = [*slot.color, 255]
        out.append(
            {
                "paint_index": entry["filament"],
                "ams_index": index,
                "paint_color": list(rgba),
                "ams_color": list(rgba),
                "material_type": material,
            }
        )
        lines.append(f"filament {entry['filament']} (T{entry['filament']}) -> slot {index}: {material} {color_hex}")
    return out, lines


def start_print_data(
    filename: str, filesize: int, auto_leveling: bool, ams_box_mapping: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """``print/start`` for a file in the root of the internal storage.

    Without ``ams_box_mapping`` it sends ``use_ams=false`` and an empty mapping (the printer then
    loads slot 0 by itself); with it, ``use_ams=true`` and the entries of ``filament_mapping_data``.
    ``filepath`` is the folder ``"/"``: with ``"/<name>"`` the Kobra X ends with 10111.
    """
    mapping = [dict(entry) for entry in ams_box_mapping] if ams_box_mapping else []
    return {
        "taskid": "-1",
        "url": "",
        "filename": filename,
        "md5": "",
        "filepath": "/",
        "filetype": 1,
        "project_type": 1,
        "filesize": filesize,
        "ams_settings": {"use_ams": bool(mapping), "ams_box_mapping": mapping},
        "task_settings": {
            "auto_leveling": 1 if auto_leveling else 0,
            "vibration_compensation": 0,
            "flow_calibration": 0,
            "dry_mode": 0,
            "ai_settings": {"status": 0, "count": 0, "type": 1},
            "timelapse": {"status": 0, "count": 0, "type": 64},
            "drying_settings": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
            "model_objects_skip_parts": [],
        },
    }


def validate_upload_name(name: object) -> str:
    if not isinstance(name, str):
        raise Refused("The file name must be a string.")
    name = name.strip()
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise Refused("Invalid file name: no folders and no '..'.")
    if not _UPLOAD_NAME_RE.fullmatch(name):
        raise Refused("Invalid file name: letters, digits, space and _ . ( ) + - (at most 128 characters).")
    if not name.lower().endswith(UPLOAD_EXTENSIONS):
        raise Refused("Only .gcode or .3mf files are allowed.")
    return name


def upload_stored_names(name: str) -> tuple[str, ...]:
    """Names an upload can occupy on the printer.

    The Kobra X unpacks an ``X.gcode.3mf`` and stores it as ``X.gcode``, on top of any file with
    that name (seen on 2026-12-01): both names must be checked.
    """
    if name.lower().endswith(".gcode.3mf"):
        return (name, name[: -len(".3mf")])
    return (name,)


def validate_local_file(path: object) -> tuple[str, int]:
    """Absolute path of a regular local file within the size limit."""
    if not isinstance(path, str) or not path.strip():
        raise Refused("Give the absolute path of the local file.")
    path = path.strip()
    if not os.path.isabs(path) or "\x00" in path:
        raise Refused("The path of the local file must be absolute.")
    if not path.lower().endswith(UPLOAD_EXTENSIONS):
        raise Refused("Only .gcode or .3mf files are allowed.")
    try:
        info = os.stat(path)
    except OSError:
        raise Refused("Local file not found or not readable.") from None
    if not stat.S_ISREG(info.st_mode):
        raise Refused("The local path is not a regular file.")
    if info.st_size <= 0:
        raise Refused("The local file is empty.")
    if info.st_size > MAX_UPLOAD_BYTES:
        raise Refused(f"File too large: {info.st_size} bytes (maximum {MAX_UPLOAD_BYTES}).")
    return path, info.st_size


def upload_timeout(size: int) -> float:
    """At least ``UPLOAD_TIMEOUT``; for large files the time grows with the size."""
    return max(UPLOAD_TIMEOUT, size / UPLOAD_MIN_BYTES_PER_S)


class FileListing(list[dict[str, Any]]):
    """File listing that also says whether it is complete.

    ``complete=False``: the printer has more entries than the limit read (``FILE_MAX_PAGES`` pages):
    a name missing from the listing does not prove that the file does not exist.
    """

    complete: bool = True


class _ContentChanged(OSError):
    """The file read while sending is not the one the person confirmed."""


class _HashingReader(io.BufferedReader):
    """File reader that computes the sha256 while the file is being sent (a single pass).

    It always holds back at least one byte until the whole file has been read: if the digest
    is not the confirmed one it raises ``_ContentChanged`` BEFORE handing out the end, so the
    HTTP body stays shorter than the declared Content-Length and the request does not complete.
    """

    def __init__(self, raw: io.RawIOBase, size: int, expected_sha256: str) -> None:
        super().__init__(raw)
        self._size = size
        self._expected = expected_sha256
        self._digest = hashlib.sha256()
        self._taken = 0  # bytes read from the file
        self._given = 0  # bytes handed to the sender
        self._held = b""
        self._ended = False
        #: True only when the whole file has been read and the digest matches.
        self.verified = False
        #: True if the content read is not the confirmed one.
        self.changed = False

    def _finish(self) -> None:
        self._ended = True
        self.verified = self._taken == self._size and self._digest.hexdigest() == self._expected
        self.changed = not self.verified

    def read(self, size: int | None = -1) -> bytes:
        want = self._size + 1 if size is None or size < 0 else size
        while not self._ended and len(self._held) <= want:
            chunk = super().read(min(max(want, 64 * 1024), self._size - self._taken) or 1)
            if chunk:
                self._taken += len(chunk)
                self._digest.update(chunk)
                self._held += chunk
            if not chunk or self._taken >= self._size:
                # End of file, or all the expected bytes read: one more byte = the file grew.
                if chunk and super().read(1):
                    self._taken += 1
                self._finish()
        if self.changed:
            raise _ContentChanged("content differs from the confirmed one")
        out, self._held = self._held[:want], self._held[want:]
        self._given += len(out)
        return out

    def tell(self) -> int:
        return self._given

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if offset != 0 or whence != os.SEEK_SET:
            raise io.UnsupportedOperation("only rewinding to the start is supported")
        super().seek(0)
        self._digest = hashlib.sha256()
        self._taken = self._given = 0
        self._held = b""
        self._ended = self.verified = self.changed = False
        return 0


class _ReplyTooLong(Exception):
    pass


async def _read_capped(response: aiohttp.ClientResponse, limit: int) -> bytes:
    """The whole reply body (even if it arrives in pieces), but never more than ``limit`` bytes."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(8192):
        total += len(chunk)
        if total > limit:
            raise _ReplyTooLong
        chunks.append(chunk)
    return b"".join(chunks)


def upload_token(upload_url: str | None) -> str:
    """Only the ``s`` token of ``fileUploadurl``: host and port come from the configuration."""
    if not upload_url:
        raise Refused("The printer did not report its upload address.")
    values = parse_qs(urlsplit(upload_url).query).get("s")
    if not values or not values[0]:
        raise Refused("The printer's upload address does not contain the token.")
    return values[0]


def evaluate_reply(reply: dict[str, Any] | None, action: str, msgid: str | None = None) -> str:
    """Outcome of a reply report: accepted, rejected or uncertain.

    ``msgid`` is the one of the command sent. A report without ``code`` does not say "processed"
    (PROTOCOL.md section 5: 200 = processed): if it also carries a msgid different from ours it
    cannot be attributed to the command and the outcome stays uncertain.
    """
    if not isinstance(reply, dict):
        return "uncertain"
    state = reply.get("state")
    code = reply.get("code")
    if state == "failed":
        return "rejected"
    if code is not None and code == USER_ACTION_CODES.get(action):
        return "accepted"
    if code is None:
        theirs = reply.get("msgid")
        if msgid is not None and isinstance(theirs, str) and theirs and theirs != msgid:
            return "uncertain"
        return "accepted"
    if code in OK_CODES:
        return "accepted"
    return "rejected"


#: Phases that prove the print is really starting.
_START_PROOF = {
    "preheating", "auto_leveling", "hotbed_heating", "nozzle_heating", "nozzle_cooling",
    "nozzle_cooling_off", "hotbed_cooling_off", "nozzle_purging", "nozzle_wiping", "frequency_sweeping",
    "z_offset_calibrating", "extfilbox_filament_feeding", "ace_filament_feeding", "ace_filament_unfeeding",
    "printing",
}
#: Phases that only say "request received": on their own they are not enough (a 10111 can follow).
_START_RECEIVED = {"checking", "updated", "init"}


def classify_start_report(report: object) -> str | None:
    """A ``print`` report observed after ``print/start``.

    ``"failed"``: the printer ended or refused the start (e.g. ``stop/stoped`` 10111);
    ``"started"``: a preparation phase or ``printing``; ``"received"``: only taken in
    charge; ``None``: not about the start.
    """
    if not isinstance(report, dict):
        return None
    action, state, code = report.get("action"), report.get("state"), report.get("code")
    if action not in ("start", "stop"):
        return None
    if state in ("stoped", "failed"):
        return "failed"
    if action != "start":
        return None
    if code not in OK_CODES:
        return "failed"
    if state in _START_PROOF:
        return "started"
    if state in _START_RECEIVED:
        return "received"
    return None


def judge_start(reports: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    """Outcome of the start from the reports observed in the window: a refusal beats everything."""
    seen = [(classify_start_report(r), r) for r in reports]
    for wanted, outcome in (("failed", "rejected"), ("started", "accepted"), ("received", "uncertain")):
        hits = [r for label, r in seen if label == wanted]
        if hits:
            return outcome, hits[0] if wanted == "failed" else hits[-1]
    return "uncertain", None


def stop_guard(state: PrinterState, fresh: bool) -> str:
    """Task id for the STOP. Refuses only if the printer is clearly not printing.

    Without a known id it uses ``"-1"`` (the form of LAN prints); with a stale or
    unknown state the stop goes ahead anyway: when in doubt, stopping is the safe side.
    """
    if fresh and state.status == PrinterStatus.IDLE and (state.job is None or state.job.is_finished):
        raise Refused("No print in progress (printer idle): nothing to stop.")
    job = state.job
    if job is not None and job.task_id is not None:
        return str(job.task_id)
    return "-1"


def job_guard(state: PrinterState, action: str) -> int:
    """Check that ``action`` (pause/resume) makes sense now. Returns the task id."""
    status = state.status
    if status == PrinterStatus.UNKNOWN:
        raise Refused("Printer state unknown: action refused for safety.")
    allowed = {"pause": {PrinterStatus.PRINTING}, "resume": {PrinterStatus.PAUSED}}[action]
    if status not in allowed:
        raise Refused(f"No print in a suitable state (current state: {status.value}).")
    job = state.job
    if job is None or job.task_id is None:
        raise Refused("The printer did not report the print's identifier: action refused.")
    return job.task_id


def require_idle(state: PrinterState, what: str) -> None:
    status = state.status
    if status == PrinterStatus.UNKNOWN:
        raise Refused("Printer state unknown: action refused for safety.")
    if status != PrinterStatus.IDLE:
        raise Refused(f"{what} is only allowed while the printer is idle (current state: {status.value}).")


# --------------------------------------------------------------------------
# Action plan
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """An action ready to send, already validated against the state just read."""

    kind: str
    action: str
    data: Any
    description: str
    check: str
    #: Wait for the reply; ``None`` = ``DEFAULT_ACTION_WAIT`` read at send time.
    wait: float | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False)
    #: What the person confirmed besides the message. ``None`` = the whole description.
    #: The STOP signs only the identity of the print: the "state not confirmed" note in its
    #: description must not block it (when in doubt, stopping is the safe side).
    subject: str | None = None

    def timeout(self) -> float:
        return DEFAULT_ACTION_WAIT if self.wait is None else self.wait

    def signature(self) -> str:
        """Message plus confirmed subject: if either changes, the action is not sent.

        The message alone is not enough: LAN prints all have taskid -1, so pause, resume
        and stop of two different prints produce the same message.
        """
        subject = self.description if self.subject is None else self.subject
        return json.dumps([self.kind, self.action, self.data, subject], sort_keys=True, ensure_ascii=False)

    def question(self) -> str:
        return (
            f"CONFIRM PHYSICAL ACTION on the Kobra X printer ({PRINTER.host}):\n{self.description}\n\n"
            "Tick 'confirm' and accept only if you really want to run it now."
        )


@dataclass(frozen=True)
class Skip:
    """The resolver does not ask for confirmation (dry_run, confirm missing, refusal or error)."""

    result: dict[str, Any]


class _NoElicitation:
    """The client did not declare form elicitation: no confirmation is possible."""


NO_ELICITATION = _NoElicitation()


class _AutoApproved:
    """Automatic approval chosen by the user (``KOBRA_CONFIRM_MODE=auto``).

    Object internal to the server: it cannot be built from an MCP message, so a client
    cannot fake an automatic approval.
    """


AUTO_APPROVED = _AutoApproved()

#: ``ask`` (default): every physical action asks the person to confirm. ``auto``: no prompt;
#: strict ``confirm=true``, limits, state checks and the recheck inside the lock all stay.
#: Set only in the server configuration (environment variable), never from a tool.
CONFIRM_MODE = os.environ.get("KOBRA_CONFIRM_MODE", "ask").strip().lower()
if CONFIRM_MODE not in ("ask", "auto"):
    _LOGGER.warning("Invalid KOBRA_CONFIRM_MODE (%r): using 'ask'.", CONFIRM_MODE)
    CONFIRM_MODE = "ask"


class Confirmation(BaseModel):
    """Confirmation form shown to the person."""

    # strict: "true" or 1 do not count as a confirmation (same bug as the light incident).
    confirm: bool = Field(strict=True, description="I confirm that I want to run the described action on the printer NOW.")


def approval_status(approval: object) -> tuple[bool, str]:
    """(confirmed, reason). Only ``accept`` with ``confirm`` exactly True counts."""
    data = getattr(approval, "data", None)
    action = getattr(approval, "action", None)
    if data is AUTO_APPROVED:
        _LOGGER.warning("Physical action approved automatically (KOBRA_CONFIRM_MODE=auto).")
        return True, "automatic (KOBRA_CONFIRM_MODE=auto)"
    if data is NO_ELICITATION:
        return False, (
            "The MCP client does not support human confirmation (elicitation): action not executed. "
            "Run the action from the printer's panel or from a client that supports elicitation."
        )
    if action == "decline":
        return False, "The person declined the confirmation: action not executed."
    if action == "cancel":
        return False, "The person cancelled the confirmation: action not executed."
    if action == "accept" and isinstance(data, Confirmation) and data.confirm is True:
        return True, "confirmed"
    if action == "accept" and isinstance(data, Confirmation):
        return False, "The confirmation box was not ticked: action not executed."
    return False, "Human confirmation not received: action not executed."


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------


class _Client(AnycubicLanClient):
    """Client that also keeps the raw data that the library does not interpret.

    ``publish_wire`` is the only point from which an MQTT message leaves towards the printer:
    commands and the file listing call it directly, the library's read queries reach it
    through ``_publish`` (overridden here), which lets only queries through.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: dict[str, float] = {}
        self._arrived: dict[str, asyncio.Event] = {}
        self.raw_axis: dict[str, Any] | None = None
        self.raw_boxes: Any = None
        self.waiters: list[tuple[str, str, str | None, asyncio.Future[dict[str, Any]]]] = []
        #: msgids of the last messages sent by this server (to recognise late replies).
        self.sent_ids: deque[str] = deque(maxlen=256)
        self.watchers: list[tuple[str, asyncio.Queue[dict[str, Any]]]] = []

    def _handle_message(self, topic: str, payload: bytes) -> None:  # noqa: D401
        try:
            message = json.loads(payload)
        except ValueError:
            message = None
        is_ack = isinstance(topic, str) and topic.endswith("/response")
        if isinstance(message, dict) and not is_ack and isinstance(message.get("type"), str) and message["type"]:
            kind = message["type"]
            action = message.get("action")
            msgid = message.get("msgid")
            self.seen[kind] = time.monotonic()
            if (arrived := self._arrived.get(kind)) is not None:
                arrived.set()
            if kind == "axis" and isinstance(message.get("data"), dict):
                self.raw_axis = message["data"]
            if kind == "multiColorBox" and message.get("data") is not None:
                self.raw_boxes = message["data"]
            # A report carrying the msgid of one of OUR commands answers only that command:
            # a late reply to the previous command must not be attributed to the new one.
            # With a msgid made up by the printer (firmware 2.0.2.8) or none, the action decides.
            ours = isinstance(msgid, str) and msgid in self.sent_ids
            for waiter_kind, waiter_action, waiter_msgid, future in list(self.waiters):
                if future.done() or waiter_kind != kind:
                    continue
                if ours:
                    if waiter_msgid == msgid:
                        future.set_result(message)
                elif waiter_action == action:
                    future.set_result(message)
            for watch_kind, queue in list(self.watchers):
                if watch_kind == kind:
                    queue.put_nowait(message)
        super()._handle_message(topic, payload)

    def publish_wire(self, topic: str, payload: dict[str, Any]) -> None:
        """The ONLY MQTT exit of the server: commands, file listing and read queries."""
        client = self._mqtt
        if client is None or not self.is_connected:
            raise NotConnectedError("Not connected to the printer.")
        info = client.publish(topic, json.dumps(payload, separators=(",", ":")))
        if info.rc != 0:
            raise NotConnectedError(f"Publish failed (rc={info.rc}).")

    def _publish(self, kind: ReportKind, payload: Any) -> None:
        """The library's exit, routed through ``publish_wire`` and restricted to queries.

        ``query_all`` goes through here, and so do the queries that the library sends on its
        own after each connection. The library's commands (``pause``, ``stop``, ``set_light``, ...)
        do not: physical actions leave only from ``Printer._send_and_check``, after the barriers.
        """
        name = str(getattr(kind, "value", kind))
        if dict(payload) != {"type": name, "action": QUERY_ACTIONS.get(kind), "data": {}}:
            raise NotConnectedError("Only read queries may leave from here: command not sent.")
        self.publish_wire(library_command_topic(self.connection.model_id, self.connection.device_id, name), dict(payload))

    async def wait_reports(self, kinds: tuple[str, ...], since: float, timeout: float) -> bool:
        """True as soon as every one of ``kinds`` has a report that arrived after ``since`` (monotonic time)."""
        deadline = time.monotonic() + timeout
        for kind in kinds:
            while self.seen.get(kind, 0) < since:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                arrived = self._arrived.setdefault(kind, asyncio.Event())
                arrived.clear()
                try:
                    await asyncio.wait_for(arrived.wait(), remaining)
                except TimeoutError:
                    return False
        return True

    def expect(self, kind: str, action: str, msgid: str | None = None) -> asyncio.Future[dict[str, Any]]:
        """Wait for the reply report to a message that is about to be sent."""
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        entry = (kind, action, msgid, future)
        self.waiters.append(entry)
        if msgid:
            self.sent_ids.append(msgid)
        future.add_done_callback(lambda _f: self.waiters.remove(entry) if entry in self.waiters else None)
        return future

    def drop(self, future: asyncio.Future[dict[str, Any]]) -> None:
        """Remove a wait right away (send failed or time expired), without waiting for the loop."""
        self.waiters[:] = [entry for entry in self.waiters if entry[3] is not future]
        if not future.done():
            future.cancel()

    def watch(self, kind: str) -> tuple[asyncio.Queue[dict[str, Any]], Callable[[], None]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        entry = (kind, queue)
        self.watchers.append(entry)
        return queue, lambda: self.watchers.remove(entry) if entry in self.watchers else None


def _job_key(state: PrinterState) -> tuple[Any, Any] | None:
    """Identity of the print known to the printer (LAN prints all have taskid -1)."""
    job = state.job
    return None if job is None else (job.filename, job.task_id)


def _mask_topic(topic: str, device_id: str) -> str:
    return topic.replace(device_id, "<deviceId>") if device_id else topic


class Printer:
    def __init__(self, host: str, http_port: int = HTTP_PORT) -> None:
        self.host = host
        self.http_port = http_port
        self.client: _Client | None = None
        #: Successful home that is still valid. Reset on every connection change and as soon as
        #: the printer turns out not idle or with another print (see ``_on_state``).
        self.homed = False
        #: Print known at the time of the home: if it changes, the home is no longer valid.
        self._homed_job: tuple[Any, Any] | None = None
        #: True while a home or a jog of this server is running: the resulting "busy"
        #: state must not reset ``homed``.
        self._own_motion = False
        #: Grows on every drop, resume or reopening of the connection.
        self._link_epoch = 0
        self._connect_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        #: One physical action at a time; the STOP does not wait for this lock.
        self._action_lock = asyncio.Lock()

    async def _open(self) -> _Client:
        async with aiohttp.ClientSession() as session:
            info = await handshake(session, self.host)
        client = _Client(info)
        await client.connect()
        return client

    def _on_link(self, _connected: bool) -> None:
        """Connection dropped or resumed on its own (paho): the home done before is no longer valid."""
        self._link_epoch += 1
        self.homed = False

    def _on_state(self, state: PrinterState) -> None:
        """On every report: the home is valid only while the printer is idle and with the same known print."""
        if not self.homed or self._own_motion:
            return
        if state.status != PrinterStatus.IDLE or _job_key(state) != self._homed_job:
            self.homed = False

    async def ensure(self, *, allow_reconnect: bool = True) -> _Client:
        """Connected client. With ``allow_reconnect=False`` it never opens a connection."""
        async with self._connect_lock:
            if self.client is not None and self.client.is_connected:
                return self.client
            if not allow_reconnect:
                raise AnycubicLanError("Connection missing or lost: action not sent.")
            return await self._reopen_locked()

    async def _reopen_locked(self) -> _Client:
        """Close and reopen. Must be called with ``_connect_lock`` already held."""
        if not self.host:
            raise Refused(MISSING_HOST)
        await self._close_locked()
        client = await self._open()
        client.add_connection_listener(self._on_link)
        client.add_state_listener(self._on_state)
        self.client = client
        return client

    async def _close_locked(self) -> None:
        # New session or no session: the home done before is no longer valid.
        self.homed = False
        self._link_epoch += 1
        if self.client is not None:
            client, self.client = self.client, None
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Error while disconnecting")

    async def close(self) -> None:
        async with self._connect_lock:
            await self._close_locked()

    async def _reconnect(self, failed: _Client) -> _Client:
        """Reads only: a new handshake, unless someone else has already reopened."""
        async with self._connect_lock:
            if self.client is not None and self.client is not failed and self.client.is_connected:
                return self.client
            return await self._reopen_locked()

    async def refresh(self, kinds: tuple[str, ...] = _REPORTS_FOR_STATUS) -> tuple[_Client, bool]:
        """Send the read queries and wait for the replies (read only).

        Returns the client and ``True`` if all of ``kinds`` replied
        after the queries were sent (fresh data).
        """
        client = await self.ensure()
        start = time.monotonic()
        try:
            await client.query_all()
        except AnycubicLanError:
            # Reads only: one reconnection with a new handshake.
            client = await self._reconnect(client)
            start = time.monotonic()
            await client.query_all()
        return client, await client.wait_reports(kinds, start, QUERY_WAIT)

    async def fresh_state(self, kinds: tuple[str, ...]) -> tuple[_Client, PrinterState]:
        client, fresh = await self.refresh(kinds)
        if not fresh:
            raise Refused("The printer did not confirm a fresh state: action refused for safety.")
        return client, client.state

    async def list_files(self, path: str) -> FileListing:
        async with self._request_lock:
            client = await self.ensure()
            records = FileListing()
            records.complete = False  # becomes True only if the printer declares the listing finished
            seen: set[tuple[Any, Any]] = set()
            for page in range(1, FILE_MAX_PAGES + 1):
                message = build_message(
                    "file", "listLocal", {"path": path, "keyword": "", "page_num": page, "page_size": FILE_PAGE_SIZE}
                )
                future = client.expect("file", "listLocal", message["msgid"])
                topic = topic_for("file", "listLocal", client.connection.model_id, client.connection.device_id)
                try:
                    client.publish_wire(topic, message)
                    reply = await asyncio.wait_for(future, QUERY_WAIT)
                except TimeoutError as err:
                    raise AnycubicLanError("The printer did not answer the file listing.") from err
                finally:
                    client.drop(future)
                code = reply.get("code")
                if code not in (0, 200):
                    raise AnycubicLanError(f"The printer refused the file listing (code {code}).")
                data = reply.get("data") if isinstance(reply.get("data"), dict) else {}
                batch = data.get("records") if isinstance(data.get("records"), list) else []
                fresh = [
                    r for r in batch
                    if isinstance(r, dict) and (r.get("filename"), r.get("is_dir")) not in seen
                ]
                seen.update((r.get("filename"), r.get("is_dir")) for r in fresh)
                records.extend(fresh)
                # End: a short page, or a page without new names (firmware
                # that ignores page_num and always repeats the same page).
                if len(batch) < FILE_PAGE_SIZE or not fresh:
                    # Only a short page proves the end. A repeated full page may
                    # hide more files: the listing stays declared incomplete.
                    records.complete = len(batch) < FILE_PAGE_SIZE
                    break
            # Exit without break: FILE_MAX_PAGES full pages read, there are more.
            return records

    # -- actions ---------------------------------------------------------------

    def dry_run_view(self, plan: Plan) -> dict[str, Any]:
        client = self.client
        model_id = client.connection.model_id if client is not None else 20030
        device_id = client.connection.device_id if client is not None else ""
        if plan.kind == "http":
            return {
                "dry_run": True,
                "executed": False,
                "action": plan.description,
                "http_request": {
                    "method": "POST",
                    "url": f"http://{self.host}:{self.http_port}/gcode_upload?s=<hidden token>",
                    "multipart": {
                        "filename": plan.data["name"],
                        "gcode": f"<{plan.data['size']} bytes, application/octet-stream>",
                    },
                    "headers": {"X-File-Length": str(plan.data["size"])},
                },
                "local_file_sha256": plan.data["sha256"],
            }
        message = build_message(plan.kind, plan.action, plan.data)
        topic = topic_for(plan.kind, plan.action, model_id, device_id or "<deviceId>")
        return {
            "dry_run": True,
            "executed": False,
            "action": plan.description,
            "topic": _mask_topic(topic, device_id),
            "message": message,
            "note": "msgid and timestamp are examples: a real send generates new ones. Nothing was sent.",
        }

    async def perform(
        self, plan: Plan, build: Callable[[], Awaitable[Plan]] | None = None
    ) -> dict[str, Any]:
        """Recheck and send ONE command, then evaluate its outcome. No retries.

        With ``build`` the state is read again and the plan rebuilt INSIDE the action lock,
        right before sending: a confirmed action that waited for the lock (an upload takes
        minutes, a home up to ~90 s) is not sent on a stale state.
        The STOP does the same recheck but without the lock: it must be able to interrupt.
        """
        if plan.kind == "print" and plan.action == "stop":
            return await self._recheck_and_send(plan, build)
        async with self._action_lock:
            return await self._recheck_and_send(plan, build)

    async def _recheck_and_send(
        self, plan: Plan, build: Callable[[], Awaitable[Plan]] | None
    ) -> dict[str, Any]:
        if build is not None:
            try:
                again = await build()
            except Exception as err:  # noqa: BLE001
                return {"executed": False, "after_confirmation": _error(err)}
            if again.signature() != plan.signature():
                return {
                    "executed": False,
                    "refused": "The state changed after the confirmation: the action no longer matches the "
                    "confirmed one. Nothing sent.",
                }
            plan = again
        if plan.kind == "http":
            return await self._perform_upload(plan)
        return await self._send_and_check(plan)

    async def _send_and_check(self, plan: Plan) -> dict[str, Any]:
        try:
            client = await self.ensure(allow_reconnect=False)
        except AnycubicLanError as err:
            return {"outcome": "not_sent", "detail": str(err)}
        message = build_message(plan.kind, plan.action, plan.data)
        topic = topic_for(plan.kind, plan.action, client.connection.model_id, client.connection.device_id)
        wait = plan.timeout()
        future = client.expect(plan.kind, plan.action, message["msgid"])
        queue, unwatch = client.watch("print") if plan.check == "start" else (None, lambda: None)
        moving = plan.check in ("home", "jog")
        try:
            epoch = self._link_epoch
            if moving:
                self._own_motion = True
            try:
                client.publish_wire(topic, message)
            except AnycubicLanError as err:
                return {"outcome": "not_sent", "detail": str(err)}
            if plan.check in ("home", "start", "motors"):
                # From here on the homed position is no longer guaranteed until the outcome restores it.
                self.homed = False
            if queue is not None:
                result = await self._watch_start(queue, wait)
            else:
                try:
                    reply = await asyncio.wait_for(future, wait)
                except TimeoutError:
                    reply = None
                result = {"outcome": evaluate_reply(reply, plan.action, message["msgid"])}
                if reply is not None:
                    result["reply"] = _reply_view(reply)
                else:
                    result["detail"] = f"No reply within {wait:.0f} s."
                result = await self._verify(plan, result)
            if self._link_epoch != epoch:
                # Connection dropped or resumed in the middle of the action: no outcome is reliable.
                self.homed = False
                result["connection_interrupted"] = True
                if result["outcome"] == "accepted":
                    result["outcome"] = "uncertain"
                    result["detail"] = (
                        "The connection dropped during the action: read the state again before retrying."
                    )
            return result
        finally:
            if moving:
                self._own_motion = False
            unwatch()
            # Even if the send failed or the time expired: no wait is left hanging.
            client.drop(future)

    async def _watch_start(self, queue: asyncio.Queue[dict[str, Any]], wait: float) -> dict[str, Any]:
        """Outcome of ``print/start`` from ALL the ``print`` reports of the observation window.

        Waits up to ``wait`` for the first report about the start (even without a direct
        reply: a ``stop/stoped`` 10111 can arrive on its own), then watches for ``START_WATCH``.
        A refusal ends the window at once and beats any phase seen before; "accepted" is said
        only when the window is over, with a preparation phase or ``printing`` and no refusal.
        """
        reports: list[dict[str, Any]] = []
        limit = time.monotonic() + wait
        watching = False
        while True:
            remaining = limit - time.monotonic()
            if remaining <= 0:
                break
            try:
                report = await asyncio.wait_for(queue.get(), remaining)
            except TimeoutError:
                break
            label = classify_start_report(report)
            if label is None:
                continue
            reports.append(report)
            if label == "failed":
                break
            if not watching:
                watching = True
                limit = time.monotonic() + START_WATCH
        outcome, report = judge_start(reports)
        result: dict[str, Any] = {"outcome": outcome}
        if report is not None:
            result["reply"] = _reply_view(report)
        if outcome == "uncertain":
            result["detail"] = (
                f"Start received but no preparation phase within {START_WATCH:.0f} s: check get_current_job."
                if reports
                else f"No reply within {wait:.0f} s: check get_current_job before retrying."
            )
        return result

    async def _settle(self, timeout: float) -> PrinterState | None:
        """Read ``info`` again until the printer is idle again or the time expires."""
        deadline = time.monotonic() + timeout
        state: PrinterState | None = None
        while True:
            try:
                client, fresh = await self.refresh(("info", "axis"))
                state = client.state if fresh else None
            except Exception:  # noqa: BLE001
                state = None
            if state is not None and state.status != PrinterStatus.BUSY:
                return state
            if time.monotonic() >= deadline:
                return state
            await asyncio.sleep(1.0)

    async def _verify(self, plan: Plan, result: dict[str, Any]) -> dict[str, Any]:
        check = plan.check
        if check == "home":
            state = await self._settle(SETTLE_WAIT)
            status = state.status.value if state is not None else "unknown"
            result["state_after"] = status
            if result["outcome"] == "accepted" and state is not None and state.status == PrinterStatus.IDLE:
                self._homed_job = _job_key(state)
                self.homed = True
                result["position_mm"] = _position(self.client) if self.client else None
            elif result["outcome"] == "accepted":
                result["outcome"] = "uncertain"
                result["detail"] = "Reply received but the printer did not become idle again: read the state again."
            elif result["outcome"] == "uncertain":
                result["detail"] = (
                    "No end-of-home reply: "
                    + ("the printer is still busy." if status == "busy" else f"current state {status}.")
                    + " Check before retrying."
                )
            return result
        if check == "jog":
            try:
                client, _fresh = await self.refresh(("axis",))
                result["position_after_mm"] = _position(client)
            except Exception:  # noqa: BLE001
                result["position_after_mm"] = None
            result["position_before_mm"] = plan.extra.get("position_before")
            return result
        if check == "motors":
            # However it went, the homed position is no longer guaranteed.
            self.homed = False
            return result
        if check in ("temperature", "fan", "light", "speed"):
            return await self._verify_by_reading(plan, result)
        if check == "job":
            try:
                client, _fresh = await self.refresh(("info",))
                result["state_after"] = client.state.status.value
            except Exception:  # noqa: BLE001
                result["state_after"] = "unknown"
            return result
        return result

    async def _verify_by_reading(self, plan: Plan, result: dict[str, Any]) -> dict[str, Any]:
        """Temperatures, fan, light and speed mode: the outcome is compared with the value read back.

        - requested value read back, and it was different before: proof of the effect (an
          "uncertain" without a reply becomes "accepted");
        - value different from the requested one: an "accepted" becomes "uncertain", because the
          reply may be the late one of a previous command;
        - value already equal before the command: the readback proves nothing.
        """
        check = plan.check
        kinds = {"temperature": ("tempature",), "fan": ("fan",), "light": ("light",), "speed": ("info",)}[check]
        client: _Client | None = None
        fresh = matched = False
        # The speed mode arrives with ``info``: on the real Kobra X (2026-12-01) the new value showed up
        # between 1.5 and 8 s after the "updated" 200 reply, so it is read back for longer.
        tries, pause = (SPEED_READBACK_TRIES, SPEED_READBACK_PAUSE) if check == "speed" else (READBACK_TRIES, READBACK_PAUSE)
        for attempt in range(tries):
            if attempt:
                await asyncio.sleep(pause)  # the printer may update the value with a short delay
            try:
                client, fresh = await self.refresh(kinds)
            except Exception:  # noqa: BLE001
                client, fresh = None, False
            matched = fresh and client is not None and _matches(check, plan.data, client.state)
            if matched:
                break
        before = plan.extra.get("state_before")
        already = isinstance(before, PrinterState) and _matches(check, plan.data, before)
        result["verified_by_readback"] = bool(matched and not already)
        if not fresh or client is None:
            result["verification_note"] = "The printer did not answer the readback: effect not verified."
        elif not matched:
            result["read_back_value"] = _read_back(check, client.state)
            if result["outcome"] == "accepted":
                result["outcome"] = "uncertain"
                result["detail"] = (
                    "A positive reply arrived, but the readback shows a value different from the requested one: "
                    "it may be the late reply of a previous command. Read the state again before retrying."
                )
            elif result["outcome"] == "uncertain":
                result["detail"] = "No reply, and the readback shows a value different from the requested one."
        elif already:
            result["verification_note"] = (
                "The value was already the requested value before the command: the readback does not prove "
                "that it was executed."
            )
        elif result["outcome"] == "uncertain":
            result["outcome"] = "accepted"
            result["detail"] = "No direct reply, but the readback shows the requested value."
        return result

    async def _perform_upload(self, plan: Plan) -> dict[str, Any]:
        """The ONLY HTTP exit towards the printer. The token never appears in the outcome."""
        try:
            client, state = await self.fresh_state(("info",))
            token = upload_token(state.file_upload_url)
        except Refused as err:
            return {"outcome": "not_sent", "detail": str(err)}
        except Exception:  # noqa: BLE001
            return {"outcome": "not_sent", "detail": "Reading the state failed."}
        path, name, size = plan.data["path"], plan.data["name"], plan.data["size"]
        url = f"http://{self.host}:{self.http_port}/gcode_upload"
        changed = {
            "outcome": "uncertain",
            "detail": (
                "The content of the local file is no longer the confirmed one (different sha256): sending stopped "
                f"before the end. Check with list_files that '{name}' is not on the printer and, if it is, do not "
                "print it."
            ),
        }
        try:
            handle = _HashingReader(io.FileIO(path, "rb"), size, plan.data["sha256"])
        except OSError:
            return {"outcome": "not_sent", "detail": "Local file no longer readable."}
        try:
            with handle:
                info = os.fstat(handle.fileno())
                if info.st_size != size or info.st_mtime_ns != plan.data.get("mtime_ns", info.st_mtime_ns):
                    return {"outcome": "not_sent", "detail": "The local file changed after the confirmation."}
                form = aiohttp.FormData()
                form.add_field("filename", name)
                form.add_field("gcode", handle, filename=name, content_type="application/octet-stream")
                timeout = aiohttp.ClientTimeout(total=upload_timeout(size))
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    # No redirects: file and token go only to the configured host.
                    async with session.post(
                        url, params={"s": token}, data=form, headers={"X-File-Length": str(size)},
                        allow_redirects=False,
                    ) as response:
                        status = response.status
                        body = await _read_capped(response, UPLOAD_REPLY_MAX)
        except _ReplyTooLong:
            return {"outcome": "uncertain", "detail": "The printer's reply is too long: check with list_files."}
        except (TimeoutError, aiohttp.ClientError, OSError):
            if handle.changed:
                return changed
            # Fixed message: aiohttp exceptions contain the URL with the token.
            return {
                "outcome": "uncertain",
                "detail": "Upload interrupted or without a reply. Check with list_files before retrying.",
            }
        if handle.changed:
            return changed
        if status != 200:
            return {"outcome": "rejected", "detail": f"The printer answered HTTP {status}."}
        if not handle.verified:
            # The printer answered 200 without having received the whole file: not a successful upload.
            return {
                "outcome": "uncertain",
                "detail": "The printer answered before receiving the whole file. Check with list_files.",
            }
        try:
            answer = json.loads(body)
        except ValueError:
            return {"outcome": "uncertain", "detail": "The printer's reply is not readable."}
        code = answer.get("code") if isinstance(answer, dict) else None
        if code != 200:
            message = answer.get("message") if isinstance(answer, dict) else None
            safe = message.replace(token, "<token>") if isinstance(message, str) else None
            return {"outcome": "rejected", "code": code, "message": safe}
        stored = (answer.get("data") or {}).get("gcode") if isinstance(answer.get("data"), dict) else None
        result: dict[str, Any] = {
            "outcome": "accepted",
            "stored_name": stored,
            # Computed on the bytes read while sending: they are those of the confirmed file.
            "sent_sha256_matches_confirmed": True,
        }
        try:
            records = await self.list_files("/")
            match = [r for r in records if r.get("filename") == (stored or name) and not r.get("is_dir")]
            # Incomplete listing and file not found: neither yes nor no can be said.
            result["verified_in_listing"] = True if match else (False if records.complete else None)
            if match:
                result["listed_size"] = match[0].get("size")
        except Exception:  # noqa: BLE001
            result["verified_in_listing"] = None
        return result


def _reply_view(report: dict[str, Any]) -> dict[str, Any]:
    return {"state": report.get("state"), "code": report.get("code"), "message": report.get("msg")}


def _matches(check: str, data: dict[str, Any], state: PrinterState) -> bool:
    """Does the state read show the value requested by the command ``data``?"""
    if check == "temperature":
        t = state.temperatures
        ok = True
        if data["type"] in (0, 2):
            ok = ok and t.nozzle_target == data["target_nozzle_temp"]
        if data["type"] in (1, 2):
            ok = ok and t.bed_target == data["target_hotbed_temp"]
        return ok
    if check == "fan":
        return state.fans.fan_speed_pct == data["fan_speed_pct"]
    if check == "speed":
        return state.speed_mode_raw == data["settings"]["print_speed_mode"]
    if check == "light":
        light = state.lights[0] if state.lights else None
        if light is None or light.on != bool(data["status"]):
            return False
        # When off, the reported brightness does not matter; when on, it must be the requested one.
        return not data["status"] or light.brightness == data["brightness"]
    return False


def _read_back(check: str, state: PrinterState) -> dict[str, Any]:
    if check == "temperature":
        return {"nozzle_target_c": state.temperatures.nozzle_target, "bed_target_c": state.temperatures.bed_target}
    if check == "fan":
        return {"fan_pct": state.fans.fan_speed_pct}
    if check == "speed":
        return {"speed_mode": state.speed_mode_raw}
    light = state.lights[0] if state.lights else None
    return {"on": light.on if light else None, "brightness": light.brightness if light else None}


PRINTER = Printer(HOST)


# --------------------------------------------------------------------------
# Formatting (no tokens, signed URLs, device id, fileKey, video key)
# --------------------------------------------------------------------------


def _job_dict(state: PrinterState) -> dict[str, Any] | None:
    job = state.job
    if job is None:
        return None
    return {
        "file": job.filename,
        "progress_pct": job.progress,
        "layer": job.current_layer,
        "total_layers": job.total_layers,
        "elapsed_min": job.print_time,
        "remaining_min": job.remain_time,
        "job_state": job.state,
        "print_status": job.print_status.name.lower() if job.print_status else job.print_status_raw,
        "paused": job.is_paused,
        "has_task_id": job.task_id is not None,
    }


def _temps_dict(state: PrinterState) -> dict[str, Any]:
    t = state.temperatures
    return {
        "nozzle_c": t.nozzle,
        "nozzle_target_c": t.nozzle_target,
        "bed_c": t.bed,
        "bed_target_c": t.bed_target,
    }


def open_errors(errors: Any) -> list[dict[str, Any]]:
    """Open errors to show in ``get_status``.

    ``print`` reports with code 10601 (stop) or 10401 (pause), "user initiated", confirm a command
    that was asked for, not a fault: the library keeps them among the errors (seen on the Kobra X on
    2026-12-01) and they are dropped here.
    """
    confirmations = set(USER_ACTION_CODES.values())
    return [
        {"kind": e.kind, "code": e.code, "message": e.message}
        for e in errors
        if not (e.kind == "print" and e.code in confirmations)
    ]


def _position(client: _Client | None) -> dict[str, Any] | None:
    raw = client.raw_axis if client is not None else None
    if not isinstance(raw, dict):
        return None
    source = raw.get("coordinates") if isinstance(raw.get("coordinates"), dict) else raw
    pos = {axis: source.get(axis) for axis in ("x", "y", "z")}
    return pos if any(isinstance(v, (int, float)) for v in pos.values()) else None


def _error(err: Exception) -> dict[str, Any]:
    if isinstance(err, Refused):
        return {"executed": False, "refused": str(err)}
    return {"executed": False, "error": f"{type(err).__name__}: {err}"}


# --------------------------------------------------------------------------
# Plan building (reads the state, applies the guards)
# --------------------------------------------------------------------------


async def _build_light(on: object, brightness: object) -> Plan:
    if not isinstance(on, bool):
        raise Refused(f"'on' must be true or false, got {on!r}.")
    level = 0 if not on else (100 if brightness is None else validate_int_range("brightness", brightness, 0, 100))
    client, state = await PRINTER.fresh_state(("light", "info"))
    if state.status == PrinterStatus.UNKNOWN:
        raise Refused("Printer state unknown: action refused for safety.")
    if not state.lights or state.lights[0].type is None:
        raise Refused("The printer did not report which light to control.")
    data = light_command_data(on, level, state.lights[0].type)  # Kobra X: type 3
    text = f"{'Turn ON' if on else 'Turn OFF'} the light" + (f" at {level}%" if on else "") + "."
    return Plan("light", "control", data, text, check="light", extra={"state_before": state})


async def _build_job(action: str) -> Plan:
    client, state = await PRINTER.fresh_state(("info",))
    task_id = job_guard(state, action)
    name = state.job.filename if state.job else None
    verb = {"pause": "PAUSE", "resume": "RESUME"}[action]
    return Plan("print", action, job_data(task_id), f"{verb} the print in progress (file: {name}).", check="job")


async def _build_speed(mode: object) -> Plan:
    """Speed mode: only while a print is running (not paused), on its taskid."""
    client, state = await PRINTER.fresh_state(("info",))
    task_id = job_guard(state, "pause")  # same requirement as pause: a running print with an identifier
    data = speed_mode_data(task_id, mode)
    name = state.job.filename if state.job else None
    text = (
        f"Set speed mode {mode} ({SPEED_MODES[data['settings']['print_speed_mode']]}) for the "
        f"print in progress (file: {name}); current mode: {state.speed_mode_raw}."
    )
    return Plan(
        "print", "update", data, text, check="speed", wait=SHORT_WAIT, extra={"state_before": state},
        subject=f"print {name!r} taskid {task_id} mode {mode}",
    )


async def _build_stop() -> Plan:
    client, fresh = await PRINTER.refresh(("info",))
    task_id = stop_guard(client.state, fresh)
    name = client.state.job.filename if client.state.job else None
    text = (
        f"CANCEL the print in progress for good (file: {name}, taskid {task_id}). It cannot be resumed."
        + ("" if fresh else " Warning: the state was not confirmed by the printer.")
    )
    return Plan(
        "print", "stop", job_data(task_id), text, check="job", wait=START_WAIT,
        subject=f"print {name!r} taskid {task_id}",
    )


async def _build_temperature(nozzle: object, bed: object) -> Plan:
    data = temperature_data(nozzle, bed)
    client, state = await PRINTER.fresh_state(("info", "tempature"))
    require_idle(state, "Setting the temperatures")
    parts = []
    if data["type"] in (0, 2):
        parts.append(f"nozzle to {data['target_nozzle_temp']} °C" + (" (off)" if data["target_nozzle_temp"] == 0 else ""))
    if data["type"] in (1, 2):
        parts.append(f"bed to {data['target_hotbed_temp']} °C" + (" (off)" if data["target_hotbed_temp"] == 0 else ""))
    untouched = "bed" if data["type"] == 0 else ("nozzle" if data["type"] == 1 else None)
    text = "Set " + " and ".join(parts) + (f"; {untouched} unchanged." if untouched else ".")
    return Plan("tempature", "set", data, text, check="temperature", wait=SHORT_WAIT, extra={"state_before": state})


async def _build_home() -> Plan:
    client, state = await PRINTER.fresh_state(("info",))
    require_idle(state, "Homing the axes")
    return Plan(
        "axis", "move", home_data(),
        "HOME all axes (X, Y and Z): the toolhead and the bed move up to the end stops (up to ~45 s).",
        check="home", wait=HOME_WAIT,
    )


async def _build_jog(axis: object, direction: object, distance: object) -> Plan:
    data = jog_data(axis, direction, distance)
    client, state = await PRINTER.fresh_state(("info", "axis"))
    require_idle(state, "Moving the axes")
    if not PRINTER.homed:
        raise Refused("Run home_axes first in this session: jogging is allowed only after a successful home.")
    sign = "+" if data["move_type"] == MOVE_PLUS else "-"
    text = f"Move the {str(axis).upper()} axis by {sign}{data['distance']} mm (axis code {data['axis']})."
    return Plan("axis", "move", data, text, check="jog", wait=JOG_WAIT, extra={"position_before": _position(client)})


async def _build_motors_off() -> Plan:
    client, state = await PRINTER.fresh_state(("info",))
    require_idle(state, "Turning the motors off")
    return Plan(
        "axis", "turnOff", None,
        "TURN OFF the stepper motors: the axes become free and the homed position is lost.",
        check="motors", wait=SHORT_WAIT,
    )


async def _build_fan(pct: object) -> Plan:
    data = fan_data(pct)
    client, state = await PRINTER.fresh_state(("info", "fan"))
    if state.status in (PrinterStatus.UNKNOWN, PrinterStatus.BUSY):
        raise Refused(f"Fan: unsuitable state ({state.status.value}).")
    return Plan(
        "fan", "setSpeed", data, f"Set the part cooling fan to {data['fan_speed_pct']}%.",
        check="fan", wait=SHORT_WAIT, extra={"state_before": state},
    )


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: Last digest computed, keyed by (path, bytes, mtime_ns, inode): the plan is rebuilt several
#: times (after the confirmation, and on every round of the new protocol) and must not reread the file.
_SHA_CACHE: dict[tuple[str, int, int, int], str] = {}


def _file_identity(path: str) -> tuple[str, int, int, int]:
    try:
        info = os.stat(path)
    except OSError:
        raise Refused("Local file not found or not readable.") from None
    return path, info.st_size, info.st_mtime_ns, info.st_ino


async def _file_sha256(path: str) -> tuple[str, tuple[str, int, int, int]]:
    """Digest of the file and its identity; a single read as long as the file does not change."""
    identity = _file_identity(path)
    digest = _SHA_CACHE.get(identity)
    if digest is None:
        try:
            digest = await asyncio.to_thread(_sha256, path)
        except OSError:
            raise Refused("Local file not readable.") from None
        if _file_identity(path) != identity:
            raise Refused("The local file is changing: try again when it is complete.")
        _SHA_CACHE.clear()
        _SHA_CACHE[identity] = digest
    return digest, identity


async def _build_upload(local_path: object, remote_name: object) -> Plan:
    path, size = validate_local_file(local_path)
    name = validate_upload_name(remote_name if remote_name is not None else os.path.basename(path))
    client, state = await PRINTER.fresh_state(("info",))
    if state.status == PrinterStatus.UNKNOWN:
        raise Refused("Printer state unknown: action refused for safety.")
    upload_token(state.file_upload_url)  # only checks that it is there
    records = await PRINTER.list_files("/")
    taken = {r.get("filename") for r in records}
    for candidate in upload_stored_names(name):
        if candidate in taken:
            raise Refused(
                f"A file named '{candidate}' already exists on the printer: choose another name (no overwrites)."
            )
    if not records.complete:
        raise Refused(
            f"The printer has more than {len(records)} entries in the root and the listing read is incomplete: "
            f"cannot rule out that '{name}' already exists (no overwrites). Free some space from the panel and "
            "try again."
        )
    digest, identity = await _file_sha256(path)
    if identity[1] != size:
        raise Refused("The local file is changing: try again when it is complete.")
    data = {"path": path, "name": name, "size": size, "sha256": digest, "mtime_ns": identity[2]}
    text = f"UPLOAD the file '{name}' to the printer ({size} bytes, sha256 {digest[:12]}...) from {path}."
    return Plan("http", "upload", data, text, check="upload")


async def _build_start(filename: object, auto_leveling: object, filament_mapping: object = None) -> Plan:
    if not isinstance(filename, str) or not filename.strip():
        raise Refused("Give the name of the file to print.")
    if "/" in filename or "\\" in filename:
        raise Refused("First version: only files in the root of the storage can be started (no folders).")
    if not isinstance(auto_leveling, bool):
        raise Refused("auto_leveling must be true or false.")
    if filament_mapping is not None:
        # Shape first: a malformed mapping is refused without asking the printer anything.
        validate_filament_mapping(filament_mapping)
    client, state = await PRINTER.fresh_state(("info",) if filament_mapping is None else ("info", "multiColorBox"))
    require_idle(state, "Starting a print")
    ams_mapping, table = (None, [])
    if filament_mapping is not None:
        ams_mapping, table = filament_mapping_data(filament_mapping, rack_slots(state.ace_boxes))
    records = await PRINTER.list_files("/")
    match = [r for r in records if r.get("filename") == filename and not r.get("is_dir")]
    if not match and not records.complete:
        raise Refused(
            f"The file '{filename}' is not among the first {len(records)} entries of the root and the listing "
            "read is incomplete: cannot verify its name and size."
        )
    if not match:
        raise Refused(f"The file '{filename}' is not in the root of the printer's storage.")
    size = match[0].get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise Refused("The printer did not report the file size.")
    data = start_print_data(filename, size, auto_leveling, ams_mapping)
    if ams_mapping is None:
        text = (
            f"START PRINTING '{filename}' ({size} bytes) without filament mapping (use_ams=false: in the one "
            f"real test the printer loaded slot 0 by itself; pass filament_mapping to choose the slot), "
            f"automatic leveling {'yes' if auto_leveling else 'no'}. The printer will heat the nozzle and the bed."
        )
    else:
        # The table is part of what the person confirms: a rack change after the confirmation
        # changes the signature and the start is not sent.
        text = (
            f"START PRINTING '{filename}' ({size} bytes) with filament mapping (use_ams=true), automatic leveling "
            f"{'yes' if auto_leveling else 'no'}. The printer will heat the nozzle and the bed.\n"
            "Filament of the file -> rack slot (as read from the printer now):\n"
            + "\n".join(f"  {line}" for line in table)
            + "\nThe server cannot read the file: check that it uses exactly these filaments."
        )
    return Plan("print", "start", data, text, check="start", wait=START_WAIT)


# --------------------------------------------------------------------------
# Human confirmation (SDK resolvers) and execution
# --------------------------------------------------------------------------


async def _plan_or_skip(build: Callable[[], Awaitable[Plan]], confirm: object, dry_run: object) -> Plan | Skip:
    """Resolver: builds the plan only if a confirmation will have to be requested."""
    if dry_run is True or not is_true(confirm):
        return Skip({})
    try:
        return await build()
    except Refused as err:
        return Skip(_error(err))
    except Exception as err:  # noqa: BLE001
        return Skip(_error(err))


def _make_confirm(plan_resolver: Callable[..., Any]) -> Callable[..., Any]:
    """Resolver that asks the person to confirm the plan of ``plan_resolver``."""

    async def confirm_resolver(plan, ctx):  # type: ignore[no-untyped-def]
        if not isinstance(plan, Plan):
            return None
        if CONFIRM_MODE == "auto":
            return AUTO_APPROVED
        caps = ctx.client_capabilities
        elicitation = caps.elicitation if caps is not None else None
        if elicitation is None or (elicitation.form is None and elicitation.url is not None):
            return NO_ELICITATION
        return Elicit(plan.question(), Confirmation)

    confirm_resolver.__annotations__ = {
        "plan": Annotated[Any, Resolve(plan_resolver)],
        "ctx": Context,
        "return": Any,
    }
    confirm_resolver.__qualname__ = f"confirm_{plan_resolver.__name__}"
    confirm_resolver.__name__ = confirm_resolver.__qualname__
    return confirm_resolver


async def _execute(
    build: Callable[[], Awaitable[Plan]],
    confirm: object,
    dry_run: object,
    plan: object,
    approval: object,
    preview: str,
) -> dict[str, Any]:
    if dry_run is True:
        try:
            return PRINTER.dry_run_view(await build())
        except Exception as err:  # noqa: BLE001
            return {"dry_run": True, **_error(err)}
    if not is_true(confirm):
        return {
            "executed": False,
            "preview": f"This command would: {preview}. To run it, call it again with confirm=true: "
            "the server will ask the person to confirm. dry_run=true shows the exact message.",
        }
    if isinstance(plan, Skip):
        return plan.result or {"executed": False, "refused": "No action plan."}
    if not isinstance(plan, Plan):
        return {"executed": False, "refused": "No action plan: nothing sent."}
    confirmed, reason = approval_status(approval)
    if not confirmed:
        return {"executed": False, "action": plan.description, "human_confirmation": reason}
    # After the confirmation: state read again and plan rebuilt inside the action lock,
    # right before sending (``perform``); it must match the confirmed one.
    try:
        outcome = await PRINTER.perform(plan, build)
    except Exception as err:  # noqa: BLE001
        return {"action": plan.description, "outcome": "uncertain", "error": f"{type(err).__name__}"}
    if outcome.get("executed") is False:
        return {"action": plan.description, **outcome}
    return {"action": plan.description, "human_confirmation": reason, **outcome}


# --------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(_app: MCPServer[Any]) -> AsyncIterator[None]:
    try:
        yield None
    finally:
        await PRINTER.close()


mcp = MCPServer(
    name="kobra",
    instructions=(
        "Local control of an Anycubic Kobra X in LAN mode. The get_*/list_* tools are read only. "
        "Physical actions proceed only with confirm=true AND the confirmation that the server asks the person "
        "for directly (elicitation): never answer that question yourself. dry_run=true shows the exact message "
        "without sending it. Do not repeat an action whose outcome is 'uncertain' without reading the state first."
        + (
            " AUTOMATIC MODE is active (KOBRA_CONFIRM_MODE=auto): physical actions do NOT show the confirmation "
            "prompt; confirm=true, the limits and the state checks still apply. Always describe what you are about "
            "to do."
            if CONFIRM_MODE == "auto"
            else ""
        )
    ),
    lifespan=_lifespan,
)


# -- reads -----------------------------------------------------------------


async def get_status() -> dict[str, Any]:
    """General status: state, temperatures, current job, light, fans, position."""
    try:
        client, fresh = await PRINTER.refresh()
    except Exception as err:  # noqa: BLE001
        return _error(err)
    state = client.state
    light = state.lights[0] if state.lights else None
    return {
        "data_fresh": fresh,
        "status": state.status.value,
        "raw_state": state.printer_state,
        "temperatures": _temps_dict(state),
        "current_job": _job_dict(state),
        "light": {"type": light.type, "on": light.on, "brightness": light.brightness} if light else None,
        "fans": {"part_fan_pct": state.fans.fan_speed_pct, "aux_fan_pct": state.fans.aux_fan_speed_pct},
        "speed_mode": state.speed_mode_raw,
        "position_mm": _position(client),
        "homed_this_session": PRINTER.homed,
        "open_errors": open_errors(state.errors.values()),
    }


async def get_temperatures() -> dict[str, Any]:
    """Current and target temperatures of nozzle and bed (°C)."""
    try:
        client, fresh = await PRINTER.refresh(("tempature", "info"))
    except Exception as err:  # noqa: BLE001
        return _error(err)
    return {"data_fresh": fresh, **_temps_dict(client.state)}


async def get_current_job() -> dict[str, Any]:
    """Print in progress: file, progress, layers, elapsed and remaining time."""
    try:
        client, fresh = await PRINTER.refresh(("info",))
    except Exception as err:  # noqa: BLE001
        return _error(err)
    state = client.state
    job = _job_dict(state)
    return {"data_fresh": fresh, "status": state.status.value, "current_job": job, "note": None if job else "No print in progress."}


async def list_files(path: str = "/") -> dict[str, Any]:
    """List files and folders in the printer's internal storage (e.g. path="/test_model")."""
    try:
        clean = validate_path(path)
        records = await PRINTER.list_files(clean)
    except Exception as err:  # noqa: BLE001
        return _error(err)
    items = []
    for r in records:
        ts = r.get("timestamp")
        when = (
            datetime.fromtimestamp(ts / 1000, tz=timezone.utc).isoformat(timespec="seconds")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool)
            else None
        )
        items.append(
            {
                "name": r.get("filename"),
                "display_name": r.get("display_name") or None,
                "is_dir": bool(r.get("is_dir")),
                "size_bytes": r.get("size"),
                "modified_utc": when,
            }
        )
    out: dict[str, Any] = {"path": clean, "count": len(items), "listing_complete": records.complete, "items": items}
    if not records.complete:
        out["note"] = f"Listing incomplete: the printer has more entries than the {len(items)} read."
    return out


async def get_filaments() -> dict[str, Any]:
    """Filaments loaded in the ACE: material, colour and state of each slot."""
    try:
        client, fresh = await PRINTER.refresh(("multiColorBox", "peripherie"))
    except Exception as err:  # noqa: BLE001
        return _error(err)
    state = client.state
    boxes = []
    for box in state.ace_boxes:
        boxes.append(
            {
                "id": box.id,
                "model_id": box.model_id,
                "status": box.status,
                # loaded_slot -1 with all slots at status 5 (Kobra X): the active
                # slot cannot be inferred reliably.
                "active_slot": box.loaded_slot_raw
                if box.loaded_slot_raw is not None and box.loaded_slot_raw >= 0
                else "unknown",
                "humidity_pct": box.humidity,
                "drying": box.drying.is_drying if box.drying else None,
                "slots": [
                    {
                        "index": s.index,
                        "material": s.material,
                        "color_rgb": list(s.color) if s.color else None,
                        "color_hex": "#{:02x}{:02x}{:02x}".format(*s.color) if s.color else None,
                        "raw_status": s.status,
                        "data_source": {0: "RFID", 1: "manual", 2: "empty"}.get(s.edit_status, s.edit_status),
                    }
                    for s in box.slots
                ],
            }
        )
    ace = state.peripherals.ace if state.peripherals else None
    return {"data_fresh": fresh, "ace_connected": ace, "boxes": boxes}


async def get_printer_info() -> dict[str, Any]:
    """Device information: model, firmware, IP, peripherals, declared features."""
    try:
        client, fresh = await PRINTER.refresh(("info", "peripherie"))
    except Exception as err:  # noqa: BLE001
        return _error(err)
    state = client.state
    p = state.peripherals
    return {
        "data_fresh": fresh,
        "model": state.model or client.connection.model_name,
        "model_id": client.connection.model_id,
        "name": state.printer_name,
        "firmware": state.firmware_version,
        "ip": state.ip or PRINTER.host,
        "peripherals": {
            "camera": p.camera if p else None,
            "ace": p.ace if p else None,
            "usb_disk": p.usb_disk if p else None,
        },
        "features": dict(state.features),
    }


# -- physical actions ----------------------------------------------------------
# Every tool has a plan resolver (_plan_*) and a confirmation resolver (_confirm_*):
# the SDK runs them before the body and asks the person the question.


async def _plan_set_light(on, brightness, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_light(on, brightness), confirm, dry_run)


_confirm_set_light = _make_confirm(_plan_set_light)


async def set_light(
    on: StrictOn,
    brightness: StrictBrightness = None,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_set_light)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_set_light)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: turn the light on/off (brightness 0-100). Acceptance observed on the Kobra X.

    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    preview = f"{'turn on' if on else 'turn off'} the light"
    return await _execute(lambda: _build_light(on, brightness), confirm, dry_run, plan, approval, preview)


async def _plan_pause_print(confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_job("pause"), confirm, dry_run)


_confirm_pause_print = _make_confirm(_plan_pause_print)


async def pause_print(
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_pause_print)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_pause_print)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: pause the print in progress. Verified on the Kobra X: the printer answers 10401 and parks the head.

    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    return await _execute(lambda: _build_job("pause"), confirm, dry_run, plan, approval, "pause the print")


async def _plan_resume_print(confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_job("resume"), confirm, dry_run)


_confirm_resume_print = _make_confirm(_plan_resume_print)


async def resume_print(
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_resume_print)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_resume_print)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: resume the paused print. Verified on the Kobra X: it answers resuming/200 and prints again after the nozzle reheats (about 100 s).

    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    return await _execute(lambda: _build_job("resume"), confirm, dry_run, plan, approval, "resume the print")


async def _plan_stop_print(confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(_build_stop, confirm, dry_run)


_confirm_stop_print = _make_confirm(_plan_stop_print)


async def stop_print(
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_stop_print)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_stop_print)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: cancel the print in progress (irreversible). Verified on the Kobra X: code 10601, the printer is free again within seconds.

    Uses the known taskid or "-1"; refuses only if the printer is clearly idle. Code 10601
    ("user initiated") is a success. Proceeds only with confirm=true and the person's confirmation.
    """
    return await _execute(_build_stop, confirm, dry_run, plan, approval, "CANCEL the print in progress")


async def _plan_set_temperature(nozzle, bed, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_temperature(nozzle, bed), confirm, dry_run)


_confirm_set_temperature = _make_confirm(_plan_set_temperature)


async def set_temperature(
    nozzle: StrictNozzle = None,
    bed: StrictBed = None,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_set_temperature)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_set_temperature)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: set the target temperature of the nozzle (max 260 °C) and/or the bed (max 100 °C).

    Only while the printer is idle; an omitted value is left unchanged, 0 turns that heater off.
    Heating while idle was verified on the Kobra X by an external source, not by this server.
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    preview = f"set nozzle={nozzle!r} °C, bed={bed!r} °C (None = unchanged)"
    return await _execute(lambda: _build_temperature(nozzle, bed), confirm, dry_run, plan, approval, preview)


async def _plan_home_axes(confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(_build_home, confirm, dry_run)


_confirm_home_axes = _make_confirm(_plan_home_axes)


async def home_axes(
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_home_axes)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_home_axes)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: home X, Y and Z (up to ~45 s; the outcome is judged by reading the state back).

    Only while the printer is idle. XYZ homing was verified on the Kobra X by an external source, not by this server.
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    return await _execute(_build_home, confirm, dry_run, plan, approval, "home all axes")


async def _plan_jog_axis(axis, direction, distance_mm, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_jog(axis, direction, distance_mm), confirm, dry_run)


_confirm_jog_axis = _make_confirm(_plan_jog_axis)


async def jog_axis(
    axis: JogAxis,
    direction: JogDirection,
    distance_mm: StrictJogMm,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_jog_axis)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_jog_axis)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: move one axis by 1-10 mm. Only after a successful home_axes in this session, while idle.

    Z only upwards (direction=plus). Returns the position before and after.
    Jogging was verified on the Kobra X by an external source, not by this server; the X/Y map of the
    axis codes is not confirmed (one source swaps it).
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    preview = f"move the {axis} axis ({direction}) by {distance_mm} mm"
    return await _execute(lambda: _build_jog(axis, direction, distance_mm), confirm, dry_run, plan, approval, preview)


async def _plan_motors_off(confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(_build_motors_off, confirm, dry_run)


_confirm_motors_off = _make_confirm(_plan_motors_off)


async def motors_off(
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_motors_off)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_motors_off)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: turn off the axis motors (homing must be done again). Verified on the Kobra X.

    Only while the printer is idle. Proceeds only with confirm=true and the person's confirmation.
    """
    return await _execute(_build_motors_off, confirm, dry_run, plan, approval, "turn off the motors")


async def _plan_set_fan(speed_pct, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_fan(speed_pct), confirm, dry_run)


_confirm_set_fan = _make_confirm(_plan_set_fan)


async def set_fan(
    speed_pct: StrictFanPct,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_set_fan)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_set_fan)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: set the part cooling fan (0-100 %). Verified on the Kobra X.

    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    return await _execute(lambda: _build_fan(speed_pct), confirm, dry_run, plan, approval, f"fan at {speed_pct}%")


async def _plan_set_print_speed(mode, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_speed(mode), confirm, dry_run)


_confirm_set_print_speed = _make_confirm(_plan_set_print_speed)


async def set_print_speed(
    mode: StrictSpeedMode,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_set_print_speed)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_set_print_speed)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: change the speed mode of the print in progress (1 quiet, 2 standard, 3 sport).

    Only while a print is running. The outcome is verified by reading the mode back from the printer.
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    preview = f"set speed mode {mode!r} for the print in progress"
    return await _execute(lambda: _build_speed(mode), confirm, dry_run, plan, approval, preview)


async def _plan_upload_file(local_path, remote_name, confirm, dry_run):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_upload(local_path, remote_name), confirm, dry_run)


_confirm_upload_file = _make_confirm(_plan_upload_file)


async def upload_file(
    local_path: str,
    remote_name: str | None = None,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_upload_file)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_upload_file)] = None,
) -> dict[str, Any]:
    """ACTION: upload a local .gcode/.3mf file (absolute path, max 300 MB) to the printer's storage.

    Never overwrites: refuses if the name already exists. Does not start the print.
    Upload of a plain .gcode was verified on the Kobra X. A .gcode.3mf is accepted but stored as .gcode (over any file of that name, so the server checks both names); starting one is not verified.
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the request (without the token).
    """
    preview = f"upload {local_path!r} to the printer"
    return await _execute(lambda: _build_upload(local_path, remote_name), confirm, dry_run, plan, approval, preview)


async def _plan_start_print(filename, auto_leveling, confirm, dry_run, filament_mapping=None):  # type: ignore[no-untyped-def]
    return await _plan_or_skip(lambda: _build_start(filename, auto_leveling, filament_mapping), confirm, dry_run)


_confirm_start_print = _make_confirm(_plan_start_print)


async def start_print(
    filename: str,
    auto_leveling: StrictLeveling = True,
    filament_mapping: FilamentMapping = None,
    confirm: StrictConfirm = False,
    dry_run: StrictDryRun = False,
    plan: Annotated[Any, Resolve(_plan_start_print)] = None,
    approval: Annotated[ElicitationResult[Confirmation], Resolve(_confirm_start_print)] = None,
) -> dict[str, Any]:
    """PHYSICAL ACTION: start printing a file already in the root of the internal storage.

    Only while the printer is idle. Without filament_mapping it sends use_ams=false (verified on the
    Kobra X: the printer loads slot 0 by itself). With filament_mapping it sends use_ams=true and one
    entry for each filament of the file, e.g. [{"filament": 0, "slot": 3}]: only the 4-slot rack with
    no ACE, only loaded PLA slots read from the printer right before the start; the confirmation shows
    the table "filament -> slot, material, colour". The server cannot read the file: the caller must
    name every filament the G-code uses. After the start it watches the printer for ~6 s to detect an
    immediate stop.
    Proceeds only with confirm=true and the person's confirmation; dry_run=true shows the message.
    """
    preview = (
        f"start printing {filename!r} without the ACE"
        if filament_mapping is None
        else f"start printing {filename!r} with the filament mapping {filament_mapping!r}"
    )
    return await _execute(
        lambda: _build_start(filename, auto_leveling, filament_mapping), confirm, dry_run, plan, approval, preview
    )


READ_TOOLS = (get_status, get_temperatures, get_current_job, list_files, get_filaments, get_printer_info)
ACTION_TOOLS = (
    pause_print, resume_print, stop_print, set_light, set_temperature, home_axes, jog_axis, motors_off,
    set_fan, set_print_speed, upload_file, start_print,
)

for _fn in READ_TOOLS:
    mcp.tool()(_fn)
for _fn in ACTION_TOOLS:
    mcp.tool()(_fn)


if __name__ == "__main__":
    if not HOST:
        # The server starts anyway: every tool answers with this same message.
        _LOGGER.error(MISSING_HOST)
    mcp.run()
