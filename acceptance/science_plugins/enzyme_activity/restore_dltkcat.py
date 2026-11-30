#!/usr/bin/env python3
"""Restore the pinned author DLTKcat v1 source, dictionaries and CPU checkpoint."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

PRODUCT = Path(__file__).resolve().parents[3]
DEFAULT_DESTINATION = PRODUCT / "gx-h/var/science-assets/enzyme-activity/dltkcat"
UPSTREAM = "https://raw.githubusercontent.com/SizheQiu/DLTKcat/42fb1d0112137810acc1b68ab20f3be11a4718ee"
PROXY = "http://127.0.0.1:7890"

FILES = {
    "LICENSE": "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986",
    "README.md": "e9cd1eaaee731363a4f04e5a91c8368433da9c6ff118d3b571bbcce5cbb0cbf2",
    "code/DLTKcat.py": "0257a42245b0678a362510389788a0e33e021c15717ce2d2643aaf7b8c89a253",
    "code/feature_functions.py": "30cfcae239ba4ed7d2177517d006d6708d96504b4509847faa969d0763ddd426",
    "code/gen_features.py": "504c1b7fb0649132df70372fe9b8d73a05431becc94b7280c2e7cc4cefc58e33",
    "code/predict.py": "cce156e4b1b4046bd7578f197bd553213ee0a7e823d2fa9bbc4a0dbd704ca582",
    "code/train_functions.py": "13222228c645e0362816dee68ae103c84ac704c57019609ae3c51e8abcbf61b8",
    "data/dict/atom_dict.pkl": "23623acea7ca922bd0ea6ffd2c3865ecf9a55087728e38d25ccf683e124d5e68",
    "data/dict/bond_dict.pkl": "f3ab02ad942fb6bb454106aec92d51788c196b660ef8a330fbd59bc3ad3f1669",
    "data/dict/edge_dict.pkl": "df5e0ca2e791d526be2ae6ba6e82972ea122b215cddb4d8864666339a3558cab",
    "data/dict/fingerprint_dict.pkl": "9551fcdf2b2fa485d01def4dffef1517d9abb45182fdca938e638407cab16dce",
    "data/dict/word_dict.pkl": "3a073778fa5c55f257dd6b01962eba08eafe3ef4f19d921cab47e97da505b71b",
    "data/hyparams/param_2.pkl": "43b9ac02b066a8130b57471e40a506e15ddd7e552c41e9ff006ec21d4bbdef08",
    "data/performances/model_latentdim=40_outlayer=4_rmsetest=0.8854_rmsedev=0.908.pth": "3df0cbeaa901be19aa97ce4bb00f4f8612f1d54b634e152e08657e79ba79b03d"
}


def matches(path, expected):
    if not path.is_file():
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == expected


def restore(destination, local_source=None):
    root = destination / "upstream"
    env = os.environ.copy()
    bypass = env.get("no_proxy", env.get("NO_PROXY", "")).split(",")
    local_only = ",".join(name for name in bypass if name in {"127.0.0.1", "localhost", "::1"})
    env.update(no_proxy=local_only, NO_PROXY=local_only)
    for name, expected in FILES.items():
        path = root / name
        if matches(path, expected):
            print(f"Verified {name}", flush=True)
            continue
        local = local_source / name if local_source else None
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            stage = Path(directory) / path.name
            if local and matches(local, expected):
                stage.write_bytes(local.read_bytes())
                origin = "Copied local original"
            else:
                subprocess.run([
                    "curl", "--disable", "--proxy", PROXY, "--proto", "=https", "--proto-redir", "=https",
                    "--user-agent", "GX-Science/1 (research asset retrieval)",
                    "--fail", "--location", "--silent", "--show-error", "--connect-timeout", "10",
                    "--max-time", "3600", "--output", str(stage), f"{UPSTREAM}/{name}",
                ], check=True, env=env)
                if not matches(stage, expected):
                    raise ValueError(f"Author asset SHA-256 mismatch: {name}")
                origin = "Downloaded"
            stage.replace(path)
            print(f"{origin} {name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--local-source", type=Path, help="Optional previously downloaded author checkout.")
    args = parser.parse_args()
    restore(args.destination, args.local_source)


if __name__ == "__main__":
    main()
