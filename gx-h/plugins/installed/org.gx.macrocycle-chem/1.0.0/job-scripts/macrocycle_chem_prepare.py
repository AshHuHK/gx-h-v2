#!/usr/bin/env python3
"""Macrocycle cheminformatics preparation & descriptor plugin (`macrocycle-chem-prepare@1`).

Single-source GX thin-compiled capability combining RDKit and `dfwlab/cyclicpeptide` (MIT)
to normalize cyclic peptide candidates (SMILES, 1-letter / 3-letter / IUPAC sequences, or
canonical L-AA cyclic HELM) into a typed `bio.macrocycle_candidates/1` object without
widening `gx.candidate_cohort/4` or enforcing hard-coded downstream model routing.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from rdkit import Chem, RDLogger
from rdkit.Chem import Descriptors, Lipinski, rdMolDescriptors

RDLogger.DisableLog("rdApp.*")

CAPABILITY = "macrocycle-chem-prepare@1"
ENV_ID = "gx-cycpep-tools"

AA1_SET = frozenset("ACDEFGHIKLMNPQRSTVWY")
AA3_MAP: dict[str, str] = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F",
    "GLY": "G", "HIS": "H", "ILE": "I", "LYS": "K", "LEU": "L",
    "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R",
    "SER": "S", "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y",
}
N_METHYL_AMIDE_SMARTS = Chem.MolFromSmarts("[NX3;H0]([CH3])C(=O)")

GX_METHOD_SPEC = {
    "id": "org.gx.macrocycle-chem",
    "version": "1.0.0",
    "description": "Pre-3D cyclic peptide cheminformatics normalization, sequence-to-SMILES conversion (dfwlab/cyclicpeptide + RDKit), canonical deduplication, and physicochemical descriptors emitting bio.macrocycle_candidates/1.",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "cpu_analysis,macrocycle_design",
        "gx_capability_tags": "macrocycle_design,cyclic_peptide,cheminformatics,smiles,rdkit,descriptors,deduplication,heavy_atom_count",
        "gx_capability_tags_zh": "大环肽化学信息学,环肽标准化,SMILES转换,理化描述符,去重",
    },
    "capability_id": "macrocycle-chem-prepare",
    "capability_version": "1",
    "env_id": "gx-cycpep-tools",
    "entry_script": "job-scripts/macrocycle_chem_prepare.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--input",
        "{in.candidates_input}",
        "--input-format",
        "{param.input_format}",
        "--assume-cyclic",
        "{param.assume_cyclic}",
        "--deduplicate",
        "{param.deduplicate}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "input_format": "auto",
        "assume_cyclic": "true",
        "deduplicate": "true",
    },
    "resources": {
        "cpu_threads": 2,
        "wall_seconds": 300,
        "memory_mib": 4096,
    },
    "weights": [],
    "required_data": [],
    "outputs": [
        {
            "name": "macrocycle-candidates.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "analysis",
            "source_roles": ["candidates_input"],
            "metric_specs": {
                "valid_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/valid",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "invalid_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/invalid",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "duplicates_collapsed": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/duplicates_collapsed",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "max_heavy_atom_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/summary_stats/max_heavy_atom_count",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
            },
        },
        {
            "name": "macrocycle-candidates.csv",
            "kind": "file:csv_table",
            "required": True,
            "nature": "analysis",
            "source_roles": ["candidates_input"],
        },
    ],
    "method_card": {
        "family": "macrocycle_cheminformatics",
        "objective": "Normalize SMILES, canonical L-AA sequences, or canonical L-AA cyclic HELM inputs into deduplicated canonical SMILES and physicochemical descriptors (including heavy_atom_count, MW, TPSA, cLogP, HBD/HBA, rotatable bonds, macrocycle ring size, N-methyl amides) as a typed bio.macrocycle_candidates/1 object.",
        "mechanism": "Converts canonical peptide sequences via dfwlab/cyclicpeptide.Sequence2Structure.seq2stru_essentialAA and parses/sanitizes molecular graphs via RDKit, recording heavy_atom_count as a factual data field without imposing downstream folding-engine routing rules.",
        "estimator": "Exact deterministic RDKit molecular descriptors and canonical isomeric SMILES / InChIKey identity.",
        "training_data_lineage": "None (deterministic cheminformatics and graph-based molecular descriptors).",
        "applicable_domain": {
            "candidates_input": {
                "accepts": "CSV (smiles/sequence/helm column), JSON (list or bio.macrocycle_candidates/1), or plain newline-delimited SMILES/sequences.",
                "randomness": {"mode": "deterministic"},
            },
        },
    },
    "applicable_domain": {
        "gx.science_handoff/1": {
            "port_purposes": {
                "candidates_input": "general_downstream",
                "default": "general_downstream",
            },
        },
    },
    "contract": {
        "runtime_dependencies": {
            "requirements": {
                "rdkit": ">=2024.3.2",
                "cyclicpeptide": ">=1.3.0",
            },
        },
        "input_slots": {},
        "output_slots": {
            "macrocycle-candidates.json": {"object_type": "bio.macrocycle_candidates/1"},
        },
        "parameter_specs": {
            "input_format": {
                "type": "str",
                "choices": ["auto", "csv", "json", "lines"],
                "description": "Input file format ('auto' infers from file extension and content).",
            },
            "assume_cyclic": {
                "type": "str",
                "choices": ["true", "false"],
                "description": "When converting bare peptide sequences, close head-to-tail amide macrocycle ('true') or keep linear ('false').",
            },
            "deduplicate": {
                "type": "str",
                "choices": ["true", "false"],
                "description": "Collapse duplicate canonical isomeric SMILES entries while recording duplicates_collapsed.",
            },
        },
        "summary_projection": {
            "match_schema_prefix": "gx.bio.macrocycle_candidates/",
            "copy_keys": [
                "schema",
                "object_type",
                "capability",
                "counts",
                "summary_stats",
                "elapsed_seconds",
            ],
            "static_fields": {
                "summary_projected": True,
            },
        },
    },
    "licence": "GX release source using RDKit (BSD-3-Clause) and dfwlab/cyclicpeptide (MIT).",
    "licence_basis": "RDKit is BSD-3-Clause; dfwlab/cyclicpeptide is MIT.",
    "limitations": "Deterministic 2D/graph cheminformatics only. Non-canonical monomers in bare sequences or complex multi-branch HELM strings must be supplied directly as explicit isomeric SMILES; unsupported HELM monomers are reported explicitly as invalid rather than silently proxied. Physicochemical descriptors (including Ro5/Veber flags and heavy_atom_count) are observational data fields, not experimental permeability or oral bioavailability.",
}


class Refused(Exception):
    pass


def _parse_bool(raw: str, name: str) -> bool:
    low = str(raw or "").strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"parameter '{name}' must be 'true' or 'false', got {raw!r}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_simple_canonical_helm(raw: str) -> tuple[str | None, bool, str | None]:
    """Parse canonical L-AA single-polymer HELM (`PEPTIDE1{A.F.G.K.L}$PEPTIDE1,PEPTIDE1,1:R1-5:R2$$$`)."""
    m = re.match(r"^PEPTIDE1\{([^}]+)\}\$([^$]*)", raw.strip())
    if not m:
        return None, False, "unsupported_helm_syntax"
    monomers = [tok.strip() for tok in m.group(1).split(".") if tok.strip()]
    if not monomers:
        return None, False, "empty_helm_polymer"
    if not all(len(tok) == 1 and tok in AA1_SET for tok in monomers):
        return None, False, "noncanonical_helm_monomer_supply_explicit_smiles"
    conn = m.group(2).strip()
    is_cyc = bool(re.search(rf"1:R1-{len(monomers)}:R2|{len(monomers)}:R2-1:R1", conn))
    return "".join(monomers), is_cyc, None


def _resolve_raw_record(
    raw_value: str,
    *,
    explicit_kind: str | None,
    assume_cyclic: bool,
) -> tuple[Chem.Mol | None, str, str | None, str | None]:
    """Return `(mol, input_kind, peptide_sequence_or_none, error_or_none)`."""
    val = str(raw_value or "").strip()
    if not val:
        return None, "empty", None, "empty_input"

    # 1. Explicit HELM
    if val.startswith("PEPTIDE1{") or explicit_kind == "helm":
        seq, is_cyc, err = _parse_simple_canonical_helm(val)
        if err or not seq:
            return None, "helm", None, err or "helm_parse_failed"
        from cyclicpeptide import Sequence2Structure

        smi, mol = Sequence2Structure.seq2stru_essentialAA(seq, cyclic=is_cyc)
        if mol is None or not smi:
            return None, "helm", seq, "cyclicpeptide_seq2stru_failed"
        return Chem.MolFromSmiles(smi), "helm_canonical", seq, None

    # 2. Check hyphenated 3-letter canonical sequence (e.g. Ala-Phe-Gly-Lys-Leu)
    if "-" in val and not any(ch in val for ch in "()=#[]@\\/"):
        parts = [p.strip().upper() for p in val.split("-") if p.strip()]
        if len(parts) >= 3 and all(p in AA3_MAP for p in parts):
            seq = "".join(AA3_MAP[p] for p in parts)
            from cyclicpeptide import Sequence2Structure

            smi, mol = Sequence2Structure.seq2stru_essentialAA(seq, cyclic=assume_cyclic)
            if mol is None or not smi:
                return None, "sequence_3letter", seq, "cyclicpeptide_seq2stru_failed"
            return Chem.MolFromSmiles(smi), "sequence_3letter", seq, None

    # 3. Check bare 1-letter canonical peptide sequence (length >= 3, purely standard AA letters,
    #    and NOT purely valid aromatic/element SMILES like "CCC" when explicit_kind == "smiles")
    if explicit_kind != "smiles" and len(val) >= 3 and val.isalpha() and val.upper() == val and all(ch in AA1_SET for ch in val):
        # Heuristic: letters like C, N, O, P, S, F, I, H, K, V, W, Y are also element symbols;
        # real cyclic peptide SMILES always contain ring digits/parentheses/brackets.
        from cyclicpeptide import Sequence2Structure

        smi, mol = Sequence2Structure.seq2stru_essentialAA(val, cyclic=assume_cyclic)
        if mol is None or not smi:
            return None, "sequence_1letter", val, "cyclicpeptide_seq2stru_failed"
        return Chem.MolFromSmiles(smi), "sequence_1letter", val, None

    # 4. Standard SMILES via RDKit
    mol = Chem.MolFromSmiles(val)
    if mol is not None:
        return mol, "smiles", None, None

    return None, "unknown", None, "unparseable_smiles_or_sequence"


def _load_input_rows(path: Path, fmt: str) -> list[dict[str, Any]]:
    raw_text = path.read_text(encoding="utf-8")
    eff_fmt = fmt
    if eff_fmt == "auto":
        suf = path.suffix.lower()
        stripped = raw_text.lstrip()
        if suf == ".json" or stripped.startswith(("{", "[")):
            eff_fmt = "json"
        elif suf in (".csv", ".tsv"):
            eff_fmt = "csv"
        else:
            eff_fmt = "lines"

    rows: list[dict[str, Any]] = []
    if eff_fmt == "json":
        doc = json.loads(raw_text)
        items = doc.get("candidates") if isinstance(doc, dict) else doc
        if not isinstance(items, list):
            raise Refused("JSON input must be a list of items or an object with a 'candidates' list")
        for idx, item in enumerate(items):
            if isinstance(item, str):
                rows.append({"candidate_id": f"cand_{idx + 1:04d}", "raw_value": item, "explicit_kind": None})
            elif isinstance(item, dict):
                cid = str(item.get("candidate_id") or item.get("id") or item.get("name") or f"cand_{idx + 1:04d}")
                if item.get("canonical_smiles") or item.get("smiles"):
                    rv, ek = str(item.get("canonical_smiles") or item.get("smiles")), "smiles"
                elif item.get("helm"):
                    rv, ek = str(item["helm"]), "helm"
                elif item.get("sequence"):
                    rv, ek = str(item["sequence"]), "sequence"
                else:
                    rv, ek = "", None
                rows.append({"candidate_id": cid, "raw_value": rv, "explicit_kind": ek, "extra": item})
            else:
                rows.append({"candidate_id": f"cand_{idx + 1:04d}", "raw_value": "", "explicit_kind": None})
    elif eff_fmt == "csv":
        delim = "\t" if path.suffix.lower() == ".tsv" else ","
        reader = csv.DictReader(raw_text.splitlines(), delimiter=delim)
        if not reader.fieldnames:
            raise Refused("CSV input has no header row")
        fields_low = {f.strip().lower(): f for f in reader.fieldnames if f}
        for idx, r in enumerate(reader):
            cid_col = next((fields_low[k] for k in ("candidate_id", "id", "name", "peptide_id") if k in fields_low), None)
            cid = str(r.get(cid_col) or "").strip() if cid_col else ""
            if not cid:
                cid = f"cand_{idx + 1:04d}"
            rv, ek = "", None
            for col_key, kind in (("canonical_smiles", "smiles"), ("smiles", "smiles"), ("helm", "helm"), ("sequence", "sequence"), ("seq", "sequence")):
                if col_key in fields_low and str(r.get(fields_low[col_key]) or "").strip():
                    rv = str(r[fields_low[col_key]]).strip()
                    ek = kind
                    break
            rows.append({"candidate_id": cid, "raw_value": rv, "explicit_kind": ek})
    else:
        for idx, line in enumerate(raw_text.splitlines()):
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(">"):
                continue
            parts = s.split()
            if len(parts) >= 2 and not parts[0].startswith("PEPTIDE1{") and Chem.MolFromSmiles(parts[0]) is not None:
                rv, cid = parts[0], parts[1]
            else:
                rv, cid = s, f"cand_{idx + 1:04d}"
            rows.append({"candidate_id": cid, "raw_value": rv, "explicit_kind": None})
    return rows


def _compute_descriptors(mol: Chem.Mol) -> dict[str, Any]:
    from cyclicpeptide import PropertyAnalysis

    cp_props = PropertyAnalysis.cal_chemial_physical_properties(mol)
    cp_props = PropertyAnalysis.cal_rules(cp_props)
    can_smi = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    inchi = Chem.MolToInchi(mol)
    inchikey = Chem.InchiToInchiKey(inchi) if inchi else None
    ri = mol.GetRingInfo()
    ring_sizes = [len(r) for r in ri.AtomRings()]
    max_ring_size = max(ring_sizes) if ring_sizes else 0
    n_me_amides = len(mol.GetSubstructMatches(N_METHYL_AMIDE_SMARTS)) if N_METHYL_AMIDE_SMARTS is not None else 0

    return {
        "canonical_smiles": can_smi,
        "inchikey": inchikey,
        "molecular_formula": rdMolDescriptors.CalcMolFormula(mol),
        "heavy_atom_count": int(Lipinski.HeavyAtomCount(mol)),
        "molecular_weight": round(float(Descriptors.MolWt(mol)), 4),
        "exact_mass": round(float(cp_props["Exact_Mass"]), 4),
        "tpsa": round(float(cp_props["Topological_Polar_Surface_Area"]), 4),
        "clogp": round(float(cp_props["Crippen_LogP"]), 4),
        "hbd": int(cp_props["Hydrogen_Bond_Donor_Count"]),
        "hba": int(cp_props["Hydrogen_Bond_Acceptor_Count"]),
        "rotatable_bonds": int(cp_props["Rotatable_Bond_Count"]),
        "formal_charge": int(cp_props["Formal_Charge"]),
        "ring_count": int(cp_props["Number_of_Rings"]),
        "aromatic_ring_count": int(rdMolDescriptors.CalcNumAromaticRings(mol)),
        "max_ring_size": int(max_ring_size),
        "is_macrocycle_ring": bool(max_ring_size >= 12),
        "n_methyl_amide_count": int(n_me_amides),
        "lipinski_ro5": bool(cp_props["Rule_of_Five"]),
        "veber_rule": bool(cp_props["Veber_Rule"]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--input-format", default="auto", choices=("auto", "csv", "json", "lines"))
    ap.add_argument("--assume-cyclic", default="true")
    ap.add_argument("--deduplicate", default="true")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    assume_cyclic = _parse_bool(args.assume_cyclic, "assume_cyclic")
    deduplicate = _parse_bool(args.deduplicate, "deduplicate")
    if not args.input.is_file():
        raise Refused(f"Input file does not exist: {args.input}")

    input_sha = _sha256_file(args.input)
    raw_rows = _load_input_rows(args.input, args.input_format)
    if not raw_rows:
        raise Refused("Input contains zero candidate rows")

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    candidates: list[dict[str, Any]] = []
    invalid_records: list[dict[str, Any]] = []
    seen_smiles: dict[str, str] = {}
    duplicates_collapsed = 0

    for idx, row in enumerate(raw_rows):
        cid = str(row["candidate_id"])
        mol, kind, seq, err = _resolve_raw_record(
            row["raw_value"],
            explicit_kind=row.get("explicit_kind"),
            assume_cyclic=assume_cyclic,
        )
        if mol is None or err is not None:
            invalid_records.append({
                "row_index": idx,
                "candidate_id": cid,
                "raw_input": row["raw_value"],
                "input_kind": kind,
                "error": err or "parse_failed",
            })
            continue

        desc = _compute_descriptors(mol)
        can_smi = desc["canonical_smiles"]
        if deduplicate and can_smi in seen_smiles:
            duplicates_collapsed += 1
            continue
        seen_smiles[can_smi] = cid

        entry = {
            "candidate_id": cid,
            "input_kind": kind,
            "raw_input": row["raw_value"],
            "sequence": seq,
            **desc,
        }
        candidates.append(entry)

    heavy_counts = [c["heavy_atom_count"] for c in candidates]
    mws = [c["molecular_weight"] for c in candidates]
    tpsas = [c["tpsa"] for c in candidates]
    clogps = [c["clogp"] for c in candidates]

    summary_stats = {
        "max_heavy_atom_count": max(heavy_counts) if heavy_counts else 0,
        "min_heavy_atom_count": min(heavy_counts) if heavy_counts else 0,
        "median_heavy_atom_count": round(float(statistics.median(heavy_counts)), 2) if heavy_counts else None,
        "median_molecular_weight": round(float(statistics.median(mws)), 2) if mws else None,
        "median_tpsa": round(float(statistics.median(tpsas)), 2) if tpsas else None,
        "median_clogp": round(float(statistics.median(clogps)), 3) if clogps else None,
        "macrocycle_ring_count": sum(1 for c in candidates if c["is_macrocycle_ring"]),
    }
    counts = {
        "input_rows": len(raw_rows),
        "valid": len(candidates),
        "invalid": len(invalid_records),
        "duplicates_collapsed": duplicates_collapsed,
    }
    elapsed = round(time.monotonic() - t0, 3)

    doc = {
        "schema": "gx.bio.macrocycle_candidates/1",
        "object_type": "bio.macrocycle_candidates/1",
        "capability": CAPABILITY,
        "env_id": ENV_ID,
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "input_sha256": input_sha,
        "assume_cyclic": assume_cyclic,
        "deduplicate": deduplicate,
        "counts": counts,
        "summary_stats": summary_stats,
        "candidates": candidates,
        "invalid_records": invalid_records,
        "elapsed_seconds": elapsed,
        "notes": "heavy_atom_count and physicochemical descriptors are observational data fields; downstream folding or permeability choices remain autonomous.",
    }
    (out_dir / "macrocycle-candidates.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    csv_cols = [
        "candidate_id", "canonical_smiles", "inchikey", "input_kind", "sequence",
        "molecular_formula", "heavy_atom_count", "molecular_weight", "exact_mass",
        "tpsa", "clogp", "hbd", "hba", "rotatable_bonds", "formal_charge",
        "ring_count", "aromatic_ring_count", "max_ring_size", "is_macrocycle_ring",
        "n_methyl_amide_count", "lipinski_ro5", "veber_rule",
    ]
    with (out_dir / "macrocycle-candidates.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=csv_cols, extrasaction="ignore")
        w.writeheader()
        for c in candidates:
            w.writerow(c)

    print(json.dumps({"capability": CAPABILITY, "counts": counts, "summary_stats": summary_stats}, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
