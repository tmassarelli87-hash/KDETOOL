"""Graphical exporter and read-only archive inspector."""

from __future__ import annotations

import json
import os
import queue
import shutil
import threading
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

from .config import Config
from .exporter import PANEL_PLUGIN, export_archive
from .inspect import InspectionError, inspect_manifest, read_manifest
from .package_audit import audit_widget_packages


def _hints(value: str) -> dict[int, int]:
    result: dict[int, int] = {}
    for item in value.split(","):
        if not item.strip():
            continue
        parts = item.strip().split("=")
        if len(parts) != 2 or not all(part.isascii() and part.isdecimal() for part in parts):
            raise InspectionError("Size hints must use ORDER=PIXELS, separated by commas.")
        order, size = map(int, parts)
        if size <= 0 or order in result:
            raise InspectionError("Size hints must be positive and each order must be unique.")
        result[order] = size
    return result


def _required_path(value: str, label: str) -> Path:
    if not value.strip():
        raise ValueError(f"{label} is required.")
    return Path(value.strip()).expanduser()


def _package_paths(value: str) -> dict[str, Path]:
    packages: dict[str, Path] = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        plugin_id, separator, path = line.partition("=")
        plugin_id, path = plugin_id.strip(), path.strip()
        if not separator or not plugin_id or not path:
            raise InspectionError("Local packages must use PLUGIN_ID=PATH, one per line.")
        if plugin_id in packages:
            raise InspectionError("Duplicate local widget package.")
        packages[plugin_id] = Path(path).expanduser()
    return packages


class PanelWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("P2S2 - export and inspect")
        root.geometry("850x720")
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        shell_config = config_home / "plasmashellrc"
        self.config_path = tk.StringVar(value=str(config_home / "plasma-org.kde.plasma.desktop-appletsrc"))
        self.shell_config = tk.StringVar(value=str(shell_config) if shell_config.is_file() else "")
        self.helper = tk.StringVar(value=shutil.which("p2s2-kconfig-dump") or "")
        self.containment = tk.StringVar()
        self.output = tk.StringVar()
        self.archive = tk.StringVar()
        self.width = tk.StringVar()
        self.height = tk.StringVar()
        self.width_hints = tk.StringVar()
        self.height_hints = tk.StringVar()
        self.approvals = tk.StringVar()
        self.status = tk.StringVar(value="Ready. Import and installation are not available.")
        self._results: queue.Queue[tuple[bool, str]] = queue.Queue()
        self._controls: list[tk.Widget] = []

        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Export a panel", font=("TkDefaultFont", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        self._path_field(frame, 1, "Plasma appletsrc", self.config_path)
        self._path_field(frame, 2, "plasmashellrc (optional)", self.shell_config)
        self._path_field(frame, 3, "KConfig helper (optional)", self.helper)
        self._entry(frame, 4, "Panel containment ID", self.containment)
        self.find_button = ttk.Button(frame, text="Find panels", command=self.find_panels)
        self._controls.append(self.find_button)
        self.find_button.grid(row=4, column=2, padx=(4, 0))
        self._path_field(frame, 5, "New output archive", self.output, save=True)
        self.export_button = ttk.Button(frame, text="Export", command=self.export)
        self._controls.append(self.export_button)
        self.export_button.grid(row=6, column=1, sticky="w", pady=4)

        ttk.Separator(frame).grid(row=7, column=0, columnspan=3, sticky="ew", pady=6)
        ttk.Label(frame, text="Inspect an archive (read-only)", font=("TkDefaultFont", 11, "bold")).grid(
            row=8, column=0, columnspan=3, sticky="w")
        self._path_field(frame, 9, "Archive", self.archive)
        self._entry(frame, 10, "Target width / height (logical pixels)", self.width, self.height)
        self._entry(frame, 11, "Width hints (order=pixels, ...)", self.width_hints)
        self._entry(frame, 12, "Height hints (order=pixels, ...)", self.height_hints)
        self._entry(frame, 13, "Preview approvals (plugin IDs, ...)", self.approvals)
        ttk.Label(frame, text="Local packages (PLUGIN_ID=PATH per line)").grid(
            row=14, column=0, sticky="nw", padx=(0, 8), pady=2)
        self.packages = tk.Text(frame, height=2, wrap="none")
        self.packages.grid(row=14, column=1, columnspan=2, sticky="ew", pady=2)
        self._controls.append(self.packages)
        self.inspect_button = ttk.Button(frame, text="Inspect", command=self.inspect)
        self._controls.append(self.inspect_button)
        self.inspect_button.grid(row=15, column=1, sticky="w", pady=4)
        ttk.Label(frame, textvariable=self.status, wraplength=800).grid(
            row=16, column=0, columnspan=3, sticky="w", pady=4)
        result_frame = ttk.Frame(frame)
        result_frame.grid(row=17, column=0, columnspan=3, sticky="nsew")
        result_frame.columnconfigure(0, weight=1)
        result_frame.rowconfigure(0, weight=1)
        self.results = tk.Text(result_frame, height=10, wrap="word", state="disabled")
        scrollbar = ttk.Scrollbar(result_frame, orient="vertical", command=self.results.yview)
        self.results.configure(yscrollcommand=scrollbar.set)
        self.results.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        frame.rowconfigure(17, weight=1)

    def _entry(self, parent: ttk.Frame, row: int, label: str, *variables: tk.StringVar) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
        entries = ttk.Frame(parent)
        entries.grid(row=row, column=1, sticky="ew")
        for variable in variables:
            entry = ttk.Entry(entries, textvariable=variable)
            entry.pack(side="left", fill="x", expand=True)
            self._controls.append(entry)

    def _path_field(
        self, parent: ttk.Frame, row: int, label: str, variable: tk.StringVar, *, save: bool = False,
    ) -> None:
        self._entry(parent, row, label, variable)
        def browse() -> None:
            selected = (
                filedialog.asksaveasfilename(parent=self.root, defaultextension=".plasmapanel")
                if save else filedialog.askopenfilename(parent=self.root)
            )
            if selected:
                variable.set(selected)
        button = ttk.Button(parent, text="Browse...", command=browse)
        button.grid(row=row, column=2, padx=(4, 0))
        self._controls.append(button)

    def _display(self, text: str) -> None:
        self.results.configure(state="normal")
        self.results.delete("1.0", "end")
        self.results.insert("1.0", text)
        self.results.configure(state="disabled")

    def _start(self, job: Callable[[], str]) -> None:
        for control in self._controls:
            control.configure(state="disabled")
        self.status.set("Working...")
        self._display("")

        def run() -> None:
            try:
                result = job()
            except (OSError, ValueError, RecursionError, zipfile.BadZipFile) as exc:
                self._results.put((False, str(exc)))
            else:
                self._results.put((True, result))

        self._worker = threading.Thread(target=run, daemon=True)
        self._worker.start()
        self.root.after(50, self._poll)

    def _poll(self) -> None:
        try:
            success, text = self._results.get_nowait()
        except queue.Empty:
            if self._worker.is_alive():
                self.root.after(50, self._poll)
                return
            success, text = False, "The operation terminated unexpectedly; see standard error."
        self._display(text)
        self.status.set("Completed." if success else "Error; no import or installation was performed.")
        for control in self._controls:
            control.configure(state="normal")

    def find_panels(self) -> None:
        try:
            config = _required_path(self.config_path.get(), "Plasma appletsrc")
            helper = self.helper.get().strip()
        except ValueError as exc:
            self._display("")
            self.status.set(str(exc))
            return

        def job() -> str:
            parsed = (
                Config.load_kconfig(config, Path(helper).expanduser()) if helper else Config.load(config)
            )
            panels = sorted(
                (group[1] for group, values in parsed.groups.items()
                 if len(group) == 2 and group[0] == "Containments"
                 and group[1].isascii() and group[1].isdecimal()
                 and values.get("plugin") == PANEL_PLUGIN),
                key=int,
            )
            warning = "" if helper else "\nWarning: the prototype parser may misread KConfig."
            return ("Panel containment IDs: " + (", ".join(panels) if panels else "none found")
                    + warning)
        self._start(job)

    def export(self) -> None:
        try:
            config = _required_path(self.config_path.get(), "Plasma appletsrc")
            output = _required_path(self.output.get(), "Output archive")
            containment = self.containment.get().strip()
            if not containment.isascii() or not containment.isdecimal():
                raise ValueError("Panel containment ID must be a non-negative integer.")
            shell = self.shell_config.get().strip()
            helper = self.helper.get().strip()
        except ValueError as exc:
            self._display("")
            self.status.set(str(exc))
            return

        def job() -> str:
            warnings = export_archive(
                config, containment, output,
                plasma_shell_config=Path(shell).expanduser() if shell else None,
                kconfig_helper=Path(helper).expanduser() if helper else None,
            )
            return f"Exported panel {containment} to {output}\n\n" + "\n".join(warnings)
        self._start(job)

    def inspect(self) -> None:
        try:
            archive = _required_path(self.archive.get(), "Archive")
            dimensions = (self.width.get().strip(), self.height.get().strip())
            if not all(value.isascii() and value.isdecimal() for value in dimensions):
                raise ValueError("Target width and height must be positive integers.")
            width, height = map(int, dimensions)
            if width <= 0 or height <= 0:
                raise ValueError("Target width and height must be positive integers.")
            widths, heights = _hints(self.width_hints.get()), _hints(self.height_hints.get())
            approvals = [item.strip() for item in self.approvals.get().split(",") if item.strip()]
            if len(set(approvals)) != len(approvals):
                raise ValueError("Duplicate widget approval.")
            packages = _package_paths(self.packages.get("1.0", "end"))
        except ValueError as exc:
            self._display("")
            self.status.set(str(exc))
            return

        def job() -> str:
            manifest = read_manifest(archive)
            audited = audit_widget_packages(manifest, packages)
            report = inspect_manifest(
                manifest, width, height, width_hints=widths, height_hints=heights,
                approved_plugins=set(approvals),
            )
            for dependency in report["dependencies"]:
                if dependency["plugin_id"] in audited:
                    dependency["local_package"] = audited[dependency["plugin_id"]]
            return json.dumps(report, indent=2, ensure_ascii=False)
        self._start(job)


def launch() -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise ValueError(str(exc)) from exc
    PanelWindow(root)
    root.mainloop()
    return 0
