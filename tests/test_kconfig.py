import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from p2s2.config import Config, ConfigFormatError
from p2s2.exporter import export_panel


FIXTURE = Path(__file__).parent / "fixtures" / "appletsrc"


class KConfigBackendTests(unittest.TestCase):
    @patch("p2s2.config.subprocess.run")
    def test_helper_failure_and_invalid_output_are_reported(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "failure")
        with self.assertRaisesRegex(ConfigFormatError, "failure"):
            Config.load_kconfig(FIXTURE, Path("/helper"))
        for output in ('{}', '{"groups":[{"path":["a"],"entries":{"x":1}}]}'):
            run.return_value = subprocess.CompletedProcess([], 0, output, "")
            with self.assertRaises(ConfigFormatError):
                Config.load_kconfig(FIXTURE, Path("/helper"))

    @patch("p2s2.config.subprocess.run")
    def test_export_uses_selected_helper(self, run):
        run.return_value = subprocess.CompletedProcess(
            [], 0,
            '{"groups":[{"path":["Containments","10"],'
            '"entries":{"plugin":"org.kde.panel"}}]}', "",
        )
        manifest, _ = export_panel(FIXTURE, "10", kconfig_helper=Path("/helper"))
        self.assertEqual(manifest["widgets"], [])
        self.assertEqual(run.call_args.args[0][0], "/helper")

    @unittest.skipUnless(os.environ.get("P2S2_TEST_KCONFIG_HELPER"), "native helper not configured")
    def test_native_helper_matches_kde_tools_for_escaped_values(self):
        helper = Path(os.environ["P2S2_TEST_KCONFIG_HELPER"])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config"
            with self.assertRaises(ConfigFormatError):
                Config.load_kconfig(Path(temp), helper)
            with self.assertRaises(ConfigFormatError):
                Config.load_kconfig(path, helper)
            args = ["--file", str(path), "--group", "group with ] bracket",
                    "--group", "nested", "--key", "sample"]
            value = "line 1\nline 2 with \\ slash"
            subprocess.run(["kwriteconfig6", *args, value], check=True)
            expected = subprocess.run(
                ["kreadconfig6", *args], check=True, capture_output=True, text=True
            ).stdout.removesuffix("\n")
            actual = Config.load_kconfig(path, helper).get(
                ("group with ] bracket", "nested"), "sample"
            )
            self.assertEqual(actual, expected)
            self.assertEqual(actual, value)
        manifest, _ = export_panel(
            FIXTURE, "10", kconfig_helper=helper,
            plasma_shell_config=FIXTURE.parent / "plasmashellrc",
        )
        self.assertEqual([w["plugin_id"] for w in manifest["widgets"]],
                         ["org.kde.plasma.kickoff", "org.example.command"])
        self.assertEqual(manifest["panel"]["thickness"], 44)
        self.assertTrue(manifest["panel"]["floating"])


if __name__ == "__main__":
    unittest.main()
