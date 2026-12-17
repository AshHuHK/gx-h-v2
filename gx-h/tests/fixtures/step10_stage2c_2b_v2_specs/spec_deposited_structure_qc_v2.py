"""Standalone 1A spec for isolated Benchmark 2 candidate `org.gx.deposited-structure-qc@2.0.0`."""

GX_METHOD_SPEC = {
    "package": {
        "id": "org.gx.deposited-structure-qc",
        "version": "2.0.0",
        "description": "Unified Gemmi-backed deposited single-chain backbone and macrocycle QC (@2).",
        "labels": {
            "gx_capability_collections": "archived_structure",
        },
    },
    "methods": [
        {
            "capability_id": "deposited-backbone-qc",
            "version": "2",
            "script": "scripts/qc_v2.py",
            "entry_script": "job-scripts/qc_v2.py",
            "args": ["--mode", "backbone", "--structure", "{in.structure}", "--out", "{out.dir}"],
            "outputs": [
                {
                    "name": "qc.json",
                    "kind": "file:json_report",
                    "media_type": "application/json",
                    "required": True,
                    "nature": "analysis",
                    "source_roles": ["structure"],
                },
            ],
            "method_card": {
                "family": "deposited_structure_qc",
                "mechanism": "Shared read-only gx_bio_entity.deposited_mmcif (Gemmi 0.7.5 + NumPy) backbone completeness and CA radius of gyration",
                "objective": "Measure deposited polypeptide backbone completeness and CA compactness with consistent altloc and H/D/T isotope handling",
                "estimator": "Exact heavy-atom observation counts and NumPy CA RMS radius of gyration over deterministic primary conformers",
                "training_data_lineage": "none (deterministic analytical mmCIF inspection)",
                "applicable_domain": {"randomness": {"mode": "deterministic"}},
            },
            "contract": {
                "runtime_dependencies": {
                    "requirements": {"gemmi": ">=0.7", "numpy": ">=1.26", "gx-bio-entity": ">=1.1.0"},
                    "content_digest_packages": ["gx-bio-entity"],
                },
                "summary_projection": {
                    "match_schema_prefix": "gx.deposited-backbone-qc/",
                    "copy_keys": [
                        "schema", "entry", "chain", "declared_residues", "observed_residues",
                        "alt_positions", "ca_count", "complete_backbones", "ca_radius_of_gyration_A",
                    ],
                },
            },
            "limitations": "Single-chain polypeptide scope by default; multi-chain entries report out_of_scope unless chain is selected.",
            "taxonomy": {
                "cost_class": "local_cpu",
                "implementation_mode": "analytical_deterministic",
                "aliases": ["deposited backbone QC v2", "主链完整性v2"],
                "tags": ["mmcif", "backbone_qc", "deposited_structure", "gemmi"],
                "object_tags": ["deposited_mmcif", "polypeptide"],
            },
        },
        {
            "capability_id": "deposited-macrocycle-qc",
            "version": "2",
            "script": "scripts/qc_v2.py",
            "entry_script": "job-scripts/qc_v2.py",
            "args": ["--mode", "macrocycle", "--structure", "{in.structure}", "--out", "{out.dir}"],
            "outputs": [
                {
                    "name": "qc.json",
                    "kind": "file:json_report",
                    "media_type": "application/json",
                    "required": True,
                    "nature": "analysis",
                    "source_roles": ["structure"],
                },
            ],
            "method_card": {
                "family": "deposited_structure_qc",
                "mechanism": "Shared read-only gx_bio_entity.deposited_mmcif (Gemmi 0.7.5 + NumPy) head-to-tail closure and non-neighbor heavy-atom clash check",
                "objective": "Verify deposited head-to-tail macrocycle closure declaration and endpoint geometry across all deposited models",
                "estimator": "Case-insensitive _struct_conn covale check and vectorized NumPy endpoint geometry / heavy-atom pair distance count",
                "training_data_lineage": "none (deterministic analytical mmCIF inspection)",
                "applicable_domain": {"randomness": {"mode": "deterministic"}},
            },
            "contract": {
                "runtime_dependencies": {
                    "requirements": {"gemmi": ">=0.7", "numpy": ">=1.26", "gx-bio-entity": ">=1.1.0"},
                    "content_digest_packages": ["gx-bio-entity"],
                },
                "summary_projection": {
                    "match_schema_prefix": "gx.deposited-macrocycle-qc/",
                    "copy_keys": [
                        "schema", "entry", "chain", "declared_residues", "model_count",
                        "declared_closure", "closure_link_ids", "topology", "model_1_distance_A",
                    ],
                },
            },
            "limitations": "Short single-chain cyclic peptides up to 64 declared residues.",
            "taxonomy": {
                "cost_class": "local_cpu",
                "implementation_mode": "analytical_deterministic",
                "aliases": ["deposited macrocycle QC v2", "环肽闭环核验v2"],
                "tags": ["mmcif", "macrocycle_qc", "deposited_structure", "gemmi"],
                "object_tags": ["deposited_mmcif", "macrocycle"],
            },
        },
    ],
}
