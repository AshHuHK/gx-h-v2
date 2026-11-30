#!/usr/bin/env python3
"""Restore the model files and parent structures used by GX glycosidase stability Goals."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile


PRODUCT = Path(__file__).resolve().parents[3]
DEFAULT_ROOT = PRODUCT / "gx-h/var/science-assets/glycosidase-stability"
SA_COMMIT = "0a2200122905a616c577a0782265772dee78028a"
THERMO_COMMIT = "370f76ec62bd929f7425e311d8df04a0d094990f"
SA_TREE = f"sa-mpnn/SA-MPNN-{SA_COMMIT}"
BACKBONE = "c9cb4a671d79604111231f8dbfc7c590e06f1197453b7a6854ac6661a642f5bd"

# Each source path is relative to a commit-pinned upstream tree. Include the
# author's inference reference alongside the files the installed Jobs import.
SOURCES = (
    (SA_TREE, f"https://raw.githubusercontent.com/SJGLAB/SA-MPNN/{SA_COMMIT}", {
        "readme.md": "3bce72b04895b0554568373e72cabcd71516df39b57432cfa1ca890750a1505d",
        "custom_inference.py": "2ce88e3864b1835e7a659fed20e44c750082d5ebd1ae15848c614d7731e916e8",
        "config.yaml": "39817c83ae1c7580f8d304910ecdb4960404d551d588c1f0879c213b3a44a1cd",
        "transfer_model_self.py": "3f6adb2c6845cd8f50a178613cdc40b53ddeffcc5961a964261f9dba0e79369c",
        "protein_mpnn_utils.py": "8a87a87cdfb36b9bcd9953ab84f346f916142d41bf0ea5cb2cc6366a6dfd8932",
        "model_utils.py": "af051eb51b058a7015fc67c75e5a561cdf7a598d32aa7d049ff435962632e3a2",
        "vanilla_model_weights/v_48_020.pt": BACKBONE,
    }),
    ("thermompnn", f"https://raw.githubusercontent.com/Kuhlman-Lab/ThermoMPNN/{THERMO_COMMIT}", {
        "LICENSE": "038bd3438019e6dfe2c02efaea630ef46e60f07aad542d4a8440c40a67d61aab",
        "config.yaml": "884c53cbd14aa562b5b44f74c93e0234eefd1b2f1da2713c43ab600c758bbe35",
        "transfer_model.py": "cddf49a119316785aca7e2653d25ebc37a436fda7655a43b7f634040e6dd92e2",
        "protein_mpnn_utils.py": "3bbcb4342482438bb5d4ebe6509d514490dfce804617865fa55ffdcbda2fea12",
        "model_utils.py": "20d941bd3e1b94c150a267609c237ee0c920df5dadaa2ce682c5ddb20482bbbe",
        "vanilla_model_weights/v_48_020.pt": BACKBONE,
        "models/thermoMPNN_default.pt": "af449118ccfb4e34971d802321907ed82a8a035ae80f055bf8fc56009a4a838a",
    }),
)

SA_WEIGHTS = (
    ("https://github.com/SJGLAB/SA-MPNN/releases/download/v1.0.0/best_SA_MPNN.ckpt",
     "6057efcc166a15d7dcfdd7673da03de75aa6f7a5d5801c70bb235d8e5144e70b"),
    ("https://dl.fbaipublicfiles.com/fair-esm/models/esm2_t30_150M_UR50D.pt",
     "881c7176cf198ef8dec26a3c375d40eb58d0c33df95c22562ca6cc6d3f812c62"),
    ("https://dl.fbaipublicfiles.com/fair-esm/regression/esm2_t30_150M_UR50D-contact-regression.pt",
     "6a604b96722ed052eef8a094ad90b275ba2e987d406315dbed0bdc6b3c4238a7"),
)


def required_files(*, include_nth1=False):
    yield ("assay-sources/9UPT.pdb", "https://files.rcsb.org/download/9UPT.pdb",
           "53e66c8a3728a9a0a0d5d78cdedc8abd00ae3f09fbd88817953ec665f907961b")
    yield ("assay-sources/AF-Q72LF2-F1-model_v6.pdb",
           "https://alphafold.ebi.ac.uk/files/AF-Q72LF2-F1-model_v6.pdb",
           "5a011f40df3d397f81fb776902345b0b4e687d27a543596029bb6950d5c90238")
    if include_nth1:
        yield ("assay-sources/AF-P32356-F1-model_v6.pdb",
               "https://alphafold.ebi.ac.uk/files/AF-P32356-F1-model_v6.pdb",
               "cb55430378a4ec529d2006965cd53e8afea6f3b4242abfeacb341290ce31fb00")
        yield ("assay-sources/5M4A.pdb", "https://files.rcsb.org/download/5M4A.pdb",
               "ee3718ee78ccb22854cd74d498c0ad837520093eab89c172e39ee58daa54f7ad")
        yield ("assay-sources/5N6N.pdb", "https://files.rcsb.org/download/5N6N.pdb",
               "ac2e38a53c5fc9a4e67600fc83cfa01c1ebdccd9da4a15c69443e4e5d345424a")
    for tree, base_url, files in SOURCES:
        for name, expected in files.items():
            yield f"{tree}/{name}", f"{base_url}/{name}", expected
    for url, expected in SA_WEIGHTS:
        yield "sa-mpnn/" + url.rsplit("/", 1)[1], url, expected


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=DEFAULT_ROOT, help="glycosidase stability assets directory")
    parser.add_argument("--include-nth1", action="store_true", help="Also restore the S288C Nth1 design and crystal reference structures.")
    args = parser.parse_args()
    root = args.destination
    # curl's environment bypass list takes precedence over --proxy. Keep only
    # allowed localhost entries, including for redirects from GitHub releases.
    env = os.environ.copy()
    bypass = env.get("no_proxy", env.get("NO_PROXY", "")).split(",")
    local_only = ",".join(name for name in bypass if name in {"127.0.0.1", "localhost", "::1"})
    env.update(no_proxy=local_only, NO_PROXY=local_only)
    for name, url, expected in required_files(include_nth1=args.include_nth1):
        path = root / name
        if path.is_file() and sha256(path) == expected:
            print(f"Verified {name}")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as stage:
            staged = Path(stage) / path.name
            subprocess.run([
                "curl", "--disable", "--proxy", "http://127.0.0.1:7890", "--proto", "=https",
                "--user-agent", "GX-Science/1 (research asset retrieval)",
                "--proto-redir", "=https", "--fail", "--location", "--silent", "--show-error",
                "--connect-timeout", "10", "--max-time", "1800", "--output", str(staged), url,
            ], check=True, env=env)
            if sha256(staged) != expected:
                raise ValueError(f"Upstream file differs from the registered SHA-256 for {name}")
            staged.replace(path)
            print(f"Restored {name}")


if __name__ == "__main__":
    main()
