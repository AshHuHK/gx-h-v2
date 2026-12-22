#!/usr/bin/env python3
"""BindCraft2 multi-modality binder design plugin (`bindcraft2-binder-design@1`).

Single-source GX thin-compiled capability over PacesaLab/BindCraft2 v1.0.4 + PEP 660
`gx_bio_entity` + Gemmi (verified by `org.gx.bio.structure_verifier/2`):
  - Declarative fixed optional slots (`structure`, `target_spec`, optional `detarget_structure?`,
    `scaffold_structure?`, `campaign_overrides?`) — zero `grouped_inputs`, zero `gx_core` edits.
  - Member-level `modality` / `properties` / `core_profile` validation plus upstream BindCraft2
    fail-fast `preflight_campaign` before any GPU compute, returning full permitted vocabularies
    on refusal.
  - Explicit child-process environment hygiene: strips leaked `BINDCRAFT_WORKER_*` / GPU fan-out
    variables, preserves `CUDA_VISIBLE_DEVICES`, pins offline `BINDCRAFT_AF2_PARAMS` and per-card
    `JAX_COMPILATION_CACHE_DIR`.
  - Honest evidence emission: publishes `candidate-cohort.json` (`gx.candidate_cohort/4` with
    explicit `architecture_family="alphafold2"`, `stage_role="generation"`), `campaign-summary.json`
    (co-reporting `trajectories_attempted`, `refolded_candidates`, `accepted`,
    `autotuned_trajectories`, `desperation_rungs_used`), `campaign-metadata.json`, optional
    `top-candidate.cif` & `structures/`, and `upstream-run.log`.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

import gx_bio_entity as gbe

CAPABILITY = "bindcraft2-binder-design@1"
ENV_ID = "BindCraft2"

AF2_CAMPAIGN_WEIGHTS: dict[str, tuple[str, int]] = {
    "params_model_1_multimer_v3.npz": (
        "611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959",
        373043148,
    ),
    "params_model_2_multimer_v3.npz": (
        "51362b0844382ae0f5720c59b81dd13a43eea40fbf9995dd2573bdab88865378",
        373043148,
    ),
    "params_model_3_multimer_v3.npz": (
        "46d9bcad288edc7ad5a6362ee8e5f84307a69712e00e6c36b1ef9daf96ebc9ce",
        373043148,
    ),
    "params_model_4_multimer_v3.npz": (
        "59bdabd2d69c07fe26b37882d544acbd1b9f89f196828f4220da49e0610b572c",
        373043148,
    ),
    "params_model_5_multimer_v3.npz": (
        "917742be5a105d6b80f13f1f13f20459f27ec3fdcd34ea088b359f4502d6177f",
        373043148,
    ),
    "params_model_1_ptm.npz": (
        "5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84",
        373103340,
    ),
    "params_model_2_ptm.npz": (
        "23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398",
        373103340,
    ),
}

STRIPPED_WORKER_ENV_VARS: tuple[str, ...] = (
    "BINDCRAFT_WORKER_ID",
    "BINDCRAFT_WORKER_COUNT",
    "BINDCRAFT_BINDER_LENGTHS",
    "BINDCRAFT_WORKER_CPUS",
    "BINDCRAFT_GPU_IDS",
    "BINDCRAFT_DESIGN_WORKERS",
    "BINDCRAFT_WORKERS_PER_GPU",
    "BINDCRAFT_MAX_WORKERS_PER_GPU",
)

FORBIDDEN_OVERRIDE_KEYS = frozenset({
    "project_folder",
    "gpu_ids",
    "targets",
    "binder_scaffold",
})

GX_METHOD_SPEC = {
    "id": "org.gx.model-bindcraft2",
    "version": "1.0.0",
    "description": "BindCraft2 v1.0.4 multi-modality JAX/AF2+ProteinMPNN binder design (de novo binders, cyclic peptides, scaffolds, oligomers, detargeting) with persistent XLA compile cache, fail-fast preflight, and gx.candidate_cohort/4 evidence.",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "protein_design,macrocycle_design",
        "gx_capability_tags": "binder_design,protein_design,macrocycle_design,cyclic_peptide,bindcraft2,af2_hallucination,proteinmpnn,multi_modality,detargeting,fold_conditioning",
        "gx_capability_tags_zh": "结合蛋白设计,环肽设计,大环肽设计,多模态设计,反选择设计,支架条件设计",
    },
    "capability_id": "bindcraft2-binder-design",
    "capability_version": "1",
    "env_id": "BindCraft2",
    "entry_script": "job-scripts/bindcraft2_design.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--structure",
        "{in.structure}",
        "--target-spec",
        "{in.target_spec}",
        "--detarget-structure={in.detarget_structure?}",
        "--scaffold-structure={in.scaffold_structure?}",
        "--campaign-overrides={in.campaign_overrides?}",
        "--bindcraft2-code",
        "{data.0}",
        "--af2-params",
        "{data.1}",
        "--xla-cache",
        "{data.2}",
        "--modality",
        "{param.modality}",
        "--properties={param.properties}",
        "--core-profile={param.core_profile}",
        "--binder-length-min",
        "{param.binder_length_min}",
        "--binder-length-max",
        "{param.binder_length_max}",
        "--number-of-final-designs",
        "{param.number_of_final_designs}",
        "--max-trajectories",
        "{param.max_trajectories}",
        "--campaign-seed",
        "{param.campaign_seed}",
        "--workers-per-gpu",
        "{param.workers_per_gpu}",
        "--detarget-chains={param.detarget_chains}",
        "--trajectory-only",
        "{param.trajectory_only}",
        "--out",
        "{out.dir}",
    ],
    "launch_env": {
        "XLA_PYTHON_CLIENT_PREALLOCATE": "false",
        "TF_CPP_MIN_LOG_LEVEL": "2",
        "MPLBACKEND": "Agg",
    },
    "parameter_defaults": {
        "modality": "binder",
        "properties": "",
        "core_profile": "",
        "binder_length_min": 0,
        "binder_length_max": 0,
        "number_of_final_designs": 1,
        "max_trajectories": 2,
        "campaign_seed": 0,
        "workers_per_gpu": 1,
        "detarget_chains": "",
        "trajectory_only": "false",
    },
    "resources": {
        "cpu_threads": 4,
        "wall_seconds": 1800,
        "memory_mib": 32768,
        "gpu": {
            "scope": "generative_protein_design",
            "memory_mib": 24576,
        },
    },
    "weights": [
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_1_multimer_v3.npz",
            "sha256": "611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959",
            "bytes": 373043148,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_1_multimer_v3.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_2_multimer_v3.npz",
            "sha256": "51362b0844382ae0f5720c59b81dd13a43eea40fbf9995dd2573bdab88865378",
            "bytes": 373043148,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_2_multimer_v3.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_3_multimer_v3.npz",
            "sha256": "46d9bcad288edc7ad5a6362ee8e5f84307a69712e00e6c36b1ef9daf96ebc9ce",
            "bytes": 373043148,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_3_multimer_v3.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_4_multimer_v3.npz",
            "sha256": "59bdabd2d69c07fe26b37882d544acbd1b9f89f196828f4220da49e0610b572c",
            "bytes": 373043148,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_4_multimer_v3.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_5_multimer_v3.npz",
            "sha256": "917742be5a105d6b80f13f1f13f20459f27ec3fdcd34ea088b359f4502d6177f",
            "bytes": 373043148,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_5_multimer_v3.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_1_ptm.npz",
            "sha256": "5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84",
            "bytes": 373103340,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_1_ptm.",
        },
        {
            "path": "{harness}/var/science-weights/af2/params/params_model_2_ptm.npz",
            "sha256": "23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398",
            "bytes": 373103340,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of local AF2 model_2_ptm.",
        },
    ],
    "required_data": [
        "{harness}/var/science-code/bindcraft2",
        "{harness}/var/science-weights/af2/params",
        "{harness}/var/science-data/bindcraft2-xla-cache",
    ],
    "outputs": [
        {
            "name": "candidate-cohort.json",
            "kind": "file:gx_candidate_cohort",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["structure", "target_spec"],
            "metric_specs": {
                "trajectories_attempted": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/trajectories_attempted",
                    "unit": "1",
                    "places": 0,
                    "scope": {
                        "cohort": "/cohort_id",
                        "target": "/target_id",
                        "capability": "/produced_by/capability",
                    },
                },
                "refolded_candidates": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/refolded_candidates",
                    "unit": "1",
                    "places": 0,
                    "scope": {
                        "cohort": "/cohort_id",
                        "target": "/target_id",
                        "capability": "/produced_by/capability",
                    },
                },
                "accepted_designs": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/accepted",
                    "unit": "1",
                    "places": 0,
                    "scope": {
                        "cohort": "/cohort_id",
                        "target": "/target_id",
                        "capability": "/produced_by/capability",
                    },
                },
                "desperation_rungs_used": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/desperation_rungs_used",
                    "unit": "1",
                    "places": 0,
                    "scope": {
                        "cohort": "/cohort_id",
                        "target": "/target_id",
                        "capability": "/produced_by/capability",
                    },
                },
                "autotuned_trajectories": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/autotuned_trajectories",
                    "unit": "1",
                    "places": 0,
                    "scope": {
                        "cohort": "/cohort_id",
                        "target": "/target_id",
                        "capability": "/produced_by/capability",
                    },
                },
            },
        },
        {
            "name": "campaign-summary.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["structure", "target_spec"],
        },
        {
            "name": "campaign-metadata.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "observed",
            "source_roles": ["structure", "target_spec"],
        },
        {
            "name": "top-candidate.cif",
            "kind": "file:mmcif_structure",
            "required": False,
            "nature": "model_prediction",
            "source_roles": ["structure", "target_spec"],
        },
        {
            "name": "structures",
            "kind": "dir:mmcif_structure",
            "required": False,
            "nature": "model_prediction",
            "source_roles": ["structure", "target_spec"],
        },
        {
            "name": "upstream-run.log",
            "kind": "file:upstream_log",
            "required": True,
            "nature": "observed",
            "source_roles": ["structure"],
        },
    ],
    "method_card": {
        "family": "binder_interface_design",
        "objective": "Run PacesaLab/BindCraft2 multi-modality binder design (de novo miniprotein, cyclic peptide, linear peptide, VHH/Fab/scFv/ARP scaffolded, homo-oligomer, multidomain, induced-fit, fold-switch, negative-selection detargeting) using JAX AF2 hallucination + ProteinMPNN redesign + held-out AF2 validation without PyRosetta.",
        "mechanism": "Translates gx.target_spec/1 plus optional detarget_structure, scaffold_structure, and campaign_overrides into BindCraft2's layered preset settings, validates modalities/properties and upstream preflight before GPU allocation, runs bindcraft.cli design with stripped worker env vars and per-GPU persistent JAX_COMPILATION_CACHE_DIR, and emits Draft 2020-12 gx.candidate_cohort/4 verified by org.gx.bio-verifier@2.0.0.",
        "estimator": "Separate campaign counts and ranking metrics: trajectories_attempted, refolded_candidates, accepted, autotuned_trajectories, desperation_rungs_used, i_pDAE, i_pTM, pLDDT, i_pAE, and Cyclic_Closure_Distance (when cyclic_peptide is active). Internal AF2 validation is NOT cross-architecture orthogonal.",
        "training_data_lineage": "Offline AlphaFold 2.3.2 multimer_v3 (1..5) and pTM (1..2) parameters under science-weights/af2/params plus BindCraft2's bundled ProteinMPNN weights (neutral/negative/positive v_48_020).",
        "applicable_domain": {
            "structure": {
                "accepts": "Protein target PDB or mmCIF paired with gx.target_spec/1, plus optional detarget_structure, scaffold_structure, and campaign_overrides JSON.",
                "randomness": {
                    "mode": "seeded",
                    "seed_parameter": "campaign_seed",
                },
            },
        },
    },
    "applicable_domain": {
        "gx.science_handoff/1": {
            "port_purposes": {
                "structure": "general_downstream",
                "target_spec": "audit_readonly",
                "detarget_structure": "general_downstream",
                "scaffold_structure": "general_downstream",
                "campaign_overrides": "audit_readonly",
                "default": "general_downstream",
            },
        },
    },
    "contract": {
        "verifier": {
            "id": "org.gx.bio.structure_verifier/2",
            "digest": "5ba25ac6f9f8627b4d348237715987cb2d77d82929eff55420600f2afe6cce42",
        },
        "runtime_dependencies": {
            "requirements": {
                "bindcraft": ">=1.0.4",
                "jax": ">=0.4.30",
                "gemmi": ">=0.7.0",
                "gx-bio-entity": ">=1.0.0",
            },
            "content_digest_packages": ["gx-bio-entity"],
        },
        "input_slots": {
            "structure": {"object_type": "bio.structure/1"},
            "target_spec": {"object_type": "bio.target_spec/1"},
            "detarget_structure": {"object_type": "bio.structure/1"},
            "scaffold_structure": {"object_type": "bio.structure/1"},
            "campaign_overrides": {"object_type": "bio.bindcraft2_overrides/1"},
        },
        "output_slots": {
            "candidate-cohort.json": {"object_type": "bio.candidate_cohort/4"},
            "top-candidate.cif": {"object_type": "bio.structure/1"},
        },
        "parameter_specs": {
            "modality": {
                "type": "str",
                "description": "BindCraft2 modality preset or comma-separated combination (e.g. 'binder', 'cyclic_peptide', 'peptide', 'VHH', 'Fab', 'scFv', 'ARP', 'homo_oligomer', 'multidomain', 'induced_fit', 'fold_switch', 'large_binder'). Validated at preflight against shipped presets.",
            },
            "properties": {
                "type": "str",
                "description": "Optional comma-separated BindCraft2 design property presets (e.g. 'forced_targeting,hard_target,disulfide_staple,humanize,protease_stable,termini_accessible,termini_together,mixed_topology,large_complex'). Validated at preflight.",
            },
            "core_profile": {
                "type": "str",
                "choices": ["", "benchmark"],
                "description": "Optional BindCraft2 core profile ('benchmark' for reproducible benchmark defaults, or '' for standard default).",
            },
            "binder_length_min": {
                "type": "int",
                "min": 0,
                "description": "Minimum binder length in residues (0 = inherit modality preset default).",
            },
            "binder_length_max": {
                "type": "int",
                "min": 0,
                "description": "Maximum binder length in residues (0 = inherit modality preset default).",
            },
            "number_of_final_designs": {
                "type": "int",
                "min": 1,
                "description": "Target count of accepted designs (>= 1).",
            },
            "max_trajectories": {
                "type": "int",
                "min": 1,
                "description": "Maximum gradient trajectories to attempt (>= 1).",
            },
            "campaign_seed": {
                "type": "int",
                "min": 0,
                "description": "Non-negative integer seed for BindCraft2 trajectory PRNG folding.",
            },
            "workers_per_gpu": {
                "type": "int",
                "min": 1,
                "description": "BindCraft2 design workers per visible GPU (>= 1; default 1 for deterministic single-worker runs).",
            },
            "detarget_chains": {
                "type": "str",
                "description": "Optional comma-separated chain IDs on detarget_structure for negative selection (empty = all polymer chains).",
            },
            "trajectory_only": {
                "type": "str",
                "choices": ["true", "false"],
                "description": "If 'true', run hallucination trajectories without ProteinMPNN redesign or acceptance filtering.",
            },
        },
        "summary_projection": {
            "match_schema_prefix": "gx.bindcraft2_campaign_summary/",
            "copy_keys": [
                "schema",
                "capability",
                "bindcraft2_version",
                "modality",
                "properties",
                "core_profile",
                "trajectory_only",
                "campaign_outcome",
                "trajectories_attempted",
                "refolded_candidates",
                "accepted",
                "autotuned_trajectories",
                "desperation_rungs_used",
                "top_design_id",
                "top_i_pdae",
                "top_iptm",
                "top_plddt",
                "top_ipae",
                "top_cyclic_closure_distance",
                "architecture_family",
                "requires_non_af2_orthogonal_validation",
                "xla_cache_dir",
                "elapsed_seconds",
            ],
            "static_fields": {
                "summary_projected": True,
            },
        },
    },
    "licence": "GX release source driving PacesaLab/BindCraft2 (MIT), AlphaFold 2.3.2 parameters (CC BY 4.0), and ProteinMPNN weights (MIT) strictly offline.",
    "licence_basis": "BindCraft2 is distributed under MIT by PacesaLab; AF2 parameters are CC BY 4.0 held offline under science-weights/af2/params.",
    "limitations": "Canonical L-amino-acid design only (no D-amino acids, N-methylation, or non-canonical chemical bridges). BindCraft2 uses AlphaFold2 multimer_v3 and pTM weights for both hallucination and internal refolding, so every accepted design has architecture_family='alphafold2' and requires at least one non-AF2 orthogonal refolder (Protenix, Boltz-2, or AF3) for cross-architecture verification. Sets XLA_FLAGS='--xla_gpu_enable_command_buffer=' in the child process for CUDA 12.4 driver compatibility with cuDNN 9.x. Computational acceptance metrics (i_pDAE, i_pTM, i_pAE, pLDDT) do not establish experimental binding affinity, solubility, or expression. When desperation rungs trigger on hard targets, accepted designs carry lower wet-lab success probability and desperation_rungs_used is co-reported alongside scores.",
}


class Refused(Exception):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_bool(raw: str, name: str) -> bool:
    low = str(raw or "").strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"parameter '{name}' must be 'true' or 'false', got {raw!r}")


def _csv_tokens(raw: str) -> list[str]:
    return [tok.strip() for tok in str(raw or "").split(",") if tok.strip()]


def _float_or_none(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        v = float(str(raw).split(";")[0].strip())
    except (TypeError, ValueError):
        return None
    return v if (v == v and abs(v) != float("inf")) else None


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _verify_af2_weights(af2_params_dir: Path) -> list[dict[str, Any]]:
    verified: list[dict[str, Any]] = []
    for fname, (exp_sha, exp_bytes) in AF2_CAMPAIGN_WEIGHTS.items():
        fpath = (af2_params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"AF2 weight {fname} missing or wrong size under {af2_params_dir}")
        got = _sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"AF2 weight {fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def _extract_target_chains_and_sites(
    spec: Mapping[str, Any],
    structure_path: Path,
) -> tuple[str, list[str], str, str]:
    bundle = gbe.parse_structure(structure_path)
    polymers = bundle.polymers()
    poly_by_ch = {p.auth_asym_id: p for p in polymers}
    if not poly_by_ch:
        raise Refused(f"Input structure {structure_path.name} contains no canonical protein chains")

    target_id = str(spec.get("target_id") or structure_path.stem).strip() or "target"
    spec_targets = [
        str(e["chain"]).strip()
        for e in (spec.get("entities") or ())
        if isinstance(e, Mapping) and e.get("role") in ("target", "receptor") and str(e.get("chain") or "").strip()
    ]
    if spec_targets:
        missing = [c for c in spec_targets if c not in poly_by_ch]
        if missing:
            raise Refused(
                f"target_spec names target chain(s) {missing} absent from {structure_path.name} "
                f"(available polymer chains: {sorted(poly_by_ch)})"
            )
        target_chains = list(dict.fromkeys(spec_targets))
    else:
        target_chains = [max(poly_by_ch, key=lambda c: len(poly_by_ch[c].residue_details))]

    def _fmt_sites(raw_sites: Any) -> str:
        tokens: list[str] = []
        if isinstance(raw_sites, str):
            tokens = _csv_tokens(raw_sites)
        elif isinstance(raw_sites, list):
            for item in raw_sites:
                if isinstance(item, str) and item.strip():
                    tokens.append(item.strip())
                elif isinstance(item, Mapping):
                    ch = str(item.get("chain") or "").strip()
                    res = item.get("resseq") if item.get("resseq") is not None else item.get("residue")
                    if res is not None:
                        tokens.append(f"{ch}{res}" if ch else str(res))
        return ",".join(tokens)

    hotspots = _fmt_sites(spec.get("hotspot_residues") or spec.get("hotspots"))
    coldspots = _fmt_sites(spec.get("forbidden_residues") or spec.get("coldspots"))
    return target_id, target_chains, hotspots, coldspots


def _gpu_cache_slug() -> str:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        first = out.splitlines()[0].strip() if out else "gpu"
    except Exception:
        first = "gpu"
    slug = re.sub(r"[^A-Za-z0-9]+", "_", first).strip("_")
    return slug or "gpu"


def _build_child_env(
    *,
    af2_params_dir: Path,
    xla_cache_dir: Path,
) -> tuple[dict[str, str], dict[str, Any]]:
    env = dict(os.environ)
    stripped: list[str] = []
    for k in STRIPPED_WORKER_ENV_VARS:
        if k in env:
            env.pop(k, None)
            stripped.append(k)
    env["BINDCRAFT_AF2_PARAMS"] = str(af2_params_dir.resolve())
    env["JAX_COMPILATION_CACHE_DIR"] = str(xla_cache_dir.resolve())
    env["XLA_PYTHON_CLIENT_PREALLOCATE"] = "false"
    existing_xla = env.get("XLA_FLAGS", "").strip()
    if "--xla_gpu_enable_command_buffer" not in existing_xla:
        env["XLA_FLAGS"] = (f"{existing_xla} --xla_gpu_enable_command_buffer=").strip()
    env["TF_CPP_MIN_LOG_LEVEL"] = "2"
    env["MPLBACKEND"] = "Agg"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    hygiene = {
        "stripped_vars_present_in_parent": stripped,
        "stripped_vars_guaranteed_absent": list(STRIPPED_WORKER_ENV_VARS),
        "cuda_visible_devices_preserved": env.get("CUDA_VISIBLE_DEVICES"),
        "bindcraft_af2_params": env["BINDCRAFT_AF2_PARAMS"],
        "jax_compilation_cache_dir": env["JAX_COMPILATION_CACHE_DIR"],
        "xla_flags": env["XLA_FLAGS"],
    }
    return env, hygiene


def _validate_presets_and_build_settings(
    *,
    bindcraft2_code: Path,
    target_id: str,
    structure_path: Path,
    target_chains: list[str],
    hotspots: str,
    coldspots: str,
    detarget_path: Path | None,
    detarget_chains: str,
    scaffold_path: Path | None,
    overrides_path: Path | None,
    modality_raw: str,
    properties_raw: str,
    core_profile: str,
    binder_length_min: int,
    binder_length_max: int,
    number_of_final_designs: int,
    max_trajectories: int,
    campaign_seed: int,
    workers_per_gpu: int,
    trajectory_only: bool,
    project_folder: Path,
) -> tuple[dict[str, Any], list[str], list[str], dict[str, list[str]]]:
    settings_root = bindcraft2_code / "settings"
    valid_modalities = sorted(p.stem for p in (settings_root / "modality").glob("*.json"))
    valid_properties = sorted(p.stem for p in (settings_root / "property").glob("*.json"))
    valid_cores = sorted(
        p.stem for p in (settings_root / "core").glob("*.json") if p.stem not in ("default", "reference")
    )
    vocabularies = {
        "modality": valid_modalities,
        "properties": valid_properties,
        "core_profile": valid_cores,
    }

    modalities = _csv_tokens(modality_raw) or ["binder"]
    bad_modalities = [m for m in modalities if m not in valid_modalities]
    if bad_modalities:
        raise Refused(
            f"parameter 'modality' got unsupported value(s) {bad_modalities!r}; "
            f"allowed choices: {valid_modalities}"
        )

    properties = _csv_tokens(properties_raw)
    bad_properties = [p for p in properties if p not in valid_properties]
    if bad_properties:
        raise Refused(
            f"parameter 'properties' got unsupported value(s) {bad_properties!r}; "
            f"allowed choices: {valid_properties}"
        )

    core = str(core_profile or "").strip()
    if core and core not in valid_cores:
        raise Refused(
            f"parameter 'core_profile' got unsupported value {core!r}; "
            f"allowed choices: {['', *valid_cores]}"
        )

    if binder_length_min < 0 or binder_length_max < 0:
        raise Refused("binder_length_min and binder_length_max must be >= 0")
    if binder_length_min > 0 and binder_length_max > 0 and binder_length_min > binder_length_max:
        raise Refused(
            f"binder_length_min ({binder_length_min}) exceeds binder_length_max ({binder_length_max})"
        )

    targets: list[dict[str, Any]] = [
        {
            "name": re.sub(r"[^A-Za-z0-9_]+", "_", target_id).strip("_") or "target",
            "target_path": str(structure_path.resolve()),
            "chains": ",".join(target_chains),
            **({"hotspots": hotspots} if hotspots else {}),
            **({"coldspots": coldspots} if coldspots else {}),
        }
    ]
    if detarget_path is not None:
        if not detarget_path.is_file():
            raise Refused(f"detarget_structure does not exist: {detarget_path}")
        dt_chains = detarget_chains.strip()
        if not dt_chains:
            dt_bundle = gbe.parse_structure(detarget_path)
            dt_chains = ",".join(p.auth_asym_id for p in dt_bundle.polymers())
            if not dt_chains:
                raise Refused(f"detarget_structure {detarget_path.name} contains no canonical protein chains")
        targets.append({
            "name": "detarget",
            "target_path": str(detarget_path.resolve()),
            "chains": dt_chains,
            "objective": "detarget",
            "weight": -1.0,
        })

    req: dict[str, Any] = {
        "campaign_name": re.sub(r"[^A-Za-z0-9_]+", "_", target_id).strip("_") or "gx_bc2",
        "modality": modalities if len(modalities) > 1 else modalities[0],
        "targets": targets,
        "number_of_final_designs": int(number_of_final_designs),
        "max_trajectories": int(max_trajectories),
        "campaign_seed": int(campaign_seed),
        "workers_per_gpu": int(workers_per_gpu),
        "auto_multi_gpu": int(workers_per_gpu) > 1,
        "trajectory_only": bool(trajectory_only),
        "save_design_trajectory": True if trajectory_only else False,
        "save_design_animations": False,
        "save_design_frames": False,
        "save_loss_plots": False,
        "resume": False,
        "project_folder": str(project_folder.resolve()),
    }
    if core:
        req["core"] = core
    for prop in properties:
        req[prop] = True
    if binder_length_min > 0 or binder_length_max > 0:
        lo = binder_length_min if binder_length_min > 0 else binder_length_max
        hi = binder_length_max if binder_length_max > 0 else binder_length_min
        req["binder_lengths"] = [int(lo)] if lo == hi else [int(lo), int(hi)]
    if scaffold_path is not None:
        if not scaffold_path.is_file():
            raise Refused(f"scaffold_structure does not exist: {scaffold_path}")
        req["binder_scaffold"] = str(scaffold_path.resolve())

    if overrides_path is not None:
        if not overrides_path.is_file():
            raise Refused(f"campaign_overrides file does not exist: {overrides_path}")
        try:
            ov = json.loads(overrides_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Refused(f"campaign_overrides is not valid JSON: {exc}") from exc
        if not isinstance(ov, dict):
            raise Refused("campaign_overrides must be a JSON object")
        forbidden_used = sorted(set(ov) & FORBIDDEN_OVERRIDE_KEYS)
        if forbidden_used:
            raise Refused(
                f"campaign_overrides may not override GX-managed keys {forbidden_used}; "
                "pass structures via input slots and GPU isolation via host scheduler"
            )
        req.update(ov)

    return req, modalities, properties, vocabularies


def _max_desperation_rung_from_log(log_text: str) -> int:
    rungs = [int(m.group(1)) for m in re.finditer(r"desperation:\s+rung\s+(\d+)\s+of\s+\d+", log_text)]
    return max(rungs, default=0)


def _find_design_cif(search_dir: Path, design_id: str) -> Path | None:
    if not search_dir.is_dir():
        return None
    exact = search_dir / f"{design_id}.cif"
    if exact.is_file():
        return exact
    for cand in sorted(search_dir.glob(f"{design_id}*.cif")):
        if not cand.name.endswith("_monomer.cif"):
            return cand
    return None


def _assess_and_record_candidates(
    *,
    out_dir: Path,
    project_folder: Path,
    spec: Mapping[str, Any],
    input_structure: Path,
    input_structure_sha: str,
    target_spec_sha: str,
    target_chains: list[str],
    is_cyclic: bool,
    trajectory_only: bool,
    ranked_rows: list[dict[str, str]],
    trajectory_rows: list[dict[str, str]],
    cohort_id: str,
    modality_label: str,
) -> tuple[list[dict[str, Any]], Path | None, dict[str, Any]]:
    structures_dir = out_dir / "structures"
    candidates: list[dict[str, Any]] = []
    top_cif_out: Path | None = None
    top_metrics: dict[str, Any] = {}
    chemistry = "head_to_tail_amide" if is_cyclic else "linear"

    ranked_dir = project_folder / "3_Ranked"
    traj_dir = project_folder / "1_Trajectories"

    # Prefer accepted designs in 3_Ranked; for trajectory_only runs emit trajectory.cif poses honestly marked non-accepted.
    source_records: list[tuple[str, dict[str, str], Path, bool]] = []
    if ranked_rows:
        for row in ranked_rows:
            did = str(row.get("design") or "").strip()
            cif = _find_design_cif(ranked_dir, did) if did else None
            if cif is not None:
                source_records.append((did, row, cif, True))
    elif trajectory_only and trajectory_rows:
        for row in trajectory_rows:
            did = str(row.get("design") or "").strip()
            if not did:
                continue
            tdir = traj_dir / did
            cif = _find_design_cif(tdir, f"{did}_trajectory") or _find_design_cif(tdir, did)
            if cif is not None:
                source_records.append((did, row, cif, False))

    if source_records:
        structures_dir.mkdir(parents=True, exist_ok=True)

    for idx, (did, row, src_cif, is_accepted) in enumerate(source_records):
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", did).strip("_") or f"design_{idx:03d}"
        dst_cif = structures_dir / f"{safe_name}.cif"
        shutil.copyfile(src_cif, dst_cif)
        cif_sha = _sha256_file(dst_cif)
        rel_cif = f"structures/{dst_cif.name}"

        if idx == 0:
            top_cif_out = out_dir / "top-candidate.cif"
            shutil.copyfile(dst_cif, top_cif_out)

        bundle = gbe.parse_structure(dst_cif)
        polys = bundle.polymers()
        poly_by_ch = {p.auth_asym_id: p for p in polys}
        rec_chains = [c for c in target_chains if c in poly_by_ch]
        binder_chains = [p.auth_asym_id for p in polys if p.auth_asym_id not in rec_chains]
        if not binder_chains and polys:
            binder_chains = [polys[-1].auth_asym_id]
        binder_ch = binder_chains[0] if binder_chains else "B"
        binder_inst = poly_by_ch.get(binder_ch)
        binder_seq = (
            str(row.get("Binder_Sequence") or "").replace("/", "").strip().upper()
            or (binder_inst.sequence if binder_inst is not None else "")
        )

        assessed = gbe.assess_complex(
            dst_cif,
            target_spec=spec,
            reference_structure_path=input_structure,
            binder_chains=binder_chains,
            receptor_chains=rec_chains,
            chemistry=chemistry,
        )
        closure = dict(assessed["closure"])
        closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)

        i_pdae = _float_or_none(row.get("i_pDAE"))
        iptm = _float_or_none(row.get("i_pTM"))
        plddt = _float_or_none(row.get("pLDDT"))
        ptm = _float_or_none(row.get("pTM"))
        ipae = _float_or_none(row.get("i_pAE"))
        cyc_dist = _float_or_none(row.get("Cyclic_Closure_Distance")) or closure.get("bond_length_angstrom")

        if idx == 0:
            top_metrics = {
                "top_design_id": did,
                "top_i_pdae": i_pdae,
                "top_iptm": iptm,
                "top_plddt": plddt,
                "top_ipae": ipae,
                "top_cyclic_closure_distance": cyc_dist,
            }

        canon_key = gbe.canonical_cyclic_key(
            binder_seq,
            chemistry,
            comp_ids=binder_inst.comp_ids if binder_inst is not None else (),
        )
        member_id = f"bc2-{idx:03d}-{safe_name[:40]}"
        eval_id = "eval-" + hashlib.sha256(
            f"{CAPABILITY}|{cohort_id}|{canon_key}|{cif_sha}".encode("utf-8")
        ).hexdigest()[:24]

        raw_measurements: dict[str, float | None] = {
            "i_pdae": i_pdae,
            "iptm": iptm,
            "plddt": plddt,
            "ptm": ptm,
            "ipae": ipae,
            "closure_bond_length_angstrom": float(cyc_dist) if cyc_dist is not None else None,
        }
        scores = [
            {"metric": "i_pDAE", "value": i_pdae, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
            {"metric": "i_pTM", "value": iptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
            {"metric": "pLDDT", "value": plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
            {"metric": "i_pAE", "value": ipae, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
            {"metric": "pTM", "value": ptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        ]
        if is_cyclic:
            scores.append({
                "metric": "closure_bond_length_angstrom",
                "value": float(cyc_dist) if cyc_dist is not None else None,
                "unit": "angstrom",
                "capability": CAPABILITY,
                "higher_is_better": False,
            })

        insuff_reason = (
            "BindCraft2 internal AF2 validation is same-architecture (alphafold2); requires >=1 non-AF2 orthogonal refolder (Protenix, Boltz-2, or AF3)."
            if is_accepted
            else "BindCraft2 trajectory_only hallucination pose (no ProteinMPNN redesign or acceptance filter applied)."
        )
        candidates.append({
            "candidate_id": member_id,
            "sequence": binder_seq,
            "chemistry": chemistry,
            "canonical_entity_key": canon_key,
            "provenance_routes": [{
                "stage": "generation",
                "capability": CAPABILITY,
                "note": f"BindCraft2 modality={modality_label} design={did} accepted={is_accepted}",
            }],
            "states": [{
                "member_id": member_id,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "files": [
                    {"artifact_ref": rel_cif, "format": "mmcif", "sha256": cif_sha},
                ],
                "chain_mapping": {
                    "binder_chain": binder_ch,
                    "receptor_chains": rec_chains,
                },
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(binder_inst.comp_ids) if binder_inst is not None else [],
                    "member_entity_sha256": assessed["member_entity_sha256"],
                    "input_structure_sha256": input_structure_sha,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": closure,
                "chirality_verification": assessed["chirality"],
                "verdicts": {
                    "geometry_verdict": "PASS" if is_accepted else "INSUFFICIENT_EVIDENCE",
                    "overall_verdict": "INSUFFICIENT_EVIDENCE",
                    "passed_all": False,
                    "rejection_reasons": [],
                    "insufficient_evidence_reasons": [insuff_reason],
                },
                "scores": scores,
                "raw_measurements": raw_measurements,
            }],
        })

    return candidates, top_cif_out, top_metrics


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--detarget-structure", default="")
    ap.add_argument("--scaffold-structure", default="")
    ap.add_argument("--campaign-overrides", default="")
    ap.add_argument("--bindcraft2-code", required=True, type=Path)
    ap.add_argument("--af2-params", required=True, type=Path)
    ap.add_argument("--xla-cache", required=True, type=Path)
    ap.add_argument("--modality", default="binder")
    ap.add_argument("--properties", default="")
    ap.add_argument("--core-profile", default="")
    ap.add_argument("--binder-length-min", type=int, default=0)
    ap.add_argument("--binder-length-max", type=int, default=0)
    ap.add_argument("--number-of-final-designs", type=int, default=1)
    ap.add_argument("--max-trajectories", type=int, default=2)
    ap.add_argument("--campaign-seed", type=int, default=0)
    ap.add_argument("--workers-per-gpu", type=int, default=1)
    ap.add_argument("--detarget-chains", default="")
    ap.add_argument("--trajectory-only", default="false")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()

    trajectory_only = _parse_bool(args.trajectory_only, "trajectory_only")
    if args.number_of_final_designs < 1:
        raise Refused(f"number_of_final_designs must be >= 1, got {args.number_of_final_designs}")
    if args.max_trajectories < 1:
        raise Refused(f"max_trajectories must be >= 1, got {args.max_trajectories}")
    if args.workers_per_gpu < 1:
        raise Refused(f"workers_per_gpu must be >= 1, got {args.workers_per_gpu}")
    if not args.structure.is_file():
        raise Refused(f"Input structure not found: {args.structure}")
    if not args.target_spec.is_file():
        raise Refused(f"Input target_spec not found: {args.target_spec}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    screening = spec.get("screening")
    if isinstance(screening, Mapping) and screening.get("decision") not in (None, "permitted"):
        raise Refused(f"Target screening decision is {screening.get('decision')!r}, expected 'permitted'")

    verified_weights = _verify_af2_weights(args.af2_params)
    target_id, target_chains, hotspots, coldspots = _extract_target_chains_and_sites(spec, args.structure)
    input_structure_sha = _sha256_file(args.structure)
    target_spec_sha = _sha256_file(args.target_spec)

    detarget_path = Path(args.detarget_structure) if args.detarget_structure.strip() else None
    scaffold_path = Path(args.scaffold_structure) if args.scaffold_structure.strip() else None
    overrides_path = Path(args.campaign_overrides) if args.campaign_overrides.strip() else None

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    gpu_cache_dir = (args.xla_cache.resolve() / _gpu_cache_slug())
    gpu_cache_dir.mkdir(parents=True, exist_ok=True)
    child_env, env_hygiene = _build_child_env(
        af2_params_dir=args.af2_params,
        xla_cache_dir=gpu_cache_dir,
    )

    with tempfile.TemporaryDirectory(prefix="gx-bc2-") as tmp:
        work = Path(tmp)
        project_folder = work / "campaign"
        settings_doc, modalities, properties, _vocabs = _validate_presets_and_build_settings(
            bindcraft2_code=args.bindcraft2_code.resolve(),
            target_id=target_id,
            structure_path=args.structure,
            target_chains=target_chains,
            hotspots=hotspots,
            coldspots=coldspots,
            detarget_path=detarget_path,
            detarget_chains=args.detarget_chains,
            scaffold_path=scaffold_path,
            overrides_path=overrides_path,
            modality_raw=args.modality,
            properties_raw=args.properties,
            core_profile=args.core_profile,
            binder_length_min=args.binder_length_min,
            binder_length_max=args.binder_length_max,
            number_of_final_designs=args.number_of_final_designs,
            max_trajectories=args.max_trajectories,
            campaign_seed=args.campaign_seed,
            workers_per_gpu=args.workers_per_gpu,
            trajectory_only=trajectory_only,
            project_folder=project_folder,
        )
        settings_path = work / "settings.json"
        settings_path.write_text(json.dumps(settings_doc, indent=2) + "\n", encoding="utf-8")
        meta_in_path = work / "gx_metadata.json"
        meta_in_path.write_text(
            json.dumps({
                "gx_capability": CAPABILITY,
                "gx_target_id": target_id,
                "gx_input_structure_sha256": input_structure_sha,
                "gx_target_spec_sha256": target_spec_sha,
            }, indent=2) + "\n",
            encoding="utf-8",
        )

        # Invoke upstream BindCraft2 CLI unchanged in isolated Python with sanitized child env.
        cmd = [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "bindcraft.cli",
            "design",
            str(settings_path),
            "--metadata",
            str(meta_in_path),
        ]
        proc = subprocess.run(
            cmd,
            env=child_env,
            cwd=str(work),
            capture_output=True,
            text=True,
            check=False,
        )
        combined_log = (
            f"=== GX BindCraft2 Invocation ===\n"
            f"cmd: {' '.join(cmd)}\n"
            f"cuda_visible_devices: {env_hygiene['cuda_visible_devices_preserved']}\n"
            f"xla_cache_dir: {env_hygiene['jax_compilation_cache_dir']}\n"
            f"returncode: {proc.returncode}\n\n"
            f"=== STDOUT ===\n{proc.stdout}\n"
            f"=== STDERR ===\n{proc.stderr}\n"
        )
        (out_dir / "upstream-run.log").write_text(combined_log, encoding="utf-8")

        if proc.returncode != 0:
            err_excerpt = (proc.stderr.strip() or proc.stdout.strip())[-2000:]
            raise Refused(
                f"BindCraft2 refused or failed (exit={proc.returncode}): {err_excerpt}"
            )

        # Harvest upstream campaign_metadata.json and stage CSV tables.
        meta_candidates = sorted(project_folder.glob("campaign_metadata*.json"))
        if meta_candidates:
            upstream_meta = json.loads(meta_candidates[0].read_text(encoding="utf-8"))
        else:
            upstream_meta = {"settings": settings_doc, "version": "BindCraft 2"}
        (out_dir / "campaign-metadata.json").write_text(
            json.dumps(upstream_meta, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        traj_rows = _read_csv_rows(project_folder / "1_Trajectories" / "!_Trajectories.csv")
        refold_rows = _read_csv_rows(project_folder / "2_Refolded" / "!_Refolded.csv")
        ranked_rows = _read_csv_rows(project_folder / "3_Ranked" / "!_Ranked.csv")

        trajectories_attempted = len(traj_rows)
        refolded_candidates = len(refold_rows)
        accepted = len(ranked_rows)
        autotuned_trajectories = sum(1 for r in traj_rows if str(r.get("autotuned") or "").strip())
        desperation_rungs_used = _max_desperation_rung_from_log(proc.stdout + "\n" + proc.stderr)
        resolved_settings = upstream_meta.get("settings") if isinstance(upstream_meta.get("settings"), Mapping) else settings_doc
        is_cyclic = bool(resolved_settings.get("cyclize_peptide")) or ("cyclic_peptide" in modalities)

        cohort_id = f"bc2-{started:%Y%m%dT%H%M%SZ}"
        modality_label = ",".join(modalities)
        candidates, _top_cif, top_metrics = _assess_and_record_candidates(
            out_dir=out_dir,
            project_folder=project_folder,
            spec=spec,
            input_structure=args.structure,
            input_structure_sha=input_structure_sha,
            target_spec_sha=target_spec_sha,
            target_chains=target_chains,
            is_cyclic=is_cyclic,
            trajectory_only=trajectory_only,
            ranked_rows=ranked_rows,
            trajectory_rows=traj_rows,
            cohort_id=cohort_id,
            modality_label=modality_label,
        )

    if trajectory_only:
        campaign_outcome = "trajectory_only_completed"
    elif accepted >= args.number_of_final_designs:
        campaign_outcome = "target_designs_reached"
    elif accepted > 0:
        campaign_outcome = "partial_acceptance_budget_exhausted"
    else:
        campaign_outcome = "budget_exhausted_no_accepted_designs"

    bc2_version = str(upstream_meta.get("version") or "BindCraft 2")
    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="generation",
        architecture_family="alphafold2",
        stage_role="generation",
        target_id=target_id,
        env_id=ENV_ID,
        chemistry="head_to_tail_amide" if is_cyclic else "linear",
        randomness={"mode": "seeded", "seed": int(args.campaign_seed)},
        candidates=candidates,
    )
    cohort["produced_by"]["model_identity"].update({
        "model_family": "bindcraft2_af2_mpnn",
        "bindcraft2_version": bc2_version,
        "modality": modality_label,
        "properties": ",".join(properties),
        "core_profile": args.core_profile,
        "trajectory_only": trajectory_only,
        "desperation_rungs_used": desperation_rungs_used,
        "autotuned_trajectories": autotuned_trajectories,
    })
    cohort["denominators"] = {
        "trajectories_attempted": trajectories_attempted,
        "refolded_candidates": refolded_candidates,
        "accepted": accepted,
        "desperation_rungs_used": desperation_rungs_used,
        "autotuned_trajectories": autotuned_trajectories,
        "generated": len(candidates),
        "distinct_entities": len({c["canonical_entity_key"] for c in cohort["candidates"]}),
        "evaluated": len(candidates),
        "passed": 0,
        "promotable": 0,
        "rejected": 0,
        "insufficient_evidence": len(candidates),
    }
    cohort["limitations"] = (
        f"BindCraft2 campaign ({bc2_version}, modality={modality_label}, outcome={campaign_outcome}). "
        "Hallucination and internal validation both use AlphaFold2 parameters (architecture_family='alphafold2'); "
        "at least one non-AF2 orthogonal refolder (Protenix, Boltz-2, or AF3) is required for cross-architecture validation."
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    elapsed = round(time.monotonic() - t0, 2)
    summary = {
        "schema": "gx.bindcraft2_campaign_summary/1",
        "capability": CAPABILITY,
        "bindcraft2_version": bc2_version,
        "modality": modality_label,
        "properties": properties,
        "core_profile": args.core_profile,
        "trajectory_only": trajectory_only,
        "campaign_outcome": campaign_outcome,
        "trajectories_attempted": trajectories_attempted,
        "refolded_candidates": refolded_candidates,
        "accepted": accepted,
        "autotuned_trajectories": autotuned_trajectories,
        "desperation_rungs_used": desperation_rungs_used,
        "top_design_id": top_metrics.get("top_design_id"),
        "top_i_pdae": top_metrics.get("top_i_pdae"),
        "top_iptm": top_metrics.get("top_iptm"),
        "top_plddt": top_metrics.get("top_plddt"),
        "top_ipae": top_metrics.get("top_ipae"),
        "top_cyclic_closure_distance": top_metrics.get("top_cyclic_closure_distance"),
        "architecture_family": "alphafold2",
        "requires_non_af2_orthogonal_validation": True,
        "target_chains": target_chains,
        "hotspots": hotspots,
        "coldspots": coldspots,
        "detarget_provided": detarget_path is not None,
        "scaffold_provided": scaffold_path is not None,
        "overrides_provided": overrides_path is not None,
        "verified_weights": verified_weights,
        "child_env_hygiene": env_hygiene,
        "xla_cache_dir": str(gpu_cache_dir),
        "elapsed_seconds": elapsed,
    }
    (out_dir / "campaign-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "campaign_outcome": campaign_outcome,
        "trajectories_attempted": trajectories_attempted,
        "refolded_candidates": refolded_candidates,
        "accepted": accepted,
        "desperation_rungs_used": desperation_rungs_used,
        "autotuned_trajectories": autotuned_trajectories,
        "top_design_id": top_metrics.get("top_design_id"),
        "elapsed_seconds": elapsed,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
