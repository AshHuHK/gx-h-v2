"""Canonical gx.target_spec/2 residue-numbering resolver & chain sequence extractor.

Single source of truth shared across antibody & protein design/evaluation plugins
(replaces duplicated per-plugin TargetSpecV2 parsers):
  - Strictly honors `scheme` (`author`, `label`, `uniprot`, `imgt`), `insertion_code`,
    `numbering` / `numbering_offsets` (forward/reverse `offset`, `explicit_map`, `valid_over`),
    and `expected_residue` (1-letter or 3-letter).
  - Refuses omitted `scheme` when coordinate `author` and `label` numbering disagree on the chain.
  - Never silently substitutes missing insertion codes, unknown schemes, or conflicting crosswalks.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

import gemmi

AA3_TO_1: dict[str, str] = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "UNK": "X",
}


def extract_structure_chain_sequences(structure_path: str | Path) -> dict[str, str]:
    """Return `{auth_chain_id: one_letter_protein_sequence}` from model 0 via Gemmi."""
    st = gemmi.read_structure(str(structure_path))
    out: dict[str, str] = {}
    if len(st) == 0:
        return out
    for ch in st[0]:
        seq = "".join(AA3_TO_1[r.name] for r in ch if r.het_flag == "A" and r.name in AA3_TO_1)
        if seq:
            out[ch.name] = seq
    return out


def _apply_crosswalk(
    offsets_raw: list[Any],
    chain: str,
    from_scheme: str,
    num: int,
    to_scheme: str,
) -> int | None:
    for entry in offsets_raw:
        if not isinstance(entry, Mapping) or str(entry.get("chain") or "") != chain:
            continue
        fs = str(entry.get("from_scheme") or "").strip().lower()
        ts = str(entry.get("to_scheme") or "").strip().lower()
        vo = entry.get("valid_over")
        if fs == from_scheme and ts == to_scheme:
            if isinstance(vo, list) and vo:
                if not any(isinstance(r, Mapping) and int(r["start"]) <= num <= int(r["end"]) for r in vo):
                    continue
            if isinstance(entry.get("explicit_map"), list):
                for pair in entry["explicit_map"]:
                    if isinstance(pair, Mapping) and int(pair["from"]) == num:
                        return int(pair["to"])
            elif entry.get("offset") is not None:
                return num + int(entry["offset"])
        elif fs == to_scheme and ts == from_scheme:
            if isinstance(entry.get("explicit_map"), list):
                for pair in entry["explicit_map"]:
                    if isinstance(pair, Mapping) and int(pair["to"]) == num:
                        cand = int(pair["from"])
                        if isinstance(vo, list) and vo:
                            if not any(isinstance(r, Mapping) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                                continue
                        return cand
            elif entry.get("offset") is not None:
                cand = num - int(entry["offset"])
                if isinstance(vo, list) and vo:
                    if not any(isinstance(r, Mapping) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                        continue
                return cand
    return None


def resolve_target_spec_v2(
    structure_path: str | Path,
    spec_doc: Mapping[str, Any] | None,
    *,
    epitope_residues_override: str = "",
    restrict_to_primary_target_chain: bool = False,
) -> dict[str, Any]:
    """Resolve `gx.target_spec/2` hotspot residues and entity chain roles against `structure_path`.

    Returns:
      {
        "target_id": str,
        "target_chains": list[str],
        "binder_chains": list[str],
        "chain_sequences": dict[str, str],
        "epitope_1based_indices": list[int],
        "epitope_by_chain": dict[str, list[int]],
        "resolved_hotspots": list[dict[str, Any]],
      }
    Raises `ValueError` on any residue-numbering contract violation.
    """
    src_struct = Path(structure_path).resolve()
    spec = spec_doc if isinstance(spec_doc, Mapping) else {}
    target_id = str(spec.get("target_id") or src_struct.stem)

    st = gemmi.read_structure(str(src_struct))
    chain_seqs: dict[str, str] = {}
    author_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
    label_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
    author_label_disagree_chains: set[str] = set()
    if len(st) > 0:
        for ch in st[0]:
            pos = 0
            letters: list[str] = []
            for res in ch:
                if res.het_flag == "A" and res.name in AA3_TO_1:
                    pos += 1
                    aa3 = res.name
                    aa1 = AA3_TO_1[aa3]
                    letters.append(aa1)
                    ic = (res.seqid.icode or "").strip()
                    author_map[(ch.name, int(res.seqid.num), ic)] = (pos, aa3, aa1)
                    if res.label_seq is not None:
                        label_map[(ch.name, int(res.label_seq), "")] = (pos, aa3, aa1)
                        if int(res.seqid.num) != int(res.label_seq):
                            author_label_disagree_chains.add(ch.name)
            if letters:
                chain_seqs[ch.name] = "".join(letters)

    target_chains: list[str] = []
    binder_chains: list[str] = []
    target_entity_sequences: dict[str, str] = {}
    for ent in spec.get("entities") or ():
        if not isinstance(ent, Mapping):
            continue
        ch_id = str(ent.get("chain") or "").strip()
        if not ch_id:
            continue
        role = str(ent.get("role") or "").strip().lower()
        if role in ("target", "receptor", "antigen") and ch_id not in target_chains:
            target_chains.append(ch_id)
        elif role in ("binder", "antibody", "heavy", "light", "design") and ch_id not in binder_chains:
            binder_chains.append(ch_id)
        raw_mol = str(ent.get("molecule") or ent.get("type") or "").strip().lower()
        decl_seq = str(ent.get("sequence") or "").strip().upper()
        if decl_seq and raw_mol != "ligand":
            obs_seq = chain_seqs.get(ch_id)
            if obs_seq:
                seq_scheme = str(ent.get("sequence_scheme") or "deposited_observed").strip().lower()
                if seq_scheme == "deposited_observed":
                    if decl_seq != obs_seq:
                        raise ValueError(
                            f"TargetSpec entity chain {ch_id!r} sequence (len={len(decl_seq)}, "
                            f"scheme={seq_scheme}) disagrees with structural chain {ch_id!r} (len={len(obs_seq)})"
                        )
                elif seq_scheme in ("construct_full_length", "mature"):
                    if len(decl_seq) < len(obs_seq):
                        raise ValueError(
                            f"TargetSpec entity chain {ch_id!r} {seq_scheme} sequence (len={len(decl_seq)}) "
                            f"cannot be shorter than observed structural chain {ch_id!r} (len={len(obs_seq)})"
                        )
            elif role in ("target", "receptor", "antigen"):
                raise ValueError(
                    f"TargetSpec target entity chain {ch_id!r} is missing from structure {src_struct.name}"
                )
            if role in ("target", "receptor", "antigen"):
                target_entity_sequences[ch_id] = decl_seq

    primary_target = target_chains[0] if target_chains else None
    epitope_by_chain: dict[str, list[int]] = {}
    resolved_hotspots: list[dict[str, Any]] = []
    epitope_list: list[int] = []

    if epitope_residues_override and epitope_residues_override.strip():
        epitope_list = sorted(set(int(v) for v in re.findall(r"\d+", epitope_residues_override) if int(v) >= 1))
        if primary_target and epitope_list:
            epitope_by_chain[primary_target] = list(epitope_list)
    elif isinstance(spec.get("epitope_1based_indices"), list):
        epitope_list = sorted(set(int(v) for v in spec["epitope_1based_indices"] if isinstance(v, int) and v >= 1))
        if primary_target and epitope_list:
            epitope_by_chain[primary_target] = list(epitope_list)
    elif isinstance(spec.get("hotspot_residues"), list):
        offsets_raw = list(spec.get("numbering") or spec.get("numbering_offsets") or [])
        mapped: list[int] = []
        for hr in spec["hotspot_residues"]:
            if not isinstance(hr, Mapping) or not hr.get("chain") or hr.get("number") is None:
                raise ValueError(f"Invalid hotspot_residues entry in TargetSpec: {hr!r}")
            ch_name = str(hr["chain"]).strip()
            if restrict_to_primary_target_chain and primary_target and ch_name != primary_target:
                continue
            num = int(hr["number"])
            ic = str(hr.get("insertion_code") or "").strip()
            raw_scheme = hr.get("scheme")
            if not raw_scheme:
                if ch_name in author_label_disagree_chains:
                    raise ValueError(
                        f"Hotspot residue {ch_name}:{num}{ic} omits 'scheme' although author and label numbering disagree on chain {ch_name}"
                    )
                scheme = "author"
            else:
                scheme = str(raw_scheme).strip().lower()

            hit: tuple[int, str, str] | None = None
            if scheme == "author":
                hit = author_map.get((ch_name, num, ic))
            elif scheme == "label":
                if ic:
                    raise ValueError(f"Label-scheme hotspot cannot carry insertion_code={ic!r} ({ch_name}:{num}{ic})")
                x_auth = _apply_crosswalk(offsets_raw, ch_name, "label", num, "author")
                hit_x = author_map.get((ch_name, x_auth, "")) if x_auth is not None else None
                hit_l = label_map.get((ch_name, num, "")) if label_map else None
                if hit_x is not None and hit_l is not None and hit_x[0] != hit_l[0]:
                    raise ValueError(
                        f"Conflicting label numbering for {ch_name}:{num}: crosswalk gives pos {hit_x[0]} vs coordinate label_seq pos {hit_l[0]}"
                    )
                if hit_x is not None:
                    hit = hit_x
                elif hit_l is not None:
                    hit = hit_l
                else:
                    raise ValueError(
                        f"Cannot resolve scheme='label' hotspot {ch_name}:{num} without coordinate label_seq or numbering_offsets"
                    )
            elif scheme in ("uniprot", "imgt"):
                x_auth = _apply_crosswalk(offsets_raw, ch_name, scheme, num, "author")
                if x_auth is not None:
                    hit = author_map.get((ch_name, x_auth, ic))
                else:
                    x_lbl = _apply_crosswalk(offsets_raw, ch_name, scheme, num, "label")
                    if x_lbl is not None and not ic:
                        hit = label_map.get((ch_name, x_lbl, ""))
                    else:
                        raise ValueError(
                            f"Cannot resolve scheme={scheme!r} hotspot {ch_name}:{num}{ic} without a matching numbering_offsets crosswalk"
                        )
            else:
                raise ValueError(f"Unsupported hotspot numbering scheme {scheme!r}")

            if hit is None:
                raise ValueError(
                    f"Hotspot residue {ch_name}:{num}{ic} (scheme={scheme}) not found in structure {src_struct.name}"
                )
            pos, aa3, aa1 = hit
            exp = hr.get("expected_residue")
            if isinstance(exp, str) and exp.strip():
                exp_u = exp.strip().upper()
                if exp_u not in (aa1, aa3):
                    raise ValueError(
                        f"Hotspot residue {ch_name}:{num}{ic} (scheme={scheme}) expected {exp_u} but structure has {aa3} ({aa1})"
                    )
            mapped.append(pos)
            epitope_by_chain.setdefault(ch_name, []).append(pos)
            resolved_hotspots.append({
                "chain": ch_name,
                "number": num,
                "insertion_code": ic,
                "scheme": scheme,
                "pos_1based": pos,
                "aa3": aa3,
                "aa1": aa1,
            })
        epitope_list = sorted(set(mapped))
        epitope_by_chain = {k: sorted(set(v)) for k, v in epitope_by_chain.items()}

    return {
        "target_id": target_id,
        "target_chains": target_chains,
        "binder_chains": binder_chains,
        "target_entity_sequences": target_entity_sequences,
        "chain_sequences": chain_seqs,
        "epitope_1based_indices": epitope_list,
        "epitope_by_chain": epitope_by_chain,
        "resolved_hotspots": resolved_hotspots,
    }
