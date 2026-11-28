"""Install the read-only archive mount into one GX release without copying data."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--harness-root", required=True, type=Path)
    cli.add_argument("--source", required=True, type=Path)
    args = cli.parse_args()
    root = args.harness_root.resolve(strict=True)
    src = args.source.resolve(strict=True)
    package = root / "plugins/installed/org.gx.yeast-enzyme-archive/1.0.0"
    reader = runpy.run_path(str(package / "archive.py"))
    pins = json.loads((package / "snapshots.json").read_bytes())
    reader["verify_snapshots"](src, pins)
    target = root / "var/science-assets/yeast-archive"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(src, target_is_directory=True)
    except FileExistsError:
        if target.resolve() != src:
            cli.error("Existing yeast archive mount points to a different location")
    # Hand the reader's existing version pins to the graph Job owner. The
    # station owns this declaration alongside its mount, outside the source.
    record = {"read_only": True, "files": {path: pins[role] for role, path in reader["FILES"].items()}}
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        index = Path(temporary) / "pins.json"
        index.write_text(json.dumps(record, sort_keys=True) + "\n")
        index.chmod(0o444)
        index.replace(target.with_suffix(".sha256.json"))
    print("Verified four source snapshots on the yeast-archive mount")
