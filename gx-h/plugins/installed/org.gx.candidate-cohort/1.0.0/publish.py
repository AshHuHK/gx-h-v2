"""Publish the normalized records of one previously supplied archive batch."""
import importlib.util
import json
from pathlib import Path
import sys


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    archive, identity_library, batch_library, out = map(Path, sys.argv[1:])
    identity = load_module("cohort_identity", identity_library)
    records = load_module("cohort_records", batch_library)
    output = records.normalize_batch(json.loads(archive.read_bytes()), identity.canonical_member)
    out.mkdir(parents=True, exist_ok=True)
    (out / "cohort-batch.json").write_text(
        json.dumps(output, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
