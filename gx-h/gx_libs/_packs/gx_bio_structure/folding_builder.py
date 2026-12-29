"""Chaperone-style shared folding builder (`prepare -> render -> audit_consumption`) for gx_bio_structure.

Consumes ONE shared `bio.features/1` search across AF3, ColabFold (AF2), Protenix, and Boltz-2:
  - AF3: per-instance inline MSA/templates; effective `seeds` uniquely generates `modelSeeds` and
    checks echoed `modelSeeds` (closes af3_fold.py:164,186,228 seed mismatch bug!).
  - ColabFold (AF2): per-instance/complex A3M with strict `#L1,L2\\tN1,N2` segment validation
    (closes colabfold_af2_fold.py:467-487 bug!), explicit `origin` tracking, templates, and
    structured `UNSUPPORTED(feature, instance)` on D-AA / non-protein / unsupported covalent bonds.
  - Protenix: per-instance sidecars (`unpairedMsaPath`, `pairedMsaPath`) + template/RNA/MSA flags
    (never broadcasts chain 1's MSA to all chains!).
  - Boltz-2: marks `msa='empty'` explicitly as `explicit_empty` (`consumed=False`).
  - Consumption ledger: `requested -> supplied_or_converted -> echoed -> consumed | unknown`.
    Echoed JSON, total depth, or flags alone NEVER prove consumption!
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from views import build_features_view, build_target_view, match_features_for_target, validate_a3m_stoichiometry

_CANONICAL_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canon_sha256(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _parse_a3m_records(a3m_text: str) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    cur_hdr: str | None = None
    cur_seq: list[str] = []
    for raw in str(a3m_text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(">"):
            if cur_hdr is not None:
                records.append((cur_hdr, "".join(cur_seq)))
            cur_hdr = line[1:].strip() or f"seq_{len(records)}"
            cur_seq = []
        else:
            cur_seq.append(line)
    if cur_hdr is not None:
        records.append((cur_hdr, "".join(cur_seq)))
    return records


def _build_colabfold_complex_a3m(chain_entries: list[tuple[str, str, str]]) -> str:
    """Build exact ColabFold A3M with `#L1,L2\\tN1,N2` header preserving per-chain segments & alignments."""
    # Group consecutive identical sequences only if homomer; preserve exact order!
    unique_groups: list[tuple[str, int, str]] = []  # (seq, copies, unpaired_a3m)
    for _cid, seq, a3m in chain_entries:
        if unique_groups and unique_groups[-1][0] == seq and unique_groups[-1][2] == a3m:
            s0, c0, a0 = unique_groups[-1]
            unique_groups[-1] = (s0, c0 + 1, a0)
        else:
            unique_groups.append((seq, 1, a3m))

    lens = [len(s) for s, _, _ in unique_groups]
    cards = [c for _, c, _ in unique_groups]
    header = f"#{','.join(str(x) for x in lens)}\t{','.join(str(x) for x in cards)}"
    concat_query = "".join(s for s, _, _ in unique_groups)
    lines = [header, ">101", concat_query]

    # Emit per-chain unpaired hit rows padded with '-' for other chains (ColabFold unpaired block format)
    total_len = sum(lens)
    offset = 0
    for g_idx, (seq, _card, a3m) in enumerate(unique_groups):
        recs = _parse_a3m_records(a3m)
        for r_idx, (hdr, rseq) in enumerate(recs[1:], start=1):
            left_pad = "-" * offset
            right_pad = "-" * (total_len - offset - len(seq))
            lines.append(f">chain{g_idx}_hit{r_idx}_{hdr}")
            lines.append(f"{left_pad}{rseq}{right_pad}")
        offset += len(seq)
    return "\n".join(lines) + "\n"


def prepare_prediction_input(
    target_view: Mapping[str, Any],
    *,
    features_view: Mapping[str, Any] | None = None,
    structure_view: Mapping[str, Any] | None = None,
    seeds: Sequence[int] = (1,),
    name: str = "complex",
) -> dict[str, Any]:
    """Unified PredictionInput preparation shared across all structure-prediction backends."""
    seed_list = [int(s) for s in seeds]
    if not seed_list or len(set(seed_list)) != len(seed_list) or any(s < 0 for s in seed_list):
        raise ValueError(f"invalid prediction seeds: {seeds!r}")
    match_res = match_features_for_target(target_view, features_view)
    if not match_res["all_clean"]:
        raise ValueError(f"feature matching failed: {match_res['issues']}")
    return {
        "schema": "gx.bio.prediction_input/1",
        "name": str(name),
        "seeds": seed_list,
        "target": dict(target_view),
        "features": dict(features_view) if features_view is not None else None,
        "structure_ref": structure_view.get("raw_ref") if isinstance(structure_view, Mapping) else None,
        "feature_match": match_res,
    }


_D_AA_1TO3 = {
    "A": "DAL", "C": "DCY", "D": "DAS", "E": "DGL", "F": "DPN", "H": "DHI", "I": "DIL",
    "K": "DLY", "L": "DLE", "M": "MED", "N": "DSG", "P": "DPR", "Q": "DGN", "R": "DAR",
    "S": "DSN", "T": "DTH", "V": "DVA", "W": "DTR", "Y": "DTY",
}


def _extract_non_canonical_mods(inst: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Derive 1-based non-canonical / D-AA modification records from target instance without silent drop."""
    mods: list[dict[str, Any]] = []
    seen_pos: set[int] = set()
    seq = str(inst.get("sequence") or "").strip().upper()
    for m in inst.get("modifications") or ():
        if not isinstance(m, Mapping) or m.get("position") is None:
            continue
        pos = int(m["position"])
        if m.get("ccd") or m.get("ptmType"):
            ccd = str(m.get("ccd") or m.get("ptmType")).strip().upper()
            if ccd.startswith("CCD_"):
                ccd = ccd[4:]
            mods.append({"position": pos, "ccd": ccd})
            seen_pos.add(pos)
        elif str(m.get("chirality") or "").strip().upper() == "D":
            if pos < 1 or pos > len(seq):
                raise ValueError(f"d_chirality_position_out_of_range:{inst.get('chain_id')}:{pos}")
            aa = seq[pos - 1]
            if aa == "G":
                continue
            if aa not in _D_AA_1TO3:
                raise ValueError(f"unsupported_d_amino_acid:{inst.get('chain_id')}:{pos}:{aa}")
            if pos not in seen_pos:
                mods.append({"position": pos, "ccd": _D_AA_1TO3[aa]})
                seen_pos.add(pos)
    comp_ids = list(inst.get("comp_ids") or ())
    if comp_ids:
        import gemmi
        for pos, comp in enumerate(comp_ids, start=1):
            c = str(comp).strip().upper()
            info = gemmi.find_tabulated_residue(c)
            if (info.kind == gemmi.ResidueKind.AAD or not info.is_standard()) and pos not in seen_pos:
                mods.append({"position": pos, "ccd": c})
                seen_pos.add(pos)
    elif str(inst.get("chirality") or "L").upper() == "D":
        for pos, ch in enumerate(seq, start=1):
            if ch in _D_AA_1TO3 and pos not in seen_pos:
                mods.append({"position": pos, "ccd": _D_AA_1TO3[ch]})
                seen_pos.add(pos)
    chirality = str(inst.get("chirality") or "L").upper()
    if chirality in ("D", "MIXED") and any(ch != "G" for ch in seq) and not mods:
        raise ValueError(f"unresolved_non_L_chirality:{inst.get('chain_id')}:{chirality}")
    mods.sort(key=lambda x: (x["position"], x["ccd"]))
    return mods


def _resolve_link_bond(inst: Mapping[str, Any], link: Mapping[str, Any]) -> tuple[tuple[int, str, int, str] | None, str | None]:
    chem = str(link.get("chemistry") or "linear").strip().lower()
    if chem in ("linear", "none", ""):
        return None, None
    seq = str(inst.get("sequence") or "")
    n = len(seq)
    if n < 2:
        return None, f"insufficient_residues_for_closure:{inst['chain_id']}"
    if chem == "head_to_tail_amide":
        return (n, "C", 1, "N"), None
    ep1 = link.get("endpoint1")
    ep2 = link.get("endpoint2")
    if isinstance(ep1, (list, tuple)) and isinstance(ep2, (list, tuple)) and len(ep1) == 2 and len(ep2) == 2:
        return (int(ep1[0]), str(ep1[1]).upper(), int(ep2[0]), str(ep2[1]).upper()), None
    if chem == "disulfide":
        cys = [i + 1 for i, ch in enumerate(seq) if ch == "C"]
        if len(cys) == 2:
            return (cys[0], "SG", cys[1], "SG"), None
        return None, f"disulfide_requires_explicit_or_unique_cys_pair:{inst['chain_id']}"
    return None, f"unsupported_covalent_chemistry:{chem}"


def render_for_backend(
    prepared: Mapping[str, Any],
    backend: str,
    *,
    cli_seed: int | None = None,
    use_msa: bool | None = None,
    use_rna_msa: bool = False,
    use_template: bool | None = None,
    msa_origin: str = "explicit",
) -> dict[str, Any]:
    """Render prepared PredictionInput into native AF3 / AF2 / Protenix / Boltz-2 request + ledger."""
    b = str(backend).strip().lower()
    target = prepared["target"]
    instances = list(target["instances"])
    matched = prepared["feature_match"]["matched_by_instance"]
    seeds = list(prepared["seeds"])
    name = str(prepared["name"])

    if b == "af3":
        # Close af3_fold.py:164,186,228: effective seeds MUST uniquely drive modelSeeds; conflict fails closed!
        if cli_seed is not None and seeds != [int(cli_seed)]:
            raise ValueError(f"af3_seed_conflict:cli_seed={cli_seed}!=effective_seeds={seeds}")
        af3_seqs: list[dict[str, Any]] = []
        bonded_atom_pairs: list[list[list[Any]]] = []
        ledger: list[dict[str, Any]] = []
        for inst in instances:
            iid, cid = inst["instance_id"], inst["chain_id"]
            if inst["entity_kind"] == "ligand":
                if inst["smiles"]:
                    af3_seqs.append({"ligand": {"id": cid, "smiles": inst["smiles"]}})
                else:
                    af3_seqs.append({"ligand": {"id": cid, "ccdCodes": list(inst["ccd_codes"])}})
                continue
            ptype = inst["polymer_type"]
            mrec = matched.get(iid) or {}
            feat = mrec.get("feature")
            body: dict[str, Any] = {"id": cid, "sequence": inst["sequence"]}
            u_raw = feat["unpaired_msa"]["raw"] if feat else ""
            p_raw = feat["paired_msa"]["raw"] if feat else ""
            u_sha = feat["unpaired_msa"]["sha256"] if (feat and u_raw) else None
            p_sha = feat["paired_msa"]["sha256"] if (feat and p_raw) else None
            tmpls = [
                {
                    "mmcif": t["mmcif"],
                    "queryIndices": list(t["query_indices"]),
                    "templateIndices": list(t["template_indices"]),
                }
                for t in (feat["templates"] if feat else ())
            ]
            if ptype == "protein":
                body["unpairedMsa"] = u_raw
                body["pairedMsa"] = p_raw
                body["templates"] = tmpls
                mods = _extract_non_canonical_mods(inst)
                if mods:
                    body["modifications"] = [{"ptmType": m["ccd"], "ptmPosition": m["position"]} for m in mods]
                for lk in inst.get("covalent_links") or ():
                    bond, berr = _resolve_link_bond(inst, lk)
                    if berr:
                        return {"status": "UNSUPPORTED", "backend": "af3", "feature": berr, "instance": iid, "reason": berr}
                    if bond is not None:
                        p1, a1, p2, a2 = bond
                        bonded_atom_pairs.append([[cid, p1, a1], [cid, p2, a2]])
            elif ptype == "rna":
                body["unpairedMsa"] = u_raw
            af3_seqs.append({ptype: body})
            has_any_feat = bool(u_sha or p_sha or tmpls)
            u_stat = feat["unpaired_msa"]["status"] if feat else "not_provided"
            p_stat = feat["paired_msa"]["status"] if feat else "not_provided"
            ledger.append(
                {
                    "instance_id": iid,
                    "chain_id": cid,
                    "polymer_type": ptype,
                    "requested": has_any_feat,
                    "supplied_or_converted": has_any_feat,
                    "unpaired_status": u_stat,
                    "paired_status": p_stat,
                    "unpaired_sha256": u_sha,
                    "paired_sha256": p_sha,
                    "templates_content_sha256": feat["templates_content_sha256"] if (feat and tmpls) else None,
                    "template_count": len(tmpls),
                    "echoed": False,
                    "consumption_status": "unknown" if has_any_feat else ("explicit_empty" if u_stat == "explicit_empty" else "not_requested"),
                    "evidence_ref": None,
                }
            )
        req_doc: dict[str, Any] = {
            "name": name,
            "modelSeeds": list(seeds),
            "sequences": af3_seqs,
            "dialect": "alphafold3",
            "version": 1,
        }
        if bonded_atom_pairs:
            req_doc["bondedAtomPairs"] = bonded_atom_pairs
        return {
            "status": "OK",
            "backend": "af3",
            "request": req_doc,
            "request_sha256": _canon_sha256(req_doc),
            "effective_seeds": list(seeds),
            "sidecars": {},
            "feature_ledger": ledger,
        }

    if b in ("af2", "colabfold"):
        # Stock AF2 explicitly refuses D-AA, non-canonical, non-protein, and non-head-to-tail covalent bonds!
        chain_entries: list[tuple[str, str, str, bool]] = []
        templates_out: list[dict[str, Any]] = []
        ledger = []
        for inst in instances:
            iid, cid = inst["instance_id"], inst["chain_id"]
            if inst["entity_kind"] != "polymer" or inst["polymer_type"] != "protein":
                return {
                    "status": "UNSUPPORTED",
                    "backend": "af2",
                    "feature": f"non_protein:{inst['entity_kind']}:{inst.get('polymer_type')}",
                    "instance": iid,
                    "reason": f"stock AF2 cannot model {inst['entity_kind']}/{inst.get('polymer_type')} on {cid}",
                }
            if inst["chirality"] in ("D", "MIXED") or _extract_non_canonical_mods(inst):
                return {
                    "status": "UNSUPPORTED",
                    "backend": "af2",
                    "feature": f"d_aa_or_non_canonical:{inst['chirality']}",
                    "instance": iid,
                    "reason": f"stock AF2 refuses D-AA/non-canonical residues on {cid} (never proxies D->L)",
                }
            if any(ch not in _CANONICAL_AA for ch in inst["sequence"]):
                return {
                    "status": "UNSUPPORTED",
                    "backend": "af2",
                    "feature": "non_canonical_residue",
                    "instance": iid,
                    "reason": f"stock AF2 refuses non-canonical amino acid on {cid}",
                }
            is_cyclic_ht = False
            for lk in inst["covalent_links"]:
                chem = str(lk.get("chemistry") or "linear").lower()
                if chem == "head_to_tail_amide":
                    is_cyclic_ht = True
                elif chem not in ("linear", "none", ""):
                    return {
                        "status": "UNSUPPORTED",
                        "backend": "af2",
                        "feature": f"covalent_bond:{chem}",
                        "instance": iid,
                        "reason": f"stock AF2 does not support covalent chemistry {chem!r} on {cid}",
                    }
            mrec = matched.get(iid) or {}
            feat = mrec.get("feature")
            u_raw = feat["unpaired_msa"]["raw"] if (feat and feat["unpaired_msa"]["raw"]) else ""
            u_sha = feat["unpaired_msa"]["sha256"] if (feat and u_raw) else None
            chain_entries.append((cid, inst["sequence"], u_raw or f">{cid}\n{inst['sequence']}\n", is_cyclic_ht))
            t_list = list(feat["templates"]) if feat else []
            for t in t_list:
                templates_out.append({"chain_id": cid, "mmcif_sha256": t["mmcif_sha256"], "query_indices": t["query_indices"], "template_indices": t["template_indices"]})
            has_any_feat = bool(u_sha or t_list)
            u_stat = feat["unpaired_msa"]["status"] if feat else "not_provided"
            ledger.append(
                {
                    "instance_id": iid,
                    "chain_id": cid,
                    "polymer_type": "protein",
                    "msa_origin": msa_origin if has_any_feat else "single_sequence",
                    "requested": has_any_feat,
                    "supplied_or_converted": has_any_feat,
                    "unpaired_status": u_stat,
                    "paired_status": "not_provided",
                    "unpaired_sha256": u_sha,
                    "paired_sha256": None,
                    "templates_content_sha256": feat["templates_content_sha256"] if (feat and t_list) else None,
                    "template_count": len(t_list),
                    "echoed": False,
                    "consumption_status": "unknown" if has_any_feat else ("explicit_empty" if u_stat == "explicit_empty" else "not_requested"),
                    "evidence_ref": None,
                }
            )
        complex_a3m = _build_colabfold_complex_a3m([(c, s, a) for c, s, a, _ in chain_entries])
        stoich = validate_a3m_stoichiometry(complex_a3m, [(cid, seq) for cid, seq, _, _ in chain_entries])
        if not stoich["valid"]:
            raise ValueError(f"colabfold_stoichiometry_failed:{stoich['errors']}")
        req_doc = {
            "name": name,
            "backend": "colabfold_af2",
            "random_seed": int(seeds[0]),
            "num_seeds": len(seeds),
            "seeds": list(seeds),
            "msa_origin": msa_origin,
            "chains": [{"chain_id": cid, "sequence": seq, "cyclic_offset": cyc} for cid, seq, _, cyc in chain_entries],
            "templates": templates_out,
            "a3m_sha256": _sha256_text(complex_a3m),
            "stoichiometry": stoich,
        }
        return {
            "status": "OK",
            "backend": "af2",
            "request": req_doc,
            "request_sha256": _canon_sha256(req_doc),
            "effective_seeds": list(seeds),
            "sidecars": {"complex.a3m": complex_a3m},
            "feature_ledger": ledger,
        }

    if b == "protenix":
        any_msa = any(
            (matched.get(i["instance_id"]) or {}).get("feature") is not None
            and (
                matched[i["instance_id"]]["feature"]["unpaired_msa"]["status"] in ("hits", "query_only")
                or matched[i["instance_id"]]["feature"]["paired_msa"]["status"] in ("hits", "query_only")
            )
            for i in instances
            if i["entity_kind"] == "polymer"
        )
        eff_use_msa = bool(any_msa if use_msa is None else use_msa)
        if use_rna_msa and not eff_use_msa:
            raise ValueError("protenix_flag_conflict:use_rna_msa=true requires use_msa=true")
        any_tmpl = any(
            (matched.get(i["instance_id"]) or {}).get("feature") is not None
            and bool(matched[i["instance_id"]]["feature"]["templates"])
            for i in instances
            if i["entity_kind"] == "polymer"
        )
        eff_use_tmpl = bool(any_tmpl if use_template is None else use_template)

        ptx_seqs: list[dict[str, Any]] = []
        covalent_bonds: list[dict[str, Any]] = []
        sidecars: dict[str, str] = {}
        ledger = []
        for inst in instances:
            iid, cid = inst["instance_id"], inst["chain_id"]
            if inst["entity_kind"] == "ligand":
                if inst["smiles"]:
                    ptx_seqs.append({"ligand": {"id": [cid], "ligand": inst["smiles"], "count": 1}})
                else:
                    ptx_seqs.append({"ligand": {"id": [cid], "ligand": "CCD_" + "_".join(inst["ccd_codes"]), "count": 1}})
                continue
            ptype = inst["polymer_type"]
            key = {"protein": "proteinChain", "rna": "rnaSequence", "dna": "dnaSequence"}[ptype]
            body: dict[str, Any] = {"id": [cid], "sequence": inst["sequence"], "count": 1}
            if ptype == "protein":
                mods = _extract_non_canonical_mods(inst)
                if mods:
                    body["modifications"] = [{"ptmPosition": m["position"], "ptmType": f"CCD_{m['ccd']}"} for m in mods]
            mrec = matched.get(iid) or {}
            feat = mrec.get("feature")
            u_sha = None
            p_sha = None
            if eff_use_msa and feat:
                # Per-instance sidecars ONLY — NEVER broadcast chain 1's MSA to all chains!
                u_raw = feat["unpaired_msa"]["raw"]
                p_raw = feat["paired_msa"]["raw"]
                if u_raw:
                    uname = f"msa/{cid}_unpaired.a3m"
                    sidecars[uname] = u_raw
                    body["unpairedMsaPath"] = uname
                    u_sha = feat["unpaired_msa"]["sha256"]
                if p_raw:
                    pname = f"msa/{cid}_paired.a3m"
                    sidecars[pname] = p_raw
                    body["pairedMsaPath"] = pname
                    p_sha = feat["paired_msa"]["sha256"]
            t_count = 0
            if eff_use_tmpl and feat and feat["templates"]:
                tname = f"templates/{cid}_templates.json"
                sidecars[tname] = json.dumps(feat["templates"], sort_keys=True)
                body["templatePath"] = tname
                t_count = len(feat["templates"])
            entity_idx_1based = len(ptx_seqs) + 1
            ptx_seqs.append({key: body})
            if ptype == "protein":
                for lk in inst.get("covalent_links") or ():
                    bond, berr = _resolve_link_bond(inst, lk)
                    if berr:
                        return {"status": "UNSUPPORTED", "backend": "protenix", "feature": berr, "instance": iid, "reason": berr}
                    if bond is not None:
                        p1, a1, p2, a2 = bond
                        covalent_bonds.append({
                            "entity1": entity_idx_1based, "copy1": 1, "position1": p1, "atom1": a1,
                            "entity2": entity_idx_1based, "copy2": 1, "position2": p2, "atom2": a2,
                        })
            has_any_feat = bool(u_sha or p_sha or t_count > 0)
            u_stat = feat["unpaired_msa"]["status"] if feat else "not_provided"
            p_stat = feat["paired_msa"]["status"] if feat else "not_provided"
            ledger.append(
                {
                    "instance_id": iid,
                    "chain_id": cid,
                    "polymer_type": ptype,
                    "requested": has_any_feat,
                    "supplied_or_converted": has_any_feat,
                    "unpaired_msa_path": body.get("unpairedMsaPath"),
                    "paired_msa_path": body.get("pairedMsaPath"),
                    "template_path": body.get("templatePath"),
                    "unpaired_status": u_stat,
                    "paired_status": p_stat,
                    "unpaired_sha256": u_sha,
                    "paired_sha256": p_sha,
                    "templates_content_sha256": feat["templates_content_sha256"] if (feat and t_count > 0) else None,
                    "template_count": t_count,
                    "echoed": False,
                    "consumption_status": "unknown" if has_any_feat else ("explicit_empty" if u_stat == "explicit_empty" else "not_requested"),
                    "evidence_ref": None,
                }
            )
        req_entry: dict[str, Any] = {"name": name, "sequences": ptx_seqs}
        if covalent_bonds:
            req_entry["covalent_bonds"] = covalent_bonds
        req_list = [req_entry]
        flags = {"use_msa": eff_use_msa, "use_rna_msa": bool(use_rna_msa), "use_template": eff_use_tmpl, "seeds": list(seeds)}
        return {
            "status": "OK",
            "backend": "protenix",
            "request": req_list,
            "flags": flags,
            "request_sha256": _canon_sha256({"request": req_list, "flags": flags}),
            "effective_seeds": list(seeds),
            "sidecars": sidecars,
            "feature_ledger": ledger,
        }

    if b in ("boltz2", "boltz"):
        b_seqs: list[dict[str, Any]] = []
        constraints: list[dict[str, Any]] = []
        ledger = []
        for inst in instances:
            iid, cid = inst["instance_id"], inst["chain_id"]
            if inst["entity_kind"] == "ligand":
                b_seqs.append({"ligand": {"id": cid, **({"smiles": inst["smiles"]} if inst["smiles"] else {"ccd": inst["ccd_codes"][0]})}})
                continue
            ptype = inst["polymer_type"]
            entry: dict[str, Any] = {"id": cid, "sequence": inst["sequence"]}
            if ptype == "protein":
                entry["msa"] = "empty"
                mods = _extract_non_canonical_mods(inst)
                if mods:
                    entry["modifications"] = mods
                for lk in inst.get("covalent_links") or ():
                    chem = str(lk.get("chemistry") or "linear").strip().lower()
                    if chem == "head_to_tail_amide":
                        entry["cyclic"] = True
                    elif chem not in ("linear", "none", ""):
                        bond, berr = _resolve_link_bond(inst, lk)
                        if berr:
                            return {"status": "UNSUPPORTED", "backend": "boltz2", "feature": berr, "instance": iid, "reason": berr}
                        if bond is not None:
                            p1, a1, p2, a2 = bond
                            constraints.append({"bond": {"atom1": [cid, p1, a1], "atom2": [cid, p2, a2]}})
            b_seqs.append({ptype: entry})
            ledger.append(
                {
                    "instance_id": iid,
                    "chain_id": cid,
                    "polymer_type": ptype,
                    "requested": False,
                    "supplied_or_converted": False,
                    "unpaired_status": "explicit_empty",
                    "paired_status": "explicit_empty",
                    "unpaired_sha256": None,
                    "paired_sha256": None,
                    "templates_content_sha256": None,
                    "template_count": 0,
                    "echoed": False,
                    "consumption_status": "explicit_empty",
                    "evidence_ref": None,
                }
            )
        req_doc = {"version": 1, "name": name, "sequences": b_seqs}
        if constraints:
            req_doc["constraints"] = constraints
        return {
            "status": "OK",
            "backend": "boltz2",
            "request": req_doc,
            "request_sha256": _canon_sha256(req_doc),
            "effective_seeds": list(seeds),
            "sidecars": {},
            "feature_ledger": ledger,
        }

    raise ValueError(f"unsupported folding backend: {backend!r}")


def audit_feature_consumption(
    rendered: Mapping[str, Any],
    backend_receipt: Mapping[str, Any],
) -> dict[str, Any]:
    """Audit per-instance `requested -> supplied/converted -> echoed -> consumed | unknown`.

    Strict scientific rule:
      - Echoed request JSON, total depth, or boolean switch flags alone NEVER prove consumption!
      - Explicit empty / unrequested MSA NEVER becomes `consumed=True`!
      - ONLY verifiable per-instance backend feature-read receipts matching EVERY requested feature
        (`unpaired_sha256`, `paired_sha256`, `templates_content_sha256`) with explicit `*_actually_loaded=True`
        and an `evidence_ref` promote status to `consumed`.
    """
    backend = str(rendered.get("backend") or "")
    errors: list[str] = []

    # 1. Verify echoed seeds (catches af3_fold.py fake seed immediately!)
    req_seeds = [int(s) for s in (rendered.get("effective_seeds") or ())]
    echoed_seeds = backend_receipt.get("echoed_model_seeds")
    if echoed_seeds is not None:
        got_seeds = [int(s) for s in echoed_seeds]
        if got_seeds != req_seeds:
            errors.append(f"seed_echo_mismatch:expected={req_seeds},echoed={got_seeds}")
    elif backend == "af3":
        errors.append("missing_echoed_model_seeds")

    # 2. Check per-instance consumption receipts
    echoed_by_chain = dict(backend_receipt.get("echoed_by_chain") or {})
    read_by_chain = dict(backend_receipt.get("feature_read_receipts") or {})
    updated_ledger: list[dict[str, Any]] = []
    all_consumed = True
    any_requested = False

    for row in rendered.get("feature_ledger") or ():
        entry = dict(row)
        cid = entry["chain_id"]
        echo = echoed_by_chain.get(cid)
        if isinstance(echo, Mapping):
            entry["echoed"] = True
        has_u = bool(entry.get("unpaired_sha256"))
        has_p = bool(entry.get("paired_sha256"))
        has_t = int(entry.get("template_count") or 0) > 0
        if entry.get("consumption_status") == "explicit_empty" or (not entry.get("requested") and not (has_u or has_p or has_t)):
            # Explicit empty or unrequested features are NEVER counted as consumed!
            if entry.get("consumption_status") != "explicit_empty":
                entry["consumption_status"] = "not_requested"
            entry["consumed"] = False
            updated_ledger.append(entry)
            continue

        any_requested = True
        if not (has_u or has_p or has_t):
            # Requested flag without any concrete feature digest cannot be proven consumed!
            entry["consumption_status"] = "unknown"
            entry["consumed"] = False
            all_consumed = False
            errors.append(f"no_verifiable_feature_digest:{backend}:{cid}")
            updated_ledger.append(entry)
            continue

        rr = read_by_chain.get(cid)
        if not isinstance(rr, Mapping) or not rr.get("evidence_ref"):
            entry["consumption_status"] = "unknown"
            entry["consumed"] = False
            all_consumed = False
            errors.append(f"consumption_unproven:{backend}:{cid}")
            updated_ledger.append(entry)
            continue

        u_loaded = (
            rr["unpaired_msa_actually_loaded"] is True
            if "unpaired_msa_actually_loaded" in rr
            else rr.get("msa_actually_loaded") is True
        )
        p_loaded = (
            rr["paired_msa_actually_loaded"] is True
            if "paired_msa_actually_loaded" in rr
            else rr.get("msa_actually_loaded") is True
        )
        u_ok = (not has_u) or (rr.get("unpaired_sha256") == entry["unpaired_sha256"] and u_loaded)
        p_ok = (not has_p) or (rr.get("paired_sha256") == entry["paired_sha256"] and p_loaded)
        t_ok = (not has_t) or (
            rr.get("templates_content_sha256") == entry["templates_content_sha256"]
            and rr.get("templates_actually_loaded") is True
        )
        if u_ok and p_ok and t_ok:
            entry["consumption_status"] = "consumed"
            entry["consumed"] = True
            entry["evidence_ref"] = str(rr["evidence_ref"])
        else:
            entry["consumption_status"] = "unknown"
            entry["consumed"] = False
            all_consumed = False
            errors.append(f"feature_digest_mismatch:{backend}:{cid}:u_ok={u_ok},p_ok={p_ok},t_ok={t_ok}")
        updated_ledger.append(entry)

    return {
        "backend": backend,
        "all_consumed_verified": bool(any_requested and all_consumed and not errors),
        "errors": errors,
        "feature_ledger": updated_ledger,
    }


def bridge_prepare_folding(req: Mapping[str, Any]) -> dict[str, Any]:
    """DomainPack bridge entrypoint: (bio.target/1, bio.features/1?) -> bio.folding_plan/1."""
    by_role = {inp["role"]: inp for inp in req.get("inputs") or ()}
    target_doc = json.loads(Path(by_role["target"]["path"]).read_text(encoding="utf-8"))
    target_view = target_doc if target_doc.get("schema") == "gx.bio.target/1" else build_target_view(target_doc, raw_ref=by_role["target"]["ref"])

    features_view = None
    if "features" in by_role:
        fdoc = json.loads(Path(by_role["features"]["path"]).read_text(encoding="utf-8"))
        features_view = fdoc if fdoc.get("schema") == "gx.bio.features/1" else build_features_view(fdoc, raw_ref=by_role["features"]["ref"])

    params = dict(req.get("params") or {})
    backends = list(params.get("backends") or ["af3", "af2", "protenix"])
    seeds = list(params.get("seeds") or [1])
    name = str(params.get("name") or target_view.get("target_id") or "complex")
    prepared = prepare_prediction_input(target_view, features_view=features_view, seeds=seeds, name=name)

    rendered_by_backend: dict[str, Any] = {}
    losses: list[dict[str, Any]] = []
    for b in backends:
        res = render_for_backend(
            prepared,
            b,
            cli_seed=params.get("cli_seed"),
            use_msa=params.get("use_msa"),
            use_rna_msa=bool(params.get("use_rna_msa", False)),
            use_template=params.get("use_template"),
        )
        rendered_by_backend[b] = res
        if res.get("status") == "UNSUPPORTED":
            if len(backends) == 1:
                return res
            losses.append({"backend": b, "status": "UNSUPPORTED", "feature": res["feature"], "instance": res["instance"]})

    plan = {
        "schema": "gx.bio.folding_plan/1",
        "object_type": "bio.folding_plan/1",
        "target_ref": by_role["target"]["ref"],
        "features_ref": by_role["features"]["ref"] if "features" in by_role else None,
        "seeds": seeds,
        "rendered": rendered_by_backend,
    }
    return {
        "outputs": {"folding_plan.json": {"content_json": plan, "media_type": "application/json"}},
        "map_data": {
            "target_ref": by_role["target"]["ref"],
            "features_ref": by_role["features"]["ref"] if "features" in by_role else None,
            "backends": backends,
        },
        "losses": losses,
    }
