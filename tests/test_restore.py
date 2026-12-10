import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from p2s2.restore import (
    arm_restore, cancel_incomplete_preparation, cancel_prepared_restore, confirm_armed_restore,
    prepare_restore, release_completed_restore, resume_restore,
)
from p2s2.snapshot import SnapshotError, compare_snapshot, create_snapshot, verify_snapshot


APPLETS = "plasma-org.kde.plasma.desktop-appletsrc"


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / APPLETS).write_text("original\n")
        (self.config / "plasmarc").write_text("old appearance\n")
        self.state = self.root / "state"
        self.snapshot = create_snapshot(self.config, self.state)
        (self.config / APPLETS).write_text("changed\n")
        (self.config / "plasmarc").unlink()
        (self.config / "plasmashellrc").write_text("new settings\n")

    def test_restores_and_saves_reversible_backup(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        backup = resume_restore(self.state, operation, self.config)
        self.assertEqual(set(compare_snapshot(self.state, self.snapshot, self.config).values()),
                         {"unchanged"})
        metadata = verify_snapshot(self.state, backup)
        self.assertFalse(metadata["files"]["plasmarc"]["present"])
        self.assertEqual((self.state / backup / APPLETS).read_text(), "changed\n")
        self.assertEqual((self.state / backup / "plasmashellrc").read_text(), "new settings\n")
        (self.config / APPLETS).write_text("new user change\n")
        self.assertEqual(resume_restore(self.state, operation, self.config), backup)
        self.assertEqual((self.config / APPLETS).read_text(), "new user change\n")

    def test_rejects_changes_after_prepare(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        (self.config / APPLETS).write_text("changed again\n")
        with self.assertRaisesRegex(SnapshotError, "changed after"):
            resume_restore(self.state, operation, self.config)
        self.assertEqual((self.config / APPLETS).read_text(), "changed again\n")

    def test_refuses_symlink_and_corrupt_snapshot(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        (self.config / "plasmarc").symlink_to(self.root / "outside")
        with self.assertRaises(SnapshotError):
            resume_restore(self.state, operation, self.config)
        self.assertFalse((self.root / "outside").exists())
        (self.config / "plasmarc").unlink()
        (self.state / self.snapshot / APPLETS).write_text("corrupted\n")
        with self.assertRaisesRegex(SnapshotError, "integrity"):
            resume_restore(self.state, operation, self.config)

    def test_resumes_after_process_dies_mid_restore(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        script = """
import os, sys
from pathlib import Path
from p2s2.restore import resume_restore
original = os.replace
target = str(Path(sys.argv[3]) / sys.argv[4])
def interrupted(source, dest, *args, **kwargs):
    original(source, dest, *args, **kwargs)
    if str(dest) == target:
        os._exit(91)
os.replace = interrupted
resume_restore(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.state), operation, str(self.config), APPLETS],
            timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        self.assertEqual((self.config / APPLETS).read_text(), "original\n")
        self.assertTrue((self.config / "plasmashellrc").exists())
        with self.assertRaisesRegex(SnapshotError, "must be completed"):
            prepare_restore(self.state, self.snapshot, self.config)
        with self.assertRaisesRegex(SnapshotError, "only a prepared"):
            cancel_prepared_restore(self.state, operation)
        resume_restore(self.state, operation, self.config)
        self.assertEqual(set(compare_snapshot(self.state, self.snapshot, self.config).values()),
                         {"unchanged"})
        record = json.loads((self.state / "restore-transactions" / f"{operation}.json").read_text())
        self.assertEqual(record["status"], "completed")

    def test_prepared_transaction_blocks_another_until_cancelled(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        with self.assertRaisesRegex(SnapshotError, "must be completed"):
            prepare_restore(self.state, self.snapshot, self.config)
        cancel_prepared_restore(self.state, operation)
        with self.assertRaisesRegex(SnapshotError, "cancelled"):
            resume_restore(self.state, operation, self.config)
        prepare_restore(self.state, self.snapshot, self.config)

    def test_armed_transaction_allows_intentional_changes_then_restores(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        arm_restore(self.state, operation, self.config)
        (self.config / APPLETS).write_text("new operation\n")
        resume_restore(self.state, operation, self.config)
        self.assertEqual(set(compare_snapshot(self.state, self.snapshot, self.config).values()),
                         {"unchanged"})

    def test_confirmed_armed_transaction_never_restores(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        arm_restore(self.state, operation, self.config)
        (self.config / APPLETS).write_text("approved change\n")
        confirm_armed_restore(self.state, operation, self.config)
        with self.assertRaisesRegex(SnapshotError, "confirmed"):
            resume_restore(self.state, operation, self.config)
        self.assertEqual((self.config / APPLETS).read_text(), "approved change\n")

    def test_arm_refuses_unexpected_changes(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        (self.config / APPLETS).write_text("unexpected\n")
        with self.assertRaisesRegex(SnapshotError, "changed after"):
            arm_restore(self.state, operation, self.config)
        cancel_prepared_restore(self.state, operation)

    def test_arm_rechecks_snapshot_inventory(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        path = self.state / self.snapshot / "snapshot.json"
        metadata = json.loads(path.read_text())
        metadata["version"] = 1
        del metadata["files"]["plasmashellrc"]
        path.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(SnapshotError, "complete version 2"):
            arm_restore(self.state, operation, self.config)
        cancel_prepared_restore(self.state, operation)

    def test_rejects_snapshot_missing_version_two_inventory(self):
        metadata_path = self.state / self.snapshot / "snapshot.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["version"] = 1
        del metadata["files"]["plasmashellrc"]
        metadata_path.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(SnapshotError, "complete version 2"):
            prepare_restore(self.state, self.snapshot, self.config)

    def test_refuses_configuration_inside_snapshot_store(self):
        with self.assertRaisesRegex(SnapshotError, "must be separate"):
            prepare_restore(self.state, self.snapshot, self.state / self.snapshot)

    def test_transactions_in_different_stores_cannot_share_configuration(self):
        other = self.root / "other-state"
        other_snapshot = create_snapshot(self.config, other)
        operation = prepare_restore(self.state, self.snapshot, self.config)
        with self.assertRaisesRegex(SnapshotError, "owns this configuration"):
            prepare_restore(other, other_snapshot, self.config)
        cancel_prepared_restore(self.state, operation)
        other_operation = prepare_restore(other, other_snapshot, self.config)
        cancel_prepared_restore(other, other_operation)

    def test_completed_restore_releases_claim_after_interruption(self):
        other = self.root / "other-state"
        other_snapshot = create_snapshot(self.config, other)
        operation = prepare_restore(self.state, self.snapshot, self.config)
        with patch("p2s2.restore._release_claim", side_effect=SnapshotError("interrupted")):
            with self.assertRaisesRegex(SnapshotError, "interrupted"):
                resume_restore(self.state, operation, self.config)
        with self.assertRaisesRegex(SnapshotError, "owns this configuration"):
            prepare_restore(other, other_snapshot, self.config)
        (self.config / APPLETS).write_text("new user change\n")
        resume_restore(self.state, operation, self.config)
        self.assertEqual((self.config / APPLETS).read_text(), "new user change\n")
        other_operation = prepare_restore(other, other_snapshot, self.config)
        cancel_prepared_restore(other, other_operation)

    def test_interrupted_preparation_claim_blocks_other_stores(self):
        other = self.root / "other-state"
        other_snapshot = create_snapshot(self.config, other)
        script = """
import os, sys
from pathlib import Path
import p2s2.restore as restore
original = restore._write_record
def interrupted(path, record, *, replace):
    if path.parent.name == "restore-transactions" and path.suffix == ".json":
        os._exit(91)
    original(path, record, replace=replace)
restore._write_record = interrupted
restore.prepare_restore(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.state), self.snapshot, str(self.config)],
            timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        with self.assertRaisesRegex(SnapshotError, "owns this configuration"):
            prepare_restore(other, other_snapshot, self.config)
        claim = json.loads((self.config / ".p2s2-restore-claim").read_text())
        cancel_incomplete_preparation(self.state, claim["operation"], self.config)
        other_operation = prepare_restore(other, other_snapshot, self.config)
        cancel_prepared_restore(other, other_operation)

    def test_incomplete_preparation_cleanup_refuses_active_transaction(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        with self.assertRaisesRegex(SnapshotError, "not incomplete"):
            cancel_incomplete_preparation(self.state, operation, self.config)
        arm_restore(self.state, operation, self.config)
        resume_restore(self.state, operation, self.config)

    def test_incomplete_preparation_with_journal_is_cancelled(self):
        script = """
import os, sys
from pathlib import Path
import p2s2.restore as restore
original = restore._write_record
def interrupted(path, record, *, replace):
    if path.name == ".p2s2-restore-claim" and replace:
        os._exit(91)
    original(path, record, replace=replace)
restore._write_record = interrupted
restore.prepare_restore(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.state), self.snapshot, str(self.config)],
            timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        claim = json.loads((self.config / ".p2s2-restore-claim").read_text())
        operation = claim["operation"]
        cancel_incomplete_preparation(self.state, operation, self.config)
        with self.assertRaisesRegex(SnapshotError, "cancelled"):
            resume_restore(self.state, operation, self.config)
        next_operation = prepare_restore(self.state, self.snapshot, self.config)
        cancel_prepared_restore(self.state, next_operation)

    def test_completed_retry_does_not_release_another_stores_claim(self):
        operation = prepare_restore(self.state, self.snapshot, self.config)
        backup = resume_restore(self.state, operation, self.config)
        other = self.root / "other-state"
        other_snapshot = create_snapshot(self.config, other)
        other_operation = prepare_restore(other, other_snapshot, self.config)
        self.assertEqual(resume_restore(self.state, operation, self.config), backup)
        with self.assertRaisesRegex(SnapshotError, "owns this configuration"):
            prepare_restore(self.state, self.snapshot, self.config)
        cancel_prepared_restore(other, other_operation)

    def test_completed_restore_can_retain_claim_until_explicit_release(self):
        other = self.root / "other-state"
        other_snapshot = create_snapshot(self.config, other)
        operation = prepare_restore(self.state, self.snapshot, self.config)
        backup = resume_restore(self.state, operation, self.config, retain_claim=True)
        with self.assertRaisesRegex(SnapshotError, "owns this configuration"):
            prepare_restore(other, other_snapshot, self.config)
        self.assertEqual(
            resume_restore(self.state, operation, self.config, retain_claim=True), backup,
        )
        release_completed_restore(self.state, operation, self.config)
        other_operation = prepare_restore(other, other_snapshot, self.config)
        with self.assertRaisesRegex(SnapshotError, "does not own"):
            resume_restore(self.state, operation, self.config, retain_claim=True)
        cancel_prepared_restore(other, other_operation)

    def test_interruption_after_claim_activation_remains_cancellable(self):
        script = """
import os, sys
from pathlib import Path
import p2s2.restore as restore
original = restore._write_record
def interrupted(path, record, *, replace):
    original(path, record, replace=replace)
    if path.name == ".p2s2-restore-claim" and replace:
        os._exit(91)
restore._write_record = interrupted
restore.prepare_restore(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.state), self.snapshot, str(self.config)],
            timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 91)
        claim = json.loads((self.config / ".p2s2-restore-claim").read_text())
        self.assertEqual(claim["phase"], "active")
        cancel_prepared_restore(self.state, claim["operation"])
        next_operation = prepare_restore(self.state, self.snapshot, self.config)
        cancel_prepared_restore(self.state, next_operation)

    def test_terminal_cancel_and_confirm_retry_release_their_claim(self):
        for action in ("cancel", "confirm"):
            with self.subTest(action=action):
                operation = prepare_restore(self.state, self.snapshot, self.config)
                if action == "confirm":
                    arm_restore(self.state, operation, self.config)
                if action == "cancel":
                    finish = lambda: cancel_prepared_restore(self.state, operation)
                else:
                    finish = lambda: confirm_armed_restore(self.state, operation, self.config)
                with patch("p2s2.restore._release_claim", side_effect=SnapshotError("interrupted")):
                    with self.assertRaisesRegex(SnapshotError, "interrupted"):
                        finish()
                finish()
                next_operation = prepare_restore(self.state, self.snapshot, self.config)
                cancel_prepared_restore(self.state, next_operation)

    def test_directory_lock_blocks_concurrent_preparation(self):
        script = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(fd, fcntl.LOCK_EX)
print("READY", flush=True)
sys.stdin.read()
"""
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(self.config)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "READY")
            with self.assertRaisesRegex(SnapshotError, "configuration transaction is in progress"):
                prepare_restore(self.state, self.snapshot, self.config)
        finally:
            child.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
