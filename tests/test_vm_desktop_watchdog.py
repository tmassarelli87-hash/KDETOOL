import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from p2s2.snapshot import SnapshotError
from p2s2.vm_desktop_watchdog import (
    VMDesktopWatchdog, _restart_shell, recover_crashed_vm_watchdog, start_vm_desktop_watchdog,
)
from p2s2.vm_snapshot import create_vm_stopped_snapshot


class VMDesktopWatchdogTests(unittest.TestCase):
    def test_requires_explicit_vm_opt_in_before_starting_any_process(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(os.environ, {"P2S2_RUN_PLASMA_VM_TEST": "0"}), \
                 patch("p2s2.vm_desktop_watchdog.subprocess.run") as run:
                with self.assertRaisesRegex(SnapshotError, "explicit disposable VM"):
                    start_vm_desktop_watchdog(Path(temp), "0" * 32, Path(temp), 1)
                run.assert_not_called()

    def test_refuses_to_restart_over_an_existing_shell(self):
        with patch("p2s2.vm_desktop_watchdog._bus_call", return_value="true"), \
             patch("p2s2.vm_desktop_watchdog.subprocess.Popen") as popen:
            with self.assertRaisesRegex(SnapshotError, "D-Bus name is owned"):
                _restart_shell(":1.2")
            popen.assert_not_called()

    def test_supervised_wait_reports_recovery_and_monitor_failures(self):
        process, monitor = Mock(), Mock()
        guard = VMDesktopWatchdog(
            process, -1, Path("/worker.log"), 1, Path("/state"), "0" * 32,
            Path("/config"), monitor, Path("/monitor.log"),
        )
        process.wait.return_value = -9
        monitor.wait.return_value = 2
        self.assertEqual(guard.wait(), "recovered")
        monitor.wait.return_value = 1
        with self.assertRaisesRegex(SnapshotError, "monitor failed"):
            guard.wait()

    def test_dead_supervisor_abandons_instead_of_confirming(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        process, monitor = Mock(), Mock()
        monitor.poll.return_value = 1
        guard = VMDesktopWatchdog(
            process, write_fd, Path("/worker.log"), 1, Path("/state"), "0" * 32,
            Path("/config"), monitor, Path("/monitor.log"),
        )
        with self.assertRaisesRegex(SnapshotError, "monitor stopped"):
            guard.request_confirmation()
        self.assertEqual(os.read(read_fd, 32), b"")
        self.assertEqual(guard.control_fd, -1)

    def test_crash_recovery_refuses_a_live_or_confirmed_watchdog(self):
        guard = Mock()
        guard.monitor = None
        with patch("p2s2.vm_desktop_watchdog._require_vm"), \
             patch("p2s2.vm_desktop_watchdog.restore_status") as status, \
             patch("p2s2.vm_desktop_watchdog._bus_call") as bus:
            guard.process.poll.return_value = None
            with self.assertRaisesRegex(SnapshotError, "has not failed"):
                recover_crashed_vm_watchdog(guard)
            status.assert_not_called()
            guard.process.poll.return_value = -9
            status.return_value = "confirmed"
            with self.assertRaisesRegex(SnapshotError, "no recoverable"):
                recover_crashed_vm_watchdog(guard)
            bus.assert_not_called()

    def test_crash_recovery_does_not_restart_after_incomplete_restore(self):
        guard = Mock()
        guard.monitor = None
        guard.process.poll.return_value = -9
        with patch("p2s2.vm_desktop_watchdog._require_vm"), \
             patch("p2s2.vm_desktop_watchdog.restore_status", return_value="running"), \
             patch("p2s2.vm_desktop_watchdog._bus_call", return_value="false"), \
             patch("p2s2.vm_desktop_watchdog.resume_restore",
                   side_effect=SnapshotError("interrupted")), \
             patch("p2s2.vm_desktop_watchdog._restart_shell") as restart:
            with self.assertRaisesRegex(SnapshotError, "remains stopped.*interrupted"):
                recover_crashed_vm_watchdog(guard)
            restart.assert_not_called()

    def test_completed_crash_recovery_refuses_to_stop_a_new_shell(self):
        guard = Mock()
        guard.monitor = None
        guard.process.poll.return_value = -9
        with patch("p2s2.vm_desktop_watchdog._require_vm"), \
             patch("p2s2.vm_desktop_watchdog.restore_status", return_value="completed"), \
             patch("p2s2.vm_desktop_watchdog._bus_call", return_value="true"), \
             patch("p2s2.vm_desktop_watchdog.PinnedPlasmaShell.open_current") as open_shell:
            with self.assertRaisesRegex(SnapshotError, "already running"):
                recover_crashed_vm_watchdog(guard)
            open_shell.assert_not_called()

    def test_completed_crash_recovery_restarts_a_stopped_shell(self):
        guard = Mock()
        guard.monitor = None
        guard.process.poll.return_value = -9
        restarted = Mock()
        with patch("p2s2.vm_desktop_watchdog._require_vm"), \
             patch("p2s2.vm_desktop_watchdog.restore_status", return_value="completed"), \
             patch("p2s2.vm_desktop_watchdog._bus_call", return_value="false"), \
             patch("p2s2.vm_desktop_watchdog.resume_restore", return_value="backup") as resume, \
             patch("p2s2.vm_desktop_watchdog.release_completed_restore") as release, \
             patch("p2s2.vm_desktop_watchdog._restart_shell", return_value=restarted) as restart:
            self.assertEqual(recover_crashed_vm_watchdog(guard), ("backup", restarted))
        resume.assert_called_once_with(guard.state_dir, guard.operation, guard.config_dir, retain_claim=True)
        release.assert_called_once_with(guard.state_dir, guard.operation, guard.config_dir)
        restart.assert_called_once_with("")

    def test_completed_crash_recovery_retains_claim_if_restart_fails(self):
        guard = Mock()
        guard.monitor = None
        guard.process.poll.return_value = -9
        with patch("p2s2.vm_desktop_watchdog._require_vm"), \
             patch("p2s2.vm_desktop_watchdog.restore_status", return_value="completed"), \
             patch("p2s2.vm_desktop_watchdog._bus_call", return_value="false"), \
             patch("p2s2.vm_desktop_watchdog.resume_restore", return_value="backup"), \
             patch("p2s2.vm_desktop_watchdog._restart_shell", side_effect=SnapshotError("failed")), \
             patch("p2s2.vm_desktop_watchdog.release_completed_restore") as release:
            with self.assertRaisesRegex(SnapshotError, "restart failed"):
                recover_crashed_vm_watchdog(guard)
        release.assert_not_called()

    def test_stopped_snapshot_restarts_shell_on_capture_failure(self):
        shell = Mock(owner=":1.2")
        context = Mock()
        context.__enter__ = Mock(return_value=shell)
        context.__exit__ = Mock(return_value=False)
        guard = Mock(deadline=float("inf"))
        guard.process.poll.return_value = None
        guard.wait.return_value = "recovered"
        with patch("p2s2.vm_snapshot._require_vm"), \
             patch("p2s2.vm_snapshot.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_snapshot._start_snapshot_watchdog", return_value=guard), \
             patch("p2s2.vm_snapshot._bus_call", return_value="false"), \
             patch("p2s2.vm_snapshot.create_snapshot", side_effect=SnapshotError("capture failed")):
            with self.assertRaisesRegex(SnapshotError, "capture failed"):
                create_vm_stopped_snapshot(Path("/config"), Path("/state"))
        shell.stop.assert_called_once()
        guard.abandon.assert_called_once()
        guard.wait.assert_called_once()

    def test_stopped_snapshot_reports_capture_and_restart_failure(self):
        shell = Mock(owner=":1.2")
        context = Mock()
        context.__enter__ = Mock(return_value=shell)
        context.__exit__ = Mock(return_value=False)
        guard = Mock(deadline=float("inf"))
        guard.process.poll.return_value = None
        guard.wait.side_effect = SnapshotError("restart failed")
        with patch("p2s2.vm_snapshot._require_vm"), \
             patch("p2s2.vm_snapshot.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_snapshot._start_snapshot_watchdog", return_value=guard), \
             patch("p2s2.vm_snapshot._bus_call", return_value="false"), \
             patch("p2s2.vm_snapshot.create_snapshot", side_effect=SnapshotError("capture failed")):
            with self.assertRaisesRegex(SnapshotError, "capture failed.*restart failed"):
                create_vm_stopped_snapshot(Path("/config"), Path("/state"))

    def test_stopped_snapshot_captures_after_shutdown_and_restarts(self):
        events = []
        shell = Mock(owner=":1.2")
        shell.stop.side_effect = lambda: events.append("stop")
        context = Mock()
        context.__enter__ = Mock(return_value=shell)
        context.__exit__ = Mock(return_value=False)
        guard = Mock(deadline=float("inf"))
        guard.process.poll.return_value = None
        guard.request_confirmation.side_effect = lambda: events.append("restart")
        guard.wait.return_value = "recovered"
        with patch("p2s2.vm_snapshot._require_vm"), \
             patch("p2s2.vm_snapshot.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_snapshot._start_snapshot_watchdog", return_value=guard), \
             patch("p2s2.vm_snapshot._bus_call", return_value="false"), \
             patch("p2s2.vm_snapshot.create_snapshot",
                   side_effect=lambda *_: events.append("capture") or "snapshot"):
            result = create_vm_stopped_snapshot(Path("/config"), Path("/state"))
        self.assertEqual(result, "snapshot")
        self.assertEqual(events, ["stop", "capture", "restart"])

    def test_stopped_snapshot_reports_concurrent_shell_restart(self):
        shell = Mock(owner=":1.2")
        context = Mock()
        context.__enter__ = Mock(return_value=shell)
        context.__exit__ = Mock(return_value=False)
        guard = Mock(deadline=float("inf"))
        guard.process.poll.return_value = None
        guard.wait.side_effect = SnapshotError("D-Bus name is owned")
        with patch("p2s2.vm_snapshot._require_vm"), \
             patch("p2s2.vm_snapshot.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_snapshot._start_snapshot_watchdog", return_value=guard), \
             patch("p2s2.vm_snapshot._bus_call", side_effect=["false", "true"]), \
             patch("p2s2.vm_snapshot.create_snapshot", return_value="snapshot"):
            with self.assertRaisesRegex(SnapshotError, "not captured under the guard.*D-Bus name is owned"):
                create_vm_stopped_snapshot(Path("/config"), Path("/state"))

    def test_expired_snapshot_guard_never_stops_shell(self):
        shell = Mock(owner=":1.2")
        context = Mock()
        context.__enter__ = Mock(return_value=shell)
        context.__exit__ = Mock(return_value=False)
        guard = Mock(deadline=0)
        guard.wait.return_value = "confirmed"
        with patch("p2s2.vm_snapshot._require_vm"), \
             patch("p2s2.vm_snapshot.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.vm_snapshot._start_snapshot_watchdog", return_value=guard), \
             patch("p2s2.vm_snapshot.create_snapshot") as capture:
            with self.assertRaisesRegex(SnapshotError, "expired before shutdown"):
                create_vm_stopped_snapshot(Path("/config"), Path("/state"))
        shell.stop.assert_not_called()
        capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
