"""Unified v3 enzyme variant panel builder (Gemmi crosswalk + nullable unknown duration + preserved assay notes).

Supersedes legacy `enzyme-panel-build@2` cleanly without modifying SHA-pinned `plugins/installed/*`:
  1. Keeps unknown `duration_minutes` as `None` (no forced fake `1.0` placeholder!) and preserves assay notes/metadata.
  2. Uses Gemmi `construct_crosswalk` automatically when no explicit crosswalk is provided (handles offsets,
     homotetramer chains transparently, and crystal point mutations without losing aligned residues).
  3. Produces 100% schema- & digest-compatible outputs (`panel.json`, `parent-backbone.pdb`, `parent-holo.pdb`,
     `assay.json`, `substrate.json`, `temperature.json`) for all downstream enzyme stability/activity models.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Mapping

GX_METHOD_SPEC = {
    "id": "enzyme-panel-build@3",
    "description": "General enzyme variant panel builder with Gemmi numbering crosswalk, nullable unknown duration_minutes, and preserved assay notes.",
    "inputs": [
        {"role": "parent_spec", "required": True},
        {"role": "structure", "required": True},
        {"role": "mutations_spec", "required": True},
        {"role": "assay", "required": True},
        {"role": "catalytic_motif", "required": False},
    ],
    "outputs": [
        {"name": "panel.json", "object_type": "gx.enzyme_variant_panel/2"},
        {"name": "parent-backbone.pdb", "object_type": "bio.structure/1"},
        {"name": "parent-holo.pdb", "object_type": "bio.structure/1"},
        {"name": "assay.json", "object_type": "gx.enzyme_assay/2"},
        {"name": "substrate.json", "object_type": "gx.enzyme_substrate/1"},
        {"name": "temperature.json", "object_type": "gx.enzyme_temperature/1"},
    ],
    "resources": {"cpu_threads": 2, "memory_mib": 4096, "wall_seconds": 300},
    "method_card": {"family": "enzyme_panel", "mechanism": "gemmi_crosswalk_nullable_assay_panel_builder"},
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "assay": {"object_type": "gx.enzyme_assay/2"},
    },
    "reusable": True,
}

_PRESERVED_ASSAY_META_KEYS = (
    "note", "notes", "duration_meaning", "measurement_stage", "provenance", "source", "source_ref", "description", "target_endpoint",
)


def _find_harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[2]


def _extract_protected_positions(parent_spec: dict[str, Any], motif_doc: dict[str, Any] | None = None) -> set[int]:
    protected: set[int] = set()
    for item in parent_spec.get("protected_residues") or ():
        if isinstance(item, int):
            protected.add(item)
        elif isinstance(item, dict) and isinstance(item.get("pos", item.get("position")), int):
            protected.add(int(item.get("pos", item.get("position"))))
    for cm in (parent_spec.get("catalytic_motif"), motif_doc):
        if not isinstance(cm, dict):
            continue
        for pos in cm.get("protected_parent_positions") or ():
            if isinstance(pos, int):
                protected.add(pos)
        for item in cm.get("protected_residues") or ():
            if isinstance(item, int):
                protected.add(item)
            elif isinstance(item, dict) and isinstance(item.get("pos", item.get("parent_pos")), int):
                protected.add(int(item.get("pos", item.get("parent_pos"))))
        for res in cm.get("catalytic_residues") or ():
            if isinstance(res, dict) and isinstance(res.get("parent_pos", res.get("pos")), int):
                protected.add(int(res.get("parent_pos", res.get("pos"))))
    return protected


def _load_optional_motif(path: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    if path is None or str(path) in ("", "NONE", "none", "null", "/dev/null") or not path.is_file():
        return None, None
    raw = path.read_bytes()
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(doc, dict) or doc.get("schema") != "gx.catalytic_motif/1":
        return None, None
    return doc, hashlib.sha256(raw).hexdigest()


def _normalize_assay_flexible(assay: Mapping[str, Any]) -> dict[str, Any]:
    """Validate enzyme assay without forcing fake duration_minutes when experimentally unknown."""
    if not isinstance(assay, Mapping):
        raise ValueError("Assay attachment must be a JSON object.")
    schema = assay.get("schema")
    if schema not in (None, "", "gx.enzyme_assay/2", "gx.glycosidase_activity_assay/1"):
        raise ValueError(f"Unsupported assay schema {schema!r}; expected gx.enzyme_assay/2.")
    smiles = str(assay.get("substrate_smiles") or assay.get("smiles") or "").strip()
    if not smiles:
        raise ValueError("Assay must declare non-empty substrate_smiles.")
    temp = assay.get("temperature_c")
    ph = assay.get("ph")
    dur = assay.get("duration_minutes")
    if temp is not None:
        if type(temp) not in (int, float) or not math.isfinite(temp) or temp <= -273.15:
            raise ValueError(f"Assay temperature_c out of physical bounds: {temp!r}.")
        temp = float(temp)
    if ph is not None:
        if type(ph) not in (int, float) or not math.isfinite(ph) or not (0.0 <= ph <= 14.0):
            raise ValueError(f"Assay ph out of physical bounds: {ph!r}.")
        ph = float(ph)
    if dur is not None:
        if type(dur) not in (int, float) or not math.isfinite(dur) or dur <= 0:
            raise ValueError(f"Assay duration_minutes must be positive finite or null/omitted, got {dur!r}.")
        dur = float(dur)
    out: dict[str, Any] = {
        "schema": "gx.enzyme_assay/2",
        "parent_id": str(assay.get("parent_id") or "").strip(),
        "substrate_id": str(assay.get("substrate_id") or assay.get("substrate_inchikey") or assay.get("substrate_name") or "custom_substrate").strip(),
        "substrate_name": str(assay.get("substrate_name") or assay.get("substrate_id") or "custom_substrate").strip(),
        "substrate_smiles": smiles,
        "substrate_inchikey": str(assay.get("substrate_inchikey") or assay.get("inchikey") or "").strip() or None,
        "reaction_smiles": str(assay.get("reaction_smiles") or "").strip() or None,
        "reaction_direction": str(assay.get("reaction_direction") or "forward").strip(),
        "kcat_reactant_smiles": str(assay.get("kcat_reactant_smiles") or "").strip() or None,
        "temperature_c": temp,
        "ph": ph,
        "duration_minutes": dur,
        "target_stage": str(assay.get("target_stage") or "").strip() or None,
    }
    for mk in _PRESERVED_ASSAY_META_KEYS:
        if mk in assay and assay[mk] is not None:
            out[mk] = assay[mk]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-spec", required=True, type=Path)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--mutations-spec", required=True, type=Path)
    parser.add_argument("--assay", required=True, type=Path)
    parser.add_argument("--catalytic-motif", default=None, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    hroot = _find_harness_root()
    sys.path.insert(0, str(hroot / "plugins/installed/org.gx.enzyme-panel/1.0.0"))
    sys.path.insert(0, str(hroot / "gx_libs/_packs/gx_bio_structure"))

    from enzyme_panel_lib import (
        build_normalized_backbone_pdb,
        detect_epistasis_groups,
        normalize_variants,
        parse_fasta_text,
        parse_structure_coords,
        resolve_construct_crosswalk,
        sha256_bytes,
        sha256_sequence,
        validate_sequence,
    )

    parent_raw = args.parent_spec.read_bytes()
    try:
        parent_spec = json.loads(parent_raw)
        if not isinstance(parent_spec, dict):
            raise ValueError("parent_spec JSON must be an object.")
    except json.JSONDecodeError:
        header, seq = parse_fasta_text(parent_raw.decode("utf-8"))
        parent_spec = {"parent_id": header, "sequence": seq}

    if parent_spec.get("fasta") and not parent_spec.get("sequence"):
        header, seq = parse_fasta_text(str(parent_spec["fasta"]))
        parent_id = str(parent_spec.get("parent_id") or header).strip()
        parent_seq = seq
    else:
        parent_id = str(parent_spec.get("parent_id") or parent_spec.get("accession") or "custom_enzyme").strip()
        parent_seq = validate_sequence(parent_spec.get("sequence", ""), "parent_spec.sequence")

    parent_seq_sha = sha256_sequence(parent_seq)
    if parent_spec.get("sequence_sha256") and parent_spec["sequence_sha256"] != parent_seq_sha:
        raise ValueError(f"Declared parent_spec.sequence_sha256 disagrees with computed SHA-256 ({parent_seq_sha}).")

    structure_bytes = args.structure.read_bytes()
    structure_sha = sha256_bytes(structure_bytes)
    if parent_spec.get("structure_sha256") and parent_spec["structure_sha256"] != structure_sha:
        raise ValueError(f"Declared parent_spec.structure_sha256 disagrees with supplied structure SHA-256 ({structure_sha}).")

    parsed_struct = parse_structure_coords(structure_bytes, filename=args.structure.name)
    explicit_chain = str(parent_spec.get("chain") or "").strip() or None

    # Use unified Gemmi construct_crosswalk when no explicit crosswalk is provided (handles multi-chain & offsets seamlessly!)
    gemmi_xw: dict[str, Any] | None = None
    if parent_spec.get("construct_crosswalk") is None:
        try:
            import construct_crosswalk as cw_mod
            gemmi_xw = cw_mod.build_construct_crosswalk(parent_seq, args.structure, chain_id=explicit_chain)
        except Exception:
            gemmi_xw = None

    chain_id = explicit_chain or (str(gemmi_xw["chain_id"]) if gemmi_xw else "A")
    if chain_id not in parsed_struct["chains"]:
        avail = sorted(parsed_struct["chains"])
        raise ValueError(f"Requested chain {chain_id!r} not found in structure (available chains: {avail}).")
    chain_residues = parsed_struct["chains"][chain_id]

    if gemmi_xw is not None and parent_spec.get("construct_crosswalk") is None:
        # Map parent 1-based position -> enzyme_panel_lib parent_to_model dict via auth_seq_id/ins_code
        idx_by_auth = {f"{r['auth_seq_id']}{(r.get('ins_code') or '').strip()}": (idx, r) for idx, r in enumerate(chain_residues)}
        p2m: dict[int, dict[str, Any]] = {}
        for qp, rec in gemmi_xw["query_to_struct"].items():
            key_a = f"{rec['auth_seq_id']}{rec.get('ins_code') or ''}"
            if key_a in idx_by_auth:
                midx, r = idx_by_auth[key_a]
                p2m[int(qp)] = {"auth_seq_id": int(r["auth_seq_id"]), "model_index": midx, "aa": r["aa"]}
        cw_info = {
            "mode": f"gemmi:{gemmi_xw['alignment_mode']}",
            "crosswalk_spec": gemmi_xw["enzyme_panel_crosswalk"],
            "parent_to_model": p2m,
            "n_mapped_residues": len(p2m),
            "multi_chain_match": gemmi_xw["multi_chain_match"],
            "candidate_chains": gemmi_xw["candidate_chains"],
            "selection_reason": gemmi_xw["selection_reason"],
        }
    else:
        cw_info = resolve_construct_crosswalk(parent_seq, chain_residues, parent_spec.get("construct_crosswalk"))

    muts_doc = json.loads(args.mutations_spec.read_bytes())
    if isinstance(muts_doc, dict):
        raw_variants = muts_doc.get("variants")
        allow_cat_ctrl = bool(muts_doc.get("allow_catalytic_control", False))
        if muts_doc.get("parent_id") and muts_doc["parent_id"] != parent_id:
            raise ValueError(f"mutations_spec.parent_id ({muts_doc['parent_id']!r}) disagrees with parent_spec.parent_id ({parent_id!r}).")
    elif isinstance(muts_doc, list):
        raw_variants = muts_doc
        allow_cat_ctrl = False
    else:
        raise ValueError("mutations_spec must be a JSON object with 'variants' or a JSON array.")

    # Allow callers to include an explicit WT entry cleanly without crashing normalize_variants (WT is implicit in panel)
    if isinstance(raw_variants, list):
        raw_variants = [
            row for row in raw_variants
            if not (isinstance(row, dict) and str(row.get("id") or "").strip().upper() == "WT" and not (row.get("mutations") or []))
        ]

    motif_doc, motif_sha = _load_optional_motif(args.catalytic_motif)
    protected = _extract_protected_positions(parent_spec, motif_doc)
    variants = normalize_variants(
        raw_variants,
        parent_seq,
        default_chain=chain_id,
        parent_to_model=cw_info["parent_to_model"],
        protected_positions=protected,
        allow_catalytic_control=allow_cat_ctrl,
    )
    epistasis_groups = detect_epistasis_groups(variants, chain_residues=chain_residues)

    assay_raw = json.loads(args.assay.read_bytes())
    assay_norm = _normalize_assay_flexible(assay_raw)
    if assay_norm["parent_id"] and assay_norm["parent_id"] != parent_id:
        raise ValueError(f"assay.parent_id ({assay_norm['parent_id']!r}) disagrees with parent_spec.parent_id ({parent_id!r}).")
    assay_norm["parent_id"] = parent_id
    assay_norm["parent_sequence_sha256"] = parent_seq_sha

    backbone_pdb = build_normalized_backbone_pdb(chain_residues, include_all_atoms=False, target_chain="A")
    holo_pdb = build_normalized_backbone_pdb(chain_residues, include_all_atoms=True, hetatms=parsed_struct["hetatms"], target_chain="A")

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "parent-backbone.pdb").write_bytes(backbone_pdb)
    (args.out / "parent-holo.pdb").write_bytes(holo_pdb)

    chemistry_fields = (
        "substrate_id", "substrate_name", "substrate_smiles", "substrate_inchikey",
        "reaction_smiles", "reaction_direction", "kcat_reactant_smiles",
    )
    documents = {
        "assay.json": assay_norm,
        "substrate.json": {key: assay_norm[key] for key in chemistry_fields},
        "temperature.json": {"temperature_c": assay_norm["temperature_c"]},
    }
    for name, document in documents.items():
        (args.out / name).write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    cw_meta: dict[str, Any] = {
        "mode": cw_info["mode"],
        "spec": cw_info["crosswalk_spec"],
        "n_mapped_residues": cw_info["n_mapped_residues"],
        "n_resolved_chain_residues": len(chain_residues),
    }
    if "multi_chain_match" in cw_info:
        cw_meta["multi_chain_match"] = cw_info["multi_chain_match"]
        cw_meta["selection_reason"] = cw_info["selection_reason"]
        cw_meta["candidate_chains"] = cw_info["candidate_chains"]

    panel_out = {
        "schema": "gx.enzyme_variant_panel/2",
        "parent_id": parent_id,
        "chain": chain_id,
        "parent_sequence": parent_seq,
        "parent_sequence_sha256": parent_seq_sha,
        "sequence_sha256": parent_seq_sha,
        "structure_sha256": structure_sha,
        "structure_format": parsed_struct["format"],
        "normalized_backbone_sha256": sha256_bytes(backbone_pdb),
        "normalized_holo_sha256": sha256_bytes(holo_pdb),
        "n_hetatm_atoms": len(parsed_struct["hetatms"]),
        "hetatm_resnames": sorted({h["resname"] for h in parsed_struct["hetatms"]}),
        "metal_ions": sorted({h["resname"] for h in parsed_struct["hetatms"] if h["is_metal"]}),
        "construct_crosswalk": cw_meta,
        "protected_catalytic_positions": sorted(protected),
        "catalytic_motif_id": motif_doc.get("motif_id") if motif_doc else None,
        "catalytic_motif_sha256": motif_sha,
        "n_variants": len(variants),
        "n_single_variants": sum(1 for v in variants if v["n_mutations"] == 1),
        "n_multi_variants": sum(1 for v in variants if v["n_mutations"] >= 2),
        "n_epistasis_quads": sum(1 for g in epistasis_groups if g.get("complete_quad")),
        "epistasis_groups": epistasis_groups,
        "variants": [{k: v for k, v in row.items() if k != "sequence"} for row in variants],
    }
    (args.out / "panel.json").write_text(json.dumps(panel_out, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
