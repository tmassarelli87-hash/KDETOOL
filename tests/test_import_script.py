import json
import unittest

from p2s2.import_script import (
    build_content_verification_script, build_import_script, build_verification_script,
)
from p2s2.inspect import InspectionError


def manifest():
    return {
        "schema_version": "1.0",
        "panel": {
            "location": "bottom", "alignment": "center", "length_mode": "fit_content",
            "thickness": 40, "floating": True, "opacity": "adaptive",
            "min_length": 480, "max_length": 520, "offset": 12,
        },
        "widgets": [
            {"order": 0, "plugin_id": "org.kde.plasma.digitalclock", "min_width_hint": 50,
             "config": {"General": {"text": '"; print("INJECTED"); //'}}},
            {"order": 1, "plugin_id": "org.kde.plasma.kickoff", "min_width_hint": 80,
             "config": {}},
        ],
    }


class ImportScriptTests(unittest.TestCase):
    def test_builds_script_with_data_encoded_as_json_and_only_planned_widgets(self):
        script = build_import_script(manifest(), [0], screen=0, width=100, height=800)
        line = next(line for line in script.splitlines() if "var data = JSON.parse(" in line)
        encoded = line.split("JSON.parse(", 1)[1][:-2]
        payload = json.loads(json.loads(encoded))
        self.assertEqual(len(payload["widgets"]), 1)
        self.assertEqual(payload["widgets"][0]["config"]["General"]["text"],
                         '"; print("INJECTED"); //')
        self.assertIn("screenGeometry(data.screen)", script)
        self.assertIn("knownWidgetTypes.indexOf", script)
        self.assertIn("widget_ids: widgetIds", script)
        verification = build_verification_script(42, 0, ["org.kde.plasma.digitalclock"])
        self.assertIn("P2S2_SCREEN_AND_WIDGETS_VERIFIED:", verification)
        self.assertIn("Imported widgets do not match", verification)
        with self.assertRaises(InspectionError):
            build_verification_script(-1, 0, [])
        with self.assertRaises(InspectionError):
            build_verification_script(42, 0, ['invalid";break'])

    def test_rejects_non_prefix_unknown_hints_and_overflow(self):
        item = manifest()
        for orders in ([1], [1, 0], [0, 0]):
            with self.subTest(orders=orders), self.assertRaises(InspectionError):
                build_import_script(item, orders, screen=0, width=100, height=800)
        with self.assertRaisesRegex(InspectionError, "exceed"):
            build_import_script(item, [0, 1], screen=0, width=100, height=800)
        item["widgets"][0]["min_width_hint"] = None
        with self.assertRaisesRegex(InspectionError, "hints"):
            build_import_script(item, [0], screen=0, width=100, height=800)
        with self.assertRaisesRegex(InspectionError, "install-only"):
            build_import_script(item, [], screen=0, width=100, height=800)

    def test_explicit_hints_are_used_without_modifying_manifest(self):
        item = manifest()
        item["widgets"][0]["min_width_hint"] = None
        build_import_script(item, [0], screen=0, width=100, height=800, width_hints={0: 80})
        self.assertIsNone(item["widgets"][0]["min_width_hint"])
        with self.assertRaisesRegex(InspectionError, "exceed"):
            build_import_script(item, [0], screen=0, width=100, height=800, width_hints={0: 101})

    def test_rejects_unrestorable_panel_or_invalid_config(self):
        for key, value in (("location", "unknown"),
                           ("floating", "true"), ("thickness", -1)):
            item = manifest()
            item["panel"][key] = value
            with self.subTest(key=key), self.assertRaises(InspectionError):
                build_import_script(item, [0], screen=0, width=100, height=800)
        item = manifest()
        item["widgets"][0]["config"] = {"General": {"bad": 1}}
        with self.assertRaisesRegex(InspectionError, "strings"):
            build_import_script(item, [0], screen=0, width=100, height=800)

    def test_restores_custom_panel_geometry_and_rejects_incomplete_bounds(self):
        item = manifest()
        item["panel"]["length_mode"] = "custom"
        script = build_import_script(item, [0], screen=0, width=100, height=800)
        self.assertIn("panel.minimumLength = data.panel.min_length", script)
        self.assertIn("panel.maximumLength = data.panel.max_length", script)
        self.assertIn("panel.offset = data.panel.offset", script)
        item["panel"]["max_length"] = None
        with self.assertRaisesRegex(InspectionError, "supplied together"):
            build_import_script(item, [0], screen=0, width=100, height=800)
        item["panel"]["max_length"] = 520
        item["panel"]["min_length"] = 521
        with self.assertRaisesRegex(InspectionError, "exceeds"):
            build_import_script(item, [0], screen=0, width=100, height=800)
        item["panel"]["min_length"] = None
        item["panel"]["max_length"] = None
        with self.assertRaisesRegex(InspectionError, "requires"):
            build_import_script(item, [0], screen=0, width=100, height=800)

    def test_rejects_incomplete_exported_order(self):
        item = manifest()
        item["panel"]["applet_order_complete"] = False
        with self.assertRaisesRegex(InspectionError, "order is incomplete"):
            build_import_script(item, [0], screen=0, width=100, height=800)
        item["panel"]["applet_order_complete"] = "false"
        with self.assertRaisesRegex(InspectionError, "boolean"):
            build_import_script(item, [0], screen=0, width=100, height=800)

    def test_vertical_layout_requires_and_uses_height_hints(self):
        item = manifest()
        item["panel"]["location"] = "left"
        with self.assertRaisesRegex(InspectionError, "minimum-height"):
            build_import_script(item, [0], screen=0, width=10, height=100)
        build_import_script(item, [0], screen=0, width=10, height=100, height_hints={0: 100})
        with self.assertRaisesRegex(InspectionError, "target height"):
            build_import_script(item, [0], screen=0, width=10, height=100, height_hints={0: 101})

    def test_content_verification_checks_widget_ids_properties_and_config(self):
        item = manifest()
        script = build_content_verification_script(
            42, 0, item["panel"], item["widgets"], [10, 11],
        )
        self.assertIn("P2S2_CONTENT_VERIFIED:", script)
        self.assertIn("panel.widgetById(item.id)", script)
        self.assertIn("widget.readConfig(key, missing)", script)
        self.assertIn('panel.readConfig("AppletOrder"', script)
        line = next(line for line in script.splitlines() if "var data = JSON.parse(" in line)
        encoded = line.split("JSON.parse(", 1)[1][:-2]
        payload = json.loads(json.loads(encoded))
        self.assertEqual(payload["widgets"][0]["id"], 10)
        self.assertEqual(payload["widgets"][0]["config"]["General"]["text"],
                         '"; print("INJECTED"); //')
        self.assertEqual(payload["panel"]["minimumLength"], 480)
        self.assertEqual(payload["panel"]["maximumLength"], 520)
        self.assertEqual(payload["panel"]["offset"], 12)
        for ids in ([10], [10, 10], [10, -1]):
            with self.subTest(ids=ids), self.assertRaises(InspectionError):
                build_content_verification_script(42, 0, item["panel"], item["widgets"], ids)

    def test_empty_configuration_groups_are_not_silently_discarded(self):
        item = manifest()
        item["widgets"][0]["config"] = {"empty": {}}
        with self.assertRaisesRegex(InspectionError, "empty widget configuration"):
            build_import_script(item, [0], screen=0, width=100, height=800)

    def test_transaction_marker_is_validated_and_encoded(self):
        script = build_import_script(
            manifest(), [0], screen=0, width=100, height=800, transaction_marker="a" * 32,
        )
        line = next(line for line in script.splitlines() if "var data = JSON.parse(" in line)
        payload = json.loads(json.loads(line.split("JSON.parse(", 1)[1][:-2]))
        self.assertEqual(payload["marker"], "a" * 32)
        for marker in ('";bad()', "A" * 32, "a" * 31, 123):
            with self.subTest(marker=marker), self.assertRaisesRegex(InspectionError, "marker"):
                build_import_script(manifest(), [0], screen=0, width=100, height=800,
                                    transaction_marker=marker)

    def test_silent_verification_preserves_config_containing_placeholder_text(self):
        item = manifest()
        item["widgets"][0]["config"] = {"General": {"text": "REPORT"}}
        script = build_content_verification_script(
            42, 0, item["panel"], [item["widgets"][0]], [10], report=False,
        )
        line = next(line for line in script.splitlines() if "var data = JSON.parse(" in line)
        payload = json.loads(json.loads(line.split("JSON.parse(", 1)[1][:-2]))
        self.assertEqual(payload["widgets"][0]["config"]["General"]["text"], "REPORT")
        self.assertIn("if (false) print", script)


if __name__ == "__main__":
    unittest.main()
