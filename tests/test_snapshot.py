import contextlib
import io
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from p2s2.snapshot import (
    SnapshotError, compare_snapshot, create_snapshot, extract_snapshot, verify_snapshot,
)


APPLETS = "plasma-org.kde.plasma.desktop-appletsrc"


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        self.state = self.root / "snapshots"
        (self.config / APPLETS).write_text("panel configuration\n", encoding="utf-8")

    def test_create_and_verify_without_optional_file(self):
        snapshot_id = create_snapshot(self.config, self.state)
        snapshot = self.state / snapshot_id
        self.assertEqual((snapshot / APPLETS).read_text(), "panel configuration\n")
        self.assertFalse(verify_snapshot(self.state, snapshot_id)["files"]["plasmarc"]["present"])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o700)
        self.assertEqual((snapshot / APPLETS).stat().st_mode & 0o777, 0o600)

    def test_verify_detects_tampering_and_missing_file(self):
        (self.config / "plasmarc").write_text("appearance\n", encoding="utf-8")
        (self.config / "plasmashellrc").write_text("panel view settings\n", encoding="utf-8")
        snapshot_id = create_snapshot(self.config, self.state)
        verify_snapshot(self.state, snapshot_id)
        self.assertEqual((self.state / snapshot_id / "plasmashellrc").read_text(),
                         "panel view settings\n")
        (self.state / snapshot_id / "plasmarc").write_text("modified\n", encoding="utf-8")
        with self.assertRaisesRegex(SnapshotError, "integrity"):
            verify_snapshot(self.state, snapshot_id)
        (self.state / snapshot_id / "plasmarc").unlink()
        with self.assertRaises(SnapshotError):
            verify_snapshot(self.state, snapshot_id)

    def test_missing_required_source_leaves_no_published_snapshot(self):
        (self.config / APPLETS).unlink()
        with self.assertRaisesRegex(SnapshotError, "required"):
            create_snapshot(self.config, self.state)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_rejects_symlinked_source_and_insecure_storage(self):
        (self.config / APPLETS).unlink()
        (self.config / APPLETS).symlink_to(self.root / "target")
        with self.assertRaises(SnapshotError):
            create_snapshot(self.config, self.state)
        self.assertEqual(list(self.state.iterdir()), [])
        self.state.chmod(0o755)
        with self.assertRaisesRegex(SnapshotError, "private"):
            create_snapshot(self.config, self.state)

    def test_rejects_invalid_id_and_does_not_create_store_on_verify(self):
        with self.assertRaisesRegex(SnapshotError, "invalid snapshot ID"):
            verify_snapshot(self.state, "../other")
        with self.assertRaises(SnapshotError):
            verify_snapshot(self.state, "0" * 32)
        self.assertFalse(self.state.exists())

    def test_fails_if_source_changes_during_capture(self):
        from p2s2 import snapshot

        identity = snapshot._identity
        with patch("p2s2.snapshot._identity", side_effect=[identity(os.stat(self.config / APPLETS)),
                                                           (0, 0, 0, 0, 0)]):
            with self.assertRaisesRegex(SnapshotError, "changed"):
                create_snapshot(self.config, self.state)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_rejects_changes_between_file_captures(self):
        from p2s2 import snapshot

        capture = snapshot._capture_file
        for change in ("modify", "remove", "add"):
            with self.subTest(change=change):
                (self.config / APPLETS).write_text("panel configuration\n", encoding="utf-8")
                optional = self.config / "plasmarc"
                if optional.exists():
                    optional.unlink()

                def capture_then_change(source, destination, *, required):
                    result = capture(source, destination, required=required)
                    if source.name == "plasmashellrc":
                        if change == "modify":
                            (self.config / APPLETS).write_text("changed\n", encoding="utf-8")
                        elif change == "remove":
                            (self.config / APPLETS).unlink()
                        else:
                            optional.write_text("new settings\n", encoding="utf-8")
                    return result

                with patch("p2s2.snapshot._capture_file", side_effect=capture_then_change):
                    with self.assertRaisesRegex(SnapshotError, "changed during capture"):
                        create_snapshot(self.config, self.state)
                self.assertEqual(list(self.state.iterdir()), [])

    def test_invalid_metadata_is_rejected(self):
        snapshot_id = create_snapshot(self.config, self.state)
        metadata_path = self.state / snapshot_id / "snapshot.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["files"]["plasmarc"]["present"] = "false"
        metadata_path.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(SnapshotError, "invalid metadata"):
            verify_snapshot(self.state, snapshot_id)

    def test_existing_version_one_snapshot_is_still_verifiable(self):
        snapshot_id = create_snapshot(self.config, self.state)
        metadata_path = self.state / snapshot_id / "snapshot.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["version"] = 1
        del metadata["files"]["plasmashellrc"]
        metadata_path.write_text(json.dumps(metadata))
        self.assertEqual(verify_snapshot(self.state, snapshot_id)["version"], 1)
        self.assertEqual(compare_snapshot(self.state, snapshot_id, self.config)["plasmashellrc"],
                         "not_captured")

    def test_compare_reports_changes_without_modifying_config(self):
        (self.config / "plasmarc").write_text("appearance\n", encoding="utf-8")
        snapshot_id = create_snapshot(self.config, self.state)
        (self.config / APPLETS).write_text("new config\n", encoding="utf-8")
        (self.config / "plasmarc").unlink()
        (self.config / "plasmashellrc").write_text("new view\n", encoding="utf-8")
        self.assertEqual(compare_snapshot(self.state, snapshot_id, self.config), {
            APPLETS: "modified", "plasmarc": "missing", "plasmashellrc": "added",
        })
        self.assertEqual((self.config / APPLETS).read_text(), "new config\n")

    def test_extract_creates_private_copy_without_overwriting(self):
        (self.config / "plasmashellrc").write_text("panel view\n", encoding="utf-8")
        snapshot_id = create_snapshot(self.config, self.state)
        output = self.root / "recovery"
        copied = extract_snapshot(self.state, snapshot_id, output)
        self.assertEqual(set(copied), {APPLETS, "plasmashellrc"})
        self.assertEqual((output / APPLETS).read_text(), "panel configuration\n")
        self.assertEqual((output / "plasmashellrc").read_text(), "panel view\n")
        metadata = json.loads((output / "snapshot.json").read_text())
        self.assertFalse(metadata["files"]["plasmarc"]["present"])
        self.assertTrue(metadata["files"]["plasmashellrc"]["present"])
        self.assertEqual((output / "snapshot.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(output.stat().st_mode & 0o777, 0o700)
        self.assertEqual((output / APPLETS).stat().st_mode & 0o777, 0o600)
        with self.assertRaises(SnapshotError):
            extract_snapshot(self.state, snapshot_id, output)
        self.assertEqual((output / APPLETS).read_text(), "panel configuration\n")

    def test_extract_preserves_version_one_inventory(self):
        snapshot_id = create_snapshot(self.config, self.state)
        path = self.state / snapshot_id / "snapshot.json"
        metadata = json.loads(path.read_text())
        metadata["version"] = 1
        del metadata["files"]["plasmashellrc"]
        path.write_text(json.dumps(metadata))
        output = self.root / "recovery"
        extract_snapshot(self.state, snapshot_id, output)
        recovered = json.loads((output / "snapshot.json").read_text())
        self.assertEqual(recovered["version"], 1)
        self.assertNotIn("plasmashellrc", recovered["files"])

    def test_extract_refuses_corrupt_snapshot_without_publishing(self):
        snapshot_id = create_snapshot(self.config, self.state)
        (self.state / snapshot_id / APPLETS).write_text("damaged\n", encoding="utf-8")
        output = self.root / "recovery"
        with self.assertRaises(SnapshotError):
            extract_snapshot(self.state, snapshot_id, output)
        self.assertFalse(output.exists())

    def test_extract_never_replaces_existing_empty_directory(self):
        snapshot_id = create_snapshot(self.config, self.state)
        output = self.root / "recovery"
        output.mkdir()
        with self.assertRaises(SnapshotError):
            extract_snapshot(self.state, snapshot_id, output)
        self.assertEqual(list(output.iterdir()), [])

    def test_extract_rejects_snapshot_changed_after_verification(self):
        snapshot_id = create_snapshot(self.config, self.state)
        output = self.root / "recovery"

        def verify_then_modify(state, identifier):
            metadata = verify_snapshot(state, identifier)
            (state / identifier / APPLETS).write_text("changed after verification\n")
            return metadata

        with patch("p2s2.snapshot.verify_snapshot", side_effect=verify_then_modify):
            with self.assertRaisesRegex(SnapshotError, "changed during extraction"):
                extract_snapshot(self.state, snapshot_id, output)
        self.assertFalse(output.exists())

    def test_existing_snapshot_id_is_not_overwritten(self):
        fixed_id = uuid.UUID(int=42)
        self.state.mkdir(mode=0o700)
        existing = self.state / fixed_id.hex
        existing.mkdir()
        with patch("p2s2.snapshot.uuid.uuid4", return_value=fixed_id):
            with self.assertRaisesRegex(SnapshotError, "already exists"):
                create_snapshot(self.config, self.state)
        self.assertTrue(existing.is_dir())
        self.assertEqual(list(self.state.iterdir()), [existing])

    def test_cli_capture_and_verify(self):
        from p2s2.cli import main

        output = io.StringIO()
        warning = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(warning):
            status = main(["snapshot", "--config-dir", str(self.config),
                           "--state-dir", str(self.state)])
        self.assertEqual(status, 0)
        self.assertIn("cannot yet be used for rollback", warning.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            status = main(["verify-snapshot", output.getvalue().strip(),
                           "--state-dir", str(self.state)])
        self.assertEqual(status, 0)

    def test_cli_extraction_is_explicitly_not_a_restore(self):
        from p2s2.cli import main

        snapshot_id = create_snapshot(self.config, self.state)
        output = io.StringIO()
        warning = io.StringIO()
        target = self.root / "recovery"
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(warning):
            status = main(["extract-snapshot", snapshot_id, "--output", str(target),
                           "--state-dir", str(self.state)])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())["files"], [APPLETS])
        self.assertIn("does not restore Plasma", warning.getvalue())


if __name__ == "__main__":
    unittest.main()
