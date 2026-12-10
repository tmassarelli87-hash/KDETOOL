from pathlib import Path
import tempfile
import unittest
import zipfile
import json

from p2s2.config import Config, ConfigFormatError
from p2s2.exporter import ExportError, export_panel


ROOT = Path(__file__).parent
FIXTURE = ROOT / "fixtures" / "appletsrc"


class ExporterTests(unittest.TestCase):
    def test_exports_panel_in_declared_order_and_detects_paths(self):
        manifest, warnings = export_panel(
            FIXTURE,
            "10",
            display_width=1920,
            display_height=1080,
            display_scale=1.25,
        )

        self.assertEqual([widget["plugin_id"] for widget in manifest["widgets"]], [
            "org.kde.plasma.kickoff",
            "org.example.command",
        ])
        self.assertEqual(manifest["panel"]["location"], "bottom")
        self.assertEqual(manifest["panel"]["alignment"], "center")
        self.assertEqual(manifest["panel"]["length_mode"], "fit_content")
        self.assertEqual(manifest["widgets"][0]["source"], "unknown")
        self.assertIsNone(manifest["widgets"][0]["min_width_hint"])
        self.assertEqual(manifest["widgets"][1]["config"]["General"]["scriptPath"],
                         "/home/alice/bin/status.sh")
        self.assertEqual(manifest["source_display"]["scale"], 1.25)
        self.assertEqual(len(warnings), 3)
        self.assertTrue(any("review and bundle assets manually" in warning for warning in warnings))
        self.assertEqual(
            sum("source and minimum-width hint are unknown" in warning for warning in warnings),
            2,
        )

    def test_unknown_containment_is_not_exported_as_panel(self):
        with self.assertRaises(ExportError):
            export_panel(FIXTURE, "11")

    def test_preserves_nested_configuration_regardless_of_group_order(self):
        config = """[Containments][10]
plugin=org.kde.panel
[Containments][10][General]
AppletOrder=5;5;7;
[Containments][10][Applets][5]
plugin=example
[Containments][10][Applets][5][Configuration][General][Nested]
value=child
[Containments][10][Applets][5][Configuration]
root=value
[Containments][10][Applets][5][Configuration][General]
name=parent
[Containments][10][Applets][7]
plugin=other
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "appletsrc"
            path.write_text(config, encoding="utf-8")
            manifest, _ = export_panel(path, "10")

        self.assertEqual([w["order"] for w in manifest["widgets"]], [0, 1])
        self.assertEqual(manifest["widgets"][0]["config"], {
            "root": "value", "General": {"name": "parent", "Nested": {"value": "child"}}
        })

    def test_rejects_configuration_key_group_collision(self):
        config = """[Containments][10]
plugin=org.kde.panel
[Containments][10][Applets][5]
plugin=example
[Containments][10][Applets][5][Configuration]
General=value
[Containments][10][Applets][5][Configuration][General]
name=other
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "appletsrc"
            path.write_text(config, encoding="utf-8")
            with self.assertRaisesRegex(ExportError, "conflicts with group"):
                export_panel(path, "10")

    def test_rejects_malformed_config_instead_of_silently_skipping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "broken"
            path.write_text("not a group or key=value\n", encoding="utf-8")
            with self.assertRaises(ConfigFormatError):
                Config.load(path)

    def test_cli_writes_manifest_archive(self):
        from p2s2.cli import main

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "panel.plasmapanel"
            result = main([
                "export", str(FIXTURE), "--containment", "10",
                "--output", str(output),
            ])
            self.assertEqual(result, 0)
            with zipfile.ZipFile(output) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["widgets"][0]["plugin_id"], "org.kde.plasma.kickoff")


if __name__ == "__main__":
    unittest.main()
