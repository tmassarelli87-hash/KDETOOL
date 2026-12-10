import contextlib
import hashlib
import io
import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from p2s2.inspect import InspectionError
from p2s2.package_audit import inspect_widget_package


PLUGIN = "example.widget"


def metadata(plugin=PLUGIN):
    return json.dumps({
        "KPackageStructure": "Plasma/Applet",
        "KPlugin": {"Id": plugin, "Name": "Example", "Version": "1"},
    })


class PackageAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / "example.plasmoid"

    def write_package(self, entries):
        with zipfile.ZipFile(self.package, "w") as archive:
            for name, value in entries:
                archive.writestr(name, value)

    def test_reads_matching_package_metadata_and_digest(self):
        for name in ("metadata.json", "example/metadata.json"):
            with self.subTest(name=name):
                self.write_package([(name, metadata()), ("contents/ui/main.qml", "untrusted code")])
                report = inspect_widget_package(self.package, PLUGIN)
                self.assertEqual(report["metadata"]["name"], "Example")
                self.assertEqual(report["sha256"], hashlib.sha256(self.package.read_bytes()).hexdigest())
                self.assertIn("do not establish trust", report["warning"])

    def test_rejects_mismatched_malformed_and_ambiguous_metadata(self):
        for entries in (
            [("metadata.json", metadata("other.widget"))],
            [("metadata.json", '{"KPackageStructure":"Plasma/Applet","KPlugin":'
                               '{"Id":"example.widget","Id":"example.widget"}}')],
            [("metadata.json", json.dumps({"KPlugin": {"Id": PLUGIN}}))],
            [("metadata.json", metadata()), ("other/metadata.json", metadata())],
            [("../metadata.json", metadata())],
            [("metadata.json", " " * (1024 * 1024 + 1))],
        ):
            with self.subTest(entries=entries[0][0]), self.assertRaises(InspectionError):
                self.write_package(entries)
                inspect_widget_package(self.package, PLUGIN)

    def test_rejects_symlink_and_changed_package(self):
        self.write_package([("metadata.json", metadata())])
        link = self.root / "link.plasmoid"
        link.symlink_to(self.package)
        with self.assertRaises(InspectionError):
            inspect_widget_package(link, PLUGIN)
        with patch("p2s2.package_audit._identity", side_effect=[(1, 2), (3, 4)]):
            with self.assertRaisesRegex(InspectionError, "changed"):
                inspect_widget_package(self.package, PLUGIN)

    def test_rejects_unsafe_archive_entries_and_path_conflicts(self):
        symlink = zipfile.ZipInfo("contents/link")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entries, error in (
            ([("../escape", "content")], "unsafe path"),
            ([("/absolute", "content")], "unsafe path"),
            ([("contents\\escape", "content")], "unsafe path"),
            ([("contents//", "")], "unsafe path"),
            ([("contents/./main.qml", "")], "unsafe path"),
            ([(symlink, "target")], "non-regular entry"),
            ([("contents", "file"), ("contents/main.qml", "content")], "conflicting paths"),
        ):
            with self.subTest(error=error, entries=entries):
                self.write_package([("metadata.json", metadata()), *entries])
                with self.assertRaisesRegex(InspectionError, error):
                    inspect_widget_package(self.package, PLUGIN)

    def test_rejects_archives_exceeding_entry_and_uncompressed_limits(self):
        self.write_package([("metadata.json", metadata()), ("contents/main.qml", "1234")])
        for setting, limit, error in (
            ("_MAX_ENTRIES", 1, "too many entries"),
            ("_MAX_UNPACKED", len(metadata().encode()) + 3, "expands beyond"),
        ):
            with self.subTest(setting=setting), patch("p2s2.package_audit." + setting, limit):
                with self.assertRaisesRegex(InspectionError, error):
                    inspect_widget_package(self.package, PLUGIN)

    def test_cli_shows_package_without_installing(self):
        from p2s2.cli import main

        self.write_package([("metadata.json", metadata())])
        panel = self.root / "panel.zip"
        panel_manifest = {
            "schema_version": "1.0", "panel": {"location": "bottom"},
            "widgets": [{"order": 0, "plugin_id": PLUGIN, "min_width_hint": 50}],
        }
        with zipfile.ZipFile(panel, "w") as archive:
            archive.writestr("manifest.json", json.dumps(panel_manifest))
        output = io.StringIO()
        with patch("p2s2.inspect.installed_plugins", return_value={PLUGIN: False}):
            with contextlib.redirect_stdout(output):
                status = main(["inspect", str(panel), "--target-width", "100",
                               "--target-height", "100", "--widget-package",
                               f"{PLUGIN}={self.package}"])
        self.assertEqual(status, 0)
        dependency = json.loads(output.getvalue())["dependencies"][0]
        self.assertEqual(dependency["local_package"]["plugin_id"], PLUGIN)
        self.assertEqual(dependency["approval"], "required")
        self.assertEqual(dependency["status"], "not_found")


if __name__ == "__main__":
    unittest.main()
