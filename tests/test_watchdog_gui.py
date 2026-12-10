import os
import tempfile
import unittest
from pathlib import Path

from p2s2.snapshot import create_snapshot
from p2s2.watchdog import start_recovery_watchdog


APPLETS = "plasma-org.kde.plasma.desktop-appletsrc"


@unittest.skipUnless(os.environ.get("P2S2_RUN_GUI_TEST") == "1", "requires a virtual display")
class RecoveryWindowTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk

        self.root = tk.Tk()
        self.addCleanup(self._close_root)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name)
        config = path / "config"
        config.mkdir()
        (config / APPLETS).write_text("original\n", encoding="utf-8")
        self.state = path / "state"
        self.snapshot = create_snapshot(config, self.state)
        self.destination = path / "recovery"

    def _close_root(self):
        import tkinter as tk

        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def test_confirm_cancels_extraction(self):
        from p2s2.watchdog_gui import RecoveryWindow

        guard = start_recovery_watchdog(self.state, self.snapshot, self.destination, 10)
        window = RecoveryWindow(self.root, guard, self.destination)
        self.root.after(100, window.button.invoke)

        def finish_when_confirmed():
            if "Confirmed;" in window.status.get():
                self.root.quit()
            else:
                self.root.after(50, finish_when_confirmed)

        self.root.after(150, finish_when_confirmed)
        self.root.after(5000, self.root.quit)
        self.root.mainloop()
        self.assertEqual(window.result, 0, window.status.get())
        self.assertFalse(self.destination.exists())

    def test_timeout_updates_ui_and_extracts(self):
        from p2s2.watchdog_gui import RecoveryWindow

        guard = start_recovery_watchdog(self.state, self.snapshot, self.destination, 0.3)
        window = RecoveryWindow(self.root, guard, self.destination)

        def finish_when_ready():
            if guard.process.poll() is not None and "extracted" in window.status.get():
                self.root.quit()
            else:
                self.root.after(50, finish_when_ready)

        self.root.after(50, finish_when_ready)
        self.root.after(5000, self.root.quit)
        self.root.mainloop()
        self.assertEqual(window.result, 0, window.status.get())
        self.assertIn("Plasma was not restored", window.status.get())
        self.assertEqual((self.destination / APPLETS).read_text(), "original\n")

    def test_closing_window_triggers_recovery(self):
        from p2s2.watchdog_gui import RecoveryWindow

        guard = start_recovery_watchdog(self.state, self.snapshot, self.destination, 10)
        window = RecoveryWindow(self.root, guard, self.destination)
        self.root.after(100, window.close)
        self.root.mainloop()
        self.assertEqual(guard.wait(), "recovered")
        self.assertEqual((self.destination / APPLETS).read_text(), "original\n")

    def test_worker_failure_is_visible(self):
        from p2s2.watchdog_gui import RecoveryWindow

        guard = start_recovery_watchdog(self.state, self.snapshot, self.destination, 0.3)
        window = RecoveryWindow(self.root, guard, self.destination)
        (self.state / self.snapshot / APPLETS).write_text("corrupted\n", encoding="utf-8")

        def finish_when_failed():
            if "watchdog failed" in window.status.get():
                self.root.quit()
            else:
                self.root.after(50, finish_when_failed)

        self.root.after(50, finish_when_failed)
        self.root.after(5000, self.root.quit)
        self.root.mainloop()
        self.assertEqual(window.result, 1)
        self.assertIn("watchdog failed", window.status.get())
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
