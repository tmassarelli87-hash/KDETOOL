# P2S2 exporter prototype

This is the first, CLI-only exporter milestone. It reads a Plasma `appletsrc`
file and writes a `.plasmapanel` ZIP containing `manifest.json`.

```sh
PYTHONPATH=src python3 -m p2s2.cli export \
  ~/.config/plasma-org.kde.plasma.desktop-appletsrc \
  --containment 10 \
  --output panel.plasmapanel \
  --display-width 1920 \
  --display-height 1080 \
  --display-scale 1.0
```

The containment ID is the numeric group under `[Containments]`. The exporter
reports absolute paths for manual review; it does not copy files or execute
anything. Widget source and minimum-width hints are not inferable from this
config file and are emitted as unknown.
Configuration keys and nested groups are retained; if a key and subgroup share
the same name, export fails rather than silently discarding data.

**Prototype limitation:** `src/p2s2/config.py` parses only the simple group and
`key=value` subset covered by the fixtures. It is not a complete KConfig
implementation and must not be used to rewrite a live Plasma config. The
production exporter should replace this adapter with KF6 `KConfig`, validate
enum mappings against the targeted Plasma release, and add fixtures from real
Plasma 6 installations before imports are implemented.

Run tests with:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
