"""Detached GX community lead intake Job (v2)."""
import argparse
import json
from pathlib import Path
import runpy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--implementation", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    implementation = runpy.run_path(str(args.implementation))
    raw = args.source.read_bytes()
    doc = implementation["social_intake"](raw)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "community-lead.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
