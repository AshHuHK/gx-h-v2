#!/usr/bin/env python3
"""Reuse the site's CatPred 1.0.1 release, production ensembles and ESM2-650M weights."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile


PRODUCT = Path(__file__).resolve().parents[3]
DEFAULT_DESTINATION = PRODUCT / "gx-h/var/science-assets/enzyme-activity/catpred"
SOURCE_MANIFEST_SHA = "b7563a0758378e02701803dfa5f869948e7a4b16aeb7226441de474c62e70c93"
PROVENANCE_SHA = "7abdf41db527f7549f55f81778d2cc97935140ff2dd111b0aaaa27559141b523"


def sha256(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def read_manifest(path, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Site manifest SHA-256 differs for {path}")
    return json.loads(raw)


def restore(site, destination):
    bundle = site / "integrations/paper_backends/catpred"
    source = read_manifest(bundle / "SOURCE_MANIFEST.json", SOURCE_MANIFEST_SHA)
    provenance = read_manifest(bundle / "provenance.json", PROVENANCE_SHA)
    upstream = site / "external/paper-backends/catpred"
    origins = {
        "source": bundle / "source",
        "models": upstream / "author-assets/original-extracted/data/pretrained/production",
        "torch_home": site / "models/esm",
    }
    files = {row["path"]: row["sha256"] for row in source}
    for row in provenance["runtime_files"]:
        if row["root"] == "torch_home" or (
            row["root"] == "models" and row["path"].startswith(("kcat/", "km/"))
        ):
            files[f"{row['root']}/{row['path']}"] = row["sha256"]

    # Verify everything before changing any destination link. Source files and
    # checkpoint bytes stay in the shared read-only scientific installation.
    checked = {}
    for relative, expected in files.items():
        root, subpath = relative.split("/", 1)
        origin = (origins[root] / subpath).resolve(strict=True)
        if sha256(origin) != expected:
            raise ValueError(f"CatPred upstream SHA-256 differs for {relative}")
        checked[relative] = origin

    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination) as stage:
        stage = Path(stage)
        for relative, origin in checked.items():
            target = destination / relative
            if target.is_symlink() and target.resolve() == origin:
                continue
            if target.is_file() and sha256(target) == files[relative]:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = stage / "next"
            temp.symlink_to(origin)
            temp.replace(target)
        inventory = {
            "source_url": provenance["source_url"],
            "source_commit": provenance["commit"],
            "archive_url": provenance["author_archive_url"],
            "archive_sha256": provenance["archive_sha256"],
            "files": files,
        }
        temp = stage / "assets.json"
        temp.write_text(json.dumps(inventory, sort_keys=True, indent=2) + "\n")
        temp.replace(destination / "assets.json")
    print(f"Verified {len(files)} CatPred files at {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_site = Path(os.environ.get("GX_ASH_PROJ_ROOT", PRODUCT.parents[2])) / "GX-harness"
    parser.add_argument("--site", type=Path, default=default_site, help="Existing GX-harness installation")
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    args = parser.parse_args()
    restore(args.site.resolve(), args.destination.resolve())


if __name__ == "__main__":
    main()
