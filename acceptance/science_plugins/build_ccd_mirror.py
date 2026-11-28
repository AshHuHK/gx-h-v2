#!/usr/bin/env python3
"""Build the CCD mirror layout atomworks requires, from a digest-pinned local snapshot.

Why this exists. RFD4's structure pipeline resolves a chemical component template through
``atomworks.io``, which looks in a local mirror, then a per-process registry, then biotite.
On this host neither of the two paths that need no work is usable:

* biotite's bundled CCD raises ``DeserializationError: Failed to deserialize element
  'value_order'`` in this environment, so the fallback cannot answer; and the station's
  ``modify_shared_conda_envs`` switch is off, so the environment may not be changed to fix it.
* ``CCD_MIRROR_PATH`` is consulted *exclusively* once set
  (``utils/ccd.py:_get_standard_ccd_codes_cached``), so pointing it at anything that is not
  the documented layout removes every code, including standard residues. Guessing it at the
  wwPDB snapshot directory is what made a run fail for lack of a MET template.

The documented layout is ``<root>/<first letter>/<CODE>/<CODE>.cif``. This script writes it
from ``components.cif``, which holds one ``data_<CODE>`` block per component.

Provenance: the source is the dated wwPDB snapshot whose recorded sha256 is verified before
anything is written, and the receipt records that digest, the component count and the
layout, so a later mirror can be compared against the release it came from.

Offline and read-only with respect to the shared trees it reads: nothing is downloaded, and
the output goes only where --out says.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
from pathlib import Path

CODE = re.compile(r"^data_(\S+)\s*$")


def digest_of(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def verified_source(archive: Path) -> str:
    """Refuse a source whose recorded digest does not match its bytes."""
    recorded = archive.with_suffix(archive.suffix + ".sha256")
    observed = digest_of(archive)
    if recorded.is_file():
        expected = recorded.read_text(encoding="utf-8").split()[0]
        if expected != observed:
            raise SystemExit(f"{archive.name}: recorded {expected[:16]}… but observed "
                             f"{observed[:16]}…; refusing to build from it")
    return observed


def open_text(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def build(source: Path, out: Path, *, limit: int | None) -> dict:
    observed = verified_source(source)
    out.mkdir(parents=True, exist_ok=True)
    written = skipped = 0
    code: str | None = None
    buf: list[str] = []

    def flush() -> int:
        nonlocal written, skipped
        if not code or not buf:
            return 0
        # A code with a path separator or a leading dot would escape the layout.
        if "/" in code or "\\" in code or code.startswith("."):
            skipped += 1
            return 0
        directory = out / code[0].upper() / code
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{code}.cif"
        body = "".join(buf)
        # Idempotent: an identical member is left alone so a re-run is cheap on Lustre.
        if target.is_file() and target.read_text(encoding="utf-8", errors="replace") == body:
            return 0
        target.write_text(body, encoding="utf-8")
        written += 1
        return 1

    with open_text(source) as handle:
        for line in handle:
            match = CODE.match(line)
            if match:
                flush()
                if limit is not None and written >= limit:
                    code, buf = None, []
                    break
                code, buf = match.group(1), [line]
            elif code is not None:
                buf.append(line)
        flush()

    components = sum(1 for _ in out.glob("*/*/*.cif"))
    return {"schema": "gx.ccd_mirror_receipt/1",
            "source": str(source), "source_sha256": observed,
            "layout": "<root>/<first letter>/<CODE>/<CODE>.cif",
            "root": str(out), "components_present": components,
            "written_this_run": written, "skipped_unsafe_codes": skipped,
            "consumer": "atomworks.io via CCD_MIRROR_PATH",
            "note": "CCD_MIRROR_PATH is consulted exclusively once set, so an incomplete "
                    "mirror silently removes every code it lacks."}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, type=Path,
                    help="components.cif or components.cif.gz, beside its .sha256 if there is one")
    ap.add_argument("--out", required=True, type=Path, help="Mirror root to create")
    ap.add_argument("--receipt", type=Path)
    ap.add_argument("--limit", type=int, help="Stop after this many newly written components")
    args = ap.parse_args()
    receipt = build(args.source.resolve(), args.out.resolve(), limit=args.limit)
    text = json.dumps(receipt, indent=2) + "\n"
    if args.receipt:
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
