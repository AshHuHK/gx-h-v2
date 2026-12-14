"""Pure, stateless upper-level structural-biology building blocks (zero disk I/O, zero IoC callbacks).

Composed linearly by generators, refolders, and evaluation cards:
  1. `prepare_design_target(...)` — Gemmi chain-break-aware & insertion-code-preserving target prep
     returning PDB/mmCIF text + bidirectional residue/hotspot crosswalk as pure data.
  2. `resolve_assessment_inputs(...)`, `assess_refolded_complex(...)`, `format_assessment_payloads(...)`
     — 3-stage stateless refolding assessment building blocks (plugins retain full control of negative
     results and atomic file publication).
  3. `normalize_cohort_candidates(...)` — pure candidate normalization feeding `build_cohort_v4(...)`.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence

import gemmi
import numpy as np

from .bundle import parse_structure_bytes
from .cohort import build_cohort_v4
from .facade import extract_chemistry_and_thresholds
from .geometry import (
    check_receptor_conservation,
    compute_interface_metrics,
    compute_receptor_aligned_rmsd,
)
from .select import LocalCCDLookup, select_bound_entities
from .topology import (
    canonical_cyclic_key,
    check_chirality,
    check_closure,
    compute_member_entity_digest,
)

_HOTSPOT_RE = re.compile(r"^(?:([A-Za-z0-9]+):|([A-Za-z]+))(-?\d+)([A-Za-z]?)$")


def _parse_hotspot_token(item: Any) -> tuple[str, int, str, str] | None:
    """Parse hotspot specification into `(chain_id, resseq, icode, raw_label)`."""
    if isinstance(item, Mapping):
        chain = str(item.get("chain") or item.get("auth_asym_id") or item.get("chain_id") or "").strip()
        seq = item.get("resseq", item.get("auth_seq_id", item.get("residue_number")))
        icode = str(item.get("icode") or item.get("ins_code") or "").strip()
        if chain and seq is not None:
            try:
                num = int(seq)
            except (TypeError, ValueError):
                return None
            return chain, num, icode, f"{chain}{num}{icode}"
        return None
    raw = str(item or "").strip()
    if not raw:
        return None
    m = _HOTSPOT_RE.match(raw)
    if not m:
        return None
    chain = m.group(1) or m.group(2)
    return chain, int(m.group(3)), m.group(4) or "", raw


def _read_gemmi_structure(structure_bytes: bytes, fmt: str) -> gemmi.Structure:
    f = str(fmt or "pdb").strip().lower()
    if f in ("mmcif", "cif", "mmcif_gz", "cif.gz"):
        if f.endswith("gz"):
            import gzip
            text = gzip.decompress(structure_bytes).decode("utf-8", errors="replace")
        else:
            text = structure_bytes.decode("utf-8", errors="replace")
        doc = gemmi.cif.read_string(text)
        return gemmi.make_structure_from_block(doc.sole_block())
    if f in ("pdb_gz", "pdb.gz"):
        import gzip
        text = gzip.decompress(structure_bytes).decode("utf-8", errors="replace")
    else:
        text = structure_bytes.decode("utf-8", errors="replace")
    return gemmi.read_pdb_string(text)


def _ca_coord(res: gemmi.Residue) -> np.ndarray | None:
    atom = res.find_atom("CA", "*")
    if atom is None:
        return None
    p = atom.pos
    return np.array([float(p.x), float(p.y), float(p.z)], dtype=np.float64)


def prepare_design_target(
    structure_bytes: bytes,
    fmt: str = "pdb",
    *,
    target_chains: Sequence[str] | None = None,
    hotspots: Sequence[Any] | None = None,
    renumber_start: int = 1,
    chain_break_ca_dist: float = 4.5,
    strip_waters: bool = True,
) -> dict[str, Any]:
    """Prepare a clean positive-integer-numbered design target structure as pure in-memory data.

    Preserves insertion-code residue order, detects physical chain breaks via CA-CA > `chain_break_ca_dist`,
    produces a full bidirectional original <-> renumbered residue crosswalk, and remaps hotspot indices
    accurately without touching disk.
    """
    st = _read_gemmi_structure(structure_bytes, fmt)
    if len(st) == 0:
        raise ValueError("Input structure contains no coordinate models")
    src_model = st[0]
    requested = [str(c).strip() for c in (target_chains or ()) if str(c).strip()]
    selected_chains: list[gemmi.Chain] = []
    if requested:
        for cid in requested:
            ch = src_model.find_chain(cid)
            if ch is not None:
                selected_chains.append(ch)
    else:
        for ch in src_model:
            poly = ch.get_polymer()
            if len(poly) > 0:
                selected_chains.append(ch)

    if not selected_chains:
        raise ValueError(f"No matching target chains found (requested={requested or 'all_polymers'})")

    out_st = gemmi.Structure()
    out_st.name = st.name or "target"
    out_st.cell = st.cell
    out_st.spacegroup_hm = st.spacegroup_hm
    out_model = gemmi.Model("1")

    residue_crosswalk: list[dict[str, Any]] = []
    chain_breaks: list[dict[str, Any]] = []
    sequences: dict[str, str] = {}
    chain_lengths: dict[str, int] = {}
    orig_to_new: dict[tuple[str, int, str], tuple[str, int]] = {}
    atom_count = 0

    for src_ch in selected_chains:
        cid = src_ch.name
        new_ch = gemmi.Chain(cid)
        new_num = int(renumber_start)
        prev_ca: np.ndarray | None = None
        prev_orig: tuple[int, str] | None = None
        prev_new: int | None = None
        seq_chars: list[str] = []

        for res in src_ch:
            if strip_waters and res.is_water():
                continue
            info = gemmi.find_tabulated_residue(res.name)
            is_poly = info.is_amino_acid() or info.is_nucleic_acid()
            if not is_poly:
                # Keep non-water bound cofactors only if requested chains explicitly contain them;
                # skip crystallization waters/solvents while preserving polymer numbering continuity.
                continue

            orig_num = int(res.seqid.num)
            orig_icode = str(res.seqid.icode).strip() if res.seqid.icode not in (" ", "\x00", "") else ""
            ca = _ca_coord(res)
            if prev_ca is not None and ca is not None:
                ca_dist = float(np.linalg.norm(ca - prev_ca))
                if ca_dist > float(chain_break_ca_dist):
                    chain_breaks.append({
                        "chain": cid,
                        "after_orig_resseq": prev_orig[0] if prev_orig else None,
                        "after_orig_icode": prev_orig[1] if prev_orig else "",
                        "before_orig_resseq": orig_num,
                        "before_orig_icode": orig_icode,
                        "after_new_resseq": prev_new,
                        "before_new_resseq": new_num,
                        "ca_distance_angstrom": round(ca_dist, 3),
                    })
            res_copy = res.clone()
            res_copy.seqid = gemmi.SeqId(new_num, " ")
            new_ch.add_residue(res_copy)
            atom_count += len(res_copy)
            one_letter = info.one_letter_code.upper() if info.one_letter_code and info.one_letter_code != " " else "X"
            seq_chars.append(one_letter)
            residue_crosswalk.append({
                "orig_chain": cid,
                "orig_resseq": orig_num,
                "orig_icode": orig_icode,
                "comp_id": res.name,
                "one_letter": one_letter,
                "new_chain": cid,
                "new_resseq": new_num,
            })
            orig_to_new[(cid, orig_num, orig_icode)] = (cid, new_num)
            prev_ca = ca
            prev_orig = (orig_num, orig_icode)
            prev_new = new_num
            new_num += 1

        if len(new_ch) > 0:
            out_model.add_chain(new_ch)
            sequences[cid] = "".join(seq_chars)
            chain_lengths[cid] = len(seq_chars)

    if len(out_model) == 0:
        raise ValueError("Prepared target structure has 0 polymer residues after filtering")
    out_st.add_model(out_model)
    out_st.setup_entities()
    out_st.assign_label_seq_id()

    pdb_text = out_st.make_pdb_string()
    cif_text = out_st.make_mmcif_document().as_string()

    remapped_hotspots: list[str] = []
    unresolved_hotspots: list[str] = []
    hotspot_crosswalk: list[dict[str, Any]] = []
    for item in hotspots or ():
        parsed = _parse_hotspot_token(item)
        if parsed is None:
            unresolved_hotspots.append(str(item))
            continue
        h_chain, h_num, h_icode, h_raw = parsed
        mapped = orig_to_new.get((h_chain, h_num, h_icode))
        if mapped is None and h_icode == "":
            # Fall back to exact resseq match if unique
            matches = [v for (c, n, _ic), v in orig_to_new.items() if c == h_chain and n == h_num]
            if len(matches) == 1:
                mapped = matches[0]
        if mapped is None:
            unresolved_hotspots.append(h_raw)
        else:
            new_tok = f"{mapped[0]}{mapped[1]}"
            if new_tok not in remapped_hotspots:
                remapped_hotspots.append(new_tok)
            hotspot_crosswalk.append({
                "original": h_raw,
                "orig_chain": h_chain,
                "orig_resseq": h_num,
                "orig_icode": h_icode,
                "remapped": new_tok,
                "new_chain": mapped[0],
                "new_resseq": mapped[1],
            })

    return {
        "pdb_text": pdb_text,
        "cif_text": cif_text,
        "pdb_sha256": hashlib.sha256(pdb_text.encode("utf-8")).hexdigest(),
        "cif_sha256": hashlib.sha256(cif_text.encode("utf-8")).hexdigest(),
        "target_chains": list(sequences.keys()),
        "sequences": sequences,
        "chain_lengths": chain_lengths,
        "atom_count": atom_count,
        "residue_crosswalk": residue_crosswalk,
        "chain_breaks": chain_breaks,
        "remapped_hotspots": remapped_hotspots,
        "hotspot_crosswalk": hotspot_crosswalk,
        "unresolved_hotspots": unresolved_hotspots,
    }


def resolve_assessment_inputs(
    candidates_doc: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    target_spec_doc: Mapping[str, Any] | None = None,
    *,
    default_binder_chain: str | None = None,
) -> dict[str, Any]:
    """Pure extraction of normalized candidates, target chains, chemistry, and lineage from `/4` or legacy docs."""
    raw_cands: list[Mapping[str, Any]] = []
    parent_lineage: list[dict[str, Any]] = []
    target_id: str | None = None

    if isinstance(candidates_doc, Mapping):
        target_id = str(candidates_doc.get("target_id") or "").strip() or None
        raw_lc = candidates_doc.get("lineage_chain")
        if isinstance(raw_lc, list):
            parent_lineage = [dict(x) for x in raw_lc if isinstance(x, Mapping)]
        c_list = candidates_doc.get("candidates")
        if isinstance(c_list, list):
            raw_cands = [c for c in c_list if isinstance(c, Mapping)]
        elif candidates_doc.get("candidate_id") or candidates_doc.get("sequence"):
            raw_cands = [candidates_doc]
    elif isinstance(candidates_doc, Sequence):
        raw_cands = [c for c in candidates_doc if isinstance(c, Mapping)]

    spec = dict(target_spec_doc) if isinstance(target_spec_doc, Mapping) else {}
    if not target_id:
        target_id = str(spec.get("target_id") or "").strip() or None

    target_chains: list[str] = []
    if isinstance(spec.get("entities"), list):
        for ent in spec["entities"]:
            if not isinstance(ent, Mapping):
                continue
            role = str(ent.get("role") or "receptor").strip().lower()
            if role in ("binder", "design", "designed", "aptamer", "candidate"):
                continue
            cid = str(ent.get("chain") or ent.get("auth_asym_id") or ent.get("chain_id") or "").strip()
            if cid and cid not in target_chains:
                target_chains.append(cid)
    if not target_chains:
        raw_tc = spec.get("target_chains") or spec.get("target_chain_id") or spec.get("target_chain")
        if isinstance(raw_tc, str):
            target_chains = [x.strip() for x in raw_tc.split(",") if x.strip()]
        elif isinstance(raw_tc, (list, tuple)):
            target_chains = [str(x).strip() for x in raw_tc if str(x).strip()]

    chem_cfg = extract_chemistry_and_thresholds(spec)
    normalized: list[dict[str, Any]] = []
    for idx, c in enumerate(raw_cands):
        cid = str(c.get("candidate_id") or c.get("design_id") or f"cand_{idx + 1:03d}")
        mid = str(c.get("member_id") or cid)
        st_block = c.get("structure") if isinstance(c.get("structure"), Mapping) else {}
        seq = str(c.get("sequence") or "").strip()
        chem_id = c.get("chemical_identity") if isinstance(c.get("chemical_identity"), Mapping) else {}
        if not seq:
            seq = str(chem_id.get("binder_sequence") or chem_id.get("sequence") or "").strip()
        binder_ch = (
            str(c.get("binder_chain") or st_block.get("binder_chain") or chem_id.get("binder_chain") or default_binder_chain or "").strip()
            or None
        )
        rec_chains = list(target_chains)
        if not rec_chains and isinstance(st_block.get("target_chains"), list):
            rec_chains = [str(x).strip() for x in st_block["target_chains"] if str(x).strip()]
        d_pos = c.get("expected_d_positions") or chem_id.get("d_positions") or ()
        d_pos_list = [int(p) for p in d_pos if isinstance(p, int) or (isinstance(p, str) and p.isdigit())]
        cyclic_tokens = list(c.get("cyclic_tokens") or ())
        normalized.append({
            "candidate_id": cid,
            "member_id": mid,
            "sequence": seq,
            "cyclic_tokens": cyclic_tokens,
            "binder_chain": binder_ch,
            "receptor_chains": rec_chains,
            "expected_d_positions": d_pos_list,
            "parent_structure_ref": str(st_block.get("artifact_ref") or c.get("structure_path") or "").strip() or None,
            "parent_structure_sha256": str(st_block.get("sha256") or c.get("structure_sha256") or "").strip() or None,
            "raw_record": dict(c),
        })

    return {
        "target_id": target_id,
        "chemistry": chem_cfg["chemistry"],
        "target_chains": target_chains,
        "parent_lineage_chain": parent_lineage,
        "candidates": normalized,
    }


def assess_refolded_complex(
    refolded_bytes: bytes,
    refolded_fmt: str = "mmcif",
    *,
    design_bytes: bytes | None = None,
    design_fmt: str = "mmcif",
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    binder_chain: str | None = None,
    receptor_chains: Sequence[str] | None = None,
    expected_binder_seq: str | None = None,
    expected_receptor_seqs: Mapping[str, str] | None = None,
    chemistry_override: str | None = None,
    declared_comp_ids: Sequence[str] | None = None,
    ccd_pkl_path: str | None = None,
) -> dict[str, Any]:
    """Stateless in-memory Gemmi assessment of a refolded complex against design & receptor expectations."""
    bundle = parse_structure_bytes(refolded_bytes, fmt=refolded_fmt, source_label="<refolded>")
    design_bundle = (
        parse_structure_bytes(design_bytes, fmt=design_fmt, source_label="<design>")
        if design_bytes
        else None
    )
    chem_cfg = extract_chemistry_and_thresholds(
        target_spec, evaluation_criteria, chemistry_override=chemistry_override,
    )
    chem = chem_cfg["chemistry"]
    link_spec = chem_cfg["link_spec"]
    ccd = LocalCCDLookup(ccd_pkl_path)

    b_chains = [str(binder_chain).strip()] if binder_chain and str(binder_chain).strip() else []
    r_chains = [str(c).strip() for c in (receptor_chains or ()) if str(c).strip()]

    # Build bound selection cleanly via select_bound_entities
    if not b_chains and not r_chains and isinstance(target_spec, Mapping):
        selection = select_bound_entities(bundle, target_spec=target_spec, ccd_lookup=ccd)
    else:
        if not b_chains:
            non_rec = [m for m in bundle.polymers() if m.auth_asym_id not in set(r_chains)]
            if non_rec:
                b_chains = [min(non_rec, key=lambda m: m.length).auth_asym_id]
        if not r_chains:
            r_chains = [m.auth_asym_id for m in bundle.polymers() if m.auth_asym_id not in set(b_chains)]
        selection = select_bound_entities(
            bundle,
            binder_chains=b_chains,
            target_chains=r_chains,
            ccd_lookup=ccd,
        )

    binders = selection.binders()
    binder_inst = binders[0].instance if binders else None
    eff_binder_chain = binder_inst.auth_asym_id if binder_inst is not None else (b_chains[0] if b_chains else None)
    eff_rec_chains = [be.instance.auth_asym_id for be in selection.targets() if be.instance is not None]

    # Reference selection for Kabsch RMSD + chirality D->L check
    ref_selection = None
    ref_binder_inst = None
    if design_bundle is not None:
        ref_b = list(b_chains) or ([eff_binder_chain] if eff_binder_chain else [])
        ref_r = list(r_chains) or list(eff_rec_chains)
        if ref_b and not any(m.auth_asym_id in ref_b for m in design_bundle.polymers()):
            d_polys = design_bundle.polymers()
            if len(d_polys) == 1 and not ref_r:
                ref_b = [d_polys[0].auth_asym_id]
        ref_selection = select_bound_entities(
            design_bundle,
            target_spec=target_spec if not (ref_b or ref_r) else None,
            binder_chains=ref_b,
            target_chains=ref_r,
            ccd_lookup=ccd,
        )
        ref_binders = ref_selection.binders()
        if ref_binders and ref_binders[0].instance is not None:
            ref_binder_inst = ref_binders[0].instance

    failures: list[str] = []

    # 1. Receptor conservation (via BoundSelection + optional explicit expected_receptor_seqs override)
    receptor_conservation = check_receptor_conservation(selection)
    if expected_receptor_seqs:
        chain_mismatches = {}
        mut_total = 0
        for rc, exp_seq in expected_receptor_seqs.items():
            inst = next((m for m in bundle.polymers() if m.auth_asym_id == rc), None)
            act_seq = inst.sequence if inst is not None else ""
            if act_seq != exp_seq:
                diff = sum(1 for a, b in zip(exp_seq, act_seq) if a != b) + abs(len(exp_seq) - len(act_seq))
                mut_total += diff
                chain_mismatches[rc] = {"expected_len": len(exp_seq), "actual_len": len(act_seq), "diff": diff}
        if chain_mismatches:
            receptor_conservation = {
                **receptor_conservation,
                "conserved": False,
                "mutation_count": max(int(receptor_conservation.get("mutation_count") or 0), mut_total),
                "expected_sequence_mismatches": chain_mismatches,
            }
    if receptor_conservation.get("conserved") is False:
        failures.append(f"receptor_not_conserved(mutations={receptor_conservation.get('mutation_count')})")

    # 2. Binder chemical identity
    binder_seq_actual = binder_inst.sequence if binder_inst is not None else ""
    binder_tokens = list(binder_inst.comp_ids) if binder_inst is not None else []
    binder_match: bool | None = None
    if expected_binder_seq:
        exp_clean = re.sub(r"[^A-Za-z]", "", str(expected_binder_seq)).upper()
        act_clean = re.sub(r"[^A-Za-z]", "", binder_seq_actual).upper()
        if chem != "linear" and len(exp_clean) == len(act_clean) and len(exp_clean) > 0:
            binder_match = canonical_cyclic_key(exp_clean, chem) == canonical_cyclic_key(act_clean, chem)
        else:
            binder_match = (exp_clean == act_clean)
        if not binder_match:
            failures.append(f"binder_sequence_mismatch(expected={exp_clean},actual={act_clean})")

    # 3. Closure & chirality
    closure_res: dict[str, Any] = {"verdict": "NOT_APPLICABLE", "chemistry": chem}
    chirality_res: dict[str, Any] = {"verdict": "NOT_APPLICABLE"}
    if binder_inst is not None and binder_inst.entity_kind == "polymer":
        closure_res = check_closure(
            bundle,
            binder_inst,
            chemistry=chem,
            link_spec=link_spec,
            bond_range_angstrom=chem_cfg["bond_range_angstrom"],
            amide_angle_range_deg=chem_cfg["amide_angle_range_deg"],
            require_struct_conn=chem_cfg["require_struct_conn"],
            expected_construct_length=chem_cfg["expected_construct_length"],
        )
        if closure_res.get("verdict") == "FAIL":
            failures.append(f"closure_fail({closure_res.get('reason') or closure_res.get('bond_length_angstrom')})")
        chirality_res = check_chirality(
            bundle,
            binder_inst,
            reference_instance=ref_binder_inst,
            declared_comp_ids=declared_comp_ids,
            min_abs_volume=chem_cfg["min_abs_volume"],
        )
        if chirality_res.get("verdict") == "FAIL":
            failures.append("chirality_fail")

    # 4. Water-clean interface geometry & receptor-aligned Kabsch RMSD
    interface_res = compute_interface_metrics(
        selection,
        clash_cutoff_angstrom=chem_cfg["clash_cutoff_angstrom"],
        contact_cutoff_angstrom=chem_cfg["contact_cutoff_angstrom"],
    )
    kabsch_res = compute_receptor_aligned_rmsd(selection, ref_selection) if ref_selection is not None else None

    entity_sha, entity_ver = compute_member_entity_digest(
        binder_inst,
        chemistry=chem,
        covalent_links=([closure_res["endpoints"]] if isinstance(closure_res.get("endpoints"), Mapping) else ()),
    )

    return {
        "structure_sha256": bundle.sha256,
        "member_entity_sha256": entity_sha,
        "member_entity_digest_version": entity_ver,
        "binder_chain": eff_binder_chain,
        "receptor_chains": eff_rec_chains,
        "chemistry": chem,
        "binder_sequence": binder_seq_actual,
        "binder_tokens": binder_tokens,
        "binder_identity": {
            "expected": expected_binder_seq,
            "actual": binder_seq_actual,
            "matched": binder_match,
        },
        "receptor_conservation": receptor_conservation,
        "closure": closure_res,
        "chirality": chirality_res,
        "interface": interface_res,
        "kabsch_rmsd": kabsch_res,
        "verdict": "PASS" if not failures else "FAIL",
        "failures": failures,
    }


def normalize_cohort_candidates(
    raw_candidates: Sequence[Mapping[str, Any]],
    *,
    capability: str,
    default_binder_chain: str | None = None,
    chemistry: str = "linear",
) -> list[dict[str, Any]]:
    """Pure normalization of heterogeneous generator/evaluator candidates for `build_cohort_v4(...)`.

    Guarantees deterministic `candidate_id` / `member_id` / `evaluation_id`, canonical cyclic keys,
    and proper primary vs format-copy `raw_measurements` separation (copies omit `raw_measurements`).
    """
    seen_eval_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_candidates or ()):
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        cid = str(item.get("candidate_id") or f"cand_{idx + 1:03d}")
        mid = str(item.get("member_id") or cid)
        eval_id = str(item.get("evaluation_id") or f"{capability}:{cid}")
        item["candidate_id"] = cid
        item["member_id"] = mid
        item["evaluation_id"] = eval_id
        if default_binder_chain and not item.get("binder_chain"):
            item["binder_chain"] = default_binder_chain
        if chemistry != "linear" and item.get("sequence") and not item.get("cyclic_canonical_key"):
            seq_clean = re.sub(r"[^A-Za-z]", "", str(item["sequence"])).upper()
            if seq_clean:
                item["cyclic_canonical_key"] = canonical_cyclic_key(seq_clean, chemistry)
        # Format-copy hygiene: only the FIRST member per logical evaluation_id retains raw_measurements;
        # format copies MUST omit raw_measurements completely (never `{}`) so frozen cards count 1 = 1.
        if eval_id in seen_eval_ids:
            item.pop("raw_measurements", None)
        else:
            seen_eval_ids.add(eval_id)
        normalized.append(item)
    return normalized


def format_assessment_payloads(
    candidate_assessments: Sequence[Mapping[str, Any]],
    *,
    job_id: str,
    capability: str,
    architecture_family: str,
    stage: str = "evaluation",
    stage_role: str = "evaluation",
    target_id: str | None = None,
    env_id: str = "gx-bio-entity",
    chemistry: str = "linear",
    parent_lineage_chain: Sequence[Mapping[str, Any]] = (),
    randomness: Mapping[str, Any] | None = None,
    extra_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure formatter producing canonical `/4` cohort + structured summary dicts (zero disk writes)."""
    norm_cands = normalize_cohort_candidates(
        candidate_assessments, capability=capability, chemistry=chemistry,
    )
    cohort = build_cohort_v4(
        job_id=job_id,
        capability=capability,
        stage=stage,
        architecture_family=architecture_family,
        stage_role=stage_role,
        candidates=norm_cands,
        target_id=target_id,
        env_id=env_id,
        chemistry=chemistry,
        randomness=randomness,
        parent_lineage_chain=parent_lineage_chain,
    )
    passed = sum(1 for c in norm_cands if str(c.get("verdict") or "").upper() == "PASS")
    failed = sum(1 for c in norm_cands if str(c.get("verdict") or "").upper() == "FAIL")
    summary: dict[str, Any] = {
        "schema": "gx.bio_assessment_summary/1",
        "job_id": job_id,
        "capability": capability,
        "architecture_family": architecture_family,
        "target_id": target_id,
        "chemistry": chemistry,
        "total_candidates": len(norm_cands),
        "passed_count": passed,
        "failed_count": failed,
        "unassessed_count": len(norm_cands) - passed - failed,
    }
    if isinstance(extra_summary, Mapping):
        summary.update(extra_summary)
    return {"cohort_v4": cohort, "summary": summary}
