"""Tests of the filament mapping of ``start_print``: ONLY the fake printer (spy), never a real printer.

Run (from the repository root, see README):
    env KOBRA_HOST=127.0.0.1 .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import json
import unittest
from typing import Any

from spy import Scenario, install, rack_box, rack_slot, server  # noqa: I001
from test_server import MODES, _fast, call

from anycubic_lan import AceBox

#: A start without mapping: the message is the one sent before the mapping existed.
LEGACY_AMS = {"use_ams": False, "ams_box_mapping": []}
LEGACY_TEXT = (
    "START PRINTING 'cube.gcode' (12345 bytes) without filament mapping (use_ams=false: in the one "
    "real test the printer loaded slot 0 by itself; pass filament_mapping to choose the slot), "
    "automatic leveling yes. The printer will heat the nozzle and the bed."
)
RED = {"paint_index": 0, "ams_index": 3, "paint_color": [200, 0, 0, 255], "ams_color": [200, 0, 0, 255],
       "material_type": "PLA"}


def slots_of(box: dict[str, Any]) -> dict[int, Any]:
    return server.rack_slots((AceBox.from_data(box),))


class PureMappingTests(unittest.TestCase):
    def test_valid_shapes(self) -> None:
        validate = server.validate_filament_mapping
        self.assertEqual(validate([{"filament": 0, "slot": 3}]), [{"filament": 0, "slot": 3}])
        # Sorted by filament; material and colour normalised.
        self.assertEqual(
            validate([{"filament": 1, "slot": 0, "color": "#FFAA00"}, {"filament": 0, "slot": 2, "material": " pla "}]),
            [{"filament": 0, "slot": 2, "material": "PLA"}, {"filament": 1, "slot": 0, "color": "#ffaa00"}],
        )

    def test_wrong_types_and_shapes(self) -> None:
        bad: list[Any] = [
            None, [], {}, "0:3", 3, [3], ["0:3"], [None], [[0, 3]],
            [{"filament": 0}], [{"slot": 3}], [{}],
            [{"filament": "0", "slot": 3}], [{"filament": 0, "slot": "3"}],
            [{"filament": 0.0, "slot": 3}], [{"filament": 0, "slot": 3.0}],
            [{"filament": True, "slot": 3}], [{"filament": 0, "slot": False}],
            [{"filament": None, "slot": 3}], [{"filament": 0, "slot": None}],
            [{"filament": -1, "slot": 3}], [{"filament": 0, "slot": -1}],
            [{"filament": 0, "slot": 4}], [{"filament": 4, "slot": 0}],
            [{"filament": 0, "slot": 3, "ams_index": 3}], [{"filament": 0, "slot": 3, "extra": 1}],
            [{"filament": 0, "slot": 3, "material": 5}], [{"filament": 0, "slot": 3, "material": "PETG"}],
            [{"filament": 0, "slot": 3, "material": ""}],
            [{"filament": 0, "slot": 3, "color": "red"}], [{"filament": 0, "slot": 3, "color": "#fff"}],
            [{"filament": 0, "slot": 3, "color": [200, 0, 0]}], [{"filament": 0, "slot": 3, "color": "#c80000ff"}],
            [{"filament": i, "slot": i} for i in range(4)] + [{"filament": 0, "slot": 0}],
        ]
        for mapping in bad:
            with self.assertRaises(server.Refused, msg=repr(mapping)):
                server.validate_filament_mapping(mapping)

    def test_duplicates_and_gaps(self) -> None:
        for mapping, word in (
            ([{"filament": 0, "slot": 1}, {"filament": 0, "slot": 2}], "same filament twice"),
            ([{"filament": 0, "slot": 1}, {"filament": 1, "slot": 1}], "same slot"),
            ([{"filament": 1, "slot": 1}], "0 to 0"),
            ([{"filament": 0, "slot": 1}, {"filament": 2, "slot": 2}], "0 to 1"),
        ):
            with self.assertRaises(server.Refused) as caught:
                server.validate_filament_mapping(mapping)
            self.assertIn(word, str(caught.exception))

    def test_rack_layouts(self) -> None:
        self.assertEqual(sorted(slots_of(rack_box())), [0, 1, 2, 3])
        for boxes in ((), None, [], (AceBox.from_data(rack_box(box_id=0)),),
                      (AceBox.from_data(rack_box()), AceBox.from_data(rack_box(box_id=0))),
                      (AceBox.from_data(rack_box()), AceBox.from_data(rack_box())),
                      (AceBox.from_data(rack_box(slots=[])),),
                      (AceBox.from_data(rack_box(slots=[rack_slot(0, (1, 2, 3)), rack_slot(0, (1, 2, 3))])),)):
            with self.assertRaises(server.Refused, msg=repr(boxes)):
                server.rack_slots(boxes)

    def test_entries_and_table(self) -> None:
        entries, table = server.filament_mapping_data([{"filament": 0, "slot": 3}], slots_of(rack_box()))
        self.assertEqual(entries, [RED])
        self.assertEqual(table, ["filament 0 (T0) -> slot 3: PLA #c80000"])
        entries, table = server.filament_mapping_data(
            [{"filament": 1, "slot": 0, "material": "PLA", "color": "#FAFAFA"}, {"filament": 0, "slot": 2}],
            slots_of(rack_box()),
        )
        self.assertEqual([(e["paint_index"], e["ams_index"]) for e in entries], [(0, 2), (1, 0)])
        self.assertEqual(entries[1]["ams_color"], [250, 250, 250, 255])
        self.assertEqual(len(table), 2)

    def test_slot_refusals(self) -> None:
        three = rack_box(slots=[rack_slot(i, (i, i, i)) for i in range(3)])
        empty = rack_box(slots=[rack_slot(0, (1, 1, 1)), rack_slot(1, (2, 2, 2), status=0)])
        petg = rack_box(slots=[rack_slot(0, (1, 1, 1), material="PETG")])
        blank = rack_box(slots=[rack_slot(0, (1, 1, 1), material="")])
        no_color = rack_box(slots=[{**rack_slot(0, (1, 1, 1)), "color": None}])
        for box, mapping, word in (
            (three, [{"filament": 0, "slot": 3}], "does not exist"),
            (empty, [{"filament": 0, "slot": 1}], "empty or not ready"),
            (petg, [{"filament": 0, "slot": 0}], "only PLA"),
            (blank, [{"filament": 0, "slot": 0}], "only PLA"),
            (no_color, [{"filament": 0, "slot": 0}], "no readable colour"),
            (rack_box(), [{"filament": 0, "slot": 3, "color": "#0000c8"}], "not the requested #0000c8"),
        ):
            with self.assertRaises(server.Refused) as caught:
                server.filament_mapping_data(mapping, slots_of(box))
            self.assertIn(word, str(caught.exception))

    def test_start_payload_with_and_without_mapping(self) -> None:
        plain = server.start_print_data("cube.gcode", 12345, True)
        self.assertEqual(plain["ams_settings"], LEGACY_AMS)
        self.assertEqual(server.start_print_data("cube.gcode", 12345, True, None), plain)
        self.assertEqual(server.start_print_data("cube.gcode", 12345, True, []), plain)
        mapped = server.start_print_data("cube.gcode", 12345, True, [RED])
        self.assertEqual(mapped["ams_settings"], {"use_ams": True, "ams_box_mapping": [RED]})
        # Only ams_settings changes.
        self.assertEqual({k: v for k, v in mapped.items() if k != "ams_settings"},
                         {k: v for k, v in plain.items() if k != "ams_settings"})


class MappingToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _fast()
        self.scenario = Scenario(boxes=[rack_box()])
        self.printer = install(self.scenario)

    def starts(self) -> list[dict[str, Any]]:
        return [m for _t, m in self.printer.actions() if (m.get("type"), m.get("action")) == ("print", "start")]

    async def test_without_mapping_unchanged(self) -> None:
        """No mapping: the same message, the same question and no read of the rack, with or without a rack."""
        for boxes in ([rack_box()], []):
            self.scenario.boxes = boxes
            for args in ({"filename": "cube.gcode", "confirm": True},
                         {"filename": "cube.gcode", "confirm": True, "filament_mapping": None}):
                before = len(self.starts())
                _r, data, asked = await call("start_print", args)
                self.assertEqual(data["outcome"], "accepted", data)
                self.assertEqual(data["action"], LEGACY_TEXT)
                self.assertIn(LEGACY_TEXT, asked[0])
                message = self.starts()[-1]
                self.assertEqual(len(self.starts()), before + 1)
                self.assertEqual(message["data"]["ams_settings"], LEGACY_AMS)
                self.assertEqual(message["data"], server.start_print_data("cube.gcode", 12345, True))

    async def test_without_mapping_does_not_need_the_rack_report(self) -> None:
        self.scenario.answer_boxes = False
        _r, data, _ = await call("start_print", {"filename": "cube.gcode", "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)
        _r, data, _ = await call(
            "start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]})
        self.assertIn("fresh state", data["refused"])
        self.assertEqual(len(self.starts()), 1)

    async def test_valid_mapping_single(self) -> None:
        for mode in MODES:
            _r, data, asked = await call(
                "start_print",
                {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]},
                mode=mode,
            )
            self.assertEqual(data["outcome"], "accepted", (mode, data))
            self.assertIn("filament 0 (T0) -> slot 3: PLA #c80000", asked[0])
            self.assertIn("use_ams=true", asked[0])
            message = self.starts()[-1]
            self.assertEqual(message["data"]["ams_settings"], {"use_ams": True, "ams_box_mapping": [RED]})
            self.assertEqual(message["data"]["filepath"], "/")
            self.assertEqual(message["data"]["filesize"], 12345)

    async def test_valid_mapping_two_colours_with_checks(self) -> None:
        mapping = [
            {"filament": 1, "slot": 0, "material": "PLA", "color": "#fafafa"},
            {"filament": 0, "slot": 3, "material": "PLA", "color": "#C80000"},
        ]
        _r, data, asked = await call("start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": mapping})
        self.assertEqual(data["outcome"], "accepted", data)
        sent = self.starts()[-1]["data"]["ams_settings"]["ams_box_mapping"]
        self.assertEqual([(e["paint_index"], e["ams_index"], e["ams_color"]) for e in sent],
                         [(0, 3, [200, 0, 0, 255]), (1, 0, [250, 250, 250, 255])])
        self.assertIn("filament 0 (T0) -> slot 3: PLA #c80000", asked[0])
        self.assertIn("filament 1 (T1) -> slot 0: PLA #fafafa", asked[0])

    async def test_dry_run_shows_table_and_sends_nothing(self) -> None:
        for mode in MODES:
            _r, data, asked = await call(
                "start_print",
                {"filename": "cube.gcode", "dry_run": True, "confirm": True,
                 "filament_mapping": [{"filament": 0, "slot": 3}]},
                mode=mode,
            )
            self.assertTrue(data["dry_run"])
            self.assertFalse(data["executed"])
            self.assertIn("filament 0 (T0) -> slot 3: PLA #c80000", data["action"])
            self.assertEqual(data["message"]["data"]["ams_settings"], {"use_ams": True, "ams_box_mapping": [RED]})
            self.assertEqual(asked, [])
            # A refusal is visible in the dry run too.
            _r, data, asked = await call(
                "start_print",
                {"filename": "cube.gcode", "dry_run": True, "filament_mapping": [{"filament": 0, "slot": 3, "color": "#000000"}]},
                mode=mode,
            )
            self.assertIn("not the requested #000000", data["refused"])
            self.assertEqual(asked, [])
        self.assertEqual(self.starts(), [])

    async def test_without_confirm_nothing_happens(self) -> None:
        _r, data, asked = await call(
            "start_print", {"filename": "cube.gcode", "filament_mapping": [{"filament": 0, "slot": 3}]})
        self.assertFalse(data["executed"])
        self.assertIn("preview", data)
        self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])

    async def test_refusals_ask_nothing_and_send_nothing(self) -> None:
        cases: list[tuple[Any, str]] = [
            ([{"filament": 0, "slot": 4}], "out of range"),
            ([{"filament": 0, "slot": 1}, {"filament": 1, "slot": 1}], "same slot"),
            ([{"filament": 0, "slot": 1}, {"filament": 0, "slot": 2}], "same filament twice"),
            ([{"filament": 1, "slot": 1}], "0 to 0"),
            ([{"filament": "0", "slot": 1}], "whole number"),
            ([{"filament": 0, "slot": True}], "whole number"),
            ([{"filament": 0, "slot": 1.0}], "whole number"),
            ([{"filament": 0, "slot": 1, "ams_index": 2}], "unknown fields"),
            ([{"filament": 0, "slot": 1, "material": "PETG"}], "must be one of PLA"),
            ([{"filament": 0, "slot": 1, "color": "#ffffff"}], "not the requested #ffffff"),
            ([], "at least one entry"),
        ]
        for mapping, word in cases:
            _r, data, asked = await call(
                "start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": mapping})
            self.assertIn(word, data.get("refused", ""), (mapping, data))
            self.assertEqual(asked, [], mapping)
        self.assertEqual(self.printer.actions(), [])

    async def test_wrong_container_types_rejected(self) -> None:
        for mapping in ("0:3", 3, {"filament": 0, "slot": 3}, [3], ["0:3"], [[0, 3]]):
            result, data, asked = await call(
                "start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": mapping})
            self.assertTrue(result.is_error or "refused" in data, (mapping, data))
            self.assertNotIn("outcome", data)
            self.assertEqual(asked, [], mapping)
        self.assertEqual(self.printer.actions(), [])

    async def test_rack_state_refusals(self) -> None:
        mapping = [{"filament": 0, "slot": 3}]
        args = {"filename": "cube.gcode", "confirm": True, "filament_mapping": mapping}
        for boxes, word in (
            ([], "no filament rack"),
            ([rack_box(box_id=0)], "ACE unit"),
            ([rack_box(), rack_box(box_id=0)], "ACE unit"),
            ([rack_box(slots=[rack_slot(i, (9, 9, 9)) for i in range(3)])], "does not exist"),
            ([rack_box(slots=[rack_slot(i, (9, 9, 9), status=0 if i == 3 else 5) for i in range(4)])], "empty or not ready"),
            ([rack_box(slots=[rack_slot(i, (9, 9, 9), material="PETG" if i == 3 else "PLA") for i in range(4)])], "only PLA"),
        ):
            # A fresh fake printer for each layout (one long connection is tested below).
            self.scenario = Scenario(boxes=boxes)
            self.printer = install(self.scenario)
            _r, data, asked = await call("start_print", args)
            self.assertIn(word, data.get("refused", ""), (boxes, data))
            self.assertEqual(asked, [])
            self.assertEqual(self.printer.actions(), [])

    async def test_rack_removed_within_one_connection(self) -> None:
        """One long connection, as in real use: a rack read earlier must not stand in for the fresh report."""
        args = {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]}
        _r, data, _ = await call("start_print", {**args, "dry_run": True})
        self.assertIn("slot 3: PLA #c80000", data["action"])
        for boxes, word in (
            ([], "no filament rack"),
            ([rack_box(slots=[rack_slot(i, (9, 9, 9)) for i in range(3)])], "does not exist"),
            ([rack_box(), rack_box(box_id=0)], "ACE unit"),
            ([rack_box(slots=[rack_slot(i, (9, 9, 9), status=0 if i == 3 else 5) for i in range(4)])], "empty or not ready"),
        ):
            self.scenario.boxes = boxes
            _r, data, asked = await call("start_print", args)
            self.assertIn(word, data.get("refused", ""), (boxes, data))
            self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])
        # The full rack is back: the start goes through, with the colours of the last report.
        self.scenario.boxes = [rack_box(slots=[rack_slot(i, (0, 200, 0)) for i in range(4)])]
        _r, data, asked = await call("start_print", args)
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertEqual(self.starts()[-1]["data"]["ams_settings"]["ams_box_mapping"][0]["ams_color"], [0, 200, 0, 255])

    async def test_not_idle_refused(self) -> None:
        self.scenario.info_state = "busy"
        _r, data, asked = await call(
            "start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]})
        self.assertIn("only allowed while the printer is idle", data["refused"])
        self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])

    async def test_rack_change_after_confirmation(self) -> None:
        """The spool is changed between the question and the send: the confirmed table no longer holds."""
        def swap() -> None:
            self.scenario.boxes = [rack_box(slots=[rack_slot(i, (0, 200, 0)) for i in range(4)])]

        for mode in MODES:
            self.scenario.boxes = [rack_box()]
            before = len(self.starts())
            _r, data, asked = await call(
                "start_print",
                {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]},
                hook=swap, mode=mode,
            )
            self.assertIn("#c80000", asked[0])
            sent = self.starts()[before:]
            if not sent:
                # legacy: the recheck in the body finds a different plan and sends nothing.
                self.assertEqual(len(asked), 1, (mode, data))
                self.assertTrue("after_confirmation" in data or "refused" in data, (mode, data))
                self.assertNotIn("outcome", data)
                continue
            # auto: the plan resolver runs again, the plan differs, so the person is asked again
            # with the new table; only what that second question showed may be sent.
            self.assertEqual(len(asked), 2, (mode, data))
            self.assertIn("slot 3: PLA #00c800", asked[1])
            self.assertNotIn("#c80000", asked[1])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["data"]["ams_settings"]["ams_box_mapping"][0]["ams_color"], [0, 200, 0, 255])
        # The red spool confirmed first was never sent.
        for message in self.starts():
            self.assertNotEqual(message["data"]["ams_settings"]["ams_box_mapping"][0]["ams_color"], [200, 0, 0, 255])

    async def test_declined_sends_nothing(self) -> None:
        for answer in ("none", "decline", "cancel", "no-tick", "str-true", "int-one"):
            result, data, _asked = await call(
                "start_print",
                {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]},
                answer=answer,
            )
            self.assertNotEqual(data.get("outcome"), "accepted", (answer, data))
        self.assertEqual(self.printer.actions(), [])

    async def test_no_retry_on_rejection(self) -> None:
        self.scenario.start_outcome = "abort10111"
        _r, data, _ = await call(
            "start_print", {"filename": "cube.gcode", "confirm": True, "filament_mapping": [{"filament": 0, "slot": 3}]})
        self.assertEqual(data["outcome"], "rejected", data)
        self.assertEqual(len(self.starts()), 1)
        self.assertNotIn("FAKEUPLOADTOKEN", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
