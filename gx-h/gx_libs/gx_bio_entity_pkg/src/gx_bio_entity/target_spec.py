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
from typing import Any, Mapping, Sequence

import gemmi

AA3_TO_1: dict[str, str] = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "UNK": "X",
}


def extract_structure_chain_sequences(structure_path: str | Path) -> dict[str, str]:
    """Return `{auth_chain_id: one_letter_protein_sequence}` from model 0 observed coordinates via Gemmi."""
    st = gemmi.read_structure(str(structure_path))
    out: dict[str, str] = {}
    if len(st) == 0:
        return out
    for ch in st[0]:
        seq = "".join(AA3_TO_1[r.name] for r in ch if r.het_flag == "A" and r.name in AA3_TO_1)
        if seq:
            out[ch.name] = seq
    return out


def extract_structure_polymer_sequences(structure_path: str | Path) -> dict[str, dict[str, Any]]:
    """Return `{auth_chain_id: {'observed': obs_seq, 'deposited': dep_seq, 'label_seqs': [...], 'author_nums': [...]}}` via Gemmi.

    `observed` is the coordinate-bearing residue string from model 0.
    `deposited` uses the mmCIF `_entity_poly_seq` / PDB `SEQRES` (`entity.full_sequence`) when present so
    crystallographic missing-density gaps (e.g. 128 observed vs 129 deposited) are NEVER mistaken
    for construct sequence mismatches; falls back to `observed` when full_sequence is absent.
    `label_seqs` and `author_nums` preserve exact coordinate residue numbering for stripped structures.
    """
    st = gemmi.read_structure(str(structure_path))
    out: dict[str, dict[str, Any]] = {}
    if len(st) == 0:
        return out
    for ch in st[0]:
        letters: list[str] = []
        lbls: list[int | None] = []
        auths: list[tuple[int, str]] = []
        for r in ch:
            if r.het_flag == "A" and r.name in AA3_TO_1:
                letters.append(AA3_TO_1[r.name])
                lbls.append(int(r.label_seq) if r.label_seq is not None else None)
                auths.append((int(r.seqid.num), (r.seqid.icode or "").strip()))
        obs_seq = "".join(letters)
        if not obs_seq:
            continue
        dep_seq = obs_seq
        has_deposited = False
        try:
            poly = ch.get_polymer()
            ent = st.get_entity_of(poly) if len(poly) > 0 else None
            if ent is not None and ent.full_sequence:
                full_aa = [
                    AA3_TO_1.get(str(mon).split(",")[0].strip().upper(), "X")
                    for mon in ent.full_sequence
                    if str(mon).strip()
                ]
                if full_aa and len(full_aa) >= len(obs_seq):
                    dep_seq = "".join(full_aa)
                    has_deposited = True
        except Exception:
            dep_seq = obs_seq
        out[ch.name] = {
            "observed": obs_seq,
            "deposited": dep_seq,
            "has_deposited": has_deposited,
            "label_seqs": lbls,
            "author_nums": auths,
        }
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


def _const_offset_alignment(
    obs_seq: str,
    decl_seq: str,
    nums: Sequence[int],
) -> dict[int, int] | None:
    """Find a UNIQUE constant integer offset `k` mapping `nums[i] + k -> decl_seq[nums[i] + k - 1]`.

    Returns `{i+1: nums[i]+k}` if exactly one `k` matches all observed residues (with `'X'` wildcard
    occupying 1 slot), `{}` if multiple offsets match (ambiguous), or `None` if no offset matches.
    """
    if len(nums) != len(obs_seq) or not nums:
        return None
    if any(nums[i] >= nums[i + 1] for i in range(len(nums) - 1)):
        return None
    n_decl = len(decl_seq)
    k_lo = 1 - nums[0]
    k_hi = n_decl - nums[-1]
    if k_lo > k_hi:
        return None
    hits: list[int] = []
    for k in range(k_lo, k_hi + 1):
        if all(
            obs_seq[i] == "X" or decl_seq[nums[i] + k - 1] == obs_seq[i]
            for i in range(len(obs_seq))
        ):
            hits.append(k)
            if len(hits) > 1:
                return {}
    if len(hits) == 1:
        k0 = hits[0]
        return {i + 1: nums[i] + k0 for i in range(len(obs_seq))}
    return None


def _align_observed_to_declared(
    obs_seq: str,
    decl_seq: str,
    *,
    obs_label_seqs: Sequence[int | None] | None = None,
    obs_author_nums: Sequence[tuple[int, str]] | None = None,
) -> dict[int, int] | None:
    """Align observed structural sequence (`obs_seq`, 1-based) into declared construct/mature sequence (`decl_seq`).

    Guarantees:
      - Deposited coordinate labels (`obs_label_seqs`, then gapped monotonic `obs_author_nums`) are
        consulted FIRST before any text-only contiguous search so a missing-coordinate gap inside
        repeated residues (e.g. Ala9-gap10-Ala11 or W62-gap63) NEVER shifts a hotspot onto a missing site!
      - When coordinate numbering explicitly records an internal gap and fails constant-offset matching
        against `decl_seq` (e.g. a mutated residue next to a gap), returns `None` instead of guessing!
      - Every observed residue INCLUDING coordinate-bearing `'X'` (UNK) strictly occupies 1 position
        in `decl_seq` (never zero positions!).
      - Returns `None` when `obs_seq` is sequence-incompatible with `decl_seq`.
    """
    if not obs_seq or not decl_seq or len(decl_seq) < len(obs_seq):
        return None
    n_obs = len(obs_seq)

    # 1) Reliable deposited label_seq numbering FIRST (handles missing internal density + N/C extensions!)
    has_lbls = bool(obs_label_seqs and len(obs_label_seqs) == n_obs and all(v is not None for v in obs_label_seqs))
    if has_lbls:
        lbl_ints = [int(v) for v in obs_label_seqs]  # type: ignore[arg-type]
        lbl_strictly_inc = all(lbl_ints[i] < lbl_ints[i + 1] for i in range(n_obs - 1))
        if lbl_strictly_inc:
            lbl_has_internal_gap = (lbl_ints[-1] - lbl_ints[0] + 1) != n_obs
            lbl_map = _const_offset_alignment(obs_seq, decl_seq, lbl_ints)
            if lbl_map is not None:
                return lbl_map
            # If deposited labels explicitly record missing internal coordinates and disagree with decl_seq,
            # NEVER fall through to contiguous or numbering-free guessing!
            if lbl_has_internal_gap:
                return None

    # 2) Monotonic insertion-code-free author residue numbers when they carry explicit internal gaps
    has_auths = bool(obs_author_nums and len(obs_author_nums) == n_obs and all(ic == "" for _, ic in obs_author_nums))
    if has_auths:
        auth_ints = [int(num) for num, _ in obs_author_nums]  # type: ignore[misc]
        auth_strictly_inc = all(auth_ints[i] < auth_ints[i + 1] for i in range(n_obs - 1))
        if auth_strictly_inc:
            auth_has_internal_gap = (auth_ints[-1] - auth_ints[0] + 1) != n_obs
            auth_map = _const_offset_alignment(obs_seq, decl_seq, auth_ints)
            if auth_map is not None:
                return auth_map
            if auth_has_internal_gap:
                return None

    # 3) Exact identity or contiguous substring match (every character including 'X' consumes 1 position)
    if obs_seq == decl_seq:
        return {i + 1: i + 1 for i in range(n_obs)}
    hits: list[int] = []
    for start in range(0, len(decl_seq) - n_obs + 1):
        if all(o == "X" or o == decl_seq[start + i] for i, o in enumerate(obs_seq)):
            hits.append(start)
            if len(hits) > 1:
                return {}
    if len(hits) == 1:
        s0 = hits[0]
        return {i + 1: s0 + i + 1 for i in range(n_obs)}

    # 4) Numbering-free fallback (ONLY when coordinate labels did not indicate an inconsistent gap):
    #    strict forward vs backward ordered subsequence embedding (every 'X' strictly consumes 1 slot!)
    n_decl = len(decl_seq)
    fwd: list[int] = []
    j = 0
    for ch in obs_seq:
        while j < n_decl and ch != "X" and decl_seq[j] != ch:
            j += 1
        if j >= n_decl:
            return None
        fwd.append(j + 1)
        j += 1

    bwd: list[int] = [0] * n_obs
    j = n_decl - 1
    for i in range(n_obs - 1, -1, -1):
        ch = obs_seq[i]
        while j >= 0 and ch != "X" and decl_seq[j] != ch:
            j -= 1
        if j < 0:
            return None
        bwd[i] = j + 1
        j -= 1

    # Return ONLY provably unique positions (ambiguous gapped residues remain unassigned!)
    return {i + 1: fwd[i] for i in range(n_obs) if fwd[i] == bwd[i]}


def resolve_target_spec_v2(
    structure_path: str | Path,
    spec_doc: Mapping[str, Any] | None,
    *,
    epitope_residues_override: str = "",
    restrict_to_primary_target_chain: bool = False,
    primary_target_chain: str | None = None,
) -> dict[str, Any]:
    """Resolve `gx.target_spec/2` hotspot residues and entity chain roles against `structure_path`.

    Returns:
      {
        "target_id": str,
        "target_chains": list[str],
        "binder_chains": list[str],
        "target_entity_sequences": dict[str, str],
        "resolved_target_sequences": dict[str, str],
        "chain_sequences": dict[str, str],
        "epitope_1based_indices": list[int],
        "epitope_1based_indices_in_declared_sequence": list[int],
        "epitope_by_chain": dict[str, list[int]],
        "resolved_hotspots": list[dict[str, Any]],
      }
    Raises `ValueError` on any residue-numbering or sequence-reconciliation contract violation.
    """
    src_struct = Path(structure_path).resolve()
    spec = spec_doc if isinstance(spec_doc, Mapping) else {}
    target_id = str(spec.get("target_id") or src_struct.stem)

    st = gemmi.read_structure(str(src_struct))
    chain_seqs: dict[str, str] = {}
    chain_label_seqs: dict[str, list[int | None]] = {}
    chain_author_nums: dict[str, list[tuple[int, str]]] = {}
    author_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
    label_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
    author_label_disagree_chains: set[str] = set()
    if len(st) > 0:
        for ch in st[0]:
            pos = 0
            letters: list[str] = []
            lbls: list[int | None] = []
            auths: list[tuple[int, str]] = []
            for res in ch:
                if res.het_flag == "A" and res.name in AA3_TO_1:
                    pos += 1
                    aa3 = res.name
                    aa1 = AA3_TO_1[aa3]
                    letters.append(aa1)
                    ic = (res.seqid.icode or "").strip()
                    anum = int(res.seqid.num)
                    auths.append((anum, ic))
                    lbls.append(int(res.label_seq) if res.label_seq is not None else None)
                    author_map[(ch.name, anum, ic)] = (pos, aa3, aa1)
                    if res.label_seq is not None:
                        label_map[(ch.name, int(res.label_seq), "")] = (pos, aa3, aa1)
                        if anum != int(res.label_seq):
                            author_label_disagree_chains.add(ch.name)
            if letters:
                chain_seqs[ch.name] = "".join(letters)
                chain_label_seqs[ch.name] = lbls
                chain_author_nums[ch.name] = auths

    target_chains: list[str] = []
    binder_chains: list[str] = []
    target_entity_sequences: dict[str, str] = {}
    obs_to_decl_pos: dict[str, dict[int, int]] = {}
    for ent in spec.get("entities") or ():
        if not isinstance(ent, Mapping):
            continue
        ch_id = str(ent.get("chain") or "").strip()
        if not ch_id:
            continue
        role = str(ent.get("role") or "").strip().lower()
        raw_mol = str(ent.get("molecule") or ent.get("type") or "").strip().lower()
        is_target = role in ("target", "receptor", "antigen")
        if is_target and ch_id not in target_chains:
            target_chains.append(ch_id)
        elif role in ("binder", "antibody", "heavy", "light", "design") and ch_id not in binder_chains:
            binder_chains.append(ch_id)

        # Unconditionally fail closed when a declared polymer target chain does not exist in the structure!
        if is_target and raw_mol != "ligand" and ch_id not in chain_seqs:
            raise ValueError(
                f"TargetSpec target entity chain {ch_id!r} is missing from structure {src_struct.name}"
            )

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
                    obs_to_decl_pos[ch_id] = {i + 1: i + 1 for i in range(len(obs_seq))}
                elif seq_scheme in ("construct_full_length", "mature"):
                    pos_map = _align_observed_to_declared(
                        obs_seq,
                        decl_seq,
                        obs_label_seqs=chain_label_seqs.get(ch_id),
                        obs_author_nums=chain_author_nums.get(ch_id),
                    )
                    if pos_map is None:
                        raise ValueError(
                            f"TargetSpec entity chain {ch_id!r} {seq_scheme} sequence (len={len(decl_seq)}) "
                            f"is sequence-incompatible with observed structural chain {ch_id!r} (len={len(obs_seq)})"
                        )
                    obs_to_decl_pos[ch_id] = pos_map
            if is_target:
                target_entity_sequences[ch_id] = decl_seq

    resolved_target_sequences: dict[str, str] = {
        tc: (target_entity_sequences.get(tc) or chain_seqs.get(tc, ""))
        for tc in target_chains
    }

    req_primary = str(primary_target_chain or "").strip()
    if req_primary:
        if req_primary not in chain_seqs:
            raise ValueError(f"Requested primary_target_chain {req_primary!r} is missing from structure {src_struct.name}")
        if target_chains and req_primary not in target_chains:
            raise ValueError(
                f"Requested primary_target_chain {req_primary!r} is not among TargetSpec target_chains={target_chains}"
            )
        primary_target: str | None = req_primary
    else:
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

    # Map observed structural epitope positions into declared sequence coordinates when a construct/mature
    # sequence extends or wraps the deposited coordinates (e.g. N-terminal tag shifting positions by +k).
    epitope_in_declared: list[int] = []
    if primary_target and primary_target in target_entity_sequences and epitope_list:
        pmap = obs_to_decl_pos.get(primary_target)
        if not pmap:
            raise ValueError(
                f"Cannot uniquely map hotspot positions on chain {primary_target!r} into declared sequence coordinates"
            )
        shifted: list[int] = []
        for idx1 in epitope_list:
            if idx1 not in pmap:
                raise ValueError(
                    f"Hotspot structural position {primary_target}:{idx1} has no unique declared-sequence coordinate"
                )
            shifted.append(pmap[idx1])
        epitope_in_declared = sorted(set(shifted))
    else:
        epitope_in_declared = list(epitope_list)

    return {
        "target_id": target_id,
        "target_chains": target_chains,
        "binder_chains": binder_chains,
        "target_entity_sequences": target_entity_sequences,
        "resolved_target_sequences": resolved_target_sequences,
        "chain_sequences": chain_seqs,
        "epitope_1based_indices": epitope_list,
        "epitope_1based_indices_in_declared_sequence": epitope_in_declared,
        "epitope_by_chain": epitope_by_chain,
        "resolved_hotspots": resolved_hotspots,
    }
