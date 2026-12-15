Development checklist

## Current validation status

- The current workspace host is Debian 13 (Trixie), with
  `plasma-workspace` installed and candidate `4:6.3.6-2` (`apt policy`,
  checked 2026-12-10). This confirms the current host's package baseline, not
  any separate deployment target.
- QEMU (`qemu-system-x86_64`, `qemu-img`) and libvirt (`virsh`, `virt-install`,
  `virt-manager`) tools are installed. However, `systemd-detect-virt` reports
  no VM, no libvirt domains are running, and a Plasma shell is active. This is
  not a disposable VM; do not run the VM-only integration test here.
- The ordinary host run passes 162 tests with 14 skips for native-helper,
  GUI-display, and explicit VM opt-in prerequisites. In the fully provisioned
  disposable guest, all 162 tests pass with zero skips under Xvfb and with the
  native-helper, GUI, and VM opt-ins enabled.
- The Raspberry Pi test target was reached over SSH on 2026-12-10: Debian 13
  Trixie, `aarch64`, `plasma-workspace` `4:6.3.6-2`. The ordinary suite passes
  162 tests with 14 expected skips for Tk/display, unconfigured native helper,
  and VM-only opt-ins. The VM-only test was not forced on the active desktop.
- Source panel 3 (screen 0) and panel 28 (screen 1) were exported. The Pi has
  only screen 0. Current live and saved state has original panel 2 at the
  bottom and imported panel 50 from source panel 3 at the top; D-Bus confirms
  9 widget types and saved order. Separating the locations avoids overlap.
- Source panel 3's `translucent` opacity was not accepted by the Pi; panel 50
  retains the Pi default (`adaptive`). The icon applet's source-local Uccidi
  asset was not transferred. The Pi-local Netspeed metadata normalization was
  confined to the installed test copy; the transferred source bundle remains
  unchanged.
- The Pi initially lacked `org.kde.netspeedWidget` in Plasma's live plugin
  catalog. The package metadata put `KPackageStructure` in the wrong field; a
  per-user test copy was normalized and recognized after a shell restart. The
  transferred source bundle was left unchanged. The source icon applet's local
  Uccidi asset was not transferred.
- Live geometry now confirms non-zero extents for the standard widgets on panel
  50, but the Icon applet fails to load because its local asset is absent, and
  Weather logs a missing cache-backend/XHR local-read issue. Rendering of those
  two custom widgets still needs repair/validation; the pager has zero width.
- The read-only host preflight reports Plasma active with `KillMode=control-group`,
  `Restart=on-failure`, and two additional processes in its service cgroup;
  it correctly leaves `safe_to_restore` false.
- The native KF6 helper builds in the disposable guest; its KDE parity test
  passes against `kwriteconfig6` and `kreadconfig6`.
- The opt-in Plasma integration test passes in a disposable KVM guest running
  Debian 13 Trixie, `plasma-workspace` `4:6.3.6-2`, and `kwin-wayland`
  `4:6.3.6-1+deb13u1` (checked 2026-12-10). This validates only the exercised
  behaviors, not safety against unrelated concurrent writers.
- Debian stable's official package page reports Plasma Workspace
  `4:6.3.6-2` for Trixie (checked 2026-12-10). This is the intended baseline,
  and it matches the package installed on this host. The selected baseline's
  disposable-VM integration run passed; other Debian/Plasma versions remain
  unvalidated.

## Completed

- [x] Build a panel exporter that creates `.plasmapanel` archives.
- [x] Provide a graphical exporter and a read-only archive inspector.
- [x] Add package auditing, import preflight checks, and experimental snapshot
  and recovery tooling.
- [x] Implement a VM-only widget-package experiment with explicit SHA-256
  approval, staged activation, and quarantine rollback. This is not a
  production package installer.
- [x] Add automated tests; all 162 pass with zero skips when GUI, native, and
  VM prerequisites and opt-ins are enabled in the disposable guest.
- [x] Set the initial compatibility baseline to Debian stable (Debian 13
  "Trixie"), whose official `plasma-workspace` package is `4:6.3.6-2`.
  [Debian package page](https://packages.debian.org/stable/plasma-workspace)
- [x] Confirm this workspace host runs Debian 13 Trixie with installed and
  candidate `plasma-workspace` `4:6.3.6-2`.
- [x] Document the Debian/Plasma baseline and distinguish available operations
  from experimental and VM-only workflows in the README.
- [x] Build the optional native KConfig helper and pass its integration test
  against KDE's config tools in the disposable guest.
- [x] Run the opt-in integration suite in a disposable Debian Trixie VM with
  Plasma 6.3.6 and capture the environment and passing result.
- [x] Run the complete test suite with GUI, native-helper, and VM-only tests
  enabled in the disposable guest; 162 tests passed with zero skips.
- [x] Run the ordinary test suite on the Raspberry Pi hardware target; 162
  tests passed, with 14 skips for unavailable GUI/native-helper/VM prerequisites.
- [x] Test-import the source's primary panel on the Raspberry Pi without
  replacing its existing panel; verify its 9 widget IDs, configuration, and
  saved order. Current imported panel ID is 50, moved to the top to avoid
  overlapping the existing bottom panel. This was a one-off internal test, not
  a supported import command.
- [x] Test-import source panel 28, originally assigned to screen 1, onto Pi
  screen 0 as a new panel; verify its 9 widget IDs, represented configuration,
  and saved order. The test panel was not retained in the current final state;
  the screen-0 panel is the one currently imported.
- [x] Validate round-trip of the tested panel properties, widget IDs/order,
  and represented configuration against the selected Plasma baseline.
- [x] Exercise recovery after primary watchdog-process death while its
  independent VM monitor remains alive; the Plasma integration test verifies
  the restored panel after the monitor restarts the shell.
- [x] Document the import planner's supported panel fields and explicitly
  rejected or unknown settings in the README.
- [x] Define and test the bounded watchdog guarantee: controller or primary
  watchdog failure is recovered while its independent guard remains alive.
  The README states that loss of both guards is not automatically recoverable.

## Next steps

- [ ] If the deployed target is a different machine, confirm its Debian suite
  and installed/candidate Plasma versions (`apt policy plasma-workspace`)
  before treating this host's baseline as the deployment baseline.
- [ ] Establish an enforceable single-writer precondition or external
  coordinator for restoration. P2S2 locks coordinate only cooperating P2S2
  operations; Plasma and unrelated programs do not honor those advisory locks.
  Simultaneous failure of both recovery guards also remains outside the tested
  guarantee. Keep public restore/import disabled until these risks are bounded.
- [ ] Validate a production-grade widget dependency workflow and rollback;
  the passing VM test covers a disposable test widget, digest-approved staging,
  activation, and quarantine rollback, not a trusted production dependency
  source or arbitrary third-party widget behavior.
- [ ] Expose panel import in the CLI/GUI only after recovery and dependency
  handling have passed the VM test gates.