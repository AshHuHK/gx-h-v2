"""Single-file 1A plugin for isolated Benchmark 2 candidate `org.gx.polymer-record-qc@2.0.0`.

Backed strictly by shared read-only `gx_bio_entity.load_deposited_mmcif` (Gemmi 0.7.5 + NumPy).
Zero Bio.PDB.MMCIF2Dict, zero hand-rolled mmCIF parsing.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from gx_bio_entity import load_deposited_mmcif, runtime_observation_payload

GX_METHOD_SPEC = {
    "id": "org.gx.polymer-record-qc",
    "version": "2.0.0",
    "description": "Unified Gemmi-backed deposited polymer numbering, altloc, and disulfide record inventory (@2).",
    "labels": {
        "gx_capability_collections": "archived_structure",
    },
    "capability_id": "deposited-polymer-record-qc",
    "capability_version": "2",
    "entry_script": "job-scripts/polymer_record_qc_v2.py",
    "args": ["--structure", "{in.structure}", "--out", "{out.dir}"],
    "outputs": [
        {
            "name": "polymer-records.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["structure"],
        },
    ],
    "method_card": {
        "family": "deposited_polymer_record_qc",
        "mechanism": "Shared read-only gx_bio_entity.deposited_mmcif (Gemmi 0.7.5 + NumPy) polypeptide sequence scheme, occupancy, altloc, and disulfide inventory",
        "objective": "Index deposited polypeptide residue numbering, positive-occupancy observation, named conformers, and disulfide records across all polypeptide chains",
        "estimator": "Exact per-chain table projection with missing/unknown provenance and deterministic H/D/T isotope filtering",
        "training_data_lineage": "none (deterministic analytical mmCIF inspection)",
        "applicable_domain": {"randomness": {"mode": "deterministic"}},
    },
    "contract": {
        "runtime_dependencies": {
            "requirements": {"gemmi": ">=0.7", "numpy": ">=1.26", "gx-bio-entity": ">=1.0.0"},
            "content_digest_packages": ["gx-bio-entity"],
        },
        "summary_projection": {
            "match_schema_prefix": "gx.deposited-polymer-record-qc/",
            "copy_keys": [
                "schema", "entry", "model", "declared_positions",
                "observed_positions", "alt_positions", "disulfide_records", "struct_conn_present",
            ],
            "pluck_lists": {
                "chain_ids": {"source": "chains", "field": "label_asym_id"},
            },
            "static_fields": {
                "read_full_records_with": "gx_read_artifact",
            },
        },
    },
    "limitations": "Requires deposited diffraction, NMR, or microscopy experimental method metadata.",
    "taxonomy": {
        "cost_class": "local_cpu",
        "implementation_mode": "analytical_deterministic",
        "aliases": ["polymer record QC v2", "聚合物记录核验v2"],
        "tags": ["mmcif", "polymer_record_qc", "deposited_structure", "gemmi"],
        "object_tags": ["deposited_mmcif", "polypeptide"],
    },
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    view = load_deposited_mmcif(args.structure)
    result = view.polymer_record_summary()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "polymer-records.json").write_text(
        json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8"
    )
    (args.out / "gx-runtime-observation.json").write_text(
        json.dumps(runtime_observation_payload(), sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
