# P2S2 prototype

The exporter reads a Plasma `appletsrc` file and writes a `.plasmapanel` ZIP
containing `manifest.json`. A graphical exporter and read-only inspector are
available when Python tkinter and a display are installed:

```sh
PYTHONPATH=src python3 -m p2s2.cli gui
```

Use **Find panels** to list containment IDs from the selected appletsrc. In
the graphical inspector, enter logical screen dimensions and optional
per-widget size hints. Local widget archives can be audited by entering
`PLUGIN_ID=PATH` on separate lines; their digests do not establish trust.
Approvals are a preview only: the interface does not
install widgets, import panels, or change Plasma. Export never overwrites an
existing archive. An interrupted export may leave a private `.p2s2-export-*`
staging file alongside the destination. The native KConfig helper is
recommended for export; without it, the interface reports the same parser
warning as the CLI.

```sh
PYTHONPATH=src python3 -m p2s2.cli export \
  ~/.config/plasma-org.kde.plasma.desktop-appletsrc \
  --containment 10 \
  --output panel.plasmapanel \
  --plasma-shell-config ~/.config/plasmashellrc \
  --display-width 1920 \
  --display-height 1080 \
  --display-scale 1.0
```

The containment ID is the numeric group under `[Containments]`. The exporter
reports absolute paths for manual review; it does not copy files or execute
anything. Widget source and minimum size hints are not inferable from this
config file and are emitted as unknown. Missing or inconsistent `AppletOrder`
entries are reported rather than silently treated as a known visual order.
The recorded `last_screen`, when available, is historical information and not
a guarantee of the current monitor assignment.
Configuration keys and nested groups are retained; if a key and subgroup share
the same name, export fails rather than silently discarding data.

Audit an archive and preview a conservative layout in logical pixels:

```sh
PYTHONPATH=src python3 -m p2s2.cli inspect panel.plasmapanel \
  --target-width 1920 --target-height 1080
```

Inspection calls `kpackagetool6` to query each distinct widget. A package not
found by that tool may need another discovery mechanism. Installed widgets are
not automatically trusted: third-party QML and native code can execute
arbitrary code. Missing size hints stop the placement estimate; width hints
cannot be used to estimate vertical layouts.
Inspection never installs packages or changes Plasma.
If widths are unknown, provide estimates for individual widget orders, for
example `--widget-width 0=160 --widget-width 1=80`. The report shows the
effective hints and their sources. Estimates are not guarantees of actual fit;
they do not authorize an import or installation.
For vertical panels provide height estimates instead, for example
`--widget-height 0=80`. There is no public import command yet.
Each distinct widget requires separate explicit approval, even when already
installed. `--approve-widget org.example.widget` records an approval in this
preview only; it does not persist consent or perform an installation or import.
To examine a local `.plasmoid` without installing it, add
`--widget-package org.example.widget=/path/to/widget.plasmoid`. Inspection
checks the declared plugin ID and reports a SHA-256 digest and untrusted
metadata. It rejects unsafe or conflicting paths, special files, and archives
exceeding entry or declared uncompressed-size limits. This is not a full
archive safety check: it does not verify every file's contents or installation
behavior. Neither a matching ID nor a digest establishes package trust, and no
signature is verified.

To validate the current VM import planner's inputs without modifying Plasma,
add `--check-import --screen 0` to `inspect` and explicitly approve every
widget with `--approve-widget`. This validates supported settings, installed
dependencies and the generated plan. Add `--live-screen-check` to also compare
the proposed screen dimensions and planned widget types with the running
Plasma session. That observation can become stale; neither check authorizes an
import or establishes that desktop recovery is safe.

Experimental private configuration capture and integrity verification:

```sh
PYTHONPATH=src python3 -m p2s2.cli snapshot
PYTHONPATH=src python3 -m p2s2.cli verify-snapshot SNAPSHOT_ID
PYTHONPATH=src python3 -m p2s2.cli compare-snapshot SNAPSHOT_ID
PYTHONPATH=src python3 -m p2s2.cli extract-snapshot SNAPSHOT_ID --output recovery
PYTHONPATH=src python3 -m p2s2.cli watch-snapshot SNAPSHOT_ID --output recovery --timeout 60
# Add --gui for a graphical countdown (requires Python tkinter and a display).
PYTHONPATH=src python3 -m p2s2.cli recovery-preflight
```

Snapshots contain personal desktop configuration under
`${XDG_STATE_HOME:-~/.local/state}/p2s2/snapshots`, with owner-only permissions.
They capture appletsrc and, when present, plasmarc and plasmashellrc. Publication occurs only
after the files and metadata have been written; verification checks their
SHA-256 digests. Comparison reports added, missing or modified config files
without changing them. Capture rejects changes detected across the individual
file reads, but this is not an atomic snapshot. Captures are **not synchronized
with the running Plasma session**, do not include package inventory, and are not yet usable for
automatic rollback. Extraction creates a new private directory and never
replaces an existing path; it includes `snapshot.json` so absent files remain
distinguishable from files not captured by older snapshots. It does not restore
the live configuration. Stop
Plasma before any manual recovery. The experimental `watch-snapshot` command
starts a separate process that extracts recovery files after timeout or if its
controller exits; a terminal countdown is shown and entering `CONFIRM` cancels
extraction. `--gui` provides a graphical countdown and confirmation button;
closing the window triggers extraction. It logs to the private
snapshot directory. It does **not** restore Plasma or survive all failures,
such as termination of the watchdog itself. Import, installation and automatic
restoration are not implemented.
The read-only `recovery-preflight` checks the user systemd service and cgroup
for other processes that might be affected by stopping Plasma, returning their
PIDs as well as a count. It reports the service `Restart` policy and warns
when stopping the shell outside systemd may trigger an automatic restart. It
requires systemd and cgroup v2. This only inventories the service cgroup; it
does not find every external configuration writer, stop processes, or declare
restoration safe.

**Prototype limitation:** `src/p2s2/config.py` parses only the simple group and
`key=value` subset covered by the fixtures. It is not a complete KConfig
implementation and must not be used to rewrite a live Plasma config. The
optional native reader uses KF6 `KConfig` instead:

```sh
cmake -S native -B build/native
cmake --build build/native
PYTHONPATH=src python3 -m p2s2.cli export \
  ~/.config/plasma-org.kde.plasma.desktop-appletsrc \
  --containment 10 --output panel.plasmapanel \
  --plasma-shell-config ~/.config/plasmashellrc \
  --kconfig-helper build/native/p2s2-kconfig-dump
```

Building the reader requires a C++ compiler, CMake, Qt6 Core and QML, and KF6
Config development packages. The native backend is opt-in; panel property mappings
use Plasma 6.3's panel view settings in `plasmashellrc`; omitted or unrecognized
settings remain unknown rather than being inferred from the panel location.
Other Plasma versions still need validation before imports are implemented.

## Compatibility and operation status

| Target | Status |
| --- | --- |
| Debian 13 Trixie, Plasma Workspace `4:6.3.6-2` | Intended baseline; installed on the current host. The native helper and isolated Plasma VM integration test pass in a disposable KVM guest. |
| Debian 13 Trixie, Plasma Workspace `4:6.3.6-2`, Raspberry Pi (`aarch64`) | Hardware target checked over SSH (2026-12-10); ordinary suite: 162 passed, 14 skipped. Source panel 3 is panel 50 on screen 0, moved to the top to avoid overlap with the original bottom panel; D-Bus verifies 9 widgets/order. Icon lacks its source-local asset and Weather reports cache/XHR issues, so those custom widgets are not yet visually validated. Netspeed needed a Pi-local metadata fix. Not a supported production import workflow. |
| Other Debian or Plasma versions | Not yet validated. |

The disposable guest used for validation ran Debian 13 Trixie with
`plasma-workspace` `4:6.3.6-2` and `kwin-wayland` `4:6.3.6-1+deb13u1`
(2026-12-10). The integration test exercises selected property/configuration
round-trips and recovery paths; it does not establish safety against unrelated
concurrent writers or verify every visual state.

In that guest, all 162 tests passed with zero skips when run under Xvfb with the
native-helper, GUI, and VM opt-ins enabled. A default run on the workspace host
still skips tests whose prerequisites are intentionally absent there.

Panel export, read-only archive inspection, package auditing, and import
preflight are available without changing Plasma. Snapshot and recovery tools
are experimental; panel import, package installation, and automatic rollback
are not production operations. VM-only experiments must remain inside a
disposable VM.

The internal VM import-plan generator supports these panel fields:

| Field | Accepted values and behavior |
| --- | --- |
| Location | `top`, `bottom`, `left`, or `right`; a known value is required. |
| Alignment | `left`, `center`, or `right`; `unknown` is left unchanged. |
| Length | `fill`, `fit_content`, or `custom`. Custom length requires restored minimum and maximum bounds. `unknown` is left unchanged. |
| Length geometry | Optional positive minimum and maximum lengths, plus an optional signed offset; valid bounds are restored to avoid collapsing rounded panels to a circle. |
| Opacity | `adaptive`, `opaque`, or `translucent`; `unknown` is left unchanged. |
| Floating | Boolean; unknown is left unchanged. |
| Thickness | Positive integer; unknown is left unchanged. |
| Widget order | Must be complete in the archive; only a fitting ordered prefix is created. |
| Widget configuration | Nested groups with string values; empty nested groups and non-string values are rejected. |

The integration test round-trips a bottom panel with center alignment, fit
length, adaptive opacity, floating enabled, thickness 40, length bounds and
offset, and represented widget configuration/order; it also checks a vertical
panel. Other accepted
enum values are planner-tested but not all runtime-round-tripped. This is not a
guarantee of identical appearance or complete restoration of unrepresented
settings.

Run tests with:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

To additionally exercise the native reader against KDE's config tools, set
`P2S2_TEST_KCONFIG_HELPER` to the built helper's absolute path.

An opt-in integration test starts a separate virtual Plasma session, creates
and removes test panels, checks clean shutdown, and exercises an internal
resumable file-restore prototype in the test session's isolated temporary
configuration, including interruption and retry and controller death while an
internal restore watchdog is armed. Shutdown targets only the D-Bus-identified
shell process via a Linux `pidfd`; the test independently verifies its exit.
An additional VM-only experiment stops and restarts the isolated shell after
the controller dies. It also exercises an import with explicit approval of
every installed widget and a separate check of panel properties, widget IDs,
types, saved `AppletOrder` and configuration values before confirmation.
This does not independently verify every visual state or protect against
concurrent panel edits. Run it **only
inside a disposable VM** with Plasma, KWin and `qdbus6` installed:

```sh
P2S2_RUN_PLASMA_VM_TEST=1 PYTHONPATH=src python3 -m unittest discover \
  -s tests -p test_plasma_integration.py -v
```

The script generator exercised by this test is not exposed as an import command:
safe automatic rollback, dependency installation and validation across
supported Plasma versions remain required before it can safely modify a real
desktop. The internal restore
prototype journals and retries individual file replacements but does not stop
Plasma, coordinate other writers, or guarantee an atomic desktop-wide
rollback; its internal watchdog also cannot recover automatically if it dies.
Internal restore transactions reserve their configuration directory across
different P2S2 state stores, and retain the reservation after interruption.
This only coordinates cooperating P2S2 operations, not Plasma or other
programs. A crash during preparation can leave a claim requiring explicit
internal cleanup; these mechanisms are not exposed as a real-desktop recovery
procedure.
An internal VM-only recovery experiment can explicitly resume an armed or
interrupted transaction, or restart after a completed restore, following a
failed watchdog. For VM imports a separate process monitors the watchdog and
attempts recovery if it dies. It cannot cover failure of both processes or
every crash point. The VM-only shell-aware watchdog is not suitable for a real desktop:
it does not prevent concurrent writers or service restarts. None is exposed as
a production restoration procedure.
The experimental import is VM-only: it does not install missing dependencies
or verify unrepresented settings. It checks Plasma 6.3's saved widget order,
but does not guarantee visual order under concurrent changes. Its integration test
captures a snapshot after cleanly stopping the isolated shell, then restarts it.
An independent VM-only snapshot watchdog attempts to restart the shell if the
controller fails or times out. This does not exclude other writers, prevent a
concurrent restart, or handle failure of the snapshot watchdog itself, and is
not a model for live-desktop safety.
Another VM-only experiment marks a newly created panel and removes it by
marker without replacing the desktop configuration. It refuses to remove
anything if the marker is missing or belongs to multiple panels, and addresses
the identified Plasma D-Bus owner. It first compares the expected panel ID,
represented panel properties, widget IDs, saved order and represented widget
configuration in the same Plasma script as removal. An additional VM-only
watchdog can persist a private receipt and attempt that removal on controller
death or timeout after it has been armed. Receipts and logs remain in the
private state directory. This is not a complete rollback: a crash before the
watchdog is armed can leave a panel behind, the watchdog itself can fail, a
changed or copied marker can prevent or misdirect identification, and
unrepresented edits or widget side effects are not covered. It is not exposed
for the real desktop.
The VM test suite also installs an explicitly digest-approved test widget with
`kpackagetool6` into a separate private package root outside Plasma's search
path. That root is published only after all installations succeed. An internal
VM-only experiment activates the root in an isolated `XDG_DATA_HOME` while
Plasma is stopped, imports an approved test widget, then stops Plasma and moves
the identified root to private quarantine. The rollback preserves its files;
its receipt can be reconstructed after interruption using the original approved
digests. It assumes no concurrent package-root writers or Plasma restart. It
does not install or roll back widgets in the real desktop; package installation
remains unavailable to users.
An interrupted VM test may leave a private staging directory; a published
root is reported explicitly if its durability check fails.
