"""Build a whitelist-free gx.enzyme_variant_panel/2 + normalized backbone & holo PDBs."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _extract_protected_positions(parent_spec: dict, motif_doc: dict | None = None) -> set[int]:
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


def _load_optional_motif(path: Path | None) -> tuple[dict | None, str | None]:
    if path is None or str(path) in ("", "NONE", "none", "null", "/dev/null") or not path.is_file():
        return None, None
    raw = path.read_bytes()
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(doc, dict) or doc.get("schema") != "gx.catalytic_motif/1":
        return None, None
    import hashlib
    return doc, hashlib.sha256(raw).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-spec", required=True, type=Path)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--mutations-spec", required=True, type=Path)
    parser.add_argument("--assay", required=True, type=Path)
    parser.add_argument("--catalytic-motif", default=None, type=Path)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    from enzyme_panel_lib import (
        build_normalized_backbone_pdb,
        detect_epistasis_groups,
        normalize_variants,
        parse_fasta_text,
        parse_structure_coords,
        resolve_construct_crosswalk,
        sha256_bytes,
        sha256_sequence,
        validate_generic_assay,
        validate_sequence,
    )

    parent_raw = args.parent_spec.read_bytes()
    try:
        parent_spec = json.loads(parent_raw)
        if not isinstance(parent_spec, dict):
            raise ValueError("parent_spec JSON must be an object.")
    except json.JSONDecodeError:
        header, seq = parse_fasta_text(parent_raw.decode("utf-8"))
        parent_spec = {"parent_id": header, "sequence": seq, "chain": "A"}

    if parent_spec.get("fasta") and not parent_spec.get("sequence"):
        header, seq = parse_fasta_text(str(parent_spec["fasta"]))
        parent_id = str(parent_spec.get("parent_id") or header).strip()
        parent_seq = seq
    else:
        parent_id = str(parent_spec.get("parent_id") or parent_spec.get("accession") or "custom_enzyme").strip()
        parent_seq = validate_sequence(parent_spec.get("sequence", ""), "parent_spec.sequence")

    parent_seq_sha = sha256_sequence(parent_seq)
    if parent_spec.get("sequence_sha256") and parent_spec["sequence_sha256"] != parent_seq_sha:
        raise ValueError(
            f"Declared parent_spec.sequence_sha256 ({parent_spec['sequence_sha256']}) disagrees with "
            f"computed parent sequence SHA-256 ({parent_seq_sha})."
        )

    chain_id = str(parent_spec.get("chain") or "A").strip()
    structure_bytes = args.structure.read_bytes()
    structure_sha = sha256_bytes(structure_bytes)
    if parent_spec.get("structure_sha256") and parent_spec["structure_sha256"] != structure_sha:
        raise ValueError(
            f"Declared parent_spec.structure_sha256 ({parent_spec['structure_sha256']}) disagrees with "
            f"supplied structure SHA-256 ({structure_sha})."
        )

    parsed_struct = parse_structure_coords(structure_bytes, filename=args.structure.name)
    if chain_id not in parsed_struct["chains"]:
        avail = sorted(parsed_struct["chains"])
        raise ValueError(f"Requested chain {chain_id!r} not found in structure (available chains: {avail}).")
    chain_residues = parsed_struct["chains"][chain_id]

    cw_info = resolve_construct_crosswalk(
        parent_seq,
        chain_residues,
        parent_spec.get("construct_crosswalk"),
    )

    muts_doc = json.loads(args.mutations_spec.read_bytes())
    if isinstance(muts_doc, dict):
        raw_variants = muts_doc.get("variants")
        allow_cat_ctrl = bool(muts_doc.get("allow_catalytic_control", False))
        if muts_doc.get("parent_id") and muts_doc["parent_id"] != parent_id:
            raise ValueError(
                f"mutations_spec.parent_id ({muts_doc['parent_id']!r}) disagrees with parent_spec.parent_id ({parent_id!r})."
            )
    elif isinstance(muts_doc, list):
        raw_variants = muts_doc
        allow_cat_ctrl = False
    else:
        raise ValueError("mutations_spec must be a JSON object with 'variants' or a JSON array.")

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
    assay_norm = validate_generic_assay(assay_raw)
    if assay_norm["parent_id"] and assay_norm["parent_id"] != parent_id:
        raise ValueError(
            f"assay.parent_id ({assay_norm['parent_id']!r}) disagrees with parent_spec.parent_id ({parent_id!r})."
        )
    if "target_endpoint" in assay_raw:
        assay_norm["target_endpoint"] = assay_raw["target_endpoint"]
    assay_norm["parent_id"] = parent_id
    assay_norm["parent_sequence_sha256"] = parent_seq_sha

    backbone_pdb = build_normalized_backbone_pdb(chain_residues, include_all_atoms=False, target_chain="A")
    holo_pdb = build_normalized_backbone_pdb(
        chain_residues,
        include_all_atoms=True,
        hetatms=parsed_struct["hetatms"],
        target_chain="A",
    )

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "parent-backbone.pdb").write_bytes(backbone_pdb)
    (args.out / "parent-holo.pdb").write_bytes(holo_pdb)

    chemistry_fields = ("substrate_id", "substrate_name", "substrate_smiles", "substrate_inchikey",
                        "reaction_smiles", "reaction_direction", "kcat_reactant_smiles")
    documents = {"assay.json": assay_norm,
                 "substrate.json": {key: assay_norm[key] for key in chemistry_fields},
                 "temperature.json": {"temperature_c": assay_norm["temperature_c"]}}
    for name, document in documents.items():
        (args.out / name).write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")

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
        "construct_crosswalk": {
            "mode": cw_info["mode"],
            "spec": cw_info["crosswalk_spec"],
            "n_mapped_residues": cw_info["n_mapped_residues"],
            "n_resolved_chain_residues": len(chain_residues),
        },
        "protected_catalytic_positions": sorted(protected),
        "catalytic_motif_id": motif_doc.get("motif_id") if motif_doc else None,
        "catalytic_motif_sha256": motif_sha,
        "n_variants": len(variants),
        "n_single_variants": sum(1 for v in variants if v["n_mutations"] == 1),
        "n_multi_variants": sum(1 for v in variants if v["n_mutations"] >= 2),
        "n_epistasis_quads": sum(1 for g in epistasis_groups if g.get("complete_quad")),
        "epistasis_groups": epistasis_groups,
        "variants": [
            {k: v for k, v in row.items() if k != "sequence"}
            for row in variants
        ],
    }
    (args.out / "panel.json").write_text(json.dumps(panel_out, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
