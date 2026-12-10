"""Experimental graphical countdown for recovery-file extraction."""

from __future__ import annotations

import math
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from .snapshot import SnapshotError
from .watchdog import RecoveryWatchdog, start_recovery_watchdog


class RecoveryWindow:
    def __init__(self, root: tk.Tk, guard: RecoveryWatchdog, destination: Path):
        self.root = root
        self.guard = guard
        self.destination = destination
        self.result = 1
        self.confirming = False
        root.title("P2S2 recovery countdown")
        root.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(root, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="This does not restore Plasma.").grid(sticky="w")
        ttk.Label(
            frame, text=f"On timeout or closing this window, recovery files are extracted to:\n"
            f"{destination}\nWatchdog log: {guard.log_path}", wraplength=500,
        ).grid(sticky="w", pady=8)
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status, wraplength=500).grid(sticky="w", pady=8)
        self.button = ttk.Button(frame, text="Confirm: cancel extraction", command=self.confirm)
        self.button.grid(sticky="w")
        self._tick()

    def _tick(self) -> None:
        if self.guard.process.poll() is not None:
            try:
                outcome = self.guard.wait()
                if outcome == "confirmed":
                    self.status.set("Confirmed; no recovery files extracted.")
                else:
                    self.status.set(
                        f"Recovery files extracted to {self.destination}; Plasma was not restored."
                    )
                self.result = 0
            except SnapshotError as exc:
                self.status.set(str(exc))
                self.result = 1
            self.button.configure(text="Close", command=self.root.destroy)
            return
        if not self.confirming:
            remaining = max(0, math.ceil(self.guard.deadline - time.monotonic()))
            self.status.set(f"Time remaining: {remaining}s")
        self.root.after(200, self._tick)

    def confirm(self) -> None:
        try:
            self.guard.request_confirmation()
        except SnapshotError as exc:
            self.status.set(str(exc))
        else:
            self.status.set("Waiting for watchdog confirmation...")
        self.confirming = True
        self.button.configure(state="disabled")

    def close(self) -> None:
        self.guard.abandon()
        self.root.destroy()


def show_recovery_countdown(
    state_dir: Path, snapshot_id: str, destination: Path, timeout: float,
) -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise SnapshotError(f"cannot open graphical countdown: {exc}") from exc
    try:
        guard = start_recovery_watchdog(state_dir, snapshot_id, destination, timeout)
        print(f"Watchdog log: {guard.log_path}", flush=True)
        try:
            window = RecoveryWindow(root, guard, destination)
            root.mainloop()
            return window.result
        finally:
            guard.abandon()
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass
