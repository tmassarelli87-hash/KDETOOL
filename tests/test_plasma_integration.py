"""Opt-in integration test for a disposable Linux VM."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


RUNNER = r'''
import hashlib, json, os, re, select, subprocess, sys, time, zipfile
from pathlib import Path
from p2s2.import_script import (
    build_content_verification_script, build_import_script, build_verification_script,
)
from p2s2.plasma_process import PinnedPlasmaShell
from p2s2.preflight import PreflightError, inspect_live_screen
from p2s2.restore import prepare_restore, resume_restore
from p2s2.snapshot import compare_snapshot, create_snapshot
from p2s2.vm_import import start_vm_import
from p2s2.vm_panel_recovery import remove_vm_marked_panel
from p2s2.inspect import InspectionError
from p2s2.vm_snapshot import create_vm_stopped_snapshot
from p2s2.vm_desktop_watchdog import (
    recover_crashed_vm_watchdog, start_supervised_vm_desktop_watchdog, start_vm_desktop_watchdog,
)
from p2s2.vm_packages import activate_vm_packages, install_vm_packages, rollback_vm_packages

root = Path(os.environ["XDG_RUNTIME_DIR"])
children = []
def stop_shell(shell):
    with PinnedPlasmaShell.open_current(Path(os.environ["XDG_CONFIG_HOME"])) as pinned:
        if pinned.pid != shell.pid:
            raise RuntimeError("D-Bus shell is not the isolated test process")
        pinned.stop()
    if shell.wait(timeout=30) != 0:
        raise RuntimeError("plasmashell did not shut down cleanly")

with open(root / "desktop.log", "w+") as log:
    try:
        plugin_id = "example.p2s2.integration"
        package = root / "integration.plasmoid"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("metadata.json", json.dumps({
                "KPackageStructure": "Plasma/Applet",
                "KPlugin": {"Id": plugin_id, "Name": "P2S2 integration", "Version": "1.0"},
                "X-Plasma-API-Minimum-Version": "6.0",
            }))
            archive.writestr("contents/ui/main.qml", "import QtQuick\nItem {}\n")
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        installation = install_vm_packages({plugin_id: package}, {plugin_id: digest})
        active_packages = activate_vm_packages(installation)
        kwin = subprocess.Popen(
            ["kwin_wayland", "--virtual", "--width", "1024", "--height", "768",
             "--no-lockscreen", "--no-global-shortcuts", "--no-kactivities", "--socket", "p2s2-test"],
            stdout=log, stderr=subprocess.STDOUT)
        children.append(kwin)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not (root / "p2s2-test").exists() and kwin.poll() is None:
            time.sleep(.25)
        if not (root / "p2s2-test").exists():
            raise RuntimeError("virtual compositor failed")
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        ready = False
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                check = subprocess.run(
                    ["qdbus6", "org.kde.plasmashell", "/PlasmaShell", "org.freedesktop.DBus.Peer.Ping"],
                    capture_output=True, timeout=5)
                if check.returncode == 0:
                    ready = True
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        if not ready:
            log.flush()
            details = Path(log.name).read_text(encoding="utf-8", errors="replace")[-4000:]
            raise RuntimeError("isolated plasmashell did not start: " + details)
        base = ["qdbus6", "org.kde.plasmashell", "/PlasmaShell", "org.kde.PlasmaShell.evaluateScript"]
        probe = subprocess.run(base + [
            'var g=screenGeometry(0); print("P2S2_GEOM:"+JSON.stringify({w:g.width,h:g.height}));'
        ], capture_output=True, text=True, timeout=30, check=True)
        match = re.search(r"P2S2_GEOM:(\{[^\n]*\})", probe.stdout)
        if not match:
            raise RuntimeError("cannot read virtual screen geometry: " + probe.stdout)
        geometry = json.loads(match.group(1))
        observed = inspect_live_screen(
            Path(os.environ["XDG_CONFIG_HOME"]), 0, geometry["w"], geometry["h"],
            {"org.kde.plasma.digitalclock"},
        )
        if (observed["width"], observed["height"]) != (geometry["w"], geometry["h"]):
            raise RuntimeError("live screen observation does not match Plasma")
        for screen, width, plugins in (
            (0, geometry["w"] + 1, {"org.kde.plasma.digitalclock"}),
            (0, geometry["w"], {"example.nonexistent.widget"}),
            (999, geometry["w"], {"org.kde.plasma.digitalclock"}),
        ):
            try:
                inspect_live_screen(Path(os.environ["XDG_CONFIG_HOME"]), screen, width,
                                    geometry["h"], plugins)
            except PreflightError:
                pass
            else:
                raise RuntimeError("live screen check accepted invalid inputs")
        value = '"; print("INJECTED"); //'
        manifest = {
            "schema_version": "1.0",
            "panel": {"location": "bottom", "alignment": "center", "length_mode": "fit_content",
                      "thickness": 40, "floating": True, "opacity": "adaptive",
                      "min_length": 480, "max_length": 520, "offset": 12},
            "widgets": [{"order": 0, "plugin_id": "org.kde.plasma.digitalclock",
                         "min_width_hint": 50, "config": {"General": {
                             "p2s2Test": value, "empty": "", "sentinel": "__P2S2_MISSING__",
                             "Nested": {"text": "nested"},
                         }}}],
        }
        script = build_import_script(manifest, [0], screen=0, width=geometry["w"], height=geometry["h"])
        result = subprocess.run(base + [script], capture_output=True, text=True, timeout=30)
        marker = re.search(r"P2S2_IMPORT:(\{[^\n]*\})", result.stdout)
        if result.returncode or not marker:
            raise RuntimeError("import failed: " + result.stdout + result.stderr)
        if "\nINJECTED\n" in result.stdout:
            raise RuntimeError("configuration was executed as script")
        panel_id = json.loads(marker.group(1))["panel_id"]
        verify_script = build_verification_script(panel_id, 0, ["org.kde.plasma.digitalclock"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            verified = subprocess.run(base + [verify_script], capture_output=True, text=True, timeout=30)
            if verified.returncode == 0 and "P2S2_SCREEN_AND_WIDGETS_VERIFIED:" in verified.stdout:
                break
            time.sleep(.5)
        else:
            raise RuntimeError("panel verification failed: " + verified.stdout + verified.stderr)
        details = subprocess.run(base + [
            'var p=panelById(' + str(panel_id) +
            '); var w=p.widgets()[0]; w.currentConfigGroup=["General"];'
            'print("P2S2_DETAILS:"+JSON.stringify({location:p.location,alignment:p.alignment,'
            'lengthMode:p.lengthMode,opacity:p.opacity,floating:p.floating,height:p.height,'
            'minimumLength:p.minimumLength,maximumLength:p.maximumLength,offset:p.offset,'
            'config:w.readConfig("p2s2Test","")}));'
        ], capture_output=True, text=True, timeout=30, check=True)
        match = re.search(r"P2S2_DETAILS:(\{[^\n]*\})", details.stdout)
        expected = {"location": "bottom", "alignment": "center", "lengthMode": "fit",
                    "opacity": "adaptive", "floating": True, "height": 40,
                    "minimumLength": 480, "maximumLength": 520, "offset": 12,
                    "config": value}
        if not match or json.loads(match.group(1)) != expected:
            raise RuntimeError("panel properties or widget configuration did not round-trip: " + details.stdout)
        transaction_marker = "e" * 32
        marked = build_import_script(
            manifest, [0], screen=0, width=geometry["w"], height=geometry["h"],
            transaction_marker=transaction_marker,
        )
        result = subprocess.run(base + [marked], capture_output=True, text=True, timeout=30)
        match = re.search(r"P2S2_IMPORT:(\{[^\n]*\})", result.stdout)
        if result.returncode or not match:
            raise RuntimeError("marked import failed: " + result.stdout + result.stderr)
        marked_payload = json.loads(match.group(1))
        marked_id = marked_payload["panel_id"]
        recovery_args = {
            "panel_id": marked_id, "screen": 0, "panel": manifest["panel"],
            "widgets": manifest["widgets"], "widget_ids": marked_payload["widget_ids"],
        }
        marked_verify = build_content_verification_script(**recovery_args)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            verified = subprocess.run(base + [marked_verify], capture_output=True, text=True, timeout=30)
            if verified.returncode == 0 and "P2S2_CONTENT_VERIFIED:" in verified.stdout:
                break
            time.sleep(.5)
        else:
            raise RuntimeError("marked panel did not reach expected state: " + verified.stdout)
        try:
            remove_vm_marked_panel(Path(os.environ["XDG_CONFIG_HOME"]), "f" * 32, **recovery_args)
        except InspectionError:
            pass
        else:
            raise RuntimeError("missing marker did not prevent removal")
        alter = ('var p=panelById(' + str(marked_id) +
                 '); p.location="top"; print("P2S2_EDITED");')
        changed = subprocess.run(base + [alter], capture_output=True, text=True, timeout=30)
        if changed.returncode or "P2S2_EDITED" not in changed.stdout:
            raise RuntimeError("could not edit marked panel")
        try:
            remove_vm_marked_panel(Path(os.environ["XDG_CONFIG_HOME"]), transaction_marker, **recovery_args)
        except InspectionError:
            pass
        else:
            raise RuntimeError("changed panel did not prevent removal")
        restore = ('var p=panelById(' + str(marked_id) +
                   '); if (!p) throw Error("changed panel was removed");'
                   'p.location="bottom"; print("P2S2_EDIT_REVERTED");')
        changed = subprocess.run(base + [restore], capture_output=True, text=True, timeout=30)
        if changed.returncode or "P2S2_EDIT_REVERTED" not in changed.stdout:
            raise RuntimeError("could not restore marked panel after edit")
        set_duplicate = (
            'var p=panelById(' + str(panel_id) + '); p.currentConfigGroup=["P2S2_Transaction"];'
            'p.writeConfig("marker","' + transaction_marker + '"); print("P2S2_DUPLICATE_SET");'
        )
        result = subprocess.run(base + [set_duplicate], capture_output=True, text=True, timeout=30)
        if result.returncode or "P2S2_DUPLICATE_SET" not in result.stdout:
            raise RuntimeError("could not set duplicate marker")
        try:
            remove_vm_marked_panel(Path(os.environ["XDG_CONFIG_HOME"]), transaction_marker, **recovery_args)
        except InspectionError:
            pass
        else:
            raise RuntimeError("duplicate marker did not prevent removal")
        clear_duplicate = (
            'var p=panelById(' + str(panel_id) + '); if (!p || !panelById(' + str(marked_id) +
            ')) throw Error("panel removed despite duplicate marker");'
            'p.currentConfigGroup=["P2S2_Transaction"]; p.writeConfig("marker","");'
            'print("P2S2_DUPLICATE_CLEARED");'
        )
        result = subprocess.run(base + [clear_duplicate], capture_output=True, text=True, timeout=30)
        if result.returncode or "P2S2_DUPLICATE_CLEARED" not in result.stdout:
            raise RuntimeError("duplicate marker recovery verification failed: " + result.stdout)
        controller_script = r"""
import json, sys, time
from pathlib import Path
from p2s2.vm_panel_watchdog import start_vm_panel_watchdog
payload = json.load(sys.stdin)
guard, receipt = start_vm_panel_watchdog(
    Path(sys.argv[1]), Path(sys.argv[2]), payload["marker"],
    timeout=30, **payload["recovery_args"]
)
print("READY " + str(guard.log_path), flush=True)
time.sleep(60)
"""
        controller = subprocess.Popen(
            [sys.executable, "-c", controller_script, str(root / "panel-watchdog-state"),
             os.environ["XDG_CONFIG_HOME"]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            json.dump({"marker": transaction_marker, "recovery_args": recovery_args}, controller.stdin)
            controller.stdin.close()
            controller.stdin = None
            ready, _, _ = select.select([controller.stdout], [], [], 40)
            response = controller.stdout.readline().strip() if ready else ""
            if not response.startswith("READY "):
                raise RuntimeError("marked-panel controller did not arm: " + response)
            guard_log = Path(response.removeprefix("READY "))
            controller.kill()
            controller.communicate(timeout=10)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                status = guard_log.read_text()
                if "VM panel watchdog error:" in status:
                    raise RuntimeError("marked-panel watchdog failed: " + status)
                if f"VM marked panel {marked_id} removed." in status:
                    break
                time.sleep(.25)
            else:
                raise RuntimeError("marked-panel watchdog did not recover after controller death")
        finally:
            if controller.poll() is None:
                controller.kill()
                controller.communicate(timeout=10)
        result = subprocess.run(base + [
            'if (!panelById(' + str(panel_id) + ') || panelById(' + str(marked_id) +
            ')) throw Error("incorrect recovery"); print("P2S2_RECOVERY_VERIFIED");'
        ], capture_output=True, text=True, timeout=30)
        if result.returncode or "P2S2_RECOVERY_VERIFIED" not in result.stdout:
            raise RuntimeError("marked recovery modified the wrong panel: " + result.stdout)
        cleanup = ('var p=panelById(' + str(panel_id) +
                   '); if (!p) throw Error("missing panel"); p.remove(); print("P2S2_CLEANED");')
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("test panel was not removed")
        manifest["panel"]["location"] = "left"
        manifest["widgets"][0]["min_height_hint"] = 50
        vertical = build_import_script(manifest, [0], screen=0,
                                       width=geometry["w"], height=geometry["h"])
        result = subprocess.run(base + [vertical], capture_output=True, text=True, timeout=30)
        marker = re.search(r"P2S2_IMPORT:(\{[^\n]*\})", result.stdout)
        if result.returncode or not marker:
            raise RuntimeError("vertical import failed: " + result.stdout + result.stderr)
        panel_id = json.loads(marker.group(1))["panel_id"]
        verify_script = build_verification_script(panel_id, 0, ["org.kde.plasma.digitalclock"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            verified = subprocess.run(base + [verify_script], capture_output=True, text=True, timeout=30)
            if verified.returncode == 0 and "P2S2_SCREEN_AND_WIDGETS_VERIFIED:" in verified.stdout:
                break
            time.sleep(.5)
        else:
            raise RuntimeError("vertical verification failed: " + verified.stdout + verified.stderr)
        details = subprocess.run(base + [
            'var p=panelById(' + str(panel_id) +
            '); print("P2S2_VERTICAL:"+JSON.stringify({location:p.location,height:p.height}));'
        ], capture_output=True, text=True, timeout=30, check=True)
        match = re.search(r"P2S2_VERTICAL:(\{[^\n]*\})", details.stdout)
        if not match or json.loads(match.group(1)) != {"location": "left", "height": 40}:
            raise RuntimeError("vertical panel properties did not round-trip: " + details.stdout)
        cleanup = ('var p=panelById(' + str(panel_id) +
                   '); if (!p) throw Error("missing panel"); p.remove(); print("P2S2_CLEANED");')
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("vertical panel was not removed")
        manifest["panel"]["location"] = "bottom"
        script = build_import_script(manifest, [0], screen=0,
                                     width=geometry["w"], height=geometry["h"])
        result = subprocess.run(base + [script], capture_output=True, text=True, timeout=30)
        marker = re.search(r"P2S2_IMPORT:(\{[^\n]*\})", result.stdout)
        if result.returncode or not marker:
            raise RuntimeError("pre-shutdown import failed: " + result.stdout + result.stderr)
        panel_id = json.loads(marker.group(1))["panel_id"]
        stop_shell(shell)
        config_path = Path(os.environ["XDG_CONFIG_HOME"]) / "plasma-org.kde.plasma.desktop-appletsrc"
        if not config_path.exists():
            raise RuntimeError("clean shutdown did not save applet configuration")
        state_dir = root / "snapshots"
        snapshot_id = create_snapshot(config_path.parent, state_dir)
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        details_script = (
            'var p=panelById(' + str(panel_id) +
            '); if (!p || p.widgets().length !== 1) throw Error("panel not restored");'
            'var w=p.widgets()[0]; w.currentConfigGroup=["General"];'
            'print("P2S2_RESTART:"+JSON.stringify({location:p.location,'
            'config:w.readConfig("p2s2Test","")}));'
        )
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                if details.returncode == 0 and match:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("panel did not return after clean shell restart")
        if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
            raise RuntimeError("panel settings were not saved on shutdown: " + details.stdout)
        cleanup = ('var p=panelById(' + str(panel_id) +
                   '); if (!p) throw Error("missing panel"); p.remove(); print("P2S2_CLEANED");')
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("restarted panel was not removed")
        stop_shell(shell)
        if compare_snapshot(state_dir, snapshot_id, config_path.parent)[config_path.name] != "modified":
            raise RuntimeError("panel removal was not saved before recovery")
        operation = prepare_restore(state_dir, snapshot_id, config_path.parent)
        crash_runner = r"""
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
        crashed = subprocess.run(
            [sys.executable, "-c", crash_runner, str(state_dir), operation,
             str(config_path.parent), config_path.name], timeout=30
        )
        if crashed.returncode != 91:
            raise RuntimeError("restore interruption did not occur as expected")
        resume_restore(state_dir, operation, config_path.parent)
        if set(compare_snapshot(state_dir, snapshot_id, config_path.parent).values()) != {"unchanged"}:
            raise RuntimeError("isolated configuration did not match snapshot after recovery")
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                if details.returncode == 0 and match:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("panel did not return after isolated file recovery")
        if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
            raise RuntimeError("recovered panel settings did not match: " + details.stdout)
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("recovered panel was not removed")
        stop_shell(shell)
        operation = prepare_restore(state_dir, snapshot_id, config_path.parent)
        controller_script = r"""
import sys, time
from pathlib import Path
from p2s2.restore_watchdog import start_restore_watchdog
guard = start_restore_watchdog(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), 30)
print("READY", flush=True)
time.sleep(60)
"""
        controller = subprocess.Popen(
            [sys.executable, "-c", controller_script, str(state_dir), operation,
             str(config_path.parent)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        try:
            if controller.stdout.readline().strip() != "READY":
                raise RuntimeError("restore watchdog did not start")
            controller.kill()
            controller.communicate(timeout=10)
            record_path = state_dir / "restore-transactions" / (operation + ".json")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if json.loads(record_path.read_text())["status"] == "completed":
                    break
                time.sleep(.1)
            else:
                raise RuntimeError("restore watchdog did not complete after controller death")
        finally:
            if controller.poll() is None:
                controller.kill()
                controller.communicate(timeout=10)
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                if details.returncode == 0 and match:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("panel did not return after watchdog recovery")
        if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
            raise RuntimeError("watchdog-restored panel settings did not match: " + details.stdout)
        snapshot_controller_script = r"""
import sys, time
from pathlib import Path
from p2s2.plasma_process import PinnedPlasmaShell
from p2s2.vm_snapshot import _start_snapshot_watchdog
with PinnedPlasmaShell.open_current(Path(sys.argv[2])) as shell:
    guard = _start_snapshot_watchdog(Path(sys.argv[1]), Path(sys.argv[2]), shell, 30)
    shell.stop()
    print("READY " + str(guard.log_path), flush=True)
    time.sleep(60)
"""
        controller = subprocess.Popen(
            [sys.executable, "-c", snapshot_controller_script, str(state_dir), str(config_path.parent)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ready, _, _ = select.select([controller.stdout], [], [], 40)
            response = controller.stdout.readline().strip() if ready else ""
            if not response.startswith("READY "):
                raise RuntimeError("snapshot controller failed to stop Plasma: " + response)
            if shell.wait(timeout=30) != 0:
                raise RuntimeError("snapshot controller did not stop the original shell cleanly")
            snapshot_log = Path(response.removeprefix("READY "))
            controller.kill()
            controller.communicate(timeout=10)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                status = snapshot_log.read_text()
                if "VM snapshot watchdog error:" in status:
                    raise RuntimeError("snapshot watchdog failed: " + status)
                if "VM Plasma restarted after snapshot." in status:
                    break
                time.sleep(.25)
            else:
                raise RuntimeError("snapshot watchdog did not restart Plasma after controller death")
        finally:
            if controller.poll() is None:
                controller.kill()
                controller.communicate(timeout=10)
        with PinnedPlasmaShell.open_current(config_path.parent) as restarted:
            restarted.stop()
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                if details.returncode == 0 and "P2S2_RESTART:" in details.stdout:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("shell did not return after snapshot watchdog test")
        import_snapshot = create_vm_stopped_snapshot(config_path.parent, state_dir)
        if shell.wait(timeout=30) != 0:
            raise RuntimeError("snapshot did not stop the original shell cleanly")
        with PinnedPlasmaShell.open_current(config_path.parent) as restarted:
            restarted.stop()
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                if details.returncode == 0 and "P2S2_RESTART:" in details.stdout:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("shell did not return after guarded snapshot")
        import_manifest = {
            **manifest,
            "widgets": manifest["widgets"] + [
                {"order": 1, "plugin_id": "org.kde.plasma.digitalclock", "min_width_hint": 50,
                 "config": {"General": {"p2s2Test": "different instance"}}},
                {"order": 2, "plugin_id": plugin_id, "min_width_hint": 50, "config": {}},
            ],
        }
        pending = start_vm_import(
            import_manifest, state_dir=state_dir, snapshot_id=import_snapshot,
            config_dir=config_path.parent, screen=0, width=geometry["w"], height=geometry["h"],
            approved_plugins={"org.kde.plasma.digitalclock", plugin_id}, timeout=60,
        )
        if pending.panel_id == panel_id or pending.omitted_orders or len(pending.widget_ids) != 3:
            raise RuntimeError("VM import returned an unexpected panel or omissions")
        bad_verify = build_content_verification_script(
            pending.panel_id, 0, import_manifest["panel"],
            [import_manifest["widgets"][1], import_manifest["widgets"][0], import_manifest["widgets"][2]],
            [pending.widget_ids[1], pending.widget_ids[0], pending.widget_ids[2]],
        )
        mismatch = subprocess.run(base + [bad_verify], capture_output=True, text=True, timeout=30)
        if ("P2S2_CONTENT_VERIFIED:" in mismatch.stdout
                or "Widget order mismatch" not in mismatch.stdout + mismatch.stderr):
            raise RuntimeError("incorrect widget order was not detected: "
                               + mismatch.stdout + mismatch.stderr)
        incorrect_widgets = [
            import_manifest["widgets"][0],
            {**import_manifest["widgets"][1], "config": {"General": {"p2s2Test": "incorrect"}}},
            import_manifest["widgets"][2],
        ]
        bad_verify = build_content_verification_script(
            pending.panel_id, 0, import_manifest["panel"], incorrect_widgets, pending.widget_ids,
        )
        mismatch = subprocess.run(base + [bad_verify], capture_output=True, text=True, timeout=30)
        if ("P2S2_CONTENT_VERIFIED:" in mismatch.stdout
                or "Widget configuration mismatch" not in mismatch.stdout + mismatch.stderr):
            raise RuntimeError("incorrect widget configuration was not detected: "
                               + mismatch.stdout + mismatch.stderr)
        missing_widgets = [
            {**import_manifest["widgets"][0], "config": {"General": {"notWritten": ""}}},
            import_manifest["widgets"][1],
            import_manifest["widgets"][2],
        ]
        bad_verify = build_content_verification_script(
            pending.panel_id, 0, import_manifest["panel"], missing_widgets, pending.widget_ids,
        )
        mismatch = subprocess.run(base + [bad_verify], capture_output=True, text=True, timeout=30)
        if ("P2S2_CONTENT_VERIFIED:" in mismatch.stdout
                or "Widget configuration mismatch" not in mismatch.stdout + mismatch.stderr):
            raise RuntimeError("missing empty configuration was not detected: "
                               + mismatch.stdout + mismatch.stderr)
        bad_verify = build_content_verification_script(
            pending.panel_id, 0, {**import_manifest["panel"], "location": "top"},
            import_manifest["widgets"], pending.widget_ids,
        )
        mismatch = subprocess.run(base + [bad_verify], capture_output=True, text=True, timeout=30)
        if ("P2S2_CONTENT_VERIFIED:" in mismatch.stdout
                or "Panel property mismatch" not in mismatch.stdout + mismatch.stderr):
            raise RuntimeError("incorrect panel property was not detected: "
                               + mismatch.stdout + mismatch.stderr)
        pending.watchdog.confirm()
        remove_imported = (
            'var p=panelById(' + str(pending.panel_id) +
            '); if (!p) throw Error("missing imported panel"); p.remove(); print("P2S2_CLEANED");'
        )
        removed = subprocess.run(base + [remove_imported], capture_output=True, text=True,
                                 timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("confirmed VM import was not removed")
        stop_shell(shell)
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                if details.returncode == 0 and "P2S2_RESTART:" in details.stdout:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("shell did not restart after confirmed import cleanup")
        operation = prepare_restore(state_dir, snapshot_id, config_path.parent)
        supervised = start_supervised_vm_desktop_watchdog(state_dir, operation, config_path.parent, 30)
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("failed to remove panel before supervised watchdog crash")
        supervised.process.kill()
        if supervised.wait() != "recovered":
            raise RuntimeError("supervisor did not recover after watchdog crash")
        if shell.wait(timeout=30) != 0:
            raise RuntimeError("supervisor did not stop the original shell")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                if details.returncode == 0 and match:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("supervisor did not restart the recovered panel")
        if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
            raise RuntimeError("supervisor restored incorrect panel settings")
        with PinnedPlasmaShell.open_current(config_path.parent) as monitored_shell:
            monitored_shell.stop()
        shell = subprocess.Popen(["plasmashell", "--no-respawn"], stdout=log, stderr=subprocess.STDOUT)
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                if details.returncode == 0 and "P2S2_RESTART:" in details.stdout:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("shell did not restart after supervised recovery")
        operation = prepare_restore(state_dir, snapshot_id, config_path.parent)
        crashed_guard = start_vm_desktop_watchdog(state_dir, operation, config_path.parent, 30)
        removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
        if "P2S2_CLEANED" not in removed.stdout:
            raise RuntimeError("failed to remove panel before watchdog crash")
        crashed_guard.process.kill()
        crashed_guard.process.wait(timeout=10)
        backup, restarted_shell = recover_crashed_vm_watchdog(crashed_guard)
        if shell.wait(timeout=30) != 0 or not backup:
            raise RuntimeError("crashed-watchdog recovery did not stop the original shell")
        shell = restarted_shell
        children.append(shell)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and shell.poll() is None:
            try:
                details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                if details.returncode == 0 and match:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("panel did not return after watchdog crash recovery")
        if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
            raise RuntimeError("crashed-watchdog recovery did not restore panel")
        operation = prepare_restore(state_dir, snapshot_id, config_path.parent)
        desktop_controller = r"""
import json, sys, time
from pathlib import Path
from p2s2.vm_desktop_watchdog import start_supervised_vm_desktop_watchdog
guard = start_supervised_vm_desktop_watchdog(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), 30)
print("READY " + json.dumps({"watchdog": str(guard.log_path), "monitor": str(guard.monitor_log_path)}), flush=True)
time.sleep(60)
"""
        controller = subprocess.Popen(
            [sys.executable, "-c", desktop_controller, str(state_dir), operation,
             str(config_path.parent)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        try:
            ready, _, _ = select.select([controller.stdout], [], [], 30)
            response = controller.stdout.readline().strip() if ready else ""
            if not response.startswith("READY "):
                if controller.poll() is not None:
                    _, error = controller.communicate(timeout=10)
                else:
                    error = "controller did not report readiness"
                raise RuntimeError("desktop watchdog did not start: " + error)
            logs = json.loads(response.removeprefix("READY "))
            watchdog_log, monitor_log = Path(logs["watchdog"]), Path(logs["monitor"])
            removed = subprocess.run(base + [cleanup], capture_output=True, text=True, timeout=30, check=True)
            if "P2S2_CLEANED" not in removed.stdout:
                raise RuntimeError("failed to remove panel before watchdog rollback")
            controller.kill()
            controller.communicate(timeout=10)
            if shell.wait(timeout=45) != 0:
                raise RuntimeError("desktop watchdog did not stop the shell cleanly")
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                status = watchdog_log.read_text()
                if "VM desktop watchdog error:" in status:
                    raise RuntimeError("desktop watchdog failed: " + status)
                monitor_status = monitor_log.read_text()
                if "VM desktop watchdog error:" in monitor_status:
                    raise RuntimeError("desktop monitor failed: " + monitor_status)
                if ("VM Plasma restarted after recovery" not in status
                        or "VM watchdog completed recovery" not in monitor_status):
                    time.sleep(.25)
                    continue
                try:
                    details = subprocess.run(base + [details_script], capture_output=True, text=True, timeout=10)
                    match = re.search(r"P2S2_RESTART:(\{[^\n]*\})", details.stdout)
                    if details.returncode == 0 and match:
                        break
                except subprocess.TimeoutExpired:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("desktop watchdog did not restart recovered Plasma")
            if json.loads(match.group(1)) != {"location": "bottom", "config": value}:
                raise RuntimeError("desktop watchdog recovery did not restore panel")
            with PinnedPlasmaShell.open_current(config_path.parent) as restarted:
                if restarted.pid == shell.pid:
                    raise RuntimeError("desktop watchdog did not restart the shell")
                restarted.stop()
            quarantine = rollback_vm_packages(active_packages)
            if active_packages.root.exists() or not (quarantine / plugin_id / "metadata.json").is_file():
                raise RuntimeError("VM package rollback did not preserve the installed package")
        finally:
            if controller.poll() is None:
                controller.kill()
                controller.communicate(timeout=10)
        print("P2S2_VM_OK")
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        print("INTEGRATION FAILURE:", str(exc), flush=True)
        sys.exit(1)
    finally:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
        for process in reversed(children):
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
'''


class PlasmaIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("P2S2_RUN_PLASMA_VM_TEST") == "1",
                         "requires explicit opt-in in a disposable VM")
    def test_import_script_in_isolated_desktop(self):
        virtualization = subprocess.run(
            ["systemd-detect-virt", "--vm"], capture_output=True, text=True, check=False
        )
        self.assertEqual(virtualization.returncode, 0, "run only inside a disposable VM")
        with tempfile.TemporaryDirectory(prefix="p2s2-vm-plasma-") as temp:
            root = Path(temp)
            env = os.environ.copy()
            for key in ("WAYLAND_DISPLAY", "DISPLAY", "SESSION_MANAGER",
                        "DBUS_SESSION_BUS_ADDRESS", "KDE_FULL_SESSION"):
                env.pop(key, None)
            for key, name in (("HOME", "home"), ("XDG_RUNTIME_DIR", "run"),
                              ("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                              ("XDG_CACHE_HOME", "cache")):
                directory = root / name
                directory.mkdir(mode=0o700)
                env[key] = str(directory)
            env.update({
                "QT_QPA_PLATFORM": "wayland", "LIBGL_ALWAYS_SOFTWARE": "1",
                "QT_QUICK_BACKEND": "software", "XDG_SESSION_TYPE": "wayland",
                "XDG_CURRENT_DESKTOP": "KDE", "WAYLAND_DISPLAY": "p2s2-test",
                "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
            })
            result = subprocess.run(
                ["dbus-run-session", "--", sys.executable, "-c", RUNNER],
                env=env, capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-4000:])
            self.assertIn("P2S2_VM_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
