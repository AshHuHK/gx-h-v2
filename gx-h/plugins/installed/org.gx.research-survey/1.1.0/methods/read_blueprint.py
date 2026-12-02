"""Read-only publisher of the verified WorkflowBlueprint/1 JSON artifact into a GX Run."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprint", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    raw = args.blueprint.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("schema") != "gx.workflow_blueprint/1":
        raise SystemExit(f"Expected gx.workflow_blueprint/1, got {doc.get('schema')!r}")

    args.out.mkdir(parents=True, exist_ok=True)
    out_bp = args.out / "workflow_blueprint.json"
    out_bp.write_bytes(raw)
    summary = {
        "schema": "gx.workflow_blueprint_receipt/1",
        "blueprint_id": doc.get("blueprint_id"),
        "workflow_blueprint_sha256": sha256(raw).hexdigest(),
        "stage_count": len(doc.get("stages") or []),
        "source_count": len(doc.get("provenance_sources") or []),
    }
    (args.out / "blueprint-receipt.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
