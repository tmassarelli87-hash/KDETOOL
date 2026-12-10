import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from p2s2.snapshot import SnapshotError, create_snapshot
from p2s2.watchdog import start_recovery_watchdog


APPLETS = "plasma-org.kde.plasma.desktop-appletsrc"


class RecoveryWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / APPLETS).write_text("original\n", encoding="utf-8")
        self.state = self.root / "state"
        self.snapshot = create_snapshot(self.config, self.state)
        self.recovery = self.root / "recovery"

    def test_confirmation_does_not_extract(self):
        guard = start_recovery_watchdog(self.state, self.snapshot, self.recovery, 10)
        guard.confirm()
        self.assertFalse(self.recovery.exists())
        self.assertIn("Confirmed", guard.log_path.read_text())
        with self.assertRaisesRegex(SnapshotError, "no longer active"):
            guard.confirm()

    def test_timeout_extracts_verified_snapshot_without_changing_config(self):
        (self.config / APPLETS).write_text("changed\n", encoding="utf-8")
        guard = start_recovery_watchdog(self.state, self.snapshot, self.recovery, 0.2)
        self.assertEqual(guard.wait(), "recovered")
        self.assertEqual((self.recovery / APPLETS).read_text(), "original\n")
        self.assertEqual((self.config / APPLETS).read_text(), "changed\n")
        self.assertIn("Plasma was not restored", guard.log_path.read_text())

    def test_process_crash_triggers_independent_recovery(self):
        script = """
import sys, time
from pathlib import Path
from p2s2.watchdog import start_recovery_watchdog
guard = start_recovery_watchdog(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), 30)
print("READY", flush=True)
time.sleep(60)
"""
        owner = subprocess.Popen(
            [sys.executable, "-c", script, str(self.state), self.snapshot, str(self.recovery)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(owner.stdout.readline().strip(), "READY")
            owner.kill()
            owner.communicate(timeout=10)
            deadline = time.monotonic() + 10
            while not self.recovery.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual((self.recovery / APPLETS).read_text(), "original\n")
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.communicate(timeout=10)

    def test_failure_is_reported_without_replacing_destination(self):
        guard = start_recovery_watchdog(self.state, self.snapshot, self.recovery, 0.3)
        self.recovery.mkdir()
        with self.assertRaisesRegex(SnapshotError, "watchdog failed"):
            guard.wait()
        self.assertEqual(list(self.recovery.iterdir()), [])
        self.assertIn("watchdog error", guard.log_path.read_text())
        self.assertEqual(guard.log_path.stat().st_mode & 0o777, 0o600)

    def test_refuses_snapshot_modified_after_watchdog_starts(self):
        guard = start_recovery_watchdog(self.state, self.snapshot, self.recovery, 0.3)
        (self.state / self.snapshot / APPLETS).write_text("corrupted\n", encoding="utf-8")
        with self.assertRaisesRegex(SnapshotError, "watchdog failed"):
            guard.wait()
        self.assertFalse(self.recovery.exists())
        self.assertIn("integrity check failed", guard.log_path.read_text())

    def test_rejects_bad_timeout_and_existing_destination(self):
        for timeout in (0, -1, float("inf"), True):
            with self.subTest(timeout=timeout), self.assertRaises(SnapshotError):
                start_recovery_watchdog(self.state, self.snapshot, self.recovery, timeout)
        self.recovery.mkdir()
        with self.assertRaisesRegex(SnapshotError, "already exists"):
            start_recovery_watchdog(self.state, self.snapshot, self.recovery, 1)

    def test_interactive_cli_confirmation_and_timeout(self):
        for confirm in (True, False):
            with self.subTest(confirm=confirm):
                destination = self.root / ("confirmed" if confirm else "timed-out")
                master, slave = os.openpty()
                try:
                    cli = subprocess.Popen(
                        [sys.executable, "-m", "p2s2.cli", "watch-snapshot", self.snapshot,
                         "--state-dir", str(self.state), "--output", str(destination),
                         "--timeout", "2" if confirm else "0.4"],
                        stdin=slave, stdout=slave, stderr=slave,
                    )
                finally:
                    os.close(slave)
                try:
                    output = b""
                    deadline = time.monotonic() + 10
                    while (b"Type CONFIRM" not in output or b"Time remaining:" not in output) \
                            and time.monotonic() < deadline:
                        ready, _, _ = select.select([master], [], [], 0.2)
                        if ready:
                            output += os.read(master, 4096)
                    self.assertIn(b"Type CONFIRM", output)
                    self.assertIn(b"Time remaining:", output)
                    if confirm:
                        os.write(master, b"CONFIRM\n")
                    self.assertEqual(cli.wait(timeout=10), 0)
                    self.assertEqual(destination.exists(), not confirm)
                    if not confirm:
                        self.assertEqual((destination / APPLETS).read_text(), "original\n")
                finally:
                    if cli.poll() is None:
                        cli.kill()
                        cli.wait(timeout=10)
                    os.close(master)


if __name__ == "__main__":
    unittest.main()
