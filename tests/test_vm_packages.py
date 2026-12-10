import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from p2s2.inspect import InspectionError
from p2s2.vm_packages import (
    activate_vm_packages, install_vm_packages, load_vm_package_installation, rollback_vm_packages,
)


PLUGIN = "example.p2s2test"


class VMPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.package = self.root / "widget.plasmoid"

    def create_package(self, extra=None):
        metadata = {
            "KPackageStructure": "Plasma/Applet",
            "KPlugin": {"Id": PLUGIN, "Name": "P2S2 test widget", "Version": "1.0"},
            "X-Plasma-API-Minimum-Version": "6.0",
        }
        with zipfile.ZipFile(self.package, "w") as archive:
            archive.writestr("metadata.json", json.dumps(metadata))
            archive.writestr("contents/ui/main.qml", "import QtQuick\nItem {}\n")
            if extra is not None:
                archive.writestr(extra, "unsafe")
        return hashlib.sha256(self.package.read_bytes()).hexdigest()

    def test_requires_exact_digest_approval_before_creating_package_root(self):
        digest = self.create_package()
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run") as run:
            for approved in ({}, {PLUGIN: "0" * 64}, {PLUGIN: "wrong"}):
                with self.subTest(approved=approved), self.assertRaises(InspectionError):
                    install_vm_packages({PLUGIN: self.package}, approved)
            run.assert_not_called()
        self.assertFalse((self.data / "p2s2-package-sandbox").exists())
        self.assertNotEqual(digest, "0" * 64)

    def test_rejects_archive_traversal_before_install(self):
        digest = self.create_package("../outside")
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run") as run:
            with self.assertRaisesRegex(InspectionError, "unsafe path"):
                install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            run.assert_not_called()
        self.assertFalse((self.root / "outside").exists())

    def test_rejects_symlink_entries_before_install(self):
        self.create_package()
        with zipfile.ZipFile(self.package, "a") as archive:
            entry = zipfile.ZipInfo("contents/link")
            entry.create_system = 3
            entry.external_attr = (0o120777 << 16)
            archive.writestr(entry, "../../outside")
        digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run") as run:
            with self.assertRaisesRegex(InspectionError, "non-regular"):
                install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            run.assert_not_called()

    def test_installer_failure_publishes_no_package_root(self):
        digest = self.create_package()
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 1, "", "install failed")):
            with self.assertRaisesRegex(InspectionError, "nothing published"):
                install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        self.assertFalse((self.data / "p2s2-package-sandbox").exists())

    def test_later_installer_failure_does_not_publish_earlier_package(self):
        digest = self.create_package()
        other = self.root / "other.plasmoid"
        with zipfile.ZipFile(other, "w") as archive:
            archive.writestr("metadata.json", json.dumps({
                "KPackageStructure": "Plasma/Applet",
                "KPlugin": {"Id": "example.second", "Name": "Second"},
            }))
            archive.writestr("contents/ui/main.qml", "import QtQuick\nItem {}\n")
        other_digest = hashlib.sha256(other.read_bytes()).hexdigest()

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            if not (root / PLUGIN).exists():
                (root / PLUGIN).mkdir()
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "", "second package failed")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            with self.assertRaisesRegex(InspectionError, "second package failed"):
                install_vm_packages({PLUGIN: self.package, "example.second": other},
                                    {PLUGIN: digest, "example.second": other_digest})
        self.assertFalse((self.data / "p2s2-package-sandbox").exists())

    def test_existing_package_root_is_never_replaced(self):
        digest = self.create_package()
        existing = self.data / "p2s2-package-sandbox"
        existing.mkdir()
        (existing / "keep").write_text("unchanged")

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            with self.assertRaises(InspectionError):
                install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        self.assertEqual((existing / "keep").read_text(), "unchanged")
        self.assertEqual([path.name for path in existing.iterdir()], ["keep"])

    def test_interrupted_install_does_not_publish_package_root(self):
        digest = self.create_package()
        script = """
import os, sys
from pathlib import Path
import p2s2.vm_packages as installer
installer._require_vm = lambda: None
def interrupted(command, **kwargs):
    root = Path(command[command.index("-p") + 1])
    (root / sys.argv[3]).mkdir()
    os._exit(91)
installer.subprocess.run = interrupted
installer.install_vm_packages({sys.argv[3]: Path(sys.argv[1])}, {sys.argv[3]: sys.argv[2]})
"""
        env = os.environ.copy()
        env["XDG_DATA_HOME"] = str(self.data)
        process = subprocess.run(
            [sys.executable, "-c", script, str(self.package), digest, PLUGIN],
            env=env, timeout=10, check=False,
        )
        self.assertEqual(process.returncode, 91)
        self.assertFalse((self.data / "p2s2-package-sandbox").exists())

    def test_reports_when_publish_succeeds_but_directory_sync_fails(self):
        from p2s2 import vm_packages

        digest = self.create_package()
        sync_directory = vm_packages._sync_directory

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        def failing_sync(path):
            if path == self.data:
                raise OSError("sync failed")
            sync_directory(path)

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install), \
             patch("p2s2.vm_packages._sync_directory", side_effect=failing_sync):
            with self.assertRaisesRegex(InspectionError, "was published.*durability"):
                install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        self.assertTrue((self.data / "p2s2-package-sandbox" / PLUGIN).is_dir())

    def test_rollback_quarantines_only_the_installation_and_is_retryable(self):
        digest = self.create_package()
        unrelated = self.data / "unrelated"
        unrelated.write_text("keep")

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            (root / PLUGIN / "widget").write_text("installed")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            self.assertEqual(load_vm_package_installation({PLUGIN: digest}), installation)
            with self.assertRaisesRegex(InspectionError, "approved receipt"):
                load_vm_package_installation({PLUGIN: "0" * 64})
            (installation.root / PLUGIN / "user-change").write_text("preserved")
            with patch("p2s2.vm_packages._sync_directory", side_effect=OSError("sync failed")):
                with self.assertRaisesRegex(InspectionError, "was moved.*durability"):
                    rollback_vm_packages(installation)
            quarantine = rollback_vm_packages(installation)
            reloaded = load_vm_package_installation(
                {PLUGIN: digest}, installation_id=installation.installation_id,
            )
            self.assertEqual(reloaded, installation)
            installation.root.mkdir()
            (installation.root / "replacement").write_text("not ours")
            self.assertEqual(rollback_vm_packages(installation), quarantine)
        self.assertEqual((installation.root / "replacement").read_text(), "not ours")
        self.assertEqual((quarantine / PLUGIN / "user-change").read_text(), "preserved")
        self.assertEqual(unrelated.read_text(), "keep")

    def test_rollback_refuses_changed_installation_marker(self):
        digest = self.create_package()

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            (installation.root / ".p2s2-installation.json").write_text("{}")
            with self.assertRaisesRegex(InspectionError, "installation marker"):
                rollback_vm_packages(installation)
        self.assertTrue(installation.root.is_dir())

    def test_interrupted_rollback_can_reconstruct_receipt(self):
        digest = self.create_package()

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        script = """
import os, sys
import p2s2.vm_packages as packages
packages._require_vm = lambda: None
original = packages._publish_without_replacing
def interrupted(source, dest):
    original(source, dest)
    if source.name == "p2s2-package-sandbox":
        os._exit(91)
packages._publish_without_replacing = interrupted
receipt = packages.load_vm_package_installation({sys.argv[1]: sys.argv[2]})
packages.rollback_vm_packages(receipt)
"""
        env = os.environ.copy()
        env["XDG_DATA_HOME"] = str(self.data)
        child = subprocess.run(
            [sys.executable, "-c", script, PLUGIN, digest],
            env=env, timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}):
            receipt = load_vm_package_installation(
                {PLUGIN: digest}, installation_id=installation.installation_id,
            )
            quarantine = rollback_vm_packages(receipt)
        self.assertFalse(installation.root.exists())
        self.assertTrue((quarantine / PLUGIN).is_dir())

    def test_activation_and_rollback_require_stopped_vm_plasma(self):
        digest = self.create_package()

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install), \
             patch("p2s2.vm_packages._bus_call", return_value="true") as bus:
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            with self.assertRaisesRegex(InspectionError, "must be stopped"):
                activate_vm_packages(installation)
            self.assertTrue(installation.root.exists())
            bus.return_value = "false"
            active = activate_vm_packages(installation)
            self.assertEqual(active.root, self.data / "plasma" / "plasmoids")
            self.assertEqual(load_vm_package_installation({PLUGIN: digest}, active=True), active)
            bus.return_value = "true"
            with self.assertRaisesRegex(InspectionError, "must be stopped"):
                rollback_vm_packages(active)
            self.assertTrue(active.root.exists())
            bus.return_value = "false"
            quarantine = rollback_vm_packages(active)
            self.assertEqual(
                load_vm_package_installation(
                    {PLUGIN: digest}, active=True, installation_id=active.installation_id,
                ), active,
            )
        self.assertFalse(active.root.exists())
        self.assertTrue((quarantine / PLUGIN).is_dir())

    def test_activation_never_replaces_existing_plasmoids(self):
        digest = self.create_package()
        existing = self.data / "plasma" / "plasmoids"
        existing.mkdir(parents=True, mode=0o700)
        existing.parent.chmod(0o700)
        (existing / "keep").write_text("unchanged")

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install), \
             patch("p2s2.vm_packages._bus_call", return_value="false"):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
            with self.assertRaises(InspectionError):
                activate_vm_packages(installation)
        self.assertEqual((existing / "keep").read_text(), "unchanged")
        self.assertTrue((installation.root / PLUGIN).is_dir())

    def test_activation_interruption_can_be_recovered_from_active_root(self):
        digest = self.create_package()

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        script = """
import os, sys
import p2s2.vm_packages as packages
packages._require_vm = lambda: None
packages._bus_call = lambda *args: "false"
original = packages._publish_without_replacing
def interrupted(source, dest):
    original(source, dest)
    if source.name == "p2s2-package-sandbox":
        os._exit(91)
packages._publish_without_replacing = interrupted
receipt = packages.load_vm_package_installation({sys.argv[1]: sys.argv[2]})
packages.activate_vm_packages(receipt)
"""
        env = os.environ.copy()
        env["XDG_DATA_HOME"] = str(self.data)
        child = subprocess.run(
            [sys.executable, "-c", script, PLUGIN, digest],
            env=env, timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages._bus_call", return_value="false"):
            active = load_vm_package_installation({PLUGIN: digest}, active=True)
            self.assertEqual(active.installation_id, installation.installation_id)
            quarantine = rollback_vm_packages(active)
        self.assertFalse(active.root.exists())
        self.assertTrue((quarantine / PLUGIN).is_dir())

    def test_active_rollback_refuses_symlinked_package_parent(self):
        digest = self.create_package()
        outside = self.root / "outside"
        (outside / "plasmoids").mkdir(parents=True)
        (outside / "plasmoids" / "keep").write_text("unchanged")

        def fake_install(command, **_kwargs):
            root = Path(command[command.index("-p") + 1])
            (root / PLUGIN).mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("p2s2.vm_packages._require_vm"), \
             patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}), \
             patch("p2s2.vm_packages.subprocess.run", side_effect=fake_install), \
             patch("p2s2.vm_packages._bus_call", return_value="false"):
            active = activate_vm_packages(install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest}))
            original_parent = self.data / "plasma-original"
            active.root.parent.rename(original_parent)
            (self.data / "plasma").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(InspectionError):
                rollback_vm_packages(active)
        self.assertEqual((outside / "plasmoids" / "keep").read_text(), "unchanged")
        self.assertTrue((original_parent / "plasmoids" / PLUGIN).is_dir())

    @unittest.skipUnless(os.environ.get("P2S2_RUN_PLASMA_VM_TEST") == "1",
                         "requires explicit disposable VM opt-in")
    def test_installs_into_dedicated_non_searchable_vm_root(self):
        digest = self.create_package()
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}):
            installation = install_vm_packages({PLUGIN: self.package}, {PLUGIN: digest})
        root = installation.root
        self.assertEqual(root, self.data / "p2s2-package-sandbox")
        self.assertTrue((root / PLUGIN / "metadata.json").is_file())
        self.assertFalse((self.data / "plasma" / "plasmoids" / PLUGIN).exists())
        query = subprocess.run(
            ["kpackagetool6", "-t", "Plasma/Applet", "-p", str(root),
             "-s", str(root / PLUGIN)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(query.returncode, 0, query.stdout + query.stderr)
        listing = subprocess.run(
            ["kpackagetool6", "-t", "Plasma/Applet", "-p", str(root), "-l"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(listing.returncode, 0, listing.stdout + listing.stderr)
        self.assertIn(PLUGIN, listing.stdout.splitlines())
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}):
            quarantine = rollback_vm_packages(installation)
        self.assertFalse(root.exists())
        self.assertTrue((quarantine / PLUGIN / "metadata.json").is_file())


if __name__ == "__main__":
    unittest.main()
