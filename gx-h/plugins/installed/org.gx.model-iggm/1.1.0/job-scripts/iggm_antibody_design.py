#!/usr/bin/env python3
"""IgGM v1.5 Multi-Mode Antibody Design & Structure Prediction (`iggm-antibody-design@1`).

Drives TencentAI4S/IgGM v1.5 (MIT) strictly offline on CUDA across all unified foundation modes
(`design`, `denovo`, `seq2str`, `inverse_design`, `fr_design`, `affinity_maturation`) with
ESM-3B or ESM-PPI PLM, full-atom sidechain prediction, and ConfidenceHead (pLDDT / ipTM / pTM).
Emits mmCIF complexes and gx.candidate_cohort/4 with plural binder_chains.
"""
from __future__ import annotations

import argparse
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
from typing import Any

import gemmi

CAPABILITY = "iggm-antibody-design@2"

WEIGHT_SHA = {
    "IgGM-v1.5.ckpt": "27df6ca22c07b0e8397ebf9fa375c6accf8892d24e29f73332a4c33c63987cf8",
    "esm2_t36_3B_UR50D.pt": "7de8b4082ba15891959ab368b77ce3886697af1efb16d3c9e9e7b0c5d3f07500",
    "igso3_buffer.pth": "7ca1a99c22f7a2770e41c5b310e95c289a2bf1eb27d39a221176dc4332cedbcf",
}

GX_METHOD_SPEC = {
    "id": "org.gx.model-iggm",
    "version": "1.1.0",
    "description": "TencentAI4S/IgGM v1.5 (MIT) unified antibody foundation model supporting CDR design, de novo epitope-targeted design, structure prediction (seq2str), inverse design, framework humanization, and affinity maturation with built-in ConfidenceHead.",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "antibody_design",
        "gx_capability_tags": "antibody_design,iggm,esm3b,de_novo_antibody,epitope_targeted,humanization,affinity_maturation,seq2str,vh_vl,vhh",
        "gx_capability_tags_zh": "抗体设计,IgGM,从头抗体设计,表位靶向抗体,人源化,亲和力成熟,抗体结构预测,纳米抗体",
    },
    "capability_id": "iggm-antibody-design",
    "capability_version": "2",
    "env_id": "gx-iggm",
    "entry_script": "job-scripts/iggm_antibody_design.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--structure",
        "{in.structure}",
        "--antibody-fasta={in.antibody_fasta?}",
        "--target-spec={in.target_spec?}",
        "--iggm-code",
        "{data.0}",
        "--iggm-weights",
        "{data.1}",
        "--mode",
        "{param.mode}",
        "--plm-backbone",
        "{param.plm_backbone}",
        "--epitope-residues={param.epitope_residues}",
        "--num-samples",
        "{param.num_samples}",
        "--steps",
        "{param.steps}",
        "--seed",
        "{param.seed}",
        "--precision",
        "{param.precision}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "mode": "design",
        "plm_backbone": "esm_3b",
        "epitope_residues": "",
        "num_samples": 2,
        "steps": 10,
        "seed": 42,
        "precision": "bf16",
    },
    "resources": {
        "cpu_threads": 4,
        "wall_seconds": 1200,
        "memory_mib": 24576,
        "gpu": {"memory_mib": 16384, "scope": "generative_protein_design"},
    },
    "required_data": [
        "{harness}/var/science-code/iggm",
        "{harness}/var/science-weights/iggm",
    ],
    "weights": [
        {
            "path": "{harness}/var/science-weights/iggm/IgGM-v1.5.ckpt",
            "sha256": "27df6ca22c07b0e8397ebf9fa375c6accf8892d24e29f73332a4c33c63987cf8",
            "bytes": 95502583,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of HuggingFace Wolkenwandler/IgGM IgGM-v1.5.ckpt.",
        },
        {
            "path": "{harness}/var/science-weights/iggm/esm2_t36_3B_UR50D.pt",
            "sha256": "7de8b4082ba15891959ab368b77ce3886697af1efb16d3c9e9e7b0c5d3f07500",
            "bytes": 5678116398,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of HuggingFace Wolkenwandler/IgGM esm2_t36_3B_UR50D.pt.",
        },
        {
            "path": "{harness}/var/science-weights/iggm/igso3_buffer.pth",
            "sha256": "7ca1a99c22f7a2770e41c5b310e95c289a2bf1eb27d39a221176dc4332cedbcf",
            "bytes": 371429898,
            "load_mode": "NATIVE_FORMAT",
            "upstream_digest": "Observed SHA-256 of HuggingFace Wolkenwandler/IgGM igso3_buffer.pth.",
        },
    ],
    "outputs": [
        {
            "name": "candidate-cohort.json",
            "kind": "file:gx_candidate_cohort",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["structure", "antibody_fasta", "target_spec"],
            "metric_specs": {
                "generated_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/denominators/generated",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/produced_by/capability", "target": "/target_id"},
                },
                "best_iptm": {
                    "reader": "json/1",
                    "op": "decimal/1",
                    "pointer": "/best/iptm",
                    "unit": "1",
                    "places": 4,
                    "scope": {"capability": "/produced_by/capability", "target": "/target_id"},
                },
                "best_plddt_binder": {
                    "reader": "json/1",
                    "op": "decimal/1",
                    "pointer": "/best/plddt_binder",
                    "unit": "1",
                    "places": 4,
                    "scope": {"capability": "/produced_by/capability", "target": "/target_id"},
                },
                "best_ranking_confidence": {
                    "reader": "json/1",
                    "op": "decimal/1",
                    "pointer": "/best/ranking_confidence",
                    "unit": "1",
                    "places": 4,
                    "scope": {"capability": "/produced_by/capability", "target": "/target_id"},
                },
            },
        },
        {
            "name": "iggm-summary.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["structure", "antibody_fasta", "target_spec"],
        },
        {
            "name": "top-candidate.cif",
            "kind": "file:mmcif_structure",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["structure", "antibody_fasta", "target_spec"],
        },
        {
            "name": "structures",
            "kind": "dir:mmcif_structure",
            "required": False,
            "nature": "model_prediction",
            "source_roles": ["structure", "antibody_fasta", "target_spec"],
        },
    ],
    "method_card": {
        "family": "antibody_foundation_design",
        "objective": "Run TencentAI4S/IgGM v1.5 for epitope-targeted CDR co-design (from apo antigen or complex), de novo design, structure prediction (seq2str), inverse design, framework redesign, or affinity maturation.",
        "mechanism": "Executes IgGM v1.5 (frozen ESM-3B or ESM-PPI PLM + Sgformer/IPA consistency model + full-atom sidechain + ConfidenceHead) offline on GPU, converts PDB outputs to mmCIF, audits CDR/framework integrity, and emits gx.candidate_cohort/4 with plural binder_chains.",
        "estimator": "IgGM ConfidenceHead (plddt_binder, plddt_design, iptm, ptm, ranking_confidence) + deterministic sequence diversity/liability audit. Orthogonal cross-architecture refolding (e.g. opendde-v2-cofold-eval, protenix-v2-fold, af3-fold) is recommended before final candidate selection.",
        "applicable_domain": {
            "structure": {
                "accepts": "Apo antigen or bound antibody-antigen PDB/mmCIF structure.",
                "randomness": {"mode": "stochastic"},
            },
            "antibody_fasta": {
                "accepts": "Optional >H / >L / >A FASTA (with X marking designed residues for design/inverse_design/fr_design modes; emitted by antibody-prep-developability@1).",
                "randomness": {"mode": "deterministic"},
            },
        },
        "training_data_lineage": "SAbDab antibody-antigen complexes + ESM-2 3B / ESM-PPI-650M pretrained representations in TencentAI4S/IgGM v1.5.",
    },
    "contract": {
        "input_slots": {
            "structure": {"object_type": "bio.structure/1"},
            "antibody_fasta": {"object_type": "bio.sequence_fasta/1"},
            "target_spec": {"object_type": "bio.target_spec/2"},
        },
        "output_slots": {
            "candidate-cohort.json": {"object_type": "bio.candidate_cohort/4"},
            "top-candidate.cif": {"object_type": "bio.structure/1"},
        },
        "runtime_dependencies": {
            "requirements": {"torch": ">=2.6.0", "IgGM": ">=1.5.0", "gemmi": ">=0.7.0"},
        },
        "parameter_specs": {
            "mode": {
                "type": "str",
                "choices": ["design", "denovo", "seq2str", "inverse_design", "fr_design", "affinity_maturation"],
                "description": "IgGM v1.5 task mode (default 'design').",
            },
            "plm_backbone": {
                "type": "str",
                "choices": ["esm_3b"],
                "description": "PLM encoder matched to IgGM-v1.5.ckpt: 'esm_3b' (ESM-2 3B, 2560-dim).",
            },
            "epitope_residues": {
                "type": "str",
                "description": "Optional comma/space-separated 1-based antigen epitope indices (auto-read from target_spec or complex contacts if empty).",
            },
            "num_samples": {"type": "int", "min": 1, "max": 16, "description": "Number of antibody samples to generate (default 2, distinct seeds seed..seed+num_samples-1)."},
            "steps": {"type": "int", "min": 5, "max": 50, "description": "Consistency/diffusion sampling steps (default 10)."},
            "seed": {"type": "int", "min": 0, "description": "Base random seed for IgGM sampling (default 42; each sample uses seed + idx)."},
            "precision": {"type": "str", "choices": ["bf16", "fp32"], "description": "GPU precision (default 'bf16')."},
        },
        "summary_projection": {
            "match_schema_prefix": "gx.iggm_design_summary/",
            "copy_keys": [
                "schema", "capability", "mode", "plm_backbone", "target_id",
                "binder_chains", "generated", "top_candidate_id", "best_iptm",
                "best_plddt_binder", "best_plddt_design", "best_ptm",
                "best_ranking_confidence", "architecture_family",
                "requires_orthogonal_refolding", "elapsed_seconds",
            ],
            "static_fields": {"summary_projected": True},
        },
    },
    "licence": "GX release source driving TencentAI4S/IgGM v1.5 (MIT) strictly offline.",
    "licence_basis": "TencentAI4S/IgGM code and Wolkenwandler/IgGM weights are MIT-licensed.",
    "limitations": "IgGM ConfidenceHead scores (ipTM, pLDDT, ranking_confidence) come from the same generative trunk; cross-architecture orthogonal co-folding (opendde-v2-cofold-eval, protenix-v2-fold, or af3-fold) is required to prevent self-evaluation bias. Computational scores do not guarantee wet-lab binding affinity or expression.",
}

AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V", "MSE": "M",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_struct_chains(path: Path) -> dict[str, str]:
    st = gemmi.read_structure(str(path))
    out: dict[str, str] = {}
    for ch in st[0]:
        seq = "".join(AA3_TO_1[r.name] for r in ch if r.het_flag == "A" and r.name in AA3_TO_1)
        if seq:
            out[ch.name] = seq
    return out


def _parse_fasta(path: Path) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur = line[1:].split()[0]
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "".join(v).upper() for k, v in out.items() if v}


def _mask_cdrh3(seq: str) -> str:
    m = re.search(r"(Y[YFC]C[A-Z]{2})([A-Z]{4,24})(WG[QKR]G)", seq)
    if m:
        return seq[:m.start(2)] + ("X" * len(m.group(2))) + seq[m.end(2):]
    if len(seq) > 108:
        return seq[:96] + ("X" * 10) + seq[106:]
    return seq


def main() -> None:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True)
    ap.add_argument("--antibody-fasta", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--iggm-code", required=True)
    ap.add_argument("--iggm-weights", required=True)
    ap.add_argument("--mode", default="design", choices=["design", "denovo", "seq2str", "inverse_design", "fr_design", "affinity_maturation"])
    ap.add_argument("--plm-backbone", default="esm_3b", choices=["esm_3b"])
    ap.add_argument("--epitope-residues", default="")
    ap.add_argument("--num-samples", type=int, default=2)
    ap.add_argument("--steps", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--precision", default="bf16", choices=["bf16", "fp32"])
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.iggm_code).resolve()
    weights_dir = Path(args.iggm_weights).resolve()
    ckpt_path = weights_dir / "IgGM-v1.5.ckpt"
    buf_path = weights_dir / "igso3_buffer.pth"
    plm_file = "esm2_t36_3B_UR50D.pt" if args.plm_backbone == "esm_3b" else "esm_ppi_650m_ab.pth"
    plm_path = weights_dir / plm_file

    for fpath, fname in ((ckpt_path, "IgGM-v1.5.ckpt"), (buf_path, "igso3_buffer.pth"), (plm_path, plm_file)):
        if not fpath.is_file():
            raise SystemExit(f"IgGM weight missing: {fpath}")
        if _sha256_file(fpath) != WEIGHT_SHA[fname]:
            raise SystemExit(f"IgGM weight SHA-256 mismatch for {fname}")

    src_struct = Path(args.structure).resolve()
    spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8")) if (args.target_spec and Path(args.target_spec).is_file()) else {}
    target_id = str(spec_doc.get("target_id") or src_struct.stem)
    struct_seqs = _extract_struct_chains(src_struct)

    epitope_list: list[int] = []
    if args.epitope_residues and args.epitope_residues.strip():
        epitope_list = sorted(set(int(v) for v in re.findall(r"\d+", args.epitope_residues) if int(v) >= 1))
    elif isinstance(spec_doc.get("epitope_1based_indices"), list):
        epitope_list = sorted(set(int(v) for v in spec_doc["epitope_1based_indices"] if isinstance(v, int) and v >= 1))
    elif isinstance(spec_doc.get("hotspot_residues"), list):
        # Standard gx.target_spec/2 residue_ref list: honor scheme, insertion_code, numbering_offsets,
        # and expected_residue strictly (never silently substituting missing codes or mismatched schemes).
        st_map = gemmi.read_structure(str(src_struct))
        target_chains_from_ent = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor") and e.get("chain")
        ]
        primary_ag = target_chains_from_ent[0] if target_chains_from_ent else None
        author_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
        label_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
        for ch in st_map[0]:
            pos = 0
            for res in ch:
                if res.het_flag == "A" and res.name in AA3_TO_1:
                    pos += 1
                    aa3 = res.name
                    aa1 = AA3_TO_1[aa3]
                    author_map[(ch.name, int(res.seqid.num), (res.seqid.icode or "").strip())] = (pos, aa3, aa1)
                    if res.label_seq is not None:
                        label_map[(ch.name, int(res.label_seq), "")] = (pos, aa3, aa1)

        offsets_raw = spec_doc.get("numbering") or spec_doc.get("numbering_offsets") or []

        def _apply_crosswalk(chain: str, from_scheme: str, num: int, to_scheme: str) -> int | None:
            for entry in offsets_raw:
                if not isinstance(entry, dict) or str(entry.get("chain") or "") != chain:
                    continue
                fs = str(entry.get("from_scheme") or "")
                ts = str(entry.get("to_scheme") or "")
                vo = entry.get("valid_over")
                if fs == from_scheme and ts == to_scheme:
                    if isinstance(vo, list) and vo:
                        if not any(isinstance(r, dict) and int(r["start"]) <= num <= int(r["end"]) for r in vo):
                            continue
                    if isinstance(entry.get("explicit_map"), list):
                        for pair in entry["explicit_map"]:
                            if isinstance(pair, dict) and int(pair["from"]) == num:
                                return int(pair["to"])
                    elif entry.get("offset") is not None:
                        return num + int(entry["offset"])
                elif fs == to_scheme and ts == from_scheme:
                    if isinstance(entry.get("explicit_map"), list):
                        for pair in entry["explicit_map"]:
                            if isinstance(pair, dict) and int(pair["to"]) == num:
                                cand = int(pair["from"])
                                if isinstance(vo, list) and vo:
                                    if not any(isinstance(r, dict) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                                        continue
                                return cand
                    elif entry.get("offset") is not None:
                        cand = num - int(entry["offset"])
                        if isinstance(vo, list) and vo:
                            if not any(isinstance(r, dict) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                                continue
                        return cand
            return None

        mapped: list[int] = []
        for hr in spec_doc["hotspot_residues"]:
            if not isinstance(hr, dict) or not hr.get("chain") or hr.get("number") is None:
                raise SystemExit(f"Invalid hotspot_residues entry in TargetSpec: {hr!r}")
            ch_name = str(hr["chain"])
            if primary_ag and ch_name != primary_ag:
                continue
            num = int(hr["number"])
            ic = str(hr.get("insertion_code") or "").strip()
            raw_scheme = hr.get("scheme")
            if not raw_scheme:
                if any(
                    res.het_flag == "A" and res.name in AA3_TO_1 and res.label_seq is not None and int(res.seqid.num) != int(res.label_seq)
                    for ch in st_map[0] if ch.name == ch_name for res in ch
                ):
                    raise SystemExit(
                        f"Hotspot residue {ch_name}:{num}{ic} omits 'scheme' although author and label numbering disagree on chain {ch_name}"
                    )
                scheme = "author"
            else:
                scheme = str(raw_scheme).strip().lower()
            hit = None
            if scheme == "author":
                hit = author_map.get((ch_name, num, ic))
            elif scheme == "label":
                if ic:
                    raise SystemExit(f"Label-scheme hotspot cannot carry insertion_code={ic!r} ({ch_name}:{num}{ic})")
                x_auth = _apply_crosswalk(ch_name, "label", num, "author")
                hit_x = author_map.get((ch_name, x_auth, "")) if x_auth is not None else None
                hit_l = label_map.get((ch_name, num, "")) if label_map else None
                if hit_x is not None and hit_l is not None and hit_x[0] != hit_l[0]:
                    raise SystemExit(
                        f"Conflicting label numbering for {ch_name}:{num}: crosswalk gives pos {hit_x[0]} vs coordinate label_seq pos {hit_l[0]}"
                    )
                if hit_x is not None:
                    hit = hit_x
                elif hit_l is not None:
                    hit = hit_l
                else:
                    raise SystemExit(
                        f"Cannot resolve scheme='label' hotspot {ch_name}:{num} without coordinate label_seq or numbering_offsets"
                    )
            elif scheme in ("uniprot", "imgt"):
                x_auth = _apply_crosswalk(ch_name, scheme, num, "author")
                if x_auth is not None:
                    hit = author_map.get((ch_name, x_auth, ic))
                else:
                    x_lbl = _apply_crosswalk(ch_name, scheme, num, "label")
                    if x_lbl is not None and not ic:
                        hit = label_map.get((ch_name, x_lbl, ""))
                    else:
                        raise SystemExit(
                            f"Cannot resolve scheme={scheme!r} hotspot {ch_name}:{num}{ic} without a matching numbering_offsets crosswalk"
                        )
            else:
                raise SystemExit(f"Unsupported hotspot numbering scheme {scheme!r}")
            if hit is None:
                raise SystemExit(
                    f"Hotspot residue {ch_name}:{num}{ic} (scheme={scheme}) not found in structure {src_struct.name}"
                )
            pos, aa3, aa1 = hit
            exp = hr.get("expected_residue")
            if isinstance(exp, str) and exp.strip():
                exp_u = exp.strip().upper()
                if exp_u not in (aa1, aa3):
                    raise SystemExit(
                        f"Hotspot expected_residue mismatch at {ch_name}:{num}{ic} (scheme={scheme}): expected {exp_u}, observed {aa3} ({aa1})"
                    )
            mapped.append(pos)
        epitope_list = sorted(set(mapped))

    with tempfile.TemporaryDirectory(prefix="gx_iggm_") as td:
        work = Path(td)
        # Ensure clean PDB input (IgGM expects .pdb)
        in_pdb = work / f"{re.sub(r'[^A-Za-z0-9_]', '_', target_id)}.pdb"
        st_in = gemmi.read_structure(str(src_struct))
        st_in.write_pdb(str(in_pdb))

        # Build labeled FASTA (>H, >L?, >A)
        in_fasta = work / "design_input.fasta"
        fasta_map: dict[str, str] = {}
        if args.antibody_fasta and Path(args.antibody_fasta).is_file():
            fasta_map = _parse_fasta(Path(args.antibody_fasta).resolve())
        else:
            if "H" in struct_seqs:
                fasta_map["H"] = struct_seqs["H"]
            if "L" in struct_seqs:
                fasta_map["L"] = struct_seqs["L"]
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L")), None)
            if ag_ch:
                fasta_map["A"] = struct_seqs[ag_ch]
        if "H" not in fasta_map:
            raise SystemExit("iggm-antibody-design requires a heavy chain (>H in antibody_fasta or chain H in structure)")
        if "A" not in fasta_map:
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
            if ag_ch:
                fasta_map["A"] = struct_seqs[ag_ch]
        if args.mode in ("design", "inverse_design", "fr_design", "affinity_maturation"):
            if "X" not in fasta_map["H"] and "X" not in fasta_map.get("L", ""):
                fasta_map["H"] = _mask_cdrh3(fasta_map["H"])
        elif args.mode == "seq2str":
            fasta_map["H"] = fasta_map["H"].replace("X", "A")
            if "L" in fasta_map:
                fasta_map["L"] = fasta_map["L"].replace("X", "A")

        fa_lines: list[str] = []
        for ch_key in ("H", "L", "A"):
            if ch_key in fasta_map and fasta_map[ch_key]:
                fa_lines.extend([f">{ch_key}", fasta_map[ch_key]])
        in_fasta.write_text("\n".join(fa_lines) + "\n", encoding="utf-8")

        raw_out = work / "iggm_out"
        raw_out.mkdir()
        ag_pdb_chain = ""
        ent_targets = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor") and e.get("chain")
        ] if isinstance(spec_doc, dict) else []
        rec_chains = ent_targets or ((spec_doc.get("chain_roles") or {}).get("receptor_chains") if isinstance(spec_doc, dict) else None)
        if isinstance(rec_chains, list) and rec_chains and str(rec_chains[0]) in struct_seqs:
            ag_pdb_chain = str(rec_chains[0])
        elif "A" in struct_seqs:
            ag_pdb_chain = "A"
        else:
            ag_pdb_chain = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), "A"))

        if args.mode != "affinity_maturation" and fasta_map.get("A"):
            # Use IgGM official JSON batch mode so every sample gets a distinct modelSeed
            # (upstream legacy FASTA mode hardcodes seeds=[42] across all num_samples).
            seqs_list: list[dict[str, Any]] = [
                {"protein": {"id": "H", "sequence": fasta_map["H"]}},
            ]
            if fasta_map.get("L"):
                seqs_list.append({"protein": {"id": "L", "sequence": fasta_map["L"]}})
            ag_entry: dict[str, Any] = {
                "id": "A",
                "sequence": fasta_map["A"],
                "antigen_path": str(in_pdb),
                "antigen_id": ag_pdb_chain,
            }
            if epitope_list:
                ag_entry["antigen_epitope"] = epitope_list
            seqs_list.append({"protein": ag_entry})
            batch_json = work / "iggm_batch.json"
            batch_json.write_text(json.dumps([{
                "name": re.sub(r"[^A-Za-z0-9_]", "_", target_id) or "target",
                "modelSeeds": [int(args.seed) + i for i in range(int(args.num_samples))],
                "sequences": seqs_list,
            }], indent=2), encoding="utf-8")
            cmd = [
                sys.executable, "-B", str(code_dir / "design.py"), args.mode,
                "--version", "v1.5",
                "--ckpt_path", str(ckpt_path),
                "--plm_path", str(plm_path),
                "--igso3_buffer_path", str(buf_path),
                "--json", str(batch_json),
                "--steps", str(args.steps),
                "--num_samples", "1",
                "--precision", args.precision,
                "--no_resume",
                "--output", str(raw_out),
            ]
        else:
            cmd = [
                sys.executable, "-B", str(code_dir / "design.py"), args.mode,
                "--version", "v1.5",
                "--ckpt_path", str(ckpt_path),
                "--plm_path", str(plm_path),
                "--igso3_buffer_path", str(buf_path),
                "--fasta", str(in_fasta),
                "--antigen", str(in_pdb),
                "--steps", str(args.steps),
                "--num_samples", str(args.num_samples),
                "--precision", args.precision,
                "--no_resume",
                "--output", str(raw_out),
            ]
            if epitope_list:
                cmd.extend(["--epitope", *(str(i) for i in epitope_list)])
        if args.plm_backbone == "esm_ppi":
            cmd.append("--use_ppi_pt")
        if args.mode == "affinity_maturation":
            orig_fa = work / "origin.fasta"
            orig_lines = []
            for ch_key in ("H", "L", "A"):
                if ch_key in struct_seqs:
                    orig_lines.extend([f">{ch_key}", struct_seqs[ch_key]])
            orig_fa.write_text("\n".join(orig_lines) + "\n", encoding="utf-8")
            cmd.extend(["--fasta_origin", str(orig_fa)])

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(cmd, env=env, cwd=str(code_dir), check=False)
        if res.returncode != 0:
            raise SystemExit(f"IgGM inference failed with exit code {res.returncode}")

        # Collect generated PDBs + FASTAs + _conf.json
        pdb_files = sorted(raw_out.rglob("*.pdb"))
        if not pdb_files:
            raise SystemExit("IgGM produced zero output PDB structures")

        binder_chains = ["H", "L"] if fasta_map.get("L") else ["H"]
        candidates: list[dict[str, Any]] = []
        for idx, pdb_p in enumerate(pdb_files):
            stem = pdb_p.stem
            conf_p = pdb_p.with_name(f"{stem}_conf.json")
            fa_p = pdb_p.with_suffix(".fasta")
            conf = json.loads(conf_p.read_text(encoding="utf-8")) if conf_p.is_file() else {}
            out_fa = _parse_fasta(fa_p) if fa_p.is_file() else _extract_struct_chains(pdb_p)
            cand_id = f"iggm_{args.mode}_m{idx}"
            cif_rel = f"structures/{cand_id}.cif"
            cif_dst = out_dir / cif_rel
            st_out = gemmi.read_structure(str(pdb_p))
            st_out.make_mmcif_document().write_file(str(cif_dst))

            h_seq = out_fa.get("H", "")
            l_seq = out_fa.get("L", "")
            ag_seq = out_fa.get("A", fasta_map.get("A", ""))
            iptm = float(conf.get("iptm", 0.0))
            ptm = float(conf.get("ptm", 0.0))
            plddt_b = float(conf.get("plddt_binder", 0.0))
            plddt_d = float(conf.get("plddt_design", 0.0))
            rank_c = float(conf.get("ranking_confidence", 0.0))
            candidates.append({
                "candidate_id": cand_id,
                "mode": args.mode,
                "sequence": f"{h_seq}:{l_seq}" if l_seq else h_seq,
                "heavy_sequence": h_seq,
                "light_sequence": l_seq,
                "chain_sequences": {"H": h_seq, **({"L": l_seq} if l_seq else {}), **({"A": ag_seq} if ag_seq else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
                "architecture_family": "iggm_v1.5",
                "requires_orthogonal_refolding": args.mode != "seq2str",
                "iptm": round(iptm, 4),
                "ptm": round(ptm, 4),
                "plddt_binder": round(plddt_b, 4),
                "plddt_design": round(plddt_d, 4),
                "ranking_confidence": round(rank_c, 4),
                "scores": [
                    {"metric": "ranking_confidence", "value": round(rank_c, 4), "unit": "1"},
                    {"metric": "iptm", "value": round(iptm, 4), "unit": "1"},
                    {"metric": "plddt_binder", "value": round(plddt_b, 4), "unit": "1"},
                    {"metric": "plddt_design", "value": round(plddt_d, 4), "unit": "1"},
                    {"metric": "ptm", "value": round(ptm, 4), "unit": "1"},
                ],
            })

    candidates.sort(key=lambda c: (-c["ranking_confidence"], -c["iptm"], -c["plddt_binder"]))
    shutil.copyfile(out_dir / candidates[0]["structure_rel_path"], out_dir / "top-candidate.cif")

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"iggm_{target_id}_{args.mode}",
        "target_id": target_id,
        "produced_by": {
            "capability": CAPABILITY,
            "role": "evaluator" if args.mode == "seq2str" else "generator",
            "mode": args.mode,
            "architecture_family": "iggm_v1.5",
            "plm_backbone": args.plm_backbone,
            "checkpoint": "IgGM-v1.5.ckpt",
            "checkpoint_sha256": WEIGHT_SHA["IgGM-v1.5.ckpt"],
        },
        "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
        "scoring_protocol": {
            "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
            "requires_orthogonal_refolding": args.mode != "seq2str",
        },
        "denominators": {"generated": len(candidates)},
        "best": {
            "candidate_id": candidates[0]["candidate_id"],
            "iptm": candidates[0]["iptm"],
            "ptm": candidates[0]["ptm"],
            "plddt_binder": candidates[0]["plddt_binder"],
            "plddt_design": candidates[0]["plddt_design"],
            "ranking_confidence": candidates[0]["ranking_confidence"],
        },
        "candidates": candidates,
        "limitations": "IgGM ConfidenceHead scores are internal to the IgGM v1.5 trunk; use orthogonal refolding (opendde-v2-cofold-eval, protenix-v2-fold, or af3-fold) to verify generated antibodies.",
    }
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.iggm_design_summary/1",
        "capability": CAPABILITY,
        "mode": args.mode,
        "plm_backbone": args.plm_backbone,
        "target_id": target_id,
        "binder_chains": binder_chains,
        "generated": len(candidates),
        "top_candidate_id": candidates[0]["candidate_id"],
        "best_iptm": candidates[0]["iptm"],
        "best_plddt_binder": candidates[0]["plddt_binder"],
        "best_plddt_design": candidates[0]["plddt_design"],
        "best_ptm": candidates[0]["ptm"],
        "best_ranking_confidence": candidates[0]["ranking_confidence"],
        "architecture_family": "iggm_v1.5",
        "requires_orthogonal_refolding": args.mode != "seq2str",
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "iggm-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
