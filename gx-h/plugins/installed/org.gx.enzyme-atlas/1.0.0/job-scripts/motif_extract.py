"""Extract a dual-use 3D catalytic motif (gx.catalytic_motif/1) from a structure and site annotations.

Dual-use output:
- Track A (natural enzyme engineering): supplies `protected_residues` to `enzyme-panel-build@1`
  so catalytic core residues are locked against accidental mutagenesis.
- Track B (de novo enzyme design): supplies 3D theozyme residue coordinates, chemical roles,
  `fixed_residues_tokens`, and NAC constraints to `AP.Novo@4` / `RFD4`, `ligandmpnn-enzyme-design@1`,
  and `eval-enzyme-holo@1`.

Honest L1 fail-closed boundary:
- If `source == "local_mcsa_db"` is requested without explicit catalytic residue annotations or an
  M-CSA record JSON payload, fails closed with an explicit L1_UNCONFIGURED_BLOCKED error rather than
  returning fabricated static entries.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _parse_site_annotations(spec: dict[str, Any]) -> list[dict[str, Any]]:
    if spec.get("source") == "local_mcsa_db" and not (
        spec.get("catalytic_residues") or spec.get("mcsa_residues") or spec.get("uniprot_features")
    ):
        raise ValueError(
            "L1_UNCONFIGURED_BLOCKED: local M-CSA / SIFTS database snapshot is not installed on this host. "
            "Supply explicit catalytic_residues, an M-CSA record JSON (mcsa_residues), or UniProt active-site "
            "features (uniprot_features) to extract real 3D coordinates from the supplied structure."
        )

    out: list[dict[str, Any]] = []
    default_chain = str(spec.get("chain") or "A")

    for r in spec.get("catalytic_residues") or ():
        pos = r.get("auth_seq_id", r.get("pos", r.get("position")))
        if type(pos) is not int:
            raise ValueError(f"catalytic_residues entry requires integer pos/auth_seq_id, got {r!r}.")
        out.append({
            "chain": str(r.get("chain") or default_chain),
            "auth_seq_id": pos,
            "parent_pos": int(r["parent_pos"]) if isinstance(r.get("parent_pos"), int) else pos,
            "expected_aa": str(r.get("aa") or r.get("wt") or "").upper() or None,
            "role": str(r.get("role") or "catalytic_residue"),
            "chemical_role": str(r.get("chemical_role") or r.get("role") or "catalytic"),
            "active_atom": str(r.get("active_atom") or "").upper() or None,
            "source_annotation": str(r.get("source_annotation") or spec.get("source") or "explicit_annotation"),
        })

    for r in spec.get("mcsa_residues") or ():
        chains_block = r.get("residue_chains") or [r]
        for rc in chains_block:
            pos = rc.get("resid", rc.get("auth_seq_id", rc.get("pos")))
            if pos is None:
                continue
            out.append({
                "chain": str(rc.get("chain_name") or rc.get("chain") or default_chain),
                "auth_seq_id": int(pos),
                "parent_pos": int(r.get("uniprot_pos") or pos),
                "expected_aa": str(rc.get("aa") or "").upper() or None,
                "role": str(r.get("function_location_abv") or "catalytic_residue"),
                "chemical_role": ", ".join(r.get("roles_summary") or []) or str(r.get("role") or "mcsa_catalytic"),
                "active_atom": str(r.get("active_atom") or "").upper() or None,
                "source_annotation": f"mcsa:{spec.get('mcsa_id', 'supplied_record')}",
            })

    for f in spec.get("uniprot_features") or ():
        ftype = str(f.get("type") or "").lower()
        if ftype not in ("active site", "act_site", "metal binding", "metal", "binding site", "binding"):
            continue
        loc = f.get("location") or {}
        pos = loc.get("start", {}).get("value") if isinstance(loc.get("start"), dict) else f.get("pos", f.get("position"))
        if pos is None:
            continue
        out.append({
            "chain": default_chain,
            "auth_seq_id": int(pos),
            "parent_pos": int(pos),
            "expected_aa": None,
            "role": ftype.replace(" ", "_"),
            "chemical_role": str(f.get("description") or ftype),
            "active_atom": None,
            "source_annotation": f"uniprot:{spec.get('uniprot_id', 'supplied_features')}",
        })

    if not out:
        raise ValueError(
            "No catalytic residues found in motif_spec. Supply catalytic_residues, mcsa_residues, or uniprot_features."
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--motif-spec", required=True, type=Path)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    from enzyme_panel_lib import parse_structure_coords, sha256_bytes

    struct_bytes = args.structure.read_bytes()
    struct_sha = sha256_bytes(struct_bytes)
    parsed = parse_structure_coords(struct_bytes, filename=args.structure.name)

    spec = json.loads(args.motif_spec.read_bytes())
    if not isinstance(spec, dict):
        raise ValueError("motif_spec must be a JSON object.")

    annotations = _parse_site_annotations(spec)
    offset = int((spec.get("construct_crosswalk") or {}).get("offset", 0))
    explicit_map = {
        int(k): int(v) for k, v in ((spec.get("construct_crosswalk") or {}).get("explicit_map") or {}).items()
    }

    extracted_residues: list[dict[str, Any]] = []
    fixed_tokens: list[str] = []
    protected_positions: list[int] = []

    for ann in annotations:
        ch = ann["chain"]
        if ch not in parsed["chains"]:
            raise ValueError(f"Chain {ch!r} not found in structure (available: {sorted(parsed['chains'])}).")
        by_auth = {int(r["auth_seq_id"]): r for r in parsed["chains"][ch] if not r["ins_code"]}
        target_auth = explicit_map.get(ann["auth_seq_id"], ann["auth_seq_id"] + offset)
        if target_auth not in by_auth:
            raise ValueError(
                f"Catalytic residue {ch}:{ann['auth_seq_id']} (mapped auth_seq_id={target_auth}) not found in structure."
            )
        rec = by_auth[target_auth]
        if ann["expected_aa"] and rec["aa"] != ann["expected_aa"]:
            raise ValueError(
                f"Catalytic residue identity mismatch at {ch}:{target_auth}: "
                f"expected {ann['expected_aa']!r}, structure has {rec['aa']!r} ({rec['resname']})."
            )
        active_atom = ann["active_atom"]
        if active_atom and active_atom not in rec["atoms"]:
            raise ValueError(
                f"Declared active_atom {active_atom!r} missing on {ch}:{target_auth} ({rec['resname']}); "
                f"available atoms: {sorted(rec['atoms'])}."
            )
        extracted_residues.append({
            "chain": ch,
            "auth_seq_id": target_auth,
            "parent_pos": ann["parent_pos"],
            "resname": rec["resname"],
            "aa": rec["aa"],
            "role": ann["role"],
            "chemical_role": ann["chemical_role"],
            "active_atom": active_atom,
            "source_annotation": ann["source_annotation"],
            "atoms": {k: [round(c, 4) for c in v] for k, v in sorted(rec["atoms"].items())},
        })
        tok = f"{ch}{target_auth}"
        if tok not in fixed_tokens:
            fixed_tokens.append(tok)
        if ann["parent_pos"] not in protected_positions:
            protected_positions.append(ann["parent_pos"])

    # Extract HETATM ligands/cofactors/metals from structure
    hetatms = parsed["hetatms"]
    substrate_filter = {str(x).upper() for x in (spec.get("substrate_resnames") or ())}
    metals = [h for h in hetatms if h["is_metal"]]
    non_metal_het = [h for h in hetatms if not h["is_metal"]]
    substrates = [h for h in non_metal_het if (not substrate_filter or h["resname"] in substrate_filter)]

    motif_out = {
        "schema": "gx.catalytic_motif/1",
        "motif_id": str(spec.get("motif_id") or f"motif_{struct_sha[:12]}"),
        "ec_number": spec.get("ec_number"),
        "rhea_id": spec.get("rhea_id"),
        "parent_id": spec.get("parent_id") or spec.get("uniprot_id"),
        "mcsa_id": spec.get("mcsa_id"),
        "source_structure_sha256": struct_sha,
        "source_structure_format": parsed["format"],
        "mcsa_local_db_status": "L1_UNCONFIGURED_BLOCKED",
        "n_catalytic_residues": len(extracted_residues),
        "catalytic_residues": extracted_residues,
        "protected_residues": [
            {"chain": r["chain"], "pos": r["parent_pos"], "auth_seq_id": r["auth_seq_id"], "wt": r["aa"], "role": r["role"]}
            for r in extracted_residues
        ],
        "protected_parent_positions": sorted(protected_positions),
        "fixed_residues_tokens": fixed_tokens,
        "required_metals": [str(m).upper() for m in (spec.get("required_metals") or sorted({m["resname"] for m in metals}))],
        "substrate_resnames": sorted({s["resname"] for s in substrates}),
        "ligand_and_metal_context": {
            "n_metal_atoms": len(metals),
            "metal_atoms": [
                {"chain": m["chain"], "auth_seq_id": m["auth_seq_id"], "resname": m["resname"], "atom_name": m["atom_name"], "element": m["element"], "xyz": [round(c, 4) for c in m["xyz"]]}
                for m in metals
            ],
            "n_substrate_or_cofactor_atoms": len(substrates),
            "substrate_resnames_observed": sorted({s["resname"] for s in substrates}),
        },
        "nac_constraints": spec.get("nac_constraints") or [],
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "catalytic-motif.json").write_text(
        json.dumps(motif_out, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
