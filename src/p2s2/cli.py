"""Command-line entry point for the P2S2 exporter prototype."""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import sys
import time
import zipfile
from pathlib import Path

from .exporter import ExportError, export_archive
from .import_script import validate_import_plan
from .inspect import InspectionError, inspect_manifest, read_manifest
from .package_audit import audit_widget_packages
from .preflight import PreflightError, inspect_live_screen, inspect_plasma_service
from .snapshot import SnapshotError, compare_snapshot, create_snapshot, extract_snapshot, verify_snapshot
from .watchdog import start_recovery_watchdog


def _size_hint(value: str) -> tuple[int, int]:
    parts = value.split("=")
    if len(parts) != 2 or not all(part.isascii() and part.isdecimal() for part in parts):
        raise argparse.ArgumentTypeError("size hint must be ORDER=PIXELS")
    try:
        order, width = map(int, parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("size hint contains an invalid integer") from exc
    if width <= 0:
        raise argparse.ArgumentTypeError("size hint must be positive")
    return order, width


def _widget_package(value: str) -> tuple[str, Path]:
    plugin_id, separator, path = value.partition("=")
    if not separator or not plugin_id or not path:
        raise argparse.ArgumentTypeError("widget package must be PLUGIN_ID=PATH")
    return plugin_id, Path(path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="p2s2")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("gui", help="open the graphical exporter and read-only inspector")
    export = subparsers.add_parser("export", help="export a panel to .plasmapanel")
    export.add_argument("config", type=Path, help="path to plasma appletsrc")
    export.add_argument("--containment", required=True, help="panel containment ID")
    export.add_argument("--output", required=True, type=Path, help="output archive")
    export.add_argument("--plasma-version", default="6.x")
    export.add_argument("--display-width", type=int)
    export.add_argument("--display-height", type=int)
    export.add_argument("--display-scale", type=float)
    export.add_argument("--kconfig-helper", type=Path, help="path to native KConfig reader")
    export.add_argument("--plasma-shell-config", type=Path, help="path to plasmashellrc")
    inspect = subparsers.add_parser("inspect", help="audit an archive without changing Plasma")
    inspect.add_argument("archive", type=Path, help="input .plasmapanel archive")
    inspect.add_argument("--target-width", type=int, required=True, help="logical screen width")
    inspect.add_argument("--target-height", type=int, required=True, help="logical screen height")
    inspect.add_argument("--widget-width", type=_size_hint, action="append", default=[],
                         metavar="ORDER=PIXELS",
                         help="estimated minimum width for a widget order (repeatable)")
    inspect.add_argument("--widget-height", type=_size_hint, action="append", default=[],
                         metavar="ORDER=PIXELS",
                         help="estimated minimum height for a widget order (repeatable)")
    inspect.add_argument("--approve-widget", action="append", default=[], metavar="PLUGIN_ID",
                         help="preview explicit approval of a widget (repeatable)")
    inspect.add_argument("--widget-package", type=_widget_package, action="append", default=[],
                         metavar="PLUGIN_ID=PATH",
                         help="audit a local widget archive without installing it")
    inspect.add_argument("--check-import", action="store_true",
                         help="validate the VM import plan without modifying Plasma")
    inspect.add_argument("--screen", type=int,
                         help="proposed target screen for --check-import")
    inspect.add_argument("--live-screen-check", action="store_true",
                         help="also read the target screen and widget types from running Plasma")
    snapshot = subparsers.add_parser("snapshot", help="capture Plasma config without changing it")
    snapshot.add_argument("--config-dir", type=Path, default=Path(os.environ.get(
        "XDG_CONFIG_HOME", Path.home() / ".config"
    )))
    snapshot.add_argument("--state-dir", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state"
    )) / "p2s2" / "snapshots")
    verify = subparsers.add_parser("verify-snapshot", help="check a snapshot's integrity")
    verify.add_argument("snapshot_id")
    verify.add_argument("--state-dir", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state"
    )) / "p2s2" / "snapshots")
    compare = subparsers.add_parser("compare-snapshot", help="compare a snapshot with current config")
    compare.add_argument("snapshot_id")
    compare.add_argument("--config-dir", type=Path, default=Path(os.environ.get(
        "XDG_CONFIG_HOME", Path.home() / ".config"
    )))
    compare.add_argument("--state-dir", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state"
    )) / "p2s2" / "snapshots")
    extract = subparsers.add_parser("extract-snapshot", help="extract a snapshot without overwriting files")
    extract.add_argument("snapshot_id")
    extract.add_argument("--output", required=True, type=Path, help="new directory for recovery files")
    extract.add_argument("--state-dir", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state"
    )) / "p2s2" / "snapshots")
    watch = subparsers.add_parser(
        "watch-snapshot", help="extract recovery files on timeout or controller exit"
    )
    watch.add_argument("snapshot_id")
    watch.add_argument("--output", required=True, type=Path, help="new recovery directory")
    watch.add_argument("--timeout", type=float, required=True, help="countdown in seconds")
    watch.add_argument("--gui", action="store_true", help="show a graphical countdown")
    watch.add_argument("--state-dir", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state"
    )) / "p2s2" / "snapshots")
    subparsers.add_parser("recovery-preflight", help="inspect Plasma service without changing it")
    return parser


def _watch_snapshot(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        raise SnapshotError("watch-snapshot requires an interactive terminal")
    guard = start_recovery_watchdog(args.state_dir, args.snapshot_id, args.output, args.timeout)
    print(
        f"Type CONFIRM and press Enter within {args.timeout:g} seconds to cancel extraction.\n"
        f"On timeout or exit, recovery files are extracted to {args.output}; "
        f"Plasma is not restored.\nWatchdog log: {guard.log_path}",
        flush=True,
    )
    deadline = guard.deadline
    displayed = None
    try:
        while guard.process.poll() is None:
            remaining = max(0.0, deadline - time.monotonic())
            seconds = math.ceil(remaining)
            if seconds != displayed:
                print(f"\rTime remaining: {seconds}s  ", end="", file=sys.stderr, flush=True)
                displayed = seconds
            if remaining == 0:
                break
            readable, _, _ = select.select([sys.stdin], [], [], min(0.25, remaining))
            if readable:
                answer = sys.stdin.readline()
                if not answer:
                    guard.abandon()
                    break
                if answer.strip() == "CONFIRM":
                    guard.confirm()
                    print("\nConfirmed; no recovery files extracted.")
                    return 0
                print("\nType CONFIRM to cancel extraction.", flush=True)
        outcome = guard.wait()
        if outcome != "recovered":
            raise SnapshotError(f"unexpected watchdog result; see {guard.log_path}")
        print(f"\nRecovery files extracted to {args.output}; Plasma was not restored.")
        return 0
    except KeyboardInterrupt:
        print(f"\nInterrupted; watchdog will extract recovery files. Log: {guard.log_path}",
              file=sys.stderr)
        return 130
    except OSError as exc:
        raise SnapshotError(f"watchdog interaction failed; see {guard.log_path}: {exc}") from exc
    finally:
        guard.abandon()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "gui":
        try:
            from .gui import launch
            return launch()
        except (ImportError, ValueError) as exc:
            print(f"error: cannot open graphical interface: {exc}", file=sys.stderr)
            return 1
    if args.command == "recovery-preflight":
        try:
            print(json.dumps(inspect_plasma_service(), indent=2))
        except PreflightError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command in ("snapshot", "verify-snapshot", "compare-snapshot", "extract-snapshot",
                        "watch-snapshot"):
        try:
            if args.command == "snapshot":
                print(create_snapshot(args.config_dir, args.state_dir))
                print(
                    "warning: capture is not synchronized with Plasma and cannot yet be used for rollback",
                    file=sys.stderr,
                )
            elif args.command == "verify-snapshot":
                verify_snapshot(args.state_dir, args.snapshot_id)
                print("Snapshot integrity verified.")
            elif args.command == "compare-snapshot":
                print(json.dumps(compare_snapshot(args.state_dir, args.snapshot_id, args.config_dir),
                                 indent=2))
            elif args.command == "extract-snapshot":
                copied = extract_snapshot(args.state_dir, args.snapshot_id, args.output)
                print(json.dumps({"directory": str(args.output), "files": copied}, indent=2))
                print("warning: this does not restore Plasma; stop the session before manual recovery",
                      file=sys.stderr)
            else:
                if args.gui:
                    try:
                        from .watchdog_gui import show_recovery_countdown
                    except ImportError as exc:
                        raise SnapshotError(f"graphical countdown requires tkinter: {exc}") from exc
                    return show_recovery_countdown(
                        args.state_dir, args.snapshot_id, args.output, args.timeout
                    )
                return _watch_snapshot(args)
        except SnapshotError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "inspect":
        try:
            hints = dict(args.widget_width)
            if len(hints) != len(args.widget_width):
                raise InspectionError("duplicate widget width hint")
            heights = dict(args.widget_height)
            if len(heights) != len(args.widget_height):
                raise InspectionError("duplicate widget height hint")
            approvals = set(args.approve_widget)
            if len(approvals) != len(args.approve_widget):
                raise InspectionError("duplicate widget approval")
            packages = dict(args.widget_package)
            if len(packages) != len(args.widget_package):
                raise InspectionError("duplicate widget package")
            manifest = read_manifest(args.archive)
            audited = audit_widget_packages(manifest, packages)
            report = inspect_manifest(
                manifest, args.target_width, args.target_height,
                width_hints=hints, height_hints=heights, approved_plugins=approvals,
            )
            if args.check_import:
                if args.screen is None:
                    raise InspectionError("--check-import requires --screen")
                validate_import_plan(
                    manifest, report, screen=args.screen, width=args.target_width,
                    height=args.target_height, width_hints=hints, height_hints=heights,
                )
                report["import_validation"] = {
                    "screen": args.screen,
                    "result": "plan_validated",
                    "warning": (
                        "Read-only validation only; "
                        + ("" if args.live_screen_check else "screen geometry, ")
                        + "recovery and desktop safety were not verified. No import is authorized."
                    ),
                }
                if args.live_screen_check:
                    orders = set(report["layout"]["planned_widget_orders"])
                    plugins = {
                        widget["plugin_id"] for widget in manifest["widgets"]
                        if widget["order"] in orders
                    }
                    config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
                    report["live_screen_check"] = inspect_live_screen(
                        config_dir, args.screen, args.target_width, args.target_height, plugins,
                    )
            elif args.screen is not None:
                raise InspectionError("--screen requires --check-import")
            elif args.live_screen_check:
                raise InspectionError("--live-screen-check requires --check-import")
            for dependency in report["dependencies"]:
                if dependency["plugin_id"] in audited:
                    dependency["local_package"] = audited[dependency["plugin_id"]]
        except (InspectionError, PreflightError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    if args.output.exists():
        print(f"error: output already exists: {args.output}", file=sys.stderr)
        return 2
    try:
        warnings = export_archive(
            args.config,
            args.containment,
            args.output,
            plasma_version=args.plasma_version,
            display_width=args.display_width,
            display_height=args.display_height,
            display_scale=args.display_scale,
            kconfig_helper=args.kconfig_helper,
            plasma_shell_config=args.plasma_shell_config,
        )
    except (OSError, zipfile.BadZipFile, ExportError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Exported panel {args.containment} to {args.output}")
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
