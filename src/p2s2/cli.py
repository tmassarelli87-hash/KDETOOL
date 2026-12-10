"""Command-line entry point for the P2S2 exporter prototype."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from .exporter import ExportError, export_panel


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="p2s2")
    subparsers = parser.add_subparsers(dest="command", required=True)
    export = subparsers.add_parser("export", help="export a panel to .plasmapanel")
    export.add_argument("config", type=Path, help="path to plasma appletsrc")
    export.add_argument("--containment", required=True, help="panel containment ID")
    export.add_argument("--output", required=True, type=Path, help="output archive")
    export.add_argument("--plasma-version", default="6.x")
    export.add_argument("--display-width", type=int)
    export.add_argument("--display-height", type=int)
    export.add_argument("--display-scale", type=float)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.output.exists():
        print(f"error: output already exists: {args.output}", file=sys.stderr)
        return 2
    try:
        manifest, warnings = export_panel(
            args.config,
            args.containment,
            plasma_version=args.plasma_version,
            display_width=args.display_width,
            display_height=args.display_height,
            display_scale=args.display_scale,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(args.output, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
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
