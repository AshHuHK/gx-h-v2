#!/usr/bin/env python3
"""CPU-pool Antibody Numbering, Epitope Extraction, CDR Masking & Developability QC (`antibody-prep-developability@1`).

Runs on CPU (0 GPU) using ANARCI/HMMER (IMGT/Chothia/Kabat), Gemmi, and FreeSASA to:
1. Classify VH / VL / VHH / Antigen chains from PDB/mmCIF structures or FASTA/cohort JSON.
2. Identify exact CDR1/2/3 & framework regions and emit X-masked FASTAs for IgGM & OpenDDE-v2.
3. Extract antigen epitope residues within cutoff distance of antibody paratope.
4. Audit deterministic sequence developability & chemical liabilities (unpaired CDR Cys,
   N-glycosylation N-X-S/T, deamidation NG/NS/NT/NN, isomerization DG/DS/DD, oxidation M/W,
   pH 7.4 net charge, theoretical pI, GRAVY hydropathy, canonical Cys23/Cys104 integrity).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import anarci
import gemmi

CAPABILITY = "antibody-prep-developability@2"

GX_METHOD_SPEC = {
    "id": "org.gx.antibody-prep",
    "version": "1.1.0",
    "description": "CPU-pool antibody preparation, ANARCI IMGT/Chothia/Kabat numbering, CDR mask compiler, antigen epitope extraction, and deterministic sequence developability/liability QC.",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "antibody_design,cpu_analysis",
        "gx_capability_tags": "antibody_design,antibody_prep,anarci,imgt,chothia,cdr_mask,epitope,developability,liability_qc,cpu",
        "gx_capability_tags_zh": "抗体预处理,抗体编号,ANARCI,IMGT,CDR掩码,表位提取,可开发性质控,化学风险位点",
    },
    "capability_id": "antibody-prep-developability",
    "capability_version": "2",
    "env_id": "gx-abflow",
    "entry_script": "job-scripts/antibody_prep_developability.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--structure={in.structure?}",
        "--sequences-input={in.sequences_input?}",
        "--heavy-chain={param.heavy_chain}",
        "--light-chain={param.light_chain}",
        "--antigen-chains={param.antigen_chains}",
        "--scheme",
        "{param.scheme}",
        "--target-cdr",
        "{param.target_cdr}",
        "--epitope-cutoff",
        "{param.epitope_cutoff_angstrom}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "heavy_chain": "",
        "light_chain": "",
        "antigen_chains": "",
        "scheme": "imgt",
        "target_cdr": "H3",
        "epitope_cutoff_angstrom": 5.0,
    },
    "resources": {
        "cpu_threads": 4,
        "wall_seconds": 300,
        "memory_mib": 4096,
    },
    "weights": [],
    "required_data": [],
    "outputs": [
        {
            "name": "antibody-prep-report.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "analysis",
            "source_roles": ["structure", "sequences_input"],
            "metric_specs": {
                "candidate_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/candidates",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "liability_free_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/liability_free",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "epitope_residue_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/epitope/residue_count",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "cdr_h3_length": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/primary_antibody/cdr_h3_length",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
            },
        },
        {
            "name": "masked-design.fasta",
            "kind": "file:fasta_sequence",
            "required": True,
            "nature": "analysis",
            "source_roles": ["structure", "sequences_input"],
        },
        {
            "name": "target-spec.json",
            "kind": "file:gx_target_spec",
            "required": True,
            "nature": "analysis",
            "source_roles": ["structure", "sequences_input"],
        },
    ],
    "method_card": {
        "family": "antibody_prep_developability",
        "objective": "Number antibody chains with ANARCI (IMGT/Chothia/Kabat), detect VH/VL/VHH and antigen chains, extract structural epitope residues, emit X-masked CDR FASTA for generative models (IgGM, OpenDDE-v2), and score deterministic sequence developability & chemical liabilities on the CPU pool.",
        "mechanism": "Runs HMMER-backed ANARCI domain numbering on PDB/mmCIF structures or FASTA/cohort JSON inputs, computes heavy-atom paratope-epitope contacts via Gemmi, and evaluates canonical Cys23/Cys104 integrity, CDR chemical liabilities (N-glyc, deamidation, isomerization, oxidation, unpaired Cys), net charge at pH 7.4, pI, and GRAVY hydropathy.",
        "estimator": "Exact deterministic ANARCI numbering, contact geometry, and sequence liability metrics.",
        "applicable_domain": {
            "structure": {
                "accepts": "Optional antibody-antigen complex or apo antibody PDB/mmCIF structure.",
                "randomness": {"mode": "deterministic"},
            },
            "sequences_input": {
                "accepts": "Optional FASTA or gx.candidate_cohort/4 JSON containing antibody candidate sequences.",
                "randomness": {"mode": "deterministic"},
            },
        },
        "training_data_lineage": "HMMER/IMGT germline profile HMMs bundled with ANARCI (BSD-3-Clause); sequence liability rules are deterministic.",
    },
    "contract": {
        "input_slots": {
            "structure": {"object_type": "bio.structure/1"},
            "sequences_input": {"object_type": "bio.candidate_cohort/4"},
        },
        "output_slots": {
            "antibody-prep-report.json": {"object_type": "bio.antibody_prep/1"},
            "target-spec.json": {"object_type": "bio.target_spec/2"},
        },
        "runtime_dependencies": {
            "requirements": {"anarci": "*", "gemmi": ">=0.7.0"},
        },
        "parameter_specs": {
            "heavy_chain": {"type": "str", "description": "Explicit heavy chain ID (empty = auto-detect via ANARCI)."},
            "light_chain": {"type": "str", "description": "Explicit light chain ID (empty = auto-detect via ANARCI; omit for VHH)."},
            "antigen_chains": {"type": "str", "description": "Comma-separated antigen chain IDs (empty = all non-antibody polymer chains)."},
            "scheme": {"type": "str", "choices": ["imgt", "chothia", "kabat"], "description": "ANARCI antibody numbering scheme (default 'imgt')."},
            "target_cdr": {"type": "str", "choices": ["H3", "H1,H2,H3", "H3,L3", "all"], "description": "CDR loop(s) to mask with 'X' in masked-design.fasta (default 'H3')."},
            "epitope_cutoff_angstrom": {"type": "float", "min": 2.5, "max": 12.0, "description": "Heavy-atom distance cutoff in Angstrom for epitope detection (default 5.0)."},
        },
        "summary_projection": {
            "match_schema_prefix": "gx.antibody_prep/",
            "copy_keys": ["schema", "capability", "scheme", "counts", "primary_antibody", "epitope", "elapsed_seconds"],
            "static_fields": {"summary_projected": True},
        },
    },
    "licence": "GX release source using ANARCI (BSD-3-Clause), HMMER (BSD-3-Clause), Gemmi (MPL-2.0), and FreeSASA (MIT).",
    "licence_basis": "All bundled numbering and geometry dependencies are open-source and run strictly offline on CPU.",
    "limitations": "Sequence chemical-liability flags, charge, pI, and GRAVY hydropathy are deterministic in silico triage heuristics, not experimental stability, aggregation, viscosity, or immunogenicity measurements. Epitope extraction requires a bound antibody-antigen complex structure.",
}

AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}
KD_HYDRO = {
    "A": 1.8, "R": -4.5, "N": -3.5, "D": -3.5, "C": 2.5, "Q": -3.5, "E": -3.5,
    "G": -0.4, "H": -3.2, "I": 4.5, "L": 3.8, "K": -3.9, "M": 1.9, "F": 2.8,
    "P": -1.6, "S": -0.8, "T": -0.7, "W": -0.9, "Y": -1.3, "V": 4.2,
}
# IMGT CDR ranges (standard Lefranc definition)
IMGT_CDRS = {"1": (27, 38), "2": (56, 65), "3": (105, 117)}
CHOTHIA_CDRS = {
    "H": {"1": (26, 32), "2": (52, 56), "3": (95, 102)},
    "L": {"1": (24, 34), "2": (50, 56), "3": (89, 97)},
}
KABAT_CDRS = {
    "H": {"1": (31, 35), "2": (50, 65), "3": (95, 102)},
    "L": {"1": (24, 34), "2": (50, 56), "3": (89, 97)},
}
PKA_POS = {"K": 10.54, "R": 12.48, "H": 6.04}
PKA_NEG = {"D": 3.90, "E": 4.07, "C": 8.37, "Y": 10.46}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _net_charge(seq: str, ph: float = 7.4) -> float:
    clean = [aa for aa in seq.upper() if aa in KD_HYDRO]
    if not clean:
        return 0.0
    q = 1.0 / (1.0 + 10.0 ** (ph - 8.0)) - 1.0 / (1.0 + 10.0 ** (3.1 - ph))
    for aa in clean:
        if aa in PKA_POS:
            q += 1.0 / (1.0 + 10.0 ** (ph - PKA_POS[aa]))
        elif aa in PKA_NEG:
            q -= 1.0 / (1.0 + 10.0 ** (PKA_NEG[aa] - ph))
    return round(q, 3)


def _isoelectric_point(seq: str) -> float:
    lo, hi = 1.0, 14.0
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        if _net_charge(seq, mid) > 0:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 2)


def _gravy(seq: str) -> float:
    vals = [KD_HYDRO[aa] for aa in seq.upper() if aa in KD_HYDRO]
    return round(sum(vals) / len(vals), 3) if vals else 0.0


def _number_chain(name: str, seq: str, scheme: str) -> dict[str, Any]:
    clean = re.sub(r"[^ACDEFGHIKLMNPQRSTVWYX]", "", seq.upper())
    if len(clean) < 60:
        return {"is_antibody": False, "chain_type": None, "sequence": clean}
    env_bin = str(Path(sys.executable).resolve().parent)
    if env_bin not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = env_bin + os.pathsep + os.environ.get("PATH", "")
    numbered, details, _ = anarci.anarci([(name, clean)], scheme=scheme, output=False, hmmerpath=env_bin)
    if not numbered or not numbered[0] or not details or not details[0]:
        return {"is_antibody": False, "chain_type": None, "sequence": clean}
    dom_num, start_idx, end_idx = numbered[0][0]
    dom_det = details[0][0]
    ctype = dom_det.get("chain_type")  # 'H', 'K', 'L'
    role = "H" if ctype == "H" else ("L" if ctype in ("K", "L") else None)
    if role is None:
        return {"is_antibody": False, "chain_type": None, "sequence": clean}

    cdr_bounds = IMGT_CDRS if scheme == "imgt" else (CHOTHIA_CDRS[role] if scheme == "chothia" else KABAT_CDRS[role])
    cdrs: dict[str, str] = {"1": "", "2": "", "3": ""}
    cdr_seq_indices: dict[str, list[int]] = {"1": [], "2": [], "3": []}
    seq_cursor = start_idx
    pos_map: list[dict[str, Any]] = []
    cys23_ok = cys104_ok = False
    for (pos, ins), aa in dom_num:
        if aa == "-":
            continue
        if scheme == "imgt":
            if pos == 23 and ins.strip() == "" and aa == "C":
                cys23_ok = True
            if pos == 104 and ins.strip() == "" and aa == "C":
                cys104_ok = True
        else:
            if pos in (22, 23) and ins.strip() == "" and aa == "C":
                cys23_ok = True
            if pos in (88, 92) and ins.strip() == "" and aa == "C":
                cys104_ok = True
        region = "FR"
        for cid, (lo, hi) in cdr_bounds.items():
            if lo <= pos <= hi:
                cdrs[cid] += aa
                cdr_seq_indices[cid].append(seq_cursor)
                region = f"CDR{role}{cid}"
                break
        pos_map.append({"seq_idx": seq_cursor, "num": f"{pos}{ins.strip()}", "aa": aa, "region": region})
        seq_cursor += 1
    return {
        "is_antibody": True,
        "chain_type": ctype,
        "role": role,
        "species": dom_det.get("species"),
        "germline_v": dom_det.get("germlines", {}).get("v_gene", [[None]])[0][1] if isinstance(dom_det.get("germlines"), dict) else None,
        "v_domain_start": start_idx,
        "v_domain_end": end_idx,
        "sequence": clean,
        "cdrs": {f"{role}{k}": v for k, v in cdrs.items()},
        "cdr_seq_indices": {f"{role}{k}": v for k, v in cdr_seq_indices.items()},
        "canonical_disulfide_intact": bool(cys23_ok and cys104_ok),
        "numbering_scheme": scheme,
    }


def _scan_liabilities(cdrs: dict[str, str], full_seq: str) -> dict[str, Any]:
    hits: dict[str, list[dict[str, Any]]] = {
        "unpaired_cdr_cys": [],
        "n_glycosylation": [],
        "deamidation": [],
        "isomerization": [],
        "oxidation_met": [],
        "oxidation_trp": [],
    }
    for cdr_name, cseq in sorted(cdrs.items()):
        if not cseq:
            continue
        for m in re.finditer(r"C", cseq):
            hits["unpaired_cdr_cys"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": "C"})
        for m in re.finditer(r"N[^P][ST]", cseq):
            hits["n_glycosylation"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": m.group(0)})
        for m in re.finditer(r"N[GSTN]", cseq):
            hits["deamidation"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": m.group(0)})
        for m in re.finditer(r"D[GSD]", cseq):
            hits["isomerization"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": m.group(0)})
        for m in re.finditer(r"M", cseq):
            hits["oxidation_met"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": "M"})
        for m in re.finditer(r"W", cseq):
            hits["oxidation_trp"].append({"cdr": cdr_name, "pos": m.start() + 1, "motif": "W"})
    severe_count = len(hits["unpaired_cdr_cys"]) + len(hits["n_glycosylation"])
    oxidation_count = len(hits["oxidation_met"]) + len(hits["oxidation_trp"])
    non_oxidation_count = severe_count + len(hits["deamidation"]) + len(hits["isomerization"])
    total_count = sum(len(v) for v in hits.values())
    return {
        "hits": hits,
        "severe_liability_count": severe_count,
        "oxidation_liability_count": oxidation_count,
        "non_oxidation_liability_count": non_oxidation_count,
        "total_liability_count": total_count,
        "liability_free": non_oxidation_count == 0,
        "all_recorded_liabilities_zero": total_count == 0,
        "liability_free_scope": "severe_deamidation_isomerization_only_excludes_met_trp_oxidation",
        "net_charge_ph74": _net_charge(full_seq, 7.4),
        "theoretical_pi": _isoelectric_point(full_seq),
        "gravy": _gravy(full_seq),
    }


def _extract_structure_chains(struct_path: Path) -> tuple[gemmi.Structure, dict[str, dict[str, Any]]]:
    st = gemmi.read_structure(str(struct_path))
    st.setup_entities()
    model = st[0]
    chains: dict[str, dict[str, Any]] = {}
    for ch in model:
        residues = []
        seq_chars = []
        for res in ch:
            if res.het_flag == "A" and res.name in AA3_TO_1:
                residues.append(res)
                seq_chars.append(AA3_TO_1[res.name])
        if residues:
            chains[ch.name] = {
                "chain_id": ch.name,
                "sequence": "".join(seq_chars),
                "residues": residues,
                "length": len(residues),
            }
    return st, chains


def _extract_epitope(chains: dict[str, dict[str, Any]], ab_chain_ids: list[str], ag_chain_ids: list[str], cutoff: float) -> dict[str, Any]:
    ab_coords: list[tuple[float, float, float]] = []
    for cid in ab_chain_ids:
        for res in chains[cid]["residues"]:
            for atom in res:
                if atom.element.name != "H":
                    ab_coords.append((atom.pos.x, atom.pos.y, atom.pos.z))
    cutoff_sq = cutoff * cutoff
    epitope_entries: list[dict[str, Any]] = []
    indices_1based_first_ag: list[int] = []
    hotspots_pdb: list[str] = []
    for ag_idx, cid in enumerate(ag_chain_ids):
        for r_i, res in enumerate(chains[cid]["residues"], start=1):
            min_d2 = float("inf")
            for atom in res:
                if atom.element.name == "H":
                    continue
                ax, ay, az = atom.pos.x, atom.pos.y, atom.pos.z
                for bx, by, bz in ab_coords:
                    d2 = (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2
                    if d2 < min_d2:
                        min_d2 = d2
            if min_d2 <= cutoff_sq:
                resnum = res.seqid.num
                icode = (res.seqid.icode or "").strip()
                epitope_entries.append({
                    "chain": cid,
                    "pdb_resseq": resnum,
                    "insertion_code": icode,
                    "seq_index_1based": r_i,
                    "resname": res.name,
                    "min_distance_angstrom": round(math.sqrt(min_d2), 2),
                })
                hotspots_pdb.append(f"{cid}{resnum}{icode}")
                if ag_idx == 0:
                    indices_1based_first_ag.append(r_i)
    return {
        "cutoff_angstrom": cutoff,
        "antigen_chains": ag_chain_ids,
        "residue_count": len(epitope_entries),
        "primary_antigen_1based_indices": indices_1based_first_ag,
        "hotspot_residues": hotspots_pdb,
        "residues": epitope_entries,
    }


def _mask_sequence(seq: str, cdr_seq_indices: dict[str, list[int]], target_cdr: str) -> str:
    wanted = set()
    if target_cdr == "all":
        wanted = set(cdr_seq_indices.keys())
    else:
        wanted = {tok.strip().upper() for tok in target_cdr.split(",") if tok.strip()}
    chars = list(seq)
    for k, idxs in cdr_seq_indices.items():
        if k.upper() in wanted:
            for idx in idxs:
                if 0 <= idx < len(chars):
                    chars[idx] = "X"
    return "".join(chars)


def _parse_sequences_input(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        return []
    if path.suffix.lower() == ".json" or raw.startswith("{") or raw.startswith("["):
        doc = json.loads(raw)
        cands = doc.get("candidates", []) if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        out = []
        for idx, c in enumerate(cands):
            if not isinstance(c, dict):
                continue
            cid = str(c.get("candidate_id") or c.get("id") or f"cand_{idx+1}")
            h_seq = c.get("heavy_sequence") or c.get("vh_sequence") or ""
            l_seq = c.get("light_sequence") or c.get("vl_sequence") or ""
            if not h_seq and isinstance(c.get("chain_sequences"), dict):
                cs = c["chain_sequences"]
                h_seq = cs.get("H") or cs.get("heavy") or ""
                l_seq = cs.get("L") or cs.get("light") or ""
            if not h_seq and isinstance(c.get("sequence"), str):
                parts = [p.strip() for p in re.split(r"[:/]", c["sequence"]) if p.strip()]
                h_seq = parts[0] if parts else ""
                l_seq = parts[1] if len(parts) > 1 else ""
            if h_seq or l_seq:
                out.append({"candidate_id": cid, "heavy_sequence": h_seq, "light_sequence": l_seq})
        return out
    # FASTA
    seqs: dict[str, list[str]] = {}
    cur = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur = line[1:].split()[0]
            seqs[cur] = []
        elif cur is not None:
            seqs[cur].append(line)
    flat = {k: "".join(v) for k, v in seqs.items()}
    if "H" in flat or "L" in flat:
        return [{"candidate_id": path.stem, "heavy_sequence": flat.get("H", ""), "light_sequence": flat.get("L", "")}]
    return [{"candidate_id": k, "heavy_sequence": v, "light_sequence": ""} for k, v in flat.items()]


def main() -> None:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", default="")
    ap.add_argument("--sequences-input", default="")
    ap.add_argument("--heavy-chain", default="")
    ap.add_argument("--light-chain", default="")
    ap.add_argument("--antigen-chains", default="")
    ap.add_argument("--scheme", default="imgt", choices=["imgt", "chothia", "kabat"])
    ap.add_argument("--target-cdr", default="H3")
    ap.add_argument("--epitope-cutoff", type=float, default=5.0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    struct_path = Path(args.structure).resolve() if args.structure and args.structure.strip() else None
    seq_path = Path(args.sequences_input).resolve() if args.sequences_input and args.sequences_input.strip() else None
    if struct_path is None and seq_path is None:
        raise SystemExit("Provide at least one of --structure or --sequences-input")

    chain_annotations: dict[str, dict[str, Any]] = {}
    heavy_id = args.heavy_chain.strip()
    light_id = args.light_chain.strip()
    ag_ids = [c.strip() for c in args.antigen_chains.split(",") if c.strip()]
    epitope_info: dict[str, Any] = {
        "cutoff_angstrom": args.epitope_cutoff,
        "antigen_chains": [],
        "residue_count": 0,
        "primary_antigen_1based_indices": [],
        "hotspot_residues": [],
        "residues": [],
    }
    struct_chains: dict[str, dict[str, Any]] = {}
    target_id = "antibody_target"
    struct_sha = None
    if struct_path is not None and struct_path.is_file():
        target_id = struct_path.stem
        struct_sha = _sha256_file(struct_path)
        _, struct_chains = _extract_structure_chains(struct_path)
        for cid, info in struct_chains.items():
            chain_annotations[cid] = _number_chain(cid, info["sequence"], args.scheme)
        if not heavy_id:
            heavy_id = next((cid for cid, a in chain_annotations.items() if a.get("role") == "H"), "")
        if not light_id:
            light_id = next((cid for cid, a in chain_annotations.items() if a.get("role") == "L"), "")
        ab_set = {c for c in (heavy_id, light_id) if c}
        if not ag_ids:
            ag_ids = [cid for cid in struct_chains if cid not in ab_set]
        if ab_set and ag_ids:
            epitope_info = _extract_epitope(struct_chains, sorted(ab_set), ag_ids, args.epitope_cutoff)

    # Assemble candidate list to evaluate (either sequences_input cohort or primary structure antibody)
    eval_items: list[dict[str, Any]] = []
    if seq_path is not None and seq_path.is_file():
        eval_items = _parse_sequences_input(seq_path)
    if not eval_items and (heavy_id or light_id):
        eval_items = [{
            "candidate_id": f"{target_id}_wildtype",
            "heavy_sequence": struct_chains[heavy_id]["sequence"] if heavy_id in struct_chains else "",
            "light_sequence": struct_chains[light_id]["sequence"] if light_id in struct_chains else "",
        }]

    candidate_reports: list[dict[str, Any]] = []
    for item in eval_items:
        h_ann = _number_chain(f"{item['candidate_id']}_H", item.get("heavy_sequence", ""), args.scheme) if item.get("heavy_sequence") else None
        l_ann = _number_chain(f"{item['candidate_id']}_L", item.get("light_sequence", ""), args.scheme) if item.get("light_sequence") else None
        merged_cdrs: dict[str, str] = {}
        if h_ann and h_ann.get("is_antibody"):
            merged_cdrs.update(h_ann["cdrs"])
        if l_ann and l_ann.get("is_antibody"):
            merged_cdrs.update(l_ann["cdrs"])
        full_fv = (item.get("heavy_sequence") or "") + (item.get("light_sequence") or "")
        dev = _scan_liabilities(merged_cdrs, full_fv)
        cdr_h3 = merged_cdrs.get("H3", "")
        candidate_reports.append({
            "candidate_id": item["candidate_id"],
            "format": "Fab/Fv" if (item.get("heavy_sequence") and item.get("light_sequence")) else "VHH/single_chain",
            "heavy_sequence": item.get("heavy_sequence", ""),
            "light_sequence": item.get("light_sequence", ""),
            "cdrs": merged_cdrs,
            "cdr_h3_length": len(cdr_h3),
            "cdr_h3_net_charge_ph74": _net_charge(cdr_h3, 7.4) if cdr_h3 else 0.0,
            "heavy_canonical_disulfide_intact": bool(h_ann and h_ann.get("canonical_disulfide_intact")),
            "light_canonical_disulfide_intact": bool(l_ann and l_ann.get("canonical_disulfide_intact")) if item.get("light_sequence") else None,
            "heavy_species": h_ann.get("species") if h_ann else None,
            "heavy_germline_v": h_ann.get("germline_v") if h_ann else None,
            "developability": dev,
            "masked_heavy": _mask_sequence(h_ann["sequence"], h_ann["cdr_seq_indices"], args.target_cdr) if (h_ann and h_ann.get("is_antibody")) else item.get("heavy_sequence", ""),
            "masked_light": _mask_sequence(l_ann["sequence"], l_ann["cdr_seq_indices"], args.target_cdr) if (l_ann and l_ann.get("is_antibody")) else item.get("light_sequence", ""),
        })

    primary = candidate_reports[0] if candidate_reports else {
        "candidate_id": "none", "cdr_h3_length": 0, "cdrs": {}, "masked_heavy": "", "masked_light": "",
    }
    # Write masked-design.fasta (>H, >L, >A) ready for IgGM and OpenDDE-v2
    fasta_lines: list[str] = []
    if primary.get("masked_heavy"):
        fasta_lines.extend([">H", primary["masked_heavy"]])
    if primary.get("masked_light"):
        fasta_lines.extend([">L", primary["masked_light"]])
    for idx_ag, cid in enumerate(ag_ids):
        if cid not in struct_chains:
            continue
        header = ">A" if idx_ag == 0 else f">{cid}"
        fasta_lines.extend([header, struct_chains[cid]["sequence"]])
    (out_dir / "masked-design.fasta").write_text("\n".join(fasta_lines) + "\n", encoding="utf-8")

    # Write Draft 2020-12 compliant gx.target_spec/2 (science_io.schema.json#/$defs/TargetSpecV2)
    def _clean_alpha_seq(seq: str) -> str:
        return re.sub(r"[^A-Za-z]", "", str(seq or ""))

    def _infer_structure_format(path: Path) -> str:
        lo = path.name.lower()
        if lo.endswith((".cif.gz", ".mmcif.gz")):
            return "mmcif_gz"
        if lo.endswith((".pdb.gz", ".ent.gz")):
            return "pdb_gz"
        if lo.endswith((".cif", ".mmcif")):
            return "mmcif"
        return "pdb"

    entities: list[dict[str, Any]] = []
    for cid in ag_ids:
        if cid in struct_chains:
            ent: dict[str, Any] = {"chain": cid[:8], "role": "target", "molecule": "protein"}
            seq_val = _clean_alpha_seq(struct_chains[cid]["sequence"])
            if seq_val:
                ent["sequence"] = seq_val
                ent["sequence_scheme"] = "deposited_observed"
            entities.append(ent)
    if heavy_id and heavy_id in struct_chains:
        ent = {"chain": heavy_id[:8], "role": "binder", "molecule": "protein"}
        seq_val = _clean_alpha_seq(struct_chains[heavy_id]["sequence"])
        if seq_val:
            ent["sequence"] = seq_val
            ent["sequence_scheme"] = "deposited_observed"
        entities.append(ent)
    if light_id and light_id in struct_chains:
        ent = {"chain": light_id[:8], "role": "binder", "molecule": "protein"}
        seq_val = _clean_alpha_seq(struct_chains[light_id]["sequence"])
        if seq_val:
            ent["sequence"] = seq_val
            ent["sequence_scheme"] = "deposited_observed"
        entities.append(ent)
    # Sequence-only mode (no structure): populate binder entities from primary candidate so minItems>=1 holds honestly
    if not entities:
        p_h = _clean_alpha_seq(primary.get("heavy_sequence", ""))
        p_l = _clean_alpha_seq(primary.get("light_sequence", ""))
        if p_h:
            entities.append({
                "chain": (heavy_id or "H")[:8],
                "role": "binder",
                "molecule": "protein",
                "sequence": p_h,
                "sequence_scheme": "mature",
            })
        if p_l:
            entities.append({
                "chain": (light_id or "L")[:8],
                "role": "binder",
                "molecule": "protein",
                "sequence": p_l,
                "sequence_scheme": "mature",
            })
        if not entities:
            entities.append({"chain": (heavy_id or "H")[:8], "role": "binder", "molecule": "protein"})

    hotspot_refs: list[dict[str, Any]] = []
    for res_entry in epitope_info.get("residues") or ():
        ref_item: dict[str, Any] = {
            "chain": str(res_entry["chain"])[:8],
            "number": int(res_entry["pdb_resseq"]),
            "scheme": "author",
        }
        ic = str(res_entry.get("insertion_code") or "").strip()
        if ic:
            ref_item["insertion_code"] = ic[:4]
        rn = re.sub(r"[^A-Z]", "", str(res_entry.get("resname") or "").upper())
        if 1 <= len(rn) <= 3:
            ref_item["expected_residue"] = rn
        hotspot_refs.append(ref_item)

    target_spec: dict[str, Any] = {
        "schema": "gx.target_spec/2",
        "target_id": (target_id or "antibody_target")[:128],
        "entities": entities,
        "hotspot_origin": "auto_surface_heuristic",
        "design_constraints": {
            "chemistry": "linear",
        },
    }
    if struct_path is not None and struct_path.is_file():
        struct_block: dict[str, Any] = {
            "artifact_ref": (os.environ.get("GX_INPUT_STRUCTURE_REF") or struct_path.name),
            "format": _infer_structure_format(struct_path),
        }
        if struct_sha and re.fullmatch(r"[0-9a-f]{64}", struct_sha):
            struct_block["sha256"] = struct_sha
        target_spec["structure"] = struct_block
    if hotspot_refs:
        target_spec["hotspot_residues"] = hotspot_refs
    (out_dir / "target-spec.json").write_text(json.dumps(target_spec, indent=2) + "\n", encoding="utf-8")

    liability_free = sum(1 for c in candidate_reports if c["developability"]["liability_free"])
    all_liabilities_zero = sum(1 for c in candidate_reports if c["developability"]["all_recorded_liabilities_zero"])
    report = {
        "schema": "gx.antibody_prep/1",
        "capability": CAPABILITY,
        "scheme": args.scheme,
        "target_cdr": args.target_cdr,
        "detected_chains": {
            "heavy_chain": heavy_id or None,
            "light_chain": light_id or None,
            "antigen_chains": ag_ids,
        },
        "counts": {
            "candidates": len(candidate_reports),
            "liability_free": liability_free,
            "with_liabilities": len(candidate_reports) - liability_free,
            "all_liabilities_zero": all_liabilities_zero,
            "with_any_recorded_liability": len(candidate_reports) - all_liabilities_zero,
            "liability_free_excludes_oxidation": True,
        },
        "primary_antibody": {
            "candidate_id": primary["candidate_id"],
            "format": primary.get("format"),
            "cdr_h3_length": int(primary.get("cdr_h3_length", 0)),
            "cdrs": primary.get("cdrs", {}),
            "canonical_disulfide_intact": primary.get("heavy_canonical_disulfide_intact"),
            "liability_free": primary.get("developability", {}).get("liability_free"),
            "all_recorded_liabilities_zero": primary.get("developability", {}).get("all_recorded_liabilities_zero"),
            "net_charge_ph74": primary.get("developability", {}).get("net_charge_ph74"),
        },
        "epitope": epitope_info,
        "candidates": candidate_reports,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "antibody-prep-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
