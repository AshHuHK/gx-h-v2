#!/usr/bin/env python3
"""Unified Gemmi + gx_bio_entity target structure preparation (`macrocycle-target-prep@7`).

Zero hand-rolled mmCIF/PDB parsers: parses any protein/peptide coordinate file via Gemmi 0.7.5 +
gx_bio_entity, preserves PDB insertion codes (e.g. 52 vs 52A) end-to-end, validates hotspots and
forbidden residues fail-closed, computes vectorized surface exposure for auto-hotspots, and emits
prepared-target.cif, gx.target_spec/2, gx.evaluation_criteria/2, and residue-crosswalk.json.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import gemmi
import numpy as np
import gx_bio_entity as gbe

CAPABILITY = "macrocycle-target-prep@7"
CRITERIA_VERSION = "1.3.0"
AMIDE_BOND_RANGE = [1.28, 1.38]
DISULFIDE_BOND_RANGE = [1.93, 2.13]
L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
_SEL_RE = re.compile(r"^(?:([A-Za-z0-9]+):)?(-?\d+)([A-Za-z]?)$")


class PrepError(Exception):
    """Fail-closed validation error naming the exact problem."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_auth_token(auth_seq_id: int, ins_code: str) -> int | str:
    ins = str(ins_code or "").strip()
    return f"{int(auth_seq_id)}{ins}" if ins else int(auth_seq_id)


def _read_gemmi_clean(path: Path) -> tuple[gemmi.Structure, str]:
    raw = path.read_bytes()
    low = path.name.lower()
    if low.endswith(".gz"):
        text = gzip.decompress(raw).decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    is_cif = low.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    if is_cif:
        doc = gemmi.cif.read_string(text)
        st = gemmi.make_structure_from_block(doc.sole_block())
        fmt = "mmcif_gz" if low.endswith(".gz") else "mmcif"
    else:
        st = gemmi.read_pdb_string(text)
        fmt = "pdb_gz" if low.endswith(".gz") else "pdb"
    if len(st) == 0:
        raise PrepError(f"{path.name}: structure contains no coordinate models")
    st.setup_entities()
    st.assign_subchains(force=False)
    return st, fmt


def _extract_polymer_chains(
    st: gemmi.Structure,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Extract model-1 polymer residues and stripped non-polymer inventory directly from Gemmi."""
    model = st[0]
    chains: dict[str, list[dict[str, Any]]] = {}
    stripped: list[dict[str, Any]] = []

    for ch in model:
        cid = ch.name.strip() or "A"
        rlist: list[dict[str, Any]] = []
        for res in ch:
            if res.is_water():
                stripped.append({"chain": cid, "comp_id": res.name, "auth_seq_id": int(res.seqid.num), "category": "water"})
                continue
            info = gemmi.find_tabulated_residue(res.name)
            atom_names = {a.name.strip().upper() for a in res if not a.is_hydrogen()}
            is_backbone_aa = {"N", "CA", "C"}.issubset(atom_names)
            is_poly = info.is_amino_acid() or is_backbone_aa
            if not is_poly:
                cat = "ion" if len(atom_names) <= 1 else "ligand"
                stripped.append({"chain": cid, "comp_id": res.name, "auth_seq_id": int(res.seqid.num), "category": cat})
                continue

            heavy_coords: list[tuple[float, float, float]] = []
            ca_xyz: tuple[float, float, float] | None = None
            for atom in res:
                if atom.is_hydrogen():
                    continue
                if atom.altloc not in ("\x00", "", " ", "A", "1"):
                    continue
                p = atom.pos
                if not (math.isfinite(p.x) and math.isfinite(p.y) and math.isfinite(p.z)):
                    continue
                xyz = (float(p.x), float(p.y), float(p.z))
                heavy_coords.append(xyz)
                if atom.name.strip().upper() == "CA" and ca_xyz is None:
                    ca_xyz = xyz
            if not heavy_coords:
                continue

            comp = res.name.strip().upper()
            if info.is_amino_acid() and info.one_letter_code and info.one_letter_code != " ":
                aa1 = info.one_letter_code.upper()
            else:
                aa1 = L_AA3.get(comp, "X")
            rk = info.kind
            if comp == "GLY":
                chir = "achiral"
            elif rk == gemmi.ResidueKind.AAD:
                chir = "D"
            elif rk == gemmi.ResidueKind.AA and comp in L_AA3:
                chir = "L"
            else:
                chir = "modified"

            ins = str(res.seqid.icode).strip() if res.seqid.icode not in (" ", "\x00", "") else ""
            seq_idx = len(rlist) + 1
            rlist.append({
                "chain": cid,
                "label_asym_id": (res.subchain or cid).strip() or cid,
                "auth_seq_id": int(res.seqid.num),
                "label_seq_id": int(res.label_seq) if res.label_seq is not None else seq_idx,
                "ins_code": ins,
                "seq_idx": seq_idx,
                "comp_id": comp,
                "aa1": aa1,
                "chirality": chir,
                "ca_xyz": ca_xyz or tuple(np.mean(np.asarray(heavy_coords, dtype=np.float64), axis=0).tolist()),
                "heavy_xyz": np.asarray(heavy_coords, dtype=np.float64),
                "_gemmi_res": res,
            })
        if rlist:
            chains[cid] = rlist
    return chains, stripped


def _align_uniprot(obs_seq: str, ref_seq: str) -> dict[str, Any] | None:
    clean_ref = re.sub(r"[^A-Za-z]", "", ref_seq or "").upper()
    if not clean_ref or not obs_seq:
        return None
    pos = clean_ref.find(obs_seq)
    if pos >= 0:
        return {"matched": True, "offset": pos, "mode": "exact_substring", "identity": 1.0}
    # Best ungapped sliding match for short mismatches/point mutations
    n_obs, n_ref = len(obs_seq), len(clean_ref)
    if n_obs > n_ref:
        return {"matched": False, "offset": 0, "mode": "longer_than_ref", "identity": 0.0}
    best_id, best_off = -1.0, 0
    for off in range(n_ref - n_obs + 1):
        hits = sum(1 for a, b in zip(obs_seq, clean_ref[off : off + n_obs]) if a == b)
        ident = hits / n_obs
        if ident > best_id:
            best_id, best_off = ident, off
    return {
        "matched": best_id >= 0.8,
        "offset": best_off if best_id >= 0.8 else 0,
        "mode": "ungapped_slide" if best_id >= 0.8 else "unmatched",
        "identity": round(best_id, 4),
    }


def _parse_selectors(raw: str, default_chain: str) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for tok in re.split(r"[,;\s]+", (raw or "").strip()):
        if not tok:
            continue
        m = _SEL_RE.match(tok)
        if not m:
            # Also accept chain letter directly prefixed like A45 or A45B
            m2 = re.match(r"^([A-Za-z]+)(-?\d+)([A-Za-z]?)$", tok)
            if not m2:
                raise PrepError(f"Unparseable residue selector {tok!r}; expected e.g. 'A:45', 'A45', 'A:52A', or '45'")
            out.append((m2.group(1), int(m2.group(2)), m2.group(3) or ""))
        else:
            out.append((m.group(1) or default_chain, int(m.group(2)), m.group(3) or ""))
    return out


def _resolve_selector(
    sel: tuple[str, int, str],
    selected_chains: dict[str, list[dict[str, Any]]],
    scheme: str,
    label: str,
) -> dict[str, Any]:
    ch, num, ins = sel
    rlist = selected_chains.get(ch)
    if rlist is None:
        raise PrepError(f"Requested {label} chain {ch!r} is not in selected target chains {sorted(selected_chains)}")
    if scheme == "label":
        hits = [r for r in rlist if r["label_seq_id"] == num]
    elif scheme == "uniprot":
        hits = [r for r in rlist if r.get("uniprot_pos") == num]
    else:
        hits = [r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == ins]
    if not hits:
        raise PrepError(f"Requested {label} {ch}:{num}{ins} (scheme={scheme}) not found in chain {ch}")
    return hits[0]


def _auto_select_surface_hotspots(
    selected_chains: dict[str, list[dict[str, Any]]],
    forbidden_res: list[dict[str, Any]],
    *,
    min_forbidden_dist: float = 8.0,
    patch_size: int = 6,
    all_input_chains: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Vectorized NumPy surface-exposure patch selection avoiding forbidden residues & subunit interfaces."""
    all_res = [r for ch in sorted(selected_chains) for r in selected_chains[ch]]
    if not all_res:
        return []
    context = all_input_chains if all_input_chains is not None else selected_chains
    ctx_res = [r for ch in sorted(context) for r in context[ch]]
    ca_arr = np.asarray([r["ca_xyz"] for r in all_res], dtype=np.float64)
    ctx_ca = np.asarray([r["ca_xyz"] for r in ctx_res], dtype=np.float64)
    d_mat = np.linalg.norm(ca_arr[:, None, :] - ctx_ca[None, :, :], axis=-1)
    cn10 = np.sum((d_mat > 1e-6) & (d_mat <= 10.0), axis=1).astype(int)

    forb_keys = {(r["chain"], r["auth_seq_id"], r["ins_code"]) for r in forbidden_res}
    forb_heavy = np.vstack([r["heavy_xyz"] for r in forbidden_res]) if forbidden_res else None
    other_heavy_by_chain = {
        ch: np.vstack([r["heavy_xyz"] for c, rl in context.items() if c != ch for r in rl])
        if len(context) > 1
        else None
        for ch in selected_chains
    }

    scored: list[tuple[int, float, int, bool, bool, bool]] = []
    for i, r in enumerate(all_res):
        rkey = (r["chain"], r["auth_seq_id"], r["ins_code"])
        if rkey in forb_keys:
            continue
        if forb_heavy is not None:
            min_f = float(np.min(np.linalg.norm(r["heavy_xyz"][:, None, :] - forb_heavy[None, :, :], axis=-1)))
            far_forb = min_f >= min_forbidden_dist
        else:
            min_f, far_forb = 999.0, True
        other_h = other_heavy_by_chain.get(r["chain"])
        if other_h is not None and len(other_h) > 0:
            min_if = float(np.min(np.linalg.norm(r["heavy_xyz"][:, None, :] - other_h[None, :, :], axis=-1)))
            not_iface = min_if >= 5.0
        else:
            not_iface = True
        clen = len(selected_chains[r["chain"]])
        not_term = not (clen > 12 and (r["seq_idx"] <= 2 or r["seq_idx"] > clen - 2))
        scored.append((int(cn10[i]), -min_f, i, far_forb, not_iface, not_term))

    eligible: list[tuple[int, float, int]] = []
    for pred in (
        lambda c: c[3] and c[4] and c[5],
        lambda c: c[3] and c[4],
        lambda c: c[3] and c[5],
        lambda c: c[3],
        lambda c: c[4],
        lambda c: True,
    ):
        eligible = [(c[0], c[1], c[2]) for c in scored if pred(c)]
        if eligible:
            break
    if not eligible:
        return []
    eligible.sort()
    anchor = eligible[0][2]
    elig_idxs = [idx for _, _, idx in eligible]
    dists = np.linalg.norm(ca_arr - ca_arr[anchor], axis=-1)
    neighbors = sorted(
        (int(cn10[idx]), float(dists[idx]), idx)
        for idx in elig_idxs
        if idx != anchor and float(dists[idx]) <= 12.0
    )
    chosen = [anchor] + [idx for _, _, idx in neighbors[: max(0, patch_size - 1)]]
    if len(chosen) < min(patch_size, len(elig_idxs)):
        rest = sorted((float(dists[idx]), int(cn10[idx]), idx) for idx in elig_idxs if idx not in chosen)
        for _, _, idx in rest:
            if len(chosen) >= patch_size:
                break
            chosen.append(idx)
    res_list = [all_res[idx] for idx in chosen]
    res_list.sort(key=lambda r: (r["chain"], r["seq_idx"]))
    return res_list


def _write_prepared_mmcif(
    out_path: Path,
    target_id: str,
    src_st: gemmi.Structure,
    selected_chains: dict[str, list[dict[str, Any]]],
) -> None:
    """Write clean Gemmi mmCIF preserving selected polymer chains, auth_seq_id, insertion codes, and connections."""
    out_st = gemmi.Structure()
    out_st.name = re.sub(r"[^A-Za-z0-9_.-]", "_", target_id) or "target"
    out_st.cell = src_st.cell
    out_st.spacegroup_hm = src_st.spacegroup_hm
    model = gemmi.Model("1")
    kept_chain_set = set(selected_chains)

    for cid in sorted(selected_chains):
        new_ch = gemmi.Chain(cid)
        for r in selected_chains[cid]:
            res_copy = r["_gemmi_res"].clone()
            res_copy.subchain = cid
            res_copy.label_seq = r["seq_idx"]
            new_ch.add_residue(res_copy)
        model.add_chain(new_ch)
    out_st.add_model(model)
    out_st.remove_hydrogens()
    out_st.remove_alternative_conformations()

    for conn in src_st.connections:
        if conn.partner1.chain_name in kept_chain_set and conn.partner2.chain_name in kept_chain_set:
            out_st.connections.append(conn)

    out_st.entities.clear()
    for eidx, cid in enumerate(sorted(selected_chains), start=1):
        ent = gemmi.Entity(str(eidx))
        ent.entity_type = gemmi.EntityType.Polymer
        ent.polymer_type = gemmi.PolymerType.PeptideL
        ent.subchains = [cid]
        ent.full_sequence = [r["_gemmi_res"].name for r in selected_chains[cid]]
        out_st.entities.append(ent)
    doc = out_st.make_mmcif_document()
    out_path.write_text(doc.as_string(), encoding="utf-8")


def _make_residue_ref(r: dict[str, Any]) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "chain": r["chain"],
        "number": int(r["auth_seq_id"]),
        "scheme": "author",
    }
    if r["ins_code"]:
        ref["insertion_code"] = str(r["ins_code"])
    comp = str(r.get("comp_id") or "")
    if re.fullmatch(r"[A-Z]{1,3}", comp):
        ref["expected_residue"] = comp
    return ref


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-id", required=True)
    ap.add_argument("--target-chains", default="A")
    ap.add_argument("--hotspots", default="")
    ap.add_argument("--forbidden-residues", default="")
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=4.0)
    ap.add_argument("--chemistry", default="head_to_tail_amide")
    ap.add_argument("--length-min", type=int, default=8)
    ap.add_argument("--length-max", type=int, default=14)
    ap.add_argument("--excluded-amino-acids", default="C")
    ap.add_argument("--target-sequence", default="")
    ap.add_argument("--numbering-scheme", default="author")
    ap.add_argument("--hotspot-origin", default="")
    ap.add_argument("--require-site-contact", default="auto")
    ap.add_argument("--min-hotspot-hits", type=int, default=1)
    ap.add_argument("--min-hotspot-coverage", type=float, default=0.0)
    ap.add_argument("--require-pose-preservation", default="false")
    ap.add_argument("--max-pose-rmsd-angstrom", type=float, default=5.0)
    ap.add_argument("--divergence-adjudication-policy", default="unanimous_pass")
    ap.add_argument("--goal-version", type=int, default=1)
    ap.add_argument("--branch-revision", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    st, _fmt = _read_gemmi_clean(args.structure)
    chains, stripped_hetatms = _extract_polymer_chains(st)
    if not chains:
        raise PrepError(f"{args.structure.name}: zero polymer chains detected")

    req_chains = [c.strip() for c in re.split(r"[,;\s]+", args.target_chains.strip()) if c.strip()]
    if not req_chains:
        req_chains = [sorted(chains)[0]]
    missing = [c for c in req_chains if c not in chains]
    if missing:
        raise PrepError(f"Requested target_chains {missing} absent from structure chains {sorted(chains)}")
    selected_chains = {c: chains[c] for c in req_chains}
    default_chain = req_chains[0]

    # Parse selectors (auto-include explicitly referenced context chains if present in structure)
    forb_sels = _parse_selectors(args.forbidden_residues, default_chain)
    hot_sels = _parse_selectors(args.hotspots, default_chain)
    auto_included: list[str] = []
    for ch, _n, _ic in [*forb_sels, *hot_sels]:
        if ch not in selected_chains and ch in chains:
            selected_chains[ch] = chains[ch]
            auto_included.append(ch)

    # Numbering crosswalk + optional UniProt alignment
    numbering_entries: list[dict[str, Any]] = []
    crosswalk_chains: dict[str, Any] = {}
    offset_gap_count = 0
    for ch, rlist in selected_chains.items():
        seq_str = "".join(r["aa1"] for r in rlist)
        up_info = _align_uniprot(seq_str, args.target_sequence) if (args.target_sequence.strip() and ch == default_chain) else None
        if up_info and up_info["matched"]:
            for r in rlist:
                r["uniprot_pos"] = r["seq_idx"] + int(up_info["offset"])
        has_icode = any(bool(r["ins_code"]) for r in rlist)
        diffs = {r["auth_seq_id"] - r["seq_idx"] for r in rlist}
        for i in range(1, len(rlist)):
            if rlist[i]["auth_seq_id"] - rlist[i - 1]["auth_seq_id"] > 1:
                offset_gap_count += 1
        num_entry: dict[str, Any] = {
            "chain": ch,
            "from_scheme": "label",
            "to_scheme": "author",
            "valid_over": [{"start": 1, "end": len(rlist)}],
        }
        if has_icode or len(diffs) > 1:
            num_entry["explicit_map"] = [
                {"from": int(r["seq_idx"]), "to": int(r["auth_seq_id"])}
                for r in rlist
            ]
        else:
            num_entry["offset"] = int(next(iter(diffs), 0))
        numbering_entries.append(num_entry)
        crosswalk_chains[ch] = {
            "length": len(rlist),
            "sequence": seq_str,
            "has_insertion_codes": has_icode,
            "d_amino_acid_count": sum(1 for r in rlist if r["chirality"] == "D"),
            "modified_residue_count": sum(1 for r in rlist if r["chirality"] == "modified"),
            "uniprot_alignment": up_info,
            "residues": [
                {
                    "seq_idx": r["seq_idx"],
                    "label_seq_id": r["label_seq_id"],
                    "auth_seq_id": r["auth_seq_id"],
                    "ins_code": r["ins_code"],
                    "comp_id": r["comp_id"],
                    "aa1": r["aa1"],
                    "chirality": r["chirality"],
                    **({"uniprot_pos": r["uniprot_pos"]} if r.get("uniprot_pos") is not None else {}),
                }
                for r in rlist
            ],
        }

    # Resolve forbidden residues fail-closed
    seen_forb: set[tuple[str, int, str]] = set()
    forbidden_unique: list[dict[str, Any]] = []
    for sel in forb_sels:
        r = _resolve_selector(sel, selected_chains, args.numbering_scheme, "forbidden")
        k = (r["chain"], r["auth_seq_id"], r["ins_code"])
        if k not in seen_forb:
            seen_forb.add(k)
            forbidden_unique.append(r)

    has_explicit_hotspots = bool(hot_sels)
    raw_origin = args.hotspot_origin.strip()
    hotspot_origin = raw_origin or ("researcher_explicit" if has_explicit_hotspots else "auto_surface_heuristic")
    if not has_explicit_hotspots and hotspot_origin in ("pi_specified", "researcher_explicit"):
        raise PrepError(f"hotspot_origin={hotspot_origin!r} requires non-empty hotspots")
    if has_explicit_hotspots and hotspot_origin == "auto_surface_heuristic":
        raise PrepError("hotspot_origin='auto_surface_heuristic' conflicts with explicit hotspots")
    req_site_raw = args.require_site_contact.strip().lower()
    if req_site_raw == "true" and (hotspot_origin == "auto_surface_heuristic" or not has_explicit_hotspots):
        raise PrepError("require_site_contact='true' requires explicit hotspots with pi_specified or researcher_explicit origin")

    if has_explicit_hotspots:
        hotspot_mode = "explicit_validated"
        seen_hot: set[tuple[str, int, str]] = set()
        hotspot_unique: list[dict[str, Any]] = []
        for sel in hot_sels:
            r = _resolve_selector(sel, selected_chains, args.numbering_scheme, "hotspot")
            k = (r["chain"], r["auth_seq_id"], r["ins_code"])
            if k in seen_forb:
                raise PrepError(f"Hotspot {r['chain']}:{r['auth_seq_id']}{r['ins_code']} overlaps forbidden residue")
            if k not in seen_hot:
                seen_hot.add(k)
                hotspot_unique.append(r)
    else:
        hotspot_mode = "auto_surface_non_forbidden"
        hotspot_unique = _auto_select_surface_hotspots(
            selected_chains, forbidden_unique, min_forbidden_dist=8.0, patch_size=6, all_input_chains=chains,
        )

    site_contact_required = (
        bool(hotspot_origin in ("pi_specified", "researcher_explicit") and len(hotspot_unique) > 0)
        if req_site_raw == "auto"
        else (req_site_raw == "true")
    )
    pose_preservation_required = args.require_pose_preservation.strip().lower() == "true"
    if site_contact_required and pose_preservation_required:
        applicable_scope = "complex_site_and_pose"
    elif site_contact_required:
        applicable_scope = "complex_site_targeted"
    elif pose_preservation_required:
        applicable_scope = "complex_pose_targeted"
    else:
        applicable_scope = "complex_geometry_only"

    bond_range = None if args.chemistry == "linear" else (
        list(DISULFIDE_BOND_RANGE) if args.chemistry == "disulfide" else list(AMIDE_BOND_RANGE)
    )
    criteria_dimensions = {
        "geometry": {
            "required": True,
            "closure_required": args.chemistry != "linear",
            "chemistry": args.chemistry,
            "bond_range_angstrom": bond_range,
            "min_clash_angstrom": 2.0,
            "forbidden_clearance_angstrom": float(args.forbidden_clearance_angstrom),
        },
        "site_contact": {
            "required": bool(site_contact_required),
            "hotspot_origin": hotspot_origin,
            "contact_cutoff_angstrom": 4.0,
            "min_hotspot_hits": int(args.min_hotspot_hits),
            "min_hotspot_coverage": float(args.min_hotspot_coverage),
        },
        "pose_preservation": {
            "required": bool(pose_preservation_required),
            "max_pose_rmsd_angstrom": float(args.max_pose_rmsd_angstrom),
        },
    }
    embedded_criteria = {
        "criteria_version": CRITERIA_VERSION,
        "frozen_at_goal_version": int(args.goal_version),
        "frozen_at_branch_revision": args.branch_revision,
        "applicable_scope": applicable_scope,
        "dimensions": criteria_dimensions,
        "confidence_gates": [],
    }

    prepared_cif = out / "prepared-target.cif"
    _write_prepared_mmcif(prepared_cif, args.target_id, st, selected_chains)
    prepared_sha = sha256_file(prepared_cif)
    # Cross-check prepared output with gx_bio_entity.parse_structure and capture exact Gemmi-assigned label_asym_id
    prep_bundle = gbe.parse_structure(prepared_cif)
    prep_label_by_auth = {p.auth_asym_id: p.label_asym_id for p in prep_bundle.polymers()}

    excl_letters = []
    for tok in re.split(r"[,;\s]+", args.excluded_amino_acids.strip().upper()):
        if not tok:
            continue
        if len(tok) == 3 and tok in L_AA3:
            excl_letters.append(L_AA3[tok])
        else:
            excl_letters.extend(c for c in tok if "A" <= c <= "Z")
    excluded_aa = "".join(sorted(set(excl_letters)))

    entities = []
    for ch, rlist in selected_chains.items():
        seq_str = "".join(r["aa1"] for r in rlist)
        ent: dict[str, Any] = {
            "chain": ch,
            "role": "target",
            "molecule": "peptide" if len(rlist) <= 30 else "protein",
            "sequence_scheme": "deposited_observed",
            "label_asym_id": prep_label_by_auth.get(ch, ch),
        }
        if seq_str and re.fullmatch(r"[A-Za-z]+", seq_str):
            ent["sequence"] = seq_str
        entities.append(ent)

    target_spec = {
        "schema": "gx.target_spec/2",
        "target_id": args.target_id,
        "entities": entities,
        "structure": {
            "artifact_ref": "prepared-target.cif",
            "format": "mmcif",
            "sha256": prepared_sha,
            "model": 1,
            "assembly": "supplied_subset" if len(selected_chains) < len(chains) else "deposited_asymmetric_unit",
        },
        "numbering": numbering_entries,
        "hotspot_origin": hotspot_origin,
        "hotspot_residues": [_make_residue_ref(r) for r in hotspot_unique],
        "forbidden_residues": [_make_residue_ref(r) for r in forbidden_unique],
        "forbidden_clearance_angstrom": float(args.forbidden_clearance_angstrom),
        "design_constraints": {
            "length_range": {"min": int(args.length_min), "max": int(args.length_max)},
            "chemistry": args.chemistry,
            "excluded_amino_acids": excluded_aa,
        },
        "evaluation_criteria": embedded_criteria,
        "screening": {
            "decision": "permitted",
            "owner": "target-prep-input",
            "basis": f"Prepared via {CAPABILITY} (gx_bio_entity {gbe.VERSION} + gemmi {gemmi.__version__}).",
        },
    }
    target_spec_path = out / "target-spec.json"
    target_spec_path.write_text(json.dumps(target_spec, indent=2) + "\n", encoding="utf-8")
    target_spec_sha = sha256_file(target_spec_path)

    eval_criteria_doc = {
        "schema": "gx.evaluation_criteria/2",
        "divergence_adjudication_policy": args.divergence_adjudication_policy,
        "target_id": args.target_id,
        "hotspot_origin": hotspot_origin,
        "criteria_version": CRITERIA_VERSION,
        "frozen_at_goal_version": int(args.goal_version),
        "frozen_at_branch_revision": args.branch_revision,
        "target_spec_sha256": target_spec_sha,
        "applicable_scope": applicable_scope,
        "dimensions": criteria_dimensions,
        "confidence_gates": [],
        "notes": "Pre-observation frozen evaluation criteria bound to target-spec.json by SHA-256.",
    }
    eval_criteria_path = out / "evaluation-criteria.json"
    eval_criteria_path.write_text(json.dumps(eval_criteria_doc, indent=2) + "\n", encoding="utf-8")
    eval_criteria_sha = sha256_file(eval_criteria_path)

    target_residue_count = sum(len(rlist) for rlist in selected_chains.values())
    crosswalk_doc = {
        "schema": "gx.macrocycle-residue-crosswalk/2",
        "capability": CAPABILITY,
        "target_id": args.target_id,
        "input_structure_name": args.structure.name,
        "input_structure_sha256": sha256_file(args.structure),
        "prepared_structure_sha256": prepared_sha,
        "target_spec_sha256": target_spec_sha,
        "evaluation_criteria_sha256": eval_criteria_sha,
        "model_used": 1,
        "all_polymer_chains_present": sorted(chains),
        "selected_target_chains": list(selected_chains.keys()),
        "auto_included_context_chains": auto_included,
        "target_residue_count": target_residue_count,
        "hotspot_count": len(hotspot_unique),
        "forbidden_count": len(forbidden_unique),
        "offset_gap_count": offset_gap_count,
        "hotspot_origin": hotspot_origin,
        "hotspot_selection_mode": hotspot_mode,
        "site_contact_required": site_contact_required,
        "pose_preservation_required": pose_preservation_required,
        "applicable_scope": applicable_scope,
        "hotspots_resolved": [
            {k: r[k] for k in ("chain", "auth_seq_id", "ins_code", "seq_idx", "comp_id", "aa1") if k in r}
            for r in hotspot_unique
        ],
        "forbidden_resolved": [
            {k: r[k] for k in ("chain", "auth_seq_id", "ins_code", "seq_idx", "comp_id", "aa1") if k in r}
            for r in forbidden_unique
        ],
        "stripped_hetatms_summary": {
            "total_stripped_residues": len(stripped_hetatms),
            "water_count": sum(1 for h in stripped_hetatms if h["category"] == "water"),
            "non_water_hetatm_count": sum(1 for h in stripped_hetatms if h["category"] != "water"),
            "non_water_hetatms": [h for h in stripped_hetatms if h["category"] != "water"][:100],
        },
        "chains": crosswalk_chains,
    }
    (out / "residue-crosswalk.json").write_text(json.dumps(crosswalk_doc, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "target_id": args.target_id,
        "target_residue_count": target_residue_count,
        "hotspot_count": len(hotspot_unique),
        "hotspot_origin": hotspot_origin,
        "applicable_scope": applicable_scope,
        "forbidden_count": len(forbidden_unique),
        "offset_gap_count": offset_gap_count,
        "target_spec_sha256": target_spec_sha,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PrepError as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
