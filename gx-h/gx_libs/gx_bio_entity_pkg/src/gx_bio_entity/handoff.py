"""Projection-only AF3/Protenix request serializers and MSA/template SHA-256 disambiguation.

Design boundary (per G-248):
  - Serializers ONLY project an already-resolved BoundSelection into native backend payloads.
  - They NEVER guess chains, merge instances, or silently drop a required bound entity.
  - If any required bound entity is missing, contradicted, unverified (except legacy UNL+SMILES
    when explicitly bound), or unsupported by that backend, return `(None, skip_reason)`.
  - MSA/template lookup matches exact `(chain_id, sequence)` or `(source_chain_id, sequence)`
    first (preserving chain rename A -> B), and requires identical template content SHA-256 on
    sequence-only fallback so two same-sequence chains with different templates never cross-wire.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping, Sequence

from .select import BoundEntity, BoundSelection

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


def index_af3_search(data_json: Mapping[str, Any] | None) -> dict[str, Any]:
    """Index an AF3 search `data.json` by chain_id and sequence with template-content SHA-256 disambiguation."""
    by_chain: dict[str, dict[str, Any]] = {}
    by_sequence: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(data_json, Mapping):
        return {"by_chain": by_chain, "by_sequence": by_sequence}

    for item in data_json.get("sequences") or ():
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
            unpaired = str(body.get("unpairedMsa") or "")
            paired = str(body.get("pairedMsa") or "")
            templates = list(body.get("templates") or [])
            query_seq = _a3m_query_sequence(unpaired) if unpaired else None
            query_matches = (query_seq == seq) if query_seq else (not unpaired)
            rec = {
                "polymer_type": key,
                "sequence": seq,
                "unpairedMsa": unpaired,
                "pairedMsa": paired,
                "templates": templates,
                "unpaired_depth": _a3m_depth(unpaired),
                "paired_depth": _a3m_depth(paired),
                "template_count": len(templates),
                "unpaired_sha256": hashlib.sha256(unpaired.encode("utf-8")).hexdigest() if unpaired else None,
                "paired_sha256": hashlib.sha256(paired.encode("utf-8")).hexdigest() if paired else None,
                "templates_content_sha256": _sha256_canonical(templates),
                "query_matches_sequence": query_matches,
                "a3m_query_sequence": query_seq,
            }
            for cid in cids:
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

    # 1. Exact chain_id or source_chain_id match (preserving chain rename A -> B!)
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

    # 2. Sequence-only fallback ONLY if ALL matching entries share identical MSA + template content SHA-256!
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


def serialize_af3_request(
    selection: BoundSelection,
    *,
    name: str,
    seed: int = 1,
    seeds: Sequence[int] | None = None,
    msa_index: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
    """Project BoundSelection into an AlphaFold 3 dialect v1 request + per-chain MSA accounting."""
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

    af3_sequences: list[dict[str, Any]] = []
    msa_accounting: list[dict[str, Any]] = []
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

    return (
        {
            "name": _safe_name(name),
            "modelSeeds": model_seeds,
            "sequences": af3_sequences,
            "dialect": "alphafold3",
            "version": 1,
        },
        None,
        msa_accounting,
    )


def serialize_protenix_request(
    selection: BoundSelection,
    *,
    name: str,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Project BoundSelection into a Protenix native request list."""
    if not selection.entities:
        return None, "empty_selection"
    if selection.bundle.non_finite_atom_count > 0:
        return None, f"protenix_non_finite_atoms:{selection.bundle.non_finite_atom_count}"

    ptx_sequences: list[dict[str, Any]] = []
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
        ptx_sequences.append({key: {"id": [cid], "sequence": seq_out, "count": 1}})

    return [{"name": _safe_name(name), "sequences": ptx_sequences}], None
