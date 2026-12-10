import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from p2s2.plasma_process import PinnedPlasmaShell, PlasmaProcessError, _validate_process


@unittest.skipUnless(hasattr(os, "pidfd_open"), "requires Linux pidfd support")
class PlasmaProcessTests(unittest.TestCase):
    def setUp(self):
        self.shell = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for process in (self.shell, self.other):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)

    def test_only_pinned_process_is_stopped(self):
        with patch("p2s2.plasma_process._owner", return_value=":1.55"), \
             patch("p2s2.plasma_process._owner_pid", return_value=self.shell.pid), \
             patch("p2s2.plasma_process._validate_process"), \
             patch("p2s2.plasma_process._bus_call", return_value="false"):
            with PinnedPlasmaShell.open_current(Path("/tmp")) as shell:
                shell.stop()
        self.assertIsNotNone(self.shell.poll())
        self.assertIsNone(self.other.poll())

    def test_refuses_to_signal_when_bus_owner_changes(self):
        with patch("p2s2.plasma_process._owner", side_effect=[":1.55", ":1.55", ":1.56"]), \
             patch("p2s2.plasma_process._owner_pid", return_value=self.shell.pid), \
             patch("p2s2.plasma_process._validate_process"):
            with PinnedPlasmaShell.open_current(Path("/tmp")) as shell:
                with self.assertRaisesRegex(PlasmaProcessError, "owner changed"):
                    shell.stop()
        self.assertIsNone(self.shell.poll())

    def test_refuses_to_claim_success_if_another_shell_owns_bus(self):
        with patch("p2s2.plasma_process._owner", return_value=":1.55"), \
             patch("p2s2.plasma_process._owner_pid", return_value=self.shell.pid), \
             patch("p2s2.plasma_process._validate_process"), \
             patch("p2s2.plasma_process._bus_call", return_value="true"):
            with PinnedPlasmaShell.open_current(Path("/tmp")) as shell:
                with self.assertRaisesRegex(PlasmaProcessError, "still owned"):
                    shell.stop()

    def test_rejects_non_plasma_process(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(PlasmaProcessError, "not a plasmashell"):
                _validate_process(self.shell.pid, Path(temp))

    def test_refuses_wrong_configuration_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "other"
            target.mkdir()
            actual = Path(temp) / "actual"
            actual.mkdir()
            env = os.environ.copy()
            env["XDG_CONFIG_HOME"] = str(actual)
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                       env=env)
            try:
                with patch("p2s2.plasma_process.os.readlink", return_value="/usr/bin/plasmashell"):
                    with self.assertRaisesRegex(PlasmaProcessError, "different configuration"):
                        _validate_process(process.pid, target)
            finally:
                process.kill()
                process.wait(timeout=10)

    def test_rejects_invalid_timeout_without_signalling(self):
        with patch("p2s2.plasma_process._owner", return_value=":1.55"), \
             patch("p2s2.plasma_process._owner_pid", return_value=self.shell.pid), \
             patch("p2s2.plasma_process._validate_process"):
            with PinnedPlasmaShell.open_current(Path("/tmp")) as shell:
                for timeout in (0, -1, float("inf"), True, 3601):
                    with self.subTest(timeout=timeout), self.assertRaises(PlasmaProcessError):
                        shell.stop(timeout)
        self.assertIsNone(self.shell.poll())


if __name__ == "__main__":
    unittest.main()
