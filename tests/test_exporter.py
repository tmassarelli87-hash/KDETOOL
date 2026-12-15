from pathlib import Path
import tempfile
import unittest
import zipfile
import json
from unittest.mock import patch

from p2s2.config import Config, ConfigFormatError
from p2s2.exporter import ExportError, export_archive, export_panel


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
            plasma_shell_config=ROOT / "fixtures" / "plasmashellrc",
        )

        self.assertEqual([widget["plugin_id"] for widget in manifest["widgets"]], [
            "org.kde.plasma.kickoff",
            "org.example.command",
        ])
        self.assertEqual(manifest["panel"]["location"], "bottom")
        self.assertTrue(manifest["panel"]["applet_order_complete"])
        self.assertEqual(manifest["panel"]["alignment"], "center")
        self.assertEqual(manifest["panel"]["length_mode"], "fit_content")
        self.assertEqual(manifest["panel"]["thickness"], 44)
        self.assertTrue(manifest["panel"]["floating"])
        self.assertEqual(manifest["panel"]["min_length"], 480)
        self.assertEqual(manifest["panel"]["max_length"], 520)
        self.assertEqual(manifest["panel"]["offset"], 12)
        self.assertEqual(manifest["widgets"][0]["source"], "unknown")
        self.assertIsNone(manifest["widgets"][0]["min_width_hint"])
        self.assertEqual(manifest["widgets"][1]["config"]["General"]["scriptPath"],
                         "/home/alice/bin/status.sh")
        self.assertEqual(manifest["source_display"]["scale"], 1.25)
        self.assertEqual(manifest["source_display"]["last_screen"], 1)
        self.assertTrue(any("Prototype parser" in warning for warning in warnings))
        self.assertTrue(any("review and bundle assets manually" in warning for warning in warnings))
        self.assertEqual(
            sum("source and minimum size hints are unknown" in warning for warning in warnings),
            2,
        )

    def test_unknown_containment_is_not_exported_as_panel(self):
        with self.assertRaises(ExportError):
            export_panel(FIXTURE, "11")

    def test_missing_panel_view_does_not_invent_floating_or_length(self):
        manifest, warnings = export_panel(FIXTURE, "10")
        self.assertIsNone(manifest["panel"]["floating"])
        self.assertEqual(manifest["panel"]["length_mode"], "unknown")
        self.assertTrue(any("provide plasmashellrc" in warning for warning in warnings))

    def test_fill_length_mode_uses_plasma_enum(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plasmashellrc"
            path.write_text("[PlasmaViews][Panel 10]\npanelLengthMode=0\nfloating=0\n",
                            encoding="utf-8")
            manifest, _ = export_panel(FIXTURE, "10", plasma_shell_config=path)
        self.assertEqual(manifest["panel"]["length_mode"], "fill")
        self.assertFalse(manifest["panel"]["floating"])

    def test_custom_length_requires_exported_bounds(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plasmashellrc"
            path.write_text(
                "[PlasmaViews][Panel 10]\npanelLengthMode=2\n"
                "[PlasmaViews][Panel 10][Defaults]\nminLength=400\nmaxLength=500\noffset=-20\n",
                encoding="utf-8",
            )
            manifest, warnings = export_panel(FIXTURE, "10", plasma_shell_config=path)
        self.assertEqual(manifest["panel"]["length_mode"], "custom")
        self.assertEqual(manifest["panel"]["min_length"], 400)
        self.assertEqual(manifest["panel"]["max_length"], 500)
        self.assertEqual(manifest["panel"]["offset"], -20)
        self.assertNotIn("custom length bounds", " ".join(warnings))

    def test_incomplete_view_reports_unavailable_properties(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "plasmashellrc"
            path.write_text("[PlasmaViews][Panel 10][Defaults]\nthickness=-1\n",
                            encoding="utf-8")
            manifest, warnings = export_panel(FIXTURE, "10", plasma_shell_config=path)
        self.assertIsNone(manifest["panel"]["thickness"])
        self.assertTrue(any("thickness" in warning and "unsupported" in warning
                            for warning in warnings))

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
            manifest, warnings = export_panel(path, "10")

        self.assertEqual([w["order"] for w in manifest["widgets"]], [0, 1])
        self.assertTrue(any("duplicate or unknown" in warning for warning in warnings))
        self.assertEqual(manifest["widgets"][0]["config"], {
            "root": "value", "General": {"name": "parent", "Nested": {"value": "child"}}
        })

    def test_warns_when_applet_order_is_missing_or_incomplete(self):
        config = """[Containments][10]
plugin=org.kde.panel
lastScreen=-1
[Containments][10][General]
AppletOrder=5;99;
[Containments][10][Applets][5]
plugin=example
[Containments][10][Applets][7]
plugin=other
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "appletsrc"
            path.write_text(config, encoding="utf-8")
            manifest, warnings = export_panel(path, "10")
        self.assertNotIn("last_screen", manifest["source_display"])
        self.assertFalse(manifest["panel"]["applet_order_complete"])
        self.assertTrue(any("order of these applets is unknown: 7" in warning
                            for warning in warnings))
        self.assertTrue(any("duplicate or unknown" in warning for warning in warnings))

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

    def test_archive_failure_does_not_publish_or_overwrite(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "panel.plasmapanel"
            with patch("p2s2.exporter.zipfile.ZipFile.writestr", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    export_archive(FIXTURE, "10", output)
            self.assertEqual(list(output.parent.iterdir()), [])
            output.write_text("existing")
            with self.assertRaises(FileExistsError):
                export_archive(FIXTURE, "10", output)
            self.assertEqual(output.read_text(), "existing")
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_reports_export_published_if_directory_sync_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "panel.plasmapanel"
            with patch("p2s2.exporter._sync_directory", side_effect=OSError("sync failed")):
                with self.assertRaisesRegex(ExportError, "published.*durability"):
                    export_archive(FIXTURE, "10", output)
            with zipfile.ZipFile(output) as archive:
                self.assertIn("manifest.json", archive.namelist())
            self.assertEqual(list(output.parent.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
