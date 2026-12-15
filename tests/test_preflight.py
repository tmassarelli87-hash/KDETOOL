import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from p2s2.preflight import PreflightError, inspect_live_screen, inspect_plasma_service


def response(*, state="active", pid="123", group="/user.slice/plasma", kill="control-group",
             restart="on-failure"):
    return subprocess.CompletedProcess([], 0, (
        f"LoadState=loaded\nActiveState={state}\nMainPID={pid}\n"
        f"ControlGroup={group}\nKillMode={kill}\nRestart={restart}\n"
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

    def test_live_screen_check_rejects_mismatch_and_changed_session(self):
        context = Mock()
        context.__enter__ = Mock(return_value=Mock(owner=":1.9", fd=23))
        context.__exit__ = Mock(return_value=False)
        with patch("p2s2.preflight.PinnedPlasmaShell.open_current", return_value=context), \
             patch("p2s2.preflight._owner", return_value=":1.9") as owner, \
             patch("p2s2.preflight.select.select", return_value=([], [], [])), \
             patch("p2s2.preflight.subprocess.run") as run:
            data = {"available": True, "width": 100, "height": 80, "missing_plugins": []}
            run.return_value = subprocess.CompletedProcess(
                [], 0, "P2S2_SCREEN_CHECK:" + json.dumps(data), "",
            )
            result = inspect_live_screen(self.root, 0, 100, 80, {"example.widget"})
            self.assertEqual((result["width"], result["height"]), (100, 80))
            self.assertEqual(run.call_args.args[0][1], ":1.9")
            for change in (
                {"available": False}, {"width": 101}, {"height": True},
                {"missing_plugins": ["example.widget"]}, {"missing_plugins": [{}]},
            ):
                with self.subTest(change=change):
                    run.return_value = subprocess.CompletedProcess(
                        [], 0, "P2S2_SCREEN_CHECK:" + json.dumps({**data, **change}), "",
                    )
                    with self.assertRaises(PreflightError):
                        inspect_live_screen(self.root, 0, 100, 80, {"example.widget"})
            owner.return_value = ":1.10"
            with self.assertRaisesRegex(PreflightError, "changed"):
                inspect_live_screen(self.root, 0, 100, 80, {"example.widget"})

    @patch("p2s2.preflight.subprocess.run")
    def test_detects_other_processes_without_stopping_service(self, run):
        run.return_value = response()
        result = inspect_plasma_service(cgroup_root=self.root)
        self.assertEqual(result["other_processes_in_service"], 2)
        self.assertEqual(result["other_process_pids"], [456, 789])
        self.assertIn("terminate other processes", result["warnings"][0])
        self.assertFalse(result["safe_to_restore"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][2], "show")

    @patch("p2s2.preflight.subprocess.run")
    def test_inactive_service_is_not_declared_safe(self, run):
        run.return_value = response(state="inactive", pid="0", group="")
        result = inspect_plasma_service(cgroup_root=self.root)
        self.assertIsNone(result["other_processes_in_service"])
        self.assertIsNone(result["other_process_pids"])
        self.assertFalse(result["safe_to_restore"])

    @patch("p2s2.preflight.subprocess.run")
    def test_warns_when_systemd_can_restart_plasma(self, run):
        for policy, expected in (("on-failure", True), ("no", False)):
            with self.subTest(policy=policy):
                run.return_value = response(restart=policy)
                result = inspect_plasma_service(cgroup_root=self.root)
                restart_warnings = [warning for warning in result["warnings"]
                                    if "restart policy" in warning]
                self.assertEqual(bool(restart_warnings), expected)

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
