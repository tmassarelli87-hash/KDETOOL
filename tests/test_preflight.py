import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from p2s2.preflight import PreflightError, inspect_plasma_service


def response(*, state="active", pid="123", group="/user.slice/plasma", kill="control-group"):
    return subprocess.CompletedProcess([], 0, (
        f"LoadState=loaded\nActiveState={state}\nMainPID={pid}\n"
        f"ControlGroup={group}\nKillMode={kill}\nRestart=on-failure\n"
    ), "")


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.group = self.root / "user.slice" / "plasma"
        self.group.mkdir(parents=True)
        (self.group / "cgroup.procs").write_text("123\n456\n")
        child = self.group / "child"
        child.mkdir()
        (child / "cgroup.procs").write_text("789\n")

    @patch("p2s2.preflight.subprocess.run")
    def test_detects_other_processes_without_stopping_service(self, run):
        run.return_value = response()
        result = inspect_plasma_service(cgroup_root=self.root)
        self.assertEqual(result["other_processes_in_service"], 2)
        self.assertIn("terminate other processes", result["warnings"][0])
        self.assertFalse(result["safe_to_restore"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][2], "show")

    @patch("p2s2.preflight.subprocess.run")
    def test_inactive_service_is_not_declared_safe(self, run):
        run.return_value = response(state="inactive", pid="0", group="")
        result = inspect_plasma_service(cgroup_root=self.root)
        self.assertIsNone(result["other_processes_in_service"])
        self.assertFalse(result["safe_to_restore"])

    @patch("p2s2.preflight.subprocess.run")
    def test_refuses_unavailable_or_changed_service_state(self, run):
        for result in (
            response(group="/../outside"),
            response(group="/"),
            response(pid="999"),
            response(pid="0"),
            subprocess.CompletedProcess([], 1, "", "bus unavailable"),
            subprocess.CompletedProcess([], 0, "ActiveState=active\n", ""),
        ):
            with self.subTest(output=result.stdout), self.assertRaises(PreflightError):
                run.return_value = result
                inspect_plasma_service(cgroup_root=self.root)

    @patch("p2s2.preflight.subprocess.run")
    def test_cli_prints_json_and_errors(self, run):
        from p2s2.cli import main

        with patch("p2s2.preflight._processes_in_cgroup", return_value={123, 456}):
            run.return_value = response()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["recovery-preflight"]), 0)
            self.assertEqual(json.loads(output.getvalue())["other_processes_in_service"], 1)
        run.return_value = subprocess.CompletedProcess([], 1, "", "bus unavailable")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(main(["recovery-preflight"]), 1)
        self.assertIn("bus unavailable", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
