import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from p2s2.restore import prepare_restore
from p2s2.restore_watchdog import start_restore_watchdog
from p2s2.snapshot import SnapshotError, compare_snapshot, create_snapshot


APPLETS = "plasma-org.kde.plasma.desktop-appletsrc"


class RestoreWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / APPLETS).write_text("original\n")
        self.state = self.root / "state"
        self.snapshot = create_snapshot(self.config, self.state)
        self.operation = prepare_restore(self.state, self.snapshot, self.config)

    def test_timeout_restores_after_intentional_change(self):
        guard = start_restore_watchdog(self.state, self.operation, self.config, 0.3)
        (self.config / APPLETS).write_text("modified\n")
        self.assertEqual(guard.wait(), "recovered")
        self.assertEqual(set(compare_snapshot(self.state, self.snapshot, self.config).values()),
                         {"unchanged"})
        self.assertIn("Configuration restored", guard.log_path.read_text())

    def test_confirmation_retains_change(self):
        guard = start_restore_watchdog(self.state, self.operation, self.config, 10)
        (self.config / APPLETS).write_text("approved\n")
        guard.confirm()
        self.assertEqual((self.config / APPLETS).read_text(), "approved\n")
        record = json.loads((self.state / "restore-transactions" / f"{self.operation}.json").read_text())
        self.assertEqual(record["status"], "confirmed")

    def test_controller_death_still_restores(self):
        script = """
import sys, time
from pathlib import Path
from p2s2.restore_watchdog import start_restore_watchdog
guard = start_restore_watchdog(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), 30)
print("READY", flush=True)
time.sleep(60)
"""
        owner = subprocess.Popen(
            [sys.executable, "-c", script, str(self.state), self.operation, str(self.config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(owner.stdout.readline().strip(), "READY")
            (self.config / APPLETS).write_text("modified\n")
            owner.kill()
            owner.communicate(timeout=10)
            record_path = self.state / "restore-transactions" / f"{self.operation}.json"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if json.loads(record_path.read_text())["status"] == "completed":
                    break
                time.sleep(0.05)
            else:
                self.fail("watchdog did not complete restoration")
            self.assertEqual((self.config / APPLETS).read_text(), "original\n")
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.communicate(timeout=10)

    def test_restoration_error_is_reported(self):
        guard = start_restore_watchdog(self.state, self.operation, self.config, 0.3)
        (self.state / self.snapshot / APPLETS).write_text("corrupted\n")
        with self.assertRaisesRegex(SnapshotError, "watchdog failed"):
            guard.wait()
        self.assertIn("integrity", guard.log_path.read_text())


if __name__ == "__main__":
    unittest.main()
