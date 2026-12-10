import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from p2s2.inspect import InspectionError
from p2s2.vm_import import start_vm_import
from p2s2.vm_panel_recovery import remove_vm_marked_panel
from p2s2.vm_panel_watchdog import _read_receipt, main as panel_watchdog_main, start_vm_panel_watchdog
from p2s2.snapshot import SnapshotError


def manifest():
    return {
        "schema_version": "1.0", "panel": {"location": "bottom"},
        "widgets": [
            {"order": 0, "plugin_id": "example.first", "min_width_hint": 50},
            {"order": 1, "plugin_id": "example.second", "min_width_hint": 80},
        ],
    }


class VMImportTests(unittest.TestCase):
    def test_panel_watchdog_persists_private_receipt_and_reports_start_failure(self):
        expected = {
            "panel_id": 5, "screen": 0, "panel": {"location": "bottom"},
            "widgets": [], "widget_ids": [], "timeout": 30,
        }
        with tempfile.TemporaryDirectory() as temp, \
             patch("p2s2.vm_panel_watchdog._require_vm"), \
             patch("p2s2.vm_panel_watchdog._start_watchdog", return_value=Mock()) as start:
            root = Path(temp)
            guard, receipt_id = start_vm_panel_watchdog(root, root, "a" * 32, **expected)
            self.assertIs(guard, start.return_value)
            receipt = root / f"panel-receipt-{receipt_id}.json"
            self.assertEqual(os.stat(receipt).st_mode & 0o777, 0o600)
            self.assertEqual(_read_receipt(root, receipt_id)["panel_id"], 5)
            receipt.write_text('{"version":1,"version":1}')
            with self.assertRaisesRegex(SnapshotError, "duplicate JSON"):
                _read_receipt(root, receipt_id)
            start.side_effect = SnapshotError("not ready")
            with self.assertRaisesRegex(SnapshotError, "receipt may be present"):
                start_vm_panel_watchdog(root, root, "b" * 32, **expected)

    def test_panel_watchdog_confirm_and_recovery(self):
        record = {"version": 1, "marker": "a" * 32, "panel_id": 5, "screen": 0,
                  "panel": {"location": "bottom"}, "widgets": [], "widget_ids": []}
        context = Mock()
        context.__enter__ = Mock()
        context.__exit__ = Mock(return_value=False)
        with tempfile.TemporaryDirectory() as temp, \
             patch("p2s2.vm_panel_watchdog._require_vm"), \
             patch("p2s2.vm_panel_watchdog._read_receipt", return_value=record), \
             patch("p2s2.vm_panel_watchdog.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_panel_watchdog._wait_for_confirmation") as wait, \
             patch("p2s2.vm_panel_watchdog.remove_vm_marked_panel", return_value=5) as remove:
            record.update({"config_dir": temp})
            args = ["--state-dir", "/state", "--config-dir", temp, "--receipt", "a" * 32,
                    "--timeout", "30", "--control-fd", "3", "--ready-fd", "4"]
            wait.return_value = True
            self.assertEqual(panel_watchdog_main(args), 0)
            remove.assert_not_called()
            wait.return_value = False
            self.assertEqual(panel_watchdog_main(args), 2)
            self.assertEqual(remove.call_args.kwargs["panel_id"], 5)
            remove.reset_mock()
            record["config_dir"] = "/another-config"
            self.assertEqual(panel_watchdog_main(args), 1)
            remove.assert_not_called()

    def test_marked_panel_removal_requires_unambiguous_success(self):
        context = Mock()
        context.__enter__ = Mock(return_value=Mock(owner=":1.123"))
        context.__exit__ = Mock(return_value=False)
        expected = {
            "panel_id": 5, "screen": 0, "panel": {"location": "bottom"},
            "widgets": [], "widget_ids": [],
        }
        with patch("p2s2.vm_panel_recovery._require_vm"), \
             patch("p2s2.vm_panel_recovery.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_panel_recovery.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                [], 0, 'P2S2_MARKED_PANEL_REMOVED:{"panel_id":5}\n', "",
            )
            self.assertEqual(remove_vm_marked_panel(Path("/config"), "a" * 32, **expected), 5)
            self.assertEqual(run.call_args.args[0][1], ":1.123")
            run.return_value = subprocess.CompletedProcess([], 0, "Error: Expected exactly one marked panel", "")
            with self.assertRaisesRegex(InspectionError, "exactly one"):
                remove_vm_marked_panel(Path("/config"), "a" * 32, **expected)
            run.return_value = subprocess.CompletedProcess([], 0, 'P2S2_MARKED_PANEL_REMOVED:{"panel_id":6}', "")
            with self.assertRaisesRegex(InspectionError, "response"):
                remove_vm_marked_panel(Path("/config"), "a" * 32, **expected)
            with self.assertRaisesRegex(InspectionError, "invalid transaction marker"):
                remove_vm_marked_panel(Path("/config"), "bad", **expected)

    def test_requires_approval_even_for_omitted_widgets(self):
        with patch("p2s2.vm_import._require_vm"), \
             patch("p2s2.inspect.installed_plugins", return_value={
                 "example.first": True, "example.second": True,
             }), patch("p2s2.vm_import._evaluate") as evaluate:
            with self.assertRaisesRegex(InspectionError, "every widget"):
                start_vm_import(
                    manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                    config_dir=Path("/not-used"), screen=0, width=50, height=100,
                    approved_plugins={"example.first"}, timeout=30,
                )
            evaluate.assert_not_called()

    def test_refuses_missing_widget_even_when_approved(self):
        with patch("p2s2.vm_import._require_vm"), \
             patch("p2s2.inspect.installed_plugins", return_value={
                 "example.first": True, "example.second": False,
             }), patch("p2s2.vm_import._evaluate") as evaluate:
            with self.assertRaisesRegex(InspectionError, "already be installed"):
                start_vm_import(
                    manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                    config_dir=Path("/not-used"), screen=0, width=50, height=100,
                    approved_plugins={"example.first", "example.second"}, timeout=30,
                )
            evaluate.assert_not_called()

    def test_creation_failure_waits_for_watchdog_recovery(self):
        guard = Mock()
        guard.deadline = float("inf")
        guard.monitor = None
        guard.process.poll.return_value = None
        guard.wait.return_value = "recovered"
        with patch("p2s2.vm_import._require_vm"), \
             patch("p2s2.inspect.installed_plugins", return_value={
                 "example.first": True, "example.second": True,
             }), patch("p2s2.vm_import.compare_snapshot", return_value={"file": "unchanged"}), \
             patch("p2s2.vm_import.prepare_restore", return_value="0" * 32), \
             patch("p2s2.vm_import.start_vm_desktop_watchdog", return_value=guard), \
             patch("p2s2.vm_import._evaluate",
                   return_value=subprocess.CompletedProcess([], 1, "", "failure")):
            with self.assertRaisesRegex(InspectionError, "rollback completed"):
                start_vm_import(
                    manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                    config_dir=Path("/not-used"), screen=0, width=50, height=100,
                    approved_plugins={"example.first", "example.second"}, timeout=30,
                )
        guard.abandon.assert_called_once()
        guard.wait.assert_called_once()

    def test_invalid_widget_ids_trigger_recovery(self):
        for ids in (None, [5], [5, 5]):
            with self.subTest(ids=ids):
                guard = Mock()
                guard.deadline = float("inf")
                guard.monitor = None
                guard.process.poll.return_value = None
                guard.wait.return_value = "recovered"
                output = "P2S2_IMPORT:" + json.dumps({"panel_id": 1, "widget_ids": ids})
                with patch("p2s2.vm_import._require_vm"), \
                     patch("p2s2.inspect.installed_plugins", return_value={
                         "example.first": True, "example.second": True,
                     }), patch("p2s2.vm_import.compare_snapshot", return_value={"file": "unchanged"}), \
                     patch("p2s2.vm_import.prepare_restore", return_value="0" * 32), \
                     patch("p2s2.vm_import.start_vm_desktop_watchdog", return_value=guard), \
                     patch("p2s2.vm_import._evaluate",
                           return_value=subprocess.CompletedProcess([], 0, output, "")):
                    with self.assertRaisesRegex(InspectionError, "rollback completed"):
                        start_vm_import(
                            manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                            config_dir=Path("/not-used"), screen=0, width=130, height=100,
                            approved_plugins={"example.first", "example.second"}, timeout=30,
                        )
                guard.abandon.assert_called_once()
                guard.wait.assert_called_once()

    def test_order_verification_failure_triggers_recovery(self):
        guard = Mock()
        guard.deadline = 1
        guard.monitor = None
        guard.process.poll.return_value = None
        guard.wait.return_value = "recovered"
        output = "P2S2_IMPORT:" + json.dumps({"panel_id": 1, "widget_ids": [5]})
        results = [
            subprocess.CompletedProcess([], 0, output, ""),
            subprocess.CompletedProcess([], 0, "Error: Widget order mismatch", ""),
        ]
        with patch("p2s2.vm_import._require_vm"), \
             patch("p2s2.inspect.installed_plugins", return_value={
                 "example.first": True, "example.second": True,
             }), patch("p2s2.vm_import.compare_snapshot", return_value={"file": "unchanged"}), \
             patch("p2s2.vm_import.prepare_restore", return_value="0" * 32), \
             patch("p2s2.vm_import.start_vm_desktop_watchdog", return_value=guard), \
             patch("p2s2.vm_import._evaluate", side_effect=results) as evaluate, \
             patch("p2s2.vm_import.time.monotonic", side_effect=[0, 0, 2]), \
             patch("p2s2.vm_import.time.sleep"):
            with self.assertRaisesRegex(InspectionError, "rollback completed"):
                start_vm_import(
                    manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                    config_dir=Path("/not-used"), screen=0, width=50, height=100,
                    approved_plugins={"example.first", "example.second"}, timeout=30,
                )
        self.assertIn("Widget order mismatch", evaluate.call_args_list[1].args[0])
        guard.abandon.assert_called_once()
        guard.wait.assert_called_once()

    def test_dead_supervisor_prevents_panel_creation(self):
        guard = Mock()
        guard.deadline = float("inf")
        guard.process.poll.return_value = None
        guard.monitor.poll.return_value = 1
        guard.wait.return_value = "recovered"
        with patch("p2s2.vm_import._require_vm"), \
             patch("p2s2.inspect.installed_plugins", return_value={
                 "example.first": True, "example.second": True,
             }), patch("p2s2.vm_import.compare_snapshot", return_value={"file": "unchanged"}), \
             patch("p2s2.vm_import.prepare_restore", return_value="0" * 32), \
             patch("p2s2.vm_import.start_vm_desktop_watchdog", return_value=guard), \
             patch("p2s2.vm_import._evaluate") as evaluate:
            with self.assertRaisesRegex(InspectionError, "rollback completed"):
                start_vm_import(
                    manifest(), state_dir=Path("/not-used"), snapshot_id="0" * 32,
                    config_dir=Path("/not-used"), screen=0, width=50, height=100,
                    approved_plugins={"example.first", "example.second"}, timeout=30,
                )
        evaluate.assert_not_called()
        guard.abandon.assert_called_once()


if __name__ == "__main__":
    unittest.main()
