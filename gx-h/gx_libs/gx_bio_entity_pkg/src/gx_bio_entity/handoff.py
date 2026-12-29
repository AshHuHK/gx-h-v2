"""Projection-only AF3 / Protenix / Boltz-2 / AF2 request serializers & MSA/template SHA-256 disambiguation.

Design boundary (per G-248 / G-258 / G-261):
  - Serializers ONLY project an already-resolved BoundSelection into native backend payloads.
  - Linear canonical selections produce 100% byte-identical AF3 and Protenix payloads to Step 4B.
  - Cyclic / D-AA / non-canonical selections share the SAME unified `serialize_handoff(...)`:
      * AF3: HighFold4-compatible `userCCD` (`gemmi.cif` OXT/HXT-stripped) + multi-CCD `ccdCodes` + `bondedAtomPairs`.
      * Protenix: `proteinChain` + explicit `covalent_bonds` (+ `modifications` when non-canonical/D-AA present,
        or explicit `skip_reason` when `allow_non_canonical=False`).
      * Boltz-2: native schema v1 (`cyclic: true/false`, `modifications`, `constraints.bond`), plus explicit
        same-sequence entity-merge collision refusal.
      * AF2 (stock): explicit `skip_reason` on D-AA/non-canonical or unsupported covalent chemistry — NEVER silent proxy!
  - If any required bound entity is missing, contradicted, unverified (except legacy UNL+SMILES when explicitly bound),
    or unsupported by a backend, return `(None, skip_reason, ...)`.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .ccd_chem import build_dehydrated_ccd_block
from .select import BoundEntity, BoundSelection
from .topology import CovalentLinkSpec, KNOWN_CYCLIC_CHEMISTRIES

_GENERIC_LIGAND_COMPS = frozenset({"UNL", "LIG", "UNK", "DRG", "MOL", "INH", "SUB", "HET"})
_PROTENIX_ION_CODES = frozenset({"MG", "ZN", "CA", "NA", "K", "FE", "FE2", "MN", "CU", "CO", "NI", "CL", "BR", "IOD"})
_PROTENIX_PROT_MAP = {"X": "UNK"}
_PROTENIX_RNA_MAP = {"N": "N", "X": "N"}
_PROTENIX_DNA_MAP = {"N": "DN", "X": "DN"}


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _a3m_depth(text: str | None) -> int:
    if not text:
        return 0
    return sum(1 for line in str(text).splitlines() if line.startswith(">"))


def _a3m_query_sequence(text: str | None) -> str | None:
    if not text:
        return None
    seen = False
    parts: list[str] = []
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if seen:
                break
            seen = True
            continue
        if seen:
            parts.append("".join(ch for ch in line if ch.isalpha() and ch.isupper()))
    seq = "".join(parts).strip().upper()
    return seq or None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "design").strip()).strip("_")
    return cleaned or "design"


def _classify_msa_status(body: Mapping[str, Any], field: str, depth: int) -> str:
    if field not in body or body.get(field) is None:
        return "not_provided"
    val = str(body.get(field) or "")
    if not val.strip():
        return "explicit_empty"
    if depth > 1:
        return "hits"
    if depth == 1:
        return "query_only"
    return "unknown"


def load_af3_search_json(source: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    """Decode an AF3 search `data.json` from Path/str or Mapping and index it strictly."""
    if isinstance(source, Mapping):
        return index_af3_search(source)
    if isinstance(source, (str, Path)):
        p = Path(source)
        doc = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping):
            raise TypeError(f"AF3 search data.json at {p} must decode to a JSON object, got {type(doc).__name__}")
        return index_af3_search(doc)
    raise TypeError(f"load_af3_search_json expects Mapping or Path/str, got {type(source).__name__}")


def index_af3_search(data_json: Mapping[str, Any] | None) -> dict[str, Any]:
    """Index an AF3 search `data.json` by chain_id and sequence with strict type & duplicate checks."""
    by_chain: dict[str, dict[str, Any]] = {}
    by_sequence: dict[str, list[dict[str, Any]]] = {}
    if data_json is None:
        return {"by_chain": by_chain, "by_sequence": by_sequence}
    if not isinstance(data_json, Mapping):
        raise TypeError(
            f"index_af3_search requires a decoded Mapping (got {type(data_json).__name__}); "
            "never pass a raw Path/str silently — decode JSON first or use load_af3_search_json()"
        )

    for entry_idx, item in enumerate(data_json.get("sequences") or ()):
        if not isinstance(item, Mapping):
            continue
        for key in ("protein", "rna", "dna"):
            body = item.get(key)
            if not isinstance(body, Mapping):
                continue
            seq = str(body.get("sequence") or "").strip().upper()
            if not seq:
                continue
            raw_ids = body.get("id")
            cids = [str(c).strip() for c in (raw_ids if isinstance(raw_ids, list) else [raw_ids]) if str(c or "").strip()]
            if not cids:
                raise ValueError(f"AF3 search sequences[{entry_idx}].{key} is missing chain id(s)")
            unpaired = str(body.get("unpairedMsa") or "")
            paired = str(body.get("pairedMsa") or "")
            templates = list(body.get("templates") or [])
            u_depth = _a3m_depth(unpaired)
            p_depth = _a3m_depth(paired)
            u_query_seq = _a3m_query_sequence(unpaired) if unpaired.strip() else None
            p_query_seq = _a3m_query_sequence(paired) if paired.strip() else None
            u_matches = (u_query_seq == seq) if unpaired.strip() else True
            p_matches = (p_query_seq == seq) if paired.strip() else True
            query_matches = bool(u_matches and p_matches)
            query_seq = u_query_seq or p_query_seq
            rec = {
                "polymer_type": key,
                "sequence": seq,
                "copies": len(cids),
                "paired_group": list(cids),
                "unpairedMsa": unpaired,
                "pairedMsa": paired,
                "templates": templates,
                "unpaired_depth": u_depth,
                "paired_depth": p_depth,
                "unpaired_status": _classify_msa_status(body, "unpairedMsa", u_depth),
                "paired_status": _classify_msa_status(body, "pairedMsa", p_depth),
                "template_count": len(templates),
                "unpaired_sha256": hashlib.sha256(unpaired.encode("utf-8")).hexdigest() if unpaired else None,
                "paired_sha256": hashlib.sha256(paired.encode("utf-8")).hexdigest() if paired else None,
                "templates_content_sha256": _sha256_canonical(templates),
                "query_matches_sequence": query_matches,
                "a3m_query_sequence": query_seq,
            }
            for cid in cids:
                if cid in by_chain:
                    raise ValueError(f"duplicate chain_id {cid!r} in AF3 search data.json")
                entry = {**rec, "chain_id": cid}
                by_chain[cid] = entry
                by_sequence.setdefault(seq, []).append(entry)
    return {"by_chain": by_chain, "by_sequence": by_sequence}


def lookup_msa_template(
    msa_index: Mapping[str, Any] | None,
    *,
    chain_id: str,
    source_chain_id: str | None = None,
    sequence: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Lookup verified MSA/template for one chain with strict query-match and template-content disambiguation."""
    seq = str(sequence or "").strip().upper()
    accounting: dict[str, Any] = {
        "chain_id": chain_id,
        "source_chain_id": source_chain_id or chain_id,
        "supplied": False,
        "converted": False,
        "model_actually_read": "unknown",
        "match_mode": "none",
        "unpaired_depth": 0,
        "paired_depth": 0,
        "template_count": 0,
    }
    if not isinstance(msa_index, Mapping) or not seq:
        return None, accounting

    by_chain = msa_index.get("by_chain") or {}
    by_sequence = msa_index.get("by_sequence") or {}

    for mode, key in (("exact_chain_id", chain_id), ("source_chain_id", source_chain_id or "")):
        if key and key in by_chain:
            cand = by_chain[key]
            if cand["sequence"] != seq:
                accounting.update(supplied=True, match_mode=f"{mode}_sequence_mismatch")
                return None, accounting
            if not cand["query_matches_sequence"]:
                accounting.update(supplied=True, match_mode="a3m_query_mismatch")
                return None, accounting
            accounting.update(
                supplied=True,
                converted=True,
                match_mode=mode,
                unpaired_depth=cand["unpaired_depth"],
                paired_depth=cand["paired_depth"],
                template_count=cand["template_count"],
                templates_content_sha256=cand["templates_content_sha256"],
            )
            return cand, accounting

    seq_cands = [c for c in (by_sequence.get(seq) or ()) if c.get("query_matches_sequence")]
    if not seq_cands:
        raw_cands = by_sequence.get(seq) or ()
        if raw_cands:
            accounting.update(supplied=True, match_mode="a3m_query_mismatch")
        return None, accounting

    fingerprints = {
        (c.get("unpaired_sha256"), c.get("paired_sha256"), c.get("templates_content_sha256"))
        for c in seq_cands
    }
    if len(fingerprints) > 1:
        accounting.update(supplied=True, converted=False, match_mode="ambiguous_same_sequence_different_features")
        return None, accounting

    chosen = seq_cands[0]
    accounting.update(
        supplied=True,
        converted=True,
        match_mode="unambiguous_sequence_fallback",
        unpaired_depth=chosen["unpaired_depth"],
        paired_depth=chosen["paired_depth"],
        template_count=chosen["template_count"],
        templates_content_sha256=chosen["templates_content_sha256"],
    )
    return chosen, accounting


def _allow_unverified_ligand_for_serialization(ent: BoundEntity) -> bool:
    """Preserve legacy UNL + explicitly bound SMILES contract while still rejecting contradictions."""
    return (
        ent.entity_kind == "ligand"
        and ent.identity_status == "unverified"
        and bool(ent.smiles)
        and ent.instance is not None
        and ent.instance.comp_id.upper() in _GENERIC_LIGAND_COMPS
    )


def _resolve_closure_bond_1based(
    ent: BoundEntity,
    link_spec: CovalentLinkSpec,
) -> tuple[tuple[int, str, int, str] | None, str | None]:
    """Resolve 1-based `(pos1, atom1, pos2, atom2)` for a covalent closure on a polymer BoundEntity."""
    chem = str(link_spec.chemistry or "linear").strip().lower()
    if chem in ("linear", "none", ""):
        return None, None
    if chem not in KNOWN_CYCLIC_CHEMISTRIES:
        return None, f"unsupported_closure_chemistry:{chem}"
    inst = ent.instance
    if inst is None or inst.length < 2:
        return None, f"insufficient_residues_for_closure:{ent.output_chain_id}"
    n = inst.length
    if chem == "head_to_tail_amide":
        return (n, "C", 1, "N"), None
    if link_spec.endpoint1 is not None and link_spec.endpoint2 is not None:
        if link_spec.endpoint_indexing == "auth_seq_id":
            idx_map = {r.auth_seq_id: i + 1 for i, r in enumerate(inst.residue_details)}
            p1 = idx_map.get(link_spec.endpoint1[0])
            p2 = idx_map.get(link_spec.endpoint2[0])
            if p1 is None or p2 is None:
                return None, f"unresolved_closure_auth_seq_endpoints:{ent.output_chain_id}"
        else:
            p1, p2 = int(link_spec.endpoint1[0]), int(link_spec.endpoint2[0])
            if not (1 <= p1 <= n and 1 <= p2 <= n):
                return None, f"out_of_range_closure_endpoints:{ent.output_chain_id}"
        return (p1, link_spec.endpoint1[1].strip().upper(), p2, link_spec.endpoint2[1].strip().upper()), None
    if chem == "disulfide":
        cys = [i + 1 for i, r in enumerate(inst.residue_details) if r.comp_id in ("CYS", "DCY")]
        if len(cys) == 2:
            return (cys[0], "SG", cys[1], "SG"), None
        return None, f"disulfide_requires_explicit_or_unique_cys_pair:{ent.output_chain_id}:cys={len(cys)}"
    return None, f"{chem}_requires_explicit_endpoints:{ent.output_chain_id}"


def _entity_has_non_canonical(ent: BoundEntity) -> bool:
    return bool(ent.instance is not None and ent.entity_kind == "polymer" and ent.instance.has_non_canonical_residues)


def _entity_non_canonical_mods(ent: BoundEntity) -> list[dict[str, Any]]:
    if ent.instance is None or ent.entity_kind != "polymer":
        return []
    return [
        {"position": idx + 1, "ccd": rd.comp_id}
        for idx, rd in enumerate(ent.instance.residue_details)
        if rd.is_non_canonical
    ]


def _normalize_links_map(
    selection: BoundSelection,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None,
) -> dict[str, CovalentLinkSpec]:
    if covalent_links is None:
        return {}
    if isinstance(covalent_links, CovalentLinkSpec):
        if covalent_links.chemistry in ("linear", "none", ""):
            return {}
        binders = selection.binders()
        if not binders:
            return {}
        return {binders[0].output_chain_id: covalent_links}
    return {
        str(k).strip(): v
        for k, v in covalent_links.items()
        if isinstance(v, CovalentLinkSpec) and v.chemistry not in ("linear", "none", "")
    }


def serialize_af3_request(
    selection: BoundSelection,
    *,
    name: str,
    seed: int = 1,
    seeds: Sequence[int] | None = None,
    msa_index: Mapping[str, Any] | None = None,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
    ccd_mirror: str | Path | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
    """Project BoundSelection into an AlphaFold 3 dialect v1 request + per-chain MSA accounting.

    Linear canonical selections preserve exact Step 4B byte output; cyclic or D-AA/non-canonical
    peptides use structured `gemmi.cif` dehydrated `userCCD` + multi-CCD `bondedAtomPairs`.
    """
    if not selection.entities:
        return None, "empty_selection", []
    if selection.bundle.non_finite_atom_count > 0:
        return None, f"af3_non_finite_atoms:{selection.bundle.non_finite_atom_count}", []
    if seeds is not None:
        model_seeds = [int(s) for s in seeds]
        if not model_seeds or len(set(model_seeds)) != len(model_seeds):
            return None, "af3_invalid_model_seeds", []
    else:
        model_seeds = [int(seed)]

    links_map = _normalize_links_map(selection, covalent_links)
    af3_sequences: list[dict[str, Any]] = []
    msa_accounting: list[dict[str, Any]] = []
    bonded_atom_pairs: list[list[list[Any]]] = []
    dehydrated_blocks: dict[str, tuple[str, str]] = {}
    seen_ids: set[str] = set()

    for ent in selection.entities:
        cid = ent.output_chain_id
        if not cid:
            return None, "missing_chain_id", msa_accounting
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}", msa_accounting
        seen_ids.add(cid)

        if ent.entity_kind == "missing" or (ent.instance is None and not ent.auto_generated_complement):
            return None, f"af3_missing_required_entity:{cid}:{ent.identity_detail or 'missing'}", msa_accounting
        if ent.identity_status == "contradicted":
            return None, f"af3_coordinate_mismatch:{cid}:{ent.identity_detail or 'contradicted'}", msa_accounting
        if ent.identity_status == "unverified" and not _allow_unverified_ligand_for_serialization(ent):
            return None, f"af3_identity_unverified:{cid}:{ent.identity_detail or 'unverified'}", msa_accounting

        if ent.entity_kind == "ligand":
            if ent.ccd_codes and ent.smiles:
                return None, f"af3_ligand_both_ccd_and_smiles:{cid}", msa_accounting
            if ent.smiles:
                af3_sequences.append({"ligand": {"id": cid, "smiles": ent.smiles}})
                continue
            if not ent.ccd_codes:
                return None, f"af3_missing_ligand_identity:{cid}", msa_accounting
            for code in ent.ccd_codes:
                if code in _GENERIC_LIGAND_COMPS:
                    return None, f"af3_generic_ligand_without_smiles:{cid}:{code}", msa_accounting
            af3_sequences.append({"ligand": {"id": cid, "ccdCodes": list(ent.ccd_codes)}})
            continue

        ptype = ent.polymer_type
        if ptype not in ("protein", "rna", "dna") or not ent.sequence:
            return None, f"af3_unsupported_polymer:{cid}:{ptype}", msa_accounting

        link_spec = links_map.get(cid)
        needs_multi_ccd = ptype == "protein" and (link_spec is not None or _entity_has_non_canonical(ent))
        if needs_multi_ccd:
            if ccd_mirror is None or not Path(ccd_mirror).is_dir():
                return None, f"af3_missing_ccd_mirror_for_cyclic_or_non_canonical:{cid}", msa_accounting
            if ent.instance is None or not ent.instance.comp_ids:
                return None, f"af3_missing_residue_comp_ids:{cid}", msa_accounting
            base_ccds = list(ent.instance.comp_ids)
            L = len(base_ccds)
            chem = link_spec.chemistry if link_spec else "linear"
            head_tail_closed = chem == "head_to_tail_amide"
            ccd_codes: list[str] = []
            for pos, comp in enumerate(base_ccds, start=1):
                if head_tail_closed or pos < L:
                    if comp not in dehydrated_blocks:
                        try:
                            dehydrated_blocks[comp] = build_dehydrated_ccd_block(ccd_mirror, comp)
                        except (FileNotFoundError, ValueError) as exc:
                            return None, f"af3_ccd_dehydration_failed:{comp}:{exc}", msa_accounting
                    ccd_codes.append(dehydrated_blocks[comp][0])
                else:
                    ccd_codes.append(comp)
            for i in range(1, L):
                bonded_atom_pairs.append([[cid, i, "C"], [cid, i + 1, "N"]])
            if link_spec is not None:
                bond, err = _resolve_closure_bond_1based(ent, link_spec)
                if err:
                    return None, f"af3_{err}", msa_accounting
                if bond is not None:
                    p1, a1, p2, a2 = bond
                    bonded_atom_pairs.append([[cid, p1, a1], [cid, p2, a2]])
            af3_sequences.append({"ligand": {"id": cid, "ccdCodes": ccd_codes}})
            continue

        feat, acc = lookup_msa_template(
            msa_index,
            chain_id=cid,
            source_chain_id=ent.source_auth_asym_id,
            sequence=ent.sequence,
        )
        msa_accounting.append(acc)
        entry_body: dict[str, Any] = {"id": cid, "sequence": ent.sequence}
        if ptype == "protein":
            entry_body["unpairedMsa"] = feat["unpairedMsa"] if feat else ""
            entry_body["pairedMsa"] = feat["pairedMsa"] if feat else ""
            entry_body["templates"] = list(feat["templates"]) if feat else []
        elif ptype == "rna":
            entry_body["unpairedMsa"] = feat["unpairedMsa"] if feat else ""
        af3_sequences.append({ptype: entry_body})

    req: dict[str, Any] = {
        "name": _safe_name(name),
        "modelSeeds": model_seeds,
        "sequences": af3_sequences,
        "dialect": "alphafold3",
        "version": 1,
    }
    if bonded_atom_pairs:
        req["bondedAtomPairs"] = bonded_atom_pairs
    if dehydrated_blocks:
        req["userCCD"] = "\n".join(blk for _, blk in dehydrated_blocks.values())
    return req, None, msa_accounting


def serialize_protenix_request(
    selection: BoundSelection,
    *,
    name: str,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
    allow_non_canonical_modifications: bool = True,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Project BoundSelection into a Protenix native request list.

    Linear canonical selections produce exact Step 4B byte output; cyclic peptides emit
    `covalent_bonds` (1-based entity/copy/position/atom) and optional `modifications`.
    """
    if not selection.entities:
        return None, "empty_selection"
    if selection.bundle.non_finite_atom_count > 0:
        return None, f"protenix_non_finite_atoms:{selection.bundle.non_finite_atom_count}"

    links_map = _normalize_links_map(selection, covalent_links)
    ptx_sequences: list[dict[str, Any]] = []
    covalent_bonds: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for ent in selection.entities:
        cid = ent.output_chain_id
        if not cid:
            return None, "missing_chain_id"
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}"
        seen_ids.add(cid)

        if ent.entity_kind == "missing" or (ent.instance is None and not ent.auto_generated_complement):
            return None, f"protenix_missing_required_entity:{cid}:{ent.identity_detail or 'missing'}"
        if ent.identity_status == "contradicted":
            return None, f"protenix_coordinate_mismatch:{cid}:{ent.identity_detail or 'contradicted'}"
        if ent.identity_status == "unverified" and not _allow_unverified_ligand_for_serialization(ent):
            return None, f"protenix_identity_unverified:{cid}:{ent.identity_detail or 'unverified'}"

        if ent.entity_kind == "ligand":
            if ent.ccd_codes and ent.smiles:
                return None, f"protenix_ligand_both_ccd_and_smiles:{cid}"
            if ent.smiles:
                if ent.smiles.startswith(("CCD_", "FILE_")):
                    return None, f"protenix_ambiguous_smiles_prefix:{cid}"
                ptx_sequences.append({"ligand": {"id": [cid], "ligand": ent.smiles, "count": 1}})
                continue
            if not ent.ccd_codes:
                return None, f"protenix_missing_ligand_identity:{cid}"
            for code in ent.ccd_codes:
                if code in _GENERIC_LIGAND_COMPS:
                    return None, f"protenix_generic_ligand_without_smiles:{cid}:{code}"
            if len(ent.ccd_codes) == 1 and ent.ccd_codes[0] in _PROTENIX_ION_CODES:
                ptx_sequences.append({"ion": {"id": [cid], "ion": ent.ccd_codes[0], "count": 1}})
            else:
                ptx_sequences.append({"ligand": {"id": [cid], "ligand": "CCD_" + "_".join(ent.ccd_codes), "count": 1}})
            continue

        ptype = ent.polymer_type
        if ptype == "protein":
            key, seq_out = "proteinChain", ent.sequence
        elif ptype == "rna":
            key, seq_out = "rnaSequence", ent.sequence
        elif ptype == "dna":
            key, seq_out = "dnaSequence", ent.sequence
        else:
            return None, f"protenix_unsupported_polymer:{cid}:{ptype}"
        if not seq_out:
            return None, f"protenix_empty_sequence:{cid}"

        body: dict[str, Any] = {"id": [cid], "sequence": seq_out, "count": 1}
        if ptype == "protein" and _entity_has_non_canonical(ent):
            mods = _entity_non_canonical_mods(ent)
            if not allow_non_canonical_modifications:
                bad = ",".join(sorted({m["ccd"] for m in mods}))
                return None, f"protenix_unsupported_d_aa_or_non_canonical:{cid}:{bad}"
            # Protenix's json_parser maps sequence letters via PROTEIN_1to3 before applying CCD modifications;
            # substitute any non-20-letter placeholder (e.g. 'X') at modified positions with 'A' so CCD override succeeds.
            seq_chars = list(seq_out)
            for m in mods:
                idx0 = int(m["position"]) - 1
                if 0 <= idx0 < len(seq_chars) and seq_chars[idx0] not in "ACDEFGHIKLMNPQRSTVWY":
                    seq_chars[idx0] = "A"
            body["sequence"] = "".join(seq_chars)
            body["modifications"] = [
                {"ptmPosition": m["position"], "ptmType": f"CCD_{m['ccd']}"}
                for m in mods
            ]
        entity_idx_1based = len(ptx_sequences) + 1
        ptx_sequences.append({key: body})

        link_spec = links_map.get(cid)
        if link_spec is not None:
            bond, err = _resolve_closure_bond_1based(ent, link_spec)
            if err:
                return None, f"protenix_{err}"
            if bond is not None:
                p1, a1, p2, a2 = bond
                covalent_bonds.append({
                    "entity1": entity_idx_1based,
                    "copy1": 1,
                    "position1": p1,
                    "atom1": a1,
                    "entity2": entity_idx_1based,
                    "copy2": 1,
                    "position2": p2,
                    "atom2": a2,
                })

    req_obj: dict[str, Any] = {"name": _safe_name(name), "sequences": ptx_sequences}
    if covalent_bonds:
        req_obj["covalent_bonds"] = covalent_bonds
    return [req_obj], None


def serialize_boltz2_request(
    selection: BoundSelection,
    *,
    name: str,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Project BoundSelection into a Boltz-2 schema v1 request dict (cyclic, modifications, constraints)."""
    if not selection.entities:
        return None, "empty_selection"
    if selection.bundle.non_finite_atom_count > 0:
        return None, f"boltz2_non_finite_atoms:{selection.bundle.non_finite_atom_count}"

    links_map = _normalize_links_map(selection, covalent_links)
    sequences: list[dict[str, Any]] = []
    constraints: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seq_sigs: dict[tuple[str, str], list[tuple[str, tuple[tuple[int, str], ...], bool]]] = {}

    for ent in selection.entities:
        cid = ent.output_chain_id
        if not cid:
            return None, "missing_chain_id"
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}"
        seen_ids.add(cid)

        if ent.entity_kind == "missing" or (ent.instance is None and not ent.auto_generated_complement):
            return None, f"boltz2_missing_required_entity:{cid}:{ent.identity_detail or 'missing'}"
        if ent.identity_status == "contradicted":
            return None, f"boltz2_coordinate_mismatch:{cid}:{ent.identity_detail or 'contradicted'}"
        if ent.identity_status == "unverified" and not _allow_unverified_ligand_for_serialization(ent):
            return None, f"boltz2_identity_unverified:{cid}:{ent.identity_detail or 'unverified'}"

        if ent.entity_kind == "ligand":
            if ent.ccd_codes and ent.smiles:
                return None, f"boltz2_ligand_both_ccd_and_smiles:{cid}"
            if ent.smiles:
                sequences.append({"ligand": {"id": cid, "smiles": ent.smiles}})
            elif ent.ccd_codes:
                if len(ent.ccd_codes) != 1 or ent.ccd_codes[0] in _GENERIC_LIGAND_COMPS:
                    return None, f"boltz2_unsupported_ligand_ccd:{cid}:{ent.ccd_codes}"
                sequences.append({"ligand": {"id": cid, "ccd": ent.ccd_codes[0]}})
            else:
                return None, f"boltz2_missing_ligand_identity:{cid}"
            continue

        ptype = ent.polymer_type
        if ptype not in ("protein", "rna", "dna") or not ent.sequence:
            return None, f"boltz2_unsupported_polymer:{cid}:{ptype}"

        link_spec = links_map.get(cid)
        is_ht_cyclic = bool(link_spec is not None and link_spec.chemistry == "head_to_tail_amide")
        mods = _entity_non_canonical_mods(ent) if ptype == "protein" else []
        mod_sig = tuple((m["position"], m["ccd"]) for m in mods)
        seq_sigs.setdefault((ptype, ent.sequence), []).append((cid, mod_sig, is_ht_cyclic))

        entry: dict[str, Any] = {"id": cid, "sequence": ent.sequence}
        if ptype == "protein":
            entry["msa"] = "empty"
            if is_ht_cyclic:
                entry["cyclic"] = True
            if mods:
                entry["modifications"] = mods
        sequences.append({ptype: entry})

        if link_spec is not None and not is_ht_cyclic:
            bond, err = _resolve_closure_bond_1based(ent, link_spec)
            if err:
                return None, f"boltz2_{err}"
            if bond is not None:
                p1, a1, p2, a2 = bond
                constraints.append({"bond": {"atom1": [cid, p1, a1], "atom2": [cid, p2, a2]}})

    # Guard Boltz-2 upstream parse_boltz_schema entity-merge collision: same (type, seq) with differing mods/cyclic
    for (ptype, seq), items in seq_sigs.items():
        distinct_props = {(m, c) for _, m, c in items}
        if len(distinct_props) > 1:
            cids = ",".join(ch for ch, _, _ in items)
            return None, f"boltz2_same_sequence_entity_merge_collision:{cids}"

    doc: dict[str, Any] = {"version": 1, "name": _safe_name(name), "sequences": sequences}
    if constraints:
        doc["constraints"] = constraints
    return doc, None


def serialize_af2_request(
    selection: BoundSelection,
    *,
    name: str,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Project BoundSelection into stock AlphaFold2 / ColabDesign request (canonical L-AA ONLY).

    Explicitly refuses D-AA / non-canonical residues, non-protein targets, and non-head-to-tail
    covalent chemistries with a clear `skip_reason` — NEVER silently proxies D-AA to L-AA!
    """
    if not selection.entities:
        return None, "empty_selection"
    if selection.bundle.non_finite_atom_count > 0:
        return None, f"af2_non_finite_atoms:{selection.bundle.non_finite_atom_count}"

    links_map = _normalize_links_map(selection, covalent_links)
    chains: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for ent in selection.entities:
        cid = ent.output_chain_id
        if not cid:
            return None, "missing_chain_id"
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}"
        seen_ids.add(cid)

        if ent.entity_kind == "missing" or (ent.instance is None and not ent.auto_generated_complement):
            return None, f"af2_missing_required_entity:{cid}:{ent.identity_detail or 'missing'}"
        if ent.identity_status == "contradicted":
            return None, f"af2_coordinate_mismatch:{cid}:{ent.identity_detail or 'contradicted'}"
        if ent.entity_kind != "polymer" or ent.polymer_type != "protein":
            return None, f"af2_unsupported_non_protein_entity:{cid}:{ent.entity_kind}:{ent.polymer_type}"
        if _entity_has_non_canonical(ent):
            bad = ",".join(sorted({m["ccd"] for m in _entity_non_canonical_mods(ent)}))
            return None, f"af2_unsupported_d_aa_or_non_canonical:{cid}:{bad}"
        link_spec = links_map.get(cid)
        if link_spec is not None and link_spec.chemistry != "head_to_tail_amide":
            return None, f"af2_unsupported_covalent_chemistry:{cid}:{link_spec.chemistry}"
        chains.append({
            "chain_id": cid,
            "role": ent.role,
            "sequence": ent.sequence,
            "cyclic_offset": bool(link_spec is not None and link_spec.chemistry == "head_to_tail_amide"),
        })

    return {"name": _safe_name(name), "backend": "af2", "chains": chains}, None


def serialize_handoff(
    selection: BoundSelection,
    *,
    backend: str,
    name: str,
    seed: int = 1,
    seeds: Sequence[int] | None = None,
    msa_index: Mapping[str, Any] | None = None,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
    ccd_mirror: str | Path | None = None,
    allow_non_canonical_modifications: bool = True,
) -> tuple[Any | None, str | None, list[dict[str, Any]]]:
    """Single unified multi-backend request projection facade (`af3`, `protenix`, `boltz2`, `af2`)."""
    b = str(backend or "").strip().lower()
    if b == "af3":
        return serialize_af3_request(
            selection,
            name=name,
            seed=seed,
            seeds=seeds,
            msa_index=msa_index,
            covalent_links=covalent_links,
            ccd_mirror=ccd_mirror,
        )
    if b == "protenix":
        req, skip = serialize_protenix_request(
            selection,
            name=name,
            covalent_links=covalent_links,
            allow_non_canonical_modifications=allow_non_canonical_modifications,
        )
        return req, skip, []
    if b in ("boltz2", "boltz-2", "boltz"):
        req, skip = serialize_boltz2_request(selection, name=name, covalent_links=covalent_links)
        return req, skip, []
    if b in ("af2", "alphafold2"):
        req, skip = serialize_af2_request(selection, name=name, covalent_links=covalent_links)
        return req, skip, []
    return None, f"unsupported_handoff_backend:{b}", []
