import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from p2s2.inspect import InspectionError, inspect_manifest, read_manifest


def manifest(*hints, location="bottom"):
    return {
        "schema_version": "1.0",
        "panel": {"location": location},
        "widgets": [
            {"order": order, "plugin_id": f"example.widget{order}", "min_width_hint": hint}
            for order, hint in enumerate(hints)
        ],
    }


class InspectTests(unittest.TestCase):
    def write_archive(self, path, content):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", content)

    def test_archive_rejects_duplicate_keys_and_invalid_widgets(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            for content in (
                '{"schema_version":"1.0","schema_version":"1.0"}',
                '{"schema_version":"1.0","panel":{},"widgets":[],"x":NaN}',
                json.dumps(manifest(-1)),
                json.dumps({"schema_version": "1.0", "panel": {}, "widgets": [
                    {"plugin_id": "--help", "order": 0}
                ]}),
            ):
                with self.subTest(content=content):
                    self.write_archive(path, content)
                    with self.assertRaises(InspectionError):
                        read_manifest(path)

    def test_archive_rejects_duplicate_manifest_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", "{}")
                with self.assertWarns(UserWarning):
                    archive.writestr("manifest.json", "{}")
            with self.assertRaisesRegex(InspectionError, "exactly one"):
                read_manifest(path)

    def test_rejects_oversized_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, " " * (1024 * 1024 + 1))
            with self.assertRaisesRegex(InspectionError, "size limit"):
                read_manifest(path)

    @patch("p2s2.inspect.subprocess.run")
    def test_plans_sequentially_and_audits_every_dependency(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 3, "", ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
        result = inspect_manifest(manifest(60, 50, 20), 100, 800)
        self.assertEqual(result["layout"]["planned_widget_orders"], [0])
        self.assertEqual(result["layout"]["omitted_widget_orders"], [1, 2])
        self.assertEqual([dep["status"] for dep in result["dependencies"]],
                         ["installed", "not_found", "installed"])
        self.assertEqual([dep["approval"] for dep in result["dependencies"]],
                         ["required", "required", "required"])
        self.assertEqual(run.call_count, 3)

    @patch("p2s2.inspect.installed_plugins")
    def test_explicit_approval_is_per_plugin_and_covers_omitted_widgets(self, inventory):
        inventory.return_value = {"example.widget0": True, "example.widget1": False}
        report = inspect_manifest(
            manifest(100, 100), 100, 100, approved_plugins={"example.widget1"},
        )
        self.assertEqual(report["layout"]["omitted_widget_orders"], [1])
        self.assertEqual(report["dependencies"], [
            {"plugin_id": "example.widget0", "status": "installed", "approval": "required"},
            {"plugin_id": "example.widget1", "status": "not_found", "approval": "approved"},
        ])
        with self.assertRaisesRegex(InspectionError, "does not match"):
            inspect_manifest(manifest(10), 100, 100, approved_plugins={"unrelated.widget"})
        with self.assertRaisesRegex(InspectionError, "valid plugin"):
            inspect_manifest(manifest(10), 100, 100, approved_plugins={"--help"})

    @patch("p2s2.inspect.installed_plugins", return_value={})
    def test_unknown_width_and_vertical_layout_do_not_guess(self, _inventory):
        unknown = inspect_manifest(manifest(20, None, 10), 100, 100)
        self.assertEqual(unknown["layout"]["planned_widget_orders"], [0])
        self.assertEqual(unknown["layout"]["omitted_widget_orders"], [1, 2])
        vertical = inspect_manifest(manifest(20, location="left"), 100, 100)
        self.assertEqual(vertical["layout"]["planned_widget_orders"], [])
        self.assertIn("install-only", vertical["layout"]["reason"])

    @patch("p2s2.inspect.installed_plugins", return_value={})
    def test_incomplete_applet_order_cannot_be_planned(self, _inventory):
        source = manifest(20)
        source["panel"]["applet_order_complete"] = False
        result = inspect_manifest(source, 100, 100)
        self.assertEqual(result["layout"]["planned_widget_orders"], [])
        self.assertEqual(result["layout"]["omitted_widget_orders"], [0])
        self.assertIn("order is incomplete", result["layout"]["reason"])

    @patch("p2s2.inspect.installed_plugins", return_value={})
    def test_vertical_layout_uses_height_hints_and_preserves_input(self, _inventory):
        source = manifest(1000, 1000, 1000, location="left")
        result = inspect_manifest(source, 100, 100, height_hints={0: 60, 1: 40, 2: 1})
        self.assertEqual(result["layout"]["planned_widget_orders"], [0, 1])
        self.assertEqual(result["layout"]["omitted_widget_orders"], [2])
        self.assertIn("height", result["layout"]["reason"])
        self.assertEqual(result["layout"]["height_hints"][0],
                         {"order": 0, "height": 60, "source": "user"})
        self.assertNotIn("min_height_hint", source["widgets"][0])
        with self.assertRaisesRegex(InspectionError, "unknown widget"):
            inspect_manifest(source, 100, 100, height_hints={3: 10})
        source["widgets"][0]["min_height_hint"] = -1
        with self.assertRaisesRegex(InspectionError, "minimum-height"):
            inspect_manifest(source, 100, 100)

    @patch("p2s2.inspect.installed_plugins", return_value={})
    def test_exact_width_fits_and_invalid_geometry_fails(self, _inventory):
        result = inspect_manifest(manifest(60, 40), 100, 100)
        self.assertEqual(result["layout"]["planned_widget_orders"], [0, 1])
        self.assertEqual(result["layout"]["omitted_widget_orders"], [])
        with self.assertRaisesRegex(InspectionError, "positive"):
            inspect_manifest(manifest(20), 0, 100)

    @patch("p2s2.inspect.installed_plugins", return_value={})
    def test_user_hints_fill_or_override_widths_without_mutating_manifest(self, _inventory):
        source = manifest(None, 80, 10)
        result = inspect_manifest(source, 100, 100, width_hints={0: 60, 1: 40})
        self.assertEqual(result["layout"]["planned_widget_orders"], [0, 1])
        self.assertEqual(result["layout"]["omitted_widget_orders"], [2])
        self.assertEqual(result["layout"]["width_hints"][:2], [
            {"order": 0, "width": 60, "source": "user"},
            {"order": 1, "width": 40, "source": "user"},
        ])
        self.assertIsNone(source["widgets"][0]["min_width_hint"])
        self.assertEqual(source["widgets"][1]["min_width_hint"], 80)
        with self.assertRaisesRegex(InspectionError, "unknown widget"):
            inspect_manifest(source, 100, 100, width_hints={3: 10})
        with self.assertRaisesRegex(InspectionError, "positive"):
            inspect_manifest(source, 100, 100, width_hints={0: 0})

    @patch("p2s2.inspect.subprocess.run")
    def test_dependency_query_error_is_not_treated_as_missing(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "query failed")
        with self.assertRaisesRegex(InspectionError, "query failed"):
            inspect_manifest(manifest(10), 100, 100)

    def test_cli_inspects_archive(self):
        from p2s2.cli import main
        from contextlib import redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(None)))
            output = StringIO()
            with patch("p2s2.inspect.installed_plugins", return_value={"example.widget0": False}):
                with redirect_stdout(output):
                    self.assertEqual(main(["inspect", str(path), "--target-width", "800",
                                           "--target-height", "600"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["dependencies"][0]["status"], "not_found")
            self.assertEqual(report["layout"]["omitted_widget_orders"], [0])

    def test_cli_accepts_width_hints_and_rejects_duplicate_orders(self):
        from p2s2.cli import main
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(None, None)))
            output = StringIO()
            with patch("p2s2.inspect.installed_plugins", return_value={}):
                with redirect_stdout(output):
                    self.assertEqual(main(["inspect", str(path), "--target-width", "100",
                                           "--target-height", "100", "--widget-width", "0=60",
                                           "--widget-width", "1=40"]), 0)
                self.assertEqual(json.loads(output.getvalue())["layout"]["planned_widget_orders"],
                                 [0, 1])
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(main(["inspect", str(path), "--target-width", "100",
                                           "--target-height", "100", "--widget-width", "0=60",
                                           "--widget-width", "0=20"]), 1)
                self.assertIn("duplicate widget width", errors.getvalue())

    def test_cli_approval_is_explicit_and_duplicate_is_rejected(self):
        from p2s2.cli import main
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(10)))
            args = ["inspect", str(path), "--target-width", "100", "--target-height", "100",
                    "--approve-widget", "example.widget0"]
            output = StringIO()
            with patch("p2s2.inspect.installed_plugins",
                       return_value={"example.widget0": True}):
                with redirect_stdout(output):
                    self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.getvalue())["dependencies"][0]["approval"],
                                 "approved")
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(main(args + ["--approve-widget", "example.widget0"]), 1)
                self.assertIn("duplicate widget approval", errors.getvalue())

    def test_cli_checks_import_plan_without_changing_plasma(self):
        from p2s2.cli import main
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            source = manifest(10)
            self.write_archive(path, json.dumps(source))
            args = ["inspect", str(path), "--target-width", "100", "--target-height", "100",
                    "--check-import", "--screen", "0", "--approve-widget", "example.widget0"]
            with patch("p2s2.inspect.installed_plugins",
                       return_value={"example.widget0": True}), \
                 patch("p2s2.vm_import._evaluate") as evaluate:
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(args), 0)
                result = json.loads(output.getvalue())["import_validation"]
                self.assertEqual(result["result"], "plan_validated")
                self.assertIn("No import is authorized", result["warning"])
                evaluate.assert_not_called()
                source["panel"]["length_mode"] = "custom"
                self.write_archive(path, json.dumps(source))
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(main(args), 1)
                self.assertIn("custom panel length", errors.getvalue())

    def test_cli_import_check_requires_approval_and_screen(self):
        from p2s2.cli import main
        from contextlib import redirect_stderr
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(10)))
            args = ["inspect", str(path), "--target-width", "100", "--target-height", "100"]
            with patch("p2s2.inspect.installed_plugins",
                       return_value={"example.widget0": True}):
                for extra, message in (
                    (["--check-import"], "requires --screen"),
                    (["--screen", "0"], "requires --check-import"),
                    (["--check-import", "--screen", "0"], "approval is required"),
                    (["--live-screen-check"], "requires --check-import"),
                ):
                    with self.subTest(extra=extra), redirect_stderr(StringIO()) as errors:
                        self.assertEqual(main(args + extra), 1)
                    self.assertIn(message, errors.getvalue())

    def test_cli_live_screen_check_uses_only_planned_widgets(self):
        from p2s2.cli import main
        from contextlib import redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(10, 200)))
            args = ["inspect", str(path), "--target-width", "100", "--target-height", "100",
                    "--check-import", "--screen", "0", "--live-screen-check",
                    "--approve-widget", "example.widget0", "--approve-widget", "example.widget1"]
            with patch("p2s2.inspect.installed_plugins", return_value={
                "example.widget0": True, "example.widget1": True,
            }), patch("p2s2.cli.inspect_live_screen", return_value={"screen": 0}) as live:
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.getvalue())["live_screen_check"]["screen"], 0)
                self.assertEqual(live.call_args.args[-1], {"example.widget0"})

    def test_cli_accepts_vertical_height_hints(self):
        from p2s2.cli import main
        from contextlib import redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "panel.zip"
            self.write_archive(path, json.dumps(manifest(None, location="left")))
            output = StringIO()
            with patch("p2s2.inspect.installed_plugins", return_value={}):
                with redirect_stdout(output):
                    self.assertEqual(main(["inspect", str(path), "--target-width", "40",
                                           "--target-height", "100", "--widget-height", "0=60"]),
                                     0)
            self.assertEqual(json.loads(output.getvalue())["layout"]["planned_widget_orders"],
                             [0])


if __name__ == "__main__":
    unittest.main()
