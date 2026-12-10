import json
import importlib.util
import hashlib
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from p2s2.inspect import InspectionError


FIXTURE = Path(__file__).parent / "fixtures" / "appletsrc"


@unittest.skipUnless(importlib.util.find_spec("tkinter"), "requires tkinter")
class GUIInputTests(unittest.TestCase):
    def test_hints_validate_orders_and_sizes(self):
        from p2s2.gui import _hints

        self.assertEqual(_hints("0=50, 2=80"), {0: 50, 2: 80})
        for value in ("0=5,0=6", "0=0", "-1=5", "wrong"):
            with self.subTest(value=value), self.assertRaises(InspectionError):
                _hints(value)

    def test_cli_launches_gui(self):
        from p2s2.cli import main

        with patch("p2s2.gui.launch", return_value=0) as launch:
            self.assertEqual(main(["gui"]), 0)
        launch.assert_called_once()

    def test_local_package_mapping_rejects_duplicates_and_preserves_equals(self):
        from p2s2.gui import _package_paths

        self.assertEqual(_package_paths("example.widget=/tmp/a=b.plasmoid"),
                         {"example.widget": Path("/tmp/a=b.plasmoid")})
        for value in ("invalid", "x=a\nx=b", "x="):
            with self.subTest(value=value), self.assertRaises(InspectionError):
                _package_paths(value)


@unittest.skipUnless(
    os.environ.get("P2S2_RUN_GUI_TEST") == "1" and importlib.util.find_spec("tkinter"),
    "requires tkinter and a display",
)
class PanelWindowTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from p2s2.gui import PanelWindow

        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.window = PanelWindow(self.root)

    def wait_for_job(self):
        deadline = time.monotonic() + 10
        while self.window.status.get() == "Working..." and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertNotEqual(self.window.status.get(), "Working...")

    def test_export_and_inspect_remain_non_destructive(self):
        output = Path(self.temp.name) / "panel.plasmapanel"
        self.window.config_path.set(str(FIXTURE))
        self.window.shell_config.set("")
        self.window.helper.set("")
        self.window.find_button.invoke()
        self.wait_for_job()
        self.assertIn("Panel containment IDs: 10", self.window.results.get("1.0", "end"))
        self.window.containment.set("10")
        self.window.output.set(str(output))
        self.window.export_button.invoke()
        self.wait_for_job()
        self.assertEqual(self.window.status.get(), "Completed.")
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(json.loads(archive.read("manifest.json"))["panel"]["location"], "bottom")
        original = output.read_bytes()
        self.window.export_button.invoke()
        self.wait_for_job()
        self.assertIn("Error", self.window.status.get())
        self.assertEqual(output.read_bytes(), original)
        self.window.archive.set(str(output))
        self.window.width.set("100")
        self.window.height.set("100")
        self.window.width_hints.set("0=60,1=40")
        with patch("p2s2.inspect.installed_plugins", return_value={
            "org.kde.plasma.kickoff": True, "org.example.command": False,
        }):
            self.window.inspect_button.invoke()
            self.wait_for_job()
        self.assertEqual(self.window.status.get(), "Completed.")
        report = json.loads(self.window.results.get("1.0", "end"))
        self.assertEqual(report["layout"]["planned_widget_orders"], [0, 1])
        self.assertEqual(output.read_bytes(), original)

    def test_invalid_input_is_shown_without_starting_work(self):
        self.window.archive.set("/unused")
        self.window.width.set("bad")
        self.window.height.set("100")
        self.window.inspect_button.invoke()
        self.assertNotEqual(self.window.status.get(), "Working...")
        self.assertIn("positive integers", self.window.status.get())

    def test_local_package_audit_is_read_only_and_requires_matching_id(self):
        from p2s2.exporter import export_archive

        panel = Path(self.temp.name) / "panel.plasmapanel"
        export_archive(FIXTURE, "10", panel)
        package = Path(self.temp.name) / "example=widget.plasmoid"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("metadata.json", json.dumps({
                "KPackageStructure": "Plasma/Applet",
                "KPlugin": {"Id": "org.example.command", "Name": "Example"},
            }))
            archive.writestr("contents/ui/main.qml", "import QtQuick\nItem {}\n")
        original = package.read_bytes()
        self.window.archive.set(str(panel))
        self.window.width.set("100")
        self.window.height.set("100")
        self.window.packages.insert("1.0", f"org.example.command={package}")
        with patch("p2s2.inspect.installed_plugins", return_value={
            "org.kde.plasma.kickoff": True, "org.example.command": False,
        }):
            self.window.inspect_button.invoke()
            self.wait_for_job()
            self.assertEqual(self.window.status.get(), "Completed.")
            report = json.loads(self.window.results.get("1.0", "end"))
            dependency = next(item for item in report["dependencies"]
                              if item["plugin_id"] == "org.example.command")
            self.assertEqual(dependency["local_package"]["sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(dependency["approval"], "required")
            self.window.packages.delete("1.0", "end")
            self.window.packages.insert("1.0", f"unknown.widget={package}")
            self.window.inspect_button.invoke()
            self.wait_for_job()
        self.assertIn("Error", self.window.status.get())
        self.assertIn("does not match an archive widget", self.window.results.get("1.0", "end"))
        self.assertEqual(package.read_bytes(), original)

    def test_unexpected_worker_failure_is_visible(self):
        def fail():
            raise RuntimeError("unexpected failure")

        with patch("threading.excepthook") as log:
            self.window._start(fail)
            self.wait_for_job()
            log.assert_called_once()
        self.assertIn("terminated unexpectedly", self.window.results.get("1.0", "end"))
        self.assertEqual(str(self.window.inspect_button["state"]), "normal")


if __name__ == "__main__":
    unittest.main()
